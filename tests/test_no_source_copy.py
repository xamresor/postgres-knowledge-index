#!/usr/bin/env python3
"""A project is read where it lives: no file of its code or docs stays in the KI data folder, and the
project folder is not written to (owner's rule, 2026-11-29).

Two ways to attach a project: a path (also a symlink) and git. Where graphify's own result for a project
goes is the per-project key `graph_out`: "data" (default; nothing is written into the project) or
"project" (only `<project>/graphify-out`, and only that project's own graph).

Runs the real bin/ki with the real graphify in temp homes (skipped without graphify); qmd is a fake.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import tomllib
import unittest

from _kitest import BIN, write

HAS_GRAPHIFY = shutil.which("graphify") is not None
MARKER = "zq-literal-5e81c0"     # a string literal in the code: never in a graph, so it must be nowhere


def snapshot(root: str) -> dict[str, tuple]:
    """Every entry under `root` with what a write would change."""
    out = {}
    for dp, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(dp, n)
            st = os.lstat(p)
            out[os.path.relpath(p, root)] = (stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns, st.st_mode)
    return out


def make_api(root: str) -> None:
    """A small Laravel-like API with a secret cache, vendor code, a doc and a ready route table."""
    write(os.path.join(root, "app", "Http", "Controllers", "OrderController.php"),
          "<?php\nnamespace App\\Http\\Controllers;\n\n// NOTE: orders are listed newest first\n"
          "class OrderController {\n    public function index() { return '" + MARKER + "'; }\n}\n")
    write(os.path.join(root, "app", "Models", "Order.php"),
          "<?php\nnamespace App\\Models;\n\nclass Order { protected $table = 'orders'; }\n")
    write(os.path.join(root, "bootstrap", "app.php"), "<?php\nreturn 1;\n")
    write(os.path.join(root, "bootstrap", "cache", "config.php"), "<?php return ['password' => 'hunter2'];\n")
    write(os.path.join(root, "app", "vendor", "lib", "Lib.php"), "<?php\nclass VendorLib {}\n")
    write(os.path.join(root, "docs", "orders.md"), "# Orders\n\nHow orders are listed.\n")
    write(os.path.join(root, "routes.json"), json.dumps([
        {"method": "GET|HEAD", "uri": "api/orders", "action": "App\\Http\\Controllers\\OrderController@index"}]))


def make_web(root: str) -> None:
    write(os.path.join(root, "src", "api.js"),
          "export function loadOrders() {\n  return axios.get('/api/orders')\n}\n")


@unittest.skipUnless(HAS_GRAPHIFY, "needs graphify")
class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = self._tmp.name
        self.home = os.path.join(self.d, "ki")
        self.fake = os.path.join(self.d, "fakebin")
        os.makedirs(self.home)
        os.makedirs(self.fake)
        with open(os.path.join(self.fake, "qmd"), "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(self.fake, "qmd"), 0o755)
        self.env = {**os.environ, "KI_HOME": self.home, "KI_ADDONS": "none", "KI_QMD_BACKEND": "none",
                    "KI_EXTRACT": "0", "KI_COLLECTION": "ki-test-none", "GIT_TERMINAL_PROMPT": "0",
                    "PATH": self.fake + os.pathsep + os.environ["PATH"]}
        for k in ("KI_ROUTES_DIR", "KI_DATABASE_URL", "KI_GRAPH_OUT"):
            self.env.pop(k, None)
        self.addCleanup(self._unlock)

    def _unlock(self):
        for dp, dirs, files in os.walk(self.d):
            for n in dirs:
                try:
                    os.chmod(os.path.join(dp, n), 0o755)
                except OSError:
                    pass

    def config(self, text: str) -> None:
        write(os.path.join(self.home, "ki.projects.toml"), text)

    def ki(self, *args: str, **extra) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", os.path.join(BIN, "ki"), *args], env={**self.env, **extra},
                              capture_output=True, text=True, timeout=300)

    def ok(self, p: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
        self.assertEqual(p.returncode, 0, p.stdout[-1500:] + p.stderr[-1500:])
        return p

    def graph(self) -> dict:
        with open(os.path.join(self.home, "graphify-out", "graph.json"), encoding="utf-8") as f:
            return json.load(f)

    def files_of(self, g: dict, repo: str) -> set[str]:
        return {n.get("source_file") for n in g["nodes"] if n.get("repo") == repo and n.get("source_file")}

    def assert_no_copy(self, sources: list[str]) -> None:
        """No file under the data folder is a copy of a source file, has its path, or holds the marker.
        Left out: a ready route table (`routes.<name>.json`, a route index the build reads, not code) and
        the bare mirror of a git project (cache/git: git objects, the rebuildable cache of the remote)."""
        src_bytes, src_paths = set(), set()
        for root in sources:
            for dp, dirs, files in os.walk(root):
                dirs[:] = [x for x in dirs if x != ".git"]
                files = [n for n in files if n != "routes.json"]
                for n in files:
                    p = os.path.join(dp, n)
                    with open(p, "rb") as f:
                        data = f.read()
                    if len(data) > 20:
                        src_bytes.add(data)
                    src_paths.add(os.path.relpath(p, os.path.dirname(root)))
        for dp, _, files in os.walk(self.home):
            for n in files:
                p = os.path.join(dp, n)
                rel = os.path.relpath(p, self.home)
                if os.path.islink(p) or rel.startswith(os.path.join("cache", "git") + os.sep):
                    continue
                with open(p, "rb") as f:
                    data = f.read()
                self.assertNotIn(data, src_bytes, f"{rel} is a copy of a project file")
                self.assertNotIn(MARKER.encode(), data, f"{rel} holds code text")
                self.assertFalse(any(rel.endswith(s) for s in src_paths), f"{rel} looks like a project file")
        for gone in ("repos", ".docs", ".docs-contracts", ".build-src", ".build-docs", ".build"):
            self.assertFalse(os.path.exists(os.path.join(self.home, gone)), gone)


class PathSource(Case):
    def test_a_read_only_project_builds_and_leaves_no_copy_and_no_trace_in_the_source(self):
        api = os.path.join(self.d, "src", "api")
        make_api(api)
        self.config(f'[[project]]\nname = "api"\ncode = ["{api}/app", "{api}/bootstrap"]\n'
                    f'docs = "{api}/docs"\nroutes = "{api}/routes.json"\n')
        for dp, dirs, files in os.walk(api):
            for n in files:
                os.chmod(os.path.join(dp, n), 0o444)
        for dp, dirs, files in sorted(os.walk(api), reverse=True):
            os.chmod(dp, 0o555)
        before = snapshot(api)
        self.ok(self.ki("build"))
        self.assertEqual(snapshot(api), before)                       # the source is untouched
        g = self.graph()
        files = self.files_of(g, "api")
        self.assertIn("app/Http/Controllers/OrderController.php", files)   # node paths keep their form
        self.assertIn("bootstrap/app.php", files)
        self.assertFalse(any("cache/config.php" in f or "vendor" in f for f in files), files)
        self.assertTrue(any(n.get("type") == "rationale" for n in g["nodes"]))   # enrichers read in place
        self.assertTrue(any(n.get("id") == "db::orders" for n in g["nodes"]))
        self.assert_no_copy([api])

    def test_a_symlinked_project_is_read_behind_the_link(self):
        api = os.path.join(self.d, "src", "api")
        make_api(api)
        link = os.path.join(self.d, "links", "app")
        os.makedirs(os.path.dirname(link))
        os.symlink(os.path.join(api, "app"), link)
        self.config(f'[[project]]\nname = "api"\ncode = ["{link}"]\n')
        self.ok(self.ki("graph"))
        self.assertIn("app/Models/Order.php", self.files_of(self.graph(), "api"))
        self.assert_no_copy([os.path.join(api, "app")])

    def test_an_old_stage_is_removed_after_the_first_good_build(self):
        api = os.path.join(self.d, "src", "api")
        make_api(api)
        write(os.path.join(self.home, "repos", "api", "app", "Old.php"), "<?php class Old {}\n")
        write(os.path.join(self.home, ".docs", "api", "old.md"), "# old\n")
        self.config(f'[[project]]\nname = "api"\ncode = ["{api}/app"]\ndocs = "{api}/docs"\n')
        self.ok(self.ki("build"))
        self.assertFalse(os.path.exists(os.path.join(self.home, "repos")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".docs")))

    def test_a_folder_under_repos_that_is_not_a_stage_is_left_alone(self):
        """`<data>/repos` may be where somebody keeps real checkouts. Only the old stage of a project of
        the config goes, and never a folder that holds a `.git`."""
        api = os.path.join(self.d, "src", "api")
        make_api(api)
        write(os.path.join(self.home, "repos", "api", "app", "Old.php"), "<?php class Old {}\n")
        write(os.path.join(self.home, "repos", "mine", "work.php"), "<?php // my own work\n")
        write(os.path.join(self.home, "repos", "web", ".git", "HEAD"), "ref: refs/heads/main\n")
        write(os.path.join(self.home, "repos", "web", "index.ts"), "export {}\n")
        self.config(f'[[project]]\nname = "api"\ncode = ["{api}/app"]\n\n'
                    f'[[project]]\nname = "web"\ncode = ["{api}/app"]\n')
        p = self.ok(self.ki("build"))
        self.assertFalse(os.path.exists(os.path.join(self.home, "repos", "api")))
        self.assertTrue(os.path.isfile(os.path.join(self.home, "repos", "mine", "work.php")))
        self.assertTrue(os.path.isfile(os.path.join(self.home, "repos", "web", "index.ts")))   # a checkout
        self.assertIn("left in place", p.stdout + p.stderr)
        self.ok(self.ki("clean"))
        self.assertTrue(os.path.isfile(os.path.join(self.home, "repos", "mine", "work.php")))
        self.assertTrue(os.path.isfile(os.path.join(self.home, "repos", "web", "index.ts")))


class GraphOutProject(Case):
    def test_project_mode_writes_only_graphify_out_into_the_project(self):
        api = os.path.join(self.d, "src", "api")
        make_api(api)
        self.config(f'[[project]]\nname = "api"\ncode = ["{api}/app"]\ngraph_out = "project"\n')
        before = snapshot(api)
        self.ok(self.ki("graph"))
        after = snapshot(api)
        changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
        self.assertTrue(changed)
        # only graphify-out/ (and the mtime of the folder that got it)
        self.assertTrue(all(k.startswith("app/graphify-out") or k == "app" for k in changed), sorted(changed))
        self.assertEqual(before["app"][0], after["app"][0])
        self.assertTrue(os.path.isfile(os.path.join(api, "app", "graphify-out", "graph.json")))
        self.assertIn("app/Models/Order.php", self.files_of(self.graph(), "api"))   # the merged graph has it

    def test_project_mode_on_a_read_only_project_fails_loudly(self):
        api = os.path.join(self.d, "src", "api")
        make_api(api)
        os.chmod(os.path.join(api, "app"), 0o555)
        self.config(f'[[project]]\nname = "api"\ncode = ["{api}/app"]\ngraph_out = "project"\n')
        p = self.ki("graph")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('graph_out = "project": cannot write', p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "graphs", "api", "graphify-out", "graph.json")))

    def test_a_project_graph_holds_nothing_of_another_project(self):
        """Access rights: A's graphify-out holds A's own graph; B's files and symbols stay in the KI."""
        api, web = os.path.join(self.d, "src", "api"), os.path.join(self.d, "src", "web")
        make_api(api)
        make_web(web)
        self.config(f'[[project]]\nname = "api"\ncode = ["{api}/app"]\nroutes = "{api}/routes.json"\n\n'
                    f'[[project]]\nname = "web"\ncode = ["{web}/src"]\ncalls = ["{web}/src"]\nserves = "api"\n'
                    'graph_out = "project"\n')
        self.ok(self.ki("graph"))
        # the KI's merged graph links the call to B's controller ...
        g = self.graph()
        ids = {n["id"]: n for n in g["nodes"]}
        self.assertTrue(any(e.get("relation") == "http_request" and ids.get(e["target"], {}).get("repo") == "api"
                            for e in g["links"]))
        # ... but nothing under A's graphify-out names B
        out = os.path.join(web, "src", "graphify-out")
        self.assertTrue(os.path.isfile(os.path.join(out, "graph.json")))
        for dp, _, files in os.walk(out):
            for n in files:
                with open(os.path.join(dp, n), "rb") as f:
                    data = f.read()
                for word in (b"OrderController", b"Order.php", b"orders are listed", api.encode()):
                    self.assertNotIn(word, data, f"{os.path.join(dp, n)} names {word!r}")

    def test_a_git_project_cannot_use_project_mode(self):
        self.config('[[project]]\nname = "g"\ngit = "/nowhere/repo.git"\ngraph_out = "project"\n')
        p = self.ki("graph")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("temporary checkout", p.stderr)


