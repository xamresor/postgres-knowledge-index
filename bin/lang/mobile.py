"""Mobile clients (Kotlin, Java) of an HTTP API: the Retrofit interface methods.

    interface Api {
        @GET("v1/report/orders/{object}")
        suspend fun orders(@Path("object") id: Int): Sheet
    }

bin/link_http.py links each one to the route it calls, like a frontend call site.
"""
from __future__ import annotations

import re

EXTENSIONS = (".kt", ".java")
RETROFIT_RE = re.compile(r'@(GET|POST|PUT|PATCH|DELETE)\(\s*(?:value\s*=\s*)?"([^"]+)"')
METHOD_RE = re.compile(r"\bfun\s+\w|\w+\s*\(")
LOOK_AHEAD = 4   # lines from the annotation to the method it marks (other annotations between)


def iter_calls(lines: list[str]):
    """(line number, verb, raw path) of each Retrofit annotation. The line is that of the method the
    annotation marks (the next `fun`, or a Java method, within a few lines), so the call belongs to it."""
    for i, line in enumerate(lines, 1):
        for verb, raw in RETROFIT_RE.findall(line):
            if "://" in raw:
                continue
            at = next((j for j in range(i, min(len(lines), i + LOOK_AHEAD) + 1)
                       if METHOD_RE.search(lines[j - 1]) and not lines[j - 1].lstrip().startswith("@")), i)
            yield at, verb.lower(), raw
