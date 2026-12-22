package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
)

const (
	protocol       = "2025-11-25"
	modernProtocol = "2026-07-28"
	maxBytes       = 32 << 20

	codeMethodNotFound             = -32601
	codeUnsupportedProtocolVersion = -32022
	codeHeaderMismatch             = -32020
	codeInvalidParams              = -32602
)

var legacyProtocols = []string{protocol, "2025-06-18", "2025-03-26", "2024-11-05"}

var errMCPDisconnect = errors.New("server disconnected unexpectedly; it may have crashed or exited. Check the server command and its logs")

func resolve(value string) (string, error) {
	switch {
	case strings.HasPrefix(value, "env:"):
		v, ok := os.LookupEnv(value[4:])
		if !ok {
			return "", fmt.Errorf("environment variable %q is not set", value[4:])
		}
		return v, nil
	case strings.HasPrefix(value, "file:"):
		f, err := os.Open(value[5:])
		if err != nil {
			return "", errors.New("cannot open secret file")
		}
		defer f.Close()
		b, err := readBounded(f)
		if err != nil {
			return "", errors.New("cannot read secret file")
		}
		return strings.TrimRight(string(b), "\r\n"), nil
	}
	return value, nil
}

func readBounded(r io.Reader) ([]byte, error) {
	b, err := io.ReadAll(io.LimitReader(r, maxBytes+1))
	if err != nil {
		return nil, errors.New("read failed")
	}
	if len(b) > maxBytes {
		return nil, errors.New("size limit exceeded")
	}
	return b, nil
}

func normalizeMCPRoots(roots []string) error {
	for i, raw := range roots {
		if strings.Contains(raw, "://") {
			if !strings.HasPrefix(strings.ToLower(raw), "file://") {
				return fmt.Errorf("--root expects a filesystem path or file:// URI, got %q", raw)
			}
			u, err := url.Parse(raw)
			if err != nil || u.User != nil || u.Host == "" && u.Path == "" {
				return fmt.Errorf("invalid --root value %q", raw)
			}
			roots[i] = u.String()
			continue
		}
		if raw == "~" || strings.HasPrefix(filepath.ToSlash(raw), "~/") {
			home, err := os.UserHomeDir()
			if err != nil {
				return err
			}
			raw = filepath.Join(home, raw[1:])
		}
		abs, err := filepath.Abs(raw)
		if err != nil {
			return err
		}
		// Resolve symlinks in existing ancestors even for a prospective workspace.
		for parent := abs; ; parent = filepath.Dir(parent) {
			if resolved, err := filepath.EvalSymlinks(parent); err == nil {
				abs = filepath.Join(resolved, abs[len(parent):])
				break
			} else if !os.IsNotExist(err) || filepath.Dir(parent) == parent {
				return err
			}
		}
		p := filepath.ToSlash(abs)
		u := url.URL{Scheme: "file", Path: p}
		if runtime.GOOS == "windows" {
			if strings.HasPrefix(p, "//") {
				host, rest, _ := strings.Cut(p[2:], "/")
				u.Host, u.Path = host, "/"+rest
			} else {
				u.Path = "/" + p
			}
		}
		roots[i] = u.String()
	}
	return nil
}

type mcpWire interface {
	exchange(context.Context, []byte, int) (json.RawMessage, error)
	close()
}

type mcpConnection struct {
	mcpWire
	mu     sync.Mutex // One outstanding client request; server requests are independent.
	id     int
	modern bool
	params map[string][]paramHeader // By tool name, from tools/list.
}

