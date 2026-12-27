package cli

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"testing"
)

func TestBakedConnectionOptions(t *testing.T) {
	t.Setenv("MCP2CLI_CONFIG_DIR", t.TempDir())
	for _, args := range [][]string{
		{"--spec", filepath.Join(t.TempDir(), "pets.json"), "--base-url", "https://api.example.com", "--auth-header", "Authorization:env:TOKEN", "--cache-ttl", "7200"},
		{"--mcp-stdio", "npx @mcp/github", "--env", "GH_TOKEN=abc", "--cache-ttl", "3600"},
		{"--mcp", "https://example.com", "--cache-ttl", "3600", "--transport", "sse", "--oauth", "--oauth-client-id", "env:CID", "--oauth-client-secret", "env:CSEC", "--oauth-scope", "read write"},
	} {
		t.Run(args[0], func(t *testing.T) {
			if err := runBake(append([]string{"create", "test", "--force"}, args...)); err != nil {
				t.Fatal(err)
			}
			got, _, err := expandBaked([]string{"@test"})
			if err != nil || !slices.Equal(got, args) {
				t.Fatalf("expanded %q, %v; want %q", got, err, args)
			}
		})
	}
}

func TestCacheSerializationFailurePreservesEntry(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("MCP2CLI_CACHE_DIR", dir)
	o := options{cacheKey: "test", ttl: 3600}
	o.saveCache("tools", []string{"original"})
	o.saveCache("tools", make(chan int))
	var got []string
	if !o.loadCache("tools", &got) || !slices.Equal(got, []string{"original"}) {
		t.Fatalf("lost cached data: %q", got)
	}
	assertOnlyEntry(t, o.cachePath("tools"))
}

func TestPrivateFilePublishFailure(t *testing.T) {
	// An occupied directory reliably forces the final rename to fail, even as root.
	name := filepath.Join(t.TempDir(), "tokens.json")
	original := filepath.Join(name, "original")
	if err := writePrivate(original, []byte("old")); err != nil {
		t.Fatal(err)
	}
	if err := writePrivate(name, []byte("new")); err == nil {
		t.Fatal("private write did not report failed publication")
	}
	if data, err := os.ReadFile(original); err != nil || string(data) != "old" {
		t.Fatalf("previous contents lost: %q, %v", data, err)
	}
	assertOnlyEntry(t, name)
}

func assertOnlyEntry(t *testing.T, name string) {
	t.Helper()
	entries, err := os.ReadDir(filepath.Dir(name))
	if err != nil || len(entries) != 1 || entries[0].Name() != filepath.Base(name) {
		t.Fatalf("expected only %s, got %v, %v", name, entries, err)
	}
}

func TestConcurrentCachePublication(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("MCP2CLI_CACHE_DIR", dir)
	o := options{cacheKey: "shared", ttl: 3600}
	name := o.cachePath("spec")
	var payloads [4][]byte
	for i := range payloads {
		payloads[i] = fmt.Appendf(nil, `{"writer":%d,"blob":"%s"}`, i, bytes.Repeat([]byte{byte('0' + i)}, 200_000))
	}
	if err := writePrivate(name, payloads[0]); err != nil {
		t.Fatal(err)
	}
	check := func() {
		data, err := readPrivate(name)
		if err != nil {
			t.Error(err)
			return
		}
		for _, want := range payloads {
			if bytes.Equal(data, want) {
				return
			}
		}
		t.Errorf("read partial or spliced entry (%d bytes)", len(data))
	}
	var readers, writers sync.WaitGroup
	done := make(chan struct{})
	for range 2 {
		readers.Go(func() {
			for {
				check()
				select {
				case <-done:
					return
				default:
				}
			}
		})
	}
	for _, payload := range payloads {
		writers.Go(func() {
			for range 15 {
				if err := writePrivate(name, payload); err != nil {
					t.Error(err)
					return
				}
			}
		})
	}
	writers.Wait()
	close(done)
	readers.Wait()
	check()
	assertOnlyEntry(t, name)
}
