"""A required header that the request already has does not need its flag."""

import json
import subprocess

import pytest
from conftest import CLI

OPENAPI_3, SWAGGER_2 = {"openapi": "3.1.0"}, {"swagger": "2.0"}


@pytest.fixture
def run(tmp_path):
    def run(version, header, *args, location="header"):
        parameter = {
            "name": header, "in": location, "required": True,
            "schema": {"type": "string"}, "type": "string",
        }
        source = tmp_path / "spec.json"
        source.write_text(json.dumps({
            **version,
            "paths": {"/items": {"get": {"operationId": "getItems", "parameters": [parameter]}}},
        }))
        return subprocess.run(
            [*CLI, "--spec", str(source), "--base-url", "http://127.0.0.1:9", "--json", *args],
            capture_output=True, text=True, timeout=15,
        )

    return run


def headers(result):
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["headers"]


@pytest.mark.parametrize("version", [OPENAPI_3, SWAGGER_2])
@pytest.mark.parametrize("header", ["Authorization", "X-Api-Key"])
def test_auth_header_fills_a_required_header(run, version, header):
    auth = ["--auth-header", f"{header.lower()} : secret-value"]
    assert header in headers(run(version, header, *auth, "--dry-run", "get-items"))
    assert "(required)" not in run(version, header, *auth, "get-items", "--help").stdout
    assert json.loads(run(version, header, *auth, "--list").stdout)[0]["parameters"][0]["required"] is False
    # The flag still wins.
    sent = headers(run(version, header, *auth, "--dry-run", "get-items", f"--{header.lower()}", "mine"))
    assert sent == {header: "mine"}


@pytest.mark.parametrize("header", ["accept", "Content-Type", "Authorization"])
def test_openapi_3_does_not_require_the_headers_it_ignores(run, header):
    assert headers(run(OPENAPI_3, header, "--dry-run", "get-items")) == {}
    sent = headers(run(OPENAPI_3, header, "--dry-run", "get-items", f"--{header.lower()}", "mine"))
    assert sent == {header.title(): "mine"}


def test_oauth_fills_a_required_authorization_header(run):
    assert headers(run(SWAGGER_2, "authorization", "--oauth", "--dry-run", "get-items")) == {}


@pytest.mark.parametrize("version, header, options", [
    (OPENAPI_3, "X-Api-Key", []),
    (SWAGGER_2, "Authorization", []),
    (SWAGGER_2, "Accept", []),
    (SWAGGER_2, "X-Api-Key", ["--oauth"]),
    (SWAGGER_2, "X-Api-Key", ["--auth-header", "Authorization: secret-value"]),
])
def test_other_required_headers_are_asked_for(run, version, header, options):
    result = run(version, header, *options, "--dry-run", "get-items")
    assert result.returncode != 0
    assert f"required: --{header.lower()}" in result.stderr


def test_a_query_parameter_with_the_name_of_a_header_is_asked_for(run):
    auth = ["--auth-header", "Accept: text/plain"]
    result = run(OPENAPI_3, "Accept", *auth, "--dry-run", "get-items", location="query")
    assert "required: --accept" in result.stderr
