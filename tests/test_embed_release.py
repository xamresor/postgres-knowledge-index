#!/usr/bin/env python3
"""After a docs sync that embedded chunks, the local embed unit is restarted to give its memory back.

bin/embed_server.mjs runs the model through qmd's engine with Vulkan on the integrated GPU. A build that
embeds many chunks leaves about 5 GB of shared GPU memory in the unit (measured 2026-11-27), held until a
restart. `embed_client.release_after_build` restarts the unit when the sync embedded something and the
endpoint is that unit. KI_EMBED_RELEASE: `auto` (default) = only when the user unit ki-embed.service is
active, serves KI_EMBED_URL and belongs to this instance (its KI_HOME, or else its working folder, is
this instance's data folder); `off` = never; any other value = the name of the unit to restart.
A second KI instance on the same machine (a bench, a test stand) shares the unit but does not own it: it
only logs a hint (2026-12-21: a bench build restarted the embedder of the live server).
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import embed_client  # noqa: E402

FAKE = """#!/bin/sh
echo "$*" >> "{log}"
case "$*" in
  *is-active*) [ "{active}" = 1 ] && exit 0 || exit 3 ;;
  *show*Environment*) echo "Environment={env}"; echo "WorkingDirectory={wd}" ;;
esac
exit 0
"""


class Release(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.tmp.name, "calls")
        # PATH is the fake folder only: a test never reaches the real systemctl of this machine
        self.home = os.path.join(self.tmp.name, "home")
        os.makedirs(self.home)
        self.env = mock.patch.dict(os.environ, {"PATH": self.bin, "KI_HOME": self.home,
                                                "KI_EMBED_URL": "http://127.0.0.1:11435/v1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("KI_EMBED_RELEASE", None)

    def systemctl(self, active: bool = True, env: str = "KI_EMBED_HOST=127.0.0.1 KI_EMBED_PORT=11435",
                  wd: str | None = None):
        path = os.path.join(self.bin, "systemctl")
        with open(path, "w", encoding="utf-8") as f:
            f.write(FAKE.format(log=self.log, active=1 if active else 0, env=env,
                                wd=self.home if wd is None else wd))
        os.chmod(path, 0o755)

    def restarts(self) -> list[str]:
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as f:
            return [line.strip() for line in f if " restart " in f" {line.strip()} "]

    def release(self, embedded: int) -> bool:
        lines = []
        done = embed_client.release_after_build(embedded, log=lines.append)
        self.lines = lines
        return done

    def test_a_sync_that_embedded_restarts_the_local_unit(self):
        self.systemctl()
        self.assertTrue(self.release(12))
        self.assertEqual(self.restarts(), ["--user restart ki-embed.service"])
        self.assertIn("ki-embed.service", " ".join(self.lines))

    def test_nothing_embedded_nothing_restarted(self):
        self.systemctl()
        self.assertFalse(self.release(0))
        self.assertEqual(self.restarts(), [])

    def test_off(self):
        self.systemctl()
        os.environ["KI_EMBED_RELEASE"] = "off"
        self.assertFalse(self.release(5))
        self.assertEqual(self.restarts(), [])

    def test_another_unit_by_name(self):
        self.systemctl(env="KI_EMBED_PORT=11435")
        os.environ["KI_EMBED_RELEASE"] = "my-embed.service"
        self.assertTrue(self.release(5))
        self.assertEqual(self.restarts(), ["--user restart my-embed.service"])

    def test_no_systemd_no_restart_and_no_error(self):
        self.assertFalse(self.release(5))       # no systemctl on PATH
        self.assertEqual(self.restarts(), [])

    def test_a_unit_that_does_not_run_is_left_alone(self):
        self.systemctl(active=False)
        self.assertFalse(self.release(5))
        self.assertEqual(self.restarts(), [])

    def test_a_remote_endpoint_is_not_the_unit(self):
        self.systemctl()
        os.environ["KI_EMBED_URL"] = "http://10.0.0.5:11435/v1"
        self.assertFalse(self.release(5))
        self.assertEqual(self.restarts(), [])

    def test_a_unit_on_another_port_is_not_the_endpoint(self):
        self.systemctl(env="KI_EMBED_PORT=11999")
        self.assertFalse(self.release(5))
        self.assertEqual(self.restarts(), [])

    def test_a_unit_without_a_port_setting_serves_the_default_port(self):
        self.systemctl(env="")
        self.assertTrue(self.release(5))

    def test_a_unit_of_another_instance_is_left_alone_with_a_hint(self):
        other = os.path.join(self.tmp.name, "live")
        os.makedirs(other)
        self.systemctl(wd=other)
        self.assertFalse(self.release(5))
        self.assertEqual(self.restarts(), [])
        hint = " ".join(self.lines)
        self.assertIn("ki-embed.service", hint)
        self.assertIn("KI_EMBED_RELEASE=ki-embed.service", hint)

    def test_the_units_own_ki_home_decides_over_its_working_folder(self):
        other = os.path.join(self.tmp.name, "live")
        os.makedirs(other)
        self.systemctl(env=f"KI_EMBED_PORT=11435 KI_HOME={self.home}", wd=other)
        self.assertTrue(self.release(5))
        self.systemctl(env=f"KI_EMBED_PORT=11435 KI_HOME={other}", wd=self.home)
        self.assertFalse(self.release(5))

    def test_a_unit_without_a_home_is_not_owned(self):
        self.systemctl(wd="")
        self.assertFalse(self.release(5))
        self.assertEqual(self.restarts(), [])

    def test_a_unit_named_in_the_setting_is_restarted_whoever_owns_it(self):
        self.systemctl(wd=os.path.join(self.tmp.name, "live"))
        os.environ["KI_EMBED_RELEASE"] = "ki-embed.service"
        self.assertTrue(self.release(5))

    def test_a_failed_restart_is_a_line_not_an_error(self):
        self.systemctl()
        with open(os.path.join(self.bin, "systemctl"), "a", encoding="utf-8") as f:
            f.write("")
        path = os.path.join(self.bin, "systemctl")
        with open(path, encoding="utf-8") as f:
            text = f.read().replace("exit 0\n", 'case "$*" in *restart*) exit 1 ;; esac\nexit 0\n', 1)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        self.assertFalse(self.release(5))
        self.assertIn("could not restart", " ".join(self.lines))


class SyncCallsIt(unittest.TestCase):
    def test_pg_docs_sync_passes_the_number_of_embedded_chunks(self):
        import pg_docs
        res = {"a": {"indexed": 1, "updated": 0, "unchanged": 0, "removed": 0, "embedded": 3},
               "b": {"indexed": 0, "updated": 0, "unchanged": 2, "removed": 0, "embedded": 4}}
        with mock.patch.object(pg_docs.pg, "connect"), mock.patch.object(pg_docs, "embedder", return_value=None), \
                mock.patch.object(pg_docs, "sync_stage", return_value=res), \
                mock.patch.object(pg_docs.embed_client, "release_after_build") as release, \
                mock.patch("sys.argv", ["pg_docs.py", "sync", "/nowhere"]), mock.patch("builtins.print"):
            self.assertEqual(pg_docs.main(), 0)
        self.assertEqual(release.call_args.args[0], 7)


if __name__ == "__main__":
    unittest.main()
