#!/usr/bin/env python3
"""The commercial model of 2026-11-30: a key per seat (and a trial key), eight paid add-ons, and the five
newly paid ones moved under the BSL into addons/ as plugins that fill generic hooks of the core.

Free: the AGPL core and code-grep, docs-text, code-mode, tool-multicall (never gated). Paid for a company
(BSL 1.1): scip, audit, metrics, datadict, fast-routes, co-change, api-breaking, review.
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _kitest import BIN  # noqa: E402  (the test guard)

import addons  # noqa: E402
import admin  # noqa: E402
import license as lic  # noqa: E402
import plugins  # noqa: E402
from test_license import PUBLIC, make_key as _make_key  # noqa: E402

ROOT = os.path.dirname(BIN)
NEW_PAID = ("scip", "audit", "metrics", "datadict", "fast-routes")
FREE = ("code-grep", "docs-text", "code-mode", "tool-multicall")


def make_key(addons_="all", expires=None, holder="Acme SIA", seats=None, trial=None) -> str:
    """test_license.make_key with the new fields."""
    import base64
    import test_license as tl
    if seats is None and trial is None:
        return _make_key(addons_, expires, holder)
    expires = expires or (datetime.date.today() + datetime.timedelta(days=200)).isoformat()
    body = {"v": 1, "id": "11111111-2222-3333-4444-555555555555", "holder": holder, "addons": addons_,
            "issued": "2026-01-01", "expires": expires}
    if seats is not None:
        body["seats"] = seats
    if trial is not None:
        body["trial"] = trial
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"))
    head = f"KI1.{base64.urlsafe_b64encode(payload.encode()).rstrip(b'=').decode()}"
    return f"{head}.{tl._b64(tl.sign(head.encode()))}"


def in_days(n: int) -> str:
    return (datetime.date.today() + datetime.timedelta(days=n)).isoformat()


class Base(unittest.TestCase):
    """A data folder of its own, the test public key, no key and no declaration, file mode."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch.dict(os.environ, {"KI_HOME": self.tmp.name}), mock.patch.object(lic, "PUBLIC_KEY", PUBLIC)):
            p.start()
            self.addCleanup(p.stop)
        for k in ("KI_LICENSE", "KI_LICENSE_PERSONAL", "KI_ADDONS", "KI_METRICS", "KI_DATABASE_URL",
                  "KB_DATABASE_URL"):
            os.environ.pop(k, None)
        lic._forget()
        addons._cache.clear()
        plugins._refused.clear()
        plugins.forget_hooks()
        self.addCleanup(lic._forget)
        self.addCleanup(plugins.forget_hooks)

    def users(self, active: int, disabled: int = 0) -> None:
        users = {f"u{i}": {"disabled": False, "tokens": {}} for i in range(active)}
        users.update({f"d{i}": {"disabled": True, "tokens": {}} for i in range(disabled)})
        with open(os.path.join(self.tmp.name, "users.json"), "w") as f:
            json.dump({"users": users}, f)


