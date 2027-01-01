"""OpenAPI spec loading, command discovery, and execution against local HTTP servers."""

import json
import subprocess
import threading
from email import message_from_bytes
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

import pytest
from conftest import CLI


def _cli(spec, *args):
    return subprocess.run(
        [*CLI, "--spec", str(spec), *args],
        capture_output=True, text=True, encoding="utf-8", timeout=15,
    )


def _source(tmp_path, spec):
    source = tmp_path / "spec.json"
    source.write_text(json.dumps(spec))
    return source


def _commands(source, *args):
    result = _cli(source, "--list", "--json", *args)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


class TestLoadSpec:
    @pytest.mark.parametrize("fixture", ["petstore_spec_file", "petstore_yaml_file"])
    def test_load_file(self, fixture, request):
        commands = _commands(request.getfixturevalue(fixture))
        assert ("list-pets", "GET", "/pets") in {
            (cmd["name"], cmd["method"], cmd["path"]) for cmd in commands
        }

    def test_ref_resolution_from_file(self, tmp_path, petstore_spec_with_refs):
        [cmd] = _commands(_source(tmp_path, petstore_spec_with_refs))
        [param] = cmd["parameters"]
        assert param["name"] == "limit"
        assert param["type"] == "int"
        assert param["location"] == "query"
        assert param["description"] == "Max items to return"

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
    @pytest.mark.parametrize("file_format", ["json", "yaml"])
    def test_non_ascii_utf8_file_is_read_as_utf8(self, tmp_path, encoding, file_format):
        expected = {
            "openapi": "3.0.0",
            "info": {"title": "测试 — café", "version": "1"},
            "paths": {"/unicode": {"get": {"summary": "测试 — café"}}},
        }
        if file_format == "json":
            raw = json.dumps(expected, ensure_ascii=False)
        else:
            import yaml

            raw = yaml.safe_dump(expected, allow_unicode=True)
        p = tmp_path / f"unicode.{file_format}"
        p.write_text(raw, encoding=encoding)
        [cmd] = _commands(p)
        assert cmd["description"] == "测试 — café"

    def test_invalid_utf8_reports_clear_error(self, tmp_path):
        p = tmp_path / "invalid.json"
        p.write_bytes(b'{"paths": {}, "title": "\xff"}')
        result = _cli(p, "--list")
        assert result.returncode == 1
        assert "not valid UTF-8" in result.stderr


def test_percent_signs_in_help_text(tmp_path):
    operation = {
        "operationId": "listSchedule",
        "summary": "显示 80% 容量",
        "parameters": [{
            "name": "workload", "in": "query", "schema": {"type": "integer"},
            "description": "超过 90% 时告警",
        }],
    }
    spec = {"openapi": "3.0.0", "paths": {"/schedule": {"get": operation}}}
    result = _cli(_source(tmp_path, spec), "--base-url", "http://unused", "list-schedule", "--help")
    assert result.returncode == 0, result.stderr
    assert "显示 80% 容量" in result.stdout
    assert "超过 90% 时告警" in result.stdout


