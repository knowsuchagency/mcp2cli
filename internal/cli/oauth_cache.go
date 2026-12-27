package cli

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

// Keep the Python cache layout. A URL alone cannot identify a grant: even
// the same client can hold both user and machine credentials.
type oauthStore string

func oauthHash(s string) string {
	h := sha256.Sum256([]byte(s))
	return fmt.Sprintf("%x", h[:8])
}

func oauthDir() (string, error) {
	root := os.Getenv("MCP2CLI_AUTH_DIR")
	if root == "" {
		return filepath.Join(cacheDir(), "oauth"), nil
	}
	// Never chmod a shared directory supplied by the caller.
	root = filepath.Clean(root)
	info, err := os.Lstat(root)
	if errors.Is(err, os.ErrNotExist) {
		return root, nil
	}
	if err != nil {
		return "", err
	}
	if !info.IsDir() || (runtime.GOOS != "windows" && info.Mode().Perm()&0077 != 0) {
		return "", fmt.Errorf("MCP2CLI_AUTH_DIR must be a private directory: %s", root)
	}
	return root, nil
}

func openOAuthStore(o options) (oauthStore, error) {
	client := "dcr"
	if o.oauthID != "" {
		client = oauthHash(o.oauthID)
	}
	root, err := oauthDir()
	if err != nil {
		return "", err
	}
	dir := filepath.Join(root, oauthHash(oauthSource(o))+"-"+client+"-"+oauthGrant(o))
	readOnly := o.authAction == authStatus
	for _, p := range []string{root, dir} {
		if err := secureOAuthPath(p, 0700, readOnly); err != nil {
			return "", err
		}
	}
	for _, name := range []string{"tokens.json", "tokens_meta.json", "client.json", "discovery.json"} {
		if err := secureOAuthPath(filepath.Join(dir, name), 0600, readOnly); err != nil {
			return "", err
		}
	}
	return oauthStore(dir), nil
}

func secureOAuthPath(path string, perm os.FileMode, readOnly bool) error {
	if perm == 0700 && !readOnly {
		if err := os.MkdirAll(path, perm); err != nil {
			return err
		}
	}
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) && (readOnly || perm == 0600) {
		return nil
	}
	if err != nil {
		return err
	}
	if (perm == 0700 && !info.IsDir()) || (perm == 0600 && !info.Mode().IsRegular()) {
		return fmt.Errorf("unsafe OAuth cache path: %s", path)
	}
	// Owner-only, read-only caches need no chmod to use a valid grant.
	if runtime.GOOS != "windows" && info.Mode().Perm()&^perm != 0 {
		if readOnly {
			return fmt.Errorf("OAuth cache path must be private: %s", path)
		}
		return os.Chmod(path, perm)
	}
	return nil
}

func (s oauthStore) read(name string, dst any) bool {
	data, err := readPrivate(filepath.Join(string(s), name))
	return err == nil && json.Unmarshal(data, dst) == nil
}

// Opening an existing lock is not proof that an atomic replacement is
// possible. Check the directory before spending a rotating refresh token.
func (s oauthStore) checkWritable() error {
	f, err := os.CreateTemp(string(s), ".mcp2cli-*")
	if err != nil {
		return err
	}
	return errors.Join(f.Close(), os.Remove(f.Name()))
}

