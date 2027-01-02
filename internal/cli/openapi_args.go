package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"slices"
	"strconv"
	"strings"
)

// Emit nested objects in input order, including those embedded in query and
// form values. Compact JSON with HTML escaping disabled matches the wire API.
func apiEncode(v any) ([]byte, error) {
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	var write func(any) error
	write = func(value any) error {
		switch x := value.(type) {
		case *apiObject:
			b.WriteByte('{')
			for i, k := range x.keys {
				if i > 0 {
					b.WriteByte(',')
				}
				if err := write(k); err != nil {
					return err
				}
				b.WriteByte(':')
				if err := write(x.data[k]); err != nil {
					return err
				}
			}
			b.WriteByte('}')
		case []any:
			b.WriteByte('[')
			for i, item := range x {
				if i > 0 {
					b.WriteByte(',')
				}
				if err := write(item); err != nil {
					return err
				}
			}
			b.WriteByte(']')
		default:
			if err := enc.Encode(x); err != nil {
				return err
			}
			b.Truncate(b.Len() - 1)
		}
		return nil
	}
	err := write(v)
	return b.Bytes(), err
}

func (m *apiObject) MarshalJSON() ([]byte, error) { return apiEncode(m) }

func apiEqual(a, b any) bool {
	switch x := a.(type) {
	case *apiObject:
		y, ok := b.(*apiObject)
		if !ok || len(x.keys) != len(y.keys) {
			return false
		}
		for _, k := range x.keys {
			if v, ok := y.data[k]; !ok || !apiEqual(x.data[k], v) {
				return false
			}
		}
		return true
	case []any:
		y, ok := b.([]any)
		return ok && slices.EqualFunc(x, y, apiEqual)
	case json.Number:
		y, ok := b.(json.Number)
		if !ok {
			return false
		}
		if x == y {
			return true
		}
		if !strings.ContainsAny(string(x), ".eE") && !strings.ContainsAny(string(y), ".eE") {
			return false
		}
		xf, xe := x.Float64()
		yf, ye := y.Float64()
		return xe == nil && ye == nil && xf == yf
	}
	return a == b
}

// apiFloat writes n without an exponent from 1e6 up to 1e16, where Go's
// shortest form would send 12345678 as 1.2345678e+07. Those results keep a ".0"
// so that they still read as non-integers.
func apiFloat(n float64) string {
	if size := math.Abs(n); size < 1e6 || size >= 1e16 {
		return strconv.FormatFloat(n, 'g', -1, 64)
	}
	text := strconv.FormatFloat(n, 'f', -1, 64)
	if !strings.Contains(text, ".") {
		text += ".0"
	}
	return text
}

