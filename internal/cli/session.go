package cli

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unicode"
)

func sessionBase(name string) (string, error) {
	// Every session file must be a direct child of sessions/, including on
	// Windows where a colon can select an alternate data stream.
	if !filepath.IsLocal(name) || name == "." || strings.ContainsAny(name, `/\:`) || strings.IndexFunc(name, unicode.IsControl) >= 0 {
		return "", fmt.Errorf("invalid session name %q", name)
	}
	return filepath.Abs(filepath.Join(cacheDir(), "sessions", name))
}

func readSession(base string) (sessionMeta, error) {
	var meta sessionMeta
	f, err := openPrivate(base + ".json")
	if err != nil {
		return meta, err
	}
	defer f.Close()
	err = json.NewDecoder(io.LimitReader(f, maxBytes)).Decode(&meta)
	return meta, err
}

func listSessions() error {
	entries, err := os.ReadDir(filepath.Join(cacheDir(), "sessions"))
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	found := false
	for _, entry := range entries {
		if !entry.Type().IsRegular() || !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		name := strings.TrimSuffix(entry.Name(), ".json")
		base, err := sessionBase(name)
		if err != nil {
			continue
		}
		meta, err := readSession(base)
		if err != nil {
			continue
		}
		c := sessionClient{name, meta}
		status := "dead"
		if c.alive() {
			status = "alive"
		}
		pid := "?"
		if meta.PID > 0 {
			pid = fmt.Sprint(meta.PID)
		}
		fmt.Printf("  %-20s %-8s %s  PID=%s\n", name, meta.Transport, status, pid)
		found = true
	}
	if !found {
		fmt.Println("No active sessions.")
	}
	return nil
}

func runSessions(o options) error {
	if o.sessionList {
		return listSessions()
	}
	name := o.sessionStop
	if name == "" {
		if o.endpoint == "" && o.stdio == "" {
			return errors.New("--session-start requires --mcp or --mcp-stdio")
		}
		name = o.sessionStart
	}
	base, err := sessionBase(name)
	if err != nil {
		return err
	}
	dir := filepath.Dir(base)
	if err = os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	info, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return fmt.Errorf("invalid session directory %q", dir)
	}
	if err = secureSessionDir(dir, info); err != nil {
		return err
	}
	unlock, err := lockSession(base + ".lock")
	if err != nil {
		return fmt.Errorf("cannot lock session '%s': %w", name, err)
	}
	defer unlock()
	meta, err := readSession(base)
	if err == nil {
		c := sessionClient{name, meta}
		if c.alive() {
			if o.sessionStop == "" {
				return fmt.Errorf("Session '%s' is already running (PID %d)", name, meta.PID)
			}
			if err := c.shutdown(base); err != nil {
				return err
			}
		}
	} else if errors.Is(err, os.ErrPermission) {
		return err
	}
	// A stale PID may have been reused. Clean up only this name's files;
	// never signal a process identified by cached metadata.
	for _, ext := range []string{".json", ".sock", ".log"} {
		path := base + ext
		err := os.Remove(path)
		// Windows may still hold the log handles for a few milliseconds
		// between the daemon removing its metadata and exiting.
		if ext == ".log" && err != nil && !os.IsNotExist(err) {
			for deadline := time.Now().Add(time.Second); sharingViolation(err) && time.Now().Before(deadline); {
				time.Sleep(25 * time.Millisecond)
				err = os.Remove(path)
			}
		}
		if err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	if o.sessionStop != "" {
		fmt.Printf("Session '%s' stopped.\n", name)
		return nil
	}
	return startSession(o, base)
}

func (c sessionClient) shutdown(base string) error {
	ctx, cancel := context.WithTimeout(context.Background(), sessionIOTimeout)
	defer cancel()
	var reply struct{ OK bool }
	if err := c.rpc(ctx, "shutdown", nil, &reply); err != nil {
		return err
	}
	if !reply.OK {
		return errors.New("session daemon refused shutdown")
	}
	for {
		if _, err := os.Stat(base + ".json"); os.IsNotExist(err) {
			return nil
		} else if err != nil {
			return err
		}
		select {
		case <-ctx.Done():
			if !c.alive() {
				return nil
			}
			return errors.New("session daemon did not stop in time")
		case <-time.After(25 * time.Millisecond):
		}
	}
}

func startSession(o options, base string) error {
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	config, err := json.Marshal(o.original)
	if err != nil {
		return err
	}
	log, err := os.OpenFile(base+".log", os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	cmd := exec.Command(exe, "__daemon")
	cmd.SysProcAttr = sessionProcessAttrs
	// os/exec copies this reader into a private pipe asynchronously. Neither
	// secrets nor the original command line appear in the daemon's argv.
	cmd.Stdin = bytes.NewReader(config)
	cmd.Stdout, cmd.Stderr = log, log
	err = cmd.Start()
	log.Close()
	if err != nil {
		return err
	}
	exited := make(chan int, 1)
	go func() { cmd.Wait(); exited <- cmd.ProcessState.ExitCode() }()
	ticker := time.NewTicker(50 * time.Millisecond)
	defer ticker.Stop()
	deadline := time.NewTimer(15 * time.Second)
	defer deadline.Stop()
	for {
		select {
		case <-ticker.C:
			if m, err := readSession(base); err == nil && m.PID == cmd.Process.Pid && m.Endpoint.Kind != "" {
				fmt.Printf("Session '%s' started (PID %d)\n", o.sessionStart, m.PID)
				return nil
			}
		case code := <-exited:
			if code == 3 {
				return errLoginRequired
			}
			return fmt.Errorf("session daemon exited with code %d", code)
		case <-deadline.C:
			cmd.Process.Kill()
			<-exited
			return errors.New("session daemon did not start in time")
		}
	}
}

func runDaemon() error {
	var args []string
	if err := json.NewDecoder(io.LimitReader(os.Stdin, maxBytes)).Decode(&args); err != nil {
		return err
	}
	o, _, err := parseOptions(args)
	if err != nil {
		return err
	}
	base, err := sessionBase(o.sessionStart)
	if err != nil {
		return err
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	client, err := connectMCP(ctx, o)
	if err != nil {
		return err
	}
	// Remove metadata last so --session-stop waits for the server to close.
	publishedToken := ""
	defer func() {
		client.close()
		if publishedToken != "" {
			// A replacement daemon may have started while the old connection
			// was closing after SIGTERM. Never unlink its publication.
			if m, err := readSession(base); err == nil && m.Token == publishedToken {
				os.Remove(base + ".json")
			}
		}
	}()
	l, ep, err := listenSession(base + ".sock")
	if err != nil {
		return err
	}
	defer l.Close()
	var secret [16]byte
	if _, err = rand.Read(secret[:]); err != nil {
		return err
	}
	meta := sessionMeta{Version: sessionVersion, PID: os.Getpid(), Transport: "http", Created: float64(time.Now().UnixMilli()) / 1000, Endpoint: ep, Token: hex.EncodeToString(secret[:])}
	if o.stdio != "" {
		meta.Transport = "stdio"
	}
	data, err := json.Marshal(meta)
	if err != nil {
		return err
	}
	if err = writePrivate(base+".json", data); err != nil {
		return err
	}
	publishedToken = meta.Token
	s := sessionServer{client: client, token: meta.Token, loginHint: o.loginHint()}
	return s.serve(ctx, l)
}
