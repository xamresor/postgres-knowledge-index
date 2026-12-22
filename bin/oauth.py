#!/usr/bin/env python3
"""MCP OAuth for bin/ki-http: an MCP client (Claude Code) signs in through the browser by itself.

Without it a developer runs bin/ki-login in a terminal and a client that tries OAuth after a 401
fails with "could not connect". With it, `/mcp` -> `ki` -> Authenticate opens a login page; the
person types the user name, password and code; the login webhook (access protocol v1) checks them and
gives the token, which the client keeps as its access token. ki-http checks it with the permission
webhook, so access rules do not change.

What it implements (MCP authorization spec 2025-06-18):

  GET  /.well-known/oauth-protected-resource      RFC 9728: which authorization server to ask
  GET  /.well-known/oauth-authorization-server    RFC 8414: the endpoints below
  POST /register                                  RFC 7591: dynamic client registration
  GET  /authorize, POST /authorize                the login page (password, then the 2FA code)
  POST /token                                     authorization_code (PKCE S256) and refresh_token

Deliberate limits:
  * Public clients only, PKCE S256 required, redirect URIs on loopback only (a desktop client's
    local callback). A page elsewhere cannot get a code sent to it.
  * The access token is a token of this server (`kbo_…`) that stands for the token of the login webhook
    and ends after KI_OAUTH_TOKEN_TTL (8 hours), the `expires_in` the client is told. ki-http swaps it for
    the token behind it and checks that with the permission webhook. A refresh gives a new access token
    while the permission webhook still accepts the token behind it; once that ended, the client sends the
    person through the browser again. The access token a refresh replaces ends a minute later, a client
    keeps at most KI_OAUTH_TOKENS_PER_CLIENT (50) access and refresh tokens, and the tokens, codes and
    sign-ins of a revoked client stop at once.
  * Codes and login transactions live in memory. Access and refresh tokens are kept in a file that only
    the server user can read (`tokens_file`, mode 0600), so a restart or a deploy asks nobody to sign in
    again. The file is no credential: an entry is found by the SHA-256 of the client's token, and the token
    of the login webhook in it is sealed with that client token (`_seal`). A reader of the file or of a
    backup has no token of a client, so the reader can open no entry. Registered clients are kept in a
    second file: they hold no secret. With KI_DATABASE_URL set the clients are rows of the table
    `oauth_clients` and the tokens rows of the table `oauth_tokens` instead (bin/pg_state.py); the rows are
    sealed the same way.
  * With KI_DATABASE_URL, several server processes share one database, and the rows decide, not the
    memory of a process. A refresh takes its row with a lease (`taking`, an owner of its own per call) and
    swaps it for the new pair in one transaction that also checks that the client row still exists, so a
    refresh token works once over every process, and the reuse check finds a use on another process. A
    revoke and the end of a sign-in delete the rows in one transaction. A process checks an access token
    against its row again after PG_RECHECK seconds, and the list of clients after the same time: a revoke
    on another process ends a token here within that time. A process writes back only the clients it
    changed, with UPDATE: it never inserts a client row again that another process deleted.
  * A change is on disk before the client gets its answer. When the write fails, the client gets 503,
    the old refresh token still works, and nothing is half done. A revoke that cannot be saved is undone
    and reported.
  * A refresh token works once. The server remembers a used one for KI_OAUTH_SPENT_DAYS (90). When a used
    token comes again, somebody else holds a copy: every token of that sign-in ends and the person signs
    in again (KI_OAUTH_REUSE=log only writes the audit line). Two sessions of one client that refresh at
    the same moment are no theft: for ROTATE_OVERLAP seconds the used token gives a pair of its own, at
    most OVERLAP_PAIRS times.
  * What the seal does not cover: a person who holds an old token of a client and an old copy of the file
    from the time of that token can open that entry. KI_OAUTH_SEAL_KEY (a value of the service
    environment, not in the data folder) closes that: without the key no copy of the file opens.
  * /register needs no sign-in, so everything a stranger can make has a limit (environment, defaults):
    KI_OAUTH_MAX_CLIENTS (1000) clients, KI_OAUTH_MAX_URIS (10) redirect URIs per client of at most
    KI_OAUTH_MAX_URI_LENGTH (512) characters, KI_OAUTH_MAX_TXNS (1000) sign-ins in progress, of them
    KI_OAUTH_TXNS_PER_ADDRESS (10) of one client address. A full list pushes out the oldest sign-in of the
    address that has the most, or one older than a minute, never a fresh sign-in of another person; a client
    that nobody signed in with goes after KI_OAUTH_CLIENT_DAYS (1), and first when the list is full; a refresh token has
    no end of its own (KI_OAUTH_REFRESH_DAYS, 0 = none): it ends when an admin revokes the client or the login
    webhook's token behind it ends. ki-http limits registrations per address (admin.register_throttle).
  * Enrolling a new authenticator is not done here (it shows a secret): the page says to use the app
    or bin/ki-login once.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import base64
import brand
import client_address
import contextlib
import hashlib
import hmac
import html
import importlib.machinery
import importlib.util
import json
import os
import secrets
import tempfile
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_TTL = 300          # authorization codes and login transactions, seconds


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


TOKEN_TTL = _env_int("KI_OAUTH_TOKEN_TTL", 8 * 3600)    # an access token ends after this; expires_in says so
ACCESS_PREFIX = "kbo_"                                    # the access tokens of this server
# Limits: /register needs no sign-in, so nothing a stranger sends may grow without end.
MAX_CLIENTS = _env_int("KI_OAUTH_MAX_CLIENTS", 1000)     # registered clients in all
MAX_URIS = _env_int("KI_OAUTH_MAX_URIS", 10)             # redirect URIs of one client
MAX_URI_LENGTH = _env_int("KI_OAUTH_MAX_URI_LENGTH", 512)
MAX_TXNS = _env_int("KI_OAUTH_MAX_TXNS", 1000)           # sign-ins in progress (GET /authorize)
CLIENT_DAYS = _env_int("KI_OAUTH_CLIENT_DAYS", 1)        # a client nobody signed in with goes after this
TXNS_PER_CLIENT = _env_int("KI_OAUTH_TXNS_PER_CLIENT", 20)  # sign-ins in progress of one client
TXNS_PER_ADDRESS = _env_int("KI_OAUTH_TXNS_PER_ADDRESS", 10)  # sign-ins in progress of one client address
TOKEN_FIELDS = ("grant_type", "client_id", "code", "redirect_uri", "code_verifier", "refresh_token")   # of POST /token
TXN_FRESH = 60       # a sign-in younger than this never gives way to another address
REFRESH_DAYS = _env_int("KI_OAUTH_REFRESH_DAYS", 0)      # a refresh token ends after this time; 0 = no end
ROTATE_OVERLAP = 60  # seconds the access token a refresh replaced still works (requests in flight)
TOKENS_PER_CLIENT = _env_int("KI_OAUTH_TOKENS_PER_CLIENT", 50)  # live access and refresh tokens of one client
SPENT_DAYS = _env_int("KI_OAUTH_SPENT_DAYS", 90)         # a used refresh token is remembered this long


def spent_days() -> float:
    """SPENT_DAYS, at most the retention of bin/privacy.py (a used token names its user): the shorter wins."""
    try:
        import privacy
        keep = privacy.retention_days()
    except Exception:  # noqa: BLE001
        keep = 0
    return min(SPENT_DAYS, keep) if keep > 0 else SPENT_DAYS


# What a used refresh token that comes again does: "revoke" ends every token of that sign-in, "log" only
# writes the audit line.
REUSE = (os.environ.get("KI_OAUTH_REUSE") or "revoke").strip().lower()
OVERLAP_PAIRS = 3    # token pairs one used refresh token gives inside ROTATE_OVERLAP (sessions at the same moment)
TAKING_WAIT = 15.0   # seconds a /token call waits for another call that holds the same refresh token
# KI_DATABASE_URL only. A process uses what it knows of an access token and of the client list for this
# many seconds, then asks the database again: a revoke or the end of a sign-in on another process takes
# effect here within this time. A refresh and every new pair always ask the database.
PG_RECHECK = 5.0
# KI_DATABASE_URL only. While the database does not answer, memory answers for an access token only when
# its last good check is younger than this: a revoke that this process could not see holds at most this long.
PG_OUTAGE_GRACE = 300.0
PG_SWEEP = 60.0      # seconds between two clean-ups of ended rows in the database
LOGOUT_LEASE = 60.0  # seconds a worker holds a pending upstream logout before another worker may take it
PG_POLL = 0.05       # first pause while another process holds a refresh token; it doubles up to 0.25 s
# Optional second key of the seal, kept outside the token file and its backups (an environment variable of
# the service). With it, an old backup together with an old token of a client opens nothing. Set it once:
# a change of the value ends every browser sign-in.
SEAL_KEY = os.environ.get("KI_OAUTH_SEAL_KEY") or ""
LOOPBACK = ("localhost", "127.0.0.1", "[::1]", "::1")


def _load_ki_login():
    loader = importlib.machinery.SourceFileLoader("ki_login_for_oauth", os.path.join(HERE, "ki-login"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


ki_login = _load_ki_login()


class OAuthError(Exception):
    def __init__(self, status: int, error: str, description: str = ""):
        super().__init__(description or error)
        self.status, self.error, self.description = status, error, description


def b64url_sha256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def is_loopback_redirect(uri: str) -> bool:
    """An http URI on this computer, in its plain form. A backslash, a user part, a control character or
    a space is refused: Python and a browser can read such a URI as two different hosts
    (`http://evil.example\\@localhost/` is localhost for Python and evil.example for a browser)."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI_LENGTH:
        return False
    if "\\" in uri or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in uri) or not uri.isascii():
        return False
    try:
        u = urllib.parse.urlsplit(uri)
        port = u.port
    except ValueError:
        return False
    if u.scheme != "http" or u.fragment or "@" in u.netloc or u.username is not None:
        return False
    host = (u.hostname or "").lower()
    if host not in LOOPBACK:
        return False
    # The authority must be exactly host[:port]: nothing else may hide in it.
    shown = f"[{host}]" if ":" in host else host
    return u.netloc.lower() == (shown if port is None and not u.netloc.endswith(":") else f"{shown}:{port}")


