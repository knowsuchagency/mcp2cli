"""Shared fixtures for mcp2cli tests."""

import json
import os
import re
import shutil
import sys
import sysconfig
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

# Exercise installed binaries directly, including on Windows where a launcher
# could obscure process exit and daemon lifecycle behavior.
_binary = Path(sysconfig.get_path("scripts")) / ("mcp2cli.exe" if os.name == "nt" else "mcp2cli")
CLI = [os.environ.get("MCP2CLI_BINARY", str(_binary))]

PETSTORE_SPEC = {
    "openapi": "3.0.3",
    "info": {"title": "Petstore", "version": "1.0.0"},
    "servers": [{"url": "/api/v1"}],
    "paths": {
        "/pets": {
            "get": {
                "operationId": "listPets",
                "summary": "List all pets",
                "parameters": [
                    {
                        "name": "limit",
                        "in": "query",
                        "schema": {"type": "integer"},
                        "description": "Max items to return",
                    },
                    {
                        "name": "status",
                        "in": "query",
                        "schema": {
                            "type": "string",
                            "enum": ["available", "pending", "sold"],
                        },
                        "description": "Filter by status",
                    },
                ],
            },
            "post": {
                "operationId": "createPet",
                "summary": "Create a pet",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["name"],
                                "properties": {
                                    "name": {
                                        "type": "string",
                                        "description": "Pet name",
                                    },
                                    "tag": {
                                        "type": "string",
                                        "description": "Pet tag",
                                    },
                                    "age": {
                                        "type": "integer",
                                        "description": "Pet age",
                                    },
                                },
                            }
                        }
                    }
                },
            },
        },
        "/pets/{petId}": {
            "get": {
                "operationId": "getPet",
                "summary": "Get a pet by ID",
                "parameters": [
                    {
                        "name": "petId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                        "description": "Pet ID",
                    }
                ],
            },
            "delete": {
                "operationId": "deletePet",
                "summary": "Delete a pet",
                "parameters": [
                    {
                        "name": "petId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                        "description": "Pet ID",
                    }
                ],
            },
            "put": {
                "operationId": "updatePet",
                "summary": "Update a pet",
                "parameters": [
                    {
                        "name": "petId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                        "description": "Pet ID",
                    }
                ],
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "name": {
                                        "type": "string",
                                        "description": "Pet name",
                                    },
                                    "tag": {
                                        "type": "string",
                                        "description": "Pet tag",
                                    },
                                },
                            }
                        }
                    }
                },
            },
        },
    },
    "components": {
        "schemas": {
            "Pet": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "tag": {"type": "string"},
                },
            }
        }
    },
}

# Spec using $ref to test ref resolution
PETSTORE_SPEC_WITH_REFS = {
    "openapi": "3.0.3",
    "info": {"title": "Petstore (refs)", "version": "1.0.0"},
    "servers": [{"url": "/api/v1"}],
    "paths": {
        "/pets": {
            "get": {
                "operationId": "listPets",
                "summary": "List all pets",
                "parameters": [
                    {"$ref": "#/components/parameters/LimitParam"},
                ],
            },
        },
    },
    "components": {
        "parameters": {
            "LimitParam": {
                "name": "limit",
                "in": "query",
                "schema": {"type": "integer"},
                "description": "Max items to return",
            },
        },
    },
}


# In-memory pet store
_PETS = {
    1: {"id": 1, "name": "Fido", "tag": "dog", "status": "available", "age": 3},
    2: {"id": 2, "name": "Whiskers", "tag": "cat", "status": "available", "age": 5},
    3: {"id": 3, "name": "Goldie", "tag": "fish", "status": "sold", "age": 1},
}
_NEXT_ID = 4


