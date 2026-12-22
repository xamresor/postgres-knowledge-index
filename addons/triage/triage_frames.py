"""Stack frames out of pasted error text or a Sentry event (triage add-on, BSL 1.1).

`parse(text)` reads a stack trace in any of these formats and returns the frames innermost first (the
frame where the error was raised comes first):

  PHP         #3 /var/www/app/Http/X.php(42): App\\Svc->run()    ... in /var/www/app/X.php:12
  Python      File "/srv/app/views.py", line 42, in create
  JS / TS     at OrderStore.load (src/stores/order.ts:42:7)    load@https://host/js/app.js:42:7
  Java/Kotlin at com.acme.shop.OrderService.place(OrderService.java:42)
  C#          at Acme.Shop.OrderService.Place(Int32 id) in C:\\src\\Shop\\OrderService.cs:line 42
  Go          shop/internal/order.(*Service).Place(...)  then  \\t/src/shop/internal/order/service.go:42 +0x1d
  Rust        12: shop::orders::Service::place  then  at ./src/orders.rs:42:9
  Ruby        app/models/order.rb:42:in 'Order#place'

A pasted Sentry event (JSON) is read from its `exception.values[].stacktrace.frames`. Every frame is a
dict: file, line, func, cls, module, lang, in_app (None = unknown), context (the source line Sentry sent,
if any), callee (True when `func` names the function called FROM this line, as in PHP traces).

Pure functions, no I/O: tests/test_triage.py has a fixture per language.
"""
from __future__ import annotations

import json
import re

MAX_TEXT = 1_000_000      # a pasted trace larger than this is cut
MAX_FRAMES = 400
MAX_LINE = 2000           # a line longer than this is cut: the patterns below backtrack, a match holds the GIL

# Paths of libraries, not of the indexed code.
LIB_PATH = re.compile(r"(^|/)(vendor|node_modules|site-packages|dist-packages|\.cargo/registry|go/pkg/mod|"
                      r"gems|jdk|rustc|lib/python\d[\d.]*)(/|$)|^<|^\[|^node:|^internal/[\w/]+\.js$|"
                      r"^/usr/(local/)?(lib|go|share)/|^(java|javax|jdk|kotlin|kotlinx|sun|android)/|^runtime/")
LIB_MODULE = re.compile(r"^(java|javax|jdk|kotlin|kotlinx|sun|android|System|Microsoft|runtime|std|core|alloc|"
                        r"tokio|net/http|Illuminate|Symfony|django|flask|starlette|fastapi|express|react|vue)(\.|/|::|\\|$)")

_PY = re.compile(r'^\s*File "(?P<file>[^"]+)", line (?P<line>\d+)(?:, in (?P<func>\S+))?')
_PHP_FRAME = re.compile(r"^\s*#\d+\s+(?P<file>[^\s(][^(]*?)\((?P<line>\d+)\):\s*(?P<call>.*)$")
_PHP_INTERNAL = re.compile(r"^\s*#\d+\s+\[internal function\]:\s*(?P<call>.*)$")
_PHP_HEAD = re.compile(r"(?:\bin|\bat|thrown in)\s+(?P<file>(?:[A-Za-z]:)?[^\s:()]+\.(?:php|phtml|inc))"
                       r"(?::(?P<line>\d+)| on line (?P<line2>\d+)|\((?P<line3>\d+)\))")
