package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"reflect"
	"slices"
	"sort"
	"strconv"
	"strings"
)

type tool struct {
	Name        string
	Description string
	InputSchema json.RawMessage
	alias       string
	raw         json.RawMessage
}

// Cache the complete definition so --schema preserves vendor extensions and _meta.
func (t tool) MarshalJSON() ([]byte, error) { return t.raw, nil }

func (t *tool) UnmarshalJSON(raw []byte) error {
	type definition tool
	if json.Unmarshal(raw, (*definition)(t)) != nil || t.Name == "" {
		return errors.New("invalid tool definition")
	}
	t.raw = bytes.Clone(raw)
	t.alias = kebab(t.Name)
	return nil
}

func allocateParamNames(params []parameter, reserved ...string) {
	natural := map[string]bool{}
	used := map[string]bool{}
	for _, name := range reserved {
		used[name] = true
	}
	for _, p := range params {
		natural[p.Name] = true
	}
	for i, p := range params {
		name := p.Name
		if used[name] {
			stem := "arg-" + name
			name = stem
			for n := 2; used[name] || natural[name]; n++ {
				name = stem + "-" + strconv.Itoa(n)
			}
		}
		used[name] = true
		params[i].Name = name
	}
}

type parameter struct {
	Name            string `json:"name"`
	Type            string `json:"type"`
	Required        bool   `json:"required"`
	Description     string `json:"description"`
	Location        string `json:"location"`
	Choices         []any  `json:"choices,omitempty"`
	Nullable        bool   `json:"nullable,omitempty"` // the value "null" sends JSON null
	key, kind, item string
	itemChoices     bool // Choices are those of a list's items
	unlisted        bool // a value that is not among Choices is sent as well
}

// allowUnlisted turns the choices into suggestions, for --no-strict-choices. A
// listed value is still sent as the choice it stands for.
func allowUnlisted(params []parameter) {
	for i := range params {
		params[i].unlisted = true
	}
}

// chooseFrom lists the choices for an error message, so that the next try needs
// no look at the help. Some APIs have flags with hundreds of them.
func (p parameter) chooseFrom() string {
	var names []string
	for _, choice := range p.Choices {
		if choice != nil {
			names = append(names, fmt.Sprint(choice))
		}
	}
	if len(names) > 20 {
		return fmt.Sprintf("(--help lists the %d choices)", len(names))
	}
	return "(choose from " + strings.Join(names, ", ") + ")"
}

func kebab(s string) string {
	var b strings.Builder
	for i, r := range s {
		if r == '_' {
			r = '-'
		}
		if i > 0 && r >= 'A' && r <= 'Z' {
			prev := s[i-1]
			if prev >= 'a' && prev <= 'z' || prev >= '0' && prev <= '9' {
				b.WriteByte('-')
			}
		}
		b.WriteRune(r)
	}
	return strings.ToLower(b.String())
}

// Natural aliases win over generated suffixes, independent of page order.
func assignAliases(tools []tool) {
	groups := make(map[string][]int, len(tools))
	for i, t := range tools {
		groups[t.alias] = append(groups[t.alias], i)
	}
	for name, ids := range groups {
		if len(ids) < 2 {
			continue
		}
		// A tool whose wire name is the alias keeps it, so that --schema and a
		// call of that spelling reach the same tool.
		sort.SliceStable(ids, func(i, j int) bool {
			a, b := tools[ids[i]].Name, tools[ids[j]].Name
			if (a == name) != (b == name) {
				return a == name
			}
			return a < b
		})
		n := 2
		for _, idx := range ids[1:] {
			for {
				alias := name + "-" + strconv.Itoa(n)
				n++
				if groups[alias] == nil {
					tools[idx].alias = alias
					break
				}
			}
		}
	}
}

