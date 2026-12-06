package instancemanager

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/regionfsck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// saveOnRecorder is a concurrency-safe openControl. fakeControl cannot stand in
// here: the shutdown restore dials on its own goroutine while the stop that
// opened the bracket is still inside the driver, so two brackets append RCON
// lines at once and an unsynchronised recorder is a data race the -race build
// fails on rather than a fixture. failLines maps a command line to the error
// Execute returns for it, so a test can fail one step of the flush.
type saveOnRecorder struct {
	mu        sync.Mutex
	lines     []string
	byServer  map[string][]string
	failLines map[string]error
	// blockLines holds a command ON THE WIRE until its channel is closed, and records
	// it only then, so the recorded order is the order the server would have seen. It
	// is how a test puts the ledger and the wire out of step deliberately: the entry
	// exists, the write does not.
	blockLines map[string]chan struct{}
	// blocked names the lines that have entered a hold, so a test anchors on the write
	// being in flight instead of on a sleep.
	blocked map[string]bool
}

func (r *saveOnRecorder) open(_ context.Context, serverID, _, _ string) (execution.ServerControl, error) {
	return recordedControl{rec: r, serverID: serverID}, nil
}

type recordedControl struct {
	rec      *saveOnRecorder
	serverID string
}

func (c recordedControl) Execute(_ context.Context, line string) (string, error) {
	c.rec.mu.Lock()
	hold := c.rec.blockLines[line]
	if hold != nil {
		if c.rec.blocked == nil {
			c.rec.blocked = map[string]bool{}
		}
		c.rec.blocked[line] = true
	}
	c.rec.mu.Unlock()
	if hold != nil {
		<-hold
	}

	c.rec.mu.Lock()
	c.rec.lines = append(c.rec.lines, line)
	if c.rec.byServer == nil {
		c.rec.byServer = map[string][]string{}
	}
	c.rec.byServer[c.serverID] = append(c.rec.byServer[c.serverID], line)
	err := c.rec.failLines[line]
	c.rec.mu.Unlock()
	if err != nil {
		return "", err
	}
	return "ok", nil
}

func (c recordedControl) Close() error { return nil }

// hasFor / allFor scope the recorder to one server, for the tests that drive two at
// once (a parked converger holding Close in its join while an operator stop arms a
// bracket beside it).
func (r *saveOnRecorder) hasFor(serverID, line string) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	for _, l := range r.byServer[serverID] {
		if l == line {
			return true
		}
	}
	return false
}

func (r *saveOnRecorder) allFor(serverID string) []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]string(nil), r.byServer[serverID]...)
}

// indexFor reports where line landed in serverID's sequence, or -1. The ORDER is the
// assertion for the send leg: a save-on recorded before the save-off it undoes leaves
// auto-save off however many commands follow.
func (r *saveOnRecorder) indexFor(serverID, line string) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	for i, l := range r.byServer[serverID] {
		if l == line {
			return i
		}
	}
	return -1
}

// release frees a held line, and releaseAll every one of them for a cleanup that must
// not leave a lane parked inside a write. Both are idempotent via the nil-out, so a
// test can release in the body AND register the cleanup.
func (r *saveOnRecorder) release(line string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if hold := r.blockLines[line]; hold != nil {
		close(hold)
		r.blockLines[line] = nil
	}
}

func (r *saveOnRecorder) releaseAll() {
	r.mu.Lock()
	lines := make([]string, 0, len(r.blockLines))
	for line := range r.blockLines {
		lines = append(lines, line)
	}
	r.mu.Unlock()
	for _, line := range lines {
		r.release(line)
	}
}

// awaitBlockedLine waits until line is being held on the wire, so a test anchors on
// the write being in flight rather than on a sleep.
func awaitBlockedLine(t *testing.T, rec *saveOnRecorder, line string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		rec.mu.Lock()
		held := rec.blocked[line]
		rec.mu.Unlock()
		if held {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("%q never reached its hold; rcon lines = %v", line, rec.all())
}

func (r *saveOnRecorder) count(line string) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	n := 0
	for _, l := range r.lines {
		if l == line {
			n++
		}
	}
	return n
}

func (r *saveOnRecorder) has(line string) bool { return r.count(line) > 0 }

// all copies the recorded lines so a failure message names the sequence that was
// actually issued.
func (r *saveOnRecorder) all() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]string(nil), r.lines...)
}

