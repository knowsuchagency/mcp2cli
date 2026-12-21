//go:build unix

package cli

import "os"

func openPrivate(name string) (*os.File, error) { return os.Open(name) }

func sharingViolation(error) bool { return false }

func replacePrivate(from, to string) error { return os.Rename(from, to) }
