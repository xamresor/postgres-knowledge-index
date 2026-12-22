"""Scanned PDF -> text, via `pdftoppm` + `tesseract`.

Used only when the text-layer parser found nothing, because OCR is slower by orders of magnitude and
its output is **noisy**: numbers become letters, table columns merge, hyphenation invents words. That
is why its documents are stamped `confidence: OCR` — a search hit from here is a lead, not a quote.

Languages are taken from `KI_OCR_LANGS` (tesseract syntax, e.g. `eng+lav+rus`); the default is `eng`
because a wrong language model produces confident nonsense rather than an error.

Budgets: a PDF is rendered page by page, each page scaled to fit SCALE_TO pixels, and a page image is
deleted as soon as it is read, so at most `KI_OCR_JOBS` page images exist at once and a compact scan of
many pages never fills the temp disk. At most `KI_OCR_MAX_PAGES` pages (default 200) are read; the text
says when it stopped early.

Pages in parallel: `KI_OCR_JOBS` pages are rendered and read at once (default: half the cores, at most 4,
at least 1). Each tesseract runs with one thread (OMP_THREAD_LIMIT=1), so the jobs do not fight over the
cores; each tool run keeps the memory cap of `run_tool`, so the OCR of one scan uses at most
KI_OCR_JOBS x KI_EXTRACT_MAX_MEM_MB. The text keeps the page order. Measured 2026-12-22 on a 36-page
scan: see docs/tuning.md (`ocr_jobs`).
An image file (PNG, JPEG, TIFF) goes to tesseract as it is: the memory cap of `run_tool`
(`KI_EXTRACT_MAX_MEM_MB`) makes a huge-pixel image fail instead of filling the memory.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import os
import tempfile
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path

from . import OCR, ExtractError, ToolFailed, run_tool

EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff")
REQUIRES = ("tesseract",)
CONFIDENCE = OCR
PRIORITY = 90          # last resort
#: The long side of a rendered page in pixels: about 200 dpi on A4, and a cap for an oversized page.
SCALE_TO = 2400
DEFAULT_MAX_PAGES = 200


def _max_pages() -> int:
    try:
        return max(1, int(os.environ.get("KI_OCR_MAX_PAGES", DEFAULT_MAX_PAGES)))
    except ValueError:
        return DEFAULT_MAX_PAGES


def ocr_jobs() -> int:
    """KI_OCR_JOBS (setting `ocr_jobs`, per project: bin/ki hands a build its project's value as the env
    variable): pages of one scan read at once. `auto` (the default): half the cores, at most 4; at least 1."""
    import tuning  # noqa: PLC0415
    value = tuning.value("ocr_jobs")
    return max(1, min(4, (os.cpu_count() or 1) // 2)) if value == "auto" else int(value)


def _ocr_image(image: Path, langs: str, env: dict[str, str] | None = None) -> str:
    # Capped memory: an image file is not scaled, and a huge-pixel PNG must fail, not fill the memory.
    cmd = ["tesseract", str(image), "stdout", "-l", langs]
    return (run_tool(cmd, timeout=600, env=env) if env else run_tool(cmd, timeout=600))[0]


_END = None      # a page after the last one


class _Inline:
    """KI_OCR_JOBS=1: each page runs at once in this thread (no worker thread, as before the setting)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def submit(self, fn, *args) -> Future:
        future: Future = Future()
        try:
            future.set_result(fn(*args))
        except BaseException as exc:  # noqa: BLE001 — raised again by future.result()
            future.set_exception(exc)
        return future


def _page(path: Path, number: int, tmp: str, langs: str, read: bool, env: dict[str, str]) -> str | None:
    """Render one page and read it: its text, "" for a blank page, _END after the last page. `read`
    False: only check that the page exists (the one page over the budget)."""
    prefix = Path(tmp) / f"p{number}"
    try:
        run_tool(["pdftoppm", "-f", str(number), "-l", str(number), "-scale-to", str(SCALE_TO),
                  "-png", str(path), str(prefix)], timeout=300)
    except ToolFailed as exc:
        # A page after the last one: pdftoppm says "Wrong page range" and stops. That is the end of the
        # document. Any other failure is an error, not a short document.
        if number == 1 or "page range" not in exc.stderr.lower():
            raise
    images = sorted(Path(tmp).glob(f"p{number}-*.png"))
    if not images:
        return _END
    try:
        if not read:
            return ""
        return "\n".join(_ocr_image(image, langs, env).strip() for image in images).strip()
    finally:
        for image in images:
            image.unlink(missing_ok=True)


def extract(path: Path) -> str:
    langs = os.environ.get("KI_OCR_LANGS", "eng")
    if path.suffix.lower() != ".pdf":
        text = _ocr_image(path, langs).strip()
        if not text:
            raise ExtractError(f"{path.name}: OCR produced nothing")
        return text
    if not shutil_which("pdftoppm"):
        raise ExtractError(f"{path.name}: OCR of a PDF needs pdftoppm (poppler) as well as tesseract")
    limit = _max_pages()
    jobs = ocr_jobs()
    env = dict(os.environ, OMP_THREAD_LIMIT="1") if jobs > 1 else None
    texts: dict[int, str] = {}
    last = None          # the first page number that does not exist
    with tempfile.TemporaryDirectory() as tmp, (ThreadPoolExecutor(max_workers=jobs) if jobs > 1 else _Inline()) as pool:
        running: dict = {}
        number = 0
        try:
            # A sliding window of `jobs` pages; the page after the budget only checks that there is more.
            while True:
                while len(running) < jobs and number <= limit and (last is None or number + 1 < last):
                    number += 1
                    running[pool.submit(_page, path, number, tmp, langs, number <= limit, env)] = number
                if not running:
                    break
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    n = running.pop(future)
                    body = future.result()
                    if body is _END:
                        last = n if last is None else min(last, n)
                    else:
                        texts[n] = body
        except BaseException:
            for future in running:
                future.cancel()
            raise
    read = sorted(n for n in texts if n <= limit and (last is None or n < last))
    pages = len(read)
    if pages == 0:
        raise ExtractError(f"{path.name}: could not rasterise for OCR")
    more = limit + 1 in texts
    chunks = [f"<!-- page {n} -->\n\n{texts[n]}" for n in read if texts[n]]
    text = "\n\n".join(chunks).strip()
    if not text:
        raise ExtractError(f"{path.name}: OCR produced nothing across {pages} page(s)")
    if more:
        text += f"\n\n<!-- OCR read only the first {limit} pages (KI_OCR_MAX_PAGES) -->"
    return text


def shutil_which(name: str) -> str | None:
    import shutil
    return shutil.which(name)
