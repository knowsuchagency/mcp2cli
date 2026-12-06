"""Cookie and header parameters must reach the server, serialized per OpenAPI."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


@pytest.fixture
def header_endpoint():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = json.dumps(
                {k.lower(): v for k, v in self.headers.items()}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


PARAMETERS = [
    {"name": "session_id", "in": "cookie", "required": True, "schema": {"type": "string"}},
    {"name": "theme", "in": "cookie", "schema": {"type": "string"}},
    {"name": "X-Dry-Run", "in": "header", "schema": {"type": "boolean"}},
    {
        "name": "X-Tags",
        "in": "header",
        "schema": {"type": "array", "items": {"type": "string"}},
    },
    {"name": "X-Color", "in": "header", "schema": {"type": "object"}},
    {
        "name": "X-Color-Exploded",
        "in": "header",
        "explode": True,
        "schema": {"type": "object"},
    },
    {
        "name": "ids",
        "in": "cookie",
        "schema": {"type": "array", "items": {"type": "integer"}},
    },
    {
        "name": "joined_ids",
        "in": "cookie",
        "explode": False,
        "schema": {"type": "array", "items": {"type": "integer"}},
    },
    {"name": "prefs", "in": "cookie", "schema": {"type": "object"}},
    {
        "name": "color",
        "in": "cookie",
        "explode": False,
        "schema": {"type": "object"},
    },
]


def _run(tmp_path, server_url, *argv):
    spec = {
        "openapi": "3.0.4",
        "info": {"title": "Cookies", "version": "1"},
        "servers": [{"url": server_url}],
        "paths": {
            "/me": {
                "get": {
                    "operationId": "getMe",
                    "parameters": PARAMETERS,
                    "responses": {"200": {"description": "Echoed headers"}},
                }
            }
        },
    }
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    env = {**os.environ, "MCP2CLI_CACHE_DIR": str(tmp_path / "cache")}
    return subprocess.run(
        [sys.executable, "-m", "mcp2cli", "--spec", str(spec_path), "--json", *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        env=env,
    )


def test_cookie_params_are_sent(tmp_path, header_endpoint):
    result = _run(
        tmp_path, header_endpoint,
        "get-me", "--session-id", "abc=", "--theme", "dark mode",
    )
    assert result.returncode == 0, result.stderr
    headers = json.loads(result.stdout)
    assert headers["cookie"] == "session_id=abc=; theme=dark%20mode"


def test_cookie_params_extend_an_auth_header_cookie(tmp_path, header_endpoint):
    result = _run(
        tmp_path, header_endpoint,
        "--auth-header", "Cookie:csrf=t0k",
        "get-me", "--session-id", "abc",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["cookie"] == "csrf=t0k; session_id=abc"


def test_header_values_use_openapi_simple_style(tmp_path, header_endpoint):
    result = _run(
        tmp_path, header_endpoint,
        "get-me", "--session-id", "abc", "--x-dry-run", "--x-tags", '["a","b"]',
    )
    assert result.returncode == 0, result.stderr
    headers = json.loads(result.stdout)
    assert headers["x-dry-run"] == "true"
    assert headers["x-tags"] == "a,b"


def test_object_headers_use_simple_style(tmp_path, header_endpoint):
    color = '{"R":100,"G":200}'
    result = _run(
        tmp_path, header_endpoint,
        "get-me", "--session-id", "abc",
        "--x-color", color, "--x-color-exploded", color,
    )
    assert result.returncode == 0, result.stderr
    headers = json.loads(result.stdout)
    assert headers["x-color"] == "R,100,G,200"
    assert headers["x-color-exploded"] == "R=100,G=200"


def test_array_and_object_cookies_follow_explode(tmp_path, header_endpoint):
    result = _run(
        tmp_path, header_endpoint,
        "get-me", "--session-id", "abc",
        "--ids", "[3,4]", "--joined-ids", "[3,4,5]",
        "--prefs", '{"lang":"en","dark":true}', "--color", '{"R":100,"G":200}',
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["cookie"] == (
        "session_id=abc; ids=3; ids=4; joined_ids=3%2C4%2C5; "
        "lang=en; dark=true; color=R%2C100%2CG%2C200"
    )
