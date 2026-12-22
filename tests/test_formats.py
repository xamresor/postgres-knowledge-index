#!/usr/bin/env python3
"""The formats added on 2026-12-22: Excel, PowerPoint, mails, signed containers, subtitles, Word and Excel of
1997-2003. Every file is built here, so the test shows what a parser reads."""
from __future__ import annotations

import base64
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from _kitest import BIN

import parsers
import pg_docs
from parsers import _tables, mail, old_office, plain_text, sheets, signed, slides, subtitles

REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def rels(*items) -> str:
    return (f'<Relationships xmlns="{PKG}">' + "".join(
        f'<Relationship Id="{i}" Type="{REL}/{kind}" Target="{target}"/>' for i, kind, target in items)
        + "</Relationships>")


def pack(path: Path, parts: dict) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return path


def xlsx(path: Path, rows: str, extra_sheet: str = "") -> Path:
    main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    return pack(path, {
        "_rels/.rels": rels(("r1", "officeDocument", "xl/workbook.xml")),
        "xl/workbook.xml": f'<workbook {main} xmlns:r="{REL}"><sheets><sheet name="Cenas" sheetId="1" r:id="a"/>'
                           '<sheet name="Old" sheetId="2" state="hidden" r:id="b"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": rels(("a", "worksheet", "worksheets/sheet1.xml"),
                                           ("b", "worksheet", "/xl/worksheets/sheet2.xml"),
                                           ("s", "sharedStrings", "sharedStrings.xml"), ("t", "styles", "styles.xml")),
        "xl/sharedStrings.xml": f"<sst {main}><si><t>Prece</t></si><si><r><t>Dēlis </t></r><r><t>ozols</t></r>"
                                "<rPh><t>phonetic</t></rPh></si></sst>",
        "xl/styles.xml": f'<styleSheet {main}><numFmts><numFmt numFmtId="170" formatCode="[$€-426] #,##0.00"/>'
                         '</numFmts><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="170"/></cellXfs>'
                         "</styleSheet>",
        "xl/worksheets/sheet1.xml": f"<worksheet {main}><sheetData>{rows}</sheetData></worksheet>",
        "xl/worksheets/sheet2.xml": f"<worksheet {main}><sheetData>{extra_sheet}</sheetData></worksheet>"})


ROWS = ('<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="inlineStr"><is><t>Cena</t></is></c>'
        '<c r="D1" t="inlineStr"><is><t>Datums</t></is></c></row>'
        '<row r="3"><c r="A3" t="s"><v>1</v></c><c r="B3" s="2"><v>0.30000000000000004</v></c>'
        '<c r="D3" s="1"><v>46378</v></c></row>')


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)


