package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"slices"
	"sort"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

// termSafe removes the control characters in server-supplied text, keeping
// newline and tab, so escape sequences (cursor moves, OSC 8 links, OSC 52
// clipboard writes) never reach a terminal. A CRLF becomes a newline; a lone
// CR is dropped, since it can return to the start of a line and overwrite it.
func termSafe(s string) string {
	s = strings.ReplaceAll(s, "\r\n", "\n")
	return strings.Map(func(r rune) rune {
		if r == '\n' || r == '\t' || !unicode.IsControl(r) {
			return r
		}
		return -1
	}, s)
}

// termSafeJSON escapes the control characters the JSON encoder leaves alone,
// DEL and U+0080 to U+009F. A terminal can take U+009B for the start of an
// escape sequence. In JSON they only occur inside strings, so the value stays
// the same.
func termSafeJSON(data []byte) []byte {
	var out []byte
	for _, r := range string(data) {
		if r >= 0x7f && r <= 0x9f {
			out = fmt.Appendf(out, `\u%04x`, r)
		} else {
			out = utf8.AppendRune(out, r)
		}
	}
	return out
}

func isTerminal(f *os.File) bool {
	info, err := f.Stat()
	return err == nil && info.Mode()&os.ModeCharDevice != 0
}

// printText writes a text result. Piped output keeps its exact bytes for the
// programs reading it; a terminal gets it without control characters.
func printText(text string) {
	if isTerminal(os.Stdout) {
		text = termSafe(text)
	}
	fmt.Println(text)
}

