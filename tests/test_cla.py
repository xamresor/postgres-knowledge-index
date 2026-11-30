"""Outside pull requests need a signed CLA: the agreement, the guide and the check point to each other."""
from __future__ import annotations

import os
import re
import subprocess
import unittest

import _kitest  # noqa: F401  (the test guard: every module loads it)
from _kitest import BIN

ROOT = os.path.dirname(BIN)
SIGN = "I have read and agree to the Knowledge Index on Postgres CLA version 1.2 dated 2026-11-30."


def read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class Cla(unittest.TestCase):
    def test_the_check_points_to_a_fixed_copy_and_the_exact_sentence(self):
        flow = read(".github/workflows/cla.yml")
        self.assertRegex(flow, r"/blob/[0-9a-f]{40}/CLA\.md")
        self.assertEqual(flow.count(SIGN), 2)                 # the comment filter and custom-pr-sign-comment
        self.assertIn("signatures/v1.2/cla.json", flow)
        self.assertIn("pull_request_target", flow)
        self.assertNotIn("actions/checkout", flow)        # never run the code of an outside pull request

    def test_the_pinned_copy_is_the_current_agreement(self):
        """Changing CLA.md means a new version: a new commit in the check, a new sentence, a new signatures file."""
        sha = re.search(r"/blob/([0-9a-f]{40})/CLA\.md", read(".github/workflows/cla.yml")).group(1)
        try:
            pinned = subprocess.run(["git", "show", f"{sha}:CLA.md"], cwd=ROOT, capture_output=True, text=True,
                                    check=True).stdout
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("not a git checkout with that commit")
        self.assertEqual(pinned, read("CLA.md"))

    def test_the_agreement_the_guide_and_the_privacy_notice_agree(self):
        cla = read("CLA.md")
        for word in ("AGPL", "Business Source License", "Patent license", "Employers", "Latvian law", SIGN):
            self.assertIn(word, cla)
        self.assertIn("between you and Romans Sereda", cla)    # the author holds the rights; SIA Mariman only sells
        guide = read("CONTRIBUTING.md")
        self.assertIn("(CLA.md)", guide)
        self.assertIn(SIGN, guide)
        self.assertIn("cla-signatures", read("PRIVACY.md"))


if __name__ == "__main__":
    unittest.main()
