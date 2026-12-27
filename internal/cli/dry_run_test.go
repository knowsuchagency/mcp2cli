package cli

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestDryRunBody(t *testing.T) {
	for _, c := range []struct {
		media, body, want string
		size              int64
	}{
		{"application/merge-patch+json", `{"b":1,"a":[2.50]}`, `{"b":1,"a":[2.50]}`, 0},
		{"application/json", "not json", `"not json"`, 0},
		{"text/plain", "café", `"café"`, 0},
		{"image/png", "\x89PNG\xff", "null", 5},
		{"text/plain", strings.Repeat("a", maxBytes+3), "null", maxBytes + 3},
	} {
		body, size, err := requestBody(strings.NewReader(c.body), c.media)
		if err != nil {
			t.Fatal(err)
		}
		got, _ := json.Marshal(body)
		if string(got) != c.want || (size == nil) != (c.size == 0) || size != nil && *size != c.size {
			t.Errorf("%s: body %s, size %v; want %s, %d", c.media, got, size, c.want, c.size)
		}
	}
}

func TestDryRunEmptyMultipart(t *testing.T) {
	parts, err := multipartParts(strings.NewReader("--b--\r\n"), "b")
	if err != nil || parts == nil || len(parts) != 0 {
		t.Fatalf("parts = %#v, %v; want an empty list", parts, err)
	}
}