class GitSource(Case):
    def setUp(self):
        super().setUp()
        self.work = os.path.join(self.d, "work", "shop-api")
        make_api(self.work)
        self.bare = os.path.join(self.d, "remote", "shop-api.git")
        g = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
             "GIT_COMMITTER_EMAIL": "t@t"}
        self.genv = g
        for cmd in (["git", "init", "-q", "-b", "main", self.work], ["git", "-C", self.work, "add", "-A"],
                    ["git", "-C", self.work, "commit", "-qm", "one"],
                    ["git", "clone", "-q", "--bare", self.work, self.bare]):
            subprocess.run(cmd, check=True, env=g, capture_output=True)

    def commit(self, rel: str, text: str) -> None:
        write(os.path.join(self.work, rel), text)
        for cmd in (["git", "-C", self.work, "add", "-A"], ["git", "-C", self.work, "commit", "-qm", "more"],
                    ["git", "-C", self.work, "push", "-q", self.bare, "main"]):
            subprocess.run(cmd, check=True, env=self.genv, capture_output=True)

    def test_a_git_project_builds_from_a_mirror_and_keeps_no_checkout(self):
        self.config(f'[[project]]\nname = "api"\ngit = "{self.bare}"\nbranch = "main"\n'
                    'code = ["app"]\ndocs = "docs"\nroutes = "routes.json"\n')
        self.ok(self.ki("build"))
        files = self.files_of(self.graph(), "api")
        self.assertIn("app/Http/Controllers/OrderController.php", files)
        self.assertTrue(os.path.isdir(os.path.join(self.home, "cache", "git", "api.git")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "code-grep", "api")))
        self.assert_no_copy([self.work])
        # a new commit reaches the graph through the mirror
        self.commit("app/Models/Invoice.php", "<?php\nclass Invoice {}\n")
        self.ok(self.ki("update"))
        self.assertIn("app/Models/Invoice.php", self.files_of(self.graph(), "api"))

    def test_the_mirror_keeps_one_commit_and_drops_what_the_repository_deleted(self):
        """The index needs the branch as it is now. History stays out of the data folder: a password that was
        committed once and deleted must not live on in the mirror."""
        self.config(f'[[project]]\nname = "api"\ngit = "file://{self.bare}"\nbranch = "main"\ncode = ["app"]\n')
        self.commit("app/secret.php", "<?php // hunter2\n")
        blob = subprocess.run(["git", "-C", self.work, "rev-parse", "HEAD:app/secret.php"], check=True,
                              capture_output=True, text=True).stdout.strip()
        self.ok(self.ki("graph"))
        os.remove(os.path.join(self.work, "app", "secret.php"))
        self.commit("app/Models/Invoice.php", "<?php\nclass Invoice {}\n")
        self.ok(self.ki("update"))
        mirror = os.path.join(self.home, "cache", "git", "api.git")
        count = subprocess.run(["git", "--git-dir", mirror, "rev-list", "--count", "--all"], check=True,
                               capture_output=True, text=True).stdout.strip()
        self.assertEqual(count, "1")
        gone = subprocess.run(["git", "--git-dir", mirror, "cat-file", "-e", blob], capture_output=True)
        self.assertNotEqual(gone.returncode, 0, "the deleted file is still in the mirror")
        files = self.files_of(self.graph(), "api")
        self.assertIn("app/Models/Invoice.php", files)
        self.assertNotIn("app/secret.php", files)

    def test_keep_repo_keeps_a_full_clone_and_switching_it_off_removes_it(self):
        """`keep_repo = true`: the repository stays in cache/repos/<name>/ with its history (co-change reads
        `git log`, code_grep searches it in place). Off (the default) there is no checkout between builds."""
        cfg = f'[[project]]\nname = "api"\ngit = "file://{self.bare}"\nbranch = "main"\ncode = ["app"]\n'
        self.config(cfg + "keep_repo = true\n")
        self.ok(self.ki("graph"))
        kept = os.path.join(self.home, "cache", "repos", "api", "shop-api")
        self.assertTrue(os.path.isdir(os.path.join(kept, ".git")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "git", "api.git")))
        self.commit("app/Models/Invoice.php", "<?php\nclass Invoice {}\n")
        self.ok(self.ki("update"))
        self.assertTrue(os.path.isfile(os.path.join(kept, "app", "Models", "Invoice.php")))
        self.assertIn("app/Models/Invoice.php", self.files_of(self.graph(), "api"))
        count = subprocess.run(["git", "-C", kept, "rev-list", "--count", "HEAD"], check=True,
                               capture_output=True, text=True).stdout.strip()
        self.assertEqual(count, "2")                                # the history is there
        with open(os.path.join(self.home, "cache", "sources.json")) as f:
            self.assertEqual(json.load(f)["projects"]["api"], [["app", os.path.join(kept, "app")]])
        self.config(cfg)                                            # the box is unticked
        self.ok(self.ki("update"))
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "repos", "api")))
        self.assertTrue(os.path.isdir(os.path.join(self.home, "cache", "git", "api.git")))

    def test_remove_takes_the_kept_repository_with_it(self):
        self.config(f'[[project]]\nname = "api"\ngit = "file://{self.bare}"\ncode = ["app"]\nkeep_repo = true\n')
        self.ok(self.ki("graph"))
        self.assertTrue(os.path.isdir(os.path.join(self.home, "cache", "repos", "api")))
        self.ok(self.ki("remove", "api"))
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "repos", "api")))

    def test_keep_repo_needs_git_and_a_true_or_false(self):
        self.config('[[project]]\nname = "api"\ncode = ["/tmp"]\nkeep_repo = true\n')
        p = self.ki("graph")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("keep_repo", p.stderr)
        self.config(f'[[project]]\nname = "api"\ngit = "{self.bare}"\nkeep_repo = "yes"\n')
        p = self.ki("graph")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("keep_repo", p.stderr)

    def test_a_password_in_the_url_is_refused(self):
        self.config('[[project]]\nname = "api"\ngit = "https://bob:secret@example.com/x.git"\n')
        p = self.ki("graph")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("password", p.stderr)

    def test_a_token_in_the_url_is_refused(self):
        """`https://<token>@host/...` is how a personal access token is put into a URL: no colon, still a secret."""
        self.config('[[project]]\nname = "api"\ngit = "https://ghp_abc123@example.com/x.git"\n')
        p = self.ki("graph")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("password", p.stderr)

    def test_a_failed_fetch_keeps_the_previous_graph(self):
        self.config(f'[[project]]\nname = "api"\ngit = "{self.bare}"\ncode = ["app"]\n')
        self.ok(self.ki("graph"))
        before = self.files_of(self.graph(), "api")
        shutil.move(self.bare, self.bare + ".away")
        p = self.ki("update")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("git", p.stderr)
        self.assertEqual(self.files_of(self.graph(), "api"), before)

    def test_code_grep_keeps_its_own_checkout_only_while_on(self):
        self.config(f'[[project]]\nname = "api"\ngit = "{self.bare}"\ncode = ["app"]\n')
        self.ok(self.ki("graph", KI_ADDONS="code-grep"))
        cg = os.path.join(self.home, "cache", "code-grep", "api")
        self.assertTrue(os.path.isfile(os.path.join(cg, "shop-api", "app", "Models", "Order.php")))
        with open(os.path.join(self.home, "cache", "sources.json")) as f:
            self.assertIn(cg, f.read())
        self.ok(self.ki("graph"))                                  # the add-on is off again
        self.assertFalse(os.path.exists(cg))

    def test_ki_refresh_sees_a_new_commit_on_the_remote(self):
        self.config(f'[[project]]\nname = "api"\ngit = "{self.bare}"\nbranch = "main"\ncode = ["app"]\n')
        refresh = os.path.join(BIN, "ki-refresh")
        log = os.path.join(self.home, "logs", "refresh.log")

        def lines():
            with open(log) as f:
                return len(f.read().splitlines())
        self.ok(subprocess.run(["bash", refresh], env=self.env, capture_output=True, text=True, timeout=300))
        self.assertEqual(lines(), 1)
        self.ok(subprocess.run(["bash", refresh], env=self.env, capture_output=True, text=True, timeout=300))
        self.assertEqual(lines(), 1)                               # no new commit: no build
        self.commit("app/New.php", "<?php\nclass NewOne {}\n")
        self.ok(subprocess.run(["bash", refresh], env=self.env, capture_output=True, text=True, timeout=300))
        self.assertEqual(lines(), 2)


