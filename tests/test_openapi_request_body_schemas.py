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
            body = json.loads(self.rfile.read(length)) if length else "<no body>"
            payload = json.dumps({"body": body, "type": self.headers.get("Content-Type")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST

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


READ_ONLY_BODY = {
    "type": "object",
    "required": ["id", "name", "status"],
    "properties": {
        "id": {"type": "integer", "readOnly": True},
        "name": {"type": "string", "readOnly": False},
        "status": {"allOf": [{"type": "string"}], "readOnly": True},
        "secret": {"type": "string", "writeOnly": True},
    },
}


@pytest.mark.parametrize("media", [
    "application/json", "application/x-www-form-urlencoded", "multipart/form-data",
])
def test_read_only_fields_have_no_flag(tmp_path, media):
    spec = _spec("http://unused", READ_ONLY_BODY)
    content = spec["paths"]["/pets"]["post"]["requestBody"]["content"]
    content[media] = content.pop("application/json")
    params = _params(tmp_path, spec)
    assert {name: p["required"] for name, p in params.items()} == {"name": True, "secret": False}


def test_read_only_fields_can_be_sent_as_json(tmp_path, body_endpoint):
    spec = _spec(body_endpoint, READ_ONLY_BODY)
    result = _run(tmp_path, spec, "create-pet", "--name", "rex", "--req-json", '{"id": 7}')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == {"id": 7, "name": "rex"}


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


@pytest.mark.parametrize(
    "args,stdin",
    [(["--req-json", "null"], None), (["--stdin"], "null\n")],
)
def test_explicit_json_null_is_not_an_absent_body(tmp_path, body_endpoint, args, stdin):
    spec = _spec(body_endpoint, {"type": "string", "nullable": True})
    result = _run(tmp_path, spec, "create-pet", *args, stdin=stdin)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"body": None, "type": "application/json"}


def test_omitted_nullable_body_stays_absent(tmp_path, body_endpoint):
    spec = _spec(body_endpoint, {"type": "string", "nullable": True})
    result = _run(tmp_path, spec, "create-pet")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"body": "<no body>", "type": None}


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


def _search_spec(server_url, body_schema, media="application/json"):
    """A search that takes its conditions in the body of a GET, as Elasticsearch has it."""
    spec = _spec(server_url, body_schema)
    operation = spec["paths"].pop("/pets")["post"]
    operation["requestBody"]["content"] = {media: {"schema": body_schema}}
    operation["parameters"] = [
        {"name": "kind", "in": "path", "required": True, "schema": {"type": "string"}},
        {"name": "limit", "in": "query", "schema": {"type": "integer"}},
    ]
    spec["paths"]["/{kind}"] = {"get": {**operation, "operationId": "searchPets"}}
    return spec


SEARCH = {
    "type": "object",
    "properties": {"query": {"type": "object"}, "size": {"type": "integer"}},
}


@pytest.mark.parametrize(
    "argv,stdin,body",
    [
        (["--query", '{"tag": "dog"}', "--size", "5"], None, {"query": {"tag": "dog"}, "size": 5}),
        (["--req-json", '{"size": 5}'], None, {"size": 5}),
        (["--stdin", "--size", "5"], '{"query": {}}', {"query": {}, "size": 5}),
    ],
)
def test_get_body_is_sent(tmp_path, body_endpoint, argv, stdin, body):
    spec = _search_spec(body_endpoint, SEARCH)
    result = _run(tmp_path, spec, "search-pets", "--kind", "dogs", *argv, stdin=stdin)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"body": body, "type": "application/json"}


def test_get_without_body_flags_sends_no_body(tmp_path, body_endpoint):
    spec = _search_spec(body_endpoint, SEARCH)
    result = _run(tmp_path, spec, "search-pets", "--kind", "dogs", "--limit", "2")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"body": "<no body>", "type": None}


def test_get_body_goes_with_path_and_query_parameters(tmp_path):
    spec = _search_spec("http://unused", SEARCH)
    argv = ["search-pets", "--kind", "dogs", "--limit", "2", "--size", "5"]
    result = _run(tmp_path, spec, "--dry-run", *argv)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "method": "GET",
        "url": "http://unused/dogs?limit=2",
        "headers": {"Content-Type": "application/json"},
        "body": {"size": 5},
    }


