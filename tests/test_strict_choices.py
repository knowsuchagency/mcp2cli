"""--no-strict-choices sends values that are not among a flag's listed choices."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import CLI


@pytest.fixture
def api(tmp_path):
    """Serve an OpenAPI and a GraphQL endpoint, and capture what calls send."""
    requests = []
    color = {"kind": "ENUM", "name": "Color", "ofType": None}
    args = [
        {"name": "color", "type": color},
        {"name": "colors", "type": {"kind": "LIST", "name": None, "ofType": color}},
    ]
    schema = {
        "queryType": {"name": "Query"},
        "mutationType": None,
        "types": [
            {"kind": "OBJECT", "name": "Query", "fields": [{
                "name": "paint",
                "args": [{**a, "defaultValue": None} for a in args],
                "type": {"kind": "SCALAR", "name": "String", "ofType": None},
            }]},
            {"kind": "ENUM", "name": "Color", "enumValues": [{"name": "RED"}]},
        ],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if "__schema" in body.get("query", ""):
                return self.reply({"data": {"__schema": schema}})
            requests.append((self.path, body))
            self.reply({"data": {"paint": "ok"}})

        def reply(self, result):
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    def run(*argv):
        env = {**os.environ, "MCP2CLI_CONFIG_DIR": str(tmp_path / "config"),
               "MCP2CLI_CACHE_DIR": str(tmp_path / "cache")}
        return subprocess.run([*CLI, *argv], capture_output=True, text=True,
                              encoding="utf-8", timeout=30, env=env)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"

    size = {"type": "integer", "enum": [1, 2]}
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": url}],
        "paths": {"/items/{kind}": {"post": {
            "operationId": "addItem",
            "parameters": [
                {"name": "kind", "in": "path", "required": True,
                 "schema": {"type": "string", "enum": ["box"]}},
                {"name": "size", "in": "query", "schema": size},
                {"name": "tags", "in": "query",
                 "schema": {"type": "array", "items": {"type": "string", "enum": ["a"]}}},
            ],
            "requestBody": {"content": {"application/json": {"schema": {
                "type": "object",
                "properties": {"mode": {"enum": ["fast", 4]}},
            }}}},
        }}},
    }))
    try:
        yield run, requests, str(spec), f"{url}/graphql"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


OPENAPI_ARGS = ["add-item", "--kind", "bag", "--size", "3", "--tags", "a,z", "--mode", "slow"]


def test_openapi_values(api):
    run, requests, spec, _ = api
    refused = run("--spec", spec, *OPENAPI_ARGS)
    assert refused.returncode == 2
    assert "invalid choice" in refused.stderr
    assert not requests

    sent = run("--spec", spec, "--no-strict-choices", *OPENAPI_ARGS)
    assert sent.returncode == 0, sent.stderr
    assert requests == [("/items/bag?size=3&tags=a&tags=z", {"mode": "slow"})]

    # A listed value still has the type of its choice, and types are still checked.
    requests.clear()
    run("--spec", spec, "--no-strict-choices", "add-item", "--kind", "box", "--mode", "4")
    assert requests == [("/items/box", {"mode": 4})]
    wrong = run("--spec", spec, "--no-strict-choices", "add-item", "--kind", "box", "--size", "big")
    assert wrong.returncode == 2


def test_graphql_values(api):
    run, requests, _, url = api
    argv = ["paint", "--color", "BLUE", "--colors", "RED,GREEN"]
    assert run("--graphql", url, *argv).returncode != 0
    assert not requests

    sent = run("--graphql", url, "--no-strict-choices", *argv)
    assert sent.returncode == 0, sent.stderr
    assert requests[0][1]["variables"] == {"color": "BLUE", "colors": ["RED", "GREEN"]}


def test_mcp_values(tmp_path):
    server = tmp_path / "server.py"
    server.write_text('''
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m["method"] == "initialize":
        result = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "t", "version": "1"}}
    elif m["method"] == "tools/list":
        result = {"tools": [{"name": "paint", "inputSchema": {"type": "object",
                  "properties": {"color": {"type": "string", "enum": ["red"]}}}}]}
    elif m["method"] == "tools/call":
        result = {"content": [{"type": "text", "text": json.dumps(m["params"]["arguments"])}]}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "no"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": result}), flush=True)
''')
    env = {**os.environ, "MCP2CLI_CACHE_DIR": str(tmp_path / "cache")}

    def run(*flags):
        command = subprocess.list2cmdline([sys.executable, str(server)]) if os.name == "nt" \
            else f"{sys.executable} {server}"
        return subprocess.run(
            [*CLI, "--mcp-stdio", command, "--protocol", "legacy", *flags, "paint", "--color", "blue"],
            capture_output=True, text=True, encoding="utf-8", timeout=30, env=env)

    assert run().returncode != 0
    sent = run("--no-strict-choices")
    assert sent.returncode == 0, sent.stderr
    assert "blue" in sent.stdout


def test_baked_tool(api):
    run, requests, spec, _ = api
    argv = ["add-item", "--kind", "bag"]
    assert run("bake", "create", "shop", "--spec", spec, "--no-strict-choices").returncode == 0
    assert run("@shop", *argv).returncode == 0

    # One run can turn the check back on, and so can an update of the saved tool.
    assert run("@shop", "--no-strict-choices=false", *argv).returncode == 2
    assert run("bake", "update", "shop", "--no-strict-choices=false").returncode == 0
    assert run("@shop", *argv).returncode == 2
    assert run("@shop", "--no-strict-choices", *argv).returncode == 0
    assert run("bake", "update", "shop", "--no-strict-choices").returncode == 0
    assert run("@shop", *argv).returncode == 0
    assert [path for path, _ in requests] == ["/items/bag"] * 3
