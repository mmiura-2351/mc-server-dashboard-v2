package instancemanager

import (
	"context"
	"log/slog"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// These tests pin what Close does to a running snapshot's save-off bracket (issue
// #3176): it cancels the snapshot first, then restores the save-on it owes, within
// closingSaveOnTimeout. Without it the save-on sat on a session lane nothing joins,
// so a Worker shutdown mid-pack left a surviving server with auto-save off until
// the next boot.

// gatedRcon is one server's RCON as the Worker meets it since issue #4257: the
// quiesce's connection and every redial of it run one command at a time through
// the server's gate, and a command waiting for the gate gives up with its context
// having written nothing (rcon.Client.Execute). Lines are recorded in the order
// the server receives them. It is safe for concurrent use: after Close cancels a
// snapshot, Close, the command and the snapshot's own work may each send save-on.
type gatedRcon struct {
	gate chan struct{}
	// holdSaveOff, when set, holds save-off on the wire, gate taken, until released,
	// whatever its context says. holdSaveAll, when set, holds save-all before it
	// takes the gate, so the snapshot's work cannot reach its own save-on.
	holdSaveOff *stall
	holdSaveAll *stall

	mu       sync.Mutex
	wire     []string // every line, in the order the server received it
	redialed []string // the lines that arrived on a redialed connection
	// cmdCtx is the snapshot command's context, captured by captureCmdCtx, and
	// liveSaveOns counts the save-ons that arrived while it was not yet done.
	cmdCtx      context.Context
	liveSaveOns int
}

func newGatedRcon() *gatedRcon { return &gatedRcon{gate: make(chan struct{}, 1)} }

type gatedConn struct {
	r        *gatedRcon
	redialed bool
}

func (c gatedConn) Execute(ctx context.Context, line string) (string, error) {
	if line == "save-all" && c.r.holdSaveAll != nil {
		c.r.holdSaveAll.wait()
	}
	select {
	case c.r.gate <- struct{}{}:
	case <-ctx.Done():
		return "", ctx.Err()
	}
	defer func() { <-c.r.gate }()
	if line == "save-off" && c.r.holdSaveOff != nil {
		c.r.holdSaveOff.wait()
	}
	c.r.mu.Lock()
	defer c.r.mu.Unlock()
	c.r.wire = append(c.r.wire, line)
	if c.redialed {
		c.r.redialed = append(c.r.redialed, line)
	}
	if line == "save-on" && c.r.cmdCtx != nil && c.r.cmdCtx.Err() == nil {
		c.r.liveSaveOns++
	}
	return "ok", nil
}

// Redial reconnects with the open's own credentials, as rcon.Client.Redial does.
func (c gatedConn) Redial(context.Context) (execution.ServerControl, error) {
	return gatedConn{r: c.r, redialed: true}, nil
}

func (c gatedConn) Close() error { return nil }

func (r *gatedRcon) lines() (wire, redialed []string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	return slices.Clone(r.wire), slices.Clone(r.redialed)
}

// captureCmdCtx makes m's snapshot commands run under a context r records, with no
// deadline of its own: only the session or Close can end it.
func (r *gatedRcon) captureCmdCtx(m *Manager) {
	m.snapshotContextHook = func(ctx context.Context, _ bool) (context.Context, context.CancelFunc) {
		c, cancel := context.WithCancel(ctx)
		r.mu.Lock()
		r.cmdCtx = c
		r.mu.Unlock()
		return c, cancel
	}
}

// awaitCmdCtxDone waits until the snapshot command's context is done.
func (r *gatedRcon) awaitCmdCtxDone(t *testing.T) {
	t.Helper()
	r.mu.Lock()
	c := r.cmdCtx
	r.mu.Unlock()
	if c == nil {
		t.Fatal("no snapshot command took a context")
	}
	select {
	case <-c.Done():
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not cancel the running snapshot")
	}
}

// newClosingSnapshotManager starts s1 on a manager whose RCON is r and whose log
// goes to the returned handler. The returned counter counts the RCON opens, each
// of which first waits for holdOpen when set.
func newClosingSnapshotManager(t *testing.T, r *gatedRcon, tr *fakeTransfer, holdOpen *stall) (*Manager, *atomic.Int32, *syncSlogHandler) {
	t.Helper()
	h := &syncSlogHandler{}
	m := newManager(t, &fakeDriver{}, gatedConn{r: r}).WithTransfer(tr).WithLogger(slog.New(h))
	m.fsckRetryDelay = 0 // the body's restore backoff
	startRunning(t, m)
	r.captureCmdCtx(m)
	opens := &atomic.Int32{}
	m.openControl = func(context.Context, string, string, string) (execution.ServerControl, error) {
		opens.Add(1)
		if holdOpen != nil {
			holdOpen.wait()
		}
		return gatedConn{r: r}, nil
	}
	return m, opens, h
}

// goClose runs Close on its own goroutine and returns a channel closed when it returns.
func goClose(m *Manager) <-chan struct{} {
	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	return closed
}

func awaitClosed(t *testing.T, closed <-chan struct{}, bound time.Duration) {
	t.Helper()
	select {
	case <-closed:
	case <-time.After(bound):
		t.Fatalf("Close did not return within %v", bound)
	}
}

// Done when 1 and 2: with the pack blocked, Close returns while the pack is still
// blocked, and by then a save-on has reached the server over a connection redialed
// with the quiesce's credentials, without reading server.properties again. Every
// save-on arrives after the snapshot's context is done: Close cancels first, so
// whatever the pack reads after the save-on can never reach the store.
func TestCloseCancelsARunningSnapshotThenRestoresSaveOn(t *testing.T) {
	r := newGatedRcon()
	pack := newStall(t)
	m, opens, h := newClosingSnapshotManager(t, r, &fakeTransfer{gen: 7, stallPack: pack.wait}, nil)
	released := awaitSnapshotReleased(m)

	done := goHandle(m, snapshotCmd())
	awaitEnter(t, pack.entered)
	awaitClosed(t, goClose(m), 5*time.Second)

	wire, redialed := r.lines()
	if !slices.Contains(redialed, "save-on") {
		t.Fatalf("rcon lines = %v, redialed %v; want Close to have restored save-on on a redialed connection", wire, redialed)
	}
	// The command also restores save-on once Close cancels it; this is Close's own.
	if n := logged(h, slog.LevelWarn, "worker closing: cancelled the running snapshot and re-enabled auto-save"); n != 1 {
		t.Fatalf("Close's restore WARN logged %d times, want 1", n)
	}
	if n := opens.Load(); n != 1 {
		t.Fatalf("rcon opens = %d, want 1: the restore must redial, not read server.properties again", n)
	}
	r.mu.Lock()
	live := r.liveSaveOns
	r.mu.Unlock()
	if live != 0 {
		t.Fatalf("%d save-on(s) arrived while the snapshot was still running; want Close to cancel it first", live)
	}

	// The command answers before the pack is released: the fake pack and upload
	// ignore their context, so a body released first could still publish and win.
	assertFailed(t, awaitAnswer(t, done))
	pack.unblock()
	awaitFinished(t, released, 10*time.Second) // a fake pack and upload, no files
}

// Done when 3: a quiesce whose RCON open is still held when Close runs has armed
// nothing, so Close has nothing to restore. Once released it must not write
// save-off either: nothing would restore that one.
func TestASnapshotWhoseRconOpenOutlastsCloseSendsNoSaveOff(t *testing.T) {
	r := newGatedRcon()
	open := newStall(t)
	m, _, _ := newClosingSnapshotManager(t, r, &fakeTransfer{gen: 7}, open)
	released := awaitSnapshotReleased(m)

	done := goHandle(m, snapshotCmd())
	awaitEnter(t, open.entered)
	awaitClosed(t, goClose(m), 5*time.Second)
	open.unblock()
	awaitCompleted(t, done)
	awaitFinished(t, released, 120*time.Second) // a snapshot that ran on packs and stamps

	if wire, _ := r.lines(); slices.Contains(wire, "save-off") || slices.Contains(wire, "save-on") {
		t.Fatalf("rcon lines = %v, want neither save-off nor save-on once the Worker is closing", wire)
	}
}

// Done when 4, released within the budget: Close's own save-on waits for the
// save-off still on the wire, so the server receives it after the save-off, never
// before, and Close returns only once it has. The snapshot's work is held at its
// save-all until then, so its own save-on cannot stand in for Close's: in
// production nothing waits for that lane.
func TestCloseRestoresSaveOnAfterAHeldSaveOffReturns(t *testing.T) {
	r := newGatedRcon()
	r.holdSaveOff = newStall(t)
	r.holdSaveAll = newStall(t)
	m, _, h := newClosingSnapshotManager(t, r, &fakeTransfer{gen: 7}, nil)
	released := awaitSnapshotReleased(m)

	done := goHandle(m, snapshotCmd())
	awaitEnter(t, r.holdSaveOff.entered)
	closed := goClose(m)
	r.awaitCmdCtxDone(t)
	r.holdSaveOff.unblock()
	awaitClosed(t, closed, 5*time.Second)

	wire, _ := r.lines()
	off := slices.Index(wire, "save-off")
	on := slices.Index(wire, "save-on")
	if off < 0 || on < off {
		t.Fatalf("rcon lines = %v, want save-off and every save-on after it", wire)
	}
	if n := logged(h, slog.LevelWarn, "worker closing: cancelled the running snapshot and re-enabled auto-save"); n != 1 {
		t.Fatalf("Close's restore WARN logged %d times, want 1", n)
	}

	r.holdSaveAll.unblock()
	assertFailed(t, awaitAnswer(t, done))
	awaitFinished(t, released, 120*time.Second) // a released settle scan reads the region dir
}

// Done when 4, never released: Close does not wait past its budget, sends no
// save-on that the save-off could overtake, and says so at ERROR. The server is
// left to the next boot's sweepSaveOn.
func TestCloseDeclinesTheSaveOnWhenTheSaveOffNeverReturns(t *testing.T) {
	r := newGatedRcon()
	r.holdSaveOff = newStall(t)
	m, _, h := newClosingSnapshotManager(t, r, &fakeTransfer{gen: 7}, nil)
	m.closingSaveOnTimeout = 100 * time.Millisecond
	released := awaitSnapshotReleased(m)

	done := goHandle(m, snapshotCmd())
	awaitEnter(t, r.holdSaveOff.entered)
	awaitClosed(t, goClose(m), 5*time.Second)

	if wire, _ := r.lines(); slices.Contains(wire, "save-on") {
		t.Fatalf("rcon lines = %v, want no save-on while the save-off is still on the wire", wire)
	}
	if n := logged(h, slog.LevelError, "worker closing: auto-save NOT restored on a cancelled snapshot; the server never confirmed its save-off"); n != 1 {
		t.Fatalf("Close's decline ERROR logged %d times, want 1", n)
	}

	r.holdSaveOff.unblock()
	assertFailed(t, awaitAnswer(t, done))
	awaitFinished(t, released, 120*time.Second) // a released settle scan reads the region dir
}