@pytest.mark.parametrize(
    "schema,media,argv,stdin,sent",
    [
        # No flags come from an array, so it can only be given whole.
        ({"type": "array", "items": {"type": "string"}}, "application/json", ["--req-json", '["a"]'], None, ["a"]),
        ({"type": "string"}, "text/plain", ["--stdin"], "a", "a"),
    ],
)
def test_get_body_without_flags_is_sent_whole(tmp_path, schema, media, argv, stdin, sent):
    spec = _search_spec("http://unused", schema, media)
    result = _run(tmp_path, spec, "--dry-run", "search-pets", "--kind", "dogs", *argv, stdin=stdin)
    assert result.returncode == 0, result.stderr
    shown = json.loads(result.stdout)
    assert (shown["method"], shown["headers"], shown["body"]) == ("GET", {"Content-Type": media}, sent)


NULLABLE_BODY = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "nullable": True},
        "age": {"type": ["integer", "null"]},
        "vaccinated": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
        "size": {"enum": ["S", "L", None]},
        "owner": {"nullable": True, "allOf": [{"$ref": "#/components/schemas/Base"}]},
        "toys": {"allOf": [{"type": "array", "items": {"type": "string"}, "nullable": True}]},
        "note": {"type": "string"},
        "spelling": {"type": "string", "enum": ["null", "nil"], "nullable": True},
    },
}


@pytest.mark.parametrize(
    "argv,body",
    [
        (["--name", "null", "--age", "null"], {"name": None, "age": None}),
        (["--vaccinated", "null", "--size=null"], {"vaccinated": None, "size": None}),
        (["--vaccinated=null", "--owner", "null", "--toys", "null"],
         {"vaccinated": None, "owner": None, "toys": None}),
        (["--name", "rex", "--age", "3", "--vaccinated", "--size", "L"],
         {"name": "rex", "age": 3, "vaccinated": True, "size": "L"}),
        (["--no-vaccinated", "--note", "null", "--spelling", "null"],
         {"vaccinated": False, "note": "null", "spelling": "null"}),
        (["--req-json", '{"name":"null"}', "--age", "null"], {"name": "null", "age": None}),
    ],
)
def test_nullable_body_flags_send_null(tmp_path, body_endpoint, argv, body):
    result = _run(tmp_path, _spec(body_endpoint, NULLABLE_BODY), "create-pet", *argv)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == body


@pytest.mark.parametrize(
    "argv,message",
    [
        (["--size", "M"], "invalid choice: M"),
        (["--vaccinated=no"], "--vaccinated does not accept a value"),
        (["--no-vaccinated", "null"], "unrecognized arguments: null"),
        (["--req-json", '{"name":"rex"}', "--name", "null"], "flags conflict"),
    ],
)
def test_nullable_body_flags_are_checked(tmp_path, argv, message):
    result = _run(tmp_path, _spec("http://unused", NULLABLE_BODY), "create-pet", *argv)
    assert result.returncode != 0
    assert message in result.stderr


MIXED_CHOICES = {
    "type": "object",
    "properties": {
        "level": {"enum": ["auto", 1, 2.5]},
        "strict": {"enum": [True, False, "warn"]},
        # YAML reads an unquoted 1.0 as a number.
        "version": {"type": "string", "enum": [1, 2]},
    },
}


@pytest.mark.parametrize(
    "argv,body",
    [
        (["--level", "1", "--strict", "true"], {"level": 1, "strict": True}),
        (["--level", "2.5", "--strict", "false"], {"level": 2.5, "strict": False}),
        (["--level", "auto", "--strict", "warn"], {"level": "auto", "strict": "warn"}),
        (["--version", "1.0"], {"version": "1.0"}),
    ],
)
def test_number_and_boolean_choices_of_text_flags(tmp_path, body_endpoint, argv, body):
    result = _run(tmp_path, _spec(body_endpoint, MIXED_CHOICES), "create-pet", *argv)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == body


@pytest.mark.parametrize("argv", [["--level", "2"], ["--strict", "yes"], ["--version", "3"]])
def test_other_values_are_no_choice(tmp_path, argv):
    result = _run(tmp_path, _spec("http://unused", MIXED_CHOICES), "create-pet", *argv)
    assert result.returncode != 0
    assert f"argument {argv[0]}: invalid choice: {argv[1]}" in result.stderr


