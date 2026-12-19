#!/usr/bin/env python3
"""Projects from a code host: `[[source]]` in ki.projects.toml, `ki sync`, and the sync step of ki-refresh.

A source names an organisation (GitHub) or a group (GitLab, also self-hosted). `ki sync` lists its
repositories through the host's REST API and writes `<data>/synced-projects.json`; the build reads it next to
the hand-written `[[project]]` blocks, which win on a name. The host is a local HTTP server here: no
network. The token comes only from the environment and must not land anywhere under the data folder.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from _kitest import BIN

import sync_sources

HAS_GRAPHIFY = shutil.which("graphify") is not None
TOKEN = "tok-Zq9-SECRET-4711"


def write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class FakeHost:
    """A code host API on 127.0.0.1. `pages` maps a path (without the query) to a list of answers, one
    per `page` query value (1, 2, ...); an answer is a list of repositories or (status, headers, body)."""

    def __init__(self):
        self.pages: dict[str, list] = {}
        self.requests: list[tuple[str, dict]] = []
        self.delay = 0.0
        host = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                host.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                if host.delay:
                    time.sleep(host.delay)
                url = urllib.parse.urlsplit(self.path)
                q = urllib.parse.parse_qs(url.query)
                # `page=N` (GitHub, GitLab, Gitea, Bitbucket Cloud) or `start=N-1` (Bitbucket Data Center)
                page = int(q["page"][0]) if "page" in q else int(q.get("start", ["0"])[0]) + 1
                answers = host.pages.get(url.path)
                if answers is None or page > len(answers):
                    return self.answer(404, {}, {"message": "Not Found"})
                a = answers[page - 1]
                if isinstance(a, tuple):
                    return self.answer(*a)
                headers = {}
                if page < len(answers):
                    q = urllib.parse.parse_qs(url.query)
                    q["page"] = [str(page + 1)]
                    nxt = f"{host.base}{url.path}?{urllib.parse.urlencode(q, doseq=True)}"
                    headers["Link"] = f'<{nxt}>; rel="next", <{host.base}{url.path}?page=1>; rel="first"'
                return self.answer(200, headers, a)

            def answer(self, status, headers, body):
                data = json.dumps(body).encode() if not isinstance(body, bytes) else body
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def gh(name: str, clone: str = "", **kw) -> dict:
    repo = {"name": name, "full_name": f"acme/{name}", "clone_url": clone or f"https://git.example/acme/{name}.git",
            "ssh_url": f"git@git.example:acme/{name}.git", "default_branch": "main", "archived": False,
            "fork": False, "visibility": "public", "private": False, "size": 12}
    repo.update(kw)
    return repo


def gl(rel: str, group: str = "acme", **kw) -> dict:
    path = f"{group}/{rel}"
    repo = {"path": rel.rsplit("/", 1)[-1], "path_with_namespace": path,
            "http_url_to_repo": f"https://gitlab.example/{path}.git", "ssh_url_to_repo": f"git@gitlab.example:{path}.git",
            "default_branch": "main", "archived": False, "visibility": "private", "empty_repo": False}
    repo.update(kw)
    return repo


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = self._tmp.name
        self.home = os.path.join(self.d, "ki")
        self.userhome = os.path.join(self.d, "home")
        os.makedirs(self.home)
        os.makedirs(self.userhome)
        self.fake = os.path.join(self.d, "fakebin")
        os.makedirs(self.fake)
        self.qmd_log = os.path.join(self.d, "qmd.log")
        # a fake qmd that notes the files the docs build hands it
        write(os.path.join(self.fake, "qmd"),
              "#!/bin/sh\nif [ \"$1\" = update ]; then find \"$KI_HOME/.build-docs/docs\" -type f | sort >>"
              + self.qmd_log + "; fi\nexit 0\n")
        os.chmod(os.path.join(self.fake, "qmd"), 0o755)
        self.host = FakeHost()
        self.addCleanup(self.host.close)
        self.env = {**os.environ, "KI_HOME": self.home, "HOME": self.userhome, "KI_ADDONS": "none",
                    "KI_QMD_BACKEND": "none", "KI_EXTRACT": "0", "KI_COLLECTION": "ki-test-none",
                    "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
                    "PATH": self.fake + os.pathsep + os.environ["PATH"]}
        for k in ("KI_ROUTES_DIR", "KI_DATABASE_URL", "KI_GRAPH_OUT", "KI_GITHUB_TOKEN", "KI_GITLAB_TOKEN",
                  "GITHUB_TOKEN", "GH_TOKEN", "GITLAB_TOKEN", "GIT_ASKPASS", "SSH_ASKPASS", "GIT_CONFIG_COUNT",
                  "KI_SYNC_INTERVAL", "KI_SYNC_TIMEOUT"):
            self.env.pop(k, None)

    @property
    def cfg_path(self) -> str:
        return os.path.join(self.home, "ki.projects.toml")

    @property
    def synced_path(self) -> str:
        return os.path.join(self.home, "synced-projects.json")

    def config(self, text: str) -> None:
        write(self.cfg_path, text)

    def source(self, extra: str = "", host: str = "github", org: str = "acme") -> str:
        return f'[[source]]\nhost = "{host}"\norg = "{org}"\nurl = "{self.host.base}"\n{extra}'

    def ki(self, *args: str, **extra) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", os.path.join(BIN, "ki"), *args], env={**self.env, **extra},
                              capture_output=True, text=True, timeout=300)

    def ok(self, p: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
        self.assertEqual(p.returncode, 0, p.stdout[-2000:] + p.stderr[-2000:])
        return p

    def synced(self) -> dict:
        with open(self.synced_path, encoding="utf-8") as f:
            return json.load(f)

    def names(self) -> list[str]:
        return sorted(p["name"] for p in self.synced()["projects"])

    def gh_pages(self, *pages, org: str = "acme") -> None:
        self.host.pages[f"/api/v3/orgs/{org}/repos"] = list(pages)

    def assert_token_nowhere(self, *outputs: str, but: str = "") -> None:
        for out in outputs:
            self.assertNotIn(TOKEN, out)
        for root in (self.home, self.userhome):
            for dp, _dirs, files in os.walk(root):
                for n in files:
                    p = os.path.join(dp, n)
                    if os.path.islink(p) or p == but:
                        continue
                    with open(p, "rb") as f:
                        self.assertNotIn(TOKEN.encode(), f.read(), f"the token is in {p}")


class Listing(Case):
    def test_the_server_knows_a_synced_project(self):
        """After `ki sync`, a server process started on this data folder has the synced projects among its
        own, with the remote and branch for the provenance of an answer; a hand-written block wins."""
        self.config('[[project]]\nname = "web"\ncode = "/srv/web"\n\n' + self.source())
        self.gh_pages([gh("api", default_branch="trunk"), gh("web")])
        self.ok(self.ki("sync"))
        code = ("import json, ki_core\n"
                "b = {x['name']: x for x in ki_core._project_blocks()}\n"
                "print(json.dumps({'names': sorted(ki_core.PROJECTS), 'api': ki_core._project_facts(b['api']),"
                " 'web': b['web'].get('code')}))")
        p = subprocess.run([sys.executable, "-c", code], env={**self.env, "PYTHONPATH": BIN}, cwd=self.home,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        got = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertEqual(got["names"], ["api", "web"])
        self.assertEqual(got["api"], {"project": "api", "channel": "git", "branch": "trunk",
                                      "remote": "https://git.example/acme/api.git"})
        self.assertEqual(got["web"], "/srv/web")

    def test_an_org_is_listed_page_by_page_into_the_synced_list(self):
        self.config(self.source())
        self.gh_pages([gh("api"), gh("web", visibility="private", private=True)], [gh("billing", default_branch="trunk")])
        p = self.ok(self.ki("sync"))
        self.assertIn("3", p.stdout)
        self.assertEqual(self.names(), ["api", "billing", "web"])
        by = {r["name"]: r for r in self.synced()["projects"]}
        self.assertEqual(by["billing"]["branch"], "trunk")
        self.assertEqual(by["api"]["git"], "https://git.example/acme/api.git")
        self.assertEqual(by["api"]["docs"], "docs")
        # the door for permissions: host, full path and visibility of each repository
        self.assertEqual(by["web"]["visibility"], "private")
        self.assertEqual(by["web"]["path"], "acme/web")
        self.assertEqual(by["web"]["host"], "127.0.0.1:" + self.host.base.rsplit(":", 1)[1])
        first = self.host.requests[0][0]
        self.assertTrue(first.startswith("/api/v3/orgs/acme/repos?"), first)
        self.assertIn("per_page=100", first)
        with open(self.cfg_path) as f:
            self.assertNotIn("billing", f.read())                  # the user's config is never rewritten

    def test_include_exclude_archived_and_forks(self):
        repos = [gh("api"), gh("api-old"), gh("web"), gh("tools"), gh("api-legacy", archived=True),
                 gh("api-fork", fork=True)]
        self.gh_pages(repos)
        self.config(self.source('include = ["api*", "web"]\nexclude = ["*-old"]\n'))
        self.ok(self.ki("sync"))
        self.assertEqual(self.names(), ["api", "web"])
        self.config(self.source('include = ["api*"]\narchived = true\nforks = true\n'))
        self.ok(self.ki("sync"))
        self.assertEqual(self.names(), ["api", "api-fork", "api-legacy", "api-old"])

    def test_an_empty_repository_is_left_out(self):
        self.gh_pages([gh("api"), gh("new", size=0)])
        self.config(self.source())
        p = self.ok(self.ki("sync"))
        self.assertEqual(self.names(), ["api"])
        self.assertIn("new", p.stdout + p.stderr)

    def test_a_user_account_works_like_an_org(self):
        self.host.pages["/api/v3/users/bob/repos"] = [[gh("dotfiles")]]
        self.config(self.source(org="bob"))
        self.ok(self.ki("sync"))
        self.assertEqual(self.names(), ["dotfiles"])

    def test_gitlab_group_with_subgroups_and_prefix(self):
        self.host.pages["/api/v4/groups/acme/projects"] = [
            [gl("api", visibility="internal"), gl("backend/api"), gl("empty", empty_repo=True),
             gl("old", archived=True)]]
        self.config(self.source('prefix = "gl-"\n', host="gitlab"))
        self.ok(self.ki("sync", KI_GITLAB_TOKEN=TOKEN))
        self.assertEqual(self.names(), ["gl-api", "gl-backend-api"])
        by = {r["name"]: r for r in self.synced()["projects"]}
        self.assertEqual(by["gl-api"]["visibility"], "internal")
        self.assertEqual(by["gl-backend-api"]["path"], "acme/backend/api")
        path, headers = self.host.requests[0]
        self.assertIn("include_subgroups=true", path)
        self.assertEqual(headers.get("private-token"), TOKEN)

    def test_ssh_clone_urls(self):
        self.gh_pages([gh("api")])
        self.config(self.source('clone = "ssh"\n'))
        self.ok(self.ki("sync"))
        self.assertEqual(self.synced()["projects"][0]["git"], "git@git.example:acme/api.git")

    def test_two_sources_with_one_name_keep_the_first(self):
        self.gh_pages([gh("api")])
        self.host.pages["/api/v3/orgs/other/repos"] = [[gh("api", clone="https://git.example/other/api.git")]]
        self.config(self.source() + self.source(org="other"))
        p = self.ki("sync")
        self.assertEqual(self.names(), ["api"])
        self.assertEqual(self.synced()["projects"][0]["path"], "acme/api")
        self.assertIn("prefix", p.stdout + p.stderr)

    def test_bad_source_blocks_are_refused(self):
        for bad, word in (('[[source]]\nhost = "sourcehut"\norg = "a"\n', "host"),
                          ('[[source]]\nhost = "github"\n', "org"),
                          (self.source('colour = "red"\n'), "colour"),
                          (self.source('include = "api"\n'), "include")):
            self.config(bad)
            p = self.ki("sync")
            self.assertNotEqual(p.returncode, 0, bad)
            self.assertIn(word, p.stderr, bad)


class Limits(Case):
    def first_sync(self):
        self.gh_pages([gh("api"), gh("web")])
        self.config(self.source())
        self.ok(self.ki("sync"))
        return self.synced()["projects"]

    def assert_kept(self, before: list) -> None:
        """The projects stay as they were; the source's entry notes the error."""
        data = self.synced()
        self.assertEqual(data["projects"], before, "a failed sync changed the list")
        self.assertIn("error", next(iter(data["sources"].values())))

    def test_a_rate_limit_stops_with_a_clear_message_and_keeps_the_list(self):
        before = self.first_sync()
        self.gh_pages((403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 600)},
                       {"message": "API rate limit exceeded"}))
        p = self.ki("sync")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("rate limit", p.stderr)
        self.assert_kept(before)
        self.gh_pages((429, {"Retry-After": "30"}, {"message": "slow down"}))
        p = self.ki("sync")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("rate limit", p.stderr)
        self.assert_kept(before)

    def test_a_server_error_or_an_error_on_page_two_keeps_the_list(self):
        before = self.first_sync()
        self.gh_pages((502, {}, {"message": "bad gateway"}))
        self.assertNotEqual(self.ki("sync").returncode, 0)
        self.assert_kept(before)
        self.gh_pages([gh("api")], (500, {}, {"message": "boom"}))
        self.assertNotEqual(self.ki("sync").returncode, 0)
        self.assert_kept(before)

    def test_an_empty_answer_after_a_full_one_keeps_the_list(self):
        before = self.first_sync()
        self.gh_pages([])
        p = self.ki("sync")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no repositories", p.stderr)
        self.assert_kept(before)

    def test_a_cap_on_the_number_of_repositories(self):
        self.gh_pages([gh("a"), gh("b"), gh("c")])
        self.config(self.source("max_repos = 2\n"))
        p = self.ki("sync")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("max_repos", p.stderr)
        self.assertFalse(os.path.exists(self.synced_path) and self.names())

    def test_a_slow_host_times_out_and_keeps_the_list(self):
        before = self.first_sync()
        self.host.delay = 3
        p = self.ki("sync", KI_SYNC_TIMEOUT="1")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("timed out", p.stderr)
        self.assert_kept(before)

    def test_a_failed_source_keeps_its_projects_while_another_one_updates(self):
        self.gh_pages([gh("api")])
        self.host.pages["/api/v3/orgs/other/repos"] = [[gh("tools")]]
        self.config(self.source() + self.source(org="other"))
        self.ok(self.ki("sync"))
        self.gh_pages((500, {}, {"message": "boom"}))
        self.host.pages["/api/v3/orgs/other/repos"] = [[gh("tools"), gh("lib")]]
        self.assertNotEqual(self.ki("sync").returncode, 0)
        self.assertEqual(self.names(), ["api", "lib", "tools"])


