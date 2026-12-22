"""`_meta["ki/provenance"]` version 1 is a contract: what a consumer may rely on, frozen by tests.

Gateways and firewalls in front of AI agents read this field by rules. So the field set of version 1 is
written down three times, and the three must agree with each other and with what the code sends:

* the normative page `docs/provenance-contract.md` (its table "Fields"),
* the JSON Schema `docs/public/schemas/ki-provenance-v1.schema.json` (served on the site),
* the golden list `GOLDEN` below: the names, the JSON types and the closed enumerations of version 1.

What fails here and why:
* A field of `GOLDEN` the code no longer sends, or sends with another type: "this breaks ki/provenance
  version 1: bump the version or keep the field". A rename is a removal plus an addition.
* A field the code sends that the page and the schema do not both name: "add the field to
  docs/provenance-contract.md and to the schema". Once both name it the addition is legal (optional fields
  may be added inside version 1); add it to `GOLDEN` too, so it is frozen from then on.
* An answer that does not validate against the schema: the raw answers of `examples/provenance-poc/`, the
  answers of an exhaustive fixture here, and every answer the provenance tests of the other modules make
  (`test_provenance`, `test_provenance_ledger`, `test_file_info`: each value of the argument `provenance`,
  `file_info`, the file backend and the Postgres code search).
* The receipt: `provenance_sha256` recomputed by the canonical rule of the page alone, with a serialiser
  written here from that rule, not with `json.dumps`.

No new dependency: `_validate` is a validator for the subset of JSON Schema the schema file uses.
"""
from __future__ import annotations

import copy
import glob
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import _kitest  # noqa: F401  (bin/ on the path)

import code_guard
import ki_core

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCHEMA_PATH = os.path.join(ROOT, "docs", "public", "schemas", "ki-provenance-v1.schema.json")
PAGE_PATH = os.path.join(ROOT, "docs", "provenance-contract.md")
POC_ANSWERS = os.path.join(ROOT, "examples", "provenance-poc", "answers")

BREAKS = "this breaks ki/provenance version 1: bump the version or keep the field"
ADD = "add the field to docs/provenance-contract.md and to the schema"

# Version 1, frozen: every field a consumer may rely on, with its JSON types. A path names a field by its
# place: `sources[].git.signer` is `signer` inside `git` of an entry of `sources`.
_COMMIT = {"commit": {"string"}, "date": {"string"}, "author": {"string"}, "author_email": {"string"},
           "signature": {"string"}, "signer": {"string"}, "signer_fingerprint": {"string"}}
GOLDEN: dict[str, set[str]] = {
    "version": {"integer"}, "coverage": {"string"}, "note": {"string"},
    "projects": {"array"}, "projects[].project": {"string"}, "projects[].channel": {"string"},
    "projects[].remote": {"string"}, "projects[].branch": {"string"}, "projects[].commit": {"string"},
    "sources": {"array"}, "sources[].project": {"string", "null"}, "sources[].path": {"string"},
    "sources[].line": {"integer", "null"}, "sources[].kind": {"string"}, "sources[].collection": {"string"},
    "sources[].git": {"object"}, **{f"sources[].git.{k}": t for k, t in _COMMIT.items()},
    "sources[].git.state": {"string"},
    "sources[].blame": {"object"}, **{f"sources[].blame.{k}": t for k, t in _COMMIT.items()},
    "sources[].blame.committed": {"boolean"},
    "sources[].file": {"object"}, "sources[].file.size": {"integer"}, "sources[].file.modified": {"string"},
    "sources[].file.sha256": {"string"},
    "sources_cut": {"boolean"}, "files_cut": {"boolean"},
    "index": {"object"}, "index.ki": {"string"}, "index.built": {"string"},
}
# Closed enumerations of version 1: no value is added or removed inside the version.
CLOSED = {
    "version": {1},
    "sources[].git.signature": {"good", "good-untrusted", "bad", "expired", "expired-key", "revoked-key",
                                "cannot-check", "none"},
    "sources[].blame.signature": {"good", "good-untrusted", "bad", "expired", "expired-key", "revoked-key",
                                  "cannot-check", "none"},
    "sources_cut": {True}, "files_cut": {True}, "sources[].blame.committed": {False},
}
# Open enumerations: the values version 1 sends today. A new value may come; a consumer treats it as the
# least trusted case. Listed so a value the code starts to send is also named on the page.
OPEN = {
    "coverage": {"complete", "partial", "code-sites", "none"},
    "projects[].channel": {"git", "local"},
    "sources[].kind": {"code", "doc"},
    "sources[].git.state": {"modified", "untracked"},
}