class PetstoreHandler(BaseHTTPRequestHandler):
    """HTTP handler that serves the petstore spec and API."""

    def log_message(self, format, *args):
        pass  # silence logs during tests

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length:
            return json.loads(self.rfile.read(length))
        return {}

    def _parse_path(self):
        path = self.path.split("?")[0]
        query_str = self.path.split("?")[1] if "?" in self.path else ""
        params = {}
        if query_str:
            for pair in query_str.split("&"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    params[k] = v
        return path, params

    def do_GET(self):
        path, params = self._parse_path()

        if path == "/openapi.json":
            self._send_json(PETSTORE_SPEC)
            return

        if path == "/api/v1/pets":
            pets = list(_PETS.values())
            if "status" in params:
                pets = [p for p in pets if p.get("status") == params["status"]]
            if "limit" in params:
                pets = pets[: int(params["limit"])]
            self._send_json(pets)
            return

        if path.startswith("/api/v1/pets/"):
            pet_id = int(path.split("/")[-1])
            if pet_id in _PETS:
                self._send_json(_PETS[pet_id])
            else:
                self._send_json({"error": "not found"}, 404)
            return

        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        global _NEXT_ID
        path, _ = self._parse_path()

        if path == "/api/v1/pets":
            body = self._read_body()
            pet = {"id": _NEXT_ID, **body}
            _PETS[_NEXT_ID] = pet
            _NEXT_ID += 1
            self._send_json(pet, 201)
            return

        self._send_json({"error": "not found"}, 404)

    def do_PUT(self):
        path, _ = self._parse_path()

        if path.startswith("/api/v1/pets/"):
            pet_id = int(path.split("/")[-1])
            if pet_id in _PETS:
                body = self._read_body()
                _PETS[pet_id].update(body)
                self._send_json(_PETS[pet_id])
            else:
                self._send_json({"error": "not found"}, 404)
            return

        self._send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        path, _ = self._parse_path()

        if path.startswith("/api/v1/pets/"):
            pet_id = int(path.split("/")[-1])
            if pet_id in _PETS:
                del _PETS[pet_id]
                self._send_json({"deleted": True})
            else:
                self._send_json({"error": "not found"}, 404)
            return

        self._send_json({"error": "not found"}, 404)


@pytest.fixture(scope="session")
def petstore_server():
    """Start a local petstore HTTP server for the test session."""
    # Reset store
    global _NEXT_ID
    _PETS.clear()
    _PETS.update({
        1: {"id": 1, "name": "Fido", "tag": "dog", "status": "available", "age": 3},
        2: {"id": 2, "name": "Whiskers", "tag": "cat", "status": "available", "age": 5},
        3: {"id": 3, "name": "Goldie", "tag": "fish", "status": "sold", "age": 1},
    })
    _NEXT_ID = 4

    server = HTTPServer(("127.0.0.1", 0), PetstoreHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()


@pytest.fixture
def petstore_spec():
    """Return the petstore spec dict."""
    return PETSTORE_SPEC


@pytest.fixture
def petstore_spec_with_refs():
    """Return the petstore spec with $ref."""
    return PETSTORE_SPEC_WITH_REFS


@pytest.fixture
def petstore_spec_file(tmp_path):
    """Write petstore spec to a temp file and return the path."""
    p = tmp_path / "petstore.json"
    p.write_text(json.dumps(PETSTORE_SPEC))
    return str(p)


@pytest.fixture
def petstore_yaml_file(tmp_path):
    """Write petstore spec as YAML to a temp file and return the path."""
    import yaml

    p = tmp_path / "petstore.yaml"
    p.write_text(yaml.dump(PETSTORE_SPEC))
    return str(p)


@pytest.fixture
def mcp_test_server_cmd():
    """Return the command to run the test MCP stdio server."""
    server_path = Path(__file__).parent / "mcp_test_server.py"
    return f"{sys.executable} {server_path}"


def _short_tmp_dir() -> Path:
    """A fresh directory with a short path.

    Session daemons bind AF_UNIX sockets under the cache dir, and macOS caps
    a socket path at 104 bytes -- pytest's tmp_path under /var/folders is
    already longer than that, so ``bind`` fails with "AF_UNIX path too long".
    """
    base = "/tmp" if os.path.isdir("/tmp") else None
    return Path(tempfile.mkdtemp(prefix="mcp2cli-", dir=base))


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    """Give the CLI and every child daemon the same isolated directories."""
    root = _short_tmp_dir()
    monkeypatch.setenv("MCP2CLI_CACHE_DIR", str(root / "cache"))
    monkeypatch.delenv("MCP2CLI_AUTH_DIR", raising=False)
    monkeypatch.setenv("MCP2CLI_CONFIG_DIR", str(root / "config"))
    yield
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def session_home(_clean_cache):
    return Path(os.environ["MCP2CLI_CACHE_DIR"]) / "sessions"


# ---------------------------------------------------------------------------
# GraphQL test server
# ---------------------------------------------------------------------------

GRAPHQL_SCHEMA = {
    "queryType": {"name": "Query"},
    "mutationType": {"name": "Mutation"},
    "types": [
        {
            "kind": "OBJECT",
            "name": "Query",
            "fields": [
                {
                    "name": "users",
                    "description": "List all users",
                    "args": [],
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {
                            "kind": "LIST",
                            "name": None,
                            "ofType": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "OBJECT",
                                    "name": "User",
                                    "ofType": None,
                                },
                            },
                        },
                    },
                },
                {
                    "name": "user",
                    "description": "Get a user by ID",
                    "args": [
                        {
                            "name": "id",
                            "description": "User ID",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "SCALAR",
                                    "name": "ID",
                                    "ofType": None,
                                },
                            },
                            "defaultValue": None,
                        }
                    ],
                    "type": {
                        "kind": "OBJECT",
                        "name": "User",
                        "ofType": None,
                    },
                },
                {
                    "name": "usersByIds",
                    "description": "Get users by a list of IDs",
                    "args": [
                        {
                            "name": "ids",
                            "description": "User IDs",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "LIST",
                                    "name": None,
                                    "ofType": {
                                        "kind": "NON_NULL",
                                        "name": None,
                                        "ofType": {
                                            "kind": "SCALAR",
                                            "name": "ID",
                                            "ofType": None,
                                        },
                                    },
                                },
                            },
                            "defaultValue": None,
                        }
                    ],
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {
                            "kind": "LIST",
                            "name": None,
                            "ofType": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "OBJECT",
                                    "name": "User",
                                    "ofType": None,
                                },
                            },
                        },
                    },
                },
            ],
            "inputFields": None,
            "enumValues": None,
        },
        {
            "kind": "OBJECT",
            "name": "Mutation",
            "fields": [
                {
                    "name": "createUser",
                    "description": "Create a new user",
                    "args": [
                        {
                            "name": "name",
                            "description": "User name",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "SCALAR",
                                    "name": "String",
                                    "ofType": None,
                                },
                            },
                            "defaultValue": None,
                        },
                        {
                            "name": "email",
                            "description": "User email",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "SCALAR",
                                    "name": "String",
                                    "ofType": None,
                                },
                            },
                            "defaultValue": None,
                        },
                        {
                            "name": "age",
                            "description": "User age",
                            "type": {
                                "kind": "SCALAR",
                                "name": "Int",
                                "ofType": None,
                            },
                            "defaultValue": None,
                        },
                    ],
                    "type": {
                        "kind": "OBJECT",
                        "name": "User",
                        "ofType": None,
                    },
                },
                {
                    "name": "deleteUser",
                    "description": "Delete a user by ID",
                    "args": [
                        {
                            "name": "id",
                            "description": "User ID",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "SCALAR",
                                    "name": "ID",
                                    "ofType": None,
                                },
                            },
                            "defaultValue": None,
                        }
                    ],
                    "type": {
                        "kind": "SCALAR",
                        "name": "Boolean",
                        "ofType": None,
                    },
                },
            ],
            "inputFields": None,
            "enumValues": None,
        },
        {
            "kind": "OBJECT",
            "name": "User",
            "fields": [
                {
                    "name": "id",
                    "description": None,
                    "args": [],
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {
                            "kind": "SCALAR",
                            "name": "ID",
                            "ofType": None,
                        },
                    },
                },
                {
                    "name": "name",
                    "description": None,
                    "args": [],
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {
                            "kind": "SCALAR",
                            "name": "String",
                            "ofType": None,
                        },
                    },
                },
                {
                    "name": "email",
                    "description": None,
                    "args": [],
                    "type": {
                        "kind": "SCALAR",
                        "name": "String",
                        "ofType": None,
                    },
                },
                {
                    "name": "age",
                    "description": None,
                    "args": [],
                    "type": {
                        "kind": "SCALAR",
                        "name": "Int",
                        "ofType": None,
                    },
                },
                {
                    "name": "status",
                    "description": None,
                    "args": [],
                    "type": {
                        "kind": "ENUM",
                        "name": "Status",
                        "ofType": None,
                    },
                },
                {
                    "name": "address",
                    "description": None,
                    "args": [],
                    "type": {
                        "kind": "OBJECT",
                        "name": "Address",
                        "ofType": None,
                    },
                },
            ],
            "inputFields": None,
            "enumValues": None,
        },
        {
            "kind": "OBJECT",
            "name": "Address",
            "fields": [
                {
                    "name": "city",
                    "description": None,
                    "args": [],
                    "type": {
                        "kind": "SCALAR",
                        "name": "String",
                        "ofType": None,
                    },
                },
                {
                    "name": "country",
                    "description": None,
                    "args": [],
                    "type": {
                        "kind": "SCALAR",
                        "name": "String",
                        "ofType": None,
                    },
                },
            ],
            "inputFields": None,
            "enumValues": None,
        },
        {
            "kind": "ENUM",
            "name": "Status",
            "fields": None,
            "inputFields": None,
            "enumValues": [
                {"name": "ACTIVE", "description": None},
                {"name": "INACTIVE", "description": None},
                {"name": "BANNED", "description": None},
            ],
        },
        {
            "kind": "SCALAR",
            "name": "ID",
            "fields": None,
            "inputFields": None,
            "enumValues": None,
        },
        {
            "kind": "SCALAR",
            "name": "String",
            "fields": None,
            "inputFields": None,
            "enumValues": None,
        },
        {
            "kind": "SCALAR",
            "name": "Int",
            "fields": None,
            "inputFields": None,
            "enumValues": None,
        },
        {
            "kind": "SCALAR",
            "name": "Float",
            "fields": None,
            "inputFields": None,
            "enumValues": None,
        },
        {
            "kind": "SCALAR",
            "name": "Boolean",
            "fields": None,
            "inputFields": None,
            "enumValues": None,
        },
    ],
}