class Server:
    """State and logic; the HTTP adapter in ki-http turns requests into calls to `handle`."""

    def __init__(self, login_env: dict, check_token, clients_file: str = "", now=time.time,
                 tokens_file: str = ""):
        self.env = login_env                 # KI_LOGIN_URL, KI_HOOK_HEADERS (docs/access-protocol.md)
        self.check_token = check_token       # token -> raises when the API no longer accepts it
        self.clients_file = clients_file
        self.now = now
        self.on_event = None                 # (user, action, detail) -> None: the audit log, set by ki-http
        self.lock = threading.Lock()
        self._released = threading.Condition(self.lock)   # a refresh token left _taking
        # KI_DATABASE_URL: when this process last asked the database about the clients, the number of
        # their last save there (state_rev 'oauth_clients'), a counter of the changes of this process, and
        # access key -> when its row was last read (time.monotonic).
        self._clients_checked = time.monotonic()
        self._clients_rev = -1
        self._clients_gen = 0
        self._checked: dict[str, float] = {}
        self._inval_gen = 0                  # counts drops of cached rows (_invalidate)
        self._swept = 0.0
        self._logout_hint = True             # a pending upstream logout may wait in the table: look soon
        self._logouts_run = 0.0
        self.clients: dict[str, dict] = self._load_clients()
        self.txns: dict[str, dict] = {}
        self.codes: dict[str, dict] = {}
        # SHA-256 of a refresh / access token -> its entry: the token behind it sealed with the client's
        # token ("sealed"), the SHA-256 of the token behind it ("tid": one sign-in), client, end.
        self.refresh: dict[str, dict] = {}
        self.access: dict[str, dict] = {}
        self.spent: dict[str, dict] = {}     # SHA-256 of a used refresh token -> its sign-in ("tid"), when
        self._plain: dict[str, str] = {}     # tid -> the token behind it; memory only, filled when a client shows a token
        # A refresh token between its pop and the new pair (the permission webhook is asked meanwhile). It
        # is still written with the others: a save by another call, then a crash, must not lose it.
        self._taking: dict[str, dict] = {}
        self.tokens_file = tokens_file       # refresh, access and spent, kept over a restart; "" = memory only
        self._dirty = False                  # they changed since the last save
        self.headers: dict[str, str] = {}    # extra headers for the login webhook (ki-http: its self-call header)
        # (url, body, headers, ip) -> answer dict, or LoginError: the call of the login webhook. ki-http sets
        # it to call its access plugin in-process when the webhook is this server; else ki_login.post.
        self.login_post = None
        # token -> None: an upstream sign-in token that no code, refresh or access token of this server
        # holds any more (a code nobody exchanged, a revoked client, an ended refresh token). ki-http ends
        # it in the access plugin, so unfinished sign-ins do not push out the real tokens of the person.
        self.on_drop = None
        # tid -> None: the same for a token this process never saw in the open (its entries came from the
        # disk). `tid` is the SHA-256 of the token, which is what the users plugin keeps of it.
        self.on_drop_tid = None
        self._dropped: list[str] = []          # tids of removed entries, checked by _end_dropped
        self._inflight: dict[str, int] = {}    # tids of a /token call between pop and issue
        self._load_tokens()
        with self.lock:
            legacy = self._dirty
            if not self._pg():
                self._save_tokens()            # entries of the format before sealing leave the disk now
            # Postgres: _load_tokens_pg sealed such rows in the database, one by one (_convert_legacy_pg).
            # Memory is never written back as a whole; a row it could not seal stays as it is.
            if legacy and self._dirty:
                print("oauth: the token file still holds tokens in the open: it could not be rewritten "
                      f"({self.tokens_file or 'oauth_tokens'}). Check the disk or the database.", flush=True)
            if self._pg():
                self._dirty = False

    def clients_snapshot(self) -> dict:
        """A deep copy of the registered clients, taken under the lock: a page that iterates it never meets
        a client (or a user of one) added or removed in the middle."""
        import copy
        self._sync_clients()
        with self.lock:
            return copy.deepcopy(self.clients)

    # ------------------------------------------------------------------ storage
    @staticmethod
    def _pg() -> bool:
        """True when the state lives in Postgres (KI_DATABASE_URL set)."""
        return bool(os.environ.get("KI_DATABASE_URL", "").strip())

    def _load_clients(self) -> dict:
        self._pg_saved: dict[str, str] = {}   # Postgres: client id -> its record as last read or written
        if os.environ.get("KI_DATABASE_URL", "").strip():
            import pg_state
            try:
                with pg_state.session() as db:
                    self._clients_rev = pg_state.rev(db, "oauth_clients")
                    data = {cid: rec for cid, rec in db.execute("SELECT client_id, data FROM oauth_clients")}
            except OSError as e:
                print(f"oauth: cannot read the registered clients: {e}", flush=True)
                return {}
            self._pg_saved = {cid: json.dumps(rec, sort_keys=True) for cid, rec in data.items()}
            return data
        try:
            with open(self.clients_file, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_clients(self, revoke: str | None = None):
        """Write the clients to the file; the caller holds the lock. In Postgres every change is a
        transaction of its own (_register_pg, _touch_client_pg); `revoke` is the one that runs through here,
        without the lock: delete that client, its tokens and queue their logout -> the client had a row."""
        if os.environ.get("KI_DATABASE_URL", "").strip():
            if revoke is not None:
                return self._delete_client_pg(revoke)
            raise RuntimeError("the Postgres store writes clients row by row")
        if not self.clients_file:
            return
        folder = os.path.dirname(self.clients_file) or "."
        os.makedirs(folder, exist_ok=True)
        # A temporary file of its own: a second process (or a test) on the same file must not rename ours away.
        fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(self.clients_file)}.", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.clients, f)
            os.replace(tmp, self.clients_file)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _sync_clients(self) -> None:
        """Postgres: read the clients again when PG_RECHECK seconds passed and another process saved them
        since (state_rev 'oauth_clients'). The database round trip runs without the lock. A database that
        does not answer keeps the list in memory."""
        if not self._pg() or time.monotonic() - self._clients_checked < PG_RECHECK:
            return
        import pg_state
        with self.lock:
            gen, known = self._clients_gen, self._clients_rev
        try:
            with pg_state.session() as db:
                rev = pg_state.rev(db, "oauth_clients")
                data = None if rev == known else \
                    {cid: rec for cid, rec in db.execute("SELECT client_id, data FROM oauth_clients")}
        except OSError:
            return
        with self.lock:
            if gen != self._clients_gen:
                return              # this process changed a client meanwhile: read again on the next call
            self._clients_checked = time.monotonic()
            if data is not None:
                self.clients = data
                self._pg_saved = {cid: json.dumps(rec, sort_keys=True) for cid, rec in data.items()}
                self._clients_rev = rev

    def _load_tokens(self) -> None:
        """Read the tokens of the last run. An entry that ended, that has no client any more or that is not
        in the right form is left out. A missing or broken file means no tokens."""
        if os.environ.get("KI_DATABASE_URL", "").strip() and hasattr(self, "_load_tokens_pg"):
            data = self._load_tokens_pg()
            if data is None:
                return
        else:
            if not self.tokens_file:
                return
            try:
                with open(self.tokens_file, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                return
        t = self.now()
        for name, table in (("refresh", self.refresh), ("access", self.access), ("spent", self.spent)):
            rows = data.get(name) if isinstance(data, dict) else None
            for k, v in (rows.items() if isinstance(rows, dict) else []):
                if isinstance(v, dict) and "token" in v:
                    self._dirty = True        # the format before sealing: it leaves the disk, kept or not
                if not (isinstance(v, dict) and v.get("client_id") in self.clients):
                    continue
                exp = v.get("exp")
                if exp is not None and (not isinstance(exp, (int, float)) or exp < t):
                    continue
                if name == "access" and exp is None:
                    continue                  # an access token always has an end
                if "sealed" not in v and isinstance(v.get("token"), str) and v["token"]:
                    # The format before sealing: the token behind in the open. A refresh entry had the
                    # refresh token as its key, so it can be sealed now. An access entry cannot (its key
                    # was a hash already): it is dropped, and the client refreshes without a browser.
                    self._dirty = True
                    if name != "refresh":
                        continue
                    v = {**{x: y for x, y in v.items() if x != "token"},
                         "sealed": _seal(v["token"], k), "tid": _sha(v["token"])}
                    k = _sha(k)
                if not isinstance(v.get("tid"), str) or (name != "spent" and not isinstance(v.get("sealed"), str)):
                    continue
                if name == "spent" and not isinstance(v.get("when"), (int, float)):
                    continue
                table[k] = v

    def _save_tokens(self, strict: bool = False) -> None:
        """Write the tokens when they changed. The caller holds the lock. `strict`: a failed write raises
        OSError, and the caller undoes its change (a token the client gets must be on disk). Without it a
        failed write is kept for the next change: used for clean-up that no client waits for."""
        if not self._dirty:
            return
        if self._pg():
            # Every change of a row is its own transaction (_issue_pg, _end_sign_in_pg, _revoke_pg,
            # _sweep_pg). Memory is only a cache there: written back, it would bring back a row that
            # another process used or deleted.
            self._dirty = False
            return
        try:
            if self.tokens_file:
                self._write_tokens_file()
            self._dirty = False
        except OSError:
            if strict:
                raise

    def _write_tokens_file(self) -> None:
        folder = os.path.dirname(self.tokens_file) or "."
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(self.tokens_file)}.", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:   # mkstemp: readable by the owner only
                json.dump({"refresh": {**self.refresh, **self._taking}, "access": self.access,
                           "spent": self.spent}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.tokens_file)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:                               # the rename itself must survive a power loss
            d = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(d)
            finally:
                os.close(d)
        except OSError:
            pass                           # a file system without it: the data is written all the same

    def _load_tokens_pg(self) -> dict | None:
        """The rows of the table `oauth_tokens` in the form of the tokens file, or None when the database
        does not answer: the server then starts with no tokens and deletes none. Rows of the format before
        sealing are sealed in the database first (_convert_legacy_pg), then everything is read again."""
        import pg_state

        def read() -> dict[str, dict]:
            data: dict[str, dict] = {"refresh": {}, "access": {}, "spent": {}}
            with pg_state.session() as db:
                for kind, key, entry in db.execute("SELECT kind, key, data FROM oauth_tokens"):
                    data.setdefault(kind, {})[key] = entry
            return data
        try:
            data = read()
            legacy = {(kind, key): v for kind, rows in data.items() for key, v in rows.items()
                      if isinstance(v, dict) and "token" in v and "sealed" not in v}
            if legacy:
                self._convert_legacy_pg(legacy)
                data = read()
        except OSError as e:
            print(f"oauth: cannot read the tokens: {e}", flush=True)
            return None
        return data

    def _expire(self) -> None:
        t = self.now()
        for table in (self.txns, self.codes, self.refresh, self.access):
            for k in [k for k, v in table.items() if v.get("exp", float("inf")) < t]:
                if table[k].get("tid"):
                    self._dropped.append(table[k]["tid"])
                del table[k]
                self._checked.pop(k, None)
                self._dirty = self._dirty or table is self.refresh or table is self.access
        spent_cut = t - spent_days() * 86400 if self.spent else 0
        for k in [k for k, v in self.spent.items() if v["when"] < spent_cut]:
            del self.spent[k]
            self._dirty = True
        for v in self.spent.values():      # past the overlap a used token opens nothing any more
            if "sealed" in v and v["when"] < t - ROTATE_OVERLAP:
                del v["sealed"]
                self._dirty = True

    def _end_dropped(self) -> None:
        """Hand the tokens of the login webhook that nothing holds any more to on_drop. Takes the lock
        itself; the callback runs without it. A token this process never saw in the open (its entries
        came from the disk and no client showed a token since) is handed over as its `tid` to
        on_drop_tid.

        With KI_DATABASE_URL a sign-in is live while any row holds it, on any process: the rows are asked
        without the lock. When the database does not answer, nothing ends; the next call tries again."""
        if self._pg():
            self._end_dropped_pg()
            return
        with self.lock:
            self._save_tokens()
            dropped, self._dropped = set(self._dropped), []
            if not dropped:
                return
            live = {v["tid"] for table in (self.codes, self.refresh, self.access) for v in table.values()}
            gone = [t for t in dropped if t not in live and not self._inflight.get(t)]
            tokens = [(t, self._plain.pop(t, None)) for t in gone]
        for tid, token in tokens:
            try:
                if token and self.on_drop is not None:
                    self.on_drop(token)
                elif not token and self.on_drop_tid is not None:
                    self.on_drop_tid(tid)
            except Exception:  # noqa: BLE001 — cleanup never breaks a sign-in
                pass

    def _end_dropped_pg(self) -> None:
        """_end_dropped with KI_DATABASE_URL. The sign-ins this process dropped from memory (a code nobody
        exchanged, a /token call that ended) go into the table oauth_logouts when nothing holds them, here or
        in a row; then the pending logouts of the table run (_logouts_pg), whichever process queued them."""
        self._sweep_pg()
        with self.lock:
            self._dirty = False
            dropped, self._dropped = set(self._dropped), []
            busy = {v["tid"] for v in self.codes.values()}
            gone = sorted(t for t in dropped if t not in busy and not self._inflight.get(t))
        if gone:
            import pg_state
            try:
                with pg_state.session() as db, db.transaction():
                    self._queue_logouts(db, gone)
            except OSError:
                with self.lock:
                    self._dropped.extend(gone)
        self._logouts_pg()

    def _prune_clients(self) -> bool:
        """Drop the clients that registered more than CLIENT_DAYS ago and never had a sign-in. -> changed"""
        cut = self.now() - CLIENT_DAYS * 86400
        old = [cid for cid, c in self.clients.items()
               if not c.get("users") and (c.get("client_id_issued_at") or 0) < cut]
        for cid in old:
            del self.clients[cid]
        return bool(old)

    # ------------------------------------------------------------------ metadata
    @staticmethod
    def resource_metadata(base: str) -> dict:
        return {"resource": f"{base}/mcp", "authorization_servers": [base],
                "bearer_methods_supported": ["header"]}

    @staticmethod
    def server_metadata(base: str) -> dict:
        return {"issuer": base,
                "authorization_endpoint": f"{base}/authorize",
                "token_endpoint": f"{base}/token",
                "registration_endpoint": f"{base}/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"]}

    # ------------------------------------------------------------------ registration
    def register(self, body: dict) -> dict:
        uris = body.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
            raise OAuthError(400, "invalid_redirect_uri", "redirect_uris is required")
        if len(uris) > MAX_URIS:
            raise OAuthError(400, "invalid_redirect_uri", f"{MAX_URIS} redirect URIs at most")
        if not all(is_loopback_redirect(u) for u in uris):
            raise OAuthError(400, "invalid_redirect_uri", "only plain http loopback redirect URIs are allowed "
                                                          f"(at most {MAX_URI_LENGTH} characters)")
        client_id = "ki-" + secrets.token_urlsafe(16)
        client = {"client_id": client_id, "redirect_uris": uris,
                  "client_name": str(body.get("client_name") or "")[:100],
                  "client_id_issued_at": int(self.now()),
                  "token_endpoint_auth_method": "none",
                  "grant_types": ["authorization_code", "refresh_token"],
                  "response_types": ["code"]}
        if self._pg():
            try:
                registered = self._register_pg(client)
            except OSError:
                raise OAuthError(503, "temporarily_unavailable", "the client could not be saved: try again later") \
                    from None
            if not registered:
                raise OAuthError(503, "temporarily_unavailable", "too many registered clients: ask an admin")
            return client
        with self.lock:
            changed = self._prune_clients()
            if len(self.clients) >= MAX_CLIENTS:   # full: the oldest client nobody signed in with goes
                unused = sorted((c.get("client_id_issued_at") or 0, cid) for cid, c in self.clients.items()
                                if not c.get("users"))
                if unused:
                    del self.clients[unused[0][1]]
                    changed = True
            if len(self.clients) >= MAX_CLIENTS:
                if changed:
                    self._save_clients()
                raise OAuthError(503, "temporarily_unavailable", "too many registered clients: ask an admin")
            self.clients[client_id] = client
            try:
                self._save_clients()
            except OSError:
                del self.clients[client_id]   # not on disk: not registered (ki-http answers 503)
                raise OAuthError(503, "temporarily_unavailable", "the client could not be saved: try again later") \
                    from None
        return client

    # ------------------------------------------------------------------ authorize
    def start(self, q: dict, ip: str = "") -> str:
        """Check the authorize request; returns a transaction id for the login page. `ip` is the client
        address: a flood from one address or many must not push out a person's sign-in."""
        self._sync_clients()
        client = self.clients.get(q.get("client_id", ""))
        if not client:
            raise OAuthError(400, "invalid_client", "unknown client_id: register first")
        redirect = q.get("redirect_uri", "")
        if not is_loopback_redirect(redirect) or not (
                redirect in client["redirect_uris"] or _same_app(redirect, client["redirect_uris"])):
            raise OAuthError(400, "invalid_request", "redirect_uri is not registered for this client")
        if q.get("response_type") != "code":
            raise OAuthError(400, "unsupported_response_type", "response_type must be code")
        if q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
            raise OAuthError(400, "invalid_request", "PKCE with S256 is required")
        txn = secrets.token_urlsafe(24)
        with self.lock:
            self._expire()
            # Full: room is made only at the cost of the flood. An address over its own limit loses its own
            # oldest sign-in; a full client or a full list loses one of the busiest address, or one older
            # than TXN_FRESH. A fresh sign-in of another person never goes: then this request is refused.
            net = client_address.limit_key(ip)
            own = sorted((t["created"], k) for k, t in self.txns.items() if client_address.limit_key(t.get("ip", "")) == net)
            if len(own) >= TXNS_PER_ADDRESS > 0:
                del self.txns[own[0][1]]
            same = [k for k, t in self.txns.items() if t["client_id"] == client["client_id"]]
            if (len(same) >= TXNS_PER_CLIENT and not self._make_room(same, ip)) or \
                    (len(self.txns) >= MAX_TXNS and not self._make_room(list(self.txns), ip)):
                raise OAuthError(503, "temporarily_unavailable", "too many sign-ins in progress: try again in a minute")
            now = self.now()
            self.txns[txn] = {"client_id": client["client_id"], "redirect_uri": redirect,
                              "state": q.get("state", ""), "challenge": q["code_challenge"], "ip": ip,
                              "created": now, "exp": now + CODE_TTL, "second": None}
        self._end_dropped()
        return txn

    def _make_room(self, keys: list[str], ip: str) -> bool:
        """Drop one sign-in of `keys`: the oldest of this address, else the oldest of the address with the
        most (two or more: more than one person makes), else the oldest one older than TXN_FRESH. False
        when every one is the fresh sign-in of another address. The caller holds the lock."""
        rows = sorted((self.txns[k]["created"], k, client_address.limit_key(self.txns[k].get("ip", ""))) for k in keys)
        if not rows:
            return False
        mine = [k for _, k, a in rows if a == client_address.limit_key(ip)]
        if not mine:
            count: dict[str, int] = {}
            for _, _, a in rows:
                count[a] = count.get(a, 0) + 1
            busiest = max(count, key=count.get)
            if count[busiest] >= 2:
                mine = [k for _, k, a in rows if a == busiest]
            else:
                mine = [k for created, k, _ in rows if created < self.now() - TXN_FRESH]
        if not mine:
            return False
        del self.txns[mine[0]]
        return True

    def password_step(self, txn_id: str, username: str, password: str) -> tuple[str, str | None]:
        """-> ("code", None) when a code is needed next, ("done", redirect URL) when signed in."""
        txn = self._txn(txn_id)
        # A new password step ends the one before it: its code step must not go on under this name.
        txn["second"] = None
        try:
            data = self._post(txn, {"username": username, "password": password})
        except ki_login.LoginError as e:
            self._event(username, "sign-in refused", str(e)[:200])
            raise
        challenge = ki_login.challenge_of(data)
        if challenge:
            txn["second"] = (username, challenge)   # one value: the code step takes both or none
            return "code", None
        return "done", self._finish(txn_id, data.get("token"), username)

    def code_step(self, txn_id: str, code: str) -> str:
        txn = self._txn(txn_id)
        second = txn.get("second")       # read once: a password step at the same time clears it
        if not second:
            raise OAuthError(400, "invalid_request", "no second step pending")
        user, challenge = second
        try:
            data = self._post(txn, {"challenge": challenge, "code": code.strip()})
        except ki_login.LoginError as e:
            self._event(user, "sign-in refused", f"code: {str(e)[:180]}")
            raise
        return self._finish(txn_id, data.get("token"), user)

    SSO_TTL = 600   # a sign-in that went to the identity provider may take this long (MFA, a new password)

    def sso_begin(self, txn_id: str) -> None:
        """The sign-in leaves for the identity provider (/sso/start): the transaction must exist, and it
        gets SSO_TTL to come back."""
        txn = self._txn(txn_id)
        with self.lock:
            txn["exp"] = max(txn["exp"], self.now() + self.SSO_TTL)

    def sso_step(self, txn_id: str, token: str, user: str) -> str:
        """The identity provider signed the person in and the access plugin gave `token`: finish the
        transaction like a password sign-in. -> the redirect URL with the code for the client. A transaction
        that ended meanwhile ends the token too (_finish), and the person starts again."""
        with self.lock:
            self._expire()
        return self._finish(txn_id, token, user)

    def _post(self, txn: dict, body: dict) -> dict:
        if self.login_post is not None:
            return self.login_post(self.env["KI_LOGIN_URL"], body, self._hook_headers(txn), txn.get("ip", ""))
        return ki_login.post(self.env["KI_LOGIN_URL"], body, headers=self._hook_headers(txn))

    def _hook_headers(self, txn: dict) -> dict:
        """KI_HOOK_HEADERS, and the headers ki-http adds when the login webhook is ki-http itself: its
        self-call header and the address of the person, so that the webhook counts that address."""
        out = {**ki_login.hook_headers(self.env), **self.headers}
        if self.headers and txn.get("ip"):
            out["X-Forwarded-For"] = txn["ip"]
        return out

    def _txn(self, txn_id: str) -> dict:
        with self.lock:
            self._expire()
            txn = self.txns.get(txn_id)
        self._end_dropped()
        if not txn:
            raise OAuthError(400, "invalid_request", "the sign-in took too long: start it again")
        return txn

    def _finish(self, txn_id: str, token: str | None, user: str) -> str:
        """`token` belongs to `user`, whom this very step signed in: never a name from an earlier step."""
        if not isinstance(token, str) or not token:
            raise ki_login.LoginError("the API answered without a token")
        with self.lock:
            txn = self.txns.pop(txn_id, None)
            if txn:
                code = secrets.token_urlsafe(32)
                self._plain[_sha(token)] = token
                self.codes[code] = {"token": token, "tid": _sha(token), "client_id": txn["client_id"],
                                    "redirect_uri": txn["redirect_uri"], "challenge": txn["challenge"],
                                    "exp": self.now() + CODE_TTL, "user": user}
            else:
                # The transaction ended (it expired, or a second submit of the same form took it), but
                # the API already gave this sign-in a token. Nothing holds it: end it upstream.
                self._plain[_sha(token)] = token
                self._dropped.append(_sha(token))
        if not txn:
            self._end_dropped()
            raise OAuthError(400, "invalid_request", "the sign-in took too long: start it again")
        self._seen(txn["client_id"], user)
        client = self.clients.get(txn["client_id"], {})
        self._event(user or "?", "browser sign-in", str(client.get("client_name") or txn["client_id"])[:80])
        query = {"code": code}
        if txn["state"]:
            query["state"] = txn["state"]
        sep = "&" if "?" in txn["redirect_uri"] else "?"
        return txn["redirect_uri"] + sep + urllib.parse.urlencode(query)

    def _seen(self, client_id: str, user: str) -> None:
        """Note who signed in through a client and when (shown on the admin clients page). A client
        registers before anyone signs in, so its record has no user until this."""
        if not user:
            return
        pg = self._pg()
        with self.lock:
            client = self.clients.get(client_id)
            if client is None:
                return
            stamp = int(self.now())
            client.setdefault("users", {})[user] = stamp
            if pg:
                self._clients_gen += 1
            else:
                try:
                    self._save_clients()
                except OSError:
                    pass
        if pg:
            try:
                self._touch_client_pg(client_id, user, stamp)
            except OSError:
                pass

    def _touch_client_pg(self, client_id: str, user: str, stamp: int) -> None:
        """Postgres: note the sign-in in the row, without the lock. An UPDATE only: a client that another
        process revoked stays deleted, and this process forgets it too."""
        import pg_state
        with pg_state.session() as db, db.transaction():
            found = db.execute(
                "UPDATE oauth_clients SET data = jsonb_set(data, '{users}', coalesce(data->'users', '{}'::jsonb) "
                "|| jsonb_build_object(%s::text, %s::bigint)) WHERE client_id = %s RETURNING data",
                (user, stamp, client_id)).fetchone()
            if found:
                pg_state.bump(db, "oauth_clients")
        with self.lock:
            self._clients_gen += 1
            if found is None:
                self.clients.pop(client_id, None)
                self._pg_saved.pop(client_id, None)
            elif client_id in self.clients:
                self._pg_saved[client_id] = json.dumps(self.clients[client_id], sort_keys=True)

    def _event(self, user: str, action: str, detail: str = "") -> None:
        if self.on_event:
            try:
                self.on_event(user, action, detail)
            except Exception:  # noqa: BLE001 — the audit log never breaks a sign-in
                pass

    def revoke(self, client_id: str) -> bool:
        """Forget a client, its sign-ins in progress, codes and tokens (admin page). False when there is no
        such client. Raises OSError when the change cannot be saved: nothing is revoked then, in memory or
        on disk, so that a restart never brings a revoked client back."""
        if self._pg():
            return self._revoke_pg(client_id)
        with self.lock:
            if client_id not in self.clients:
                return False
            client = self.clients.pop(client_id)
            txns = {t: self.txns.pop(t) for t in [t for t, v in self.txns.items() if v["client_id"] == client_id]}
            taken = [(table, k, table.pop(k))
                     for table in (self.refresh, self._taking, self.codes, self.access, self.spent)
                     for k in [k for k, v in table.items() if v["client_id"] == client_id]]
            self._dirty = True
            try:
                self._save_tokens(strict=True)   # the tokens first: a half-done revoke leaves no token
                self._save_clients()
            except OSError:
                self.clients[client_id] = client
                self.txns.update(txns)
                for table, k, v in taken:
                    table[k] = v
                self._dirty = True
                self._save_tokens()   # the token file may be written already: put the tokens back there too
                raise
            self._released.notify_all()
            self._dropped.extend(v["tid"] for table, _, v in taken if table is not self.spent)
        self._end_dropped()
        return True

    # ------------------------------------------------------------------ token
    def _known_client(self, form: dict) -> None:
        """A client_id that this server does not know (revoked by an admin, or pushed out by
        KI_OAUTH_MAX_CLIENTS) is 401 invalid_client: an MCP client registers again only on that error. With
        400 invalid_grant it would retry the same client forever."""
        cid = form.get("client_id")
        if cid:
            self._sync_clients()
            with self.lock:
                known = cid in self.clients
            if not known:
                raise OAuthError(401, "invalid_client", "unknown client_id: register again")

    def token(self, form: dict) -> dict:
        held: list[str] = []
        taking: list[str] = []
        try:
            return self._token(form, held, taking)
        finally:
            with self.lock:
                # Still reserved by this call: it refused the token, so the token is consumed. A token that
                # was put back or claimed left `taking`: another call may hold it by now.
                for k in taking:
                    if self._taking.pop(k, None) is not None:
                        self._dirty = True
                self._released.notify_all()
                for t in held:   # issued, put back, or dropped: _end_dropped tells which
                    self._inflight[t] -= 1
                    if not self._inflight[t]:
                        del self._inflight[t]
                    self._dropped.append(t)
            self._end_dropped()

    def _hold(self, entry: dict | None, held: list[str]) -> None:
        """Count the sign-in of a popped code or refresh token as in use until token() ends. The caller
        holds the lock."""
        if entry and entry.get("tid"):
            self._inflight[entry["tid"]] = self._inflight.get(entry["tid"], 0) + 1
            held.append(entry["tid"])

    def _token(self, form: dict, held: list[str], taking: list[str]) -> dict:
        # A JSON body may hold any type; every field used here is text (null = left out).
        form = {k: form[k] for k in TOKEN_FIELDS if form.get(k) is not None}
        for k, v in form.items():
            try:
                v.encode()          # half of a surrogate pair is a str that has no bytes
            except (AttributeError, UnicodeEncodeError):
                raise OAuthError(400, "invalid_request", f"{k} must be a text value") from None
        grant = form.get("grant_type")
        if grant in ("authorization_code", "refresh_token"):
            self._known_client(form)
        if grant == "authorization_code":
            with self.lock:
                self._expire()
                entry = self.codes.pop(form.get("code", ""), None)  # single use, even on failure
                self._hold(entry, held)
            if not entry:
                raise OAuthError(400, "invalid_grant", "unknown or expired code")
            if form.get("client_id") and form["client_id"] != entry["client_id"]:
                raise OAuthError(400, "invalid_grant", "code was issued to another client")
            if form.get("redirect_uri", entry["redirect_uri"]) != entry["redirect_uri"]:
                raise OAuthError(400, "invalid_grant", "redirect_uri does not match")
            if b64url_sha256(form.get("code_verifier", "")) != entry["challenge"]:
                raise OAuthError(400, "invalid_grant", "PKCE verification failed")
            try:
                return self._issue(entry["token"], entry["client_id"], entry.get("user", ""))
            except OAuthError as e:
                if e.status == 503:   # only the save failed: the code is good for another try
                    with self.lock:
                        if entry["client_id"] in self.clients and entry["exp"] >= self.now():
                            self.codes[form.get("code", "")] = entry
                raise
        if grant == "refresh_token" and self._pg():
            return self._refresh_pg(form, held)
        if grant == "refresh_token":
            rt = form.get("refresh_token", "")
            key = _sha(rt)
            with self.lock:
                self._expire()
                # Another call holds this token and asks the permission webhook: wait for its end, then
                # this call is the second session of the overlap (or takes the token that call put back).
                deadline = time.monotonic() + TAKING_WAIT
                while key in self._taking and time.monotonic() < deadline:
                    self._released.wait(max(0.01, deadline - time.monotonic()))
                if key in self._taking:
                    raise OAuthError(503, "temporarily_unavailable",
                                     "another refresh of this token is in progress: try again")
                entry = self.refresh.pop(key, None)  # rotated on use
                if entry is not None:
                    self._taking[key] = entry         # on disk as before until the new pair is
                    taking.append(key)
                self._hold(entry, held)
                used = None if entry else self.spent.get(key)
                self._hold(used, held)
            if not entry:
                if used:
                    return self._used_again(key, dict(used), rt, form)
                raise OAuthError(400, "invalid_grant", "unknown refresh token")
            if form.get("client_id") and form["client_id"] != entry["client_id"]:
                raise OAuthError(400, "invalid_grant", "refresh token was issued to another client")
            token = _unseal(entry["sealed"], rt)
            if token is None:
                raise OAuthError(400, "invalid_grant", "the refresh token cannot be read: sign in again")
            with self.lock:
                self._plain[entry["tid"]] = token
            try:
                self.check_token(token)
            except Exception as e:  # noqa: BLE001
                if getattr(e, "status", None) in (401, 403):  # expired or revoked: sign in again
                    raise OAuthError(400, "invalid_grant", "the API token expired: sign in again") from None
                # The permission webhook is down (503) or broke: the refresh token stays for the next try.
                with self.lock:
                    taking.remove(key)
                    if self._taking.pop(key, None) is not None and entry["client_id"] in self.clients:
                        self.refresh[key] = entry
                    self._released.notify_all()
                raise OAuthError(503, "temporarily_unavailable",
                                 "the sign-in service is not available: try again later") from None
            self._seen(entry["client_id"], entry.get("user", ""))
            return self._issue(token, entry["client_id"], entry.get("user", ""), replaces=entry.get("at"),
                               used=(key, entry), owner=taking)
        raise OAuthError(400, "unsupported_grant_type", "use authorization_code or refresh_token")

    def _used_again(self, key: str, used: dict, rt: str, form: dict) -> dict:
        """A refresh token that was used before comes again. Inside ROTATE_OVERLAP it is a second session
        of the same client that read the stored token a moment before the first one replaced it: it gets
        a pair of its own, at most OVERLAP_PAIRS times, after the same check of the token behind it.
        Later, or from another client, or for a sign-in that ended, somebody holds a copy of an old token
        (the client, or a thief who took it): every token of that sign-in ends, and the person signs in
        again. The end is on disk before the answer; when it cannot be saved, it is undone (503)."""
        same_client = not form.get("client_id") or form["client_id"] == used["client_id"]
        if (same_client and used.get("sealed") and not used.get("ended")
                and self.now() - used["when"] <= ROTATE_OVERLAP):
            token = _unseal(used["sealed"], rt)
            if token is not None:
                with self.lock:
                    live = self.spent.get(key)
                    pairs = (live or {}).get("pairs", 0)
                    if live is None or live.get("ended") or pairs >= OVERLAP_PAIRS:
                        raise OAuthError(400, "invalid_grant", "this refresh token was used before: sign in again")
                    live["pairs"] = pairs + 1
                    self._dirty = True
                try:
                    self.check_token(token)
                except Exception as e:  # noqa: BLE001
                    if getattr(e, "status", None) in (401, 403):
                        raise OAuthError(400, "invalid_grant", "the API token expired: sign in again") from None
                    raise OAuthError(503, "temporarily_unavailable",
                                     "the sign-in service is not available: try again later") from None
                return self._issue(token, used["client_id"], used.get("user", ""), overlap=key)
        client = self.clients.get(used["client_id"], {})
        if REUSE != "log":
            with self.lock:
                taken = [(table, k, table.pop(k)) for table in (self.refresh, self._taking, self.access)
                         for k in [k for k, v in table.items() if v["tid"] == used["tid"]]]
                marks = [(v, v.pop("sealed", None)) for v in self.spent.values()
                         if v["tid"] == used["tid"] and not v.get("ended")]
                for v, _ in marks:
                    v["ended"] = True          # no overlap pair for this sign-in any more
                self._dirty = True
                try:
                    self._save_tokens(strict=True)
                except OSError:
                    for table, k, v in taken:
                        table[k] = v
                    for v, sealed in marks:
                        del v["ended"]
                        if sealed is not None:
                            v["sealed"] = sealed
                    raise OAuthError(503, "temporarily_unavailable",
                                     "the change cannot be saved on the server: try again later") from None
                self._released.notify_all()
                self._dropped.extend(v["tid"] for _, _, v in taken)
                self._dropped.append(used["tid"])
        self._event(used.get("user") or "?", "refresh token used twice",
                    f"{str(client.get('client_name') or used['client_id'])[:60]}: "
                    + ("only logged" if REUSE == "log" else "the sign-in ended"))
        raise OAuthError(400, "invalid_grant", "this refresh token was used before: sign in again")

    def _issue(self, token: str, client_id: str, user: str = "", replaces: str | None = None,
               used: tuple[str, dict] | None = None, owner: list[str] | None = None,
               overlap: str | None = None) -> dict:
        """A new access token that ends after TOKEN_TTL, and a refresh token (no end when REFRESH_DAYS
        is 0). An entry is kept under the SHA-256 of its token, with the token behind it sealed. The client
        must still exist under the lock: one revoked while the refresh asked the permission webhook gets
        nothing. `replaces` is the SHA-256 of the access token a refresh supersedes: it ends after
        ROTATE_OVERLAP. `used` is the refresh token this call consumed (its key and entry): it goes to
        `spent`; `owner` is the caller's list of reservations in `_taking`, which loses that key here.
        `overlap` is the key of the used token an overlap pair is made for: its sign-in must not have
        ended while the permission webhook was asked. A client keeps at most TOKENS_PER_CLIENT access and refresh tokens; the oldest go first.
        The change is saved before the answer; when the save fails, it is undone and the client gets 503."""
        if self._pg():
            return self._issue_pg(token, client_id, user, replaces, used, overlap)
        rt = secrets.token_urlsafe(32)
        at = ACCESS_PREFIX + secrets.token_urlsafe(32)
        rkey, akey, tid = _sha(rt), _sha(at), _sha(token)
        with self.lock:
            self._expire()
            if client_id not in self.clients:
                raise OAuthError(401, "invalid_client", "the client was revoked: register again")
            if overlap is not None and (self.spent.get(overlap) or {"ended": True}).get("ended"):
                raise OAuthError(400, "invalid_grant", "this sign-in ended: sign in again")
            taken = self._taking.pop(used[0], None) if used is not None else None
            if used is not None:
                if owner is not None and used[0] in owner:
                    owner.remove(used[0])
                self._released.notify_all()
                if taken is None:   # ended while the permission webhook was asked: nothing is changed
                    raise OAuthError(400, "invalid_grant", "this sign-in ended: sign in again")
            now = self.now()
            old = self.access.get(replaces or "")
            old_exp = old["exp"] if old is not None else None
            if old is not None:
                old["exp"] = min(old["exp"], now + ROTATE_OVERLAP)
            pruned = []
            for table in (self.access, self.refresh):
                mine = sorted((v.get("created", v.get("exp", 0)), k) for k, v in table.items()
                              if v["client_id"] == client_id)
                for _, k in mine[:max(0, len(mine) - TOKENS_PER_CLIENT + 1)]:
                    pruned.append((table, k, table.pop(k)))
            self.refresh[rkey] = {"sealed": _seal(token, rt), "tid": tid, "client_id": client_id, "user": user,
                                  "at": akey, "created": now}
            if REFRESH_DAYS > 0:
                self.refresh[rkey]["exp"] = now + REFRESH_DAYS * 86400
            self.access[akey] = {"sealed": _seal(token, at), "tid": tid, "client_id": client_id, "created": now,
                                 "exp": now + TOKEN_TTL}
            if used is not None:
                self.spent[used[0]] = {"tid": tid, "client_id": client_id, "user": user, "when": now,
                                       "sealed": used[1]["sealed"]}
            self._plain[tid] = token
            self._dirty = True
            try:
                self._save_tokens(strict=True)
            except OSError:
                del self.refresh[rkey], self.access[akey]
                for table, k, v in pruned:
                    table[k] = v
                if old is not None:
                    old["exp"] = old_exp
                if used is not None:              # the client can try again with the token it has
                    self.spent.pop(used[0], None)
                    self.refresh[used[0]] = used[1]
                raise OAuthError(503, "temporarily_unavailable",
                                 "the sign-in cannot be saved on the server: try again later") from None
            self._dropped.extend(v["tid"] for _, _, v in pruned)
        return {"access_token": at, "token_type": "Bearer", "expires_in": TOKEN_TTL,
                "refresh_token": rt}

    def resolve(self, access_token: str) -> str | None:
        """The login webhook's token behind an access token of this server, or None when it is unknown,
        ended or its client was revoked."""
        if self._pg():
            return self._resolve_pg(access_token)
        with self.lock:
            entry = self.access.get(_sha(access_token))
            if entry is None or entry["exp"] < self.now() or entry["client_id"] not in self.clients:
                return None
            token = self._plain.get(entry["tid"])
            if token is None:
                token = _unseal(entry["sealed"], access_token)
                if token is not None:
                    self._plain[entry["tid"]] = token
            return token


    # ------------------------------------------------------------------ Postgres: the rows decide
    # With KI_DATABASE_URL several processes share the rows. Each decision that matters for security reads
    # or changes the rows in one statement or one transaction, without self.lock; memory is a cache of what
    # this process saw, updated after the database answered.
    #
    # Locks, always in this order: the advisory lock of the sign-in (_tid_lock), then the client row
    # (FOR UPDATE), then token rows. One upstream token can stand behind several clients and sign-ins (the
    # users plugin gives a token back unchanged when it is typed as the password), so `tid` is the unit: a
    # new pair (every grant), the end of a sign-in, the sealing of a legacy row and the claim of a pending
    # logout take its lock first. A revoke knows no tid up front and takes the client row only; it never
    # waits for a tid lock, so no call waits in the reverse order. The client row lock also keeps the count
    # of the tokens of a client and the insert of a pair together. The lease of a refresh token (`taking`)
    # is a single UPDATE outside those transactions, and the sweep skips rows that others hold.

    @staticmethod
    def _tid_lock(db, tid: str) -> None:
        """Inside the caller's transaction: the advisory lock of the sign-in `tid`, the first lock taken."""
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended('ki-oauth-tid:' || current_schema() || ':' "
                   "|| %s, 0))", (tid,))

    def _invalidate(self, keys=()) -> None:
        """Drop cached rows; the caller holds the lock. A read of the database that started before this
        does not put its row into the cache (_resolve_pg compares _inval_gen)."""
        self._inval_gen += 1
        for k in keys:
            self.refresh.pop(k, None)
            self.access.pop(k, None)
            self._checked.pop(k, None)

    def _queue_logouts(self, db, tids) -> None:
        """Inside the caller's transaction: a pending upstream logout (table oauth_logouts) for each sign-in
        that no refresh or access row holds any more. The rows were deleted in the same transaction."""
        tids = sorted({t for t in tids if t})
        if tids:
            db.execute("INSERT INTO oauth_logouts (tid) SELECT t FROM unnest(%s::text[]) AS t WHERE NOT EXISTS "
                       "(SELECT 1 FROM oauth_tokens WHERE kind IN ('refresh', 'access') AND data->>'tid' = t) "
                       "ON CONFLICT (tid) DO NOTHING", (tids,))
            self._logout_hint = True

    def _take_pg(self, key: str, owner: str, now: float) -> tuple[dict | None, dict | None, bool]:
        """Take the refresh token `key` for this call: its row gets the lease `taking` = owner until
        now + TAKING_WAIT. A lease whose time passed (its owner died) is taken over. -> (entry, None, False)
        when taken; (None, spent entry or None, False) when there is no live row; (None, None, True) when
        another call holds it. Raises OSError."""
        import pg_state
        with pg_state.session() as db:
            row = db.execute(
                "UPDATE oauth_tokens SET data = data || jsonb_build_object('taking', %s::text, "
                f"'taking_until', %s::float8) WHERE kind = 'refresh' AND key = %s "
                f"AND coalesce({_num('exp')}, 'Infinity'::numeric) >= %s::numeric AND NOT {_LEASED} "
                "RETURNING data", (owner, now + TAKING_WAIT, key, now, now)).fetchone()
            if row is not None:
                entry = row[0]
                if (isinstance(entry, dict) and isinstance(entry.get("sealed"), str)
                        and isinstance(entry.get("tid"), str) and isinstance(entry.get("client_id"), str)):
                    return entry, None, False
                db.execute("DELETE FROM oauth_tokens WHERE kind = 'refresh' AND key = %s", (key,))
                return None, None, False          # a broken row opens nothing
            other = db.execute(f"SELECT coalesce({_num('exp')}, 'Infinity'::numeric) >= %s::numeric "
                               "FROM oauth_tokens WHERE kind = 'refresh' AND key = %s", (now, key)).fetchone()
            if other is not None:
                return None, None, bool(other[0])  # live and leased: busy; ended: unknown
            row = db.execute("SELECT data FROM oauth_tokens WHERE kind = 'spent' AND key = %s", (key,)).fetchone()
        used = row[0] if row else None
        if not (isinstance(used, dict) and isinstance(used.get("tid"), str) and _finite(used.get("when"))
                and used["when"] >= now - spent_days() * 86400):
            used = None
        return None, used, False

    def _let_go_pg(self, key: str, owner: str, consumed: bool, tid: str = "") -> None:
        """End the lease of this call on a refresh token. `consumed` (the token was refused) deletes the row
        and queues the upstream logout of its sign-in when nothing else holds it; a failure raises OSError and
        changes nothing, in the database or in memory: the token stays refused, by the next call after the
        lease ends. Else the token is free for the next try; a database that does not answer then leaves
        the lease, which ends after TAKING_WAIT."""
        import pg_state
        if not consumed:
            try:
                with pg_state.session() as db:
                    db.execute("UPDATE oauth_tokens SET data = data - 'taking' - 'taking_until' "
                               "WHERE kind = 'refresh' AND key = %s AND data->>'taking' = %s", (key, owner))
            except OSError:
                pass
            return
        with pg_state.session() as db, db.transaction():
            db.execute("DELETE FROM oauth_tokens WHERE kind = 'refresh' AND key = %s AND data->>'taking' = %s",
                       (key, owner))
            self._queue_logouts(db, [tid])
        with self.lock:
            self._invalidate([key])

    def _refuse_pg(self, key: str, owner: str, tid: str, status: int, error: str, text: str):
        """Consume the leased token and raise the refusal; 503 when the deletion cannot be saved."""
        try:
            self._let_go_pg(key, owner, consumed=True, tid=tid)
        except OSError:
            raise OAuthError(503, "temporarily_unavailable",
                             "the change cannot be saved on the server: try again later") from None
        raise OAuthError(status, error, text)

    def _refresh_pg(self, form: dict, held: list[str]) -> dict:
        """The refresh_token grant on the rows. The row of the token is taken with a lease of this call
        (another call, here or on another process, waits for it up to TAKING_WAIT), the permission webhook
        is asked without a transaction open, and _issue_pg swaps the row for the new pair only while the
        lease is still this call's. A token that has no row but a `spent` one was used before, here or on
        another process: _used_again_pg decides."""
        rt = form.get("refresh_token", "")
        key = _sha(rt)
        owner = secrets.token_hex(16)
        deadline = time.monotonic() + TAKING_WAIT
        pause = PG_POLL
        while True:
            try:
                entry, used, busy = self._take_pg(key, owner, self.now())
            except OSError:
                raise OAuthError(503, "temporarily_unavailable",
                                 "the sign-in store is not available: try again later") from None
            if not busy:
                break
            if time.monotonic() >= deadline:
                raise OAuthError(503, "temporarily_unavailable",
                                 "another refresh of this token is in progress: try again")
            time.sleep(pause)
            pause = min(pause * 2, 0.25)
        with self.lock:
            self._hold(entry or used, held)
            if entry is None:
                self.refresh.pop(key, None)
        if entry is None:
            if used:
                return self._used_again_pg(key, used, rt, form)
            raise OAuthError(400, "invalid_grant", "unknown refresh token")
        tid = entry["tid"]
        if form.get("client_id") and form["client_id"] != entry["client_id"]:
            self._refuse_pg(key, owner, tid, 400, "invalid_grant", "refresh token was issued to another client")
        token = _unseal(entry["sealed"], rt)
        if token is None:
            self._refuse_pg(key, owner, tid, 400, "invalid_grant", "the refresh token cannot be read: sign in again")
        with self.lock:
            self._plain[tid] = token
        try:
            self.check_token(token)
        except Exception as e:  # noqa: BLE001
            if getattr(e, "status", None) in (401, 403):  # expired or revoked: sign in again
                self._refuse_pg(key, owner, tid, 400, "invalid_grant", "the API token expired: sign in again")
            self._let_go_pg(key, owner, consumed=False)   # the webhook is down: the token stays for the next try
            raise OAuthError(503, "temporarily_unavailable",
                             "the sign-in service is not available: try again later") from None
        self._seen(entry["client_id"], entry.get("user", ""))
        try:
            return self._issue(token, entry["client_id"], entry.get("user", ""), replaces=entry.get("at"),
                               used=(key, entry))
        except OAuthError as e:
            if e.status == 503:                            # not saved: the client tries again with this token
                self._let_go_pg(key, owner, consumed=False)
            raise

    def _used_again_pg(self, key: str, used: dict, rt: str, form: dict) -> dict:
        """_used_again on the rows: `used` is the `spent` row as the database has it now, whichever process
        made it. The overlap pairs are counted in that row by _issue_pg, so they add up over every process."""
        same_client = not form.get("client_id") or form["client_id"] == used.get("client_id")
        if (same_client and isinstance(used.get("sealed"), str) and not used.get("ended")
                and self.now() - used["when"] <= ROTATE_OVERLAP):
            token = _unseal(used["sealed"], rt)
            if token is not None:
                if used.get("pairs", 0) >= OVERLAP_PAIRS:
                    raise OAuthError(400, "invalid_grant", "this refresh token was used before: sign in again")
                try:
                    self.check_token(token)
                except Exception as e:  # noqa: BLE001
                    if getattr(e, "status", None) in (401, 403):
                        raise OAuthError(400, "invalid_grant", "the API token expired: sign in again") from None
                    raise OAuthError(503, "temporarily_unavailable",
                                     "the sign-in service is not available: try again later") from None
                return self._issue(token, used["client_id"], used.get("user", ""), overlap=key)
        client = self.clients.get(used.get("client_id", ""), {})
        if REUSE != "log":
            try:
                self._end_sign_in_pg(used["tid"], used.get("client_id", ""), spent_key=key)
            except _Replaced:
                # A new sign-in with the same upstream token reset this history after the row was read: the
                # token is unknown now, and the new sign-in is not ended.
                raise OAuthError(400, "invalid_grant", "unknown refresh token") from None
            except OSError:
                raise OAuthError(503, "temporarily_unavailable",
                                 "the change cannot be saved on the server: try again later") from None
        self._event(used.get("user") or "?", "refresh token used twice",
                    f"{str(client.get('client_name') or used.get('client_id'))[:60]}: "
                    + ("only logged" if REUSE == "log" else "the sign-in ended"))
        raise OAuthError(400, "invalid_grant", "this refresh token was used before: sign in again")

    def _end_sign_in_pg(self, tid: str, client_id: str, spent_key: str | None = None) -> None:
        """End every token of the sign-in `tid` in one transaction, over all clients. The lock of the
        sign-in is taken first, so a new pair of it in the making (_issue_pg holds the same lock, for any
        client) either committed before, and its rows go here too, or it waits and then finds the sign-in
        ended. The refresh and access rows go
        (a lease in progress too), the `spent` rows are marked `ended` without their seal, and the upstream
        logout is queued. `spent_key`: the used token whose reuse ends the sign-in. Under the lock its row must
        still be there, else a new sign-in (a code) reset the history after the caller read it: then nothing
        ends and _Replaced is raised. Raises OSError; then nothing changed."""
        import pg_state
        with pg_state.session() as db, db.transaction():
            self._tid_lock(db, tid)              # a new pair of this sign-in, of any client, waits for this
            if spent_key is not None and db.execute("SELECT 1 FROM oauth_tokens WHERE kind = 'spent' AND key = %s",
                                                    (spent_key,)).fetchone() is None:
                raise _Replaced()
            db.execute("SELECT 1 FROM oauth_clients WHERE client_id = %s FOR UPDATE", (client_id,))
            gone = db.execute("DELETE FROM oauth_tokens WHERE kind IN ('refresh', 'access') AND data->>'tid' = %s "
                              "RETURNING key", (tid,)).fetchall()
            db.execute("UPDATE oauth_tokens SET data = (data - 'sealed') || '{\"ended\": true}'::jsonb "
                       "WHERE kind = 'spent' AND data->>'tid' = %s "
                       "AND coalesce(data->'ended', 'false'::jsonb) <> 'true'::jsonb", (tid,))
            self._queue_logouts(db, [tid])
        with self.lock:
            self._invalidate([k for (k,) in gone])
            for table in (self.refresh, self.access):      # rows this process saw that went elsewhere
                for k in [k for k, v in table.items() if v.get("tid") == tid]:
                    self._invalidate([k])
            for v in self.spent.values():
                if v.get("tid") == tid:
                    v.pop("sealed", None)
                    v["ended"] = True
            self._released.notify_all()

    def _issue_pg(self, token: str, client_id: str, user: str = "", replaces: str | None = None,
                  used: tuple[str, dict] | None = None, overlap: str | None = None) -> dict:
        """_issue on the rows, in one transaction under the lock of the client row (FOR UPDATE): the client
        must exist; a refresh or an overlap pair needs a sign-in that has not ended; an overlap pair counts in
        its `spent` row; the used refresh token goes only while its lease is this call's; then the old access
        token is shortened, the oldest tokens of the client go (never one under a live lease), and the new
        pair is inserted. Memory follows after the commit. Nothing is written when anything fails: 401 for a
        client that is gone, 400 for a sign-in that ended, 503 when the database does not answer.

        Every path first takes the lock of the sign-in (_tid_lock). A code (authorization_code) is a new
        sign-in: the users plugin may give the same upstream token again, so its `tid` can be one that ended.
        The code path deletes the `spent` rows of that tid first (their tokens then read as unknown, still a
        refusal; the sweep picks spent rows with SKIP LOCKED, so this never waits on it), issues, and deletes
        the pending logout of the tid as its last statement. The refresh and overlap paths refuse an ended tid.
        The count of the tokens of the client includes rows under a lease; only rows without a live lease
        are pruned, and when that leaves no room the answer is 503 (try again)."""
        import pg_state
        from psycopg.types.json import Jsonb
        rt = secrets.token_urlsafe(32)
        at = ACCESS_PREFIX + secrets.token_urlsafe(32)
        rkey, akey, tid = _sha(rt), _sha(at), _sha(token)
        now = self.now()
        fresh_r = {"sealed": _seal(token, rt), "tid": tid, "client_id": client_id, "user": user, "at": akey,
                   "created": now}
        if REFRESH_DAYS > 0:
            fresh_r["exp"] = now + REFRESH_DAYS * 86400
        fresh_a = {"sealed": _seal(token, at), "tid": tid, "client_id": client_id, "created": now,
                   "exp": now + TOKEN_TTL}
        spent = pairs = None
        pruned: list[str] = []
        gone = False
        stamp = time.monotonic()             # before the commit: the cache may only be older than the truth
        with self.lock:
            gen = self._inval_gen
        try:
            with pg_state.session() as db, db.transaction():
                self._tid_lock(db, tid)
                if db.execute("SELECT 1 FROM oauth_clients WHERE client_id = %s FOR UPDATE",
                              (client_id,)).fetchone() is None:
                    gone = True
                    raise OAuthError(401, "invalid_client", "the client was revoked: register again")
                if used is None and overlap is None:          # a code: a new sign-in
                    db.execute("DELETE FROM oauth_tokens WHERE kind = 'spent' AND data->>'tid' = %s", (tid,))
                elif db.execute("SELECT 1 FROM oauth_tokens WHERE kind = 'spent' AND data->>'tid' = %s "
                                "AND data->'ended' = 'true'::jsonb LIMIT 1", (tid,)).fetchone():
                    raise OAuthError(400, "invalid_grant", "this sign-in ended: sign in again")
                if overlap is not None:
                    row = db.execute("SELECT data FROM oauth_tokens WHERE kind = 'spent' AND key = %s FOR UPDATE",
                                     (overlap,)).fetchone()
                    live = row[0] if row and isinstance(row[0], dict) else None
                    if live is None or live.get("ended"):
                        raise OAuthError(400, "invalid_grant", "this sign-in ended: sign in again")
                    pairs = (live.get("pairs") if isinstance(live.get("pairs"), int) else 0) + 1
                    if pairs > OVERLAP_PAIRS:
                        raise OAuthError(400, "invalid_grant", "this refresh token was used before: sign in again")
                    db.execute("UPDATE oauth_tokens SET data = jsonb_set(data, '{pairs}', to_jsonb(%s::int)) "
                               "WHERE kind = 'spent' AND key = %s", (pairs, overlap))
                if used is not None:
                    if db.execute("DELETE FROM oauth_tokens WHERE kind = 'refresh' AND key = %s "
                                  "AND data->>'taking' = %s RETURNING 1",
                                  (used[0], used[1].get("taking"))).fetchone() is None:
                        # Ended, revoked or pruned while the permission webhook was asked.
                        raise OAuthError(400, "invalid_grant", "this sign-in ended: sign in again")
                    spent = {"tid": tid, "client_id": client_id, "user": user, "when": now,
                             "sealed": used[1]["sealed"]}
                    db.execute("INSERT INTO oauth_tokens (kind, key, data) VALUES ('spent', %s, %s) "
                               "ON CONFLICT (kind, key) DO UPDATE SET data = EXCLUDED.data", (used[0], Jsonb(spent)))
                if replaces:
                    db.execute("UPDATE oauth_tokens SET data = jsonb_set(data, '{exp}', to_jsonb(%s::float8)) "
                               f"WHERE kind = 'access' AND key = %s AND coalesce({_num('exp')} > %s::numeric, false)",
                               (now + ROTATE_OVERLAP, replaces, now + ROTATE_OVERLAP))
                dropped: list[str] = []
                for kind in ("access", "refresh"):
                    count = db.execute("SELECT count(*) FROM oauth_tokens WHERE kind = %s AND data->>'client_id' = %s",
                                       (kind, client_id)).fetchone()[0]
                    need = max(0, count - TOKENS_PER_CLIENT + 1)
                    free = db.execute(
                        "SELECT key FROM oauth_tokens WHERE kind = %s AND data->>'client_id' = %s "
                        f"AND NOT {_LEASED} ORDER BY coalesce({_num('created')}, {_num('exp')}, 0), key LIMIT %s",
                        (kind, client_id, now, need)).fetchall() if need else []
                    for (k,) in free:
                        row = db.execute(f"DELETE FROM oauth_tokens WHERE kind = %s AND key = %s AND NOT {_LEASED} "
                                         "RETURNING data->>'tid'", (kind, k, now)).fetchone()
                        if row is not None:
                            pruned.append(k)
                            dropped.append(row[0])
                            need -= 1
                    if need > 0:                  # the rest are refreshes in progress: they end in seconds
                        raise OAuthError(503, "temporarily_unavailable",
                                         "too many refreshes of this client are in progress: try again")
                db.execute("INSERT INTO oauth_tokens (kind, key, data) VALUES ('refresh', %s, %s), ('access', %s, %s)",
                           (rkey, Jsonb(fresh_r), akey, Jsonb(fresh_a)))
                self._queue_logouts(db, dropped)
                if used is None and overlap is None:
                    # Last, after every token row: the sweep never waits for token rows (SKIP LOCKED) but may
                    # wait to insert this logout key. Deleted earlier, this call would hold the key while it
                    # waits for a token row the sweep holds: a deadlock. A leased row goes too.
                    db.execute("DELETE FROM oauth_logouts WHERE tid = %s", (tid,))
        except OSError:
            raise OAuthError(503, "temporarily_unavailable",
                             "the sign-in cannot be saved on the server: try again later") from None
        except OAuthError:
            if gone:
                with self.lock:
                    if self.clients.pop(client_id, None) is not None:
                        self._pg_saved.pop(client_id, None)
                        self._clients_gen += 1
            raise
        with self.lock:
            self._expire()
            if used is not None:
                self.refresh.pop(used[0], None)
                self.spent[used[0]] = spent
            if overlap is not None and overlap in self.spent:
                self.spent[overlap]["pairs"] = pairs
            old = self.access.get(replaces or "")
            if old is not None and _finite(old.get("exp")):
                old["exp"] = min(old["exp"], now + ROTATE_OVERLAP)
            clean = self._inval_gen == gen   # nothing was ended or dropped meanwhile: the cache may hold the pair
            if pruned:
                self._invalidate(pruned)
            if clean:
                self.refresh[rkey] = fresh_r
                self.access[akey] = fresh_a
                self._checked[akey] = stamp
            self._plain[tid] = token
        return {"access_token": at, "token_type": "Bearer", "expires_in": TOKEN_TTL, "refresh_token": rt}

    def _fetch_access_pg(self, key: str) -> dict | None:
        """The row of the access token `key` while its client is registered, else None. Runs without the
        lock. Raises OSError."""
        import pg_state
        with pg_state.session() as db:
            row = db.execute("SELECT t.data FROM oauth_tokens t JOIN oauth_clients c "
                             "ON c.client_id = t.data->>'client_id' WHERE t.kind = 'access' AND t.key = %s",
                             (key,)).fetchone()
        return row[0] if row else None

    def _resolve_pg(self, access_token: str) -> str | None:
        """resolve on the rows: an access token this process checked less than PG_RECHECK seconds ago is
        answered from memory, any other is read from the database (a token made on another process, a
        revoke or an end of the sign-in there). The time of a check is taken before the read, and a row read
        while this process dropped cached rows is not put into the cache. When the database does not answer,
        memory answers only for a token whose last good check is younger than PG_OUTAGE_GRACE; a failed
        read is no check."""
        key = _sha(access_token)
        with self.lock:
            entry = self.access.get(key)
            checked = self._checked.get(key)
        known = entry is not None and checked is not None and time.monotonic() - checked < PG_RECHECK
        if not known:
            for _ in range(2):           # a read during which cached rows were dropped is read once more
                with self.lock:
                    gen = self._inval_gen
                stamp = time.monotonic()
                try:
                    row = self._fetch_access_pg(key)
                except OSError:
                    # The outage: the last state this process checked, measured after the failed read, and
                    # only while nothing dropped cached rows meanwhile and the entry is still the cached one.
                    if entry is None or checked is None or time.monotonic() - checked >= PG_OUTAGE_GRACE:
                        return None
                    with self.lock:
                        if (self._inval_gen != gen or self.access.get(key) is not entry
                                or self._checked.get(key) != checked):
                            return None
                    known = True
                    break
                with self.lock:
                    if row is None:
                        self._invalidate([key])
                        return None
                    if self._inval_gen == gen:
                        self.access[key] = row
                        self._checked[key] = stamp
                        entry = row
                        break
            else:
                return None              # dropped again during the second read: no answer from a stale row
        if not (isinstance(entry, dict) and _finite(entry.get("exp"))
                and isinstance(entry.get("sealed"), str) and isinstance(entry.get("tid"), str)):
            return None
        if entry["exp"] < self.now():
            return None
        with self.lock:
            if known and entry.get("client_id") not in self.clients:
                return None
            token = self._plain.get(entry["tid"])
        if token is None:
            token = _unseal(entry["sealed"], access_token)
            if token is not None:
                with self.lock:
                    self._plain[entry["tid"]] = token
        return token

    def _revoke_pg(self, client_id: str) -> bool:
        """revoke on the rows: the client row first (a pair in the making holds it FOR UPDATE: this waits for
        it, and its rows then go too), then every token row of the client and the queue of their upstream
        logouts, in one transaction. Memory follows after the commit. Raises OSError; then nothing is
        revoked."""
        had = self._save_clients(revoke=client_id)
        with self.lock:
            known = self.clients.pop(client_id, None) is not None
            self._pg_saved.pop(client_id, None)
            self._clients_gen += 1
            for t in [t for t, v in self.txns.items() if v["client_id"] == client_id]:
                del self.txns[t]
            codes = [self.codes.pop(k) for k in [k for k, v in self.codes.items() if v["client_id"] == client_id]]
            for table in (self.refresh, self.access, self.spent):
                for k in [k for k, v in table.items() if v.get("client_id") == client_id]:
                    del table[k]
                    self._checked.pop(k, None)
            self._invalidate()
            self._dropped.extend(v["tid"] for v in codes)
            self._released.notify_all()
        self._end_dropped()
        return had or known

    def _delete_client_pg(self, client_id: str) -> bool:
        """The transaction of _revoke_pg. -> the client had a row."""
        import pg_state
        with pg_state.session() as db, db.transaction():
            had = db.execute("DELETE FROM oauth_clients WHERE client_id = %s RETURNING 1",
                             (client_id,)).fetchone() is not None
            if had or client_id in self.clients:
                rows = db.execute("DELETE FROM oauth_tokens WHERE data->>'client_id' = %s AND kind <> 'spent' "
                                  "RETURNING data->>'tid'", (client_id,)).fetchall()
                db.execute("DELETE FROM oauth_tokens WHERE data->>'client_id' = %s AND kind = 'spent'", (client_id,))
                self._queue_logouts(db, [t for (t,) in rows])
            if had:
                pg_state.bump(db, "oauth_clients")
        return had

    def _register_pg(self, client: dict) -> bool:
        """register on the rows, without self.lock, under a database lock of its own: unused clients older
        than CLIENT_DAYS go, a full list loses its oldest unused client, and the count is taken in the same
        transaction as the insert, so two processes never pass MAX_CLIENTS together. -> registered (False:
        the list is full). Raises OSError; then nothing changed. Memory follows after the commit."""
        import pg_state
        from psycopg.types.json import Jsonb
        unused = "coalesce(data->'users', '{}'::jsonb) = '{}'::jsonb"
        issued = _num("client_id_issued_at")
        with pg_state.session() as db, db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(hashtext('ki-oauth-register:' || current_schema()))")
            removed = [r[0] for r in db.execute(
                f"DELETE FROM oauth_clients WHERE {unused} AND coalesce({issued}, 0) < %s::numeric RETURNING client_id",
                (self.now() - CLIENT_DAYS * 86400,))]
            count = db.execute("SELECT count(*) FROM oauth_clients").fetchone()[0]
            if count >= MAX_CLIENTS:
                oldest = db.execute(f"DELETE FROM oauth_clients WHERE client_id = (SELECT client_id FROM oauth_clients "
                                    f"WHERE {unused} ORDER BY coalesce({issued}, 0), client_id LIMIT 1) "
                                    "RETURNING client_id").fetchall()
                removed += [r[0] for r in oldest]
                count -= len(oldest)
            full = count >= MAX_CLIENTS
            if not full:
                db.execute("INSERT INTO oauth_clients (client_id, data) VALUES (%s, %s)",
                           (client["client_id"], Jsonb(client)))
            if removed or not full:
                pg_state.bump(db, "oauth_clients")
        with self.lock:
            for cid in removed:
                self.clients.pop(cid, None)
                self._pg_saved.pop(cid, None)
            if not full:
                self.clients[client["client_id"]] = client
                self._pg_saved[client["client_id"]] = json.dumps(client, sort_keys=True)
            self._clients_gen += 1
        return not full

    def _convert_legacy_pg(self, rows: dict) -> None:
        """Seal the rows of the format before sealing, one transaction per row. `rows` maps (kind, key) to
        the row as this process read it. A row is replaced only when it is still there unchanged (DELETE ...
        WHERE data = the row read): a row that another process changed or deleted meanwhile (a sign-in it
        ended) is never written back from memory. A refresh row becomes a sealed row under the SHA-256 of
        its token, under the lock of that sign-in; it only goes when that sign-in ended (a `spent` row marked
        `ended`, or a pending logout). An access or spent row in the open cannot be sealed and goes, as in
        the file."""
        import pg_state
        from psycopg.types.json import Jsonb
        for (kind, key), v in rows.items():
            try:
                with pg_state.session() as db, db.transaction():
                    plain = v.get("token") if kind == "refresh" and isinstance(v.get("token"), str) else ""
                    ended = False
                    if plain:
                        tid = _sha(plain)
                        self._tid_lock(db, tid)
                        # An end of this sign-in missed the row (it had no tid): it goes, nothing replaces it.
                        ended = db.execute(
                            "SELECT EXISTS (SELECT 1 FROM oauth_tokens WHERE kind = 'spent' AND data->>'tid' = %s "
                            "AND data->'ended' = 'true'::jsonb) OR EXISTS (SELECT 1 FROM oauth_logouts "
                            "WHERE tid = %s)", (tid, tid)).fetchone()[0]
                    if db.execute("DELETE FROM oauth_tokens WHERE kind = %s AND key = %s AND data = %s "
                                  "RETURNING 1", (kind, key, Jsonb(v))).fetchone() is None:
                        continue
                    if plain and not ended:
                        sealed = {**{x: y for x, y in v.items() if x != "token"},
                                  "sealed": _seal(v["token"], key), "tid": _sha(v["token"])}
                        db.execute("INSERT INTO oauth_tokens (kind, key, data) VALUES ('refresh', %s, %s) "
                                   "ON CONFLICT (kind, key) DO NOTHING", (_sha(key), Jsonb(sealed)))
            except OSError as e:
                print(f"oauth: cannot seal a token row of the format before sealing: {e}", flush=True)

    def _logouts_pg(self) -> None:
        """Run the pending upstream logouts of the table oauth_logouts, the ones of any process: on_drop with
        the token when this process knows it, else on_drop_tid.

        Each row is claimed in a short transaction under the lock of its sign-in (_tid_lock): when a refresh
        or access row holds the tid again, the pending row goes without a logout; else the row gets a lease of
        this worker (`claimed_by`, `claimed_until` = now + LOGOUT_LEASE) and the transaction commits. The
        callback runs after the commit, with no transaction open. Only after it returned without an error is
        the row deleted. A failure releases the lease with tries + 1; when even that cannot be written (the
        database is down), the lease runs out and another worker takes the row. So a logout is never lost; it
        may run twice, which ends nothing more.

        Known limit: a new sign-in with the same upstream token can come between the claim and the callback.
        That sign-in then ends upstream too and the person signs in again: the error fails closed. A code
        deletes the pending row of its tid, leased or not. A process with no callback at all has no upstream
        logout to do: it only deletes the rows. Without self.lock; a database that does not answer is tried
        again later."""
        now = time.monotonic()
        if not self._logout_hint and now - self._logouts_run < PG_RECHECK:
            return
        self._logout_hint, self._logouts_run = False, now
        import pg_state
        owner = secrets.token_hex(16)
        try:
            with pg_state.session() as db:
                tids = [r[0] for r in db.execute(
                    "SELECT tid FROM oauth_logouts WHERE claimed_until IS NULL OR claimed_until < now() "
                    "ORDER BY since LIMIT 100")]
        except OSError:
            self._logout_hint = True
            return
        for tid in tids:
            with self.lock:
                if tid in self._inflight or any(v["tid"] == tid for v in self.codes.values()):
                    continue
                token = self._plain.get(tid)
            if not token and self.on_drop_tid is None and self.on_drop is not None:
                continue                      # only the token itself can end it: a process that saw it will
            try:
                with pg_state.session() as db, db.transaction():
                    self._tid_lock(db, tid)
                    if db.execute("SELECT EXISTS (SELECT 1 FROM oauth_tokens WHERE kind IN ('refresh', 'access') "
                                  "AND data->>'tid' = %s)", (tid,)).fetchone()[0]:
                        db.execute("DELETE FROM oauth_logouts WHERE tid = %s", (tid,))
                        continue              # a sign-in holds it again: no logout
                    claim = db.execute(
                        "UPDATE oauth_logouts SET claimed_by = %s, claimed_until = now() + make_interval(secs => %s) "
                        "WHERE tid = %s AND (claimed_until IS NULL OR claimed_until < now()) RETURNING 1",
                        (owner, LOGOUT_LEASE, tid)).fetchone()
            except OSError:
                self._logout_hint = True
                return
            if claim is None:
                continue                      # another worker holds it, or it is gone
            try:
                if token and self.on_drop is not None:
                    self.on_drop(token)
                elif self.on_drop_tid is not None:
                    self.on_drop_tid(tid)
            except Exception:  # noqa: BLE001 — release the lease; when that fails too, the lease runs out
                with contextlib.suppress(OSError), pg_state.session() as db:
                    db.execute("UPDATE oauth_logouts SET claimed_by = NULL, claimed_until = NULL, tries = tries + 1 "
                               "WHERE tid = %s AND claimed_by = %s", (tid, owner))
                continue
            try:
                with pg_state.session() as db:
                    db.execute("DELETE FROM oauth_logouts WHERE tid = %s AND claimed_by = %s", (tid, owner))
            except OSError:
                continue                      # done upstream; the lease runs out and the logout runs again
            with self.lock:
                self._plain.pop(tid, None)

    def _sweep_pg(self) -> None:
        """Every PG_SWEEP seconds: delete the rows that ended (the clean-up that _expire does in memory) and
        queue their upstream logout, delete the used refresh tokens past KI_OAUTH_SPENT_DAYS, and take the
        seal off a used refresh token past the overlap. Three transactions; each picks its rows with FOR
        UPDATE SKIP LOCKED, so the sweep never waits for a row that a new pair or an end holds (no deadlock)
        and leaves such a row to the next sweep. Without self.lock; a database that does not answer is tried
        again on a later call."""
        if time.monotonic() - self._swept < PG_SWEEP:
            return
        self._swept = time.monotonic()
        import pg_state
        now = self.now()
        pick = "(kind, key) IN (SELECT kind, key FROM oauth_tokens WHERE {} FOR UPDATE SKIP LOCKED)"
        rows: list = []
        try:
            with pg_state.session() as db, db.transaction():
                rows = db.execute("DELETE FROM oauth_tokens WHERE " + pick.format(
                    f"kind IN ('refresh', 'access') AND {_num('exp')} < %s::numeric") + " RETURNING key, data->>'tid'",
                    (now,)).fetchall()
                self._queue_logouts(db, [t for _, t in rows])
            with pg_state.session() as db, db.transaction():
                db.execute("DELETE FROM oauth_tokens WHERE " + pick.format(
                    f"kind = 'spent' AND {_num('when')} < %s::numeric"), (now - spent_days() * 86400,))
            with pg_state.session() as db, db.transaction():
                db.execute("UPDATE oauth_tokens SET data = data - 'sealed' WHERE " + pick.format(
                    f"kind = 'spent' AND data ? 'sealed' AND {_num('when')} < %s::numeric"), (now - ROTATE_OVERLAP,))
        except OSError:
            self._swept = 0.0               # a later call tries again; what committed already stays
        if rows:
            with self.lock:
                self._invalidate([k for k, _ in rows])


