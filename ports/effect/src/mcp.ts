import * as Effect from "effect/Effect"
import { readFileSync } from "node:fs"

export class CliError extends Error {}

// Never surface fetch, JSON parser or header errors containing credentials or bodies.
export function failure(error: unknown): CliError {
  return error instanceof CliError ? error : new CliError("MCP request failed or timed out")
}

export function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

export interface Tool {
  name: string
  description?: string
  inputSchema?: Record<string, unknown>
}

function resolve(value: string) {
  if (value.startsWith("env:")) {
    const resolved = process.env[value.slice(4)]
    if (resolved === undefined) throw new CliError("Environment variable is not set")
    return resolved
  }
  if (value.startsWith("file:")) {
    try {
      return readFileSync(value.slice(5), "utf8").replace(/[\r\n]+$/, "")
    } catch {
      throw new CliError("Cannot read secret file")
    }
  }
  return value
}

function connect(endpoint: string, auth: string[]) {
  const url = URL.parse(resolve(endpoint))
  if (!url || !["http:", "https:"].includes(url.protocol) || url.username || url.password) {
    throw new CliError("Expected an HTTP(S) MCP URL without embedded user information")
  }
  const headers = new Headers({ accept: "application/json, text/event-stream", "content-type": "application/json" })
  for (const pair of auth) {
    const colon = pair.indexOf(":")
    const key = pair.slice(0, colon).trim().toLowerCase()
    if (colon < 1 || !/^[!#$%&'*+.^_`|~\w-]+$/.test(key) ||
        ["host", "connection", "transfer-encoding", "content-length", "mcp-session-id", "mcp-protocol-version"].includes(key)) {
      throw new CliError("Invalid --auth-header; expected NAME:VALUE")
    }
    const value = resolve(pair.slice(colon + 1).trim())
    if (/[\r\n\0]/.test(value)) throw new CliError("Invalid header value")
    headers.set(key, value)
  }
  return new Session(url, headers)
}

const maxBytes = 32 * 1024 * 1024

function match(text: string, id: number) {
  let message: unknown
  try { message = JSON.parse(text) } catch { throw new CliError("Invalid JSON-RPC response") }
  if (!object(message) || message.jsonrpc !== "2.0") throw new CliError("Invalid JSON-RPC message")
  if (message.id !== id || "method" in message) return
  if (object(message.error)) {
    const code = message.error.code
    throw new CliError(`MCP server returned a JSON-RPC error${typeof code === "number" ? ` (${code})` : ""}`)
  }
  if (!object(message.result)) throw new CliError("Missing JSON-RPC result")
  return message.result
}

async function responseResult(response: Response, id: number, budget: { remaining: number }) {
  const type = response.headers.get("content-type")?.split(";", 1)[0].trim().toLowerCase()
  const events = type === "text/event-stream"
  if (!events && type !== "application/json") throw new CliError("Unexpected MCP response format")
  if (!response.body) throw new CliError("Missing response body")
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let text = "", data = "", scanned = 0
  try {
    while (true) {
      const { done, value } = await reader.read()
      budget.remaining -= value?.byteLength ?? 0
      if (budget.remaining < 0) throw new CliError("MCP response exceeds 32 MiB")
      text += decoder.decode(value, { stream: !done })
      if (events) {
        // A stream may stay open after our reply. Stop at the matching event.
        let start = 0
        const separator = /\r\n|\r(?!$)|\n/g
        separator.lastIndex = scanned
        for (const newline of text.matchAll(separator)) {
          const line = text.slice(start, newline.index)
          start = newline.index + newline[0].length
          if (line === "") {
            if (data.trim()) {
              const result = match(data, id)
              if (result) return result
            }
            data = ""
          } else if (line.startsWith("data:")) {
            data += line.slice(line[5] === " " ? 6 : 5) + "\n"
          }
        }
        text = text.slice(start)
        scanned = text.endsWith("\r") ? text.length - 1 : text.length
      }
      if (done) break
    }
    const result = match(events ? data || text.replace(/^data: ?/, "") : text, id)
    if (result) return result
    throw new CliError("No matching JSON-RPC reply")
  } finally {
    await reader.cancel()
    reader.releaseLock()
  }
}

const protocol = "2025-11-25"

class Session {
  private nextId = 0
  private readonly discoveryBudget = { remaining: maxBytes }
  constructor(private url: URL, private headers: Headers) {}

  post(method: string, params?: object) {
    return Effect.tryPromise({
      try: async (signal) => {
        const id = method === "notifications/initialized" ? undefined : ++this.nextId
        const response = await fetch(this.url, {
          method: "POST", headers: this.headers, redirect: "manual",
          signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
          body: JSON.stringify({ jsonrpc: "2.0", id, method, params }),
        })
        try {
          if (!response.ok) throw new CliError(`${method}: HTTP ${response.status}`)
          if (id === undefined) return {}
          if (method === "initialize") {
            const session = response.headers.get("mcp-session-id")
            if (session) this.headers.set("Mcp-Session-Id", session)
          }
          const budget = method === "tools/list" ? this.discoveryBudget : { remaining: maxBytes }
          const result = await responseResult(response, id, budget)
          if (method === "initialize") {
            const version = result.protocolVersion
            if (typeof version !== "string" || ![protocol, "2025-06-18", "2025-03-26", "2024-11-05"].includes(version)) {
              throw new CliError("Unsupported MCP protocol version")
            }
            this.headers.set("MCP-Protocol-Version", version)
          }
          return result
        } finally {
          if (!response.bodyUsed) await response.body?.cancel()
        }
      },
      catch: failure,
    })
  }

  close() {
    if (!this.headers.has("mcp-session-id")) return Effect.void
    return Effect.ignore(Effect.tryPromise(async () => {
      const response = await fetch(this.url, {
        method: "DELETE", headers: this.headers, redirect: "manual", signal: AbortSignal.timeout(3000),
      })
      await response.body?.cancel()
    }))
  }
}

function discover(session: Session) {
  return Effect.gen(function* () {
    yield* session.post("initialize", { protocolVersion: protocol, capabilities: {}, clientInfo: { name: "mcp2cli-effect", version: "3.12.0" } })
    yield* session.post("notifications/initialized")
    const tools: Tool[] = [], seen = new Set<string>()
    let cursor: string | undefined
    do {
      const page: Record<string, unknown> = yield* session.post("tools/list", cursor ? { cursor } : {})
      if (!Array.isArray(page.tools)) return yield* Effect.fail(new CliError("Invalid tools/list response"))
      for (const tool of page.tools) {
        if (typeof tool?.name !== "string") return yield* Effect.fail(new CliError("Invalid tool name"))
        tools.push(tool)
      }
      if (!page.nextCursor) break
      if (typeof page.nextCursor !== "string" || seen.has(page.nextCursor) || seen.size >= 999) {
        return yield* Effect.fail(new CliError("Invalid or excessive tools/list pagination"))
      }
      cursor = page.nextCursor
      seen.add(cursor)
    } while (cursor)
    return tools
  })
}

export function withTools(endpoint: string, auth: string[], run: (tools: Tool[], session: Session) => Effect.Effect<number, CliError>) {
  return Effect.acquireUseRelease(
    Effect.try({ try: () => connect(endpoint, auth), catch: failure }),
    session => Effect.flatMap(discover(session), tools => run(tools, session)),
    session => session.close(),
  )
}
