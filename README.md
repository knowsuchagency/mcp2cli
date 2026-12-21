<p align="center">
  <img src="https://raw.githubusercontent.com/knowsuchagency/mcp2cli/main/assets/hero.png" alt="mcp2cli — one CLI for every API" width="700">
</p>

<h1 align="center">mcp2cli</h1>

<p align="center">
  Turn any MCP server, OpenAPI spec, or GraphQL endpoint into a CLI — at runtime, with zero codegen.<br>
  <strong>Save 96–99% of the tokens wasted on tool schemas every turn.</strong><br><br>
  <a href="https://www.orangecountyai.com/blog/mcp2cli-one-cli-for-every-api-zero-wasted-tokens"><strong>Read the full writeup →</strong></a>
</p>

## Install

```bash
pip install mcp2cli

# Run directly without installing
uvx mcp2cli --help

# Or install globally
uv tool install mcp2cli
```

Version 4 ships a native Go executable in platform-specific Python wheels. No Go compiler or Python packages are required to run the installed CLI. `python -m mcp2cli` launches the same executable. The previous Python implementation is retained as a test reference, not installed as a library.

Prebuilt targets: Linux (glibc 2.17+ or musl 1.2+), macOS 12+, and Windows, each on x86-64 and ARM64.

## Gateway CLI comparison

