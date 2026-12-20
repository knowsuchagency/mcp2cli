use crate::{Options, Result, emit};
use serde_json::{Value, json};
use std::{collections::HashSet, io};

pub struct Tool {
    pub name: String,
    pub definition: Value,
}

fn kebab(wire: &str) -> String {
    let mut name = String::with_capacity(wire.len());
    let mut boundary = false;
    for c in wire.chars() {
        if boundary && c.is_ascii_uppercase() {
            name.push('-');
        }
        if c == '_' {
            name.push('-');
        } else {
            name.extend(c.to_lowercase());
        }
        boundary = c.is_ascii_lowercase() || c.is_ascii_digit();
    }
    name
}

pub fn catalog(definitions: Vec<Value>) -> Result<Vec<Tool>> {
    let mut tools = Vec::with_capacity(definitions.len());
    for definition in definitions {
        let name = kebab(definition["name"].as_str().ok_or("invalid tool name")?);
        tools.push(Tool { name, definition });
    }
    // Assign aliases in wire order, without taking another tool's natural name.
    let mut used: HashSet<_> = tools.iter().map(|t| t.name.clone()).collect();
    if used.len() != tools.len() {
        let mut indices: Vec<_> = (0..tools.len()).collect();
        indices.sort_by_key(|&i| (&tools[i].name, tools[i].wire()));
        let mut previous = String::new();
        let mut suffix = 2;
        for i in indices {
            let name = &mut tools[i].name;
            if *name != previous {
                previous.clone_from(name);
                suffix = 2;
                continue;
            }
            loop {
                let alias = format!("{name}-{suffix}");
                suffix += 1;
                if used.insert(alias.clone()) {
                    *name = alias;
                    break;
                }
            }
        }
    }
    Ok(tools)
}

pub fn list(mut tools: Vec<Tool>, opts: &Options) {
    if let Some(query) = &opts.search {
        tools.retain(|t| t.name.contains(query) || t.description().to_lowercase().contains(query));
    }
    if opts.alpha {
        tools.sort_unstable_by(|a, b| a.name.cmp(&b.name));
    }
    if let Some(top) = opts.top {
        tools.truncate(top);
    }
    if opts.json {
        let values = tools.into_iter().map(|t| {
            if opts.compact { return t.name.into(); }
            let parameters: Vec<_> = t.params().iter().map(Param::summary).collect();
            json!({"name":t.name,"toolName":t.wire(),"description":t.description(),"parameters":parameters})
        }).collect();
        emit(&Value::Array(values), opts.pretty);
    } else if opts.compact {
        for (i, t) in tools.iter().enumerate() {
            if i != 0 {
                print!(" ");
            }
            print!("{}", t.name);
        }
        println!();
    } else {
        if let Some(query) = &opts.search {
            if tools.is_empty() {
                println!("No tools matching '{query}'.");
                return;
            }
            println!("Tools matching '{query}':");
        } else {
            println!("Available tools:");
        }
        for tool in tools {
            let desc = tool.description();
            let short;
            let desc = if opts.verbose {
                desc
            } else {
                let line = desc.lines().next().unwrap_or_default();
                if line.chars().count() > 70 {
                    short = format!("{}...", line.chars().take(67).collect::<String>());
                    &short
                } else {
                    line
                }
            };
            println!("  {:40}  {desc}", tool.name);
        }
    }
}

struct Param<'a> {
    name: String,
    wire: &'a str,
    schema: &'a Value,
    description: &'a str,
    required: bool,
}

// Follow local schema references and Optional[T] wrappers, bounding cycles.
fn resolve<'a>(root: &'a Value, mut schema: &'a Value) -> &'a Value {
    for _ in 0..32 {
        if let Some(target) = schema["$ref"]
            .as_str()
            .and_then(|r| r.strip_prefix('#'))
            .and_then(|path| root.pointer(path))
        {
            schema = target;
            continue;
        }
        if let Some(branches) = union(schema) {
            let mut concrete = branches.iter().filter(|b| b["type"] != "null");
            if let Some(branch) = concrete.next()
                && concrete.next().is_none()
            {
                schema = branch;
                continue;
            }
        }
        break;
    }
    schema
}

fn union(schema: &Value) -> Option<&Vec<Value>> {
    schema["anyOf"]
        .as_array()
        .or_else(|| schema["oneOf"].as_array())
}

fn kind(schema: &Value) -> &str {
    match &schema["type"] {
        Value::String(t) => return t,
        Value::Array(types) => {
            let mut concrete = types
                .iter()
                .filter_map(Value::as_str)
                .filter(|&t| t != "null");
            if let Some(t) = concrete.next()
                && concrete.next().is_none()
            {
                return t;
            }
        }
        _ => (),
    }
    if let Some(values) = schema["enum"].as_array().filter(|v| !v.is_empty()) {
        if values.iter().all(|v| v.is_i64() || v.is_u64()) {
            return "integer";
        }
        if values.iter().all(Value::is_number) {
            return "number";
        }
    }
    ""
}