# --- a validator for the subset of JSON Schema (draft 2020-12) that the schema file uses ----------------

_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _json_type(value) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    for name, kind in _TYPES.items():
        if isinstance(value, kind):
            return name
    return type(value).__name__


def _resolve(root: dict, node: dict) -> dict:
    while "$ref" in node:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            raise ValueError(f"only local $ref: {ref}")
        node = root
        for part in ref[2:].split("/"):
            node = node[part]
    return node


KNOWN_KEYWORDS = {"$schema", "$id", "$ref", "$defs", "title", "description", "examples", "type", "const", "enum",
                  "pattern", "minimum", "required", "properties", "additionalProperties", "items",
                  "dependentRequired"}


def _validate(root: dict, node: dict, value, where: str = "$") -> list[str]:
    node = _resolve(root, node)
    unknown = set(node) - KNOWN_KEYWORDS
    if unknown:
        raise ValueError(f"{where}: the test validator does not know {sorted(unknown)}")
    errors = []
    kinds = node.get("type")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else kinds
        have = _json_type(value)
        if have not in kinds and not (have == "integer" and "number" in kinds):
            return [f"{where}: {have} is not {kinds}"]
    if "const" in node and (value != node["const"] or type(value) is not type(node["const"])):
        errors.append(f"{where}: {value!r} is not {node['const']!r}")
    if "enum" in node and value not in node["enum"]:
        errors.append(f"{where}: {value!r} is not one of {node['enum']}")
    if "pattern" in node and isinstance(value, str) and not re.search(node["pattern"], value):
        errors.append(f"{where}: {value!r} does not match {node['pattern']}")
    if "minimum" in node and _json_type(value) == "integer" and value < node["minimum"]:
        errors.append(f"{where}: {value} < {node['minimum']}")
    if isinstance(value, dict):
        for key in node.get("required", []):
            if key not in value:
                errors.append(f"{where}: {key} is required")
        for key, needs in node.get("dependentRequired", {}).items():
            if key in value:
                errors += [f"{where}: {n} is required with {key}" for n in needs if n not in value]
        props = node.get("properties", {})
        for key, sub in value.items():
            if key in props:
                errors += _validate(root, props[key], sub, f"{where}.{key}")
            elif node.get("additionalProperties", True) is False:
                errors.append(f"{where}: {key} is not allowed")
            elif isinstance(node.get("additionalProperties"), dict):
                errors += _validate(root, node["additionalProperties"], sub, f"{where}.{key}")
    if isinstance(value, list) and "items" in node:
        for i, sub in enumerate(value):
            errors += _validate(root, node["items"], sub, f"{where}[{i}]")
    return errors


def _schema() -> dict:
    with open(SCHEMA_PATH, encoding="utf-8") as f:
        return json.load(f)


def _schema_fields(root: dict) -> set[str]:
    """Every field path the schema names (properties, through items and $ref)."""
    out: set[str] = set()

    def walk(node: dict, prefix: str) -> None:
        node = _resolve(root, node)
        if "items" in node:
            walk(node["items"], prefix + "[]")
        for key, sub in node.get("properties", {}).items():
            path = f"{prefix}.{key}" if prefix else key
            out.add(path)
            walk(sub, path)
    walk(root, "")
    return out


def _page_fields() -> set[str]:
    """The field paths of the table under "## Fields" of the contract page."""
    with open(PAGE_PATH, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"^## Fields\n(.*?)(?=^##+ )", text, re.S | re.M)
    if not m:
        raise AssertionError("docs/provenance-contract.md has no section '## Fields'")
    return set(re.findall(r"^\| `([a-z0-9_]+(?:\[\])?(?:\.[a-z0-9_]+(?:\[\])?)*)` \|", m.group(1), re.M))


