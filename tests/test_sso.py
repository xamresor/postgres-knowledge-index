"""Corporate single sign-on of the users plugin (contrib/users/sso.py, scim.py; docs/sso.md): the ID token
check (RS256 and ES256 with a key made in the test), discovery, the group map, both browser sign-ins through
a fake identity provider, the password switch, and SCIM provisioning."""
from __future__ import annotations

import base64
import hashlib
import html
import http.cookiejar
import http.server
import importlib.util
import json
import os
import re
import secrets
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

from _kitest import BIN  # noqa: F401

import ki_core
import plugins
from test_oauth import ki_http

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("ki_plugin_users_sso", os.path.join(ROOT, "contrib", "users", "plugin.py"))
users = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(users)
sso = users._sibling("sso")
scim = users._sibling("scim")


# ---------------------------------------------------------------------------------- keys made in the test
def _probable_prime(bits: int) -> int:
    small = [p for p in range(3, 2000, 2) if all(p % q for q in range(3, int(p ** 0.5) + 1, 2))]
    while True:
        n = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        if any(n % p == 0 for p in small):
            continue
        d, r = n - 1, 0
        while d % 2 == 0:
            d, r = d // 2, r + 1
        for _ in range(24):
            x = pow(secrets.randbelow(n - 3) + 2, d, n)
            if x in (1, n - 1):
                continue
            for _ in range(r - 1):
                x = pow(x, 2, n)
                if x == n - 1:
                    break
            else:
                break
        else:
            return n


class RsaKey:
    """A 2048-bit RSA key made with the standard library only: enough to sign RS256 test tokens."""

    def __init__(self, kid: str):
        e = 65537
        while True:
            p, q = _probable_prime(1024), _probable_prime(1024)
            phi = (p - 1) * (q - 1)
            if p != q and phi % e and (p * q).bit_length() == 2048:
                break
        self.n, self.e, self.d, self.kid = p * q, e, pow(e, -1, phi), kid

    def jwk(self) -> dict:
        k = (self.n.bit_length() + 7) // 8
        return {"kty": "RSA", "kid": self.kid, "use": "sig", "alg": "RS256",
                "n": sso.b64e(self.n.to_bytes(k, "big")), "e": sso.b64e(self.e.to_bytes(3, "big"))}

    def sign(self, data: bytes) -> bytes:
        k = (self.n.bit_length() + 7) // 8
        t = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(data).digest()
        em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
        return pow(int.from_bytes(em, "big"), self.d, self.n).to_bytes(k, "big")


class EcKey:
    def __init__(self, kid: str):
        self.d = secrets.randbelow(sso.P256_N - 1) + 1
        self.x, self.y = sso.p256_mul(self.d, sso.P256_G)
        self.kid = kid

    def jwk(self) -> dict:
        return {"kty": "EC", "crv": "P-256", "kid": self.kid, "x": sso.b64e(self.x.to_bytes(32, "big")),
                "y": sso.b64e(self.y.to_bytes(32, "big"))}

    def sign(self, data: bytes) -> bytes:
        z = int.from_bytes(hashlib.sha256(data).digest(), "big")
        while True:
            k = secrets.randbelow(sso.P256_N - 1) + 1
            r = sso.p256_mul(k, sso.P256_G)[0] % sso.P256_N
            s = pow(k, -1, sso.P256_N) * (z + r * self.d) % sso.P256_N
            if r and s:
                return r.to_bytes(32, "big") + s.to_bytes(32, "big")


_RSA: list = []


def rsa_key() -> RsaKey:
    if not _RSA:
        _RSA.append(RsaKey("k1"))
    return _RSA[0]


def make_token(key, claims: dict, alg: str = "RS256", kid: str | None = "default") -> str:
    header = {"alg": alg, "typ": "JWT", "kid": key.kid if kid == "default" else kid}
    if kid is None:
        header.pop("kid")
    signing = f"{sso.b64e(json.dumps(header).encode())}.{sso.b64e(json.dumps(claims).encode())}"
    return f"{signing}.{sso.b64e(key.sign(signing.encode()))}"


ISS, AUD = "https://idp.example.com", "ki-client"


def claims(**over) -> dict:
    now = time.time()
    base = {"iss": ISS, "aud": AUD, "sub": "u-1", "email": "ann@corp.example", "nonce": "n1",
            "iat": int(now), "exp": int(now) + 300}
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


# ---------------------------------------------------------------------------------- the ID token check
class IdTokenTest(unittest.TestCase):
    def setUp(self):
        self.key = rsa_key()
        self.jwks = {"keys": [self.key.jwk()]}

    def verify(self, token, nonce="n1", jwks=None):
        return sso.verify_id_token(token, jwks or self.jwks, issuer=ISS, audience=AUD, nonce=nonce, now=time.time())

    def test_a_signed_rs256_token_is_accepted(self):
        got = self.verify(make_token(self.key, claims()))
        self.assertEqual((got["sub"], got["email"]), ("u-1", "ann@corp.example"))

    def test_a_signed_es256_token_is_accepted_and_a_forged_one_not(self):
        ec = EcKey("e1")
        jwks = {"keys": [ec.jwk()]}
        self.assertEqual(self.verify(make_token(ec, claims(), "ES256"), jwks=jwks)["sub"], "u-1")
        other = EcKey("e1")   # same kid, another key
        with self.assertRaisesRegex(sso.SSOError, "signature"):
            self.verify(make_token(other, claims(), "ES256"), jwks=jwks)

    def test_a_tampered_token_is_refused(self):
        token = make_token(self.key, claims())
        h, p, s = token.split(".")
        forged = sso.b64e(json.dumps(claims(email="boss@corp.example")).encode())
        with self.assertRaisesRegex(sso.SSOError, "signature"):
            self.verify(f"{h}.{forged}.{s}")
        sig = bytearray(sso.b64d(s))
        sig[-1] ^= 1
        with self.assertRaisesRegex(sso.SSOError, "signature"):
            self.verify(f"{h}.{p}.{sso.b64e(bytes(sig))}")

    def test_expired_wrong_audience_wrong_issuer_and_wrong_nonce_are_refused(self):
        cases = {"expired": claims(exp=int(time.time()) - 600),
                 "another application": claims(aud="someone-else"),
                 "another issuer": claims(iss="https://evil.example.com"),
                 "another sign-in": claims(nonce="n2"),
                 "not valid yet": claims(nbf=int(time.time()) + 600)}
        for why, c in cases.items():
            with self.subTest(why), self.assertRaisesRegex(sso.SSOError, why):
                self.verify(make_token(self.key, c))
        # several audiences: azp must name this client
        with self.assertRaisesRegex(sso.SSOError, "another application"):
            self.verify(make_token(self.key, claims(aud=[AUD, "other"])))
        self.assertEqual(self.verify(make_token(self.key, claims(aud=[AUD, "other"], azp=AUD)))["sub"], "u-1")

    def test_none_and_hmac_are_refused(self):
        body = sso.b64e(json.dumps(claims()).encode())
        for alg in ("none", "HS256"):
            head = sso.b64e(json.dumps({"alg": alg, "kid": "k1"}).encode())
            with self.subTest(alg), self.assertRaisesRegex(sso.SSOError, "does not accept"):
                self.verify(f"{head}.{body}.")

    def test_an_unknown_key_id_fetches_the_keys_again_once(self):
        new = EcKey("rotated")
        fetched = []
        keys = {"keys": [self.key.jwk()]}

        def fetch(url, data=None, headers=None):
            fetched.append(url)
            if url.endswith("/.well-known/openid-configuration"):
                return 200, json.dumps({"issuer": ISS, "authorization_endpoint": ISS + "/auth",
                                        "token_endpoint": ISS + "/token", "jwks_uri": ISS + "/keys"}).encode()
            return 200, json.dumps(keys).encode()

        prov = sso.Provider({"issuer": ISS, "client_id": AUD}, fetch=fetch)
        self.assertEqual(prov.verify(make_token(self.key, claims()), "n1")["sub"], "u-1")
        keys["keys"].append(new.jwk())          # the provider rotates its keys
        self.assertEqual(prov.verify(make_token(new, claims(), "ES256"), "n1")["sub"], "u-1")
        self.assertEqual(sum(u.endswith("/keys") for u in fetched), 2)
        with self.assertRaises(sso.KeyMissing):  # a kid nobody has: no endless fetching
            prov.verify(make_token(EcKey("ghost"), claims(), "ES256"), "n1")
        self.assertEqual(sum(u.endswith("/keys") for u in fetched), 2)

    def test_a_weak_rsa_key_is_refused(self):
        weak = {"kty": "RSA", "kid": "k1", "n": sso.b64e((2 ** 1023 + 1).to_bytes(128, "big")), "e": "AQAB"}
        with self.assertRaisesRegex(sso.SSOError, "too weak"):
            self.verify(make_token(self.key, claims()), jwks={"keys": [weak]})


