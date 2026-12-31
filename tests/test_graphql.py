"""GraphQL command discovery, generated requests and response handling."""

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import CLI


def _run(args, input_data=None, env=None):
    """Run mcp2cli as a subprocess."""
    cmd = [*CLI] + args
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True, encoding="utf-8",
        timeout=30,
        input=input_data,
        env=env,
    )
    return result


@pytest.fixture
def graphql_endpoint():
    """Serve custom introspection and capture operations separately from discovery."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "__schema" in payload["query"]:
                result = {"data": {"__schema": schema}}
            else:
                requests.append(payload)
                result = response
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    def run(introspection, *args, reply=None):
        nonlocal schema, response
        schema = introspection
        response = reply if reply is not None else {"data": {}}
        requests.clear()
        return _run(["--graphql", url, *args])

    schema = response = None
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = run.url = f"http://127.0.0.1:{server.server_port}/graphql"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield run, requests
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def operation(graphql_endpoint):
    run, requests = graphql_endpoint

    def capture(schema, *args):
        result = run(schema, *args)
        assert result.returncode == 0, result.stderr
        payload, = requests
        return payload

    return capture


class TestGraphQLIntegration:
    def test_list_commands(self, graphql_server):
        r = _run(["--graphql", graphql_server, "--list"])
        assert r.returncode == 0
        assert "users" in r.stdout
        assert "create-user" in r.stdout

    def test_query_users(self, graphql_server):
        r = _run(["--graphql", graphql_server, "users"])
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, list)
        assert len(data) >= 2
        assert data[0]["name"] == "Alice"

    def test_head_limits_list_output(self, graphql_server):
        r = _run(["--graphql", graphql_server, "--head", "1", "users"])
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert len(data) == 1
        assert data[0]["name"] == "Alice"

    def test_query_user_by_id(self, graphql_server):
        r = _run(["--graphql", graphql_server, "user", "--id", "1"])
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["name"] == "Alice"

    def test_mutation_create_user(self, graphql_server):
        r = _run([
            "--graphql", graphql_server,
            "create-user", "--name", "Charlie", "--email", "charlie@example.com", "--age", "35",
        ])
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["name"] == "Charlie"
        assert data["email"] == "charlie@example.com"

    def test_mutation_delete_user(self, graphql_server):
        r = _run(["--graphql", graphql_server, "delete-user", "--id", "2"])
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data is True

    def test_pretty_output(self, graphql_server):
        r = _run(["--graphql", graphql_server, "--pretty", "users"])
        assert r.returncode == 0
        # Pretty output has indentation
        assert "  " in r.stdout

    def test_raw_output(self, graphql_server):
        r = _run(["--graphql", graphql_server, "--raw", "users"])
        assert r.returncode == 0
        # Should be valid JSON
        json.loads(r.stdout)

    def test_fields_override(self, graphql_server):
        r = _run(["--graphql", graphql_server, "--fields", "id name", "users"])
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, list)
        # With field override, we should get data
        assert "name" in data[0]

    def test_mutual_exclusion(self, graphql_server, petstore_server):
        r = _run([
            "--graphql", graphql_server,
            "--spec", f"{petstore_server}/openapi.json",
            "--list",
        ])
        assert r.returncode != 0
        assert "mutually exclusive" in r.stderr

    def test_caching(self, graphql_server):
        # First call populates cache
        r1 = _run(["--graphql", graphql_server, "--list"])
        assert r1.returncode == 0
        # Second call should use cache (still succeeds)
        r2 = _run(["--graphql", graphql_server, "--list"])
        assert r2.returncode == 0

    def test_stdin_input(self, graphql_server):
        input_json = json.dumps({"name": "StdinUser", "email": "stdin@example.com"})
        r = _run(
            ["--graphql", graphql_server, "create-user", "--stdin"],
            input_data=input_json,
        )
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data["name"] == "StdinUser"

    def test_stdin_merges_flags_into_variables(self, graphql_server):
        r = _run(
            ["--graphql", graphql_server, "create-user", "--email", "flag@example.com", "--stdin"],
            input_data=json.dumps({"name": "StdinUser"}),
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["name"] == "StdinUser"
        assert data["email"] == "flag@example.com"

    def test_list_arg_comma_delimited(self, graphql_server):
        r = _run(["--graphql", graphql_server, "users-by-ids", "--ids", "1,2"])
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, list)

    def test_list_arg_json(self, graphql_server):
        r = _run(["--graphql", graphql_server, "users-by-ids", "--ids", '["1","2"]'])
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert isinstance(data, list)


def test_operation_metadata(graphql_server):
    result = _run(["--graphql", graphql_server, "--list", "--json"])
    assert result.returncode == 0, result.stderr
    commands = {c["name"]: c for c in json.loads(result.stdout)}
    assert commands["users"]["operationType"] == "query"
    assert commands["create-user"]["operationType"] == "mutation"
    assert commands["delete-user"]["operationType"] == "mutation"
    user, = commands["user"]["parameters"]
    assert user["name"] == "id" and user["required"]
    create = {p["name"]: p for p in commands["create-user"]["parameters"]}
    assert "email" in create
    assert create["name"]["required"]
    assert not create["age"]["required"]
    ids, = commands["users-by-ids"]["parameters"]
    assert ids["name"] == "ids" and "JSON array" in ids["description"]


def _named(kind, name):
    return {"kind": kind, "name": name, "ofType": None}


def _non_null(type_ref):
    return {"kind": "NON_NULL", "name": None, "ofType": type_ref}


def _arg(name, type_ref, default=None):
    return {"name": name, "type": type_ref, "defaultValue": default}


def _field(name, type_ref, *args):
    return {"name": name, "args": list(args), "type": type_ref}


_STRING = _named("SCALAR", "String")
_INT = _named("SCALAR", "Int")

def _list_of(ref):
    return {"kind": "LIST", "name": None, "ofType": ref}


_FLAG_SCHEMA = {
    "queryType": {"name": "Query"},
    "types": [
        {"name": "Query", "fields": [
            _field("find", _STRING,
                   _arg("name", _non_null(_STRING)),
                   _arg("payload", _STRING),
                   _arg("id", _named("SCALAR", "ID")),
                   _arg("limit", _INT),
                   _arg("score", _named("SCALAR", "Float")),
                   _arg("active", _named("SCALAR", "Boolean")),
                   _arg("status", _named("ENUM", "Status")),
                   _arg("counts", _list_of(_INT)),
                   _arg("tags", _non_null(_list_of(_non_null(_STRING)))),
                   _arg("filter", _named("INPUT_OBJECT", "UserInput"))),
        ]},
        {"name": "Status", "enumValues": [
            {"name": "ACTIVE"}, {"name": "INACTIVE"}, {"name": "BANNED"},
        ]},
    ],
}


def test_flag_metadata(graphql_endpoint):
    run, requests = graphql_endpoint
    result = run(_FLAG_SCHEMA, "--list", "--json")
    assert result.returncode == 0, result.stderr
    command, = json.loads(result.stdout)
    params = {p["name"]: p for p in command["parameters"]}
    assert {name for name, p in params.items() if p["required"]} == {"name", "tags"}
    assert params["status"]["choices"] == ["ACTIVE", "INACTIVE", "BANNED"]
    assert not params["payload"].get("choices")
    assert requests == []


def test_typed_variables_and_declarations(operation):
    payload = operation(
        _FLAG_SCHEMA, "find", "--name", "Alice", "--payload", "hello", "--id", "001",
        "--limit", "3", "--score", "1.5", "--active", "--status", "ACTIVE",
        "--counts", "1,2", "--tags", '["1", "2"]', "--filter", '{"age": 35}',
    )
    assert payload["variables"] == {
        "name": "Alice", "payload": "hello", "id": "001", "limit": 3, "score": 1.5,
        "active": True, "status": "ACTIVE", "counts": [1, 2], "tags": ["1", "2"],
        "filter": {"age": 35},
    }
    assert payload["variables"]["active"] is True
    assert " ".join(payload["query"].split()) == (
        "query($name: String!, $payload: String, $id: ID, $limit: Int, $score: Float, "
        "$active: Boolean, $status: Status, $counts: [Int], $tags: [String!]!, "
        "$filter: UserInput) { find(name: $name, payload: $payload, id: $id, "
        "limit: $limit, score: $score, active: $active, status: $status, counts: $counts, "
        "tags: $tags, filter: $filter) }"
    )


_ENUM_LIST_SCHEMA = {
    "queryType": {"name": "Query"},
    "types": [
        {"name": "Query", "fields": [
            _field("find", _STRING,
                   _arg("statuses", _non_null(_list_of(_non_null(_named("ENUM", "Status"))))),
                   _arg("matrix", _list_of(_list_of(_named("ENUM", "Status"))))),
        ]},
        {"name": "Status", "enumValues": [{"name": "ACTIVE"}, {"name": "BANNED"}]},
    ],
}


def test_enum_lists_show_and_check_their_choices(graphql_endpoint, operation):
    run, requests = graphql_endpoint
    command, = json.loads(run(_ENUM_LIST_SCHEMA, "--list", "--json").stdout)
    params = {p["name"]: p for p in command["parameters"]}
    assert params["statuses"]["choices"] == ["ACTIVE", "BANNED"]
    # The items of a list of lists are lists.
    assert "choices" not in params["matrix"]
    result = run(_ENUM_LIST_SCHEMA, "find", "--statuses", "ACTIVE,GONE")
    assert result.returncode != 0
    assert "invalid choice for --statuses: GONE" in result.stderr
    assert requests == []
    payload = operation(_ENUM_LIST_SCHEMA, "find", "--statuses", "BANNED,ACTIVE", "--matrix", '[["ACTIVE"]]')
    assert payload["variables"] == {"statuses": ["BANNED", "ACTIVE"], "matrix": [["ACTIVE"]]}


@pytest.mark.parametrize("text", ['{"a": 1}', "[1, 2]", ' {"a": 1}'])
def test_string_and_id_preserve_json_text(operation, text):
    payload = operation(_FLAG_SCHEMA, "find", "--name", "A", "--tags", "[]",
                        "--payload", text, "--id", text)
    assert payload["variables"] == {"name": "A", "tags": [], "payload": text, "id": text}


_COMPOSITE_SCHEMA = {
    "queryType": {"name": "Query"},
    "mutationType": None,
    "types": [
        {
            "kind": "OBJECT",
            "name": "Query",
            "fields": [
                {"name": "search", "args": [],
                 "type": {"kind": "LIST", "name": None,
                          "ofType": _named("UNION", "SearchResult")}},
                {"name": "viewer", "args": [], "type": _named("OBJECT", "Viewer")},
                {"name": "count", "args": [], "type": _named("SCALAR", "Int")},
            ],
        },
        {"kind": "UNION", "name": "SearchResult", "fields": None},
        # Every field is an object nested past the default depth.
        {"kind": "OBJECT", "name": "Viewer",
         "fields": [{"name": "org", "args": [], "type": _named("OBJECT", "Org")}]},
        {"kind": "OBJECT", "name": "Org",
         "fields": [{"name": "owner", "args": [], "type": _named("OBJECT", "Viewer")}]},
        {"kind": "SCALAR", "name": "Int"},
    ],
}


@pytest.mark.parametrize("command, document", [
    ("search", "query { search { __typename } }"),
    ("viewer", "query { viewer { __typename } }"),
    ("count", "query { count }"),
])
def test_selection_fallback(operation, command, document):
    payload = operation(_COMPOSITE_SCHEMA, command)
    assert " ".join(payload["query"].split()) == document


_REQUIRED_ARGS_SCHEMA = {
    "queryType": {"name": "Query"},
    "mutationType": None,
    "types": [
        {
            "kind": "OBJECT",
            "name": "Query",
            "fields": [
                _field("repository", _named("OBJECT", "Repository"),
                       _arg("name", _non_null(_STRING))),
                _field("lookup", _named("OBJECT", "Lookup")),
            ],
        },
        {
            "kind": "OBJECT",
            "name": "Repository",
            "fields": [
                _field("id", _non_null(_named("SCALAR", "ID"))),
                # Scalar and object fields whose argument has to be supplied.
                _field("shortDescription", _STRING, _arg("limit", _non_null(_INT))),
                _field("issue", _named("OBJECT", "Issue"),
                       _arg("number", _non_null(_INT))),
                _field("pinned", {"kind": "LIST", "name": None,
                                  "ofType": _named("OBJECT", "Issue")},
                       _arg("ids", _non_null({"kind": "LIST", "name": None,
                                              "ofType": _STRING}))),
                # Optional, or required with a default: selectable as they are.
                _field("avatarUrl", _STRING, _arg("size", _INT)),
                _field("summary", _STRING, _arg("limit", _non_null(_INT), "200")),
                _field("issues", {"kind": "LIST", "name": None,
                                  "ofType": _named("OBJECT", "Issue")},
                       _arg("first", _INT)),
                _field("owner", _named("OBJECT", "User")),
            ],
        },
        {
            "kind": "OBJECT",
            "name": "Issue",
            "fields": [_field("title", _STRING)],
        },
        {
            "kind": "OBJECT",
            "name": "User",
            "fields": [
                _field("login", _STRING),
                _field("isFollowing", _named("SCALAR", "Boolean"),
                       _arg("login", _non_null(_STRING))),
            ],
        },
        {
            "kind": "OBJECT",
            "name": "Lookup",
            "fields": [_field("byId", _STRING, _arg("id", _non_null(_STRING)))],
        },
    ],
}


_INTERFACE_SCHEMA = {
    "queryType": {"name": "Query"},
    "types": [
        {"name": "Query", "fields": [_field("pullRequest", _named("OBJECT", "PullRequest"))]},
        {"name": "PullRequest", "fields": [
            _field("title", _STRING),
            _field("author", _named("INTERFACE", "Actor")),
            _field("reviewers", _list_of(_named("INTERFACE", "Actor"))),
            _field("subject", _named("UNION", "Subject")),
        ]},
        {"name": "Actor", "fields": [
            _field("login", _non_null(_STRING)),
            _field("avatarUrl", _STRING, _arg("size", _INT)),
            _field("follows", _named("INTERFACE", "Actor")),
        ]},
        {"name": "Subject", "fields": None},
    ],
}


def test_interface_children_get_their_common_fields(operation):
    # The members of this union are not known, so there is nothing to select.
    assert operation(_INTERFACE_SCHEMA, "pull-request")["query"] == (
        "query { pullRequest { title author { login avatarUrl } reviewers { login avatarUrl } } }"
    )


_RESULT_TYPE = _named("UNION", "Result")
_UNION_SCHEMA = {
    "queryType": {"name": "Query"},
    "types": [
        {"name": "Query", "fields": [
            _field("search", _list_of(_RESULT_TYPE)),
            _field("mention", _named("OBJECT", "Mention")),
            _field("results", _named("OBJECT", "ResultConnection")),
            _field("setting", _named("UNION", "Setting")),
        ]},
        {"name": "Mention", "fields": [_field("at", _STRING), _field("source", _RESULT_TYPE)]},
        {"name": "ResultConnection", "fields": [
            _field("edges", _list_of(_named("OBJECT", "ResultEdge"))),
        ]},
        {"name": "ResultEdge", "fields": [_field("node", _RESULT_TYPE)]},
        {"name": "Result", "fields": None,
         "possibleTypes": [{"name": "User"}, {"name": "Repository"}]},
        {"name": "User", "fields": [
            _field("id", _non_null(_INT)),
            _field("name", _STRING),
            _field("login", _STRING),
            _field("isFollowing", _STRING, _arg("login", _non_null(_STRING))),
            _field("url", _STRING),
            _field("owner", _named("OBJECT", "User")),
        ]},
        {"name": "Repository", "fields": [
            _field("url", _STRING),
            _field("id", _non_null(_INT)),
            # Not the type of User.name, so the two cannot share a selection.
            _field("name", _non_null(_STRING)),
            _field("isFollowing", _STRING, _arg("login", _non_null(_STRING))),
            _field("owner", _named("OBJECT", "User")),
        ]},
        {"name": "Setting", "fields": None,
         "possibleTypes": [{"name": "Switch"}, {"name": "Level"}]},
        {"name": "Switch", "fields": [_field("on", _STRING)]},
        {"name": "Level", "fields": [_field("level", _INT)]},
    ],
}


_RESULT_FIELDS = "{ __typename ... on User { url id } ... on Repository { url id } }"


@pytest.mark.parametrize("command, document", [
    ("search", f"query {{ search {_RESULT_FIELDS} }}"),
    ("mention", f"query {{ mention {{ at source {_RESULT_FIELDS} }} }}"),
    ("results", f"query {{ results {{ edges {{ node {_RESULT_FIELDS} }} }} }}"),
    # The members have no field in common.
    ("setting", "query { setting { __typename } }"),
])
def test_union_gets_the_fields_its_members_share(operation, command, document):
    assert operation(_UNION_SCHEMA, command)["query"] == document


def test_selection_skips_fields_requiring_arguments(operation):
    payload = operation(_REQUIRED_ARGS_SCHEMA, "repository", "--name", "mcp2cli")
    assert payload["query"] == (
        "query($name: String!) { repository(name: $name) "
        "{ id avatarUrl summary issues { title } owner { login } } }"
    )
    assert operation(_REQUIRED_ARGS_SCHEMA, "lookup")["query"] == (
        "query { lookup { __typename } }"
    )


def test_wrapped_object_selection_limits_depth_and_recursion(operation):
    node = _named("OBJECT", "Node")
    schema = {
        "queryType": {"name": "Query"},
        "types": [
            {"name": "Query", "fields": [_field("nodes", _non_null(_list_of(node)))]},
            {"name": "Node", "fields": [
                _field("id", _INT), _field("status", _named("ENUM", "Status")),
                _field("parent", node), _field("address", _named("OBJECT", "Address")),
            ]},
            {"name": "Address", "fields": [_field("city", _STRING), _field("owner", node)]},
        ],
    }
    assert operation(schema, "nodes")["query"] == "query { nodes { id status address { city } } }"
    assert operation(schema, "--fields", "id", "nodes")["query"] == "query { nodes { id } }"


@pytest.mark.parametrize("node, shortcut, selection", [
    (_named("OBJECT", "User"), False, "edges { cursor node { id name } }"),
    (_named("INTERFACE", "Entity"), False, "edges { cursor node { id } }"),
    (_named("UNION", "SearchResult"), False, "edges { cursor node { __typename } }"),
    # The nodes field already has the items.
    (_named("OBJECT", "User"), True, "edges { cursor } nodes { id name }"),
])
def test_selection_reaches_the_items_of_a_connection(operation, node, shortcut, selection):
    connection = [
        _field("edges", _list_of(_named("OBJECT", "ItemEdge"))),
        _field("pageInfo", _non_null(_named("OBJECT", "PageInfo"))),
    ]
    if shortcut:
        connection.insert(1, _field("nodes", _list_of(node)))
    schema = {
        "queryType": {"name": "Query"},
        "types": [
            {"name": "Query", "fields": [_field("items", _named("OBJECT", "ItemConnection"))]},
            {"name": "ItemConnection", "fields": connection},
            {"name": "ItemEdge", "fields": [_field("cursor", _STRING), _field("node", node)]},
            {"name": "PageInfo", "fields": [_field("hasNextPage", _named("SCALAR", "Boolean"))]},
            {"name": "User", "fields": [
                _field("id", _INT), _field("name", _STRING),
                _field("friends", _named("OBJECT", "ItemConnection")),
            ]},
            {"name": "Entity", "fields": [_field("id", _INT)]},
            {"name": "SearchResult", "fields": None},
        ],
    }
    assert operation(schema, "items")["query"] == (
        f"query {{ items {{ {selection} pageInfo {{ hasNextPage }} }} }}"
    )


def _name_collision_schema(query_fields=(), mutation_fields=()):
    """Minimal introspection schema with the given Query/Mutation field names."""
    def field(name):
        return {
            "name": name,
            "description": None,
            "args": [],
            "type": {"kind": "SCALAR", "name": "String", "ofType": None},
        }

    return {
        "queryType": {"name": "Query"},
        "mutationType": {"name": "Mutation"} if mutation_fields else None,
        "types": [
            {
                "name": "Query",
                "kind": "OBJECT",
                "fields": [field(n) for n in query_fields],
            },
            {
                "name": "Mutation",
                "kind": "OBJECT",
                "fields": [field(n) for n in mutation_fields],
            },
        ],
    }


@pytest.mark.parametrize("queries, mutations, aliases", [
    (["getUser", "get_user", "GetUser"], [],
     ["get-user", "query-get-user", "query-get-user-2"]),
    (["getUser", "get_user", "queryGetUser"], [],
     ["get-user", "query-get-user-2", "query-get-user"]),
    (["getUser", "get_user", "queryGetUser", "query_get_user_2"], [],
     ["get-user", "query-get-user-3", "query-get-user", "query-get-user-2"]),
    (["user"], ["user"], ["query-user", "mutation-user"]),
    (["getUser"], ["get_user"], ["get-user", "mutation-get-user"]),
    ([], ["getUser", "get_user"], ["get-user", "mutation-get-user"]),
    (["listUsers"], ["createUser"], ["list-users", "create-user"]),
])
def test_aliases_select_original_wire_fields(graphql_endpoint, queries, mutations, aliases):
    run, requests = graphql_endpoint
    schema = _name_collision_schema(["__schema", "__type", *queries], mutations)
    result = run(schema, "--list", "--compact", "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == aliases
    for index, (alias, field) in enumerate(zip(aliases, queries + mutations, strict=True)):
        kind = "query" if index < len(queries) else "mutation"
        result = run(schema, "--json", alias, reply={"data": {field: "matched"}})
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == "matched"
        payload, = requests
        assert " ".join(payload["query"].split()) == f"{kind} {{ {field} }}"
        assert payload["variables"] is None


@pytest.mark.parametrize("queries, mutations, name, document", [
    (["getUser"], ["createUser"], "getUser", "query { getUser }"),
    (["getUser"], ["createUser"], "createUser", "mutation { createUser }"),
    (["getUser", "get_user"], [], "get_user", "query { get_user }"),
    # The alias of User is user, which wins over the field with that name.
    (["User", "user"], [], "user", "query { User }"),
    (["User", "user"], [], "User", "query { User }"),
])
def test_original_field_names_work_after_aliases(operation, queries, mutations, name, document):
    query = operation(_name_collision_schema(queries, mutations), name)["query"]
    assert " ".join(query.split()) == document


def test_a_name_shared_by_a_query_and_a_mutation_is_ambiguous(graphql_endpoint):
    run, requests = graphql_endpoint
    result = run(_name_collision_schema(["user"], ["user"]), "user")
    assert result.returncode == 2
    assert 'ambiguous name: "user"; use --list' in result.stderr
    assert requests == []


def test_field_error_with_null_field_exits_nonzero(graphql_endpoint, graphql_schema):
    run, _ = graphql_endpoint
    result = run(graphql_schema, "user", "--id", "404", reply={
        "data": {"user": None},
        "errors": [{"message": "user not found", "path": ["user"]}],
    })
    assert result.returncode == 1
    assert result.stdout == ""
    assert "GraphQL error: user not found" in result.stderr


def test_partial_data_with_errors_is_still_printed(graphql_endpoint, graphql_schema):
    run, _ = graphql_endpoint
    response = {
        "data": {"user": {"id": "1", "name": "Alice", "address": None}},
        "errors": [{"message": "address unavailable", "path": ["user", "address"]}],
    }
    result = run(graphql_schema, "user", "--id", "1", reply=response)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == response


@pytest.mark.parametrize("errors", [None, []])
def test_null_field_without_errors_is_not_a_failure(graphql_endpoint, graphql_schema, errors):
    run, _ = graphql_endpoint
    result = run(graphql_schema, "user", "--id", "404",
                 reply={"data": {"user": None}, "errors": errors})
    assert result.returncode == 0
    assert json.loads(result.stdout) is None
    assert result.stderr == ""


_NULLABLE_SCHEMA = {
    "queryType": {"name": "Query"},
    "mutationType": {"name": "Mutation"},
    "types": [
        {"name": "Query", "fields": []},
        {"name": "Mutation", "fields": [
            _field("updateTask", _named("SCALAR", "Boolean"),
                   _arg("id", _non_null(_named("SCALAR", "ID"))),
                   _arg("assignee", _named("SCALAR", "ID")),
                   _arg("points", _INT),
                   _arg("done", _named("SCALAR", "Boolean")),
                   _arg("labels", _list_of(_non_null(_STRING))),
                   _arg("state", _named("ENUM", "State"))),
        ]},
        {"name": "State", "enumValues": [{"name": "OPEN"}, {"name": "CLOSED"}]},
    ],
}


@pytest.mark.parametrize("name, notation", [
    ("assignee", "ID"), ("points", "Int"), ("done", "Boolean"),
    ("labels", "[String!]"), ("state", "State"),
])
def test_null_clears_a_nullable_argument(operation, name, notation):
    payload = operation(_NULLABLE_SCHEMA, "update-task", "--id", "null", f"--{name}", "null")
    assert payload["variables"] == {"id": "null", name: None}
    assert payload["query"].startswith(f"mutation($id: ID!, ${name}: {notation}) ")


def test_help_marks_nullable_arguments(graphql_endpoint):
    run, _ = graphql_endpoint
    lines = run(_NULLABLE_SCHEMA, "update-task", "--help").stdout.splitlines()
    flags = {line.split()[0]: line for line in lines if line.startswith("  --")}
    assert "(or null)" not in flags["--id"]
    assert flags["--state"].endswith("[OPEN CLOSED] (or null)")


def test_baked_endpoint(graphql_endpoint, tmp_path):
    run, requests = graphql_endpoint
    schema = {
        "queryType": {"name": "Query"},
        "mutationType": {"name": "Mutation"},
        "types": [
            {"name": "Query", "fields": [
                _field("user", _STRING, _arg("id", _STRING)), _field("userSecret", _STRING),
            ]},
            {"name": "Mutation", "fields": [_field("deleteUser", _STRING)]},
        ],
    }
    assert run(schema, "--list", reply={"data": {"user": "Ada"}}).returncode == 0
    env = {**os.environ, "MCP2CLI_CONFIG_DIR": str(tmp_path / "config"), "MCP2CLI_CACHE_DIR": str(tmp_path / "cache")}

    def baked(*args):
        result = _run(list(args), env=env)
        assert result.returncode == 0, result.stderr
        return result.stdout

    baked("bake", "create", "people", "--graphql", run.url, "--include", "user*,delete*", "--exclude", "*-secret")
    assert json.loads(baked("bake", "show", "people"))["source"] == run.url
    assert [row["name"] for row in json.loads(baked("@people", "--list", "--json"))] == ["user", "delete-user"]
    assert baked("@people", "user", "--id", "7").strip() == "Ada"
    assert requests[-1]["variables"] == {"id": "7"}
    assert _run(["@people", "user-secret"], env=env).returncode != 0


def test_a_baked_tool_has_one_source(tmp_path):
    env = {**os.environ, "MCP2CLI_CONFIG_DIR": str(tmp_path)}
    result = _run(["bake", "create", "both", "--graphql", "http://a.test", "--mcp", "http://b.test"], env=env)
    assert result.returncode == 1
    assert "--graphql are mutually exclusive" in result.stderr


@pytest.fixture
def baked_shop(graphql_endpoint, tmp_path):
    """Save an endpoint with filters, and return how to run it and what was sent."""
    run, requests = graphql_endpoint
    schema = {
        "queryType": {"name": "Query"},
        "mutationType": {"name": "Mutation"},
        "types": [
            {"name": "Query", "fields": [_field("deleteLog", _STRING), _field("dup", _STRING), _field("getUser", _named("OBJECT", "User"))]},
            {"name": "Mutation", "fields": [
                _field("deleteLog", _STRING), _field("dup", _STRING), _field("deleteUser", _STRING),
                _field("updateUser", _named("OBJECT", "User")),
            ]},
            {"name": "User", "fields": [_field("id", _STRING), _field("friend", _named("OBJECT", "User"), _arg("q", _STRING))]},
        ],
    }
    assert run(schema, "--list", reply={"data": {"updateUser": {"id": "1"}}}).returncode == 0
    env = {**os.environ, "MCP2CLI_CONFIG_DIR": str(tmp_path / "config"), "MCP2CLI_CACHE_DIR": str(tmp_path / "cache")}

    def bake(*filters):
        result = _run(["bake", "create", "shop", "--force", "--graphql", run.url, *filters], env=env)
        assert result.returncode == 0, result.stderr
        return lambda *args: _run(["@shop", *args], env=env)

    return bake, requests


@pytest.mark.parametrize("filters,names", [
    (["--exclude", "delete-*"], ["get-user", "query-dup", "mutation-dup", "update-user"]),
    (["--exclude", "mutation-delete-log,dup"], ["get-user", "query-delete-log", "delete-user", "update-user"]),
    (["--include", "delete-log"], ["query-delete-log", "mutation-delete-log"]),
    (["--include", "query-*"], ["query-delete-log", "query-dup"]),
    (["--include", "dup", "--exclude", "mutation-*"], ["query-dup"]),
])
def test_filters_match_the_name_behind_a_prefix(baked_shop, filters, names):
    bake, requests = baked_shop
    shop = bake(*filters)
    listed = [row["name"] for row in json.loads(shop("--list", "--json").stdout)]
    assert sorted(listed) == sorted(names)
    if "mutation-delete-log" not in names:
        assert shop("mutation-delete-log").returncode != 0
        assert requests == []


def test_filters_apply_to_original_names(baked_shop):
    bake, requests = baked_shop
    shop = bake("--exclude", "delete-*")
    refused = shop("deleteUser")
    assert refused.returncode == 2
    assert 'invalid choice: "deleteUser"' in refused.stderr
    assert requests == []
    assert shop("updateUser").returncode == 0
    assert len(requests) == 1


@pytest.mark.parametrize("fields", [
    "id } deleteUser x: updateUser { id",
    "id } deleteUser #",
    "id } deleteUser x: updateUser { id # {",
    'friend(q: "{") { id } } deleteUser x: updateUser { id',
    'friend(q: """ \\""" { """) { id } } deleteUser x: updateUser { id',
    'friend(q: "\\"{") { id } } deleteUser x: updateUser { id',
    "id } } mutation Other { deleteUser x: updateUser { id",
    "friend { id",
])
def test_fields_stay_inside_a_filtered_command(baked_shop, fields):
    bake, requests = baked_shop
    result = bake("--exclude", "delete-*")("--fields", fields, "update-user")
    assert result.returncode == 2, result.stdout
    assert "--fields" in result.stderr
    assert requests == []


@pytest.mark.parametrize("fields", [
    "id",
    "id friend { id friend { id } }",
    'other: friend(q: "} deleteUser {") { id }',
    'friend(q: """ } "quoted" \\""" } """) { id }',
    'friend(q: "a \\" }") { id }',
    'friend(q: "") { id }',
    "... on User { id } ... @include(if: true) { id }",
    "id # a } comment\n friend { id }",
    "find(where: {a: {b: 1}}, in: [{c: 2}]) { id }",
])
def test_complete_fields_still_work_in_a_filtered_command(baked_shop, fields):
    bake, requests = baked_shop
    result = bake("--exclude", "delete-*")("--fields", fields, "update-user")
    assert result.returncode == 0, result.stderr
    assert requests[-1]["query"] == "mutation { updateUser { " + fields + " } }"


def test_fields_are_only_checked_with_filters(baked_shop):
    bake, requests = baked_shop
    fields = "...Names } } fragment Names on User { friend { id"
    assert bake()("--fields", fields, "update-user").returncode == 0
    assert requests[-1]["query"] == "mutation { updateUser { " + fields + " } }"
