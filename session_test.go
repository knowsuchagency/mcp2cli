package main

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

// Simulate a server that blocks inside a tool until the daemon cancels it.
type blockingSessionTool struct{ called chan json.RawMessage }

func (b blockingSessionTool) rpc(ctx context.Context, _ string, params, out any) error {
	b.called <- params.(json.RawMessage)
	<-ctx.Done()
	return ctx.Err()
}
func (b blockingSessionTool) close() {}

func TestBusySessionIPC(t *testing.T) {
	for _, kind := range []string{"tcp", "unix"} {
		t.Run(kind, func(t *testing.T) {
			if kind == "unix" && runtime.GOOS == "windows" {
				t.Skip("Unix sockets unavailable")
			}
			dir, err := os.MkdirTemp("", "ipc")
			if err != nil {
				t.Fatal(err)
			}
			defer os.RemoveAll(dir)
			t.Setenv("MCP2CLI_CACHE_DIR", dir)
			t.Setenv("MCP2CLI_SESSION_TRANSPORT", kind)
			base, err := sessionBase("busy")
			if err != nil {
				t.Fatal(err)
			}
			if err = os.MkdirAll(filepath.Dir(base), 0700); err != nil {
				t.Fatal(err)
			}
			l, ep, err := listenSession(base + ".sock")
			if err != nil {
				t.Fatal(err)
			}
			defer l.Close()
			if kind == "tcp" && !l.Addr().(*net.TCPAddr).IP.IsLoopback() {
				t.Fatal("non-local listener")
			}
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			tool := blockingSessionTool{make(chan json.RawMessage, 1)}
			s := sessionServer{client: tool, token: "real-token"}
			done := make(chan error, 1)
			go func() { done <- s.serve(ctx, l) }()
			c := sessionClient{"busy", sessionMeta{Endpoint: ep, Token: "fake-token"}}
			if err := c.rpc(ctx, "shutdown", nil, nil); err == nil || err.Error() != "unauthorized" {
				t.Fatalf("unauthenticated shutdown: %v", err)
			}
			c.meta.Token = s.token
			call := make(chan error, 1)
			go func() { call <- c.rpc(ctx, "tools/call", object{"name": "slow"}, nil) }()
			select {
			case got := <-tool.called:
				if string(got) != `{"name":"slow"}` {
					t.Fatalf("params: %s", got)
				}
			case err := <-call:
				t.Fatalf("tool returned early: %v", err)
			case <-ctx.Done():
				t.Fatal("tool did not start")
			}
			if !c.alive() {
				t.Fatal("busy daemon missed ping")
			}
			if err := c.rpc(ctx, "shutdown", nil, nil); err != nil {
				t.Fatal(err)
			}
			select {
			case err := <-done:
				if err != nil {
					t.Fatal(err)
				}
			case <-ctx.Done():
				t.Fatal("shutdown did not interrupt tool")
			}
			if err := <-call; err == nil {
				t.Fatal("cancelled tool reported success")
			}
		})
	}
}

func TestSessionStopCannotEscapeCache(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("MCP2CLI_CACHE_DIR", dir)
	path := filepath.Join(dir, "victim.log")
	if err := os.WriteFile(path, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"../victim", `..\victim`, "victim:stream"} {
		if err := runSessions(options{sessionStop: name}); err == nil || !strings.Contains(err.Error(), "invalid session name") {
			t.Fatalf("stop %q: %v", name, err)
		}
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatal(err)
	}
}
