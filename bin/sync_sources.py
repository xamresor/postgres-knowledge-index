#!/usr/bin/env python3
"""Projects from a code host: the `[[source]]` blocks of ki.projects.toml.

A source names an organisation or a user on GitHub (also GitHub Enterprise), a group on GitLab (also
self-hosted), a workspace on Bitbucket Cloud or a project on Bitbucket Data Center, or an organisation or a
user on Gitea (also Forgejo and Codeberg, which speak the same API). `ki sync` lists its repositories through the host's REST API (standard library only) and
writes them to `<data>/synced-projects.json`, a generated file: the user's config is never rewritten. The
build reads that list next to the hand-written `[[project]]` blocks; a hand-written block wins on a name.

Each synced repository becomes a git project the build already knows: `name`, `git` (the clone URL),
`branch` (the default branch) and `docs` (`docs` unless the source says otherwise; the build adds the
README at the top of the repository). The list also records, per repository, the host, the full path and
the visibility (public, private, internal): bin/host_access.py asks the host who may read each one.

Secrets: the token is read only from the environment (`KI_GITHUB_TOKEN`, `KI_GITLAB_TOKEN`,
`KI_BITBUCKET_TOKEN`, `KI_GITEA_TOKEN`, or the variable a source names in `token_env`). It goes into the request header and nowhere else: not into the
config, the list, a log or an error message. It is never sent over plain http to another machine, and a
redirect or a next page on another host does not get it. For git, `git-env` prints GIT_CONFIG_* variables
with a credential helper that reads the same variable when git asks: nothing on disk, nothing in a URL.

A failed sync never empties the list: a source whose listing fails (rate limit, timeout, an error page,
too many repositories, an empty answer where the last one had repositories) keeps its previous projects.

  sync_sources.py run <config> <synced.json> <stamp> <gone-file>   list the hosts, write the list
  sync_sources.py git-env <config>                                  shell lines: the credential helper
  sync_sources.py tick <config> <stamp> <interval>                  ki-refresh: git-env + KI_SYNC_DUE=0|1
  sync_sources.py due <config> <stamp> <interval>                   ki update: exit 0 when a sync is due
  sync_sources.py token-vars <config>                               the token variables (defaults + token_env)
  sync_sources.py names <config> <synced.json>                      the synced projects the build uses
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import socket
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
RESERVED = ("db", "domain")
# Per host: the default web address, the token variable, and the user name git gives with the token over
# HTTPS (`user_env` names a variable that overrides it: a Bitbucket personal token needs the account's name).
# Bitbucket: an access token or an API token works as `Authorization: Bearer`, and `x-token-auth` as the git
# user (support.atlassian.com "Using access tokens", "Using API tokens"; Data Center: "HTTP access tokens").
# Gitea and Forgejo take the token as the git password and do not check the user name (services/auth/basic.go).
HOSTS = {
    "github": {"url": "https://github.com", "token_env": "KI_GITHUB_TOKEN", "user": "x-access-token", "user_env": ""},
    "gitlab": {"url": "https://gitlab.com", "token_env": "KI_GITLAB_TOKEN", "user": "oauth2", "user_env": ""},
    "bitbucket": {"url": "https://bitbucket.org", "token_env": "KI_BITBUCKET_TOKEN", "user": "x-token-auth",
                  "user_env": "KI_BITBUCKET_USER"},
    "gitea": {"url": "", "token_env": "KI_GITEA_TOKEN", "user": "ki", "user_env": ""},
}
KEYS = ("host", "org", "url", "api_url", "include", "exclude", "archived", "forks", "mirrors", "prefix", "docs",
        "clone", "token_env", "user_env", "max_repos")
MAX_REPOS = 500        # per source, after the filters
MAX_PAGES = 200        # per source, 100 repositories a page: a hard stop for a host that pages forever
PER_PAGE = 100
GITEA_PAGE = 50
VERSION = 1


class ConfigError(Exception):
    pass


class SyncError(Exception):
    pass


class HttpError(SyncError):
    """An error answer of the host: `code` is its HTTP status (bin/host_access.py tells a 404 apart)."""

    def __init__(self, msg: str, code: int):
        super().__init__(msg)
        self.code = code


class RateLimited(SyncError):
    """The host's rate limit: `wait` is the seconds until it lifts (Retry-After, X-RateLimit-Reset), or None
    when the host did not say. `ki sync` stops on it; bin/host_access.py waits a short time and asks again."""

    def __init__(self, msg: str, wait: float | None):
        super().__init__(msg)
        self.wait = wait


# --- the config --------------------------------------------------------------------------------------
def load_config(path: str) -> dict:
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from None


def sources(data: dict) -> list[dict]:
    """The `[[source]]` blocks, checked, with defaults filled in."""
    raw = data.get("source", [])
    if not isinstance(raw, list) or not all(isinstance(s, dict) for s in raw):
        raise ConfigError("use [[source]] blocks")
    out = []
    for i, s in enumerate(raw, 1):
        where = f"[[source]] block {i}"
        if "token" in s or "password" in s:
            raise ConfigError(f"{where}: a token never goes into the config; give it through the environment "
                              f"({', '.join(h['token_env'] for h in HOSTS.values())}, or the variable named "
                              "in `token_env`)")
        for k in sorted(set(s) - set(KEYS)):
            raise ConfigError(f"{where}: unknown key `{k}` (known: {', '.join(KEYS)})")
        kind = s.get("host")
        if kind not in HOSTS:
            raise ConfigError(f"{where}: `host` must be one of {', '.join(HOSTS)}")
        org = s.get("org")
        if not isinstance(org, str) or not org.strip("/") or any(c in org for c in " ?#\n"):
            raise ConfigError(f"{where}: `org` must name the organisation, user or group (GitLab: its full path)")
        org = org.strip("/")
        url = s.get("url", HOSTS[kind]["url"])
        if not url:
            raise ConfigError(f"{where}: `url` is required for {kind} (e.g. \"https://codeberg.org\")")
        api = s.get("api_url", "")
        for key, v in (("url", url), ("api_url", api)):
            if not isinstance(v, str):
                raise ConfigError(f"{where}: `{key}` must be a string")
            if v and (not re.match(r"https?://[^/@\s]+(/\S*)?$", v)):
                raise ConfigError(f"{where}: `{key}` must be an http(s) address without a user or password")
        url = url.rstrip("/")
        api = api.rstrip("/") or api_base(kind, url)
        lists = {}
        for key, default in (("include", ["*"]), ("exclude", [])):
            v = s.get(key, default)
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ConfigError(f"{where}: `{key}` must be a list of name patterns, e.g. [\"api-*\"]")
            lists[key] = v
        flags = {}
        for key in ("archived", "forks", "mirrors"):
            v = s.get(key, False)
            if not isinstance(v, bool):
                raise ConfigError(f"{where}: `{key}` must be true or false")
            flags[key] = v
        if "mirrors" in s and kind != "gitea":
            raise ConfigError(f"{where}: `mirrors` is a Gitea key")
        prefix, docs = s.get("prefix", ""), s.get("docs", "docs")
        if not isinstance(prefix, str) or (prefix and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", prefix)):
            raise ConfigError(f"{where}: `prefix` may hold letters, digits, '-' and '_'")
        if not isinstance(docs, str) or docs.startswith("/") or ".." in docs.split("/") \
                or any(c in docs for c in "|,\n"):
            raise ConfigError(f"{where}: `docs` must be a folder relative to each repository")
        clone = s.get("clone", "https")
        if clone not in ("https", "ssh"):
            raise ConfigError(f"{where}: `clone` must be \"https\" or \"ssh\"")
        token_env = s.get("token_env", HOSTS[kind]["token_env"])
        user_env = s.get("user_env", HOSTS[kind]["user_env"])
        for key, v in (("token_env", token_env), ("user_env", user_env or "X")):
            if not isinstance(v, str) or not ENV_RE.fullmatch(v):
                raise ConfigError(f"{where}: `{key}` must be the name of an environment variable")
        cap = s.get("max_repos", MAX_REPOS)
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
            raise ConfigError(f"{where}: `max_repos` must be a whole number above 0")
        out.append({"kind": kind, "org": org, "url": url, "api": api, **lists, **flags, "prefix": prefix,
                    "docs": docs, "clone": clone, "token_env": token_env, "user_env": user_env, "max_repos": cap,
                    "key": f"{kind} {url} {org}"})
    return out


def api_base(kind: str, url: str) -> str:
    if kind == "github":
        return "https://api.github.com" if url == "https://github.com" else url + "/api/v3"
    if kind == "bitbucket":
        return "https://api.bitbucket.org/2.0" if url == "https://bitbucket.org" else url + "/rest/api/1.0"
    if kind == "gitea":
        return url + "/api/v1"
    return url + "/api/v4"


def bitbucket_cloud(src: dict) -> bool:
    """Bitbucket Cloud speaks API 2.0; Data Center / Server speaks REST 1.0 under its own address."""
    return src["kind"] == "bitbucket" and src["api"].endswith("/2.0")


# --- HTTP --------------------------------------------------------------------------------------------
def _loopback(host: str) -> bool:
    return host in ("localhost", "127.0.0.1", "::1") or host.startswith("127.")


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only on the same scheme and host: urllib would carry the token header along."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a, b = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (a.scheme, a.netloc) != (b.scheme, b.netloc):
            raise SyncError(f"the host answered with a redirect to another host ({b.scheme}://{b.netloc}); "
                            "not followed, so the token stays here (set `api_url`?)")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameHostRedirect)


def _scrub(text: str, token: str) -> str:
    """One line of at most 200 characters without the token. Masked before the cut: a token across the cut
    would leave its first characters."""
    text = text.replace(token, "***") if token else text
    return text.replace("\n", " ")[:200]


def get_json(url: str, headers: dict, token: str, timeout: float) -> tuple[object, dict]:
    """One GET: (JSON body, lower-case headers). Every failure is a SyncError with a message that never
    holds the token."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(64 * 2**20 + 1)
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in (e.headers or {}).items()}
        try:
            body = json.loads(e.read(65536) or b"{}")
            detail = body.get("message", "") if isinstance(body, dict) else ""
            if not detail and isinstance(body, dict) and isinstance(body.get("error"), dict):
                detail = body["error"].get("message", "")      # Bitbucket Cloud
            if not detail and isinstance(body, dict) and isinstance(body.get("errors"), list) and body["errors"]:
                first = body["errors"][0]                       # Bitbucket Data Center
                detail = first.get("message", "") if isinstance(first, dict) else ""
        except (ValueError, OSError):
            detail = ""
        detail = _scrub(str(detail), token)
        if e.code == 429 or (e.code == 403 and (hdrs.get("x-ratelimit-remaining") == "0" or "retry-after" in hdrs)):
            when, wait = hdrs.get("retry-after"), None
            if when:
                wait = float(when) if when.strip().isdigit() else None
                when = f"in {when} s"
            elif hdrs.get("x-ratelimit-reset", "").isdigit():
                wait = max(0.0, int(hdrs["x-ratelimit-reset"]) - time.time())
                when = "at " + time.strftime("%H:%M:%S", time.localtime(int(hdrs["x-ratelimit-reset"])))
            else:
                when = "later"
            raise RateLimited(f"the rate limit of the host is reached; try again {when}"
                              + ("" if token else " (a token gives a higher limit)"), wait) from None
        hint = {401: "the token was refused", 403: "no access with this token",
                404: "no such organisation or group, or it is not visible without a token"}.get(e.code, "")
        raise HttpError(f"HTTP {e.code} from {_where(url)}" + (f": {hint}" if hint else "")
                        + (f" ({detail})" if detail else ""), e.code) from None
    except SyncError:
        raise
    except (TimeoutError, socket.timeout):
        raise SyncError(f"{_where(url)} timed out after {timeout:g} s") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, SyncError):
            raise e.reason from None
        reason = "timed out" if isinstance(e.reason, (TimeoutError, socket.timeout)) else _scrub(str(e.reason), token)
        raise SyncError(f"cannot reach {_where(url)}: {reason}") from None
    except OSError as e:
        raise SyncError(f"cannot reach {_where(url)}: {_scrub(str(e), token)}") from None
    if len(raw) > 64 * 2**20:
        raise SyncError(f"the answer of {_where(url)} is over 64 MB")
    try:
        return json.loads(raw), hdrs
    except ValueError:
        raise SyncError(f"the answer of {_where(url)} is not JSON") from None


