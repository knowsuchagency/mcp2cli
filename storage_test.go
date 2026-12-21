package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestUsageRanksWireNamesAndPreservesTies(t *testing.T) {
	t.Setenv("MCP2CLI_CACHE_DIR", t.TempDir())
	o := options{endpoint: "https://example.test/tools"}
	o.record("fetchData")
	o.record("fetchData")
	o.record("list_files")
	rows := []object{{"name": "zero"}, {"name": "another"}, {"name": "list-files", "toolName": "list_files"}, {"name": "fetch-data", "toolName": "fetchData"}}
	o.rank(rows)
	var names []string
	for _, row := range rows {
		names = append(names, row["name"].(string))
	}
	if !slices.Equal(names, []string{"fetch-data", "list-files", "zero", "another"}) {
		t.Fatal(names)
	}
	h := readUsage()
	h[digest(o.source())]["list_files"] = usageEntry{Count: 1, Last: "9999-01-01T00:00:00Z"}
	data, err := json.Marshal(h)
	if err != nil {
		t.Fatal(err)
	}
	if err := writePrivate(filepath.Join(cacheDir(), "usage.json"), data); err != nil {
		t.Fatal(err)
	}
	o.order = "recent"
	o.rank(rows)
	if rows[0]["name"] != "list-files" {
		t.Fatal(rows)
	}
}

func TestCacheRotationAndCorruption(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("MCP2CLI_CACHE_DIR", dir)
	t.Setenv("TOKEN", "first")
	o := options{endpoint: "https://example.test/mcp", auth: []string{"Authorization:env:TOKEN"}, ttl: 3600}
	o.saveCache("tools", []object{{"name": "first", "_meta": object{"extra": true}}})
	var tools []tool
	if !o.loadCache("tools", &tools) || len(tools) != 1 || tools[0].alias != "first" {
		t.Fatal("catalog lost")
	}
	t.Setenv("TOKEN", "second")
	if o.loadCache("tools", &tools) {
		t.Fatal("reused catalog across credentials")
	}
	o.cacheKey = "../elsewhere"
	filename := o.cachePath("tools")
	if filepath.Dir(filename) != dir {
		t.Fatal("cache key escaped directory")
	}
	if err := os.WriteFile(filename, []byte("[{"), 0600); err != nil {
		t.Fatal(err)
	}
	if o.loadCache("tools", &tools) {
		t.Fatal("used partial catalog")
	}
}
