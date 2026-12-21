package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strings"
	"unicode"
)

func loginLine(s string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsControl(r) || r == '\u2028' || r == '\u2029' {
			return ' '
		}
		return r
	}, s)
}

// Never print credentials embedded in a URL, a signed query or a fragment.
func loginURL(raw string) string {
	u, err := url.Parse(raw)
	if err != nil {
		return "<url>"
	}
	if u.Scheme == "http" || u.Scheme == "https" {
		return oauthOrigin(u) + u.EscapedPath()
	}
	return loginLine(raw) // local spec or an unresolved env:/file: reference
}

func (o options) loginTarget() string {
	if o.loginEndpoint != "" {
		return loginURL(o.loginEndpoint)
	}
	return loginURL(oauthSource(o))
}

func loginArg(s string) string {
	s = loginLine(s)
	if s != "" && strings.Trim(s, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@%+=:,./-") == "" {
		return s
	}
	return "'" + strings.ReplaceAll(s, "'", `'"'"'`) + "'"
}

func (o options) loginHint() string {
	if wrapper := os.Getenv("MCP2CLI_COMMAND"); wrapper != "" {
		return loginArg(wrapper) + " --auth-login"
	}
	if o.baked != nil {
		return "mcp2cli " + loginArg("@"+o.program()) + " --auth-login"
	}
	args := []string{"mcp2cli"}
	switch {
	case o.endpoint != "":
		args = append(args, "--mcp", o.loginTarget())
	case o.graphql != "":
		args = append(args, "--graphql", loginURL(o.graphql))
	case o.spec != "":
		args = append(args, "--spec", loginURL(o.spec))
		if o.baseURL != "" {
			args = append(args, "--base-url", loginURL(o.baseURL))
		}
	}
	args = append(args, "--oauth")
	if o.loginID != "" {
		args = append(args, "--oauth-client-id", o.loginID)
	}
	if secret := o.loginSecret; secret != "" {
		if !strings.HasPrefix(secret, "env:") && !strings.HasPrefix(secret, "file:") {
			secret = "<client-secret>"
		}
		args = append(args, "--oauth-client-secret", secret)
	}
	if o.oauthName != "" && o.oauthName != "mcp2cli" {
		args = append(args, "--oauth-client-name", o.oauthName)
	}
	if o.oauthScope != "" {
		args = append(args, "--oauth-scope", o.oauthScope)
	}
	if o.oauthRedirect != "" {
		args = append(args, "--oauth-redirect-uri", loginURL(o.oauthRedirect))
	}
	if o.oauthFlow != "" && o.oauthFlow != "auto" {
		args = append(args, "--oauth-flow", o.oauthFlow)
	}
	if o.oauthManual {
		args = append(args, "--oauth-manual-callback")
	}
	args = append(args, "--auth-login")
	for i, arg := range args {
		args[i] = loginArg(arg)
	}
	return strings.Join(args, " ")
}

func (o options) login() error {
	target := o.loginTarget()
	prefix := "login for " + target + " did not complete: "
	ctx := context.Background()
	var client *http.Client
	var mcp *mcpHTTP
	req, err := http.NewRequest(http.MethodGet, oauthSource(o), nil)
	if err != nil {
		return errors.New(prefix + "invalid URL")
	}
	if o.endpoint != "" {
		mcp, err = startMCPHTTP(ctx, o, nil, false)
		if err != nil {
			return err
		}
		defer mcp.close()
		client = mcp.client
		req.Header = mcp.headers.Clone()
		req.Header.Set("Accept", "text/event-stream")
	} else {
		client = o.httpClient()
		if err := o.setHeaders(req); err != nil {
			return err
		}
	}
	resp, err := client.Do(req)
	if err == nil && mcp != nil && resp.StatusCode == http.StatusMethodNotAllowed {
		// POST-only MCP servers can reject GET before checking credentials.
		resp.Body.Close()
		data, err := json.Marshal(object{"jsonrpc": "2.0", "id": 1, "method": "initialize",
			"params": object{"protocolVersion": protocol, "capabilities": object{},
				"clientInfo": object{"name": "mcp2cli", "version": version}}})
		if err != nil {
			return err
		}
		resp, err = mcp.request(ctx, http.MethodPost, data)
		if err != nil {
			return fmt.Errorf("%s%w", prefix, err)
		}
		if id := resp.Header.Get("Mcp-Session-Id"); id != "" {
			mcp.headers.Set("Mcp-Session-Id", id)
		}
	}
	if err != nil {
		// net/http wraps even OAuth failures in a url.Error with the full URL.
		var failure *oauthFailure
		if errors.As(err, &failure) {
			return fmt.Errorf("%s%w", prefix, failure)
		}
		return errors.New(prefix + "HTTP request failed")
	}
	// The resource may be a long-lived SSE stream. Only the headers matter.
	resp.Body.Close()
	status := resp.StatusCode
	if status == http.StatusUnauthorized {
		return errors.New(prefix + "the server still answered HTTP 401 after authorization; check the server and the --oauth-* options")
	}
	access := client.Transport.(*oauthRoundTripper).tokens.Access
	used := access != "" && resp.Request.Header.Get("Authorization") == "Bearer "+access
	if status < 200 || status >= 300 {
		detail := ""
		if !used {
			detail = "; nothing was stored"
		}
		return fmt.Errorf("%sthe server answered HTTP %d%s", prefix, status, detail)
	}
	if !used {
		return fmt.Errorf("%sthe server answered HTTP %d and did not request authorization; nothing was stored", prefix, status)
	}
	fmt.Fprintln(os.Stderr, "logged in:", target)
	return nil
}
