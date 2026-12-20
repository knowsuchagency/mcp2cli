use crate::Result;
use serde_json::{Value, json};
use std::{
    collections::HashSet,
    io::{BufRead, BufReader, Read},
    time::Duration,
};
use ureq::{
    Agent, Body,
    http::{HeaderMap, HeaderValue, Request, Response, Uri},
};

const PROTOCOL: &str = "2025-11-25";
const MAX_BYTES: u64 = 32 * 1024 * 1024;

pub struct Session {
    agent: Agent,
    url: Uri,
    headers: HeaderMap,
    id: u64,
}

impl Session {
    pub fn connect(url: &str, headers: HeaderMap) -> Result<Self> {
        let url: Uri = url.parse().map_err(|_| "invalid MCP URL")?;
        if !matches!(url.scheme_str(), Some("http" | "https"))
            || url.authority().is_none_or(|a| a.as_str().contains('@'))
        {
            return Err("expected HTTP(S) MCP URL without userinfo".into());
        }
        let agent = Agent::config_builder()
            .max_redirects(0)
            .http_status_as_error(false)
            .timeout_global(Some(Duration::from_secs(60)))
            .timeout_connect(Some(Duration::from_secs(10)))
            .build()
            .into();
        let mut session = Self {
            agent,
            url,
            headers,
            id: 0,
        };
        let mut response = session.send(
            "POST",
            &json!({
                "jsonrpc":"2.0", "id":0, "method":"initialize", "params": {
                    "protocolVersion": PROTOCOL, "capabilities": {},
                    "clientInfo": {"name":"mcp2cli", "version": env!("CARGO_PKG_VERSION")}
                }
            }),
        )?;
        if let Some(session_id) = response.headers_mut().remove("mcp-session-id") {
            session.headers.insert("mcp-session-id", session_id);
        }
        let mut remaining = MAX_BYTES;
        let init = decode(response, 0, &mut remaining)?;
        let version = init["protocolVersion"]
            .as_str()
            .ok_or("missing MCP version")?;
        if !matches!(
            version,
            PROTOCOL | "2025-06-18" | "2025-03-26" | "2024-11-05"
        ) {
            return Err("unsupported MCP version".into());
        }
        session.headers.insert(
            "mcp-protocol-version",
            HeaderValue::from_str(version).unwrap(),
        );
        session.send(
            "POST",
            &json!({"jsonrpc":"2.0", "method":"notifications/initialized"}),
        )?;
        Ok(session)
    }

    fn send(&self, method: &str, message: &Value) -> Result<Response<Body>> {
        let mut request = Request::builder()
            .method(method)
            .uri(&self.url)
            .header("accept", "application/json, text/event-stream");
        for (name, value) in &self.headers {
            request = request.header(name, value);
        }
        let body = if message.is_null() {
            Vec::new()
        } else {
            request = request.header("content-type", "application/json");
            serde_json::to_vec(message).map_err(|_| "cannot serialize RPC request")?
        };
        let request = request
            .body(body.as_slice())
            .map_err(|_| "invalid HTTP request")?;
        // Transport errors and response bodies can include a signed endpoint URL.
        let response = self
            .agent
            .run(request)
            .map_err(|_| "MCP HTTP request failed")?;
        if !response.status().is_success() {
            return Err(format!("MCP HTTP {}", response.status()));
        }
        Ok(response)
    }

    fn rpc(&mut self, method: &str, params: Value, remaining: &mut u64) -> Result<Value> {
        self.id += 1;
        let mut request = json!({"jsonrpc":"2.0", "id":self.id, "method":method});
        request["params"] = params;
        decode(self.send("POST", &request)?, self.id, remaining)
    }

