#!/usr/bin/env python3
"""Licenses of the paid add-ons (bin/license.py), the gate on them (bin/addons.py, bin/plugins.py, the admin
page), the Feedback page (bin/feedback.py) and the removal of the old `questions` add-on."""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _kitest import BIN  # noqa: E402  (the test guard)

import addons  # noqa: E402
import admin  # noqa: E402
import feedback  # noqa: E402
import license as lic  # noqa: E402
import plugins  # noqa: E402

SEED = bytes(range(32))


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _keypair(seed: bytes):
    """RFC 8032 key generation and signing, for the tests only (the product only verifies)."""
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    public = _compress(lic._mul(a, lic.BASE))
    return a, h[32:], public


def _compress(point) -> bytes:
    zinv = pow(point[2], lic._P - 2, lic._P)
    x, y = point[0] * zinv % lic._P, point[1] * zinv % lic._P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


A, PREFIX, PUBLIC = _keypair(SEED)


def sign(message: bytes) -> bytes:
    r = int.from_bytes(hashlib.sha512(PREFIX + message).digest(), "little") % lic._Q
    big_r = _compress(lic._mul(r, lic.BASE))
    k = int.from_bytes(hashlib.sha512(big_r + PUBLIC + message).digest(), "little") % lic._Q
    return big_r + ((r + k * A) % lic._Q).to_bytes(32, "little")


def make_key(addons_="all", expires=None, holder="Acme SIA", v=1) -> str:
    expires = expires or (datetime.date.today() + datetime.timedelta(days=30)).isoformat()
    payload = json.dumps({"v": v, "id": "11111111-2222-3333-4444-555555555555", "holder": holder, "addons": addons_,
                          "issued": "2026-01-01", "expires": expires}, sort_keys=True, separators=(",", ":"))
    body = f"KI1.{_b64(payload.encode())}"
    return f"{body}.{_b64(sign(body.encode()))}"


PAID = 'NAME = "paid"\nBSL = True\nDESCRIPTION = "x"\nTOOLS = []\ndef call(n, a, al, core):\n    return "ok"\n'
FREE = 'NAME = "free"\nDESCRIPTION = "x"\nTOOLS = []\ndef call(n, a, al, core):\n    return "ok"\n'


