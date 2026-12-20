mod mcp;
mod tools;

use serde_json::Value;
use std::{env, fs, process::ExitCode};
use ureq::http::{HeaderMap, HeaderName, HeaderValue};

type Result<T, E = String> = std::result::Result<T, E>;

const HELP: &str = "Usage: mcp2cli --mcp URL [OPTIONS] [TOOL [FLAGS]]
  --mcp URL                   Streamable HTTP endpoint (or env:NAME)
  --auth-header K:VALUE       Repeatable; literal, env:NAME or file:PATH
  --transport streamable      Use Streamable HTTP
  --refresh                   Rediscover tools (always fresh)
  --list                      List available tools
  --search TEXT               Filter by name or description
  --sort alpha|default        Alphabetical or discovery order
  --top N                     Show first N tools
  --compact                   Names only
  --verbose                   Full descriptions
  --schema NAME               Print raw tool definition
  --json                      JSON list or full MCP result envelope
  --pretty                    Indent JSON output
  --raw                       Print unparsed text
  --help, -h                  Show help; TOOL --help for tool flags
  --version                   Print version
  TOOL --stdin | --req-json OBJECT   Merge JSON arguments with flags";

fn secret(raw: &str) -> Result<String> {
    if let Some(name) = raw.strip_prefix("env:") {
        env::var(name).map_err(|_| "missing or invalid environment variable".into())
    } else if let Some(path) = raw.strip_prefix("file:") {
        let data = fs::read_to_string(path).map_err(|_| "cannot read secret file")?;
        Ok(data.trim_end_matches(['\r', '\n']).into())
    } else {
        Ok(raw.into())
    }
}

fn header(headers: &mut HeaderMap, raw: &str) -> Result<()> {
    let (name, value) = raw.split_once(':').ok_or("expected header K:VALUE")?;
    let name = HeaderName::from_bytes(name.trim().as_bytes()).map_err(|_| "invalid header name")?;
    if matches!(
        name.as_str(),
        "host"
            | "connection"
            | "transfer-encoding"
            | "content-length"
            | "content-type"
            | "accept"
            | "mcp-session-id"
            | "mcp-protocol-version"
    ) {
        return Err("reserved HTTP header".into());
    }
    let mut value =
        HeaderValue::from_str(&secret(value.trim())?).map_err(|_| "invalid header value")?;
    value.set_sensitive(true);
    headers.append(name, value);
    Ok(())
}

#[derive(Default)]
struct Options {
    json: bool,
    pretty: bool,
    raw: bool,
    verbose: bool,
    compact: bool,
    alpha: bool,
    top: Option<usize>,
    search: Option<String>,
}

fn emit(value: &Value, pretty: bool) {
    if pretty {
        println!("{value:#}");
    } else {
        println!("{value}");
    }
}

fn output(mut result: Value, opts: &Options) -> Result<ExitCode> {
    let failed = result["isError"].as_bool().unwrap_or(false);
    if opts.json {
        if result.get("isError").is_none() {
            result["isError"] = false.into();
        }
        emit(&result, opts.pretty);
        return Ok(if failed {
            ExitCode::FAILURE
        } else {
            ExitCode::SUCCESS
        });
    }
    let mut text = String::new();
    for block in result["content"].as_array().into_iter().flatten() {
        if !text.is_empty() {
            text.push('\n');
        }
        if let Some(data) = block["text"].as_str().or_else(|| block["data"].as_str()) {
            text.push_str(data);
        } else if let Some(uri) = block["uri"].as_str() {
            if let Some(name) = block["name"].as_str() {
                text.push_str(name);
                text.push_str(": ");
            }
            text.push_str(uri);
        }
    }
    let structured = &result["structuredContent"];
    if failed {
        return Err(if !text.is_empty() {
            text
        } else if !structured.is_null() {
            structured.to_string()
        } else {
            "tool failed".into()
        });
    }
    if text.is_empty() && !structured.is_null() {
        emit(structured, opts.pretty);
    } else if !opts.raw
        && let Ok(value) = serde_json::from_str(&text)
    {
        emit(&value, opts.pretty);
    } else {
        println!("{text}");
    }
    Ok(ExitCode::SUCCESS)
}

fn run() -> Result<ExitCode> {
    let args: Vec<_> = env::args().skip(1).collect();
    let mut rest = args.iter().map(String::as_str);
    let mut opts = Options::default();
    let mut url = None;
    let mut headers = HeaderMap::new();
    let mut schema = None;
    let mut command = None;
    let mut list = false;
    while let Some(arg) = rest.next() {
        if !arg.starts_with('-') {
            command = Some(arg);
            break;
        }
        let (key, inline) = arg
            .split_once('=')
            .map_or((arg, None), |(k, v)| (k, Some(v)));
        let mut value = || {
            inline
                .or_else(|| rest.next())
                .ok_or_else(|| format!("missing value for {key}"))
        };
        match key {
            "--mcp" => url = Some(secret(value()?)?),
            "--auth-header" => header(&mut headers, value()?)?,
            "--schema" => schema = Some(value()?),
            "--transport" => {
                if value()? != "streamable" {
                    return Err("expected --transport streamable".into());
                }
            }
            "--sort" => {
                opts.alpha = match value()? {
                    "alpha" => true,
                    "default" => false,
                    _ => return Err("expected --sort alpha or default".into()),
                }
            }
            "--top" => {
                opts.top = Some(
                    value()?
                        .parse()
                        .map_err(|_| "expected non-negative --top")?,
                )
            }
            "--search" => opts.search = Some(value()?.to_lowercase()),
            _ if inline.is_some() => return Err(format!("unexpected option {key}")),
            "--help" | "-h" => {
                println!("{HELP}");
                return Ok(ExitCode::SUCCESS);
            }
            "--version" => {
                println!("mcp2cli {}", env!("CARGO_PKG_VERSION"));
                return Ok(ExitCode::SUCCESS);
            }
            "--refresh" => (),
            "--list" => list = true,
            "--json" => opts.json = true,
            "--raw" => opts.raw = true,
            "--pretty" => opts.pretty = true,
            "--verbose" => opts.verbose = true,
            "--compact" => opts.compact = true,
            _ => return Err(format!("unknown option {key}")),
        }
    }
    let mut session = mcp::Session::connect(&url.ok_or("--mcp URL required")?, headers)?;
    let catalog = tools::catalog(session.tools()?)?;
    if let Some(query) = schema
        .or(command)
        .filter(|_| schema.is_some() || !(list || opts.search.is_some()))
    {
        let tool = catalog
            .iter()
            .find(|t| t.wire() == query)
            .or_else(|| catalog.iter().find(|t| t.name.eq_ignore_ascii_case(query)))
            .ok_or_else(|| format!("unknown tool {query}"))?;
        if schema.is_some() {
            emit(&tool.definition, opts.pretty);
        } else if let Some(arguments) = tool.arguments(rest, opts.pretty)? {
            return output(session.call(tool.wire(), arguments)?, &opts);
        }
    } else {
        tools::list(catalog, &opts);
    }
    Ok(ExitCode::SUCCESS)
}

fn main() -> ExitCode {
    run().unwrap_or_else(|error| {
        eprintln!("Error: {error}");
        ExitCode::FAILURE
    })
}