_PHP_CALL = re.compile(r"^(?P<cls>[\w\\]+)(?:->|::)(?P<func>[\w{}]+)\(|^(?P<fn>[\w\\]+)\(")
_JAVA = re.compile(r"^\s*(?:at\s+)?(?:[\w.-]+/{1,2}(?=[\w$]+\.))?(?P<qual>[\w$.<>]+)\((?P<where>[^()]*)\)\s*(?:~?\[[^\]]*\])?\s*$")
_JAVA_WHERE = re.compile(r"^(?P<file>[\w$.-]+\.(?:java|kt|kts|scala|groovy|clj)):(?P<line>\d+)$")
_CS = re.compile(r"^\s*at\s+(?P<qual>[^()]+?)\((?P<args>[^)]*)\)(?:\s+in\s+(?P<file>.+?):line\s+(?P<line>\d+))?\s*$")
_JS_V8 = re.compile(r"^\s*at\s+(?:(?P<func>.+?)\s+\()?(?P<file>(?:[a-z][\w+.-]*:/+)?[^\s()]+?):(?P<line>\d+)(?::(?P<col>\d+))?\)?\s*$")
_JS_FF = re.compile(r"^\s*(?P<func>[^@\s]*)@(?P<file>.+?):(?P<line>\d+):(?P<col>\d+)\s*$")
_GO_LOC = re.compile(r"^\s+(?P<file>(?:[A-Za-z]:)?/?[^\s:]+\.go):(?P<line>\d+)(?:\s+\+0x[0-9a-f]+)?\s*$")
_GO_FUNC = re.compile(r"^(?P<func>(?:[\w.-]+/)*[\w.-]+\.(?:\(\*?[\w\[\], ]+\)\.)?[\w.\[\]]+)\((?:[^()]*)\)\s*$")
_RUST_FUNC = re.compile(r"^\s*\d+:\s+(?:0x[0-9a-f]+ - )?(?P<func>[\w:<>{}#\s,&*'-]+?)(?:::h[0-9a-f]{16})?\s*$")
_RUST_LOC = re.compile(r"^\s+at\s+(?P<file>[^\s:]+\.rs):(?P<line>\d+)(?::\d+)?\s*$")
_RUST_PANIC = re.compile(r"panicked at (?:'[^']*', )?(?P<file>[^\s:]+\.rs):(?P<line>\d+)(?::\d+)?")
_RUBY = re.compile(r"^\s*(?:from\s+)?(?P<file>[^\s:]+\.(?:rb|rake|erb|haml|slim)):(?P<line>\d+)"
                   r"(?::in\s+[`'](?:(?P<cls>[\w:]+)[#.])?(?P<func>[^'`]+)['`])?(?::\s*(?P<msg>.+))?")
_GENERIC = re.compile(r"(?P<file>(?:[A-Za-z]:)?[\w@./\\-]*[\w-]\.(?:php|py|js|jsx|mjs|cjs|ts|tsx|vue|svelte|java|"
                      r"kt|cs|go|rs|rb|scala|swift|dart|ex|exs))(?::(?P<line>\d+)|\((?P<line2>\d+)\)|, line (?P<line3>\d+))")
_ERROR_LINE = re.compile(r"^\s*(?:PHP (?:Fatal|Warning|Notice)[^:]*:\s*(?:Uncaught\s+)?|Uncaught\s+|Caused by:\s*|"
                         r"Unhandled exception\.\s*|panic:\s*|thread '[^']*' )?"
                         r"(?P<type>[\w.\\$:]*(?:Error|Exception|Panic|panicked|Fault|Failure|Throwable)[\w]*)"
                         r"(?::|\s+at\s|\s*\(|\s+in\s|$)\s*(?P<msg>.*)$")

EXT_LANG = {"php": "php", "phtml": "php", "inc": "php", "py": "python", "js": "js", "jsx": "js", "mjs": "js",
            "cjs": "js", "ts": "js", "tsx": "js", "vue": "js", "svelte": "js", "java": "java", "kt": "java",
            "kts": "java", "scala": "java", "groovy": "java", "cs": "csharp", "go": "go", "rs": "rust",
            "rb": "ruby", "rake": "ruby", "erb": "ruby"}


def _frame(file=None, line=None, func=None, cls=None, lang="", module=None, in_app=None, context=None,
           callee=False) -> dict:
    return {"file": clean_path(file) if file else None, "line": int(line) if line else None,
            "func": func or None, "cls": cls or None, "module": module or None, "lang": lang,
            "in_app": in_app, "context": context, "callee": callee}


