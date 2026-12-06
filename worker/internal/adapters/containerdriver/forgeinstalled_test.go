package containerdriver

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"

	"golang.org/x/sys/unix"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// A Forge working set reads as installed only once an install completed, not
// because an install output is present (issue #3355). These tests drive the
// starts that follow an install, finished or not.

const legacyForgeJar = "forge-1.12.2-14.23.5.2860.jar"

// writeInstalled writes what a completed modern install leaves: its args file
// and the record of the install.
func writeInstalled(t *testing.T, dir string) {
	t.Helper()
	writeArgsfile(t, dir)
	plant(t, filepath.Join(dir, execution.ForgeInstalledMarker), "")
}

// The second start of an installed Forge server launches with no installer, the
// legacy one (whose launch artifact is a forge-*.jar at the root) as well as the
// modern one (an args file).
func TestForgeSecondStartRunsNoInstaller(t *testing.T) {
	for name, tc := range map[string]struct {
		install func(t *testing.T, dir string)
		launch  string
	}{
		"legacy": {
			install: func(t *testing.T, dir string) { plant(t, filepath.Join(dir, legacyForgeJar), "jar") },
			launch:  containerWorkDir + "/" + legacyForgeJar,
		},
		"modern": {
			install: writeArgsfile,
			launch:  "@" + containerWorkDir + "/" + forgeArgsRel,
		},
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			docker := newForgeFakeDocker()
			docker.onCreateHook = func(spec CreateSpec) {
				if spec.Name == forgeInstallID {
					tc.install(t, dir)
				}
			}
			d := forgeDriver(docker)

			first, err := d.Start(context.Background(), forgeSpec(dir))
			if err != nil {
				t.Fatalf("first Start: %v", err)
			}
			docker.exit(forgeInstallID, 0, nil)
			drainTo(t, first.Events(), execution.StateRunning)
			docker.exit("mcsd-s1", 0, nil)
			awaitStreamClosed(t, first.Events())

			second, err := d.Start(context.Background(), forgeSpec(dir))
			if err != nil {
				t.Fatalf("second Start: %v", err)
			}
			created := docker.created()[2:]
			if len(created) != 1 || created[0].Name != "mcsd-s1" || !hasArg(created[0].Cmd, tc.launch) {
				t.Fatalf("second start created %v, want only the launch container running %s", specSummary(created), tc.launch)
			}
			docker.exit("mcsd-s1", 0, nil)
			awaitStreamClosed(t, second.Events())
		})
	}
}

// A Forge version update reinstalls (issue #4058). A start whose installer is the
// one that made the recorded install launches what it left; a start whose
// installer is another one, as the hydrate after an update delivers it over the
// old install, runs the installer.
func TestForgeStartWithAnotherInstallerReinstalls(t *testing.T) {
	dir := t.TempDir()
	installer := filepath.Join(dir, "server.jar")
	plant(t, installer, "installer X")
	docker := newForgeFakeDocker()
	docker.onCreateHook = func(spec CreateSpec) {
		if spec.Name == forgeInstallID {
			writeArgsfile(t, dir)
		}
	}
	d := forgeDriver(docker)

	// start runs one start to its exit and returns the containers it created.
	start := func(name string) []CreateSpec {
		t.Helper()
		before := len(docker.created())
		inst, err := d.Start(context.Background(), forgeSpec(dir))
		if err != nil {
			t.Fatalf("%s Start: %v", name, err)
		}
		created := docker.created()[before:]
		if len(created) == 1 && created[0].Name == forgeInstallID {
			docker.exit(forgeInstallID, 0, nil)
			drainTo(t, inst.Events(), execution.StateRunning)
		}
		docker.exit("mcsd-s1", 0, nil)
		awaitStreamClosed(t, inst.Events())
		return created
	}

	if created := start("first"); len(created) != 1 || created[0].Name != forgeInstallID {
		t.Fatalf("first start created %v, want the installer", specSummary(created))
	}
	if created := start("same installer"); len(created) != 1 || created[0].Name != "mcsd-s1" {
		t.Fatalf("start with installer X created %v, want only the launch container", specSummary(created))
	}
	plant(t, installer, "installer Y")
	if created := start("another installer"); len(created) != 1 || created[0].Name != forgeInstallID ||
		!reflect.DeepEqual(created[0].Cmd, wantInstallCmd) {
		t.Fatalf("start with installer Y created %v, want only the installer running %q", specSummary(created), wantInstallCmd)
	}
}

