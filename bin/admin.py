#!/usr/bin/env python3
"""The admin pages of the shared server (bin/ki-http): /admin.

Who: the users named in KI_ADMINS (comma-separated) or, without it, in `<data>/admins.txt` (one name
per line), matched against the `uname`, `username`, `name`, `id` or `uid` the permission webhook
returns. An access plugin with a `role()` function (contrib/users) names its own admins and members
instead. Nobody else sees anything, not even that the page exists (404). No admin names and no access
plugin with roles -> no admin pages.

Sign-in: the same login as the browser sign-in of MCP clients (user name, password, the authenticator
code, through the login webhook). The token is checked like any tool call; then a session cookie
(random, HttpOnly, Secure behind TLS, SameSite=Strict; 15 minutes without a request, 8 hours at most)
stands for it. Every request checks
the token of the session again (cached KI_AUTH_CACHE_SECONDS): a removed token or a new password ends
the session, and a lost admin right ends the admin pages. Every form carries the session's own CSRF
token. Pages are plain HTML, no scripts. The password pages have an attempt limit (Throttle).

What it shows and does:
  * status: version, the graph (built when, nodes, edges), the last builds and failures, the warm
    helpers and their memory, cursors and sign-in clients in use, problems the build found;
  * usage: calls per tool, per day, per user, the slowest tools;
  * sign-in clients: the registered MCP clients; revoking one ends its refresh tokens;
  * rebuild: starts `bin/ki-refresh --force` (once at a time; nothing with KI_REBUILD=off);
  * settings: the add-on switches (`<data>/addons.json`) and the settings of bin/settings.py.

The pages are part of the core, not an add-on: ki-http shows them when there are admins, ki-api on
loopback without a token.

With KI_DATABASE_URL set the build history, the index history and the usage rows are read from Postgres
(bin/pg_state.py), and the storage panel shows the size of each table group. A database that is down
gives every page that reads it a plain message instead of its content; tool calls go on.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import hashlib
import html
import json
import math
import os
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.parse
import zipfile
from collections import OrderedDict, deque

import addons  # noqa: E402
import brand
import client_address
import ki_core
import warm

SESSION_TTL = 8 * 3600   # a session of the pages ends after this, whatever the person does
try:                     # ... and earlier after this time without a request (KI_ADMIN_SESSION_IDLE, seconds)
    SESSION_IDLE = max(60, int(os.environ.get("KI_ADMIN_SESSION_IDLE") or 900))
except ValueError:
    SESSION_IDLE = 900
COOKIE = "ki_admin"
ID_FIELDS = ("uname", "username", "name", "id", "uid")   # to show and to find a user
# The fields that may make a user an admin (KI_ADMINS, admins.txt): stable, unique identifiers only. The
# display `name` is not one of them: a webhook that lets a person choose the own name ("roman") must not
# make that person an admin.
ADMIN_FIELDS = ("uname", "username", "id", "uid")

# The one script an admin page may run (the CSP allows it by its hash, ki-http): a "choose a password"
# link carries its one-time value in the fragment (#t=...), which no access log sees; this copies it into
# the form field `t` and takes it out of the address bar.
FRAGMENT_SCRIPT = ("<script>(function(){var m=/^#t=([A-Za-z0-9_-]+)$/.exec(location.hash);if(!m)return;"
                   "var f=document.querySelector('input[name=t]');if(f)f.value=m[1];"
                   "history.replaceState(null,'',location.pathname+location.search);})();</script>")


def script_hash(tag: str = FRAGMENT_SCRIPT) -> str:
    """The CSP source of a <script> element: 'sha256-<base64 of its body>'."""
    import base64
    import hashlib
    body = tag[len("<script>"):-len("</script>")]
    return "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"


def admins(env: dict | None = None) -> set[str]:
    """KI_ADMINS (comma-separated), else `<data>/admins.txt` (one name per line, `#` comments): the
    file lets an operator name admins without editing the service unit."""
    env = os.environ if env is None else env
    names = [a for a in env.get("KI_ADMINS", "").split(",") if a.strip()]
    if not names:
        try:
            with open(os.path.join(ki_core.KI, "admins.txt"), encoding="utf-8") as f:
                names = [ln.split("#", 1)[0] for ln in f]
        except OSError:
            names = []
    return {a.strip().lower() for a in names if a.strip()}


def is_admin(user: dict, names: set[str]) -> bool:
    return any(str(user.get(k, "")).strip().lower() in names for k in ADMIN_FIELDS if user.get(k))


class Sessions:
    """The sessions of the pages, in memory. A session ends after `idle` seconds without a request and
    after `ttl` seconds in any case. An agent does not use a session: its token has its own rules."""

    def __init__(self, ttl: float = SESSION_TTL, idle: float | None = None):
        self.ttl = ttl
        self.idle = SESSION_IDLE if idle is None else idle
        self.items: dict[str, dict] = {}
        self.lock = threading.Lock()
        # (token) -> None, called when a session ends (sign-out, expiry, an admin change): ki-http ends the
        # sign-in token behind it in the access plugin. Called outside the lock; never raises.
        self.on_end = None

    def _ended(self, gone: list[dict]) -> None:
        for v in gone:
            if self.on_end is not None:
                try:
                    self.on_end(v["token"])
                except Exception:  # noqa: BLE001 — a sign-out never fails on the clean-up
                    pass

    def create(self, user: dict, token: str, admin: bool = True) -> str:
        """`admin` False: a person of the KI's own users who may open only the own tokens page."""
        sid = secrets.token_urlsafe(32)
        with self.lock:
            gone = self._expire()
            now = time.monotonic()
            self.items[sid] = {"user": user, "token": token, "csrf": secrets.token_urlsafe(24), "admin": admin,
                               "end": now + self.ttl, "exp": now + min(self.ttl, self.idle)}
        self._ended(gone)
        return sid

    def get(self, sid: str | None) -> dict | None:
        if not sid:
            return None
        with self.lock:
            gone = self._expire()
            found = self.items.get(sid)
            if found is not None:   # a request: the idle time starts again, the end of the session stays
                found["exp"] = min(found["end"], time.monotonic() + self.idle)
        self._ended(gone)
        return found

    def drop(self, sid: str | None) -> None:
        with self.lock:
            v = self.items.pop(sid or "", None)
        self._ended([v] if v else [])

    def drop_user(self, name: str) -> None:
        """End every session of a user whose key or rights an admin has just changed."""
        name = name.strip().lower()
        with self.lock:
            gone = [self.items.pop(sid) for sid in [k for k, v in self.items.items()
                    if any(str(v["user"].get(f, "")).strip().lower() == name for f in ID_FIELDS)]]
        self._ended(gone)

    def _expire(self) -> list[dict]:
        """Drop the ended sessions; the caller holds the lock and calls _ended with the result after it."""
        now = time.monotonic()
        return [self.items.pop(k) for k in [k for k, v in self.items.items() if v["exp"] < now]]


class Logins:
    """Half-done sign-ins waiting for the authenticator code (5 minutes)."""

    def __init__(self):
        self.items: dict[str, dict] = {}
        self.lock = threading.Lock()

    def put(self, challenge: str) -> str:
        lid = secrets.token_urlsafe(24)
        with self.lock:
            now = time.monotonic()
            for k in [k for k, v in self.items.items() if v["exp"] < now]:
                del self.items[k]
            self.items[lid] = {"challenge": challenge, "exp": now + 300}
        return lid

    def take(self, lid: str) -> str | None:
        with self.lock:
            v = self.items.pop(lid, None)
        return v["challenge"] if v and v["exp"] >= time.monotonic() else None


class Throttle:
    """A limit on attempts in a sliding window: per client address (IPv6: per /64, client_address.limit_key), and a tighter one while all addresses
    together pass `total`. The global cap never shuts the page for everybody: a flood from many addresses
    would then lock out every person. Over the cap, an address gets BUSY_PER_IP attempts in the window
    instead of `per_ip`: a person at a fresh address still signs in (password, then the code), a flooding
    address waits.

    Memory is bounded: at most MAX_IPS addresses, kept in the order of their last attempt. Expired ones
    leave from the front, a few per attempt; over MAX_IPS the address with the oldest attempt goes. An
    address keeps at most max(per_ip, BUSY_PER_IP) times, and the global list at most `total`."""

    BUSY_PER_IP = 5
    MAX_IPS = 10000

    def __init__(self, per_ip: int, total: int, window: float):
        self.per_ip, self.total, self.window = per_ip, total, window
        self.ips: "OrderedDict[str, list[float]]" = OrderedDict()
        self.all: deque[float] = deque()
        self.lock = threading.Lock()

    def hit(self, ip: str) -> int | None:
        """Count one attempt of `ip`. -> None when it may go on, else the seconds to wait."""
        if self.per_ip <= 0 and self.total <= 0:
            return None
        ip = client_address.limit_key(ip)
        now = time.monotonic()
        cut = now - self.window
        with self.lock:
            while self.all and self.all[0] <= cut:
                self.all.popleft()
            while self.ips:
                first, times = next(iter(self.ips.items()))
                if times and times[-1] > cut:
                    break
                del self.ips[first]
            mine = [t for t in self.ips.get(ip, ()) if t > cut]
            if len(mine) >= self.per_ip > 0:
                return int(mine[0] - cut) + 1
            if len(self.all) >= self.total > 0 and len(mine) >= self.BUSY_PER_IP:
                return int(mine[0] - cut) + 1
            mine.append(now)
            del mine[:-max(self.per_ip, self.BUSY_PER_IP)]
            if self.total > 0:
                self.all.append(now)
                while len(self.all) > self.total:   # enough to know that the cap is reached
                    self.all.popleft()
            self.ips[ip] = mine
            self.ips.move_to_end(ip)
            while len(self.ips) > self.MAX_IPS:     # a flood of addresses: the least recent goes
                self.ips.popitem(last=False)
        return None


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def login_throttle() -> Throttle:
    """KI_LOGIN_LIMIT attempts per client address (20) in KI_LOGIN_WINDOW seconds (300), at /admin/login,
    /authorize and /local/login. Over KI_LOGIN_LIMIT_ALL attempts of all addresses (2000) each address gets
    Throttle.BUSY_PER_IP. 0 = no limit."""
    return Throttle(_env_int("KI_LOGIN_LIMIT", 20), _env_int("KI_LOGIN_LIMIT_ALL", 2000),
                    _env_int("KI_LOGIN_WINDOW", 300))


def call_throttle() -> Throttle:
    """KI_CALL_LIMIT requests per caller (600) in a minute at /mcp and the tool routes: a signed-in user by
    name, the token API by client address. One caller that floods waits (429 with Retry-After); the others
    go on, so there is no cap over all callers. 0 = no limit."""
    return Throttle(_env_int("KI_CALL_LIMIT", 600), 0, 60)


def register_throttle() -> Throttle:
    """KI_OAUTH_REGISTER_LIMIT client registrations per address (20) per hour. Over
    KI_OAUTH_REGISTER_LIMIT_ALL of all addresses (2000) each address gets Throttle.BUSY_PER_IP. 0 = no limit."""
    return Throttle(_env_int("KI_OAUTH_REGISTER_LIMIT", 20), _env_int("KI_OAUTH_REGISTER_LIMIT_ALL", 2000), 3600)


_rebuild_lock = threading.Lock()
_rebuild_proc: subprocess.Popen | None = None


