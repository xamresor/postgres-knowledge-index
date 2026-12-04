#!/usr/bin/env python3
"""SIEM export of the audit add-on (`audit`, Knowledge Index, BSL 1.1, addons/LICENSE).

Every audit event (sign-in, refused sign-in, admin action) and every tool call goes out as one JSON line to the
sinks named in KI_AUDIT_SINKS:

  syslog   RFC 5424 to KI_AUDIT_SYSLOG: udp://host:514, tcp://host:601 or tls://host:6514. TCP and TLS
           frame each message by octet counting (RFC 6587), or with a newline (KI_AUDIT_SYSLOG_FRAMING=lf).
  http     POST batches to KI_AUDIT_HTTP_URL with `Authorization: <KI_AUDIT_HTTP_SCHEME> <KI_AUDIT_HTTP_TOKEN>`.
           KI_AUDIT_HTTP_FORMAT: ndjson (one object per line: Splunk HEC /services/collector/raw, Logstash,
           Vector, Fluent Bit), splunk (HEC /services/collector/event envelopes), elastic (the _bulk API).
  stdout   one line per record on the server's stdout, for a Docker log driver. Not in ki-mcp, whose stdout
           is the MCP channel.

Why a queue per sink: a SIEM that is slow or down must never block or fail a tool call. The request thread only
puts the record into a bounded queue (KI_AUDIT_QUEUE, 10000 per sink) and goes on; a full queue drops the record
and counts it. One daemon thread per sink sends, and retries a failed send with a growing pause (at most
RETRY_MAX seconds); the records that arrive meanwhile wait in the queue or are dropped. The counters (sent,
dropped, rejected, errors) show on the Audit tab and, with the add-on `metrics`, on /metrics.

The field schema of a record is in docs/privacy-retention.md and docs/server.md.
"""
from __future__ import annotations

import json
import os
import queue
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

RETRY_FIRST = 1.0      # seconds before the first retry of a failed send; doubles up to RETRY_MAX
RETRY_MAX = 30.0
FACILITY_DEFAULT = 13  # syslog facility "log audit"
APP = "ki"


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def _version() -> str:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        with open(os.path.join(root, "VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


VERSION = _version()


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts * 1000) % 1000:03d}Z"


def record(kind: str, fields: dict, store=None, now: float | None = None) -> dict:
    """One record of the export: the common fields, then the fields of the event or the call."""
    ts = time.time() if now is None else now
    out = {"ts": _iso(ts), "kind": kind, "host": _env("KI_AUDIT_HOST") or socket.gethostname(),
           "service": "knowledge-index", "version": VERSION, "store": getattr(store, "store", None) or
           os.path.basename(str(getattr(store, "path", "") or ""))[:-len(".sqlite")] or ""}
    out.update(fields)
    if kind == "call" and _env("KI_AUDIT_ARGS", "on").lower() in ("off", "0", "no"):
        out["arg"] = ""
    return out


