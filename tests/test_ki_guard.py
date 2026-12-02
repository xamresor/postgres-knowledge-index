"""The ki-first guard hook (skills/ki/install/ki-guard.py): what it refuses and what it lets through."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

import _kitest  # noqa: F401,E402  (the test guard: no live database, tests/_kitest.py)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUARD = os.path.join(ROOT, "skills", "ki", "install", "ki-guard.py")

# What Claude Code writes at the start of a session when the ki tools are behind the tool search.
DEFERRED = {"type": "attachment", "attachment": {"type": "deferred_tools_delta",
                                                 "addedLines": ["Monitor", "mcp__ki__batch", "mcp__ki__code_grep"]}}
# A prompt that only talks about the tools. The old guard read it as "ki was used".
TALK = {"type": "user", "message": {"role": "user", "content": 'the guard looks for "mcp__ki__search" in the text'}}
KI_CALL = {"type": "assistant", "message": {"role": "assistant", "content": [
    {"type": "text", "text": "I ask the knowledge base."},
    {"type": "tool_use", "id": "t1", "name": "mcp__ki__code_grep", "input": {"pattern": "x"}}]}}
OTHER_CALL = {"type": "assistant", "message": {"role": "assistant", "content": [
    {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "grep -r mcp__ki__ ."}}]}}


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = os.path.join(self.tmp.name, "repo")
        self.home = os.path.join(self.tmp.name, "home")
        os.makedirs(self.cwd)
        os.makedirs(self.home)
        with open(os.path.join(self.cwd, "one.php"), "w") as f:
            f.write("<?php\n")

    def transcript(self, *rows) -> str:
        path = os.path.join(self.tmp.name, "session.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
            f.write("not json at all, with mcp__ki__ inside\n")       # a broken line never stops the guard
        return path

    def run_guard(self, tool: str, tool_input: dict, transcript: str | None, env: dict | None = None,
                  **extra) -> dict | None:
        payload = {"hook_event_name": "PreToolUse", "cwd": self.cwd, "transcript_path": transcript,
                   "tool_name": tool, "tool_input": tool_input, **extra}
        # the checks below are of the hard mode (a refusal before the search); the soft one has its own tests
        full_env = {"PATH": os.environ.get("PATH", ""), "HOME": self.home, "KI_GUARD": "hard", **(env or {})}
        out = subprocess.run([sys.executable, GUARD], input=json.dumps(payload), capture_output=True, text=True,
                             env=full_env, check=True).stdout
        return json.loads(out) if out.strip() else None

    def assertDenied(self, answer):
        self.assertIsNotNone(answer, "the guard let the call through")
        out = answer["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("ki", out["permissionDecisionReason"])

    # --- refused: a search with no ki call before it -----------------------------------------------------
    def test_a_sweep_is_refused_when_ki_is_only_listed_or_mentioned(self):
        t = self.transcript(DEFERRED, TALK, OTHER_CALL)
        self.assertDenied(self.run_guard("Grep", {"pattern": "Order"}, t))
        self.assertDenied(self.run_guard("Grep", {"pattern": "Order", "path": self.cwd}, t))
        self.assertDenied(self.run_guard("Glob", {"pattern": "**/*Order*.php"}, t))
        self.assertDenied(self.run_guard("Agent", {"subagent_type": "Explore", "prompt": "find it"}, t))
        self.assertDenied(self.run_guard("Task", {"prompt": "find it"}, t))            # no type = general-purpose

    def test_it_keeps_refusing_until_ki_is_called(self):
        t = self.transcript(DEFERRED)
        for _ in range(3):
            self.assertDenied(self.run_guard("Grep", {"pattern": "Order"}, t))

    def test_a_server_in_mcp_json_counts_as_connected_without_the_deferred_list(self):
        with open(os.path.join(self.cwd, ".mcp.json"), "w") as f:
            json.dump({"mcpServers": {"ki": {"type": "http", "url": "http://ki.example/mcp"}}}, f)
        self.assertDenied(self.run_guard("Grep", {"pattern": "Order"}, self.transcript(TALK)))

    def test_a_server_in_the_user_config_counts_as_connected(self):
        with open(os.path.join(self.home, ".claude.json"), "w") as f:
            json.dump({"projects": {self.cwd: {"mcpServers": {"ki": {"command": "ki-mcp"}}}}}, f)
        self.assertDenied(self.run_guard("Grep", {"pattern": "Order"}, self.transcript(TALK)))

    def test_another_server_name(self):
        row = {"type": "attachment", "attachment": {"type": "deferred_tools_delta", "addedLines": ["mcp__code__search"]}}
        t = self.transcript(row)
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, t))
        self.assertDenied(self.run_guard("Grep", {"pattern": "Order"}, t, env={"KI_GUARD_SERVER": "code"}))

    # --- let through --------------------------------------------------------------------------------------
    def test_after_one_ki_call_everything_passes(self):
        t = self.transcript(DEFERRED, KI_CALL)
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, t))
        self.assertIsNone(self.run_guard("Glob", {"pattern": "**/*.php"}, t))
        self.assertIsNone(self.run_guard("Agent", {"subagent_type": "Explore", "prompt": "find it"}, t))

    def test_a_known_file_is_not_a_search(self):
        t = self.transcript(DEFERRED)
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order", "path": os.path.join(self.cwd, "one.php")}, t))
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order", "path": "one.php"}, t))    # relative to cwd
        self.assertIsNone(self.run_guard("Glob", {"pattern": "app/Models/Order.php"}, t))       # no wildcard
        self.assertIsNone(self.run_guard("Agent", {"subagent_type": "statusline-setup", "prompt": "x"}, t))
        self.assertIsNone(self.run_guard("Read", {"file_path": "one.php"}, t))

    def test_ki_not_connected_blocks_nothing(self):
        t = self.transcript(TALK, OTHER_CALL)
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, t))
        self.assertIsNone(self.run_guard("Agent", {"subagent_type": "Explore", "prompt": "find it"}, t))

    def test_inside_a_sub_agent_nothing_is_blocked(self):
        t = self.transcript(DEFERRED)
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, t, agent_id="a1", agent_type="Explore"))

    def test_outside_the_guarded_folders_nothing_is_blocked(self):
        t = self.transcript(DEFERRED)
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, t, env={"KI_GUARD_PATHS": "/srv/elsewhere"}))
        paths = os.pathsep.join(["/srv/elsewhere", self.tmp.name])
        self.assertDenied(self.run_guard("Grep", {"pattern": "Order"}, t, env={"KI_GUARD_PATHS": paths}))

    def test_switched_off_or_broken_input_blocks_nothing(self):
        t = self.transcript(DEFERRED)
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, t, env={"KI_GUARD": "off"}))
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, os.path.join(self.tmp.name, "missing.jsonl")))
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, None))
        out = subprocess.run([sys.executable, GUARD], input="not json", capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout), (0, ""))

    def test_soft_by_default_a_note_after_the_search_and_no_refusal(self):
        t = self.transcript(DEFERRED)
        soft = {"KI_GUARD": ""}
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, t, env=soft))          # before: let through
        after = self.run_guard("Grep", {"pattern": "Order"}, t, env=soft, hook_event_name="PostToolUse")
        out = after["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PostToolUse")
        self.assertIn("graph_affected", out["additionalContext"])
        self.assertNotIn("permissionDecision", out)

    def test_soft_says_nothing_once_ki_was_called(self):
        t = self.transcript(DEFERRED, {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "mcp__ki__search", "input": {"q": "orders"}}]}})
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, t, env={"KI_GUARD": ""},
                                         hook_event_name="PostToolUse"))

    def test_hard_mode_adds_no_note_after_the_search(self):
        t = self.transcript(DEFERRED)
        self.assertIsNone(self.run_guard("Grep", {"pattern": "Order"}, t, hook_event_name="PostToolUse"))


if __name__ == "__main__":
    unittest.main()
