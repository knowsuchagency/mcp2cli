"""resources/list, resources/templates/list and prompts/list must follow nextCursor.

Exercise both the one-shot CLI path and the persistent session daemon.
"""

import json
import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from conftest import CLI

TESTS_DIR = str(Path(__file__).parent)
PAGE_SIZE = 2
TOTAL = 5

# A stdio server built on the shared wire-protocol fixture, with the three list
# methods overridden to hand out PAGE_SIZE items per page.
SERVER = textwrap.dedent(
    f"""
    import json, sys
    sys.path.insert(0, {TESTS_DIR!r})
    from _mcp_fixture import handle

    PAGE_SIZE = {PAGE_SIZE}
    ITEMS = {{
        "resources/list": ("resources", [
            {{"name": f"res{{i}}", "uri": f"file:///r{{i}}"}} for i in range({TOTAL})]),
        "resources/templates/list": ("resourceTemplates", [
            {{"name": f"tpl{{i}}", "uriTemplate": f"file:///t{{i}}/{{{{x}}}}"}}
            for i in range({TOTAL})]),
        "prompts/list": ("prompts", [{{"name": f"prompt{{i}}"}} for i in range({TOTAL})]),
    }}

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        if "id" in msg and method in ITEMS:
            key, items = ITEMS[method]
            start = int((msg.get("params") or {{}}).get("cursor") or 0)
            result = {{key: items[start:start + PAGE_SIZE]}}
            if start + PAGE_SIZE < len(items):
                result["nextCursor"] = str(start + PAGE_SIZE)
            reply = {{"jsonrpc": "2.0", "id": msg["id"], "result": result}}
        else:
            reply = handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\\n")
            sys.stdout.flush()
    """
)

CASES = [
    ("--list-resources", [f"res{i}" for i in range(TOTAL)]),
    ("--list-resource-templates", [f"tpl{i}" for i in range(TOTAL)]),
    ("--list-prompts", [f"prompt{i}" for i in range(TOTAL)]),
]


@pytest.fixture
def paged_server_cmd(tmp_path):
    path = tmp_path / "paged_server.py"
    path.write_text(SERVER)
    return f"{sys.executable} {path}"


@pytest.mark.parametrize(("flag", "expected"), CASES)
def test_one_shot_list_follows_next_cursor(paged_server_cmd, flag, expected):
    r = subprocess.run(
        [*CLI, "--mcp-stdio", paged_server_cmd, flag],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    assert [item["name"] for item in json.loads(r.stdout)] == expected


@pytest.mark.parametrize("transport", ["tcp", "unix"] if hasattr(socket, "AF_UNIX") else ["tcp"])
def test_session_cli_pagination(transport, monkeypatch, paged_server_cmd, session_home):
    monkeypatch.setenv("MCP2CLI_SESSION_TRANSPORT", transport)
    name = "paged-cli"

    def invoke(*args):
        return subprocess.check_output([*CLI, *args], text=True, timeout=30)

    invoke("--mcp-stdio", paged_server_cmd, "--session-start", name)
    try:
        meta = json.loads((session_home / f"{name}.json").read_text())
        assert meta["endpoint"]["kind"] == transport
        if os.name != "nt":
            assert (session_home / f"{name}.json").stat().st_mode & 0o777 == 0o600
        for flag, expected in CASES:
            rows = json.loads(invoke("--session", name, flag))
            assert [row["name"] for row in rows] == expected
    finally:
        invoke("--session-stop", name)
    assert not (session_home / f"{name}.json").exists()
