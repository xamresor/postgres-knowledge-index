#!/usr/bin/env python3
"""External add-ons (plugins): tools that live outside this repository, under their own licence.

The core ships its own add-ons (bin/addons.py). A plugin is a folder with a `plugin.py`, installed
with `ki addon install <path to the folder>` (a link under `<data>/plugins/<name>`) and switched on
like any add-on. The core only loads it; what the plugin's code may be used for is its own licence's
business, which is why paid add-ons can live in a private repository next to this AGPL core.

A `plugin.py` defines:

  NAME = "co-change"                        # the add-on name (ki addon list/remove)
  DESCRIPTION = "…"                         # one line for `ki addon list`
  STATUS = "experimental"                   # or "stable": how far it is proven (the criteria: bin/tuning.py), and
  WHY = "…"                                 # the fact behind it, one line. Both plain strings: they are read from
                                            # the source, without loading the plugin
  SWITCH = {"tool": "setting"}              # tools that a setting of bin/tuning.py (onoff) switches: off, the tool
                                            # is not offered and a call names the setting
  TOOLS = [{"name": …, "description": …, "inputSchema": {…}}]   # MCP tool schemas, as in ki_core
  def call(name, args, allowed, core) -> str     # answer one of its tools; `core` is ki_core
  LONG = ("tool",)                          # tools whose call can take minutes: ki-mcp answers other calls
                                            # meanwhile; the tool says how far it is with core.tell_progress(text),
                                            # which gives False when the client has left
  TASKS = ("tool",)                         # those of them that can answer with an MCP task (bin/mcp_tasks.py).
                                            # In such a call core.task_call() is not None. When the work goes on
                                            # after the answer, the tool stores `key`, `who` and `args` of that
                                            # object with the work and sets `made`. With `record` set, the call
                                            # reads the result of finished work: answer from it, start nothing
  def task(key, core, cancel=False) -> dict | None   # the state of such work, None = no such key: status
                                            # ("working" | "completed" | "cancelled"), message, created, updated
                                            # (datetimes), who, projects (all it works on), tool, args, record.
                                            # The core checks the caller. cancel: ask the work to stop first
  def build(core) -> None                        # optional: run at the end of `ki update`
  BSL = True                                # a paid add-on (addons/): needs a license or a personal-use
                                            # declaration to be switched on and to load (bin/license.py)

Hooks a plugin may fill (all optional; the core calls only the plugins that are installed, on and, for a
paid one, licensed):

  INSTRUCTIONS = "…; "                      # a phrase for the MCP instructions (which tool for what)
  def question(part, args, allowed, core) -> (args, note)   # before a core answer: rewrite its args;
                                            # `note` goes in front of the answer. part: "graph_explain"
  def answer(part, args, allowed, out, core) -> str         # after a core answer: the new text.
                                            # part: "search_code" (the code half of search), "graph_explain"
  def problems(allowed, core) -> list[dict]                 # more entries for the `problems` tool
  def link_graph(graph_path, repos_dir, specs) -> None      # a build step on the graph file, after the
                                            # data-layer links and before the typed-call linker
  def build_inputs(specs) -> list[str]       # lines that, changed, make `ki update` merge again
  def missing() -> str | None                # what the switched-on plugin still lacks (ki addon list)
  ROUTE_ENGINE = "file.py"                   # graph_routes: a file next to plugin.py with prepare(g) and
                                            # cheapest(handle, s, t, extra) (bin/routes.py), run in the worker
  ROUTES = ["/metrics"]                      # HTTP paths this plugin answers on the KI server; an entry
                                            # ending in "/*" answers every path under it ("/scim/v2/*")
  def http(req, core) -> (status, headers, body)   # req: method (GET, POST, PUT, PATCH, DELETE), path, ip,
                                            # headers, usage, oauth, query, body (bytes), and forget(),
                                            # drop_sessions(name), audit(action, detail) as for a page;
                                            # body: bytes, or a dict sent as JSON; None = not mine (404)
  def on_event(store, user, action, detail) -> None   # an audit event (sign-in, admin action), with the
                                            # usage store of the server (bin/usage.py, bin/pg_usage.py)
  def on_call(store, call) -> None          # a tool call, after it is counted: call = {user, tool, projects,
                                            # ok, seconds, arg}. It must only queue: the core runs it
                                            # on a thread of its own and waits at most 50 ms for it
  def metrics() -> list[tuple]               # more lines for /metrics (add-on `metrics`):
                                            # (name, kind, help, value, labels or None)

A plugin's pages under /admin (TABS and `page`, below) work for any plugin, not only the access plugin. A
tab may name a fourth field, the label of the tab it follows (else it goes before "How to"). `req` of a
page also has `query` and `usage`.

The add-ons of the core that are under the Business Source License live in `addons/<name>/` of the
package (SHIPPED): they are installed by being there, with no link under <data>/plugins.

An access plugin also defines both of these, and ki-http then answers the two webhooks of the access
protocol (docs/access-protocol.md) from it, at `/local/login` and `/local/permissions`. It also says
`ACCESS = True`: the Settings page reads that line without loading the plugin (without it, a plugin.py
that defines both functions itself counts, one that imports them does not):

  def login(body, core) -> (status, body) or (status, body, headers)   # body["ip"]: the client address,
                                     # body["purpose"]: "page" for the admin pages, else "agent"
  def permissions(token, projects, core) -> (status, body)
  def logout(token, core) -> None    # optional: an admin session on this token ended

When the webhook URLs are this server, ki-http calls these functions in-process, not over HTTP;
`/local/permissions` answers only this server.

Single sign-on (docs/sso.md; the plugin `contrib/users` does OpenID Connect). An access plugin that defines
these gets a "Sign in with <label>" button on both sign-in pages, and ki-http answers `/sso/start` and
`/sso/callback`. The plugin owns the protocol with the provider; ki-http owns the cookie that binds the
sign-in to the browser, the admin session and the end of the browser sign-in of an agent:

  def sso_info(core) -> {"label": "Okta", "password": True} or None   # None: SSO is off; password False:
                                     # the pages hide the password form (a key still works there)
  def sso_start(req, core) -> (url, browser)     # req: purpose ("page" | "agent"), txn, ip. url: the
                                     # provider's address; browser: a random value ki-http puts in a cookie
  def sso_finish(req, core) -> dict  # req: query, browser (the cookie value), ip, forget (call it when the
                                     # sign-in changed someone's rights: cached verdicts go). -> {"token", "user",
                                     # "purpose", "txn"}, or {"error", "purpose", "txn"}. The token is one
                                     # the plugin's permission webhook accepts

It may bring pages to `/admin` as well (the plugin `contrib/users` does: users, rights, tokens):

  TABS = [("Users", "/users", "admin"), ("My tokens", "/me", "member")]   # label, path, who may open it
  TOKENS = True                              # people make tokens on its pages: the how-to says so
  def role(token, core) -> "admin" | "member" | None      # who may sign in to the pages with this token
  def page(req, core) -> (status, title, body) or ("redirect", "login")

  PUBLIC = ["/forgot", "/reset"]             # pages under /admin that need no session
  def public_page(req, core) -> (status, title, body)     # req: method, path, form, query, base, now, ip
  SIGN_IN_HINT = "your password"             # what the how-to tells a person to enter at the sign-in

The core checks the session, the csrf value of a form and the `who` of the tab before it calls `page`.
A public page has no session: the plugin owns its safety. A `"/forgot"` in PUBLIC puts a link on the
sign-in page.
`req` has `method`, `path` (under /admin), `form`, `base`, `csrf`, `user`, `admin`, `now` and three calls:
`forget()` drops the cached token verdicts, `drop_sessions(name)` ends the page sessions of a user,
`audit(action, detail)` writes the admin log. A "member" opens only the tabs marked `member`.

`allowed` is the caller's project set (None = everything): a plugin must answer only from those
projects, like every core tool. Paging, cursors, usage counting and access checks of arguments are the
core's, so a plugin returns plain text.
"""
from __future__ import annotations

