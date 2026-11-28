package instancemanager

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// The edits a launch carries are the player-group files the API regenerated
// for a change made while the server ran (issue #3271). These tests pin where
// the Worker writes them: after a restart's stop, before the process starts,
// and never as a launch that goes ahead on the files they were to replace.

// opsProbeDriver records what ops.json holds in the working dir each time an
// instance is started and each time one is stopped.
type opsProbeDriver struct {
	fakeDriver
	mu   sync.Mutex
	seen []string
}

func (d *opsProbeDriver) Start(ctx context.Context, spec execution.InstanceSpec) (execution.Instance, error) {
	d.note("start", spec.WorkingDir)
	inst, err := d.fakeDriver.Start(ctx, spec)
	if err != nil {
		return nil, err
	}
	return &opsProbeInstance{fakeInstance: inst.(*fakeInstance), driver: d, dir: spec.WorkingDir}, nil
}

func (d *opsProbeDriver) note(event, dir string) {
	content, err := os.ReadFile(filepath.Join(dir, "ops.json"))
	if errors.Is(err, os.ErrNotExist) {
		content = []byte("<none>")
	} else if err != nil {
		content = []byte("<" + err.Error() + ">")
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	d.seen = append(d.seen, event+":"+string(content))
}

func (d *opsProbeDriver) events() []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return slices.Clone(d.seen)
}

type opsProbeInstance struct {
	*fakeInstance
	driver *opsProbeDriver
	dir    string
}

func (i *opsProbeInstance) Stop(ctx context.Context, graceful bool, preFallback ...func(context.Context) bool) error {
	i.driver.note("stop", i.dir)
	return i.fakeInstance.Stop(ctx, graceful, preFallback...)
}

func writeOps(t *testing.T, dir, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, "ops.json"), []byte(content), 0o640); err != nil {
		t.Fatal(err)
	}
}

func opsEdit(content string) []session.FileEdit {
	return []session.FileEdit{{Path: "ops.json", Content: []byte(content)}}
}

func restartCmd(edits []session.FileEdit) session.Command {
	return session.Command{CommandID: "r1", ServerID: s1, Kind: "RestartServer", LaunchEdits: edits}
}

// A start launches on the files its edits wrote. The edits are that start's
// alone: a later restart that carries none relaunches on what the game left.
func TestStartWritesItsEditsBeforeTheLaunch(t *testing.T) {
	d := &opsProbeDriver{}
	m := newManager(t, d, nil)
	dir := seedScratch(t, m, s1)
	writeOps(t, dir, "stale")

	start := startCmd()
	start.LaunchEdits = opsEdit("fresh")
	if res := m.Handle(context.Background(), start); !res.Success {
		t.Fatalf("start = %+v, want success", res)
	}
	writeOps(t, dir, "game")
	if res := m.Handle(context.Background(), restartCmd(nil)); !res.Success {
		t.Fatalf("restart = %+v, want success", res)
	}

	want := []string{"start:fresh", "stop:game", "start:game"}
	if got := d.events(); !slices.Equal(got, want) {
		t.Fatalf("ops.json at each start and stop = %v, want %v", got, want)
	}
}

// A restart writes its edits once the stop has confirmed, so the running server
// cannot write the file over them, and before the relaunch loads it.
func TestRestartWritesItsEditsAfterTheStopAndBeforeTheRelaunch(t *testing.T) {
	d := &opsProbeDriver{}
	m := newManager(t, d, nil)
	dir := seedScratch(t, m, s1)
	writeOps(t, dir, "stale")
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("start = %+v, want success", res)
	}

	res := m.Handle(context.Background(), restartCmd(opsEdit("fresh")))
	if !res.Success {
		t.Fatalf("restart = %+v, want success", res)
	}

	want := []string{"start:stale", "stop:stale", "start:fresh"}
	if got := d.events(); !slices.Equal(got, want) {
		t.Fatalf("ops.json at each start and stop = %v, want %v", got, want)
	}
}

