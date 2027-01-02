package containerdriver

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/serverproperties"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// fakeDocker is an in-memory dockerAPI. Wait blocks until the test (or a
// stop/kill) releases it, so no Docker daemon runs in CI.
type fakeDocker struct {
	mu sync.Mutex

	createSpec CreateSpec
	createErr  error
	startErr   error
	// startRunsThenBlocks models a start the daemon carries out but does not
	// answer: Start marks the container running (runningID), then blocks until its
	// context is done and returns the context error. While runningID is set, List
	// and Inspect report the container running, until a stop or a Remove of it
	// succeeds. onStart, when set, runs first in every Start,
	// outside the lock.
	startRunsThenBlocks bool
	runningID           string
	onStart             func()
	// leftoverWaits, when it holds a channel for an id, makes Wait of that
	// container block on it (or until its context is done) instead of on the
	// instance's shared exited channel. A stop of the leftover (runningID) closes
	// it, modelling a leftover that exits on SIGTERM.
	leftoverWaits map[string]chan struct{}
	// conflictsLeft makes the next N Create calls return errNameConflict before a
	// success, modelling the create racing the async removal of the exited
	// container. createCalls counts every Create call.
	conflictsLeft int
	createCalls   int
	// onCreate, when set, runs at the start of every Create call.
	onCreate func()
	// createBlocksUntilCtxDone models a stalled daemon for Create once the
	// scripted conflicts are spent: the call blocks until its context is
	// cancelled and then returns the context error.
	createBlocksUntilCtxDone bool
	// createCtxErrs records ctx.Err() at each Create call, so a test can assert a
	// create arrived on a live context.
	createCtxErrs []error
	// createImageMissesLeft makes the next N Create calls fail with the daemon's
	// "No such image" prose before a success, modelling a host that lacks the base
	// image until the driver pulls it. imagePulls records the images
	// passed to ImagePull (in order); imagePullErr forces a pull failure.
	createImageMissesLeft int
	imagePulls            []string
	imagePullErr          error
	// onImagePull, when set, runs in every ImagePull outside the lock with the
	// pull's context, and its error fails the pull: a test can make the pull take
	// time.
	onImagePull func(ctx context.Context) error

	// inspectInfo / inspectErr are returned by Inspect when resolving a conflict.
	// inspectSteps, when non-empty, scripts the wait-for-name-free loop: each
	// Inspect call pops the next step (the last step repeats once exhausted), so a
	// test can model the name flickering as the daemon finishes teardown.
	inspectInfo  ContainerInfo
	inspectErr   error
	inspectSteps []inspectStep
	// inspectBlocksUntilCtxDone models a wedged daemon for Inspect: the call
	// blocks until its context is cancelled and then returns the context error.
	// It drives the probe-Inspect-bounded test: without a context
	// deadline on the Inspect call the probe would hang past the probe deadline.
	inspectBlocksUntilCtxDone bool

	stopCalled bool
	stopNoExit bool
	// stopBudgetLeft records how much of its context deadline the driver's Stop or
	// Terminate call still had when it arrived (stopBudgetSeen marks it
	// recorded). It is the measurement the stop-deadline pin reads: the
	// escalation budget must not have been spent by the pre-stop flush.
	stopBudgetLeft time.Duration
	stopBudgetSeen bool
	// stopBlocksUntilCancel models a wedged daemon: Stop ignores the timeout and
	// blocks until its context is cancelled, returning the context error. It drives
	// the bounded-Sweep test; without a per-call deadline on Sweep's
	// Stop call this would block forever and the test would hang.
	stopBlocksUntilCancel bool
	// stopped records the ids passed to Stop or Terminate (in order), and stopErr
	// fails either. Used by the Sweep tests to assert the graceful-stop-before-remove
	// ordering for running orphans.
	stopped []string
	stopErr error
	// ops records, in order, each stop (Stop or Terminate) as "stop <id>" and each
	// Remove as "remove <id>", so a test can tell which came first.
	ops []string
	// daemonStops counts Stop calls (`docker stop`, daemon-side SIGKILL) and
	// terminates Terminate calls (SIGTERM alone).
	daemonStops int
	terminates  int
	// handOffs records each HandOff (a Worker shutdown giving a stop to the
	// daemon) with the grace it passed.
	handOffs []handOffCall
	// signalled models the daemon's `docker stop` sending SIGTERM at once:
	// each HandOff closes it (once). handOffBlock, when set, holds every
	// HandOff until it is closed, modelling a slow daemon.
	signalled    chan struct{}
	signalOnce   sync.Once
	handOffBlock chan struct{}
	// handOffErr, when set, fails every HandOff: the daemon never got the stop.
	// handOffHook, when set, runs first in every HandOff, outside the lock, with the
	// attempt's index (from 0); an error it returns fails that attempt.
	// handOffAttempts counts every HandOff, failed or not.
	handOffErr      error
	handOffHook     func(n int) error
	handOffAttempts int
	// beforeKill, when set, runs once at the start of the next Kill, outside the
	// lock, so a test can interleave a hand-off with the Worker's own kill.
	beforeKill func()
	killCalled bool
	killCalls  int
	// killNoExit models a container that survives docker kill: Kill records the
	// call but does not release Wait, so the post-Kill waitExitDone times out.
	killNoExit bool
	// killSurvive counts how many leading Kill calls survive (do not release Wait);
	// each Kill decrements it, and a Kill at zero exits the container. It models a
	// container that lingers through the first kill(s) and dies on a later retry,
	// driving the re-attemptable-Stop path.
	killSurvive int
	// killErrs scripts per-call Kill errors (the last entry repeats once exhausted);
	// a nil entry lets that Kill proceed normally. It models a docker kill call that
	// errors (hung/erroring daemon) on the first attempt and succeeds on a retry,
	// driving the kill-error re-attemptable-Stop path.
	killErrs []error
	removed  []string

	listResult []Container
	listErr    error
	// listBlocksUntilCtxDone models a stalled daemon for List: the call blocks
	// until its context is cancelled and then returns the context error.
	listBlocksUntilCtxDone bool
	removeErr              error
	// removeErrs, when non-empty, scripts per-call Remove results for the loop
	// (the last entry repeats once exhausted); empty falls back to removeErr.
	removeErrs []error
	// removeErrFor fails the Remove of the named container id, whatever the order
	// the calls arrive in (the sweep removes its orphans concurrently).
	removeErrFor map[string]error
	// removeCtxErrs records ctx.Err() at each Remove call, so a test can assert a
	// cleanup Remove was issued on a live context rather than the already-cancelled
	// command context.
	removeCtxErrs []error
	// removeStallsLeft models a stalled daemon for the next N Remove calls: each
	// blocks until its context is cancelled and then returns the context error.
	removeStallsLeft int

	exitCode int64
	exitErr  error
	exited   chan struct{}
	// waitGate, when non-nil, drives Wait result-by-result instead of the single
	// f.exited release: each Wait call blocks reading one waitResult from it, so a
	// test can script a transport error on the first Wait followed by a real exit
	// on the re-attached waiter.
	waitGate chan waitResult

	// logBody is the multiplexed stream Logs returns; logErr forces a Logs error.
	logBody io.Reader
	logErr  error
	// logsFollowUntilCtxDone makes the Logs stream behave as the Engine's follow
	// does on a quiet container: a Read blocks until the request context is
	// cancelled and then fails with its error.
	logsFollowUntilCtxDone bool
	// stats is returned by Stats; statsErr forces a Stats error.
	stats    ContainerStats
	statsErr error
}

// inspectStep is one scripted Inspect result for the wait-for-name-free loop.
type inspectStep struct {
	info ContainerInfo
	err  error
}

// waitResult is one scripted Wait outcome delivered through waitGate.
type waitResult struct {
	code int64
	err  error
}

func newFakeDocker() *fakeDocker {
	return &fakeDocker{exited: make(chan struct{})}
}

func (f *fakeDocker) Logs(ctx context.Context, _ string) (io.ReadCloser, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.logErr != nil {
		return nil, f.logErr
	}
	if f.logsFollowUntilCtxDone {
		return io.NopCloser(ctxFollowReader{ctx}), nil
	}
	body := f.logBody
	if body == nil {
		body = strings.NewReader("")
	}
	return io.NopCloser(body), nil
}

func (f *fakeDocker) Stats(_ context.Context, _ string) (ContainerStats, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.stats, f.statsErr
}

func (f *fakeDocker) Create(ctx context.Context, spec CreateSpec) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.createCalls++
	f.createCtxErrs = append(f.createCtxErrs, ctx.Err())
	if f.onCreate != nil {
		f.onCreate()
	}
	if f.createErr != nil {
		return "", f.createErr
	}
	if f.createImageMissesLeft > 0 {
		f.createImageMissesLeft--
		return "", errors.New(
			"containerdriver: POST /containers/create: status 404: No such image: " + spec.Image)
	}
	if f.conflictsLeft > 0 {
		f.conflictsLeft--
		return "", errNameConflict
	}
	if f.createBlocksUntilCtxDone {
		f.mu.Unlock()
		<-ctx.Done()
		f.mu.Lock()
		return "", ctx.Err()
	}
	f.createSpec = spec
	return "container-1", nil
}

func (f *fakeDocker) ImagePull(ctx context.Context, image string) error {
	f.mu.Lock()
	hook := f.onImagePull
	f.mu.Unlock()
	if hook != nil {
		if err := hook(ctx); err != nil {
			return err
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.imagePulls = append(f.imagePulls, image)
	return f.imagePullErr
}

func (f *fakeDocker) Inspect(ctx context.Context, name string) (ContainerInfo, error) {
	f.mu.Lock()
	block := f.inspectBlocksUntilCtxDone
	if !block && name != "" && name == f.runningID {
		f.mu.Unlock()
		return ContainerInfo{ID: name, Running: true}, nil
	}
	if !block {
		if len(f.inspectSteps) > 0 {
			step := f.inspectSteps[0]
			if len(f.inspectSteps) > 1 {
				f.inspectSteps = f.inspectSteps[1:]
			}
			f.mu.Unlock()
			return step.info, step.err
		}
		info, err := f.inspectInfo, f.inspectErr
		f.mu.Unlock()
		return info, err
	}
	f.mu.Unlock()
	<-ctx.Done()
	return ContainerInfo{}, ctx.Err()
}

func (f *fakeDocker) Start(ctx context.Context, id string) error {
	f.mu.Lock()
	hook, block, startErr := f.onStart, f.startRunsThenBlocks, f.startErr
	if block {
		f.runningID = id
	}
	f.mu.Unlock()
	if hook != nil {
		hook()
	}
	if block {
		<-ctx.Done()
		return ctx.Err()
	}
	return startErr
}

func (f *fakeDocker) Stop(ctx context.Context, id string, _ time.Duration) error {
	f.mu.Lock()
	f.daemonStops++
	f.mu.Unlock()
	return f.term(ctx, id)
}

// Terminate shares Stop's behaviour fields: both are the SIGTERM a stop sends,
// the sweep's fixed-grace fallback's through `docker stop` and every other stop's
// through the kill endpoint, so stopCalled, stopNoExit, stopErr and the rest
// model either. Which of the two was used is counted apart (daemonStops,
// terminates), since only the kill endpoint leaves the SIGKILL to the driver.
func (f *fakeDocker) Terminate(ctx context.Context, id string) error {
	f.mu.Lock()
	f.terminates++
	f.mu.Unlock()
	return f.term(ctx, id)
}

// handOffCall is one recorded HandOff.
type handOffCall struct {
	id    string
	grace time.Duration
}

// HandOff records the hand-off and leaves the container as it is: the daemon's
// kill lands only once the grace runs out, which no test waits for.
func (f *fakeDocker) HandOff(_ context.Context, id string, grace time.Duration) error {
	f.mu.Lock()
	block, hook, n := f.handOffBlock, f.handOffHook, f.handOffAttempts
	f.handOffAttempts++
	f.mu.Unlock()
	if block != nil {
		<-block
	}
	if hook != nil {
		if err := hook(n); err != nil {
			return err
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.handOffErr != nil {
		return f.handOffErr
	}
	f.handOffs = append(f.handOffs, handOffCall{id: id, grace: grace})
	if f.signalled != nil {
		f.signalOnce.Do(func() { close(f.signalled) })
	}
	return nil
}

func (f *fakeDocker) handOffAttemptCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.handOffAttempts
}

func (f *fakeDocker) terminateCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.terminates
}

func (f *fakeDocker) handOffCalls() []handOffCall {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]handOffCall(nil), f.handOffs...)
}

func (f *fakeDocker) daemonStopCalled() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.daemonStops > 0
}

func (f *fakeDocker) terminateCalled() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.terminates > 0
}

func (f *fakeDocker) term(ctx context.Context, id string) error {
	deadline, hasDeadline := ctx.Deadline()
	f.mu.Lock()
	f.stopCalled = true
	if hasDeadline {
		f.stopBudgetLeft = time.Until(deadline)
		f.stopBudgetSeen = true
	}
	f.stopped = append(f.stopped, id)
	f.ops = append(f.ops, "stop "+id)
	// A stop of the container a start left running (runningID) ends that one, not
	// the instance whose exit the shared exited channel releases.
	leftover := id != "" && id == f.runningID
	noExit := f.stopNoExit
	stopErr := f.stopErr
	blockUntilCancel := f.stopBlocksUntilCancel
	f.mu.Unlock()
	if blockUntilCancel {
		<-ctx.Done()
		return ctx.Err()
	}
	if stopErr != nil {
		return stopErr
	}
	switch {
	case noExit:
	case leftover:
		f.mu.Lock()
		f.runningID = ""
		if ch := f.leftoverWaits[id]; ch != nil {
			close(ch)
		}
		f.mu.Unlock()
	default:
		f.exit(0, nil)
	}
	return nil
}

func (f *fakeDocker) Kill(_ context.Context, id string) error {
	f.mu.Lock()
	hook := f.beforeKill
	f.beforeKill = nil
	f.mu.Unlock()
	if hook != nil {
		hook()
	}
	f.mu.Lock()
	f.killCalled = true
	f.killCalls++
	if len(f.killErrs) > 0 {
		err := f.killErrs[0]
		if len(f.killErrs) > 1 {
			f.killErrs = f.killErrs[1:]
		}
		if err != nil {
			f.mu.Unlock()
			return err
		}
	}
	survive := f.killNoExit || f.killSurvive > 0
	if f.killSurvive > 0 {
		f.killSurvive--
	}
	// A kill of the container a start left running (runningID) ends that one, as
	// a stop of it does.
	leftover := id != "" && id == f.runningID
	if leftover && !survive {
		f.runningID = ""
	}
	f.mu.Unlock()
	if !survive && !leftover {
		f.exit(137, nil)
	}
	return nil
}

func (f *fakeDocker) killCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.killCalls
}

func (f *fakeDocker) Wait(ctx context.Context, id string) (int64, error) {
	f.mu.Lock()
	gate := f.waitGate
	own := f.leftoverWaits[id]
	f.mu.Unlock()
	if own != nil {
		select {
		case <-own:
			return 0, nil
		case <-ctx.Done():
			return 0, ctx.Err()
		}
	}
	if gate != nil {
		r := <-gate
		return r.code, r.err
	}
	<-f.exited
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.exitCode, f.exitErr
}

func (f *fakeDocker) Remove(ctx context.Context, id string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.removed = append(f.removed, id)
	f.ops = append(f.ops, "remove "+id)
	f.removeCtxErrs = append(f.removeCtxErrs, ctx.Err())
	if f.removeStallsLeft > 0 {
		f.removeStallsLeft--
		f.mu.Unlock()
		<-ctx.Done()
		f.mu.Lock()
		return ctx.Err()
	}
	if err, ok := f.removeErrFor[id]; ok {
		return err
	}
	err := f.removeErr
	if len(f.removeErrs) > 0 {
		err = f.removeErrs[0]
		if len(f.removeErrs) > 1 {
			f.removeErrs = f.removeErrs[1:]
		}
	}
	if err == nil && id == f.runningID {
		f.runningID = ""
	}
	return err
}

func (f *fakeDocker) List(ctx context.Context, _, _ string) ([]Container, error) {
	f.mu.Lock()
	block, running := f.listBlocksUntilCtxDone, f.runningID
	f.mu.Unlock()
	if block {
		<-ctx.Done()
		return nil, ctx.Err()
	}
	if running != "" {
		return []Container{{ID: running, Name: "/mcsd-s1", State: containerStateRunning}}, nil
	}
	return f.listResult, f.listErr
}

// PublishedPorts reports the last created container's publications, as a daemon
// reports them once the container has started (assignHostPorts), and none once
// it has exited (exit), as a daemon reports none for an exited container.
func (f *fakeDocker) PublishedPorts(context.Context, string) ([]PortMapping, bool, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	select {
	case <-f.exited:
		return nil, false, nil
	default:
	}
	return assignHostPorts(f.createSpec.Ports), true, nil
}

// fakeAssignedHostPort and fakeAssignedUDPHostPort are the host ports the fake
// daemons give a TCP and a UDP port published with no host port, as a daemon
// picks one at the start. No test publishes a container port with either number.
const (
	fakeAssignedHostPort    = "32771"
	fakeAssignedUDPHostPort = "32772"
)

// assignHostPorts is ports as the daemon publishes them: each one with no host
// port at fakeAssignedHostPort, or fakeAssignedUDPHostPort for a UDP one.
func assignHostPorts(ports []PortMapping) []PortMapping {
	published := slices.Clone(ports)
	for n := range published {
		switch {
		case published[n].HostPort != "":
		case published[n].UDP:
			published[n].HostPort = fakeAssignedUDPHostPort
		default:
			published[n].HostPort = fakeAssignedHostPort
		}
	}
	return published
}

// ctxFollowReader is a log follow with nothing to send: Read blocks until ctx is
// cancelled, as the Engine client's response body does.
type ctxFollowReader struct{ ctx context.Context }

func (r ctxFollowReader) Read([]byte) (int, error) {
	<-r.ctx.Done()
	return 0, r.ctx.Err()
}

// exit releases Wait with the given code/error, simulating container exit.
func (f *fakeDocker) exit(code int64, err error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	select {
	case <-f.exited:
	default:
		f.exitCode = code
		f.exitErr = err
		close(f.exited)
	}
}

func (f *fakeDocker) stopWasCalled() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.stopCalled
}

// stopBudget reports how much of its deadline the driver's Stop or Terminate call
// had left on arrival, and whether one with a deadline was seen at all.
func (f *fakeDocker) stopBudget() (time.Duration, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.stopBudgetLeft, f.stopBudgetSeen
}

func (f *fakeDocker) killWasCalled() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.killCalled
}

// The container's demuxed log stream flows through to Logs() as LogEvents; the
// log channel closes after the container exits and supervise tears down.
func TestContainerLogCaptureFlowsToLogs(t *testing.T) {
	docker := newFakeDocker()
	var body strings.Builder
	body.Write(frame(dockerStreamStdout, "server starting\n"))
	body.Write(frame(dockerStreamStderr, "a warning\n"))
	docker.logBody = strings.NewReader(body.String())

	d := newTestDriver(docker, nil, errors.New("no rcon"))
	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	src, ok := inst.(execution.LogSource)
	if !ok {
		t.Fatal("container instance should be a LogSource")
	}

	// Exit the container so supervise ends the follow, drains, and closes the pump.
	docker.exit(0, nil)

	var stdout, stderr []string
	for ev := range src.Logs() {
		switch ev.Stream {
		case execution.LogStreamStdout:
			stdout = append(stdout, ev.Line)
		case execution.LogStreamStderr:
			stderr = append(stderr, ev.Line)
		}
	}
	if len(stdout) != 1 || stdout[0] != "server starting" {
		t.Fatalf("stdout = %v", stdout)
	}
	if len(stderr) != 1 || stderr[0] != "a warning" {
		t.Fatalf("stderr = %v", stderr)
	}
}