class TestExecuteOpenAPI:
    """Integration tests against the local petstore HTTP server."""

    def _run(self, petstore_server, *args) -> subprocess.CompletedProcess:
        cmd = [
            *CLI,
            "--spec",
            f"{petstore_server}/openapi.json",
            "--base-url",
            f"{petstore_server}/api/v1",
            *args,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=15)

    def test_list_commands(self, petstore_server):
        r = self._run(petstore_server, "--list")
        assert r.returncode == 0
        assert "list-pets" in r.stdout
        assert "create-pet" in r.stdout

    def test_list_pets(self, petstore_server):
        r = self._run(petstore_server, "--pretty", "list-pets")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, list)
        assert len(data) >= 1

    def test_list_pets_with_limit(self, petstore_server):
        r = self._run(petstore_server, "list-pets", "--limit", "1")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert len(data) == 1

    def test_head_limits_list_output(self, petstore_server):
        full = json.loads(self._run(petstore_server, "list-pets").stdout)
        assert len(full) > 1
        r = self._run(petstore_server, "--head", "1", "list-pets")
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout) == full[:1]

    def test_list_pets_by_status(self, petstore_server):
        r = self._run(petstore_server, "list-pets", "--status", "sold")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert all(p["status"] == "sold" for p in data)

    def test_get_pet(self, petstore_server):
        r = self._run(petstore_server, "get-pet", "--pet-id", "1")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["name"] == "Fido"

    def test_get_pet_not_found(self, petstore_server):
        r = self._run(petstore_server, "get-pet", "--pet-id", "999")
        assert r.returncode != 0

    def test_create_pet(self, petstore_server):
        r = self._run(petstore_server, "create-pet", "--name", "Buddy", "--tag", "dog")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["name"] == "Buddy"
        assert "id" in data

    def test_create_pet_stdin(self, petstore_server):
        cmd = [
            *CLI,
            "--spec",
            f"{petstore_server}/openapi.json",
            "--base-url",
            f"{petstore_server}/api/v1",
            "create-pet",
            "--stdin",
        ]
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True, encoding="utf-8",
            input='{"name": "Snowball", "tag": "rabbit"}',
            timeout=15,
        )
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["name"] == "Snowball"

    def test_create_pet_stdin_merges_body_flags(self, petstore_server):
        cmd = [
            *CLI,
            "--spec",
            f"{petstore_server}/openapi.json",
            "--base-url",
            f"{petstore_server}/api/v1",
            "create-pet",
            "--tag",
            "rabbit",
            "--stdin",
        ]
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True, encoding="utf-8",
            input='{"name": "Snowball"}',
            timeout=15,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["name"] == "Snowball"
        assert data["tag"] == "rabbit"

    def test_create_pet_stdin_invalid_json(self, petstore_server):
        cmd = [
            *CLI,
            "--spec",
            f"{petstore_server}/openapi.json",
            "--base-url",
            f"{petstore_server}/api/v1",
            "create-pet",
            "--stdin",
        ]
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True, encoding="utf-8",
            input='{"name": "Snowball",',
            timeout=15,
        )
        assert r.returncode != 0
        assert "invalid JSON" in r.stderr

    def test_update_pet(self, petstore_server):
        r = self._run(
            petstore_server, "update-pet", "--pet-id", "1", "--name", "FidoUpdated"
        )
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["name"] == "FidoUpdated"

    def test_delete_pet(self, petstore_server):
        # Create one first so we don't affect other tests
        r = self._run(petstore_server, "create-pet", "--name", "ToDelete")
        data = json.loads(r.stdout)
        pid = data["id"]
        r = self._run(petstore_server, "delete-pet", "--pet-id", str(pid))
        assert r.returncode == 0

    def test_raw_output(self, petstore_server):
        r = self._run(petstore_server, "--raw", "list-pets")
        assert r.returncode == 0
        # Raw should still be valid JSON from our server
        json.loads(r.stdout)

    def test_version(self, petstore_server):
        r = subprocess.run(
            [*CLI, "--version"],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=10,
        )
        assert r.returncode == 0
        assert "mcp2cli" in r.stdout

    def test_no_mode_shows_help(self):
        r = subprocess.run(
            [*CLI],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=10,
        )
        assert r.returncode != 0
        assert "--spec" in r.stdout or "--spec" in r.stderr

    def test_mutual_exclusion(self, petstore_server):
        r = subprocess.run(
            [*CLI, "--spec", "x", "--mcp", "y", "--list"],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=10,
        )
        assert r.returncode != 0
        assert "mutually exclusive" in r.stderr


# ---------------------------------------------------------------------------
# Multipart / file upload tests
# ---------------------------------------------------------------------------

def _multipart_spec(*, include_json=False):
    """Build a minimal OpenAPI spec with a multipart upload endpoint."""
    content = {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["file"],
                "properties": {
                    "file": {
                        "type": "string",
                        "format": "binary",
                        "description": "The image to upload",
                    },
                    "caption": {
                        "type": "string",
                        "description": "Image caption",
                    },
                },
            }
        }
    }
    if include_json:
        content["application/json"] = {
            "schema": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Image URL"},
                },
            }
        }
    return {
        "openapi": "3.0.0",
        "info": {"title": "test", "version": "1"},
        "paths": {
            "/upload": {
                "post": {
                    "operationId": "uploadImage",
                    "summary": "Upload an image",
                    "requestBody": {"content": content},
                }
            }
        },
    }


