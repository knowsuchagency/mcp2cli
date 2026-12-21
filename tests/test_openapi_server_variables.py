"""servers[0].url may template its host and path with {variables}."""

import json
import subprocess

from conftest import CLI


class TestServerVariables:
    def test_missing_default_is_a_clean_error(self, tmp_path, petstore_spec):
        spec = {**petstore_spec, "servers": [{"url": "https://{tenant}.example.com"}]}
        source = tmp_path / "spec.json"
        source.write_text(json.dumps(spec))
        result = subprocess.run(
            [*CLI, "--spec", str(source), "list-pets"],
            capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 1
        assert "{tenant}" in result.stderr
        assert "--base-url" in result.stderr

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
            [*CLI, "--spec", str(spec_path), "list-pets"],
            capture_output=True, text=True, timeout=15,
        )
        assert r.returncode == 0, r.stderr
        assert isinstance(json.loads(r.stdout), list)
