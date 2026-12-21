package cli

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"time"
)

func oauthRedirectURL(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil || u.User != nil || u.Fragment != "" {
		return nil, errors.New("invalid --oauth-redirect-uri")
	}
	if u.Scheme != "http" {
		return nil, fmt.Errorf("--oauth-redirect-uri must use http://, got '%s://'. The local callback server is plain HTTP; use http://<host>:<port>/path.", u.Scheme)
	}
	if n, err := strconv.ParseUint(u.Port(), 10, 16); err != nil || n == 0 {
		return nil, errors.New("--oauth-redirect-uri must include a positive port number (e.g. http://localhost:3334/oauth/callback)")
	}
	if !oauthLoopback(u.Hostname()) {
		return nil, fmt.Errorf("--oauth-redirect-uri host must be a loopback address (localhost, 127.0.0.1, or ::1), got '%s'.", u.Hostname())
	}
	return u, nil
}

// Reserve the random port before registration. Cached and caller-chosen
// ports are never touched while merely loading or refreshing credentials.
func (a *oauthRoundTripper) callbackListener(ctx context.Context, lc net.ListenConfig) (string, net.Listener, error) {
	raw := a.o.oauthRedirect
	if raw == "" && len(a.client.Redirects) > 0 {
		raw = a.client.Redirects[0]
	}
	u := &url.URL{Scheme: "http", Host: "127.0.0.1:0", Path: "/callback"}
	if raw != "" {
		var err error
		u, err = oauthRedirectURL(raw)
		if err != nil {
			return "", nil, err
		}
		if a.o.oauthManual {
			return raw, nil, nil
		}
	}
	host := u.Hostname()
	if strings.EqualFold(host, "localhost") {
		host = "127.0.0.1"
	}
	ln, err := lc.Listen(ctx, "tcp", net.JoinHostPort(host, u.Port()))
	if raw != "" && errors.Is(err, addressInUse) {
		if a.o.oauthRedirect != "" {
			return "", nil, fmt.Errorf("OAuth callback port %s on %s is in use (%w). Free it or pass another --oauth-redirect-uri", u.Port(), host, err)
		}
		// Only a busy cached port can be replaced. Keep the host and path.
		ln, err = lc.Listen(ctx, "tcp", net.JoinHostPort(host, "0"))
		raw = ""
	}
	if err != nil {
		return "", nil, err
	}
	if raw == "" {
		u.Host = net.JoinHostPort(u.Hostname(), strconv.Itoa(ln.Addr().(*net.TCPAddr).Port))
		raw = u.String()
	}
	if a.o.oauthManual {
		return raw, nil, ln.Close()
	}
	return raw, ln, nil
}

func openOAuthBrowser(raw string) {
	// Use argv, not a shell: authorization URLs contain server-supplied text.
	var cmd *exec.Cmd
	if name := os.Getenv("BROWSER"); name != "" {
		cmd = exec.Command(name, raw)
	} else {
		switch runtime.GOOS {
		case "darwin":
			cmd = exec.Command("open", raw)
		case "windows":
			cmd = exec.Command("rundll32.exe", "url.dll,FileProtocolHandler", raw)
		default:
			cmd = exec.Command("xdg-open", raw)
		}
	}
	// The printed URL is also usable when no desktop opener is installed.
	if cmd.Start() == nil {
		go func() { _ = cmd.Wait() }()
	}
}

func promptOAuthCallback(in io.Reader, out io.Writer) (url.Values, error) {
	scanner := bufio.NewScanner(in)
	for remaining := 2; ; remaining-- {
		fmt.Fprint(out, "Paste the full callback URL here: ")
		if !scanner.Scan() {
			if err := scanner.Err(); err != nil {
				return nil, err
			}
			return nil, errors.New("stdin closed before an OAuth callback URL was pasted; --oauth-manual-callback needs an interactive terminal.")
		}
		text := strings.Trim(strings.TrimSpace(scanner.Text()), `'"`)
		query, _, _ := strings.Cut(text, "#")
		if _, tail, ok := strings.Cut(query, "?"); ok {
			query = tail
		}
		params, err := url.ParseQuery(query)
		var msg string
		switch {
		case text == "":
			msg = "No callback URL provided."
		case err != nil:
			msg = "Invalid callback URL."
		case params.Get("error") != "":
			return nil, oauthCallbackError(params)
		case params.Get("code") == "":
			msg = "That URL has no 'code' parameter. Paste the entire URL from the browser's address bar, including everything after the '?'."
		case params.Get("state") == "":
			msg = "That URL has no 'state' parameter. Paste the URL unmodified -- state is required to prevent CSRF."
		default:
			return params, nil
		}
		if remaining == 0 {
			return nil, errors.New(msg)
		}
		fmt.Fprintf(out, "%s (%d attempt(s) left)\n", msg, remaining)
	}
}

func oauthCallbackError(q url.Values) error {
	if detail := q.Get("error_description"); detail != "" {
		return fmt.Errorf("OAuth error: %s (%s)", q.Get("error"), detail)
	}
	return fmt.Errorf("OAuth error: %s", q.Get("error"))
}

