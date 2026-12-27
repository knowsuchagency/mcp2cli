package cli

// MCP 2026-07-28 lets a tool mark arguments, with x-mcp-header, that a Streamable
// HTTP client must also send as Mcp-Param-* headers.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strconv"
	"strings"
)

type paramHeader struct {
	name string
	path []string // Chain of "properties" keys leading to the argument.
}

// paramHeaders returns the annotations of one inputSchema, or an error when the
// spec requires the client to reject the whole tool.
func paramHeaders(schema json.RawMessage) ([]paramHeader, error) {
	var root any
	if json.Unmarshal(schema, &root) != nil {
		return nil, nil
	}
	var found []paramHeader
	seen := map[string]bool{}
	var walk func(node any, path []string, reachable bool) error
	walk = func(node any, path []string, reachable bool) error {
		switch n := node.(type) {
		case []any:
			for _, child := range n {
				if err := walk(child, nil, false); err != nil {
					return err
				}
			}
		case map[string]any:
			if value, ok := n["x-mcp-header"]; ok {
				name, _ := value.(string)
				switch {
				case !reachable || len(path) == 0:
					return errors.New("x-mcp-header is not on a property reachable through \"properties\"")
				case !isHeaderToken(name):
					return errors.New("x-mcp-header is not a valid header name")
				case seen[strings.ToLower(name)]:
					return fmt.Errorf("x-mcp-header %q is used twice", name)
				case !isHeaderType(n["type"]):
					return fmt.Errorf("x-mcp-header %q needs a string, integer or boolean parameter", name)
				}
				seen[strings.ToLower(name)] = true
				found = append(found, paramHeader{name, path})
			}
			for key, child := range n {
				switch key {
				case "default", "const", "enum", "examples", "x-mcp-header": // Data, not schemas.
				case "properties", "patternProperties", "$defs", "definitions", "dependentSchemas":
					named, _ := child.(map[string]any)
					for property, sub := range named {
						var next []string
						ok := reachable && key == "properties"
						if ok {
							next = append(append(next, path...), property)
						}
						if err := walk(sub, next, ok); err != nil {
							return err
						}
					}
				default:
					if err := walk(child, nil, false); err != nil {
						return err
					}
				}
			}
		}
		return nil
	}
	if err := walk(root, nil, true); err != nil {
		return nil, err
	}
	return found, nil
}

func isHeaderToken(s string) bool {
	for _, r := range s {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || strings.ContainsRune("!#$%&'*+-.^_`|~", r)) {
			return false
		}
	}
	return s != ""
}

// A nullable primitive is still a primitive: null arguments send no header.
func isHeaderType(value any) bool {
	types, ok := value.([]any)
	if !ok {
		types = []any{value}
	}
	primitive := 0
	for _, t := range types {
		switch t {
		case "string", "integer", "boolean":
			primitive++
		case "null":
		default:
			return false
		}
	}
	return primitive == 1
}

func (c *mcpConnection) sendsParamHeaders() bool {
	_, ok := c.mcpWire.(*mcpHTTP)
	return ok && c.modern
}

// recordTool remembers the annotations of one tool, or fails if they are invalid.
func (c *mcpConnection) recordTool(t tool) error {
	headers, err := paramHeaders(t.InputSchema)
	if err != nil {
		return err
	}
	if c.params == nil {
		c.params = map[string][]paramHeader{}
	}
	c.params[t.Name] = headers
	return nil
}

// recordParamHeaders remembers the annotations in a tools/list page and drops
// the tools whose annotations are invalid.
func (c *mcpConnection) recordParamHeaders(result json.RawMessage) json.RawMessage {
	var page map[string]json.RawMessage
	var tools []json.RawMessage
	if json.Unmarshal(result, &page) != nil || json.Unmarshal(page["tools"], &tools) != nil || tools == nil {
		return result
	}
	kept := tools[:0:0]
	for _, raw := range tools {
		var t tool
		if json.Unmarshal(raw, &t) == nil {
			if err := c.recordTool(t); err != nil {
				fmt.Fprintln(os.Stderr, "Warning:", termSafe(fmt.Sprintf("ignoring tool %q: %v", t.Name, err)))
				continue
			}
		}
		kept = append(kept, raw)
	}
	if len(kept) == len(tools) {
		return result
	}
	if kept == nil {
		kept = []json.RawMessage{}
	}
	var err error
	if page["tools"], err = json.Marshal(kept); err != nil {
		return result
	}
	filtered, err := json.Marshal(page)
	if err != nil {
		return result
	}
	return filtered
}

// paramValues maps header names to the values of a tools/call request.
func paramValues(headers []paramHeader, arguments any) map[string]string {
	data, err := json.Marshal(arguments)
	if err != nil {
		return nil
	}
	var root any
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if decoder.Decode(&root) != nil {
		return nil
	}
	values := map[string]string{}
	for _, header := range headers {
		value := root
		for _, key := range header.path {
			node, _ := value.(map[string]any)
			value = node[key]
		}
		switch v := value.(type) {
		case string:
			values[header.name] = v
		case bool:
			values[header.name] = strconv.FormatBool(v)
		case json.Number:
			values[header.name] = v.String()
		}
	}
	return values
}

// lockedClient lets a request in progress list tools on its own connection.
type lockedClient struct{ *mcpConnection }

func (c lockedClient) rpc(ctx context.Context, method string, params, out any) error {
	return c.call(ctx, method, params, out)
}
