#!/usr/bin/env python3
"""Words for the keyword search in Postgres: the split, the stemmer and the query syntax of qmd.

Why this module exists
----------------------
qmd keeps its keyword index in SQLite FTS5 with the tokenizer `porter unicode61` and builds its FTS5
queries in `buildFTS5Query` (qmd 2.5.3, dist/store.js; qmd is MIT licensed). The Postgres backend keeps
its own postings table (bin/pg_docs.py), so it needs the same words out of the same text, or a query
finds other documents than it did. Postgres `tsvector` cannot do this: its parser keeps `doc-search`,
`graph.json` and paths as one token, and its stemmers differ from FTS5's.

So this is a port, rule for rule:
  * `tokenize` is FTS5 `unicode61` (letters, digits and private-use characters make a token; everything
    else separates; folded to lower case; simple diacritics removed) followed by FTS5's own Porter
    stemmer (sqlite3.c `fts5PorterCb`: tokens under 3 or over 64 bytes pass unchanged).
  * `fts5_query` is qmd's `buildFTS5Query`: a plain word is a prefix query, `a-b` a phrase, `"..."` a
    phrase, `-word` a NOT, positive parts joined with AND.
  * `parse_match` reads that FTS5 string back into phrases of stemmed tokens.

The stdlib sqlite3 is the reference in tests/test_pg_docs.py: its FTS5 must split every test text the
same way.
"""
from __future__ import annotations

import bisect
import re
import unicodedata

# ----------------------------------------------------------------------------- unicode61 tokenizer
_TOKEN_CATS = ("L", "N")      # categories "L* N* Co" of unicode61


def _is_token_char(ch: str) -> bool:
    o = ord(ch)
    if o < 128:
        return ch.isalnum()
    cat = unicodedata.category(ch)
    return (cat[0] in _TOKEN_CATS or cat in ("Co", "Cn")) != _in(_TOKEN_FLIP, o)


def _is_diacritic(o: int) -> bool:
    """sqlite3Fts5UnicodeIsdiacritic: some combining marks in U+0300..U+0331."""
    if o < 768 or o > 817:
        return False
    if o < 768 + 32:
        return bool(0x08029FDF & (1 << (o - 768)))
    return bool(0x000361F8 & (1 << (o - 768 - 32)))


