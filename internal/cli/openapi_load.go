package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"

	"go.yaml.in/yaml/v3"
)

// Declaration order determines command aliases, parameter order and wire
// serialization (including object-valued flags), so don't range over Go maps.
type apiObject struct {
	keys []string
	data object
}

func (m *apiObject) set(k string, v any) {
	if m.data == nil {
		m.data = object{}
	}
	if _, exists := m.data[k]; !exists {
		m.keys = append(m.keys, k)
	}
	m.data[k] = v
}

func asAPI(v any) *apiObject {
	if m, ok := v.(*apiObject); ok {
		return m
	}
	return &apiObject{}
}
func (m *apiObject) child(k string) *apiObject { return asAPI(m.data[k]) }
func (m *apiObject) text(k string) string      { s, _ := m.data[k].(string); return s }
func (m *apiObject) array(k string) []any      { a, _ := m.data[k].([]any); return a }

// JSON numbers must not be rounded through float64, and quoted strings such
// as dates and YAML-reserved words must remain strings.
func apiJSON(raw []byte) (any, error) {
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	v, err := apiJSONValue(d, 0)
	if err != nil {
		return nil, err
	}
	if _, err = d.Token(); err != io.EOF {
		return nil, errors.New("invalid trailing JSON")
	}
	return v, nil
}

func apiJSONValue(d *json.Decoder, depth int) (any, error) {
	if depth > 10000 {
		return nil, errors.New("excessive JSON nesting")
	}
	token, err := d.Token()
	if err != nil {
		return nil, err
	}
	switch token {
	case json.Delim('{'):
		m := &apiObject{}
		for d.More() {
			k, err := d.Token()
			if err != nil {
				return nil, err
			}
			key, ok := k.(string)
			if !ok {
				return nil, errors.New("expected JSON key")
			}
			v, err := apiJSONValue(d, depth+1)
			if err != nil {
				return nil, err
			}
			m.set(key, v)
		}
		_, err = d.Token()
		return m, err
	case json.Delim('['):
		a := []any{}
		for d.More() {
			v, err := apiJSONValue(d, depth+1)
			if err != nil {
				return nil, err
			}
			a = append(a, v)
		}
		_, err = d.Token()
		return a, err
	}
	return token, nil
}

// Bound YAML alias expansion as well as input size. Resolve merge keys first
// so explicit fields can override their defaults, regardless of position.
func apiYAML(n *yaml.Node, budget *int, depth int) (any, error) {
	*budget--
	if *budget < 0 || depth > 512 {
		return nil, errors.New("excessive YAML nesting or alias expansion")
	}
	switch n.Kind {
	case yaml.DocumentNode:
		return apiYAML(n.Content[0], budget, depth+1)
	case yaml.AliasNode:
		return apiYAML(n.Alias, budget, depth+1)
	case yaml.MappingNode:
		m := &apiObject{}
		for i := 0; i < len(n.Content); i += 2 {
			if n.Content[i].ShortTag() != "!!merge" {
				continue
			}
			v, err := apiYAML(n.Content[i+1], budget, depth+1)
			if err != nil {
				return nil, err
			}
			list, ok := v.([]any)
			if !ok {
				list = []any{v}
			}
			for _, part := range list {
				other := asAPI(part)
				for _, k := range other.keys {
					if _, exists := m.data[k]; !exists {
						m.set(k, other.data[k])
					}
				}
			}
		}
		for i := 0; i < len(n.Content); i += 2 {
			k := n.Content[i]
			if k.ShortTag() == "!!merge" {
				continue
			}
			v, err := apiYAML(n.Content[i+1], budget, depth+1)
			if err != nil {
				return nil, err
			}
			m.set(k.Value, v)
		}
		return m, nil
	case yaml.SequenceNode:
		list := make([]any, len(n.Content))
		for i, item := range n.Content {
			v, err := apiYAML(item, budget, depth+1)
			if err != nil {
				return nil, err
			}
			list[i] = v
		}
		return list, nil
	case yaml.ScalarNode:
		switch n.ShortTag() {
		case "!!null":
			return nil, nil
		case "!!bool", "!!int", "!!float":
			var v any
			if err := n.Decode(&v); err != nil {
				return nil, err
			}
			if _, ok := v.(bool); ok {
				return v, nil
			}
			text := fmt.Sprint(v)
			if f, ok := v.(float64); ok {
				text = apiFloat(f)
			}
			if !json.Valid([]byte(text)) {
				return nil, fmt.Errorf("invalid YAML number %q", n.Value)
			}
			return json.Number(text), nil
		}
		return n.Value, nil
	}
	return nil, errors.New("invalid YAML document")
}

func parseAPISpec(raw []byte, source string) (*apiObject, error) {
	raw = bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf})
	if !utf8.Valid(raw) {
		return nil, fmt.Errorf("spec file '%s' is not valid UTF-8. Re-save it as UTF-8 and try again.", source)
	}
	v, err := apiJSON(raw)
	if err != nil {
		var doc yaml.Node
		if err = yaml.Unmarshal(raw, &doc); err != nil {
			return nil, err
		}
		budget := len(raw)*4 + 1024
		v, err = apiYAML(&doc, &budget, 0)
		if err != nil {
			return nil, err
		}
	}
	root := asAPI(v)
	if _, ok := root.data["paths"]; !ok {
		return nil, errors.New("spec must contain 'paths'")
	}
	return root, nil
}

func isRemoteSpec(source string) bool {
	return strings.HasPrefix(source, "https://") || strings.HasPrefix(source, "http://")
}

