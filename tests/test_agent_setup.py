"""An agent sets the KI up in one task: the installer registers the MCP server, wires the rules and checks it all.

The bundle `ki-claude-setup.zip` (admin.howto_bundle, also written by `ki-claude-setup`) holds install.py.
These tests run that install.py the way an agent would, on a throwaway repository.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from _kitest import BIN

import admin

ROOT = os.path.dirname(BIN)
TOKEN = "t-0123456789"


class FakeMcp(BaseHTTPRequestHandler):
    """Answers tools/call `version` for the right bearer token, 401 otherwise."""

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_response(401)
            self.end_headers()
            return
        answer = {"jsonrpc": "2.0", "id": body.get("id"),
                  "result": {"content": [{"type": "text", "text": "knowledge-index 0.15.1 (contract 2)"}]}}
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class AgentSetup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data, _ = admin.howto_file("ki-claude-setup.zip")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(os.path.join(self.tmp.name, "bundle"))
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.repo)

    def install(self, *args, env=None, check=True):
        full = {**os.environ, **(env or {})}
        return subprocess.run([sys.executable, os.path.join(self.tmp.name, "bundle", "install.py"),
                               "--project", self.repo, *args], capture_output=True, text=True, env=full,
                              check=check)

    def mcp_json(self):
        with open(os.path.join(self.repo, ".mcp.json"), encoding="utf-8") as f:
            return json.load(f)

    def fake_server(self) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMcp)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/mcp"

    def test_http_server_is_registered_with_a_token_placeholder_and_others_stay(self):
        with open(os.path.join(self.repo, ".mcp.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"other": {"command": "x"}}}, f)
        for _ in range(2):                                       # a repeat changes nothing new
            self.install("--mcp-url", "https://ki.example.com/mcp")
        servers = self.mcp_json()["mcpServers"]
        self.assertEqual(servers["other"], {"command": "x"})
        self.assertEqual(servers["ki"], {"type": "http", "url": "https://ki.example.com/mcp",
                                         "headers": {"Authorization": "Bearer ${KI_TOKEN}"}})
        self.assertNotIn(TOKEN, json.dumps(servers))             # the token itself never goes into the repository

    def test_local_server_is_registered_as_a_command(self):
        self.install("--mcp-command", "ki-mcp")
        self.assertEqual(self.mcp_json()["mcpServers"]["ki"], {"command": "ki-mcp"})

    def test_the_hook_interpreter_can_be_named(self):
        self.install("--python", "py -3")
        with open(os.path.join(self.repo, ".claude", "settings.json"), encoding="utf-8") as f:
            settings = json.load(f)
        command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertTrue(command.startswith('py -3 "'), command)

    def test_check_passes_after_install_and_names_what_fails(self):
        url = self.fake_server()
        self.install("--mcp-url", url)
        ok = self.install("--check", env={"KI_TOKEN": TOKEN}, check=False)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        for part in ("skill", "hooks", "rule", "mcp config", "guard", "mcp answers"):
            self.assertRegex(ok.stdout, rf"(?m)^PASS\s+{part}\b")
        bad = self.install("--check", env={"KI_TOKEN": "wrong"}, check=False)
        self.assertEqual(bad.returncode, 1)
        self.assertRegex(bad.stdout, r"(?m)^FAIL\s+mcp answers\b")
        with open(os.path.join(self.repo, "CLAUDE.md"), "w", encoding="utf-8") as f:
            f.write("# nothing here\n")
        gone = self.install("--check", env={"KI_TOKEN": TOKEN}, check=False)
        self.assertEqual(gone.returncode, 1)
        self.assertRegex(gone.stdout, r"(?m)^FAIL\s+rule\b")

    def test_the_command_writes_the_bundle_for_a_server_without_admin_pages(self):
        out = os.path.join(self.tmp.name, "ki-claude-setup.zip")
        env = {**os.environ, "PYTHONPATH": BIN}
        subprocess.run([sys.executable, os.path.join(BIN, "ki-claude-setup"), "--out", out], check=True, env=env,
                       capture_output=True)
        with zipfile.ZipFile(out) as z:
            self.assertIn("install.py", z.namelist())
            self.assertIn("hooks/ki-guard.py", z.namelist())


class SiteForAgents(unittest.TestCase):
    """An agent that opens the docs site finds the one page that tells it how to install and set up."""

    def read(self, rel):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            return f.read()

    def test_llms_txt_points_to_the_agent_page(self):
        text = self.read("docs/public/llms.txt")
        self.assertTrue(text.startswith("# Knowledge Index"))
        self.assertIn("/agent-setup.md", text)

    def test_the_agent_page_covers_every_step(self):
        page = self.read("docs/agent-setup.md")
        for step in ("uv tool install", "docker compose", "ki.projects.toml", "ki build", "ki-claude-setup",
                     "install.py", "--mcp-url", "--mcp-command", "--check", "Windows"):
            self.assertIn(step, page)

    def test_the_site_serves_the_agent_page_as_plain_markdown(self):
        config = self.read("docs/.vitepress/config.mts")
        self.assertIn("buildEnd", config)
        self.assertIn("agent-setup.md", config)


if __name__ == "__main__":
    unittest.main()
