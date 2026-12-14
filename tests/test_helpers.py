"""Tests for helper functions and data structures."""

import argparse
import asyncio
import json
import shutil
import subprocess
import sys

import pytest

from mcp2cli import (
    ParamDef,
    CommandDef,
    _apply_head,
    _collect_openapi_params,
    _extract_content_parts,
    _find_toon_cli,
    _list_all_tools,
    _split_at_subcommand,
    _toon_encode,
    cache_key_for,
    coerce_value,
    extract_mcp_commands,
    extract_openapi_commands,
    load_cached,
    output_result,
    resolve_refs,
    save_cache,
    schema_type_to_python,
    to_kebab,
)


class TestSchemaTypeToPython:
    def test_integer(self):
        assert schema_type_to_python({"type": "integer"}) == (int, "")

    def test_number(self):
        assert schema_type_to_python({"type": "number"}) == (float, "")

    def test_boolean(self):
        assert schema_type_to_python({"type": "boolean"}) == (None, "")

    def test_string(self):
        assert schema_type_to_python({"type": "string"}) == (str, "")

    def test_array(self):
        py_type, suffix = schema_type_to_python({"type": "array"})
        assert py_type is str
        assert "JSON array" in suffix

    def test_object(self):
        py_type, suffix = schema_type_to_python({"type": "object"})
        assert py_type is str
        assert "JSON object" in suffix

    def test_missing_type(self):
        assert schema_type_to_python({}) == (str, "")

    def test_union_type_array_form(self):
        # JSON Schema allows "type": ["integer", "null"]
        assert schema_type_to_python({"type": ["integer", "null"]}) == (int, "")
        assert schema_type_to_python({"type": ["number", "null"]}) == (float, "")
        assert schema_type_to_python({"type": ["string", "null"]}) == (str, "")

    def test_missing_type_int_enum_inferred(self):
        # No "type" but a numeric enum: argparse must parse the flag as int or
        # it rejects the value against numeric choices.
        assert schema_type_to_python({"enum": [1, 2, 3]}) == (int, "")

    def test_missing_type_float_enum_inferred(self):
        assert schema_type_to_python({"enum": [0.5, 1.5]}) == (float, "")

    def test_missing_type_string_enum_stays_str(self):
        assert schema_type_to_python({"enum": ["a", "b"]}) == (str, "")

    def test_missing_type_bool_enum_not_inferred(self):
        # bool is a subclass of int; don't misread a bool enum as int
        assert schema_type_to_python({"enum": [True, False]}) == (str, "")

    # anyOf/oneOf unions with a numeric branch (#123)
    def test_numeric_only_union(self):
        assert schema_type_to_python(
            {"anyOf": [{"type": "integer"}, {"type": "null"}, {"type": "integer", "minimum": 5}]}
        ) == (int, "")
        assert schema_type_to_python({"oneOf": [{"type": "number"}, {"type": "null"}]}) == (float, "")

    def test_empty_string_or_integer_union(self):
        py_type, suffix = schema_type_to_python(
            {"anyOf": [{"type": "string", "const": ""}, {"type": "integer", "minimum": 1}]}
        )
        assert suffix == ""
        assert py_type("6") == 6 and isinstance(py_type("6"), int)
        assert py_type("") == ""

    def test_string_or_integer_union_keeps_strings(self):
        py_type, _ = schema_type_to_python({"anyOf": [{"type": "string"}, {"type": "integer"}]})
        assert py_type("42") == 42
        assert py_type("abc") == "abc"
        assert py_type.__name__ == "int|str"

    def test_string_or_number_union(self):
        py_type, _ = schema_type_to_python({"oneOf": [{"type": "string"}, {"type": "number"}]})
        assert py_type("2.5") == 2.5
        assert py_type("x") == "x"

    def test_integer_or_number_union(self):
        py_type, _ = schema_type_to_python({"anyOf": [{"type": "integer"}, {"type": "number"}]})
        assert py_type("3") == 3 and isinstance(py_type("3"), int)
        assert py_type("3.5") == 3.5
        with pytest.raises(ValueError):
            py_type("abc")

    def test_nested_union(self):
        py_type, _ = schema_type_to_python(
            {"anyOf": [{"anyOf": [{"type": "integer"}, {"type": "null"}]}, {"type": "null"}]}
        )
        assert py_type is int

    def test_non_numeric_union_stays_str(self):
        assert schema_type_to_python({"anyOf": [{"type": "string"}, {"type": "boolean"}]}) == (str, "")

    def test_top_level_type_wins_over_union(self):
        assert schema_type_to_python(
            {"type": "string", "anyOf": [{"type": "integer"}, {"type": "string"}]}
        ) == (str, "")


class TestCoerceValue:
    def test_none(self):
        assert coerce_value(None, {"type": "string"}) is None

    def test_integer(self):
        assert coerce_value("42", {"type": "integer"}) == 42

    def test_number(self):
        assert coerce_value("3.14", {"type": "number"}) == 3.14

    def test_union_type_array_form(self):
        # "type": ["integer", "null"] must still coerce to int
        assert coerce_value("42", {"type": ["integer", "null"]}) == 42
        assert coerce_value("3.14", {"type": ["number", "null"]}) == 3.14

    def test_array_items_union_type(self):
        schema = {
            "type": "array",
            "items": {"type": ["integer", "null"]},
        }
        assert coerce_value("1,2", schema) == [1, 2]

    def test_boolean(self):
        assert coerce_value(True, {"type": "boolean"}) is True

    def test_array_json(self):
        assert coerce_value('[1, 2, 3]', {"type": "array"}) == [1, 2, 3]

    def test_object_json(self):
        assert coerce_value('{"a": 1}', {"type": "object"}) == {"a": 1}

    def test_invalid_json_passthrough(self):
        # Non-JSON strings are now wrapped as single-element arrays for array type
        assert coerce_value("not json", {"type": "array"}) == ["not json"]

    def test_string(self):
        assert coerce_value("hello", {"type": "string"}) == "hello"

    def test_array_comma_separated(self):
        assert coerce_value("TO_DO,IN_PROGRESS", {"type": "array"}) == [
            "TO_DO",
            "IN_PROGRESS",
        ]

    def test_array_single_value(self):
        assert coerce_value("TO_DO", {"type": "array"}) == ["TO_DO"]

    def test_array_json_passthrough(self):
        assert coerce_value('["TO_DO","IN_PROGRESS"]', {"type": "array"}) == [
            "TO_DO",
            "IN_PROGRESS",
        ]

    def test_array_already_list(self):
        assert coerce_value(["a", "b"], {"type": "array"}) == ["a", "b"]

    def test_array_number_items(self):
        assert coerce_value(
            "1,2,3", {"type": "array", "items": {"type": "number"}}
        ) == [1.0, 2.0, 3.0]

    def test_array_integer_items(self):
        assert coerce_value(
            "1,2,3", {"type": "array", "items": {"type": "integer"}}
        ) == [1, 2, 3]

    def test_array_boolean_items(self):
        assert coerce_value(
            "true,false", {"type": "array", "items": {"type": "boolean"}}
        ) == [True, False]

    def test_non_array_unaffected(self):
        assert coerce_value("hello", {"type": "string"}) == "hello"

    def test_schemaless_json_object(self):
        """JSON object string is parsed when schema has no type."""
        assert coerce_value('{"key": "val"}', {}) == {"key": "val"}

    def test_schemaless_json_array(self):
        """JSON array string is parsed when schema has no type."""
        assert coerce_value('[1, 2, 3]', {}) == [1, 2, 3]

    def test_schemaless_plain_string(self):
        """Plain string stays a string when schema has no type."""
        assert coerce_value("hello", {}) == "hello"

    def test_schemaless_invalid_json(self):
        """String that looks like JSON but isn't stays as string."""
        assert coerce_value("{not valid json", {}) == "{not valid json"


