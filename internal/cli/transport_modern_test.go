package cli

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

type refusal int

const (
	refuseWithVersions refusal = iota
	refuseWithoutVersions
	refuseAsUnknownMethod
)

type modernServer struct {
	t          *testing.T
	refuse     refusal
	callResult string
	mu         sync.Mutex
	methods    []string
}

func (s *modernServer) seen() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.methods)
}

func (s *modernServer) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	t := s.t
	if r.Method != http.MethodPost {
		t.Errorf("unexpected %s: a 2026-07-28 client has no GET stream or session to delete", r.Method)
		w.WriteHeader(405)
		return
	}
	var msg struct {
		ID     json.RawMessage
		Method string
		Params struct {
			Name string
			Meta map[string]json.RawMessage `json:"_meta"`
		}
	}
	if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
		t.Error(err)
		return
	}
	s.mu.Lock()
	s.methods = append(s.methods, msg.Method)
	s.mu.Unlock()
	reply := func(status int, body string) {
		w.Header().Set("Mcp-Session-Id", "must-not-be-echoed")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,%s}`, msg.ID, body)
	}
	if msg.Method == "initialize" {
		switch s.refuse {
		case refuseWithVersions:
			reply(400, `"error":{"code":-32022,"message":"Unsupported protocol version","data":{"supported":["2026-07-28"],"requested":"2025-11-25"}}`)
		case refuseWithoutVersions:
			reply(400, `"error":{"code":-32022,"message":"Unsupported protocol version"}`)
		case refuseAsUnknownMethod:
			reply(200, `"error":{"code":-32601,"message":"Method not found"}`)
		}
		return
	}
	if r.Header.Get("Mcp-Session-Id") != "" {
		t.Error("sent Mcp-Session-Id")
	}
	if got := r.Header.Get("Mcp-Protocol-Version"); got != modernProtocol {
		t.Errorf("%s: MCP-Protocol-Version %q", msg.Method, got)
	}
	if got := r.Header.Get("Mcp-Method"); got != msg.Method {
		t.Errorf("%s: Mcp-Method %q", msg.Method, got)
	}
	var version string
	if json.Unmarshal(msg.Params.Meta["io.modelcontextprotocol/protocolVersion"], &version) != nil || version != modernProtocol {
		t.Errorf("%s: _meta protocol version %q", msg.Method, version)
	}
	for _, key := range []string{"io.modelcontextprotocol/clientCapabilities", "io.modelcontextprotocol/clientInfo"} {
		if msg.Params.Meta[key] == nil {
			t.Errorf("%s: _meta lacks %s", msg.Method, key)
		}
	}
	switch msg.Method {
	case "server/discover":
		reply(200, `"result":{"supportedVersions":["2026-07-28"],"capabilities":{"tools":{}}}`)
	case "tools/list":
		reply(200, `"result":{"resultType":"complete","tools":[{"name":"get weather","inputSchema":{"type":"object"}}]}`)
	case "tools/call":
		if got := r.Header.Get("Mcp-Name"); got != encodeHeaderValue(msg.Params.Name) {
			t.Errorf("Mcp-Name %q for %q", got, msg.Params.Name)
		}
		reply(200, `"result":`+s.callResult)
	default:
		t.Errorf("unexpected method %q", msg.Method)
		reply(200, `"error":{"code":-32601,"message":"Method not found"}`)
	}
}

func TestMCPModernNegotiation(t *testing.T) {
	const complete = `{"resultType":"complete","content":[{"type":"text","text":"sunny"}]}`
	for _, tc := range []struct {
		name     string
		refuse   refusal
		protocol string
		want     []string
	}{
		{"supported versions in the error", refuseWithVersions, "auto", []string{"initialize", "tools/list", "tools/call"}},
		{"bare -32022 asks discover", refuseWithoutVersions, "auto", []string{"initialize", "server/discover", "tools/list", "tools/call"}},
		{"-32601 asks discover", refuseAsUnknownMethod, "auto", []string{"initialize", "server/discover", "tools/list", "tools/call"}},
		{"pinned skips initialize", refuseWithVersions, modernProtocol, []string{"tools/list", "tools/call"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
			defer cancel()
			s := &modernServer{t: t, refuse: tc.refuse, callResult: complete}
			server := httptest.NewServer(s)
			defer server.Close()
			c, err := connectMCP(ctx, options{endpoint: server.URL, transport: "auto", protocol: tc.protocol})
			if err != nil {
				t.Fatal(err)
			}
			defer c.close()
			tools, err := discoverTools(ctx, c)
			if err != nil || len(tools) != 1 {
				t.Fatalf("tools/list: %v, %v", tools, err)
			}
			var result struct{ Content []struct{ Text string } }
			if err := c.rpc(ctx, "tools/call", object{"name": tools[0].Name, "arguments": object{}}, &result); err != nil || len(result.Content) != 1 || result.Content[0].Text != "sunny" {
				t.Fatalf("tools/call: %+v, %v", result, err)
			}
			if got := s.seen(); !slices.Equal(got, tc.want) {
				t.Errorf("methods %q, want %q", got, tc.want)
			}
		})
	}
}

func TestMCPModernInputRequiredIsAnError(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	s := &modernServer{t: t, refuse: refuseWithVersions, callResult: `{"resultType":"input_required","inputRequests":{"confirm":{"method":"elicitation/create","params":{}}}}`}
	server := httptest.NewServer(s)
	defer server.Close()
	c, err := connectMCP(ctx, options{endpoint: server.URL, transport: "auto"})
	if err != nil {
		t.Fatal(err)
	}
	defer c.close()
	var result object
	err = c.rpc(ctx, "tools/call", object{"name": "deploy", "arguments": object{}}, &result)
	if err == nil || !strings.Contains(err.Error(), "input_required") {
		t.Fatalf("got %v, want an input_required error", err)
	}
}

func TestMCPModernRefusalSkipsSSE(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	s := &modernServer{t: t, refuse: refuseWithVersions}
	server := httptest.NewServer(s)
	defer server.Close()
	_, err := connectMCP(ctx, options{endpoint: server.URL, transport: "auto", protocol: "legacy"})
	if err == nil || !strings.Contains(err.Error(), "HTTP 400: JSON-RPC error -32022") || !strings.Contains(err.Error(), `"supported":["2026-07-28"]`) {
		t.Fatalf("got %v, want the server's -32022 error with its data", err)
	}
	if got := s.seen(); !slices.Equal(got, []string{"initialize"}) {
		t.Errorf("methods %q", got)
	}
}

func TestMCPModernRootsAreRefused(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	server := httptest.NewServer(&modernServer{t: t, refuse: refuseWithVersions})
	defer server.Close()
	_, err := connectMCP(ctx, options{endpoint: server.URL, transport: "auto", roots: []string{"file:///workspace"}})
	if err == nil || !strings.Contains(err.Error(), "--root") {
		t.Fatalf("got %v, want a --root error", err)
	}
}

// Other refusals keep the old fallback: some servers that only serve legacy SSE
// answer the streamable POST with a JSON-RPC error.
func TestMCPOtherRefusalStillFallsBackToSSE(t *testing.T) {
	for _, tc := range []struct {
		code     int
		protocol string
	}{{-32600, "auto"}, {codeMethodNotFound, "auto"}, {codeMethodNotFound, "legacy"}} {
		t.Run(fmt.Sprintf("%d/%s", tc.code, tc.protocol), func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
			defer cancel()
			events := make(chan string, 2)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch {
				case r.Method == http.MethodGet:
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "event: endpoint\ndata: /post\n\n")
					w.(http.Flusher).Flush()
					for {
						select {
						case msg := <-events:
							fmt.Fprintf(w, "event: message\ndata: %s\n\n", msg)
							w.(http.Flusher).Flush()
						case <-r.Context().Done():
							return
						case <-ctx.Done():
							return
						}
					}
				case r.URL.Path != "/post":
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(400)
					fmt.Fprintf(w, `{"jsonrpc":"2.0","id":null,"error":{"code":%d,"message":"refused"}}`, tc.code)
				default:
					var msg struct {
						ID     json.RawMessage
						Method string
					}
					json.NewDecoder(r.Body).Decode(&msg)
					if msg.Method == "initialize" {
						events <- fmt.Sprintf(`{"jsonrpc":"2.0","id":%s,"result":{"protocolVersion":"2024-11-05"}}`, msg.ID)
					}
					w.WriteHeader(202)
				}
			}))
			defer server.Close()
			c, err := connectMCP(ctx, options{endpoint: server.URL, transport: "auto", protocol: tc.protocol})
			if err != nil {
				t.Fatal(err)
			}
			c.close()
		})
	}
}

type legacyServer struct {
	t         *testing.T
	supported string
	mu        sync.Mutex
	requests  []string
}

func (s *legacyServer) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodDelete {
		return
	}
	var msg struct {
		ID     json.RawMessage
		Method string
		Params map[string]json.RawMessage
	}
	if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
		s.t.Error(err)
		return
	}
	var requested string
	json.Unmarshal(msg.Params["protocolVersion"], &requested)
	s.mu.Lock()
	s.requests = append(s.requests, fmt.Sprintf("%s %s session=%s method=%s name=%s meta=%t", msg.Method, requested,
		r.Header.Get("Mcp-Session-Id"), r.Header.Get("Mcp-Method"), r.Header.Get("Mcp-Name"), msg.Params["_meta"] != nil))
	s.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	switch {
	case msg.Method == "initialize" && requested != s.supported:
		w.WriteHeader(400)
		fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"error":{"code":-32022,"message":"Unsupported protocol version","data":{"supported":[%q]}}}`, msg.ID, s.supported)
	case msg.Method == "initialize":
		w.Header().Set("Mcp-Session-Id", "s1")
		fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"result":{"protocolVersion":%q}}`, msg.ID, s.supported)
	case msg.ID == nil:
		w.WriteHeader(202)
	default:
		if got := r.Header.Get("Mcp-Protocol-Version"); got != s.supported {
			s.t.Errorf("%s: MCP-Protocol-Version %q", msg.Method, got)
		}
		fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"result":{"tools":[],"content":[]}}`, msg.ID)
	}
}