func connectMCP(ctx context.Context, o options) (mcpClient, error) {
	if err := normalizeMCPRoots(o.roots); err != nil {
		return nil, err
	}
	var roots []object
	for _, uri := range o.roots {
		u, _ := url.Parse(uri)
		name := path.Base(u.EscapedPath())
		if name == "/" || name == "." {
			name = uri
		}
		roots = append(roots, object{"uri": uri, "name": name})
	}
	if o.stdio != "" {
		w, err := startMCPProcess(ctx, o, roots)
		if err != nil {
			return nil, err
		}
		return initializeMCP(ctx, w, len(roots) != 0, o.protocol)
	}
	u, err := url.Parse(o.endpoint)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil || u.Fragment != "" {
		return nil, errors.New("expected an HTTP(S) MCP URL without userinfo or fragment")
	}
	connect := func(legacy bool) (mcpClient, error) {
		w, err := startMCPHTTP(ctx, o, roots, legacy)
		if err != nil {
			return nil, err
		}
		return initializeMCP(ctx, w, len(roots) != 0, o.protocol)
	}
	c, err := connect(o.transport == "sse")
	if err != nil && ctx.Err() == nil && shouldFallBackToSSE(o, err) {
		c, err = connect(true)
	}
	if err != nil {
		u.RawQuery, u.ForceQuery = "", false
		return nil, fmt.Errorf("cannot use MCP server at %s: %w", u, err)
	}
	return c, nil
}

func shouldFallBackToSSE(o options, err error) bool {
	// Never retry discovery or calls: they may already have had side effects.
	var failure *oauthFailure
	// Nor retry a 2026-07-28 server over legacy SSE: it would only hide why
	// the server refused the request.
	var modern *modernFailure
	var refused *rpcError
	if errors.As(err, &failure) || errors.As(err, &modern) || errors.As(err, &refused) && refused.Code == codeUnsupportedProtocolVersion {
		return false
	}
	return (o.transport == "auto" || o.transport == "") && o.protocol != modernProtocol
}

func initializeMCP(ctx context.Context, wire mcpWire, hasRoots bool, mode string) (mcpClient, error) {
	c := &mcpConnection{mcpWire: wire}
	var err error
	switch mode {
	case modernProtocol:
		err = c.useModern(hasRoots)
	case "legacy":
		err = c.initialize(ctx, protocol, hasRoots)
	default:
		err = c.negotiate(ctx, hasRoots)
	}
	if err != nil {
		c.close()
		return nil, err
	}
	return c, nil
}

func (c *mcpConnection) negotiate(ctx context.Context, hasRoots bool) error {
	err := c.initialize(ctx, protocol, hasRoots)
	var refused *rpcError
	if !errors.As(err, &refused) {
		return err
	}
	switch refused.Code {
	case codeUnsupportedProtocolVersion:
		var data struct{ Supported []string }
		_ = json.Unmarshal(refused.Data, &data)
		if len(data.Supported) == 0 {
			supported, err := c.discover(ctx)
			if err != nil {
				return &modernFailure{err}
			}
			data.Supported = supported
		}
		return c.choose(ctx, hasRoots, data.Supported)
	case codeMethodNotFound, codeInvalidParams, codeHeaderMismatch:
		// A 2026-07-28 server may dispatch initialize, or miss its _meta or
		// headers, before it checks the version. If it cannot discover either,
		// it is some other server.
		supported, discoverErr := c.discover(ctx)
		if discoverErr != nil {
			return err
		}
		return c.choose(ctx, hasRoots, supported)
	}
	return err
}

func (c *mcpConnection) initialize(ctx context.Context, requested string, hasRoots bool) error {
	caps := object{}
	if hasRoots {
		caps["roots"] = object{"listChanged": false}
	}
	var init struct{ ProtocolVersion string }
	if err := c.rpc(ctx, "initialize", object{"protocolVersion": requested, "capabilities": caps, "clientInfo": object{"name": "mcp2cli", "version": version}}, &init); err != nil {
		return err
	}
	if !slices.Contains(legacyProtocols, init.ProtocolVersion) {
		return errors.New("unsupported MCP protocol version")
	}
	h, _ := c.mcpWire.(*mcpHTTP)
	if h != nil && h.legacy == nil {
		h.headers.Set("Mcp-Protocol-Version", init.ProtocolVersion)
	}
	if err := c.rpc(ctx, "notifications/initialized", nil, nil); err != nil {
		return err
	}
	if h != nil && h.legacy == nil && hasRoots {
		go h.listenForCallbacks()
	}
	return nil
}

func (c *mcpConnection) discover(ctx context.Context) ([]string, error) {
	c.setModern(true)
	var result struct{ SupportedVersions []string }
	if err := c.rpc(ctx, "server/discover", object{}, &result); err != nil {
		return nil, err
	}
	return result.SupportedVersions, nil
}