class TestToKebab:
    def test_camel_case(self):
        assert to_kebab("findPetsByStatus") == "find-pets-by-status"

    def test_underscores(self):
        assert to_kebab("list_items") == "list-items"

    def test_already_kebab(self):
        assert to_kebab("list-items") == "list-items"

    def test_mixed(self):
        assert to_kebab("getHTTPResponse") == "get-httpresponse"


class TestOutputResult:
    def test_raw_string(self, capsys):
        output_result("hello", raw=True)
        assert capsys.readouterr().out.strip() == "hello"

    def test_raw_dict(self, capsys):
        output_result({"a": 1}, raw=True)
        assert json.loads(capsys.readouterr().out) == {"a": 1}

    def test_pretty_dict(self, capsys):
        output_result({"a": 1}, pretty=True)
        out = capsys.readouterr().out
        assert '"a": 1' in out
        assert "\n" in out  # indented

    def test_json_string_parsed(self, capsys):
        output_result('{"x": 2}', pretty=True)
        out = capsys.readouterr().out
        assert '"x": 2' in out

    def test_non_json_string(self, capsys):
        output_result("plain text", pretty=True)
        assert capsys.readouterr().out.strip() == "plain text"

    def test_toon_flag_with_cli(self, capsys, monkeypatch):
        """--toon encodes output as TOON when the CLI is available."""
        def fake_toon_encode(json_str):
            data = json.loads(json_str)
            # Simulate TOON output for a simple uniform array
            return "name: Alice\nage: 30\n"

        monkeypatch.setattr("mcp2cli._toon_encode", fake_toon_encode)
        output_result({"name": "Alice", "age": 30}, toon=True)
        out = capsys.readouterr().out
        assert "Alice" in out
        assert "{" not in out  # should NOT be JSON

    def test_toon_flag_fallback_when_unavailable(self, capsys, monkeypatch):
        """--toon falls back to JSON with a warning when the CLI is missing."""
        monkeypatch.setattr("mcp2cli._toon_encode", lambda s: None)
        output_result({"a": 1}, toon=True, pretty=True)
        captured = capsys.readouterr()
        assert '"a": 1' in captured.out  # fell back to JSON
        assert "TOON CLI" in captured.err  # printed warning

    def test_head_truncates_list(self, capsys):
        output_result([{"a": 1}, {"a": 2}, {"a": 3}], head=2, pretty=True)
        out = json.loads(capsys.readouterr().out)
        assert len(out) == 2

    def test_head_dict_passthrough(self, capsys):
        """--head on a dict passes through unchanged."""
        output_result({"a": 1, "b": 2}, head=1, pretty=True)
        out = json.loads(capsys.readouterr().out)
        assert out == {"a": 1, "b": 2}

class TestApplyHead:
    def test_list_truncation(self):
        assert _apply_head([1, 2, 3, 4, 5], 3) == [1, 2, 3]

    def test_dict_passthrough(self):
        d = {"a": 1}
        assert _apply_head(d, 2) is d

    def test_empty_list(self):
        assert _apply_head([], 5) == []

    def test_head_larger_than_list(self):
        assert _apply_head([1, 2], 10) == [1, 2]


def _require_toon_cli(cli):
    if cli is None:
        pytest.skip("Install @toon-format/cli to run encoder integration tests")
    try:
        probe = subprocess.run(
            cli, input=b'{"probe":"ok"}', capture_output=True, timeout=10,
        )
    except FileNotFoundError:
        pytest.skip("Install a runnable TOON CLI to run encoder integration tests")
    except subprocess.TimeoutExpired:
        pytest.fail("TOON encoding probe exceeded 10 seconds")
    if probe.returncode != 0:
        diagnostic = probe.stderr.decode("utf-8", errors="replace")
        if cli[:3] == ("npx", "--no", "@toon-format/cli") and (
            "canceled due to missing packages" in diagnostic
            or "ENOTCACHED" in diagnostic
        ):
            pytest.skip("Install @toon-format/cli locally to enable npx integration tests")
        pytest.fail(f"TOON encoding probe exited {probe.returncode}: {diagnostic}")
    try:
        output = probe.stdout.decode("utf-8")
    except UnicodeDecodeError:
        pytest.fail("TOON encoding probe must produce UTF-8 output")
    assert output.strip() == "probe: ok"
    return cli


@pytest.fixture(scope="module")
def installed_toon_cli():
    return _require_toon_cli(_find_toon_cli())


class TestToonProbe:
    @pytest.mark.parametrize("cli", [("toon",), ("npx", "--no", "@toon-format/cli")])
    def test_probes_encoding_with_selected_command(self, monkeypatch, cli):
        def run(command, **kwargs):
            if "--version" in command:
                return subprocess.CompletedProcess(command, 1, b"", b"unsupported option")
            assert command == cli
            assert kwargs == {"input": b'{"probe":"ok"}', "capture_output": True, "timeout": 10}
            return subprocess.CompletedProcess(command, 0, b"probe: ok\n", b"")

        monkeypatch.setattr(subprocess, "run", run)
        assert _require_toon_cli(cli) == cli

    def test_missing_command_skips(self):
        with pytest.raises(pytest.skip.Exception):
            _require_toon_cli(None)

    @pytest.mark.parametrize("error, outcome", [
        (FileNotFoundError(), pytest.skip.Exception),
        (subprocess.TimeoutExpired("toon", 10), pytest.fail.Exception),
    ])
    def test_process_errors(self, monkeypatch, error, outcome):
        def run(*args, **kwargs):
            raise error

        monkeypatch.setattr(subprocess, "run", run)
        with pytest.raises(outcome):
            _require_toon_cli(("toon",))

    def test_missing_npx_package_skips(self, monkeypatch):
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 1, b"", b'npm error npx canceled due to missing packages and no YES option',
        ))
        with pytest.raises(pytest.skip.Exception):
            _require_toon_cli(("npx", "--no", "@toon-format/cli"))

    @pytest.mark.parametrize("cli", [("toon",), ("npx", "--no", "@toon-format/cli")])
    @pytest.mark.parametrize("code, stdout, stderr", [
        (1, b"", b"encoder failed"),
        (0, b"\xff", b""),
    ])
    def test_encoder_errors_fail(self, monkeypatch, cli, code, stdout, stderr):
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
            a[0], code, stdout, stderr,
        ))
        with pytest.raises(pytest.fail.Exception):
            _require_toon_cli(cli)


