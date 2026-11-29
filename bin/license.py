#!/usr/bin/env python3
"""Licenses of the paid add-ons (addons/, Business Source License 1.1).

A key is one line: `KI1.<payload>.<signature>`.
  payload    base64url (no padding) of UTF-8 JSON, keys sorted, no spaces:
             {"v":1,"id":"<uuid>","holder":"<name>","addons":"all" | ["co-change", ...],
              "issued":"YYYY-MM-DD","expires":"YYYY-MM-DD"}
  signature  base64url (no padding) of an Ed25519 detached signature over the ASCII bytes `KI1.<payload>`.
The private key stays on the issuing server. The public key is the constant below, so a key is checked
offline, with no call anywhere. Ed25519 is done here in pure Python (RFC 8032 reference math): no new
dependency, and it is slow (a few milliseconds), which does not matter because a key is checked rarely
(the answer is cached for a few seconds).

A key is valid when the signature verifies, v == 1 and today <= expires. It covers an add-on when
`addons` is "all" or lists the add-on's name.

Where the key lives: env KI_LICENSE (wins), else the row `license` of the Postgres table `settings`, else
`<data>/license.txt`. The other way in is a declaration of personal, non-commercial use (`license_personal`,
a name and a date, stored the same way): the BSL allows that use for free. The declaration is a statement
of the person, nothing checks it.

CLI (bin/ki license ...): `set <key>` | `show` | `clear` | `personal "<name>"`.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import base64
import binascii
import datetime
import hashlib
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402

PUBLIC_KEY = base64.b64decode("RgmTyQP1oIHHUrsSUbMiprzZmcJhc8jMvF/A1UspVkI=")
PRICING_URL = "https://knowledge-index.sereda.lv/pricing"
TTL = 3.0   # seconds a read of the stored key is trusted


class LicenseError(ValueError):
    """The key cannot be used. The text says why, in plain words."""


# ---------------------------------------------------------------------------------- Ed25519 (RFC 8032)
_P = 2 ** 255 - 19                                          # the field
_Q = 2 ** 252 + 27742317777372353535851937790883648493      # the order of the base point
_D = -121665 * pow(121666, _P - 2, _P) % _P                 # the curve constant d
_I = pow(2, (_P - 1) // 4, _P)                              # sqrt(-1), to recover x from y


def _recover_x(y: int, sign: int):
    """x of the point with this y and the sign bit of x, or None when there is no such point."""
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _I % _P
    if (x * x - x2) % _P:
        return None
    return _P - x if (x & 1) != sign else x


def _add(a, b):
    """Add two points in extended coordinates (X, Y, Z, T)."""
    A, B = (a[1] - a[0]) * (b[1] - b[0]) % _P, (a[1] + a[0]) * (b[1] + b[0]) % _P
    C, D = 2 * a[3] * b[3] * _D % _P, 2 * a[2] * b[2] % _P
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F % _P, G * H % _P, F * G % _P, E * H % _P)


def _mul(k: int, point):
    """k * point by double and add."""
    out = (0, 1, 1, 0)   # the neutral point
    while k:
        if k & 1:
            out = _add(out, point)
        point = _add(point, point)
        k >>= 1
    return out


def _same(a, b) -> bool:
    return (a[0] * b[2] - b[0] * a[2]) % _P == 0 and (a[1] * b[2] - b[1] * a[2]) % _P == 0


def _decode(s: bytes):
    """32 bytes -> a point, or None when the bytes are no point of the curve."""
    y = int.from_bytes(s, "little")
    sign, y = y >> 255, y & ((1 << 255) - 1)
    x = _recover_x(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


_BASE_Y = 4 * pow(5, _P - 2, _P) % _P
_BASE_X = _recover_x(_BASE_Y, 0)
BASE = (_BASE_X, _BASE_Y, 1, _BASE_X * _BASE_Y % _P)


def ed25519_verify(public: bytes, message: bytes, signature: bytes) -> bool:
    """RFC 8032 section 5.1.7: [S]B == R + [H(R || A || M)]A."""
    if len(public) != 32 or len(signature) != 64:
        return False
    a, r = _decode(public), _decode(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if a is None or r is None or s >= _Q:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), "little") % _Q
    return _same(_mul(s, BASE), _add(r, _mul(h, a)))


# ---------------------------------------------------------------------------------- the key
def _b64d(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise LicenseError("the key is not valid base64") from None


def parse(key: str) -> dict:
    """Check the signature and the shape of a key and return its payload. Raises LicenseError with a
    plain reason. An expired key still parses: ask `expired(lic)`."""
    key = "".join(str(key or "").split())
    parts = key.split(".")
    if len(parts) != 3 or parts[0] != "KI1" or not parts[1] or not parts[2]:
        raise LicenseError("this is not a Knowledge Index key (it must look like KI1.<payload>.<signature>)")
    if not ed25519_verify(PUBLIC_KEY, f"KI1.{parts[1]}".encode("ascii", "replace"), _b64d(parts[2])):
        raise LicenseError("the signature does not match: the key is damaged or not issued by Knowledge Index")
    try:
        lic = json.loads(_b64d(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise LicenseError("the key holds no readable data") from None
    if not isinstance(lic, dict) or lic.get("v") != 1:
        raise LicenseError("this key has a version that this server does not know (update Knowledge Index)")
    addons = lic.get("addons")
    if addons != "all" and not (isinstance(addons, list) and all(isinstance(a, str) for a in addons)):
        raise LicenseError("the key lists no add-ons")
    try:
        datetime.date.fromisoformat(str(lic.get("expires")))
    except ValueError:
        raise LicenseError("the key has no expiry date") from None
    lic["holder"] = str(lic.get("holder") or "")
    return lic


def expired(lic: dict, today: datetime.date | None = None) -> bool:
    return (today or datetime.date.today()) > datetime.date.fromisoformat(str(lic["expires"]))


def covers(lic: dict, addon: str) -> bool:
    return lic.get("addons") == "all" or addon in (lic.get("addons") or [])


# ---------------------------------------------------------------------------------- storage
def _pg() -> bool:
    return bool(os.environ.get("KI_DATABASE_URL", "").strip())


def _file(name: str) -> str:
    return os.path.join(str(paths.data_home()), "license.txt" if name == "license" else f"{name}.txt")


def _read(name: str) -> str | None:
    if _pg():
        import pg_state
        with pg_state.session() as db:
            row = db.execute("SELECT value FROM settings WHERE key = %s", (name,)).fetchone()
        return row[0] if row else None
    try:
        with open(_file(name), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _write(name: str, value: str | None) -> None:
    if _pg():
        import pg_state
        with pg_state.session() as db:
            if value is None:
                db.execute("DELETE FROM settings WHERE key = %s", (name,))
            else:
                db.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) "
                           "DO UPDATE SET value = EXCLUDED.value", (name, value))
    else:
        path = _file(name)
        if value is None:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(value + "\n")
            os.replace(tmp, path)
    _forget()


_cache: dict = {}
_lock = threading.Lock()


def _forget() -> None:
    with _lock:
        _cache.clear()


def _stored() -> tuple[str | None, str | None, str]:
    """(key, personal JSON, where the key comes from), cached for TTL seconds. A database that is down
    leaves the last values read."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get("v")
        if hit and now - hit[0] < TTL:
            return hit[1]
    env = os.environ.get("KI_LICENSE", "").strip()
    try:
        value = (env or _read("license"), _read("license_personal"), "env" if env else "stored")
    except OSError:
        with _lock:
            hit = _cache.get("v")
        return hit[1] if hit else (env or None, None, "env" if env else "stored")
    with _lock:
        _cache["v"] = (now, value)
    return value


