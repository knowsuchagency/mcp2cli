"""Request bodies composed with allOf, or shaped without top-level properties."""

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import CLI


@pytest.fixture
def body_endpoint():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"null")
            payload = json.dumps({"body": body, "type": self.headers.get("Content-Type")}).encode()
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


def _spec(server_url, body_schema):
    return {
        "openapi": "3.0.4",
        "info": {"title": "Bodies", "version": "1"},
        "servers": [{"url": server_url}],
        "paths": {
            "/pets": {
                "post": {
                    "operationId": "createPet",
                    "requestBody": {
                        "content": {"application/json": {"schema": body_schema}}
                    },
                    "responses": {"200": {"description": "Echoed body"}},
                }
            }
        },
        "components": {
            "schemas": {
                "Base": {
                    "type": "object",
                    "required": ["tag"],
                    "properties": {"tag": {"type": "string"}},
                },
            }
        },
    }


ALL_OF_BODY = {
    "allOf": [
        {"$ref": "#/components/schemas/Base"},
        {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string"},
                "age": {"type": "integer"},
            },
        },
    ]
}


def _run(tmp_path, spec, *argv, stdin=None):
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    env = {**os.environ, "MCP2CLI_CACHE_DIR": str(tmp_path / "cache")}
    return subprocess.run(
        [*CLI, "--spec", str(spec_path), "--json", *argv],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        env=env,
    )


def _params(tmp_path, spec):
    result = _run(tmp_path, spec, "--list")
    assert result.returncode == 0, result.stderr
    [cmd] = json.loads(result.stdout)
    return {p["name"]: p for p in cmd["parameters"]}


def test_all_of_branches_become_flags(tmp_path):
    params = _params(tmp_path, _spec("http://unused", ALL_OF_BODY))
    assert set(params) == {"tag", "name", "age"}
    assert params["tag"]["required"] and params["name"]["required"]
    assert not params["age"]["required"]
    assert params["age"]["type"] == "int"


def test_all_of_body_sent_from_flags(tmp_path, body_endpoint):
    result = _run(
        tmp_path,
        _spec(body_endpoint, ALL_OF_BODY),
        "create-pet", "--name", "rex", "--tag", "dog", "--age", "3",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == {"tag": "dog", "name": "rex", "age": 3}


def test_all_of_body_sent_from_stdin(tmp_path, body_endpoint):
    result = _run(
        tmp_path,
        _spec(body_endpoint, ALL_OF_BODY),
        "create-pet", "--stdin",
        stdin='{"name": "rex", "tag": "dog"}',
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == {"name": "rex", "tag": "dog"}


@pytest.mark.parametrize(
    "body_schema,payload",
    [
        (
            {
                "oneOf": [
                    {"type": "object", "properties": {"cat": {"type": "string"}}},
                    {"type": "object", "properties": {"dog": {"type": "string"}}},
                ]
            },
            {"dog": "rex"},
        ),
        ({"type": "array", "items": {"type": "string"}}, ["rex", "tom"]),
    ],
)
def test_body_without_properties_still_accepts_json(
    tmp_path, body_endpoint, body_schema, payload
):
    result = _run(
        tmp_path,
        _spec(body_endpoint, body_schema),
        "create-pet", "--req-json", json.dumps(payload),
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == payload


PET = {"type": "object", "properties": {"name": {"type": "string"}}}
FILE = {"type": "string", "format": "binary"}


@pytest.mark.parametrize(
    "content,sent_as,has_flags",
    [
        ({"*/*": {"schema": PET}}, "application/json", True),
        ({"application/*": {"schema": PET}}, "application/json", True),
        (
            {"*/*": {"schema": PET}, "application/merge-patch+json": {"schema": PET}},
            "application/merge-patch+json",
            True,
        ),
        ({"application/json": {}}, "application/json", False),
        ({"application/json": {"schema": {}}}, "application/json", False),
        ({"application/json": {}, "text/json": {}, "*/*": {"schema": PET}}, "application/json", True),
    ],
)
def test_media_types_that_take_json(tmp_path, body_endpoint, content, sent_as, has_flags):
    spec = _spec(body_endpoint, {})
    spec["paths"]["/pets"]["post"]["requestBody"]["content"] = content
    assert set(_params(tmp_path, spec)) == ({"name"} if has_flags else set())
    result = _run(tmp_path, spec, "create-pet", "--req-json", '{"name": "rex"}')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"body": {"name": "rex"}, "type": sent_as}


@pytest.mark.parametrize("content", [
    {"*/*": {"schema": FILE}},
    {"application/xml": {"schema": PET}},
])
def test_media_types_that_take_no_json(tmp_path, content):
    spec = _spec("http://unused", {})
    spec["paths"]["/pets"]["post"]["requestBody"]["content"] = content
    result = _run(tmp_path, spec, "create-pet", "--req-json", "{}")
    assert result.returncode == 2
    assert "unrecognized arguments: --req-json" in result.stderr


def test_all_of_property_keeps_its_type(tmp_path, body_endpoint):
    body = {
        "type": "object",
        "properties": {
            "owner": {
                "description": "Who owns it",
                "allOf": [{"$ref": "#/components/schemas/Base"}],
            }
        },
    }
    spec = _spec(body_endpoint, body)
    [owner] = _params(tmp_path, spec).values()
    assert owner["description"] == "Who owns it (JSON object)"
    result = _run(tmp_path, spec, "create-pet", "--owner", '{"tag":"dog"}')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == {"owner": {"tag": "dog"}}


def test_all_of_array_items_keep_their_type(tmp_path, body_endpoint):
    body = {
        "type": "object",
        "properties": {
            "ids": {"type": "array", "items": {"allOf": [{"type": "integer"}]}},
            "flags": {
                "type": "array",
                "items": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
            },
        },
    }
    spec = _spec(body_endpoint, body)
    result = _run(tmp_path, spec, "create-pet", "--ids", "1,2", "--flags", "true,false")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == {"ids": [1, 2], "flags": [True, False]}


def _multipart_spec(body_schema):
    spec = _spec("http://unused", {})
    content = spec["paths"]["/pets"]["post"]["requestBody"]["content"]
    content.clear()
    content["multipart/form-data"] = {"schema": body_schema}
    spec["components"]["schemas"]["Upload"] = {
        "type": "object",
        "required": ["file"],
        "properties": {"file": {"type": "string", "format": "binary"}},
    }
    return spec


def test_all_of_multipart_body_gets_file_flags(tmp_path):
    body = {
        "allOf": [
            {"$ref": "#/components/schemas/Upload"},
            {"type": "object", "properties": {"caption": {"type": "string"}}},
        ]
    }
    params = _params(tmp_path, _multipart_spec(body))
    assert set(params) == {"file", "caption"}
    assert params["file"]["location"] == "file"
    assert params["file"]["required"]
    assert params["caption"]["location"] == "body"


def test_get_body_gets_no_whole_body_input(tmp_path):
    spec = _spec("http://unused", {"type": "array", "items": {"type": "string"}})
    operation = spec["paths"]["/pets"].pop("post")
    spec["paths"]["/pets"]["get"] = operation
    result = _run(tmp_path, spec, "create-pet", "--help")
    assert result.returncode == 0, result.stderr
    assert "create-pet" in result.stdout
    assert "--req-json" not in result.stdout
    assert "--stdin" not in result.stdout
