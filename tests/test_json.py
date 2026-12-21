"""Tests for the --json flag: forces valid JSON output across all modes and paths."""

import json
import subprocess
import sys
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from threading import Thread

from conftest import CLI

MCP_SERVER = str(Path(__file__).parent / "mcp_test_server.py")


def test_plain_text_is_a_json_string(tmp_path):
    (tmp_path / "message").write_text("just some prose", encoding="utf-8")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({
        "openapi": "3.0.3",
        "paths": {"/message": {"get": {"operationId": "message"}}},
    }), encoding="utf-8")
    handler = partial(SimpleHTTPRequestHandler, directory=tmp_path)
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.handle_request, daemon=True)
        thread.start()
        r = subprocess.run(
            [*CLI, "--spec", str(spec), "--base-url", f"http://127.0.0.1:{server.server_port}",
             "--json", "--raw", "message"],
            capture_output=True, encoding="utf-8", timeout=15,
        )
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout) == "just some prose"
        thread.join(timeout=1)


# ---------------------------------------------------------------------------
# Integration: OpenAPI
# ---------------------------------------------------------------------------


class TestOpenAPIJson:
    def _run(self, petstore_server, *args):
        cmd = [
            *CLI,
            "--spec", f"{petstore_server}/openapi.json",
            "--base-url", f"{petstore_server}/api/v1",
            *args,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=15)

    def test_list_json(self, petstore_server):
        r = self._run(petstore_server, "--list", "--json")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, list)
        names = [c["name"] for c in data]
        assert sorted(names) == ["create-pet", "delete-pet", "get-pet", "list-pets", "update-pet"]
        commands = {c["name"]: c for c in data}
        listpets = commands["list-pets"]
        assert listpets["method"] == "GET"
        assert listpets["path"] == "/pets"
        assert listpets["description"] == "List all pets"
        assert listpets["parameters"] == [
            {"name": "limit", "type": "int", "required": False,
             "description": "Max items to return", "location": "query"},
            {"name": "status", "type": "str", "required": False,
             "description": "Filter by status", "location": "query",
             "choices": ["available", "pending", "sold"]},
        ]
        create = commands["create-pet"]
        assert create["method"] == "POST"
        assert {p["name"]: p["type"] for p in create["parameters"] if p["location"] == "body"} == {
            "name": "str", "tag": "str", "age": "int",
        }
        assert [p["name"] for p in commands["get-pet"]["parameters"] if p["location"] == "path"] == ["pet-id"]

    def test_json_overrides_toon_and_preserves_head_and_pretty(self, petstore_server):
        r = self._run(petstore_server, "--json", "--toon", "--pretty", "--head", "1", "list-pets")
        assert r.returncode == 0, r.stderr
        assert "TOON CLI" not in r.stderr
        assert "\n  " in r.stdout
        [pet] = json.loads(r.stdout)
        assert pet["id"] == 1

    def test_list_json_compact(self, petstore_server):
        r = self._run(petstore_server, "--list", "--json", "--compact")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, list)
        assert all(isinstance(name, str) for name in data)
        assert "list-pets" in data

    def test_call_json(self, petstore_server):
        r = self._run(petstore_server, "--json", "list-pets")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, list)


# ---------------------------------------------------------------------------
# Integration: MCP stdio
# ---------------------------------------------------------------------------


class TestMCPStdioJson:
    def _run(self, *args):
        cmd = [
            *CLI,
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            *args,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)

    def test_list_json(self):
        r = self._run("--list", "--json")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        names = [c["name"] for c in data]
        assert "echo" in names
        assert "add-numbers" in names
        commands = {c["name"]: c for c in data}
        assert commands["add-numbers"]["toolName"] == "add_numbers"
        assert "method" not in commands["echo"]
        params = {p["name"]: p for p in commands["list-items"]["parameters"]}
        assert params["recursive"]["type"] == "boolean"
        assert params["path"]["required"] is True

    def test_call_json_emits_full_envelope(self):
        # --json surfaces the full MCP CallToolResult envelope, not just text.
        r = self._run("--json", "echo", "--message", "hi there")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, dict)
        assert data["isError"] is False
        assert "content" in data
        texts = [c.get("text") for c in data["content"]]
        assert "hi there" in texts

    def test_call_json_structured_content_key_present(self):
        # The envelope always includes the structuredContent key (closing the
        # gap from the report, even when the value is null for this tool).
        r = self._run("--json", "add-numbers", "--a", "2", "--b", "3")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert "structuredContent" in data
        texts = [c.get("text") for c in data["content"]]
        assert "5" in texts

    def test_json_overrides_raw(self):
        r = self._run("--json", "--raw", "echo", "--message", "x")
        assert r.returncode == 0
        # still a valid JSON envelope despite --raw
        data = json.loads(r.stdout)
        assert isinstance(data, dict)
        assert "content" in data


# ---------------------------------------------------------------------------
# Integration: MCP HTTP
# ---------------------------------------------------------------------------


class TestMCPHttpJson:
    def _run(self, url, *args):
        cmd = [*CLI, "--mcp", url, *args]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)

    def test_list_json(self, mcp_http_server):
        r = self._run(mcp_http_server, "--list", "--json")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        names = [c["name"] for c in data]
        assert "echo" in names

    def test_non_ascii_survives_legacy_console_settings(self, monkeypatch, mcp_http_server):
        # Use HTTP so the locale change only affects the CLI, not a child server.
        monkeypatch.setenv("LC_ALL", "C")
        monkeypatch.setenv("PYTHONIOENCODING", "cp936")
        r = self._run(mcp_http_server, "--json", "echo", "--message", "返回首页")
        assert r.returncode == 0, r.stderr
        assert "返回首页" in r.stdout
        assert json.loads(r.stdout)["content"][0]["text"] == "返回首页"

    def test_call_json_envelope(self, mcp_http_server):
        r = self._run(mcp_http_server, "--json", "echo", "--message", "http json")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["isError"] is False
        texts = [c.get("text") for c in data["content"]]
        assert "http json" in texts


# ---------------------------------------------------------------------------
# Integration: GraphQL
# ---------------------------------------------------------------------------


def _run_gql(args):
    cmd = [*CLI] + args
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)


class TestGraphQLJson:
    def test_list_json(self, graphql_server):
        r = _run_gql(["--graphql", graphql_server, "--list", "--json"])
        assert r.returncode == 0
        data = json.loads(r.stdout)
        names = [c["name"] for c in data]
        assert "users" in names
        users = next(c for c in data if c["name"] == "users")
        assert users["operationType"] == "query"

    def test_call_json(self, graphql_server):
        r = _run_gql(["--graphql", graphql_server, "--json", "users"])
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, list)
        assert data[0]["name"] == "Alice"