// awaitLine waits for the recorder to observe line, reporting what was issued
// instead when it does not arrive. waitFor's own message ("condition not met")
// cannot say which bracket is missing.
func awaitLine(t *testing.T, rec *saveOnRecorder, line, why string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if rec.has(line) {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("rcon lines = %v, want %q: %s", rec.all(), line, why)
}

// flushGatedInstance runs the pre-stop flush and then PARKS inside the driver
// Stop, holding the manager in exactly the window this issue is about: the
// flush's save-off has disabled auto-save on a server that is still running, and
// nothing re-enables it until the escalation resolves one way or the other. In
// production that window is the containerdriver's escalation — the kill call plus
// the post-kill exit confirmation, up to 60 s after a flush that succeeded and
// ~160 s after one that did not.
type flushGatedInstance struct {
	*fakeInstance
	stopEntered chan struct{}
	release     chan struct{}
	releaseOnce sync.Once
	// stopErr is what Stop returns once released: an error models the survived-kill
	// orphan a retry keeps working, nil the stop that finally confirmed termination.
	stopErr error
}

func newFlushGatedInstance(id string, stopErr error) *flushGatedInstance {
	return &flushGatedInstance{
		fakeInstance: newFakeInstance(id),
		stopEntered:  make(chan struct{}, 1),
		release:      make(chan struct{}),
		stopErr:      stopErr,
	}
}

func (i *flushGatedInstance) Stop(ctx context.Context, graceful bool, preFallback ...func(context.Context) bool) error {
	// Run the flush before the terminate, exactly as the real containerdriver does
	// on the graceful path (#1007) — it is what issues the save-off.
	if graceful && len(preFallback) > 0 && preFallback[0] != nil {
		_ = preFallback[0](ctx)
	}
	select {
	case i.stopEntered <- struct{}{}:
	default:
	}
	<-i.release
	if i.stopErr != nil {
		return i.stopErr
	}
	return i.fakeInstance.Stop(ctx, graceful)
}

// releaseStop lets the parked Stop finish. It is idempotent so a test can
// register it as a cleanup AND call it in the body: a t.Fatal with the stop still
// parked would otherwise hang the cleanup's Close on a goroutine nothing releases.
func (i *flushGatedInstance) releaseStop() { i.releaseOnce.Do(func() { close(i.release) }) }

// flushGatedDriver hands out one flushGatedInstance, so the OPERATOR stop lane can
// be parked in the same window the converger's retry is.
type flushGatedDriver struct{ inst *flushGatedInstance }

func (d *flushGatedDriver) Start(_ context.Context, spec execution.InstanceSpec) (execution.Instance, error) {
	d.inst = newFlushGatedInstance(spec.ServerID, errors.New("driver: process survived kill"))
	return d.inst, nil
}

// gatedDialControl is an openControl whose dial can be ARMED to block, modeling a
// server that TCP-accepts but never finishes the RCON handshake. A fixture that
// answers instantly cannot show whether Close waited for the restore to land, so
// the slow dial is the whole point. It honours ctx exactly as rcon.Dial does
// (DialContext plus a handshake deadline), which is also what lets a BOUNDED
// restore give up on its own.
//
// Dials before arm() answer instantly, so the stop's own flush is never gated, and
// onlyServer (when set) confines the gate to one id so a second server's flush can
// run to completion beside a blocked one.
type gatedDialControl struct {
	rec         *saveOnRecorder
	gate        atomic.Bool
	onlyServer  string
	dialEntered chan struct{}
	release     chan struct{}
	releaseOnce sync.Once
}

func newGatedDialControl(rec *saveOnRecorder) *gatedDialControl {
	return &gatedDialControl{rec: rec, dialEntered: make(chan struct{}, 1), release: make(chan struct{})}
}

func (g *gatedDialControl) arm() { g.gate.Store(true) }

func (g *gatedDialControl) open(ctx context.Context, serverID, _, _ string) (execution.ServerControl, error) {
	answer := recordedControl{rec: g.rec, serverID: serverID}
	if !g.gate.Load() || (g.onlyServer != "" && serverID != g.onlyServer) {
		return answer, nil
	}
	select {
	case g.dialEntered <- struct{}{}:
	default:
	}
	select {
	case <-g.release:
		return answer, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func (g *gatedDialControl) releaseDial() { g.releaseOnce.Do(func() { close(g.release) }) }

// newSaveOnManager builds a manager whose RCON goes through open. It registers no
// Close: every test here closes explicitly and has to release its parked stop
// first, so the cleanup is per-test.
func newSaveOnManager(t *testing.T, d execution.ExecutionDriver, open controlFunc) *Manager {
	t.Helper()
	m := New(map[string]execution.ExecutionDriver{"container": d}, t.TempDir(), regionfsck.Checker{}, open)
	m.settlePollInterval = 0
	return m
}

// A retry stop quiesces the world with save-off and re-enables it only once the
// escalation has resolved (restoreSaveOnAfterFailedStop). A Worker that went down
// inside that window left a SURVIVING Minecraft container with auto-save off: the
// container is not a Compose service, so nothing stops it on the way out, and the
// repair arrived only at the next Worker boot (containerdriver.sweepSaveOn,
// #1710) — which an explicit stop or `docker compose down` never brings. Close
// closes the bracket itself now, at the moment the shutdown starts (issue #3166).
//
// The assertion is made while the stop is STILL PARKED, and that is what makes it
// a pin on the timing rather than merely on the call: the parked escalation is
// what Close is waiting for, so a restore issued after that Wait could not appear
// here.
func TestCloseRestoresSaveOnForAConvergerStopStillInFlight(t *testing.T) {
	rec := &saveOnRecorder{}
	m := newSaveOnManager(t, &fakeDriver{}, rec.open)
	shrinkOrphanConverger(m)
	seedScratch(t, m, s1)
	inst := newFlushGatedInstance(s1, errors.New("driver: process survived kill"))
	t.Cleanup(func() { inst.releaseStop(); m.Close() })

	m.recordOrphan(s1, inst, "container", "1.21")
	awaitEnter(t, inst.stopEntered)
	if !rec.has("save-off") {
		t.Fatalf("rcon lines = %v, want the retry stop's flush to have issued save-off", rec.all())
	}
	if rec.has("save-on") {
		t.Fatalf("rcon lines = %v, want no save-on before the shutdown", rec.all())
	}

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()

	awaitLine(t, rec, "save-on",
		"the shutdown must re-enable auto-save while the stop is still escalating, not after it")

	inst.releaseStop()
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once the parked retry stop finished")
	}
}

// The same window on the OPERATOR lane. Close waits for this stop now, as it waits
// for the converger's (#3168), and its drain still re-enables auto-save at the
// moment the shutdown starts rather than after the escalation: the drain is keyed
// on the outstanding save-off rather than on which lane issued it, so this lane is
// covered by the same code (issue #3166).
func TestCloseRestoresSaveOnForAnOperatorStopStillInFlight(t *testing.T) {
	rec := &saveOnRecorder{}
	d := &flushGatedDriver{}
	m := newSaveOnManager(t, d, rec.open)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	t.Cleanup(func() { inst.releaseStop(); m.Close() })

	stopped := make(chan session.CommandResult, 1)
	go func() {
		stopped <- m.Handle(context.Background(),
			session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"})
	}()
	awaitEnter(t, inst.stopEntered)
	if !rec.has("save-off") {
		t.Fatalf("rcon lines = %v, want the operator stop's flush to have issued save-off", rec.all())
	}
	if rec.has("save-on") {
		t.Fatalf("rcon lines = %v, want no save-on before the shutdown", rec.all())
	}

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()

	awaitLine(t, rec, "save-on",
		"the shutdown must re-enable auto-save while the operator stop is still escalating, not after it")

	inst.releaseStop()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("the operator stop did not return once released")
	}
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return")
	}
}

// Close must not merely ISSUE the restore, it must not return until the save-on
// has landed: the process exits the moment run() returns (main.go), which kills a
// restore still in flight — so a shutdown that left it unjoined would have moved
// the loss rather than fixed it.
//
// A fixture that answers instantly cannot show this, which is why the dial is
// gated here: the test proves Close is still inside itself while the restore is
// parked in the dial, then releases it and requires the save-on to be recorded by
// the time Close returns. Close joins the stop (#3168), so the stop confirms
// termination and has returned before that check, leaving the restore the ONLY
// thing that can be holding Close.
func TestCloseWaitsForTheShutdownRestoreToLand(t *testing.T) {
	rec := &saveOnRecorder{}
	gate := newGatedDialControl(rec)
	d := &flushGatedDriver{}
	m := newSaveOnManager(t, d, gate.open)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	// The released stop confirms termination, so it runs no restore of its own
	// through the gated dial.
	inst.stopErr = nil
	t.Cleanup(func() { gate.releaseDial(); inst.releaseStop(); m.Close() })

	stopped := make(chan session.CommandResult, 1)
	go func() {
		stopped <- m.Handle(context.Background(),
			session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"})
	}()
	awaitEnter(t, inst.stopEntered)
	// From here every dial blocks: the flush already has its connection, so the next
	// one is the shutdown restore's.
	gate.arm()

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	awaitEnter(t, gate.dialEntered)

	inst.releaseStop()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("the operator stop did not return once released")
	}
	select {
	case <-closed:
		t.Fatal("Close returned while its save-on was still dialing: the process exit that follows kills the restore")
	case <-time.After(50 * time.Millisecond):
	}

	gate.releaseDial()
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once the restore completed")
	}
	if !rec.has("save-on") {
		t.Fatalf("rcon lines = %v, want save-on to have landed before Close returned", rec.all())
	}
}