# ---------------------------------------------------------------------------------- the state of an install
def status() -> dict:
    """What this install has: {"state": "none" | "valid" | "expired" | "invalid", "personal": {...} | None,
    "holder", "addons", "expires", "id", "source", "error"}. `personal` is set next to any state."""
    key, personal_raw, source = _stored()
    try:
        personal = json.loads(personal_raw) if personal_raw else None
        personal = personal if isinstance(personal, dict) and personal.get("name") else None
    except ValueError:
        personal = None
    out = {"state": "none", "personal": personal, "holder": "", "addons": [], "expires": "", "id": "",
           "source": source if key else "", "error": ""}
    if not key:
        return out
    try:
        lic = parse(key)
    except LicenseError as e:
        return {**out, "state": "invalid", "error": str(e)}
    return {**out, "state": "expired" if expired(lic) else "valid", "holder": lic["holder"],
            "addons": lic["addons"], "expires": str(lic["expires"]), "id": str(lic.get("id", ""))}


def _covers(st: dict, addon: str) -> bool:
    return st["state"] in ("valid", "expired") and (st["addons"] == "all" or addon in st["addons"])


NEED = ("a license: paste a key in /admin (Settings, License) or run `ki license set <key>`; for personal, "
        f"non-commercial use declare it there (`ki license personal \"<your name>\"`). Keys: {PRICING_URL}")


