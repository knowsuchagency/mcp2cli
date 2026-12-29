"""Wire-level regression tests for schema conversion, references and output."""

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.request import Request, urlopen

import pytest

from conftest import CLI


def run(*args):
    result = subprocess.run([*CLI, *args], capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr
    return result


def echo(server, value, *options):
    return run("--mcp-stdio", server, *options, "echo", "--message", json.dumps(value))


@pytest.mark.parametrize("value,expected", [
    ([{"name": "Alice", "age": 30}, {"name": "Bob", "age": 25}],
     "[2]{age,name}:\n  30,Alice\n  25,Bob"),
    ({"status": "测试 — café", "count": 42}, "count: 42\nstatus: 测试 — café"),
])
def test_official_toon_encoder(mcp_test_server_cmd, value, expected):
    result = echo(mcp_test_server_cmd, value, "--toon")
    assert result.stdout.strip() == expected
    assert "TOON CLI" not in result.stderr


def test_toon_missing_falls_back_to_pretty_json(tmp_path, monkeypatch, mcp_test_server_cmd):
    monkeypatch.setenv("PATH", str(tmp_path))
    result = echo(mcp_test_server_cmd, {"a": 1}, "--toon", "--pretty")
    assert '  "a": 1' in result.stdout
    assert json.loads(result.stdout) == {"a": 1}
    assert "TOON CLI" in result.stderr


def test_toon_encoder_selection_and_utf8(tmp_path, monkeypatch, mcp_test_server_cmd):
    # Control the encoder process, not mcp2cli: test both discovery paths and
    # the boundary between arbitrary child process bytes and terminal output.
    def install(name, code):
        script = tmp_path / f"{name}.py"
        script.write_text("import sys\n" + code, encoding="utf-8")
        if os.name == "nt":
            (tmp_path / f"{name}.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n')
        else:
            exe = tmp_path / name
            exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
            exe.chmod(0o755)

    monkeypatch.setenv("PATH", str(tmp_path))
    install("npx", 'assert sys.argv[1:] == ["--no", "@toon-format/cli"]\nprint("via npx")')
    assert echo(mcp_test_server_cmd, {}, "--toon").stdout.strip() == "via npx"

    install("toon", 'sys.stderr.buffer.write(bytes([255]))\nsys.stdout.buffer.write(sys.stdin.buffer.read())')
    result = echo(mcp_test_server_cmd, {"name": "测试 — café"}, "--toon")
    assert "测试 — café" in result.stdout
    assert "TOON CLI" not in result.stderr

    for failure in ["sys.stdout.buffer.write(bytes([255]))", "sys.exit(1)"]:
        install("toon", failure)
        result = echo(mcp_test_server_cmd, {"a": 1}, "--toon")
        assert json.loads(result.stdout) == {"a": 1}
        assert "TOON CLI" in result.stderr


@pytest.mark.parametrize("value,head,expected", [
    ([1, 2, 3], 2, [1, 2]), ([1, 2], 10, [1, 2]), ([], 1, []), ({"a": 1}, 0, {"a": 1}),
])
def test_head_on_json_text(mcp_test_server_cmd, value, head, expected):
    result = echo(mcp_test_server_cmd, value, "--head", str(head), "--")
    assert json.loads(result.stdout) == expected


def test_global_option_values_do_not_become_tool_flags(mcp_test_server_cmd):
    result = run("--pretty", f"--mcp-stdio={mcp_test_server_cmd}",
                 "--env", "ONE=a", "--env", "TWO=b", "--", "deploy", "--env", "production")
    assert json.loads(result.stdout)["env"] == "production"
    bad = subprocess.run([*CLI, "--mcp-stdio", mcp_test_server_cmd, "--unknown", "deploy"],
                         capture_output=True, text=True, timeout=15)
    assert bad.returncode != 0 and "unknown" in bad.stderr


@pytest.fixture
def schema_server(tmp_path):
    """Expose arbitrary schemas and return the exact arguments sent over stdio."""
    server = tmp_path / "server.py"
    server.write_text(f"""
import json, sys
sys.path.insert(0, {str(Path(__file__).parent)!r})
from _mcp_fixture import handle

with open(sys.argv[1], encoding='utf-8') as f:
    tools = json.load(f)
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get('method') == 'tools/list':
        start = int((msg.get('params') or {{}}).get('cursor', 0))
        result = {{'tools': tools[start:start + 2]}}
        if start + 2 < len(tools):
            result['nextCursor'] = str(start + 2)
    elif msg.get('method') == 'tools/call':
        params = msg['params']
        if params['name'] == 'links':
            result = {{'content': [
                {{'type': 'text', 'text': 'see:'}},
                {{'type': 'resource_link', 'uri': 'probe://linked', 'name': 'linked-doc'}},
                {{'type': 'resource_link', 'uri': 'probe://unnamed'}},
            ]}}
        else:
            result = {{'content': [{{'type': 'text', 'text': json.dumps(params['arguments'])}}]}}
    else:
        response = handle(msg)
        if response:
            print(json.dumps(response), flush=True)
        continue
    print(json.dumps({{'jsonrpc': '2.0', 'id': msg['id'], 'result': result}}), flush=True)
""", encoding="utf-8")

    def serve(*names, properties=None, defs=None):
        spec = tmp_path / "tools.json"
        schema = {"type": "object", "properties": properties or {}, "$defs": defs or {}}
        spec.write_text(json.dumps([{"name": n, "inputSchema": schema} for n in names]))
        return ["--mcp-stdio", f'"{sys.executable}" "{server}" "{spec}"']

    return serve


def test_mixed_resource_links(schema_server):
    result = run(*schema_server("links"), "links")
    assert result.stdout.splitlines() == ["see:", "linked-doc: probe://linked", "probe://unnamed"]


def test_discovery_aliases_across_pages_independent_of_order(schema_server):
    expected = {"getUser": "get-user", "get_user": "get-user-3", "get_user_2": "get-user-2",
                "getHTTPResponse": "get-httpresponse", "already-kebab": "already-kebab"}
    for names in [expected, reversed(expected)]:
        rows = json.loads(run(*schema_server(*names), "--refresh", "--list", "--json").stdout)
        assert len(rows) == len(expected)
        assert {r["toolName"]: r["name"] for r in rows} == expected
    assert json.loads(run(*schema_server(), "--refresh", "--list", "--json").stdout) == []


def test_cache_ttl_changes_reuse_the_same_catalog(schema_server):
    # Explicit --list refreshes discovery; the implicit list reads the cache.
    options = ["--compact", "--json"]
    assert json.loads(run(*schema_server("first"), "--cache-ttl", "60", *options).stdout) == ["first"]
    source = schema_server("changed")
    assert json.loads(run(*source, "--cache-ttl", "3600", *options).stdout) == ["first"]
    assert json.loads(run(*source, "--refresh", *options).stdout) == ["changed"]


def test_typed_tool_arguments(schema_server):
    integer = {"type": "integer"}
    number = {"type": "number"}
    string = {"type": "string"}
    null = {"type": "null"}
    props = {
        "optional": {"oneOf": [null, integer]},
        "nullable": {"type": ["number", "null"]},
        "nested": {"anyOf": [{"anyOf": [integer, null]}, null]},
        "mixed": {"anyOf": [integer, string, null]},
        "blank": {"anyOf": [{"type": "string", "const": ""}, integer]},
        "amount": {"oneOf": [string, number]},
        "numeric": {"anyOf": [integer, number]},
        "explicit": {"type": "string", "anyOf": [number, null]},
        "other": {"anyOf": [string, {"type": "boolean"}]},
        "intEnum": {"enum": [1, 2]}, "floatEnum": {"enum": [1, 2.5]},
        "stringEnum": {"enum": ["1", "2"]}, "boolEnum": {"enum": [True, False]},
        "ids": {"type": "array", "items": {"type": ["integer", "null"]}},
        "numbers": {"type": "array", "items": number},
        "flags": {"type": "array", "items": {"type": "boolean"}},
        "single": {"type": "array"}, "array": {"type": "array"},
        "obj": {"anyOf": [{"type": "object"}, null]},
        "unknown": {}, "list": {}, "invalid": {}, "plain": {},
        "cache": {"type": "boolean"}, "no_cache": string,
    }
    source = schema_server("probe", properties=props)
    [row] = json.loads(run(*source, "--list", "--json").stdout)
    types = {p["name"]: p["type"] for p in row["parameters"]}
    assert types["mixed"] == "int|str"
    assert types["bool-enum"] == "str"
    result = run(*source, "probe", "--optional", "7", "--nullable", "3.14", "--nested", "6",
                 "--mixed", "42", "--blank=", "--amount", "2.5", "--numeric", "3.5",
                 "--explicit", "3", "--other", "false", "--int-enum", "2", "--float-enum", "2.5",
                 "--string-enum", "1", "--ids", "1,2", "--numbers", "1.5,2", "--flags", "true,false",
                 "--single", "not json", "--array", '["a,b","c"]', "--obj", '{"k":1}',
                 "--unknown", '{"k":2}', "--list", "[1,2]", "--invalid", "{oops", "--plain", "abc",
                 "--cache", "--no-cache", "x")
    assert json.loads(result.stdout) == {
        "optional": 7, "nullable": 3.14, "nested": 6, "mixed": 42, "blank": "", "amount": 2.5,
        "numeric": 3.5, "explicit": "3", "other": "false", "intEnum": 2, "floatEnum": 2.5,
        "stringEnum": "1", "ids": [1, 2], "numbers": [1.5, 2], "flags": [True, False],
        "single": ["not json"], "array": ["a,b", "c"], "obj": {"k": 1}, "unknown": {"k": 2},
        "list": [1, 2], "invalid": "{oops", "plain": "abc", "cache": True, "no_cache": "x",
    }
    result = run(*source, "probe", "--mixed", "abc", "--amount", "x", "--blank", "6", "--numeric", "3")
    assert json.loads(result.stdout) == {"mixed": "abc", "amount": "x", "blank": 6, "numeric": 3}
    bad = subprocess.run([*CLI, *source, "probe", "--numeric", "abc"], capture_output=True, text=True, timeout=15)
    assert bad.returncode != 0 and "--numeric" in bad.stderr


def test_tool_refs_and_nullable_metadata(schema_server):
    priority = {"$ref": "#/$defs/Priority"}
    node = {"$ref": "#/$defs/Node"}
    defs = {
        "Priority": {"enum": [1, 2, 3], "type": "integer"},
        "Color": {"enum": ["red", "blue"], "type": "string"},
        "Node": {"type": "object", "properties": {"child": node}},
        "D40": {"type": "string"},
    }
    # Expanding repeated references eagerly would create 2**40 leaves.
    for i in reversed(range(40)):
        ref = {"$ref": f"#/$defs/D{i + 1}"}
        defs[f"D{i}"] = {"type": "object", "properties": {"a": ref, "b": ref}}
    props = {
        "priority": priority,
        "priorities": {"anyOf": [{"type": "array", "items": priority}, {"type": "null"}]},
        "paint": {"$ref": "#/$defs/Color", "description": "Paint color"},
        "color": {"anyOf": [{"$ref": "#/$defs/Color"}, {"type": "null"}], "description": "Optional color"},
        "node": {**node, "properties": {"extra": {"type": "string"}}},
        "missing": {"$ref": "#/$defs/Missing", "description": "Unresolved"},
        "root": {"$ref": "#/$defs/D0"},
    }
    source = schema_server("probe", properties=props, defs=defs)
    [row] = json.loads(run(*source, "--list", "--json").stdout)
    params = {p["name"]: p for p in row["parameters"]}
    assert params["priority"]["type"] == "int"
    assert params["priority"]["choices"] == [1, 2, 3]
    assert params["paint"]["choices"] == params["color"]["choices"] == ["red", "blue"]
    assert params["paint"]["description"] == "Paint color"
    assert params["color"]["description"] == "Optional color"
    assert params["missing"]["description"] == "Unresolved"
    assert params["root"]["description"].endswith("(JSON object)")
    assert params["node"]["description"].endswith("(JSON object)")
    assert params["priorities"]["description"].endswith("(JSON array)")
    result = run(*source, "probe", "--priority", "2", "--priorities", "1,3", "--node", '{"child":{},"extra":"x"}')
    assert json.loads(result.stdout) == {"priority": 2, "priorities": [1, 3], "node": {"child": {}, "extra": "x"}}
    raw = json.loads(run(*source, "--schema", "probe").stdout)["inputSchema"]
    assert raw["$defs"] == defs and raw["properties"] == props


def test_list_items_show_and_check_their_choices(schema_server):
    source = schema_server("probe", properties={
        "colors": {"type": "array", "items": {"$ref": "#/$defs/Color"}},
        "sizes": {"type": "array", "items": {"type": "integer", "enum": [1, 2]}},
        "levels": {"type": "array", "items": {"enum": ["auto", 1]}},
        "gaps": {"type": "array", "items": {"anyOf": [{"$ref": "#/$defs/Color"}, {"type": "null"}]}},
        "mode": {"enum": ["fast", "safe"]},
        "hour": {"type": "integer", "enum": list(range(24))},
    }, defs={"Color": {"type": "string", "enum": ["red", "blue"]}})
    [row] = json.loads(run(*source, "--list", "--json").stdout)
    assert {p["name"]: p["choices"] for p in row["parameters"]} == {
        "colors": ["red", "blue"], "sizes": [1, 2], "levels": ["auto", 1], "gaps": ["red", "blue"],
        "mode": ["fast", "safe"], "hour": list(range(24)),
    }
    assert "colors (JSON array) [red blue]" in run(*source, "probe", "--help").stdout
    result = run(*source, "probe", "--colors", "blue,red", "--sizes", "2", "--levels", "auto,1", "--gaps", '["red",null]')
    assert json.loads(result.stdout) == {
        "colors": ["blue", "red"], "sizes": [2], "levels": ["auto", 1], "gaps": ["red", None],
    }
    for flag, value, message in [
        ("--colors", "red,green", "green (choose from red, blue)"),
        ("--sizes", "[1,3]", "3 (choose from 1, 2)"),
        ("--levels", "2", "2 (choose from auto, 1)"),
        ("--gaps", "green", "green (choose from red, blue)"),
        ("--mode", "slow", "slow (choose from fast, safe)"),
        ("--hour", "24", "24 (--help lists the 24 choices)"),
    ]:
        result = subprocess.run([*CLI, *source, "probe", flag, value], capture_output=True, encoding="utf-8", timeout=20)
        assert result.returncode != 0
        assert f"invalid choice for {flag}: {message}" in result.stderr


def test_openapi_pointer_decoding_and_diagnostics(tmp_path):
    methods = ["get", "post", "put", "patch", "delete", "options", "head", "trace"]
    missing = {"$ref": "#/nope"}
    paths = {"/x": {method: {
        "operationId": method, "responses": {"200": {"$ref": "#/unusedResponse"}},
        "callbacks": {"cb": {"$ref": "#/unusedCallback"}},
        "parameters": [missing, {"$ref": "other.yaml#/external"}],
    } for method in methods}}
    paths["/x"]["get"]["parameters"].extend([
        {"name": name, "in": "query", "schema": {"$ref": ref}}
        for name, ref in [("space", "#/components/Pet%20Dog"), ("literal", "#/components/Pet%2520Dog"),
                          ("scalar", "#/leaf/deeper"), ("cycle", "#/components/loop")]
    ])
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"openapi": "3.1.0", "paths": paths, "leaf": 42, "components": {
        "Pet Dog": {"type": "string"}, "Pet%20Dog": {"type": "integer"}, "loop": {"$ref": "#/components/loop"},
    }}))
    result = run("--spec", str(spec), "--list", "--json")
    assert result.stderr.count("#/nope") == result.stderr.count("#/leaf/deeper") == 1
    assert "unused" not in result.stderr and "external" not in result.stderr
    get = next(c for c in json.loads(result.stdout) if c["name"] == "get")
    assert {p["name"]: p["type"] for p in get["parameters"]} == {
        "space": "str", "literal": "int", "scalar": "str", "cycle": "str",
    }


