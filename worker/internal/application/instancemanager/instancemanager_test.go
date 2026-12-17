package instancemanager

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/regionfsck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// fakeDriver records starts and hands out fakeInstances.
type fakeDriver struct {
	mu       sync.Mutex
	started  []execution.InstanceSpec
	inst     *fakeInstance
	startErr error
}

func (d *fakeDriver) Start(_ context.Context, spec execution.InstanceSpec) (execution.Instance, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.startErr != nil {
		return nil, d.startErr
	}
	d.started = append(d.started, spec)
	d.inst = newFakeInstance(spec.ServerID)
	return d.inst, nil
}

func (d *fakeDriver) startCount() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return len(d.started)
}

type fakeInstance struct {
	mu       sync.Mutex
	serverID string
	state    execution.ServerState
	events   chan execution.StatusEvent
	stopped  bool
	graceful bool
	// alive/aliveErr are what ProbeAlive answers, held INDEPENDENTLY of state
	// (issue #2475). ProbeAlive exists precisely because the two can diverge: a
	// failed driver Stop restores the cached state to its pre-stop value while the
	// container's real fate is whatever the daemon says (issue #2473). A fake that
	// derived liveness from state could not express that divergence, so a
	// converger test written against it would be a tautology. Tests set these via
	// setAlive; the base fake starts alive and a successful Stop makes it dead, so
	// an instance nobody touches still behaves as before.
	alive    bool
	aliveErr error
	// probes counts ProbeAlive calls so a test can anchor on the converger's own
	// progress instead of a wall-clock sleep.
	probes int
	// seq, when set, records a "stop" marker on Stop so a test can assert the
	// terminate ordered against the RCON recorder (the #1007 flush-before-stop).
	seq *[]string
	// terminal is what Terminal answers, recorded with the terminal state.
	terminal *execution.StatusEvent
}

func newFakeInstance(id string) *fakeInstance {
	i := &fakeInstance{
		serverID: id,
		state:    execution.StateRunning,
		alive:    true,
		events:   make(chan execution.StatusEvent, 8),
	}
	i.events <- execution.StatusEvent{ServerID: id, State: execution.StateRunning}
	return i
}

func (i *fakeInstance) Stop(_ context.Context, graceful bool, _ ...func(context.Context) bool) error {
	i.mu.Lock()
	// Mirror the driver: an instance that already ended stops as a no-op success.
	if i.terminal != nil {
		i.mu.Unlock()
		return nil
	}
	i.stopped = true
	i.graceful = graceful
	i.alive = false
	if i.seq != nil {
		*i.seq = append(*i.seq, "stop")
	}
	i.mu.Unlock()
	i.end(execution.StatusEvent{ServerID: i.serverID, State: execution.StateStopped})
	return nil
}

// end records ev as the instance's terminal and state, as the driver does before
// it emits one (execution.Instance), then emits it. An instance ends once, as a
// driver's does: a later end is a no-op that changes neither Terminal nor Status
// and emits nothing. A test that needs a late event injects it on events.
func (i *fakeInstance) end(ev execution.StatusEvent) {
	i.mu.Lock()
	if i.terminal != nil {
		i.mu.Unlock()
		return
	}
	i.terminal = &ev
	i.state = ev.State
	i.alive = false
	i.mu.Unlock()
	i.events <- ev
}

func (i *fakeInstance) Terminal() (execution.StatusEvent, bool) {
	i.mu.Lock()
	defer i.mu.Unlock()
	if i.terminal == nil {
		return execution.StatusEvent{}, false
	}
	return *i.terminal, true
}

// The fake keeps an instance's first terminal, as the driver does: a later end,
// or a Stop after the instance ended, changes neither Terminal nor Status and
// emits nothing more (issues #3616, #3641).
func TestFakeInstanceKeepsItsFirstTerminal(t *testing.T) {
	i := newFakeInstance(s1)
	i.end(classifiedCrash)
	i.end(execution.StatusEvent{ServerID: s1, State: execution.StateStopped})
	if err := i.Stop(context.Background(), true); err != nil {
		t.Fatalf("Stop after the end = %v, want nil", err)
	}
	if ev, ok := i.Terminal(); !ok || ev != classifiedCrash {
		t.Fatalf("Terminal() = %+v, %v; want the first terminal %+v", ev, ok, classifiedCrash)
	}
	if got := i.Status(); got != classifiedCrash.State {
		t.Errorf("Status() = %v, want the first terminal's %v", got, classifiedCrash.State)
	}
	close(i.events)
	var got []execution.StatusEvent
	for ev := range i.events {
		got = append(got, ev)
	}
	want := []execution.StatusEvent{{ServerID: s1, State: execution.StateRunning}, classifiedCrash}
	if !slices.Equal(got, want) {
		t.Fatalf("events = %+v, want %+v", got, want)
	}
}

func (i *fakeInstance) Status() execution.ServerState {
	i.mu.Lock()
	defer i.mu.Unlock()
	return i.state
}

// ProbeAlive answers from the independently-held alive/aliveErr, never from
// state (issue #2475). A non-nil aliveErr models a daemon that cannot answer at
// all — the case the converger reports as `unknown`.
func (i *fakeInstance) ProbeAlive(context.Context) (bool, error) {
	i.mu.Lock()
	defer i.mu.Unlock()
	i.probes++
	if i.aliveErr != nil {
		return false, i.aliveErr
	}
	return i.alive, nil
}

// setAlive fixes what the next ProbeAlive answers, independently of state.
func (i *fakeInstance) setAlive(alive bool, err error) {
	i.mu.Lock()
	defer i.mu.Unlock()
	i.alive = alive
	i.aliveErr = err
}

// probeCount reports how many times the converger has probed this instance.
func (i *fakeInstance) probeCount() int {
	i.mu.Lock()
	defer i.mu.Unlock()
	return i.probes
}

func (i *fakeInstance) Events() <-chan execution.StatusEvent { return i.events }

func (i *fakeInstance) wasStopped() (stopped, graceful bool) {
	i.mu.Lock()
	defer i.mu.Unlock()
	return i.stopped, i.graceful
}

