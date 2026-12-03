"""JavaScript / TypeScript knowledge: how a frontend calls a backend, and what is not our source.

The one thing an AST cannot see on this side of a codebase is the *call site*: `api.post('/v1/x')` is,
semantically, an edge to a controller in another repository. Recognising it means knowing the shapes
real clients take — a dotted client, an options object, a bare `fetch` on a base-URL template — which
is library knowledge, not syntax, so it lives here.

Like `php_laravel`, this is patterns and pure functions; `link_http.py` owns the pipeline. The route
matching itself deliberately stays there: a Laravel route table meeting a JS call site is a join
between two languages and belongs to neither plugin.
"""
from __future__ import annotations

import re

from . import FRONTEND, Language, ScipIndexer

NAME = "js_ts"
EXTENSIONS = FRONTEND
COMMENT_PREFIXES = ("//", "/*", "*")
#: scip-typescript (npm @sourcegraph/scip-typescript) reads tsconfig.json and the types in node_modules/;
#: the code filter leaves both out of the copy, so they are linked in. A tsconfig.json in a code folder
#: makes that folder a project argument; with none anywhere the tool infers one.
SCIP = ScipIndexer(("scip-typescript", "index", "--no-progress-bar"), env="KI_SCIP_TYPESCRIPT", store="typescript",
                   link=("package.json", "tsconfig*.json", "jsconfig.json", "node_modules"),
                   projects="tsconfig.json", fallback=("--infer-tsconfig",))
LANGUAGES = (
    Language("JavaScript/TypeScript", (".js", ".ts", ".tsx"), COMMENT_PREFIXES, "frontend", ("ast", "calls"), SCIP),
    Language("Vue", (".vue",), COMMENT_PREFIXES + ("<!--",), "frontend", ("ast", "calls")),
)
CONTRIBUTES = {
    "relations": ["http_request"],
    "patterns": ["api.<verb>() clients", "axios/$http/http.<verb>() with a path",
                 "fetch/ofetch wrappers", "method: in an options object"],
}

#: Single-file components are templates, not classes — a distinct node type in the graph.
TEMPLATES = (".vue",)
#: Labels that name a script file rather than a symbol.
SCRIPTS = (".js", ".ts")
#: Dependencies and build output: present in a checkout, never our code, and slow to walk.
SKIP_DIRS = frozenset({"node_modules", ".next", ".nuxt", "dist", "build", "vendor"})

VERBS = ("get", "post", "put", "patch", "delete")
#: Dotted client: `api.post('/v1/x')` — the verb is the method name.
CALL_RE = re.compile(r"\bapi\.(" + "|".join(VERBS) + r")\(\s*[`'\"]([^`'\"]+)", re.IGNORECASE)
#: A common HTTP client object: `axios.get('/x')`, `this.$http.post(`/x/${id}`)`, `http.get('x/y')`,
#: `this.$axios.$get('/x')`. These names also carry calls that are not to our API, so the first
#: argument must look like a path: it has a `/` after any leading `${base}`, and no scheme.
CLIENTS = ("axios", "$axios", "http", "$http", "httpClient", "apiClient")
_CLIENT = r"(?<![\w$])(?:" + "|".join(re.escape(c) for c in CLIENTS) + r")\.\$?(" + "|".join(VERBS) + r")"
CLIENT_RE = re.compile(_CLIENT + r"(?:<.*?>)?\(\s*[`'\"]([^`'\"]+)")
CLIENT_OPEN_RE = re.compile(_CLIENT + r"(?:<.*?>)?\(\s*$")
#: Options-object style, where the verb lives in an options object (GET when absent). Covers the
#: ofetch/fetch wrappers in use across frameworks:
#:   $api('v2/objects', {method:'POST'})        (Nuxt/ofetch)
#:   apiFetch('/auth/x', {method:'DELETE'})     (Next/React wrapper, incl. apiUpload/apiDownload)
#:   fetch(`${API_BASE}/categories`, {…})       (raw fetch to a base-URL template literal)
#: A TypeScript type argument may sit between the name and the call: $api<Page<Item>>('v2/items').
WRAPPER_RE = re.compile(
    r"(?<![\w.])(\$api|apiFetch|apiUpload|apiDownload|fetch)(?:<.*?>)?\(\s*[`'\"]([^`'\"]+)")