def refusal(addon: str, switching_on: bool = True) -> str | None:
    """Why a BSL add-on may not be used, or None. `switching_on`: a person turns it on now (an expired
    license is refused). False: it is already on and loads at start (an expired license keeps it loading)."""
    st = status()
    if st["personal"]:
        return None
    if _covers(st, addon) and (st["state"] == "valid" or not switching_on):
        return None
    if st["state"] == "expired" and _covers(st, addon):
        return f"{addon}: the license of {st['holder']} expired on {st['expires']}. Renew it: {PRICING_URL}"
    if st["state"] == "valid":
        return f"{addon}: the license of {st['holder']} does not cover this add-on. Keys: {PRICING_URL}"
    if st["state"] == "invalid":
        return f"{addon}: the stored key is not usable ({st['error']}). Needs {NEED}"
    return f"{addon} needs {NEED}"


def set_key(key: str) -> dict:
    """Store a key after it checks out. Raises LicenseError for a bad or expired one."""
    key = "".join(str(key or "").split())
    lic = parse(key)
    if expired(lic):
        raise LicenseError(f"this key expired on {lic['expires']}")
    _write("license", key)
    return status()


def clear() -> None:
    _write("license", None)
    _write("license_personal", None)


def set_personal(name: str) -> dict:
    name = " ".join(str(name or "").split())[:120]
    if not name:
        raise LicenseError("give your name")
    _write("license_personal", json.dumps({"name": name, "date": datetime.date.today().isoformat()}))
    return status()


def describe(st: dict | None = None) -> str:
    st = st or status()
    lines = []
    if st["state"] in ("valid", "expired"):
        what = "all add-ons" if st["addons"] == "all" else ", ".join(st["addons"])
        lines.append(f"license: {st['state']}, holder {st['holder']}, {what}, "
                     f"{'expired' if st['state'] == 'expired' else 'expires'} {st['expires']}")
    elif st["state"] == "invalid":
        lines.append(f"license: not usable ({st['error']})")
    else:
        lines.append("license: none")
    if st["personal"]:
        lines.append(f"personal use declared by {st['personal']['name']} on {st['personal'].get('date', '?')}")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    cmd = argv[:1] or ["show"]
    try:
        if cmd == ["show"]:
            print(describe())
        elif cmd == ["set"] and len(argv) == 2:
            print(describe(set_key(argv[1])))
        elif cmd == ["clear"]:
            clear()
            print("license and personal-use declaration removed")
        elif cmd == ["personal"] and len(argv) == 2:
            print(describe(set_personal(argv[1])))
        else:
            print('usage: ki license set <key> | show | clear | personal "<name>"', file=sys.stderr)
            return 1
    except LicenseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