// Sample forwards the Engine stats sample as a MetricsSample; a stats error
// surfaces so the manager can fall back to up-only.
func TestContainerSample(t *testing.T) {
	docker := newFakeDocker()
	docker.stats = ContainerStats{CPUMillis: 250, MemoryBytes: 1 << 20}
	ctrl := &fakeControl{listReply: "There are 5 of a max of 20 players online: a, b, c, d, e"}
	d := newTestDriver(docker, ctrl, nil)
	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	defer docker.exit(0, nil)

	stats, ok := inst.(execution.StatsSource)
	if !ok {
		t.Fatal("container instance should be a StatsSource")
	}
	got, err := stats.Sample(context.Background())
	if err != nil {
		t.Fatalf("Sample: %v", err)
	}
	if got.CPUMillis != 250 || got.MemoryBytes != 1<<20 || got.ServerID != "s1" {
		t.Fatalf("sample = %+v", got)
	}
	if got.PlayerCount != 5 {
		t.Fatalf("PlayerCount = %d, want 5", got.PlayerCount)
	}
	if !got.PlayerNamesKnown || !slices.Equal(got.PlayerNames, []string{"a", "b", "c", "d", "e"}) {
		t.Fatalf("PlayerNames = %q (known %v), want a to e", got.PlayerNames, got.PlayerNamesKnown)
	}

	docker.statsErr = errors.New("daemon unreachable")
	if _, err := stats.Sample(context.Background()); err == nil {
		t.Fatal("expected Sample to surface a stats error")
	}
}

// Sample still succeeds with honest zeroes when RCON is unavailable.
func TestContainerSampleNoRCON(t *testing.T) {
	docker := newFakeDocker()
	docker.stats = ContainerStats{CPUMillis: 100, MemoryBytes: 4096}
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	defer docker.exit(0, nil)

	stats, ok := inst.(execution.StatsSource)
	if !ok {
		t.Fatal("container instance should be a StatsSource")
	}
	got, err := stats.Sample(context.Background())
	if err != nil {
		t.Fatalf("Sample: %v", err)
	}
	if got.CPUMillis != 100 || got.MemoryBytes != 4096 {
		t.Fatalf("sample = %+v", got)
	}
	if got.PlayerCount != 0 {
		t.Fatalf("PlayerCount = %d, want 0 (RCON unavailable)", got.PlayerCount)
	}
}

// queryPlayers dials RCON once and reuses that connection across samples, so
// the server does not log a "Thread RCON Client started/shutting down" pair on
// every metrics tick.
func TestQueryPlayerCountReusesConnection(t *testing.T) {
	ctrl := &fakeMetricsControl{listReply: "There are 4 of a max of 20 players online: a, b, c, d"}
	var dials int
	inst := &instance{
		spec:     execution.InstanceSpec{ServerID: "s1"},
		launched: launchedS1(),
		openControl: func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
			dials++
			return ctrl, nil
		},
	}

	for tick := 0; tick < 3; tick++ {
		if got := inst.queryPlayers(context.Background()).count; got != 4 {
			t.Fatalf("tick %d: player count = %d, want 4", tick, got)
		}
	}
	if dials != 1 {
		t.Fatalf("dials = %d, want 1 (the connection must be reused across samples)", dials)
	}
	if ctrl.closeCount != 0 {
		t.Fatalf("close count = %d, want 0 (a healthy connection must not be closed between samples)", ctrl.closeCount)
	}
}

// EssentialsX replaces "list" on a Paper server with a reply that has no count
// the parser reads. The vanilla command stays reachable as "minecraft:list", and
// later samples go straight to it.
func TestQueryPlayersAsksVanillaListWhenAPluginReplacedIt(t *testing.T) {
	ctrl := &fakeMetricsControl{
		listReply: "§6There are §c3§6 out of maximum §c20§6 players online.\n" +
			"§6default§r: Alex, Steve, Notch\n",
		vanillaListReply: "There are 3 of a max of 20 players online: Alex, Steve, Notch",
	}
	inst := &instance{
		spec:     execution.InstanceSpec{ServerID: "s1"},
		launched: launchedS1(),
		openControl: func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
			return ctrl, nil
		},
	}

	for tick := 0; tick < 2; tick++ {
		got := inst.queryPlayers(context.Background())
		if want := []string{"Alex", "Steve", "Notch"}; got.count != 3 || !got.namesKnown || !slices.Equal(got.names, want) {
			t.Fatalf("tick %d: players = %+v, want 3 with names %q", tick, got, want)
		}
	}
	if want := []string{"list", "minecraft:list", "minecraft:list"}; !slices.Equal(ctrl.lines, want) {
		t.Errorf("commands = %q, want %q", ctrl.lines, want)
	}
}

// A metrics connection poisoned by an Execute error (execution.ErrConnBroken) is
// discarded and redialed on the next sample — exactly once, not in a hot loop.
func TestQueryPlayerCountRedialsAfterPoison(t *testing.T) {
	broken := &fakeMetricsControl{execErr: execution.ErrConnBroken}
	fresh := &fakeMetricsControl{listReply: "There are 2 of a max of 20 players online: a, b"}
	controls := []execution.ServerControl{broken, fresh}
	var dials int
	inst := &instance{
		spec:     execution.InstanceSpec{ServerID: "s1"},
		launched: launchedS1(),
		openControl: func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
			// Indexing panics on a third dial, so a hot-loop redial fails the test.
			ctrl := controls[dials]
			dials++
			return ctrl, nil
		},
	}

	// The first sample breaks: degrade to 0 and discard the poisoned connection.
	if got := inst.queryPlayers(context.Background()).count; got != 0 {
		t.Fatalf("broken sample = %d, want 0", got)
	}
	if broken.closeCount != 1 {
		t.Fatalf("poisoned connection close count = %d, want 1 (it must be discarded)", broken.closeCount)
	}
	// The next sample redials once and reads the real count off the fresh connection.
	if got := inst.queryPlayers(context.Background()).count; got != 2 {
		t.Fatalf("redial sample = %d, want 2", got)
	}
	if dials != 2 {
		t.Fatalf("dials = %d, want 2 (exactly one redial after a poison)", dials)
	}
}

// A dial failure degrades the sample to 0 without caching a connection, so the
// next tick retries the dial rather than the whole sample failing.
func TestQueryPlayerCountDegradesToZeroOnDialFailure(t *testing.T) {
	var dials int
	inst := &instance{
		spec:     execution.InstanceSpec{ServerID: "s1"},
		launched: launchedS1(),
		logger:   slog.New(slog.DiscardHandler),
		openControl: func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
			dials++
			return nil, errors.New("rcon not ready")
		},
	}

	for tick := 0; tick < 2; tick++ {
		if got := inst.queryPlayers(context.Background()).count; got != 0 {
			t.Fatalf("tick %d: player count = %d, want 0 on dial failure", tick, got)
		}
	}
	if dials != 2 {
		t.Fatalf("dials = %d, want 2 (a failed dial is retried next tick, not cached)", dials)
	}
}

// A player-count RCON open failure is logged once per cause, not on every metrics
// tick: a refused server.properties or any other persistent cause is
// visible in the Worker log without one line per sample. A different cause is
// logged again, and so is a cause that comes back after an open succeeded.
func TestQueryPlayerCountLogsOpenFailureOncePerCause(t *testing.T) {
	refused := errors.New("rcon: read server.properties: serverproperties: /scratch/s1/server.properties is larger than 65536 bytes; refusing to read it")
	refusedDial := errors.New("rcon: dial 127.0.0.1:25575: connect: connection refused")
	ctrl := &fakeMetricsControl{execErr: errors.New("poisoned")}
	results := []error{refused, refused, refused, refusedDial, refusedDial, nil, refused}
	var dials int
	logged := &syncBuffer{}
	inst := &instance{
		spec:     execution.InstanceSpec{ServerID: "s1"},
		launched: launchedS1(),
		logger:   slog.New(slog.NewTextHandler(logged, nil)),
		openControl: func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
			err := results[dials]
			dials++
			if err != nil {
				return nil, err
			}
			// The open succeeds; the poisoned connection is discarded so the next tick
			// opens again.
			return ctrl, nil
		},
	}

	for range results {
		inst.queryPlayers(context.Background())
	}

	out := logged.String()
	if got := strings.Count(out, "player count: open rcon failed"); got != 3 {
		t.Fatalf("open-failure log lines = %d, want 3 (one per cause, again after a success); log:\n%s", got, out)
	}
	if got := strings.Count(out, "refusing to read it"); got != 2 {
		t.Fatalf("refused-file log lines = %d, want 2; log:\n%s", got, out)
	}
	if !strings.Contains(out, "level=WARN") || !strings.Contains(out, "server_id=s1") {
		t.Fatalf("log = %q, want a WARN carrying the server id", out)
	}
}

// The once-per-cause key ignores per-connection detail: a peer that resets every
// RCON handshake fails each open with the same cause but a different client
// ephemeral port in the error text, and that must still be one log line, not one
// per metrics tick.
func TestQueryPlayerCountDedupsOpenFailureAcrossEphemeralPorts(t *testing.T) {
	reset := func(localPort int) error {
		return fmt.Errorf("rcon: read length: %w", &net.OpError{
			Op: "read", Net: "tcp",
			Source: &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1), Port: localPort},
			Addr:   &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 25575},
			Err:    &os.SyscallError{Syscall: "read", Err: syscall.ECONNRESET},
		})
	}
	refused := fmt.Errorf("rcon: dial 127.0.0.1:25575: %w", &net.OpError{
		Op: "dial", Net: "tcp",
		Addr: &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 25575},
		Err:  &os.SyscallError{Syscall: "connect", Err: syscall.ECONNREFUSED},
	})
	results := []error{reset(40001), reset(40002), reset(40003), refused, refused}
	var dials int
	logged := &syncBuffer{}
	inst := &instance{
		spec:     execution.InstanceSpec{ServerID: "s1"},
		launched: launchedS1(),
		logger:   slog.New(slog.NewTextHandler(logged, nil)),
		openControl: func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
			err := results[dials]
			dials++
			return nil, err
		},
	}

	for range results {
		inst.queryPlayers(context.Background())
	}

	out := logged.String()
	if got := strings.Count(out, "player count: open rcon failed"); got != 2 {
		t.Fatalf("open-failure log lines = %d, want 2 (a reset on three ports, then a refusal); log:\n%s", got, out)
	}
}

// launchedS1 records the default ports as those server s1's launch container was
// created with, for an instance a test builds without Start.
func launchedS1() *launchPorts {
	return &launchPorts{ports: map[string]serverPorts{
		"s1": {game: serverproperties.DefaultGamePort, rcon: serverproperties.DefaultRCONPort},
	}}
}

// defaultRCONPort is the default RCON port as the container port mappings spell it.
var defaultRCONPort = strconv.Itoa(serverproperties.DefaultRCONPort)

// defaultGamePort is the default game port as the container port mappings spell it.
var defaultGamePort = strconv.Itoa(serverproperties.DefaultGamePort)

// A graceful stop whose RCON open fails falls back to a signal, and says so in the
// Worker log with the cause, so a refused server.properties does not
// degrade the stop silently.
func TestTryRCONStopLogsOpenFailure(t *testing.T) {
	logged := &syncBuffer{}
	inst := &instance{
		spec:     execution.InstanceSpec{ServerID: "s1"},
		launched: launchedS1(),
		logger:   slog.New(slog.NewTextHandler(logged, nil)),
		openControl: func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
			return nil, errors.New("rcon: read server.properties: serverproperties: /scratch/s1/server.properties too many levels of symbolic links")
		},
	}

	if inst.tryRCONStop(context.Background()) {
		t.Fatal("tryRCONStop = true, want false when RCON cannot be opened")
	}
	out := logged.String()
	for _, want := range []string{"level=WARN", "graceful stop: open rcon failed", "server_id=s1", "symbolic links"} {
		if !strings.Contains(out, want) {
			t.Fatalf("log = %q, want it to contain %q", out, want)
		}
	}
}

// closeMetricsControl releases the cached connection and latches so a later sample
// does not redial a connection nobody would close.
func TestCloseMetricsControlReleasesAndLatches(t *testing.T) {
	ctrl := &fakeMetricsControl{listReply: "There are 1 of a max of 20 players online: a"}
	var dials int
	inst := &instance{
		spec:     execution.InstanceSpec{ServerID: "s1"},
		launched: launchedS1(),
		openControl: func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
			dials++
			return ctrl, nil
		},
	}

	if got := inst.queryPlayers(context.Background()).count; got != 1 {
		t.Fatalf("player count = %d, want 1", got)
	}
	inst.closeMetricsControl()
	if ctrl.closeCount != 1 {
		t.Fatalf("close count = %d, want 1 (terminal close must release the cached connection)", ctrl.closeCount)
	}
	// A late sample after the terminal close must not redial.
	if got := inst.queryPlayers(context.Background()).count; got != 0 {
		t.Fatalf("post-close sample = %d, want 0", got)
	}
	if dials != 1 {
		t.Fatalf("dials = %d, want 1 (must not redial after the instance terminated)", dials)
	}
}

// supervise closes the cached metrics connection when the container exits, so a
// persistent RCON connection never leaks past the instance.
func TestSuperviseClosesMetricsConnection(t *testing.T) {
	docker := newFakeDocker()
	docker.stats = ContainerStats{CPUMillis: 10, MemoryBytes: 4096}
	ctrl := &fakeMetricsControl{
		listReply: "There are 1 of a max of 20 players online: a",
		closedCh:  make(chan struct{}),
	}
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return ctrl, nil
	}, Options{
		WorkerID:         "w1",
		StopTimeout:      50 * time.Millisecond,
		GameBindIP:       "0.0.0.0",
		ReadinessTimeout: 20 * time.Millisecond,
	})

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	stats, ok := inst.(execution.StatsSource)
	if !ok {
		t.Fatal("container instance should be a StatsSource")
	}
	if _, err := stats.Sample(context.Background()); err != nil {
		t.Fatalf("Sample: %v", err)
	}

	// The container exits; supervise must close the cached metrics connection.
	docker.exit(0, nil)
	go drainClosed(inst.Events())
	select {
	case <-ctrl.closedCh:
	case <-time.After(30 * time.Second):
		t.Fatal("cached metrics connection was not closed on instance exit")
	}
}

// A daemon that stalls on the exited container's removal must not hold the
// instance open: the removal is bounded, the event and log streams close and the
// metrics connection is released anyway, and the failure is logged. The container
// left behind is removed by the next start's wait-for-name-free loop, which then
// creates the server under the same name.
func TestSuperviseFinishesWhenTheExitedContainerRemovalStalls(t *testing.T) {
	docker := newFakeDocker()
	docker.removeStallsLeft = 1
	docker.logsFollowUntilCtxDone = true
	ctrl := &fakeMetricsControl{closedCh: make(chan struct{})}
	logged := &syncBuffer{}
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return ctrl, nil
	}, Options{
		WorkerID:             "w1",
		StopTimeout:          50 * time.Millisecond,
		GameBindIP:           "0.0.0.0",
		ReadinessTimeout:     20 * time.Millisecond,
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     5 * time.Second,
		Logger:               slog.New(slog.NewTextHandler(logged, nil)),
	})
	d.exitRemoveTimeout = 50 * time.Millisecond
	// The log follow here ends only when cancelled, so each crash would otherwise
	// wait out the whole drain bound before it is reported.
	d.exitLogDrainTimeout = 50 * time.Millisecond

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)
	if _, err := inst.(execution.StatsSource).Sample(context.Background()); err != nil {
		t.Fatalf("Sample: %v", err)
	}

	docker.exit(0, nil)
	closed := make(chan struct{})
	go func() {
		drainClosed(inst.Events())
		close(closed)
	}()
	select {
	case <-closed:
	case <-time.After(10 * time.Second):
		t.Fatal("event stream still open while the exited container's removal stalls")
	}
	// supervise releases the metrics connection after it closes the event stream.
	select {
	case <-ctrl.closedCh:
	case <-time.After(10 * time.Second):
		t.Fatal("metrics connection not released while the exited container's removal stalls")
	}
	for range inst.(execution.LogSource).Logs() { //nolint:revive // the log stream must have closed
	}
	if got := logged.String(); !strings.Contains(got, "container-1") || !strings.Contains(got, context.DeadlineExceeded.Error()) {
		t.Fatalf("stalled removal not logged; got %q", got)
	}

	// The next start of the same server meets the container left behind.
	docker.mu.Lock()
	docker.exited = make(chan struct{})
	docker.conflictsLeft = 1
	docker.inspectSteps = []inspectStep{
		{info: ContainerInfo{ID: "container-1", Labels: map[string]string{labelWorkerID: "w1"}}},
		{err: errNotFound},
	}
	docker.mu.Unlock()
	next, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("restart over the leftover container: %v", err)
	}
	drainTo(t, next.Events(), execution.StateRunning)
	docker.mu.Lock()
	removed := append([]string(nil), docker.removed...)
	docker.mu.Unlock()
	if len(removed) != 2 || removed[1] != "container-1" {
		t.Fatalf("removed = %v, want the stalled removal then the leftover's removal", removed)
	}
	docker.exit(0, nil)
	drainClosed(next.Events())
}

// A post-exit removal that lost to a restart's conflict loop is not a failure:
// the container is already gone (DELETE 404) or already being removed (409).
// Anything else, a timeout included, may leave the container behind.
func TestRemovedConcurrently(t *testing.T) {
	for _, tc := range []struct {
		name string
		err  error
		want bool
	}{
		{"gone", statusError{method: "DELETE", path: "/containers/c1", code: 404, message: "No such container: c1"}, true},
		{"removal in progress", fmt.Errorf("%w: daemon said so", errRemovalInProgress), true},
		{"server error", statusError{method: "DELETE", path: "/containers/c1", code: 500, message: "boom"}, false},
		{"timeout", context.DeadlineExceeded, false},
		{"transport", errors.New("dial unix /var/run/docker.sock: connect: no such file"), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := removedConcurrently(tc.err); got != tc.want {
				t.Fatalf("removedConcurrently(%v) = %v, want %v", tc.err, got, tc.want)
			}
		})
	}
}

// parsePlayerList reads the count and, when they are valid, the names from each
// vanilla wording of "list". Names that do not split into exactly
// count valid pieces are not known, and the count stays as the reply gives it.
func TestParsePlayerList(t *testing.T) {
	many := make([]string, 101)
	for i := range many {
		many[i] = fmt.Sprintf("Player%d", i)
	}
	cases := []struct {
		reply string
		count uint32
		names []string // nil: the names are not known
	}{
		// Minecraft 1.16.5 and later: display names, a team's prefix included.
		{"There are 3 of a max of 20 players online: [Admin] Alex, Steve, .Bedrock_Player", 3, []string{"[Admin] Alex", "Steve", ".Bedrock_Player"}},
		// Minecraft 1.13.2 has no second "of".
		{"There are 2 of a max 20 players online: Alex, Steve", 2, []string{"Alex", "Steve"}},
		// Minecraft 1.3.1 to 1.12.2: two messages RCON joins with nothing between.
		{"There are 3/20 players online:Alex, Steve, Notch", 3, []string{"Alex", "Steve", "Notch"}},
		// Minecraft 1.2.5 and earlier: no count, so the names are counted.
		{"Connected players: Alex, Steve", 2, []string{"Alex", "Steve"}},
		// Nobody online: the names are known, and there are none.
		{"There are 0 of a max of 20 players online: ", 0, []string{}},
		{"There are 0/20 players online:", 0, []string{}},
		{"Connected players: ", 0, []string{}},
		// More than 100 names: the first 100, and the full count.
		{"There are 101 of a max of 200 players online: " + strings.Join(many, ", "), 101, many[:100]},
		// A plugin's own text, a name over 128 bytes, a control character, bytes
		// that are not UTF-8: the count alone.
		{"There are 2 of a max of 20 players online:\nAdmins: Alex\nDefault: Steve", 2, nil},
		{"There are 2 of a max of 20 players online: Alex, " + strings.Repeat("a", 129), 2, nil},
		{"There are 2 of a max of 20 players online: Alex, St\x1beve", 2, nil},
		{"There are 2 of a max of 20 players online: Alex, St\xffeve", 2, nil},
		{"There are 12 of a max of 100 players online: ...", 12, nil},
		{"", 0, nil},
		{"unexpected response", 0, nil},
		{"There are many players", 0, nil},
	}
	for _, tc := range cases {
		got, _ := parsePlayerList(tc.reply)
		if got.count != tc.count {
			t.Errorf("parsePlayerList(%q).count = %d, want %d", tc.reply, got.count, tc.count)
		}
		if got.namesKnown != (tc.names != nil) || !slices.Equal(got.names, tc.names) {
			t.Errorf("parsePlayerList(%q) names = %q (known %v), want %q (known %v)",
				tc.reply, got.names, got.namesKnown, tc.names, tc.names != nil)
		}
	}
}