import ast
import glob
import importlib.util
import os
import queue
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402

_loaded: dict[str, object] = {}
_load_lock = threading.RLock()

# The core's own paid add-ons: their code is a plugin in addons/<name>/ of the package (BSL 1.1,
# addons/LICENSE). Their names are known to bin/addons.py like every core add-on.
SHIPPED = ("audit", "datadict", "docs-cards", "fast-routes", "metrics", "scip")


def folder() -> str:
    return os.path.join(str(paths.data_home()), "plugins")


def shipped_root() -> str:
    """addons/ of the package: next to bin/ in a checkout, in the installed package and in the image."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "addons")


def installed() -> dict[str, str]:
    """name -> folder of every plugin under <data>/plugins (links included), and of the shipped add-ons
    (SHIPPED) that are present in addons/. A link under <data>/plugins wins over the shipped folder."""
    out = {}
    root = folder()
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            path = os.path.join(root, name)
            if os.path.isfile(os.path.join(path, "plugin.py")):
                out[name] = path
    for name in SHIPPED:
        path = os.path.join(shipped_root(), name)
        if name not in out and os.path.isfile(os.path.join(path, "plugin.py")):
            out[name] = path
    return dict(sorted(out.items()))


def load(name: str, path: str):
    """Load a plugin once per process. The lock keeps concurrent first calls (request threads) from making
    two module objects, which would mean two copies of the plugin's state."""
    if name in _loaded:
        return _loaded[name]
    with _load_lock:
        if name in _loaded:
            return _loaded[name]
        return _load(name, path)


