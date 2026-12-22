#!/usr/bin/env python3
"""addons/scip/link_scip.py (paid add-on `scip`): decode a SCIP index, map its symbols to graph nodes, add calls."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from _kitest import BIN

import link_scip

LINK_SCIP = link_scip.__file__


# --- a tiny protobuf encoder for the fixture ---------------------------------------------------
def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def field(num: int, value) -> bytes:
    if isinstance(value, int):
        return varint(num << 3) + varint(value)
    if isinstance(value, str):
        value = value.encode()
    return varint(num << 3 | 2) + varint(len(value)) + value


def packed(num: int, ints: list[int]) -> bytes:
    return field(num, b"".join(varint(i) for i in ints))


def occurrence(symbol: str, rng: list[int], roles: int = 0, enclosing: list[int] | None = None,
               unpacked: bool = False) -> bytes:
    body = b"".join(field(1, i) for i in rng) if unpacked else packed(1, rng)
    body += field(2, symbol) + (field(3, roles) if roles else b"")
    return body + (packed(7, enclosing) if enclosing else b"")


def typed_occurrence(symbol: str, rng: list[int], roles: int = 0, enclosing: list[int] | None = None) -> bytes:
    """The same occurrence with the typed ranges of the current schema (fields 8-11), not the packed ones."""
    def msg(r: list[int]) -> bytes:
        return b"".join(field(i + 1, v) for i, v in enumerate(r) if v)
    body = field(8 if len(rng) == 3 else 9, msg(rng)) + field(2, symbol) + (field(3, roles) if roles else b"")
    if enclosing:
        body += field(10 if len(enclosing) == 3 else 11, msg(enclosing))
    return body


def info(symbol: str, implements: list[str] = ()) -> bytes:
    """A SymbolInformation; each `implements` target is a Relationship with is_implementation set."""
    rels = b"".join(field(4, field(1, t) + field(3, 1)) for t in implements)
    return field(1, symbol) + rels + field(6, symbol.split("/")[-1])


def document(path: str, occs: list[bytes], symbols: list[str], infos: list[bytes] = ()) -> bytes:
    body = field(4, "php") + field(1, path) + b"".join(field(2, o) for o in occs)
    body += b"".join(field(3, field(1, s) + field(6, s.split("#")[-1])) for s in symbols)
    return body + b"".join(field(3, i) for i in infos) + field(5, "the file text is never read")


def index(docs: list[bytes]) -> bytes:
    meta = field(1, 0) + field(2, field(1, "scip-php") + field(2, "0.0.2")) + field(3, "file:///app")
    return field(1, meta) + b"".join(field(2, d) for d in docs) + field(3, field(1, "php . . Ext#x()."))


P = "scip-php composer app 1.0 "
ESCROW, CHARGE, OTHER = P + "App/Services/Escrow#", P + "App/Services/Escrow#charge().", P + "App/Services/Escrow#other()."
BOOK, AMOUNT = P + "App/Contracts/Payouts#book().", P + "App/Models/Rental#amount()."
GHOST = P + "App/Services/Ghost#haunt()."       # defined in a file the graph does not have
VENDOR = P + "Illuminate/Support/Collection#map()."   # never defined in the index


def fixture(root: str = "") -> bytes:
    escrow = document(root + "app/Services/Escrow.php", [
        occurrence(ESCROW, [5, 6, 12], 1),
        occurrence(CHARGE, [9, 20, 26], 1, enclosing=[9, 4, 13, 5]),
        occurrence(BOOK, [11, 24, 28]),                      # $this->payouts->book()  -> new edge
        occurrence(AMOUNT, [12, 24, 30], unpacked=True),     # $rental->amount(), already in the graph
        occurrence(VENDOR, [12, 40, 43]),                    # vendor method: does not map
        occurrence(GHOST, [12, 50, 55]),                     # defined only in an unmapped file
        occurrence(OTHER, [15, 20, 25], 1),                  # no enclosing range: falls back to the line
        occurrence(BOOK, [16, 8, 12]),                       # inside other() -> new edge
        occurrence(CHARGE, [17, 8, 14]),                     # other() -> charge(): the graph has it
        occurrence("local 3", [17, 2, 6]),
    ], [ESCROW, CHARGE, OTHER])
    payouts = document(root + "app/Contracts/Payouts.php", [occurrence(BOOK, [6, 20, 24], 1)], [BOOK])
    rental = document(root + "app/Models/Rental.php", [occurrence(AMOUNT, [8, 20, 26], 1)], [AMOUNT])
    ghost = document(root + "app/Services/Ghost.php", [occurrence(GHOST, [3, 20, 25], 1)], [GHOST])
    return index([escrow, payouts, rental, ghost])


def n(nid, label, typ, f, line, repo="api"):
    return {"id": nid, "label": label, "type": typ, "source_file": f, "source_location": f"L{line}", "repo": repo}


def sample_graph() -> dict:
    return {"directed": False, "nodes": [
        n("e", "Escrow", "service", "app/Services/Escrow.php", 6),
        n("e.charge", ".charge()", "method", "app/Services/Escrow.php", 10),
        n("e.other", ".other()", "method", "app/Services/Escrow.php", 16),
        n("p.book", ".book()", "method", "app/Contracts/Payouts.php", 7),
        n("r.amount", ".amount()", "method", "app/Models/Rental.php", 9),
        n("w.book", ".book()", "method", "app/Contracts/Payouts.php", 7, repo="web"),   # other project
    ], "links": [{"relation": "calls", "confidence": "EXTRACTED", "source": "e.other", "target": "e.charge"},
                  {"relation": "calls", "confidence": "INFERRED", "source": "r.amount", "target": "e.charge"}]}


class Decode(unittest.TestCase):
    def test_documents_occurrences_and_symbols(self):
        docs = link_scip.decode(fixture())
        self.assertEqual([d["path"] for d in docs], ["app/Services/Escrow.php", "app/Contracts/Payouts.php",
                                                     "app/Models/Rental.php", "app/Services/Ghost.php"])
        occ = docs[0]["occurrences"]
        self.assertEqual(occ[1], {"range": [9, 20, 26], "symbol": CHARGE, "roles": 1, "enclosing": [9, 4, 13, 5]})
        self.assertEqual(occ[3]["range"], [12, 24, 30])      # unpacked repeated int32
        self.assertEqual(docs[0]["symbols"], [ESCROW, CHARGE, OTHER])

    def test_large_varints_and_truncation(self):
        self.assertEqual(link_scip._varint(varint(300_000), 0), (300_000, 3))
        with self.assertRaises(ValueError):
            link_scip.decode(fixture()[:-3])

    def test_method_names(self):
        self.assertEqual(link_scip.method_name(CHARGE), "charge")
        self.assertEqual(link_scip.method_name(P + "App/X#run(+1)."), "run")
        self.assertEqual(link_scip.method_name("scip-typescript npm web 1.0 src/`api.ts`/fetchAll()."), "fetchAll")
        self.assertIsNone(link_scip.method_name(ESCROW))
        self.assertIsNone(link_scip.method_name(P + "App/X#$limit."))
        self.assertIsNone(link_scip.method_name("local 3"))


class Link(unittest.TestCase):
    def test_calls_mapped_deduped_and_unknown_skipped(self):
        g = sample_graph()
        added = link_scip.link(g, "api", link_scip.decode(fixture()))
        new = [e for e in g["links"] if e.get("_origin") == "ki-scip"]
        self.assertEqual({(e["source"], e["target"]) for e in new}, {("e.charge", "p.book"), ("e.other", "p.book")})
        self.assertEqual(added, 2)
        for e in new:
            self.assertEqual((e["relation"], e["confidence"]), ("calls", "EXTRACTED"))
        self.assertEqual(next(e for e in new if e["source"] == "e.charge")["source_location"], "L12")
        # charge() -> amount() and other() -> charge() are skipped: the graph has an edge between them
        # already (the first one in the other direction), and the graph is undirected

    def test_a_guessed_edge_that_the_index_confirms_becomes_extracted(self):
        """graphify guessed r.amount -- e.charge (INFERRED calls); the index has the call. No second edge:
        the guessed one is marked as confirmed."""
        g = sample_graph()
        self.assertEqual(link_scip.link(g, "api", link_scip.decode(fixture())), 2)   # the count is of new edges
        (edge,) = [e for e in g["links"] if {e["source"], e["target"]} == {"r.amount", "e.charge"}]
        self.assertEqual((edge["relation"], edge["confidence"], edge["confidence_score"]), ("calls", "EXTRACTED", 1.0))
        self.assertEqual(edge["_confirmed_by"], "ki-scip")
        self.assertNotIn("_origin", edge)                    # it is still graphify's edge
        self.assertEqual(edge["source_location"], "L13")     # where the index saw the call

    def test_an_edge_of_another_relation_is_not_touched(self):
        g = sample_graph()
        g["links"].append({"relation": "in_domain", "confidence": "INFERRED", "source": "e.other", "target": "p.book"})
        link_scip.link(g, "api", link_scip.decode(fixture()))
        (edge,) = [e for e in g["links"] if {e["source"], e["target"]} == {"e.other", "p.book"}]
        self.assertEqual((edge["relation"], edge["confidence"]), ("in_domain", "INFERRED"))
        self.assertNotIn("_confirmed_by", edge)

    def test_second_run_adds_nothing(self):
        g = sample_graph()
        docs = link_scip.decode(fixture())
        link_scip.link(g, "api", docs)
        before = len(g["links"])
        self.assertEqual(link_scip.link(g, "api", docs), 0)
        self.assertEqual(len(g["links"]), before)

    def test_other_project_and_rooted_paths(self):
        g = sample_graph()
        self.assertEqual(link_scip.link(g, "nope", link_scip.decode(fixture())), 0)
        # an index rooted one folder higher (`api/app/...`) still maps
        g = sample_graph()
        docs = link_scip.decode(fixture("api/"))
        self.assertTrue(docs[0]["path"].startswith("api/"))
        self.assertEqual(link_scip.link(g, "api", docs), 2)


class Symbols(unittest.TestCase):
    """The symbol grammar of scip.proto (`Symbol`): scheme, package, then descriptors with their suffix."""

    def test_package_and_descriptors(self):
        s = link_scip.parse_symbol("scip-typescript npm @shop/lib 1.2.0 src/`index.ts`/Cart#add().")
        self.assertEqual((s.scheme, s.manager, s.package, s.version), ("scip-typescript", "npm", "@shop/lib", "1.2.0"))
        self.assertEqual(s.descriptors, (("src", "", "namespace"), ("index.ts", "", "namespace"),
                                         ("Cart", "", "type"), ("add", "", "method")))

    def test_escapes(self):
        s = link_scip.parse_symbol("my  scheme . . . x.")          # a double space is a space
        self.assertEqual((s.scheme, s.manager, s.package, s.version), ("my scheme", ".", ".", "."))
        self.assertEqual(s.descriptors, (("x", "", "term"),))
        self.assertEqual(link_scip.parse_symbol("s . . . `a``b`#").descriptors, (("a`b", "", "type"),))

    def test_every_suffix(self):
        last = lambda sym: link_scip.parse_symbol(sym).descriptors[-1]  # noqa: E731
        self.assertEqual(last("semanticdb maven com.acme:shop 1.0 com/acme/Cart#add(+1)."), ("add", "+1", "method"))
        self.assertEqual(last("s . . . a/f().[T]"), ("T", "", "type-parameter"))
        self.assertEqual(last("s . . . a/f().(x)"), ("x", "", "parameter"))
        self.assertEqual(last("scip-python python . 0 `app.jobs`/__init__:"), ("__init__", "", "meta"))
        self.assertEqual(last("rust-analyzer cargo std 1.0 vec!"), ("vec", "", "macro"))
        self.assertEqual(last("s . . . `app.jobs`/"), ("app.jobs", "", "namespace"))

    def test_local_and_broken_symbols_are_none(self):
        for bad in ("local 3", "", "s . .", "s . . . `open", "s . . . a/f(x", "s . . . "):
            with self.subTest(bad=bad):
                self.assertIsNone(link_scip.parse_symbol(bad))

    def test_what_a_symbol_can_map_to(self):
        self.assertEqual(link_scip.target(GO_TOTAL), ("Total", "callable"))
        self.assertEqual(link_scip.target(TS_STORE), ("Store", "type"))
        self.assertEqual(link_scip.target(TS_HANDLER), ("handler", "term"))
        self.assertIsNone(link_scip.target(TS_DISPUTE + "(id)"))         # a parameter is no graph node
        self.assertIsNone(link_scip.target("scip-python python . 0 `app.jobs`/__init__:"))


# --- one project per language, with the symbol shapes each indexer writes -------------------------
TS = "scip-typescript npm . . "
TS_FETCH, TS_DISPUTE = TS + "lib/`api-client.ts`/apiFetch().", TS + "lib/`bookings-api.ts`/fileDispute()."
TS_STORE, TS_SAVE, TS_HANDLER = TS + "lib/`store.ts`/Store#", TS + "lib/`store.ts`/Store#save().", TS + "lib/`store.ts`/handler."
TS_DOG, TS_ANIMAL = TS + "lib/`store.ts`/Dog#", TS + "lib/`store.ts`/Animal#"
PY = "scip-python python . 0 "
PY_RUN, PY_WORKER, PY_START = PY + "`app.jobs`/run().", PY + "`app.worker`/Worker#", PY + "`app.worker`/Worker#start()."
GO = "scip-go gomod github.com/acme/shop v1.2.0 "
GO_PLACE, GO_ORDER, GO_TOTAL = (GO + "`github.com/acme/shop/orders`/Place().", GO + "`github.com/acme/shop/orders`/Order#",
                                GO + "`github.com/acme/shop/orders`/Order#Total().")
JV = "semanticdb maven com.acme:shop 1.0 com/acme/shop/"
JV_RUN, JV_ADD, JV_ADD1, JV_INIT = JV + "Checkout#run().", JV + "Cart#add().", JV + "Cart#add(+1).", JV + "Cart#`<init>`()."


def ts_index(top: str = "web/") -> bytes:
    """scip-typescript, as it wrote renget-web on 2026-11-29: paths from the run folder (`web/...`),
    descriptors from the tsconfig folder, enclosing ranges on definitions, imports with no role."""
    bookings = document(top + "lib/bookings-api.ts", [
        occurrence(TS_FETCH, [0, 9, 17]),                                   # import { apiFetch } at the top
        typed_occurrence(TS_DISPUTE, [390, 22, 33], 1, enclosing=[390, 0, 403, 1]),
        occurrence(TS_DISPUTE + "(id)", [390, 34, 36], 1),
        occurrence(TS_FETCH, [391, 21, 29]),                               # a call
        typed_occurrence(TS_STORE, [392, 10, 15]),                         # a type in a function
        occurrence(TS_SAVE, [393, 4, 8]),
        occurrence(TS_DISPUTE + "(id)", [393, 10, 12]),                    # a parameter: no node
        occurrence(TS_HANDLER, [394, 4, 11]),                              # an arrow function in a const
        occurrence("local 4", [395, 2, 3]),
    ], [])
    store = document(top + "lib/store.ts", [
        occurrence(TS_STORE, [2, 13, 18], 1, enclosing=[2, 0, 8, 1]),
        occurrence(TS_SAVE, [4, 2, 6], 1, enclosing=[4, 2, 6, 3]),
        occurrence(TS_FETCH, [5, 4, 12]),
        occurrence(TS_HANDLER, [11, 13, 20], 1),
        occurrence(TS_ANIMAL, [13, 17, 23], 1),
        occurrence(TS_DOG, [14, 13, 16], 1),
    ], [], [info(TS_DOG, [TS_ANIMAL])])
    client = document(top + "lib/api-client.ts", [occurrence(TS_FETCH, [95, 22, 30], 1, enclosing=[95, 0, 133, 1])], [])
    return index([bookings, store, client])


def ts_graph() -> dict:
    return {"directed": False, "nodes": [
        n("bk", "bookings-api.ts", "file", "web/lib/bookings-api.ts", 1, repo="web"),
        n("dispute", "fileDispute()", "symbol", "web/lib/bookings-api.ts", 391, repo="web"),
        n("fetch", "apiFetch()", "symbol", "web/lib/api-client.ts", 96, repo="web"),
        n("store", "Store", "class", "web/lib/store.ts", 3, repo="web"),
        n("save", ".save()", "method", "web/lib/store.ts", 5, repo="web"),
        n("handler", "handler()", "symbol", "web/lib/store.ts", 12, repo="web"),
        n("animal", "Animal", "class", "web/lib/store.ts", 14, repo="web"),
        n("dog", "Dog", "class", "web/lib/store.ts", 15, repo="web"),
    ], "links": []}


def py_index() -> bytes:
    jobs = document("app/jobs.py", [
        occurrence(PY + "`app.jobs`/__init__:", [0, 0, 0], 1),
        occurrence(PY_RUN, [2, 4, 7], 1, enclosing=[2, 0, 6, 0]),
        occurrence(PY_WORKER, [3, 8, 14]),
        occurrence(PY_START, [4, 8, 13]),
    ], [])
    worker = document("app/worker.py", [occurrence(PY_WORKER, [0, 6, 12], 1, enclosing=[0, 0, 9, 0]),
                                        occurrence(PY_START, [4, 8, 13], 1, enclosing=[4, 4, 8, 0])], [])
    return index([jobs, worker])


def py_graph() -> dict:
    return {"directed": False, "nodes": [
        n("run", "run()", "symbol", "app/jobs.py", 3, repo="py"),
        n("worker", "Worker", "class", "app/worker.py", 1, repo="py"),
        n("start", ".start()", "method", "app/worker.py", 5, repo="py"),
    ], "links": []}


def go_index() -> bytes:
    place = document("orders/place.go", [occurrence(GO_PLACE, [9, 5, 10], 1),      # no enclosing range
                                         occurrence(GO_ORDER, [10, 12, 17]),
                                         occurrence(GO_TOTAL, [11, 8, 13])], [])
    order = document("orders/order.go", [occurrence(GO_ORDER, [2, 5, 10], 1), occurrence(GO_TOTAL, [6, 15, 20], 1)], [])
    return index([place, order])


def go_graph() -> dict:
    return {"directed": False, "nodes": [
        n("place", "Place()", "symbol", "orders/place.go", 10, repo="go"),
        n("order", "Order", "class", "orders/order.go", 3, repo="go"),
        n("total", ".Total()", "method", "orders/order.go", 7, repo="go"),
    ], "links": []}


def java_index() -> bytes:
    base = "src/main/java/com/acme/shop/"
    checkout = document(base + "Checkout.java", [occurrence(JV_RUN, [4, 14, 17], 1, enclosing=[4, 2, 9, 3]),
                                                 occurrence(JV_INIT, [5, 16, 20]),
                                                 occurrence(JV_ADD1, [6, 9, 12])], [])
    cart = document(base + "Cart.java", [occurrence(JV_ADD, [9, 14, 17], 1), occurrence(JV_ADD1, [12, 14, 17], 1),
                                         occurrence(JV_INIT, [3, 9, 13], 1)], [])
    return index([checkout, cart])


def java_graph() -> dict:
    base = "src/main/java/com/acme/shop/"
    return {"directed": False, "nodes": [
        n("run", ".run()", "method", base + "Checkout.java", 5, repo="java"),
        n("add0", ".add()", "method", base + "Cart.java", 10, repo="java"),
        n("add1", ".add()", "method", base + "Cart.java", 13, repo="java"),
    ], "links": []}


def scip_edges(g: dict) -> set:
    return {(e["source"], e["relation"], e["target"]) for e in g["links"] if e.get("_origin") == "ki-scip"}


class Languages(unittest.TestCase):
    """A ready index of each language maps functions, methods, types and constants to graph nodes."""

    def test_typescript(self):
        g = ts_graph()
        added = link_scip.link(g, "web", link_scip.decode(ts_index()))
        self.assertEqual(scip_edges(g), {
            ("bk", "references", "fetch"),          # the import at the top of the file: the file references it
            ("dispute", "calls", "fetch"),
            ("dispute", "references", "store"),     # a class is referenced, not called
            ("dispute", "calls", "save"),
            ("dispute", "calls", "handler"),        # a const that holds a function is a term in SCIP
            ("save", "calls", "fetch"),
            ("dog", "implements", "animal"),        # SymbolInformation.relationships
        })
        self.assertEqual(added, 7)
        for e in g["links"]:
            self.assertEqual((e["confidence"], e["confidence_score"]), ("EXTRACTED", 1.0))

    def test_a_name_maps_with_its_case(self):
        """Seen on renget-web: the const `authCopy` has no node, the type `AuthCopy` in the same file has one.
        Only a method may match without case (PHP method names are case-insensitive)."""
        copy_term, copy_type = TS + "content/`auth.ts`/authCopy.", TS + "content/`auth.ts`/AuthCopy#"
        g = {"directed": False, "nodes": [n("type", "AuthCopy", "class", "web/content/auth.ts", 3, repo="web"),
                                          n("login", "LoginPage()", "symbol", "web/login.tsx", 12, repo="web"),
                                          n("save", ".Save()", "method", "web/content/auth.ts", 20, repo="web")],
             "links": []}
        docs = link_scip.decode(index([
            document("web/content/auth.ts", [occurrence(copy_type, [2, 12, 20], 1), occurrence(copy_term, [9, 13, 21], 1),
                                             occurrence(P + "Auth#save().", [19, 2, 6], 1)], []),
            document("web/login.tsx", [occurrence(TS + "`login.tsx`/LoginPage().", [11, 16, 25], 1, enclosing=[11, 0, 30, 1]),
                                       occurrence(copy_term, [13, 15, 23]), occurrence(P + "Auth#save().", [14, 2, 6])], [])]))
        link_scip.link(g, "web", docs)
        self.assertEqual(scip_edges(g), {("login", "calls", "save")})

    def test_typed_ranges_decode_like_the_packed_ones(self):
        doc = link_scip.decode(ts_index())[0]
        occ = doc["occurrences"][1]
        self.assertEqual((occ["range"], occ["enclosing"]), ([390, 22, 33], [390, 0, 403, 1]))
        self.assertEqual(doc["occurrences"][4]["range"], [392, 10, 15])
        self.assertNotIn("text", doc)
        self.assertEqual(doc["relations"], [])
        self.assertEqual(link_scip.decode(ts_index())[1]["relations"], [(TS_DOG, TS_ANIMAL)])

    def test_python(self):
        g = py_graph()
        self.assertEqual(link_scip.link(g, "py", link_scip.decode(py_index())), 2)
        self.assertEqual(scip_edges(g), {("run", "references", "worker"), ("run", "calls", "start")})

    def test_go(self):
        g = go_graph()
        self.assertEqual(link_scip.link(g, "go", link_scip.decode(go_index())), 2)
        self.assertEqual(scip_edges(g), {("place", "references", "order"), ("place", "calls", "total")})

    def test_java_overloads_map_by_line_and_constructors_without_a_node_are_skipped(self):
        g = java_graph()
        self.assertEqual(link_scip.link(g, "java", link_scip.decode(java_index())), 1)
        self.assertEqual(scip_edges(g), {("run", "calls", "add1")})


# --- across projects: one index references a symbol another project defines ---------------------
def lib_index() -> bytes:
    return index([document("src/index.ts", [occurrence(LIB_TOTAL, [4, 16, 21], 1, enclosing=[4, 0, 8, 1])], [])])


def app_index(symbol: str) -> bytes:
    return index([document("src/main.ts", [occurrence(APP_MAIN, [2, 16, 20], 1, enclosing=[2, 0, 6, 1]),
                                           occurrence(symbol, [3, 4, 9])], [])])


LIB_TOTAL = "scip-typescript npm @shop/lib 1.2.0 src/`index.ts`/total()."
APP_MAIN = "scip-typescript npm @shop/app 0.1.0 src/`main.ts`/main()."


def two_projects() -> dict:
    return {"directed": False, "nodes": [n("lib.total", "total()", "symbol", "src/index.ts", 5, repo="lib"),
                                         n("app.main", "main()", "symbol", "src/main.ts", 3, repo="app"),
                                         n("app.total", "total()", "symbol", "src/other.ts", 3, repo="app")],
            "links": []}


class AcrossProjects(unittest.TestCase):
    def run_both(self, ref: str) -> tuple[dict, dict]:
        g = two_projects()
        linker = link_scip.Linker(g)
        linker.add("lib", link_scip.decode(lib_index()))
        linker.add("app", link_scip.decode(app_index(ref)))
        return g, linker.link()

    def test_same_package_and_version_is_extracted(self):
        g, counts = self.run_both(LIB_TOTAL)
        e = next(e for e in g["links"] if e.get("_origin") == "ki-scip")
        self.assertEqual((e["source"], e["relation"], e["target"], e["confidence"]),
                         ("app.main", "calls", "lib.total", "EXTRACTED"))
        self.assertEqual(counts["app"]["cross"], 1)

    def test_another_version_is_inferred(self):
        g, _ = self.run_both(LIB_TOTAL.replace("1.2.0", "1.1.0"))
        e = next(e for e in g["links"] if e.get("_origin") == "ki-scip")
        self.assertEqual((e["target"], e["confidence"]), ("lib.total", "INFERRED"))
        self.assertLess(e["confidence_score"], 1.0)

    def test_a_package_without_a_name_never_crosses(self):
        # `scip-typescript npm . .` is any project without a package name: the same symbol in two
        # projects says nothing about one calling the other
        g = two_projects()
        linker = link_scip.Linker(g)
        unnamed = LIB_TOTAL.replace("@shop/lib 1.2.0", ". .")
        linker.add("lib", link_scip.decode(index([document("src/index.ts", [occurrence(unnamed, [4, 16, 21], 1)], [])])))
        linker.add("app", link_scip.decode(app_index(unnamed)))
        linker.link()
        self.assertEqual(scip_edges(g), set())


class Runner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = self.tmp.name
        self.repos = os.path.join(self.data, "repos")
        os.makedirs(os.path.join(self.repos, "api", "app"))
        self.root = os.path.join(self.data, "src")
        os.makedirs(os.path.join(self.root, "vendor"))
        with open(os.path.join(self.root, "composer.json"), "w") as f:
            f.write("{}")
        self.graph = os.path.join(self.data, "graph.json")
        with open(self.graph, "w") as f:
            json.dump(sample_graph(), f)

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, addons: str, **env) -> subprocess.CompletedProcess:
        e = {k: v for k, v in os.environ.items() if k != "KI_SCIP_PHP"}
        e.update(KI_ADDONS=addons, PATH="/usr/bin:/bin", **env)   # no scip-php on this PATH
        return subprocess.run([sys.executable, LINK_SCIP, self.graph, self.repos,
                               f"api={self.root}"], env=e, capture_output=True, text=True, check=True)

    def edges(self) -> list:
        with open(self.graph) as f:
            return [e for e in json.load(f)["links"] if e.get("_origin") == "ki-scip"]

    def test_off_changes_nothing(self):
        with open(os.path.join(self.root, "index.scip"), "wb") as f:
            f.write(fixture())
        with open(self.graph, "rb") as f:
            before = f.read()
        p = self.run_main("metrics")
        self.assertEqual(p.stdout + p.stderr, "")
        with open(self.graph, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_no_indexer_no_index_skips_with_one_line(self):
        with open(self.graph, "rb") as f:
            before = f.read()
        p = self.run_main("scip")
        self.assertEqual(len(p.stdout.strip().splitlines()), 1)
        self.assertIn("skipped", p.stdout)
        with open(self.graph, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_ready_index_in_the_project_root(self):
        with open(os.path.join(self.root, "index.scip"), "wb") as f:
            f.write(fixture())
        p = self.run_main("scip")
        self.assertIn("SCIP edges: 2 ", p.stdout)
        self.assertEqual(len(self.edges()), 2)

    def test_configured_indexer_runs_in_the_staged_copy(self):
        fx = os.path.join(self.data, "fixture.scip")
        with open(fx, "wb") as f:
            f.write(fixture())
        tool = os.path.join(self.data, "fake-scip-php")
        with open(tool, "w") as f:   # checks that vendor/ is linked in, then writes the index
            f.write(f"#!/bin/sh\ntest -d vendor && test -f composer.json || exit 3\ncp {fx} index.scip\n")
        os.chmod(tool, os.stat(tool).st_mode | stat.S_IEXEC)
        p = self.run_main("scip", KI_SCIP_PHP=tool)
        self.assertIn("(indexed)", p.stdout)
        self.assertEqual(len(self.edges()), 2)
        staged = os.path.join(self.repos, "api")
        self.assertEqual(sorted(os.listdir(staged)), ["app"])       # links and index.scip removed
        self.assertTrue(os.path.isfile(os.path.join(self.data, "scip", "api.scip")))

    def test_indexer_gets_the_autoload_paths_the_staging_left_out(self):
        # scip-php stops on a missing autoload path; the code-only staging leaves out database/, tests/.
        with open(os.path.join(self.root, "composer.json"), "w") as f:
            json.dump({"autoload": {"psr-4": {"App\\": "app/", "Database\\Factories\\": "database/factories/"},
                                    "files": ["helpers.php"]},
                       "autoload-dev": {"psr-4": {"Tests\\": "tests/"}}}, f)
        fx = os.path.join(self.data, "fixture.scip")
        with open(fx, "wb") as f:
            f.write(fixture())
        tool = os.path.join(self.data, "fake-scip-php")
        with open(tool, "w") as f:   # like scip-php: every autoload path must exist
            f.write(f"#!/bin/sh\nfor p in app database/factories tests helpers.php; do test -e $p || exit 4; done\n"
                    f"cp {fx} index.scip\n")
        os.chmod(tool, os.stat(tool).st_mode | stat.S_IEXEC)
        p = self.run_main("scip", KI_SCIP_PHP=tool)
        self.assertIn("(indexed)", p.stdout)
        self.assertEqual(sorted(os.listdir(os.path.join(self.repos, "api"))), ["app"])   # placeholders removed

    def test_failing_indexer_falls_back_to_the_store(self):
        os.makedirs(os.path.join(self.data, "scip"))
        with open(os.path.join(self.data, "scip", "api.scip"), "wb") as f:
            f.write(fixture())
        p = self.run_main("scip", KI_SCIP_PHP="/bin/false")
        self.assertIn("(ready)", p.stdout)
        self.assertIn("indexer failed", p.stderr)
        self.assertEqual(len(self.edges()), 2)

    def test_unchanged_project_is_not_indexed_again(self):
        fx = os.path.join(self.data, "fixture.scip")
        with open(fx, "wb") as f:
            f.write(fixture())
        runs = os.path.join(self.data, "runs.log")
        tool = os.path.join(self.data, "fake-scip-php")
        with open(tool, "w") as f:
            f.write(f"#!/bin/sh\necho run >> {runs}\ncp {fx} index.scip\n")
        os.chmod(tool, os.stat(tool).st_mode | stat.S_IEXEC)
        out = os.path.join(self.repos, "api", "graphify-out")
        os.makedirs(out)
        with open(os.path.join(out, ".ki-manifest"), "w") as f:
            f.write("sig-1")
        self.assertIn("(indexed)", self.run_main("scip", KI_SCIP_PHP=tool).stdout)
        self.assertIn("(cached)", self.run_main("scip", KI_SCIP_PHP=tool).stdout)
        with open(os.path.join(out, ".ki-manifest"), "w") as f:
            f.write("sig-2")
        self.assertIn("(indexed)", self.run_main("scip", KI_SCIP_PHP=tool).stdout)
        with open(runs) as f:
            self.assertEqual(len(f.read().split()), 2)

    def test_every_index_of_a_project_is_read_and_projects_link_across(self):
        """A ready index per language (`<data>/scip/<project>.<name>.scip`) and a second project."""
        g = sample_graph()
        g["nodes"] += two_projects()["nodes"]
        with open(self.graph, "w") as f:
            json.dump(g, f)
        os.makedirs(os.path.join(self.data, "scip"))
        for name, data in (("api.scip", fixture()), ("lib.typescript.scip", lib_index()),
                           ("app.typescript.scip", app_index(LIB_TOTAL))):
            with open(os.path.join(self.data, "scip", name), "wb") as f:
                f.write(data)
        e = {k: v for k, v in os.environ.items() if k != "KI_SCIP_PHP"}
        e.update(KI_ADDONS="scip", PATH="/usr/bin:/bin")
        p = subprocess.run([sys.executable, LINK_SCIP, self.graph, self.repos,
                            f"api={self.root}", "lib=", "app="], env=e, capture_output=True, text=True, check=True)
        self.assertIn("SCIP edges: 3 (calls 3,", p.stdout)
        self.assertIn("across projects 1", p.stdout)
        self.assertEqual(len(self.edges()), 3)

    def test_addon_is_known(self):
        with mock.patch.dict(os.environ, {"KI_ADDONS": "scip"}):
            import addons
            self.assertTrue(addons.on("scip"))


class Indexers(unittest.TestCase):
    """A language declares its indexer (bin/lang/); the step runs it when the tool is on the PATH, in a
    filtered copy under <data>/.build-src/ that is removed after."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = os.path.join(self.tmp.name, "data")
        self.bin = os.path.join(self.tmp.name, "bin")
        self.root = os.path.join(self.tmp.name, "web")              # the project root
        self.code = os.path.join(self.root, "lib")                 # its code folder
        for d in (self.data, self.bin, self.code, os.path.join(self.root, "node_modules")):
            os.makedirs(d)
        with open(os.path.join(self.code, "a.ts"), "w") as f:
            f.write("export const a = 1\n")
        for name in ("package.json", "tsconfig.json", "tsconfig.base.json"):
            with open(os.path.join(self.root, name), "w") as f:
                f.write("{}")
        self.sources = os.path.join(self.data, "sources.json")
        with open(self.sources, "w") as f:
            json.dump({"data": self.data, "projects": {"web": [["lib", self.code]]}}, f)
        self.graph = os.path.join(self.data, "graph.json")
        g = ts_graph()
        for node in g["nodes"]:                                   # the code folder is `lib`, not `web/lib`
            node["source_file"] = node["source_file"].removeprefix("web/")
        with open(self.graph, "w") as f:
            json.dump(g, f)
        self.fx = os.path.join(self.tmp.name, "fixture.scip")
        with open(self.fx, "wb") as f:
            f.write(ts_index(""))
        self.log = os.path.join(self.tmp.name, "args.log")

    def tool(self, name: str, script: str) -> None:
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + script)
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def run_main(self, **env) -> subprocess.CompletedProcess:
        e = {k: v for k, v in os.environ.items() if not k.startswith("KI_SCIP_")}
        e.update(KI_ADDONS="scip", PATH=f"{self.bin}:/usr/bin:/bin", **env)
        return subprocess.run([sys.executable, LINK_SCIP, self.graph, self.sources,
                               f"web={self.root}"], env=e, capture_output=True, text=True, check=True)

    def edges(self) -> list:
        with open(self.graph) as f:
            return [e for e in json.load(f)["links"] if e.get("_origin") == "ki-scip"]

    def test_the_languages_declare_their_indexers(self):
        import lang
        langs = lang.languages()
        self.assertEqual(langs[".ts"].scip.command[0], "scip-typescript")
        self.assertEqual(langs[".py"].scip.command[0], "scip-python")
        self.assertEqual(langs[".php"].scip.command[0], "scip-php")
        self.assertEqual(langs[".go"].scip.command[0], "scip-go")
        self.assertIsNone(langs[".rb"].scip)
        self.assertIn(langs[".ts"].scip, [ix for _, ix in lang.scip_indexers()])

    def test_typescript_runs_in_a_filtered_copy_with_the_config_linked_in(self):
        self.tool("scip-typescript", f'echo "$*" > {self.log}\n'
                  "test -f tsconfig.json && test -f tsconfig.base.json && test -d node_modules && test -f lib/a.ts"
                  f" || exit 3\ncp {self.fx} index.scip\n")
        p = self.run_main()
        self.assertIn("web 7 (indexed)", p.stdout)
        self.assertEqual(len(self.edges()), 7)
        with open(self.log) as f:
            self.assertEqual(f.read().split(), ["index", "--no-progress-bar"])
        store = os.path.join(self.data, "scip", "web.typescript.scip")
        self.assertTrue(os.path.isfile(store))
        self.assertEqual(os.listdir(os.path.join(self.data, ".build-src")), [])     # the copy is gone
        self.assertEqual(sorted(os.listdir(self.root)), ["lib", "node_modules", "package.json",
                                                         "tsconfig.base.json", "tsconfig.json"])

    def test_config_files_are_copied_and_folders_linked(self):
        # scip-typescript names the package from package.json, but not from a symlinked one: the index then
        # said `npm . .` and no other project's reference (`npm shoplib 1.2.0`) could reach it (seen live).
        self.tool("scip-typescript", f"test -L package.json && exit 3\ntest -L tsconfig.json && exit 4\n"
                  f"test -L node_modules || exit 5\ncp {self.fx} index.scip\n")
        p = self.run_main()
        self.assertIn("(indexed)", p.stdout, p.stderr)
        self.assertEqual(sorted(os.listdir(self.root)), ["lib", "node_modules", "package.json",
                                                         "tsconfig.base.json", "tsconfig.json"])

    def test_the_tokens_of_the_code_hosts_do_not_reach_the_indexer(self):
        # An indexer is a third-party tool reading the project's code; it needs no code-host token.
        # only the variables in question: a failing assertion must not print the whole environment
        # 2026-12-17: nor any variable of the KI itself (the database URL) or of a database.
        self.tool("scip-typescript", 'echo "gh=$KI_GITHUB_TOKEN gl=$KI_GITLAB_TOKEN acme=$KI_ACME_TOKEN '
                  f'db=$KI_DATABASE_URL pg=$PGPASSWORD keep=$KEEP_ME" > {self.log}\ncp {self.fx} index.scip\n')
        self.run_main(KI_GITHUB_TOKEN="tok-gh-1", KI_GITLAB_TOKEN="tok-gl-2", KI_ACME_TOKEN="tok-acme-3",
                      KI_TOKEN_VARS="KI_ACME_TOKEN", KI_DATABASE_URL="postgresql://u:p@h/d", PGPASSWORD="p",
                      KEEP_ME="yes")
        with open(self.log) as f:
            env = f.read()
        self.assertEqual(env.strip(), "gh= gl= acme= db= pg= keep=yes")

    def test_a_tsconfig_in_a_code_folder_becomes_the_project_argument(self):
        os.rename(os.path.join(self.root, "tsconfig.json"), os.path.join(self.code, "tsconfig.json"))
        self.tool("scip-typescript", f'echo "$*" > {self.log}\ntest -f lib/tsconfig.json || exit 3\n'
                                     f"cp {self.fx} index.scip\n")
        self.assertIn("(indexed)", self.run_main().stdout)
        with open(self.log) as f:
            self.assertEqual(f.read().split(), ["index", "--no-progress-bar", "lib"])

    def test_no_tsconfig_anywhere_infers_one(self):
        os.unlink(os.path.join(self.root, "tsconfig.json"))
        self.tool("scip-typescript", f'echo "$*" > {self.log}\ncp {self.fx} index.scip\n')
        self.assertIn("(indexed)", self.run_main().stdout)
        with open(self.log) as f:
            self.assertEqual(f.read().split(), ["index", "--no-progress-bar", "--infer-tsconfig"])

    def test_the_variable_replaces_the_command(self):
        self.tool("my-ts-indexer", f'echo "$*" > {self.log}\ncp {self.fx} index.scip\n')
        self.assertIn("(indexed)", self.run_main(KI_SCIP_TYPESCRIPT=os.path.join(self.bin, "my-ts-indexer") + " --x").stdout)
        with open(self.log) as f:
            self.assertEqual(f.read().split(), ["--x"])

    def test_an_unchanged_project_reuses_its_index(self):
        out = os.path.join(self.data, "cache", "graphs", "web", "graphify-out")
        os.makedirs(out)
        with open(os.path.join(out, ".ki-manifest"), "w") as f:
            f.write("sig-1")
        self.tool("scip-typescript", f"echo run >> {self.log}\ncp {self.fx} index.scip\n")
        self.assertIn("(indexed)", self.run_main().stdout)
        self.assertIn("(cached)", self.run_main().stdout)
        with open(self.log) as f:
            self.assertEqual(len(f.read().split()), 1)

    def test_the_index_of_older_code_is_not_ready_when_the_new_run_fails(self):
        out = os.path.join(self.data, "cache", "graphs", "web", "graphify-out")
        os.makedirs(out)

        def code(state: str) -> None:
            with open(os.path.join(out, ".ki-manifest"), "w") as f:
                f.write(state)
        code("v1")
        self.tool("scip-typescript", f"cp {self.fx} index.scip\n")
        self.assertIn("(indexed)", self.run_main().stdout)
        code("v2")
        self.tool("scip-typescript", "exit 1\n")
        p = self.run_main()
        self.assertIn("indexer failed", p.stderr)
        self.assertNotIn("(ready)", p.stdout)
        self.assertIn("skipped", p.stdout)
        code("v1")                                      # the code is back: its index is good again
        self.assertIn("(cached)", self.run_main().stdout)
        stores = [n for n in os.listdir(os.path.join(self.data, "scip")) if n.endswith(".scip")]
        self.assertEqual(len(stores), 1)
        code("v2")                                      # an index the user put there is the user's
        with open(os.path.join(self.data, "scip", stores[0]), "ab") as f:
            f.write(b"\x12\x00")                        # one empty document more: another size
        self.assertIn("(ready)", self.run_main().stdout)

    def test_a_failing_indexer_does_not_fail_the_build(self):
        self.tool("scip-typescript", "echo boom >&2\nexit 1\n")
        p = self.run_main()
        self.assertIn("indexer failed", p.stderr)
        self.assertIn("skipped", p.stdout)
        self.assertEqual(self.edges(), [])

    def test_python_without_pip_gets_an_empty_environment(self):
        with open(os.path.join(self.code, "job.py"), "w") as f:
            f.write("x = 1\n")
        self.tool("scip-python", f'echo "$*" > {self.log}\n'
                  'for a in "$@"; do [ -n "$env" ] && { grep -qx "\\[\\]" "$a" || exit 4; env=; }; '
                  '[ "$a" = --environment ] && env=1; done\n'
                  f"cp {self.fx} index.scip\n")
        p = self.run_main()
        self.assertIn("(indexed)", p.stdout)
        self.assertTrue(os.path.isfile(os.path.join(self.data, "scip", "web.python.scip")))
        with open(self.log) as f:
            args = f.read().split()
        self.assertEqual(args[:3], ["index", ".", "--quiet"])
        has_pip = shutil.which("pip", path=f"{self.bin}:/usr/bin:/bin") or shutil.which("pip3", path=f"{self.bin}:/usr/bin:/bin")
        self.assertEqual("--environment" in args, not has_pip)

    def test_a_language_the_project_does_not_have_is_not_indexed(self):
        self.tool("scip-python", f"echo run >> {self.log}\nexit 1\n")
        self.tool("scip-typescript", f"cp {self.fx} index.scip\n")
        self.run_main()
        self.assertFalse(os.path.exists(self.log))


