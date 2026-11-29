"""Outside pull requests need a signed CLA: the agreement, the guide and the check point to each other."""
from __future__ import annotations

import os
import unittest

import _kitest  # noqa: F401  (the test guard: every module loads it)
from _kitest import BIN

ROOT = os.path.dirname(BIN)
SIGN = "I have read the CLA Document and I hereby sign the CLA"


def read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class Cla(unittest.TestCase):
    def test_the_check_points_to_the_agreement_in_the_repository(self):
        flow = read(".github/workflows/cla.yml")
        self.assertIn("/blob/main/CLA.md", flow)
        self.assertIn(SIGN, flow)
        self.assertIn("pull_request_target", flow)
        self.assertNotIn("actions/checkout", flow)        # never run the code of an outside pull request

    def test_the_agreement_covers_both_licenses_and_the_guide_gives_the_sign_phrase(self):
        cla = read("CLA.md")
        for word in ("AGPL", "Business Source License", "Patent license", "employer"):
            self.assertIn(word, cla)
        guide = read("CONTRIBUTING.md")
        self.assertIn("(CLA.md)", guide)
        self.assertIn(SIGN, guide)


if __name__ == "__main__":
    unittest.main()