class Removal(Case):
    def test_a_repository_gone_from_the_host_leaves_the_list_and_its_cache_but_hand_written_stays(self):
        api_dir = os.path.join(self.d, "src", "api")
        os.makedirs(api_dir)
        cfg = f'[[project]]\nname = "api"\ncode = ["{api_dir}"]\n\n' + self.source()
        self.config(cfg)
        self.gh_pages([gh("api"), gh("web"), gh("billing")])
        self.ok(self.ki("sync"))
        for n in ("api", "web", "billing"):
            os.makedirs(os.path.join(self.home, "cache", "graphs", n, "graphify-out"))
            os.makedirs(os.path.join(self.home, "cache", "git", f"{n}.git"))
        self.gh_pages([gh("billing")])                      # api and web are gone from the host
        p = self.ok(self.ki("sync"))
        self.assertEqual(self.names(), ["billing"])
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "graphs", "web")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "git", "web.git")))
        self.assertIn("web", p.stdout)
        # `api` is hand-written: its build data stays and the config is not touched
        self.assertTrue(os.path.isdir(os.path.join(self.home, "cache", "graphs", "api")))
        self.assertTrue(os.path.isdir(os.path.join(self.home, "cache", "git", "api.git")))
        with open(self.cfg_path) as f:
            self.assertEqual(f.read(), cfg)

    def test_a_source_taken_out_of_the_config_drops_its_projects(self):
        self.gh_pages([gh("web")])
        self.config(self.source())
        self.ok(self.ki("sync"))
        os.makedirs(os.path.join(self.home, "cache", "graphs", "web"))
        self.config("")
        self.ok(self.ki("sync"))
        self.assertEqual(self.names(), [])
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "graphs", "web")))


