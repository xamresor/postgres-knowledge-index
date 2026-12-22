"""The server knows the projects `ki sync` listed from a code host (`[[source]]`), like the build does.

The server read only the hand-written `[[project]]` blocks: a synced project was "unknown project" in the
`project` argument and had no channel, remote or branch in the provenance of an answer."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import _kitest  # noqa: F401  (bin/ on the path)

import ki_core

CFG = '''[[project]]
name = "shop-web"
code = "/srv/web"

[[source]]
host = "github"
org = "acme"
'''


class SyncedProjectsKnown(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = os.path.join(self.tmp.name, "ki.projects.toml")
        with open(self.cfg, "w") as f:
            f.write(CFG)
        import sync_sources
        with open(self.cfg, "rb") as f:
            import tomllib
            key = sync_sources.sources(tomllib.load(f))[0]["key"]
        rows = [{"name": "shop-api", "git": "https://x:tok@github.com/acme/shop-api.git", "branch": "main",
                 "docs": "docs", "source": key},
                {"name": "shop-web", "git": "https://github.com/acme/shop-web.git", "branch": "main",
                 "docs": "docs", "source": key},
                {"name": "gone", "git": "https://github.com/old/gone.git", "branch": "main", "docs": "docs",
                 "source": "github https://api.github.com old"}]
        with open(os.path.join(self.tmp.name, "synced-projects.json"), "w") as f:
            json.dump({"version": 1, "sources": {}, "projects": rows}, f)
        p = mock.patch.object(ki_core, "KI", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)
        ki_core._BLOCKS_CACHE.clear()
        self.addCleanup(ki_core._BLOCKS_CACHE.clear)

    def test_a_synced_project_is_a_project_of_the_server(self):
        self.assertEqual(sorted(ki_core.load_projects(self.cfg)), ["shop-api", "shop-web"])

    def test_a_hand_written_block_wins_on_a_name(self):
        web = next(b for b in ki_core._project_blocks(self.cfg) if b["name"] == "shop-web")
        self.assertEqual(web.get("code"), "/srv/web")

    def test_its_provenance_names_the_remote_without_the_login(self):
        api = next(b for b in ki_core._project_blocks(self.cfg) if b["name"] == "shop-api")
        with mock.patch.object(ki_core, "_heads", lambda: ({(api["git"], "main"): "a" * 40}, {})):
            self.assertEqual(ki_core._project_facts(api),
                             {"project": "shop-api", "channel": "git", "branch": "main", "commit": "a" * 40,
                              "remote": "https://github.com/acme/shop-api.git"})

    def test_a_new_sync_is_seen_without_a_restart(self):
        self.assertIn("shop-api", ki_core.load_projects(self.cfg))
        path = os.path.join(self.tmp.name, "synced-projects.json")
        with open(path, "w") as f:
            json.dump({"version": 1, "sources": {}, "projects": []}, f)
        os.utime(path, ns=(1, 1))
        self.assertEqual(sorted(ki_core.load_projects(self.cfg)), ["shop-web"])

    def test_a_reader_never_meets_an_empty_list_and_one_thread_reads_the_files(self):
        """The list was cleared, then filled: a call at that moment heard "unknown project"."""
        seen: list[set] = []

        class Watched(dict):
            """Notes what a reader would find after each change."""
            def clear(self):
                super().clear()
                seen.append(set(self))

            def update(self, *a, **kw):
                super().update(*a, **kw)
                seen.append(set(self))

            def pop(self, *a):
                out = super().pop(*a)
                seen.append(set(self))
                return out

        loaded, reads = Watched(ki_core.load_projects(self.cfg), gone=[]), []
        load = ki_core.load_projects

        def slow_load():
            reads.append(1)
            time.sleep(0.1)
            return load(self.cfg)
        with mock.patch.object(ki_core, "PROJECTS", loaded), mock.patch.object(ki_core, "_LOADED", loaded), \
                mock.patch.object(ki_core, "DOC_PROJECTS", set()), mock.patch.object(ki_core, "_LOADED_STAMP", None), \
                mock.patch.object(ki_core, "load_projects", slow_load), \
                mock.patch.object(ki_core.paths, "config_file", lambda name: self.cfg):
            threads = [threading.Thread(target=ki_core._refresh_projects) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(sorted(loaded), ["shop-api", "shop-web"])
        self.assertTrue(seen)
        for names in seen:
            self.assertLessEqual({"shop-api", "shop-web"}, names)
        self.assertEqual(len(reads), 1)

    def test_a_running_server_takes_a_new_sync(self):
        """The names the server checks the `project` argument against follow the files, without a restart."""
        loaded = ki_core.load_projects(self.cfg)
        docs = set()
        with mock.patch.object(ki_core, "PROJECTS", loaded), mock.patch.object(ki_core, "_LOADED", loaded), \
                mock.patch.object(ki_core, "DOC_PROJECTS", docs), \
                mock.patch.object(ki_core, "_LOADED_STAMP", ki_core._projects_stamp(self.cfg)), \
                mock.patch.object(ki_core.paths, "config_file", lambda name: self.cfg):
            ki_core._refresh_projects()
            self.assertEqual(sorted(ki_core.PROJECTS), ["shop-api", "shop-web"])
            path = os.path.join(self.tmp.name, "synced-projects.json")
            with open(path, "w") as f:
                json.dump({"version": 1, "sources": {}, "projects": []}, f)
            os.utime(path, ns=(1, 1))
            ki_core._refresh_projects()
            self.assertEqual(sorted(ki_core.PROJECTS), ["shop-web"])
            self.assertIs(ki_core.PROJECTS, loaded)

    def test_a_project_list_set_by_hand_is_left_alone(self):
        mine = {"x": []}
        with mock.patch.object(ki_core, "PROJECTS", mine), mock.patch.object(ki_core, "_LOADED_STAMP", None), \
                mock.patch.object(ki_core.paths, "config_file", lambda name: self.cfg):
            ki_core._refresh_projects()
        self.assertEqual(mine, {"x": []})

    def test_a_broken_list_leaves_the_hand_written_projects(self):
        with open(os.path.join(self.tmp.name, "synced-projects.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(sorted(ki_core.load_projects(self.cfg)), ["shop-web"])


if __name__ == "__main__":
    unittest.main()
