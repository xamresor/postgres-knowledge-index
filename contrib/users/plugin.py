"""The KI's own users, rights and tokens: an access plugin (bin/plugins.py).

For a team that wants no second system behind the two webhooks of the access protocol
(docs/access-protocol.md). The core keeps no users; this plugin does.

- **Rights come from an admin.** On the Users tab an admin adds a person, chooses the projects the person
  may search (`*` for all) and the admin right, and gives the person a first key.
- **The password comes from the person.** A user name is an e-mail address. A new person gets a mail
  with a link and chooses a password; "Forgot the password?" on the sign-in page and "Reset password" of
  an admin send the same mail. The link works once and for a short time; a "forgot" link does not end a
  pending invite, both work until one is used. One user gets one such mail in 5 minutes and at most
  KI_RESET_PER_DAY (3) in 24 hours. The store keeps a password as scrypt with its own salt. Five
  wrong passwords from one address lock the sign-in of that name from that address for 15 minutes: a
  stranger cannot lock the owner out, who signs in from another address.
- **An admin keeps a project.** An admin cannot save the own row without a project: MCP refuses a token
  without a project. An admin whose projects are gone (a project left ki.projects.toml) still signs in to
  the admin pages to fix the row; the permission webhook gives an admin an empty grant, not 403.
- **Access from the git host** (off unless KI_HOST_ACCESS=on; bin/host_access.py, docs/server.md). A synced
  project also opens to the people who may read its repository on the host: matched by the e-mail the host
  verified (the user name) or by the row's host logins (`host_logins`, `github:octocat`). `union` adds those
  projects to the ones given here; `host-only` lets a synced project through only when both agree. The Users
  tab shows the projects each person gets from the host, the last run and a "Sync now" button.
- **Tokens come from the person.** Signed in, the person opens "My tokens": the own
  tokens, one per computer or agent. A token has the rights of its owner and none of its own. A person who
  is no admin reaches only that page and the how-to.
- A token is a long random string. It shows once; the store keeps only its SHA-256. It lives until its
  owner or an admin removes it, or an admin disables or removes the user. A change holds at once.
- The password also works at the browser sign-in of an agent. Each sign-in makes a sign-in token. The
  token of an agent has no end of its own (KI_SIGNIN_IDLE_DAYS sets days without a request, 0 = none); a
  new password ends all of them. Agents keep their 10 most recently used, the admin pages their own 10; a
  page sign-in token ends with its session (15 idle minutes, 8 hours at most).

Mail: `<data>/smtp.env` (owner only) or the environment: KI_SMTP_HOST, KI_SMTP_PORT (587), KI_SMTP_USER,
KI_SMTP_PASSWORD, KI_SMTP_FROM, KI_SMTP_TLS (starttls | ssl | none) and KI_PUBLIC_URL, the address of this
server that goes into a mail (for example https://ki.example.com). Without KI_PUBLIC_URL there is no
"Forgot the password?": a link must never be built from the Host header of a stranger's request. Without
mail an admin gives a first key instead, as before.

Install: `ki addon install contrib/users`. The first admin, on the server:

  python3 contrib/users/plugin.py add ann --admin        add a user with every project, print the key
  python3 contrib/users/plugin.py add bob --projects api,web
  python3 contrib/users/plugin.py add sam --projects api --no-source   answers about the code, never the code
  python3 contrib/users/plugin.py add ann@example.com --github octocat   her GitHub login (access from the git host)
  python3 contrib/users/plugin.py logins ann@example.com --gitlab ann    replace the host logins (none = remove)
  python3 contrib/users/plugin.py key bob                one more key for the user
  python3 contrib/users/plugin.py revoke bob             end every key of the user
  python3 contrib/users/plugin.py list

Single sign-on (sso.py, docs/sso.md): with KI_SSO_ISSUER set, both sign-in pages show "Sign in with
<provider>" (OpenID Connect, Authorization Code with PKCE). The first sign-in makes the user; the group map
(KI_SSO_GROUPS, KI_SSO_GROUPS_FILE) gives the rights and refreshes them at every sign-in. KI_SSO_ONLY=on
switches the password sign-in off (a key still works in the password field: the way in when the provider is
down). SCIM 2.0 (scim.py) at /scim/v2/ with KI_SCIM_TOKEN: the provider creates, disables and removes people
and pushes the group membership.

Store: `<data>/users.json`, readable by the owner only. Every change reads, changes and saves the file under
a flock on `<data>/users.json.lock`, so the command line and a running server never lose each other's
changes. Standard library only.

With KI_DATABASE_URL set, the store is the table `users` instead (bin/pg_users.py, psycopg): the flock
becomes a row lock, the file write a transaction, and the rules above stay the same.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import sys
import smtplib
import ssl
import tempfile
import threading
import time
from email.message import EmailMessage

# The old KB_* names still work: a KB_X with no KI_X becomes KI_X (bin/ki_env.py does the same for the core).
for _name in [n for n in os.environ if n.startswith("KB_")]:
    os.environ.setdefault("KI_" + _name[3:], os.environ[_name])

NAME = "users"
DESCRIPTION = "the KI's own users, rights and tokens, with the Users and My tokens pages"
STATUS = "stable"
WHY = ("Since before 0.16.0, single sign-on added since; unchanged since 0.21.0. It changes no answer, only who "
       "may ask.")
ACCESS = True   # answers the access webhooks (bin/plugins.py is_access reads this line)
TOOLS: list = []
TOKENS = True  # people hold tokens made here: the how-to page explains the header and "My tokens"
TABS = [("Users", "/users", "admin"), ("My tokens", "/me", "member")]  # label, path under /admin, who may open
PUBLIC = ["/forgot", "/reset"]  # pages under /admin without a session
ROUTES = ["/scim/v2/*"]        # SCIM 2.0 provisioning (scim.py), on when KI_SCIM_TOKEN is set
SIGN_IN_HINT = "your password, or a token of yours in the password field"

KEY_PREFIX = "kbk_"
NAME_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,80}$")
LABEL = re.compile(r"^[A-Za-z0-9 ._@+-]{1,60}$")
TOUCH_SECONDS = 300  # write "last used" at most this often per token
ONLINE_SECONDS = 900  # a user with a request in this time is "online"
MAX_TOKENS = 20
SIGNIN_PREFIX = "kbs_"
SIGNIN_KEEP = 10  # agent sign-in tokens per user (OAuth, ki-login): the least recently used go
PAGE_KEEP = 10  # sign-in tokens of the admin pages per user: a quota of their own, so that page sign-ins
                # never push out the token of an agent
def _days(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


# A sign-in token of an agent (OAuth, ki-login) ends after this time without a request; 0 = no end.
# KI_SIGNIN_IDLE_DAYS sets the days. The person, an admin or a new password still ends it.
SIGNIN_IDLE = _days("KI_SIGNIN_IDLE_DAYS", 0) * 86400
PAGE_IDLE = 30 * 86400  # a page sign-in token that its session did not end (a restart) goes after this


def _idle(token: dict, now: float) -> bool:
    """True when a sign-in token had no request for longer than its kind allows. A key never is."""
    if token.get("kind") != "signin":
        return False
    limit = PAGE_IDLE if token.get("page") else SIGNIN_IDLE
    return limit > 0 and now - (token.get("last_used") or token.get("created") or 0) > limit
EMAIL = re.compile(r"^[A-Za-z0-9._+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
PW_MIN, PW_MAX = 12, 200
RESET_TTL = 3600  # "forgot the password": the link works this long
INVITE_TTL = 3 * 86400  # the first mail to a new person
RESET_EVERY = 300  # one mail per user in this time
RESET_PER_DAY = 3  # "forgot" mails per user in 24 hours; KI_RESET_PER_DAY changes it
LOCK_AFTER, LOCK_SECONDS = 5, 900  # wrong passwords from one address, then that name is shut there this long


def reset_per_day() -> int:
    """KI_RESET_PER_DAY, read at each mail: the "forgot" mails one user may get in 24 hours."""
    try:
        return max(1, int(os.environ.get("KI_RESET_PER_DAY", "") or RESET_PER_DAY))
    except ValueError:
        return RESET_PER_DAY


class UserError(Exception):
    """A refusal with a text that a person may read."""


class Unreadable(UserError):
    """The users file cannot be read: an outage (503), never "wrong password" (401)."""


class Busy(UserError):
    """Too many password hashes at once: the caller answers 503 and the person tries again."""

    def __init__(self):
        super().__init__("The server is busy. Try again in a moment.")


class Locked(UserError):
    """Too many wrong passwords for a name."""

    def __init__(self, retry: int):
        super().__init__("Too many wrong passwords. Try again later, or use \"Forgot the password?\".")
        self.retry = retry


# One scrypt hash takes about 16 MiB of memory. Without a cap, a hundred parallel sign-ins take 1.6 GB and the
# service is killed for its memory (MemoryMax), which ends every browser sign-in. At most HASH_SLOTS hashes
# run at once; one more waits HASH_WAIT seconds, then the caller gets Busy.
HASH_SLOTS = threading.BoundedSemaphore(4)
HASH_WAIT = 5.0


def _scrypt(password: str, salt: bytes) -> str:
    if not HASH_SLOTS.acquire(timeout=HASH_WAIT):
        raise Busy()
    try:
        return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()
    finally:
        HASH_SLOTS.release()


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def parse_projects(text: str) -> list[str] | str:
    """The projects field of a form or of the command line: `*`, or names split by commas or spaces."""
    names = [p for p in re.split(r"[,\s]+", (text or "").strip()) if p]
    return "*" if "*" in names else sorted(set(names))


def projects_from_form(form: dict, known) -> list[str] | str:
    """The projects of an add or save form. The page sends one checkbox per project of the server
    (`p:<name>`), `p:*` for all, and `pick` to say that the checkboxes are there: an empty choice is then
    "no project". A name the server does not know drops. Without `pick` the text field `projects` counts."""
    if "pick" not in form:
        return parse_projects(str(form.get("projects", "")))
    if form.get("p:*") == "on":
        return "*"
    return sorted(n for n in known if form.get(f"p:{n}") == "on")


class Store:
    def __init__(self, path: str, now=time.time):
        self.path = path
        self.now = now
        self._lock = threading.RLock()
        self._stamp: tuple | None = None  # (inode, mtime in ns, size) of the file as last read
        self._users: dict[str, dict] = {}
        self._groups: dict[str, dict] = {}  # SCIM groups (scim.py): id -> {"name", "members", ...}
        self._fails: dict[tuple[str, str], list[float]] = {}  # wrong passwords per (name, address), this process
        self._flock_fd: int | None = None
        self._flock_depth = 0
        self._pg = _pg_backend()          # bin/pg_users.py when the users live in Postgres, else None
        self._pg_text: dict[str, str] = {}  # Postgres: each record as last read or written
        self._pg_tx = None
        self._pg_groups_text = "{}"

    # ------------------------------------------------------------------ file
    def _load(self) -> dict[str, dict]:
        if self._pg is not None:
            return self._load_pg()
        try:
            st = os.stat(self.path)
        except OSError as e:
            if not isinstance(e, FileNotFoundError):   # it may be there: an outage, not a server without users
                raise Unreadable("the users file cannot be read") from None
            self._users, self._groups, self._stamp = {}, {}, None
            return self._users
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)  # a save makes a new file: a new inode
        if stamp != self._stamp:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                self._users = data.get("users", {}) if isinstance(data, dict) else {}
                self._groups = (data.get("groups") or {}) if isinstance(data, dict) else {}
            except (OSError, ValueError):
                raise Unreadable("the users file cannot be read") from None
            for rec in self._users.values():  # a file of the first version: one key per user
                if "tokens" not in rec:
                    rec["tokens"] = {}
                    if rec.get("key_hash"):
                        rec["tokens"]["t1"] = {"hash": rec["key_hash"], "start": rec.get("key_start", ""),
                                               "label": "first key", "created": rec.get("key_issued"),
                                               "last_used": rec.get("last_used")}
                    for field in ("key_hash", "key_start", "key_issued"):
                        rec.pop(field, None)
            self._stamp = stamp
        return self._users

    def _load_pg(self) -> dict[str, dict]:
        try:
            rev = self._pg.rev()
            if rev != self._stamp:
                rev, users = self._pg.load()
                self._groups = self._pg.load_groups()
                self._pg_groups_text = json.dumps(self._groups, sort_keys=True)
                self._users, self._stamp = users, rev
                self._pg_text = {name: self._pg.text(rec) for name, rec in users.items()}
        except OSError as e:
            raise Unreadable(f"the users store cannot be read: {e}") from None
        return self._users

    @contextlib.contextmanager
    def _changing_pg(self):
        """_changing with a transaction under a row lock in place of the flock: the outer level opens it,
        commits it when the block ends well and rolls it back on an error."""
        with self._lock:
            if self._flock_depth == 0:
                tx = self._pg.transaction()
                tx.__enter__()
                self._pg_tx = tx
            self._flock_depth += 1
            ok = False
            try:
                self._load()
                try:
                    yield
                    ok = True
                except BaseException:
                    self._stamp = None
                    raise
            finally:
                self._flock_depth -= 1
                if self._flock_depth == 0 and self._pg_tx is not None:
                    tx, self._pg_tx = self._pg_tx, None
                    if ok:
                        try:
                            tx.__exit__(None, None, None)   # commit
                        except BaseException:
                            self._stamp = None
                            raise
                    else:
                        with contextlib.suppress(Exception):
                            tx.__exit__(RuntimeError, RuntimeError("rolled back"), None)

    @contextlib.contextmanager
    def _changing(self):
        """Read, change and save the file as one step, also against another process (the command line, a
        second server): the thread lock of this store, then a flock on `<file>.lock`, then a fresh read.
        Nested use takes the flock once."""
        if self._pg is not None:
            with self._changing_pg():
                yield
            return
        with self._lock:
            if self._flock_depth == 0:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                fd = os.open(f"{self.path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                self._flock_fd = fd
            self._flock_depth += 1
            try:
                self._load()
                try:
                    yield
                except BaseException:
                    # The change may be in memory but not in the file (a full disk, a refusal half way):
                    # the next read takes the file again, so memory never holds what the file does not.
                    self._stamp = None
                    raise
            finally:
                self._flock_depth -= 1
                if self._flock_depth == 0 and self._flock_fd is not None:
                    fd, self._flock_fd = self._flock_fd, None
                    with contextlib.suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)

    def _save(self) -> None:
        if self._pg is not None:
            groups_text = json.dumps(self._groups, sort_keys=True)
            changed = self._groups if groups_text != self._pg_groups_text else None   # written only when changed
            self._stamp, self._pg_text = self._pg.save(self._pg_text, self._users, changed)
            self._pg_groups_text = groups_text
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        # A temporary file of its own for every save: another Store on the same file (the CLI, a second load
        # of the plugin) must not rename it away between our write and our rename.
        fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(self.path)}.", suffix=".tmp",
                                   dir=os.path.dirname(self.path) or ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                data = {"users": self._users}
                if self._groups:
                    data["groups"] = self._groups
                json.dump(data, f, indent=1, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        st = os.stat(self.path)
        self._stamp = (st.st_ino, st.st_mtime_ns, st.st_size)

    # ------------------------------------------------------------------ admin side
    def all(self) -> dict[str, dict]:
        """Every user, for the pages: no hash of a token, of the password or of a reset link."""
        with self._lock:
            now = self.now()
            return {name: {**{k: v for k, v in rec.items() if k not in ("pw", "reset", "invite")},
                           "has_password": bool(rec.get("pw")),
                           "reset_pending": any((rec.get(slot) or {}).get("expires", 0) > now
                                                for slot in ("reset", "invite")),
                           "tokens": {tid: {k: v for k, v in t.items() if k != "hash"}
                                      for tid, t in rec["tokens"].items()}}
                    for name, rec in self._load().items()}

    @staticmethod
    def _projects(projects) -> list[str] | str:
        if projects == "*":
            return "*"
        if not isinstance(projects, (list, tuple, set)) or not all(isinstance(p, str) and NAME_RE.match(p) for p in projects):
            raise UserError("a project name has letters, digits and . _ @ + - only")
        return sorted(set(projects))

    def _user(self, name: str) -> dict:
        rec = self._load().get((name or "").strip().lower())
        if rec is None:
            raise UserError("no such user")
        return rec

    def _new_token(self, rec: dict, label: str) -> str:
        if sum(1 for t in rec["tokens"].values() if t.get("kind") != "signin") >= MAX_TOKENS:
            raise UserError(f"a user has {MAX_TOKENS} tokens at most: remove one first")
        label = " ".join(str(label or "").split())[:60] or "token"
        if not LABEL.match(label):
            raise UserError("a token name has letters, digits, spaces and . _ @ + - only")
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        rec["tokens"][secrets.token_hex(4)] = {"hash": _hash(key), "start": key[:8], "label": label,
                                              "created": self.now(), "last_used": None}
        return key

    @staticmethod
    def _logins(values) -> list[str]:
        """`host_logins`: the person's accounts on the git hosts, `github:octocat` (bin/host_access.py)."""
        try:
            return _host().parse_logins(values)
        except ValueError as e:
            raise UserError(str(e)) from None

    def add(self, name: str, projects, admin: bool = False, key: bool = True, source: bool = True,
            host_logins=None) -> str:
        """A new user. With `key` the user gets a first token, and the key comes back: the only time it
        exists in clear text. Without it the user has nothing yet: a mail with a link comes next."""
        name = (name or "").strip()
        if not NAME_RE.match(name):
            raise UserError("a user name has 1 to 80 letters, digits and . _ @ + - only")
        logins = self._logins(host_logins)
        with self._changing():
            users = self._load()
            if name.lower() in users:
                raise UserError("this user exists already")
            rec = {"projects": self._projects(projects), "admin": bool(admin), "disabled": False,
                   "created": self.now(), "last_used": None, "tokens": {}}
            if not source:
                rec["source"] = False   # answers about the code without the code (bin/code_guard.py)
            if logins:
                rec["host_logins"] = logins
            made = self._new_token(rec, "first key") if key else ""
            users[name.lower()] = rec
            self._save()
            return made

    def issue(self, name: str, label: str = "") -> str:
        """One more token for a user. The other tokens of the user stay."""
        with self._changing():
            key = self._new_token(self._user(name), label)
            self._save()
            return key

    def revoke(self, name: str) -> None:
        """End every token of a user."""
        with self._changing():
            self._user(name)["tokens"] = {}
            self._save()

    def remove_token(self, name: str, token_id: str, keep_one: bool = False) -> None:
        """End one token. `keep_one`: refuse the last token, for a person who removes the own tokens
        and would then have no way back in."""
        with self._changing():
            tokens = self._user(name)["tokens"]
            if token_id not in tokens:
                raise UserError("no such token")
            if keep_one and len(tokens) == 1 and not self._user(name).get("pw"):
                raise UserError("This is your last token: make a new one first, then remove this one.")
            del tokens[token_id]
            self._save()

    def update(self, name: str, projects=None, admin: bool | None = None, disabled: bool | None = None,
               source: bool | None = None, host_logins=None) -> None:
        """Change a user; a None leaves that field as it is. `host_logins=[]` removes every host login."""
        logins = None if host_logins is None else self._logins(host_logins)
        with self._changing():
            rec = self._user(name)
            if logins is not None:
                if logins:
                    rec["host_logins"] = logins
                else:
                    rec.pop("host_logins", None)
            if source is not None:
                if source:
                    rec.pop("source", None)
                else:
                    rec["source"] = False
            if projects is not None:
                rec["projects"] = self._projects(projects)
            if admin is not None:
                rec["admin"] = bool(admin)
            if disabled is not None:
                rec["disabled"] = bool(disabled)
            if rec.get("projects") or rec.get("admin"):
                rec.pop("groups_denied", None)   # an admin gave rights by hand: the group denial ends
            self._save()

    def remove(self, name: str) -> None:
        with self._changing():
            self._user(name)
            lower = name.strip().lower()
            del self._users[lower]
            for group in self._groups.values():   # SCIM groups (scim.py) lose the member
                if lower in (group.get("members") or []):
                    group["members"] = [m for m in group["members"] if m != lower]
            self._save()

    def scim_groups(self, name: str) -> list[str]:
        """The display names of the SCIM groups a user is in (scim.py)."""
        lower = (name or "").strip().lower()
        with self._lock:
            self._load()
            return sorted(g.get("name", "") for g in self._groups.values() if lower in (g.get("members") or []))

    # ------------------------------------------------------------------ password and reset link
    def set_password(self, name: str, password: str, reset_value: str | None = None) -> None:
        """A new password. It ends every sign-in token of the user and any reset link. The hash takes
        about 30 ms: it is made before the lock, so token checks do not wait for it. With `reset_value`,
        the reset link is checked again under the lock: two uses of one link cannot both succeed."""
        password = password or ""
        if not PW_MIN <= len(password) <= PW_MAX:
            raise UserError(f"A password has {PW_MIN} characters or more.")
        if password.strip().lower() == (name or "").strip().lower():
            raise UserError("The password must not be the user name.")
        salt = secrets.token_bytes(16)
        hashed = _scrypt(password, salt)
        with self._changing():
            rec = self._user(name)
            if reset_value is not None and not self._reset_ok(rec, reset_value):
                raise UserError("This link does not work any more. Ask for a new mail.")
            rec["pw"] = {"salt": salt.hex(), "hash": hashed, "set": self.now()}
            rec.pop("reset", None)
            rec.pop("invite", None)
            rec["tokens"] = {tid: t for tid, t in rec["tokens"].items() if t.get("kind") != "signin"}
            lower = name.strip().lower()
            for key in [k for k in self._fails if k[0] == lower]:
                del self._fails[key]
            self._save()

    @staticmethod
    def _password_ok(pw: dict | None, usable: bool, password: str) -> bool:
        """The same work for a user without a password and for no user at all: the time tells nothing.
        `pw` is the stored password record; `usable` says that the user exists and is not disabled."""
        pw = pw or {"salt": "00" * 16, "hash": ""}
        return hmac.compare_digest(_scrypt(password or "", bytes.fromhex(pw["salt"])), pw["hash"] or "-") and usable

    def start_reset(self, name: str, ttl: float = RESET_TTL, invite: bool = False) -> str:
        """A one-time value for a "choose a password" link. Returns it: the store keeps its SHA-256.
        An invite and a "forgot" link have a slot each: a "forgot" mail does not end a pending invite of
        three days, and both work until one of them sets the password."""
        with self._changing():
            rec = self._user(name)
            if rec.get("disabled"):
                raise UserError("This user is disabled.")
            last = max((rec.get(slot) or {}).get("sent", 0) for slot in ("reset", "invite"))
            if self.now() - last < RESET_EVERY:
                raise UserError("A mail went out a moment ago. Wait a few minutes.")
            if not invite:
                # The send times of the last 24 hours, in the users file: a restart does not reset the cap.
                day = [t for t in rec.get("reset_mails") or []
                       if isinstance(t, (int, float)) and self.now() - t < 86400]
                if len(day) >= reset_per_day():
                    raise UserError("This user got the most password mails for one day. Try again tomorrow.")
                rec["reset_mails"] = day + [self.now()]
            value = secrets.token_urlsafe(32)
            rec["invite" if invite else "reset"] = {"hash": _hash(value), "expires": self.now() + ttl,
                                                    "sent": self.now()}
            self._save()
            return value

    def _reset_ok(self, rec: dict, value: str) -> bool:
        ok = False
        for slot in ("reset", "invite"):   # both compared: the time does not tell which one matched
            link = rec.get(slot) or {}
            ok |= hmac.compare_digest(str(link.get("hash", "")), _hash(value or "")) \
                and link.get("expires", 0) > self.now()
        return ok and not rec.get("disabled")

    def reset_user(self, value: str) -> str | None:
        """The user of a reset value that still works, or None."""
        found = None
        with self._lock:
            for name, rec in self._load().items():
                if self._reset_ok(rec, value):
                    found = name
        return found

    def finish_reset(self, value: str, password: str) -> str:
        name = self.reset_user(value)
        if name is None:
            raise UserError("This link does not work any more. Ask for a new mail.")
        self.set_password(name, password, reset_value=value)  # checks and ends the link in one step
        return name

    def seen(self) -> list[tuple[str, float]]:
        """The active users with the time of their last request, newest first: "who is online"."""
        with self._lock:
            rows = [(name, rec["last_used"]) for name, rec in self._load().items()
                    if rec.get("last_used") and not rec.get("disabled")]
        return sorted(rows, key=lambda r: -r[1])

    # ------------------------------------------------------------------ webhook side
    def _by_key(self, key: str) -> tuple[str, dict, str] | None:
        """The active user and the token id of a key. Every token is compared, so the time does not
        tell which one matched."""
        want, found, now = _hash(key or ""), None, self.now()
        for name, rec in self._load().items():
            for tid, token in rec["tokens"].items():
                idle = _idle(token, now)
                if hmac.compare_digest(str(token.get("hash", "")), want) and not rec.get("disabled") and not idle:
                    found = (name, rec, tid)
        return found

    def admin_by_key(self, key: str) -> bool:
        with self._lock:
            hit = self._by_key(key)
            return bool(hit and hit[1].get("admin"))

    def user_by_key(self, key: str) -> str | None:
        with self._lock:
            hit = self._by_key(key)
            return hit[0] if hit else None

    def _mint_signin(self, rec: dict, page: bool, label: str = "") -> str:
        """A new sign-in token on `rec` (the caller holds _changing and saves). The idle sign-in tokens go,
        and the least recently used of the same kind past PAGE_KEEP or SIGNIN_KEEP."""
        now = self.now()
        key = SIGNIN_PREFIX + secrets.token_urlsafe(32)
        tokens = rec["tokens"]
        tokens[secrets.token_hex(4)] = {"hash": _hash(key), "start": key[:8],
                                       "label": label or ("page sign-in" if page else "sign-in"),
                                       "kind": "signin", "page": page, "created": now, "last_used": now}

        def last(tid: str) -> float:
            return tokens[tid].get("last_used") or tokens[tid].get("created") or 0

        for tid in [tid for tid, t in tokens.items() if _idle(t, now)]:
            del tokens[tid]
        same = sorted((tid for tid, t in tokens.items()
                       if t.get("kind") == "signin" and bool(t.get("page")) == page), key=last)
        for tid in same[:max(0, len(same) - (PAGE_KEEP if page else SIGNIN_KEEP))]:
            del tokens[tid]
        return key

    def _sso_account(self, email: str, sub: str, issuer: str) -> tuple[str, dict | None]:
        """(user name, record or None) of a sign-in through the provider. After the first link the provider's
        subject names the account, whatever e-mail it sends now; before it, the e-mail does."""
        for name, rec in self._load().items():
            bound = rec.get("sso") or {}
            if bound.get("sub") == sub and bound.get("iss") == issuer:
                return name, rec
        name = (email or "").strip().lower()
        return name, self._users.get(name)

    def sso_name(self, email: str, sub: str, issuer: str) -> str:
        """The user name a sign-in of (issuer, sub) with this e-mail lands on (for its SCIM groups)."""
        with self._lock:
            return self._sso_account(email, sub, issuer)[0]

    @staticmethod
    def _deny(rec: dict) -> None:
        """No group of the map: no projects, no admin, no source, and no host grant (permissions)."""
        rec["projects"], rec["admin"], rec["source"], rec["groups_denied"] = [], False, False, True

    @staticmethod
    def _grant(rec: dict, rights: dict, projects) -> None:
        rec["projects"] = projects
        rec["admin"] = bool(rights["admin"])
        rec.pop("groups_denied", None)
        if rights.get("source", True):
            rec.pop("source", None)
        else:
            rec["source"] = False

    def sso_sign_in(self, email: str, sub: str, issuer: str, groups: list[str], rights: dict | None,
                    managed: bool, purpose: str = "agent", create: bool = True, email_trusted: bool = False,
                    rights_of=None, scim_groups: bool = False, forget=None) -> str:
        """A sign-in through the identity provider (sso.py) -> a new sign-in token.

        `managed`: a group map is set, so the rights come from the groups: `rights` (sso.rights_for) is written
        on every sign-in; None means no group of the map matched, the person loses every right and is refused.
        Not managed: the rights stay what an admin gave, and only a user an admin added may sign in.
        `rights_of(groups)`, when given, computes the rights in place of `rights`, inside the same transaction
        that writes them; with `scim_groups` the groups are the SCIM groups of the account, read in that
        transaction too, so a SCIM change that lands meanwhile is not undone by a stale read.

        An account is found by the provider's subject (`sub`, with the issuer) once it is linked. An account
        that exists but is not linked yet is linked by its e-mail only when `email_trusted` (the provider said
        `email_verified: true`, or KI_SSO_TRUST_EMAIL): else anyone whose provider lets them pick an address
        could take it. A new account takes the e-mail as its name, and the git host grants go by that name,
        so it is made only with a trusted e-mail too. A linked account and a token with another subject:
        refused. `forget()` is called after a sign-in that changed the rights or took them (the cached
        verdicts of the tokens go)."""
        if not NAME_RE.match((email or "").strip().lower()):
            raise UserError("This e-mail address cannot be a user name here.")
        page = purpose == "page"

        def usable(rec: dict | None) -> None:
            if rec is None:
                return
            bound = rec.get("sso") or {}
            if bound.get("sub") and (bound.get("sub"), bound.get("iss")) != (sub, issuer):
                raise UserError("This account belongs to another identity at the provider. Ask an admin.")
            if not bound.get("sub") and not email_trusted:
                raise UserError("This account exists here, but the identity provider did not confirm that the "
                                "e-mail address is yours. Ask an admin.")

        def state(rec: dict | None):
            return None if rec is None else (rec.get("projects"), rec.get("admin"), rec.get("source", True),
                                             rec.get("groups_denied"))

        # A refusal is raised after the block: an error inside it would roll a denial back in Postgres.
        refusal, key, changed = None, None, False
        with self._changing():
            name, rec = self._sso_account(email, sub, issuer)
            if managed and rights_of is not None:
                lower = name.strip().lower()
                mine = sorted(g.get("name", "") for g in self._groups.values()
                              if lower in (g.get("members") or [])) if scim_groups else groups
                rights = rights_of(mine)
            before = state(rec)
            try:
                usable(rec)
            except UserError as e:
                refusal = e
            if refusal is None and managed and rights is None:
                # Left every KI group: the rights go at once.
                if rec is not None and not rec.get("groups_denied"):
                    self._deny(rec)
                    rec.setdefault("sso", {}).update({"groups": list(groups)[:200], "at": self.now()})
                    self._save()
                refusal = UserError("Your account is in no group that may use this knowledge base. Ask an admin.")
            elif refusal is None:
                if rec is not None and rec.get("disabled"):
                    raise UserError("This user is disabled.")
                if rec is None:
                    if not (managed and create):
                        raise UserError("Your account has no access to this knowledge base. Ask an admin to add you.")
                    if not email_trusted:
                        raise UserError("The identity provider did not confirm that this e-mail address is yours, "
                                        "so no account is made for it. An admin may trust the provider's e-mail "
                                        "with KI_SSO_TRUST_EMAIL=on.")
                    rec = {"projects": [], "admin": False, "disabled": False, "created": self.now(),
                           "last_used": None, "tokens": {}}
                    self._users[name] = rec
                if managed:
                    self._grant(rec, rights, self._projects(rights["projects"]))
                rec["sso"] = {"sub": sub, "iss": issuer, "groups": list(groups)[:200], "at": self.now()}
                key = self._mint_signin(rec, page, "sso page sign-in" if page else "sso sign-in")
                self._save()
            changed = before != state(rec)
        if changed and callable(forget):
            forget()
        if refusal is not None:
            raise refusal
        return key

    def login(self, username: str, password: str, ip: str = "", purpose: str = "agent",
              passwords: bool = True) -> str:
        """The login webhook. The password field holds the password of the user, or a token of the user.
        -> the bearer token: a new sign-in token after a password, the token itself after a token.

        The password hash (scrypt, about 30 ms) runs outside the lock: a flood of wrong passwords must not
        make every token check wait. The record is copied under the lock, hashed without it, and the lock
        is taken again to save; a password changed in between counts as a wrong password.

        Wrong passwords count per name and client address (`ip`; IPv6: its /64): five from one address
        shut that name for that address only. A stranger who knows a name cannot keep its owner out.

        `purpose` "page" is a sign-in of the admin pages: its token counts against PAGE_KEEP, the others
        (an agent: OAuth, ki-login) against SIGNIN_KEEP. A flood of page sign-ins never ends an agent.

        `passwords` False (KI_SSO_ONLY): only a token of the user works in the password field."""
        page = purpose == "page"
        name = (username or "").strip().lower()
        who = (name, _address_key(str(ip or "")))
        with self._lock:
            now = self.now()
            hit = self._by_key(password)
            if hit is not None and hit[0] == name:  # a token is 256 random bits: the lock is not for it
                return password
            if not passwords:
                raise UserError("Password sign-in is off on this server: use the single sign-on button.")
            fails = [t for t in self._fails.get(who, []) if now - t < LOCK_SECONDS]
            if len(fails) >= LOCK_AFTER:
                raise Locked(int(LOCK_SECONDS - (now - fails[0])) + 1)
            rec = self._load().get(name)
            pw = dict(rec["pw"]) if rec and rec.get("pw") else None
            usable = bool(rec) and not rec.get("disabled")
        ok = self._password_ok(pw, usable, password)
        if ok:
            with self._changing():
                rec = self._users.get(name)
                if rec is not None and not rec.get("disabled") and (rec.get("pw") or {}).get("hash") == pw["hash"]:
                    self._fails.pop(who, None)
                    key = self._mint_signin(rec, page)
                    self._save()
                    return key
        with self._lock:
            now = self.now()
            self._fails[who] = [t for t in self._fails.get(who, []) if now - t < LOCK_SECONDS] + [now]
            if len(self._fails) > 5000:  # a flood of names: keep the map small
                self._fails = {k: v for k, v in self._fails.items() if v and now - v[-1] < LOCK_SECONDS}
        raise UserError("Wrong user name or password.")

    def end_signin(self, token: str, page_only: bool = False) -> bool:
        """End one sign-in token (the admin session that held it ended). A key (`kbk_`) is never ended
        here: a person may sign in to the pages with a key in the password field. `page_only`: the caller
        is a page session, which ends only the token made for it; a person may also sign in to the pages
        with the sign-in token of an agent, and that token must go on. -> True when one ended."""
        with self._changing():
            hit = self._by_key(token)
            if hit is None or hit[1]["tokens"][hit[2]].get("kind") != "signin":
                return False
            if page_only and not hit[1]["tokens"][hit[2]].get("page"):
                return False
            del hit[1]["tokens"][hit[2]]
            self._save()
            return True

    def end_signin_hash(self, digest: str) -> bool:
        """End the sign-in token whose SHA-256 is `digest` (never a key). The browser sign-in of an agent
        keeps only that hash of a token it did not see since a restart. -> True when one ended."""
        with self._changing():
            for rec in self._users.values():
                for tid, token in rec["tokens"].items():
                    if token.get("kind") == "signin" and hmac.compare_digest(str(token.get("hash", "")), digest):
                        del rec["tokens"][tid]
                        self._save()
                        return True
            return False

    def permissions(self, token: str, asked: list[str]) -> tuple[int, dict]:
        """The permission webhook: the HTTP status and the body."""
        with self._lock:
            hit = self._by_key(token)
            if hit is None:
                return 401, {"message": "unknown key"}
            name, rec, tid = hit
            now = self.now()
            if now - (rec["tokens"][tid].get("last_used") or 0) >= TOUCH_SECONDS:
                try:
                    with self._changing():  # a fresh read under the file lock, then the "last used" time
                        hit = self._by_key(token)
                        if hit is None:
                            return 401, {"message": "unknown key"}
                        name, rec, tid = hit
                        rec["tokens"][tid]["last_used"] = rec["last_used"] = now
                        self._save()
                except OSError as e:
                    # The failed save made the store read the file again: the time goes on the fresh record.
                    with contextlib.suppress(UserError):
                        hit = self._by_key(token) or hit
                    name, rec, tid = hit
                    rec["tokens"].get(tid, {})["last_used"] = now
                    # A full disk or a read-only folder: "last used" is a convenience, the check is not. The
                    # time stays in memory, so the next try comes after TOUCH_SECONDS again.
                    _warn_once(f"users: cannot save the \"last used\" time ({type(e).__name__}); "
                               "tokens keep working, but the users file is not written")
            if rec.get("groups_denied"):
                # The group map took every right (sso.py, scim.py): no host grant brings any back.
                return 403, {"message": "no group of this server"}
            # `source: false`: answers about the code without the code itself (bin/code_guard.py)
            extra = {} if rec.get("source", True) else {"source": False}
            hand = "*" if rec.get("projects") == "*" else list(rec.get("projects") or [])
            host = _host_on()
            if host is not None:
                # Access from the git host: the hand grant and the host grant together (union or host-only).
                hand = host.effective(hand, name, rec.get("host_logins") or [], asked or [])
            if hand == "*":
                return 200, {"user": {"name": name}, "projects": "*", **extra}
            allowed = [p for p in hand if p in set(asked or [])]
            if not allowed and not rec.get("admin"):
                return 403, {"message": "no project of this server"}
            # An admin with no project of this server gets an empty grant: ki-http lets it into the admin
            # pages (to fix the projects) and refuses it on MCP.
            return 200, {"user": {"name": name}, "projects": allowed, **extra}


