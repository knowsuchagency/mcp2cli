import { readFileSync } from "node:fs"
import { CliError, object, type Tool } from "./mcp.ts"

function kebab(name: string) {
  return name.replace(/([a-z0-9])([A-Z])/g, "$1-$2").replaceAll("_", "-").toLowerCase()
}

export function commands(tools: Tool[]) {
  const entries = tools.map(tool => ({ name: kebab(tool.name), tool }))
  const reserved = new Set(entries.map(entry => entry.name))
  if (reserved.size === entries.length) return entries
  // Resolve collisions independently of discovery order without stealing natural names.
  const next = new Map<string, number>()
  for (const entry of entries.toSorted((a, b) => a.tool.name < b.tool.name ? -1 : a.tool.name > b.tool.name ? 1 : 0)) {
    const base = entry.name
    let n = next.get(base) ?? 1
    if (n > 1) {
      while (reserved.has(`${base}-${n}`)) n++
      entry.name = `${base}-${n}`
    }
    next.set(base, n + 1)
  }
  return entries
}

type Schema = Record<string, unknown>

function resolve(node: unknown, root: Schema, depth = 0): Schema {
  if (!object(node) || depth > 32) return {}
  const ref = node.$ref
  if (typeof ref === "string" && ref.startsWith("#/")) {
    let target: unknown = root
    for (const part of ref.slice(2).split("/")) {
      const key = part.replaceAll("~1", "/").replaceAll("~0", "~")
      if (!object(target) || !Object.hasOwn(target, key)) return node
      target = target[key]
    }
    const base = resolve(target, root, depth + 1)
    const merged = { ...base, ...node }
    if (object(base.properties) && object(node.properties)) merged.properties = { ...base.properties, ...node.properties }
    if (Array.isArray(base.required) && Array.isArray(node.required)) merged.required = [...base.required, ...node.required]
    return merged
  }
  const union = node.anyOf ?? node.oneOf
  if (!node.type && Array.isArray(union) && union.length === 2) {
    const concrete = union.filter(branch => branch?.type !== "null")
    if (concrete.length === 1) return { ...resolve(concrete[0], root, depth + 1), ...node }
  }
  return node
}

function kind({ type }: Schema): string | undefined {
  if (typeof type === "string") return type
  if (Array.isArray(type)) {
    const types = type.filter(t => t !== "null")
    if (types.length === 1) return types[0]
  }
}

function label(schema: Schema, type = kind(schema)) {
  if (type === "integer") return "int"
  if (type === "number") return "float"
  if (type === "boolean") return "boolean"
  if (!type) {
    const values = schema.enum
    if (Array.isArray(values) && values.length && values.every(v => typeof v === "number")) return values.every(Number.isInteger) ? "int" : "float"
    const union = schema.anyOf ?? schema.oneOf
    if (Array.isArray(union)) {
      const types = new Set(union.flatMap(branch => branch?.type))
      types.delete("null")
      const labels = []
      if (types.delete("integer")) labels.push("int")
      if (types.delete("number")) labels.push("float")
      if (types.size) labels.push("str")
      if (labels.length) return labels.join("|")
    }
  }
  return "str"
}

export function parameters(tool: Tool) {
  const root = tool.inputSchema ?? {}
  const { required, properties } = resolve(root, root)
  if (!object(properties)) return []
  const natural = new Set(Object.keys(properties).map(kebab))
  const used = new Set(["help", "stdin", "req-json"])
  return Object.entries(properties).map(([key, node]) => {
    let name = kebab(key)
    if (used.has(name)) {
      const stem = `arg-${name}`
      name = stem
      for (let n = 2; used.has(name) || natural.has(name); n++) name = `${stem}-${n}`
    }
    used.add(name)
    const schema = resolve(node, root)
    const type = kind(schema)
    const suffix = type === "object" || type === "array" ? ` (JSON ${type})` : ""
    const info = {
      name, type: label(schema, type), required: Array.isArray(required) && required.includes(key),
      description: (schema.description || key) + suffix, location: "tool_input",
      choices: Array.isArray(schema.enum) && schema.enum.length ? schema.enum : undefined,
    }
    return { key, schema, info }
  })
}

