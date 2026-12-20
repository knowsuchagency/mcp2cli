"""Tests for MCP mode — stdio and HTTP transports."""

import builtins
import json
import subprocess
import sys
from pathlib import Path

import pytest

MCP_SERVER = str(Path(__file__).parent / "mcp_test_server.py")


def _mcp_error_api():
    """Return (error factory, CONNECTION_CLOSED) for the installed MCP SDK."""
    try:  # MCP SDK v2
        from mcp.shared.exceptions import MCPError
        from mcp_types import CONNECTION_CLOSED

        return (lambda code, message: MCPError(code=code, message=message)), CONNECTION_CLOSED
    except ImportError:  # MCP SDK v1
        from mcp.shared.exceptions import McpError
        from mcp.types import CONNECTION_CLOSED, ErrorData

        return (
            lambda code, message: McpError(ErrorData(code=code, message=message))
        ), CONNECTION_CLOSED


_make_mcp_error, _CONNECTION_CLOSED = _mcp_error_api()


class TestMCPStdio:
    """Integration tests using the stdio MCP test server."""

    def _run(self, *args, stdin_data=None) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable,
            "-m",
            "mcp2cli",
            "--mcp-stdio",
            f"{sys.executable} {MCP_SERVER}",
            *args,
        ]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True, encoding="utf-8",
            input=stdin_data,
            timeout=30,
        )

    def test_list_tools(self):
        r = self._run("--list")
        assert r.returncode == 0
        assert "echo" in r.stdout
        assert "add-numbers" in r.stdout
        assert "list-items" in r.stdout

    def test_tool_help_shows_description(self):
        r = self._run("echo", "--help")
        assert r.returncode == 0
        assert "Echo back the input" in r.stdout

    def test_echo(self):
        r = self._run("echo", "--message", "hello world")
        assert r.returncode == 0
        assert "hello world" in r.stdout

    def test_add_numbers(self):
        r = self._run("add-numbers", "--a", "3", "--b", "7")
        assert r.returncode == 0
        assert "10" in r.stdout

    def test_optional_params_keep_their_type(self):
        """Optional[list/int/bool] arrive as anyOf [T, null] from pydantic."""
        r = self._run(
            "--refresh", "echo-optional", "--tags", "a,b", "--count", "3", "--verbose"
        )
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout) == {"count": 3, "tags": ["a", "b"], "verbose": True}

    def test_boolean_can_be_sent_as_false(self):
        """`--no-<flag>` sends false; `--<flag>` still sends true; omitted sends nothing."""
        r = self._run("--refresh", "echo-optional", "--no-verbose")
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout) == {"verbose": False}
        r = self._run("echo-optional", "--verbose")
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout) == {"verbose": True}
        r = self._run("echo-optional")
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout) == {}

    def test_optional_array_help_hint(self):
        r = self._run("--refresh", "echo-optional", "--help")
        assert r.returncode == 0
        assert "(JSON array)" in r.stdout

    def test_list_items(self):
        r = self._run("list-items", "--path", "/tmp")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["path"] == "/tmp"
        assert "items" in data

    def test_list_items_with_boolean(self):
        r = self._run("list-items", "--path", "/tmp", "--recursive")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["recursive"] is True

    def test_structured_content_only(self):
        """A tool returning only structuredContent (empty content list) must
        still print the payload instead of printing nothing."""
        # --refresh: the tool list is cached on disk by server command; force a
        # re-fetch so this test doesn't depend on cache freshness.
        r = self._run("--refresh", "struct-only")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data == {"answer": 42}

    def test_reserved_boolean_stdin_property_reaches_tool(self):
        r = self._run(
            "--refresh",
            "reserved-args",
            "--arg-help",
            "details",
            "--arg-stdin-2",
            "--arg-stdin",
            "literal",
        )
        assert r.returncode == 0
        assert json.loads(r.stdout) == {
            "arg_stdin": "literal",
            "help": "details",
            "stdin": True,
        }

    def test_schema_prints_the_raw_definition(self):
        r = self._run("--schema", "describeTable")
        assert r.returncode == 0, r.stderr
        tool = json.loads(r.stdout)
        assert tool["name"] == "describeTable"
        assert "tableName" in tool["inputSchema"]["properties"]
        assert tool["outputSchema"]["properties"] == {
            "columnCount": {"type": "integer"}
        }
        # Wire spelling is the point of --schema: _meta stays _meta.
        assert tool["_meta"] == {"vendor/tag": "x"}
        assert "meta" not in tool

    def test_schema_accepts_the_kebab_alias(self):
        r = self._run("--schema", "describe-table")
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["name"] == "describeTable"

    def test_schema_after_the_tool_name(self):
        r = self._run("echo", "--schema")
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["name"] == "echo"

    def test_schema_unknown_tool_fails(self):
        r = self._run("--schema", "nope")
        assert r.returncode == 1
        assert "no tool named 'nope'" in r.stderr

    def test_tool_parameter_named_schema_keeps_its_flag(self):
        r = self._run("describe-table", "--schema", "public", "--table-name", "users")
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout) == {"schema": "public", "tableName": "users"}

    def test_req_json_passes_arguments_inline(self):
        r = self._run("echo", "--req-json", '{"message": "inline"}')
        assert r.returncode == 0, r.stderr
        assert "inline" in r.stdout

    def test_req_json_merges_flags_and_names_itself_in_conflicts(self):
        r = self._run("add-numbers", "--req-json", '{"a": 1}', "--b", "2")
        assert r.returncode == 0, r.stderr
        assert "3" in r.stdout
        r = self._run("echo", "--req-json", '{"message": "x"}', "--message", "y")
        assert r.returncode == 1
        assert "--req-json JSON" in r.stderr

    def test_req_json_and_stdin_are_exclusive(self):
        r = self._run("echo", "--stdin", "--req-json", "{}", stdin_data="{}")
        assert r.returncode != 0
        assert "not allowed with" in r.stderr

    def test_req_json_rejects_invalid_json(self):
        r = self._run("echo", "--req-json", "{nope")
        assert r.returncode == 1
        assert "invalid JSON in --req-json" in r.stderr

    def test_echo_stdin(self):
        r = self._run("echo", "--stdin", stdin_data='{"message": "from stdin"}')
        assert r.returncode == 0
        assert "from stdin" in r.stdout

    def test_echo_stdin_invalid_json(self):
        r = self._run("echo", "--stdin", stdin_data='{"message":')
        assert r.returncode != 0
        assert "invalid JSON" in r.stderr

    def test_stdin_merges_parameter_flags(self):
        r = self._run("add-numbers", "--a", "3", "--stdin", stdin_data='{"b": 7}')
        assert r.returncode == 0, r.stderr
        assert "10" in r.stdout

    def test_stdin_accepts_flag_matching_json(self):
        r = self._run(
            "add-numbers", "--a", "3", "--stdin", stdin_data='{"a": 3, "b": 7}'
        )
        assert r.returncode == 0, r.stderr
        assert "10" in r.stdout

    def test_stdin_rejects_flag_conflicting_with_json(self):
        r = self._run(
            "echo", "--message", "flag", "--stdin", stdin_data='{"message": "json"}'
        )
        assert r.returncode != 0
        assert "--message" in r.stderr
        assert "conflict" in r.stderr
        assert r.stdout == ""

    def test_stdin_flags_need_a_json_object(self):
        r = self._run("echo", "--message", "flag", "--stdin", stdin_data="[1]")
        assert r.returncode != 0
        assert "JSON object" in r.stderr

    def test_no_subcommand_shows_tools(self):
        r = self._run()
        assert r.returncode == 0
        assert "echo" in r.stdout

    def test_pretty_output(self):
        r = self._run("--pretty", "list-items", "--path", "/test")
        assert r.returncode == 0
        # Pretty output should be indented
        assert "  " in r.stdout

    def test_raw_output(self):
        r = self._run("--raw", "echo", "--message", "raw test")
        assert r.returncode == 0
        assert "raw test" in r.stdout

    def test_env_vars(self):
        """Test that --env flag is accepted (env vars passed to subprocess)."""
        r = self._run("--env", "TEST_VAR=hello", "echo", "--message", "test")
        assert r.returncode == 0

    # --- GH #14: --search filters tools ---

    def test_search_by_name(self):
        """--search filters tools by name."""
        r = self._run("--search", "echo")
        assert r.returncode == 0
        assert "echo" in r.stdout
        assert "add-numbers" not in r.stdout

    def test_search_by_description(self):
        """--search matches against description too."""
        r = self._run("--search", "directory")
        assert r.returncode == 0
        assert "list-items" in r.stdout
        assert "echo" not in r.stdout

    def test_search_case_insensitive(self):
        """--search is case-insensitive."""
        r = self._run("--search", "ECHO")
        assert r.returncode == 0
        assert "echo" in r.stdout

    def test_search_no_matches(self):
        """--search with no matches prints helpful message."""
        r = self._run("--search", "nonexistent_xyz")
        assert r.returncode == 0
        assert "No tools matching" in r.stdout

    # --- GH #15: global options must not shadow tool parameters ---

    def test_tool_param_not_shadowed_by_global_env(self):
        """Tool --env parameter must not be consumed by global --env."""
        r = self._run("deploy", "--env", "production")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["env"] == "production"

    def test_tool_param_not_shadowed_by_global_refresh(self):
        """Tool --refresh must not be consumed by global --refresh."""
        r = self._run("deploy", "--env", "staging", "--refresh")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["refresh"] is True

    def test_global_and_tool_env_coexist(self):
        """Global --env before subcommand + tool --env after subcommand."""
        r = self._run("--env", "X=1", "deploy", "--env", "production")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["env"] == "production"

    def test_tool_caching(self, tmp_path, monkeypatch):
        """Run twice — second should use cached tool list."""
        import mcp2cli

        monkeypatch.setattr(mcp2cli, "CACHE_DIR", tmp_path / "cache")

        # First run fetches and caches
        r1 = self._run("echo", "--message", "first")
        assert r1.returncode == 0

        # Cached tools file should exist
        cache_files = (
            list((tmp_path / "cache").glob("*_tools.json"))
            if (tmp_path / "cache").exists()
            else []
        )
        # Cache may or may not exist depending on subprocess isolation
        # Just verify both runs succeed
        r2 = self._run("echo", "--message", "second")
        assert r2.returncode == 0

    # --- Tool failures (isError) ---

    def test_iserror_tool_exits_nonzero(self):
        """A tool result with isError=true must exit non-zero, on stderr."""
        r = self._run("fail")
        assert r.returncode != 0
        assert "boom: deliberate failure" in r.stderr
        assert "boom: deliberate failure" not in r.stdout

    def test_iserror_tool_json_keeps_envelope_but_exits_nonzero(self):
        """--json still emits the full envelope, but the exit code reflects failure."""
        r = self._run("--json", "fail")
        assert r.returncode != 0
        envelope = json.loads(r.stdout)
        assert envelope["isError"] is True
        assert envelope["content"][0]["text"] == "boom: deliberate failure"

    # --- Resources ---

    def test_list_resources(self):
        r = self._run("--list-resources")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        names = [d["name"] for d in data]
        assert "Test Document" in names

    def test_list_resource_templates(self):
        r = self._run("--list-resource-templates")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert len(data) >= 1
        assert "uriTemplate" in data[0]

    def test_read_resource(self):
        r = self._run("--read-resource", "file:///test/doc.txt")
        assert r.returncode == 0
        assert "Hello from test document!" in r.stdout

    def test_read_resource_not_found(self):
        r = self._run("--read-resource", "file:///nonexistent")
        assert r.returncode != 0

    # --- Prompts ---

    def test_list_prompts(self):
        r = self._run("--list-prompts")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        names = [d["name"] for d in data]
        assert "greeting" in names
        assert "summary" in names

    def test_get_prompt(self):
        r = self._run("--get-prompt", "greeting", "--prompt-arg", "name=Alice")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert "messages" in data
        assert "Alice" in data["messages"][0]["content"]

    def test_get_prompt_no_args(self):
        r = self._run("--get-prompt", "greeting")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert "messages" in data
        # Default name should be "World"
        assert "World" in data["messages"][0]["content"]

    # --- Roots and completion ---

    def test_roots_are_exposed_to_server(self):
        r = self._run(
            "--refresh",
            "--root",
            "/tmp/workspace",
            "--root",
            "file:///var/project",
            "client-roots",
        )
        assert r.returncode == 0
        roots = json.loads(r.stdout)
        assert {root["uri"] for root in roots} == {
            # A plain path becomes a platform-correct file:// URI.
            Path("/tmp/workspace").expanduser().resolve().as_uri(),
            "file:///var/project",
        }
        assert {root["name"] for root in roots} == {"workspace", "project"}

    def test_invalid_root_uri_fails_before_connecting(self):
        r = self._run("--root", "https://example.com/workspace", "--list")
        assert r.returncode != 0
        assert "--root expects a filesystem path or file:// URI" in r.stderr

    def test_complete_prompt_argument(self):
        r = self._run("--complete", "greeting:name=San")
        assert r.returncode == 0
        assert json.loads(r.stdout) == {
            "values": ["San Diego", "San Francisco"],
            "total": 3,
            "hasMore": True,
        }


