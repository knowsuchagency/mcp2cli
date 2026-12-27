package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

func oauthSource(o options) string {
	switch {
	case o.endpoint != "":
		return o.endpoint
	case o.graphql != "":
		return o.graphql
	case strings.HasPrefix(o.spec, "http://") || strings.HasPrefix(o.spec, "https://"):
		return o.spec
	default:
		return o.baseURL
	}
}

func oauthGrant(o options) string {
	if o.oauthFlow == "client_credentials" || ((o.oauthFlow == "auto" || o.oauthFlow == "") && o.oauthID != "" && o.oauthSecret != "") {
		return "client_credentials"
	}
	return "authorization_code"
}

func validateOAuth(o options) error {
	if o.oauthSecret != "" && o.oauthID == "" {
		return errors.New("--oauth-client-id is required with --oauth-client-secret")
	}
	if o.stdio != "" {
		return errors.New("OAuth is not supported with --mcp-stdio")
	}
	u, err := url.Parse(oauthSource(o))
	if err != nil || u.Hostname() == "" || (u.Scheme != "https" && u.Scheme != "http") {
		return errors.New("OAuth requires an HTTP URL (use --base-url with local spec files)")
	}
	if oauthGrant(o) == "client_credentials" {
		if o.offlineAuth() {
			if o.oauthID == "" {
				return errors.New("--oauth-flow=client_credentials requires --oauth-client-id")
			}
			return nil
		}
		if o.oauthID == "" || o.oauthSecret == "" {
			return errors.New("--oauth-flow=client_credentials requires both --oauth-client-id and --oauth-client-secret")
		}
	} else if o.oauthRedirect != "" {
		_, err = oauthRedirectURL(o.oauthRedirect)
		return err
	}
	return nil
}

var errLoginRequired = errors.New("login required")

// Preserve grant failures across net/http's URL wrapping. They are not
// evidence that a server needs a different MCP transport.
type oauthFailure struct{ cause error }

func (e *oauthFailure) Unwrap() error { return e.cause }
func (e *oauthFailure) Error() string {
	var requestErr *url.Error
	if errors.As(e.cause, &requestErr) {
		return "OAuth request failed: " + requestErr.Err.Error()
	}
	return e.cause.Error()
}

type oauthRoundTripper struct {
	o         options
	source    *url.URL
	http      *http.Client // direct transport: no recursive authorization or credential redirects
	machine   bool
	browser   func(string)
	mu        sync.Mutex // serializes grants, not long-lived SSE requests
	store     oauthStore
	client    oauthClientInfo
	discovery oauthDiscovery
	tokens    oauthTokens
	expiry    float64
}