def building(lock_file: str | None = None) -> bool:
    """True while a build holds logs/update.lock. bin/ki-refresh keeps the file and takes a flock on it,
    so the file alone says nothing: a free flock means no build runs."""
    import fcntl
    lock_file = lock_file or os.path.join(ki_core.KI, "logs", "update.lock")
    try:
        fd = os.open(lock_file, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


REFRESH_BUSY = 75     # the exit code of `ki-refresh --force` when another build holds the lock
REBUILD_WAIT = 3.0    # seconds to wait for the started build to confirm that it took the lock


def _acked(ack: str, pid: int) -> bool:
    """True when ki-refresh wrote its own pid into the ack file: it holds the lock and builds."""
    try:
        with open(ack, encoding="utf-8") as f:
            return f.read().strip() == str(pid)
    except OSError:
        return False


REBUILD_OFF = ("This server does not build (KI_REBUILD=off): the builds run in the build job of this "
               "install, for example the CronJob of the Helm chart.")


def rebuild_allowed() -> bool:
    """False with KI_REBUILD=off: a server replica in Kubernetes, where a CronJob with the build cache and the
    build lock does the builds (deploy/helm/knowledge-index). The button would build in the wrong place."""
    return os.environ.get("KI_REBUILD", "on").strip().lower() != "off"


def rebuild(script: str | None = None) -> str:
    """Start one forced rebuild in the background; refuse while one runs. The lock covers the check and
    the start, and the last started process counts as running until it ends: ki-refresh takes the flock
    a moment after it starts, and a second click in that moment must not start a second build.

    A build of cron can take the lock between the check and the start, so a held lock says nothing
    about this child. The child itself confirms: ki-refresh writes its pid into the file
    KI_REFRESH_ACK once it holds the lock and starts the build. The page waits up to REBUILD_WAIT
    seconds for that line, or for the child to exit (75: another build runs; another code: it stopped)."""
    global _rebuild_proc
    if not rebuild_allowed():
        return REBUILD_OFF
    with _rebuild_lock:
        if building() or (_rebuild_proc is not None and _rebuild_proc.poll() is None):
            return "A build is already running."
        script = script or os.path.join(os.path.dirname(os.path.abspath(__file__)), "ki-refresh")
        logs = os.path.join(ki_core.KI, "logs")
        fd, ack = tempfile.mkstemp(prefix=".rebuild-ack.", dir=logs if os.path.isdir(logs) else None)
        os.close(fd)
        try:
            proc = _rebuild_proc = subprocess.Popen(
                [script, "--force"], cwd=ki_core.KI, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, env={**os.environ, "KI_REFRESH_ACK": ack})
            end = time.monotonic() + REBUILD_WAIT
            started = False
            while time.monotonic() < end and proc.poll() is None:
                if _acked(ack, proc.pid):
                    started = True
                    break
                time.sleep(0.05)
            started = started or _acked(ack, proc.pid)
        finally:
            try:
                os.unlink(ack)
            except OSError:
                pass
    code = proc.poll()
    if started:
        return "Rebuild started. It takes a few minutes; the status page shows it in the build log."
    if code == REFRESH_BUSY:
        return "A build is already running."
    if code is not None:
        return f"The rebuild stopped at once (exit code {code}). The status page shows the build log."
    return (f"The rebuild did not confirm its start within {REBUILD_WAIT:g} s. "
            "The status page shows whether it runs.")


# ---------------------------------------------------------------------------------- Postgres
def _pg() -> bool:
    return bool(os.environ.get("KI_DATABASE_URL", "").strip())


def _outage(e: BaseException) -> bool:
    """True for the error of a database that is down (pg_state.Unavailable), in Postgres mode only."""
    if not _pg() or not isinstance(e, OSError):
        return False
    import pg_state
    return isinstance(e, pg_state.Unavailable)


def _db_down() -> str:
    """'' when the database answers (or the state is in files), else why it does not."""
    if not _pg():
        return ""
    import pg_state
    try:
        with pg_state.session() as db:
            db.execute("SELECT 1")
        return ""
    except OSError as e:
        return str(e)


def _outage_note(why: str) -> str:
    return (f'<div class="note bad">{esc(why[:1].upper() + why[1:])}. Tool calls go on; this page shows what '
            f'it can without it and comes back when the database does.</div>') if why else ""


def _outage_page(title: str, tab: str):
    """A page builder that reads the database: when it is down, a page with the reason, not a broken
    connection."""
    def wrap(fn):
        def inner(base: str, csrf: str, *args, **kwargs) -> bytes:
            try:
                return fn(base, csrf, *args, **kwargs)
            except OSError as e:
                if not _outage(e):
                    raise
                return page(title, f"<main>{_outage_note(str(e))}</main>", base, tab, csrf)
        inner.__name__, inner.__doc__ = fn.__name__, fn.__doc__
        return inner
    return wrap


# ---------------------------------------------------------------------------------- facts
def _tail(path: str, n: int) -> list[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-n:]
    except OSError:
        return []


def _rss_mb(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        return None
    return None


_graph_counts: dict = {}


def graph_facts() -> dict:
    g = ki_core.GRAPH
    try:
        st = os.stat(g)
    except OSError:
        return {"built": "not built"}
    key = (st.st_mtime, st.st_size)
    if _graph_counts.get("key") != key:
        try:
            with open(g, encoding="utf-8") as f:
                data = json.load(f)
            repos: dict[str, int] = {}
            for n in data.get("nodes", []):
                repos[n.get("repo") or "?"] = repos.get(n.get("repo") or "?", 0) + 1
            _graph_counts.update(key=key, nodes=len(data.get("nodes", [])),
                                 edges=len(data.get("links") or data.get("edges") or []), repos=repos)
        except (OSError, ValueError):
            _graph_counts.update(key=key, nodes="?", edges="?", repos={})
    return {"built": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            "size_mb": round(st.st_size / 1e6, 1), "nodes": _graph_counts["nodes"],
            "edges": _graph_counts["edges"], "repos": _graph_counts["repos"]}


def status(oauth_server) -> dict:
    logs = os.path.join(ki_core.KI, "logs")
    db_down = _db_down()
    if _pg():
        builds = [] if db_down else _pg_tail("refresh", 8)
    else:
        builds = _tail(os.path.join(logs, "refresh.log"), 8)
    helpers = []
    for name, w in (("graph worker", warm._graph), ("qmd", warm._qmd)):
        proc = getattr(w, "proc", None) if w else None
        alive = proc is not None and proc.poll() is None
        helpers.append((name, "running" if alive else "not started", _rss_mb(proc.pid) if alive else None))
    return {
        "version": ki_core.VERSION, "contract": ki_core.API_CONTRACT, "graph": graph_facts(),
        "builds": builds, "failed": [b for b in builds if "exit=0" not in b],
        "building": building(os.path.join(logs, "update.lock")),
        "helpers": helpers, "server_mb": _rss_mb(os.getpid()),
        "cursors": len(ki_core.CURSORS.items),
        "clients": len(oauth_server.clients) if oauth_server else 0,
        "problems": _problems_line(),
        "db_down": db_down,
    }


def _pg_tail(kind: str, n: int) -> list[str]:
    import pg_state
    try:
        return pg_state.tail(kind, n)
    except pg_state.Unavailable:
        return []


def _problems_line() -> str:
    try:
        return ki_core.call_tool("problems", {}).split("\n", 1)[0]
    except Exception:  # noqa: BLE001 - the page must render without the index
        return "(problems index not built)"


# ---------------------------------------------------------------------------------- pages
STYLE = """:root{--page:#f4f4f2;--panel:#fcfcfb;--panel2:#f0efec;--line:#dddcd6;--ink:#0b0b0b;--ink2:#52514e;
--ink3:#7a7975;--accent:#2a78d6;--accent-soft:#2a78d61f;--track:#e8e7e3;--crit:#d03b3b;--good:#0ca30c;--top:#ffffff;
--btn:#1c1917;--btn-ink:#fff}
@media (prefers-color-scheme: dark){:root{--page:#111110;--panel:#1a1a19;--panel2:#202020;--line:#30302e;--ink:#ecebe6;
--ink2:#b4b3ad;--ink3:#8a8984;--accent:#3987e5;--accent-soft:#3987e526;--track:#2c2c2a;--crit:#e05656;--good:#0ca30c;
--top:#161615;--btn:#ecebe6;--btn-ink:#111110}}
*{box-sizing:border-box}body{font:13px/1.45 Inter,system-ui,sans-serif;margin:0;background:var(--page);color:var(--ink);
font-variant-numeric:tabular-nums}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
header{background:var(--top);border-bottom:1px solid var(--line);height:52px;padding:0 24px;display:flex;align-items:center;gap:28px}
header .brand{font-weight:700;font-size:16px;color:var(--ink)}header nav{display:flex;gap:22px;height:100%}
header nav a{color:var(--ink2);display:flex;align-items:center;border-bottom:2px solid transparent;padding-top:2px}
header nav a.on{color:var(--ink);font-weight:600;border-bottom-color:var(--accent)}
header nav a:hover{text-decoration:none;color:var(--ink)}
header .right{margin-left:auto;display:flex;gap:8px;align-items:center}
main{padding:20px 24px 32px;max-width:1440px;margin:0 auto}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:3px;margin-bottom:16px;min-width:0}
.panel>h2{font-size:14px;font-weight:600;margin:0;padding:11px 16px;border-bottom:1px solid var(--line);display:flex;gap:12px}
.panel>h2 small{margin-left:auto;font-weight:400;color:var(--ink3);font-size:12px}
.panel .body{padding:12px 16px}
.grid{display:grid;gap:16px}.g2{grid-template-columns:repeat(2,minmax(0,1fr))}.g3{grid-template-columns:repeat(3,minmax(0,1fr))}
@media (max-width:1100px){.g3{grid-template-columns:repeat(2,minmax(0,1fr))}}@media (max-width:760px){.g2,.g3{grid-template-columns:1fr}}
.grid>.panel{margin-bottom:0}.stack{display:flex;flex-direction:column;gap:16px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:3px;padding:10px 12px 8px}
.tile .k{font-size:12px;color:var(--ink2)}.tile .v{font-size:24px;font-weight:600;margin:2px 0 4px;letter-spacing:-.01em}
.tile .s{font-size:11px;color:var(--ink3)}
table{border-collapse:collapse;width:100%}th{font-weight:500;color:var(--ink2);font-size:12px;text-align:left;
padding:7px 10px;border-bottom:1px solid var(--line);background:var(--panel2);white-space:nowrap}
td{padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:middle}tr:last-child td{border-bottom:0}
td.n,th.n{text-align:right;white-space:nowrap}tr.total td{font-weight:600}
.ratio{height:3px;background:var(--track);border-radius:2px;margin-top:4px}.ratio i{display:block;height:3px;background:var(--accent);border-radius:2px}
.ratio.bad i{background:var(--crit)}
.bad{color:var(--crit)}.ok{color:var(--good)}.muted{color:var(--ink3)}code{font-size:12px}
pre{background:var(--panel2);border:1px solid var(--line);border-radius:3px;padding:10px 12px;margin:8px 0;overflow-x:auto;font-size:12px}.steps{margin:8px 0;padding-left:20px}.steps li{margin:4px 0}
button,.btn{font:inherit;padding:6px 12px;border:1px solid var(--line);border-radius:3px;background:var(--panel);color:var(--ink);cursor:pointer}
button.primary,a.btn.primary{display:inline-block;text-decoration:none;background:var(--btn);color:var(--btn-ink);border-color:var(--btn)}
.note{background:var(--accent-soft);border-left:3px solid var(--accent);padding:8px 12px;margin-bottom:16px}
.layout{display:grid;grid-template-columns:224px minmax(0,1fr);gap:16px}@media (max-width:900px){.layout{grid-template-columns:1fr}}
.filters h3{font-size:14px;margin:14px 0 6px;display:flex}.filters h3 span{margin-left:auto;color:var(--accent);font-weight:500}
.filters a{display:flex;gap:8px;align-items:center;color:var(--ink);padding:3px 0}.filters a:hover{text-decoration:none;color:var(--accent)}
.filters a .box{width:13px;height:13px;border:1px solid var(--ink3);border-radius:2px;flex:none}
.filters a.on .box{background:var(--accent);border-color:var(--accent)}.filters a .pct{margin-left:auto;color:var(--ink2)}
.filters hr{border:0;border-top:1px solid var(--line);margin:10px 0}
svg text{fill:var(--ink2);font:11px Inter,system-ui,sans-serif}svg .v{fill:var(--ink);font-size:12px}
svg .grid{stroke:var(--line)}svg .bar{fill:var(--accent)}svg .badbar{fill:none;stroke:var(--crit);stroke-width:1.5}
svg .badtxt{fill:var(--crit);font-weight:600}
main.login{max-width:360px;margin:12vh auto;padding:0}label{display:block;font-size:12px;color:var(--ink2);margin:12px 0 4px}
input{width:100%;padding:8px;border:1px solid var(--line);border-radius:3px;font:inherit;background:var(--page);color:var(--ink)}
footer.src{margin:24px 16px;font-size:12px;color:var(--ink2)}footer.src a{color:inherit}
form.inline{display:flex;gap:8px;align-items:center;margin:0}
select{padding:6px 8px;border:1px solid var(--line);border-radius:3px;font:inherit;background:var(--page);color:var(--ink)}"""


def esc(x) -> str:
    return html.escape(str(x))


# The access plugin the server started with (ki-http sets it once in make_server). The pages show its tabs
# and links, not the plugin that addons.json names now: a switch takes effect after a restart, and the
# pages must not change before the server does. Unset (ki-api, a test without a server): read addons.json.
UNSET = object()
_access = UNSET


def set_access(mod) -> None:
    global _access
    _access = mod


def access():
    if _access is not UNSET:
        return _access
    import plugins
    return plugins.access(addons.enabled())


def plugin_tabs() -> list:
    """The admin pages of the active plugins other than the access plugin (bin/plugins.py tabs):
    [(label, path, who, after, module)]."""
    import plugins
    acc = access()
    try:
        return [t for t in plugins.tabs() if t[4] is not acc]
    except Exception:  # noqa: BLE001 — a broken plugin never takes the pages down
        return []


def page(title: str, body: str, base: str = "", tab: str = "", csrf: str = "", right: str = "",
         member: bool = False) -> bytes:
    """`member`: the signed-in person is no admin and sees only the own tokens and the how-to."""
    nav = ""
    if csrf:
        tabs = [("Status", ""), ("Index", "/index"), ("Usage", "/usage"), ("Tools", "/tools"),
                ("Clients", "/clients"), ("Settings", "/settings"), ("How to", "/howto")]
        import feedback
        if feedback.enabled():
            tabs.insert(-1, ("Feedback", "/feedback"))
        extra = [tuple(t[:3]) for t in getattr(access(), "TABS", None) or []]  # the access plugin's own pages
        for label, path, _who in extra:
            tabs.insert(-1, (label, path))
        for label, path, who, after, _mod in plugin_tabs():   # the pages of the other plugins (audit)
            if who != "admin":
                extra.append((label, path, who))
            at = next((i + 1 for i, (t, _p) in enumerate(tabs) if t == after), len(tabs) - 1)
            tabs.insert(at, (label, path))
        if member:
            tabs = [(label, path) for label, path, who in extra if who == "member"] + [("How to", "/howto")]
        links = "".join(f'<a href="{base}/admin{p}" class="{"on" if tab == t else ""}">{t}</a>' for t, p in tabs)
        nav = (f'<header><span class="brand">KI admin</span><nav>{links}</nav><div class="right">{right}'
               f'<form method="post" action="{base}/admin/logout"><input type="hidden" name="csrf" '
               f'value="{esc(csrf)}"><button>Sign out</button></form></div></header>')
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{esc(title)}</title>'
            f'{brand.ICON_LINK}<style>{STYLE}</style></head><body>{nav}{body}<footer class="src"><a href="{esc(ki_core.SOURCE_URL)}">'
            f'Source</a> · AGPL-3.0-or-later</footer></body></html>').encode()


def panel(title: str, inner: str, note: str = "") -> str:
    small = f"<small>{esc(note)}</small>" if note else ""
    return f'<section class="panel"><h2>{esc(title)}{small}</h2><div class="body">{inner}</div></section>'


def login_page(base: str, step: str = "password", lid: str = "", error: str = "") -> bytes:
    err = f'<p class="bad">{esc(error)}</p>' if error else ""
    if step == "code":
        fields = (f'<input type="hidden" name="lid" value="{esc(lid)}"><label for="c">Authenticator code</label>'
                  '<input id="c" name="code" autocomplete="one-time-code" inputmode="numeric" autofocus required>')
    else:
        fields = ('<label for="u">User name</label><input id="u" name="username" autocomplete="username" autofocus required>'
                  '<label for="p">Password</label><input id="p" name="password" type="password" '
                  'autocomplete="current-password" required>')
    sso = sso_info() if step != "code" else None
    forgot = (f'<p><a href="{base}/admin/forgot">Forgot the password?</a></p>'
              if "/forgot" in (getattr(access(), "PUBLIC", None) or []) and not (sso and not sso["password"]) else "")
    form = f'<form method="post" action="{base}/admin/login">{fields}<p><button class="primary">Sign in</button></p></form>'
    button = ""
    if sso:
        button = (f'<p><a class="btn primary" href="{base}/sso/start?for=page">Sign in with {esc(sso["label"])}</a></p>')
        if not sso["password"]:   # password sign-in is off: a key still works there (the way in when the provider is down)
            form = ('<details><summary>Sign in with a key</summary>'
                    + form.replace(">Password</label>", ">Key</label>") + '</details>')
    body = (f'<main class="login">' + panel("KI admin · sign in", f'{err}{button}{form}{forgot}') + '</main>')
    return page("KI admin · sign in", body)


def sso_info() -> dict | None:
    """The single sign-on of the access plugin ({"label", "password"}), or None (bin/plugins.py)."""
    fn = getattr(access(), "sso_info", None)
    if not callable(fn):
        return None
    try:
        info = fn(ki_core)
    except Exception:  # noqa: BLE001 — a broken plugin never takes the sign-in page down
        return None
    if not isinstance(info, dict) or not info.get("label"):
        return None
    return {"label": str(info["label"]), "password": bool(info.get("password", True))}


def _license_notes() -> str:
    """The calm notices of the license (bin/license.py notices): the key ends soon, more users than seats."""
    try:
        import license
        return "".join(f'<div class="note">License: {esc(n)}.</div>' for n in license.notices())
    except Exception:  # noqa: BLE001 — a notice never breaks the page
        return ""


def status_page(base: str, csrf: str, s: dict, user: dict, note: str = "") -> bytes:
    g = s["graph"]
    repos = ", ".join(f"{k} {v}" for k, v in sorted(g.get("repos", {}).items(), key=lambda kv: -kv[1]))
    builds = "".join(f'<tr><td class="{"ok" if "exit=0" in b else "bad"}">{esc(b)}</td></tr>'
                     for b in reversed(s["builds"])) or "<tr><td>no builds logged</td></tr>"
    helpers = "".join(f"<tr><td>{esc(n)}</td><td>{esc(st)}</td><td>{esc(m) + ' MB' if m else ''}</td></tr>"
                      for n, st, m in s["helpers"])
    rebuild_btn = ("<p>A build is running.</p>" if s["building"] else
                   f"<p>{esc(REBUILD_OFF)}</p>" if not rebuild_allowed() else
                   f'<form method="post" action="{base}/admin/rebuild"><input type="hidden" name="csrf" '
                   f'value="{esc(csrf)}"><button class="primary">Rebuild now</button></form>')
    body = (f'<main>{f"<div class=note>{esc(note)}</div>" if note else ""}{_outage_note(s.get("db_down", ""))}'
            f'{_license_notes()}'
            f'<section class=panel><h2>Knowledge base</h2><div class=body><table>'
            f'<tr><th>Version</th><td>{esc(s["version"])} (tool contract {esc(s["contract"])})</td></tr>'
            f'<tr><th>Graph</th><td>built {esc(g.get("built"))}, {esc(g.get("nodes"))} nodes, '
            f'{esc(g.get("edges"))} edges, {esc(g.get("size_mb"))} MB</td></tr>'
            f'<tr><th>Projects</th><td>{esc(repos)}</td></tr>'
            f'<tr><th>Problems</th><td>{esc(s["problems"])}</td></tr>'
            f'<tr><th>In use</th><td>{s["cursors"]} cursors, {s["clients"]} sign-in clients, server '
            f'{esc(s["server_mb"])} MB</td></tr>'
            f'<tr><th>Signed in as</th><td>{esc(next((user.get(k) for k in ID_FIELDS if user.get(k)), "?"))}</td></tr>'
            f'</table></div></section>'
            f'<section class=panel><h2>Builds{" — <span class=bad>last failed</span>" if s["failed"] and s["builds"] and "exit=0" not in s["builds"][-1] else ""}</h2>'
            f'<div class=body><table>{builds}</table><p></p>{rebuild_btn}</div></section>'
            f'<section class=panel><h2>Warm helpers</h2><div class=body><table>{helpers}</table></div></section></main>')
    return page("KI admin", body, base, "Status", csrf)


def client_users(c: dict) -> str:
    """Who signed in through a client, newest first, with the time of the last sign-in or refresh."""
    users = c.get("users") or {}
    if not users:
        return "—"
    return "<br>".join(f"{esc(u)} <small>({esc(time.strftime('%Y-%m-%d %H:%M', time.localtime(t)))})</small>"
                       for u, t in sorted(users.items(), key=lambda kv: -kv[1]))


# The files that the how-to page offers for download: the published name -> the source path under the
# root of the KI and the media type. A fixed list, so a name in the URL never reaches the file system.
HOWTO_FILES = {
    "ki.md": ("skills/ki/SKILL.md", "text/markdown; charset=utf-8"),
    "doc-organization.md": ("skills/doc-organization/SKILL.md", "text/markdown; charset=utf-8"),
    "ki-reminder.py": ("skills/ki/install/ki-reminder.py", "text/x-python; charset=utf-8"),
    "ki-guard.py": ("skills/ki/install/ki-guard.py", "text/x-python; charset=utf-8"),
}


# One download with everything of "Set up Claude Code": the folders as ~/.claude (or .claude/ of a repository)
# holds them, and install.py that copies them and merges the hook and the CLAUDE.md rule.
HOWTO_BUNDLE = "ki-claude-setup.zip"
HOWTO_BUNDLE_FILES = {
    "skills/ki/SKILL.md": "ki.md",
    "skills/doc-organization/SKILL.md": "doc-organization.md",
    "hooks/ki-reminder.py": "ki-reminder.py",
    "hooks/ki-guard.py": "ki-guard.py",
}

# The tools that the guard hook checks: a search with no ki call before it is refused.
GUARD_MATCHER = "Grep|Glob|Agent|Task"

CLAUDE_MD_RULE = ("## Code search\n"
                  "Ask the `ki` MCP tools before Grep, Glob or a search sub-agent, unless you already know the "
                  "file. Pick the tool by the question:\n"
                  "- who calls X, what breaks if X changes -> `graph_affected` (the call sites, also across repos)\n"
                  "- an endpoint, a frontend call, which controller serves a URL -> `contracts_search`\n"
                  "- one symbol and its neighbours -> `graph_explain`; how A reaches B -> `graph_routes`\n"
                  "- how something works, where the docs say it -> `search`\n"
                  "Exact text (a field name, a config key, an error message) is a job for grep: `code_grep` or Grep.\n"
                  "When you delegate a search to a sub-agent, tell it the same.\n"
                  "The index is as old as its last build: read the lines it names before you change them, but do not "
                  "repeat its search with grep.")
# The rule of 2026-11-26. "Also a search for one word" made agents call code_grep for everything and never
# the graph (A/B run 2026-11-30, 47 of 47 calls): install.py replaces it with the rule above.
CLAUDE_MD_ONE_WORD_RULE = ("## Code search\n"
                           "Start every search of the code with the `ki` skill and its MCP tools, also a search for one "
                           "word. Go to Grep, Glob or a search sub-agent first only when you already know the file.\n"
                           "When you delegate a search to a sub-agent, tell it to use the `ki` tools.\n"
                           "The index is as old as its last build: check a claim against the file before you rely on it.")
# The rule as it read before kb was renamed to ki: install.py replaces it with the new one.
CLAUDE_MD_KB_RULE = ("## Code search\n"
                     "Start every search of the code with the `kb` skill and its MCP tools, also a search for one "
                     "word. Go to Grep, Glob or a search sub-agent first only when you already know the file.\n"
                     "When you delegate a search to a sub-agent, tell it to use the `kb` tools.\n"
                     "The index is as old as its last build: check a claim against the file before you rely on it.")
# The rule of the installers before 2026-11-26. install.py replaces it; a text that a person changed stays.
CLAUDE_MD_OLD_RULE = ("## Code questions\n"
                      "For \"how does X work\", \"what connects to Y\" and \"what breaks if I change Z\" "
                      "questions, use the `kb` skill and its MCP tools before grep.\n"
                      "When you delegate such a question to a sub-agent, tell it to use the `kb` tools.\n"
                      "The index is as old as its last build: check a claim against the file before you rely "
                      "on it.")

INSTALL_PY = r'''#!/usr/bin/env python3
"""Set up Claude Code for the ki: the skills, the two hooks, the CLAUDE.md rule and the MCP server, then check it.

  python3 install.py                                   for yourself: ~/.claude, ~/.claude/CLAUDE.md
  python3 install.py --project <repo>                  for a team: <repo>/.claude, <repo>/CLAUDE.md (commit them)
  ... --mcp-command ki-mcp                             register a local KI (uv tool install knowledge-index)
  ... --mcp-url http://127.0.0.1:8899/mcp              register a KI server; the token comes from $KI_TOKEN
  ... --check                                          check everything above; exit 1 when a part fails

A repeat changes nothing new. Hooks, servers and text that are already there stay. On Windows run it with
`py -3` or `python`; the hooks then use the same interpreter (or name one with --python).
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ["skills/ki/SKILL.md", "skills/doc-organization/SKILL.md", "hooks/ki-reminder.py", "hooks/ki-guard.py"]
RULE = __RULE__
OLD_RULE = __OLD_RULE__
KB_RULE = __KB_RULE__
ONE_WORD_RULE = __ONE_WORD_RULE__
# event, matcher, script: the reminder on a prompt; the guard after a search (soft, the default: a note)
# and before it (hard, KI_GUARD=hard: a refusal). One script, each mode acts on its own event.
HOOKS = [("UserPromptSubmit", None, "ki-reminder.py"), ("PostToolUse", __MATCHER__, "ki-guard.py"),
         ("PreToolUse", __MATCHER__, "ki-guard.py")]
SERVER = "ki"
LEGACY_SERVER = "kb"      # before the rename to ki; an old entry still counts as the server
LEGACY_HOOKS = ("kb-reminder.py", "kb-guard.py")


def default_python() -> str:
    """The command the hooks run with. Windows has no python3 unless someone made one."""
    if os.name != "nt":
        return "python3"
    return "py -3" if shutil.which("py") else "python"


def places(args):
    if args.project:
        root = os.path.abspath(args.project)
        return root, os.path.join(root, ".claude"), os.path.join(root, "CLAUDE.md"), "$CLAUDE_PROJECT_DIR/.claude/hooks"
    target = os.path.join(os.path.expanduser("~"), ".claude")
    return None, target, os.path.join(target, "CLAUDE.md"), "$HOME/.claude/hooks"


def read_json(path):
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def server_entry(args):
    if args.mcp_url:
        return {"type": "http", "url": args.mcp_url,
                "headers": {"Authorization": "Bearer ${" + args.token_env + "}"}}
    return {"command": args.mcp_command}


def register(args, root):
    """The MCP server: .mcp.json of the repository, or the user scope through the claude command."""
    entry = server_entry(args)
    if root:
        path = os.path.join(root, ".mcp.json")
        data = read_json(path)
        servers = data.setdefault("mcpServers", {})
        if servers.get(SERVER) == entry:
            print("kept    ", path, "(the ki server is there)")
            return
        servers[SERVER] = entry
        write_json(path, data)
        print("updated ", path, "(ki server)" + (f"; set {args.token_env} in the environment" if args.mcp_url else ""))
        return
    claude = shutil.which("claude")
    if args.mcp_url:
        token = os.environ.get(args.token_env, "")
        cmd = ["mcp", "add", "--transport", "http", SERVER, args.mcp_url, "--scope", "user"]
        if token:
            cmd += ["--header", f"Authorization: Bearer {token}"]
    else:
        cmd = ["mcp", "add", SERVER, "--scope", "user", "--", args.mcp_command]
    if not claude:
        print("todo     the claude command is not on PATH; run: claude " + " ".join(cmd))
        return
    subprocess.run([claude, "mcp", "remove", SERVER, "--scope", "user"], capture_output=True)
    done = subprocess.run([claude, *cmd], capture_output=True, text=True)
    print(("updated " if done.returncode == 0 else "FAILED  ") + " claude " + " ".join(cmd[:4]) + " (user scope)")


def install(args):
    root, target, claude_md, hooks_dir = places(args)
    python = args.python or default_python()
    for rel in FILES:
        dest = os.path.join(target, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(os.path.join(HERE, rel), dest)
        print("copied  ", dest)

    settings_path = os.path.join(target, "settings.json")
    settings = read_json(settings_path)
    added = []
    for event, matcher, script in HOOKS:
        groups = settings.setdefault("hooks", {}).setdefault(event, [])
        if any(script in h.get("command", "") for g in groups for h in g.get("hooks", [])):
            continue
        group = {"hooks": [{"type": "command", "command": f'{python} "{hooks_dir}/{script}" 2>/dev/null || true'}]}
        if matcher:
            group = {"matcher": matcher, **group}
        groups.append(group)
        added.append(script)
    dropped = []
    for event, groups in list(settings.get("hooks", {}).items()):     # the hooks of the kb days are replaced
        for g in groups:
            kept = [h for h in g.get("hooks", []) if not any(old in h.get("command", "") for old in LEGACY_HOOKS)]
            if len(kept) != len(g.get("hooks", [])):
                dropped.append(event)
                g["hooks"] = kept
        settings["hooks"][event] = [g for g in groups if g.get("hooks")]
    if added or dropped:
        write_json(settings_path, settings)
        print("updated ", settings_path, "(" + ", ".join(added) + (
            "; the old kb-* hooks are removed" if dropped else "") + ")")
    else:
        print("kept    ", settings_path, "(the hooks are there)")

    text = ""
    if os.path.exists(claude_md):
        with open(claude_md, encoding="utf-8") as f:
            text = f.read()
    if RULE in text:
        print("kept    ", claude_md, "(the rule is there)")
    elif OLD_RULE in text or KB_RULE in text or ONE_WORD_RULE in text:
        with open(claude_md, "w", encoding="utf-8") as f:
            f.write(text.replace(OLD_RULE, RULE).replace(KB_RULE, RULE).replace(ONE_WORD_RULE, RULE))
        print("updated ", claude_md, "(the rule of an older installer is replaced)")
    elif RULE.splitlines()[0] in text or OLD_RULE.splitlines()[0] in text:
        print("kept    ", claude_md, "(it has its own text under the heading of the rule: compare it by hand)")
        print(RULE)
    else:
        with open(claude_md, "a", encoding="utf-8") as f:
            f.write(("\n" if text and not text.endswith("\n") else "") + ("\n" if text else "") + RULE + "\n")
        print("updated ", claude_md)

    if args.mcp_url or args.mcp_command:
        register(args, root)
    print("Done. Check it: the same command with --check. Then restart Claude Code.")


def configured_entry(root):
    """The ki entry (or the old kb one) Claude Code would load: .mcp.json of the repository, else ~/.claude.json."""
    def find(servers):
        return servers.get(SERVER) or servers.get(LEGACY_SERVER)
    if root:
        entry = find(read_json(os.path.join(root, ".mcp.json")).get("mcpServers", {}))
        if entry:
            return entry
    try:
        data = read_json(os.path.join(os.path.expanduser("~"), ".claude.json"))
    except ValueError:
        return None
    return find(data.get("mcpServers", {}))


def call_http(entry, token_env):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    for key, value in (entry.get("headers") or {}).items():
        headers[key] = value.replace("${" + token_env + "}", os.environ.get(token_env, ""))
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "version", "arguments": {}}}).encode()
    req = urllib.request.Request(entry["url"], data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", "replace")


def call_stdio(entry):
    lines = [{"jsonrpc": "2.0", "id": 0, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "ki-install-check", "version": "1"}}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "version", "arguments": {}}}]
    cmd = [entry["command"], *entry.get("args", [])]
    exe = shutil.which(cmd[0]) or cmd[0]
    done = subprocess.run([exe, *cmd[1:]], input="".join(json.dumps(m) + "\n" for m in lines),
                          capture_output=True, text=True, timeout=60, env={**os.environ, **entry.get("env", {})})
    return done.stdout


def check(args):
    root, target, claude_md, _ = places(args)
    results = []

    def mark(ok, part, detail=""):
        results.append(ok)
        print(("PASS" if ok else "FAIL") + f"  {part}" + (f" — {detail}" if detail else ""))

    mark(os.path.isfile(os.path.join(target, "skills", "ki", "SKILL.md")), "skill", os.path.join(target, "skills"))
    settings = read_json(os.path.join(target, "settings.json"))
    commands = " ".join(h.get("command", "") for groups in settings.get("hooks", {}).values()
                        for g in groups for h in g.get("hooks", []))
    wired = all(script in commands and os.path.isfile(os.path.join(target, "hooks", script)) for _, _, script in HOOKS)
    mark(wired, "hooks", "ki-reminder.py and ki-guard.py copied and wired in settings.json")
    text = open(claude_md, encoding="utf-8").read() if os.path.exists(claude_md) else ""
    mark(RULE.splitlines()[0] in text, "rule", claude_md)

    entry = configured_entry(root)
    mark(bool(entry), "mcp config", json.dumps(entry) if entry else "no ki server: install with --mcp-url or --mcp-command")

    guard = os.path.join(target, "hooks", "ki-guard.py")
    if os.path.isfile(guard):
        cwd = root or os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:       # a new session: an empty transcript
            transcript = os.path.join(tmp, "session.jsonl")
            open(transcript, "w").close()
            event = "PreToolUse" if os.environ.get("KI_GUARD", "").lower() in ("hard", "on", "deny") else "PostToolUse"
            payload = {"tool_name": "Grep", "tool_input": {"pattern": "x"}, "cwd": cwd, "transcript_path": transcript,
                       "hook_event_name": event}
            out = subprocess.run([sys.executable, guard], input=json.dumps(payload), capture_output=True,
                                 text=True).stdout
        acts = '"deny"' in out or '"additionalContext"' in out
        mark(acts, "guard", ("a Grep before any ki call is refused" if '"deny"' in out
                             else "a Grep before any ki call gets a note naming the ki tool") if acts
             else "a Grep before any ki call was let through: is the ki server configured?")
    else:
        mark(False, "guard", "hooks/ki-guard.py is missing")

    if entry:
        try:
            answer = call_http(entry, args.token_env) if entry.get("url") else call_stdio(entry)
            mark("knowledge-index" in answer, "mcp answers", answer.strip().splitlines()[-1][:160] if answer.strip() else "empty answer")
        except urllib.error.HTTPError as exc:
            hint = f"; is {args.token_env} set to the server's token?" if exc.code == 401 else ""
            mark(False, "mcp answers", f"HTTP {exc.code}{hint}")
        except Exception as exc:
            mark(False, "mcp answers", f"{type(exc).__name__}: {exc}")
    else:
        mark(False, "mcp answers", "no ki server to ask")
    print("All parts work. Restart Claude Code to load them." if all(results)
          else "Some parts fail: fix the FAIL lines and run --check again.")
    return 0 if all(results) else 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", metavar="REPO", help="install into this repository instead of ~/.claude")
    server = ap.add_mutually_exclusive_group()
    server.add_argument("--mcp-url", metavar="URL", help="register a KI server over HTTP (Docker, shared server)")
    server.add_argument("--mcp-command", metavar="CMD", help="register a local KI over stdio, e.g. ki-mcp")
    ap.add_argument("--token-env", default="KI_TOKEN", metavar="NAME",
                    help="the environment variable that holds the server's token (default KI_TOKEN)")
    ap.add_argument("--python", metavar="CMD", help="the interpreter command for the hooks (default: python3; "
                    "on Windows py -3 or python)")
    ap.add_argument("--check", action="store_true", help="check the setup instead of installing; exit 1 on a failure")
    args = ap.parse_args()
    if args.check:
        sys.exit(check(args))
    install(args)


if __name__ == "__main__":
    main()
'''


def howto_bundle() -> bytes | None:
    """The zip of HOWTO_BUNDLE, built from the files of this server; None when a file is missing."""
    import io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for arc, name in HOWTO_BUNDLE_FILES.items():
            found = howto_file(name)
            if found is None:
                return None
            z.writestr(arc, found[0])
        z.writestr("install.py", (INSTALL_PY.replace("__OLD_RULE__", json.dumps(CLAUDE_MD_OLD_RULE))
                                  .replace("__KB_RULE__", json.dumps(CLAUDE_MD_KB_RULE))
                                  .replace("__ONE_WORD_RULE__", json.dumps(CLAUDE_MD_ONE_WORD_RULE))
                                  .replace("__RULE__", json.dumps(CLAUDE_MD_RULE))
                                  .replace("__MATCHER__", json.dumps(GUARD_MATCHER))))
    return buf.getvalue()


def howto_file(name: str) -> tuple[bytes, str] | None:
    """One file of HOWTO_FILES as (content, media type), or None for an unknown name or a missing file."""
    if name == HOWTO_BUNDLE:
        bundle = howto_bundle()
        return None if bundle is None else (bundle, "application/zip")
    entry = HOWTO_FILES.get(name)
    if entry is None:
        return None
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(root, entry[0]), "rb") as f:
            return f.read(), entry[1]
    except OSError:
        return None


