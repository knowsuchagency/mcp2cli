package cli

import (
	"reflect"
	"strings"
	"testing"
)

func TestGraphQLAliasesPreserveWireFields(t *testing.T) {
	s := graphqlSchema{Query: graphqlName{"Root"}, Mutation: graphqlName{"Write"}, Types: []graphqlType{
		{Name: "Root", Fields: []graphqlField{
			{Name: "__schema"}, {Name: "getUser"}, {Name: "get_user"}, {Name: "GetUser"},
			{Name: "queryGetUser"}, {Name: "query_get_user_2"}, {Name: "user"},
		}},
		{Name: "Write", Fields: []graphqlField{{Name: "user"}, {Name: "get_User"}}},
	}}
	types := s.index()
	commands := s.commands(types)
	want := []string{"get-user", "query-get-user-3", "query-get-user-4", "query-get-user", "query-get-user-2", "query-user", "mutation-user", "mutation-get-user"}
	var names []string
	for _, cmd := range commands {
		names = append(names, cmd.name)
	}
	if !reflect.DeepEqual(names, want) {
		t.Fatalf("names = %v, want %v", names, want)
	}
	if got := commands[7].document(types, nil, "id"); got != "mutation { get_User { id } }" {
		t.Errorf("aliased mutation = %s", got)
	}
}

func TestGraphQLSelectionAndVariables(t *testing.T) {
	var schema graphqlSchema
	err := decode([]byte(`{
		"queryType":{"name":"Query"}, "types":[
			{"name":"Query", "fields":[
				{"name":"lookup", "type":{"kind":"LIST", "ofType":{"kind":"OBJECT","name":"Node"}}, "args":[
					{"name":"nodeIDs", "type":{"kind":"NON_NULL", "ofType":{"kind":"LIST", "ofType":{"kind":"NON_NULL", "ofType":{"kind":"SCALAR","name":"ID"}}}}},
					{"name":"filter", "type":{"kind":"INPUT_OBJECT","name":"Filter"}},
					{"name":"payload", "type":{"kind":"SCALAR","name":"String"}}
				]},
				{"name":"search", "type":{"kind":"UNION","name":"Result"}}
			]},
			{"name":"Node", "fields":[
				{"name":"id", "type":{"kind":"SCALAR","name":"ID"}},
				{"name":"parent", "type":{"kind":"OBJECT","name":"Node"}},
				{"name":"owner", "type":{"kind":"OBJECT","name":"Person"}},
				{"name":"related", "type":{"kind":"OBJECT","name":"Person"}, "args":[{"name":"id","type":{"kind":"NON_NULL"}}]}
			]},
			{"name":"Person", "fields":[
				{"name":"label", "type":{"kind":"SCALAR","name":"String"}, "args":[{"name":"limit", "type":{"kind":"NON_NULL"}, "defaultValue":"200"}]},
				{"name":"status", "type":{"kind":"ENUM","name":"Status"}, "args":[{"name":"id", "type":{"kind":"NON_NULL"}}]}
			]}
		]
	}`), &schema)
	if err != nil {
		t.Fatal(err)
	}
	types := schema.index()
	cmds := schema.commands(types)
	vars, err := arguments(cmds[0].parameters(types), []string{"--payload", `[1, 2]`, "--node-ids", "1,2"})
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(vars, object{"nodeIDs": []any{"1", "2"}, "payload": "[1, 2]"}) {
		t.Fatalf("variables = %#v", vars)
	}
	want := "query($nodeIDs: [ID!]!, $payload: String) { lookup(nodeIDs: $nodeIDs, payload: $payload) { id owner { label } } }"
	if got := cmds[0].document(types, vars, ""); got != want {
		t.Errorf("document = %s, want %s", got, want)
	}
	if got := cmds[1].document(types, nil, ""); got != "query { search { __typename } }" {
		t.Errorf("union = %s", got)
	}
}