// selectCommand keeps only the command with the given alias or else, like an MCP
// tool, the one with that original name. It looks at every command, so that a filter
// never makes a name mean another command.
func selectCommand[T any](commands []T, name string, names func(T) (alias, original string)) ([]T, error) {
	var found []T
	for i, c := range commands {
		alias, original := names(c)
		if alias == name {
			return commands[i : i+1], nil
		}
		// An OpenAPI operation can lack an ID.
		if original == name && name != "" {
			found = append(found, c)
		}
	}
	// A query and a mutation can have the same name.
	if len(found) > 1 {
		return nil, usageError("ambiguous name: %q; use --list", name)
	}
	return found, nil
}

type object = map[string]any

func decode(data []byte, out any) error {
	if !json.Valid(data) {
		return errors.New("invalid JSON")
	}
	d := json.NewDecoder(bytes.NewReader(data))
	d.UseNumber()
	return d.Decode(out)
}

// lookupRef follows a local "#/..." reference, or returns nil. A reference that
// does not resolve when percent-decoded is retried as written, because some
// servers leave a literal "%" in definition names.
func lookupRef(root object, ref string) object {
	target, ok := apiPointer(root, ref[2:])
	if !ok {
		target, _ = apiPointer(root, strings.ReplaceAll(ref[2:], "%", "%25"))
	}
	found, _ := target.(object)
	return found
}

// Only resolve the parts of JSON Schema used for CLI conversion. Never fetch
// external references, and stop traversing recursive definitions.
func resolveSchema(root, s object) object {
	for range 16 {
		ref, _ := s["$ref"].(string)
		if strings.HasPrefix(ref, "#/") {
			target := lookupRef(root, ref)
			if target == nil {
				return s
			}
			s = target
			continue
		}
		var branch object
		for _, key := range []string{"anyOf", "oneOf", "allOf"} {
			alternatives, _ := s[key].([]any)
			if len(alternatives) == 0 {
				continue
			}
			for _, v := range alternatives {
				a, _ := v.(object)
				if a["type"] != "null" {
					if branch != nil {
						return s
					}
					branch = a
				}
			}
			break
		}
		if branch == nil || s["type"] != nil {
			return s
		}
		s = branch
	}
	return s
}

func kindOf(s object) string {
	if k, ok := s["type"].(string); ok {
		return k
	}
	if types, ok := s["type"].([]any); ok {
		var concrete []string
		for _, v := range types {
			if k, ok := v.(string); ok && k != "null" {
				concrete = append(concrete, k)
			}
		}
		if len(concrete) == 1 {
			return concrete[0]
		}
		// Without a string among them, text would not satisfy the schema.
		if !slices.Contains(concrete, "string") {
			numeric := ""
			switch {
			case slices.Contains(concrete, "number"):
				numeric = "number"
			case slices.Contains(concrete, "integer"):
				numeric = "integer"
			}
			switch {
			case numeric == "" && slices.Contains(concrete, "boolean"):
				return "boolean|json"
			case numeric == "":
			case slices.Contains(concrete, "array") || slices.Contains(concrete, "object"):
				return numeric + "|json"
			case slices.Contains(concrete, "boolean"):
				return numeric + "|bool"
			default:
				return numeric
			}
		}
	}
	if choices, ok := s["enum"].([]any); ok && len(choices) > 0 {
		k := "integer"
		for _, v := range choices {
			n, ok := v.(json.Number)
			if !ok {
				return ""
			}
			if strings.ContainsAny(n.String(), ".eE") {
				k = "number"
			}
		}
		return k
	}
	for _, key := range []string{"anyOf", "oneOf"} {
		branches, _ := s[key].([]any)
		var numeric, other string
		boolean, text := false, false
		for _, v := range branches {
			b, _ := v.(object)
			switch b["type"] {
			case "integer":
				if numeric == "" {
					numeric = "integer"
				}
			case "number":
				numeric = "number"
			case "null":
			case "string":
				text = true
				if other != "|json" {
					other = "|str"
				}
			case "boolean":
				boolean = true
				if other == "" {
					other = "|bool"
				}
			default:
				// An array, an object or a reference, whose values are JSON.
				other = "|json"
				// Without either, nothing says that the branch takes no string.
				text = text || b["type"] == nil && b["$ref"] == nil
			}
		}
		if numeric != "" {
			return numeric + other
		}
		if boolean && !text && other == "|json" {
			return "boolean|json"
		}
	}
	if c, ok := s["const"]; ok {
		if n, ok := c.(json.Number); ok {
			if strings.ContainsAny(n.String(), ".eE") {
				return "number"
			}
			return "integer"
		}
		if _, ok := c.(bool); ok {
			return "boolean"
		}
		if _, ok := c.(string); ok {
			return "string"
		}
	}
	return ""
}

