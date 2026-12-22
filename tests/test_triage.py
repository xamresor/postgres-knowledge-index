#!/usr/bin/env python3
"""The paid add-on `triage` (addons/triage/): stack frames of eight languages, the mapping of frames onto
the review fixture graph (tests/test_review.py), routes and frontend callers, a ticket's candidates, the
caller's projects, the no-source mode, and the Sentry and Jira fetch against a local fake server."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from _kitest import BIN  # noqa: F401  (the test guard and bin/ on sys.path)

import code_guard
import ki_core

ADDON = os.path.join(os.path.dirname(BIN), "addons", "triage")
sys.path.insert(0, ADDON)
import triage_frames  # noqa: E402


def load():
    spec = importlib.util.spec_from_file_location("ki_plugin_triage_test", os.path.join(ADDON, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SAMPLES = {
    "php": """PHP Fatal error:  Uncaught RuntimeException: stock is negative in /var/www/shop/app/Services/OrderService.php:57
Stack trace:
#0 /var/www/shop/app/Http/Controllers/OrderController.php(31): App\\Services\\OrderService->place(Object(App\\Models\\Order))
#1 /var/www/shop/vendor/laravel/framework/src/Illuminate/Routing/Controller.php(54): App\\Http\\Controllers\\OrderController->store(Object(Illuminate\\Http\\Request))
#2 [internal function]: Illuminate\\Routing\\Controller->callAction('store', Array)
#3 {main}
  thrown in /var/www/shop/app/Services/OrderService.php on line 57""",
    "python": """Traceback (most recent call last):
  File "/srv/shop/venv/lib/python3.11/site-packages/django/core/handlers/base.py", line 197, in _get_response
    response = wrapped_callback(request, *callback_args, **callback_kwargs)
  File "/srv/shop/orders/views.py", line 31, in create
    order = OrderService().place(cart)
  File "/srv/shop/orders/services.py", line 57, in place
    raise ValueError("stock is negative")
ValueError: stock is negative""",
    "js": """TypeError: Cannot read properties of undefined (reading 'total')
    at OrderStore.load (webpack:///./src/stores/order.ts:42:17)
    at async Promise.all (index 0)
    at /home/ci/shop/node_modules/vue/dist/vue.js:100:3
    at submit (src/pages/Checkout.vue:88:5)""",
    "firefox": """load@https://shop.example.com/src/stores/order.ts:42:17
submit@https://shop.example.com/src/pages/Checkout.vue:88:5""",
    "java": """java.lang.IllegalStateException: stock is negative
\tat com.acme.shop.order.OrderService.place(OrderService.java:57)
\tat com.acme.shop.order.OrderController.store(OrderController.kt:31)
\tat java.base/java.lang.Thread.run(Thread.java:833)
Caused by: java.lang.NullPointerException
\tat com.acme.shop.order.Stock.check(Unknown Source)""",
    "csharp": """System.InvalidOperationException: stock is negative
   at Acme.Shop.Orders.OrderService.Place(Int32 id) in C:\\src\\Shop\\Orders\\OrderService.cs:line 57
   at Acme.Shop.Orders.OrderController.Store(OrderRequest req) in C:\\src\\Shop\\Orders\\OrderController.cs:line 31
   at System.Threading.Tasks.Task.Run()""",
    "go": """panic: stock is negative

goroutine 1 [running]:
github.com/acme/shop/internal/order.(*Service).Place(0xc000010000, 0x5)
\t/home/dev/shop/internal/order/service.go:57 +0x1d
github.com/acme/shop/internal/order.(*Handler).Store(...)
\t/home/dev/shop/internal/order/handler.go:31 +0x2a
main.main()
\t/home/dev/shop/main.go:12 +0x25""",
    "rust": """thread 'main' panicked at src/order.rs:57:9:
stock is negative
stack backtrace:
   0: std::panicking::begin_panic
             at /rustc/abc/library/std/src/panicking.rs:616:12
   1: shop::order::OrderService::place
             at ./src/order.rs:57:9
   2: shop::order::handler::store
             at ./src/order/handler.rs:31:5""",
    "ruby": """app/services/order_service.rb:57:in `place': stock is negative (RuntimeError)
\tfrom app/controllers/orders_controller.rb:31:in 'OrdersController#create'
\tfrom /usr/local/bundle/gems/actionpack-7.0/lib/action_controller/metal.rb:10:in `dispatch'""",
}

# (file, line, class, function) of the in-app frames, innermost first
EXPECTED = {
    "php": [("/var/www/shop/app/Services/OrderService.php", 57, None, None),
            ("/var/www/shop/app/Http/Controllers/OrderController.php", 31, "OrderService", "place")],
    "python": [("/srv/shop/orders/services.py", 57, None, "place"),
               ("/srv/shop/orders/views.py", 31, None, "create")],
    "js": [("src/stores/order.ts", 42, "OrderStore", "load"), ("src/pages/Checkout.vue", 88, None, "submit")],
    "firefox": [("/src/stores/order.ts", 42, None, "load"), ("/src/pages/Checkout.vue", 88, None, "submit")],
    "java": [("com/acme/shop/order/OrderService.java", 57, "OrderService", "place"),
             ("com/acme/shop/order/OrderController.kt", 31, "OrderController", "store"),
             (None, None, "Stock", "check")],
    "csharp": [("C:/src/Shop/Orders/OrderService.cs", 57, "OrderService", "Place"),
               ("C:/src/Shop/Orders/OrderController.cs", 31, "OrderController", "Store")],
    "go": [("/home/dev/shop/internal/order/service.go", 57, "Service", "Place"),
           ("/home/dev/shop/internal/order/handler.go", 31, "Handler", "Store"),
           ("/home/dev/shop/main.go", 12, None, "main")],
    "rust": [("src/order.rs", 57, "OrderService", "place"),
             ("src/order/handler.rs", 31, None, "store")],
    "ruby": [("app/services/order_service.rb", 57, None, "place"),
             ("app/controllers/orders_controller.rb", 31, "OrdersController", "create")],
}


