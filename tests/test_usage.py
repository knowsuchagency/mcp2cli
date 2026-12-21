"""Usage-aware ranking and listing through the native CLI."""

import hashlib
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from conftest import CLI


def _run(*args):
    result = subprocess.run(
        [*CLI, *args], capture_output=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def usage_file():
    return Path(os.environ["MCP2CLI_CACHE_DIR"]) / "usage.json"


def test_rank_by_usage_and_recency(petstore_spec_file, petstore_server, usage_file):
    spec = ("--spec", petstore_spec_file, "--base-url", f"{petstore_server}/api/v1")
    listing = (*spec, "--list", "--compact")
    original = "list-pets create-pet get-pet delete-pet update-pet"
    assert _run(*listing) == original
    assert _run(*listing, "--sort", "usage") == original
    assert not usage_file.exists()

    for _ in range(3):
        _run(*spec, "get-pet", "--pet-id", "1")
    _run(*spec, "list-pets")
    key = hashlib.sha256(petstore_spec_file.encode()).hexdigest()[:16]
    history = json.loads(usage_file.read_text())
    assert set(history) == {key}
    bucket = history[key]
    assert {k: v["count"] for k, v in bucket.items()} == {"get-pet": 3, "list-pets": 1}
    for record in bucket.values():
        assert datetime.fromisoformat(record["last_used"]).tzinfo is not None

    # No dependence on wall clock granularity or the ordering of equal timestamps.
    bucket["get-pet"]["last_used"] = "2020-01-01T00:00:00+00:00"
    bucket["list-pets"]["last_used"] = "2020-01-02T00:00:00+00:00"
    usage_file.write_text(json.dumps(history))
    assert _run(*listing) == "get-pet list-pets create-pet delete-pet update-pet"
    assert _run(*listing, "--sort", "usage", "--top", "2") == "get-pet list-pets"
    assert _run(*listing, "--sort", "recent") == "list-pets get-pet create-pet delete-pet update-pet"
    assert _run(*listing, "--sort", "default") == original
    assert _run(*listing, "--sort", "alpha") == " ".join(sorted(original.split()))

    other = ("--spec", f"{petstore_server}/openapi.json", *spec[2:])
    assert _run(*other, "--list", "--compact") == original
    _run(*other, "get-pet", "--pet-id", "1")
    other_key = hashlib.sha256(other[1].encode()).hexdigest()[:16]
    saved = json.loads(usage_file.read_text())
    assert saved[key] == bucket
    assert saved[other_key]["get-pet"]["count"] == 1


@pytest.mark.parametrize("damage", [b"{bad json", b'{"tool": "\xff"}'])
def test_corrupt_history_is_replaced(usage_file, damage, mcp_test_server_cmd):
    usage_file.parent.mkdir(exist_ok=True)
    usage_file.write_bytes(damage)
    source = ("--mcp-stdio", mcp_test_server_cmd)
    assert _run(*source, "--list", "--compact", "--top", "2") == "echo add-numbers"
    _run(*source, "add-numbers", "--a", "3", "--b", "5")
    bucket, = json.loads(usage_file.read_text()).values()
    assert set(bucket) == {"add_numbers"}
    assert bucket["add_numbers"]["count"] == 1
    assert _run(*source, "--list", "--compact", "--top", "2") == "add-numbers echo"


@pytest.mark.parametrize("block_parent", [False, True])
def test_stats_write_failure_does_not_fail_command(
    usage_file, block_parent, petstore_spec_file, petstore_server,
):
    # Block directory creation or the final rename without permission-dependent mocks.
    if block_parent:
        occupied = usage_file.parent
    else:
        usage_file.mkdir(parents=True)
        occupied = usage_file / "original"
    occupied.write_text("occupied")
    output = _run("--spec", petstore_spec_file, "--base-url", f"{petstore_server}/api/v1", "list-pets")
    assert json.loads(output)[0]["id"] == 1
    assert occupied.read_text() == "occupied"
    if not block_parent:
        assert list(usage_file.parent.iterdir()) == [usage_file]


def test_mcp_top(mcp_test_server_cmd):
    source = ("--mcp-stdio", mcp_test_server_cmd, "--list", "--top", "3")
    assert _run(*source, "--compact") == "echo add-numbers list-items"
    rows = _run(*source).splitlines()
    assert [row.split()[0] for row in rows if row.startswith("  ")] == ["echo", "add-numbers", "list-items"]


def test_graphql_compact(graphql_server):
    assert _run("--graphql", graphql_server, "--list", "--compact") == (
        "users user users-by-ids create-user delete-user"
    )
