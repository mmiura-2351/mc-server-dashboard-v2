package containerdriver

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"strings"

	"golang.org/x/sys/unix"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/nofollow"
)

// This file answers the launch planning's questions about a working set: is
// Forge installed (which args file is there), is there a user JVM args file,
// which legacy launch jar did the installer leave.
//
// The working set is written by the server and the Forge installer — code the
// operator does not control — and under the shipped topology the Worker is root.
// Answered by path (filepath.Glob, os.Stat), a symlink planted at any component
// was followed out of the working set: entries outside it decided whether Forge
// was installed, the name of an outside directory went onto the server's command
// line, and whether an arbitrary host path existed could be read back from that
// command line (issue #3352). Like the stale-artifact cleanup (forgeclean.go),
// the lookup therefore never resolves a path below the working-set root: it
// descends by descriptor, each directory opened relative to its parent with
// O_NOFOLLOW, and examines a candidate by name in the directory it holds open,
// without following a link at it.

// launchOpenAt and launchStatAt are the lookup's two system calls. They are
// variables so a test can swap an entry at the exact moment between the lookup
// listing it and examining it.
var (
	launchOpenAt = nofollow.OpenAt
	launchStatAt = unix.Fstatat
)

// containerPathResolver maps working-set-relative paths onto in-container paths
// under /data and answers Exists, Files, Read and Fingerprint from the host
// working dir (the bind source) under the execution.PathResolver contract:
// regular files only, no symlink followed. What it passes over for not being
// one, or fails to read, is logged to logger.
func containerPathResolver(workingDir string, logger *slog.Logger) execution.PathResolver {
	files := func(pattern string) ([]string, error) {
		return regularFiles(workingDir, pattern, logger)
	}
	return execution.PathResolver{
		Resolve: func(rel string) string { return containerWorkDir + "/" + rel },
		Exists: func(rel string) bool {
			matches, err := files(rel)
			return err == nil && len(matches) == 1
		},
		Files: files,
		Read: func(rel string, maxBytes int) ([]byte, bool) {
			var data []byte
			ok := readRegularFile(workingDir, rel, logger, func(f *os.File) error {
				var err error
				// One byte past the cap tells a larger file from one exactly at it.
				data, err = io.ReadAll(io.LimitReader(f, int64(maxBytes)+1))
				return err
			})
			if !ok || len(data) > maxBytes {
				return nil, false
			}
			return data, true
		},
		Fingerprint: func(rel string) (string, bool) {
			h := sha256.New()
			ok := readRegularFile(workingDir, rel, logger, func(f *os.File) error {
				_, err := io.Copy(h, f)
				return err
			})
			if !ok {
				return "", false
			}
			return hex.EncodeToString(h.Sum(nil)), true
		},
	}
}

// readRegularFile hands read the regular file rel of workingDir, reached as
// regularFiles reaches one and opened without following a link at it or blocking
// on a FIFO, and reports whether there was one and read returned nil. A failure
// is logged.
func readRegularFile(workingDir, rel string, logger *slog.Logger, read func(*os.File) error) bool {
	rootFd, err := nofollow.OpenDir(workingDir)
	if errors.Is(err, unix.ENOENT) {
		return false
	}
	if err != nil {
		logger.Warn("working-set file not read by the launch planning", "path", rel, "err", err)
		return false
	}
	defer func() { _ = unix.Close(rootFd) }()

	found := false
	w := globWalk{
		openAt:  launchOpenAt,
		skipped: "working-set entry ignored by the launch planning",
		logger:  logger,
		leaf: func(dirFd int, name, rel string) error {
			fd, err := nofollow.OpenAt(dirFd, name, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_NOCTTY|unix.O_CLOEXEC, 0)
			switch {
			case errors.Is(err, unix.ENOENT):
				return nil
			case errors.Is(err, unix.ELOOP):
				logger.Warn("working-set entry ignored by the launch planning: a symlink is not followed", "path", rel)
				return nil
			case err != nil:
				return fmt.Errorf("open %s: %w", rel, err)
			}
			// The descriptor keeps its O_NONBLOCK, which has no effect on a regular file.
			f := os.NewFile(uintptr(fd), rel)
			defer func() { _ = f.Close() }()
			var st unix.Stat_t
			if err := unix.Fstat(fd, &st); err != nil {
				return fmt.Errorf("stat %s: %w", rel, err)
			}
			if st.Mode&unix.S_IFMT != unix.S_IFREG {
				logger.Warn("working-set entry ignored by the launch planning: not a regular file", "path", rel)
				return nil
			}
			if err := read(f); err != nil {
				return fmt.Errorf("read %s: %w", rel, err)
			}
			found = true
			return nil
		},
	}
	if err := w.walkAt(rootFd, "", strings.Split(rel, "/")); err != nil {
		logger.Warn("working-set file not read by the launch planning", "path", rel, "err", err)
		return false
	}
	return found
}

// regularFiles returns the working-dir-relative slash paths of the regular files
// of workingDir matching the slash-separated pattern.
//
// A component that is absent, a plain file, a symlink or anything else that is
// not a directory has nothing beneath it, and a final entry that is a symlink, a
// directory, a FIFO or a device is not a file; all but the absent and plain-file
// components are logged. An absent workingDir holds no files. Any other failure
// is returned: it is not evidence that nothing is there.
func regularFiles(workingDir, pattern string, logger *slog.Logger) ([]string, error) {
	rootFd, err := nofollow.OpenDir(workingDir)
	if errors.Is(err, unix.ENOENT) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("open %s: %w", workingDir, err)
	}
	defer func() { _ = unix.Close(rootFd) }()

	var found []string
	w := globWalk{
		openAt:  launchOpenAt,
		skipped: "working-set entry ignored by the launch planning",
		logger:  logger,
		leaf: func(dirFd int, name, rel string) error {
			// The type is that of the entry itself, never of a link's target, and
			// nothing is opened: a FIFO cannot block this. The answer is only ever a
			// name inside the working set, so an entry swapped afterwards changes what
			// the container finds at that name, not what the Worker touched.
			var st unix.Stat_t
			err := launchStatAt(dirFd, name, &st, unix.AT_SYMLINK_NOFOLLOW)
			switch {
			case errors.Is(err, unix.ENOENT):
			case err != nil:
				return fmt.Errorf("stat %s: %w", rel, err)
			case st.Mode&unix.S_IFMT == unix.S_IFREG:
				found = append(found, rel)
			case st.Mode&unix.S_IFMT == unix.S_IFLNK:
				logger.Warn("working-set entry ignored by the launch planning: a symlink is not followed", "path", rel)
			default:
				logger.Warn("working-set entry ignored by the launch planning: not a regular file", "path", rel)
			}
			return nil
		},
	}
	if err := w.walkAt(rootFd, "", strings.Split(pattern, "/")); err != nil {
		return nil, err
	}
	return found, nil
}
