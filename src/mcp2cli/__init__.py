"""mcp2cli — Turn any MCP server or OpenAPI spec into a CLI."""

from __future__ import annotations

from importlib.metadata import version as _pkg_version

__version__ = _pkg_version("mcp2cli")

import argparse
import copy
import hashlib
import hmac
import json
import mimetypes
import os
import fnmatch
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn
from urllib.parse import parse_qs, quote, unquote, urlparse

from datetime import datetime, timezone

import anyio
import httpx

if TYPE_CHECKING:
    from mcp.shared.auth import OAuthToken

IS_WINDOWS = os.name == "nt"

CACHE_DIR = Path(
    os.environ.get("MCP2CLI_CACHE_DIR", Path.home() / ".cache" / "mcp2cli")
)
DEFAULT_CACHE_TTL = 3600
# Client-side capability the user opted into (see --root).
_ROOTS: list[str] = []
USAGE_FILE = CACHE_DIR / "usage.json"
CONFIG_DIR = Path(
    os.environ.get("MCP2CLI_CONFIG_DIR", Path.home() / ".config" / "mcp2cli")
)
BAKED_FILE = CONFIG_DIR / "baked.json"
ARGPARSE_HELP_PERCENT_RE = re.compile(r"(?<!%)%(?![%\(])")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class ParamDef:
    name: str  # kebab-case CLI flag
    original_name: str  # original name for API/tool call
    python_type: type | None  # None means boolean (--flag / --no-flag)
    required: bool = False
    description: str = ""
    choices: list | None = None
    location: str = "body"  # path|query|header|body|tool_input
    schema: dict = field(default_factory=dict)
    cli_name: str | None = None  # collision-free argparse flag name
    style: str | None = None  # OpenAPI parameter serialization
    explode: bool = False


@dataclass
class CommandDef:
    name: str
    description: str = ""
    params: list[ParamDef] = field(default_factory=list)
    has_body: bool = False
    # OpenAPI
    method: str | None = None
    path: str | None = None
    content_type: str | None = None  # None = json, "multipart/form-data", etc.
    # MCP
    tool_name: str | None = None
    # GraphQL
    graphql_operation_type: str | None = None  # "query" or "mutation"
    graphql_field_name: str | None = None      # original field name pre-kebab
    graphql_return_type: dict | None = None    # return type info for selection set


@dataclass
class BakeConfig:
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    methods: list[str] = field(default_factory=list)
    prog: str | None = None
    description: str | None = None


_DEFAULT_PARSER_DESCRIPTION = "Turn any MCP server or OpenAPI spec into a CLI"


def _parser_branding(bake_config: BakeConfig | None) -> tuple[str, str]:
    if bake_config is not None and bake_config.prog is not None:
        description = bake_config.description or _DEFAULT_PARSER_DESCRIPTION
        return bake_config.prog, description
    return "mcp2cli", _DEFAULT_PARSER_DESCRIPTION


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def resolve_secret(value: str) -> str:
    """Resolve a secret value from env var, file, or literal.

    Supports:
      env:VAR_NAME   — read from environment variable
      file:/path     — read from file (trailing newline stripped)
      literal value  — returned as-is
    """
    if value.startswith("env:"):
        var = value[4:]
        resolved = os.environ.get(var)
        if resolved is None:
            print(f"Error: environment variable {var!r} is not set", file=sys.stderr)
            sys.exit(1)
        return resolved
    if value.startswith("file:"):
        path = Path(value[5:])
        if not path.exists():
            print(f"Error: secret file not found: {path}", file=sys.stderr)
            sys.exit(1)
        return path.read_text().rstrip("\n")
    return value


def escape_argparse_help(help_text: str) -> str:
    """Escape literal percent signs in help text for argparse."""
    return ARGPARSE_HELP_PERCENT_RE.sub("%%", help_text)


def _parse_kv_list(
    items: list[str],
    delimiter: str,
    label: str,
    *,
    resolve_values: bool = False,
) -> list[tuple[str, str]]:
    """Parse a list of 'KEY<delimiter>VALUE' strings into (key, value) pairs.

    Exits with an error message if any item is missing the delimiter.
    When *resolve_values* is True, each value is passed through :func:`resolve_secret`.
    """
    result: list[tuple[str, str]] = []
    for item in items:
        if delimiter not in item:
            print(f"Error: invalid {label} format: {item!r}", file=sys.stderr)
            sys.exit(1)
        k, v = item.split(delimiter, 1)
        k, v = k.strip(), v.strip()
        if resolve_values:
            v = resolve_secret(v)
        result.append((k, v))
    return result


