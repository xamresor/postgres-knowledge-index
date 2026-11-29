"""Tests for bin/ki_core.py — the one place both machine surfaces dispatch through.

What matters here is not the subprocess calls (those are graphify/qmd), but the contract around
them: the schema list both adapters publish, the shallow validation that replaces a jsonschema
dependency, the routing of `search` by domain, and the removal of the old tool names
rather than duplicating it.
"""
from __future__ import annotations

import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import ki_core


class SchemaTest(unittest.TestCase):
    def test_search_is_the_front_door_and_old_names_are_gone(self):
        names = [t["name"] for t in ki_core.TOOLS]
        self.assertEqual(names[0], "search", "the generic entry point comes first")
        self.assertFalse({"docs_search", "graph_query"} & set(names))  # removed in contract 2
        self.assertFalse([t for t in ki_core.TOOLS if t.get("deprecated")])

    def test_every_tool_has_a_description_and_schema(self):
        for tool in ki_core.TOOLS:
            self.assertTrue(tool.get("description"), tool["name"])
            self.assertIn("inputSchema", tool, tool["name"])

    def test_version_reports_two_separate_axes(self):
        info = ki_core.version_info()
        self.assertIn("repo", info)
        self.assertIn("api_contract", info)
        self.assertNotEqual("repo", "api_contract")
        self.assertNotIn("restart", info)            # the files on disk are the version this process runs

    def test_version_says_when_the_process_is_older_than_the_installed_files(self):
        # An agent session keeps its MCP server process after an update: the answer says so.
        with mock.patch.object(ki_core, "_read_version", return_value="99.0.0"):
            info = ki_core.version_info()
        self.assertEqual(info["repo"], ki_core.VERSION)
        self.assertIn("99.0.0", info["restart"])
        self.assertIn(ki_core.VERSION, info["restart"])
        self.assertIn("restart", info["restart"].lower())


class ValidateTest(unittest.TestCase):
    def test_unknown_tool(self):
        with self.assertRaises(ki_core.ToolError):
            ki_core.validate("nope", {})

    def test_missing_required_argument(self):
        with self.assertRaisesRegex(ki_core.ToolError, "'q' is required"):
            ki_core.validate("search", {"domain": "docs"})

    def test_empty_string_counts_as_missing(self):
        """A blank query would happily return the whole corpus — that is a bug, not a search."""
        with self.assertRaises(ki_core.ToolError):
            ki_core.validate("search", {"q": ""})

    def test_unknown_argument_is_rejected(self):
        """Typos must fail loudly: a silently ignored `mod=lex` looks like the mode did nothing."""
        with self.assertRaisesRegex(ki_core.ToolError, "unknown argument"):
            ki_core.validate("search", {"q": "x", "mod": "lex"})

    def test_wrong_type(self):
        with self.assertRaisesRegex(ki_core.ToolError, "must be integer"):
            ki_core.validate("search", {"q": "x", "limit": "5"})

    def test_bool_is_not_an_integer(self):
        """`True` is an int in Python; for a wire contract it is not."""
        with self.assertRaises(ki_core.ToolError):
            ki_core.validate("search", {"q": "x", "limit": True})

    def test_enum_membership(self):
        with self.assertRaisesRegex(ki_core.ToolError, "one of docs, code, both"):
            ki_core.validate("search", {"q": "x", "domain": "sideways"})
        ki_core.validate("search", {"q": "x", "domain": "both"})  # must not raise

    def test_tools_without_required_accept_empty_args(self):
        ki_core.validate("version", {})