class Sink:
    """A bounded queue and one sender thread. `offer` never blocks and never raises."""

    def __init__(self, name: str, size: int | None = None):
        self.name = name
        self.q: queue.Queue = queue.Queue(maxsize=max(1, size or _int("KI_AUDIT_QUEUE", 10000)))
        self.sent = self.dropped = self.rejected = self.errors = 0
        self.last_error = ""
        self.last_sent = 0.0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._busy = 0          # records taken from the queue and not yet sent or given up

    def offer(self, rec: dict) -> bool:
        try:
            self.q.put_nowait(rec)
        except queue.Full:
            with self._lock:
                self.dropped += 1
            return False
        self._start()
        return True

    def _start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name=f"ki-audit-{self.name}", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        while True:
            batch = taken = self._take()
            pause = RETRY_FIRST
            while batch:
                try:
                    rejected = self.send(batch) or 0
                    with self._lock:
                        self.sent += len(batch) - rejected
                        self.rejected += rejected
                        self.last_sent = time.time()
                    break
                except Partial as e:           # some records went, some were refused, the rest is tried again
                    with self._lock:
                        self.sent += e.sent
                        self.rejected += e.rejected
                        self.errors += 1
                        self.last_error = str(e)[:200]
                    batch = e.retry
                    time.sleep(pause)
                    pause = min(RETRY_MAX, pause * 2)
                except Rejected as e:          # the receiver refuses these records: retrying will not help
                    with self._lock:
                        self.rejected += len(batch)
                        self.errors += 1
                        self.last_error = str(e)[:200]
                    break
                except Exception as e:  # noqa: BLE001 — a SIEM that is down: wait and try the same batch again
                    with self._lock:
                        self.errors += 1
                        self.last_error = f"{type(e).__name__}: {e}"[:200]
                    self.reset()
                    time.sleep(pause)
                    pause = min(RETRY_MAX, pause * 2)
            with self._lock:
                self._busy = 0
            for _ in taken:
                self.q.task_done()

    def _take(self) -> list[dict]:
        rec = self.q.get()
        with self._lock:
            self._busy = 1
        return [rec]

    def send(self, batch: list[dict]) -> int:   # -> how many the receiver refused
        raise NotImplementedError

    def reset(self) -> None:
        """Drop the connection after a failed send (the next send opens a new one)."""

    def drain(self, timeout: float = 5.0) -> bool:
        """Wait until the queue is empty and nothing is in flight (tests, shutdown) -> True when it is."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.q.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return False

    def stats(self) -> dict:
        with self._lock:
            return {"sink": self.name, "target": self.target(), "sent": self.sent, "dropped": self.dropped,
                    "rejected": self.rejected, "errors": self.errors, "queued": self.q.qsize(),
                    "capacity": self.q.maxsize, "last_error": self.last_error, "last_sent": self.last_sent}

    def target(self) -> str:
        return ""


class Rejected(Exception):
    """The receiver answered that these records are wrong (HTTP 4xx other than 408 and 429)."""


class Partial(Exception):
    """The receiver took `sent` records, refused `rejected` for good, and asks to send `retry` again later
    (Elastic _bulk items with 429 or 5xx)."""

    def __init__(self, sent: int, rejected: int, retry: list[dict]):
        super().__init__(f"{len(retry)} of the batch refused for now (429 or 5xx per item); tried again")
        self.sent, self.rejected, self.retry = sent, rejected, retry


# ------------------------------------------------------------------------------------------------- syslog
SEVERITY = {"notice": 5, "info": 6, "warning": 4}


def severity(rec: dict) -> int:
    if rec.get("kind") == "event":
        action = str(rec.get("action", ""))
        return SEVERITY["warning"] if ("refused" in action or "twice" in action) else SEVERITY["notice"]
    return SEVERITY["info"] if rec.get("ok", True) else SEVERITY["warning"]


def rfc5424(rec: dict, facility: int = FACILITY_DEFAULT) -> bytes:
    """`<PRI>1 TIMESTAMP HOST APP PROCID MSGID - MSG`: the JSON line is the MSG."""
    host = "".join(c for c in str(rec.get("host") or "-") if 33 <= ord(c) <= 126)[:255] or "-"
    head = f"<{facility * 8 + severity(rec)}>1 {rec.get('ts') or '-'} {host} {APP} {os.getpid()} " \
           f"{rec.get('kind') or '-'} - "
    return (head + json.dumps(rec, ensure_ascii=False, separators=(",", ":"))).encode("utf-8")


class SyslogSink(Sink):
    def __init__(self, url: str, size: int | None = None):
        super().__init__("syslog", size)
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("udp", "tcp", "tls") or not u.hostname:
            raise ValueError(f"KI_AUDIT_SYSLOG: udp://host:port, tcp://host:port or tls://host:port, not {url!r}")
        self.scheme, self.host = u.scheme, u.hostname
        self.port = u.port or {"udp": 514, "tcp": 601, "tls": 6514}[u.scheme]
        self.framing = _env("KI_AUDIT_SYSLOG_FRAMING", "octet").lower()
        self.facility = max(0, min(23, _int("KI_AUDIT_SYSLOG_FACILITY", FACILITY_DEFAULT)))
        self.timeout = float(_int("KI_AUDIT_TIMEOUT", 5))
        self.cafile = _env("KI_AUDIT_SYSLOG_CA") or None   # TLS: the CA of the receiver; else the system's
        self.sock: socket.socket | None = None

    def target(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    def _connect(self) -> socket.socket:
        if self.scheme == "udp":
            s = socket.socket(socket.AF_INET6 if ":" in self.host else socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((self.host, self.port))
            return s
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        if self.scheme == "tls":
            ctx = ssl.create_default_context(cafile=self.cafile)
            s = ctx.wrap_socket(s, server_hostname=self.host)
        s.settimeout(self.timeout)
        return s

    def send(self, batch: list[dict]) -> int:
        if self.sock is None:
            self.sock = self._connect()
        for rec in batch:
            msg = rfc5424(rec, self.facility)
            if self.scheme == "udp":
                self.sock.send(msg[:65000])
            elif self.framing == "lf":
                self.sock.sendall(msg.replace(b"\n", b" ") + b"\n")
            else:
                self.sock.sendall(str(len(msg)).encode() + b" " + msg)
        return 0

    def reset(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


# --------------------------------------------------------------------------------------------------- http
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is not followed: urllib would carry the Authorization header to the new address, even to
    another host or over plain http. The 3xx comes back as an HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
TRANSIENT = (408, 429)   # with 5xx: a _bulk item the receiver may take on a later try


def _bulk(data, batch: list[dict]) -> tuple[int, int, list[dict]]:
    """An Elastic _bulk answer -> (taken, refused for good, to send again). Raises ValueError when the answer
    does not account for every record of the batch: then nothing counts as sent and the batch goes again."""
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(items) != len(batch):
        raise ValueError("the _bulk answer does not list every record; the batch is sent again")
    taken, refused, again = 0, 0, []
    for rec, item in zip(batch, items):
        op = next(iter(item.values()), None) if isinstance(item, dict) and len(item) == 1 else None
        status = op.get("status") if isinstance(op, dict) else None
        if not isinstance(status, int) or isinstance(status, bool):
            raise ValueError("a _bulk item has no status; the batch is sent again")
        if 200 <= status < 300:
            taken += 1
        elif status in TRANSIENT or status >= 500:
            again.append(rec)
        else:
            refused += 1
    return taken, refused, again


class HttpSink(Sink):
    def __init__(self, url: str, size: int | None = None):
        super().__init__("http", size)
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise ValueError(f"KI_AUDIT_HTTP_URL: an http or https address, not {url!r}")
        self.url = url
        self.token = _env("KI_AUDIT_HTTP_TOKEN")
        self.scheme = _env("KI_AUDIT_HTTP_SCHEME", "Bearer")
        self.format = _env("KI_AUDIT_HTTP_FORMAT", "ndjson").lower()
        if self.format not in ("ndjson", "splunk", "elastic"):
            raise ValueError("KI_AUDIT_HTTP_FORMAT: ndjson, splunk or elastic")
        self.batch = max(1, _int("KI_AUDIT_HTTP_BATCH", 100))
        self.flush = max(0.0, float(_env("KI_AUDIT_HTTP_FLUSH", "2") or 2))
        self.timeout = float(_int("KI_AUDIT_TIMEOUT", 5))

    def target(self) -> str:
        u = urllib.parse.urlsplit(self.url)
        return f"{u.scheme}://{u.hostname}{':' + str(u.port) if u.port else ''}{u.path} ({self.format})"

    def _take(self) -> list[dict]:
        out = [self.q.get()]
        with self._lock:
            self._busy = 1
        end = time.monotonic() + self.flush
        while len(out) < self.batch:
            left = end - time.monotonic()
            try:
                out.append(self.q.get(timeout=left) if left > 0 else self.q.get_nowait())
            except queue.Empty:
                break
        return out

    def body(self, batch: list[dict]) -> bytes:
        lines = []
        for rec in batch:
            if self.format == "splunk":
                lines.append(json.dumps({"time": _epoch(rec), "host": rec.get("host"), "source": APP,
                                         "sourcetype": "_json", "event": rec}, ensure_ascii=False))
            elif self.format == "elastic":
                lines.append('{"create":{}}')
                lines.append(json.dumps({"@timestamp": rec.get("ts"), **rec}, ensure_ascii=False))
            else:
                lines.append(json.dumps(rec, ensure_ascii=False))
        return ("\n".join(lines) + "\n").encode("utf-8")

    def send(self, batch: list[dict]) -> int:
        headers = {"Content-Type": "application/x-ndjson", "User-Agent": "knowledge-index-audit"}
        if self.token:
            headers["Authorization"] = f"{self.scheme} {self.token}"
        req = urllib.request.Request(self.url, data=self.body(batch), method="POST", headers=headers)
        try:
            with _OPENER.open(req, timeout=self.timeout) as r:
                answer = r.read(16 << 20)       # a cut answer does not parse: the batch goes again
        except urllib.error.HTTPError as e:
            if 300 <= e.code < 400:
                raise RuntimeError(f"HTTP {e.code}: a redirect is not followed (the token would go along); "
                                   "set KI_AUDIT_HTTP_URL to the final address") from None
            if 400 <= e.code < 500 and e.code not in TRANSIENT:
                raise Rejected(f"HTTP {e.code}") from None
            raise
        if self.format == "elastic":   # _bulk answers 200 and gives the status of every item
            taken, refused, again = _bulk(json.loads(answer), batch)   # ValueError: retried as a whole
            if again:
                raise Partial(taken, refused, again)
            return refused
        return 0


def _epoch(rec: dict) -> float:
    try:
        import calendar
        ts = str(rec.get("ts"))
        return calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")) + int(ts[20:23] or 0) / 1000
    except (ValueError, TypeError):
        return time.time()


# ------------------------------------------------------------------------------------------------- stdout
class StdoutSink(Sink):
    def __init__(self, size: int | None = None, stream=None):
        super().__init__("stdout", size)
        self.stream = stream

    def target(self) -> str:
        return "stdout"

    def send(self, batch: list[dict]) -> int:
        out = self.stream or sys.stdout
        for rec in batch:
            out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out.flush()
        return 0


# ------------------------------------------------------------------------------------------------ the set
_sinks: list[Sink] | None = None
_problems: list[str] = []
_setup = threading.Lock()


def sinks() -> list[Sink]:
    """The sinks of KI_AUDIT_SINKS, made once per process. A sink with a bad setting is left out and named in
    problems() (and on stderr), never an error of a call."""
    global _sinks
    if _sinks is not None:
        return _sinks
    with _setup:
        if _sinks is not None:
            return _sinks
        made: list[Sink] = []
        for name in [x.strip().lower() for x in _env("KI_AUDIT_SINKS").split(",") if x.strip()]:
            try:
                if name == "syslog":
                    made.append(SyslogSink(_env("KI_AUDIT_SYSLOG") or "udp://127.0.0.1:514"))
                elif name == "http":
                    made.append(HttpSink(_env("KI_AUDIT_HTTP_URL")))
                elif name == "stdout":
                    if _stdio_protocol():
                        _problems.append("stdout: not in this process (its stdout is the MCP channel)")
                        continue
                    made.append(StdoutSink())
                elif name not in ("off", "none"):
                    raise ValueError(f"KI_AUDIT_SINKS: unknown sink {name!r} (syslog, http, stdout)")
            except ValueError as e:
                _problems.append(str(e))
                sys.stderr.write(f"ki: audit export: {e}\n")
        _sinks = made
        return _sinks


def _stdio_protocol() -> bool:
    try:
        import plugins
        return bool(getattr(plugins, "STDIO_PROTOCOL", False))
    except ImportError:
        return False


def problems() -> list[str]:
    sinks()
    return list(_problems)


def reset(new: list[Sink] | None = None) -> None:
    """Forget the sinks (tests): the next call reads KI_AUDIT_SINKS again, or uses `new`."""
    global _sinks
    with _setup:
        _sinks = new
        _problems.clear()


def offer(rec: dict) -> None:
    """Queue one record on every sink. Never blocks, never raises."""
    for s in sinks():
        try:
            s.offer(rec)
        except Exception:  # noqa: BLE001
            pass


def event(store, user: str, action: str, detail: str = "") -> None:
    if sinks():
        offer(record("event", {"user": str(user or "?")[:120], "action": str(action)[:60],
                               "detail": str(detail)[:300]}, store))   # the lengths of the audit table


def call(store, c: dict) -> None:
    if sinks():
        offer(record("call", {"user": c.get("user", ""), "tool": c.get("tool", ""), "projects": c.get("projects", ""),
                              "ok": bool(c.get("ok")), "seconds": c.get("seconds", 0.0), "arg": c.get("arg", "")},
                     store))


def stats() -> list[dict]:
    return [s.stats() for s in sinks()]


def metrics() -> list[tuple]:
    out: list[tuple] = []
    for st in stats():
        for result in ("sent", "dropped", "rejected"):
            out.append(("ki_audit_export_records_total", "counter",
                        "Audit records of the SIEM export: sent, dropped (queue full) or rejected by the receiver.",
                        st[result], {"sink": st["sink"], "result": result}))
        out.append(("ki_audit_export_errors_total", "counter", "Failed sends of the SIEM export (each is retried).",
                    st["errors"], {"sink": st["sink"]}))
        out.append(("ki_audit_export_queue", "gauge", "Audit records waiting in the queue of a SIEM sink.",
                    st["queued"], {"sink": st["sink"]}))
    return out