// fakeControl is an in-memory ServerControl for ServerCommand forwarding. When
// seq is set, every executed line is also appended to it so a test can assert the
// RCON ordering against another recorder (the snapshot save-off / save-on bracket,
// #694). failOnCancelled makes Execute return the context error when ctx is
// already cancelled, so a test can prove the deferred save-on ran on a live,
// detached context rather than the request's dead one.
//
// failLines maps a specific command line to the error Execute returns for it, so a
// test can fail one step of the quiesce bracket (e.g. save-all) while others
// succeed (#907 partial-quiesce path). When poison is set, fakeControl models the
// real rcon client: the FIRST Execute error marks the connection broken, and every
// subsequent Execute returns execution.ErrConnBroken until the client is redialed — the
// data-loss interaction the poisoned-restore fix addresses.
type fakeControl struct {
	reply           string
	err             error
	lines           []string
	seq             *[]string
	failOnCancelled bool
	failLines       map[string]error
	poison          bool
	broken          bool
}

func (c *fakeControl) Execute(ctx context.Context, line string) (string, error) {
	if c.poison && c.broken {
		// A prior Execute error poisoned the connection: every reuse fails fast,
		// exactly as rcon.Client does, so the quiesce restore must redial.
		return "", execution.ErrConnBroken
	}
	if c.failOnCancelled {
		if err := ctx.Err(); err != nil {
			return "", err
		}
	}
	c.lines = append(c.lines, line)
	if c.seq != nil {
		*c.seq = append(*c.seq, line)
	}
	if err, ok := c.failLines[line]; ok {
		if c.poison {
			c.broken = true
		}
		return "", err
	}
	if c.err != nil {
		if c.poison {
			c.broken = true
		}
		return "", c.err
	}
	return c.reply, nil
}

func (c *fakeControl) Close() error { return nil }

// rconFailInstance models a driver instance whose RCON "stop" fails, causing
// the driver to fall back to docker stop. The preFallback hook is invoked (if
// supplied) on the graceful path, just as the real driver does (#1007). This
// lets the instancemanager tests verify the flush wiring.
type rconFailInstance struct {
	*fakeInstance
}

func newRconFailInstance(id string) *rconFailInstance {
	return &rconFailInstance{fakeInstance: newFakeInstance(id)}
}

func (i *rconFailInstance) Stop(ctx context.Context, graceful bool, preFallback ...func(context.Context) bool) error {
	// Call the pre-fallback hook (the flush) before terminate, just as the real
	// containerdriver does on the graceful path. Honor the return value: when
	// the flush succeeds (returns true), the real driver skips RCON stop and
	// docker stop entirely — but rconFailInstance always terminates, so here
	// we just record the call for test observability.
	if graceful && len(preFallback) > 0 && preFallback[0] != nil {
		_ = preFallback[0](ctx)
	}
	return i.fakeInstance.Stop(ctx, graceful)
}

// rconFailDriver hands out rconFailInstances.
type rconFailDriver struct {
	mu   sync.Mutex
	inst *rconFailInstance
}

func (d *rconFailDriver) Start(_ context.Context, spec execution.InstanceSpec) (execution.Instance, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.inst = newRconFailInstance(spec.ServerID)
	return d.inst, nil
}

func newManager(t *testing.T, d execution.ExecutionDriver, ctrl execution.ServerControl) *Manager {
	t.Helper()
	scratch := t.TempDir()
	m := New(map[string]execution.ExecutionDriver{"container": d}, scratch, regionfsck.Checker{},
		func(context.Context, string, string, string) (execution.ServerControl, error) {
			// The real openControl never yields a nil control without an error (main.go).
			// Tests that don't wire one exercise RCON-free paths; surface that as a dial
			// failure so the #1007 stop-flush (and the snapshot quiesce) degrade gracefully
			// instead of dereferencing a nil control.
			if ctrl == nil {
				return nil, fmt.Errorf("test: no rcon control configured")
			}
			return ctrl, nil
		})
	// Drop the quiesce settle-wait poll interval to zero by default so a running-id
	// snapshot test does not pay the real 2s poll (#907); tests that exercise the
	// settle-wait itself override it explicitly.
	m.settlePollInterval = 0
	m.WithGenerationKey(testGenerationKey)
	closeWithTest(t, m)
	return m
}

// closeWithTest ends the manager with the test that built it (issues #2493,
// #2777). A test whose stop fails records a failed-stop orphan, and an orphan
// nobody resolves keeps its converger probing and re-stopping at the production
// cadence — inside a test binary, against the fixtures of a test that finished
// minutes ago. Every manager also owns a status dispatcher from the moment New
// returns, and every started instance a status and a metrics pump; none of them
// end on their own here, because no fake in this package ever closes an
// instance's event channel. Close joins them all, so the goroutines are gone
// before the test is.
//
// EVERY New in this package's tests registers it, not only the constructors and
// not only the tests that can reach an orphan: New alone starts a goroutine, so
// a manager built without a Close is a leak whatever the test does with it.
// TestMain (shutdown_test.go) is what holds that line.
func closeWithTest(t *testing.T, m *Manager) {
	t.Helper()
	t.Cleanup(m.Close)
}

// The server ids the tests call s1, s2 and ghost (a server the Worker does not
// know). A server id is a canonical UUID: the Worker refuses a command for any
// other id (validateServerID, issue #3399).
const (
	s1    = "51000000-0000-4000-8000-000000000001"
	s2    = "52000000-0000-4000-8000-000000000002"
	ghost = "9e000000-0000-4000-8000-000000000000"
)

func startCmd() session.Command {
	return session.Command{CommandID: "c1", ServerID: s1, Kind: "StartServer", Driver: "container", MinecraftVersion: "1.21"}
}