class Base(unittest.TestCase):
    """A data folder of its own, the test public key, no env key, file mode."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {"KI_HOME": self.tmp.name}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(lic, "PUBLIC_KEY", PUBLIC)):
            p.start()
            self.addCleanup(p.stop)
        for k in ("KI_LICENSE", "KI_LICENSE_PERSONAL", "KI_ADDONS", "KI_DATABASE_URL", "KB_DATABASE_URL",
                  "KI_FEEDBACK_URL"):
            os.environ.pop(k, None)
        lic._forget()
        addons._cache.clear()
        self.addCleanup(lic._forget)
        for name, src in (("paid", PAID), ("free", FREE)):
            d = os.path.join(self.tmp.name, "plugins", name)
            os.makedirs(d)
            with open(os.path.join(d, "plugin.py"), "w") as f:
                f.write(src)
        plugins._loaded.pop("paid", None)
        plugins._loaded.pop("free", None)
        plugins._refused.clear()
        self.addCleanup(plugins._loaded.pop, "paid", None)
        self.addCleanup(plugins._loaded.pop, "free", None)


class Verify(unittest.TestCase):
    def test_rfc8032_vector(self):
        pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61"
                            "e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
        self.assertTrue(lic.ed25519_verify(pub, b"", sig))
        self.assertFalse(lic.ed25519_verify(pub, b"x", sig))
        self.assertFalse(lic.ed25519_verify(pub, b"", sig[:-1] + bytes([sig[-1] ^ 1])))

    def test_the_product_key_constant_is_32_bytes(self):
        self.assertEqual(len(base64.b64decode("RgmTyQP1oIHHUrsSUbMiprzZmcJhc8jMvF/A1UspVkI=")), 32)


class Parse(Base):
    def test_valid_key(self):
        got = lic.parse(make_key(["co-change"], holder="Acme SIA"))
        self.assertEqual(got["holder"], "Acme SIA")
        self.assertFalse(lic.expired(got))

    def test_bad_signature(self):
        key = make_key()
        head, payload, sig = key.split(".")
        other = make_key(holder="Other Ltd").split(".")[1]
        for bad in (f"{head}.{other}.{sig}", f"{head}.{payload}.{sig[:-2]}AA", f"{head}.{payload}."):
            with self.assertRaises(lic.LicenseError):
                lic.parse(bad)

    def test_not_a_key(self):
        for bad in ("", "hello", "KI2.a.b", "KI1.a", "KI1.!!!.???"):
            with self.assertRaises(lic.LicenseError):
                lic.parse(bad)

    def test_wrong_version_is_refused(self):
        with self.assertRaisesRegex(lic.LicenseError, "version"):
            lic.parse(make_key(v=2))

    def test_the_public_key_decides(self):
        with mock.patch.object(lic, "PUBLIC_KEY", lic.PUBLIC_KEY[:-1] + b"\x00"):
            with self.assertRaises(lic.LicenseError):
                lic.parse(make_key())

    def test_expired(self):
        got = lic.parse(make_key(expires="2020-01-01"))   # an expired key still parses
        self.assertTrue(lic.expired(got))
        self.assertTrue(lic.expired(got, datetime.date(2026, 1, 1)))
        today = datetime.date.today().isoformat()
        self.assertFalse(lic.expired(lic.parse(make_key(expires=today))))   # the last day counts

    def test_covers(self):
        every = lic.parse(make_key("all"))
        some = lic.parse(make_key(["co-change"]))
        self.assertTrue(lic.covers(every, "api-breaking"))
        self.assertTrue(lic.covers(some, "co-change"))
        self.assertFalse(lic.covers(some, "api-breaking"))


class Gate(Base):
    def test_no_license_refuses_and_says_what_to_do(self):
        why = addons.gate("paid")
        self.assertIn("paid needs a license", why)
        self.assertIn("/admin", why)
        self.assertIn("https://knowledge-index.sereda.lv/pricing", why)
        self.assertIn("personal", why)

    def test_core_addons_are_not_gated(self):
        self.assertIsNone(addons.gate("free"))
        self.assertIsNone(addons.gate("code-grep"))

    def test_a_covering_key_opens_it_a_foreign_key_does_not(self):
        lic.set_key(make_key(["co-change"]))
        self.assertIn("does not cover", addons.gate("paid"))
        lic.set_key(make_key("all"))
        self.assertIsNone(addons.gate("paid"))
        lic.set_key(make_key(["paid"]))
        self.assertIsNone(addons.gate("paid"))

    def test_set_key_refuses_bad_and_expired_keys(self):
        with self.assertRaises(lic.LicenseError):
            lic.set_key("KI1.x.y")
        with self.assertRaisesRegex(lic.LicenseError, "expired"):
            lic.set_key(make_key(expires="2020-01-01"))
        self.assertEqual(lic.status()["state"], "none")

    def test_personal_use_opens_it(self):
        lic.set_personal("Ann")
        st = lic.status()
        self.assertEqual(st["personal"]["name"], "Ann")
        self.assertEqual(st["personal"]["date"], datetime.date.today().isoformat())
        self.assertIsNone(addons.gate("paid"))
        with self.assertRaises(lic.LicenseError):
            lic.set_personal("  ")

    def test_clear_removes_both(self):
        lic.set_key(make_key())
        lic.set_personal("Ann")
        lic.clear()
        self.assertEqual(lic.status()["state"], "none")
        self.assertIsNone(lic.status()["personal"])
        self.assertTrue(addons.gate("paid"))

    def test_env_key_wins_over_the_stored_one(self):
        lic.set_key(make_key(holder="Stored Ltd"))
        os.environ["KI_LICENSE"] = make_key(holder="Env Ltd")
        lic._forget()
        st = lic.status()
        self.assertEqual((st["holder"], st["source"]), ("Env Ltd", "env"))

    def test_expired_keeps_loaded_addons_but_refuses_a_new_one(self):
        key = make_key("all", expires="2020-01-01")
        os.environ["KI_LICENSE"] = key          # an expired key can only come in this way (or by age)
        lic._forget()
        self.assertEqual(lic.status()["state"], "expired")
        self.assertIn("expired on 2020-01-01", addons.gate("paid"))                    # switching on: refused
        self.assertIsNone(addons.gate("paid", switching_on=False))                     # already on: keeps loading
        mods = plugins.active({"paid"})
        self.assertEqual([m.NAME for m in mods], ["paid"])

    def test_load_time_gate(self):
        self.assertEqual(plugins.active({"paid", "free"}).__len__(), 1)                 # only the free one loads
        lic.set_key(make_key("all"))
        names = sorted(m.NAME for m in plugins.active({"paid", "free"}))
        self.assertEqual(names, ["free", "paid"])

    def test_is_bsl_reads_the_source(self):
        self.assertTrue(plugins.is_bsl("paid"))
        self.assertFalse(plugins.is_bsl("free"))
        self.assertFalse(plugins.is_bsl("nothing"))

    def test_the_shipped_addons_are_marked(self):
        root = os.path.dirname(BIN)
        for name in ("co-change", "api-breaking"):
            with open(os.path.join(root, "addons", name, "plugin.py")) as f:
                self.assertRegex(f.read(), r"(?m)^BSL = True")

    def run_cli(self, *args, env=None):
        e = {**os.environ, "KI_HOME": self.tmp.name, **(env or {})}
        return subprocess.run([sys.executable, os.path.join(BIN, "addons.py"), *args], env=e,
                              capture_output=True, text=True, timeout=60)

    def test_cli_on_is_refused_without_a_license(self):
        p = self.run_cli("on", "paid")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("refused", p.stderr)
        self.assertIn("pricing", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "addons.json")))
        p = self.run_cli("on", "free")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_cli_on_works_with_personal_use_and_list_marks_the_state(self):
        before = self.run_cli("list").stdout
        self.assertIn("[needs a license]", before)
        lic.set_personal("Ann")
        p = self.run_cli("on", "paid")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("[needs a license]", self.run_cli("list").stdout)

    def test_cli_license_commands(self):
        for args, want in ((("show",), "license: none"), (("personal", "Ann"), "personal use declared by Ann")):
            p = subprocess.run([sys.executable, os.path.join(BIN, "license.py"), *args],
                               env={**os.environ, "KI_HOME": self.tmp.name}, capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(want, p.stdout)
        p = subprocess.run([sys.executable, os.path.join(BIN, "license.py"), "set", "KI1.a.b"],
                           env={**os.environ, "KI_HOME": self.tmp.name}, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("error:", p.stderr)


class AdminPage(Base):
    def test_settings_page_shows_the_license_box_and_needs_a_license(self):
        page = admin.settings_page("", "tok").decode()
        self.assertIn("License", page)
        self.assertIn("needs a license", page)
        self.assertIn('name="key"', page)
        lic.set_key(make_key("all", holder="Acme SIA"))
        page = admin.settings_page("", "tok").decode()
        self.assertIn("Acme SIA", page)
        self.assertNotIn("needs a license", page)

    def test_expired_license_shows_a_red_notice(self):
        os.environ["KI_LICENSE"] = make_key("all", expires="2020-01-01")
        lic._forget()
        page = admin.settings_page("", "tok").decode()
        self.assertIn("The license expired", page)
        self.assertIn("license expired", page)

    def test_switching_on_goes_through_the_gate(self):
        status, note, done = admin.change_setting({"name": "paid", "on": "1"})
        self.assertEqual((status, done), (403, ""))
        self.assertIn("needs a license", note)
        status, _, done = admin.change_license({"how": "personal", "name": "Ann"})
        self.assertEqual(status, 200)
        status, _, done = admin.change_setting({"name": "paid", "on": "1"})
        self.assertEqual((status, done), (200, "paid"))

    def test_change_license(self):
        self.assertEqual(admin.change_license({"how": "key", "key": "nonsense"})[0], 400)
        self.assertEqual(admin.change_license({"how": "key", "key": make_key()})[0], 200)
        self.assertEqual(lic.status()["state"], "valid")
        self.assertEqual(admin.change_license({"how": "clear"})[0], 200)
        self.assertEqual(lic.status()["state"], "none")
        os.environ["KI_LICENSE"] = make_key()
        self.assertEqual(admin.change_license({"how": "key", "key": make_key()})[0], 409)


class Hello(BaseHTTPRequestHandler):
    seen: list = []
    answer = 201

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        Hello.seen.append((self.path, self.headers.get("Content-Type"), json.loads(body)))
        self.send_response(Hello.answer)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


class Feedback(Base):
    def setUp(self):
        super().setUp()
        Hello.seen, Hello.answer = [], 201
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Hello)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        os.environ["KI_FEEDBACK_URL"] = f"http://127.0.0.1:{srv.server_address[1]}/ki/feedback"

    def test_post_holds_only_message_contact_and_version(self):
        sent, text = admin.send_feedback({"message": "  The search is good.  ", "contact": "ann@example.com",
                                          "csrf": "secret", "extra": "nope"})
        self.assertTrue(sent, text)
        path, ctype, body = Hello.seen[0]
        self.assertEqual(path, "/ki/feedback")
        self.assertEqual(ctype, "application/json")
        self.assertEqual(body, {"message": "The search is good.", "contact": "ann@example.com",
                                "version": admin.ki_core.VERSION})

    def test_contact_is_optional(self):
        self.assertTrue(feedback.send("hi", "", "0.15.1")[0])
        self.assertEqual(Hello.seen[0][2], {"message": "hi", "version": "0.15.1"})

    def test_empty_and_long_messages_are_not_sent(self):
        self.assertFalse(feedback.send("   ")[0])
        self.assertFalse(feedback.send("x" * 4001)[0])
        self.assertFalse(feedback.send("hi", "c" * 201)[0])
        self.assertEqual(Hello.seen, [])

    def test_server_answers_are_shown(self):
        Hello.answer = 429
        sent, text = feedback.send("hi")
        self.assertFalse(sent)
        self.assertIn("too many", text)
        Hello.answer = 422
        self.assertIn("did not accept", feedback.send("hi")[1])

    def test_unreachable_server_is_a_message_not_a_crash(self):
        os.environ["KI_FEEDBACK_URL"] = "http://127.0.0.1:9/x"
        sent, text = feedback.send("hi", timeout=2)
        self.assertFalse(sent)
        self.assertIn("cannot be reached", text)

    def test_off_hides_the_page_and_the_tab(self):
        self.assertIn(">Feedback<", admin.page("t", "", "", "", "tok").decode())
        os.environ["KI_FEEDBACK_URL"] = "off"
        self.assertNotIn(">Feedback<", admin.page("t", "", "", "", "tok").decode())
        self.assertIn("switched off", admin.feedback_page("", "tok").decode())
        self.assertFalse(feedback.send("hi")[0])
        self.assertEqual(Hello.seen, [])

    def test_the_page_says_what_leaves_the_server(self):
        page = admin.feedback_page("", "tok").decode()
        self.assertIn("<textarea", page)
        self.assertIn("no code", page)
        self.assertIn("127.0.0.1", page)


class QuestionsGone(Base):
    def test_an_old_addons_json_naming_questions_does_not_crash(self):
        with mock.patch.object(addons, "state_file", lambda: os.path.join(self.tmp.name, "addons.json")):
            with open(os.path.join(self.tmp.name, "addons.json"), "w") as f:
                json.dump(["questions", "metrics", "admin"], f)
            addons._cache.clear()
            self.assertEqual(addons.enabled(), {"metrics"})
            self.assertNotIn("questions", addons.known())
            admin.settings_page("", "tok")   # the page renders

    def test_nothing_of_the_page_is_left(self):
        self.assertFalse(hasattr(admin, "questions_page"))
        self.assertNotIn("Questions", admin.page("t", "", "", "", "tok").decode())


if __name__ == "__main__":
    unittest.main()
