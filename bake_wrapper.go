package main

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

const bakeMarker = "installed by mcp2cli bake install"

func wrapperFilename(name string) string {
	if runtime.GOOS == "windows" {
		return name + ".cmd"
	}
	return name
}

func bakedScript(executable, name string) string {
	if runtime.GOOS == "windows" {
		path := strings.ReplaceAll(executable, "%", "%%")
		return "@echo off\r\nrem " + bakeMarker + "\r\nsetlocal DisableDelayedExpansion\r\n\"" + path + "\" @" + name + " %*\r\n"
	}
	path := strings.ReplaceAll(executable, "'", `'\''`)
	return "#!/bin/sh\n# " + bakeMarker + "\nexec '" + path + "' @" + name + " \"$@\"\n"
}

// Recognize Python's shell wrappers as well as native ones. Never follow a
// replacement symlink, even if the target is itself one of our wrappers.
func isBakedWrapper(path, name string, info os.FileInfo) bool {
	if !info.Mode().IsRegular() || info.Size() > 128*1024 {
		return false
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	return bytes.HasPrefix(data, []byte("#!/bin/sh\n# "+bakeMarker+"\nexec ")) && bytes.HasSuffix(data, []byte(" @"+name+" \"$@\"\n")) ||
		bytes.HasPrefix(data, []byte("@echo off\r\nrem "+bakeMarker+"\r\n")) && bytes.HasSuffix(data, []byte(" @"+name+" %*\r\n"))
}

func (tools bakedTools) installWrapper(name, dir string) error {
	custom := dir != ""
	if dir == "" || dir == "~" || strings.HasPrefix(filepath.ToSlash(dir), "~/") {
		home, err := os.UserHomeDir()
		if err != nil {
			return err
		}
		if dir == "" {
			dir = filepath.Join(home, ".local", "bin")
		} else {
			dir = filepath.Join(home, dir[1:])
		}
	}
	if err := os.MkdirAll(dir, 0755); err != nil {
		return err
	}
	resolved, err := filepath.EvalSymlinks(dir)
	if err != nil {
		return err
	}
	path, err := filepath.Abs(filepath.Join(resolved, wrapperFilename(name)))
	if err != nil {
		return err
	}
	if info, err := os.Lstat(path); err == nil {
		if !isBakedWrapper(path, name, info) {
			return fmt.Errorf("refusing to overwrite %s: not installed by mcp2cli bake install", path)
		}
	} else if !os.IsNotExist(err) {
		return err
	}
	executable, err := os.Executable()
	if err != nil {
		return err
	}
	// Set permissions before renaming so neither write nor chmod can be
	// redirected through a symlink occupying the final component.
	file, err := os.CreateTemp(filepath.Dir(path), ".mcp2cli-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	if _, err = file.WriteString(bakedScript(executable, name)); err == nil {
		err = file.Chmod(0755)
	}
	if closeErr := file.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	if err := os.Rename(file.Name(), path); err != nil {
		return err
	}
	tools[name]["wrapper_path"] = path
	if err := tools.save(); err != nil {
		return err
	}
	fmt.Println("Installed wrapper:", path)
	if !custom && !strings.Contains(os.Getenv("PATH"), dir) {
		fmt.Printf("  Note: %s may not be in your PATH\n", dir)
	}
	return nil
}

func removeBakedWrapper(name string, cfg object) {
	path, _ := cfg["wrapper_path"].(string)
	if path == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			fmt.Fprintf(os.Stderr, "Warning: could not locate wrapper for '%s': %v\n", name, err)
			return
		}
		path = filepath.Join(home, ".local", "bin", wrapperFilename(name))
	} else if !filepath.IsAbs(path) {
		fmt.Fprintf(os.Stderr, "Note: left the wrapper for '%s' in place -- its recorded location %q is relative to an unknown directory.\n", name, path)
		return
	}
	info, err := os.Lstat(path)
	if os.IsNotExist(err) {
		return
	}
	if err != nil || !isBakedWrapper(path, name, info) {
		fmt.Fprintf(os.Stderr, "Note: left %s in place -- it was not installed by mcp2cli bake install.\n", path)
		return
	}
	if err := os.Remove(path); err != nil {
		fmt.Fprintf(os.Stderr, "Warning: could not remove %s: %v\n", path, err)
		return
	}
	fmt.Println("Removed installed wrapper:", path)
}
