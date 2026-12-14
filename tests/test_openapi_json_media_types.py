"""JSON request bodies declared under media types other than application/json."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


@pytest.fixture
def body_endpoint():
    class Handler(BaseHTTPRequestHandler):
        def _echo(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.dumps(
                {
                    "content_type": self.headers.get("Content-Type"),
                    "body": json.loads(self.rfile.read(length) or b"null"),
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_POST = do_PATCH = _echo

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


SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}}


def _run(tmp_path, server_url, content, *argv):
    spec = {
        "openapi": "3.0.4",
        "info": {"title": "Media types", "version": "1"},
        "servers": [{"url": server_url}],
        "paths": {
            "/notes/1": {
                "patch": {
                    "operationId": "updateNote",
                    "requestBody": {"content": content},
                    "responses": {"200": {"description": "Echoed request"}},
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


@pytest.mark.parametrize(
    "media_type",
    [
        "application/json",
        "application/json; charset=utf-8",
        "application/merge-patch+json",
        "application/vnd.api+json",
    ],
)
def test_json_media_types_get_flags_and_their_content_type(
    tmp_path, body_endpoint, media_type
):
    result = _run(
        tmp_path, body_endpoint, {media_type: {"schema": SCHEMA}},
        "update-note", "--text", "hi",
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["body"] == {"text": "hi"}
    assert data["content_type"] == media_type


def test_plain_application_json_is_preferred(tmp_path, body_endpoint):
    content = {
        "application/merge-patch+json": {"schema": {"type": "object", "properties": {"other": {"type": "string"}}}},
        "application/json": {"schema": SCHEMA},
    }
    result = _run(tmp_path, body_endpoint, content, "update-note", "--text", "hi")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data == {"content_type": "application/json", "body": {"text": "hi"}}


def test_non_json_media_type_is_not_treated_as_json(tmp_path, body_endpoint):
    result = _run(
        tmp_path, body_endpoint, {"application/jsonl": {"schema": SCHEMA}},
        "update-note", "--text", "hi",
    )
    assert result.returncode == 2
    assert "unrecognized arguments" in result.stderr
