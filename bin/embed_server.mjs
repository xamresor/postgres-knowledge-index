#!/usr/bin/env node
// An embedding endpoint on the engine qmd already brings (node-llama-cpp), for the Postgres backend.
//
// Why this file exists
// --------------------
// The Postgres backend asks an HTTP endpoint for its vectors (bin/embed_client.py). With Ollama the
// same model on the same laptop took 12 minutes for a corpus that qmd embeds in under 3: qmd's
// engine picks the GPU by itself (Vulkan on an integrated Intel chip), Ollama ran on the CPU. This
// server loads the same GGUF file through qmd's own `LlamaCpp` class and answers the two calls the
// client makes, so nothing new is installed:
//
//   POST /v1/embeddings  {"input": ["text", ...]}   -> {"data": [{"index": 0, "embedding": [...]}, ...]}
//   POST /tokenize       {"content": "text"}        -> {"tokens": [...]}   (llama.cpp's shape; the client
//                                                      counts tokens with it for the 900-token chunk limit)
//   POST /rerank        {"query": "...", "documents": ["text", ...]} -> {"results": [{"index": 0,
//                       "relevance_score": 0.93}, ...]}  best first (qmd's reranker model, Qwen3 0.6B)
//   GET  /health, GET /v1/models
//
// The texts arrive already wrapped (`title: ... | text: ...`, `task: search result | query: ...`):
// bin/embed_client.py does that, as qmd does.
//
//   node bin/embed_server.mjs            # 127.0.0.1:11435
//   KI_EMBED_URL=http://127.0.0.1:11435/v1
//
// Settings: KI_EMBED_PORT (11435), KI_EMBED_HOST (127.0.0.1), KI_QMD_DIR (the qmd package folder;
// default: found from the `qmd` command), QMD_EMBED_MODEL (qmd's own variable, default
// embeddinggemma-300M Q8), QMD_LLAMA_GPU / QMD_FORCE_CPU (qmd's own switches), KI_EMBED_THREADS (CPU
// threads; default: the cores and the CPU quota this process has, less one or two, bin/embed_threads.mjs).
import { execFileSync } from "node:child_process";
import { realpathSync } from "node:fs";
import http from "node:http";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { capThreads, coreLimit } from "./embed_threads.mjs";

// The old KB_* names still work: a KB_X that is set, with KI_X not set, becomes KI_X.
for (const k of Object.keys(process.env)) {
  if (k.startsWith("KB_") && process.env["KI_" + k.slice(3)] === undefined) process.env["KI_" + k.slice(3)] = process.env[k];
}

function qmdDir() {
  if (process.env.KI_QMD_DIR) return process.env.KI_QMD_DIR;
  const exe = execFileSync("sh", ["-c", "command -v qmd"], { encoding: "utf8" }).trim();
  return path.resolve(path.dirname(realpathSync(exe)), "..");
}

const { LlamaCpp } = await import(pathToFileURL(path.join(qmdDir(), "dist", "llm.js")).href);
// The model stays loaded while the server runs: a search must not wait for a load.
const cores = coreLimit();
const llm = capThreads(new LlamaCpp({ inactivityTimeoutMs: 0 }), cores);
const MAX_BODY = 32 * 1024 * 1024;
// One request at a time: the engine splits a batch over its contexts itself. A job of the queue must always end, so
// it waits for no client: the body is read before.
let queue = Promise.resolve();

function send(res, code, body) {
  const text = JSON.stringify(body);
  res.writeHead(code, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(text) });
  res.end(text);
}

function readJson(req) {
  return new Promise((resolve, reject) => {
    const parts = [];
    let size = 0;
    req.on("data", (c) => {
      size += c.length;
      if (size > MAX_BODY) { reject(new Error("request body too large")); req.destroy(); return; }
      parts.push(c);
    });
    req.on("end", () => {
      try { resolve(JSON.parse(Buffer.concat(parts).toString("utf8") || "{}")); } catch (e) { reject(e); }
    });
    req.on("error", reject);
    req.on("close", () => reject(new Error("the client left")));   // after `end` this changes nothing
  });
}

async function embeddings(body) {
  const input = typeof body.input === "string" ? [body.input] : body.input;
  if (!Array.isArray(input) || !input.every((t) => typeof t === "string")) {
    return [400, { error: "input must be a string or a list of strings" }];
  }
  const out = await llm.embedBatch(input);
  if (out.length !== input.length || out.some((r) => !r || !Array.isArray(r.embedding))) {
    return [500, { error: "the engine gave no vector for a text" }];
  }
  return [200, { object: "list", model: body.model || llm.embedModelName,
                 data: out.map((r, index) => ({ object: "embedding", index, embedding: r.embedding })) }];
}

async function rerank(body) {
  const docs = body.documents;
  if (typeof body.query !== "string" || !Array.isArray(docs) || !docs.every((t) => typeof t === "string")) {
    return [400, { error: "query must be a string and documents a list of strings" }];
  }
  const out = await llm.rerank(body.query, docs.map((text, i) => ({ file: String(i), text })));
  const results = (out.results || []).map((r) => ({ index: parseInt(r.file, 10), relevance_score: r.score }));
  results.sort((a, b) => b.relevance_score - a.relevance_score);
  return [200, { model: out.model, results }];
}

const server = http.createServer(async (req, res) => {
  const url = (req.url || "").split("?")[0];
  if (req.method === "GET" && url === "/health") {
    return send(res, 200, { status: "ok", model: llm.embedModelName, gpu: llm.llama ? llm.llama.gpu : null });
  }
  if (req.method === "GET" && url === "/v1/models") {
    return send(res, 200, { object: "list", data: [{ id: llm.embedModelName, object: "model" }] });
  }
  if (req.method !== "POST" || !["/v1/embeddings", "/tokenize", "/rerank", "/v1/rerank"].includes(url)) {
    return send(res, 404, { error: "not found" });
  }
  let body;
  try {
    body = await readJson(req);
  } catch (e) {
    return send(res, 500, { error: String(e && e.message ? e.message : e) });
  }
  queue = queue.then(async () => {
    if (res.destroyed) return;     // the client left while its request waited
    try {
      if (url === "/tokenize") {
        if (typeof body.content !== "string") return send(res, 400, { error: "content must be a string" });
        const tokens = await llm.tokenize(body.content);
        return send(res, 200, { tokens: Array.from(tokens) });
      }
      const [code, answer] = url.endsWith("/rerank") ? await rerank(body) : await embeddings(body);
      return send(res, code, answer);
    } catch (e) {
      return send(res, 500, { error: String(e && e.message ? e.message : e) });
    }
  });
});

const port = parseInt(process.env.KI_EMBED_PORT || "11435", 10);
const host = process.env.KI_EMBED_HOST || "127.0.0.1";
server.listen(port, host, () => {
  console.error(`embed server on http://${host}:${port}/v1 (model ${llm.embedModelName}, at most ${cores} CPU threads)`);
});
for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, async () => { server.close(); try { await llm.dispose(); } catch {} process.exit(0); });
}