func TestMCPLegacyServerGetsTheSameRequests(t *testing.T) {
	for _, tc := range []struct {
		supported string
		want      []string
	}{
		{protocol, []string{
			"initialize 2025-11-25 session= method= name= meta=false",
			"notifications/initialized  session=s1 method= name= meta=false",
			"tools/list  session=s1 method= name= meta=false",
			"tools/call  session=s1 method= name= meta=false",
		}},
		{"2025-06-18", []string{
			"initialize 2025-11-25 session= method= name= meta=false",
			"initialize 2025-06-18 session= method= name= meta=false",
			"notifications/initialized  session=s1 method= name= meta=false",
			"tools/list  session=s1 method= name= meta=false",
			"tools/call  session=s1 method= name= meta=false",
		}},
	} {
		t.Run(tc.supported, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
			defer cancel()
			s := &legacyServer{t: t, supported: tc.supported}
			server := httptest.NewServer(s)
			defer server.Close()
			c, err := connectMCP(ctx, options{endpoint: server.URL, transport: "auto"})
			if err != nil {
				t.Fatal(err)
			}
			defer c.close()
			if _, err := discoverTools(ctx, c); err != nil {
				t.Fatal(err)
			}
			var result object
			if err := c.rpc(ctx, "tools/call", object{"name": "echo", "arguments": object{}}, &result); err != nil {
				t.Fatal(err)
			}
			s.mu.Lock()
			defer s.mu.Unlock()
			if !slices.Equal(s.requests, tc.want) {
				t.Errorf("requests:\n%s\nwant:\n%s", strings.Join(s.requests, "\n"), strings.Join(tc.want, "\n"))
			}
		})
	}
}

func TestMCPModernEnvelopeKeepsLargeIntegers(t *testing.T) {
	c := &mcpConnection{modern: true}
	p, err := c.envelope(json.RawMessage(`{"name":"get","arguments":{"id":9007199254740993}}`))
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(p["arguments"])
	if err != nil || string(data) != `{"id":9007199254740993}` {
		t.Fatalf("got %s, %v", data, err)
	}
}

func TestEncodeHeaderValue(t *testing.T) {
	for in, want := range map[string]string{
		"get_weather":         "get_weather",
		"file:///tmp/a b.txt": "file:///tmp/a b.txt",
		"météo":               "=?base64?bcOpdMOpbw==?=",
		" padded":             "=?base64?IHBhZGRlZA==?=",
		"":                    "=?base64??=",
		"line\nbreak":         "=?base64?bGluZQpicmVhaw==?=",
		"=?base64?abc?=":      "=?base64?PT9iYXNlNjQ/YWJjPz0=?=",
	} {
		if got := encodeHeaderValue(in); got != want {
			t.Errorf("%q: got %q, want %q", in, got, want)
		}
	}
}