class Commands(Case):
    def test_add_remove_and_clean(self):
        api = os.path.join(self.d, "src", "api")
        make_api(api)
        link = os.path.join(self.d, "links", "api")
        os.makedirs(os.path.dirname(link))
        os.symlink(api, link)
        self.config("")
        p = self.ok(self.ki("add", link))
        self.assertIn("added api", p.stdout)
        with open(os.path.join(self.home, "ki.projects.toml")) as f:
            cfg = f.read()
        self.assertIn(f'code = ["{link}"]', cfg)                   # the link stays the link
        self.assertIn(f'docs = "{link}/docs"', cfg)
        self.assertNotEqual(self.ki("add", link).returncode, 0)     # named twice
        self.ok(self.ki("add", "https://example.com/team/shop-web.git"))
        with open(os.path.join(self.home, "ki.projects.toml")) as f:
            self.assertIn('git  = "https://example.com/team/shop-web.git"', f.read())
        self.ok(self.ki("remove", "shop-web"))
        self.ok(self.ki("graph"))
        self.assertTrue(os.path.isdir(os.path.join(self.home, "cache", "graphs", "api")))
        self.ok(self.ki("remove", "api"))
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "graphs", "api")))
        with open(os.path.join(self.home, "ki.projects.toml")) as f:
            self.assertNotIn("[[project]]", f.read())
        self.ok(self.ki("add", api))
        self.ok(self.ki("graph"))
        self.ok(self.ki("clean"))
        for gone in ("graphify-out", "cache", ".build-src", "repos", ".docs"):
            self.assertFalse(os.path.exists(os.path.join(self.home, gone)), gone)
        self.assertTrue(os.path.isfile(os.path.join(self.home, "ki.projects.toml")))
        self.assertTrue(os.path.isdir(api))


