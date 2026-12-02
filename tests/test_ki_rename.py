"""The rename kb -> ki: only the new names exist. What still reads an old name (CHANGELOG, "kb renamed to ki"):
  * `KB_*` environment variables are read when the `KI_*` one is not set;
  * the guard hook counts a call of `mcp__kb__*` as a call of the KI;
and what is gone: the `kb*` commands and entry points, the `kb.projects.toml` fallback.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest

import _kitest  # noqa: F401  (puts bin/ on sys.path, the test guard)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "bin")
GUARD = os.path.join(ROOT, "skills", "ki", "install", "ki-guard.py")

COMMANDS = ["", "-mcp", "-api", "-http", "-login", "-refresh", "-claude-setup"]


def clean_env(**extra) -> dict:
    env = {k: v for k, v in os.environ.items() if not (k.startswith("KB_") or k.startswith("KI_"))}
    env.update(extra)
    return env


class EnvFallbackTest(unittest.TestCase):
    def py(self, code: str, **env) -> str:
        return subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {BIN!r})\n{code}"],
                              env=clean_env(**env), capture_output=True, text=True, check=True).stdout.strip()

    def test_old_variable_is_read(self):
        self.assertEqual(self.py("import ki_env, os; print(os.environ.get('KI_SOMETHING'))", KB_SOMETHING="old"), "old")

    def test_new_variable_wins(self):
        self.assertEqual(self.py("import ki_env, os; print(os.environ['KI_SOMETHING'])",
                                 KB_SOMETHING="old", KI_SOMETHING="new"), "new")

    def test_paths_honours_old_home(self):
        out = self.py("import paths; print(paths.data_home(), paths.config_home())", KB_HOME="/srv/oldkb")
        self.assertEqual(out, "/srv/oldkb /srv/oldkb")

    def test_paths_new_home(self):
        out = self.py("import paths; print(paths.data_home())", KI_HOME="/srv/newki", KB_HOME="/srv/oldkb")
        self.assertEqual(out, "/srv/newki")

    def test_core_reads_old_collection_name(self):
        self.assertEqual(self.py("import ki_core; print(ki_core.COLLECTION)", KB_COLLECTION="legacy"), "legacy")

    def test_bash_scripts_read_old_variables(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run(["bash", os.path.join(BIN, "ki"), "--version"], env=clean_env(KB_HOME=d),
                               capture_output=True, text=True)
            self.assertIn(d, p.stdout + p.stderr)

    def test_embed_server_reads_old_variables(self):
        with open(os.path.join(BIN, "embed_server.mjs"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn('"KB_"', text)           # the fallback loop over process.env
        self.assertNotIn("process.env.KB_", text)


class OldNamesAreGoneTest(unittest.TestCase):
    def test_no_kb_command_and_no_kb_module_is_left(self):
        for name in os.listdir(BIN):
            self.assertFalse(name.startswith("kb"), name)
        for name in os.listdir(os.path.join(ROOT, "tests")):
            self.assertFalse(name.startswith(("test_kb", "_kb")), name)

    def test_entry_points_are_ki_only(self):
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            scripts = tomllib.load(f)["project"]["scripts"]
        import importlib
        sys.path.insert(0, ROOT)
        cli = importlib.import_module("knowledge_index.cli")
        for suffix in COMMANDS + ["-install", "-extract"]:
            self.assertIn("ki" + suffix, scripts)
            self.assertTrue(callable(getattr(cli, scripts["ki" + suffix].split(":")[1])), suffix)
            self.assertNotIn("kb" + suffix, scripts)

    def test_the_old_config_file_name_is_not_read(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "kb.projects.toml"), "w").close()
            out = subprocess.run(
                [sys.executable, "-c", f"import sys; sys.path.insert(0, {BIN!r})\nimport paths\n"
                 "print(paths.config_file('ki.projects.toml').name)"],
                env=clean_env(KI_HOME=d), capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "ki.projects.toml")


class GuardAliasTest(unittest.TestCase):
    def run_guard(self, tool_name: str, env: dict | None = None):
        with tempfile.TemporaryDirectory() as d:
            cwd = os.path.join(d, "repo")
            os.makedirs(cwd)
            tr = os.path.join(d, "t.jsonl")
            with open(tr, "w") as f:
                f.write(json.dumps({"type": "attachment", "attachment": {
                    "type": "deferred_tools_delta", "addedLines": ["mcp__ki__search"]}}) + "\n")
                f.write(json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "1", "name": tool_name, "input": {}}]}}) + "\n")
            payload = {"cwd": cwd, "transcript_path": tr, "tool_name": "Grep", "tool_input": {"pattern": "x"}}
            out = subprocess.run([sys.executable, GUARD], input=json.dumps(payload), capture_output=True, text=True,
                                 env=clean_env(HOME=d, PATH=os.environ["PATH"], **{**({} if "KB_GUARD" in (env or {}) else {"KI_GUARD": "hard"}), **(env or {})}), check=True).stdout
        return json.loads(out) if out.strip() else None

    def test_new_prefix_counts_as_used(self):
        self.assertIsNone(self.run_guard("mcp__ki__code_grep"))

    def test_old_prefix_counts_as_used(self):
        self.assertIsNone(self.run_guard("mcp__kb__code_grep"))

    def test_other_server_does_not_count(self):
        self.assertIsNotNone(self.run_guard("mcp__other__code_grep"))

    def test_old_switch_still_turns_it_off(self):
        self.assertIsNone(self.run_guard("Bash", {"KB_GUARD": "off"}))

    def test_new_switch_turns_it_off(self):
        self.assertIsNone(self.run_guard("Bash", {"KI_GUARD": "off"}))


class TestGuardOldNameTest(unittest.TestCase):
    def test_the_old_database_variable_is_hidden_from_file_tests_too(self):
        """KB_DATABASE_URL (a shell with the old .env.pg) would be copied to KI_DATABASE_URL by a child process."""
        class FileTest(unittest.TestCase):
            pass
        saved = {k: os.environ.get(k) for k in ("KI_DATABASE_URL", "KB_DATABASE_URL")}
        try:
            os.environ["KB_DATABASE_URL"] = "postgresql://x/y"
            os.environ["KI_DATABASE_URL"] = "postgresql://x/y"
            with _kitest._WithoutDatabase(FileTest):
                self.assertNotIn("KB_DATABASE_URL", os.environ)
                self.assertNotIn("KI_DATABASE_URL", os.environ)
            self.assertEqual(os.environ["KB_DATABASE_URL"], "postgresql://x/y")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