func oauthTransport(o options, base http.RoundTripper) http.RoundTripper {
	if base == nil {
		base = http.DefaultTransport
	}
	source, _ := url.Parse(oauthSource(o)) // checked by validateOAuth
	return &oauthRoundTripper{o: o, source: source, machine: oauthGrant(o) == "client_credentials", browser: openOAuthBrowser,
		http: &http.Client{Transport: base, Timeout: 30 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}
}

func (a *oauthRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	if !strings.EqualFold(oauthOrigin(req.URL), oauthOrigin(a.source)) {
		// Never automatically forward a cached token to another host named
		// in a redirect, a downloaded OpenAPI document or an SSE event.
		base, err := url.Parse(a.o.baseURL)
		if req.Response != nil || err != nil || !strings.EqualFold(oauthOrigin(req.URL), oauthOrigin(base)) {
			return a.http.Transport.RoundTrip(req)
		}
	}
	version := req.Header.Get("MCP-Protocol-Version")
	sent, err := a.access(req.Context(), version)
	if err != nil {
		if req.Body != nil {
			_ = req.Body.Close()
		}
		return nil, &oauthFailure{err}
	}
	out := req.Clone(req.Context())
	if sent.token != "" {
		out.Header.Set("Authorization", "Bearer "+sent.token)
	}
	// NewRequest sets GetBody for byte/string readers. Only non-rewindable
	// streams need buffering to replay an upload after a challenge.
	if req.Body != nil && req.Body != http.NoBody && req.GetBody == nil {
		data, err := readBounded(req.Body)
		_ = req.Body.Close()
		if err != nil {
			return nil, err
		}
		out.GetBody = func() (io.ReadCloser, error) { return io.NopCloser(bytes.NewReader(data)), nil }
		out.Body, _ = out.GetBody()
	}
	resp, err := a.http.Transport.RoundTrip(out)
	if err != nil || (resp.StatusCode != 401 && resp.StatusCode != 403) {
		return resp, err
	}
	challenge := oauthChallenge(resp.Header)
	if resp.StatusCode == 403 && challenge["error"] != "insufficient_scope" {
		return resp, nil
	}
	_ = resp.Body.Close()
	access, err := a.authorize(req.Context(), sent, challenge, version)
	if err != nil {
		return nil, &oauthFailure{err}
	}
	retry := req.Clone(req.Context())
	if out.GetBody != nil {
		retry.Body, err = out.GetBody()
		if err != nil {
			return nil, err
		}
	}
	retry.Header.Set("Authorization", "Bearer "+access)
	return a.http.Transport.RoundTrip(retry)
}

// Track refreshes per request. An expired token can be refreshed before
// the first HTTP request or after a challenge, but only once in total.
type oauthAccess struct {
	token     string
	refreshed bool
}

func (a *oauthRoundTripper) access(ctx context.Context, version string) (oauthAccess, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.store == "" {
		if err := a.initialize(); err != nil {
			return oauthAccess{}, err
		}
	}
	if a.validAccess() {
		return oauthAccess{token: a.tokens.Access}, nil
	}
	if a.tokens.Refresh == "" || a.client.ID == "" {
		return oauthAccess{}, nil
	}
	unlock, err := a.lockAndReload(ctx, false)
	if err != nil {
		return oauthAccess{}, err
	}
	defer unlock()
	if a.validAccess() {
		return oauthAccess{token: a.tokens.Access}, nil
	}
	token, err := a.refresh(ctx, version)
	return oauthAccess{token: token, refreshed: token != ""}, err
}

func (a *oauthRoundTripper) validAccess() bool {
	return a.tokens.Access != "" && (a.expiry == 0 || oauthNow() < a.expiry)
}

// Caller holds the grant lock through token rotation or rejection cleanup.
func (a *oauthRoundTripper) refresh(ctx context.Context, version string) (string, error) {
	if a.tokens.Refresh == "" || a.client.ID == "" {
		return "", nil
	}
	if err := a.store.checkWritable(); err != nil {
		return "", fmt.Errorf("cannot persist refreshed OAuth credentials: %w", err)
	}
	form := url.Values{"grant_type": {"refresh_token"}, "refresh_token": {a.tokens.Refresh}, "client_id": {a.client.ID}}
	if err := a.exchange(ctx, form, version); err != nil {
		return "", err
	}
	return a.tokens.Access, nil
}

func (a *oauthRoundTripper) authorize(ctx context.Context, sent oauthAccess, challenge map[string]string, version string) (string, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	stepUp := challenge["error"] == "insufficient_scope"
	if a.o.noninteractive && !a.machine && (stepUp || a.tokens.Refresh == "") {
		return "", errLoginRequired
	}
	unlock, err := a.lockAndReload(ctx, !a.machine && !a.o.noninteractive)
	if err != nil {
		return "", err
	}
	defer unlock()
	if a.tokens.Access != sent.token && a.validAccess() {
		return a.tokens.Access, nil
	}
	// A resource can reject a token before its recorded expiry. Refresh it
	// once before requiring user interaction, except on scope escalation.
	if !stepUp && !sent.refreshed && !a.machine && a.tokens.Refresh != "" {
		if token, err := a.refresh(ctx, version); err != nil || token != "" {
			return token, err
		}
	}
	if a.o.noninteractive && !a.machine {
		return "", errLoginRequired
	}
	if !stepUp || a.discovery.Metadata.Token == "" {
		if err := a.discover(ctx, challenge["resource_metadata"]); err != nil {
			return "", err
		}
	}
	scope := a.scope(challenge["scope"])
	var form url.Values
	if a.machine {
		form = url.Values{"grant_type": {"client_credentials"}}
		if scope != "" {
			form.Set("scope", scope)
		}
	} else {
		var err error
		form, err = a.authorizationCode(ctx, scope, version)
		if err != nil {
			return "", err
		}
	}
	if err := a.exchange(ctx, form, version); err != nil {
		return "", err
	}
	return a.tokens.Access, nil
}

func (a *oauthRoundTripper) register(ctx context.Context, redirect, scope string) error {
	endpoint := a.discovery.Metadata.Register
	if endpoint == "" {
		endpoint = oauthOrigin(a.source) + "/register"
	}
	if _, err := a.endpoint(endpoint); err != nil {
		return err
	}
	name := a.o.oauthName
	if name == "" {
		name = "mcp2cli"
	}
	// Without a type, an OpenID Connect server assumes a web application, and may
	// refuse a loopback redirect URI for it.
	c := oauthClientInfo{Name: name, Application: "native", Scope: scope, Redirects: []string{redirect}, Grants: []string{"authorization_code", "refresh_token"}, Responses: []string{"code"}}
	data, err := json.Marshal(c)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(data))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := a.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	body, err := readBounded(resp.Body)
	if err != nil {
		return err
	}
	if resp.StatusCode != 200 && resp.StatusCode != 201 {
		return oauthResponseError("registration", resp.StatusCode, body)
	}
	if json.Unmarshal(body, &c) != nil || c.ID == "" {
		return errors.New("invalid OAuth registration response")
	}
	c.Redirects = []string{redirect}
	// Save an initial registration so an interrupted first login can reuse it.
	// A replacement must wait for persist to save it with its own tokens.
	if a.client.ID == "" {
		if err := a.store.save("client.json", c); err != nil {
			return err
		}
	}
	a.client = c
	return nil
}

