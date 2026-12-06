package containerdriver

import (
	"errors"
	"fmt"
	"os"

	"golang.org/x/sys/unix"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/nofollow"
)

// This file keeps the record of a completed Forge install,
// execution.ForgeInstalledMarker at the working-set root (issue #3355). The
// driver writes it once an installer exited 0 and left something to launch, and
// removes it before any installer runs. Both happen while no container of the
// server runs: the removal after the leftover/quiescence gate, the write after
// the installer's exit and before the launch is created. The root is the
// server's to write, so both act on the name in the root they hold open and
// never follow a link at it.

// removeForgeInstalledMarker removes the record from workingDir. A directory at
// its name is not a record (the planning counts a regular file only), so it is
// left in place. An absent workingDir or record is not an error.
func removeForgeInstalledMarker(workingDir string) error {
	rootFd, err := nofollow.OpenDir(workingDir)
	if errors.Is(err, unix.ENOENT) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("open %s: %w", workingDir, err)
	}
	defer func() { _ = unix.Close(rootFd) }()
	err = forgeCleanUnlinkAt(rootFd, execution.ForgeInstalledMarker, 0)
	if err == nil || errors.Is(err, unix.ENOENT) || errors.Is(err, unix.EISDIR) {
		return nil
	}
	return fmt.Errorf("remove %s: %w", execution.ForgeInstalledMarker, err)
}

// markForgeInstalled writes the record into workingDir as a new regular file
// holding the fingerprint of the installer that made the install (issue #4058).
// Anything already at its name, a link included, fails the write rather than
// being followed or replaced.
func markForgeInstalled(workingDir, installerFingerprint string) error {
	rootFd, err := nofollow.OpenDir(workingDir)
	if err != nil {
		return fmt.Errorf("open %s: %w", workingDir, err)
	}
	defer func() { _ = unix.Close(rootFd) }()
	fd, err := nofollow.OpenAt(rootFd, execution.ForgeInstalledMarker,
		unix.O_WRONLY|unix.O_CREAT|unix.O_EXCL|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0o640)
	if err != nil {
		return fmt.Errorf("create %s: %w", execution.ForgeInstalledMarker, err)
	}
	f := os.NewFile(uintptr(fd), execution.ForgeInstalledMarker)
	if _, err := f.WriteString(installerFingerprint); err != nil {
		_ = f.Close()
		return fmt.Errorf("write %s: %w", execution.ForgeInstalledMarker, err)
	}
	return f.Close()
}
