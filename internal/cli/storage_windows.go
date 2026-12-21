package cli

import (
	"errors"
	"os"
	"path/filepath"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

func sharingViolation(err error) bool { return errors.Is(err, windows.ERROR_SHARING_VIOLATION) }

// MoveFileEx (os.Rename) rejects open destinations even if every reader
// allowed deletion. FileRenameInfoEx lets those readers finish on the old file.
func replacePrivate(from, to string) error {
	src, err := windows.UTF16PtrFromString(from)
	if err != nil {
		return err
	}
	absolute, err := filepath.Abs(to)
	if err != nil {
		return err
	}
	dst, err := windows.UTF16FromString(absolute)
	if err != nil {
		return err
	}
	// FILE_RENAME_INFO has a variable-length UTF-16 tail. The length field
	// counts bytes, excluding the terminator.
	type renameInfo struct {
		flags  uint32
		root   windows.Handle
		length uint32
		name   uint16
	}
	offset := int(unsafe.Offsetof(renameInfo{}.name))
	buf := make([]byte, offset+2*len(dst))
	info := (*renameInfo)(unsafe.Pointer(&buf[0]))
	info.flags = windows.FILE_RENAME_REPLACE_IF_EXISTS | windows.FILE_RENAME_POSIX_SEMANTICS
	info.length = uint32(2 * (len(dst) - 1))
	copy(unsafe.Slice(&info.name, len(dst)), dst)

	h, err := windows.CreateFile(src, windows.DELETE, windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE, nil, windows.OPEN_EXISTING, windows.FILE_FLAG_OPEN_REPARSE_POINT, 0)
	if err == nil {
		err = windows.SetFileInformationByHandle(h, windows.FileRenameInfoEx, &buf[0], uint32(len(buf)))
		windows.CloseHandle(h)
		if err == nil {
			return nil
		}
	}
	// Older Windows versions and some network filesystems lack POSIX rename.
	for attempt := 0; ; attempt++ {
		err = os.Rename(from, to)
		if err == nil || attempt == 5 || !(errors.Is(err, os.ErrPermission) || sharingViolation(err)) {
			return err
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// os.Open omits FILE_SHARE_DELETE on Windows. A reader must let a writer
// replace the directory entry while continuing to read its original handle.
func openPrivate(name string) (*os.File, error) {
	path, err := windows.UTF16PtrFromString(name)
	if err != nil {
		return nil, err
	}
	const share = windows.FILE_SHARE_READ | windows.FILE_SHARE_WRITE | windows.FILE_SHARE_DELETE
	for attempt := 0; ; attempt++ {
		h, err := windows.CreateFile(path, windows.GENERIC_READ, share, nil, windows.OPEN_EXISTING, windows.FILE_ATTRIBUTE_NORMAL, 0)
		if err == nil {
			return os.NewFile(uintptr(h), name), nil
		}
		if !sharingViolation(err) || attempt == 5 {
			return nil, &os.PathError{Op: "open", Path: name, Err: err}
		}
		time.Sleep(10 * time.Millisecond)
	}
}