// A StartServer launches the driver against the id's working dir under scratch —
// the working set the API's preceding HydrateTrigger put there (control_plane.proto,
// StartServer). The start no longer conjures that directory when it is missing: see
// TestStartRefusedWhenWorkingDirAbsent (issue #2499).
func TestStartServerLaunchesAgainstTheWorkingDir(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	wantDir := seedScratch(t, m, s1)

	res := m.Handle(context.Background(), startCmd())
	if !res.Success {
		t.Fatalf("StartServer result = %+v, want success", res)
	}
	if d.startCount() != 1 {
		t.Fatalf("driver started %d times, want 1", d.startCount())
	}
	d.mu.Lock()
	gotDir := d.started[0].WorkingDir
	d.mu.Unlock()
	if gotDir != wantDir {
		t.Fatalf("working dir = %q, want %q", gotDir, wantDir)
	}
	if info, err := os.Stat(wantDir); err != nil || !info.IsDir() {
		t.Fatalf("working dir missing: %v", err)
	}
}

// A start whose working dir is ABSENT is REFUSED rather than launched into an empty
// directory (issue #2499). The API issues a HydrateTrigger before every start that
// needs one, so an absent working dir means the hydrate was skipped over a working
// set this Worker does not hold — the #696 class, and the direction that loses a
// world rather than costing an extra transfer. The refusal is SERVER_NOT_FOUND and
// its message carries the "working dir absent" phrase the API keys on
// (_WORKING_SET_ABSENT_MARKER, lifecycle.py) to re-launch WITH a full hydrate.
func TestStartRefusedWhenWorkingDirAbsent(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)

	res := m.Handle(context.Background(), startCmd())

	if res.Success {
		t.Fatalf("StartServer over an absent working dir = %+v, want a refusal", res)
	}
	if res.ErrorCode != session.CommandErrorServerNotFound {
		t.Fatalf("ErrorCode = %v, want %v", res.ErrorCode, session.CommandErrorServerNotFound)
	}
	if !strings.Contains(res.ErrorMessage, "working dir absent") {
		t.Fatalf("refusal message = %q, want the API-pinned phrase \"working dir absent\"", res.ErrorMessage)
	}
	if d.startCount() != 0 {
		t.Fatalf("driver started %d times, want 0: the refusal must precede driver.Start", d.startCount())
	}
	// The refusal must not leave the empty directory behind either: launchReserved's
	// MkdirAll is exactly what would have made the boot look healthy.
	if _, err := os.Stat(filepath.Join(m.scratchDir, s1)); !os.IsNotExist(err) {
		t.Fatalf("working dir stat err = %v, want it to still be absent", err)
	}
	// The refusal releases the reservation it took, so the corrective launch — the
	// API's re-dispatch after its own hydrate — is not refused BUSY behind this one
	// (the leak shape of issue #1950). Read the map directly rather than inferring it
	// from a follow-up command's code: a command that fails BEFORE reserve() would
	// make the inference vacuous.
	m.mu.Lock()
	_, leaked := m.reserved[s1]
	m.mu.Unlock()
	if leaked {
		t.Fatal("reserved[s1] leaked after the working-set refusal: the corrective start would be refused BUSY")
	}
	// And the corrective start itself succeeds once the working set is there.
	seedScratch(t, m, s1)
	if start := m.Handle(context.Background(), startCmd()); !start.Success {
		t.Fatalf("start after the refusal = %+v, want success once the working set is present", start)
	}
}

// A working dir holding ONLY the generation marker STARTS (issue #2802). That is
// the 204 "nothing published yet" shape: writeGenerationGuarded MkdirAll's the dir
// and stamps the marker as its only write, and booting a fresh world out of it is
// the contract, not an accident. It is the case that decides the guard's predicate
// — a content predicate ("level.dat present") would refuse this legitimate first
// start, which is why the predicate is the marker and nothing else.
func TestStartAcceptsMarkerOnlyWorkingDir(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	dir := filepath.Join(m.scratchDir, s1)
	if err := os.MkdirAll(dir, 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, generationFile), testGenerationKey.seal(markerServerID(dir), 0), 0o640); err != nil {
		t.Fatal(err)
	}

	res := m.Handle(context.Background(), startCmd())

	if !res.Success {
		t.Fatalf("StartServer over a marker-only working dir = %+v, want success (the 204 contract)", res)
	}
	if d.startCount() != 1 {
		t.Fatalf("driver started %d times, want 1", d.startCount())
	}
}

// A scratch dir whose CONTENTS were destroyed while the directory itself survived
// is refused exactly like an absent one (issue #2802). The #2499 guard was a bare
// directory stat, so this shape passed it and booted the server into an empty
// directory — the same #696 loss, one rmdir short of the case that was closed. The
// predicate is the generation marker, so a dir holding only a CRASHED stamp's temp
// sibling (".mcsd_generation-*", which no consumer treats as a marker) is refused
// too: the claim the skipped hydrate relied on was never published.
func TestStartRefusedWhenScratchEmptiedInPlace(t *testing.T) {
	for _, tc := range []struct {
		name string
		seed func(t *testing.T, dir string)
	}{
		{
			name: "empty dir",
			seed: func(*testing.T, string) {},
		},
		{
			name: "marker temp only",
			seed: func(t *testing.T, dir string) {
				t.Helper()
				if err := os.WriteFile(filepath.Join(dir, generationFile+"-123"), []byte("7"), 0o640); err != nil {
					t.Fatal(err)
				}
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			d := &fakeDriver{}
			m := newManager(t, d, nil)
			dir := filepath.Join(m.scratchDir, s1)
			if err := os.MkdirAll(dir, 0o750); err != nil {
				t.Fatal(err)
			}
			tc.seed(t, dir)

			res := m.Handle(context.Background(), startCmd())

			if res.Success {
				t.Fatalf("StartServer over an emptied working dir = %+v, want a refusal", res)
			}
			if res.ErrorCode != session.CommandErrorServerNotFound {
				t.Fatalf("ErrorCode = %v, want %v", res.ErrorCode, session.CommandErrorServerNotFound)
			}
			if !strings.Contains(res.ErrorMessage, "working dir absent") {
				t.Fatalf("refusal message = %q, want the API-pinned phrase %q", res.ErrorMessage, "working dir absent")
			}
			if d.startCount() != 0 {
				t.Fatalf("driver started %d times, want 0: the refusal must precede driver.Start", d.startCount())
			}
			m.mu.Lock()
			_, leaked := m.reserved[s1]
			m.mu.Unlock()
			if leaked {
				t.Fatal("reserved[s1] leaked after the working-set refusal: the corrective start would be refused BUSY")
			}
		})
	}
}