def _claude_setup(base: str) -> str:
    """The panel "Set up Claude Code": the skills, the two hooks and the lines for CLAUDE.md."""
    files = f"{base}/admin/howto"

    def link(name: str) -> str:
        if howto_file(name) is None:
            return f"<code>{esc(name)}</code> <span class=muted>(not on this server)</span>"
        return f'<a href="{esc(files)}/{esc(name)}" download>{esc(name)}</a>'

    def command(script: str) -> dict:
        return {"type": "command", "command": f'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/{script}" 2>/dev/null || true'}

    hook = json.dumps({"hooks": {
        "UserPromptSubmit": [{"hooks": [command("ki-reminder.py")]}],
        "PostToolUse": [{"matcher": GUARD_MATCHER, "hooks": [command("ki-guard.py")]}],
        "PreToolUse": [{"matcher": GUARD_MATCHER, "hooks": [command("ki-guard.py")]}]}}, indent=2)
    guideline = CLAUDE_MD_RULE
    return panel(
        "Set up Claude Code: skills, hooks, CLAUDE.md",
        "<p><b>The connection is half of the setup.</b> A connected server gives the agent the tools, not the "
        "habit: without the steps below the agent greps and never asks the knowledge base. The setup is done "
        "when the knowledge base is the first search tool: the skills, the two hooks and the rule are in place "
        "and the check of step 4 passes. An agent that does this setup for a person does all of it, not only "
        "the connection.</p>"
        f"<p><b>The short way.</b> Download {link(HOWTO_BUNDLE)} (the skills, the hooks and an installer), then:"
        "<pre>cd ~/Downloads &amp;&amp; unzip -o ki-claude-setup.zip -d ki-claude-setup\n"
        "python3 ki-claude-setup/install.py                   # for yourself, every project\n"
        "python3 ki-claude-setup/install.py --project ~/my-repo   # or for a team: commit .claude/ and CLAUDE.md</pre>"
        "The installer copies the files, adds the hooks to <code>settings.json</code> and the rule to "
        "<code>CLAUDE.md</code>, and keeps what is there. A repeat changes nothing. Then restart Claude Code "
        "(step 4).</p>"
        "<p><b>By hand,</b> the same in steps (once per person or once per repository):</p>"
        "<ol class=steps>"
        f"<li><b>Install the skills.</b> Download {link('ki.md')} and {link('doc-organization.md')}. "
        "Each file is a <code>SKILL.md</code>: put it in a folder with the name of the skill. For yourself, "
        "in every project:"
        "<pre>mkdir -p ~/.claude/skills/ki ~/.claude/skills/doc-organization\n"
        "mv ~/Downloads/ki.md ~/.claude/skills/ki/SKILL.md\n"
        "mv ~/Downloads/doc-organization.md ~/.claude/skills/doc-organization/SKILL.md</pre>"
        "For a whole team, put the same folders in <code>.claude/skills/</code> of the repository and commit "
        "them. <code>ki</code> tells the agent which tool answers which question. "
        "<code>doc-organization</code> keeps the docs in the shape that the index reads well.</li>"
        f"<li><b>Add the two hooks.</b> Download {link('ki-reminder.py')} and {link('ki-guard.py')} to "
        "<code>.claude/hooks/</code> of the repository (or <code>~/.claude/hooks/</code> and change the paths). "
        "Merge this into <code>.claude/settings.json</code>; keep the hooks that are there:"
        f"<pre>{esc(hook)}</pre>"
        "The skill fires only when the agent decides so. With many MCP servers Claude Code also hides the "
        "<code>ki</code> tools behind its tool search. <code>ki-reminder.py</code> adds a one-line reminder to "
        "a prompt that asks how code connects. <code>ki-guard.py</code> sets the priority: until the session calls "
        "a <code>ki</code> tool once, a Grep or Glob over the project and a search sub-agent come back with a note "
        "that names the <code>ki</code> tool to use (<code>KI_GUARD=hard</code> refuses them instead). "
        "It does nothing when the file is known, inside a sub-agent, or when <code>ki</code> is not "
        "connected. <code>KI_GUARD=off</code> switches it off; <code>KI_GUARD_PATHS</code> limits it to the "
        "folders that the index covers.</li>"
        "<li><b>Add the rule to CLAUDE.md</b> of the repository (or to <code>~/.claude/CLAUDE.md</code>):"
        f"<pre>{esc(guideline)}</pre>"
        "The rule has no \"when the question is hard\" clause on purpose: an agent that may judge a search as "
        "simple goes to Grep. Sub-agents do not see the skill choice of the main session: the rule tells the "
        "main session to pass it on.</li>"
        "<li><b>Restart Claude Code</b>, then check. <code>/mcp</code> shows <code>ki</code> as connected. "
        "In a new session, ask for a search (\"where is the sign-in checked?\"): it starts with a "
        "<code>ki</code> tool. A Grep over the project before any <code>ki</code> call is refused with the "
        "text \"ki first\".</li></ol>"
        "<p class=muted>A downloaded file is as new as this server. Download again after an update of the "
        "server.</p>")


