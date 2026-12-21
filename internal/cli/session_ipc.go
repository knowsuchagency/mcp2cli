package cli

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Version 3 forwards MCP methods and their original result objects instead of
// the presentation-specific operations used by the Python v2 daemon.
const sessionVersion = 3

const sessionIOTimeout = 5 * time.Second

type sessionEndpoint struct {
	Kind string `json:"kind"`
	Path string `json:"path,omitempty"`
	Host string `json:"host,omitempty"`
	Port int    `json:"port,omitempty"`
}

type sessionMeta struct {
	Version   int             `json:"v"`
	PID       int             `json:"pid"`
	Transport string          `json:"transport"`
	Created   float64         `json:"created_at"`
	Endpoint  sessionEndpoint `json:"endpoint"`
	Token     string          `json:"token"`
}

func listenSession(path string) (net.Listener, sessionEndpoint, error) {
	kind := strings.ToLower(strings.TrimSpace(os.Getenv("MCP2CLI_SESSION_TRANSPORT")))
	// sun_path includes the terminating NUL and has only 104 bytes on macOS.
	if kind == "unix" || (kind != "tcp" && runtime.GOOS != "windows" && len(path) < 104) {
		l, err := net.Listen("unix", path)
		return l, sessionEndpoint{Kind: "unix", Path: path}, err
	}
	lc := net.ListenConfig{Control: exclusiveSocketControl}
	l, err := lc.Listen(context.Background(), "tcp4", "127.0.0.1:0")
	if err != nil {
		return nil, sessionEndpoint{}, err
	}
	return l, sessionEndpoint{Kind: "tcp", Host: "127.0.0.1", Port: l.Addr().(*net.TCPAddr).Port}, nil
}

type sessionClient struct {
	name string
	meta sessionMeta
}

func connectSession(name string) (mcpClient, error) {
	base, err := sessionBase(name)
	if err != nil {
		return nil, err
	}
	m, err := readSession(base)
	if err != nil || m.Endpoint.Kind == "" {
		return nil, fmt.Errorf("session '%s' not found", name)
	}
	c := sessionClient{name, m}
	if m.Version != sessionVersion && c.alive() {
		return nil, fmt.Errorf("session '%s' was started by an older mcp2cli. Run --session-stop %s and start it again.", name, name)
	}
	return c, nil
}

// Connections last exactly one request. Closing a client must not terminate
// the daemon or the shared upstream MCP connection.
func (c sessionClient) close() {}

func (c sessionClient) alive() bool {
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	var reply struct{ Pong bool }
	return c.rpc(ctx, "ping", nil, &reply) == nil && reply.Pong
}

type sessionRequest struct {
	ID     json.RawMessage `json:"id"`
	Method string          `json:"method"`
	Params json.RawMessage `json:"params,omitempty"`
	Token  string          `json:"token"`
}

type sessionResponse struct {
	ID        json.RawMessage `json:"id"`
	Result    json.RawMessage `json:"result,omitempty"`
	Error     string          `json:"error,omitempty"`
	LoginHint string          `json:"loginHint,omitempty"`
}

func (c sessionClient) rpc(ctx context.Context, method string, params, out any) error {
	var response sessionResponse
	if err := c.exchange(ctx, method, params, &response); err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return fmt.Errorf("session '%s' is not reachable: %w", c.name, err)
	}
	if response.LoginHint != "" {
		return fmt.Errorf("%w. Run: %s", errLoginRequired, response.LoginHint)
	}
	if response.Error != "" {
		return errors.New(response.Error)
	}
	if out == nil {
		return nil
	}
	return decode(response.Result, out)
}

func (c sessionClient) exchange(ctx context.Context, method string, params any, response *sessionResponse) error {
	ep := c.meta.Endpoint
	var network, address string
	switch ep.Kind {
	case "tcp":
		if ep.Host != "127.0.0.1" || ep.Port < 1 || ep.Port > 65535 {
			return errors.New("invalid session address")
		}
		network, address = "tcp4", net.JoinHostPort(ep.Host, strconv.Itoa(ep.Port))
	case "unix":
		base, err := sessionBase(c.name)
		if err != nil || ep.Path != base+".sock" {
			return errors.New("invalid session socket")
		}
		network, address = "unix", ep.Path
	default:
		return errors.New("session has no endpoint")
	}
	d := net.Dialer{Timeout: sessionIOTimeout}
	conn, err := d.DialContext(ctx, network, address)
	if err != nil {
		return err
	}
	defer conn.Close()
	stop := context.AfterFunc(ctx, func() { conn.Close() })
	defer stop()
	// Bound connection and send, but a slow tool is allowed to run until
	// its caller cancels. Only probes and shutdown supply short deadlines.
	conn.SetWriteDeadline(time.Now().Add(sessionIOTimeout))
	if err := json.NewEncoder(conn).Encode(object{"id": 1, "method": method, "params": params, "token": c.meta.Token}); err != nil {
		return err
	}
	return json.NewDecoder(io.LimitReader(conn, maxBytes+1024)).Decode(response)
}

type sessionServer struct {
	client    mcpClient
	token     string
	loginHint string
	dispatch  sync.Mutex
}

func (s *sessionServer) serve(ctx context.Context, l net.Listener) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	stop := context.AfterFunc(ctx, func() { l.Close() })
	defer stop()
	var active sync.WaitGroup
	for {
		conn, err := l.Accept()
		if err != nil {
			if ctx.Err() == nil {
				cancel()
			} else {
				err = nil
			}
			active.Wait()
			return err
		}
		active.Add(1)
		go func() {
			defer active.Done()
			defer conn.Close()
			stop := context.AfterFunc(ctx, func() { conn.Close() })
			defer stop()
			conn.SetReadDeadline(time.Now().Add(sessionIOTimeout))
			var req sessionRequest
			if json.NewDecoder(io.LimitReader(conn, maxBytes)).Decode(&req) != nil {
				return
			}
			resp, shutdown := s.handle(ctx, req)
			conn.SetWriteDeadline(time.Now().Add(sessionIOTimeout))
			json.NewEncoder(conn).Encode(resp)
			if shutdown {
				cancel()
			}
		}()
	}
}

func (s *sessionServer) handle(ctx context.Context, r sessionRequest) (sessionResponse, bool) {
	resp := sessionResponse{ID: r.ID}
	if subtle.ConstantTimeCompare([]byte(r.Token), []byte(s.token)) != 1 {
		resp.Error = "unauthorized"
		return resp, false
	}
	switch r.Method {
	case "ping":
		resp.Result = json.RawMessage(`{"pong":true}`)
	case "shutdown":
		resp.Result = json.RawMessage(`{"ok":true}`)
		return resp, true
	case "tools/list", "tools/call", "resources/list", "resources/templates/list", "resources/read", "prompts/list", "prompts/get", "completion/complete":
		// A stateful MCP server may not support overlapping operations. Keep
		// health checks and shutdown independent of a blocked tool call.
		s.dispatch.Lock()
		defer s.dispatch.Unlock()
		if ctx.Err() != nil {
			resp.Error = ctx.Err().Error()
			break
		}
		var params any
		if len(r.Params) != 0 && string(r.Params) != "null" {
			params = r.Params
		}
		if err := s.client.rpc(ctx, r.Method, params, &resp.Result); err != nil {
			resp.Result = nil
			resp.Error = err.Error()
			if errors.Is(err, errLoginRequired) {
				resp.Error = errLoginRequired.Error()
				resp.LoginHint = s.loginHint
			}
		}
	default:
		resp.Error = "Unknown method: " + r.Method
	}
	return resp, false
}
