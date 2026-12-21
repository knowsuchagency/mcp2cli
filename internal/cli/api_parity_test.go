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
		got, err := apiBaseURL(options{spec: "http://docs.example.com/spec.json"}, asAPI(doc))
		if err != nil || got != tc.want {
			t.Errorf("%s: got %q, %v; want %q", tc.doc, got, err, tc.want)
		}
	}
}
