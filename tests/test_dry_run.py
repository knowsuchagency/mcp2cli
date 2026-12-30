"""--dry-run prints the request a command would send, and sends nothing."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import CLI, GRAPHQL_SCHEMA

MCP_SERVER = Path(__file__).parent / "mcp_test_server.py"


@pytest.fixture
def server():
    """Answer GraphQL introspection and record every other request."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        def _reply(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if b"__schema" in body:
                payload = {"data": {"__schema": GRAPHQL_SCHEMA}}
            else:
                received.append((self.command, self.path))
                payload = {}
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = _reply

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", received
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _spec(url):
    form = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}}}
    upload = {
        "type": "object",
        "properties": {
            "file": {"type": "string", "format": "binary"},
            "caption": {"type": "string"},
            "meta": {"type": "object"},
        },
    }
    return {
        "openapi": "3.0.3",
        "info": {"title": "Pets", "version": "1"},
        "servers": [{"url": url + "/api"}],
        "paths": {
            "/pets/{petId}": {
                "patch": {
                    "operationId": "updatePet",
                    "parameters": [
                        {"name": "petId", "in": "path", "required": True, "schema": {"type": "integer"}},
                        {"name": "dryRun", "in": "query", "schema": {"type": "boolean"}},
                        {"name": "X-Trace", "in": "header", "schema": {"type": "string"}},
                        {"name": "session", "in": "cookie", "schema": {"type": "string"}},
                    ],
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "tags": {"type": "array", "items": {"type": "string"}},
                                    },
                                }
                            }
                        }
                    },
                }
            },
            "/form": {"post": {"operationId": "form", "requestBody": {"content": {"application/x-www-form-urlencoded": {"schema": form}}}}},
            "/upload": {"post": {"operationId": "upload", "requestBody": {"content": {"multipart/form-data": {"schema": upload}}}}},
            "/image": {"post": {"operationId": "image", "requestBody": {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}}}},
        },
    }


def _run(*args, stdin=None, env=None):
    r = subprocess.run(
        [*CLI, *args],
        capture_output=True,
        input=stdin,
        timeout=30,
        env={**os.environ, **(env or {})},
    )
    return r.returncode, r.stdout.decode(), r.stderr.decode()


@pytest.fixture
def api(server, tmp_path):
    url, received = server
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(_spec(url)), encoding="utf-8")

    def run(*args, **kwargs):
        code, out, err = _run("--spec", str(spec), *args, **kwargs)
        assert code == 0, err
        assert received == []
        return json.loads(out)

    run.url = url + "/api"
    run.spec = spec
    run.received = received
    return run


def test_openapi_request_is_printed_and_not_sent(api):
    shown = api(
        "--dry-run", "update-pet", "--pet-id", "7", "--dry-run",
        "--x-trace", "abc", "--session", "s1", "--name", "Fido", "--tags", "a,b",
    )
    assert shown == {
        "method": "PATCH",
        "url": api.url + "/pets/7?dryRun=true",
        "headers": {"Content-Type": "application/json", "Cookie": "session=s1", "X-Trace": "abc"},
        "body": {"name": "Fido", "tags": ["a", "b"]},
    }


def test_dry_run_after_the_command_is_not_taken_as_ours(api):
    """The command has no --dry-run of its own, so nothing may be sent."""
    code, out, err = _run("--spec", str(api.spec), "form", "--a", "x", "--dry-run")
    assert code != 0
    assert "--dry-run" in err
    assert out == ""
    assert api.received == []


def test_request_without_body_has_no_body_key(api):
    assert api("--dry-run", "update-pet", "--pet-id", "1") == {
        "method": "PATCH",
        "url": api.url + "/pets/1",
        "headers": {},
    }


def test_auth_header_values_are_shown_as_bake_show_does(api):
    """A literal value is masked, and an env: reference is kept, not resolved."""
    shown = api(
        "--auth-header", "Authorization:Bearer sk-live-123",
        "--auth-header", "X-Api-Key:env:DRY_RUN_KEY",
        "--dry-run", "update-pet", "--pet-id", "1",
        env={"DRY_RUN_KEY": "key-456"},
    )
    assert shown["headers"] == {"Authorization": "Bear****", "X-Api-Key": "env:DRY_RUN_KEY"}