func validateOAuthCallback(q url.Values, state string, md oauthMetadata) error {
	if q.Get("error") != "" {
		return oauthCallbackError(q)
	}
	if len(q["state"]) != 1 || subtle.ConstantTimeCompare([]byte(q.Get("state")), []byte(state)) != 1 {
		return errors.New("OAuth state parameter mismatch")
	}
	if len(q["code"]) != 1 || q.Get("code") == "" {
		return errors.New("no authorization code received")
	}
	iss := q.Get("iss")
	if iss == "" && md.RequireIssuer {
		return errors.New("authorization response missing iss parameter advertised by the authorization server")
	}
	if len(q["iss"]) > 1 || (iss != "" && iss != md.Issuer) {
		return errors.New("OAuth authorization response issuer mismatch")
	}
	return nil
}

func (a *oauthRoundTripper) callback(ctx context.Context, ln net.Listener, authURL, redirect, state string) (string, error) {
	if a.o.oauthManual {
		fmt.Fprintf(os.Stderr, "Open this URL in a browser on any machine and authorize:\n\n%s\n\nThe page you land on will fail to load -- that is expected, nothing is listening there. Only its URL matters.\n", authURL)
		q, err := promptOAuthCallback(os.Stdin, os.Stderr)
		if err != nil {
			return "", err
		}
		return q.Get("code"), validateOAuthCallback(q, state, a.discovery.Metadata)
	}
	type result struct {
		code string
		err  error
	}
	done := make(chan result, 1)
	u, _ := url.Parse(redirect)
	path := u.Path
	if path == "" {
		path = "/"
	}
	md := a.discovery.Metadata
	server := http.Server{ReadHeaderTimeout: 5 * time.Second, WriteTimeout: 5 * time.Second, Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != path {
			http.NotFound(w, r)
			return
		}
		q := r.URL.Query()
		err := validateOAuthCallback(q, state, md)
		message := "Authorization successful"
		if err != nil {
			message = "Authorization failed"
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		fmt.Fprintf(w, "<h1>%s</h1><p>You can close this tab.</p>", message)
		_ = http.NewResponseController(w).Flush()
		select {
		case done <- result{q.Get("code"), err}:
		default:
		}
	})}
	defer server.Close()
	go func() {
		if err := server.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			select {
			case done <- result{err: err}:
			default:
			}
		}
	}()
	fmt.Fprintf(os.Stderr, "Opening browser for authorization...\nIf browser doesn't open, visit: %s\n", authURL)
	a.browser(authURL)
	timer := time.NewTimer(5 * time.Minute)
	defer timer.Stop()
	select {
	case res := <-done:
		return res.code, res.err
	case <-ctx.Done():
		return "", ctx.Err()
	case <-timer.C:
		return "", errors.New("OAuth callback timed out after 5 minutes")
	}
}

func (a *oauthRoundTripper) authorizationCode(ctx context.Context, scope, version string) (url.Values, error) {
	md := a.discovery.Metadata
	if len(md.ChallengeMethods) > 0 && !slices.Contains(md.ChallengeMethods, "S256") {
		return nil, errors.New("OAuth server does not support PKCE S256")
	}
	raw := md.Authorization
	if raw == "" {
		raw = oauthOrigin(a.source) + "/authorize"
	}
	u, err := a.endpoint(raw)
	if err != nil {
		return nil, err
	}
	redirect, ln, err := a.callbackListener(ctx, net.ListenConfig{Control: exclusiveSocketControl})
	if err != nil {
		return nil, err
	}
	if ln != nil {
		defer ln.Close()
	}
	if a.o.oauthID == "" && (a.client.ID == "" || !slices.Contains(a.client.Redirects, redirect)) {
		if err := a.register(ctx, redirect, scope); err != nil {
			return nil, err
		}
	}
	a.client.Redirects = []string{redirect}
	var entropy [64]byte
	if _, err := rand.Read(entropy[:]); err != nil {
		return nil, err
	}
	state := base64.RawURLEncoding.EncodeToString(entropy[:32])
	verifier := base64.RawURLEncoding.EncodeToString(entropy[32:])
	challenge := sha256.Sum256([]byte(verifier))
	params := u.Query()
	params.Set("response_type", "code")
	params.Set("client_id", a.client.ID)
	params.Set("redirect_uri", redirect)
	params.Set("state", state)
	params.Set("code_challenge", base64.RawURLEncoding.EncodeToString(challenge[:]))
	params.Set("code_challenge_method", "S256")
	if scope != "" {
		params.Set("scope", scope)
	}
	a.setResource(params, version)
	u.RawQuery = params.Encode()
	code, err := a.callback(ctx, ln, u.String(), redirect, state)
	if err != nil {
		return nil, err
	}
	return url.Values{"grant_type": {"authorization_code"}, "code": {code}, "code_verifier": {verifier}, "redirect_uri": {redirect}, "client_id": {a.client.ID}}, nil
}