class QmdCommandTest(unittest.TestCase):
    def test_mode_maps_to_the_qmd_entry_points(self):
        self.assertEqual(ki_core._qmd_cmd({"mode": "lex"}, "q")[1], "search")
        # vec: a `vec:` query document, not `qmd vsearch` (that one expands with the 1.7B model)
        self.assertEqual(ki_core._qmd_cmd({"mode": "vec"}, "q")[1:3], ["query", "vec: q"])
        self.assertEqual(ki_core._qmd_cmd({"mode": "auto"}, "q")[1], "query")
        self.assertEqual(ki_core._qmd_cmd({}, "q")[1], "query", "auto is the default")

    def test_scope_overrides_the_default_collection(self):
        cmd = ki_core._qmd_cmd({"scope": "librarian"}, "q")
        self.assertIn("librarian", cmd)

    def test_project_maps_to_its_collections(self):
        old = (ki_core.PROJECTS, ki_core.DOC_PROJECTS, ki_core.HOME_PROJECTS)
        try:
            ki_core.PROJECTS = {"a": ["/x/a"], "b": ["/x/b"], "c": ["/x/c"]}
            ki_core.DOC_PROJECTS = {"a", "b"}
            ki_core.HOME_PROJECTS = []
            cmd = ki_core._qmd_cmd({"project": "a,b"}, "q")
            self.assertEqual(cmd.count("-c"), 2)
            self.assertIn(f"{ki_core.COLLECTION}-a", cmd)
            self.assertNotIn("-c", ki_core._qmd_cmd({"project": "all"}, "q"))
            self.assertNotIn("-c", ki_core._qmd_cmd({}, "q"), "no home project = all")
            with self.assertRaises(ki_core.ToolError):
                ki_core._qmd_cmd({"project": "nope"}, "q")
            with self.assertRaises(ki_core.ToolError):
                ki_core._qmd_cmd({"project": "c"}, "q")   # code-only: no collection
            ki_core.HOME_PROJECTS = ["b", "c"]
            self.assertEqual(ki_core.resolve_collections({})[0], [f"{ki_core.COLLECTION}-b"])
        finally:
            ki_core.PROJECTS, ki_core.DOC_PROJECTS, ki_core.HOME_PROJECTS = old

    def test_session_dir_picks_owning_projects(self):
        p = {"api": ["/r/apps/api"], "web": ["/r/apps/web"], "other": ["/o"]}
        self.assertEqual(ki_core.projects_for_dir("/r", p), ["api", "web"])
        self.assertEqual(ki_core.projects_for_dir("/r/apps/web/src", p), ["web"])
        self.assertEqual(ki_core.projects_for_dir("/", p), [], "parent of all = all")
        self.assertEqual(ki_core.projects_for_dir("/elsewhere", p), [])

    def test_optional_flags_are_only_added_when_asked(self):
        plain = ki_core._qmd_cmd({}, "q")
        self.assertNotIn("-n", plain)
        self.assertNotIn("--min-score", plain)
        self.assertNotIn("--explain", plain)
        rich = ki_core._qmd_cmd({"limit": 7, "min_score": 0.5, "explain": True}, "q")
        self.assertIn("-n", rich)
        self.assertIn("7", rich)
        self.assertIn("--min-score", rich)
        self.assertIn("--explain", rich)


class RoutingTest(unittest.TestCase):
    """`search` must route by domain, and the deprecated names must translate — not duplicate."""

    def setUp(self):
        self.docs = mock.patch.object(ki_core, "search_docs", return_value="DOCS").start()
        self.code = mock.patch.object(ki_core, "search_code", return_value="CODE").start()
        self.addCleanup(mock.patch.stopall)

    def test_domain_docs(self):
        self.assertEqual(ki_core.call_tool("search", {"q": "x", "domain": "docs"}), "DOCS")
        self.code.assert_not_called()

    def test_domain_code(self):
        self.assertEqual(ki_core.call_tool("search", {"q": "x", "domain": "code"}), "CODE")
        self.docs.assert_not_called()

    def test_both_is_the_default_and_labels_the_sections(self):
        out = ki_core.call_tool("search", {"q": "x"})
        self.assertIn("=== docs ===", out)
        self.assertIn("=== code ===", out)
        self.assertIn("DOCS", out)
        self.assertIn("CODE", out)

    def test_old_tool_names_are_unknown(self):
        for name, args in (("docs_search", {"query": "x"}), ("graph_query", {"question": "x"})):
            with self.assertRaises(ki_core.ToolError):
                ki_core.call_tool(name, args)
        self.docs.assert_not_called()
        self.code.assert_not_called()

    def test_call_tool_validates_before_running_anything(self):
        with self.assertRaises(ki_core.ToolError):
            ki_core.call_tool("search", {"q": "x", "domain": "nope"})
        self.docs.assert_not_called()
        self.code.assert_not_called()


