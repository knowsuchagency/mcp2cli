"""Exercise native OAuth through the CLI and a loopback authorization server."""

import base64
import hashlib
import json
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import CLI


class TestOAuthCLIValidation:
    """Tests for OAuth CLI argument validation."""

    def _run(self, *args) -> subprocess.CompletedProcess:
        cmd = [*CLI, *args]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=10)

    def test_client_id_without_secret_accepted(self, mcp_http_server):
        """--oauth-client-id alone is valid (pre-configured client, no DCR)."""
        r = self._run("--mcp", mcp_http_server, "--oauth-client-id", "my-id", "--list")
        assert r.returncode == 0, r.stderr
        assert "--oauth-client-secret" not in r.stderr

    def test_client_secret_without_id_errors(self):
        r = self._run("--mcp", "https://example.com/mcp", "--oauth-client-secret", "secret", "--list")
        assert r.returncode != 0
        assert "--oauth-client-id" in r.stderr

    def test_oauth_with_stdio_errors(self):
        r = self._run("--mcp-stdio", "echo test", "--oauth", "--list")
        assert r.returncode != 0
        assert "not supported with --mcp-stdio" in r.stderr

    def test_oauth_with_spec_accepted(self, petstore_server):
        r = self._run("--spec", f"{petstore_server}/openapi.json", "--oauth", "--list")
        assert r.returncode == 0, r.stderr

    def test_oauth_with_graphql_accepted(self, graphql_server):
        r = self._run("--graphql", graphql_server, "--oauth", "--list")
        assert r.returncode == 0, r.stderr

    def test_oauth_with_local_spec_needs_base_url(self):
        """--oauth with a local spec file requires --base-url for OAuth discovery."""
        r = self._run("--spec", "./local.json", "--oauth", "--list")
        assert r.returncode != 0
        assert "--base-url" in r.stderr

    def test_oauth_flags_in_help(self):
        r = self._run("--help")
        assert "--oauth" in r.stdout
        assert "--oauth-client-id" in r.stdout
        assert "--oauth-client-secret" in r.stdout
        assert "--oauth-scope" in r.stdout
        assert "--oauth-redirect-uri" in r.stdout
        assert "--oauth-flow" in r.stdout
        assert "--oauth-manual-callback" in r.stdout

    def test_env_secret_in_client_id(self, mcp_http_server):
        """--oauth-client-id env:VAR should resolve from environment."""
        env = {**os.environ, "MCP2CLI_TEST_ID": "resolved-id"}
        cmd = [
            *CLI,
            "--mcp", mcp_http_server,
            "--oauth-client-id", "env:MCP2CLI_TEST_ID",
            "--oauth-client-secret", "literal-secret",
            "--list",
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=10, env=env)
        assert r.returncode == 0, r.stderr
        assert "environment variable" not in r.stderr

    def test_env_secret_missing_var_errors(self):
        r = self._run(
            "--mcp", "https://example.com/mcp",
            "--oauth-client-id", "env:NONEXISTENT_VAR_99999",
            "--oauth-client-secret", "secret",
            "--list",
        )
        assert r.returncode != 0
        assert "NONEXISTENT_VAR_99999" in r.stderr

    def test_redirect_without_port(self, mcp_http_server):
        r = self._run("--mcp", mcp_http_server, "--oauth", "--oauth-redirect-uri",
                      "http://localhost/callback", "--list")
        assert r.returncode != 0
        assert "--oauth-redirect-uri" in r.stderr and "port" in r.stderr

    def test_missing_secret_file(self, tmp_path):
        missing = str(tmp_path / "missing-secret")
        r = self._run("--mcp", "https://example.com/mcp", "--oauth-client-id", "bot",
                      "--oauth-client-secret", f"file:{missing}", "--list")
        assert r.returncode != 0
        assert "cannot open secret file" in r.stderr
        assert missing not in r.stderr