// fakeControl is an in-memory ServerControl.
type fakeControl struct {
	stopCalled bool
	onStop     func()
	// hangUntilCtxDone models a pathological peer that drags the RCON "stop"
	// exchange: Execute blocks until the call's ctx is cancelled (the stop-path
	// phase deadline), then returns its error. tryRCONStop must give up at the
	// phase budget rather than ride the whole escalation deadline.
	hangUntilCtxDone bool
	// listReply is returned by Execute when the command is "list" (player count
	// query). Empty means the default empty reply.
	listReply string
}

func (c *fakeControl) Execute(ctx context.Context, line string) (string, error) {
	if line == "stop" {
		c.stopCalled = true
		if c.onStop != nil {
			c.onStop()
		}
		if c.hangUntilCtxDone {
			<-ctx.Done()
			return "", ctx.Err()
		}
	}
	if line == "list" && c.listReply != "" {
		return c.listReply, nil
	}
	return "", nil
}

func (c *fakeControl) Close() error { return nil }

// fakeMetricsControl is a ServerControl double for the player-count metrics tests.
// listReply is returned for "list", vanillaListReply for "minecraft:list", and
// lines records every command; execErr, when set, fails every Execute so a test can drive the poison-and-redial path. Close records the call
// and, when closedCh is non-nil, signals it once so a lifecycle test can await the
// terminal release without racing. It is used single-goroutine in the direct unit
// tests; the lifecycle test only reads closedCh, never closeCount.
type fakeMetricsControl struct {
	listReply        string
	vanillaListReply string
	lines            []string
	execErr          error
	closeCount       int
	closeOnce        sync.Once
	closedCh         chan struct{}
}

func (c *fakeMetricsControl) Execute(_ context.Context, line string) (string, error) {
	if c.execErr != nil {
		return "", c.execErr
	}
	c.lines = append(c.lines, line)
	switch line {
	case "list":
		return c.listReply, nil
	case "minecraft:list":
		return c.vanillaListReply, nil
	}
	return "", nil
}

func (c *fakeMetricsControl) Close() error {
	c.closeCount++
	if c.closedCh != nil {
		c.closeOnce.Do(func() { close(c.closedCh) })
	}
	return nil
}

func images() *ImageSelector {
	return NewImageSelector(map[int]string{21: "eclipse-temurin:21-jre"})
}

func newTestDriver(docker *fakeDocker, ctrl execution.ServerControl, ctrlErr error) *Driver {
	return New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return ctrl, ctrlErr
	}, Options{
		WorkerID:    "w1",
		StopTimeout: 50 * time.Millisecond,
		GameBindIP:  "0.0.0.0",
		// A short readiness fallback lets tests that do not feed a Done marker reach
		// running promptly via the timeout path.
		ReadinessTimeout: 20 * time.Millisecond,
		// Short conflict-loop timing keeps the wait-for-name-free tests fast.
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     100 * time.Millisecond,
		// A short sweep margin keeps the wedged-daemon Sweep test fast.
		SweepCallMargin: 50 * time.Millisecond,
	})
}

// newReadinessTestDriver builds a driver with an explicit readiness fallback
// timeout so the readiness tests can isolate the marker path (long
// timeout) from the fallback path (short timeout).
func newReadinessTestDriver(docker *fakeDocker, readinessTimeout time.Duration) *Driver {
	return New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{
		WorkerID:             "w1",
		StopTimeout:          50 * time.Millisecond,
		GameBindIP:           "0.0.0.0",
		ReadinessTimeout:     readinessTimeout,
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     100 * time.Millisecond,
	})
}

func spec() execution.InstanceSpec {
	return execution.InstanceSpec{ServerID: "s1", WorkingDir: "/scratch/s1", MinecraftVersion: "1.21", JarRelpath: "server.jar",
		WorkingSetLock: execution.NewWorkingSetLock()}
}

// drainClosed reads ch until it closes, so any goroutine writing to it finishes.
func drainClosed(ch <-chan execution.StatusEvent) {
	for range ch { //nolint:revive // intentionally draining to channel close
	}
}

// drainTo collects status events until it sees want or times out. The budget
// only bounds a state that never comes; under a parallel `make check` the
// install-to-launch path has outlasted two seconds.
func drainTo(t *testing.T, ch <-chan execution.StatusEvent, want execution.ServerState) {
	t.Helper()
	deadline := time.After(30 * time.Second)
	for {
		select {
		case ev, ok := <-ch:
			if !ok {
				t.Fatalf("event channel closed before reaching %v", want)
			}
			if ev.State == want {
				return
			}
		case <-deadline:
			t.Fatalf("timed out waiting for %v", want)
		}
	}
}

// awaitLogLine reads the Logs() stream until a line containing want surfaces. It
// is the deterministic synchronization point the hold-on-starting test relies on:
// once a benign boot line appears on Logs(), the capture goroutine has demuxed the
// boot window, and since markReadyIfDone runs synchronously before a line is
// queued (logpump.go), any readiness marker present would already have fired
// Ready. So the marker has provably NOT been seen yet — no sleep needed.
func awaitLogLine(t *testing.T, ch <-chan execution.LogEvent, want string) {
	t.Helper()
	deadline := time.After(30 * time.Second)
	for {
		select {
		case ev, ok := <-ch:
			if !ok {
				t.Fatalf("log channel closed before reaching %q", want)
			}
			if strings.Contains(ev.Line, want) {
				return
			}
		case <-deadline:
			t.Fatalf("timed out waiting for log line %q", want)
		}
	}
}

// observedRunning reports whether any StateRunning event is currently buffered on
// ch. It drains non-blocking: every emit up to the caller's synchronization point
// has already completed, so a running event — if one was wrongly emitted before
// readiness — is sitting in the buffer to be observed here.
func observedRunning(ch <-chan execution.StatusEvent) bool {
	for {
		select {
		case ev := <-ch:
			if ev.State == execution.StateRunning {
				return true
			}
		default:
			return false
		}
	}
}

func TestStartReachesRunning(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)
	if inst.Status() != execution.StateRunning {
		t.Fatalf("Status = %v, want running", inst.Status())
	}
}

// Running is reported only after the server logs its startup-complete "Done"
// line; until then the instance holds StateStarting so a client gating console
// input on running does not hit the RCON boot window.
//
// This pins the core invariant: running is never observed BEFORE the
// readiness marker. The container log stream is held open (an io.Pipe) without the
// Done line and the readiness timeout is long, so neither the marker path nor the
// fallback can fire. A benign boot line driven through to Logs() is the
// deterministic synchronization point (see awaitLogLine): once it surfaces, the
// instance must still be starting with no running event emitted; only after the
// Done frame is written does running arrive. An immediate StateRunning emit in
// beginLaunchTail would fail the negative assertions below.
func TestStartHoldsStartingUntilReadyMarker(t *testing.T) {
	pr, pw := io.Pipe()
	docker := newFakeDocker()
	docker.logBody = pr
	// A readiness timeout beyond every wait in this test means only the Done
	// marker can drive running here, however long drainTo is allowed to wait; the
	// fallback path is covered by TestStartReachesRunningViaFallbackTimeout.
	d := newReadinessTestDriver(docker, time.Hour)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	src, ok := inst.(execution.LogSource)
	if !ok {
		t.Fatal("container instance should be a LogSource")
	}

	// Drive a benign boot frame (NOT the marker) and wait for it on Logs(). Its
	// arrival proves the capture goroutine demuxed the boot window without seeing the
	// marker, so awaitReady cannot have transitioned to running.
	if _, err := pw.Write(frame(dockerStreamStdout,
		"[12:00:00] [Server thread/INFO]: Starting minecraft server\n")); err != nil {
		t.Fatalf("write boot frame: %v", err)
	}
	awaitLogLine(t, src.Logs(), "Starting minecraft server")

	// The negative assertions: the instance is still starting and no running event
	// was emitted before the readiness marker.
	if got := inst.Status(); got != execution.StateStarting {
		t.Fatalf("Status = %v before the readiness marker, want starting", got)
	}
	if observedRunning(inst.Events()) {
		t.Fatal("running was emitted before the readiness marker")
	}

	// Now feed the marker frame; running must arrive.
	if _, err := pw.Write(frame(dockerStreamStdout,
		`[12:00:03] [Server thread/INFO]: Done (3.210s)! For help, type "help"`+"\n")); err != nil {
		t.Fatalf("write done frame: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)
	_ = pw.Close()
}

// With no readiness marker in the logs, the instance still reaches running once
// the fallback timeout elapses, so a server whose log format differs never
// sticks in starting forever.
func TestStartReachesRunningViaFallbackTimeout(t *testing.T) {
	docker := newFakeDocker()
	// No log body, so the Done marker never appears; only the fallback can run it.
	d := newReadinessTestDriver(docker, 30*time.Millisecond)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)
}

// A container that exits while still starting (before any readiness marker)
// surfaces as crashed, not running: a boot crash (e.g. eula=false) must not be
// masked by the readiness wait.
func TestStartExitDuringStartingReportsCrashed(t *testing.T) {
	docker := newFakeDocker()
	// A long readiness timeout: the exit, not the fallback, must drive the state.
	d := newReadinessTestDriver(docker, 10*time.Second)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	// The container exits before any Done line; the instance must go crashed.
	docker.exit(1, nil)
	drainTo(t, inst.Events(), execution.StateCrashed)
	if inst.Status() == execution.StateRunning {
		t.Fatal("instance reported running after a boot crash")
	}
}

// A Wait TRANSPORT error (daemon restart/blip) while the container is still
// running must NOT emit crashed: supervise re-inspects, sees the container alive,
// re-attaches a waiter, and only the eventual real exit drives the terminal.
// A wrongly-emitted crashed here would also latch terminal and
// permanently suppress later running emits, so this also guards that.
func TestWaitTransportErrorContainerRunningContinuesSupervising(t *testing.T) {
	docker := newFakeDocker()
	// Unbuffered gate: each push blocks until supervise reads it, synchronising the
	// re-attach (the second push lands only after the re-inspect re-entered Wait).
	docker.waitGate = make(chan waitResult)
	docker.inspectInfo = ContainerInfo{ID: "container-1", Running: true}
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	// First Wait: a transport error (not a statusError) — a daemon blip, not an exit.
	docker.waitGate <- waitResult{err: errors.New("containerdriver: POST /wait: dial unix: connection refused")}

	// supervise re-inspects (Running=true) and re-attaches a waiter. The second push
	// blocks until that re-attached Wait reads it, which proves supervision continued
	// rather than terminating on the blip. Deliver the real exit now.
	docker.waitGate <- waitResult{code: 1}

	drainTo(t, inst.Events(), execution.StateCrashed)
	if inst.Status() != execution.StateCrashed {
		t.Fatalf("Status = %v, want crashed after the real exit", inst.Status())
	}
}

// A Wait TRANSPORT error while the container is actually GONE (the daemon blip
// coincided with the container's exit) emits crashed: the re-inspect resolves a
// 404 to gone, so the terminal is correct rather than suppressed.
func TestWaitTransportErrorContainerGoneEmitsCrashed(t *testing.T) {
	docker := newFakeDocker()
	docker.waitGate = make(chan waitResult)
	docker.inspectErr = errNotFound
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	docker.waitGate <- waitResult{err: errors.New("containerdriver: POST /wait: EOF")}

	drainTo(t, inst.Events(), execution.StateCrashed)
}

// A Wait TRANSPORT error while a Stop is in flight and the container is GONE
// emits stopped, not crashed: the sticky stop intent still governs the terminal
// once the re-inspect confirms the exit.
func TestWaitTransportErrorWhileStoppingContainerGoneEmitsStopped(t *testing.T) {
	docker := newFakeDocker()
	docker.waitGate = make(chan waitResult)
	docker.inspectErr = errNotFound
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	// Request a stop, then wait until it has reached the daemon (which proves
	// stopRequested is already set under the lock) before delivering the Wait
	// transport error, so the re-inspect's terminal decision reads the stop intent.
	go func() { _ = inst.Stop(context.Background(), false) }()
	deadline := time.After(30 * time.Second)
	for !docker.stopWasCalled() {
		select {
		case <-deadline:
			t.Fatal("stop never reached the daemon")
		default:
			time.Sleep(time.Millisecond)
		}
	}
	docker.waitGate <- waitResult{err: errors.New("containerdriver: POST /wait: connection reset")}

	drainTo(t, inst.Events(), execution.StateStopped)
}

// When the daemon stays unreachable past the re-inspect bound, supervise emits
// NOTHING and keeps supervising (re-attaches a waiter), leaving the manager's
// last authoritative state standing until the next observation. The
// chosen behavior: no speculative terminal on a wedged daemon.
func TestWaitTransportErrorDaemonUnreachableEmitsNothing(t *testing.T) {
	docker := newFakeDocker()
	docker.waitGate = make(chan waitResult)
	// Inspect also fails with a transport error throughout, so the bounded probe
	// never confirms a state and the deadline path is exercised.
	docker.inspectErr = errors.New("containerdriver: GET inspect: connection refused")
	// Shrink the probe bound to keep the deadline path fast.
	prevDeadline, prevInterval := waitTransportProbeDeadline, waitTransportProbeInterval
	waitTransportProbeDeadline, waitTransportProbeInterval = 30*time.Millisecond, time.Millisecond
	t.Cleanup(func() {
		waitTransportProbeDeadline, waitTransportProbeInterval = prevDeadline, prevInterval
	})
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	// Deliver the Wait transport error: supervise probes inspect until the deadline,
	// finds the daemon unreachable, and re-attaches a waiter. The second gate read
	// blocking until consumed proves it re-attached without emitting a terminal.
	docker.waitGate <- waitResult{err: errors.New("containerdriver: POST /wait: connection refused")}
	docker.waitGate <- waitResult{code: 1}

	// The re-attached waiter's real exit now drives crashed; no terminal preceded it
	// (a premature terminal would have latched and changed Status before this point).
	drainTo(t, inst.Events(), execution.StateCrashed)
	if inst.Status() != execution.StateCrashed {
		t.Fatalf("Status = %v, want crashed only after the real exit", inst.Status())
	}
}

// The probe's Inspect call must be bounded by the probe deadline context so a
// wedged-but-connected daemon cannot hang a single Inspect call past the 30s
// probe bound. The fake's inspectBlocksUntilCtxDone models a daemon
// that never returns from Inspect; once the context deadline fires the call must
// unblock and supervise must proceed (re-attach) rather than hanging forever.
func TestProbeInspectBoundedByProbeDeadline(t *testing.T) {
	docker := newFakeDocker()
	docker.waitGate = make(chan waitResult)
	// Inspect blocks until its ctx is done — wedged daemon.
	docker.inspectBlocksUntilCtxDone = true
	// Shrink the probe deadline so the test finishes fast.
	prevDeadline, prevInterval := waitTransportProbeDeadline, waitTransportProbeInterval
	waitTransportProbeDeadline, waitTransportProbeInterval = 30*time.Millisecond, time.Millisecond
	t.Cleanup(func() {
		waitTransportProbeDeadline, waitTransportProbeInterval = prevDeadline, prevInterval
	})
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	// Deliver a transport error. The probe calls Inspect, which blocks; the probe
	// deadline context must cancel the Inspect call before waitTransportProbeDeadline
	// elapses for the test to finish. Without the context deadline on Inspect, the
	// goroutine hangs and the second gate push (re-attached waiter) is never consumed.
	docker.waitGate <- waitResult{err: errors.New("containerdriver: POST /wait: EOF")}

	// The second push blocks until the re-attached waiter reads it, proving that
	// the probe returned (context cancelled) and supervise re-attached rather than
	// blocking forever on the wedged Inspect.
	docker.waitGate <- waitResult{code: 1}

	drainTo(t, inst.Events(), execution.StateCrashed)
}

// After a Wait transport error + re-inspect, supervise throttles re-attach with
// a sleep so there is no tight hot-spin against the daemon socket even if
// multiple transport errors arrive back-to-back. The re-attach must
// still work correctly: a real exit after the throttled re-attach emits crashed.
func TestSuperviseReAttachThrottledAfterTransportError(t *testing.T) {
	docker := newFakeDocker()
	docker.waitGate = make(chan waitResult)
	docker.inspectInfo = ContainerInfo{ID: "container-1", Running: true}
	// Shrink the sleep interval so the test runs fast.
	prevDeadline, prevInterval := waitTransportProbeDeadline, waitTransportProbeInterval
	waitTransportProbeDeadline, waitTransportProbeInterval = 100*time.Millisecond, time.Millisecond
	t.Cleanup(func() {
		waitTransportProbeDeadline, waitTransportProbeInterval = prevDeadline, prevInterval
	})
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	// Transport error → re-inspect finds container running → sleep → re-attach.
	// Second push lands only after the re-attached Wait reads it, so the sequence
	// ran to completion without getting stuck.
	docker.waitGate <- waitResult{err: errors.New("containerdriver: POST /wait: connection reset")}
	docker.waitGate <- waitResult{code: 0}

	drainTo(t, inst.Events(), execution.StateCrashed)
}

// ProbeAlive answers "is this container alive right now?" from a single live
// Inspect, sharing the classification the re-inspect probe uses.
// A container the daemon does not know (404) is definitively not alive; only an
// unreachable daemon makes the answer unavailable, and that is an error return
// rather than a guessed false.
func TestProbeAlive(t *testing.T) {
	daemonUnreachable := errors.New("containerdriver: GET inspect: connection refused")
	tests := []struct {
		name       string
		info       ContainerInfo
		inspectErr error
		wantAlive  bool
		wantErr    error
	}{
		{
			name:      "running container",
			info:      ContainerInfo{ID: "container-1", Running: true},
			wantAlive: true,
		},
		{
			name: "container present but exited",
			info: ContainerInfo{ID: "container-1", Running: false},
		},
		{
			name:       "container gone (404)",
			inspectErr: errNotFound,
		},
		{
			name:       "daemon unreachable",
			inspectErr: daemonUnreachable,
			wantErr:    daemonUnreachable,
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			docker := newFakeDocker()
			docker.inspectInfo = tc.info
			docker.inspectErr = tc.inspectErr
			inst := &instance{docker: docker, containerID: "container-1"}

			alive, err := inst.ProbeAlive(context.Background())
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("err = %v, want %v", err, tc.wantErr)
			}
			if alive != tc.wantAlive {
				t.Fatalf("alive = %v, want %v", alive, tc.wantAlive)
			}
		})
	}
}

// ProbeAlive must never answer from the cached state: a failed Stop resets
// i.state to the pre-stop value, so a cached read cannot say whether the
// container is alive now.
func TestProbeAliveIgnoresCachedState(t *testing.T) {
	docker := newFakeDocker()
	docker.inspectInfo = ContainerInfo{ID: "container-1", Running: true}
	inst := &instance{docker: docker, containerID: "container-1"}
	inst.state.Store(int32(execution.StateStopped))

	alive, err := inst.ProbeAlive(context.Background())
	if err != nil {
		t.Fatalf("ProbeAlive: %v", err)
	}
	if !alive {
		t.Fatal("alive = false, want true: ProbeAlive answered from the cached stopped state")
	}
}

// Start wires the working-dir bind mount, the deterministic name/labels, and the
// resolved base image onto the create spec.
func TestStartCreateSpec(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	if _, err := d.Start(context.Background(), spec()); err != nil {
		t.Fatalf("Start: %v", err)
	}

	got := docker.createSpec
	if got.Name != "mcsd-s1" {
		t.Fatalf("Name = %q, want mcsd-s1", got.Name)
	}
	if got.Image != "eclipse-temurin:21-jre" {
		t.Fatalf("Image = %q, want eclipse-temurin:21-jre", got.Image)
	}
	if len(got.Binds) != 1 || got.Binds[0] != "/scratch/s1:/data" {
		t.Fatalf("Binds = %v, want [/scratch/s1:/data]", got.Binds)
	}
	if got.Labels[labelWorkerID] != "w1" || got.Labels[labelServerID] != "s1" {
		t.Fatalf("Labels = %v, want worker/server labels", got.Labels)
	}
	// The Minecraft version rides on the container so the startup sweep can read
	// it back after a crash took the StartServer command with it.
	if got.Labels[labelMCVersion] != spec().MinecraftVersion {
		t.Fatalf("Labels = %v, want the Minecraft version %q", got.Labels, spec().MinecraftVersion)
	}
}

