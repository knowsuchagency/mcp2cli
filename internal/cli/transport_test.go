package cli

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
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

func TestMCPHTTPResumesEventStream(t *testing.T) {
	const progress = `{"jsonrpc":"2.0","method":"notifications/progress","params":{"progressToken":1,"progress":1}}`
	const result = `{"jsonrpc":"2.0","id":2,"result":{"ok":true}}`
	for _, tc := range []struct {
		name    string
		post    string
		abort   bool              // Break the connection of the POST instead of ending it.
		resumed map[string]string // By Last-Event-ID. Anything else is refused.
		want    []string          // The IDs asked for.
		failure string
	}{
		{name: "closed after the first event", post: "id: a\nretry: 100\ndata:\n\n",
			resumed: map[string]string{"a": "id: b\ndata: " + result + "\n\n"}, want: []string{"a"}},
		{name: "closed again and again", post: "id: a\nretry: 100\ndata:\n\n",
			resumed: map[string]string{"a": "id: b\ndata: " + progress + "\n\n", "b": "id: c\ndata:\n\n", "c": "data: " + result + "\n\n"}, want: []string{"a", "b", "c"}},
		{name: "broken in the middle of an event", post: "id: a\nretry: 100\ndata:\n\nid: b\ndata: " + result[:20], abort: true,
			resumed: map[string]string{"a": "id: b\ndata: " + result + "\n\n"}, want: []string{"a"}},
		{name: "ended in the middle of an event", post: "id: a\nretry: 100\ndata:\n\nid: b\ndata: " + result[:20],
			resumed: map[string]string{"a": "id: b\ndata: " + result + "\n\n"}, want: []string{"a"}},
		{name: "refused", post: "id: a\nretry: 100\ndata:\n\n", want: []string{"a", "a", "a"}, failure: "cannot be resumed: HTTP 405"},
		{name: "no event ID", post: "retry: 100\ndata: " + progress + "\n\n", failure: "missing matching JSON-RPC response"},
		{name: "complete without an empty line", post: "id: a\ndata:\n\nid: b\ndata: " + result},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var asked []string
			var ended time.Time
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var msg struct{ Method string }
				_ = json.NewDecoder(r.Body).Decode(&msg)
				switch {
				case msg.Method == "initialize":
					w.Header().Set("Content-Type", "application/json")
					w.Header().Set("Mcp-Session-Id", "s")
					fmt.Fprint(w, `{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25"}}`)
				case msg.Method == "tools/call":
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, tc.post)
					w.(http.Flusher).Flush()
					ended = time.Now()
					if tc.abort {
						panic(http.ErrAbortHandler)
					}
				case r.Method == http.MethodGet:
					if wait := time.Since(ended); wait < 100*time.Millisecond {
						t.Errorf("reconnected after %v", wait)
					}
					ended = time.Now()
					last := r.Header.Get("Last-Event-ID")
					asked = append(asked, last)
					if r.Header.Get("Mcp-Session-Id") != "s" || tc.resumed[last] == "" {
						w.WriteHeader(http.StatusMethodNotAllowed)
						return
					}
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, tc.resumed[last])
				}
			}))
			defer server.Close()
			c, err := connectMCP(t.Context(), options{endpoint: server.URL, transport: "streamable"})
			if err != nil {
				t.Fatal(err)
			}
			defer c.close()
			var output struct{ OK bool }
			err = c.rpc(t.Context(), "tools/call", object{"name": "slow"}, &output)
			if tc.failure == "" && (err != nil || !output.OK) || tc.failure != "" && (err == nil || !strings.Contains(err.Error(), tc.failure)) {
				t.Errorf("call: %+v, %v", output, err)
			}
			if !slices.Equal(asked, tc.want) {
				t.Errorf("resumed after %q, want %q", asked, tc.want)
			}
		})
	}
}

// A server that keeps ending the stream without the response must not keep the
// command waiting forever.
func TestMCPHTTPStopsResuming(t *testing.T) {
	for _, tc := range []struct {
		name, method, failure string
		fresh                 bool // Each resumed stream brings a new event ID.
		hold                  time.Duration
		resumes               int // Zero means until the time limit.
	}{
		{name: "tool call, nothing new", method: "tools/call", failure: "keeps ending without a response", resumes: 5},
		{name: "listing, nothing new", method: "tools/list", failure: "keeps ending without a response", resumes: 5},
		{name: "listing, new IDs for ever", method: "tools/list", fresh: true, failure: "request timed out"},
		{name: "listing, stream left open", method: "tools/list", hold: time.Minute, failure: "request timed out", resumes: 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
			defer cancel()
			var resumes atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var msg struct{ Method string }
				_ = json.NewDecoder(r.Body).Decode(&msg)
				switch {
				case msg.Method == "initialize":
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprint(w, `{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25"}}`)
				case msg.Method == tc.method:
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "id: a\nretry: 100\ndata:\n\n")
				case r.Method == http.MethodGet && r.Header.Get("Last-Event-ID") != "":
					n := resumes.Add(1)
					w.Header().Set("Content-Type", "text/event-stream")
					if tc.fresh {
						fmt.Fprintf(w, "id: %d\ndata:\n\n", n)
					}
					w.(http.Flusher).Flush()
					select {
					case <-r.Context().Done():
					case <-time.After(tc.hold):
					}
				case r.Method == http.MethodGet:
					w.WriteHeader(http.StatusMethodNotAllowed)
				default:
					w.WriteHeader(http.StatusAccepted)
				}
			}))
			defer server.Close()
			c, err := connectMCP(ctx, options{endpoint: server.URL, transport: "streamable"})
			if err != nil {
				t.Fatal(err)
			}
			defer c.close()
			c.(*mcpConnection).mcpWire.(*mcpHTTP).client.Timeout = time.Second
			var output object
			err = c.rpc(ctx, tc.method, object{"name": "slow"}, &output)
			if ctx.Err() != nil || err == nil || !strings.Contains(err.Error(), tc.failure) {
				t.Errorf("error = %v, want %q", err, tc.failure)
			}
			if got := int(resumes.Load()); tc.resumes != 0 && got != tc.resumes {
				t.Errorf("resumed %d times, want %d", got, tc.resumes)
			}
		})
	}
}