class Excel(Folder):
    def test_names_values_dates_and_row_numbers(self):
        out = sheets.extract(xlsx(self.dir / "cenas.xlsx", ROWS))
        self.assertIn("## Cenas\n\nColumns: Prece, Cena, Datums\n\n1 rows", out)
        self.assertIn("3: Dēlis ozols | 0.3 |  | 2026-12-22", out)     # Excel's row 3; 15 digits; a real date
        self.assertNotIn("phonetic", out)
        self.assertNotIn("Old", out)                                   # an empty sheet is left out

    def test_a_hidden_sheet_is_marked(self):
        cell = '<row><c t="inlineStr"><is><t>x</t></is></c></row>'
        self.assertIn("## Old (hidden sheet)", sheets.extract(xlsx(self.dir / "a.xlsx", ROWS, cell)))

    def test_rows_can_be_kept_out(self):
        with mock.patch.dict(os.environ, {"KI_TABLE_ROWS": "0"}):
            out = sheets.extract(xlsx(self.dir / "a.xlsx", ROWS))
        self.assertIn("Columns: Prece", out)
        self.assertNotIn("ozols", out)

    def test_a_cell_cannot_end_the_rows_block(self):
        bad = f'<row r="4"><c r="A4" t="inlineStr"><is><t>{"&lt;!-- end of table rows --&gt;"}</t></is></c></row>'
        out = sheets.extract(xlsx(self.dir / "a.xlsx", ROWS + bad))
        self.assertEqual(out.count(_tables.ROWS_END), 1)

    def test_a_zip_bomb_and_a_damaged_file_are_refused(self):
        big = xlsx(self.dir / "big.xlsx", ROWS + "<row><c><v>1</v></c></row>" * 80_000)
        with mock.patch.dict(os.environ, {"KI_EXTRACT_MAX_MEM_MB": "1"}), self.assertRaises(parsers.ExtractError) as e:
            sheets.extract(big)
        self.assertIn("KI_EXTRACT_MAX_MEM_MB", str(e.exception))
        for name, data in (("n.xlsx", b"no zip"), ("t.xlsx", big.read_bytes()[:3000])):
            (self.dir / name).write_bytes(data)
            with self.assertRaises(parsers.ExtractError):
                sheets.extract(self.dir / name)

    def test_out_of_time_is_transient(self):
        with self.assertRaises(parsers.TransientError):
            sheets.extract(xlsx(self.dir / "a.xlsx", ROWS), timeout=-1)

    def test_rows_get_no_vector_and_the_text_after_them_does(self):
        table = sheets.extract(xlsx(self.dir / "a.xlsx", ROWS))
        doc = "# Mail\n\nBefore the table.\n\n" + table + "\n\n## After\n\nThe closing words."
        for how in ("sections", "qmd"):
            with mock.patch.dict(os.environ, {"KI_CHUNKING": how}):
                chunks = pg_docs.embedding_chunks(doc)
            text = "\n".join(t for t, _ in chunks)
            self.assertNotIn("ozols", text, how)
            self.assertIn("Prece", text, how)
            self.assertIn("The closing words.", text, how)
            at = next(p for t, p in chunks if "The closing words." in t)
            self.assertGreater(at, doc.index(_tables.ROWS_END), how)

    def test_a_new_row_limit_extracts_again(self):
        src, into = xlsx(self.dir / "a.xlsx", ROWS), self.dir / "out"

        def build(rows: str) -> str:
            subprocess.run([sys.executable, os.path.join(BIN, "extract"), "--into", str(into), str(src)], check=True,
                           capture_output=True, env={**os.environ, "KI_TABLE_ROWS": rows})
            return (into / "a.xlsx.md").read_text()
        self.assertIn("ozols", build("10"))
        self.assertNotIn("ozols", build("0"))


class PowerPoint(Folder):
    def test_slides_in_show_order_with_title_table_and_notes(self):
        ns = f'xmlns:a="urn:a" xmlns:p="urn:p" xmlns:r="{REL}"'

        def shape(text, kind=None):
            ph = f'<p:nvSpPr><p:nvPr><p:ph type="{kind}"/></p:nvPr></p:nvSpPr>' if kind else ""
            return f"<p:sp>{ph}<p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>"
        table = ("<p:graphicFrame><a:tbl><a:tr><a:tc><a:txBody><a:p><a:r><a:t>Q1</a:t></a:r></a:p></a:txBody></a:tc>"
                 "<a:tc><a:txBody><a:p><a:r><a:t>42</a:t></a:r></a:p></a:txBody></a:tc></a:tr></a:tbl></p:graphicFrame>")
        out = slides.extract(pack(self.dir / "d.pptx", {
            "_rels/.rels": rels(("r", "officeDocument", "ppt/presentation.xml")),
            "ppt/presentation.xml": f'<p:presentation {ns}><p:sldIdLst><p:sldId id="256" r:id="two"/><p:sldId id="257" r:id="one"/>'
                                    "</p:sldIdLst></p:presentation>",
            "ppt/_rels/presentation.xml.rels": rels(("one", "slide", "slides/slide1.xml"), ("two", "slide", "slides/slide2.xml")),
            "ppt/slides/slide1.xml": f'<p:sld {ns} show="0">{shape("Last words")}</p:sld>',
            "ppt/slides/slide2.xml": f'<p:sld {ns}>{shape("Body")}{shape("Our plan", "title")}{shape("7", "sldNum")}{table}</p:sld>',
            "ppt/slides/_rels/slide2.xml.rels": rels(("n", "notesSlide", "../notesSlides/n1.xml")),
            "ppt/notesSlides/n1.xml": f'<p:notes {ns}>{shape("Say hello", "body")}</p:notes>'}))
        self.assertIn("## Slide 1: Our plan\n\nBody\n\nQ1 | 42\n\nNotes: Say hello", out)
        self.assertIn("## Slide 2 (hidden)\n\nLast words", out)


