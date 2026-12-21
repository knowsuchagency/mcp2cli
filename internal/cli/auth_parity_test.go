package cli

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

func TestOAuthGrantIsolation(t *testing.T) {
	root := t.TempDir()
	t.Setenv("MCP2CLI_CACHE_DIR", root)
	const endpoint = "https://example.com/mcp"
	// Old, URL-only credentials cannot safely be associated with any client.
	legacy := filepath.Join(root, "oauth", oauthHash(endpoint))
	if err := os.MkdirAll(legacy, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacy, "tokens.json"), []byte(`{"access_token":"legacy"}`), 0600); err != nil {
		t.Fatal(err)
	}
	grants := []struct {
		o     options
		token string
	}{
		{options{endpoint: endpoint}, "dynamic"},
		{options{endpoint: endpoint, oauthID: "a"}, "user-a"},
		{options{endpoint: endpoint, oauthID: "b"}, "user-b"},
		{options{endpoint: endpoint, oauthID: "a", oauthSecret: "secret"}, "machine-a"},
		{options{endpoint: endpoint, oauthID: "b", oauthSecret: "secret"}, "machine-b"},
		{options{endpoint: endpoint + "/other", oauthID: "a"}, "other-server"},
	}
	for _, g := range grants {
		a := oauthTransport(g.o, nil).(*oauthRoundTripper)
		if got, err := a.access(context.Background(), ""); err != nil || got.token != "" || a.discovery.Metadata.Issuer != "" || a.expiry != 0 {
			t.Fatalf("%s inherited an unrelated grant: %q, %v", g.token, got.token, err)
		}
		if g.o.oauthID == "" {
			// Even an identical ID from dynamic registration is distinct.
			a.client = oauthClientInfo{ID: "a", Redirects: []string{"http://localhost:2345/cb"}}
		}
		a.discovery.Metadata = oauthMetadata{Issuer: "https://issuer.test", Token: "https://issuer.test/token"}
		if err := a.persist(oauthTokens{Access: g.token, Type: "Bearer", Refresh: "renew-" + g.token, Lifetime: "3600"}); err != nil {
			t.Fatal(err)
		}
	}
	for _, g := range grants {
		if g.o.oauthSecret != "" {
			g.o.oauthFlow = "client_credentials"
		}
		a := oauthTransport(g.o, nil).(*oauthRoundTripper)
		if got, err := a.access(context.Background(), ""); err != nil || got.token != g.token || a.tokens.Refresh != "renew-"+g.token || a.expiry <= oauthNow() || a.discovery.Metadata.Issuer != "https://issuer.test" {
			t.Fatalf("failed to restore %s: %q, %v", g.token, got.token, err)
		}
	}
}

func TestOAuthPrivateGrantRecovery(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	o := options{endpoint: "https://example.test/mcp"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	a.client = oauthClientInfo{ID: "dynamic", Redirects: []string{"http://localhost:1234/cb"}}
	a.discovery.Metadata = oauthMetadata{Issuer: "https://example.test", Token: "https://example.test/token"}
	if err := a.persist(oauthTokens{Access: "saved", Type: "Bearer", Lifetime: "60"}); err != nil {
		t.Fatal(err)
	}
	dir := string(a.store)
	entries, err := os.ReadDir(dir)
	if err != nil || len(entries) != 4 {
		t.Fatalf("unexpected grant files: %v, %v", entries, err)
	}
	if runtime.GOOS != "windows" {
		for _, name := range []string{"client.json", "tokens.json", "tokens_meta.json", "discovery.json"} {
			path := filepath.Join(dir, name)
			for _, legacy := range []bool{false, true} {
				if legacy {
					if err := os.Chmod(path, 0644); err != nil {
						t.Fatal(err)
					}
					if _, err := openOAuthStore(o); err != nil {
						t.Fatal(err)
					}
				}
				if info, err := os.Stat(path); err != nil || info.Mode().Perm() != 0600 {
					t.Fatalf("insecure %s (legacy=%v): %v, %v", name, legacy, info, err)
				}
			}
		}
	}
	for _, name := range []string{"tokens.json", "client.json"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(`{"access_token":"partial",`), 0600); err != nil {
			t.Fatal(err)
		}
	}
	fresh := oauthTransport(o, nil).(*oauthRoundTripper)
	if got, err := fresh.access(context.Background(), ""); err != nil || got.token != "" || fresh.client.ID != "" || len(fresh.client.Redirects) != 0 {
		t.Fatalf("accepted corrupt grant: %q, %v", got.token, err)
	}
}