def read_stdin_json(context: str):
    raw = sys.stdin.read()
    if not raw.strip():
        print(
            f"Error: --stdin expects JSON for {context}, but stdin was empty.",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        print(
            f"Error: invalid JSON on stdin for {context} "
            f"(line {exc.lineno}, column {exc.colno}).",
            file=sys.stderr,
        )
        sys.exit(1)


def parse_json_arg(raw: str, context: str):
    """Parse the JSON request handed to --req-json on the command line."""
    if not raw.strip():
        print(
            f"Error: --req-json expects JSON for {context}, but the value was empty.",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        print(
            f"Error: invalid JSON in --req-json for {context} "
            f"(line {exc.lineno}, column {exc.colno}).",
            file=sys.stderr,
        )
        sys.exit(1)


_JSON_MERGE_LOCATIONS = ("body", "tool_input", "graphql_arg")


def _merge_json_flag_args(data, cmd, args, context: str, source: str):
    """Merge explicitly passed parameter flags into the JSON request object.

    Without this, the JSON request used to be taken verbatim and silently
    dropped every parameter flag given alongside it. A flag that disagrees with
    the same key in the JSON is an error rather than a silent override in
    either direction. *source* names the flag the JSON came from, so the error
    points at the one the user actually typed.
    """
    flags = {}
    for p in cmd.params:
        val = getattr(args, _param_dest(p), None)
        if val is None:
            continue
        flag = f"--{p.cli_name or p.name}"
        if p.location == "file":
            print(f"Error: {flag} cannot be combined with {source}.", file=sys.stderr)
            sys.exit(1)
        if p.location in _JSON_MERGE_LOCATIONS:
            flags[p.original_name] = (flag, coerce_value(val, p.schema))
    if not flags:
        return data
    if not isinstance(data, dict):
        names = ", ".join(flag for flag, _ in flags.values())
        print(
            f"Error: {names} can only be merged into a JSON object on {source} "
            f"for {context}.",
            file=sys.stderr,
        )
        sys.exit(1)
    merged = dict(data)
    conflicts = []
    for key, (flag, value) in flags.items():
        if key in merged and merged[key] != value:
            conflicts.append(
                f"{flag} {json.dumps(value)} vs \"{key}\": {json.dumps(merged[key])}"
            )
        merged[key] = value
    if conflicts:
        print(
            f"Error: flags conflict with the {source} JSON for {context}: "
            + "; ".join(conflicts)
            + ". Pass each value in one place, or make them agree.",
            file=sys.stderr,
        )
        sys.exit(1)
    return merged


def resolve_json_input(args, cmd, context: str):
    """Return the JSON request supplied by --req-json or --stdin, else None.

    Parameter flags are merged in, so a call can mix a JSON skeleton with a few
    explicit overrides. --req-json keeps the request out of the shell pipeline,
    which is the awkward part on Windows.
    """
    raw = getattr(args, "req_json", None)
    if raw is not None:
        return _merge_json_flag_args(
            parse_json_arg(raw, context), cmd, args, context, "--req-json"
        )
    if getattr(args, "stdin", False) is True:
        return _merge_json_flag_args(
            read_stdin_json(context), cmd, args, context, "--stdin"
        )
    return None


def split_shell_command(command: str) -> list[str]:
    """Split a shell-style command string into an argv list.

    ``shlex.split`` defaults to POSIX rules, which treat backslash as an escape
    and therefore mangle native Windows paths (``D:\\tools\\python.exe`` becomes
    ``D:toolspython.exe``).  On Windows keep the backslashes and strip any
    surrounding quotes instead.
    """
    if IS_WINDOWS:
        parts = shlex.split(command, posix=False)
        return [
            p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p
            for p in parts
        ]
    return shlex.split(command)


def _normalize_schema_type(t):
    """JSON Schema allows "type": ["integer", "null"] (array form). Reduce it
    to the single concrete type, dropping "null"; anything else passes through."""
    if isinstance(t, list):
        concrete = [x for x in t if x != "null"]
        return concrete[0] if len(concrete) == 1 else None
    return t


def _collapse_nullable(schema: dict) -> dict:
    """Pydantic (FastMCP, FastAPI) writes Optional[T] as
    {"anyOf": [{T}, {"type": "null"}]} with no top-level "type". Reduce that
    to {T}, keeping outer keys such as description; anything else passes
    through."""
    if not isinstance(schema, dict) or "type" in schema:
        return schema
    unions = [k for k in ("anyOf", "oneOf") if k in schema]
    if len(unions) != 1 or not isinstance(schema[unions[0]], list):
        return schema
    branches = schema[unions[0]]
    concrete = [b for b in branches if not (isinstance(b, dict) and b.get("type") == "null")]
    if len(branches) != 2 or len(concrete) != 1 or not isinstance(concrete[0], dict):
        return schema
    outer = {k: v for k, v in schema.items() if k != unions[0]}
    return {**concrete[0], **outer}


def _union_branch_types(schema: dict) -> set[str]:
    """Collect the JSON types an anyOf/oneOf union admits, recursing into
    nested unions. A branch without a usable "type" (a bare const, a $ref)
    counts as "other": it may accept non-numeric values."""
    types: set[str] = set()
    alternatives = schema.get("anyOf") or schema.get("oneOf") or []
    if not isinstance(alternatives, list):
        return types
    for alt in alternatives:
        if not isinstance(alt, dict):
            types.add("other")
            continue
        t = alt.get("type")
        if isinstance(t, list):
            types.update(x for x in t if isinstance(x, str))
        elif isinstance(t, str):
            types.add(t)
        elif alt.get("anyOf") or alt.get("oneOf"):
            types |= _union_branch_types(alt)
        else:
            types.add("other")
    return types


def _union_prefer_numeric(schema: dict):
    """Pick an argparse type for an anyOf/oneOf union with a numeric branch.

    Returns None when no branch is integer/number, so callers fall back to
    default logic. A purely numeric union gets int or float. A union that also
    admits other values (the common MCP pattern
    ``anyOf: [{type: string, const: ""}, {type: integer, minimum: 1}]``, or a
    plain ``int | str``) gets a converter that sends the value as a number
    when it parses as one and keeps the string otherwise, so ``--precision 6``
    goes out as 6 while ``--id abc`` still goes out as "abc".
    """
    types = _union_branch_types(schema)
    converters = []
    if "integer" in types:
        converters.append(int)
    if "number" in types:
        converters.append(float)
    if not converters:
        return None
    keeps_string = bool(types - {"integer", "number", "null"})
    if len(converters) == 1 and not keeps_string:
        return converters[0]

    def convert(value: str):
        for conv in converters:
            try:
                return conv(value)
            except ValueError:
                pass
        if keeps_string:
            return value
        raise ValueError(value)

    convert.__name__ = "|".join(
        [c.__name__ for c in converters] + (["str"] if keeps_string else [])
    )
    return convert


def schema_type_to_python(schema: dict) -> tuple[type | None, str]:
    t = _normalize_schema_type(schema.get("type"))
    if t == "integer":
        return int, ""
    if t == "number":
        return float, ""
    if t == "boolean":
        return None, ""
    if t == "array":
        return str, " (JSON array)"
    if t == "object":
        return str, " (JSON object)"
    if t is None:
        # No "type" but an enum: infer the argparse type from the values, so
        # numeric enums stay callable (otherwise argparse parses the flag as a
        # string and rejects it against numeric choices).
        enum = schema.get("enum")
        if enum and not any(isinstance(v, bool) for v in enum):
            if all(isinstance(v, int) for v in enum):
                return int, ""
            if all(isinstance(v, (int, float)) for v in enum):
                return float, ""
    # No "type" but an anyOf/oneOf union with a numeric branch: send numbers
    # as numbers (see _union_prefer_numeric). A top-level "type" constrains
    # every branch, so it wins and is handled above.
    if t is None and (schema.get("anyOf") is not None or schema.get("oneOf") is not None):
        union_type = _union_prefer_numeric(schema)
        if union_type is not None:
            return union_type, ""
    return str, ""


def _coerce_item(value: str, item_type: str | None):
    """Coerce a single string value to the given JSON schema type."""
    if item_type == "integer":
        return int(value)
    if item_type == "number":
        return float(value)
    if item_type == "boolean":
        return value.lower() in ("true", "1", "yes")
    return value


def coerce_value(value, schema: dict):
    if value is None:
        return None
    t = _normalize_schema_type(schema.get("type"))
    if t == "array":
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    return parsed
            except (json.JSONDecodeError, TypeError):
                pass
            item_type = _normalize_schema_type(schema.get("items", {}).get("type"))
            if "," in value:
                return [_coerce_item(v.strip(), item_type) for v in value.split(",")]
            return [_coerce_item(value, item_type)]
        return value
    if t == "object":
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value
    if t == "boolean":
        return bool(value)
    if t == "integer":
        return int(value)
    if t == "number":
        return float(value)
    # Schema-less fallback: try to parse JSON objects/arrays from strings
    if t is None and isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped[0] in ('{', '['):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, (dict, list)):
                    return parsed
            except (json.JSONDecodeError, TypeError):
                pass
    return value


def to_kebab(name: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", name)
    return s.replace("_", "-").lower()


def _find_toon_cli() -> tuple[str, ...] | None:
    """Return argv for the TOON CLI, or None if unavailable."""
    if shutil.which("toon"):
        return ("toon",)
    # npx ships with Node.js, but having it says nothing about the package.
    # `--no` forbids npx's implicit registry download, so a missing package
    # fails in about a second instead of turning --toon into a network fetch
    # racing the timeout in _toon_encode.
    if shutil.which("npx"):
        return ("npx", "--no", "@toon-format/cli")
    return None


def _toon_encode(json_str: str) -> str | None:
    """Pipe JSON through the TOON CLI. Returns TOON text or None on failure."""
    cmd = _find_toon_cli()
    if cmd is None:
        return None
    try:
        result = subprocess.run(
            cmd,
            input=json_str.encode("utf-8"),
            capture_output=True,
            timeout=10,
        )
        if result.returncode == 0:
            return result.stdout.decode("utf-8")
    except (subprocess.TimeoutExpired, FileNotFoundError, UnicodeError):
        pass
    return None


# ---------------------------------------------------------------------------
# MCP SDK compatibility (v1 and v2)
# ---------------------------------------------------------------------------

# SDK 2.0 renamed model fields from camelCase to snake_case, keeping camelCase
# only as serialization aliases -- so attribute access has to use the new name
# while the wire format is unchanged. A name missing from this map is an
# unhandled rename and raises KeyError rather than silently reading None.
_MCP_RENAMED_FIELDS = {
    "inputSchema": "input_schema",
    "outputSchema": "output_schema",
    "nextCursor": "next_cursor",
    "resourceTemplates": "resource_templates",
    "uriTemplate": "uri_template",
    "mimeType": "mime_type",
    "structuredContent": "structured_content",
    "isError": "is_error",
    "hasMore": "has_more",
}


def _mcp_attr(obj, name: str):
    """Read an SDK model field across the v1/v2 camelCase -> snake_case rename."""
    try:
        return getattr(obj, name)
    except AttributeError:
        return getattr(obj, _MCP_RENAMED_FIELDS[name])


def _demote_meta_alias(node: dict) -> None:
    """Emit the SDK's ``_meta`` alias as ``meta``, the spelling mcp2cli ships."""
    if "_meta" in node:
        node["meta"] = node.pop("_meta")


def _mcp_dump(model) -> dict:
    """Serialize an SDK model using the camelCase wire names on either major.

    v2 renamed model attributes to snake_case, so a plain ``model_dump()``
    would silently change mcp2cli's ``--json`` envelope from ``isError`` to
    ``is_error`` depending on which SDK happened to be installed. ``by_alias``
    pins the wire spelling on both.

    ``meta`` is aliased to ``_meta`` in both majors, and mcp2cli has always
    emitted it as ``meta``, so it is mapped back -- but only on the envelope
    and its content items, which the SDK owns. ``structuredContent`` is the
    tool's own payload and is never rewritten, so a tool that legitimately
    returns a ``_meta`` key keeps it.
    """
    data = model.model_dump(mode="json", by_alias=True)
    _demote_meta_alias(data)
    for item in data.get("content") or ():
        if isinstance(item, dict):
            _demote_meta_alias(item)
    return data


def _resource_uri(uri: str):
    """Coerce a resource URI to what ``resources/read`` expects.

    v1 types the request param as a pydantic ``AnyUrl``; v2 takes a plain
    string and rejects an ``AnyUrl``.
    """
    from mcp.types import ReadResourceRequestParams

    if ReadResourceRequestParams.model_fields["uri"].annotation is str:
        return uri
    from pydantic import AnyUrl

    return AnyUrl(uri)


@asynccontextmanager
async def _streamable_streams(url: str, headers=None, auth=None):
    """Open a streamable-http transport, yielding ``(read, write)``.

    Three things differ across SDK majors here, which is why this is the only
    place that talks to that transport (issues #68, #74):

    * v2 dropped the ``streamablehttp_client`` alias, keeping only
      ``streamable_http_client`` -- the original break.
    * that surviving function takes a pre-built ``http_client`` instead of
      ``headers``/``auth``, and v2 is built on **httpx2**, not httpx, so the
      client has to come from the SDK's own factory to be the right flavour.
    * v1 yields a third element (a get-session-id callback) that v2 dropped.
      mcp2cli never used it, so both shapes collapse to ``(read, write)``.
    """
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    async with create_mcp_http_client(headers=headers, auth=auth) as client:
        async with streamable_http_client(url, http_client=client) as streams:
            yield streams[0], streams[1]


async def _list_page(session, method: str, cursor: str | None):
    """Request one page of a paginated ``*/list`` call (``method`` is the
    session method name, e.g. ``list_tools``).

    Both majors accept ``params``; v1's ``cursor=`` shorthand is deprecated
    there and gone in v2, so this is the one spelling that works on both.
    """
    from mcp.types import PaginatedRequestParams

    params = PaginatedRequestParams(cursor=cursor) if cursor else None
    return await getattr(session, method)(params=params)


def _authorization_code_result(code: str, state: str | None, iss: str | None = None):
    """Wrap a callback result in whatever ``callback_handler`` must return.

    v1 expects a plain ``(code, state)`` tuple; v2 expects an
    ``AuthorizationCodeResult`` model. ``iss`` is the RFC 9207
    authorization-response issuer: when the authorization server advertises it
    in its metadata, the SDK validates the redirect's ``iss`` and fails the
    flow if the value never reaches it.
    """
    try:
        from mcp.shared.auth import AuthorizationCodeResult
    except ImportError:
        return (code, state)
    return AuthorizationCodeResult(code=code, state=state, iss=iss)


def _ensure_utf8_output() -> None:
    """Make non-ASCII output safe on consoles that cannot encode it.

    JSON is emitted with ``ensure_ascii=False`` (issue #62), so CJK and emoji
    reach stdout as real characters instead of ``\\uXXXX``. On a stream whose
    encoding cannot represent them -- a redirected pipe under a legacy
    Windows code page such as cp936 -- ``print()`` would raise
    ``UnicodeEncodeError`` where the old escaped output was merely ugly.
    Prefer UTF-8; if the stream refuses to be reconfigured, degrade to
    backslash escapes, i.e. the pre-#62 shape, rather than crashing.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except Exception:
            try:
                reconfigure(errors="backslashreplace")
            except Exception:
                pass


def _apply_head(data, n: int):
    """Truncate data to first N elements (array) or return as-is (dict/scalar)."""
    if isinstance(data, list):
        return data[:n]
    return data


def _emit_json(data, pretty: bool = False) -> None:
    """Print *data* as JSON. Indented when *pretty* or stdout is a TTY, else compact."""
    if pretty or sys.stdout.isatty():
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(data, ensure_ascii=False))


def output_result(
    data,
    *,
    pretty: bool = False,
    raw: bool = False,
    toon: bool = False,
    head: int | None = None,
    json_output: bool = False,
):
    # --json forces valid JSON for every command, overriding --raw and --toon
    # (both of which can produce non-JSON). Strings that contain JSON are
    # unwrapped; everything else is emitted as a JSON value (e.g. a string
    # literal for plain prose), guaranteeing parseable stdout.
    if json_output:
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
        if head is not None:
            data = _apply_head(data, head)
        _emit_json(data, pretty)
        return
    if raw:
        if isinstance(data, str):
            print(data)
        else:
            print(json.dumps(data, ensure_ascii=False))
        return
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            print(data)
            return
    if head is not None:
        data = _apply_head(data, head)
    if toon:
        encoded = _toon_encode(json.dumps(data, ensure_ascii=False))
        if encoded is not None:
            print(encoded, end="")
            return
        print(
            "Warning: --toon requires the TOON CLI (@toon-format/cli). "
            "Install with: npm install -g @toon-format/cli",
            file=sys.stderr,
        )
        # Fall through to normal output
    _emit_json(data, pretty)


def _python_type_name(t: type | None) -> str:
    """Human/JSON-friendly type label for a ParamDef.python_type (None = boolean flag)."""
    if t is None:
        return "boolean"
    return getattr(t, "__name__", str(t))


def _param_dest(p: "ParamDef") -> str:
    """Return the argparse destination allocated for a parameter."""
    return (p.cli_name or p.name).replace("-", "_")


def _allocate_param_cli_names(
    cmd: "CommandDef", reserved: tuple[str, ...] = ()
) -> None:
    """Assign unique parameter flags without shadowing built-in options."""
    natural_names = {p.name for p in cmd.params}
    used = {"help", *reserved}
    if cmd.has_body:
        used.update(("stdin", "req-json"))

    for p in cmd.params:
        name = p.name
        if name in used:
            stem = f"arg-{name}"
            name = stem
            suffix = 2
            while name in used or name in natural_names:
                name = f"{stem}-{suffix}"
                suffix += 1
        p.cli_name = name
        used.add(name)


def _param_to_dict(p: "ParamDef") -> dict:
    d = {
        "name": p.cli_name or p.name,
        "type": _python_type_name(p.python_type),
        "required": p.required,
        "description": p.description,
        "location": p.location,
    }
    if p.choices:
        d["choices"] = p.choices
    return d


def command_to_dict(cmd: "CommandDef") -> dict:
    """Serialize a CommandDef to a JSON-friendly dict for `--list --json`."""
    d: dict = {"name": cmd.name, "description": cmd.description or ""}
    if cmd.method:
        d["method"] = cmd.method.upper()
    if cmd.path:
        d["path"] = cmd.path
    if cmd.tool_name:
        d["toolName"] = cmd.tool_name
    if cmd.graphql_operation_type:
        d["operationType"] = cmd.graphql_operation_type
    d["parameters"] = [_param_to_dict(p) for p in cmd.params]
    return d


def print_commands_json(
    commands: "list[CommandDef]", compact: bool = False, pretty: bool = False
) -> None:
    """Emit a command list as JSON (array of objects, or names when *compact*)."""
    if compact:
        payload = [cmd.name for cmd in commands]
    else:
        payload = [command_to_dict(cmd) for cmd in commands]
    _emit_json(payload, pretty)


def _build_http_headers(auth_headers: list[tuple[str, str]], multipart: bool = False) -> dict[str, str]:
    """Build HTTP headers dict from auth_headers with a Content-Type default."""
    headers = dict(auth_headers)
    if not multipart:
        headers.setdefault("Content-Type", "application/json")
    return headers


def _http_request(method: str, url, *, timeout: float, oauth_provider=None, **kwargs):
    if oauth_provider is None:
        with httpx.Client(timeout=timeout) as client:
            return client.request(method, str(url), **kwargs)

    async def request():
        # The SDK factory selects the HTTP client matching its async OAuth provider.
        from mcp.shared._httpx_utils import create_mcp_http_client

        async with create_mcp_http_client(auth=oauth_provider) as client:
            return await client.request(
                method, str(url), timeout=timeout, follow_redirects=False, **kwargs,
            )

    return anyio.run(request)


def _handle_http_error(resp) -> None:
    """Print error and exit(1) on non-2xx HTTP response."""
    if not 200 <= resp.status_code < 300:
        print(f"Error {resp.status_code}: {resp.text}", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------


def cache_key_for(config: dict) -> str:
    """
    Generate cache key from tool configuration dict.

    Hashes all config fields that affect MCP server behavior to ensure
    unique caching for tools with the same URL but different configurations.
    """
    # Exclude fields that don't affect which tools are returned
    cache_config = {
        k: v for k, v in config.items()
        if k not in ('cache_ttl', 'description', 'include', 'exclude', 'methods')
    }
    # Ensure auth_headers are sorted for stable hashing
    if 'auth_headers' in cache_config and cache_config['auth_headers']:
        cache_config['auth_headers'] = sorted(cache_config['auth_headers'])

    return hashlib.sha256(
        json.dumps(cache_config, sort_keys=True).encode()
    ).hexdigest()[:16]

def load_cached(key: str, ttl: int) -> dict | None:
    """Read a cache entry, or None when it is missing, stale or unusable.

    A corrupt entry is treated as a miss rather than an error. The cache is
    an optimisation, so a bad file should cost one refetch -- not every
    later invocation, until someone works out which file to delete by hand.
    This matches _load_usage() and _load_baked_all(), which already tolerate
    exactly this.
    """
    path = CACHE_DIR / f"{key}.json"
    # On Windows a concurrent os.replace() and this read exclude each other, so
    # a read can fail with a sharing violation that lasts one syscall. Retry
    # briefly instead of reporting a miss the caller would refetch for.
    for attempt in range(6):
        if not path.exists():
            return None
        try:
            age = time.time() - path.stat().st_mtime
            if age >= ttl:
                return None
            return json.loads(path.read_text())
        except PermissionError:
            if attempt == 5:
                return None
            time.sleep(0.01)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            return None


class _ReplaceBlockedError(PermissionError):
    """os.replace() onto ``filename`` was still refused after the retries.

    On Windows this is a concurrent reader holding the file open. It is a
    PermissionError, so callers that cannot afford to lose a write still
    fail, while save_cache() can skip exactly this case and nothing else.
    """


def _write_private_file(path: Path, text: str) -> None:
    """Atomically replace ``path`` with ``text``, readable by the owner only.

    A plain write_text() is not atomic: an interrupt, a full disk or two
    concurrent mcp2cli runs can leave a half-written file behind. Write to a
    freshly created temp file in the same directory, then os.replace() it
    into place -- readers only ever observe the old file or the new one.

    The temp file comes from tempfile.mkstemp(), so every writer gets storage
    of its own. A pid-derived name does not: two threads of one process share
    it, and each open() truncates whatever the other has written so far, so
    the file that gets replaced into place is a splice of both payloads.
    mkstemp() also creates the file 0600 whatever the umask, so secrets
    (OAuth tokens, client secrets, session tokens) are never readable by
    other accounts, not even briefly. Windows ignores the mode.

    Windows refuses to replace a file that another process holds open for
    reading, so a concurrent reader turns the swap into PermissionError.
    Readers only hold the file for one read, so the swap is retried briefly
    before _ReplaceBlockedError is raised.

    Any failure -- including Ctrl-C -- removes the temp file and leaves the
    file already on disk untouched.
    """
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                if attempt == 5:
                    raise _ReplaceBlockedError(
                        exc.errno, exc.strerror, str(path)
                    ) from exc
                time.sleep(0.01)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _make_private_dir(path: Path) -> None:
    """Create ``path`` (with parents) and restrict it to the owner.

    mkdir(mode=0o700) is masked by the umask and leaves an existing
    directory alone, so the mode is set explicitly -- which also tightens a
    directory an older version created world-readable. Windows has no POSIX
    modes to set.
    """
    path.mkdir(parents=True, exist_ok=True)
    if not IS_WINDOWS:
        with suppress(OSError):
            os.chmod(path, 0o700)


def save_cache(key: str, data: dict):
    """Write a cache entry atomically (see _write_private_file).

    Serialisation happens first, so an unserialisable payload cannot destroy
    the entry already on disk.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data)
    # If a Windows reader keeps the entry locked past the retries, the
    # previous value is still valid, and the cache is an optimisation, not a
    # correctness requirement.
    with suppress(_ReplaceBlockedError):
        _write_private_file(CACHE_DIR / f"{key}.json", payload)


# ---------------------------------------------------------------------------
# Usage tracking
# ---------------------------------------------------------------------------


def _load_usage() -> dict:
    """Treat missing, unreadable or corrupt usage data as an empty history."""
    try:
        return json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return {}


def _save_usage(data: dict) -> None:
    """Publish counts atomically. Concurrent updates remain last-write-wins."""
    payload = json.dumps(data, indent=2)
    # The command already succeeded. A ranking update must not turn it into
    # a failure that callers might retry.
    with suppress(OSError):
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _write_private_file(USAGE_FILE, payload)


def record_usage(source_hash: str, tool_name: str) -> None:
    """Increment the call count and update last_used for a tool."""
    usage = _load_usage()
    bucket = usage.setdefault(source_hash, {})
    entry = bucket.setdefault(tool_name, {"count": 0, "last_used": ""})
    entry["count"] += 1
    entry["last_used"] = datetime.now(timezone.utc).isoformat()
    _save_usage(usage)


def _source_hash_for(source: str) -> str:
    """Derive a stable hash key from a source URL/command string."""
    return hashlib.sha256(source.encode()).hexdigest()[:16]


def sort_commands(
    commands: list["CommandDef"],
    sort_mode: str,
    source_hash: str,
) -> list["CommandDef"]:
    """Sort commands by the given mode using usage data.

    Modes:
        usage   -- most-called first (default when usage data exists)
        recent  -- most-recently-used first
        alpha   -- alphabetical by name
        default -- original insertion order
    """
    if sort_mode == "default":
        return commands
    if sort_mode == "alpha":
        return sorted(commands, key=lambda c: c.name)

    usage = _load_usage().get(source_hash, {})
    if not usage:
        return commands  # no data, keep insertion order

    def _usage_key(c: "CommandDef") -> str:
        return c.tool_name or c.graphql_field_name or c.name

    if sort_mode == "usage":
        return sorted(
            commands,
            key=lambda c: usage.get(_usage_key(c), {}).get("count", 0),
            reverse=True,
        )
    if sort_mode == "recent":
        return sorted(
            commands,
            key=lambda c: usage.get(_usage_key(c), {}).get("last_used", ""),
            reverse=True,
        )
    return commands


def _resolve_sort_mode(explicit_sort: str | None, source_hash: str) -> str:
    """Determine the effective sort mode.

    If the user passed --sort explicitly, use that. Otherwise, default to
    'usage' when usage data exists for this source, else 'default'.
    """
    if explicit_sort is not None:
        return explicit_sort
    usage = _load_usage().get(source_hash, {})
    return "usage" if usage else "default"


# ---------------------------------------------------------------------------
# OAuth support
# ---------------------------------------------------------------------------

OAUTH_DIR = CACHE_DIR / "oauth"


class FileTokenStorage:
    """File-based token storage for OAuth tokens and client info.

    Persists an absolute ``expires_at`` timestamp alongside ``tokens.json``
    (in ``tokens_meta.json``) so that on a fresh process the SDK can tell an
    access token has expired and trigger a refresh, rather than blindly
    re-sending the stale Bearer and falling through to a full re-auth that
    reuses a possibly-forgotten DCR client_id (issue #50).

    Also persists the authorization-server discovery that issued the tokens
    (in ``discovery.json``). The SDK discovers it only on a 401, yet refreshes
    an expired token before the first request; without it a fresh process
    sends the refresh to ``<mcp-origin>/token``, which is wrong whenever the
    authorization server lives on another origin.

    Everything here is a credential -- refresh tokens may be offline tokens
    with no expiry, and client.json may hold a client_secret -- so the
    directories are 0700 and every file is written with _write_private_file.
    """

    def __init__(
        self, server_url: str, *, client_id: str | None = None,
        client_credentials: bool = False,
    ):
        # The old URL-only directory could contain any client's tokens, even
        # when using dynamic registration. Never adopt it for a new grant.
        client = _source_hash_for(client_id) if client_id else "dcr"
        grant = "client_credentials" if client_credentials else "authorization_code"
        key = f"{_source_hash_for(server_url)}-{client}-{grant}"
        self._dir = OAUTH_DIR / key
        _make_private_dir(OAUTH_DIR)
        _make_private_dir(self._dir)
        if not IS_WINDOWS:
            # Older versions wrote these files with the default umask (0644).
            for path in self._dir.iterdir():
                with suppress(OSError):
                    os.chmod(path, 0o600)
        self._tokens_path = self._dir / "tokens.json"
        self._tokens_meta_path = self._dir / "tokens_meta.json"
        self._client_path = self._dir / "client.json"
        self._discovery_path = self._dir / "discovery.json"
        self._refreshing: OAuthToken | None = None

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken

        if not self._tokens_path.exists():
            return None
        try:
            data = json.loads(self._tokens_path.read_text())
            return OAuthToken(**data)
        except Exception:
            return None

    @contextmanager
    def refreshing(self, current: OAuthToken | None) -> Iterator[None]:
        """Limit carry-forward to the SDK's refresh grant, even on failure."""
        self._refreshing = current
        try:
            yield
        finally:
            self._refreshing = None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        # SDK v1 passes its current_tokens object here without carrying
        # forward an omitted refresh token (RFC 6749 §6, issue #58). Complete
        # it before the atomic replace so memory and disk agree on first write.
        if self._refreshing is not None and not tokens.refresh_token:
            tokens.refresh_token = self._refreshing.refresh_token
        _write_private_file(self._tokens_path, tokens.model_dump_json())
        # Persist an absolute expiry timestamp so we can detect on a
        # later process start that the access token has expired.
        if tokens.expires_in is not None:
            try:
                meta = {"expires_at": time.time() + float(tokens.expires_in)}
                _write_private_file(self._tokens_meta_path, json.dumps(meta))
            except Exception:
                pass
        else:
            # No expiry info; drop any stale meta sidecar.
            try:
                self._tokens_meta_path.unlink()
            except FileNotFoundError:
                pass

    def get_expires_at(self) -> float | None:
        """Return the absolute expiry timestamp persisted alongside tokens.

        Returns None when no sidecar exists (older caches or tokens without
        an ``expires_in`` value).
        """
        if not self._tokens_meta_path.exists():
            return None
        try:
            data = json.loads(self._tokens_meta_path.read_text())
            value = data.get("expires_at")
            return float(value) if value is not None else None
        except Exception:
            return None

    def clear_tokens(self) -> None:
        """Remove persisted tokens, their expiry sidecar and the discovery
        that issued them."""
        for path in (self._tokens_path, self._tokens_meta_path, self._discovery_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def clear_client_info(self) -> None:
        """Remove persisted DCR client info so a fresh registration runs."""
        try:
            self._client_path.unlink()
        except FileNotFoundError:
            pass

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull

        if not self._client_path.exists():
            return None
        try:
            data = json.loads(self._client_path.read_text())
            return OAuthClientInformationFull(**data)
        except Exception:
            return None

    async def set_client_info(self, client_info) -> None:
        self.write_client_info(client_info)

    def write_client_info(self, client_info) -> None:
        """Persist client info synchronously (pre-seeding needs no event loop)."""
        _write_private_file(self._client_path, client_info.model_dump_json())

    def set_discovery(self, context) -> None:
        """Persist the discovered authorization-server state of ``context``.

        Nothing is written when discovery found no authorization-server
        metadata: the SDK's own fallback then applies on the next run too.
        """
        if context.oauth_metadata is None:
            return
        prm = context.protected_resource_metadata
        data = {
            "auth_server_url": context.auth_server_url,
            "oauth_metadata": context.oauth_metadata.model_dump(
                mode="json", exclude_none=True
            ),
            "protected_resource_metadata": (
                prm.model_dump(mode="json", exclude_none=True) if prm else None
            ),
        }
        _write_private_file(self._discovery_path, json.dumps(data))

    def restore_discovery(self, context) -> None:
        """Load persisted discovery into ``context``; a missing or corrupt
        file leaves it untouched, and the next 401 rediscovers."""
        from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata

        if not self._discovery_path.exists():
            return
        try:
            data = json.loads(self._discovery_path.read_text())
            oauth_metadata = OAuthMetadata.model_validate(data["oauth_metadata"])
            prm_data = data.get("protected_resource_metadata")
            prm = (
                ProtectedResourceMetadata.model_validate(prm_data)
                if prm_data
                else None
            )
        except Exception:
            return
        context.oauth_metadata = oauth_metadata
        context.protected_resource_metadata = prm
        context.auth_server_url = data.get("auth_server_url")


class _CallbackHandler(BaseHTTPRequestHandler):
    """HTTP handler that captures the OAuth authorization code callback."""

    auth_code: str | None = None
    state: str | None = None
    iss: str | None = None
    error: str | None = None
    done = threading.Event()

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if "error" in params:
            _CallbackHandler.error = params["error"][0]
        elif "code" in params:
            _CallbackHandler.auth_code = params["code"][0]
            _CallbackHandler.state = params.get("state", [None])[0]
            # RFC 9207: an absent issuer must stay absent -- the SDK only
            # rejects a missing ``iss`` when the server advertised it, and an
            # empty ``iss=`` would instead fail as a mismatch.
            _CallbackHandler.iss = params.get("iss", [None])[0] or None

        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        if _CallbackHandler.error:
            self.wfile.write(
                b"<h1>Authorization failed</h1><p>You can close this tab.</p>"
            )
        else:
            self.wfile.write(
                b"<h1>Authorization successful</h1><p>You can close this tab.</p>"
            )
        _CallbackHandler.done.set()

    def log_message(self, format, *args):
        pass  # Suppress request logging


def _find_free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class OAuthCallbackPortInUseError(RuntimeError):
    """The loopback port of the OAuth redirect_uri is taken when a login starts.

    Raised before the browser opens, since a redirect to that port could never
    reach mcp2cli.
    """


class OAuthLoginRequiredError(RuntimeError):
    """A login is needed, but this invocation may not run one.

    Raised instead of opening a browser and waiting for a callback nobody can
    deliver (an agent, a script, CI). The message names the command to run.
    """

    exit_code = 3


class OAuthLoginNotCompletedError(RuntimeError):
    """``--auth-login`` finished without the server accepting a stored login."""


class _CallbackHTTPServer(HTTPServer):
    """The loopback listener that receives one OAuth redirect.

    Binds on construction and raises OSError when the port is taken. The
    socket is listening on return, so a redirect that arrives before
    ``handle_request`` runs waits in the backlog instead of being refused.
    """

    # HTTPServer's SO_REUSEADDR means different things per platform, so
    # server_bind picks the option itself.
    allow_reuse_address = False

    def __init__(self, host: str, port: int) -> None:
        self.address_family = socket.AF_INET6 if host == "::1" else socket.AF_INET
        super().__init__((host, port), _CallbackHandler)

    def server_bind(self) -> None:
        if IS_WINDOWS:
            # Windows SO_REUSEADDR binds over a live listener: a busy port
            # would go unnoticed and the redirect could reach the other one.
            # SO_EXCLUSIVEADDRUSE fails the bind instead and keeps others off
            # ours; Windows needs no SO_REUSEADDR to rebind over TIME_WAIT.
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # POSIX SO_REUSEADDR still fails over a live listener, but lets the
            # cached port be rebound while the last login's connection is in
            # TIME_WAIT.
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()


def _parse_oauth_callback_input(text: str) -> tuple[str, str, str | None]:
    """Extract ``(code, state, iss)`` from a pasted OAuth callback URL.

    Accepts the full redirect target the browser landed on
    (``http://127.0.0.1:1234/callback?code=...&state=...``) or just its query
    string. PKCE and CSRF verification stay in the MCP SDK -- we only hand it
    the values it asks for. The SDK compares ``state`` against the one it
    generated with ``secrets.compare_digest`` and treats ``None`` as a
    mismatch, so a paste missing ``state`` is rejected here with a readable
    message instead of surfacing as an opaque
    ``State parameter mismatch: None != ...``.

    ``iss`` is optional in the redirect but mandatory to forward: under
    RFC 9207 the SDK validates it whenever the authorization server advertises
    it, and dropping it fails the flow with "Authorization response missing
    iss parameter advertised by the authorization server".
    """
    text = text.strip().strip("'\"")
    if not text:
        raise ValueError("No callback URL provided.")
    params = parse_qs(urlparse(text).query or text)
    if "error" in params:
        detail = params.get("error_description", [""])[0]
        suffix = f" ({detail})" if detail else ""
        raise RuntimeError(f"OAuth error: {params['error'][0]}{suffix}")
    if "code" not in params:
        raise ValueError(
            "That URL has no 'code' parameter. Paste the entire URL from the "
            "browser's address bar, including everything after the '?'."
        )
    if "state" not in params:
        raise ValueError(
            "That URL has no 'state' parameter. Paste the URL unmodified -- "
            "the MCP SDK verifies state to prevent CSRF and rejects a missing one."
        )
    # ``or None``: an empty ``iss=`` is treated as absent, which the SDK
    # accepts unless the server advertised the parameter, rather than as a
    # mismatching issuer.
    return params["code"][0], params["state"][0], params.get("iss", [None])[0] or None


def _prompt_oauth_callback(attempts: int = 3) -> tuple[str, str, str | None]:
    """Read the OAuth callback URL from stdin.

    For hosts with no reachable browser -- a VPS over SSH, a container.
    Blocking, so callers run it off the event loop via ``anyio.to_thread``.
    A malformed paste is re-prompted rather than fatal: the authorization
    code is still live, and losing it would mean restarting the whole flow.
    """
    for remaining in reversed(range(attempts)):
        print("Paste the full callback URL here: ", end="", file=sys.stderr, flush=True)
        line = sys.stdin.readline()
        if not line:
            raise RuntimeError(
                "stdin closed before an OAuth callback URL was pasted; "
                "--oauth-manual-callback needs an interactive terminal."
            )
        try:
            return _parse_oauth_callback_input(line)
        except ValueError as exc:
            if not remaining:
                raise
            print(f"{exc} ({remaining} attempt(s) left)", file=sys.stderr)


def _get_cached_redirect_uri(storage: "FileTokenStorage") -> str | None:
    """Return the cached client's redirect_uri, if any.

    Reads client.json from disk without async. Returns None when
    no cached client exists or the redirect_uri cannot be parsed.

    Used by build_oauth_provider to reuse the registered redirect
    port from a prior DCR run (issue #54).
    """
    if not storage._client_path.exists():
        return None
    try:
        data = json.loads(storage._client_path.read_text())
        uris = data.get("redirect_uris") or []
        if uris:
            return uris[0]
    except Exception:
        pass
    return None


def _restore_token_expiry_from_sidecar(context) -> None:
    """Recompute ``token_expiry_time`` from the persisted ``expires_at`` sidecar.

    The upstream SDK's ``_initialize`` reloads ``current_tokens`` from disk but
    never restores ``token_expiry_time`` — the persisted ``OAuthToken`` only
    carries the relative ``expires_in``. Without this, ``is_token_valid()``
    treats an already-expired access token as valid on a fresh process and
    sends a stale Bearer, wasting a 401 round-trip before re-auth (issues #50
    and #57). Shared by the authorization-code and client-credentials
    providers.
    """
    storage = context.storage
    if isinstance(storage, FileTokenStorage) and context.current_tokens:
        expires_at = storage.get_expires_at()
        if expires_at is not None:
            context.token_expiry_time = expires_at


def build_oauth_provider(
    server_url: str,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    client_name: str = "mcp2cli",
    scope: str | None = None,
    redirect_uri: str | None = None,
    flow: str = "auto",
    manual_callback: bool = False,
    interactive: bool = True,
    login_hint: str | None = None,
) -> "httpx.Auth":
    """Build an OAuth provider for HTTP connections.

    The ``flow`` parameter controls which grant type is used:

    - ``"auto"`` (default): client_id + client_secret → client credentials;
      client_id only → authorization code + PKCE (public client);
      neither → authorization code + PKCE with dynamic client registration.
    - ``"authorization_code"``: always use authorization code + PKCE.
      When a client_secret is also provided the token-endpoint request
      authenticates as a confidential client (``client_secret_post``).
      This is required by servers like Slack that issue confidential OAuth
      clients but only support the authorization-code grant.
    - ``"client_credentials"``: always use client credentials (requires both
      client_id and client_secret).

    redirect_uri controls the full callback URL (scheme, host, port, path).
    When None, the redirect_uri of a cached registration is reused (issue
    #54), else http://127.0.0.1:<random-free-port>/callback.

    Building the provider binds nothing: the loopback listener is bound only
    when an interactive login starts, so concurrent invocations that merely
    use or refresh a token never compete for the callback port.

    manual_callback skips the local callback server entirely and reads the
    redirect URL from stdin instead, for hosts where the browser runs on a
    different machine (issue #71).

    interactive=False forbids a browser login: when one is needed the
    request fails at once with OAuthLoginRequiredError, whose message tells
    the user to run ``login_hint``. Stored tokens are still used and
    refreshed. The client-credentials grant never needs a user.
    """
    use_client_credentials = (
        flow == "client_credentials"
        or (flow == "auto" and bool(client_id and client_secret))
    )
    storage = FileTokenStorage(
        server_url, client_id=client_id, client_credentials=use_client_credentials,
    )

    if use_client_credentials:
        from mcp.client.auth.extensions.client_credentials import (
            ClientCredentialsOAuthProvider,
        )

        class _RobustClientCredentialsProvider(ClientCredentialsOAuthProvider):
            """Client-credentials provider that restores expiry across restarts.

            Issue #57: the upstream ``_initialize`` reloads tokens from disk
            without recomputing ``token_expiry_time``, so an expired access
            token looks valid after a process restart and a stale Bearer is
            sent — triggering a 401 before the provider re-authenticates.
            Restore the expiry from the sidecar so expired tokens are detected
            proactively.
            """

            async def _initialize(self) -> None:
                await super()._initialize()
                _restore_token_expiry_from_sidecar(self.context)

        # v2 renamed the `scopes` argument to `scope`.
        import inspect

        scope_kwarg = (
            "scope"
            if "scope"
            in inspect.signature(ClientCredentialsOAuthProvider.__init__).parameters
            else "scopes"
        )
        return _RobustClientCredentialsProvider(
            server_url=server_url,
            storage=storage,
            client_id=client_id,
            client_secret=client_secret,
            **{scope_kwarg: scope},
        )

    from contextlib import aclosing

    from mcp.client.auth.oauth2 import OAuthClientProvider
    from mcp.client.auth.utils import extract_field_from_www_auth
    from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata
    from pydantic import AnyUrl

    class _RobustOAuthClientProvider(OAuthClientProvider):
        """OAuthClientProvider with cross-process expiry + stale-DCR recovery.

        Fixes for issue #50 — Atlassian "Internal Server Error" on next-day
        OAuth calls. The upstream SDK has two gaps when state is reloaded
        from disk in a new process:

        1. ``_initialize`` reloads ``current_tokens`` from storage but never
           recomputes ``token_expiry_time`` from the bare ``OAuthToken``
           dump (which only carries ``expires_in``). An expired access
           token therefore looks valid, is sent, and only the 401 fallback
           runs — skipping the refresh-token grant entirely.

        2. The 401 fallback re-uses the cached DCR ``client_id`` because
           ``client_info`` was reloaded from disk; if the auth server has
           since forgotten that registration, ``/authorize`` returns an
           opaque 500 page rather than a clean ``invalid_client`` redirect
           and the CLI hangs on the callback.

        We patch both by restoring ``token_expiry_time`` from a sidecar
        we persist in :class:`FileTokenStorage`, and — only when the token
        endpoint *definitively* rejects the client or grant — by wiping the
        cached ``client_info`` from disk and memory so the subsequent re-auth
        performs fresh Dynamic Client Registration.

        Issue #59: the wipe must NOT fire on a transient refresh failure (a
        brief 5xx, clock skew, a momentarily-unhappy token endpoint). Erasing
        ``client.json``/``tokens.json`` on a transient blip forces a full
        interactive ``authorization_code`` consent on the next call, which
        permanently bricks any headless/scheduled run that has no browser. We
        therefore preserve the persisted OAuth state on anything that isn't a
        clean ``invalid_client``/``invalid_grant`` so a later retry can refresh
        again on its own.

        The SDK also forgets the discovered authorization server across
        processes, while it refreshes an expired token before discovery can
        run. We persist the discovery that issued the tokens and restore it
        here, so the refresh reaches the real token endpoint instead of
        ``<mcp-origin>/token``.
        """

        async def _initialize(self) -> None:
            await super()._initialize()
            _restore_token_expiry_from_sidecar(self.context)
            storage = self.context.storage
            if isinstance(storage, FileTokenStorage):
                storage.restore_discovery(self.context)

        async def async_auth_flow(self, request):
            # Both SDK majors register the client inline, before calling the
            # redirect handler. Set the URI when the resource challenges us,
            # before handing that response back to the SDK. A refresh request
            # can also get a 401, but doesn't need a callback.
            nonlocal server
            async with aclosing(super().async_auth_flow(request)) as flow:
                outgoing = await anext(flow)
                try:
                    while True:
                        response = yield outgoing
                        step_up = (
                            response.status_code == 403
                            and extract_field_from_www_auth(response, "error")
                            == "insufficient_scope"
                        )
                        if outgoing is request and (
                            response.status_code == 401 or step_up
                        ):
                            if not interactive:
                                # Only a refresh can still avoid a login, and
                                # a refresh cannot widen the scope.
                                if step_up or not self.context.can_refresh_token():
                                    raise self._login_required()
                            elif not port:
                                self._prepare_redirect()
                        outgoing = await flow.asend(response)
                except StopAsyncIteration:
                    return
                finally:
                    # Discovery or registration can fail before the callback.
                    if server is not None:
                        server.server_close()
                        server = None

        def _login_required(self) -> OAuthLoginRequiredError:
            hint = f" Run: {login_hint}" if login_hint else ""
            return OAuthLoginRequiredError(
                f"login required for {server_url}.{hint}"
            )

        async def _perform_authorization_code_grant(self):
            # Backstop for paths that reach the authorization request after
            # the checks above (a refresh the server rejected): no browser,
            # no listener, no 5-minute wait for a callback.
            if not interactive:
                raise self._login_required()
            return await super()._perform_authorization_code_grant()

        def _prepare_redirect(self) -> None:
            nonlocal port, server
            if manual_callback:
                port = _find_free_port()
            else:
                # Keep the OS-assigned port through registration and consent.
                server = _CallbackHTTPServer(callback_host, 0)
                port = server.server_port
            uris = [AnyUrl(f"http://{callback_host}:{port}/callback")]
            self.context.client_metadata.redirect_uris = uris
            if self.context.client_info is not None:
                self.context.client_info.redirect_uris = uris

        async def _handle_token_response(self, response) -> None:
            await super()._handle_token_response(response)
            # Tokens were just issued, so the discovery in context is the
            # one that issued them; it is what the next process refreshes at.
            storage = self.context.storage
            if isinstance(storage, FileTokenStorage):
                storage.set_discovery(self.context)
                # Save the client with the tokens it was issued to. A second
                # login that found our callback port busy drops client.json
                # (issue #54 recovery); without it these tokens could never
                # be refreshed.
                if self.context.client_info is not None:
                    storage.write_client_info(self.context.client_info)

        @staticmethod
        async def _refresh_failure_is_definitive(response) -> bool:
            """Return True only when a failed refresh means the cached client
            or grant is genuinely dead and must be discarded to recover.

            Distinguishes a definitive ``invalid_client`` / ``invalid_grant``
            rejection (RFC 6749 §5.2) from a transient transport/server error.
            Returns False — i.e. "keep the persisted state" — for a 5xx, a
            malformed body, or any other failure a later retry might survive
            (issue #59).
            """
            status = getattr(response, "status_code", None)
            # Per RFC 6749 §5.2 a 401 from the token endpoint means client
            # authentication failed (invalid_client) even when the body
            # carries no machine-readable error code — definitive.
            if status == 401:
                return True
            # Anything that isn't an OAuth 400/401 error response (notably a
            # 5xx) is transient: keep the cache so the next run can retry.
            if status != 400:
                return False
            try:
                error = json.loads(await response.aread()).get("error")
            except Exception:
                # Unparseable body on a 400 — be conservative and preserve.
                return False
            return error in ("invalid_client", "invalid_grant", "unauthorized_client")

        async def _handle_refresh_response(self, response) -> bool:
            # Each provider owns its storage and the SDK serializes grants.
            with storage.refreshing(self.context.current_tokens):
                ok = await super()._handle_refresh_response(response)
            if not ok:
                # Refresh failed. Only when the token endpoint *definitively*
                # rejects us (invalid_client / invalid_grant) do we wipe the
                # cached DCR client_id + tokens so the subsequent 401 fallback
                # performs a fresh registration instead of
                # /authorize?client_id=<stale> → opaque 500 (issue #54).
                #
                # A transient failure (5xx, blip, clock skew) must NOT erase
                # the cache — doing so would force an interactive consent that
                # no headless/scheduled run can complete (issue #59). Leaving
                # client.json/tokens.json in place lets the next run simply
                # retry the refresh.
                if await self._refresh_failure_is_definitive(response):
                    self.context.client_info = None
                    storage.clear_client_info()
                    storage.clear_tokens()
            return ok

    _LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

    # Whose port is it?  A port mcp2cli chose (cached or random) can be
    # replaced by re-registering; one the caller fixed cannot.
    port_chosen_by_caller = redirect_uri is not None

    if redirect_uri is not None:
        parsed = urlparse(redirect_uri)
        if parsed.scheme != "http":
            print(
                f"Error: --oauth-redirect-uri must use http://, got '{parsed.scheme}://'. "
                "The local callback server is plain HTTP; use http://<host>:<port>/path.",
                file=sys.stderr,
            )
            sys.exit(1)
        if not parsed.port:
            print(
                "Error: --oauth-redirect-uri must include a positive port number "
                "(e.g. http://localhost:3334/oauth/callback).",
                file=sys.stderr,
            )
            sys.exit(1)
        if (parsed.hostname or "") not in _LOOPBACK_HOSTS:
            print(
                f"Error: --oauth-redirect-uri host must be a loopback address "
                f"(localhost, 127.0.0.1, or ::1), got '{parsed.hostname}'.",
                file=sys.stderr,
            )
            sys.exit(1)
        callback_host = parsed.hostname
        port = parsed.port
    else:
        # Issue #54: reuse the registered URI even if another login holds
        # the port. Without one, wait for a challenge before choosing a port.
        cached_uri = _get_cached_redirect_uri(storage)
        cached = urlparse(cached_uri or "")
        if cached_uri is not None and cached.port:
            callback_host = cached.hostname or "127.0.0.1"
            port = cached.port
            redirect_uri = cached_uri
        else:
            port = 0
            callback_host = "127.0.0.1"

    client_metadata = OAuthClientMetadata(
        client_name=client_name,
        redirect_uris=[AnyUrl(redirect_uri)] if redirect_uri is not None else None,
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope=scope,
    )

    if client_id:
        # Pre-seed storage with the caller-supplied client_id so the OAuth
        # provider skips dynamic client registration entirely.  The write is
        # synchronous (plain file I/O) so no async context is needed here.
        #
        # When a client_secret is provided (confidential client, e.g. Slack),
        # include it and use client_secret_post so the token-endpoint request
        # sends the secret in the POST body.
        if client_secret:
            auth_method = "client_secret_post"
        else:
            auth_method = "none"
        pre_client_info = OAuthClientInformationFull(
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint_auth_method=auth_method,
            redirect_uris=client_metadata.redirect_uris,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=scope,
        )
        storage.write_client_info(pre_client_info)

    server: _CallbackHTTPServer | None = None
    if manual_callback:
        # Nothing on this host can receive the redirect (e.g. a VPS reached
        # over SSH), so print the URL for a browser elsewhere and take the
        # redirect back by hand. The loopback redirect_uri is still what gets
        # registered and sent, so the remote browser's final URL carries
        # code+state even though no listener exists on that port. (Issue #71.)
        async def redirect_handler(auth_url: str) -> None:
            print(
                "Open this URL in a browser on any machine and authorize:",
                file=sys.stderr,
            )
            print(f"\n{auth_url}\n", file=sys.stderr)
            print(
                "The page you land on will fail to load -- that is expected, "
                "nothing is listening there. Only its URL matters.",
                file=sys.stderr,
            )

        async def callback_handler():
            code, state, iss = await anyio.to_thread.run_sync(_prompt_oauth_callback)
            return _authorization_code_result(code, state, iss)
    else:
        async def redirect_handler(auth_url: str) -> None:
            nonlocal server
            _CallbackHandler.auth_code = None
            _CallbackHandler.state = None
            _CallbackHandler.iss = None
            _CallbackHandler.error = None
            _CallbackHandler.done = threading.Event()
            try:
                # A fresh registration already reserved its random port.
                listener = server or _CallbackHTTPServer(callback_host, port)
            except OSError as exc:
                if port_chosen_by_caller:
                    # Re-registering would land on the same fixed port, so
                    # the registration (DCR or --oauth-client-id) is kept.
                    hint = "Free it or pass another --oauth-redirect-uri, then retry."
                else:
                    # The registration is pinned to a port something else
                    # holds (issue #54): drop it so the next run registers a
                    # fresh port. tokens.json is left for the next login to
                    # replace.
                    storage.clear_client_info()
                    hint = "Retry; the next run registers a new callback port."
                raise OAuthCallbackPortInUseError(
                    f"OAuth callback port {port} on {callback_host} is in use "
                    f"({exc.strerror}), possibly by another mcp2cli login. {hint}"
                ) from exc
            try:
                print("Opening browser for authorization...", file=sys.stderr)
                print(f"If browser doesn't open, visit: {auth_url}", file=sys.stderr)
                webbrowser.open(auth_url)
            except BaseException:
                listener.server_close()
                server = None
                raise
            server = listener

        async def callback_handler():
            nonlocal server
            if server is None:
                raise RuntimeError("OAuth callback requested before the login started")
            listener, server = server, None
            # Closing a socket another thread is still polling does not free
            # the port on Linux, so the serving thread polls in short slices
            # and is stopped and joined before the listener is closed.
            listener.timeout = 0.2
            stop = threading.Event()

            def serve() -> None:
                while not stop.is_set():
                    listener.handle_request()

            thread = threading.Thread(target=serve, daemon=True)
            try:
                thread.start()
                if not _CallbackHandler.done.wait(timeout=300):
                    raise TimeoutError("OAuth callback timed out after 5 minutes")
            finally:
                stop.set()
                thread.join(timeout=5)
                listener.server_close()
            if _CallbackHandler.error:
                raise RuntimeError(f"OAuth error: {_CallbackHandler.error}")
            if not _CallbackHandler.auth_code:
                raise RuntimeError("No authorization code received")
            return _authorization_code_result(
                _CallbackHandler.auth_code,
                _CallbackHandler.state,
                _CallbackHandler.iss,
            )

    return _RobustOAuthClientProvider(
        server_url=server_url,
        client_metadata=client_metadata,
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )


# ---------------------------------------------------------------------------
# OpenAPI: $ref resolution
# ---------------------------------------------------------------------------


def _json_pointer_unescape(token: str) -> str:
    """Decode RFC 6901 escapes: ``~1`` is ``/`` and ``~0`` is ``~``.

    Order matters -- ``~1`` first, or ``~01`` would wrongly become ``/``.
    """
    return token.replace("~1", "/").replace("~0", "~")


def _json_pointer_tokens(fragment: str) -> list[str]:
    """Split a URI fragment into decoded JSON Pointer reference tokens.

    A ``$ref`` is a URI, so RFC 6901 section 6 percent-encodes the pointer it
    carries in the fragment. Decoding therefore unwinds the two layers in the
    order they were applied: percent-decode the whole fragment first, then
    split on the ``/`` separators it now spells out, then decode the ``~``
    escapes the encoding was applied over. A member name holding a ``/`` is
    ``~1`` (or ``%7E1``), a ``~`` is ``~0``, and a literal ``%`` is ``%25``.
    """
    return [_json_pointer_unescape(t) for t in unquote(fragment).split("/")]


# RFC 6901: an array index is "0", or a digit string with no leading zero.
# ``int()`` is far more generous -- it accepts "-1" (which would silently
# select the *last* element), "+1", "01", " 1 ", "1_0" and Unicode digits --
# so a token is screened before conversion.
_ARRAY_INDEX_RE = re.compile(r"0|[1-9][0-9]*")


def _array_index(token: str, length: int) -> int | None:
    """Index *token* addresses in a list of *length*, or None if it does not."""
    if not length or not _ARRAY_INDEX_RE.fullmatch(token):
        return None
    # Both strings are canonical decimals, so (width, lexicographic) orders
    # them numerically. Comparing them before converting keeps a spec from
    # handing int() an arbitrarily long digit run, where CPython's
    # integer-string conversion limit -- which a host may raise or disable --
    # would decide what happens instead of us.
    largest = str(length - 1)
    if (len(token), token) > (len(largest), largest):
        return None
    return int(token)


def _json_pointer_lookup(root, tokens: list[str]):
    """Walk *root* by decoded pointer tokens. Raises LookupError on a dangle."""
    target = root
    for token in tokens:
        if isinstance(target, dict):
            if token not in target:
                raise LookupError(token)
            target = target[token]
        elif isinstance(target, list):
            index = _array_index(token, len(target))
            if index is None:
                raise LookupError(token)
            target = target[index]
        else:
            raise LookupError(token)
    return target


def resolve_refs(spec: dict) -> dict:
    spec = copy.deepcopy(spec)
    warned: set[str] = set()

    def _resolve(node, root, seen):
        if isinstance(node, dict):
            if isinstance(node.get("$ref"), str):
                ref = node["$ref"]
                if ref in seen:
                    return node
                seen = seen | {ref}
                if ref.startswith("#/"):
                    try:
                        target = _json_pointer_lookup(
                            root, _json_pointer_tokens(ref[2:])
                        )
                    except LookupError:
                        # A dangling reference in a spec we did not write must
                        # not take down the CLI. Leave the node unresolved --
                        # the same shape external refs and cycles already
                        # produce -- and say so once.
                        if ref not in warned:
                            warned.add(ref)
                            print(
                                f"Warning: unresolvable $ref {ref!r} in spec; "
                                "leaving it unresolved.",
                                file=sys.stderr,
                            )
                        return node
                    return _resolve(copy.deepcopy(target), root, seen)
                return node
            return {k: _resolve(v, root, seen) for k, v in node.items()}
        if isinstance(node, list):
            return [_resolve(item, root, seen) for item in node]
        return node

    # Only operations are read after loading. Their responses and callbacks
    # are skipped: inlining them on a densely linked spec (Stripe) grows
    # without bound.
    paths = spec.get("paths") or {}
    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        if "$ref" in item:
            paths[path] = _resolve(item, spec, set())
            continue
        for key, value in item.items():
            if key in _HTTP_METHODS and isinstance(value, dict):
                item[key] = {
                    k: v
                    if k in ("responses", "callbacks")
                    else _resolve(v, spec, set())
                    for k, v in value.items()
                }
            else:
                item[key] = _resolve(value, spec, set())
    return spec


# ---------------------------------------------------------------------------
# OpenAPI: Swagger 2.0
# ---------------------------------------------------------------------------

# collectionFormat -> (style, explode). csv is the Swagger 2.0 default, where
# OpenAPI 3 query arrays default to one parameter per item ("multi").
_SWAGGER2_COLLECTION_FORMATS = {
    "csv": ("form", False),
    "ssv": ("spaceDelimited", False),
    "pipes": ("pipeDelimited", False),
    "multi": ("form", True),
}
_SWAGGER2_PARAM_KEYS = (
    "name", "in", "description", "required", "collectionFormat", "allowEmptyValue",
)


def _swagger2_param_schema(param: dict) -> dict:
    """The schema of a non-body parameter, which Swagger 2.0 writes inline
    (``type``, ``items``, ``enum``, ...) next to ``name`` and ``in``."""
    schema = {k: v for k, v in param.items() if k not in _SWAGGER2_PARAM_KEYS}
    if schema.get("type") == "file":
        schema.update(type="string", format="binary")
    return schema


def _swagger2_array_style(param: dict) -> dict:
    if param.get("type") != "array":
        return {}
    style, explode = _SWAGGER2_COLLECTION_FORMATS.get(
        param.get("collectionFormat"), _SWAGGER2_COLLECTION_FORMATS["csv"]
    )
    return {"style": style, "explode": explode}


def _swagger2_operation(operation: dict, shared_params, global_consumes) -> dict:
    """Rewrite one operation: inline parameter types move under ``schema``,
    and the ``body`` or ``formData`` parameters become the ``requestBody``."""
    out = {k: v for k, v in operation.items() if k not in ("parameters", "consumes")}
    consumes = operation.get("consumes") or global_consumes
    if not isinstance(consumes, list):
        consumes = []
    parameters: list[dict] = []
    form_fields: list[dict] = []
    body = None
    for param in _merge_openapi_parameters(shared_params, operation.get("parameters")):
        location = param.get("in")
        if location == "body":
            body = param
        elif location == "formData":
            form_fields.append(param)
        else:
            converted = {
                k: param[k] for k in ("name", "in", "description", "required") if k in param
            }
            converted["schema"] = _swagger2_param_schema(param)
            if location == "query":
                converted.update(_swagger2_array_style(param))
            parameters.append(converted)
    out["parameters"] = parameters

    multipart, urlencoded = "multipart/form-data", "application/x-www-form-urlencoded"
    if body is not None:
        media_types = [
            t for t in consumes if t not in (multipart, urlencoded)
        ] or ["application/json"]
        schema = body.get("schema") or {}
        out["requestBody"] = {"content": {t: {"schema": schema} for t in media_types}}
    elif form_fields:
        properties = {}
        encoding = {}
        for param in form_fields:
            schema = _swagger2_param_schema(param)
            if param.get("description"):
                schema["description"] = param["description"]
            properties[param["name"]] = schema
            style = _swagger2_array_style(param)
            if style:
                encoding[param["name"]] = style
        schema = {"type": "object", "properties": properties}
        required = [p["name"] for p in form_fields if p.get("required")]
        if required:
            schema["required"] = required
        # A file can only travel as multipart; otherwise urlencoded is the
        # default unless the operation consumes multipart alone.
        has_file = any(p.get("type") == "file" for p in form_fields)
        if has_file or (multipart in consumes and urlencoded not in consumes):
            out["requestBody"] = {"content": {multipart: {"schema": schema}}}
        else:
            out["requestBody"] = {
                "content": {urlencoded: {"schema": schema, "encoding": encoding}}
            }
    return out


def _swagger2_to_openapi3(spec: dict, default_scheme: str = "https") -> dict:
    """Rewrite a Swagger 2.0 document into the OpenAPI 3 shape read here.

    Swagger 2.0 keeps the base URL in ``host``/``basePath``/``schemes``,
    parameter types next to the parameter rather than under ``schema``, and
    the request body as ``in: body`` or ``in: formData`` parameters. Only what
    commands are built from is converted; ``$ref``s are expected to be
    resolved already. Anything that is not Swagger 2.0 is returned as it is,
    so this is safe to apply to a document more than once.
    """
    if not str(spec.get("swagger", "")).startswith("2"):
        return spec
    dropped = ("swagger", "host", "basePath", "schemes", "consumes", "paths")
    out = {k: v for k, v in spec.items() if k not in dropped}
    out["openapi"] = "3.0.3"

    host = spec.get("host")
    base_path = spec.get("basePath") or ""
    if base_path and not base_path.startswith("/"):
        base_path = "/" + base_path
    if host:
        # Without `schemes`, Swagger 2.0 means the scheme the spec was served
        # with, which the caller passes as *default_scheme*.
        schemes = spec.get("schemes") or []
        scheme = next((s for s in ("https", "http") if s in schemes), default_scheme)
        out["servers"] = [{"url": f"{scheme}://{host}{base_path}"}]
    elif base_path:
        # No host means the one that served the spec: leave a relative URL.
        out["servers"] = [{"url": base_path}]

    paths = {}
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            paths[path] = item
            continue
        shared_params = item.get("parameters")
        paths[path] = {
            key: _swagger2_operation(value, shared_params, spec.get("consumes"))
            if key in _HTTP_METHODS and isinstance(value, dict)
            else value
            for key, value in item.items()
            if key != "parameters"
        }
    out["paths"] = paths
    return out


# ---------------------------------------------------------------------------
# OpenAPI: spec loading
# ---------------------------------------------------------------------------


def load_openapi_spec(
    source: str,
    auth_headers: list[tuple[str, str]],
    cache_key: str | None,
    ttl: int,
    refresh: bool,
    oauth_provider: "httpx.Auth | None" = None,
) -> dict:
    is_url = source.startswith("http://") or source.startswith("https://")
    # What a Swagger 2.0 spec without `schemes` means by its own scheme.
    source_scheme = source.split(":", 1)[0] if is_url else "https"

    if is_url:
        key = cache_key or cache_key_for({
            'source': source,
            'auth_headers': auth_headers,
        })
        if not refresh:
            cached = load_cached(key, ttl)
            if cached is not None:
                # A no-op unless the entry was cached before Swagger 2.0
                # documents were converted.
                return _swagger2_to_openapi3(cached, source_scheme)

        headers = dict(auth_headers)
        resp = _http_request(
            "GET", source, timeout=30, oauth_provider=oauth_provider, headers=headers,
        )
        resp.raise_for_status()
        raw = resp.text
    else:
        try:
            raw = Path(source).read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            print(
                f"Error: spec file {source!r} is not valid UTF-8. "
                "Re-save it as UTF-8 and try again.",
                file=sys.stderr,
            )
            sys.exit(1)

    # Parse JSON or YAML
    try:
        spec = json.loads(raw)
    except json.JSONDecodeError:
        import yaml

        spec = yaml.safe_load(raw)

    if not isinstance(spec, dict) or "paths" not in spec:
        print("Error: spec must contain 'paths'", file=sys.stderr)
        sys.exit(1)

    spec = _swagger2_to_openapi3(resolve_refs(spec), source_scheme)

    if is_url:
        save_cache(key, spec)

    return spec


# ---------------------------------------------------------------------------
# OpenAPI: command extraction
# ---------------------------------------------------------------------------


def _merge_openapi_parameters(path_level, operation_level) -> list[dict]:
    """Combine path-item parameters with an operation's own.

    OpenAPI 3.x declares that ``parameters`` on a path item apply to every
    operation under that path. An operation may *override* an inherited
    parameter by redeclaring the same ``name``/``in`` pair, but it cannot
    remove one. Operation-level entries therefore win on collision, and the
    inherited ones are kept otherwise.

    Malformed entries (non-dicts, or missing ``name``) are skipped rather
    than raising: a spec we did not write should not crash the CLI.
    """
    merged: dict[tuple[str, str], dict] = {}
    for group in (path_level, operation_level):
        if not isinstance(group, list):
            continue
        for param in group:
            if not isinstance(param, dict) or "name" not in param:
                continue
            merged[(param["name"], param.get("in", "query"))] = param
    return list(merged.values())
_OPENAPI_METHODS = ("get", "post", "put", "delete", "patch")
_HTTP_METHODS = (*_OPENAPI_METHODS, "head", "options", "trace")


def _openapi_operation_name(path: str, method: str, details: dict) -> str:
    """The natural CLI name for an operation, before collision handling."""
    op_id = details.get("operationId")
    if op_id:
        return to_kebab(op_id)
    slug = path.strip("/").replace("/", "-").replace("{", "").replace("}", "")
    return f"{method}-{slug}" if slug else method


def _openapi_natural_names(spec: dict) -> set[str]:
    """Every operation's natural name, so an alias can never shadow one."""
    names: set[str] = set()
    for path, methods in spec.get("paths", {}).items():
        if not isinstance(methods, dict):
            continue
        for method, details in methods.items():
            if method not in _OPENAPI_METHODS or not isinstance(details, dict):
                continue
            names.add(_openapi_operation_name(path, method, details))
    return names


def _is_json_media_type(media_type: str | None) -> bool:
    """True for application/json, with or without parameters such as
    ``; charset=utf-8``, and for structured-syntax ``+json`` types such as
    ``application/merge-patch+json`` (RFC 7396) or ``application/vnd.api+json``."""
    if not media_type:
        return False
    base = media_type.split(";", 1)[0].strip().lower()
    return base == "application/json" or (
        base.startswith("application/") and base.endswith("+json")
    )


def _unique_openapi_name(
    name: str, method: str, reserved: set[str], used: set[str]
) -> str:
    """Return a free CLI name for an operation.

    The first operation to claim a name keeps it. A later collision is
    disambiguated by the HTTP method, and then by a numeric suffix if that is
    taken too. A generated alias is never allowed to equal another
    operation's natural name, which would make that operation unreachable.
    """
    if name not in used:
        return name
    candidate = f"{name}-{method}"
    if candidate not in reserved and candidate not in used:
        return candidate
    suffix = 2
    while True:
        numbered = f"{candidate}-{suffix}"
        if numbered not in reserved and numbered not in used:
            return numbered
        suffix += 1


def _flatten_all_of(schema):
    """Merge an ``allOf`` composition into a single object schema.

    ``allOf: [{$ref: Base}, {properties: ...}]`` is how generators spell
    inheritance. ``$ref``s are already resolved by the time this runs, so the
    branches' ``properties`` are combined and their ``required`` lists
    unioned; the schema's own keys are applied last. Anything that is not an
    ``allOf`` passes through unchanged.
    """
    if not isinstance(schema, dict) or not isinstance(schema.get("allOf"), list):
        return schema
    merged: dict = {}
    properties: dict = {}
    required: list = []
    branches = [_flatten_all_of(b) for b in schema["allOf"] if isinstance(b, dict)]
    own = {k: v for k, v in schema.items() if k != "allOf"}
    for part in (*branches, own):
        for key, value in part.items():
            if key == "properties" and isinstance(value, dict):
                properties.update(value)
            elif key == "required" and isinstance(value, list):
                required.extend(r for r in value if r not in required)
            else:
                merged[key] = value
    if properties:
        merged["properties"] = properties
        merged.setdefault("type", "object")
    if required:
        merged["required"] = required
    return merged


def extract_openapi_commands(spec: dict) -> list[CommandDef]:
    commands: list[CommandDef] = []
    natural_names = _openapi_natural_names(spec)
    used_names: set[str] = set()

    for path, methods in spec.get("paths", {}).items():
        if not isinstance(methods, dict):
            continue
        # Applies to every operation under this path (OpenAPI 3.x).
        shared_params = methods.get("parameters")
        for method, details in methods.items():
            if method not in _OPENAPI_METHODS:
                continue
            if not isinstance(details, dict):
                continue

            name = _unique_openapi_name(
                _openapi_operation_name(path, method, details),
                method,
                natural_names,
                used_names,
            )
            used_names.add(name)

            desc = (
                details.get("summary")
                or details.get("description")
                or f"{method.upper()} {path}"
            )
            params: list[ParamDef] = []

            # Parameters (path, query, header) -- inherited from the
            # path item, then overridden by the operation's own.
            for param in _merge_openapi_parameters(
                shared_params, details.get("parameters")
            ):
                schema = _collapse_nullable(param.get("schema", {}))
                py_type, suffix = schema_type_to_python(schema)
                p = ParamDef(
                    name=to_kebab(param["name"]),
                    original_name=param["name"],
                    python_type=py_type,
                    required=param.get("required", False),
                    description=(param.get("description") or param["name"]) + suffix,
                    choices=schema.get("enum"),
                    location=param.get("in", "query"),
                    schema=schema,
                    style=param.get("style"),
                    # form (the default style for query and cookie) explodes
                    # by default; simple (path and header) does not.
                    explode=param.get(
                        "explode",
                        param.get("in", "query") in ("query", "cookie")
                        and param.get("style", "form") == "form",
                    ),
                )
                params.append(p)

            # Request body — negotiate content type
            rb_content = details.get("requestBody", {}).get("content", {})
            # Flatten allOf before choosing, so an allOf-wrapped multipart
            # schema still shows its (possibly binary) fields.
            multipart_schema = _flatten_all_of(
                rb_content.get("multipart/form-data", {}).get("schema", {})
            )
            json_schema = _flatten_all_of(
                rb_content.get("application/json", {}).get("schema", {})
            )
            form_media = rb_content.get("application/x-www-form-urlencoded", {})
            form_schema = _flatten_all_of(form_media.get("schema", {}))

            mp_props = multipart_schema.get("properties", {})
            # Only the exact "application/json" key matched above; fall back to
            # the first other JSON media type the operation declares.
            json_media_type = "application/json" if json_schema else next(
                (t for t in rb_content if _is_json_media_type(t)), None
            )
            if not json_schema and json_media_type:
                json_schema = _flatten_all_of(
                rb_content[json_media_type].get("schema", {})
            )
            has_binary = any(
                isinstance(p, dict) and _flatten_all_of(p).get("format") == "binary"
                for p in mp_props.values()
            )

            if has_binary:
                rb_schema = multipart_schema
                cmd_content_type = "multipart/form-data"
            elif json_schema:
                rb_schema = json_schema
                # None means plain application/json; keep any other JSON type
                # so the request declares what the operation asked for.
                cmd_content_type = (
                    None if json_media_type == "application/json" else json_media_type
                )
            elif mp_props:
                rb_schema = multipart_schema
                cmd_content_type = "multipart/form-data"
            elif form_schema:
                rb_schema = form_schema
                cmd_content_type = "application/x-www-form-urlencoded"
            else:
                rb_schema = {}
                cmd_content_type = None

            required_fields = set(rb_schema.get("required", []))
            properties = rb_schema.get("properties", {})
            # Any declared body can be sent whole with --stdin/--req-json, even
            # one (oneOf, a top-level array) that yields no per-field flags.
            # A GET body is never sent, so it gets no whole-body input.
            has_body = bool(properties) or (bool(rb_schema) and method != "get")
            form_encoding = form_media.get("encoding", {})

            for prop_name, prop_schema in properties.items():
                prop_schema = _collapse_nullable(_flatten_all_of(prop_schema))
                is_binary = (
                    cmd_content_type == "multipart/form-data"
                    and prop_schema.get("format") == "binary"
                )
                if is_binary:
                    loc, py_type, suffix = "file", str, " (file path)"
                else:
                    py_type, suffix = schema_type_to_python(prop_schema)
                    loc = "body"
                p = ParamDef(
                    name=to_kebab(prop_name),
                    original_name=prop_name,
                    python_type=py_type,
                    required=prop_name in required_fields,
                    description=(prop_schema.get("description") or prop_name) + suffix,
                    choices=prop_schema.get("enum"),
                    location=loc,
                    schema=prop_schema,
                )
                if cmd_content_type == "application/x-www-form-urlencoded":
                    enc = form_encoding.get(prop_name, {})
                    p.style = enc.get("style", "form")
                    p.explode = enc.get("explode", p.style == "form")
                params.append(p)

            commands.append(
                CommandDef(
                    name=name,
                    description=desc,
                    params=params,
                    has_body=has_body,
                    method=method,
                    path=path,
                    content_type=cmd_content_type,
                )
            )

    return commands


# ---------------------------------------------------------------------------
# MCP: raw tool definitions
# ---------------------------------------------------------------------------


def tool_definition(tool) -> dict:
    """Serialize one tool exactly as the server declared it.

    ``--schema`` exists to show the wire contract, so the definition keeps the
    server's own spelling -- ``inputSchema``/``outputSchema`` keys and property
    names such as ``fooBar`` are never re-cased. Top-level fields the SDK fills
    in as ``None`` are dropped; nested values are left untouched, because a
    schema's ``"default": null`` is part of the contract.
    """
    if isinstance(tool, dict):
        return tool
    # model_dump directly, not _mcp_dump: that renames ``_meta`` to ``meta``
    # for mcp2cli's result envelope, and here the wire spelling is the point.
    data = tool.model_dump(mode="json", by_alias=True)
    return {k: v for k, v in data.items() if v is not None}


def find_tool_definition(tools: list[dict], query: str) -> dict | None:
    """Locate a tool by wire name, falling back to its kebab-case CLI alias.

    ``--list`` shows the kebab name while ``--schema`` is documented with the
    wire name, so accepting both keeps a name copied from either place working.
    """
    for tool in tools:
        if tool.get("name") == query:
            return tool
    lowered = query.lower()
    for tool in tools:
        if to_kebab(tool.get("name", "")).lower() == lowered:
            return tool
    return None


def print_tool_schema(tools: list[dict], query: str, pretty: bool = False) -> None:
    """Print one tool's raw definition, or exit 1 when the name is unknown."""
    tool = find_tool_definition(tools, query)
    if tool is None:
        print(
            f"Error: no tool named {query!r}. Use --list to see available tools.",
            file=sys.stderr,
        )
        sys.exit(1)
    _emit_json(tool_definition(tool), pretty)


# ---------------------------------------------------------------------------
# MCP: command extraction
# ---------------------------------------------------------------------------


def _inline_schema_refs(schema: dict) -> dict:
    """Inline the local ``#/...`` $refs of one tool's inputSchema.

    Pydantic-based servers (FastMCP, the official Python SDK) put every enum
    and nested model in ``$defs`` and point at it with ``$ref``. Keywords
    beside a ``$ref`` override the definition's, except ``properties`` and
    ``required``, which are merged so the field keeps the definition's
    members. A cycle is cut with the ``$ref`` left in place, as is a dangling
    reference.

    ``$defs`` and ``definitions`` are not walked themselves, and each
    definition is resolved once and then shared, so definitions that
    reference each other many times do not blow up the result.
    """
    resolved_refs: dict[str, dict] = {}

    def resolve(ref, seen):
        if ref in resolved_refs:
            return resolved_refs[ref]
        if ref in seen:
            return None
        try:
            target = _json_pointer_lookup(schema, _json_pointer_tokens(ref[2:]))
        except LookupError:
            return None
        if not isinstance(target, dict):
            return None
        resolved_refs[ref] = walk(target, seen | {ref})
        return resolved_refs[ref]

    def walk(node, seen):
        if isinstance(node, list):
            return [walk(item, seen) for item in node]
        if not isinstance(node, dict):
            return node
        out = {
            k: v if k in ("$defs", "definitions") else walk(v, seen)
            for k, v in node.items()
            if k != "$ref"
        }
        ref = node.get("$ref")
        if ref is None:
            return out
        if not (isinstance(ref, str) and ref.startswith("#/")):
            return {**out, "$ref": ref}
        resolved = resolve(ref, seen)
        if resolved is None:
            return {**out, "$ref": ref}
        if not out:
            return resolved
        merged = {**resolved, **out}
        if isinstance(resolved.get("properties"), dict) and isinstance(
            out.get("properties"), dict
        ):
            merged["properties"] = {**resolved["properties"], **out["properties"]}
        if isinstance(resolved.get("required"), list) and isinstance(
            out.get("required"), list
        ):
            merged["required"] = list(dict.fromkeys(resolved["required"] + out["required"]))
        return merged

    return walk(schema, frozenset())


def extract_mcp_commands(tools: list[dict]) -> list[CommandDef]:
    commands: list[CommandDef] = []
    base_names = [to_kebab(tool.get("name", "unknown")) for tool in tools]
    reserved_names = set(base_names)
    cli_names = [""] * len(tools)
    used_names: set[str] = set()
    groups: dict[str, list[int]] = {}
    for index, base_name in enumerate(base_names):
        groups.setdefault(base_name, []).append(index)

    # Assign aliases from the complete tool-name set so a generated suffix can
    # never shadow another tool's natural name. Sorting each collision group by
    # wire name keeps aliases stable when a server reorders tools/list.
    for base_name in sorted(groups):
        indices = sorted(
            groups[base_name],
            key=lambda index: (tools[index].get("name", "unknown"), index),
        )
        for rank, index in enumerate(indices):
            name = base_name
            if rank:
                suffix = 2
                name = f"{base_name}-{suffix}"
                while name in reserved_names or name in used_names:
                    suffix += 1
                    name = f"{base_name}-{suffix}"
            cli_names[index] = name
            used_names.add(name)

    for tool, name in zip(tools, cli_names):
        desc = tool.get("description", "")
        schema = _inline_schema_refs(tool.get("inputSchema") or {})
        required_fields = set(schema.get("required", []))
        params: list[ParamDef] = []

        for prop_name, prop_schema in schema.get("properties", {}).items():
            prop_schema = _collapse_nullable(prop_schema)
            py_type, suffix = schema_type_to_python(prop_schema)
            params.append(
                ParamDef(
                    name=to_kebab(prop_name),
                    original_name=prop_name,
                    python_type=py_type,
                    required=prop_name in required_fields,
                    description=(prop_schema.get("description") or prop_name) + suffix,
                    choices=prop_schema.get("enum"),
                    location="tool_input",
                    schema=prop_schema,
                )
            )

        commands.append(
            CommandDef(
                name=name,
                description=desc,
                params=params,
                has_body=bool(params),
                tool_name=tool.get("name"),
            )
        )
    return commands


# ---------------------------------------------------------------------------
# GraphQL support
# ---------------------------------------------------------------------------

GRAPHQL_INTROSPECTION_QUERY = """
query IntrospectionQuery {
  __schema {
    queryType { name }
    mutationType { name }
    types {
      kind
      name
      fields(includeDeprecated: false) {
        name
        description
        args {
          name
          description
          type {
            ...TypeRef
          }
          defaultValue
        }
        type {
          ...TypeRef
        }
      }
      inputFields {
        name
        description
        type {
          ...TypeRef
        }
        defaultValue
      }
      enumValues(includeDeprecated: false) {
        name
        description
      }
    }
  }
}

fragment TypeRef on __Type {
  kind
  name
  ofType {
    kind
    name
    ofType {
      kind
      name
      ofType {
        kind
        name
        ofType {
          kind
          name
        }
      }
    }
  }
}
"""


def _unwrap_type(type_ref: dict) -> tuple[dict, bool, bool]:
    """Unwrap NON_NULL/LIST wrappers to find the underlying named type.

    Returns (named_type_dict, is_non_null, is_list).
    """
    is_non_null = False
    is_list = False
    t = type_ref
    while t:
        kind = t.get("kind")
        if kind == "NON_NULL":
            is_non_null = True
            t = t.get("ofType", {})
        elif kind == "LIST":
            is_list = True
            t = t.get("ofType", {})
        else:
            return t, is_non_null, is_list
    return type_ref, is_non_null, is_list


def _graphql_type_string(type_ref: dict) -> str:
    """Reconstruct GraphQL type notation from introspection type ref.

    E.g. ``"[String!]!"`` or ``"ID!"`` or ``"Int"``.
    """
    kind = type_ref.get("kind")
    if kind == "NON_NULL":
        inner = _graphql_type_string(type_ref.get("ofType", {}))
        return f"{inner}!"
    if kind == "LIST":
        inner = _graphql_type_string(type_ref.get("ofType", {}))
        return f"[{inner}]"
    return type_ref.get("name", "String")


def graphql_type_to_python(
    type_ref: dict, types_by_name: dict
) -> tuple[type | None, bool, list | None]:
    """Map a GraphQL introspection type to (python_type, required, choices).

    - Scalars → str/int/float/None(bool)
    - Enums → str with choices
    - Input objects → str (JSON)
    - Lists → str (JSON array or comma-delimited)
    """
    named, is_non_null, is_list = _unwrap_type(type_ref)
    type_name = named.get("name", "")
    type_kind = named.get("kind", "")

    if is_list:
        return str, is_non_null, None

    if type_kind == "ENUM":
        enum_type = types_by_name.get(type_name, {})
        choices = [ev["name"] for ev in enum_type.get("enumValues", [])]
        return str, is_non_null, choices or None

    if type_kind == "INPUT_OBJECT":
        return str, is_non_null, None

    # Scalars
    scalar_map = {
        "String": str,
        "ID": str,
        "Int": int,
        "Float": float,
        "Boolean": None,  # boolean flag
    }
    py_type = scalar_map.get(type_name, str)
    return py_type, is_non_null, None


def _needs_arguments(field: dict) -> bool:
    """True when a field has an argument that must be given: a non-null type
    with no default value."""
    return any(
        (arg.get("type") or {}).get("kind") == "NON_NULL"
        and arg.get("defaultValue") is None
        for arg in field.get("args") or []
    )


def _build_selection_set(
    type_ref: dict, types_by_name: dict, depth: int = 2, seen: set | None = None
) -> str:
    """Auto-generate a GraphQL selection set from a return type.

    Depth 2 = scalar fields + one level of nested object scalar fields.
    Fields that need arguments are left out: the selection passes none, and
    the server rejects the whole document over one such field.
    """
    if seen is None:
        seen = set()

    named, _, is_list = _unwrap_type(type_ref)
    type_name = named.get("name", "")
    type_kind = named.get("kind", "")

    # Scalar / enum — no selection needed
    if type_kind in ("SCALAR", "ENUM"):
        return ""

    if type_name in seen or depth <= 0:
        return ""

    type_def = types_by_name.get(type_name, {})
    fields = type_def.get("fields", [])
    if not fields:
        return ""

    seen = seen | {type_name}
    parts = []
    for f in fields:
        if _needs_arguments(f):
            continue
        f_named, _, _ = _unwrap_type(f["type"])
        f_kind = f_named.get("kind", "")
        if f_kind in ("SCALAR", "ENUM"):
            parts.append(f["name"])
        elif f_kind == "OBJECT" and depth > 1:
            nested = _build_selection_set(f["type"], types_by_name, depth - 1, seen)
            if nested:
                parts.append(f"{f['name']} {nested}")
    if not parts:
        return ""
    return "{ " + " ".join(parts) + " }"


def load_graphql_schema(
    url: str,
    auth_headers: list[tuple[str, str]],
    cache_key: str | None,
    ttl: int,
    refresh: bool,
    oauth_provider: "httpx.Auth | None" = None,
) -> dict:
    """POST introspection query to a GraphQL endpoint, with caching."""
    key = cache_key or cache_key_for({
        'source': f"graphql:{url}",
        'auth_headers': auth_headers,
    })
    if not refresh:
        cached = load_cached(key, ttl)
        if cached is not None:
            return cached

    headers = dict(auth_headers)
    headers.setdefault("Content-Type", "application/json")
    resp = _http_request(
        "POST", url, timeout=30, oauth_provider=oauth_provider,
        headers=headers, json={"query": GRAPHQL_INTROSPECTION_QUERY},
    )
    resp.raise_for_status()
    result = resp.json()

    if "errors" in result and not result.get("data"):
        msgs = "; ".join(e.get("message", "") for e in result["errors"])
        print(f"Error: GraphQL introspection failed: {msgs}", file=sys.stderr)
        sys.exit(1)

    schema = result.get("data", {}).get("__schema", {})
    if not schema:
        print("Error: introspection returned no schema", file=sys.stderr)
        sys.exit(1)

    save_cache(key, schema)
    return schema


def _detect_field_collisions(
    query_fields: list[dict], mutation_fields: list[dict]
) -> set[str]:
    """Return field names that appear in both query and mutation types."""
    all_names: set[str] = set()
    collisions: set[str] = set()
    for f in query_fields + mutation_fields:
        n = f["name"]
        if n in all_names:
            collisions.add(n)
        all_names.add(n)
    return collisions


def _build_graphql_param(arg: dict, types_by_name: dict) -> ParamDef:
    """Convert a single GraphQL field argument into a ParamDef."""
    py_type, required, choices = graphql_type_to_python(arg["type"], types_by_name)
    gql_type_str = _graphql_type_string(arg["type"])
    named_t, _, is_list = _unwrap_type(arg["type"])

    # Build schema for coerce_value
    param_schema: dict = {"graphql_type": gql_type_str}
    if is_list:
        param_schema["type"] = "array"
        inner_named, _, _ = _unwrap_type(named_t)
        item_type_name = inner_named.get("name", "String")
        item_map = {
            "Int": "integer", "Float": "number", "String": "string",
            "ID": "string", "Boolean": "boolean",
        }
        param_schema["items"] = {"type": item_map.get(item_type_name, "string")}
    elif named_t.get("kind") == "INPUT_OBJECT":
        param_schema["type"] = "object"
    elif named_t.get("kind") == "ENUM" or named_t.get("name") in ("String", "ID"):
        param_schema["type"] = "string"

    arg_desc = arg.get("description") or arg["name"]
    if is_list:
        arg_desc += " (JSON array)"
    elif named_t.get("kind") == "INPUT_OBJECT":
        arg_desc += " (JSON object)"

    return ParamDef(
        name=to_kebab(arg["name"]),
        original_name=arg["name"],
        python_type=py_type,
        required=required,
        description=arg_desc,
        choices=choices,
        location="graphql_arg",
        schema=param_schema,
    )


def _unique_graphql_name(
    name: str, op_type: str, reserved: set[str], used: set[str]
) -> str:
    """Return a free CLI name for a GraphQL field.

    The first field to claim a name keeps it. A later collision is
    disambiguated by the operation type, then by a numeric suffix if that is
    taken too. A generated alias is never allowed to equal another field's
    own name, which would make that field unreachable.
    """
    if name not in used:
        return name
    candidate = f"{op_type}-{name}"
    if candidate not in reserved and candidate not in used:
        return candidate
    suffix = 2
    while True:
        numbered = f"{candidate}-{suffix}"
        if numbered not in reserved and numbered not in used:
            return numbered
        suffix += 1


def extract_graphql_commands(schema: dict) -> list[CommandDef]:
    """Convert introspection schema into CommandDef list."""
    types_by_name = {t["name"]: t for t in schema.get("types", []) if t.get("name")}

    query_type_name = (schema.get("queryType") or {}).get("name")
    mutation_type_name = (schema.get("mutationType") or {}).get("name")

    commands: list[CommandDef] = []

    query_fields = types_by_name.get(query_type_name, {}).get("fields", []) if query_type_name else []
    mutation_fields = types_by_name.get(mutation_type_name, {}).get("fields", []) if mutation_type_name else []
    collisions = _detect_field_collisions(query_fields, mutation_fields)

    # Pass 1: every field's natural CLI name. A field whose *wire* name exists
    # under both Query and Mutation is prefixed with its operation type on both
    # sides, which is the pre-existing symmetric naming and is kept as-is.
    entries: list[tuple[str, str, dict]] = []
    for op_type, fields in (("query", query_fields), ("mutation", mutation_fields)):
        for field_def in fields:
            field_name = field_def["name"]
            if field_name.startswith("__"):
                continue
            base = to_kebab(field_name)
            if field_name in collisions:
                base = f"{op_type}-{base}"
            entries.append((base, op_type, field_def))

    # Pass 2: allocate against the complete set of natural names, so a
    # generated alias can never shadow a field that owns that name.
    reserved = {base for base, _, _ in entries}
    used: set[str] = set()

    for base, op_type, field_def in entries:
        field_name = field_def["name"]
        cli_name = _unique_graphql_name(base, op_type, reserved, used)
        used.add(cli_name)

        desc = field_def.get("description") or f"{op_type} {field_name}"
        params = [
            _build_graphql_param(arg, types_by_name)
            for arg in field_def.get("args", [])
        ]

        commands.append(
            CommandDef(
                name=cli_name,
                description=desc,
                params=params,
                has_body=bool(params),
                graphql_operation_type=op_type,
                graphql_field_name=field_name,
                graphql_return_type=field_def.get("type"),
            )
        )

    return commands


def _truncate_description(description: str, max_len: int) -> str:
    """Truncate at a word boundary and append '...'."""
    if len(description) <= max_len:
        return description
    return description[:max_len].rsplit(" ", 1)[0].rstrip() + "..."


def _wrap_description(description: str, indent: int, total_width: int = 110) -> str:
    """Wrap long descriptions; indent continuation lines to align with description column."""
    import textwrap
    return textwrap.fill(
        description,
        width=total_width,
        subsequent_indent=" " * indent,
        break_long_words=False,
        break_on_hyphens=False,
    )


def list_graphql_commands(
    commands: list[CommandDef],
    verbose: bool = False,
    compact: bool = False,
    source_hash: str = "",
    sort_mode: str | None = None,
    top: int | None = None,
    json_output: bool = False,
    pretty: bool = False,
):
    """Group commands by operation type and print."""
    commands = _apply_list_options(commands, source_hash, sort_mode, top)

    if json_output:
        print_commands_json(commands, compact=compact, pretty=pretty)
        return

    if compact:
        print(" ".join(cmd.name for cmd in commands))
        return

    groups: dict[str, list[CommandDef]] = {}
    for cmd in commands:
        key = cmd.graphql_operation_type or "other"
        groups.setdefault(key, []).append(cmd)

    for group in ["query", "mutation"]:
        cmds = groups.get(group, [])
        if not cmds:
            continue
        label = "queries" if group == "query" else "mutations"
        print(f"\n{label}:")
        for cmd in cmds:
            if cmd.description:
                if verbose:
                    wrapped = _wrap_description(cmd.description, indent=42, total_width=100)
                    desc = f"  {wrapped}"
                else:
                    desc = f"  {_truncate_description(cmd.description, 60)}"
            else:
                desc = ""
            print(f"  {cmd.name:<40}{desc}")


def _build_graphql_document(
    cmd: CommandDef,
    args: argparse.Namespace,
    schema: dict,
    fields_override: str | None = None,
) -> tuple[str, dict, str]:
    """Build a GraphQL document string and variables dict from parsed args.

    Returns (document, variables, field_name).
    """
    types_by_name = {t["name"]: t for t in schema.get("types", []) if t.get("name")}

    # Build variables dict from args
    variables = resolve_json_input(args, cmd, "GraphQL variables")
    if variables is None:
        variables = {}
        for p in cmd.params:
            val = getattr(args, _param_dest(p), None)
            if val is not None:
                variables[p.original_name] = coerce_value(val, p.schema)

    # Build variable declarations for the document
    var_decls = []
    for p in cmd.params:
        if p.original_name in variables:
            gql_type = p.schema.get("graphql_type", "String")
            var_decls.append(f"${p.original_name}: {gql_type}")

    # Build selection set
    if fields_override:
        selection = f"{{ {fields_override} }}"
    elif cmd.graphql_return_type:
        selection = _build_selection_set(cmd.graphql_return_type, types_by_name)
        named, _, _ = _unwrap_type(cmd.graphql_return_type)
        if not selection and named.get("kind") in ("OBJECT", "INTERFACE", "UNION"):
            # A composite field must select something. Unions have no fields
            # of their own, and an object whose fields are all nested objects
            # can come out empty too; __typename is valid on every one of them.
            selection = "{ __typename }"
    else:
        selection = ""

    # Build argument list for the field
    field_args = []
    for p in cmd.params:
        if p.original_name in variables:
            field_args.append(f"{p.original_name}: ${p.original_name}")

    field_name = cmd.graphql_field_name or cmd.name
    args_str = f"({', '.join(field_args)})" if field_args else ""
    op_type = cmd.graphql_operation_type or "query"
    var_decls_str = f"({', '.join(var_decls)})" if var_decls else ""

    document = f"{op_type}{var_decls_str} {{ {field_name}{args_str} {selection} }}"
    return document, variables, field_name


def execute_graphql(
    args: argparse.Namespace,
    cmd: CommandDef,
    url: str,
    schema: dict,
    auth_headers: list[tuple[str, str]],
    pretty: bool,
    raw: bool,
    toon: bool = False,
    fields_override: str | None = None,
    oauth_provider: "httpx.Auth | None" = None,
    head: int | None = None,
    json_output: bool = False,
):
    """Build and execute a GraphQL query/mutation."""
    document, variables, field_name = _build_graphql_document(
        cmd, args, schema, fields_override
    )

    headers = _build_http_headers(auth_headers)

    resp = _http_request(
        "POST", url, timeout=60, oauth_provider=oauth_provider,
        headers=headers, json={"query": document, "variables": variables or None},
    )
    _handle_http_error(resp)

    result = resp.json()
    if result.get("errors"):
        data = result.get("data")
        # The document selects a single root field, so errors alongside a null
        # value for it (the shape a resolver error produces) mean the call
        # failed, even though "data" itself is a non-empty object.
        if not isinstance(data, dict) or data.get(field_name) is None:
            msgs = "; ".join(e.get("message", "") for e in result["errors"])
            print(f"GraphQL error: {msgs}", file=sys.stderr)
            sys.exit(1)
        # Partial errors — include them in output
        output_result(result, pretty=pretty, raw=raw, toon=toon, head=head, json_output=json_output)
        return

    data = result.get("data") or {}
    # Extract the specific field's data
    field_data = data.get(field_name, data)
    output_result(field_data, pretty=pretty, raw=raw, toon=toon, head=head, json_output=json_output)


def handle_graphql(
    url: str,
    auth_headers: list[tuple[str, str]],
    remaining: list[str],
    list_mode: bool,
    pretty: bool,
    raw: bool,
    cache_key: str | None,
    ttl: int,
    refresh: bool,
    toon: bool = False,
    fields_override: str | None = None,
    oauth_provider: "httpx.Auth | None" = None,
    head: int | None = None,
    verbose: bool = False,
    sort_mode: str | None = None,
    top: int | None = None,
    compact: bool = False,
    json_output: bool = False,
):
    """Top-level handler for --graphql mode."""
    src_hash = _source_hash_for(url)
    schema = load_graphql_schema(url, auth_headers, cache_key, ttl, refresh, oauth_provider=oauth_provider)
    commands = extract_graphql_commands(schema)

    list_kwargs = dict(
        verbose=verbose, compact=compact,
        source_hash=src_hash, sort_mode=sort_mode, top=top,
        json_output=json_output, pretty=pretty,
    )

    if list_mode:
        list_graphql_commands(commands, **list_kwargs)
        return

    if not remaining:
        if not compact and not json_output:
            print("Available operations:")
        list_graphql_commands(commands, **list_kwargs)
        if not compact and not json_output:
            print("\nUse --list for the same output, or provide a subcommand.")
        return

    pre_for_gql = argparse.ArgumentParser(add_help=False)
    parser = build_argparse(commands, pre_for_gql)
    args = parser.parse_args(remaining)

    if not hasattr(args, "_cmd"):
        parser.print_help()
        sys.exit(1)

    cmd: CommandDef = args._cmd
    execute_graphql(
        args, cmd, url, schema, auth_headers, pretty, raw, toon=toon,
        fields_override=fields_override, oauth_provider=oauth_provider,
        head=head, json_output=json_output,
    )

    # Record usage after successful execution
    record_usage(src_hash, cmd.graphql_field_name or cmd.name)


# ---------------------------------------------------------------------------
# Command filtering (bake mode)
# ---------------------------------------------------------------------------


def filter_commands(
    commands: list[CommandDef],
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    methods: list[str] | None = None,
) -> list[CommandDef]:
    """Filter commands by HTTP method, include whitelist, and exclude blacklist.

    Order: methods filter -> include whitelist -> exclude blacklist.
    MCP commands (method is None) pass the methods filter unchanged.
    """
    result = commands
    if methods:
        upper = [m.upper() for m in methods]
        result = [c for c in result if c.method is None or c.method.upper() in upper]
    if include:
        result = [
            c for c in result
            if any(fnmatch.fnmatch(c.name, pat) for pat in include)
        ]
    if exclude:
        result = [
            c for c in result
            if not any(fnmatch.fnmatch(c.name, pat) for pat in exclude)
        ]
    return result


# ---------------------------------------------------------------------------
# Baked config CRUD
# ---------------------------------------------------------------------------


def _load_baked_all() -> dict:
    """Load all baked configs from disk."""
    if not BAKED_FILE.exists():
        return {}
    try:
        return json.loads(BAKED_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _load_baked(name: str) -> dict | None:
    """Load a single baked config by name."""
    return _load_baked_all().get(name)


def _save_baked_all(data: dict) -> None:
    """Save all baked configs to disk."""
    BAKED_FILE.parent.mkdir(parents=True, exist_ok=True)
    BAKED_FILE.write_text(json.dumps(data, indent=2) + "\n")


def _baked_to_argv(config: dict) -> list[str]:
    """Reconstruct CLI argv from a baked config."""
    argv: list[str] = []
    st = config.get("source_type", "spec")
    source = config["source"]
    if st == "spec":
        argv += ["--spec", source]
    elif st == "mcp":
        argv += ["--mcp", source]
    elif st == "mcp_stdio":
        argv += ["--mcp-stdio", source]

    if config.get("base_url"):
        argv += ["--base-url", config["base_url"]]
    for name, value in config.get("auth_headers", []):
        argv += ["--auth-header", f"{name}:{value}"]
    for k, v in config.get("env_vars", {}).items():
        argv += ["--env", f"{k}={v}"]
    if config.get("cache_ttl") is not None:
        argv += ["--cache-ttl", str(config["cache_ttl"])]
    transport = config.get("transport", "auto")
    if transport != "auto":
        argv += ["--transport", transport]
    if config.get("oauth"):
        argv.append("--oauth")
    if config.get("oauth_client_id"):
        argv += ["--oauth-client-id", config["oauth_client_id"]]
    if config.get("oauth_client_secret"):
        argv += ["--oauth-client-secret", config["oauth_client_secret"]]
    if config.get("oauth_client_name") and config["oauth_client_name"] != "mcp2cli":
        argv += ["--oauth-client-name", config["oauth_client_name"]]
    if config.get("oauth_scope"):
        argv += ["--oauth-scope", config["oauth_scope"]]
    if config.get("oauth_redirect_uri"):
        argv += ["--oauth-redirect-uri", config["oauth_redirect_uri"]]
    if config.get("oauth_flow") and config["oauth_flow"] != "auto":
        argv += ["--oauth-flow", config["oauth_flow"]]
    if config.get("oauth_manual_callback"):
        argv.append("--oauth-manual-callback")
    return argv


# ---------------------------------------------------------------------------
# Bake subcommands
# ---------------------------------------------------------------------------

_BAKE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def _handle_bake(argv: list[str]) -> None:
    """Dispatch bake subcommands."""
    if not argv or argv[0] in ("-h", "--help"):
        print("Usage: mcp2cli bake <command> [options]\n")
        print("Commands:")
        print("  create    Save connection settings as a named baked tool")
        print("  list      List all baked tools")
        print("  show      Show config for a baked tool (secrets masked)")
        print("  remove    Delete a baked tool")
        print("  update    Update settings on an existing baked tool")
        print("  install   Create a ~/.local/bin wrapper script")
        print("\nRun 'mcp2cli bake <command> --help' for command-specific help.")
        sys.exit(0 if argv else 1)
    sub = argv[0]
    rest = argv[1:]
    dispatch = {
        "create": _bake_create,
        "list": lambda _: _bake_list(),
        "show": _bake_show,
        "remove": _bake_remove,
        "update": _bake_update,
        "install": _bake_install,
    }
    handler = dispatch.get(sub)
    if handler is None:
        print(f"Unknown bake subcommand: {sub}", file=sys.stderr)
        sys.exit(1)
    handler(rest)


def _bake_create(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog="mcp2cli bake create")
    p.add_argument("name", help="Name for the baked tool")
    p.add_argument("--spec", default=None)
    p.add_argument("--mcp", default=None)
    p.add_argument("--mcp-stdio", default=None)
    p.add_argument("--base-url", default=None)
    p.add_argument("--auth-header", action="append", default=[])
    p.add_argument("--env", action="append", default=[])
    p.add_argument("--cache-ttl", type=int, default=DEFAULT_CACHE_TTL)
    p.add_argument("--transport", choices=["auto", "sse", "streamable"], default="auto")
    p.add_argument("--oauth", action="store_true")
    p.add_argument("--oauth-client-id", default=None)
    p.add_argument("--oauth-client-secret", default=None)
    p.add_argument("--oauth-client-name", default="mcp2cli")
    p.add_argument("--oauth-scope", default=None)
    p.add_argument("--oauth-redirect-uri", default=None, metavar="URI")
    p.add_argument("--oauth-manual-callback", action="store_true")
    p.add_argument(
        "--oauth-flow",
        choices=["auto", "authorization_code", "client_credentials"],
        default="auto",
        help=(
            "OAuth flow to use. 'auto' (default) picks client_credentials when both "
            "client-id and client-secret are provided, otherwise authorization_code. "
            "Use 'authorization_code' to force the auth code + PKCE flow even with a "
            "client secret (required for confidential-client servers like Slack)."
        ),
    )
    p.add_argument("--include", default="", help="Comma-separated include globs")
    p.add_argument("--exclude", default="", help="Comma-separated exclude globs")
    p.add_argument("--methods", default="", help="Comma-separated HTTP methods")
    p.add_argument("--description", default="")
    p.add_argument("--force", action="store_true", help="Overwrite existing")
    args = p.parse_args(argv)

    if not _BAKE_NAME_RE.match(args.name):
        print(
            f"Error: invalid name {args.name!r} — must match [a-z][a-z0-9-]*",
            file=sys.stderr,
        )
        sys.exit(1)

    modes = [args.spec, args.mcp, args.mcp_stdio]
    active = sum(1 for m in modes if m is not None)
    if active == 0:
        print("Error: one of --spec, --mcp, or --mcp-stdio is required.", file=sys.stderr)
        sys.exit(1)
    if active > 1:
        print("Error: --spec, --mcp, and --mcp-stdio are mutually exclusive.", file=sys.stderr)
        sys.exit(1)

    all_configs = _load_baked_all()
    if args.name in all_configs and not args.force:
        print(
            f"Error: '{args.name}' already exists. Use --force to overwrite.",
            file=sys.stderr,
        )
        sys.exit(1)

    if args.spec:
        source_type, source = "spec", args.spec
    elif args.mcp:
        source_type, source = "mcp", args.mcp
    else:
        source_type, source = "mcp_stdio", args.mcp_stdio

    auth_headers = [list(t) for t in _parse_kv_list(args.auth_header, ":", "auth header")]
    env_vars = dict(_parse_kv_list(args.env, "=", "env"))

    config = {
        "source_type": source_type,
        "source": source,
        "base_url": args.base_url,
        "auth_headers": auth_headers,
        "env_vars": env_vars,
        "cache_ttl": args.cache_ttl,
        "transport": args.transport,
        "oauth": args.oauth,
        "oauth_client_id": args.oauth_client_id,
        "oauth_client_secret": args.oauth_client_secret,
        "oauth_client_name": args.oauth_client_name,
        "oauth_scope": args.oauth_scope,
        "oauth_redirect_uri": args.oauth_redirect_uri,
        "oauth_flow": args.oauth_flow,
        "oauth_manual_callback": args.oauth_manual_callback,
        "include": [x.strip() for x in args.include.split(",") if x.strip()],
        "exclude": [x.strip() for x in args.exclude.split(",") if x.strip()],
        "methods": [x.strip().upper() for x in args.methods.split(",") if x.strip()],
        "description": args.description,
    }

    all_configs[args.name] = config
    _save_baked_all(all_configs)
    print(f"Baked tool '{args.name}' created.")


def _bake_list() -> None:
    configs = _load_baked_all()
    if not configs:
        print("No baked tools.")
        return
    print(f"{'Name':<20} {'Type':<10} {'Source':<50}")
    print("-" * 80)
    for name, cfg in sorted(configs.items()):
        st = cfg.get("source_type", "?")
        src = cfg.get("source", "?")
        if len(src) > 48:
            src = src[:45] + "..."
        print(f"{name:<20} {st:<10} {src:<50}")


def _mask_secret(value: str) -> str:
    """Mask a secret for display.

    ``env:`` and ``file:`` values are references, not secrets, and stay
    readable so the config remains diagnosable.
    """
    if value.startswith("env:") or value.startswith("file:"):
        return value
    return value[:4] + "****" if len(value) > 4 else "****"


# Baked-config fields whose values must never be printed in the clear.
_SECRET_BAKE_FIELDS = ("oauth_client_secret",)


def _bake_show(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog="mcp2cli bake show")
    p.add_argument("name")
    args = p.parse_args(argv)
    cfg = _load_baked(args.name)
    if cfg is None:
        print(f"Error: no baked tool named '{args.name}'", file=sys.stderr)
        sys.exit(1)
    # Mask secrets for display: auth header values and any secret-bearing
    # top-level field (the README promises `bake show` output is safe to
    # share).
    display = dict(cfg)
    if display.get("auth_headers"):
        display["auth_headers"] = [
            [name, _mask_secret(val)] for name, val in display["auth_headers"]
        ]
    for field in _SECRET_BAKE_FIELDS:
        if display.get(field):
            display[field] = _mask_secret(display[field])
    print(json.dumps(display, indent=2, ensure_ascii=False))


_WRAPPER_MARKER = "# installed by mcp2cli bake install"


def _wrapper_is_ours(path: Path) -> bool:
    """True only for a wrapper script mcp2cli itself wrote.

    A symlink is never ours: `bake install` writes a regular file, and reading
    the marker through a link would answer for the link's target rather than
    for the path we are about to unlink.
    """
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return _WRAPPER_MARKER in path.read_text()
    except (OSError, UnicodeDecodeError):
        return False


def _remove_installed_wrapper(name: str, cfg: dict) -> None:
    """Delete the wrapper for *name*, but only if mcp2cli installed it.

    `bake install` records its destination as an absolute path, so a wrapper
    placed by --dir is found again from any working directory. Anything we
    cannot positively identify as ours is left alone and reported: deleting an
    unrelated executable that merely shares the baked tool's name is far worse
    than leaving a stale wrapper behind.
    """
    recorded = cfg.get("wrapper_path")
    if recorded:
        wrapper = Path(recorded)
        if not wrapper.is_absolute():
            # Recorded by a version that stored --dir verbatim: interpreting it
            # against the current directory would point at a different file.
            print(
                f"Note: left the wrapper for '{name}' in place -- its recorded "
                f"location {recorded!r} is relative to an unknown directory.",
                file=sys.stderr,
            )
            return
    else:
        wrapper = Path.home() / ".local" / "bin" / name
    if not wrapper.exists() and not wrapper.is_symlink():
        return
    if not _wrapper_is_ours(wrapper):
        print(
            f"Note: left {wrapper} in place -- it was not installed by "
            f"mcp2cli bake install.",
            file=sys.stderr,
        )
        return
    try:
        wrapper.unlink()
    except OSError as exc:
        print(f"Warning: could not remove {wrapper}: {exc}", file=sys.stderr)
        return
    print(f"Removed installed wrapper: {wrapper}")


def _bake_remove(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog="mcp2cli bake remove")
    p.add_argument("name")
    args = p.parse_args(argv)
    all_configs = _load_baked_all()
    if args.name not in all_configs:
        print(f"Error: no baked tool named '{args.name}'", file=sys.stderr)
        sys.exit(1)
    cfg = all_configs[args.name]
    del all_configs[args.name]
    _save_baked_all(all_configs)
    _remove_installed_wrapper(args.name, cfg)
    print(f"Baked tool '{args.name}' removed.")


def _bake_update(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog="mcp2cli bake update")
    p.add_argument("name")
    p.add_argument("--cache-ttl", type=int, default=None)
    p.add_argument("--include", default=None)
    p.add_argument("--exclude", default=None)
    p.add_argument("--methods", default=None)
    p.add_argument("--description", default=None)
    p.add_argument("--base-url", default=None)
    p.add_argument("--transport", choices=["auto", "sse", "streamable"], default=None)
    args = p.parse_args(argv)
    all_configs = _load_baked_all()
    if args.name not in all_configs:
        print(f"Error: no baked tool named '{args.name}'", file=sys.stderr)
        sys.exit(1)
    cfg = all_configs[args.name]
    if args.cache_ttl is not None:
        cfg["cache_ttl"] = args.cache_ttl
    if args.include is not None:
        cfg["include"] = [x.strip() for x in args.include.split(",") if x.strip()]
    if args.exclude is not None:
        cfg["exclude"] = [x.strip() for x in args.exclude.split(",") if x.strip()]
    if args.methods is not None:
        cfg["methods"] = [x.strip().upper() for x in args.methods.split(",") if x.strip()]
    if args.description is not None:
        cfg["description"] = args.description
    if args.base_url is not None:
        cfg["base_url"] = args.base_url
    if args.transport is not None:
        cfg["transport"] = args.transport
    _save_baked_all(all_configs)
    print(f"Baked tool '{args.name}' updated.")


def _bake_install(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog="mcp2cli bake install")
    p.add_argument("name")
    p.add_argument("--dir", default=None, help="Directory to install wrapper into (default: ~/.local/bin)")
    args = p.parse_args(argv)
    cfg = _load_baked(args.name)
    if cfg is None:
        print(f"Error: no baked tool named '{args.name}'", file=sys.stderr)
        sys.exit(1)
    bin_dir = Path(args.dir).expanduser() if args.dir else Path.home() / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    # Anchor the destination absolutely: a relative --dir like ./scripts means
    # nothing to a later `bake remove` run from a different directory. Only the
    # directory is resolved -- keeping the final component as-is means a
    # symlink named after the tool is unlinked itself rather than removal
    # following it into whatever unrelated file it points at.
    bin_dir = bin_dir.resolve()
    wrapper = bin_dir / args.name
    # Resolve mcp2cli path
    mcp2cli_bin = shutil.which("mcp2cli") or "mcp2cli"
    wrapper.write_text(
        f"#!/bin/sh\n{_WRAPPER_MARKER}\n"
        f"exec {shlex.quote(mcp2cli_bin)} @{args.name} \"$@\"\n"
    )
    wrapper.chmod(0o755)
    # Remember where it landed so `bake remove` can find it again, including
    # when --dir put it somewhere other than ~/.local/bin.
    all_configs = _load_baked_all()
    if args.name in all_configs:
        all_configs[args.name]["wrapper_path"] = str(wrapper)
        _save_baked_all(all_configs)
    print(f"Installed wrapper: {wrapper}")
    default_dir = Path.home() / ".local" / "bin"
    if args.dir is None and str(default_dir) not in os.environ.get("PATH", ""):
        print(f"  Note: {default_dir} may not be in your PATH")


# ---------------------------------------------------------------------------
# Run a baked tool
# ---------------------------------------------------------------------------


def _run_baked(name: str, argv: list[str]) -> None:
    """Load a baked config and run it."""
    cfg = _load_baked(name)
    if cfg is None:
        print(f"Error: no baked tool named '{name}'", file=sys.stderr)
        sys.exit(1)
    synthetic_argv = _baked_to_argv(cfg) + list(argv)
    bake_config = BakeConfig(
        include=cfg.get("include", []),
        exclude=cfg.get("exclude", []),
        methods=cfg.get("methods", []),
        prog=name,
        description=cfg.get("description"),
    )
    _main_impl(synthetic_argv, bake_config=bake_config)


# ---------------------------------------------------------------------------
# CLI builder
# ---------------------------------------------------------------------------


def build_argparse(
    commands: list[CommandDef],
    pre_parser: argparse.ArgumentParser,
    *,
    prog: str = "mcp2cli",
    description: str = _DEFAULT_PARSER_DESCRIPTION,
    schema_flag: bool = False,
) -> argparse.ArgumentParser:
    """Build the subcommand parser.

    *schema_flag* adds ``--schema`` to MCP tool subcommands, so the raw
    definition can be requested after the tool name (``... read-file --schema``).
    A tool with its own ``schema`` parameter keeps ``--schema`` for that
    parameter, as it always had; its definition is still one global
    ``--schema TOOL`` away. OpenAPI and GraphQL subcommands never expose it --
    neither has a raw tool definition to print.
    """
    # No abbreviations at the top level: before Python 3.12 argparse matches
    # every flag on the command line against the global options first, so a
    # subcommand flag such as --to failed as "ambiguous (--top, --toon)".
    parser = argparse.ArgumentParser(
        prog=prog,
        description=description,
        parents=[pre_parser],
        allow_abbrev=False,
    )
    subparsers = parser.add_subparsers(dest="_command")

    for cmd in commands:
        sub = subparsers.add_parser(
            cmd.name,
            help=escape_argparse_help(cmd.description),
            description=escape_argparse_help(cmd.description),
        )
        add_schema_flag = schema_flag and not any(
            p.name == "schema" for p in cmd.params
        )
        _allocate_param_cli_names(
            cmd, reserved=("schema",) if add_schema_flag else ()
        )
        sub.set_defaults(_cmd=cmd)

        if cmd.has_body:
            json_source = sub.add_mutually_exclusive_group()
            json_source.add_argument(
                "--stdin",
                action="store_true",
                default=False,
                help="Read JSON body/arguments from stdin; parameter flags "
                "are merged in (a conflicting value is an error)",
            )
            json_source.add_argument(
                "--req-json",
                metavar="JSON",
                default=None,
                help="JSON body/arguments given inline instead of piped to "
                "--stdin; parameter flags are merged in (a conflicting value "
                "is an error)",
            )

        if add_schema_flag:
            sub.add_argument(
                "--schema",
                dest="_print_schema",
                action="store_true",
                default=False,
                help="Print this tool's raw definition (inputSchema and, when "
                "the server declares one, outputSchema) instead of calling it",
            )

        cli_names = {p.cli_name or p.name for p in cmd.params}
        for p in cmd.params:
            flag = f"--{p.cli_name or p.name}"
            kwargs: dict = {}
            if p.python_type is not None:
                kwargs["type"] = p.python_type
            elif f"no-{p.cli_name or p.name}" in cli_names:
                # Another parameter already owns --no-<name>; keep the plain switch.
                kwargs["action"] = "store_true"
            else:
                # --<name> sends true, --no-<name> sends false, omitted sends nothing.
                kwargs["action"] = argparse.BooleanOptionalAction
            # Body/tool_input params are never argparse-required (--stdin bypasses them)
            if (
                p.required
                and "action" not in kwargs
                and p.location not in ("body", "tool_input", "graphql_arg")
            ):
                kwargs["required"] = True
            else:
                kwargs.setdefault("default", None)
            kwargs["help"] = escape_argparse_help(p.description)
            if p.choices:
                kwargs["choices"] = p.choices
            kwargs["dest"] = _param_dest(p)
            sub.add_argument(flag, **kwargs)

    return parser


# ---------------------------------------------------------------------------
# List commands
# ---------------------------------------------------------------------------


def _apply_list_options(
    commands: list[CommandDef],
    source_hash: str = "",
    sort_mode: str | None = None,
    top: int | None = None,
) -> list[CommandDef]:
    """Apply sort and top-N filtering to a command list."""
    effective_sort = _resolve_sort_mode(sort_mode, source_hash)
    commands = sort_commands(commands, effective_sort, source_hash)
    if top is not None:
        commands = commands[:top]
    return commands


def list_openapi_commands(
    commands: list[CommandDef],
    verbose: bool = False,
    compact: bool = False,
    source_hash: str = "",
    sort_mode: str | None = None,
    top: int | None = None,
    json_output: bool = False,
    pretty: bool = False,
):
    commands = _apply_list_options(commands, source_hash, sort_mode, top)

    if json_output:
        print_commands_json(commands, compact=compact, pretty=pretty)
        return

    if compact:
        print(" ".join(cmd.name for cmd in commands))
        return

    groups: dict[str, list[CommandDef]] = {}
    for cmd in commands:
        prefix = cmd.name.split("-", 1)[0] if "-" in cmd.name else "other"
        groups.setdefault(prefix, []).append(cmd)

    for group in sorted(groups):
        print(f"\n{group}:")
        for cmd in groups[group]:
            method = (cmd.method or "").upper()
            line = f"  {cmd.name:<45} {method:<6}"
            if cmd.description:
                if verbose:
                    wrapped = _wrap_description(cmd.description, indent=54, total_width=110)
                    line += f" {wrapped}"
                else:
                    line += f" {_truncate_description(cmd.description, 60)}"
            print(line)


def list_mcp_commands(
    commands: list[CommandDef],
    verbose: bool = False,
    compact: bool = False,
    source_hash: str = "",
    sort_mode: str | None = None,
    top: int | None = None,
    json_output: bool = False,
    pretty: bool = False,
):
    commands = _apply_list_options(commands, source_hash, sort_mode, top)

    if json_output:
        print_commands_json(commands, compact=compact, pretty=pretty)
        return

    if compact:
        print(" ".join(cmd.name for cmd in commands))
        return

    for cmd in commands:
        if cmd.description:
            if verbose:
                wrapped = _wrap_description(cmd.description, indent=42, total_width=110)
                desc = f"  {wrapped}"
            else:
                desc = f"  {_truncate_description(cmd.description, 70)}"
        else:
            desc = ""
        print(f"  {cmd.name:<40}{desc}")


def _filter_commands(commands: list[CommandDef], pattern: str) -> list[CommandDef]:
    """Filter commands by case-insensitive substring match on name or description."""
    pattern_lower = pattern.lower()
    return [
        cmd
        for cmd in commands
        if pattern_lower in cmd.name.lower()
        or pattern_lower in (cmd.description or "").lower()
    ]


# ---------------------------------------------------------------------------
# OpenAPI: execution
# ---------------------------------------------------------------------------


def _serialize_openapi_path_param(value, param: ParamDef) -> str:
    """Serialize flat path values, encoding data before adding style delimiters."""
    value = coerce_value(value, param.schema)
    style = param.style or "simple"

    def encode(atom):
        text = str(atom).lower() if isinstance(atom, bool) else str(atom)
        # HTTP clients normalize literal dot segments before sending a request.
        if text in (".", ".."):
            return text.replace(".", "%2E")
        return quote(text, safe="")

    name = encode(param.original_name)
    if isinstance(value, dict):
        pairs = [(encode(k), encode(v)) for k, v in value.items() if v is not None]
        if not pairs:
            return ""
        if param.explode:
            parts = [f"{k}={v}" for k, v in pairs]
            if style == "matrix":
                return ";" + ";".join(parts)
        else:
            parts = [atom for pair in pairs for atom in pair]
    elif isinstance(value, list):
        parts = [encode(v) for v in value if v is not None]
        if not parts:
            return ""
        if style == "matrix" and param.explode:
            return "".join(f";{name}={part}" for part in parts)
    else:
        parts = [encode(value)]

    separator = "." if style == "label" and param.explode else ","
    serialized = separator.join(parts)
    if style == "label":
        return "." + serialized
    if style == "matrix":
        return f";{name}={serialized}" if serialized else f";{name}"
    return serialized


# RFC 6265 cookie-octet minus "%": everything else is percent-encoded. That
# includes ",", so a non-exploded array cookie goes out as id=3%2C4%2C5 rather
# than the id=3,4,5 shown in the OpenAPI examples, which RFC 6265 does not allow.
_COOKIE_SAFE = "!#$&'()*+-./:<=>?@[]^_`{|}~"


def _style_atom(value) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _simple_style_value(value, param: ParamDef) -> str:
    """Serialize a header or cookie value in OpenAPI's simple style.

    Booleans are lowercase, array items are joined with commas, and an object
    becomes ``R,100,G,200``, or ``R=100,G=200`` when exploded.
    """
    value = coerce_value(value, param.schema)
    if isinstance(value, dict):
        pairs = [(_style_atom(k), _style_atom(v)) for k, v in value.items() if v is not None]
        if param.explode:
            return ",".join(f"{k}={v}" for k, v in pairs)
        return ",".join(atom for pair in pairs for atom in pair)
    if isinstance(value, list):
        return ",".join(_style_atom(v) for v in value if v is not None)
    return _style_atom(value)


def _openapi_cookie_pairs(value, param: ParamDef) -> list[str]:
    """Serialize a cookie parameter as ``name=value`` pairs for the Cookie header.

    Non-exploded values are a single pair in simple style. Exploded form (the
    default for cookies) sends each array item as its own ``name=item`` pair
    and each object property as its own ``key=value`` pair.
    """
    def pair(name, text):
        return f"{name}={quote(text, safe=_COOKIE_SAFE)}"

    coerced = coerce_value(value, param.schema)
    if param.explode and isinstance(coerced, list):
        return [pair(param.original_name, _style_atom(v)) for v in coerced if v is not None]
    if param.explode and isinstance(coerced, dict):
        return [
            pair(quote(str(k), safe=_COOKIE_SAFE), _style_atom(v))
            for k, v in coerced.items()
            if v is not None
        ]
    return [pair(param.original_name, _simple_style_value(coerced, param))]


def _collect_openapi_params(
    cmd: CommandDef,
    args: argparse.Namespace,
) -> tuple[str, dict[str, str], dict[str, str], dict | None, dict | None]:
    """Collect OpenAPI params from parsed args, separated by location.

    Returns (path, query_params, extra_headers, body_or_none, files_or_none)
    where *path* has ``{param}`` placeholders substituted with actual values.
    """
    path = cmd.path or ""
    query_params: dict[str, str] = {}
    extra_headers: dict[str, str] = {}
    body: dict | None = None
    files: dict | None = None

    for p in cmd.params:
        if p.location == "path":
            val = getattr(args, _param_dest(p), None)
            if val is not None:
                path = path.replace(
                    f"{{{p.original_name}}}", _serialize_openapi_path_param(val, p)
                )

    # Query and header values are transport metadata on every verb, so gather
    # them once here -- including when --stdin supplies the body, which used to
    # skip the header pass entirely and silently drop header parameters.
    cookies: list[str] = []
    for p in cmd.params:
        val = getattr(args, _param_dest(p), None)
        if val is None:
            continue
        if p.location == "query":
            query_params[p.original_name] = coerce_value(val, p.schema)
        elif p.location == "header":
            extra_headers[p.original_name] = _simple_style_value(val, p)
        elif p.location == "cookie":
            cookies.extend(_openapi_cookie_pairs(val, p))
    if cookies:
        extra_headers["Cookie"] = "; ".join(cookies)

    if cmd.method != "get":
        body = resolve_json_input(args, cmd, "OpenAPI request body")
        if body is None:
            body = {}
            for p in cmd.params:
                if p.location in ("path", "query", "header", "cookie"):
                    # Path values travel in the URL, query and header values are
                    # collected above, and a cookie parameter is not a body field
                    # either. None of them belong in the JSON payload.
                    continue
                val = getattr(args, _param_dest(p), None)
                if p.location == "file":
                    if val is not None:
                        fp = Path(val)
                        if not fp.is_file():
                            print(f"Error: file not found: {val}", file=sys.stderr)
                            sys.exit(1)
                        mime = mimetypes.guess_type(val)[0] or "application/octet-stream"
                        if files is None:
                            files = {}
                        files[p.original_name] = (fp.name, open(fp, "rb"), mime)
                    continue
                if val is not None:
                    body[p.original_name] = coerce_value(val, p.schema)
            if not body:
                body = None

    return path, query_params, extra_headers, body, files


def _query_atom(value) -> str:
    """Percent-encode one query value; nested JSON stays JSON, not a repr."""
    if isinstance(value, bool):
        text = str(value).lower()
    elif isinstance(value, (dict, list)):
        text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    else:
        text = str(value)
    return quote(text, safe="")


def _serialize_openapi_query_object(name: str, value: dict, param: ParamDef) -> str:
    """Serialize an object query parameter per its OpenAPI style.

    deepObject sends ``name[key]=value``; exploded form (the default for
    query) sends each ``key=value`` as its own parameter; non-exploded form,
    spaceDelimited and pipeDelimited send ``name=key,value,...`` joined by
    their delimiter.
    """
    pairs = [(k, v) for k, v in value.items() if v is not None]
    if not pairs:
        return ""
    style = param.style or "form"
    encoded_name = quote(name, safe="")
    if style == "deepObject":
        return "&".join(
            f"{encoded_name}[{quote(str(k), safe='')}]={_query_atom(v)}"
            for k, v in pairs
        )
    if style == "form" and param.explode:
        return "&".join(f"{quote(str(k), safe='')}={_query_atom(v)}" for k, v in pairs)
    separator = {"spaceDelimited": "%20", "pipeDelimited": "%7C"}.get(style, ",")
    atoms = [atom for k, v in pairs for atom in (quote(str(k), safe=""), _query_atom(v))]
    return f"{encoded_name}={separator.join(atoms)}"


def _form_atom(value) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return str(value)


def _deep_object_fields(name: str, value, fields: dict) -> None:
    """Flatten *value* into ``name[key][0]=...`` fields, the way deepObject
    bodies such as Stripe's ``metadata`` and ``line_items`` are sent."""
    if isinstance(value, dict):
        for k, v in value.items():
            if v is not None:
                _deep_object_fields(f"{name}[{k}]", v, fields)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            if v is not None:
                _deep_object_fields(f"{name}[{i}]", v, fields)
    else:
        fields[name] = _form_atom(value)


def _encode_openapi_form_body(cmd: CommandDef, body: dict) -> dict:
    """Turn a form-urlencoded body into flat fields per each property's
    encoding style; httpx then encodes them and repeats list values."""
    params = {p.original_name: p for p in cmd.params if p.location == "body"}
    fields: dict = {}
    for name, value in body.items():
        if value is None:
            continue
        param = params.get(name)
        style = param.style if param else "form"
        explode = param.explode if param else True
        if style == "deepObject":
            _deep_object_fields(name, value, fields)
        elif isinstance(value, dict):
            pairs = [(str(k), _form_atom(v)) for k, v in value.items() if v is not None]
            if explode:
                fields.update(pairs)
            else:
                fields[name] = ",".join(a for pair in pairs for a in pair)
        elif isinstance(value, list):
            atoms = [_form_atom(v) for v in value if v is not None]
            fields[name] = atoms if explode else ",".join(atoms)
        else:
            fields[name] = _form_atom(value)
    return fields


def _serialize_openapi_query_params(cmd: CommandDef, query_params: dict) -> str:
    """Encode query array atoms before joining their OpenAPI delimiters."""
    parameters = {p.original_name: p for p in cmd.params if p.location == "query"}
    parts = []
    for name, value in query_params.items():
        param = parameters[name]
        separator = {"form": ",", "spaceDelimited": "%20", "pipeDelimited": "%7C"}.get(
            param.style or "form"
        )
        if isinstance(value, dict):
            parts.append(_serialize_openapi_query_object(name, value, param))
        elif isinstance(value, list):
            atoms = [_query_atom(item) for item in value if item is not None]
            if not atoms:
                continue
            encoded_name = quote(name, safe="")
            if not param.explode and separator is not None:
                parts.append(f"{encoded_name}={separator.join(atoms)}")
            else:
                parts.append("&".join(f"{encoded_name}={atom}" for atom in atoms))
        else:
            parts.append(str(httpx.QueryParams({name: value})))
    return "&".join(part for part in parts if part)


def execute_openapi(
    args: argparse.Namespace,
    cmd: CommandDef,
    base_url: str,
    auth_headers: list[tuple[str, str]],
    pretty: bool,
    raw: bool,
    toon: bool = False,
    oauth_provider: "httpx.Auth | None" = None,
    head: int | None = None,
    json_output: bool = False,
):
    path, query_params, extra_headers, body, files = _collect_openapi_params(cmd, args)
    if "Cookie" in extra_headers:
        # Add to, rather than replace, a Cookie given with --auth-header.
        given = [v for k, v in auth_headers if k.lower() == "cookie"]
        auth_headers = [(k, v) for k, v in auth_headers if k.lower() != "cookie"]
        extra_headers["Cookie"] = "; ".join([*given, extra_headers["Cookie"]])
    url = base_url.rstrip("/") + path
    if query_params:
        # Append to, rather than replace, any query string the spec path or
        # base URL already carries (e.g. `/search?type=user`).
        parsed = httpx.URL(url)
        query = _serialize_openapi_query_params(cmd, query_params).encode("ascii")
        if parsed.query and query:
            query = parsed.query + b"&" + query
        elif parsed.query:
            query = parsed.query
        url = parsed.copy_with(query=query)

    is_form = files is not None or cmd.content_type in (
        "multipart/form-data",
        "application/x-www-form-urlencoded",
    )
    if cmd.content_type == "application/x-www-form-urlencoded" and files is None:
        if body is not None and not isinstance(body, dict):
            print(
                "Error: this operation takes a form body; pass a JSON object, "
                f"not {type(body).__name__}.",
                file=sys.stderr,
            )
            sys.exit(1)
        if body is not None:
            body = _encode_openapi_form_body(cmd, body)
    headers = _build_http_headers(auth_headers, multipart=is_form)
    headers.update(extra_headers)
    if _is_json_media_type(cmd.content_type) and not any(
        k.lower() == "content-type" for k, _ in auth_headers
    ):
        # Declare the operation's own JSON type; --auth-header still wins.
        headers["Content-Type"] = cmd.content_type

    try:
        if files is not None:
            payload = {"data": body, "files": files}
        elif cmd.content_type == "multipart/form-data" and isinstance(body, dict):
            # HTTPX URL-encodes data alone. A None filename makes each part a text field.
            parts = [
                (name, (None, _form_atom(item) if item is not None else ""))
                for name, value in body.items()
                for item in (value if isinstance(value, list) else [value])
            ]
            payload = {"files": parts}
        elif is_form:
            payload = {"data": body}
        else:
            payload = {"json": body}
        resp = _http_request(
            (cmd.method or "get").upper(), url, timeout=60,
            oauth_provider=oauth_provider, headers=headers, **payload,
        )
        _handle_http_error(resp)
    finally:
        if files:
            for _, file_tuple in files.items():
                file_tuple[1].close()

    if json_output:
        try:
            data = resp.json()
        except Exception:
            data = resp.text
        output_result(data, pretty=pretty, head=head, json_output=True)
        return

    if raw:
        sys.stdout.buffer.write(resp.content)
        return

    try:
        data = resp.json()
    except Exception:
        print(resp.text)
        return

    output_result(data, pretty=pretty, toon=toon, head=head)


# ---------------------------------------------------------------------------
# MCP: execution
# ---------------------------------------------------------------------------


def _exc_leaves(exc: BaseException) -> list[BaseException]:
    """Flatten nested exception groups into their leaf exceptions."""
    nested = getattr(exc, "exceptions", None)
    if not nested:
        return [exc]
    return [leaf for child in nested for leaf in _exc_leaves(child)]


def _exc_message(exc: BaseException) -> str:
    """Flatten an exception group into one terminal-safe line."""
    parts = []
    for leaf in _exc_leaves(exc):
        message = str(leaf) or leaf.__class__.__name__
        parts.append("; ".join(line.strip() for line in message.splitlines() if line.strip()))
    return "; ".join(part for part in parts if part) or exc.__class__.__name__


def _is_disconnect(exc: BaseException) -> bool:
    """Report whether a leaf exception means the server dropped the connection."""
    if isinstance(
        exc,
        (
            BrokenPipeError,
            ConnectionResetError,
            ConnectionAbortedError,
            anyio.EndOfStream,
            anyio.BrokenResourceError,
            anyio.ClosedResourceError,
        ),
    ):
        return True
    try:  # MCP SDK v2
        from mcp.shared.exceptions import MCPError
        from mcp_types import CONNECTION_CLOSED
    except ImportError:  # MCP SDK v1
        from mcp.shared.exceptions import McpError as MCPError
        from mcp.types import CONNECTION_CLOSED
    return isinstance(exc, MCPError) and exc.error.code == CONNECTION_CLOSED


def _quiet_windows_resets(fn):
    """Wrap an async entry point so Windows connection resets stay quiet.

    On Windows the proactor loop reports a peer that resets a socket while the
    transport closes (an HTTP server answering 401 and hanging up does this)
    as "Exception in callback _call_connection_lost" with a full traceback,
    after the real error was already handled. The reset is harmless, so it is
    dropped; every other loop error still reaches the default handler.
    """
    if not IS_WINDOWS:
        return fn

    async def _run():
        import asyncio

        loop = asyncio.get_running_loop()

        def _handler(loop, context):
            if isinstance(
                context.get("exception"), (ConnectionResetError, ConnectionAbortedError)
            ):
                return
            loop.default_exception_handler(context)

        loop.set_exception_handler(_handler)
        return await fn()

    return _run


async def _streamable_then_sse(via_streamable, via_sse):
    """Run ``via_streamable``; fall back to ``via_sse`` only if it never connected.

    ``--transport auto`` exists to cope with a server that does not speak
    streamable-http. That shows up while the connection is being set up, so
    ``via_streamable`` gets a ``connected`` callback and must call it once the
    handshake (``session.initialize()``) has succeeded. After that point an
    exception belongs to the request or to the live session (a JSON-RPC error,
    a tool timeout, a dropped connection). Retrying it over SSE would hide the
    real error behind an unrelated SSE failure and could run the request twice.
    """
    connected = False

    def _mark_connected():
        nonlocal connected
        connected = True

    try:
        return await via_streamable(_mark_connected)
    except Exception as exc:
        # A required login is about the server, not the transport.
        if connected or _login_required_leaf(exc) is not None:
            raise
    return await via_sse()


def _login_required_leaf(exc: BaseException) -> OAuthLoginRequiredError | None:
    """The OAuthLoginRequiredError inside ``exc`` (or its groups), if any."""
    for leaf in _exc_leaves(exc):
        if isinstance(leaf, OAuthLoginRequiredError):
            return leaf
    return None


def _exit_login_required(err: OAuthLoginRequiredError) -> NoReturn:
    print(f"Error: {err}", file=sys.stderr)
    sys.exit(err.exit_code)


def _run_mcp_clean(fn, source: str):
    """Run an MCP coroutine, reporting failures as one clean error line."""
    return _run_clean(fn, f"cannot use MCP server at {source}")


def _run_clean(fn, failure: str):
    """Run a coroutine, reporting failures as one ``Error: {failure}: ...`` line.

    Transport failures (bad URL, refused connection, 401/403) otherwise reach
    the terminal as a multi-level anyio ExceptionGroup traceback with the
    actual cause buried at the bottom. Set MCP2CLI_DEBUG=1 for the traceback.
    A required login is reported on its own line with its own exit code.
    """
    try:
        return anyio.run(_quiet_windows_resets(fn))
    except SystemExit:
        raise
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        raise
    except BaseException as exc:
        leaves = _exc_leaves(exc)
        if len(leaves) == 1 and isinstance(leaves[0], (SystemExit, KeyboardInterrupt)):
            raise leaves[0]
        login = _login_required_leaf(exc)
        if login is not None:
            _exit_login_required(login)
        if os.environ.get("MCP2CLI_DEBUG"):
            raise
        message = _exc_message(exc)
        lowered = message.lower()
        if "401" in lowered or "403" in lowered:
            hint = (
                " — the server rejected the request; pass credentials with "
                "--auth-header 'Name:Value' or use the --oauth-* options"
            )
        elif any(_is_disconnect(leaf) for leaf in leaves):
            hint = (
                " — the server disconnected unexpectedly; it may have crashed "
                "or exited. Check the server command and its logs"
            )
        else:
            hint = ""
        print(f"Error: {failure}: {message}{hint}", file=sys.stderr)
        sys.exit(1)


def _normalize_root(raw: str) -> str:
    """Return a validated file URI for one ``--root`` value."""
    if "://" in raw:
        if not raw.casefold().startswith("file://"):
            raise ValueError(
                f"--root expects a filesystem path or file:// URI, got {raw!r}"
            )
        uri = raw
    else:
        uri = Path(raw).expanduser().resolve().as_uri()

    from mcp import types

    try:
        return str(types.Root(uri=uri).uri)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid --root value {raw!r}: {exc}") from exc


def _roots_callback(root_uris: list[str] | None = None):
    """Answer ``roots/list`` from validated file URIs, if any were given."""
    configured_roots = tuple(_ROOTS if root_uris is None else root_uris)
    if not configured_roots:
        return None

    from mcp import types

    async def list_roots(context=None):
        roots = [
            types.Root(
                uri=uri,
                name=Path(urlparse(uri).path).name or uri,
            )
            for uri in configured_roots
        ]
        return types.ListRootsResult(roots=roots)

    return list_roots


def run_mcp_http(
    url: str,
    auth_headers: list[tuple[str, str]],
    tool_name: str | None,
    arguments: dict | None,
    list_mode: bool,
    pretty: bool,
    raw: bool,
    cache_key: str | None,
    ttl: int,
    refresh: bool,
    toon: bool = False,
    transport: str = "auto",
    oauth_provider: httpx.Auth | None = None,
    resource_action: str | None = None,
    resource_uri: str | None = None,
    prompt_action: str | None = None,
    prompt_name: str | None = None,
    prompt_arguments: dict | None = None,
    complete_spec: str | None = None,
    search_pattern: str | None = None,
    head: int | None = None,
    verbose: bool = False,
    sort_mode: str | None = None,
    top: int | None = None,
    compact: bool = False,
    source_hash: str = "",
    json_output: bool = False,
):
    extra = dict(
        resource_action=resource_action,
        resource_uri=resource_uri,
        prompt_action=prompt_action,
        prompt_name=prompt_name,
        prompt_arguments=prompt_arguments,
        complete_spec=complete_spec,
        search_pattern=search_pattern,
        head=head,
        verbose=verbose,
        sort_mode=sort_mode,
        top=top,
        compact=compact,
        source_hash=source_hash,
        json_output=json_output,
    )

    async def _run():
        from mcp import ClientSession

        headers = dict(auth_headers) if auth_headers else None

        async def _with_streamable(on_connected=None):
            async with _streamable_streams(
                url, headers=headers, auth=oauth_provider
            ) as (read, write):
                async with ClientSession(read, write, list_roots_callback=_roots_callback()) as session:
                    await session.initialize()
                    if on_connected:
                        on_connected()
                    return await _mcp_session(
                        session,
                        tool_name,
                        arguments,
                        list_mode,
                        pretty,
                        raw,
                        cache_key,
                        ttl,
                        refresh,
                        toon=toon,
                        **extra,
                    )

        async def _with_sse():
            from mcp.client.sse import sse_client

            async with sse_client(url, headers=headers, auth=oauth_provider) as (
                read,
                write,
            ):
                async with ClientSession(read, write, list_roots_callback=_roots_callback()) as session:
                    await session.initialize()
                    return await _mcp_session(
                        session,
                        tool_name,
                        arguments,
                        list_mode,
                        pretty,
                        raw,
                        cache_key,
                        ttl,
                        refresh,
                        toon=toon,
                        **extra,
                    )

        if transport == "sse":
            return await _with_sse()
        elif transport == "streamable":
            return await _with_streamable()
        else:  # auto
            return await _streamable_then_sse(_with_streamable, _with_sse)

    rc = _run_mcp_clean(_run, url)
    if rc:
        sys.exit(rc)


def run_mcp_stdio(
    command_str: str,
    env_vars: dict[str, str],
    tool_name: str | None,
    arguments: dict | None,
    list_mode: bool,
    pretty: bool,
    raw: bool,
    cache_key: str | None,
    ttl: int,
    refresh: bool,
    toon: bool = False,
    resource_action: str | None = None,
    resource_uri: str | None = None,
    prompt_action: str | None = None,
    prompt_name: str | None = None,
    prompt_arguments: dict | None = None,
    complete_spec: str | None = None,
    search_pattern: str | None = None,
    head: int | None = None,
    verbose: bool = False,
    sort_mode: str | None = None,
    top: int | None = None,
    compact: bool = False,
    source_hash: str = "",
    json_output: bool = False,
):
    extra = dict(
        resource_action=resource_action,
        resource_uri=resource_uri,
        prompt_action=prompt_action,
        prompt_name=prompt_name,
        prompt_arguments=prompt_arguments,
        complete_spec=complete_spec,
        search_pattern=search_pattern,
        head=head,
        verbose=verbose,
        sort_mode=sort_mode,
        top=top,
        compact=compact,
        source_hash=source_hash,
        json_output=json_output,
    )

    import anyio

    async def _run():
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        parts = split_shell_command(command_str)
        env = {**os.environ, **env_vars}
        params = StdioServerParameters(command=parts[0], args=parts[1:], env=env)

        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, list_roots_callback=_roots_callback()) as session:
                await session.initialize()
                return await _mcp_session(
                    session,
                    tool_name,
                    arguments,
                    list_mode,
                    pretty,
                    raw,
                    cache_key,
                    ttl,
                    refresh,
                    toon=toon,
                    **extra,
                )

    rc = _run_mcp_clean(_run, command_str)
    if rc:
        sys.exit(rc)


async def _mcp_session(
    session,
    tool_name: str | None,
    arguments: dict | None,
    list_mode: bool,
    pretty: bool,
    raw: bool,
    cache_key: str | None,
    ttl: int,
    refresh: bool,
    toon: bool = False,
    resource_action: str | None = None,
    resource_uri: str | None = None,
    prompt_action: str | None = None,
    prompt_name: str | None = None,
    prompt_arguments: dict | None = None,
    complete_spec: str | None = None,
    search_pattern: str | None = None,
    head: int | None = None,
    verbose: bool = False,
    sort_mode: str | None = None,
    top: int | None = None,
    compact: bool = False,
    source_hash: str = "",
    json_output: bool = False,
):
    # Handle completion requests
    if complete_spec:
        await _handle_completion(
            session, complete_spec, pretty, raw, toon, head=head,
            json_output=json_output,
        )
        return

    # Handle resource operations
    if resource_action:
        await _handle_resources(
            session, resource_action, resource_uri, pretty, raw, toon, head=head,
            json_output=json_output,
        )
        return

    # Handle prompt operations
    if prompt_action:
        await _handle_prompts(
            session, prompt_action, prompt_name, prompt_arguments,
            pretty, raw, toon, head=head, json_output=json_output,
        )
        return

    list_kwargs = dict(
        verbose=verbose, compact=compact,
        source_hash=source_hash, sort_mode=sort_mode, top=top,
        json_output=json_output, pretty=pretty,
    )

    if list_mode:
        all_tools = await _list_all_tools(session)
        tools = [
            {
                "name": t.name,
                "description": t.description or "",
                "inputSchema": _mcp_attr(t, "inputSchema") or {},
            }
            for t in all_tools
        ]
        commands = extract_mcp_commands(tools)
        if search_pattern:
            commands = _filter_commands(commands, search_pattern)
            if not commands:
                if json_output:
                    list_mcp_commands(commands, **list_kwargs)
                else:
                    print(f"\nNo tools matching '{search_pattern}'.")
                return
            if not compact and not json_output:
                print(f"\nTools matching '{search_pattern}':")
        else:
            if not compact and not json_output:
                print("\nAvailable tools:")
        list_mcp_commands(commands, **list_kwargs)
        return

    if tool_name is None:
        print(
            "Error: no subcommand specified. Use --list to see available tools.",
            file=sys.stderr,
        )
        sys.exit(1)

    result = await session.call_tool(tool_name, arguments or {})

    if json_output:
        # Emit the full MCP CallToolResult envelope (content, structuredContent,
        # isError) with the camelCase wire names, so the envelope does not
        # change shape with the installed SDK major.
        output_result(_mcp_dump(result), pretty=pretty, head=head, json_output=True)
        # A failed tool still exits non-zero under --json so callers can detect
        # it; the envelope on stdout already carries isError for machines.
        return 1 if _mcp_attr(result, "isError") else 0

    text = _extract_content_parts(result.content)
    payload = text
    if not payload:
        # A tool may return only structuredContent with an empty content list.
        structured = _mcp_attr(result, "structuredContent")
        if structured is not None:
            payload = structured

    if _mcp_attr(result, "isError"):
        # Return the code instead of raising inside the anyio task group, which
        # would wrap SystemExit in a BaseExceptionGroup traceback.
        error = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        print(f"Error: {error or f'tool {tool_name!r} reported an error'}", file=sys.stderr)
        return 1
    output_result(payload, pretty=pretty, raw=raw, toon=toon, head=head)
    return 0


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


async def _handle_resources(
    session,
    action: str,
    uri: str | None,
    pretty: bool,
    raw: bool,
    toon: bool,
    head: int | None = None,
    json_output: bool = False,
):
    _out = dict(pretty=pretty, raw=raw, toon=toon, head=head, json_output=json_output)
    if action == "list":
        resources = await _list_all_resources(session)
        data = [
            {
                "name": r.name,
                "uri": str(r.uri),
                "description": r.description or "",
                "mimeType": _mcp_attr(r, "mimeType") or "",
            }
            for r in resources
        ]
        output_result(data, **_out)
    elif action == "templates":
        templates = await _list_all_resource_templates(session)
        data = [
            {
                "name": t.name,
                "uriTemplate": str(_mcp_attr(t, "uriTemplate")),
                "description": t.description or "",
                "mimeType": _mcp_attr(t, "mimeType") or "",
            }
            for t in templates
        ]
        output_result(data, **_out)
    elif action == "read":
        result = await session.read_resource(_resource_uri(uri))
        parts = []
        for content in result.contents:
            if hasattr(content, "text"):
                parts.append(content.text)
            elif hasattr(content, "blob"):
                parts.append(content.blob)
        text = "\n".join(parts) if parts else ""
        output_result(text, **_out)


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


def parse_complete_spec(spec: str) -> tuple[str, str, str]:
    """Parse ``REF:ARG=PREFIX`` into (ref, argument, prefix).

    ``REF`` is a prompt name, or a resource URI template when it contains
    ``://`` — in which case the scheme's own colons must not be mistaken for
    the ref/arg separator.
    """
    ref_part, sep, prefix = spec.partition("=")
    if not sep:
        print(
            "Error: --complete expects REF:ARG=PREFIX (e.g. 'my-prompt:city=San')",
            file=sys.stderr,
        )
        sys.exit(1)
    ref, sep, argument = ref_part.rpartition(":")
    if not sep or not ref or not argument:
        print(
            f"Error: --complete could not split {ref_part!r} into REF:ARG",
            file=sys.stderr,
        )
        sys.exit(1)
    return ref, argument, prefix


async def _completion_data(session, spec: str) -> dict:
    """Run ``completion/complete`` and return its stable wire-shaped payload."""
    from mcp import types

    ref_name, argument, prefix = parse_complete_spec(spec)
    if "://" in ref_name or "{" in ref_name:
        ref = types.ResourceTemplateReference(
            type="ref/resource", uri=ref_name
        )
    else:
        ref = types.PromptReference(type="ref/prompt", name=ref_name)

    result = await session.complete(ref, {"name": argument, "value": prefix})
    completion = result.completion
    return {
        "values": list(completion.values or []),
        "total": completion.total,
        "hasMore": _mcp_attr(completion, "hasMore"),
    }


async def _handle_completion(
    session,
    spec: str,
    pretty: bool,
    raw: bool,
    toon: bool,
    head: int | None = None,
    json_output: bool = False,
):
    """Run ``completion/complete`` for a prompt or resource-template argument."""
    data = await _completion_data(session, spec)
    output_result(
        data, pretty=pretty, raw=raw, toon=toon, head=head, json_output=json_output
    )


async def _handle_prompts(
    session,
    action: str,
    name: str | None,
    arguments: dict | None,
    pretty: bool,
    raw: bool,
    toon: bool,
    head: int | None = None,
    json_output: bool = False,
):
    _out = dict(pretty=pretty, raw=raw, toon=toon, head=head, json_output=json_output)
    if action == "list":
        prompts = await _list_all_prompts(session)
        data = [
            {
                "name": p.name,
                "description": p.description or "",
                "arguments": [
                    {
                        "name": a.name,
                        "description": a.description or "",
                        "required": a.required or False,
                    }
                    for a in (p.arguments or [])
                ],
            }
            for p in prompts
        ]
        output_result(data, **_out)
    elif action == "get":
        result = await session.get_prompt(name, arguments or {})
        messages = []
        for msg in result.messages:
            content = msg.content
            if hasattr(content, "text"):
                messages.append({"role": msg.role, "content": content.text})
            else:
                messages.append(
                    {"role": msg.role, "content": json.dumps(_mcp_dump(content))}
                )
        data = {"description": result.description or "", "messages": messages}
        output_result(data, **_out)


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

SESSIONS_DIR = CACHE_DIR / "sessions"

# Bumped whenever the metadata or request shape changes.
_SESSION_PROTOCOL_VERSION = 2


def _session_meta_path(name: str) -> Path:
    return SESSIONS_DIR / f"{name}.json"


def _session_sock_path(name: str) -> Path:
    return SESSIONS_DIR / f"{name}.sock"

def _session_log_path(name: str) -> Path:
    return SESSIONS_DIR / f"{name}.log"


def _session_transport_kind() -> str:
    """Which IPC transport session daemons use on this host.

    Windows has no ``socket.AF_UNIX``, so sessions ride loopback TCP there.
    ``MCP2CLI_SESSION_TRANSPORT`` pins a transport, which is how the TCP path
    is exercised from the POSIX test matrix.
    """
    forced = os.environ.get("MCP2CLI_SESSION_TRANSPORT", "").strip().lower()
    if forced in ("unix", "tcp"):
        return forced
    return "unix" if hasattr(socket, "AF_UNIX") else "tcp"


def _session_read_meta(name: str) -> dict | None:
    """Read published metadata, or None while it is missing or half written."""
    try:
        meta = json.loads(_session_meta_path(name).read_text())
    except (json.JSONDecodeError, OSError):
        return None
    return meta if isinstance(meta, dict) else None


def _session_write_meta(meta_path: Path, meta: dict):
    """Publish metadata atomically — the starter and clients poll this file."""
    # Owner-only: the metadata carries the session token.
    _write_private_file(meta_path, json.dumps(meta))


def _session_endpoint(meta: dict | None) -> dict | None:
    endpoint = (meta or {}).get("endpoint")
    return endpoint if isinstance(endpoint, dict) else None


def _session_listen(name: str) -> tuple:
    """Create the daemon's listening socket and describe it for clients."""
    if _session_transport_kind() == "tcp":
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # SO_REUSEADDR would let another local process rebind this port
            # between our bind and a client's connect; Windows can forbid
            # that outright, and omitting REUSEADDR does the same elsewhere.
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                server.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            server.bind(("127.0.0.1", 0))
            host, port = server.getsockname()[:2]
            endpoint = {"kind": "tcp", "host": host, "port": port}
            server.listen(5)
            server.settimeout(1.0)
        except OSError:
            server.close()
            raise
        return server, endpoint

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock_path = _session_sock_path(name)
    try:
        server.bind(str(sock_path))
        server.listen(5)
        server.settimeout(1.0)
    except OSError:
        server.close()
        raise
    return server, {"kind": "unix", "path": str(sock_path)}


def _session_connect(endpoint: dict, timeout: float = 5.0) -> socket.socket:
    """Open a client connection to a daemon endpoint."""
    if endpoint.get("kind") == "tcp":
        return socket.create_connection(
            (endpoint["host"], int(endpoint["port"])), timeout=timeout
        )
    if not hasattr(socket, "AF_UNIX"):
        raise OSError(f"unsupported session endpoint: {endpoint!r}")
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(timeout)
        conn.connect(str(endpoint["path"]))
    except OSError:
        conn.close()
        raise
    return conn


def _session_send(
    meta: dict,
    method: str,
    params: dict | None = None,
    timeout: float = 5.0,
    response_timeout: float | None = None,
) -> dict:
    """Send one request to a session daemon and return the decoded response.

    *timeout* bounds the connect and the send. *response_timeout* bounds the
    wait for the answer and defaults to none at all: a tool call takes as
    long as the tool does, and cutting it off would fail a call that is still
    running in the daemon.
    """
    endpoint = _session_endpoint(meta)
    if endpoint is None:
        raise OSError("session has no endpoint")
    request = {
        "id": 1,
        "method": method,
        "params": params or {},
        "token": meta.get("token", ""),
    }
    conn = _session_connect(endpoint, timeout=timeout)
    try:
        conn.settimeout(timeout)
        conn.sendall(json.dumps(request).encode() + b"\n")
        conn.shutdown(socket.SHUT_WR)
        conn.settimeout(response_timeout)
        data = b""
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        return json.loads(data.decode())
    finally:
        conn.close()


def _session_is_alive(meta: dict) -> bool:
    """Whether the daemon described by ``meta`` still answers.

    A round trip beats ``os.kill(pid, 0)``: on Windows that call wraps
    OpenProcess/TerminateProcess rather than a POSIX existence check, and a
    recycled PID would pass on any platform.
    """
    if _session_endpoint(meta) is not None:
        try:
            response = _session_send(meta, "ping", timeout=1.0, response_timeout=1.0)
        except (OSError, json.JSONDecodeError):
            return False
        return (response.get("result") or {}).get("pong") is True

    # Metadata written by an older mcp2cli: fall back to the PID probe.
    pid = meta.get("pid")
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def session_list() -> list[dict]:
    """List active sessions."""
    if not SESSIONS_DIR.exists():
        return []
    sessions = []
    for meta_file in SESSIONS_DIR.glob("*.json"):
        try:
            meta = json.loads(meta_file.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        name = meta_file.stem
        meta["name"] = name
        meta["alive"] = _session_is_alive(meta)
        sessions.append(meta)
    return sessions


def session_stop(name: str):
    """Stop a named session."""
    meta_path = _session_meta_path(name)
    sock_path = _session_sock_path(name)
    log_path = _session_log_path(name)

    meta = _session_read_meta(name) or {}
    pid = meta.get("pid")
    if meta and _session_is_alive(meta):
        # Ask the daemon to exit first: it closes the MCP session and removes
        # its own files. A signal cannot do that on Windows, where os.kill()
        # is TerminateProcess and never reaches the daemon's handler.
        if _session_endpoint(meta) is not None:
            try:
                _session_send(meta, "shutdown", response_timeout=5.0)
            except (OSError, json.JSONDecodeError):
                pass
        deadline = time.time() + 5
        while time.time() < deadline and _session_is_alive(meta):
            time.sleep(0.1)
        if pid and _session_is_alive(meta):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    meta_path.unlink(missing_ok=True)
    sock_path.unlink(missing_ok=True)
    log_path.unlink(missing_ok=True)


def _session_spawn_kwargs() -> dict:
    """Detach the daemon from this process's console.

    ``start_new_session`` is POSIX-only: CPython accepts and silently ignores
    it on Windows, where a console-less child needs creation flags instead.
    Without them closing the terminal takes the session down with it.
    """
    if IS_WINDOWS:
        return {
            "creationflags": (
                subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        }
    return {"start_new_session": True}


def session_start(
    name: str,
    source: str,
    is_stdio: bool,
    auth_headers: list[tuple[str, str]],
    env_vars: dict[str, str],
    transport: str = "auto",
    roots: list[str] | None = None,
):
    """Start a persistent session daemon."""
    _make_private_dir(SESSIONS_DIR)  # it holds session tokens

    # Check if already running
    meta_path = _session_meta_path(name)
    if meta_path.exists():
        meta = _session_read_meta(name)
        if meta is not None and _session_is_alive(meta):
            print(
                f"Session '{name}' is already running (PID {meta.get('pid', '?')})",
                file=sys.stderr,
            )
            sys.exit(1)
        # Stale session — clean up
        meta_path.unlink(missing_ok=True)
        _session_sock_path(name).unlink(missing_ok=True)

    # Spawn daemon
    daemon_config = json.dumps(
        {
            "name": name,
            "source": source,
            "is_stdio": is_stdio,
            "auth_headers": auth_headers,
            "env_vars": env_vars,
            "transport": transport,
            "roots": list(roots or []),
        }
    )

    log_path = _session_log_path(name)
    # Route both streams to the session log rather than /dev/null: sandboxes
    # that deny opening /dev/null (agent runners, hardened containers) would
    # otherwise fail the spawn with PermissionError before the daemon starts.
    # Popen resolves DEVNULL by opening /dev/null in this process.
    with open(log_path, "a") as log_file:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import sys; config = sys.stdin.read(); "
                    "import mcp2cli; mcp2cli._run_session_daemon(config)"
                ),
            ],
            **_session_spawn_kwargs(),
            stdout=log_file,
            stderr=log_file,
            stdin=subprocess.PIPE,
        )
    # Keep resolved headers, environment values and source URLs out of argv.
    # Read before importing mcp2cli so a large config cannot block our write
    # during slow imports, before the startup timeout below takes effect.
    # Closing the pipe completes the daemon's read and releases our descriptor.
    if proc.stdin is not None:
        # An early exit can break either write or close; report it below.
        with suppress(BrokenPipeError), proc.stdin:
            proc.stdin.write(daemon_config.encode("utf-8"))

    # Wait until the daemon publishes its endpoint. A file check replaces the
    # old ".sock appeared" probe, which only ever existed on POSIX.
    deadline = time.time() + 15
    while time.time() < deadline:
        meta = _session_read_meta(name)
        if _session_endpoint(meta) is not None:
            # The daemon reports its own PID; on Windows `sys.executable` can
            # be a venv launcher whose PID is not the interpreter's.
            print(f"Session '{name}' started (PID {meta.get('pid', proc.pid)})")
            return
        if proc.poll() is not None:
            print(
                f"Error: session daemon exited with code {proc.returncode}",
                file=sys.stderr,
            )
            sys.exit(1)
        time.sleep(0.1)

    print("Error: session daemon did not start in time", file=sys.stderr)
    proc.kill()
    sys.exit(1)


def _extract_content_parts(content_list, *, attrs=("text", "data")) -> str:
    """Extract text/data/blob from MCP content objects, joined by newline.

    ``resource_link`` blocks carry neither ``text`` nor ``data`` — only
    ``uri``/``name`` — so they used to be dropped silently. Render them as
    ``name: uri`` (or just the URI) instead.
    """
    parts = []
    for content in content_list:
        is_mapping = isinstance(content, dict)
        for attr in attrs:
            value = content.get(attr) if is_mapping else getattr(content, attr, None)
            if value is not None:
                parts.append(value)
                break
        else:
            uri = content.get("uri") if is_mapping else getattr(content, "uri", None)
            if uri is not None:
                name = content.get("name") if is_mapping else getattr(content, "name", None)
                parts.append(f"{name}: {uri}" if name else str(uri))
    return "\n".join(parts) if parts else ""


async def _list_all(session, method: str, field: str):
    """Fetch every item of a paginated MCP list call, following `nextCursor`
    until exhausted. Per the MCP spec, tools/list, resources/list,
    resources/templates/list and prompts/list are paginated and page size is
    entirely up to the server, so a single call is not guaranteed to return
    the full set: https://modelcontextprotocol.io/specification/2025-06-18/server/utilities/pagination
    """
    items = []
    cursor = None
    while True:
        result = await _list_page(session, method, cursor)
        items.extend(_mcp_attr(result, field))
        cursor = _mcp_attr(result, "nextCursor")
        if not cursor:
            return items


async def _list_all_tools(session):
    return await _list_all(session, "list_tools", "tools")


async def _list_all_resources(session):
    return await _list_all(session, "list_resources", "resources")


async def _list_all_resource_templates(session):
    return await _list_all(session, "list_resource_templates", "resourceTemplates")


async def _list_all_prompts(session):
    return await _list_all(session, "list_prompts", "prompts")


async def _dispatch_list_tools(session, params):
    tools = await _list_all_tools(session)
    return [tool_definition(t) for t in tools]


async def _dispatch_call_tool(session, params):
    result = await session.call_tool(params["name"], params.get("arguments", {}))
    return _mcp_dump(result)


async def _dispatch_list_resources(session, params):
    resources = await _list_all_resources(session)
    return [
        {
            "name": r.name,
            "uri": str(r.uri),
            "description": r.description or "",
            "mimeType": _mcp_attr(r, "mimeType") or "",
        }
        for r in resources
    ]


async def _dispatch_read_resource(session, params):
    result = await session.read_resource(_resource_uri(params["uri"]))
    return _extract_content_parts(result.contents, attrs=("text", "blob"))


async def _dispatch_list_resource_templates(session, params):
    templates = await _list_all_resource_templates(session)
    return [
        {
            "name": t.name,
            "uriTemplate": str(_mcp_attr(t, "uriTemplate")),
            "description": t.description or "",
            "mimeType": _mcp_attr(t, "mimeType") or "",
        }
        for t in templates
    ]


async def _dispatch_list_prompts(session, params):
    prompts = await _list_all_prompts(session)
    return [
        {
            "name": p.name,
            "description": p.description or "",
            "arguments": [
                {"name": a.name, "description": a.description or "", "required": a.required or False}
                for a in (p.arguments or [])
            ],
        }
        for p in prompts
    ]


async def _dispatch_get_prompt(session, params):
    result = await session.get_prompt(params["name"], params.get("arguments", {}))
    messages = []
    for msg in result.messages:
        content = msg.content
        if hasattr(content, "text"):
            messages.append({"role": msg.role, "content": content.text})
        else:
            messages.append(
                {"role": msg.role, "content": json.dumps(_mcp_dump(content))}
            )
    return {"description": result.description or "", "messages": messages}


async def _dispatch_complete(session, params):
    return await _completion_data(session, params["spec"])


_SESSION_DISPATCH = {
    "list_tools": _dispatch_list_tools,
    "call_tool": _dispatch_call_tool,
    "list_resources": _dispatch_list_resources,
    "read_resource": _dispatch_read_resource,
    "list_resource_templates": _dispatch_list_resource_templates,
    "list_prompts": _dispatch_list_prompts,
    "get_prompt": _dispatch_get_prompt,
    "complete": _dispatch_complete,
}


def _run_session_daemon(config_json: str):
    """Entry point for the session daemon process."""
    config = json.loads(config_json)
    name = config["name"]
    source = config["source"]
    is_stdio = config["is_stdio"]
    auth_headers = [tuple(h) for h in config["auth_headers"]]
    env_vars = config["env_vars"]
    transport = config["transport"]
    roots = config.get("roots", [])

    sock_path = _session_sock_path(name)
    meta_path = _session_meta_path(name)

    import anyio

    async def _dispatch(session, method: str, params: dict):
        """Dispatch a method call to the MCP session."""
        handler = _SESSION_DISPATCH.get(method)
        if handler is None:
            raise ValueError(f"Unknown method: {method}")
        return await handler(session, params)

    async def _daemon():
        from mcp import ClientSession

        async def _run_with_session(session, on_connected=None):
            await session.initialize()
            if on_connected:
                on_connected()

            # Publish metadata only once the endpoint is listening: the
            # starter polls this file, and a client must never be pointed at
            # a port that refuses connections.
            server_sock, endpoint = _session_listen(name)
            token = secrets.token_hex(16)
            _session_write_meta(
                meta_path,
                {
                    "pid": os.getpid(),
                    "source": source,
                    "transport": "stdio" if is_stdio else "http",
                    "created_at": time.time(),
                    "endpoint": endpoint,
                    "token": token,
                    "v": _SESSION_PROTOCOL_VERSION,
                },
            )

            try:
                _shutdown = False

                def _on_sigterm(*_):
                    nonlocal _shutdown
                    _shutdown = True

                # Windows never runs this handler: os.kill() there is
                # TerminateProcess. Shutdown arrives as an RPC instead.
                if not IS_WINDOWS:
                    signal.signal(signal.SIGTERM, _on_sigterm)

                def _blocking_accept():
                    """Accept a connection in a thread (blocks until connection or timeout)."""
                    while not _shutdown:
                        try:
                            return server_sock.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            return None, None
                    return None, None

                def _recv_request(c):
                    data = b""
                    while True:
                        chunk = c.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                        if b"\n" in data:
                            break
                    return data

                # MCP calls still reach the server one at a time, in arrival
                # order, as they always did: stateful servers (a browser, an
                # open transaction) may not cope with overlapping calls. Only
                # ping and shutdown skip this queue.
                dispatch_lock = anyio.Lock()

                async def _handle(conn):
                    nonlocal _shutdown
                    try:
                        conn.settimeout(5)
                        raw = await anyio.to_thread.run_sync(
                            lambda: _recv_request(conn)
                        )
                        line = raw.split(b"\n", 1)[0]
                        if not line:
                            return

                        request = json.loads(line)
                        req_id = request.get("id", 0)
                        method = request.get("method", "")
                        params = request.get("params", {})

                        if not hmac.compare_digest(
                            str(request.get("token", "")), token
                        ):
                            # Anything that can reach a loopback port is not
                            # necessarily the user who started the session.
                            response = json.dumps(
                                {"id": req_id, "error": "unauthorized"}
                            )
                        elif method == "ping":
                            response = json.dumps(
                                {"id": req_id, "result": {"pong": True}}
                            )
                        elif method == "shutdown":
                            response = json.dumps(
                                {"id": req_id, "result": {"ok": True}}
                            )
                            _shutdown = True
                        else:
                            try:
                                async with dispatch_lock:
                                    resp_data = await _dispatch(
                                        session, method, params
                                    )
                                response = json.dumps(
                                    {"id": req_id, "result": resp_data}
                                )
                            except Exception as e:
                                response = json.dumps(
                                    {"id": req_id, "error": str(e)}
                                )

                        # A tool call can outlast the 5s receive timeout.
                        conn.settimeout(None)
                        payload = (response + "\n").encode()
                        await anyio.to_thread.run_sync(lambda: conn.sendall(payload))
                    except Exception:
                        pass
                    finally:
                        conn.close()

                # Each connection is served in its own task, so a ping (and
                # --session-stop) is answered while a long tool call is still
                # running. Serving them one at a time made a busy daemon look
                # dead, and a restart then orphaned it. Stopping the session
                # cancels a call that is still running.
                async with anyio.create_task_group() as tg:
                    while not _shutdown:
                        conn, _ = await anyio.to_thread.run_sync(_blocking_accept)
                        if conn is None:
                            break
                        tg.start_soon(_handle, conn)
                    tg.cancel_scope.cancel()

            finally:
                server_sock.close()
                sock_path.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)

        if is_stdio:
            from mcp.client.stdio import StdioServerParameters, stdio_client

            parts = split_shell_command(source)
            env = {**os.environ, **env_vars}
            params = StdioServerParameters(command=parts[0], args=parts[1:], env=env)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write, list_roots_callback=_roots_callback(roots)) as session:
                    await _run_with_session(session)
        else:
            headers = dict(auth_headers) if auth_headers else None

            async def _via_streamable(on_connected=None):
                async with _streamable_streams(source, headers=headers) as (
                    read,
                    write,
                ):
                    async with ClientSession(read, write, list_roots_callback=_roots_callback(roots)) as session:
                        await _run_with_session(session, on_connected)

            async def _via_sse():
                from mcp.client.sse import sse_client

                async with sse_client(source, headers=headers) as (read, write):
                    async with ClientSession(read, write, list_roots_callback=_roots_callback(roots)) as session:
                        await _run_with_session(session)

            if transport == "sse":
                await _via_sse()
            elif transport == "streamable":
                await _via_streamable()
            else:
                await _streamable_then_sse(_via_streamable, _via_sse)

    anyio.run(_quiet_windows_resets(_daemon))