def clean_path(p: str) -> str:
    """A frame's path as a project-relative-looking path: no URL scheme or host, no webpack prefix, no
    query, forward slashes, no leading './'."""
    p = str(p).strip().strip("'\"").replace("\\", "/")
    p = re.sub(r"^(?:webpack(?:-internal)?|file|app|rsc|vite):/+(?:\(\w+\)/)?", "", p)
    p = re.sub(r"^[a-z][\w+.-]*://[^/]+", "", p)          # http://host/static/js/x.js -> /static/js/x.js
    p = p.split("?", 1)[0].split("#", 1)[0]
    while p.startswith("./") or p.startswith("~/"):
        p = p[2:]
    return p


def _split_qual(qual: str, sep: str = ".") -> tuple[str | None, str | None, str | None]:
    """`com.acme.Order.place` -> (module `com.acme`, class `Order`, func `place`)."""
    qual = re.sub(r"<[^<>]*>", "", qual).strip()          # generics and lambda markers
    parts = [p for p in qual.split(sep) if p]
    if not parts:
        return None, None, None
    if len(parts) == 1:
        return None, None, parts[0]
    cls = parts[-2].split("$", 1)[0].split("+", 1)[0]
    return sep.join(parts[:-2]) or None, cls or None, parts[-1].split("$", 1)[0] or None


def _php_call(call: str) -> tuple[str | None, str | None]:
    m = _PHP_CALL.match(call.strip())
    if not m:
        return None, None
    if m.group("fn"):
        return None, m.group("fn").rsplit("\\", 1)[-1]
    return m.group("cls").rsplit("\\", 1)[-1], m.group("func")


def _go_func(func: str) -> tuple[str | None, str | None, str | None]:
    """`github.com/acme/shop/order.(*Service).Place` -> (module, `Service`, `Place`)."""
    pkg, _, rest = func.rpartition("/")
    head, _, tail = rest.partition(".")
    module = f"{pkg}/{head}" if pkg else head
    m = re.match(r"^\(\*?([\w]+)(?:\[[^\]]*\])?\)\.(.+)$", tail)
    if m:
        return module, m.group(1), m.group(2).split(".", 1)[0]
    return module, None, tail.split(".", 1)[0] or None


def _rust_func(func: str) -> tuple[str | None, str | None, str | None]:
    func = re.sub(r"<[^<>]*>", "", func.strip()).replace("{{closure}}", "").strip(":")
    parts = [p for p in func.split("::") if p]
    if not parts:
        return None, None, None
    cls = parts[-2] if len(parts) > 1 and parts[-2][:1].isupper() else None
    return "::".join(parts[:-1]) or None, cls, parts[-1]


_INNER_SPACES = re.compile(r"(?<=\S)\s{2,}")


def _lines(text: str) -> list[str]:
    """The lines as the patterns get them: at most MAX_LINE characters, and a run of white space inside a line is
    one space. Several patterns can split such a run in many ways: 2,000 spaces alone took seconds."""
    return [_INNER_SPACES.sub(" ", line[:MAX_LINE]) for line in text.splitlines()]


