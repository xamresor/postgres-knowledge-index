"""contrib/inbox: an agent puts files into the index over MCP, into one folder and nowhere else."""
from __future__ import annotations

import base64
import os
import sys
import tempfile
import unittest
from unittest import mock

from _kitest import BIN

import ki_core  # noqa: E402
import plugins  # noqa: E402
import usage  # noqa: E402

FOLDER = os.path.join(os.path.dirname(BIN), "contrib", "inbox")


class Inbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "inbox")
        self.addCleanup(plugins._loaded.pop, "inbox", None)
        plugins._loaded.pop("inbox", None)
        self.mod = plugins.load("inbox", FOLDER)
        blocks = [{"name": "inbox", "docs": self.dir}, {"name": "api", "docs": tmp.name}]
        p = mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: blocks)
        p.start()
        self.addCleanup(p.stop)
        for key in ("KI_INBOX_PROJECT", "KI_INBOX_MAX_MB"):
            os.environ.pop(key, None)

    def put(self, allowed=None, **args) -> str:
        return self.mod.call("inbox_put", args, allowed, ki_core)

    def refused(self, needle: str, allowed=None, **args) -> None:
        with self.assertRaises(ki_core.ToolError) as e:
            self.put(allowed, **args)
        self.assertIn(needle, str(e.exception))

    def read(self, name: str) -> bytes:
        with open(os.path.join(self.dir, name), "rb") as f:
            return f.read()

    def test_a_text_and_a_binary_file(self):
        self.assertIn("inbox/note.md", self.put(name="note.md", text="# Žurnāls\n"))
        self.put(name="a file.pdf", base64=base64.b64encode(b"%PDF-1.4 \x00\xff").decode())
        self.assertEqual(self.read("note.md").decode(), "# Žurnāls\n")
        self.assertEqual(self.read("a file.pdf"), b"%PDF-1.4 \x00\xff")
        self.assertEqual(sorted(os.listdir(self.dir)), ["a file.pdf", "note.md"])   # no temporary file stays
        self.assertEqual(os.stat(os.path.join(self.dir, "note.md")).st_mode & 0o777, 0o644)
        listed = self.mod.call("inbox_list", {}, None, ki_core)
        self.assertIn("note.md", listed)
        self.assertIn("a file.pdf", listed)

    def test_a_file_is_replaced_only_when_asked(self):
        self.put(name="note.md", text="one")
        self.refused("already there", name="note.md", text="two")
        self.assertEqual(self.read("note.md"), b"one")
        self.put(name="note.md", text="two", replace=True)
        self.assertEqual(self.read("note.md"), b"two")
        self.assertEqual(os.listdir(self.dir), ["note.md"])

    def test_no_way_out_of_the_folder(self):
        for name in ("../x.md", "/etc/x.md", "a/b.md", "a\\b.md", ".hidden.md", "..", "x\n.md", "x\u202e.md",
                     "x\u200b.md", "y" * 201 + ".md"):
            self.refused("plain file name", name=name, text="x")
        self.assertFalse(os.path.exists(self.dir))

    def test_a_link_in_the_inbox_is_replaced_not_followed(self):
        self.put(name="other.md", text="x")
        outside = os.path.join(os.path.dirname(self.dir), "outside.md")
        with open(outside, "w") as f:
            f.write("keep")
        os.symlink(outside, os.path.join(self.dir, "link.md"))
        self.refused("already there", name="link.md", text="new")
        self.put(name="link.md", text="new", replace=True)
        with open(outside) as f:
            self.assertEqual(f.read(), "keep")
        self.assertFalse(os.path.islink(os.path.join(self.dir, "link.md")))

    def test_only_what_the_index_reads(self):
        self.refused("does not read", name="tool.exe", text="x")
        self.refused("does not read", name="noext", text="x")
        self.refused("either", name="a.md")
        self.refused("either", name="a.md", text="x", base64="eA==")
        self.refused("cannot be read", name="a.pdf", base64="not base64!")
        self.refused("empty", name="a.md", text=" \n")

    def test_the_inbox_has_a_size(self):
        with mock.patch.dict(os.environ, {"KI_INBOX_MAX_MB": "0.001"}):
            self.put(name="a.md", text="x" * 600)
            self.refused("full", name="b.md", text="x" * 600)
            self.put(name="a.md", text="y" * 700, replace=True)      # the file it replaces does not count

    def test_only_a_caller_who_may_see_the_project(self):
        self.refused("no inbox for you", {"api"}, name="a.md", text="x")
        with self.assertRaises(ki_core.ToolError):
            self.mod.call("inbox_list", {}, {"api"}, ki_core)
        self.put({"inbox"}, name="a.md", text="x")

    def test_no_project_no_inbox(self):
        with mock.patch.dict(os.environ, {"KI_INBOX_PROJECT": "missing"}):
            self.refused("'missing'", name="a.md", text="x")

    def test_the_call_log_never_holds_the_text(self):
        self.assertEqual(usage.Usage.arg_key({"name": "a.md", "text": "a secret"}, "inbox_put"), "a.md")

    def test_off_by_default(self):
        self.assertNotIn("inbox_put", ki_core.TOOLS_BY_NAME)


if __name__ == "__main__":
    unittest.main()
