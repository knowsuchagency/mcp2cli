package cli

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"sync"
	"time"
)

// Split without invoking a shell. Like Python's shlex.split(comments=False),
// preserve #, empty quoted arguments and backslashes inside single quotes.
// The non-POSIX variant keeps Windows paths intact and only strips outer quotes.
func splitMCPCommand(command string, windows bool) ([]string, error) {
	var args []string
	var word strings.Builder
	var quote byte
	started := false
	finish := func() {
		args = append(args, word.String())
		word.Reset()
		started = false
	}
	for i := 0; i < len(command); i++ {
		ch := command[i]
		switch {
		case quote == 0 && strings.IndexByte(" \t\r\n", ch) >= 0:
			if started {
				finish()
			}
		case ch == quote && quote != 0:
			quote = 0
			if windows {
				finish()
			}
		case quote == 0 && (ch == '\'' || ch == '"') && (!windows || !started):
			quote, started = ch, true
		case !windows && ch == '\\' && quote != '\'':
			i++
			if i == len(command) {
				return nil, errors.New("no escaped character in --mcp-stdio")
			}
			if quote == '"' && command[i] != '"' && command[i] != '\\' {
				word.WriteByte('\\')
			}
			word.WriteByte(command[i])
			started = true
		default:
			word.WriteByte(ch)
			started = true
		}
	}
	if quote != 0 {
		return nil, errors.New("no closing quotation in --mcp-stdio")
	}
	if started {
		finish()
	}
	if len(args) == 0 || args[0] == "" {
		return nil, errors.New("--mcp-stdio requires a command")
	}
	return args, nil
}

type mcpProcess struct {
	mcpInbox
	stdin   io.WriteCloser
	stdout  io.ReadCloser
	writeMu sync.Mutex
	cancel  context.CancelFunc
	done    chan struct{}
}

// Some servers print a banner or log lines to stdout between their messages.
// Anything that may be the awaited response still counts as a message, so that
// a bad one is reported instead of leaving the call waiting for another.
func isMCPLine(line []byte) bool {
	var msg struct{ JSONRPC, ID, Result, Error json.RawMessage }
	if json.Unmarshal(line, &msg) == nil {
		return msg.JSONRPC != nil || msg.ID != nil && (msg.Result != nil || msg.Error != nil)
	}
	if json.Valid(line) {
		return true
	}
	// A broken object, or a message with other text or a BOM in front of it.
	rest, brace := bytes.CutPrefix(line, []byte("{"))
	return brace && bytes.HasPrefix(bytes.TrimSpace(rest), []byte(`"`)) ||
		bytes.Contains(line, []byte(`"jsonrpc"`))
}

func startMCPProcess(ctx context.Context, o options, roots []object) (*mcpProcess, error) {
	args, err := splitMCPCommand(o.stdio, runtime.GOOS == "windows")
	if err != nil {
		return nil, err
	}
	env := os.Environ()
	for _, pair := range o.env {
		key, value, ok := strings.Cut(pair, "=")
		key = strings.TrimSpace(key)
		if !ok || key == "" {
			return nil, errors.New("invalid env format: expected KEY=VALUE")
		}
		env = append(env, key+"="+strings.TrimSpace(value))
	}
	life, cancel := context.WithCancel(ctx)
	cmd := exec.CommandContext(life, args[0], args[1:]...)
	cmd.Env, cmd.Stderr = env, os.Stderr
	in, err := cmd.StdinPipe()
	if err != nil {
		cancel()
		return nil, err
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		cancel()
		in.Close()
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		cancel()
		in.Close()
		out.Close()
		return nil, fmt.Errorf("cannot start MCP server: %w", err)
	}
	p := &mcpProcess{stdin: in, stdout: out, cancel: cancel, done: make(chan struct{})}
	p.messages = make(chan *mcpMessage, 1)
	p.mcpCallbacks = mcpCallbacks{roots: roots, send: p.write}
	go func() {
		defer close(p.done)
		scan := bufio.NewScanner(out)
		scan.Buffer(nil, maxBytes)
		p.listen(life, func() ([]byte, error) {
			for scan.Scan() {
				line := bytes.TrimSpace(scan.Bytes())
				if len(line) == 0 {
					continue
				}
				if isMCPLine(line) {
					return line, nil
				}
				// Show it like the rest of the server's log output.
				fmt.Fprintln(os.Stderr, termSafe(string(line)))
			}
			if scan.Err() != nil {
				return nil, fmt.Errorf("%w: %v", errMCPDisconnect, scan.Err())
			}
			return nil, io.EOF
		})
		cmd.Wait()
	}()
	return p, nil
}

func (p *mcpProcess) write(ctx context.Context, data []byte) error {
	// A blocked pipe write cannot be resumed safely after cancellation: a
	// partial JSON line would corrupt the next request on the same connection.
	stop := context.AfterFunc(ctx, p.cancel)
	defer stop()
	p.writeMu.Lock()
	defer p.writeMu.Unlock()
	if err := ctx.Err(); err != nil {
		return err
	}
	if _, err := p.stdin.Write(append(data, '\n')); err != nil {
		return fmt.Errorf("%w: %v", errMCPDisconnect, err)
	}
	return nil
}

func (p *mcpProcess) close() {
	p.stdin.Close()
	select {
	case <-p.done:
	case <-time.After(time.Second):
		p.cancel()
		p.stdout.Close()
		<-p.done
	}
	p.cancel()
}
