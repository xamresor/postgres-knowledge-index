"""A small reader for C-like source text, shared by the route readers of Rust, C# and Java.

`Source(text, lang)` keeps the text, a masked copy (comments blanked, string contents replaced by spaces,
newlines kept, so offsets and line numbers match) and the string literals by the offset of their opening
quote. The route readers search the masked copy, so a `//` in a URL or a `{` in a string never confuses
them, and read a literal's value back by its offset.

Kinds of literal: "..." with escapes everywhere; Rust r"..." / r#"..."# (raw, no escapes) and 'c' char
literals but not lifetimes ('a); C# @"..." (verbatim, "" is a quote) and $"..." (interpolated, read as
plain); Java text blocks \"\"\"...\"\"\" and 'c'.
"""
from __future__ import annotations

import re

_CHAR_RE = re.compile(r"'(?:\\.[^']{0,8}|[^'\\\n])'")


class Source:
    def __init__(self, text: str, lang: str):
        self.text = text
        self.lang = lang
        self.m, self.lits = self._mask(text)
        self._nl = [i for i, c in enumerate(text) if c == "\n"]

    def _mask(self, text: str):
        out, lits, i, n = list(text), {}, 0, len(text)

        def blank(a: int, b: int) -> None:
            out[a:b] = [ch if ch == "\n" else " " for ch in text[a:b]]

        while i < n:
            c, two = text[i], text[i:i + 2]
            if two == "//":
                j = text.find("\n", i)
                j = n if j < 0 else j
                blank(i, j)
                i = j
            elif two == "/*":
                j = text.find("*/", i + 2)
                j = n if j < 0 else j + 2
                blank(i, j)
                i = j
            elif self.lang == "rust" and c == "r" and re.match(r'r#*"', text[i:i + 10]) \
                    and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
                hashes = len(re.match(r"r(#*)", text[i:]).group(1))
                start = i + 1 + hashes
                end = text.find('"' + "#" * hashes, start + 1)
                end = n if end < 0 else end
                lits[start] = text[start + 1:end]
                blank(start + 1, end)
                i = end + 1 + hashes
            elif self.lang == "java" and text.startswith('"""', i):
                end = text.find('"""', i + 3)
                end = n if end < 0 else end
                lits[i] = text[i + 3:end]
                blank(i + 1, end + 2)
                i = end + 3
            elif self.lang == "csharp" and two in ('@"', '$@', '@$') and '"' in text[i:i + 3]:
                start = text.index('"', i)
                j = start + 1
                while j < n:
                    if text[j] == '"' and text[j + 1:j + 2] == '"':
                        j += 2
                        continue
                    if text[j] == '"':
                        break
                    j += 1
                lits[start] = text[start + 1:j].replace('""', '"')
                blank(start + 1, j)
                i = j + 1
            elif c == '"':
                j = i + 1
                while j < n and text[j] != '"' and text[j] != "\n":
                    j += 2 if text[j] == "\\" else 1
                lits[i] = text[i + 1:j]
                blank(i + 1, j)
                i = j + 1
            elif c == "'":
                mm = _CHAR_RE.match(text, i)
                if mm:                       # a char literal; a Rust lifetime ('a) has no closing quote
                    blank(i + 1, mm.end() - 1)
                    i = mm.end()
                else:
                    i += 1
            else:
                i += 1
        return "".join(out), lits

    def line(self, pos: int) -> int:
        lo, hi = 0, len(self._nl)
        while lo < hi:
            mid = (lo + hi) // 2
            if self._nl[mid] < pos:
                lo = mid + 1
            else:
                hi = mid
        return lo + 1

    def close(self, i: int) -> int:
        """Index after the bracket that closes the one at `i` ((, [, { or <: only for those three)."""
        pairs = {"(": ")", "[": "]", "{": "}"}
        stack, j, m = [pairs[self.m[i]]], i + 1, self.m
        while j < len(m) and stack:
            c = m[j]
            if c in pairs:
                stack.append(pairs[c])
            elif c == stack[-1]:
                stack.pop()
            j += 1
        return j

    def args(self, start: int, end: int) -> list[tuple[int, int]]:
        """The (start, end) of each top-level argument between the bracket at start-1 and end-1."""
        out, depth, a, m = [], 0, start, self.m
        for j in range(start, end - 1):
            c = m[j]
            if c in "([{":
                depth += 1
            elif c in ")]}":
                depth -= 1
            elif c == "," and depth == 0:
                out.append((a, j))
                a = j + 1
        if m[a:end - 1].strip():
            out.append((a, end - 1))
        return out

    def strings(self, a: int, b: int) -> list[str]:
        """The string literals that start between a and b, in order."""
        return [v for k, v in sorted(self.lits.items()) if a <= k < b]

    def literal(self, span: tuple[int, int]) -> str | None:
        """The value of an argument that is string literals joined by `+` (Java, C#) and nothing else."""
        a, b = span
        code = self.m[a:b]
        if not code.strip():
            return None
        parts = self.strings(a, b)
        rest = re.sub(r'(?:[@$]*r?#*"[^\n]*?"#*)', "", code)
        rest = rest.replace("+", "").strip()
        if parts and not rest:
            return "".join(parts)
        return None

    def kw(self, span: tuple[int, int]) -> tuple[str, tuple[int, int]]:
        """`name = value` (Java, C#: `name: value` too) -> (name, value span); else ("", span)."""
        a, b = span
        mm = re.match(r"\s*([A-Za-z_]\w*)\s*[=:](?!=)", self.m[a:b])
        if mm:
            return mm.group(1), (a + mm.end(), b)
        return "", span


def join(*parts: str) -> str:
    return "/".join(p.strip("/") for p in parts if p and p.strip("/"))