class Secrets(Case):
    def test_the_token_goes_only_into_the_request_header(self):
        self.gh_pages([gh("api")], [gh("web")])
        self.config(self.source())
        p = self.ok(self.ki("sync", KI_GITHUB_TOKEN=TOKEN))
        for path, headers in self.host.requests:
            self.assertEqual(headers.get("authorization"), f"Bearer {TOKEN}", path)
            self.assertNotIn(TOKEN, path)
        self.assert_token_nowhere(p.stdout, p.stderr)

    def test_token_env_names_another_variable(self):
        self.gh_pages([gh("api")])
        self.config(self.source('token_env = "KI_ACME_TOKEN"\n'))
        self.ok(self.ki("sync", KI_ACME_TOKEN=TOKEN))
        self.assertEqual(self.host.requests[0][1].get("authorization"), f"Bearer {TOKEN}")

    def test_an_error_answer_that_echoes_the_token_does_not_reach_the_output(self):
        self.gh_pages((401, {}, {"message": f"Bad credentials {TOKEN}"}))
        self.config(self.source())
        p = self.ki("sync", KI_GITHUB_TOKEN=TOKEN)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("401", p.stderr)
        self.assert_token_nowhere(p.stdout, p.stderr)

    def test_a_token_cut_by_the_length_limit_of_an_error_does_not_leak_its_start(self):
        # The message is cut to 200 characters. Cut first and masked after, a token across the cut left its
        # first characters in the output.
        self.gh_pages((401, {}, {"message": "x" * 190 + TOKEN}))
        self.config(self.source())
        p = self.ki("sync", KI_GITHUB_TOKEN=TOKEN)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn(TOKEN[:8], p.stdout + p.stderr)
        self.assertEqual(sync_sources._scrub("y" * 195 + TOKEN, TOKEN), "y" * 195 + "***")

    def test_a_redirect_to_another_host_gets_no_token(self):
        other = FakeHost()
        self.addCleanup(other.close)
        other.pages["/api/v3/orgs/acme/repos"] = [[gh("api")]]
        self.gh_pages((302, {"Location": f"{other.base}/api/v3/orgs/acme/repos"}, b""))
        self.config(self.source())
        p = self.ki("sync", KI_GITHUB_TOKEN=TOKEN)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("redirect", p.stderr)
        for _path, headers in other.requests:
            self.assertNotIn("authorization", headers)

    def test_a_next_page_on_another_host_is_refused(self):
        other = FakeHost()
        self.addCleanup(other.close)
        self.gh_pages((200, {"Link": f'<{other.base}/steal?page=2>; rel="next"'}, [gh("api")]))
        self.config(self.source())
        p = self.ki("sync", KI_GITHUB_TOKEN=TOKEN)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(other.requests, [])

    def test_a_token_is_never_sent_over_plain_http_to_another_machine(self):
        self.config('[[source]]\nhost = "gitlab"\norg = "acme"\nurl = "http://gitlab.invalid"\n')
        p = self.ki("sync", KI_GITLAB_TOKEN=TOKEN)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("https", p.stderr)

    def test_a_token_in_the_config_is_refused(self):
        self.config(self.source(f'token = "{TOKEN}"\n'))
        p = self.ki("sync")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("environment", p.stderr)
        self.assert_token_nowhere(p.stdout, p.stderr, but=self.cfg_path)      # the user wrote it there
        # the build refuses it too, without echoing it
        p = self.ki("graph")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("environment", p.stderr)
        self.assert_token_nowhere(p.stdout, p.stderr, but=self.cfg_path)

    def test_a_clone_url_with_a_password_is_left_out(self):
        self.gh_pages([gh("api"), gh("web", clone=f"https://bob:{TOKEN}@git.example/acme/web.git")])
        self.config(self.source())
        p = self.ki("sync")
        self.assertEqual(self.names(), ["api"])
        self.assert_token_nowhere(p.stdout, p.stderr)

    def test_git_gets_the_token_from_the_environment_and_no_helper_stores_it(self):
        """The credential helper lives in GIT_CONFIG_* variables of the build process: no file, no argv, no
        URL. A `store` helper in the user's git config must not write the token to ~/.git-credentials."""
        write(os.path.join(self.userhome, ".gitconfig"), "[credential]\n\thelper = store\n")
        self.config(self.source())
        hostport = self.host.base.split("://", 1)[1]
        script = (f'eval "$(python3 {BIN}/sync_sources.py git-env "$KI_HOME/ki.projects.toml")"\n'
                  f'printf "protocol=http\\nhost={hostport}\\n\\n" | git credential fill\n'
                  f'printf "protocol=http\\nhost={hostport}\\nusername=x-access-token\\npassword=$KI_GITHUB_TOKEN\\n\\n"'
                  ' | git credential approve\n')
        p = subprocess.run(["bash", "-c", script], env={**self.env, "KI_GITHUB_TOKEN": TOKEN},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"password={TOKEN}", p.stdout)
        self.assertIn("username=x-access-token", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.userhome, ".git-credentials")))
        shown = subprocess.run(["python3", os.path.join(BIN, "sync_sources.py"), "git-env", self.cfg_path],
                               env={**self.env, "KI_GITHUB_TOKEN": TOKEN}, capture_output=True, text=True)
        self.assertNotIn(TOKEN, shown.stdout + shown.stderr)
        self.assert_token_nowhere()


