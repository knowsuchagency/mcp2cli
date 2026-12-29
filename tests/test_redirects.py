"""A redirect is not followed, so its error says where it goes."""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import CLI


@pytest.fixture
def redirecting_server():
    class Handler(BaseHTTPRequestHandler):
        def _redirect(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(307)
            if self.path != "/nowhere":
                self.send_header("Location", self.path + "/?signature=s3cret")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = do_DELETE = _redirect

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


def _error(*args):
    result = subprocess.run([*CLI, *args], capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert result.stdout == ""
    return result.stderr


def _spec(tmp_path, server):
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": server}],
        "paths": {"/items": {"get": {"operationId": "listItems"}}, "/nowhere": {"get": {"operationId": "nowhere"}}},
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return str(path)


@pytest.mark.parametrize("source", ["mcp", "graphql", "spec", "operation"])
def test_error_names_the_target_of_a_redirect(tmp_path, redirecting_server, source):
    args, path = {
        "mcp": (["--mcp", redirecting_server + "/mcp", "--transport", "streamable", "--list"], "/mcp"),
        "graphql": (["--graphql", redirecting_server + "/graphql", "--list"], "/graphql"),
        "spec": (["--spec", redirecting_server + "/openapi.json", "--list"], "/openapi.json"),
        "operation": (["--spec", _spec(tmp_path, redirecting_server), "list-items"], "/items"),
    }[source]
    error = _error(*args)
    assert "HTTP 307" in error
    assert f" (redirects to {redirecting_server}{path}/)" in error
    assert "s3cret" not in error


def test_redirect_without_a_target(tmp_path, redirecting_server):
    error = _error("--spec", _spec(tmp_path, redirecting_server), "nowhere")
    assert "HTTP 307: " in error
    assert "redirects to" not in error