// A restart whose edit cannot be written fails with the edit's coded refusal and
// leaves the server stopped: relaunching would load the file the edit was to
// replace. The id is free again for the start the API sends next.
func TestRestartWhoseEditFailsLeavesTheServerStopped(t *testing.T) {
	d := &opsProbeDriver{}
	m := newManager(t, d, nil)
	dir := seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("start = %+v, want success", res)
	}
	first := d.inst
	// What the server's own code can put at the name.
	if err := os.Mkdir(filepath.Join(dir, "ops.json"), 0o750); err != nil {
		t.Fatal(err)
	}

	res := m.Handle(context.Background(), restartCmd(opsEdit("fresh")))

	if res.Success || res.ErrorCode != session.CommandErrorFileAccessDenied ||
		res.FileAccessReason != session.FileAccessReasonIsADirectory {
		t.Fatalf("restart = %+v, want FILE_ACCESS_DENIED / IS_A_DIRECTORY", res)
	}
	if res.CommandID != "r1" {
		t.Fatalf("restart result CommandID = %q, want r1", res.CommandID)
	}
	if stopped, _ := first.wasStopped(); !stopped {
		t.Fatal("restart did not stop the old instance before the edit")
	}
	if n := d.startCount(); n != 1 {
		t.Fatalf("driver started %d times, want 1 (no relaunch)", n)
	}
	if err := os.Remove(filepath.Join(dir, "ops.json")); err != nil {
		t.Fatal(err)
	}
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("start after the failed restart = %+v, want success (the id was released)", res)
	}
}

// A start whose edit cannot be written launches nothing and frees the id.
func TestStartWhoseEditFailsLaunchesNothing(t *testing.T) {
	d := &opsProbeDriver{}
	m := newManager(t, d, nil)
	dir := seedScratch(t, m, s1)
	if err := os.Mkdir(filepath.Join(dir, "ops.json"), 0o750); err != nil {
		t.Fatal(err)
	}
	start := startCmd()
	start.LaunchEdits = opsEdit("fresh")

	res := m.Handle(context.Background(), start)

	if res.Success || res.ErrorCode != session.CommandErrorFileAccessDenied ||
		res.FileAccessReason != session.FileAccessReasonIsADirectory {
		t.Fatalf("start = %+v, want FILE_ACCESS_DENIED / IS_A_DIRECTORY", res)
	}
	if n := d.startCount(); n != 0 {
		t.Fatalf("driver started %d times, want 0", n)
	}
	if res := m.Handle(context.Background(), startCmd()); res.ErrorCode == session.CommandErrorBusy {
		t.Fatalf("start after the failed one = %+v: the id is still reserved", res)
	}
}

// The edits are written past the working-set guard, so a start over a working
// set the Worker does not hold is refused as before and the edits do not make a
// working dir for it: the API's replay hydrates first (issue #2499).
func TestStartEditsDoNotMakeAnAbsentWorkingSet(t *testing.T) {
	d := &opsProbeDriver{}
	m := newManager(t, d, nil)
	start := startCmd()
	start.LaunchEdits = opsEdit("fresh")

	res := m.Handle(context.Background(), start)

	if res.Success || res.ErrorCode != session.CommandErrorServerNotFound {
		t.Fatalf("start = %+v, want the working-set-absent refusal", res)
	}
	if _, err := os.Stat(filepath.Join(m.scratchDir, s1)); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("working dir after the refused start: %v, want it absent", err)
	}
}

// An edit that could never be written is refused before the restart takes the
// instance, so the running server is not stopped for it.
func TestRestartWithAnEditOutsideTheWorkingSetLeavesTheServerRunning(t *testing.T) {
	d := &opsProbeDriver{}
	m := newManager(t, d, nil)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("start = %+v, want success", res)
	}

	res := m.Handle(context.Background(), restartCmd([]session.FileEdit{{Path: "../escape", Content: []byte("[]")}}))

	if res.Success || res.ErrorCode != session.CommandErrorFileAccessDenied {
		t.Fatalf("restart = %+v, want FILE_ACCESS_DENIED", res)
	}
	if stopped, _ := d.inst.wasStopped(); stopped {
		t.Fatal("restart stopped the server for an edit it then refused")
	}
}