def _where(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    return f"{u.scheme}://{u.netloc}{u.path}"


def _next_link(link: str) -> str:
    for part in link.split(","):
        m = re.match(r'\s*<([^>]+)>\s*;(.*)', part)
        if m and re.search(r'rel="?next"?', m.group(2)):
            return m.group(1)
    return ""


def _with_query(url: str, **params) -> str:
    u = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(u.query))
    q.update({k: str(v) for k, v in params.items()})
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, urllib.parse.urlencode(q), ""))


def paged(first: str, headers: dict, token: str, timeout: float, style: str = "link", get=None):
    """Every item of a paged list answer, on the same host only. `style`: "link" = a JSON list and the
    `Link: <...>; rel="next"` header (GitHub, GitLab, Gitea); "next" = `{"values": [...], "next": "<url>"}`
    (Bitbucket Cloud); "start" = `{"values": [...], "isLastPage": false, "nextPageStart": N}` (Bitbucket
    Data Center), asked again with `start=N`. `get` replaces get_json (the same arguments and answer)."""
    get = get or get_json
    url, pages = first, 0
    base = urllib.parse.urlsplit(first)
    while url:
        pages += 1
        if pages > MAX_PAGES:
            raise SyncError(f"more than {MAX_PAGES} pages of {_where(first)}; narrow the source")
        body, hdrs = get(url, headers, token, timeout)
        if style == "link":
            items, url = body, _next_link(hdrs.get("link", ""))
        elif isinstance(body, dict):
            items = body.get("values")
            if style == "next":
                url = body.get("next") if isinstance(body.get("next"), str) else ""
            else:
                nxt = body.get("nextPageStart")
                last = body.get("isLastPage", True) is not False or not isinstance(nxt, int) or isinstance(nxt, bool)
                url = "" if last else _with_query(url, start=nxt)
        else:
            items = None
        if not isinstance(items, list):
            raise SyncError(f"the answer of {_where(url or first)} is not a list of repositories")
        yield from items
        if url:
            u = urllib.parse.urlsplit(url)
            if (u.scheme, u.netloc) != (base.scheme, base.netloc):
                raise SyncError(f"the next page is on another host ({u.scheme}://{u.netloc}); not followed")


