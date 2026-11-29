#!/usr/bin/env python3
"""An OpenAPI (3.x) or Swagger (2.0) file as a route table: the routes of a backend that is not Laravel.

    openapi.py <spec.json|spec.yaml>      print the route table (JSON) on stdout

bin/ki reads a project's `routes` file (or `KI_ROUTES_DIR/<project>.json`) through `route_table_bytes`:
a JSON list (`php artisan route:list --json`) stays as it is; an OpenAPI document becomes rows of the
same shape, so the HTTP edges (bin/link_http.py), the contracts and the Postgres route tables need no
second code path.

One row per path and verb:

    method      the verb, upper case
    uri         the server's base path (`servers[0].url`, or Swagger's `basePath`) + the path
    name        the operationId, when there is one
    action      `x-handler` when the operation has it, else the operationId: the function that serves
                the route. bin/link_http.py looks it up by name among the backend's functions;
                `x-handler: "app/items.py:create_item"` also names the file, for a name used twice
    source      "openapi": only such rows are looked up by name (a Laravel `Closure` is no name)

JSON is read with the standard library. YAML needs PyYAML when it is installed for `python3`; without
it, the build says so and asks for the JSON form of the spec.
"""
from __future__ import annotations

import json
import sys
from urllib.parse import urlparse

VERBS = ("get", "put", "post", "delete", "patch", "head", "options")


class SpecError(ValueError):
    """The file is neither a route table nor an OpenAPI document that can be read."""


def is_spec(doc) -> bool:
    return isinstance(doc, dict) and ("openapi" in doc or "swagger" in doc) and isinstance(doc.get("paths"), dict)


def _base(doc: dict) -> str:
    if "swagger" in doc:
        return str(doc.get("basePath") or "").strip("/")
    servers = doc.get("servers") or []
    url = servers[0].get("url", "") if servers and isinstance(servers[0], dict) else ""
    return urlparse(str(url)).path.strip("/")


def routes(doc: dict) -> list[dict]:
    """The route rows of an OpenAPI document, in the shape of `php artisan route:list --json`."""
    base, rows = _base(doc), []
    for path, item in doc["paths"].items():
        if not isinstance(item, dict):
            continue
        uri = "/".join(p for p in (base, str(path).strip("/")) if p)
        for verb in VERBS:
            op = item.get(verb)
            if not isinstance(op, dict):
                continue
            op_id = str(op.get("operationId") or "")
            rows.append({"method": verb.upper(), "uri": uri, "name": op_id,
                         "action": str(op.get("x-handler") or op_id), "middleware": [], "source": "openapi"})
    return rows


def _parse(data: bytes, src: str):
    if src.lower().endswith((".yaml", ".yml")):
        try:
            import yaml  # noqa: PLC0415  (optional: only for a YAML spec)
        except ImportError as e:
            raise SpecError(f"{src}: a YAML spec needs PyYAML for python3; install it, or give the spec as JSON") from e
        try:
            return yaml.safe_load(data)
        except yaml.YAMLError as e:
            raise SpecError(f"{src}: not valid YAML ({str(e).splitlines()[0]})") from e
    try:
        return json.loads(data)
    except ValueError as e:
        raise SpecError(f"{src}: not valid JSON ({e})") from e


def route_table_bytes(data: bytes, src: str) -> bytes:
    """A route table as JSON bytes. A JSON list comes back unchanged (byte for byte); an OpenAPI
    document becomes its route rows; anything else raises SpecError."""
    if not src.lower().endswith((".yaml", ".yml")) and data.lstrip()[:1] != b"{":
        return data
    doc = _parse(data, src)
    if isinstance(doc, list):
        # a route table: JSON stays byte for byte; one written in YAML becomes JSON (bin/ki reads JSON)
        return json.dumps(doc, indent=1).encode() if src.lower().endswith((".yaml", ".yml")) else data
    if not is_spec(doc):
        raise SpecError(f"{src}: not an OpenAPI document (no `openapi`/`swagger` key with `paths`) "
                        "and not a route table (a JSON list)")
    return json.dumps(routes(doc), indent=1).encode()


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        with open(argv[0], "rb") as fh:
            out = route_table_bytes(fh.read(), argv[0])
    except (OSError, SpecError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    sys.stdout.write(out.decode("utf-8", errors="replace") + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