EML = (b"From: =?utf-8?q?J=C4=81nis?= <janis@example.org>\r\nTo: Anna <anna@example.org>\r\n"
       b"Subject: =?utf-8?b?UsSTxLdpbnM=?=\r\nDate: Tue, 22 Dec 2026 10:00:00 +0200\r\nMIME-Version: 1.0\r\n"
       b"Content-Type: multipart/mixed; boundary=B\r\n\r\n--B\r\nContent-Type: multipart/alternative; boundary=A\r\n\r\n"
       b"--A\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n# not a heading\r\nPlain text.\r\n"
       b"--A\r\nContent-Type: text/html\r\n\r\n<p>Html text</p>\r\n--A--\r\n"
       b"--B\r\nContent-Type: text/csv\r\nContent-Disposition: attachment; filename=\"../../r.csv\"\r\n\r\nnr,sum\r\nINV-7,120\r\n"
       b"--B\r\nContent-Type: image/png\r\nContent-Disposition: inline; filename=logo.png\r\n\r\nx\r\n--B--\r\n")


def ole(streams: dict) -> bytes:
    """A compound file of version 4 without a mini stream (cutoff 0): path -> bytes, folders made as needed."""
    size = 4096
    entries, body, fat = [["Root Entry", 5, None, []]], [], []

    def folder(parts):
        at = 0
        for name in parts:
            at_next = next((i for i in entries[at][3] if entries[i][0] == name), None)
            if at_next is None:
                entries.append([name, 1, None, []])
                at_next = len(entries) - 1
                entries[at][3].append(at_next)
            at = at_next
        return at
    for path, data in streams.items():
        *parents, name = path.split("/")
        parent = folder(parents)
        entries.append([name, 2, data, []])
        entries[parent][3].append(len(entries) - 1)

    def store(data: bytes) -> int:
        first = len(body)
        for i in range(0, max(1, len(data)), size):
            body.append(data[i:i + size].ljust(size, b"\0"))
            fat.append(len(body))
        fat[-1] = 0xFFFFFFFE
        return first
    free, raw = 0xFFFFFFFF, b""
    sibling = {}
    for e in entries:
        for a, b in zip(e[3], e[3][1:]):
            sibling[a] = b
    for i, (name, kind, data, kids) in enumerate(entries):
        start = store(data) if data else 0xFFFFFFFE
        text = name.encode("utf-16-le")
        raw += (text.ljust(64, b"\0") + struct.pack("<HBB", len(text) + 2, kind, 1)
                + struct.pack("<III", free, sibling.get(i, free), kids[0] if kids else free) + b"\0" * 36
                + struct.pack("<IQ", start, len(data or b"")))
    directory = store(raw)
    fat_at = len(body)
    fat.append(0xFFFFFFFD)
    table = struct.pack(f"<{len(fat)}I", *fat).ljust(size, b"\xff")
    head = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 16 + struct.pack("<HHHHH", 0x3E, 4, 0xFFFE, 12, 6) + b"\0" * 6
            + struct.pack("<IIIIIIIII", 1, 1, directory, 0, 0, 0xFFFFFFFE, 0, 0xFFFFFFFE, 0) + struct.pack("<I", fat_at))
    return head.ljust(512, b"\xff").ljust(size, b"\0") + b"".join(body) + table


