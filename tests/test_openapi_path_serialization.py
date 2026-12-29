"""Path serialization must preserve values without changing the URL structure."""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from conftest import CLI


@pytest.fixture(scope="module")
def path_endpoint():
    class Echo(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"path": self.path}).encode())

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Echo) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/api"
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def request_path(tmp_path, path_endpoint):
    def run(path, parameters, *args):
        spec = {
            "openapi": "3.0.4",
            "servers": [{"url": path_endpoint}],
            "paths": {path: {"parameters": parameters, "get": {"operationId": "getItem"}}},
        }
        source = tmp_path / "spec.json"
        source.write_text(json.dumps(spec))
        result = subprocess.run(
            [*CLI, "--spec", str(source), "--json", "get-item", *args],
            capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["path"]

    return run


@pytest.mark.parametrize("version", [{"openapi": "3.0.4"}, {"swagger": "2.0"}])
@pytest.mark.parametrize("parameters", [
    [{"name": "itemId", "in": "path", "schema": {"type": "string"}, "type": "string"}],
    [],
    # A parameter of another kind can have the same name.
    [{"name": "itemId", "in": "query", "schema": {"type": "string"}, "type": "string"}],
], ids=["not marked as required", "not declared", "declared in the query"])
def test_path_parameters_are_required(tmp_path, path_endpoint, version, parameters):
    spec = {
        **version,
        "paths": {"/items/{itemId}": {"get": {"operationId": "getItem", "parameters": parameters}}},
    }
    source = tmp_path / "spec.json"
    source.write_text(json.dumps(spec))
    flag = "--arg-item-id" if parameters and parameters[0]["in"] == "query" else "--item-id"

    def run(*args):
        return subprocess.run(
            [*CLI, "--spec", str(source), "--base-url", path_endpoint, "get-item", *args],
            capture_output=True, text=True, timeout=15,
        )

    result = run(flag, "a/b")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["path"] == "/api/items/a%2Fb"
    missing = run()
    assert missing.returncode != 0
    assert f"required: {flag}" in missing.stderr
    assert f"{flag} str (required)" in run("--help").stdout


@pytest.fixture
def collect(request_path):
    def run(value, schema, **serialization):
        parameters = [
            {"name": "color", "in": "path", "required": True, "schema": schema, **serialization},
            {"name": "limit", "in": "query", "schema": {"type": "integer"}},
        ]
        return request_path("/items/{color}/details", parameters, "--color", value, "--limit", "2")

    return run


@pytest.mark.parametrize(
    "value,encoded",
    [
        ("normal-ID_~.txt", "normal-ID_~.txt"),
        ("team/item", "team%2Fitem"),
        ("a?b#c", "a%3Fb%23c"),
        ("100% / ready", "100%25%20%2F%20ready"),
        ("already%2Fencoded", "already%252Fencoded"),
        ("a,b;c=d", "a%2Cb%3Bc%3Dd"),
        ("café", "caf%C3%A9"),
        ("{color}", "%7Bcolor%7D"),
        (".", "%2E"),
        ("..", "%2E%2E"),
    ],
)
def test_scalar_encoding(collect, value, encoded):
    path = collect(value, {"type": "string"})
    assert path == f"/api/items/{encoded}/details?limit=2"


@pytest.mark.parametrize(
    "style,explode,array,object_value",
    [
        ("simple", False, "blue,black,brown", "R,100,G,200,B,150"),
        ("simple", True, "blue,black,brown", "R=100,G=200,B=150"),
        ("label", False, ".blue,black,brown", ".R,100,G,200,B,150"),
        ("label", True, ".blue.black.brown", ".R=100.G=200.B=150"),
        ("matrix", False, ";color=blue,black,brown", ";color=R,100,G,200,B,150"),
        ("matrix", True, ";color=blue;color=black;color=brown", ";R=100;G=200;B=150"),
    ],
)
def test_openapi_style_examples(collect, style, explode, array, object_value):
    serialization = {"style": style, "explode": explode}
    assert (
        collect(
            '["blue","black","brown"]',
            {"type": "array", "items": {"type": "string"}},
            **serialization,
        )
        == f"/api/items/{array}/details?limit=2"
    )
    assert (
        collect('{"R":100,"G":200,"B":150}', {"type": "object"}, **serialization)
        == f"/api/items/{object_value}/details?limit=2"
    )


@pytest.mark.parametrize(
    "style,prefix",
    [
        ("simple", ""),
        ("label", "."),
        ("matrix", ";color="),
    ],
)
@pytest.mark.parametrize("explode", [False, True])
def test_primitive_style(collect, style, prefix, explode):
    assert (
        collect("a/b", {"type": "string"}, style=style, explode=explode)
        == f"/api/items/{prefix}a%2Fb/details?limit=2"
    )


def test_default_simple_array_and_object(collect):
    assert collect('["a,b","c/d"]', {"type": "array"}) == "/api/items/a%2Cb,c%2Fd/details?limit=2"
    assert collect('{"a=b":"c;d"}', {"type": "object"}) == "/api/items/a%3Db,c%3Bd/details?limit=2"


@pytest.mark.parametrize("style", ["simple", "label", "matrix"])
@pytest.mark.parametrize("explode", [False, True])
@pytest.mark.parametrize(
    "value,schema",
    [
        ("[]", {"type": "array"}),
        ("{}", {"type": "object"}),
        ("[null]", {"type": "array"}),
        ('{"a":null}', {"type": "object"}),
    ],
)
def test_undefined_collections_do_not_add_style_delimiters(
    collect, value, schema, style, explode
):
    assert collect(value, schema, style=style, explode=explode) == "/api/items//details?limit=2"


@pytest.mark.parametrize(
    "style,expected",
    [
        ("simple", "a%3Db=c%3Bd,x%2Fy=z%3Fq"),
        ("label", ".a%3Db=c%3Bd.x%2Fy=z%3Fq"),
        ("matrix", ";a%3Db=c%3Bd;x%2Fy=z%3Fq"),
    ],
)
def test_exploded_object_encodes_data_not_delimiters(collect, style, expected):
    assert (
        collect(
            '{"a=b":"c;d","x/y":"z?q"}', {"type": "object"}, style=style, explode=True
        )
        == f"/api/items/{expected}/details?limit=2"
    )


@pytest.mark.parametrize(
    "value,schema,expected",
    [
        ("42", {"type": "integer"}, "42"),
        ("1.25", {"type": "number"}, "1.25"),
        ("1234567.5", {"type": "number"}, "1234567.5"),
        ("-12345678", {"type": "number"}, "-12345678"),
        ("175928847299117063", {"type": "number"}, "175928847299117063"),
        ("2.50", {"type": "number"}, "2.50"),
        (".5", {"type": "number"}, "0.5"),
        ("5,1.0", {"type": "array", "items": {"type": "number"}}, "5,1.0"),
        ("[true,false]", {"type": "array"}, "true,false"),
        ('{"enabled":true}', {"type": "object"}, "enabled,true"),
        ('["a?b#c", "100%"]', {"type": ["array", "null"]}, "a%3Fb%23c,100%25"),
    ],
)
def test_json_types(collect, value, schema, expected):
    assert collect(value, schema) == f"/api/items/{expected}/details?limit=2"


def test_values_cannot_inject_a_second_placeholder(request_path):
    parameters = [
        {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
        for name in ("first", "second")
    ]
    path = request_path(
        "/items/{first}/{second}", parameters, "--first", "{second}", "--second", "real"
    )
    assert path == "/api/items/%7Bsecond%7D/real"


def test_yaml_spec_large_float_has_no_exponent(tmp_path, path_endpoint):
    spec = tmp_path / "spec.yaml"
    spec.write_text(f"""openapi: 3.0.3
info: {{title: t, version: "1"}}
servers: [{{url: "{path_endpoint}/{{n}}", variables: {{n: {{default: 1000000.0}}}}}}]
paths:
  /q:
    get:
      operationId: q
""")
    result = subprocess.run(
        [*CLI, "--spec", str(spec), "--json", "q"],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["path"] == "/api/1000000.0/q"
