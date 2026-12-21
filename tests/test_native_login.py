"""Exercise login decisions through the native process and real HTTP transport."""

import json
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

import pytest

from conftest import CLI


def cli(*args):
    return subprocess.run([*CLI, *args], input="", capture_output=True, text=True, timeout=10)


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.delenv("MCP2CLI_COMMAND", raising=False)
    monkeypatch.delenv("MCP2CLI_DEBUG", raising=False)
    monkeypatch.setenv("BROWSER", str(tmp_path / "no-browser"))

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body=None, **headers):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            if body is not None:
                self.wfile.write(json.dumps(body).encode())

        def handle_request(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            path = urlsplit(self.path).path
            auth = self.headers.get("Authorization")
            http.requests.append((self.command, path, auth))
            if path == "/.well-known/oauth-authorization-server":
                return self.reply(200, {
                    "issuer": http.url, "authorization_endpoint": http.url + "/authorize",
                    "token_endpoint": http.url + "/token",
                    "code_challenge_methods_supported": http.challenge_methods,
                })
            if path.startswith("/.well-known/"):
                return self.reply(404)
            if path == "/token":
                http.forms.append(parse_qs(body.decode()))
                if http.reject_refresh and http.forms[-1]["grant_type"] == ["refresh_token"]:
                    return self.reply(400, {"error": "invalid_grant"})
                return self.reply(200, {
                    "access_token": "stored", "token_type": "Bearer",
                    "expires_in": 3600, "refresh_token": "renew",
                })
            if http.post_only and self.command == "GET":
                return self.reply(405)
            if http.scope:
                return self.reply(403, **{"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="write"'})
            if http.public is not None:
                return self.reply(http.public)
            if auth != "Bearer stored":
                return self.reply(401, **{"WWW-Authenticate": "Bearer"})
            if self.command == "DELETE":
                http.closed = self.headers.get("Mcp-Session-Id")
                return self.reply(204)
            if self.command == "POST":
                message = json.loads(body)
                http.methods.append(message["method"])
                if message["method"] == "notifications/initialized":
                    return self.reply(202)
                return self.reply(200, {
                    "jsonrpc": "2.0", "id": message["id"],
                    "result": {"protocolVersion": message["params"]["protocolVersion"]},
                }, **{"Mcp-Session-Id": "session"})
            return self.reply(http.authorized)

        do_GET = do_POST = do_DELETE = handle_request

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        http.url = f"http://127.0.0.1:{http.server_port}"
        http.endpoint = http.url + "/mcp"
        http.requests, http.forms, http.methods = [], [], []
        http.scope = http.post_only = http.reject_refresh = False
        http.closed = http.public = None
        http.authorized = 200
        http.challenge_methods = ["S256"]
        thread = threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield http
        finally:
            http.shutdown()
            thread.join()


@pytest.mark.parametrize("source", ["--mcp", "--graphql", "--spec"])
def test_piped_login_required(server, source, monkeypatch):
    monkeypatch.setenv("MCP2CLI_DEBUG", "1")
    url = server.endpoint
    suffix = "?signature=hidden" if source == "--mcp" else "?signature=hidden#private"
    result = cli(source, url + suffix, "--oauth", "--list")
    assert result.returncode == 3
    assert not result.stdout
    assert result.stderr == (
        f"Error: login required for {url}. Run: mcp2cli {source} {url} --oauth --auth-login\n"
    )
    assert len(server.requests) == 1  # No discovery, registration or transport fallback.


@pytest.mark.skipif(not hasattr(os, "openpty"), reason="requires a POSIX pseudo-terminal")
@pytest.mark.parametrize("stdin_tty,stderr_tty", [(True, False), (False, True), (True, True)])
def test_both_terminals_required(server, stdin_tty, stderr_tty):
    # Reject PKCE at discovery so the interactive case never waits for a callback.
    server.challenge_methods = ["plain"]
    master, slave = os.openpty()
    try:
        result = subprocess.run(
            [*CLI, "--mcp", server.endpoint, "--oauth", "--list"],
            stdin=slave if stdin_tty else subprocess.DEVNULL,
            stderr=slave if stderr_tty else subprocess.PIPE,
            timeout=10,
        )
    finally:
        os.close(slave)
        os.close(master)
    interactive = stdin_tty and stderr_tty
    assert result.returncode == (1 if interactive else 3)
    assert any(path.startswith("/.well-known/") for _, path, _ in server.requests) == interactive


def test_manual_callback_without_login_flag_prompts_on_pipe(server):
    result = cli("--mcp", server.endpoint, "--oauth-client-id", "native",
                 "--oauth-manual-callback", "--list")
    assert result.returncode == 1
    assert "Paste the full callback URL" in result.stderr
    assert "stdin closed" in result.stderr


def test_session_start_reports_login(server):
    result = cli("--mcp", server.endpoint, "--oauth", "--session-start", "jira")
    assert result.returncode == 3
    assert result.stderr.endswith(f"Run: mcp2cli --mcp {server.endpoint} --oauth --auth-login\n")


def test_login_hint_keeps_references_and_quotes_scope(server, monkeypatch):
    monkeypatch.setenv("ENDPOINT", server.endpoint + "?secret=hidden")
    monkeypatch.setenv("CLIENT", "private-id")
    monkeypatch.setenv("SECRET", "private-secret")
    args = ["--mcp", "env:ENDPOINT", "--oauth-client-id", "env:CLIENT", "--oauth-scope", "read write",
            "--oauth-flow", "authorization_code", "--oauth-client-secret"]
    for secret, expected in [("env:SECRET", "env:SECRET"), ("literal", "'<client-secret>'")]:
        result = cli(*args, secret)
        assert result.returncode == 3
        assert result.stderr == (
            "Error: login required for env:ENDPOINT. Run: mcp2cli --mcp env:ENDPOINT --oauth "
            f"--oauth-client-id env:CLIENT --oauth-client-secret {expected} "
            "--oauth-scope 'read write' --oauth-flow authorization_code --auth-login\n"
        )


def test_baked_and_wrapped_hints(server, monkeypatch):
    result = cli("bake", "create", "jira", "--mcp", server.endpoint, "--oauth")
    assert result.returncode == 0, result.stderr
    result = cli("@jira", "--list")
    assert result.returncode == 3
    assert result.stderr.endswith("Run: mcp2cli @jira --auth-login\n")
    monkeypatch.setenv("MCP2CLI_COMMAND", "mcp-jira")
    result = cli("@jira")
    assert result.returncode == 3
    assert result.stderr.endswith("Run: mcp-jira --auth-login\n")


def test_login_requires_oauth(server):
    result = cli("--mcp", server.endpoint, "--auth-login")
    assert result.returncode == 1
    assert "--auth-login requires --oauth" in result.stderr
    assert not server.requests


@pytest.mark.parametrize("status", [200, 403, 503])
def test_login_rejects_unauthenticated_response(server, status):
    server.public = status
    result = cli("--mcp", server.endpoint + "?key=hidden", "--oauth", "--auth-login",
                 "--auth-header", "Authorization:Bearer unrelated")
    assert result.returncode == 1
    assert f"login for {server.endpoint} did not complete: the server answered HTTP {status}" in result.stderr
    assert "hidden" not in result.stderr
    assert "nothing was stored" in result.stderr


@pytest.mark.parametrize("status", [401, 403, 503])
def test_login_rejects_failed_authenticated_response(server, status):
    server.authorized = status
    result = cli("--mcp", server.endpoint, "--oauth-client-id", "bot",
                 "--oauth-client-secret", "secret", "--auth-login")
    assert result.returncode == 1
    assert f"HTTP {status}" in result.stderr
    assert server.requests[-1] == ("GET", "/mcp", "Bearer stored")


def test_post_only_login_initializes_and_closes_without_tools(server):
    server.post_only = True
    result = cli("--mcp", server.endpoint, "--oauth-client-id", "bot",
                 "--oauth-client-secret", "secret", "--auth-login", "--list")
    assert result.returncode == 0, result.stderr
    assert server.methods == ["initialize"]
    assert server.closed == "session"
    assert result.stderr == f"logged in: {server.endpoint}\n"


@pytest.mark.parametrize("manual", [False, True])
def test_explicit_login_and_scope_step_up(server, manual):
    args = ["--mcp", server.endpoint, "--oauth-client-id", "native"]
    login = [*CLI, *args, "--auth-login"]
    if manual:
        login.append("--oauth-manual-callback")
    # Read the generated state from the printed URL. Bound both the initial
    # prompt and the exchange so a callback regression never hangs the suite.
    with ThreadPoolExecutor(max_workers=1) as pool, subprocess.Popen(
        login, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as proc:
        try:
            def prompt():
                return next(line for line in proc.stderr if "/authorize?" in line)

            line = pool.submit(prompt).result(timeout=10)
            query = parse_qs(urlsplit(line[line.index(server.url):].strip()).query)
            callback = query["redirect_uri"][0] + "?code=code&state=" + query["state"][0]
            if not manual:
                with urlopen(callback, timeout=5) as response:
                    assert response.status == 200
            stdout, stderr = proc.communicate(callback + "\n" if manual else None, timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
    assert proc.returncode == 0, stderr
    assert not stdout
    assert stderr.endswith(f"logged in: {server.endpoint}\n")
    assert server.forms[0]["code"] == ["code"]
    assert server.requests[-1] == ("GET", "/mcp", "Bearer stored")
    server.requests.clear()
    root = Path(os.environ["MCP2CLI_CACHE_DIR"]) / "oauth"
    meta, = root.glob("*/tokens_meta.json")
    original = meta.read_bytes()
    meta.write_text('{"expires_at": 1}')
    result = cli(*args, "--auth-status")
    assert (result.returncode, result.stdout, result.stderr) == (0, "refreshable\n", "")
    assert not server.requests
    meta.write_bytes(original)
    server.scope = True
    result = cli(*args, "--list")
    assert result.returncode == 3
    assert result.stderr.endswith("--oauth-client-id native --auth-login\n")
    assert server.requests == [("POST", "/mcp", "Bearer stored")]
    server.scope = False

    # The session daemon has no terminal even if the client that started it did.
    started = cli(*args, "--session-start", "headless")
    assert started.returncode == 0, started.stderr
    try:
        server.scope = True
        result = cli("--session", "headless", "--list")
        assert result.returncode == 3
        assert result.stderr.endswith("--oauth-client-id native --auth-login\n")
    finally:
        server.scope = False
        assert cli("--session-stop", "headless").returncode == 0

    # Reject the cached access token before expiry, then reject its refresh.
    server.public = 401
    server.reject_refresh = True
    result = cli(*args, "--list")
    assert result.returncode == 3
    assert result.stderr.endswith("--oauth-client-id native --auth-login\n")
    assert [f["grant_type"] for f in server.forms] == [["authorization_code"], ["refresh_token"]]


@pytest.mark.parametrize("source", ["--mcp", "--graphql", "--spec"])
def test_offline_login_lifecycle(server, source, monkeypatch):
    root = Path(os.environ["MCP2CLI_CACHE_DIR"]) / "oauth"
    user = [source, server.endpoint, "--oauth-client-id", "native"]
    result = cli(*user, "--auth-status")
    assert (result.returncode, result.stdout, result.stderr) == (3, "absent\n", "")
    assert not root.exists() and not server.requests

    monkeypatch.setenv("MCP2CLI_TEST_SECRET", "private")
    machine = [*user, "--oauth-client-secret", "env:MCP2CLI_TEST_SECRET"]
    assert cli(*machine, "--auth-login").returncode == 0
    server.requests.clear()
    monkeypatch.delenv("MCP2CLI_TEST_SECRET")
    record, = root.glob("*/tokens.json")
    # Ordinary login scrubs legacy client secrets. Status must be read-only.
    legacy = record.with_name("client.json")
    legacy.write_text('{"client_secret": "legacy"}')
    legacy.chmod(0o600)
    before = {p.name: p.read_bytes() for p in record.parent.iterdir()}
    assert cli(*user, "--auth-status").stdout == "absent\n"
    result = cli(*machine, "--auth-header", "X-Secret:env:MISSING_HEADER", "--auth-status")
    assert (result.returncode, result.stdout, result.stderr) == (0, "valid\n", "")
    assert {p.name: p.read_bytes() for p in record.parent.iterdir()} == before
    assert cli(*user, "--auth-logout").returncode == 0
    assert record.exists()
    for _ in range(2):
        assert cli(*machine, "--auth-logout").returncode == 0
        assert not list(record.parent.glob("*.json"))
    result = cli(*user, "--oauth-flow", "client_credentials", "--auth-status")
    assert (result.returncode, result.stdout) == (0, "refreshable\n")
    assert not server.requests


def test_offline_baked_status_and_conflicting_actions(server):
    assert cli("bake", "create", "demo", "--mcp", server.endpoint, "--oauth").returncode == 0
    assert cli("@demo", "--auth-status").stdout == "absent\n"
    assert cli("@demo", "--auth-logout").returncode == 0
    for action in ["--auth-status", "--auth-logout"]:
        assert cli("--mcp", server.endpoint, action).returncode != 0
        assert cli("@demo", action, "--auth-login").returncode != 0
    assert cli("@demo", "--auth-status", "--auth-logout").returncode != 0
    assert not server.requests
