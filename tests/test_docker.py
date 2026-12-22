#!/usr/bin/env python3
"""The Docker image for the shared server (Dockerfile, docker/compose.example.yml, docs/docker.md).

Checks the files, not a built image (no Docker needed): pinned versions, a non-root user, a build
context without private files, a sandbox container without network. Also the two code paths the
image depends on: run_code over a Unix socket (KI_SANDBOX_SOCKET) and a ready route table instead of
`php artisan route:list` (KI_ROUTES_DIR, or `routes = "<file>.json"`).
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from _kitest import BIN

import ki_core

ROOT = os.path.dirname(BIN)


def read(path: str) -> str:
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


def services(compose: str) -> dict[str, str]:
    """The text of each service block under `services:` (a stdlib reader for one known file)."""
    body = compose.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    out, name = {}, None
    for line in body.splitlines():
        m = re.match(r"^  ([a-z][\w-]*):\s*$", line)
        if m:
            name = m.group(1)
            out[name] = ""
        elif name:
            out[name] += line + "\n"
    return out


class Dockerfile(unittest.TestCase):
    def setUp(self):
        self.text = read("Dockerfile")

    def test_every_base_image_has_an_exact_version(self):
        froms = re.findall(r"(?m)^FROM\s+(\S+)", self.text)
        self.assertGreaterEqual(len(froms), 2)
        for image in froms:
            self.assertRegex(image, r":\d+\.\d+\.\d+-[\w.-]+$", f"base image without an exact version: {image}")
            self.assertNotIn("latest", image)

    def test_tools_are_pinned(self):
        args = dict(re.findall(r"(?m)^ARG\s+(\w+)=(\S*)", self.text))
        for key in ("QMD_VERSION", "GRAPHIFY_VERSION", "RUSTWORKX_VERSION", "HATCHLING_VERSION", "PSYCOPG_VERSION",
                    "PYYAML_VERSION"):
            self.assertRegex(args.get(key, ""), r"^\d+\.\d+\.\d+$", key)
        self.assertIn('"graphifyy==${GRAPHIFY_VERSION}"', self.text)
        self.assertIn('"rustworkx==${RUSTWORKX_VERSION}"', self.text)
        self.assertIn('"@tobilu/qmd@${QMD_VERSION}"', self.text)
        self.assertIn('"psycopg[binary]==${PSYCOPG_VERSION}"', self.text)
        # an OpenAPI spec in YAML as a route table (bin/openapi.py): the image reads it without a JSON copy
        self.assertIn('"PyYAML==${PYYAML_VERSION}"', self.text)
        # The floor that bin/install checks (fields the enrichers expect).
        graphify = tuple(map(int, args["GRAPHIFY_VERSION"].split(".")))
        self.assertGreaterEqual(graphify, (0, 9, 25))

    def test_postgres_compose_pins_its_images(self):
        compose = read("docker/compose.postgres.yml")
        images = re.findall(r"(?m)^\s+image:\s+(\S+)", compose)
        ki_image = "${KI_IMAGE:-ghcr.io/xamresor/postgres-knowledge-index:latest}"
        self.assertIn(ki_image, images)                # the published image; KI_IMAGE picks a local build
        for image in images:
            if image != ki_image:
                self.assertRegex(image, r":\d+\.\d+\.\d+-[\w.-]+$", f"image without an exact version: {image}")
        self.assertIn("pg.py migrate", compose)       # the schema is brought up to date before serving
        # published on loopback only; KI_PORT moves the host port (a second stack on one machine)
        # KI_BIND opens it to a private network only when the owner says so
        self.assertIn('"${KI_BIND:-127.0.0.1}:${KI_PORT:-8899}:8899"', compose)
        self.assertNotIn('"127.0.0.1:8899:8899"', compose)

    def test_the_port_variable_is_in_the_env_example(self):
        self.assertRegex(read("docker/postgres.env.example"), r"(?m)^# KI_PORT=8899")
        self.assertRegex(read("docker/postgres.env.example"), r"(?m)^# KI_BIND=127\.0\.0\.1")

    def test_the_image_brings_the_text_extractors(self):
        self.assertIn('ARG EXTRACTORS="poppler-utils pandoc tesseract-ocr catdoc"', self.text)
        self.assertRegex(self.text, r"apt-get install .*\$EXTRACTORS \$EXTRA_PACKAGES")

    def test_runtime_is_not_root_and_serves_ki_http(self):
        final = self.text.split("\nFROM ")[-1]
        users = re.findall(r"(?m)^USER\s+(\S+)", final)
        self.assertTrue(users, "the runtime stage sets no USER")
        self.assertNotIn(users[-1], ("root", "0", "0:0"))
        self.assertRegex(final, r'(?m)^CMD \["ki-http"\]')
        self.assertIn("/var/lib/knowledge-index", final)

    def test_context_files_the_dockerfile_copies_pass_the_dockerignore(self):
        ignore = read(".dockerignore")
        allowed = [p[1:].rstrip("/") for p in ignore.splitlines() if p.startswith("!")]
        for src in re.findall(r"(?m)^COPY\s+(?!--from)(.+)\s+\S+$", self.text):
            for path in src.split():
                if path == ".":
                    continue
                self.assertTrue(any(path == a or path.startswith(a + "/") for a in allowed),
                                f"{path} is copied but .dockerignore keeps it out")


class DockerIgnore(unittest.TestCase):
    def test_an_allow_list_that_keeps_private_files_out(self):
        lines = [x.strip() for x in read(".dockerignore").splitlines() if x.strip() and not x.startswith("#")]
        self.assertEqual(lines[0], "*", "start with '*' and allow what the image needs")
        allowed = [x[1:].rstrip("/") for x in lines if x.startswith("!")]
        for private in ("ki.projects.toml", "aliases.toml", "users.json", "smtp.env", "admins.txt",
                        "graphify-out", "repos", ".qmd", ".docs", "addons.json", "plugins", ".git"):
            self.assertFalse(any(fnmatch.fnmatch(private, a) for a in allowed), private)

    def test_every_file_the_wheel_force_includes_passes_the_allow_list(self):
        # pip builds the wheel from the build context: a forced include that .dockerignore keeps out
        # stops `docker build` (FileNotFoundError: Forced include not found).
        allowed = [x[1:].rstrip("/") for x in read(".dockerignore").splitlines() if x.startswith("!")]
        block = read("pyproject.toml").split("[tool.hatch.build.targets.wheel.force-include]", 1)[1]
        block = block.split("\n[", 1)[0]
        forced = re.findall(r'(?m)^"?([^"=\s]+)"?\s*=', block)
        self.assertIn("bin", forced)
        for path in forced:
            self.assertTrue(any(path == a or path.startswith(a + "/") for a in allowed),
                            f"pyproject.toml force-includes {path}, but .dockerignore keeps it out")

    def test_the_wheel_ships_the_socket_server(self):
        self.assertGreaterEqual(read("pyproject.toml").count("sandbox/socket-server.mjs"), 3)


class Compose(unittest.TestCase):
    def setUp(self):
        self.svc = services(read("docker/compose.example.yml"))

    def test_the_sandbox_has_no_network_and_no_ki_data(self):
        sb = self.svc["sandbox"]
        self.assertRegex(sb, r"(?m)^\s+network_mode:\s*none\s*$")
        self.assertRegex(sb, r"(?m)^\s+read_only:\s*true\s*$")
        self.assertRegex(sb, r"cap_drop:\s*\[ALL\]")
        self.assertNotIn("ports:", sb)
        self.assertNotIn("ki-data", sb)
        self.assertNotIn("/code", sb)
        self.assertIn("socket-server.mjs", sb)

    def test_the_two_share_only_the_socket(self):
        ki, sb = self.svc["ki"], self.svc["sandbox"]
        sock = re.search(r"KI_SANDBOX_SOCKET:\s*(\S+)", ki).group(1)
        self.assertIn(f"KI_SANDBOX_SOCKET: {sock}", sb)
        volume = re.search(r"-\s*([\w-]+):" + re.escape(os.path.dirname(sock)) + r"\s*$", ki, re.M).group(1)
        self.assertIn(f"- {volume}:{os.path.dirname(sock)}", sb)

    def test_code_and_config_are_read_only(self):
        ki = self.svc["ki"]
        for line in re.findall(r"(?m)^\s+- (/\S+:\S+)$", ki):
            self.assertTrue(line.endswith(":ro"), f"host folder mounted writable: {line}")
        self.assertIn("KI_SERVER", ki)
        self.assertIn("127.0.0.1:8790:8790", ki)


class RunCodeOverSocket(unittest.TestCase):
    """run_code with KI_SANDBOX_SOCKET: the same line protocol, spoken to a service instead of a child."""

    def serve(self, script):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: os.path.isdir(d) and __import__("shutil").rmtree(d, ignore_errors=True))
        path = os.path.join(d, "s.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)
        self.seen: list = []

        def run():
            conn, _ = srv.accept()
            with conn, conn.makefile("r") as rd, conn.makefile("w") as wr:
                self.seen.append(json.loads(rd.readline()))
                script(rd, wr, self.seen)
            srv.close()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        p = mock.patch.object(ki_core, "SANDBOX_SOCKET", path)
        p.start()
        self.addCleanup(p.stop)
        return path

    def test_tool_calls_go_through_call_tool_with_the_callers_rights(self):
        def script(rd, wr, seen):
            wr.write(json.dumps({"call": "version", "args": {}}) + "\n")
            wr.flush()
            seen.append(json.loads(rd.readline()))
            wr.write(json.dumps({"done": True, "output": "hi", "value": {"n": 1}, "error": None, "calls": 1}) + "\n")
            wr.flush()
        self.serve(script)
        calls = []
        with mock.patch.object(ki_core, "call_tool", lambda n, a, al=None, c=None, nested=False: calls.append((n, al, c)) or "v1"):
            out = ki_core.run_code("return 1", {"api"}, "ann")
        self.assertIn("hi", out)
        self.assertIn('"n": 1', out)
        self.assertIn("[run_code: 1 ki() call(s)]", out)
        self.assertEqual(self.seen[0]["code"], "return 1")
        self.assertEqual(self.seen[1], {"result": "v1"})
        self.assertEqual(calls, [("version", {"api"}, "ann")])

    def test_a_service_that_hangs_up_is_an_error(self):
        self.serve(lambda rd, wr, seen: None)
        with self.assertRaisesRegex(ki_core.ToolError, "sandbox stopped"):
            ki_core.run_code("return 1", None, None)

    def test_no_service_is_an_error_not_a_hang(self):
        with mock.patch.object(ki_core, "SANDBOX_SOCKET", "/nonexistent/ki-sandbox.sock"):
            with self.assertRaisesRegex(ki_core.ToolError, "does not answer"):
                ki_core.run_code("return 1", None, None)


FAKE_GRAPHIFY = r"""#!/bin/sh
case "$1" in
  update) mkdir -p "${GRAPHIFY_OUT:-$2/graphify-out}"; (cd "$2" && find . -mindepth 1 \( -type f -o -type l \) | sed "s|^\\./||" | LC_ALL=C sort) > "${GRAPHIFY_OUT:-$2/graphify-out}/seen.txt"
          echo '{"directed": true, "multigraph": false, "graph": {}, "nodes": [{"id": "n", "label": "n"}], "links": []}' > "${GRAPHIFY_OUT:-$2/graphify-out}/graph.json" ;;
