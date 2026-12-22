"""What the server tells an agent: instructions and tool list composed from what the visible projects hold.

A bench run (2026-12-21) gave an agent the KI tools next to grep, SQL and another search tool, over a
folder of contracts. The server still said "Code knowledge base over several repos (a Laravel API and its
frontends)" and listed the graph, route and contract tools, none of which could answer there. The agent
made no KI search call in six runs out of six. So:

* a docs-only instance describes itself as a search over documents (how many, of which file types, taken
  from the index), names the document tools first and says nothing of routes, frontends or Laravel;
* a code instance keeps its text; a mixed one names both, briefly;
* tools that cannot answer for the visible projects are not listed, and a call to one says so in one line;
* `search` says in its first words what it searches here, so it is told apart from another `search`;
* the setting `tools_by_content` (KI_TOOLS_BY_CONTENT=off) lists everything as before.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import _kitest  # noqa: F401  (bin/ on the path)

import ki_core
import mcp_rpc
import surface

CODE_WORDS = ("Laravel", "route", "frontend", "repo_map", "contracts_search", "graph_")
HIDDEN_FOR_DOCS = {"graph_path", "graph_routes", "graph_explain", "graph_affected", "repo_map",
                   "contracts_search", "connections", "problems", "review_context"}


class Instance(unittest.TestCase):
    """A server whose config lists `blocks`; the documents per project come from `types`."""

    blocks: list[dict] = []
    types: dict[str, dict[str, int]] = {}

    def setUp(self):
        names = {b["name"]: [] for b in self.blocks}
        patches = [
            mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: [dict(b) for b in self.blocks]),
            mock.patch.object(ki_core, "PROJECTS", names),
            mock.patch.object(surface, "doc_types", lambda projects: {p: dict(self.types.get(p, {}))
                                                                      for p in projects}),
            mock.patch.object(ki_core, "_local_code", lambda: False),
            mock.patch.dict(os.environ, {"KI_TOOLS_BY_CONTENT": ""}),
        ]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)

    def names(self, projects=None) -> list[str]:
        return [t["name"] for t in ki_core.tools(projects)]


class DocsOnly(Instance):
    blocks = [{"name": "contracts", "docs": "/srv/contracts"}]
    types = {"contracts": {"md": 490, "pdf": 20}}

    def test_instructions_describe_a_document_search(self):
        text = ki_core.instructions()
        self.assertIn("510 documents", text)
        self.assertIn("490 Markdown", text)
        self.assertIn("20 PDF", text)
        self.assertIn("contracts", text)
        for word in CODE_WORDS:
            self.assertNotIn(word, text)
        # the document tools come first, search before docs_get
        self.assertLess(text.index("search"), text.index("docs_get"))
        self.assertLess(len(text), 700)       # paid on every turn: short

    def test_tools_that_cannot_answer_are_not_listed(self):
        names = self.names()
        self.assertFalse(HIDDEN_FOR_DOCS & set(names), names)
        self.assertEqual(names[:2], ["search", "docs_get"])
        self.assertIn("version", names)

    def test_search_says_what_it_searches(self):
        search = next(t for t in ki_core.tools() if t["name"] == "search")
        self.assertTrue(search["description"].startswith(
            "Search the 510 documents of project contracts (490 Markdown, 20 PDF) by meaning and by words"),
            search["description"])
        self.assertNotIn("classes and functions", search["description"])
        # the published schema is the core's: validation and other clients see the same arguments
        self.assertEqual(search["inputSchema"], ki_core.TOOLS_BY_NAME["search"]["inputSchema"])
        # the core list itself is not changed by a caller's view
        self.assertTrue(ki_core.TOOLS_BY_NAME["search"]["description"].startswith("A free question"))

    def test_docs_get_is_loaded_up_front(self):
        marked = {t["name"] for t in ki_core.tools() if (t.get("_meta") or {}).get("anthropic/alwaysLoad")}
        self.assertEqual(marked, {"search", "docs_get", "grep"})

    def test_a_hidden_tool_answers_with_one_line(self):
        with self.assertRaises(ki_core.ToolError) as caught:
            ki_core.call_tool("graph_explain", {"symbol": "X"})
        message = str(caught.exception)
        self.assertNotIn("\n", message)
        self.assertIn("documents", message)
        self.assertIn("search", message)

    def test_a_hidden_tool_answers_over_rpc_without_a_crash(self):
        answer = mcp_rpc.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "contracts_search", "arguments": {"query": "x"}}},
            call=lambda name, args: ki_core.call_tool(name, args), instructions=lambda: "")
        self.assertTrue(answer["result"]["isError"])
        self.assertEqual(answer["result"]["content"][0]["text"].count("\n"), 0)

    def test_the_setting_lists_everything_as_before(self):
        with mock.patch.dict(os.environ, {"KI_TOOLS_BY_CONTENT": "off"}):
            names = self.names()
            self.assertTrue(HIDDEN_FOR_DOCS - {"review_context"} <= set(names), names)
            self.assertTrue(ki_core.instructions().startswith("Code knowledge base"))
            search = next(t for t in ki_core.tools() if t["name"] == "search")
            self.assertTrue(search["description"].startswith("A free question"))

    def test_rpc_lists_the_callers_view(self):
        answer = mcp_rpc.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                        call=lambda n, a: "", instructions=lambda: "",
                                        tools=lambda: ki_core.tools(["contracts"]))
        names = {t["name"] for t in answer["result"]["tools"]}
        self.assertNotIn("graph_explain", names)


class CodeOnly(Instance):
    blocks = [{"name": "shop-api", "code": "/srv/api", "routes": "/srv/api"},
              {"name": "shop-web", "code": "/srv/web"}]

    def test_instructions_are_todays(self):
        with mock.patch.dict(os.environ, {"KI_TOOLS_BY_CONTENT": "off"}):
            before = ki_core.instructions(["shop-api"])
        self.assertEqual(ki_core.instructions(["shop-api"]), before)
        self.assertTrue(before.startswith("Code knowledge base"))

    def test_every_code_tool_is_listed(self):
        names = set(self.names())
        self.assertTrue({"graph_explain", "contracts_search", "repo_map", "search", "docs_get"} <= names)

    def test_search_names_the_code(self):
        search = next(t for t in ki_core.tools() if t["name"] == "search")
        self.assertTrue(search["description"].startswith("Search the code and docs of projects shop-api, shop-web"),
                        search["description"])


class Mixed(Instance):
    blocks = [{"name": "shop-api", "code": "/srv/api"},
              {"name": "handbook", "docs": "/srv/handbook"}]
    types = {"handbook": {"md": 40, "docx": 2}}

    def test_both_short(self):
        text = ki_core.instructions()
        self.assertIn("shop-api", text)
        self.assertIn("42 documents", text)
        self.assertIn("docs_get", text)
        self.assertIn("graph_affected", text)
        self.assertNotIn("Laravel", text)

    def test_the_cheap_path_of_the_documents(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_INSTRUCTIONS": "standard"}):
            before = ki_core.instructions()
        self.assertTrue(before.endswith(" Read a document from a search hit with docs_get."))
        with mock.patch.dict(os.environ, {"KI_DOCS_INSTRUCTIONS": "cheap"}):
            text = ki_core.instructions()
            with mock.patch.dict(os.environ, {"KI_DOCS_BRIEF": "on"}):
                brief = ki_core.instructions()
            with mock.patch.dict(os.environ, {"KI_GREP": "off"}):
                old = ki_core.instructions()
            self.assertEqual(ki_core.instructions(["shop-api"]), self.standard(["shop-api"]))     # code only
        cut = len(before) - len(" Read a document from a search hit with docs_get.")
        self.assertEqual(text[:cut], before[:cut])
        said = text[cut:]
        self.assertLess(said.index("grep"), said.index("docs_get"))
        self.assertIn("name:line", said)
        self.assertIn("detail: false", said)
        self.assertNotIn("detail: false", brief)
        self.assertIn("docs_grep", old[cut - 200:])
        self.assertLess(len(brief) - len(before), 50)       # paid in every session
        self.assertLess(len(text) - len(before), 70)

    def standard(self, projects):
        with mock.patch.dict(os.environ, {"KI_DOCS_INSTRUCTIONS": ""}):
            return ki_core.instructions(projects)

    def test_the_cheap_path_names_the_cards_first(self):
        class Cards:
            CHEAP = {"docs_filter": "x"}
            CONTENT = {"docs_filter": (frozenset({"docs"}), "")}
        with mock.patch.dict(os.environ, {"KI_DOCS_INSTRUCTIONS": "cheap"}), \
                mock.patch.object(ki_core, "PLUGIN_TOOLS", {"docs_filter": Cards}), \
                mock.patch.object(ki_core, "tools", lambda projects=None: [{"name": n} for n in (
                    "search", "docs_get", "grep", "docs_filter")]):
            said = ki_core.instructions().rsplit("on it. ", 1)[-1]
        self.assertLess(said.index("docs_filter"), said.index("grep"))

    def test_a_docs_only_caller_on_a_mixed_server(self):
        # the shared server: one user may see only the handbook
        names = set(self.names(["handbook"]))
        self.assertNotIn("graph_explain", names)
        self.assertNotIn("Laravel", ki_core.instructions(["handbook"]))
        with self.assertRaises(ki_core.ToolError):
            ki_core.call_tool("graph_explain", {"symbol": "X"}, allowed={"handbook"})
        # a caller who sees the code may call it
        self.assertIsNone(surface.refusal("graph_explain", {"shop-api"}))
        self.assertIsNone(surface.refusal("graph_explain", None))

    def test_all_tools_for_the_whole_server(self):
        names = set(self.names())
        self.assertTrue({"graph_explain", "docs_get", "search"} <= names)


class Unknown(Instance):
    """Projects a test or an old config lists without a block: they count as code, as before."""
    blocks = []

    def test_no_config_keeps_todays_surface(self):
        with mock.patch.object(ki_core, "PROJECTS", {"x": []}):
            self.assertTrue(ki_core.instructions().startswith("Code knowledge base"))
            self.assertIn("graph_explain", self.names())
        with mock.patch.object(ki_core, "PROJECTS", {}):
            search = next(t for t in ki_core.tools() if t["name"] == "search")
            self.assertEqual(search["description"], ki_core.TOOLS_BY_NAME["search"]["description"])
            self.assertTrue(ki_core.instructions().startswith("Code knowledge base"))


class Declarations(unittest.TestCase):
    def test_every_core_tool_declares_its_content(self):
        missing = [t["name"] for t in ki_core.TOOLS
                   if t["name"] not in surface.CONTENT and t["name"] not in ki_core.PLUGIN_TOOLS]
        self.assertEqual(missing, [])

    def test_every_plugin_tool_declares_its_content(self):
        """A tool declared nowhere counts as code and documents, so a documents-only view would list a code
        tool of an add-on. Read from the source: some plugins need their own modules to import."""
        import ast  # noqa: PLC0415
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(surface.__file__))), "addons")
        missing = []
        for addon in sorted(os.listdir(root)):
            path = os.path.join(root, addon, "plugin.py")
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            names, declared = [], set()
            for node in tree.body:
                target = node.targets[0].id if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) else ""
                if target == "TOOLS":
                    names += [d.values[d.keys.index(k)].value for d in ast.walk(node.value) if isinstance(d, ast.Dict)
                              for k in d.keys if isinstance(k, ast.Constant) and k.value == "name"]
                if target == "CONTENT" and isinstance(node.value, ast.Dict):
                    declared |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
            missing += [f"{addon}:{n}" for n in names if n not in declared]
        self.assertEqual(missing, [])

    def test_a_declaration_names_known_kinds(self):
        for name, (kinds, _hint) in surface.CONTENT.items():
            self.assertTrue(kinds and kinds <= {"code", "docs"}, name)

    def test_type_of_a_staged_path(self):
        self.assertEqual(surface.file_type("a/Report-pdf.md"), "pdf")
        self.assertEqual(surface.file_type("x-docx.md"), "docx")
        self.assertEqual(surface.file_type("notes/plain.md"), "md")
        self.assertEqual(surface.file_type("scan-PDF.md"), "pdf")
        self.assertEqual(surface.file_type("my-notes.md"), "md")   # a word that is not a parsed extension


class FileBackendCounts(unittest.TestCase):
    """Documents per file type, from the qmd index of the file backend: paths only, no text."""

    def test_counts_from_the_qmd_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, ".qmd"))
            con = sqlite3.connect(os.path.join(tmp, ".qmd", "index.sqlite"))
            con.execute("CREATE TABLE documents (collection text, path text, active integer)")
            con.executemany("INSERT INTO documents VALUES (?, ?, ?)", [
                ("ki-contracts", "a.md", 1), ("ki-contracts", "b-pdf.md", 1), ("ki-contracts", "c-pdf.md", 1),
                ("ki-contracts", "gone.md", 0), ("ki-other", "x.md", 1)])
            con.commit()
            con.close()
            with mock.patch.object(ki_core, "KI", tmp), mock.patch.dict(os.environ, {"KI_COLLECTION": "ki"}), \
                    mock.patch.object(ki_core, "COLLECTION", "ki"):
                os.environ.pop("KI_DATABASE_URL", None)
                os.environ.pop("INDEX_PATH", None)
                surface.forget()
                self.assertEqual(surface.doc_types(["contracts"]), {"contracts": {"md": 1, "pdf": 2}})
                surface.forget()


if __name__ == "__main__":
    unittest.main()