// A RESTART of a RUNNING server whose working set was destroyed out of band is
// refused on the RELAUNCH (issue #2802). Until the guard moved into launchReserved
// it lived in handleStart only, so the restart's relaunch went straight to the
// MkdirAll and booted the live server into an empty directory — #2499's hole
// reached through a different verb. The stop is taken first (any recovery needs the
// server stopped and the on-disk world is already forfeit), so the server is left
// down and evicted, exactly as the port_conflict / image_missing relaunch rows; the
// API's reconciler re-launches it WITH a hydrate.
func TestRestartRefusedWhenWorkingSetDestroyed(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, &fakeControl{reply: "ok"}).WithTransfer(&fakeTransfer{})
	startRunning(t, m)
	dir := filepath.Join(m.scratchDir, s1)
	if err := os.RemoveAll(dir); err != nil {
		t.Fatal(err)
	}

	res := m.Handle(context.Background(), session.Command{CommandID: "r", ServerID: s1, Kind: "RestartServer"})

	if res.Success {
		t.Fatalf("RestartServer over a destroyed working set = %+v, want a refusal", res)
	}
	if res.ErrorCode != session.CommandErrorServerNotFound {
		t.Fatalf("ErrorCode = %v, want %v", res.ErrorCode, session.CommandErrorServerNotFound)
	}
	if !strings.Contains(res.ErrorMessage, "working dir absent") {
		t.Fatalf("refusal message = %q, want the API-pinned phrase %q", res.ErrorMessage, "working dir absent")
	}
	if res.CommandID != "r" {
		t.Fatalf("CommandID = %q, want the RestartServer's own correlation id", res.CommandID)
	}
	if d.startCount() != 1 {
		t.Fatalf("driver started %d times, want 1 (the original start only): the relaunch must be refused before driver.Start", d.startCount())
	}
	// The refusal must not manufacture the directory it refused over — that MkdirAll
	// is precisely what made the empty boot look healthy.
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("working dir stat err = %v, want it to still be absent", err)
	}
	// The instance is evicted (the restart's stop confirmed) and the id is left
	// unreserved, so the API's corrective re-launch is not refused BUSY behind it
	// (the leak shape of issue #1950). Read both maps directly rather than inferring
	// them from a follow-up command.
	m.mu.Lock()
	_, tracked := m.instances[s1]
	_, leaked := m.reserved[s1]
	m.mu.Unlock()
	if tracked {
		t.Fatal("instances[s1] still tracked after the refused relaunch: the server is down, not running")
	}
	if leaked {
		t.Fatal("reserved[s1] leaked after the refused relaunch: the corrective start would be refused BUSY")
	}
	// And the corrective launch — the reconciler's redispatch_start after the API's
	// own hydrate — succeeds once the working set is back.
	seedScratch(t, m, s1)
	if start := m.Handle(context.Background(), startCmd()); !start.Success {
		t.Fatalf("start after the refused relaunch = %+v, want success once the working set is present", start)
	}
}

// The command's resource allocation reaches the InstanceSpec: the memory limit
// (bytes on the wire, #706) is converted to MiB, and the CPU allocation
// (millicores, #723) is carried as-is with no derivation. Unset stays 0 (default
// heap, default weight).
func TestStartCarriesResourceAllocationToSpec(t *testing.T) {
	tests := []struct {
		name             string
		memoryLimitBytes uint64
		cpuMillis        uint32
		wantMemoryMB     uint32
		wantCPUMillis    uint32
	}{
		{name: "unset allocation"},
		{name: "memory limit", memoryLimitBytes: 2048 * 1024 * 1024, wantMemoryMB: 2048},
		{name: "cpu allocation", cpuMillis: 2000, wantCPUMillis: 2000},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			d := &fakeDriver{}
			m := newManager(t, d, nil)
			seedScratch(t, m, s1)
			cmd := startCmd()
			cmd.MemoryLimitBytes = tc.memoryLimitBytes
			cmd.CPUMillis = tc.cpuMillis

			if res := m.Handle(context.Background(), cmd); !res.Success {
				t.Fatalf("StartServer = %+v, want success", res)
			}
			d.mu.Lock()
			got := d.started[0]
			d.mu.Unlock()
			if got.MemoryLimitMB != tc.wantMemoryMB {
				t.Errorf("MemoryLimitMB = %d, want %d", got.MemoryLimitMB, tc.wantMemoryMB)
			}
			if got.CPUMillis != tc.wantCPUMillis {
				t.Errorf("CPUMillis = %d, want %d", got.CPUMillis, tc.wantCPUMillis)
			}
		})
	}
}

// An unset launch mode (the default) launches with the historical JAR mode, so
// the spec carries LaunchModeJar — the byte-for-byte original behavior (#305).
func TestStartDefaultLaunchModeIsJar(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("StartServer = %+v, want success", res)
	}
	d.mu.Lock()
	got := d.started[0].LaunchMode
	d.mu.Unlock()
	if got != execution.LaunchModeJar {
		t.Fatalf("LaunchMode = %v, want LaunchModeJar", got)
	}
}

// An explicit "jar" launch mode is the same JAR launch as the default.
func TestStartJarLaunchMode(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	seedScratch(t, m, s1)
	cmd := startCmd()
	cmd.LaunchMode = "jar"

	if res := m.Handle(context.Background(), cmd); !res.Success {
		t.Fatalf("StartServer = %+v, want success", res)
	}
	d.mu.Lock()
	got := d.started[0].LaunchMode
	d.mu.Unlock()
	if got != execution.LaunchModeJar {
		t.Fatalf("LaunchMode = %v, want LaunchModeJar", got)
	}
}