def test_openapi_nullable_and_schemaless_inputs(tmp_path, petstore_server):
    props = {
        "$ref": {"type": "string"}, "count": {"$ref": "#/components/Id"},
        "tags": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
        "metadata": {"type": "object"}, "args": {},
    }
    operation = {
        "operationId": "createItem",
        "parameters": [{"name": "limit", "in": "query", "schema": {"anyOf": [{"type": "integer"}, {"type": "null"}]}}],
        "requestBody": {"content": {"application/json": {"schema": {"type": "object", "properties": props}}}},
    }
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"openapi": "3.1.0", "paths": {"/pets": {"post": operation}},
                                "components": {"Id": {"type": "integer"}}}))
    source = ["--spec", str(spec), "--base-url", f"{petstore_server}/api/v1"]
    result = run(*source, "--list", "--json")
    assert not result.stderr
    params = {p["name"]: p for p in json.loads(result.stdout)[0]["parameters"]}
    assert params["limit"]["type"] == "int"
    assert params["tags"]["description"].endswith("(JSON array)")
    result = run(*source, "create-item", "--limit", "5", "--tags", "a,b", "--count", "42",
                 "--metadata", '{"k":1}', "--args", '{"k":2}', "--$ref", "literal")
    pet = json.loads(result.stdout)
    pet_id = pet.pop("id")
    with urlopen(Request(f"{petstore_server}/api/v1/pets/{pet_id}", method="DELETE"), timeout=5):
        pass
    assert pet == {"tags": ["a", "b"], "count": 42, "metadata": {"k": 1}, "args": {"k": 2}, "$ref": "literal"}