class GitHttp:
    """A smart-HTTP git server (git http-backend) that wants Basic auth with the token as the password."""

    def __init__(self, root: str, token: str):
        self.root = root
        srv = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.cgi()

            def do_POST(self):
                self.cgi()

            def cgi(self):
                want = "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
                if self.headers.get("Authorization") != want:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="git"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                url = urllib.parse.urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                env = {"PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": srv.root, "GIT_HTTP_EXPORT_ALL": "1",
                       "PATH_INFO": urllib.parse.unquote(url.path), "QUERY_STRING": url.query,
                       "REQUEST_METHOD": self.command, "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                       "CONTENT_LENGTH": str(len(body)), "REMOTE_USER": "x-access-token",
                       "GIT_PROTOCOL": self.headers.get("Git-Protocol", "")}
                out = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True).stdout
                head, _, rest = out.partition(b"\r\n\r\n")
                status = 200
                headers = []
                for line in head.split(b"\r\n"):
                    k, _, v = line.decode().partition(":")
                    if k.lower() == "status":
                        status = int(v.strip().split()[0])
                    elif k:
                        headers.append((k, v.strip()))
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(rest)))
                self.end_headers()
                self.wfile.write(rest)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@unittest.skipUnless(HAS_GRAPHIFY, "needs graphify")