# ---------------------------------------------------------------------------------- discovery and settings
class DiscoveryTest(unittest.TestCase):
    def provider(self, doc):
        return sso.Provider({"issuer": ISS, "client_id": AUD},
                            fetch=lambda url, data=None, headers=None: (200, json.dumps(doc).encode()))

    def test_metadata_comes_from_the_well_known_address_and_must_name_the_issuer(self):
        seen = []

        def fetch(url, data=None, headers=None):
            seen.append(url)
            return 200, json.dumps({"issuer": ISS, "authorization_endpoint": ISS + "/auth",
                                    "token_endpoint": ISS + "/token", "jwks_uri": ISS + "/keys"}).encode()

        prov = sso.Provider({"issuer": ISS, "client_id": AUD}, fetch=fetch)
        self.assertEqual(prov.metadata()["token_endpoint"], ISS + "/token")
        prov.metadata()
        self.assertEqual(seen, [ISS + "/.well-known/openid-configuration"])   # cached
        with self.assertRaisesRegex(sso.SSOError, "another issuer"):
            self.provider({"issuer": "https://evil.example.com", "authorization_endpoint": ISS + "/a",
                           "token_endpoint": ISS + "/t", "jwks_uri": ISS + "/k"}).metadata()
        with self.assertRaisesRegex(sso.SSOError, "not https"):
            self.provider({"issuer": ISS, "authorization_endpoint": ISS + "/a",
                           "token_endpoint": "http://idp.example.com/t", "jwks_uri": ISS + "/k"}).metadata()

    def test_settings_need_the_client_and_the_public_address(self):
        self.assertIsNone(sso.config({}))
        with self.assertRaisesRegex(sso.ConfigError, "CLIENT_ID"):
            sso.config({"KI_SSO_ISSUER": ISS})
        with self.assertRaisesRegex(sso.ConfigError, "KI_PUBLIC_URL"):
            sso.config({"KI_SSO_ISSUER": ISS, "KI_SSO_CLIENT_ID": AUD})
        with self.assertRaisesRegex(sso.ConfigError, "https"):
            sso.config({"KI_SSO_ISSUER": "http://idp.example.com", "KI_SSO_CLIENT_ID": AUD,
                        "KI_PUBLIC_URL": "https://ki.example.com"})
        cfg = sso.config({"KI_SSO_ISSUER": ISS + "/", "KI_SSO_CLIENT_ID": AUD, "KI_PUBLIC_URL": "https://ki.example.com/ki/",
                          "KI_SSO_EMAIL_DOMAINS": "Corp.example, @other.example"})
        self.assertEqual(cfg["redirect_uri"], "https://ki.example.com/ki/sso/callback")
        self.assertEqual(cfg["domains"], {"corp.example", "other.example"})
        self.assertEqual(cfg["label"], "idp.example.com")

    def test_the_state_works_once_and_only_in_the_browser_that_started(self):
        prov = self.provider({"issuer": ISS, "authorization_endpoint": ISS + "/auth?x=1",
                              "token_endpoint": ISS + "/t", "jwks_uri": ISS + "/k"})
        prov.cfg.update(redirect_uri="https://ki.example.com/sso/callback", scopes="openid email")
        url, browser = prov.start("page")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.assertEqual((q["response_type"], q["code_challenge_method"], q["x"]), ("code", "S256", "1"))
        self.assertEqual(q["redirect_uri"], "https://ki.example.com/sso/callback")
        with self.assertRaisesRegex(sso.SSOError, "another browser"):
            prov.take_state(q["state"], "not-the-cookie")
        with self.assertRaisesRegex(sso.SSOError, "unknown"):   # the failed try used it up
            prov.take_state(q["state"], browser)
        url, browser = prov.start("page")
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
        entry = prov.take_state(state, browser)
        self.assertEqual(base64.urlsafe_b64encode(hashlib.sha256(entry["verifier"].encode()).digest()).rstrip(b"=").decode(),
                         dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["code_challenge"])


