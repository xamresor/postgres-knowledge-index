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
  KI_EMBED_TIMEOUT  seconds per request of a build (default 60: the first request may load the model).
  KI_EMBED_QUERY_TIMEOUT  seconds per request for the vector of a question (setting `embed_query_timeout`,
                    default 10). A server that is down is then left alone for a while: `Breaker`.
  KI_EMBED_COUNT_TOKENS  auto (llama.cpp /tokenize when there) | ollama | off: see count_tokens.

The texts are wrapped the way qmd wraps them for its default model (llm.js formatDocForEmbedding and
formatQueryForEmbedding): `title: <title or none> | text: <chunk>` for a document chunk,
`task: search result | query: <question>` for a question. A Qwen3 embedding model gets Qwen's own form.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:11434/v1"
DEFAULT_MODEL = "ki-embeddinggemma"
BATCH = 8   # most texts per request: a CPU server takes 2-3 s per long chunk, a request must end in time
# A server may work on one request at a time (bin/embed_server.mjs does), so a question waits for the request of a
# build before it. A build therefore sends as many texts at once as the server does in this share of the time a
# question may take.
BUILD_SHARE = 0.3
TOKENIZE_TRIES = 3    # failures of /tokenize in a row before the rest of the build goes without a count
OPEN_SECONDS = 30.0   # how long questions leave a dead server alone
HEALTH_SECONDS = 1.0  # after a timeout: how long a cheap request may take on a server that lives
TIMEOUTS_TO_OPEN = 3  # timeouts in a row, no answer in between, that mean "down" also for a server that lives
QUESTIONS_AT_ONCE = 4     # requests for the vectors of questions in flight per server and model


class EmbedError(RuntimeError):
    """The endpoint did not give vectors. The message names the endpoint: it is for the log and the build.
    `reason` is the short form for a caller. `timeout`: it did not answer in time. `down`: the server as a
    whole does not work (no answer, no connection, a 5xx), not only this request."""

    def __init__(self, message: str, timeout: bool = False, reason: str = "", down: bool = False):
        super().__init__(message)
        self.timeout = timeout
        self.reason = reason or "the embedding server failed"
        self.down = down


class NotAsked(EmbedError):
    """No request was sent: the server failed a moment ago (`Breaker`), or too many questions wait for it."""


class Breaker:
    """Is one embedding server worth a question now? Closed: ask. A failure of the server opens it for
    OPEN_SECONDS: no question is sent, the search answers from keywords at once. Then one question goes out
    as the probe while the others are still refused; its result closes or opens the breaker again.
    A timeout of a server that answers a cheap request opens it only after TIMEOUTS_TO_OPEN in a row.
    `slots` limits the questions in flight."""

    def __init__(self):
        self.slots = threading.BoundedSemaphore(QUESTIONS_AT_ONCE)
        self._lock = threading.Lock()
        self._generation = 0                       # +1 when it opens and when a probe starts
        self._open_until: float | None = None      # None = closed
        self._probing = False
        self._timeouts = 0                         # in a row

    def enter(self) -> tuple[float, tuple[int, int]]:
        """(0, ticket) = ask the server, then call `leave` with the ticket; else (the seconds until it is asked
        again, no ticket)."""
        with self._lock:
            if self._open_until is None:
                return 0.0, (self._generation, self._timeouts)
            left = self._open_until - time.monotonic()
            if left <= 0 and not self._probing:
                self._probing = True
                self._generation += 1
                return 0.0, (self._generation, self._timeouts)
            return max(left, 1.0), (0, 0)

    def leave(self, ticket: tuple[int, int], down: bool | None, timed_out: bool = False) -> None:
        """The result of a question that was let through. None = it says nothing about the server. A question sent
        before the breaker opened, or before the probe that runs now, is too old to count. `timed_out`: no answer in
        time from a server that is not `down`. Questions that waited side by side count as one timeout: a build that
        holds the server for a moment makes all of them late."""
        generation, timeouts = ticket
        with self._lock:
            if generation != self._generation:
                return
            self._probing = False
            if timed_out:
                if timeouts == self._timeouts:
                    self._timeouts += 1
                down = self._timeouts >= TIMEOUTS_TO_OPEN
            elif down is False:
                self._timeouts = 0
            if down:
                self._open_until = time.monotonic() + OPEN_SECONDS
                self._generation += 1
            elif down is not None:
                self._open_until = None


