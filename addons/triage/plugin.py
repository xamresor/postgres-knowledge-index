"""triage — an error or a ticket onto the code graph, for people and agents without the code (BSL 1.1).

Support people, bug-triage agents and contractors often have no checkout. What they do have every day is
a stack trace (or a Sentry issue) and a ticket text. Two tools turn those into places in the graph:

  triage_error   frames of a stack trace / Sentry event -> the methods they ran in, the HTTP routes and
                 controllers that lead there, the frontend code that calls those routes, the domain,
                 files that change together with them (when `co-change` is on) and who owns them
                 (CODEOWNERS, when the code is on disk)
  triage_ticket  the words, paths and code names of a ticket -> endpoints, controllers, tables and
                 frontend screens it likely touches, ranked, each with the words that matched

They read only what the core already indexes (the graph and the contract index) and never print code
text when the caller has no source access (bin/code_guard.py): the only code they could print is the
source line Sentry sends with a frame, and that line is left out then. Sentry and Jira are read over
HTTPS with the standard library: KI_SENTRY_URL + KI_SENTRY_TOKEN, KI_JIRA_URL + KI_JIRA_TOKEN. The id or
URL a caller gives is reduced to an issue id or key; the request always goes to the configured host. The
token reads every issue, so a caller limited to some projects gets an issue only when KI_TRIAGE_PROJECTS
maps its Sentry organization and project, or its Jira project, to one of the caller's projects.
"""
from __future__ import annotations

import base64
import contextvars
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

import triage_frames
import triage_map

NAME = "triage"
BSL = True                    # paid add-on: needs a license or a personal-use declaration (bin/license.py)
DESCRIPTION = "triage_error, triage_ticket: a stack trace or a ticket onto routes, controllers, tables, screens"
STATUS = "experimental"
WHY = ("200 of 200 stack traces made from indexed methods found the method; tickets are not measured with a "
       "score, and the matching of names changed in 0.23.1.")
INSTRUCTIONS = ("a stack trace, an error text or a Sentry issue -> triage_error; a ticket text or a Jira key "
                "-> triage_ticket; ")

FETCH_TIMEOUT = 15             # seconds for a whole fetch: connect, redirects and the body
FETCH_MAX = 5_000_000
COCHANGE_TIMEOUT = 5           # seconds the optional co-change section may take
LOOPBACK = ("localhost", "127.0.0.1", "::1")
SHOWN_FRAMES = 12
CONTEXT_CHARS = 160

# which content the tools answer for (bin/surface.py): errors and tickets mapped onto code
CONTENT = {"triage_error": (frozenset({"code"}), ""), "triage_ticket": (frozenset({"code"}), "")}

TOOLS = [
    {"name": "triage_error",
     "description": "Where an error happened, without reading the code: paste a stack trace, an error text "
                    "or a Sentry event (JSON), or give a Sentry issue id or URL. Answers with the methods "
                    "the frames ran in (file:line -> class/method of the indexed projects), the HTTP "
                    "routes and controllers that lead there, the frontend code that calls those routes, "
                    "the domain, files that change together with them and their owners when known. "
                    "Reads PHP, Python, JS/TS, Java/Kotlin, C#, Go, Rust and Ruby traces.",
     "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string", "description": "the stack trace, error text or Sentry event JSON"},
         "sentry": {"type": "string", "description": "instead of text: a Sentry issue id or issue URL "
                                                     "(needs KI_SENTRY_URL and KI_SENTRY_TOKEN on the server)"},
         "limit": {"type": "integer", "description": "routes and callers listed (default 8)"}}}},
    {"name": "triage_ticket",
     "description": "What a bug report or feature ticket likely touches: paste its text, or give a Jira "
                    "key. Answers with candidate endpoints, controllers, tables and frontend screens, "
                    "ranked, each with the words, paths or code names that matched. Works on English "
                    "words and code names; the ticket's own URLs and paths match routes directly.",
     "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string", "description": "the ticket's title and text"},
         "jira": {"type": "string", "description": "instead of text: a Jira issue key or URL, e.g. SHOP-123 "
                                                  "(needs KI_JIRA_URL and KI_JIRA_TOKEN on the server)"},
         "limit": {"type": "integer", "description": "candidates per list (default 8)"}}}},
]