def _load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(f"ki_plugin_{name.replace('-', '_')}",
                                                  os.path.join(path, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, path)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(path)
    _loaded[name] = mod
    return mod


def active(enabled: set[str]) -> list:
    """The loaded modules of the installed plugins that are switched on. A broken plugin is reported
    on stderr and skipped: it must never take the core down."""
    mods = []
    for name, path in installed().items():
        if name not in enabled:
            continue
        try:
            if not licensed(name):   # a paid add-on loads with a license or a personal-use declaration
                continue
            mods.append(load(name, path))
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"ki: plugin {name} failed to load: {type(e).__name__}: {e}\n")
    return mods


_refused: set[str] = set()   # paid add-ons already reported as not loaded (one line on stderr, not one per call)


def licensed(name: str) -> bool:
    """False for a paid add-on (BSL = True) without a license that covers it and without a personal-use
    declaration (bin/license.py); the first refusal of a process writes one line on stderr: why, and what
    to do. True for every other plugin."""
    if not is_bsl(name):
        return True
    why = _license().refusal(name, switching_on=False)
    if why:
        if name not in _refused:
            _refused.add(name)
            sys.stderr.write(f"ki: add-on {name} not loaded: {why}\n")
        return False
    _refused.discard(name)
    return True


def _license():
    import license
    return license


_BSL_FLAG = re.compile(r"^BSL\s*=\s*True\s*(?:#.*)?$", re.M)


def is_bsl(name: str) -> bool:
    """An installed plugin under the Business Source License (addons/): `BSL = True` in plugin.py. Read from
    the source, not by loading it, like ACCESS."""
    try:
        with open(os.path.join(installed()[name], "plugin.py"), encoding="utf-8") as f:
            return bool(_BSL_FLAG.search(f.read()))
    except (OSError, KeyError):
        return False


def in_repository() -> dict[str, str]:
    """name -> folder of every plugin that comes with KI: addons/ and contrib/, installed or not."""
    root = os.path.dirname(shipped_root())
    return {os.path.basename(os.path.dirname(p)): os.path.dirname(p)
            for at in ("addons", "contrib") for p in sorted(glob.glob(os.path.join(root, at, "*", "plugin.py")))}


def source_folder(name: str) -> str | None:
    return installed().get(name) or in_repository().get(name)


def status(path: str | None) -> tuple[str, str]:
    """(STATUS, WHY) of the plugin in this folder, read from the source, not by loading it; "" where it says none."""
    found = {}
    try:
        with open(os.path.join(path or "", "plugin.py"), encoding="utf-8") as f:
            for node in ast.parse(f.read()).body:
                if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) \
                        and node.targets[0].id in ("STATUS", "WHY") and isinstance(node.value, ast.Constant):
                    found[node.targets[0].id] = str(node.value.value)
    except (OSError, SyntaxError, ValueError):
        pass
    return found.get("STATUS", ""), found.get("WHY", "")


_TOOL_NAME = re.compile(r"""\{\s*["']name["']:\s*["'](\w+)["']""")


def tool_names() -> set[str]:
    """The tools of every add-on there is here, on or off, read from the source."""
    import addons
    out = set(addons.TOOLS)
    for path in {**in_repository(), **installed()}.values():
        try:
            with open(os.path.join(path, "plugin.py"), encoding="utf-8") as f:
                out |= set(_TOOL_NAME.findall(f.read()))
        except OSError:
            continue
    return out


