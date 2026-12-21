package cli

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sync/atomic"
	"testing"
	"time"
)

// Keep an inherited auth directory out of tests that isolate the cache.
func TestMain(m *testing.M) {
	if err := os.Unsetenv("MCP2CLI_AUTH_DIR"); err != nil {
		panic(err)
	}
	m.Run()
}

func TestOAuthDirectoryOverride(t *testing.T) {
	cache := t.TempDir()
	t.Setenv("MCP2CLI_CACHE_DIR", cache)
	o := options{endpoint: "https://example.test/mcp", oauthID: "app"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if filepath.Dir(string(a.store)) != filepath.Join(cache, "oauth") {
		t.Fatal("default cache location changed")
	}
	if err := a.persist(oauthTokens{Access: "original", Type: "Bearer"}); err != nil {
		t.Fatal(err)
	}
	root := filepath.Join(t.TempDir(), "credentials")
	t.Setenv("MCP2CLI_AUTH_DIR", root)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if filepath.Dir(string(a.store)) != root || a.tokens.Access != "" {
		t.Fatal("custom directory inherited a cached login")
	}
	if err := a.persist(oauthTokens{Access: "separate", Type: "Bearer"}); err != nil {
		t.Fatal(err)
	}
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	if err := a.initialize(); err != nil || a.tokens.Access != "separate" {
		t.Fatal("changing the cache lost the separate login", err)
	}
	t.Setenv("MCP2CLI_CACHE_DIR", cache)
	t.Setenv("MCP2CLI_AUTH_DIR", "")
	if err := a.initialize(); err != nil || a.tokens.Access != "original" {
		t.Fatal("default login was changed", err)
	}
}

func TestOAuthDirectoryRejectsSharedRoot(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Unix permission bits")
	}
	root := t.TempDir()
	if err := os.Chmod(root, 0755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("MCP2CLI_AUTH_DIR", root)
	if _, err := openOAuthStore(options{endpoint: "https://example.test/mcp"}); err == nil {
		t.Fatal("accepted a shared directory")
	}
	if info, err := os.Stat(root); err != nil || info.Mode().Perm() != 0755 {
		t.Fatal("changed permissions on the supplied directory")
	}
}

func TestOAuthStaticClientCache(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	o := options{endpoint: "https://example.test/api", oauthFlow: "authorization_code", oauthID: "caller", oauthSecret: "current-secret"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(string(a.store), "client.json")); !os.IsNotExist(err) {
		t.Fatal("initialization persisted caller credentials")
	}
	const redirect = "http://127.0.0.1:19882/callback"
	legacy := oauthClientInfo{ID: o.oauthID, Secret: "old-secret", Redirects: []string{redirect}}
	if err := a.store.save("client.json", legacy); err != nil {
		t.Fatal(err)
	}
	check := func() {
		t.Helper()
		var cached map[string][]string
		if !a.store.read("client.json", &cached) || len(cached) != 1 || len(cached["redirect_uris"]) != 1 || cached["redirect_uris"][0] != redirect {
			t.Fatal("expected only the callback URI on disk")
		}
		if a.client.ID != o.oauthID || a.client.Secret != o.oauthSecret || a.client.Method != "client_secret_post" || len(a.client.Redirects) != 1 || a.client.Redirects[0] != redirect {
			t.Fatal("missing caller credentials or cached callback in memory")
		}
	}
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	check()
	if err := a.persist(oauthTokens{Access: "saved", Type: "Bearer"}); err != nil {
		t.Fatal(err)
	}
	check()
	a = oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	check()
	if err := a.forgetGrant(); err != nil {
		t.Fatal(err)
	}
	if a.client.ID != o.oauthID || a.client.Secret != o.oauthSecret {
		t.Fatal("definitive rejection discarded caller credentials")
	}
}

func TestOAuthReadOnlyGrant(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	o := options{endpoint: "https://example.test/api", oauthFlow: "authorization_code", oauthID: "caller", oauthSecret: "secret", oauthRedirect: "http://localhost:12345/callback"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if err := a.persist(oauthTokens{Access: "usable", Type: "Bearer"}); err != nil {
		t.Fatal(err)
	}
	unlock, err := a.store.tryLock()
	if err != nil {
		t.Fatal(err)
	}
	defer unlock()
	dir := string(a.store)
	path := filepath.Join(dir, "client.json")
	if runtime.GOOS != "windows" {
		if err := os.Chmod(path, 0400); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(dir, 0500); err != nil {
			t.Fatal(err)
		}
		defer os.Chmod(dir, 0700)
	}
	before, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	fresh := oauthTransport(o, nil).(*oauthRoundTripper)
	if got, err := fresh.access(ctx, ""); err != nil || got.token != "usable" {
		t.Fatalf("cached access blocked by another writer: %v", err)
	}
	if after, err := os.Stat(path); err != nil || !os.SameFile(before, after) || before.Mode() != after.Mode() {
		t.Fatal("valid access rewrote the client cache")
	}
}

func TestOAuthReloadClearsRemovedGrant(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	o := options{endpoint: "https://example.test/api"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	a.client = oauthClientInfo{ID: "registered", Secret: "issued"}
	a.discovery.Metadata = oauthMetadata{Issuer: "https://example.test", Token: "https://example.test/token"}
	if err := a.persist(oauthTokens{Access: "old", Type: "Bearer", Refresh: "spent", Lifetime: "0"}); err != nil {
		t.Fatal(err)
	}
	peer := oauthTransport(o, nil).(*oauthRoundTripper)
	unlock, err := peer.lockAndReload(context.Background(), false)
	if err != nil {
		t.Fatal(err)
	}
	if peer.client.Secret != "issued" {
		t.Error("dynamic registration lost its secret")
	}
	err = peer.forgetGrant()
	unlock()
	if err != nil {
		t.Fatal(err)
	}
	unlock, err = a.lockAndReload(context.Background(), false)
	if err != nil {
		t.Fatal(err)
	}
	defer unlock()
	if a.client.ID != "" || a.tokens.Refresh != "" || a.tokens.Access != "" || a.expiry != 0 || a.discovery.Metadata.Token != "" {
		t.Fatal("reloaded stale state after grant removal")
	}
}

func TestOAuthReadOnlyRotation(t *testing.T) {
	if runtime.GOOS == "windows" || os.Geteuid() == 0 {
		t.Skip("requires Unix directory permissions enforced for the current user")
	}
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		fmt.Fprint(w, `{"access_token":"fresh","refresh_token":"rotated"}`)
	}))
	defer srv.Close()
	o := options{endpoint: srv.URL + "/mcp", oauthID: "app"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if err := a.persist(oauthTokens{Access: "expired", Type: "Bearer", Refresh: "original", Lifetime: "0"}); err != nil {
		t.Fatal(err)
	}
	// A previous process left a writable lock file in a now read-only directory.
	dir := string(a.store)
	if err := os.WriteFile(filepath.Join(dir, "grant.lock"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(dir, 0500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(dir, 0700)
	if _, err := a.access(t.Context(), ""); !errors.Is(err, os.ErrPermission) {
		t.Fatalf("expected a permission error, got %v", err)
	}
	if calls.Load() != 0 {
		t.Fatal("spent a refresh token without being able to save its replacement")
	}
	a.reload(false)
	if a.tokens.Refresh != "original" {
		t.Fatal("changed the stored credentials")
	}
}

func TestOAuthLockFailureIsNotContention(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	a := oauthTransport(options{endpoint: "https://example.test/api"}, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(string(a.store), "grant.lock"), 0700); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if unlock, err := a.lockAndReload(ctx, false); err == nil {
		unlock()
		t.Fatal("locked a directory")
	} else if errors.Is(err, context.DeadlineExceeded) {
		t.Fatal("retried a permanent lock failure")
	}
}

func TestOAuthProcessRefresh(t *testing.T) {
	const childURL = "MCP2CLI_TEST_REFRESH_URL"
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if endpoint := os.Getenv(childURL); endpoint != "" {
		a := oauthTransport(options{endpoint: endpoint}, nil).(*oauthRoundTripper)
		if got, err := a.access(ctx, ""); err != nil || got.token != "AT2" {
			t.Fatalf("child refresh failed: %v", err)
		}
		return
	}
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	started, release := make(chan struct{}), make(chan struct{})
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) != 1 || r.FormValue("refresh_token") != "RT1" {
			http.Error(w, `{"error":"invalid_grant"}`, http.StatusBadRequest)
			return
		}
		close(started)
		select {
		case <-release:
			fmt.Fprint(w, `{"access_token":"AT2","refresh_token":"RT2","expires_in":3600}`)
		case <-ctx.Done():
		}
	}))
	defer srv.Close()
	o := options{endpoint: srv.URL + "/api"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	a.client = oauthClientInfo{ID: "dynamic"}
	a.discovery.Metadata = oauthMetadata{Issuer: srv.URL, Token: srv.URL + "/token"}
	if err := a.persist(oauthTokens{Access: "AT1", Type: "Bearer", Refresh: "RT1", Lifetime: "0"}); err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestOAuthProcessRefresh$")
	cmd.Env = append(os.Environ(), childURL+"="+o.endpoint)
	done := make(chan error, 1)
	go func() {
		output, err := cmd.CombinedOutput()
		if err != nil {
			err = fmt.Errorf("child process: %w: %s", err, output)
		}
		done <- err
	}()
	select {
	case <-started:
	case err := <-done:
		t.Fatalf("child exited before refresh: %v", err)
	}
	// The other process has sent RT1 but has not yet received RT2.
	short, stop := context.WithTimeout(ctx, 100*time.Millisecond)
	_, err := a.access(short, "")
	stop()
	close(release)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("expected canceled lock wait, got %v", err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if got, err := a.access(ctx, ""); err != nil || got.token != "AT2" || a.tokens.Refresh != "RT2" || calls.Load() != 1 {
		t.Fatalf("failed to reuse rotated grant: %v (%d refresh requests)", err, calls.Load())
	}
}
