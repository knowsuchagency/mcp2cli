"""Request bodies that are neither JSON nor a form, sent from stdin."""

import hashlib
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import CLI


@pytest.fixture
def endpoint():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            payload = json.dumps({
                "type": self.headers.get("Content-Type"),
                "length": self.headers.get("Content-Length"),
                "query": self.path.partition("?")[2],
                "sha256": hashlib.sha256(body).hexdigest(),
            }).encode()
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


def _spec(server_url, *media):
    return {
        "openapi": "3.0.4",
        "info": {"title": "Uploads", "version": "1"},
        "servers": [{"url": server_url}],
        "paths": {
            "/images": {
                "post": {
                    "operationId": "uploadImage",
                    "parameters": [{"name": "name", "in": "query", "schema": {"type": "string"}}],
                    "requestBody": {
                        "content": {name: {"schema": {"type": "string", "format": "binary"}} for name in media}
                    },
                    "responses": {"200": {"description": "Observed request"}},
                }
            }
        },
    }


def _run(tmp_path, spec, *argv, **stdin):
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    env = {**os.environ, "MCP2CLI_CACHE_DIR": str(tmp_path / "cache")}
    return subprocess.run(
        [*CLI, "--spec", str(spec_path), "--json", *argv],
        capture_output=True,
        timeout=15,
        env=env,
        **(stdin or {"stdin": subprocess.DEVNULL}),
    )


def _seen(result):
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# Not valid UTF-8, with both kinds of line ending.
IMAGE = b"\x89PNG\r\n\x1a\n\x00\xff\n"


@pytest.mark.parametrize(
    "media,sent",
    [
        (["image/png"], "image/png"),
        (["text/plain", "text/x-markdown"], "text/plain"),
        (["application/octet-stream"], "application/octet-stream"),
        # A range names no type.
        (["image/*"], "application/octet-stream"),
        (["*/*"], "application/octet-stream"),
        (["image/*", "image/webp"], "image/webp"),
    ],
)
def test_stdin_is_sent_as_it_is(tmp_path, endpoint, media, sent):
    result = _run(tmp_path, _spec(endpoint, *media), "upload-image", "--name", "fido", "--stdin", input=IMAGE)
    assert _seen(result) == {
        "type": sent,
        "length": str(len(IMAGE)),
        "query": "name=fido",
        "sha256": hashlib.sha256(IMAGE).hexdigest(),
    }


def test_a_file_can_be_larger_than_what_is_read_from_a_pipe(tmp_path, endpoint):
    image = tmp_path / "image.png"
    image.write_bytes(IMAGE * (3 << 20))
    with image.open("rb") as f:
        seen = _seen(_run(tmp_path, _spec(endpoint, "image/png"), "upload-image", "--stdin", stdin=f))
    assert seen["length"] == str(image.stat().st_size)
    assert seen["sha256"] == hashlib.sha256(image.read_bytes()).hexdigest()


def test_an_empty_file_is_an_empty_body(tmp_path, endpoint):
    empty = tmp_path / "empty"
    empty.touch()
    with empty.open("rb") as f:
        seen = _seen(_run(tmp_path, _spec(endpoint, "image/png"), "upload-image", "--stdin", stdin=f))
    assert (seen["type"], seen["length"]) == ("image/png", "0")


def test_content_type_can_be_chosen(tmp_path, endpoint):
    spec = _spec(endpoint, "image/*")
    result = _run(tmp_path, spec, "--auth-header", "Content-Type:image/webp", "upload-image", "--stdin", input=IMAGE)
    assert _seen(result)["type"] == "image/webp"


def test_help_names_the_type_and_json_is_refused(tmp_path):
    spec = _spec("http://unused", "image/png")
    result = _run(tmp_path, spec, "upload-image", "--help")
    assert b"--stdin" in result.stdout and b"(image/png)" in result.stdout
    assert b"--req-json" not in result.stdout
    result = _run(tmp_path, spec, "upload-image", "--req-json", "{}")
    assert result.returncode != 0
    assert b"unrecognized arguments: --req-json" in result.stderr


def test_json_and_form_bodies_come_first(tmp_path):
    spec = _spec("http://unused", "image/png", "application/json")
    result = _run(tmp_path, spec, "upload-image", "--help")
    assert b"--req-json JSON | --stdin" in result.stdout


def test_swagger_consumes(tmp_path, endpoint):
    spec = {
        "swagger": "2.0",
        "info": {"title": "Uploads", "version": "1"},
        "host": endpoint.removeprefix("http://"),
        "schemes": ["http"],
        "paths": {
            "/images": {
                "post": {
                    "operationId": "uploadImage",
                    "consumes": ["application/x-tar"],
                    "parameters": [{"name": "image", "in": "body", "schema": {"type": "string", "format": "binary"}}],
                    "responses": {"200": {"description": "Observed request"}},
                }
            }
        },
    }
    assert _seen(_run(tmp_path, spec, "upload-image", "--stdin", input=IMAGE))["type"] == "application/x-tar"