// The launch container carries the per-server resource allocation. A memory
// ceiling becomes the Docker host-config Memory limit, converted MiB→bytes; unset
// (0) leaves the container unconstrained. The CPU weight is
// proportional to CPUMillis at 1024 shares = 1 core; unset (0) keeps the
// fixed default weight (gameServerCPUShares).
func TestStartLaunchContainerResources(t *testing.T) {
	tests := []struct {
		name          string
		memoryLimitMB uint32
		cpuMillis     uint32
		wantMemory    int64
		wantCPUShares int64
	}{
		{name: "unset allocation", wantMemory: 0, wantCPUShares: gameServerCPUShares},
		{name: "memory ceiling", memoryLimitMB: 2048, wantMemory: int64(2048) * 1024 * 1024, wantCPUShares: gameServerCPUShares},
		// 1500m, not 2000m: 2000m → 2048 would equal the default weight and could
		// not tell the conversion from the fallback.
		{name: "cpu allocation", cpuMillis: 1500, wantMemory: 0, wantCPUShares: 1536},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			docker := newFakeDocker()
			d := newTestDriver(docker, nil, errors.New("no rcon"))

			s := spec()
			s.MemoryLimitMB = tc.memoryLimitMB
			s.CPUMillis = tc.cpuMillis
			if _, err := d.Start(context.Background(), s); err != nil {
				t.Fatalf("Start: %v", err)
			}

			if got := docker.createSpec.MemoryLimitBytes; got != tc.wantMemory {
				t.Errorf("MemoryLimitBytes = %d, want %d", got, tc.wantMemory)
			}
			if got := docker.createSpec.CPUShares; got != tc.wantCPUShares {
				t.Errorf("CPUShares = %d, want %d", got, tc.wantCPUShares)
			}
		})
	}
}

// Start publishes the game port on the configured GameBindIP while RCON stays on
// loopback (a control channel that must not be exposed).
func TestStartGamePortBindIP(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	if _, err := d.Start(context.Background(), spec()); err != nil {
		t.Fatalf("Start: %v", err)
	}

	var game, rcon *PortMapping
	for i := range docker.createSpec.Ports {
		switch docker.createSpec.Ports[i].ContainerPort {
		case defaultGamePort:
			game = &docker.createSpec.Ports[i]
		case defaultRCONPort:
			rcon = &docker.createSpec.Ports[i]
		}
	}
	if game == nil || rcon == nil {
		t.Fatalf("Ports = %v, want game and rcon mappings", docker.createSpec.Ports)
	}
	if game.HostIP != "0.0.0.0" {
		t.Errorf("game HostIP = %q, want configured 0.0.0.0", game.HostIP)
	}
	if rcon.HostIP != "127.0.0.1" {
		t.Errorf("rcon HostIP = %q, want loopback 127.0.0.1", rcon.HostIP)
	}
}

// The driver publishes the port server.properties names, not the Minecraft
// default: the game port is the DB-tracked one the API seeds into the file.
func TestStartPublishesConfiguredGamePort(t *testing.T) {
	dir := t.TempDir()
	writeProperties(t, dir, "motd=hi\nserver-port=26590\n")
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	s := spec()
	s.WorkingDir = dir
	if _, err := d.Start(context.Background(), s); err != nil {
		t.Fatalf("Start: %v", err)
	}

	if !hasPort(docker.createSpec.Ports, "26590") {
		t.Errorf("Ports = %v, want the server.properties game port 26590", docker.createSpec.Ports)
	}
	if hasPort(docker.createSpec.Ports, defaultGamePort) {
		t.Errorf("Ports = %v, want NO fallback to the default game port", docker.createSpec.Ports)
	}
}

// A server.properties that cannot be read must fail the start naming the file
// rather than falling back to the 25565 default, which is the relay's port and
// collides on the host. A directory in the file's place is the
// stand-in for any such I/O failure.
func TestStartFailsOnUnreadableProperties(t *testing.T) {
	dir := t.TempDir()
	if err := os.Mkdir(filepath.Join(dir, "server.properties"), 0o700); err != nil {
		t.Fatalf("mkdir server.properties: %v", err)
	}
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	s := spec()
	s.WorkingDir = dir
	_, err := d.Start(context.Background(), s)
	if err == nil {
		t.Fatalf("Start = nil error, want a failure naming server.properties")
	}
	if !strings.Contains(err.Error(), "server.properties") {
		t.Errorf("Start error = %v, want it to name server.properties", err)
	}
	if docker.createCalls != 0 {
		t.Errorf("createCalls = %d, want 0 (no container created on an unreadable file)", docker.createCalls)
	}
}

// A line longer than bufio.Scanner's token cap does not lose the keys after it:
// the shared parser reads the whole file, so the tracked port is still published.
func TestStartPublishesGamePortAfterAnOverlongLine(t *testing.T) {
	dir := t.TempDir()
	writeProperties(t, dir, "motd="+strings.Repeat("x", bufio.MaxScanTokenSize+1)+"\nserver-port=26590\n")
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	s := spec()
	s.WorkingDir = dir
	if _, err := d.Start(context.Background(), s); err != nil {
		t.Fatalf("Start: %v", err)
	}

	if !hasPort(docker.createSpec.Ports, "26590") {
		t.Errorf("Ports = %v, want the server.properties game port 26590 past the overlong line", docker.createSpec.Ports)
	}
}

// The driver publishes the port the Minecraft server will bind, whatever
// Java-recognized spelling the file uses.
func TestStartPublishesColonSpelledGamePort(t *testing.T) {
	dir := t.TempDir()
	writeProperties(t, dir, "motd=hi\nserver-port:26590\n")
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	s := spec()
	s.WorkingDir = dir
	if _, err := d.Start(context.Background(), s); err != nil {
		t.Fatalf("Start: %v", err)
	}

	if !hasPort(docker.createSpec.Ports, "26590") {
		t.Errorf("Ports = %v, want the colon-spelled game port 26590", docker.createSpec.Ports)
	}
	if hasPort(docker.createSpec.Ports, defaultGamePort) {
		t.Errorf("Ports = %v, want NO fallback to the default game port", docker.createSpec.Ports)
	}
}

// server-port is resolved as the Minecraft server and the tunnel resolve it
// (serverproperties.GamePort) and the game mapping is built from the number, so
// no text from the file -- not the password a backslash-continued server-port
// line folds into the value -- reaches the container create. A non-integer value
// publishes the default 25565 the server falls back to; an out-of-range one fails
// the start before any container is created, naming server-port but not the
// value.
func TestStartResolvesServerPortAsANumber(t *testing.T) {
	for _, tc := range []struct {
		name     string
		body     string
		wantPort string // empty: the start is refused
		leak     string
	}{
		{name: "normal", body: "server-port=26590\n", wantPort: "26590"},
		{name: "continued port line", body: "server-port=26590\\\nrcon.password=SECRET\n", wantPort: "25565", leak: "SECRET"},
		{name: "non-numeric", body: "server-port=notaport\n", wantPort: "25565", leak: "notaport"},
		{name: "out of range", body: "server-port=70000\n", leak: "70000"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			writeProperties(t, dir, tc.body)
			docker := newFakeDocker()
			d := newTestDriver(docker, nil, errors.New("no rcon"))

			s := spec()
			s.WorkingDir = dir
			_, err := d.Start(context.Background(), s)

			if tc.wantPort == "" {
				if err == nil {
					t.Fatal("Start = nil error, want an out-of-range server-port refused")
				}
				if !strings.Contains(err.Error(), "server-port") || strings.Contains(err.Error(), tc.leak) {
					t.Errorf("Start error = %q, want it to name server-port and not the value", err)
				}
				if docker.createCalls != 0 {
					t.Errorf("createCalls = %d, want 0", docker.createCalls)
				}
				return
			}
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			var game *PortMapping
			for i := range docker.createSpec.Ports {
				if docker.createSpec.Ports[i].HostIP == "0.0.0.0" {
					game = &docker.createSpec.Ports[i]
				}
			}
			if game == nil || game.ContainerPort != tc.wantPort || game.HostPort != tc.wantPort {
				t.Errorf("Ports = %+v, want the game port %s published", docker.createSpec.Ports, tc.wantPort)
			}
			if tc.leak != "" {
				if got := fmt.Sprintf("%+v", docker.createSpec.Ports); strings.Contains(got, tc.leak) {
					t.Errorf("Ports = %s, must not carry %q", got, tc.leak)
				}
			}
		})
	}
}

// A non-integer rcon.port is published as the default RCON port, the port the
// Minecraft server falls back to and the RCON dial uses; the mapping is built
// from that number, so no text from the file -- not the password a
// backslash-continued port line folds into the value -- reaches the container
// create.
func TestStartPublishesTheDefaultRCONPortForANonIntegerPort(t *testing.T) {
	for _, tc := range []struct {
		name string
		body string
		leak string
	}{
		{name: "continued port line", body: "rcon.password=FIRST_SECRET\nrcon.port=25575\\\nrcon.password=SECOND_SECRET\n", leak: "SECRET"},
		{name: "non-numeric port", body: "rcon.port=notaport\n", leak: "notaport"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			writeProperties(t, dir, tc.body)
			docker := newFakeDocker()
			d := newTestDriver(docker, nil, errors.New("no rcon"))

			s := spec()
			s.WorkingDir = dir
			if _, err := d.Start(context.Background(), s); err != nil {
				t.Fatalf("Start: %v", err)
			}

			if !hasPort(docker.createSpec.Ports, defaultRCONPort) {
				t.Errorf("Ports = %v, want the default RCON port %s published", docker.createSpec.Ports, defaultRCONPort)
			}
			if got := fmt.Sprintf("%+v", docker.createSpec.Ports); strings.Contains(got, tc.leak) {
				t.Errorf("Ports = %s, must not carry %q", got, tc.leak)
			}
		})
	}
}

// An integer rcon.port no server can bind fails the start before any container
// is created, with an error naming rcon.port but not the value.
func TestStartRefusesAnOutOfRangeRCONPortWithoutEchoingIt(t *testing.T) {
	dir := t.TempDir()
	writeProperties(t, dir, "rcon.port=70000\n")
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	s := spec()
	s.WorkingDir = dir
	_, err := d.Start(context.Background(), s)
	if err == nil {
		t.Fatal("Start = nil error, want an out-of-range rcon.port refused")
	}
	if !strings.Contains(err.Error(), "rcon.port") || strings.Contains(err.Error(), "70000") {
		t.Errorf("Start error = %q, want it to name rcon.port and not the value", err)
	}
	if docker.createCalls != 0 {
		t.Errorf("createCalls = %d, want 0", docker.createCalls)
	}
}

func writeProperties(t *testing.T, dir, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, "server.properties"), []byte(content), 0o600); err != nil {
		t.Fatalf("write server.properties: %v", err)
	}
}

// When driver.container.network is unset the driver attaches no network and
// publishes RCON on the host loopback, where RCON is dialed.
func TestStartNoNetworkPublishesRCON(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	if _, err := d.Start(context.Background(), spec()); err != nil {
		t.Fatalf("Start: %v", err)
	}

	if docker.createSpec.Network != "" {
		t.Errorf("Network = %q, want empty when unset", docker.createSpec.Network)
	}
	if !hasPort(docker.createSpec.Ports, defaultRCONPort) {
		t.Errorf("Ports = %v, want an RCON publication when no network", docker.createSpec.Ports)
	}
	if got, err := d.RconAddr("s1"); got != "127.0.0.1:"+fakeAssignedHostPort || err != nil {
		t.Errorf("RconAddr = %q, %v, want the published host port on the loopback when no network", got, err)
	}
	if got := d.GameHost("s1"); got != "" {
		t.Errorf("GameHost = %q, want empty (loopback) when no network", got)
	}
}

// When driver.container.network is set the driver attaches the container to that
// network, DROPS the RCON and Geyser host publications (neither leaves the docker
// network), keeps the game-port publication, and surfaces the RCON and Geyser
// dial host as the container name.
func TestStartWithNetworkDropsRCONPublication(t *testing.T) {
	docker := newFakeDocker()
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{WorkerID: "w1", StopTimeout: 50 * time.Millisecond, GameBindIP: "0.0.0.0", Network: "mcsd-servers"})

	if _, err := d.Start(context.Background(), spec()); err != nil {
		t.Fatalf("Start: %v", err)
	}

	if docker.createSpec.Network != "mcsd-servers" {
		t.Errorf("Network = %q, want mcsd-servers", docker.createSpec.Network)
	}
	if hasPort(docker.createSpec.Ports, defaultRCONPort) {
		t.Errorf("Ports = %v, want NO RCON publication when network is set", docker.createSpec.Ports)
	}
	if hasPort(docker.createSpec.Ports, "19132") {
		t.Errorf("Ports = %v, want NO Geyser publication when network is set", docker.createSpec.Ports)
	}
	if !hasPort(docker.createSpec.Ports, defaultGamePort) {
		t.Errorf("Ports = %v, want the game-port publication kept", docker.createSpec.Ports)
	}
	if got, err := d.RconAddr("s1"); got != "mcsd-s1:"+defaultRCONPort || err != nil {
		t.Errorf("RconAddr = %q, %v, want container name mcsd-s1", got, err)
	}
	if got := d.GameHost("s1"); got != "mcsd-s1" {
		t.Errorf("GameHost = %q, want container name mcsd-s1 (relay tunnel dial, issue #979)", got)
	}
	if got, err := d.GeyserAddr("s1"); got != "mcsd-s1:19132" || err != nil {
		t.Errorf("GeyserAddr = %q, %v, want the container name at Geyser's port", got, err)
	}
}

// A graceful stop with a network configured opens RCON at the container name, not
// the loopback, so the in-band stop reaches the MC container across the network.
func TestGracefulStopUsesContainerRconHost(t *testing.T) {
	docker := newFakeDocker()
	var gotAddr string
	d := New(docker, images(), func(_ context.Context, _ execution.InstanceSpec, rconAddr string) (execution.ServerControl, error) {
		gotAddr = rconAddr
		return &fakeControl{}, nil
	}, Options{WorkerID: "w1", StopTimeout: 50 * time.Millisecond, ReadinessTimeout: 20 * time.Millisecond, Network: "mcsd"})

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)
	go drainClosed(inst.Events())

	if err := inst.Stop(context.Background(), true); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	if gotAddr != "mcsd-s1:"+defaultRCONPort {
		t.Errorf("graceful-stop rcon address = %q, want mcsd-s1:%s", gotAddr, defaultRCONPort)
	}
}

// hasPort reports whether ports publishes the given container port.
func hasPort(ports []PortMapping, containerPort string) bool {
	for _, p := range ports {
		if p.ContainerPort == containerPort {
			return true
		}
	}
	return false
}

func TestCrashEmitsCrashed(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	// Container exits unexpectedly → crashed.
	docker.exit(1, nil)
	drainTo(t, inst.Events(), execution.StateCrashed)
}

// The instance's Terminal is the crashed event its stream carries.
func TestCrashIsTheInstancesTerminal(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)
	if ev, ok := inst.Terminal(); ok {
		t.Fatalf("Terminal of a running instance = %+v, want none", ev)
	}
	docker.exit(1, nil)

	want := drainToEvent(t, inst.Events(), execution.StateCrashed)
	if got, ok := inst.Terminal(); !ok || got != want {
		t.Fatalf("Terminal = %+v, %v, want the emitted %+v", got, ok, want)
	}
}

// The crashed terminal event is emitted exactly once.
func TestCrashEmitsCrashedOnce(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)
	docker.exit(1, nil)

	crashed := 0
	for ev := range inst.Events() {
		if ev.State == execution.StateCrashed {
			crashed++
		}
	}
	if crashed != 1 {
		t.Fatalf("crashed events = %d, want 1", crashed)
	}
}

// crashLogMessage is the message of the WARN a crash logs.
const crashLogMessage = `msg="server crashed"`

// A crash logs one WARN with the server id, the crash reason and the detail the
// crashed event carries.
func TestCrashLogsOneWarnWithReasonAndDetail(t *testing.T) {
	docker := newFakeDocker()
	docker.inspectInfo = ContainerInfo{ID: "container-1", OOMKilled: true, ExitCode: 137}
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	var logged syncBuffer
	d.logger = slog.New(slog.NewTextHandler(&logged, nil))
	s := spec()
	s.MemoryLimitMB = 1024

	inst, err := d.Start(context.Background(), s)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	docker.exit(137, nil)
	ev := drainToEvent(t, inst.Events(), execution.StateCrashed)
	drainClosed(inst.Events())

	var lines []string
	for line := range strings.SplitSeq(logged.String(), "\n") {
		if strings.Contains(line, crashLogMessage) {
			lines = append(lines, line)
		}
	}
	if len(lines) != 1 {
		t.Fatalf("crash log lines = %q, want exactly one", lines)
	}
	for _, want := range []string{"level=WARN", "server_id=s1", "reason=out_of_memory", "detail=" + strconv.Quote(ev.Detail)} {
		if !strings.Contains(lines[0], want) {
			t.Fatalf("crash log line = %q, want it to carry %s", lines[0], want)
		}
	}
}

// A graceful stop prefers RCON "stop"; when it succeeds the container exits and
// the instance reaches stopped without a SIGTERM or kill.
func TestGracefulStopViaRCON(t *testing.T) {
	docker := newFakeDocker()
	ctrl := &fakeControl{onStop: func() { docker.exit(0, nil) }}
	d := newTestDriver(docker, ctrl, nil)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), true); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if !ctrl.stopCalled {
		t.Fatal("expected RCON stop to be called")
	}
	if docker.stopWasCalled() {
		t.Fatal("docker stop should not be called when RCON stop succeeds")
	}
}

// When the preFallback flush returns true, the driver skips RCON stop and the
// SIGTERM entirely and issues a direct SIGKILL. The container must reach stopped, and
// the log must say "flush succeeded" (not "timed out").
func TestGracefulStopFlushTrueSkipsRCONAndDockerStop(t *testing.T) {
	var buf syncBuffer
	docker := newFakeDocker()
	ctrl := &fakeControl{onStop: func() { docker.exit(0, nil) }}
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return ctrl, nil
	}, Options{
		WorkerID:         "w1",
		StopTimeout:      50 * time.Millisecond,
		GameBindIP:       "0.0.0.0",
		ReadinessTimeout: 20 * time.Millisecond,
		Logger:           slog.New(slog.NewTextHandler(&buf, nil)),
	})

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	flush := func(context.Context) bool { return true }
	if err := inst.Stop(context.Background(), true, flush); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if ctrl.stopCalled {
		t.Fatal("RCON stop must be skipped when flush returns true")
	}
	if docker.stopWasCalled() {
		t.Fatal("docker stop must be skipped when flush returns true")
	}
	if !docker.killWasCalled() {
		t.Fatal("expected docker kill (direct SIGKILL) after flush success")
	}
	logged := buf.String()
	if !strings.Contains(logged, "flush succeeded; terminating container") {
		t.Fatalf("expected 'flush succeeded' info log; got %q", logged)
	}
	if strings.Contains(logged, "graceful stop escalating") {
		t.Fatalf("flush-success path must not log 'graceful stop escalating'; got %q", logged)
	}
}

// When the preFallback flush returns false, the driver falls back to the normal
// graceful shutdown: RCON stop, then SIGTERM, then kill — same as if no
// preFallback was supplied.
func TestGracefulStopFlushFalseFallsBackToRCON(t *testing.T) {
	docker := newFakeDocker()
	ctrl := &fakeControl{onStop: func() { docker.exit(0, nil) }}
	d := newTestDriver(docker, ctrl, nil)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	flush := func(context.Context) bool { return false }
	if err := inst.Stop(context.Background(), true, flush); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if !ctrl.stopCalled {
		t.Fatal("RCON stop must be called when flush returns false")
	}
	if docker.stopWasCalled() {
		t.Fatal("docker stop should not be called when RCON stop succeeds")
	}
}