def howto_page(base: str, csrf: str, login_url: str = "", member: bool = False) -> bytes:
    """How a person connects an agent to this server. The addresses come from the request, so the
    commands on the page work when pasted. `login_url` is the public address of the login webhook
    (KI_PUBLIC_LOGIN_URL): the server itself often reaches the webhook on a loopback address."""
    mcp = f"{base}/mcp"
    plugin = access()  # an access plugin answers the login at this server itself
    own = bool(getattr(plugin, "TOKENS", False))  # ... and people hold tokens that they make on its pages
    login_url = login_url or (f"{base}/local/login" if plugin is not None else "")
    secret = getattr(plugin, "SIGN_IN_HINT", "") or "the password"
    header = panel("Claude Code: a token in a header",
                   "<p>The shortest way on this server. Sign in to these pages, open \"My tokens\" and make a token "
                   "for this computer. A token lives until you remove it, so there is no sign-in to repeat. Keep "
                   "it out of a file that is in git.</p>"
                   f'<pre>claude mcp add --transport http ki {esc(mcp)} --scope user --header "Authorization: Bearer &lt;token&gt;"</pre>'
                   ) if own else ""
    entry = json.dumps({"mcpServers": {"ki": {"type": "http", "url": mcp}}}, indent=2)
    login = login_url or "<login address>"
    ask = "" if login_url else ("<p class=muted>Ask the administrator of this server for the login address: "
                                "KI_PUBLIC_LOGIN_URL is not set.</p>")
    body = (
        "<main>"
        + panel("Connect an agent", f"<p>The address of this knowledge base for an MCP client:</p><pre>{esc(mcp)}</pre>"
                "<p>Every person signs in with the own account. The server keeps no passwords: your system "
                "checks the account and says which projects the person may search.</p>")
        + panel("Claude Code: sign-in through the browser",
                "<ol class=steps><li>Register the server once. For yourself, in every project:"
                f"<pre>claude mcp add --transport http ki {esc(mcp)} --scope user</pre>"
                "Or for a whole team, in the <code>.mcp.json</code> of the repository:"
                f"<pre>{esc(entry)}</pre></li>"
                "<li>Start Claude Code, type <code>/mcp</code>, choose <code>ki</code>, then <b>Authenticate</b>. "
                "The browser opens the sign-in page of this server.</li>"
                f"<li>Enter the user name and {secret}, then the code when asked. The tools of the server "
                "appear in the session.</li></ol>"
                "<p>Start the sign-in from <code>/mcp</code>, not from a link in the chat. Claude Code waits for the "
                "answer on a local port for a short time only. If the browser ends on "
                "<code>http://localhost:…/callback</code> with \"This site can\u2019t be reached\", the wait is over: "
                "start again from <code>/mcp</code>.</p>")
        + header
        + panel("Claude Code: sign-in in the terminal, no browser",
                "<p><code>ki-login</code> from the source of this server asks for the user name, the password and the "
                "code, keeps the token in <code>~/.claude/ki/token</code> (owner only) and registers the server so "
                "that Claude Code sends the token by itself.</p>"
                f"<pre>bin/ki-login --login-url {esc(login)} --ki-url {esc(mcp)} --add-to-claude</pre>{ask}"
                "<p>When the token ends, run the same command without <code>--add-to-claude</code>.</p>")
        + _claude_setup(base)
        + panel("Other MCP clients",
                "<p>Any client that speaks MCP over HTTP works. A client with browser sign-in (OAuth) needs only "
                "the address above. A client without it sends the token of <code>ki-login</code> in the header "
                "<code>Authorization: Bearer &lt;token&gt;</code>.</p>")
        + panel("When it does not work",
                "<table><tr><th>What you see</th><th>Cause and fix</th></tr>"
                "<tr><td>401, or the client asks to sign in again</td><td>No token, or the token ended. Your system "
                "decides how long a token lives. Sign in again.</td></tr>"
                "<tr><td>403</td><td>The account may search no project of this server. Ask for access in your system.</td></tr>"
                "<tr><td>503</td><td>The server cannot reach your system to check the token. Try again later.</td></tr>"
                "<tr><td>Slow answers, a slow Status page</td><td>A build is running: see Status, \"Builds\". "
                "Wait until it ends.</td></tr>"
                "<tr><td>An answer that does not match the code</td><td>The index is as old as the last build on the "
                "Status page. Check the claim against the file.</td></tr></table>")
        + "</main>")
    return page("KI admin · how to", body, base, "How to", csrf, member=member)