class TestToonEncode:
    def test_find_toon_cli_prefers_installed_binary(self, monkeypatch):
        """A real `toon` on PATH is used directly, without involving npx."""
        monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
        assert _find_toon_cli() == ("toon",)

    def test_find_toon_cli_npx(self, monkeypatch):
        """Falls back to npx when the toon binary isn't in PATH.

        The npx form must pass --no: without it npx silently downloads the
        package from the registry mid-command, so --toon becomes a multi-second
        network fetch racing _toon_encode's timeout.
        """
        monkeypatch.setattr(
            shutil, "which", lambda cmd: None if cmd == "toon" else f"/usr/bin/{cmd}"
        )
        assert _find_toon_cli() == ("npx", "--no", "@toon-format/cli")

    def test_find_toon_cli_absent(self, monkeypatch):
        """No toon binary and no npx means no TOON support."""
        monkeypatch.setattr(shutil, "which", lambda cmd: None)
        assert _find_toon_cli() is None

    def test_toon_encode_uniform_array(self, installed_toon_cli):
        """TOON CLI encodes a uniform array into tabular format."""
        data = json.dumps([
            {"name": "Alice", "age": 30},
            {"name": "Bob", "age": 25},
        ])
        result = _toon_encode(data)
        assert result is not None
        assert "Alice" in result
        assert "Bob" in result
        # Should NOT look like JSON (TOON uses {fields} in headers, so check for JSON-specific patterns)
        assert '"name"' not in result

    def test_toon_encode_single_object(self, installed_toon_cli):
        """TOON CLI encodes a single object in YAML-like format."""
        data = json.dumps({"status": "ok", "count": 42})
        result = _toon_encode(data)
        assert result is not None
        assert "ok" in result
        assert "42" in result

    def test_toon_encode_decodes_utf8_output(self, monkeypatch):
        """Decode UTF-8 independently of the console code page."""
        monkeypatch.setattr(
            "mcp2cli._find_toon_cli",
            lambda: (
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'\\xe2\\x80\\x94')",
            ),
        )
        assert _toon_encode("{}") == "—"

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    def test_toon_invalid_utf8_does_not_raise(self, monkeypatch, stream):
        monkeypatch.setattr(
            "mcp2cli._find_toon_cli",
            lambda: (
                sys.executable, "-c",
                f"import sys; sys.{stream}.buffer.write(bytes([255]))",
            ),
        )
        result = _toon_encode("{}")
        assert result == (None if stream == "stdout" else "")

    def test_toon_input_is_utf8(self, monkeypatch):
        monkeypatch.setattr(
            "mcp2cli._find_toon_cli",
            lambda: (sys.executable, "-c",
                     "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"),
        )
        data = json.dumps({"name": "测试 — café"}, ensure_ascii=False)
        assert _toon_encode(data) == data


class TestCaching:
    def test_roundtrip(self, tmp_path, monkeypatch):
        import mcp2cli

        monkeypatch.setattr(mcp2cli, "CACHE_DIR", tmp_path)
        data = {"foo": "bar"}
        save_cache("testkey", data)
        assert load_cached("testkey", 3600) == data

    def test_expired(self, tmp_path, monkeypatch):
        import mcp2cli
        import time

        monkeypatch.setattr(mcp2cli, "CACHE_DIR", tmp_path)
        save_cache("testkey", {"a": 1})
        # Set mtime in the past
        cache_file = tmp_path / "testkey.json"
        import os

        old_time = time.time() - 7200
        os.utime(cache_file, (old_time, old_time))
        assert load_cached("testkey", 3600) is None

    def test_missing(self, tmp_path, monkeypatch):
        import mcp2cli

        monkeypatch.setattr(mcp2cli, "CACHE_DIR", tmp_path)
        assert load_cached("nonexistent", 3600) is None

    def test_cache_key_deterministic(self):
        config = {"url": "https://example.com/spec.json"}
        k1 = cache_key_for(config)
        k2 = cache_key_for(config)
        assert k1 == k2

    def test_cache_key_different(self):
        k1 = cache_key_for({"url": "https://example.com/a.json"})
        k2 = cache_key_for({"url": "https://example.com/b.json"})
        assert k1 != k2

    def test_cache_key_ignores_excluded_fields(self):
        k1 = cache_key_for({"url": "https://example.com/spec.json", "cache_ttl": 60})
        k2 = cache_key_for({"url": "https://example.com/spec.json", "cache_ttl": 3600})
        assert k1 == k2


class TestResolveRefs:
    def test_simple_ref(self, petstore_spec_with_refs):
        resolved = resolve_refs(petstore_spec_with_refs)
        params = resolved["paths"]["/pets"]["get"]["parameters"]
        assert len(params) == 1
        assert params[0]["name"] == "limit"
        assert "$ref" not in params[0]

    def test_no_refs_unchanged(self, petstore_spec):
        resolved = resolve_refs(petstore_spec)
        assert resolved["paths"]["/pets"]["get"]["operationId"] == "listPets"

    def test_circular_ref_safe(self):
        spec = {
            "paths": {
                "/x": {
                    "post": {
                        "requestBody": {"$ref": "#/components/requestBodies/A"},
                    }
                }
            },
            "components": {
                "requestBodies": {
                    "A": {"$ref": "#/components/requestBodies/B"},
                    "B": {"$ref": "#/components/requestBodies/A"},
                }
            },
        }
        resolved = resolve_refs(spec)
        # Should not infinite loop — returns node with $ref intact
        assert "$ref" in resolved["paths"]["/x"]["post"]["requestBody"]

    def test_operation_responses_left_unresolved(self):
        spec = {
            "paths": {
                "/x": {
                    "get": {
                        "parameters": [{"$ref": "#/components/parameters/P"}],
                        "responses": {"200": {"$ref": "#/components/responses/R"}},
                    }
                }
            },
            "components": {
                "parameters": {"P": {"name": "p", "in": "query"}},
                "responses": {"R": {"description": "ok"}},
            },
        }
        op = resolve_refs(spec)["paths"]["/x"]["get"]
        assert op["parameters"][0]["name"] == "p"
        assert op["responses"]["200"] == {"$ref": "#/components/responses/R"}

    def test_responses_and_callbacks_left_unresolved_for_every_method(self):
        ref = {"$ref": "#/components/responses/R"}
        spec = {
            "paths": {
                "/x": {
                    "options": {"responses": {"200": ref}},
                    "post": {
                        "responses": {"200": ref},
                        "callbacks": {"cb": {"$ref": "#/components/callbacks/C"}},
                    },
                }
            },
            "components": {
                "responses": {"R": {"description": "ok"}},
                "callbacks": {"C": {"{$request.body#/url}": {}}},
            },
        }
        item = resolve_refs(spec)["paths"]["/x"]
        assert item["options"]["responses"]["200"] == ref
        assert item["post"]["responses"]["200"] == ref
        assert item["post"]["callbacks"]["cb"] == {"$ref": "#/components/callbacks/C"}