_ACCESS_FLAG = re.compile(r"^ACCESS\s*=\s*(True|False)\s*(?:#.*)?$", re.M)


def is_access(name: str) -> bool:
    """An installed plugin that answers the access webhooks. Read from the source, not by loading it: a page
    must not run the code of a plugin that is off. A line `ACCESS = True` or `ACCESS = False` in plugin.py
    decides; without it, a plugin that defines both `login` and `permissions` in plugin.py counts. A plugin
    that imports them from another file must say `ACCESS = True`."""
    try:
        with open(os.path.join(installed()[name], "plugin.py"), encoding="utf-8") as f:
            src = f.read()
    except (OSError, KeyError):
        return False
    flag = _ACCESS_FLAG.search(src)
    if flag:
        return flag.group(1) == "True"
    return "\ndef login(" in src and "\ndef permissions(" in src


def name_of(mod) -> str | None:
    """The installed name of a loaded plugin module (its add-on name), or None."""
    for name, loaded in list(_loaded.items()):
        if loaded is mod:
            return name
    return None


def access(enabled: set[str]):
    """The active plugin that answers the two access webhooks (the first by name), or None."""
    for mod in active(enabled):
        if callable(getattr(mod, "login", None)) and callable(getattr(mod, "permissions", None)):
            return mod
    return None


_HOOKS: dict = {}   # {"at": monotonic time, "enabled": frozenset, "mods": [...]}: active() reused briefly
HOOKS_TTL = 2.0


def hooks(attr: str) -> list:
    """The active plugins that define `attr` (a hook above), by name. The list of active plugins is reused
    for HOOKS_TTL seconds: a hook runs on every request, the license check and the folder scan need not."""
    import time
    import addons
    enabled = frozenset(addons.enabled())
    try:
        key = (enabled, _license()._stored(), os.environ.get("KI_LICENSE_PERSONAL", ""), folder())
    except Exception:  # noqa: BLE001
        key = (enabled, None, None, folder())
    hit = dict(_HOOKS)      # a copy: another thread may clear it between two reads
    now = time.monotonic()
    if hit.get("key") == key and now - hit.get("at", -1e9) < HOOKS_TTL:
        mods = hit["mods"]
    else:
        mods = active(set(enabled))
        _HOOKS.clear()
        _HOOKS.update({"at": now, "key": key, "mods": mods})
    return [m for m in mods if getattr(m, attr, None) is not None]


def forget_hooks() -> None:
    _HOOKS.clear()


def tabs() -> list:
    """[(label, path, who, after, module)] of every active plugin's pages under /admin."""
    out = []
    for mod in hooks("TABS"):
        for t in getattr(mod, "TABS", None) or []:
            label, path, who, *rest = t
            out.append((label, path, who, rest[0] if rest else "", mod))
    return out


def emit_event(store, user: str, action: str, detail: str = "") -> None:
    """An audit event to every plugin that listens (on_event). A broken listener never breaks the caller."""
    for mod in hooks("on_event"):
        try:
            mod.on_event(store, user, action, detail)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"ki: plugin {getattr(mod, 'NAME', '?')} event failed: {type(e).__name__}: {e}\n")


CALL_WAIT = 0.05      # seconds a tool request waits for one on_call listener before it goes on
CALL_QUEUE = 1000     # calls that wait for a slow listener; more are dropped (and counted)


class _CallRunner:
    """One thread per on_call listener. The request hands the call over and waits at most CALL_WAIT for it:
    a quick listener (the contract: it only queues) is done before the request goes on, so nothing changes
    for it; a stuck one costs one request CALL_WAIT once, then the calls queue up behind it without a wait,
    and past CALL_QUEUE they are dropped."""

    def __init__(self, mod):
        self.mod, self.name = mod, getattr(mod, "NAME", "?")
        self.q: queue.Queue = queue.Queue(maxsize=CALL_QUEUE)
        self.busy_since = 0.0     # monotonic start of the call the thread runs now, 0 when idle
        self.dropped = 0
        threading.Thread(target=self._run, name=f"ki-on-call-{self.name}", daemon=True).start()

    def _run(self) -> None:
        while True:
            store, call, done = self.q.get()
            self.busy_since = time.monotonic()
            try:
                self.mod.on_call(store, call)
            except BaseException as e:  # noqa: BLE001 — a SystemExit in a plugin must not end this thread
                sys.stderr.write(f"ki: plugin {self.name} call hook failed: {type(e).__name__}: {e}\n")
            finally:
                self.busy_since = 0.0
                done.set()

    def offer(self, store, call: dict) -> None:
        stuck = self.busy_since and time.monotonic() - self.busy_since > CALL_WAIT
        done = threading.Event()
        try:
            self.q.put_nowait((store, call, done))
        except queue.Full:
            self.dropped += 1
            if self.dropped in (1, 100, 10000):
                sys.stderr.write(f"ki: plugin {self.name} is too slow for its calls: {self.dropped} dropped\n")
            return
        if not stuck:
            done.wait(CALL_WAIT)