class RemoveFromTheConfig(Case):
    """`ki remove` takes the whole project out of ki.projects.toml, and only that."""
    BLOCK = '[[project]]\nname = "{0}"\ncode = ["/srv/{0}"]\n\n'
    SUB = '[project.settings]\nscan_chars = {0}\n\n[[project.extra]]\nx = {0}\n\n'

    def path(self) -> str:
        return os.path.join(self.home, "ki.projects.toml")

    def parsed(self) -> dict:
        with open(self.path(), "rb") as f:
            return tomllib.load(f)

    def test_the_tables_of_the_project_go_with_it(self):
        tail = '[[source]]\nname = "s"\n'
        self.config(self.BLOCK.format("a") + self.SUB.format(1) + self.BLOCK.format("b") + self.SUB.format(2)
                    + self.BLOCK.format("c") + self.SUB.format(3) + tail)
        before = self.parsed()
        self.ok(self.ki("remove", "b"))
        self.assertEqual(self.parsed(), {**before, "project": [before["project"][0], before["project"][2]]})
        self.ok(self.ki("remove", "a"))
        self.ok(self.ki("remove", "c"))
        self.assertEqual(self.parsed(), {"source": [{"name": "s"}]})

    def test_a_result_that_is_not_right_is_not_written(self):
        text = self.BLOCK.format("a") + '[[project]]\nname = "b"\nnested = [\n["x"],\n["y"]]\n'
        self.config(text)
        p = self.ki("remove", "b")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("was not changed", p.stderr)
        with open(self.path()) as f:
            self.assertEqual(f.read(), text)
        self.assertFalse(os.path.exists(self.path() + ".new"))


