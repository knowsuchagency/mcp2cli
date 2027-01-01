package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"
)

// TypeRef follows ofType as deep as graphql-js's introspection query, so
// wrapped types such as [[Float!]!]! still reach their named type.
const graphqlIntrospection = `query IntrospectionQuery {
  __schema {
    queryType { name }
    mutationType { name }
    types {
      name
      fields(includeDeprecated: false) {
        name description
        args { name description type { ...TypeRef } defaultValue }
        type { ...TypeRef }
      }
      enumValues(includeDeprecated: false) { name }
      possibleTypes { name }
    }
  }
}
fragment TypeRef on __Type {
  kind name ofType {
    kind name ofType {
      kind name ofType {
        kind name ofType {
          kind name ofType {
            kind name ofType {
              kind name ofType {
                kind name ofType {
                  kind name ofType { kind name }
                }
              }
            }
          }
        }
      }
    }
  }
}`

type graphqlName struct {
	Name string `json:"name"`
}

type graphqlSchema struct {
	Query    graphqlName   `json:"queryType"`
	Mutation graphqlName   `json:"mutationType"`
	Types    []graphqlType `json:"types"`
}

type graphqlType struct {
	Name       string         `json:"name"`
	Fields     []graphqlField `json:"fields,omitempty"`
	EnumValues []graphqlName  `json:"enumValues,omitempty"`
	Possible   []graphqlName  `json:"possibleTypes,omitempty"`
}

type graphqlField struct {
	Name        string       `json:"name"`
	Description string       `json:"description,omitempty"`
	Args        []graphqlArg `json:"args,omitempty"`
	Type        graphqlRef   `json:"type"`
}

type graphqlArg struct {
	Name        string     `json:"name"`
	Description string     `json:"description,omitempty"`
	Default     *string    `json:"defaultValue,omitempty"`
	Type        graphqlRef `json:"type"`
}

type graphqlRef struct {
	Name   string      `json:"name,omitempty"`
	Kind   string      `json:"kind"`
	OfType *graphqlRef `json:"ofType,omitempty"`
}

func (t *graphqlRef) named() *graphqlRef {
	for t.OfType != nil && (t.Kind == "NON_NULL" || t.Kind == "LIST") {
		t = t.OfType
	}
	return t
}

func (t *graphqlRef) notation() string {
	if t == nil {
		return "String"
	}
	switch t.Kind {
	case "NON_NULL":
		return t.OfType.notation() + "!"
	case "LIST":
		return "[" + t.OfType.notation() + "]"
	}
	return t.Name
}

type graphqlTypes map[string]*graphqlType

type graphqlCommand struct {
	name, operation string
	field           *graphqlField
}

func (s *graphqlSchema) index() graphqlTypes {
	types := make(graphqlTypes, len(s.Types))
	for i := range s.Types {
		t := &s.Types[i]
		if t.Name != "" {
			types[t.Name] = t
		}
	}
	return types
}

func (s *graphqlSchema) commands(types graphqlTypes) []graphqlCommand {
	var commands []graphqlCommand
	counts := map[string]int{}
	for _, root := range []struct{ operation, name string }{{"query", s.Query.Name}, {"mutation", s.Mutation.Name}} {
		t := types[root.name]
		if t == nil {
			continue
		}
		for i := range t.Fields {
			field := &t.Fields[i]
			if strings.HasPrefix(field.Name, "__") {
				continue
			}
			counts[field.Name]++
			commands = append(commands, graphqlCommand{kebab(field.Name), root.operation, field})
		}
	}
	// Exact wire-name overlaps are prefixed on both sides. Reserve every
	// resulting natural name before resolving kebab-case collisions.
	reserved := make(map[string]bool, len(commands))
	for i := range commands {
		c := &commands[i]
		if counts[c.field.Name] > 1 {
			c.name = c.operation + "-" + c.name
		}
		reserved[c.name] = true
	}
	used := make(map[string]bool, len(commands))
	for i := range commands {
		c := &commands[i]
		if used[c.name] {
			stem := c.operation + "-" + c.name
			c.name = stem
			for n := 2; reserved[c.name] || used[c.name]; n++ {
				c.name = stem + "-" + strconv.Itoa(n)
			}
		}
		used[c.name] = true
	}
	return commands
}

