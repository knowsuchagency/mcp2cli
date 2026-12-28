package cli

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestToolResultMetadataBoundary(t *testing.T) {
	block := object{"type": "text", "text": "ok", "_meta": "block"}
	payload := object{"_meta": "owned by tool"}
	result := object{"content": []any{block}, "_meta": "result", "structuredContent": payload}
	normalizeToolResult(result)
	if result["meta"] != "result" || block["meta"] != "block" || payload["_meta"] != "owned by tool" {
		t.Fatalf("wrong metadata scope: %#v", result)
	}
	if _, ok := result["_meta"]; ok {
		t.Fatal("duplicate envelope metadata")
	}
}

func TestStreamSkipsUnrelatedEvents(t *testing.T) {
	stream := `: ping
retry: 1000
data:

data: {"jsonrpc":"2.0","id":2,"result":{"ok":false}}

data: {"jsonrpc":"2.0","method":"notifications/message"}

data: {"jsonrpc":"2.0",
data: "id":3,"result":{"ok":true}}

`
	result, err := streamResult(strings.NewReader(stream), 3, &mcpCursor{}, func(data []byte) (*mcpMessage, error) {
		return (&mcpCallbacks{}).receive(t.Context(), data)
	})
	if err != nil || string(result) != `{"ok":true}` {
		t.Fatalf("result %s, error %v", result, err)
	}
}

func TestFlagCollisionsAndTypes(t *testing.T) {
	tool := tool{InputSchema: json.RawMessage(`{
 "properties":{
  "help":{"type":"string"},"argHelp":{"type":"string"},
  "sendEmail":{"type":"boolean"},"user_ids":{"type":"array","items":{"type":"integer"}},
  "amount":{"anyOf":[{"$ref":"#/$defs/count"},{"type":"null"}]}
 },"$defs":{"count":{"type":"integer"}},"required":["amount"]}`)}
	params, err := tool.parameters()
	if err != nil {
		t.Fatal(err)
	}
	values, err := arguments(params, []string{"--no-send-email", "--arg-help-2", "a", "--arg-help", "b", "--user-ids", "3,4", "--amount", "9007199254740993", "--req-json", `{"sendEmail":false}`})
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(values)
	if err != nil {
		t.Fatal(err)
	}
	if string(b) != `{"amount":9007199254740993,"argHelp":"b","help":"a","sendEmail":false,"user_ids":[3,4]}` {
		t.Fatalf("wrong arguments: %s", b)
	}
}

func TestAliasReservesExistingSuffix(t *testing.T) {
	tools := []tool{{Name: "find_data", alias: "find-data"}, {Name: "findData", alias: "find-data"}, {Name: "find_data_2", alias: "find-data-2"}}
	assignAliases(tools)
	if tools[0].alias != "find-data-3" || tools[1].alias != "find-data" || tools[2].alias != "find-data-2" {
		t.Fatalf("unstable aliases: %v", tools)
	}
}

// A call and --schema must agree on which tool a spelling names.
func TestExactWireNameKeepsItsAlias(t *testing.T) {
	want := map[string]string{"get-report": "get-report", "get-report-2": "get-report-2", "GetReport": "get-report-3"}
	for _, names := range [][]string{
		{"GetReport", "get-report", "get-report-2"}, {"GetReport", "get-report-2", "get-report"},
		{"get-report", "GetReport", "get-report-2"}, {"get-report", "get-report-2", "GetReport"},
		{"get-report-2", "GetReport", "get-report"}, {"get-report-2", "get-report", "GetReport"},
	} {
		tools := make([]tool, len(names))
		for i, name := range names {
			tools[i] = tool{Name: name, alias: kebab(name)}
		}
		assignAliases(tools)
		for _, got := range tools {
			if got.alias != want[got.Name] {
				t.Errorf("%v: %s has alias %s, want %s", names, got.Name, got.alias, want[got.Name])
			}
		}
	}
}

func TestNumberEnumComparesByValue(t *testing.T) {
	tool := tool{InputSchema: json.RawMessage(`{"properties":{"ratio":{"type":"number","enum":[0.5,1.0]}}}`)}
	params, err := tool.parameters()
	if err != nil {
		t.Fatal(err)
	}
	for _, in := range []string{"1", "1.0", "0.5"} {
		if _, err := arguments(params, []string{"--ratio", in}); err != nil {
			t.Fatalf("--ratio %s: %v", in, err)
		}
	}
	if _, err := arguments(params, []string{"--ratio", "2"}); err == nil {
		t.Fatal("--ratio 2 should be rejected")
	}
}