# ---------------------------------------------------------------------------------- the group map
class GroupMapTest(unittest.TestCase):
    def test_inline_map_and_rights_add_up(self):
        m = sso.parse_group_map("ki-admins=*:admin; KI-Dev=api,web\ncontractors=api:no-source")
        self.assertEqual(sso.rights_for(["ki-dev"], m), {"projects": ["api", "web"], "admin": False, "source": True})
        self.assertEqual(sso.rights_for(["contractors"], m), {"projects": ["api"], "admin": False, "source": False})
        self.assertEqual(sso.rights_for(["contractors", "ki-dev"], m)["source"], False)  # one no-source group closes it
        self.assertEqual(sso.rights_for(["ki-dev", "ki-admins"], m), {"projects": "*", "admin": True, "source": True})
        self.assertIsNone(sso.rights_for(["sales"], m))
        with self.assertRaises(sso.ConfigError):
            sso.parse_group_map("x=api:root")

    def test_the_star_group_does_not_give_source_back_to_a_no_source_group(self):
        m = sso.parse_group_map("ki-dev=api,web; contractors=api:no-source; *=docs")
        self.assertEqual(sso.rights_for(["contractors"], m), {"projects": ["api", "docs"], "admin": False, "source": False})
        self.assertEqual(sso.rights_for(["ki-dev"], m)["source"], True)

    def test_the_star_group_is_everybody_and_the_toml_file_works(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write('[groups."*"]\nprojects = ["docs"]\n[groups."Platform Team"]\nprojects = "*"\nadmin = true\n')
        self.addCleanup(os.unlink, f.name)
        m = sso.group_map({"KI_SSO_GROUPS_FILE": f.name})
        self.assertEqual(sso.rights_for([], m), {"projects": ["docs"], "admin": False, "source": True})
        self.assertEqual(sso.rights_for(["platform team"], m)["admin"], True)

    def test_a_dotted_claim_path(self):
        self.assertEqual(sso.claim_path({"realm_access": {"roles": ["a"]}}, "realm_access.roles"), ["a"])
        self.assertIsNone(sso.claim_path({"groups": "x"}, "groups.inner"))


class StoreSsoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = users.Store(os.path.join(tmp.name, "users.json"))
        self.map = sso.parse_group_map("ki-admins=*:admin; ki-dev=api")

    def sign_in(self, groups, sub="u-1", name="ann@corp.example"):
        return self.store.sso_sign_in(name, sub, ISS, groups, sso.rights_for(groups, self.map), True,
                                      email_trusted=True)

    def test_first_sign_in_makes_the_user_and_each_sign_in_refreshes_the_rights(self):
        token = self.sign_in(["ki-dev"])
        self.assertEqual(self.store.permissions(token, ["api", "web"]),
                         (200, {"user": {"name": "ann@corp.example"}, "projects": ["api"]}))
        self.assertFalse(self.store.admin_by_key(token))
        token = self.sign_in(["ki-dev", "ki-admins"])
        self.assertTrue(self.store.admin_by_key(token))
        self.assertEqual(self.store.permissions(token, ["api", "web"])[1]["projects"], "*")
        with self.assertRaisesRegex(users.UserError, "no group"):   # left every KI group: every right goes
            self.sign_in(["sales"])
        self.assertEqual(self.store.permissions(token, ["api"])[0], 403)

    def test_another_subject_with_the_same_mail_is_refused(self):
        self.sign_in(["ki-dev"])
        with self.assertRaisesRegex(users.UserError, "another identity"):
            self.sign_in(["ki-dev"], sub="u-2")

    def test_without_a_map_only_known_users_get_in_and_keep_their_rights(self):
        with self.assertRaisesRegex(users.UserError, "Ask an admin"):
            self.store.sso_sign_in("bob@corp.example", "b", ISS, ["x"], None, False, email_trusted=True)
        self.store.add("bob@corp.example", ["web"], key=False)
        token = self.store.sso_sign_in("bob@corp.example", "b", ISS, ["x"], None, False, email_trusted=True)
        self.assertEqual(self.store.permissions(token, ["api", "web"])[1]["projects"], ["web"])

    def test_password_sign_in_can_be_off_while_keys_still_work(self):
        key = self.store.add("boss", "*", admin=True)
        self.store.set_password("boss", "a long password here")
        with self.assertRaisesRegex(users.UserError, "Password sign-in is off"):
            self.store.login("boss", "a long password here", passwords=False)
        self.assertEqual(self.store.login("boss", key, passwords=False), key)


# ---------------------------------------------------------------------------------- a fake identity provider
class FakeIdP:
    def __init__(self):
        self.key = rsa_key()
        self.groups = ["ki-dev"]
        self.email = "ann@corp.example"
        self.verified = True          # None: the token has no email_verified claim (Entra)
        self.codes: dict[str, dict] = {}
        idp = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, status, doc):
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path, _, qs = self.path.partition("?")
                if path == "/.well-known/openid-configuration":
                    self._json(200, {"issuer": idp.base, "authorization_endpoint": idp.base + "/authorize",
                                     "token_endpoint": idp.base + "/token", "jwks_uri": idp.base + "/jwks"})
                elif path == "/jwks":
                    self._json(200, {"keys": [idp.key.jwk()]})
                elif path == "/authorize":
                    q = dict(urllib.parse.parse_qsl(qs))
                    code = secrets.token_urlsafe(16)
                    idp.codes[code] = q
                    self.send_response(302)
                    self.send_header("Location", q["redirect_uri"] + "?" + urllib.parse.urlencode(
                        {"code": code, "state": q["state"]}))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self._json(404, {})

            def do_POST(self):
                form = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
                q = idp.codes.pop(form.get("code", ""), None)
                basic = base64.b64decode(self.headers.get("Authorization", "Basic ")[6:]).decode()
                verifier_ok = q and sso.b64e(hashlib.sha256(form.get("code_verifier", "").encode()).digest()) == q["code_challenge"]
                if not q or not verifier_ok or basic != f"{AUD}:s3cret" or form.get("redirect_uri") != q["redirect_uri"]:
                    self._json(400, {"error": "invalid_grant"})
                    return
                now = int(time.time())
                body = {"iss": idp.base, "aud": AUD, "sub": "sub-" + idp.email, "email": idp.email,
                        "email_verified": idp.verified, "groups": idp.groups, "nonce": q["nonce"], "iat": now,
                        "exp": now + 300}
                token = make_token(idp.key, {k: v for k, v in body.items() if v is not None})
                self._json(200, {"id_token": token, "access_token": "x", "token_type": "Bearer"})

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


SCIM_TOKEN = "scim-" + "x" * 40