esac
exit 0
"""
# 2026-12-17: the log path is written into the script (setUp). The build gives the indexed app an emptied
# environment, so the fake cannot take the path from a variable.
FAKE_PHP = "#!/bin/sh\necho called >> \"@LOG@\"\nexit 1\n"


class RouteTableFromAFile(unittest.TestCase):
    """bin/ki takes a ready route table when PHP is not there (the image has none)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = self.d = tmp.name
        self.home, fake, self.src = (os.path.join(d, x) for x in ("ki", "fakebin", "src"))
        for p in (self.home, fake, self.src):
            os.makedirs(p)
        with open(os.path.join(self.src, "a.py"), "w") as f:
            f.write("x = 1\n")
        with open(os.path.join(self.src, "artisan"), "w") as f:     # a Laravel app: artisan runs there
            f.write("<?php\n")
        self.php_log = os.path.join(d, "php.log")
        for name, body in (("graphify", FAKE_GRAPHIFY), ("php", FAKE_PHP.replace("@LOG@", self.php_log))):
            path = os.path.join(fake, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        self.env = {**os.environ, "KI_HOME": self.home,
                    "PATH": fake + os.pathsep + os.environ["PATH"]}
        self.env.pop("KI_ROUTES_DIR", None)
        self.rows = [{"method": "GET|HEAD", "uri": "api/orders", "action": "App\\OrderController@index"}]

    def config(self, routes: str):
        with open(os.path.join(self.home, "ki.projects.toml"), "w") as f:
            f.write(f'[[project]]\nname = "one"\ncode = ["{self.src}"]\nroutes = "{routes}"\n')

    def write(self, path: str, data) -> str:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))
        return path

    def build(self, **env) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", os.path.join(BIN, "ki"), "graph"], env={**self.env, **env},
                              capture_output=True, text=True, timeout=120)

    def table(self):
        with open(os.path.join(self.home, "routes.one.json")) as f:
            return json.load(f)

    def test_ki_routes_dir(self):
        self.config(self.src)
        rdir = os.path.join(self.d, "routes")
        self.write(os.path.join(rdir, "one.json"), self.rows)
        self.build(KI_ROUTES_DIR=rdir)
        self.assertEqual(self.table(), self.rows)
        self.assertFalse(os.path.exists(self.php_log), "php ran although a route table was given")

    def test_routes_names_a_json_file(self):
        self.config(self.write(os.path.join(self.d, "r", "api.json"), self.rows))
        self.build()
        self.assertEqual(self.table(), self.rows)
        self.assertFalse(os.path.exists(self.php_log))

    def test_a_broken_file_keeps_the_previous_table(self):
        self.config(self.write(os.path.join(self.d, "r", "api.json"), "{not json"))
        self.write(os.path.join(self.home, "routes.one.json"), self.rows)
        p = self.build()
        self.assertIn("using the previous route table", p.stderr)
        self.assertEqual(self.table(), self.rows)

    def test_artisan_runs_without_the_tokens_of_the_code_hosts(self):
        # `php artisan` runs the indexed app's own code: it gets no code-host token, neither a default
        # variable nor one that a [[source]] names in `token_env`.
        with open(os.path.join(self.env["PATH"].split(os.pathsep)[0], "php"), "w") as f:
            # only the variables in question: a failing assertion must not print the whole environment
            f.write('#!/bin/sh\necho "gh=$KI_GITHUB_TOKEN gt=$KI_GITEA_TOKEN acme=$KI_ACME_TOKEN '
                    f'log=$LOG_CHANNEL home=$KI_HOME" >> "{self.php_log}"\nexit 1\n')
        with open(os.path.join(self.home, "ki.projects.toml"), "w") as f:
            f.write(f'[[project]]\nname = "one"\ncode = ["{self.src}"]\nroutes = "{self.src}"\n\n'
                    '[[source]]\nhost = "gitea"\norg = "acme"\nurl = "https://git.example"\n'
                    'token_env = "KI_ACME_TOKEN"\n')
        # 2026-12-17: artisan runs only on request (KI_ROUTES=artisan), and then with no KI_* variable at all
        self.build(KI_ROUTES="artisan", KI_GITHUB_TOKEN="tok-gh-1", KI_GITEA_TOKEN="tok-gt-2",
                   KI_ACME_TOKEN="tok-acme-3")
        with open(self.php_log) as f:
            env = f.read()
        self.assertEqual(env.strip(), "gh= gt= acme= log=null home=")

    def test_without_a_file_artisan_runs_when_asked(self):
        self.config(self.src)
        p = self.build(KI_ROUTES="artisan")
        self.assertTrue(os.path.exists(self.php_log))
        self.assertIn("php artisan route:list failed", p.stderr)
        self.assertEqual(self.table(), [])


