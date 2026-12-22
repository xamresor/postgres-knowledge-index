"""An add-on switch tells the truth: the tools of a plugin are offered and answer only while their add-on is on, a
switch works in a running server both ways, and `needs_restart` names only what does need a restart."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

from _kitest import BIN

import addons

PLUGIN = '''
NAME = "hello"
TASKS = ("hello",)
TOOLS = [{"name": "hello", "description": "greet", "inputSchema": {"type": "object", "properties": {}}}]
def call(name, args, allowed, core):
    return "hello there"
'''

# A server process of its own: a tool that joined the list stays known for the life of the process.
PROBE = textwrap.dedent('''
    import json, os, sys
    sys.path.insert(0, sys.argv[1])
    import addons, ki_core, mcp_rpc, mcp_tasks
    tool, addon = sys.argv[2], sys.argv[3]

    def look():
        """Is the tool offered, what does a call say, what does the MCP layer say?"""
        try:
            said = ki_core.call_tool(tool, {})
        except ki_core.ToolError as e:
            said = f"error: {e}"
        reply = mcp_rpc.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": tool, "arguments": {}}},
                                       call=ki_core.call_tool, instructions=lambda: "", log=lambda line: None)
        entry = next((t for t in ki_core.tools() if t["name"] == tool), None)
        return {"listed": entry is not None, "said": said, "mcp": "result" in reply,
                "paged": "page_length" in (entry or {}).get("inputSchema", {}).get("properties", {})}

    steps = []
    for state in sys.argv[4]:
        addons.set_enabled(addon, state == "1")
        steps.append(look())
    print(json.dumps({"steps": steps, "restart": addons.needs_restart(addon)}))
''')


class SwitchInARunningServer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        folder = os.path.join(self.home, "plugins", "hello")
        os.makedirs(folder)
        with open(os.path.join(folder, "plugin.py"), "w") as f:
            f.write(PLUGIN)

    def probe(self, tool: str, addon: str, states: str) -> dict:
        env = {**os.environ, "KI_HOME": self.home}
        env.pop("KI_ADDONS", None)
        p = subprocess.run([sys.executable, "-c", PROBE, BIN, tool, addon, states], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        return json.loads(p.stdout.strip().splitlines()[-1])

    def check(self, tool: str, addon: str, answer: str):
        got = self.probe(tool, addon, "0101")
        self.assertFalse(got["restart"])
        for state, step in zip("0101", got["steps"], strict=True):
            with self.subTest(state=state):
                self.assertEqual(step["listed"], state == "1")
                self.assertEqual(step["paged"], state == "1")
                self.assertIn(answer if state == "1" else "unknown tool", step["said"])
        off = got["steps"][2]["said"]
        self.assertIn(f"'{addon}' add-on is off", off)       # known by now: the answer names the switch

    def test_a_plugin_comes_and_goes(self):
        self.check("hello", "hello", "hello there")

    def test_docs_cards_comes_and_goes(self):
        # on: the add-on itself answers (it needs Postgres, which this process has not)
        self.check("docs_filter", "docs-cards", "works in Postgres mode only")


class BrokenPlugins(unittest.TestCase):
    def test_one_bad_tool_does_not_cost_the_others(self):
        """Each plugin and each tool on its own; what is refused is said once, not at every call."""
        good = '{"name": "%s", "description": "d", "inputSchema": {"type": "object", "properties": {}}}'
        plugins = {"agood": f"[{good % 'agood'}]", "bnotools": "7", "cnames": '[{"description": "no name"}, "text"]',
                   "dhalf": '[{"name": "dbad", "description": "d", "inputSchema": "text"}, ' + good % "dgood" + "]",
                   "zgood": f"[{good % 'zgood'}]"}
        with tempfile.TemporaryDirectory() as home:
            for name, tools in plugins.items():
                os.makedirs(os.path.join(home, "plugins", name))
                with open(os.path.join(home, "plugins", name, "plugin.py"), "w") as f:
                    f.write(f"NAME = {name!r}\nTOOLS = {tools}\ndef call(name, args, allowed, core):\n    return 'hi'\n")
            code = ("import json, sys; sys.path.insert(0, sys.argv[1])\nimport ki_core\n"
                    "for _ in range(3): ki_core.known_tool('nothing_like_it')\n"
                    "ours = [n for n in ki_core.PLUGIN_TOOLS]\n"
                    "listed = {t['name'] for t in ki_core.tools()}\n"
                    "print(json.dumps([sorted(ours), sorted(listed & set(ours)), ki_core.call_tool('zgood', {})]))")
            env = {**os.environ, "KI_HOME": home, "KI_ADDONS": ",".join(plugins)}
            p = subprocess.run([sys.executable, "-c", code, BIN], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        good_ones = ["agood", "dgood", "zgood"]
        self.assertEqual(json.loads(p.stdout.splitlines()[-1]), [good_ones, good_ones, "hi"])
        said = [ln for ln in p.stderr.splitlines() if "not loaded" in ln]
        self.assertEqual(len(said), 4, p.stderr)
        for name in ("bnotools", "cnames", "dhalf"):
            self.assertTrue(any(name in ln for ln in said), said)

    def test_a_tool_with_the_name_of_another_module_is_said_once(self):
        """The core's own tool, or the tool of a plugin that was on before, keeps the name."""
        tool = '[{"name": "%s", "description": "d", "inputSchema": {"type": "object", "properties": {}}}]'
        with tempfile.TemporaryDirectory() as home:
            for name, tools in {"first": tool % "hello", "likecore": tool % "version", "second": tool % "hello"}.items():
                os.makedirs(os.path.join(home, "plugins", name))
                with open(os.path.join(home, "plugins", name, "plugin.py"), "w") as f:
                    f.write(f"NAME = {name!r}\nTOOLS = {tools}\ndef call(*a):\n    return {name!r}\n")
            code = ("import os, sys; sys.path.insert(0, sys.argv[1])\nimport ki_core\n"
                    "os.environ['KI_ADDONS'] = 'first,likecore,second'\n"
                    "for _ in range(3): ki_core.known_tool('nothing_like_it')\n"
                    "names = [t['name'] for t in ki_core.TOOLS]\n"
                    "print(ki_core.call_tool('hello', {}), names.count('hello'), names.count('version'), "
                    "'version' in ki_core.PLUGIN_TOOLS)")
            env = {**os.environ, "KI_HOME": home, "KI_ADDONS": "first"}
            p = subprocess.run([sys.executable, "-c", code, BIN], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        self.assertEqual(p.stdout.split(), ["first", "1", "1", "False"])
        said = [ln for ln in p.stderr.splitlines() if "not loaded" in ln]
        self.assertEqual(len(said), 2, p.stderr)
        self.assertIn("plugin likecore: tool 1 not loaded", said[0])
        self.assertIn("plugin second: tool 1 not loaded", said[1])

    def test_a_missing_license_is_named_and_not_the_switch(self):
        code = ("import os, sys; sys.path.insert(0, sys.argv[1])\nimport ki_core, license\n"
                "assert ki_core.tool_on('docs_filter')\n"
                "del os.environ['KI_LICENSE_PERSONAL']; license._forget()\n"
                "try: ki_core.call_tool('docs_filter', {})\n"
                "except ki_core.ToolError as e: print(e)")
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, "KI_HOME": home, "KI_ADDONS": "docs-cards", "KI_LICENSE_PERSONAL": "tester"}
            env.pop("KI_LICENSE", None)
            p = subprocess.run([sys.executable, "-c", code, BIN], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        self.assertIn("docs-cards needs a license", p.stdout)
        self.assertNotIn("add-on is off", p.stdout)


class WhoNeedsARestart(unittest.TestCase):
    def test_the_page_says_it_for_the_ones_that_do(self):
        import admin
        for name, restart in (("docs-cards", False), ("metrics", False), ("fast-routes", True)):
            with self.subTest(name):
                self.assertEqual(addons.needs_restart(name), restart)
                page = admin.settings_page("", "csrf").decode()
                row = page.split(f"<code>{name}</code>", 1)[1].split("</tr>", 1)[0]
                self.assertEqual("takes effect after a restart" in row, restart)


if __name__ == "__main__":
    unittest.main()