_BREAKERS: dict[tuple[str, str], Breaker] = {}      # (URL, model): an Embedder lives for one search only
_BREAKERS_LOCK = threading.Lock()


def _breaker(url: str, model: str) -> Breaker:
    with _BREAKERS_LOCK:
        return _BREAKERS.setdefault((url, model), Breaker())


def _qwen(model: str) -> bool:
    return bool(re.search(r"qwen.*embed|embed.*qwen", model, re.I))


class Embedder:
    def __init__(self, url: str, model: str, key: str = "", timeout: float = 60.0,
                 query_timeout: float | None = None):
        self.url = url.rstrip("/")
        self.model = model
        self.key = key
        self.timeout = timeout
        self.query_timeout = timeout if query_timeout is None else query_timeout

    def format_query(self, query: str) -> str:
        if _qwen(self.model):
            return f"Instruct: Retrieve relevant documents for the given query\nQuery: {query}"
        return f"task: search result | query: {query}"

    def format_doc(self, text: str, title: str | None) -> str:
        if _qwen(self.model):
            return f"{title}\n{text}" if title else text
        return f"title: {title or 'none'} | text: {text}"

    def embed_queries(self, queries: list[str], background: bool = False) -> list[list[float]]:
        """The vectors of questions: someone waits, so with the short timeout, the breaker and a limit on the
        questions in flight. A build (`embed_docs`) and work in the `background` have none of them."""
        texts = [self.format_query(q) for q in queries]
        if background:
            return self.embed(texts)
        breaker = _breaker(self.url, self.model)
        start = time.monotonic()
        if not breaker.slots.acquire(timeout=self.query_timeout / 2):      # the other half is for the answer
            raise NotAsked(f"embedding endpoint {self.url}: busy with {QUESTIONS_AT_ONCE} other questions",
                           reason="the embedding server is busy with other questions")
        try:
            left, ticket = breaker.enter()
            if left:
                raise NotAsked(f"embedding endpoint {self.url}: failed a moment ago, asked again in {left:.0f} s",
                               reason=f"the embedding server failed a moment ago, asked again in {left:.0f} s")
            down, slow = None, False
            try:
                vectors = self.embed(texts, self.query_timeout - (time.monotonic() - start))
                down = False
                return vectors
            except EmbedError as e:
                slow = e.timeout and self._alive()
                down = e.down and not slow
                raise
            finally:
                breaker.leave(ticket, down, slow)
        finally:
            breaker.slots.release()

    def _alive(self) -> bool:
        """Does the server answer a request that needs no model? Then a timeout means that it is slow or busy,
        not that it is down. `/models` is part of the OpenAI API; a server that does not know it (404, 501) has
        answered too. 502 to 504 come from a proxy in front of a server that does not."""
        req = urllib.request.Request(f"{self.url}/models", headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=HEALTH_SECONDS):
                return True
        except urllib.error.HTTPError as e:
            return e.code not in (502, 503, 504)
        except (OSError, http.client.HTTPException):
            return False

    def embed_docs(self, items: list[tuple[str, str | None]]) -> list[list[float]]:
        """(chunk text, document title) pairs -> one vector each. The number of texts per request follows the
        speed of the server (BUILD_SHARE)."""
        texts = [self.format_doc(t, title) for t, title in items]
        most = self.query_timeout * BUILD_SHARE
        out: list[list[float]] = []
        while len(out) < len(texts):
            part = texts[len(out):len(out) + self._batch]
            start = time.monotonic()
            out += self._request(part, self.timeout)
            took = time.monotonic() - start
            if took > most:
                self._batch = max(1, len(part) // 2)
            elif took <= most / 2 and len(part) == self._batch:
                self._batch = min(BATCH, self._batch * 2)
        return out

    _batch = 2                    # texts in the next request of a build

    def embed(self, texts: list[str], timeout: float | None = None) -> list[list[float]]:
        """Vectors of already wrapped texts, in order, BATCH texts per request."""
        out: list[list[float]] = []
        for i in range(0, len(texts), BATCH):
            out += self._request(texts[i:i + BATCH], self.timeout if timeout is None else timeout)
        return out

    def count_tokens(self, texts: list[str]) -> list[int] | None:
        """Tokens of each text without the special ones, for qmd's 900-token chunk limit. The OpenAI API
        has no tokenizer call. llama.cpp's `POST /tokenize` is used when the server has it. Ollama has no
        tokenizer call either: with KI_EMBED_COUNT_TOKENS=ollama its `POST /api/embed` counts
        (`prompt_eval_count` less BOS and EOS), which embeds the text once more and is slow on a CPU
        (8-10 s per chunk measured 2026-11-24), so it is off by default. KI_EMBED_COUNT_TOKENS=off never
        counts. None = no count: the chunks stay those of the character pass. A server that says 404 or 405
        has no tokenizer and is not asked again; after another failure the next document asks again, at most
        TOKENIZE_TRIES times in a row (each may wait for the whole timeout)."""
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
                self._count_failures += 1
                if self._no_tokenizer or self._count_failures >= TOKENIZE_TRIES:
                    self._tokenizer = "none"
                return None
            self._count_failures = 0
            out.append(n)
        return out

    _tokenizer: str | None = None
    _count_failures = 0
    _no_tokenizer = False         # the last counting call was answered with 404 or 405

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"} if self.key else {}

    def _ask(self, url: str, payload: dict, timeout: float):
        """POST `payload` -> the JSON answer. Raises what urllib, http.client and json raise."""
        req = urllib.request.Request(url, json.dumps(payload).encode(),
                                     {"Content-Type": "application/json", **self._headers()})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)

    def _post(self, url: str, payload: dict):
        """The JSON answer of a counting call, None when it failed."""
        self._no_tokenizer = False
        try:
            return self._ask(url, payload, self.timeout)
        except urllib.error.HTTPError as e:
            self._no_tokenizer = e.code in (404, 405)
        except (OSError, http.client.HTTPException, ValueError):
            pass
        return None

    def _request(self, texts: list[str], timeout: float) -> list[list[float]]:
        at = f"embedding endpoint {self.url}"
        try:
            data = self._ask(f"{self.url}/embeddings", {"model": self.model, "input": texts}, timeout)
        except urllib.error.HTTPError as e:
            raise EmbedError(f"{at}: HTTP {e.code} {_error_text(e)}", reason=f"the embedding server said HTTP {e.code}",
                             down=e.code >= 500) from e
        except ValueError as e:
            raise EmbedError(f"{at}: {e}", reason=WRONG_ANSWER) from e
        except (OSError, http.client.HTTPException) as e:
            why = getattr(e, "reason", None) or e          # urllib wraps the error of a connection
            if isinstance(why, TimeoutError) or "timed out" in str(why):
                raise EmbedError(f"{at}: no answer in {timeout:.3g} s", True, "the embedding server did not answer in time",
                                 down=True) from e
            raise EmbedError(f"{at}: {why}", reason="the embedding server cannot be reached", down=True) from e
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("embedding"), list) for r in rows):
            raise EmbedError(f"{at}: the answer holds no list of vectors", reason=WRONG_ANSWER)
        if len(rows) != len(texts):
            raise EmbedError(f"{at}: {len(rows)} vectors for {len(texts)} texts", reason=WRONG_ANSWER)
        return [r["embedding"] for r in sorted(rows, key=lambda r: r.get("index") or 0)]


WRONG_ANSWER = "the embedding server gave an answer that is not a list of vectors"


def _error_text(e: urllib.error.HTTPError) -> str:
    try:
        return e.read(300).decode("utf-8", "replace").strip()
    except (OSError, http.client.HTTPException):
        return ""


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
    import tuning  # setting `embed_query_timeout` (server, bin/tuning.py)
    return Embedder(os.environ.get("KI_EMBED_URL") or DEFAULT_URL,
                    os.environ.get("KI_EMBED_MODEL") or DEFAULT_MODEL,
                    os.environ.get("KI_EMBED_KEY", ""), timeout,
                    float(tuning.value("embed_query_timeout")))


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