class TestExtractOpenAPICommands:
    def test_command_count(self, petstore_spec):
        cmds = extract_openapi_commands(petstore_spec)
        # listPets, createPet, getPet, deletePet, updatePet
        assert len(cmds) == 5

    def test_command_names(self, petstore_spec):
        cmds = extract_openapi_commands(petstore_spec)
        names = {c.name for c in cmds}
        assert "list-pets" in names
        assert "create-pet" in names
        assert "get-pet" in names
        assert "delete-pet" in names
        assert "update-pet" in names

    def test_list_pets_params(self, petstore_spec):
        cmds = extract_openapi_commands(petstore_spec)
        list_pets = next(c for c in cmds if c.name == "list-pets")
        assert list_pets.method == "get"
        assert list_pets.path == "/pets"
        param_names = {p.name for p in list_pets.params}
        assert "limit" in param_names
        assert "status" in param_names

    def test_create_pet_body(self, petstore_spec):
        cmds = extract_openapi_commands(petstore_spec)
        create = next(c for c in cmds if c.name == "create-pet")
        assert create.has_body
        assert create.method == "post"
        body_params = [p for p in create.params if p.location == "body"]
        assert len(body_params) == 3  # name, tag, age

    def test_path_param(self, petstore_spec):
        cmds = extract_openapi_commands(petstore_spec)
        get_pet = next(c for c in cmds if c.name == "get-pet")
        path_params = [p for p in get_pet.params if p.location == "path"]
        assert len(path_params) == 1
        assert path_params[0].original_name == "petId"

    def test_enum_choices(self, petstore_spec):
        cmds = extract_openapi_commands(petstore_spec)
        list_pets = next(c for c in cmds if c.name == "list-pets")
        status_param = next(p for p in list_pets.params if p.name == "status")
        assert status_param.choices == ["available", "pending", "sold"]

    def test_schema_preserved_on_params(self, petstore_spec):
        """Extracted OpenAPI commands preserve schema on ParamDef."""
        cmds = extract_openapi_commands(petstore_spec)
        create = next(c for c in cmds if c.name == "create-pet")
        name_param = next(p for p in create.params if p.original_name == "name")
        assert name_param.schema.get("type") == "string"
        age_param = next(p for p in create.params if p.original_name == "age")
        assert age_param.schema.get("type") == "integer"
        # Query param schema
        list_pets = next(c for c in cmds if c.name == "list-pets")
        limit_param = next(p for p in list_pets.params if p.original_name == "limit")
        assert limit_param.schema.get("type") == "integer"

    def test_nullable_anyof_params(self):
        """FastAPI emits OpenAPI 3.1 Optional params as anyOf [T, null]."""
        spec = {
            "openapi": "3.1.0",
            "paths": {
                "/items": {
                    "post": {
                        "operationId": "createItem",
                        "parameters": [
                            {
                                "name": "limit",
                                "in": "query",
                                "schema": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                            }
                        ],
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "tags": {
                                                "anyOf": [
                                                    {"type": "array", "items": {"type": "string"}},
                                                    {"type": "null"},
                                                ]
                                            }
                                        },
                                    }
                                }
                            }
                        },
                    }
                }
            },
        }
        cmd = extract_openapi_commands(spec)[0]
        limit = next(p for p in cmd.params if p.original_name == "limit")
        tags = next(p for p in cmd.params if p.original_name == "tags")
        assert limit.python_type is int
        assert coerce_value("5", limit.schema) == 5
        assert tags.description.endswith("(JSON array)")
        assert coerce_value("a,b", tags.schema) == ["a", "b"]