`ports/go` is the full CLI. `ports/rust` and `ports/effect` ([Effect](https://effect.website/) + [Alchemy Domain CLI](https://alchemy.run/domain/cli/)) are comparison implementations limited to MCP Streamable HTTP. The benchmark requests fresh discovery for each invocation.

Build on Linux from the repository root with a C compiler, Go, Cargo and [Bun 1.5](https://bun.com/blog/bun-v1.5). `BUN=/path/to/bun` selects a specific compiler. `build/jit` is a standalone `bun build --compile` bundle; `build/aot` uses `bun compile` to generate machine code. Both use `--trim`.

```sh
ports/build.sh
python3 ports/contract.py

# Set MCP_URL and TOKEN in the environment rather than putting secrets in argv.
build/go --mcp env:MCP_URL --auth-header X-API-Key:env:TOKEN --list --json --compact
build/rust --mcp env:MCP_URL --auth-header X-API-Key:env:TOKEN --schema search
build/aot --mcp env:MCP_URL --auth-header X-API-Key:env:TOKEN --json search --query example
```

Use only trusted endpoints and HTTPS outside loopback. The clients do not follow redirects. Tool descriptions and results are untrusted server output.

To reproduce the live comparison on Linux, use a trusted Lasso `.omp/.mcp.json` with local `mailcal` and `automation` entries. No mailbox contents or workflows are requested. The harness reads tool names, the `dagu_read` schema and Dagu's reference index. It doesn't print gateway URLs, headers or payloads.

```sh
UV_PROJECT_ENVIRONMENT=build/reference uv sync --python 3.12 --frozen --group test --no-editable
python3 ports/compare.py --config .omp/.mcp.json --rounds 5
```

Each workload gets one excluded warmup per client and a shuffled order each round. The harness checks results and reports medians for elapsed time, process CPU and peak RSS (`wait4`), excluding gateway resource use. Each invocation has a fresh home and cache; the OS file cache and upstream connections may be warm. Python uses its normal SDK and cache writes; on a fresh tool call it reconnects after discovery. This measures end-to-end CLI behavior, not language speed in isolation.

## AI Agent Skill

mcp2cli ships with an installable [skill](https://skills.sh) that teaches AI coding agents (Claude Code, Cursor, Codex) how to use it. Once installed, your agent can discover and call any MCP server or OpenAPI endpoint — and even generate new skills from APIs.

```bash
npx skills add knowsuchagency/mcp2cli --skill mcp2cli
```

After installing, try prompts like:
- `mcp2cli --mcp https://mcp.example.com/sse` — interact with an MCP server
- `mcp2cli create a skill for https://api.example.com/openapi.json` — generate a skill from an API

## Usage

### MCP HTTP/SSE mode

```bash
# Connect to an MCP server over HTTP
mcp2cli --mcp https://mcp.example.com/sse --list

# Call a tool
mcp2cli --mcp https://mcp.example.com/sse search --query "test"

# With auth header
mcp2cli --mcp https://mcp.example.com/sse --auth-header "x-api-key:sk-..." \
  query --sql "SELECT 1"

# Force a specific transport (skip streamable HTTP fallback dance)
mcp2cli --mcp https://mcp.example.com/sse --transport sse --list

# Search tools by name or description (case-insensitive substring match)
mcp2cli --mcp https://mcp.example.com/sse --search "task"
```

`--search` implies `--list` and works across all modes (`--mcp`, `--spec`, `--graphql`, `--mcp-stdio`).

### OAuth authentication

APIs that require OAuth are supported out of the box — across MCP, OpenAPI, and GraphQL modes.
mcp2cli handles token acquisition, caching, and refresh automatically.

```bash
# Authorization code + PKCE flow (opens browser for login)
mcp2cli --mcp https://mcp.example.com/sse --oauth --list
mcp2cli --spec https://api.example.com/openapi.json --oauth --list
mcp2cli --graphql https://api.example.com/graphql --oauth --list

# Real-world Streamable HTTP + OAuth 2.1 DCR (Kling AI Global & China Mainland)
mcp2cli --mcp https://kling.ai/mcp/plugin --transport streamable --oauth --list
mcp2cli --mcp https://klingai.com/mcp/plugin --transport streamable --oauth --list

# Client credentials flow (machine-to-machine, no browser)
mcp2cli --spec https://api.example.com/openapi.json \
  --oauth-client-id "my-client-id" \
  --oauth-client-secret "my-secret" \
  list-pets

# With specific scopes
mcp2cli --graphql https://api.example.com/graphql --oauth --oauth-scope "read write" users

# Local spec file — use --base-url for OAuth discovery
mcp2cli --spec ./openapi.json --base-url https://api.example.com --oauth --list
```

Tokens are cached in `~/.cache/mcp2cli/oauth/` and refresh automatically when they expire.
Each server URL, client ID and grant type has a separate cache. Dynamic registration has
its own entry. Older caches keyed only by URL cannot reliably identify the client that
received a token, so you may need to sign in once after upgrading.

#### Headless hosts — no browser on the machine running mcp2cli

The default authorization-code flow starts a callback server on `127.0.0.1`, which only
works when the browser runs on the same machine. On a VPS over SSH or in a container,
add `--oauth-manual-callback`: mcp2cli prints the authorization URL instead of opening a
browser, and reads the redirect back from stdin.

```bash
mcp2cli --mcp https://mcp.linear.app/mcp --oauth --oauth-manual-callback --list
```

Open the printed URL in a browser on any machine, authorize, then paste the URL you land
on. That page will fail to load — nothing is listening on the loopback port — which is
expected; only its address matters, because it carries the `code` and `state` parameters.
PKCE and state verification are unchanged, so paste the URL unmodified.

### Secrets from environment or files

Sensitive values (`--auth-header` values, `--oauth-client-id`, `--oauth-client-secret`) support
`env:` and `file:` prefixes to avoid passing secrets as CLI arguments (which are visible in
process listings):

```bash
# Read from environment variable
mcp2cli --mcp https://mcp.example.com/sse \
  --auth-header "Authorization:env:MY_API_TOKEN" \
  --list

# Read from file
mcp2cli --mcp https://mcp.example.com/sse \
  --oauth-client-secret "file:/run/secrets/client_secret" \
  --oauth-client-id "my-client-id" \
  --list

# Works with secret managers that inject env vars
fnox exec -- mcp2cli --mcp https://mcp.example.com/sse \
  --oauth-client-id "env:OAUTH_CLIENT_ID" \
  --oauth-client-secret "env:OAUTH_CLIENT_SECRET" \
  --list
```

### MCP stdio mode

```bash
# List tools from an MCP server
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" --list

# Call a tool
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" \
  read-file --path /tmp/hello.txt

# Or hand the whole argument object over as JSON, no shell pipe needed
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" \
  read-file --req-json '{"path": "/tmp/hello.txt"}'

# Pass environment variables to the server process
mcp2cli --mcp-stdio "node server.js" --env API_KEY=sk-... --env DEBUG=1 \
  search --query "test"
```

### Raw tool definitions (`--schema`)

`--list` shows a token-cheap, flattened view of each tool's parameters. When you
need the exact wire contract — nested objects, `anyOf` branches, `default`,
`outputSchema` — ask for the raw definition instead:

```bash
# Global form: wire name, or the kebab-case name shown by --list
mcp2cli --mcp https://example.com/mcp --schema getUserProfile
mcp2cli --mcp https://example.com/mcp --schema get-user-profile

# After the tool name, including inside a session
mcp2cli --mcp https://example.com/mcp get-user-profile --schema
mcp2cli --session work get-user-profile --schema
```

The output is the server's own `tools/list` entry. Property names such as
`fooBar` stay `fooBar`, and `inputSchema` / `outputSchema` / `annotations` keep
their wire spelling — nothing is renamed or flattened.

Only MCP sources support `--schema`; `--spec` and `--graphql` reject it.

A tool with its own `schema` parameter keeps `--schema` for that parameter, so
use the global form (`--schema TOOL`) to see its definition.

### MCP roots and completion

Expose one or more filesystem roots when a server scopes operations to a
workspace. Paths are converted to `file://` URIs; explicit roots must also use
the `file://` scheme.

```bash
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" \
  --root "$PWD" --root file:///var/shared --list
```

Request prompt-argument or resource-template completions with
`REF:ARG=PREFIX`:

```bash
mcp2cli --mcp https://example.com/mcp \
  --complete "greeting:name=San"
mcp2cli --mcp https://example.com/mcp \
  --complete "file:///docs/{topic}:topic=api"
```

Both options work when starting a persistent session; roots are retained by
the session daemon and completion requests can be sent through `--session`.

### Sessions — reuse one MCP connection

A one-shot call pays for starting the server and running `initialize` every
time. A named session keeps one daemon — and one MCP connection — alive and
routes later calls to it.

```bash
# Start a daemon that owns the connection
mcp2cli --session-start work --mcp-stdio "npx @modelcontextprotocol/server-filesystem ."

# Call tools through it — no reconnect, no re-initialize
mcp2cli --session work --list
mcp2cli --session work read-file --path ./README.md

# Inspect and stop
mcp2cli --session-list
mcp2cli --session-stop work
```

Sessions live under `~/.cache/mcp2cli/sessions` (override with
`MCP2CLI_CACHE_DIR`). The daemon is detached from the shell that started it,
so closing that terminal does not end the session.

How a client reaches the daemon depends on the platform:

| Platform | Transport | Notes |
|---|---|---|
| macOS, Linux | Unix domain socket (`<name>.sock`) | `sessions/` is `0700`, metadata `0600` |
| Windows | Loopback TCP on `127.0.0.1` | Windows CPython has no `socket.AF_UNIX` |

Every request carries a per-session token that the daemon generates on start,
so another local process cannot drive your session by connecting to its port.
`--session-stop` asks the daemon to exit over that same channel, which lets it
close the MCP server cleanly and delete its own files. Set
`MCP2CLI_SESSION_TRANSPORT=unix|tcp` to pin a transport instead of taking the
platform default.

### OpenAPI mode

```bash
# List all commands from a remote spec
mcp2cli --spec https://petstore3.swagger.io/api/v3/openapi.json --list

# Call an endpoint
mcp2cli --spec ./openapi.json --base-url https://api.example.com list-pets --status available

# With auth
mcp2cli --spec ./spec.json --auth-header "Authorization:Bearer tok_..." create-item --name "Test"

# POST with a JSON body given inline
mcp2cli --spec ./spec.json create-pet --req-json '{"name": "Fido", "tag": "dog"}'

# ...or piped to stdin
echo '{"name": "Fido", "tag": "dog"}' | mcp2cli --spec ./spec.json create-pet --stdin

# Flags given with --req-json/--stdin are merged into the JSON (a conflicting value is an error)
echo '{"name": "Fido"}' | mcp2cli --spec ./spec.json create-pet --tag dog --stdin

# Local YAML spec
mcp2cli --spec ./api.yaml --base-url http://localhost:8000 --list

# Swagger 2.0 specs work the same way
mcp2cli --spec https://petstore.swagger.io/v2/swagger.json get-pet-by-id --pet-id 1
```

### GraphQL mode

```bash
# List all queries and mutations from a GraphQL endpoint
mcp2cli --graphql https://api.example.com/graphql --list

# Call a query
mcp2cli --graphql https://api.example.com/graphql users --limit 10

# Call a mutation
mcp2cli --graphql https://api.example.com/graphql create-user --name "Alice" --email "alice@example.com"

# Override auto-generated selection set fields
mcp2cli --graphql https://api.example.com/graphql --fields "id name email" users

# With auth
mcp2cli --graphql https://api.example.com/graphql --auth-header "Authorization:Bearer tok_..." users
```

mcp2cli introspects the endpoint, discovers queries and mutations, auto-generates selection sets, and constructs parameterized queries with proper variable declarations. No SDL parsing, no code generation — just point and run.

### Bake mode — save connection settings

Tired of repeating `--spec`/`--mcp`/`--mcp-stdio` plus auth flags on every invocation? Bake them into a named configuration:

```bash
# Create a baked tool from an OpenAPI spec
mcp2cli bake create petstore --spec https://api.example.com/spec.json \
  --exclude "delete-*,update-*" --methods GET,POST --cache-ttl 7200

# Create a baked tool from an MCP stdio server
mcp2cli bake create myfs --mcp-stdio "npx -y @modelcontextprotocol/server-filesystem /tmp" \
  --include "search-*,list-*" --exclude "list-allowed-*"

# Use a baked tool with @ prefix — no connection flags needed
mcp2cli @petstore --list
mcp2cli @petstore list-pets --limit 10
mcp2cli @myfs --list                      # search-files, list-directory, list-directory-with-sizes
mcp2cli @myfs search-files --path /tmp --pattern "**/*.md"   # pattern is a glob, relative to --path

# Manage baked tools
mcp2cli bake list                         # show all baked tools
mcp2cli bake show petstore                # show config (secrets masked)
mcp2cli bake update petstore --cache-ttl 3600
mcp2cli bake remove petstore
mcp2cli bake install petstore             # creates ~/.local/bin/petstore wrapper
mcp2cli bake install petstore --dir ./scripts/  # install wrapper to custom directory
```

Filtering options:
- `--include` — comma-separated glob patterns to whitelist tools (e.g. `"list-*,get-*"`)
- `--exclude` — comma-separated glob patterns to blacklist tools (e.g. `"delete-*"`)
- `--methods` — comma-separated HTTP methods to allow (e.g. `"GET,POST"`, OpenAPI only)

Configs are stored in `~/.config/mcp2cli/baked.json`. Override with `MCP2CLI_CONFIG_DIR`.

`bake show` masks the credential values it knows about — the OAuth client secret and every `--auth-header` value — while leaving `env:`/`file:` references readable so the config stays diagnosable. Values baked in with `--env` are printed as stored, so scrub those before pasting the output if an env var carries a token.

### Usage-aware tool ranking

mcp2cli tracks tool invocations locally and uses that data to rank `--list` output, reducing token costs for LLM agents working with large servers.

```bash
# Default --list: ~1,400 tokens for 96 tools
mcp2cli @myapi --list

# Top 10 most-used tools, names only: ~20 tokens
mcp2cli @myapi --list --top 10 --compact

# Sort by most recently used
mcp2cli @myapi --list --sort recent

# Alphabetical sort
mcp2cli @myapi --list --sort alpha
```

When usage data exists for a source, `--list` defaults to sorting by call frequency. Otherwise insertion order is preserved. Usage data is stored in `~/.cache/mcp2cli/usage.json`.

### JSON output

`--json` forces **valid JSON on stdout for every command**, in every mode. It is the
machine-readable counterpart to the human-formatted default output, designed for LLM
agents and scripts that need to parse results reliably.

```bash
# --list emits a JSON array of command objects (name, description, parameters, ...)
mcp2cli --mcp https://mcp.example.com/sse --list --json
mcp2cli --spec ./openapi.json --list --json
mcp2cli --graphql https://api.example.com/graphql --list --json

# --list --json --compact emits a JSON array of names only
mcp2cli --mcp https://mcp.example.com/sse --list --json --compact

# MCP tool calls emit the FULL CallToolResult envelope — including
# structuredContent and isError, not just the flattened text. This surfaces the
# machine-readable result that modern MCP tools put in structuredContent.
mcp2cli --mcp https://mcp.example.com/sse --json search --query "test"
# { "content": [...], "structuredContent": {...}, "isError": false }

# OpenAPI / GraphQL calls emit the response as JSON (non-JSON bodies become a JSON string)
mcp2cli --spec ./openapi.json --json list-pets
mcp2cli --graphql https://api.example.com/graphql --json users
```

`--json` takes precedence over `--raw` and `--toon` (both of which can produce
non-JSON), so it always wins — that is what makes it a reliable "force JSON" switch.
Indentation follows the usual rule: pretty on a TTY or with `--pretty`, compact when piped.

### Output control

```bash
# Pretty-print JSON (also auto-enabled for TTY)
mcp2cli --spec ./spec.json --pretty list-pets

# Raw response body (no JSON parsing)
mcp2cli --spec ./spec.json --raw get-data

# Truncate large responses to first N records
mcp2cli --spec ./spec.json --head 5 list-records

# Pipe-friendly (compact JSON when not a TTY)
mcp2cli --spec ./spec.json list-pets | jq '.[] | .name'

# TOON output — token-efficient encoding for LLM consumption
# Best for large uniform arrays (40-60% fewer tokens than JSON)
mcp2cli --mcp https://mcp.example.com/sse --toon list-tags
```

### Caching

Specs and MCP tool lists are cached in `~/.cache/mcp2cli/` with a 1-hour TTL by default.

```bash
# Force refresh
mcp2cli --spec https://api.example.com/spec.json --refresh --list

# Custom TTL (seconds)
mcp2cli --spec https://api.example.com/spec.json --cache-ttl 86400 --list

# Custom cache key
mcp2cli --spec https://api.example.com/spec.json --cache-key my-api --list

# Override cache directory
MCP2CLI_CACHE_DIR=/tmp/my-cache mcp2cli --spec ./spec.json --list
```

Local file specs are never cached.

## CLI reference

```
mcp2cli [global options] <subcommand> [command options]

Source (mutually exclusive, one required):
  --spec URL|FILE       OpenAPI spec (JSON or YAML, local or remote)
  --mcp URL             MCP server URL (HTTP/SSE)
  --mcp-stdio CMD       MCP server command (stdio transport)
  --graphql URL         GraphQL endpoint URL

Options:
  --auth-header K:V       HTTP header (repeatable, value supports env:/file: prefixes)
  --base-url URL          Override base URL from spec
  --transport TYPE        MCP HTTP transport: auto|sse|streamable (default: auto)
  --env KEY=VALUE         Env var for MCP stdio server (repeatable)
  --root PATH|FILE_URI    Expose a filesystem root to an MCP server (repeatable)
  --complete SPEC         Complete an MCP prompt or resource-template argument
  --oauth                 Enable OAuth (authorization code + PKCE flow)
  --oauth-client-id ID    OAuth client ID (supports env:/file: prefixes)
  --oauth-client-secret S OAuth client secret (supports env:/file: prefixes)
  --oauth-scope SCOPE     OAuth scope(s) to request
  --oauth-manual-callback Print the auth URL and read the redirect from stdin
                          (for hosts with no reachable browser)
  --cache-key KEY         Custom cache key
  --cache-ttl SECONDS     Cache TTL (default: 3600)
  --refresh               Bypass cache
  --list                  List available subcommands
  --search PATTERN        Search tools by name or description (implies --list)
  --schema TOOL           Print one MCP tool's raw definition (inputSchema,
                          outputSchema, annotations) with wire names preserved
  --sort MODE             Sort --list output: usage|recent|alpha|default
  --top N                 Show only the top N tools in --list output
  --compact               Space-separated tool names only, no descriptions
  --verbose               Show full tool descriptions (unwrapped)
  --fields FIELDS         Override GraphQL selection set (e.g. "id name email")
  --pretty                Pretty-print JSON output
  --raw                   Print raw response body
  --json                  Force valid JSON output for every command (--list and tool
                          calls). MCP calls emit the full result envelope including
                          structuredContent. Takes precedence over --raw and --toon.
  --toon                  Encode output as TOON (token-efficient for LLMs)
  --head N                Limit output to first N records (arrays)
  --version               Show version

Bake mode:
  bake create NAME [opts]   Save connection settings as a named tool
  bake list                 List all baked tools
  bake show NAME            Show config (secrets masked)
  bake update NAME [opts]   Update a baked tool
  bake remove NAME          Delete a baked tool
  bake install NAME         Create ~/.local/bin wrapper script
  @NAME [args]              Run a baked tool (e.g. mcp2cli @petstore --list)
```

Subcommands and their flags are generated dynamically from the spec or MCP server tool definitions. Run `<subcommand> --help` for details.

> For token savings analysis, architecture details, and comparison to Anthropic's Tool Search, see the **[full writeup on the OCAI blog](https://www.orangecountyai.com/blog/mcp2cli-one-cli-for-every-api-zero-wasted-tokens)**.

## Development

```bash
# Build and test with Go 1.26
mkdir -p build
(cd ports/go && go test ./... && CGO_ENABLED=0 go build -o ../../build/mcp2cli .)

# Build a wheel for this machine and install it with the test dependencies
uv build --wheel
uv sync --group test --no-editable

# Run subprocess tests against Go and unit tests against the Python reference
PYTHONPATH="$PWD/src" MCP2CLI_BINARY="$PWD/.venv/bin/mcp2cli" .venv/bin/python -m pytest tests/
```

To cross-compile, pass a platform tag, for example `uv build --wheel -Cplatform=win_arm64`. The target list is in `wheel_backend/go_wheel.py`. CI builds the wheels with `CGO_ENABLED=0`, installs them using pip, and checks both entry points. Publishing requires a matching `vX.Y.Z` tag. The `pypi` job uses the repository's `PYPI_TOKEN` secret, or PyPI Trusted Publishing if that secret is absent.

---

## License

[MIT](LICENSE)