class DemoInDocker(unittest.TestCase):
    """The demo the docs point a new user at (examples/demo/config, examples/demo/src mounted as /code).
    The image has no PHP, so the route table ships as a file: without it the demo had 0 route contracts."""

    DEMO = os.path.join(ROOT, "examples", "demo")

    def config(self) -> list[dict]:
        import tomllib
        with open(os.path.join(self.DEMO, "config", "ki.projects.toml"), "rb") as f:
            return tomllib.load(f)["project"]

    def host_path(self, path: str) -> str:
        """/code is examples/demo/src, /etc/knowledge-index is examples/demo/config (the two mounts)."""
        for mount, folder in (("/code/", "src"), ("/etc/knowledge-index/", "config")):
            if path.startswith(mount):
                return os.path.join(self.DEMO, folder, path[len(mount):])
        self.fail(f"not under a mount of the stack: {path}")

    def test_every_path_of_the_config_is_in_the_demo(self):
        for p in self.config():
            for key in ("code", "calls"):
                for folder in p.get(key, []):
                    self.assertTrue(os.path.isdir(self.host_path(folder)), folder)
            if p.get("docs"):
                self.assertTrue(os.path.isdir(self.host_path(p["docs"])), p["docs"])

    def test_the_api_reads_a_ready_route_table_equal_to_the_artisan_stub(self):
        api = next(p for p in self.config() if p["name"] == "shop-api")
        self.assertTrue(api["routes"].endswith(".json"), "the image has no PHP: routes must name a file")
        # not under src/: the table is an index of the routes, and the code folder is what the index describes
        self.assertTrue(api["routes"].startswith("/etc/knowledge-index/"), api["routes"])
        with open(self.host_path(api["routes"])) as f:
            table = json.load(f)
        stub = read("examples/demo/src/shop-api/artisan")
        prefix = re.search(r"\$c = '([^']+)';", stub).group(1).replace("\\\\", "\\")
        rows = [{"method": m, "uri": u, "action": prefix + a}
                for m, u, a in re.findall(r"\['([^']+)', '([^']+)', '([^']+)'\]", stub)]
        self.assertGreaterEqual(len(rows), 10)
        self.assertEqual(table, rows)

    def test_the_web_project_serves_the_api(self):
        web = next(p for p in self.config() if p["name"] == "shop-web")
        self.assertEqual(web.get("serves"), "shop-api")