class TestExtractMCPCommands:
    def test_basic(self):
        tools = [
            {
                "name": "echo",
                "description": "Echo back",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string", "description": "Msg"},
                    },
                    "required": ["message"],
                },
            }
        ]
        cmds = extract_mcp_commands(tools)
        assert len(cmds) == 1
        assert cmds[0].name == "echo"
        assert cmds[0].tool_name == "echo"
        assert len(cmds[0].params) == 1
        assert cmds[0].params[0].required

    def test_underscore_to_kebab(self):
        tools = [
            {
                "name": "list_items",
                "description": "List",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]
        cmds = extract_mcp_commands(tools)
        assert cmds[0].name == "list-items"
        assert cmds[0].tool_name == "list_items"

    def test_kebab_collision_deduplicated(self):
        """get_user + getUser both kebab to get-user; argparse would raise
        'conflicting subparser' and brick the CLI. Names must be unique while
        tool_name keeps the original wire name."""
        tools = [
            {"name": "get_user", "description": "snake", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "getUser", "description": "camel", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "get-user", "description": "kebab", "inputSchema": {"type": "object", "properties": {}}},
        ]
        cmds = extract_mcp_commands(tools)
        names = [c.name for c in cmds]
        assert len(set(names)) == 3
        assert [c.tool_name for c in cmds] == ["get_user", "getUser", "get-user"]

    def test_collision_aliases_are_stable_and_preserve_natural_names(self):
        tools = [
            {"name": "get_user", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "getUser", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "get_user_2", "inputSchema": {"type": "object", "properties": {}}},
        ]
        first = {cmd.tool_name: cmd.name for cmd in extract_mcp_commands(tools)}
        reordered = {
            cmd.tool_name: cmd.name for cmd in extract_mcp_commands(list(reversed(tools)))
        }
        assert first == reordered
        assert first["get_user_2"] == "get-user-2"

    # Pydantic (FastMCP, the official SDK's MCPServer) writes Optional[T] as
    # {"anyOf": [{T}, {"type": "null"}]} with no top-level "type".
    @pytest.mark.parametrize(
        "prop, raw, py_type, suffix, expected",
        [
            (
                {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
                "a,b", str, " (JSON array)", ["a", "b"],
            ),
            (
                {"anyOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "null"}]},
                "1,2", str, " (JSON array)", [1, 2],
            ),
            ({"anyOf": [{"type": "integer"}, {"type": "null"}]}, "3", int, "", 3),
            ({"anyOf": [{"type": "number"}, {"type": "null"}]}, "2.5", float, "", 2.5),
            ({"anyOf": [{"type": "null"}, {"type": "integer"}]}, "3", int, "", 3),
            ({"oneOf": [{"type": "integer"}, {"type": "null"}]}, "3", int, "", 3),
            (
                {"anyOf": [{"type": "object"}, {"type": "null"}]},
                '{"k": 1}', str, " (JSON object)", {"k": 1},
            ),
        ],
        ids=["str-array", "int-array", "integer", "number", "null-first", "oneOf", "object"],
    )
    def test_nullable_anyof_keeps_type(self, prop, raw, py_type, suffix, expected):
        prop = {**prop, "default": None, "title": "X"}
        tools = [{"name": "t", "inputSchema": {"type": "object", "properties": {"x": prop}}}]
        p = extract_mcp_commands(tools)[0].params[0]
        assert p.python_type is py_type
        assert p.description == "x" + suffix
        assert coerce_value(raw, p.schema) == expected

    def test_nullable_anyof_boolean_is_flag(self):
        prop = {"anyOf": [{"type": "boolean"}, {"type": "null"}], "default": None}
        tools = [{"name": "t", "inputSchema": {"type": "object", "properties": {"v": prop}}}]
        p = extract_mcp_commands(tools)[0].params[0]
        assert p.python_type is None  # store_true, like a plain boolean
        assert coerce_value(True, p.schema) is True

    def test_nullable_anyof_keeps_outer_description_and_enum(self):
        prop = {
            "anyOf": [{"type": "string", "enum": ["asc", "desc"]}, {"type": "null"}],
            "description": "Sort order",
            "default": None,
        }
        tools = [{"name": "t", "inputSchema": {"type": "object", "properties": {"o": prop}}}]
        p = extract_mcp_commands(tools)[0].params[0]
        assert p.description == "Sort order"
        assert p.choices == ["asc", "desc"]

    @pytest.mark.parametrize(
        "prop",
        [
            # A real union: which branch applies is ambiguous, so leave it alone.
            {"anyOf": [{"type": "integer"}, {"type": "string"}, {"type": "null"}]},
            {"anyOf": [{"type": "integer"}, {"type": "string"}]},
            # A top-level "type" already wins.
            {"type": "string", "anyOf": [{"format": "date"}, {"type": "null"}]},
        ],
        ids=["wide-union", "no-null", "top-level-type"],
    )
    def test_other_unions_unchanged(self, prop):
        tools = [{"name": "t", "inputSchema": {"type": "object", "properties": {"x": prop}}}]
        p = extract_mcp_commands(tools)[0].params[0]
        assert p.schema == prop
        if "type" in prop:
            assert p.python_type is str  # a top-level "type" still wins
        else:
            # A wider union with a numeric branch sends numbers as numbers and
            # keeps anything else as a string (#123).
            assert p.python_type("7") == 7
            assert p.python_type("abc") == "abc"


class TestExtractMCPCommandsRefs:
    """Pydantic-based servers (FastMCP, the official SDK) put enums and nested
    models in $defs and reference them with $ref."""

    def _param(self, prop, defs):
        tools = [
            {
                "name": "t",
                "inputSchema": {
                    "type": "object",
                    "$defs": defs,
                    "properties": {"p": prop},
                },
            }
        ]
        [cmd] = extract_mcp_commands(tools)
        [param] = cmd.params
        return param

    def test_int_enum_ref_keeps_type_and_choices(self):
        param = self._param(
            {"$ref": "#/$defs/Priority"},
            {"Priority": {"enum": [1, 2, 3], "title": "Priority", "type": "integer"}},
        )
        assert param.python_type is int
        assert param.choices == [1, 2, 3]
        assert coerce_value(param.python_type("2"), param.schema) == 2

    def test_ref_keeps_sibling_description(self):
        param = self._param(
            {"$ref": "#/$defs/Color", "description": "Paint color"},
            {"Color": {"enum": ["red", "blue"], "type": "string"}},
        )
        assert param.choices == ["red", "blue"]
        assert param.description == "Paint color"

    def test_optional_enum_ref(self):
        param = self._param(
            {"anyOf": [{"$ref": "#/$defs/Color"}, {"type": "null"}], "default": None},
            {"Color": {"enum": ["red", "blue"], "type": "string"}},
        )
        assert param.python_type is str
        assert param.choices == ["red", "blue"]

    def test_nested_model_ref_is_a_json_object(self):
        param = self._param(
            {"$ref": "#/$defs/Address"},
            {"Address": {"type": "object", "properties": {"city": {"type": "string"}}}},
        )
        assert param.description.endswith("(JSON object)")
        assert coerce_value('{"city": "Oslo"}', param.schema) == {"city": "Oslo"}

    def test_array_of_int_enum_refs(self):
        param = self._param(
            {"type": "array", "items": {"$ref": "#/$defs/Priority"}},
            {"Priority": {"enum": [1, 2, 3], "type": "integer"}},
        )
        assert coerce_value("1,3", param.schema) == [1, 3]

    def test_dangling_ref_is_left_alone(self):
        param = self._param({"$ref": "#/$defs/Missing", "description": "d"}, {})
        assert param.schema == {"$ref": "#/$defs/Missing", "description": "d"}

    def test_self_referencing_model_does_not_loop(self):
        param = self._param(
            {"$ref": "#/$defs/Node"},
            {
                "Node": {
                    "type": "object",
                    "properties": {"child": {"$ref": "#/$defs/Node"}},
                }
            },
        )
        assert param.schema["type"] == "object"

    def test_sibling_properties_merge_with_the_definition(self):
        param = self._param(
            {
                "$ref": "#/$defs/Base",
                "properties": {"extra": {"type": "string"}},
                "required": ["extra"],
            },
            {
                "Base": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}},
                    "required": ["id"],
                }
            },
        )
        assert set(param.schema["properties"]) == {"id", "extra"}
        assert param.schema["required"] == ["id", "extra"]

    def test_defs_section_is_left_as_is(self):
        from mcp2cli import _inline_schema_refs

        defs = {
            "A": {"type": "object", "properties": {"b": {"$ref": "#/$defs/B"}}},
            "B": {"type": "string"},
        }
        schema = {"type": "object", "$defs": defs, "properties": {}}
        assert _inline_schema_refs(schema)["$defs"] == defs

    def test_repeated_refs_are_resolved_once(self):
        from mcp2cli import _inline_schema_refs

        # D0 has two fields of type D1, D1 two of type D2, and so on. Expanding
        # every ref separately would build 2**40 copies of the innermost type.
        depth = 40
        defs = {f"D{depth}": {"type": "string"}}
        for i in range(depth):
            ref = {"$ref": f"#/$defs/D{i + 1}"}
            defs[f"D{i}"] = {"type": "object", "properties": {"a": ref, "b": ref}}
        schema = {
            "type": "object",
            "$defs": defs,
            "properties": {"root": {"$ref": "#/$defs/D0"}},
        }
        node = _inline_schema_refs(schema)["properties"]["root"]
        for _ in range(depth):
            assert node["properties"]["a"] is node["properties"]["b"]
            node = node["properties"]["a"]
        assert node == {"type": "string"}