// A "forge-argsfile" or "neoforge-argsfile" launch mode threads its execution
// LaunchMode onto the spec so the driver runs the install-then-launch sequence
// (#305, #4986).
func TestStartForgeLaunchMode(t *testing.T) {
	for name, want := range map[string]execution.LaunchMode{
		"forge-argsfile":    execution.LaunchModeForgeArgsfile,
		"neoforge-argsfile": execution.LaunchModeNeoForgeArgsfile,
	} {
		t.Run(name, func(t *testing.T) {
			d := &fakeDriver{}
			m := newManager(t, d, nil)
			seedScratch(t, m, s1)
			cmd := startCmd()
			cmd.LaunchMode = name

			if res := m.Handle(context.Background(), cmd); !res.Success {
				t.Fatalf("StartServer = %+v, want success", res)
			}
			d.mu.Lock()
			got := d.started[0].LaunchMode
			d.mu.Unlock()
			if got != want {
				t.Fatalf("LaunchMode = %v, want %v", got, want)
			}
		})
	}
}

// An unrecognized launch mode is a malformed command: it fails with INTERNAL
// (an unpinned code, so the #294 contract table is untouched) and never starts
// the driver (#305).
func TestStartUnknownLaunchMode(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	cmd := startCmd()
	cmd.LaunchMode = "bogus"

	res := m.Handle(context.Background(), cmd)
	if res.Success || res.ErrorCode != session.CommandErrorInternal {
		t.Fatalf("unknown launch mode = %+v, want INTERNAL failure", res)
	}
	if d.startCount() != 0 {
		t.Fatalf("driver started %d times, want 0 for an unknown launch mode", d.startCount())
	}
}

func TestStartTwiceIsInvalidState(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)

	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())
	res := m.Handle(context.Background(), startCmd())
	if res.Success || res.ErrorCode != session.CommandErrorInvalidState {
		t.Fatalf("second start = %+v, want INVALID_STATE failure", res)
	}
}

func TestStartUnknownDriver(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	cmd := startCmd()
	cmd.Driver = "nonexistent" // not registered

	res := m.Handle(context.Background(), cmd)
	if res.Success || res.ErrorCode != session.CommandErrorDriverUnavailable {
		t.Fatalf("unknown driver = %+v, want DRIVER_UNAVAILABLE", res)
	}
}

func TestStopUnknownServer(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	res := m.Handle(context.Background(), session.Command{CommandID: "c2", ServerID: ghost, Kind: "StopServer"})
	if res.Success || res.ErrorCode != session.CommandErrorServerNotFound {
		t.Fatalf("stop unknown = %+v, want SERVER_NOT_FOUND", res)
	}
}

func TestStopServerGraceful(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())

	res := m.Handle(context.Background(), session.Command{CommandID: "c3", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("stop = %+v, want success", res)
	}
	if stopped, graceful := d.inst.wasStopped(); !stopped || !graceful {
		t.Fatalf("instance not gracefully stopped: stopped=%v graceful=%v", stopped, graceful)
	}
}

