package cli

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"
	"time"
)

func TestMCPCommandPaths(t *testing.T) {
	for _, tc := range []struct {
		windows bool
		cmd     string
		want    []string
	}{
		{true, `"C:\Program Files\Py\python.exe" -c "print(1)" C:\tmp\x`, []string{`C:\Program Files\Py\python.exe`, "-c", "print(1)", `C:\tmp\x`}},
		{false, `server --name="a b" c\ d #literal ''`, []string{"server", "--name=a b", "c d", "#literal", ""}},
	} {
		got, err := splitMCPCommand(tc.cmd, tc.windows)
		if err != nil || !slices.Equal(got, tc.want) {
			t.Errorf("%q: got %q, %v", tc.cmd, got, err)
		}
	}
}

func TestMCPHTTPRootsDuringCall(t *testing.T) {
	for _, tc := range []struct {
		mode   string
		status int
	}{{"streamable", 0}, {"auto", 405}, {"auto", 401}, {"sse", 0}} {
		mode := tc.mode
		t.Run(fmt.Sprintf("%s/%d", mode, tc.status), func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
			defer cancel()
			legacy := mode != "streamable"
			events := make(chan string, 1)
			answered := make(chan struct{}, 1)
			const init = `{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2024-11-05"}}`
			const roots = `{"jsonrpc":"2.0","id":"server-id","method":"roots/list"}`
			const result = `{"jsonrpc":"2.0","id":2,"result":{"ok":true}}`
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodGet {
					if !legacy {
						w.WriteHeader(405)
						return
					}
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "event: endpoint\ndata: /post?session=abc\n\n")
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
				}
				if legacy && r.URL.Path != "/post" {
					if mode == "sse" {
						t.Error("explicit SSE attempted streamable handshake")
					}
					// A plain 401, unlike a failed OAuth grant, can still
					// mean the server only supports legacy SSE.
					w.WriteHeader(tc.status)
					return
				}
				if legacy && r.URL.RawQuery != "session=abc" {
					t.Error("missing SSE session query")
				}
				if r.Method == http.MethodDelete {
					return
				}
				var msg struct {
					ID     json.RawMessage
					Method string
					Result struct{ Roots []struct{ URI, Name string } }
				}
				if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
					t.Error(err)
					return
				}
				if !legacy && msg.Method != "initialize" && (r.Header.Get("Mcp-Protocol-Version") != "2024-11-05" || r.Header.Get("Mcp-Session-Id") != "abc") {
					t.Error("negotiated headers missing")
				}
				switch msg.Method {
				case "initialize":
					if legacy {
						events <- init
						w.WriteHeader(202)
						return
					}
					w.Header().Set("Mcp-Session-Id", "abc")
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprint(w, init)
				case "notifications/initialized":
					w.WriteHeader(202)
				case "tools/call":
					if legacy {
						events <- roots
						w.WriteHeader(202)
						return
					}
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "data: %s\n\n", roots)
					w.(http.Flusher).Flush()
					select {
					case <-answered:
						fmt.Fprintf(w, "data: %s\n\n", result)
					case <-ctx.Done():
					}
				case "":
					if string(msg.ID) != `"server-id"` || len(msg.Result.Roots) != 1 || msg.Result.Roots[0].URI != "file:///workspace" || msg.Result.Roots[0].Name != "workspace" {
						t.Errorf("wrong roots reply: %+v", msg)
					}
					if legacy {
						events <- result
					} else {
						answered <- struct{}{}
					}
					w.WriteHeader(202)
				default:
					t.Errorf("unexpected method: %q", msg.Method)
				}
			}))
			defer server.Close()
			c, err := connectMCP(ctx, options{endpoint: server.URL, transport: mode, roots: []string{"file:///workspace"}})
			if err != nil {
				t.Fatal(err)
			}
			defer c.close()
			var output struct{ OK bool }
			if err := c.rpc(ctx, "tools/call", object{}, &output); err != nil || !output.OK {
				t.Fatalf("call: %+v, %v", output, err)
			}
		})
	}
}

func TestMCPHTTPSlowTool(t *testing.T) {
	for _, typ := range []string{"application/json", "text/event-stream"} {
		t.Run(typ, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			const limit = 50 * time.Millisecond
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var msg struct {
					ID     json.RawMessage
					Method string
				}
				_ = json.NewDecoder(r.Body).Decode(&msg)
				result := `{"protocolVersion":"2025-06-18"}`
				switch msg.Method {
				case "notifications/initialized":
					w.WriteHeader(202)
					return
				case "tools/list":
					<-r.Context().Done()
					return
				case "tools/call":
					w.Header().Set("Content-Type", typ)
					w.(http.Flusher).Flush()
					time.Sleep(3 * limit)
					result = `{"ok":true}`
				default:
					w.Header().Set("Content-Type", "application/json")
				}
				if msg.Method == "tools/call" && typ == "text/event-stream" {
					fmt.Fprint(w, "data: ")
				}
				fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"result":%s}`+"\n\n", msg.ID, result)
			}))
			defer server.Close()
			c, err := connectMCP(ctx, options{endpoint: server.URL, transport: "streamable"})
			if err != nil {
				t.Fatal(err)
			}
			defer c.close()
			c.(*mcpConnection).mcpWire.(*mcpHTTP).client.Timeout = limit
			var output struct{ OK bool }
			if err := c.rpc(ctx, "tools/call", object{"name": "slow"}, &output); err != nil || !output.OK {
				t.Errorf("call: %+v, %v", output, err)
			}
			if err := c.rpc(ctx, "tools/list", object{}, &output); err == nil || ctx.Err() != nil {
				t.Errorf("listing has no time limit: %v", err)
			}
		})
	}
}