#: The same two shapes with the URL on the next line, as Prettier writes a long call:
#:   const data = await apiFetch<ReservationActionResponse>(
#:     `/auth/reservations/${id}/dispute`,
WRAPPER_OPEN_RE = re.compile(r"(?<![\w.])(\$api|apiFetch|apiUpload|apiDownload|fetch)(?:<.*?>)?\(\s*$")
CALL_OPEN_RE = re.compile(r"\bapi\.(" + "|".join(VERBS) + r")(?:<.*?>)?\(\s*$", re.IGNORECASE)
URL_ARG_RE = re.compile(r"^\s*[`'\"]([^`'\"]+)[`'\"]")
METHOD_RE = re.compile(r"\bmethod\s*:\s*['\"](" + "|".join(VERBS) + r")['\"]", re.IGNORECASE)
#: A versioned API path handed to any other function — a list or export composable, a store helper:
#:   usePaginatedList(() => `v2/customers/${id}/drivers`, {…})     exportTable(`v2/…/export`, {…})
#: The path may start the next line after `name(`. Only `v<digits>/…` counts: a bare string is too
#: often not a URL. The verb comes from a nearby `method:`, else GET.
VERSIONED_RE = re.compile(r"(?<![\w.$<])([A-Za-z_]\w*)(?:<.*?>)?\(\s*(?:\(\)\s*=>\s*)?[`'\"](/?(?:api/)?v\d+/[^`'\"]*)")
OPEN_CALL_RE = re.compile(r"(?<![\w.$<])([A-Za-z_]\w*)(?:<.*?>)?\(\s*$")
NEXT_ARG_RE = re.compile(r"^\s*(?:\(\)\s*=>\s*)?[`'\"](/?(?:api/)?v\d+/[^`'\"]*)")
#: A function named after its verb: `GET(`${appSubUrl}/x`)`, `POST(url, {data})` (Gitea's modules/fetch).
#: Upper case only: `get('x')` is too often a map or a store.
VERB_FN_RE = re.compile(r"(?<![\w.$])(GET|POST|PUT|PATCH|DELETE)(?:<.*?>)?\(\s*[`'\"]([^`'\"]+)")
#: A client that takes one options object with the URL inside: `channel.post({url: "/json/x", …})`
#: (Zulip), `$.ajax({type: "POST", url: "/x"})`. The verb is the method name (`del` is delete), else the
#: `type:` or `method:` of the object; the URL may sit a few lines down, as Prettier writes it.
OBJ_CALL_RE = re.compile(r"(?<![\w$])(?:[\w$]+\.)?(get|post|put|patch|del|delete|ajax)\(\s*\{")
OBJ_URL_RE = re.compile(r"\burl\s*:\s*[`'\"]([^`'\"]+)")
OBJ_TYPE_RE = re.compile(r"\b(?:type|method)\s*:\s*['\"](" + "|".join(VERBS) + r")['\"]", re.IGNORECASE)
OBJ_WINDOW = 4             # lines after `x.post({` to look for its `url:`
#: A verb enum member right before the path: `this.#wrapper(HttpType.Post, "/post", form)` (lemmy-js-client).
VERB_ARG_RE = re.compile(r"\b[A-Za-z_]\w*\.(Get|Post|Put|Patch|Delete|GET|POST|PUT|PATCH|DELETE)\s*,\s*[`'\"](/[^`'\"]*)")
#: A client generated from the API's OpenAPI spec: `getItemsApi(api).getItems({...})` (@jellyfin/sdk and
#: other openapi-generator clients). The method is the operation id, which names the server's handler; the
#: call is yielded as `op:<operation>@<tag>` and bin/link_http.py looks the handler up by that name.
VERB_ARG_OPEN_RE = re.compile(r"\b[A-Za-z_]\w*\.(Get|Post|Put|Patch|Delete|GET|POST|PUT|PATCH|DELETE)\s*,\s*$")
SDK_RE = re.compile(r"\bget([A-Z]\w*)Api\(\s*[\w.]*\s*\)\s*\.\s*([a-z]\w*)\s*\(")
OP_PREFIX = "op:"
#: Names the patterns above already cover, and language words that take a string.
NOT_A_CLIENT = frozenset({"api", "apiFetch", "apiUpload", "apiDownload", "fetch", "if", "for",
                          "while", "switch", "return", "t", "$t", "i18n", "console", "require",
                          "import", "includes", "startsWith", "endsWith", "indexOf", "replace",
                          "split", "match", "test", "log", "warn", "error", "info", "debug"})