def _session_request(name: str, method: str, params: dict | None = None) -> any:
    """Send a request to a session daemon and return the result."""
    meta = _session_read_meta(name)
    if _session_endpoint(meta) is None:
        if meta is not None and _session_is_alive(meta):
            print(
                f"Error: session '{name}' was started by an older mcp2cli. "
                f"Run --session-stop {name} and start it again.",
                file=sys.stderr,
            )
        else:
            print(f"Error: session '{name}' not found", file=sys.stderr)
        sys.exit(1)

    try:
        response = _session_send(meta, method, params)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Error: session '{name}' is not reachable: {exc}", file=sys.stderr)
        sys.exit(1)

    if "error" in response:
        print(f"Error: {response['error']}", file=sys.stderr)
        sys.exit(1)
    return response["result"]


# ---------------------------------------------------------------------------
# MCP: argparse integration
# ---------------------------------------------------------------------------


def _fetch_or_cache_mcp_tools(
    key: str,
    ttl: int,
    refresh: bool,
    source: str,
    is_stdio: bool,
    auth_headers: list[tuple[str, str]],
    env_vars: dict[str, str],
    transport: str = "auto",
    oauth_provider: httpx.Auth | None = None,
) -> list[dict]:
    """Load MCP tools from cache or fetch from server, caching the result."""
    if not refresh:
        cached = load_cached(f"{key}_tools", ttl)
        if cached is not None:
            return cached
    tools = _fetch_mcp_tools(
        source, is_stdio, auth_headers, env_vars,
        transport=transport, oauth_provider=oauth_provider,
    )
    save_cache(f"{key}_tools", tools)
    return tools