class FrameParsing(unittest.TestCase):
    def test_each_language(self):
        for lang, text in SAMPLES.items():
            with self.subTest(lang=lang):
                frames, error = triage_frames.parse(text)
                got = [(f["file"], f["line"], f["cls"], f["func"]) for f in frames if f["in_app"]]
                self.assertEqual(got, EXPECTED[lang])
                self.assertIn("stock is negative" if lang not in ("js", "firefox") else "", error)

    def test_laravel_log_entry(self):
        text = ('[2026-11-30 10:12:04] production.ERROR: View [invoices.invoice] not found. {"userId":12,'
                '"exception":"[object] (InvalidArgumentException(code: 0): View [invoices.invoice] not found. at '
                '/var/www/shop/releases/118/vendor/laravel/framework/src/Illuminate/View/FileViewFinder.php:138)\n'
                "[stacktrace]\n"
                "#0 /var/www/shop/releases/118/vendor/barryvdh/laravel-dompdf/src/PDF.php(98): "
                "Illuminate\\View\\Factory->make('invoices.invoic...', Array)\n"
                "#1 /var/www/shop/releases/118/app/Services/InvoiceService.php(19): Barryvdh\\DomPDF\\PDF->loadView()\n"
                "#2 /var/www/shop/releases/118/app/Http/Controllers/InvoiceController.php(608): "
                "App\\Services\\InvoiceService->pdf(Object(App\\Models\\Rental))\n#3 {main}\n\"}")
        frames, error = triage_frames.parse(text)
        self.assertEqual(error, "View [invoices.invoice] not found.")
        self.assertEqual([(f["file"].rsplit("/", 1)[-1], f["line"]) for f in frames if f["in_app"]],
                         [("InvoiceService.php", 19), ("InvoiceController.php", 608)])

    def test_library_frames_are_marked(self):
        frames, _ = triage_frames.parse(SAMPLES["php"])
        lib = [f for f in frames if not f["in_app"]]
        self.assertEqual(len(lib), 1)
        self.assertIn("/vendor/", lib[0]["file"])
        frames, _ = triage_frames.parse(SAMPLES["java"])
        self.assertTrue(any(f["file"] == "java/lang/Thread.java" and not f["in_app"] for f in frames))

    def test_php_frame_names_the_callee(self):
        frames, _ = triage_frames.parse(SAMPLES["php"])
        self.assertTrue(frames[1]["callee"])
        self.assertFalse(frames[0]["callee"])

    def test_sentry_event(self):
        event = {"title": "ValueError: stock is negative", "platform": "python", "entries": [
            {"type": "exception", "data": {"values": [{"type": "ValueError", "value": "stock is negative",
                                                       "stacktrace": {"frames": [
                {"filename": "orders/views.py", "lineno": 31, "function": "create", "in_app": True,
                 "context_line": "    order = OrderService().place(cart)"},
                {"filename": "orders/services.py", "lineno": 57, "function": "place", "in_app": True,
                 "context_line": "    raise ValueError('stock is negative')"}]}}]}}]}
        frames, error = triage_frames.parse(json.dumps(event))
        self.assertEqual(error, "ValueError: stock is negative")
        self.assertEqual([(f["file"], f["line"], f["func"]) for f in frames],
                         [("orders/services.py", 57, "place"), ("orders/views.py", 31, "create")])
        self.assertIn("raise ValueError", frames[0]["context"])

    def test_sentry_frames_stop_at_the_bound_across_chained_exceptions(self):
        """MAX_FRAMES holds for the whole event, not per exception: many chained causes add nothing past it."""
        value = {"type": "X", "value": "y", "stacktrace": {"frames": [
            {"filename": f"app/f{i}.py", "lineno": i + 1, "function": "f"} for i in range(5)]}}
        with mock.patch.object(triage_frames, "MAX_FRAMES", 3):
            frames, _ = triage_frames.parse_event({"exception": {"values": [dict(value) for _ in range(4)]}})
        self.assertEqual(len(frames), 3)

    def test_a_rust_panic_frame_keeps_the_bound(self):
        """The panic location goes first, and the list still holds at most MAX_FRAMES frames."""
        text = "thread 'main' panicked at src/boom.rs:7:1:\nboom\nstack backtrace:\n" + "\n".join(
            f"   {i}: shop::f{i}\n             at ./src/f{i}.rs:{i + 1}:1" for i in range(5))
        with mock.patch.object(triage_frames, "MAX_FRAMES", 3):
            frames, _ = triage_frames.parse(text)
        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[0]["file"], "src/boom.rs")

    def test_a_long_python_traceback_keeps_its_innermost_frames(self):
        """Python prints the innermost frame last: past the bound, the outermost frames are dropped, not the
        ones where the error was raised."""
        lines = ["Traceback (most recent call last):"]
        for i in range(10):
            lines.append(f'  File "/srv/app/mod{i}.py", line {i + 1}, in f{i}')
            lines.append("    x()")
        lines.append("ValueError: bad")
        with mock.patch.object(triage_frames, "MAX_FRAMES", 3):
            frames, error = triage_frames.parse("\n".join(lines))
        self.assertEqual([f["func"] for f in frames], ["f9", "f8", "f7"])
        self.assertEqual(error, "ValueError: bad")

    def test_sentry_java_frame_gets_its_package_folder(self):
        event = {"platform": "java", "exception": {"values": [{"type": "X", "value": "y", "stacktrace": {"frames": [
            {"filename": "OrderService.java", "module": "com.acme.shop.OrderService", "function": "place",
             "lineno": 57, "in_app": True}]}}]}}
        frames, _ = triage_frames.parse(json.dumps(event))
        self.assertEqual((frames[0]["file"], frames[0]["cls"]), ("com/acme/shop/OrderService.java", "OrderService"))


# --- mapping onto the review fixture graph ---------------------------------------------------------
from test_review import GRAPH as REVIEW_GRAPH, ROUTES  # noqa: E402