class _Replaced(Exception):
    """_end_sign_in_pg: the used token that triggered the end has no row any more (a code reset it)."""


def _num(field: str) -> str:
    """SQL: the number in `data->field` as numeric, else NULL. The cast sits inside the CASE, so a value of
    another type is never cast, and numeric holds any jsonb number (float8 overflows on 1e400)."""
    return f"(CASE WHEN jsonb_typeof(data->'{field}') = 'number' THEN (data->>'{field}')::numeric END)"


# SQL: a refresh row under a live lease (parameter: now). A lease whose time passed counts as no lease.
_LEASED = f"(data ? 'taking' AND coalesce({_num('taking_until')}, 0) >= %s::numeric)"


def _finite(value) -> bool:
    """A finite int or float (no bool): what an `exp`, `created` or `when` of a row must be."""
    import math
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)



def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _stream(secret: str, size: int) -> bytes:
    """32 bytes of MAC key, then `size` bytes of key stream, from the client's token and SEAL_KEY."""
    seed = b"ki-oauth-seal\0" + secret.encode() + b"\0" + hashlib.sha256(SEAL_KEY.encode()).digest()
    return hashlib.shake_256(seed).digest(32 + size)


def _seal(token: str, secret: str) -> str:
    """The token of the login webhook, readable only with `secret`: the refresh or access token that the
    client holds and this server never stores. `secret` is 256 random bits and seals one token, so a key
    stream derived from it is used once: SHAKE-256 gives 32 bytes of MAC key and the stream, the token is
    XORed with the stream, and an HMAC-SHA256 tag (16 bytes) tells a wrong secret or a changed entry.
    SEAL_KEY, when set, is a second key that is not in the file."""
    data = token.encode()
    stream = _stream(secret, len(data))
    body = bytes(x ^ y for x, y in zip(data, stream[32:]))
    return (hmac.new(stream[:32], body, hashlib.sha256).digest()[:16] + body).hex()