_WARNED: set[str] = set()


def _warn_once(msg: str) -> None:
    if msg not in _WARNED:
        _WARNED.add(msg)
        sys.stderr.write(msg + "\n")


# ---------------------------------------------------------------------------------- pages
def _when(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "—"


CSS = """<style>
.ku{width:100%}
.ku td{vertical-align:middle;padding-top:10px;padding-bottom:10px}
.ku input[type=checkbox],.ku-row input[type=checkbox]{width:15px;height:15px;margin:0;padding:0;flex:none}
.ku .who{font-weight:600;white-space:nowrap}
.ku .who .m{display:block;font-weight:400;color:var(--ink3);font-size:12px;margin-top:2px}
.ku .c{text-align:center;width:1%;white-space:nowrap}
.pill{font-size:11px;font-weight:400;padding:1px 7px;border-radius:9px;background:var(--panel2);color:var(--ink2);margin-left:6px}
.pill.bad{color:var(--crit)}
.ku .tok{white-space:nowrap;color:var(--ink2)}
.ku .tok code{color:var(--ink)}
.ku .tok summary{cursor:pointer}
.ku .tok .list{display:grid;grid-template-columns:auto auto auto;gap:3px 12px;margin-top:6px}
.ku .tok .list .m{color:var(--ink3);font-size:12px}
.ku .act{width:1%}
.ku .act .btns{display:flex;flex-wrap:wrap;gap:6px;justify-content:flex-end;width:290px;margin-left:auto}
.ku .act form{display:inline}
.ku .act button{padding:4px 10px;white-space:nowrap}
button.danger{color:var(--crit)}
.ku tr.off td:not(.act){opacity:.55}
.kp{display:flex;flex-wrap:wrap;gap:6px}
.kp label{display:inline-flex;align-items:center;gap:6px;margin:0;padding:3px 9px;border:1px solid var(--line);
  border-radius:12px;font-size:12px;color:var(--ink);cursor:pointer;white-space:nowrap;background:var(--panel)}
.kp label:has(input:checked){border-color:var(--accent);background:var(--accent-soft)}
.kp label.all{font-weight:600}
.ku-row{display:flex;gap:14px 18px;align-items:flex-end;flex-wrap:wrap}
.ku-row label.t{display:block;margin:0 0 4px}
.ku-row .f{flex:0 1 320px}
.ku-row .chk{display:flex;align-items:center;gap:6px;padding-bottom:7px;font-size:13px;color:var(--ink);margin:0}
.ku-row button{margin-bottom:1px}
.note.bad{background:transparent;border-left-color:var(--crit);color:var(--crit)}
</style>"""


def project_boxes(projects: list[str], chosen, form_id: str = "", who: str = "") -> str:
    """One checkbox per project of the server, and "all" first. `chosen` is "*" or a list of names. A name
    the user has and the server no longer knows still shows, so that a look at the row tells the truth."""
    esc, _ = _ui()
    attr = f' form="{form_id}"' if form_id else ""
    names = list(projects) + sorted(set(chosen if isinstance(chosen, list) else []) - set(projects))
    every = chosen == "*"

    def box(value: str, text: str, on: bool, cls: str = "") -> str:
        return (f'<label{f" class={cls}" if cls else ""}><input type="checkbox" name="p:{esc(value)}"{attr}'
                f'{" checked" if on else ""} aria-label="{esc(who)} {esc(text)}">{esc(text)}</label>')

    return (f'<input type="hidden" name="pick" value="1"{attr}><div class="kp">'
            + box("*", "all", every, "all")
            + "".join(box(n, n, not every and n in (chosen or []), "") for n in names)
            + "</div>")


def online_panel(me: str, seen: list[tuple[str, float]], now: float, online_seconds: float) -> str:
    """Who is online: the people with a request in the last `online_seconds`, then the others by their
    last request. Only the Users tab shows it: an admin sees who uses the server, a member does not."""
    esc, panel = _ui()
    rows = "".join(
        f'<tr><td>{esc(name)}{" <small>(you)</small>" if name == me else ""}</td>'
        f'<td>{"<span class=ok>online</span>" if now - ts < online_seconds else "<span class=muted>away</span>"}</td>'
        f'<td>{esc(_when(ts))}</td></tr>' for name, ts in seen)
    return panel("Who is online", f'<p>A person is online after a request in the last {int(online_seconds // 60)} minutes.</p>'
                                  f'<table><tr><th>User</th><th></th><th>Last request</th></tr>'
                                  f'{rows or "<tr><td colspan=3>nobody yet</td></tr>"}</table>')


def host_panel(base: str, csrf: str, state: dict, now: float, running: bool = False) -> str:
    """"Access from the git host": the mode, the last run, a "Sync now" button, and a red notice for the
    projects whose host failed (`state` is host_access.status)."""
    esc, panel = _ui()
    ran = state.get("ran")
    mode = ("union: the projects an admin gives here plus the ones the host gives" if state.get("mode") == "union"
            else "host-only: a project synced from a host also needs the host's grant")
    bad = ""
    if not ran:
        bad = "The git hosts were never asked yet: no project comes from a host."
    elif state.get("stale"):
        bad = (f"No good answer from the host for too long: {', '.join(state['stale'])}. These projects give no "
               "host grant until the host answers again; the grants given here stay.")
    errors = "".join(f"<li><b>{esc(p)}</b>: {esc(str(e))}</li>" for p, e in (state.get("errors") or {}).items())
    return panel("Access from the git host",
                 (f'<div class="note bad">{esc(bad)}</div>' if bad else "")
                 + f"<p>Mode {esc(mode)}. Last asked: {esc(_when(ran))}, {state.get('count', 0)} synced projects.</p>"
                 + (f'<p class="bad">The last run failed for:</p><ul>{errors}</ul>' if errors else "")
                 + f'<form method="post" action="{base}/admin/users/hostsync"><input type="hidden" name="csrf" '
                 f'value="{esc(csrf)}"><button{" disabled" if running else ""}>'
                 f'{"Sync running…" if running else "Sync now"}</button></form>'
                 '<p class="muted">A person gets a project from the host by the e-mail the host has verified, or by '
                 'the host logins of the row ("github:octocat gitlab:ann").</p>')


def users_page(base: str, csrf: str, users: dict, projects: list[str], me: str, note: str = "",
               key: tuple[str, str] | None = None, mail: bool = False, online: str = "",
               host: dict | None = None, sso_error: str | None = None) -> str:
    """The Users tab. `key` is (user, key) right after an admin issued one: the only page that ever
    shows it. One row is one person; the fields of a row belong to its Save form by the `form` attribute.
    `online` is the "Who is online" panel (online_panel). `host` (access from the git host is on):
    {"grants": {user: projects from the host}, "panel": host_panel}."""
    esc, panel = _ui()
    hidden = f'<input type="hidden" name="csrf" value="{esc(csrf)}">'

    def form(action: str, name: str, inner: str, fid: str = "") -> str:
        return (f'<form method="post" action="{base}/admin/users/{action}"{f" id={fid}" if fid else ""}>{hidden}'
                f'<input type="hidden" name="name" value="{esc(name)}">{inner}</form>')

    rows = ""
    for i, (name, rec) in enumerate(sorted(users.items())):
        fid = f"ku{i}"
        tokens = rec.get("tokens") or {}
        pills = ('<span class="pill">you</span>' if name == me else "") + \
                ('<span class="pill bad">disabled</span>' if rec.get("disabled") else "") + \
                ('<span class="pill" title="signs in through the identity provider">sso</span>' if rec.get("sso") else "") + \
                ("" if rec.get("has_password") else
                 f'<span class="pill">{"mail sent, no password yet" if rec.get("reset_pending") else "no password"}</span>')
        ordered = sorted(tokens.values(), key=lambda t: -(t.get("created") or 0))
        listed = "".join(f'<span>{esc(t.get("label", ""))}</span><code>{esc(t.get("start", ""))}…</code>'
                         f'<span class="m">{esc(_when(t.get("created")))}</span>' for t in ordered)
        state = (f'<details class="tok"><summary>{len(tokens)} token{"" if len(tokens) == 1 else "s"}</summary>'
                 f'<div class="list">{listed}</div></details>') if tokens else '<span class="bad">no key</span>'
        from_host = logins_box = ""
        if host is not None:
            got = (host.get("grants") or {}).get(name) or []
            from_host = f'<span class="m">from the host: {esc(", ".join(got)) if got else "none"}</span>'
            logins_box = (f'<input name="logins" form="{fid}" value="{esc(" ".join(rec.get("host_logins") or []))}" '
                          f'placeholder="host logins: github:octocat gitlab:ann" style="margin-top:6px" '
                          f'aria-label="{esc(name)} host logins">')
        rows += (
            f'<tr class="{"off" if rec.get("disabled") else ""}"><td class="who">{esc(name)}{pills}'
            f'<span class="m">last used {esc(_when(rec.get("last_used")))}</span>{from_host}</td>'
            f'<td>{project_boxes(projects, rec.get("projects"), fid, name)}{logins_box}</td>'
            f'<td class="c"><input type="checkbox" name="admin" form="{fid}"{" checked" if rec.get("admin") else ""} '
            f'aria-label="{esc(name)} is an admin"></td>'
            f'<td class="c"><input type="checkbox" name="nosource" form="{fid}"{"" if rec.get("source", True) else " checked"} '
            f'aria-label="{esc(name)} gets no source code"></td>'
            f'<td class="c"><input type="checkbox" name="disabled" form="{fid}"{" checked" if rec.get("disabled") else ""} '
            f'aria-label="{esc(name)} is disabled"></td>'
            f'<td class="tok">{state}</td><td class="act"><div class="btns">'
            + form("save", name, '<button class="primary">Save</button>', fid)
            + (form("reset", name, "<button>Reset password</button>") if mail and EMAIL.match(name) else "")
            + form("key", name, "<button>New key</button>")
            + ("" if name == me else
               (form("revoke", name, "<button>Revoke all</button>") if tokens else "")
               + form("remove", name, '<button class="danger">Remove</button>'))
            + "</div></td></tr>")
    shown = ""
    if key:
        shown = (f'<div class=note>The key of <b>{esc(key[0])}</b>. Copy it now: this page shows it once, and the '
                 f'server keeps only its hash.<pre>{esc(key[1])}</pre>The person signs in with the user name '
                 f'<code>{esc(key[0])}</code> and this key as the password ("How to" tab).</div>')
    add = panel("Add a user", f'<form method="post" action="{base}/admin/users/add" class="ku-row">{hidden}'
                              f'<div class="f"><label class="t" for="ku-n">User name: the e-mail of the person</label>'
                              f'<input id="ku-n" name="name" required></div>'
                              f'<div><label class="t">Projects</label>{project_boxes(projects, "*", "", "new user")}</div>'
                              f'<label class="chk"><input type="checkbox" name="admin"> admin</label>'
                              f'<label class="chk"><input type="checkbox" name="nosource"> no source code</label>'
                              + ('<div class="f"><label class="t" for="ku-h">Host logins</label><input id="ku-h" '
                                 'name="logins" placeholder="github:octocat gitlab:ann"></div>' if host is not None else "")
                              + f'<button class="primary">{"Add and send the mail" if mail else "Add and show the key"}</button>'
                              f'</form>')
    users_panel = panel("Users", '<p>The people who may use this knowledge base. A user name is the e-mail of the person. '
                                 + ('A new person gets a mail with a link and chooses a password; "Reset password" sends the '
                                    'mail again. ' if mail else 'This server sends no mail: give a new person the first key. ')
                                 + f'Signed in, the person makes the own tokens on "My tokens". "all" gives every project, '
                                 f'also a project the server gets later. A change takes effect at once.</p>'
                                 f'<div style="overflow-x:auto"><table class="ku"><tr><th>User</th><th>Projects</th>'
                                 f'<th class="c">Admin</th><th class="c" title="Answers about the code without the code itself: no code_read, '
                                 f'no code_grep, no function bodies">No source code</th><th class="c">Disabled</th><th>Tokens</th><th></th></tr>'
                                 f'{rows or "<tr><td colspan=6>none</td></tr>"}</table></div>'
                                 f'<p class="muted">"New key" adds a key and keeps the other tokens; "Revoke all" ends '
                                 f'every token of the person.</p>')
    broken = (f'<div class=note><b>Single sign-on is off: its settings are wrong.</b> {esc(sso_error)}'
              + (' Password sign-in stays off (KI_SSO_ONLY): sign in with a key until this is fixed.'
                 if sso_only() else "") + '</div>') if sso_error else ""
    return (f'{CSS}<main>{broken}{f"<div class=note>{esc(note)}</div>" if note else ""}{shown}'
            + ((host or {}).get("panel") or "") + add + users_panel + online + "</main>")


def me_page(base: str, csrf: str, me: str, tokens: dict, note: str = "", key: str = "", mail: bool = False) -> str:
    """The page of every signed-in person on a server with its own users: the own tokens. `key` is a
    token made a moment ago: the only page that ever shows it."""
    esc, panel = _ui()
    hidden = f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
    rows = "".join(
        f'<tr><td>{esc(t.get("label", ""))}</td><td><code>{esc(t.get("start", ""))}…</code></td>'
        f'<td>{esc(_when(t.get("created")))}</td><td>{esc(_when(t.get("last_used")))}</td>'
        f'<td class="act"><form method="post" action="{base}/admin/me/remove">{hidden}'
        f'<input type="hidden" name="id" value="{esc(tid)}"><button class="danger">Remove</button></form></td></tr>'
        for tid, t in sorted(tokens.items(), key=lambda kv: -(kv[1].get("created") or 0)))
    shown = (f'<div class=note>Your new token. Copy it now: this page shows it once, and the server keeps only '
             f'its hash.<pre>{esc(key)}</pre>Put it into your agent as on the "How to" tab.</div>') if key else ""
    body = (f'{CSS}<main>{f"<div class=note>{esc(note)}</div>" if note else ""}{shown}'
            + panel(f"My tokens — {me}", f'<p>One token for each computer or agent. A token lives until you remove it. '
                                         f'Remove a token here when a computer is lost or a token leaked: it stops at once.</p>'
                                         f'<table class="ku"><tr><th>Name</th><th>Starts with</th><th>Made</th><th>Last used</th><th></th></tr>'
                                         f'{rows or "<tr><td colspan=5>none</td></tr>"}</table>')
            + panel("Make a token", f'<form method="post" action="{base}/admin/me/add" class="ku-row">{hidden}'
                                    f'<div class="f"><label for="ku-l">Name, for example the computer</label>'
                                    f'<input id="ku-l" name="label" maxlength="60" required></div>'
                                    f'<button class="primary">Make and show the token</button></form>')
            + (panel("Password", f'<form method="post" action="{base}/admin/me/reset" class="ku-row">{hidden}'
                                 f'<span>A mail with a link goes to {esc(me)}. A new password ends every sign-in '
                                 f'of yours; your tokens stay.</span>'
                                 f'<button>Send me a link to change the password</button></form>') if mail else "")
            + "</main>")
    return body


# ---------------------------------------------------------------------------------- the plugin
STORE: Store | None = None


def _pg_backend():
    """bin/pg_users.py when KI_DATABASE_URL is set, else None (the file store)."""
    if not os.environ.get("KI_DATABASE_URL", "").strip():
        return None
    default_path()                    # puts the core's bin/ on sys.path when it is not there yet
    import pg_users
    return pg_users


def _address_key(ip: str) -> str:
    """The client address as a limit counts it (bin/client_address.py): an IPv6 client by its /64."""
    default_path()                    # puts the core's bin/ on sys.path when it is not there yet
    import client_address
    return client_address.limit_key(ip)


def _host():
    """bin/host_access.py of the core: access from the git host."""
    default_path()                    # puts the core's bin/ on sys.path when it is not there yet
    import host_access
    return host_access


def _host_on():
    """bin/host_access.py when access from the git host is on (KI_HOST_ACCESS=on), else None."""
    host = _host()
    return host if host.enabled() else None


_HOST_SYNC: dict = {}
_HOST_SYNC_LOCK = threading.Lock()


def start_host_sync(usage=None, forget=None) -> bool:
    """"Sync now" on the Users tab: one run of bin/host_access.py in a thread of its own, so the page answers
    at once. -> False when a run of this process is still going. `forget` drops the cached verdicts after it."""
    with _HOST_SYNC_LOCK:
        running = _HOST_SYNC.get("thread")
        if running is not None and running.is_alive():
            return False

        def work() -> None:
            import io
            try:
                host = _host()
                import paths
                cfg = str(paths.config_file("ki.projects.toml"))
                synced = os.path.join(str(paths.data_home()), "synced-projects.json")
                host.run(cfg, synced, events=usage.event if usage is not None else None, out=io.StringIO())
            except Exception as e:  # noqa: BLE001 — the page shows the state of the snapshot, not this thread
                sys.stderr.write(f"users: the host access sync failed: {type(e).__name__}: {e}\n")
            finally:
                if callable(forget):
                    forget()

        thread = threading.Thread(target=work, name="users-host-sync", daemon=True)
        _HOST_SYNC["thread"] = thread
        thread.start()
        return True


def wait_host_sync(timeout: float) -> None:
    """Wait for a "Sync now" run of this process to end (the tests)."""
    thread = _HOST_SYNC.get("thread")
    if thread is not None:
        thread.join(timeout)


def default_path() -> str:
    """`<data>/users.json`. The data folder comes from the core (bin/paths.py)."""
    try:
        import paths
    except ImportError:
        # A checkout: <repo>/contrib/users -> <repo>/bin. An installed package (the Docker image):
        # bin/ sits next to the knowledge_index package in site-packages.
        here = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "bin")
        try:
            import knowledge_index
            installed = os.path.join(os.path.dirname(os.path.dirname(knowledge_index.__file__)), "bin")
        except ImportError:
            installed = here
        for d in (here, installed):
            if os.path.isfile(os.path.join(d, "paths.py")):
                sys.path.insert(0, d)
                break
        import paths
    return os.path.join(str(paths.data_home()), "users.json")


