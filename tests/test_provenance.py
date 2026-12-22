"""Where an answer came from, as data: `_meta["ki/provenance"]` of a tool result.

A gateway in front of an agent decides by rules how far to trust what the agent just read (a record from
the main branch against an e-mail, a vendored file against the team's own code). It cannot parse prose, so
each tool result names its sources as fields: the projects with their channel, remote, branch and the commit
the last build saw, and each `path:line` the answer points at. The text of the answer does not change.

* Only facts the index has. On request, `git` and `blame` name the signature state git reports; `signer`
  and `signer_fingerprint` only when git checked the signature against the repository's allowed signers.
* A remote never carries its credentials.
* A caller sees the facts of the projects it may see, and of no other.
* A call may ask for more with the argument `provenance`, one value or several with commas, or `all`:
  `git` adds the last commit of each source file (commit, date, the author the commit claims, the state of
  its signature), `file` its size, time and sha256, `index` the KI version and the time of the last build.
  All read at answer time and stored nowhere. A file the server does not hold gets nothing: what is there
  is added.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from _kitest import BIN

import ki_core
import mcp_rpc

_loader = importlib.machinery.SourceFileLoader("ki_mcp_provenance_test", os.path.join(BIN, "ki-mcp"))
ki_mcp = importlib.util.module_from_spec(importlib.util.spec_from_loader(_loader.name, _loader))
_loader.exec_module(ki_mcp)

BLOCKS = [
    {"name": "shop-api", "git": "https://bot:s3cret@git.example.com/shop/api.git", "branch": "main"},
    {"name": "shop-web", "code": ["/srv/code/web/src"]},
    {"name": "billing", "git": "git@git.example.com:shop/billing.git"},
]
HEADS = ("git https://bot:s3cret@git.example.com/shop/api.git main 1111111111111111111111111111111111111111\n"
         "git git@git.example.com:shop/billing.git HEAD unknown\n"
         "/srv/code/web 2222222222222222222222222222222222222222\n"
         "config abc")


class Base(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(ki_core, "PROJECTS", {b["name"]: [] for b in BLOCKS}),
                  mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: BLOCKS),
                  mock.patch.object(ki_core, "_heads_text", lambda: HEADS)):
            p.start()
        self.addCleanup(mock.patch.stopall)
        ki_core._PROVENANCE_CACHE.clear()


class Facts(Base):
    def test_a_git_project_names_its_remote_branch_and_commit(self):
        got = ki_core.provenance("shop-api:app/Order.php:12: class Order")
        self.assertEqual(got["projects"], [{"project": "shop-api", "channel": "git",
                                            "remote": "https://git.example.com/shop/api.git", "branch": "main",
                                            "commit": "1111111111111111111111111111111111111111"}])

    def test_the_credentials_of_a_remote_stay_out(self):
        self.assertNotIn("s3cret", repr(ki_core.provenance("shop-api:app/Order.php:12: x")))

    def test_a_token_in_the_query_or_fragment_of_a_remote_stays_out(self):
        blocks = BLOCKS + [{"name": "vendor", "git": "https://git.example.com/v/lib.git?private_token=t0ken#k3y"}]
        with mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: blocks), \
                mock.patch.object(ki_core, "PROJECTS", {b["name"]: [] for b in blocks}):
            ki_core._PROVENANCE_CACHE.clear()
            got = ki_core.provenance("vendor:src/a.php:3: x")
        self.assertEqual(got["projects"], [{"project": "vendor", "channel": "git",
                                            "remote": "https://git.example.com/v/lib.git"}])
        self.assertNotIn("t0ken", repr(got))
        self.assertNotIn("k3y", repr(got))

    def test_a_local_project_names_its_commit_and_no_folder(self):
        got = ki_core.provenance("[projects: shop-web]\n- .a() [calls] src/App.vue:L4")
        self.assertEqual(got["projects"], [{"project": "shop-web", "channel": "local",
                                            "commit": "2222222222222222222222222222222222222222"}])
        self.assertNotIn("/srv/code", repr(got))

    def test_an_unknown_commit_is_left_out(self):
        got = ki_core.provenance("billing:src/Invoice.php:3: x")
        self.assertEqual(got["projects"], [{"project": "billing", "channel": "git",
                                            "remote": "git@git.example.com:shop/billing.git"}])

    def test_each_site_of_the_answer_is_a_source(self):
        got = ki_core.provenance("shop-api:app/Order.php:12: class Order\n"
                                 "shop-api:app/Order.php:12: again\n"
                                 "callers: shop-web src/App.vue:L4\n"
                                 "[projects: billing] - .b() src/Invoice.php:L9")
        self.assertEqual(got["sources"], [{"project": "shop-api", "path": "app/Order.php", "line": 12, "kind": "code"},
                                          {"project": "shop-web", "path": "src/App.vue", "line": 4, "kind": "code"},
                                          {"project": "billing", "path": "src/Invoice.php", "line": 9, "kind": "code"}])

    def test_a_site_without_a_project_takes_the_only_project_of_the_answer(self):
        got = ki_core.provenance("[projects: shop-web]\n- .a() [calls] src/App.vue:L4")
        self.assertEqual(got["sources"], [{"project": "shop-web", "path": "src/App.vue", "line": 4, "kind": "code"}])

    def test_the_sources_are_capped(self):
        text = "\n".join(f"shop-api:app/F{i}.php:1: x" for i in range(ki_core.PROVENANCE_SOURCES_MAX + 50))
        got = ki_core.provenance(text)
        self.assertEqual(len(got["sources"]), ki_core.PROVENANCE_SOURCES_MAX)
        self.assertTrue(got["sources_cut"])

    def test_an_answer_that_names_nothing_has_no_provenance(self):
        self.assertIsNone(ki_core.provenance("(no match)"))

    def test_a_caller_gets_only_the_projects_it_may_see(self):
        got = ki_core.provenance("shop-api:app/Order.php:12: x\nbilling:src/Invoice.php:3: y", {"billing"})
        self.assertEqual([p["project"] for p in got["projects"]], ["billing"])
        self.assertEqual([s["project"] for s in got["sources"]], ["billing"])
        full = ki_core.provenance("shop-api:app/Order.php:12: x", ki_core.AllProjects({"*"}))
        self.assertEqual([p["project"] for p in full["projects"]], ["shop-api"])

    def test_heads_that_cannot_be_read_leave_the_rest(self):
        with mock.patch.object(ki_core, "_heads_text", side_effect=OSError("gone")):
            ki_core._PROVENANCE_CACHE.clear()
            got = ki_core.provenance("shop-api:app/Order.php:12: x")
        self.assertEqual(got["projects"], [{"project": "shop-api", "channel": "git",
                                            "remote": "https://git.example.com/shop/api.git", "branch": "main"}])


class Servers(Base):
    ANSWER = "shop-api:app/Order.php:12: class Order"
    CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "code_grep", "arguments": {"pattern": "Order"}}}

    def test_the_stdio_server_adds_it_and_keeps_the_text(self):
        with mock.patch.object(ki_core, "call_tool", lambda name, args: self.ANSWER), \
                mock.patch.dict(os.environ, {"KI_LOCAL_PATHS": "off"}):
            result = ki_mcp.handle(self.CALL)["result"]
        self.assertEqual(result["content"], [{"type": "text", "text": self.ANSWER}])
        self.assertEqual(result["_meta"]["ki/provenance"]["sources"],
                         [{"project": "shop-api", "path": "app/Order.php", "line": 12, "kind": "code"}])
        self.assertNotIn("structuredContent", result)      # a client that shows it in place of the text

    def test_the_http_server_adds_it_for_the_callers_projects(self):
        reply = mcp_rpc.handle_message(self.CALL, call=lambda name, args: self.ANSWER, instructions=lambda: "",
                                       provenance=lambda text, want, led=None: ki_core.provenance(text, {"shop-api"}, want, led))
        self.assertEqual(reply["result"]["_meta"]["ki/provenance"]["projects"][0]["project"], "shop-api")
        self.assertEqual(reply["result"]["content"][0]["text"], self.ANSWER)

    def test_no_meta_without_provenance_or_on_an_error(self):
        plain = mcp_rpc.handle_message(self.CALL, call=lambda name, args: "2 routes", instructions=lambda: "",
                                       provenance=lambda text, want, led=None: ki_core.provenance(text, None, want, led))
        self.assertNotIn("_meta", plain["result"])

        def bad(name, args):
            raise ki_core.ToolError("shop-api:app/Order.php:12 is not a pattern")
        failed = mcp_rpc.handle_message(self.CALL, call=bad, instructions=lambda: "", provenance=lambda text, want, led=None: ki_core.provenance(text, None, want, led))
        self.assertTrue(failed["result"]["isError"])
        self.assertNotIn("ki/provenance", failed["result"]["_meta"])     # only how it ended (ki/outcome)

    def test_a_fault_in_provenance_never_fails_the_answer(self):
        def broken(text, want, led=None):
            raise RuntimeError("boom")
        reply = mcp_rpc.handle_message(self.CALL, call=lambda name, args: self.ANSWER, instructions=lambda: "",
                                       provenance=broken, log=lambda m: None)
        self.assertEqual(reply["result"]["content"][0]["text"], self.ANSWER)
        self.assertNotIn("_meta", reply["result"])


def _git(folder: str, *argv: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_AUTHOR_DATE": "2026-12-01T10:00:00+02:00", "GIT_COMMITTER_DATE": "2026-12-01T10:00:00+02:00"}
    return subprocess.run(["git", "-C", folder, "-c", "user.name=Ann Dev", "-c", "user.email=ann@example.com",
                           "-c", "commit.gpgsign=false", *argv], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


class GitFacts(unittest.TestCase):
    """`provenance: "git"`: the last commit of each source file, when the server has the checkout."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "api")
        os.makedirs(os.path.join(self.repo, "app"))
        with open(os.path.join(self.repo, "app", "Order.php"), "w") as f:
            f.write("<?php\nclass Order {}\n")
        with open(os.path.join(self.tmp.name, "secret.txt"), "w") as f:
            f.write("outside the project\n")
        _git(self.repo, "init", "-q")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "order")
        self.head = _git(self.repo, "rev-parse", "HEAD")
        roots = {"shop-api": [("app", os.path.join(self.repo, "app"))]}
        for p in (mock.patch.object(ki_core, "PROJECTS", {"shop-api": [], "billing": []}),
                  mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: [{"name": "shop-api"}]),
                  mock.patch.object(ki_core, "_heads_text", lambda: ""),
                  mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots})):
            p.start()
        self.addCleanup(mock.patch.stopall)
        ki_core._PROVENANCE_CACHE.clear()

    def test_git_adds_the_last_commit_of_the_file(self):
        got = ki_core.provenance("shop-api:app/Order.php:2: class Order {}", want="git")
        self.assertEqual(got["sources"], [{"project": "shop-api", "path": "app/Order.php", "line": 2, "kind": "code", "git": {
            "commit": self.head, "date": "2026-12-01T10:00:00+02:00", "author": "Ann Dev",
            "author_email": "ann@example.com", "signature": "none"}}])

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_a_signed_commit_names_its_state_and_its_signer(self):
        """A real signature (SSH key, no gpg): `good` with the signer the repository's own list of allowed
        signers names. Without that list git cannot check it and reports no signature at all: the commit is
        signed all the same, so the state is `cannot-check`, never `none`, and no signer is claimed."""
        key = os.path.join(self.tmp.name, "key")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ann", "-f", key], check=True)
        allowed = os.path.join(self.tmp.name, "allowed")
        with open(key + ".pub") as f, open(allowed, "w") as out:
            out.write("ann@example.com " + " ".join(f.read().split()[:2]) + "\n")
        with open(os.path.join(self.repo, "app", "Order.php"), "a") as f:
            f.write("// signed\n")
        _git(self.repo, "config", "gpg.format", "ssh")
        _git(self.repo, "config", "user.signingkey", key + ".pub")
        _git(self.repo, "commit", "-q", "-S", "-am", "signed")
        got = ki_core.provenance("shop-api:app/Order.php:3: x", want="git,blame")["sources"][0]
        self.assertEqual(got["git"]["signature"], "cannot-check")     # signed; git alone says "none" here
        self.assertEqual(got["blame"]["signature"], "cannot-check")
        self.assertNotIn("signer", got["git"])
        self.assertNotIn("signer_fingerprint", got["git"])
        ki_core._PROVENANCE_CACHE.clear()
        _git(self.repo, "config", "gpg.ssh.allowedSignersFile", allowed)
        got = ki_core.provenance("shop-api:app/Order.php:3: x", want="git,blame")["sources"][0]
        self.assertEqual((got["git"]["signature"], got["git"]["signer"]), ("good", "ann@example.com"))
        self.assertEqual((got["blame"]["signature"], got["blame"]["signer"]), ("good", "ann@example.com"))
        # the key itself, not only its name: two keys may carry the same signer string
        fingerprint = subprocess.run(["ssh-keygen", "-lf", key + ".pub"], capture_output=True, text=True,
                                     check=True).stdout.split()[1]
        self.assertEqual(got["git"]["signer_fingerprint"], fingerprint)
        self.assertEqual(got["blame"]["signer_fingerprint"], fingerprint)

    def test_without_the_argument_there_are_no_git_facts(self):
        got = ki_core.provenance("shop-api:app/Order.php:2: class Order {}")
        self.assertNotIn("git", got["sources"][0])

    def test_a_file_without_a_checkout_or_outside_it_gets_nothing(self):
        got = ki_core.provenance("shop-api:app/Order.php:2: x\nshop-api:app/Gone.php:1: x\n"
                                 "shop-api:app/../../secret.txt:1: x\nbilling:src/Invoice.php:3: x", want="git")
        by_path = {s["path"]: s for s in got["sources"]}
        self.assertIn("git", by_path["app/Order.php"])
        for path in ("app/Gone.php", "app/../../secret.txt", "src/Invoice.php"):
            self.assertNotIn("git", by_path[path], path)

    def test_the_file_lookups_are_capped(self):
        text = "\n".join(f"shop-api:app/Order.php:{i}: x" for i in range(1, 4))
        with mock.patch.object(ki_core, "PROVENANCE_FILES_MAX", 0):
            got = ki_core.provenance(text, want="git,file")
        self.assertTrue(got["files_cut"])
        self.assertNotIn("git", got["sources"][0])
        self.assertNotIn("file", got["sources"][0])

    def test_file_adds_size_time_and_hash(self):
        import hashlib
        got = ki_core.provenance("shop-api:app/Order.php:2: x", want="file")
        facts = got["sources"][0]["file"]
        body = b"<?php\nclass Order {}\n"
        self.assertEqual((facts["size"], facts["sha256"]), (len(body), hashlib.sha256(body).hexdigest()))
        self.assertRegex(facts["modified"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertNotIn("git", got["sources"][0])
        with mock.patch.object(ki_core, "PROVENANCE_HASH_MAX", 3):
            self.assertNotIn("sha256", ki_core.provenance("shop-api:app/Order.php:2: x", want="file")["sources"][0]["file"])

    def test_several_values_and_all(self):
        both = ki_core.provenance("shop-api:app/Order.php:2: x", want="git, file")["sources"][0]
        self.assertEqual(both["git"]["commit"], self.head)
        self.assertIn("sha256", both["file"])
        lines = ["2026-12-14 09:00:00 exit=0 40s", "2026-12-15 08:00:00 exit=0 41s", "2026-12-15 09:00:00 exit=1 3s"]
        with mock.patch.object(ki_core, "_last_build_lines", lambda: lines):
            everything = ki_core.provenance("shop-api:app/Order.php:2: x", want="all")
        self.assertEqual(everything["index"], {"ki": ki_core.VERSION, "built": "2026-12-15 08:00:00"})
        self.assertIn("git", everything["sources"][0])
        self.assertIn("file", everything["sources"][0])

    def test_index_without_a_readable_history_names_the_version(self):
        with mock.patch.object(ki_core, "_last_build_lines", side_effect=OSError("gone")):
            got = ki_core.provenance("shop-api:app/Order.php:2: x", want="index")
        self.assertEqual(got["index"], {"ki": ki_core.VERSION})
        self.assertNotIn("index", ki_core.provenance("shop-api:app/Order.php:2: x"))

    def test_one_lookup_per_file(self):
        text = "\n".join(f"shop-api:app/Order.php:{i}: x" for i in range(1, 6))
        with mock.patch.object(ki_core, "_git_last_commit", wraps=ki_core._git_last_commit) as spy:
            got = ki_core.provenance(text, want="git")
        self.assertEqual(spy.call_count, 1)
        self.assertEqual({s["git"]["commit"] for s in got["sources"]}, {self.head})

    def _second_commit(self) -> str:
        """Bob rewrites line 2 of Order.php."""
        with open(os.path.join(self.repo, "app", "Order.php"), "w") as f:
            f.write("<?php\nclass Order { /* v2 */ }\n")
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=Bob Ops", "-c", "user.email=bob@example.com",
                        "-c", "commit.gpgsign=false", "commit", "-qam", "v2"], check=True, capture_output=True,
                       env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})
        return _git(self.repo, "rev-parse", "HEAD")

    def test_a_utc_author_date_is_written_with_its_offset(self):
        """git writes a UTC author date as `...Z` (newer versions) or `...+00:00`: the answer always says
        `+00:00`, as the contract promises and as blame does."""
        with open(os.path.join(self.repo, "app", "Utc.php"), "w") as f:
            f.write("<?php\nclass Utc {}\n")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
               "GIT_AUTHOR_DATE": "2026-12-01T08:00:00+00:00", "GIT_COMMITTER_DATE": "2026-12-01T08:00:00+00:00"}
        for argv in (["add", "-A"], ["-c", "user.name=Ann Dev", "-c", "user.email=ann@example.com",
                                     "-c", "commit.gpgsign=false", "commit", "-q", "-m", "utc"]):
            subprocess.run(["git", "-C", self.repo, *argv], check=True, capture_output=True, env=env)
        got = ki_core.provenance("shop-api:app/Utc.php:1: <?php", want="git,blame")
        self.assertEqual(got["sources"][0]["git"]["date"], "2026-12-01T08:00:00+00:00")
        self.assertEqual(got["sources"][0]["blame"]["date"], "2026-12-01T08:00:00+00:00")

    def test_blame_names_the_commit_of_each_line(self):
        second = self._second_commit()
        got = ki_core.provenance("shop-api:app/Order.php:1: <?php\nshop-api:app/Order.php:2: class Order", want="blame")
        one, two = (s["blame"] for s in got["sources"])
        self.assertEqual((one["commit"], one["author"], one["author_email"]), (self.head, "Ann Dev", "ann@example.com"))
        self.assertEqual((two["commit"], two["author"], two["author_email"]), (second, "Bob Ops", "bob@example.com"))
        self.assertEqual(one["date"], "2026-12-01T10:00:00+02:00")
        self.assertEqual((one["signature"], two["signature"]), ("none", "none"))
        self.assertNotIn("git", got["sources"][0])                 # only what was asked

    def test_blame_says_when_a_line_is_in_no_commit(self):
        with open(os.path.join(self.repo, "app", "Order.php"), "a") as f:
            f.write("// local edit\n")
        got = ki_core.provenance("shop-api:app/Order.php:3: // local edit", want="blame")
        self.assertEqual(got["sources"][0]["blame"], {"committed": False})

    def test_blame_needs_a_line_and_is_capped(self):
        got = ki_core.provenance("shop-api:app/Order.php\nshop-api:app/Order.php:99: x", want="blame")
        for src in got["sources"]:
            self.assertNotIn("blame", src)                         # no line; a line the file does not have
        with mock.patch.object(ki_core, "PROVENANCE_BLAME_LINES_MAX", 1):
            got = ki_core.provenance("shop-api:app/Order.php:1: a\nshop-api:app/Order.php:2: b", want="blame")
        self.assertIn("blame", got["sources"][0])
        self.assertNotIn("blame", got["sources"][1])
        self.assertTrue(got["files_cut"])

    def test_a_file_the_tools_hide_gets_no_facts(self):
        with open(os.path.join(self.repo, "app", ".env.local"), "w") as f:
            f.write("KEY=1\n")
        got = ki_core.provenance("shop-api:app/.env.local:1: KEY", want="all")
        self.assertEqual(set(got["sources"][0]), {"project", "path", "line", "kind"})

    def test_the_lookups_of_one_answer_have_a_time_budget(self):
        with mock.patch.object(ki_core, "PROVENANCE_SECONDS", 0):
            got = ki_core.provenance("shop-api:app/Order.php:2: x", want="git,file,blame")
        self.assertEqual(set(got["sources"][0]), {"project", "path", "line", "kind"})
        self.assertTrue(got["files_cut"])

    def test_the_sources_say_what_they_cover(self):
        got = ki_core.provenance("shop-api:app/Order.php:2: x")
        self.assertEqual(got["coverage"], "code-sites")

    def test_every_tool_takes_the_argument_and_refuses_another_value(self):
        for tool in ki_core.tools():
            self.assertEqual(tool["inputSchema"]["properties"]["provenance"]["type"], "string", tool["name"])
        with mock.patch.object(ki_core, "_dispatch", lambda name, args, allowed: "ok"):
            for bad in ("exif", "git,exif"):
                with self.assertRaisesRegex(ki_core.ToolError, "version: 'provenance' must be .*not exif"):
                    ki_core.call_tool("version", {"provenance": bad})
            for good in ("git", "git,file", " index , git ", "blame", "all"):
                self.assertEqual(ki_core.call_tool("version", {"provenance": good}), "ok")

    def test_the_servers_pass_the_argument_on(self):
        answer = "shop-api:app/Order.php:2: class Order {}"
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "code_grep", "arguments": {"pattern": "Order", "provenance": "git"}}}

        def tool(name, args):
            args.pop("provenance", None)        # as ki_core.call_tool does with its own copy of the arguments
            return answer
        with mock.patch.object(ki_core, "call_tool", tool), mock.patch.dict(os.environ, {"KI_LOCAL_PATHS": "off"}):
            stdio = ki_mcp.handle(json.loads(json.dumps(call)))["result"]
        self.assertEqual(stdio["_meta"]["ki/provenance"]["sources"][0]["git"]["commit"], self.head)
        http = mcp_rpc.handle_message(call, call=tool, instructions=lambda: "",
                                      provenance=lambda text, want, led=None: ki_core.provenance(text, None, want, led))
        self.assertEqual(http["result"]["_meta"]["ki/provenance"]["sources"][0]["git"]["author"], "Ann Dev")

    def test_the_tool_itself_never_sees_the_argument(self):
        seen = {}
        with mock.patch.object(ki_core, "_dispatch", lambda name, args, allowed: seen.update(args) or "ok"):
            ki_core.call_tool("version", {"provenance": "git"})
        self.assertNotIn("provenance", seen)


if __name__ == "__main__":
    unittest.main()