func (c graphqlCommand) description() string {
	if c.field.Description != "" {
		return c.field.Description
	}
	return c.operation + " " + c.field.Name
}

func (c graphqlCommand) parameters(types graphqlTypes) []parameter {
	params := make([]parameter, len(c.field.Args))
	for i, arg := range c.field.Args {
		p := parameter{Name: kebab(arg.Name), key: arg.Name, Type: "str", Location: "graphql_arg", Description: arg.Description}
		if p.Description == "" {
			p.Description = arg.Name
		}
		t := &arg.Type
		// The items of a list can be non-null while the list itself is optional.
		p.Required = t.Kind == "NON_NULL" && arg.Default == nil
		lists := 0
		for t.OfType != nil {
			if t.Kind == "LIST" {
				lists++
			}
			t = t.OfType
		}
		switch t.Name {
		case "Int":
			p.kind, p.Type = "integer", "int"
		case "Float":
			p.kind, p.Type = "number", "float"
		case "Boolean":
			p.kind, p.Type = "boolean", "boolean"
		case "String", "ID":
			p.kind = "string"
		}
		if enum := types[t.Name]; enum != nil && t.Kind == "ENUM" && lists < 2 {
			for _, value := range enum.EnumValues {
				p.Choices = append(p.Choices, value.Name)
			}
		}
		switch {
		case lists > 0:
			p.itemChoices = p.Choices != nil
			p.item = p.kind
			if p.item == "" {
				p.item = "string"
			}
			p.kind, p.Type = "array", "str"
			p.Description += " (JSON array)"
		case t.Kind == "INPUT_OBJECT":
			p.kind, p.Type = "object", "str"
			p.Description += " (JSON object)"
		case t.Kind == "ENUM":
			p.kind, p.Type = "string", "str"
		}
		// An argument left out and one set to null differ, as in a mutation that
		// clears a field.
		p.Nullable = arg.Type.Kind != "NON_NULL"
		params[i] = p
	}
	allocateParamNames(params, "help", "stdin", "req-json")
	return params
}

// onlyEdges reports whether a type is a connection that lists its items in edges,
// and not in the nodes shortcut that many servers have as well.
func (types graphqlTypes) onlyEdges(name string) bool {
	has := func(field string) bool {
		return slices.ContainsFunc(types[name].Fields, func(f graphqlField) bool { return f.Name == field })
	}
	return has("edges") && !has("nodes")
}

// Only select fields that can be resolved without supplying further arguments.
// The default depth is two: root scalars plus scalars of non-recursive children.
// A Relay connection has its items a level deeper, in edges { node }.
func (types graphqlTypes) selection(t *graphqlRef, parents ...string) string {
	def := types[t.Name]
	if def == nil || slices.Contains(parents, t.Name) {
		return ""
	}
	if t.Kind == "UNION" {
		return types.unionSelection(def)
	}
	edge := len(parents) == 1 && types.onlyEdges(parents[0])
	var fields []string
	for i := range def.Fields {
		f := &def.Fields[i]
		if f.needsArgs() {
			continue
		}
		child := f.Type.named()
		node := edge && f.Name == "node"
		switch {
		case child.Kind == "SCALAR" || child.Kind == "ENUM":
			fields = append(fields, f.Name)
		case node || (child.Kind == "OBJECT" || child.Kind == "INTERFACE" || child.Kind == "UNION") && len(parents) == 0:
			nested := types.selection(child, append(parents, t.Name)...)
			if nested == "" && node {
				nested = "{ __typename }"
			}
			if nested != "" {
				fields = append(fields, f.Name+" "+nested)
			}
		}
	}
	if len(fields) == 0 {
		return ""
	}
	return "{ " + strings.Join(fields, " ") + " }"
}

func (f *graphqlField) needsArgs() bool {
	return slices.ContainsFunc(f.Args, func(a graphqlArg) bool {
		return a.Type.Kind == "NON_NULL" && a.Default == nil
	})
}

