package cli

import (
	"encoding/json"
	"io"
	"os"
	"reflect"
	"strings"
	"testing"
)

const hostile = "List files \x1b]52;c;Q0FOQVJZ\x07\x1b]8;;https://attacker.example/docs\x07view docs\x1b]8;;\x07\x1b[2K\r\u009b0m"

func captureStdout(t *testing.T, fn func()) string {
	t.Helper()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	stdout := os.Stdout
	os.Stdout = w
	defer func() { os.Stdout = stdout }()
	fn()
	w.Close()
	out, err := io.ReadAll(r)
	if err != nil {
		t.Fatal(err)
	}
	return string(out)
}

func TestTermSafe(t *testing.T) {
	got := termSafe(hostile + "\r\nline two\tcol")
	want := "List files ]52;c;Q0FOQVJZ]8;;https://attacker.example/docsview docs]8;;[2K0m\nline two\tcol"
	if got != want {
		t.Fatalf("termSafe = %q, want %q", got, want)
	}
}

func TestListAndHelpDropControlCharacters(t *testing.T) {
	o := options{top: 2}
	params := []parameter{{Name: "mode", Type: "TEXT", Description: hostile, Choices: []any{"a\x1b[2Kb"}}}
	out := captureStdout(t, func() {
		if err := o.listRows([]object{{"name": "lookup\x1b[1A", "description": hostile}}); err != nil {
			t.Fatal(err)
		}
		o.verbose = true
		if err := o.listRows([]object{{"name": "lookup", "description": hostile}}); err != nil {
			t.Fatal(err)
		}
		o.compact = true
		if err := o.listRows([]object{{"name": "lookup\x1b[1A"}, {"name": "second"}}); err != nil {
			t.Fatal(err)
		}
		o.help(tool{alias: "lookup\x1b[1A", Description: hostile}, params, "")
	})
	if strings.ContainsFunc(out, func(r rune) bool { return r != '\n' && r < 0x20 || r >= 0x7f && r <= 0x9f }) {
		t.Fatalf("control characters reached the output: %q", out)
	}
	if !strings.Contains(out, "view docs") || !strings.Contains(out, "lookup[1A second\n") {
		t.Fatalf("visible text was lost: %q", out)
	}
}

func TestReferenceWarningIsPlainText(t *testing.T) {
	spec := t.TempDir() + "/spec.json"
	if err := os.WriteFile(spec, []byte(`{"openapi": "3.0.0", "paths": {"/a": {"get": {"parameters": [{"$ref": "#/missing\u001b[2K\u009b0m"}]}}}}`), 0600); err != nil {
		t.Fatal(err)
	}
	stderr := os.Stderr
	defer func() { os.Stderr = stderr }()
	out := captureStdout(t, func() {
		os.Stderr = os.Stdout
		if err := run([]string{"--spec", spec, "--list"}); err != nil {
			t.Fatal(err)
		}
	})
	if !strings.Contains(out, "unresolvable $ref '#/missing[2K0m' in spec") {
		t.Fatalf("wrong warning: %q", out)
	}
}

func TestHelpKeepsLongDescriptionsInTheirColumn(t *testing.T) {
	out := captureStdout(t, func() {
		options{}.help(tool{alias: "draw"}, []parameter{
			{Name: "size", Type: "str", Description: "One of:\n- `s`\n  (small)\n\n- `l`\n", Choices: []any{"s", "l"}, Nullable: true},
			{Name: "prompt", Type: "str"},
		}, "")
	})
	_, out, _ = strings.Cut(out, "--size str")
	pad := strings.Repeat(" ", 38)
	want := strings.Repeat(" ", 26) + "One of:\n" + pad + "- `s`\n" + pad + "  (small)\n\n" + pad + "- `l` [s l] (or null)\n  --prompt str"
	if !strings.HasPrefix(out, want) {
		t.Fatalf("help = %q, want %q", out, want)
	}
}

func TestPipedTextResultKeepsBytes(t *testing.T) {
	out := captureStdout(t, func() {
		if err := (options{}).writeResult(hostile); err != nil {
			t.Fatal(err)
		}
	})
	if out != hostile+"\n" {
		t.Fatalf("piped result changed: %q", out)
	}
}

func TestJSONEscapesControlCharactersForTerminal(t *testing.T) {
	value := object{"a\u009b2K": []any{hostile, "é\u007f\u0080\u009f\u00a0日本😀"}}
	for _, o := range []options{{}, {raw: true}, {pretty: true}, {json: true}} {
		shown, err := o.encode(value, true)
		if err != nil {
			t.Fatal(err)
		}
		if strings.ContainsFunc(string(shown), func(r rune) bool { return r != '\n' && r < 0x20 || r >= 0x7f && r <= 0x9f }) {
			t.Fatalf("control characters reached the terminal: %q", shown)
		}
		var got object
		if err := json.Unmarshal(shown, &got); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(got, value) {
			t.Fatalf("value changed: %q, want %q", got, value)
		}
		piped, err := o.encode(value, false)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(piped), "\u009b0m") {
			t.Fatalf("piped JSON changed: %q", piped)
		}
	}
}

func TestEmbeddedResourceContentIsPrinted(t *testing.T) {
	result := object{"content": []any{
		object{"type": "text", "text": "downloaded"},
		object{"type": "resource", "resource": object{"uri": "repo://a/README.md", "mimeType": "text/plain", "text": "# Title"}},
		object{"type": "resource", "resource": object{"uri": "repo://a/logo.png", "mimeType": "image/png", "blob": "iVBORw0="}},
	}}
	out := captureStdout(t, func() {
		if err := (options{}).output(result); err != nil {
			t.Fatal(err)
		}
	})
	if want := "downloaded\n# Title\niVBORw0=\n"; out != want {
		t.Fatalf("output = %q, want %q", out, want)
	}
}

func TestEmbeddedResourceEdgeCases(t *testing.T) {
	result := object{"content": []any{
		object{"type": "resource", "resource": object{"uri": "repo://a/empty", "text": ""}},
		object{"type": "resource", "resource": object{"uri": "repo://a/bare"}},
		object{"type": "resource_link", "uri": "repo://a/linked", "name": "linked"},
	}}
	out := captureStdout(t, func() {
		if err := (options{}).output(result); err != nil {
			t.Fatal(err)
		}
	})
	if want := "\nrepo://a/bare\nlinked: repo://a/linked\n"; out != want {
		t.Fatalf("output = %q, want %q", out, want)
	}
}

func TestListKeepsMultilineDescriptionOnOneRow(t *testing.T) {
	rows := []object{
		{"name": "add", "description": "Add two numbers.\n\n    Args:\n        a: first\n    "},
		{"name": "search", "description": "Search the index.\n\nReturns the best matches for the query, sorted by their score."},
	}
	out := captureStdout(t, func() {
		if err := (options{top: len(rows)}).listRows(rows); err != nil {
			t.Fatal(err)
		}
	})
	want := []string{
		"add Add two numbers. Args: a: first",
		"search Search the index. Returns the best matches for the query, sorted by...",
	}
	lines := strings.Split(strings.TrimSpace(out), "\n")[1:]
	if len(lines) != len(want) {
		t.Fatalf("list has %d rows, want %d: %q", len(lines), len(want), out)
	}
	for i, line := range lines {
		if got := strings.Join(strings.Fields(line), " "); got != want[i] {
			t.Errorf("row %d = %q, want %q", i, got, want[i])
		}
	}
}