_USERS = {
    "1": {"id": "1", "name": "Alice", "email": "alice@example.com", "age": 30, "status": "ACTIVE", "address": {"city": "Portland", "country": "US"}},
    "2": {"id": "2", "name": "Bob", "email": "bob@example.com", "age": 25, "status": "INACTIVE", "address": {"city": "London", "country": "UK"}},
}
_NEXT_USER_ID = 3


def _extract_field_name(query: str) -> str | None:
    """Extract the top-level field name from a GraphQL query/mutation body."""
    # Match the first word after the operation-level opening brace
    m = re.search(r'\{\s*(\w+)', query)
    return m.group(1) if m else None


def _select_fields(obj, query: str):
    """Rough field selection based on query string."""
    if not isinstance(obj, dict):
        return obj
    # Extract field names from the selection set around our field
    # This is a simplified approach — find the innermost braces content
    # for the field we're returning
    field_name = _extract_field_name(query)
    if not field_name:
        return obj

    # Find the selection set for this field
    pattern = re.escape(field_name) + r'[^{]*\{([^}]+)\}'
    m = re.search(pattern, query)
    if not m:
        # Try nested braces (depth 2)
        pattern2 = re.escape(field_name) + r'[^{]*\{([^}]*\{[^}]*\}[^}]*)\}'
        m = re.search(pattern2, query)
    if not m:
        return obj

    selection_text = m.group(1)
    # Extract simple field names (not nested objects)
    selected = re.findall(r'\b(\w+)\b', selection_text)
    # Also find nested selections like "address { city country }"
    nested = re.findall(r'(\w+)\s*\{([^}]+)\}', selection_text)
    nested_names = {n[0] for n in nested}

    result = {}
    for key in selected:
        if key in obj and key not in nested_names:
            result[key] = obj[key]
    for name, inner in nested:
        if name in obj:
            if isinstance(obj[name], dict):
                inner_fields = re.findall(r'\b(\w+)\b', inner)
                result[name] = {k: v for k, v in obj[name].items() if k in inner_fields}
            else:
                result[name] = obj[name]
    return result