# --- listing -----------------------------------------------------------------------------------------
def token_of(src: dict, env: dict) -> str:
    return env.get(src["token_env"], "")


def request_headers(src: dict, token: str) -> dict:
    """The headers of an API request to the host of `src`, with the token in the header that host reads.
    Refuses (SyncError) to send a token over plain http to another machine."""
    api = urllib.parse.urlsplit(src["api"])
    if token and api.scheme != "https" and not _loopback(api.hostname or ""):
        raise SyncError(f"{src['api']}: a token is sent only over https (or to this machine)")
    headers = {"User-Agent": "knowledge-index-sync"}
    if src["kind"] == "github":
        headers["Accept"] = "application/vnd.github+json"
    elif src["kind"] == "bitbucket":
        headers["Accept"] = "application/json"
    if token:
        if src["kind"] == "gitlab":
            headers["PRIVATE-TOKEN"] = token
        elif src["kind"] == "gitea":
            headers["Authorization"] = f"token {token}"
        else:
            headers["Authorization"] = f"Bearer {token}"
    return headers


def list_repos(src: dict, env: dict, warn) -> list[dict]:
    """The repositories of one source after its filters, as synced-list rows. Raises SyncError."""
    token = token_of(src, env)
    headers = request_headers(src, token)
    timeout = float(env.get("KI_SYNC_TIMEOUT") or 30)
    org_q = urllib.parse.quote(src["org"], safe="")
    if src["kind"] in ("github", "gitea"):
        if src["kind"] == "github":
            org_q_ = {"per_page": PER_PAGE, "type": "all"}
            user_q = {"per_page": PER_PAGE, "type": "owner"}
        else:
            # Gitea's default page size (MAX_RESPONSE_ITEMS) is 50; a larger limit is cut to it.
            org_q_ = user_q = {"limit": GITEA_PAGE}
        try:
            items = list(paged(f"{src['api']}/orgs/{org_q}/repos?{urllib.parse.urlencode(org_q_)}",
                               headers, token, timeout))
        except SyncError as e:
            if "HTTP 404" not in str(e):
                raise
            items = list(paged(f"{src['api']}/users/{org_q}/repos?{urllib.parse.urlencode(user_q)}",
                               headers, token, timeout))
    elif src["kind"] == "bitbucket":
        if bitbucket_cloud(src):
            items = list(paged(f"{src['api']}/repositories/{org_q}?pagelen=100", headers, token, timeout, "next"))
        else:
            items = list(paged(f"{src['api']}/projects/{org_q}/repos?limit=100", headers, token, timeout, "start"))
    else:
        q = {"per_page": PER_PAGE, "include_subgroups": "true", "with_shared": "false", "order_by": "id",
             "sort": "asc"}
        if not src["archived"]:
            q["archived"] = "false"
        items = list(paged(f"{src['api']}/groups/{org_q}/projects?{urllib.parse.urlencode(q)}",
                           headers, token, timeout))
    host = urllib.parse.urlsplit(src["url"]).netloc
    rows = []
    for it in items:
        if not isinstance(it, dict):
            continue
        row = _row(src, it, host, warn)
        if row is None:
            continue
        rows.append(row)
        if len(rows) > src["max_repos"]:
            raise SyncError(f"more than {src['max_repos']} repositories match; raise `max_repos` or narrow "
                            "`include` / `exclude`")
    return rows