func (c *mcpConnection) choose(ctx context.Context, hasRoots bool, supported []string) error {
	if slices.Contains(supported, modernProtocol) {
		if err := c.useModern(hasRoots); err != nil {
			return &modernFailure{err}
		}
		return nil
	}
	c.setModern(false)
	if i := slices.IndexFunc(supported, func(v string) bool { return slices.Contains(legacyProtocols, v) }); i >= 0 {
		if err := c.initialize(ctx, supported[i], hasRoots); err != nil {
			return &modernFailure{err}
		}
		return nil
	}
	return &modernFailure{fmt.Errorf("unsupported MCP protocol version: the server supports %s, mcp2cli supports %s", strings.Join(supported, ", "), strings.Join(append(slices.Clone(legacyProtocols), modernProtocol), ", "))}
}

func (c *mcpConnection) useModern(hasRoots bool) error {
	if hasRoots {
		return errors.New("--root is not supported yet with MCP protocol " + modernProtocol)
	}
	c.setModern(true)
	return nil
}

func (c *mcpConnection) setModern(modern bool) {
	c.modern = modern
	if h, ok := c.mcpWire.(*mcpHTTP); ok {
		h.modern = modern
		h.headers.Del("Mcp-Session-Id")
	}
}

type modernFailure struct{ cause error }

func (e *modernFailure) Error() string { return e.cause.Error() }
func (e *modernFailure) Unwrap() error { return e.cause }

func (c *mcpConnection) envelope(params any) (object, error) {
	p := object{}
	switch v := params.(type) {
	case nil:
	case object:
		for k, x := range v {
			p[k] = x
		}
	case json.RawMessage:
		decoder := json.NewDecoder(bytes.NewReader(v))
		decoder.UseNumber()
		if decoder.Decode(&p) != nil {
			return nil, errors.New("cannot encode request")
		}
	default:
		return nil, errors.New("cannot encode request")
	}
	meta, _ := p["_meta"].(object)
	merged := object{}
	for k, x := range meta {
		merged[k] = x
	}
	merged["io.modelcontextprotocol/protocolVersion"] = modernProtocol
	merged["io.modelcontextprotocol/clientCapabilities"] = object{}
	merged["io.modelcontextprotocol/clientInfo"] = object{"name": "mcp2cli", "version": version}
	p["_meta"] = merged
	return p, nil
}

func (c *mcpConnection) rpc(ctx context.Context, method string, params, out any) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	err := c.call(ctx, method, params, out)
	// A stale or missing tool list means missing Mcp-Param-* headers. The server
	// rejected the call before running it, so list the tools and try once more.
	var refused *rpcError
	if h, ok := c.mcpWire.(*mcpHTTP); ok && h.modern && method == "tools/call" && errors.As(err, &refused) && refused.Code == codeHeaderMismatch {
		if _, listErr := discoverTools(ctx, lockedClient{c}); listErr == nil {
			err = c.call(ctx, method, params, out)
		}
	}
	return err
}

// call sends one request. The caller holds c.mu.
func (c *mcpConnection) call(ctx context.Context, method string, params, out any) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	msg := object{"jsonrpc": "2.0", "method": method}
	if c.modern {
		p, err := c.envelope(params)
		if err != nil {
			return err
		}
		params = p
		if h, ok := c.mcpWire.(*mcpHTTP); ok {
			h.params = nil
			if name, _ := p["name"].(string); method == "tools/call" {
				h.params = paramValues(c.params[name], p["arguments"])
			}
		}
	}
	if params != nil {
		msg["params"] = params
	}
	id := 0
	if out != nil {
		c.id++
		id = c.id
		msg["id"] = id
	}
	data, err := json.Marshal(msg)
	if err != nil {
		return errors.New("cannot encode request")
	}
	result, err := c.exchange(ctx, data, id)
	if err != nil {
		return fmt.Errorf("%s: %w", method, err)
	}
	if out == nil {
		return nil
	}
	if result == nil {
		return fmt.Errorf("%s: missing matching JSON-RPC response", method)
	}
	if c.modern {
		var kind struct{ ResultType string }
		if json.Unmarshal(result, &kind) == nil {
			// An absent type means complete; an unrecognized one is invalid.
			switch kind.ResultType {
			case "", "complete":
			case "input_required":
				return fmt.Errorf("%s: the server asked for more input (input_required), which mcp2cli does not support yet", method)
			default:
				return fmt.Errorf("%s: unrecognized resultType %q", method, kind.ResultType)
			}
		}
		if _, ok := c.mcpWire.(*mcpHTTP); ok && method == "tools/list" {
			result = c.recordParamHeaders(result)
		}
	}
	decoder := json.NewDecoder(bytes.NewReader(result))
	decoder.UseNumber()
	if bytes.Equal(result, []byte("null")) || decoder.Decode(out) != nil {
		return fmt.Errorf("%s: invalid result", method)
	}
	return nil
}