# Generated once by probing every code point through the stdlib sqlite3 FTS5 (3.46) and kept as data:
# FTS5's tables follow an older Unicode than Python's unicodedata. Pairs of (first, last) code point.
# _TOKEN_FLIP: the category rule above gives the wrong answer for these (mostly characters assigned in
# Unicode 7 and later as symbols or marks, which FTS5 still sees as unassigned, so as token characters).
_TOKEN_FLIP = (
    0x58d, 0x58e, 0x605, 0x605, 0x61c, 0x61d, 0x7fd, 0x7ff, 0x888, 0x888, 0x890, 0x891, 0x897, 0x89f, 0x8ca,
    0x8e3, 0x8ff, 0x8ff, 0x9fd, 0x9fe, 0xa76, 0xa76, 0xafa, 0xaff, 0xb55, 0xb55, 0xc00, 0xc00, 0xc04, 0xc04,
    0xc3c, 0xc3c, 0xc77, 0xc77, 0xc81, 0xc81, 0xc84, 0xc84, 0xcf3, 0xcf3, 0xd00, 0xd01, 0xd3b, 0xd3c, 0xd4f,
    0xd4f, 0xd81, 0xd81, 0xeba, 0xeba, 0xece, 0xece, 0x1715, 0x1715, 0x180f, 0x180f, 0x1885, 0x1886, 0x19b0,
    0x19c0, 0x19c8, 0x19c9, 0x1ab0, 0x1ace, 0x1b4e, 0x1b4f, 0x1b7d, 0x1b7f, 0x1cf2, 0x1cf3, 0x1cf7, 0x1cf9,
    0x1de7, 0x1dfb, 0x2066, 0x2069, 0x20ba, 0x20c0, 0x218a, 0x218b, 0x23f4, 0x23ff, 0x2427, 0x2429, 0x2700,
    0x2700, 0x2b4d, 0x2b4f, 0x2b5a, 0x2b73, 0x2b76, 0x2b95, 0x2b97, 0x2bff, 0x2e3c, 0x2e5d, 0x2ffc, 0x2fff,
    0x31e4, 0x31e5, 0x31ef, 0x31ef, 0x32ff, 0x32ff, 0xa69e, 0xa69e, 0xa82c, 0xa82c, 0xa8c5, 0xa8c5, 0xa8fc,
    0xa8fc, 0xa8ff, 0xa8ff, 0xa9e5, 0xa9e5, 0xaa7c, 0xaa7d, 0xab5b, 0xab5b, 0xab6a, 0xab6b, 0xfbc2, 0xfbc2,
    0xfd40, 0xfd4f, 0xfdcf, 0xfdcf, 0xfdfe, 0xfdff, 0xfe27, 0xfe2f, 0xfffe, 0xffff, 0x1018c, 0x1018e,
    0x1019c, 0x1019c, 0x101a0, 0x101a0, 0x102e0, 0x102e0, 0x10376, 0x1037a, 0x1056f, 0x1056f, 0x10877,
    0x10878, 0x10ac8, 0x10ac8, 0x10ae5, 0x10ae6, 0x10af0, 0x10af6, 0x10b99, 0x10b9c, 0x10d24, 0x10d27,
    0x10d69, 0x10d6e, 0x10d8e, 0x10d8f, 0x10eab, 0x10ead, 0x10efc, 0x10eff, 0x10f46, 0x10f50, 0x10f55,
    0x10f59, 0x10f82, 0x10f89, 0x11070, 0x11070, 0x11073, 0x11074, 0x1107f, 0x1107f, 0x110c2, 0x110c2,
    0x110cd, 0x110cd, 0x11145, 0x11146, 0x11173, 0x11175, 0x111c9, 0x111cf, 0x111db, 0x111db, 0x111dd,
    0x111df, 0x1122c, 0x1123e, 0x11241, 0x11241, 0x112a9, 0x112a9, 0x112df, 0x112ea, 0x11300, 0x11303,
    0x1133b, 0x1133c, 0x1133e, 0x11344, 0x11347, 0x11348, 0x1134b, 0x1134d, 0x11357, 0x11357, 0x11362,
    0x11363, 0x11366, 0x1136c, 0x11370, 0x11374, 0x113b8, 0x113c0, 0x113c2, 0x113c2, 0x113c5, 0x113c5,
    0x113c7, 0x113ca, 0x113cc, 0x113d0, 0x113d2, 0x113d2, 0x113d4, 0x113d5, 0x113d7, 0x113d8, 0x113e1,
    0x113e2, 0x11435, 0x11446, 0x1144b, 0x1144f, 0x1145a, 0x1145b, 0x1145d, 0x1145e, 0x114b0, 0x114c3,
    0x114c6, 0x114c6, 0x115af, 0x115b5, 0x115b8, 0x115d7, 0x115dc, 0x115dd, 0x11630, 0x11643, 0x11660,
    0x1166c, 0x116b9, 0x116b9, 0x1171d, 0x1172b, 0x1173c, 0x1173f, 0x1182c, 0x1183b, 0x11930, 0x11935,
    0x11937, 0x11938, 0x1193b, 0x1193e, 0x11940, 0x11940, 0x11942, 0x11946, 0x119d1, 0x119d7, 0x119da,
    0x119e0, 0x119e2, 0x119e2, 0x119e4, 0x119e4, 0x11a01, 0x11a0a, 0x11a33, 0x11a39, 0x11a3b, 0x11a47,
    0x11a51, 0x11a5b, 0x11a8a, 0x11a9c, 0x11a9e, 0x11aa2, 0x11b00, 0x11b09, 0x11be1, 0x11be1, 0x11c2f,
    0x11c36, 0x11c38, 0x11c3f, 0x11c41, 0x11c45, 0x11c70, 0x11c71, 0x11c92, 0x11ca7, 0x11ca9, 0x11cb6,
    0x11d31, 0x11d36, 0x11d3a, 0x11d3a, 0x11d3c, 0x11d3d, 0x11d3f, 0x11d45, 0x11d47, 0x11d47, 0x11d8a,
    0x11d8e, 0x11d90, 0x11d91, 0x11d93, 0x11d97, 0x11ef3, 0x11ef8, 0x11f00, 0x11f01, 0x11f03, 0x11f03,
    0x11f34, 0x11f3a, 0x11f3e, 0x11f4f, 0x11f5a, 0x11f5a, 0x11fd5, 0x11ff1, 0x11fff, 0x11fff, 0x12474,
    0x12474, 0x12ff1, 0x12ff2, 0x13430, 0x13440, 0x13447, 0x13455, 0x1611e, 0x1612f, 0x16a6e, 0x16a6f,
    0x16af0, 0x16af5, 0x16b30, 0x16b3f, 0x16b44, 0x16b45, 0x16d6d, 0x16d6f, 0x16e97, 0x16e9a, 0x16f4f,
    0x16f4f, 0x16f7f, 0x16f87, 0x16fe2, 0x16fe2, 0x16fe4, 0x16fe4, 0x16ff0, 0x16ff1, 0x1bc9c, 0x1bca3,
    0x1cc00, 0x1ccef, 0x1cd00, 0x1ceb3, 0x1cf00, 0x1cf2d, 0x1cf30, 0x1cf46, 0x1cf50, 0x1cfc3, 0x1d1de,
    0x1d1ea, 0x1d800, 0x1da8b, 0x1da9b, 0x1da9f, 0x1daa1, 0x1daaf, 0x1e000, 0x1e006, 0x1e008, 0x1e018,
    0x1e01b, 0x1e021, 0x1e023, 0x1e024, 0x1e026, 0x1e02a, 0x1e08f, 0x1e08f, 0x1e130, 0x1e136, 0x1e14f,
    0x1e14f, 0x1e2ae, 0x1e2ae, 0x1e2ec, 0x1e2ef, 0x1e2ff, 0x1e2ff, 0x1e4ec, 0x1e4ef, 0x1e5ee, 0x1e5ef,
    0x1e5ff, 0x1e5ff, 0x1e8d0, 0x1e8d6, 0x1e944, 0x1e94a, 0x1e95e, 0x1e95f, 0x1ecac, 0x1ecac, 0x1ecb0,
    0x1ecb0, 0x1ed2e, 0x1ed2e, 0x1f0bf, 0x1f0bf, 0x1f0e0, 0x1f0f5, 0x1f10d, 0x1f10f, 0x1f12f, 0x1f12f,
    0x1f16c, 0x1f16f, 0x1f19b, 0x1f1ad, 0x1f23b, 0x1f23b, 0x1f260, 0x1f265, 0x1f321, 0x1f32f, 0x1f336,
    0x1f336, 0x1f37d, 0x1f37f, 0x1f394, 0x1f39f, 0x1f3c5, 0x1f3c5, 0x1f3cb, 0x1f3df, 0x1f3f1, 0x1f3ff,
    0x1f43f, 0x1f43f, 0x1f441, 0x1f441, 0x1f4f8, 0x1f4f8, 0x1f4fd, 0x1f4ff, 0x1f53e, 0x1f53f, 0x1f544,
    0x1f54f, 0x1f568, 0x1f5fa, 0x1f641, 0x1f644, 0x1f650, 0x1f67f, 0x1f6c6, 0x1f6d7, 0x1f6dc, 0x1f6ec,
    0x1f6f0, 0x1f6fc, 0x1f774, 0x1f776, 0x1f77b, 0x1f7d9, 0x1f7e0, 0x1f7eb, 0x1f7f0, 0x1f7f0, 0x1f800,
    0x1f80b, 0x1f810, 0x1f847, 0x1f850, 0x1f859, 0x1f860, 0x1f887, 0x1f890, 0x1f8ad, 0x1f8b0, 0x1f8bb,
    0x1f8c0, 0x1f8c1, 0x1f900, 0x1fa53, 0x1fa60, 0x1fa6d, 0x1fa70, 0x1fa7c, 0x1fa80, 0x1fa89, 0x1fa8f,
    0x1fac6, 0x1face, 0x1fadc, 0x1fadf, 0x1fae9, 0x1faf0, 0x1faf8, 0x1fb00, 0x1fb92, 0x1fb94, 0x1fbef,
)
# _NO_FOLD: letters whose lower case Python knows and FTS5 does not (case pairs added later).
_NO_FOLD = (
    0x37f, 0x37f, 0x528, 0x528, 0x52a, 0x52a, 0x52c, 0x52c, 0x52e, 0x52e, 0x13f8, 0x13fd, 0x1c80, 0x1c89,
    0x1c90, 0x1cba, 0x1cbd, 0x1cbf, 0x2c2f, 0x2c2f, 0xa698, 0xa698, 0xa69a, 0xa69a, 0xa796, 0xa796, 0xa798,
    0xa798, 0xa79a, 0xa79a, 0xa79c, 0xa79c, 0xa79e, 0xa79e, 0xa7ab, 0xa7ae, 0xa7b0, 0xa7b4, 0xa7b6, 0xa7b6,
    0xa7b8, 0xa7b8, 0xa7ba, 0xa7ba, 0xa7bc, 0xa7bc, 0xa7be, 0xa7be, 0xa7c0, 0xa7c0, 0xa7c2, 0xa7c2, 0xa7c4,
    0xa7c7, 0xa7c9, 0xa7c9, 0xa7cb, 0xa7cc, 0xa7d0, 0xa7d0, 0xa7d6, 0xa7d6, 0xa7d8, 0xa7d8, 0xa7da, 0xa7da,
    0xa7dc, 0xa7dc, 0xa7f5, 0xa7f5, 0xab70, 0xabbf, 0x104b0, 0x104d3, 0x10570, 0x1057a, 0x1057c, 0x1058a,
    0x1058c, 0x10592, 0x10594, 0x10595, 0x10c80, 0x10cb2, 0x10d50, 0x10d65, 0x118a0, 0x118bf, 0x16e40,
    0x16e5f, 0x1e900, 0x1e921,
)


