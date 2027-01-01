---
name: mcp2cli
description: Turn any MCP server, OpenAPI spec, or GraphQL endpoint into a CLI. Use this skill when the user wants to interact with an MCP server, OpenAPI/REST API, or GraphQL API via command line, discover available tools/endpoints, call API operations, or generate a new skill from an API. Triggers include "mcp2cli", "call this MCP server", "use this API", "list tools from", "create a skill for this API", "graphql", or any task involving MCP tool invocation, OpenAPI endpoint calls, or GraphQL queries without writing code.
---

# mcp2cli

Turn any MCP server, OpenAPI spec, or GraphQL endpoint into a CLI at runtime. No codegen.

## Install

```bash
# Go 1.26+, no Python required
go install github.com/knowsuchagency/mcp2cli/v4@latest

# Run directly (no install needed)
uvx mcp2cli --help

# Or install
pip install mcp2cli
```

## Core Workflow

1. **Connect** to a source (MCP server, OpenAPI spec, or GraphQL endpoint)
2. **Discover** available commands with `--list` (or filter with `--search`)
3. **Inspect** a specific command with `<command> --help`
4. **Execute** the command with flags

```bash
# MCP over HTTP
mcp2cli --mcp https://mcp.example.com/sse --list
mcp2cli --mcp https://mcp.example.com/sse create-task --help
mcp2cli --mcp https://mcp.example.com/sse create-task --title "Fix bug"

# MCP over stdio
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" --list
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" read-file --path /tmp/hello.txt

# OpenAPI spec (remote or local, JSON or YAML)
mcp2cli --spec https://petstore3.swagger.io/api/v3/openapi.json --list
mcp2cli --spec ./openapi.json --base-url https://api.example.com list-pets --status available
# An operation or path with its own `servers` is sent there, with any --auth-header; --base-url overrides it

# GraphQL endpoint
mcp2cli --graphql https://api.example.com/graphql --list
mcp2cli --graphql https://api.example.com/graphql users --limit 10
mcp2cli --graphql https://api.example.com/graphql create-user --name "Alice"
```

`--list` shows names in kebab case. The original MCP tool name, `operationId` or
GraphQL field name works as a command too, unless it is another command's listed name.

## CLI Reference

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
  --env KEY=VALUE         Env var for stdio server process (repeatable)
  --root PATH|FILE_URI   Expose a filesystem root to an MCP server (repeatable)
  --complete SPEC       Complete an MCP prompt or resource-template argument
  --session-start NAME   Start a persistent session daemon (requires --mcp or --mcp-stdio)
  --session NAME         Route command through an existing session daemon
  --session-stop NAME    Stop a named session daemon (sends SIGTERM)
  --session-list         List all active sessions with PID and alive/dead status
  --oauth                 Enable OAuth (authorization code + PKCE flow)
  --auth-login            Authenticate and verify credentials without calling a tool
  --auth-status           Check the local login offline (valid, refreshable, absent)
  --auth-logout           Delete the local login for this server, client ID and flow
  --oauth-flow TYPE       auto (default), authorization_code or client_credentials
  --oauth-client-id ID    OAuth client ID (supports env:/file: prefixes)
  --oauth-client-secret S OAuth client secret (supports env:/file: prefixes)
  --oauth-scope SCOPE     OAuth scope(s) to request
  --oauth-redirect-uri URI  Use a fixed loopback callback URI for login
  --oauth-manual-callback Print the auth URL and read the redirect URL from stdin
                          (headless hosts: VPS over SSH, containers)
  --cache-key KEY         Custom cache key
  --cache-ttl SECONDS     Cache TTL (default: 3600)
  --refresh               Bypass cached discovery data (OAuth tokens refresh automatically)
  --list                  List available subcommands
  --search PATTERN        Search tools by name or description (implies --list)
  --schema TOOL           Print one MCP tool's raw definition (inputSchema,
                          outputSchema, annotations); wire names preserved
  --dry-run               Print the request a command would send, without sending it
  --fields FIELDS         Override GraphQL selection set (e.g. "id name email")
  --pretty                Pretty-print JSON output
  --raw                   Print raw response body
  --json                  Force valid JSON for every command. --list emits a JSON array;
                          MCP calls emit the full envelope (structuredContent, isError).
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

Subcommands and flags are generated dynamically from the source.

**Global options go BEFORE the subcommand.** Argument parsing stops at the first
non-flag token, so everything after the subcommand name belongs to that command — a
tool may legitimately have its own `--pretty` or `--head`.