LIST_CHOICES = {
    "type": "object",
    "properties": {
        "status": {"type": "array", "items": {"type": "string", "enum": ["available", "sold"]}},
        "sizes": {"type": "array", "items": {"type": "integer", "enum": [1, 2]}},
        "levels": {"type": "array", "items": {"enum": ["auto", 1]}},
        "gaps": {"type": "array", "items": {"type": "string", "nullable": True, "enum": ["a", "b"]}},
        # Some specs have the choices of the items beside them.
        "colors": {"type": "array", "items": {"type": "string"}, "enum": ["red", "blue"]},
        "pairs": {"type": "array", "items": {"type": "integer"}, "enum": [[1, 2], [3]]},
    },
}


def test_list_items_show_their_choices(tmp_path):
    result = _run(tmp_path, _spec("http://unused", LIST_CHOICES), "--list")
    params = json.loads(result.stdout)[0]["parameters"]
    assert {p["name"]: p["choices"] for p in params} == {
        "status": ["available", "sold"], "sizes": [1, 2], "levels": ["auto", 1], "gaps": ["a", "b"],
        "colors": ["red", "blue"], "pairs": [[1, 2], [3]],
    }


@pytest.mark.parametrize(
    "argv,body",
    [
        (["--status", "sold,available", "--sizes", "[2]"], {"status": ["sold", "available"], "sizes": [2]}),
        (["--levels", "auto,1", "--gaps", '["b",null]'], {"levels": ["auto", 1], "gaps": ["b", None]}),
        (["--status", "[]"], {"status": []}),
        (["--colors", "blue,red", "--pairs", "1,2"], {"colors": ["blue", "red"], "pairs": [1, 2]}),
    ],
)
def test_list_items_take_their_choices(tmp_path, body_endpoint, argv, body):
    result = _run(tmp_path, _spec(body_endpoint, LIST_CHOICES), "create-pet", *argv)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == body


@pytest.mark.parametrize("flag,value,message", [
    ("--status", "sold,gone", "gone (choose from available, sold)"),
    ("--sizes", "[1,3]", "3 (choose from 1, 2)"),
    ("--levels", "2", "2 (choose from auto, 1)"),
    ("--colors", "red,green", "green (choose from red, blue)"),
    ("--pairs", "1", "1 (choose from "),
])
def test_list_items_are_checked(tmp_path, flag, value, message):
    result = _run(tmp_path, _spec("http://unused", LIST_CHOICES), "create-pet", flag, value)
    assert result.returncode != 0
    assert f"argument {flag}: invalid choice: {message}" in result.stderr


CONST_CHOICES = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "const": "cat"},
        "legs": {"const": 4},
        "size": {"oneOf": [{"const": "S", "title": "Small"}, {"const": "L", "title": "Large"}]},
        "level": {"anyOf": [{"type": "integer", "const": 1}, {"type": "string", "enum": ["auto"]}, {"type": "null"}]},
        "coats": {"type": "array", "items": {"const": "tabby"}},
        "note": {"anyOf": [{"const": "none"}, {"type": "string"}]},
    },
}


def test_constants_are_choices(tmp_path):
    spec = _spec("http://unused", CONST_CHOICES)
    spec["paths"]["/pets"]["post"]["parameters"] = [
        {"name": "v", "in": "query", "schema": {"type": "string", "const": "2"}},
    ]
    assert {name: p.get("choices") for name, p in _params(tmp_path, spec).items()} == {
        "v": ["2"], "kind": ["cat"], "legs": [4], "size": ["S", "L"], "level": [1, "auto"], "coats": ["tabby"],
        "note": None,
    }


@pytest.mark.parametrize("argv,body", [
    (["--kind", "cat", "--legs", "4", "--size", "L"], {"kind": "cat", "legs": 4, "size": "L"}),
    (["--level", "1", "--coats", "tabby,tabby"], {"level": 1, "coats": ["tabby", "tabby"]}),
    (["--level", "auto", "--note", "any"], {"level": "auto", "note": "any"}),
    (["--level", "null"], {"level": None}),
])
def test_constants_are_accepted(tmp_path, body_endpoint, argv, body):
    result = _run(tmp_path, _spec(body_endpoint, CONST_CHOICES), "create-pet", *argv)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == body