// A union has no fields of its own. Like those of an interface, the scalars that
// all its members have can be selected, if they have the same type in each.
func (types graphqlTypes) unionSelection(def *graphqlType) string {
	count := map[string]int{}
	var fields []string
	for _, member := range def.Possible {
		t := types[member.Name]
		if t == nil {
			return ""
		}
		for i := range t.Fields {
			f := &t.Fields[i]
			if kind := f.Type.named().Kind; kind != "SCALAR" && kind != "ENUM" || f.needsArgs() {
				continue
			}
			key := f.Name + ": " + f.Type.notation()
			count[key]++
			if count[key] == len(def.Possible) {
				fields = append(fields, f.Name)
			}
		}
	}
	if len(fields) == 0 {
		return ""
	}
	selection := "{ __typename"
	for _, member := range def.Possible {
		selection += " ... on " + member.Name + " { " + strings.Join(fields, " ") + " }"
	}
	return selection + " }"
}

// graphqlComplete reports whether fields closes every brace that it opens, and no
// other. Braces in strings and comments don't count.
func graphqlComplete(fields string) bool {
	depth := 0
	for i := 0; i < len(fields); i++ {
		switch fields[i] {
		case '{':
			depth++
		case '}':
			if depth--; depth < 0 {
				return false
			}
		case '#':
			end := strings.IndexAny(fields[i:], "\r\n")
			if end < 0 {
				return false // It would hide the braces that follow.
			}
			i += end
		case '"':
			quote := `"`
			if strings.HasPrefix(fields[i:], `"""`) {
				quote = `"""`
			}
			for i += len(quote); !strings.HasPrefix(fields[i:], quote); i++ {
				if i == len(fields) || len(quote) == 1 && (fields[i] == '\n' || fields[i] == '\r') {
					return false
				}
				if len(quote) == 1 && fields[i] == '\\' && i+1 < len(fields) {
					i++
				} else if strings.HasPrefix(fields[i:], `\"""`) {
					i += 3
				}
			}
			i += len(quote) - 1
		}
	}
	return depth == 0
}

func (c graphqlCommand) document(types graphqlTypes, variables object, fields string) string {
	var declarations, bindings []string
	for _, arg := range c.field.Args {
		if _, ok := variables[arg.Name]; ok {
			declarations = append(declarations, "$"+arg.Name+": "+arg.Type.notation())
			bindings = append(bindings, arg.Name+": $"+arg.Name)
		}
	}
	op, field := c.operation, c.field.Name
	if len(declarations) != 0 {
		op += "(" + strings.Join(declarations, ", ") + ")"
		field += "(" + strings.Join(bindings, ", ") + ")"
	}
	selection := ""
	if fields != "" {
		selection = "{ " + fields + " }"
	} else {
		t := c.field.Type.named()
		switch t.Kind {
		case "OBJECT", "INTERFACE", "UNION":
			selection = types.selection(t)
			if selection == "" {
				selection = "{ __typename }"
			}
		}
	}
	return op + " { " + field + " " + selection + " }"
}

func (o options) graphqlRequest(ctx context.Context, payload object) (*http.Request, error) {
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, o.graphql, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	if err := o.setHeaders(req); err != nil {
		return nil, err
	}
	return req, nil
}

func (o options) graphqlPost(client *http.Client, payload object, timeout time.Duration, out any) error {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	req, err := o.graphqlRequest(ctx, payload)
	if err != nil {
		return err
	}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return o.httpResult(resp)
	}
	defer resp.Body.Close()
	data, err := readBounded(resp.Body)
	if err != nil {
		return err
	}
	return decode(data, out)
}

func graphqlMessages(errs []any) string {
	messages := make([]string, len(errs))
	for i, entry := range errs {
		e, _ := entry.(object)
		messages[i], _ = e["message"].(string)
	}
	return strings.Join(messages, "; ")
}

