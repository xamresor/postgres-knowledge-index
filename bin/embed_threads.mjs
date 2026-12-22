// How many CPU threads the embedding engine may use.
//
// qmd asks llama.cpp for the number of math cores, which is the number of cores of the machine. In a
// container that may use 4 of 6 cores the engine then runs 6 threads on 4 cores. llama.cpp's threads wait
// for each other in a busy loop, so one thread without a core stops all of them: measured 2026-12-22, a
// query took 2900 ms instead of 45 ms and a first build 82 minutes. So the limit is what the process really
// has: the cores it may run on and the CPU quota of its cgroup (`docker --cpus`).
//
// The same happens when another program takes a core. With one of 6 cores busy, 6 threads needed 11.7 s for
// two long chunks and 4 threads 3.1 s; on an idle machine 6 and 4 threads were equally fast (0.8 s). So one
// or two cores stay free. KI_EMBED_THREADS sets the number by hand, up to the cores there are.
import { readFileSync } from "node:fs";
import os from "node:os";

// cgroup v2 `cpu.max` ("400000 100000" = 4 cores, "max 100000" = no quota) -> whole cores, or Infinity.
export function quotaCores(text) {
  const [quota, period] = String(text || "").trim().split(/\s+/).map(Number);
  return quota > 0 && period > 0 ? Math.max(1, Math.floor(quota / period)) : Infinity;
}

export function coreLimit(env = process.env, readQuota = () => readFileSync("/sys/fs/cgroup/cpu.max", "utf8"),
                          available = os.availableParallelism()) {
  let quota = Infinity;
  try { quota = quotaCores(readQuota()); } catch { /* no cgroup v2: no quota known */ }
  const cores = Math.max(1, Math.min(available, quota));
  const asked = parseInt(env.KI_EMBED_THREADS || "", 10);
  return asked > 0 ? Math.min(asked, cores) : cores - Math.min(2, Math.floor(cores / 3));
}

// Keep qmd's own numbers and only lower them. 0 threads means "a GPU, the library decides": left alone.
export function capThreads(llm, limit, env = process.env) {
  const contexts = llm.computeParallelism.bind(llm);
  const threads = llm.threadsPerContext.bind(llm);
  llm.computeParallelism = async (mb) => {
    const n = await contexts(mb);
    if (env.QMD_EMBED_PARALLELISM || (await threads(1)) === 0) return n;
    return Math.max(1, Math.min(n, Math.floor(limit / 4)));
  };
  llm.threadsPerContext = async (n) => {
    const t = await threads(n);
    return t === 0 ? 0 : Math.max(1, Math.min(t, Math.floor(limit / n)));
  };
  return llm;
}
