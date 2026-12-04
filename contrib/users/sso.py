"""Corporate single sign-on for the users plugin: OpenID Connect (docs/sso.md).

A company points the KI at its identity provider (Okta, Microsoft Entra ID, Google Workspace, Keycloak, or
any other OpenID Connect provider) and people sign in with the company account. Nobody writes a login
webhook service for it.

How a sign-in runs:

1. The sign-in page shows "Sign in with <provider>". The button opens `/sso/start` of ki-http.
2. `start()` makes a one-time `state`, a `nonce` and a PKCE verifier, keeps them for 10 minutes (in memory,
   or in Postgres `state_kv` when KI_DATABASE_URL is set, so any replica can take the callback), bound to a
   random value in a cookie of the browser, and sends the browser to the provider's
   authorization endpoint (Authorization Code flow with PKCE S256).
3. The provider sends the browser back to `<KI_PUBLIC_URL>/sso/callback?code=…&state=…`. The redirect
   address is always built from KI_PUBLIC_URL, never from the Host header of a request.
4. `finish()` takes the state (it works once) and checks the cookie, before anything else of the callback
   counts (also a provider's error). Then it swaps the code for tokens at the token
   endpoint, and checks the ID token: its signature with the provider's keys (JWKS), `iss`, `aud`, `azp`,
   `exp`, `nbf`, `iat` and `nonce`. The e-mail must be in an allowed domain. The groups claim gives the
   rights through the group map.

What is checked here, with the standard library only:

* The provider's metadata comes from `<issuer>/.well-known/openid-configuration`, and its `issuer` must be
  the configured one. Every endpoint must be https (http only on a loopback host, for a local test).
* ID token signatures: RS256, RS384, RS512 (RSA keys of 2048 bits or more) and ES256 (P-256). The RSA check
  is PKCS#1 v1.5 with `pow`; the ES256 check is plain ECDSA arithmetic on P-256. Both only verify: no secret
  key is ever handled, so a slow pure-Python curve leaks nothing. `none` and HMAC (`HS256`) are refused.
* A key id (`kid`) that the cached JWKS does not hold makes one fresh fetch of the JWKS (at most once a
  minute): the provider rotated its keys.

SAML is not here. It is planned; OpenID Connect covers Okta, Entra ID, Google and Keycloak.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DISCOVERY_TTL = 3600     # seconds the provider's metadata and keys are kept
JWKS_REFETCH = 60        # an unknown key id fetches the keys again at most this often
STATE_TTL = 600          # a sign-in at the provider must come back within this time
MAX_STATES = 2000        # sign-ins in progress; the oldest goes when the list is full
LEEWAY = 60              # seconds of clock difference allowed for exp, nbf and iat
MAX_BODY = 1 << 20       # bytes read from the provider
COOKIE = "ki_sso"
ALGS = ("RS256", "RS384", "RS512", "ES256")


class SSOError(Exception):
    """A refusal with a text that a person may read."""


class ConfigError(SSOError):
    """The SSO settings are incomplete or wrong: a text for the admin."""


# ---------------------------------------------------------------------------------- base64url and JSON
def b64d(text: str) -> bytes:
    text = str(text or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise SSOError("the token is not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64int(text: str) -> int:
    return int.from_bytes(b64d(text), "big")


# ---------------------------------------------------------------------------------- RSA (PKCS#1 v1.5)
_DIGEST_INFO = {   # RFC 8017, 9.2 note 1: the DER prefix of each hash
    "sha256": bytes.fromhex("3031300d060960864801650304020105000420"),
    "sha384": bytes.fromhex("3041300d060960864801650304020205000430"),
    "sha512": bytes.fromhex("3051300d060960864801650304020305000440"),
}
MIN_RSA_BITS = 2048


def rsa_verify(n: int, e: int, message: bytes, signature: bytes, hash_name: str) -> bool:
    """RSASSA-PKCS1-v1_5 verification (RFC 8017 8.2.2): the signature raised to `e` must be exactly the
    padded DigestInfo of the message. The whole block is compared, so no lax parsing can be fooled."""
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = _DIGEST_INFO[hash_name] + hashlib.new(hash_name, message).digest()
    if k < len(t) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


# ---------------------------------------------------------------------------------- ECDSA P-256
P256_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
P256_A = P256_P - 3
P256_B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b
P256_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
P256_G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
          0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)


def p256_on_curve(pt) -> bool:
    x, y = pt
    return 0 <= x < P256_P and 0 <= y < P256_P and (y * y - (x * x * x + P256_A * x + P256_B)) % P256_P == 0


def _p256_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2:
        if (y1 + y2) % P256_P == 0:
            return None
        lam = (3 * x1 * x1 + P256_A) * pow(2 * y1, -1, P256_P) % P256_P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, P256_P) % P256_P
    x3 = (lam * lam - x1 - x2) % P256_P
    return x3, (lam * (x1 - x3) - y1) % P256_P


def p256_mul(k: int, pt):
    out = None
    while k:
        if k & 1:
            out = _p256_add(out, pt)
        pt = _p256_add(pt, pt)
        k >>= 1
    return out


def es256_verify(x: int, y: int, message: bytes, signature: bytes) -> bool:
    """ECDSA over P-256 with SHA-256; the JWS signature is r || s, 32 bytes each (RFC 7518 3.4)."""
    if len(signature) != 64 or not p256_on_curve((x, y)):
        return False
    r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
    if not (1 <= r < P256_N and 1 <= s < P256_N):
        return False
    z = int.from_bytes(hashlib.sha256(message).digest(), "big")
    w = pow(s, -1, P256_N)
    pt = _p256_add(p256_mul(z * w % P256_N, P256_G), p256_mul(r * w % P256_N, (x, y)))
    return pt is not None and pt[0] % P256_N == r


# ---------------------------------------------------------------------------------- JWT
class KeyMissing(SSOError):
    """The token names a key the JWKS does not hold (yet): fetch the keys again once."""


def _usable_key(jwk: dict, alg: str) -> bool:
    if not isinstance(jwk, dict) or jwk.get("use", "sig") != "sig":
        return False
    if jwk.get("alg") and jwk["alg"] != alg:
        return False
    return jwk.get("kty") == ("EC" if alg.startswith("ES") else "RSA")


def _pick_key(jwks: dict, header: dict) -> dict:
    keys = [k for k in (jwks or {}).get("keys") or [] if _usable_key(k, header["alg"])]
    kid = header.get("kid")
    if kid is not None:
        found = [k for k in keys if k.get("kid") == kid]
    else:
        found = keys if len(keys) == 1 else []   # without a kid, only an unambiguous key counts
    if not found:
        raise KeyMissing("the provider's keys do not hold the key of this token")
    return found[0]


def check_signature(signing_input: bytes, signature: bytes, jwk: dict, alg: str) -> bool:
    if alg.startswith("RS"):
        n, e = _b64int(jwk.get("n", "")), _b64int(jwk.get("e", ""))
        if n.bit_length() < MIN_RSA_BITS or e < 3 or e % 2 == 0:
            raise SSOError("the provider's RSA key is too weak")
        return rsa_verify(n, e, signing_input, signature, "sha" + alg[2:])
    if alg == "ES256":
        if jwk.get("crv") != "P-256":
            raise SSOError("the provider's EC key is not on P-256")
        return es256_verify(_b64int(jwk.get("x", "")), _b64int(jwk.get("y", "")), signing_input, signature)
    return False


def decode(token: str) -> tuple[dict, dict, bytes, bytes]:
    """(header, claims, signing input, signature) of a compact JWS, without any check."""
    parts = str(token or "").split(".")
    if len(parts) != 3:
        raise SSOError("the ID token is not a signed JWT")
    try:
        header = json.loads(b64d(parts[0]))
        claims = json.loads(b64d(parts[1]))
    except (ValueError, UnicodeDecodeError):
        raise SSOError("the ID token cannot be read") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise SSOError("the ID token cannot be read")
    return header, claims, f"{parts[0]}.{parts[1]}".encode(), b64d(parts[2])


def verify_id_token(token: str, jwks: dict, *, issuer: str, audience: str, nonce: str | None,
                    now: float, leeway: int = LEEWAY) -> dict:
    """The claims of a valid ID token, else SSOError (KeyMissing when the key is unknown).
    Checks in order: the algorithm, the signature, then iss, aud, azp, exp, nbf, iat, nonce and sub."""
    header, claims, signing_input, signature = decode(token)
    alg = header.get("alg")
    if alg not in ALGS:
        raise SSOError(f"the ID token is signed with {str(alg)[:20]!r}, which this server does not accept")
    if header.get("crit"):
        raise SSOError("the ID token has critical header parameters this server does not know")
    jwk = _pick_key(jwks, header)
    if not check_signature(signing_input, signature, jwk, alg):
        raise SSOError("the signature of the ID token is wrong")
    if claims.get("iss") != issuer:
        raise SSOError("the ID token comes from another issuer")
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if audience not in auds:
        raise SSOError("the ID token is for another application")
    if len(auds) > 1 and claims.get("azp") != audience:
        raise SSOError("the ID token is for another application")
    if "azp" in claims and claims["azp"] != audience:
        raise SSOError("the ID token is for another application")

    def num(name: str) -> float | None:
        v = claims.get(name)
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise SSOError(f"the ID token has a bad {name}")
        return float(v)

    exp, nbf, iat = num("exp"), num("nbf"), num("iat")
    if exp is None or now > exp + leeway:
        raise SSOError("the ID token has expired")
    if iat is None:
        raise SSOError("the ID token has no iat")
    if nbf is not None and now < nbf - leeway:
        raise SSOError("the ID token is not valid yet")
    if iat > now + leeway:
        raise SSOError("the ID token was issued in the future")
    if nonce is not None and not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
        raise SSOError("the ID token belongs to another sign-in")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise SSOError("the ID token names no subject")
    return claims


# ---------------------------------------------------------------------------------- group map
def _flagged(text: str) -> tuple[str, set[str]]:
    head, sep, flags = text.rpartition(":")
    if not sep:
        return text, set()
    return head, {f.strip().lower() for f in flags.split(",") if f.strip()}


def parse_group_map(text: str) -> dict[str, dict]:
    """The inline form of KI_SSO_GROUPS: entries split by `;` or new lines, each `group=projects[:flags]`.

      ki-admins=*:admin; ki-dev=api,web; contractors=api:no-source; *=docs

    `projects` is `*` or names split by commas; flags are `admin` and `no-source`. The group `*` is every
    person who passes the domain check (for Google, whose ID token has no groups)."""
    out: dict[str, dict] = {}
    for raw in re.split(r"[;\n]", text or ""):
        entry = raw.strip()
        if not entry or entry.startswith("#"):
            continue
        group, sep, rest = entry.partition("=")
        if not sep or not group.strip():
            raise ConfigError(f"KI_SSO_GROUPS: {entry[:60]!r} is not group=projects")
        projects, flags = _flagged(rest.strip())
        unknown = flags - {"admin", "no-source"}
        if unknown:
            raise ConfigError(f"KI_SSO_GROUPS: unknown flag {sorted(unknown)[0]!r} (admin, no-source)")
        names = [p for p in re.split(r"[,\s]+", projects) if p]
        out[group.strip().casefold()] = {"projects": "*" if "*" in names else sorted(set(names)),
                                         "admin": "admin" in flags, "source": "no-source" not in flags}
    return out


def load_group_map_file(path: str) -> dict[str, dict]:
    """KI_SSO_GROUPS_FILE, a TOML file:

      [groups."ki-admins"]
      projects = "*"
      admin = true

      [groups."Contractors"]
      projects = ["api"]
      no_source = true
    """
    import tomllib
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"KI_SSO_GROUPS_FILE cannot be read: {type(e).__name__}") from None
    out: dict[str, dict] = {}
    for group, spec in (data.get("groups") or {}).items():
        if not isinstance(spec, dict):
            raise ConfigError(f"KI_SSO_GROUPS_FILE: [groups.{group!r}] is not a table")
        projects = spec.get("projects", [])
        if projects != "*" and not (isinstance(projects, list) and all(isinstance(p, str) for p in projects)):
            raise ConfigError(f"KI_SSO_GROUPS_FILE: projects of {group!r} must be \"*\" or a list of names")
        out[str(group).strip().casefold()] = {"projects": "*" if projects == "*" else sorted(set(projects)),
                                              "admin": bool(spec.get("admin", False)),
                                              "source": not bool(spec.get("no_source", False))}
    return out


def rights_for(groups, group_map: dict[str, dict]) -> dict | None:
    """The rights a person gets from the groups: None when no group of the map matches.

    Rights add up: the projects of every matched group (`*` wins), admin when any group gives it. Source code
    fails closed: one matched group that says `no-source` takes the source away, so the group `*` (everybody)
    never gives it back to a contractor."""
    names = {str(g).strip().casefold() for g in groups or [] if str(g).strip()} | {"*"}
    hits = [group_map[g] for g in sorted(names) if g in group_map]
    if not hits:
        return None
    projects: set[str] = set()
    every = False
    for h in hits:
        if h["projects"] == "*":
            every = True
        else:
            projects |= set(h["projects"])
    return {"projects": "*" if every else sorted(projects), "admin": any(h["admin"] for h in hits),
            "source": all(h["source"] for h in hits)}


def claim_path(claims: dict, path: str):
    """A claim by a dotted path: `groups`, or `realm_access.roles` (Keycloak)."""
    value = claims
    for part in (path or "").split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


# ---------------------------------------------------------------------------------- settings
def _on(value: str | None) -> bool:
    return str(value or "").strip().lower() in ("1", "on", "true", "yes")


def config(env: dict | None = None) -> dict | None:
    """The SSO settings, or None when SSO is off (KI_SSO_ISSUER unset). ConfigError when it is half set.

    KI_SSO_ISSUER        the issuer URL of the provider (required)
    KI_SSO_CLIENT_ID     the client id of the KI at the provider (required)
    KI_SSO_CLIENT_SECRET the client secret (a confidential client); empty = a public client, PKCE only
    KI_SSO_LABEL         the button text after "Sign in with" (default: the host of the issuer)
    KI_SSO_SCOPES        default "openid email profile"
    KI_SSO_EMAIL_DOMAINS allowed e-mail domains, split by commas; empty = any domain
    KI_SSO_EMAIL_CLAIM   the claim with the e-mail (default `email`); `email_verified` vouches only for the
                         `email` claim, so another claim's address is verified only when it equals that one
    KI_SSO_GROUPS_CLAIM  the claim with the groups (default `groups`; a dotted path such as
                         `realm_access.roles` works)
    KI_SSO_GROUPS        the group map, inline (parse_group_map)
    KI_SSO_GROUPS_FILE   the group map, a TOML file (load_group_map_file); both may be set and add up
    KI_SSO_ONLY          `on`: no password sign-in; keys still work in the password field
    KI_SSO_TRUST_EMAIL   `on`: an e-mail without `email_verified: true` may link an existing account or make
                         a new one (Entra sends no such claim); off, only a verified e-mail does
    KI_PUBLIC_URL        this server's public address: the redirect URI is <KI_PUBLIC_URL>/sso/callback
    """
    env = os.environ if env is None else env
    issuer = str(env.get("KI_SSO_ISSUER", "") or "").strip()
    if not issuer:
        return None
    client_id = str(env.get("KI_SSO_CLIENT_ID", "") or "").strip()
    if not client_id:
        raise ConfigError("KI_SSO_CLIENT_ID is not set")
    public = str(env.get("KI_PUBLIC_URL", "") or "").strip().rstrip("/")
    if not public:
        raise ConfigError("KI_PUBLIC_URL is not set: the redirect address is never built from a request")
    _url_ok(issuer, "KI_SSO_ISSUER")
    domains = {d.strip().lower().lstrip("@") for d in str(env.get("KI_SSO_EMAIL_DOMAINS", "") or "").split(",")
               if d.strip()}
    label = str(env.get("KI_SSO_LABEL", "") or "").strip() or urllib.parse.urlsplit(issuer).hostname or "SSO"
    # The issuer stays as written: OpenID Connect compares it exactly (a trailing slash counts).
    return {"issuer": issuer, "client_id": client_id,
            "client_secret": str(env.get("KI_SSO_CLIENT_SECRET", "") or ""),
            "label": label[:40], "scopes": str(env.get("KI_SSO_SCOPES", "") or "openid email profile").strip(),
            "domains": domains, "email_claim": str(env.get("KI_SSO_EMAIL_CLAIM", "") or "email").strip(),
            "groups_claim": str(env.get("KI_SSO_GROUPS_CLAIM", "") or "groups").strip(),
            "group_map": group_map(env), "only": _on(env.get("KI_SSO_ONLY")),
            "trust_email": _on(env.get("KI_SSO_TRUST_EMAIL")),
            "redirect_uri": f"{public}/sso/callback", "public": public}


def group_map(env: dict | None = None) -> dict[str, dict]:
    """KI_SSO_GROUPS and KI_SSO_GROUPS_FILE together ({} = rights are not managed by groups). SCIM uses it
    without an issuer too."""
    env = os.environ if env is None else env
    out = parse_group_map(str(env.get("KI_SSO_GROUPS", "") or ""))
    if str(env.get("KI_SSO_GROUPS_FILE", "") or "").strip():
        out.update(load_group_map_file(env["KI_SSO_GROUPS_FILE"].strip()))
    return out


def _loopback(host: str | None) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _url_ok(url: str, what: str) -> None:
    u = urllib.parse.urlsplit(str(url or ""))
    if u.scheme == "https" and u.hostname:
        return
    if u.scheme == "http" and _loopback(u.hostname):
        return
    raise ConfigError(f"{what} must be an https address")


# ---------------------------------------------------------------------------------- HTTP to the provider
def http_fetch(url: str, data: dict | None = None, headers: dict | None = None,
               timeout: float = 10.0) -> tuple[int, bytes]:
    """GET (data None) or a form POST. -> (status, body). Redirects are not followed: a provider's endpoints
    are named in its metadata."""
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET",
                                 headers={"Accept": "application/json", "User-Agent": "knowledge-index-sso",
                                          **({"Content-Type": "application/x-www-form-urlencoded"} if body else {}),
                                          **(headers or {})})

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(MAX_BODY + 1)
    except urllib.error.HTTPError as e:
        return e.code, e.read(MAX_BODY)
    except (OSError, ValueError) as e:
        raise SSOError(f"the identity provider cannot be reached ({type(e).__name__})") from None


def _json(status: int, body: bytes, what: str) -> dict:
    if len(body) > MAX_BODY:
        raise SSOError(f"the {what} of the identity provider is too large")
    try:
        data = json.loads(body or b"null")
    except ValueError:
        data = None
    if status != 200 or not isinstance(data, dict):
        raise SSOError(f"the identity provider answered {status} for its {what}")
    return data


# ---------------------------------------------------------------------------------- sign-ins in progress
class MemoryStates:
    """The sign-ins in progress in this process. Several processes behind one address need sticky sessions,
    or PgStates."""

    def __init__(self, now=time.time):
        self.now, self.lock, self.items = now, threading.Lock(), {}

    def put(self, state: str, entry: dict) -> None:
        with self.lock:
            now = self.now()
            for k in [k for k, v in self.items.items() if v["exp"] < now]:
                del self.items[k]
            while len(self.items) >= MAX_STATES:
                del self.items[min(self.items, key=lambda k: self.items[k]["exp"])]
            self.items[state] = entry

    def take(self, state: str) -> dict | None:
        with self.lock:
            return self.items.pop(state, None)

    def __len__(self) -> int:
        return len(self.items)


class PgStates:
    """The sign-ins in progress in Postgres `state_kv` (bin/pg_state.py), shared by every replica. The key is
    the SHA-256 of the state; taking it is one DELETE … RETURNING, so a state works once over all replicas."""
    PREFIX = "sso.state:"

    def __init__(self, pg_state):
        self.db = pg_state

    def _key(self, state: str) -> str:
        return self.PREFIX + hashlib.sha256(state.encode()).hexdigest()

    def put(self, state: str, entry: dict) -> None:
        self.db.kv_prune(self.PREFIX, STATE_TTL)
        self.db.kv_set(self._key(state), json.dumps(entry))

    def take(self, state: str) -> dict | None:
        value = self.db.kv_take(self._key(state))
        try:
            return json.loads(value) if value else None
        except ValueError:
            return None


# ---------------------------------------------------------------------------------- the provider
class Provider:
    """One OpenID Connect provider: its metadata and keys (cached), the sign-ins in progress."""

    def __init__(self, cfg: dict, fetch=None, now=time.time, states=None):
        self.cfg = cfg
        self.fetch = fetch or http_fetch
        self.now = now
        self.lock = threading.Lock()
        self._meta: tuple[float, dict] | None = None
        self._keys: tuple[float, dict] | None = None
        self._forced = -1e18   # the last fetch an unknown key id made (JWKS_REFETCH)
        self.states = states if states is not None else MemoryStates(now)

    # --- metadata and keys
    def metadata(self) -> dict:
        with self.lock:
            if self._meta and self.now() - self._meta[0] < DISCOVERY_TTL:
                return self._meta[1]
        url = self.cfg["issuer"].rstrip("/") + "/.well-known/openid-configuration"
        doc = _json(*self.fetch(url), "metadata")
        if doc.get("issuer") != self.cfg["issuer"]:
            raise SSOError("the identity provider names another issuer in its metadata")
        for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not isinstance(doc.get(field), str):
                raise SSOError(f"the metadata of the identity provider has no {field}")
            try:
                _url_ok(doc[field], field)
            except ConfigError:
                raise SSOError(f"the {field} of the identity provider is not https") from None
        with self.lock:
            self._meta = (self.now(), doc)
        return doc

    def jwks(self, fresh: bool = False) -> dict:
        with self.lock:
            if not fresh and self._keys and self.now() - self._keys[0] < DISCOVERY_TTL:
                return self._keys[1]
            if fresh and self.now() - self._forced < JWKS_REFETCH and self._keys:
                return self._keys[1]
        keys = _json(*self.fetch(self.metadata()["jwks_uri"]), "keys")
        if not isinstance(keys.get("keys"), list):
            raise SSOError("the keys of the identity provider are not a JWKS")
        with self.lock:
            self._keys = (self.now(), keys)
            if fresh:
                self._forced = self.now()
        return keys

    def verify(self, id_token: str, nonce: str | None) -> dict:
        issuer = self.metadata()["issuer"]
        kw = {"issuer": issuer, "audience": self.cfg["client_id"], "nonce": nonce, "now": self.now()}
        try:
            return verify_id_token(id_token, self.jwks(), **kw)
        except KeyMissing:
            return verify_id_token(id_token, self.jwks(fresh=True), **kw)

    # --- the sign-in
    def start(self, purpose: str, txn: str = "") -> tuple[str, str]:
        """-> (the provider's authorization URL, the value for the browser cookie). The state, the nonce and
        the PKCE verifier stay here; the cookie value binds the state to this browser."""
        meta = self.metadata()
        state, nonce, verifier, browser = (secrets.token_urlsafe(32) for _ in range(4))
        challenge = b64e(hashlib.sha256(verifier.encode()).digest())
        self.states.put(state, {"nonce": nonce, "verifier": verifier, "purpose": purpose, "txn": txn,
                                "browser": hashlib.sha256(browser.encode()).hexdigest(),
                                "exp": self.now() + STATE_TTL})
        query = {"response_type": "code", "client_id": self.cfg["client_id"],
                 "redirect_uri": self.cfg["redirect_uri"], "scope": self.cfg["scopes"], "state": state,
                 "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256"}
        endpoint = meta["authorization_endpoint"]
        return endpoint + ("&" if "?" in endpoint else "?") + urllib.parse.urlencode(query), browser

    def take_state(self, state: str, browser: str) -> dict:
        """The sign-in of a callback: it works once, within STATE_TTL, from the browser that started it."""
        entry = self.states.take(str(state or "")) if state else None
        if entry is None or entry["exp"] < self.now():
            raise SSOError("This sign-in is unknown or took too long: start again.")
        if not hmac.compare_digest(entry["browser"], hashlib.sha256(str(browser or "").encode()).hexdigest()):
            raise SSOError("This sign-in was started in another browser: start again.")
        return entry

    def exchange(self, code: str, verifier: str) -> dict:
        meta = self.metadata()
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.cfg["redirect_uri"],
                "code_verifier": verifier}
        headers = {}
        secret = self.cfg["client_secret"]
        methods = meta.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        if secret and "client_secret_basic" in methods:
            pair = f"{urllib.parse.quote(self.cfg['client_id'], safe='')}:{urllib.parse.quote(secret, safe='')}"
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
        else:
            form["client_id"] = self.cfg["client_id"]
            if secret:
                form["client_secret"] = secret
        status, body = self.fetch(meta["token_endpoint"], form, headers)
        try:
            data = json.loads(body or b"null")
        except ValueError:
            data = None
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("id_token"), str):
            why = data.get("error") if isinstance(data, dict) else None
            raise SSOError(f"the identity provider refused the sign-in ({str(why or status)[:60]})")
        return data

    def finish(self, query: dict, browser: str) -> dict:
        """A callback -> {"email", "sub", "groups", "claims", "purpose", "txn"}. SSOError when anything is off."""
        entry = self.take_state(str(query.get("state", "")), browser)   # first: a stranger's callback ends here
        try:
            if query.get("error"):
                why = re.sub(r"[^\x20-\x7e]", " ", str(query.get("error_description") or query["error"]))
                raise SSOError(f"The identity provider refused: {why[:120]}")
            return self._complete(entry, query)
        except SSOError as e:
            e.entry = entry          # the caller sends the person back to the page the sign-in came from
            raise

    def _complete(self, entry: dict, query: dict) -> dict:
        if not query.get("code"):
            raise SSOError("The identity provider sent no code.")
        tokens = self.exchange(str(query["code"]), entry["verifier"])
        claims = self.verify(tokens["id_token"], entry["nonce"])
        email = claim_path(claims, self.cfg["email_claim"])
        if not isinstance(email, str) or "@" not in email:
            raise SSOError(f"The identity provider sent no e-mail address (claim {self.cfg['email_claim']!r}).")
        email = email.strip().lower()
        if claims.get("email_verified") is False or str(claims.get("email_verified")).lower() == "false":
            raise SSOError("The e-mail address of this account is not verified at the identity provider.")
        # Only a positive claim counts as verified; a missing one (Entra) is not (KI_SSO_TRUST_EMAIL).
        verified = claims.get("email_verified") is True or str(claims.get("email_verified")).lower() == "true"
        # email_verified vouches for the standard `email` claim only. An address from another claim
        # (KI_SSO_EMAIL_CLAIM) counts as verified only when it is that same verified address: else a person
        # who may edit the other claim could name someone else's account in it.
        standard = claims.get("email")
        if not (isinstance(standard, str) and standard.strip().lower() == email):
            verified = False
        domain = email.rpartition("@")[2]
        if self.cfg["domains"] and domain not in self.cfg["domains"]:
            raise SSOError("This e-mail domain may not sign in here.")
        raw = claim_path(claims, self.cfg["groups_claim"])
        if isinstance(raw, str):
            raw = [raw]
        groups = [str(g) for g in raw if isinstance(g, (str, int))] if isinstance(raw, list) else []
        return {"email": email, "sub": claims["sub"], "issuer": claims["iss"], "groups": groups,
                "email_verified": verified,
                "claims": claims, "purpose": entry["purpose"], "txn": entry["txn"]}