def _emitted(facts: dict) -> dict[str, set[str]]:
    """field path -> the JSON types it has in one answer."""
    out: dict[str, set[str]] = {}

    def walk(value, prefix: str) -> None:
        if isinstance(value, dict):
            for key, sub in value.items():
                path = f"{prefix}.{key}" if prefix else key
                out.setdefault(path, set()).add(_json_type(sub))
                walk(sub, path)
        elif isinstance(value, list):
            for sub in value:
                walk(sub, prefix + "[]")
    walk(facts, "")
    return out


def _values(facts: dict, path: str) -> list:
    """The values of one field path in one answer."""
    found = [facts]
    for part in path.split("."):
        many = part.endswith("[]")
        key = part[:-2] if many else part
        nxt = []
        for node in found:
            if isinstance(node, dict) and key in node:
                nxt += node[key] if many and isinstance(node[key], list) else [node[key]]
        found = nxt
    return found


# --- an exhaustive fixture: one real git checkout that makes the code send every field of version 1 -----

def _git(folder: str, *argv: str, name: str = "Ann Dev", email: str = "ann@example.com") -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_AUTHOR_DATE": "2026-12-01T10:00:00+02:00", "GIT_COMMITTER_DATE": "2026-12-01T10:00:00+02:00"}
    return subprocess.run(["git", "-C", folder, "-c", f"user.name={name}", "-c", f"user.email={email}",
                           "-c", "commit.gpgsign=false", *argv], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


HEAD_SHA = "1" * 40
BLOCKS = [{"name": "shop-api", "git": "https://bot:s3cret@git.example.com/shop/api.git", "branch": "main"},
          {"name": "shop-web", "code": ["/srv/code/web/src"]},
          {"name": "billing", "git": "git@git.example.com:shop/billing.git"}]
HEADS = (f"git https://bot:s3cret@git.example.com/shop/api.git main {HEAD_SHA}\n"
         f"/srv/code/web {'2' * 40}\n")


class Fixture(unittest.TestCase):
    """Builds the checkout once per test: Order.php with an unsigned and a signed commit and a local edit,
    New.php that git never saw."""

    signed = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        repo = os.path.join(self.tmp.name, "api")
        app = os.path.join(repo, "app")
        os.makedirs(app)
        order = os.path.join(app, "Order.php")
        with open(order, "w") as f:
            f.write("<?php\nclass Order {}\n")
        _git(repo, "init", "-q")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "order")
        with open(order, "a") as f:
            f.write("// signed line\n")
        if shutil.which("ssh-keygen"):
            key = os.path.join(self.tmp.name, "key")
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "bot", "-f", key], check=True)
            allowed = os.path.join(self.tmp.name, "allowed")
            with open(key + ".pub") as f, open(allowed, "w") as out:
                out.write("bot@example.com " + " ".join(f.read().split()[:2]) + "\n")
            _git(repo, "config", "gpg.format", "ssh")
            _git(repo, "config", "user.signingkey", key + ".pub")
            _git(repo, "config", "gpg.ssh.allowedSignersFile", allowed)
            _git(repo, "commit", "-q", "-S", "-am", "signed", name="Merge Bot", email="bot@example.com")
            self.signed = True
        else:
            _git(repo, "commit", "-q", "-am", "unsigned")
        with open(order, "a") as f:
            f.write("// local edit\n")                    # line 4: in no commit; the file is `modified`
        with open(os.path.join(app, "New.php"), "w") as f:
            f.write("<?php\n")                            # `untracked`
        roots = {"shop-api": [("app", app)]}
        for p in (mock.patch.object(ki_core, "PROJECTS", {b["name"]: [] for b in BLOCKS} | {"orphan": []}),
                  mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: BLOCKS),
                  mock.patch.object(ki_core, "_heads_text", lambda: HEADS),
                  mock.patch.object(ki_core, "_last_build_lines", lambda: ["2026-12-15 08:00:00 exit=0 41s"]),
                  mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots})):
            p.start()
        self.addCleanup(mock.patch.stopall)
        ki_core._PROVENANCE_CACHE.clear()

    TEXT = ("[projects: shop-web]\n"
            "shop-api:app/Order.php:2: class Order {}\n"
            "shop-api:app/Order.php:3: // signed line\n"
            "shop-api:app/Order.php:4: // local edit\n"
            "shop-api:app/New.php:1: <?php\n"
            "shop-api:app/Order.php\n"
            "billing:src/Invoice.php:9: x\n"
            "orphan:src/X.php:1: x\n")

    def answers(self) -> list[dict]:
        """One answer per branch of ki_core.provenance."""
        got = [ki_core.provenance(self.TEXT, want="all")]
        with mock.patch.object(ki_core, "PROVENANCE_SOURCES_MAX", 1), \
                mock.patch.object(ki_core, "PROVENANCE_BLAME_LINES_MAX", 0):
            got.append(ki_core.provenance(self.TEXT, want="blame"))              # sources_cut, files_cut
        with mock.patch.object(code_guard, "source_allowed", lambda: False):
            got.append(ki_core.provenance(self.TEXT, want="all"))                # no source access
        led = ki_core.new_ledger()
        led["tools"] = {"docs_get"}
        led["rows"] = [{"project": None, "path": "guides/server.md", "line": None, "kind": "doc", "_coll": "ki"},
                       {"project": "shop-api", "path": "app/Order.php", "line": 2, "kind": "code"}]
        got.append(ki_core.provenance("x", None, "git", led))                    # complete, a doc of no project
        part = ki_core.new_ledger()
        part["tools"] = {"some_addon_tool"}
        got.append(ki_core.provenance(self.TEXT, None, None, part))              # partial
        paged = ki_core.new_ledger()
        paged["paged"] = True
        got.append(ki_core.provenance("[projects: shop-api]\nshop-api:app/Order.php:2: x", None, None, paged))
        for want in ("git", "blame", "file", "index", "git,file"):
            got.append(ki_core.provenance(self.TEXT, want=want))
        return [g for g in got if g is not None]


