import { kebab, toCli } from "@alchemy.run/domain/Cli"
import * as Query from "@alchemy.run/domain/Query"
import * as BunServices from "@effect/platform-bun/BunServices"
import * as Command from "effect/cli/Command"
import * as Console from "effect/Console"
import * as Effect from "effect/Effect"
import * as RpcGroup from "effect/rpc/RpcGroup"
import * as Schema from "effect/Schema"
import { isDeepStrictEqual } from "node:util"
import { CliError, failure, type Tool } from "./mcp.ts"
import { prepare, type Parameter } from "./tools.ts"

type Payload = Record<string, unknown>

function field({ schema, info }: Parameter) {
  if (info.type === "int") return Schema.Int
  if (info.type === "float") return Schema.Finite
  if (info.type === "boolean") return Schema.Boolean
  if (schema.type === "string") return Schema.String
  return Schema.Unknown
}

// A discovered tool is a one-shot Alchemy query. Only build the selected
// command, so unrelated tools can't collide with the parser's reserved flags.
export function dispatch(tool: Tool, args: string[], params: Parameter[], call: (input: Payload) => Effect.Effect<Payload, CliError>) {
  return Effect.gen(function* () {
    // Escape names only when Alchemy reserves or normalizes them differently.
    const names = params.map(({ info: { name } }, i) =>
      /^[a-z][a-z0-9-]*$/.test(name) && !name.startsWith("mcp-field-") &&
      !["json", "version", "wizard", "completions", "log-level", "at-least", "input", "constructor"].includes(name)
        ? name : `mcp-field-${i}`)
    const { request, source, argv } = yield* Effect.try({ try: () => prepare(args, params, names), catch: failure })
    const input = Object.fromEntries(params.map((p, i) => {
      const schema = field(p)
      const required = p.info.required && !Object.hasOwn(request, p.key)
      return [names[i], required ? schema : Schema.optionalKey(schema)]
    }))
    const query = Query.make(tool.name, { input, success: Schema.Unknown }, { description: tool.description })
    const ask = (fields: Payload) => Effect.gen(function* () {
      for (const [i, { key, info }] of params.entries()) {
        const value = fields[names[i]]
        if (value === undefined) continue
        if (info.choices && !info.choices.includes(value)) return yield* Effect.fail(new CliError(`Invalid choice for --${info.name}`))
        if (Object.hasOwn(request, key) && !isDeepStrictEqual(request[key], value)) {
          return yield* Effect.fail(new CliError(`--${info.name} conflicts with ${source}`))
        }
        Object.defineProperty(request, key, { value, enumerable: true })
      }
      return yield* call(request)
    })
    const api = {
      apiName: "mcp2cli", annotations: {}, serves: [query], group: RpcGroup.make(query.rpc),
      client: Effect.succeed({ [tool.name]: ask }),
    }
    const cli = toCli(api, { expose: [tool.name] })
    if (params.length === 0) argv.push("--json", '{"input":{}}')
    const service = yield* Console.Console
    let output: Payload | undefined
    // Alchemy writes the successful wire reply through Effect Console. Route it
    // back through the CLI's normal text/JSON formatter instead of printing twice.
    yield* Command.runWith(cli, { version: "3.12.0" })([kebab(tool.name), ...argv]).pipe(
      Effect.provide(BunServices.layer),
      Effect.provideService(Console.Console, {
        ...service,
        log: text => { output = JSON.parse(text) },
        error: message => { if (typeof message !== "string") service.error(message) },
      }),
      Effect.mapError(error => new CliError(error._tag === "UserError" ? error.userMessage : `Invalid arguments for ${tool.name}`)),
    )
    if (!output) return yield* Effect.fail(new CliError("Missing tool result"))
    return output
  })
}