func (o options) graphqlSchema(client *http.Client) (*graphqlSchema, error) {
	var cached graphqlSchema
	if o.loadCache("graphql", &cached) {
		return &cached, nil
	}
	var response struct {
		Data struct {
			Schema *graphqlSchema `json:"__schema"`
		} `json:"data"`
		Errors []any `json:"errors"`
	}
	if err := o.graphqlPost(client, object{"query": graphqlIntrospection}, 30*time.Second, &response); err != nil {
		return nil, err
	}
	s := response.Data.Schema
	if s == nil && len(response.Errors) > 0 {
		return nil, fmt.Errorf("GraphQL introspection failed: %s", graphqlMessages(response.Errors))
	}
	if s == nil || s.Types == nil && s.Query.Name == "" && s.Mutation.Name == "" {
		return nil, errors.New("introspection returned no schema")
	}
	o.saveCache("graphql", s)
	return s, nil
}

func graphqlResult(result object, field string) (any, error) {
	data, _ := result["data"].(object)
	value, found := data[field]
	if errs, _ := result["errors"].([]any); len(errs) > 0 {
		if value == nil {
			return nil, fmt.Errorf("GraphQL error: %s", graphqlMessages(errs))
		}
		// Partial data is useful, but preserve the errors and extensions too.
		return result, nil
	}
	if found {
		return value, nil
	}
	if data == nil {
		return object{}, nil
	}
	return data, nil
}

func runGraphQL(o options, args []string) error {
	client := o.httpClient()
	s, err := o.graphqlSchema(client)
	if err != nil {
		return err
	}
	types := s.index()
	commands := s.commands(types)
	list := len(args) == 0 || o.list || o.search != ""
	if !list {
		commands, err = selectCommand(commands, args[0], func(c graphqlCommand) (string, string) { return c.name, c.field.Name })
		if err != nil {
			return err
		}
	}
	rows := []object{}
	for _, c := range commands {
		// A filter for delete-* also covers mutation-delete-user.
		if !o.allowed(c.name, "", kebab(c.field.Name)) {
			continue
		}
		if list {
			rows = append(rows, object{"name": c.name, "description": c.description(), "parameters": c.parameters(types), "operationType": c.operation, "_usage": c.field.Name})
			continue
		}
		// Text that closes the command's own braces could add one that is filtered out.
		if o.filtered() && !graphqlComplete(o.fields) {
			return usageError("argument --fields: braces and quotes must be balanced")
		}
		params := c.parameters(types)
		flags := args[1:]
		if slices.Contains(flags, "--help") || slices.Contains(flags, "-h") {
			o.help(tool{Name: c.field.Name, alias: c.name, Description: c.description()}, params, jsonBodyHelp(len(params) > 0))
			return nil
		}
		if len(params) == 0 && len(flags) > 0 {
			return usageError("unrecognized arguments: %s", strings.Join(flags, " "))
		}
		// Requiredness is metadata; GraphQL validates omitted variables and
		// applies server-side defaults, including for non-null arguments.
		for i := range params {
			params[i].Required = false
		}
		if o.noStrictChoices {
			allowUnlisted(params)
		}
		variables, err := arguments(params, flags)
		if err != nil {
			return err
		}
		if len(variables) == 0 {
			variables = nil
		}
		payload := object{"query": c.document(types, variables, o.fields), "variables": variables}
		if o.dryRun {
			req, err := o.graphqlRequest(context.Background(), payload)
			if err != nil {
				return err
			}
			return o.showRequest(req)
		}
		var result object
		if err := o.graphqlPost(client, payload, 60*time.Second, &result); err != nil {
			return err
		}
		value, err := graphqlResult(result, c.field.Name)
		if err != nil {
			return err
		}
		if err := o.writeResult(value); err != nil {
			return err
		}
		o.record(c.field.Name)
		return nil
	}
	if !list {
		return usageError("invalid choice: %q; use --list", args[0])
	}
	intro := len(args) == 0 && !o.list && o.search == "" && !o.compact && !o.json
	if intro {
		fmt.Println("Available operations:")
	}
	if err := o.listRows(rows); err != nil {
		return err
	}
	if intro {
		fmt.Println("\nUse --list for the same output, or provide a subcommand.")
	}
	return nil
}
