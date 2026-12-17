// run_code sandbox as a service: one runner.mjs per connection on a Unix socket.
//
// The KI server normally starts runner.mjs itself (ki_core.run_code). With KI_SANDBOX_SOCKET set there,
// it connects to this service instead, and the runner lives in another container: no network, a
// read-only root and no access to the index or the config (docs/docker.md). The protocol is the
// runner's own (one JSON object per line, see runner.mjs); this file only pipes the socket to it.
//
// Each runner gets the same walls as on the KI host: the Node permission model with read access to
// this folder only, a CPU-seconds limit, a limit on writable memory and at most 64 open files (ulimit).
// The network: closed by the permission model when this Node knows --allow-net, and in any case by the
// container this service is meant for (docs/docker.md: no network). At most KI_SANDBOX_MAX
// runners at once; one more connection gets a "busy" answer at once.
import { spawn } from "node:child_process";
import { chmodSync, unlinkSync } from "node:fs";
import net from "node:net";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// The old KB_* names still work: a KB_X that is set, with KI_X not set, becomes KI_X.
for (const k of Object.keys(process.env)) {
  if (k.startsWith("KB_") && process.env["KI_" + k.slice(3)] === undefined) process.env["KI_" + k.slice(3)] = process.env[k];
}

const DIR = dirname(fileURLToPath(import.meta.url));
const SOCKET = process.env.KI_SANDBOX_SOCKET || "/run/ki-sandbox/sandbox.sock";
const MAX = Math.max(1, Number(process.env.KI_SANDBOX_MAX) || 4);
const CPU = (Number(process.env.KI_RUN_SECONDS) || 20) + 10;
// Writable memory of one runner in kilobytes (`ulimit -d`), as ki_core sets it (KI_RUN_DATA_MB, 0 = no limit).
const DATA_MB = process.env.KI_RUN_DATA_MB === undefined ? 2048 : Math.max(0, Number(process.env.KI_RUN_DATA_MB) || 0);
const LIMITS = `ulimit -t ${CPU} -n 64` + (DATA_MB > 0 ? ` -d ${DATA_MB * 1024}` : "");
const log = (s) => process.stderr.write(`${new Date().toISOString()} ki-sandbox: ${s}\n`);

let busy = 0;
const server = net.createServer((sock) => {
  sock.on("error", () => {});
  if (busy >= MAX) {
    sock.end(JSON.stringify({ done: true, output: "", value: null, calls: 0,
      error: `the sandbox runs ${MAX} programs already; try again` }) + "\n");
    return;
  }
  busy++;
  const child = spawn("/bin/sh", ["-c", `${LIMITS}; exec "$@"`, "sh",
    process.execPath, "--permission", `--allow-fs-read=${DIR}`, join(DIR, "runner.mjs")],
    { cwd: DIR, env: { PATH: process.env.PATH || "/usr/bin:/bin", NODE_OPTIONS: "" } });
  let err = "";
  let done = false;  // "error" and "close" may both come: free the slot and answer once
  const finish = () => {
    if (done) return false;
    done = true;
    busy--;
    return true;
  };
  child.stderr.on("data", (d) => { err = (err + d).slice(-400); });
  child.stdin.on("error", () => {});
  sock.pipe(child.stdin);
  child.stdout.pipe(sock);
  sock.on("close", () => { if (child.exitCode === null) child.kill("SIGKILL"); });
  // A runner that cannot start (no shell, no folder, no free process) emits "error": without a handler
  // the whole service would stop. The caller gets an answer in the runner's own shape instead.
  child.on("error", (e) => {
    if (!finish()) return;
    log(`runner did not start: ${e.code || e.message}`);
    sock.end(JSON.stringify({ done: true, output: "", value: null, calls: 0,
      error: "the sandbox could not start a runner; try again" }) + "\n");
  });
  child.on("close", (code, signal) => {
    if (!finish()) return;
    if (code !== 0) log(`runner stopped (${signal || code}): ${err.trim() || "no message"}`);
    sock.end();
  });
});

try { unlinkSync(SOCKET); } catch { /* no old socket */ }
server.listen(SOCKET, () => {
  chmodSync(SOCKET, 0o660);  // the KI server runs as the same user (uid 10001 in the image)
  log(`listening on ${SOCKET}, at most ${MAX} programs at once`);
});
for (const sig of ["SIGTERM", "SIGINT"]) process.on(sig, () => server.close(() => process.exit(0)));
