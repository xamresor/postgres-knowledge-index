"""The KI icon shows on every page a person opens: the dashboard, /admin and the sign-in page; the source link is ours."""
from __future__ import annotations

import os
import unittest

import _kitest  # noqa: F401  (the test guard: every module loads it)
from _kitest import BIN

import admin
import brand
import ki_core
import oauth

ROOT = os.path.dirname(BIN)


class Brand(unittest.TestCase):
    def test_the_icon_is_one_safe_svg(self):
        svg = brand.ICON_SVG
        self.assertTrue(svg.startswith("<svg") and svg.rstrip().endswith("</svg>"))
        for bad in ("<script", "<image", "<text", "<style", "<foreignObject", "href=", " on"):
            self.assertNotIn(bad, svg)
        with open(os.path.join(ROOT, "web", "favicon.svg"), encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), svg.strip())        # the dashboard's file is the same icon

    def test_every_page_links_the_icon(self):
        self.assertIn('rel="icon"', admin.page("Users", "<p>x</p>").decode())
        self.assertIn('rel="icon"', oauth.page("/authorize", "t", "password").decode())
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as f:
            self.assertIn('<link rel="icon" type="image/svg+xml" href="favicon.svg">', f.read())

    def test_the_source_link_points_to_this_repository(self):
        if not os.environ.get("KI_SOURCE_URL"):
            self.assertEqual(ki_core.SOURCE_URL, "https://github.com/xamresor/postgres-knowledge-index")


if __name__ == "__main__":
    unittest.main()