class AliasIntegrationTest(unittest.TestCase):
    def test_expansion_is_applied_and_announced(self):
        with mock.patch.object(ki_core, "ALIASES", [("oldname", "newname")]), \
             mock.patch.object(ki_core, "run", return_value="results") as run:
            out = ki_core.search_docs({"q": "where is oldname"})
        self.assertIn("alias expansion", out)
        self.assertIn("newname", run.call_args[0][0][2], "the expanded query reaches qmd")

    def test_expansion_can_be_switched_off_per_call(self):
        with mock.patch.object(ki_core, "ALIASES", [("oldname", "newname")]), \
             mock.patch.object(ki_core, "run", return_value="results") as run:
            out = ki_core.search_docs({"q": "where is oldname", "expand_aliases": False})
        self.assertNotIn("alias expansion", out)
        self.assertNotIn("newname", run.call_args[0][0][2])

    def test_timeout_falls_back_to_keyword_search_only_in_auto_mode(self):
        with mock.patch.object(ki_core, "run", side_effect=["(timed out)", "bm25 hits"]) as run:
            out = ki_core.search_docs({"q": "x"})
        self.assertIn("keyword (BM25) results below", out)
        self.assertEqual(run.call_count, 2)

        with mock.patch.object(ki_core, "run", return_value="(timed out)") as run:
            out = ki_core.search_docs({"q": "x", "mode": "vec"})
        self.assertEqual(run.call_count, 1, "an explicit mode must not silently switch strategy")


class ProjectScopeTest(unittest.TestCase):
    """`project` narrows; `allowed` (from the caller's token) is the boundary it can never cross."""

    def setUp(self):
        self.old = (ki_core.PROJECTS, ki_core.HOME_PROJECTS)
        ki_core.PROJECTS = {"a": ["/x/a"], "b": ["/x/b"], "c": ["/x/c"]}
        ki_core.HOME_PROJECTS = []

    def tearDown(self):
        ki_core.PROJECTS, ki_core.HOME_PROJECTS = self.old

    def test_project_narrows_inside_allowed(self):
        self.assertEqual(ki_core.scope_projects({"project": "a"}, {"a", "b"})[0], {"a"})

    def test_project_outside_allowed_is_refused_like_an_unknown_one(self):
        with self.assertRaises(ki_core.ToolError) as outside:
            ki_core.scope_projects({"project": "c"}, {"a", "b"})
        with self.assertRaises(ki_core.ToolError) as unknown:
            ki_core.scope_projects({"project": "zz"}, {"a", "b"})
        self.assertEqual(str(outside.exception).split(":")[0], str(unknown.exception).split(":")[0])

    def test_all_never_widens_past_allowed(self):
        self.assertEqual(ki_core.scope_projects({"project": "all"}, {"a"})[0], {"a"})
        self.assertIsNone(ki_core.scope_projects({"project": "all"}, None)[0])

    def test_session_projects_are_the_default_and_are_cut_by_allowed(self):
        ki_core.HOME_PROJECTS = ["b", "c"]
        projects, _, auto = ki_core.scope_projects({}, None)
        self.assertEqual((projects, auto), ({"b", "c"}, True))
        self.assertEqual(ki_core.scope_projects({}, {"c"})[0], {"c"})
        self.assertEqual(ki_core.scope_projects({}, {"a"})[0], {"a"}, "no overlap = all allowed")

    def test_auto_scope_widens_when_the_graph_has_no_match(self):
        ki_core.HOME_PROJECTS = ["a"]
        calls = []
        def fake_run(cmd, *a, **k):
            calls.append(cmd)
            return "No node matching 'X' found." if len(calls) == 1 else "node X"
        old_run, old_graph = ki_core.run, ki_core.graph_for
        ki_core.run, ki_core.graph_for = fake_run, lambda p: f"g-{sorted(p) if p else 'all'}"
        try:
            out = ki_core.graph_call(["graphify", "explain", "X"], {}, None)
        finally:
            ki_core.run, ki_core.graph_for = old_run, old_graph
        self.assertEqual(len(calls), 2)
        self.assertIn("all (nothing in a)", out)


if __name__ == "__main__":
    unittest.main()