// isNullable reports whether s admits JSON null. It reads the source schema
// because resolveSchema drops null branches. Each reference is followed once, so
// recursive definitions end.
func isNullable(root, s object, seen map[string]bool) bool {
	if s["nullable"] == true || s["type"] == "null" {
		return true
	}
	if c, ok := s["const"]; ok && c == nil {
		return true
	}
	types, _ := s["type"].([]any)
	enum, _ := s["enum"].([]any)
	if slices.Contains(types, any("null")) || slices.Contains(enum, nil) {
		return true
	}
	if ref, _ := s["$ref"].(string); strings.HasPrefix(ref, "#/") {
		if seen[ref] {
			return false
		}
		seen[ref] = true
		return isNullable(root, lookupRef(root, ref), seen)
	}
	branches, _ := s["anyOf"].([]any)
	oneOf, _ := s["oneOf"].([]any)
	branches = slices.Concat(branches, oneOf)
	// A lone allOf member is a wrapper; several would all have to admit null.
	if all, _ := s["allOf"].([]any); len(all) == 1 {
		branches = append(branches, all[0])
	}
	return slices.ContainsFunc(branches, func(v any) bool {
		b, _ := v.(object)
		return isNullable(root, b, seen)
	})
}

func choicesOf(root, s object) []any {
	if enum, ok := s["enum"].([]any); ok {
		return enum
	}
	if c, ok := s["const"]; ok {
		return []any{c}
	}
	for _, key := range []string{"anyOf", "oneOf"} {
		branches, _ := s[key].([]any)
		if len(branches) == 0 {
			continue
		}
		var choices []any
		allConst := true
		for _, v := range branches {
			b, ok := v.(object)
			if !ok {
				allConst = false
				break
			}
			b = resolveSchema(root, b)
			if b["type"] == "null" {
				continue
			}
			if c, ok := b["const"]; ok {
				choices = append(choices, c)
				continue
			}
			if enum, ok := b["enum"].([]any); ok && len(enum) == 1 {
				choices = append(choices, enum[0])
				continue
			}
			allConst = false
			break
		}
		if allConst && len(choices) > 0 {
			return choices
		}
	}
	return nil
}

func (t tool) parameters() ([]parameter, error) {
	params := []parameter{}
	if len(t.InputSchema) == 0 {
		return params, nil
	}
	var root object
	if err := decode(t.InputSchema, &root); err != nil {
		return nil, errors.New("invalid input schema")
	}
	schema := resolveSchema(root, root)
	props, _ := schema["properties"].(object)
	if len(props) == 0 {
		return params, nil
	}
	required := map[string]bool{}
	req, _ := schema["required"].([]any)
	for _, v := range req {
		if name, ok := v.(string); ok {
			required[name] = true
		}
	}
	for _, key := range propertyOrder(t.InputSchema, props) {
		name := kebab(key)
		source, _ := props[key].(object)
		s := resolveSchema(root, source)
		item, _ := s["items"].(object)
		p := parameter{Name: name, key: key, kind: kindOf(s), item: kindOf(resolveSchema(root, item)), Location: "tool_input", Required: required[key], Type: "str"}
		p.Choices = choicesOf(root, s)
		if p.kind == "array" && p.Choices == nil {
			p.Choices = choicesOf(root, resolveSchema(root, item))
			p.itemChoices = p.Choices != nil
		}
		// A choice spelled "null" keeps the word for the string.
		p.Nullable = isNullable(root, source, map[string]bool{}) && !slices.Contains(p.Choices, any("null"))
		p.Description, _ = source["description"].(string)
		if p.Description == "" {
			p.Description, _ = s["description"].(string)
		}
		if p.Description == "" {
			p.Description = key
		}
		switch p.kind {
		case "integer", "integer|str", "integer|bool", "integer|json":
			p.Type = "int" + strings.TrimPrefix(p.kind, "integer")
		case "number", "number|str", "number|bool", "number|json":
			p.Type = "float" + strings.TrimPrefix(p.kind, "number")
		case "boolean":
			p.Type = "boolean"
		case "boolean|json":
			p.Type = "bool|json"
		case "array", "object":
			p.Description += " (JSON " + p.kind + ")"
		}
		params = append(params, p)
	}
	allocateParamNames(params, "help", "stdin", "req-json")
	return params, nil
}