```bash
mcp2cli --spec ./spec.json --pretty list-pets    # works
mcp2cli --spec ./spec.json list-pets --pretty    # error: unrecognized arguments: --pretty
```

## Patterns

### Authentication

**Always use `env:` or `file:` prefixes for secrets** — never pass credentials as literal values in CLI flags. Literal values are visible in process listings and shell history.

```bash
# Secret from environment variable (recommended — avoids exposing in process list)
mcp2cli --spec ./spec.json --auth-header "Authorization:env:API_TOKEN" list-items

# Secret from file
mcp2cli --mcp https://mcp.example.com/sse \
  --auth-header "x-api-key:file:/run/secrets/api_key" \
  search --query "test"
```

### OAuth authentication (MCP HTTP, OpenAPI and GraphQL)

If a cached callback port is busy, login tries another port automatically. For an explicit `--oauth-redirect-uri`, keep the registered URI and ask the user to free the port. If the environment blocks listeners, the user can pass `--oauth-manual-callback` with the registered loopback URI to complete login manually.

```bash
# Authorization code + PKCE (opens browser)
mcp2cli --mcp https://mcp.example.com/sse --oauth --list

# Client credentials (machine-to-machine)
mcp2cli --mcp https://mcp.example.com/sse \
  --oauth-client-id env:OAUTH_CLIENT_ID --oauth-client-secret env:OAUTH_CLIENT_SECRET \
  search --query "test"

# With scopes
mcp2cli --mcp https://mcp.example.com/sse --oauth --oauth-scope "read write" --list
```

By default, OAuth credentials live in `~/.cache/mcp2cli/oauth/` or the `oauth/` subdirectory of `MCP2CLI_CACHE_DIR`. Tokens refresh automatically. Set `MCP2CLI_AUTH_DIR` to a dedicated private directory for logins and locks. In a sandbox, allow writes there and use the same path for login and later commands. Changing it selects a separate store without moving existing logins.

#### Check a saved login

Run `mcp2cli @name --auth-status` or use the original source and OAuth flags. The check runs offline, so it cannot detect server-side revocation.

| Output | Exit | Next step |
| --- | --- | --- |
| `valid` | 0 | Run the requested command. |
| `refreshable` | 0 | Run the command and let the client renew the token. |
| `absent` | 3 | Ask the user to sign in with `mcp2cli @name --auth-login` for that connection. |

For exit 3 from a normal command, show the login command from stderr and wait for the user. On a headless host the user can add `--oauth-manual-callback`. Avoid repeated retries or opening a browser without permission.

Use `mcp2cli @name --auth-logout` only when the user requests logout. It removes the selected local login. Server tokens and running sessions can remain active. A machine client can still report `refreshable` after logout because it can obtain a new token with its secret.

### Transport selection (MCP HTTP only)

```bash
# Default: tries streamable HTTP, falls back to SSE
mcp2cli --mcp https://mcp.example.com/sse --list

# Force SSE transport (skip streamable HTTP attempt)
mcp2cli --mcp https://mcp.example.com/sse --transport sse --list

# Force streamable HTTP (no SSE fallback)
mcp2cli --mcp https://mcp.example.com/sse --transport streamable --list

# Servers that only speak MCP 2026-07-28 are detected automatically; pin to skip detection
mcp2cli --mcp https://mcp.example.com/mcp --protocol 2026-07-28 --list
```

### GraphQL

```bash
# Discover queries and mutations
mcp2cli --graphql https://api.example.com/graphql --list

# Run a query
mcp2cli --graphql https://api.example.com/graphql users --limit 10

# Run a mutation
mcp2cli --graphql https://api.example.com/graphql create-user --name "Alice" --email "alice@example.com"

# Override auto-generated selection set
mcp2cli --graphql https://api.example.com/graphql --fields "id name email" users

# With auth
mcp2cli --graphql https://api.example.com/graphql --auth-header "Authorization:env:API_TOKEN" users
```

### Tool search

```bash
# Filter tools by name or description (case-insensitive)
mcp2cli --mcp https://mcp.example.com/sse --search "task"
mcp2cli --spec ./openapi.json --search "create"
mcp2cli --graphql https://api.example.com/graphql --search "user"
```

`--search` implies `--list` — shows only matching tools.

### Inspecting a tool's raw schema

`--list --json` flattens each tool into CLI parameters and drops nested
structure. To read the exact wire contract (nested objects, `anyOf`, `default`,
`outputSchema`), print the raw definition:

```bash
# Wire name, or the kebab-case name shown by --list
mcp2cli --mcp https://mcp.example.com/sse --schema getUserProfile
mcp2cli --mcp https://mcp.example.com/sse --schema get-user-profile

# After the tool name, including through a session
mcp2cli --mcp https://mcp.example.com/sse get-user-profile --schema
mcp2cli --session work get-user-profile --schema
```

A tool with its own `schema` parameter keeps `--schema` for that parameter; use
the global `--schema TOOL` form for it.

Output is the server's own `tools/list` entry — `inputSchema`, `outputSchema`,
`annotations`, and property names such as `fooBar` are never renamed.

### Checking a request before sending it (`--dry-run`)

Before a call that changes data, or when unsure how flags map to the request, put
`--dry-run` before the command. It prints the request as JSON and sends nothing.

```bash
mcp2cli --spec ./spec.json --dry-run delete-pet --pet-id 7
# {"method":"DELETE","url":"https://api.example.com/pets/7","headers":{}}
mcp2cli --graphql https://api.example.com/graphql --dry-run create-user --name "Alice"
# prints the POST with the generated query document and its variables
mcp2cli --mcp https://mcp.example.com/sse --dry-run create-task --title "Fix bug"
# {"method":"tools/call","params":{"name":"create_task","arguments":{"title":"Fix bug"}}}
mcp2cli --mcp https://mcp.example.com/sse --dry-run --get-prompt greeting --prompt-arg name=Alice
# {"method":"prompts/get","params":{"name":"greeting","arguments":{"name":"Alice"}}}
```

Literal `--auth-header` values are masked (`env:`/`file:` references are shown as
given), and an OAuth token is not shown. Discovery (the spec, schema or tool list)
still happens. For `--get-prompt`, `--read-resource` and `--complete` the server is
not contacted, so names, URIs and arguments are not checked. A `--dry-run` after the command
name is the command's own flag.

### JSON request body (`--req-json` / `--stdin`)

Pass the whole request as one JSON object. `--req-json` takes it inline, which
avoids the shell pipeline (and the quoting pain on Windows); `--stdin` reads the
same JSON from stdin. Flags given alongside are merged in, and a value that
disagrees with the JSON is an error.

```bash
# Inline: OpenAPI body, MCP tool arguments, GraphQL variables
mcp2cli --spec ./spec.json create-pet --req-json '{"name": "Fido", "tag": "dog"}'
mcp2cli --mcp https://mcp.example.com/sse search --req-json '{"query": "test", "limit": 5}'

# Piped stdin still works, and is what you want when a tool generated the JSON
echo '{"name": "Fido", "tag": "dog"}' | mcp2cli --spec ./spec.json create-pet --stdin
```

`--req-json` and `--stdin` are mutually exclusive.

Body fields that an OpenAPI spec marks `readOnly` are only for responses, so they
have no flag. If a server wants one anyway, pass it in the JSON.

A body that is not JSON or a form, such as an image or plain text, is sent from
stdin as it is: `... upload-image --pet-id 1 --stdin < fido.png`. `--help` shows
its media type.

For MCP tools, the fields of an OpenAPI JSON body and GraphQL arguments, when the
schema allows `null`, `--help` marks the flag `(or null)` and `--name null` sends
JSON `null`, for example to clear a value. To send the text `"null"` instead, use
`--req-json '{"name": "null"}'`.

### Multipart file uploads

When an OpenAPI spec declares `multipart/form-data` with `format: binary` fields, mcp2cli exposes them as file-path CLI arguments:

```bash
# Upload a file — binary fields accept local file paths
mcp2cli --spec ./spec.json upload-image --file /path/to/photo.png --caption "My photo"

# Non-binary fields in the same multipart schema become regular flags
mcp2cli --spec ./spec.json upload-image --file ./image.jpg --title "Cover" --alt-text "A sunset"
```

A field that takes several files (an array of `format: binary` items) accepts
paths separated by commas, or a JSON array when a path contains a comma:

```bash
mcp2cli --spec ./spec.json upload-images --files a.png,b.png
mcp2cli --spec ./spec.json upload-images --files '["Q1, final.pdf","b.pdf"]'
```

File parameters show `(file path)`, or `(file paths)` for several, in `--help` output. MIME types are auto-detected from the file extension, unless the spec's `encoding` names one for the field. An object field such as `--metadata '{"title":"Q1"}'` is sent as an `application/json` part, or with the `contentType` that the spec's `encoding` gives it.

### Env vars for stdio servers

```bash
mcp2cli --mcp-stdio "node server.js" --env API_KEY=env:API_SECRET_KEY --env DEBUG=1 search --query "test"
```

### MCP roots and completion

