package cli

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"
)

var bakeName = regexp.MustCompile(`^[a-z][a-z0-9-]*$`)

// Keep unknown fields when updating files shared with the Python CLI.
type bakedTools map[string]object

func loadBaked() bakedTools {
	data, err := readPrivate(filepath.Join(configDir(), "baked.json"))
	var tools bakedTools
	if err != nil || json.Unmarshal(data, &tools) != nil || tools == nil {
		return bakedTools{}
	}
	return tools
}

func (tools bakedTools) save() error {
	data, err := json.MarshalIndent(tools, "", "  ")
	if err != nil {
		return err
	}
	return writePrivate(filepath.Join(configDir(), "baked.json"), append(data, '\n'))
}

func expandBaked(args []string) ([]string, object, error) {
	if len(args) == 0 || !strings.HasPrefix(args[0], "@") {
		return args, nil, nil
	}
	name := args[0][1:]
	cfg := loadBaked()[name]
	if cfg == nil {
		return nil, nil, fmt.Errorf("no baked tool named '%s'", name)
	}
	cfg["prog"] = name
	source, ok := cfg["source"].(string)
	if !ok {
		return nil, nil, fmt.Errorf("missing source for baked tool '%s'", name)
	}
	kind, _ := cfg["source_type"].(string)
	switch kind {
	case "":
		kind = "spec"
	case "spec", "mcp", "mcp_stdio", "graphql":
	default:
		return nil, nil, fmt.Errorf("invalid source type for baked tool '%s'", name)
	}
	argv := []string{"--" + strings.ReplaceAll(kind, "_", "-"), source}
	add := func(key, defaultValue string) {
		if value, _ := cfg[key].(string); value != "" && value != defaultValue {
			argv = append(argv, "--"+strings.ReplaceAll(key, "_", "-"), value)
		}
	}
	add("base_url", "")
	if err := bakedHeaders(cfg, func(pair []any, key, value string) {
		argv = append(argv, "--auth-header", key+":"+value)
	}); err != nil {
		return nil, nil, err
	}
	env, _ := cfg["env_vars"].(object)
	// The discovery cache is keyed by these options, so keep their order stable.
	for _, k := range slices.Sorted(maps.Keys(env)) {
		argv = append(argv, "--env", fmt.Sprintf("%s=%v", k, env[k]))
	}
	if ttl, ok := cfg["cache_ttl"].(float64); ok {
		argv = append(argv, "--cache-ttl", strconv.FormatFloat(ttl, 'f', -1, 64))
	}
	add("transport", "auto")
	add("protocol", "auto")
	if cfg["no_strict_choices"] == true {
		argv = append(argv, "--no-strict-choices")
	}
	if cfg["oauth"] == true {
		argv = append(argv, "--oauth")
	}
	add("oauth_client_id", "")
	add("oauth_client_secret", "")
	add("oauth_client_name", "mcp2cli")
	add("oauth_scope", "")
	add("oauth_redirect_uri", "")
	add("oauth_flow", "auto")
	if cfg["oauth_manual_callback"] == true {
		argv = append(argv, "--oauth-manual-callback")
	}
	// User-provided options go last so explicit overrides take precedence.
	expanded := append(slices.Clip(argv), args[1:]...)
	return expanded, cfg, keepBakedSource(name, argv, expanded)
}

// A baked tool always uses its saved source. Parsing covers every spelling of a
// flag, and leaves malformed options to parseOptions.
func keepBakedSource(name string, saved, expanded []string) error {
	var want, got options
	_ = want.flags().Parse(saved)
	_ = got.flags().Parse(expanded)
	if got.spec != want.spec || got.endpoint != want.endpoint || got.stdio != want.stdio || got.graphql != want.graphql {
		return usageError("@%s always uses its saved source. Use 'mcp2cli bake create' to save a second tool for another one.", name)
	}
	credentials := len(want.auth) > 0 || len(want.env) > 0 || want.oauth || want.oauthID != "" || want.oauthSecret != ""
	if credentials && got.baseURL != want.baseURL {
		return usageError("@%s was saved with credentials, so its base URL is fixed. Use 'mcp2cli bake create' to save a second tool for another one.", name)
	}
	return nil
}