@pytest.fixture
def api(graphql_schema):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, payload=None, **headers):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if payload is not None:
                self.wfile.write(json.dumps(payload).encode())

        def respond(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            path = urlsplit(self.path).path
            if path == "/.well-known/oauth-authorization-server":
                return self.reply(200, {
                    "issuer": http.url, "authorization_endpoint": http.url + "/authorize",
                    "token_endpoint": http.url + "/token", "registration_endpoint": http.url + "/register",
                    "code_challenge_methods_supported": ["S256"],
                })
            if path.startswith("/.well-known/"):
                return self.reply(404)
            if path == "/register":
                http.registrations.append(json.loads(body))
                return self.reply(201, {"client_id": "dynamic"})
            if path == "/token":
                http.exchanges.append((self.headers.get("Authorization"), parse_qs(body.decode())))
                return self.reply(200, {
                    "access_token": f"token-{len(http.exchanges)}", "token_type": "Bearer",
                    "refresh_token": "renew", "expires_in": 3600,
                })
            http.requests.append((self.path, self.headers, body))
            if not self.headers.get("Authorization"):
                if http.step_up:
                    return self.reply(403, **{"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="write"'})
                return self.reply(401, **{"WWW-Authenticate": "Bearer"})
            if path == "/graphql" and self.command == "POST":
                if "__schema" in json.loads(body)["query"]:
                    return self.reply(200, {"data": {"__schema": graphql_schema}})
                return self.reply(200, {"data": {"users": [{"id": "1"}]}})
            if path == "/spec":
                return self.reply(200, {
                    "openapi": "3.0.0", "servers": [{"url": http.url}],
                    "paths": {
                        "/status": {"get": {"operationId": "status", "parameters": [
                            {"name": "tag", "in": "query", "schema": {"type": "string"}},
                        ]}},
                        "/upload": {"post": {"operationId": "upload", "requestBody": {"content": {
                            "multipart/form-data": {"schema": {"type": "object", "properties": {
                                "file": {"type": "string", "format": "binary"}, "caption": {"type": "string"},
                            }}},
                        }}}},
                    },
                })
            if http.failure:
                self.send_response(http.failure)
                self.send_header("Location", "/redirected")
                self.end_headers()
                self.wfile.write(b"request rejected")
                return
            self.reply(200, {"ok": True})

        do_GET = do_POST = respond

    with HTTPServer(("127.0.0.1", 0), Handler) as http:
        http.url = f"http://127.0.0.1:{http.server_port}"
        http.requests, http.exchanges, http.registrations = [], [], []
        http.failure = None
        http.step_up = False
        thread = threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield http
        finally:
            http.shutdown()
            thread.join()


def cli(*args, stdin=""):
    return subprocess.run([*CLI, *args], input=stdin, capture_output=True, text=True, timeout=10)


@pytest.fixture(params=[False, True], ids=["valid", "expired"])
def authenticated_request(api, tmp_path, monkeypatch, request):
    """Obtain a grant, optionally expire it, and check one authenticated request."""
    expired = request.param
    secret = tmp_path / "secret"
    secret.write_text("literal-secret\n")
    monkeypatch.setenv("CLIENT", "client")

    def run(source, *command):
        path = "/graphql" if source == "--graphql" else "/spec"
        args = [source, api.url + path, "--oauth-client-id", "env:CLIENT",
                "--oauth-client-secret", f"file:{secret}", "--json"]
        login = cli(*args, "--auth-login")
        assert login.returncode == 0, login.stderr
        basic = "Basic " + base64.b64encode(b"client:literal-secret").decode()
        (auth, grant), = api.exchanges
        assert auth == basic and grant["grant_type"] == ["client_credentials"]
        # Warm only the schema so expiry is exercised on the command itself.
        if command != ("--list",):
            listed = cli(*args, "--list")
            assert listed.returncode == 0, listed.stderr
        api.requests.clear()
        store, = (Path(os.environ["MCP2CLI_CACHE_DIR"]) / "oauth").iterdir()
        if expired:
            (store / "tokens_meta.json").write_text('{"expires_at": 1}')
        result = cli(*args, *command)
        assert result.returncode == 0, result.stderr
        assert len(api.exchanges) == (2 if expired else 1)
        if expired:
            _, form = api.exchanges[-1]
            assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["renew"]
        token = "token-2" if expired else "token-1"
        assert json.loads((store / "tokens.json").read_text())["access_token"] == token
        (path, headers, body), = api.requests
        assert headers["Authorization"] == f"Bearer {token}"
        return result.stdout, path, headers, body

    return run


def test_authenticated_openapi_schema(authenticated_request):
    output, path, _, _ = authenticated_request("--spec", "--list")
    assert path == "/spec" and "status" in output


def test_authenticated_openapi_call(authenticated_request):
    output, path, _, _ = authenticated_request("--spec", "status", "--tag", "a b")
    assert urlsplit(path).path == "/status"
    assert parse_qs(urlsplit(path).query) == {"tag": ["a b"]}
    assert json.loads(output) == {"ok": True}


def test_authenticated_graphql_schema(authenticated_request):
    output, path, _, body = authenticated_request("--graphql", "--list")
    assert path == "/graphql" and "__schema" in json.loads(body)["query"]
    assert "users" in output


def test_authenticated_graphql_call(authenticated_request):
    output, path, _, body = authenticated_request("--graphql", "users")
    assert path == "/graphql" and "users" in json.loads(body)["query"]
    assert json.loads(output) == [{"id": "1"}]


def test_authenticated_upload(authenticated_request, tmp_path):
    upload = tmp_path / "payload.bin"
    contents = bytes(range(256)) * 513
    upload.write_bytes(contents)
    output, path, headers, body = authenticated_request(
        "--spec", "upload", "--file", str(upload), "--caption", "测试 café",
    )
    assert path == "/upload" and json.loads(output) == {"ok": True}
    message = BytesParser(policy=default).parsebytes(
        f"Content-Type: {headers['Content-Type']}\r\n\r\n".encode() + body,
    )
    assert message.get_content_type() == "multipart/form-data"
    boundary = message.get_boundary().encode()
    assert body.startswith(b"--" + boundary + b"\r\n")
    assert body.endswith(b"--" + boundary + b"--\r\n")
    parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
    assert parts["file"].get_filename() == "payload.bin"
    assert parts["file"].get_payload(decode=True) == contents
    assert parts["caption"].get_payload(decode=True) == "测试 café".encode()


@pytest.mark.parametrize("status", [302, 403, 500])
def test_http_errors_without_redirect(api, status):
    api.failure = status
    result = cli("--spec", api.url + "/spec", "--oauth-client-id", "bot", "--oauth-client-secret", "secret", "status")
    assert result.returncode == 1
    assert f"HTTP {status}: request rejected" in result.stderr
    assert [(path, h.get("Authorization")) for path, h, _ in api.requests] == [
        ("/spec", None), ("/spec", "Bearer token-1"), ("/status", "Bearer token-1"),
    ]


def test_manual_paste_exhaustion(api):
    result = cli("--mcp", api.url + "/mcp", "--oauth-client-id", "app", "--oauth-manual-callback",
                 "--auth-login", stdin="  \nstate=xyz\ncode=abc\nerror=should_not_read\n")
    assert result.returncode == 1
    assert result.stderr.count("Paste the full callback URL") == 3
    assert "No callback URL" in result.stderr
    assert "no 'code' parameter" in result.stderr and "no 'state' parameter" in result.stderr
    assert "should_not_read" not in result.stderr
    assert not api.exchanges


@pytest.mark.parametrize("step_up", [False, True])
def test_manual_pkce(api, step_up):
    api.step_up = step_up
    args = [*CLI, "--mcp", api.url + "/mcp", "--oauth", "--oauth-manual-callback", "--auth-login"]
    if step_up:
        # Manual login must work even if the chosen callback port is occupied.
        args += ["--oauth-client-id", "app", "--oauth-redirect-uri", api.url + "/callback"]
    with ThreadPoolExecutor(max_workers=1) as pool, subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as proc:
        try:
            def prompt():
                return next(line for line in proc.stderr if "/authorize?" in line)

            line = pool.submit(prompt).result(timeout=10)
            assert line.startswith(api.url + "/authorize?")
            q = parse_qs(urlsplit(line.strip()).query)
            redirect = q["redirect_uri"][0]
            assert urlsplit(redirect).port
            if step_up:
                assert redirect == api.url + "/callback"
                assert q["scope"] == ["write"]
                assert not api.registrations
            else:
                registration, = api.registrations
                assert registration["redirect_uris"] == [redirect]
            query = f"code=a%2Fb%3Dc&state={q['state'][0]}&iss="
            pasted = query if step_up else f'  "{redirect}?{query}"  '
            stdout, stderr = proc.communicate("oops\n" + pasted + "\n", timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
    assert proc.returncode == 0, stderr
    assert not stdout and "attempt(s) left" in stderr
    (_, form), = api.exchanges
    assert form["redirect_uri"] == [redirect] and form["code"] == ["a/b=c"]
    verifier = form["code_verifier"][0]
    digest = hashlib.sha256(verifier.encode()).digest()
    assert q["code_challenge"] == [base64.urlsafe_b64encode(digest).decode().rstrip("=")]
    assert q["code_challenge_method"] == ["S256"]
    assert api.requests[-1][1]["Authorization"] == "Bearer token-1"