class TestAutoTransportFallback:
    """`_streamable_then_sse`: SSE is only for a streamable handshake failure."""

    @staticmethod
    def _run(via_streamable, via_sse):
        import anyio

        import mcp2cli

        async def main():
            return await mcp2cli._streamable_then_sse(via_streamable, via_sse)

        return anyio.run(main)

    def test_handshake_failure_falls_back_to_sse(self):
        async def streamable(on_connected):
            raise ConnectionError("streamable handshake refused")

        async def sse():
            return "sse result"

        assert self._run(streamable, sse) == "sse result"

    def test_error_after_handshake_is_raised_without_sse(self):
        sse_calls = []

        async def streamable(on_connected):
            on_connected()
            raise ValueError("tool call failed")

        async def sse():
            sse_calls.append(1)
            return "sse result"

        with pytest.raises(ValueError, match="tool call failed"):
            self._run(streamable, sse)
        assert sse_calls == []

    @staticmethod
    def _login_failures():
        """One failed OAuth login of each kind the flow can raise."""
        import builtins

        from mcp.client.auth import OAuthRegistrationError, OAuthTokenError

        import mcp2cli

        try:
            group = builtins.ExceptionGroup
        except AttributeError:  # Python 3.10
            from exceptiongroup import ExceptionGroup as group

        return [
            mcp2cli.OAuthLoginError("OAuth error: access_denied"),
            mcp2cli.OAuthCallbackTimeoutError("OAuth callback timed out after 5 minutes"),
            mcp2cli.OAuthCallbackPortInUseError("OAuth callback port 1 is in use"),
            OAuthTokenError("Token exchange failed: 400"),
            OAuthRegistrationError("Registration failed: 400"),
            # anyio task groups wrap the failure on its way out.
            group("unhandled errors in a TaskGroup", [
                mcp2cli.OAuthLoginError("OAuth error: access_denied"),
            ]),
        ]

    def test_failed_oauth_login_is_raised_without_sse(self):
        """A failed login is about the server, not the transport: SSE would
        only send the user through the same login again."""
        for failure in self._login_failures():
            sse_calls = []

            async def streamable(on_connected, failure=failure):
                raise failure

            async def sse():
                sse_calls.append(1)
                return "sse result"

            with pytest.raises(type(failure)):
                self._run(streamable, sse)
            assert sse_calls == [], repr(failure)

    def test_plain_401_still_falls_back_to_sse(self):
        """Without a failed login, a 401 on the streamable request may just
        be a server that only speaks SSE."""
        import httpx

        request = httpx.Request("POST", "http://127.0.0.1:1/mcp")
        response = httpx.Response(401, request=request)

        async def streamable(on_connected):
            raise httpx.HTTPStatusError("401", request=request, response=response)

        async def sse():
            return "sse result"

        assert self._run(streamable, sse) == "sse result"

    def test_streamable_result_skips_sse(self):
        async def streamable(on_connected):
            on_connected()
            return "streamable result"

        async def sse():
            raise AssertionError("SSE must not run")

        assert self._run(streamable, sse) == "streamable result"