def test_auth_header_with_a_cookie_or_header_parameter(api):
    """A cookie parameter is added after the masked value; a header parameter replaces it."""
    shown = api(
        "--auth-header", "Cookie:env:DRY_RUN_COOKIE",
        "--auth-header", "X-Trace:secretvalue",
        "--dry-run", "update-pet", "--pet-id", "1", "--session", "s1", "--x-trace", "abc",
        env={"DRY_RUN_COOKIE": "token=t0k"},
    )
    assert shown["headers"] == {"Cookie": "env:DRY_RUN_COOKIE; session=s1", "X-Trace": "abc"}


def test_baked_tool(api):
    code, _, err = _run(
        "bake", "create", "pets", "--spec", str(api.spec), "--auth-header", "X-Api-Key:env:DRY_RUN_KEY",
    )
    assert code == 0, err
    code, out, err = _run("@pets", "--dry-run", "update-pet", "--pet-id", "1", env={"DRY_RUN_KEY": "key-456"})
    assert code == 0, err
    assert json.loads(out) == {"method": "PATCH", "url": api.url + "/pets/1", "headers": {"X-Api-Key": "env:DRY_RUN_KEY"}}
    assert api.received == []


def test_password_in_base_url_is_redacted(api):
    shown = api("--base-url", "https://user:hunter2@api.example.com", "--dry-run", "update-pet", "--pet-id", "1")
    assert shown["url"] == "https://user:xxxxx@api.example.com/pets/1"


def test_form_body_is_shown_as_sent(api):
    shown = api("--dry-run", "form", "--a", "x y", "--b", "2")
    assert shown["headers"] == {"Content-Type": "application/x-www-form-urlencoded"}
    assert shown["body"] == "a=x+y&b=2"


def test_multipart_body_lists_its_parts(api, tmp_path):
    photo = tmp_path / "photo.png"
    photo.write_bytes(bytes(range(256)) * 4)
    shown = api("--dry-run", "upload", "--file", str(photo), "--caption", "", "--meta", '{"x": 1}')
    assert shown["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    assert shown["body"] == [
        {"name": "caption", "value": ""},
        {"name": "meta", "contentType": "application/json", "value": '{"x":1}'},
        {"name": "file", "contentType": "image/png", "filename": "photo.png", "size": 1024},
    ]


def test_stdin_body_is_shown_as_text_unless_binary(api):
    shown = api("--dry-run", "image", "--stdin", stdin=b"<svg/>")
    assert shown["body"] == "<svg/>"
    assert "bodySize" not in shown
    shown = api("--dry-run", "image", "--stdin", stdin=b"\x89PNG\r\n\x1a\n\xff")
    assert "body" not in shown
    assert shown["bodySize"] == 9


def test_usage_is_not_recorded(api):
    api("--dry-run", "update-pet", "--pet-id", "1")
    assert not (Path(os.environ["MCP2CLI_CACHE_DIR"]) / "usage.json").exists()


def test_graphql_query_is_printed_and_not_sent(server):
    url, received = server
    code, out, err = _run(
        "--graphql", url + "/graphql", "--dry-run",
        "create-user", "--name", "Alice", "--email", "alice@example.com",
    )
    assert code == 0, err
    assert json.loads(out) == {
        "method": "POST",
        "url": url + "/graphql",
        "headers": {"Content-Type": "application/json"},
        "body": {
            "query": "mutation($name: String!, $email: String!) { createUser(name: $name, email: $email) "
                     "{ id name email age status address { city country } } }",
            "variables": {"email": "alice@example.com", "name": "Alice"},
        },
    }
    assert received == []