class GraphQLHandler(BaseHTTPRequestHandler):
    """HTTP handler that serves a mock GraphQL API."""

    def log_message(self, format, *args):
        pass

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length:
            return json.loads(self.rfile.read(length))
        return {}

    def do_POST(self):
        global _NEXT_USER_ID
        body = self._read_body()
        query = body.get("query", "")
        variables = body.get("variables") or {}

        # Introspection
        if "__schema" in query:
            self._send_json({"data": {"__schema": GRAPHQL_SCHEMA}})
            return

        field_name = _extract_field_name(query)

        if field_name == "users":
            users = list(_USERS.values())
            users = [_select_fields(u, query) for u in users]
            self._send_json({"data": {"users": users}})
            return

        if field_name == "user":
            uid = variables.get("id", "")
            user = _USERS.get(str(uid))
            if user:
                self._send_json({"data": {"user": _select_fields(user, query)}})
            else:
                self._send_json({"data": {"user": None}})
            return

        if field_name == "usersByIds":
            ids = variables.get("ids", [])
            users = [_USERS[str(i)] for i in ids if str(i) in _USERS]
            users = [_select_fields(u, query) for u in users]
            self._send_json({"data": {"usersByIds": users}})
            return

        if field_name == "createUser":
            user = {
                "id": str(_NEXT_USER_ID),
                "name": variables.get("name", ""),
                "email": variables.get("email", ""),
                "age": variables.get("age"),
                "status": "ACTIVE",
                "address": None,
            }
            _USERS[str(_NEXT_USER_ID)] = user
            _NEXT_USER_ID += 1
            self._send_json({"data": {"createUser": _select_fields(user, query)}})
            return

        if field_name == "deleteUser":
            uid = variables.get("id", "")
            deleted = str(uid) in _USERS
            if deleted:
                del _USERS[str(uid)]
            self._send_json({"data": {"deleteUser": deleted}})
            return

        self._send_json({"errors": [{"message": f"Unknown field: {field_name}"}]})