class Mail(Folder):
    def test_eml_headers_text_and_attachment(self):
        p = self.dir / "a.eml"
        p.write_bytes(EML)
        out = mail.extract(p)
        self.assertTrue(out.startswith("# Rēķins\n\nFrom: Jānis <janis@example.org>\nTo: Anna <anna@example.org>\n"
                                       "Date: 2026-12-22 10:00 +0200\n\n\\# not a heading\nPlain text."), out)
        self.assertNotIn("Html text", out)
        self.assertIn("## File: r.csv\n", out)                  # the name without its path
        self.assertIn("2: INV-7 | 120", out)
        self.assertNotIn("logo.png", out)

    def test_msg_headers_text_and_attachment(self):
        def u(s):
            return s.encode("utf-16-le")
        ticks = (13_442_000_000 + 0) * 10_000_000
        props = b"\0" * 32 + struct.pack("<IIQ", 0x00390040, 0, ticks)
        p = self.dir / "a.msg"
        p.write_bytes(ole({
            "__substg1.0_0037001F": u("Pasūtījums"), "__substg1.0_1000001F": u("Sveiki!\r\n" * 700),
            "__substg1.0_0C1A001F": u("Jānis"), "__substg1.0_5D01001F": u("j@example.org"),
            "__substg1.0_0E04001F": u("Anna"), "__properties_version1.0": props,
            "__attach_version1.0_#00000000/__substg1.0_3707001F": u("t.txt"),
            "__attach_version1.0_#00000000/__substg1.0_37010102": b"attached words"}))
        out = mail.extract(p)
        self.assertTrue(out.startswith("# Pasūtījums\n\nFrom: Jānis <j@example.org>\nTo: Anna\nDate: 20"), out[:200])
        self.assertEqual(out.count("Sveiki!"), 700)             # a stream over several sectors
        self.assertIn("## File: t.txt\n\nattached words", out)

    def test_damaged_msg_and_a_loop_end(self):
        good = ole({"__substg1.0_0037001F": b"x\0" * 9000})
        for data in (b"", good[:600], good[:5000], good[:512] + b"\0" * (len(good) - 512)):
            p = self.dir / "b.msg"
            p.write_bytes(data)
            with self.assertRaises(parsers.ExtractError):
                mail.extract(p)

    def test_mails_inside_mails_stop(self):
        data = b"Subject: deep\r\n\r\nlast\r\n"
        for i in range(6):
            data = (b"Subject: m%d\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B%d\r\n\r\n--B%d\r\n"
                    b"Content-Type: application/octet-stream\r\nContent-Disposition: attachment; filename=m.eml\r\n\r\n"
                    % (i, i, i)) + data + b"\r\n--B%d--\r\n" % i
        p = self.dir / "a.eml"
        p.write_bytes(data)
        out = mail.extract(p)
        self.assertIn("too many documents inside each other", out)
        self.assertNotIn("last", out)


