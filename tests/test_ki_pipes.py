"""A build step must not pipe a Python step into `head`.

`head` exits after its lines; the Python step then writes into a closed pipe, dies with BrokenPipeError, and with
`set -o pipefail` the whole build fails. It happened on Windows (Docker Desktop), 2026-11-29: the label step printed
12 lines into `| head -1`. Use `| sed -n 1p` (it reads everything) instead.
"""
from __future__ import annotations

import os
import re
import unittest

from _kitest import BIN


class NoPythonIntoHead(unittest.TestCase):
    def test_no_python_step_is_piped_into_head(self):
        for name in ("ki", "ki-refresh"):
            with open(os.path.join(BIN, name), encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    if re.search(r'"\$PY"[^#]*\|\s*head\b', line):
                        self.fail(f"bin/{name}:{n}: a Python step piped into head: {line.strip()}")


if __name__ == "__main__":
    unittest.main()
