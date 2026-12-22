"""Minimal MCP server for testing — Streamable HTTP over stdlib http.server.

Uses the shared JSON-RPC handler in `_mcp_fixture`.

This is deliberately **POST-only**: `GET` on the endpoint returns 405, which is
what a server that does not offer a server-to-client stream is supposed to do,
and matches the real-world gateways reported in #68/#74. Exercising that shape
here keeps us honest about whether the client actually needs the GET handshake.

Prints `PORT=<n>` on stdout once bound, so the test fixture can find it.
"""

import base64
import json
import socket
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from _mcp_fixture import HEADER_MISMATCH, MODERN_PROTOCOL, UNSUPPORTED_PROTOCOL_VERSION, handle, modern

NAME_PARAMS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}


def _decode_header(value: str) -> str:
    if value.startswith("=?base64?") and value.endswith("?="):
        return base64.b64decode(value[9:-2]).decode()
    return value


def _header_mismatch(headers, message: dict) -> str | None:
    if message.get("method") == "initialize":
        return None
    if headers.get("Mcp-Session-Id"):
        return "Mcp-Session-Id"
    if headers.get("MCP-Protocol-Version") != MODERN_PROTOCOL:
        return "MCP-Protocol-Version"
    if headers.get("Mcp-Method") != message.get("method"):
        return "Mcp-Method"
    field = NAME_PARAMS.get(message.get("method"))
    if field and _decode_header(headers.get("Mcp-Name", "")) != (message.get("params") or {}).get(field):
        return "Mcp-Name"
    return None

ENDPOINT = "/mcp"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    session_id = None

    def _send(self, status: int, body: bytes = b"", content_type: str | None = None, extra=()):
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self):
        if self.path.split("?")[0] != ENDPOINT:
            self._send(404)
            return

        length = int(self.headers.get("Content-Length") or 0)
        try:
            message = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._send(400)
            return

        if modern() and isinstance(message, dict) and "id" in message:
            mismatch = _header_mismatch(self.headers, message)
            if mismatch:
                error = {"code": HEADER_MISMATCH, "message": f"Header mismatch: {mismatch}"}
                body = {"jsonrpc": "2.0", "id": message["id"], "error": error}
                self._send(400, json.dumps(body).encode(), "application/json")
                return
            response = handle(message)
            refused = (response.get("error") or {}).get("code") == UNSUPPORTED_PROTOCOL_VERSION
            self._send(400 if refused else 200, json.dumps(response).encode(), "application/json")
            return

        # A batch is a JSON array; a single message is an object.
        batch = message if isinstance(message, list) else [message]
        responses = [r for r in (handle(m) for m in batch) if r is not None]

        extra = []
        if any(m.get("method") == "initialize" for m in batch):
            Handler.session_id = uuid.uuid4().hex
        if Handler.session_id:
            extra.append(("Mcp-Session-Id", Handler.session_id))

        if not responses:
            # Notifications only -- nothing to answer.
            self._send(202, extra=extra)
            return

        payload = responses[0] if not isinstance(message, list) else responses
        self._send(
            200,
            json.dumps(payload).encode(),
            "application/json",
            extra,
        )

    def do_GET(self):
        # POST-only server: no server-to-client stream on offer.
        self._send(405, b"", None, [("Allow", "POST, DELETE")])

    def do_DELETE(self):
        Handler.session_id = None
        self._send(200)

    def log_message(self, fmt, *args):
        pass  # keep test output clean


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> None:
    port = find_free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"PORT={port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