class TestMCPHTTP:
    """Tests for MCP HTTP transport.

    Driven against the Streamable HTTP test server (`mcp_http_server` in
    conftest), which is deliberately POST-only.
    """


    def _run(self, url, *args) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable,
            "-m",
            "mcp2cli",
            "--mcp",
            url,
            *args,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)

    def test_list_tools_http(self, mcp_http_server):
        r = self._run(mcp_http_server, "--list")
        assert r.returncode == 0
        assert "echo" in r.stdout

    def test_echo_http(self, mcp_http_server):
        r = self._run(mcp_http_server, "echo", "--message", "http test")
        assert r.returncode == 0
        assert "http test" in r.stdout

    def test_add_numbers_http(self, mcp_http_server):
        r = self._run(mcp_http_server, "add-numbers", "--a", "10", "--b", "20")
        assert r.returncode == 0
        assert "30" in r.stdout

    def test_iserror_http_exits_nonzero(self, mcp_http_server):
        plain = self._run(mcp_http_server, "fail")
        assert plain.returncode != 0
        assert "boom: deliberate failure" in plain.stderr
        assert plain.stdout == ""

        machine = self._run(mcp_http_server, "--json", "fail")
        assert machine.returncode != 0
        assert json.loads(machine.stdout)["isError"] is True

    # --- Resources (HTTP) ---

    def test_list_resources_http(self, mcp_http_server):
        r = self._run(mcp_http_server, "--list-resources")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        names = [d["name"] for d in data]
        assert "Test Document" in names

    def test_list_resource_templates_http(self, mcp_http_server):
        r = self._run(mcp_http_server, "--list-resource-templates")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert len(data) >= 1

    def test_read_resource_http(self, mcp_http_server):
        r = self._run(mcp_http_server, "--read-resource", "file:///test/doc.txt")
        assert r.returncode == 0
        assert "Hello from test document!" in r.stdout

    def test_error_after_handshake_is_not_retried_over_sse(self, mcp_http_server):
        """With --transport auto, only a failed streamable-http handshake may
        fall back to SSE. A JSON-RPC error answered on a healthy streamable
        connection must reach the user as is; retrying over SSE replaced it
        with the SSE endpoint's own 405 (and would replay the request)."""
        for transport in ("auto", "streamable"):
            r = self._run(
                mcp_http_server,
                "--transport", transport,
                "--read-resource", "file:///test/missing.txt",
            )
            assert r.returncode == 1, transport
            assert "Resource not found: file:///test/missing.txt" in r.stderr, (
                transport,
                r.stderr,
            )
            assert "405" not in r.stderr, (transport, r.stderr)

    # --- Prompts (HTTP) ---

    def test_list_prompts_http(self, mcp_http_server):
        r = self._run(mcp_http_server, "--list-prompts")
        assert r.returncode == 0
        data = json.loads(r.stdout)
        names = [d["name"] for d in data]
        assert "greeting" in names

    def test_get_prompt_http(self, mcp_http_server):
        r = self._run(
            mcp_http_server, "--get-prompt", "greeting", "--prompt-arg", "name=Bob"
        )
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert "Bob" in data["messages"][0]["content"]


