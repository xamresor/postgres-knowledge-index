#!/usr/bin/env python3
"""bin/plugins.py: an external add-on folder is found, switched on like any add-on, its tools join the
core's list and answer through the core (paging, access, validation), and a broken one is skipped."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import textwrap
import unittest

from _kitest import BIN

PLUGIN = textwrap.dedent('''
    NAME = "hello"
    DESCRIPTION = "says hello"
    TOOLS = [{"name": "hello", "description": "greet",
              "inputSchema": {"type": "object", "properties": {"who": {"type": "string"}}, "required": ["who"]}}]

    def call(name, args, allowed, core):
        return f"hello {args['who']} from {sorted(allowed) if allowed is not None else 'all'}"

    def build(core):
        open(core.paths.data_home() / "built.txt", "w").write("ok")
''')

PROBE = textwrap.dedent('''
    import json, sys
    sys.path.insert(0, sys.argv[1])
    import ki_core
    names = [t["name"] for t in ki_core.tools()]
    out = {"listed": "hello" in names}
    if out["listed"]:
        out["answer"] = ki_core.call_tool("hello", {"who": "ann"}, {"api"})
        try:
            ki_core.call_tool("hello", {})
        except ki_core.ToolError as e:
            out["error"] = str(e)
        out["paged"] = "page" in ki_core.TOOLS_BY_NAME["hello"]["inputSchema"]["properties"]
    print(json.dumps(out))
''')


class Plugins(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        src = os.path.join(self.home, "src", "hello")
        os.makedirs(src)
        with open(os.path.join(src, "plugin.py"), "w") as f:
            f.write(PLUGIN)
        os.makedirs(os.path.join(self.home, "plugins"))
        os.symlink(src, os.path.join(self.home, "plugins", "hello"))
        self.env = {**os.environ, "KI_HOME": self.home}
        self.env.pop("KI_ADDONS", None)

    def probe(self, addons: str | None):
        env = dict(self.env)
        if addons is not None:
            env["KI_ADDONS"] = addons
        p = subprocess.run([sys.executable, "-c", PROBE, BIN], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        import json
        return json.loads(p.stdout.strip().splitlines()[-1])

    def test_two_threads_load_one_module(self):
        slow = os.path.join(self.home, "slow")
        os.makedirs(slow)
        with open(os.path.join(slow, "plugin.py"), "w") as f:
            f.write("import time\ntime.sleep(0.2)\n")
        sys.path.insert(0, BIN)
        import plugins
        plugins._loaded.pop("slow", None)
        self.addCleanup(plugins._loaded.pop, "slow", None)
        got = []
        threads = [threading.Thread(target=lambda: got.append(plugins.load("slow", slow))) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len({id(m) for m in got}), 1)

    def test_off_until_switched_on(self):
        self.assertFalse(self.probe("")["listed"])

    def test_on_answers_through_the_core(self):
        out = self.probe("hello")
        self.assertTrue(out["listed"])
        self.assertEqual(out["answer"], "hello ann from ['api']")
        self.assertIn("'who' is required", out["error"])
        self.assertTrue(out["paged"])

    def test_build_hook_and_a_broken_plugin(self):
        os.makedirs(os.path.join(self.home, "plugins", "broken"))
        with open(os.path.join(self.home, "plugins", "broken", "plugin.py"), "w") as f:
            f.write("raise RuntimeError('boom')\n")
        env = {**self.env, "KI_ADDONS": "hello,broken"}
        p = subprocess.run([sys.executable, os.path.join(BIN, "plugins.py"), "build"], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("plugin broken failed to load", p.stderr)
        with open(os.path.join(self.home, "built.txt")) as f:
            self.assertEqual(f.read(), "ok")

    def test_addon_list_shows_plugins(self):
        p = subprocess.run([sys.executable, os.path.join(BIN, "addons.py"), "list"], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertIn("hello", p.stdout)



class CallHooks(unittest.TestCase):
    """emit_call runs in the tool request: a stuck on_call listener must not hold the request."""

    def test_a_stuck_listener_does_not_block_the_call_and_a_quick_one_still_sees_it_at_once(self):
        import time
        import types
        from unittest import mock
        import plugins
        gate = threading.Event()
        self.addCleanup(gate.set)
        seen = []
        stuck = types.SimpleNamespace(NAME="stuck", on_call=lambda store, call: gate.wait(30))
        quick = types.SimpleNamespace(NAME="quick", on_call=lambda store, call: seen.append(call["n"]))
        with mock.patch.object(plugins, "hooks", lambda attr: [stuck, quick]):
            start = time.monotonic()
            for n in range(40):
                plugins.emit_call("usage", {"n": n})
            took = time.monotonic() - start
            self.assertEqual(seen, list(range(40)))          # the quick listener got each call before return
        self.assertLess(took, 1.0)


    def test_a_listener_that_exits_keeps_getting_calls(self):
        import time
        import types
        from unittest import mock
        import plugins
        seen = []

        def on_call(store, call):
            if call["n"] == 0:
                raise SystemExit(3)
            seen.append(call["n"])

        mod = types.SimpleNamespace(NAME="exits", on_call=on_call)
        with mock.patch.object(plugins, "hooks", lambda attr: [mod]):
            for n in range(3):
                plugins.emit_call("usage", {"n": n})
            deadline = time.monotonic() + 2
            while seen != [1, 2] and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(seen, [1, 2])


if __name__ == "__main__":
    unittest.main()