class HttpSsoTest(unittest.TestCase):
    """ki-http with the users plugin, the fake provider and SCIM: the whole way through the browser."""

    @classmethod
    def setUpClass(cls):
        cls.idp = FakeIdP()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.env = {"KI_ADDONS": "none", "KI_SSO_ISSUER": cls.idp.base, "KI_SSO_CLIENT_ID": AUD,
                   "KI_SSO_CLIENT_SECRET": "s3cret", "KI_SSO_LABEL": "Test IdP",
                   "KI_SSO_GROUPS": "ki-admins=*:admin; ki-dev=api", "KI_SSO_EMAIL_DOMAINS": "corp.example",
                   "KI_PUBLIC_URL": "http://127.0.0.1:1"}
        cls.patches = [mock.patch.object(ki_core, "KI", cls.tmp.name),
                       mock.patch.object(ki_core, "GRAPH", os.path.join(cls.tmp.name, "graph.json")),
                       mock.patch.object(ki_core, "PROJECTS", {"api": [], "web": []}),
                       mock.patch.object(ki_core, "warm_qmd", lambda: None),
                       mock.patch.dict(os.environ, cls.env),
                       mock.patch.object(plugins, "access", lambda enabled: users),
                       mock.patch.object(users, "STORE", users.Store(os.path.join(cls.tmp.name, "users.json"))),
                       mock.patch.object(users, "mail_config", lambda core=None: {})]
        for p in cls.patches:
            p.start()
        cls.store = users.STORE
        cls.boss = cls.store.add("boss", "*", admin=True)
        auth = ki_http.Authenticator(url="http://127.0.0.1:1/unset", ttl=60)
        env = {"KI_LOGIN_URL": "http://127.0.0.1:1/unset"}
        cls.srv = ki_http.make_server("127.0.0.1", 0, auth, None, oauth_env=env, admins=set())
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        auth.url = f"{cls.base}/local/permissions"
        env["KI_LOGIN_URL"] = f"{cls.base}/local/login"
        os.environ["KI_PUBLIC_URL"] = cls.base
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.idp.close()
        for p in cls.patches:
            p.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.srv.RequestHandlerClass.login_limit = ki_http.admin.login_throttle()
        self.srv.RequestHandlerClass.authorize_limit = ki_http.admin.Throttle(1000, 0, 300)
        self.idp.groups, self.idp.email, self.idp.verified = ["ki-dev"], "ann@corp.example", True

    def client(self):
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), NoRedirect)

    def req(self, opener, method, url, form=None, headers=None, body=None):
        data = urllib.parse.urlencode(form).encode() if form is not None else body
        r = urllib.request.Request(url if url.startswith("http") else self.base + url, data=data, method=method,
                                   headers=headers or {})
        if form is not None:
            r.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with opener.open(r, timeout=20) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode()

    def through_idp(self, c, start: str):
        """Follow /sso/start -> the provider -> /sso/callback with the browser `c`. -> the callback's answer."""
        status, headers, _ = self.req(c, "GET", start)
        self.assertEqual(status, 302, headers)
        self.assertTrue(headers["Location"].startswith(self.idp.base + "/authorize?"))
        self.assertIn("ki_sso=", headers.get("Set-Cookie", ""))
        status, headers, _ = self.req(self.client(), "GET", headers["Location"])   # the provider: another site
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].startswith(self.base + "/sso/callback?"))
        return self.req(c, "GET", headers["Location"])

    # --- the admin pages
    def test_admin_sign_in_page_has_the_button_and_an_admin_group_gets_in(self):
        c = self.client()
        _, _, page = self.req(c, "GET", "/admin/login")
        self.assertIn("Sign in with Test IdP", page)
        self.assertIn('name="password"', page)                     # password sign-in stays on by default
        self.idp.groups, self.idp.email = ["ki-admins"], "chief@corp.example"
        status, headers, page = self.through_idp(c, "/sso/start?for=page")
        self.assertEqual(status, 200, page)
        self.assertIn('http-equiv="refresh"', page)                # a same-site step: the Strict cookie goes
        status, _, page = self.req(c, "GET", "/admin")
        self.assertEqual(status, 200, page)
        self.assertIn("Sign out", page)
        rec = self.store.all()["chief@corp.example"]
        self.assertEqual((rec["projects"], rec["admin"], rec["sso"]["groups"]), ("*", True, ["ki-admins"]))

    def test_a_member_group_reaches_my_tokens_and_a_stranger_domain_is_refused(self):
        c = self.client()
        status, _, page = self.through_idp(c, "/sso/start?for=page")
        self.assertEqual(status, 200, page)
        status, headers, _ = self.req(c, "GET", "/admin")
        self.assertEqual((status, headers.get("Location")), (302, f"{self.base}/admin/me"))
        self.idp.email = "eve@evil.example"
        status, _, page = self.through_idp(self.client(), "/sso/start?for=page")
        self.assertIn("domain may not sign in", page)
        self.assertNotIn("eve@evil.example", self.store.all())

    def test_a_callback_without_the_browser_cookie_is_refused(self):
        c = self.client()
        _, headers, _ = self.req(c, "GET", "/sso/start?for=page")
        _, headers, _ = self.req(self.client(), "GET", headers["Location"])
        status, _, page = self.req(self.client(), "GET", headers["Location"])   # another browser
        self.assertIn("another browser", page)
        _, _, page = self.req(c, "GET", headers["Location"])                     # the state is spent
        self.assertIn("unknown or took too long", page)

    def test_password_sign_in_off_hides_the_form_but_a_key_works(self):
        with mock.patch.dict(os.environ, {"KI_SSO_ONLY": "on"}):
            c = self.client()
            _, _, page = self.req(c, "GET", "/admin/login")
            self.assertIn("Sign in with a key", page)
            self.assertNotIn("Forgot the password", page)
            self.store.set_password("boss", "a long password here")
            _, _, page = self.req(c, "POST", "/admin/login", {"username": "boss", "password": "a long password here"})
            self.assertIn("Password sign-in is off", page)
            status, headers, _ = self.req(c, "POST", "/admin/login", {"username": "boss", "password": self.boss})
            self.assertEqual((status, headers["Location"]), (302, f"{self.base}/admin"))

    # --- the browser sign-in of an agent
    def test_an_agent_signs_in_through_the_provider_and_calls_mcp(self):
        c = self.client()
        status, _, text = self.req(c, "POST", "/register", body=json.dumps(
            {"redirect_uris": ["http://127.0.0.1:33418/callback"], "client_name": "agent"}).encode(),
            headers={"Content-Type": "application/json"})
        client = json.loads(text)
        verifier = secrets.token_urlsafe(32)
        challenge = sso.b64e(hashlib.sha256(verifier.encode()).digest())
        q = urllib.parse.urlencode({"response_type": "code", "client_id": client["client_id"],
                                    "redirect_uri": client["redirect_uris"][0], "state": "s1",
                                    "code_challenge": challenge, "code_challenge_method": "S256"})
        _, _, page = self.req(c, "GET", f"/authorize?{q}")
        href = html.unescape(re.search(r'<a class="sso" href="([^"]+)">Sign in with Test IdP', page).group(1))
        status, headers, page = self.through_idp(c, href)
        self.assertEqual(status, 302, page)
        back = urllib.parse.urlsplit(headers["Location"])
        self.assertEqual(f"{back.scheme}://{back.netloc}{back.path}", "http://127.0.0.1:33418/callback")
        got = dict(urllib.parse.parse_qsl(back.query))
        self.assertEqual(got["state"], "s1")
        status, _, text = self.req(c, "POST", "/token", {"grant_type": "authorization_code", "code": got["code"],
                                                         "code_verifier": verifier, "client_id": client["client_id"],
                                                         "redirect_uri": client["redirect_uris"][0]})
        self.assertEqual(status, 200, text)
        access = json.loads(text)["access_token"]
        status, _, _ = self.req(c, "POST", "/mcp", body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode(),
                                headers={"Content-Type": "application/json", "Authorization": f"Bearer {access}"})
        self.assertEqual(status, 200)

    # --- SCIM
    def scim(self, method, path, doc=None, token=SCIM_TOKEN):
        headers = {"Content-Type": "application/scim+json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        status, _, text = self.req(self.client(), method, "/scim/v2" + path, headers=headers,
                                   body=json.dumps(doc).encode() if doc is not None else None)
        return status, json.loads(text) if text else None

    def test_scim_is_off_without_a_token_and_needs_the_token(self):
        self.assertEqual(self.scim("GET", "/Users")[0], 404)
        with mock.patch.dict(os.environ, {"KI_SCIM_TOKEN": SCIM_TOKEN}):
            self.assertEqual(self.scim("GET", "/Users", token="wrong")[0], 401)
            self.assertEqual(self.scim("GET", "/Users", token=None)[0], 401)
        with mock.patch.dict(os.environ, {"KI_SCIM_TOKEN": "short"}):
            self.assertEqual(self.scim("GET", "/Users")[0], 404)

    def test_scim_create_group_push_and_deactivate_ends_tokens_and_sessions(self):
        with mock.patch.dict(os.environ, {"KI_SCIM_TOKEN": SCIM_TOKEN}):
            status, user = self.scim("POST", "/Users", {"schemas": [scim.USER_SCHEMA], "userName": "Dev@corp.example",
                                                        "externalId": "00u1", "active": True})
            self.assertEqual(status, 201, user)
            self.assertEqual(user["userName"], "dev@corp.example")
            self.assertEqual(self.scim("POST", "/Users", {"userName": "dev@corp.example"})[0], 409)
            self.assertEqual(self.scim("POST", "/Users", {"userName": "x@evil.example"})[0], 400)
            status, found = self.scim("GET", '/Users?filter=' + urllib.parse.quote('userName eq "dev@corp.example"'))
            self.assertEqual((status, found["totalResults"], found["Resources"][0]["id"]), (200, 1, user["id"]))
            # Okta pushes a group with the member: the group map gives the rights at once
            status, group = self.scim("POST", "/Groups", {"displayName": "ki-dev", "members": [{"value": user["id"]}]})
            self.assertEqual(status, 201, group)
            self.assertEqual(self.store.all()["dev@corp.example"]["projects"], ["api"])
            # Entra style: add to the admin group with a capitalised op
            _, admins = self.scim("POST", "/Groups", {"displayName": "ki-admins"})
            status, _ = self.scim("PATCH", f"/Groups/{admins['id']}", {"schemas": [scim.PATCH_SCHEMA], "Operations": [
                {"op": "Add", "path": "members", "value": [{"value": user["id"]}]}]})
            self.assertEqual(status, 200)
            self.assertTrue(self.store.all()["dev@corp.example"]["admin"])
            status, _ = self.scim("PATCH", f"/Groups/{admins['id']}", {"Operations": [
                {"op": "remove", "path": f'members[value eq "{user["id"]}"]'}]})
            self.assertFalse(self.store.all()["dev@corp.example"]["admin"])
            # a sign-in through the provider now takes the SCIM groups, not the token's
            self.idp.email, self.idp.groups = "dev@corp.example", ["ki-admins"]
            c = self.client()
            status, _, page = self.through_idp(c, "/sso/start?for=page")
            self.assertEqual(status, 200, page)
            self.assertEqual(self.req(c, "GET", "/admin")[1].get("Location"), f"{self.base}/admin/me")
            key = self.store.issue("dev@corp.example", "laptop")
            self.assertEqual(self.req(self.client(), "POST", "/mcp", body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                                      headers={"Authorization": f"Bearer {key}",
                                               "Content-Type": "application/json"})[0], 200)
            # deactivated: every token and the open page session end at once
            status, doc = self.scim("PATCH", f"/Users/{user['id']}", {"Operations": [
                {"op": "replace", "path": "active", "value": "False"}]})
            self.assertEqual((status, doc["active"]), (200, False))
            self.assertEqual(self.store.all()["dev@corp.example"]["tokens"], {})
            self.assertEqual(self.req(self.client(), "POST", "/mcp", body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                                      headers={"Authorization": f"Bearer {key}",
                                               "Content-Type": "application/json"})[0], 401)
            status, headers, _ = self.req(c, "GET", "/admin/me")
            self.assertEqual((status, headers.get("Location")), (302, f"{self.base}/admin/login"))
            _, _, page = self.through_idp(self.client(), "/sso/start?for=page")
            self.assertIn("disabled", page)
            # Okta reactivates with PUT; a delete removes the user and the membership
            status, doc = self.scim("PUT", f"/Users/{user['id']}", {"userName": "dev@corp.example", "active": True})
            self.assertEqual((status, doc["active"]), (200, True))
            self.assertEqual(self.scim("DELETE", f"/Users/{user['id']}")[0], 204)
            self.assertNotIn("dev@corp.example", self.store.all())
            self.assertEqual(self.scim("GET", f"/Groups/{group['id']}")[1]["members"], [])
            self.assertEqual(self.scim("GET", f"/Users/{user['id']}")[0], 404)
            self.assertEqual(self.scim("DELETE", f"/Groups/{group['id']}")[0], 204)
            self.assertEqual(self.scim("GET", "/ServiceProviderConfig")[1]["patch"]["supported"], True)

    # --- review fixes (2026-12-04)
    def test_an_unverified_mail_does_not_take_over_an_existing_account(self):
        self.store.add("old-admin@corp.example", "*", admin=True, key=False)
        self.idp.email, self.idp.verified, self.idp.groups = "old-admin@corp.example", None, ["ki-admins"]
        status, _, page = self.through_idp(self.client(), "/sso/start?for=page")
        self.assertIn("did not confirm", page)
        rec = self.store.all()["old-admin@corp.example"]
        self.assertNotIn("sso", rec)
        self.assertEqual((rec["projects"], rec["admin"]), ("*", True))
        with mock.patch.dict(os.environ, {"KI_SSO_TRUST_EMAIL": "on"}):    # Entra: the admin trusts the claim
            status, _, page = self.through_idp(self.client(), "/sso/start?for=page")
        self.assertEqual(status, 200, page)
        self.assertEqual(self.store.all()["old-admin@corp.example"]["sso"]["sub"], "sub-old-admin@corp.example")

    def test_a_new_account_from_the_group_map_needs_a_trusted_mail(self):
        # The e-mail becomes the user name, and the git host grants go by it: an address the provider does not
        # vouch for must not make an account (round 3, B1).
        self.idp.email, self.idp.verified = "fresh@corp.example", None
        status, _, page = self.through_idp(self.client(), "/sso/start?for=page")
        self.assertIn("KI_SSO_TRUST_EMAIL", page)
        self.assertNotIn("fresh@corp.example", self.store.all())
        with mock.patch.dict(os.environ, {"KI_SSO_TRUST_EMAIL": "on"}):
            status, _, page = self.through_idp(self.client(), "/sso/start?for=page")
        self.assertEqual(status, 200, page)
        self.assertEqual(self.store.all()["fresh@corp.example"]["projects"], ["api"])

    def test_an_sso_denial_ends_the_cached_grant_of_a_token(self):
        # round 3, B4: the sign-in changes the rights, so the verdicts ki-http cached for the tokens go too
        self.idp.email = "cache@corp.example"
        status, _, page = self.through_idp(self.client(), "/sso/start?for=page")
        self.assertEqual(status, 200, page)
        key = self.store.issue("cache@corp.example", "laptop")

        def ping():
            return self.req(self.client(), "POST", "/mcp", body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})[0]

        self.assertEqual(ping(), 200)
        self.idp.groups = ["sales"]
        _, _, page = self.through_idp(self.client(), "/sso/start?for=page")
        self.assertIn("no group", page)
        self.assertEqual(ping(), 403)

    def test_a_provider_error_with_an_unknown_state_is_not_echoed(self):
        q = urllib.parse.urlencode({"error": "access_denied", "error_description": "forged\nline", "state": "nope"})
        status, _, page = self.req(self.client(), "GET", f"/sso/callback?{q}")
        self.assertIn("unknown or took too long", page)
        self.assertNotIn("forged", page)

    def test_scim_created_resources_carry_a_location_and_schemas_are_listed(self):
        with mock.patch.dict(os.environ, {"KI_SCIM_TOKEN": SCIM_TOKEN}):
            headers = {"Content-Type": "application/scim+json", "Authorization": f"Bearer {SCIM_TOKEN}"}
            status, got, text = self.req(self.client(), "POST", "/scim/v2/Users", headers=headers,
                                         body=json.dumps({"userName": "loc@corp.example"}).encode())
            self.assertEqual(status, 201, text)
            self.assertEqual(got.get("Location"), json.loads(text)["meta"]["location"])
            status, doc = self.scim("GET", "/Schemas")
            self.assertEqual((status, sorted(r["id"] for r in doc["Resources"])),
                             (200, sorted([scim.USER_SCHEMA, scim.GROUP_SCHEMA])))
            status, doc = self.scim("GET", f"/Schemas/{scim.USER_SCHEMA}")
            self.assertEqual((status, doc["id"]), (200, scim.USER_SCHEMA))
            self.assertEqual(self.scim("DELETE", f"/Users/{json.loads(text)['id']}")[0], 204)