METHOD_WINDOW = 3          # lines after the call to look for `method:`


def _looks_like_path(raw: str) -> bool:
    """A client argument that names an API path, not a key or an outside URL."""
    if "://" in raw or any(c.isspace() for c in raw):
        return False
    return "/" in re.sub(r"^\$\{[^}]*\}", "", raw)    # `${API}/x` and `x/y` yes; `${url}`, `key` no


def iter_calls(lines: list[str]):
    """Yield (line number, verb, raw path) for every recognised API call site."""
    taken: dict[int, set[str]] = {}
    for i, verb, raw in _calls(lines):
        taken.setdefault(i, set()).add(raw)
        yield i, verb, raw
    for i, line in enumerate(lines, 1):
        for raw, end in _loose(line):
            # a call pattern took it already (on this line, or the URL opened its call one line up)
            if any(raw == r or r.startswith(raw) for r in taken.get(i, set()) | taken.get(i - 1, set())):
                continue
            yield i, _verb_before(line[:end - len(raw) - 1]) or _verb(line[end:], lines, i), raw


def _calls(lines: list[str]):
    for i, line in enumerate(lines, 1):
        for verb, raw in CALL_RE.findall(line):
            yield i, verb.lower(), raw
        for verb, raw in CLIENT_RE.findall(line):
            if _looks_like_path(raw):
                yield i, verb.lower(), raw
        for verb, raw in VERB_FN_RE.findall(line):
            if _looks_like_path(raw):
                yield i, verb.lower(), raw
        for verb, raw in VERB_ARG_RE.findall(line):
            yield i, verb.lower(), raw
        opened_verb = VERB_ARG_OPEN_RE.search(line)
        if opened_verb and i < len(lines):          # the path on the next line, as Prettier writes it
            nxt_path = URL_ARG_RE.match(lines[i])
            if nxt_path and nxt_path.group(1).startswith("/"):
                yield i + 1, opened_verb.group(1).lower(), nxt_path.group(1)
        for tag, op in SDK_RE.findall(line):
            yield i, "*", f"{OP_PREFIX}{op}@{tag}"
        for match in OBJ_CALL_RE.finditer(line):
            yield from _object_call(match, lines, i)
        for match in WRAPPER_RE.finditer(line):
            name, raw = match.group(1), match.group(2)
            # A bare `fetch()` counts only when the URL is a base-URL template (`${…}/…`);
            # `fetch('/static/x')` or `fetch(url)` is not a backend API call.
            if name == "fetch" and not raw.startswith("${"):
                continue
            yield i, _verb(line[match.end():], lines, i), raw
        if i < len(lines):
            nxt = URL_ARG_RE.match(lines[i])
            opened = WRAPPER_OPEN_RE.search(line) if nxt else None
            dotted = (CALL_OPEN_RE.search(line) or CLIENT_OPEN_RE.search(line)) if nxt else None
            if dotted and (dotted.re is CALL_OPEN_RE or _looks_like_path(nxt.group(1))):
                yield i, dotted.group(1).lower(), nxt.group(1)
            elif opened and not (opened.group(1) == "fetch" and not nxt.group(1).startswith("${")):
                yield i, _verb(lines[i][nxt.end():], lines, i + 1), nxt.group(1)
        for name, raw, end in _versioned(line, lines, i):
            if name not in NOT_A_CLIENT:
                start = line.find(raw)
                before = " ".join(lines[max(0, i - 3):i - 1] + [line[:max(0, start - 1)]])   # the verb may sit a line up
                yield i, _verb_before(before) or _verb(line[end:], lines, i), raw