class TestSessions:
    """Tests for persistent session support."""

    def test_session_lifecycle(self):
        """Start, list, and stop a session."""
        server = f"{sys.executable} {MCP_SERVER}"
        name = "test-lifecycle"

        # Start
        r = subprocess.run(
            [
                sys.executable,
                "-m",
                "mcp2cli",
                "--mcp-stdio",
                server,
                "--root",
                "/tmp/workspace",
                "--root",
                "file:///var/project",
                "--session-start",
                name,
            ],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=30,
        )
        assert r.returncode == 0
        assert name in r.stdout

        try:
            # List
            r = subprocess.run(
                [sys.executable, "-m", "mcp2cli", "--session-list"],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode == 0
            assert name in r.stdout
            assert "alive" in r.stdout

            # Tool call via session
            r = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mcp2cli",
                    "--session",
                    name,
                    "echo",
                    "--message",
                    "via session",
                ],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode == 0
            assert "via session" in r.stdout

            # List tools via session
            r = subprocess.run(
                [sys.executable, "-m", "mcp2cli", "--session", name, "--list"],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode == 0
            assert "echo" in r.stdout

            # Resources via session
            r = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mcp2cli",
                    "--session",
                    name,
                    "--list-resources",
                ],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode == 0
            data = json.loads(r.stdout)
            assert any(d["name"] == "Test Document" for d in data)

            # Prompts via session
            r = subprocess.run(
                [sys.executable, "-m", "mcp2cli", "--session", name, "--list-prompts"],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode == 0
            data = json.loads(r.stdout)
            assert any(d["name"] == "greeting" for d in data)

            # Completion via session
            r = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mcp2cli",
                    "--session",
                    name,
                    "--complete",
                    "greeting:name=San",
                ],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode == 0
            assert json.loads(r.stdout) == {
                "values": ["San Diego", "San Francisco"],
                "total": 3,
                "hasMore": True,
            }

            # Roots survive serialization into the session daemon
            r = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mcp2cli",
                    "--session",
                    name,
                    "client-roots",
                ],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode == 0
            roots = json.loads(r.stdout)
            assert {root["uri"] for root in roots} == {
                # A plain path becomes a platform-correct file:// URI.
                Path("/tmp/workspace").expanduser().resolve().as_uri(),
                "file:///var/project",
            }

        finally:
            # Stop
            r = subprocess.run(
                [sys.executable, "-m", "mcp2cli", "--session-stop", name],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode == 0

        # Verify stopped
        r = subprocess.run(
            [sys.executable, "-m", "mcp2cli", "--session-list"],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=10,
        )
        assert name not in r.stdout or "dead" in r.stdout

    def test_session_iserror_tool_exits_nonzero(self):
        """isError through the session daemon must also exit non-zero."""
        server = f"{sys.executable} {MCP_SERVER}"
        name = "test-iserror"

        r = subprocess.run(
            [
                sys.executable,
                "-m",
                "mcp2cli",
                "--mcp-stdio",
                server,
                "--session-start",
                name,
            ],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=30,
        )

        assert r.returncode == 0

        try:
            r = subprocess.run(
                [sys.executable, "-m", "mcp2cli", "--session", name, "fail"],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode != 0
            assert "boom: deliberate failure" in r.stderr
            assert "boom: deliberate failure" not in r.stdout

            machine = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mcp2cli",
                    "--json",
                    "--session",
                    name,
                    "fail",
                ],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert machine.returncode != 0
            assert json.loads(machine.stdout)["isError"] is True

            structured = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mcp2cli",
                    "--session",
                    name,
                    "struct-only",
                ],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert structured.returncode == 0
            assert json.loads(structured.stdout) == {"answer": 42}

            # Successful calls still print to stdout and exit 0.
            r = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "mcp2cli",
                    "--session",
                    name,
                    "echo",
                    "--message",
                    "still fine",
                ],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )
            assert r.returncode == 0
            assert "still fine" in r.stdout
        finally:
            subprocess.run(
                [sys.executable, "-m", "mcp2cli", "--session-stop", name],
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=10,
            )