class TestBuildArgparseReservedFlags:
    """A tool property named help/stdin used to raise 'conflicting option
    string' during parser build, killing every command on that server."""

    def _build(self, props):
        from mcp2cli import build_argparse

        tools = [
            {
                "name": "weird",
                "description": "reserved props",
                "inputSchema": {"type": "object", "properties": props},
            }
        ]
        pre = argparse.ArgumentParser(add_help=False)
        return build_argparse(extract_mcp_commands(tools), pre)

    def test_numeric_union_parses_to_number(self):
        # #123: anyOf [{"type": "string", "const": ""}, {"type": "integer"}]
        parser = self._build(
            {
                "precision": {
                    "anyOf": [{"type": "string", "const": ""}, {"type": "integer", "minimum": 1}]
                },
                "id": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
            }
        )
        args = parser.parse_args(["weird", "--precision", "6", "--id", "abc"])
        assert args.precision == 6 and isinstance(args.precision, int)
        assert args.id == "abc"

    def test_help_property_does_not_brick_parser(self):
        parser = self._build({"help": {"type": "string"}})
        args = parser.parse_args(["weird", "--arg-help", "h1"])
        assert args.arg_help == "h1"

    def test_stdin_property_has_distinct_destination(self):
        parser = self._build({"stdin": {"type": "string"}})
        args = parser.parse_args(["weird", "--arg-stdin", "s1"])
        assert args.stdin is False
        assert args.arg_stdin == "s1"

        stdin_args = parser.parse_args(["weird", "--stdin"])
        assert stdin_args.stdin is True
        assert stdin_args.arg_stdin is None

    def test_boolean_stdin_property_does_not_trigger_stdin_mode(self):
        parser = self._build({"stdin": {"type": "boolean"}})
        args = parser.parse_args(["weird", "--arg-stdin"])
        assert args.stdin is False
        assert args.arg_stdin is True

    def test_reserved_alias_does_not_shadow_natural_property(self):
        parser = self._build(
            {
                "help": {"type": "string"},
                "arg_help": {"type": "string"},
            }
        )
        args = parser.parse_args(
            ["weird", "--arg-help-2", "reserved", "--arg-help", "natural"]
        )
        assert args.arg_help_2 == "reserved"
        assert args.arg_help == "natural"


class TestBuildArgparseBooleanFlags:
    """A boolean parameter must be sendable as false as well as true."""

    def _build(self, props):
        from mcp2cli import build_argparse

        tools = [{"name": "t", "inputSchema": {"type": "object", "properties": props}}]
        pre = argparse.ArgumentParser(add_help=False)
        return build_argparse(extract_mcp_commands(tools), pre)

    def test_no_flag_sends_false(self):
        parser = self._build({"recursive": {"type": "boolean", "default": True}})
        assert parser.parse_args(["t", "--no-recursive"]).recursive is False
        assert parser.parse_args(["t", "--recursive"]).recursive is True
        assert parser.parse_args(["t"]).recursive is None

    def test_existing_no_property_keeps_its_flag(self):
        # A real `no-cache` property owns `--no-cache`; the `cache` boolean
        # then stays a plain on-switch instead of failing the parser build.
        parser = self._build(
            {"cache": {"type": "boolean"}, "no-cache": {"type": "string"}}
        )
        args = parser.parse_args(["t", "--cache", "--no-cache", "x"])
        assert args.cache is True
        assert getattr(args, "no_cache") == "x"


class TestSplitAtSubcommand:
    """Tests for _split_at_subcommand() — GH #15."""

    @staticmethod
    def _pre():
        """Build a pre-parser with representative global options."""
        pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        pre.add_argument("--spec", default=None)
        pre.add_argument("--mcp", default=None)
        pre.add_argument("--env", action="append", default=[])
        pre.add_argument("--pretty", action="store_true")
        pre.add_argument("--refresh", action="store_true")
        pre.add_argument("--cache-ttl", type=int, default=3600)
        pre.add_argument("--auth-header", action="append", default=[])
        pre.add_argument("--version", action="version", version="test")
        return pre

    def test_basic_split(self):
        g, t = _split_at_subcommand(
            ["--mcp", "http://server", "my-tool", "--env", "prod"], self._pre()
        )
        assert g == ["--mcp", "http://server"]
        assert t == ["my-tool", "--env", "prod"]

    def test_no_subcommand(self):
        g, t = _split_at_subcommand(
            ["--mcp", "http://server", "--pretty"], self._pre()
        )
        assert g == ["--mcp", "http://server", "--pretty"]
        assert t == []

    def test_boolean_flag_before_subcommand(self):
        g, t = _split_at_subcommand(
            ["--pretty", "--mcp", "http://server", "tool"], self._pre()
        )
        assert g == ["--pretty", "--mcp", "http://server"]
        assert t == ["tool"]

    def test_append_option_repeated(self):
        g, t = _split_at_subcommand(
            ["--env", "FOO=BAR", "--env", "BAZ=QUX", "tool"], self._pre()
        )
        assert g == ["--env", "FOO=BAR", "--env", "BAZ=QUX"]
        assert t == ["tool"]

    def test_double_dash_separator(self):
        g, t = _split_at_subcommand(
            ["--mcp", "http://server", "--", "tool", "--env", "x"], self._pre()
        )
        assert g == ["--mcp", "http://server"]
        assert t == ["tool", "--env", "x"]

    def test_equals_form(self):
        g, t = _split_at_subcommand(["--mcp=http://server", "tool"], self._pre())
        assert g == ["--mcp=http://server"]
        assert t == ["tool"]

    def test_unknown_option_before_subcommand(self):
        g, t = _split_at_subcommand(["--unknown", "tool"], self._pre())
        assert g == ["--unknown"]
        assert t == ["tool"]

    def test_empty_argv(self):
        g, t = _split_at_subcommand([], self._pre())
        assert g == []
        assert t == []

    def test_value_not_treated_as_subcommand(self):
        g, t = _split_at_subcommand(["--mcp", "http://server"], self._pre())
        assert g == ["--mcp", "http://server"]
        assert t == []

    def test_tool_env_preserved(self):
        """Tool --env must not end up in the global portion."""
        g, t = _split_at_subcommand(
            ["--mcp", "http://s", "deploy", "--env", "production"], self._pre()
        )
        assert g == ["--mcp", "http://s"]
        assert t == ["deploy", "--env", "production"]

    def test_head_value_not_treated_as_subcommand(self):
        """--head's numeric value should not be mistaken for a subcommand."""
        pre = self._pre()
        pre.add_argument("--head", type=int, default=None)
        g, t = _split_at_subcommand(
            ["--mcp", "http://s", "--head", "5", "my-tool"], pre
        )
        assert g == ["--mcp", "http://s", "--head", "5"]
        assert t == ["my-tool"]