def parse(text: str) -> tuple[list[dict], str]:
    """Pasted error text -> (frames innermost first, the error line: type and message)."""
    text = str(text or "")[:MAX_TEXT]
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            event = json.loads(stripped)
        except ValueError:
            event = None
        if isinstance(event, dict):
            return parse_event(event)
    frames: list[dict] = []
    error = ""
    python_order = False           # a Python traceback lists the innermost frame last
    pending: tuple[str, str] | None = None   # Go / Rust: the function line before its location line
    panic: dict | None = None      # Rust: where `panicked at` points, a frame unless the backtrace has it
    want_msg = False               # Rust 1.73+: the panic message is on the line after `panicked at`
    lines = _lines(text)
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            continue
        if len(frames) >= MAX_FRAMES and not python_order:
            break
        m = _PY.match(line)
        if m:
            python_order = True
            frames.append(_frame(m["file"], m["line"], m["func"], lang="python"))
            if len(frames) > 2 * MAX_FRAMES:
                del frames[:-MAX_FRAMES]   # Python lists the innermost frame last: keep the newest ones
            continue
        m = _PHP_FRAME.match(line)
        if m:
            cls, func = _php_call(m["call"])
            frames.append(_frame(m["file"], m["line"], func, cls, lang="php", callee=True))
            continue
        m = _PHP_INTERNAL.match(line)
        if m:
            continue
        m = _GO_LOC.match(raw)
        if m:
            module = cls = func = None
            if pending and pending[0] == "go":
                module, cls, func = _go_func(pending[1])
            frames.append(_frame(m["file"], m["line"], func, cls, lang="go", module=module))
            pending = None
            continue
        m = _RUST_LOC.match(raw)
        if m:
            module = cls = func = None
            if pending and pending[0] == "rust":
                module, cls, func = _rust_func(pending[1])
            frames.append(_frame(m["file"], m["line"], func, cls, lang="rust", module=module))
            pending = None
            continue
        m = _RUBY.match(line)
        if m and not line.lstrip().startswith("at "):
            frames.append(_frame(m["file"], m["line"], m["func"], (m["cls"] or "").rsplit("::", 1)[-1] or None,
                                 lang="ruby"))
            if m["msg"] and not error:
                error = m["msg"].strip()
            continue
        m = _CS.match(line)
        if m and m["file"]:
            module, cls, func = _split_qual(m["qual"])
            frames.append(_frame(m["file"], m["line"], func, cls, lang="csharp", module=module))
            continue
        m = _JAVA.match(line)
        if m and line.lstrip().startswith("at "):
            where = _JAVA_WHERE.match(m["where"].strip())
            if where or m["where"].strip() in ("Unknown Source", "Native Method") or \
                    re.match(r"^[\w$.-]+\.(?:java|kt|scala|groovy)$", m["where"].strip()):
                module, cls, func = _split_qual(m["qual"])
                file = line_no = None
                if where:
                    file, line_no = where["file"], where["line"]
                    if module:            # the package names the folder: com.acme.shop -> com/acme/shop/
                        file = module.replace(".", "/") + "/" + file
                frames.append(_frame(file, line_no, func, cls, lang="java", module=module))
                continue
        if m := _CS.match(line):
            if "." in m["qual"] and " " not in m["qual"].strip() and not _JS_V8.match(line) \
                    and not re.search(r"\((?:index \d+|native|<anonymous>)\)", line):
                module, cls, func = _split_qual(m["qual"])
                frames.append(_frame(None, None, func, cls, lang="csharp", module=module))
                continue
        m = _JS_V8.match(line)
        if m:
            func = (m["func"] or "").replace("async ", "").replace("new ", "").strip() or None
            cls = None
            if func and "." in func:
                parts = [p for p in func.split(".") if p and p not in ("<anonymous>", "Object", "prototype")]
                func = parts[-1] if parts else None
                cls = parts[-2] if len(parts) > 1 else None
            if func in ("<anonymous>", "Object.<anonymous>"):
                func = None
            lang = EXT_LANG.get(_ext(m["file"]), "js")
            frames.append(_frame(m["file"], m["line"], func, cls, lang=lang))
            continue
        m = _JS_FF.match(line)
        if m:
            frames.append(_frame(m["file"], m["line"], m["func"] or None, lang="js"))
            continue
        m = _RUST_FUNC.match(line)
        if m and "::" in m["func"]:
            pending = ("rust", m["func"])
            continue
        m = _GO_FUNC.match(line.strip())
        if m and not line.startswith((" ", "\t")):
            pending = ("go", m["func"])
            continue
        m = _RUST_PANIC.search(line)
        if m:
            panic = _frame(m["file"], m["line"], lang="rust")
            error = error or line.strip()
            want_msg = line.rstrip().endswith(":")
            continue
        if line.startswith("panic: ") and not error:
            error = line.strip()
            continue
        if want_msg:
            error = f"{error} {line.strip()}"
            want_msg = False
            continue
        head = _PHP_HEAD.search(line)
        if head and not frames:
            # PHP: the throw site, before the numbered frames
            frames.append(_frame(head["file"], head["line"] or head["line2"] or head["line3"], lang="php"))
            error = error or line.strip()
            continue
        if not error and _ERROR_LINE.match(line):
            error = line.strip()
            continue
        m = _GENERIC.search(line)
        if m:
            frames.append(_frame(m["file"], m["line"] or m["line2"] or m["line3"],
                                 lang=EXT_LANG.get(_ext(m["file"]), "")))
    if panic and not any((f["file"], f["line"]) == (panic["file"], panic["line"]) for f in frames):
        frames.insert(0, panic)
        del frames[MAX_FRAMES:]    # the panic location goes first; the bound still holds
    if python_order:
        del frames[:-MAX_FRAMES]
        frames.reverse()
        # Python prints the error after the frames: the last line that looks like one
        for raw in reversed(lines):
            if raw.strip() and not raw.startswith(" ") and _ERROR_LINE.match(raw):
                error = raw.strip()
                break
    for f in frames:
        f["in_app"] = not is_library(f)
    return frames, clean_error(error)