func authPair(pair string) (string, string, error) {
	k, v, ok := strings.Cut(pair, ":")
	k = strings.TrimSpace(k)
	if !ok || k == "" {
		return "", "", errors.New("invalid auth header format: expected Name:Value")
	}
	value, err := resolve(strings.TrimSpace(v))
	if err != nil {
		return "", "", err
	}
	if strings.ContainsAny(value, "\r\n\x00") {
		return "", "", errors.New("invalid auth header value")
	}
	return http.CanonicalHeaderKey(k), value, nil
}
func (o options) setHeaders(req *http.Request) error {
	for _, pair := range o.auth {
		key, value, err := authPair(pair)
		if err != nil {
			return err
		}
		req.Header.Set(key, value)
	}
	return nil
}
func (o options) httpClient() *http.Client {
	client := &http.Client{Transport: http.DefaultTransport, Timeout: 60 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	if o.oauth {
		client.Timeout = 10 * time.Minute
		client.Transport = oauthTransport(o, client.Transport)
	}
	return client
}

// withRedirect adds to the error text of a response where it redirects to, as
// redirects are not followed. The query is left out: it can hold a signature or
// a token.
func withRedirect(text string, resp *http.Response) string {
	if resp.StatusCode < 300 || resp.StatusCode >= 400 {
		return text
	}
	target, err := resp.Location()
	if err != nil {
		return text
	}
	target.RawQuery, target.ForceQuery = "", false
	return strings.TrimSpace(text) + " (redirects to " + target.Redacted() + ")"
}
func (o options) httpResult(resp *http.Response) error {
	defer resp.Body.Close()
	data, err := readBounded(resp.Body)
	if err != nil {
		return err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return errors.New(withRedirect(fmt.Sprintf("HTTP %d: %s", resp.StatusCode, data), resp))
	}
	// A piped raw body may be a binary download, so add nothing to it.
	if o.raw && !o.json && !isTerminal(os.Stdout) {
		_, err = os.Stdout.Write(data)
		return err
	}
	return o.writeResult(string(data))
}
func (o options) emit(v any) error {
	data, err := o.encode(v, isTerminal(os.Stdout))
	if err != nil {
		return err
	}
	_, err = os.Stdout.Write(data)
	return err
}

func (o options) encode(v any, terminal bool) ([]byte, error) {
	var out bytes.Buffer
	enc := json.NewEncoder(&out)
	enc.SetEscapeHTML(false)
	if o.pretty || (terminal && !o.raw) {
		enc.SetIndent("", "  ")
	}
	if err := enc.Encode(v); err != nil {
		return nil, err
	}
	if terminal {
		return termSafeJSON(out.Bytes()), nil
	}
	return out.Bytes(), nil
}
func limit(n, length int) int {
	if n < 0 {
		return max(0, length+n)
	}
	return min(n, length)
}
func (o options) writeResult(data any) error {
	if o.raw && !o.json {
		if text, ok := data.(string); ok {
			printText(text)
			return nil
		}
		o.pretty = false
		return o.emit(data)
	}
	if text, ok := data.(string); ok {
		var parsed any
		if decode([]byte(text), &parsed) == nil {
			data = parsed
		} else if !o.json {
			printText(text)
			return nil
		}
	}
	if values, ok := data.([]any); ok {
		data = values[:limit(o.head, len(values))]
	}
	if o.toon && !o.json {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		cmd := exec.CommandContext(ctx, "toon")
		if cmd.Err != nil {
			cmd = exec.CommandContext(ctx, "npx", "--no", "@toon-format/cli")
		}
		raw, err := json.Marshal(data)
		if err != nil {
			return err
		}
		cmd.Stdin = bytes.NewReader(raw)
		if text, err := cmd.Output(); err == nil && utf8.Valid(text) {
			if isTerminal(os.Stdout) {
				text = []byte(termSafe(string(text)))
			}
			_, err = os.Stdout.Write(text)
			return err
		}
		fmt.Fprintln(os.Stderr, "Warning: --toon requires the TOON CLI (@toon-format/cli). Install with: npm install -g @toon-format/cli")
	}
	return o.emit(data)
}

var toolError = errors.New("tool reported an error")

// Preserve the Python SDK's public JSON shape, but never rewrite keys
// inside tool-owned structuredContent or the raw --schema response.
func normalizeMeta(node object) {
	if meta, ok := node["_meta"]; ok {
		node["meta"] = meta
		delete(node, "_meta")
	} else if _, ok := node["meta"]; !ok {
		node["meta"] = nil
	}
}

func normalizeContent(block object) {
	normalizeMeta(block)
	if _, ok := block["annotations"]; !ok {
		block["annotations"] = nil
	}
}

func normalizeToolResult(result object) {
	normalizeMeta(result)
	if _, ok := result["structuredContent"]; !ok {
		result["structuredContent"] = nil
	}
	if _, ok := result["isError"]; !ok {
		result["isError"] = false
	}
	blocks, _ := result["content"].([]any)
	for _, block := range blocks {
		if item, ok := block.(object); ok && item != nil {
			normalizeContent(item)
		}
	}
}

func (o options) output(result object) error {
	failed, _ := result["isError"].(bool)
	if o.json {
		normalizeToolResult(result)
		if err := o.emit(result); err != nil {
			return err
		}
		if failed {
			return toolError
		}
		return nil
	}
	blocks, _ := result["content"].([]any)
	var parts []string
	for _, b := range blocks {
		block, _ := b.(object)
		// An embedded resource nests its text, or its base64 blob, one level down.
		// With neither, name it by its URI rather than dropping it silently.
		if resource, ok := block["resource"].(object); ok {
			for _, key := range []string{"text", "blob", "uri"} {
				if body, ok := resource[key].(string); ok {
					parts = append(parts, body)
					break
				}
			}
			continue
		}
		if text, ok := block["text"].(string); ok {
			parts = append(parts, text)
		} else if data, ok := block["data"].(string); ok {
			parts = append(parts, data)
		} else if uri, ok := block["uri"].(string); ok {
			if name, _ := block["name"].(string); name != "" {
				uri = name + ": " + uri
			}
			parts = append(parts, uri)
		}
	}
	text := strings.Join(parts, "\n")
	if text == "" && result["structuredContent"] != nil {
		if !failed {
			return o.writeResult(result["structuredContent"])
		}
		data, _ := json.Marshal(result["structuredContent"])
		text = string(data)
	}
	if failed {
		if text == "" {
			text = toolError.Error()
		}
		return errors.New(text)
	}
	return o.writeResult(text)
}

func hasParam(params []parameter, name string) bool {
	return slices.ContainsFunc(params, func(p parameter) bool { return p.Name == name })
}

func jsonBodyHelp(body bool) string {
	if body {
		return "--req-json JSON | --stdin"
	}
	return ""
}

// help prints the usage of a command. body is the line for the flags that take
// its whole input, if it has any.
func (o options) help(t tool, params []parameter, body string) {
	fmt.Printf("usage: %s %s [options]\n%s\n\n", o.program(), termSafe(t.alias), termSafe(t.Description))
	if o.spec == "" && o.graphql == "" && !hasParam(params, "schema") {
		fmt.Println("  --schema  Print the raw tool definition")
	}
	if body != "" {
		fmt.Println("  " + termSafe(body))
	}
	for _, p := range params {
		label := "--" + p.Name + " " + p.Type
		if p.kind == "boolean" {
			label = "--" + p.Name
			if !hasParam(params, "no-"+p.Name) {
				label += " | --no-" + p.Name
			}
		}
		if p.Required {
			label += " (required)"
		}
		fmt.Printf("  %-35s %s", termSafe(label), indentLines(termSafe(p.Description), 38))
		choices := slices.DeleteFunc(slices.Clone(p.Choices), func(c any) bool { return c == nil })
		if len(choices) > 0 {
			fmt.Printf(" %s", termSafe(fmt.Sprint(choices)))
		}
		if p.Nullable {
			fmt.Print(" (or null)")
		}
		fmt.Println()
	}
}

// indentLines puts every line of text after the first in the column of the first.
func indentLines(text string, column int) string {
	lines := strings.Split(strings.TrimSpace(text), "\n")
	for i, line := range lines[1:] {
		line = strings.TrimRight(line, " \t")
		if line != "" {
			line = strings.Repeat(" ", column) + line
		}
		lines[i+1] = line
	}
	return strings.Join(lines, "\n")
}

func formatDescription(text string, verbose bool, width, indent, maximum int) string {
	if !verbose {
		// Docstring descriptions span lines; keep each command on one.
		text = strings.Join(strings.Fields(text), " ")
		if utf8.RuneCountInString(text) <= maximum {
			return text
		}
		text = string([]rune(text)[:maximum])
		if i := strings.LastIndexByte(text, ' '); i >= 0 {
			text = text[:i]
		}
		return strings.TrimSpace(text) + "..."
	}
	var b strings.Builder
	col := 0
	for _, word := range strings.Fields(text) {
		size := utf8.RuneCountInString(word)
		if col > 0 {
			if col+1+size > width {
				b.WriteByte('\n')
				b.WriteString(strings.Repeat(" ", indent))
				col = indent
			} else {
				b.WriteByte(' ')
				col++
			}
		}
		b.WriteString(word)
		col += size
	}
	return b.String()
}
func (o options) listRows(rows []object) error {
	if o.search != "" {
		needle := strings.ToLower(o.search)
		rows = slices.DeleteFunc(rows, func(r object) bool {
			desc, _ := r["description"].(string)
			return !strings.Contains(strings.ToLower(r["name"].(string)), needle) && !strings.Contains(strings.ToLower(desc), needle)
		})
		if !o.json && len(rows) == 0 {
			fmt.Printf("\nNo tools matching '%s'.\n", o.search)
			return nil
		}
		if !o.compact && !o.json {
			fmt.Printf("\nTools matching '%s':\n", o.search)
		}
	} else if !o.compact && !o.json && o.spec == "" && o.graphql == "" {
		fmt.Println("\nAvailable tools:")
	}
	o.rank(rows)
	rows = rows[:limit(o.top, len(rows))]
	if o.compact {
		names := make([]string, len(rows))
		for i, row := range rows {
			names[i] = row["name"].(string)
		}
		if o.json {
			return o.emit(names)
		}
		fmt.Println(termSafe(strings.Join(names, " ")))
		return nil
	}
	if o.json {
		if rows == nil {
			rows = []object{}
		}
		for _, row := range rows {
			delete(row, "_usage")
			if p, ok := row["parameters"].([]parameter); ok && p == nil {
				row["parameters"] = []parameter{}
			}
		}
		return o.emit(rows)
	}
	groups := map[string][]object{}
	var titles []string
	for _, r := range rows {
		group := ""
		if o.spec != "" {
			prefix, _, ok := strings.Cut(r["name"].(string), "-")
			group = "other"
			if ok {
				group = prefix
			}
		} else if o.graphql != "" {
			if r["operationType"] == "mutation" {
				group = "mutations"
			} else {
				group = "queries"
			}
		}
		if groups[group] == nil {
			titles = append(titles, group)
		}
		groups[group] = append(groups[group], r)
	}
	if o.spec != "" {
		sort.Strings(titles)
	}
	for _, title := range titles {
		if title != "" {
			fmt.Printf("\n%s:\n", termSafe(title))
		}
		for _, row := range groups[title] {
			desc, _ := row["description"].(string)
			desc = termSafe(desc)
			name := termSafe(fmt.Sprint(row["name"]))
			switch {
			case o.spec != "":
				fmt.Printf("  %-45s %-6s %s\n", name, row["method"], formatDescription(desc, o.verbose, 110, 54, 60))
			case o.graphql != "":
				fmt.Printf("  %-40s  %s\n", name, formatDescription(desc, o.verbose, 100, 42, 60))
			default:
				fmt.Printf("  %-40s  %s\n", name, formatDescription(desc, o.verbose, 110, 42, 70))
			}
		}
	}
	return nil
}