func oauthResponseError(operation string, status int, body []byte) error {
	var problem struct {
		Code        string `json:"error"`
		Description string `json:"error_description"`
	}
	_ = json.Unmarshal(body, &problem)
	detail := strings.TrimSpace(problem.Code + " " + problem.Description)
	if detail == "" {
		detail = http.StatusText(status)
	}
	return fmt.Errorf("OAuth %s failed: %d %s", operation, status, detail)
}

func (a *oauthRoundTripper) exchange(ctx context.Context, form url.Values, version string) error {
	endpoint := a.discovery.Metadata.Token
	if endpoint == "" {
		endpoint = oauthOrigin(a.source) + "/token"
	}
	if _, err := a.endpoint(endpoint); err != nil {
		return err
	}
	a.setResource(form, version)
	method := a.client.Method
	if a.machine && len(a.discovery.Metadata.Methods) > 0 {
		for _, m := range a.discovery.Metadata.Methods {
			if m == "client_secret_basic" {
				method = m
				break
			}
			if m == "client_secret_post" {
				method = m
			}
		}
	}
	if method == "client_secret_post" {
		form.Set("client_id", a.client.ID)
		form.Set("client_secret", a.client.Secret)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, strings.NewReader(form.Encode()))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	if method == "client_secret_basic" && a.client.Secret != "" {
		escape := func(s string) string { return strings.ReplaceAll(url.QueryEscape(s), "+", "%20") }
		req.SetBasicAuth(escape(a.client.ID), escape(a.client.Secret))
	}
	resp, err := a.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	body, err := readBounded(resp.Body)
	if err != nil {
		return err
	}
	refresh := form.Get("grant_type") == "refresh_token"
	if resp.StatusCode != 200 {
		var problem struct {
			Code string `json:"error"`
		}
		valid := json.Unmarshal(body, &problem) == nil
		dead := valid && (problem.Code == "invalid_grant" || problem.Code == "invalid_client" || problem.Code == "unauthorized_client")
		if refresh && (resp.StatusCode == 401 || (resp.StatusCode == 400 && dead)) {
			// A definitive rejection starts over with a fresh challenge. On
			// transient errors leave the persisted grant untouched for retry.
			return a.forgetGrant()
		}
		return oauthResponseError(form.Get("grant_type"), resp.StatusCode, body)
	}
	t := oauthTokens{Type: "Bearer"}
	if json.Unmarshal(body, &t) != nil || t.Access == "" || !strings.EqualFold(t.Type, "Bearer") {
		return errors.New("invalid OAuth token response")
	}
	t.Type = "Bearer"
	if refresh && t.Refresh == "" {
		t.Refresh = a.tokens.Refresh
	}
	return a.persist(t)
}