def _multipart_no_binary_spec():
    """Multipart spec with no binary fields (pure form-data)."""
    return {
        "openapi": "3.0.0",
        "info": {"title": "test", "version": "1"},
        "paths": {
            "/submit": {
                "post": {
                    "operationId": "submitForm",
                    "summary": "Submit a form",
                    "requestBody": {
                        "content": {
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "age": {"type": "integer"},
                                    },
                                }
                            }
                        }
                    },
                }
            }
        },
    }


@pytest.fixture(scope="module")
def echo_server():
    class Echo(BaseHTTPRequestHandler):
        def _echo(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            payload = json.dumps({
                "type": self.headers.get("Content-Type"), "body": body.decode("latin-1"),
                "path": self.path, "method": self.command, "trace": self.headers.get("X-Trace"),
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = _echo

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Echo) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def send(tmp_path, echo_server):
    def run(spec, *args):
        result = _cli(_source(tmp_path, spec), "--base-url", echo_server, "--json", *args)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    return run


@pytest.mark.parametrize("include_json", [True, False])
def test_binary_upload_prefers_multipart(tmp_path, send, include_json):
    spec = _multipart_spec(include_json=include_json)
    [cmd] = _commands(_source(tmp_path, spec))
    params = {p["name"]: p for p in cmd["parameters"]}
    assert set(params) == {"file", "caption"}
    assert params["file"]["location"] == "file"
    assert params["file"]["type"] == "str"
    assert "(file path)" in params["file"]["description"]
    assert params["caption"]["location"] == "body"

    upload = tmp_path / "photo.png"
    upload.write_bytes(b"\x89PNG\r\n")
    data = send(spec, "upload-image", "--file", str(upload), "--caption", "my photo")
    assert data["type"].startswith("multipart/form-data; boundary=")
    body = data["body"].encode("latin-1")
    assert b'name="file"; filename="photo.png"' in body
    assert b"Content-Type: image/png" in body
    assert b"\r\n\r\n\x89PNG\r\n\r\n" in body
    assert b'name="caption"\r\n\r\nmy photo\r\n' in body


@pytest.mark.parametrize("body", [b"PK\x03\x04\x00\xff\r\n\x1a", b"id,name\n1,Rex\n", b""])
def test_raw_keeps_response_bytes(tmp_path, body):
    (tmp_path / "export").write_bytes(body)
    spec = {"openapi": "3.0.3", "paths": {"/export": {"get": {"operationId": "export"}}}}
    source = _source(tmp_path, spec)
    handler = partial(SimpleHTTPRequestHandler, directory=tmp_path)
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        result = subprocess.run(
            [*CLI, "--spec", str(source), "--base-url", f"http://127.0.0.1:{server.server_port}",
             "--raw", "export"],
            capture_output=True, timeout=15,
        )
    assert result.returncode == 0, result.stderr
    assert result.stdout == body


def test_missing_upload_file(tmp_path, echo_server):
    missing = tmp_path / "missing.png"
    result = _cli(_source(tmp_path, _multipart_spec()), "--base-url", echo_server,
                  "upload-image", "--file", str(missing))
    assert result.returncode == 1
    assert str(missing) in result.stderr


def test_multipart_without_binary_prefers_json_if_available(send):
    spec = _multipart_no_binary_spec()
    args = ("submit-form", "--name", "rex", "--age", "3")
    data = send(spec, *args)
    assert data["type"].startswith("multipart/form-data; boundary=")
    assert 'name="name"\r\n\r\nrex\r\n' in data["body"]
    assert 'name="age"\r\n\r\n3\r\n' in data["body"]
    assert "filename=" not in data["body"]

    content = spec["paths"]["/submit"]["post"]["requestBody"]["content"]
    content["application/json"] = content["multipart/form-data"]
    data = send(spec, *args)
    assert data["type"] == "application/json"
    assert json.loads(data["body"]) == {"name": "rex", "age": 3}


def test_multipart_without_optional_file(send):
    spec = _multipart_spec()
    content = spec["paths"]["/upload"]["post"]["requestBody"]["content"]
    schema = content["multipart/form-data"]["schema"]
    schema["required"] = ["caption"]
    schema["properties"]["tags"] = {"type": "array", "items": {"type": "string"}}
    data = send(spec, "upload-image", "--caption", "Demo\r\nphoto", "--tags", '["one", ""]')
    assert data["type"].startswith("multipart/form-data; boundary=")
    body = data["body"]
    assert "filename=" not in body
    assert 'name="caption"\r\n\r\nDemo\r\nphoto\r\n' in body
    assert body.count('name="tags"') == 2
    assert 'name="tags"\r\n\r\none\r\n' in body
    assert 'name="tags"\r\n\r\n\r\n' in body


def test_multipart_field_content_types(tmp_path, send):
    spec = _multipart_spec()
    media = spec["paths"]["/upload"]["post"]["requestBody"]["content"]["multipart/form-data"]
    media["schema"]["properties"].update({
        "metadata": {"type": "object", "properties": {"title": {"type": "string"}}},
        "notes": {"type": "array", "items": {"type": "object"}},
        "patch": {"type": "object"},
        "rows": {"type": "string"},
        "logo": {"type": "string"},
    })
    media["encoding"] = {
        "patch": {"contentType": "application/merge-patch+json"},
        "rows": {"contentType": "text/csv"},
        "logo": {"contentType": "image/png, image/svg+xml"},
    }
    upload = tmp_path / "a.txt"
    upload.write_text("hi")
    data = send(spec, "upload-image", "--file", str(upload), "--caption", "Demo", "--metadata", '{"title":"Q1"}',
                "--notes", '[{"n":1},{"n":2}]', "--patch", '{"a":null}', "--rows", "1,2", "--logo", "<svg/>")
    message = message_from_bytes(f"Content-Type: {data['type']}\r\n\r\n{data['body']}".encode())
    parts = [(p.get_param("name", header="content-disposition"), p["Content-Type"], p.get_payload())
             for p in message.get_payload()]
    assert parts == [
        ("caption", None, "Demo"),
        ("metadata", "application/json", '{"title":"Q1"}'),
        ("notes", "application/json", '{"n":1}'),
        ("notes", "application/json", '{"n":2}'),
        ("patch", "application/merge-patch+json", '{"a":null}'),
        ("rows", "text/csv", "1,2"),
        ("logo", None, "<svg/>"),
        ("file", "text/plain", "hi"),
    ]


def _path_level_param_spec():
    """A path item that declares its parameters once, for every operation."""
    return {
        "openapi": "3.0.0",
        "paths": {
            "/users/{userId}": {
                "parameters": [
                    {
                        "name": "userId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    },
                    {
                        "name": "verbose",
                        "in": "query",
                        "schema": {"type": "string"},
                    },
                ],
                "get": {"operationId": "getUser", "responses": {}},
                "delete": {"operationId": "deleteUser", "responses": {}},
            }
        },
    }


def _mixed_location_spec(method="post"):
    """An operation carrying query, header, path and body parameters at once."""
    return {
        "openapi": "3.0.0",
        "paths": {
            "/tenants/{tenantId}/items": {
                method: {
                    "operationId": "createItem",
                    "parameters": [
                        {"name": "tenantId", "in": "path", "required": True,
                         "schema": {"type": "string"}},
                        {"name": "dryRun", "in": "query",
                         "schema": {"type": "string"}},
                        {"name": "region", "in": "query",
                         "schema": {"type": "string"}},
                        {"name": "X-Trace", "in": "header",
                         "schema": {"type": "string"}},
                    ],
                    "requestBody": {"content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["name"],
                        "properties": {
                            "name": {"type": "string"},
                            "qty": {"type": "integer"},
                        },
                    }}}},
                    "responses": {},
                }
            }
        },
    }