func bakedHeaders(cfg object, visit func([]any, string, string)) error {
	if cfg["auth_headers"] == nil {
		return nil
	}
	headers, ok := cfg["auth_headers"].([]any)
	if !ok {
		return errors.New("invalid baked auth headers")
	}
	for _, entry := range headers {
		pair, _ := entry.([]any)
		if len(pair) != 2 {
			return errors.New("invalid baked auth header")
		}
		key, keyOK := pair[0].(string)
		value, valueOK := pair[1].(string)
		if !keyOK || !valueOK {
			return errors.New("invalid baked auth header")
		}
		visit(pair, key, value)
	}
	return nil
}

func maskBakedSecret(value string) string {
	if strings.HasPrefix(value, "env:") || strings.HasPrefix(value, "file:") {
		return value
	}
	count := 0
	for i := range value {
		if count == 4 {
			return value[:i] + "****"
		}
		count++
	}
	return "****"
}

// Redact only the in-memory copy loaded for show, never the stored credentials.
func showBaked(cfg object) error {
	if err := bakedHeaders(cfg, func(pair []any, _, value string) {
		pair[1] = maskBakedSecret(value)
	}); err != nil {
		return err
	}
	if secret, _ := cfg["oauth_client_secret"].(string); secret != "" {
		cfg["oauth_client_secret"] = maskBakedSecret(secret)
	} else if cfg["oauth_client_secret"] != nil && cfg["oauth_client_secret"] != "" {
		return errors.New("invalid baked OAuth client secret")
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", "  ")
	return enc.Encode(cfg)
}

func listBaked(tools bakedTools) {
	if len(tools) == 0 {
		fmt.Println("No baked tools.")
		return
	}
	names := make([]string, 0, len(tools))
	for name := range tools {
		names = append(names, name)
	}
	sort.Strings(names)
	const format = "%-20s %-10s %-50s\n"
	fmt.Printf(format, "Name", "Type", "Source")
	fmt.Println(strings.Repeat("-", 80))
	for _, name := range names {
		cfg := tools[name]
		kind, ok := cfg["source_type"].(string)
		if !ok {
			kind = "?"
		}
		source, ok := cfg["source"].(string)
		if !ok {
			source = "?"
		}
		if utf8.RuneCountInString(source) > 48 {
			source = fmt.Sprintf("%.45s...", source)
		}
		fmt.Printf(format, name, kind, source)
	}
}

const bakeUsage = `Usage: mcp2cli bake <command> [options]

Commands:
  create    Save connection settings as a named baked tool
  list      List all baked tools
  show      Show config for a baked tool (secrets masked)
  remove    Delete a baked tool
  update    Update settings on an existing baked tool
  install   Create a ~/.local/bin wrapper script

Run 'mcp2cli bake <command> --help' for command-specific help.`

func runBake(args []string) error {
	if len(args) == 0 || args[0] == "-h" || args[0] == "--help" {
		fmt.Println(bakeUsage)
		if len(args) == 0 {
			return errors.New("missing bake command")
		}
		return nil
	}
	cmd := args[0]
	switch cmd {
	case "list":
		listBaked(loadBaked())
		return nil
	case "create", "update", "show", "remove", "install":
	default:
		return fmt.Errorf("Unknown bake subcommand: %s", cmd)
	}
	fs := flag.NewFlagSet("mcp2cli bake "+cmd, flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	fs.Usage = func() {}
	changes := object{}
	var force bool
	var dir string
	if cmd == "install" {
		fs.StringVar(&dir, "dir", "", "Directory to install wrapper into (default: ~/.local/bin)")
	}
	if cmd == "create" || cmd == "update" {
		registerBakeFlags(fs, changes, cmd == "create", &force)
	}
	var name string
	hasName := false
	// FlagSet stops at the first positional. Allow options on both sides of name.
	for rest := args[1:]; len(rest) > 0; {
		if err := fs.Parse(rest); err != nil {
			if errors.Is(err, flag.ErrHelp) {
				fmt.Printf("usage: %s name [options]\n  -h, --help\tshow this help message and exit\n", fs.Name())
				var help strings.Builder
				fs.SetOutput(&help)
				fs.PrintDefaults()
				fmt.Print(strings.ReplaceAll(help.String(), "  -", "  --"))
				return nil
			}
			return usageError("%s: %v", fs.Name(), err)
		}
		if fs.NArg() == 0 {
			break
		}
		if hasName {
			return usageError("%s: unexpected argument %s", fs.Name(), fs.Arg(0))
		}
		name, hasName = fs.Arg(0), true
		rest = fs.Args()[1:]
	}
	if !hasName {
		return usageError("%s: the following arguments are required: name", fs.Name())
	}
	if !bakeName.MatchString(name) {
		return fmt.Errorf("invalid name '%s' — must match [a-z][a-z0-9-]*", name)
	}
	tools := loadBaked()
	cfg := tools[name]
	if cmd != "create" && cfg == nil {
		return fmt.Errorf("no baked tool named '%s'", name)
	}
	switch cmd {
	case "create":
		for _, kind := range []string{"spec", "mcp", "mcp_stdio", "graphql"} {
			if source, ok := changes[kind]; ok {
				if changes["source_type"] != nil {
					return errors.New("--spec, --mcp, --mcp-stdio, and --graphql are mutually exclusive.")
				}
				changes["source_type"], changes["source"] = kind, source
				delete(changes, kind)
			}
		}
		if changes["source_type"] == nil {
			return errors.New("one of --spec, --mcp, --mcp-stdio, or --graphql is required.")
		}
		anchorPaths(changes)
		if cfg != nil && !force {
			return fmt.Errorf("'%s' already exists. Use --force to overwrite.", name)
		}
		if path, ok := cfg["wrapper_path"].(string); ok {
			changes["wrapper_path"] = path
		}
		tools[name] = changes
	case "update":
		for k, v := range changes {
			cfg[k] = v
		}
	case "show":
		return showBaked(cfg)
	case "remove":
		delete(tools, name)
	case "install":
		return tools.installWrapper(name, dir)
	}
	if err := tools.save(); err != nil {
		return err
	}
	if cmd == "remove" {
		removeBakedWrapper(name, cfg)
	}
	fmt.Printf("Baked tool '%s' %sd.\n", name, cmd)
	return nil
}

// anchorPaths makes the file paths in a new config absolute, since the tool can
// run in any directory. The files are not read here.
func anchorPaths(cfg object) {
	abs := func(path string) string {
		// A path from the root needs no working directory, on Windows too.
		if path == "" || os.IsPathSeparator(path[0]) {
			return path
		}
		if full, err := filepath.Abs(path); err == nil {
			return full
		}
		return path
	}
	ref := func(value string) string {
		if path, ok := strings.CutPrefix(value, "file:"); ok {
			return "file:" + abs(path)
		}
		return value
	}
	if source, _ := cfg["source"].(string); cfg["source_type"] == "spec" {
		if !isRemoteSpec(source) {
			cfg["source"] = abs(source)
		}
	} else if cfg["source_type"] == "mcp" {
		cfg["source"] = ref(source)
	}
	for _, key := range []string{"oauth_client_id", "oauth_client_secret"} {
		if value, ok := cfg[key].(string); ok {
			cfg[key] = ref(value)
		}
	}
	headers, _ := cfg["auth_headers"].([][2]string)
	for i := range headers {
		headers[i][1] = ref(headers[i][1])
	}
}

func registerBakeFlags(fs *flag.FlagSet, cfg object, create bool, force *bool) {
	// Do not resolve env: or file: references until the baked tool is invoked.
	text := func(key, help string, choices ...string) {
		fs.Func(strings.ReplaceAll(key, "_", "-"), help, func(value string) error {
			if len(choices) != 0 && !slices.Contains(choices, value) {
				return fmt.Errorf("choose from %s", strings.Join(choices, ", "))
			}
			cfg[key] = value
			return nil
		})
	}
	text("base_url", "API base URL")
	text("description", "Description for the baked tool")
	text("transport", "MCP transport: auto, sse, streamable", "auto", "sse", "streamable")
	text("protocol", "MCP protocol: auto, legacy, 2026-07-28", "auto", "legacy", modernProtocol)
	fs.Func("cache-ttl", "Cache TTL in seconds", func(value string) error {
		ttl, err := strconv.Atoi(value)
		if err != nil {
			return err
		}
		cfg["cache_ttl"] = ttl
		return nil
	})
	for _, key := range []string{"include", "exclude", "methods"} {
		fs.Func(key, "Comma-separated "+key+" filter", func(value string) error {
			items := []string{}
			for _, item := range strings.Split(value, ",") {
				if item = strings.TrimSpace(item); item != "" {
					if key == "methods" {
						item = strings.ToUpper(item)
					}
					items = append(items, item)
				}
			}
			cfg[key] = items
			return nil
		})
	}
	fs.BoolFunc("no-strict-choices", "Send values that are not among a flag's listed choices", func(value string) error {
		enabled, err := strconv.ParseBool(value)
		cfg["no_strict_choices"] = enabled
		return err
	})
	if !create {
		return
	}
	cfg["base_url"], cfg["description"], cfg["transport"], cfg["cache_ttl"] = nil, "", "auto", 3600
	cfg["include"], cfg["exclude"], cfg["methods"] = []string{}, []string{}, []string{}
	cfg["oauth_client_id"], cfg["oauth_client_secret"], cfg["oauth_scope"], cfg["oauth_redirect_uri"] = nil, nil, nil, nil
	cfg["oauth_client_name"], cfg["oauth_flow"] = "mcp2cli", "auto"
	cfg["oauth"], cfg["oauth_manual_callback"] = false, false
	text("spec", "OpenAPI spec URL or path")
	text("mcp", "MCP server URL")
	text("mcp_stdio", "MCP stdio command")
	text("graphql", "GraphQL endpoint URL")
	text("oauth_client_id", "OAuth client ID")
	text("oauth_client_secret", "OAuth client secret")
	text("oauth_client_name", "OAuth client name")
	text("oauth_scope", "OAuth scope")
	text("oauth_redirect_uri", "OAuth redirect URI")
	text("oauth_flow", "OAuth flow: auto, authorization_code, client_credentials", "auto", "authorization_code", "client_credentials")
	for _, key := range []string{"oauth", "oauth_manual_callback"} {
		fs.BoolFunc(strings.ReplaceAll(key, "_", "-"), "Enable "+strings.ReplaceAll(key, "_", " "), func(value string) error {
			enabled, err := strconv.ParseBool(value)
			cfg[key] = enabled
			return err
		})
	}
	fs.BoolVar(force, "force", false, "Overwrite existing")
	headers := [][2]string{}
	env := map[string]string{}
	cfg["auth_headers"], cfg["env_vars"] = headers, env
	fs.Func("auth-header", "Authentication header (NAME:VALUE)", func(value string) error {
		key, val, ok := strings.Cut(value, ":")
		if !ok {
			return errors.New("invalid auth header format")
		}
		headers = append(headers, [2]string{strings.TrimSpace(key), strings.TrimSpace(val)})
		cfg["auth_headers"] = headers
		return nil
	})
	fs.Func("env", "Environment variable (KEY=VALUE)", func(value string) error {
		key, val, ok := strings.Cut(value, "=")
		if !ok {
			return errors.New("invalid env format")
		}
		env[strings.TrimSpace(key)] = strings.TrimSpace(val)
		return nil
	})
}