# ---------------------------------------------------------------------------------- review fixes (2026-12-04)
class ReviewTokenTest(unittest.TestCase):
    def setUp(self):
        self.key = rsa_key()
        self.jwks = {"keys": [self.key.jwk()]}

    def verify(self, c):
        return sso.verify_id_token(make_token(self.key, c), self.jwks, issuer=ISS, audience=AUD, nonce="n1",
                                   now=time.time())

    def test_iat_is_required_and_dates_must_be_finite(self):
        with self.assertRaisesRegex(sso.SSOError, "iat"):
            self.verify(claims(iat=None))
        with self.assertRaisesRegex(sso.SSOError, "exp"):
            self.verify(claims(exp=float("nan")))
        with self.assertRaisesRegex(sso.SSOError, "iat"):
            self.verify(claims(iat=float("-inf")))

    def test_the_issuer_must_match_exactly(self):
        cfg = sso.config({"KI_SSO_ISSUER": ISS + "/", "KI_SSO_CLIENT_ID": AUD, "KI_PUBLIC_URL": "https://ki.example.com"})
        self.assertEqual(cfg["issuer"], ISS + "/")
        seen = []

        def fetch(url, data=None, headers=None):
            seen.append(url)
            return 200, json.dumps({"issuer": ISS, "authorization_endpoint": ISS + "/a", "token_endpoint": ISS + "/t",
                                    "jwks_uri": ISS + "/k"}).encode()

        with self.assertRaisesRegex(sso.SSOError, "another issuer"):
            sso.Provider(cfg, fetch=fetch).metadata()
        self.assertEqual(seen, [ISS + "/.well-known/openid-configuration"])

    def test_the_trust_setting_is_read(self):
        env = {"KI_SSO_ISSUER": ISS, "KI_SSO_CLIENT_ID": AUD, "KI_PUBLIC_URL": "https://ki.example.com"}
        self.assertFalse(sso.config(env)["trust_email"])
        self.assertTrue(sso.config({**env, "KI_SSO_TRUST_EMAIL": "on"})["trust_email"])

    def test_the_callback_reports_whether_the_mail_is_verified(self):
        prov = sso.Provider({"issuer": ISS, "client_id": AUD, "email_claim": "email", "groups_claim": "groups",
                             "domains": set()})
        prov.exchange = lambda code, verifier: {"id_token": "x"}
        entry = {"verifier": "v", "nonce": "n1", "purpose": "page", "txn": ""}
        for value, want in ((True, True), ("true", True), (None, False)):
            c = claims(email_verified=value)
            prov.verify = lambda token, nonce, c=c: c
            self.assertEqual(prov._complete(entry, {"code": "c"})["email_verified"], want)
        prov.verify = lambda token, nonce: claims(email_verified=False)
        with self.assertRaisesRegex(sso.SSOError, "not verified"):
            prov._complete(entry, {"code": "c"})

    def test_an_error_callback_needs_the_state_first(self):
        prov = sso.Provider({"issuer": ISS, "client_id": AUD})
        with self.assertRaisesRegex(sso.SSOError, "unknown"):
            prov.finish({"error": "x", "error_description": "evil\r\nline", "state": "nope"}, "b")
        prov.states.put("s1", {"nonce": "n", "verifier": "v", "purpose": "page", "txn": "",
                               "browser": hashlib.sha256(b"b").hexdigest(), "exp": time.time() + 60})
        with self.assertRaises(sso.SSOError) as e:
            prov.finish({"error": "x", "error_description": "evil\r\nline", "state": "s1"}, "b")
        self.assertNotIn("\n", str(e.exception))
        self.assertNotIn("\r", str(e.exception))
        self.assertEqual(e.exception.entry["purpose"], "page")


class ReviewStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = users.Store(os.path.join(tmp.name, "users.json"))
        self.map = sso.parse_group_map("ki-admins=*:admin; ki-dev=api")

    def test_an_existing_account_is_linked_only_with_a_trusted_mail(self):
        self.store.add("boss@corp.example", "*", admin=True, key=False)
        rights = sso.rights_for(["ki-dev"], self.map)
        with self.assertRaisesRegex(users.UserError, "did not confirm"):
            self.store.sso_sign_in("boss@corp.example", "evil", ISS, ["ki-dev"], rights, True)
        with self.assertRaisesRegex(users.UserError, "did not confirm"):   # nor strips the rights of the account
            self.store.sso_sign_in("boss@corp.example", "evil", ISS, ["sales"], None, True)
        self.assertEqual(self.store.all()["boss@corp.example"]["admin"], True)
        self.store.sso_sign_in("boss@corp.example", "s-boss", ISS, ["ki-dev"], rights, True, email_trusted=True)
        self.assertEqual(self.store.all()["boss@corp.example"]["sso"]["sub"], "s-boss")

    def test_after_the_link_the_subject_names_the_account(self):
        rights = sso.rights_for(["ki-dev"], self.map)
        self.store.sso_sign_in("ann@corp.example", "s-ann", ISS, ["ki-dev"], rights, True, email_trusted=True)
        token = self.store.sso_sign_in("ann.new@corp.example", "s-ann", ISS, ["ki-dev"], rights, True)
        self.assertEqual(self.store.user_by_key(token), "ann@corp.example")
        self.assertNotIn("ann.new@corp.example", self.store.all())

    def test_a_group_denial_wins_over_the_host_grant_and_keeps_the_source_closed(self):
        class Host:
            def effective(self, hand, name, logins, asked):
                return sorted(set(asked))       # union mode: the host gives every repository

        worker = scim.Scim(self.store, self.map, sso.rights_for, "https://ki.example.com")
        user = worker.create_user({"userName": "dev@corp.example"})
        key = self.store.issue("dev@corp.example")
        group = worker.create_group({"displayName": "ki-dev", "members": [{"value": user["id"]}]})
        with mock.patch.object(users, "_host_on", lambda: Host()):
            self.assertEqual(self.store.permissions(key, ["api", "web"])[0], 200)
            worker.patch_group(group["id"], {"Operations": [{"op": "remove", "path": "members"}]})
            self.assertEqual(self.store.all()["dev@corp.example"]["source"], False)
            self.assertEqual(self.store.permissions(key, ["api", "web"])[0], 403)
            worker.patch_group(group["id"], {"Operations": [{"op": "add", "path": "members",
                                                             "value": [{"value": user["id"]}]}]})
            self.assertEqual(self.store.permissions(key, ["api", "web"]),
                             (200, {"user": {"name": "dev@corp.example"}, "projects": ["api", "web"]}))
        # the same through a sign-in that finds no group
        token = self.store.sso_sign_in("ann@corp.example", "s-ann", ISS, ["ki-dev"],
                                       sso.rights_for(["ki-dev"], self.map), True, email_trusted=True)
        with self.assertRaises(users.UserError):
            self.store.sso_sign_in("ann@corp.example", "s-ann", ISS, ["sales"], None, True)
        with mock.patch.object(users, "_host_on", lambda: Host()):
            self.assertEqual(self.store.permissions(token, ["api"])[0], 403)
        self.assertEqual(self.store.all()["ann@corp.example"]["source"], False)

    def test_scim_rename_is_refused_and_put_replaces_external_ids(self):
        worker = scim.Scim(self.store, self.map, sso.rights_for, "https://ki.example.com")
        user = worker.create_user({"userName": "dev@corp.example", "externalId": "e1"})
        with self.assertRaises(scim.ScimError) as e:
            worker.patch_user(user["id"], {"Operations": [{"op": "replace", "path": "userName",
                                                           "value": "other@corp.example"}]})
        self.assertEqual((e.exception.status, e.exception.scim_type), (400, "mutability"))
        with self.assertRaises(scim.ScimError):
            worker.patch_user(user["id"], {"Operations": [{"op": "replace", "value": {"userName": "x@corp.example"}}]})
        self.assertEqual(worker.patch_user(user["id"], {"Operations": [
            {"op": "replace", "path": "userName", "value": "Dev@corp.example"}]})["userName"], "dev@corp.example")
        self.assertNotIn("externalId", worker.replace_user(user["id"], {"userName": "dev@corp.example"}))
        group = worker.create_group({"displayName": "ki-dev", "externalId": "g1"})
        self.assertEqual(worker.replace_group(group["id"], {"displayName": "ki-dev", "externalId": "g2"})["externalId"], "g2")
        self.assertNotIn("externalId", worker.replace_group(group["id"], {"displayName": "ki-dev"}))


class ReviewPluginTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = users.Store(os.path.join(tmp.name, "users.json"))
        for p in (mock.patch.object(users, "STORE", self.store),
                  mock.patch.object(users, "mail_config", lambda core=None: {})):
            p.start()
            self.addCleanup(p.stop)

    def test_a_failed_scim_patch_ends_no_session(self):
        dropped = []
        with mock.patch.dict(os.environ, {"KI_SCIM_TOKEN": SCIM_TOKEN}):
            def call(method, path, doc):
                return users.http({"method": method, "path": "/scim/v2" + path, "query": {},
                                   "headers": {"Authorization": f"Bearer {SCIM_TOKEN}"},
                                   "body": json.dumps(doc).encode(), "drop_sessions": dropped.append,
                                   "forget": lambda: None}, None)

            status, _, body = call("POST", "/Users", {"userName": "dev@corp.example"})
            uid = json.loads(body)["id"]
            key = self.store.issue("dev@corp.example")
            status, _, _ = call("PATCH", f"/Users/{uid}", {"Operations": [
                {"op": "replace", "path": "active", "value": False}, {"op": "explode"}]})
            self.assertEqual(status, 400)
            self.assertEqual(dropped, [])
            self.assertEqual(self.store.user_by_key(key), "dev@corp.example")
            self.assertFalse(self.store.all()["dev@corp.example"]["disabled"])

    def test_sso_only_holds_when_the_rest_of_the_settings_fail(self):
        env = {"KI_SSO_ONLY": "on", "KI_SSO_ISSUER": ISS, "KI_SSO_CLIENT_ID": AUD,
               "KI_PUBLIC_URL": "https://ki.example.com", "KI_SSO_GROUPS": "broken entry"}
        self.store.add("boss", "*", admin=True, key=False)
        self.store.set_password("boss", "a long password here")
        with mock.patch.dict(os.environ, env):
            self.assertIsNone(users.sso_settings())
            self.assertTrue(users.sso_only())
            status, body = users.login({"username": "boss", "password": "a long password here"}, None)[:2]
            self.assertEqual(status, 401)
            self.assertIn("off", body["message"])
            self.assertIn("KI_SSO_GROUPS", users.sso_error())
            page = users.users_page("", "c", self.store.all(), [], "boss", sso_error=users.sso_error())
            self.assertIn("KI_SSO_GROUPS", page)
        with mock.patch.dict(os.environ, {"KI_SSO_ONLY": "on"}):   # no SSO at all: still no passwords
            self.assertTrue(users.sso_only())
        self.assertIsNone(users.sso_error())