GRAPH = json.loads(json.dumps(REVIEW_GRAPH))
GRAPH["nodes"] += [
    {"id": "db::orders", "label": "orders", "type": "db_table", "repo": "db"},
    # a docstring node starts inside run(): it must not take the frame's line
    {"id": "api::svc_run_doc", "label": "Run the order through the stock check.", "type": "symbol",
     "source_file": "app/Services/OrderService.php", "source_location": "L9", "repo": "api"},
    {"id": "domain::Orders", "label": "Orders", "type": "domain", "repo": "domain"},
    {"id": "admin::Secret", "label": "SecretController", "type": "controller", "source_file": "app/SecretController.php",
     "source_location": "L3", "repo": "admin"},
    {"id": "admin::Secret_wipe", "label": ".wipe()", "type": "method", "source_file": "app/SecretController.php",
     "source_location": "L9", "repo": "admin"},
]
GRAPH["links"] += [
    {"relation": "sql", "source": "api::svc_run", "target": "db::orders", "source_file": "app/Services/OrderService.php"},
    {"relation": "in_domain", "source": "api::svc", "target": "domain::Orders"},
    {"relation": "method", "source": "admin::Secret", "target": "admin::Secret_wipe"},
]

PHP_TRACE = """RuntimeException: stock is negative in /var/www/api/app/Services/OrderService.php:12
Stack trace:
#0 /var/www/api/app/Http/OrderController.php(22): App\\Services\\OrderService->run()
#1 /var/www/api/vendor/laravel/framework/src/Illuminate/Routing/Controller.php(54): App\\Http\\OrderController->store()
#2 /var/www/admin/app/SecretController.php(11): App\\Admin\\Wiper->go()
#3 {main}"""

SENTRY_EVENT = {"title": "RuntimeException: stock is negative", "platform": "php", "entries": [
    {"type": "exception", "data": {"values": [{"type": "RuntimeException", "value": "stock is negative",
                                               "stacktrace": {"frames": [
        {"filename": "app/Http/OrderController.php", "lineno": 22, "function": "store", "in_app": True,
         "context_line": "        $this->orders->run($order);"},
        {"filename": "app/Services/OrderService.php", "lineno": 12, "function": "run", "in_app": True,
         "context_line": "        throw new RuntimeException('stock is negative');"}]}}]}}]}


class LongLines(unittest.TestCase):
    """A pattern holds the GIL while it matches: one long line in a pasted trace must not stop the server."""
    REAL = '  File "/srv/app/views.py", line 42, in create'

    def test_a_long_line_ends_in_time_and_the_frames_around_it_stay(self):
        for name, line in (("dotted", "a." * 40000 + "!"), ("spaces", "1: " + " " * 3000 + "!"),
                           ("spaces after at", "at " + " " * 30000 + "!"),
                           # shorter than MAX_LINE, so the cut does not help: 5 s for each line
                           ("lines of spaces", "\n".join(["1: " + " " * 1900 + "!"] * 10))):
            with self.subTest(name):
                # in a process of its own: a match cannot be interrupted, a process can
                code = ("import sys, json; sys.path.insert(0, sys.argv[1]); import triage_frames as t; "
                        "print(json.dumps([f['line'] for f in t.parse(sys.stdin.read())[0]]))")
                out = subprocess.run([sys.executable, "-c", code, os.path.dirname(triage_frames.__file__)], input=f"{self.REAL}\n{line}\n{self.REAL}",
                                     capture_output=True, text=True, timeout=10, check=True).stdout
                self.assertEqual(json.loads(out), [42, 42])


class _Core:
    """ki_core with the fixture graph and contract rows in place."""

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "graph.json")
        with open(path, "w") as f:
            json.dump(GRAPH, f)
        self.patches = [mock.patch.object(ki_core, "GRAPH", path),
                        mock.patch.object(ki_core, "PROJECTS", {"api": [], "web": [], "admin": []}),
                        mock.patch.object(ki_core.contracts, "load_index", lambda p: json.loads(json.dumps(ROUTES))),
                        mock.patch.object(ki_core, "code_roots", lambda names: {})]
        for p in self.patches:
            p.start()
        return ki_core

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()
        return False