func TestMultiTypeParameterIsStringFlag(t *testing.T) {
	tool := tool{InputSchema: json.RawMessage(`{
 "properties":{
  "id":{"type":["integer","string"]},
  "flag":{"type":["boolean","string"]},
  "count":{"type":["integer","null"]}
 }}`)}
	params, err := tool.parameters()
	if err != nil {
		t.Fatal(err)
	}
	values, err := arguments(params, []string{"--id", "abc", "--flag", "maybe", "--count", "3"})
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(values)
	if err != nil {
		t.Fatal(err)
	}
	if string(b) != `{"count":3,"flag":"maybe","id":"abc"}` {
		t.Fatalf("wrong arguments: %s", b)
	}
}

// A mix that admits no string must not turn into one, and number choices in a
// mixed enum stay selectable.
func TestMultiTypeParameterKeepsNumbers(t *testing.T) {
	tool := tool{InputSchema: json.RawMessage(`{"properties":{
		"size":{"type":["integer","number"]},
		"mode":{"type":["integer","string"],"enum":[1,2,"auto"]}
	}}`)}
	params, err := tool.parameters()
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct{ size, mode, want string }{
		{"3", "1", `{"mode":1,"size":3}`},
		{"1.5", "auto", `{"mode":"auto","size":1.5}`},
	} {
		values, err := arguments(params, []string{"--size", c.size, "--mode", c.mode})
		if err != nil {
			t.Fatal(err)
		}
		b, err := json.Marshal(values)
		if err != nil {
			t.Fatal(err)
		}
		if string(b) != c.want {
			t.Fatalf("got %s, want %s", b, c.want)
		}
	}
	if _, err := arguments(params, []string{"--mode", "3"}); err == nil {
		t.Fatal("--mode 3 should be rejected")
	}
}

func TestNullableParametersEmitJSONNull(t *testing.T) {
	tool := tool{InputSchema: json.RawMessage(`{"properties":{
		"x":{"anyOf":[{"type":"string","maxLength":120},{"type":"null"}]},
		"count":{"type":["integer","null"]},
		"label":{"type":"string"},
		"tag":{"nullable":true,"type":"string"},
		"tier":{"anyOf":[{"type":"string","const":"a"},{"type":"string","const":"b"},{"type":"null"}]}
	},"required":["x"]}`)}
	params, err := tool.parameters()
	if err != nil {
		t.Fatal(err)
	}
	values, err := arguments(params, []string{"--x", "null", "--count", "null", "--label", "null", "--tag", "null", "--tier", "null"})
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(values)
	if err != nil {
		t.Fatal(err)
	}
	want := `{"count":null,"label":"null","tag":null,"tier":null,"x":null}`
	if string(b) != want {
		t.Fatalf("got %s, want %s", b, want)
	}
	if _, err := arguments(params, []string{"--x", "@alice", "--tier", "a"}); err != nil {
		t.Fatalf("valid non-null values rejected: %v", err)
	}
	if _, err := arguments(params, []string{"--x", "@alice", "--tier", "c"}); err == nil {
		t.Fatal("--tier c should be rejected")
	}
}

func TestConstAndConstUnionChoices(t *testing.T) {
	tool := tool{InputSchema: json.RawMessage(`{"properties":{
		"games":{"anyOf":[{"type":"number","const":1},{"type":"number","const":2}]},
		"side":{"anyOf":[{"type":"number","const":0},{"type":"number","const":1}]},
		"pool":{"type":"string","const":"bench-public"},
		"untyped":{"const":2}
	}}`)}
	params, err := tool.parameters()
	if err != nil {
		t.Fatal(err)
	}
	if len(params[0].Choices) != 2 || len(params[1].Choices) != 2 || len(params[2].Choices) != 1 || len(params[3].Choices) != 1 {
		t.Fatalf("unexpected choices: %#v", params)
	}
	values, err := arguments(params, []string{"--games", "2", "--side", "0", "--pool", "bench-public", "--untyped", "2"})
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(values)
	if err != nil {
		t.Fatal(err)
	}
	want := `{"games":2,"pool":"bench-public","side":0,"untyped":2}`
	if string(b) != want {
		t.Fatalf("got %s, want %s", b, want)
	}
	for _, bad := range [][]string{
		{"--games", "3"},
		{"--side", "2"},
		{"--pool", "other"},
		{"--untyped", "3"},
	} {
		if _, err := arguments(params, bad); err == nil {
			t.Fatalf("%v should be rejected", bad)
		}
	}
}