def _logging_server(tmp_path):
    """The test MCP server, writing the method of every message it gets to a log."""
    log = tmp_path / "methods.log"
    server = tmp_path / "logging_server.py"
    server.write_text(
        f"import json, sys\n"
        f"sys.path.insert(0, {str(MCP_SERVER.parent)!r})\n"
        f"import mcp_test_server as s\n"
        f"from _mcp_fixture import handle\n"
        f"def logged(message):\n"
        f"    with open({str(log)!r}, 'a') as f:\n"
        f"        f.write(message.get('method', '') + '\\n')\n"
        f"    return handle(message)\n"
        f"s.handle = logged\n"
        f"s.main()\n",
        encoding="utf-8",
    )
    return f"{sys.executable} {server}", log


ADD_NUMBERS = {"method": "tools/call", "params": {"name": "add_numbers", "arguments": {"a": 1, "b": 2}}}


def test_mcp_tool_call_is_printed_and_not_sent(tmp_path):
    command, log = _logging_server(tmp_path)
    code, out, err = _run("--mcp-stdio", command, "--dry-run", "add-numbers", "--a", "1", "--b", "2")
    assert code == 0, err
    assert json.loads(out) == ADD_NUMBERS
    methods = log.read_text().split()
    assert "tools/list" in methods
    assert "tools/call" not in methods


def test_session(tmp_path):
    command, log = _logging_server(tmp_path)
    code, _, err = _run("--mcp-stdio", command, "--session-start", "dry")
    assert code == 0, err
    try:
        code, out, err = _run("--session", "dry", "--dry-run", "add-numbers", "--a", "1", "--b", "2")
        assert code == 0, err
        assert json.loads(out) == ADD_NUMBERS
    finally:
        _run("--session-stop", "dry")
    assert "tools/call" not in log.read_text().split()


@pytest.mark.parametrize(
    "action, method, params",
    [
        (
            ["--get-prompt", "greeting", "--prompt-arg", "name=a=b", "--prompt-arg", "style="],
            "prompts/get",
            {"name": "greeting", "arguments": {"name": "a=b", "style": ""}},
        ),
        (["--get-prompt", "greeting"], "prompts/get", {"name": "greeting", "arguments": {}}),
        (["--read-resource", "file:///test/doc.txt"], "resources/read", {"uri": "file:///test/doc.txt"}),
        (
            ["--complete", "greeting:name=Al"],
            "completion/complete",
            {"ref": {"type": "ref/prompt", "name": "greeting"}, "argument": {"name": "name", "value": "Al"}},
        ),
        (
            ["--complete", "db://rows?table={table}:table=us"],
            "completion/complete",
            {"ref": {"type": "ref/resource", "uri": "db://rows?table={table}"}, "argument": {"name": "table", "value": "us"}},
        ),
    ],
    ids=["prompt", "prompt-without-arguments", "resource", "complete-prompt", "complete-resource"],
)
def test_mcp_action_requests_are_printed_without_connecting(tmp_path, action, method, params):
    command, log = _logging_server(tmp_path)
    code, out, err = _run("--mcp-stdio", command, "--dry-run", *action)
    assert code == 0, err
    assert json.loads(out) == {"method": method, "params": params}
    assert not log.exists()


def test_malformed_completion_is_an_error(tmp_path):
    command, log = _logging_server(tmp_path)
    code, out, err = _run("--mcp-stdio", command, "--dry-run", "--complete", "greeting=Al")
    assert code == 1
    assert "--complete could not split 'greeting' into REF:ARG" in err
    assert out == ""
    assert not log.exists()


@pytest.mark.parametrize(
    "action",
    [["--list-prompts"], ["--list-resources"], ["--list-resource-templates"], ["--session-list"]],
    ids=["list-prompts", "list-resources", "list-resource-templates", "session-list"],
)
def test_other_actions_are_refused(action):
    code, out, err = _run("--mcp-stdio", f"{sys.executable} {MCP_SERVER}", "--dry-run", *action)
    assert code == 2
    assert "--dry-run only applies to calling a command, --get-prompt, --read-resource and --complete" in err
    assert out == ""


def test_auth_logout_is_refused():
    code, _, err = _run("--mcp", "https://mcp.example.com/mcp", "--oauth", "--auth-logout", "--dry-run")
    assert code == 2
    assert "--dry-run only applies to calling a command" in err