// ...but the wait is BOUNDED. The restore is one dial plus one command against a
// server on the same docker network, sub-second whenever that server answers at
// all; a server that does not answer within the bound is, in this exact window, a
// server whose stop is escalating BECAUSE it is not answering, and holding the
// Worker's shutdown open for it buys nothing the next boot's sweepSaveOn does not
// already cover. An unbounded wait here would instead put the failure path's
// generous restoreSaveTimeout on a shutdown leg that nothing overlaps.
//
// The gate is never released, and the stop Close joins (#3168) confirms termination
// once released, so the only thing that can end this Close is the bound.
func TestCloseBoundsTheWaitForAnUnreachableRestore(t *testing.T) {
	// The relationship is the requirement, not the number: the shutdown restore has
	// no escalation to hide behind, so it cannot carry the budget sized for one that
	// does.
	if closingSaveOnTimeout >= restoreSaveTimeout {
		t.Fatalf("closingSaveOnTimeout = %s, want it well under restoreSaveTimeout (%s): nothing overlaps the shutdown restore",
			closingSaveOnTimeout, restoreSaveTimeout)
	}

	rec := &saveOnRecorder{}
	gate := newGatedDialControl(rec)
	d := &flushGatedDriver{}
	m := newSaveOnManager(t, d, gate.open)
	m.closingSaveOnTimeout = time.Millisecond
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	// The released stop confirms termination, so it runs no restore of its own
	// through the gated dial.
	inst.stopErr = nil
	t.Cleanup(func() { gate.releaseDial(); inst.releaseStop(); m.Close() })

	stopped := make(chan session.CommandResult, 1)
	go func() {
		stopped <- m.Handle(context.Background(),
			session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"})
	}()
	awaitEnter(t, inst.stopEntered)
	gate.arm()

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	// The drain has taken the stop's entry, so its restore is under way; only then
	// may the stop confirm termination, which would otherwise leave nothing to drain.
	waitFor(t, func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		_, pending := m.pendingSaveOn[s1]
		return !pending
	})
	inst.releaseStop()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("the operator stop did not return once released")
	}
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close never returned: the shutdown restore's wait is unbounded")
	}
	// Nothing landed, and that is the point: the bound is what ended this Close, and
	// the unreachable server is left to the next boot's sweepSaveOn.
	if rec.has("save-on") {
		t.Fatalf("rcon lines = %v, want no save-on: the gated dial never answered", rec.all())
	}
}

// A stop that CONFIRMED termination leaves nothing to restore: the container is
// gone, so a save-on at shutdown would dial a server that no longer exists. The
// outstanding save-off has to be forgotten when the stop resolves, not held until
// Close.
func TestCloseIssuesNoSaveOnOnceTheStopResolved(t *testing.T) {
	rec := &saveOnRecorder{}
	d := &flushOrphanDriver{stopAfter: 0} // the first Stop confirms termination
	m := newSaveOnManager(t, d, rec.open)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	if res := m.Handle(context.Background(),
		session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"}); !res.Success {
		t.Fatalf("stop = %+v, want success (confirmed termination)", res)
	}
	if !rec.has("save-off") {
		t.Fatalf("rcon lines = %v, want the stop's flush to have issued save-off", rec.all())
	}

	m.Close()

	if rec.has("save-on") {
		t.Fatalf("rcon lines = %v: the shutdown restored auto-save on a server whose stop confirmed termination", rec.all())
	}
}

// A save-off whose ROUND TRIP failed may still have disabled auto-save: rcon.Execute
// writes the command and only then waits for a reply, so a timeout says nothing
// about whether Minecraft ran it. The debt is therefore recorded before the command
// goes on the wire, and the shutdown restores auto-save for a server whose save-off
// was merely reported as failing — the direction that costs one idempotent save-on
// when wrong, instead of a surviving world that saves nothing.
//
// The parked stop CONFIRMS termination once released, so the failure-path restore
// never runs: the save-on this test sees can only be the shutdown's. And the
// release waits for that save-on to be on the wire. Close cancels the shutdown
// context before its drain reads the ledger, so an anchor on the context alone
// lets the stop resolve in between and forget the debt.
func TestCloseRestoresSaveOnWhenTheFlushSaveOffReportedFailure(t *testing.T) {
	rec := &saveOnRecorder{failLines: map[string]error{"save-off": errors.New("rcon read timeout")}}
	m := newSaveOnManager(t, &fakeDriver{}, rec.open)
	shrinkOrphanConverger(m)
	seedScratch(t, m, s1)
	inst := newFlushGatedInstance(s1, nil) // the released Stop confirms termination
	t.Cleanup(func() { inst.releaseStop(); m.Close() })

	m.recordOrphan(s1, inst, "container", "1.21")
	awaitEnter(t, inst.stopEntered)

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	awaitLine(t, rec, "save-on",
		"a save-off whose reply timed out may still have landed")
	inst.releaseStop()
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once the parked retry stop finished")
	}
}