def _bitbucket_clone(it: dict, names: tuple[str, ...]) -> str:
    """The clone link of a Bitbucket repository by its name ("https"/"http" or "ssh"), without the user
    name Bitbucket puts in it for a signed-in caller (`https://ann@host/...`). A user with a password stays,
    and the row is refused below."""
    links = it.get("links", {}).get("clone", []) if isinstance(it.get("links"), dict) else []
    for link in links if isinstance(links, list) else []:
        if isinstance(link, dict) and link.get("name") in names and isinstance(link.get("href"), str):
            return re.sub(r"^(https?://)[^/@:]+@", r"\1", link["href"], flags=re.I)
    return ""


def _fields(src: dict, it: dict) -> dict:
    """The fields of one repository, the same for every host. `branch` None = take the remote's HEAD."""
    kind, ssh = src["kind"], src["clone"] == "ssh"
    if kind == "github":
        return {"full": it.get("full_name"), "rel": it.get("name"),
                "url": it.get("ssh_url" if ssh else "clone_url"), "fork": bool(it.get("fork")),
                "empty": it.get("size") == 0, "archived": bool(it.get("archived")), "mirror": False,
                "vis": it.get("visibility") or ("private" if it.get("private") else "public"),
                "branch": it.get("default_branch") or ""}
    if kind == "gitlab":
        full = it.get("path_with_namespace")
        rel = full[len(src["org"]) + 1:] if isinstance(full, str) and full.startswith(src["org"] + "/") else None
        return {"full": full, "rel": rel, "url": it.get("ssh_url_to_repo" if ssh else "http_url_to_repo"),
                "fork": bool(it.get("forked_from_project")), "empty": bool(it.get("empty_repo")),
                "archived": bool(it.get("archived")), "mirror": False, "vis": it.get("visibility") or "private",
                "branch": it.get("default_branch") or ""}
    if kind == "gitea":
        vis = "internal" if it.get("internal") else ("private" if it.get("private") else "public")
        return {"full": it.get("full_name"), "rel": it.get("name"),
                "url": it.get("ssh_url" if ssh else "clone_url"), "fork": bool(it.get("fork")),
                "empty": bool(it.get("empty")), "archived": bool(it.get("archived")),
                "mirror": bool(it.get("mirror")), "vis": vis, "branch": it.get("default_branch") or ""}
    if bitbucket_cloud(src):
        main = it.get("mainbranch")
        branch = main.get("name") if isinstance(main, dict) else ""
        return {"full": it.get("full_name"), "rel": it.get("slug"),
                "url": _bitbucket_clone(it, ("ssh",) if ssh else ("https",)), "fork": bool(it.get("parent")),
                "empty": not branch, "archived": False, "mirror": False,
                "vis": "private" if it.get("is_private") else "public", "branch": branch}
    # Bitbucket Data Center lists no default branch: the build fetches the remote's HEAD.
    project = it.get("project") if isinstance(it.get("project"), dict) else {}
    slug = it.get("slug")
    return {"full": f"{project.get('key')}/{slug}" if project.get("key") and slug else None, "rel": slug,
            "url": _bitbucket_clone(it, ("ssh",) if ssh else ("http", "https")), "fork": bool(it.get("origin")),
            "empty": False, "archived": bool(it.get("archived")), "mirror": False,
            "vis": "public" if it.get("public") else "private", "branch": None}