func (s oauthStore) save(name string, value any) error {
	path := filepath.Join(string(s), name)
	if value == nil {
		err := os.Remove(path)
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	data, err := json.Marshal(value)
	if err != nil {
		return err
	}
	return writePrivate(path, data)
}

type oauthClientInfo struct {
	ID          string   `json:"client_id,omitempty"`
	Secret      string   `json:"client_secret,omitempty"`
	Name        string   `json:"client_name,omitempty"`
	Application string   `json:"application_type,omitempty"`
	Method      string   `json:"token_endpoint_auth_method,omitempty"`
	Redirects   []string `json:"redirect_uris"`
	Grants      []string `json:"grant_types"`
	Responses   []string `json:"response_types"`
	Scope       string   `json:"scope,omitempty"`
}

type oauthTokens struct {
	Access   string      `json:"access_token"`
	Type     string      `json:"token_type"`
	Refresh  string      `json:"refresh_token,omitempty"`
	Lifetime json.Number `json:"expires_in,omitempty"`
	Scope    string      `json:"scope,omitempty"`
}

type oauthExpiry struct {
	At float64 `json:"expires_at"`
}

func oauthNow() float64 { return float64(time.Now().UnixNano()) / 1e9 }

func (a *oauthRoundTripper) initialize() error {
	s, err := openOAuthStore(a.o)
	if err != nil {
		return err
	}
	a.store = s
	a.reload(false)
	return nil
}

// Static client credentials come from the caller every time. Only the
// callback port needs to survive a restart; DCR needs the full registration.
func (s oauthStore) saveRedirects(redirects []string) error {
	if len(redirects) == 0 {
		return s.save("client.json", nil)
	}
	return s.save("client.json", struct {
		Redirects []string `json:"redirect_uris"`
	}{redirects})
}

func (a *oauthRoundTripper) reload(locked bool) {
	s := a.store
	var c oauthClientInfo
	if !s.read("client.json", &c) {
		c = oauthClientInfo{}
	}
	if a.o.oauthID != "" {
		if c.Secret != "" && !a.o.offlineAuth() {
			// Legacy cleanup is best effort. Never delay a valid token, nor
			// overwrite a callback another process saved while we read.
			if locked {
				_ = s.saveRedirects(c.Redirects)
			} else if unlock, err := s.tryLock(); err == nil {
				defer unlock()
				a.reload(true)
				return
			}
		}
		c = oauthClientInfo{ID: a.o.oauthID, Secret: a.o.oauthSecret, Method: "none", Scope: a.o.oauthScope,
			Grants: []string{"authorization_code", "refresh_token"}, Responses: []string{"code"}, Redirects: c.Redirects}
		if a.machine {
			c.Method = "client_secret_basic"
		} else if c.Secret != "" {
			c.Method = "client_secret_post"
		}
	} else if c.ID == "" {
		c = oauthClientInfo{}
	}
	if !a.machine && a.o.oauthRedirect != "" {
		c.Redirects = []string{a.o.oauthRedirect}
	}
	a.client = c
	a.tokens, a.expiry, a.discovery = oauthTokens{}, 0, oauthDiscovery{}
	tokens := oauthTokens{Type: "Bearer"}
	if s.read("tokens.json", &tokens) && tokens.Access != "" && strings.EqualFold(tokens.Type, "Bearer") {
		a.tokens = tokens
		var expiry oauthExpiry
		if s.read("tokens_meta.json", &expiry) {
			a.expiry = expiry.At
		}
		var d oauthDiscovery
		if s.read("discovery.json", &d) && d.Metadata.Token != "" && d.Metadata.Issuer != "" {
			a.discovery = d
		}
	}
}

func (a *oauthRoundTripper) persist(t oauthTokens) error {
	var expiry float64
	var meta any
	if t.Lifetime != "" {
		seconds, err := t.Lifetime.Float64()
		if err != nil {
			return errors.New("invalid OAuth token lifetime")
		}
		expiry = oauthNow() + seconds
		meta = oauthExpiry{At: expiry}
	}
	if a.o.oauthID == "" {
		if err := a.store.save("client.json", a.client); err != nil {
			return err
		}
	} else if !a.machine {
		if err := a.store.saveRedirects(a.client.Redirects); err != nil {
			return err
		}
	}
	var discovery any
	if a.discovery.Metadata.Issuer != "" {
		discovery = a.discovery
	}
	if err := a.store.save("discovery.json", discovery); err != nil {
		return err
	}
	if err := a.store.save("tokens.json", t); err != nil {
		return err
	}
	if err := a.store.save("tokens_meta.json", meta); err != nil {
		return err
	}
	a.tokens, a.expiry = t, expiry
	return nil
}

func (a *oauthRoundTripper) forgetGrant() error {
	for _, name := range []string{"tokens.json", "tokens_meta.json", "discovery.json", "client.json"} {
		if err := a.store.save(name, nil); err != nil {
			return err
		}
	}
	a.tokens, a.expiry, a.discovery = oauthTokens{}, 0, oauthDiscovery{}
	if a.o.oauthID == "" {
		a.client = oauthClientInfo{}
	}
	return nil
}