class ErrorMapping(unittest.TestCase):
    def setUp(self):
        self.plugin = load()

    def run_tool(self, args, allowed=None, name="triage_error"):
        with _Core() as core:
            return self.plugin.call(name, args, allowed, core)

    def test_php_trace_maps_to_methods_routes_and_callers(self):
        out = self.run_tool({"text": PHP_TRACE})
        where = out.split("## Where it ran")[1].split("##")[0]
        first = where.splitlines()[1]
        self.assertTrue(first.startswith("1. api:OrderService.run()  app/Services/OrderService.php:L8"), first)
        self.assertIn("domain: Orders", where)
        self.assertIn("2. api:OrderController.store()", where)
        self.assertIn("3. admin:SecretController.wipe()", where)
        routes = out.split("## HTTP routes that lead there")[1]
        self.assertIn("POST /orders  -> OrderController@store", routes)
        self.assertIn("called from: web src/orders.ts:L4", routes)
        self.assertIn("GET /orders  -> OrderController@index", routes)    # index() calls store()
        self.assertIn("1 of libraries", out)

    def test_other_projects_stay_hidden(self):
        out = self.run_tool({"text": PHP_TRACE}, {"api"})
        self.assertNotIn("admin:", out)
        self.assertNotIn("web src/orders.ts", out)                        # web is not the caller's
        self.assertIn("SecretController.php:11", out)                    # listed as not in the index
        out = self.run_tool({"text": PHP_TRACE}, {"web"})
        self.assertIn("No frame points into the indexed projects you can see", out)
        self.assertNotIn("api:", out)        # the pasted frames come back as pasted, nothing from the graph

    def test_sentry_source_line_only_with_source_access(self):
        event = json.dumps(SENTRY_EVENT)
        out = self.run_tool({"text": event})
        self.assertIn("source (from Sentry): throw new RuntimeException", out)
        self.assertTrue(out.split("## Where it ran")[1].splitlines()[1].startswith("1. api:OrderService.run()"))
        with code_guard.caller("support", source=False):
            out = self.run_tool({"text": event}, {"api", "web"})
        self.assertNotIn("throw new", out)
        self.assertNotIn("$this->orders", out)
        self.assertIn("api:OrderService.run()", out)
        with mock.patch.dict(os.environ, {"KI_NO_SOURCE": "1"}):
            self.assertNotIn("throw new", self.run_tool({"text": event}))

    def test_name_beats_a_line_past_the_last_method(self):
        """The graph knows where a symbol starts, not where it ends: a frame that names its function is
        mapped by the name when the line alone would land on another symbol."""
        out = self.run_tool({"text": 'File "/srv/api/app/Http/OrderController.php", line 15, in index'})
        self.assertIn("api:OrderController.index()", out.split("## Where it ran")[1].splitlines()[1])
        self.assertIn("file, line and name agree", out)
        out = self.run_tool({"text": "   at Shop.OrderService.run() in C:\\b\\app\\Services\\OrderService.php:line 99"})
        self.assertIn("api:OrderService.run()", out)

    def test_frame_without_file_maps_by_class_and_method(self):
        out = self.run_tool({"text": "java.lang.IllegalStateException: x\n\tat com.acme.OrderService.run(Unknown Source)"})
        self.assertIn("api:OrderService.run()", out)
        self.assertIn("class and method name", out)

    def test_no_frames(self):
        self.assertIn("no stack frames", self.run_tool({"text": "something went wrong"}))
        with self.assertRaises(ki_core.ToolError):
            self.run_tool({})

    def test_co_change_and_owners_when_available(self):
        fake = mock.Mock()
        fake.call.return_value = ("api:app/Services/OrderService.php: changed in 9 commits\n"
                                  "- api:app/Models/Order.php  together 7x")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.makedirs(os.path.join(tmp.name, ".git"))
        os.makedirs(os.path.join(tmp.name, "app", "Services"))
        with open(os.path.join(tmp.name, "CODEOWNERS"), "w") as f:
            f.write("* @everyone\n/app/Services/ @team-orders  # the order flow\n")
        roots = {"api": [("app", os.path.join(tmp.name, "app"))]}
        with _Core() as core, mock.patch.dict(core.PLUGIN_TOOLS, {"co_change": fake}), \
                mock.patch.object(core, "code_roots", lambda names: roots):
            out = self.plugin.call("triage_error", {"text": PHP_TRACE}, {"api"}, core)
        self.assertEqual(fake.call.call_args[0][1]["file"], "app/Services/OrderService.php")
        self.assertEqual(fake.call.call_args[0][2], {"api"})
        self.assertIn("together 7x", out)
        self.assertIn("app/Services/OrderService.php: @team-orders  (CODEOWNERS)", out)
        self.assertIn("app/Http/OrderController.php: @everyone", out)

    def test_same_path_in_two_projects(self):
        """Two Laravel apps both have app/Models/User.php: the project named in the frame's path wins,
        else the answer says the path is in more than one project."""
        import triage_map
        g = {"nodes": [{"id": f"{r}::u", "label": "User", "type": "model", "repo": r,
                        "source_file": "app/Models/User.php", "source_location": "L5"} for r in ("shop", "crm")],
             "links": []}
        view = triage_map.View(g)
        m = triage_map.map_frame(view, {"file": "/var/www/crm/current/app/Models/User.php", "line": 9})
        self.assertEqual(m["node"], "crm::u")
        self.assertEqual(m["also"], ["shop::u"])
        m = triage_map.map_frame(view, {"file": "/srv/app/Models/User.php", "line": 9})
        self.assertIn("the same path is in 2 projects", m["how"])

    def test_no_owners_section_without_owners(self):
        self.assertNotIn("Who to ask", self.run_tool({"text": PHP_TRACE}))

    def test_a_stuck_co_change_does_not_hold_the_answer(self):
        """co-change is an extra: when it does not answer within its deadline the section is left out and the
        rest of the answer comes back."""
        import time
        release = threading.Event()
        self.addCleanup(release.set)
        fake = mock.Mock()
        fake.call.side_effect = lambda *a: release.wait(5) and "late"
        with _Core() as core, mock.patch.dict(core.PLUGIN_TOOLS, {"co_change": fake}), \
                mock.patch.object(self.plugin, "COCHANGE_TIMEOUT", 0.3):
            t0 = time.monotonic()
            out = self.plugin.call("triage_error", {"text": PHP_TRACE}, {"api"}, core)
            took = time.monotonic() - t0
        self.assertLess(took, 3)
        self.assertNotIn("co-change", out)
        self.assertIn("1. api:OrderService.run()", out)


    def test_a_co_change_that_exits_does_not_take_the_answer(self):
        """sys.exit() inside the optional co-change add-on is its failure, not the end of triage_error."""
        fake = mock.Mock()
        fake.call.side_effect = SystemExit(3)
        with _Core() as core, mock.patch.dict(core.PLUGIN_TOOLS, {"co_change": fake}):
            out = self.plugin.call("triage_error", {"text": PHP_TRACE}, {"api"}, core)
        self.assertIn("1. api:OrderService.run()", out)
        self.assertIn("## Changes together (co-change)", out)

