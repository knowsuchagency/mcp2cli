package cli

import (
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

const (
	apiMultipart = "multipart/form-data"
	apiForm      = "application/x-www-form-urlencoded"
	apiPlainJSON = "application/json"
	// Not an OpenAPI style: the parameter is sent as one JSON document.
	apiJSONStyle = "json"
)

type apiStyle struct {
	style   string
	explode bool
}

type apiCommand struct {
	name, desc, method, path, media string
	hasBody                         bool
	rawBody                         bool // The body is not JSON or a form: --stdin is sent as it is.
	params                          []parameter
	styles                          []apiStyle
	partMedia                       map[string]string // Content-Type an encoding gives a multipart field.
}

type apiOperation struct {
	name, method, path string
	shared             []any
	details            *apiObject
	servers            []any // The operation's own, else those of its path.
}

func apiOperations(root *apiObject) []apiOperation {
	paths := root.child("paths")
	var ops []apiOperation
	natural := map[string]bool{}
	for _, path := range paths.keys {
		item := paths.child(path)
		for _, method := range item.keys {
			switch method {
			case "get", "post", "put", "delete", "patch":
			default:
				continue
			}
			op, ok := item.data[method].(*apiObject)
			if !ok {
				continue
			}
			name := kebab(op.text("operationId"))
			if name == "" {
				name = method
				slug := strings.NewReplacer("/", "-", "{", "", "}", "").Replace(strings.Trim(path, "/"))
				if slug != "" {
					name += "-" + slug
				}
			}
			natural[name] = true
			servers := op.array("servers")
			if len(servers) == 0 {
				servers = item.array("servers")
			}
			ops = append(ops, apiOperation{name, method, path, item.array("parameters"), op, servers})
		}
	}
	used := map[string]bool{}
	for i := range ops {
		op := &ops[i]
		if used[op.name] {
			stem := op.name + "-" + op.method
			op.name = stem
			for n := 2; natural[op.name] || used[op.name]; n++ {
				op.name = stem + "-" + strconv.Itoa(n)
			}
		}
		used[op.name] = true
	}
	return ops
}

func (op apiOperation) mergedParams() []*apiObject {
	var params []*apiObject
	index := map[[2]string]int{}
	for _, group := range [][]any{op.shared, op.details.array("parameters")} {
		for _, raw := range group {
			p := asAPI(raw)
			name := p.text("name")
			if name == "" {
				continue
			}
			key := [2]string{name, apiLocation(p)}
			if i, ok := index[key]; ok {
				params[i] = p
			} else {
				index[key] = len(params)
				params = append(params, p)
			}
		}
	}
	// A request can't leave out part of its path, so every name there is a
	// required parameter, even if the spec doesn't say so or doesn't declare it.
	for _, match := range apiPathVariable.FindAllStringSubmatch(op.path, -1) {
		key := [2]string{match[1], "path"}
		if _, ok := index[key]; ok {
			continue
		}
		p, schema := &apiObject{}, &apiObject{}
		p.set("name", match[1])
		p.set("in", "path")
		p.set("type", "string") // Swagger 2 has the type here, OpenAPI 3 in the schema.
		schema.set("type", "string")
		p.set("schema", schema)
		index[key] = len(params)
		params = append(params, p)
	}
	return params
}

var apiPathVariable = regexp.MustCompile(`\{([\w.-]+)\}`)

func apiLocation(p *apiObject) string {
	if loc := p.text("in"); loc != "" {
		return loc
	}
	return "query"
}

func apiFlatten(schema *apiObject) *apiObject {
	if schema.array("allOf") == nil {
		return schema
	}
	out, props := &apiObject{}, &apiObject{}
	seen := map[*apiObject]bool{}
	var required []any
	var merge func(*apiObject)
	merge = func(part *apiObject) {
		if seen[part] {
			return
		}
		seen[part] = true
		for _, branch := range part.array("allOf") {
			merge(asAPI(branch))
		}
		for _, key := range part.keys {
			switch key {
			case "allOf":
				continue
			case "properties":
				fields := part.child(key)
				for _, k := range fields.keys {
					props.set(k, fields.data[k])
				}
			case "required":
				required = append(required, part.array(key)...)
			default:
				out.set(key, part.data[key])
			}
		}
	}
	merge(schema)
	if len(props.keys) > 0 {
		out.set("properties", props)
		if out.data["type"] == nil {
			out.set("type", "object")
		}
	}
	if len(required) > 0 {
		out.set("required", required)
	}
	return out
}

func apiNullable(s *apiObject) *apiObject {
	if s.data["type"] != nil || (s.data["anyOf"] == nil) == (s.data["oneOf"] == nil) {
		return s
	}
	union := "anyOf"
	if s.data[union] == nil {
		union = "oneOf"
	}
	a := s.array(union)
	if len(a) != 2 {
		return s
	}
	for i, b := range a {
		if asAPI(b).text("type") != "null" {
			continue
		}
		concrete := asAPI(a[1-i])
		if concrete.text("type") == "null" {
			return s
		}
		out := &apiObject{}
		for _, k := range concrete.keys {
			out.set(k, concrete.data[k])
		}
		for _, k := range s.keys {
			if k != union {
				out.set(k, s.data[k])
			}
		}
		return out
	}
	return s
}

// apiAllowsNull is isNullable for a schema whose references are resolved.
func apiAllowsNull(s *apiObject, seen map[*apiObject]bool) bool {
	if seen[s] {
		return false
	}
	seen[s] = true
	if s.data["nullable"] == true || s.text("type") == "null" {
		return true
	}
	if c, ok := s.data["const"]; ok && c == nil {
		return true
	}
	if slices.Contains(s.array("type"), any("null")) || slices.Contains(s.array("enum"), nil) {
		return true
	}
	branches := slices.Concat(s.array("anyOf"), s.array("oneOf"))
	// A lone allOf member is a wrapper; several would all have to admit null.
	if all := s.array("allOf"); len(all) == 1 {
		branches = append(branches, all[0])
	}
	return slices.ContainsFunc(branches, func(b any) bool { return apiAllowsNull(asAPI(b), seen) })
}

func apiKind(s *apiObject) string {
	if types := s.array("type"); types != nil {
		var concrete string
		several := false
		for _, v := range types {
			if t, ok := v.(string); ok && t != "null" {
				if concrete != "" {
					several = true
				}
				concrete = t
			}
		}
		if !several {
			return concrete
		}
		// Text satisfies a list with a string in it. Any other is read like an anyOf.
		if slices.Contains(types, any("string")) {
			return ""
		}
	}
	if s.text("type") != "" || len(s.array("enum")) > 0 {
		return kindOf(s.data)
	}
	if s.array("type") == nil && s.data["anyOf"] == nil && s.data["oneOf"] == nil {
		return ""
	}
	types := map[string]bool{}
	seen := map[*apiObject]bool{}
	var visit func(*apiObject)
	visit = func(node *apiObject) {
		if seen[node] {
			return
		}
		seen[node] = true
		if items := node.array("type"); items != nil {
			for _, it := range items {
				if t, ok := it.(string); ok {
					types[t] = true
				}
			}
		} else if t := node.text("type"); t != "" {
			types[t] = true
		} else {
			branches := node.array("anyOf")
			if len(branches) == 0 {
				branches = node.array("oneOf")
			}
			if len(branches) == 0 {
				types["other"] = true
			}
			for _, b := range branches {
				visit(asAPI(b))
			}
		}
	}
	visit(s)
	delete(types, "null")
	var kinds []string
	for _, t := range []string{"integer", "number"} {
		if types[t] {
			kinds = append(kinds, t)
			delete(types, t)
		}
	}
	if len(kinds) == 0 {
		// Without a string among them, the text "true" would not satisfy the schema.
		if types["boolean"] && (types["array"] || types["object"]) && !types["string"] && !types["other"] {
			return "boolean|json"
		}
		return ""
	}
	if types["array"] || types["object"] || types["other"] {
		kinds = append(kinds, "json")
	} else if types["string"] {
		kinds = append(kinds, "str")
	} else if types["boolean"] {
		kinds = append(kinds, "bool")
	}
	return strings.Join(kinds, "|")
}

// apiChoices is choicesOf for a schema whose references are resolved.
func apiChoices(s *apiObject) []any {
	if enum := s.array("enum"); enum != nil {
		return enum
	}
	if c, ok := s.data["const"]; ok {
		return []any{c}
	}
	for _, key := range []string{"anyOf", "oneOf"} {
		var choices []any
		allConst := true
		for _, v := range s.array(key) {
			b := apiFlatten(asAPI(v))
			if b.text("type") == "null" {
				continue
			}
			if c, ok := b.data["const"]; ok {
				choices = append(choices, c)
			} else if enum := b.array("enum"); len(enum) == 1 {
				choices = append(choices, enum[0])
			} else {
				allConst = false
				break
			}
		}
		if allConst && len(choices) > 0 {
			return choices
		}
	}
	return nil
}

func (c *apiCommand) addParam(name, loc, desc string, required bool, s *apiObject, style apiStyle) {
	s = apiNullable(apiFlatten(s))
	if desc == "" {
		desc = name
	}
	p := parameter{Name: kebab(name), key: name, Location: loc, Description: desc, Required: required || loc == "path", Type: "str", Choices: apiChoices(s), kind: apiKind(s)}
	switch {
	case loc == "file" && p.kind == "array":
		p.item = "string"
		p.Description += " (file paths)"
	case loc == "file":
		p.kind = "string"
		p.Description += " (file path)"
	case p.kind == "boolean":
		p.Type = "boolean"
	case p.kind == "boolean|json":
		p.Type = "bool|json"
	case p.kind == "object" || p.kind == "array":
		p.Description += " (JSON " + p.kind + ")"
		items := apiNullable(apiFlatten(s.child("items")))
		p.item = apiKind(items)
		if p.kind == "array" {
			// Some specs have the enum of the items beside them. Unless it lists
			// arrays, no array could match it.
			whole := slices.ContainsFunc(p.Choices, func(c any) bool { _, ok := c.([]any); return ok })
			if p.Choices == nil {
				p.Choices = apiChoices(items)
			}
			p.itemChoices = p.Choices != nil && !whole
		}
	case strings.HasPrefix(p.kind, "integer") || strings.HasPrefix(p.kind, "number"):
		p.Type = strings.ReplaceAll(strings.ReplaceAll(p.kind, "integer", "int"), "number", "float")
	}
	c.params = append(c.params, p)
	c.styles = append(c.styles, style)
}

func apiEncoding(p *apiObject, form bool) apiStyle {
	style := p.text("style")
	if style == "" && form {
		style = "form"
	}
	explode, ok := p.data["explode"].(bool)
	if !ok {
		explode = form && style == "form"
	}
	return apiStyle{style, explode}
}

// apiPartMedia returns the media type an encoding gives a multipart field. A list
// or a range such as image/* only says what is accepted, so it names none.
func apiPartMedia(encoding *apiObject) string {
	media := strings.TrimSpace(encoding.text("contentType"))
	if strings.ContainsAny(media, ",*\r\n") {
		return ""
	}
	return media
}

// apiBinary reports whether s is a file, or an array of files.
func apiBinary(s *apiObject) bool {
	return s.text("format") == "binary" || apiKind(s) == "array" && apiFlatten(s.child("items")).text("format") == "binary"
}

func isAPIJSON(media string) bool {
	base, _, _ := strings.Cut(media, ";")
	base = strings.ToLower(strings.TrimSpace(base))
	return base == apiPlainJSON || strings.HasPrefix(base, "application/") && strings.HasSuffix(base, "+json")
}

// apiJSONBody picks the media type to send a JSON body as, and its schema, or
// returns "" if the operation takes no JSON. An entry without a schema takes any
// JSON, but one with a schema tells more.
func apiJSONBody(content *apiObject) (string, *apiObject) {
	media, schema := "", &apiObject{}
	consider := func(name, sent string) {
		entry, ok := content.data[name]
		if !ok || len(schema.keys) > 0 {
			return
		}
		if s := apiFlatten(asAPI(entry).child("schema")); media == "" || len(s.keys) > 0 {
			media, schema = sent, s
		}
	}
	consider(apiPlainJSON, apiPlainJSON)
	for _, name := range content.keys {
		if isAPIJSON(name) {
			consider(name, name)
		}
	}
	// A range such as */* includes JSON, unless the body is a file.
	for _, name := range []string{"application/*", "*/*"} {
		if !apiBinary(apiFlatten(content.child(name).child("schema"))) {
			consider(name, apiPlainJSON)
		}
	}
	return media, schema
}

// apiRawMedia returns the media type for a body that is neither JSON nor a form,
// or "" if content has none. A range does not name one.
func apiRawMedia(content *apiObject) string {
	raw := ""
	for _, name := range content.keys {
		if name == apiForm || name == apiMultipart {
			continue
		}
		if !strings.Contains(name, "*") {
			return name
		}
		raw = "application/octet-stream"
	}
	return raw
}

func (c *apiCommand) addBody(content *apiObject) {
	mp := apiFlatten(content.child(apiMultipart).child("schema"))
	props := mp.child("properties")
	binary := slices.ContainsFunc(props.keys, func(k string) bool { return apiBinary(apiNullable(apiFlatten(props.child(k)))) })
	media, schema := apiJSONBody(content)
	switch {
	case binary:
		schema, media = mp, apiMultipart
	case len(schema.keys) > 0:
	case len(props.keys) > 0:
		schema, media = mp, apiMultipart
	default:
		if form := apiFlatten(content.child(apiForm).child("schema")); len(form.keys) > 0 {
			schema, media = form, apiForm
		}
	}
	if media == "" {
		media = apiRawMedia(content)
		if media != "" && c.method != "GET" {
			c.media, c.hasBody, c.rawBody = media, true, true
		}
		return
	}
	c.media = media
	props = schema.child("properties")
	c.hasBody = len(props.keys) > 0 || c.method != "GET"
	encoding := content.child(media).child("encoding")
	for _, name := range props.keys {
		prop := apiNullable(apiFlatten(props.child(name)))
		// Read-only fields are for responses, even those the schema requires.
		if prop.data["readOnly"] == true {
			continue
		}
		loc := "body"
		if media == apiMultipart && apiBinary(prop) {
			loc = "file"
		}
		var style apiStyle
		if media == apiForm {
			style = apiEncoding(encoding.child(name), true)
		}
		if t := apiPartMedia(encoding.child(name)); media == apiMultipart && t != "" {
			if c.partMedia == nil {
				c.partMedia = map[string]string{}
			}
			c.partMedia[name] = t
		}
		c.addParam(name, loc, prop.text("description"), slices.Contains(schema.array("required"), any(name)), prop, style)
		// Forms have no null.
		if isAPIJSON(media) {
			p := &c.params[len(c.params)-1]
			p.Nullable = apiAllowsNull(props.child(name), map[*apiObject]bool{}) && !slices.Contains(p.Choices, any("null"))
		}
	}
}

func (op apiOperation) command(root *apiObject) apiCommand {
	c := apiCommand{name: op.name, path: op.path, method: strings.ToUpper(op.method), desc: op.details.text("summary"), params: []parameter{}}
	if c.desc == "" {
		c.desc = op.details.text("description")
	}
	if c.desc == "" {
		c.desc = c.method + " " + c.path
	}
	if isSwagger2(root) {
		c.addSwaggerParams(root, op)
	} else {
		for _, p := range op.mergedParams() {
			loc := apiLocation(p)
			schema, style := p.child("schema"), apiEncoding(p, loc == "query" || loc == "cookie")
			// Instead of a schema and style, content can name the one media type to send.
			if content := p.child("content"); len(content.keys) == 1 && isAPIJSON(content.keys[0]) {
				schema, style = content.child(content.keys[0]).child("schema"), apiStyle{style: apiJSONStyle}
			}
			c.addParam(p.text("name"), loc, p.text("description"), p.data["required"] == true, schema, style)
		}
		c.addBody(op.details.child("requestBody").child("content"))
	}
	if c.hasBody {
		allocateParamNames(c.params, "help", "stdin", "req-json")
	} else {
		allocateParamNames(c.params, "help")
	}
	return c
}

// relaxHeaders makes the flag optional for a header that --auth-header or --oauth
// sends. OpenAPI 3 also says to ignore a parameter for Accept, Content-Type or
// Authorization. Its flag stays, for those who want to set one.
func (o options) relaxHeaders(params []parameter, version3 bool) {
	sent := map[string]bool{"Accept": version3, "Content-Type": version3, "Authorization": version3 || o.oauth}
	for _, pair := range o.auth {
		name, _, _ := strings.Cut(pair, ":")
		sent[http.CanonicalHeaderKey(strings.TrimSpace(name))] = true
	}
	for i := range params {
		if p := &params[i]; p.Location == "header" && sent[http.CanonicalHeaderKey(p.key)] {
			p.Required = false
		}
	}
}

var apiServerVariable = regexp.MustCompile(`\{([^{}]+)\}`)

// apiBaseURL uses servers, which the operation or its path declares, in place of
// the document's own list.
func apiBaseURL(o options, root *apiObject, servers []any) (string, error) {
	if o.baseURL != "" {
		return o.baseURL, nil
	}
	if len(servers) == 0 {
		servers = root.array("servers")
	}
	source, _ := url.Parse(o.spec)
	var base string
	if isSwagger2(root) {
		base = swaggerServer(root, source)
	} else if len(servers) > 0 {
		server := asAPI(servers[0])
		vars := server.child("variables")
		var err error
		base = apiServerVariable.ReplaceAllStringFunc(server.text("url"), func(token string) string {
			if v, ok := vars.child(token[1 : len(token)-1]).data["default"]; ok {
				return fmt.Sprint(v)
			}
			if err == nil {
				err = fmt.Errorf("server URL '%s' uses %s, which has no default. Use --base-url.", server.text("url"), token)
			}
			return token
		})
		if err != nil {
			return "", err
		}
	}
	if strings.HasPrefix(base, "https://") || strings.HasPrefix(base, "http://") {
		return base, nil
	}
	if source == nil || (source.Scheme != "http" && source.Scheme != "https") {
		return "", errors.New("cannot determine base URL. Use --base-url.")
	}
	// A Swagger 2 basePath is a path on the host of the document, even when it
	// begins with "//".
	if base == "" || isSwagger2(root) {
		return source.Scheme + "://" + source.Host + base, nil
	}
	// A relative server URL starts from the location of the document.
	source.User = nil
	resolved, err := source.Parse(base)
	if err != nil {
		return "", err
	}
	return resolved.String(), nil
}

func runOpenAPI(o options, args []string) error {
	root, err := loadAPISpec(o)
	if err != nil {
		return err
	}
	resolveAPIRefs(root)
	list := o.list || o.search != ""
	if !list && len(args) == 0 {
		o.usage()
		return errors.New("Use --list to see all available commands.")
	}
	ops := apiOperations(root)
	if !list {
		ops, err = selectCommand(ops, args[0], func(op apiOperation) (string, string) { return op.name, op.details.text("operationId") })
		if err != nil {
			return err
		}
	}
	rows := []object{}
	for _, op := range ops {
		if !o.allowed(op.name, strings.ToUpper(op.method)) {
			continue
		}
		cmd := op.command(root)
		o.relaxHeaders(cmd.params, !isSwagger2(root))
		if list {
			rows = append(rows, object{"name": cmd.name, "method": cmd.method, "path": cmd.path, "description": cmd.desc, "parameters": cmd.params})
			continue
		}
		if slices.Contains(args[1:], "--help") || slices.Contains(args[1:], "-h") {
			body := jsonBodyHelp(cmd.hasBody)
			if cmd.rawBody {
				body = fmt.Sprintf("%-35s Request body, sent as it is (%s)", "--stdin", cmd.media)
			}
			o.help(tool{alias: cmd.name, Description: cmd.desc}, cmd.params, body)
			return nil
		}
		base, err := apiBaseURL(o, root, op.servers)
		if err != nil {
			return err
		}
		if err := cmd.execute(o, base, args[1:]); err != nil || o.dryRun {
			return err
		}
		o.record(cmd.name)
		return nil
	}
	if list {
		return o.listRows(rows)
	}
	return usageError("invalid choice: '%s'", args[0])
}
