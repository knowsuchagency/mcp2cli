"""A path or an operation can replace the document's list of servers."""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from conftest import CLI


class _PathEchoHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        body = json.dumps({"path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def echo_url():
    server = HTTPServer(("127.0.0.1", 0), _PathEchoHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def spec_path(tmp_path, echo_url):
    def servers(name):
        return [{"url": f"{echo_url}/{name}"}]

    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": servers("document"),
        "paths": {
            "/plain": {"get": {"operationId": "plain"}},
            "/files": {
                "servers": servers("path"),
                "get": {"operationId": "listFiles"},
            },
            "/upload": {
                "servers": servers("path"),
                "get": {
                    "operationId": "getUpload",
                    "servers": [
                        {
                            "url": f"{echo_url}/{{stage}}",
                            "variables": {"stage": {"default": "operation"}},
                        }
                    ],
                },
            },
            "/empty": {"get": {"operationId": "empty", "servers": []}},
        },
    }
    source = tmp_path / "spec.json"
    source.write_text(json.dumps(spec))
    return source


def requested_path(spec_path, *args):
    r = subprocess.run(
        [*CLI, "--spec", str(spec_path), *args],
        capture_output=True, text=True, timeout=15,
    )
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["path"]


@pytest.mark.parametrize(
    "command, path",
    [
        ("plain", "/document/plain"),
        ("list-files", "/path/files"),
        ("get-upload", "/operation/upload"),
        ("empty", "/document/empty"),
    ],
)
def test_closest_servers_win(spec_path, command, path):
    assert requested_path(spec_path, command) == path


def test_base_url_still_overrides_every_server(spec_path, echo_url):
    path = requested_path(spec_path, "--base-url", f"{echo_url}/mine", "get-upload")
    assert path == "/mine/upload"


def test_server_only_on_the_operation(tmp_path, spec_path):
    spec = json.loads(spec_path.read_text())
    del spec["servers"]
    source = tmp_path / "no-document-server.json"
    source.write_text(json.dumps(spec))
    assert requested_path(source, "get-upload") == "/operation/upload"
