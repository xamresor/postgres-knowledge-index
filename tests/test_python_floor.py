"""KI runs on Python 3.11 (`requires-python` in pyproject.toml), and the linter sees every Python script.

The CI job `lint` runs ruff with `target-version = "py311"`. These tests need no ruff: the first finds the f-string
syntax that came with 3.12 (it stopped docs_filter on 3.11), the second keeps the scripts without a .py ending in
the list that ruff reads."""
from __future__ import annotations

import glob
import io
import os
import tokenize
import tomllib
import unittest

from _kitest import BIN

ROOT = os.path.dirname(BIN)
SHIPPED = ("bin", "addons", "contrib", "knowledge_index")


def scripts() -> list[str]:
    """The Python scripts without a .py ending, by their first line."""
    out = []
    for path in glob.glob(os.path.join(ROOT, "bin", "*")) + glob.glob(os.path.join(ROOT, "addons", "*", "*")):
        if os.path.isfile(path) and "." not in os.path.basename(path):
            with open(path, "rb") as f:
                first = f.readline()
            if first.startswith(b"#!") and b"python" in first:
                out.append(os.path.relpath(path, ROOT))
    return sorted(out)


def newer_fstrings(source: str) -> list[int]:
    """Lines where an f-string holds what Python 3.11 refuses inside its braces: its own quote again, a backslash,
    or, in a one-line string, a line break."""
    start, end = getattr(tokenize, "FSTRING_START", None), getattr(tokenize, "FSTRING_END", None)
    if start is None:          # 3.11 itself: it compiles or it does not
        compile(source, "<source>", "exec")
        return []
    bad, open_ = [], []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type in (start, tokenize.STRING):
            if any(quote in tok.string for quote in open_) or (open_ and "\\" in tok.string):
                bad.append(tok.start[0])
        elif tok.type == tokenize.NL and any(len(quote) == 1 for quote in open_):
            bad.append(tok.start[0])
        if tok.type == start:
            open_.append(tok.string.lstrip("rRfFbBuU"))
        elif tok.type == end:
            open_.pop()
    return bad


class PythonFloor(unittest.TestCase):
    def test_the_check_finds_the_newer_syntax(self):
        self.assertEqual(newer_fstrings("a = 1\nb = f'{a or ''}'\n"), [2])
        self.assertEqual(newer_fstrings("b = f'{a or \"\"}' + f\"\"\"{a[\"x\"]}\"\"\"\n"), [])

    def test_no_shipped_file_needs_a_newer_python(self):
        files = [p for d in SHIPPED for p in glob.glob(os.path.join(ROOT, d, "**", "*.py"), recursive=True)]
        self.assertGreater(len(files), 50)
        found = []
        for path in files + [os.path.join(ROOT, p) for p in scripts()]:
            with open(path, encoding="utf-8") as f:
                found += [f"{os.path.relpath(path, ROOT)}:{n}" for n in newer_fstrings(f.read())]
        self.assertEqual(found, [])


class LinterSeesEveryScript(unittest.TestCase):
    def test_scripts_without_an_ending_are_named(self):
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            ruff = tomllib.load(f)["tool"]["ruff"]
        self.assertEqual(sorted(ruff["extend-include"]), scripts())
        self.assertEqual(ruff["target-version"], "py311")


if __name__ == "__main__":
    unittest.main()