// The debt must outlive the driver Stop's RETURN, all the way past the restore that
// the failure calls for. Forgetting it in between is not a cosmetic ordering: a
// drain landing in that window finds an empty map, and if the restore then fails,
// or the stop is one Close does not join (#3168), the process exits under a
// survivor with auto-save still off.
//
// Asserted from inside the restore's own dial, which is the one instant where the
// ordering is observable without a race.
func TestFailedStopKeepsTheDebtUntilItsRestoreRan(t *testing.T) {
	rec := &saveOnRecorder{}
	d := &flushOrphanDriver{stopAfter: 1} // the stop fails: the restore path runs
	var m *Manager
	dials := 0
	var sawRestoreDial, debtAtRestoreDial bool
	m = newSaveOnManager(t, d, func(context.Context, string, string, string) (execution.ServerControl, error) {
		dials++
		if dials == 2 { // dial 1 is the flush's; dial 2 is the failed-stop restore's
			sawRestoreDial = true
			m.mu.Lock()
			_, debtAtRestoreDial = m.pendingSaveOn[s1]
			m.mu.Unlock()
		}
		return recordedControl{rec: rec}, nil
	})
	closeWithTest(t, m)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}

	if res := m.Handle(context.Background(),
		session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"}); res.Success {
		t.Fatalf("stop = %+v, want failure (driver could not confirm termination)", res)
	}

	if !sawRestoreDial {
		t.Fatalf("rcon lines = %v, want the failed-stop restore to have dialed", rec.all())
	}
	if !debtAtRestoreDial {
		t.Fatal("the outstanding save-off was forgotten before its restore ran: a Close draining in that window exits under a survivor with auto-save off")
	}
	m.mu.Lock()
	_, stillOutstanding := m.pendingSaveOn[s1]
	m.mu.Unlock()
	if stillOutstanding {
		t.Fatal("the outstanding save-off outlived the stop that settled it; a later Close would dial a server whose stop is long resolved")
	}
}

// A failed-stop restore that fails leaves the save-off in effect on the survivor,
// so the debt must stay in the ledger for Close to settle at shutdown (issue
// #3485).
func TestCloseRestoresSaveOnAfterTheFailedStopRestoreFailed(t *testing.T) {
	rec := &saveOnRecorder{}
	d := &flushOrphanDriver{stopAfter: 1}
	var dials atomic.Int32
	m := newSaveOnManager(t, d, func(ctx context.Context, serverID, driver, mcVersion string) (execution.ServerControl, error) {
		if dials.Add(1) == 2 { // dial 1 is the flush's; dial 2 is the failed-stop restore's
			return nil, errors.New("rcon unreachable")
		}
		return rec.open(ctx, serverID, driver, mcVersion)
	})
	closeWithTest(t, m)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	if res := m.Handle(context.Background(),
		session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"}); res.Success {
		t.Fatalf("stop = %+v, want failure (driver could not confirm termination)", res)
	}
	if rec.hasFor(s1, "save-on") {
		t.Fatalf("s1 rcon lines = %v, want no save-on before Close: the failed-stop restore could not dial", rec.allFor(s1))
	}

	m.Close()
	if !rec.hasFor(s1, "save-on") {
		t.Fatalf("s1 rcon lines = %v, want Close to restore the save-off the failed-stop restore left in effect", rec.allFor(s1))
	}
}

// dialScript is an openControl whose n-th dial (0-based) fails with results[n]
// (nil answers; dials past the script repeat its last entry) and, when holds[n] is
// set, parks until that channel closes. Every dial announces its index on entered.
type dialScript struct {
	rec     *saveOnRecorder
	mu      sync.Mutex
	results []error
	holds   map[int]chan struct{}
	n       int
	entered chan int
}

func newDialScript(rec *saveOnRecorder, results ...error) *dialScript {
	return &dialScript{rec: rec, results: results, holds: map[int]chan struct{}{}, entered: make(chan int, 32)}
}

func (d *dialScript) open(_ context.Context, serverID, _, _ string) (execution.ServerControl, error) {
	d.mu.Lock()
	i := d.n
	d.n++
	err := d.results[min(i, len(d.results)-1)]
	hold := d.holds[i]
	d.mu.Unlock()
	d.entered <- i
	if hold != nil {
		<-hold
	}
	if err != nil {
		return nil, err
	}
	return recordedControl{rec: d.rec, serverID: serverID}, nil
}

func (d *dialScript) dials() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.n
}

// awaitDial waits until the i-th dial has been entered.
func (d *dialScript) awaitDial(t *testing.T, i int) {
	t.Helper()
	deadline := time.After(5 * time.Second)
	for {
		select {
		case got := <-d.entered:
			if got >= i {
				return
			}
		case <-deadline:
			t.Fatalf("rcon dial %d was never entered (dials so far: %d)", i, d.dials())
		}
	}
}

// logged counts the records at level whose message contains substr.
func logged(h *syncSlogHandler, level slog.Level, substr string) int {
	n := 0
	for _, r := range h.snapshot() {
		if r.Level == level && strings.Contains(r.Message, substr) {
			n++
		}
	}
	return n
}

// parkedRetryInstance fails its first Stop at once and parks its second — the
// converger's retry — after the flush, until released; both stops fail.
type parkedRetryInstance struct {
	*fakeInstance
	calls        atomic.Int32
	retryEntered chan struct{}
	release      chan struct{}
	releaseOnce  sync.Once
}

func (i *parkedRetryInstance) Stop(ctx context.Context, graceful bool, preFallback ...func(context.Context) bool) error {
	if graceful && len(preFallback) > 0 && preFallback[0] != nil {
		_ = preFallback[0](ctx)
	}
	if i.calls.Add(1) > 1 {
		i.retryEntered <- struct{}{}
		<-i.release
	}
	return errors.New("driver: process survived kill")
}