@pytest.mark.parametrize("command,method", [("get-user", "GET"), ("delete-user", "DELETE")])
def test_path_parameters_inherited_by_every_operation(send, command, method):
    data = send(_path_level_param_spec(), command, "--user-id", "u-42", "--verbose", "yes")
    assert data["method"] == method
    assert data["path"] == "/users/u-42?verbose=yes"


def test_operation_override_keeps_other_inherited_parameters(tmp_path):
    spec = _path_level_param_spec()
    spec["paths"]["/users/{userId}"]["get"]["parameters"] = [
        {"name": "userId", "in": "path", "required": True, "schema": {"type": "integer"}}
    ]
    params = {
        cmd["name"]: {p["name"]: (p["type"], p["location"]) for p in cmd["parameters"]}
        for cmd in _commands(_source(tmp_path, spec))
    }
    assert params == {
        "get-user": {"user-id": ("int", "path"), "verbose": ("str", "query")},
        "delete-user": {"user-id": ("str", "path"), "verbose": ("str", "query")},
    }


def test_malformed_parameter_entries_are_skipped(tmp_path):
    spec = {
        "openapi": "3.0.0",
        "paths": {"/x": {
            "parameters": ["not-a-dict", {"no_name": True}],
            "get": {"operationId": "getX", "responses": {}},
        }},
    }
    [cmd] = _commands(_source(tmp_path, spec))
    assert cmd["parameters"] == []