class Workflows(unittest.TestCase):
    """CI builds the image the compose file pulls, and the unit suite runs on the Dockerfile's versions."""

    def test_the_image_workflow_pushes_the_image_the_compose_file_pulls(self):
        wf = read(".github/workflows/image.yml")
        self.assertIn("images: ghcr.io/xamresor/postgres-knowledge-index", wf)
        self.assertIn("ghcr.io/xamresor/postgres-knowledge-index:latest", read("docker/compose.postgres.yml"))
        self.assertIn("packages: write", wf)
        self.assertIn("password: ${{ secrets.GITHUB_TOKEN }}", wf)
        self.assertIn("branches: [main]", wf)
        self.assertIn("type=sha,prefix=,format=short", wf)
        self.assertIn("type=raw,value=latest,enable={{is_default_branch}}", wf)
        self.assertIn("type=semver,pattern={{version}}", wf)

    def test_a_release_tag_publishes_server_json_to_the_mcp_registry(self):
        """Each version is its own registry entry: the tag publishes it, after the image the registry checks."""
        wf = read(".github/workflows/image.yml")
        job = wf[wf.index("\n  registry:\n"):]
        self.assertIn("needs: image", job)
        self.assertIn("if: startsWith(github.ref, 'refs/tags/v')", job)
        self.assertIn("id-token: write", job)
        self.assertIn("mcp-publisher login github-oidc", job)
        self.assertIn("sha256sum -c -", job)
        self.assertRegex(job, r'PUBLISHER_SHA256: [0-9a-f]{64}\n')
        self.assertNotIn("secrets.", job)

    def test_the_catalog_manifests_name_the_version_of_this_checkout(self):
        """A release bumps VERSION, server.json (MCP Registry, also the image tag) and lhm.plugin.json (LobeHub,
        published by hand: `npx -y @lobehub/market-cli plugin update`) together."""
        import json
        version = read("VERSION").strip()
        server = json.loads(read("server.json"))
        self.assertEqual(server["version"], version)
        self.assertTrue(server["packages"][0]["identifier"].endswith(":" + version))
        self.assertEqual(json.loads(read("lhm.plugin.json"))["version"], version)

    def test_the_image_is_signed_and_carries_an_sbom(self):
        """Keyless cosign signature by digest (GitHub OIDC), an SPDX SBOM and provenance, and docs/security.md
        tells a customer how to check the signature with the identity of this workflow."""
        wf = read(".github/workflows/image.yml")
        job = wf[wf.index("\n  image:\n"):wf.index("\n  registry:\n")]
        self.assertIn("id-token: write", job)
        self.assertIn("sbom: true", job)
        self.assertIn("provenance: mode=max", job)
        self.assertIn("format: spdx-json", job)
        self.assertIn("cosign sign --yes", job)
        self.assertIn("cosign attest --yes --type spdxjson", job)
        self.assertIn("@${{ steps.build.outputs.digest }}", job)
        self.assertNotIn("COSIGN_PRIVATE_KEY", job)   # keyless: no key to keep
        doc = read("docs/security.md")
        self.assertIn("cosign verify ghcr.io/xamresor/postgres-knowledge-index", doc)
        self.assertIn("https://token.actions.githubusercontent.com", doc)
        self.assertIn("xamresor/postgres-knowledge-index/.github/workflows/image.yml@", doc)

    def test_every_action_is_pinned_by_commit(self):
        for name in ("image.yml", "tests.yml"):
            for ref in re.findall(r"uses:\s*(\S+)", read(f".github/workflows/{name}")):
                self.assertRegex(ref, r"@[0-9a-f]{40}$", f"{name}: {ref}")

    def test_the_suite_uses_the_versions_of_the_dockerfile(self):
        args = dict(re.findall(r"(?m)^ARG\s+(\w+)=(\S*)", read("Dockerfile")))
        wf = read(".github/workflows/tests.yml")
        for pkg, key in (("graphifyy", "GRAPHIFY_VERSION"), ("rustworkx", "RUSTWORKX_VERSION"),
                         ("psycopg[binary]", "PSYCOPG_VERSION"), ("PyYAML", "PYYAML_VERSION")):
            self.assertIn(f'"{pkg}=={args[key]}"', wf)
        self.assertIn(f'"@tobilu/qmd@{args["QMD_VERSION"]}"', wf)
        db = re.search(r"image:\s+(pgvector/pgvector:\S+)", read("docker/compose.postgres.yml")).group(1)
        self.assertIn(f"image: {db}", wf)


if __name__ == "__main__":
    unittest.main()
