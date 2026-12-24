package cli

import "testing"

func TestAPIBaseURLFromDocument(t *testing.T) {
	for _, tc := range []struct{ doc, want string }{
		{`{"swagger":"2.0","host":"api.example.com","schemes":["http","https"],"basePath":"/v2"}`, "https://api.example.com/v2"},
		{`{"servers":[{"url":"/api/v1"}]}`, "http://docs.example.com/api/v1"},
		{`{"servers":[{"url":"https://{region}.example.com/{basePath}","variables":{"region":{"default":"eu","enum":["eu","us"]},"basePath":{"default":"v2"}}}]}`, "https://eu.example.com/v2"},
	} {
		doc, err := apiJSON([]byte(tc.doc))
		if err != nil {
			t.Fatal(err)
		}
		got, err := apiBaseURL(options{spec: "http://docs.example.com/spec.json"}, asAPI(doc), nil)
		if err != nil || got != tc.want {
			t.Errorf("%s: got %q, %v; want %q", tc.doc, got, err, tc.want)
		}
	}
}

func TestAPIRelativeServerURL(t *testing.T) {
	for server, want := range map[string]string{
		"v2":                  "https://example.com/docs/v2",
		"./v2":                "https://example.com/docs/v2",
		"../v2":               "https://example.com/v2",
		".":                   "https://example.com/docs/",
		"/v2":                 "https://example.com/v2",
		"/":                   "https://example.com/",
		"//api.example.com/x": "https://api.example.com/x",
		"":                    "https://example.com",
	} {
		root, servers, entry := &apiObject{}, []any{}, &apiObject{}
		entry.set("url", server)
		root.set("servers", append(servers, entry))
		got, err := apiBaseURL(options{spec: "https://user:pass@example.com/docs/openapi.json?v=1"}, root, nil)
		if err != nil || got != want {
			t.Errorf("%q: got %q, %v; want %q", server, got, err, want)
		}
	}
}

func TestAPISwaggerBasePathStaysOnHost(t *testing.T) {
	for path, want := range map[string]string{
		"v2":   "https://example.com/v2",
		"//v2": "https://example.com//v2",
	} {
		root := &apiObject{}
		root.set("swagger", "2.0")
		root.set("basePath", path)
		got, err := apiBaseURL(options{spec: "https://example.com/docs/swagger.json"}, root, nil)
		if err != nil || got != want {
			t.Errorf("%q: got %q, %v; want %q", path, got, err, want)
		}
	}
}
