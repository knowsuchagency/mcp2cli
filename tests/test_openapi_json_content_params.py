"""A parameter declared with JSON `content` is sent as one JSON document."""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest

from conftest import CLI


class _EchoHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        body = json.dumps(
            {
                "path": unquote(url.path),
                "query": parse_qsl(url.query),
                "header": self.headers.get("X-Options"),
                "any_header": self.headers.get("X-Any"),
                "cookie": unquote(self.headers.get("Cookie", "")),
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def echo_url():
    server = HTTPServer(("127.0.0.1", 0), _EchoHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def json_param(name, location, schema, media="application/json"):
    return {
        "name": name,
        "in": location,
        "required": location == "path",
        "content": {media: {"schema": schema}},
    }


@pytest.fixture
def run(tmp_path, echo_url):
    strings = {"type": "array", "items": {"type": "string"}}
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": echo_url}],
        "paths": {
            "/find": {
                "get": {
                    "operationId": "find",
                    "parameters": [
                        json_param("filter", "query", {"$ref": "#/components/schemas/Filter"}),
                        json_param("sort", "query", strings, "application/vnd.api+json"),
                        json_param("text", "query", {"type": "string"}),
                        json_param("any", "query", {}),
                        json_param("code", "query", {"enum": ["1", "2"]}),
                        json_param("X-Any", "header", {}),
                        json_param("X-Options", "header", {"type": "object"}),
                        json_param("prefs", "cookie", {"type": "object"}),
                        # Not JSON: the value is sent as written.
                        json_param("note", "query", {"type": "string"}, "text/plain"),
                    ],
                }
            },
            "/items/{key}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [json_param("key", "path", {"type": "object"})],
                }
            },
        },
        "components": {
            "schemas": {
                "Filter": {"type": "object", "properties": {"age": {"type": "object"}}}
            }
        },
    }
    source = tmp_path / "spec.json"
    source.write_text(json.dumps(spec))

    def call(*args):
        return subprocess.run(
            [*CLI, "--spec", str(source), *args],
            capture_output=True, text=True, encoding="utf-8", timeout=15,
        )

    return call


@pytest.mark.parametrize(
    "flag, value, sent",
    [
        ("filter", '{"age": {"gt": 3}, "name": "Zoë"}', '{"age":{"gt":3},"name":"Zoë"}'),
        ("sort", "-created,name", '["-created","name"]'),
        ("sort", '["name"]', '["name"]'),
        ("text", "a b", '"a b"'),
        ("any", '{"a": 1}', '{"a":1}'),
        ("any", "5", "5"),
        ("any", "red", '"red"'),
        ("code", "1", '"1"'),
        ("note", "a b", "a b"),
    ],
)
def test_query(run, flag, value, sent):
    r = run("find", f"--{flag}", value)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["query"] == [[flag, sent]]


def test_header_cookie_and_path(run):
    r = run("find", "--x-options", '{"deep": [1, 2]}', "--prefs", '{"lang": "en"}')
    assert r.returncode == 0, r.stderr
    echoed = json.loads(r.stdout)
    assert echoed["header"] == '{"deep":[1,2]}'
    assert echoed["cookie"] == 'prefs={"lang":"en"}'

    r = run("get-item", "--key", '{"id": 7}')
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["path"] == '/items/{"id":7}'


@pytest.mark.parametrize(
    "value, sent",
    [
        ('{"n": "Zo\u00eb \U0001f600"}', '{"n":"Zo\\u00eb \\ud83d\\ude00"}'),
        ('\n"a"\n', '"a"'),
    ],
)
def test_header_is_ascii_on_one_line(run, value, sent):
    r = run("find", "--x-any", value)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["any_header"] == sent


def test_malformed_object_is_rejected(run):
    r = run("find", "--filter", '{"age": ')
    assert r.returncode == 2
    assert "--filter: expected JSON object" in r.stderr


def test_help_shows_the_type(run):
    assert "(JSON array)" in run("find", "--help").stdout