# --- the caller's graph view ---------------------------------------------------------------------
FIELDS = ("id", "label", "type", "repo", "source_file", "source_location", "domain", "community",
          "community_name", "owner", "owners")
_VIEWS: OrderedDict = OrderedDict()
_FILE_GRAPH: dict = {}
_lock = threading.Lock()


def _main_graph(core) -> tuple[dict, tuple]:
    """The whole graph (Postgres: a light read of the published build, cached by build; files: graph.json
    cached by mtime) and a stamp that changes with it."""
    if core.pg_backend.on():
        nodes, edges = core.pg_backend._cached("triage_graph", core.pg_backend.graph_nodes_edges(FIELDS, None))
        return {"nodes": nodes, "links": edges}, ("pg", id(nodes))
    path = core.GRAPH
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        raise core.ToolError("triage: no graph yet (run ki update)") from None
    with _lock:
        hit = _FILE_GRAPH.get(path)
        if hit and hit[0] == mtime:
            return hit[1], (path, mtime)
        with open(path, encoding="utf-8") as f:
            g = json.load(f)
        if "links" not in g:
            g["links"] = g.get("edges", [])
        _FILE_GRAPH.clear()
        _FILE_GRAPH[path] = (mtime, g)
        return g, (path, mtime)


def _view(core, allowed) -> triage_map.View:
    """The caller's view of the graph: cut to its projects by the core's own filter (bin/access.py)."""
    g, stamp = _main_graph(core)
    full = core._full(allowed)
    key = (stamp, None if full else frozenset(allowed), core.access.contracts_open())
    with _lock:
        if key in _VIEWS:
            _VIEWS.move_to_end(key)
            return _VIEWS[key]
    view = triage_map.View(g if full else core.access.filter_graph(g, set(allowed)),
                           None if full else set(allowed))
    with _lock:
        _VIEWS[key] = view
        while len(_VIEWS) > 8:
            _VIEWS.popitem(last=False)
    return view


# --- bounded work --------------------------------------------------------------------------------
class _Deadline(Exception):
    """The work did not end within its time."""


class _Busy(Exception):
    """Every worker slot is taken by work that has not ended yet."""


class _WorkerExit(Exception):
    """The work raised SystemExit, KeyboardInterrupt or another BaseException: an ordinary failure here."""


_FETCH_SLOTS = threading.BoundedSemaphore(8)
_COCHANGE_SLOTS = threading.BoundedSemaphore(2)


