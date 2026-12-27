package cli

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
)

func TestParamHeaderSchemaValidation(t *testing.T) {
	valid := `{"type":"object","properties":{"region":{"type":"string","x-mcp-header":"Region"},"x-mcp-header":{"type":"string"},"o":{"type":"object","properties":{"n":{"type":["integer","null"],"x-mcp-header":"N"}}}}}`
	if got, err := paramHeaders(json.RawMessage(valid)); err != nil || len(got) != 2 {
		t.Fatalf("valid schema: %v %v", got, err)
	}
	for _, property := range []string{
		`{"type":"number","x-mcp-header":"A"}`,
		`{"type":"string","x-mcp-header":""}`,
		`{"type":"string","x-mcp-header":"A B"}`,
		`{"type":"string","x-mcp-header":"A\r\nB"}`,
		`{"type":"array","items":{"type":"string","x-mcp-header":"A"}}`,
		`{"anyOf":[{"type":"string","x-mcp-header":"A"}]}`,
		`{"type":"object","properties":{"a":{"type":"string","x-mcp-header":"Q"},"b":{"type":"string","x-mcp-header":"q"}}}`,
	} {
		if _, err := paramHeaders(json.RawMessage(`{"properties":{"p":` + property + `}}`)); err == nil {
			t.Errorf("accepted %s", property)
		}
	}
}

func TestParamHeadersSentAndRetried(t *testing.T) {
	var methods []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg struct {
			ID     int
			Method string
		}
		json.NewDecoder(r.Body).Decode(&msg)
		methods = append(methods, msg.Method)
		reply := object{"jsonrpc": "2.0", "id": msg.ID}
		switch {
		case msg.Method == "tools/list":
			reply["result"] = object{"tools": []object{
				{"name": "q", "inputSchema": object{"properties": object{"region": object{"type": "string", "x-mcp-header": "Region"}}}},
				{"name": "bad", "inputSchema": object{"properties": object{"x": object{"type": "number", "x-mcp-header": "X"}}}},
			}}
		case r.Header.Get("Mcp-Param-Region") != "=?base64?IHVzIA==?=":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			reply["error"] = object{"code": -32020, "message": "Header mismatch"}
		default:
			reply["result"] = object{"resultType": "complete"}
		}
		if reply["error"] == nil {
			w.Header().Set("Content-Type", "application/json")
		}
		json.NewEncoder(w).Encode(reply)
	}))
	defer server.Close()
	c, err := connectMCP(context.Background(), options{endpoint: server.URL, transport: "auto", protocol: modernProtocol})
	if err != nil {
		t.Fatal(err)
	}
	defer c.close()
	var result object
	call := object{"name": "q", "arguments": object{"region": " us "}}
	if err := c.rpc(context.Background(), "tools/call", call, &result); err != nil {
		t.Fatal(err)
	}
	if want := []string{"tools/call", "tools/list", "tools/call"}; !slices.Equal(methods, want) {
		t.Fatalf("requests %v, want %v", methods, want)
	}
	methods = nil
	tools, err := discoverTools(context.Background(), c)
	if err != nil || len(tools) != 1 || tools[0].Name != "q" {
		t.Fatalf("invalid tool not dropped: %v %v", tools, err)
	}
	if err := c.rpc(context.Background(), "tools/call", call, &result); err != nil || strings.Count(strings.Join(methods, " "), "tools/call") != 1 {
		t.Fatalf("headers not sent first time: %v %v", methods, err)
	}
}

func TestParamHeadersOfCachedTools(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	var requests []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg struct {
			ID     int
			Method string
		}
		json.NewDecoder(r.Body).Decode(&msg)
		requests = append(requests, strings.TrimSpace(msg.Method+" "+r.Header.Get("Mcp-Param-Region")))
		reply := object{"jsonrpc": "2.0", "id": msg.ID, "result": object{"content": []any{}}}
		if msg.Method == "tools/list" {
			reply["result"] = object{"tools": []object{
				{"name": "q", "inputSchema": object{"properties": object{"region": object{"type": "string", "x-mcp-header": "Region"}}}},
			}}
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(reply)
	}))
	defer server.Close()
	for _, args := range [][]string{{"--list"}, {"q", "--region", "eu"}} {
		if err := run(append([]string{"--mcp", server.URL, "--protocol", modernProtocol}, args...)); err != nil {
			t.Fatal(err)
		}
	}
	if want := []string{"tools/list", "tools/call eu"}; !slices.Equal(requests, want) {
		t.Fatalf("requests %q, want %q", requests, want)
	}
}