def test_a_number_or_json_flag_sends_json(schema_server):
    integer = {"type": "integer"}
    string = {"type": "string"}
    integers = {"type": "array", "items": integer}
    source = schema_server("probe", properties={
        "ids": {"anyOf": [integer, integers]},
        "size": {"oneOf": [{"type": "number"}, {"type": "object"}, {"type": "null"}]},
        "limit": {"anyOf": [integer, {"$ref": "#/$defs/Range"}]},
        "key": {"anyOf": [integer, string, integers]},
        "text": {"anyOf": [integer, string]},
    }, defs={"Range": {"type": "object"}})
    result = run(*source, "probe", "--ids", "[1,2]", "--size", '{"w":1.5}', "--limit", '{"max":5}',
                 "--key", "[3]", "--text", "[4]")
    assert json.loads(result.stdout) == {
        "ids": [1, 2], "size": {"w": 1.5}, "limit": {"max": 5}, "key": [3], "text": "[4]",
    }
    result = run(*source, "probe", "--ids", "7", "--size", "2.5", "--limit", "5", "--key", "abc")
    assert json.loads(result.stdout) == {"ids": 7, "size": 2.5, "limit": 5, "key": "abc"}


def test_a_union_without_a_string_sends_no_text(schema_server):
    integer, boolean = {"type": "integer"}, {"type": "boolean"}
    source = schema_server("probe", properties={
        # zod writes z.union([z.number(), z.boolean()]) like retry.
        "retry": {"type": ["number", "boolean"]},
        "limit": {"anyOf": [integer, boolean, {"type": "null"}]},
        "ids": {"type": ["integer", "array", "null"], "items": integer},
        "text": {"anyOf": [boolean, integer, {"type": "string"}]},
        "name": {"type": ["integer", "string"]},
    })
    [row] = json.loads(run(*source, "--list", "--json").stdout)
    types = {p["name"]: p["type"] for p in row["parameters"]}
    assert (types["retry"], types["limit"], types["ids"]) == ("float|bool", "int|bool", "int|json")
    result = run(*source, "probe", "--retry", "3", "--limit", "true", "--ids", "[1,2]", "--text", "true", "--name", "7")
    assert json.loads(result.stdout) == {"retry": 3, "limit": True, "ids": [1, 2], "text": "true", "name": "7"}
    result = run(*source, "probe", "--retry", "false", "--limit", "5", "--ids", "7")
    assert json.loads(result.stdout) == {"retry": False, "limit": 5, "ids": 7}
    bad = subprocess.run([*CLI, *source, "probe", "--retry", "often"], capture_output=True, encoding="utf-8", timeout=20)
    assert bad.returncode != 0 and "--retry: expected number|bool" in bad.stderr