fn coerce(raw: &str, schema: &Value) -> Result<Value> {
    match kind(schema) {
        "integer" => raw
            .parse::<i64>()
            .map(Value::from)
            .or_else(|_| raw.parse::<u64>().map(Value::from))
            .map_err(|_| "expected integer".into()),
        "number" => raw
            .parse::<f64>()
            .ok()
            .filter(|n| n.is_finite())
            .map(Value::from)
            .ok_or_else(|| "expected finite number".into()),
        "boolean" => match raw.to_ascii_lowercase().as_str() {
            "true" | "1" | "yes" => Ok(true.into()),
            "false" | "0" | "no" => Ok(false.into()),
            _ => Err("expected boolean".into()),
        },
        "object" => serde_json::from_str::<Value>(raw)
            .ok()
            .filter(Value::is_object)
            .ok_or_else(|| "expected JSON object".into()),
        "array" => {
            if raw.trim_start().starts_with('[') {
                serde_json::from_str::<Value>(raw)
                    .ok()
                    .filter(Value::is_array)
                    .ok_or_else(|| "expected JSON array".into())
            } else {
                raw.split(',')
                    .map(|item| coerce(item.trim(), &schema["items"]))
                    .collect::<Result<Vec<_>>>()
                    .map(Value::Array)
            }
        }
        "" => {
            if let Some(branches) = union(schema) {
                for branch in branches {
                    if matches!(kind(branch), "integer" | "number")
                        && let Ok(value) = coerce(raw, branch)
                    {
                        return Ok(value);
                    }
                }
            }
            if raw.trim_start().starts_with(['[', '{'])
                && let Ok(value) = serde_json::from_str(raw)
            {
                return Ok(value);
            }
            Ok(raw.into())
        }
        _ => Ok(raw.into()),
    }
}

impl Param<'_> {
    fn summary(&self) -> Value {
        let (label, suffix) = match kind(self.schema) {
            "integer" => ("int", ""),
            "number" => ("float", ""),
            "boolean" => ("boolean", ""),
            "array" => ("str", " (JSON array)"),
            "object" => ("str", " (JSON object)"),
            _ => ("str", ""),
        };
        let mut info = json!({"name":self.name,"type":label,"required":self.required,
            "description":format!("{}{suffix}",self.description),"location":"tool_input"});
        if let Some(choices) = self.schema.get("enum") {
            info["choices"] = choices.clone();
        }
        info
    }
}

impl Tool {
    pub fn wire(&self) -> &str {
        self.definition["name"].as_str().unwrap()
    }
    fn description(&self) -> &str {
        self.definition["description"].as_str().unwrap_or_default()
    }
    fn schema(&self) -> &Value {
        let root = &self.definition["inputSchema"];
        resolve(root, root)
    }
    fn required(&self) -> impl Iterator<Item = &str> {
        self.schema()["required"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
    }
    fn params(&self) -> Vec<Param<'_>> {
        let mut used =
            HashSet::from(["help".to_owned(), "stdin".to_owned(), "req-json".to_owned()]);
        let props = self.schema()["properties"].as_object();
        props
            .into_iter()
            .flatten()
            .map(|(wire, original)| {
                let schema = resolve(&self.definition["inputSchema"], original);
                let mut name = kebab(wire);
                if !used.insert(name.clone()) {
                    let stem = format!("arg-{name}");
                    name.clone_from(&stem);
                    let mut suffix = 2;
                    while used.contains(&name)
                        || props.unwrap().keys().any(|key| kebab(key) == name)
                    {
                        name = format!("{stem}-{suffix}");
                        suffix += 1;
                    }
                    used.insert(name.clone());
                }
                if kind(schema) == "boolean" {
                    used.insert(format!("no-{name}"));
                }
                let description = original["description"]
                    .as_str()
                    .or_else(|| schema["description"].as_str())
                    .unwrap_or(wire);
                Param {
                    name,
                    schema,
                    wire,
                    description,
                    required: self.required().any(|key| key == wire),
                }
            })
            .collect()
    }

    fn help(&self, params: &[Param]) {
        println!(
            "Usage: mcp2cli --mcp URL {} [--stdin | --req-json OBJECT] [FLAGS]\n{}",
            self.name,
            self.description()
        );
        if !params.iter().any(|p| p.name == "schema") {
            println!("  --schema  Show raw tool definition");
        }
        for p in params {
            let label = match kind(p.schema) {
                "boolean" => format!("--{} / --no-{}", p.name, p.name),
                "" => format!("--{} VALUE", p.name),
                ty => format!("--{} {}", p.name, ty.to_uppercase()),
            };
            print!(
                "  {label:28} {}{}",
                p.description,
                if p.required { " (required)" } else { "" }
            );
            if let Some(choices) = p.schema.get("enum") {
                print!(" {choices}");
            }
            println!();
        }
    }