def _row(src: dict, it: dict, host: str, warn) -> dict | None:
    f = _fields(src, it)
    full, rel, url, fork = f["full"], f["rel"], f["url"], f["fork"]
    if not all(isinstance(x, str) and x for x in (full, rel, url)):
        return None
    if not any(fnmatch.fnmatchcase(rel, p) for p in src["include"]) \
            or any(fnmatch.fnmatchcase(rel, p) for p in src["exclude"]):
        return None
    if f["archived"] and not src["archived"]:
        return None
    if fork and not src["forks"]:
        return None
    if f["mirror"] and not src["mirrors"]:
        return None
    branch = f["branch"]
    if branch is None:
        branch = ""
    elif f["empty"] or not isinstance(branch, str) or not branch:
        warn(f"  [{full}] empty repository, left out")
        return None
    vis = f["vis"]
    if re.match(r"[a-z][a-z0-9+.-]*://[^/@]*:[^/@]*@", url, re.I) or re.match(r"https?://[^/@]+@", url, re.I) \
            or any(c in url + branch for c in "|,\n\"\\"):
        warn(f"  [{full}] its clone URL holds a user or password, or a character the build cannot take; left out")
        return None
    name = re.sub(r"[^A-Za-z0-9_-]", "-", src["prefix"] + rel.replace("/", "-")).lstrip("-_")
    if not NAME_RE.fullmatch(name) or name in RESERVED:
        warn(f"  [{full}] cannot be a project name ({name!r}); set `prefix`")
        return None
    return {"name": name, "git": url, "branch": branch, "docs": src["docs"], "source": src["key"],
            "host": host, "path": full, "visibility": str(vis), "archived": f["archived"], "fork": fork}


