#!/usr/bin/env python3
"""The home page of the site names the file types KI reads: the same ones as the parsers, no more."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from _kitest import BIN

import parsers


class SiteFormats(unittest.TestCase):
    def test_the_home_page_lists_what_the_parsers_read(self):
        page = (Path(BIN).parent / "docs/.vitepress/theme/AtlasFormats.vue").read_text(encoding="utf-8")
        now, later = set(), set()
        for item in re.findall(r"<li>.*?</li>", page, re.S):
            (later if "<em>next release</em>" in item else now).update(re.search(r"<span>([^<]*)</span>", item)[1].split())
        self.assertEqual(now, set(parsers.registry()) | {".md"})
        self.assertFalse(later & set(parsers.registry()))


if __name__ == "__main__":
    unittest.main()
