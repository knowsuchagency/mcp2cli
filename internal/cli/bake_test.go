package cli

import (
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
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

func TestBakedToolKeepsItsSource(t *testing.T) {
	t.Setenv("MCP2CLI_CONFIG_DIR", t.TempDir())
	sources := map[string]string{"spec": "https://api.example.com/spec.json", "mcp": "env:MCP_URL",
		"mcp-stdio": "server --flag", "graphql": "https://api.example.com/graphql"}
	for kind, source := range sources {
		if err := runBake([]string{"create", "saved", "--force", "--" + kind, source}); err != nil {
			t.Fatal(err)
		}
		flag := "--" + kind
		accepted := [][]string{{}, {"--list"}, {flag, source}, {flag + "=" + source}, {"-" + kind, source}, {"--session", "one", "--list"},
			// Flags after the command are the command's own.
			{"run", flag, "other"}}
		refused := [][]string{{flag, "other"}, {flag + "=other"}, {"-" + kind, "other"}, {"-" + kind + "=other"}, {flag, ""},
			{"--list", flag, "other", "run"}, {flag, source, flag, "other"}, {"--help", flag, "other"}}
		for other := range sources {
			if other != kind {
				refused = append(refused, []string{"--" + other, "other"}, []string{flag, "", "--" + other, "other"}, []string{flag + "=", "--" + other + "=" + source})
			}
		}
		for _, args := range accepted {
			if _, _, err := expandBaked(append([]string{"@saved"}, args...)); err != nil {
				t.Errorf("%s: refused %q: %v", kind, args, err)
			}
		}
		for _, args := range refused {
			if _, _, err := expandBaked(append([]string{"@saved"}, args...)); err == nil {
				t.Errorf("%s: accepted %q", kind, args)
			} else if !strings.Contains(err.Error(), "mcp2cli bake create") {
				t.Errorf("%s: unhelpful error for %q: %v", kind, args, err)
			}
		}
	}
}

func TestBakedToolBaseURL(t *testing.T) {
	const saved, other = "https://api.example.com", "https://test.example.com"
	for _, test := range []struct {
		name    string
		options []string
		fixed   bool
	}{
		{"plain", nil, false},
		{"base URL only", []string{"--base-url", saved}, false},
		{"filters", []string{"--exclude", "delete-*"}, false},
		{"header", []string{"--auth-header", "X-Key:one"}, true},
		{"header and base URL", []string{"--auth-header", "X-Key:one", "--base-url", saved}, true},
		{"env", []string{"--env", "KEY=one"}, true},
		{"OAuth", []string{"--oauth"}, true},
		{"OAuth client", []string{"--oauth-client-id", "id"}, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			t.Setenv("MCP2CLI_CONFIG_DIR", t.TempDir())
			if err := runBake(append([]string{"create", "saved", "--spec", saved + "/spec.json"}, test.options...)); err != nil {
				t.Fatal(err)
			}
			for _, args := range [][]string{{"--base-url", other}, {"--base-url=" + other}, {"-base-url", other}, {"--base-url", saved, "--base-url", other}} {
				if _, _, err := expandBaked(append([]string{"@saved"}, args...)); (err != nil) != test.fixed {
					t.Errorf("wrong result for %q: %v", args, err)
				}
			}
			if slices.Contains(test.options, "--base-url") {
				if _, _, err := expandBaked([]string{"@saved", "--base-url", saved}); err != nil {
					t.Errorf("refused the saved base URL: %v", err)
				}
			}
		})
	}
}

func TestBakedPathsWorkInEveryDirectory(t *testing.T) {
	t.Setenv("MCP2CLI_CONFIG_DIR", t.TempDir())
	project := t.TempDir()
	for name, text := range map[string]string{"api.json": `{"openapi":"3.0.0","paths":{}}`, "url": "https://example.com/mcp", "key": "one", "secret": "two"} {
		if err := os.WriteFile(filepath.Join(project, name), []byte(text), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, source := range [][]string{{"--spec", "./api.json", "--base-url", "https://example.com"}, {"--mcp", "file:url"}} {
		t.Run(source[0], func(t *testing.T) {
			t.Chdir(project)
			if err := runBake(append([]string{"create", "saved", "--force", "--auth-header", "X-Key:file:key", "--auth-header", "X-Text:key",
				"--oauth-client-id", "file:./key", "--oauth-client-secret", "file:secret"}, source...)); err != nil {
				t.Fatal(err)
			}
			t.Chdir(t.TempDir())
			args, _, err := expandBaked([]string{"@saved"})
			if err != nil {
				t.Fatal(err)
			}
			o, _, err := parseOptions(args)
			if err != nil {
				t.Fatal(err)
			}
			if o.spec != "" {
				if _, err := loadAPISpec(o); err != nil {
					t.Error(err)
				}
			} else if o.endpoint != "https://example.com/mcp" {
				t.Errorf("endpoint = %q", o.endpoint)
			}
			if o.oauthID != "one" || o.oauthSecret != "two" {
				t.Errorf("OAuth client = %q, %q", o.oauthID, o.oauthSecret)
			}
			for i, want := range []string{"one", "key"} {
				if _, value, err := authPair(o.auth[i]); err != nil || value != want {
					t.Errorf("header value = %q, %v, want %q", value, err, want)
				}
			}
		})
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