# --- the synced list ---------------------------------------------------------------------------------
def read_synced(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {"version": VERSION, "sources": {}, "projects": []}
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from None
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise ConfigError(f"{path}: not a synced project list")
    data.setdefault("sources", {})
    return data


def write_synced(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.new"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def hand_written(data: dict) -> set[str]:
    return {p.get("name") for p in data.get("project", []) if isinstance(p, dict) and isinstance(p.get("name"), str)}


def synced_projects(data: dict, synced_path: str, self_docs: str = "", warn=None) -> list[dict]:
    """The synced projects the build uses: from a source still in the config, not named by a hand-written
    block, with a valid name. Each one as a [[project]]-like dict (name, git, branch, docs)."""
    live = {s["key"] for s in sources(data)}
    if not live:
        return []
    taken = hand_written(data)
    out = []
    for r in read_synced(synced_path)["projects"]:
        if not isinstance(r, dict) or r.get("source") not in live:
            continue
        name = r.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name in RESERVED or name in taken \
                or (self_docs and name == self_docs):
            if warn and isinstance(name, str) and name not in taken:
                warn(f"warning: synced project {name!r} is left out: the name is reserved")
            continue
        if not all(isinstance(r.get(k), str) for k in ("git", "branch", "docs")):
            continue
        taken.add(name)
        out.append({"name": name, "git": r["git"], "branch": r["branch"], "docs": r["docs"]})
    return out


def run(cfg: str, synced_path: str, stamp: str, gone_file: str, env: dict) -> int:
    data = load_config(cfg)
    srcs = sources(data)
    if stamp:
        os.makedirs(os.path.dirname(stamp) or ".", exist_ok=True)
        with open(stamp, "w") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S\n"))
    old = read_synced(synced_path)
    old_by_source: dict[str, list[dict]] = {}
    for r in old["projects"]:
        if isinstance(r, dict):
            old_by_source.setdefault(r.get("source", ""), []).append(r)
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    rows: list[dict] = []
    states: dict[str, dict] = {}
    failed = 0

    def warn(msg: str) -> None:
        print(msg, file=sys.stderr)

    for src in srcs:
        label = f"{src['org']} ({urllib.parse.urlsplit(src['url']).netloc})"
        prev = old_by_source.get(src["key"], [])
        try:
            got = list_repos(src, env, warn)
            if not got and prev:
                raise SyncError(f"the host returned no repositories, the last sync had {len(prev)}; if that is "
                                "right, take the source out of the config")
        except SyncError as e:
            failed += 1
            print(f"error: {label}: {e}; kept its previous {len(prev)} projects", file=sys.stderr)
            rows.extend(prev)
            states[src["key"]] = {**old["sources"].get(src["key"], {}), "error": str(e), "tried": now}
            continue
        before = {r.get("name") for r in prev}
        after = {r["name"] for r in got}
        print(f"{label}: {len(got)} {'repository' if len(got) == 1 else 'repositories'}"
              + (f", new: {' '.join(sorted(after - before))}" if after - before else "")
              + (f", gone: {' '.join(sorted(before - after))}" if before - after else ""))
        rows.extend(got)
        states[src["key"]] = {"synced": now, "tried": now, "count": len(got)}
    # one name, one project: the first source wins; a later one with the same name needs a prefix
    seen, unique = set(), []
    for r in rows:
        if r.get("name") in seen:
            if r.get("source") != next(u.get("source") for u in unique if u.get("name") == r.get("name")):
                warn(f"warning: {r.get('path')}: the name {r.get('name')!r} is taken by another source; "
                     "set `prefix` on one of them")
            continue
        seen.add(r.get("name"))
        unique.append(r)
    write_synced(synced_path, {"version": VERSION, "sources": states, "projects": unique})
    # gone: the names the old list had and the new one has not, unless a hand-written block owns the name
    taken = hand_written(data)
    gone = sorted({r.get("name") for r in old["projects"] if isinstance(r, dict)} - seen - taken - {None})
    if gone_file:
        with open(gone_file, "w", encoding="utf-8") as fh:
            fh.write("".join(f"{n}\n" for n in gone if isinstance(n, str) and NAME_RE.fullmatch(n)))
    return 1 if failed else 0


# --- git credentials ---------------------------------------------------------------------------------
def git_env(data: dict, env: dict) -> dict[str, str]:
    """GIT_CONFIG_* variables that give git a credential helper per host of a source whose token variable
    is set. The helper prints the variable's value when git asks; the value itself is not in here. An empty
    helper first clears the user's helpers for that host, so a `store` helper does not save the token."""
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    out: dict[str, str] = {}
    done = set()
    for s in sources(data):
        if not env.get(s["token_env"]) or s["clone"] != "https":
            continue
        u = urllib.parse.urlsplit(s["url"])
        ctx = f"{u.scheme}://{u.netloc}"
        if ctx in done:
            continue
        done.add(ctx)
        # The user name: the variable `user_env` names when it is set (a Bitbucket personal token needs the
        # account's name), else the host's fixed name. Both are read when git asks, like the token.
        user = HOSTS[s["kind"]]["user"]
        who = f'"${{{s["user_env"]}:-{user}}}"' if s["user_env"] else user
        helper = (f'!f() {{ test "$1" = get || exit 0; test -n "${s["token_env"]}" || exit 0; '
                  f'printf "username=%s\\n" {who}; printf "password=%s\\n" "${s["token_env"]}"; }}; f')
        for key, value in ((f"credential.{ctx}.helper", ""), (f"credential.{ctx}.helper", helper)):
            out[f"GIT_CONFIG_KEY_{count}"] = key
            out[f"GIT_CONFIG_VALUE_{count}"] = value
            count += 1
    if out:
        out["GIT_CONFIG_COUNT"] = str(count)
    return out


def token_vars(data: dict) -> list[str]:
    """The names of the variables that may hold a code-host token: each host's default and every `token_env`.
    The build keeps them away from the tools that run the indexed code (php artisan, SCIP indexers)."""
    names = {h["token_env"] for h in HOSTS.values()}
    names |= {s["token_env"] for s in sources(data)}
    return sorted(names)


def _exports(values: dict[str, str]) -> str:
    return "".join(f"export {k}={shlex.quote(v)}\n" for k, v in values.items())


def sync_due(data: dict, stamp: str, interval: str) -> bool:
    if not sources(data) or interval == "off":
        return False
    try:
        every = int(interval or 3600)
    except ValueError:
        every = 3600
    try:
        return time.time() - os.stat(stamp).st_mtime >= every
    except OSError:
        return True


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, args = argv[0], argv[1:]
    try:
        if cmd == "run" and len(args) == 4:
            return run(*args, env=dict(os.environ))
        data = load_config(args[0])
        if cmd == "git-env":
            sys.stdout.write(_exports(git_env(data, dict(os.environ))))
            return 0
        if cmd == "tick" and len(args) == 3:
            sys.stdout.write(_exports(git_env(data, dict(os.environ))))
            print(f"KI_SYNC_DUE={1 if sync_due(data, args[1], args[2]) else 0}")
            return 0
        if cmd == "token-vars" and len(args) == 1:
            print(" ".join(token_vars(data)))
            return 0
        if cmd == "due" and len(args) == 3:
            return 0 if sync_due(data, args[1], args[2]) else 1
        if cmd == "names" and len(args) == 2:
            for p in synced_projects(data, args[1]):
                print(p["name"])
            return 0
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