# ---------------------------------------------------------------------------------- review fixes, round 3
class Round3StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = users.Store(os.path.join(tmp.name, "users.json"))
        self.map = sso.parse_group_map("ki-admins=*:admin; ki-dev=api")
        self.worker = scim.Scim(self.store, self.map, sso.rights_for, "https://ki.example.com")
        for p in (mock.patch.object(users, "STORE", self.store),
                  mock.patch.object(users, "mail_config", lambda core=None: {})):
            p.start()
            self.addCleanup(p.stop)

    # --- B1: an untrusted e-mail makes no account
    def test_a_new_account_needs_a_trusted_mail(self):
        rights = sso.rights_for(["ki-dev"], self.map)
        with self.assertRaisesRegex(users.UserError, "KI_SSO_TRUST_EMAIL"):
            self.store.sso_sign_in("reader@corp.example", "s-x", ISS, ["ki-dev"], rights, True)
        self.assertNotIn("reader@corp.example", self.store.all())
        self.store.sso_sign_in("reader@corp.example", "s-x", ISS, ["ki-dev"], rights, True, email_trusted=True)
        self.assertEqual(self.store.all()["reader@corp.example"]["projects"], ["api"])

    # --- B2: schema-qualified SCIM paths
    def patch(self, uid, *ops):
        return self.worker.patch_user(uid, {"Operations": list(ops)})

    def test_a_schema_qualified_deactivation_takes_effect(self):
        user = self.worker.create_user({"userName": "dev@corp.example"})
        key = self.store.issue("dev@corp.example")
        doc = self.patch(user["id"], {"op": "replace", "path": scim.USER_SCHEMA + ":active", "value": False})
        self.assertFalse(doc["active"])
        self.assertIsNone(self.store.user_by_key(key))
        self.assertEqual(self.worker.ended, {"dev@corp.example"})
        self.patch(user["id"], {"op": "replace", "value": {scim.USER_SCHEMA + ":active": True}})
        self.assertFalse(self.store.all()["dev@corp.example"]["disabled"])
        self.patch(user["id"], {"op": "replace", "value": {scim.USER_SCHEMA + ":active": False}})
        self.assertTrue(self.store.all()["dev@corp.example"]["disabled"])

    def test_a_schema_qualified_rename_is_refused(self):
        user = self.worker.create_user({"userName": "dev@corp.example"})
        for op in ({"op": "replace", "path": scim.USER_SCHEMA + ":userName", "value": "other@corp.example"},
                   {"op": "replace", "value": {scim.USER_SCHEMA + ":userName": "other@corp.example"}}):
            with self.assertRaises(scim.ScimError) as e:
                self.patch(user["id"], op)
            self.assertEqual((e.exception.status, e.exception.scim_type), (400, "mutability"))
        self.assertIn("dev@corp.example", self.store.all())

    def test_an_unsupported_mutation_answers_400_and_profile_fields_are_ignored(self):
        user = self.worker.create_user({"userName": "dev@corp.example"})
        for path in ("password", "groups", "urn:example:custom:1.0:User:level", "nonsense",
                     scim.USER_SCHEMA + ":password"):
            with self.assertRaises(scim.ScimError, msg=path) as e:
                self.patch(user["id"], {"op": "replace", "path": path, "value": "x"})
            self.assertEqual(e.exception.status, 400, path)
        with self.assertRaises(scim.ScimError):
            self.patch(user["id"], {"op": "replace", "value": {"password": "x"}})
        with self.assertRaises(scim.ScimError):
            self.patch(user["id"], {"op": "replace", "value": "not an object"})
        enterprise = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
        doc = self.patch(user["id"],
                         {"op": "replace", "path": "name.givenName", "value": "Dev"},
                         {"op": "replace", "path": 'emails[type eq "work"].value', "value": "dev@corp.example"},
                         {"op": "replace", "path": scim.USER_SCHEMA + ":displayName", "value": "Dev"},
                         {"op": "replace", "path": enterprise + ":department", "value": "R&D"},
                         {"op": "add", "value": {enterprise: {"department": "R&D"}, "title": "Eng"}})
        self.assertTrue(doc["active"])

    def test_a_schema_qualified_group_path_takes_effect_and_an_unknown_one_is_refused(self):
        user = self.worker.create_user({"userName": "dev@corp.example"})
        group = self.worker.create_group({"displayName": "ki-dev", "members": [{"value": user["id"]}]})
        self.assertEqual(self.store.all()["dev@corp.example"]["projects"], ["api"])
        self.worker.patch_group(group["id"], {"Operations": [
            {"op": "remove", "path": scim.GROUP_SCHEMA + ":members"}]})
        self.assertTrue(self.store.all()["dev@corp.example"].get("groups_denied"))
        with self.assertRaises(scim.ScimError) as e:
            self.worker.patch_group(group["id"], {"Operations": [{"op": "replace", "path": "owner", "value": "x"}]})
        self.assertEqual(e.exception.status, 400)

    # --- B3 and B4: the callback through sso_finish
    def finish(self, groups, forget=None, verified=True):
        class Prov:
            cfg = {"group_map": self.map, "trust_email": False}

            @staticmethod
            def finish(query, browser):
                return {"email": "dev@corp.example", "sub": "s-dev", "issuer": ISS, "groups": groups,
                        "purpose": "page", "txn": "", "email_verified": verified}

        req = {"query": {}, "browser": "b"}
        if forget is not None:
            req["forget"] = forget
        with mock.patch.object(users, "provider", lambda core=None: Prov()):
            return users.sso_finish(req, None)

    def test_scim_removal_during_the_callback_is_not_undone(self):
        user = self.worker.create_user({"userName": "dev@corp.example"})
        group = self.worker.create_group({"displayName": "ki-dev", "members": [{"value": user["id"]}]})
        original = self.store.sso_sign_in

        def racing(*a, **kw):
            # SCIM takes the last group away after the callback looked at the groups, before it writes
            self.worker.patch_group(group["id"], {"Operations": [{"op": "remove", "path": "members"}]})
            return original(*a, **kw)

        with mock.patch.dict(os.environ, {"KI_SCIM_TOKEN": SCIM_TOKEN}), \
                mock.patch.object(self.store, "sso_sign_in", racing):
            out = self.finish(["ki-dev"])
        self.assertIn("no group", out.get("error", ""))
        rec = self.store.all()["dev@corp.example"]
        self.assertEqual((rec["projects"], rec.get("groups_denied")), ([], True))

    def test_a_sign_in_that_changes_the_rights_drops_the_cached_verdicts(self):
        calls = []
        out = self.finish(["ki-dev"], forget=lambda: calls.append(1))
        self.assertIn("token", out, out)
        self.assertEqual(len(calls), 1)                 # a new account: its rights are new
        self.finish(["ki-dev"], forget=lambda: calls.append(1))
        self.assertEqual(len(calls), 1)                 # the same rights: the cache may stay
        self.finish(["ki-dev", "ki-admins"], forget=lambda: calls.append(1))
        self.assertEqual(len(calls), 2)
        out = self.finish(["sales"], forget=lambda: calls.append(1))
        self.assertIn("no group", out["error"])
        self.assertEqual(len(calls), 3)                 # the denial too