func (i *parkedRetryInstance) releaseRetry() { i.releaseOnce.Do(func() { close(i.release) }) }

type parkedRetryDriver struct{ inst *parkedRetryInstance }

func (d *parkedRetryDriver) Start(_ context.Context, spec execution.InstanceSpec) (execution.Instance, error) {
	d.inst = &parkedRetryInstance{
		fakeInstance: newFakeInstance(spec.ServerID),
		retryEntered: make(chan struct{}, 1),
		release:      make(chan struct{}),
	}
	return d.inst, nil
}

// Close taking a save-off out of the ledger does not settle it. The first stop's
// save-off outlives its failed restore; the converger's retry cannot dial for its
// flush; Close takes the entry while that retry is parked, and its restore fails.
// The retry, which Close is still joining, must then attempt the restore itself —
// recovering if RCON is back, reporting the ERROR if not (issue #3485).
func TestRetryInFlightRestoresASaveOffCloseFailedToRestore(t *testing.T) {
	for _, reachable := range []bool{true, false} {
		t.Run(fmt.Sprintf("restore_reachable=%t", reachable), func(t *testing.T) {
			rec := &saveOnRecorder{}
			unreachable := errors.New("rcon unreachable")
			last := unreachable
			if reachable {
				last = nil
			}
			// Dials: first flush (save-off), its restore, the retry's flush, Close's
			// restore, the retry's restore.
			dials := newDialScript(rec, nil, unreachable, unreachable, unreachable, last)
			d := &parkedRetryDriver{}
			h := &syncSlogHandler{}
			m := newSaveOnManager(t, d, dials.open).WithLogger(slog.New(h))
			shrinkOrphanConverger(m)
			seedScratch(t, m, s1)
			if res := m.Handle(context.Background(), startCmd()); !res.Success {
				t.Fatalf("seed running instance: %+v", res)
			}
			inst := d.inst
			t.Cleanup(func() { inst.releaseRetry(); m.Close() })

			if res := m.Handle(context.Background(),
				session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"}); res.Success {
				t.Fatalf("stop = %+v, want failure", res)
			}
			awaitEnter(t, inst.retryEntered)

			closed := make(chan struct{})
			go func() { m.Close(); close(closed) }()
			dials.awaitDial(t, 3) // Close's restore
			inst.releaseRetry()
			select {
			case <-closed:
			case <-time.After(5 * time.Second):
				t.Fatal("Close did not return once the retry was released")
			}

			if got := dials.dials(); got != 5 {
				t.Fatalf("rcon dials = %d, want 5: the retry must attempt the restore Close could not complete", got)
			}
			if n := logged(h, slog.LevelInfo, "no save-off is outstanding"); n != 0 {
				t.Fatalf("logged %d 'no save-off is outstanding' INFOs, want none: the save-off was never restored", n)
			}
			laneErrors := logged(h, slog.LevelError, "failed stop: auto-save NOT restored")
			if reachable {
				if !rec.hasFor(s1, "save-on") {
					t.Fatalf("s1 rcon lines = %v, want save-on once RCON is back", rec.allFor(s1))
				}
				if laneErrors != 1 { // the first stop's restore only
					t.Fatalf("failed-stop ERRORs = %d, want 1 (the first stop's)", laneErrors)
				}
			} else if laneErrors != 2 {
				t.Fatalf("failed-stop ERRORs = %d, want 2: the retry's restore failed too", laneErrors)
			}
		})
	}
}

// awaitLogged waits until a record at level containing substr has been logged.
func awaitLogged(t *testing.T, h *syncSlogHandler, level slog.Level, substr string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if logged(h, level, substr) > 0 {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("no %v record containing %q was logged", level, substr)
}

// The reverse outcome: Close's restore of the inherited save-off SUCCEEDS while
// the retry is parked. That save-on settles the save-off it restored, so the
// retry — whose stop and restore dial then fail — has nothing left to restore and
// must not report auto-save as disabled (issue #3485).
func TestRetryInFlightDoesNotReportASaveOffCloseRestored(t *testing.T) {
	rec := &saveOnRecorder{}
	unreachable := errors.New("rcon unreachable")
	// Dials: first flush (save-off), its restore, the retry's flush, Close's
	// restore, and anything after.
	dials := newDialScript(rec, nil, unreachable, unreachable, nil, unreachable)
	d := &parkedRetryDriver{}
	h := &syncSlogHandler{}
	m := newSaveOnManager(t, d, dials.open).WithLogger(slog.New(h))
	shrinkOrphanConverger(m)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	t.Cleanup(func() { inst.releaseRetry(); m.Close() })

	if res := m.Handle(context.Background(),
		session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"}); res.Success {
		t.Fatalf("stop = %+v, want failure", res)
	}
	awaitEnter(t, inst.retryEntered)

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	awaitLogged(t, h, slog.LevelWarn, "worker closing: re-enabled auto-save")
	if n := logged(h, slog.LevelError, "auto-save disabled"); n != 1 {
		t.Fatalf("auto-save-disabled ERRORs before the retry resumed = %d, want 1 (the first stop's)", n)
	}
	inst.releaseRetry()
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once the retry was released")
	}

	if n := logged(h, slog.LevelError, "auto-save disabled"); n != 1 {
		t.Fatalf("auto-save-disabled ERRORs = %d, want 1: none may follow Close's successful restore", n)
	}
}