Workspace-scoped servers can request the filesystem roots exposed by the
client. Repeat `--root`; local paths become `file://` URIs.

```bash
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" \
  --root "$PWD" --root file:///var/shared --list
```

Ask the server to complete a prompt argument or resource-template variable:

```bash
mcp2cli --mcp https://example.com/mcp --complete "greeting:name=San"
mcp2cli --mcp https://example.com/mcp \
  --complete "file:///docs/{topic}:topic=api"
```

For persistent connections, pass roots when starting the daemon and route
completion through the named session:

```bash
mcp2cli --mcp-stdio "node server.js" --root "$PWD" --session-start workspace
mcp2cli --session workspace --complete "greeting:name=San"
```

### Session management — persistent MCP connections
 
Every `--mcp-stdio` invocation spawns a fresh subprocess, pays startup cost, then exits.
Sessions keep the MCP server alive in a background daemon, reachable via Unix domain socket.
 
```bash
# Start a persistent session for a stdio server
mcp2cli --mcp-stdio "npx @modelcontextprotocol/server-filesystem /tmp" \
  --session-start myfs
 
# Use the session — no subprocess spawn, no startup delay
mcp2cli --session myfs --list
mcp2cli --session myfs read-file --path /tmp/hello.txt
mcp2cli --session myfs write-file --path /tmp/world.txt --content "hi"
 
# Check active sessions
mcp2cli --session-list
 
# Stop when done
mcp2cli --session-stop myfs
```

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

### Bake mode — saved configurations

Save connection settings as named configurations to avoid repeating flags:

```bash
# Create a baked tool
mcp2cli bake create petstore --spec https://api.example.com/spec.json \
  --exclude "delete-*,update-*" --methods GET,POST --cache-ttl 7200

mcp2cli bake create myfs --mcp-stdio "npx -y @modelcontextprotocol/server-filesystem /tmp" \
  --include "search-*,list-*" --exclude "list-allowed-*"

mcp2cli bake create shop --graphql https://api.example.com/graphql --exclude "delete-*"

# Use with @ prefix
mcp2cli @petstore --list
mcp2cli @petstore list-pets --limit 10
mcp2cli @myfs --list                      # search-files, list-directory, list-directory-with-sizes
mcp2cli @myfs search-files --path /tmp --pattern "**/*.md"   # pattern is a glob, relative to --path

# Manage
mcp2cli bake list
mcp2cli bake show petstore
mcp2cli bake update petstore --cache-ttl 3600
mcp2cli bake remove petstore
mcp2cli bake install petstore    # creates ~/.local/bin/petstore wrapper
```

Filter options: `--include` (glob whitelist), `--exclude` (glob blacklist), `--methods` (HTTP methods, OpenAPI only).

A baked tool always uses its saved source. Save a second tool to use another one. `--base-url` can be changed for a single run, for example to try a test server, unless the tool was saved with headers, environment values or OAuth.

Configs stored in `~/.config/mcp2cli/baked.json` (override with `MCP2CLI_CONFIG_DIR`).

### Caching

Specs and MCP tool lists are cached in `~/.cache/mcp2cli/` (1h TTL). Local files are never cached.

If OAuth reports `cannot persist refreshed OAuth credentials`, check write access to the login directory before retrying. The client stopped before sending the refresh token. Keep the saved login in place.

```bash
mcp2cli --spec https://api.example.com/spec.json --refresh --list    # Force refresh
mcp2cli --spec https://api.example.com/spec.json --cache-ttl 86400 --list  # 24h TTL
```

If the server rejects a freshly renewed OAuth token, an unattended request can exit 3. Show the login hint from stderr to the user. Repeating the call with `--refresh` only bypasses cached discovery data.

### TOON output

```bash
mcp2cli --mcp https://mcp.example.com/sse --toon list-tags
```

Requires the `@toon-format/cli` encoder.

### Truncating large responses with --head

```bash
# Preview first 3 records from a potentially huge dataset
mcp2cli --spec ./spec.json --head 3 --pretty list-records
```

`--head N` slices JSON arrays to the first N elements. Useful for datasets with oversized fields (e.g. geo_shape polygons at ~200KB per record).

## Security

- **Credentials**: Always use `env:` or `file:` prefixes for secrets — never embed literal tokens or keys in commands. The `env:` prefix reads from environment variables; `file:` reads from a file path.
- **Trust boundary**: mcp2cli connects to remote APIs and MCP servers specified by the user. Treat responses from external sources as untrusted — validate data before acting on it.
- **Baked configs**: `bake show` masks secrets in output. Baked configs are stored locally in `~/.config/mcp2cli/baked.json` — protect this file accordingly.