class TestCollectOpenAPIParams:
    def test_body_params_coerced_object(self):
        """Body params with object schema get JSON-parsed."""
        cmd = CommandDef(
            name="create-item",
            method="post",
            path="/items",
            has_body=True,
            params=[
                ParamDef(
                    name="metadata",
                    original_name="metadata",
                    python_type=str,
                    location="body",
                    schema={"type": "object"},
                ),
                ParamDef(
                    name="count",
                    original_name="count",
                    python_type=str,
                    location="body",
                    schema={"type": "integer"},
                ),
            ],
        )
        args = argparse.Namespace(
            metadata='{"key": "val"}',
            count="42",
            stdin=False,
        )
        _, _, _, body, _ = _collect_openapi_params(cmd, args)
        assert body == {"metadata": {"key": "val"}, "count": 42}

    def test_body_params_coerced_array(self):
        """Body params with array schema get JSON-parsed."""
        cmd = CommandDef(
            name="create-item",
            method="post",
            path="/items",
            has_body=True,
            params=[
                ParamDef(
                    name="tags",
                    original_name="tags",
                    python_type=str,
                    location="body",
                    schema={"type": "array"},
                ),
            ],
        )
        args = argparse.Namespace(tags='["a","b"]', stdin=False)
        _, _, _, body, _ = _collect_openapi_params(cmd, args)
        assert body == {"tags": ["a", "b"]}

    def test_query_params_coerced(self):
        """Query params get coerced (e.g., integer)."""
        cmd = CommandDef(
            name="list-items",
            method="get",
            path="/items",
            params=[
                ParamDef(
                    name="limit",
                    original_name="limit",
                    python_type=int,
                    location="query",
                    schema={"type": "integer"},
                ),
            ],
        )
        args = argparse.Namespace(limit="10")
        _, query, _, _, _ = _collect_openapi_params(cmd, args)
        assert query == {"limit": 10}

    def test_body_schemaless_json_object(self):
        """Body params without schema type still parse JSON objects."""
        cmd = CommandDef(
            name="run-script",
            method="post",
            path="/run",
            has_body=True,
            params=[
                ParamDef(
                    name="args",
                    original_name="args",
                    python_type=str,
                    location="body",
                    schema={},
                ),
            ],
        )
        args = argparse.Namespace(args='{"key": "value"}', stdin=False)
        _, _, _, body, _ = _collect_openapi_params(cmd, args)
        assert body == {"args": {"key": "value"}}


class _FakePage:
    def __init__(self, tools, next_cursor=None):
        self.tools = tools
        self.nextCursor = next_cursor


class _FakeSession:
    """Fake MCP session whose list_tools() serves canned pages, keyed by cursor.

    Mirrors the real signature: both SDK majors take pagination as
    ``params=PaginatedRequestParams(...)``; v1's ``cursor=`` shorthand is
    deprecated and v2 removed it.
    """

    def __init__(self, pages):
        # pages: list of (cursor_expected, _FakePage) in order
        self._pages = pages
        self.calls = []

    async def list_tools(self, *, params=None):
        cursor = params.cursor if params is not None else None
        self.calls.append(cursor)
        expected_cursor, page = self._pages[len(self.calls) - 1]
        assert cursor == expected_cursor, (
            f"call {len(self.calls)}: expected cursor={expected_cursor!r}, got {cursor!r}"
        )
        return page


class TestListAllTools:
    def test_single_page_no_cursor(self):
        """A server that never sets nextCursor is fetched in exactly one call."""
        session = _FakeSession([(None, _FakePage(["a", "b"], next_cursor=None))])
        tools = asyncio.run(_list_all_tools(session))
        assert tools == ["a", "b"]
        assert session.calls == [None]

    def test_follows_next_cursor_across_pages(self):
        """A paginated server's tools are all collected across multiple calls."""
        session = _FakeSession(
            [
                (None, _FakePage(["a", "b"], next_cursor="page2")),
                ("page2", _FakePage(["c", "d"], next_cursor="page3")),
                ("page3", _FakePage(["e"], next_cursor=None)),
            ]
        )
        tools = asyncio.run(_list_all_tools(session))
        assert tools == ["a", "b", "c", "d", "e"]
        assert session.calls == [None, "page2", "page3"]

    def test_empty_result(self):
        session = _FakeSession([(None, _FakePage([], next_cursor=None))])
        tools = asyncio.run(_list_all_tools(session))
        assert tools == []


class TestExtractContentParts:
    def test_resource_link_block_is_rendered(self):
        """resource_link blocks carry only uri/name and must not be dropped."""
        from types import SimpleNamespace

        text_block = SimpleNamespace(text="see:")
        link = SimpleNamespace(uri="probe://linked", name="linked-doc")
        assert _extract_content_parts([text_block, link]) == "see:\nlinked-doc: probe://linked"

    def test_resource_link_without_name(self):
        from types import SimpleNamespace

        link = SimpleNamespace(uri="probe://linked")
        assert _extract_content_parts([link]) == "probe://linked"

    def test_serialized_content_blocks_are_rendered(self):
        blocks = [
            {"type": "text", "text": "see:"},
            {"type": "resource_link", "uri": "probe://linked", "name": "linked-doc"},
        ]
        assert _extract_content_parts(blocks) == "see:\nlinked-doc: probe://linked"


