#!/usr/bin/env python3
"""Every module has a switch, and every switch says how far it is proven.

The inventory: each tool the server can list (core and add-ons), each add-on, and each optional behaviour of the
server that acts without being asked. A new one without a switch or without a status fails here.
"""
from __future__ import annotations

import contextlib
import glob
import importlib.machinery
import importlib.util
import io
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from _kitest import BIN

import addons
import admin
import ki_core
import mcp_skills
import mcp_tasks
import plugins
import surface
import tuning
from test_tuning_wired import Home

ROOT = os.path.dirname(BIN)
STATUSES = ("stable", "experimental")


def server(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_") + "_switches", os.path.join(BIN, name))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


def plugin_folders() -> dict[str, str]:
    """name -> folder of every add-on of this repository that is a plugin."""
    return {os.path.basename(os.path.dirname(p)): os.path.dirname(p)
            for at in ("addons", "contrib") for p in sorted(glob.glob(os.path.join(ROOT, at, "*", "plugin.py")))}


def load(name):
    spec = importlib.util.spec_from_file_location(f"ki_switches_{name.replace('-', '_')}",
                                                  os.path.join(plugin_folders()[name], "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, plugin_folders()[name])
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(plugin_folders()[name])
    return mod


class Server(Home):
    """A server where every tool of the core and of the repository's add-ons can answer."""

    def setUp(self):
        super().setUp()
        tools = list(ki_core.TOOLS)
        self.patch(ki_core, "TOOLS", tools)
        self.patch(ki_core, "PLUGIN_TOOLS", dict(ki_core.PLUGIN_TOOLS))
        self.patch(ki_core, "LEDGER_TOOLS", set(ki_core.LEDGER_TOOLS))
        self.patch(ki_core, "_refresh_projects", lambda: None)
        self.patch(ki_core, "_local_code", lambda: True)
        self.patch(addons, "tool_on", lambda tool: True)
        self.patch(addons, "on", lambda name: True)
        self.mods = [load(n) for n in plugin_folders()]
        for mod in self.mods:
            for t in getattr(mod, "TOOLS", []):
                ki_core.register_plugin_tool(mod, t)
        self.patch(plugins, "hooks", lambda attr: [m for m in self.mods if getattr(m, attr, None)])
        self.patch(ki_core, "TOOLS_BY_NAME", {t["name"]: t for t in tools})
        self.names = [t["name"] for t in tools]

    def patch(self, *args):
        p = mock.patch.object(*args)
        p.start()
        self.addCleanup(p.stop)

    def holds(self, **blocks):
        """The projects of the server: name -> its block."""
        self.patch(ki_core, "PROJECTS", {n: [] for n in blocks})
        self.patch(ki_core, "_project_blocks", lambda cfg=None: [{"name": n, **b} for n, b in blocks.items()])
        self.patch(surface, "doc_types", lambda projects: {})

    def listed(self) -> set[str]:
        return {t["name"] for t in ki_core.tools()}


CODE, DOCS = {"code": "/x"}, {"docs": "/y"}


class EveryTool(Server):
    def test_each_tool_can_be_switched_off(self):
        self.assertIn("docs_filter", self.names)       # the add-ons are in the inventory
        self.assertIn("triage_error", self.names)
        for name in self.names:
            if name == "version":
                continue
            with self.subTest(name), mock.patch.dict(os.environ, {"KI_TOOLS_OFF": f"other, {name}"}):
                self.assertNotIn(name, self.listed())
                with self.assertRaisesRegex(ki_core.ToolError, "KI_TOOLS_OFF"):
                    ki_core.call_tool(name, {})

    def test_the_instructions_do_not_name_a_tool_that_is_off(self):
        for blocks in ({"shop": CODE}, {"contracts": DOCS}, {"shop": CODE, "contracts": DOCS}):
            self.holds(**blocks)
            for text in ("standard", "cheap"):
                for name in self.names:
                    env = {"KI_TOOLS_OFF": name, "KI_DOCS_INSTRUCTIONS": text, "KI_DOCS_SCAN": "on"}
                    with self.subTest(name, blocks=sorted(blocks), text=text), mock.patch.dict(os.environ, env):
                        if name != "version":
                            said = ki_core.instructions()
                            self.assertNotRegex(said.replace("free question -> search (domain", "-> search (domain"),
                                                rf"(-> |, |then |with |or ){name}\b")
                            self.assertNotIn("; .", said)

    def test_nothing_off_changes_no_text(self):
        self.holds(shop=CODE)
        said = ki_core.instructions()
        self.assertIn("First look at an unknown project -> repo_map. Which tool: an endpoint and who calls it -> "
                      "contracts_search (fast, the best first step); one symbol", said)
        self.assertIn("how A reaches B -> graph_routes (several ways, with the routes they cross) or graph_path (one "
                      "shortest); ", said)
        self.assertIn("a free question -> search (domain docs, code or both). Trust tag", said)

    def test_everything_off_is_still_a_text(self):
        for blocks in ({"shop": CODE}, {"contracts": DOCS}, {"shop": CODE, "contracts": DOCS}):
            self.holds(**blocks)
            with mock.patch.dict(os.environ, {"KI_TOOLS_OFF": ",".join(self.names)}):
                self.assertEqual(self.listed(), {"version"})
                self.assertNotIn("Which tool: .", ki_core.instructions())

    def test_version_stays(self):
        with mock.patch.dict(os.environ, {"KI_TOOLS_OFF": "version"}):
            self.assertIn("version", self.listed())
            self.assertIn("ki", ki_core.call_tool("version", {}).lower())
            self.assertTrue(any("version" in p for p in tuning.server_problems()))

    def test_batch_cannot_call_a_tool_that_is_off(self):
        with mock.patch.dict(os.environ, {"KI_TOOLS_OFF": "problems"}):
            self.assertIn("KI_TOOLS_OFF", ki_core.call_tool("batch", {"calls": [{"tool": "problems", "args": {}}]}))

    def test_grep_off_lists_docs_grep_instead(self):
        with mock.patch.dict(os.environ, {"KI_TOOLS_OFF": "grep"}):
            self.assertIn("docs_grep", self.listed())
        with mock.patch.dict(os.environ, {"KI_TOOLS_OFF": "grep,docs_grep"}):
            self.assertFalse({"grep", "docs_grep"} & self.listed())

    def test_the_usage_tool_of_ki_http(self):
        http = server("ki-http")
        self.assertIn("usage", [t["name"] for t in http._extra_tools()])
        with mock.patch.dict(os.environ, {"KI_TOOLS_OFF": "usage"}):
            self.assertEqual(http._extra_tools(), ())
            self.assertNotIn("usage", [t["name"] for t in http.Handler._admin_tools()])
            self.assertEqual(tuning.server_problems(), [])


class UnknownNames(Home):
    def test_an_unknown_name_is_an_error_of_ki_settings(self):
        with mock.patch.dict(os.environ, {"KI_TOOLS_OFF": "serch, problems"}):
            [line] = tuning.server_problems()
            self.assertIn("KI_TOOLS_OFF", line)
            self.assertIn("serch", line)
            with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(tuning.main(["check"]), 1)
            self.assertIn("serch", err.getvalue())
        self.assertEqual(tuning.server_problems(), [])

    def test_it_does_not_stop_a_build(self):
        with mock.patch.dict(os.environ, {"KI_TOOLS_OFF": "serch"}):
            self.assertEqual(tuning.problems(), [])

    def test_the_tool_of_an_add_on_that_is_off_is_known(self):
        with mock.patch.dict(os.environ, {"KI_TOOLS_OFF": "docs_filter,run_code", "KI_ADDONS": "none"}):
            self.assertEqual(tuning.server_problems(), [])

    def test_a_server_warns_and_starts(self):
        env = {**os.environ, "KI_TOOLS_OFF": "serch", "KI_WARM": "0"}
        ask = '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}\n'
        p = subprocess.run([sys.executable, os.path.join(BIN, "ki-mcp")], input=ask, env=env, text=True,
                           capture_output=True, timeout=60)
        self.assertIn('"tools"', p.stdout)
        self.assertRegex(p.stderr, r"warning: .*KI_TOOLS_OFF.*serch")

    def test_the_http_servers_warn_too(self):
        for name in ("ki-http", "ki_api.py"):
            with open(os.path.join(BIN, name), encoding="utf-8") as f:
                self.assertIn("tuning.warn_server(", f.read(), name)


class EverySetting(unittest.TestCase):
    def test_a_switch_has_a_status_and_a_reason(self):
        for key, t in tuning.REGISTRY.items():
            if t.kind in ("onoff", "switch", "choice"):
                self.assertIn(t.status, STATUSES, key)
                self.assertGreater(len(t.why), 20, key)
                self.assertNotIn("\n", t.why, key)
            else:
                self.assertEqual((t.status, t.why), ("", ""), key)

    def test_the_statuses_the_owner_set(self):
        for key in ("docs_scan", "http_progress", "mcp_tasks", "scan_cards", "docs_brief", "docs_check",
                    "docs_instructions"):
            self.assertEqual(tuning.REGISTRY[key].status, "experimental", key)

    def test_show_marks_the_experimental_values_that_are_on(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_BRIEF": "on", "KI_DOCS_SCAN": "off"}):
            rows = {line.split()[0]: line for line in tuning.show().splitlines()[2:]}
        self.assertIn("experimental", rows["docs_brief"])
        self.assertNotIn("experimental", rows["docs_scan"])
        self.assertNotIn("experimental", rows["extract"])
        with mock.patch.dict(os.environ, {"KI_DOCS_INSTRUCTIONS": "standard"}):
            self.assertNotRegex(tuning.show(), r"(?m)^docs_instructions .*experimental")
        with mock.patch.dict(os.environ, {"KI_DOCS_INSTRUCTIONS": "cheap"}):
            self.assertRegex(tuning.show(), r"(?m)^docs_instructions .*experimental")


class EveryAddon(unittest.TestCase):
    def all(self):
        return sorted({*addons.ADDONS, *plugin_folders()})

    def test_each_has_a_status_and_a_reason(self):
        for name in self.all():
            status, why = addons.status(name)
            self.assertIn(status, STATUSES, name)
            self.assertGreater(len(why), 20, name)
        self.assertEqual(addons.status("docs-cards")[0], "experimental")

    def test_the_status_of_a_plugin_is_in_its_own_file(self):
        for name in plugin_folders():
            mod = load(name)
            self.assertEqual((mod.STATUS, mod.WHY), addons.status(name), name)
            self.assertNotIn(name, addons.CORE_STATUS, name)

    def test_each_can_be_switched(self):
        for name in self.all():      # a plugin outside SHIPPED is known once it is installed
            self.assertTrue(name in addons.ADDONS or name in plugin_folders(), name)
        with mock.patch.dict(os.environ, {"KI_ADDONS": "none"}):
            self.assertEqual(addons.enabled(), set())

    def test_the_list_and_the_admin_page_mark_the_experimental_ones(self):
        with mock.patch.dict(os.environ, {"KI_ADDONS": "none"}):
            out = subprocess.run([sys.executable, os.path.join(BIN, "addons.py"), "list"], text=True,
                                 capture_output=True, timeout=60, env=dict(os.environ)).stdout
            page = admin.settings_page("", "x")
        page = page if isinstance(page, str) else page.decode("utf-8")
        for name in addons.ADDONS:
            trial = addons.status(name)[0] == "experimental"
            self.assertEqual("[experimental]" in re.search(rf"(?m)^{name} .*$", out).group(0), trial, name)
            row = re.search(rf"<tr><td><code>{name}</code>.*?</tr>", page, re.S).group(0)
            self.assertEqual("experimental: " in row, trial, name)

    def test_a_plugin_that_says_nothing(self):
        self.assertEqual(addons.status("no-such-add-on"), ("", ""))


# What the server does without being asked, and its switch: a setting of the registry, an env variable of
# tuning.ENV_SWITCHES, or a line of tuning.NO_SWITCH that says why there is none.
BEHAVIOURS = {
    "the check that says not found": "docs_refuse",
    "a word no document holds makes the answer weak": "KI_REFUSE_UNKNOWN",
    "the note that a rebuild is needed": "rebuild_note",
    "the tool list follows the content": "tools_by_content",
    "text of PDF, office files and mails": "extract",
    "OCR of scans": "ocr",
    "rows of tables": "table_rows",
    "documents inside the code": "in_code_docs",
    "skills over MCP": "mcp_skills",
    "tasks for long calls": "mcp_tasks",
    "progress on an open request": "http_progress",
    "the list of a topic from the cards": "scan_cards",
    "a pass over the documents": "docs_scan",
    "the map of a repository in the docs index": "KI_MAP",
    "names of local files in answers": "KI_LOCAL_PATHS",
    "words that lead from docs to code": "KI_DOC_BRIDGE",
    "warm workers": "KI_WARM",
    "rebuild from the admin page": "KI_REBUILD",
    "a build when a folder changes": "KI_REFRESH_FOLDERS",
    "ki feedback to the author": "KI_FEEDBACK_URL",
    "edges from the contract docs": "KI_CONTRACT_EDGES",
    "a restart of the embedder after a build": "embed_release",
    "a receipt with an answer": "KI_RECEIPT_KEY",
    "sources of an answer in _meta": "provenance",
    "the usage counts and the log of calls": "usage log",
    "removal of secrets and of invisible characters": "cleaning",
    "access checks, the code guard and the audit log": "access",
}


class EveryBehaviour(unittest.TestCase):
    def test_each_has_a_switch_or_a_reason(self):
        env = {s.env: s for s in tuning.ENV_SWITCHES}
        none = dict(tuning.NO_SWITCH)
        for what, switch in BEHAVIOURS.items():
            with self.subTest(what):
                self.assertTrue(switch in tuning.REGISTRY or switch in env or switch in none, switch)
        self.assertEqual({s for s in BEHAVIOURS.values() if s in none}, set(none))

    def test_an_env_switch_has_a_status_and_is_read(self):
        source = "".join(Path(p).read_text(encoding="utf-8", errors="replace")
                         for p in glob.glob(os.path.join(BIN, "*")) if os.path.isfile(p) and not p.endswith("tuning.py"))
        for s in tuning.ENV_SWITCHES:
            self.assertIn(s.status, STATUSES, s.env)
            self.assertGreater(len(s.why), 20, s.env)
            self.assertIn(s.env, source)
            self.assertNotIn(s.env, {t.env for t in tuning.REGISTRY.values()})

    # Read as on or off, and not a behaviour that acts unasked: access and sign-in (they guard), a setting of a
    # test, of one command or of a sandbox.
    OTHER = {"KI_NO_SOURCE", "KI_TEST_GUARD", "KI_METRICS", "KI_HOST_ACCESS", "KI_SANDBOX_STRICT", "KI_AUDIT_ARGS",
             "KI_OAUTH", "KI_SERVER", "KI_FORCE", "KI_SYNC_DUE"}

    def test_a_new_env_switch_is_in_the_inventory(self):
        """An env variable the code compares with on, off, 0 or 1 is a switch: it belongs to the registry or to
        ENV_SWITCHES."""
        known = {t.env for t in tuning.REGISTRY.values()} | {s.env for s in tuning.ENV_SWITCHES} | self.OTHER
        found = set()
        for path in glob.glob(os.path.join(BIN, "*")) + glob.glob(os.path.join(ROOT, "addons", "*", "*.py")):
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.lstrip().startswith(("#", "*")):
                        continue
                    found |= set(re.findall(r"(KI_[A-Z_]+)\"[^=!]*?(?:==|!=|\bin\b) *\(?\"(?:0|1|on|off)\"", line))
                    found |= set(re.findall(r"\$\{?(KI_[A-Z_]+)(?::-[a-z0-9]*)?\}?\" *!?= *\"?(?:0|1|on|off)\b", line))
        self.assertGreater(len(found), 5)
        self.assertEqual(found - known, set())


class TheBehaviours(Home):
    """The switches added with this inventory do what they say."""

    def test_docs_refuse(self):
        out = {"judged": 0}

        def judge(*a, **kw):
            out["judged"] += 1
            return "judged"
        with mock.patch.object(ki_core, "_docs_scoped", lambda *a: ("", "plain")), \
                mock.patch.object(ki_core, "_judge", judge):
            ki_core.search_docs({"q": "x"}, paths=False)
            self.assertEqual(out["judged"], 1)
            with mock.patch.dict(os.environ, {"KI_DOCS_REFUSE": "off"}):
                self.assertEqual(ki_core.search_docs({"q": "x"}, paths=False), "plain")
                self.assertEqual(out["judged"], 1)
                ki_core.search_docs({"q": "x", "refuse": True}, paths=False)      # the call decides
                self.assertEqual(out["judged"], 2)

    def test_rebuild_note(self):
        with mock.patch.object(tuning, "_stale", lambda p: [("chunking", "qmd", "sections")]):
            self.assertIn("rebuild needed", tuning.stale_note(["ki-a"]))
            with mock.patch.dict(os.environ, {"KI_REBUILD_NOTE": "off"}):
                self.assertEqual(tuning.stale_note(["ki-a"]), "")

    def test_skills_over_mcp(self):
        self.assertIn("extensions", mcp_skills.capabilities())
        with mock.patch.dict(os.environ, {"KI_MCP_SKILLS": "off"}):
            self.assertEqual(mcp_skills.capabilities(), {})
            self.assertEqual(mcp_skills.list_result()["skills"], [])
            with self.assertRaises(mcp_skills.SkillError):
                mcp_skills.handle("skills/get", {"uri": "skill://ki/SKILL.md"})

    def test_ocr_off_reads_no_picture_and_drops_its_text(self):
        folder, into = os.path.join(self.home, "src"), os.path.join(self.home, "out")
        os.makedirs(folder)
        with open(os.path.join(folder, "scan.png"), "wb") as f:
            f.write(b"\x89PNG\r\n")
        tools = os.path.join(self.home, "tools")
        os.makedirs(tools)
        with open(os.path.join(tools, "tesseract"), "w") as f:
            f.write("#!/bin/sh\necho 'the words of the picture'\n")
        os.chmod(os.path.join(tools, "tesseract"), 0o755)

        def run(**env):
            return subprocess.run([sys.executable, os.path.join(BIN, "extract"), "--into", into, "--root", folder,
                                   os.path.join(folder, "scan.png")], text=True, capture_output=True, timeout=60,
                                  env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", **env})
        kept = os.path.join(into, "scan.png.md")
        run()
        self.assertTrue(os.path.isfile(kept))
        out = run(KI_OCR="off")
        self.assertIn("KI_OCR", out.stderr)
        self.assertFalse(os.path.exists(kept))
        run()
        self.assertTrue(os.path.isfile(kept))


class ThePass(Server):
    """docs_scan is off by default (KI_DOCS_SCAN)."""

    def test_the_default_is_off(self):
        self.assertEqual(tuning.value("docs_scan"), "off")
        with mock.patch.dict(os.environ, {"KI_DOCS_SCAN": "maybe"}):      # a slip of the pen starts no pass
            self.assertEqual(tuning.value("docs_scan"), "off")

    def test_off_it_is_not_listed_and_nothing_names_it(self):
        self.assertIn("docs_filter", self.listed())
        self.assertNotIn("docs_scan", self.listed())
        for blocks in ({"shop": CODE}, {"contracts": DOCS}, {"shop": CODE, "contracts": DOCS}):
            self.holds(**blocks)
            for text in ("standard", "cheap"):
                for brief in ("on", "off"):
                    with mock.patch.dict(os.environ, {"KI_DOCS_INSTRUCTIONS": text, "KI_DOCS_BRIEF": brief}):
                        said = ki_core.instructions() + "".join(t["description"] for t in ki_core.tools())
                        self.assertIn("docs_filter", said)
                        self.assertNotIn("docs_scan", said)
        self.assertNotIn("docs_scan", load("docs-cards").DESCRIPTION + addons.ADDONS["docs-cards"])

    def test_on_it_is_there_as_before(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_SCAN": "on"}):
            self.assertIn("docs_scan", self.listed())
            self.holds(shop=CODE)
            self.assertIn("clause the cards do not name -> docs_scan (a long pass: when it still runs, call again once); ",
                          ki_core.instructions())

    def test_a_call_names_the_switch(self):
        with self.assertRaisesRegex(ki_core.ToolError, "KI_DOCS_SCAN=on"):
            ki_core.call_tool("docs_scan", {"topic": "x"})
        with self.assertRaisesRegex(ki_core.ToolError, "KI_DOCS_SCAN=on"):      # also past the core's own check
            load("docs-cards").call("docs_scan", {"topic": "x"}, None, ki_core)

    def test_the_tasks_name_the_switch(self):
        caps = {mcp_tasks.CLIENT_CAPS: {"extensions": {mcp_tasks.EXT: {}}}}

        def handle(msg):
            return {"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {}}}
        for method in mcp_tasks.METHODS:
            got = mcp_tasks.answer({"jsonrpc": "2.0", "id": 1, "method": method,
                                    "params": {"taskId": "x", "_meta": caps}}, None, None, handle)
            self.assertEqual(got["error"]["code"], -32601)
            self.assertIn("KI_DOCS_SCAN=on", got["error"]["message"])
        ask = {"jsonrpc": "2.0", "id": 1, "method": "server/discover"}
        self.assertEqual(mcp_tasks.answer(ask, None, None, handle)["result"]["capabilities"], {})
        with mock.patch.dict(os.environ, {"KI_DOCS_SCAN": "on"}):
            self.assertIn(mcp_tasks.EXT, mcp_tasks.answer(ask, None, None, handle)["result"]["capabilities"]["extensions"])


class TheDocs(unittest.TestCase):
    def text(self, name):
        with open(os.path.join(ROOT, "docs", name), encoding="utf-8") as f:
            return f.read()

    def test_the_switches_table_is_generated(self):
        got = re.search(r"<!-- switches-table:start[^>]*-->\n(.*?)<!-- switches-table:end -->", self.text("tuning.md"), re.S)
        self.assertIsNotNone(got)
        self.assertEqual(got.group(1), tuning.switches_table(), "run `ki settings doc --write docs/tuning.md`")
        for name in [k for k, t in tuning.REGISTRY.items() if t.status] + [s.env for s in tuning.ENV_SWITCHES] \
                + [*addons.ADDONS, *plugin_folders()]:
            self.assertIn(f"| `{name}` |", got.group(1))

    def test_configuration_marks_the_experimental_ones(self):
        rows = dict(re.findall(r"(?m)^\| `(KI_[A-Z_]+)` \| [^|]* \| (.*) \|$", self.text("configuration.md")))
        for t in [t for t in tuning.REGISTRY.values() if t.status] + list(tuning.ENV_SWITCHES):
            if t.env in rows:
                self.assertEqual(rows[t.env].startswith("Experimental:"), t.status == "experimental", t.env)
        for key in ("docs_scan", "scan_cards", "docs_brief", "docs_check", "docs_instructions", "mcp_tasks",
                    "http_progress"):
            self.assertIn(tuning.REGISTRY[key].env, rows)

    def test_tools_md_marks_the_add_ons(self):
        text = self.text("tools.md")
        for name in addons.ADDONS:
            row = re.search(rf"(?m)^\| `{name}`.*$", text)
            self.assertIsNotNone(row, name)
            self.assertEqual("experimental" in row.group(0).lower(), addons.status(name)[0] == "experimental", name)


if __name__ == "__main__":
    unittest.main()