// Keep the server's parameter order in help, metadata and collision handling.
func propertyOrder(raw json.RawMessage, props object) []string {
	names := make([]string, 0, len(props))
	var schema struct{ Properties json.RawMessage }
	if json.Unmarshal(raw, &schema) == nil && len(schema.Properties) > 0 {
		d := json.NewDecoder(bytes.NewReader(schema.Properties))
		d.Token()
		for d.More() {
			k, _ := d.Token()
			var skip json.RawMessage
			if d.Decode(&skip) != nil {
				break
			}
			if key, ok := k.(string); ok {
				names = append(names, key)
			}
		}
		if len(names) == len(props) {
			return names
		}
	}
	names = names[:0]
	for key := range props {
		names = append(names, key)
	}
	sort.Strings(names)
	return names
}

func coerce(value, kind, item string) (any, error) {
	switch kind {
	case "integer", "number", "integer|str", "number|str", "integer|bool", "number|bool", "integer|json", "number|json":
		var n json.Number
		if !strings.HasPrefix(value, "\"") && decode([]byte(value), &n) == nil && n != "" && (!strings.HasPrefix(kind, "integer") || !strings.ContainsAny(n.String(), ".eE")) {
			return n, nil
		}
		if strings.HasSuffix(kind, "|str") {
			return value, nil
		}
		if strings.HasSuffix(kind, "|json") {
			return coerce(value, "", "")
		}
		if strings.HasSuffix(kind, "|bool") {
			if v, err := coerce(value, "boolean", ""); err == nil {
				return v, nil
			}
		}
		return nil, fmt.Errorf("expected %s", kind)
	case "boolean":
		switch strings.ToLower(value) {
		case "true", "1", "yes":
			return true, nil
		case "false", "0", "no":
			return false, nil
		}
		return nil, errors.New("expected boolean")
	case "boolean|json":
		switch value {
		case "true":
			return true, nil
		case "false":
			return false, nil
		}
		return coerce(value, "", "")
	case "object":
		var obj object
		if decode([]byte(value), &obj) != nil || obj == nil {
			return nil, errors.New("expected JSON object")
		}
		return obj, nil
	case "array":
		var arr []any
		if decode([]byte(value), &arr) == nil && arr != nil {
			return arr, nil
		}
		if strings.HasPrefix(strings.TrimSpace(value), "[") {
			return nil, errors.New("invalid JSON array")
		}
		arr = nil
		for _, part := range strings.Split(value, ",") {
			v, err := coerce(strings.TrimSpace(part), item, "")
			if err != nil {
				return nil, err
			}
			arr = append(arr, v)
		}
		return arr, nil
	case "":
		trimmed := strings.TrimSpace(value)
		if strings.HasPrefix(trimmed, "[") || strings.HasPrefix(trimmed, "{") {
			var v any
			if decode([]byte(trimmed), &v) == nil {
				return v, nil
			}
		}
	}
	return value, nil
}