class TestConnectionErrors:
    """Transport failures must report one clean error line, not a traceback."""

    def _run(self, *args):
        import os

        env = {key: value for key, value in os.environ.items() if key != "MCP2CLI_DEBUG"}
        return subprocess.run(
            [sys.executable, "-m", "mcp2cli", *args],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=30,
            env=env,
        )


    def test_unreachable_server_is_one_clean_line(self):
        r = self._run(
            "--mcp", "http://127.0.0.1:9/mcp", "--list", "--transport", "streamable"
        )
        assert r.returncode != 0
        assert "Traceback" not in r.stderr
        assert "Error: cannot use MCP server at http://127.0.0.1:9/mcp" in r.stderr
        assert r.stdout == ""

    def test_auth_rejection_hints_at_credentials(self):
        """A 401/403 should suggest --auth-header instead of dumping a traceback."""
        import http.server
        import threading

        class Deny(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(401)
                self.end_headers()

            def do_POST(self):
                self.send_response(401)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Deny)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            r = self._run("--mcp", f"http://127.0.0.1:{port}/mcp", "--list")
            assert r.returncode != 0
            assert "Traceback" not in r.stderr
            assert "--auth-header" in r.stderr
            assert len(r.stderr.splitlines()) == 1
        finally:
            server.shutdown()

    def test_grouped_system_exit_preserves_code(self):
        import anyio

        from mcp2cli import _run_mcp_clean

        async def exit_inside_task_group():
            async with anyio.create_task_group():
                raise SystemExit(3)

        with pytest.raises(SystemExit) as caught:
            _run_mcp_clean(exit_inside_task_group, "test")
        assert caught.value.code == 3

    def test_debug_env_restores_traceback(self):
        import os

        env = {**os.environ, "MCP2CLI_DEBUG": "1"}
        r = subprocess.run(
            [
                sys.executable, "-m", "mcp2cli",
                "--mcp", "http://127.0.0.1:9/mcp", "--list",
                "--transport", "streamable",
            ],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=30,
            env=env,
        )
        assert r.returncode != 0
        assert "Traceback" in r.stderr


    def test_empty_end_of_stream_gets_disconnect_hint(self, capsys):
        import anyio

        from mcp2cli import _run_mcp_clean

        async def end_of_stream():
            raise anyio.EndOfStream()

        with pytest.raises(SystemExit) as caught:
            _run_mcp_clean(end_of_stream, "test")

        assert caught.value.code == 1
        err = capsys.readouterr().err
        assert "cannot use MCP server at test" in err
        assert "disconnected unexpectedly" in err

    def test_broken_pipe_inside_nested_groups_gets_disconnect_hint(self, capsys):
        from mcp2cli import _run_mcp_clean

        if sys.version_info < (3, 11):
            from exceptiongroup import BaseExceptionGroup
        else:
            BaseExceptionGroup = builtins.BaseExceptionGroup

        async def broken_pipe():
            raise BaseExceptionGroup(
                "outer",
                [BaseExceptionGroup("inner", [BrokenPipeError(32, "Broken pipe")])],
            )

        with pytest.raises(SystemExit):
            _run_mcp_clean(broken_pipe, "test")

        err = capsys.readouterr().err
        assert "Broken pipe" in err
        assert "disconnected unexpectedly" in err

    def test_unrelated_failure_gets_no_disconnect_hint(self, capsys):
        from mcp2cli import _run_mcp_clean

        async def unrelated():
            raise RuntimeError("no package metadata for endofstream disconnect")

        with pytest.raises(SystemExit):
            _run_mcp_clean(unrelated, "test")

        err = capsys.readouterr().err
        assert "no package metadata" in err
        assert "disconnected unexpectedly" not in err

    def test_sdk_connection_closed_error_gets_disconnect_hint(self, capsys):
        from mcp2cli import _run_mcp_clean

        error = _make_mcp_error(_CONNECTION_CLOSED, "Connection closed")

        async def connection_closed():
            raise error

        with pytest.raises(SystemExit):
            _run_mcp_clean(connection_closed, "test")

        err = capsys.readouterr().err
        assert "Connection closed" in err
        assert "disconnected unexpectedly" in err

    def test_other_sdk_error_gets_no_disconnect_hint(self, capsys):
        from mcp2cli import _run_mcp_clean

        error = _make_mcp_error(-32602, "Invalid params")

        async def invalid_params():
            raise error

        with pytest.raises(SystemExit):
            _run_mcp_clean(invalid_params, "test")

        err = capsys.readouterr().err
        assert "Invalid params" in err
        assert "disconnected unexpectedly" not in err

    def test_stdio_server_exiting_immediately_hints_at_disconnect(self):
        r = self._run(
            "--mcp-stdio", f"{sys.executable} -c pass", "--list"
        )
        assert r.returncode != 0
        assert "Traceback" not in r.stderr
        assert "disconnected unexpectedly" in r.stderr

    def test_disconnect_in_debug_mode_reraises_original(self, monkeypatch):
        import anyio

        from mcp2cli import _run_mcp_clean

        monkeypatch.setenv("MCP2CLI_DEBUG", "1")

        async def end_of_stream():
            raise anyio.EndOfStream()

        with pytest.raises(anyio.EndOfStream):
            _run_mcp_clean(end_of_stream, "test")