def clients_page(base: str, csrf: str, clients: dict, note: str = "") -> bytes:
    rows = "".join(
        f"<tr><td>{esc(c.get('client_name') or '—')}</td><td>{client_users(c)}</td><td><code>{esc(cid)}</code></td>"
        f"<td>{esc(time.strftime('%Y-%m-%d %H:%M', time.localtime(c.get('client_id_issued_at', 0))))}</td>"
        f"<td>{esc(', '.join(c.get('redirect_uris', [])))}</td>"
        f'<td><form method="post" action="{base}/admin/clients/revoke"><input type="hidden" name="csrf" '
        f'value="{esc(csrf)}"><input type="hidden" name="client_id" value="{esc(cid)}">'
        f'<button>Revoke</button></form></td></tr>'
        for cid, c in sorted(clients.items(), key=lambda kv: -kv[1].get("client_id_issued_at", 0)))
    body = (f'<main>{f"<div class=note>{esc(note)}</div>" if note else ""}<section class=panel><h2>Sign-in clients</h2><div class=body>'
            f'<p>MCP clients that registered for the browser sign-in, with who signed in through each and when. Revoking one ends its refresh tokens: '
            f'it has to sign in again, and its access tokens stop at once.</p>'
            f'<table><tr><th>Name</th><th>Users</th><th>Client id</th><th>Registered</th><th>Redirect</th><th></th></tr>'
            f'{rows or "<tr><td colspan=6>none</td></tr>"}</table></div></section></main>')
    return page("KI admin · clients", body, base, "Clients", csrf)


@_outage_page("KI admin · settings", "Settings")
def settings_page(base: str, csrf: str, note: str = "", bad: bool = False) -> bytes:
    """The add-on switches and the settings of bin/settings.py. A value that an env variable sets is
    shown locked: the page cannot change it."""
    import plugins
    import settings
    import license
    on = addons.enabled()
    env_addons = os.environ.get("KI_ADDONS")
    hidden = f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
    lic = license.status()
    rows = []
    for name, what in addons.known().items():
        state = name in on
        notes = []
        level, why = addons.status(name)
        if level == "experimental":
            notes.append(f"experimental: {why}")
        if name in plugins.installed() and _is_access(name):
            notes.append("an access plugin: switched only on the server (ki addon on|off), then a restart")
        elif addons.needs_restart(name):
            notes.append("takes effect after a restart")
        lack = addons.missing(name) if state else None
        if lack:
            notes.append(f'<span class="bad">missing: {esc(lack)}</span>')
        paid = plugins.is_bsl(name)
        if paid and addons.gate(name, switching_on=False):
            notes.append("needs a license")
        elif paid and lic["state"] == "expired" and not lic["personal"]:
            notes.append('<span class="bad">license expired</span>')
        if env_addons is not None:
            control = '<span class="muted">set by KI_ADDONS</span>'
        else:
            control = (f'<form method="post" action="{base}/admin/settings/addon" class="inline">{hidden}'
                       f'<input type="hidden" name="name" value="{esc(name)}">'
                       f'<input type="hidden" name="on" value="{"0" if state else "1"}">'
                       f'<button{"" if state else " class=primary"}>{"Switch off" if state else "Switch on"}</button></form>')
        rows.append(f'<tr><td><code>{esc(name)}</code></td><td>{esc(what)}</td>'
                    f'<td class="{"ok" if state else "muted"}">{"on" if state else "off"}</td><td>{control}</td>'
                    f'<td>{"<br>".join(n if n.startswith("<span") else esc(n) for n in notes)}</td></tr>')
    lock_note = ('<p class="muted">KI_ADDONS is set: it decides which add-ons are on, and these switches are '
                 'read-only. Change the variable and restart the server.</p>' if env_addons is not None else
                 '<p class="muted">A switch writes <code>addons.json</code> in the data folder. Most add-ons '
                 'follow at once; the ones marked below follow after a restart.</p>')
    srows = []
    for r in settings.rows():
        if r["locked"]:
            control = f'<span class="muted">set by {esc(r["env"])}</span>'
        elif r.get("minimum") is not None:   # a number: a field, with the usual values as suggestions
            opts = "".join(f'<option value="{esc(c)}">' for c in r["choices"])
            control = (f'<form method="post" action="{base}/admin/settings/set" class="inline">{hidden}'
                       f'<input type="hidden" name="name" value="{esc(r["key"])}">'
                       f'<input type="number" name="value" min="0" step="1" value="{esc(r["value"])}" '
                       f'list="choices-{esc(r["key"])}" aria-label="{esc(r["key"])}">'
                       f'<datalist id="choices-{esc(r["key"])}">{opts}</datalist><button>Save</button></form>')
        else:
            opts = "".join(f'<option value="{esc(c)}"{" selected" if c == r["value"] else ""}>{esc(c)}</option>'
                           for c in r["choices"])
            control = (f'<form method="post" action="{base}/admin/settings/set" class="inline">{hidden}'
                       f'<input type="hidden" name="name" value="{esc(r["key"])}">'
                       f'<select name="value" aria-label="{esc(r["key"])}">{opts}</select><button>Save</button></form>')
        srows.append(f'<tr><td><code>{esc(r["key"])}</code></td><td>{esc(r["description"])}'
                     f'{" Takes effect after a restart." if r["restart"] else ""}</td>'
                     f'<td><b>{esc(r["value"])}</b><br><span class="muted">default {esc(r["default"])}, '
                     f'env {esc(r["env"])}</span></td><td>{control}</td></tr>')
    msg = f'<div class="note{" bad" if bad else ""}">{esc(note)}</div>' if note else ""
    msg += _outage_note(_db_down())
    if _pg():
        lock_note = lock_note.replace("<code>addons.json</code> in the data folder", "the table <code>addons</code>")
    body = (f'<main>{msg}'
            + license_box(base, csrf, lic)
            + panel("Add-ons", lock_note + '<table><tr><th>Add-on</th><th>What it gives</th><th>State</th><th></th>'
                    '<th>Note</th></tr>' + "".join(rows) + '</table>', "core add-ons and installed plugins")
            + panel("Settings", '<table><tr><th>Setting</th><th>What it does</th><th>Value</th><th></th></tr>'
                    + "".join(srows) + '</table>' + _retention_line(), ("the table settings" if _pg() else
                                                                         "settings.json in the config folder")
                    + "; an env variable wins")
            + _code_alerts_panel()
            + '</main>')
    return page("KI admin · settings", body, base, "Settings", csrf)


def _retention_line() -> str:
    """What the server keeps about people and for how long (bin/privacy.py), under the settings table."""
    import privacy
    try:
        text = privacy.summary()
    except Exception as e:  # noqa: BLE001 — a page never breaks on it
        text = f"The retention cannot be read: {e}."
    return (f'<p class="retention"><b>Kept:</b> {esc(text)} Erase or export one person: '
            '<code>ki privacy erase --user NAME</code>, <code>ki privacy export --user NAME</code>.</p>')


def _code_alerts_panel() -> str:
    """The last bulk-reading alerts of bin/code_guard.py (code_files_alert_per_hour), newest first."""
    import code_guard
    lines = list(reversed(code_guard.recent_alerts()))[:20]
    body = ("<ul>" + "".join(f"<li><code>{esc(x)}</code></li>" for x in lines) + "</ul>" if lines else
            '<p class="muted">No user read more code files in one hour than the alert threshold.</p>')
    return panel("Code reading alerts", body, "code_files_alert_per_hour; also in logs/code-alerts.log")


PAID_ADDONS = ("scip", "audit", "metrics", "datadict", "fast-routes", "co-change", "api-breaking", "triage", "review")


