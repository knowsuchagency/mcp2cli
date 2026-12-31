package cli

import (
	"bytes"
	"fmt"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/textproto"
	"net/url"
	"os"
	"path/filepath"
	"strings"
)

type apiUpload struct {
	file   *os.File
	size   int64
	offset int
}

// Buffer only multipart framing and text fields. Section readers make large
// uploads replayable for OAuth without buffering the files or sharing offsets.
func apiMultipartRequest(req *http.Request, in apiInput, partMedia map[string]string, files *[]apiUpload) (string, error) {
	var framing bytes.Buffer
	writer := multipart.NewWriter(&framing)
	quote := strings.NewReplacer(`\`, `\\`, `"`, "%22", "\r", "%0D", "\n", "%0A")
	// A text field's name is escaped as writer.WriteField does it, a file's below.
	fieldQuote := strings.NewReplacer(`\`, `\\`, `"`, `\"`)
	fields := asAPI(in.body)
	for _, name := range fields.keys {
		if strings.ContainsAny(name, "\r\n") {
			return "", fmt.Errorf("invalid multipart field name: %q", name)
		}
		values, ok := fields.data[name].([]any)
		if !ok {
			values = []any{fields.data[name]}
		}
		for _, v := range values {
			headers := textproto.MIMEHeader{"Content-Disposition": {fmt.Sprintf(`form-data; name="%s"`, fieldQuote.Replace(name))}}
			// OpenAPI sends an object as JSON unless its encoding says otherwise. Without
			// the label, servers that pick a parser by part, such as Spring, reject it.
			media := partMedia[name]
			if _, ok := v.(*apiObject); ok && media == "" {
				media = apiPlainJSON
			}
			if media != "" {
				headers.Set("Content-Type", media)
			}
			part, err := writer.CreatePart(headers)
			if err != nil {
				return "", err
			}
			if _, err := io.WriteString(part, apiAtom(v)); err != nil {
				return "", err
			}
		}
	}
	type filePart struct{ name, path string }
	var parts []filePart
	for _, name := range in.files.keys {
		paths, ok := in.files.data[name].([]any)
		if !ok {
			paths = []any{in.files.data[name]}
		}
		for _, path := range paths {
			parts = append(parts, filePart{name, apiAtom(path)})
		}
	}
	var size int64
	for _, part := range parts {
		name, path := part.name, part.path
		info, err := os.Stat(path)
		if err != nil || !info.Mode().IsRegular() {
			return "", fmt.Errorf("file not found: %s", path)
		}
		f, err := os.Open(path)
		if err != nil {
			return "", err
		}
		*files = append(*files, apiUpload{file: f, size: info.Size()})
		media := mime.TypeByExtension(filepath.Ext(path))
		if media == "" {
			media = "application/octet-stream"
		}
		media, _, _ = strings.Cut(media, ";")
		// The spec knows the type better than the extension does, except that
		// octet-stream only says the field takes any bytes.
		if t := partMedia[name]; t != "" && t != "application/octet-stream" {
			media = t
		}
		disposition := fmt.Sprintf(`form-data; name="%s"; filename="%s"`, quote.Replace(name), quote.Replace(filepath.Base(path)))
		headers := textproto.MIMEHeader{"Content-Disposition": {disposition}, "Content-Type": {media}}
		if _, err := writer.CreatePart(headers); err != nil {
			return "", err
		}
		(*files)[len(*files)-1].offset = framing.Len()
		size += info.Size()
	}
	if err := writer.Close(); err != nil {
		return "", err
	}
	req.ContentLength = size + int64(framing.Len())
	req.GetBody = func() (io.ReadCloser, error) {
		data := framing.Bytes()
		readers := make([]io.Reader, 0, 2*len(*files)+1)
		start := 0
		for _, part := range *files {
			readers = append(readers, bytes.NewReader(data[start:part.offset]), io.NewSectionReader(part.file, 0, part.size))
			start = part.offset
		}
		readers = append(readers, bytes.NewReader(data[start:]))
		return io.NopCloser(io.MultiReader(readers...)), nil
	}
	req.Body, _ = req.GetBody()
	return writer.FormDataContentType(), nil
}

// apiRawBody makes stdin the body of req. A file is streamed, whatever its size.
// Anything else, such as a pipe, is read first, because many servers want the
// length up front.
func apiRawBody(req *http.Request) error {
	info, err := os.Stdin.Stat()
	if err != nil {
		return err
	}
	var source io.ReaderAt = os.Stdin
	var start, size int64
	if info.Mode().IsRegular() {
		if start, err = os.Stdin.Seek(0, io.SeekCurrent); err != nil {
			return err
		}
		size = info.Size() - start
	} else {
		data, err := readBounded(os.Stdin)
		if err != nil {
			return err
		}
		source, size = bytes.NewReader(data), int64(len(data))
	}
	if size <= 0 {
		req.Body = http.NoBody
		return nil
	}
	req.ContentLength = size
	req.GetBody = func() (io.ReadCloser, error) {
		return io.NopCloser(io.NewSectionReader(source, start, size)), nil
	}
	req.Body, err = req.GetBody()
	return err
}

func (c apiCommand) execute(o options, base string, args []string) error {
	if o.noStrictChoices {
		allowUnlisted(c.params)
	}
	in, err := c.parse(args)
	if err != nil {
		return err
	}
	path := c.path
	var query, cookies []string
	headers := http.Header{}
	for i, p := range c.params {
		v, ok := in.flags[p.Name]
		if !ok {
			continue
		}
		style := c.styles[i]
		if style.style == apiJSONStyle {
			if v, err = apiJSONText(v, p); err != nil {
				return usageError("argument --%s: %s", p.Name, err)
			}
		}
		switch p.Location {
		case "path":
			path = strings.ReplaceAll(path, "{"+p.key+"}", apiSimple(p.key, v, style, true))
		case "query":
			if part := apiQuery(p.key, v, style); part != "" {
				query = append(query, part)
			}
		case "header":
			if style.style == apiJSONStyle {
				v = apiASCIIJSON(v.(string))
			}
			headers.Set(p.key, apiSimple(p.key, v, style, false))
		case "cookie":
			cookies = append(cookies, apiCookies(p.key, v, style)...)
		}
	}
	origin, err := url.Parse(base)
	if err != nil {
		return err
	}
	if origin.RawQuery != "" {
		query = append([]string{origin.RawQuery}, query...)
		origin.RawQuery = ""
	}
	origin.ForceQuery = false
	origin.Fragment = ""
	target, err := url.Parse(strings.TrimRight(origin.String(), "/") + path)
	if err != nil {
		return err
	}
	if target.RawQuery != "" {
		query = append([]string{target.RawQuery}, query...)
	}
	target.RawQuery = strings.Join(query, "&")
	var payload io.Reader
	media := c.media
	switch media {
	case apiForm:
		if in.body != nil {
			payload = strings.NewReader(c.formBody(asAPI(in.body)))
		}
	case apiMultipart:
		if in.body != nil {
			if _, ok := in.body.(*apiObject); !ok {
				return fmt.Errorf("this operation takes a multipart form body; pass a JSON object")
			}
		}
	default:
		if media == "" {
			media = apiPlainJSON
		}
		if in.body != nil {
			data, err := apiEncode(in.body)
			if err != nil {
				return err
			}
			payload = bytes.NewReader(data)
		}
	}
	req, err := http.NewRequest(c.method, target.String(), payload)
	if err != nil {
		return err
	}
	if err = o.setHeaders(req); err != nil {
		return err
	}
	if media == apiMultipart {
		var files []apiUpload
		defer func() {
			for _, part := range files {
				part.file.Close()
			}
		}()
		media, err = apiMultipartRequest(req, in, c.partMedia, &files)
		if err != nil {
			return err
		}
	}
	if in.raw {
		if err = apiRawBody(req); err != nil {
			return err
		}
	}
	// Only a body that is sent gets a Content-Type. Fastify, for one, rejects
	// an empty body labelled as JSON.
	if req.Body != nil && req.Header.Get("Content-Type") == "" {
		req.Header.Set("Content-Type", media)
	}
	if len(cookies) > 0 {
		headers.Set("Cookie", strings.Join(append(req.Header.Values("Cookie"), cookies...), "; "))
	}
	for k, v := range headers {
		req.Header[k] = v
	}
	if o.dryRun {
		return o.showRequest(req)
	}
	// An operation may take as long as it needs, like a tool call, whether it
	// exports a report or uploads a large file.
	client := o.httpClient()
	client.Timeout = 0
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	return o.httpResult(resp)
}