def _collision_spec(*entries):
    """Build a spec from (path, method, operationId) triples."""
    paths: dict = {}
    for path, method, op_id in entries:
        op: dict = {"responses": {}}
        if op_id is not None:
            op["operationId"] = op_id
        paths.setdefault(path, {})[method] = op
    return {"openapi": "3.0.0", "paths": paths}


@pytest.mark.parametrize(
    "entries,names",
    [
        (
            [("/a", "post", "doThing"), ("/b", "post", "doThing"), ("/c", "post", "doThing")],
            ["do-thing", "do-thing-post", "do-thing-post-2"],
        ),
        (
            [("/a", "get", "doThing"), ("/b", "post", "doThing")],
            ["do-thing", "do-thing-post"],
        ),
        (
            [("/a", "post", "doThing"), ("/b", "post", "doThing"), ("/c", "post", "doThingPost")],
            ["do-thing", "do-thing-post-2", "do-thing-post"],
        ),
        (
            [("/items", "get", None), ("/items", "post", None)],
            ["get-items", "post-items"],
        ),
        (
            [("/a", "get", "listThings"), ("/b", "post", "createThing")],
            ["list-things", "create-thing"],
        ),
        (
            [
                ("/pets", "get", "listPets"), ("/pets", "post", "list-pets"),
                ("/pets/all", "get", "list_pets"), ("/pets/legacy", "get", "ListPets"),
            ],
            ["list-pets", "list-pets-post", "list-pets-get", "list-pets-get-2"],
        ),
    ],
)
def test_command_names_remain_unique_and_addressable(tmp_path, send, entries, names):
    spec = _collision_spec(*entries)
    assert [cmd["name"] for cmd in _commands(_source(tmp_path, spec))] == names
    for name, (path, method, _) in zip(names, entries, strict=True):
        data = send(spec, name)
        assert (data["method"], data["path"]) == (method.upper(), path)


@pytest.mark.parametrize("entries,name,path", [
    ([("/a", "get", "listThings"), ("/b", "get", "getThing")], "getThing", "/b"),
    ([("/a", "get", "getThing"), ("/b", "get", "get_thing")], "get_thing", "/b"),
    # The alias of getThing is get-thing, which wins over the operation with that ID.
    ([("/a", "get", "getThing"), ("/b", "get", "get-thing")], "get-thing", "/a"),
    ([("/a", "get", "getThing"), ("/b", "get", "get-thing")], "getThing", "/a"),
])
def test_operation_ids_work_after_aliases(send, entries, name, path):
    assert send(_collision_spec(*entries), name)["path"] == path


