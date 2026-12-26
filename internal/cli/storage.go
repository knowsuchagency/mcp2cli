package cli

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/user"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

func dataDir(key, fallback string) string {
	if dir := os.Getenv(key); dir != "" {
		return dir
	}
	home, err := os.UserHomeDir()
	if err != nil {
		// A predictable directory in the shared temp tree is not a safe
		// fallback for credential storage when HOME is absent.
		account, lookupErr := user.Current()
		if lookupErr != nil || !filepath.IsAbs(account.HomeDir) {
			return filepath.Join(os.DevNull, fallback)
		}
		home = account.HomeDir
	}
	return filepath.Join(home, fallback, "mcp2cli")
}
func cacheDir() string  { return dataDir("MCP2CLI_CACHE_DIR", ".cache") }
func configDir() string { return dataDir("MCP2CLI_CONFIG_DIR", ".config") }

func readPrivate(name string) ([]byte, error) {
	f, err := openPrivate(name)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	return io.ReadAll(f)
}

func writePrivate(name string, data []byte) error {
	dir := filepath.Dir(name)
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	f, err := os.CreateTemp(dir, ".mcp2cli-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, err = f.Write(data)
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return replacePrivate(f.Name(), name)
}

func digest(s string) string { h := sha256.Sum256([]byte(s)); return hex.EncodeToString(h[:8]) }
func (o options) cachePath(suffix string) string {
	key := o.cacheKey
	if key == "" {
		headers := make([]string, 0, len(o.auth))
		for _, pair := range o.auth {
			k, v, err := authPair(pair)
			if err != nil {
				return ""
			}
			headers = append(headers, k+":"+v)
		}
		sort.Strings(headers)
		cfg, _ := json.Marshal([]any{o.source(), o.transport, o.stdio != "", headers, o.env, o.roots, o.oauth, o.oauthID, o.oauthScope, o.oauthSecret})
		key = digest(string(cfg))
	} else if strings.ContainsAny(key, "/\\:") || !filepath.IsLocal(key) {
		key = digest(key)
	}
	return filepath.Join(cacheDir(), key+"_"+suffix+".json")
}
func (o options) loadCache(suffix string, out any) bool {
	if o.refresh || o.ttl <= 0 {
		return false
	}
	name := o.cachePath(suffix)
	f, err := openPrivate(name)
	if err != nil {
		return false
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || time.Since(info.ModTime()).Seconds() >= float64(o.ttl) {
		return false
	}
	data, err := readBounded(f)
	return err == nil && decode(data, out) == nil
}
func (o options) saveCache(suffix string, v any) {
	data, err := json.Marshal(v)
	if err == nil {
		err = writePrivate(o.cachePath(suffix), data)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "Warning: cannot save discovery cache:", err)
	}
}

type usageEntry struct {
	Count int    `json:"count"`
	Last  string `json:"last_used"`
}
type history map[string]map[string]usageEntry

func readUsage() history {
	var h history
	b, err := readPrivate(filepath.Join(cacheDir(), "usage.json"))
	if err != nil || json.Unmarshal(b, &h) != nil || h == nil {
		return history{}
	}
	return h
}
func (o options) record(name string) {
	h := readUsage()
	key := digest(o.source())
	if h[key] == nil {
		h[key] = map[string]usageEntry{}
	}
	e := h[key][name]
	e.Count++
	e.Last = time.Now().UTC().Format("2006-01-02T15:04:05.000000+00:00")
	h[key][name] = e
	// A failed statistics update must never cause a caller to retry a successful mutation.
	b, _ := json.Marshal(h)
	_ = writePrivate(filepath.Join(cacheDir(), "usage.json"), b)
}
func (o options) rank(rows []object) {
	switch o.order {
	case "default":
		return
	case "alpha":
		sort.SliceStable(rows, func(i, j int) bool { return rows[i]["name"].(string) < rows[j]["name"].(string) })
		return
	}
	bucket := readUsage()[digest(o.source())]
	if len(bucket) == 0 {
		return
	}
	score := func(row object) usageEntry {
		for _, key := range []string{"_usage", "toolName", "name"} {
			if name, ok := row[key].(string); ok && name != "" {
				return bucket[name]
			}
		}
		return usageEntry{}
	}
	sort.SliceStable(rows, func(i, j int) bool {
		a, b := score(rows[i]), score(rows[j])
		if o.order == "recent" {
			return a.Last > b.Last
		}
		return a.Count > b.Count
	})
}

// filtered reports whether a baked tool limits its commands by name.
func (o options) filtered() bool {
	include, _ := o.baked["include"].([]any)
	exclude, _ := o.baked["exclude"].([]any)
	return len(include)+len(exclude) > 0
}

// allowed applies the filters of a baked tool to a command. A pattern can match its
// name or one of its other names.
func (o options) allowed(name, method string, others ...string) bool {
	if o.baked == nil {
		return true
	}
	match := func(key string, empty bool) bool {
		values, _ := o.baked[key].([]any)
		if len(values) == 0 {
			return empty
		}
		for _, value := range values {
			pattern, _ := value.(string)
			if key == "methods" {
				if strings.EqualFold(pattern, method) {
					return true
				}
				continue
			}
			pattern = strings.ReplaceAll(pattern, "[!", "[^")
			for _, name := range append(others, name) {
				if ok, _ := path.Match(pattern, name); ok {
					return true
				}
			}
		}
		return false
	}
	return (method == "" || match("methods", true)) && match("include", true) && !match("exclude", false)
}