func TestOAuthLegacyRefreshWithoutDiscovery(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/token" || r.FormValue("grant_type") != "refresh_token" || r.FormValue("refresh_token") != "renew" {
			t.Errorf("unexpected refresh request: %s, %v", r.URL, r.Form)
			w.WriteHeader(400)
			return
		}
		w.Write([]byte(`{"access_token":"fresh"}`))
	}))
	defer srv.Close()
	o := options{endpoint: srv.URL + "/mcp", oauthID: "app"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if err := a.persist(oauthTokens{Access: "expired", Type: "Bearer", Refresh: "renew", Lifetime: "0"}); err != nil {
		t.Fatal(err)
	}
	fresh := oauthTransport(o, nil).(*oauthRoundTripper)
	if got, err := fresh.access(context.Background(), ""); err != nil || got.token != "fresh" || fresh.tokens.Refresh != "renew" {
		t.Fatalf("legacy grant did not refresh at the resource origin: %q, %v", got.token, err)
	}
	if _, err := os.Stat(filepath.Join(string(a.store), "tokens_meta.json")); !os.IsNotExist(err) {
		t.Fatal("refresh without expiry left a stale sidecar")
	}
}

func TestOAuthCallbackOverride(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	o := options{endpoint: "https://example.test/mcp", oauthID: "app", oauthManual: true, oauthRedirect: "http://localhost:3334/new"}
	store, err := openOAuthStore(o)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.saveRedirects([]string{"http://127.0.0.1:3335/old"}); err != nil {
		t.Fatal(err)
	}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	redirect, ln, err := a.callbackListener(t.Context(), net.ListenConfig{Control: exclusiveSocketControl})
	if ln != nil {
		ln.Close()
		t.Fatal("manual login opened a listener")
	}
	if err != nil || redirect != o.oauthRedirect {
		t.Fatalf("cached callback overrode explicit redirect: %s, %v", redirect, err)
	}
}

func TestOAuthCallbackReuseAfterCancellationAndDenial(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	o := options{endpoint: "https://example.test/mcp"}
	store, err := openOAuthStore(o)
	if err != nil {
		t.Fatal(err)
	}
	hosts := []string{"127.0.0.1"}
	if ln, err := net.Listen("tcp6", "[::1]:0"); err == nil {
		ln.Close()
		hosts = append(hosts, "::1")
	}
	for _, host := range hosts {
		t.Run(host, func(t *testing.T) {
			ln, err := net.Listen("tcp", net.JoinHostPort(host, "0"))
			if err != nil {
				t.Fatal(err)
			}
			redirect := "http://" + ln.Addr().String() + "/custom/callback"
			ln.Close()
			if err := store.save("client.json", oauthClientInfo{ID: "cached", Redirects: []string{redirect}}); err != nil {
				t.Fatal(err)
			}
			for _, outcome := range []string{"cancel", "deny", "success"} {
				ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
				defer cancel()
				a := oauthTransport(o, nil).(*oauthRoundTripper)
				if err := a.initialize(); err != nil {
					t.Fatal(err)
				}
				a.browser = func(raw string) {
					u, err := url.Parse(raw)
					if err != nil || u.Query().Get("redirect_uri") != redirect || u.Query().Get("client_id") != "cached" {
						t.Fatalf("lost cached redirect or registration: %s", raw)
					}
					if outcome == "cancel" {
						cancel()
						return
					}
					query := "code=ok&state=" + url.QueryEscape(u.Query().Get("state"))
					if outcome == "deny" {
						query = "error=access_denied&error_description=user+declined"
					}
					resp, err := (&http.Client{Timeout: 2 * time.Second}).Get(redirect + "?" + query)
					if err != nil {
						t.Fatal(err)
					}
					resp.Body.Close()
				}
				form, err := a.authorizationCode(ctx, "", "")
				switch outcome {
				case "cancel":
					if !errors.Is(err, context.Canceled) {
						t.Fatalf("expected cancellation, got %v", err)
					}
				case "deny":
					if err == nil || !strings.Contains(err.Error(), "access_denied (user declined)") || form != nil {
						t.Fatalf("unexpected denial result: %v, %v", form, err)
					}
				case "success":
					if err != nil || form.Get("code") != "ok" || form.Get("redirect_uri") != redirect {
						t.Fatalf("failed to reuse callback: %v, %v", form, err)
					}
				}
			}
		})
	}
}
