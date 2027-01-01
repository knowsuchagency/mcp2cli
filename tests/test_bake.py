"""Tests for bake mode — configuration CRUD and filtered execution."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from conftest import CLI

MCP_SERVER = str(Path(__file__).parent / "mcp_test_server.py")
WRAPPER_SUFFIX = ".cmd" if os.name == "nt" else ""


@pytest.fixture(autouse=True)
def wrapper_home(tmp_path, monkeypatch):
    # Even removing a config with no wrapper_path checks the default bin directory.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def _run(*args, config_dir=None, cache_dir=None, cwd=None):
    env = os.environ.copy()
    if config_dir:
        env["MCP2CLI_CONFIG_DIR"] = str(config_dir)
    if cache_dir:
        env["MCP2CLI_CACHE_DIR"] = str(cache_dir)
    cmd = [*CLI, *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True, encoding="utf-8",
        timeout=30,
        env=env,
        cwd=str(cwd) if cwd else None,
    )


class TestBakeCreateAndUse:
    def test_create_and_list(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        r = _run(
            "bake", "create", "test-echo",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0
        assert "created" in r.stdout

        # bake list
        r = _run("bake", "list", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0
        assert "test-echo" in r.stdout

    def test_create_duplicate_fails(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "dup",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run(
            "bake", "create", "dup",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode != 0
        assert "already exists" in r.stderr

    def test_create_force_overwrite(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "dup",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run(
            "bake", "create", "dup", "--force",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0

    def test_show(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "showme",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            "--exclude", "deploy",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run("bake", "show", "showme", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["source_type"] == "mcp_stdio"
        assert "deploy" in data["exclude"]

    def test_remove(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "removeme",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run("bake", "remove", "removeme", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0
        assert "removed" in r.stdout.lower()

        r = _run("bake", "list", config_dir=cfg_dir, cache_dir=cache_dir)
        assert "removeme" not in r.stdout

    def test_update(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "upd",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run(
            "bake", "update", "upd", "--cache-ttl", "9999",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0

        r = _run("bake", "show", "upd", config_dir=cfg_dir, cache_dir=cache_dir)
        data = json.loads(r.stdout)
        assert data["cache_ttl"] == 9999

    def test_run_baked_list(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "mytools",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run("@mytools", "--list", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0
        assert "echo" in r.stdout
        assert "add-numbers" in r.stdout

    def test_run_baked_execute(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "mytools",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run(
            "@mytools", "echo", "--message", "hello",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0
        assert "hello" in r.stdout

    def test_run_baked_with_include_filter(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "filtered",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            "--include", "echo",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run("@filtered", "--list", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0
        assert "echo" in r.stdout
        assert "add-numbers" not in r.stdout

    def test_run_baked_with_exclude_filter(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "no-deploy",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            "--exclude", "deploy",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run("@no-deploy", "--list", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0
        assert "echo" in r.stdout
        assert "deploy" not in r.stdout

    def test_run_baked_nonexistent(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        r = _run("@nope", "--list", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode != 0
        assert "no baked tool" in r.stderr

    @pytest.mark.parametrize("name", ["petstore", "my-api", "a1", "x-y-z"])
    def test_default_baked_help(self, name, petstore_spec_file):
        plain = _run("--spec", petstore_spec_file, "--help")
        assert plain.returncode == 0, plain.stderr
        assert plain.stdout.startswith("usage: mcp2cli ")
        created = _run("bake", "create", name, "--spec", petstore_spec_file)
        assert created.returncode == 0, created.stderr
        baked = _run(f"@{name}", "--help")
        assert baked.returncode == 0, baked.stderr
        assert baked.stdout == plain.stdout.replace("usage: mcp2cli ", f"usage: {name} ", 1)

    def test_baked_help_uses_name_and_description(self, tmp_path, petstore_server):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        r = _run(
            "bake",
            "create",
            "petstore",
            "--description",
            "petstore cli",
            "--spec",
            f"{petstore_server}/openapi.json",
            config_dir=cfg_dir,
            cache_dir=cache_dir,
        )
        assert r.returncode == 0

        r = _run("@petstore", "-h", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0
        assert "usage: petstore" in r.stdout
        assert "petstore cli" in r.stdout

    @pytest.mark.parametrize("name", ["Bad-Name", "1abc", "Abc", "a_b", "-foo", ""])
    def test_invalid_name_rejected(self, tmp_path, name):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        r = _run(
            "bake", "create", "--spec", "unused.json", "--", name,
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode != 0
        assert "invalid name" in r.stderr

    def test_no_source_rejected(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        r = _run(
            "bake", "create", "nosrc",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode != 0


class TestBakeOpenAPI:
    def test_combined_filters(self, petstore_spec_file):
        result = _run(
            "bake", "create", "pets", "--spec", petstore_spec_file,
            "--methods", "get,post,delete,put", "--include", "*-pet",
            "--exclude", "delete-*,update-*",
        )
        assert result.returncode == 0, result.stderr
        listing = _run("@pets", "--list", "--compact")
        assert listing.returncode == 0, listing.stderr
        assert listing.stdout.strip() == "create-pet get-pet"

    def test_openapi_with_methods_filter(self, tmp_path, petstore_server):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        r = _run(
            "bake", "create", "pets",
            "--spec", f"{petstore_server}/openapi.json",
            "--methods", "GET",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0

        r = _run("@pets", "--list", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0
        assert "list-pets" in r.stdout
        assert "get-pet" in r.stdout
        # POST/DELETE/PUT should be filtered out
        assert "create-pet" not in r.stdout
        assert "delete-pet" not in r.stdout
        assert "update-pet" not in r.stdout

    @pytest.mark.parametrize("filters,name", [
        (["--exclude", "delete-*"], "deleteUser"),
        (["--methods", "POST"], "deleteUser"),
        # This is the alias of deleteUser. Without it, the name must not reach the
        # other operation, which has it as its ID.
        (["--exclude", "delete-user"], "delete-user"),
        (["--methods", "POST"], "delete-user"),
    ])
    def test_filters_apply_to_operation_ids(self, tmp_path, filters, name):
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({"openapi": "3.0.0", "paths": {
            "/v1/users": {"delete": {"operationId": "deleteUser"}, "post": {"operationId": "createUser"}},
            "/v2/users": {"post": {"operationId": "delete-user"}},
        }}))
        created = _run("bake", "create", "users", "--spec", str(spec), "--base-url", "http://a.test", *filters)
        assert created.returncode == 0, created.stderr
        refused = _run("@users", "--dry-run", name)
        assert refused.returncode == 2, refused.stdout
        assert "invalid choice" in refused.stderr
        assert _run("@users", "--dry-run", "createUser").returncode == 0


class TestBakeInstall:
    def test_install_creates_wrapper(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        _run(
            "bake", "create", "inst-test",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run(
            "bake", "install", "inst-test",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0
        assert "Installed wrapper" in r.stdout

        # Verify the wrapper file exists
        wrapper = Path.home() / ".local" / "bin" / ("inst-test" + WRAPPER_SUFFIX)
        assert wrapper.exists()
        content = wrapper.read_text()
        assert "@inst-test" in content
        r = _run("bake", "remove", "inst-test", config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0, r.stderr
        assert not wrapper.exists()

    def test_install_custom_dir(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        custom_dir = tmp_path / "custom_bin"
        _run(
            "bake", "create", "dir-test",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run(
            "bake", "install", "dir-test", "--dir", str(custom_dir),
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0
        assert "Installed wrapper" in r.stdout
        wrapper = custom_dir / ("dir-test" + WRAPPER_SUFFIX)
        assert wrapper.exists()
        content = wrapper.read_text()
        assert "@dir-test" in content
        assert wrapper.stat().st_mode & 0o755

    def test_install_custom_dir_no_path_warning(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        custom_dir = tmp_path / "scripts"
        _run(
            "bake", "create", "warn-test",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        r = _run(
            "bake", "install", "warn-test", "--dir", str(custom_dir),
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0
        assert "may not be in your PATH" not in r.stdout


class TestBakeShowMasking:
    """`bake show` output must be safe to paste, without changing what runs."""

    def _create(self, cfg_dir, cache_dir, name, *extra):
        r = _run(
            "bake", "create", name,
            "--spec", "https://api.example.com/openapi.json",
            *extra,
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0, r.stderr

    def _show(self, cfg_dir, cache_dir, name):
        r = _run("bake", "show", name, config_dir=cfg_dir, cache_dir=cache_dir)
        assert r.returncode == 0, r.stderr
        return r, json.loads(r.stdout)

    @staticmethod
    def _assert_redacted(shown, secret, output):
        # The secret must never reach a terminal, and whatever hint is left
        # behind may be no more than a short prefix of it.
        assert secret not in output
        visible = shown.rstrip("*")
        assert len(visible) <= 4, shown
        assert secret.startswith(visible), shown

    def test_oauth_client_secret_is_redacted(self, tmp_path):
        cfg_dir, cache_dir = tmp_path / "config", tmp_path / "cache"
        secret = "sk-super-secret-value"
        self._create(
            cfg_dir, cache_dir, "mask-lit",
            "--oauth-client-id", "my-client-id",
            "--oauth-client-secret", secret,
        )
        r, cfg = self._show(cfg_dir, cache_dir, "mask-lit")
        self._assert_redacted(cfg["oauth_client_secret"], secret, r.stdout + r.stderr)
        # The client id is not a secret and stays diagnosable.
        assert cfg["oauth_client_id"] == "my-client-id"

    def test_secret_shorter_than_the_hint_is_not_disclosed(self, tmp_path):
        cfg_dir, cache_dir = tmp_path / "config", tmp_path / "cache"
        self._create(
            cfg_dir, cache_dir, "mask-short",
            "--oauth-client-id", "my-client-id",
            "--oauth-client-secret", "abcd",
        )
        r, cfg = self._show(cfg_dir, cache_dir, "mask-short")
        assert "abcd" not in r.stdout + r.stderr
        assert cfg["oauth_client_secret"].strip("*") == ""

    def test_auth_header_value_is_redacted(self, tmp_path):
        cfg_dir, cache_dir = tmp_path / "config", tmp_path / "cache"
        token = "Bearer tok-abcdef123456"
        self._create(cfg_dir, cache_dir, "mask-hdr", "--auth-header", f"Authorization:{token}")
        r, cfg = self._show(cfg_dir, cache_dir, "mask-hdr")
        (header_name, shown), = cfg["auth_headers"]
        # Header names are not secrets — you need them to diagnose auth.
        assert header_name == "Authorization"
        self._assert_redacted(shown, token, r.stdout + r.stderr)

    @pytest.mark.parametrize("ref", ["env:OAUTH_SECRET", "file:/run/secrets/oauth"])
    def test_indirect_references_stay_readable(self, tmp_path, ref):
        cfg_dir, cache_dir = tmp_path / "config", tmp_path / "cache"
        self._create(
            cfg_dir, cache_dir, "mask-ref",
            "--oauth-client-secret", ref,
            "--auth-header", f"X-Key:{ref}",
        )
        _, cfg = self._show(cfg_dir, cache_dir, "mask-ref")
        assert cfg["oauth_client_secret"] == ref
        assert cfg["auth_headers"] == [["X-Key", ref]]

    def test_masking_does_not_change_what_the_baked_tool_sends(self, tmp_path):

        cfg_dir, cache_dir = tmp_path / "config", tmp_path / "cache"
        secret, token = "sk-super-secret-value", "Bearer tok-abcdef123456"
        self._create(
            cfg_dir, cache_dir, "mask-run",
            "--oauth-client-id", "my-client-id",
            "--oauth-client-secret", secret,
            "--auth-header", f"Authorization:{token}",
        )
        self._show(cfg_dir, cache_dir, "mask-run")

        stored = json.loads((cfg_dir / "baked.json").read_text())["mask-run"]
        assert stored["oauth_client_secret"] == secret
        assert stored["auth_headers"] == [["Authorization", token]]


class TestBakeRemoveWrapperSafety:
    """`bake remove` must only delete wrappers mcp2cli itself installed."""

    @pytest.fixture
    def tool(self):
        result = _run("bake", "create", "mytool", "--mcp", "https://example.com/mcp")
        assert result.returncode == 0, result.stderr
        return "mytool" + WRAPPER_SUFFIX

    def _remove(self, cwd=None):
        result = _run("bake", "remove", "mytool", cwd=cwd)
        assert result.returncode == 0, result.stderr
        assert _run("bake", "show", "mytool").returncode != 0

    @pytest.mark.parametrize("custom", [False, True])
    def test_foreign_default_file_is_preserved(self, tool, wrapper_home, tmp_path, custom):
        victim = wrapper_home / ".local" / "bin" / tool
        victim.parent.mkdir(parents=True)
        victim.write_text("unrelated executable")
        scripts = tmp_path / "scripts"
        if custom:
            result = _run("bake", "install", "mytool", "--dir", str(scripts))
            assert result.returncode == 0, result.stderr
            assert (scripts / tool).is_file()
        self._remove()
        assert victim.read_text() == "unrelated executable"
        assert not (scripts / tool).exists()

    def test_symlinked_install_dir(self, tool, tmp_path):
        real = tmp_path / "real_bin"
        real.mkdir()
        neighbour = real / "other"
        neighbour.write_text("unrelated executable")
        link = tmp_path / "link_bin"
        if os.name == "nt":
            # Directory junctions don't require Windows symlink privileges.
            subprocess.run(["cmd", "/c", "mklink", "/J", link, real], check=True)
        else:
            link.symlink_to(real, target_is_directory=True)
        result = _run("bake", "install", "mytool", "--dir", str(link))
        assert result.returncode == 0, result.stderr
        assert (real / tool).is_file()
        self._remove()
        assert not (real / tool).exists()
        assert neighbour.read_text() == "unrelated executable"

    def test_legacy_relative_recorded_path_is_left_alone(self, tool, tmp_path):
        scripts = tmp_path / "scripts"
        result = _run("bake", "install", "mytool", "--dir", str(scripts))
        assert result.returncode == 0, result.stderr
        original = (scripts / tool).read_bytes()
        # Older versions stored --dir verbatim, relative to an unknown cwd.
        config = Path(os.environ["MCP2CLI_CONFIG_DIR"]) / "baked.json"
        tools = json.loads(config.read_text())
        tools["mytool"]["wrapper_path"] = str(Path("scripts") / tool)
        config.write_text(json.dumps(tools))
        self._remove(cwd=tmp_path)
        assert (scripts / tool).read_bytes() == original


class TestBakeRemoveAcrossWorkingDirectories:
    """End-to-end: `--dir ./scripts` in one directory, `remove` from another."""

    def test_relative_install_dir_survives_a_change_of_directory(self, tmp_path):
        cfg_dir = tmp_path / "config"
        cache_dir = tmp_path / "cache"
        project = tmp_path / "project"
        elsewhere = tmp_path / "elsewhere"
        project.mkdir()
        (elsewhere / "scripts").mkdir(parents=True)

        r = _run(
            "bake", "create", "reltool",
            "--mcp-stdio", f"{sys.executable} {MCP_SERVER}",
            config_dir=cfg_dir, cache_dir=cache_dir,
        )
        assert r.returncode == 0, r.stderr

        r = _run(
            "bake", "install", "reltool", "--dir", "./scripts",
            config_dir=cfg_dir, cache_dir=cache_dir, cwd=project,
        )
        assert r.returncode == 0, r.stderr
        installed = project / "scripts" / ("reltool" + WRAPPER_SUFFIX)
        assert installed.exists()

        decoy = elsewhere / "scripts" / ("reltool" + WRAPPER_SUFFIX)
        decoy.write_text(installed.read_text())

        r = _run(
            "bake", "remove", "reltool",
            config_dir=cfg_dir, cache_dir=cache_dir, cwd=elsewhere,
        )
        assert r.returncode == 0, r.stderr
        assert not installed.exists(), "the wrapper we installed was not removed"
        assert decoy.exists(), "a same-named file below the new cwd was deleted"


@pytest.fixture
def two_apis():
    """Two servers with the same OpenAPI document, each keeping the requests it receives."""
    servers = []
    for _ in range(2):
        class Handler(BaseHTTPRequestHandler):
            requests = []

            def log_message(self, *args):
                pass

            def do_GET(self):
                self.requests.append((self.path, self.headers.get("X-Key")))
                body = json.dumps({
                    "openapi": "3.0.0", "info": {"title": "Pets", "version": "1"},
                    "paths": {"/pets": {"get": {"operationId": "listPets", "parameters": [
                        {"name": "spec", "in": "query", "schema": {"type": "string"}},
                    ]}}},
                } if self.path == "/spec.json" else []).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
    yield [(f"http://127.0.0.1:{s.server_port}", s.RequestHandlerClass.requests) for s in servers]
    for server in servers:
        server.shutdown()
        server.server_close()


class TestBakedSource:
    """A saved tool always uses its saved source."""

    def _bake(self, *options):
        result = _run("bake", "create", "pets", *options)
        assert result.returncode == 0, result.stderr
        return lambda *args: _run("@pets", *args)

    def test_saved_source_and_command_flags(self, two_apis):
        (api, requests), (other, others) = two_apis
        pets = self._bake("--spec", f"{api}/spec.json", "--auth-header", "X-Key:one")
        assert pets("list-pets").returncode == 0
        assert pets("--spec", f"{api}/spec.json", "list-pets", "--spec", "a").returncode == 0
        assert requests == [("/spec.json", "one"), ("/pets", "one"), ("/pets?spec=a", "one")]
        assert others == []

    @pytest.mark.parametrize("kind", ["--spec", "--graphql", "--mcp"])
    @pytest.mark.parametrize("change", [
        ["--spec", "{}/spec.json"], ["--spec={}/spec.json"], ["--graphql", "{}/graphql"], ["--mcp", "{}/mcp"],
        ["--spec", "", "--mcp", "{}/mcp"], ["--mcp", "", "--graphql={}/graphql"], ["--graphql", "", "--spec", "{}/spec.json"],
        ["--base-url", "{}"],
    ])
    def test_another_source_is_refused(self, two_apis, kind, change):
        (api, requests), (other, others) = two_apis
        pets = self._bake(kind, f"{api}/spec.json", "--auth-header", "X-Key:one")
        for action in (["--list"], ["list-pets"]):
            result = pets(*(part.format(other) for part in change), *action)
            assert result.returncode != 0
            assert "mcp2cli bake create" in result.stderr
        assert requests == others == []

    def test_another_command_is_refused(self, tmp_path):
        marker = tmp_path / "started"
        script = tmp_path / "other.py"
        script.write_text(f"open({str(marker)!r}, 'w').close()")
        pets = self._bake("--mcp-stdio", f"{sys.executable} {MCP_SERVER}", "--env", "KEY=one")
        assert "echo" in pets("--list").stdout
        assert pets("--mcp-stdio", f"{sys.executable} {script}", "--list").returncode != 0
        assert not marker.exists()

    def test_test_server_without_credentials(self, two_apis):
        (api, requests), (other, others) = two_apis
        pets = self._bake("--spec", f"{api}/spec.json", "--exclude", "delete-*")
        result = pets("--base-url", other, "list-pets")
        assert result.returncode == 0, result.stderr
        assert requests == [("/spec.json", None)]
        assert others == [("/pets", None)]

    def test_installed_wrapper(self, two_apis, tmp_path):
        (api, requests), (other, others) = two_apis
        self._bake("--spec", f"{api}/spec.json", "--auth-header", "X-Key:one")
        assert _run("bake", "install", "pets", "--dir", str(tmp_path / "bin")).returncode == 0
        wrapper = str(tmp_path / "bin" / ("pets" + WRAPPER_SUFFIX))
        for change in (["--spec", f"{other}/spec.json"], ["--base-url", other]):
            result = subprocess.run([wrapper, *change, "list-pets"], capture_output=True, text=True, timeout=30)
            assert result.returncode != 0
            assert "mcp2cli bake create" in result.stderr
        assert requests == others == []
        assert subprocess.run([wrapper, "list-pets"], capture_output=True, timeout=30).returncode == 0
        assert requests[-1] == ("/pets", "one")