    pub fn arguments<'a>(
        &self,
        mut args: impl Iterator<Item = &'a str>,
        pretty: bool,
    ) -> Result<Option<Value>> {
        let params = self.params();
        let mut source = None;
        let mut flags = Vec::new();
        while let Some(arg) = args.next() {
            let (flag, inline) = arg
                .split_once('=')
                .map_or((arg, None), |(k, v)| (k, Some(v)));
            let mut value = || {
                inline
                    .or_else(|| args.next().filter(|v| !v.starts_with("--")))
                    .ok_or_else(|| format!("missing value for {flag}"))
            };
            match flag {
                "-h" | "--help" if inline.is_none() => {
                    self.help(&params);
                    return Ok(None);
                }
                "--schema" if inline.is_none() && !params.iter().any(|p| p.name == "schema") => {
                    emit(&self.definition, pretty);
                    return Ok(None);
                }
                "--stdin" | "--req-json" => {
                    if source.is_some() {
                        return Err("choose only one of --stdin or --req-json".into());
                    }
                    source = Some(if flag == "--stdin" {
                        if inline.is_some() {
                            return Err("--stdin takes no value".into());
                        }
                        None
                    } else {
                        Some(value()?)
                    });
                }
                _ => {
                    let name = flag.strip_prefix("--").ok_or("expected a --flag")?;
                    let p = params
                        .iter()
                        .find(|p| p.name == name)
                        .or_else(|| {
                            params.iter().find(|p| {
                                kind(p.schema) == "boolean"
                                    && name.strip_prefix("no-") == Some(&p.name)
                            })
                        })
                        .ok_or_else(|| format!("unknown flag {flag}"))?;
                    let parsed = if kind(p.schema) == "boolean" && inline.is_none() {
                        (name == p.name).into()
                    } else {
                        coerce(value()?, p.schema).map_err(|e| format!("{flag}: {e}"))?
                    };
                    if let Some(choices) = p.schema["enum"].as_array()
                        && !choices.contains(&parsed)
                    {
                        return Err(format!("invalid choice for {flag}"));
                    }
                    flags.push((p, parsed));
                }
            }
        }
        let mut data: Value = match source {
            Some(Some(raw)) => serde_json::from_str(raw).map_err(|_| "invalid --req-json JSON")?,
            Some(None) => {
                serde_json::from_reader(io::stdin().lock()).map_err(|_| "invalid --stdin JSON")?
            }
            None => json!({}),
        };
        let object = data
            .as_object_mut()
            .ok_or("expected JSON object for tool arguments")?;
        for (p, value) in flags {
            if let Some(old) = object.get(p.wire) {
                if old != &value {
                    return Err(format!("conflicting values for --{}", p.name));
                }
            } else {
                object.insert(p.wire.into(), value);
            }
        }
        for key in self.required() {
            if !object.contains_key(key) {
                return Err(format!(
                    "missing required argument --{}",
                    params
                        .iter()
                        .find(|p| p.wire == key)
                        .map_or(key, |p| &p.name)
                ));
            }
        }
        Ok(Some(data))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn aliases_survive_reordering_and_reserved_suffixes() {
        let tools = catalog(vec![
            json!({"name":"get_item"}),
            json!({"name":"getItem"}),
            json!({"name":"get-item-2"}),
        ])
        .unwrap();
        assert_eq!(tools[0].name, "get-item-3");
        assert_eq!(tools[1].name, "get-item");
        assert_eq!(tools[2].name, "get-item-2");
    }

    #[test]
    fn nullable_refs_and_negated_flags_merge_with_json() {
        let tool = Tool {
            name: "probe".into(),
            definition: json!({"name":"probe","inputSchema":{
                "$defs":{"Count":{"type":"integer"}},
                "properties":{"maxCount":{"anyOf":[{"type":"null"},{"$ref":"#/$defs/Count"}]},"enabled":{"type":"boolean"}},
                "required":["maxCount","enabled"]
            }}),
        };
        let args = [
            "--max-count",
            "-5",
            "--no-enabled",
            "--req-json",
            r#"{"enabled":false}"#,
        ];
        assert_eq!(
            tool.arguments(args.into_iter(), false).unwrap(),
            Some(json!({"maxCount":-5,"enabled":false}))
        );
        let conflict = [
            "--enabled",
            "--req-json",
            r#"{"enabled":false,"maxCount":1}"#,
        ];
        assert!(tool.arguments(conflict.into_iter(), false).is_err());
    }
}