// The stop escalation's deadline starts AFTER the pre-stop flush, so a flush that
// burns its entire budget does not shorten the escalation. The flush here hangs
// until the driver cancels it at its own flush budget — the worst case, a wedged
// RCON — and the assertion measures the budget the SIGTERM call actually arrived
// with: it must still be the full stop deadline, not the deadline minus the
// flush. This reddens if stopCtx is created before the flush.
func TestStopDeadlineStartsAfterFlush(t *testing.T) {
	const (
		stopTimeout  = 50 * time.Millisecond
		flushTimeout = time.Second
		// Slack for scheduling noise on a contended host. It is well under
		// flushTimeout, so charging the flush to the stop budget still fails.
		slack = 500 * time.Millisecond
	)
	docker := newFakeDocker()
	// No RCON: tryRCONStop fails immediately, so the only wall clock between the
	// stop deadline starting and the SIGTERM call is the flush.
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{
		WorkerID:         "w1",
		StopTimeout:      stopTimeout,
		FlushTimeout:     flushTimeout,
		GameBindIP:       "0.0.0.0",
		ReadinessTimeout: 20 * time.Millisecond,
	})

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	flushStart := time.Now()
	flush := func(ctx context.Context) bool {
		<-ctx.Done()
		return false
	}
	if err := inst.Stop(context.Background(), true, flush); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	flushSpent := time.Since(flushStart)
	drainTo(t, inst.Events(), execution.StateStopped)

	budget, ok := docker.stopBudget()
	if !ok {
		t.Fatal("docker stop was never called with a deadline")
	}
	full := defaultStopCap + stopDeadlineGrace
	if budget < full-slack {
		t.Fatalf("docker stop arrived with %v of its %v budget after a %v flush; "+
			"the flush was charged to the stop deadline", budget, full, flushTimeout)
	}
	t.Logf("flush spent %v; docker stop arrived with %v of the %v stop budget",
		flushSpent, budget, full)
}

// A container that exits mid-graceful-stop releases the Stop wait via
// close(exited) rather than timing out. The stop is already in flight, so
// supervise records the terminal state as stopped, and the driver never escalates
// to SIGTERM/kill.
func TestStopWaitSatisfiedByCrash(t *testing.T) {
	docker := newFakeDocker()
	// RCON "stop" does not exit the container immediately; it exits shortly after,
	// and the stop's wait ends when supervise closes exited.
	ctrl := &fakeControl{onStop: func() {
		go func() {
			time.Sleep(5 * time.Millisecond)
			docker.exit(0, nil)
		}()
	}}
	d := newTestDriver(docker, ctrl, nil)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	start := time.Now()
	if err := inst.Stop(context.Background(), true); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	if elapsed := time.Since(start); elapsed >= 50*time.Millisecond {
		t.Fatalf("Stop timed out instead of completing on exit: took %v", elapsed)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if docker.stopWasCalled() || docker.killWasCalled() {
		t.Fatal("Stop should not escalate to docker stop/kill when the container exits during the wait")
	}
}

// Once a stop has begun, escalation is decoupled from the caller's context:
// a cancelled ctx — e.g. the gRPC session stream dropping mid-stop
// — must NOT fail the docker calls/waits immediately and record a still-healthy,
// still-stopping container as a failed-stop orphan. The RCON "stop" is accepted
// and the container exits within its grace, so Stop completes cleanly without
// SIGTERM/kill even though ctx was cancelled before Stop ran.
func TestStopDetachesEscalationFromContextCancellation(t *testing.T) {
	docker := newFakeDocker()
	// RCON "stop" is accepted; the container exits shortly after, well inside the
	// stop timeout. This models a graceful stop in flight.
	ctrl := &fakeControl{onStop: func() {
		go func() {
			time.Sleep(5 * time.Millisecond)
			docker.exit(0, nil)
		}()
	}}
	d := newTestDriver(docker, ctrl, nil)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	// ctx is already cancelled, modelling the dropped stream. The escalation runs
	// on a detached context, so the container keeps its full grace and exits on
	// its own.
	if err := inst.Stop(ctx, true); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if docker.stopWasCalled() || docker.killWasCalled() {
		t.Fatal("Stop escalated to docker stop/kill despite the RCON stop succeeding within grace")
	}
}

// When RCON is unavailable, a graceful stop falls back to SIGTERM.
func TestGracefulStopFallsBackToDockerStop(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("rcon dial failed"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), true); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if !docker.stopWasCalled() {
		t.Fatal("expected docker stop fallback")
	}
	if docker.killWasCalled() {
		t.Fatal("docker kill should not be needed when docker stop exits the container")
	}
}

// A pathological RCON peer that drags the "stop" exchange must not consume the
// whole escalation budget: tryRCONStop runs under its own phase deadline, so it
// gives up promptly and the SIGTERM/kill steps keep their full grace. Here the
// peer hangs the "stop" until its phase ctx fires; the SIGTERM then exits the
// container, so Stop completes without escalating to docker kill.
func TestStopRCONPhaseBudgetPreservesEscalationGrace(t *testing.T) {
	prev := rconPhaseCap
	rconPhaseCap = 20 * time.Millisecond
	t.Cleanup(func() { rconPhaseCap = prev })

	docker := newFakeDocker()
	ctrl := &fakeControl{hangUntilCtxDone: true}
	d := newTestDriver(docker, ctrl, nil)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), true); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if !ctrl.stopCalled {
		t.Fatal("expected RCON stop to be attempted")
	}
	if !docker.stopWasCalled() {
		t.Fatal("expected docker stop after the hung RCON phase gave up")
	}
	if docker.killWasCalled() {
		t.Fatal("Stop escalated to docker kill: the stop grace was collapsed by the hung RCON")
	}
}

// When the container ignores SIGTERM past the timeout, the driver escalates
// to docker kill and logs the escalation at WARN with the server id:
// a stop timeout can leave the world's regions unpadded for the stop-leg snapshot,
// so the escalation must be diagnosable.
func TestGracefulStopEscalatesToKill(t *testing.T) {
	var buf syncBuffer
	docker := newFakeDocker()
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("rcon dial failed")
	}, Options{
		WorkerID:         "w1",
		StopTimeout:      50 * time.Millisecond,
		GameBindIP:       "0.0.0.0",
		ReadinessTimeout: 20 * time.Millisecond,
		Logger:           slog.New(slog.NewTextHandler(&buf, nil)),
	})
	// SIGTERM does not exit the container; only kill does.
	docker.stopNoExit = true

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), true); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if !docker.killWasCalled() {
		t.Fatal("expected docker kill escalation")
	}
	logged := buf.String()
	if !strings.Contains(logged, "graceful stop escalating") || !strings.Contains(logged, "to=kill") ||
		!strings.Contains(logged, spec().ServerID) {
		t.Fatalf("expected a WARN escalation log naming the server id; got %q", logged)
	}
	if strings.Contains(logged, crashLogMessage) {
		t.Fatalf("a requested stop that ends in a kill must not log a crash; got %q", logged)
	}
}

// A forced stop (graceful=false) that escalates to a kill logs the FORCED-stop
// WARN, not the graceful one: a forced stop skips the clean shutdown by design, so
// "graceful stop escalating" would misdescribe it.
func TestForcedStopEscalatesToKillWithForcedMessage(t *testing.T) {
	var buf syncBuffer
	docker := newFakeDocker()
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("rcon dial failed")
	}, Options{
		WorkerID:         "w1",
		StopTimeout:      50 * time.Millisecond,
		GameBindIP:       "0.0.0.0",
		ReadinessTimeout: 20 * time.Millisecond,
		Logger:           slog.New(slog.NewTextHandler(&buf, nil)),
	})
	// SIGTERM does not exit the container; only kill does.
	docker.stopNoExit = true

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), false); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if !docker.killWasCalled() {
		t.Fatal("expected docker kill escalation")
	}
	logged := buf.String()
	if !strings.Contains(logged, "forced stop; killing container directly") ||
		!strings.Contains(logged, spec().ServerID) {
		t.Fatalf("expected a forced-stop WARN naming the server id; got %q", logged)
	}
	if strings.Contains(logged, "graceful stop escalating") {
		t.Fatalf("forced stop must not log the graceful-timeout message; got %q", logged)
	}
}

// syncBuffer is a concurrency-safe bytes.Buffer for capturing slog output (the
// stop escalation may log from a detached goroutine).
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// When docker kill fails to terminate the container, the post-Kill waitExitDone
// times out. Stop must report this as a failure so the manager reports the command
// failed, the API keeps the assignment, and the reconciler retries;
// reporting success here would let the API unassign while the container lingers.
func TestGracefulStopFailsWhenContainerSurvivesKill(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("rcon dial failed"))
	// Neither SIGTERM nor docker kill exits the container.
	docker.stopNoExit = true
	docker.killNoExit = true

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), true); err == nil {
		t.Fatal("expected Stop to fail when the container survives docker kill")
	}
	if !docker.killWasCalled() {
		t.Fatal("expected docker kill escalation")
	}
}

// A stop escalation that hits the survived-docker-kill failure path while the
// instance is still starting must not relabel the still-booting container as
// running. Stop is reachable from starting because readiness gating holds
// starting through the MC boot; the survived-kill reset restores the
// pre-stop state, so a starting instance stays starting rather than misreporting
// running to the control plane.
func TestSurvivedKillFromStartingDoesNotReportRunning(t *testing.T) {
	pr, pw := io.Pipe()
	defer func() { _ = pw.Close() }()
	docker := newFakeDocker()
	docker.logBody = pr
	// Neither SIGTERM nor docker kill exits the container.
	docker.stopNoExit = true
	docker.killNoExit = true
	// A readiness timeout beyond every wait in this test, with no Done marker,
	// holds the instance in starting.
	d := newReadinessTestDriver(docker, time.Hour)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	src, ok := inst.(execution.LogSource)
	if !ok {
		t.Fatal("container instance should be a LogSource")
	}

	// Synchronize on a benign boot frame to prove the boot window was demuxed
	// without the readiness marker, so the instance is provably still starting.
	if _, err := pw.Write(frame(dockerStreamStdout,
		"[12:00:00] [Server thread/INFO]: Starting minecraft server\n")); err != nil {
		t.Fatalf("write boot frame: %v", err)
	}
	awaitLogLine(t, src.Logs(), "Starting minecraft server")
	if got := inst.Status(); got != execution.StateStarting {
		t.Fatalf("Status = %v before Stop, want starting", got)
	}

	if err := inst.Stop(context.Background(), true); err == nil {
		t.Fatal("expected Stop to fail when the container survives docker kill")
	}
	if got := inst.Status(); got != execution.StateStarting {
		t.Fatalf("Status = %v after survived-kill Stop, want starting (not running)", got)
	}
}

// The container can exit during the post-kill confirm wait, in the window between
// waitExitDone timing out and the survived-kill restore re-acquiring the lock:
// supervise sets the terminal state, and the restore must not stomp it back to
// the pre-stop state. The beforeSurvivedReset hook drives the exit
// and supervise into that exact window, then the restore runs.
func TestSurvivedKillRestoreDoesNotStompTerminalState(t *testing.T) {
	docker := newFakeDocker()
	docker.stopNoExit = true // SIGTERM falls through to docker kill
	docker.killNoExit = true // the first confirm wait times out: the kill "survived"
	d := newTestDriver(docker, nil, errors.New("rcon dial failed"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	in := inst.(*instance)
	in.beforeSurvivedReset = func() {
		// The container exits in the window; wait for supervise to record the terminal
		// state before the restore re-acquires the lock.
		docker.exit(137, nil)
		drainTo(t, inst.Events(), execution.StateStopped)
	}

	// The container did exit (during the window), so Stop succeeds rather than
	// reporting a survived-kill failure.
	if err := inst.Stop(context.Background(), true); err != nil {
		t.Fatalf("Stop = %v, want nil once the container exits in the wait window", err)
	}
	if got := inst.Status(); got != execution.StateStopped {
		t.Fatalf("Status = %v after the exit-in-window Stop, want stopped (not stomped back)", got)
	}
}

// A container that survives the kill for the whole timeout and then dies after the
// survived-kill restore reset the stopping latch must still be recorded stopped,
// not a spurious crash: a stop was requested. The reset clears
// stopping (so a retry can run), but the sticky stop intent makes supervise
// report the operator-requested stop correctly.
func TestSurvivedKillThenLateExitRecordsStopped(t *testing.T) {
	docker := newFakeDocker()
	docker.stopNoExit = true // SIGTERM falls through to docker kill
	docker.killNoExit = true // the kill survives for the whole confirm wait
	d := newTestDriver(docker, nil, errors.New("rcon dial failed"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	// The kill survives the whole timeout, so Stop fails with the survived-kill
	// error and the latch is reset.
	if err := inst.Stop(context.Background(), true); err == nil {
		t.Fatal("expected Stop to fail when the container survives docker kill")
	}

	// The orphan dies later; supervise must record it stopped, not crashed, because
	// a stop was requested.
	docker.exit(137, nil)
	drainTo(t, inst.Events(), execution.StateStopped)
	if got := inst.Status(); got != execution.StateStopped {
		t.Fatalf("Status = %v after the late exit, want stopped (not a spurious crash)", got)
	}
}

// After a Stop that fails because the container survives docker kill, a retry
// Stop must re-run the kill-and-confirm sequence rather than short-circuit on the
// stopping latch. When the container then dies on the retry kill, the retry
// returns success. Without the latch reset the retry would return a
// false nil.
func TestStopReattemptableAfterSurvivedKill(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("rcon dial failed"))
	// SIGTERM never exits the container, so each Stop falls through to docker
	// kill; the first kill survives and the next kill exits it.
	docker.stopNoExit = true
	docker.killSurvive = 1

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), true); err == nil {
		t.Fatal("expected first Stop to fail when the container survives docker kill")
	}

	if err := inst.Stop(context.Background(), true); err != nil {
		t.Fatalf("retry Stop = %v, want success once the container dies on the retry kill", err)
	}
	if docker.killCount() != 2 {
		t.Fatalf("docker kill called %d times, want 2 (initial + retry re-issues the kill)", docker.killCount())
	}
	drainTo(t, inst.Events(), execution.StateStopped)
}

// A retry Stop while the container is STILL surviving the kill must fail again,
// never return a false nil: the orphan is still alive and the API must keep the
// assignment.
func TestRetryStopStillSurvivingFailsAgain(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("rcon dial failed"))
	docker.stopNoExit = true
	docker.killNoExit = true // every kill survives

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), true); err == nil {
		t.Fatal("expected first Stop to fail")
	}
	if err := inst.Stop(context.Background(), true); err == nil {
		t.Fatal("retry Stop returned nil while the container still survives; want a failure")
	}
	if docker.killCount() != 2 {
		t.Fatalf("docker kill called %d times, want 2 (the retry must re-issue the kill, not short-circuit)", docker.killCount())
	}
}

// When the docker kill call itself errors (hung/erroring daemon), Stop must fail
// without leaving the stopping latch set: a retried Stop has to re-run the full
// kill sequence rather than short-circuit on the entry guard and return a false
// nil success, which would let the API remove the orphan and GC its scratch while
// the container may still be alive. Here the retry kill succeeds.
func TestStopReattemptableAfterKillError(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("rcon dial failed"))
	// SIGTERM never exits the container, so each Stop falls through to docker
	// kill; the first kill errors and the retry kill exits the container.
	docker.stopNoExit = true
	docker.killErrs = []error{errors.New("daemon hung"), nil}

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), true); err == nil {
		t.Fatal("expected first Stop to fail when docker kill errors")
	}

	if err := inst.Stop(context.Background(), true); err != nil {
		t.Fatalf("retry Stop = %v, want success once the retry kill succeeds", err)
	}
	if docker.killCount() != 2 {
		t.Fatalf("docker kill called %d times, want 2 (initial errors + retry re-issues the kill)", docker.killCount())
	}
	drainTo(t, inst.Events(), execution.StateStopped)
}

// A forced stop skips RCON and goes straight to SIGTERM.
func TestForcedStopSkipsRCON(t *testing.T) {
	docker := newFakeDocker()
	ctrl := &fakeControl{onStop: func() { docker.exit(0, nil) }}
	d := newTestDriver(docker, ctrl, nil)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), false); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if ctrl.stopCalled {
		t.Fatal("forced stop must not use RCON")
	}
	if !docker.stopWasCalled() {
		t.Fatal("forced stop should call docker stop")
	}
}

// Stopping a crashed instance is a prompt no-op success.
func TestStopOnCrashedIsPromptNoOp(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	docker.exit(1, nil)
	drainTo(t, inst.Events(), execution.StateCrashed)

	done := make(chan error, 1)
	start := time.Now()
	go func() { done <- inst.Stop(context.Background(), true) }()
	select {
	case stopErr := <-done:
		if stopErr != nil {
			t.Fatalf("Stop on crashed instance: %v", stopErr)
		}
	case <-time.After(time.Second):
		t.Fatal("Stop on crashed instance did not return promptly")
	}
	if elapsed := time.Since(start); elapsed >= 100*time.Millisecond {
		t.Fatalf("Stop spun the timeout: took %v", elapsed)
	}
	if docker.stopWasCalled() || docker.killWasCalled() {
		t.Fatal("Stop should not act on an already-dead container")
	}
}

func TestStartImageSelectFailure(t *testing.T) {
	docker := newFakeDocker()
	// No image configured for the version's Java major.
	d := New(docker, NewImageSelector(map[int]string{8: "old"}), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{WorkerID: "w1", StopTimeout: 50 * time.Millisecond})

	if _, err := d.Start(context.Background(), spec()); err == nil {
		t.Fatal("expected Start to fail when no image is configured")
	}
}

func TestStartCreateFailure(t *testing.T) {
	docker := newFakeDocker()
	docker.createErr = errors.New("daemon unreachable")
	d := newTestDriver(docker, nil, nil)

	if _, err := d.Start(context.Background(), spec()); err == nil {
		t.Fatal("expected Start to fail when create fails")
	}
}

// A docker start error whose daemon message reports a host-port collision is
// classified as a port conflict so the instance manager can emit the sanitized
// port_conflict code.
func TestStartPortConflictClassified(t *testing.T) {
	docker := newFakeDocker()
	docker.startErr = errors.New(
		"containerdriver: POST /containers/c/start: status 500: " +
			"driver failed programming external connectivity on endpoint mcsd-s1: " +
			"Bind for 0.0.0.0:25565 failed: port is already allocated")
	d := newTestDriver(docker, nil, nil)

	_, err := d.Start(context.Background(), spec())
	if !errors.Is(err, execution.ErrPortConflict) {
		t.Fatalf("Start error = %v, want wrapped ErrPortConflict", err)
	}
}

// A docker create error whose daemon message reports a missing image is
// classified as image-missing so the instance manager can emit the sanitized
// image_missing code.
func TestStartImageMissingClassified(t *testing.T) {
	docker := newFakeDocker()
	docker.createErr = errors.New(
		"containerdriver: POST /containers/create: status 404: " +
			"No such image: eclipse-temurin:21-jre")
	d := newTestDriver(docker, nil, nil)

	_, err := d.Start(context.Background(), spec())
	if !errors.Is(err, execution.ErrImageMissing) {
		t.Fatalf("Start error = %v, want wrapped ErrImageMissing", err)
	}
}

// A pull-access-denied create error (a private/typo image the daemon cannot
// pull) is also classified as image-missing.
func TestStartPullAccessDeniedClassifiedImageMissing(t *testing.T) {
	docker := newFakeDocker()
	docker.createErr = errors.New(
		"containerdriver: POST /containers/create: status 404: " +
			"pull access denied for eclipse-temurin, repository does not exist " +
			"or may require 'docker login'")
	d := newTestDriver(docker, nil, nil)

	_, err := d.Start(context.Background(), spec())
	if !errors.Is(err, execution.ErrImageMissing) {
		t.Fatalf("Start error = %v, want wrapped ErrImageMissing", err)
	}
}

// On a fresh host the base image is absent, so the first create fails
// image-missing; the driver pulls the configured image and retries the create
// once, and the start then succeeds. The pull targets the exact
// image the create asked for.
func TestStartImageMissingPullsAndRetries(t *testing.T) {
	docker := newFakeDocker()
	// The first create misses the image; the pull makes the retry succeed.
	docker.createImageMissesLeft = 1
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	docker.mu.Lock()
	pulls := append([]string(nil), docker.imagePulls...)
	creates := docker.createCalls
	docker.mu.Unlock()
	if len(pulls) != 1 || pulls[0] != "eclipse-temurin:21-jre" {
		t.Fatalf("imagePulls = %v, want one pull of eclipse-temurin:21-jre", pulls)
	}
	if creates != 2 {
		t.Fatalf("createCalls = %d, want 2 (initial miss + retry after pull)", creates)
	}
}