def license_box(base: str, csrf: str, lic: dict) -> str:
    """The License panel of the Settings page: the key, who holds it, what it covers, the personal-use
    declaration."""
    import license
    hidden = f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
    parts = []
    if lic["state"] in ("valid", "expired"):
        cls, word = ("ok", "valid") if lic["state"] == "valid" else ("bad", "expired")
        trial = " (trial key)" if lic.get("trial") else ""
        parts.append(f'<p><b class="{cls}">{word}</b>{trial}: holder <b>{esc(lic["holder"])}</b>, add-ons: '
                     f'{esc(license.what_it_covers(lic))}, '
                     f'{"expires" if lic["state"] == "valid" else "expired on"} {esc(lic["expires"])}.</p>')
        for n in license.notices(lic):
            parts.append(f'<div class="note">{esc(n[0].upper() + n[1:])}.</div>')
        if lic["state"] == "expired":
            parts.append(f'<div class="note bad">The license expired. Add-ons that are on keep running, but a new '
                         f'one cannot be switched on. Renew: <a href="{license.PRICING_URL}">{license.PRICING_URL}</a></div>')
    elif lic["state"] == "invalid":
        parts.append(f'<div class="note bad">The stored key is not usable: {esc(lic["error"])}.</div>')
    else:
        parts.append(f'<p class="muted">No license key. The paid add-ons (BSL 1.1) are free for personal and '
                     f'non-commercial use; a company needs a key for one named holder, per seat, or a free '
                     f'30-day trial key: <a href="{license.PRICING_URL}">{license.PRICING_URL}</a></p>')
    if lic["personal"]:
        when = (f'on {esc(lic["personal"]["date"])}' if lic["personal"].get("date")
                else "by KI_LICENSE_PERSONAL")
        parts.append(f'<p>Personal, non-commercial use declared by <b>{esc(lic["personal"]["name"])}</b> '
                     f'{when}.</p>')
    if lic["source"] == "env":
        parts.append('<p class="muted">The key is set by KI_LICENSE: change the variable.</p>')
    else:
        parts.append(f'<form method="post" action="{base}/admin/settings/license">{hidden}'
                     f'<input type="hidden" name="how" value="key">'
                     f'<input name="key" placeholder="KI1.…" size="48" aria-label="license key" autocomplete="off">'
                     f'<button class="primary">Save key</button></form>')
    if not lic["personal"]:
        parts.append(f'<form method="post" action="{base}/admin/settings/license">{hidden}'
                     f'<input type="hidden" name="how" value="personal">'
                     f'<input name="name" placeholder="your name" size="24" aria-label="your name">'
                     f'<button>I use it personally, not commercially</button></form>')
    if lic["state"] != "none" or lic["personal"]:
        parts.append(f'<form method="post" action="{base}/admin/settings/license">{hidden}'
                     f'<input type="hidden" name="how" value="clear"><button>Remove the key and the declaration'
                     f'</button></form>')
    return panel("License", "".join(parts), "the paid add-ons: " + ", ".join(PAID_ADDONS))


def change_license(form: dict) -> tuple[int, str, str]:
    """One form of the License panel -> (status, note, audit text or ""). The caller checked the csrf value."""
    import license
    how = str(form.get("how", ""))
    try:
        if how == "key":
            if os.environ.get("KI_LICENSE", "").strip():
                return 409, "KI_LICENSE is set: change the variable instead.", ""
            st = license.set_key(str(form.get("key", "")))
            return 200, f"License saved: {st['holder']}.", f"license set for {st['holder']}"
        if how == "personal":
            st = license.set_personal(str(form.get("name", "")))
            return 200, "Saved: personal, non-commercial use.", f"personal use declared by {st['personal']['name']}"
        if how == "clear":
            license.clear()
            return 200, "Removed.", "license cleared"
    except license.LicenseError as e:
        return 400, f"Not saved: {e}.", ""
    except OSError as e:
        if not _outage(e):
            raise
        return 503, f"Not saved: {e}.", ""
    return 400, "Nothing to do.", ""


TOOL_ARGS_MAX = 20000      # characters of JSON arguments the Tools page takes


# A ready call per tool for the Tools page: it runs as it is on a typical web project (a login, a user).
# On another kind of project it may find nothing; it still shows the shape of a call.
TOOL_EXAMPLES = {
    "search": {"q": "how does login work", "domain": "both"},
    "graph_explain": {"symbol": "User"},
    "graph_affected": {"symbol": "User"},
    "graph_path": {"from": "LoginController", "to": "User"},
    "graph_routes": {"from": "LoginController", "to": "User", "k": 3},
    "repo_map": {"budget": 1500},
    "grep": {"pattern": "login", "mode": "files", "ignore_case": True},
    "code_grep": {"pattern": "function login", "limit": 20},
    "code_read": {"path": "app/Models/User.php", "line": 1, "lines": 40},
    "file_info": {"route": "POST login"},
    "review_context": {"files": ["app/Models/User.php"]},
    "batch": {"calls": [{"tool": "version", "args": {}},
                        {"tool": "contracts_search", "args": {"query": "POST login"}}]},
    "run_code": {"code": "const r = ki('contracts_search', {query: 'login'});\n"
                         "return r.split('\\n').filter(l => l.startsWith('POST')).join('\\n')"},
    "contracts_search": {"query": "POST login"},
    "docs_grep": {"pattern": "refund|chargeback", "ignore_case": True},
    "connections": {},
    "problems": {},
    "version": {},
}


def tool_example(tool: dict) -> str:
    """The arguments the form of a tool starts with, as JSON: a ready call (TOOL_EXAMPLES; `docs_get` names
    the README of the first project of this server), else every required argument with an empty value."""
    schema = tool.get("inputSchema") or {}
    name = tool.get("name")
    if name == "docs_get" and ki_core.PROJECTS:
        return json.dumps({"path": f"qmd://{ki_core.COLLECTION}-{sorted(ki_core.PROJECTS)[0]}/README.md"}, indent=1)
    if name in TOOL_EXAMPLES:
        known = schema.get("properties") or {}
        return json.dumps({k: v for k, v in TOOL_EXAMPLES[name].items() if k in known}, indent=1)
    props = schema.get("properties") or {}
    empty = {"string": "", "integer": 0, "number": 0, "boolean": False, "array": [], "object": {}}
    return json.dumps({k: empty.get((props.get(k) or {}).get("type"), "") for k in schema.get("required") or []},
                      indent=1)


def tool_args(text: str) -> dict | None:
    """The arguments typed on the Tools page: a JSON object, or None."""
    try:
        got = json.loads(text) if text.strip() else {}
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


def run_tool(form: dict, tools: list[dict], send) -> tuple[int, dict | None, str]:
    """One run from the Tools page -> (HTTP status, `ran` for tools_page, a note). `send(message)` answers
    one MCP `tools/call` message as the person who pressed Run (the server's own handle_message), so the
    run goes through the same code as a call from an agent. Nothing is sent for an unknown tool or for
    arguments that are not a JSON object."""
    name, typed = str(form.get("tool", "")), str(form.get("args", ""))[:TOOL_ARGS_MAX]
    if name not in {t.get("name") for t in tools}:
        return 400, None, "No such tool on this server."
    args = tool_args(typed)
    if args is None:
        return 400, {"tool": name, "args": typed}, 'The arguments must be a JSON object, for example {"q": "orders"}.'
    t0 = time.monotonic()
    reply = send({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}) or {}
    took = time.monotonic() - t0
    result = reply.get("result")
    if not isinstance(result, dict):      # a protocol error: show it as the answer it is
        text = str((reply.get("error") or {}).get("message", "no answer"))
        result = {"content": [{"type": "text", "text": f"(error: {text})"}], "isError": True}
    return 200, {"tool": name, "args": typed, "result": result, "seconds": took}, ""


def tools_page(base: str, csrf: str, tools: list[dict], ran: dict | None = None, note: str = "") -> bytes:
    """Run any tool by hand and see what an agent would get: the text, how the call ended and `_meta`.
    `ran`: {tool, args (the text typed), result (the tool result as sent), seconds} of the call just made.
    The call runs as the signed-in admin, through the same code as an MCP call, and is counted in Usage."""
    ran = ran or {}
    msg = f'<div class="note bad">{esc(note)}</div>' if note else ""
    out = ""
    result = ran.get("result")
    if isinstance(result, dict):
        text = "\n".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict))
        meta = result.get("_meta") or {}
        ended = (meta.get(ki_core.OUTCOME_KEY) or {}).get("status", "ok")
        head = (f'<p><b>{esc(ran.get("tool", ""))}</b> · ended: {esc(ended)} · isError: '
                f'{"true" if result.get("isError") else "false"} · {ran.get("seconds", 0):.2f} s · '
                f'{len(text):,} characters</p>')
        out = panel("Answer", head + f"<pre>{esc(text)}</pre>"
                    + (f"<details><summary>_meta</summary><pre>{esc(json.dumps(meta, indent=1, ensure_ascii=False))}"
                       f"</pre></details>" if meta else '<p class="muted">No <code>_meta</code>.</p>'))
    rows = []
    for t in tools:
        name = t.get("name", "")
        schema = t.get("inputSchema") or {}
        need = set(schema.get("required") or [])
        args = "".join(
            f"<tr><td><code>{esc(k)}</code>{' *' if k in need else ''}</td><td>{esc(v.get('type', ''))}</td>"
            f"<td>{esc(v.get('description', ''))}"
            + (f" Default: <code>{esc(json.dumps(v['default']))}</code>." if "default" in v else "")
            + (f" One of: <code>{esc(', '.join(map(str, v['enum'])))}</code>." if v.get("enum") else "") + "</td></tr>"
            for k, v in (schema.get("properties") or {}).items() if isinstance(v, dict))
        table = f"<table><tr><th>argument</th><th>type</th><th></th></tr>{args}</table>" if args else ""
        typed = ran.get("args", "") if ran.get("tool") == name else tool_example(t)
        form = (f'<form method="post" action="{base}/admin/tools/run">'
                f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
                f'<input type="hidden" name="tool" value="{esc(name)}">'
                f'<p><textarea name="args" rows="5" cols="70" maxlength="{TOOL_ARGS_MAX}" spellcheck="false" '
                f'aria-label="arguments of {esc(name)} as JSON">{esc(typed)}</textarea></p>'
                f'<p><button class="primary">Run {esc(name)}</button></p></form>')
        rows.append(f'<details{" open" if ran.get("tool") == name else ""}><summary><code>{esc(name)}</code></summary>'
                    f'<p class="muted">{esc(t.get("description", ""))}</p>{table}{form}</details>')
    intro = ('<p class="muted">Each tool runs as you, with your projects and your rights, through the same code '
             'as a call from an agent. The call is counted in Usage. Arguments are a JSON object; * marks a '
             'required one. Each form starts with a ready call: press Run, or change it first.</p>')
    return page("KI admin · tools", f"<main>{msg}{out}" + panel("Run a tool", intro + "".join(rows)) + "</main>",
                base, "Tools", csrf)


@_outage_page("KI admin · feedback", "Feedback")
def feedback_page(base: str, csrf: str, note: str = "", bad: bool = False, message: str = "",
                  contact: str = "") -> bytes:
    """Write to the author. The server sends the message, the contact and the KI version, nothing else."""
    import feedback
    if not feedback.enabled():
        return page("KI admin · feedback", '<main>' + panel("Feedback", '<p class="muted">Feedback is switched off '
                    'on this server (KI_FEEDBACK_URL=off).</p>') + '</main>', base, "", csrf)
    msg = f'<div class="note{" bad" if bad else ""}">{esc(note)}</div>' if note else ""
    form = (f'<form method="post" action="{base}/admin/feedback">'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
            f'<p><textarea name="message" rows="8" cols="70" maxlength="{feedback.MAX_MESSAGE}" '
            f'aria-label="message" placeholder="What works, what does not, what is missing">{esc(message)}</textarea></p>'
            f'<p><input name="contact" size="40" maxlength="{feedback.MAX_CONTACT}" aria-label="contact" '
            f'placeholder="contact, if you want an answer (optional)" value="{esc(contact)}"></p>'
            f'<p><button class="primary">Send</button></p></form>')
    sees = (f'<p class="muted">On Send, this server posts your message, the contact and the KI version '
            f'({esc(ki_core.VERSION)}) to <code>{esc(feedback.url())}</code>. Nothing else leaves: no code, '
            f'no queries. KI_FEEDBACK_URL=off hides this page.</p>')
    return page("KI admin · feedback", f'<main>{msg}' + panel("Feedback", sees + form) + '</main>',
                base, "Feedback", csrf)


def send_feedback(form: dict) -> tuple[bool, str]:
    import feedback
    return feedback.send(str(form.get("message", "")), str(form.get("contact", "")), ki_core.VERSION)


def _is_access(name: str) -> bool:
    """An installed plugin that answers the access webhooks (it is chosen once, at the start)."""
    import plugins
    return plugins.is_access(name)


def _access_refusal(name: str, turn_on: bool) -> str | None:
    """Why the page must not make this switch, or None. The access plugin decides who signs in: switched
    off from the browser, the server refuses to start after the next restart (or every token gets 403),
    and nobody can switch it back from the browser. A second one replaces the first at the next start.
    The command line on the server can still do both, on purpose."""
    import plugins
    mod = access()
    # The plugin the server runs now is known by its installed name first, whatever its source looks like
    # (it may import login and permissions from another file); NAME only when it was not loaded by name.
    started = (plugins.name_of(mod) or getattr(mod, "NAME", None)) if mod is not None else None
    if name != started and not plugins.is_access(name):
        return None
    active = {n for n in addons.enabled() if plugins.is_access(n)} | ({started} if started else set())
    if not turn_on and name in active:
        return (f"{name} answers the sign-in of this server: switched off here, nobody could sign in after a "
                f"restart. Switch it off on the server: ki addon off {name}, then restart.")
    if turn_on and active - {name}:
        return (f"{', '.join(sorted(active - {name}))} answers the sign-in already, and a server has one access "
                f"plugin. Change it on the server: ki addon on {name}, ki addon off "
                f"{sorted(active - {name})[0]}, then restart.")
    return None