func apiValue(raw, kind, item string) (any, error) {
	trimmed := strings.TrimSpace(raw)
	switch kind {
	case "array":
		if strings.HasPrefix(trimmed, "[") {
			if v, err := apiJSON([]byte(trimmed)); err == nil {
				return v, nil
			}
		}
		parts := strings.Split(raw, ",")
		out := make([]any, len(parts))
		for i, part := range parts {
			if len(parts) > 1 {
				part = strings.TrimSpace(part)
			}
			switch item {
			case "integer", "number", "boolean":
				v, err := apiValue(part, item, "")
				if err != nil {
					return nil, err
				}
				out[i] = v
			default:
				out[i] = part
			}
		}
		return out, nil
	case "object", "":
		if kind == "object" || strings.HasPrefix(trimmed, "[") || strings.HasPrefix(trimmed, "{") {
			if v, err := apiJSON([]byte(trimmed)); err == nil {
				return v, nil
			}
		}
		return raw, nil
	case "boolean":
		return coerce(raw, kind, item)
	case "boolean|json":
		if raw == "true" || raw == "false" {
			return raw == "true", nil
		}
		return apiValue(raw, "", "")
	}
	if strings.HasPrefix(kind, "integer") || strings.HasPrefix(kind, "number") {
		if strings.HasPrefix(kind, "integer") {
			if n, err := coerce(trimmed, "integer", ""); err == nil {
				return n, nil
			}
			if n, err := strconv.ParseInt(trimmed, 10, 64); err == nil {
				return json.Number(strconv.FormatInt(n, 10)), nil
			}
		}
		if strings.Contains(kind, "number") {
			// Send the digits as typed: a float loses those of a long ID, and a
			// path such as /pets/5.0 is not /pets/5.
			if n, err := coerce(trimmed, "number", ""); err == nil {
				return n, nil
			}
			if n, err := strconv.ParseFloat(trimmed, 64); err == nil {
				text := apiFloat(n)
				if !strings.ContainsAny(text, ".eE") {
					text += ".0"
				}
				if json.Valid([]byte(text)) {
					return json.Number(text), nil
				}
			}
		}
		if strings.HasSuffix(kind, "|json") {
			return apiValue(raw, "", "")
		}
		if strings.HasSuffix(kind, "|bool") {
			if v, err := coerce(raw, "boolean", ""); err == nil {
				return v, nil
			}
		}
		if !strings.HasSuffix(kind, "|str") {
			return nil, fmt.Errorf("expected %s", kind)
		}
	}
	return raw, nil
}

// apiChoice returns what to send for v, and whether it is one of the choices. A
// value that is not a number or a boolean by type is text, which can also spell
// one of the numbers and booleans among the choices. Without a kind to say
// that text is right, the choice itself is sent.
func apiChoice(choices []any, v any, kind string) (any, bool) {
	i := slices.IndexFunc(choices, func(c any) bool { return apiEqual(c, v) })
	if text, ok := v.(string); ok && i < 0 {
		i = slices.IndexFunc(choices, func(c any) bool {
			b, ok := c.(bool)
			return ok && text == strconv.FormatBool(b) || apiEqual(c, json.Number(text))
		})
	}
	if i < 0 || kind != "" {
		return v, i >= 0
	}
	return choices[i], true
}

type apiInput struct {
	flags object
	body  any
	files *apiObject
	raw   bool // Send stdin as the body.
}

func apiReadBody(source, raw string) (any, error) {
	var data []byte
	where := "in --req-json"
	if source == "--stdin" {
		var err error
		data, err = readBounded(os.Stdin)
		if err != nil {
			return nil, err
		}
		where = "on stdin"
	} else {
		data = []byte(raw)
	}
	if len(bytes.TrimSpace(data)) == 0 {
		return nil, fmt.Errorf("%s expects JSON for OpenAPI request body, but the input was empty.", source)
	}
	v, err := apiJSON(data)
	if err != nil {
		return nil, fmt.Errorf("invalid JSON %s for OpenAPI request body: %w", where, err)
	}
	return v, nil
}