def _in(table: tuple, o: int) -> bool:
    i = bisect.bisect_right(table, o)
    return i % 2 == 1 or (i > 0 and table[i - 1] == o)


_FOLD_CACHE: dict[str, str] = {}


def _fold(ch: str) -> str:
    """Lower case, and the simple diacritic removal of unicode61 (remove_diacritics=1): a Latin letter
    with one diacritic becomes its base letter; a letter with two (ǖ) stays."""
    out = _FOLD_CACHE.get(ch)
    if out is not None:
        return out
    if _in(_NO_FOLD, ord(ch)):
        _FOLD_CACHE[ch] = ch
        return ch
    low = ch.casefold()
    if len(low) != 1:                   # İ -> i + combining dot, ß -> ss: FTS5 folds one to one
        low = ch.lower()
        if len(low) != 1:
            low = unicodedata.normalize("NFD", ch)[0].lower()
    o = ord(low)
    if 0xC0 <= o < 0x250 or 0x1E00 <= o < 0x1F00:
        nfd = unicodedata.normalize("NFD", low)
        if len(nfd) == 2 and nfd[0].isascii() and unicodedata.category(nfd[1]) == "Mn":
            low = nfd[0]
    _FOLD_CACHE[ch] = low
    return low


def split_words(text: str) -> list[str]:
    """unicode61 alone: the folded tokens of `text`, without stemming."""
    out: list[str] = []
    cur: list[str] = []
    in_token = False
    for ch in text:
        if _is_token_char(ch):
            in_token = True
            f = _fold(ch)
            cur.append(f)
        elif in_token and _is_diacritic(ord(ch)):
            continue                    # a combining mark inside a word is dropped
        else:
            if in_token:
                out.append("".join(cur))
                cur, in_token = [], False
    if in_token:
        out.append("".join(cur))
    return out


