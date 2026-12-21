//go:build unix

package main

import (
	"os"
	"syscall"
)

var sessionProcessAttrs = &syscall.SysProcAttr{Setsid: true}
var sessionSocketControl func(string, string, syscall.RawConn) error

func secureSessionDir(path string, info os.FileInfo) error {
	if info.Sys().(*syscall.Stat_t).Uid != uint32(os.Geteuid()) {
		return os.ErrPermission
	}
	if info.Mode().Perm() != 0700 {
		return os.Chmod(path, 0700)
	}
	return nil
}

func sessionLogBusy(error) bool { return false }

// Serialize lifecycle changes, including the interval before the daemon
// publishes its endpoint. A crashing starter releases the kernel lock.
func lockSession(path string) (func(), error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	if err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		return nil, err
	}
	// Another starter could have unlinked this inode between open and flock.
	locked, err := f.Stat()
	current, statErr := os.Lstat(path)
	if err != nil || statErr != nil || !os.SameFile(locked, current) {
		f.Close()
		return nil, os.ErrExist
	}
	return func() { os.Remove(path); f.Close() }, nil
}