func TestGraphQLIntrospectionReachesNestedLists(t *testing.T) {
	// A server returns only as many ofType levels as the TypeRef fragment selects.
	_, fragment, _ := strings.Cut(graphqlIntrospection, "fragment TypeRef")
	depth := strings.Count(fragment, "ofType")
	// [[T!]!]! as a server would return it for the introspection query.
	matrix := func(ref graphqlRef) graphqlRef {
		for _, kind := range []string{"NON_NULL", "LIST", "NON_NULL", "LIST", "NON_NULL"} {
			inner := ref
			ref = graphqlRef{Kind: kind, OfType: &inner}
		}
		level := &ref
		for range depth {
			if level.OfType == nil {
				return ref
			}
			level = level.OfType
		}
		level.OfType = nil
		return ref
	}
	float := graphqlRef{Kind: "SCALAR", Name: "Float"}
	shape := graphqlRef{Kind: "OBJECT", Name: "Shape"}
	s := graphqlSchema{Query: graphqlName{"Query"}, Types: []graphqlType{
		{Name: "Query", Fields: []graphqlField{
			{Name: "area", Type: float, Args: []graphqlArg{{Name: "polygon", Type: matrix(float)}}},
			{Name: "shape", Type: shape},
			{Name: "grid", Type: matrix(shape)},
		}},
		{Name: "Shape", Fields: []graphqlField{{Name: "name", Type: graphqlRef{Kind: "SCALAR", Name: "String"}}, {Name: "coords", Type: matrix(float)}}},
	}}
	types := s.index()
	cmds := s.commands(types)
	vars, err := arguments(cmds[0].parameters(types), []string{"--polygon", "[[0, 0], [2, 0], [2, 2]]"})
	if err != nil {
		t.Fatal(err)
	}
	if got, want := cmds[0].document(types, vars, ""), "query($polygon: [[Float!]!]!) { area(polygon: $polygon)  }"; got != want {
		t.Errorf("document = %s, want %s", got, want)
	}
	if got, want := cmds[1].document(types, nil, ""), "query { shape { name coords } }"; got != want {
		t.Errorf("selection = %s, want %s", got, want)
	}
	if got, want := cmds[2].document(types, nil, ""), "query { grid { name coords } }"; got != want {
		t.Errorf("list selection = %s, want %s", got, want)
	}
}

func TestGraphQLFieldErrors(t *testing.T) {
	result := object{"data": object{"user": nil}}
	if got, err := graphqlResult(result, "user"); got != nil || err != nil {
		t.Fatalf("null field = %v, %v", got, err)
	}
	result["errors"] = []any{object{"message": "not found"}, object{"message": "unavailable"}}
	if _, err := graphqlResult(result, "user"); err == nil || err.Error() != "GraphQL error: not found; unavailable" {
		t.Fatalf("error = %v", err)
	}
	result["data"] = object{"user": object{"id": "1", "address": nil}}
	if got, err := graphqlResult(result, "user"); err != nil || !reflect.DeepEqual(got, result) {
		t.Fatalf("partial data = %v, %v", got, err)
	}
}

func TestGraphQLRequiredArguments(t *testing.T) {
	var field graphqlField
	err := decode([]byte(`{"name":"search", "args":[
		{"name":"id", "type":{"kind":"NON_NULL", "ofType":{"kind":"SCALAR","name":"ID"}}},
		{"name":"tags", "type":{"kind":"NON_NULL", "ofType":{"kind":"LIST", "ofType":{"kind":"SCALAR","name":"String"}}}},
		{"name":"labels", "type":{"kind":"LIST", "ofType":{"kind":"NON_NULL", "ofType":{"kind":"SCALAR","name":"String"}}}},
		{"name":"first", "type":{"kind":"NON_NULL", "ofType":{"kind":"SCALAR","name":"Int"}}, "defaultValue":"10"},
		{"name":"after", "type":{"kind":"SCALAR","name":"String"}}
	]}`), &field)
	if err != nil {
		t.Fatal(err)
	}
	var required []string
	for _, p := range (graphqlCommand{field: &field}).parameters(nil) {
		if p.Required {
			required = append(required, p.Name)
		}
	}
	if want := []string{"id", "tags"}; !reflect.DeepEqual(required, want) {
		t.Fatalf("required = %v, want %v", required, want)
	}
}
