package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"unicode/utf16"
)

func apiAtom(value any) string {
	switch v := value.(type) {
	case string:
		return v
	case *apiObject, []any:
		data, _ := apiEncode(v)
		return string(data)
	case nil:
		return ""
	default:
		return fmt.Sprint(v)
	}
}

// apiJSONText returns the JSON for a flag value. Without a type to go by, text
// that already is JSON keeps its meaning, unless the enum lists it as a string.
func apiJSONText(value any, p parameter) (string, error) {
	if text, ok := value.(string); ok {
		if p.kind == "object" {
			return "", errors.New("expected JSON object")
		}
		if p.kind == "" && json.Valid([]byte(text)) && !slices.Contains(p.Choices, value) {
			var b bytes.Buffer
			err := json.Compact(&b, []byte(text))
			return b.String(), err
		}
	}
	data, err := apiEncode(value)
	return string(data), err
}

// apiASCIIJSON escapes non-ASCII characters, which only occur inside strings, so
// that a JSON document reads the same from a header whatever charset is assumed.
func apiASCIIJSON(doc string) string {
	var b strings.Builder
	for _, r := range doc {
		if r < 0x7f {
			b.WriteRune(r)
			continue
		}
		for _, unit := range utf16.Encode([]rune{r}) {
			fmt.Fprintf(&b, `\u%04x`, unit)
		}
	}
	return b.String()
}

func apiQuote(text string) string { return strings.ReplaceAll(url.QueryEscape(text), "+", "%20") }

func apiPathAtom(s string) string {
	if s == "." || s == ".." {
		return strings.ReplaceAll(s, ".", "%2E")
	}
	return apiQuote(s)
}

// apiDelimiter returns what a style puts between the items of an array, or "" if
// it has no delimiter of its own. OpenAPI 3 has two such styles, for queries and
// forms. The others are the collectionFormat values of Swagger 2, for any location.
func apiDelimiter(style string) string {
	switch style {
	case "spaceDelimited", "ssv":
		return " "
	case "pipeDelimited", "pipes":
		return "|"
	case "tsv":
		return "\t"
	}
	return ""
}

// Path and header simple style share the same delimiters. Escape each atom
// before introducing separators so a slash, comma or '=' remains user data.
func apiSimple(name string, value any, style apiStyle, path bool) string {
	encode := func(s string) string { return s }
	if path {
		encode = apiPathAtom
		name = encode(name)
	}
	sep := ","
	switch style.style {
	case "ssv", "tsv", "pipes":
		sep = encode(apiDelimiter(style.style))
	}
	if !path {
		style.style = "simple"
	}
	var parts []string
	switch v := value.(type) {
	case *apiObject:
		for _, k := range v.keys {
			if v.data[k] == nil {
				continue
			}
			key, val := encode(k), encode(apiAtom(v.data[k]))
			if style.explode {
				parts = append(parts, key+"="+val)
			} else {
				parts = append(parts, key, val)
			}
		}
	case []any:
		for _, item := range v {
			if item == nil {
				continue
			}
			val := encode(apiAtom(item))
			if style.style == "matrix" && style.explode {
				val = name + "=" + val
			}
			parts = append(parts, val)
		}
	default:
		atom := encode(apiAtom(v))
		if style.style == "matrix" {
			style.explode = false
		}
		parts = []string{atom}
	}
	if len(parts) == 0 {
		return ""
	}
	switch style.style {
	case "label":
		if style.explode {
			return "." + strings.Join(parts, ".")
		}
		return "." + strings.Join(parts, ",")
	case "matrix":
		if style.explode {
			return ";" + strings.Join(parts, ";")
		}
		text := strings.Join(parts, ",")
		if text == "" {
			return ";" + name
		}
		return ";" + name + "=" + text
	default:
		return strings.Join(parts, sep)
	}
}

// RFC 6265 cookie-octet except percent, which starts an escape.
func apiCookieQuote(s string) string {
	const hex = "0123456789ABCDEF"
	var b strings.Builder
	for i := range len(s) {
		c := s[i]
		if c > 0x20 && c < 0x7f && c != '"' && c != ',' && c != ';' && c != '\\' && c != '%' {
			b.WriteByte(c)
		} else {
			b.WriteByte('%')
			b.WriteByte(hex[c>>4])
			b.WriteByte(hex[c&15])
		}
	}
	return b.String()
}

