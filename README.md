# mcp2cli

Turn any MCP server, OpenAPI spec, or GraphQL endpoint into a CLI at runtime, without code generation.

## Install

### Go

With Go 1.26 or later, install directly from the GitHub module. No Python or PyPI required.

```bash
go install github.com/knowsuchagency/mcp2cli/v4@latest
mcp2cli --version
```

Go puts `mcp2cli` in `GOBIN` or, by default, `$(go env GOPATH)/bin`. Add that directory to your `PATH` if your shell can't find the command. Replace `@latest` with `@v4.7.0` to pin a release.

To build from a checkout instead:

```bash
git clone https://github.com/knowsuchagency/mcp2cli.git
cd mcp2cli
go install .
```

### pip or uv

```bash
pip install mcp2cli

# Run directly without installing
uvx mcp2cli --help

# Or install globally
uv tool install mcp2cli
```

The wheels contain the native Go executable. You don't need a Go compiler or any Python dependencies. `python -m mcp2cli` launches the same executable.

Prebuilt targets: Linux (glibc 2.17+ or musl 1.2+), macOS 12+, and Windows, each on x86-64 and ARM64.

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

# A server that only speaks MCP 2026-07-28 works with the default --protocol auto.
# Pin it to skip the initialize attempt:
mcp2cli --mcp https://mcp.example.com/mcp --protocol 2026-07-28 --list
# Over 2026-07-28, arguments a tool marks with x-mcp-header are also sent as
# Mcp-Param-* headers.

# Search tools by name or description (case-insensitive substring match)
mcp2cli --mcp https://mcp.example.com/sse --search "task"
```

`--search` implies `--list` and works across all modes (`--mcp`, `--spec`, `--graphql`, `--mcp-stdio`).

#### Try it against a live server

[Firecrawl's hosted MCP server](https://docs.firecrawl.dev/mcp-server) speaks Streamable HTTP and offers search, scrape and parse without an API key, within a daily per-IP limit. It is a third-party service, so your queries are sent to Firecrawl.

```bash
mcp2cli --mcp https://mcp.firecrawl.dev/v2/mcp --transport streamable --list
mcp2cli --mcp https://mcp.firecrawl.dev/v2/mcp --transport streamable \
  firecrawl-search --query "mcp2cli" --limit 3 --objective "Find mcp2cli docs"
```

### OAuth authentication

APIs that require OAuth are supported out of the box — across MCP, OpenAPI, and GraphQL modes.
mcp2cli handles token acquisition, caching, and refresh automatically.

```bash
# Authorization code + PKCE flow (opens browser for login)
mcp2cli --mcp https://mcp.example.com/sse --oauth --list
mcp2cli --spec https://api.example.com/openapi.json --oauth --list
mcp2cli --graphql https://api.example.com/graphql --oauth --list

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

Tokens are cached in `~/.cache/mcp2cli/oauth/` and refresh automatically. Each server, client ID and grant type has its own cache. Concurrent calls share a refresh, so they don't spend the same rotating refresh token twice. For a client ID you supply, the OAuth cache remembers the callback URI but not your client secret. Dynamically registered clients still need their server-issued credentials on disk.

Set `MCP2CLI_AUTH_DIR` to keep OAuth credentials and refresh locks in a dedicated directory. For example, a sandbox can mount this directory separately from the disposable cache.

```bash
export MCP2CLI_AUTH_DIR="$HOME/.local/state/mcp2cli/auth"
```

Use the same setting for login and later commands. On Unix, use a private directory (mode `0700`). An unset or empty value keeps the existing `oauth/` directory under `MCP2CLI_CACHE_DIR`. Switching directories leaves existing logins in place and does not copy them.

#### Scripts, agents and CI

Run the login once from a terminal, using the same account and OAuth directory as the script:

```bash
mcp2cli --mcp https://mcp.example.com/mcp --oauth --auth-login
mcp2cli --mcp https://mcp.example.com/mcp --oauth --list
```

When stdin or stderr isn't a terminal, a command that needs browser consent exits with **code 3** and prints a login command on stderr. Cached tokens, refreshes and client credentials still work unattended. `--auth-login` explicitly allows a browser login and checks that the server accepts the credentials. For a saved connection, use `mcp2cli @name --auth-login`. With `--transport auto`, a failed login no longer starts a second login over SSE.