// choose returns the choice that a value of the given kind stands for, and
// whether there is one. Without choices, any value does.
func choose(choices []any, value any, kind string) (any, bool) {
	if len(choices) == 0 {
		return value, true
	}
	for _, c := range choices {
		_, number := c.(json.Number)
		if number && apiEqual(c, value) || reflect.DeepEqual(c, value) {
			return value, true
		}
	}
	// Mixed or untyped choices leave the flag a string: match numbers and booleans as typed.
	if kind == "" {
		for _, c := range choices {
			switch c.(type) {
			case json.Number, bool:
				if value == fmt.Sprint(c) {
					return c, true
				}
			}
		}
	}
	return value, false
}

func arguments(params []parameter, args []string) (object, error) {
	flags := make(map[string]parameter, len(params))
	for _, p := range params {
		flags[p.Name] = p
	}
	values := object{}
	var source string
	for len(args) > 0 {
		option, inline, has := strings.Cut(args[0], "=")
		args = args[1:]
		if !strings.HasPrefix(option, "--") {
			return nil, errors.New("expected --parameter flag")
		}
		name := option[2:]
		p, ok := flags[name]
		negative := false
		if !ok && strings.HasPrefix(name, "no-") {
			p, ok = flags[name[3:]]
			ok = ok && p.kind == "boolean"
			negative = ok
		}
		if !ok && name != "req-json" && name != "stdin" {
			return nil, fmt.Errorf("unknown parameter %s", option)
		}
		if name == "stdin" || negative {
			if has {
				return nil, fmt.Errorf("%s does not accept a value", option)
			}
		} else if p.kind == "boolean" && !has && (len(args) == 0 || strings.HasPrefix(args[0], "--")) {
			inline = "true"
		} else if !has {
			if len(args) == 0 || strings.HasPrefix(args[0], "--") {
				return nil, fmt.Errorf("%s requires a value", option)
			}
			inline = args[0]
			args = args[1:]
		}
		if name == "req-json" || name == "stdin" {
			if source != "" {
				return nil, usageError("%s not allowed with %s", option, source)
			}
			source = option
			data := []byte(inline)
			if name == "stdin" {
				var err error
				data, err = readBounded(os.Stdin)
				if err != nil {
					return nil, err
				}
			}
			var body object
			if !json.Valid(data) {
				return nil, fmt.Errorf("invalid JSON in %s", option)
			}
			if decode(data, &body) != nil || body == nil {
				return nil, fmt.Errorf("%s expects a JSON object", option)
			}
			for key, v := range body {
				if prev, ok := values[key]; ok && !reflect.DeepEqual(prev, v) {
					flag := kebab(key)
					for _, p := range params {
						if p.key == key {
							flag = p.Name
							break
						}
					}
					return nil, fmt.Errorf("--%s conflicts with the %s JSON", flag, source)
				}
				values[key] = v
			}
			continue
		}
		if negative {
			inline = "false"
		}
		var value any
		if p.Nullable && inline == "null" {
			value = nil
		} else {
			var err error
			value, err = coerce(inline, p.kind, p.item)
			if err != nil {
				return nil, fmt.Errorf("%s: %w", option, err)
			}
			if p.itemChoices {
				items, _ := value.([]any)
				for i, item := range items {
					if item != nil {
						if items[i], ok = choose(p.Choices, item, p.item); !ok && !p.unlisted {
							return nil, fmt.Errorf("invalid choice for %s: %v %s", option, item, p.chooseFrom())
						}
					}
				}
			} else if value, ok = choose(p.Choices, value, p.kind); !ok && !p.unlisted {
				return nil, fmt.Errorf("invalid choice for %s: %s %s", option, inline, p.chooseFrom())
			}
		}
		if prev, ok := values[p.key]; ok && !reflect.DeepEqual(prev, value) {
			if source != "" {
				return nil, fmt.Errorf("--%s conflicts with the %s JSON", p.Name, source)
			}
			return nil, fmt.Errorf("conflicting values for --%s", p.Name)
		}
		values[p.key] = value
	}
	for _, p := range params {
		if _, ok := values[p.key]; p.Required && !ok {
			return nil, fmt.Errorf("missing required --%s", p.Name)
		}
	}
	return values, nil
}
