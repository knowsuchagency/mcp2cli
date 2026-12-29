package cli

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"os"
	"runtime/debug"
	"slices"
	"strings"

	"golang.org/x/term"
)

// Release wheels set this from project metadata with -ldflags -X.
var version = "4.7.0"

type options struct {
	endpoint, transport, protocol, search, order, schema                                      string
	spec, baseURL, graphql, stdio, fields, cacheKey                                           string
	sessionName, sessionStart, sessionStop, readResource, getPrompt, complete                 string
	oauthID, oauthSecret, oauthName, oauthScope, oauthRedirect, oauthFlow                     string
	loginEndpoint, loginID, loginSecret                                                       string
	authAction                                                                                authAction
	noninteractive                                                                            bool
	auth, env, roots, promptArgs, original                                                    []string
	top, ttl, head                                                                            int
	list, compact, verbose, json, pretty, raw, dryRun                                         bool
	refresh, toon, sessionList, listResources, listTemplates, listPrompts, oauth, oauthManual bool
	showHelp, showVersion, noStrictChoices                                                    bool
	baked                                                                                     object
}

func (o options) source() string {
	for _, v := range []string{o.endpoint, o.stdio, o.spec, o.graphql, o.sessionName} {
		if v != "" {
			return v
		}
	}
	return ""
}

