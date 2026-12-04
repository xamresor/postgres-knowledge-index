#!/usr/bin/env python3
"""The Helm chart in deploy/helm/knowledge-index (docs/kubernetes.md), checked without helm.

Standard library only: a small reader for the block-and-flow YAML of values.yaml (it is written for that
file, not for YAML in general), and checks on the template text:

  * every `.Values.x.y` a template reads exists in values.yaml;
  * every `{{ if | range | with | define }}` has its `{{ end }}`;
  * the pods run as the image's user, with a read-only root and the probe on /healthz;
  * appVersion is VERSION (a release bumps both, like server.json).

`helm lint` and `helm template` are the real check (docs/kubernetes.md, "Check the chart"). They are not part of
the suite: a test that skips without helm would run in no mode (tests/run_all.py).
"""
from __future__ import annotations

import glob
import os
import re
import unittest

from _kitest import BIN

ROOT = os.path.dirname(BIN)
CHART = os.path.join(ROOT, "deploy", "helm", "knowledge-index")


def read(*parts: str) -> str:
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


def _flow(text: str):
    """`{a: 1, b: {c: 2}, d: [x, y]}` -> dict; `[...]` -> list; else the scalar text."""
    text = text.strip()
    if text.startswith("{") and text.endswith("}"):
        out = {}
        for part in _split(text[1:-1]):
            k, _, v = part.partition(":")
            out[k.strip()] = _flow(v)
        return out
    if text.startswith("[") and text.endswith("]"):
        return [_flow(p) for p in _split(text[1:-1])]
    return text.strip('"')


def _split(text: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in text:
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


def values_tree(text: str) -> dict:
    """The mappings of values.yaml by indentation. A list stays a list (its items are not read), a block
    scalar (`key: |`) is a string."""
    root: dict = {}
    stack = [(-1, root)]
    block = None   # indentation of the key that opened a block scalar
    for raw in text.splitlines():
        if block is not None:
            if raw.strip() and len(raw) - len(raw.lstrip()) <= block:
                block = None
            else:
                continue
        line = raw.split(" #")[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        if body.startswith("- "):
            continue                      # a list item: the list itself is the leaf
        m = re.match(r"^([A-Za-z0-9_.-]+):(.*)$", body)
        if not m:
            continue
        key, rest = m.group(1), m.group(2).strip()
        while stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        if rest in ("|", ">", "|-", ">-"):
            parent[key] = ""
            block = indent
        elif rest == "":
            parent[key] = {}
            stack.append((indent, parent[key]))
        else:
            parent[key] = _flow(rest)
    return root


class Chart(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.values = values_tree(read(CHART, "values.yaml"))
        cls.templates = {os.path.basename(p): read(p) for p in glob.glob(os.path.join(CHART, "templates", "*"))}

    def test_the_chart_names_the_version_of_this_checkout(self):
        chart = read(CHART, "Chart.yaml")
        self.assertRegex(chart, r"(?m)^apiVersion: v2$")
        app = re.search(r'(?m)^appVersion: "([^"]+)"$', chart).group(1)
        self.assertEqual(app, read(ROOT, "VERSION").strip())

    def test_every_value_a_template_reads_exists(self):
        missing = []
        for name, text in self.templates.items():
            for path in re.findall(r"\.Values((?:\.[A-Za-z_][A-Za-z0-9_]*)+)", text):
                node = self.values
                for key in path.strip(".").split("."):
                    if not isinstance(node, dict) or key not in node:
                        missing.append(f"{name}: .Values{path}")
                        break
                    node = node[key]
        self.assertEqual(missing, [])

    def test_every_block_is_closed(self):
        for name, text in self.templates.items():
            opened = len(re.findall(r"\{\{-?\s*(?:if|range|with|define)\b", text))
            closed = len(re.findall(r"\{\{-?\s*end\s*-?\}\}", text))
            self.assertEqual(opened, closed, name)
            self.assertEqual(text.count("{{"), text.count("}}"), name)

    def test_the_pods_are_locked_down(self):
        pod, ctr = self.values["podSecurityContext"], self.values["securityContext"]
        uid = re.search(r"useradd --uid (\d+)", read(ROOT, "Dockerfile")).group(1)
        self.assertEqual(pod["runAsUser"], uid)
        self.assertEqual(pod["runAsNonRoot"], "true")
        self.assertEqual(ctr["readOnlyRootFilesystem"], "true")
        self.assertEqual(ctr["allowPrivilegeEscalation"], "false")
        self.assertEqual(ctr["capabilities"], {"drop": ["ALL"]})
        for name in ("deployment.yaml", "build.yaml", "embed.yaml"):
            self.assertIn("toYaml .Values.securityContext", self.templates[name], name)
            self.assertIn("automountServiceAccountToken: false", self.templates[name], name)

    def test_the_server_probes_healthz_and_does_not_build(self):
        dep = self.templates["deployment.yaml"]
        self.assertEqual(dep.count("httpGet: {path: /healthz, port: http}"), 3)
        self.assertIn('name: KI_REBUILD\n              value: "off"', dep)
        self.assertIn('"/opt/ki/scripts/pg.py", "migrate"', dep)
        self.assertIn("emptyDir", dep)
        self.assertNotIn("persistentVolumeClaim", dep)

    def test_one_server_replica_by_default(self):
        """Paging cursors and the browser sign-in live in one replica's memory. The plain Service spreads
        requests over the replicas, so the default is one replica; more need ingress.sticky (or the Service's
        ClientIP affinity), and the notes say so when neither is set."""
        self.assertEqual(self.values["server"]["replicas"], "1")
        self.assertEqual(self.values["service"]["sessionAffinity"], "None")
        self.assertEqual(self.values["ingress"]["sticky"], "authorization")
        notes = self.templates["NOTES.txt"]
        self.assertIn("gt (int .Values.server.replicas) 1", notes)
        self.assertIn("ingress.sticky", notes)
        self.assertIn("ingress.sticky", read(ROOT, "docs", "kubernetes.md").split("## Several replicas", 1)[1])

    def test_one_build_at_a_time(self):
        build = self.templates["build.yaml"]
        self.assertIn("concurrencyPolicy: Forbid", build)
        self.assertIn("pg.py migrate", build)

    def test_the_examples_use_known_values(self):
        for name in ("values-cloudnativepg.yaml",):
            tree = values_tree(read(ROOT, "deploy", "helm", "examples", name))
            for top, sub in tree.items():
                self.assertIn(top, self.values, f"{name}: {top}")
                if isinstance(sub, dict):
                    for key in sub:
                        self.assertIn(key, self.values[top], f"{name}: {top}.{key}")


if __name__ == "__main__":
    unittest.main()