# ----------------------------------------------------------------------------- FTS5 porter stemmer
def _vowel(c: str, y_is_vowel: bool) -> bool:
    return c in "aeiou" or (y_is_vowel and c == "y")


def _gobble_vc(z: bytes, n: int, prev_cons: bool) -> int:
    cons = prev_cons
    i = 0
    while i < n:
        cons = not _vowel(chr(z[i]), cons)
        if not cons:
            break
        i += 1
    i += 1
    while i < n:
        cons = not _vowel(chr(z[i]), cons)
        if cons:
            return i + 1
        i += 1
    return 0


def _m_gt0(z: bytes, n: int) -> bool:
    return bool(_gobble_vc(z, n, False))


def _m_gt1(z: bytes, n: int) -> bool:
    k = _gobble_vc(z, n, False)
    return bool(k and _gobble_vc(z[k:], n - k, True))


def _m_eq1(z: bytes, n: int) -> bool:
    k = _gobble_vc(z, n, False)
    return bool(k and not _gobble_vc(z[k:], n - k, True))


def _ostar(z: bytes, n: int) -> bool:
    if chr(z[n - 1]) in "wxy":
        return False
    mask, cons = 0, False
    for i in range(n):
        cons = not _vowel(chr(z[i]), cons)
        mask = (mask << 1) + int(cons)
    return (mask & 0x7) == 0x5


