import * as Effect from "effect/Effect"
import { CliError, failure, withTools } from "./mcp.ts"
import { commands, help, parameters } from "./tools.ts"

const usage = `Usage: mcp2cli --mcp URL [options] [TOOL [flags]]
  --mcp URL                     Streamable HTTP endpoint (or env:NAME)
  --auth-header NAME:VALUE      Repeatable; VALUE may be env:NAME or file:PATH
  --transport streamable        Use Streamable HTTP
  --refresh                     Discover tools afresh (the default)
  --list | --search PATTERN     List tools or filter by name or description
  --sort alpha|default          Alphabetical or discovery order
  --top N                       Limit the list to N tools
  --compact | --verbose         Names only or full text descriptions
  --schema TOOL | TOOL --schema Print the raw MCP tool definition
  --json                        Emit full result envelopes or JSON lists
  --pretty | --raw              Indent JSON or print raw text
  TOOL --help                   Show the tool's flags
  TOOL --req-json JSON | --stdin  Merge JSON arguments with flags
  --version | --help`

function options(argv: string[]) {
  let endpoint = "", command = "", schema: string | undefined, search: string | undefined, top: number | undefined
  let alpha = false, list = false, compact = false, verbose = false, json = false, pretty = false, raw = false
  const auth: string[] = []
  let i = 0
  for (; i < argv.length; i++) {
    const [flag, inline] = argv[i].split(/=(.*)/s)
    if (!flag.startsWith("-")) { command = argv[i++]; break }
    function value() {
      const text = inline ?? argv[++i]
      if (!text || text.startsWith("--")) throw new CliError(`Missing value for ${flag}`)
      return text
    }
    if (inline !== undefined && !["--mcp", "--auth-header", "--transport", "--schema", "--search", "--top", "--sort"].includes(flag)) {
      throw new CliError(`Unexpected value for ${flag}`)
    }
    switch (flag) {
      case "--help": case "-h": console.log(usage); return
      case "--version": console.log("mcp2cli 3.12.0"); return
      case "--mcp": endpoint = value(); break
      case "--auth-header": auth.push(value()); break
      case "--transport": if (value() !== "streamable") throw new CliError("Expected --transport streamable"); break
      case "--refresh": break
      case "--schema": schema = value(); break
      case "--search": search = value().toLowerCase(); break
      case "--list": list = true; break
      case "--compact": compact = true; break
      case "--verbose": verbose = true; break
      case "--json": json = true; break
      case "--pretty": pretty = true; break
      case "--raw": raw = true; break
      case "--alpha": alpha = true; break
      case "--sort": {
        const sort = value()
        if (sort !== "alpha" && sort !== "default") throw new CliError("Expected --sort alpha or default")
        alpha = sort === "alpha"
        break
      }
      case "--top": {
        top = Number(value())
        if (!Number.isSafeInteger(top) || top < 0) throw new CliError("Expected a nonnegative integer for --top")
        break
      }
      default: throw new CliError(`Unknown option ${flag}`)
    }
  }
  if (!endpoint) throw new CliError("Provide --mcp URL or use --help")
  return { endpoint, auth, schema, search, list, top, compact, verbose, json, pretty, raw, alpha, command, args: argv.slice(i) }
}

const program = Effect.gen(function* () {
  const opts = yield* Effect.try({ try: () => options(process.argv.slice(2)), catch: failure })
  if (!opts) return 0
  const print = (data: unknown) => console.log(JSON.stringify(data, null, opts.pretty ? 2 : undefined))
  return yield* withTools(opts.endpoint, opts.auth, (tools, session) => Effect.gen(function* () {
    let entries = commands(tools)
    const name = opts.schema ?? opts.command
    if (!opts.schema && (opts.list || opts.search !== undefined || !name)) {
      const pattern = opts.search
      if (pattern) entries = entries.filter(({ name, tool }) => name.includes(pattern) || tool.description?.toLowerCase().includes(pattern))
      if (opts.alpha) entries.sort((a, b) => a.name < b.name ? -1 : a.name > b.name ? 1 : 0)
      if (opts.top !== undefined && entries.length > opts.top) entries.length = opts.top
      if (opts.compact) {
        const names = entries.map(e => e.name)
        if (opts.json) print(names)
        else console.log(names.join(" "))
      } else if (opts.json) {
        print(entries.map(({ name, tool }) => ({
          name, description: tool.description ?? "", toolName: tool.name,
          parameters: parameters(tool).map(p => p.info),
        })))
      } else {
        for (const { name, tool } of entries) {
          const desc = tool.description?.replace(/\s+/g, " ") ?? ""
          console.log(`  ${name.padEnd(40)}  ${!opts.verbose && desc.length > 70 ? desc.slice(0, 67) + "..." : desc}`)
        }
      }
      return 0
    }
    const entry = entries.find(e => e.tool.name === name) ?? entries.find(e => e.name === name.toLowerCase())
    if (!entry) return yield* Effect.fail(new CliError(`Unknown tool ${name}; see --list`))
    const { tool } = entry
    if (opts.schema) { print(tool); return 0 }
    const params = parameters(tool)
    if (opts.args.includes("--schema") && !params.some(p => p.info.name === "schema")) { print(tool); return 0 }
    if (opts.args.includes("--help") || opts.args.includes("-h")) { help(entry.name, tool, params); return 0 }
    const { dispatch } = yield* Effect.promise(() => import("./alchemy.ts"))
    const result = yield* dispatch(tool, opts.args, params, input => session.post("tools/call", { name: tool.name, arguments: input }))
    if (opts.json) print(result)
    else {
      const text = Array.isArray(result.content) ? result.content.filter(p => p.type === "text").map(p => p.text).join("\n") : ""
      const payload = text || result.structuredContent || ""
      if (result.isError) console.error("Error:", typeof payload === "string" ? payload || "Tool failed" : JSON.stringify(payload))
      else if (typeof payload !== "string") print(payload)
      else if (opts.raw) console.log(payload)
      else {
        try { print(JSON.parse(payload)) } catch { console.log(payload) }
      }
    }
    return result.isError ? 1 : 0
  }))
})

process.exitCode = await Effect.runPromise(program.pipe(Effect.catch(error => {
  console.error(`Error: ${error.message}`)
  return Effect.succeed(1)
})))