// Close's restore of the inherited save-off succeeds while the retry's own restore
// is already dialing. When that dial then fails, the save-off it was restoring is
// settled, so the retry must not report auto-save as disabled (issue #3485).
func TestRetryRestoreFailingAfterCloseRestoredReportsNoDisabledAutoSave(t *testing.T) {
	rec := &saveOnRecorder{}
	unreachable := errors.New("rcon unreachable")
	// Dials: first flush (save-off), its restore, the retry's flush, Close's
	// restore (held, then answers), the retry's restore (held, then fails).
	dials := newDialScript(rec, nil, unreachable, unreachable, nil, unreachable)
	closeRestore, retryRestore := make(chan struct{}), make(chan struct{})
	dials.holds[3], dials.holds[4] = closeRestore, retryRestore
	var releaseClose, releaseRetry sync.Once
	d := &parkedRetryDriver{}
	h := &syncSlogHandler{}
	m := newSaveOnManager(t, d, dials.open).WithLogger(slog.New(h))
	m.closingSaveOnTimeout = time.Minute
	shrinkOrphanConverger(m)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	t.Cleanup(func() {
		releaseClose.Do(func() { close(closeRestore) })
		releaseRetry.Do(func() { close(retryRestore) })
		inst.releaseRetry()
		m.Close()
	})

	if res := m.Handle(context.Background(),
		session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"}); res.Success {
		t.Fatalf("stop = %+v, want failure", res)
	}
	awaitEnter(t, inst.retryEntered)

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	dials.awaitDial(t, 3) // Close's restore, held
	inst.releaseRetry()
	dials.awaitDial(t, 4) // the retry's restore, held
	releaseClose.Do(func() { close(closeRestore) })
	awaitLogged(t, h, slog.LevelWarn, "worker closing: re-enabled auto-save")
	releaseRetry.Do(func() { close(retryRestore) })
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once both restores were released")
	}

	if n := logged(h, slog.LevelError, "auto-save disabled"); n != 1 {
		t.Fatalf("auto-save-disabled ERRORs = %d, want 1 (the first stop's): Close had restored auto-save before the retry's restore failed", n)
	}
}

// An older Close success cannot settle a newer save-off. Close takes the first
// stop's entry and dials; meanwhile the retry writes a NEWER save-off and parks.
// Close's save-on then lands, settling only the save-off it restored, so the
// retry's failed stop must still restore the newer one — and report the survivor
// as running with auto-save disabled when that restore fails (issue #3485).
func TestCloseSuccessDoesNotSettleANewerSaveOff(t *testing.T) {
	rec := &saveOnRecorder{}
	unreachable := errors.New("rcon unreachable")
	// Dials: first flush (save-off), its restore, the retry's flush (held until
	// Close has taken the older entry), Close's restore (held until the retry has
	// written its save-off), the retry's restore, and Close's sealing pass.
	dials := newDialScript(rec, nil, unreachable, nil, nil, unreachable)
	retryFlush, closeRestore := make(chan struct{}), make(chan struct{})
	dials.holds[2], dials.holds[3] = retryFlush, closeRestore
	var releaseFlush, releaseRestore sync.Once
	d := &parkedRetryDriver{}
	h := &syncSlogHandler{}
	m := newSaveOnManager(t, d, dials.open).WithLogger(slog.New(h))
	m.closingSaveOnTimeout = time.Minute
	shrinkOrphanConverger(m)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	t.Cleanup(func() {
		releaseFlush.Do(func() { close(retryFlush) })
		releaseRestore.Do(func() { close(closeRestore) })
		inst.releaseRetry()
		m.Close()
	})

	if res := m.Handle(context.Background(),
		session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"}); res.Success {
		t.Fatalf("stop = %+v, want failure", res)
	}
	dials.awaitDial(t, 2) // the retry's flush, held

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	dials.awaitDial(t, 3) // Close's restore of the older entry, held
	releaseFlush.Do(func() { close(retryFlush) })
	awaitEnter(t, inst.retryEntered) // the newer save-off is written
	releaseRestore.Do(func() { close(closeRestore) })
	awaitLogged(t, h, slog.LevelWarn, "worker closing: re-enabled auto-save")
	inst.releaseRetry()
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once the retry was released")
	}

	if n := rec.count("save-off"); n != 2 {
		t.Fatalf("save-offs = %d, want 2: the retry must have written a newer one; rcon lines = %v", n, rec.all())
	}
	if n := logged(h, slog.LevelError, "failed stop: auto-save NOT restored"); n != 2 {
		t.Fatalf("failed-stop ERRORs = %d, want 2: the retry's restore of its newer save-off failed", n)
	}
}

