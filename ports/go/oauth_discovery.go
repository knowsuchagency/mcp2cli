package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"strings"
)

type oauthResource struct {
	Resource string   `json:"resource"`
	Servers  []string `json:"authorization_servers"`
	Scopes   []string `json:"scopes_supported,omitempty"`
}

type oauthMetadata struct {
	Issuer           string   `json:"issuer"`
	Authorization    string   `json:"authorization_endpoint,omitempty"`
	Token            string   `json:"token_endpoint"`
	Register         string   `json:"registration_endpoint,omitempty"`
	Scopes           []string `json:"scopes_supported,omitempty"`
	ResponseTypes    []string `json:"response_types_supported"`
	Grants           []string `json:"grant_types_supported,omitempty"`
	Methods          []string `json:"token_endpoint_auth_methods_supported,omitempty"`
	ChallengeMethods []string `json:"code_challenge_methods_supported,omitempty"`
	RequireIssuer    bool     `json:"authorization_response_iss_parameter_supported,omitempty"`
}

type oauthDiscovery struct {
	Server   string         `json:"auth_server_url,omitempty"`
	Metadata oauthMetadata  `json:"oauth_metadata"`
	Resource *oauthResource `json:"protected_resource_metadata"`
}

var oauthParam = regexp.MustCompile(`(?i)(?:^|[,\s]+)([a-z_]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^,\s]+))`)

func oauthChallenge(h http.Header) map[string]string {
	fields := make(map[string]string)
	for _, header := range h.Values("Www-Authenticate") {
		for _, match := range oauthParam.FindAllStringSubmatch(header, -1) {
			fields[strings.ToLower(match[1])] = match[2] + match[3]
		}
	}
	return fields
}

func oauthOrigin(u *url.URL) string { return u.Scheme + "://" + u.Host }

func oauthLoopback(host string) bool {
	switch strings.ToLower(host) {
	case "localhost", "127.0.0.1", "::1":
		return true
	}
	return false
}

// Never let discovery downgrade a credential-bearing request to plaintext.
// An explicitly configured HTTP server may use its own HTTP endpoints.
func (a *oauthRoundTripper) endpoint(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" || u.User != nil || u.Fragment != "" ||
		(u.Scheme != "https" && !(u.Scheme == "http" && (oauthLoopback(u.Hostname()) || oauthOrigin(u) == oauthOrigin(a.source)))) {
		return nil, errors.New("invalid or insecure OAuth endpoint URL")
	}
	return u, nil
}

func (a *oauthRoundTripper) metadata(ctx context.Context, raw string, out any) (bool, error) {
	if _, err := a.endpoint(raw); err != nil {
		return false, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, raw, nil)
	if err != nil {
		return false, err
	}
	req.Header.Set("MCP-Protocol-Version", protocol)
	resp, err := a.http.Do(req)
	if err != nil {
		return false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return false, nil
	}
	data, err := readBounded(resp.Body)
	if err != nil {
		return false, err
	}
	return json.Unmarshal(data, out) == nil, nil
}

func (a *oauthRoundTripper) discover(ctx context.Context, hint string) error {
	var d oauthDiscovery
	origin := oauthOrigin(a.source)
	root := origin + "/.well-known/oauth-protected-resource"
	candidates := []string{hint}
	if path := a.source.EscapedPath(); path != "" && path != "/" {
		candidates = append(candidates, root+path)
	}
	candidates = append(candidates, root)
	for i, raw := range candidates {
		if raw == "" || (i > 0 && raw == hint) {
			continue
		}
		var prm oauthResource
		ok, err := a.metadata(ctx, raw, &prm)
		if err != nil {
			return err
		}
		if !ok || len(prm.Servers) == 0 || prm.Resource == "" {
			continue
		}
		resource, err := a.endpoint(prm.Resource)
		if err != nil || !strings.EqualFold(oauthOrigin(resource), origin) || !strings.HasPrefix(strings.TrimSuffix(a.source.EscapedPath(), "/")+"/", strings.TrimSuffix(resource.EscapedPath(), "/")+"/") {
			return errors.New("OAuth protected resource does not match the server URL")
		}
		d.Server, d.Resource = prm.Servers[0], &prm
		break
	}
	base, path := origin, ""
	if d.Resource != nil {
		issuer, err := a.endpoint(d.Server)
		if err != nil {
			return err
		}
		base, path = oauthOrigin(issuer), strings.TrimRight(issuer.EscapedPath(), "/")
	}
	candidates = []string{base + "/.well-known/oauth-authorization-server" + path}
	if path != "" {
		candidates = append(candidates, base+"/.well-known/openid-configuration"+path)
	}
	candidates = append(candidates, base+path+"/.well-known/openid-configuration")
	for _, raw := range candidates {
		var md oauthMetadata
		ok, err := a.metadata(ctx, raw, &md)
		if err != nil {
			return err
		}
		if !ok || md.Issuer == "" || md.Token == "" {
			continue
		}
		if d.Server != "" && strings.TrimSuffix(md.Issuer, "/") != strings.TrimSuffix(d.Server, "/") {
			return fmt.Errorf("OAuth issuer mismatch: expected %s, got %s", d.Server, md.Issuer)
		}
		if _, err := a.endpoint(md.Issuer); err != nil {
			return err
		}
		d.Metadata = md
		break
	}
	if d.Server != "" && d.Metadata.Issuer == "" && base != origin {
		return errors.New("OAuth authorization server discovery failed")
	}
	a.discovery = d
	return nil
}

func (a *oauthRoundTripper) scope(challenge string) string {
	if challenge != "" {
		return challenge
	}
	if a.o.oauthScope != "" {
		return a.o.oauthScope
	}
	if prm := a.discovery.Resource; prm != nil && prm.Scopes != nil {
		return strings.Join(prm.Scopes, " ")
	}
	return strings.Join(a.discovery.Metadata.Scopes, " ")
}

func (a *oauthRoundTripper) setResource(form url.Values, version string) {
	if prm := a.discovery.Resource; prm != nil {
		form.Set("resource", prm.Resource)
	} else if version >= "2025-06-18" {
		form.Set("resource", oauthOrigin(a.source)+a.source.EscapedPath())
	}
}
