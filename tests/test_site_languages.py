#!/usr/bin/env python3
"""The site in lv, ru and de: every page and every text of the page components and the menus has a translation."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from _kitest import BIN

DOCS = Path(BIN).parent / "docs"
SITE = DOCS / ".vitepress"
LANGS = ("lv", "ru", "de")
CALL = re.compile(r"\b[tTEF]\((?:'([^']+)'|`([^`]+)`)")


def used() -> set[str]:
    files = [*(SITE / "theme").glob("*.vue"), SITE / "config.mts"]
    code = "\n".join(re.sub(r"^\s*//.*$", "", f.read_text(encoding="utf-8"), flags=re.M) for f in files)
    return {a or b for a, b in CALL.findall(code)}


def numbers(text: str) -> list[str]:
    return sorted(re.findall(r"\d+", text))


class SiteLanguages(unittest.TestCase):
    def test_every_text_is_translated_and_none_is_left_over(self):
        texts = used()
        self.assertGreater(len(texts), 150)
        for lang in LANGS:
            table = json.loads((SITE / f"i18n/{lang}.json").read_text(encoding="utf-8"))
            self.assertEqual(texts - set(table), set(), f"{lang}: not translated")
            self.assertEqual(set(table) - texts, set(), f"{lang}: not used any more")
            for english, text in table.items():
                self.assertTrue(text.strip(), english)
                self.assertEqual(numbers(english), numbers(text), f"{lang}: a number differs")
                self.assertEqual(sorted(re.findall(r"href='[^']*'", english)), sorted(re.findall(r"href='[^']*'", text)))

    def test_every_translated_page_exists_with_the_same_sections_and_numbers(self):
        pages = re.search(r"TRANSLATED = \[(.*?)\]", (SITE / "i18n/pages.ts").read_text(encoding="utf-8"))[1]
        body = lambda p: re.sub(r"\A---\n.*?\n---\n", "", p.read_text(encoding="utf-8"), flags=re.S)
        for name in (n or "index" for n in re.findall(r"'([^']*)'", pages)):
            english = body(DOCS / f"{name}.md")
            for lang in LANGS:
                page = DOCS / lang / f"{name}.md"
                self.assertTrue(page.is_file(), page)
                text = body(page)
                for what in (r"^#+ ", r"^\d\. ", r"^- ", r"```"):
                    self.assertEqual(len(re.findall(what, english, re.M)), len(re.findall(what, text, re.M)), (page, what))
                self.assertEqual(set(numbers(english)) - set(numbers(text)), set(), page)
                self.assertNotIn("](../", text, "links from a language folder are absolute: /page or /ru/page")

    def test_english_only_pages_are_marked(self):
        for lang in LANGS:
            for page in (DOCS / lang).glob("*.md"):
                for words, link in re.findall(r"\[([^\]]+)\]\((/[^)]*)\)", page.read_text(encoding="utf-8")):
                    self.assertEqual("(EN)" in words, not link.startswith(f"/{lang}/"), (page, link))


if __name__ == "__main__":
    unittest.main()
