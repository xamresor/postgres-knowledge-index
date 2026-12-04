#!/usr/bin/env python3
"""Access from the git host: who sees a repository on the host sees its project in the KI, nobody else.

Off unless KI_HOST_ACCESS=on. Then, for every project that `ki sync` listed from a `[[source]]` block
(bin/sync_sources.py), a run asks the host who may read the repository and writes the answer to a
snapshot: project -> public, or the set of host identities (login, and the e-mail when the host gives one
it has verified). The users plugin (contrib/users) turns the snapshot into project grants: a KI user (the
user name is an e-mail) matches a host identity by that e-mail, or by a login an admin gave it
(`host_logins`). `github:octocat`, `gitlab:ann` and `bitbucket:<account id>` name an account on github.com,
gitlab.com and bitbucket.org only; an account on any other host is `<host name>:<login>`. When the source
URL has a port that is not the default one, the port is part of the host (two instances on one host name are
two sets of accounts): `[<host name>:<port>]:<login>`, or the older `<host name>:<port>:<login>`. Square
brackets are needed for a port after github.com, gitlab.com or bitbucket.org, and for a host whose name is
github, gitlab, bitbucket or gitea (`[gitlab:8443]:ann`, `[gitlab]:ann`).

What each host is asked (read access only; `<api>` is the API address of the source):

  GitHub     GET /repos/{path}; private: /repos/{path}/collaborators?affiliation=all (direct, outside and
             team members, org owners); internal: also /orgs/{owner}/members. Logins only: GitHub gives
             no verified e-mail here.
  GitLab     GET /projects/{path}; private and internal: /projects/{path}/members/all (inherited and
             invited groups too), members with Reporter (20) or more and state "active". `email` when
             the token may see it.
  Bitbucket  Cloud: GET /repositories/{ws}/{slug}; private: /workspaces/{ws}/permissions/repositories/{slug}
             (read, write or admin; logins are the account id and the UUID, never the nickname, which
             can change and is not unique). Data Center: GET
             /projects/{key}/repos/{slug}; private: the user and group permissions of the repository and of
             its project, and the members of those groups (/admin/groups/more-members). `emailAddress`.
  Gitea      GET /repos/{path}; private and internal: /repos/{path}/collaborators, the owner, and the members
             of the teams of /repos/{path}/teams that may read the code (owner or admin, or the unit
             `repo.code` at read or more).

A public repository is open to every KI account. `internal` on GitLab and Gitea counts as private: only
members. A repository the host answers 404 for (deleted, renamed, or the token lost access) is "gone": no
host grant. A rate limit (429, or 403 with X-RateLimit-Remaining 0) is waited out when the host says how long
(Retry-After, X-RateLimit-Reset) and that is at most KI_HOST_ACCESS_MAX_WAIT seconds; else the project fails.

In `host-only` mode a project is synced when the snapshot or `<data>/synced-projects.json` names it; when
that list cannot be read, every project needs a host grant.

Fail safe: a project whose host fails keeps its last good answer. When that answer is older than
KI_HOST_ACCESS_STALE_HOURS, the project gives no host grant at all, and the Users tab shows it in red. Hand
grants stay as they are (in `host-only` mode a synced project needs a host grant, so it closes).

A change (a login added or gone, a repository gone, a project gone stale) is an audit event
(bin/plugins.py on_event), user "host-access", action "host access".

Storage: `<data>/host-access.json` (owner only), or the row `host_access` of state_kv in Postgres mode.
One run at a time: a file lock, or in Postgres mode an advisory lock of the database (replicas too).
Tokens: the variables of bin/sync_sources.py; the token goes into the request header and nowhere else.

CLI:
  host_access.py run  <config> <synced.json>   ask the hosts now (when on), write the snapshot
  host_access.py tick <config> <synced.json>   the same, when on and KI_HOST_ACCESS_INTERVAL seconds passed
  host_access.py show                          the snapshot, one line per project
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import contextlib
import fcntl
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402
import sync_sources as ss  # noqa: E402

VERSION = 1
KV_KEY = "host_access"
EVENT_USER = "host-access"
EVENT_ACTION = "host access"
GITLAB_READ = 20          # Reporter: the lowest GitLab role that reads the code of a private project
RETRIES = 3               # rate limits waited out per request
PG_RECHECK = 5.0          # Postgres mode: a permission check reads the snapshot again after this many seconds
EMAIL = re.compile(r"^[A-Za-z0-9._+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
LOGIN = re.compile(r"^[A-Za-z0-9._@{}:+~-]{1,100}$")
SCOPE = re.compile(r"^(\[(github|gitlab|bitbucket|gitea)\]|[a-z0-9.-]+(:[0-9]{1,5})?)$")
HOSTNAME = re.compile(r"^[a-z0-9.-]+$")
LOGIN_HINT = ("a host login is host:login, e.g. github:octocat or git.example.com:ann; a host with a port, or a "
              "host named github, gitlab, bitbucket or gitea, goes in square brackets: [gitlab.com:8443]:ann, "
              "[gitlab:8443]:ann, [gitlab]:ann")
DETAIL_MAX = 480


# --- settings ------------------------------------------------------------------------------------------
def _env(env) -> dict:
    return os.environ if env is None else env


def enabled(env=None) -> bool:
    return (_env(env).get("KI_HOST_ACCESS") or "off").strip().lower() in ("on", "1", "true", "yes")


def mode(env=None) -> str:
    """`union` (the default): hand grants plus host grants. Any other value is `host-only`: a synced project
    needs both. An unknown value takes the stricter one."""
    v = (_env(env).get("KI_HOST_ACCESS_MODE") or "union").strip().lower()
    return "union" if v == "union" else "host-only"


def _number(env, name: str, default: float) -> float:
    try:
        v = float(_env(env).get(name) or default)
        return v if v >= 0 and math.isfinite(v) else default
    except ValueError:
        return default


def interval(env=None) -> float:
    return _number(env, "KI_HOST_ACCESS_INTERVAL", 900)


def stale_seconds(env=None) -> float:
    return _number(env, "KI_HOST_ACCESS_STALE_HOURS", 24) * 3600


def max_wait(env=None) -> float:
    return _number(env, "KI_HOST_ACCESS_MAX_WAIT", 60)


def email_kinds(env=None) -> set[str]:
    """The hosts whose e-mail addresses count for a match. GitLab and Bitbucket Data Center give an address
    the account owns; a Gitea may run without mail confirmation, so it is off unless named here."""
    raw = _env(env).get("KI_HOST_ACCESS_EMAILS")
    if raw is None or not raw.strip():
        return {"gitlab", "bitbucket"}
    return {k for k in re.split(r"[,\s]+", raw.strip().lower()) if k in ss.HOSTS}


# --- the snapshot --------------------------------------------------------------------------------------
def snapshot_path() -> str:
    return os.path.join(str(paths.data_home()), "host-access.json")


def stamp_path() -> str:
    return os.path.join(str(paths.data_home()), "logs", "host-access.stamp")


def _pg() -> bool:
    return bool(os.environ.get("KI_DATABASE_URL", "").strip())


def _empty() -> dict:
    return {"version": VERSION, "ran": None, "projects": {}}


def _check(data) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        raise ValueError("not a host access snapshot")
    return data


def read_snapshot() -> dict:
    """The snapshot; an empty one when there is none yet. Raises OSError or ValueError when it cannot be read."""
    if _pg():
        import pg_state
        raw = pg_state.kv_get(KV_KEY)
        return _check(json.loads(raw)) if raw else _empty()
    try:
        with open(snapshot_path(), encoding="utf-8") as f:
            return _check(json.load(f))
    except FileNotFoundError:
        return _empty()


def write_snapshot(data: dict) -> None:
    text = json.dumps(data, indent=1, sort_keys=True)
    if _pg():
        import pg_state
        pg_state.kv_set(KV_KEY, text)
        return
    path = snapshot_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".host-access.", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


_CACHE: dict = {}


def forget() -> None:
    _CACHE.clear()


def current() -> dict | None:
    """The snapshot for a permission check, read again when it changed. None when there is none yet or it
    cannot be read: then no host grant, and in `host-only` mode every synced project is closed."""
    try:
        if _pg():
            if _CACHE.get("pg") and time.monotonic() - _CACHE.get("at", 0) < PG_RECHECK:
                return _CACHE["data"]
            data = read_snapshot()
            _CACHE.update({"pg": True, "at": time.monotonic(), "data": data if data.get("ran") else None})
            return _CACHE["data"]
        try:
            st = os.stat(snapshot_path())
        except FileNotFoundError:
            return None
        key = (snapshot_path(), st.st_ino, st.st_mtime_ns, st.st_size)
        if _CACHE.get("key") != key:
            data = read_snapshot()
            _CACHE.update({"key": key, "data": data if data.get("ran") else None})
        return _CACHE["data"]
    except (OSError, ValueError) as e:
        sys.stderr.write(f"host access: the snapshot cannot be read ({type(e).__name__}); no host grants\n")
        return None


def _synced_names() -> set[str] | None:
    """The project names of `<data>/synced-projects.json`, the list `ki sync` keeps: a project there is
    synced even when the snapshot is older than it. None when the list cannot be read: then nobody can
    tell a synced project from a hand-written one, and `host-only` closes every project without a host grant."""
    path = os.path.join(str(paths.data_home()), "synced-projects.json")
    try:
        st = os.stat(path)
        key = (path, st.st_ino, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return set()
    except OSError:
        return None
    if _CACHE.get("synced_key") == key:
        return _CACHE["synced"]
    try:
        rows = ss.read_synced(path)["projects"]
    except ss.ConfigError as e:
        sys.stderr.write(f"host access: the synced project list cannot be read ({e}); "
                         "host-only closes every project without a host grant\n")
        return None
    names = {r["name"] for r in rows if isinstance(r, dict) and isinstance(r.get("name"), str)}
    _CACHE.update({"synced_key": key, "synced": names})
    return names


# --- grants --------------------------------------------------------------------------------------------
def parse_logins(values) -> list[str]:
    """`host:login` entries (`github:octocat`, `gitlab.example.com:ann`), lower case, sorted. Raises
    ValueError with a text for a person."""
    out = set()
    for v in values or []:
        v = str(v).strip().lower()
        if not v:
            continue
        try:
            scope, login = split_login(v)
        except ValueError as e:
            hint = f" (write {e.args[1]})" if len(e.args) > 1 else ""
            raise ValueError(f"{LOGIN_HINT}; not {v[:60]!r}{hint}") from None
        if not SCOPE.match(scope) or not LOGIN.match(login):
            raise ValueError(f"{LOGIN_HINT}; not {v[:60]!r}")
        out.add(join_login(scope, login))
    return sorted(out)


def _port_ok(port: str) -> bool:
    return port.isdigit() and len(port) <= 5 and 0 < int(port) < 65536


def split_login(v: str) -> tuple[str, str]:
    """A host login -> (scope, login). The scope is a provider kind (`github`, `gitlab`, `bitbucket`: its
    public host only), a host name, `host:port`, or `[kind]` for a host whose name is a provider name.

    `[host]:login`, `[host:port]:login`  the scope in brackets: any host name, with or without a port.
    `host:port:login`                    a port after a host name that is no provider name nor a public host.
    `kind:login`, `public host:login`    the rest is the login: a Bitbucket account id keeps its colon
                                         (`bitbucket:557058:aa` is ("bitbucket", "557058:aa")).
    Raises ValueError for a broken form; for an ambiguous one (`gitlab.com:8443:ann`) its args[1] is the
    bracketed form to write instead."""
    if v.startswith("["):
        inner, sep, login = v[1:].partition("]:")
        host, colon, port = inner.partition(":")
        if not sep or not login or not HOSTNAME.match(host) or (colon and not _port_ok(port)):
            raise ValueError(v)
        if colon:
            return f"{host}:{port}", login
        return (f"[{host}]" if host in ss.HOSTS else host), login
    scope, sep, login = v.partition(":")
    if not sep:
        raise ValueError(v)
    head, sep2, rest = login.partition(":")
    provider = scope in ss.HOSTS or scope in _canonical_hosts()
    if sep2 and not provider and head.isdigit() and len(head) <= 5:
        if not _port_ok(head):
            raise ValueError(v)
        return f"{scope}:{head}", rest
    if sep2 and provider and scope not in ("bitbucket", _canonical("bitbucket")):
        # no GitHub, GitLab or Gitea login has a colon: this is a port, and it needs brackets
        raise ValueError(v, f"[{scope}:{head}]:{rest}" if _port_ok(head) else "[host:port]:login")
    return scope, login


def join_login(scope: str, login: str) -> str:
    """(scope, login) -> the one written form that split_login reads back to them: brackets only where needed."""
    host, colon, port = scope.partition(":")
    if colon and (host in ss.HOSTS or host in _canonical_hosts()):
        return f"[{scope}]:{login}"
    return f"{scope}:{login}"


def _canonical_hosts() -> set[str]:
    return {_canonical(k) for k in ss.HOSTS} - {""}


def scope_of(url: str) -> str:
    """The login scope of a source: its host name, and its port when that is not the default of the scheme
    (two instances on one host name and other ports are two sets of accounts)."""
    u = urllib.parse.urlsplit(url or "")
    host = (u.hostname or "").lower()
    try:
        port = u.port
    except ValueError:
        port = None
    if host and port and port != {"http": 80, "https": 443}.get(u.scheme.lower()):
        return f"{host}:{port}"
    return host


def _fresh(entry: dict, now: float, limit: float) -> bool:
    ok = entry.get("ok")
    return isinstance(ok, (int, float)) and not isinstance(ok, bool) and now - ok <= limit


def stale(snap: dict | None, now: float, env=None) -> set[str]:
    """The projects of the snapshot whose last good answer is older than KI_HOST_ACCESS_STALE_HOURS."""
    limit = stale_seconds(env)
    return {p for p, e in ((snap or {}).get("projects") or {}).items() if not _fresh(e, now, limit)}


def _canonical(kind: str) -> str:
    """The one host a `kind:login` binding names: github.com, gitlab.com, bitbucket.org. Gitea has none."""
    return (urllib.parse.urlsplit(ss.HOSTS.get(kind, {}).get("url") or "").hostname or "").lower()


def _binds(scope: str, entry: dict) -> bool:
    """A login `scope:x` counts for this project: the scope is its host name, or its kind when the project
    lives on the public service of that kind. `gitlab:ann` is ann on gitlab.com and nowhere else: an
    `ann` on a self-hosted GitLab may be another person (that one is `git.example.com:ann`)."""
    host = entry.get("host")
    if not host:
        return False
    if scope in ss.HOSTS:                    # a provider kind: its public host only
        return scope == entry.get("kind") and host == _canonical(scope)
    if scope.startswith("["):                # `[gitlab]`: a host that is called "gitlab"
        return scope[1:-1] == host
    return scope == host


def host_grants(name: str, logins, snap: dict | None, now: float, env=None) -> set[str]:
    """The projects the host gives the KI user `name` (an e-mail) with these `host_logins`."""
    if not snap:
        return set()
    email = (name or "").strip().lower()
    email = email if EMAIL.match(email) else ""
    ids = []
    for x in logins or []:
        try:
            ids.append(split_login(x))
        except ValueError:
            continue
    trust, limit = email_kinds(env), stale_seconds(env)
    out = set()
    for project, e in (snap.get("projects") or {}).items():
        if not isinstance(e, dict) or not _fresh(e, now, limit) or e.get("gone"):
            continue
        if e.get("public"):
            out.add(project)
            continue
        want = {login for scope, login in ids if _binds(scope, e)}
        by_mail = bool(email) and e.get("kind") in trust
        for m in e.get("members") or []:
            if not isinstance(m, dict):
                continue
            if want & set(m.get("logins") or []) or (by_mail and m.get("email") == email):
                out.add(project)
                break
    return out


_UNSET = object()


def effective(hand, name: str, logins, asked, snap=_UNSET, now: float | None = None, env=None):
    """The projects of `asked` the user may see: `hand` (the admin's grant, "*" or a list) and the host
    grants together. -> "*" or a sorted list.

    union      hand ∪ host. A "*" stays "*".
    host-only  a synced project needs the hand grant and the host grant; a project that is not synced
               (hand-written in ki.projects.toml) needs the hand grant only."""
    asked = set(asked or [])
    if not enabled(env):
        return "*" if hand == "*" else sorted(set(hand or []) & asked)
    snap = current() if snap is _UNSET else snap
    now = time.time() if now is None else now
    grants = host_grants(name, logins, snap, now, env)
    if mode(env) == "union":
        return "*" if hand == "*" else sorted((set(hand or []) | grants) & asked)
    listed = _synced_names()
    if listed is None:                       # the synced list cannot be read: no project goes by hand alone
        synced = asked
    else:
        synced = listed | (set(snap.get("projects") or {}) if snap else set())
    given = asked if hand == "*" else set(hand or [])
    return sorted(p for p in asked if p in given and (p not in synced or p in grants))


def status(snap: dict | None, now: float, env=None) -> dict:
    """For the Users tab: when the hosts were last asked, and which projects failed or went stale."""
    projects = (snap or {}).get("projects") or {}
    return {"ran": (snap or {}).get("ran"), "count": len(projects), "stale": sorted(stale(snap, now, env)),
            "errors": {p: e.get("error") for p, e in sorted(projects.items()) if e.get("error")},
            "mode": mode(env)}


# --- asking the hosts ----------------------------------------------------------------------------------
def _q(part: str) -> str:
    return urllib.parse.quote(part, safe="")


class _Host:
    """The API of one source, with its token, and a rate limit waited out when it is short."""

    def __init__(self, src: dict, env: dict, sleep):
        self.src, self.sleep, self.api = src, sleep, src["api"]
        self.token = ss.token_of(src, env)
        self.headers = ss.request_headers(src, self.token)
        self.timeout = float(env.get("KI_SYNC_TIMEOUT") or 30)
        self.max_wait = max_wait(env)
        self.emails = src["kind"] in email_kinds(env)

    def _get(self, url, headers, token, timeout):
        for attempt in range(RETRIES + 1):
            try:
                return ss.get_json(url, headers, token, timeout)
            except ss.RateLimited as e:
                wait = 60.0 if e.wait is None else e.wait
                if attempt == RETRIES or wait > self.max_wait:
                    raise
                self.sleep(max(1, math.ceil(wait)))
        raise AssertionError("unreachable")

    def one(self, path: str) -> dict:
        body, _ = self._get(self.api + path, self.headers, self.token, self.timeout)
        if not isinstance(body, dict):
            raise ss.SyncError(f"the answer of {ss._where(self.api + path)} is not an object")
        return body

    def all(self, path: str, style: str = "link") -> list:
        return [x for x in ss.paged(self.api + path, self.headers, self.token, self.timeout, style, get=self._get)
                if isinstance(x, dict)]

    def optional(self, path: str, style: str = "link") -> list:
        """A list that a host may not have for this repository (404): empty then."""
        try:
            return self.all(path, style)
        except ss.HttpError as e:
            if e.code == 404:
                return []
            raise

    def member(self, logins, email=None) -> dict | None:
        names = sorted({str(x).strip().lower() for x in logins if isinstance(x, str) and x.strip()})
        if not names:
            return None
        out = {"logins": names}
        mail = str(email or "").strip().lower()
        if self.emails and EMAIL.match(mail) and "noreply" not in mail.split("@")[1]:
            out["email"] = mail
        return out


def _github(h: _Host, path: str) -> dict:
    q = urllib.parse.quote(path, safe="/")
    info = h.one(f"/repos/{q}")
    vis = info.get("visibility") or ("private" if info.get("private") else "public")
    if vis == "public":
        return {"public": True, "members": []}
    users = [u for u in h.all(f"/repos/{q}/collaborators?affiliation=all&per_page=100")
             if (u.get("permissions") or {}).get("pull", True) is not False]
    if vis == "internal":
        users += h.all(f"/orgs/{_q(path.split('/')[0])}/members?per_page=100")
    return {"public": False, "members": [h.member([u.get("login")]) for u in users]}


def _gitlab(h: _Host, path: str) -> dict:
    pid = _q(path)
    info = h.one(f"/projects/{pid}")
    if info.get("visibility") == "public":
        return {"public": True, "members": []}
    members = []
    for m in h.all(f"/projects/{pid}/members/all?per_page=100"):
        level = m.get("access_level")
        if m.get("state", "active") != "active" or not isinstance(level, int) or level < GITLAB_READ:
            continue
        members.append(h.member([m.get("username")], m.get("email")))
    return {"public": False, "members": members}


def _bitbucket(h: _Host, path: str) -> dict:
    first, _, slug = path.partition("/")
    if ss.bitbucket_cloud(h.src):
        info = h.one(f"/repositories/{_q(first)}/{_q(slug)}")
        if info.get("is_private") is False:
            return {"public": True, "members": []}
        members = []
        for it in h.all(f"/workspaces/{_q(first)}/permissions/repositories/{_q(slug)}?pagelen=100", "next"):
            u = it.get("user") if isinstance(it.get("user"), dict) else {}
            if it.get("permission") in ("read", "write", "admin"):
                # the account id and the UUID only: a nickname can change and two accounts can share one
                members.append(h.member([u.get("account_id"), u.get("uuid")]))
        return {"public": False, "members": members}
    key, repo = _q(first), _q(slug)
    info = h.one(f"/projects/{key}/repos/{repo}")
    if info.get("public"):
        return {"public": True, "members": []}
    users, groups = [], set()
    for scope in (f"/projects/{key}/repos/{repo}", f"/projects/{key}"):
        users += [it.get("user") for it in h.optional(f"{scope}/permissions/users?limit=100", "start")]
        groups |= {it["group"].get("name") for it in h.optional(f"{scope}/permissions/groups?limit=100", "start")
                   if isinstance(it.get("group"), dict)}
    for g in sorted(x for x in groups if isinstance(x, str) and x):
        users += h.all(f"/admin/groups/more-members?context={_q(g)}&limit=100", "start")
    if first.startswith("~"):                    # a personal repository: its owner
        users.append({"name": first[1:], "slug": first[1:]})
    return {"public": False, "members": [h.member([u.get("name"), u.get("slug")], u.get("emailAddress"))
                                         for u in users if isinstance(u, dict) and u.get("active", True) is not False]}


def _gitea(h: _Host, path: str) -> dict:
    owner, _, name = path.partition("/")
    o, r = _q(owner), _q(name)
    info = h.one(f"/repos/{o}/{r}")
    if not info.get("private") and not info.get("internal"):
        return {"public": True, "members": []}
    users = h.all(f"/repos/{o}/{r}/collaborators?limit={ss.GITEA_PAGE}")
    if isinstance(info.get("owner"), dict):
        users.append(info["owner"])
    for team in h.optional(f"/repos/{o}/{r}/teams"):
        tid = team.get("id")
        if isinstance(tid, int) and not isinstance(tid, bool) and _team_reads_code(team):
            users += h.all(f"/teams/{tid}/members?limit={ss.GITEA_PAGE}")
    return {"public": False, "members": [h.member([u.get("login")], u.get("email")) for u in users]}


def _team_reads_code(team: dict) -> bool:
    """A Gitea team may read the code: an owner or admin team, or the unit `repo.code` at read or more. A
    team without the code unit (only issues, say) does not count. A team the answer says nothing clear
    about does not count either."""
    perm = str(team.get("permission") or "").lower()
    if perm in ("owner", "admin"):
        return True
    units = team.get("units_map")
    if isinstance(units, dict) and units:
        return str(units.get("repo.code") or "").lower() in ("read", "write", "admin", "owner")
    listed = team.get("units")
    return isinstance(listed, list) and "repo.code" in listed and perm in ("read", "write")


FETCH = {"github": _github, "gitlab": _gitlab, "bitbucket": _bitbucket, "gitea": _gitea}


def fetch(h: _Host, path: str) -> dict:
    """{"public", "members", "gone"} of one repository. Raises SyncError when the host fails."""
    try:
        got = FETCH[h.src["kind"]](h, path)
    except ss.HttpError as e:
        if e.code != 404:
            raise
        return {"public": False, "members": [], "gone": True}
    members, seen = [], set()
    for m in got["members"]:
        if m and (m["logins"][0], m.get("email")) not in seen:
            seen.add((m["logins"][0], m.get("email")))
            members.append(m)
    return {"public": got["public"], "members": sorted(members, key=lambda m: m["logins"]), "gone": False}


# --- one run -------------------------------------------------------------------------------------------
PG_LOCK = "ki-host-access:"


@contextlib.contextmanager
def _lock():
    """One run at a time. Postgres mode: an advisory lock of the database, so replicas with their own
    disks do not overlap (an older run would write its answer over a newer one). Else a file lock."""
    if _pg():
        import pg_state
        with pg_state.session() as db:
            db.execute("SELECT pg_advisory_lock(hashtext(%s || current_schema()))", (PG_LOCK,))
            try:
                yield
            finally:
                with contextlib.suppress(Exception):
                    db.execute("SELECT pg_advisory_unlock(hashtext(%s || current_schema()))", (PG_LOCK,))
        return
    path = os.path.join(str(paths.data_home()), "logs", "host-access.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _ids(entry: dict | None) -> set[str]:
    """The identities of a project's members as they decide access: the host (a provider kind on its public
    host), every login, and the e-mail. `github:octocat`, `git.example.com:ann/ann2<ann@example.com>`."""
    if not entry:
        return set()
    kind, host = entry.get("kind"), entry.get("host") or ""
    scope = kind if kind in ss.HOSTS and host == _canonical(kind) else (f"[{host}]" if host in ss.HOSTS else host)
    out = set()
    for m in entry.get("members") or []:
        if isinstance(m, dict) and m.get("logins"):
            text = join_login(scope, "/".join(str(x) for x in m["logins"]))
            out.add(text + (f"<{m['email']}>" if m.get("email") else ""))
    return out


def changes(old: dict, new: dict, now: float, env=None) -> list[str]:
    """One line per project whose host access changed in this run: for the audit log."""
    limit = stale_seconds(env)
    before, after = old.get("projects") or {}, new.get("projects") or {}
    lines = []
    for name in sorted(set(before) | set(after)):
        o, n = before.get(name), after.get(name)
        if n is None:
            lines.append(f"{name}: left the synced list")
            continue
        if n.get("gone"):
            if not (o or {}).get("gone"):
                lines.append(f"{name}: gone from the host (deleted, renamed, or the token lost access); "
                             "its host grants end")
            continue
        if not _fresh(n, now, limit):
            if o is None or _fresh(o, o.get("tried") or 0, limit):
                lines.append(f"{name}: stale, no good answer from the host for {limit / 3600:g} hours; "
                             f"its host grants end ({n.get('error') or 'never answered'})"[:DETAIL_MAX])
            continue
        if bool(n.get("public")) != bool((o or {}).get("public")):
            lines.append(f"{name}: {'public' if n.get('public') else 'not public'}")
        diff = sorted([f"+{x}" for x in _ids(n) - _ids(o)] + [f"-{x}" for x in _ids(o) - _ids(n)])
        if diff:
            text = f"{name}: " + " ".join(diff)
            if len(text) > DETAIL_MAX:
                text = text[:DETAIL_MAX].rsplit(" ", 1)[0] + " …"
            lines.append(text)
    return lines


def _default_events():
    import usage
    store = usage.Usage(os.environ.get("KI_USAGE_FILE") or os.path.join(str(paths.data_home()), "logs", "usage.json"))
    return store.event


def _touch(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S\n"))


def run(cfg: str, synced_path: str, env=None, now: float | None = None, sleep=time.sleep, events=None,
        out=None) -> int:
    """Ask the host of every synced project who may read it, and write the snapshot. -> 0, or 1 when a
    host failed for a project (that project keeps its last good answer)."""
    env = dict(os.environ) if env is None else env
    out = out or sys.stdout
    if not enabled(env):
        print("host access is off (KI_HOST_ACCESS)", file=out)
        return 0
    now = time.time() if now is None else now
    data = ss.load_config(cfg)
    srcs = {s["key"]: s for s in ss.sources(data)}
    used = {p["name"] for p in ss.synced_projects(data, synced_path)}
    rows = [r for r in ss.read_synced(synced_path)["projects"]
            if isinstance(r, dict) and r.get("name") in used and r.get("source") in srcs
            and isinstance(r.get("path"), str) and r["path"]]
    _touch(stamp_path())
    hosts: dict[str, _Host] = {}
    failed = 0
    with _lock():
        try:
            old = read_snapshot()
        except (OSError, ValueError) as e:
            print(f"warning: the last snapshot cannot be read ({e}); starting a new one", file=out)
            old = _empty()
        projects = {}
        for r in rows:
            src, name = srcs[r["source"]], r["name"]
            host = scope_of(src["url"])          # the login scope: host name, and a port that is not the default
            base = {"kind": src["kind"], "host": host, "path": r["path"]}
            prev = old["projects"].get(name) or {}
            if (prev.get("kind"), prev.get("host"), prev.get("path")) != (base["kind"], base["host"], base["path"]):
                prev = {}                     # another repository under this name: its old answer does not count
            try:
                if src["key"] not in hosts:
                    hosts[src["key"]] = _Host(src, env, sleep)
                projects[name] = {**base, **fetch(hosts[src["key"]], r["path"]), "ok": now, "tried": now, "error": ""}
            except ss.SyncError as e:
                failed += 1
                print(f"error: {name} ({r['path']}): {e}; kept its last good answer", file=out)
                projects[name] = {**base, "public": bool(prev.get("public")), "members": prev.get("members") or [],
                                  "gone": bool(prev.get("gone")), "ok": prev.get("ok"), "tried": now, "error": str(e)}
        new = {"version": VERSION, "ran": now, "projects": projects}
        write_snapshot(new)
    forget()
    lines = changes(old, new, now, env)
    if lines:
        try:
            emit = events or _default_events()
            for line in lines:
                emit(EVENT_USER, EVENT_ACTION, line)
        except Exception as e:  # noqa: BLE001 — the audit log never fails the run
            print(f"warning: the audit events were not written: {type(e).__name__}", file=out)
    for line in lines:
        print(f"  {line}", file=out)
    print(f"host access: {len(projects)} project{'' if len(projects) == 1 else 's'} asked, {failed} failed", file=out)
    return 1 if failed else 0


def due(env=None) -> bool:
    try:
        return time.time() - os.stat(stamp_path()).st_mtime >= interval(env)
    except OSError:
        return True


def tick(cfg: str, synced_path: str, env=None) -> int:
    """ki-refresh: a run when host access is on and KI_HOST_ACCESS_INTERVAL seconds passed since the last."""
    env = dict(os.environ) if env is None else env
    if not enabled(env) or not os.path.isfile(cfg) or not due(env):
        return 0
    return run(cfg, synced_path, env)


def show(out=None) -> int:
    out = out or sys.stdout
    snap = read_snapshot()
    now = time.time()
    late = stale(snap, now)
    ran = time.strftime("%F %T", time.localtime(snap["ran"])) if snap.get("ran") else "never"
    print(f"mode {mode()}, last run {ran}", file=out)
    for name, e in sorted(snap["projects"].items()):
        who = "public" if e.get("public") else ("gone" if e.get("gone") else f"{len(e.get('members') or [])} members")
        flag = " STALE" if name in late else ""
        print(f"{name}\t{e.get('kind')}:{e.get('path')}\t{who}{flag}"
              + (f"\terror: {e['error']}" if e.get("error") else ""), file=out)
    return 0


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["run"] and len(argv) == 3:
            return run(argv[1], argv[2])
        if argv[:1] == ["tick"] and len(argv) == 3:
            return tick(argv[1], argv[2])
        if argv == ["show"]:
            return show()
    except ss.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(__doc__.split("CLI:", 1)[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
