"""Exercise the CLI and its daemon over each supported local transport."""

import json
import os
import socket
import subprocess

import pytest
from conftest import CLI


def invoke(*args):
    return subprocess.check_output([*CLI, *args], encoding="utf-8", timeout=30)


@pytest.fixture(params=["tcp", "unix"] if hasattr(socket, "AF_UNIX") else ["tcp"])
def transport(request, monkeypatch):
    monkeypatch.setenv("MCP2CLI_SESSION_TRANSPORT", request.param)
    return request.param


@pytest.fixture
def session(transport, session_home, mcp_test_server_cmd):
    name = "local"
    meta = session_home / f"{name}.json"
    try:
        invoke("--mcp-stdio", mcp_test_server_cmd, "--session-start", name)
        yield name, json.loads(meta.read_text())
    finally:
        if meta.exists():
            invoke("--session-stop", name)


def test_session_serves_calls_and_stops(transport, session_home, session):
    name, meta = session
    assert meta["v"] == 3
    endpoint = meta["endpoint"]
    assert endpoint["kind"] == transport
    sock = session_home / f"{name}.sock"
    if transport == "unix":
        assert sock.is_socket()
    else:
        assert not sock.exists()
        assert endpoint["host"] == "127.0.0.1"
        assert 0 < endpoint["port"] < 65536

    assert invoke("--session", name, "echo", "--message", "over transport").strip() == "over transport"
    assert invoke("--session", name, "add-numbers", "--a", "2", "--b", "3").strip() == "5"
    invoke("--session-stop", name)
    assert not (session_home / f"{name}.json").exists()
    assert not sock.exists()
    assert invoke("--session-list").strip() == "No active sessions."
    if transport == "tcp":
        with pytest.raises(OSError):
            socket.create_connection((endpoint["host"], endpoint["port"]), timeout=1).close()


def test_daemon_rejects_requests_without_the_session_token(transport, session):
    name, meta = session
    assert len(meta["token"]) == 32
    endpoint = meta["endpoint"]
    for credentials in ({}, {"token": "wrong"}):
        if transport == "tcp":
            conn = socket.create_connection((endpoint["host"], endpoint["port"]), timeout=3)
        else:
            conn = socket.socket(socket.AF_UNIX)
        with conn:
            if transport == "unix":
                conn.settimeout(3)
                conn.connect(endpoint["path"])
            request = {"id": 1, "method": "tools/list", "params": {}, **credentials}
            conn.sendall(json.dumps(request).encode() + b"\n")
            # No half-close: the daemon may already have replied and closed,
            # and macOS then fails shutdown() with ENOTCONN.
            with conn.makefile("rb") as response:
                assert json.load(response) == {"id": 1, "error": "unauthorized"}
    assert "echo" in invoke("--session", name, "--list")


def test_stale_metadata_is_reported_dead_and_replaced(
    transport, session_home, mcp_test_server_cmd
):
    session_home.mkdir(parents=True)
    if transport == "tcp":
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            endpoint = {"kind": "tcp", "host": "127.0.0.1", "port": probe.getsockname()[1]}
    else:
        endpoint = {"kind": "unix", "path": str(session_home / "stale.sock")}
    # A live PID alone must not be mistaken for a reachable session.
    meta = {"pid": os.getpid(), "transport": "stdio", "endpoint": endpoint, "token": "unused", "v": 3}
    (session_home / "stale.json").write_text(json.dumps(meta))
    assert invoke("--session-list").split() == ["stale", "stdio", "dead", f"PID={os.getpid()}"]
    try:
        invoke("--mcp-stdio", mcp_test_server_cmd, "--session-start", "stale")
        assert invoke("--session", "stale", "echo", "--message", "recovered").strip() == "recovered"
    finally:
        invoke("--session-stop", "stale")


def test_request_reports_an_unknown_session():
    result = subprocess.run(
        [*CLI, "--session", "missing", "--list"], capture_output=True, encoding="utf-8", timeout=10
    )
    assert result.returncode == 1
    assert "session 'missing' not found" in result.stderr


def test_long_call_outlasts_the_connect_timeout_and_daemon_stays_alive(session):
    """A busy daemon must answer pings without imposing the 5s IPC timeout on tools."""
    name, meta = session
    with subprocess.Popen(
        [*CLI, "--session", name, "slow-echo", "--message", "late", "--seconds", "6"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
    ) as call:
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                call.wait(timeout=1.5)
            assert invoke("--session-list").split() == [name, "stdio", "alive", f"PID={meta['pid']}"]
            stdout, stderr = call.communicate(timeout=15)
            assert call.returncode == 0, stderr
            assert stdout.strip() == "late"
        finally:
            if call.poll() is None:
                call.kill()