class KeyFormat(Base):
    def test_seats_and_trial_are_read(self):
        got = lic.parse(make_key(seats=5, trial=True))
        self.assertEqual((got["seats"], got["trial"]), (5, True))
        lic.set_key(make_key(seats=5))
        st = lic.status()
        self.assertEqual((st["seats"], st["trial"]), (5, False))

    def test_a_key_without_seats_stays_valid_and_counts_as_unlimited(self):
        lic.set_key(make_key())
        st = lic.status()
        self.assertEqual((st["state"], st["seats"]), ("valid", None))
        self.assertIn("unlimited seats", lic.describe(st))

    def test_bad_seats_or_trial_are_refused(self):
        for bad in (0, -2, "5", True, 2.5):
            with self.assertRaises(lic.LicenseError, msg=repr(bad)):
                lic.parse(make_key(seats=bad))
        with self.assertRaises(lic.LicenseError):
            lic.parse(make_key(seats=3, trial="yes"))

    def test_show_names_seats_trial_and_expiry(self):
        lic.set_key(make_key(seats=12, trial=True, expires=in_days(30)))
        text = lic.describe()
        self.assertIn("12 seats", text)
        self.assertIn("trial", text)
        self.assertIn(in_days(30), text)

    def test_cli_show_and_addon_list(self):
        lic.set_key(make_key(seats=3, expires=in_days(100)))
        env = {**os.environ, "KI_HOME": self.tmp.name}
        # the subprocess has the product key: give it the key through a stored file signed by the test key
        # is not possible, so check the text paths in-process and the CLI wiring on "none"
        p = subprocess.run([sys.executable, os.path.join(BIN, "addons.py"), "list"], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("license:", p.stdout)
        out = lic.describe()
        self.assertIn("3 seats", out)
        self.assertIn(in_days(100), out)


class Notices(Base):
    def test_a_key_that_ends_within_14_days_gets_a_calm_notice(self):
        lic.set_key(make_key(seats=5, expires=in_days(10)))
        notes = lic.notices()
        self.assertEqual(notes, [f"the key ends on {in_days(10)}: set the new key from the renewal email"])
        self.assertIn(f"note: the key ends on {in_days(10)}", lic.describe())

    def test_no_notice_with_more_than_14_days_left(self):
        lic.set_key(make_key(seats=5, expires=in_days(15)))
        self.assertEqual(lic.notices(), [])
        lic.set_key(make_key(seats=5, expires=in_days(14)))
        self.assertEqual(len(lic.notices()), 1)

    def test_a_trial_key_says_it_is_a_trial(self):
        lic.set_key(make_key(seats=5, trial=True, expires=in_days(3)))
        self.assertIn("trial key ends on", lic.notices()[0])

    def test_more_active_users_than_seats_is_one_notice_and_nothing_is_switched_off(self):
        lic.set_key(make_key(seats=2))
        self.users(active=2, disabled=3)
        self.assertEqual(lic.notices(), [])            # disabled users do not count
        self.users(active=3)
        notes = lic.notices()
        self.assertEqual(len(notes), 1)
        self.assertIn("3 active users", notes[0])
        self.assertIn("2 seats", notes[0])
        self.assertIsNone(addons.gate("audit"))         # not enforced

    def test_no_users_store_no_seat_notice(self):
        lic.set_key(make_key(seats=1))
        self.assertIsNone(lic.active_users())
        self.assertEqual(lic.notices(), [])

    def test_admin_shows_seats_trial_and_notices(self):
        lic.set_key(make_key(seats=2, trial=True, expires=in_days(5)))
        self.users(active=4)
        page = admin.settings_page("", "tok").decode()
        self.assertIn("2 seats", page)
        self.assertIn("trial key", page)
        self.assertIn("4 active users", page)
        self.assertIn("ends on", page)
        status = admin._license_notes()
        self.assertIn("4 active users", status)

    def test_renewal_notice_on_the_settings_page(self):
        lic.set_key(make_key(seats=2, expires=in_days(7)))
        page = admin.settings_page("", "tok").decode()
        self.assertIn("set the new key from the renewal email", page)


class Layout(unittest.TestCase):
    """The code of a paid add-on is under addons/ (BSL 1.1); the core keeps none of it."""

    def test_each_newly_paid_addon_is_a_bsl_plugin_in_addons(self):
        for name in NEW_PAID:
            path = os.path.join(ROOT, "addons", name, "plugin.py")
            with open(path) as f:
                src = f.read()
            self.assertRegex(src, r"(?m)^BSL = True", name)
            self.assertRegex(src, rf'(?m)^NAME = "{name}"', name)

    def test_the_core_keeps_no_code_of_them(self):
        for gone in ("link_scip.py", "datadict.py", "metrics.py"):
            self.assertFalse(os.path.exists(os.path.join(BIN, gone)), gone)
        with open(os.path.join(BIN, "routes.py")) as f:
            self.assertNotIn("rustworkx", f.read())
        with open(os.path.join(BIN, "admin.py")) as f:
            self.assertNotIn("def audit_page", f.read())
        for f_ in ("ki-http", "ki_api.py", "ki_core.py", *sorted(f for f in os.listdir(BIN) if f.startswith("core_")), "usage.py",
                   "pg_usage.py", "warm.py", "ki"):
            with open(os.path.join(BIN, f_)) as f:
                src = f.read()
            for word in ('on("audit")', 'on("metrics")', 'on("datadict")', 'on("scip")', 'on("fast-routes")',
                         "import metrics", "import datadict", "bin/link_scip.py", "audit_page", "KI_FAST_ROUTES"):
                self.assertNotIn(word, src, f"{f_}: {word}")

    def test_the_shipped_addons_are_installed_without_a_link(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"KI_HOME": d}):
            got = plugins.installed()
        for name in NEW_PAID:
            self.assertEqual(got[name], os.path.join(ROOT, "addons", name))