def change_setting(form: dict) -> tuple[int, str, str]:
    """Apply one form of the Settings page -> (status, note for the page, audit text or "").
    The caller checked the session and the csrf value."""
    import settings
    name = str(form.get("name", ""))
    if "value" in form:
        value = str(form.get("value", ""))
        if name not in settings.REGISTRY:
            return 400, f"No such setting: {name}.", ""
        try:
            settings.set_value(name, value)
        except settings.Locked:
            return 409, f"{name} is set by {settings.REGISTRY[name].env}: change the variable instead.", ""
        except ValueError as e:
            return 400, str(e), ""
        except OSError as e:
            if not _outage(e):
                raise
            return 503, f"Not saved: {e}.", ""
        return 200, f"Saved: {name} = {settings.get(name)}.", f"{name} = {settings.get(name)}"
    turn_on = str(form.get("on", "")) == "1"
    if name not in addons.known():
        return 400, f"No such add-on: {name}.", ""
    if os.environ.get("KI_ADDONS") is not None:
        return 409, "KI_ADDONS is set: change the variable instead.", ""
    try:
        if refusal := _access_refusal(name, turn_on):
            return 409, refusal, ""
        if turn_on and (why := addons.gate(name)):
            return 403, f"Not switched on: {why}", ""
        addons.set_enabled(name, turn_on)
    except addons.Unreadable as e:
        return 500, f"Not saved: {e}.", ""
    except OSError as e:
        if not _outage(e):
            raise
        return 503, f"Not saved: {e}.", ""
    later = " It takes effect after a restart." if addons.needs_restart(name) else ""
    return 200, f"{name}: {'on' if turn_on else 'off'}.{later}", name


# ---------------------------------------------------------------------------------- charts
# Server-drawn SVG: no scripts (the CSP forbids them), a native tooltip (<title>) on every mark, the
# numbers also as text. One series per chart, so one hue and no legend; a failed build is drawn as a
# red outline with the word "failed" (status color + label, never color alone). Colors are CSS
# variables, so the same SVG follows the light and the dark theme.
def nice(top: float) -> float:
    """A round axis maximum at or above `top` (1, 2, 2.5, 5 x 10^n)."""
    if top <= 0:
        return 1
    e = 10 ** math.floor(math.log10(top))
    for m in (1, 2, 2.5, 4, 5, 6, 8, 10):  # 4, 6, 8: 455 s gets a 600 axis, not 1,000
        if m * e >= top:
            return m * e
    return 10 * e


def hbars(rows: list[tuple[str, float]], unit: str = "", fmt=lambda v: f"{v:,.0f}", width: int = 440,
          label_w: int = 120, empty: str = "no data") -> str:
    """Horizontal bars: label, bar, value; a light axis with 0 / half / max underneath."""
    if not rows:
        return f'<p class="muted">{esc(empty)}</p>'
    top = nice(max(v for _, v in rows))
    vw = 64
    plot = width - label_w - vw - 8
    row_h = 22
    h = row_h * len(rows) + 22
    out = [f'<svg viewBox="0 0 {width} {h}" width="100%" role="img">']
    for frac in (0, .5, 1):
        x = label_w + plot * frac
        out.append(f'<line class="grid" x1="{x:.1f}" x2="{x:.1f}" y1="0" y2="{h - 16}"/>'
                   f'<text x="{x:.1f}" y="{h - 3}" text-anchor="middle">{esc(fmt(top * frac))}</text>')
    for i, (label, v) in enumerate(rows):
        y = i * row_h + 4
        w = max(1.5, plot * v / top)
        lab = label if len(label) <= 18 else label[:17] + "…"
        out.append(f'<text x="0" y="{y + 11}">{esc(lab)}</text>'
                   f'<rect class="bar" x="{label_w}" y="{y + 1}" width="{w:.1f}" height="12" rx="1.5">'
                   f'<title>{esc(label)}: {esc(fmt(v))}{esc(unit)}</title></rect>'
                   f'<text class="v" x="{width}" y="{y + 11}" text-anchor="end">{esc(fmt(v))}{esc(unit)}</text>')
    out.append("</svg>")
    return "".join(out)


def vbars(rows: list[tuple[str, float, bool]], unit: str, width: int = 640, height: int = 210,
          every: int = 1, empty: str = "no data") -> str:
    """Vertical bars over time with a y axis; `bad` rows are a red outline labelled "failed"."""
    if not rows:
        return f'<p class="muted">{esc(empty)}</p>'
    top = nice(max(v for _, v, _ in rows) * 1.1)
    left, bottom, top_pad = 44, 26, 18
    pw, ph = width - left - 4, height - bottom - top_pad
    step = pw / len(rows)
    bw = max(3, min(28, step * 0.72))
    # Enough room for each x label (11 px text, about 6.5 units a character); the last bar always has its label.
    need = max(len(label) for label, _, _ in rows) * 6.5 + 8
    every = max(every, math.ceil(need / step))
    labelled = set(range(len(rows) - 1, -1, -every))
    out = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img">']
    for frac in (0, .25, .5, .75, 1):
        y = top_pad + ph * (1 - frac)
        out.append(f'<line class="grid" x1="{left}" x2="{width - 4}" y1="{y:.1f}" y2="{y:.1f}"/>'
                   f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">{top * frac:,.0f}</text>')
    for i, (label, v, bad) in enumerate(rows):
        x = left + i * step + (step - bw) / 2
        bh = max(1.5, ph * v / top)
        y = top_pad + ph - bh
        tip = f"<title>{esc(label)}: {v:,.0f}{esc(unit)}{' — failed' if bad else ''}</title>"
        if bad:
            out.append(f'<rect class="badbar" x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}">{tip}</rect>'
                       f'<text class="badtxt" x="{x + bw / 2:.1f}" y="{y - 5:.1f}" text-anchor="middle">failed</text>')
        else:
            out.append(f'<rect class="bar" x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="1.5">{tip}</rect>')
        if i in labelled:
            cx = x + bw / 2
            if cx + len(label) * 3.25 > width - 2:  # a label at the right edge ends there instead of being cut
                out.append(f'<text x="{width - 2}" y="{height - 8}" text-anchor="end">{esc(label)}</text>')
            else:
                out.append(f'<text x="{cx:.1f}" y="{height - 8}" text-anchor="middle">{esc(label)}</text>')
    out.append("</svg>")
    return "".join(out)


def spark(values: list[float], width: int = 140, height: int = 18, scale: float | None = None) -> str:
    """A tiny bar sparkline; `scale` shares one maximum between rows (like PMM's table)."""
    if len(values) < 2 or not any(values):  # one point is no trend: a baseline, not a full bar
        return f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}"><line class="grid" x1="0" x2="{width}" y1="{height - .5}" y2="{height - .5}"/></svg>'
    top = scale or max(values)
    step = width / len(values)
    bars = "".join(f'<rect class="bar" x="{i * step:.1f}" y="{height - max(1, height * v / top):.1f}" '
                   f'width="{max(1, step - 1):.1f}" height="{max(1, height * v / top):.1f}"/>'
                   for i, v in enumerate(values) if v)
    return f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}">{bars}</svg>'


def ratio(frac: float, bad: bool = False) -> str:
    return f'<div class="ratio{" bad" if bad else ""}"><i style="width:{max(0, min(1, frac)) * 100:.1f}%"></i></div>'


def _size(path: str) -> int:
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for dp, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return total


def _qmd_index() -> str | None:
    for p in (os.path.join(ki_core.KI, ".qmd", "index.sqlite"),
              os.path.expanduser("~/.cache/qmd/index.sqlite")):
        if os.path.isfile(p):
            return p
    return None


def docs_facts() -> dict:
    """Documents and embedded chunks per project, read-only from the qmd index. In Postgres mode from
    the docs tables (bin/pg_docs.py `status`); `path` is None, and no qmd index is read: the one in
    ~/.cache/qmd holds another corpus, and its numbers would go into the index history."""
    if _pg():
        import pg_docs
        prefix = f"{ki_core.COLLECTION}-"
        name = lambda c: c[len(prefix):] if c.startswith(prefix) else c  # noqa: E731
        try:
            with pg_docs.conn() as db:
                st = pg_docs.status(db)
        except Exception:  # noqa: BLE001 — the database is down: no numbers, as a missing qmd index
            return {"path": None, "docs": [], "chunks": []}
        return {"path": None,
                "docs": sorted(((name(c), s["docs"]) for c, s in st.items() if s["docs"]), key=lambda r: -r[1]),
                "chunks": sorted(((name(c), s["chunks"]) for c, s in st.items() if s["chunks"]),
                                 key=lambda r: -r[1])}
    import sqlite3
    path = _qmd_index()
    if not path:
        return {"path": None, "docs": [], "chunks": []}
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        docs = con.execute("SELECT collection, COUNT(*) FROM documents WHERE active = 1 "
                           "GROUP BY collection").fetchall()
        chunks = con.execute("SELECT d.collection, COUNT(*) FROM documents d JOIN content_vectors v "
                             "ON v.hash = d.hash WHERE d.active = 1 GROUP BY d.collection").fetchall()
        con.close()
    except sqlite3.Error:
        return {"path": path, "docs": [], "chunks": []}
    prefix = f"{ki_core.COLLECTION}-"
    name = lambda c: c[len(prefix):] if c.startswith(prefix) else c  # noqa: E731
    return {"path": path, "docs": sorted(((name(c), n) for c, n in docs), key=lambda r: -r[1]),
            "chunks": sorted(((name(c), n) for c, n in chunks), key=lambda r: -r[1])}


_graph_detail: dict = {}


def graph_detail() -> dict:
    """Nodes per type and edges per relation (cached by the graph file's identity)."""
    try:
        st = os.stat(ki_core.GRAPH)
    except OSError:
        return {"types": [], "relations": []}
    key = (st.st_mtime, st.st_size)
    if _graph_detail.get("key") != key:
        try:
            with open(ki_core.GRAPH, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {"types": [], "relations": []}
        types: dict[str, int] = {}
        for n in data.get("nodes", []):
            types[n.get("type") or "?"] = types.get(n.get("type") or "?", 0) + 1
        rels: dict[str, int] = {}
        for e in data.get("links") or data.get("edges") or []:
            rels[e.get("relation") or "?"] = rels.get(e.get("relation") or "?", 0) + 1
        _graph_detail.update(key=key, types=_top(types, 10), relations=_top(rels, 12))
    return _graph_detail


def _top(counts: dict, n: int) -> list[tuple[str, int]]:
    rows = sorted(counts.items(), key=lambda kv: -kv[1])
    if len(rows) > n:
        rows = rows[:n - 1] + [("other", sum(v for _, v in rows[n - 1:]))]
    return rows


def builds() -> list[tuple[str, float, bool]]:
    """(when, seconds, failed) of the last 30 builds, from logs/refresh.log."""
    import re
    out = []
    logs = os.path.join(ki_core.KI, "logs")
    # builds.log is written by bin/ki itself (every build, any trigger); refresh.log by the server's
    # ki-refresh only. Prefer the first, fall back to the second for builds made before it existed.
    # In Postgres mode the same two kinds of rows, the same preference.
    if _pg():
        import pg_state
        try:
            lines = pg_state.tail("builds" if pg_state.has_lines("builds") else "refresh", 30)
        except pg_state.Unavailable:
            lines = []   # the pages that read builds say why elsewhere; /metrics keeps answering
    else:
        source = os.path.join(logs, "builds.log")
        if not os.path.exists(source):
            source = os.path.join(logs, "refresh.log")
        lines = _tail(source, 30)
    for line in lines:
        m = re.match(r"(\d{4}-\d\d-\d\d) (\d\d:\d\d):\d\d exit=(\d+) (\d+)s", line)
        if m:
            out.append((f"{m.group(1)[5:]} {m.group(2)}", float(m.group(4)), m.group(3) != "0"))
    return out


PSEUDO_NAMES = {"domain": "(domain groups)", "db": "(database tables)"}


def _history(facts: dict) -> list[dict]:
    """The KI's own small history of its headline numbers, one point per graph build (kept in
    logs/index-history.json, last 60): the tiles' sparklines need no Prometheus. In Postgres mode the
    table index_history."""
    import tempfile
    if _pg():
        import pg_state
        with _history_lock:
            return pg_state.history(facts)
    path = os.path.join(ki_core.KI, "logs", "index-history.json")
    with _history_lock:  # two page loads at once: one reads while the other writes
        try:
            with open(path, encoding="utf-8") as f:
                hist = json.load(f)
            if not isinstance(hist, list):
                hist = []
        except (OSError, ValueError):
            hist = []
        if facts.get("built") and (not hist or hist[-1].get("built") != facts["built"]):
            hist = (hist + [facts])[-60:]
            tmp = None
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=".index-history.", suffix=".tmp", dir=os.path.dirname(path))
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(hist, f)
                os.replace(tmp, path)  # a reader sees the old file or the new one, never half of one
            except OSError:
                if tmp:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
    return hist


_history_lock = threading.Lock()