def _m_gt1_s_or_t(z: bytes, n: int) -> bool:
    return chr(z[n - 1]) in "st" and _m_gt1(z, n)


def _has_vowel(z: bytes, n: int) -> bool:
    return any(_vowel(chr(z[i]), i > 0) for i in range(n))


# (suffix, condition, replacement) per step, in the order of the generated C code (first match wins
# within the case of the second-to-last letter, as the C switch does).
_STEP2 = [("ational", _m_gt0, b"ate"), ("tional", _m_gt0, b"tion"), ("enci", _m_gt0, b"ence"),
          ("anci", _m_gt0, b"ance"), ("izer", _m_gt0, b"ize"), ("logi", _m_gt0, b"log"),
          ("bli", _m_gt0, b"ble"), ("alli", _m_gt0, b"al"), ("entli", _m_gt0, b"ent"), ("eli", _m_gt0, b"e"),
          ("ousli", _m_gt0, b"ous"), ("ization", _m_gt0, b"ize"), ("ation", _m_gt0, b"ate"),
          ("ator", _m_gt0, b"ate"), ("alism", _m_gt0, b"al"), ("iveness", _m_gt0, b"ive"),
          ("fulness", _m_gt0, b"ful"), ("ousness", _m_gt0, b"ous"), ("aliti", _m_gt0, b"al"),
          ("iviti", _m_gt0, b"ive"), ("biliti", _m_gt0, b"ble")]
_STEP3 = [("ical", _m_gt0, b"ic"), ("ness", _m_gt0, b""), ("icate", _m_gt0, b"ic"), ("iciti", _m_gt0, b"ic"),
          ("ful", _m_gt0, b""), ("ative", _m_gt0, b""), ("alize", _m_gt0, b"al")]
_STEP4 = [("al", _m_gt1, b""), ("ance", _m_gt1, b""), ("ence", _m_gt1, b""), ("er", _m_gt1, b""),
          ("ic", _m_gt1, b""), ("able", _m_gt1, b""), ("ible", _m_gt1, b""), ("ant", _m_gt1, b""),
          ("ement", _m_gt1, b""), ("ment", _m_gt1, b""), ("ent", _m_gt1, b""), ("ion", _m_gt1_s_or_t, b""),
          ("ou", _m_gt1, b""), ("ism", _m_gt1, b""), ("ate", _m_gt1, b""), ("iti", _m_gt1, b""),
          ("ous", _m_gt1, b""), ("ive", _m_gt1, b""), ("ize", _m_gt1, b"")]


def _by_case(rules):
    """Group rules by the second-to-last letter of the suffix: the C code switches on it."""
    out: dict[int, list] = {}
    for suffix, cond, rep in rules:
        out.setdefault(ord(suffix[-2]), []).append((suffix.encode(), cond, rep))
    return out


_S2, _S3, _S4 = _by_case(_STEP2), _by_case(_STEP3), _by_case(_STEP4)


def _apply(buf: bytearray, table: dict) -> None:
    n = len(buf)
    for suffix, cond, rep in table.get(buf[n - 2], ()):
        k = len(suffix)
        if n > k and buf[n - k:] == suffix:
            if cond(bytes(buf), n - k):
                del buf[n - k:]
                buf += rep
            return          # the C code stops at the first suffix that matches, applied or not