class Build(Case):
    def setUp(self):
        super().setUp()
        self.genv = {**self.env, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                     "GIT_COMMITTER_EMAIL": "t@t"}
        self.remote = os.path.join(self.d, "remote")

    def repo(self, name: str, files: dict[str, str]) -> str:
        work = os.path.join(self.d, "work", name)
        for rel, text in files.items():
            write(os.path.join(work, rel), text)
        bare = os.path.join(self.remote, "acme", f"{name}.git")
        for cmd in (["git", "init", "-q", "-b", "main", work], ["git", "-C", work, "add", "-A"],
                    ["git", "-C", work, "commit", "-qm", "one"], ["git", "clone", "-q", "--bare", work, bare]):
            subprocess.run(cmd, check=True, env=self.genv, capture_output=True)
        return bare

    def graph_files(self, repo: str) -> set[str]:
        with open(os.path.join(self.home, "graphify-out", "graph.json"), encoding="utf-8") as f:
            g = json.load(f)
        return {n.get("source_file") for n in g["nodes"] if n.get("repo") == repo and n.get("source_file")}

    def test_a_synced_repository_is_built_with_its_docs_and_readme(self):
        bare = self.repo("shop", {"app/Models/Order.php": "<?php\nnamespace App\\Models;\nclass Order {}\n",
                                  "docs/orders.md": "# Orders\n\nHow orders work.\n",
                                  "README.md": "# Shop\n\nThe shop.\n", "notes/other.md": "# Other\n"})
        self.gh_pages([gh("shop", clone=f"file://{bare}")])
        self.config(self.source())
        self.ok(self.ki("sync"))
        self.ok(self.ki("build"))
        self.assertIn("shop/app/Models/Order.php", self.graph_files("shop"))
        with open(self.qmd_log) as f:
            staged = [os.path.relpath(x, os.path.join(self.home, ".build-docs", "docs")) for x in f.read().split()]
        self.assertIn("shop/orders.md", staged)
        self.assertIn("shop/README.md", staged)
        self.assertNotIn("shop/other.md", staged)

    def mcp(self, *calls: tuple, **env) -> list[dict]:
        """The answers of a real server process (bin/ki-mcp) on this data folder to these tool calls."""
        lines = [json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                             "params": {"name": name, "arguments": args}}) for i, (name, args) in enumerate(calls, 1)]
        p = subprocess.run([sys.executable, os.path.join(BIN, "ki-mcp")], input="\n".join(lines) + "\n",
                           env={**self.env, "KI_LOCAL_PATHS": "off", **env}, cwd=self.home, capture_output=True,
                           text=True, timeout=180)
        out = [json.loads(x)["result"] for x in p.stdout.splitlines() if x.strip()]
        self.assertEqual(len(out), len(calls), p.stderr[-2000:])
        return out

    def test_a_running_server_answers_for_a_synced_project_and_says_where_it_came_from(self):
        """The whole way: the host lists a repository, `ki sync`, `ki build`, then a server process on that
        data folder. It takes the synced project in `project`, and the provenance of its answer names the
        remote, the branch and the commit the build saw."""
        bare = self.repo("shop", {"app/Models/Order.php": "<?php\nnamespace App\\Models;\nclass Order {}\n",
                                  "docs/orders.md": "# Orders\n\nHow orders work.\n"})
        head = subprocess.run(["git", "-C", bare, "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
        self.gh_pages([gh("shop", clone=f"file://{bare}")])
        self.config(self.source())
        self.ok(self.ki("sync"))
        self.ok(self.ki("build"))
        explain, unknown, everything = self.mcp(("graph_explain", {"symbol": "Order", "project": "shop"}),
                                                ("graph_explain", {"symbol": "Order", "project": "nothere"}),
                                                ("repo_map", {}))
        self.assertFalse(explain["isError"], explain["content"][0]["text"])
        self.assertIn("app/Models/Order.php", explain["content"][0]["text"])
        facts = explain["_meta"]["ki/provenance"]
        self.assertEqual(facts["projects"], [{"project": "shop", "channel": "git", "remote": f"file://{bare}",
                                              "branch": "main", "commit": head}])
        self.assertEqual(facts["coverage"], "complete")
        self.assertTrue(any(s["path"].endswith("app/Models/Order.php") for s in facts["sources"]), facts["sources"])
        self.assertTrue(unknown["isError"])
        self.assertIn("nothere", unknown["content"][0]["text"])
        self.assertIn("shop", everything["content"][0]["text"])

    def build_heads(self) -> list[str]:
        with open(os.path.join(self.home, "logs", "build-heads.txt"), encoding="utf-8") as f:
            return [x for x in f.read().splitlines() if x]

    def test_the_build_records_the_commit_of_a_local_checkout_and_keeps_it_when_a_build_fails(self):
        """The commits in the provenance are those of the graph that was built, not of a build that failed."""
        local = os.path.join(self.d, "local", "api")
        write(os.path.join(local, "app", "One.php"), "<?php\nclass One {}\n")
        for cmd in (["git", "init", "-q", "-b", "main", local], ["git", "-C", local, "add", "-A"],
                    ["git", "-C", local, "commit", "-qm", "one"]):
            subprocess.run(cmd, check=True, env=self.genv, capture_output=True)
        first = subprocess.run(["git", "-C", local, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.config(f'[[project]]\nname = "api"\ncode = ["{local}/app"]\n')
        self.ok(self.ki("graph"))
        self.assertEqual(self.build_heads(), [f"{os.path.realpath(local)} {first}"])
        facts = self.mcp(("graph_explain", {"symbol": "One"}))[0]["_meta"]["ki/provenance"]
        self.assertEqual(facts["projects"], [{"project": "api", "channel": "local", "commit": first}])
        # a new commit and a build that stops before its graph is done: the old commit stays
        write(os.path.join(local, "app", "Two.php"), "<?php\nclass Two {}\n")
        subprocess.run(["git", "-C", local, "add", "-A"], check=True, env=self.genv, capture_output=True)
        subprocess.run(["git", "-C", local, "commit", "-qm", "two"], check=True, env=self.genv, capture_output=True)
        second = subprocess.run(["git", "-C", local, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.config('[[project]]\nname = "api"\ncode = [\n')
        self.assertNotEqual(self.ki("graph").returncode, 0)
        self.assertEqual(self.build_heads(), [f"{os.path.realpath(local)} {first}"])
        # a build whose other project cannot be reached is an error, but the graph of `api` is built: its
        # new commit is recorded, and the project that failed gets no commit
        self.config(f'[[project]]\nname = "api"\ncode = ["{local}/app"]\n\n[[project]]\nname = "gone"\n'
                    f'git = "file://{self.d}/nothing.git"\n')
        self.assertNotEqual(self.ki("graph").returncode, 0)
        self.assertEqual(self.build_heads(), [f"{os.path.realpath(local)} {second}"])

    def test_a_folder_the_repository_around_it_does_not_track_gets_no_commit(self):
        """A plain folder inside somebody's checkout, ignored or never added, is under no version control:
        the HEAD of the repository around it says nothing about its files. Found 2026-12-19: a mailbox in a
        git-ignored folder of the KI checkout was reported with the commit of the KI checkout."""
        outer = os.path.join(self.d, "local", "outer")
        write(os.path.join(outer, "README.md"), "# outer\n")
        write(os.path.join(outer, ".gitignore"), "/work/\n")
        for cmd in (["git", "init", "-q", "-b", "main", outer], ["git", "-C", outer, "add", "-A"],
                    ["git", "-C", outer, "commit", "-qm", "one"]):
            subprocess.run(cmd, check=True, env=self.genv, capture_output=True)
        write(os.path.join(outer, "work", "mail", "Fetch.php"), "<?php\nclass Fetch {}\n")
        write(os.path.join(outer, "loose", "Loose.php"), "<?php\nclass Loose {}\n")      # not ignored, never added
        self.config(f'[[project]]\nname = "mail"\ncode = ["{outer}/work/mail"]\n\n'
                    f'[[project]]\nname = "loose"\ncode = ["{outer}/loose"]\n')
        self.ok(self.ki("graph"))
        self.assertEqual(self.build_heads(), [])
        facts = self.mcp(("graph_explain", {"symbol": "Fetch"}))[0]["_meta"]["ki/provenance"]
        self.assertEqual(facts["projects"], [{"project": "mail", "channel": "local"}])

    def test_a_hand_written_project_wins_over_a_synced_one(self):
        bare = self.repo("api", {"app/FromHost.php": "<?php\nclass FromHost {}\n"})
        local = os.path.join(self.d, "local", "api")
        write(os.path.join(local, "app", "FromDisk.php"), "<?php\nclass FromDisk {}\n")
        self.gh_pages([gh("api", clone=f"file://{bare}")])
        self.config(f'[[project]]\nname = "api"\ncode = ["{local}/app"]\n\n' + self.source())
        self.ok(self.ki("sync"))
        self.ok(self.ki("graph"))
        files = self.graph_files("api")
        self.assertIn("app/FromDisk.php", files)
        self.assertNotIn("api/app/FromHost.php", files)

    def test_a_private_repository_is_fetched_with_the_token_from_the_environment_only(self):
        self.repo("secret-app", {"app/Hidden.php": "<?php\nclass Hidden {}\n"})
        git = GitHttp(self.remote, TOKEN)
        self.addCleanup(git.close)
        clone = f"{git.base}/acme/secret-app.git"
        self.gh_pages([gh("secret-app", clone=clone, visibility="private", private=True)])
        # The API host and the git host are one server name in real life: point the source at the git
        # server's address, and serve the API listing from the fake host through `api_url`.
        self.config(f'[[source]]\nhost = "github"\norg = "acme"\nurl = "{git.base}"\n'
                    f'api_url = "{self.host.base}/api/v3"\n')
        self.ok(self.ki("sync", KI_GITHUB_TOKEN=TOKEN))
        self.assertNotEqual(self.ki("graph").returncode, 0)          # no token: the fetch is refused
        p = self.ok(self.ki("graph", KI_GITHUB_TOKEN=TOKEN))
        self.assertIn("secret-app/app/Hidden.php", self.graph_files("secret-app"))
        self.assert_token_nowhere(p.stdout, p.stderr)

    def test_a_repository_without_a_listed_branch_builds_from_the_remote_head(self):
        bare = self.repo("svc", {"app/Svc.php": "<?php\nclass Svc {}\n"})
        dc = bb_dc("svc", public=True)
        dc["links"]["clone"][0]["href"] = f"file://{bare}"
        self.host.pages["/rest/api/1.0/projects/ACME/repos"] = [(200, {}, {"values": [dc], "isLastPage": True})]
        self.config(self.source(host="bitbucket", org="ACME"))
        self.ok(self.ki("sync"))
        self.ok(self.ki("graph"))
        self.assertIn("svc/app/Svc.php", self.graph_files("svc"))

    def test_an_empty_repository_is_skipped_and_the_build_succeeds(self):
        """A host that cannot tell an empty repository (Bitbucket Data Center) lists it. It has no commit to
        fetch: the build says so in one line, leaves the project out and does not count it as an error."""
        bare = self.repo("svc", {"app/Svc.php": "<?php\nclass Svc {}\n"})
        empty = os.path.join(self.remote, "acme", "fresh.git")
        subprocess.run(["git", "init", "-q", "--bare", empty], check=True, env=self.genv, capture_output=True)
        rows = []
        for name, path in (("svc", bare), ("fresh", empty)):
            row = bb_dc(name, public=True)
            row["links"]["clone"][0]["href"] = f"file://{path}"
            rows.append(row)
        self.host.pages["/rest/api/1.0/projects/ACME/repos"] = [(200, {}, {"values": rows, "isLastPage": True})]
        self.config(self.source(host="bitbucket", org="ACME"))
        self.ok(self.ki("sync"))
        for _ in range(2):                                          # also on the next build
            p = self.ok(self.ki("graph"))
            self.assertIn("[fresh] skipped: the repository is empty", p.stdout + p.stderr)
            self.assertNotIn("error", (p.stdout + p.stderr).lower())
        self.assertIn("svc/app/Svc.php", self.graph_files("svc"))
        self.assertEqual(self.graph_files("fresh"), set())

    def test_a_repository_that_cannot_be_reached_is_still_an_error(self):
        """Only a remote that answers with no refs is empty; a missing one stays a build error."""
        bare = self.repo("svc", {"app/Svc.php": "<?php\nclass Svc {}\n"})
        rows = []
        for name, path in (("svc", bare), ("gone", os.path.join(self.remote, "acme", "gone.git"))):
            row = bb_dc(name, public=True)
            row["links"]["clone"][0]["href"] = f"file://{path}"
            rows.append(row)
        self.host.pages["/rest/api/1.0/projects/ACME/repos"] = [(200, {}, {"values": rows, "isLastPage": True})]
        self.config(self.source(host="bitbucket", org="ACME"))
        self.ok(self.ki("sync"))
        p = self.ki("graph")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("[gone] error", p.stdout + p.stderr)

    def test_ki_refresh_syncs_on_its_interval_and_builds_a_new_repository(self):
        a = self.repo("one", {"app/One.php": "<?php\nclass One {}\n"})
        b = self.repo("two", {"app/Two.php": "<?php\nclass Two {}\n"})
        self.gh_pages([gh("one", clone=f"file://{a}")])
        self.config(self.source())
        refresh = os.path.join(BIN, "ki-refresh")

        def tick(**env):
            return self.ok(subprocess.run(["bash", refresh], env={**self.env, **env}, capture_output=True,
                                          text=True, timeout=300))
        tick()
        self.assertEqual(self.names(), ["one"])
        self.assertIn("one/app/One.php", self.graph_files("one"))
        asked = len(self.host.requests)
        self.gh_pages([gh("one", clone=f"file://{a}"), gh("two", clone=f"file://{b}")])
        tick()                                                    # the interval has not passed: no sync
        self.assertEqual(len(self.host.requests), asked)
        self.assertEqual(self.names(), ["one"])
        tick(KI_SYNC_INTERVAL="0")                                # 0: sync on every tick
        self.assertEqual(self.names(), ["one", "two"])
        self.assertIn("two/app/Two.php", self.graph_files("two"))

    def test_ki_update_syncs_when_the_sync_is_due(self):
        # A new user with [[source]] blocks runs `ki update` and expects the repositories of the host. The
        # update syncs on the same interval as ki-refresh (KI_SYNC_INTERVAL since the last try), so a
        # ki-refresh tick, which syncs and then runs `ki update`, does not ask the host twice.
        a = self.repo("one", {"app/One.php": "<?php\nclass One {}\n"})
        b = self.repo("two", {"app/Two.php": "<?php\nclass Two {}\n"})
        self.gh_pages([gh("one", clone=f"file://{a}")])
        self.config(self.source())
        p = self.ok(self.ki("update"))                            # never synced: due
        self.assertEqual(self.names(), ["one"])
        self.assertIn("one/app/One.php", self.graph_files("one"))
        self.assertNotIn("run `ki update`", p.stdout)             # no advice to run what is running
        asked = len(self.host.requests)
        self.gh_pages([gh("one", clone=f"file://{a}"), gh("two", clone=f"file://{b}")])
        self.ok(self.ki("update"))                                # synced a moment ago: not due
        self.assertEqual(len(self.host.requests), asked)
        self.ok(self.ki("update", KI_SYNC_INTERVAL="off"))       # off: never
        self.assertEqual(len(self.host.requests), asked)
        self.ok(self.ki("update", KI_SYNC_INTERVAL="0"))         # 0: every time
        self.assertEqual(self.names(), ["one", "two"])
        self.assertIn("two/app/Two.php", self.graph_files("two"))

    def test_a_failed_sync_in_ki_update_keeps_the_list_and_builds(self):
        a = self.repo("one", {"app/One.php": "<?php\nclass One {}\n"})
        self.gh_pages([gh("one", clone=f"file://{a}")])
        self.config(self.source())
        self.ok(self.ki("sync"))
        self.gh_pages((500, {}, {"message": "boom"}))
        p = self.ok(self.ki("update", KI_SYNC_INTERVAL="0"))
        self.assertIn("previous project list", p.stderr)
        self.assertEqual(self.names(), ["one"])
        self.assertIn("one/app/One.php", self.graph_files("one"))


# --- Bitbucket (Cloud and Data Center) and Gitea / Forgejo ---------------------------------------------
def bb_cloud(name: str, private: bool = False, fork: bool = False, empty: bool = False) -> dict:
    # `parent` is null on a repository that is not a fork (as api.bitbucket.org answers)
    repo = {"slug": name, "name": name, "full_name": f"acme/{name}", "is_private": private, "parent": None,
            "mainbranch": None if empty else {"name": "main", "type": "branch"},
            "links": {"clone": [{"name": "https", "href": f"https://someone@bitbucket.example/acme/{name}.git"},
                                {"name": "ssh", "href": f"git@bitbucket.example:acme/{name}.git"}]}}
    if fork:
        repo["parent"] = {"full_name": f"other/{name}"}
    return repo


def bb_dc(name: str, public: bool = False, archived: bool = False, fork: bool = False) -> dict:
    repo = {"slug": name, "name": name, "project": {"key": "ACME"}, "public": public, "archived": archived,
            "origin": None,
            "links": {"clone": [{"name": "http", "href": f"https://someone@bb.example/scm/acme/{name}.git"},
                                {"name": "ssh", "href": f"ssh://git@bb.example:7999/acme/{name}.git"}]}}
    if fork:
        repo["origin"] = {"slug": name}
    return repo


def gitea(name: str, clone: str = "", **kw) -> dict:
    repo = {"name": name, "full_name": f"acme/{name}", "clone_url": clone or f"https://gitea.example/acme/{name}.git",
            "ssh_url": f"git@gitea.example:acme/{name}.git", "default_branch": "main", "archived": False,
            "fork": False, "mirror": False, "empty": False, "private": False, "internal": False}
    repo.update(kw)
    return repo


class HostContract:
    """The guarantees every host gives, one subclass per host. A subclass sets KIND, TOKEN_ENV, the path of
    the listing, how a page of repositories looks, and the request header that carries the token."""

    KIND = TOKEN_ENV = LIST_PATH = ""
    GIT_USER = ""

    def src(self, extra: str = "") -> str:
        return self.source(extra, host=self.KIND)

    def repo(self, name: str, **kw) -> dict:
        raise NotImplementedError

    def serve(self, *pages: list) -> None:
        """Pages of repositories in the host's own paging."""
        raise NotImplementedError

    def serve_answer(self, answer: tuple) -> None:
        self.host.pages[self.LIST_PATH] = [answer]

    def next_elsewhere(self, other: str) -> tuple:
        """A first page whose next page is on another host."""
        raise NotImplementedError

    def auth(self) -> tuple[str, str]:
        raise NotImplementedError

    def sync(self, **env) -> subprocess.CompletedProcess:
        return self.ki("sync", **{self.TOKEN_ENV: TOKEN, **env})

    def test_pages_are_followed_and_host_path_visibility_are_recorded(self):
        self.config(self.src())
        self.serve([self.repo("api"), self.repo("web", private=True)], [self.repo("billing")])
        p = self.ok(self.sync())
        self.assertEqual(self.names(), ["api", "billing", "web"])
        by = {r["name"]: r for r in self.synced()["projects"]}
        self.assertEqual(by["web"]["visibility"], "private")
        self.assertEqual(by["api"]["visibility"], "public")
        self.assertEqual(by["api"]["host"], self.host.base.split("://", 1)[1])
        self.assertEqual(by["api"]["path"], self.path_of("api"))
        self.assertNotIn("@", by["api"]["git"].split("://", 1)[-1].split("/", 1)[0] if "://" in by["api"]["git"] else "")
        name, value = self.auth()
        self.assertGreaterEqual(len(self.host.requests), 2)
        for path, headers in self.host.requests:
            self.assertEqual(headers.get(name), value, path)
            self.assertNotIn(TOKEN, path)
        self.assert_token_nowhere(p.stdout, p.stderr)

    def test_a_redirect_to_another_host_gets_no_token(self):
        other = FakeHost()
        self.addCleanup(other.close)
        self.serve_answer((302, {"Location": f"{other.base}{self.LIST_PATH}"}, b""))
        self.config(self.src())
        p = self.sync()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("redirect", p.stderr)
        for _path, headers in other.requests:
            self.assertNotIn("authorization", headers)
            self.assertNotIn("private-token", headers)

    def test_a_next_page_on_another_host_is_refused(self):
        other = FakeHost()
        self.addCleanup(other.close)
        self.serve_answer(self.next_elsewhere(other.base))
        self.config(self.src())
        p = self.sync()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("another host", p.stderr)
        self.assertEqual(other.requests, [])

    def test_an_error_that_echoes_the_token_is_masked(self):
        self.serve_answer((401, {}, {"message": f"bad token {TOKEN}", "error": {"message": f"bad {TOKEN}"}}))
        self.config(self.src())
        p = self.sync()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("401", p.stderr)
        self.assert_token_nowhere(p.stdout, p.stderr)

    def test_a_failed_sync_keeps_the_previous_list(self):
        self.config(self.src())
        self.serve([self.repo("api"), self.repo("web")])
        self.ok(self.sync())
        before = self.synced()["projects"]
        self.serve_answer((500, {}, {"message": "boom"}))
        self.assertNotEqual(self.sync().returncode, 0)
        self.assertEqual(self.synced()["projects"], before)
        self.serve_answer((429, {"Retry-After": "60"}, {"message": "slow down"}))
        p = self.sync()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("rate limit", p.stderr)
        self.assertEqual(self.synced()["projects"], before)

    def git_fill(self, **env) -> subprocess.CompletedProcess:
        write(os.path.join(self.userhome, ".gitconfig"), "[credential]\n\thelper = store\n")
        hostport = self.host.base.split("://", 1)[1]
        script = (f'eval "$(python3 {BIN}/sync_sources.py git-env "$KI_HOME/ki.projects.toml")"\n'
                  f'printf "protocol=http\\nhost={hostport}\\n\\n" | git credential fill\n'
                  f'printf "protocol=http\\nhost={hostport}\\nusername=u\\npassword=${self.TOKEN_ENV}\\n\\n"'
                  ' | git credential approve\n')
        p = subprocess.run(["bash", "-c", script], env={**self.env, self.TOKEN_ENV: TOKEN, **env},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"password={TOKEN}", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.userhome, ".git-credentials")))
        self.assert_token_nowhere()
        return p

    def test_git_gets_the_token_from_the_environment_and_nothing_stores_it(self):
        self.config(self.src())
        p = self.git_fill()
        self.assertIn(f"username={self.GIT_USER}", p.stdout)

    def path_of(self, name: str) -> str:
        return f"acme/{name}"


class BitbucketCloud(HostContract, Case):
    KIND, TOKEN_ENV, LIST_PATH, GIT_USER = "bitbucket", "KI_BITBUCKET_TOKEN", "/2.0/repositories/acme", "x-token-auth"

    def src(self, extra: str = "") -> str:
        return self.source(f'api_url = "{self.host.base}/2.0"\n' + extra, host="bitbucket")

    def repo(self, name: str, private: bool = False, **kw) -> dict:
        return bb_cloud(name, private=private, **kw)

    def serve(self, *pages: list) -> None:
        answers = []
        for i, values in enumerate(pages, 1):
            body = {"values": values, "page": i, "pagelen": 100}
            if i < len(pages):
                body["next"] = f"{self.host.base}{self.LIST_PATH}?pagelen=100&page={i + 1}"
            answers.append((200, {}, body))
        self.host.pages[self.LIST_PATH] = answers

    def next_elsewhere(self, other: str) -> tuple:
        return (200, {}, {"values": [self.repo("api")], "next": f"{other}/steal?page=2"})

    def auth(self) -> tuple[str, str]:
        return "authorization", f"Bearer {TOKEN}"

    def test_forks_and_empty_repositories_and_the_clone_url_without_a_user(self):
        self.config(self.src())
        self.serve([self.repo("api"), self.repo("copy", fork=True), self.repo("new", empty=True)])
        self.ok(self.sync())
        self.assertEqual(self.names(), ["api"])
        row = self.synced()["projects"][0]
        self.assertEqual(row["git"], "https://bitbucket.example/acme/api.git")   # "someone@" is dropped
        self.assertEqual(row["branch"], "main")
        self.config(self.src('clone = "ssh"\nforks = true\n'))
        self.ok(self.sync())
        self.assertEqual(self.names(), ["api", "copy"])
        self.assertEqual(self.synced()["projects"][0]["git"], "git@bitbucket.example:acme/api.git")

    def test_the_git_user_name_comes_from_a_second_variable(self):
        """A personal token needs the account's user name for git; it comes from KI_BITBUCKET_USER."""
        self.config(self.src())
        p = self.git_fill(KI_BITBUCKET_USER="ann")
        self.assertIn("username=ann", p.stdout)
        self.assertNotIn("ann", open(self.cfg_path).read())


class BitbucketDataCenter(HostContract, Case):
    KIND, TOKEN_ENV, LIST_PATH, GIT_USER = ("bitbucket", "KI_BITBUCKET_TOKEN", "/rest/api/1.0/projects/ACME/repos",
                                           "x-token-auth")

    def src(self, extra: str = "") -> str:
        return self.source(extra, host="bitbucket", org="ACME")

    def repo(self, name: str, private: bool = False, **kw) -> dict:
        return bb_dc(name, public=not private, **kw)

    def serve(self, *pages: list) -> None:
        answers = []
        for i, values in enumerate(pages):
            body = {"values": values, "start": i, "size": len(values), "isLastPage": i == len(pages) - 1}
            if i < len(pages) - 1:
                body["nextPageStart"] = i + 1
            answers.append((200, {}, body))
        self.host.pages[self.LIST_PATH] = answers

    def next_elsewhere(self, other: str) -> tuple:
        # Data Center pages by `start` on the same address: a next page cannot point elsewhere. A redirect
        # of page two to another host is the case to refuse.
        return (200, {}, {"values": [self.repo("api")], "isLastPage": False, "nextPageStart": 1})

    def test_personal_repositories_are_listed_by_the_tilde_name(self):
        """`org = "~ann"`: the personal project of a user (Atlassian: /rest/api/1.0/projects/~ann/repos)."""
        row = bb_dc("notes", public=False)
        row["project"] = {"key": "~ANN", "type": "PERSONAL"}
        self.host.pages["/rest/api/1.0/projects/~ann/repos"] = [(200, {}, {"values": [row], "isLastPage": True})]
        self.config(self.source(host="bitbucket", org="~ann"))
        self.ok(self.sync())
        (entry,) = self.synced()["projects"]
        self.assertEqual((entry["name"], entry["path"], entry["visibility"]), ("notes", "~ANN/notes", "private"))
        self.assertTrue(self.host.requests[-1][0].startswith("/rest/api/1.0/projects/~ann/repos"))

    def test_a_next_page_on_another_host_is_refused(self):
        other = FakeHost()
        self.addCleanup(other.close)
        first = (200, {}, {"values": [self.repo("api")], "isLastPage": False, "nextPageStart": 1})
        self.host.pages[self.LIST_PATH] = [first, (302, {"Location": f"{other.base}/steal"}, b"")]
        self.config(self.src())
        p = self.sync()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("another host", p.stderr)
        self.assertEqual(other.requests, [])

    def auth(self) -> tuple[str, str]:
        return "authorization", f"Bearer {TOKEN}"

    def path_of(self, name: str) -> str:
        return f"ACME/{name}"

    def test_archived_forks_and_the_default_branch_left_to_the_remote(self):
        self.config(self.src())
        self.serve([self.repo("api"), self.repo("old", archived=True), self.repo("copy", fork=True)])
        self.ok(self.sync())
        self.assertEqual(self.names(), ["api"])
        row = self.synced()["projects"][0]
        self.assertEqual(row["git"], "https://bb.example/scm/acme/api.git")
        self.assertEqual(row["branch"], "")          # the listing has no default branch: the remote's HEAD
        first = self.host.requests[0][0]
        self.assertIn("limit=", first)


class Gitea(HostContract, Case):
    KIND, TOKEN_ENV, LIST_PATH, GIT_USER = "gitea", "KI_GITEA_TOKEN", "/api/v1/orgs/acme/repos", "ki"

    def repo(self, name: str, private: bool = False, **kw) -> dict:
        return gitea(name, private=private, **kw)

    def serve(self, *pages: list) -> None:
        self.host.pages[self.LIST_PATH] = list(pages)

    def next_elsewhere(self, other: str) -> tuple:
        return (200, {"Link": f'<{other}/steal?page=2>; rel="next"'}, [self.repo("api")])

    def auth(self) -> tuple[str, str]:
        return "authorization", f"token {TOKEN}"

    def test_flags_internal_and_the_page_size(self):
        self.config(self.src())
        self.serve([self.repo("api", internal=True), self.repo("old", archived=True), self.repo("copy", fork=True),
                    self.repo("mirror", mirror=True), self.repo("new", empty=True)])
        self.ok(self.sync())
        self.assertEqual(self.names(), ["api"])
        self.assertEqual(self.synced()["projects"][0]["visibility"], "internal")
        self.assertIn("limit=50", self.host.requests[0][0])
        self.config(self.src("archived = true\nforks = true\nmirrors = true\n"))
        self.ok(self.sync())
        self.assertEqual(self.names(), ["api", "copy", "mirror", "old"])

    def test_a_user_account_works_like_an_org(self):
        self.host.pages["/api/v1/users/bob/repos"] = [[gitea("dotfiles")]]
        self.config(self.source(host="gitea", org="bob"))
        self.ok(self.sync())
        self.assertEqual(self.names(), ["dotfiles"])

    def test_url_is_required(self):
        self.config('[[source]]\nhost = "gitea"\norg = "acme"\n')
        p = self.ki("sync")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("url", p.stderr)

    def test_mirrors_is_only_for_gitea(self):
        self.config(self.source("mirrors = true\n"))
        p = self.ki("sync")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("mirrors", p.stderr)


if __name__ == "__main__":
    unittest.main()