def _object_call(match, lines: list[str], i: int):
    """(url line, verb, path) of `x.post({url: "/x"})`: the `url:` on the call's line or the next few,
    before the object closes or another call starts."""
    name = match.group(1).lower()
    rest = lines[i - 1][match.end():]
    window = [(i, rest)] + [(i + k, lines[i - 1 + k]) for k in range(1, OBJ_WINDOW + 1) if i - 1 + k < len(lines)]
    text = ""
    for n, part in window:
        if n > i and OBJ_CALL_RE.search(part):
            break
        text += part + "\n"
        u = OBJ_URL_RE.search(part)
        if u:
            raw = u.group(1)
            if not _looks_like_path(raw):
                return
            if name == "ajax":
                t = OBJ_TYPE_RE.search("\n".join(p for _, p in window))
                verb = t.group(1).lower() if t else "get"
            else:
                verb = "delete" if name == "del" else name
            yield n, verb, raw
            return
        if "})" in part:
            return


#: A versioned API path in any string or template literal: kept in a variable first
#: (`const url = edit ? `v2/customers/${id}` : `v2/customers``), returned by an arrow
#: (`const url = id => `v2/x/${id}``), handed to a component (`:endpoint="() => `v2/x`"`), or one side
#: of a `? :` inside the call. Only `v<digits>/…` counts, and bin/link_http.py links it only when it
#: matches a real route, so a path that is not called (a comment, a log line) rarely becomes an edge.
LOOSE_RE = re.compile(r"[`'\"](/?(?:api/)?v\d+/[^`'\"\s]*)")


def _loose(line: str):
    """(path, end offset) of each versioned path literal on the line, the ones a call pattern above
    already took included (link_http keeps one edge per call site, route and path)."""
    if line.lstrip().startswith(("//", "*", "#")):
        return
    for m in LOOSE_RE.finditer(line):
        before = re.search(r"([\w$.]+)\(\s*$", line[:m.start()])
        if before and any(x in NOT_A_CLIENT for x in before.group(1).split(".")):
            continue                     # t('v2/key'), console.log('v2/x'), s.includes('v1/y')
        if line[m.end():m.end() + 2].startswith(("'.", '".', "`.")):
            continue                     # 'v1/x'.startsWith(y): a string compared, not called
        raw = m.group(1)
        cut = raw.rfind("${")
        if cut >= 0 and "}" not in raw[cut:]:   # a nested template cut the literal: `…/addresses${id ? …`
            raw = raw[:cut]
        yield raw, m.end()


def _verb(rest: str, lines: list[str], i: int) -> str:
    """The `method:` of this call: on the rest of its line or the next few, but never past the
    start of the next call (a `method: 'POST'` two lines down may belong to it)."""
    window = [rest]
    for nxt in lines[i:i + METHOD_WINDOW]:
        if CALL_RE.search(nxt) or CLIENT_RE.search(nxt) or WRAPPER_RE.search(nxt) or VERSIONED_RE.search(nxt):
            break
        window.append(nxt)
    m = METHOD_RE.search("\n".join(window))
    return m.group(1).lower() if m else "get"


#: The verb written before the path on its line: `request('POST', endpoint('/api/v1/emails'))`.
VERB_BEFORE_RE = re.compile(r"[`'\"](" + "|".join(VERBS) + r")[`'\"]\s*,[^,'\"`]*$", re.IGNORECASE)


def _verb_before(prefix: str) -> str | None:
    m = VERB_BEFORE_RE.search(prefix)
    return m.group(1).lower() if m else None


def _versioned(line: str, lines: list[str], i: int):
    """(function name, path, end offset in `line`) for a versioned path passed to a function."""
    for m in VERSIONED_RE.finditer(line):
        yield m.group(1), m.group(2), m.end()
    opened = OPEN_CALL_RE.search(line)
    if opened and i < len(lines):
        nxt = NEXT_ARG_RE.match(lines[i])
        if nxt:
            yield opened.group(1), nxt.group(1), len(line)


def prune(dirs: list[str]) -> list[str]:
    """In-place-friendly filter for `os.walk`'s dirs list: drop dependencies and build output."""
    return [d for d in dirs if d not in SKIP_DIRS]
