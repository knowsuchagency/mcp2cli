//go:build unix

package main

import (
	"os"
	"syscall"
)

func oauthLockBusy(err error) bool {
	// lockSession returns os.ErrExist if a previous holder removed the
	// file between our open and flock. Open failures are not contention.
	return err == syscall.EWOULDBLOCK || err == os.ErrExist
}
