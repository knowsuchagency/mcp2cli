package cli

import (
	"fmt"
	"net/url"
	"slices"
	"strings"
)

func isSwagger2(root *apiObject) bool {
	return strings.HasPrefix(fmt.Sprint(root.data["swagger"]), "2")
}

func swaggerServer(root *apiObject, source *url.URL) string {
	path := root.text("basePath")
	if path != "" && !strings.HasPrefix(path, "/") {
		path = "/" + path
	}
	host := root.text("host")
	if host == "" {
		return path
	}
	schemes := root.array("schemes")
	scheme := "https"
	if !slices.Contains(schemes, any("https")) && (slices.Contains(schemes, any("http")) || source != nil && source.Scheme == "http") {
		scheme = "http"
	}
	return scheme + "://" + host + path
}

func swaggerStyle(p *apiObject) apiStyle {
	if p.text("type") != "array" {
		return apiStyle{"form", true}
	}
	switch format := p.text("collectionFormat"); format {
	case "multi":
		return apiStyle{"form", true}
	case "ssv", "tsv", "pipes":
		return apiStyle{format, false}
	default:
		return apiStyle{"form", false}
	}
}

// joinArrays gives the arrays of a multipart form their collectionFormat. Those with
// multi stay lists, which are sent as one part per item. So do those of OpenAPI 3,
// which have no style here.
func (c apiCommand) joinArrays(fields *apiObject) {
	for i, p := range c.params {
		style := c.styles[i]
		items, ok := fields.data[p.key].([]any)
		if ok && p.Location == "body" && style.style != "" && !style.explode {
			fields.set(p.key, apiDelimited(p.key, items, style))
		}
	}
}

// Swagger declares non-body schemas inline and splits form fields into
// individual parameters. Merge path overrides before separating the locations.
func (c *apiCommand) addSwaggerParams(root *apiObject, op apiOperation) {
	consumes := op.details.array("consumes")
	if len(consumes) == 0 {
		consumes = root.array("consumes")
	}
	var body *apiObject
	var fields []*apiObject
	hasFile := false
	for _, p := range op.mergedParams() {
		loc := apiLocation(p)
		switch loc {
		case "body":
			body = p.child("schema")
		case "formData":
			fields = append(fields, p)
			hasFile = hasFile || p.text("type") == "file"
		default:
			c.addParam(p.text("name"), loc, p.text("description"), p.data["required"] == true, p, swaggerStyle(p))
		}
	}
	if body != nil {
		content, media := &apiObject{}, &apiObject{}
		media.set("schema", body)
		for _, raw := range consumes {
			if t, ok := raw.(string); ok && t != apiForm && t != apiMultipart {
				content.set(t, media)
			}
		}
		if len(content.keys) == 0 {
			content.set(apiPlainJSON, media)
		}
		c.addBody(content)
		return
	}
	if len(fields) == 0 {
		return
	}
	c.hasBody = true
	c.media = apiForm
	if hasFile || slices.Contains(consumes, any(apiMultipart)) && !slices.Contains(consumes, any(apiForm)) {
		c.media = apiMultipart
	}
	for _, p := range fields {
		loc := "body"
		if p.text("type") == "file" {
			loc = "file"
		}
		c.addParam(p.text("name"), loc, p.text("description"), p.data["required"] == true, p, swaggerStyle(p))
	}
}