@_outage_page("KI admin · index", "Index")
def index_page(base: str, csrf: str, usage) -> bytes:
    g = graph_facts()
    detail = graph_detail()
    docs = docs_facts()
    out_dir = os.path.dirname(ki_core.GRAPH)
    if _pg():
        import pg_state
        # The indexes are tables: their size on disk per group. The build cache (per-project graphs,
        # git mirrors) stays a folder.
        stores = [(label, _size(p) / 1e6) for label, p in (
            ("build cache", os.path.join(ki_core.KI, "cache")),) if os.path.exists(p)]
        stores += [(label, size / 1e6) for label, size in pg_state.sizes()]
    else:
        stores = _file_stores(docs, out_dir)
    stores.sort(key=lambda r: -r[1])
    return _index_body(base, csrf, usage, g, detail, docs, stores)


def _file_stores(docs: dict, out_dir: str) -> list[tuple[str, float]]:
    return [(label, _size(p) / 1e6) for label, p in (
        ("build cache", os.path.join(ki_core.KI, "cache")),
        ("caller views", os.path.join(out_dir, "filtered")),
        ("graph.json", ki_core.GRAPH),
        ("docs search", docs["path"] or ""),
        ("dashboard data", os.path.join(out_dir, "ki-graph-data")),
        ("graphify cache", os.path.join(out_dir, "cache")),
        ("contracts", os.path.join(out_dir, "contracts.json"))) if p and os.path.exists(p)]


def _index_body(base: str, csrf: str, usage, g: dict, detail: dict, docs: dict, stores: list) -> bytes:
    disk = sum(v for _, v in stores)
    b = builds()
    good = [s_ for _, s_, bad in b if not bad]
    d = usage.snapshot() if usage is not None else {"tools": {}, "days": {}, "hours": {}}
    tools = d.get("tools", {})
    calls = sum(v.get("calls", 0) for v in tools.values())
    avg = (sum(v.get("seconds", 0) for v in tools.values()) / calls) if calls else None
    n_docs, n_chunks = sum(n for _, n in docs["docs"]), sum(n for _, n in docs["chunks"])
    hist = _history({"built": g.get("built"), "nodes": g.get("nodes"), "edges": g.get("edges"),
                     "docs": n_docs, "chunks": n_chunks, "disk": round(disk, 1),
                     "build": good[-1] if good else None})
    series = lambda k: [float(h.get(k) or 0) for h in hist[-30:]]  # noqa: E731
    hours = [float(sum(v.values())) for _, v in sorted(d.get("hours", {}).items())][-24:]

    def tile(label, value, sub, values):
        return (f'<div class="tile"><div class="k">{esc(label)}</div><div class="v">{esc(value)}</div>'
                f'{spark(values, 160, 16)}<div class="s">{esc(sub)}</div></div>')
    fmt_n = lambda v: f"{v:,}" if isinstance(v, int) else "—"  # noqa: E731
    tiles = "".join([
        tile("Graph nodes", fmt_n(g.get("nodes")), f"built {g.get('built', '—')}", series("nodes")),
        tile("Graph edges", fmt_n(g.get("edges")), f"{len(g.get('repos', {}))} projects", series("edges")),
        tile("Documents", f"{n_docs:,}", "in docs search", series("docs")),
        tile("Embedded chunks", f"{n_chunks:,}", "vectors", series("chunks")),
        tile("Disk", f"{disk:,.0f} MB", "all indexes", series("disk")),
        tile("Last good build", f"{good[-1]:.0f} s" if good else "—",
             f"{sum(1 for *_, bad in b if bad)} failed of {len(b)}" if b else "no builds logged", [v for _, v, _ in b]),
        tile("Avg answer", f"{avg:.2f} s" if avg is not None else "—",
             f"{calls:,} calls" if calls else "no calls counted yet", hours),
    ])
    repos = sorted(((PSEUDO_NAMES.get(k, k), v) for k, v in g.get("repos", {}).items()), key=lambda kv: -kv[1])
    by_proj = {}
    for name, n in docs["docs"]:
        by_proj.setdefault(name, [0, 0])[0] = n
    for name, n in docs["chunks"]:
        by_proj.setdefault(name, [0, 0])[1] = n
    top_d = max([v[0] for v in by_proj.values()] or [1]) or 1
    top_c = max([v[1] for v in by_proj.values()] or [1]) or 1
    doc_rows = "".join(f'<tr><td>{esc(k)}</td><td class="n">{v[0]:,}{ratio(v[0] / top_d)}</td>'
                       f'<td class="n">{v[1]:,}{ratio(v[1] / top_c)}</td></tr>'
                       for k, v in sorted(by_proj.items(), key=lambda kv: -kv[1][1]))
    doc_table = (f'<table><tr><th>Project</th><th class="n">Documents</th><th class="n">Chunks</th></tr>{doc_rows}'
                 f'<tr class="total"><td>Total</td><td class="n">{n_docs:,}</td><td class="n">{n_chunks:,}</td></tr></table>'
                 if by_proj else '<p class="muted">docs search not built</p>')
    latency = sorted(((t, v["seconds"] / v["calls"]) for t, v in tools.items() if v.get("calls")),
                     key=lambda r: -r[1])
    days = sorted(d.get("days", {}).items())[-14:]
    body = ('<main><div class="tiles">' + tiles + '</div>'
            '<div class="grid g2">'
            + panel("Build time · last 30 builds", vbars(b, " s", every=max(1, len(b) // 10),
                                                         empty="no builds logged yet: the next build records its time"),
                    f"last {good[-1]:.0f} s" if good else "")
            + panel("Calls per day · last 14 days", vbars([(day[5:], float(sum(v.values())), False) for day, v in days],
                                                          " calls", empty="no calls counted yet"),
                    f"{calls:,} total" if calls else "")
            + '</div><div class="grid g3" style="margin-top:16px">'
            + panel("Graph nodes by project", hbars(repos))
            + panel("Graph nodes by type", hbars(detail.get("types", [])))
            + panel("Graph edges by relation", hbars(detail.get("relations", [])), f"{g.get('edges', 0):,} edges"
                    if isinstance(g.get("edges"), int) else "")
            + '</div><div class="grid g3" style="margin-top:16px">'
            + panel("Documents and chunks by project", doc_table, f"{n_docs:,} docs · {n_chunks:,} chunks")
            + panel("Storage per index", hbars(stores, " MB", fmt=lambda v: f"{v:,.0f}" if v >= 10 else f"{v:,.1f}"),
                    f"total {disk:,.0f} MB")
            + panel("Average answer time by tool", hbars(latency, " s", fmt=lambda v: f"{v:.2f}",
                                                         empty="no calls counted yet"), "mean")
            + '</div></main>')
    return page("KI admin · index", body, base, "Index", csrf)


def _rate(calls: float, hours: int) -> str:
    """Calls in the window, and per minute once there are enough of them to say something."""
    per_min = calls / (hours * 60)
    return f"{calls:,.0f} · {per_min:.2f}/min" if per_min >= 0.01 else f"{calls:,.0f} calls"


@_outage_page("KI admin · usage", "Usage")
def usage_page(base: str, csrf: str, usage, query: dict | None = None, hours: int = 12) -> bytes:
    """PMM Query Analytics, KI edition: filters on the left (links, no scripts), one row per tool
    with its calls sparkline over the last `hours` hours, calls/min, mean and p95 time, errors."""
    query = query or {}
    if usage is None:
        return page("KI admin · usage", '<main>' + panel("Usage", '<p class="muted">usage counting is off</p>')
                    + '</main>', base, "Usage", csrf)
    d = usage.snapshot()
    tools = d.get("tools", {})
    pick_tool, pick_user, pick_proj = query.get("tool"), query.get("user"), query.get("project")
    allowed_tools = set(tools)
    if pick_user and pick_user in d.get("users", {}):
        allowed_tools &= set(d["users"][pick_user])
    if pick_proj and pick_proj in d.get("projects", {}):
        allowed_tools &= set(d["projects"][pick_proj])
    if pick_tool:
        allowed_tools &= {pick_tool}
    hour_keys = [time.strftime("%Y-%m-%d %H", time.localtime(time.time() - 3600 * k)) for k in range(hours - 1, -1, -1)]
    per_hour = {t: [float(d.get("hours", {}).get(h, {}).get(t, 0)) for h in hour_keys] for t in tools}
    window_calls = {t: sum(v) for t, v in per_hour.items()}
    scale = max([max(v) for v in per_hour.values()] or [1]) or 1
    rows = sorted((t for t in tools if t in allowed_tools), key=lambda t: -tools[t]["calls"])
    total_calls = sum(tools[t]["calls"] for t in rows) or 1
    max_avg = max([tools[t]["seconds"] / tools[t]["calls"] for t in rows if tools[t]["calls"]] or [1]) or 1
    max_err = max([tools[t]["errors"] for t in rows] or [1]) or 1
    p95s = {t: usage.p95(t) for t in rows}
    max_p95 = max([v for v in p95s.values() if v] or [1]) or 1

    def link(**kw) -> str:
        q = {k: v for k, v in {"tool": pick_tool, "user": pick_user, "project": pick_proj, **kw}.items() if v}
        return f"{base}/admin/usage" + ("?" + urllib.parse.urlencode(q) if q else "")

    def filt(title, key, counts, current):
        tot = sum(counts.values()) or 1
        items = "".join(f'<a class="{"on" if current == k else ""}" href="{esc(link(**{key: None if current == k else k}))}">'
                        f'<span class="box"></span>{esc(k)}<span class="pct">{v / tot:.0%}</span></a>'
                        for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:12])
        return f'<h3>{esc(title)}<span>{len(counts)}</span></h3>{items}'
    users = {u: sum(v.values()) for u, v in d.get("users", {}).items()}
    projects = {p: sum(v.values()) for p, v in d.get("projects", {}).items()}
    tool_counts = {t: v["calls"] for t, v in tools.items()}
    filters = ('<aside class="panel filters"><div class="body">'
               + filt("Project", "project", projects, pick_proj) + "<hr>" + filt("Tool", "tool", tool_counts, pick_tool)
               + "<hr>" + filt("User", "user", users, pick_user)
               + (f'<hr><a href="{base}/admin/usage">Reset all</a>' if (pick_tool or pick_user or pick_proj) else "")
               + '</div></aside>')
    trs = []
    tot_hour = [sum(per_hour[t][i] for t in rows) for i in range(hours)]
    trs.append(f'<tr class="total"><td>TOTAL</td><td>{spark(tot_hour, 300, 20)}</td>'
               f'<td class="n">{_rate(sum(window_calls[t] for t in rows), hours)}{ratio(1)}</td>'
               f'<td class="n">{sum(tools[t]["seconds"] for t in rows) / total_calls:.2f} s</td>'
               f'<td class="n">{sum(tools[t]["errors"] for t in rows)}</td><td class="n"></td></tr>')
    for t in rows:
        v = tools[t]
        avg = v["seconds"] / v["calls"] if v["calls"] else 0
        p95 = p95s[t]
        trs.append(f'<tr><td><a href="{esc(link(tool=t))}"><code>{esc(t)}</code></a></td>'
                   f'<td>{spark(per_hour[t], 300, 20, scale)}</td>'
                   f'<td class="n">{_rate(window_calls[t], hours)}{ratio(v["calls"] / total_calls)}</td>'
                   f'<td class="n">{avg:.2f} s{ratio(avg / max_avg)}</td>'
                   f'<td class="n{" bad" if v["errors"] else ""}">{v["errors"]}{ratio(v["errors"] / max_err, True) if v["errors"] else ""}</td>'
                   f'<td class="n">{f"{p95:.2f} s" if p95 is not None else "—"}{ratio((p95 or 0) / max_p95)}</td></tr>')
    table = ('<table><tr><th>Tool</th><th>Calls · last 12 hours</th><th class="n">Calls</th>'
             '<th class="n">Avg time</th><th class="n">Errors</th><th class="n">p95 time</th></tr>'
             + "".join(trs) + "</table>")
    args = []
    for t, a in d.get("args", {}).items():
        if t in allowed_tools:
            args += [(n, t, k) for k, n in a.items()]
    args.sort(key=lambda r: -r[0])
    top_n = args[0][0] if args else 1
    asked = "".join(f'<tr><td><code>{esc(t)}</code> · {esc(k)}</td><td class="n">{n:,}{ratio(n / top_n)}</td></tr>'
                    for n, t, k in args[:15]) or '<tr><td class="muted">no calls counted yet</td></tr>'
    sub = f"{len(rows)} tools · {len(users)} users · since {d.get('since', '—')}"
    body = ('<main><div class="layout">' + filters + '<div class="stack">'
            + panel("Tool usage", table, sub)
            + panel("Most asked", f'<table><tr><th>Argument</th><th class="n">Count</th></tr>{asked}</table>',
                    "the most frequent arguments")
            + _slow_panel(usage)
            + '</div></div></main>')
    return page("KI admin · usage", body, base, "Usage", csrf)


def _slow_panel(usage) -> str:
    """The slowest calls of the last 48 hours: which tool, which projects, how long (bin/usage.py)."""
    rows = usage.slow(15) if hasattr(usage, "slow") else []
    if not rows:
        return ""
    trs = "".join(f'<tr><td>{esc(when[5:16])}</td><td>{esc(tool)}</td><td>{esc(project)}</td>'
                  f'<td>{esc(user)}</td><td class="mono">{esc(arg[:60])}</td><td class="n">{secs:.2f} s</td></tr>'
                  for when, tool, user, project, secs, arg in rows)
    return panel("Slowest calls", '<table><tr><th>When</th><th>Tool</th><th>Projects</th><th>User</th>'
                 f'<th>Argument</th><th class="n">Time</th></tr>{trs}</table>', "the last 48 hours")
