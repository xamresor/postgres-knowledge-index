#!/usr/bin/env python3
"""Access from the git host (bin/host_access.py): who sees a repository on the host sees its project in the
KI, nobody else.

Each host is a local HTTP server here (no network). A run asks it who may read each synced repository and
writes a snapshot; the users plugin (contrib/users) turns the snapshot into project grants, together with
the grants an admin gave by hand (`union`) or as their ceiling (`host-only`).
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from _kitest import BIN

import host_access
import sync_sources

ROOT = os.path.dirname(BIN)
TOKEN = "tok-Host-Access-SECRET-0815"

_spec = importlib.util.spec_from_file_location("ki_plugin_users_host", os.path.join(ROOT, "contrib", "users", "plugin.py"))
users = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(users)


class FakeHost:
    """A code host API on 127.0.0.1. `pages[path]` is a list of answers, one per page (`page=N`, or
    `start=N-1` for Bitbucket Data Center); `once[path]` holds answers given once each before them (a rate
    limit that passes). An answer is a JSON body or (status, headers, body)."""

    def __init__(self):
        self.pages: dict[str, list] = {}
        self.once: dict[str, list] = {}
        self.requests: list[tuple[str, dict]] = []
        host = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                host.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                url = urllib.parse.urlsplit(self.path)
                if host.once.get(url.path):
                    return self.answer(*host.once[url.path].pop(0))
                q = urllib.parse.parse_qs(url.query)
                page = int(q["page"][0]) if "page" in q else int(q.get("start", ["0"])[0]) + 1
                answers = host.pages.get(url.path)
                if answers is None or page > len(answers):
                    return self.answer(404, {}, {"message": "Not Found"})
                a = answers[page - 1]
                if isinstance(a, tuple):
                    return self.answer(*a)
                headers = {}
                if page < len(answers) and isinstance(a, list):
                    q["page"] = [str(page + 1)]
                    headers["Link"] = f'<{host.base}{url.path}?{urllib.parse.urlencode(q, doseq=True)}>; rel="next"'
                return self.answer(200, headers, a)

            def answer(self, status, headers, body):
                data = json.dumps(body).encode()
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

    def paths(self) -> list[str]:
        return [urllib.parse.urlsplit(p).path for p, _ in self.requests]


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = self._tmp.name
        self.host = FakeHost()
        self.addCleanup(self.host.close)
        env = {"KI_HOME": self.home, "KI_HOST_ACCESS": "on", "KI_GITHUB_TOKEN": TOKEN, "KI_GITLAB_TOKEN": TOKEN,
               "KI_BITBUCKET_TOKEN": TOKEN, "KI_GITEA_TOKEN": TOKEN}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.addCleanup(self.env.stop)
        for k in ("KI_HOST_ACCESS_MODE", "KI_HOST_ACCESS_STALE_HOURS", "KI_HOST_ACCESS_EMAILS",
                  "KI_HOST_ACCESS_MAX_WAIT", "KI_HOST_ACCESS_INTERVAL", "KI_DATABASE_URL"):
            os.environ.pop(k, None)
        self.blocks: list[str] = []
        self.rows: list[dict] = []
        self.events: list[tuple[str, str, str]] = []
        self.sleeps: list[float] = []
        self.clock = 1_000_000.0

    # --- the config and the synced list, as `ki sync` leaves them -----------------------------------
    def source(self, kind: str, org: str, **extra) -> str:
        if kind == "github" and "url" not in extra:     # github.com, its API on the fake host
            extra.update(url="https://github.com", api_url=self.host.base + "/api/v3")
        url = extra.pop("url", self.host.base)
        block = f'[[source]]\nhost = "{kind}"\norg = "{org}"\nurl = "{url}"\n'
        block += "".join(f'{k} = "{v}"\n' for k, v in extra.items())
        self.blocks.append(block)
        src = [s for s in sync_sources.sources({"source": [
            {"host": kind, "org": org, "url": url, **extra}]})][0]
        return src["key"]

    def repo(self, key: str, name: str, path: str, visibility: str = "private") -> None:
        self.rows.append({"name": name, "git": f"https://git.example/{path}.git", "branch": "main", "docs": "docs",
                          "source": key, "host": "127.0.0.1", "path": path, "visibility": visibility,
                          "archived": False, "fork": False})

    @property
    def cfg(self) -> str:
        return os.path.join(self.home, "ki.projects.toml")

    @property
    def synced(self) -> str:
        return os.path.join(self.home, "synced-projects.json")

    def run_hosts(self, **kw) -> int:
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write("\n".join(self.blocks))
        with open(self.synced, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "sources": {}, "projects": self.rows}, f)
        return host_access.run(self.cfg, self.synced, now=kw.pop("now", self.clock), sleep=self.sleeps.append,
                               events=lambda u, a, d: self.events.append((u, a, d)), out=io.StringIO(), **kw)

    def snap(self) -> dict:
        return host_access.read_snapshot()

    def at(self, login: str, host: "FakeHost | None" = None) -> str:
        """A login on the fake host: its scope is the host name and its port (not the default one)."""
        return f"127.0.0.1:{(host or self.host).server.server_address[1]}:{login}"

    def grants(self, name: str, logins=(), now: float | None = None) -> set[str]:
        return host_access.host_grants(name, list(logins), self.snap(), self.clock if now is None else now)


class GitHub(Case):
    def setUp(self):
        super().setUp()
        key = self.source("github", "acme")
        self.repo(key, "api", "acme/api")
        self.repo(key, "web", "acme/web", "public")
        self.repo(key, "inside", "acme/inside", "internal")
        h = self.host.pages
        h["/api/v3/repos/acme/api"] = [{"full_name": "acme/api", "visibility": "private", "private": True}]
        h["/api/v3/repos/acme/api/collaborators"] = [[{"login": "Octocat", "permissions": {"pull": True}}],
                                                     [{"login": "bob", "permissions": {"pull": True}}]]
        h["/api/v3/repos/acme/web"] = [{"full_name": "acme/web", "visibility": "public", "private": False}]
        h["/api/v3/repos/acme/inside"] = [{"full_name": "acme/inside", "visibility": "internal", "private": True}]
        h["/api/v3/repos/acme/inside/collaborators"] = [[]]
        h["/api/v3/orgs/acme/members"] = [[{"login": "carol"}]]

    def test_collaborators_page_by_page_public_for_all_internal_for_org_members(self):
        self.assertEqual(self.run_hosts(), 0)
        self.assertEqual(self.grants("ann@example.com", ["github:octocat"]), {"api", "web"})
        self.assertEqual(self.grants("bob@example.com", ["github:bob"]), {"api", "web"})
        self.assertEqual(self.grants("carol@example.com", ["github:carol"]), {"inside", "web"})
        self.assertEqual(self.grants("nobody@example.com"), {"web"})       # public: every KI account
        # a login on another host kind does not count
        self.assertEqual(self.grants("x@example.com", ["gitlab:octocat"]), {"web"})
        self.assertEqual(self.grants("y@example.com", ["github.com:octocat"]), {"api", "web"})
        collab = [hd for p, hd in self.host.requests if "/collaborators" in p]
        self.assertTrue(all(hd.get("authorization") == f"Bearer {TOKEN}" for hd in collab))
        self.assertIn("affiliation=all", next(p for p, _ in self.host.requests if "/api/collaborators" in p))

    def test_the_token_lands_in_no_file(self):
        self.host.pages["/api/v3/repos/acme/api/collaborators"] = [(500, {}, {"message": f"bad {TOKEN}"})]
        self.run_hosts()
        for dp, _d, files in os.walk(self.home):
            for n in files:
                with open(os.path.join(dp, n), "rb") as f:
                    self.assertNotIn(TOKEN.encode(), f.read(), n)

    def test_a_rate_limit_waits_for_retry_after_or_the_reset_time_then_goes_on(self):
        self.host.once["/api/v3/repos/acme/api/collaborators"] = [
            (429, {"Retry-After": "7"}, {"message": "slow down"}),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 20)}, {"message": "limit"})]
        self.assertEqual(self.run_hosts(), 0)
        self.assertEqual(self.sleeps[0], 7)
        self.assertTrue(15 <= self.sleeps[1] <= 21, self.sleeps)
        self.assertIn("api", self.grants("a@example.com", ["github:octocat"]))

    def test_a_rate_limit_longer_than_the_cap_fails_the_project_and_keeps_the_last_snapshot(self):
        self.run_hosts()
        os.environ["KI_HOST_ACCESS_MAX_WAIT"] = "60"
        self.host.once["/api/v3/repos/acme/api/collaborators"] = [(429, {"Retry-After": "3600"}, {})]
        self.assertEqual(self.run_hosts(now=self.clock + 100), 1)
        self.assertEqual(self.sleeps, [])
        entry = self.snap()["projects"]["api"]
        self.assertIn("rate limit", entry["error"])
        self.assertEqual(entry["ok"], self.clock)                        # the last good answer
        self.assertIn("api", self.grants("a@example.com", ["github:octocat"], now=self.clock + 100))

    def test_after_the_stale_time_host_grants_end(self):
        os.environ["KI_HOST_ACCESS_STALE_HOURS"] = "2"
        self.run_hosts()
        self.host.pages["/api/v3/repos/acme/api/collaborators"] = [(502, {}, {})]
        later = self.clock + 3 * 3600
        self.run_hosts(now=later)
        self.assertEqual(self.grants("a@example.com", ["github:octocat"], now=later), {"web"})   # web answered
        self.assertEqual(host_access.stale(self.snap(), later), {"api"})
        self.assertTrue(any(a == "host access" and "api" in d and "stale" in d for _, a, d in self.events), self.events)

    def test_a_repository_gone_from_the_host_takes_its_grants_with_it_and_logs_it(self):
        self.run_hosts()
        self.events.clear()
        del self.host.pages["/api/v3/repos/acme/api"]
        self.assertEqual(self.run_hosts(now=self.clock + 60), 0)
        self.assertEqual(self.grants("a@example.com", ["github:octocat"], now=self.clock + 60), {"web"})
        self.assertTrue(any("api" in d and "gone" in d for _, _, d in self.events), self.events)

    def test_a_change_of_members_is_an_audit_event(self):
        self.run_hosts()
        self.assertTrue(any(d.startswith("api: +github:bob +github:octocat") for _, _, d in self.events), self.events)
        self.events.clear()
        self.host.pages["/api/v3/repos/acme/api/collaborators"] = [[{"login": "bob", "permissions": {"pull": True}}]]
        self.run_hosts(now=self.clock + 60)
        self.assertEqual([(u, a, d) for u, a, d in self.events if d.startswith("api")],
                         [("host-access", "host access", "api: -github:octocat")])


class GitLab(Case):
    def test_members_all_with_read_access_and_a_verified_email(self):
        key = self.source("gitlab", "acme")
        self.repo(key, "api", "acme/back/api")
        h = self.host.pages
        h["/api/v4/projects/acme%2Fback%2Fapi"] = [{"path_with_namespace": "acme/back/api", "visibility": "private"}]
        h["/api/v4/projects/acme%2Fback%2Fapi/members/all"] = [[
            {"username": "ann", "access_level": 30, "state": "active", "email": "Ann@Example.com"},
            {"username": "guest", "access_level": 10, "state": "active"},
            {"username": "gone", "access_level": 40, "state": "blocked"},
            {"username": "rita", "access_level": 20, "state": "active"}]]
        self.assertEqual(self.run_hosts(), 0)
        self.assertEqual(self.grants("ann@example.com"), {"api"})          # by its e-mail, no mapping
        self.assertEqual(self.grants("rita@example.com", [self.at("rita")]), {"api"})   # by host name
        self.assertEqual(self.grants("g@example.com", [self.at("guest")]), set())    # a guest cannot read code
        self.assertEqual(self.grants("x@example.com", [self.at("gone")]), set())
        os.environ["KI_HOST_ACCESS_EMAILS"] = "none"
        self.assertEqual(self.grants("ann@example.com"), set())


    def test_gitlab_login_binds_to_gitlab_com_only_not_to_a_self_hosted_instance(self):
        key = self.source("gitlab", "acme")                       # a self-hosted GitLab (127.0.0.1)
        self.repo(key, "api", "acme/api")
        h = self.host.pages
        h["/api/v4/projects/acme%2Fapi"] = [{"visibility": "private"}]
        h["/api/v4/projects/acme%2Fapi/members/all"] = [[{"username": "alice", "access_level": 30}]]
        self.assertEqual(self.run_hosts(), 0)
        # gitlab:alice is alice on gitlab.com; the alice of this instance may be someone else
        self.assertEqual(self.grants("a@example.com", ["gitlab:alice"]), set())
        self.assertEqual(self.grants("a@example.com", [self.at("alice")]), {"api"})


    def test_two_instances_on_one_host_name_but_other_ports_are_two_scopes(self):
        other = FakeHost()                                        # a second GitLab: same host name, other port
        self.addCleanup(other.close)
        for host, name in ((self.host, "one"), (other, "two")):
            key = self.source("gitlab", name, url=host.base)
            self.repo(key, name, f"{name}/api")
            host.pages[f"/api/v4/projects/{name}%2Fapi"] = [{"visibility": "private"}]
            host.pages[f"/api/v4/projects/{name}%2Fapi/members/all"] = [[{"username": "alice", "access_level": 30}]]
        self.assertEqual(self.run_hosts(), 0)
        self.assertEqual(self.snap()["projects"]["one"]["host"], f"127.0.0.1:{self.host.server.server_address[1]}")
        # the alice of one instance is not the alice of the other
        self.assertEqual(self.grants("a@example.com", [self.at("alice")]), {"one"})
        self.assertEqual(self.grants("a@example.com", [self.at("alice", other)]), {"two"})
        self.assertEqual(self.grants("a@example.com", ["127.0.0.1:alice"]), set())   # no port: neither

    def test_a_login_scope_may_carry_a_port_and_an_account_id_keeps_its_colon(self):
        self.assertEqual(host_access.parse_logins(["Git.Example.com:8443:Ann", "bitbucket:557058:aa",
                                                    "git.example.com:ann"]),
                         ["bitbucket:557058:aa", "git.example.com:8443:ann", "git.example.com:ann"])
        self.assertEqual(host_access.split_login("git.example.com:8443:ann"), ("git.example.com:8443", "ann"))
        self.assertEqual(host_access.split_login("bitbucket:557058:aa"), ("bitbucket", "557058:aa"))
        self.assertEqual(host_access.split_login("bitbucket.org:70121:aa"), ("bitbucket.org", "70121:aa"))
        for bad in ("git.example.com:8443:", "git.example.com:0:ann", "git.example.com:70000:ann"):
            with self.assertRaises(ValueError, msg=bad):
                host_access.parse_logins([bad])



class LoginScopes(unittest.TestCase):
    """A scope with a port, or a host whose name is a provider name, is written in square brackets:
    `[gitlab.com:8443]:ann`, `[gitlab:8443]:ann`, `[gitlab]:ann`. Without brackets the old rules hold, so a
    Bitbucket account id keeps its colon."""

    NOW = 1_000_000.0

    def snap(self, host: str, kind: str = "gitlab") -> dict:
        return {"version": 1, "ran": self.NOW, "projects": {"api": {
            "kind": kind, "host": host, "path": "acme/api", "public": False, "gone": False,
            "members": [{"logins": ["alice"]}], "ok": self.NOW, "tried": self.NOW, "error": ""}}}

    def grants(self, host: str, logins, kind: str = "gitlab") -> set:
        return host_access.host_grants("x@example.com", logins, self.snap(host, kind), self.NOW)

    def test_brackets_name_a_host_with_a_port_or_a_provider_name(self):
        self.assertEqual(host_access.split_login("[gitlab.com:8443]:ann"), ("gitlab.com:8443", "ann"))
        self.assertEqual(host_access.split_login("[gitlab:8443]:ann"), ("gitlab:8443", "ann"))
        self.assertEqual(host_access.split_login("[git.example.com]:ann"), ("git.example.com", "ann"))
        self.assertEqual(host_access.parse_logins(["[GitLab.com:8443]:Ann", "[gitlab:8443]:ann", "[gitlab]:ann",
                                                    "[git.example.com]:ann", "[git.example.com:8443]:ann"]),
                         ["[gitlab.com:8443]:ann", "[gitlab:8443]:ann", "[gitlab]:ann",
                          "git.example.com:8443:ann", "git.example.com:ann"])

    def test_a_canonical_host_with_a_port_binds_only_in_brackets(self):
        self.assertEqual(self.grants("gitlab.com:8443", ["[gitlab.com:8443]:alice"]), {"api"})
        self.assertEqual(self.grants("gitlab.com:8443", ["gitlab:alice"]), set())
        self.assertEqual(self.grants("gitlab.com", ["[gitlab.com:8443]:alice"]), set())

    def test_a_host_named_like_a_provider_binds_only_in_brackets(self):
        self.assertEqual(self.grants("gitlab:8443", ["[gitlab:8443]:alice"]), {"api"})
        self.assertEqual(self.grants("gitlab", ["[gitlab]:alice"]), {"api"})
        # gitlab:alice is alice on gitlab.com, never the alice of a host that happens to be called "gitlab"
        self.assertEqual(self.grants("gitlab", ["gitlab:alice"]), set())
        self.assertEqual(self.grants("gitlab.com", ["gitlab:alice"]), {"api"})
        self.assertEqual(self.grants("gitlab.com", ["[gitlab]:alice"]), set())

    def test_the_old_forms_still_hold(self):
        self.assertEqual(self.grants("git.example.com:8443", ["git.example.com:8443:alice"]), {"api"})
        self.assertEqual(host_access.split_login("bitbucket:557058:aa"), ("bitbucket", "557058:aa"))
        self.assertEqual(host_access.parse_logins(["bitbucket:557058:aa", "bitbucket.org:70121:aa"]),
                         ["bitbucket.org:70121:aa", "bitbucket:557058:aa"])

    def test_an_ambiguous_or_broken_form_is_refused_with_a_hint(self):
        for bad in ("gitlab.com:8443:ann", "gitlab:8443:ann", "github:1:x", "[gitlab.com:0]:ann", "[]:ann",
                    "[gitlab.com:8443]ann", "[gitlab.com:8443]:", "[a b]:ann"):
            with self.assertRaises(ValueError, msg=bad) as cm:
                host_access.parse_logins([bad])
            self.assertIn("[", str(cm.exception), bad)


class AuditIdentities(unittest.TestCase):
    """The audit compares whole identities: the host, every login and the e-mail, as they decide access."""

    NOW = 1_000_000.0

    def entry(self, host="gitlab.example.com", members=None) -> dict:
        return {"kind": "gitlab", "host": host, "path": "acme/api", "public": False, "gone": False,
                "members": members if members is not None else [{"logins": ["ann"], "email": "alice@example.com"}],
                "ok": self.NOW, "tried": self.NOW, "error": ""}

    def lines(self, old: dict, new: dict) -> list:
        return host_access.changes({"projects": {"api": old}}, {"projects": {"api": new}}, self.NOW)

    def test_a_changed_email_is_an_event(self):
        new = self.entry(members=[{"logins": ["ann"], "email": "bob@example.com"}])
        got = self.lines(self.entry(), new)
        self.assertEqual(len(got), 1, got)
        self.assertIn("bob@example.com", got[0])
        self.assertIn("alice@example.com", got[0])

    def test_a_project_moved_to_another_host_is_an_event(self):
        got = self.lines(self.entry(), self.entry(host="git.other.com"))
        self.assertEqual(len(got), 1, got)
        self.assertIn("git.other.com", got[0])

    def test_a_new_login_alias_is_an_event(self):
        new = self.entry(members=[{"logins": ["ann", "ann2"], "email": "alice@example.com"}])
        self.assertEqual(len(self.lines(self.entry(), new)), 1)

    def test_nothing_changed_is_no_event(self):
        self.assertEqual(self.lines(self.entry(), self.entry()), [])


class Bitbucket(Case):
    def test_cloud_workspace_permissions_with_next_pages(self):
        key = self.source("bitbucket", "acme", url="https://bitbucket.org", api_url=self.host.base + "/2.0")
        self.repo(key, "api", "acme/api")
        h = self.host.pages
        h["/2.0/repositories/acme/api"] = [{"full_name": "acme/api", "is_private": True}]
        nxt = f"{self.host.base}/2.0/workspaces/acme/permissions/repositories/api?pagelen=100&page=2"
        h["/2.0/workspaces/acme/permissions/repositories/api"] = [
            {"values": [{"permission": "write", "user": {"nickname": "ann", "account_id": "557058:aa"}}], "next": nxt},
            {"values": [{"permission": "read", "user": {"nickname": "bob", "account_id": "557058:bb"}}]}]
        self.assertEqual(self.run_hosts(), 0)
        self.assertEqual(self.grants("a@example.com", ["bitbucket:557058:aa"]), {"api"})
        self.assertEqual(self.grants("b@example.com", ["bitbucket:557058:bb"]), {"api"})

    def test_cloud_binds_by_account_id_or_uuid_never_by_nickname(self):
        key = self.source("bitbucket", "acme", url="https://bitbucket.org", api_url=self.host.base + "/2.0")
        self.repo(key, "api", "acme/api")
        h = self.host.pages
        h["/2.0/repositories/acme/api"] = [{"is_private": True}]
        h["/2.0/workspaces/acme/permissions/repositories/api"] = [{"values": [{"permission": "read", "user": {
            "nickname": "ann", "account_id": "557058:aa", "uuid": "{0b1c2d3e-aaaa-bbbb-cccc-000000000001}"}}]}]
        self.assertEqual(self.run_hosts(), 0)
        self.assertEqual(self.grants("x@example.com", ["bitbucket:ann"]), set())      # a nickname can be anyone's
        self.assertEqual(self.grants("y@example.com", ["bitbucket:{0b1c2d3e-aaaa-bbbb-cccc-000000000001}"]), {"api"})

    def test_data_center_repository_and_project_permissions_and_groups(self):
        key = self.source("bitbucket", "PLAT")
        self.repo(key, "api", "PLAT/api")
        base = "/rest/api/1.0"
        h = self.host.pages
        h[f"{base}/projects/PLAT/repos/api"] = [{"slug": "api", "public": False}]
        h[f"{base}/projects/PLAT/repos/api/permissions/users"] = [
            {"values": [{"user": {"name": "ann", "slug": "ann", "emailAddress": "ann@example.com"},
                         "permission": "REPO_READ"}], "isLastPage": False, "nextPageStart": 1},
            {"values": [{"user": {"name": "off", "slug": "off", "active": False}, "permission": "REPO_WRITE"}],
             "isLastPage": True}]
        h[f"{base}/projects/PLAT/repos/api/permissions/groups"] = [{"values": [], "isLastPage": True}]
        h[f"{base}/projects/PLAT/permissions/users"] = [
            {"values": [{"user": {"name": "pat", "slug": "pat"}, "permission": "PROJECT_READ"}], "isLastPage": True}]
        h[f"{base}/projects/PLAT/permissions/groups"] = [
            {"values": [{"group": {"name": "devs"}, "permission": "PROJECT_WRITE"}], "isLastPage": True}]
        h[f"{base}/admin/groups/more-members"] = [
            {"values": [{"name": "dora", "slug": "dora", "emailAddress": "dora@example.com"}], "isLastPage": True}]
        self.assertEqual(self.run_hosts(), 0)
        self.assertEqual(self.grants("ann@example.com"), {"api"})          # Data Center gives the e-mail
        self.assertEqual(self.grants("p@example.com", [self.at("pat")]), {"api"})
        self.assertEqual(self.grants("dora@example.com"), {"api"})
        self.assertEqual(self.grants("o@example.com", [self.at("off")]), set())
        self.assertIn("context=devs", next(p for p, _ in self.host.requests if "more-members" in p))


class Gitea(Case):
    def test_collaborators_and_teams(self):
        key = self.source("gitea", "acme")
        self.repo(key, "api", "acme/api")
        h = self.host.pages
        h["/api/v1/repos/acme/api"] = [{"full_name": "acme/api", "private": True, "owner": {"login": "acme"}}]
        h["/api/v1/repos/acme/api/collaborators"] = [[{"login": "ann", "email": "ann@example.com"}]]
        h["/api/v1/repos/acme/api/teams"] = [[{"id": 7, "name": "Owners", "permission": "owner"}]]
        h["/api/v1/teams/7/members"] = [[{"login": "olga"}]]
        self.assertEqual(self.run_hosts(), 0)
        self.assertEqual(self.grants("a@example.com", [self.at("ann")]), {"api"})
        self.assertEqual(self.grants("o@example.com", [self.at("olga")]), {"api"})
        self.assertEqual(self.grants("o@example.com", ["gitea:olga"]), set())     # Gitea has no one public host
        # Gitea need not confirm an e-mail: by default it does not count
        self.assertEqual(self.grants("ann@example.com"), set())
        os.environ["KI_HOST_ACCESS_EMAILS"] = "gitea"
        self.run_hosts(now=self.clock + 1)
        self.assertEqual(self.grants("ann@example.com", now=self.clock + 1), {"api"})


    def test_a_team_counts_only_when_it_may_read_the_code(self):
        key = self.source("gitea", "acme")
        self.repo(key, "api", "acme/api")
        h = self.host.pages
        h["/api/v1/repos/acme/api"] = [{"private": True}]
        h["/api/v1/repos/acme/api/collaborators"] = [[]]
        h["/api/v1/repos/acme/api/teams"] = [[
            {"id": 8, "permission": "none", "units": ["repo.issues"], "units_map": {"repo.issues": "write",
                                                                                   "repo.code": "none"}},
            {"id": 9, "permission": "none", "units_map": {"repo.code": "read"}},
            {"id": 10, "permission": "write", "units": ["repo.issues", "repo.wiki"]},
            {"id": 11}]]
        for tid, who in ((8, "ivan"), (9, "rob"), (10, "wes"), (11, "nel")):
            h[f"/api/v1/teams/{tid}/members"] = [[{"login": who}]]
        self.assertEqual(self.run_hosts(), 0)
        self.assertEqual(self.grants("r@example.com", [self.at("rob")]), {"api"})
        for who in ("ivan", "wes", "nel"):                     # issues only, no code unit, nothing said
            self.assertEqual(self.grants("x@example.com", [self.at(who)]), set(), who)


class Effective(Case):
    """hand grants and host grants together: `union` (default) or `host-only`."""

    def setUp(self):
        super().setUp()
        key = self.source("github", "acme")
        self.repo(key, "api", "acme/api")
        self.repo(key, "web", "acme/web")
        h = self.host.pages
        for r in ("api", "web"):
            h[f"/api/v3/repos/acme/{r}"] = [{"visibility": "private"}]
        h["/api/v3/repos/acme/api/collaborators"] = [[{"login": "ann"}]]
        h["/api/v3/repos/acme/web/collaborators"] = [[]]
        self.run_hosts()
        self.asked = ["api", "web", "local"]           # `local`: a hand-written project, no host

    def eff(self, hand, logins=("github:ann",)):
        return host_access.effective(hand, "ann@example.com", list(logins), self.asked, now=self.clock)

    def test_union(self):
        self.assertEqual(self.eff(["local"]), ["api", "local"])
        self.assertEqual(self.eff("*"), "*")
        self.assertEqual(self.eff([], logins=()), [])

    def test_host_only(self):
        os.environ["KI_HOST_ACCESS_MODE"] = "host-only"
        self.assertEqual(self.eff("*"), ["api", "local"])            # web: hand-given, the host says no
        self.assertEqual(self.eff(["web", "local"]), ["local"])
        self.assertEqual(self.eff(["local"]), ["local"])             # api: the host says yes, the admin no

    def test_host_only_before_the_first_run_closes_every_synced_project(self):
        os.environ["KI_HOST_ACCESS_MODE"] = "host-only"
        os.remove(host_access.snapshot_path())
        host_access.forget()
        self.assertEqual(self.eff("*"), ["local"])

    def test_host_only_a_project_synced_after_the_snapshot_needs_a_host_grant(self):
        os.environ["KI_HOST_ACCESS_MODE"] = "host-only"
        self.rows.append({"name": "new", "git": "https://git.example/acme/new.git", "branch": "main",
                          "docs": "docs", "source": self.rows[0]["source"], "path": "acme/new"})
        with open(self.synced, "w", encoding="utf-8") as f:    # `ki sync` listed it; no run asked the host yet
            json.dump({"version": 1, "sources": {}, "projects": self.rows}, f)
        self.asked.append("new")
        self.assertEqual(self.eff("*"), ["api", "local"])
        self.assertEqual(self.eff(["new", "local"]), ["local"])

    def test_host_only_an_unreadable_synced_list_closes_every_project_without_a_host_grant(self):
        os.environ["KI_HOST_ACCESS_MODE"] = "host-only"
        with open(self.synced, "w", encoding="utf-8") as f:
            f.write("{broken")
        host_access.forget()
        self.assertEqual(self.eff("*"), ["api"])          # `local` may be synced too: nobody can tell

    def test_off_changes_nothing(self):
        os.environ["KI_HOST_ACCESS"] = "off"
        self.assertEqual(self.eff(["local"]), ["local"])


class UsersPlugin(Case):
    def setUp(self):
        super().setUp()
        key = self.source("github", "acme")
        self.repo(key, "api", "acme/api")
        self.host.pages["/api/v3/repos/acme/api"] = [{"visibility": "private"}]
        self.host.pages["/api/v3/repos/acme/api/collaborators"] = [[{"login": "octocat"}]]
        self.run_hosts(now=time.time())
        self.store = users.Store(os.path.join(self.home, "users.json"))

    def test_host_logins_are_kept_checked_and_give_projects(self):
        key = self.store.add("ann@example.com", ["local"], host_logins=["GitHub:Octocat"])
        self.assertEqual(self.store.all()["ann@example.com"]["host_logins"], ["github:octocat"])
        self.assertEqual(self.store.permissions(key, ["api", "local"])[1]["projects"], ["api", "local"])
        with self.assertRaises(users.UserError):
            self.store.update("ann@example.com", host_logins=["octocat"])         # no host part
        self.store.update("ann@example.com", host_logins=[])
        self.assertEqual(self.store.permissions(key, ["api", "local"])[1]["projects"], ["local"])

    def test_a_user_with_only_host_grants_gets_in(self):
        key = self.store.add("bob@example.com", [], host_logins=["github:octocat"])
        self.assertEqual(self.store.permissions(key, ["api"]), (200, {"user": {"name": "bob@example.com"}, "projects": ["api"]}))
        os.environ["KI_HOST_ACCESS"] = "off"
        self.assertEqual(self.store.permissions(key, ["api"])[0], 403)

    def test_the_command_line_takes_host_logins(self):
        path = os.path.join(self.home, "users.json")
        out = subprocess.run(["python3", os.path.join(ROOT, "contrib", "users", "plugin.py"), "--file", path, "add",
                              "cli@example.com", "--projects", "local", "--github", "octocat", "--gitlab", "cli"],
                             capture_output=True, text=True, env={**os.environ})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(users.Store(path).all()["cli@example.com"]["host_logins"], ["github:octocat", "gitlab:cli"])
        out = subprocess.run(["python3", os.path.join(ROOT, "contrib", "users", "plugin.py"), "--file", path, "logins",
                              "cli@example.com", "--host", "git.example.com:c"], capture_output=True, text=True,
                             env={**os.environ})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(users.Store(path).all()["cli@example.com"]["host_logins"], ["git.example.com:c"])
        out = subprocess.run(["python3", os.path.join(ROOT, "contrib", "users", "plugin.py"), "--file", path, "logins",
                              "cli@example.com", "--host", "nohost"], capture_output=True, text=True, env={**os.environ})
        self.assertNotEqual(out.returncode, 0)

    def test_the_command_line_takes_bracketed_hosts_and_bitbucket_ids(self):
        path = os.path.join(self.home, "users.json")
        plugin = os.path.join(ROOT, "contrib", "users", "plugin.py")
        out = subprocess.run(["python3", plugin, "--file", path, "add", "cli@example.com", "--projects", "local",
                              "--bitbucket", "557058:aa", "--host", "[gitlab:8443]:ann"],
                             capture_output=True, text=True, env={**os.environ})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(users.Store(path).all()["cli@example.com"]["host_logins"],
                         ["[gitlab:8443]:ann", "bitbucket:557058:aa"])
        out = subprocess.run(["python3", plugin, "--file", path, "logins", "cli@example.com", "--host",
                              "gitlab.com:8443:ann"], capture_output=True, text=True, env={**os.environ})
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("[gitlab.com:8443]:ann", out.stderr)
        out = subprocess.run(["python3", plugin, "logins", "--help"], capture_output=True, text=True,
                             env={**os.environ})
        self.assertIn("[gitlab.com:8443]:ann", " ".join(out.stdout.split()))

    def page(self, form=None):
        class Core:
            PROJECTS = {"api": {}, "local": {}}
            KI = self.home
        req = {"method": "POST" if form else "GET", "path": "/users/hostsync" if form == "sync" else
               ("/users/save" if form else "/users"), "form": form if isinstance(form, dict) else {},
               "user": "boss@example.com", "base": "", "csrf": "c", "now": time.time(), "forget": lambda: None,
               "drop_sessions": lambda n: None, "audit": lambda *a: None, "usage": None}
        users.STORE = self.store
        return users.page(req, Core)

    def test_the_users_tab_shows_host_projects_the_sync_time_and_a_sync_button(self):
        self.store.add("boss@example.com", "*", admin=True)
        self.store.add("ann@example.com", ["local"], host_logins=["github:octocat"])
        status, _title, body = self.page()
        self.assertEqual(status, 200)
        self.assertIn("from the host: api", body)
        self.assertIn("/admin/users/hostsync", body)
        self.assertIn('name="logins"', body)
        self.assertNotIn('class="note bad"', body)
        # a save sets the logins from the row
        self.page({"name": "ann@example.com", "pick": "1", "p:local": "on", "logins": "github:octocat gitea:ann"})
        self.assertEqual(self.store.all()["ann@example.com"]["host_logins"], ["gitea:ann", "github:octocat"])

    def test_a_stale_snapshot_shows_a_red_notice(self):
        self.store.add("boss@example.com", "*", admin=True)
        os.environ["KI_HOST_ACCESS_STALE_HOURS"] = "1"
        self.run_hosts(now=time.time() - 3 * 3600)
        status, _t, body = self.page()
        self.assertIn('class="note bad"', body)
        self.assertIn("api", body)

    def test_sync_now_runs_the_hosts(self):
        self.store.add("boss@example.com", "*", admin=True)
        with open(os.path.join(self.home, "ki.projects.toml"), "w", encoding="utf-8") as f:
            f.write("\n".join(self.blocks))
        self.host.pages["/api/v3/repos/acme/api/collaborators"] = [[{"login": "newbie"}]]
        _s, _t, body = self.page("sync")
        self.assertIn("started", body)
        users.wait_host_sync(30)
        self.assertEqual(host_access.host_grants("n@example.com", ["github:newbie"], host_access.read_snapshot(),
                                                 time.time()), {"api"})

    def test_off_shows_nothing_of_it(self):
        os.environ["KI_HOST_ACCESS"] = "off"
        self.store.add("boss@example.com", "*", admin=True)
        _s, _t, body = self.page()
        self.assertNotIn("hostsync", body)
        self.assertNotIn('name="logins"', body)


class Wiring(Case):
    def test_tick_runs_only_when_on_and_due(self):
        key = self.source("github", "acme")
        self.repo(key, "web", "acme/web", "public")
        self.host.pages["/api/v3/repos/acme/web"] = [{"visibility": "public"}]
        self.run_hosts()
        n = len(self.host.requests)
        env = {**os.environ, "KI_HOST_ACCESS_INTERVAL": "3600"}
        p = subprocess.run(["python3", os.path.join(BIN, "host_access.py"), "tick", self.cfg, self.synced],
                           capture_output=True, text=True, env=env)
        self.assertEqual((p.returncode, len(self.host.requests)), (0, n), p.stderr)     # ran just now: not due
        env["KI_HOST_ACCESS_INTERVAL"] = "0"
        p = subprocess.run(["python3", os.path.join(BIN, "host_access.py"), "tick", self.cfg, self.synced],
                           capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertGreater(len(self.host.requests), n)
        env["KI_HOST_ACCESS"] = "off"
        m = len(self.host.requests)
        subprocess.run(["python3", os.path.join(BIN, "host_access.py"), "run", self.cfg, self.synced],
                       capture_output=True, text=True, env=env)
        self.assertEqual(len(self.host.requests), m)

    def test_ki_sync_runs_the_host_access_after_the_listing(self):
        key = self.source("github", "acme")
        self.host.pages["/api/v3/orgs/acme/repos"] = [[{
            "name": "web", "full_name": "acme/web", "clone_url": "https://git.example/acme/web.git",
            "default_branch": "main", "visibility": "public", "private": False, "size": 1}]]
        self.host.pages["/api/v3/repos/acme/web"] = [{"visibility": "public"}]
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write("\n".join(self.blocks))
        env = {k: v for k, v in os.environ.items() if k != "KI_DATABASE_URL"}
        env.update({"KI_ADDONS": "none", "KI_QMD_BACKEND": "none"})
        p = subprocess.run(["bash", os.path.join(BIN, "ki"), "sync"], capture_output=True, text=True, env=env,
                           timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(host_access.read_snapshot()["projects"]["web"]["public"])
        self.assertEqual(host_access.read_snapshot()["projects"]["web"]["path"], "acme/web")
        self.assertTrue(key.startswith("github "))


if __name__ == "__main__":
    unittest.main()
