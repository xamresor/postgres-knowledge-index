#!/usr/bin/env python3
"""Embeddings over HTTP: one small client for an OpenAI-compatible `/v1/embeddings` endpoint.

Why this module exists
----------------------
qmd loaded its embedding model into its own process (node-llama-cpp). The Postgres backend asks an
endpoint instead, so the model runs where it suits the install: a local Ollama or llama.cpp server, or a
hosted API. Plain urllib, no new dependency.

Settings (environment):
  KI_EMBED_BACKEND  none | llama | other. `none` = no vectors, keyword search only. Unset: the old
                    KI_QMD_BACKEND is read with the same values; unset too = `llama`.
  KI_EMBED_URL      the base URL, e.g. http://127.0.0.1:11434/v1 (Ollama). Default for `llama`:
                    http://127.0.0.1:11434/v1.
  KI_EMBED_MODEL    the model name at that endpoint. Default `ki-embeddinggemma`: qmd's own GGUF file
                    (embeddinggemma-300M Q8_0) loaded into Ollama, see bin/pg_docs.py.
  KI_EMBED_KEY      a bearer token, when the endpoint wants one.
  KI_EMBED_TIMEOUT  seconds per request (default 60: the first request may load the model).
  KI_EMBED_COUNT_TOKENS  auto (llama.cpp /tokenize when there) | ollama | off: see count_tokens.

The texts are wrapped the way qmd wraps them for its default model (llm.js formatDocForEmbedding and
formatQueryForEmbedding): `title: <title or none> | text: <chunk>` for a document chunk,
`task: search result | query: <question>` for a question. A Qwen3 embedding model gets Qwen's own form.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import json
import os
import re
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:11434/v1"
DEFAULT_MODEL = "ki-embeddinggemma"
BATCH = 8   # texts per request: a CPU server takes 2-3 s per long chunk, a request must end in time


class EmbedError(RuntimeError):
    """The endpoint did not give vectors. `timeout` is True when it did not answer in time."""

    def __init__(self, message: str, timeout: bool = False):
        super().__init__(message)
        self.timeout = timeout


def _qwen(model: str) -> bool:
    return bool(re.search(r"qwen.*embed|embed.*qwen", model, re.I))


class Embedder:
    def __init__(self, url: str, model: str, key: str = "", timeout: float = 60.0):
        self.url = url.rstrip("/")
        self.model = model
        self.key = key
        self.timeout = timeout

    def format_query(self, query: str) -> str:
        if _qwen(self.model):
            return f"Instruct: Retrieve relevant documents for the given query\nQuery: {query}"
        return f"task: search result | query: {query}"

    def format_doc(self, text: str, title: str | None) -> str:
        if _qwen(self.model):
            return f"{title}\n{text}" if title else text
        return f"title: {title or 'none'} | text: {text}"

    def embed_queries(self, queries: list[str]) -> list[list[float]]:
        return self.embed([self.format_query(q) for q in queries])

    def embed_docs(self, items: list[tuple[str, str | None]]) -> list[list[float]]:
        """(chunk text, document title) pairs -> one vector each."""
        return self.embed([self.format_doc(t, title) for t, title in items])

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Vectors of already wrapped texts, in order, BATCH texts per request."""
        out: list[list[float]] = []
        for i in range(0, len(texts), BATCH):
            out += self._request(texts[i:i + BATCH])
        return out

    def count_tokens(self, texts: list[str]) -> list[int] | None:
        """Tokens of each text without the special ones, for qmd's 900-token chunk limit. The OpenAI API
        has no tokenizer call. llama.cpp's `POST /tokenize` is used when the server has it. Ollama has no
        tokenizer call either: with KI_EMBED_COUNT_TOKENS=ollama its `POST /api/embed` counts
        (`prompt_eval_count` less BOS and EOS), which embeds the text once more and is slow on a CPU
        (8-10 s per chunk measured 2026-11-24), so it is off by default. KI_EMBED_COUNT_TOKENS=off never
        counts. None = no count: the chunks stay those of the character pass."""
        mode = (os.environ.get("KI_EMBED_COUNT_TOKENS") or "auto").strip().lower()
        if mode == "off":
            return None
        root = re.sub(r"/v1$", "", self.url)
        out = []
        for t in texts:
            n = None
            if self._tokenizer in (None, "llama"):
                data = self._post(f"{root}/tokenize", {"content": t})
                if isinstance(data, dict) and isinstance(data.get("tokens"), list):
                    self._tokenizer, n = "llama", len(data["tokens"])
            if n is None and mode == "ollama" and self._tokenizer in (None, "ollama"):
                data = self._post(f"{root}/api/embed", {"model": self.model, "input": [t]})
                if isinstance(data, dict) and isinstance(data.get("prompt_eval_count"), int):
                    self._tokenizer, n = "ollama", max(0, data["prompt_eval_count"] - 2)
            if n is None:
                self._tokenizer = "none"
                return None
            out.append(n)
        return out

    _tokenizer: str | None = None

    def _post(self, url: str, payload: dict):
        req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except (OSError, ValueError):
            return None

    def _request(self, texts: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self.model, "input": texts}).encode()
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        req = urllib.request.Request(f"{self.url}/embeddings", body, headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.load(r)
        except TimeoutError as e:
            raise EmbedError(f"embedding endpoint {self.url}: no answer in {self.timeout:g} s", True) from e
        except urllib.error.HTTPError as e:
            detail = e.read(300).decode("utf-8", "replace").strip()
            raise EmbedError(f"embedding endpoint {self.url}: HTTP {e.code} {detail}") from e
        except urllib.error.URLError as e:
            timeout = isinstance(e.reason, TimeoutError) or "timed out" in str(e.reason)
            raise EmbedError(f"embedding endpoint {self.url}: {e.reason}", timeout) from e
        except (OSError, ValueError) as e:
            raise EmbedError(f"embedding endpoint {self.url}: {e}") from e
        rows = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
        if len(rows) != len(texts) or not all(isinstance(r.get("embedding"), list) for r in rows):
            raise EmbedError(f"embedding endpoint {self.url}: {len(rows)} vectors for {len(texts)} texts")
        return [r["embedding"] for r in rows]


def backend() -> str:
    """none | llama | other (KI_EMBED_BACKEND, else the old KI_QMD_BACKEND, else llama)."""
    b = (os.environ.get("KI_EMBED_BACKEND") or os.environ.get("KI_QMD_BACKEND") or "llama").strip().lower()
    return b if b in ("none", "llama", "other") else "llama"


def from_env() -> Embedder | None:
    """The configured endpoint, or None for keyword search only."""
    if backend() == "none":
        return None
    try:
        timeout = float(os.environ.get("KI_EMBED_TIMEOUT") or 60)
    except ValueError:
        timeout = 60.0
    return Embedder(os.environ.get("KI_EMBED_URL") or DEFAULT_URL,
                    os.environ.get("KI_EMBED_MODEL") or DEFAULT_MODEL,
                    os.environ.get("KI_EMBED_KEY", ""), timeout)


# ---------------------------------------------------------------------------------------- after a build
RELEASE_DEFAULT_UNIT = "ki-embed.service"
EMBED_DEFAULT_PORT = 11435      # bin/embed_server.mjs without KI_EMBED_PORT


def _unit_serves(systemctl: str, unit: str, url: str) -> bool:
    """True when the user unit runs and is the endpoint of `url`: a local host and the unit's port."""
    import subprocess
    import urllib.parse
    parts = urllib.parse.urlsplit(url)
    if (parts.hostname or "") not in ("127.0.0.1", "localhost", "::1"):
        return False
    if subprocess.run([systemctl, "--user", "is-active", "--quiet", unit], capture_output=True,
                      timeout=10).returncode != 0:
        return False
    env = subprocess.run([systemctl, "--user", "show", unit, "-p", "Environment"], capture_output=True,
                         text=True, timeout=10).stdout
    m = re.search(r"\bKI_EMBED_PORT=(\d+)", env)
    port = int(m.group(1)) if m else EMBED_DEFAULT_PORT
    return parts.port == port


def _unit_home(systemctl: str, unit: str) -> str:
    """The data folder of the KI instance a unit belongs to: its KI_HOME, or else its working folder.
    "" when it has neither."""
    import subprocess
    out = subprocess.run([systemctl, "--user", "show", unit, "-p", "Environment", "-p", "WorkingDirectory"],
                         capture_output=True, text=True, timeout=10).stdout
    m = re.search(r"(?:^|\s)KI_HOME=(\S+)", "\n".join(l[len("Environment="):] for l in out.splitlines()
                                                     if l.startswith("Environment=")))
    if m:
        return m.group(1)
    wd = next((l[len("WorkingDirectory="):] for l in out.splitlines() if l.startswith("WorkingDirectory=")), "")
    wd = wd.lstrip("!-")                     # systemd's prefixes: ignore a missing folder, run unprivileged
    return os.path.expanduser(wd) if wd else ""


def _owns(systemctl: str, unit: str) -> bool:
    """Is the unit this instance's own embedder? Its home (`_unit_home`) is this instance's data folder.
    A second instance on the same machine (another KI_HOME) shares the unit but does not own it."""
    import paths
    home = _unit_home(systemctl, unit)
    return bool(home) and os.path.realpath(home) == os.path.realpath(str(paths.data_home()))


def release_after_build(embedded: int, log=print) -> bool:
    """Restart the local embed unit after a sync that embedded chunks, so it gives its memory back.

    bin/embed_server.mjs keeps the shared GPU memory (Vulkan on an integrated chip) that a large batch of
    embeddings took, about 5 GB after a full build; a restart frees it, and the next request loads the
    model again (about 1.5 s). KI_EMBED_RELEASE: `auto` (default) restarts the user unit ki-embed.service
    only when it runs, serves KI_EMBED_URL and belongs to this instance (`_owns`: its KI_HOME, or else its
    working folder, is this instance's data folder); a unit of another instance gets a log line only
    (2026-12-21: a bench build with its own KI_HOME restarted the embedder of the live server). `off`
    never restarts; any other value names the unit, restarted whoever owns it. Without systemd nothing
    happens. A failed restart is a log line, never a failed build. -> restarted."""
    import shutil
    import subprocess
    import tuning  # setting `embed_release` (server, bin/tuning.py)
    setting = tuning.value("embed_release").strip() or "auto"
    if embedded <= 0 or setting.lower() == "off":
        return False
    candidates = [RELEASE_DEFAULT_UNIT] if setting.lower() == "auto" else [setting]
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    url = os.environ.get("KI_EMBED_URL") or DEFAULT_URL
    unit = candidates[0]
    try:
        unit = next((u for u in candidates if _unit_serves(systemctl, u, url)), "")
        if not unit:
            return False
        if setting.lower() == "auto" and not _owns(systemctl, unit):
            log(f"  embeddings: {unit} keeps the memory of {embedded} chunks; not restarted, it belongs to another "
                f"KI instance (its KI_HOME or working folder is not this one's). KI_EMBED_RELEASE={unit} restarts it")
            return False
        done = subprocess.run([systemctl, "--user", "restart", unit], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        log(f"  embeddings: could not restart {unit}: {type(e).__name__}")
        return False
    if done.returncode != 0:
        log(f"  embeddings: could not restart {unit} (exit {done.returncode})")
        return False
    log(f"  embeddings: restarted {unit} to free its memory ({embedded} chunks embedded; KI_EMBED_RELEASE=off keeps it)")
    return True