class CodeGrepInPlace(Case):
    def test_code_grep_searches_the_project_where_it_lives(self):
        api = os.path.join(self.d, "src", "api")
        make_api(api)
        self.config(f'[[project]]\nname = "api"\ncode = ["{api}/app", "{api}/bootstrap"]\n')
        self.ok(self.ki("graph"))
        script = ("import sys, ki_core; print(ki_core.call_tool('code_grep', {'pattern': sys.argv[1]}, None))")
        for rg in ("on", "off"):
            env = {**self.env, "KI_ADDONS": "code-grep", "PYTHONPATH": BIN}
            if rg == "off":
                env["PATH"] = self.fake + os.pathsep + "/usr/bin:/bin"
                if shutil.which("rg", path=env["PATH"]):
                    continue
            out = subprocess.run(["python3", "-c", script, MARKER], env=env, capture_output=True, text=True,
                                 timeout=60).stdout
            self.assertIn("api:app/Http/Controllers/OrderController.php:6:", out, out)
            out = subprocess.run(["python3", "-c", script, "VendorLib|hunter2"], env=env, capture_output=True,
                                 text=True, timeout=60).stdout
            self.assertIn("(no matches)", out, out)              # the filter holds: vendor/, bootstrap/cache



class LinksToLeftOutFiles(unittest.TestCase):
    """A link inside the project that points at a file the filter leaves out (`notes.php -> .env`) is
    not a way around the filter: a reader that works in place would open the secret behind it."""

    def test_a_link_to_an_excluded_file_is_not_walked_and_not_read(self):
        import sys
        sys.path.insert(0, BIN)
        import project_files
        with tempfile.TemporaryDirectory() as d:
            app = os.path.join(d, "app")
            write(os.path.join(app, ".env"), "DB_PASSWORD=hunter2\n")
            write(os.path.join(app, "bootstrap", "cache", "config.php"), "<?php return ['password' => 'hunter2'];\n")
            write(os.path.join(app, "ok.php"), "<?php\n")
            write(os.path.join(app, "real", "a.php"), "<?php\n")
            os.symlink(".env", os.path.join(app, "notes.php"))
            os.symlink("bootstrap/cache/config.php", os.path.join(app, "conf.php"))
            os.symlink("notes.php", os.path.join(app, "chain.php"))          # a link to a link to .env
            os.symlink("real/a.php", os.path.join(app, "alias.php"))         # an honest link stays
            tree = project_files.Tree({"p": [("app", app)]}, d, True)
            seen = sorted(rel for _n, rel, _p, _r in tree.files())
            self.assertEqual(seen, ["app/alias.php", "app/ok.php", "app/real/a.php"])
            for rel in ("app/notes.php", "app/conf.php", "app/chain.php"):
                self.assertIsNone(tree.read("p", rel), rel)
            self.assertFalse(any("hunter2" in line or "notes.php" in line for line in project_files.manifest([app])))


if __name__ == "__main__":
    unittest.main()
