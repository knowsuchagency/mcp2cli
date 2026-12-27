package cli

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

func oauthTestRequest(t *testing.T, a http.RoundTripper, target string, body io.Reader) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, body)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := a.RoundTrip(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("unexpected response %s", resp.Status)
	}
	if req.Header.Get("Authorization") != "" {
		t.Fatal("transport modified caller's request")
	}
}

func TestOAuthDiscoveryPKCEAndRestart(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	var issuerURL, resourceURL atomic.Value
	var logins, refreshes atomic.Int32
	var challenge, registered atomic.Value
	as := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		issuer := issuerURL.Load().(string)
		resource := resourceURL.Load().(string)
		switch r.URL.Path {
		case "/tenant/.well-known/openid-configuration":
			fmt.Fprintf(w, `{"issuer":%q,"authorization_endpoint":"%s/authorize","token_endpoint":"%s/token","registration_endpoint":"%s/register","authorization_response_iss_parameter_supported":true,"response_types_supported":["code"],"code_challenge_methods_supported":["S256"]}`, issuer, issuer, issuer, issuer)
		case "/tenant/register":
			var c oauthClientInfo
			if json.NewDecoder(r.Body).Decode(&c) != nil || c.Name != "custom" || c.Application != "native" || c.Scope != "read write" || len(c.Redirects) != 1 {
				t.Errorf("bad DCR metadata: %#v", c)
				http.Error(w, "invalid", 400)
				return
			}
			u, _ := url.Parse(c.Redirects[0])
			if l, err := net.Listen("tcp", u.Host); err == nil {
				l.Close()
				t.Error("callback port was not reserved during registration")
			}
			registered.Store(c.Redirects[0])
			w.WriteHeader(201)
			fmt.Fprint(w, `{"client_id":"dynamic"}`)
		case "/tenant/token":
			if r.FormValue("resource") != resource || r.FormValue("client_id") != "dynamic" {
				t.Error("resource or client binding lost")
			}
			switch r.FormValue("grant_type") {
			case "authorization_code":
				logins.Add(1)
				v := r.FormValue("code_verifier")
				h := sha256.Sum256([]byte(v))
				if len(v) < 43 || base64.RawURLEncoding.EncodeToString(h[:]) != challenge.Load() || r.FormValue("code") != "a+b" || r.FormValue("redirect_uri") != registered.Load() {
					t.Error("invalid PKCE exchange")
				}
				fmt.Fprint(w, `{"access_token":"initial","token_type":"Bearer","refresh_token":"offline","expires_in":0}`)
			case "refresh_token":
				refreshes.Add(1)
				if r.FormValue("refresh_token") != "offline" {
					t.Error("refresh token not carried forward")
				}
				fmt.Fprint(w, `{"access_token":"renewed","token_type":"Bearer","expires_in":0}`)
			default:
				t.Error("unknown grant type")
				w.WriteHeader(400)
			}
		default:
			http.NotFound(w, r)
		}
	}))
	defer as.Close()
	issuer := as.URL + "/tenant"
	issuerURL.Store(issuer)
	var attempts atomic.Int32
	rs := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		resource := resourceURL.Load().(string)
		switch r.URL.Path {
		case "/metadata":
			fmt.Fprintf(w, `{"resource":%q,"authorization_servers":[%q]}`, resource, issuer)
		case "/tools/mcp":
			attempt := attempts.Add(1)
			if attempt == 1 {
				w.Header().Set("WWW-Authenticate", fmt.Sprintf(`Bearer resource_metadata="http://%s/metadata", scope="read write"`, r.Host))
				w.WriteHeader(401)
				return
			}
			want := "Bearer renewed"
			if attempt == 2 {
				want = "Bearer initial"
			}
			if r.Header.Get("Authorization") != want {
				t.Errorf("attempt %d: missing expected bearer", attempt)
			}
		default:
			http.NotFound(w, r)
		}
	}))
	defer rs.Close()
	resource := rs.URL + "/tools"
	resourceURL.Store(resource)
	o := options{endpoint: resource + "/mcp", oauthName: "custom"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	a.browser = func(raw string) {
		u, err := url.Parse(raw)
		if err != nil {
			t.Fatal(err)
		}
		q := u.Query()
		if q.Get("client_id") != "dynamic" || q.Get("code_challenge_method") != "S256" || q.Get("resource") != resource || q.Get("redirect_uri") != registered.Load() {
			t.Fatal("authorization URL missing bindings")
		}
		challenge.Store(q.Get("code_challenge"))
		resp, err := http.Get(q.Get("redirect_uri") + "?" + url.Values{"code": {"a+b"}, "state": {q.Get("state")}, "iss": {issuer}}.Encode())
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
	}
	oauthTestRequest(t, a, o.endpoint, nil)
	u, _ := url.Parse(registered.Load().(string))
	ln, err := net.Listen("tcp", u.Host)
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	// Both refreshes must use the persisted issuer even with the registered
	// callback port occupied, including when no new refresh token is returned.
	for range 2 {
		oauthTestRequest(t, oauthTransport(o, nil), o.endpoint, nil)
	}
	if logins.Load() != 1 || refreshes.Load() != 2 || attempts.Load() != 4 {
		t.Fatal("unexpected login, refresh or request count")
	}
}