_RUNNERS: dict[int, _CallRunner] = {}
_RUNNERS_LOCK = threading.Lock()


def emit_call(store, call: dict) -> None:
    """A counted tool call to every plugin that listens (on_call). A broken listener never breaks the call,
    and a slow or stuck one never holds it (at most CALL_WAIT once): see _CallRunner."""
    for mod in hooks("on_call"):
        with _RUNNERS_LOCK:
            runner = _RUNNERS.get(id(mod))
            if runner is None or runner.mod is not mod:
                runner = _RUNNERS[id(mod)] = _CallRunner(mod)
        runner.offer(store, call)


def metric_lines() -> list[tuple]:
    """(name, kind, help, value, labels) of every active plugin's `metrics()`, for the /metrics page."""
    out: list[tuple] = []
    for mod in hooks("metrics"):
        try:
            out += list(mod.metrics() or [])
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"ki: plugin {getattr(mod, 'NAME', '?')} metrics failed: {type(e).__name__}: {e}\n")
    return out


# True in a process whose stdout is a protocol channel (ki-mcp speaks MCP over stdio): a plugin must not
# print there.
STDIO_PROTOCOL = False


def route_matches(routes, path: str) -> bool:
    """A path in ROUTES, or under an entry that ends in "/*" (the entry without the star is not under it)."""
    for route in routes or []:
        if route.endswith("/*"):
            if path.startswith(route[:-1]) and len(path) > len(route) - 1:
                return True
        elif path == route:
            return True
    return False


def http_route(path: str):
    """The active plugin that answers this HTTP path (ROUTES), or None."""
    for mod in hooks("ROUTES"):
        if route_matches(getattr(mod, "ROUTES", None), path) and callable(getattr(mod, "http", None)):
            return mod
    return None


def route_engine() -> str:
    """The file of the graph_routes engine of an active plugin (ROUTE_ENGINE), or ""."""
    for mod in hooks("ROUTE_ENGINE"):
        path = installed().get(name_of(mod) or "", "")
        if path:
            return os.path.join(path, mod.ROUTE_ENGINE)
    return ""


def link_all(graph_path: str, repos_dir: str, specs: list[str]) -> None:
    """`ki update`: each active plugin's link_graph on the graph file being built."""
    for mod in hooks("link_graph"):
        mod.link_graph(graph_path, repos_dir, specs)


def build_inputs(specs: list[str]) -> list[str]:
    """The names of the active graph plugins and their inputs: a change of any makes `ki update` merge again."""
    out = []
    for mod in hooks("link_graph"):
        out.append(f"plugin {getattr(mod, 'NAME', '?')}")
        fn = getattr(mod, "build_inputs", None)
        if fn:
            out += [str(x) for x in fn(specs)]
    return out


def build_all() -> None:
    """`ki update` calls this after the graph is built: each active plugin's build(core)."""
    import addons
    import ki_core
    for mod in active(addons.enabled()):
        fn = getattr(mod, "build", None)
        if fn:
            try:
                fn(ki_core)
            except Exception as e:  # noqa: BLE001
                sys.stderr.write(f"ki: plugin {getattr(mod, 'NAME', '?')} build failed: {e}\n")


if __name__ == "__main__":  # bin/ki: plugins.py build | link <graph> <sources> [specs] | inputs [specs]
    if sys.argv[1:] == ["build"]:
        build_all()
    elif sys.argv[1:2] == ["link"] and len(sys.argv) >= 4:
        link_all(sys.argv[2], sys.argv[3], sys.argv[4:])
    elif sys.argv[1:2] == ["inputs"]:
        print("\n".join(build_inputs(sys.argv[2:])))
