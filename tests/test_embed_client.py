"""bin/embed_client.py against a real HTTP server: which failures stop the questions for a while (the
breaker), the two timeouts, the key, wrong answers, and the counting of tokens; bin/embed_server.mjs with a fake engine."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import _kitest  # (puts bin/ on sys.path)

import embed_client


class Endpoint:
    """A stub embedding server. `answer(path, payload) -> (status, body, seconds to wait)`. `health`: the status
    of a GET, or None for no answer at all (a server that hangs)."""

    def __init__(self, answer, health=None):
        self.answer, self.health, self.seen = answer, health, []
        self.closing = threading.Event()
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if stub.health is None:
                    stub.closing.wait(5)
                    return
                self.send_response(stub.health)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.seen.append((self.path, self.headers.get("Authorization")))
                status, body, wait = stub.answer(self.path, payload)
                time.sleep(wait)
                data = json.dumps(body).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass                 # the client gave up

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/v1"

    def close(self):
        self.closing.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def vectors(_path, payload):
    return 200, {"data": [{"index": i, "embedding": [1.0, 0.0]} for i, _ in enumerate(payload["input"])]}, 0


class Http(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.dict(embed_client._BREAKERS, clear=True),
                  mock.patch.object(embed_client, "HEALTH_SECONDS", 0.2),
                  mock.patch.dict(os.environ, {"KI_EMBED_COUNT_TOKENS": "auto"})):
            p.start()
            self.addCleanup(p.stop)

    def serve(self, answer, health=None) -> Endpoint:
        e = Endpoint(answer, health)
        self.addCleanup(e.close)
        return e

    def client(self, e, **kw) -> embed_client.Embedder:
        return embed_client.Embedder(e.url, "m", **{"timeout": 5, "query_timeout": 0.2, **kw})

    def fails(self, client) -> embed_client.EmbedError:
        with self.assertRaises(embed_client.EmbedError) as cm:
            client.embed_queries(["q"])
        return cm.exception


class Questions(Http):
    def test_a_silent_server_is_asked_once_and_then_left_alone(self):
        e = self.serve(lambda *a: (*vectors(*a)[:2], 1))
        first = self.fails(self.client(e))
        self.assertTrue(first.timeout)
        t = time.monotonic()
        for _ in range(3):
            self.assertIsInstance(self.fails(self.client(e)), embed_client.NotAsked)      # a new Embedder each time
        self.assertLess(time.monotonic() - t, 0.15)
        self.assertEqual(len(e.seen), 1)

    def test_a_5xx_opens_and_a_4xx_does_not(self):
        for status, asked in ((503, 1), (400, 3), (429, 3)):
            with self.subTest(status):
                e = self.serve(lambda *a, status=status: (status, {"error": "x"}, 0))
                for _ in range(3):
                    err = self.fails(self.client(e))
                self.assertEqual(len(e.seen), asked)
                self.assertEqual(isinstance(err, embed_client.NotAsked), asked == 1)

    def test_a_refused_connection_opens(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{s.getsockname()[1]}/v1"
        c = embed_client.Embedder(url, "m", timeout=2)
        first = self.fails(c)
        self.assertFalse(first.timeout)
        self.assertNotIn("127.0.0.1", first.reason)
        self.assertIsInstance(self.fails(c), embed_client.NotAsked)

    def test_another_model_or_server_is_not_affected(self):
        e = self.serve(lambda path, p: vectors(path, p) if p["model"] == "good" else (500, {}, 0))
        self.fails(self.client(e))
        self.assertEqual(len(embed_client.Embedder(e.url, "good").embed_queries(["q"])), 1)

    def test_a_build_asks_all_the_same_with_the_long_timeout(self):
        slow = [0.0]
        e = self.serve(lambda *a: (*vectors(*a)[:2], slow[0]))
        slow[0] = 0.5
        self.fails(self.client(e))                       # 0.2 s are not enough for a question
        self.assertEqual(self.client(e).embed_docs([("text", None)]), [[1.0, 0.0]])

    def test_one_probe_after_the_pause_and_its_result_decides(self):
        up, gate = [False], threading.Event()

        def answer(path, payload):
            if not up[0]:
                return 503, {}, 0
            gate.wait(5)
            return vectors(path, payload)
        e = self.serve(answer)
        with mock.patch.object(embed_client, "OPEN_SECONDS", 0.1):
            self.fails(self.client(e))
            time.sleep(0.15)
            self.fails(self.client(e))                   # the probe fails: open again
            self.assertEqual(len(e.seen), 2)
            self.assertIsInstance(self.fails(self.client(e)), embed_client.NotAsked)
            up[0] = True
            time.sleep(0.15)
            got = []
            probe = threading.Thread(target=lambda: got.append(self.client(e, query_timeout=5).embed_queries(["q"])))
            probe.start()
            while len(e.seen) < 3:
                time.sleep(0.01)
            self.assertIsInstance(self.fails(self.client(e)), embed_client.NotAsked)      # one probe at a time
            gate.set()
            probe.join(5)
        self.assertEqual(len(got), 1)
        self.assertEqual(len(self.client(e, query_timeout=5).embed_queries(["q"])), 1)    # closed again

    def test_the_settings(self):
        env = {"KI_EMBED_BACKEND": "llama", "KI_EMBED_TIMEOUT": "70", "KI_EMBED_QUERY_TIMEOUT": "3"}
        with mock.patch.dict(os.environ, env):
            e = embed_client.from_env()
        self.assertEqual((e.timeout, e.query_timeout), (70, 3))
        with mock.patch.dict(os.environ, {"KI_EMBED_BACKEND": "llama"}):
            for name in ("KI_EMBED_QUERY_TIMEOUT", "KI_EMBED_TIMEOUT"):
                os.environ.pop(name, None)
            e = embed_client.from_env()
        self.assertEqual((e.timeout, e.query_timeout), (60, 10))


class Busy(Http):
    """A server that works and is slow is not a dead one."""

    def test_a_timeout_does_not_open_while_the_server_answers_a_cheap_request(self):
        for health, asked in ((200, 3), (404, 3), (501, 3), (503, 1), (None, 1)):
            with self.subTest(health=health):
                e = self.serve(lambda *a: (*vectors(*a)[:2], 0.6), health)
                for _ in range(3):
                    err = self.fails(self.client(e))
                self.assertEqual(len(e.seen), asked)
                self.assertEqual(isinstance(err, embed_client.NotAsked), asked == 1)

    def test_a_server_that_never_embeds_is_left_alone_though_it_answers_a_cheap_request(self):
        e = self.serve(lambda *a: (*vectors(*a)[:2], 0.6), 200)
        with mock.patch.object(embed_client, "OPEN_SECONDS", 0.5):
            for _ in range(3):
                self.assertTrue(self.fails(self.client(e)).timeout)
            self.assertIsInstance(self.fails(self.client(e)), embed_client.NotAsked)
            time.sleep(0.6)
            self.assertTrue(self.fails(self.client(e)).timeout)       # the probe
            self.assertIsInstance(self.fails(self.client(e)), embed_client.NotAsked)      # one timeout is enough now
        self.assertEqual(len(e.seen), 4)

    def test_an_answer_between_timeouts_starts_the_count_again(self):
        slow = [0.6, 0.6, 0, 0.6, 0.6, 0]
        e = self.serve(lambda *a: (*vectors(*a)[:2], slow.pop(0)), 200)
        for wait in list(slow):
            if wait:
                self.assertTrue(self.fails(self.client(e)).timeout)
            else:
                self.client(e).embed_queries(["q"])

    def test_questions_that_time_out_side_by_side_count_once(self):
        """They all waited for the same request of a build: that is one slow moment, not a dead server."""
        b = embed_client.Breaker()
        for ticket in [b.enter()[1] for _ in range(4)]:
            b.leave(ticket, False, timed_out=True)
        self.assertEqual(b.enter()[0], 0)

    def test_the_requests_of_a_build_shrink_on_a_slow_server(self):
        now, sizes = [0.0], []

        def request(_self, texts, timeout):
            slow = embed_client.BATCH in sizes
            sizes.append(len(texts))
            now[0] += len(texts) * (0.4 if slow else 0.01)
            return [[1.0]] * len(texts)
        with mock.patch.object(embed_client, "time", mock.Mock(monotonic=lambda: now[0])), \
                mock.patch.object(embed_client.Embedder, "_request", request):
            c = embed_client.Embedder("http://127.0.0.1:1/v1", "m", query_timeout=2)      # 0.6 s for one request
            self.assertEqual(len(c.embed_docs([("x", None)] * 30)), 30)
        self.assertEqual(sizes, [2, 4, 8, 8, 4, 2, 1, 1])

    def one_at_a_time(self, seconds) -> Endpoint:
        """As bin/embed_server.mjs: one request after the other. `seconds(text)` = the work of one text."""
        lock = threading.Lock()

        def answer(path, payload):
            with lock:
                time.sleep(sum(map(seconds, payload["input"])))
            return vectors(path, payload)
        return self.serve(answer, 200)

    def test_questions_are_answered_while_a_build_embeds(self):
        e = self.one_at_a_time(lambda t: 0.3 if t.startswith("title") else 0.02)
        stop = threading.Event()

        def build():
            while not stop.is_set():
                self.client(e).embed_docs([("x", None)] * 8)
        b = threading.Thread(target=build)
        b.start()
        try:
            time.sleep(0.1)
            for _ in range(8):
                self.assertEqual(self.client(e, query_timeout=2).embed_queries(["q"]), [[1.0, 0.0]])
        finally:
            stop.set()
            b.join(10)

    def test_a_fast_server_gets_whole_batches(self):
        sizes = []

        def answer(path, payload):
            sizes.append(len(payload["input"]))
            return vectors(path, payload)
        c = self.client(self.serve(answer, 200), query_timeout=10)
        self.assertEqual(len(c.embed_docs([("x", None)] * 30)), 30)
        self.assertEqual((max(sizes), sum(sizes)), (embed_client.BATCH, 30))

    def test_questions_in_flight_are_limited_and_a_burst_opens_nothing(self):
        now, most, lock = [0], [0], threading.Lock()

        def answer(path, payload):
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            time.sleep(1)
            with lock:
                now[0] -= 1
            return vectors(path, payload)
        e = self.serve(answer, 200)
        got = []

        def ask():
            try:
                got.append(self.client(e, query_timeout=3).embed_queries(["q"]))
            except embed_client.EmbedError as err:
                got.append(err)
        threads = [threading.Thread(target=ask) for _ in range(16)]
        for x in threads:
            x.start()
        for x in threads:
            x.join(10)
        self.assertEqual(most[0], embed_client.QUESTIONS_AT_ONCE)
        refused = [x for x in got if isinstance(x, Exception)]
        self.assertGreaterEqual(len(got) - len(refused), embed_client.QUESTIONS_AT_ONCE)
        self.assertTrue(refused)                                 # a place came free too late for the last ones
        for x in refused:
            self.assertIsInstance(x, embed_client.NotAsked)
            self.assertIn("busy", x.reason)
        self.assertEqual(self.client(e, query_timeout=3).embed_queries(["q"]), [[1.0, 0.0]])

    def test_a_background_call_waits_long_and_asks_a_server_the_questions_leave_alone(self):
        e = self.serve(lambda *a: (*vectors(*a)[:2], 0.4))
        self.fails(self.client(e))
        self.assertIsInstance(self.fails(self.client(e)), embed_client.NotAsked)
        self.assertEqual(self.client(e).embed_queries(["q"], background=True), [[1.0, 0.0]])

    def test_the_late_result_of_an_old_question_does_not_count(self):
        with mock.patch.object(embed_client, "OPEN_SECONDS", 0.05):
            b = embed_client.Breaker()
            old = [b.enter()[1] for _ in range(3)]               # let through while closed
            b.leave(old[0], True)                                # the first one fails: open
            time.sleep(0.06)
            left, probe = b.enter()
            self.assertEqual(left, 0)
            b.leave(old[1], True)                                # an old one fails while the probe runs
            time.sleep(0.06)
            self.assertGreater(b.enter()[0], 0)                  # still one probe at a time
            b.leave(old[2], False)                               # an old one ends well: the probe decides all the same
            self.assertGreater(b.enter()[0], 0)
            b.leave(probe, False)
            self.assertEqual(b.enter()[0], 0)


ENGINE = """
import { appendFileSync } from "node:fs";
export class LlamaCpp {
  embedModelName = "fake";
  async computeParallelism() { return 1; }
  async threadsPerContext() { return 1; }
  async embedBatch(texts) {
    appendFileSync(process.env.FAKE_LOG, texts.join("\\n") + "\\n");
    await new Promise((done) => setTimeout(done, texts.includes("slow") ? 1000 : 0));
    return texts.map(() => ({ embedding: [1, 0] }));
  }
  async dispose() {}
}
"""


@unittest.skipUnless(shutil.which("node"), "no node")
class BundledServer(unittest.TestCase):
    """bin/embed_server.mjs itself, with an engine that only waits in place of the model."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = os.path.join(tmp.name, "asked.txt")
        os.makedirs(os.path.join(tmp.name, "dist"))
        for name, text in (("package.json", '{"type": "module"}'), ("dist/llm.js", ENGINE), ("asked.txt", "")):
            with open(os.path.join(tmp.name, name), "w", encoding="utf-8") as f:
                f.write(text)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        env = {**os.environ, "KI_QMD_DIR": tmp.name, "FAKE_LOG": self.log, "KI_EMBED_PORT": str(self.port),
               "KI_EMBED_HOST": "127.0.0.1"}
        proc = subprocess.Popen(["node", os.path.join(_kitest.BIN, "embed_server.mjs")], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertIn("embed server on", proc.stderr.readline())

    def send(self, text: str, cut: int = 0) -> socket.socket:
        """One request for the vector of `text`, without the last `cut` bytes of its body."""
        body = json.dumps({"input": [text]}).encode()
        s = socket.create_connection(("127.0.0.1", self.port), 10)
        self.addCleanup(s.close)
        s.sendall(b"POST /v1/embeddings HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s"
                  % (len(body), body[:len(body) - cut]))
        return s

    def wait_for(self, text: str) -> list[str]:
        end = time.monotonic() + 10
        while time.monotonic() < end:
            with open(self.log, encoding="utf-8") as f:
                asked = f.read().split()
            if text in asked:
                return asked
            time.sleep(0.02)
        self.fail(f"the engine never got {text!r}")

    def test_a_question_whose_client_left_does_not_block_the_next(self):
        for cut in (0, 5):
            with self.subTest(cut=cut):
                first = self.send("slow")
                self.wait_for("slow")
                self.send(f"left{cut}", cut).close()          # it waits behind the first, and its client goes
                time.sleep(0.2)
                self.assertEqual(embed_client.Embedder(f"http://127.0.0.1:{self.port}/v1", "m", timeout=8)
                                 .embed([f"next{cut}"]), [[1, 0]])
                self.assertTrue(first.recv(20).startswith(b"HTTP/1.1 200"))
                self.assertNotIn(f"left{cut}", self.wait_for(f"next{cut}"))       # no work for nobody

    def test_a_body_that_never_ends_does_not_block_the_next(self):
        self.send("half", 5)
        time.sleep(0.2)
        self.assertEqual(embed_client.Embedder(f"http://127.0.0.1:{self.port}/v1", "m", timeout=8).embed(["next"]), [[1, 0]])


class WrongAnswers(Http):
    def test_an_answer_that_is_no_list_of_vectors_is_an_embed_error(self):
        for body in ([1, 2], "text", None, 7, {"data": "x"}, {"data": ["x"]}, {"data": [{"embedding": 1}]}, {"data": []}):
            with self.subTest(body=body):
                e = self.serve(lambda *a, body=body: (200, body, 0))
                err = self.fails(self.client(e))
                self.assertNotIn("127.0.0.1", err.reason)
                self.fails(self.client(e))
                self.assertEqual(len(e.seen), 2)         # the server works: asked again


class Tokens(Http):
    def test_the_key_goes_to_tokenize(self):
        def answer(path, payload):
            return 200, {"tokens": [1, 2, 3]}, 0
        e = self.serve(answer)
        self.assertEqual(self.client(e, key="secret").count_tokens(["a", "b"]), [3, 3])
        self.assertEqual(e.seen, [("/tokenize", "Bearer secret")] * 2)

    def test_404_and_405_are_the_end_and_another_failure_is_not(self):
        for status in (404, 405):
            e = self.serve(lambda *a, status=status: (status, {}, 0))
            c = self.client(e)
            self.assertIsNone(c.count_tokens(["a"]))
            self.assertIsNone(c.count_tokens(["a"]))
            self.assertEqual(len(e.seen), 1)
        states = [503, 200]
        e = self.serve(lambda *a: (states.pop(0), {"tokens": [1]}, 0))
        c = self.client(e)
        self.assertIsNone(c.count_tokens(["a"]))
        self.assertEqual(c.count_tokens(["a"]), [1])

    def test_a_server_that_never_counts_does_not_hold_up_a_build(self):
        e = self.serve(lambda *a: (500, {}, 0))
        c = self.client(e)
        for _ in range(10):
            self.assertIsNone(c.count_tokens(["a"]))
        self.assertEqual(len(e.seen), embed_client.TOKENIZE_TRIES)


if __name__ == "__main__":
    unittest.main()
