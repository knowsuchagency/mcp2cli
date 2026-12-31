package cli

import (
	"bytes"
	"fmt"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestAPIInheritedReferenceAndCollisions(t *testing.T) {
	spec, err := parseAPISpec([]byte(`
paths:
  /z:
    parameters:
      - {$ref: '#/shared%2Fmy%20params/a%7E1b/0'}
      - {name: limit, in: query, schema: {type: string}}
    post:
      operationId: getThing
      parameters:
        - {name: limit, in: query, schema: {type: integer}}
  /a:
    post: {operationId: get_thing}
  /b:
    post: {operationId: getThingPost}
shared:
  my params:
    a/b:
      - {name: id, in: query, schema: {type: integer}}
`), "inline")
	if err != nil {
		t.Fatal(err)
	}
	resolveAPIRefs(spec)
	ops := apiOperations(spec)
	var names []string
	for _, op := range ops {
		names = append(names, op.name)
	}
	if !slices.Equal(names, []string{"get-thing", "get-thing-post-2", "get-thing-post"}) {
		t.Fatal(names)
	}
	c := ops[0].command(spec)
	if len(c.params) != 2 || c.params[0].Name != "id" || c.params[0].Type != "int" || c.params[1].Name != "limit" || c.params[1].Type != "int" {
		t.Fatal(c.params)
	}
}

func TestAPIPointerIndexes(t *testing.T) {
	raw, err := apiJSON([]byte(`{"x":["first","second"],"~1":"literal","-1":"key"}`))
	if err != nil {
		t.Fatal(err)
	}
	for token, want := range map[string]string{"x/0": "first", "x/1": "second", "~01": "literal", "-1": "key"} {
		if v, ok := apiPointer(asAPI(raw), token); !ok || v != want {
			t.Errorf("%s resolved to %v", token, v)
		}
	}
	for _, index := range []string{"-1", "+1", "01", " 1", "2", "١", strings.Repeat("9", 6000)} {
		if _, ok := apiPointer(asAPI(raw), "x/"+index); ok {
			t.Errorf("accepted invalid index %q", index)
		}
	}
}

func TestAPIPathStyleDelimiters(t *testing.T) {
	for _, tc := range []struct {
		raw, style string
		explode    bool
		want       string
	}{
		{`{"z=1":"c;d","x/y":"z?q"}`, "matrix", true, ";z%3D1=c%3Bd;x%2Fy=z%3Fq"},
		{`["a,b",null,"{second}",".."]`, "label", true, ".a%2Cb.%7Bsecond%7D.%2E%2E"},
		{`["/"]`, "matrix", false, ";id=%2F"},
		{`[]`, "label", false, ""},
		{`[null]`, "matrix", true, ""},
		{`""`, "matrix", true, ";id"},
		{`{"R":100,"G":200,"B":150}`, "simple", false, "R,100,G,200,B,150"},
	} {
		v, err := apiJSON([]byte(tc.raw))
		if err != nil {
			t.Fatal(err)
		}
		if got := apiSimple("id", v, apiStyle{tc.style, tc.explode}, true); got != tc.want {
			t.Errorf("%s %s: %q, want %q", tc.style, tc.raw, got, tc.want)
		}
	}
}

func TestAPIRequestFieldCollisions(t *testing.T) {
	spec, err := parseAPISpec([]byte(`{"paths":{"/thing/{id}":{"post":{
  "parameters":[{"name":"id","in":"path","required":true,"schema":{"type":"integer"}}],
  "requestBody":{"content":{"application/json":{"schema":{"properties":{
    "id":{"type":"string"},"stdin":{"type":"boolean"},"argId":{"type":"integer"}
  }}}}}
 }}}}`), "inline")
	if err != nil {
		t.Fatal(err)
	}
	c := apiOperations(spec)[0].command(spec)
	args := []string{"--id", "42", "--arg-id-2", "abc", "--no-arg-stdin", "--req-json", `{"argId":2}`}
	input, err := c.parse(args)
	if err != nil {
		t.Fatal(err)
	}
	data, err := apiEncode(input.body)
	if err != nil {
		t.Fatal(err)
	}
	if string(data) != `{"argId":2,"id":"abc","stdin":false}` {
		t.Fatalf("transport field leaked into body: %s", data)
	}
	if _, err := c.parse(append(args, "--arg-id", "1")); err == nil || !strings.Contains(err.Error(), "conflict") {
		t.Errorf("expected JSON conflict, got %v", err)
	}
}

func TestAPIMultipartFileArray(t *testing.T) {
	spec, err := parseAPISpec([]byte(`{"paths":{"/x":{"post":{"requestBody":{"content":{"multipart/form-data":{"schema":{"properties":{
  "files":{"type":"array","items":{"type":"string","format":"binary"}},
  "more":{"anyOf":[{"type":"array","items":{"type":"string","format":"binary"}},{"type":"null"}]},
  "tags":{"type":"array","items":{"type":"string"}}
 }}}}}}}}}`), "inline")
	if err != nil {
		t.Fatal(err)
	}
	c := apiOperations(spec)[0].command(spec)
	dir := t.TempDir()
	a, b := filepath.Join(dir, "a.txt"), filepath.Join(dir, "b.txt")
	for _, path := range []string{a, b} {
		if err := os.WriteFile(path, []byte(filepath.Base(path)), 0600); err != nil {
			t.Fatal(err)
		}
	}
	input, err := c.parse([]string{"--files", a + "," + b, "--more", b, "--tags", "x,y"})
	if err != nil {
		t.Fatal(err)
	}
	req := &http.Request{}
	var uploads []apiUpload
	media, err := apiMultipartRequest(req, input, nil, &uploads)
	for _, upload := range uploads {
		t.Cleanup(func() { upload.file.Close() })
	}
	if err != nil {
		t.Fatal(err)
	}
	_, params, err := mime.ParseMediaType(media)
	if err != nil {
		t.Fatal(err)
	}
	form, err := multipart.NewReader(req.Body, params["boundary"]).ReadForm(1024)
	if err != nil {
		t.Fatal(err)
	}
	names := map[string][]string{}
	for field, files := range form.File {
		for _, file := range files {
			f, err := file.Open()
			if err != nil {
				t.Fatal(err)
			}
			data, err := io.ReadAll(f)
			f.Close()
			if err != nil || string(data) != file.Filename {
				t.Errorf("%s contains %q, %v", file.Filename, data, err)
			}
			names[field] = append(names[field], file.Filename)
		}
	}
	if !slices.Equal(names["files"], []string{"a.txt", "b.txt"}) || !slices.Equal(names["more"], []string{"b.txt"}) {
		t.Errorf("uploaded %v", names)
	}
	if len(form.Value) != 1 || !slices.Equal(form.Value["tags"], []string{"x", "y"}) {
		t.Errorf("fields %v", form.Value)
	}
}

func TestAPIBooleanArrayItems(t *testing.T) {
	v, err := apiValue("true, no,1,FALSE", "array", "boolean")
	if err != nil {
		t.Fatal(err)
	}
	if items, _ := v.([]any); !slices.Equal(items, []any{true, false, true, false}) {
		t.Errorf("parsed %v", v)
	}
	if v, err := apiValue("true,ture", "array", "boolean"); err == nil {
		t.Errorf("accepted an invalid boolean: %v", v)
	}
}

func TestAPIFormBodyDelimiters(t *testing.T) {
	for name, raw := range map[string]string{
		"swagger": `{"swagger":"2.0","paths":{"/x":{"post":{"parameters":[
  {"name":"csv","in":"formData","type":"array","items":{"type":"string"}},
  {"name":"ssv","in":"formData","type":"array","collectionFormat":"ssv","items":{"type":"string"}},
  {"name":"pipes","in":"formData","type":"array","collectionFormat":"pipes","items":{"type":"string"}},
  {"name":"multi","in":"formData","type":"array","collectionFormat":"multi","items":{"type":"string"}}
 ]}}}}`,
		"openapi": `{"openapi":"3.0.3","paths":{"/x":{"post":{"requestBody":{"content":{"application/x-www-form-urlencoded":{
  "schema":{"properties":{"csv":{"type":"array"},"ssv":{"type":"array"},"pipes":{"type":"array"},"multi":{"type":"array"}}},
  "encoding":{"csv":{"explode":false},"ssv":{"style":"spaceDelimited"},"pipes":{"style":"pipeDelimited"}}
 }}}}}}}`,
	} {
		spec, err := parseAPISpec([]byte(raw), "inline")
		if err != nil {
			t.Fatal(err)
		}
		c := apiOperations(spec)[0].command(spec)
		input, err := c.parse([]string{"--csv", "a,b", "--ssv", "a,b", "--pipes", "a,b", "--multi", "a,b"})
		if err != nil {
			t.Fatal(err)
		}
		if got, want := c.formBody(asAPI(input.body)), "csv=a%2Cb&ssv=a+b&pipes=a%7Cb&multi=a&multi=b"; got != want {
			t.Errorf("%s: %s, want %s", name, got, want)
		}
	}
}

func TestAPIMultipartReplay(t *testing.T) {
	body, err := apiJSON([]byte(`{"caption":"a\r\nb","tags":["one",""]}`))
	if err != nil {
		t.Fatal(err)
	}
	for _, withFile := range []bool{false, true} {
		input := apiInput{body: body, files: &apiObject{}}
		if withFile {
			path := filepath.Join(t.TempDir(), "image.png")
			if err := os.WriteFile(path, []byte{0, 1, 2}, 0600); err != nil {
				t.Fatal(err)
			}
			input.files.set("image", path)
		}
		req := &http.Request{}
		var uploads []apiUpload
		media, err := apiMultipartRequest(req, input, nil, &uploads)
		for _, upload := range uploads {
			t.Cleanup(func() { upload.file.Close() })
		}
		if err != nil {
			t.Fatal(err)
		}
		data, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		if int64(len(data)) != req.ContentLength {
			t.Fatalf("length mismatch: %d / %d", len(data), req.ContentLength)
		}
		replay, err := req.GetBody()
		if err != nil {
			t.Fatal(err)
		}
		second, err := io.ReadAll(replay)
		if err != nil || !bytes.Equal(data, second) {
			t.Fatal("multipart body changed on retry", err)
		}
		_, params, err := mime.ParseMediaType(media)
		if err != nil {
			t.Fatal(err)
		}
		form, err := multipart.NewReader(bytes.NewReader(data), params["boundary"]).ReadForm(1024)
		if err != nil {
			t.Fatal(err)
		}
		if !slices.Equal(form.Value["tags"], []string{"one", ""}) || !slices.Equal(form.Value["caption"], []string{"a\r\nb"}) {
			t.Fatal(form.Value)
		}
		if withFile {
			if len(form.File["image"]) != 1 {
				t.Fatal(form.File)
			}
			file := form.File["image"][0]
			if file.Filename != "image.png" || file.Size != 3 || file.Header.Get("Content-Type") != "image/png" {
				t.Fatal(file)
			}
		} else if len(form.File) != 0 {
			t.Fatal(form.File)
		}
	}
}

func TestAPIMultipartPartHeaders(t *testing.T) {
	path := filepath.Join(t.TempDir(), "a.png")
	if err := os.WriteFile(path, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	name := `a"b\c é`
	input := apiInput{body: &apiObject{}, files: &apiObject{}}
	input.body.(*apiObject).set(name, "v")
	for _, field := range []string{"typed", "any", "guessed"} {
		input.files.set(field, path)
	}
	req := &http.Request{}
	var uploads []apiUpload
	_, err := apiMultipartRequest(req, input, map[string]string{"typed": "image/x-icon", "any": "application/octet-stream"}, &uploads)
	for _, upload := range uploads {
		t.Cleanup(func() { upload.file.Close() })
	}
	if err != nil {
		t.Fatal(err)
	}
	data, err := io.ReadAll(req.Body)
	if err != nil {
		t.Fatal(err)
	}
	var want bytes.Buffer
	if err := multipart.NewWriter(&want).WriteField(name, "v"); err != nil {
		t.Fatal(err)
	}
	_, field, _ := strings.Cut(want.String(), "\r\n")
	for _, part := range []string{
		field,
		"name=\"typed\"; filename=\"a.png\"\r\nContent-Type: image/x-icon\r\n",
		"name=\"any\"; filename=\"a.png\"\r\nContent-Type: image/png\r\n",
		"name=\"guessed\"; filename=\"a.png\"\r\nContent-Type: image/png\r\n",
	} {
		if !strings.Contains(string(data), part) {
			t.Errorf("missing %q in %q", part, data)
		}
	}
}

type deadlineRecorder struct {
	base     http.RoundTripper
	deadline bool
}

func (d *deadlineRecorder) RoundTrip(req *http.Request) (*http.Response, error) {
	_, d.deadline = req.Context().Deadline()
	return d.base.RoundTrip(req)
}

// An operation may take as long as the server needs, such as an export or an upload.
func TestAPICallHasNoTimeLimit(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, `{"ok":true}`)
	}))
	defer server.Close()
	spec, err := parseAPISpec([]byte(`{"paths":{"/export":{"get":{"operationId":"export"}}}}`), "inline")
	if err != nil {
		t.Fatal(err)
	}
	recorder := &deadlineRecorder{base: http.DefaultTransport}
	previous := http.DefaultTransport
	http.DefaultTransport = recorder
	defer func() { http.DefaultTransport = previous }()
	if err := apiOperations(spec)[0].command(spec).execute(options{}, server.URL, nil); err != nil {
		t.Fatal(err)
	}
	if recorder.deadline {
		t.Error("the request has a time limit")
	}
}