Thanks to [@andreeyka](https://github.com/andreeyka) for identifying these OAuth problems and contributing the Python fixes and locking proposal ([#166](https://github.com/knowsuchagency/mcp2cli/pull/166), [#167](https://github.com/knowsuchagency/mcp2cli/issues/167), [#168](https://github.com/knowsuchagency/mcp2cli/pull/168), [#169](https://github.com/knowsuchagency/mcp2cli/pull/169)) that informed the Go implementation.

#### Check or remove a local login

```bash
mcp2cli @name --auth-status
mcp2cli @name --auth-logout
```

Use one auth action at a time with a saved connection or the original source and OAuth flags. Both commands run offline and skip client secret and header resolution.

- `--auth-status` prints `valid` or `refreshable` and exits 0, or prints `absent` and exits 3. It reads the local cache without changing it. It cannot detect server-side revocation.
- `--auth-logout` removes only the local login for the selected server, client ID and grant type. Repeating it is safe. It does not revoke tokens on the server or stop running sessions.

For a machine client, use `--oauth-flow client_credentials --oauth-client-id ID` to select the login without supplying a secret. Its status is `refreshable` even after logout because the client can request a new token when given its secret.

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

If another application occupies the cached callback port, mcp2cli reserves a free port during the same login. A dynamic client registers the new URI before opening the browser. Canceling the login keeps the previous registration. An explicit `--oauth-redirect-uri` always uses the requested port.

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

A server should print only JSON-RPC messages to stdout. Banners and log lines
that end up there are passed on to stderr.

When a tool parameter's schema allows `null`, `--help` marks it `(or null)` and
`--name null` sends JSON `null`, for example to clear a value. To send the text
`"null"` instead, use `--req-json '{"name": "null"}'`.

### Raw tool definitions (`--schema`)

`--list` shows a flattened view of each tool's parameters. When you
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
| Windows | Loopback TCP on `127.0.0.1` | Also used on macOS and Linux when the socket path is too long |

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

# A body that is not JSON or a form, such as a file, is sent from stdin as it is
mcp2cli --spec ./spec.json upload-image --pet-id 1 --stdin < fido.png

# Local YAML spec
mcp2cli --spec ./api.yaml --base-url http://localhost:8000 --list

# Swagger 2.0 specs work the same way
mcp2cli --spec https://petstore.swagger.io/v2/swagger.json get-pet-by-id --pet-id 1
```

When the schema of a JSON body field allows `null`, `--help` marks its flag `(or null)` and `--name null` sends JSON `null`, for example to clear the field with a PATCH. To send the text `"null"` instead, use `--req-json '{"name": "null"}'`.

`--list` shows each `operationId` in kebab case. The original spelling works too, so `getPetById` calls `get-pet-by-id`. A name shown by `--list` always wins.

A parameter that the spec declares with JSON `content` in place of a `schema` is sent as one JSON document, so `--filter '{"age":3}'` arrives as `filter={"age":3}`.

A header parameter that the spec requires needs no flag when `--auth-header` or `--oauth` already sends that header. As OpenAPI 3 says to ignore parameters named `Accept`, `Content-Type` and `Authorization`, their flags are always optional there.

A request goes to the first of the `servers` of its operation, then of its path, then of the document, and `--base-url` replaces all of them. `--auth-header` values are sent with the request even when that server is on another host. OAuth tokens are only sent to the host of a remote spec or of `--base-url`.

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

A field can also be called by its name in the schema, such as `createUser` for `create-user`. A name shown by `--list` always wins. When a query and a mutation share a name, use the listed `query-NAME` or `mutation-NAME`.

For an argument that can be `null`, `--help` marks its flag `(or null)` and `--name null` sends `null`, for example to clear a field in a mutation. Without the flag the argument is left out. To send the text `"null"` instead, use `--req-json '{"name": "null"}'`.

### Values outside the listed choices

When a flag lists choices, as `--help` shows them, mcp2cli refuses any other
value before it sends the request. A spec or schema can be incomplete or out of
date. `--no-strict-choices`, given before the command, sends such a value anyway
and leaves the server to judge it:

```bash
mcp2cli --spec ./spec.json --no-strict-choices list-pets --status archived
```

It works with MCP, OpenAPI and GraphQL sources. Values must still have the right
type, such as a number for an integer flag. To save it with a baked tool, use
`mcp2cli bake create` or `bake update` with `--no-strict-choices`, and
`bake update NAME --no-strict-choices=false` to turn the check back on.

### Bake mode — save connection settings

Tired of repeating `--spec`/`--mcp`/`--mcp-stdio`/`--graphql` plus auth flags on every invocation? Bake them into a named configuration:

```bash
# Create a baked tool from an OpenAPI spec
mcp2cli bake create petstore --spec https://api.example.com/spec.json \
  --exclude "delete-*,update-*" --methods GET,POST --cache-ttl 7200

# Create a baked tool from an MCP stdio server
mcp2cli bake create myfs --mcp-stdio "npx -y @modelcontextprotocol/server-filesystem /tmp" \
  --include "search-*,list-*" --exclude "list-allowed-*"

# Create a baked tool from a GraphQL endpoint
mcp2cli bake create shop --graphql https://api.example.com/graphql \
  --auth-header "Authorization:env:SHOP_TOKEN" --exclude "delete-*"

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

A GraphQL query and mutation with the same name are listed as `query-NAME` and `mutation-NAME`. A pattern can match either form, so `delete-*` also covers `mutation-delete-user`. Many GraphQL APIs put the verb last, as in `user-delete`, so check the result with `--list`.

A baked tool always uses its saved source. Save a second tool to use another one. `--base-url` can be changed for a single run, for example to try a test server, unless the tool was saved with headers, environment values or OAuth.

`bake create` saves a relative path in `--spec`, or in a `file:` reference, as an absolute one, so the tool works from every directory. An `--mcp-stdio` command is saved as written; use absolute paths in it.

Configs are stored in `~/.config/mcp2cli/baked.json`. Override with `MCP2CLI_CONFIG_DIR`.

`bake show` masks the credential values it knows about — the OAuth client secret and every `--auth-header` value — while leaving `env:`/`file:` references readable so the config stays diagnosable. Values baked in with `--env` are printed as stored, so scrub those before pasting the output if an env var carries a token.

### Usage-aware tool ranking

mcp2cli tracks tool invocations locally and uses that data to rank `--list` output.

```bash
# List all tools
mcp2cli @myapi --list

# Top 10 most-used tools, names only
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

### Preview a request (`--dry-run`)

`--dry-run`, given before the command, prints the request the command would send
and stops there. Use it to check a call that changes something, or to see how
flags turn into a request.

```bash
mcp2cli --spec ./openapi.json --dry-run create-pet --name Fido --tag dog
# {"method":"POST","url":"https://api.example.com/pets","headers":{"Content-Type":"application/json"},"body":{"name":"Fido","tag":"dog"}}

# GraphQL: the generated query and its variables
mcp2cli --graphql https://api.example.com/graphql --dry-run users --limit 10

# MCP: the tools/call request
mcp2cli --mcp https://mcp.example.com/mcp --dry-run search --query "test"
# {"method":"tools/call","params":{"name":"search","arguments":{"query":"test"}}}

# MCP prompts, resources and completions
mcp2cli --mcp https://mcp.example.com/mcp --dry-run --get-prompt greeting --prompt-arg name=Alice
# {"method":"prompts/get","params":{"name":"greeting","arguments":{"name":"Alice"}}}
mcp2cli --mcp https://mcp.example.com/mcp --dry-run --read-resource file:///docs/a.txt
# {"method":"resources/read","params":{"uri":"file:///docs/a.txt"}}
mcp2cli --mcp https://mcp.example.com/mcp --dry-run --complete "db://rows?table={table}:table=us"
# {"method":"completion/complete","params":{"argument":{"name":"table","value":"us"},"ref":{"type":"ref/resource","uri":"db://rows?table={table}"}}}
```

A JSON body is shown as JSON, a multipart form as a list of its parts (a file by
its name and size), other text as it is, and anything else only by its
`bodySize`. `--auth-header` values appear as `bake show` prints them, and an
OAuth token is not shown. The spec, schema or tool list is still loaded. For
`--get-prompt`, `--read-resource` and `--complete` the server is not contacted, so
names, URIs and arguments are not checked.

A `--dry-run` after the command name belongs to the command, such as an API's
own `dryRun` parameter.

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

# TOON output (requires @toon-format/cli)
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
  --protocol VERSION      MCP protocol: auto|legacy|2026-07-28 (default: auto)
  --env KEY=VALUE         Env var for MCP stdio server (repeatable)
  --root PATH|FILE_URI    Expose a filesystem root to an MCP server (repeatable)
  --complete SPEC         Complete an MCP prompt or resource-template argument
  --oauth                 Enable OAuth (authorization code + PKCE flow)
  --auth-login            Authenticate and verify credentials without calling a tool
  --auth-status           Check the local login offline (valid, refreshable, absent)
  --auth-logout           Delete the local login for this server, client ID and flow
  --oauth-flow TYPE       auto (default), authorization_code or client_credentials
  --oauth-client-id ID    OAuth client ID (supports env:/file: prefixes)
  --oauth-client-secret S OAuth client secret (supports env:/file: prefixes)
  --oauth-scope SCOPE     OAuth scope(s) to request
  --oauth-redirect-uri URI  Use a fixed loopback callback URI for login
  --oauth-manual-callback Print the auth URL and read the redirect from stdin
                          (for hosts with no reachable browser)
  --cache-key KEY         Custom cache key
  --cache-ttl SECONDS     Cache TTL (default: 3600)
  --refresh               Bypass cached discovery data (OAuth tokens refresh automatically)
  --list                  List available subcommands
  --search PATTERN        Search tools by name or description (implies --list)
  --schema TOOL           Print one MCP tool's raw definition (inputSchema,
                          outputSchema, annotations) with wire names preserved
  --dry-run               Print the request a command would send, without sending it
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
  --toon                  Encode output as TOON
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

## Development

```bash
# Build and test with Go 1.26
mkdir -p build
go test ./...
CGO_ENABLED=0 go build -o build/mcp2cli .

# Build a wheel for this machine and install it with the test dependencies
uv build --wheel
uv sync --group test --no-editable

# The output tests use the official TOON encoder
npm install -g @toon-format/cli

# Test the installed executable, or set MCP2CLI_BINARY to another build
uv run --no-sync python -m pytest tests/
```

To cross-compile, pass a platform tag, for example `uv build --wheel -Cplatform=win_arm64`. The target list is in `wheel_backend/go_wheel.py`. CI builds the wheels with `CGO_ENABLED=0`, installs them using pip, and checks both entry points. Publishing requires a matching `vX.Y.Z` tag. The `pypi` job uses the repository's `PYPI_TOKEN` secret, or PyPI Trusted Publishing if that secret is absent.

---

## License

[MIT](LICENSE)