def _step1b(buf: bytearray) -> bool:
    n = len(buf)
    c = chr(buf[n - 2])
    if c == "e":
        if n > 3 and buf[n - 3:] == b"eed":
            if _m_gt0(bytes(buf), n - 3):
                del buf[n - 1:]
            return False
        if n > 2 and buf[n - 2:] == b"ed":
            if _has_vowel(bytes(buf), n - 2):
                del buf[n - 2:]
                return True
    elif c == "n":
        if n > 3 and buf[n - 3:] == b"ing":
            if _has_vowel(bytes(buf), n - 3):
                del buf[n - 3:]
                return True
    return False


def _step1b2(buf: bytearray) -> bool:
    n = len(buf)
    for suffix, rep in ((b"at", b"ate"), (b"bl", b"ble"), (b"iz", b"ize")):
        if buf[n - 2] == suffix[0]:
            if n > 2 and buf[n - 2:] == suffix:
                del buf[n - 2:]
                buf += rep
                return True
            return False
    return False


def stem(token: str) -> str:
    """FTS5's Porter stemmer on one folded token (bytes of its UTF-8, as the C code works)."""
    raw = token.encode("utf-8")
    if len(raw) > 64 or len(raw) < 3:
        return token
    buf = bytearray(raw)
    # step 1a
    n = len(buf)
    if buf[n - 1] == ord("s"):
        if buf[n - 2] == ord("e"):
            if (n > 4 and buf[n - 4] == ord("s") and buf[n - 3] == ord("s")) or (n > 3 and buf[n - 3] == ord("i")):
                del buf[n - 2:]
            else:
                del buf[n - 1:]
        elif buf[n - 2] != ord("s"):
            del buf[n - 1:]
    # step 1b
    if _step1b(buf):
        if not _step1b2(buf):
            c = chr(buf[-1])
            if not _vowel(c, False) and c not in "lsz" and len(buf) > 1 and buf[-1] == buf[-2]:
                del buf[-1:]
            elif _m_eq1(bytes(buf), len(buf)) and _ostar(bytes(buf), len(buf)):
                buf += b"e"
    # step 1c
    if buf[-1] == ord("y") and _has_vowel(bytes(buf), len(buf) - 1):
        buf[-1] = ord("i")
    # steps 2 to 4
    _apply(buf, _S2)
    _apply(buf, _S3)
    _apply(buf, _S4)
    # step 5a
    n = len(buf)
    if buf[n - 1] == ord("e"):
        b = bytes(buf)
        if _m_gt1(b, n - 1) or (_m_eq1(b, n - 1) and not _ostar(b, n - 1)):
            del buf[n - 1:]
    # step 5b
    n = len(buf)
    if n > 1 and buf[n - 1] == ord("l") and buf[n - 2] == ord("l") and _m_gt1(bytes(buf), n - 1):
        del buf[n - 1:]
    return buf.decode("utf-8", errors="surrogateescape")


_STEM_CACHE: dict[str, str] = {}


def tokenize(text: str) -> list[str]:
    """FTS5 `porter unicode61`: the stemmed tokens of `text`, in order."""
    out = []
    for w in split_words(text):
        s = _STEM_CACHE.get(w)
        if s is None:
            s = _STEM_CACHE[w] = stem(w)
        out.append(s)
    return out


# ----------------------------------------------------------------------------- numbers as one term
# A number written with dots, dashes or slashes between its digit groups: a case number `2021-43-01`, an
# article `4.1`, a date `03.11.2022`. unicode61 splits it into words that half the documents hold
# (`2021`, `43`, `01`); the joined term (`20214301`) names that one number. qmd's query sanitizer glues
# such a word the same way (`4.1` -> `41`), so a plain keyword query finds the joined term as it is.
_JOINED = re.compile(r"(?<![\w])[0-9]+(?:[-./][0-9]+)+(?![\w])")
JOINED_MAX = 40          # longer runs (a table of numbers without spaces) are not one number


def joined_numbers(text: str) -> list[tuple[str, int]]:
    """[(joined digits, position of its first part in `split_words(text)`)] of every such number."""
    out: list[tuple[str, int]] = []
    pos, last = 0, 0
    for m in _JOINED.finditer(text):
        pos += len(split_words(text[last:m.start()]))
        last = m.start()
        term = re.sub(r"[^0-9]", "", m.group())
        if len(term) <= JOINED_MAX:
            out.append((term, pos))
    return out