def _dispatch_mcp_call(
    source: str,
    is_stdio: bool,
    auth_headers: list[tuple[str, str]],
    env_vars: dict[str, str],
    tool_name: str | None,
    arguments: dict | None,
    list_mode: bool,
    pretty: bool,
    raw: bool,
    cache_key: str,
    ttl: int,
    refresh: bool,
    *,
    toon: bool = False,
    transport: str = "auto",
    oauth_provider: httpx.Auth | None = None,
    **extra,
) -> None:
    """Route to run_mcp_stdio or run_mcp_http based on is_stdio."""
    if is_stdio:
        run_mcp_stdio(
            source, env_vars, tool_name, arguments, list_mode,
            pretty, raw, cache_key, ttl, refresh, toon=toon, **extra,
        )
    else:
        run_mcp_http(
            source, auth_headers, tool_name, arguments, list_mode,
            pretty, raw, cache_key, ttl, refresh, toon=toon,
            transport=transport, oauth_provider=oauth_provider, **extra,
        )


def handle_mcp(
    source: str,
    is_stdio: bool,
    auth_headers: list[tuple[str, str]],
    env_vars: dict[str, str],
    remaining: list[str],
    list_mode: bool,
    pretty: bool,
    raw: bool,
    cache_key_override: str | None,
    ttl: int,
    refresh: bool,
    toon: bool = False,
    transport: str = "auto",
    oauth_provider: httpx.Auth | None = None,
    resource_action: str | None = None,
    resource_uri: str | None = None,
    prompt_action: str | None = None,
    prompt_name: str | None = None,
    prompt_arguments: dict | None = None,
    complete_spec: str | None = None,
    search_pattern: str | None = None,
    bake_config: BakeConfig | None = None,
    head: int | None = None,
    verbose: bool = False,
    sort_mode: str | None = None,
    top: int | None = None,
    compact: bool = False,
    json_output: bool = False,
    schema_tool: str | None = None,
):
    # Build a config dict for cache key generation (future-proof)
    config_for_cache = {
        'source': source,
        'auth_headers': auth_headers,
        'transport': transport,
        'env_vars': env_vars,
        'is_stdio': is_stdio,
        # Bumped when the cached tool payload gains fields: entries written by
        # an older mcp2cli hold only name/description/inputSchema, and reusing
        # one would make --schema silently drop outputSchema and annotations.
        'tool_payload_version': 2,
    }

    key = cache_key_override or cache_key_for(config_for_cache)
    src_hash = _source_hash_for(source)

    # --schema TOOL prints one raw tool definition and stops; it bypasses
    # --list and subcommand dispatch entirely.
    if schema_tool:
        print_tool_schema(
            _fetch_or_cache_mcp_tools(
                key, ttl, refresh, source, is_stdio, auth_headers, env_vars,
                transport=transport, oauth_provider=oauth_provider,
            ),
            schema_tool,
            pretty=pretty,
        )
        return

    # Resource/prompt/completion operations skip the tool flow entirely
    if resource_action or prompt_action or complete_spec:
        extra = dict(
            resource_action=resource_action,
            resource_uri=resource_uri,
            prompt_action=prompt_action,
            prompt_name=prompt_name,
            prompt_arguments=prompt_arguments,
            complete_spec=complete_spec,
            head=head,
            json_output=json_output,
        )
        _dispatch_mcp_call(
            source, is_stdio, auth_headers, env_vars,
            None, None, False, pretty, raw, key, ttl, refresh,
            toon=toon, transport=transport, oauth_provider=oauth_provider,
            **extra,
        )
        return

    list_kwargs = dict(
        verbose=verbose, compact=compact,
        source_hash=src_hash, sort_mode=sort_mode, top=top,
        json_output=json_output, pretty=pretty,
    )

    if list_mode:
        if bake_config and (bake_config.include or bake_config.exclude or bake_config.methods):
            # Fetch tools, filter, then list -- don't delegate to unfiltered path
            tools = _fetch_or_cache_mcp_tools(
                key, ttl, refresh, source, is_stdio, auth_headers, env_vars,
                transport=transport, oauth_provider=oauth_provider,
            )
            commands = extract_mcp_commands(tools)
            commands = filter_commands(
                commands, bake_config.include, bake_config.exclude, bake_config.methods,
            )
            if not compact and not json_output:
                print("\nAvailable tools:")
            list_mcp_commands(commands, **list_kwargs)
            return
        _dispatch_mcp_call(
            source, is_stdio, auth_headers, env_vars,
            None, None, True, pretty, raw, key, ttl, refresh,
            toon=toon, transport=transport, oauth_provider=oauth_provider,
            search_pattern=search_pattern,
            verbose=verbose,
            sort_mode=sort_mode, top=top, compact=compact,
            source_hash=src_hash,
            json_output=json_output,
        )
        return

    # We need tool list to build argparse, try cache first
    tools = _fetch_or_cache_mcp_tools(
        key, ttl, refresh, source, is_stdio, auth_headers, env_vars,
        transport=transport, oauth_provider=oauth_provider,
    )

    commands = extract_mcp_commands(tools)
    if bake_config:
        commands = filter_commands(
            commands, bake_config.include, bake_config.exclude, bake_config.methods,
        )

    if not remaining:
        if not compact and not json_output:
            print("Available tools:")
        list_mcp_commands(commands, **list_kwargs)
        if not compact and not json_output:
            print("\nUse --list for the same output, or provide a subcommand.")
        return

    pre = argparse.ArgumentParser(add_help=False)
    prog, description = _parser_branding(bake_config)
    parser = build_argparse(
        commands, pre, prog=prog, description=description, schema_flag=True,
    )
    args = parser.parse_args(remaining)

    if not hasattr(args, "_cmd"):
        parser.print_help()
        sys.exit(1)

    cmd: CommandDef = args._cmd

    if getattr(args, "_print_schema", False) is True:
        print_tool_schema(tools, cmd.tool_name or cmd.name, pretty=pretty)
        return

    arguments = resolve_json_input(args, cmd, "MCP tool arguments")
    if arguments is None:
        arguments = {}
        for p in cmd.params:
            val = getattr(args, _param_dest(p), None)
            if val is not None:
                arguments[p.original_name] = coerce_value(val, p.schema)

    _dispatch_mcp_call(
        source, is_stdio, auth_headers, env_vars,
        cmd.tool_name, arguments, False, pretty, raw, key, ttl, refresh,
        toon=toon, transport=transport, oauth_provider=oauth_provider,
        json_output=json_output,
    )

    # Record usage after successful execution
    record_usage(src_hash, cmd.tool_name or cmd.name)