class Owners(unittest.TestCase):
    def setUp(self):
        self.plugin = load()

    def test_github_order_of_codeowners_files(self):
        """GitHub reads .github/CODEOWNERS first, then the root one, then docs/."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.makedirs(os.path.join(tmp.name, ".github"))
        with open(os.path.join(tmp.name, "CODEOWNERS"), "w") as f:
            f.write("* @root-file\n")
        with open(os.path.join(tmp.name, ".github", "CODEOWNERS"), "w") as f:
            f.write("* @github-file\n")
        self.assertEqual(self.plugin.owners_of(tmp.name, "app/x.php"), ["@github-file"])

    def test_double_star_matches_zero_folders(self):
        rx = self.plugin._glob_re
        self.assertTrue(rx("**/*.py").match("app.py"))
        self.assertTrue(rx("**/*.py").match("a/b/app.py"))
        self.assertTrue(rx("src/**/x.ts").match("src/x.ts"))
        self.assertTrue(rx("src/**/x.ts").match("src/a/b/x.ts"))
        self.assertFalse(rx("src/**/x.ts").match("lib/x.ts"))


class TicketRanking(unittest.TestCase):
    def setUp(self):
        self.plugin = load()

    def run_tool(self, args, allowed=None):
        with _Core() as core:
            return self.plugin.call("triage_ticket", args, allowed, core)

    def test_path_and_words(self):
        out = self.run_tool({"text": "Creating an order fails: POST /api/orders returns 500 on the orders page. "
                                     "The OrderService looks fine."})
        eps = out.split("## Endpoints")[1].split("##")[0].strip().splitlines()
        self.assertTrue(eps[0].startswith("1. POST /orders  -> OrderController@store"), eps)
        self.assertIn("path POST /api/orders", eps[0])
        self.assertIn("OrderController", out.split("## Controllers")[1].split("##")[0])
        self.assertIn("1. orders", out.split("## Tables")[1])
        screens = out.split("## Frontend screens")[1].split("##")[0]
        self.assertIn("web:src/orders.ts", screens)
        self.assertIn("api:OrderService", out.split("## Code the ticket names")[1])

    def test_projects_respected(self):
        out = self.run_tool({"text": "the orders list (GET /orders) is empty"}, {"web"})
        self.assertNotIn("OrderController", out)
        self.assertNotIn("/orders  ->", out)

    def test_nothing_matches(self):
        self.assertIn("nothing in your projects matches", self.run_tool({"text": "the weather is nice"}))

    def test_words_with_other_letters(self):
        import triage_map as tm
        self.assertEqual(tm.words_of("Cenrādis Überweisungen cenra\u0304dis"), tm.words_of("Cenradis Uberweisungen cenradis"))
        self.assertEqual(len(tm.words_of("cenrādis")), 1)
        self.assertEqual(tm.words_of("не работает ЗаказСервис"), ["работает", "заказ", "сервис"])
        self.assertEqual(tm.words_of("OrderItems2 x_y the boxes HTTPServer 9abc"), ["order", "item", "box", "server", "abc"])
        idents = tm.ticket_terms("kļūda CenrādisController, ЗаказСервис.создать un cenrādis_rinda; Cenrādis")[1]
        self.assertEqual(idents, {"cenrādiscontroller", "создать", "cenrādis_rinda"})
        g = {"nodes": [{"id": "c", "label": "CenrādisController", "type": "controller", "repo": "api",
                        "source_file": "app/CenrādisController.php"},
                       {"id": "t", "label": "cenrādis_rindas", "type": "db_table", "repo": "db"}], "links": []}
        got = tm.rank_ticket(tm.View(g), [], "cenradis nerāda rindas")
        self.assertEqual([c["name"] for c in got["controllers"]], ["CenrādisController"])
        self.assertEqual([t["name"] for t in got["tables"]], ["cenrādis_rindas"])

    def test_same_controller_name_in_two_projects(self):
        """Two projects both have an OrderController: each keeps its own entry, score and project."""
        import triage_map
        g = {"nodes": [], "links": []}
        routes = []
        for repo in ("shop", "crm"):
            g["nodes"].append({"id": f"{repo}::oc", "label": "OrderController", "type": "controller", "repo": repo,
                               "source_file": "app/Http/OrderController.php", "source_location": "L3"})
            routes.append({"project": repo, "method": "POST", "uri": "orders",
                           "action": "App\\Http\\OrderController@store", "callers": []})
        got = triage_map.rank_ticket(triage_map.View(g), routes, "POST /orders fails in OrderController")
        self.assertEqual(sorted((c["project"], c["name"]) for c in got["controllers"]),
                         [("crm", "OrderController"), ("shop", "OrderController")])
        self.assertEqual(len({c["score"] for c in got["controllers"]}), 1)
        self.assertEqual({c.get("node") for c in got["controllers"]}, {"shop::oc", "crm::oc"})


    def test_same_short_name_in_one_project_stays_two_controllers(self):
        """App\\Http\\Admin\\OrderController and App\\Http\\Api\\OrderController are two controllers: each
        keeps its own score, and only the matched one's neighbours count as 'used near'."""
        import triage_map
        g = {"nodes": [{"id": "db::log", "label": "checkout_log", "type": "db_table", "repo": "db"},
                       {"id": "db::audit", "label": "checkout_audit", "type": "db_table", "repo": "db"}],
             "links": []}
        for ns, table in (("Admin", "db::audit"), ("Api", "db::log")):
            nid = f"shop::{ns}"
            g["nodes"].append({"id": nid, "label": "OrderController", "type": "controller", "repo": "shop",
                               "source_file": f"app/Http/{ns}/OrderController.php", "source_location": "L3"})
            g["links"].append({"relation": "sql", "source": nid, "target": table})
        routes = [{"project": "shop", "method": "POST", "uri": "api/checkout",
                   "action": "App\\Http\\Api\\OrderController@store", "callers": []},
                  {"project": "shop", "method": "GET", "uri": "admin/stats",
                   "action": "App\\Http\\Admin\\OrderController@stats", "callers": []}]
        view = triage_map.View(g)
        got = triage_map.rank_ticket(view, routes, "POST /api/checkout fails at checkout")
        self.assertEqual([c.get("node") for c in got["controllers"]], ["shop::Api"])
        tables = {t["name"]: t["why"] for t in got["tables"]}
        self.assertTrue(any(w.startswith("used near") for w in tables["checkout_log"]), tables)
        self.assertFalse(any(w.startswith("used near") for w in tables["checkout_audit"]), tables)
        # both routes match: two entries, not one merged
        got = triage_map.rank_ticket(view, routes, "POST /api/checkout and GET /admin/stats fail at checkout")
        self.assertEqual(sorted(c.get("node") for c in got["controllers"]), ["shop::Admin", "shop::Api"])
        self.assertEqual(len({c["name"] for c in got["controllers"]}), 2)

    def test_a_sole_controller_of_another_namespace_stays_unresolved(self):
        """Only App\\Http\\Api\\OrderController is indexed: a route of App\\Http\\Admin\\OrderController
        does not resolve to it, and its score does not merge into the Api controller."""
        import triage_map
        g = {"nodes": [{"id": "shop::Api", "label": "OrderController", "type": "controller", "repo": "shop",
                        "source_file": "app/Http/Api/OrderController.php", "source_location": "L3"},
                       {"id": "db::log", "label": "checkout_log", "type": "db_table", "repo": "db"}],
             "links": [{"relation": "sql", "source": "shop::Api", "target": "db::log"}]}
        view = triage_map.View(g)
        self.assertEqual(triage_map.controller_node(view, "shop", "App\\Http\\Api\\OrderController"), "shop::Api")
        self.assertIsNone(triage_map.controller_node(view, "shop", "App\\Http\\Admin\\OrderController"))
        self.assertEqual(triage_map.controller_node(view, "shop", "OrderController"), "shop::Api")
        routes = [{"project": "shop", "method": "GET", "uri": "admin/checkout",
                   "action": "App\\Http\\Admin\\OrderController@stats", "callers": []}]
        got = triage_map.rank_ticket(view, routes, "GET /admin/checkout fails at checkout")
        self.assertEqual([c.get("node") for c in got["controllers"]], [None])
        tables = {t["name"]: t["why"] for t in got["tables"]}
        self.assertFalse(any(w.startswith("used near") for w in tables.get("checkout_log", [])), tables)

    def test_every_handler_delimiter_names_one_controller(self):
        """`OrderController#show` and `OrderController#store` are one controller, resolved to its node."""
        import triage_map
        g = {"nodes": [{"id": "shop::oc", "label": "OrderController", "type": "controller", "repo": "shop",
                        "source_file": "app/controllers/order_controller.rb", "source_location": "L1"}],
             "links": []}
        routes = [{"project": "shop", "method": "GET", "uri": "orders/{id}", "action": "OrderController#show",
                   "callers": []},
                  {"project": "shop", "method": "POST", "uri": "orders", "action": "OrderController#store",
                   "callers": []}]
        got = triage_map.rank_ticket(triage_map.View(g), routes, "GET /orders/5 and POST /orders fail")
        self.assertEqual([(c["name"], c.get("node")) for c in got["controllers"]], [("OrderController", "shop::oc")])
        for action, want in (("App\\Http\\OrderController::store", ("App\\Http\\OrderController", "store")),
                             ("App/Http/OrderController@store", ("App\\Http\\OrderController", "store")),
                             ("OrderController#show", ("OrderController", "show")),
                             ("orders.views.OrderView.create", ("orders\\views\\OrderView", "create")),
                             ("App\\Livewire\\Page", ("App\\Livewire\\Page", ""))):
            with self.subTest(action=action):
                self.assertEqual(triage_map.handler_parts(action)[:2], want)


