"""Swagger 2.0 (OpenAPI 2.0) specs: host/basePath, body and formData parameters."""

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import mcp2cli
from mcp2cli import extract_openapi_commands, resolve_refs


@pytest.fixture
def echo():
    """Answers every request with the method, path, content type and body it
    got, except for the paths in ``served``, which return a document."""
    served: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def _echo(self):
            length = int(self.headers.get("Content-Length") or 0)
            received = {
                "method": self.command,
                "path": self.path,
                "content_type": self.headers.get("Content-Type"),
                "body": self.rfile.read(length).decode("utf-8"),
            }
            payload = json.dumps(served.get(self.path, received)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = _echo

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(host=f"127.0.0.1:{server.server_port}", served=served)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _spec(host="api.example.com"):
    """The parts of the Swagger Petstore (v2) that differ from OpenAPI 3."""
    return {
        "swagger": "2.0",
        "info": {"title": "Petstore", "version": "1"},
        "host": host,
        "basePath": "/v2",
        "schemes": ["http"],
        "paths": {
            "/pet": {
                "post": {
                    "operationId": "addPet",
                    "consumes": ["application/json", "application/xml"],
                    "parameters": [
                        {
                            "in": "body",
                            "name": "body",
                            "required": True,
                            "schema": {"$ref": "#/definitions/Pet"},
                        }
                    ],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/pet/findByStatus": {
                "get": {
                    "operationId": "findPetsByStatus",
                    "parameters": [
                        {
                            "name": "status",
                            "in": "query",
                            "type": "array",
                            "items": {"type": "string"},
                            "collectionFormat": "multi",
                        },
                        # No collectionFormat: Swagger 2.0 defaults to csv.
                        {
                            "name": "tags",
                            "in": "query",
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        {
                            "name": "ids",
                            "in": "query",
                            "type": "array",
                            "items": {"type": "integer"},
                            "collectionFormat": "pipes",
                        },
                        {"name": "limit", "in": "query", "type": "integer"},
                        {
                            "name": "sort",
                            "in": "query",
                            "type": "string",
                            "enum": ["asc", "desc"],
                        },
                    ],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/pet/{petId}": {
                "parameters": [{"$ref": "#/parameters/petId"}],
                "get": {
                    "operationId": "getPetById",
                    "responses": {"200": {"description": "ok"}},
                },
                "post": {
                    "operationId": "updatePetWithForm",
                    "consumes": ["application/x-www-form-urlencoded"],
                    "parameters": [
                        {"name": "name", "in": "formData", "type": "string",
                         "description": "Updated name of the pet"},
                        {"name": "status", "in": "formData", "type": "string",
                         "required": True},
                        {"name": "tags", "in": "formData", "type": "array",
                         "items": {"type": "string"}},
                    ],
                    "responses": {"200": {"description": "ok"}},
                },
            },
            "/pet/{petId}/uploadImage": {
                "post": {
                    "operationId": "uploadFile",
                    "consumes": ["multipart/form-data"],
                    "parameters": [
                        {"$ref": "#/parameters/petId"},
                        {"name": "additionalMetadata", "in": "formData",
                         "type": "string"},
                        {"name": "file", "in": "formData", "type": "file"},
                    ],
                    "responses": {"200": {"description": "ok"}},
                }
            },
        },
        "parameters": {
            "petId": {"name": "petId", "in": "path", "required": True,
                      "type": "integer", "format": "int64"}
        },
        "definitions": {
            "Pet": {
                "type": "object",
                "required": ["name"],
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "status": {"type": "string", "enum": ["available", "sold"]},
                },
            }
        },
    }


def _commands(spec=None):
    converted = mcp2cli._swagger2_to_openapi3(resolve_refs(spec or _spec()))
    return {c.name: c for c in extract_openapi_commands(converted)}


def _cli(tmp_path, spec, *argv, stdin=None):
    """Run the CLI on *spec*: a document, written to a local file, or a URL."""
    if not isinstance(spec, str):
        spec_path = tmp_path / "swagger.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        spec = str(spec_path)
    return subprocess.run(
        [sys.executable, "-m", "mcp2cli", "--spec", spec, *argv],
        input=stdin, capture_output=True, text=True, timeout=30,
    )


def _run(tmp_path, spec, *argv, stdin=None):
    result = _cli(tmp_path, spec, *argv, stdin=stdin)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


class TestSwagger2Servers:
    def test_host_base_path_and_scheme_become_the_server(self):
        assert mcp2cli._swagger2_to_openapi3(_spec())["servers"] == [
            {"url": "http://api.example.com/v2"}
        ]

    def test_https_is_preferred_when_listed(self):
        spec = {**_spec(), "schemes": ["http", "https"]}
        assert mcp2cli._swagger2_to_openapi3(spec)["servers"] == [
            {"url": "https://api.example.com/v2"}
        ]

    def test_missing_schemes_use_the_scheme_the_spec_was_loaded_with(self):
        spec = _spec()
        del spec["schemes"]
        converted = mcp2cli._swagger2_to_openapi3(spec, default_scheme="http")
        assert converted["servers"] == [{"url": "http://api.example.com/v2"}]

    def test_missing_host_leaves_a_relative_server(self):
        # Resolved against the origin the spec was fetched from, like a
        # relative OpenAPI 3 server URL.
        spec = _spec()
        del spec["host"]
        assert mcp2cli._swagger2_to_openapi3(spec)["servers"] == [{"url": "/v2"}]

    def test_openapi_3_documents_pass_through(self):
        spec = {"openapi": "3.0.3", "paths": {}}
        assert mcp2cli._swagger2_to_openapi3(spec) is spec

    def test_converting_twice_changes_nothing(self):
        once = mcp2cli._swagger2_to_openapi3(resolve_refs(_spec()))
        assert mcp2cli._swagger2_to_openapi3(once) is once

    def test_entry_cached_before_conversion_existed_is_converted(self):
        # Earlier versions cached the resolved Swagger document as it was.
        mcp2cli.save_cache("swagger-entry", resolve_refs(_spec()))
        spec = mcp2cli.load_openapi_spec(
            "http://api.example.com/swagger.json", [], "swagger-entry", 3600, False
        )
        assert spec["servers"] == [{"url": "http://api.example.com/v2"}]
        assert "add-pet" in {c.name for c in extract_openapi_commands(spec)}


class TestSwagger2Commands:
    def test_parameters_keep_their_inline_types(self):
        cmds = _commands()
        params = {p.name: p for p in cmds["find-pets-by-status"].params}
        assert params["limit"].python_type is int
        assert params["sort"].choices == ["asc", "desc"]
        assert params["status"].schema["type"] == "array"
        # Declared on the path item, through #/parameters.
        (pet_id,) = cmds["get-pet-by-id"].params
        assert (pet_id.location, pet_id.python_type, pet_id.required) == ("path", int, True)

    def test_body_parameter_becomes_body_flags(self):
        cmd = _commands()["add-pet"]
        assert cmd.has_body and cmd.content_type is None
        params = {p.name: p for p in cmd.params}
        assert set(params) == {"id", "name", "status"}
        assert params["id"].python_type is int
        assert params["name"].required
        assert params["status"].choices == ["available", "sold"]

    def test_form_data_parameters_become_a_form_body(self):
        cmd = _commands()["update-pet-with-form"]
        assert cmd.content_type == "application/x-www-form-urlencoded"
        params = {p.name: p for p in cmd.params}
        assert params["name"].location == "body"
        assert params["name"].description == "Updated name of the pet"
        assert params["status"].required and not params["name"].required
        assert params["pet-id"].location == "path"

    def test_file_parameter_becomes_a_multipart_upload(self):
        cmd = _commands()["upload-file"]
        assert cmd.content_type == "multipart/form-data"
        params = {p.name: p for p in cmd.params}
        assert params["file"].location == "file"
        assert params["additional-metadata"].location == "body"

    def test_global_consumes_applies_to_form_data(self):
        spec = _spec()
        operation = spec["paths"]["/pet/{petId}"]["post"]
        del operation["consumes"]
        spec["consumes"] = ["multipart/form-data"]
        assert _commands(spec)["update-pet-with-form"].content_type == "multipart/form-data"


class TestSwagger2Requests:
    def test_request_goes_to_host_and_base_path(self, tmp_path, echo):
        got = _run(tmp_path, _spec(echo.host), "get-pet-by-id", "--pet-id", "7")
        assert (got["method"], got["path"]) == ("GET", "/v2/pet/7")

    def test_body_flags_are_sent_as_the_json_body(self, tmp_path, echo):
        got = _run(
            tmp_path, _spec(echo.host), "add-pet", "--name", "rex", "--id", "3"
        )
        assert got["path"] == "/v2/pet"
        assert got["content_type"] == "application/json"
        assert json.loads(got["body"]) == {"name": "rex", "id": 3}

    def test_stdin_is_sent_as_the_whole_body(self, tmp_path, echo):
        got = _run(
            tmp_path, _spec(echo.host), "add-pet", "--stdin",
            stdin='{"name": "rex"}',
        )
        assert json.loads(got["body"]) == {"name": "rex"}

    def test_query_arrays_follow_collection_format(self, tmp_path, echo):
        got = _run(
            tmp_path, _spec(echo.host), "find-pets-by-status",
            "--status", "available,sold", "--tags", "a,b", "--ids", "1,2",
        )
        assert got["path"] == (
            "/v2/pet/findByStatus?status=available&status=sold&tags=a,b&ids=1%7C2"
        )

    def test_form_data_is_sent_urlencoded(self, tmp_path, echo):
        got = _run(
            tmp_path, _spec(echo.host), "update-pet-with-form",
            "--pet-id", "7", "--name", "rex", "--status", "sold", "--tags", "a,b",
        )
        assert got["path"] == "/v2/pet/7"
        assert got["content_type"] == "application/x-www-form-urlencoded"
        assert got["body"] == "name=rex&status=sold&tags=a%2Cb"

    def test_file_is_uploaded_as_multipart(self, tmp_path, echo):
        upload = tmp_path / "rex.txt"
        upload.write_text("woof")
        got = _run(
            tmp_path, _spec(echo.host), "upload-file", "--pet-id", "7",
            "--file", str(upload), "--additional-metadata", "tall",
        )
        assert got["path"] == "/v2/pet/7/uploadImage"
        assert got["content_type"].startswith("multipart/form-data")
        assert 'name="file"; filename="rex.txt"' in got["body"]
        assert "woof" in got["body"]
        assert 'name="additionalMetadata"' in got["body"]

    def test_local_spec_without_a_host_asks_for_base_url(self, tmp_path):
        # basePath alone is relative, and a local file has no origin to
        # resolve it against.
        spec = _spec()
        del spec["host"]
        result = _cli(tmp_path, spec, "get-pet-by-id", "--pet-id", "7")
        assert result.returncode == 1
        assert result.stderr.strip() == "Error: cannot determine base URL. Use --base-url."

    def test_base_url_replaces_host_and_base_path(self, tmp_path, echo):
        got = _run(
            tmp_path, _spec(), "--base-url", f"http://{echo.host}/api",
            "get-pet-by-id", "--pet-id", "7",
        )
        assert got["path"] == "/api/pet/7"

    @pytest.mark.parametrize("without", [("schemes",), ("schemes", "host")])
    def test_fetched_spec_falls_back_to_where_it_was_served(
        self, tmp_path, echo, without
    ):
        # Swagger 2.0 defaults a missing scheme or host to the ones the spec
        # itself was served from.
        spec = _spec(echo.host)
        for key in without:
            del spec[key]
        echo.served["/swagger.json"] = spec
        got = _run(
            tmp_path, f"http://{echo.host}/swagger.json", "get-pet-by-id", "--pet-id", "7"
        )
        assert got["path"] == "/v2/pet/7"