_STORE_LOCK = threading.Lock()


def store(core=None) -> Store:
    """The one Store of this process. The lock keeps the first concurrent calls from making two."""
    global STORE
    if STORE is None:
        with _STORE_LOCK:
            if STORE is None:
                STORE = Store(os.path.join(core.KI, "users.json") if core is not None else default_path())
    return STORE


def _ui():
    import admin  # bin/admin.py of the core: the look of the pages
    return admin.esc, admin.panel


class MailError(Exception):
    pass


def mail_config(core=None) -> dict:
    """KI_SMTP_* and KI_PUBLIC_URL: from `<data>/smtp.env` (KEY=VALUE lines), then from the environment."""
    cfg: dict[str, str] = {}
    try:
        folder = core.KI if core is not None else os.path.dirname(default_path())
        with open(os.path.join(folder, "smtp.env"), encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    cfg[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    for key in [k for k in cfg if k.startswith("KB_")]:         # smtp.env of an install made before the rename
        cfg.setdefault("KI_" + key[3:], cfg[key])
    for key in ("KI_SMTP_HOST", "KI_SMTP_PORT", "KI_SMTP_USER", "KI_SMTP_PASSWORD", "KI_SMTP_FROM", "KI_SMTP_TLS",
                "KI_PUBLIC_URL"):
        if os.environ.get(key):
            cfg[key] = os.environ[key]
    return cfg


def can_mail(cfg: dict) -> bool:
    return bool(cfg.get("KI_SMTP_HOST") and cfg.get("KI_SMTP_FROM"))


def send_mail(to: str, subject: str, text: str, cfg: dict) -> None:
    """One plain-text mail. Raises MailError with a text for the admin; never the password of the server."""
    if not can_mail(cfg):
        raise MailError("mail is not set up on this server (KI_SMTP_HOST, KI_SMTP_FROM)")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = cfg["KI_SMTP_FROM"], to, subject
    msg.set_content(text)
    mode = cfg.get("KI_SMTP_TLS", "starttls").lower()
    port = int(cfg.get("KI_SMTP_PORT") or (465 if mode == "ssl" else 587))
    try:
        if mode == "ssl":
            smtp = smtplib.SMTP_SSL(cfg["KI_SMTP_HOST"], port, timeout=20, context=ssl.create_default_context())
        else:
            smtp = smtplib.SMTP(cfg["KI_SMTP_HOST"], port, timeout=20)
        with smtp:
            if mode == "starttls":
                smtp.starttls(context=ssl.create_default_context())
            if cfg.get("KI_SMTP_USER"):
                smtp.login(cfg["KI_SMTP_USER"], cfg.get("KI_SMTP_PASSWORD", ""))
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        raise MailError(f"the mail server refused: {type(e).__name__}") from None


def send_link(s: Store, name: str, base: str, cfg: dict, invite: bool = False) -> None:
    """Mail a "choose a password" link to a user. `base` is the address of this server for the link."""
    name = (name or "").strip().lower()  # the name as the store keeps it: one spelling of the address
    if not EMAIL.match(name):
        raise UserError("The user name is no e-mail address: there is nowhere to send the mail.")
    if not can_mail(cfg):
        raise UserError("Mail is not set up on this server.")
    ttl = INVITE_TTL if invite else RESET_TTL
    value = s.start_reset(name, ttl, invite=invite)
    # The value goes in the fragment (#t=...): a browser never sends a fragment, so no access log of nginx
    # or of a proxy holds it. A small script of the core page puts it into the form (admin.FRAGMENT_SCRIPT).
    link = f"{base.rstrip('/')}/admin/reset#t={value}"
    hours = int(ttl // 3600)
    lead = ("You have an account on the knowledge base." if invite
            else "Somebody asked for a new password for your account on the knowledge base.")
    text = (f"{lead}\n\nUser name: {name}\n\nOpen this link and choose a password. It works once, for "
            f"{hours} hour{'s' if hours != 1 else ''}:\n\n{link}\n\n"
            + ("" if invite else "If you did not ask for it, do nothing: your password stays.\n"))
    try:
        send_mail(name, "Knowledge base: choose your password", text, cfg)
    except MailError as e:
        with s._changing():  # the mail did not leave: the link must not stay open, and a retry must not wait
            rec = s._user(name)
            rec.pop("invite" if invite else "reset", None)
            if not invite and rec.get("reset_mails"):
                rec["reset_mails"].pop()   # a mail that did not go does not count against the day
            s._save()
        raise UserError(f"The mail did not go out: {e}.") from None


def login(body: dict, core) -> tuple:
    """The login webhook: the password of the user, or a token of the user in the password field.
    `purpose` "page" (set by ki-http for the admin pages) puts the sign-in token in the page quota."""
    try:
        return 200, {"token": store(core).login(str(body.get("username", "")), str(body.get("password", "")),
                                                str(body.get("ip", "")), str(body.get("purpose", "agent")),
                                                passwords=not sso_only(core))}
    except Locked as e:
        return 429, {"message": str(e)}, {"Retry-After": str(e.retry)}
    except Busy as e:
        return 503, {"message": str(e)}, {"Retry-After": "5"}
    except Unreadable as e:
        _warn_once(f"users: {e}")
        return 503, {"message": "The users store is not available. Tell an admin."}, {"Retry-After": "30"}
    except UserError as e:
        return 401, {"message": str(e)}
    except OSError as e:  # the sign-in token cannot be saved (a full disk, a read-only folder)
        _warn_once(f"users: cannot save a sign-in ({type(e).__name__})")
        return 503, {"message": "The sign-in cannot be saved on the server (its disk). Tell an admin."}


# ---------------------------------------------------------------------------------- single sign-on and SCIM
_MODULES: dict[str, object] = {}


def _sibling(name: str):
    """sso.py and scim.py next to this file, loaded by path: the plugin loader puts this folder on sys.path
    only while plugin.py runs."""
    if name not in _MODULES:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            f"ki_users_{name}", os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{name}.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MODULES[name] = mod
    return _MODULES[name]


def _sso_env(core=None) -> dict:
    """The environment, with KI_PUBLIC_URL from `<data>/smtp.env` when the environment has none."""
    env = dict(os.environ)
    if not env.get("KI_PUBLIC_URL"):
        public = mail_config(core).get("KI_PUBLIC_URL")
        if public:
            env["KI_PUBLIC_URL"] = public
    return env


def sso_settings(core=None) -> dict | None:
    """The SSO settings (sso.config), or None when SSO is off or set up wrong (logged once)."""
    sso = _sibling("sso")
    try:
        return sso.config(_sso_env(core))
    except sso.ConfigError as e:
        _warn_once(f"users: single sign-on is off: {e}")
        return None


def sso_error(core=None) -> str | None:
    """Why the SSO settings do not load (for the Users tab), or None when they load or SSO is off."""
    sso = _sibling("sso")
    try:
        sso.config(_sso_env(core))
    except sso.ConfigError as e:
        return str(e)
    return None


def sso_only(core=None) -> bool:
    """KI_SSO_ONLY=on: no password sign-in. Read on its own, so it holds (fails closed) also when the rest of
    the SSO settings do not load: a broken group map must not bring old passwords back."""
    return _sibling("sso")._on(os.environ.get("KI_SSO_ONLY"))


_PROVIDER: dict = {}
_PROVIDER_LOCK = threading.Lock()


def provider(core=None):
    """The one sso.Provider of this process for the current settings (a new one when they change)."""
    cfg = sso_settings(core)
    if cfg is None:
        return None
    backend = _pg_backend()
    key = json.dumps({k: (sorted(v) if isinstance(v, set) else v) for k, v in cfg.items()}, sort_keys=True) \
        + f"|pg={backend is not None}"
    with _PROVIDER_LOCK:
        if _PROVIDER.get("key") != key:
            sso = _sibling("sso")
            # Postgres: the sign-ins in progress are shared, so any replica may take the callback.
            states = sso.PgStates(backend.pg_state) if backend is not None else None
            _PROVIDER.update(key=key, provider=sso.Provider(cfg, states=states))
        return _PROVIDER["provider"]


def sso_info(core) -> dict | None:
    """For the sign-in pages: {"label": button text, "password": password sign-in still on}, or None."""
    cfg = sso_settings(core)
    return None if cfg is None else {"label": cfg["label"], "password": not sso_only(core)}


def sso_start(req: dict, core) -> tuple[str, str]:
    """`/sso/start`: req has `purpose` ("page" or "agent") and `txn` (the browser sign-in of an agent).
    -> (the provider's URL, the value of the browser cookie). Raises sso.SSOError."""
    prov = provider(core)
    if prov is None:
        raise _sibling("sso").SSOError("Single sign-on is not set up on this server.")
    purpose = "page" if req.get("purpose") == "page" else "agent"
    return prov.start(purpose, str(req.get("txn", "")) if purpose == "agent" else "")


def sso_finish(req: dict, core) -> dict:
    """`/sso/callback`: req has `query` and `browser` (the cookie value). -> {"token", "user", "purpose",
    "txn"} after a good sign-in, else {"error", "purpose", "txn"}: the text for the person and where the
    sign-in came from."""
    sso = _sibling("sso")
    prov = provider(core)
    if prov is None:
        return {"error": "Single sign-on is not set up on this server.", "purpose": "page", "txn": ""}
    entry: dict = {}
    try:
        got = prov.finish(req.get("query") or {}, str(req.get("browser") or ""))
        entry = got
        cfg = prov.cfg
        managed = bool(cfg["group_map"])
        # With SCIM on, its groups are the truth for the rights; the groups claim is only recorded. The store
        # reads the groups and writes the rights in one transaction: a SCIM change meanwhile is not undone.
        s = store(core)
        group_map = cfg["group_map"]
        # An existing account is linked, and a new one made, by its e-mail only when the provider vouches for
        # the address, or the admin trusts this provider's e-mail claim (KI_SSO_TRUST_EMAIL: Entra sends no
        # email_verified).
        trusted = bool(got.get("email_verified")) or bool(cfg.get("trust_email"))
        token = s.sso_sign_in(got["email"], got["sub"], got["issuer"], got["groups"], None, managed,
                              got["purpose"], email_trusted=trusted,
                              rights_of=lambda groups: sso.rights_for(groups, group_map),
                              scim_groups=bool(scim_token()), forget=req.get("forget"))
        # The account the token belongs to: after an e-mail change at the provider the linked subject still
        # names the old account, and the OAuth transaction and the audit must name that one too.
        user = s.user_by_key(token) or s.sso_name(got["email"], got["sub"], got["issuer"])
        return {"token": token, "user": user, "purpose": got["purpose"], "txn": got["txn"]}
    except (sso.SSOError, UserError) as e:
        entry = entry or getattr(e, "entry", None) or {}
        return {"error": str(e), "purpose": entry.get("purpose", "page"), "txn": entry.get("txn", "")}
    except OSError as e:   # the users store cannot be written
        _warn_once(f"users: cannot save an SSO sign-in ({type(e).__name__})")
        return {"error": "The sign-in cannot be saved on the server. Tell an admin.",
                "purpose": entry.get("purpose", "page"), "txn": entry.get("txn", "")}


def scim_token() -> str:
    """KI_SCIM_TOKEN when it is long enough to be a secret, else "" (SCIM off)."""
    token = os.environ.get("KI_SCIM_TOKEN", "").strip()
    least = _sibling("scim").MIN_TOKEN
    if token and len(token) < least:
        _warn_once(f"users: SCIM is off: KI_SCIM_TOKEN must have {least} characters or more")
        return ""
    return token


def http(req: dict, core):
    """SCIM 2.0 at /scim/v2/ (scim.py). None (the core answers 404) while KI_SCIM_TOKEN is unset."""
    scim = _sibling("scim")
    token = scim_token()
    if not token:
        return None
    headers = {"Content-Type": scim.MEDIA, "Cache-Control": "no-store"}

    def answer(status: int, doc) -> tuple:
        return status, headers, b"" if doc is None else json.dumps(doc).encode()

    if not scim.authorized((req.get("headers") or {}).get("Authorization"), token):
        headers["WWW-Authenticate"] = 'Bearer realm="ki-scim"'
        return answer(401, scim.error(401, "a valid bearer token is required"))
    sso = _sibling("sso")
    try:
        group_map = sso.group_map(_sso_env(core))
    except sso.ConfigError as e:
        return answer(503, scim.error(503, f"the group map is wrong: {e}"))
    cfg = sso_settings(core)
    domains = cfg["domains"] if cfg else set()

    def check_name(name: str) -> str | None:
        if not NAME_RE.match(name):
            return "a userName has 1 to 80 letters, numbers and . _ @ + - only"
        if domains and name.rpartition("@")[2] not in domains:
            return "this e-mail domain may not use this server"
        return None

    s = store(core)
    base = _sso_env(core).get("KI_PUBLIC_URL", "")
    worker = scim.Scim(s, group_map, sso.rights_for, base, check_name)
    try:
        status, doc = scim.dispatch(worker, req["method"], req["path"], req.get("query") or {},
                                    req.get("body") or b"")
    except Unreadable:
        return answer(503, scim.error(503, "the users store is not available"))
    except OSError as e:
        _warn_once(f"users: SCIM cannot save ({type(e).__name__})")
        return answer(503, scim.error(503, "the users store cannot be written"))
    if status >= 400:
        # A refused request saved nothing (the store rolled it back): no session ends for it.
        worker.changed, worker.ended = False, set()
    if worker.changed and callable(req.get("forget")):
        req["forget"]()                     # cached verdicts of tokens go: a change holds at once
    for name in sorted(worker.ended):
        if callable(req.get("drop_sessions")):
            req["drop_sessions"](name)      # a deactivated or removed person's page sessions end now
    if status == 201 and isinstance(doc, dict) and (doc.get("meta") or {}).get("location"):
        headers["Location"] = doc["meta"]["location"]   # RFC 7644 3.3: the created resource
    if req["method"] != "GET" and status < 400 and callable(req.get("audit")):
        req["audit"](f"scim {req['method'].lower()}", req["path"][len(scim.PREFIX):][:120])
    return answer(status, doc)


def logout(token: str, core, raise_errors: bool = False) -> None:
    """A sign-in token that nothing holds any more ends (a browser sign-in of an agent that never finished, a
    revoked client). A key stays. The sessions of the pages call logout_page. A failure of the store is
    warned about; `raise_errors` also passes it on, so that bin/oauth.py keeps the logout for a later try."""
    try:
        store(core).end_signin(token)
    except (UserError, OSError) as e:
        _warn_once(f"users: cannot end a sign-in token ({type(e).__name__})")
        if raise_errors:
            raise


def logout_hash(digest: str, core, raise_errors: bool = False) -> None:
    """logout() for a token known only by its SHA-256 (bin/oauth.py after a restart)."""
    try:
        store(core).end_signin_hash(digest)
    except (UserError, OSError) as e:
        _warn_once(f"users: cannot end a sign-in token ({type(e).__name__})")
        if raise_errors:
            raise


def logout_page(token: str, core) -> None:
    """A session of the pages ended: the sign-in token made for that session ends. A token of an agent that
    the person typed into the password field stays."""
    try:
        store(core).end_signin(token, page_only=True)
    except (UserError, OSError) as e:
        _warn_once(f"users: cannot end a sign-in token ({type(e).__name__})")


def permissions(token: str, projects: list[str], core) -> tuple[int, dict]:
    try:
        return store(core).permissions(token, projects)
    except UserError as e:  # the store itself is broken: an outage, not a refusal
        sys.stderr.write(f"users: {e}\n")
        return 503, {"message": "the users store is not available"}


def revision(core=None):
    """The save counter of the users in Postgres, or None for the file store. ki-http compares it to the one it
    saw: a change through another process or the command line ends its cached verdicts at once."""
    backend = _pg_backend()
    if backend is None:
        return None
    try:
        return backend.rev()
    except OSError:
        return None


def role(token: str, core) -> str | None:
    """Who may sign in to the pages with this token: "admin", "member" (the own tokens only) or nobody."""
    s = store(core)
    if s.user_by_key(token) is None:
        return None
    return "admin" if s.admin_by_key(token) else "member"


def public_page(req: dict, core) -> tuple[int, str, str]:
    """"Forgot the password?" and the page of a mail link. No session: the answer never tells whether a
    name exists, a link is built only from KI_PUBLIC_URL, and the link itself is the proof on /reset."""
    esc, panel = _ui()
    s, cfg, base = store(core), mail_config(core), req["base"]
    back = f'<p><a href="{base}/admin/login">Back to the sign-in</a></p>'

    def box(title: str, inner: str) -> tuple[int, str, str]:
        return 200, f"KI · {title.lower()}", f'<main class="login">{panel(title, inner)}</main>'

    if sso_only(core):
        return box("Password sign-in is off", "<p>This server signs people in through the company account only. "
                                              f"Use the single sign-on button.</p>{back}")
    if req["path"] == "/forgot":
        if not (can_mail(cfg) and cfg.get("KI_PUBLIC_URL")):
            return box("Forgot the password", f"<p>This server sends no mail. Ask an admin for a new key.</p>{back}")
        if req["method"] == "POST":
            name = str(req["form"].get("username", "")).strip().lower()
            _mail_later(s, name, cfg, req["audit"])
            return box("Forgot the password", "<p>If this account exists, a mail with a link is on its way. "
                                              f"The link works once, for one hour.</p>{back}")
        return box("Forgot the password",
                   f'<form method="post" action="{base}/admin/forgot"><label for="u">Your user name (e-mail)</label>'
                   f'<input id="u" name="username" autocomplete="username" autofocus required>'
                   f'<p><button class="primary">Send me a link</button></p></form>{back}')

    # A link of an older version carries the value in the query (?t=); a new one in the fragment, which the
    # page script copies into the form. A GET without a value shows the form: the POST checks the value.
    value = str(req["form"].get("t") or req["query"].get("t") or "")
    script = _fragment_script()
    if req["method"] == "GET" and not value and script:
        return box("Choose a password", _reset_form(base, "", "", "") + script
                   + "<noscript><p>This page needs JavaScript to read the link.</p></noscript>")
    if not value:
        # A POST without the value: a reload of the page lost it (the page script takes it out of the
        # address). The link itself may still work.
        return box("Choose a password", "<p>This page has no link value. Open the link from the mail again.</p>"
                                        f'<p><a href="{base}/admin/forgot">Forgot the password?</a></p>')
    name = s.reset_user(value)
    if name is None:
        return box("Choose a password", f"<p>This link does not work any more. Ask for a new mail.</p>"
                                        f'<p><a href="{base}/admin/forgot">Forgot the password?</a></p>')
    error = ""
    if req["method"] == "POST":
        first, second = str(req["form"].get("password", "")), str(req["form"].get("again", ""))
        try:
            if first != second:
                raise UserError("The two passwords are not the same.")
            s.finish_reset(value, first)
            req["audit"]("password set", name)
            # The sign-in tokens of the old password are gone: the cached verdicts and the open
            # admin sessions that stand on them go too.
            if callable(req.get("forget")):
                req["forget"]()
            if callable(req.get("drop_sessions")):
                req["drop_sessions"](name)
            return box("Choose a password", f'<p>The password is set. Sign in with <b>{esc(name)}</b>.</p>'
                                            f'<p><a href="{base}/admin/login">Sign in</a></p>')
        except UserError as e:
            error = f'<p class="bad">{esc(str(e))}</p>'
    return box("Choose a password", _reset_form(base, value, name, error))


_MAIL_QUEUE: "queue.Queue | None" = None
_MAIL_LOCK = threading.Lock()


def _mail_later(s: Store, name: str, cfg: dict, audit) -> None:
    """A "forgot" mail, sent by one background thread. The answer to the person comes at once for every
    name: a talk with the mail server would show by its time that the name exists. A full queue (a flood)
    drops the request; the answer is the same."""
    global _MAIL_QUEUE
    with _MAIL_LOCK:
        if _MAIL_QUEUE is None:
            _MAIL_QUEUE = queue.Queue(maxsize=100)
            threading.Thread(target=_mail_worker, args=(_MAIL_QUEUE,), name="users-mail", daemon=True).start()
    with contextlib.suppress(queue.Full):
        _MAIL_QUEUE.put_nowait((s, name, cfg, audit))


def _mail_worker(q) -> None:
    while True:
        s, name, cfg, audit = q.get()
        try:
            send_link(s, name, cfg["KI_PUBLIC_URL"], cfg)
            audit("password mail", name[:80])
        except Exception:  # noqa: BLE001 — no such user, a mail a moment ago, a mail failure: nobody waits
            pass
        finally:
            q.task_done()   # q.join() waits for the mails in the queue (the tests)


def _fragment_script() -> str:
    try:
        import admin
    except ImportError:
        return ""
    return getattr(admin, "FRAGMENT_SCRIPT", "")


def _reset_form(base: str, value: str, name: str, error: str) -> str:
    esc, _ = _ui()
    who = f"Account <b>{esc(name)}</b>. " if name else ""
    return (f'{error}<p>{who}{PW_MIN} characters or more.</p>'
            f'<form method="post" action="{base}/admin/reset"><input type="hidden" name="t" value="{esc(value)}">'
            f'<label for="p">New password</label><input id="p" name="password" type="password" '
            f'autocomplete="new-password" minlength="{PW_MIN}" autofocus required>'
            f'<label for="a">The same again</label><input id="a" name="again" type="password" '
            f'autocomplete="new-password" minlength="{PW_MIN}" required>'
            f'<p><button class="primary">Set the password</button></p></form>')


def _loses(before: dict, projects, is_admin: bool, disabled: bool) -> bool:
    """Does a save take something away from a user: disabled now, the admin right gone, or a project gone?"""
    if disabled and not before.get("disabled"):
        return True
    if before.get("admin") and not is_admin:
        return True
    old = before.get("projects")
    if old == "*":
        return projects != "*"
    return projects != "*" and bool(set(old or []) - set(projects or []))


def page(req: dict, core) -> tuple:
    """A page under /admin. The core has checked the session, the form's csrf value and who may open
    the tab. -> (status, title, body) or ("redirect", "login")."""
    s, path, form, me = store(core), req["path"], req["form"], req["user"]
    post = req["method"] == "POST"
    action = path.rsplit("/", 1)[1] if path.count("/") > 1 else ""
    if action and not post:
        return 404, "KI admin", "<main><section>Not found.</section></main>"

    if path == "/users" or path.startswith("/users/"):
        # The Users tab. An admin cannot take the own access away: that is how the last admin locks
        # everybody out.
        name, note, key = str(form.get("name", "")).strip(), "", None
        lost = action in ("revoke", "remove")  # the person loses access or rights: open sessions end
        host = _host_on()
        logins = str(form["logins"]).split() if host is not None and "logins" in form else None
        try:
            cfg = mail_config(core)
            if action == "hostsync":
                if host is None:
                    raise UserError("Access from the git host is off (KI_HOST_ACCESS).")
                note = ("The sync with the git hosts started. Reload this page in a minute." if
                        start_host_sync(req.get("usage"), req.get("forget")) else "A sync with the git hosts is running already.")
            elif action == "add":
                invite = can_mail(cfg) and bool(EMAIL.match(name)) and not sso_only(core)
                made = s.add(name, projects_from_form(form, sorted(core.PROJECTS)), form.get("admin") == "on",
                             key=not invite, source=form.get("nosource") != "on", host_logins=logins)
                if invite:
                    try:
                        send_link(s, name, cfg.get("KI_PUBLIC_URL") or req["base"], cfg, invite=True)
                        note = f"Added. A mail with a link went to {name.lower()}: the person chooses a password there."
                    except UserError as e:
                        note = f"Added, but: {e} Use \"Reset password\" to send the mail again."
                else:
                    key, note = (name.lower(), made), "Added. This server sends no mail to that name: give the key."
            elif action == "reset":
                send_link(s, name, cfg.get("KI_PUBLIC_URL") or req["base"], cfg)
                note = f"A mail with a link went to {name.lower()}."
            elif action == "key":
                key = (name.lower(), s.issue(name, "from admin"))
                note = 'One more key. The other tokens of the user stay: "Revoke all" ends them.'
            elif action in ("revoke", "remove", "save"):
                is_admin, disabled = form.get("admin") == "on", form.get("disabled") == "on"
                if name.lower() == me and (action != "save" or disabled or not is_admin):
                    raise UserError("This is your own account: ask another admin to do that.")
                if action == "revoke":
                    s.revoke(name)
                    note = "Revoked."
                elif action == "remove":
                    s.remove(name)
                    note = "Removed."
                else:
                    projects = projects_from_form(form, sorted(core.PROJECTS))
                    if name.lower() == me and not projects:
                        # No project: the permission webhook refuses every token of this admin, and the
                        # admin can no longer sign in to undo it.
                        raise UserError("Keep at least one project on your own account: without one you "
                                        "could not sign in any more.")
                    before = s.all().get(name.lower()) or {}
                    lost = _loses(before, projects, is_admin, disabled) or (
                        logins is not None and bool(set(before.get("host_logins") or []) - set(s._logins(logins))))
                    s.update(name, projects, is_admin, disabled, source=form.get("nosource") != "on", host_logins=logins)
                    note = "Saved."
            elif action:
                return 404, "KI admin", "<main><section>Not found.</section></main>"
        except UserError as e:
            note, key = str(e), None
        else:
            if action == "hostsync":
                req["audit"]("host access sync", "")
            elif action:
                if action != "reset":
                    req["forget"]()
                    # A new key or a save that takes nothing away keeps the person signed in.
                    if lost and name.lower() != me:
                        req["drop_sessions"](name)
                req["audit"](f"user {action}", name[:80])
        everyone = s.all()
        view = None
        if host is not None:
            snap, now = host.current(), req["now"]
            running = (_HOST_SYNC.get("thread") is not None and _HOST_SYNC["thread"].is_alive())
            view = {"grants": {n: sorted(host.host_grants(n, r.get("host_logins") or [], snap, now))
                               for n, r in everyone.items()},
                    "panel": host_panel(req["base"], req["csrf"], host.status(snap, now), now, running)}
        return 200, "KI admin · users", users_page(req["base"], req["csrf"], everyone, sorted(core.PROJECTS), me, note, key,
                                                   can_mail(mail_config(core)),
                                                   online_panel(me, s.seen(), req["now"], ONLINE_SECONDS), host=view,
                                                   sso_error=sso_error(core))

    if path == "/me" or path.startswith("/me/"):
        # "My tokens". The user is the one of the session, never a name from the form.
        rec = s.all().get(me)
        if rec is None or rec.get("disabled"):
            return "redirect", "login"
        note, key = "", ""
        try:
            if action == "add":
                key = s.issue(me, str(form.get("label", "")))
                note = "Made."
            elif action == "remove":
                s.remove_token(me, str(form.get("id", "")), keep_one=True)
                req["forget"]()
                note = "Removed. The token stopped."
            elif action == "reset":
                cfg = mail_config(core)
                send_link(s, me, cfg.get("KI_PUBLIC_URL") or req["base"], cfg)
                note = f"A mail with a link went to {me}."
            elif action:
                return 404, "KI admin", "<main><section>Not found.</section></main>"
        except UserError as e:
            note, key = str(e), ""
        else:
            if action:
                req["audit"](f"token {action}")
        mail = can_mail(mail_config(core)) and bool(EMAIL.match(me))
        return 200, "KI · my tokens", me_page(req["base"], req["csrf"], me, s.all()[me]["tokens"], note, key, mail)

    return 404, "KI admin", "<main><section>Not found.</section></main>"


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="The KI's own users (plugin `users`).")
    ap.add_argument("--file", default=None, help="the users file (default <data>/users.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="add a user and print the key")
    a.add_argument("name")
    a.add_argument("--projects", default="*", help="`*` (default) or names split by commas")
    a.add_argument("--admin", action="store_true")
    a.add_argument("--no-source", action="store_true", help="answers about the code without the code itself")
    lg = sub.add_parser("logins", help="set the host logins of a user (access from the git host); none = remove")
    lg.add_argument("name")
    for p in (a, lg):
        for kind, site in (("github", "github.com"), ("gitlab", "gitlab.com"), ("bitbucket", "bitbucket.org")):
            p.add_argument(f"--{kind}", action="append", default=[], metavar="LOGIN",
                           help=f"the person's login on {site} (repeat for more; Bitbucket: the account id or UUID)")
        p.add_argument("--host", action="append", default=[], metavar="HOST:LOGIN",
                       help="a login on a self-hosted instance or a Gitea, e.g. git.example.com:ann. When the "
                            "source URL has a port, or the host is named github, gitlab, bitbucket or gitea, put "
                            "the host in square brackets: [gitlab.com:8443]:ann, [gitlab:8443]:ann, [gitlab]:ann "
                            "(git.example.com:8443:ann works too)")
    for cmd, text in (("key", "issue one more key"), ("revoke", "end every key"), ("remove", "remove the user")):
        sub.add_parser(cmd, help=text).add_argument("name")
    sub.add_parser("list", help="the users, without keys")
    args = ap.parse_args(argv)
    store = Store(args.file or default_path())

    def logins_of() -> list[str]:
        # `--github octocat` is github:octocat (github.com only); `--host git.example.com:ann` names one host.
        # The value of --bitbucket may hold a colon (an account id, 557058:aa): it is always the login.
        out = [v if v.lower().startswith(f"{kind}:") else f"{kind}:{v}" for kind in ("github", "gitlab", "bitbucket")
               for v in getattr(args, kind, [])]
        for v in getattr(args, "host", []):
            if ":" not in v:
                raise UserError(f"--host {v!r}: write host:login, e.g. git.example.com:ann")
            out.append(v)
        return out

    try:
        if args.cmd == "add":
            print(store.add(args.name, parse_projects(args.projects), args.admin, source=not args.no_source,
                            host_logins=logins_of()))
        elif args.cmd == "logins":
            store.update(args.name, host_logins=logins_of())
        elif args.cmd == "key":
            print(store.issue(args.name))
        elif args.cmd == "revoke":
            store.revoke(args.name)
        elif args.cmd == "remove":
            store.remove(args.name)
        else:
            for name, rec in sorted(store.all().items()):
                projects = rec["projects"] if rec["projects"] == "*" else ",".join(rec["projects"])
                flags = " ".join(f for f, on in (("admin", rec.get("admin")), ("no-source", not rec.get("source", True)),
                                                 ("disabled", rec.get("disabled")),
                                                 ("no-key", not rec.get("tokens"))) if on)
                logins = " ".join(rec.get("host_logins") or [])
                print(f"{name}\t{projects}\t{flags}" + (f"\t{logins}" if logins else ""))
    except UserError as e:
        print(f"users: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
