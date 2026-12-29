package cli

import (
	"encoding/json"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"strings"
	"unicode/utf8"
)

// shownRequest is what --dry-run prints for an HTTP request, in the order of
// the request itself. A body that is not text has only its size.
type shownRequest struct {
	Method   string            `json:"method"`
	URL      string            `json:"url"`
	Headers  map[string]string `json:"headers"`
	Body     any               `json:"body,omitempty"`
	BodySize *int64            `json:"bodySize,omitempty"`
}

// shownPart is one field of a multipart body: a value, or a file's name and size.
type shownPart struct {
	Name        string  `json:"name"`
	ContentType string  `json:"contentType,omitempty"`
	Filename    string  `json:"filename,omitempty"`
	Size        *int64  `json:"size,omitempty"`
	Value       *string `json:"value,omitempty"`
}

// showCall prints the tools/call or prompts/get request that --dry-run stops
// before sending.
func (o options) showCall(method, name string, arguments object) error {
	type params struct {
		Name      string `json:"name"`
		Arguments object `json:"arguments"`
	}
	return o.emit(object{"method": method, "params": params{name, arguments}})
}

// showAction prints the request of --complete, --read-resource or --get-prompt,
// the only actions that --dry-run is allowed with, in the order of runActions.
func (o options) showAction() error {
	switch {
	case o.complete != "":
		params, err := completionParams(o.complete)
		if err != nil {
			return err
		}
		return o.emit(object{"method": "completion/complete", "params": params})
	case o.readResource != "":
		return o.emit(object{"method": "resources/read", "params": object{"uri": o.readResource}})
	default:
		return o.showCall("prompts/get", o.getPrompt, promptArguments(o.promptArgs))
	}
}

// showRequest prints the HTTP request that --dry-run stops before sending.
// --auth-header values are shown as bake show shows them: env: and file:
// references as given, other values masked. An OAuth token is only added when
// a request is sent, so it is not shown.
func (o options) showRequest(req *http.Request) error {
	type secret struct{ sent, shown string }
	secrets := map[string]secret{}
	for _, pair := range o.auth {
		name, sent, err := authPair(pair)
		if err != nil {
			return err
		}
		_, raw, _ := strings.Cut(pair, ":")
		secrets[name] = secret{sent, maskBakedSecret(strings.TrimSpace(raw))}
	}
	headers := map[string]string{}
	for name, values := range req.Header {
		value := strings.Join(values, ", ")
		// Cookie parameters are added after the value, and a header parameter
		// replaces it, so only the value itself is masked.
		if s, ok := secrets[name]; ok && s.sent != "" && strings.HasPrefix(value, s.sent) {
			value = s.shown + value[len(s.sent):]
		}
		headers[name] = value
	}
	shown := shownRequest{Method: req.Method, URL: req.URL.Redacted(), Headers: headers}
	if req.Body != nil && req.Body != http.NoBody {
		defer req.Body.Close()
		media, params, _ := mime.ParseMediaType(req.Header.Get("Content-Type"))
		var err error
		if strings.HasPrefix(media, "multipart/") {
			shown.Body, err = multipartParts(req.Body, params["boundary"])
		} else {
			shown.Body, shown.BodySize, err = requestBody(req.Body, media)
		}
		if err != nil {
			return err
		}
	}
	return o.emit(shown)
}

// requestBody returns a JSON body as JSON and other text as it is. For any
// other body, or one too large to read, it returns only the size.
func requestBody(body io.Reader, media string) (any, *int64, error) {
	data, err := io.ReadAll(io.LimitReader(body, maxBytes+1))
	if err != nil {
		return nil, nil, err
	}
	size := int64(len(data))
	switch {
	case size > maxBytes:
		rest, err := io.Copy(io.Discard, body)
		if err != nil {
			return nil, nil, err
		}
		size += rest
		return nil, &size, nil
	case !utf8.Valid(data):
		return nil, &size, nil
	case isAPIJSON(media) && json.Valid(data):
		return json.RawMessage(data), nil, nil
	}
	return string(data), nil, nil
}

// multipartParts lists the fields of a multipart body, giving the name and size
// of a file rather than its content.
func multipartParts(body io.Reader, boundary string) ([]shownPart, error) {
	reader := multipart.NewReader(body, boundary)
	parts := []shownPart{}
	for {
		part, err := reader.NextPart()
		if err == io.EOF {
			return parts, nil
		}
		if err != nil {
			return nil, err
		}
		shown := shownPart{Name: part.FormName(), ContentType: part.Header.Get("Content-Type"), Filename: part.FileName()}
		if shown.Filename != "" {
			size, err := io.Copy(io.Discard, part)
			if err != nil {
				return nil, err
			}
			shown.Size = &size
		} else {
			data, err := readBounded(part)
			if err != nil {
				return nil, err
			}
			value := string(data)
			shown.Value = &value
		}
		parts = append(parts, shown)
	}
}