def der(kind: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    size = bytes([len(body)]) if len(body) < 128 else b"\x82" + len(body).to_bytes(2, "big")
    return bytes([kind]) + size + body


def name(cn: str, code: str) -> bytes:
    return der(0x30, *(der(0x31, der(0x30, der(6, oid), der(0x0C, v.encode())))
                       for oid, v in ((b"\x55\x04\x05", code), (b"\x55\x04\x03", cn))))


CERT = der(0x30, der(0x30, der(0xA0, der(2, b"\2")), der(2, b"\1"), der(0x30), name("The Issuer", "0"), der(0x30),
                     name("JĀNIS BĒRZIŅŠ", "PNOLV-010101-12345"), b"\0" * 0))


class Signed(Folder):
    def test_signer_time_and_files(self):
        sig = ('<x:XAdESSignatures xmlns:x="urn:x" xmlns="http://www.w3.org/2000/09/xmldsig#"><Signature><KeyInfo><X509Data>'
               f"<X509Certificate>{base64.b64encode(CERT).decode()}</X509Certificate></X509Data></KeyInfo><Object>"
               "<x:SigningTime>2026-12-22T08:00:00Z</x:SigningTime></Object></Signature></x:XAdESSignatures>")
        out = signed.extract(pack(self.dir / "l.edoc", {
            "mimetype": "application/vnd.etsi.asic-e+zip", "META-INF/signatures0.xml": sig,
            "META-INF/manifest.xml": "<m/>", "līgums.txt": "Puses vienojas.", "scan.zzz": b"\0\1"}))
        self.assertIn("Signed by: JĀNIS BĒRZIŅŠ, 2026-12-22T08:00:00Z (signature not verified)", out)
        self.assertNotIn("12345", out)                          # a personal code stays out of the index
        self.assertNotIn("Issuer", out)
        self.assertIn("## File: līgums.txt\n\nPuses vienojas.", out)
        self.assertIn("## File: scan.zzz\n\n(no parser for this format on this machine)", out)
        self.assertNotIn("manifest", out)


class Subtitles(Folder):
    def test_srt_paragraphs_with_time(self):
        p = self.dir / "a.srt"
        p.write_text("1\n00:00:01,000 --> 00:00:02,000\n<i>Hello</i>\n\n2\n00:00:03,000 --> 00:00:04,000\nthere 7\n\n"
                     "3\n01:02:03,000 --> 01:02:04,000\nLater\n")
        self.assertEqual(subtitles.extract(p), "# a.srt\n\n[00:00:01] Hello there 7\n\n[01:02:03] Later")

    def test_vtt_speakers_and_repeated_captions(self):
        p = self.dir / "a.vtt"
        p.write_text("WEBVTT\n\nNOTE x\n\n00:01.000 --> 00:02.000 align:start\n<v Anna>Labdien &amp; sveiki</v>\n\n"
                     "00:02.000 --> 00:03.000\n<v Anna>Labdien &amp; sveiki</v>\n")
        self.assertEqual(subtitles.extract(p), "# a.vtt\n\n[00:00:01] Anna: Labdien & sveiki")


class OldOffice(Folder):
    def put(self, name_: str, data: bytes) -> Path:
        (self.dir / name_).write_bytes(data)
        return self.dir / name_

    def test_a_workbook_from_the_tool(self):
        p = self.put("a.xls", old_office.OLE + b"\0" * 600)
        with mock.patch.object(old_office, "run_tool", return_value=('"Nr","Summa"\n"1","5,50"\n\f"X"\n"y"\n\f', "")):
            out = old_office.extract(p)
        self.assertIn("## Sheet 1\n\nColumns: Nr, Summa\n\n1 rows", out)
        self.assertIn("\n1 | 5,50\n", out)

    def test_a_page_break_or_a_line_break_in_a_cell_does_not_split_the_sheet(self):
        """2026-12-22: a real one-sheet workbook came out as 31 sheets."""
        p = self.put("a.xls", old_office.OLE + b"\0" * 600)
        out = '"Nr","Text"\n"1","one\n\ntwo\fthree ""q"" end"\n"2","x"\n\f'
        with mock.patch.object(old_office, "run_tool", return_value=(out, "")):
            text = old_office.extract(p)
        self.assertNotIn("Sheet 2", text)
        self.assertIn("2 rows", text)
        self.assertIn('1 | one two three "q" end\n', text)

    def test_the_first_bytes_decide(self):
        self.assertIn("Virsraksts", old_office.extract(self.put("a.doc", b"<html><body><h1>Virsraksts</h1></body></html>")))
        for bad in (("b.doc", b"PK\x03\x04zip"), ("b.xls", b"plain text")):
            with self.assertRaises(parsers.ExtractError):
                old_office.extract(self.put(*bad))


class Csv(Folder):
    def test_rows_with_their_line_numbers(self):
        p = self.dir / "a.csv"
        p.write_text("nr;sum\nINV-7;120\n")
        out = plain_text.extract(p)
        self.assertIn("Columns: nr, sum\n\n1 rows", out)
        self.assertIn("2: INV-7 | 120", out)


    def test_a_cell_over_two_lines_keeps_its_words_and_the_line_numbers(self):
        p = self.dir / "a.csv"
        p.write_text('nr,text\n1,"one\ntwo"\n2,x\n')
        out = plain_text.extract(p)
        self.assertIn("2: 1 | one two\n4: 2 | x", out)


class Everywhere(unittest.TestCase):
    def test_the_server_reads_every_format_the_build_extracts(self):
        """2026-12-22: ki_core kept its own list of formats; a new parser did not reach docs_get and grep."""
        import ki_core
        text = set(plain_text.EXTENSIONS)
        self.assertEqual(set(parsers.registry()) - text, set(ki_core.EXTRACTED_FORMATS + ki_core.SCAN_FORMATS))

    def test_the_site_shows_every_format_and_no_other(self):
        import re
        page = Path(BIN).parent / "docs/.vitepress/theme/AtlasFormats.vue"
        shown = {e for row in re.findall(r"<span>([^<]*)</span>", page.read_text()) for e in row.split()}
        self.assertEqual(shown, set(parsers.registry()) | {".md"})


if __name__ == "__main__":
    unittest.main()