func (o *options) flags() *flag.FlagSet {
	fs := flag.NewFlagSet("mcp2cli", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	multi := func(dst *[]string, name, desc string) {
		fs.Func(name, desc, func(value string) error { *dst = append(*dst, value); return nil })
	}
	fs.StringVar(&o.spec, "spec", "", "OpenAPI or Swagger `URL|FILE` (JSON/YAML)")
	fs.StringVar(&o.baseURL, "base-url", "", "Override the OpenAPI server `URL`")
	fs.StringVar(&o.graphql, "graphql", "", "GraphQL `URL`")
	fs.StringVar(&o.fields, "fields", "", "GraphQL selection `FIELDS`")
	fs.StringVar(&o.endpoint, "mcp", "", "MCP HTTP `URL` or env:NAME")
	fs.StringVar(&o.stdio, "mcp-stdio", "", "MCP stdio `COMMAND`")
	fs.StringVar(&o.transport, "transport", "auto", "MCP HTTP transport: auto, streamable, sse")
	fs.StringVar(&o.protocol, "protocol", "auto", "MCP protocol: auto, legacy, 2026-07-28")
	multi(&o.auth, "auth-header", "HTTP `NAME:VALUE` (repeatable; supports env:NAME or file:PATH)")
	multi(&o.env, "env", "Stdio `KEY=VALUE` (repeatable)")
	multi(&o.roots, "root", "Expose a filesystem `PATH|FILE_URI` (repeatable)")
	fs.StringVar(&o.complete, "complete", "", "Complete a prompt or URI template `REF:ARG=PREFIX`")
	fs.BoolVar(&o.listResources, "list-resources", false, "List resources")
	fs.BoolVar(&o.listTemplates, "list-resource-templates", false, "List resource templates")
	fs.StringVar(&o.readResource, "read-resource", "", "Read resource `URI`")
	fs.BoolVar(&o.listPrompts, "list-prompts", false, "List prompts")
	fs.StringVar(&o.getPrompt, "get-prompt", "", "Get prompt `NAME`")
	multi(&o.promptArgs, "prompt-arg", "Prompt `KEY=VALUE` (repeatable)")
	fs.StringVar(&o.sessionName, "session", "", "Reuse session `NAME`")
	fs.StringVar(&o.sessionStart, "session-start", "", "Start persistent session `NAME`")
	fs.StringVar(&o.sessionStop, "session-stop", "", "Stop session `NAME`")
	fs.BoolVar(&o.sessionList, "session-list", false, "List sessions")
	fs.BoolVar(&o.oauth, "oauth", false, "Enable OAuth")
	fs.StringVar(&o.oauthID, "oauth-client-id", "", "OAuth client ID (supports env: or file:)")
	fs.StringVar(&o.oauthSecret, "oauth-client-secret", "", "OAuth client secret (supports env: or file:)")
	fs.StringVar(&o.oauthName, "oauth-client-name", "mcp2cli", "Dynamic registration client name")
	fs.StringVar(&o.oauthScope, "oauth-scope", "", "Requested OAuth scopes")
	fs.StringVar(&o.oauthRedirect, "oauth-redirect-uri", "", "Override callback `URI`")
	fs.StringVar(&o.oauthFlow, "oauth-flow", "auto", "auto, authorization_code, client_credentials")
	fs.BoolVar(&o.oauthManual, "oauth-manual-callback", false, "Read redirect URL on stdin instead of opening a listener")
	o.authFlags(fs)
	fs.StringVar(&o.cacheKey, "cache-key", "", "Custom cache key")
	fs.IntVar(&o.ttl, "cache-ttl", 3600, "Cache lifetime in seconds")
	fs.BoolVar(&o.refresh, "refresh", false, "Ignore cached discovery data")
	fs.BoolVar(&o.noStrictChoices, "no-strict-choices", false, "Send values that are not among a flag's listed choices")
	fs.BoolVar(&o.list, "list", false, "List available commands")
	fs.StringVar(&o.search, "search", "", "Filter names and descriptions, ignoring case")
	fs.StringVar(&o.order, "sort", "", "usage, recent, default or alpha")
	fs.StringVar(&o.schema, "schema", "", "Print raw MCP definition of `TOOL`")
	fs.BoolVar(&o.dryRun, "dry-run", false, "Print the request a command would send, without sending it")
	fs.IntVar(&o.top, "top", math.MaxInt, "Show only the first `N` commands")
	fs.IntVar(&o.head, "head", math.MaxInt, "Limit arrays to `N` records")
	fs.BoolVar(&o.compact, "compact", false, "Show only command names")
	fs.BoolVar(&o.verbose, "verbose", false, "Show full descriptions")
	fs.BoolVar(&o.json, "json", false, "Emit JSON, including full MCP result envelopes")
	fs.BoolVar(&o.pretty, "pretty", false, "Indent JSON")
	fs.BoolVar(&o.raw, "raw", false, "Print unparsed responses")
	fs.BoolVar(&o.toon, "toon", false, "Encode JSON with @toon-format/cli")
	fs.BoolVar(&o.showVersion, "version", false, "Show version")
	fs.BoolVar(&o.showHelp, "help", false, "Show help")
	fs.BoolVar(&o.showHelp, "h", false, "Show help")
	return fs
}

func (o options) program() string {
	if s, _ := o.baked["prog"].(string); s != "" {
		return s
	}
	return "mcp2cli"
}
func (o options) usage() {
	fmt.Printf("usage: %s [options] [command [flags]]\n", o.program())
	if desc, _ := o.baked["description"].(string); desc != "" {
		fmt.Println(desc)
	}
	fs := o.flags()
	fs.VisitAll(func(f *flag.Flag) {
		if f.Name != "h" {
			value, desc := flag.UnquoteUsage(f)
			fmt.Printf("  %-35s %s\n", strings.TrimSpace("--"+f.Name+" "+value), desc)
		}
	})
	fmt.Println("\nUse COMMAND --help for typed flags, --req-json JSON or --stdin for request bodies.\nUse bake --help to save connections, then @NAME to run them.")
}

type cliUsageError struct{ error }

func usageError(format string, args ...any) error { return cliUsageError{fmt.Errorf(format, args...)} }
func parseOptions(args []string) (options, []string, error) {
	o := options{original: args}
	fs := o.flags()
	if err := fs.Parse(args); err != nil {
		return o, nil, usageError("%s", err)
	}
	if o.showHelp || o.showVersion {
		return o, fs.Args(), nil
	}
	sources := 0
	for _, v := range []string{o.endpoint, o.stdio, o.graphql, o.spec} {
		if v != "" {
			sources++
		}
	}
	if sources > 1 {
		return o, nil, errors.New("--spec, --mcp, --mcp-stdio, and --graphql are mutually exclusive")
	}
	if sources == 0 && !o.sessionList && o.sessionName == "" && o.sessionStop == "" {
		o.usage()
		return o, nil, errors.New("one of --spec, --mcp, --mcp-stdio, or --graphql is required")
	}
	if o.schema != "" && o.endpoint == "" && o.stdio == "" && o.sessionName == "" {
		return o, nil, errors.New("--schema is only supported for MCP sources (--mcp, --mcp-stdio, or --session)")
	}
	if o.dryRun && (o.authAction != "" || o.sessionList || o.sessionStart != "" || o.sessionStop != "" ||
		o.listResources || o.listTemplates || o.listPrompts) {
		return o, nil, usageError("--dry-run only applies to calling a command, --get-prompt, --read-resource and --complete")
	}
	if !slices.Contains([]string{"auto", "streamable", "sse"}, o.transport) {
		return o, nil, usageError("invalid --transport: choose auto, streamable or sse")
	}
	if !slices.Contains([]string{"auto", "legacy", modernProtocol}, o.protocol) {
		return o, nil, usageError("invalid --protocol: choose auto, legacy or " + modernProtocol)
	}
	if o.protocol == modernProtocol && o.transport == "sse" {
		return o, nil, usageError("--protocol " + modernProtocol + " needs streamable HTTP, not --transport sse")
	}
	if !slices.Contains([]string{"", "usage", "recent", "default", "alpha"}, o.order) {
		return o, nil, usageError("invalid --sort: choose usage, recent, default or alpha")
	}
	if !slices.Contains([]string{"auto", "authorization_code", "client_credentials"}, o.oauthFlow) {
		return o, nil, usageError("invalid --oauth-flow")
	}
	if err := normalizeMCPRoots(o.roots); err != nil {
		return o, nil, err
	}
	for _, pair := range o.env {
		if !strings.Contains(pair, "=") {
			return o, nil, errors.New("invalid env format: expected KEY=VALUE")
		}
	}
	for _, pair := range o.promptArgs {
		if !strings.Contains(pair, "=") {
			return o, nil, fmt.Errorf("invalid prompt-arg format: expected KEY=VALUE, got %q", pair)
		}
	}
	o.oauth = o.oauth || o.oauthID != "" || o.oauthSecret != ""
	if o.authAction != "" && !o.oauth {
		return o, nil, fmt.Errorf("--%s requires --oauth or --oauth-client-id", o.authAction)
	}
	if o.oauth {
		o.noninteractive = o.authAction != authLogin && !o.oauthManual &&
			(!term.IsTerminal(int(os.Stdin.Fd())) || !term.IsTerminal(int(os.Stderr.Fd())))
		// Keep references, not their resolved values, for any diagnostic.
		o.loginEndpoint, o.loginID, o.loginSecret = o.endpoint, o.oauthID, o.oauthSecret
	}
	o.list = o.list || o.search != ""
	refs := []*string{&o.endpoint, &o.oauthID}
	if !o.offlineAuth() {
		for _, pair := range o.auth {
			if _, _, err := authPair(pair); err != nil {
				return o, nil, err
			}
		}
		refs = append(refs, &o.oauthSecret)
	}
	for _, p := range refs {
		if *p != "" {
			v, err := resolve(*p)
			if err != nil {
				return o, nil, err
			}
			*p = v
		}
	}
	if o.oauth {
		if err := validateOAuth(o); err != nil {
			return o, nil, err
		}
	}
	return o, fs.Args(), nil
}

func run(args []string) error {
	if len(args) > 0 {
		switch args[0] {
		case "bake":
			return runBake(args[1:])
		case "__daemon":
			err := runDaemon()
			if errors.Is(err, errLoginRequired) {
				return errLoginRequired
			}
			return err
		}
	}
	args, baked, err := expandBaked(args)
	if err != nil {
		return err
	}
	o, rest, err := parseOptions(args)
	if err != nil {
		return err
	}
	o.baked = baked
	switch {
	case o.showVersion:
		fmt.Println("mcp2cli", version)
		return nil
	case o.showHelp:
		o.usage()
		return nil
	case o.authAction == authLogin:
		err = o.login()
	case o.offlineAuth():
		err = o.runOfflineAuth()
	case o.sessionList || o.sessionStart != "" || o.sessionStop != "":
		err = runSessions(o)
	case o.sessionName != "":
		err = runMCP(o, rest)
	case o.spec != "":
		err = runOpenAPI(o, rest)
	case o.graphql != "":
		err = runGraphQL(o, rest)
	default:
		err = runMCP(o, rest)
	}
	if errors.Is(err, errLoginRequired) && o.sessionName == "" {
		return fmt.Errorf("%w for %s. Run: %s", errLoginRequired, o.loginTarget(), o.loginHint())
	}
	return err
}

type mcpClient interface {
	rpc(context.Context, string, any, any) error
	close()
}

func discoverTools(ctx context.Context, c mcpClient) ([]tool, error) {
	tools := []tool{}
	seen := map[string]bool{}
	total := 0
	params := object{}
	for {
		var page struct {
			Tools      []tool
			NextCursor string
		}
		if err := c.rpc(ctx, "tools/list", params, &page); err != nil {
			return nil, err
		}
		if page.Tools == nil {
			return nil, errors.New("missing tools array")
		}
		for _, t := range page.Tools {
			total += len(t.raw)
			if total > maxBytes {
				return nil, errors.New("tool catalog too large")
			}
		}
		tools = append(tools, page.Tools...)
		if page.NextCursor == "" {
			return tools, nil
		}
		if seen[page.NextCursor] || len(seen) >= 1024 || len(page.NextCursor) > 8192 {
			return nil, errors.New("invalid or excessive pagination")
		}
		seen[page.NextCursor] = true
		params["cursor"] = page.NextCursor
	}
}

func runMCP(o options, args []string) error {
	ctx := context.Background()
	var c mcpClient
	connect := func() error {
		if c != nil {
			return nil
		}
		var err error
		if o.sessionName != "" {
			c, err = connectSession(o.sessionName)
		} else {
			c, err = connectMCP(ctx, o)
		}
		return err
	}
	defer func() {
		if c != nil {
			c.close()
		}
	}()
	if o.listResources || o.listTemplates || o.readResource != "" || o.getPrompt != "" || o.listPrompts || o.complete != "" {
		if o.dryRun {
			return o.showAction()
		}
		if err := connect(); err != nil {
			return err
		}
		return runActions(ctx, o, c)
	}
	var tools []tool
	if o.sessionName != "" || o.list || !o.loadCache("tools", &tools) || tools == nil {
		if err := connect(); err != nil {
			return err
		}
		var err error
		tools, err = discoverTools(ctx, c)
		if err != nil {
			return err
		}
		if o.sessionName == "" {
			o.saveCache("tools", tools)
		}
	}
	assignAliases(tools)
	tools = slices.DeleteFunc(tools, func(t tool) bool { return !o.allowed(t.alias, "") })
	if o.schema == "" && (len(args) == 0 || o.list) {
		rows := make([]object, 0, len(tools))
		for _, t := range tools {
			row := object{"name": t.alias, "description": t.Description, "toolName": t.Name}
			if o.json && !o.compact {
				params, err := t.parameters()
				if err != nil {
					return err
				}
				row["parameters"] = params
			}
			rows = append(rows, row)
		}
		return o.listRows(rows)
	}
	query := o.schema
	if query == "" {
		query = args[0]
	}
	idx := slices.IndexFunc(tools, func(t tool) bool { return t.alias == query })
	if idx < 0 || o.schema != "" {
		if exact := slices.IndexFunc(tools, func(t tool) bool { return t.Name == query }); exact >= 0 {
			idx = exact
		}
	}
	if idx < 0 {
		return fmt.Errorf("no tool named '%s'; use --list", query)
	}
	t := tools[idx]
	if o.schema != "" {
		return o.emit(t.raw)
	}
	params, err := t.parameters()
	if err != nil {
		return err
	}
	flags := args[1:]
	if slices.Contains(flags, "--schema") && !hasParam(params, "schema") {
		return o.emit(t.raw)
	}
	if slices.Contains(flags, "--help") || slices.Contains(flags, "-h") {
		o.help(t, params, jsonBodyHelp(len(params) > 0))
		return nil
	}
	if o.noStrictChoices {
		allowUnlisted(params)
	}
	values, err := arguments(params, flags)
	if err != nil {
		return err
	}
	if o.dryRun {
		return o.showCall("tools/call", t.Name, values)
	}
	if err := connect(); err != nil {
		return err
	}
	// A new connection doesn't know the tools of a cached list.
	if m, ok := c.(*mcpConnection); ok && m.sendsParamHeaders() {
		if err := m.recordTool(t); err != nil {
			return fmt.Errorf("cannot call tool %q: %w", t.Name, err)
		}
	}
	var result object
	if err := c.rpc(ctx, "tools/call", object{"name": t.Name, "arguments": values}, &result); err != nil {
		return err
	}
	if err := o.output(result); err != nil {
		return err
	}
	o.record(t.Name)
	return nil
}

// Main runs the command and exits with its CLI status on failure.
func Main() {
	if err := run(os.Args[1:]); err != nil {
		if err != toolError && !errors.Is(err, errGrantAbsent) {
			fmt.Fprintln(os.Stderr, "Error:", termSafe(err.Error()))
		}
		if errors.Is(err, errLoginRequired) || errors.Is(err, errGrantAbsent) {
			os.Exit(3)
		}
		if os.Getenv("MCP2CLI_DEBUG") != "" {
			fmt.Fprintln(os.Stderr, "Traceback (Go):")
			debug.PrintStack()
		}
		var badUsage cliUsageError
		if errors.As(err, &badUsage) {
			os.Exit(2)
		}
		os.Exit(1)
	}
}
