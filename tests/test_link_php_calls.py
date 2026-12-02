#!/usr/bin/env python3
"""bin/link_php_calls.py: calls through typed parameters and properties become `calls` edges."""
from __future__ import annotations

import os
import tempfile
import unittest

from _kitest import BIN  # noqa: F401

import link_php_calls

SERVICE = """<?php
namespace App\\Services;

use App\\Models\\Rental;

class Escrow
{
    public function __construct(private readonly Payouts $payouts, private int $limit = 3) {}

    public function charge(?Rental $rental, string $note): int
    {
        $this->payouts->book($rental);
        return $rental->amount() + $this->total();
    }

    public function other(Rental $r): void
    {
        $unknown->amount();
    }
}
"""


def n(nid, label, typ, f, line, repo="api"):
    return {"id": nid, "label": label, "type": typ, "source_file": f, "source_location": f"L{line}", "repo": repo}


class TypedCalls(unittest.TestCase):
    def test_parameters_and_promoted_properties(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "api", "app", "Services", "Escrow.php")
            os.makedirs(os.path.dirname(p))
            with open(p, "w") as f:
                f.write(SERVICE)
            g = {"nodes": [n("e", "Escrow", "service", "app/Services/Escrow.php", 6),
                           n("e.ctor", ".__construct()", "method", "app/Services/Escrow.php", 8),
                           n("e.charge", ".charge()", "method", "app/Services/Escrow.php", 10),
                           n("e.total", ".total()", "method", "app/Services/Escrow.php", 30),
                           n("e.other", ".other()", "method", "app/Services/Escrow.php", 16),
                           n("r", "Rental", "model", "app/Models/Rental.php", 5),
                           n("r.amount", ".amount()", "method", "app/Models/Rental.php", 9),
                           n("p", "Payouts", "interface", "app/Contracts/Payouts.php", 5),
                           n("p.book", "book()", "symbol", "app/Contracts/Payouts.php", 7)],
                 "links": []}
            added = link_php_calls.link(g, d)
        edges = {(e["source"], e["target"]) for e in g["links"]}
        self.assertEqual(edges, {("e.charge", "p.book"), ("e.charge", "r.amount")})
        self.assertEqual(added, 2)
        self.assertTrue(all(e["confidence"] == "INFERRED" for e in g["links"]))


PAGE = """<?php
namespace App\\Filament\\Pages;

class CreateLicense
{
    protected function handle(array $data): Model
    {
        $service = app(LicenseService::class);
        $other = new \\App\\Services\\Mailer();
        $key = $service->issue($data);
        $other->send($key);
        resolve(LicenseService::class)->verify($key);
        return collect($data)->each(function (Rental $rental) {
            $rental->amount();
        });
    }
}
"""

CONSOLE = """<?php
use App\\Services\\LicenseService;

Schedule::call(function () {
    app(LicenseService::class)->expire();
})->hourly();
"""


class ContainerCalls(unittest.TestCase):
    """A service taken from the container (`app(X::class)`, `resolve(X::class)`, `new X`) is a typed
    variable too. Missed before: a Filament page that issues license keys through `app(...)` was not a
    caller of the key service, and a scheduled closure in routes/console.php was not a caller of anything."""

    def _graph(self, d):
        for rel, text in (("app/Filament/Pages/CreateLicense.php", PAGE), ("routes/console.php", CONSOLE)):
            p = os.path.join(d, "api", rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(text)
        return {"nodes": [n("c", "CreateLicense", "class", "app/Filament/Pages/CreateLicense.php", 4),
                          n("c.handle", ".handle()", "method", "app/Filament/Pages/CreateLicense.php", 6),
                          n("con", "console.php", "file", "routes/console.php", 1),
                          n("s", "LicenseService", "service", "app/Services/LicenseService.php", 5),
                          n("s.issue", ".issue()", "method", "app/Services/LicenseService.php", 9),
                          n("s.verify", ".verify()", "method", "app/Services/LicenseService.php", 20),
                          n("s.expire", ".expire()", "method", "app/Services/LicenseService.php", 30),
                          n("m", "Mailer", "service", "app/Services/Mailer.php", 5),
                          n("m.send", ".send()", "method", "app/Services/Mailer.php", 9),
                          n("r", "Rental", "model", "app/Models/Rental.php", 5),
                          n("r.amount", ".amount()", "method", "app/Models/Rental.php", 9)],
                "links": []}

    def test_container_new_and_closure_parameters(self):
        with tempfile.TemporaryDirectory() as d:
            g = self._graph(d)
            link_php_calls.link(g, d)
        edges = {(e["source"], e["target"]) for e in g["links"]}
        for want in (("c.handle", "s.issue"), ("c.handle", "m.send"), ("c.handle", "s.verify"),
                     ("c.handle", "r.amount")):
            self.assertIn(want, edges)

    def test_top_level_code_calls_from_its_file(self):
        with tempfile.TemporaryDirectory() as d:
            g = self._graph(d)
            link_php_calls.link(g, d)
        self.assertIn(("con", "s.expire"), {(e["source"], e["target"]) for e in g["links"]})


if __name__ == "__main__":
    unittest.main()