type mcpMessage struct {
	JSONRPC string
	ID      json.RawMessage
	Method  string
	Result  json.RawMessage
	Error   *rpcError
}

type rpcError struct {
	Code    int
	Message string
	Data    json.RawMessage
}

func (e *rpcError) Error() string {
	msg := fmt.Sprintf("JSON-RPC error %d: %s", e.Code, e.Message)
	if data := bytes.TrimSpace(e.Data); len(data) != 0 && string(data) != "null" {
		var compact bytes.Buffer
		if json.Compact(&compact, data) == nil {
			data = compact.Bytes()
		}
		if len(data) > 512 {
			data = append(data[:509:509], "..."...)
		}
		msg += " " + string(data)
	}
	return msg
}

func (msg *mcpMessage) resultFor(id int) (json.RawMessage, error) {
	if msg.Method != "" || string(msg.ID) != strconv.Itoa(id) {
		return nil, nil
	}
	if msg.Error != nil {
		if msg.Error.Code == -32000 && msg.Error.Message == "Connection closed" {
			return nil, fmt.Errorf("Connection closed: %w", errMCPDisconnect)
		}
		return nil, msg.Error
	}
	if msg.Result == nil {
		return nil, errors.New("missing result")
	}
	return msg.Result, nil
}

// Server request IDs are independent of client IDs and can be strings.
type mcpCallbacks struct {
	roots []object
	send  func(context.Context, []byte) error
}

func (cb *mcpCallbacks) receive(ctx context.Context, data []byte) (*mcpMessage, error) {
	var msg mcpMessage
	if json.Unmarshal(data, &msg) != nil || msg.JSONRPC != "2.0" {
		return nil, errors.New("invalid JSON-RPC response")
	}
	if msg.Method == "" {
		return &msg, nil
	}
	if msg.ID == nil || cb.send == nil {
		return nil, nil
	}
	reply := object{"jsonrpc": "2.0", "id": msg.ID}
	switch {
	case msg.Method == "roots/list" && len(cb.roots) != 0:
		reply["result"] = object{"roots": cb.roots}
	case msg.Method == "ping":
		reply["result"] = object{}
	default:
		reply["error"] = object{"code": -32601, "message": "Method not found"}
	}
	body, err := json.Marshal(reply)
	if err != nil {
		return nil, err
	}
	return nil, cb.send(ctx, body)
}

// Stdio and legacy SSE have a single long-lived inbound stream. Keep servicing
// callbacks even between RPCs (including while a session daemon is idle).
type mcpInbox struct {
	mcpCallbacks
	messages chan *mcpMessage
	err      error // Published by closing messages.
}

func (in *mcpInbox) listen(ctx context.Context, next func() ([]byte, error)) {
	defer close(in.messages)
	for {
		data, err := next()
		if err != nil {
			if errors.Is(err, io.EOF) {
				err = errMCPDisconnect
			}
			in.err = err
			return
		}
		msg, err := in.receive(ctx, data)
		if err != nil {
			in.err = err
			return
		}
		if msg != nil {
			select {
			case in.messages <- msg:
			case <-ctx.Done():
				in.err = ctx.Err()
				return
			}
		}
	}
}

func (in *mcpInbox) exchange(ctx context.Context, data []byte, id int) (json.RawMessage, error) {
	if err := in.send(ctx, data); err != nil || id == 0 {
		return nil, err
	}
	for {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case msg, ok := <-in.messages:
			if !ok {
				return nil, in.err
			}
			if result, err := msg.resultFor(id); result != nil || err != nil {
				return result, err
			}
		}
	}
}