class Schema(unittest.TestCase):
    def test_the_schema_is_draft_2020_12_with_a_stable_address(self):
        root = _schema()
        self.assertEqual(root["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(root["$id"], "https://knowledge-index.sereda.lv/schemas/ki-provenance-v1.schema.json")
        _validate(root, root, {"version": 1, "coverage": "complete", "projects": [], "sources": []})  # knows every keyword

    def test_every_raw_answer_of_the_example_validates(self):
        files = sorted(glob.glob(os.path.join(POC_ANSWERS, "*.json")))
        self.assertEqual(len(files), 11)
        root = _schema()
        for path in files:
            with open(path, encoding="utf-8") as f:
                facts = json.load(f)["response"]["result"]["_meta"]["ki/provenance"]
            self.assertEqual(_validate(root, root, facts), [], os.path.basename(path))

    def test_an_added_optional_field_keeps_an_answer_valid(self):
        root = _schema()
        facts = {"version": 1, "coverage": "complete", "future": {"x": 1},
                 "projects": [{"project": "a", "channel": "archive", "future": 1}],
                 "sources": [{"project": "a", "path": "x.py", "line": 1, "kind": "data", "future": True,
                              "git": {"commit": "a" * 40, "date": "2026-12-01T10:00:00+02:00", "signature": "none",
                                      "future": 1, "state": "deleted"},
                              "blame": {"committed": False, "future": 1},
                              "file": {"size": 1, "modified": "2026-12-01T10:00:00Z", "future": 1}}],
                 "index": {"ki": "9.9.9", "future": 1}}
        self.assertEqual(_validate(root, root, facts), [])

    def test_a_closed_value_and_a_wrong_type_are_refused(self):
        root = _schema()
        base = {"version": 1, "coverage": "complete", "projects": [],
                "sources": [{"project": "a", "path": "x.py", "line": 1, "kind": "code",
                             "git": {"commit": "a" * 40, "date": "2026-12-01T10:00:00+02:00", "signature": "none"}}]}
        self.assertEqual(_validate(root, root, base), [])
        for bad in ({"version": 2}, {"sources": [{**base["sources"][0], "git": {**base["sources"][0]["git"],
                                                                                 "signature": "trusted"}}]},
                    {"sources": [{**base["sources"][0], "line": "1"}]}, {"projects": [{"channel": "git"}]}):
            self.assertNotEqual(_validate(root, root, {**base, **bad}), [], bad)


class Exhaustive(Fixture):
    def test_every_answer_validates(self):
        root = _schema()
        for facts in self.answers():
            self.assertEqual(_validate(root, root, facts), [], json.dumps(facts)[:400])

    def test_the_freeze_nothing_removed_renamed_or_retyped(self):
        seen: dict[str, set[str]] = {}
        for facts in self.answers():
            for path, kinds in _emitted(facts).items():
                seen.setdefault(path, set()).update(kinds)
        need = dict(GOLDEN)
        if not self.signed:     # no ssh-keygen here: the signer fields cannot be made
            for k in [k for k in need if k.endswith(("signer", "signer_fingerprint"))]:
                need.pop(k)
        for path, kinds in need.items():
            self.assertTrue(path in seen, f"{path} is no longer sent: {BREAKS}")
            self.assertLessEqual(seen[path], kinds, f"{path} is sent as {seen[path]}, not {kinds}: {BREAKS}")
        named = _schema_fields(_schema()) & _page_fields()
        for path in seen:
            self.assertTrue(path in GOLDEN or path in named, f"{path} is new: {ADD}")

    def test_the_closed_and_open_values(self):
        answers = self.answers()
        for path, allowed in CLOSED.items():
            for facts in answers:
                for v in _values(facts, path):
                    self.assertIn(v, allowed, f"{path} = {v!r}: {BREAKS}")
        for path, known in OPEN.items():
            for facts in answers:
                for v in _values(facts, path):
                    self.assertIn(v, known, f"{path} = {v!r} is a new value: name it on the page and in the schema")
        # the code's own table of git signature states is the closed set, plus `cannot-check` for any other
        sent = set(ki_core._GIT_SIGNATURE.values()) | {"cannot-check"}
        self.assertEqual(sent, CLOSED["sources[].git.signature"], BREAKS)
        self.assertEqual(set(_schema()["$defs"]["signature"]["enum"]), CLOSED["sources[].git.signature"])

    def test_the_fixture_reaches_each_case(self):
        full = self.answers()[0]
        by = {(s["path"], s["line"]): s for s in full["sources"]}
        self.assertEqual(by[("app/New.php", 1)]["git"], {"state": "untracked"})
        self.assertEqual(by[("app/Order.php", 4)]["blame"], {"committed": False})
        self.assertEqual(by[("app/Order.php", 2)]["git"]["state"], "modified")
        self.assertEqual(by[("src/X.php", 1)]["project"], "orphan")
        self.assertEqual(next(p for p in full["projects"] if p["project"] == "orphan"), {"project": "orphan"})
        if self.signed:
            self.assertEqual(by[("app/Order.php", 3)]["blame"]["signature"], "good")
            self.assertEqual(by[("app/Order.php", 2)]["blame"]["signature"], "none")

    def test_order_uniqueness_and_projects_of_sources(self):
        for facts in self.answers():
            names = [p["project"] for p in facts["projects"]]
            self.assertEqual(names, sorted(names))
            self.assertEqual(len(names), len(set(names)))
            keys = [(s["project"], s["path"], s["line"], s["kind"]) for s in facts["sources"]]
            self.assertEqual(len(keys), len(set(keys)))
            for s in facts["sources"]:
                if s["project"] is not None:
                    self.assertIn(s["project"], names)
                if "collection" in s:
                    self.assertEqual((s["project"], s["kind"]), (None, "doc"))


class Agreement(unittest.TestCase):
    def test_the_page_the_schema_and_the_golden_list_name_the_same_fields(self):
        schema, page = _schema_fields(_schema()), _page_fields()
        self.assertEqual(schema - page, set(), f"named in the schema, not on the page: {ADD}")
        self.assertEqual(page - schema, set(), f"named on the page, not in the schema: {ADD}")
        self.assertEqual(set(GOLDEN) - schema, set(), f"a version 1 field left the schema and the page: {BREAKS}")

    def test_the_page_names_every_open_and_closed_value(self):
        with open(PAGE_PATH, encoding="utf-8") as f:
            text = f.read()
        for values in [*OPEN.values(), CLOSED["sources[].git.signature"]]:
            for v in values:
                self.assertIn(f"`{v}`", text)


class OtherFixtures(unittest.TestCase):
    """Every answer the provenance tests of the other modules make validates, and sends no field the
    contract does not name."""

    MODULES = ("test_provenance", "test_provenance_ledger", "test_file_info")

    def test_their_answers_validate(self):
        made: list[dict] = []
        real = ki_core.provenance

        def spy(*args, **kwargs):
            out = real(*args, **kwargs)
            if out is not None:
                made.append(copy.deepcopy(out))
            return out
        suite = unittest.defaultTestLoader.loadTestsFromNames(self.MODULES)
        with mock.patch.object(ki_core, "provenance", spy):
            result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertTrue(result.wasSuccessful(), [str(t) for t, _ in result.failures + result.errors])
        self.assertGreater(len(made), 50)
        root = _schema()
        named = _schema_fields(root) & _page_fields()
        for facts in made:
            self.assertEqual(_validate(root, root, facts), [], json.dumps(facts)[:400])
            for path in _emitted(facts):
                self.assertTrue(path in GOLDEN or path in named, f"{path} is new: {ADD}")
        seen = {f["coverage"] for f in made}
        self.assertLessEqual({"complete", "partial", "code-sites", "none"}, seen)
        self.assertTrue(any("index" in f for f in made))
        self.assertTrue(any("blame" in s for f in made for s in f["sources"]))
        self.assertTrue(any("file" in s for f in made for s in f["sources"]))


# --- the receipt: provenance_sha256 from the documented canonical form alone ------------------------------

def _canonical(value) -> str:
    """The canonical form as docs/provenance-contract.md writes it, implemented from the page, not from
    json.dumps: objects with keys in code point order, no whitespace, strings with `"` `\\` and the control
    characters U+0000-U+001F escaped (short forms \\b \\f \\n \\r \\t, else \\u00xx in lowercase hex), every
    other character as itself, integers in plain decimal, true, false, null."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        short = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
        return '"' + "".join(short.get(c) or (f"\\u{ord(c):04x}" if ord(c) < 0x20 else c) for c in value) + '"'
    if isinstance(value, list):
        return "[" + ",".join(_canonical(v) for v in value) + "]"
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: [ord(c) for c in k])
        return "{" + ",".join(_canonical(k) + ":" + _canonical(value[k]) for k in keys) + "}"
    raise TypeError(f"no {type(value).__name__} in version 1")


class Receipt(unittest.TestCase):
    def test_provenance_sha256_follows_the_documented_rule(self):
        facts = {"version": 1, "coverage": "complete",
                 "projects": [{"project": "shop-api", "channel": "git", "remote": "https://git.example.com/a.git"}],
                 "sources": [{"project": "shop-api", "path": "app/Örder.php", "line": 12, "kind": "code",
                              "git": {"commit": "a" * 40, "date": "2026-12-01T10:00:00+02:00",
                                      "author": 'Ann "Q" \\ Dév \u2028 \U0001F600 \x01\x7f\t',
                                      "author_email": "ann@example.com", "signature": "none"},
                              "file": {"size": 9007199254740991, "modified": "2026-12-01T08:00:00Z"}},
                             {"project": None, "path": "z.md", "line": None, "kind": "doc", "collection": "ki"}],
                 "sources_cut": True}
        result = {"content": [{"type": "text", "text": "x"}], "isError": False,
                  "_meta": {ki_core.PROVENANCE_KEY: facts}}
        with mock.patch.dict(os.environ, {"KI_RECEIPT_KEY": "k" * 40}):
            out = ki_core.finish_result(result, "code_grep", "x")
            self.assertEqual(ki_core.receipt_check(out), "ok")
        want = hashlib.sha256(_canonical(facts).encode("utf-8")).hexdigest()
        self.assertEqual(out["_meta"][ki_core.RECEIPT_KEY]["provenance_sha256"], want)
        # the same value after a trip through JSON with another key order and spacing
        again = json.loads(json.dumps(facts, indent=3, ensure_ascii=True))
        self.assertEqual(hashlib.sha256(_canonical(again).encode("utf-8")).hexdigest(), want)


if __name__ == "__main__":
    unittest.main()