func loadAPISpec(o options) (*apiObject, error) {
	remote := isRemoteSpec(o.spec)
	var r io.ReadCloser
	if remote {
		var cached json.RawMessage
		if !o.refresh && o.loadCache("spec", &cached) {
			if root, err := parseAPISpec(cached, o.spec); err == nil {
				return root, nil
			}
		}
		req, err := http.NewRequest(http.MethodGet, o.spec, nil)
		if err != nil {
			return nil, err
		}
		if err = o.setHeaders(req); err != nil {
			return nil, err
		}
		resp, err := o.httpClient().Do(req)
		if err != nil {
			return nil, err
		}
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			resp.Body.Close()
			return nil, errors.New(withRedirect("loading spec: HTTP "+resp.Status, resp))
		}
		r = resp.Body
	} else {
		f, err := os.Open(o.spec)
		if err != nil {
			return nil, err
		}
		r = f
	}
	defer r.Close()
	raw, err := readBounded(r)
	if err != nil {
		return nil, err
	}
	root, err := parseAPISpec(raw, o.spec)
	if err != nil {
		return nil, err
	}
	// Keep the source, not the potentially much larger expanded reference graph.
	if remote {
		if json.Valid(raw) {
			o.saveCache("spec", json.RawMessage(raw))
		} else {
			o.saveCache("spec", root)
		}
	}
	return root, nil
}

// apiPointer follows a percent-encoded JSON pointer through an OpenAPI spec or a
// tool schema.
func apiPointer(root any, fragment string) (any, bool) {
	decoded, err := url.PathUnescape(fragment)
	if err != nil {
		return nil, false
	}
	v := root
	for _, token := range strings.Split(decoded, "/") {
		k := strings.ReplaceAll(strings.ReplaceAll(token, "~1", "/"), "~0", "~")
		switch current := v.(type) {
		case *apiObject:
			var found bool
			v, found = current.data[k]
			if !found {
				return nil, false
			}
		case object:
			var found bool
			v, found = current[k]
			if !found {
				return nil, false
			}
		case []any:
			i, err := strconv.Atoi(k)
			if err != nil || i < 0 || i >= len(current) || strconv.Itoa(i) != k {
				return nil, false
			}
			v = current[i]
		default:
			return nil, false
		}
	}
	return v, true
}

// apiBeside returns v, the target of ref, with what stands beside the $ref. A
// schema has to match both, so it keeps the fields of both. Any other reference
// can only have a description. The target is shared, so it stays as it is.
func apiBeside(v any, ref *apiObject, schema bool) any {
	target, ok := v.(*apiObject)
	if !ok {
		return v
	}
	out := &apiObject{}
	for _, k := range target.keys {
		out.set(k, target.data[k])
	}
	for _, k := range ref.keys {
		switch {
		case k == "description":
			if desc := ref.text(k); desc != "" {
				out.set(k, desc)
			}
		case k == "$ref" || !schema:
		case k == "properties":
			props := &apiObject{}
			for _, from := range []*apiObject{target.child(k), ref.child(k)} {
				for _, name := range from.keys {
					props.set(name, from.data[name])
				}
			}
			out.set(k, props)
		case k == "required" || k == "allOf":
			out.set(k, slices.Concat(target.array(k), ref.array(k)))
		default:
			out.set(k, ref.data[k])
		}
	}
	return out
}

// Resolve the operation graph once. Share targets instead of cloning each
// subtree; leave back-edges and external references unresolved.
func resolveAPIRefs(root *apiObject) {
	// Before OpenAPI 3.1, anything beside a $ref is ignored.
	version := fmt.Sprint(root.data["openapi"])
	siblings := strings.HasPrefix(version, "3.") && !strings.HasPrefix(version, "3.0")
	warned := map[string]bool{}
	active := map[*apiObject]bool{}
	activeArrays := map[*any]bool{}
	done := map[*apiObject]any{}
	var walk func(v any, operation, schema bool) any
	walk = func(v any, operation, schema bool) any {
		switch n := v.(type) {
		case *apiObject:
			if result, ok := done[n]; ok {
				return result
			}
			if active[n] {
				return n
			}
			active[n] = true
			defer delete(active, n)
			if ref, ok := n.data["$ref"].(string); ok {
				if !strings.HasPrefix(ref, "#/") {
					return n
				}
				target, ok := apiPointer(root, ref[2:])
				if !ok {
					if !warned[ref] {
						fmt.Fprintf(os.Stderr, "Warning: unresolvable $ref '%s' in spec; leaving it unresolved.\n", termSafe(ref))
						warned[ref] = true
					}
					return n
				}
				if obj, ok := target.(*apiObject); ok && active[obj] {
					return n
				}
				if a, ok := target.([]any); ok && len(a) > 0 && activeArrays[&a[0]] {
					return n
				}
				v = walk(target, operation, schema)
				if siblings && len(n.keys) > 1 {
					for _, key := range n.keys {
						n.data[key] = walk(n.data[key], false, schema)
					}
					v = apiBeside(v, n, schema)
				}
			} else {
				for _, key := range n.keys {
					if operation && (key == "responses" || key == "callbacks") {
						continue
					}
					n.data[key] = walk(n.data[key], false, schema || key == "schema")
				}
			}
			done[n] = v
		case []any:
			if len(n) > 0 {
				activeArrays[&n[0]] = true
				for i, item := range n {
					n[i] = walk(item, false, schema)
				}
				delete(activeArrays, &n[0])
			}
		}
		return v
	}
	paths := root.child("paths")
	for _, path := range paths.keys {
		item := paths.child(path)
		if item.text("$ref") != "" {
			paths.data[path] = walk(item, false, false)
			continue
		}
		for _, k := range item.keys {
			switch k {
			case "get", "post", "put", "delete", "patch", "head", "options", "trace":
				item.data[k] = walk(item.data[k], true, false)
			default:
				item.data[k] = walk(item.data[k], false, false)
			}
		}
	}
}