class TestResolveRefsRobustness:
    """A spec we did not write must not crash ref resolution."""

    @staticmethod
    def _spec(ref, **root):
        """A spec whose only ``$ref`` sits at paths./x.get.schema."""
        return {"paths": {"/x": {"get": {"schema": {"$ref": ref}}}}, **root}

    @staticmethod
    def _schema(resolved):
        return resolved["paths"]["/x"]["get"]["schema"]

    def test_dangling_ref_is_left_unresolved_and_named(self, capsys):
        spec = {
            "paths": {
                "/x": {
                    "get": {
                        "parameters": [
                            {"$ref": "#/components/parameters/Missing"}
                        ]
                    }
                }
            },
        }
        resolved = resolve_refs(spec)
        # Left unresolved -- the same shape a cycle or external ref produces.
        assert resolved["paths"]["/x"]["get"]["parameters"][0] == {
            "$ref": "#/components/parameters/Missing"
        }
        assert "#/components/parameters/Missing" in capsys.readouterr().err

    def test_dangling_ref_reported_once_per_ref(self, capsys):
        ref = {"$ref": "#/nope"}
        spec = {"paths": {"/a": {"get": {"x": dict(ref)}},
                          "/b": {"get": {"x": dict(ref)}}}}
        resolve_refs(spec)
        assert capsys.readouterr().err.count("#/nope") == 1

    def test_resolvable_ref_is_silent(self, capsys):
        spec = self._spec("#/components/Ok", components={"Ok": {"type": "integer"}})
        assert self._schema(resolve_refs(spec)) == {"type": "integer"}
        assert capsys.readouterr().err == ""

    def test_json_pointer_escapes_are_decoded(self):
        # RFC 6901: ~1 -> /  and  ~0 -> ~
        spec = self._spec(
            "#/components/a~1b/c~0d",
            components={"a/b": {"c~d": {"type": "integer"}}},
        )
        assert self._schema(resolve_refs(spec)) == {"type": "integer"}

    def test_tilde_escape_decoding_order(self):
        # ~01 is the literal name "~1", never the separator "/".
        spec = self._spec(
            "#/components/~01",
            components={"~1": {"type": "integer"}, "/": {"type": "string"}},
        )
        assert self._schema(resolve_refs(spec)) == {"type": "integer"}

    def test_array_index_tokens_resolve(self):
        shared = [{"type": "string"}, {"type": "integer"}]
        assert self._schema(
            resolve_refs(self._spec("#/shared/0", shared=shared))
        ) == {"type": "string"}
        assert self._schema(
            resolve_refs(self._spec("#/shared/1", shared=shared))
        ) == {"type": "integer"}

    def test_malformed_array_indices_select_nothing(self):
        # int() would take every one of these -- "-1" would hand back the
        # *last* element, "01"/" 1"/"1_0"/"\u0661" some other element.
        for token in ["-1", "+1", "01", " 1", "1 ", "1_0", "\u0661", "1.0", ""]:
            ref = f"#/shared/{token}"
            spec = self._spec(ref, shared=[{"type": "string"}, {"type": "integer"}])
            assert self._schema(resolve_refs(spec)) == {"$ref": ref}, token

    def test_out_of_range_array_index_selects_nothing(self):
        spec = self._spec("#/shared/2", shared=[{"type": "string"}])
        assert self._schema(resolve_refs(spec)) == {"$ref": "#/shared/2"}

    def test_huge_index_token_does_not_depend_on_int_limit(self):
        ref = "#/shared/" + "9" * 6000
        spec = self._spec(ref, shared=[{"type": "string"}])
        limit = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(0)  # 0 disables CPython's conversion guard
        try:
            resolved = resolve_refs(spec)
        finally:
            sys.set_int_max_str_digits(limit)
        assert self._schema(resolved) == {"$ref": ref}

    def test_numeric_and_signed_dict_keys_still_resolve(self):
        # Array-index screening must not reach dict keys, which are plain
        # strings: OpenAPI response maps are keyed "200", "404", ...
        spec = self._spec(
            "#/responses/200",
            responses={"200": {"type": "integer"}, "-1": {"type": "string"}},
        )
        assert self._schema(resolve_refs(spec)) == {"type": "integer"}
        spec = self._spec(
            "#/responses/-1",
            responses={"200": {"type": "integer"}, "-1": {"type": "string"}},
        )
        assert self._schema(resolve_refs(spec)) == {"type": "string"}

    def test_percent_encoded_fragment_resolves(self):
        # RFC 6901 section 6: a pointer inside a URI fragment is
        # percent-encoded, so a space arrives as %20 and "{" as %7B.
        spec = self._spec(
            "#/components/Pet%20Dog",
            components={"Pet Dog": {"type": "integer"}},
        )
        assert self._schema(resolve_refs(spec)) == {"type": "integer"}
        # "{" and "}" are not legal fragment characters either, so a legal
        # ref to a templated path item arrives as ~1pets~1%7Bid%7D.
        spec = {
            "paths": {
                "/pets/{id}": {"get": {"type": "integer"}},
                "/x": {
                    "get": {"schema": {"$ref": "#/paths/~1pets~1%7Bid%7D/get"}}
                },
            }
        }
        assert self._schema(resolve_refs(spec)) == {"type": "integer"}

    def test_percent_decoding_is_the_only_reading_of_a_fragment(self):
        # Both names exist, so the ref is only unambiguous because the
        # fragment is decoded exactly once: %20 is a space, and a literal
        # '%' has to arrive as %25.
        components = {
            "Pet%20Dog": {"type": "integer"},
            "Pet Dog": {"type": "string"},
        }
        spec = self._spec("#/components/Pet%20Dog", components=components)
        assert self._schema(resolve_refs(spec)) == {"type": "string"}
        spec = self._spec("#/components/Pet%2520Dog", components=components)
        assert self._schema(resolve_refs(spec)) == {"type": "integer"}

    def test_encoded_separator_is_a_separator(self):
        # %2F decodes to a separator, not to a slash inside a member name --
        # a name holding a slash is ~1 (or %7E1).
        spec = self._spec(
            "#/components%2Fa/b", components={"a": {"b": {"type": "integer"}}}
        )
        assert self._schema(resolve_refs(spec)) == {"type": "integer"}
        spec = self._spec("#/components/a%7E1b", components={"a/b": {"type": "string"}})
        assert self._schema(resolve_refs(spec)) == {"type": "string"}

    def test_ref_through_non_container_is_unresolved(self):
        spec = self._spec("#/leaf/deeper", leaf=42)
        assert self._schema(resolve_refs(spec)) == {"$ref": "#/leaf/deeper"}

    def test_external_ref_is_left_intact(self, capsys):
        spec = self._spec("other.yaml#/components/Pet")
        assert self._schema(resolve_refs(spec)) == {"$ref": "other.yaml#/components/Pet"}
        assert capsys.readouterr().err == ""

    def test_property_named_ref_is_not_a_reference(self):
        # `properties` maps names to schemas, so a property may be literally
        # called "$ref". Its value is a schema dict, not a reference string.
        spec = {
            "components": {"Id": {"type": "integer"}},
            "paths": {"/x": {"get": {"schema": {
                "type": "object",
                "properties": {
                    "$ref": {"type": "string"},
                    "id": {"$ref": "#/components/Id"},
                },
            }}}},
        }
        props = self._schema(resolve_refs(spec))["properties"]
        assert props["$ref"] == {"type": "string"}
        assert props["id"] == {"type": "integer"}


class TestSplitShellCommand:
    """--mcp-stdio/--spec command strings: POSIX shlex rules eat Windows
    backslashes, so Windows splits without escapes (#122)."""

    def _split_as(self, monkeypatch, is_windows, command):
        import mcp2cli

        with monkeypatch.context() as m:
            m.setattr(mcp2cli, "IS_WINDOWS", is_windows)
            return mcp2cli.split_shell_command(command)

    def test_windows_unquoted_path_keeps_backslashes(self, monkeypatch):
        assert self._split_as(monkeypatch, True, r"C:\Python313\python.exe -m my_server") == [
            r"C:\Python313\python.exe",
            "-m",
            "my_server",
        ]

    def test_windows_quoted_path_and_args(self, monkeypatch):
        assert self._split_as(
            monkeypatch, True, r'"C:\Program Files\Py\python.exe" -c "print(1)"'
        ) == [r"C:\Program Files\Py\python.exe", "-c", "print(1)"]

    def test_posix_rules_unchanged(self, monkeypatch):
        assert self._split_as(monkeypatch, False, r'python -m foo --x "a b" c\ d') == [
            "python",
            "-m",
            "foo",
            "--x",
            "a b",
            "c d",
        ]


def test_windows_connection_resets_do_not_reach_the_terminal(monkeypatch, caplog):
    """The proactor loop's harmless reset callback must not print a traceback,
    while any other loop error still does."""
    import asyncio

    import anyio

    import mcp2cli

    monkeypatch.setattr(mcp2cli, "IS_WINDOWS", True)

    async def _work():
        loop = asyncio.get_running_loop()
        loop.call_exception_handler(
            {"message": "reset", "exception": ConnectionResetError(10054, "reset")}
        )
        loop.call_exception_handler(
            {"message": "other loop error", "exception": ValueError("real")}
        )
        return "ok"

    # asyncio reports loop errors through the "asyncio" logger.
    with caplog.at_level("ERROR", logger="asyncio"):
        assert anyio.run(mcp2cli._quiet_windows_resets(_work)) == "ok"
    assert "reset" not in [r.getMessage() for r in caplog.records]
    assert "other loop error" in caplog.text