func apiCookies(name string, value any, style apiStyle) []string {
	var parts []string
	if style.explode {
		switch v := value.(type) {
		case *apiObject:
			for _, k := range v.keys {
				if v.data[k] != nil {
					parts = append(parts, apiCookieQuote(k)+"="+apiCookieQuote(apiAtom(v.data[k])))
				}
			}
			return parts
		case []any:
			for _, item := range v {
				if item != nil {
					parts = append(parts, name+"="+apiCookieQuote(apiAtom(item)))
				}
			}
			return parts
		}
	}
	return []string{name + "=" + apiCookieQuote(apiSimple(name, value, style, false))}
}

func apiQuery(name string, value any, style apiStyle) string {
	encoded := apiQuote(name)
	var parts []string
	sep := apiQuote(apiDelimiter(style.style))
	repeat := style.explode || style.style != "form" && sep == ""
	if sep == "" {
		sep = ","
	}
	switch v := value.(type) {
	case *apiObject:
		pairs := style.style == "deepObject" || style.style == "form" && style.explode
		for _, k := range v.keys {
			if v.data[k] == nil {
				continue
			}
			key, val := apiQuote(k), apiQuote(apiAtom(v.data[k]))
			if style.style == "deepObject" {
				key = encoded + "[" + key + "]"
			}
			if pairs {
				parts = append(parts, key+"="+val)
			} else {
				parts = append(parts, key, val)
			}
		}
		if pairs {
			return strings.Join(parts, "&")
		}
	case []any:
		for _, item := range v {
			if item == nil {
				continue
			}
			atom := apiQuote(apiAtom(item))
			if repeat {
				atom = encoded + "=" + atom
			}
			parts = append(parts, atom)
		}
		if repeat {
			return strings.Join(parts, "&")
		}
	default:
		return url.QueryEscape(name) + "=" + url.QueryEscape(apiAtom(v))
	}
	if len(parts) == 0 {
		return ""
	}
	return encoded + "=" + strings.Join(parts, sep)
}

func apiDeepFields(fields *apiObject, name string, value any) {
	switch v := value.(type) {
	case *apiObject:
		for _, k := range v.keys {
			apiDeepFields(fields, name+"["+k+"]", v.data[k])
		}
	case []any:
		for i, item := range v {
			apiDeepFields(fields, name+"["+strconv.Itoa(i)+"]", item)
		}
	case nil:
		return
	default:
		fields.set(name, apiAtom(v))
	}
}

// apiDelimited joins a non-exploded form field with the delimiter of its style.
func apiDelimited(name string, value any, style apiStyle) string {
	sep := apiDelimiter(style.style)
	items, ok := value.([]any)
	if !ok || sep == "" {
		return apiSimple(name, value, style, false)
	}
	var parts []string
	for _, item := range items {
		if item != nil {
			parts = append(parts, apiAtom(item))
		}
	}
	return strings.Join(parts, sep)
}

func (c apiCommand) formBody(body *apiObject) string {
	styles := map[string]apiStyle{}
	for i, p := range c.params {
		if p.Location == "body" {
			styles[p.key] = c.styles[i]
		}
	}
	fields := &apiObject{}
	for _, name := range body.keys {
		value := body.data[name]
		if value == nil {
			continue
		}
		style, ok := styles[name]
		if !ok {
			style = apiStyle{"form", true}
		}
		if style.style == "deepObject" {
			apiDeepFields(fields, name, value)
			continue
		}
		if !style.explode {
			fields.set(name, apiDelimited(name, value, style))
			continue
		}
		switch v := value.(type) {
		case *apiObject:
			for _, k := range v.keys {
				if v.data[k] != nil {
					fields.set(k, apiAtom(v.data[k]))
				}
			}
		case []any:
			fields.set(name, v)
		default:
			fields.set(name, apiAtom(v))
		}
	}
	var b strings.Builder
	for _, key := range fields.keys {
		items, ok := fields.data[key].([]any)
		if !ok {
			items = []any{fields.data[key]}
		}
		for _, item := range items {
			if item == nil {
				continue
			}
			if b.Len() > 0 {
				b.WriteByte('&')
			}
			b.WriteString(url.QueryEscape(key))
			b.WriteByte('=')
			b.WriteString(url.QueryEscape(apiAtom(item)))
		}
	}
	return b.String()
}