// A graceful stop whose RCON "stop" succeeds: the fakeInstance does not call the
// preFallback hook (it is a minimal fake), so no save-all appears in the sequence.
// The real driver calls preFallback always before stop on the graceful path (#1007).
func TestStopServerGracefulRCONSuccessSkipsFlush(t *testing.T) {
	var seq []string
	d := &fakeDriver{}
	ctrl := &fakeControl{reply: "ok", seq: &seq}
	m := newManager(t, d, ctrl)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	d.inst.seq = &seq

	res := m.Handle(context.Background(), session.Command{CommandID: "c3", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("stop = %+v, want success", res)
	}
	// The fakeInstance does not call the preFallback hook (minimal fake), so no
	// save-all appears. The real driver calls preFallback always before stop.
	want := []string{"stop"}
	if !equalLines(seq, want) {
		t.Fatalf("operation order = %v, want %v (fakeInstance does not exercise preFallback)", seq, want)
	}
}

// When the driver calls the preFallback hook on the graceful path, the flush
// must run: save-all + settle lands the dirty chunks on disk before the process
// is terminated (#1007). The rconFailInstance models this by calling the
// preFallback hook.
func TestStopServerGracefulRCONFailureFlushesBeforeTerminate(t *testing.T) {
	var seq []string
	d := &rconFailDriver{}
	ctrl := &fakeControl{reply: "ok", seq: &seq}
	m := newManager(t, d, ctrl)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	d.inst.seq = &seq

	res := m.Handle(context.Background(), session.Command{CommandID: "c3", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("stop = %+v, want success", res)
	}
	want := []string{"save-off", "save-all", "stop"}
	if !equalLines(seq, want) {
		t.Fatalf("operation order = %v, want %v (graceful stop must save-off then flush before terminate)", seq, want)
	}
}

// A force stop (cmd.Force) is the operator's "kill it now" escape hatch and must
// NOT attempt the graceful save-all flush — it intentionally skips the save so a
// wedged or unresponsive server can still be terminated (#1007).
func TestStopServerForceSkipsFlush(t *testing.T) {
	var seq []string
	d := &fakeDriver{}
	ctrl := &fakeControl{reply: "ok", seq: &seq}
	m := newManager(t, d, ctrl)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	d.inst.seq = &seq

	res := m.Handle(context.Background(), session.Command{CommandID: "c3", ServerID: s1, Kind: "StopServer", Force: true})
	if !res.Success {
		t.Fatalf("force stop = %+v, want success", res)
	}
	if len(ctrl.lines) != 0 {
		t.Fatalf("force stop issued RCON %v, want none (force skips the graceful flush)", ctrl.lines)
	}
	want := []string{"stop"}
	if !equalLines(seq, want) {
		t.Fatalf("operation order = %v, want %v (force stop terminates without a save)", seq, want)
	}
}

// A failed save-all on the graceful-stop flush must DEGRADE to terminating the
// server, not wedge the stop (#1007): the flush is best-effort, and a stop that
// could not save must still complete (the API gives stop dispatch a bounded
// budget and an unflushed world is no worse than today's pre-fix behavior). Uses
// rconFailDriver so the preFallback hook fires and exercises the save-all code
// path.
func TestStopServerGracefulProceedsWhenSaveFails(t *testing.T) {
	var seq []string
	d := &rconFailDriver{}
	ctrl := &fakeControl{reply: "ok", seq: &seq, failLines: map[string]error{"save-all": fmt.Errorf("rcon down")}}
	m := newManager(t, d, ctrl)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	d.inst.seq = &seq

	res := m.Handle(context.Background(), session.Command{CommandID: "c3", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("stop = %+v, want success even when the save-all flush failed", res)
	}
	if stopped, graceful := d.inst.wasStopped(); !stopped || !graceful {
		t.Fatalf("instance not gracefully stopped after failed flush: stopped=%v graceful=%v", stopped, graceful)
	}
}

// A failed save-off on the graceful-stop flush must still proceed to save-all
// (#1038): save-off is best-effort — if it fails, the flush continues with
// save-all so dirty chunks still land on disk. The stop must succeed regardless.
func TestStopServerGracefulProceedsWhenSaveOffFails(t *testing.T) {
	var seq []string
	d := &rconFailDriver{}
	ctrl := &fakeControl{reply: "ok", seq: &seq, failLines: map[string]error{"save-off": fmt.Errorf("rcon down")}}
	m := newManager(t, d, ctrl)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	d.inst.seq = &seq

	res := m.Handle(context.Background(), session.Command{CommandID: "c3", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("stop = %+v, want success even when save-off failed", res)
	}
	// save-off failed but save-all must still be attempted.
	want := []string{"save-off", "save-all", "stop"}
	if !equalLines(seq, want) {
		t.Fatalf("operation order = %v, want %v (save-off failure must not block save-all)", seq, want)
	}
}

// A failed save-off poisons the RCON connection (#919), so save-all on the same
// connection returns ErrConnBroken. flushBeforeStopWithDriver must redial a fresh
// connection so save-all succeeds (#1040).
func TestStopServerGracefulRedialsAfterPoisonedSaveOff(t *testing.T) {
	var seq []string
	d := &rconFailDriver{}
	poisonCtrl := &fakeControl{
		reply:     "ok",
		seq:       &seq,
		failLines: map[string]error{"save-off": fmt.Errorf("rcon down")},
		poison:    true,
	}
	// After the poisoned ctrl is closed, openControl returns a fresh ctrl.
	freshCtrl := &fakeControl{reply: "ok", seq: &seq}
	var dialCount int
	scratch := t.TempDir()
	m := New(map[string]execution.ExecutionDriver{"container": d}, scratch, regionfsck.Checker{},
		func(context.Context, string, string, string) (execution.ServerControl, error) {
			dialCount++
			if dialCount == 1 {
				return poisonCtrl, nil
			}
			return freshCtrl, nil
		})
	closeWithTest(t, m)
	m.settlePollInterval = 0
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	d.inst.seq = &seq

	res := m.Handle(context.Background(), session.Command{CommandID: "c3", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("stop = %+v, want success even when save-off failed on poisoned connection", res)
	}
	want := []string{"save-off", "save-all", "stop"}
	if !equalLines(seq, want) {
		t.Fatalf("operation order = %v, want %v (must redial and issue save-all after poisoned save-off)", seq, want)
	}
	if dialCount < 2 {
		t.Fatalf("openControl dial count = %d, want >= 2 (must redial after save-off poison)", dialCount)
	}
}

// Cascading RCON failure (#1135): save-off poisons the connection, the manager
// redials, but save-all ALSO fails on the fresh connection (the Minecraft RCON
// server is completely unreachable). The stop must still complete — RCON failure
// should never prevent server shutdown.
func TestStopServerGracefulCompletesWhenBothRCONCommandsFail(t *testing.T) {
	var seq []string
	d := &rconFailDriver{}
	poisonCtrl := &fakeControl{
		reply:     "ok",
		seq:       &seq,
		failLines: map[string]error{"save-off": fmt.Errorf("rcon down")},
		poison:    true,
	}
	// The fresh (redialed) control also fails on save-all — total RCON failure.
	freshCtrl := &fakeControl{
		reply:     "ok",
		seq:       &seq,
		failLines: map[string]error{"save-all": fmt.Errorf("rcon unreachable")},
	}
	var dialCount int
	scratch := t.TempDir()
	m := New(map[string]execution.ExecutionDriver{"container": d}, scratch, regionfsck.Checker{},
		func(context.Context, string, string, string) (execution.ServerControl, error) {
			dialCount++
			if dialCount == 1 {
				return poisonCtrl, nil
			}
			return freshCtrl, nil
		})
	closeWithTest(t, m)
	m.settlePollInterval = 0
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	d.inst.seq = &seq

	res := m.Handle(context.Background(), session.Command{CommandID: "c3", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("stop = %+v, want success even when both RCON commands failed", res)
	}
	if stopped, graceful := d.inst.wasStopped(); !stopped || !graceful {
		t.Fatalf("instance not gracefully stopped after total RCON failure: stopped=%v graceful=%v", stopped, graceful)
	}
	if dialCount < 2 {
		t.Fatalf("openControl dial count = %d, want >= 2 (must redial after save-off poison)", dialCount)
	}
}

func TestServerCommandForwardsOutput(t *testing.T) {
	d := &fakeDriver{}
	ctrl := &fakeControl{reply: "There are 0 players"}
	m := newManager(t, d, ctrl)
	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())

	res := m.Handle(context.Background(), session.Command{CommandID: "c4", ServerID: s1, Kind: "ServerCommand", Line: "list"})
	if !res.Success || res.Output != "There are 0 players" {
		t.Fatalf("ServerCommand = %+v, want output", res)
	}
	if len(ctrl.lines) != 1 || ctrl.lines[0] != "list" {
		t.Fatalf("forwarded lines = %v, want [list]", ctrl.lines)
	}
}

// A console line at the RCON cap is forwarded unchanged (issue #3363).
func TestServerCommandForwardsALineAtTheRCONCap(t *testing.T) {
	ctrl := &fakeControl{reply: "ok"}
	m := newManager(t, &fakeDriver{}, ctrl)
	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())

	line := strings.Repeat("a", MaxConsoleLineBytes)
	res := m.Handle(context.Background(), session.Command{CommandID: "c4", ServerID: s1, Kind: "ServerCommand", Line: line})
	if !res.Success || res.Output != "ok" {
		t.Fatalf("ServerCommand at the cap = %+v, want success", res)
	}
	if len(ctrl.lines) != 1 || ctrl.lines[0] != line {
		t.Fatalf("forwarded %d lines, want the one %d-byte line", len(ctrl.lines), len(line))
	}
}

// One byte past the cap is refused as that command's failure without touching
// RCON: the game server would drop the connection on such a packet without
// answering (issue #3363). The cap is in bytes, so a multi-byte line under the
// cap in characters is refused too.
func TestServerCommandRefusesALinePastTheRCONCap(t *testing.T) {
	for name, line := range map[string]string{
		"ascii":      strings.Repeat("a", MaxConsoleLineBytes+1),
		"multi-byte": strings.Repeat("あ", MaxConsoleLineBytes/3+1),
	} {
		t.Run(name, func(t *testing.T) {
			ctrl := &fakeControl{reply: "ok"}
			m := newManager(t, &fakeDriver{}, ctrl)
			seedScratch(t, m, s1)
			_ = m.Handle(context.Background(), startCmd())

			res := m.Handle(context.Background(), session.Command{CommandID: "c4", ServerID: s1, Kind: "ServerCommand", Line: line})
			if res.Success || res.ErrorCode != session.CommandErrorInternal {
				t.Fatalf("ServerCommand past the cap = %+v, want an INTERNAL failure", res)
			}
			want := fmt.Sprintf("instancemanager: console line is %d bytes, over the %d-byte RCON limit", len(line), MaxConsoleLineBytes)
			if res.ErrorMessage != want {
				t.Fatalf("ErrorMessage = %q, want %q", res.ErrorMessage, want)
			}
			if len(ctrl.lines) != 0 {
				t.Fatalf("%d lines reached RCON, want none", len(ctrl.lines))
			}
		})
	}
}

// TestOpenControlReceivesRunningServerDriver pins the per-server driver
// resolution the RCON dial host depends on: on a worker that advertises both
// drivers, the manager must hand openControl the driver that actually runs each
// server (issue #218). The seam carries the driver name; the resolution itself
// lives in main.go's openControl, exercised here through the driver value the
// manager passes.
func TestOpenControlReceivesRunningServerDriver(t *testing.T) {
	var gotDriver string
	scratch := t.TempDir()
	drivers := map[string]execution.ExecutionDriver{
		"container": &fakeDriver{},
		"docker":    &fakeDriver{},
	}
	m := New(drivers, scratch, regionfsck.Checker{}, func(_ context.Context, _, driver, _ string) (execution.ServerControl, error) {
		gotDriver = driver
		return &fakeControl{reply: "ok"}, nil
	})
	closeWithTest(t, m)

	// Start a container server on the mixed-driver worker.
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("StartServer = %+v, want success", res)
	}

	res := m.Handle(context.Background(), session.Command{CommandID: "c6", ServerID: s1, Kind: "ServerCommand", Line: "list"})
	if !res.Success {
		t.Fatalf("ServerCommand = %+v, want success", res)
	}
	if gotDriver != "container" {
		t.Fatalf("openControl driver = %q, want container (the driver that started the server)", gotDriver)
	}
}

// versionRecorder is an openControl double that records the Minecraft version
// every RCON dial carries, handing out a control that answers every line.
type versionRecorder struct {
	mu       sync.Mutex
	versions []string
}

func (r *versionRecorder) open(_ context.Context, _, _, mcVersion string) (execution.ServerControl, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.versions = append(r.versions, mcVersion)
	return &fakeControl{reply: "ok"}, nil
}

func (r *versionRecorder) dials() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]string(nil), r.versions...)
}

