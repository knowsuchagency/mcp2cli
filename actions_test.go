package main

import (
	"context"
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

type actionRPC struct {
	mcpClient
	respond func(string, object) string
}

func (a actionRPC) rpc(_ context.Context, method string, params, out any) error {
	return json.Unmarshal([]byte(a.respond(method, params.(object))), out)
}

func TestResourceCompletionPreservesDelimiters(t *testing.T) {
	client := actionRPC{respond: func(method string, params object) string {
		want := object{
			"ref":      object{"type": "ref/resource", "uri": "https://host:8080/{id}"},
			"argument": object{"name": "id", "value": "abc:123=4"},
		}
		if method != "completion/complete" || !reflect.DeepEqual(params, want) {
			t.Fatalf("unexpected %s parameters: %v", method, params)
		}
		return `{"completion":{"values":[],"hasMore":false}}`
	}}
	result, err := actionComplete(context.Background(), client, "https://host:8080/{id}:id=abc:123=4")
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(result)
	if err != nil || string(data) != `{"hasMore":false,"total":null,"values":[]}` {
		t.Fatalf("result %s, error %v", data, err)
	}
}

func TestInvalidCompletionSpec(t *testing.T) {
	for _, spec := range []string{"prompt:arg", "prompt=", ":arg=x", "prompt:=x"} {
		if _, err := actionComplete(context.Background(), nil, spec); err == nil || !strings.Contains(err.Error(), "--complete") {
			t.Errorf("%s: %v", spec, err)
		}
	}
}

func TestActionListRejectsCursorCycle(t *testing.T) {
	pages := 0
	client := actionRPC{respond: func(_ string, params object) string {
		pages++
		if pages > 3 {
			t.Fatal("followed a repeated cursor")
		}
		if params["cursor"] == "a" {
			return `{"prompts":[],"nextCursor":"b"}`
		}
		return `{"prompts":[{"name":"sample"}],"nextCursor":"a"}`
	}}
	rows, err := actionList(context.Background(), client, "prompts/list", "prompts", "")
	if err == nil || !strings.Contains(err.Error(), "pagination") || rows != nil {
		t.Fatalf("partial rows %v, error %v", rows, err)
	}
}

func TestReadMixedResource(t *testing.T) {
	client := actionRPC{respond: func(_ string, _ object) string {
		return `{"contents":[{"text":"first"},{"text":""},{"blob":"AAECAw=="}]}`
	}}
	text, err := actionRead(context.Background(), client, "file:///doc")
	if err != nil || text != "first\n\nAAECAw==" {
		t.Fatalf("result %q, error %v", text, err)
	}
}