# ----------------------------------------------------------------------------- qmd's query syntax
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a" \
            "\u2028\u2029\u202f\u205f\u3000\ufeff"


def _is_letter_or_digit(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "LN"


def _sanitize_term(term: str) -> str:
    """qmd sanitizeFTS5Term: keep letters, digits, `'` and `_`; lower case."""
    return "".join(ch for ch in term if _is_letter_or_digit(ch) or ch in "'_").lower()


def _is_hyphenated(token: str) -> bool:
    """qmd isHyphenatedToken: /^[\\p{L}\\p{N}][\\p{L}\\p{N}'-]*-[\\p{L}\\p{N}][\\p{L}\\p{N}'-]*$/u"""
    ok = lambda ch: _is_letter_or_digit(ch) or ch in "'-"  # noqa: E731
    if not token or not _is_letter_or_digit(token[0]) or not all(ok(ch) for ch in token):
        return False
    # a "-" followed by a letter or digit, somewhere after the first character
    return any(token[i] == "-" and i + 1 < len(token) and _is_letter_or_digit(token[i + 1])
               for i in range(1, len(token)))


def _sanitize_phrase(phrase: str) -> str:
    """qmd sanitizeFTS5Phrase (CJK spacing left out: see the module docstring of bin/pg_docs.py)."""
    parts = re.split(f"[{_JS_SPACE}]+", phrase)
    return " ".join(p for p in (_sanitize_term(t) for t in parts) if p)


def fts5_query(query: str) -> str | None:
    """qmd buildFTS5Query: the FTS5 MATCH string of one `lex:` query, None when nothing is left."""
    positive: list[str] = []
    negative: list[str] = []
    s = query.strip(_JS_SPACE)
    i = 0
    while i < len(s):
        while i < len(s) and s[i] in _JS_SPACE:
            i += 1
        if i >= len(s):
            break
        negated = s[i] == "-"
        if negated:
            i += 1
        if i < len(s) and s[i] == '"':
            start = i + 1
            i += 1
            while i < len(s) and s[i] != '"':
                i += 1
            phrase = s[start:i].strip(_JS_SPACE)
            i += 1
            if phrase:
                sanitized = _sanitize_phrase(phrase)
                if sanitized:
                    (negative if negated else positive).append(f'"{sanitized}"')
        else:
            start = i
            while i < len(s) and s[i] not in _JS_SPACE and s[i] != '"':
                i += 1
            term = s[start:i]
            if _is_hyphenated(term):
                sanitized = " ".join(p for p in (_sanitize_term(t) for t in term.split("-")) if p)
                if sanitized:
                    (negative if negated else positive).append(f'"{sanitized}"')
            else:
                sanitized = _sanitize_term(term)
                if sanitized:
                    (negative if negated else positive).append(f'"{sanitized}"*')
    if not positive:
        return None
    out = " AND ".join(positive)
    for neg in negative:
        out = f"{out} NOT {neg}"
    return out


Phrase = tuple[tuple[str, ...], bool]   # (stemmed tokens, last token is a prefix)

_PART = re.compile(r'\s*(?:(AND|NOT)\s+)?"([^"]*)"(\*?)')


def parse_match(match: str) -> tuple[list[Phrase], list[Phrase]]:
    """An FTS5 string of the shape `fts5_query` makes -> (phrases that must match, phrases that must not).

    Only that shape: quoted phrases, an optional `*`, joined by AND / NOT. A phrase with no token left
    (all punctuation) matches nothing in FTS5 and is kept as an empty phrase."""
    positive: list[Phrase] = []
    negative: list[Phrase] = []
    pos = 0
    first = True
    while pos < len(match):
        if not match[pos:].strip():
            break
        m = _PART.match(match, pos)
        if not m or (first and m.group(1)) or (not first and not m.group(1)):
            raise ValueError(f"unsupported FTS5 query: {match!r}")
        tokens = tuple(tokenize(m.group(2)))
        (negative if m.group(1) == "NOT" else positive).append((tokens, bool(m.group(3))))
        pos = m.end()
        first = False
    return positive, negative