@pytest.mark.parametrize("flag,value,message", [
    ("--kind", "dog", "dog (choose from cat)"),
    ("--legs", "3", "3 (choose from 4)"),
    ("--size", "M", "M (choose from S, L)"),
    ("--level", "2", "2 (choose from 1, auto)"),
    ("--coats", "tabby,plain", "plain (choose from tabby)"),
])
def test_other_values_than_the_constants_are_refused(tmp_path, flag, value, message):
    result = _run(tmp_path, _spec("http://unused", CONST_CHOICES), "create-pet", flag, value)
    assert result.returncode != 0
    assert f"argument {flag}: invalid choice: {message}" in result.stderr


def test_nullable_body_flags_are_marked(tmp_path):
    spec = _spec("http://unused", NULLABLE_BODY)
    params = _params(tmp_path, spec)
    assert {name for name, p in params.items() if not p.get("nullable")} == {"note", "spelling"}
    help_text = _run(tmp_path, spec, "create-pet", "--help").stdout
    assert help_text.count("(or null)") == 6
    # A form has no null to send.
    content = spec["paths"]["/pets"]["post"]["requestBody"]["content"]
    content["application/x-www-form-urlencoded"] = content.pop("application/json")
    assert not any(p.get("nullable") for p in _params(tmp_path, spec).values())


@pytest.mark.parametrize(
    "argv,flag",
    [
        (["--note", "a", "--note", "b"], "--note"),
        (["--toys", "ball", "--toys", "bone"], "--toys"),
        (["--vaccinated", "--no-vaccinated"], "--vaccinated"),
        (["--age", "3", "--age", "null"], "--age"),
        (["--req-json", '{"note":"a"}', "--req-json", '{"note":"b"}'], "--req-json"),
    ],
)
def test_a_flag_given_twice_with_different_values_is_an_error(tmp_path, argv, flag):
    result = _run(tmp_path, _spec("http://unused", NULLABLE_BODY), "create-pet", *argv)
    assert result.returncode != 0
    assert f"conflicting values for {flag}\n" in result.stderr


@pytest.mark.parametrize("argv,sent", [
    (["--ids", "[1,2]", "--size", '{"w": 1.5}'], {"ids": [1, 2], "size": {"w": 1.5}}),
    (["--ids", "7", "--size", "2.5"], {"ids": 7, "size": 2.5}),
    (["--text", "[4]"], {"text": "[4]"}),
])
def test_a_number_or_json_flag_sends_json(tmp_path, body_endpoint, argv, sent):
    # FastAPI writes a field of type int | list[int] like ids.
    schema = {"type": "object", "properties": {
        "ids": {"anyOf": [{"type": "integer"}, {"type": "array", "items": {"type": "integer"}}]},
        "size": {"anyOf": [{"type": "number"}, {"type": "object"}, {"type": "null"}]},
        "text": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
    }}
    result = _run(tmp_path, _spec(body_endpoint, schema), "create-pet", *argv)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == sent


@pytest.mark.parametrize("argv,sent", [
    (["--retry", "3", "--limit", "true", "--ids", "[1,2]", "--size", "2"], {"retry": 3.0, "limit": True, "ids": [1, 2], "size": 2}),
    (["--retry", "false", "--limit", "5", "--ids", "7", "--size", "2.5"], {"retry": False, "limit": 5, "ids": 7, "size": 2.5}),
    (["--text", "true", "--name", "7"], {"text": "true", "name": "7"}),
])
def test_a_union_without_a_string_sends_no_text(tmp_path, body_endpoint, argv, sent):
    schema = {"type": "object", "properties": {
        "retry": {"type": ["number", "boolean"]},
        "limit": {"anyOf": [{"type": "integer"}, {"type": "boolean"}, {"type": "null"}]},
        "ids": {"type": ["integer", "array", "null"], "items": {"type": "integer"}},
        "size": {"type": ["integer", "number"]},
        "text": {"anyOf": [{"type": "integer"}, {"type": "boolean"}, {"type": "string"}]},
        "name": {"type": ["integer", "string"]},
    }}
    result = _run(tmp_path, _spec(body_endpoint, schema), "create-pet", *argv)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == sent