@pytest.fixture(scope="session")
def graphql_server():
    """Start a local GraphQL HTTP server for the test session."""
    global _NEXT_USER_ID
    _USERS.clear()
    _USERS.update({
        "1": {"id": "1", "name": "Alice", "email": "alice@example.com", "age": 30, "status": "ACTIVE", "address": {"city": "Portland", "country": "US"}},
        "2": {"id": "2", "name": "Bob", "email": "bob@example.com", "age": 25, "status": "INACTIVE", "address": {"city": "London", "country": "UK"}},
    })
    _NEXT_USER_ID = 3

    server = HTTPServer(("127.0.0.1", 0), GraphQLHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()


@pytest.fixture
def graphql_schema():
    """Return the GraphQL introspection schema dict."""
    return GRAPHQL_SCHEMA


@pytest.fixture(scope="session")
def mcp_http_server():
    """Start the Streamable HTTP MCP test server for the whole session.

    Yields the endpoint URL. Fail rather than silently losing transport coverage
    when the fixture cannot start.
    """
    yield from _mcp_http_server({})


@pytest.fixture(scope="session")
def modern_mcp_http_server():
    from _mcp_fixture import MODERN_PROTOCOL

    yield from _mcp_http_server({"MCP_FIXTURE_PROTOCOL": MODERN_PROTOCOL})


def _mcp_http_server(env: dict):
    import subprocess
    import time

    script = Path(__file__).parent / "_mcp_http_server.py"
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
        env={**os.environ, **env},
    )
    port = None
    deadline = time.time() + 10
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"MCP HTTP server exited: {proc.stderr.read()}")
        line = proc.stdout.readline().strip()
        if line.startswith("PORT="):
            port = int(line.split("=")[1])
            break
    if port is None:
        proc.kill()
        raise RuntimeError("MCP HTTP server did not report a port within 10s")
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        proc.wait(timeout=5)
