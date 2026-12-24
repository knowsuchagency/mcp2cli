package cli

import (
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"testing"
)

func TestBakeExpansion(t *testing.T) {
	t.Setenv("MCP2CLI_CONFIG_DIR", t.TempDir())
	if err := runBake([]string{"create", "--mcp", "https://example.com", "private-api",
		"--auth-header", " X-Key : file:/run/secrets/token ", "--auth-header", "Authorization:Bearer secret",
		"--env", "TOKEN=env:TOKEN", "--oauth", "--oauth-client-id", "env:CLIENT",
		"--oauth-client-secret", "secret-value", "--oauth-redirect-uri", "http://localhost:8080/callback",
		"--oauth-flow", "authorization_code", "--oauth-manual-callback",
		"--methods", " get, POST, ", "--include", " *-pet,echo", "--exclude", "delete-*"}); err != nil {
		t.Fatal(err)
	}
	if err := runBake([]string{"show", "private-api"}); err != nil {
		t.Fatal(err)
	}
	args, cfg, err := expandBaked([]string{"@private-api", "--cache-ttl", "0", "--list"})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"--mcp", "https://example.com", "--auth-header", "X-Key:file:/run/secrets/token",
		"--auth-header", "Authorization:Bearer secret", "--env", "TOKEN=env:TOKEN", "--cache-ttl", "3600",
		"--oauth", "--oauth-client-id", "env:CLIENT", "--oauth-client-secret", "secret-value",
		"--oauth-redirect-uri", "http://localhost:8080/callback", "--oauth-flow", "authorization_code",
		"--oauth-manual-callback", "--cache-ttl", "0", "--list"}
	if !slices.Equal(args, want) {
		t.Fatalf("unexpected expanded arguments: %q", args)
	}
	o := options{baked: cfg}
	for _, test := range []struct {
		name, method string
		want         bool
	}{
		{"echo", "", true}, {"create-pet", "POST", true}, {"get-pet", "GET", true},
		{"delete-pet", "POST", false}, {"list-pets", "GET", false}, {"update-pet", "PUT", false},
	} {
		if o.allowed(test.name, test.method) != test.want {
			t.Errorf("wrong filter result for %s %s", test.method, test.name)
		}
	}
}

func TestBakedEnvironmentKeepsCacheKey(t *testing.T) {
	t.Setenv("MCP2CLI_CONFIG_DIR", t.TempDir())
	if err := runBake([]string{"create", "multi", "--mcp-stdio", "server",
		"--env", "TOKEN=secret", "--env", "REGION=eu", "--env", "LEVEL=debug", "--env", "ACCOUNT=1"}); err != nil {
		t.Fatal(err)
	}
	caches := map[string]bool{}
	for range 50 {
		args, _, err := expandBaked([]string{"@multi"})
		if err != nil {
			t.Fatal(err)
		}
		o, _, err := parseOptions(args)
		if err != nil {
			t.Fatal(err)
		}
		caches[o.cachePath("tools")] = true
	}
	if len(caches) != 1 {
		t.Fatalf("one baked tool uses %d discovery caches", len(caches))
	}
}

func TestBakeUnicodeSecret(t *testing.T) {
	for value, want := range map[string]string{"äüöß": "****", "äüößxyz": "äüöß****"} {
		if got := maskBakedSecret(value); got != want {
			t.Errorf("mask = %q, want %q", got, want)
		}
	}
}

func TestBakedWrapperRemoval(t *testing.T) {
	root := t.TempDir()
	t.Setenv("MCP2CLI_CONFIG_DIR", filepath.Join(root, "config"))
	bin := filepath.Join(root, "bin")
	wrapper := filepath.Join(bin, wrapperFilename("tool"))
	create := func() {
		t.Helper()
		if err := runBake([]string{"create", "tool", "--spec", "spec.json"}); err != nil {
			t.Fatal(err)
		}
		if err := runBake([]string{"install", "tool", "--dir", bin}); err != nil {
			t.Fatal(err)
		}
	}
	remove := func() {
		t.Helper()
		if err := runBake([]string{"remove", "tool"}); err != nil {
			t.Fatal(err)
		}
	}
	create()
	remove()
	if _, err := os.Lstat(wrapper); !os.IsNotExist(err) {
		t.Fatalf("installed wrapper was not removed: %v", err)
	}
	create()
	if err := os.WriteFile(wrapper, []byte("user executable"), 0755); err != nil {
		t.Fatal(err)
	}
	remove()
	if data, err := os.ReadFile(wrapper); err != nil || string(data) != "user executable" {
		t.Fatalf("foreign executable not preserved: %q, %v", data, err)
	}
	if runtime.GOOS == "windows" {
		return // creating symlinks may require elevated privileges
	}
	if err := os.Remove(wrapper); err != nil {
		t.Fatal(err)
	}
	create()
	target := filepath.Join(root, "other")
	if err := os.Rename(wrapper, target); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(target, wrapper); err != nil {
		t.Fatal(err)
	}
	remove()
	if dest, err := os.Readlink(wrapper); err != nil || dest != target {
		t.Fatalf("replacement link not preserved: %s, %v", dest, err)
	}
	if _, err := os.Stat(target); err != nil {
		t.Fatal(err)
	}
}