// An install whose failed attempt left an args file the cleanup cannot remove
// does not read as installed, during its retries or at the next start (issue
// #3355). PR #3353's retry refused to go on over such a file; the final snapshot
// then saved it, and the next start launched it. Now each retry runs the
// installer again, its cleanup failure logged against the server as Start's is
// (issue #3354), and the next start runs it too.
func TestForgeStartAfterAFailedInstallLeftAnArgsFileReinstalls(t *testing.T) {
	shrinkInstallBackoff(t)
	orig := forgeCleanUnlinkAt
	t.Cleanup(func() { forgeCleanUnlinkAt = orig })
	// No install output can be removed; the record of a completed install can.
	forgeCleanUnlinkAt = func(dirFd int, name string, flags int) error {
		if name == execution.ForgeInstalledMarker {
			return orig(dirFd, name, flags)
		}
		return unix.EACCES
	}

	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.waitGates[forgeInstallID] = make(chan waitResult, 3)
	for range 3 {
		docker.waitGates[forgeInstallID] <- waitResult{code: 1}
	}
	// Every failed attempt "wrote" its args file before it died.
	docker.onCreateHook = func(CreateSpec) { writeArgsfile(t, dir) }
	d, logged := forgeLoggingDriver(docker)

	failed, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("first Start: %v", err)
	}
	if ev := drainToEvent(t, failed.Events(), execution.StateCrashed); !strings.Contains(ev.Detail, "after 3 attempts") {
		t.Fatalf("crash detail = %q, want the installer's own failure after 3 attempts", ev.Detail)
	}
	awaitStreamClosed(t, failed.Events())
	attempts := docker.created()
	for n, spec := range attempts {
		if spec.Name != forgeInstallID || !reflect.DeepEqual(spec.Cmd, wantInstallCmd) {
			t.Fatalf("attempt %d: container %s Cmd = %q, want %s running %q", n, spec.Name, spec.Cmd, forgeInstallID, wantInstallCmd)
		}
	}
	// Start found nothing to clean in the empty working set, so this line can only
	// be a retry's.
	if !hasCleanupFailure(logged.String()) {
		t.Fatalf("worker log = %q, want the retry's cleanup failure warned about against the server", logged.String())
	}

	docker.mu.Lock()
	delete(docker.waitGates, forgeInstallID)
	docker.mu.Unlock()
	next, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("next Start: %v", err)
	}
	created := docker.created()[len(attempts):]
	if len(created) != 1 || created[0].Name != forgeInstallID || !reflect.DeepEqual(created[0].Cmd, wantInstallCmd) {
		t.Fatalf("next start created %v, want only the installer running %q", specSummary(created), wantInstallCmd)
	}
	docker.exit(forgeInstallID, 0, nil)
	drainTo(t, next.Events(), execution.StateRunning)
	docker.exit("mcsd-s1", 0, nil)
	awaitStreamClosed(t, next.Events())
}

// hasCleanupFailure reports whether logged holds the warning of a stale-artifact
// cleanup refused with EACCES, against server s1.
func hasCleanupFailure(logged string) bool {
	for _, line := range strings.Split(logged, "\n") {
		if strings.Contains(line, "level=WARN") && strings.Contains(line, "failed to clean stale Forge artifacts before install") &&
			strings.Contains(line, "server_id=s1") && strings.Contains(line, unix.EACCES.Error()) {
			return true
		}
	}
	return false
}

