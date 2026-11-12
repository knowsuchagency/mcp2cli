"""servers[0].url may template its host and path with {variables}."""

import json
import subprocess
import sys

import pytest

from mcp2cli import _openapi_server_url


class TestServerVariables:
    def test_defaults_are_substituted(self):
        server = {
            "url": "https://{region}.example.com/{basePath}",
            "variables": {
                "region": {"default": "eu", "enum": ["eu", "us"]},
                "basePath": {"default": "v2"},
            },
        }
        assert _openapi_server_url(server) == "https://eu.example.com/v2"

    def test_url_without_variables_is_unchanged(self):
        assert _openapi_server_url({"url": "/api/v1"}) == "/api/v1"

    def test_missing_default_is_a_clean_error(self, capsys):
        with pytest.raises(SystemExit) as exc:
            _openapi_server_url({"url": "https://{tenant}.example.com"})
        assert exc.value.code == 1
        assert "--base-url" in capsys.readouterr().err

    def test_request_goes_to_the_substituted_url(
        self, tmp_path, petstore_server, petstore_spec
    ):
        spec = {
            **petstore_spec,
            "servers": [
                {
                    "url": "http://{host}/{basePath}",
                    "variables": {
                        "host": {"default": petstore_server.removeprefix("http://")},
                        "basePath": {"default": "api/v1"},
                    },
                }
            ],
        }
        spec_path = tmp_path / "spec.json"
        spec_path.write_text(json.dumps(spec))
        r = subprocess.run(
            [sys.executable, "-m", "mcp2cli", "--spec", str(spec_path), "list-pets"],
            capture_output=True, text=True, timeout=15,
        )
        assert r.returncode == 0, r.stderr
        assert isinstance(json.loads(r.stdout), list)
