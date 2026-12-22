"""bin/embed_threads.mjs: the embedding engine starts no more threads than the process has cores.

llama.cpp's threads wait for each other in a busy loop: 6 threads on 4 cores took 2900 ms for a query that
takes 45 ms (measured 2026-12-22 in a container with 4 of the machine's 6 cores)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest

from _kitest import BIN

PROBE = """
import { quotaCores, coreLimit, capThreads } from %s;
const qmd = (cores, gpu) => ({      // the arithmetic of qmd's LlamaCpp
  async computeParallelism() { return gpu ? 8 : Math.max(1, Math.min(4, Math.floor(cores / 4))); },
  async threadsPerContext(n) { return gpu ? 0 : Math.max(1, Math.floor(cores / n)); },
});
const plan = async (cores, limit, gpu = false, env = {}) => {
  const llm = capThreads(qmd(cores, gpu), limit, env);
  const n = await llm.computeParallelism(150);
  return [n, await llm.threadsPerContext(n)];
};
const none = () => "max 100000";
console.log(JSON.stringify({
  quota: [quotaCores("400000 100000"), quotaCores("150000 100000"), quotaCores("50000 100000"),
          quotaCores("max 100000") === Infinity, quotaCores("") === Infinity],
  spare: [1, 2, 3, 4, 6, 8, 32].map((n) => coreLimit({}, none, n)), quota4: coreLimit({}, () => "400000 100000", 16),
  asked: ["1", "6", "9999", "x"].map((v) => coreLimit({ KI_EMBED_THREADS: v }, none, 6)),
  nogroup: coreLimit({}, () => { throw new Error("x"); }, 6),
  fewer: await plan(6, 4), same: await plan(6, 6), many: await plan(32, 8), tiny: await plan(16, 2),
  gpu: await plan(16, 2, true), told: await plan(16, 4, false, { QMD_EMBED_PARALLELISM: "4" }),
}));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Threads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        code = PROBE % json.dumps("file://" + os.path.join(BIN, "embed_threads.mjs"))
        p = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise AssertionError(p.stderr)
        cls.got = json.loads(p.stdout)

    def test_the_cpu_quota_of_a_container(self):
        self.assertEqual(self.got["quota"], [4, 1, 1, True, True])
        self.assertEqual(self.got["quota4"], 3)

    def test_a_core_or_two_stay_free_for_other_programs(self):
        self.assertEqual(self.got["spare"], [1, 2, 2, 3, 4, 6, 30])
        self.assertEqual(self.got["nogroup"], 4)

    def test_the_setting_goes_up_to_the_cores_there_are(self):
        self.assertEqual(self.got["asked"], [1, 6, 6, 4])

    def test_never_more_threads_than_cores(self):
        self.assertEqual(self.got["fewer"], [1, 4])     # was [1, 6]
        self.assertEqual(self.got["same"], [1, 6])      # all cores: qmd's own numbers
        self.assertEqual(self.got["many"], [2, 4])      # was [4, 8]
        self.assertEqual(self.got["tiny"], [1, 2])
        self.assertEqual(self.got["told"], [4, 1])      # qmd's own switch keeps the number of contexts

    def test_a_gpu_is_left_alone(self):
        self.assertEqual(self.got["gpu"], [8, 0])


if __name__ == "__main__":
    unittest.main()