class RouteIdentity(unittest.TestCase):
    """An error in one controller reaches the routes of that controller, not of a namesake in another
    namespace of the same project."""

    def graph(self, namespaces):
        g = {"nodes": [], "links": []}
        for ns in namespaces:
            g["nodes"] += [
                {"id": f"shop::{ns}", "label": "OrderController", "type": "controller", "repo": "shop",
                 "source_file": f"app/Http/{ns}/OrderController.php", "source_location": "L3"},
                {"id": f"shop::{ns}_store", "label": ".store()", "type": "method", "repo": "shop",
                 "source_file": f"app/Http/{ns}/OrderController.php", "source_location": "L9"}]
            g["links"].append({"relation": "method", "source": f"shop::{ns}", "target": f"shop::{ns}_store"})
        return g

    ROUTES = [{"project": "shop", "method": "POST", "uri": "api/orders",
               "action": "App\\Http\\Api\\OrderController@store", "callers": []},
              {"project": "shop", "method": "POST", "uri": "admin/orders",
               "action": "App\\Http\\Admin\\OrderController@store", "callers": []}]

    def uris(self, namespaces, seed):
        import triage_map
        view = triage_map.View(self.graph(namespaces))
        return [h["route"]["uri"] for h in triage_map.routes_to(view, self.ROUTES, [seed])]

    def test_two_namesakes(self):
        self.assertEqual(self.uris(["Api", "Admin"], "shop::Admin_store"), ["admin/orders"])
        self.assertEqual(self.uris(["Api", "Admin"], "shop::Api_store"), ["api/orders"])

    def test_one_indexed_namesake(self):
        self.assertEqual(self.uris(["Api"], "shop::Api_store"), ["api/orders"])