// newVersionRecordingManager builds a Manager over d whose RCON dials land in
// the returned recorder.
func newVersionRecordingManager(t *testing.T, d execution.ExecutionDriver) (*Manager, *versionRecorder) {
	t.Helper()
	rec := &versionRecorder{}
	m := New(map[string]execution.ExecutionDriver{"container": d}, t.TempDir(), regionfsck.Checker{}, rec.open).WithTransfer(&fakeTransfer{})
	m.settlePollInterval = 0
	closeWithTest(t, m)
	return m, rec
}

// assertDialsCarry fails unless at least one RCON dial happened and every one
// carried want.
func assertDialsCarry(t *testing.T, got []string, want string) {
	t.Helper()
	if len(got) == 0 {
		t.Fatal("no RCON dial happened")
	}
	for i, v := range got {
		if v != want {
			t.Fatalf("RCON dial %d carried Minecraft version %q, want %q", i, v, want)
		}
	}
}

// TestOpenControlReceivesTheServerMinecraftVersion pins that every RCON dial for
// a server carries that server's Minecraft version, which decides the charset
// its RCON password is read in (issue #3116). The running-server paths take it
// from the StartServer command; the stop paths, which evict that command before
// they dial, carry it alongside the driver name.
func TestOpenControlReceivesTheServerMinecraftVersion(t *testing.T) {
	for _, tc := range []struct {
		name string
		cmd  session.Command
	}{
		{"console command", session.Command{CommandID: "c", ServerID: s1, Kind: "ServerCommand", Line: "list"}},
		{"snapshot quiesce", snapshotCmd()},
		{"graceful stop flush", session.Command{CommandID: "c", ServerID: s1, Kind: "StopServer"}},
		{"restart flush", session.Command{CommandID: "c", ServerID: s1, Kind: "RestartServer"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m, rec := newVersionRecordingManager(t, &rconFailDriver{})
			startRunning(t, m)

			_ = m.Handle(context.Background(), tc.cmd)

			assertDialsCarry(t, rec.dials(), startCmd().MinecraftVersion)
		})
	}
}

func TestStatusEventsAreForwarded(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())

	// The manager forwards the instance's events, mapping to session.StatusEvent.
	select {
	case ev := <-m.Events():
		if ev.ServerID != s1 || ev.State != "running" {
			t.Fatalf("forwarded event = %+v, want s1 running", ev)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("no status event forwarded")
	}
}