    pub fn tools(&mut self) -> Result<Vec<Value>> {
        let mut remaining = MAX_BYTES;
        let mut tools = Vec::new();
        let mut seen = HashSet::new();
        let mut params = json!({});
        for _ in 0..1024 {
            let mut page = self.rpc("tools/list", params, &mut remaining)?;
            tools.append(
                page["tools"]
                    .as_array_mut()
                    .ok_or("invalid tools/list result")?,
            );
            match &page["nextCursor"] {
                Value::Null => return Ok(tools),
                Value::String(cursor) if cursor.is_empty() => return Ok(tools),
                Value::String(cursor) if seen.insert(cursor.clone()) => {
                    params = json!({"cursor":cursor})
                }
                _ => return Err("invalid or repeated tools/list cursor".into()),
            }
        }
        Err("too many tools/list pages".into())
    }

    pub fn call(&mut self, name: &str, arguments: Value) -> Result<Value> {
        let mut remaining = MAX_BYTES;
        let mut params = json!({"name":name});
        params["arguments"] = arguments;
        self.rpc("tools/call", params, &mut remaining)
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        if self.headers.contains_key("mcp-session-id") {
            let _ = self.send("DELETE", &Value::Null);
        }
    }
}

fn decode(mut response: Response<Body>, id: u64, remaining: &mut u64) -> Result<Value> {
    let sse = response
        .body()
        .mime_type()
        .is_some_and(|m| m.eq_ignore_ascii_case("text/event-stream"));
    let mut input = response.body_mut().as_reader().take(*remaining + 1);
    let result = if sse {
        read_events(BufReader::new(&mut input), id)
    } else {
        let mut bytes = Vec::new();
        input
            .read_to_end(&mut bytes)
            .map_err(|_| "failed to read MCP response")?;
        envelope(&bytes, id)
            .and_then(|value| value.ok_or_else(|| "missing matching RPC response".into()))
    };
    *remaining = input
        .limit()
        .checked_sub(1)
        .ok_or("MCP response too large")?;
    result
}

fn read_events(mut reader: impl BufRead, id: u64) -> Result<Value> {
    let mut data = String::new();
    let mut line = String::new();
    loop {
        line.clear();
        let eof = reader
            .read_line(&mut line)
            .map_err(|_| "failed to read MCP event stream")?
            == 0;
        let line = line.trim_end_matches(['\r', '\n']);
        if line.is_empty() && !data.is_empty() {
            if let Some(result) = envelope(data.as_bytes(), id)? {
                return Ok(result);
            }
            data.clear();
        } else if let Some(field) = line.strip_prefix("data:") {
            data.push_str(field.strip_prefix(' ').unwrap_or(field));
            data.push('\n');
        }
        if eof {
            return Err("stream ended without matching RPC response".into());
        }
    }
}

fn envelope(bytes: &[u8], id: u64) -> Result<Option<Value>> {
    let mut message: Value = serde_json::from_slice(bytes).map_err(|_| "invalid MCP JSON")?;
    if message["jsonrpc"] != "2.0" {
        return Err("invalid JSON-RPC version".into());
    }
    if message["id"] != id || message.get("method").is_some() {
        return Ok(None);
    }
    if let Some(error) = message.get("error") {
        return Err(format!(
            "MCP RPC error {}",
            error["code"].as_i64().unwrap_or_default()
        ));
    }
    if !message["result"].is_object() {
        return Err("missing MCP result".into());
    }
    Ok(Some(message["result"].take()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn event_stream_stops_at_matching_reply() {
        let stream = concat!(
            ": heartbeat\r\n\r\n",
            "data: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/progress\"}\n\n",
            "data: {\"jsonrpc\":\"2.0\",\"id\":2,\"result\":{\"n\":0}}\n\n",
            "event: message\r\ndata: {\"jsonrpc\":\"2.0\",\"id\":3,\r\n",
            "data: \"result\":{\"n\":1}}\r\n\r\ndata: not-json\n\n",
        );
        assert_eq!(read_events(stream.as_bytes(), 3).unwrap(), json!({"n":1}));
    }
}
