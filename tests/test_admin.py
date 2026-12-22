#!/usr/bin/env python3
"""The admin pages (bin/admin.py through bin/ki-http): sign-in, who gets in, CSRF, revoke, charts."""
from __future__ import annotations

import http.cookiejar
import json
import os
import re
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from _kitest import BIN, NoRedirect, serve  # noqa: F401

from html import escape as html_escape

import admin
import ki_core
from test_oauth import TOKEN, FakeApi, ki_http  # the same fake webhooks: password, then a code


class Admin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = serve(ThreadingHTTPServer(("127.0.0.1", 0), FakeApi))
        api = f"http://127.0.0.1:{cls.api.server_address[1]}"
        cls.tmp = tempfile.TemporaryDirectory()
        env = {"KI_LOGIN_URL": f"{api}/login", "KI_HOOK_HEADERS": '{"app":"dev"}'}
        cls.patches = [mock.patch.object(ki_core, "KI", cls.tmp.name),
                       mock.patch.object(ki_core, "GRAPH", os.path.join(cls.tmp.name, "graph.json")),
                       mock.patch.object(ki_core, "PROJECTS", {"api": [], "web": []}),
                       mock.patch.object(ki_core, "warm_qmd", lambda: None)]
        for p in cls.patches:
            p.start()
        auth = ki_http.Authenticator(url=f"{api}/permissions", ttl=0)
        cls.srv = serve(ki_http.make_server("127.0.0.1", 0, auth, None, oauth_env=env, admins={"ann"}))
        cls.other = serve(ki_http.make_server("127.0.0.1", 0, auth, None, oauth_env=env, admins={"someone"}))
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.other_base = f"http://127.0.0.1:{cls.other.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        for p in cls.patches:
            p.stop()
        for s in (cls.srv, cls.other, cls.api):
            s.shutdown()
            s.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        # The tests sign in from this machine, and a request of this machine counts against the password
        # limit (only ki-http's own webhook calls do not): a fresh limit per test.
        for s in (self.srv, self.other):
            s.RequestHandlerClass.login_limit = admin.login_throttle()

    def client(self):
        jar = http.cookiejar.CookieJar()
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect)

    def req(self, opener, method, url, form=None):
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        r = urllib.request.Request(url, data=data, method=method)
        if data:
            r.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with opener.open(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode()

    def test_the_session_cookie_is_secure_when_the_public_address_is_https(self):
        for public, secure in (("https://ki.example.com", True), ("http://ki.example.com", False), ("", False)):
            with self.subTest(public), mock.patch.dict(os.environ, {"KI_PUBLIC_URL": public}):
                _, headers, _ = self.sign_in(self.client(), self.base)     # no X-Forwarded-Proto
                self.assertIn("HttpOnly", headers["Set-Cookie"])
                self.assertEqual("; Secure" in headers["Set-Cookie"], secure)

    def sign_in(self, opener, base, code="123456"):
        self.req(opener, "POST", f"{base}/admin/login", {"username": "ann", "password": "pw"})
        status, _, page = self.req(opener, "POST", f"{base}/admin/login", {"username": "ann", "password": "pw"})
        lid = re.search(r'name="lid" value="([^"]+)"', page).group(1)
        return self.req(opener, "POST", f"{base}/admin/login", {"lid": lid, "code": code})

    def csrf(self, opener):
        _, _, page = self.req(opener, "GET", f"{self.base}/admin")
        return re.search(r'name="csrf" value="([^"]+)"', page).group(1)

    def test_pages_need_a_session(self):
        status, headers, _ = self.req(self.client(), "GET", f"{self.base}/admin/usage")
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].endswith("/admin/login"))

    def test_admin_signs_in_and_sees_every_page(self):
        c = self.client()
        status, headers, _ = self.sign_in(c, self.base)
        self.assertEqual(status, 302)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        for path, word in (("", "Knowledge base"), ("/index", "Storage"), ("/usage", "Usage"),
                           ("/tools", "Run a tool"), ("/clients", "Sign-in clients"), ("/howto", "Connect an agent")):
            status, headers, page = self.req(c, "GET", f"{self.base}/admin{path}")
            self.assertEqual(status, 200, path)
            self.assertIn(word, page)
            self.assertNotIn("<script", page)

    # ---- /admin/tools: run any tool by hand and see what an agent would get

    def run_tool(self, c, tool, args, csrf=None):
        return self.req(c, "POST", f"{self.base}/admin/tools/run",
                        {"csrf": self.csrf(c) if csrf is None else csrf, "tool": tool, "args": args})

    def test_the_tools_page_lists_every_tool_with_a_form(self):
        c = self.client()
        self.sign_in(c, self.base)
        status, _, page = self.req(c, "GET", f"{self.base}/admin/tools")
        self.assertEqual(status, 200)
        self.assertIn('class="on">Tools<', page)
        for t in ki_core.tools():
            self.assertIn(f'name="tool" value="{t["name"]}"', page)
        self.assertIn('name="tool" value="usage"', page)               # the server's own tool too
        self.assertIn("&quot;q&quot;: &quot;how does login work&quot;", page)   # a ready call, not an empty form
        self.assertIn("as you", page)
        self.assertNotIn("<script", page)

    def test_every_tool_has_a_ready_call_that_fits_its_schema(self):
        """The form of each tool starts with a call one can run as it is: valid JSON, every required argument
        there and not empty, no argument the tool does not know."""
        tools = [*ki_core.tools(), ki_http.USAGE_TOOL]
        for t in tools:
            call = json.loads(admin.tool_example(t))
            schema = t["inputSchema"]
            self.assertLessEqual(set(call), set(schema.get("properties") or {}), t["name"])
            for key in schema.get("required") or []:
                self.assertTrue(call.get(key), f"{t['name']}: {key}")
        self.assertEqual(set(admin.TOOL_EXAMPLES) - {t["name"] for t in ki_core.TOOLS}, set())   # no stale example
        for t in ki_core.TOOLS:                                  # each ready call passes the tool's own check
            ki_core.validate(t["name"], json.loads(admin.tool_example(t)))

    def test_the_ready_call_of_docs_get_names_a_project_of_this_server(self):
        self.assertIn("qmd://ki-api/README.md", admin.tool_example(ki_core.TOOLS_BY_NAME["docs_get"]))

    def test_a_tool_without_an_example_starts_with_its_required_arguments(self):
        tool = {"name": "new_tool", "inputSchema": {"type": "object", "required": ["x"],
                                                    "properties": {"x": {"type": "string"}}}}
        self.assertEqual(json.loads(admin.tool_example(tool)), {"x": ""})

    def test_a_tool_runs_and_shows_what_an_agent_gets(self):
        c = self.client()
        self.sign_in(c, self.base)
        status, _, page = self.run_tool(c, "version", "{}")
        self.assertEqual(status, 200)
        self.assertIn(ki_core.VERSION, page)
        self.assertIn("ended: ok", page)
        self.assertIn("<details open", page)                           # the tool that ran stays open

    def test_a_bad_call_shows_how_it_ended(self):
        c = self.client()
        self.sign_in(c, self.base)
        status, _, page = self.run_tool(c, "search", "{}")
        self.assertEqual(status, 200)
        self.assertIn("ended: bad-request", page)
        self.assertIn("ki/outcome", page)                              # the `_meta` of the result, as sent
        self.assertIn("{}", page)                                      # the arguments stay in the form

    def test_arguments_that_are_not_a_json_object_are_refused_before_the_call(self):
        c = self.client()
        self.sign_in(c, self.base)
        for bad in ("{q: 1}", "[1]", '"x"'):
            status, _, page = self.run_tool(c, "search", bad)
            self.assertEqual(status, 400, bad)
            self.assertIn("JSON object", page)
            self.assertIn(html_escape(bad), page)

    def test_an_unknown_tool_is_refused(self):
        c = self.client()
        self.sign_in(c, self.base)
        status, _, page = self.run_tool(c, "rm_rf", "{}")
        self.assertEqual(status, 400)
        self.assertIn("No such tool", page)

    def test_a_run_needs_the_form_token_and_a_session(self):
        c = self.client()
        self.sign_in(c, self.base)
        self.assertEqual(self.run_tool(c, "version", "{}", csrf="wrong")[0], 403)
        status, headers, _ = self.req(self.client(), "POST", f"{self.base}/admin/tools/run",
                                      {"csrf": "x", "tool": "version", "args": "{}"})
        self.assertEqual(status, 302)

    def test_a_run_is_in_the_audit_events(self):
        c = self.client()
        self.sign_in(c, self.base)
        seen = []
        with mock.patch.object(ki_http, "_audit", lambda *a: seen.append(a)):
            self.run_tool(c, "version", "{}")
        self.assertIn(("ann", "run tool", "version"), seen)

    def test_the_answer_is_shown_as_text_never_as_markup(self):
        c = self.client()
        self.sign_in(c, self.base)
        with mock.patch.object(ki_core, "call_tool", lambda *a, **k: "<script>alert(1)</script>"):
            _, _, page = self.run_tool(c, "version", "{}")
        self.assertNotIn("<script", page)
        self.assertIn("&lt;script&gt;", page)

    def test_howto_page_gives_the_address_of_this_server(self):
        c = self.client()
        self.sign_in(c, self.base)
        _, _, page = self.req(c, "GET", f"{self.base}/admin/howto")
        self.assertIn(f"{self.base}/mcp", page)                 # the address to paste, not a placeholder
        self.assertIn("claude mcp add --transport http ki", page)
        self.assertIn("ki-login", page)
        self.assertIn('class="on">How to<', page)

    def test_howto_page_sets_up_claude_and_offers_the_skills(self):
        c = self.client()
        self.sign_in(c, self.base)
        _, _, page = self.req(c, "GET", f"{self.base}/admin/howto")
        self.assertIn("Set up Claude Code", page)
        self.assertIn("UserPromptSubmit", page)                 # the hook entries for settings.json
        self.assertIn("PreToolUse", page)
        self.assertIn("Grep|Glob|Agent|Task", page)
        self.assertIn("The connection is half of the setup", page)
        self.assertIn("## Code search", page)                   # the rule for CLAUDE.md, with no "hard question" clause
        self.assertNotIn("non-trivial", page)
        self.assertIn("CLAUDE.md", page)
        for name in ("ki.md", "doc-organization.md", "ki-reminder.py", "ki-guard.py"):
            self.assertIn(f'href="{self.base}/admin/howto/{name}" download', page)
            status, headers, body = self.req(c, "GET", f"{self.base}/admin/howto/{name}")
            self.assertEqual(status, 200, name)
            self.assertIn(f'filename="{name}"', headers["Content-Disposition"])
            self.assertEqual(body.encode(), admin.howto_file(name)[0])
        _, headers, body = self.req(c, "GET", f"{self.base}/admin/howto/ki.md")
        self.assertTrue(headers["Content-Type"].startswith("text/markdown"))
        self.assertTrue(body.startswith("---\nname: ki\n"))

    def test_howto_bundle_installs_the_skills_the_hook_and_the_rule_once(self):
        import io, json as _json, os as _os, subprocess as _sp, sys as _sys, tempfile as _tf, zipfile as _zf
        c = self.client()
        self.sign_in(c, self.base)
        _, _, page = self.req(c, "GET", f"{self.base}/admin/howto")
        self.assertIn(f'href="{self.base}/admin/howto/ki-claude-setup.zip" download', page)
        self.assertIn("install.py --project", page)
        data, media = admin.howto_file("ki-claude-setup.zip")
        self.assertEqual(media, "application/zip")
        with _zf.ZipFile(io.BytesIO(data)) as z, _tf.TemporaryDirectory() as tmp:
            self.assertEqual(sorted(z.namelist()), ["hooks/ki-guard.py", "hooks/ki-reminder.py", "install.py",
                                                    "skills/doc-organization/SKILL.md", "skills/ki/SKILL.md"])
            self.assertEqual(z.read("skills/ki/SKILL.md"), admin.howto_file("ki.md")[0])
            z.extractall(_os.path.join(tmp, "bundle"))
            repo = _os.path.join(tmp, "repo")
            _os.makedirs(_os.path.join(repo, ".claude"))
            other = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo mine"}]}]},
                     "model": "x"}
            with open(_os.path.join(repo, ".claude", "settings.json"), "w") as f:
                _json.dump(other, f)
            with open(_os.path.join(repo, "CLAUDE.md"), "w") as f:   # the rule of an older installer is there
                f.write("# Repo rules\n\n" + admin.CLAUDE_MD_OLD_RULE + "\n\n## Other\nkeep me\n")
            for _ in range(2):                                   # a repeat changes nothing new
                _sp.run([_sys.executable, _os.path.join(tmp, "bundle", "install.py"), "--project", repo],
                        check=True, capture_output=True)
            with open(_os.path.join(repo, ".claude", "settings.json")) as f:
                settings = _json.load(f)
            commands = [h["command"] for g in settings["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
            self.assertEqual(commands[0], "echo mine")           # the own hook stays
            self.assertEqual(sum("ki-reminder.py" in cmd for cmd in commands), 1)
            self.assertIn("$CLAUDE_PROJECT_DIR/.claude/hooks/ki-reminder.py", commands[1])
            self.assertEqual(settings["model"], "x")
            guards = settings["hooks"]["PreToolUse"]             # the guard: one entry, with its matcher
            self.assertEqual(len(guards), 1)
            self.assertEqual(guards[0]["matcher"], "Grep|Glob|Agent|Task")
            self.assertIn("$CLAUDE_PROJECT_DIR/.claude/hooks/ki-guard.py", guards[0]["hooks"][0]["command"])
            with open(_os.path.join(repo, "CLAUDE.md")) as f:
                text = f.read()
            self.assertTrue(text.startswith("# Repo rules\n"))
            self.assertEqual(text.count("## Code questions"), 0)     # the old rule is replaced, not doubled
            self.assertEqual(text.count(admin.CLAUDE_MD_RULE), 1)
            self.assertTrue(text.endswith("## Other\nkeep me\n"))
            self.assertTrue(_os.path.isfile(_os.path.join(repo, ".claude", "hooks", "ki-guard.py")))
            self.assertTrue(_os.path.isfile(_os.path.join(repo, ".claude", "skills", "ki", "SKILL.md")))
            self.assertTrue(_os.path.isfile(_os.path.join(repo, ".claude", "hooks", "ki-reminder.py")))

    def test_howto_installer_adds_the_rule_once_and_keeps_a_changed_one(self):
        import io, os as _os, subprocess as _sp, sys as _sys, tempfile as _tf, zipfile as _zf
        data, _ = admin.howto_file("ki-claude-setup.zip")
        with _zf.ZipFile(io.BytesIO(data)) as z, _tf.TemporaryDirectory() as tmp:
            z.extractall(_os.path.join(tmp, "bundle"))
            install = [_sys.executable, _os.path.join(tmp, "bundle", "install.py"), "--project"]
            fresh, own = _os.path.join(tmp, "fresh"), _os.path.join(tmp, "own")
            _os.makedirs(own)
            for _ in range(2):
                _sp.run(install + [fresh], check=True, capture_output=True)
            with open(_os.path.join(fresh, "CLAUDE.md")) as f:
                self.assertEqual(f.read(), admin.CLAUDE_MD_RULE + "\n")
            mine = "## Code search\nOur own words about ki.\n"
            with open(_os.path.join(own, "CLAUDE.md"), "w") as f:
                f.write(mine)
            out = _sp.run(install + [own], check=True, capture_output=True, text=True).stdout
            with open(_os.path.join(own, "CLAUDE.md")) as f:
                self.assertEqual(f.read(), mine)
            self.assertIn("compare it by hand", out)

    def test_howto_installer_replaces_the_one_word_rule(self):
        # The rule of 2026-11-26 said "also a search for one word": in an A/B run (2026-11-30) agents then
        # called code_grep 47 times out of 47 and never the graph. The new rule picks the tool by question.
        import io, os as _os, subprocess as _sp, sys as _sys, tempfile as _tf, zipfile as _zf
        data, _ = admin.howto_file("ki-claude-setup.zip")
        with _zf.ZipFile(io.BytesIO(data)) as z, _tf.TemporaryDirectory() as tmp:
            z.extractall(_os.path.join(tmp, "bundle"))
            repo = _os.path.join(tmp, "repo")
            _os.makedirs(repo)
            with open(_os.path.join(repo, "CLAUDE.md"), "w") as f:
                f.write("# Rules\n\n" + admin.CLAUDE_MD_ONE_WORD_RULE + "\n")
            _sp.run([_sys.executable, _os.path.join(tmp, "bundle", "install.py"), "--project", repo],
                    check=True, capture_output=True)
            with open(_os.path.join(repo, "CLAUDE.md")) as f:
                text = f.read()
        self.assertEqual(text, "# Rules\n\n" + admin.CLAUDE_MD_RULE + "\n")
        self.assertNotIn("one word", admin.CLAUDE_MD_RULE)
        self.assertIn("graph_affected", admin.CLAUDE_MD_RULE)

    def test_howto_files_are_a_fixed_list(self):
        c = self.client()
        self.sign_in(c, self.base)
        for name in ("SKILL.md", "..%2F..%2FVERSION", "../../VERSION", "admin.py"):
            status, _, _ = self.req(c, "GET", f"{self.base}/admin/howto/{name}")
            self.assertEqual(status, 404, name)
        status, _, _ = self.req(self.client(), "GET", f"{self.base}/admin/howto/ki.md")
        self.assertEqual(status, 302)                           # no session, no file

    def test_wrong_code_and_non_admin(self):
        status, _, page = self.sign_in(self.client(), self.base, code="000000")
        self.assertIn("Wrong code", page)
        status, _, page = self.sign_in(self.client(), self.other_base)
        self.assertEqual(status, 403)
        self.assertIn("not a KI admin", page)

    def test_audit_records_sign_ins_and_actions(self):
        from usage import Usage
        u = Usage(os.path.join(self.tmp.name, "logs", "audit-test.json"))
        u.record("graph_explain", "ann", {"symbol": "Order"}, False, 0.4)
        with mock.patch.object(ki_http, "USAGE", u):
            self.sign_in(self.client(), self.base, code="000000")          # refused: wrong code
            c = self.client()
            self.sign_in(c, self.base)
            self.req(c, "POST", f"{self.base}/admin/clients/revoke", {"csrf": self.csrf(c), "client_id": "ki-nope"})
            status, _, page = self.req(c, "GET", f"{self.base}/admin/audit")
            _, _, errors = self.req(c, "GET", f"{self.base}/admin/audit?errors=1&tool=graph_explain")
        self.assertEqual(status, 200)
        for text in ("admin sign-in refused", "admin sign-in", "revoke client", "ki-nope"):
            self.assertIn(text, page)
        self.assertIn("Order", errors)
        self.assertIn("<b>error</b>", errors)
        import audit
        actions = [a for _, _, a, _ in audit.events(u)]
        self.assertIn("admin sign-in", actions)
        self.assertIn("admin sign-in refused", actions)

    def test_audit_off_records_nothing_and_has_no_page(self):
        from usage import Usage
        u = Usage(os.path.join(self.tmp.name, "logs", "audit-off.json"))
        with mock.patch.object(ki_http, "USAGE", u), \
                mock.patch.dict(os.environ, {"KI_ADDONS": "none"}):
            c = self.client()
            self.sign_in(c, self.base)
            status, _, _ = self.req(c, "GET", f"{self.base}/admin/audit")
            _, _, home = self.req(c, "GET", f"{self.base}/admin")
        self.assertEqual(status, 404)
        self.assertNotIn("/admin/audit", home)
        import audit
        self.assertEqual(audit.events(u), [])

    def test_post_needs_the_sessions_csrf_token(self):
        c = self.client()
        self.sign_in(c, self.base)
        status, _, page = self.req(c, "POST", f"{self.base}/admin/rebuild", {"csrf": "forged"})
        self.assertEqual(status, 403)
        status, _, page = self.req(c, "POST", f"{self.base}/admin/clients/revoke",
                                   {"csrf": self.csrf(c), "client_id": "ki-nope"})
        self.assertIn("No such client", page)

    def test_revoke_ends_a_client(self):
        server = self.srv.RequestHandlerClass.oauth
        cid = server.register({"redirect_uris": ["http://localhost:1/cb"]})["client_id"]
        got = server._issue(TOKEN, cid)
        self.assertEqual(server.resolve(got["access_token"]), TOKEN)
        c = self.client()
        self.sign_in(c, self.base)
        _, _, page = self.req(c, "POST", f"{self.base}/admin/clients/revoke", {"csrf": self.csrf(c), "client_id": cid})
        self.assertIn("Revoked", page)
        self.assertNotIn(cid, server.clients)
        self.assertEqual((server.refresh, server.access), ({}, {}))
        self.assertIsNone(server.resolve(got["access_token"]))

    def test_a_revoke_that_cannot_be_saved_changes_nothing_and_says_so(self):
        server = self.srv.RequestHandlerClass.oauth
        cid = server.register({"redirect_uris": ["http://localhost:1/cb"]})["client_id"]
        got = server._issue(TOKEN, cid)
        c = self.client()
        self.sign_in(c, self.base)
        with mock.patch.object(server, "_save_clients", side_effect=OSError("disk full")):
            _, _, page = self.req(c, "POST", f"{self.base}/admin/clients/revoke",
                                  {"csrf": self.csrf(c), "client_id": cid})
        self.assertIn("Not revoked", page)
        self.assertIn(cid, server.clients)
        self.assertEqual(server.resolve(got["access_token"]), TOKEN)
        self.assertTrue(server.revoke(cid))

    def test_logout(self):
        c = self.client()
        self.sign_in(c, self.base)
        self.req(c, "POST", f"{self.base}/admin/logout", {"csrf": self.csrf(c)})
        status, _, _ = self.req(c, "GET", f"{self.base}/admin")
        self.assertEqual(status, 302)

    def test_no_admins_no_pages(self):
        with mock.patch.dict(os.environ, {"KI_ADMINS": ""}):
            self.assertEqual(admin.admins(), set())
        self.assertTrue(admin.is_admin({"uname": "Ann"}, {"ann"}))
        self.assertFalse(admin.is_admin({"uname": "bob"}, {"ann"}))


if __name__ == "__main__":
    unittest.main()


class Charts(unittest.TestCase):
    def test_time_labels_of_many_builds_do_not_overlap(self):
        rows = [(f"11-{20 + i // 6} {10 + i % 6}:{i:02d}", 300.0, False) for i in range(18)]
        svg = admin.vbars(rows, " s")
        xs = [float(x) for x in re.findall(r'<text x="([\d.]+)" y="202" text-anchor="middle">', svg)]
        self.assertGreater(len(xs), 2)
        self.assertLess(len(xs), len(rows))
        label_w = max(len(r[0]) for r in rows) * 6.5
        self.assertTrue(all(b - a >= label_w for a, b in zip(xs, xs[1:])), xs)
        self.assertIn('text-anchor="end">11-22 15:17</text>', svg)  # the last label stays inside the chart

    def test_the_axis_stays_close_to_the_largest_value(self):
        self.assertEqual(admin.nice(455 * 1.1), 600)
        self.assertEqual(admin.nice(500), 500)
        self.assertEqual(admin.nice(1.0), 1)
        self.assertEqual(admin.nice(0.3), 0.4)