func TestOAuthMachineScopeAndReplay(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	var exchanges, uploads atomic.Int32
	const payload = "binary\x00file\xff"
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/upload":
			uploads.Add(1)
			data, _ := io.ReadAll(r.Body)
			if string(data) != payload {
				t.Error("upload was not replayed intact")
			}
			if r.Header.Get("Authorization") != "Bearer machine" {
				w.Header().Set("WWW-Authenticate", `Bearer error="insufficient_scope", scope="upload"`)
				w.WriteHeader(403)
			}
		case "/token":
			exchanges.Add(1)
			id, secret, ok := r.BasicAuth()
			if !ok || id != "test%3Aid" || secret != "s%20%2B" || r.FormValue("scope") != "upload" || r.FormValue("grant_type") != "client_credentials" || r.FormValue("client_secret") != "" {
				t.Error("invalid machine grant")
			}
			fmt.Fprint(w, `{"token_type":"Bearer","access_token":"machine"}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer s.Close()
	o := options{spec: "local.json", baseURL: s.URL, oauthID: "test:id", oauthSecret: "s +"}
	for range 2 {
		oauthTestRequest(t, oauthTransport(o, nil), s.URL+"/upload", io.LimitReader(strings.NewReader(payload), int64(len(payload))))
	}
	if uploads.Load() != 3 || exchanges.Load() != 1 {
		t.Fatal("machine grant not reused")
	}
	o.oauthFlow = "authorization_code"
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if got, err := a.access(context.Background(), ""); err != nil || got.token != "" {
		t.Fatal("machine grant leaked into user grant", err)
	}
}

func TestOAuthRejectedFreshAccess(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	var refreshes, requests atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/token" {
			refreshes.Add(1)
			fmt.Fprint(w, `{"access_token":"fresh","refresh_token":"rotated","expires_in":3600}`)
			return
		}
		requests.Add(1)
		if r.Header.Get("Authorization") != "Bearer fresh" {
			t.Error("expected the proactively refreshed token")
		}
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer srv.Close()
	o := options{endpoint: srv.URL + "/mcp", oauthID: "app", noninteractive: true}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if err := a.persist(oauthTokens{Access: "expired", Type: "Bearer", Refresh: "original", Lifetime: "0"}); err != nil {
		t.Fatal(err)
	}
	req, err := http.NewRequest(http.MethodGet, o.endpoint, nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := a.RoundTrip(req)
	if resp != nil {
		resp.Body.Close()
	}
	if !errors.Is(err, errLoginRequired) || refreshes.Load() != 1 || requests.Load() != 1 {
		t.Fatalf("got %v after %d refreshes and %d resource calls", err, refreshes.Load(), requests.Load())
	}
	a.reload(false)
	if a.tokens.Refresh != "rotated" {
		t.Error("lost the rotated refresh token")
	}
}

func TestOAuthRefreshRejections(t *testing.T) {
	for _, tc := range []struct {
		status int
		body   string
		clear  bool
	}{
		{401, "", true}, {400, `{"error":"invalid_grant"}`, true}, {400, `{"error":"invalid_client"}`, true}, {400, `{"error":"unauthorized_client"}`, true},
		{500, `{"error":"invalid_client"}`, false}, {400, "not JSON", false}, {400, `{"error":"temporarily_unavailable"}`, false},
	} {
		t.Run(fmt.Sprint(tc.status, tc.body), func(t *testing.T) {
			t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(tc.status); fmt.Fprint(w, tc.body) }))
			defer srv.Close()
			o := options{graphql: srv.URL + "/graphql"}
			a := oauthTransport(o, nil).(*oauthRoundTripper)
			if err := a.initialize(); err != nil {
				t.Fatal(err)
			}
			a.client = oauthClientInfo{ID: "dynamic"}
			a.discovery.Metadata = oauthMetadata{Issuer: srv.URL, Token: srv.URL + "/token"}
			if err := a.persist(oauthTokens{Access: "a", Type: "Bearer", Refresh: "r", Lifetime: "0"}); err != nil {
				t.Fatal(err)
			}
			got, err := a.access(context.Background(), "")
			if got.token != "" || (err == nil) != tc.clear {
				t.Fatalf("wrong rejection handling: %v", err)
			}
			for _, name := range []string{"tokens.json", "client.json", "tokens_meta.json", "discovery.json"} {
				_, err := os.Stat(filepath.Join(string(a.store), name))
				if os.IsNotExist(err) != tc.clear {
					t.Errorf("unexpected persistence of %s", name)
				}
			}
		})
	}
}

func TestOAuthConfidentialClientNewGrant(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/token":
			if r.FormValue("grant_type") == "refresh_token" {
				if r.FormValue("refresh_token") != "old" {
					t.Error("unexpected refresh token")
				}
				http.Error(w, `{"error":"invalid_grant"}`, http.StatusBadRequest)
				return
			}
			if r.FormValue("client_id") != "explicit" || r.FormValue("client_secret") != "secret" || r.FormValue("grant_type") != "authorization_code" || r.Header.Get("Authorization") != "" {
				t.Error("expected client_secret_post for confidential code grant")
			}
			fmt.Fprint(w, `{"access_token":"new"}`)
		case "/api":
			if r.Header.Get("Authorization") != "Bearer new" {
				w.WriteHeader(401)
			}
		case "/register":
			t.Error("attempted DCR with a static client ID")
			w.WriteHeader(400)
		default:
			http.NotFound(w, r)
		}
	}))
	defer s.Close()
	o := options{endpoint: s.URL + "/api", oauthID: "explicit", oauthSecret: "secret", oauthFlow: "authorization_code", oauthScope: "read"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if err := a.persist(oauthTokens{Access: "stale", Type: "Bearer", Refresh: "old", Lifetime: "3600"}); err != nil {
		t.Fatal(err)
	}
	a.browser = func(raw string) {
		u, err := url.Parse(raw)
		if err != nil {
			t.Fatal(err)
		}
		q := u.Query()
		if q.Get("scope") != "read" || q.Has("client_secret") {
			t.Fatal("bad confidential login URL")
		}
		resp, err := http.Get(q.Get("redirect_uri") + "?code=ok&state=" + url.QueryEscape(q.Get("state")))
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
	}
	oauthTestRequest(t, a, o.endpoint, nil)
	restarted := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := restarted.initialize(); err != nil {
		t.Fatal(err)
	}
	if restarted.tokens.Access != "new" || restarted.tokens.Refresh != "" || restarted.expiry != 0 {
		t.Fatal("fresh grant inherited stale refresh token or expiry")
	}
}

func TestOAuthFailureStopsAutoFallback(t *testing.T) {
	for _, scenario := range []string{"registration", "denied", "busy", "noninteractive", "token exchange"} {
		t.Run(scenario, func(t *testing.T) {
			t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
			var posts, gets, grants atomic.Int32
			s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/mcp":
					if r.Method == "GET" {
						gets.Add(1)
					} else {
						posts.Add(1)
					}
					w.WriteHeader(http.StatusUnauthorized)
				case "/register", "/token":
					grants.Add(1)
					http.Error(w, `{"error":"access_denied"}`, http.StatusBadRequest)
				default:
					http.NotFound(w, r)
				}
			}))
			defer s.Close()
			o := options{endpoint: s.URL + "/mcp", transport: "auto", oauth: true, oauthID: "explicit"}
			expected := 0
			switch scenario {
			case "registration":
				o.oauthID = ""
				expected = 1
			case "denied":
				o.oauthManual = true
				r, w, err := os.Pipe()
				if err != nil {
					t.Fatal(err)
				}
				defer r.Close()
				fmt.Fprintln(w, "error=access_denied")
				w.Close()
				previous := os.Stdin
				os.Stdin = r
				defer func() { os.Stdin = previous }()
			case "busy":
				ln, err := net.Listen("tcp", "127.0.0.1:0")
				if err != nil {
					t.Fatal(err)
				}
				defer ln.Close()
				o.oauthRedirect = "http://" + ln.Addr().String() + "/callback"
			case "noninteractive":
				o.noninteractive = true
			case "token exchange":
				o.oauthSecret = "not-a-real-secret"
				expected = 1
			}
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			_, err := connectMCP(ctx, o)
			var failure *oauthFailure
			if !errors.As(err, &failure) || ctx.Err() != nil || posts.Load() != 1 || gets.Load() != 0 || int(grants.Load()) != expected {
				t.Fatalf("unexpected auth retry: err=%v, POST=%d GET=%d grants=%d", err, posts.Load(), gets.Load(), grants.Load())
			}
			if scenario == "denied" && !strings.Contains(err.Error(), "access_denied") {
				t.Fatal(err)
			}
			if scenario == "noninteractive" && !errors.Is(err, errLoginRequired) {
				t.Fatal(err)
			}
		})
	}
}

func TestOAuthOriginAndRedirectBoundaries(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			t.Error("sent OAuth token to unrelated origin")
		}
	}))
	defer s.Close()
	o := options{endpoint: "https://example.test/api"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	if err := a.persist(oauthTokens{Access: "private", Type: "Bearer"}); err != nil {
		t.Fatal(err)
	}
	oauthTestRequest(t, a, s.URL, nil)
	for _, raw := range []string{"https://localhost:8000/callback", "http://localhost:0", "http://localhost:65536", "http://example.test:3000", "http://localhost:8000@other.test:3000"} {
		o.oauthRedirect = raw
		if validateOAuth(o) == nil {
			t.Errorf("accepted unsafe redirect %s", raw)
		}
	}
	o.oauthRedirect = "http://[::1]:1234/callback"
	if err := validateOAuth(o); err != nil {
		t.Fatal(err)
	}
}

func TestOAuthManualInputAndIssuer(t *testing.T) {
	in := strings.NewReader("oops\n '?code=c%2B&state=s&iss=https%3A%2F%2Fissuer.test' \n")
	var out strings.Builder
	q, err := promptOAuthCallback(in, &out)
	if err != nil || q.Get("code") != "c+" || !strings.Contains(out.String(), "attempt(s) left") {
		t.Fatal(q, err, out.String())
	}
	md := oauthMetadata{Issuer: "https://issuer.test", RequireIssuer: true}
	if err := validateOAuthCallback(q, "s", md); err != nil {
		t.Fatal(err)
	}
	if validateOAuthCallback(q, "other", md) == nil {
		t.Fatal("accepted wrong state")
	}
	for _, bad := range []string{"", "https://other.test"} {
		q.Set("iss", bad)
		if validateOAuthCallback(q, "s", md) == nil {
			t.Fatal("accepted missing or wrong issuer")
		}
	}
	_, err = promptOAuthCallback(strings.NewReader("?error=denied&error_description=user+cancelled\ncode=x&state=s\n"), io.Discard)
	if err == nil || !strings.Contains(err.Error(), "denied (user cancelled)") {
		t.Fatal("server rejection was not terminal", err)
	}
}

func TestOAuthPrivateFilesAndBusyPort(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	o := options{endpoint: "https://example.test/mcp"}
	a := oauthTransport(o, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	a.client = oauthClientInfo{ID: "cached", Redirects: []string{"http://" + ln.Addr().String() + "/callback"}}
	if err := a.persist(oauthTokens{Access: "saved", Type: "Bearer"}); err != nil {
		t.Fatal(err)
	}
	dir := string(a.store)
	client := filepath.Join(dir, "client.json")
	if runtime.GOOS != "windows" {
		for _, path := range []string{filepath.Dir(dir), dir, client} {
			if err := os.Chmod(path, 0755); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := openOAuthStore(o); err != nil {
			t.Fatal(err)
		}
		for _, path := range []string{filepath.Dir(dir), dir, client, filepath.Join(dir, "tokens.json")} {
			if st, err := os.Stat(path); err != nil || st.Mode().Perm()&0077 != 0 {
				t.Errorf("insecure cache path %s", path)
			}
		}
	}
	lc := net.ListenConfig{Control: exclusiveSocketControl}
	a.o.oauthRedirect = a.client.Redirects[0]
	if _, _, err := a.callbackListener(t.Context(), lc); err == nil {
		t.Fatal("busy caller port accepted")
	}
	a.o.oauthRedirect = ""
	denied := net.ListenConfig{Control: func(string, string, syscall.RawConn) error { return os.ErrPermission }}
	if _, _, err := a.callbackListener(t.Context(), denied); !errors.Is(err, os.ErrPermission) || strings.Contains(err.Error(), "in use") {
		t.Fatalf("expected the original bind error, got %v", err)
	}
	redirect, replacement, err := a.callbackListener(t.Context(), lc)
	if err != nil {
		t.Fatal(err)
	}
	defer replacement.Close()
	if redirect == a.client.Redirects[0] || redirect != "http://"+replacement.Addr().String()+"/callback" {
		t.Fatal("failed to reserve a new callback port")
	}
	a.reload(false)
	if a.client.ID != "cached" || a.tokens.Access != "saved" {
		t.Fatal("binding a callback changed the saved grant")
	}
}

func TestOAuthBusyPortRegistration(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	busy, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer busy.Close()
	old := "http://" + busy.Addr().String() + "/custom"
	var registered atomic.Value
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/register":
			var c oauthClientInfo
			if err := json.NewDecoder(r.Body).Decode(&c); err != nil || len(c.Redirects) != 1 {
				t.Error("missing registration redirect")
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			registered.Store(c.Redirects[0])
			fmt.Fprint(w, `{"client_id":"replacement"}`)
		case "/token":
			if r.FormValue("client_id") != "replacement" || r.FormValue("redirect_uri") != registered.Load() {
				t.Error("token exchange used a different registration")
			}
			fmt.Fprint(w, `{"access_token":"new"}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()
	a := oauthTransport(options{endpoint: srv.URL + "/mcp"}, nil).(*oauthRoundTripper)
	if err := a.initialize(); err != nil {
		t.Fatal(err)
	}
	a.client = oauthClientInfo{ID: "previous", Redirects: []string{old}}
	if err := a.persist(oauthTokens{Access: "saved", Type: "Bearer"}); err != nil {
		t.Fatal(err)
	}
	for _, interrupt := range []bool{true, false} {
		ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
		defer cancel()
		a.browser = func(raw string) {
			u, err := url.Parse(raw)
			if err != nil {
				t.Fatal(err)
			}
			q := u.Query()
			redirect := q.Get("redirect_uri")
			if q.Get("client_id") != "replacement" || redirect == old || redirect != registered.Load() || !strings.HasSuffix(redirect, "/custom") {
				t.Fatalf("mismatched replacement callback: %s", raw)
			}
			if interrupt {
				cancel()
				return
			}
			resp, err := (&http.Client{Timeout: 2 * time.Second}).Get(redirect + "?code=ok&state=" + url.QueryEscape(q.Get("state")))
			if err != nil {
				t.Fatal(err)
			}
			resp.Body.Close()
		}
		form, err := a.authorizationCode(ctx, "", "")
		if interrupt {
			a.reload(false)
			if !errors.Is(err, context.Canceled) || a.client.ID != "previous" || a.tokens.Access != "saved" {
				t.Fatalf("interrupted login replaced the saved grant: %v", err)
			}
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		if err := a.exchange(ctx, form, ""); err != nil {
			t.Fatal(err)
		}
		a.reload(false)
		if a.client.ID != "replacement" || a.tokens.Access != "new" {
			t.Fatal("successful login did not replace the saved grant")
		}
	}
}