def test_a_boolean_or_json_flag_sends_a_boolean(schema_server):
    boolean = {"type": "boolean"}
    source = schema_server("probe", properties={
        # Pydantic writes a field of type bool | dict | None like cache.
        "cache": {"anyOf": [boolean, {"type": "object"}, {"type": "null"}]},
        "tags": {"type": ["boolean", "array"], "items": {"type": "string"}},
        "text": {"anyOf": [boolean, {"type": "object"}, {"type": "string"}]},
        "any": {"anyOf": [boolean, {"description": "anything"}]},
    })
    [row] = json.loads(run(*source, "--list", "--json").stdout)
    types = {p["name"]: p["type"] for p in row["parameters"]}
    assert types == {"cache": "bool|json", "tags": "bool|json", "text": "str", "any": "str"}
    result = run(*source, "probe", "--cache", "true", "--tags", "false", "--text", "true", "--any", "true")
    assert json.loads(result.stdout) == {"cache": True, "tags": False, "text": "true", "any": "true"}
    result = run(*source, "probe", "--cache", '{"ttl":5}', "--tags", '["a"]')
    assert json.loads(result.stdout) == {"cache": {"ttl": 5}, "tags": ["a"]}
    result = run(*source, "probe", "--cache", "null")
    assert json.loads(result.stdout) == {"cache": None}