func (c apiCommand) parse(args []string) (apiInput, error) {
	in := apiInput{flags: object{}, files: &apiObject{}}
	flags := make(map[string]parameter, len(c.params))
	for _, p := range c.params {
		flags[p.Name] = p
	}
	set := func(p parameter, v any) error {
		if prev, ok := in.flags[p.Name]; ok && !apiEqual(prev, v) {
			return usageError("conflicting values for --%s", p.Name)
		}
		in.flags[p.Name] = v
		return nil
	}
	var source, bodyArg string
	for len(args) > 0 {
		option, raw, has := strings.Cut(args[0], "=")
		args = args[1:]
		name := strings.TrimPrefix(option, "--")
		p, known := flags[name]
		negative := false
		if !known && strings.HasPrefix(name, "no-") {
			p, known = flags[name[3:]]
			known = known && p.kind == "boolean"
			negative = known
		}
		whole := c.hasBody && (option == "--stdin" || option == "--req-json" && !c.rawBody)
		if !strings.HasPrefix(option, "--") || !known && !whole {
			return in, usageError("unrecognized arguments: %s", option)
		}
		// Null is also the one value that a boolean flag takes.
		if p.Nullable && !negative {
			if !has && len(args) > 0 && args[0] == "null" {
				raw, has, args = args[0], true, args[1:]
			}
			if has && raw == "null" {
				if err := set(p, nil); err != nil {
					return in, err
				}
				continue
			}
		}
		if whole && option == "--stdin" || p.kind == "boolean" {
			if has {
				return in, usageError("%s does not accept a value", option)
			}
			raw = strconv.FormatBool(!negative)
		} else if !has {
			if len(args) == 0 || strings.HasPrefix(args[0], "--") {
				return in, usageError("argument %s: expected one argument", option)
			}
			raw = args[0]
			args = args[1:]
		}
		if whole {
			if source != "" && source != option {
				return in, usageError("argument %s: not allowed with argument %s", option, source)
			}
			if source == option && bodyArg != raw {
				return in, usageError("conflicting values for %s", option)
			}
			source, bodyArg = option, raw
			continue
		}
		v, err := apiValue(raw, p.kind, p.item)
		if err != nil {
			return in, usageError("argument %s: %s", option, err)
		}
		if p.itemChoices {
			items, _ := v.([]any)
			for i, item := range items {
				if item != nil {
					if items[i], known = apiChoice(p.Choices, item, p.item); !known && !p.unlisted {
						return in, usageError("argument %s: invalid choice: %v %s", option, item, p.chooseFrom())
					}
				}
			}
		} else if len(p.Choices) > 0 {
			if v, known = apiChoice(p.Choices, v, p.kind); !known && !p.unlisted {
				return in, usageError("argument %s: invalid choice: %s %s", option, raw, p.chooseFrom())
			}
		}
		if err := set(p, v); err != nil {
			return in, err
		}
	}
	for _, p := range c.params {
		if _, given := in.flags[p.Name]; !given && p.Required && p.Location != "body" && p.kind != "boolean" {
			return in, usageError("the following arguments are required: --%s", p.Name)
		}
	}
	if c.method == "GET" {
		return in, nil
	}
	if c.rawBody {
		in.raw = source != ""
	} else if source != "" {
		v, err := apiReadBody(source, bodyArg)
		if err != nil {
			return in, err
		}
		// A top-level JSON null decodes to nil, which otherwise means no body.
		if v == nil && isAPIJSON(c.media) {
			v = json.RawMessage("null")
		}
		in.body = v
	}
	var conflicts []string
	for _, p := range c.params {
		v, given := in.flags[p.Name]
		if !given {
			continue
		}
		switch p.Location {
		case "file":
			if source != "" {
				return in, fmt.Errorf("--%s cannot be combined with %s.", p.Name, source)
			}
			in.files.set(p.key, v)
		case "body":
			if in.body == nil && source == "" {
				in.body = &apiObject{}
			}
			fields, ok := in.body.(*apiObject)
			if !ok {
				return in, fmt.Errorf("--%s can only be merged into a JSON object on %s for OpenAPI request body.", p.Name, source)
			}
			if prev, ok := fields.data[p.key]; ok && !apiEqual(prev, v) {
				given, _ := apiEncode(v)
				original, _ := apiEncode(prev)
				conflicts = append(conflicts, fmt.Sprintf("--%s %s vs %q: %s", p.Name, given, p.key, original))
			}
			fields.set(p.key, v)
		}
	}
	if len(conflicts) > 0 {
		return in, fmt.Errorf("flags conflict with the %s JSON for OpenAPI request body: %s. Pass each value in one place, or make them agree.", source, strings.Join(conflicts, "; "))
	}
	if c.media == apiForm && in.body != nil {
		if _, ok := in.body.(*apiObject); !ok {
			return in, errors.New("this operation takes a form body; pass a JSON object instead.")
		}
	}
	return in, nil
}