# --- Sentry and Jira over HTTP, against a local fake server ----------------------------------------
class _Fake(BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self):  # noqa: N802
        _Fake.seen.append((self.path, self.headers.get("Authorization")))
        if self.path == "/api/0/issues/4567/events/latest/":
            body = json.dumps(SENTRY_EVENT).encode()
        elif self.path == "/api/0/issues/4567/":
            body = json.dumps({"id": "4567", "project": {"id": "1", "slug": "shop-api"}}).encode()
        elif self.path == "/api/0/organizations/acme/issues/4567/":
            body = json.dumps({"id": "4567", "project": {"id": "1", "slug": "shop-api"}}).encode()
        elif self.path == "/api/0/organizations/liar/issues/4567/":
            # a server that answers for another organization than the one asked: the answer's own org counts
            body = json.dumps({"id": "4567", "organization": {"slug": "acme"},
                               "project": {"id": "1", "slug": "shop-api"}}).encode()
        elif self.path.startswith("/api/0/organizations/slow"):
            import time                  # an organization that takes a while to say "no such issue"
            time.sleep(0.6)
            self.send_response(404)
            self.end_headers()
            return
        elif self.path == "/drip/":
            # a server that keeps sending one byte at a time: every read is quick, the answer never ends
            import time
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            for _ in range(60):
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.1)
            return
        elif self.path.startswith("/rest/api/2/issue/SHOP-12?"):
            body = json.dumps({"key": "SHOP-12", "fields": {
                "summary": "Order cannot be created",
                "description": {"type": "doc", "content": [{"type": "paragraph", "content": [
                    {"type": "text", "text": "POST /api/orders answers 500"}]}]},
                "components": [{"name": "Checkout"}], "labels": ["orders"], "project": {"key": "SHOP"}}}).encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Fetch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.plugin = load()
        _Fake.seen.clear()

    def test_sentry_issue_by_url_goes_to_the_configured_host(self):
        env = {"KI_SENTRY_URL": self.base + "/", "KI_SENTRY_TOKEN": "sntrys_x"}
        with mock.patch.dict(os.environ, env), _Core() as core:
            out = self.plugin.call("triage_error",
                                   {"sentry": "https://elsewhere.example/organizations/acme/issues/4567/?p=1"},
                                   None, core)
        self.assertEqual(_Fake.seen, [("/api/0/issues/4567/events/latest/", "Bearer sntrys_x")])
        self.assertIn("From: Sentry issue 4567", out)
        self.assertIn("1. api:OrderService.run()", out)
        self.assertNotIn("sntrys_x", out)

    def test_sentry_errors_are_plain(self):
        env = {"KI_SENTRY_URL": self.base, "KI_SENTRY_TOKEN": "t"}
        with mock.patch.dict(os.environ, env), _Core() as core:
            with self.assertRaisesRegex(ki_core.ToolError, "HTTP 404"):
                self.plugin.call("triage_error", {"sentry": "999"}, None, core)
            with self.assertRaisesRegex(ki_core.ToolError, "issue id"):
                self.plugin.call("triage_error", {"sentry": "not an issue"}, None, core)
        with mock.patch.dict(os.environ, {"KI_SENTRY_URL": "", "KI_SENTRY_TOKEN": ""}), _Core() as core:
            with self.assertRaisesRegex(ki_core.ToolError, "KI_SENTRY_URL"):
                self.plugin.call("triage_error", {"sentry": "4567"}, None, core)

    def test_jira_key(self):
        env = {"KI_JIRA_URL": self.base, "KI_JIRA_TOKEN": "me@example.com:tok"}
        with mock.patch.dict(os.environ, env), _Core() as core:
            out = self.plugin.call("triage_ticket", {"jira": "https://acme.atlassian.net/browse/SHOP-12"}, None, core)
        path, auth = _Fake.seen[0]
        self.assertTrue(path.startswith("/rest/api/2/issue/SHOP-12?fields="))
        self.assertTrue(auth.startswith("Basic "))
        self.assertIn("Ticket: SHOP-12: Order cannot be created", out)
        self.assertIn("1. POST /orders", out)
        with mock.patch.dict(os.environ, {**env, "KI_JIRA_TOKEN": "pat123"}), _Core() as core:
            self.plugin.call("triage_ticket", {"jira": "SHOP-12"}, None, core)
        self.assertEqual(_Fake.seen[-1][1], "Bearer pat123")


    # --- whose issue it is (KI_TRIAGE_PROJECTS) ---
    def _err(self, tool, args, allowed, env):
        with mock.patch.dict(os.environ, env), _Core() as core:
            with self.assertRaises(ki_core.ToolError) as cm:
                self.plugin.call(tool, args, allowed, core)
        return str(cm.exception)

    def test_limited_caller_needs_a_project_map_to_fetch(self):
        env = {"KI_SENTRY_URL": self.base, "KI_SENTRY_TOKEN": "t", "KI_JIRA_URL": self.base, "KI_JIRA_TOKEN": "p",
               "KI_TRIAGE_PROJECTS": ""}
        self.assertIn("KI_TRIAGE_PROJECTS", self._err("triage_error", {"sentry": "4567"}, {"api"}, env))
        self.assertIn("KI_TRIAGE_PROJECTS", self._err("triage_ticket", {"jira": "SHOP-12"}, {"api"}, env))
        self.assertEqual(_Fake.seen, [])                       # refused before any request
        with mock.patch.dict(os.environ, env), _Core() as core:  # pasted text works for everyone
            self.assertIn("api:OrderService.run()",
                          self.plugin.call("triage_error", {"text": json.dumps(SENTRY_EVENT)}, {"api"}, core))
            # a grant of every project needs no map
            self.assertIn("api:OrderService.run()",
                          self.plugin.call("triage_error", {"sentry": "4567"}, ki_core.AllProjects({"api"}), core))

    def test_an_issue_of_another_project_reads_as_missing(self):
        env = {"KI_SENTRY_URL": self.base, "KI_SENTRY_TOKEN": "t", "KI_JIRA_URL": self.base, "KI_JIRA_TOKEN": "p",
               "KI_TRIAGE_PROJECTS": "sentry:acme/shop-api=api; jira:SHOP=api"}
        with mock.patch.dict(os.environ, env), _Core() as core:
            out = self.plugin.call("triage_error", {"sentry": "4567"}, {"api"}, core)
            self.assertIn("1. api:OrderService.run()", out)
            self.assertIn("Ticket: SHOP-12", self.plugin.call("triage_ticket", {"jira": "SHOP-12"}, {"api"}, core))
        forbidden = self._err("triage_error", {"sentry": "4567"}, {"web"}, env)
        missing = self._err("triage_error", {"sentry": "999"}, {"web"}, env)
        self.assertEqual(forbidden, missing)
        _Fake.seen.clear()
        forbidden = self._err("triage_ticket", {"jira": "SHOP-12"}, {"web"}, env)
        missing = self._err("triage_ticket", {"jira": "NOPE-1"}, {"web"}, env)
        self.assertEqual(forbidden, missing)
        self.assertNotIn("Order cannot be created", forbidden)

    def test_sentry_projects_are_named_with_their_organization(self):
        """The same project slug in two organizations: the map names organization and project, and the issue's
        organization is checked by Sentry (an organization-scoped request) and in its answer."""
        env = {"KI_SENTRY_URL": self.base, "KI_SENTRY_TOKEN": "t",
               "KI_TRIAGE_PROJECTS": "sentry:acme/shop-api=api; sentry:other/shop-api=web; sentry:liar/shop-api=admin"}
        with mock.patch.dict(os.environ, env), _Core() as core:
            self.assertIn("1. api:OrderService.run()", self.plugin.call("triage_error", {"sentry": "4567"}, {"api"}, core))
        missing = self._err("triage_error", {"sentry": "999"}, {"web"}, env)
        self.assertEqual(self._err("triage_error", {"sentry": "4567"}, {"web"}, env), missing)    # other org
        self.assertEqual(self._err("triage_error", {"sentry": "4567"}, {"admin"}, env), missing)  # answer's org
        _Fake.seen.clear()
        self._err("triage_error", {"sentry": "4567"}, {"web"}, env)
        self.assertEqual([p for p, _ in _Fake.seen], ["/api/0/organizations/other/issues/4567/"])

    def test_a_bare_sentry_slug_needs_ki_sentry_org(self):
        env = {"KI_SENTRY_URL": self.base, "KI_SENTRY_TOKEN": "t", "KI_TRIAGE_PROJECTS": "sentry:shop-api=api"}
        self.assertIn("KI_SENTRY_ORG", self._err("triage_error", {"sentry": "4567"}, {"api"}, env))
        with mock.patch.dict(os.environ, {**env, "KI_SENTRY_ORG": "acme"}), _Core() as core:
            self.assertIn("1. api:OrderService.run()", self.plugin.call("triage_error", {"sentry": "4567"}, {"api"}, core))
        missing = self._err("triage_error", {"sentry": "999"}, {"api"}, {**env, "KI_SENTRY_ORG": "other"})
        self.assertEqual(self._err("triage_error", {"sentry": "4567"}, {"api"}, {**env, "KI_SENTRY_ORG": "other"}),
                         missing)

    def test_the_issue_maps_only_onto_its_own_projects(self):
        """A caller who sees api and web, asking about an issue of web: frames are not mapped into api even
        when the paths would match there."""
        env = {"KI_SENTRY_URL": self.base, "KI_SENTRY_TOKEN": "t", "KI_TRIAGE_PROJECTS": "sentry:acme/shop-api=web"}
        with mock.patch.dict(os.environ, env), _Core() as core:
            out = self.plugin.call("triage_error", {"sentry": "4567"}, {"api", "web"}, core)
        self.assertNotIn("api:OrderService", out)
        self.assertNotIn("throw new", out)

    # --- the connection itself ---
    def test_https_only_except_this_machine(self):
        for url in ("http://sentry.example.com", "ftp://sentry.example.com", "sentry.example.com"):
            with self.subTest(url=url):
                err = self._err("triage_error", {"sentry": "4567"}, None, {"KI_SENTRY_URL": url, "KI_SENTRY_TOKEN": "t"})
                self.assertIn("https://", err)
        self.assertIn("https://", self._err("triage_ticket", {"jira": "SHOP-12"}, None,
                                            {"KI_JIRA_URL": "http://jira.example.com", "KI_JIRA_TOKEN": "t"}))

    def test_redirects_keep_scheme_host_and_port(self):
        import urllib.error
        import urllib.request
        h = self.plugin._SameHost()
        req = urllib.request.Request("https://sentry.example.com/api/0/issues/1/", headers={"Authorization": "x"})
        for new in ("http://sentry.example.com/api/0/issues/1/", "https://sentry.example.com:8443/x",
                    "https://evil.example.com/x"):
            with self.subTest(new=new), self.assertRaises(urllib.error.HTTPError):
                h.redirect_request(req, None, 302, "Found", {}, new)
        ok = h.redirect_request(req, None, 302, "Found", {}, "https://sentry.example.com:443/api/0/issues/1/x")
        self.assertIsNotNone(ok)

    def test_a_dripping_server_meets_a_total_deadline(self):
        import time
        with mock.patch.object(self.plugin, "FETCH_TIMEOUT", 1):
            t0 = time.monotonic()
            with _Core() as core, self.assertRaisesRegex(ki_core.ToolError, "within"):
                self.plugin._fetch_json(self.base + "/drip/", "Bearer t", "Sentry", core)
            self.assertLess(time.monotonic() - t0, 4)


    def test_the_sentry_lookup_has_one_deadline_across_organizations(self):
        """Many mapped organizations that each answer slowly: the whole Sentry lookup still ends within one
        FETCH_TIMEOUT, not one per organization."""
        import time
        orgs = "; ".join(f"sentry:slow{i}/shop-api=api" for i in range(5))
        env = {"KI_SENTRY_URL": self.base, "KI_SENTRY_TOKEN": "t", "KI_TRIAGE_PROJECTS": orgs}
        with mock.patch.object(self.plugin, "FETCH_TIMEOUT", 1):
            t0 = time.monotonic()
            err = self._err("triage_error", {"sentry": "4567"}, {"api"}, env)
            took = time.monotonic() - t0
        self.assertIn("within", err)
        self.assertLess(took, 1.8)
        self.assertLess(len(_Fake.seen), 5)


class Packaging(unittest.TestCase):
    def test_paid_add_on(self):
        import plugins
        with open(os.path.join(ADDON, "plugin.py"), encoding="utf-8") as f:
            self.assertTrue(plugins._BSL_FLAG.search(f.read()))
        self.assertEqual({t["name"] for t in load().TOOLS}, {"triage_error", "triage_ticket"})


if __name__ == "__main__":
    unittest.main()