def test_a_union_without_a_string_refuses_text(tmp_path):
    schema = {"type": "object", "properties": {"retry": {"type": ["number", "boolean"]}}}
    result = _run(tmp_path, _spec("http://unused", schema), "create-pet", "--retry", "often")
    assert result.returncode != 0
    assert "argument --retry: expected number|bool" in result.stderr


@pytest.mark.parametrize("argv,sent", [
    (["--cache", "true", "--tags", "false"], {"cache": True, "tags": False}),
    (["--cache", '{"ttl":5}', "--tags", '["a"]'], {"cache": {"ttl": 5}, "tags": ["a"]}),
    (["--cache", "null", "--text", "true", "--any", "true"], {"cache": None, "text": "true", "any": "true"}),
])
def test_a_boolean_or_json_flag_sends_a_boolean(tmp_path, body_endpoint, argv, sent):
    boolean = {"type": "boolean"}
    schema = {"type": "object", "properties": {
        "cache": {"anyOf": [boolean, {"type": "object"}, {"type": "null"}]},
        "tags": {"type": ["boolean", "array"], "items": {"type": "string"}},
        "text": {"anyOf": [boolean, {"type": "object"}, {"type": "string"}]},
        "any": {"anyOf": [boolean, {"description": "anything"}]},
    }}
    result = _run(tmp_path, _spec(body_endpoint, schema), "create-pet", *argv)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == sent


def test_a_flag_can_repeat_its_value(tmp_path, body_endpoint):
    argv = ["--age", "3", "--age=3", "--toys", "ball,bone", "--toys", '["ball", "bone"]']
    result = _run(tmp_path, _spec(body_endpoint, NULLABLE_BODY), "create-pet", *argv)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["body"] == {"age": 3, "toys": ["ball", "bone"]}


@pytest.mark.parametrize("version,described", [("3.1.0", True), ("3.2.0", True), ("3.0.4", False)])
def test_description_beside_a_reference(tmp_path, version, described):
    # FastAPI writes a described field of an enum or model type like this.
    spec = _spec("http://unused", {
        "type": "object",
        "properties": {
            "status": {"$ref": "#/components/schemas/Status", "description": "State it starts in"},
            "previous": {"$ref": "#/components/schemas/Status"},
        },
    })
    spec["openapi"] = version
    spec["components"] = {
        "schemas": {"Status": {"type": "string", "enum": ["available", "sold"], "description": "Pet status"}},
        "parameters": {"Limit": {"name": "limit", "in": "query", "description": "Page size", "schema": {"type": "integer"}}},
    }
    spec["paths"]["/pets"]["post"]["parameters"] = [
        {"$ref": "#/components/parameters/Limit", "description": "Most pets to return"},
    ]
    params = _params(tmp_path, spec)
    assert {name: p["description"] for name, p in params.items()} == {
        "limit": "Most pets to return" if described else "Page size",
        "status": "State it starts in" if described else "Pet status",
        "previous": "Pet status",
    }
    assert params["limit"]["type"] == "int"
    assert params["status"]["choices"] == ["available", "sold"]


@pytest.mark.parametrize("version,applied", [("3.1.0", True), ("3.0.4", False)])
def test_keywords_beside_a_reference(tmp_path, version, applied):
    spec = _spec("http://unused", {
        "$ref": "#/components/schemas/Base",
        "required": ["name"],
        "properties": {
            "name": {"type": "string"},
            "status": {"$ref": "#/components/schemas/Status", "enum": ["available", "sold"]},
            "previous": {"$ref": "#/components/schemas/Status"},
            "owner": {"$ref": "#/components/schemas/Base", "readOnly": True},
        },
    })
    spec["openapi"] = version
    spec["components"]["schemas"]["Status"] = {"type": "string", "enum": ["available", "sold", "lost"]}
    spec["components"]["parameters"] = {"Limit": {"name": "limit", "in": "query", "schema": {"type": "integer"}}}
    # Only a schema can have more than a description beside its reference.
    spec["paths"]["/pets"]["post"]["parameters"] = [{"$ref": "#/components/parameters/Limit", "required": True}]
    params = _params(tmp_path, spec)
    assert {name: p["required"] for name, p in params.items()} == {
        "limit": False, "tag": True, **({"name": True, "status": False, "previous": False} if applied else {}),
    }
    if applied:
        assert params["status"]["choices"] == ["available", "sold"]
        assert params["previous"]["choices"] == ["available", "sold", "lost"]