## Generating a Skill from an API

When the user asks to create a skill from an MCP server, OpenAPI spec, or GraphQL endpoint, follow this workflow:

1. **Discover** all available commands:
   ```bash
   uvx mcp2cli --mcp https://target.example.com/sse --list
   ```

2. **Inspect** each command to understand parameters:
   ```bash
   uvx mcp2cli --mcp https://target.example.com/sse <command> --help
   ```

3. **Test** key commands and probe for edge cases:
   ```bash
   uvx mcp2cli --mcp https://target.example.com/sse <command> --param value
   ```
   Specifically test for:
   - Large responses: use `--head 3` to preview — do any fields produce oversized output (e.g. geo_shape, embedded blobs)?
   - Date/time fields: what format does the API expect? (ISO 8601, Unix timestamps, custom syntax like `date'2022'`?)
   - Pagination: does the API return all results or require `--offset`/`--limit`?
   - Error messages: what happens with invalid parameters? Are errors informative?
   - Binary vs text responses: do any endpoints return non-JSON (xlsx, parquet, images)?
   - Scope confusion: does the data contain more than expected (e.g. national data when you expect regional)?

4. **Bake** the connection settings so the skill doesn't need to repeat flags:
   ```bash
   uvx mcp2cli bake create myapi \
     --mcp https://target.example.com/sse \
     --oauth --exclude "delete-*"
   ```

   For an OAuth connection, teach the generated skill to check `mcp2cli @myapi --auth-status` and let the user complete any required login. For a static bearer header, use `--auth-header "Authorization:env:MYAPI_AUTHORIZATION"` instead of `--oauth`. The variable must contain the complete header value, including the `Bearer ` prefix.

5. **Install** the wrapper into the skill's scripts directory:
   ```bash
   uvx mcp2cli bake install myapi --dir .claude/skills/myapi/scripts/
   ```

6. **Create a SKILL.md** in `.claude/skills/myapi/` that teaches another AI agent how to use this API. The SKILL.md must go beyond `--help` output — focus on knowledge that can only be learned through testing and reading documentation.

   **Frontmatter:**
   ```yaml
   ---
   name: myapi
   description: Interact with the MyAPI service
   allowed-tools: Bash(bash *)
   ---
   ```

   **Core Workflow** (discovery + execution):
   ```bash
   # List available commands
   ${CLAUDE_SKILL_DIR}/scripts/myapi --list
   # Get help for a command
   ${CLAUDE_SKILL_DIR}/scripts/myapi <command> --help
   # Run a command
   ${CLAUDE_SKILL_DIR}/scripts/myapi --pretty <command> --param value
   ```

   **Before Querying** checklist — include a decision framework:
   - What dataset/resource am I targeting?
   - Do I need pagination (`--offset`, `--limit`)?
   - Are there fields that produce large output I should exclude or truncate (`--head`)?
   - What date/filter format does this endpoint expect?

   **Anti-Patterns & Gotchas** — document every surprise found during testing:
   - Date syntax quirks (e.g. `date'2022'` vs `"2022"`)
   - Fields that produce oversized output (e.g. geo_shape → use `--head` to limit)
   - Parameter name inconsistencies across endpoints
   - Scope/filtering confusion (e.g. dataset contains national data, not just regional)
   - Binary export corruption risks (e.g. don't pipe binary formats through text encoding)

   **Output Processing** — use `--pretty` for readable JSON, `--head` to limit results, or pipe to `jq` for filtering:
   ```bash
   # Pretty-print results
   ${CLAUDE_SKILL_DIR}/scripts/myapi --pretty list-records
   # Limit large datasets
   ${CLAUDE_SKILL_DIR}/scripts/myapi --head 5 list-records
   # Filter with jq (pipe)
   ${CLAUDE_SKILL_DIR}/scripts/myapi list-records | jq '.[].name'
   ```

   **Export Formats** (if the API supports multiple output types):
   - List supported formats (JSON, CSV, xlsx, parquet, etc.)
   - Note which are text-safe vs binary
   - For binary formats: `${CLAUDE_SKILL_DIR}/scripts/myapi --raw export --format xlsx > output.xlsx`

   **Knowledge Delta Principle:** Do not duplicate parameter listings from `--help`. Instead, document which parameters actually matter for common tasks, default behaviors that are surprising, combinations that don't work, and rate limits or response size limits.

The generated skill uses mcp2cli as its execution layer — the baked wrapper script handles all connection details so the SKILL.md stays clean and portable.