class ReviewServerTest(unittest.TestCase):
    def test_the_public_address_comes_from_smtp_env_like_the_plugin_reads_it(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ki_core, "KI", d), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KI_PUBLIC_URL", None)
            self.assertEqual(ki_http.public_base(), "")
            with open(os.path.join(d, "smtp.env"), "w") as f:
                f.write('KI_PUBLIC_URL="https://ki.example.com/"\n')
            self.assertEqual(ki_http.public_base(), "https://ki.example.com")
            self.assertEqual(users._sso_env(ki_core)["KI_PUBLIC_URL"].rstrip("/"), ki_http.public_base())

    def test_a_log_line_escapes_control_characters(self):
        import io
        buf = io.StringIO()
        with mock.patch.object(ki_http.sys, "stderr", buf):
            ki_http.log("sso: refused: a\nFAKE 2026-01-01 admin signed in\r\x1b[31m\u2028")
        self.assertEqual(buf.getvalue().count("\n"), 1)
        self.assertNotIn("\r", buf.getvalue())
        self.assertNotIn("\x1b", buf.getvalue())
        self.assertNotIn("\u2028", buf.getvalue())


# ---------------------------------------------------------------------------------- review fixes, round 4
class Round4Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = users.Store(os.path.join(tmp.name, "users.json"))
        self.map = sso.parse_group_map("ki-admins=*:admin; ki-dev=api")
        self.worker = scim.Scim(self.store, self.map, sso.rights_for, "https://ki.example.com")
        for p in (mock.patch.object(users, "STORE", self.store),
                  mock.patch.object(users, "mail_config", lambda core=None: {})):
            p.start()
            self.addCleanup(p.stop)

    # --- 1: email_verified vouches for the `email` claim only
    def test_another_mail_claim_is_verified_only_when_it_is_the_verified_email(self):
        prov = sso.Provider({"issuer": ISS, "client_id": AUD, "email_claim": "upn", "groups_claim": "groups",
                             "domains": set()})
        prov.exchange = lambda code, verifier: {"id_token": "x"}
        entry = {"verifier": "v", "nonce": "n1", "purpose": "page", "txn": ""}
        cases = ((claims(email="me@home.example", email_verified=True, upn="boss@corp.example"), False),
                 (claims(email="Boss@Corp.example", email_verified=True, upn="boss@corp.example"), True),
                 (claims(email=None, email_verified=True, upn="boss@corp.example"), False),
                 (claims(email="boss@corp.example", upn="boss@corp.example"), False))
        for c, want in cases:
            prov.verify = lambda token, nonce, c=c: c
            got = prov._complete(entry, {"code": "c"})
            self.assertEqual((got["email"], got["email_verified"]), ("boss@corp.example", want), c)

    # --- 2: the reported user is the account the token belongs to
    def test_the_reported_user_is_the_account_of_the_token(self):
        rights = sso.rights_for(["ki-dev"], self.map)
        self.store.sso_sign_in("ann@corp.example", "s-ann", ISS, ["ki-dev"], rights, True, email_trusted=True)
        self.store.add("ann.new@corp.example", "*", key=False)

        class Prov:
            cfg = {"group_map": self.map, "trust_email": False}

            @staticmethod
            def finish(query, browser):
                return {"email": "ann.new@corp.example", "sub": "s-ann", "issuer": ISS, "groups": ["ki-dev"],
                        "purpose": "agent", "txn": "t1", "email_verified": True}

        with mock.patch.object(users, "provider", lambda core=None: Prov()):
            out = users.sso_finish({"query": {}, "browser": "b"}, None)
        self.assertEqual(self.store.user_by_key(out["token"]), "ann@corp.example")
        self.assertEqual(out["user"], "ann@corp.example")

    # --- 4: a subpath of a scalar, or an extension key, changes nothing
    def test_a_subpath_of_a_scalar_attribute_is_refused(self):
        user = self.worker.create_user({"userName": "dev@corp.example", "externalId": "e1"})
        key = self.store.issue("dev@corp.example")
        for op in ({"op": "replace", "path": "active.anything", "value": False},
                   {"op": "replace", "path": scim.USER_SCHEMA + ":active.x", "value": False},
                   {"op": "remove", "path": "active.x"},
                   {"op": "replace", "path": "externalId.x", "value": "e2"},
                   {"op": "replace", "path": "userName.x", "value": "dev@corp.example"},
                   {"op": "replace", "value": {"active.x": False}}):
            with self.assertRaises(scim.ScimError, msg=op) as e:
                self.worker.patch_user(user["id"], {"Operations": [op]})
            self.assertEqual((e.exception.status, e.exception.scim_type), (400, "invalidPath"), op)
        rec = self.store.all()["dev@corp.example"]
        self.assertFalse(rec["disabled"])
        self.assertEqual(rec["scim_external"], "e1")
        self.assertEqual(self.store.user_by_key(key), "dev@corp.example")

    def test_an_extension_key_does_not_touch_group_members(self):
        user = self.worker.create_user({"userName": "dev@corp.example"})
        group = self.worker.create_group({"displayName": "ki-dev", "members": [{"value": user["id"]}]})
        for value in ({scim.ENTERPRISE_SCHEMA + ":members": []}, {"urn:example:x:members": []},
                      {"members.value": []}, {"displayName.x": "other"}):
            with self.assertRaises(scim.ScimError, msg=value) as e:
                self.worker.patch_group(group["id"], {"Operations": [{"op": "replace", "value": value}]})
            self.assertEqual(e.exception.status, 400, value)
        doc = self.worker.get_group(group["id"])
        self.assertEqual(([m["value"] for m in doc["members"]], doc["displayName"]), ([user["id"]], "ki-dev"))
        doc = self.worker.patch_group(group["id"], {"Operations": [
            {"op": "replace", "value": {scim.GROUP_SCHEMA + ":displayName": "ki-dev2"}}]})
        self.assertEqual(doc["displayName"], "ki-dev2")

    # --- 5: group names stay unique, on the name as stored
    def test_a_rename_may_not_take_the_name_of_another_group(self):
        a = self.worker.create_group({"displayName": "ki-dev"})
        b = self.worker.create_group({"displayName": "ki-admins"})
        for call in (lambda: self.worker.replace_group(b["id"], {"displayName": "KI-dev"}),
                     lambda: self.worker.patch_group(b["id"], {"Operations": [
                         {"op": "replace", "path": "displayName", "value": "ki-DEV"}]}),
                     lambda: self.worker.patch_group(b["id"], {"Operations": [
                         {"op": "replace", "value": {"displayName": "ki-dev"}}]})):
            with self.assertRaises(scim.ScimError) as e:
                call()
            self.assertEqual((e.exception.status, e.exception.scim_type), (409, "uniqueness"))
        self.assertEqual(self.worker.get_group(b["id"])["displayName"], "ki-admins")
        self.assertEqual(self.worker.replace_group(a["id"], {"displayName": "KI-Dev"})["displayName"], "KI-Dev")
        long = "g" * 200
        self.worker.create_group({"displayName": long + "-one"})
        with self.assertRaises(scim.ScimError) as e:
            self.worker.create_group({"displayName": long + "-two"})
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(scim.ScimError) as e:
            self.worker.replace_group(b["id"], {"displayName": long + "-three"})
        self.assertEqual(e.exception.status, 409)

    # --- 6: a bad escape in a filter is a SCIM 400
    def test_a_bad_escape_in_a_filter_is_invalid(self):
        with self.assertRaises(scim.ScimError) as e:
            self.worker.list_users({"filter": r'userName eq "a\q"'})
        self.assertEqual((e.exception.status, e.exception.scim_type), (400, "invalidFilter"))
        status, doc = scim.dispatch(self.worker, "GET", scim.PREFIX + "/Groups", {"filter": r'displayName eq "\u12"'},
                                    b"")
        self.assertEqual((status, doc["scimType"]), (400, "invalidFilter"))
        self.assertEqual(self.worker.list_users({"filter": r'userName eq "a\"b"'})["totalResults"], 0)


if __name__ == "__main__":
    unittest.main()