// When the pull itself fails (an offline host, a denied or unknown image) the
// driver keeps the friendly ErrImageMissing classification so the operator sees
// the sanitized image_missing code rather than a raw 404; the pull error rides
// along for diagnostics.
func TestStartImageMissingPullFailsPreservesClassification(t *testing.T) {
	docker := newFakeDocker()
	docker.createImageMissesLeft = 1
	docker.imagePullErr = errors.New("Get \"https://registry-1.docker.io/v2/\": dial tcp: lookup failed")
	d := newTestDriver(docker, nil, nil)

	_, err := d.Start(context.Background(), spec())
	if !errors.Is(err, execution.ErrImageMissing) {
		t.Fatalf("Start error = %v, want wrapped ErrImageMissing after a failed pull", err)
	}
	docker.mu.Lock()
	pulls := len(docker.imagePulls)
	creates := docker.createCalls
	docker.mu.Unlock()
	if pulls != 1 {
		t.Fatalf("imagePulls = %d, want exactly one pull attempt", pulls)
	}
	if creates != 1 {
		t.Fatalf("createCalls = %d, want 1 (no retry after the pull failed)", creates)
	}
}

// A non-image-missing create error (e.g. a daemon-internal failure) must NOT
// trigger a pull: the lazy pull is scoped to the image-missing class only.
func TestStartNonImageMissingCreateErrorDoesNotPull(t *testing.T) {
	docker := newFakeDocker()
	docker.createErr = errors.New("containerdriver: POST /containers/create: status 500: boom")
	d := newTestDriver(docker, nil, nil)

	if _, err := d.Start(context.Background(), spec()); err == nil {
		t.Fatal("expected Start to fail on a non-image-missing create error")
	}
	docker.mu.Lock()
	pulls := len(docker.imagePulls)
	docker.mu.Unlock()
	if pulls != 0 {
		t.Fatalf("imagePulls = %d, want 0 (no pull for a non-image-missing error)", pulls)
	}
}

// An unclassified start failure carries neither sanitized category, so the
// instance manager keeps the generic internal code.
func TestStartUnclassifiedFailureNoCategory(t *testing.T) {
	docker := newFakeDocker()
	docker.startErr = errors.New("containerdriver: POST /containers/c/start: status 500: out of memory")
	d := newTestDriver(docker, nil, nil)

	_, err := d.Start(context.Background(), spec())
	if err == nil {
		t.Fatal("expected Start to fail")
	}
	if errors.Is(err, execution.ErrPortConflict) || errors.Is(err, execution.ErrImageMissing) {
		t.Fatalf("unclassified failure should carry no sanitized category, got %v", err)
	}
}

// A failed start removes the created-but-unstarted container.
func TestStartFailureCleansUpContainer(t *testing.T) {
	docker := newFakeDocker()
	docker.startErr = errors.New("start refused")
	d := newTestDriver(docker, nil, nil)

	if _, err := d.Start(context.Background(), spec()); err == nil {
		t.Fatal("expected Start to fail when start fails")
	}
	if len(docker.removed) != 1 || docker.removed[0] != "container-1" {
		t.Fatalf("removed = %v, want [container-1]", docker.removed)
	}
}

// The start-failure cleanup Remove runs detached from the command context: when
// the session stream drops mid-start, Start fails with context.Canceled and a
// Remove on the same context would fail instantly, leaking a Created container
// that pins the deterministic name mcsd-<id>.
func TestStartFailureCleanupDetachedFromCancelledContext(t *testing.T) {
	docker := newFakeDocker()
	docker.startErr = context.Canceled
	d := newTestDriver(docker, nil, nil)

	// The stream drops while the container is being created: a context that is
	// already gone gets no further than the working-set lock.
	ctx, cancel := context.WithCancel(context.Background())
	docker.onCreate = cancel
	if _, err := d.Start(ctx, spec()); err == nil {
		t.Fatal("expected Start to fail when start fails")
	}
	if len(docker.removed) != 1 || docker.removed[0] != "container-1" {
		t.Fatalf("removed = %v, want [container-1]", docker.removed)
	}
	if docker.removeCtxErrs[0] != nil {
		t.Fatalf("cleanup Remove ran on a dead context (ctx.Err() = %v), want a live detached context", docker.removeCtxErrs[0])
	}
}

// After a clean exit the container is removed.
func TestExitRemovesContainer(t *testing.T) {
	docker := newFakeDocker()
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	docker.exit(1, nil)
	// Drain to channel close so supervise's Remove has run.
	drainClosed(inst.Events())
	docker.mu.Lock()
	removed := append([]string(nil), docker.removed...)
	docker.mu.Unlock()
	if len(removed) != 1 || removed[0] != "container-1" {
		t.Fatalf("removed = %v, want [container-1]", removed)
	}
}

// Sweep removes every container the daemon reports for this Worker.
func TestSweepRemovesWorkerContainers(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{{ID: "a", Name: "/mcsd-s1"}, {ID: "b", Name: "/mcsd-s2"}}
	d := newTestDriver(docker, nil, nil)

	if _, err := d.Sweep(context.Background()); err != nil {
		t.Fatalf("Sweep: %v", err)
	}
	if len(docker.removed) != 2 {
		t.Fatalf("removed = %v, want 2 containers", docker.removed)
	}
}

// A RUNNING orphan is stopped gracefully (docker stop with the grace) before it
// is removed, so the MC server's SIGTERM shutdown hook saves the world instead of
// being SIGKILLed by the force-remove.
func TestSweepGracefullyStopsRunningContainerBeforeRemove(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{{ID: "a", Name: "/mcsd-s1", State: "running"}}
	d := newTestDriver(docker, nil, nil)

	if _, err := d.Sweep(context.Background()); err != nil {
		t.Fatalf("Sweep: %v", err)
	}
	if len(docker.stopped) != 1 || docker.stopped[0] != "a" {
		t.Fatalf("stopped = %v, want [a]", docker.stopped)
	}
	if len(docker.removed) != 1 || docker.removed[0] != "a" {
		t.Fatalf("removed = %v, want [a]", docker.removed)
	}
}

// A non-running orphan (exited/created) is only force-removed: no graceful stop
// is issued.
func TestSweepRemovesExitedContainerWithoutStop(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{{ID: "a", Name: "/mcsd-s1", State: "exited"}}
	d := newTestDriver(docker, nil, nil)

	if _, err := d.Sweep(context.Background()); err != nil {
		t.Fatalf("Sweep: %v", err)
	}
	if len(docker.stopped) != 0 {
		t.Fatalf("stopped = %v, want none (exited container is force-removed)", docker.stopped)
	}
	if len(docker.removed) != 1 || docker.removed[0] != "a" {
		t.Fatalf("removed = %v, want [a]", docker.removed)
	}
}

// A graceful-stop failure on a running orphan must not leak the container: Sweep
// still removes it (force) and surfaces the stop error in the joined result.
func TestSweepStopFailureStillRemovesAndSurfaces(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{{ID: "a", Name: "/mcsd-s1", State: "running"}}
	docker.stopErr = errors.New("stop boom")
	d := newTestDriver(docker, nil, nil)

	_, err := d.Sweep(context.Background())
	if err == nil {
		t.Fatal("expected Sweep to surface the stop failure")
	}
	if !strings.Contains(err.Error(), "stop boom") {
		t.Fatalf("error = %v, want it to contain the stop failure", err)
	}
	if len(docker.removed) != 1 || docker.removed[0] != "a" {
		t.Fatalf("removed = %v, want [a] (the container must not leak)", docker.removed)
	}
}

// Sweep reports the server of every container it removed:
// an exited one a stop handed to the daemon left behind, and a running orphan it
// stopped. The Worker reports those servers stopped once it is registered, so it
// reads each id from the container's server-id label, the server's own id.
func TestSweepReportsTheServersWhoseContainersItRemoved(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{
		{ID: "a", Name: "/mcsd-s1", State: "exited", Labels: map[string]string{labelServerID: "s1"}},
		{ID: "b", Name: "/mcsd-s2", State: "running", Labels: map[string]string{labelServerID: "s2"}},
	}
	d := newTestDriver(docker, nil, nil)

	swept, err := d.Sweep(context.Background())
	if err != nil {
		t.Fatalf("Sweep: %v", err)
	}
	slices.Sort(swept)
	if !slices.Equal(swept, []string{"s1", "s2"}) {
		t.Fatalf("swept = %v, want [s1 s2]", swept)
	}
}

// A sweep that fails is not fatal, so what it reports must still be true: only a
// container it actually removed names a server that is stopped. One whose remove
// failed may still be running, and is left out rather than guessed at.
func TestSweepReportsOnlyTheContainersItRemoved(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{
		{ID: "a", Name: "/mcsd-s1", State: "running", Labels: map[string]string{labelServerID: "s1"}},
		{ID: "b", Name: "/mcsd-s2", State: "running", Labels: map[string]string{labelServerID: "s2"}},
	}
	docker.removeErrFor = map[string]error{"b": errors.New("remove boom")}
	d := newTestDriver(docker, nil, nil)

	swept, err := d.Sweep(context.Background())
	if err == nil {
		t.Fatal("expected Sweep to surface the remove failure")
	}
	if !slices.Equal(swept, []string{"s1"}) {
		t.Fatalf("swept = %v, want [s1] (s2's container was not removed)", swept)
	}
}

// A running orphan whose graceful stop failed is still force-removed, but its sweep
// did not finish cleanly, so its server is not reported.
func TestSweepDoesNotReportAnOrphanWhoseStopFailed(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{{ID: "a", Name: "/mcsd-s1", State: "running", Labels: map[string]string{labelServerID: "s1"}}}
	docker.stopErr = errors.New("stop boom")
	d := newTestDriver(docker, nil, nil)

	swept, err := d.Sweep(context.Background())
	if err == nil {
		t.Fatal("expected Sweep to surface the stop failure")
	}
	if len(swept) != 0 {
		t.Fatalf("swept = %v, want none (s1's stop failed)", swept)
	}
}

// A Forge server mid-install leaves two containers under one server id; the
// server is reported once.
func TestSweepReportsAServerOnceForItsInstallAndLaunchContainers(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{
		{ID: "a", Name: "/mcsd-s1-install", State: "exited", Labels: map[string]string{labelServerID: "s1"}},
		{ID: "b", Name: "/mcsd-s1", State: "exited", Labels: map[string]string{labelServerID: "s1"}},
	}
	d := newTestDriver(docker, nil, nil)

	swept, err := d.Sweep(context.Background())
	if err != nil {
		t.Fatalf("Sweep: %v", err)
	}
	if !slices.Equal(swept, []string{"s1"}) {
		t.Fatalf("swept = %v, want [s1]", swept)
	}
}

// A server is reported only when EVERY container it had was swept cleanly. A Forge
// server can leave its exited installer beside its running launch container, both
// under one server id: removing the installer says nothing about the launch
// container, so a failed stop or remove of that one keeps the server out of the
// report, where it would otherwise be reported stopped while it may still run.
func TestSweepDoesNotReportAServerWithAContainerItFailedToSweep(t *testing.T) {
	for name, fail := range map[string]func(*fakeDocker){
		"launch stop fails":   func(d *fakeDocker) { d.stopErr = errors.New("stop boom") },
		"launch remove fails": func(d *fakeDocker) { d.removeErrFor = map[string]error{"launch": errors.New("remove boom")} },
	} {
		t.Run(name, func(t *testing.T) {
			docker := newFakeDocker()
			docker.listResult = []Container{
				{ID: "install", Name: "/mcsd-s1-install", State: "exited", Labels: map[string]string{labelServerID: "s1"}},
				{ID: "launch", Name: "/mcsd-s1", State: "running", Labels: map[string]string{labelServerID: "s1"}},
			}
			fail(docker)
			d := newTestDriver(docker, nil, nil)

			swept, err := d.Sweep(context.Background())
			if err == nil {
				t.Fatal("expected Sweep to surface the launch container's failure")
			}
			if len(swept) != 0 {
				t.Fatalf("swept = %v, want none (s1's launch container was not swept cleanly)", swept)
			}
		})
	}
}

// Sweep surfaces a list error rather than silently skipping recovery.
func TestSweepListError(t *testing.T) {
	docker := newFakeDocker()
	docker.listErr = errors.New("list failed")
	d := newTestDriver(docker, nil, nil)

	if _, err := d.Sweep(context.Background()); err == nil {
		t.Fatal("expected Sweep to return the list error")
	}
}

// A wedged daemon must not block worker startup: Sweep bounds each daemon call so
// a Stop that never returns is cut off by its per-call deadline and surfaced as a
// stop error, rather than hanging startup forever. The fake's Stop
// blocks until its context is cancelled, so without the bound this test would
// hang; with it, Sweep returns within the deadline and still force-removes the
// orphan.
func TestSweepBoundsWedgedStop(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{{ID: "a", Name: "/mcsd-s1", State: "running"}}
	docker.stopBlocksUntilCancel = true
	d := newTestDriver(docker, nil, nil)

	done := make(chan error, 1)
	go func() {
		_, err := d.Sweep(context.Background())
		done <- err
	}()

	select {
	case err := <-done:
		if err == nil {
			t.Fatal("expected Sweep to surface the bounded stop failure")
		}
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("error = %v, want it to wrap context.DeadlineExceeded", err)
		}
		if len(docker.removed) != 1 || docker.removed[0] != "a" {
			t.Fatalf("removed = %v, want [a] (the orphan must not leak)", docker.removed)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Sweep hung on a wedged daemon; the per-call deadline did not fire")
	}
}

// A running orphan receives a best-effort RCON save-on before the docker stop:
// a worker crash mid-snapshot may have left auto-save disabled.
// The save-on must precede the stop so the MC shutdown hook can auto-save. It
// dials the RCON port the container was created with, which its label records,
// at the host port the daemon published it on, as no network is
// configured.
func TestSweepIssuesSaveOnToRunningOrphanBeforeStop(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{{
		ID: "a", Name: "/mcsd-s1", State: "running", Labels: map[string]string{labelRCONPort: "26591"},
		Ports: []PortMapping{
			{ContainerPort: "26590", HostIP: "0.0.0.0", HostPort: "26590"},
			{ContainerPort: "26591", HostIP: rconBindIP, HostPort: fakeAssignedHostPort},
		},
	}}
	var rconLines []string
	var dialed []string
	ctrl := &fakeRconControl{reply: "ok", lines: &rconLines}
	d := New(docker, images(), func(_ context.Context, _ execution.InstanceSpec, rconAddr string) (execution.ServerControl, error) {
		dialed = append(dialed, rconAddr)
		return ctrl, nil
	}, Options{
		WorkerID:        "w1",
		StopTimeout:     50 * time.Millisecond,
		ScratchDir:      t.TempDir(),
		SweepCallMargin: 50 * time.Millisecond,
	})

	if _, err := d.Sweep(context.Background()); err != nil {
		t.Fatalf("Sweep: %v", err)
	}
	// save-on must have been issued via RCON, at the published host port.
	if len(rconLines) != 1 || rconLines[0] != "save-on" {
		t.Fatalf("rcon lines = %v, want [save-on]", rconLines)
	}
	if want := "127.0.0.1:" + fakeAssignedHostPort; len(dialed) != 1 || dialed[0] != want {
		t.Fatalf("rcon dials = %v, want [%s]", dialed, want)
	}
	// The stop and remove must still proceed.
	if len(docker.stopped) != 1 || docker.stopped[0] != "a" {
		t.Fatalf("stopped = %v, want [a]", docker.stopped)
	}
	if len(docker.removed) != 1 || docker.removed[0] != "a" {
		t.Fatalf("removed = %v, want [a]", docker.removed)
	}
}

// The sweep's save-on dial must carry the swept server's Minecraft version: it
// decides the charset that server's server.properties -- and so its RCON
// password -- is read in. The Worker crash this sweep cleans up
// after took the StartServer command the version came from, so the version is
// recovered from the container's own label. Dialing without it reads a 1.20+
// server's non-ASCII password as latin-1, auth fails, and the sweep stops the
// container with auto-save still off -- the very loss the save-on exists to
// prevent.
func TestSweepSaveOnDialsWithTheContainersMinecraftVersion(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{{
		ID:     "a",
		Name:   "/mcsd-s1",
		State:  "running",
		Labels: map[string]string{labelWorkerID: "w1", labelServerID: "s1", labelMCVersion: "1.20.1", labelRCONPort: defaultRCONPort},
		Ports:  []PortMapping{{ContainerPort: defaultRCONPort, HostIP: rconBindIP, HostPort: fakeAssignedHostPort}},
	}}
	var dialed []execution.InstanceSpec
	var rconLines []string
	d := New(docker, images(), func(_ context.Context, spec execution.InstanceSpec, _ string) (execution.ServerControl, error) {
		dialed = append(dialed, spec)
		return &fakeRconControl{reply: "ok", lines: &rconLines}, nil
	}, Options{
		WorkerID:        "w1",
		StopTimeout:     50 * time.Millisecond,
		ScratchDir:      t.TempDir(),
		SweepCallMargin: 50 * time.Millisecond,
	})

	if _, err := d.Sweep(context.Background()); err != nil {
		t.Fatalf("Sweep: %v", err)
	}

	if len(dialed) != 1 {
		t.Fatalf("rcon dials = %d, want 1", len(dialed))
	}
	if dialed[0].MinecraftVersion != "1.20.1" {
		t.Fatalf("save-on dial Minecraft version = %q, want %q (the container's label)",
			dialed[0].MinecraftVersion, "1.20.1")
	}
}

// A failed save-on must not prevent the stop or removal: the save-on is
// best-effort.
func TestSweepSaveOnFailureStillStopsAndRemoves(t *testing.T) {
	docker := newFakeDocker()
	docker.listResult = []Container{{ID: "a", Name: "/mcsd-s1", State: "running"}}
	d := New(docker, images(), func(_ context.Context, _ execution.InstanceSpec, _ string) (execution.ServerControl, error) {
		return nil, errors.New("rcon: connection refused")
	}, Options{
		WorkerID:        "w1",
		StopTimeout:     50 * time.Millisecond,
		ScratchDir:      t.TempDir(),
		SweepCallMargin: 50 * time.Millisecond,
		Logger:          slog.New(slog.DiscardHandler),
	})

	if _, err := d.Sweep(context.Background()); err != nil {
		t.Fatalf("Sweep: %v", err)
	}
	// The stop and remove must still proceed despite save-on failure.
	if len(docker.stopped) != 1 || docker.stopped[0] != "a" {
		t.Fatalf("stopped = %v, want [a]", docker.stopped)
	}
	if len(docker.removed) != 1 || docker.removed[0] != "a" {
		t.Fatalf("removed = %v, want [a]", docker.removed)
	}
}

// fakeRconControl is a simple ServerControl for Sweep tests that records RCON lines.
type fakeRconControl struct {
	reply string
	lines *[]string
}

func (c *fakeRconControl) Execute(_ context.Context, line string) (string, error) {
	*c.lines = append(*c.lines, line)
	return c.reply, nil
}

func (c *fakeRconControl) Close() error { return nil }

// The wait-for-name-free loop heals every interleaving of the
// create-vs-async-remover race on the deterministic name. The tests below
// drive the loop branches; a foreign label or a running own container
// fails immediately.

// The async exit-watcher remover wins the race: the create 409s, the inspect
// finds the name already gone (404), so the driver retries the create and Start
// reaches running.
func TestStartConflictLoopInspect404ThenCreateSucceeds(t *testing.T) {
	docker := newFakeDocker()
	docker.conflictsLeft = 1
	docker.inspectSteps = []inspectStep{{err: errNotFound}}
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	docker.mu.Lock()
	calls, removed := docker.createCalls, docker.removed
	docker.mu.Unlock()
	if calls != 2 {
		t.Fatalf("createCalls = %d, want 2 (conflict then retry)", calls)
	}
	if len(removed) != 0 {
		t.Fatalf("removed = %v, want none (the container was already gone)", removed)
	}
}

// The inspect finds the exited container, the driver
// issues a remove, but the watcher's removal is already in flight so the DELETE
// 409s ("removal in progress"). That counts as progress: the loop keeps polling,
// the next inspect 404s, and the retried create succeeds.
func TestStartConflictLoopRemoveInProgressThen404Succeeds(t *testing.T) {
	docker := newFakeDocker()
	docker.conflictsLeft = 1
	docker.inspectSteps = []inspectStep{
		{info: ContainerInfo{ID: "stale-1", Labels: map[string]string{labelWorkerID: "w1"}, Running: false}},
		{err: errNotFound},
	}
	docker.removeErrs = []error{errRemovalInProgress}
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	docker.mu.Lock()
	calls, removed := docker.createCalls, append([]string(nil), docker.removed...)
	docker.mu.Unlock()
	if calls != 2 {
		t.Fatalf("createCalls = %d, want 2 (conflict then retry)", calls)
	}
	if len(removed) != 1 || removed[0] != "stale-1" {
		t.Fatalf("removed = %v, want [stale-1]", removed)
	}
}