def _fetch_mcp_tools(
    source: str,
    is_stdio: bool,
    auth_headers: list[tuple[str, str]],
    env_vars: dict[str, str],
    transport: str = "auto",
    oauth_provider: httpx.Auth | None = None,
) -> list[dict]:
    tools_result: list[dict] = []

    async def _extract_tools(session):
        all_tools = await _list_all_tools(session)
        tools_result.extend(tool_definition(t) for t in all_tools)

    async def _run():
        nonlocal tools_result

        if is_stdio:
            from mcp import ClientSession
            from mcp.client.stdio import StdioServerParameters, stdio_client

            parts = split_shell_command(source)
            env = {**os.environ, **env_vars}
            params = StdioServerParameters(command=parts[0], args=parts[1:], env=env)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write, list_roots_callback=_roots_callback()) as session:
                    await session.initialize()
                    await _extract_tools(session)
        else:
            from mcp import ClientSession

            headers = dict(auth_headers) if auth_headers else None

            async def _via_streamable(on_connected=None):
                async with _streamable_streams(
                    source, headers=headers, auth=oauth_provider
                ) as (read, write):
                    async with ClientSession(read, write, list_roots_callback=_roots_callback()) as session:
                        await session.initialize()
                        if on_connected:
                            on_connected()
                        await _extract_tools(session)

            async def _via_sse():
                from mcp.client.sse import sse_client

                async with sse_client(source, headers=headers, auth=oauth_provider) as (
                    read,
                    write,
                ):
                    async with ClientSession(read, write, list_roots_callback=_roots_callback()) as session:
                        await session.initialize()
                        await _extract_tools(session)

            if transport == "sse":
                await _via_sse()
            elif transport == "streamable":
                await _via_streamable()
            else:  # auto
                await _streamable_then_sse(_via_streamable, _via_sse)

    _run_mcp_clean(_run, source)
    return tools_result


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def _split_at_subcommand(
    argv: list[str], pre_parser: argparse.ArgumentParser
) -> tuple[list[str], list[str]]:
    """Split *argv* into ``(global_args, tool_args)`` at the subcommand boundary.

    Walks *argv* consuming only tokens that belong to the global pre-parser
    (options it defines and their values).  The first positional token that is
    **not** a value of a preceding option is treated as the subcommand name;
    everything from that point onward is returned as *tool_args* so that the
    tool sub-parser can handle them — even when a tool parameter shares the
    same name as a global option (e.g. ``--env``).
    """
    value_options: set[str] = set()
    bool_options: set[str] = set()
    for action in pre_parser._actions:
        if not action.option_strings:
            continue
        if action.nargs == 0:
            bool_options.update(action.option_strings)
        else:
            value_options.update(action.option_strings)

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            # Explicit separator: everything after belongs to the tool.
            return argv[:i], argv[i + 1 :]
        if arg.startswith("-"):
            if arg.startswith("--") and "=" in arg:
                i += 1  # --option=value  (single token)
            elif arg in value_options:
                i += 2  # --option value  (consumes next token)
            elif arg in bool_options:
                i += 1  # --flag
            else:
                i += 1  # unknown option — keep in global portion
        else:
            # First positional token = subcommand boundary
            return argv[:i], argv[i:]
    return argv, []


