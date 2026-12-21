package main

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
	"strconv"
	"strings"
	"sync"
)

const (
	protocol = "2025-11-25"
	maxBytes = 32 << 20
)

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
	mu sync.Mutex // One outstanding client request; server requests are independent.
	id int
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
		return initializeMCP(ctx, w, len(roots) != 0)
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
		return initializeMCP(ctx, w, len(roots) != 0)
	}
	c, err := connect(o.transport == "sse")
	// Never retry discovery or calls: they may already have had side effects.
	var failure *oauthFailure
	if err != nil && ctx.Err() == nil && !errors.As(err, &failure) && (o.transport == "auto" || o.transport == "") {
		c, err = connect(true)
	}
	if err != nil {
		u.RawQuery, u.ForceQuery = "", false
		return nil, fmt.Errorf("cannot use MCP server at %s: %w", u, err)
	}
	return c, nil
}

func initializeMCP(ctx context.Context, wire mcpWire, hasRoots bool) (mcpClient, error) {
	c := &mcpConnection{mcpWire: wire}
	caps := object{}
	if hasRoots {
		caps["roots"] = object{"listChanged": false}
	}
	var init struct{ ProtocolVersion string }
	err := c.rpc(ctx, "initialize", object{"protocolVersion": protocol, "capabilities": caps, "clientInfo": object{"name": "mcp2cli", "version": version}}, &init)
	if err == nil {
		switch init.ProtocolVersion {
		case protocol, "2025-06-18", "2025-03-26", "2024-11-05":
			h, _ := wire.(*mcpHTTP)
			if h != nil && h.legacy == nil {
				h.headers.Set("Mcp-Protocol-Version", init.ProtocolVersion)
			}
			err = c.rpc(ctx, "notifications/initialized", nil, nil)
			if err == nil && h != nil && h.legacy == nil && hasRoots {
				go h.listenForCallbacks()
			}
		default:
			err = errors.New("unsupported MCP protocol version")
		}
	}
	if err != nil {
		c.close()
		return nil, err
	}
	return c, nil
}

func (c *mcpConnection) rpc(ctx context.Context, method string, params, out any) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return err
	}
	msg := object{"jsonrpc": "2.0", "method": method}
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
	Error   *struct {
		Code    int
		Message string
	}
}

func (msg *mcpMessage) resultFor(id int) (json.RawMessage, error) {
	if msg.Method != "" || string(msg.ID) != strconv.Itoa(id) {
		return nil, nil
	}
	if msg.Error != nil {
		if msg.Error.Code == -32000 && msg.Error.Message == "Connection closed" {
			return nil, fmt.Errorf("Connection closed: %w", errMCPDisconnect)
		}
		return nil, fmt.Errorf("JSON-RPC error %d: %s", msg.Error.Code, msg.Error.Message)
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