class PythonProjectName(unittest.TestCase):
    """scip-python stops ("Cannot read properties of undefined") when it has no project name and version:
    a copy of the code has no git, and it does not read pyproject.toml. The step always names both."""

    def args(self, pyproject: str | None) -> list[str]:
        with tempfile.TemporaryDirectory() as d:
            staged, root = os.path.join(d, ".build-src", ".scip-tool"), os.path.join(d, "root")
            os.makedirs(staged)
            os.makedirs(root)
            if pyproject is not None:
                with open(os.path.join(root, "pyproject.toml"), "w", encoding="utf-8") as fh:
                    fh.write(pyproject)
            with mock.patch.object(shutil, "which", return_value="/usr/bin/pip"):
                return link_scip._python_env(staged, root)[1]

    def test_the_name_and_version_come_from_pyproject(self):
        got = self.args('[project]\nname = "acme-tool"\nversion = "1.4.0"\n')
        self.assertEqual(got, ["--project-name", "acme-tool", "--project-version", "1.4.0"])

    def test_without_pyproject_the_project_name_and_a_fixed_version(self):
        self.assertEqual(self.args(None), ["--project-name", "tool", "--project-version", "0.0.0"])

    def test_a_broken_or_partial_pyproject_falls_back(self):
        self.assertEqual(self.args("not toml ["), ["--project-name", "tool", "--project-version", "0.0.0"])
        self.assertEqual(self.args('[project]\nname = "acme-tool"\n'),
                         ["--project-name", "acme-tool", "--project-version", "0.0.0"])


class BuildInterpreter(unittest.TestCase):
    """With Postgres the add-on switches live in a table, and only the interpreter with the Postgres driver
    reads it (bin/ki: PG_PY). The plain one reads an empty list without an error, so the SCIP step called
    with it never ran on a checkout install: nothing failed, the edges were just missing."""

    def test_the_steps_that_ask_which_add_ons_are_on_use_the_postgres_interpreter(self):
        with open(os.path.join(BIN, "ki"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('"$PG_PY" "$KI/bin/plugins.py" link', text)
        self.assertNotIn('"$PY" "$KI/bin/plugins.py" link', text)
        self.assertIn('"$PG_PY" "$KI/bin/plugins.py" inputs', text)


if __name__ == "__main__":
    unittest.main()
