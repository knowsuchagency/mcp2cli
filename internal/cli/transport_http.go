package cli

import (
	"bufio"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"strconv"
	"strings"
	"time"
)

type mcpHTTP struct {
	ctx       context.Context
	cancel    context.CancelFunc
	client    *http.Client
	endpoint  string
	headers   http.Header
	callbacks mcpCallbacks
	legacy    *mcpInbox
	modern    bool
	params    map[string]string // Mcp-Param-* values of the request being sent.
}

func startMCPHTTP(ctx context.Context, o options, roots []object, legacy bool) (*mcpHTTP, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, o.endpoint, nil)
	if err != nil {
		return nil, errors.New("invalid MCP URL")
	}
	if err := o.setHeaders(req); err != nil {
		return nil, err
	}
	for _, key := range []string{"Host", "Content-Length", "Transfer-Encoding", "Mcp-Protocol-Version", "Mcp-Session-Id", "Mcp-Method", "Mcp-Name", "Content-Type", "Accept"} {
		if req.Header.Values(key) != nil {
			return nil, errors.New("invalid or reserved auth header")
		}
	}
	client := o.httpClient()
	life, cancel := context.WithCancel(ctx)
	h := &mcpHTTP{ctx: life, cancel: cancel, client: client, endpoint: o.endpoint, headers: req.Header}
	h.callbacks = mcpCallbacks{roots: roots, send: h.postOnly}
	if legacy {
		if err := h.openLegacy(); err != nil {
			cancel()
			return nil, err
		}
	}
	return h, nil
}

func (h *mcpHTTP) request(ctx context.Context, method string, data []byte) (*http.Response, error) {
	var body io.Reader
	if data != nil {
		body = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, method, h.endpoint, body)
	if err != nil {
		return nil, errors.New("invalid MCP request")
	}
	req.Header = h.headers.Clone()
	req.Header.Set("Accept", "application/json, text/event-stream")
	if data != nil {
		req.Header.Set("Content-Type", "application/json")
		if h.modern {
			setModernHeaders(req.Header, data)
			for name, value := range h.params {
				req.Header.Set("Mcp-Param-"+name, encodeHeaderValue(value))
			}
		}
	}
	client := h.client
	if method == http.MethodGet {
		req.Header.Set("Accept", "text/event-stream")
	}
	if method == http.MethodGet || rpcMethod(data) == "tools/call" {
		// A GET stream lasts for the lifetime of the connection, and a tool may
		// take as long as it needs, as it does over stdio.
		client = &http.Client{Transport: client.Transport, CheckRedirect: client.CheckRedirect, Jar: client.Jar}
	}
	resp, err := client.Do(req)
	if err != nil {
		var failure *oauthFailure
		if errors.As(err, &failure) {
			return nil, failure
		}
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if errors.Is(err, context.DeadlineExceeded) {
			return nil, errors.New("request timed out")
		}
		// net/http wraps errors with the URL, which can contain credentials.
		return nil, errors.New("HTTP request failed")
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		defer resp.Body.Close()
		if resp.StatusCode == 401 || resp.StatusCode == 403 {
			err := fmt.Errorf("HTTP %d — the server rejected the request; pass credentials with --auth-header 'Name:Value' or use the --oauth-* options", resp.StatusCode)
			if _, ok := client.Transport.(*oauthRoundTripper); ok && resp.Request != nil && strings.HasPrefix(resp.Request.Header.Get("Authorization"), "Bearer ") {
				return nil, &oauthFailure{err}
			}
			return nil, err
		}
		if typ, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type")); typ == "application/json" && resp.StatusCode < 500 {
			var msg mcpMessage
			if body, err := readBounded(resp.Body); err == nil && json.Unmarshal(body, &msg) == nil && msg.Error != nil {
				return nil, fmt.Errorf("HTTP %d: %w", resp.StatusCode, msg.Error)
			}
		}
		return nil, errors.New(withRedirect(fmt.Sprintf("HTTP %d", resp.StatusCode), resp))
	}
	return resp, nil
}

func rpcMethod(data []byte) string {
	var msg struct{ Method string }
	_ = json.Unmarshal(data, &msg)
	return msg.Method
}

