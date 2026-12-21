"""Session startup diagnostics and confidentiality at the process boundary."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from conftest import CLI


def test_failed_daemon_reports_through_the_session_log(session_home):
    dead_server = "mcp2cli-nonexistent-test-server"
    result = subprocess.run(
        [*CLI, "--mcp-stdio", dead_server, "--session-start", "broken"],
        capture_output=True, encoding="utf-8", timeout=30,
    )
    try:
        assert result.returncode == 1
        assert "session daemon exited with code 1" in result.stderr
        log = (session_home / "broken.log").read_text(encoding="utf-8")
        assert "cannot start MCP server" in log
        assert dead_server in log
        assert not (session_home / "broken.sock").exists()
        assert not (session_home / "broken.json").exists()
    finally:
        subprocess.check_call([*CLI, "--session-stop", "broken"], timeout=10)


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_running_daemon_keeps_credentials_private(
    session_home, transport, mcp_test_server_cmd, mcp_http_server
):
    source = (
        ["--mcp-stdio", mcp_test_server_cmd]
        if transport == "stdio"
        else ["--mcp", f"{mcp_http_server}?token=fixture-url-secret"]
    )
    meta_path = session_home / "private.json"
    try:
        subprocess.check_call(
            [*CLI, *source, "--auth-header", "Authorization:Bearer fixture-header-secret",
             "--env", "API_KEY=fixture-env-secret", "--session-start", "private"],
            timeout=30,
        )
        metadata = meta_path.read_bytes()
        pid = json.loads(metadata)["pid"]
        if os.name != "nt":
            assert session_home.stat().st_mode & 0o777 == 0o700
            assert meta_path.stat().st_mode & 0o777 == 0o600
            assert (session_home / "private.log").stat().st_mode & 0o777 == 0o600
        exposed = [metadata]
        if Path("/proc/self/cmdline").exists():
            exposed.append(Path(f"/proc/{pid}/cmdline").read_bytes())
        for data in exposed:
            assert b"fixture-url-secret" not in data
            assert b"fixture-header-secret" not in data
            assert b"fixture-env-secret" not in data
        result = subprocess.check_output(
            [*CLI, "--session", "private", "echo", "--message", "private session"],
            encoding="utf-8", timeout=10,
        )
        assert result.strip() == "private session"
    finally:
        subprocess.check_call([*CLI, "--session-stop", "private"], timeout=10)