def _unseal(sealed: str, secret: str) -> str | None:
    """The token that _seal(token, secret) hid, or None for another secret or a broken entry."""
    try:
        raw = bytes.fromhex(sealed)
    except (TypeError, ValueError):
        return None
    tag, body = raw[:16], raw[16:]
    stream = _stream(secret, len(body))
    if len(tag) != 16 or not hmac.compare_digest(tag, hmac.new(stream[:32], body, hashlib.sha256).digest()[:16]):
        return None
    try:
        return bytes(x ^ y for x, y in zip(body, stream[32:])).decode()
    except UnicodeDecodeError:
        return None


def _same_app(redirect: str, registered: list[str]) -> bool:
    """A loopback client may pick a new port each run (RFC 8252 §7.3): same host and path count."""
    r = urllib.parse.urlsplit(redirect)
    for u in registered:
        g = urllib.parse.urlsplit(u)
        if (g.hostname, g.path) == (r.hostname, r.path):
            return True
    return False


# ---------------------------------------------------------------------- the login page
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Sign in to the KI</title>{icon}
<style>body{{font:16px system-ui,sans-serif;background:#f5f5f4;color:#1c1917;margin:0}}
main{{max-width:22rem;margin:12vh auto;padding:2rem;background:#fff;border-radius:12px;
box-shadow:0 1px 3px #0002}}h1{{font-size:1.2rem;margin:0 0 .3rem}}p{{color:#57534e;margin:.2rem 0 1.2rem}}
label{{display:block;font-size:.9rem;margin:.8rem 0 .3rem}}input{{width:100%;box-sizing:border-box;
padding:.6rem;border:1px solid #d6d3d1;border-radius:8px;font-size:1rem}}button{{margin-top:1.2rem;
width:100%;padding:.7rem;border:0;border-radius:8px;background:#1c1917;color:#fff;font-size:1rem}}
.err{{color:#b91c1c;font-size:.9rem}}a.sso{{display:block;text-align:center;text-decoration:none;
margin-top:1rem;padding:.7rem;border-radius:8px;background:#1c1917;color:#fff}}
details{{margin-top:1.2rem;color:#57534e}}summary{{cursor:pointer}}</style></head><body><main>
<h1>Code knowledge base</h1><p>{lead}</p>{error}{sso}{open}
<form method="post" action="{action}"><input type="hidden" name="txn" value="{txn}">{fields}
<button type="submit">{button}</button></form>{close}</main></body></html>"""


def page(action: str, txn: str, step: str, error: str = "", sso: dict | None = None, sso_url: str = "") -> bytes:
    """The sign-in page of an agent. `sso` (the access plugin's sso_info) adds "Sign in with <label>", a link
    to `sso_url`; with `sso["password"]` False the password form folds away under "Sign in with a key"."""
    button_sso, fold_open, fold_close = "", "", ""
    if sso and step != "code" and txn:
        button_sso = (f'<a class="sso" href="{html.escape(sso_url)}">Sign in with '
                      f'{html.escape(str(sso.get("label") or "SSO"))}</a>')
        if not sso.get("password", True):
            fold_open, fold_close = "<details><summary>Sign in with a key</summary>", "</details>"
    if step == "code":
        lead = "Enter the code from your authenticator app (or a recovery code)."
        fields = ('<input type="hidden" name="step" value="code"><label for="c">Code</label>'
                  '<input id="c" name="code" autocomplete="one-time-code" inputmode="numeric" autofocus required>')
        button = "Confirm"
    else:
        lead = "Sign in with your user name and password."
        fields = ('<input type="hidden" name="step" value="password"><label for="u">User name</label>'
                  '<input id="u" name="username" autocomplete="username" autofocus required>'
                  '<label for="p">Password</label>'
                  '<input id="p" name="password" type="password" autocomplete="current-password" required>')
        button = "Sign in"
    if fold_open:
        lead = "Sign in with your company account."
        fields = fields.replace(">Password</label>", ">Key</label>")
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return PAGE.format(icon=brand.ICON_LINK, lead=lead, error=err, action=html.escape(action), txn=html.escape(txn),
                       fields=fields, button=button, sso=button_sso, open=fold_open, close=fold_close).encode()