var mcpNameParam = map[string]string{"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}

func setModernHeaders(header http.Header, data []byte) {
	var msg struct {
		ID     json.RawMessage
		Method string
		Params map[string]json.RawMessage
	}
	if json.Unmarshal(data, &msg) != nil || msg.Method == "" {
		return // A reply to a server request, not a request of ours.
	}
	header.Set("Mcp-Protocol-Version", modernProtocol)
	header.Set("Mcp-Method", msg.Method)
	var name string
	if field, ok := mcpNameParam[msg.Method]; ok && json.Unmarshal(msg.Params[field], &name) == nil {
		header.Set("Mcp-Name", encodeHeaderValue(name))
	}
}

// A value that already looks like the sentinel is encoded too, or the server would decode it.
func encodeHeaderValue(s string) string {
	plain := s != "" && s == strings.TrimSpace(s) && !(strings.HasPrefix(s, "=?base64?") && strings.HasSuffix(s, "?="))
	for i := 0; plain && i < len(s); i++ {
		plain = s[i] == '\t' || s[i] >= 0x20 && s[i] <= 0x7e
	}
	if plain {
		return s
	}
	return "=?base64?" + base64.StdEncoding.EncodeToString([]byte(s)) + "?="
}

func (h *mcpHTTP) close() {
	h.cancel()
	if h.headers.Get("Mcp-Session-Id") == "" {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if resp, err := h.request(ctx, http.MethodDelete, nil); err == nil {
		resp.Body.Close()
	}
}

func (h *mcpHTTP) postOnly(ctx context.Context, data []byte) error {
	resp, err := h.request(ctx, http.MethodPost, data)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	_, err = io.Copy(io.Discard, io.LimitReader(resp.Body, maxBytes))
	return err
}

func (h *mcpHTTP) exchange(ctx context.Context, data []byte, id int) (json.RawMessage, error) {
	if h.legacy != nil {
		return h.legacy.exchange(ctx, data, id)
	}
	if id == 0 {
		return nil, h.postOnly(ctx, data)
	}
	start := time.Now()
	resp, err := h.request(ctx, http.MethodPost, data)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if !h.modern && rpcMethod(data) == "initialize" {
		if sessionID := resp.Header.Get("Mcp-Session-Id"); sessionID != "" {
			h.headers.Set("Mcp-Session-Id", sessionID)
		}
	}
	typ, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	switch typ {
	case "text/event-stream":
		return h.follow(ctx, resp, id, start, rpcMethod(data) == "tools/call")
	case "application/json":
		body, err := readBounded(resp.Body)
		if err != nil {
			return nil, err
		}
		msg, err := h.callbacks.receive(ctx, body)
		if err != nil || msg == nil {
			return nil, err
		}
		return msg.resultFor(id)
	default:
		return nil, errors.New("expected JSON or event stream")
	}
}

// A resumed stream that ends this soon, with no new event, has brought nothing.
// One that stayed open longer may have been cut off while the server was quiet.
var mcpEmptyStream = 5 * time.Second

// follow reads the event stream of a request until its response arrives,
// resuming the stream when it ends before that.
func (h *mcpHTTP) follow(ctx context.Context, resp *http.Response, id int, start time.Time, toolCall bool) (json.RawMessage, error) {
	defer func() { resp.Body.Close() }()
	// Resuming must not lift the time limit of a request. Only a tool may take
	// as long as it needs.
	resumeCtx := ctx
	if !toolCall && h.client.Timeout > 0 {
		var cancel context.CancelFunc
		resumeCtx, cancel = context.WithDeadline(ctx, start.Add(h.client.Timeout))
		defer cancel()
	}
	last := mcpCursor{retry: time.Second}
	for resumed, empty := false, 0; ; resumed = true {
		before, opened := last.id, time.Now()
		result, err := streamResult(resp.Body, id, &last, func(data []byte) (*mcpMessage, error) {
			return h.callbacks.receive(ctx, data)
		})
		if result != nil || err != nil && !errors.Is(err, errStreamRead) || last.id == "" || h.modern {
			return result, err
		}
		if resumeCtx.Err() != nil {
			return nil, errors.New("request timed out")
		}
		if resumed && last.id == before && time.Since(opened) < mcpEmptyStream {
			empty++
		} else {
			empty = 0
		}
		if empty == 5 {
			return nil, errors.New("the event stream keeps ending without a response")
		}
		// The request is still running. Pick up its stream where it ended.
		resp.Body.Close()
		next, err := h.resume(resumeCtx, last)
		if err != nil {
			if resumeCtx.Err() != nil {
				return nil, errors.New("request timed out")
			}
			return nil, fmt.Errorf("the event stream ended early and cannot be resumed: %w", err)
		}
		resp = next
	}
}

// resume reopens an event stream after the last event that arrived. Before MCP
// 2026-07-28 a server can close the connection of a long request, to have the
// client ask for the response again later.
func (h *mcpHTTP) resume(ctx context.Context, last mcpCursor) (*http.Response, error) {
	stream := *h
	stream.headers = h.headers.Clone()
	stream.headers.Set("Last-Event-Id", last.id)
	for attempt := 1; ; attempt++ {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(last.retry):
		}
		resp, err := stream.request(ctx, http.MethodGet, nil)
		if err == nil {
			typ, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type"))
			if typ == "text/event-stream" {
				return resp, nil
			}
			resp.Body.Close()
			err = errors.New("expected an event stream")
		}
		var failure *oauthFailure
		if attempt == 3 || errors.As(err, &failure) {
			return nil, err
		}
	}
}

// A streamable server can ask for roots either on a POST response or on a
// standalone stream. GET is optional; POST-only servers return 405.
func (h *mcpHTTP) listenForCallbacks() {
	resp, err := h.request(h.ctx, http.MethodGet, nil)
	if err != nil {
		return
	}
	defer resp.Body.Close()
	events := newMCPEvents(resp.Body)
	for {
		_, data, err := events.next()
		if err != nil {
			return
		}
		if _, err := h.callbacks.receive(h.ctx, data); err != nil {
			return
		}
	}
}

func (h *mcpHTTP) openLegacy() error {
	// Limit just the endpoint handshake, not the lifetime of the GET.
	timer := time.AfterFunc(h.client.Timeout, h.cancel)
	defer timer.Stop()
	resp, err := h.request(h.ctx, http.MethodGet, nil)
	if err != nil {
		return err
	}
	events := newMCPEvents(resp.Body)
	for {
		name, data, err := events.next()
		if err != nil {
			resp.Body.Close()
			return fmt.Errorf("waiting for SSE endpoint: %w", err)
		}
		if name != "endpoint" {
			continue
		}
		base := resp.Request.URL
		u, err := base.Parse(strings.TrimSpace(string(data)))
		// Never forward credentials or RPC payloads to another origin.
		if err != nil || u.Scheme != base.Scheme || !strings.EqualFold(u.Host, base.Host) || u.User != nil || u.Fragment != "" {
			resp.Body.Close()
			return errors.New("invalid or cross-origin SSE endpoint")
		}
		h.endpoint = u.String()
		break
	}
	h.legacy = &mcpInbox{mcpCallbacks: h.callbacks, messages: make(chan *mcpMessage, 1)}
	go func() {
		defer resp.Body.Close()
		h.legacy.listen(h.ctx, func() ([]byte, error) {
			for {
				name, data, err := events.next()
				if err != nil || name == "message" || name == "" {
					return data, err
				}
			}
		})
	}()
	return nil
}

// mcpCursor is the place in an event stream from which it can be resumed.
type mcpCursor struct {
	id    string        // Of the last complete event, if the server sends IDs.
	retry time.Duration // How long to wait before reconnecting.
}

type mcpEvents struct {
	scan *bufio.Scanner
	data []byte
	last *mcpCursor
}

func newMCPEvents(r io.Reader) *mcpEvents {
	s := bufio.NewScanner(r)
	s.Buffer(nil, maxBytes)
	return &mcpEvents{scan: s, last: &mcpCursor{}}
}

var errStreamRead = errors.New("event stream read failed")

// Bound each event, not the cumulative length of a session's GET stream.
func (e *mcpEvents) next() (string, []byte, error) {
	var name string
	id := e.last.id
	e.data = e.data[:0]
	for e.scan.Scan() {
		line := e.scan.Bytes()
		if len(line) == 0 {
			e.last.id = id
			if len(bytes.TrimSpace(e.data)) > 0 {
				return name, e.data, nil
			}
			// Empty events can prime a resumable stream.
			name, e.data = "", e.data[:0]
			continue
		}
		field, value, _ := bytes.Cut(line, []byte(":"))
		value = bytes.TrimPrefix(value, []byte(" "))
		switch string(field) {
		case "event":
			name = string(value)
		case "data":
			if len(e.data)+len(value)+1 > maxBytes {
				return "", nil, errors.New("event exceeded size limit")
			}
			e.data = append(e.data, value...)
			e.data = append(e.data, '\n')
		case "id":
			id = string(value)
		case "retry":
			if ms, err := strconv.ParseUint(string(value), 10, 31); err == nil {
				e.last.retry = max(time.Duration(ms)*time.Millisecond, 100*time.Millisecond)
			}
		}
	}
	if errors.Is(e.scan.Err(), bufio.ErrTooLong) {
		return "", nil, errors.New("event exceeded size limit")
	}
	if e.scan.Err() != nil {
		return "", nil, errStreamRead
	}
	// The last event can lack its empty line. If it is cut off, a server that
	// sends IDs has it again.
	if len(bytes.TrimSpace(e.data)) > 0 && (e.last.id == "" || json.Valid(e.data)) {
		return name, e.data, nil
	}
	return "", nil, io.EOF
}

// Stop at the matching event: the server may leave the stream open indefinitely.
func streamResult(r io.Reader, id int, last *mcpCursor, receive func([]byte) (*mcpMessage, error)) (json.RawMessage, error) {
	limited := &io.LimitedReader{R: r, N: maxBytes + 1}
	events := newMCPEvents(limited)
	events.last = last
	for {
		_, data, err := events.next()
		if limited.N == 0 {
			return nil, errors.New("event stream exceeded size limit")
		}
		if err == io.EOF {
			return nil, nil
		}
		if err != nil {
			return nil, err
		}
		msg, err := receive(data)
		if err != nil {
			return nil, err
		}
		if msg != nil {
			if result, err := msg.resultFor(id); result != nil || err != nil {
				return result, err
			}
		}
	}
}