func TestSchemaRefsIntoArraysAndEncoded(t *testing.T) {
	tool := tool{InputSchema: json.RawMessage(`{"properties":{
		"limit":{"anyOf":[{"type":"integer"},{"type":"null"}]},
		"offset":{"$ref":"#/properties/limit/anyOf/0"},
		"ids":{"$ref":"#/$defs/List%3Cint%3E"},
		"missing":{"$ref":"#/properties/limit/anyOf/2"},
		"padded":{"$ref":"#/properties/limit/anyOf/00"},
		"broken":{"$ref":"#/$defs/%zz"},
		"percent":{"$ref":"#/$defs/50%"},
		"literal":{"$ref":"#/$defs/a%20b"},
		"slash":{"$ref":"#/$defs/x%2Fy"},
		"tilde":{"$ref":"#/$defs/a%7E1b"},
		"loop":{"anyOf":[{"$ref":"#/properties/loop/anyOf/0"},{"type":"null"}]}
	},"$defs":{"List<int>":{"type":"array","items":{"type":"integer"}},
		"50%":{"type":"integer"},"a%20b":{"type":"integer"},"x%2Fy":{"type":"integer"},"a/b":{"type":"integer"}}}`)}
	params, err := tool.parameters()
	if err != nil {
		t.Fatal(err)
	}
	values, err := arguments(params, []string{"--offset", "5", "--ids", "1,2", "--missing", "5", "--padded", "5", "--broken", "5",
		"--percent", "5", "--literal", "5", "--slash", "5", "--tilde", "5", "--loop", "5"})
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(values)
	if err != nil {
		t.Fatal(err)
	}
	want := `{"broken":"5","ids":[1,2],"literal":5,"loop":"5","missing":"5","offset":5,"padded":"5","percent":5,"slash":5,"tilde":5}`
	if string(b) != want {
		t.Fatalf("got %s, want %s", b, want)
	}
}

func TestNullableAndConstEdges(t *testing.T) {
	tool := tool{InputSchema: json.RawMessage(`{"properties":{
		"cnull":{"anyOf":[{"const":"a"},{"const":null}]},
		"bools":{"anyOf":[{"const":true},{"const":false}]},
		"word":{"anyOf":[{"type":"string","enum":["null","all"]},{"type":"null"}]},
		"wrapped":{"allOf":[{"$ref":"#/$defs/maybe"}]},
		"sibling":{"$ref":"#/$defs/text","nullable":true},
		"loop":{"$ref":"#/$defs/loop"}
	},"$defs":{
		"text":{"type":"string"},
		"maybe":{"anyOf":[{"type":"string"},{"type":"null"}]},
		"loop":{"anyOf":[{"$ref":"#/$defs/loop"},{"$ref":"#/$defs/loop"},{"$ref":"#/$defs/loop"},{"$ref":"#/$defs/loop"},{"$ref":"#/$defs/loop"},{"$ref":"#/$defs/loop"},{"$ref":"#/$defs/loop"},{"$ref":"#/$defs/loop"},{"$ref":"#/$defs/loop"},{"$ref":"#/$defs/loop"}]}
	}}`)}
	params, err := tool.parameters()
	if err != nil {
		t.Fatal(err)
	}
	values, err := arguments(params, []string{"--cnull", "null", "--bools", "true", "--word", "null", "--wrapped", "null", "--sibling", "null", "--loop", "null"})
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(values)
	if err != nil {
		t.Fatal(err)
	}
	want := `{"bools":true,"cnull":null,"loop":"null","sibling":null,"word":"null","wrapped":null}`
	if string(b) != want {
		t.Fatalf("got %s, want %s", b, want)
	}
}