def _bounded(fn, timeout: float, slots: threading.BoundedSemaphore):
    """fn() in a worker thread, with the caller's context; its result, or _Deadline when it runs longer than
    `timeout` seconds, or _Busy when every slot is taken. A worker that overruns keeps its slot until it ends,
    so stuck work cannot pile up threads. A worker's SystemExit (or other BaseException) comes back as
    _WorkerExit, an ordinary exception, so it cannot end the caller's request."""
    if not slots.acquire(blocking=False):
        raise _Busy()
    box: dict = {}
    ctx = contextvars.copy_context()

    def run():
        try:
            box["ok"] = ctx.run(fn)
        except BaseException as e:  # noqa: BLE001 — handed to the caller below
            box["err"] = e
        finally:
            slots.release()

    t = threading.Thread(target=run, name="ki-triage", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise _Deadline()
    if "err" in box:
        err = box["err"]
        if isinstance(err, Exception):
            raise err
        raise _WorkerExit(f"stopped with {type(err).__name__}") from err
    return box["ok"]


# --- Sentry and Jira -----------------------------------------------------------------------------
def _origin(url: str) -> tuple[str, str, int | None]:
    """(scheme, host, port) with the scheme's default port filled in."""
    p = urllib.parse.urlsplit(url)
    scheme = p.scheme.lower()
    try:
        port = p.port
    except ValueError:
        port = -1
    return scheme, (p.hostname or "").lower(), port or {"https": 443, "http": 80}.get(scheme)


class _SameHost(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to the same scheme, host and port: the token must not travel anywhere else,
    and not in plain text."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(newurl) != _origin(req.full_url):
            raise urllib.error.HTTPError(newurl, code, "redirect to another origin refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _not_found(what: str, host: str) -> str:
    return f"{what}: {host} answered HTTP 404 (no such issue)"


def _fetch_json(url: str, auth: str, what: str, core, none_on_404: bool = False, deadline: float | None = None):
    """GET a JSON answer within FETCH_TIMEOUT seconds in all: connection, redirects and body. With
    `deadline` (a time.monotonic() value), only the time left until it: several requests of one operation
    share one budget. With `none_on_404`, a 404 answer is None instead of an error."""
    req = urllib.request.Request(url, headers={"Authorization": auth, "Accept": "application/json",
                                               "User-Agent": "knowledge-index-triage"})
    host = urllib.parse.urlsplit(url).netloc
    if deadline is None:
        deadline = time.monotonic() + FETCH_TIMEOUT
    left = deadline - time.monotonic()
    late = core.ToolError(f"{what}: {host} did not answer within {FETCH_TIMEOUT} s")
    if left <= 0:
        raise late

    def get() -> bytes:
        with urllib.request.build_opener(_SameHost).open(req, timeout=left) as r:
            chunks, size = [], 0
            while size <= FETCH_MAX:
                if time.monotonic() > deadline:
                    raise _Deadline()
                chunk = r.read1(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            return b"".join(chunks)

    try:
        body = _bounded(get, left, _FETCH_SLOTS)
    except _Deadline:
        raise late from None
    except _Busy:
        raise core.ToolError(f"{what}: too many requests to {host} are still waiting; try again later") from None
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 404:
            if none_on_404:
                return None
            raise core.ToolError(_not_found(what, host)) from None
        hint = {401: " (check the token)", 403: " (the token may not read this)"}
        raise core.ToolError(f"{what}: {host} answered HTTP {e.code}{hint.get(e.code, '')}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        if time.monotonic() >= deadline:
            raise late from None
        reason = getattr(e, "reason", e)
        raise core.ToolError(f"{what}: cannot reach {host}: {reason}") from None
    if len(body) > FETCH_MAX:
        raise core.ToolError(f"{what}: the answer of {host} is larger than {FETCH_MAX // 1_000_000} MB")
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        raise core.ToolError(f"{what}: {host} did not answer with JSON") from None


def _config(name: str, core) -> tuple[str, str]:
    url = os.environ.get(f"KI_{name}_URL", "").strip().rstrip("/")
    token = os.environ.get(f"KI_{name}_TOKEN", "").strip()
    if not url or not token:
        raise core.ToolError(f"triage: set KI_{name}_URL and KI_{name}_TOKEN on the server to fetch from "
                             f"{name.title()}, or paste the text instead")
    p = urllib.parse.urlsplit(url)
    if not p.hostname or not (p.scheme == "https" or (p.scheme == "http" and p.hostname in LOOPBACK)):
        raise core.ToolError(f"triage: KI_{name}_URL must start with https:// (http:// only for a server on "
                             f"this machine: {', '.join(LOOPBACK)})")
    return url, token


def project_map(core) -> dict[tuple[str, str], set[str]]:
    """KI_TRIAGE_PROJECTS, e.g. `sentry:acme/shop-web=web,api; jira:SHOP=api` -> {("sentry", "acme/shop-web"):
    {"web", "api"}, ("jira", "SHOP"): {"api"}}: which KI projects hold the code of an upstream project. A Sentry
    project is named with its organization: one slug may exist in several organizations. A bare
    `sentry:<project>` means the organization KI_SENTRY_ORG."""
    out: dict[tuple[str, str], set[str]] = {}
    org = os.environ.get("KI_SENTRY_ORG", "").strip().lower()
    for part in re.split(r"[;\n]", os.environ.get("KI_TRIAGE_PROJECTS", "")):
        part = part.strip()
        if not part:
            continue
        left, eq, right = part.partition("=")
        kind, colon, name = left.partition(":")
        kind, name = kind.strip().lower(), name.strip()
        if not eq or not colon or kind not in ("sentry", "jira") or not name:
            raise core.ToolError(f"triage: KI_TRIAGE_PROJECTS: cannot read '{part[:80]}' (write "
                                 "sentry:<organization>/<project slug>=<KI projects>; "
                                 "jira:<project key>=<KI projects>)")
        if kind == "sentry":
            name = name.lower()
            if "/" not in name:
                if not org:
                    raise core.ToolError(f"triage: KI_TRIAGE_PROJECTS: '{part[:80]}' names no Sentry organization "
                                         "(write sentry:<organization>/<project slug>, or set KI_SENTRY_ORG)")
                name = f"{org}/{name}"
            o, _, prj = name.partition("/")
            if not o.strip() or not prj.strip() or "/" in prj:
                raise core.ToolError(f"triage: KI_TRIAGE_PROJECTS: cannot read '{part[:80]}' (write "
                                     "sentry:<organization>/<project slug>=<KI projects>)")
            name = f"{o.strip()}/{prj.strip()}"
        else:
            name = name.upper()
        out.setdefault((kind, name), set()).update(x.strip() for x in right.split(",") if x.strip())
    return out


def _may_fetch(kind: str, allowed, core) -> None:
    """Before any request: a caller limited to some projects fetches only when the map names projects of
    this kind. The server's token reads every issue; pasted text is open to everyone."""
    if core._full(allowed):
        return
    if not any(k == kind for k, _ in project_map(core)):
        raise core.ToolError(f"triage: fetching from {kind.title()} is open to callers who see every project, "
                             f"unless KI_TRIAGE_PROJECTS maps {kind.title()} projects to KI projects on the "
                             "server; paste the text instead")


def _authorize(kind: str, upstream, allowed, core, what: str, url: str):
    """The projects an issue of upstream project `upstream` may be mapped onto: the caller's own for a
    caller who sees every project, else the mapped projects the caller may see. An issue of a project that
    maps to none of them gets the answer of an issue that does not exist."""
    if core._full(allowed):
        return allowed
    name = str(upstream or "").strip()
    mapped = project_map(core).get((kind, name.upper() if kind == "jira" else name.lower()), set()) \
        if name.strip("/") else set()
    ok = mapped & set(allowed or ())
    if not ok:
        raise core.ToolError(_not_found(what, urllib.parse.urlsplit(url).netloc))
    return ok


def sentry_issue_id(value: str) -> str | None:
    """'4567', 'https://sentry.io/organizations/acme/issues/4567/?project=1', 'https://acme.sentry.io/issues/4567/'."""
    v = str(value or "").strip()
    if v.isdigit():
        return v
    m = re.search(r"/issues/(\d+)(?:/|$|\?)", v)
    return m.group(1) if m else None


def _sentry_org_of(meta) -> str:
    """The organization slug an issue answer names, if it names one."""
    if not isinstance(meta, dict):
        return ""
    for holder in (meta, meta.get("project") if isinstance(meta.get("project"), dict) else {}):
        o = holder.get("organization")
        if isinstance(o, dict) and o.get("slug"):
            return str(o["slug"]).strip().lower()
    return ""


def fetch_sentry(value: str, allowed, core) -> tuple[dict, object]:
    """-> (the latest event of the issue, the projects its frames may be mapped onto)."""
    url, token = _config("SENTRY", core)
    issue = sentry_issue_id(value)
    if not issue:
        raise core.ToolError("triage_error: 'sentry' must be an issue id (digits) or an issue URL with /issues/<id>/")
    _may_fetch("sentry", allowed, core)
    base = re.sub(r"/api/0$", "", url)
    deadline = time.monotonic() + FETCH_TIMEOUT      # one budget for every request of this lookup
    scope = allowed
    if not core._full(allowed):
        # Ask Sentry for the issue inside each organization that maps to one of the caller's projects: an
        # organization-scoped request answers 404 for an issue of another organization. The answer's own
        # organization, when it names one, must agree too.
        mine = set(allowed or ())
        orgs = sorted({name.split("/", 1)[0] for (kind, name), ki in project_map(core).items()
                       if kind == "sentry" and ki & mine})
        upstream = None
        for org in orgs:
            meta = _fetch_json(f"{base}/api/0/organizations/{urllib.parse.quote(org, safe='')}/issues/{issue}/",
                               f"Bearer {token}", "Sentry", core, none_on_404=True, deadline=deadline)
            if not isinstance(meta, dict):
                continue
            said = _sentry_org_of(meta)
            if said and said != org:
                continue
            project = meta.get("project") if isinstance(meta.get("project"), dict) else {}
            slug = str(project.get("slug") or "").strip().lower()
            if slug:
                upstream = f"{org}/{slug}"
                break
        scope = _authorize("sentry", upstream, allowed, core, "Sentry", base)
    return _fetch_json(f"{base}/api/0/issues/{issue}/events/latest/", f"Bearer {token}", "Sentry", core,
                       deadline=deadline), scope


def jira_key(value: str) -> str | None:
    m = re.search(r"\b([A-Z][A-Z0-9_]{0,30}-\d{1,9})\b", str(value or ""))
    return m.group(1) if m else None


def _adf_text(node) -> str:
    """Jira's document format (API v3) -> plain text; a v2 description is already a string."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if node.get("type") == "text":
            return str(node.get("text") or "")
        sep = "\n" if node.get("type") in ("paragraph", "heading", "listItem", "codeBlock") else " "
        return sep.join(_adf_text(c) for c in node.get("content") or [])
    if isinstance(node, list):
        return " ".join(_adf_text(c) for c in node)
    return ""


def fetch_jira(value: str, allowed, core) -> tuple[str, object]:
    """-> (the issue as text, the projects it may be ranked against)."""
    url, token = _config("JIRA", core)
    key = jira_key(value)
    if not key:
        raise core.ToolError("triage_ticket: 'jira' must hold an issue key such as SHOP-123")
    _may_fetch("jira", allowed, core)
    # Jira Cloud: "email:api-token" (basic auth); Jira Data Center / Server: a personal access token
    auth = ("Basic " + base64.b64encode(token.encode()).decode()) if ":" in token else f"Bearer {token}"
    data = _fetch_json(f"{url}/rest/api/2/issue/{urllib.parse.quote(key)}?fields=summary,description,"
                       "components,labels,project", auth, "Jira", core)
    data = data if isinstance(data, dict) else {}
    fields = data.get("fields") or {}
    project = fields.get("project") if isinstance(fields.get("project"), dict) else {}
    # the project the issue is in now (a moved issue keeps its old key as an alias)
    upstream = project.get("key") or str(data.get("key") or "").split("-", 1)[0]
    scope = _authorize("jira", upstream, allowed, core, "Jira", url)
    parts = [str(fields.get("summary") or ""), _adf_text(fields.get("description") or "")]
    comps = [str(c.get("name")) for c in fields.get("components") or [] if isinstance(c, dict)]
    if comps:
        parts.append("Components: " + ", ".join(comps))
    if fields.get("labels"):
        parts.append("Labels: " + ", ".join(map(str, fields["labels"])))
    return f"{key}: " + "\n".join(p for p in parts if p), scope


# --- owners --------------------------------------------------------------------------------------
# GitHub's order: .github/, the root, docs/ (the first file found is used); then GitLab's .gitlab/
CODEOWNERS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS", ".gitlab/CODEOWNERS")


def _glob_re(pattern: str) -> re.Pattern:
    """A CODEOWNERS pattern (gitignore rules, simplified) -> a regex over a repository-relative path."""
    p = pattern.strip()
    anchored = p.startswith("/") or "/" in p.rstrip("/")
    p = p.strip("/")
    rx = ""
    i = 0
    while i < len(p):
        if p.startswith("**/", i):
            rx += "(?:.*/)?"         # any folders, none included: **/*.py matches app.py
            i += 3
        elif p.startswith("**", i):
            rx += ".*"
            i += 2
        elif p[i] == "*":
            rx += "[^/]*"
            i += 1
        elif p[i] == "?":
            rx += "[^/]"
            i += 1
        else:
            rx += re.escape(p[i])
            i += 1
    return re.compile(("^" if anchored else "^(?:.*/)?") + rx + "(?:/.*)?$")


def owners_of(root: str, rel: str) -> list[str]:
    """Owners of a repository-relative path from the CODEOWNERS file of `root`; the last rule that
    matches wins, as on GitHub and GitLab."""
    for name in CODEOWNERS:
        try:
            with open(os.path.join(root, name), encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        found: list[str] = []
        for line in lines:
            line = line.split("#", 1)[0].strip()
            if not line or line.startswith("["):
                continue
            pattern, *who = line.split()
            if _glob_re(pattern).match(rel):
                found = who
        return found
    return []


def _owners(core, view, nid: str) -> tuple[str, list[str]] | None:
    """(where the owners come from, owners) of a node: an `owner(s)` attribute of the graph node, else
    the CODEOWNERS of its repository when the code is on this machine."""
    n = view.nodes[nid]
    own = n.get("owners") or n.get("owner")
    if own:
        return "graph", [own] if isinstance(own, str) else [str(x) for x in own]
    sf, repo = str(n.get("source_file") or ""), n.get("repo")
    if not sf or not repo:
        return None
    try:
        roots = core.code_roots([repo]).get(repo, [])
    except Exception:  # noqa: BLE001 — owners are a hint, never a reason to fail the answer
        return None
    for base, folder in roots:
        if base is None:
            full = os.path.join(folder, sf)
        elif sf.startswith(base + "/"):
            full = os.path.join(folder, sf[len(base) + 1:])
        else:
            full = os.path.join(folder, sf)
        d = os.path.dirname(full)
        for _ in range(8):
            if any(os.path.isfile(os.path.join(d, c)) for c in CODEOWNERS):
                who = owners_of(d, os.path.relpath(full, d).replace(os.sep, "/"))
                return ("CODEOWNERS", who) if who else None
            if os.path.isdir(os.path.join(d, ".git")) or os.path.dirname(d) == d:
                break
            d = os.path.dirname(d)
    return None


# --- triage_error --------------------------------------------------------------------------------
def _frame_text(f: dict) -> str:
    where = f"{f.get('file') or '?'}" + (f":{f['line']}" if f.get("line") else "")
    who = ".".join(x for x in (f.get("cls"), f.get("func")) if x)
    return f"{where}" + (f" {who}" if who and not f.get("callee") else "") + \
        (f" (calls {who})" if who and f.get("callee") else "")


def triage_error(args: dict, allowed, core) -> str:
    import code_guard
    limit = max(1, min(int(args.get("limit") or 8), 50))
    if args.get("sentry"):
        event, allowed = fetch_sentry(str(args["sentry"]), allowed, core)
        frames, error = triage_frames.parse_event(event if isinstance(event, dict) else {})
        origin = f"Sentry issue {sentry_issue_id(str(args['sentry']))}"
    elif args.get("text"):
        frames, error = triage_frames.parse(str(args["text"]))
        origin = ""
    else:
        raise core.ToolError("triage_error: pass 'text' (a stack trace or error text) or 'sentry' (an issue id or URL)")
    if not frames:
        return ((f"Error: {error}\n" if error else "") +
                "(no stack frames found in the text: paste the whole trace, with its file:line lines)")
    view = _view(core, allowed)
    show_source = code_guard.source_allowed()
    mapped: list[tuple[dict, dict]] = []
    missing: list[dict] = []
    libs = 0
    for f in frames:
        if not f.get("in_app"):
            libs += 1
            continue
        m = triage_map.map_frame(view, f)
        if m:
            if not mapped or mapped[-1][1]["node"] != m["node"]:
                mapped.append((f, m))
        else:
            missing.append(f)
    head = [f"Error: {error}" if error else "Error: (no error line found)"]
    if origin:
        head.append(f"From: {origin}")
    head.append(f"Frames: {len(frames)} ({len(mapped)} mapped to the graph, {len(missing)} of your code not "
                f"in the index, {libs} of libraries or the runtime)")
    out = ["\n".join(head)]
    if not mapped:
        out.append("No frame points into the indexed projects you can see. Check that the service is indexed, "
                   "or search the error text: search q=\"<the message>\".")
        if missing:
            out.append("Frames of your code not found:\n" + "\n".join(f"- {_frame_text(f)}" for f in missing[:SHOWN_FRAMES]))
        return "\n\n".join(out)
    lines = ["## Where it ran (innermost first; the first line is where it failed)"]
    printed: dict[str, int] = {}
    for i, (f, m) in enumerate(mapped[:SHOWN_FRAMES], 1):
        nid = m["node"]
        dom = view.domain(nid)
        lines.append(f"{i}. {view.name(nid)}  {view.where(nid)}  <- {_frame_text(f)}  [{m['how']}]"
                     + (f"\n   domain: {', '.join(dom)}" if dom else "")
                     + (f"\n   also possible: {', '.join(view.name(x) for x in m['also'][:3])}" if m["also"] else ""))
        if show_source and f.get("context"):
            lines.append(f"   source (from Sentry): {str(f['context']).strip()[:CONTEXT_CHARS]}")
            printed[str(f.get("file"))] = printed.get(str(f.get("file")), 0) + 1
    if len(mapped) > SHOWN_FRAMES:
        lines.append(f"... +{len(mapped) - SHOWN_FRAMES} more mapped frames")
    if missing:
        lines.append("Not in the index: " + "; ".join(_frame_text(f) for f in missing[:5])
                     + (f" (+{len(missing) - 5})" if len(missing) > 5 else ""))
    out.append("\n".join(lines))
    code_guard.charge(printed)

    seeds = [m["node"] for _, m in mapped]
    routes = core._visible_routes(allowed)
    hits = triage_map.routes_to(view, routes, seeds)
    if hits:
        rl = [f"## HTTP routes that lead there ({len(hits)})"]
        for h in hits[:limit]:
            r = h["route"]
            chain = " -> ".join(view.name(x).split(":", 1)[-1] for x in h["chain"])
            callers = r.get("callers") or []
            who = "; ".join(f"{c.get('repo')} {c.get('at')}" for c in callers[:6]) or "no frontend call site found"
            more = f" (+{len(callers) - 6})" if len(callers) > 6 else ""
            rl.append(f"- {r.get('method')} /{r.get('uri')}  -> {str(r.get('action', '')).rsplit(chr(92), 1)[-1]}"
                      f"  ({'the handler itself' if h['steps'] == 0 else chain})\n  called from: {who}{more}")
        if len(hits) > limit:
            rl.append(f"- ... +{len(hits) - limit} more")
        out.append("\n".join(rl))
    else:
        out.append("## HTTP routes that lead there\n(none found within "
                   f"{triage_map.DEPTH} caller steps: a job, a command, a listener, or a route the index has no row for)")
    fronts = triage_map.callers_in_graph(view, seeds)
    listed = {f"{c.get('repo')} {str(c.get('at', '')).split(':L', 1)[0]}" for h in hits for c in h["route"].get("callers") or []}
    extra = [(s, v, u) for s, v, u in fronts
             if f"{view.nodes[s].get('repo')} {view.nodes[s].get('source_file')}" not in listed]
    if extra:
        out.append("## Frontend code calling into this (graph edges)\n" + "\n".join(
            f"- {view.name(s)}  {view.where(s)}  {v} /{u}".rstrip() for s, v, u in extra[:limit]))

    top = mapped[0][1]["node"]
    cc = getattr(core, "PLUGIN_TOOLS", {}).get("co_change")
    if cc is not None and view.nodes[top].get("source_file"):
        cc_args = {"file": view.nodes[top]["source_file"], "project": view.nodes[top].get("repo") or "", "limit": 6}
        try:
            got = str(_bounded(lambda: cc.call("co_change", cc_args, allowed, core), COCHANGE_TIMEOUT, _COCHANGE_SLOTS))
            out.append("## Changes together with " + view.nodes[top]["source_file"] + " (co-change)\n"
                       + "\n".join(got.splitlines()[:8]))
        except (_Deadline, _Busy):
            pass                     # an extra that is slow or busy is left out, the answer is not held
        except Exception as e:  # noqa: BLE001 — another add-on's answer is an extra, not a must
            out.append(f"## Changes together (co-change)\n({str(e)[:200]})")
    owners = []
    for nid in dict.fromkeys(m["node"] for _, m in mapped[:4]):
        o = _owners(core, view, nid)
        if o:
            owners.append(f"- {view.nodes[nid].get('source_file')}: {', '.join(o[1])}  ({o[0]})")
    if owners:
        out.append("## Who to ask\n" + "\n".join(dict.fromkeys(owners)))
    nxt = [f'graph_explain symbol="{view.name(top)}"', f'graph_affected symbol="{view.name(top)}"']
    out.append("Next: " + "; ".join(nxt))
    return "\n\n".join(out)


# --- triage_ticket -------------------------------------------------------------------------------
def triage_ticket(args: dict, allowed, core) -> str:
    limit = max(1, min(int(args.get("limit") or 8), 50))
    if args.get("jira"):
        text, allowed = fetch_jira(str(args["jira"]), allowed, core)
    elif args.get("text"):
        text = str(args["text"])[:200_000]
    else:
        raise core.ToolError("triage_ticket: pass 'text' (the ticket) or 'jira' (an issue key)")
    view = _view(core, allowed)
    routes = core._visible_routes(allowed)
    got = triage_map.rank_ticket(view, routes, text, limit)
    out = []
    if args.get("jira"):
        out.append(f"Ticket: {text.splitlines()[0][:200]}")
    terms = ", ".join(got["terms"][:15]) or "(none)"
    out.append(f"Words used: {terms}"
               + (f"\nCode names: {', '.join(got['idents'][:15])}" if got["idents"] else "")
               + (f"\nPaths: {', '.join('/' + p for _, p in got['paths'][:10])}" if got["paths"] else ""))
    if got["endpoints"]:
        out.append("## Endpoints\n" + "\n".join(
            f"{i}. {e['route'].get('method')} /{e['route'].get('uri')}  -> "
            f"{str(e['route'].get('action', '')).rsplit(chr(92), 1)[-1]}  [{e['route'].get('project')}]  "
            f"score {e['score']}: {'; '.join(e['why'])}" for i, e in enumerate(got["endpoints"], 1)))
    if got["controllers"]:
        out.append("## Controllers\n" + "\n".join(
            f"{i}. {c['project']}:{c['name']}  score {c['score']}: {'; '.join(dict.fromkeys(c['why']))[:300]}"
            for i, c in enumerate(got["controllers"], 1)))
    if got["tables"]:
        out.append("## Tables\n" + "\n".join(
            f"{i}. {t['name']}  score {t['score']}: {'; '.join(t['why'])}" for i, t in enumerate(got["tables"], 1)))
    if got["screens"]:
        out.append("## Frontend screens\n" + "\n".join(
            f"{i}. {s['name']}  score {s['score']}: {'; '.join(dict.fromkeys(s['why']))[:300]}"
            for i, s in enumerate(got["screens"], 1)))
    if got["named"]:
        out.append("## Code the ticket names\n" + "\n".join(
            f"- {view.name(n)}  {view.where(n)}" for n in got["named"]))
    if len(out) == 1:
        out.append("(nothing in your projects matches the ticket's words. The ranking reads English words, "
                   "code names and URL paths; try search q=\"<the ticket's main words>\")")
    else:
        out.append("Scores add up the matched words, rarer words counting more; a path or a code name from "
                   "the ticket counts most. Check the top candidates with graph_explain or contracts_search.")
    return "\n\n".join(out)


def call(name, args, allowed, core) -> str:
    if name == "triage_error":
        return triage_error(args, allowed, core)
    if name == "triage_ticket":
        return triage_ticket(args, allowed, core)
    raise core.ToolError(f"unknown tool: {name}")