// A transient (non-404) inspect error mid-loop is not fatal: the driver treats
// it as "name still in use", keeps polling, and recovers when the next inspect
// 404s and the retried create succeeds.
func TestStartConflictLoopInspectErrorThenRecovers(t *testing.T) {
	docker := newFakeDocker()
	docker.conflictsLeft = 1
	docker.inspectSteps = []inspectStep{
		{err: errors.New("inspect boom")},
		{err: errNotFound},
	}
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	docker.mu.Lock()
	calls, removed := docker.createCalls, docker.removed
	docker.mu.Unlock()
	if calls != 2 {
		t.Fatalf("createCalls = %d, want 2 (conflict then retry after recovery)", calls)
	}
	if len(removed) != 0 {
		t.Fatalf("removed = %v, want none (the transient error never triggers a remove)", removed)
	}
}

// The inspect finds THIS Worker's exited container; the driver removes it, the
// name frees, and the retried create succeeds.
func TestStartConflictLoopRemovesOwnStoppedThenSucceeds(t *testing.T) {
	docker := newFakeDocker()
	docker.conflictsLeft = 1
	docker.inspectSteps = []inspectStep{
		{info: ContainerInfo{ID: "stale-1", Labels: map[string]string{labelWorkerID: "w1"}, Running: false}},
		{err: errNotFound},
	}
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	docker.mu.Lock()
	calls, removed := docker.createCalls, append([]string(nil), docker.removed...)
	docker.mu.Unlock()
	if calls != 2 {
		t.Fatalf("createCalls = %d, want 2 (conflict then retry)", calls)
	}
	if len(removed) != 1 || removed[0] != "stale-1" {
		t.Fatalf("removed = %v, want [stale-1]", removed)
	}
}

// A foreign-labelled or running own conflict fails immediately, with no polling:
// the driver never removes a container it does not own or a live server. A
// running own container is a race past the start's quiescence gate, so it is the
// backend's unavailability, as the gate's own refusal of a live container is;
// a foreign one is an operator problem and stays unmarked.
func TestStartConflictFailsImmediatelyWithoutPolling(t *testing.T) {
	cases := []struct {
		name            string
		info            ContainerInfo
		wantReason      string
		wantUnavailable bool
	}{
		{
			name:       "foreign label",
			info:       ContainerInfo{ID: "foreign-1", Labels: map[string]string{labelWorkerID: "other"}, Running: false},
			wantReason: "not owned",
		},
		{
			name:       "foreign label running",
			info:       ContainerInfo{ID: "foreign-2", Labels: map[string]string{labelWorkerID: "other"}, Running: true},
			wantReason: "not owned",
		},
		{
			name:            "running own",
			info:            ContainerInfo{ID: "live-1", Labels: map[string]string{labelWorkerID: "w1"}, Running: true},
			wantReason:      "running",
			wantUnavailable: true,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			docker := newFakeDocker()
			docker.conflictsLeft = 1
			docker.inspectInfo = tc.info
			d := newTestDriver(docker, nil, errors.New("no rcon"))

			_, err := d.Start(context.Background(), spec())
			if err == nil {
				t.Fatalf("expected Start to fail on a %s conflict", tc.name)
			}
			if !strings.Contains(err.Error(), tc.wantReason) {
				t.Fatalf("err = %v, want the decline reason %q in the message", err, tc.wantReason)
			}
			if got := errors.Is(err, execution.ErrBackendUnavailable); got != tc.wantUnavailable {
				t.Fatalf("errors.Is(err, ErrBackendUnavailable) = %v, want %v (err = %v)", got, tc.wantUnavailable, err)
			}
			docker.mu.Lock()
			calls, removed := docker.createCalls, docker.removed
			docker.mu.Unlock()
			if calls != 1 {
				t.Fatalf("createCalls = %d, want 1 (no polling)", calls)
			}
			if len(removed) != 0 {
				t.Fatalf("removed = %v, want none (the container is left untouched)", removed)
			}
		})
	}
}

// When the name never frees within the deadline (remove keeps failing for a
// reason other than removal-in-progress), the loop gives up and fails with the
// original conflict wrapped by the last decline reason.
func TestStartConflictLoopDeadlineFails(t *testing.T) {
	docker := newFakeDocker()
	// Every create conflicts; the conflict never resolves.
	docker.conflictsLeft = 1000
	docker.inspectInfo = ContainerInfo{ID: "stale-1", Labels: map[string]string{labelWorkerID: "w1"}, Running: false}
	docker.removeErr = errors.New("remove boom")
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	_, err := d.Start(context.Background(), spec())
	if err == nil {
		t.Fatal("expected Start to fail when the name never frees within the deadline")
	}
	if !errors.Is(err, errNameConflict) {
		t.Fatalf("err = %v, want the original name conflict wrapped", err)
	}
	if !strings.Contains(err.Error(), "remove boom") {
		t.Fatalf("err = %v, want the last decline reason in the message", err)
	}
}

// A daemon call that stalls inside the wait-for-name-free loop cannot outlast the
// loop's ConflictDeadline, even under a caller context with no deadline: each
// Inspect, Remove and Create runs under the loop deadline, and one cut short by it
// fails as the timeout it is.
func TestConflictLoopStalledCallReturnsWithinDeadline(t *testing.T) {
	own := ContainerInfo{ID: "stale-1", Labels: map[string]string{labelWorkerID: "w1"}, Running: false}
	for _, tc := range []struct {
		name    string
		arrange func(*fakeDocker)
	}{
		{"inspect", func(f *fakeDocker) { f.inspectBlocksUntilCtxDone = true }},
		{"remove", func(f *fakeDocker) { f.inspectInfo = own; f.removeStallsLeft = 1000 }},
		{"create", func(f *fakeDocker) { f.inspectErr = errNotFound; f.createBlocksUntilCtxDone = true }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			docker := newFakeDocker()
			docker.conflictsLeft = 1
			tc.arrange(docker)
			d := newTestDriver(docker, nil, errors.New("no rcon")) // ConflictDeadline 100 ms

			done := make(chan error, 1)
			go func() {
				_, err := d.createContainer(context.Background(), CreateSpec{Name: "mcsd-s1", Image: "img"})
				done <- err
			}()
			select {
			case err := <-done:
				if !errors.Is(err, errNameConflict) || !strings.Contains(err.Error(), "conflict resolution timed out") {
					t.Fatalf("err = %v, want the loop's timeout wrapping the original name conflict", err)
				}
				if !errors.Is(err, execution.ErrBackendUnavailable) {
					t.Fatalf("err = %v, want the timeout classified as the backend's unavailability (issue #3673)", err)
				}
			case <-time.After(10 * time.Second):
				t.Fatalf("conflict loop still blocked on a stalled %s past its 100 ms ConflictDeadline", tc.name)
			}
		})
	}
}

// The caller's own cancellation during a stalled loop call still reports a
// cancellation, not the loop's timeout.
func TestConflictLoopStalledCallHonorsCallerCancel(t *testing.T) {
	docker := newFakeDocker()
	docker.conflictsLeft = 1
	docker.inspectBlocksUntilCtxDone = true
	d := New(docker, images(), nil, Options{WorkerID: "w1", ConflictPollInterval: time.Millisecond, ConflictDeadline: time.Hour})

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		_, err := d.createContainer(ctx, CreateSpec{Name: "mcsd-s1", Image: "img"})
		done <- err
	}()
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) || !strings.Contains(err.Error(), "conflict resolution cancelled") ||
			errors.Is(err, execution.ErrBackendUnavailable) {
			t.Fatalf("err = %v, want the caller's cancellation", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("conflict loop ignored the caller's cancellation")
	}
}

// A docker create that stalls cannot hold a start indefinitely: the first create
// and the one retried after an image pull each run under a bound of their own,
// and one cut short by it fails as the timeout it is. The image pull keeps its
// own budget: a pull that outlasts the create bound still completes, and the
// retried create starts its bound afresh.
func TestCreateStalledCallReturnsWithinItsBound(t *testing.T) {
	for _, tc := range []struct {
		name    string
		want    string
		arrange func(*fakeDocker, *Driver)
	}{
		{"initial", "container create timed out", func(_ *fakeDocker, d *Driver) {
			d.initialCreateTimeout = 20 * time.Millisecond
			d.postPullCreateTimeout = time.Hour
		}},
		{"post-pull", "container create after the image pull timed out", func(f *fakeDocker, d *Driver) {
			f.createImageMissesLeft = 1
			f.onImagePull = func(ctx context.Context) error {
				select {
				case <-time.After(100 * time.Millisecond):
					return nil
				case <-ctx.Done():
					return ctx.Err()
				}
			}
			d.initialCreateTimeout = time.Hour
			d.postPullCreateTimeout = 20 * time.Millisecond
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			docker := newFakeDocker()
			docker.createBlocksUntilCtxDone = true
			d := newTestDriver(docker, nil, errors.New("no rcon"))
			tc.arrange(docker, d)

			done := make(chan error, 1)
			go func() {
				_, err := d.createContainer(context.Background(), CreateSpec{Name: "mcsd-s1", Image: "img"})
				done <- err
			}()
			select {
			case err := <-done:
				if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), tc.want) {
					t.Fatalf("err = %v, want %q", err, tc.want)
				}
				if !errors.Is(err, execution.ErrBackendUnavailable) {
					t.Fatalf("err = %v, want the timeout classified as the backend's unavailability (issue #3673)", err)
				}
			case <-time.After(10 * time.Second):
				t.Fatalf("a stalled %s create still blocks the start past its bound", tc.name)
			}
			docker.mu.Lock()
			defer docker.mu.Unlock()
			for n, ctxErr := range docker.createCtxErrs {
				if ctxErr != nil {
					t.Fatalf("create %d arrived on a context already done (%v), want a fresh bound per create", n+1, ctxErr)
				}
			}
			if tc.name == "post-pull" && (len(docker.imagePulls) != 1 || len(docker.createCtxErrs) != 2) {
				t.Fatalf("pulls %v, creates %d; want the pull to complete past the create bound and one retried create",
					docker.imagePulls, len(docker.createCtxErrs))
			}
		})
	}
}

// The caller's own cancellation during a stalled create still reports the
// caller's error, not the create bound's timeout.
func TestCreateStalledCallHonorsCallerCancel(t *testing.T) {
	docker := newFakeDocker()
	docker.createBlocksUntilCtxDone = true
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.initialCreateTimeout = time.Hour

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		_, err := d.createContainer(ctx, CreateSpec{Name: "mcsd-s1", Image: "img"})
		done <- err
	}()
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) || strings.Contains(err.Error(), "timed out") ||
			errors.Is(err, execution.ErrBackendUnavailable) {
			t.Fatalf("err = %v, want the caller's cancellation", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("a stalled create ignored the caller's cancellation")
	}
}

// A docker start of the launch container that stalls cannot hold a start, and
// with it the server's reservation, indefinitely: Start runs it under a bound of
// its own, and one the bound cuts short fails as the timeout it is. The
// installer's counterpart is in forge_test.go.
func TestStartStalledLaunchStartReturnsWithinItsBound(t *testing.T) {
	docker := newFakeDocker()
	docker.startRunsThenBlocks = true
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.initialLaunchStartTimeout = 20 * time.Millisecond

	err := startWithin(context.Background(), t, d, spec())
	if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), "container start timed out") ||
		!errors.Is(err, execution.ErrBackendUnavailable) {
		t.Fatalf("err = %v, want the launch start's timeout, classified as the backend's unavailability", err)
	}
}

// The caller's own cancellation during a stalled launch start still reports the
// caller's error, not the start bound's timeout.
func TestStartStalledLaunchStartHonorsCallerCancel(t *testing.T) {
	docker := newFakeDocker()
	docker.startRunsThenBlocks = true
	ctx, cancel := context.WithCancel(context.Background())
	docker.onStart = cancel
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.initialLaunchStartTimeout = time.Hour

	err := startWithin(ctx, t, d, spec())
	if !errors.Is(err, context.Canceled) || strings.Contains(err.Error(), "timed out") ||
		errors.Is(err, execution.ErrBackendUnavailable) {
		t.Fatalf("err = %v, want the caller's cancellation", err)
	}
}

// A start the daemon carried out without answering in time leaves a running
// container behind, and here its force-remove fails as well. The next start of
// the server removes it first, instead of being refused while it runs until the
// next boot's sweep; while it still cannot be removed, the start is refused
// naming it.
func TestStartRemovesTheContainerAnAmbiguousStartLeftRunning(t *testing.T) {
	docker := newFakeDocker()
	docker.startRunsThenBlocks = true
	busy := errors.New("daemon busy")
	docker.removeErrs = []error{busy, busy, nil}
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.initialLaunchStartTimeout = 20 * time.Millisecond

	if err := startWithin(context.Background(), t, d, spec()); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("first start err = %v, want the start's timeout", err)
	}
	docker.mu.Lock()
	docker.startRunsThenBlocks = false
	docker.mu.Unlock()

	err := startWithin(context.Background(), t, d, spec())
	if err == nil || !strings.Contains(err.Error(), "container-1") || !errors.Is(err, busy) {
		t.Fatalf("second start err = %v, want a refusal naming the unremoved container-1", err)
	}

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("third start: %v, want the leftover removed and the server started", err)
	}
	docker.mu.Lock()
	removed := append([]string(nil), docker.removed...)
	docker.mu.Unlock()
	if len(removed) != 3 || removed[1] != "container-1" || removed[2] != "container-1" {
		t.Fatalf("removed = %v, want the cleanup and two removals of container-1 by later starts", removed)
	}
	docker.exit(0, nil)
	drainClosed(inst.Events())
}

// A start the daemon refused outright did not run its container, so a failed
// removal of it is left to the next create's wait-for-name-free loop and the
// next boot's sweep: the next start of the server is not refused for it.
func TestStartDoesNotHoldBackTheNextStartForAContainerARefusedStartLeft(t *testing.T) {
	docker := newFakeDocker()
	docker.startErr = statusError{method: "POST", path: "/containers/container-1/start", code: 500, message: "port is already allocated"}
	docker.removeErr = errors.New("daemon busy")
	d := newTestDriver(docker, nil, errors.New("no rcon"))

	if err := startWithin(context.Background(), t, d, spec()); !errors.Is(err, execution.ErrPortConflict) {
		t.Fatalf("first start err = %v, want the daemon's port-conflict refusal", err)
	}
	docker.mu.Lock()
	docker.startErr = nil
	docker.mu.Unlock()
	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("next start: %v, want it not refused for the container the refused start left", err)
	}
	docker.exit(0, nil)
	drainClosed(inst.Events())
}

// A container an unanswered start left running, which its cleanup failed to
// remove, may be a live Minecraft server with unsaved world state. The next start
// of the server stops it gracefully, as the boot's sweep stops a running orphan,
// before it force-removes it. A cleanup removal the daemon reports
// already in progress keeps the id too, since the daemon may fail that removal
// and leave the container running.
func TestStartStopsTheContainerAnAmbiguousStartLeftRunningBeforeRemovingIt(t *testing.T) {
	for _, tc := range []struct {
		name      string
		removeErr error
	}{
		{name: "removal fails", removeErr: errors.New("daemon busy")},
		{name: "removal in progress", removeErr: fmt.Errorf("%w: status 409", errRemovalInProgress)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			docker := newFakeDocker()
			docker.startRunsThenBlocks = true
			docker.removeErrs = []error{tc.removeErr, nil}
			d := newTestDriver(docker, nil, errors.New("no rcon"))
			d.initialLaunchStartTimeout = 20 * time.Millisecond

			if err := startWithin(context.Background(), t, d, spec()); !errors.Is(err, context.DeadlineExceeded) {
				t.Fatalf("first start err = %v, want the start's timeout", err)
			}
			if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"container-1"}) {
				t.Fatalf("recorded = %v, want the container the start left running", got)
			}
			docker.mu.Lock()
			docker.startRunsThenBlocks = false
			docker.mu.Unlock()

			inst, err := d.Start(context.Background(), spec())
			if err != nil {
				t.Fatalf("next start: %v, want the leftover stopped and removed and the server started", err)
			}
			docker.mu.Lock()
			ops := append([]string(nil), docker.ops...)
			daemonStops := docker.daemonStops
			docker.mu.Unlock()
			if want := []string{"remove container-1", "stop container-1", "remove container-1"}; !slices.Equal(ops, want) {
				t.Fatalf("ops = %v, want %v: the failed cleanup, then a stop of the leftover before its removal", ops, want)
			}
			// The test driver has no WorldProgress, so the sweep's rule falls back to its
			// fixed-grace docker stop.
			if daemonStops != 1 {
				t.Fatalf("docker stops = %d, want the one graceful stop of the leftover", daemonStops)
			}
			if got := unremovedOf(d, "s1"); len(got) != 0 {
				t.Fatalf("recorded = %v, want the record cleared", got)
			}
			docker.exit(0, nil)
			drainClosed(inst.Events())
		})
	}
}

// A graceful stop of a running leftover that stalls is cut short by its own
// bound. The leftover is not force-removed and stays recorded, and the start is
// refused naming it; once a later start can stop it, that start removes it and
// goes ahead.
func TestStartKeepsARunningLeftoverWhoseGracefulStopStalls(t *testing.T) {
	docker := newFakeDocker()
	docker.runningID = "container-1"
	docker.stopBlocksUntilCancel = true
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.unremoved.add("s1", "container-1")
	// The stop's own deadlines are long, so only the leftover stop's bound ends it.
	d.stopTimeout, d.sweepCallMargin = time.Hour, time.Hour
	d.unremovedStopTimeout = 20 * time.Millisecond

	err := startWithin(context.Background(), t, d, spec())
	if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), "container container-1") ||
		!strings.Contains(err.Error(), "graceful stop") || !errors.Is(err, execution.ErrBackendUnavailable) {
		t.Fatalf("start err = %v, want a refusal naming container-1 for its stalled stop, classified as the backend's unavailability", err)
	}
	docker.mu.Lock()
	ops := append([]string(nil), docker.ops...)
	docker.stopBlocksUntilCancel = false
	docker.mu.Unlock()
	if want := []string{"stop container-1"}; !slices.Equal(ops, want) {
		t.Fatalf("ops = %v, want %v: no removal after the stop failed", ops, want)
	}
	if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"container-1"}) {
		t.Fatalf("recorded = %v, want container-1 kept", got)
	}

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("next start: %v, want the leftover stopped and removed and the server started", err)
	}
	docker.mu.Lock()
	ops = append([]string(nil), docker.ops...)
	docker.mu.Unlock()
	if want := []string{"stop container-1", "stop container-1", "remove container-1"}; !slices.Equal(ops, want) {
		t.Fatalf("ops = %v, want %v", ops, want)
	}
	docker.exit(0, nil)
	drainClosed(inst.Events())
}

// With a world to watch, the leftover's stop follows the sweep's rule on the
// server's working set: SIGTERM, then a wait while the world may still be
// written. One still running when the stop's bound runs out is abandoned with no
// kill and stays recorded, and the WARN says the next start tries again.
func TestStartAbandonsAWatchedStopOfALeftoverAtItsBound(t *testing.T) {
	docker := newFakeDocker()
	docker.runningID = "container-1"
	docker.stopNoExit = true
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	var logged syncBuffer
	d.logger = slog.New(slog.NewTextHandler(&logged, nil))
	var watched []string
	d.worldProgress = func(dir string) func() (execution.WorldProgress, error) {
		watched = append(watched, dir)
		return func() (execution.WorldProgress, error) { return execution.WorldProgress{}, nil }
	}
	d.unremoved.add("s1", "container-1")
	d.stopTimeout, d.stopCap = time.Hour, time.Hour
	d.unremovedStopTimeout = 20 * time.Millisecond
	t.Cleanup(func() { docker.exit(0, nil) })

	err := startWithin(context.Background(), t, d, spec())
	if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), "graceful stop") {
		t.Fatalf("start err = %v, want a refusal for the leftover's abandoned stop", err)
	}
	if !slices.Equal(watched, []string{spec().WorkingDir}) {
		t.Fatalf("watched = %v, want the server's working set", watched)
	}
	if docker.terminateCount() != 1 || docker.daemonStopCalled() || docker.killCount() != 0 {
		t.Fatalf("terminates = %d, docker stop = %v, kills = %d; want one SIGTERM and no kill",
			docker.terminateCount(), docker.daemonStopCalled(), docker.killCount())
	}
	if out := logged.String(); !strings.Contains(out, "abandoning it without a kill") ||
		!strings.Contains(out, "the server's next start tries again") {
		t.Fatalf("log = %q, want the abandoned stop's WARN", out)
	}
	if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"container-1"}) {
		t.Fatalf("recorded = %v, want container-1 kept", got)
	}
}