def clean_error(error: str) -> str:
    """The error line without a log prefix (`[2026-11-30 10:12:04] production.ERROR: `) and without the
    JSON context Laravel appends (` {"userId":12,"exception":...`)."""
    e = re.sub(r"^\[\d{4}-\d\d-\d\d[^\]]*\]\s*[\w-]+\.[A-Z]+:\s*", "", str(error or "").strip())
    e = e.split(' {"', 1)[0]
    # PHP: "... in /var/www/app/X.php:12" or "... in /var/www/app/X.php on line 12": the frame says where
    e = re.sub(r"\s+in\s+\S+\.(?:php|phtml|inc)(?::\d+| on line \d+)\s*$", "", e)
    return e[:300]


def _ext(path: str) -> str:
    return str(path).rsplit(".", 1)[-1].lower() if "." in str(path) else ""


def is_library(f: dict) -> bool:
    """A frame of a dependency, the runtime or the standard library, not of the project's own code."""
    path = str(f.get("file") or "")
    if path and LIB_PATH.search(path.lstrip("/") if not path.startswith("/usr/") else path):
        return True
    return bool(f.get("module") and LIB_MODULE.search(str(f["module"])))


def parse_event(event: dict) -> tuple[list[dict], str]:
    """A Sentry event (the JSON of an event page, `events/latest/`, or a store payload) -> frames,
    innermost first, and the error line. Sentry lists frames oldest first."""
    values = []
    exc = event.get("exception")
    if isinstance(exc, dict):
        values = exc.get("values") or []
    for entry in event.get("entries") or []:
        if isinstance(entry, dict) and entry.get("type") == "exception":
            values = (entry.get("data") or {}).get("values") or values
    frames: list[dict] = []
    error = ""
    # the last value is the exception that was raised; the earlier ones are its causes
    for value in reversed([v for v in values if isinstance(v, dict)]):
        if len(frames) >= MAX_FRAMES:
            break                  # the bound holds for the whole event, not per exception
        if not error:
            error = f"{value.get('type') or ''}: {value.get('value') or ''}".strip(": ")
        st = value.get("stacktrace") or {}
        for fr in reversed(st.get("frames") or []):
            if not isinstance(fr, dict):
                continue
            path = fr.get("filename") or fr.get("abs_path")
            module = fr.get("module")
            func = fr.get("function")
            cls = None
            plat = str(fr.get("platform") or event.get("platform") or "")
            if func and "." in func and plat not in ("python",):
                module_, cls, func = _split_qual(func)
                module = module or module_
            elif func and "::" in func:
                _m, cls, func = _rust_func(func)
            if plat == "java" and module and path and "/" not in path:
                path = module.rsplit(".", 1)[0].replace(".", "/") + "/" + path if "." in module else path
                cls = cls or module.rsplit(".", 1)[-1].split("$", 1)[0]
            f = _frame(path, fr.get("lineno"), func, cls, lang=plat, module=module,
                       context=fr.get("context_line"))
            f["in_app"] = fr["in_app"] if isinstance(fr.get("in_app"), bool) else not is_library(f)
            frames.append(f)
            if len(frames) >= MAX_FRAMES:
                break
    if not error:
        error = str(event.get("title") or event.get("message") or "")
    return frames, error[:300]
