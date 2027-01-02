"""Swagger 2.0 (OpenAPI 2.0) specs: host/basePath, body and formData parameters."""

import json
import subprocess
import threading
from email import message_from_string
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import quote, quote_plus

import pytest
from conftest import CLI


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
                "x_ids": self.headers.get("X-Ids"),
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


def _cli(tmp_path, spec, *argv, stdin=None):
    """Run the CLI on *spec*: a document, written to a local file, or a URL."""
    if not isinstance(spec, str):
        spec_path = tmp_path / "swagger.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        spec = str(spec_path)
    return subprocess.run(
        [*CLI, "--spec", spec, *argv],
        input=stdin, capture_output=True, text=True, timeout=30,
    )


def _run(tmp_path, spec, *argv, stdin=None):
    result = _cli(tmp_path, spec, *argv, stdin=stdin)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _parts(got):
    """The name and text of each part of a multipart body."""
    message = message_from_string(f"Content-Type: {got['content_type']}\n\n{got['body']}")
    return [
        (part.get_param("name", header="Content-Disposition"), part.get_payload())
        for part in message.get_payload()
    ]


def test_cached_swagger_spec_keeps_its_server_and_references(tmp_path, echo):
    url = f"http://{echo.host}/swagger.json"
    echo.served["/swagger.json"] = _spec(echo.host)
    commands = _run(tmp_path, url, "--list", "--json")
    assert "add-pet" in {c["name"] for c in commands}
    echo.served["/swagger.json"] = {"openapi": "3.0.0", "paths": {}}
    got = _run(tmp_path, url, "add-pet", "--name", "rex", "--id", "3")
    assert got["path"] == "/v2/pet"
    assert json.loads(got["body"]) == {"name": "rex", "id": 3}
    assert _run(tmp_path, url, "--refresh", "--list", "--json") == []
    assert _run(tmp_path, url, "--list", "--json") == []


def test_swagger_parameter_metadata(tmp_path):
    commands = _run(tmp_path, _spec(), "--list", "--json")
    params = {
        cmd["name"]: {p["name"]: p for p in cmd["parameters"]}
        for cmd in commands
    }
    search = params["find-pets-by-status"]
    assert search["limit"]["type"] == "int"
    assert search["sort"]["choices"] == ["asc", "desc"]
    assert "JSON array" in search["status"]["description"]
    pet_id = params["get-pet-by-id"]["pet-id"]
    assert pet_id["location"] == "path" and pet_id["required"]
    assert pet_id["type"] == "int"

    body = params["add-pet"]
    assert set(body) == {"id", "name", "status"}
    assert body["id"]["type"] == "int"
    assert body["name"]["required"]
    assert body["status"]["choices"] == ["available", "sold"]

    form = params["update-pet-with-form"]
    assert form["name"]["location"] == "body"
    assert form["name"]["description"] == "Updated name of the pet"
    assert form["status"]["required"] and not form["name"]["required"]
    assert form["pet-id"]["location"] == "path"
    upload = params["upload-file"]
    assert upload["file"]["location"] == "file"
    assert upload["additional-metadata"]["location"] == "body"


def test_global_consumes_applies_to_form_data(tmp_path, echo):
    spec = _spec(echo.host)
    del spec["paths"]["/pet/{petId}"]["post"]["consumes"]
    spec["consumes"] = ["multipart/form-data"]
    got = _run(tmp_path, spec, "update-pet-with-form", "--pet-id", "7", "--status", "sold")
    assert got["content_type"].startswith("multipart/form-data; boundary=")
    assert 'name="status"\r\n\r\nsold\r\n' in got["body"]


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

    def test_body_of_an_operation_that_consumes_anything(self, tmp_path, echo):
        # As in the Kubernetes API.
        spec = _spec(echo.host)
        spec["paths"]["/pet"]["post"]["consumes"] = ["*/*"]
        got = _run(tmp_path, spec, "add-pet", "--name", "rex")
        assert got["content_type"] == "application/json"
        assert json.loads(got["body"]) == {"name": "rex"}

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

    @pytest.mark.parametrize("collection_format,delimiter", [
        (None, ","), ("csv", ","), ("ssv", " "), ("tsv", "\t"), ("pipes", "|"),
    ])
    def test_arrays_follow_collection_format_in_every_location(
        self, tmp_path, echo, collection_format, delimiter
    ):
        def ids(name, location):
            p = {"name": name, "in": location, "type": "array", "items": {"type": "integer"}}
            if collection_format:
                p["collectionFormat"] = collection_format
            return p

        spec = _spec(echo.host)
        spec["paths"] = {"/pets/{ids}": {"post": {
            "operationId": "movePets",
            "parameters": [
                {**ids("ids", "path"), "required": True},
                ids("not", "query"), ids("X-Ids", "header"), ids("form", "formData"),
            ],
        }}}
        got = _run(
            tmp_path, spec, "move-pets",
            "--ids", "1,2", "--not", "3,4", "--x-ids", "5,6", "--form", "7,8",
        )
        in_url = quote(delimiter, safe=",")
        assert got["path"] == f"/v2/pets/1{in_url}2?not=3{in_url}4"
        assert got["x_ids"] == f"5{delimiter}6"
        assert got["body"] == f"form=7{quote_plus(delimiter)}8"

    @pytest.mark.parametrize("argv", [
        ["--status", "sold", "--tags", "a,b"],
        ["--req-json", '{"status": "sold", "tags": ["a", "b"]}'],
    ])
    @pytest.mark.parametrize("collection_format,tags", [
        (None, ["a,b"]), ("csv", ["a,b"]), ("ssv", ["a b"]), ("tsv", ["a\tb"]),
        ("pipes", ["a|b"]), ("multi", ["a", "b"]),
    ])
    def test_multipart_arrays_follow_collection_format(
        self, tmp_path, echo, collection_format, tags, argv
    ):
        spec = _spec(echo.host)
        form = spec["paths"]["/pet/{petId}"]["post"]
        form["consumes"] = ["multipart/form-data"]
        if collection_format:
            form["parameters"][2]["collectionFormat"] = collection_format
        got = _run(tmp_path, spec, "update-pet-with-form", "--pet-id", "7", *argv)
        assert _parts(got) == [("status", "sold"), *(("tags", tag) for tag in tags)]

    def test_multipart_array_beside_a_path_array_with_its_name(self, tmp_path, echo):
        ids = {"name": "ids", "type": "array", "items": {"type": "integer"}}
        spec = _spec(echo.host)
        spec["paths"] = {"/pets/{ids}": {"post": {
            "operationId": "movePets",
            "consumes": ["multipart/form-data"],
            "parameters": [
                {**ids, "in": "path", "required": True},
                {**ids, "in": "formData", "collectionFormat": "multi"},
                {**ids, "in": "formData", "name": "none"},
            ],
        }}}
        got = _run(tmp_path, spec, "move-pets", "--ids", "1,2", "--req-json", '{"ids": [3, 4], "none": []}')
        assert got["path"] == "/v2/pets/1,2"
        # An empty list is empty text, as in a url-encoded form.
        assert _parts(got) == [("ids", "3"), ("ids", "4"), ("none", "")]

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
