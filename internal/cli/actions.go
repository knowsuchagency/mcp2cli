package cli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"regexp"
	"strings"
)

func runActions(ctx context.Context, o options, c mcpClient) error {
	// Session resource and prompt requests historically return the full result.
	if o.sessionName != "" && o.complete == "" {
		o.head = math.MaxInt
	}
	var data any
	var err error
	switch {
	case o.complete != "":
		data, err = actionComplete(ctx, c, o.complete)
	case o.listResources:
		data, err = actionList(ctx, c, "resources/list", "resources", "uri")
	case o.listTemplates:
		data, err = actionList(ctx, c, "resources/templates/list", "resourceTemplates", "uriTemplate")
	case o.readResource != "":
		data, err = actionRead(ctx, c, o.readResource)
	case o.listPrompts:
		data, err = actionList(ctx, c, "prompts/list", "prompts", "")
	case o.getPrompt != "":
		data, err = actionPrompt(ctx, c, o.getPrompt, o.promptArgs)
	default:
		return errors.New("no MCP action specified")
	}
	if err != nil {
		return err
	}
	return o.writeResult(data)
}

// Use the same cursor and total-size bounds as tool discovery. Do not print
// partial catalogs when a later page fails or the server repeats a cursor.
func actionList(ctx context.Context, c mcpClient, method, field, uriKey string) ([]any, error) {
	params := object{}
	seen := map[string]bool{}
	rows := []any{}
	total := 0
	for {
		var page map[string]json.RawMessage
		if err := c.rpc(ctx, method, params, &page); err != nil {
			return nil, err
		}
		raw := page[field]
		total += len(raw)
		if total > maxBytes {
			return nil, fmt.Errorf("%s catalog too large", field)
		}
		var entries []struct {
			Name, Description, URI, URITemplate, MimeType string
			Arguments                                     []struct {
				Name        string `json:"name"`
				Description string `json:"description"`
				Required    bool   `json:"required"`
			}
		}
		if err := json.Unmarshal(raw, &entries); err != nil || entries == nil {
			return nil, fmt.Errorf("missing or invalid %s array", field)
		}
		for _, item := range entries {
			if item.Name == "" {
				return nil, fmt.Errorf("invalid %s entry: missing name", field)
			}
			row := object{"name": item.Name, "description": item.Description}
			if uriKey == "" {
				if item.Arguments == nil {
					row["arguments"] = []any{}
				} else {
					row["arguments"] = item.Arguments
				}
			} else {
				uri := item.URI
				if uriKey == "uriTemplate" {
					uri = item.URITemplate
				}
				if uri == "" {
					return nil, fmt.Errorf("invalid %s entry: missing %s", field, uriKey)
				}
				row[uriKey], row["mimeType"] = uri, item.MimeType
			}
			rows = append(rows, row)
		}
		var cursor string
		if next := page["nextCursor"]; next != nil {
			if err := json.Unmarshal(next, &cursor); err != nil {
				return nil, fmt.Errorf("%s: invalid nextCursor", method)
			}
		}
		if cursor == "" {
			return rows, nil
		}
		if seen[cursor] || len(seen) >= 1024 || len(cursor) > 8192 {
			return nil, errors.New("invalid or excessive pagination")
		}
		seen[cursor] = true
		params["cursor"] = cursor
	}
}

func actionRead(ctx context.Context, c mcpClient, uri string) (string, error) {
	var result struct {
		Contents []struct{ Text, Blob *string }
	}
	if err := c.rpc(ctx, "resources/read", object{"uri": uri}, &result); err != nil {
		return "", err
	}
	if result.Contents == nil {
		return "", errors.New("missing contents array")
	}
	parts := make([]string, len(result.Contents))
	for i, content := range result.Contents {
		switch {
		case content.Text != nil:
			parts[i] = *content.Text
		case content.Blob != nil:
			parts[i] = *content.Blob
		default:
			return "", errors.New("resource content missing text or blob")
		}
	}
	return strings.Join(parts, "\n"), nil
}

// promptArguments turns the KEY=VALUE pairs of --prompt-arg into arguments.
func promptArguments(pairs []string) object {
	arguments := object{}
	for _, pair := range pairs {
		k, v, _ := strings.Cut(pair, "=")
		arguments[k] = v
	}
	return arguments
}

func actionPrompt(ctx context.Context, c mcpClient, name string, args []string) (object, error) {
	var result struct {
		Description string
		Messages    []struct {
			Role    string
			Content object
		}
	}
	if err := c.rpc(ctx, "prompts/get", object{"name": name, "arguments": promptArguments(args)}, &result); err != nil {
		return nil, err
	}
	if result.Messages == nil {
		return nil, errors.New("missing messages array")
	}
	messages := make([]object, len(result.Messages))
	for i, msg := range result.Messages {
		if msg.Role == "" || msg.Content == nil {
			return nil, errors.New("prompt message missing role or content")
		}
		text, ok := msg.Content["text"].(string)
		if !ok {
			// Prompts expose even non-text blocks as a single string per message.
			normalizeContent(msg.Content)
			b, err := json.Marshal(msg.Content)
			if err != nil {
				return nil, err
			}
			text = string(b)
		}
		messages[i] = object{"role": msg.Role, "content": text}
	}
	return object{"description": result.Description, "messages": messages}, nil
}

// completionArg finds the ":ARG=" of --complete, where ARG is not part of a URI.
var completionArg = regexp.MustCompile(`:[^:=/?#&{}]+=`)

// completionParams turns the REF:ARG=PREFIX of --complete into request parameters.
func completionParams(spec string) (object, error) {
	part, prefix, ok := strings.Cut(spec, "=")
	if !ok {
		return nil, errors.New("--complete expects REF:ARG=PREFIX (e.g. 'my-prompt:city=San')")
	}
	// The reference can itself contain colons (scheme, port, URI template) and
	// equals signs (the query of a URI template).
	if at := completionArg.FindStringIndex(spec); at != nil {
		part, prefix = spec[:at[1]-1], spec[at[1]:]
	}
	sep := strings.LastIndexByte(part, ':')
	if sep <= 0 || sep == len(part)-1 {
		return nil, fmt.Errorf("--complete could not split '%s' into REF:ARG", part)
	}
	name := part[:sep]
	var ref object
	if strings.Contains(name, "://") || strings.Contains(name, "{") {
		ref = object{"type": "ref/resource", "uri": name}
	} else {
		ref = object{"type": "ref/prompt", "name": name}
	}
	return object{"ref": ref, "argument": object{"name": part[sep+1:], "value": prefix}}, nil
}

func actionComplete(ctx context.Context, c mcpClient, spec string) (object, error) {
	params, err := completionParams(spec)
	if err != nil {
		return nil, err
	}
	var result struct {
		Completion *struct {
			Values  []string
			Total   *int
			HasMore *bool
		}
	}
	if err := c.rpc(ctx, "completion/complete", params, &result); err != nil {
		return nil, err
	}
	completion := result.Completion
	if completion == nil || completion.Values == nil {
		return nil, errors.New("missing completion values array")
	}
	return object{"values": completion.Values, "total": completion.Total, "hasMore": completion.HasMore}, nil
}