@pytest.mark.parametrize("entries,name,message", [
    ([("/a", "get", "doThing"), ("/b", "post", "doThing")], "doThing",
     'ambiguous name: "doThing"; use --list'),
    # An operation without an ID has no other name.
    ([("/a", "delete", None)], "", "invalid choice: ''"),
])
def test_names_that_select_no_operation(tmp_path, echo_server, entries, name, message):
    source = _source(tmp_path, _collision_spec(*entries))
    result = _cli(source, "--base-url", echo_server, name)
    assert result.returncode == 2, result.stdout
    assert message in result.stderr


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_transport_fields_stay_out_of_json_body(send, method):
    data = send(
        _mixed_location_spec(method), "create-item", "--tenant-id", "acme",
        "--region", "eu", "--dry-run", "yes", "--x-trace", "abc123",
        "--name", "widget", "--qty", "3",
    )
    assert data["method"] == method.upper()
    assert data["path"] == "/tenants/acme/items?dryRun=yes&region=eu"
    assert data["trace"] == "abc123"
    assert json.loads(data["body"]) == {"name": "widget", "qty": 3}


@pytest.mark.parametrize("method", ["get", "post"])
def test_transport_fields_alone_do_not_create_a_body(send, method):
    spec = _mixed_location_spec(method)
    op = spec["paths"]["/tenants/{tenantId}/items"][method]
    del op["requestBody"]["content"]["application/json"]["schema"]["required"]
    data = send(spec, "create-item", "--tenant-id", "acme", "--region", "eu", "--x-trace", "abc123")
    assert data["body"] == ""
    assert data["path"] == "/tenants/acme/items?region=eu"
    assert data["trace"] == "abc123"


@pytest.mark.parametrize("method", ["get", "post", "delete"])
@pytest.mark.parametrize("has_request_body", [False, True])
def test_request_without_a_body_has_no_content_type(send, method, has_request_body):
    spec = _collision_spec(("/items/1", method, "touchItem"))
    if has_request_body:
        spec["paths"]["/items/1"][method]["requestBody"] = {"content": {"application/json": {
            "schema": {"type": "object", "properties": {"note": {"type": "string"}}},
        }}}
    data = send(spec, "touch-item")
    assert (data["method"], data["body"], data["type"]) == (method.upper(), "", None)


# ---------------------------------------------------------------------------
# Wire-level checks against a server with a strict body schema
# ---------------------------------------------------------------------------

_STRICT_SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "Strict", "version": "1.0.0"},
    "paths": {
        "/tenants/{tenantId}/items": {
            "post": {
                "operationId": "createItem",
                "parameters": [
                    {"name": "tenantId", "in": "path", "required": True,
                     "schema": {"type": "string"}},
                    {"name": "region", "in": "query", "schema": {"type": "string"}},
                    {"name": "archived", "in": "query",
                     "schema": {"type": "boolean", "default": True}},
                    {"name": "X-Trace", "in": "header", "schema": {"type": "string"}},
                ],
                "requestBody": {"content": {"application/json": {"schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["name"],
                    "properties": {
                        "name": {"type": "string"},
                        "qty": {"type": "integer"},
                    },
                }}}},
                "responses": {},
            },
        }
    },
}


class _StrictItemsHandler(BaseHTTPRequestHandler):
    """Echoes the request it received, rejecting unknown body fields with 400."""

    BODY_FIELDS = {"name", "qty"}

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, data, status=200):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _echo(self):
        parsed = urlparse(self.path)
        if parsed.path == "/openapi.json":
            self._send_json(_STRICT_SPEC)
            return
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else {}
        unexpected = sorted(set(body) - self.BODY_FIELDS)
        if unexpected:
            self._send_json(
                {"error": "unexpected body fields", "fields": unexpected}, 400
            )
            return
        self._send_json({
            "method": self.command,
            "path": parsed.path,
            "query": {k: v[0] for k, v in parse_qs(parsed.query).items()},
            "body": body,
            "trace": self.headers.get("X-Trace"),
        })

    do_GET = _echo
    do_POST = _echo


