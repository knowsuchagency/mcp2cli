package main

import (
	"errors"
	"os"
	"syscall"
)

const createNoWindow = 0x08000000

var sessionProcessAttrs = &syscall.SysProcAttr{CreationFlags: createNoWindow | syscall.CREATE_NEW_PROCESS_GROUP}

func sessionSocketControl(_, _ string, raw syscall.RawConn) error {
	// Winsock defines SO_EXCLUSIVEADDRUSE as ~SO_REUSEADDR.
	var sockErr error
	err := raw.Control(func(fd uintptr) {
		sockErr = syscall.SetsockoptInt(syscall.Handle(fd), syscall.SOL_SOCKET, ^syscall.SO_REUSEADDR, 1)
	})
	if err != nil {
		return err
	}
	return sockErr
}

func secureSessionDir(path string, info os.FileInfo) error {
	// The cache inherits the user profile's ACL; chmod only toggles read-only.
	if info.Mode().Perm()&0200 == 0 {
		return os.Chmod(path, 0700)
	}
	return nil
}

func sessionLogBusy(err error) bool {
	const sharingViolation = syscall.Errno(32)
	return errors.Is(err, sharingViolation)
}

func lockSession(path string) (func(), error) {
	p, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return nil, err
	}
	const deleteOnClose = 0x04000000
	h, err := syscall.CreateFile(p, syscall.GENERIC_WRITE, 0, nil, syscall.OPEN_ALWAYS, deleteOnClose, 0)
	if err != nil {
		return nil, err
	}
	return func() { syscall.CloseHandle(h) }, nil
}