class Gate(Base):
    def test_the_five_need_a_license_the_four_never(self):
        for name in NEW_PAID:
            why = addons.gate(name)
            self.assertIn(f"{name} needs a license", why or "", name)
        for name in FREE:
            self.assertIsNone(addons.gate(name), name)

    def test_on_without_a_license_is_off_and_says_why_once(self):
        os.environ["KI_ADDONS"] = ",".join(NEW_PAID + FREE)
        with mock.patch("sys.stderr") as err:
            for name in NEW_PAID:
                self.assertFalse(addons.on(name), name)
                self.assertFalse(addons.on(name), name)
            for name in FREE:
                self.assertTrue(addons.on(name), name)
        lines = "".join(c.args[0] for c in err.write.call_args_list).splitlines()
        self.assertEqual(len(lines), len(NEW_PAID))
        for name, line in zip(NEW_PAID, lines):
            self.assertIn(f"add-on {name} not loaded", line)
            self.assertIn("ki license personal", line)

    def test_personal_use_or_a_key_turns_them_on(self):
        os.environ["KI_ADDONS"] = ",".join(NEW_PAID)
        os.environ["KI_LICENSE_PERSONAL"] = "Ann"
        lic._forget()
        self.assertTrue(all(addons.on(n) for n in NEW_PAID))
        self.assertIn("by KI_LICENSE_PERSONAL", lic.describe())
        del os.environ["KI_LICENSE_PERSONAL"]
        lic.set_key(make_key("all", seats=3))
        self.assertTrue(all(addons.on(n) for n in NEW_PAID))

    def test_an_old_addons_json_keeps_working_with_a_personal_declaration(self):
        with open(os.path.join(self.tmp.name, "addons.json"), "w") as f:
            json.dump(["scip", "metrics", "audit", "datadict", "fast-routes"], f)
        addons._cache.clear()
        self.assertEqual(addons.enabled(), set(NEW_PAID))
        with mock.patch("sys.stderr"):
            self.assertFalse(addons.on("scip"))
        lic.set_personal("Ann")
        self.assertTrue(all(addons.on(n) for n in NEW_PAID))

    def test_switching_on_is_refused_without_a_license(self):
        p = subprocess.run([sys.executable, os.path.join(BIN, "addons.py"), "on", "metrics"],
                           env={**os.environ, "KI_HOME": self.tmp.name}, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("refused", p.stderr)

    def test_the_old_metrics_switch_is_the_addon(self):
        os.environ["KI_METRICS"] = "on"
        self.assertIn("metrics", addons.enabled())
        with mock.patch("sys.stderr"):
            self.assertIsNone(plugins.http_route("/metrics"))     # still needs the license


class Hooks(Base):
    def test_route_engine_only_when_licensed(self):
        os.environ["KI_ADDONS"] = "fast-routes"
        with mock.patch("sys.stderr"):
            self.assertEqual(plugins.route_engine(), "")
        lic.set_personal("Ann")
        plugins.forget_hooks()
        self.assertEqual(plugins.route_engine(), os.path.join(ROOT, "addons", "fast-routes", "rx_routes.py"))

    def test_metrics_route_only_when_licensed(self):
        os.environ["KI_ADDONS"] = "metrics"
        with mock.patch("sys.stderr"):
            self.assertIsNone(plugins.http_route("/metrics"))
        lic.set_personal("Ann")
        plugins.forget_hooks()
        mod = plugins.http_route("/metrics")
        self.assertIsNotNone(mod)
        status, headers, body = mod.http({"method": "GET", "path": "/metrics", "ip": "10.0.0.9", "headers": {},
                                          "usage": None, "oauth": None}, None)
        self.assertEqual(status, 401)
        self.assertIn("WWW-Authenticate", headers)

    def test_audit_events_go_to_the_plugin(self):
        from usage import Usage
        u = Usage(os.path.join(self.tmp.name, "logs", "u.json"))
        sys.path.insert(0, os.path.join(ROOT, "addons", "audit"))
        import audit
        os.environ["KI_ADDONS"] = "audit"
        with mock.patch("sys.stderr"):
            u.event("ann", "sign-in")
        self.assertEqual(audit.events(u), [])            # no license: nothing kept
        lic.set_personal("Ann")
        plugins.forget_hooks()
        u.event("ann", "sign-in", "x")
        self.assertEqual([(a, d) for _, _, a, d in audit.events(u)], [("sign-in", "x")])

    def test_the_audit_tab_follows_usage(self):
        os.environ["KI_ADDONS"] = "audit"
        lic.set_personal("Ann")
        nav = admin.page("t", "", "", "", "tok").decode()
        self.assertLess(nav.index(">Usage<"), nav.index(">Audit<"))
        self.assertLess(nav.index(">Audit<"), nav.index(">Clients<"))
        os.environ["KI_ADDONS"] = "none"
        plugins.forget_hooks()
        self.assertNotIn(">Audit<", admin.page("t", "", "", "", "tok").decode())

    def test_datadict_instructions_only_when_licensed(self):
        import ki_core
        os.environ["KI_ADDONS"] = "datadict"
        with mock.patch("sys.stderr"):
            self.assertNotIn("data dictionary", ki_core.instructions())
        lic.set_personal("Ann")
        plugins.forget_hooks()
        self.assertIn("data dictionary block", ki_core.instructions())


class Texts(unittest.TestCase):
    """The prices and the model in the texts people read."""

    def read(self, rel: str) -> str:
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            return f.read()

    def test_no_old_prices_left(self):
        for rel in ("README.md", "docs/licenses.md", "docs/terms.md", "addons/README.md",
                    "docs/.vitepress/theme/AtlasPricing.vue"):
            text = self.read(rel)
            self.assertNotIn("EUR 20", text, rel)
            self.assertNotIn("EUR 50", text, rel)
            self.assertNotIn("does not renew by itself", text, rel)

    def test_the_seat_price_is_named(self):
        for rel in ("docs/licenses.md", "docs/terms.md", "README.md"):
            self.assertIn("EUR 15", self.read(rel), rel)
            self.assertIn("EUR 150", self.read(rel), rel)
            self.assertNotIn("EUR 180", self.read(rel), rel)
        vue = self.read("docs/.vitepress/theme/AtlasPricing.vue")
        for word in ("Core", "Personal", "Enterprise", "15", "150", "per seat", "30-day"):
            self.assertIn(word, vue)

    def test_the_seller_is_the_company(self):
        for rel in ("docs/terms.md", "addons/LICENSE"):
            self.assertIn("SIA Mariman", self.read(rel), rel)
        self.assertNotIn("an individual in Latvia", self.read("docs/terms.md"))


if __name__ == "__main__":
    unittest.main()