@pytest.fixture(scope="module")
def strict_items_server():
    server = HTTPServer(("127.0.0.1", 0), _StrictItemsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


class TestStrictBodySchemaOnTheWire:
    """The request that actually leaves the client separates query from body."""

    def _cmd(self, server, *args):
        return [
            *CLI,
            "--spec", f"{server}/openapi.json",
            "--base-url", server,
            *args,
        ]

    def test_post_keeps_query_out_of_the_json_body(self, strict_items_server):
        r = subprocess.run(
            self._cmd(
                strict_items_server, "create-item",
                "--tenant-id", "acme", "--region", "eu",
                "--x-trace", "t-1", "--name", "widget", "--qty", "3",
            ),
            capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        assert r.returncode == 0, r.stderr
        echo = json.loads(r.stdout)
        assert echo["path"] == "/tenants/acme/items"
        assert echo["query"] == {"region": "eu"}
        assert echo["body"] == {"name": "widget", "qty": 3}
        assert echo["trace"] == "t-1"

    def test_stdin_body_still_carries_query_and_header(self, strict_items_server):
        r = subprocess.run(
            self._cmd(
                strict_items_server, "create-item",
                "--tenant-id", "acme", "--region", "eu",
                "--x-trace", "t-2", "--stdin",
            ),
            capture_output=True, text=True, encoding="utf-8",
            input='{"name": "from-stdin"}', timeout=15,
        )
        assert r.returncode == 0, r.stderr
        echo = json.loads(r.stdout)
        assert echo["query"] == {"region": "eu"}
        assert echo["body"] == {"name": "from-stdin"}
        assert echo["trace"] == "t-2"

    def test_boolean_query_param_can_be_sent_as_false(self, strict_items_server):
        base = ["create-item", "--tenant-id", "acme", "--name", "widget"]
        sent = {}
        for flag in ("--no-archived", "--archived"):
            r = subprocess.run(
                self._cmd(strict_items_server, *base, flag),
                capture_output=True, text=True, encoding="utf-8", timeout=15,
            )
            assert r.returncode == 0, r.stderr
            sent[flag] = json.loads(r.stdout)["query"]
        assert sent == {
            "--no-archived": {"archived": "false"},
            "--archived": {"archived": "true"},
        }


def _run_form_command(tmp_path, echo_server, media, args):
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "form", "version": "1"},
        "servers": [{"url": echo_server}],
        "paths": {
            "/messages": {
                "post": {
                    "operationId": "createMessage",
                    "requestBody": {
                        "content": {"application/x-www-form-urlencoded": media}
                    },
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }
    return _cli(_source(tmp_path, spec), "--json", "create-message", *args)


def test_form_urlencoded_body_is_sent_as_form(tmp_path, echo_server):
    media = {
        "schema": {
            "type": "object",
            "required": ["To"],
            "properties": {"To": {"type": "string"}, "Body": {"type": "string"}},
        }
    }
    result = _run_form_command(
        tmp_path, echo_server, media, ["--to", "+15550100", "--body", "hi there"]
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["type"] == "application/x-www-form-urlencoded"
    assert data["body"] == "To=%2B15550100&Body=hi+there"


def test_form_urlencoded_body_follows_encoding_styles(tmp_path, echo_server):
    media = {
        "schema": {
            "type": "object",
            "properties": {
                "metadata": {"type": "object"},
                "line_items": {"type": "array", "items": {"type": "object"}},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
        },
        "encoding": {
            "metadata": {"style": "deepObject", "explode": True},
            "line_items": {"style": "deepObject", "explode": True},
        },
    }
    result = _run_form_command(
        tmp_path, echo_server,
        media,
        [
            "--metadata", '{"order": "7"}',
            "--line-items", '[{"price": "p_1", "quantity": 2}]',
            "--tags", '["a", "b"]',
        ],
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == (
        "metadata%5Border%5D=7"
        "&line_items%5B0%5D%5Bprice%5D=p_1&line_items%5B0%5D%5Bquantity%5D=2"
        "&tags=a&tags=b"
    )


def test_form_urlencoded_body_without_properties_takes_req_json(tmp_path, echo_server):
    media = {"schema": {"type": "object", "additionalProperties": True}}
    result = _run_form_command(tmp_path, echo_server, media, ["--req-json", '{"grant_type": "x"}'])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == "grant_type=x"


def test_form_urlencoded_body_rejects_a_json_list(tmp_path, echo_server):
    media = {"schema": {"type": "object", "properties": {"To": {"type": "string"}}}}
    result = _run_form_command(tmp_path, echo_server, media, ["--req-json", '[{"To": "x"}]'])
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert "takes a form body" in result.stderr