// A start after one whose installer the daemon did not answer, while that
// installer still runs and has already written its args file, reads the working
// set only once the leftover/quiescence gate has ended the installer (issue
// #3355). It then runs the installer: the one the gate stopped never completed.
// Planned before the gate, the start took the launch path, the create's gate
// stopped the installer mid-install, and the server launched on that tree.
func TestForgeStartPlansAfterTheGateEndsAnInstallerThatWroteItsArgsFile(t *testing.T) {
	dir := t.TempDir()
	writeArgsfile(t, dir)
	docker := recordedRunningInstaller()
	d := forgeDriver(docker)
	d.unremoved.add("s1", forgeInstallID)

	orig := launchStatAt
	t.Cleanup(func() { launchStatAt = orig })
	var (
		once         sync.Once
		endedAtFirst bool
	)
	launchStatAt = func(dirFd int, name string, st *unix.Stat_t, flags int) error {
		once.Do(func() { endedAtFirst = docker.wasRemoved(forgeInstallID) })
		return orig(dirFd, name, st, flags)
	}

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if !endedAtFirst {
		t.Error("the launch planning read the working set before the gate ended the recorded installer")
	}
	created := docker.created()
	if len(created) != 1 || created[0].Name != forgeInstallID || !reflect.DeepEqual(created[0].Cmd, wantInstallCmd) {
		t.Fatalf("created %v, want only the installer running %q", specSummary(created), wantInstallCmd)
	}
	writeArgsfile(t, dir)
	docker.exit(forgeInstallID, 0, nil)
	drainTo(t, inst.Events(), execution.StateRunning)
	docker.exit("mcsd-s1", 0, nil)
	awaitStreamClosed(t, inst.Events())
}

// A stop's final snapshot ends a recorded installer before it packs (issue
// #4053), and so publishes the tree that installer left: here its args file and
// nothing of a completed install. The server's next start, on whichever Worker
// hydrates that tree, runs the installer rather than launching it (issue #3355).
func TestForgeStartOnATreeAFinalSnapshotTookMidInstallReinstalls(t *testing.T) {
	dir := t.TempDir()
	writeArgsfile(t, dir)
	docker := recordedRunningInstaller()
	d := forgeDriver(docker)
	d.unremoved.add("s1", forgeInstallID)
	if err := d.EndLeftovers(context.Background(), "s1", dir); err != nil {
		t.Fatalf("EndLeftovers: %v", err)
	}

	next := forgeDriver(docker)
	inst, err := next.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	created := docker.created()
	if len(created) != 1 || created[0].Name != forgeInstallID || !reflect.DeepEqual(created[0].Cmd, wantInstallCmd) {
		t.Fatalf("created %v, want only the installer running %q", specSummary(created), wantInstallCmd)
	}
	writeArgsfile(t, dir)
	docker.exit(forgeInstallID, 0, nil)
	drainTo(t, inst.Events(), execution.StateRunning)
	docker.exit("mcsd-s1", 0, nil)
	awaitStreamClosed(t, inst.Events())
}

// recordedRunningInstaller is a daemon still running the installer of a start it
// did not answer, which the driver recorded (issue #3645).
func recordedRunningInstaller() *forgeFakeDocker {
	docker := newForgeFakeDocker()
	docker.reportsState = true
	docker.exited[forgeInstallID] = make(chan struct{})
	docker.present = map[string]bool{forgeInstallID: true}
	docker.running = map[string]bool{forgeInstallID: true}
	return docker
}

// fingerprintOf is the fingerprint the driver records for an installer holding
// content.
func fingerprintOf(content string) string {
	sum := sha256.Sum256([]byte(content))
	return hex.EncodeToString(sum[:])
}

// specSummary names each created container with its command, for a failure
// message.
func specSummary(specs []CreateSpec) []string {
	out := make([]string, 0, len(specs))
	for _, s := range specs {
		out = append(out, fmt.Sprintf("%s %q", s.Name, s.Cmd))
	}
	return out
}