// A crash the driver classified reaches the session with its reason's wire name
// beside the detail (issue #1093).
func TestCrashReasonIsForwarded(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())
	<-m.Events() // the seeded running event

	d.inst.events <- execution.StatusEvent{
		ServerID: s1, State: execution.StateCrashed, Detail: "boom",
		CrashReason: execution.CrashReasonForgeInstallJavaIncompatible,
	}

	select {
	case ev := <-m.Events():
		if ev.State != "crashed" || ev.Detail != "boom" || ev.CrashReason != "forge_install_java_incompatible" {
			t.Fatalf("forwarded event = %+v, want crashed/boom/forge_install_java_incompatible", ev)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("no status event forwarded")
	}
}

func TestRestartStopsAndStarts(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())
	first := d.inst

	res := m.Handle(context.Background(), session.Command{CommandID: "c5", ServerID: s1, Kind: "RestartServer"})
	if !res.Success {
		t.Fatalf("restart = %+v, want success", res)
	}
	if stopped, _ := first.wasStopped(); !stopped {
		t.Fatal("restart did not stop the old instance")
	}
	if d.startCount() != 2 {
		t.Fatalf("restart started %d times total, want 2", d.startCount())
	}
}

// An in-place restart with fakeInstance (which does not call preFallback): no
// save-all appears in the sequence. The real driver calls preFallback always
// before stop on the graceful path (#1007).
func TestRestartRCONSuccessSkipsFlush(t *testing.T) {
	var seq []string
	d := &fakeDriver{}
	ctrl := &fakeControl{reply: "ok", seq: &seq}
	m := newManager(t, d, ctrl)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	d.inst.seq = &seq

	res := m.Handle(context.Background(), session.Command{CommandID: "c5", ServerID: s1, Kind: "RestartServer"})
	if !res.Success {
		t.Fatalf("restart = %+v, want success", res)
	}
	want := []string{"stop"}
	if !equalLines(seq, want) {
		t.Fatalf("operation order = %v, want %v (fakeInstance does not exercise preFallback)", seq, want)
	}
}

// When a restart uses rconFailInstance (which calls preFallback), the flush
// must run: the relaunch re-reads the same on-disk scratch, so unflushed dirty
// chunks would roll the block edits back (#1007).
func TestRestartRCONFailureFlushesBeforeTerminate(t *testing.T) {
	var seq []string
	d := &rconFailDriver{}
	ctrl := &fakeControl{reply: "ok", seq: &seq}
	m := newManager(t, d, ctrl)
	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	d.inst.seq = &seq

	res := m.Handle(context.Background(), session.Command{CommandID: "c5", ServerID: s1, Kind: "RestartServer"})
	if !res.Success {
		t.Fatalf("restart = %+v, want success", res)
	}
	want := []string{"save-off", "save-all", "stop"}
	if !equalLines(seq, want) {
		t.Fatalf("operation order = %v, want %v (graceful restart must save-off then flush before terminate)", seq, want)
	}
}

// A successful restart's result carries the RestartServer's correlation id, not
// the internal StartServer command's id, so the API can match it to the command
// it issued.
func TestRestartResultCarriesOriginalCorrelationID(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())

	res := m.Handle(context.Background(), session.Command{CommandID: "restart-id", ServerID: s1, Kind: "RestartServer"})
	if !res.Success {
		t.Fatalf("restart = %+v, want success", res)
	}
	if res.CommandID != "restart-id" {
		t.Fatalf("restart result CommandID = %q, want %q", res.CommandID, "restart-id")
	}
}

// A driver Start error wrapping execution.ErrPortConflict surfaces as the
// sanitized port_conflict code, not the generic internal one (issue #225).
func TestStartPortConflictSurfacesCode(t *testing.T) {
	d := &fakeDriver{startErr: fmt.Errorf("containerdriver: start: %w", execution.ErrPortConflict)}
	m := newManager(t, d, nil)

	seedScratch(t, m, s1)
	res := m.Handle(context.Background(), startCmd())
	if res.Success || res.ErrorCode != session.CommandErrorPortConflict {
		t.Fatalf("start = %+v, want PORT_CONFLICT failure", res)
	}
}

// A driver Start error wrapping execution.ErrImageMissing surfaces as the
// sanitized image_missing code (issue #225).
func TestStartImageMissingSurfacesCode(t *testing.T) {
	d := &fakeDriver{startErr: fmt.Errorf("containerdriver: create: %w", execution.ErrImageMissing)}
	m := newManager(t, d, nil)

	seedScratch(t, m, s1)
	res := m.Handle(context.Background(), startCmd())
	if res.Success || res.ErrorCode != session.CommandErrorImageMissing {
		t.Fatalf("start = %+v, want IMAGE_MISSING failure", res)
	}
}

// A driver Start error wrapping execution.ErrBackendUnavailable (a bounded
// Docker call that timed out, or a leftover container the driver could not
// remove) surfaces as the retryable unavailable code, not the generic internal
// one (issue #3673).
func TestStartBackendUnavailableSurfacesCode(t *testing.T) {
	d := &fakeDriver{startErr: fmt.Errorf("containerdriver: start container: container start timed out after 10s: %w", execution.ErrBackendUnavailable)}
	m := newManager(t, d, nil)

	seedScratch(t, m, s1)
	res := m.Handle(context.Background(), startCmd())
	if res.Success || res.ErrorCode != session.CommandErrorUnavailable {
		t.Fatalf("start = %+v, want UNAVAILABLE failure", res)
	}
}

// An unclassified driver Start error keeps the generic internal code (issue #225).
func TestStartUnclassifiedFailureIsInternal(t *testing.T) {
	d := &fakeDriver{startErr: fmt.Errorf("daemon unreachable")}
	m := newManager(t, d, nil)

	seedScratch(t, m, s1)
	res := m.Handle(context.Background(), startCmd())
	if res.Success || res.ErrorCode != session.CommandErrorInternal {
		t.Fatalf("start = %+v, want INTERNAL failure", res)
	}
}

func TestUnknownKindIsInternalError(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	res := m.Handle(context.Background(), session.Command{CommandID: "c6", ServerID: s1, Kind: "Mystery"})
	if res.Success || res.ErrorCode != session.CommandErrorInternal {
		t.Fatalf("unknown kind = %+v, want INTERNAL", res)
	}
}