export interface Parameter {
  key: string
  schema: Schema
  info: {
    name: string
    type: string
    required: boolean
    description: string
    choices?: unknown[]
  }
}
type Params = Parameter[]

export function help(name: string, tool: Tool, params: Params) {
  console.log(`Usage: mcp2cli [options] ${name} [--stdin | --req-json JSON] [flags]\n${tool.description ?? ""}`)
  if (!params.some(p => p.info.name === "schema")) console.log("  --schema  Print the raw tool definition")
  for (const { info } of params) {
    const flag = info.type === "boolean" ? (params.some(p => p.info.name === `no-${info.name}`) ? "" : ` | --no-${info.name}`) : ` <${info.type}>`
    const choices = info.choices ? ` [${info.choices.join(", ")}]` : ""
    console.log(`  --${info.name}${flag}${info.required ? " (required)" : ""}  ${info.description}${choices}`)
  }
}

function parseJSON(text: string, flag: string): unknown {
  try { return JSON.parse(text) } catch { throw new CliError(`Invalid JSON for ${flag}`) }
}

function convert(text: string, schema: Schema, flag: string): unknown {
  const type = kind(schema)
  if (type === "array") {
    if (text.trimStart().startsWith("[")) return parseJSON(text, flag)
    const item = object(schema.items) ? schema.items : {}
    return text.split(",").map(s => convert(s.trim(), item, flag))
  }
  if (type === "object") {
    const value = parseJSON(text, flag)
    if (!object(value)) throw new CliError(`Expected a JSON object for ${flag}`)
    return value
  }
  if (type === "boolean") {
    if (/^(true|1|yes)$/i.test(text)) return true
    if (/^(false|0|no)$/i.test(text)) return false
    throw new CliError(`Expected boolean for ${flag}`)
  }
  const spec = label(schema)
  if (spec.startsWith("int") || spec.startsWith("float")) {
    const num = Number(text)
    if (/^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/.test(text) && Number.isFinite(num) && (spec.includes("float") || Number.isSafeInteger(num))) return num
    if (!spec.includes("str")) throw new CliError(`Expected ${spec} for ${flag}`)
  }
  if (!type && /^[\[{]/.test(text.trimStart())) {
    try { return JSON.parse(text) } catch { /* Untyped input can also be plain text. */ }
  }
  return text
}

// Translate Python's negative switches, aliases, CSV arrays and input sources
// into Alchemy flags. Keep request JSON separate: Alchemy normally overrides it.
export function prepare(args: string[], params: Params, names: string[]) {
  const flags = new Map(params.map((p, i) => [`--${p.info.name}`, i]))
  let source: string | undefined, json: string | undefined
  const argv: string[] = []
  for (let i = 0; i < args.length; i++) {
    const [flag, inline] = args[i].split(/=(.*)/s)
    function take() {
      if (inline !== undefined) return inline
      if (args[i + 1] === undefined || args[i + 1].startsWith("--")) throw new CliError(`Missing value for ${flag}`)
      return args[++i]
    }
    if (flag === "--stdin" || flag === "--req-json") {
      if (source) throw new CliError("Specify only one of --stdin and --req-json")
      source = flag
      if (flag === "--req-json") json = take()
      else if (inline !== undefined) throw new CliError("--stdin takes no value")
      continue
    }
    const negative = !flags.has(flag) && flag.startsWith("--no-")
    const index = flags.get(negative ? `--${flag.slice(5)}` : flag)
    if (index === undefined) throw new CliError(`Unknown flag ${flag}`)
    const { info, schema } = params[index]
    const target = `--${names[index]}`
    if (negative && (info.type !== "boolean" || inline !== undefined)) throw new CliError(`Invalid switch ${flag}`)
    if (info.type === "boolean" && inline === undefined) {
      argv.push(`${target}=${!negative}`)
    } else {
      const text = take()
      const value = kind(schema) === "string" || info.type === "int" || info.type === "float"
        ? text : JSON.stringify(convert(text, schema, flag))
      argv.push(`${target}=${value}`)
    }
  }
  const request = source ? parseJSON(json ?? readFileSync(0, "utf8"), source) : {}
  if (!object(request)) throw new CliError(`${source} expects a JSON object`)
  return { source, request, argv }
}
