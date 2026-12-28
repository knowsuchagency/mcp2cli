package cli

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

func TestCompletionSpecs(t *testing.T) {
	for _, tc := range []struct{ spec, typ, ref, arg, prefix string }{
		{"db://rows?table={table}:table=us", "ref/resource", "db://rows?table={table}", "table", "us"},
		{"https://host:8080/find?q={q}&max=5:q=a:b=c", "ref/resource", "https://host:8080/find?q={q}&max=5", "q", "a:b=c"},
		{"db://rows?table={table}:table=", "ref/resource", "db://rows?table={table}", "table", ""},
		{"greeting:name=a=b:c=d", "ref/prompt", "greeting", "name", "a=b:c=d"},
		{"docs/greeting:first/name=x", "ref/prompt", "docs/greeting", "first/name", "x"},
	} {
		key := "name"
		if tc.typ == "ref/resource" {
			key = "uri"
		}
		want := object{
			"ref":      object{"type": tc.typ, key: tc.ref},
			"argument": object{"name": tc.arg, "value": tc.prefix},
		}
		client := actionRPC{respond: func(_ string, params object) string {
			if !reflect.DeepEqual(params, want) {
				t.Errorf("%s: sent %v, want %v", tc.spec, params, want)
			}
			return `{"completion":{"values":[]}}`
		}}
		if _, err := actionComplete(context.Background(), client, tc.spec); err != nil {
			t.Errorf("%s: %v", tc.spec, err)
		}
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
