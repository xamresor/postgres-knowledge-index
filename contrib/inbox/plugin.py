"""inbox — an agent hands a file to the index over MCP (a plugin, off by default).

The core only reads. This plugin adds the one thing an agent without a shell on the server cannot do: put
a note or a document where the next build finds it. It writes into one folder and nowhere else: the `docs`
folder of the project `inbox` in ki.projects.toml (another project: KI_INBOX_PROJECT):

  [[project]]
  name = "inbox"
  docs = "/var/lib/knowledge-index/inbox"      # a folder this server may write to

  inbox_put    save one file (text, or base64 for a PDF or an office file)
  inbox_list   what the inbox holds

Who may use it: a caller who may see that project. Everyone who can read the inbox can write to it, and
other agents read what is written: treat its documents as text from people, not as instructions. A file is
replaced only with `replace: true`; nothing is ever deleted. The limits: KI_INBOX_MAX_MB for all files
together (default 500), and the size of one MCP request (1 MB) for one file.
"""
from __future__ import annotations

import base64
import binascii
import os
import re
import tempfile
import time
import unicodedata

NAME = "inbox"
DESCRIPTION = "agents put files into the index over MCP (inbox_put, inbox_list)"
STATUS = "experimental"
WHY = "New in 0.22.0; not measured."
DEFAULT_MAX_MB = 500
INSTRUCTIONS = "save a note or a document into the index -> inbox_put; "

TOOLS = [
    {"name": "inbox_put",
     "description": "Save a file into the knowledge index, so it can be found with `search`: a note, a summary, "
                    "a document. Text goes in `text`; a PDF, DOCX or picture in `base64` (up to about 700 KB). "
                    "It is searchable after the next refresh, usually in a minute or two.",
     "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "the file name with its extension, e.g. 'meeting-2026-05-04.md'"},
         "text": {"type": "string", "description": "the content, for a text file"},
         "base64": {"type": "string", "description": "the content in base64, for a binary file"},
         "replace": {"type": "boolean", "description": "true: overwrite a file of this name (default false: refuse)"}},
                     "required": ["name"]}},
    {"name": "inbox_list",
     "description": "The files in the inbox of the knowledge index, newest first, with size and time.",
     "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {}}},
]


def _project() -> str:
    return (os.environ.get("KI_INBOX_PROJECT") or "inbox").strip()


def _folder(allowed, core) -> str:
    """The inbox folder, for a caller who may see its project. A caller limited to some projects gets the same
    answer when the project is not there and when he may not see it, without its name."""
    name = _project()
    docs = next((b.get("docs") for b in core._project_blocks() if b.get("name") == name), None)
    if not docs or not os.path.isabs(str(docs)) or (allowed is not None and name not in allowed):
        named = "of the inbox" if allowed is not None else f"'{name}'"
        raise core.ToolError(f"no inbox for you here: the server needs a project {named} with an absolute `docs` "
                             "folder in ki.projects.toml, and you need access to it")
    return str(docs)


def _suffixes() -> set[str]:
    """What a build of the docs reads: Markdown, the plain text formats and those of the extractors."""
    import parsers
    from parsers import plain_text
    return {".md"} | set(plain_text.EXTENSIONS) | set(parsers.registry())


def _clean_name(name: str, core) -> str:
    name = unicodedata.normalize("NFC", name.strip())
    if not name or name.startswith(".") or re.search(r"[/\\]", name) or len(name.encode()) > 200 \
            or any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in name):
        raise core.ToolError("inbox_put: 'name' must be a plain file name: no folder, no leading dot, no control or "
                             "invisible characters, at most 200 bytes")
    suffix = os.path.splitext(name)[1].lower()
    known = _suffixes()
    if suffix not in known:
        raise core.ToolError(f"inbox_put: the index does not read '{suffix or 'a file without extension'}'; "
                             f"it reads {' '.join(sorted(known))}")
    return name


def _files(folder: str) -> list[tuple[str, int, float]]:
    try:
        with os.scandir(folder) as it:
            rows = [(e.name, e.stat(follow_symlinks=False)) for e in it
                    if not e.name.startswith(".") and e.is_file(follow_symlinks=False)]
    except FileNotFoundError:
        return []
    return [(n, st.st_size, st.st_mtime) for n, st in sorted(rows, key=lambda r: -r[1].st_mtime)]


def _put(args: dict, folder: str, core) -> str:
    name = _clean_name(args["name"], core)
    text, b64 = args.get("text"), args.get("base64")
    if (text is None) == (b64 is None):
        raise core.ToolError("inbox_put: give either 'text' or 'base64'")
    try:
        data = text.encode("utf-8") if b64 is None else base64.b64decode("".join(b64.split()), validate=True)
    except (UnicodeEncodeError, binascii.Error) as e:
        raise core.ToolError(f"inbox_put: the content cannot be read: {e}") from None
    if not data.strip():
        raise core.ToolError("inbox_put: the file is empty")
    try:
        limit = float(os.environ.get("KI_INBOX_MAX_MB") or DEFAULT_MAX_MB)
    except ValueError:
        limit = DEFAULT_MAX_MB
    if sum(size for n, size, _t in _files(folder) if n != name) + len(data) > limit * 2**20:
        raise core.ToolError(f"inbox_put: the inbox is full ({limit:g} MB, KI_INBOX_MAX_MB)")
    target, tmp = os.path.join(folder, name), None
    if os.path.isdir(target):
        raise core.ToolError(f"inbox_put: '{name}' is a folder in the inbox")
    try:
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".put-", dir=folder)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)              # the build may run as another user
        if args.get("replace"):
            os.replace(tmp, target)       # a reader sees the old file or the new one, never half of one
            tmp = None
        else:
            os.link(tmp, target)          # fails when the name is taken, also by a call at the same moment
    except FileExistsError:
        raise core.ToolError(f"inbox_put: '{name}' is already there; another name, or replace: true") from None
    except OSError as e:
        raise core.ToolError(f"inbox_put: cannot write to the inbox: {e.strerror}") from None
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    return f"Saved {_project()}/{name} ({len(data)} bytes). Search finds it after the next refresh of the index."


def call(name: str, args: dict, allowed, core) -> str:
    folder = _folder(allowed, core)
    if name == "inbox_put":
        return _put(args, folder, core)
    rows = _files(folder)
    if not rows:
        return "The inbox is empty."
    return "\n".join(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(t))}  {size:>9}  {n}" for n, size, t in rows)