// A stop lane that restores auto-save while Close's restore of the same save-off
// is still dialing leaves nothing disabled, so Close's failed dial must not report
// the server as running with auto-save disabled (issue #3485).
func TestCloseReportsNoDisabledAutoSaveTheStopAlreadyRestored(t *testing.T) {
	rec := &saveOnRecorder{}
	// Dials: the flush (save-off), Close's restore (held, then fails), the lane's
	// restore.
	dials := newDialScript(rec, nil, errors.New("rcon unreachable"), nil)
	closeDial := make(chan struct{})
	dials.holds[1] = closeDial
	d := &flushGatedDriver{}
	h := &syncSlogHandler{}
	m := newSaveOnManager(t, d, dials.open).WithLogger(slog.New(h))
	m.closingSaveOnTimeout = time.Minute
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	var releaseClose sync.Once
	t.Cleanup(func() { inst.releaseStop(); releaseClose.Do(func() { close(closeDial) }); m.Close() })

	stopped := make(chan session.CommandResult, 1)
	go func() {
		stopped <- m.Handle(context.Background(),
			session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"})
	}()
	awaitEnter(t, inst.stopEntered)

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	dials.awaitDial(t, 1) // Close's restore, now held

	inst.releaseStop()
	select {
	case res := <-stopped:
		if res.Success {
			t.Fatalf("stop = %+v, want failure", res)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the operator stop did not return once released")
	}
	if !rec.hasFor(s1, "save-on") {
		t.Fatalf("s1 rcon lines = %v, want the lane's restore to have landed", rec.allFor(s1))
	}

	releaseClose.Do(func() { close(closeDial) })
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return")
	}
	if n := logged(h, slog.LevelError, "auto-save disabled"); n != 0 {
		t.Fatalf("logged %d auto-save-disabled ERRORs, want none: the stop had already restored auto-save", n)
	}
}

// A failed-stop orphan that exits on its own takes its outstanding save-off with
// it: a debt kept past that would have a later Close or stop dial a server that is
// gone (issue #3485).
func TestOrphanExitSettlesItsOutstandingSaveOff(t *testing.T) {
	m := newSaveOnManager(t, &flushOrphanDriver{}, (&saveOnRecorder{}).open)
	closeWithTest(t, m)
	inst := newFakeInstance(s1)
	m.mu.Lock()
	m.orphans[s1] = orphanEntry{inst: inst, driver: "container"}
	m.mu.Unlock()
	written, _ := m.markPendingSaveOn(s1, "container", "1.21")
	close(written)

	if !m.forgetOrphanIf(s1, inst) {
		t.Fatal("forgetOrphanIf did not retire the orphan")
	}
	m.mu.Lock()
	_, entry := m.pendingSaveOn[s1]
	m.mu.Unlock()
	if entry || m.unsettledSaveOffGen(s1) != 0 {
		t.Fatal("the save-off outlived the orphan's exit; nothing is left to restore it for")
	}
}

// THE LEDGER IS READ MORE THAN ONCE, because a stop can open its bracket AFTER the
// first read. The flush's own RCON dial stands between the command and its
// save-off, and that dial is a TCP connect plus an AUTH handshake — up to rcon's
// 30 s ceiling, not an instant — so a stop can land its save-off well after Close
// drained. Close outlives that by however long its joined work takes and then
// returns: a stop that registered only after Close set closed is not joined
// (#3168), so the process exited under a survivor with auto-save off.
//
// The window is set up, but not pinned: the operator stop is dispatched after Close
// has begun, and parks in its flush's dial BEFORE the save-off, with a parked
// converger holding Close inside its join so the late bracket has somewhere to land.
// The anchor below is the shutdown context, which Close cancels before its first
// ledger read, so nothing orders that read before the late save-off: when it comes
// later it takes the entry itself, and the test passes without exercising the
// second read.
func TestCloseRestoresSaveOnForADebtArmedAfterItsFirstDrain(t *testing.T) {
	rec := &saveOnRecorder{}
	gate := newGatedDialControl(rec)
	gate.onlyServer = s1 // only the operator stop's dial is held; the converger's runs
	gate.arm()
	d := &flushGatedDriver{}
	m := newSaveOnManager(t, d, gate.open)
	shrinkOrphanConverger(m)
	seedScratch(t, m, s1)
	seedScratch(t, m, s2)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	operator := d.inst
	converger := newFlushGatedInstance(s2, errors.New("driver: process survived kill"))
	t.Cleanup(func() { gate.releaseDial(); operator.releaseStop(); converger.releaseStop(); m.Close() })

	// The converger's retry runs its flush and parks in the escalation, which is what
	// Close will be joining.
	m.recordOrphan(s2, converger, "container", "1.21")
	awaitEnter(t, converger.stopEntered)

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	// Close has now set closed and cancelled the shutdown context; it reads the ledger
	// once after that, at no point this test controls, and then waits in its join,
	// held by the parked converger.
	select {
	case <-m.shutdown.Done():
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not cancel the shutdown context")
	}

	// The operator stop is dispatched now, too late for the join, and parks in its
	// flush's DIAL, before any save-off — the state the window starts from.
	stopped := make(chan session.CommandResult, 1)
	go func() {
		stopped <- m.Handle(context.Background(),
			session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"})
	}()
	awaitEnter(t, gate.dialEntered)
	if rec.hasFor(s1, "save-off") {
		t.Fatalf("s1 rcon lines = %v, want the flush to still be dialing", rec.allFor(s1))
	}

	// Only now does the operator flush get its connection and disable auto-save: the
	// bracket is opened after the first drain only if Close has read the ledger by
	// now, which nothing here waits for.
	gate.releaseDial()
	awaitEnter(t, operator.stopEntered)
	if !rec.hasFor(s1, "save-off") {
		t.Fatalf("s1 rcon lines = %v, want the late flush to have issued save-off", rec.allFor(s1))
	}

	// Let the join finish. Close must not return before settling the late bracket.
	converger.releaseStop()
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once the parked converger finished")
	}
	if !rec.hasFor(s1, "save-on") {
		t.Fatalf("s1 rcon lines = %v, want save-on: the Worker exited leaving a survivor with auto-save off", rec.allFor(s1))
	}

	operator.releaseStop()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("the operator stop did not return once released")
	}
}

// ...and once the ledger is SEALED, the flush must not open a bracket at all. That is
// what makes the read above the LAST one, and so what makes Close terminate: after
// the seal no debt can be created, so no third pass is needed and no drain loop can
// spin against a lane that keeps re-arming.
//
// Skipping the save-off costs this stop its quiesce — save-all and the settle still
// run, exactly as when a save-off fails (#1038) — and that cost is confined to a lane
// whose escalation cannot complete anyway: the seal is set after Close has joined
// everything it joins, so nothing reaching this branch has a stop the Worker will see
// through.
func TestFlushSkipsSaveOffOnceTheSaveOnLedgerIsSealed(t *testing.T) {
	rec := &saveOnRecorder{}
	gate := newGatedDialControl(rec)
	gate.onlyServer = s1
	gate.arm()
	d := &flushGatedDriver{}
	m := newSaveOnManager(t, d, gate.open)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	t.Cleanup(func() { gate.releaseDial(); inst.releaseStop(); m.Close() })

	// Nothing holds this Close: it joins its pumps and seals the ledger.
	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return")
	}

	// A stop that registers after Close set closed is not joined (#3168), so it can
	// still be running when the ledger is sealed.
	stopped := make(chan session.CommandResult, 1)
	go func() {
		stopped <- m.Handle(context.Background(),
			session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"})
	}()
	awaitEnter(t, gate.dialEntered)

	// The flush gets its connection only now, with the ledger sealed.
	gate.releaseDial()
	awaitEnter(t, inst.stopEntered)
	if rec.hasFor(s1, "save-off") {
		t.Fatalf("s1 rcon lines = %v: a bracket was opened after the ledger was sealed, and nothing is left to close it", rec.allFor(s1))
	}
	if !rec.hasFor(s1, "save-all") {
		t.Fatalf("s1 rcon lines = %v, want save-all: skipping the quiesce must not skip the flush", rec.allFor(s1))
	}

	inst.releaseStop()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("the operator stop did not return once released")
	}
}