// With a world to watch, a leftover that finishes its shutdown save and exits on
// the SIGTERM ends the stop before the idle window or the cap: the start removes
// it with no kill, clears its record, and goes ahead.
func TestStartRemovesALeftoverThatExitsOnSIGTERM(t *testing.T) {
	// The leftover's id is one the fake's Create never returns, so the started
	// instance's Wait is not the leftover's.
	docker := newFakeDocker()
	docker.runningID = "container-2"
	docker.leftoverWaits = map[string]chan struct{}{"container-2": make(chan struct{})}
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.worldProgress = func(string) func() (execution.WorldProgress, error) {
		return func() (execution.WorldProgress, error) { return execution.WorldProgress{}, nil }
	}
	d.unremoved.add("s1", "container-2")
	// Every bound is long, so only the leftover's exit can end its stop.
	d.stopTimeout, d.stopCap, d.unremovedStopTimeout = time.Hour, time.Hour, time.Hour

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("start: %v, want the exited leftover removed and the server started", err)
	}
	docker.mu.Lock()
	ops := append([]string(nil), docker.ops...)
	docker.mu.Unlock()
	if want := []string{"stop container-2", "remove container-2"}; !slices.Equal(ops, want) {
		t.Fatalf("ops = %v, want %v", ops, want)
	}
	if docker.terminateCount() != 1 || docker.daemonStopCalled() || docker.killCount() != 0 {
		t.Fatalf("terminates = %d, docker stop = %v, kills = %d; want one SIGTERM and no kill",
			docker.terminateCount(), docker.daemonStopCalled(), docker.killCount())
	}
	if got := unremovedOf(d, "s1"); len(got) != 0 {
		t.Fatalf("recorded = %v, want the record cleared", got)
	}
	docker.exit(0, nil)
	drainClosed(inst.Events())
}

// A recorded leftover that cannot be inspected may still be running, so it is
// neither stopped nor removed: it stays recorded and the start is refused naming
// it.
func TestStartRefusesWhileALeftoverCannotBeInspected(t *testing.T) {
	docker := newFakeDocker()
	docker.inspectBlocksUntilCtxDone = true
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.unremoved.add("s1", "container-1")
	d.exitRemoveTimeout = 20 * time.Millisecond

	err := startWithin(context.Background(), t, d, spec())
	if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), "container container-1") ||
		!strings.Contains(err.Error(), "inspect") {
		t.Fatalf("start err = %v, want a refusal naming container-1 for its stalled inspect", err)
	}
	docker.mu.Lock()
	ops := append([]string(nil), docker.ops...)
	docker.mu.Unlock()
	if len(ops) != 0 {
		t.Fatalf("ops = %v, want no stop or removal of a container whose state is unknown", ops)
	}
	if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"container-1"}) {
		t.Fatalf("recorded = %v, want container-1 kept", got)
	}
}

// A recorded leftover the daemon no longer knows, answered 404 by the inspect or
// by the removal (the cleanup's removal may have finished on the daemon after it
// timed out on ours), is gone: the record is cleared and the start goes ahead.
// One that is present but not running is removed with no stop.
func TestStartClearsALeftoverTheDaemonNoLongerKnows(t *testing.T) {
	notFound := statusError{method: "DELETE", path: "/containers/container-1", code: 404, message: "No such container"}
	for _, tc := range []struct {
		name       string
		inspectErr error
		removeErr  error
		wantOps    []string
	}{
		{name: "inspect 404", inspectErr: fmt.Errorf("%w: status 404", errNotFound), wantOps: nil},
		{name: "remove 404", removeErr: notFound, wantOps: []string{"remove container-1"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			docker := newFakeDocker()
			docker.inspectErr = tc.inspectErr
			docker.removeErrs = []error{tc.removeErr, nil}
			d := newTestDriver(docker, nil, errors.New("no rcon"))
			d.unremoved.add("s1", "container-1")

			inst, err := d.Start(context.Background(), spec())
			if err != nil {
				t.Fatalf("start: %v, want the gone leftover not to refuse it", err)
			}
			docker.mu.Lock()
			ops := append([]string(nil), docker.ops...)
			docker.mu.Unlock()
			if !slices.Equal(ops, tc.wantOps) {
				t.Fatalf("ops = %v, want %v", ops, tc.wantOps)
			}
			if got := unremovedOf(d, "s1"); len(got) != 0 {
				t.Fatalf("recorded = %v, want the record cleared", got)
			}
			docker.exit(0, nil)
			drainClosed(inst.Events())
		})
	}
}

// A recorded leftover whose removal the daemon reports in progress (409) does not
// refuse the start: the quiescence wait that follows refuses it while the
// container still runs. The daemon may still fail that removal, so the id stays
// recorded, and the next create's removal, answered 404 once it is gone, clears
// it.
func TestStartKeepsALeftoverWhoseRemovalIsInProgress(t *testing.T) {
	docker := newFakeDocker()
	docker.removeErrs = []error{fmt.Errorf("%w: status 409", errRemovalInProgress), nil}
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.unremoved.add("s1", "container-1")

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("start: %v, want a removal in progress not to refuse it", err)
	}
	if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"container-1"}) {
		t.Fatalf("recorded = %v, want container-1 kept for the next create", got)
	}
	docker.exit(0, nil)
	drainClosed(inst.Events())

	docker.mu.Lock()
	docker.removeErrs = []error{statusError{method: "DELETE", path: "/containers/container-1", code: 404, message: "No such container"}}
	removes := len(docker.removed)
	docker.mu.Unlock()
	// The next create's first step.
	if err := d.removeUnremoved(context.Background(), spec()); err != nil {
		t.Fatalf("removeUnremoved: %v, want the gone leftover cleared", err)
	}
	docker.mu.Lock()
	retried := len(docker.removed) - removes
	docker.mu.Unlock()
	if retried != 1 {
		t.Fatalf("removals = %d, want the next create to retry the removal once", retried)
	}
	if got := unremovedOf(d, "s1"); len(got) != 0 {
		t.Fatalf("recorded = %v, want the record cleared", got)
	}
}

// A recorded leftover's deferred removal that stalls is cut short by its own
// bound, so it cannot hold the start, and with it the server's reservation, while
// the session stays connected. The start is refused naming the container, which
// stays recorded.
func TestStartRefusesWhileALeftoversRemovalStalls(t *testing.T) {
	docker := newFakeDocker()
	docker.removeStallsLeft = 1
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.unremoved.add("s1", "container-1")
	d.exitRemoveTimeout = 20 * time.Millisecond

	err := startWithin(context.Background(), t, d, spec())
	if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), "container container-1") {
		t.Fatalf("start err = %v, want a refusal naming container-1 for its stalled removal", err)
	}
	docker.mu.Lock()
	ops := append([]string(nil), docker.ops...)
	docker.mu.Unlock()
	if want := []string{"remove container-1"}; !slices.Equal(ops, want) {
		t.Fatalf("ops = %v, want %v", ops, want)
	}
	if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"container-1"}) {
		t.Fatalf("recorded = %v, want container-1 kept", got)
	}
}

// The caller's own cancellation ends the deferred handling of a recorded leftover,
// here its graceful stop: a dropped session or a Worker shutdown does not go on
// stopping the container. The start reports the cancellation, nothing is
// removed, and the container stays recorded.
func TestStartLeftoverStopHonorsCallerCancel(t *testing.T) {
	docker := newFakeDocker()
	docker.runningID = "container-1"
	docker.stopBlocksUntilCancel = true
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.unremoved.add("s1", "container-1")
	// Every bound is long, so only the caller's cancellation can end the stop.
	d.stopTimeout, d.sweepCallMargin = time.Hour, time.Hour
	d.unremovedStopTimeout = time.Hour

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() {
		for ctx.Err() == nil {
			docker.mu.Lock()
			stopping := len(docker.ops) > 0
			docker.mu.Unlock()
			if stopping {
				cancel()
				return
			}
			time.Sleep(time.Millisecond)
		}
	}()
	err := startWithin(ctx, t, d, spec())
	if !errors.Is(err, context.Canceled) || !strings.Contains(err.Error(), "graceful stop") {
		t.Fatalf("start err = %v, want the caller's cancellation of the leftover's stop", err)
	}
	docker.mu.Lock()
	ops := append([]string(nil), docker.ops...)
	docker.mu.Unlock()
	if want := []string{"stop container-1"}; !slices.Equal(ops, want) {
		t.Fatalf("ops = %v, want %v: no removal after the cancelled stop", ops, want)
	}
	if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"container-1"}) {
		t.Fatalf("recorded = %v, want container-1 kept", got)
	}
}

// A server can have more than one recorded leftover: a removal answered 409 keeps
// its id, and a later unanswered start records a second one. A leftover that
// refuses the start does not cut the others short: each is still handled, and
// each outcome is recorded.
func TestStartHandlesEveryLeftoverWhenOneRefuses(t *testing.T) {
	busy := errors.New("daemon busy")
	docker := newFakeDocker()
	docker.removeErrFor = map[string]error{
		"container-1": busy,
		"container-2": fmt.Errorf("%w: status 409", errRemovalInProgress),
	}
	d := newTestDriver(docker, nil, errors.New("no rcon"))
	d.unremoved.add("s1", "container-1")
	d.unremoved.add("s1", "container-2")

	err := startWithin(context.Background(), t, d, spec())
	if !errors.Is(err, busy) || !strings.Contains(err.Error(), "container container-1") {
		t.Fatalf("start err = %v, want a refusal naming container-1", err)
	}
	docker.mu.Lock()
	ops := append([]string(nil), docker.ops...)
	docker.mu.Unlock()
	if want := []string{"remove container-1", "remove container-2"}; !slices.Equal(ops, want) {
		t.Fatalf("ops = %v, want %v: the second leftover handled after the first refused", ops, want)
	}
	if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"container-1", "container-2"}) {
		t.Fatalf("recorded = %v, want both kept", got)
	}
}

// A leftover's watched stop whose SIGTERM request fails is killed at the idle
// window all the same. The kill ended the container, so the force-remove
// follows and the start goes ahead, as the boot's sweep removes an orphan it
// killed. A kill that fails too leaves the container possibly running: it is
// not removed, it stays recorded, and the start is refused.
func TestStartRemovesALeftoverKilledAfterAFailedSIGTERM(t *testing.T) {
	termErr := errors.New("sigterm request failed")
	for _, tc := range []struct {
		name    string
		killErr error
		wantOps []string
	}{
		{name: "kill succeeds", wantOps: []string{"stop container-1", "remove container-1"}},
		{name: "kill fails", killErr: errors.New("kill request failed"), wantOps: []string{"stop container-1"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			docker := newFakeDocker()
			docker.runningID = "container-1"
			docker.stopErr = termErr
			docker.killErrs = []error{tc.killErr}
			d := newTestDriver(docker, nil, errors.New("no rcon"))
			d.worldProgress = func(string) func() (execution.WorldProgress, error) {
				return func() (execution.WorldProgress, error) { return execution.WorldProgress{}, nil }
			}
			d.stopTimeout, d.stopPoll = 20*time.Millisecond, time.Millisecond
			d.unremoved.add("s1", "container-1")
			// The leftover's Wait never answers (fakeDocker's exited is the instance's);
			// releasing it at the end lets that goroutine finish.
			t.Cleanup(func() { docker.exit(0, nil) })

			var inst execution.Instance
			if tc.killErr != nil {
				err := startWithin(context.Background(), t, d, spec())
				if !errors.Is(err, tc.killErr) || !errors.Is(err, termErr) || !strings.Contains(err.Error(), "graceful stop") {
					t.Fatalf("start err = %v, want a refusal for the leftover's failed stop", err)
				}
				if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"container-1"}) {
					t.Fatalf("recorded = %v, want container-1 kept", got)
				}
			} else {
				var err error
				if inst, err = d.Start(context.Background(), spec()); err != nil {
					t.Fatalf("start: %v, want the killed leftover removed and the server started", err)
				}
				if got := unremovedOf(d, "s1"); len(got) != 0 {
					t.Fatalf("recorded = %v, want the record cleared", got)
				}
			}
			docker.mu.Lock()
			ops := append([]string(nil), docker.ops...)
			docker.mu.Unlock()
			if !slices.Equal(ops, tc.wantOps) {
				t.Fatalf("ops = %v, want %v", ops, tc.wantOps)
			}
			if docker.terminateCount() != 1 || docker.killCount() != 1 {
				t.Fatalf("terminates = %d, kills = %d; want one SIGTERM and one kill",
					docker.terminateCount(), docker.killCount())
			}
			if inst != nil {
				docker.exit(0, nil)
				drainClosed(inst.Events())
			}
		})
	}
}

// unremovedOf returns the containers d records for serverID's next create to
// remove.
func unremovedOf(d *Driver, serverID string) []string {
	d.unremoved.mu.Lock()
	defer d.unremoved.mu.Unlock()
	return append([]string(nil), d.unremoved.ids[serverID]...)
}

// startWithin runs d.Start and returns its error, failing if the start is still
// blocked after the guard. A start that succeeds is a failure here.
func startWithin(ctx context.Context, t *testing.T, d *Driver, sp execution.InstanceSpec) error {
	t.Helper()
	done := make(chan error, 1)
	go func() {
		_, err := d.Start(ctx, sp)
		done <- err
	}()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("Start succeeded, want it to fail")
		}
		return err
	case <-time.After(10 * time.Second):
		t.Fatal("a stalled docker start still blocks the start past its bound")
		return nil
	}
}

// TestEmitCoalescesTerminalEventOnFullBuffer bursts more events than the 8-slot
// buffer with no consumer, then drains. The latest-state-wins coalescing must
// have kept the terminal event so it is never dropped.
func TestEmitCoalescesTerminalEventOnFullBuffer(t *testing.T) {
	inst := &instance{
		spec:   execution.InstanceSpec{ServerID: "srv-790"},
		events: make(chan execution.StatusEvent, 8),
	}

	// Burst well past the buffer capacity, ending on the terminal state.
	for i := 0; i < 32; i++ {
		inst.emit(execution.StateRunning, "")
	}
	inst.emit(execution.StateCrashed, "process exited unexpectedly")

	// Drain the buffer; the last buffered event must be the terminal one.
	var last execution.StatusEvent
	for {
		select {
		case ev := <-inst.events:
			last = ev
			continue
		default:
		}
		break
	}
	if last.State != execution.StateCrashed {
		t.Fatalf("terminal event dropped: last buffered state = %v, want %v", last.State, execution.StateCrashed)
	}
}

// TestEmitDropsNonTerminalAfterTerminal asserts the terminal latch: once a
// terminal state is emitted, a later non-terminal event (awaitReady's running or
// Stop's stopping racing past supervise's stopped|crashed) is dropped so a
// latest-wins consumer never sees a dead container flip back to running/stopping.
func TestEmitDropsNonTerminalAfterTerminal(t *testing.T) {
	inst := &instance{
		spec:   execution.InstanceSpec{ServerID: "srv-835"},
		events: make(chan execution.StatusEvent, 8),
	}

	inst.emit(execution.StateStopped, "")
	inst.emit(execution.StateRunning, "")  // awaitReady racing past the exit
	inst.emit(execution.StateStopping, "") // Stop racing past the exit

	got := drainStates(inst.events)
	want := []execution.ServerState{execution.StateStopped}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("post-terminal non-terminal emit not dropped: got %v, want %v", got, want)
	}
}

// TestEmitTerminalLatchUnderConcurrentBurst future-proofs the mu-serialized emit
// assumption: many goroutines burst non-terminal events while one emits the
// terminal state. The latch is read and set under i.mu, so regardless of
// scheduling the last buffered event is the terminal one and no non-terminal
// event is buffered after it.
func TestEmitTerminalLatchUnderConcurrentBurst(t *testing.T) {
	for trial := 0; trial < 50; trial++ {
		inst := &instance{
			spec:   execution.InstanceSpec{ServerID: "srv-835-burst"},
			events: make(chan execution.StatusEvent, 64),
		}

		var wg sync.WaitGroup
		// One goroutine emits the terminal state amid the burst; the rest hammer
		// non-terminal states before and after it.
		wg.Add(1)
		go func() {
			defer wg.Done()
			inst.emit(execution.StateStopped, "")
		}()
		for g := 0; g < 8; g++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for n := 0; n < 16; n++ {
					inst.emit(execution.StateRunning, "")
					inst.emit(execution.StateStopping, "")
				}
			}()
		}
		wg.Wait()

		got := drainStates(inst.events)
		if len(got) == 0 {
			t.Fatalf("trial %d: no events buffered", trial)
		}
		// The terminal event must appear, and nothing may follow it.
		var seenTerminal bool
		for idx, st := range got {
			if isTerminal(st) {
				seenTerminal = true
				if idx != len(got)-1 {
					t.Fatalf("trial %d: non-terminal event buffered after terminal: %v", trial, got)
				}
			}
		}
		if !seenTerminal {
			t.Fatalf("trial %d: terminal event never buffered: %v", trial, got)
		}
	}
}

// drainStates non-blockingly drains the event channel and returns the buffered
// states in order.
func drainStates(ch <-chan execution.StatusEvent) []execution.ServerState {
	var states []execution.ServerState
	for {
		select {
		case ev := <-ch:
			states = append(states, ev.State)
		default:
			return states
		}
	}
}

// A Stop that lands between awaitReady's state write and event publish must not
// cause running to appear after stopping on the event channel. The
// beforeReadyPublish hook fires inside awaitReady after state=Running is written
// but before the event is published. Both happen under one hold of i.mu, so Stop
// blocks until running is already enqueued.
//
// stopNoExit + killNoExit prevent the container from exiting during the window,
// which would set terminalLatched and mask the ordering violation.
func TestStopDuringReadyPublishWindowDoesNotEmitRunning(t *testing.T) {
	pr, pw := io.Pipe()
	docker := newFakeDocker()
	docker.logBody = pr
	docker.stopNoExit = true
	docker.killNoExit = true
	d := newReadinessTestDriver(docker, 10*time.Second)

	inst, err := d.Start(context.Background(), spec())
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	in := inst.(*instance)

	// The hook fires after state=Running is written, with i.mu held, so Stop
	// blocks until running is published.
	stopDone := make(chan error, 1)
	in.beforeReadyPublish = func() {
		go func() { stopDone <- inst.Stop(context.Background(), true) }()
		// Yield to let the Stop goroutine schedule and attempt the lock.
		time.Sleep(20 * time.Millisecond)
	}

	// Feed the readiness marker to trigger WaitReady → awaitReady → hook.
	if _, err := pw.Write(frame(dockerStreamStdout,
		`[12:00:03] [Server thread/INFO]: Done (3.210s)! For help, type "help"`+"\n")); err != nil {
		t.Fatalf("write done frame: %v", err)
	}

	// Collect events until we have seen both running and stopping (the order is
	// what we assert). The container never exits (killNoExit), so no terminal
	// state arrives; use a deadline.
	var seq []execution.ServerState
	sawRunning, sawStopping := false, false
	deadline := time.After(5 * time.Second)
	for !sawRunning || !sawStopping {
		select {
		case ev := <-inst.Events():
			seq = append(seq, ev.State)
			if ev.State == execution.StateRunning {
				sawRunning = true
			}
			if ev.State == execution.StateStopping {
				sawStopping = true
			}
		case <-deadline:
			t.Fatalf("timed out waiting for running+stopping; collected %v", seq)
		}
	}

	// Assert no running appears after stopping in the collected sequence.
	stoppingIdx, runningIdx := -1, -1
	for i, s := range seq {
		if s == execution.StateStopping && stoppingIdx == -1 {
			stoppingIdx = i
		}
		if s == execution.StateRunning && runningIdx == -1 {
			runningIdx = i
		}
	}
	if runningIdx > stoppingIdx {
		t.Fatalf("running appeared after stopping in event sequence %v (issue #2022)", seq)
	}

	// Clean up: let the container exit so supervise and Stop can finish.
	docker.exit(137, nil)
	_ = pw.Close()
	select {
	case <-stopDone:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for Stop to return")
	}
}
