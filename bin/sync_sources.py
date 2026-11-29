#!/usr/bin/env python3
"""Projects from a code host: the `[[source]]` blocks of ki.projects.toml.

A source names an organisation or a user on GitHub (also GitHub Enterprise) or a group on GitLab (also
self-hosted). `ki sync` lists its repositories through the host's REST API (standard library only) and
writes them to `<data>/synced-projects.json`, a generated file: the user's config is never rewritten. The
build reads that list next to the hand-written `[[project]]` blocks; a hand-written block wins on a name.

Each synced repository becomes a git project the build already knows: `name`, `git` (the clone URL),
`branch` (the default branch) and `docs` (`docs` unless the source says otherwise; the build adds the
README at the top of the repository). The list also records, per repository, the host, the full path and
the visibility (public, private, internal), for a later mapping of host permissions to KI access.

Secrets: the token is read only from the environment (`KI_GITHUB_TOKEN`, `KI_GITLAB_TOKEN`, or the
variable a source names in `token_env`). It goes into the request header and nowhere else: not into the
config, the list, a log or an error message. It is never sent over plain http to another machine, and a
redirect or a next page on another host does not get it. For git, `git-env` prints GIT_CONFIG_* variables
with a credential helper that reads the same variable when git asks: nothing on disk, nothing in a URL.

A failed sync never empties the list: a source whose listing fails (rate limit, timeout, an error page,
too many repositories, an empty answer where the last one had repositories) keeps its previous projects.

  sync_sources.py run <config> <synced.json> <stamp> <gone-file>   list the hosts, write the list
  sync_sources.py git-env <config>                                  shell lines: the credential helper
  sync_sources.py tick <config> <stamp> <interval>                  ki-refresh: git-env + KI_SYNC_DUE=0|1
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
HOSTS = {
    "github": {"url": "https://github.com", "token_env": "KI_GITHUB_TOKEN", "user": "x-access-token"},
    "gitlab": {"url": "https://gitlab.com", "token_env": "KI_GITLAB_TOKEN", "user": "oauth2"},
}
KEYS = ("host", "org", "url", "api_url", "include", "exclude", "archived", "forks", "prefix", "docs", "clone",
        "token_env", "max_repos")
MAX_REPOS = 500        # per source, after the filters
MAX_PAGES = 200        # per source, 100 repositories a page: a hard stop for a host that pages forever
PER_PAGE = 100
VERSION = 1


class ConfigError(Exception):
    pass


class SyncError(Exception):
    pass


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
        for key in ("archived", "forks"):
            v = s.get(key, False)
            if not isinstance(v, bool):
                raise ConfigError(f"{where}: `{key}` must be true or false")
            flags[key] = v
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
        if not isinstance(token_env, str) or not ENV_RE.fullmatch(token_env):
            raise ConfigError(f"{where}: `token_env` must be the name of an environment variable")
        cap = s.get("max_repos", MAX_REPOS)
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
            raise ConfigError(f"{where}: `max_repos` must be a whole number above 0")
        out.append({"kind": kind, "org": org, "url": url, "api": api, **lists, **flags, "prefix": prefix,
                    "docs": docs, "clone": clone, "token_env": token_env, "max_repos": cap,
                    "key": f"{kind} {url} {org}"})
    return out


def api_base(kind: str, url: str) -> str:
    if kind == "github":
        return "https://api.github.com" if url == "https://github.com" else url + "/api/v3"
    return url + "/api/v4"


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
    text = text.replace("\n", " ")[:200]
    return text.replace(token, "***") if token else text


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
        except (ValueError, OSError):
            detail = ""
        detail = _scrub(str(detail), token)
        if e.code == 429 or (e.code == 403 and (hdrs.get("x-ratelimit-remaining") == "0" or "retry-after" in hdrs)):
            when = hdrs.get("retry-after")
            if when:
                when = f"in {when} s"
            elif hdrs.get("x-ratelimit-reset", "").isdigit():
                when = "at " + time.strftime("%H:%M:%S", time.localtime(int(hdrs["x-ratelimit-reset"])))
            else:
                when = "later"
            raise SyncError(f"the rate limit of the host is reached; try again {when}"
                            + ("" if token else " (a token gives a higher limit)")) from None
        hint = {401: "the token was refused", 403: "no access with this token",
                404: "no such organisation or group, or it is not visible without a token"}.get(e.code, "")
        raise SyncError(f"HTTP {e.code} from {_where(url)}" + (f": {hint}" if hint else "")
                        + (f" ({detail})" if detail else "")) from None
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


def paged(first: str, headers: dict, token: str, timeout: float):
    """Every item of a paged list answer, following `Link: <...>; rel="next"` on the same host only."""
    url, pages = first, 0
    base = urllib.parse.urlsplit(first)
    while url:
        pages += 1
        if pages > MAX_PAGES:
            raise SyncError(f"more than {MAX_PAGES} pages of repositories; narrow the source")
        body, hdrs = get_json(url, headers, token, timeout)
        if not isinstance(body, list):
            raise SyncError(f"the answer of {_where(url)} is not a list of repositories")
        yield from body
        url = _next_link(hdrs.get("link", ""))
        if url:
            u = urllib.parse.urlsplit(url)
            if (u.scheme, u.netloc) != (base.scheme, base.netloc):
                raise SyncError(f"the next page is on another host ({u.scheme}://{u.netloc}); not followed")


# --- listing -----------------------------------------------------------------------------------------
def token_of(src: dict, env: dict) -> str:
    return env.get(src["token_env"], "")


def list_repos(src: dict, env: dict, warn) -> list[dict]:
    """The repositories of one source after its filters, as synced-list rows. Raises SyncError."""
    token = token_of(src, env)
    api = urllib.parse.urlsplit(src["api"])
    if token and api.scheme != "https" and not _loopback(api.hostname or ""):
        raise SyncError(f"{src['api']}: a token is sent only over https (or to this machine)")
    timeout = float(env.get("KI_SYNC_TIMEOUT") or 30)
    headers = {"User-Agent": "knowledge-index-sync"}
    org_q = urllib.parse.quote(src["org"], safe="")
    if src["kind"] == "github":
        headers["Accept"] = "application/vnd.github+json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        query = urllib.parse.urlencode({"per_page": PER_PAGE, "type": "all"})
        try:
            items = list(paged(f"{src['api']}/orgs/{org_q}/repos?{query}", headers, token, timeout))
        except SyncError as e:
            if "HTTP 404" not in str(e):
                raise
            query = urllib.parse.urlencode({"per_page": PER_PAGE, "type": "owner"})
            items = list(paged(f"{src['api']}/users/{org_q}/repos?{query}", headers, token, timeout))
    else:
        if token:
            headers["PRIVATE-TOKEN"] = token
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


def _row(src: dict, it: dict, host: str, warn) -> dict | None:
    gh = src["kind"] == "github"
    if gh:
        full, rel = it.get("full_name"), it.get("name")
        url = it.get("ssh_url" if src["clone"] == "ssh" else "clone_url")
        fork = bool(it.get("fork"))
        empty = it.get("size") == 0
        vis = it.get("visibility") or ("private" if it.get("private") else "public")
    else:
        full = it.get("path_with_namespace")
        rel = full[len(src["org"]) + 1:] if isinstance(full, str) and full.startswith(src["org"] + "/") else None
        url = it.get("ssh_url_to_repo" if src["clone"] == "ssh" else "http_url_to_repo")
        fork = "forked_from_project" in it
        empty = bool(it.get("empty_repo"))
        vis = it.get("visibility") or "private"
    if not all(isinstance(x, str) and x for x in (full, rel, url)):
        return None
    if not any(fnmatch.fnmatchcase(rel, p) for p in src["include"]) \
            or any(fnmatch.fnmatchcase(rel, p) for p in src["exclude"]):
        return None
    if bool(it.get("archived")) and not src["archived"]:
        return None
    if fork and not src["forks"]:
        return None
    branch = it.get("default_branch")
    if empty or not isinstance(branch, str) or not branch:
        warn(f"  [{full}] empty repository, left out")
        return None
    if re.match(r"[a-z][a-z0-9+.-]*://[^/@]*:[^/@]*@", url, re.I) or re.match(r"https?://[^/@]+@", url, re.I) \
            or any(c in url + branch for c in "|,\n\"\\"):
        warn(f"  [{full}] its clone URL holds a user or password, or a character the build cannot take; left out")
        return None
    name = re.sub(r"[^A-Za-z0-9_-]", "-", src["prefix"] + rel.replace("/", "-")).lstrip("-_")
    if not NAME_RE.fullmatch(name) or name in RESERVED:
        warn(f"  [{full}] cannot be a project name ({name!r}); set `prefix`")
        return None
    return {"name": name, "git": url, "branch": branch, "docs": src["docs"], "source": src["key"],
            "host": host, "path": full, "visibility": str(vis), "archived": bool(it.get("archived")),
            "fork": fork}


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
        user = HOSTS[s["kind"]]["user"]
        helper = (f'!f() {{ test "$1" = get || exit 0; test -n "${s["token_env"]}" || exit 0; '
                  f'echo username={user}; printf "password=%s\\n" "${s["token_env"]}"; }}; f')
        for key, value in ((f"credential.{ctx}.helper", ""), (f"credential.{ctx}.helper", helper)):
            out[f"GIT_CONFIG_KEY_{count}"] = key
            out[f"GIT_CONFIG_VALUE_{count}"] = value
            count += 1
    if out:
        out["GIT_CONFIG_COUNT"] = str(count)
    return out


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