def main():
    _ensure_utf8_output()
    try:
        if len(sys.argv) > 1:
            first = sys.argv[1]
            if first == "bake":
                _handle_bake(sys.argv[2:])
                return
            if first.startswith("@"):
                _run_baked(first[1:], sys.argv[2:])
                return
        _main_impl(sys.argv[1:])
    except OAuthLoginRequiredError as err:
        # OpenAPI and GraphQL requests raise it outside _run_clean.
        _exit_login_required(err)


def _build_main_parser() -> argparse.ArgumentParser:
    """Build the global ArgumentParser for _main_impl."""
    pre = argparse.ArgumentParser(
        add_help=False,
        allow_abbrev=False,
        epilog=(
            "subcommands:\n"
            "  bake                Manage baked tool configurations\n"
            "                      (create, list, show, remove, update, install)\n"
            "  @<name>             Run a previously baked tool\n"
            "\n"
            "Run 'mcp2cli bake --help' for bake subcommand details."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pre.add_argument("--spec", default=None, help="OpenAPI spec URL or file path")
    pre.add_argument("--mcp", default=None, help="MCP server URL (HTTP/SSE)")
    pre.add_argument("--mcp-stdio", default=None, help="MCP server command (stdio)")
    pre.add_argument("--graphql", default=None, help="GraphQL endpoint URL")
    pre.add_argument(
        "--auth-header",
        action="append",
        default=[],
        help="HTTP header as Name:Value (repeatable). Value supports env:VAR and file:/path prefixes",
    )
    pre.add_argument("--base-url", default=None, help="Override base URL from spec")
    pre.add_argument("--cache-key", default=None, help="Custom cache key")
    pre.add_argument(
        "--cache-ttl", type=int, default=DEFAULT_CACHE_TTL, help="Cache TTL in seconds"
    )
    pre.add_argument("--refresh", action="store_true", help="Force re-fetch spec")
    pre.add_argument(
        "--list",
        action="store_true",
        dest="list_commands",
        help="List available subcommands",
    )
    pre.add_argument(
        "--search",
        default=None,
        dest="search_pattern",
        metavar="PATTERN",
        help="Search tools by name or description (case-insensitive substring match)",
    )
    pre.add_argument(
        "--schema",
        default=None,
        dest="schema_tool",
        metavar="TOOL",
        help=(
            "Print one MCP tool's raw definition (inputSchema and, when the "
            "server declares one, outputSchema), with the server's own naming "
            "preserved. Takes a wire name or the kebab-case name shown by --list. "
            "May also be given after the tool name."
        ),
    )
    pre.add_argument(
        "--verbose",
        action="store_true",
        dest="verbose",
        help="Show full tool descriptions in --list output, wrapped to terminal width (default: truncated with ...)",
    )
    pre.add_argument(
        "--sort",
        choices=["usage", "recent", "alpha", "default"],
        default=None,
        dest="sort_mode",
        help=(
            "Sort order for --list output. 'usage' sorts by call frequency, "
            "'recent' by last-used time, 'alpha' alphabetically, 'default' keeps "
            "insertion order. When omitted, defaults to 'usage' if usage data "
            "exists, otherwise 'default'."
        ),
    )
    pre.add_argument(
        "--top",
        type=int,
        default=None,
        metavar="N",
        help="Show only the top N tools in --list output (useful for LLM agents)",
    )
    pre.add_argument(
        "--compact",
        action="store_true",
        help="Space-separated tool names only, no descriptions (~2 tokens/tool)",
    )
    pre.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    pre.add_argument("--raw", action="store_true", help="Print raw response body")
    pre.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help=(
            "Force valid JSON output for every command. --list emits a JSON array of "
            "commands; MCP tool calls emit the full result envelope including "
            "structuredContent and isError. Takes precedence over --raw and --toon."
        ),
    )
    pre.add_argument(
        "--toon",
        action="store_true",
        help=(
            "Encode output as TOON (Token-Oriented Object Notation) instead of JSON. "
            "TOON is 40-60%% more token-efficient for uniform arrays (e.g. list-tags, "
            "list-users) and 15-20%% for semi-uniform data. Best for LLM consumption "
            "of large result sets. Requires @toon-format/cli (npm install -g @toon-format/cli)."
        ),
    )
    pre.add_argument(
        "--head",
        type=int,
        default=None,
        metavar="N",
        help="Limit output to first N records (arrays) or N lines (text)",
    )
    pre.add_argument(
        "--fields",
        default=None,
        help="Override auto-generated GraphQL selection set fields (e.g. 'id name email')",
    )
    pre.add_argument(
        "--transport",
        choices=["auto", "sse", "streamable"],
        default="auto",
        help="MCP HTTP transport: 'auto' tries streamable then SSE, 'sse' skips streamable, 'streamable' skips SSE fallback",
    )
    pre.add_argument(
        "--env",
        action="append",
        default=[],
        help="Environment variable KEY=VALUE for MCP stdio (repeatable)",
    )
    pre.add_argument(
        "--root",
        action="append",
        default=[],
        metavar="PATH|FILE_URI",
        help=(
            "Expose a filesystem path or file:// URI to the server (repeatable). "
            "Workspace-scoped servers request these via roots/list."
        ),
    )
    pre.add_argument(
        "--complete",
        default=None,
        metavar="REF:ARG=PREFIX",
        help=(
            "Ask the server to complete an argument value, e.g. "
            "--complete 'my-prompt:city=San'. REF is a prompt name, or a "
            "resource URI template when it contains '://'."
        ),
    )
    pre.add_argument(
        "--oauth",
        action="store_true",
        help="Enable OAuth authentication (authorization code + PKCE flow)",
    )
    pre.add_argument(
        "--oauth-client-id",
        default=None,
        help="OAuth client ID — supports env:VAR and file:/path prefixes",
    )
    pre.add_argument(
        "--oauth-client-secret",
        default=None,
        help="OAuth client secret — supports env:VAR and file:/path prefixes",
    )
    pre.add_argument(
        "--oauth-client-name",
        default="mcp2cli",
        help="Client name sent during OAuth Dynamic Client Registration (default: mcp2cli). "
             "Some servers require a specific client name for DCR to succeed.",
    )
    pre.add_argument(
        "--oauth-scope",
        default=None,
        help="OAuth scope(s) to request",
    )
    pre.add_argument(
        "--oauth-redirect-uri",
        default=None,
        metavar="URI",
        help="Full redirect URI for the OAuth callback (e.g. http://localhost:3334/oauth/callback). "
             "Overrides the default http://127.0.0.1:<random-port>/callback.",
    )
    pre.add_argument(
        "--oauth-flow",
        choices=["auto", "authorization_code", "client_credentials"],
        default="auto",
        help=(
            "OAuth flow to use. 'auto' (default) picks client_credentials when both "
            "client-id and client-secret are provided, otherwise authorization_code. "
            "Use 'authorization_code' to force the auth code + PKCE flow even with a "
            "client secret (required for confidential-client servers like Slack)."
        ),
    )
    pre.add_argument(
        "--oauth-manual-callback",
        action="store_true",
        help="Don't run a local callback server; print the authorization URL and read "
             "the redirect URL back from stdin. For hosts with no reachable browser, "
             "e.g. a VPS over SSH.",
    )
    pre.add_argument(
        "--auth-login",
        action="store_true",
        help="Log in to the OAuth server now, even without a terminal, and exit. "
             "Without it, a call that is not run from a terminal never opens a "
             "browser: when a login is needed it fails with exit code 3.",
    )
    # Resource flags
    pre.add_argument(
        "--list-resources", action="store_true", help="List available resources"
    )
    pre.add_argument(
        "--list-resource-templates", action="store_true", help="List resource templates"
    )
    pre.add_argument(
        "--read-resource", default=None, metavar="URI", help="Read a resource by URI"
    )
    # Prompt flags
    pre.add_argument(
        "--list-prompts", action="store_true", help="List available prompts"
    )
    pre.add_argument(
        "--get-prompt", default=None, metavar="NAME", help="Get a prompt by name"
    )
    pre.add_argument(
        "--prompt-arg",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Argument for --get-prompt (repeatable)",
    )
    # Session flags
    pre.add_argument(
        "--session-start",
        default=None,
        metavar="NAME",
        help="Start a persistent session daemon",
    )
    pre.add_argument(
        "--session-stop", default=None, metavar="NAME", help="Stop a named session"
    )
    pre.add_argument("--session-list", action="store_true", help="List active sessions")
    pre.add_argument(
        "--session", default=None, metavar="NAME", help="Use an existing session"
    )
    pre.add_argument("--version", action="version", version=f"mcp2cli {__version__}")
    return pre


def _validate_source_modes(pre_args, pre, remaining) -> None:
    """Validate mutual exclusivity of --spec/--mcp/--mcp-stdio/--graphql.

    Exits on validation failure.  Session commands don't require a source.
    """
    needs_source = not (
        pre_args.session_list or pre_args.session_stop or pre_args.session
    )
    modes = [pre_args.spec, pre_args.mcp, pre_args.mcp_stdio, pre_args.graphql]
    active = sum(1 for m in modes if m is not None)
    if needs_source:
        if active == 0:
            pre.print_help()
            if "-h" in remaining or "--help" in remaining:
                sys.exit(0)
            print(
                "\nError: one of --spec, --mcp, --mcp-stdio, or --graphql is required.",
                file=sys.stderr,
            )
            sys.exit(1)
    if active > 1:
        print(
            "Error: --spec, --mcp, --mcp-stdio, and --graphql are mutually exclusive.",
            file=sys.stderr,
        )
        sys.exit(1)


def _oauth_enabled(pre_args) -> bool:
    return bool(
        pre_args.oauth or pre_args.oauth_client_id or pre_args.oauth_client_secret
    )


def _is_interactive(pre_args) -> bool:
    """Whether a login may open a browser or prompt on this invocation.

    Only when asked for explicitly, or when a user is at the terminal: an
    agent, a script or CI could never complete the login, and would wait
    five minutes for a callback before failing.
    """
    return bool(
        pre_args.auth_login
        or pre_args.oauth_manual_callback
        or (sys.stdin.isatty() and sys.stderr.isatty())
    )


def _is_secret_reference(value: str) -> bool:
    """``env:`` and ``file:`` values name where a secret lives; they may be shown."""
    return value.startswith(("env:", "file:"))


def _login_hint(pre_args, bake_name: str | None) -> str:
    """The command that logs in for this invocation's server and client.

    A wrapper sets MCP2CLI_COMMAND to the name it was invoked as, so the hint
    names the command the user actually runs. A literal client secret is
    never echoed.
    """
    wrapper = os.environ.get("MCP2CLI_COMMAND")
    if wrapper:
        return f"{wrapper} --auth-login"
    if bake_name is not None:
        return f"mcp2cli @{bake_name} --auth-login"
    argv = ["mcp2cli"]
    if pre_args.mcp:
        argv += ["--mcp", pre_args.mcp]
    elif pre_args.graphql:
        argv += ["--graphql", pre_args.graphql]
    elif pre_args.spec:
        argv += ["--spec", pre_args.spec]
        if pre_args.base_url:
            argv += ["--base-url", pre_args.base_url]
    argv.append("--oauth")
    if pre_args.oauth_client_id:
        argv += ["--oauth-client-id", pre_args.oauth_client_id]
    secret = pre_args.oauth_client_secret
    if secret:
        if not _is_secret_reference(secret):
            secret = "<client-secret>"
        argv += ["--oauth-client-secret", secret]
    if pre_args.oauth_scope:
        argv += ["--oauth-scope", pre_args.oauth_scope]
    if pre_args.oauth_redirect_uri:
        argv += ["--oauth-redirect-uri", pre_args.oauth_redirect_uri]
    if pre_args.oauth_flow != "auto":
        argv += ["--oauth-flow", pre_args.oauth_flow]
    if pre_args.oauth_manual_callback:
        argv.append("--oauth-manual-callback")
    argv.append("--auth-login")
    return shlex.join(argv)


def _oauth_server_url(pre_args) -> str | None:
    """The URL OAuth discovery starts from for this invocation's source."""
    server_url = pre_args.mcp or pre_args.graphql
    if not server_url and pre_args.spec:
        if pre_args.spec.startswith("http"):
            server_url = pre_args.spec
        else:
            server_url = pre_args.base_url
    return server_url


def _setup_oauth(pre_args, bake_name: str | None = None):
    """Build OAuth provider if --oauth flags are present.

    Returns oauth_provider or None.  Exits on invalid flag combinations.
    """
    if not _oauth_enabled(pre_args):
        return None

    if pre_args.oauth_client_secret and not pre_args.oauth_client_id:
        print(
            "Error: --oauth-client-id is required with --oauth-client-secret",
            file=sys.stderr,
        )
        sys.exit(1)
    if pre_args.mcp_stdio:
        print(
            "Error: OAuth is not supported with --mcp-stdio", file=sys.stderr
        )
        sys.exit(1)
    server_url = _oauth_server_url(pre_args)
    if not server_url:
        print(
            "Error: OAuth requires an HTTP URL (use --base-url with local spec files)",
            file=sys.stderr,
        )
        sys.exit(1)
    client_id = (
        resolve_secret(pre_args.oauth_client_id) if pre_args.oauth_client_id else None
    )
    client_secret = (
        resolve_secret(pre_args.oauth_client_secret)
        if pre_args.oauth_client_secret
        else None
    )
    flow = getattr(pre_args, "oauth_flow", "auto")
    if flow == "client_credentials" and not (client_id and client_secret):
        print(
            "Error: --oauth-flow=client_credentials requires both "
            "--oauth-client-id and --oauth-client-secret",
            file=sys.stderr,
        )
        sys.exit(1)
    return build_oauth_provider(
        server_url,
        client_id=client_id,
        client_secret=client_secret,
        client_name=getattr(pre_args, "oauth_client_name", "mcp2cli"),
        scope=pre_args.oauth_scope,
        redirect_uri=pre_args.oauth_redirect_uri,
        flow=flow,
        manual_callback=getattr(pre_args, "oauth_manual_callback", False),
        interactive=_is_interactive(pre_args),
        login_hint=_login_hint(pre_args, bake_name),
    )


async def _auth_login_probe(provider, url: str) -> None:
    """Send one request through *provider*, so a login happens if one is due,
    and fail unless the server accepted credentials the provider holds.

    A 401 means even a fresh login was refused. For a user's login a token
    must also be stored afterwards: a server that answers without asking for
    authorization (a public URL, a 404/405 routed before auth) or fails with
    a 5xx stored nothing, and the next call would ask for a login again.
    """
    from mcp.client.auth.extensions.client_credentials import (
        ClientCredentialsOAuthProvider,
    )
    from mcp.shared._httpx_utils import create_mcp_http_client

    async with create_mcp_http_client(auth=provider) as client:
        async with client.stream("GET", url) as response:
            status = response.status_code
    prefix = f"login for {url} did not complete: the server"
    if status == 401:
        raise OAuthLoginNotCompletedError(
            f"{prefix} still answered HTTP 401 after authorization; check the "
            "server and the --oauth-* options"
        )
    if isinstance(provider, ClientCredentialsOAuthProvider):
        return
    stored = await provider.context.storage.get_tokens() is not None
    if status >= 500:
        detail = "" if stored else "; nothing was stored"
        raise OAuthLoginNotCompletedError(f"{prefix} answered HTTP {status}{detail}")
    if not stored:
        raise OAuthLoginNotCompletedError(
            f"{prefix} answered HTTP {status} and did not request authorization; "
            "nothing was stored"
        )


def _handle_auth_login(pre_args, bake_name: str | None) -> None:
    """Run --auth-login and exit; a no-op without it."""
    if not pre_args.auth_login:
        return
    if not _oauth_enabled(pre_args):
        print(
            "Error: --auth-login requires --oauth or --oauth-client-id",
            file=sys.stderr,
        )
        sys.exit(1)
    provider = _setup_oauth(pre_args, bake_name)
    url = _oauth_server_url(pre_args)

    async def _login():
        try:
            await _auth_login_probe(provider, url)
        except OAuthLoginNotCompletedError as err:
            print(f"Error: {err}", file=sys.stderr)
            sys.exit(1)

    _run_clean(_login, f"cannot log in to {url}")
    print(f"logged in: {url}", file=sys.stderr)
    sys.exit(0)


def _handle_session_operations(
    pre_args,
    auth_headers: list[tuple[str, str]],
    env_vars: dict[str, str],
    remaining: list[str],
    search_pattern: str | None,
) -> bool:
    """Handle --session-list, --session-stop, --session-start, --session.

    Returns True if a session operation was handled (caller should return).
    """
    if pre_args.session_list:
        sessions = session_list()
        if not sessions:
            print("No active sessions.")
        else:
            for s in sessions:
                status = "alive" if s["alive"] else "dead"
                print(
                    f"  {s['name']:<20} {s['transport']:<8} {status}  PID={s.get('pid', '?')}"
                )
        return True

    if pre_args.session_stop:
        session_stop(pre_args.session_stop)
        print(f"Session '{pre_args.session_stop}' stopped.")
        return True

    if pre_args.session_start:
        if not (pre_args.mcp or pre_args.mcp_stdio):
            print(
                "Error: --session-start requires --mcp or --mcp-stdio", file=sys.stderr
            )
            sys.exit(1)
        source = pre_args.mcp or pre_args.mcp_stdio
        is_stdio = pre_args.mcp_stdio is not None
        session_start(
            pre_args.session_start,
            source,
            is_stdio,
            auth_headers,
            env_vars,
            transport=pre_args.transport,
            roots=_ROOTS,
        )
        return True

    if not pre_args.session:
        return False

    # --- Session client mode ---
    sess_name = pre_args.session
    _sess_out = dict(
        pretty=pre_args.pretty, raw=pre_args.raw, toon=pre_args.toon,
        json_output=pre_args.json_output,
    )
    if pre_args.complete:
        result = _session_request(
            sess_name, "complete", {"spec": pre_args.complete}
        )
        output_result(result, head=pre_args.head, **_sess_out)
        return True

    if pre_args.schema_tool:
        print_tool_schema(
            _session_request(sess_name, "list_tools"),
            pre_args.schema_tool,
            pretty=pre_args.pretty,
        )
        return True


    if pre_args.list_resources:
        result = _session_request(sess_name, "list_resources")
        output_result(result, **_sess_out)
        return True
    if pre_args.list_resource_templates:
        result = _session_request(sess_name, "list_resource_templates")
        output_result(result, **_sess_out)
        return True
    if pre_args.read_resource:
        result = _session_request(
            sess_name, "read_resource", {"uri": pre_args.read_resource}
        )
        output_result(result, **_sess_out)
        return True
    if pre_args.list_prompts:
        result = _session_request(sess_name, "list_prompts")
        output_result(result, **_sess_out)
        return True
    if pre_args.get_prompt:
        p_args = {}
        for pa in pre_args.prompt_arg:
            if "=" in pa:
                k, v = pa.split("=", 1)
                p_args[k] = v
        result = _session_request(
            sess_name,
            "get_prompt",
            {"name": pre_args.get_prompt, "arguments": p_args},
        )
        output_result(result, **_sess_out)
        return True
    if pre_args.list_commands:
        result = _session_request(sess_name, "list_tools")
        commands = extract_mcp_commands(result)
        if search_pattern:
            commands = _filter_commands(commands, search_pattern)
            if not commands:
                if pre_args.json_output:
                    list_mcp_commands(
                        commands, verbose=pre_args.verbose,
                        json_output=True, pretty=pre_args.pretty,
                    )
                else:
                    print(f"\nNo tools matching '{search_pattern}'.")
                return True
            if not pre_args.json_output:
                print(f"\nTools matching '{search_pattern}':")
        elif not pre_args.json_output:
            print("\nAvailable tools:")
        list_mcp_commands(
            commands, verbose=pre_args.verbose,
            json_output=pre_args.json_output, pretty=pre_args.pretty,
        )
        return True

    # Tool call via session
    if not remaining:
        result = _session_request(sess_name, "list_tools")
        commands = extract_mcp_commands(result)
        if not pre_args.json_output:
            print("Available tools:")
        list_mcp_commands(
            commands, verbose=pre_args.verbose,
            json_output=pre_args.json_output, pretty=pre_args.pretty,
        )
        if not pre_args.json_output:
            print("\nUse --list for the same output, or provide a subcommand.")
        return True

    tools = _session_request(sess_name, "list_tools")
    commands = extract_mcp_commands(tools)
    pre_for_session = argparse.ArgumentParser(add_help=False)
    parser = build_argparse(commands, pre_for_session, schema_flag=True)
    args = parser.parse_args(remaining)

    if not hasattr(args, "_cmd"):
        parser.print_help()
        sys.exit(1)

    cmd: CommandDef = args._cmd
    if getattr(args, "_print_schema", False) is True:
        print_tool_schema(tools, cmd.tool_name or cmd.name, pretty=pre_args.pretty)
        return True
    arguments = resolve_json_input(
        args, cmd, f"session {sess_name} tool arguments"
    )
    if arguments is None:
        arguments = {}
        for p in cmd.params:
            val = getattr(args, _param_dest(p), None)
            if val is not None:
                arguments[p.original_name] = coerce_value(val, p.schema)

    result = _session_request(
        sess_name, "call_tool", {"name": cmd.tool_name, "arguments": arguments}
    )
    if isinstance(result, dict) and "isError" in result:
        content = result.get("content") or []
        text = _extract_content_parts(content) if isinstance(content, list) else content
        payload = text or result.get("structuredContent") or ""

        if pre_args.json_output:
            output_result(result, **_sess_out)
            if result.get("isError"):
                sys.exit(1)
            return True

        if result.get("isError"):
            error = (
                payload
                if isinstance(payload, str)
                else json.dumps(payload, ensure_ascii=False)
            )
            print(
                f"Error: {error or f'tool {cmd.tool_name!r} reported an error'}",
                file=sys.stderr,
            )
            sys.exit(1)
        result = payload
    output_result(result, **_sess_out)
    return True


def _resolve_resource_prompt_actions(pre_args):
    """Determine resource/prompt actions from parsed args.

    Returns (resource_action, resource_uri, prompt_action, prompt_name, prompt_arguments).
    """
    resource_action = None
    resource_uri = None
    prompt_action = None
    prompt_name = None
    prompt_arguments = None

    if pre_args.list_resources:
        resource_action = "list"
    elif pre_args.list_resource_templates:
        resource_action = "templates"
    elif pre_args.read_resource:
        resource_action = "read"
        resource_uri = pre_args.read_resource

    if pre_args.list_prompts:
        prompt_action = "list"
    elif pre_args.get_prompt:
        prompt_action = "get"
        prompt_name = pre_args.get_prompt
        prompt_arguments = {}
        for pa in pre_args.prompt_arg:
            if "=" in pa:
                k, v = pa.split("=", 1)
                prompt_arguments[k] = v

    return resource_action, resource_uri, prompt_action, prompt_name, prompt_arguments


def _openapi_server_url(server: dict) -> str:
    """A server object's URL with each ``{variable}`` set to its default.

    OpenAPI requires every server variable to declare a default, so a URL
    such as ``https://{region}.example.com/{basePath}`` is usable as-is.
    """
    url = server.get("url", "")
    variables = server.get("variables")
    if not isinstance(variables, dict):
        variables = {}

    def substitute(match):
        name = match.group(1)
        variable = variables.get(name)
        if isinstance(variable, dict) and "default" in variable:
            return str(variable["default"])
        print(
            f"Error: server URL {url!r} uses {{{name}}}, which has no default. "
            "Use --base-url.",
            file=sys.stderr,
        )
        sys.exit(1)

    return re.sub(r"\{([^{}]+)\}", substitute, url)


def _handle_openapi_mode(
    pre_args,
    pre: argparse.ArgumentParser,
    remaining: list[str],
    auth_headers: list[tuple[str, str]],
    search_pattern: str | None,
    bake_config: BakeConfig | None,
    oauth_provider: "httpx.Auth | None" = None,
) -> None:
    """Execute OpenAPI mode: load spec, build parser, execute."""
    src_hash = _source_hash_for(pre_args.spec)
    spec = load_openapi_spec(
        pre_args.spec,
        auth_headers,
        pre_args.cache_key,
        pre_args.cache_ttl,
        pre_args.refresh,
        oauth_provider=oauth_provider,
    )
    commands = extract_openapi_commands(spec)
    if bake_config:
        commands = filter_commands(
            commands, bake_config.include, bake_config.exclude, bake_config.methods,
        )

    list_kwargs = dict(
        verbose=pre_args.verbose, compact=pre_args.compact,
        source_hash=src_hash, sort_mode=pre_args.sort_mode, top=pre_args.top,
        json_output=pre_args.json_output, pretty=pre_args.pretty,
    )

    if pre_args.list_commands:
        if search_pattern:
            commands = _filter_commands(commands, search_pattern)
            if not commands:
                if not pre_args.json_output:
                    print(f"\nNo tools matching '{search_pattern}'.")
                else:
                    list_openapi_commands(commands, **list_kwargs)
                return
            if not pre_args.compact and not pre_args.json_output:
                print(f"\nTools matching '{search_pattern}':")
        list_openapi_commands(commands, **list_kwargs)
        return

    if not remaining:
        pre.print_help()
        print("\nUse --list to see all available commands.")
        sys.exit(1)

    # Determine base URL
    base_url = pre_args.base_url
    if not base_url:
        servers = spec.get("servers", [])
        if servers and isinstance(servers[0], dict):
            base_url = _openapi_server_url(servers[0])
        # If base_url is relative or empty, derive from spec source
        if not base_url or not base_url.startswith("http"):
            if pre_args.spec and pre_args.spec.startswith("http"):
                from urllib.parse import urlparse

                parsed = urlparse(pre_args.spec)
                origin = f"{parsed.scheme}://{parsed.netloc}"
                if base_url and not base_url.startswith("http"):
                    base_url = origin + base_url
                else:
                    base_url = origin
            else:
                # No server URL, or a relative one with no origin to resolve
                # it against, because the spec came from a local file.
                print(
                    "Error: cannot determine base URL. Use --base-url.", file=sys.stderr
                )
                sys.exit(1)

    prog, description = _parser_branding(bake_config)
    parser = build_argparse(commands, pre, prog=prog, description=description)
    args = parser.parse_args(remaining)

    if not hasattr(args, "_cmd"):
        parser.print_help()
        sys.exit(1)

    cmd: CommandDef = args._cmd
    execute_openapi(
        args, cmd, base_url, auth_headers,
        pre_args.pretty, pre_args.raw, toon=pre_args.toon,
        oauth_provider=oauth_provider, head=pre_args.head,
        json_output=pre_args.json_output,
    )

    # Record usage after successful execution
    record_usage(src_hash, cmd.tool_name or cmd.graphql_field_name or cmd.name)


def _main_impl(argv: list[str], bake_config: BakeConfig | None = None):
    pre = _build_main_parser()

    # Split argv at the subcommand boundary so that tool parameters whose
    # names collide with global options (e.g. --env, --refresh) are not
    # silently consumed by the pre-parser.  See GH #15.
    global_argv, tool_argv = _split_at_subcommand(argv, pre)
    pre_args, leftover = pre.parse_known_args(global_argv)
    remaining = leftover + tool_argv

    try:
        _ROOTS[:] = [_normalize_root(raw) for raw in pre_args.root]
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    # --search implies --list
    search_pattern = pre_args.search_pattern
    if search_pattern:
        pre_args.list_commands = True

    # Parse auth headers (values support env: and file: prefixes)
    auth_headers = _parse_kv_list(
        pre_args.auth_header, ":", "auth header", resolve_values=True
    )
    env_vars = dict(_parse_kv_list(pre_args.env, "=", "env"))

    _validate_source_modes(pre_args, pre, remaining)
    if pre_args.schema_tool and not (
        pre_args.mcp or pre_args.mcp_stdio or pre_args.session
    ):
        print(
            "Error: --schema is only supported for MCP sources "
            "(--mcp, --mcp-stdio, or --session).",
            file=sys.stderr,
        )
        sys.exit(1)
    bake_name = bake_config.prog if bake_config is not None else None
    _handle_auth_login(pre_args, bake_name)
    oauth_provider = _setup_oauth(pre_args, bake_name)

    if _handle_session_operations(
        pre_args, auth_headers, env_vars, remaining, search_pattern
    ):
        return

    resource_action, resource_uri, prompt_action, prompt_name, prompt_arguments = (
        _resolve_resource_prompt_actions(pre_args)
    )

    # --- GraphQL mode ---
    if pre_args.graphql:
        handle_graphql(
            pre_args.graphql,
            auth_headers,
            remaining,
            pre_args.list_commands,
            pre_args.pretty,
            pre_args.raw,
            pre_args.cache_key,
            pre_args.cache_ttl,
            pre_args.refresh,
            toon=pre_args.toon,
            fields_override=pre_args.fields,
            oauth_provider=oauth_provider,
            head=pre_args.head,
            verbose=pre_args.verbose,
            sort_mode=pre_args.sort_mode,
            top=pre_args.top,
            compact=pre_args.compact,
            json_output=pre_args.json_output,
        )
        return

    # --- MCP modes ---
    if pre_args.mcp or pre_args.mcp_stdio:
        source = pre_args.mcp or pre_args.mcp_stdio
        is_stdio = pre_args.mcp_stdio is not None
        handle_mcp(
            source,
            is_stdio,
            auth_headers,
            env_vars,
            remaining,
            pre_args.list_commands,
            pre_args.pretty,
            pre_args.raw,
            pre_args.cache_key,
            pre_args.cache_ttl,
            pre_args.refresh,
            toon=pre_args.toon,
            transport=pre_args.transport,
            oauth_provider=oauth_provider,
            resource_action=resource_action,
            resource_uri=resource_uri,
            prompt_action=prompt_action,
            prompt_name=prompt_name,
            prompt_arguments=prompt_arguments,
            complete_spec=pre_args.complete,
            search_pattern=search_pattern,
            bake_config=bake_config,
            head=pre_args.head,
            verbose=pre_args.verbose,
            sort_mode=pre_args.sort_mode,
            top=pre_args.top,
            compact=pre_args.compact,
            json_output=pre_args.json_output,
            schema_tool=pre_args.schema_tool,
        )
        return

    # --- OpenAPI mode ---
    _handle_openapi_mode(
        pre_args, pre, remaining, auth_headers, search_pattern, bake_config,
        oauth_provider=oauth_provider,
    )


if __name__ == "__main__":
    main()