// LEG: THE SEND. Registering the debt is not the same event as putting save-off on
// the wire, and everything between the two is on this side of the ledger's edge:
// the statement gap, a preemption, or a slow Execute. A drain that read the entry
// and dialed straight away could complete its save-on first and leave the order
// save-on → save-off → save-all, with the entry already taken so the sealing pass
// sees nothing — the Worker exits under a survivor whose auto-save is off.
//
// So a drain never overtakes a save-off it has not seen return. Here the save-off
// is held ON THE WIRE, which is the same side of the edge as the statement gap the
// finding names: the entry exists, the write does not.
func TestCloseWaitsForAnInFlightSaveOffBeforeRestoring(t *testing.T) {
	rec := &saveOnRecorder{blockLines: map[string]chan struct{}{"save-off": make(chan struct{})}}
	d := &flushGatedDriver{}
	m := newSaveOnManager(t, d, rec.open)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	t.Cleanup(func() { rec.releaseAll(); inst.releaseStop(); m.Close() })

	stopped := make(chan session.CommandResult, 1)
	go func() {
		stopped <- m.Handle(context.Background(),
			session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"})
	}()
	// The flush has registered its debt and is inside the save-off write.
	awaitBlockedLine(t, rec, "save-off")

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()

	// The drain has the entry and must be holding, not dialing.
	select {
	case <-closed:
		t.Fatalf("Close returned while a save-off was still on the wire; s1 rcon lines = %v", rec.allFor(s1))
	case <-time.After(50 * time.Millisecond):
	}
	if rec.hasFor(s1, "save-on") {
		t.Fatalf("s1 rcon lines = %v: save-on was issued before the save-off it is meant to undo", rec.allFor(s1))
	}

	rec.release("save-off")
	inst.releaseStop()
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once the save-off completed")
	}

	off, on := rec.indexFor(s1, "save-off"), rec.indexFor(s1, "save-on")
	if on < 0 {
		t.Fatalf("s1 rcon lines = %v, want a save-on once the write returned", rec.allFor(s1))
	}
	if off < 0 || off > on {
		t.Fatalf("s1 rcon lines = %v, want save-off before save-on: a restore that lands first leaves auto-save off", rec.allFor(s1))
	}

	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("the operator stop did not return once released")
	}
}

// LEG: THE SEND, when the write never comes back. The hold above is bounded by the
// drain's own budget, and on expiry it declines to restore rather than guessing. That
// is the honest inference and not a concession: a save-off whose write has not
// returned within the budget is one the server is not answering, so it most likely
// never landed and auto-save is still on — while a save-on issued over a save-off
// that lands later leaves auto-save OFF, which is the very state being repaired. Such
// a server is the one containerdriver.sweepSaveOn covers at the next boot (#1710).
//
// Close joins the stop (#3168), which is parked inside that write, so the decline
// is observed while the write is still held rather than by Close returning.
func TestCloseDeclinesToRestoreAnUnconfirmedSaveOff(t *testing.T) {
	rec := &saveOnRecorder{blockLines: map[string]chan struct{}{"save-off": make(chan struct{})}}
	d := &flushGatedDriver{}
	h := &syncSlogHandler{}
	m := newSaveOnManager(t, d, rec.open).WithLogger(slog.New(h))
	m.closingSaveOnTimeout = 50 * time.Millisecond
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	t.Cleanup(func() { rec.releaseAll(); inst.releaseStop(); m.Close() })

	stopped := make(chan session.CommandResult, 1)
	go func() {
		stopped <- m.Handle(context.Background(),
			session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"})
	}()
	awaitBlockedLine(t, rec, "save-off")

	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	awaitLogged(t, h, slog.LevelError, "the server never confirmed its save-off")
	if rec.hasFor(s1, "save-on") {
		t.Fatalf("s1 rcon lines = %v: a save-on was issued over a save-off the Worker never saw return", rec.allFor(s1))
	}

	// Released, the save-off returns and the failed stop's own restore re-enables
	// auto-save; that one has seen its save-off return.
	rec.release("save-off")
	inst.releaseStop()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("the operator stop did not return once released")
	}
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once the stop it joined had finished")
	}
	// A held line is recorded only once released, so a save-on Close issued over the
	// held save-off would come first.
	if off, on := rec.indexFor(s1, "save-off"), rec.indexFor(s1, "save-on"); on >= 0 && on < off {
		t.Fatalf("s1 rcon lines = %v: a save-on was issued over a save-off the Worker never saw return", rec.allFor(s1))
	}
}

// LEG: THE EDGE IS THE WRITE, not the flush. The hold exists to order the restore
// after the save-off, so it must be released by that command's return and nothing
// later. Releasing it at the end of the flush instead would make the drain wait out
// save-all and the settle — up to settleBudget, far past its own budget — so a
// bracket whose save-off DID go out would be declined rather than restored.
//
// Here save-off returns promptly and save-all is the command left on the wire.
func TestCloseRestoresOnceTheSaveOffReturnsWithoutAwaitingTheRestOfTheFlush(t *testing.T) {
	rec := &saveOnRecorder{blockLines: map[string]chan struct{}{"save-all": make(chan struct{})}}
	d := &flushGatedDriver{}
	m := newSaveOnManager(t, d, rec.open)
	// Short enough that a hold released only at the flush's return could not survive it,
	// so the assertion below is about WHICH event releases the hold.
	m.closingSaveOnTimeout = 200 * time.Millisecond
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	inst := d.inst
	t.Cleanup(func() { rec.releaseAll(); inst.releaseStop(); m.Close() })

	stopped := make(chan session.CommandResult, 1)
	go func() {
		stopped <- m.Handle(context.Background(),
			session.Command{CommandID: "stop1", ServerID: s1, Kind: "StopServer"})
	}()
	// save-off is through; the flush is now held on save-all, so it will not return.
	awaitBlockedLine(t, rec, "save-all")
	if !rec.hasFor(s1, "save-off") {
		t.Fatalf("s1 rcon lines = %v, want save-off to have returned before save-all was entered", rec.allFor(s1))
	}

	// Close joins the stop (#3168), which is held on save-all, so the restore is
	// awaited while that write is still on the wire rather than by Close returning.
	closed := make(chan struct{})
	go func() { m.Close(); close(closed) }()
	awaitLine(t, rec, "save-on",
		"the save-off returned, so the hold had nothing left to wait for")

	rec.releaseAll()
	inst.releaseStop()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("the operator stop did not return once released")
	}
	select {
	case <-closed:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return once the stop it joined had finished")
	}
}
