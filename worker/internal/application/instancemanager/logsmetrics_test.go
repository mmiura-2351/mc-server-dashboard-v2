package instancemanager

import (
	"context"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/regionfsck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// richInstance is a fakeInstance that also implements LogSource and StatsSource
// so the manager's log/metrics pumps engage (FR-MON-2, FR-MON-3).
type richInstance struct {
	serverID string
	events   chan execution.StatusEvent
	logs     chan execution.LogEvent

	mu        sync.Mutex
	sample    execution.MetricsSample
	sampleErr error
	// terminal is what Terminal answers: the `stopped` Stop emits.
	terminal *execution.StatusEvent
}

func newRichInstance(id string) *richInstance {
	i := &richInstance{
		serverID: id,
		events:   make(chan execution.StatusEvent, 8),
		logs:     make(chan execution.LogEvent, 8),
		sample: execution.MetricsSample{
			ServerID: id, CPUMillis: 100, MemoryBytes: 2048,
			PlayerCount: 2, PlayerNames: []string{"Alex", "Steve"}, PlayerNamesKnown: true,
		},
	}
	i.events <- execution.StatusEvent{ServerID: id, State: execution.StateRunning}
	return i
}

func (i *richInstance) Stop(_ context.Context, _ bool, _ ...func(context.Context) bool) error {
	// Recorded before it is emitted, as the driver does (execution.Instance).
	ev := execution.StatusEvent{ServerID: i.serverID, State: execution.StateStopped}
	i.mu.Lock()
	i.terminal = &ev
	i.mu.Unlock()
	i.events <- ev
	// Terminal: close the streams so the pumps tear down (drivers do this in
	// supervise after the process/container exits).
	close(i.events)
	close(i.logs)
	return nil
}

func (i *richInstance) Status() execution.ServerState        { return execution.StateRunning }
func (i *richInstance) Events() <-chan execution.StatusEvent { return i.events }
func (i *richInstance) Logs() <-chan execution.LogEvent      { return i.logs }

// Terminal reports the `stopped` Stop emits, once Stop has run.
func (i *richInstance) Terminal() (execution.StatusEvent, bool) {
	i.mu.Lock()
	defer i.mu.Unlock()
	if i.terminal == nil {
		return execution.StatusEvent{}, false
	}
	return *i.terminal, true
}

// ProbeAlive matches Status: this fake models a live instance.
func (i *richInstance) ProbeAlive(context.Context) (bool, error) { return true, nil }

// The fake's Terminal reports the `stopped` its Stop emits (issue #3616).
func TestRichInstanceReportsTheStoppedItsStopEmits(t *testing.T) {
	i := newRichInstance(s1)
	if _, ok := i.Terminal(); ok {
		t.Fatal("Terminal() ok before Stop, want none")
	}
	if err := i.Stop(context.Background(), true); err != nil {
		t.Fatalf("Stop = %v", err)
	}
	var last execution.StatusEvent
	for ev := range i.events {
		last = ev
	}
	if ev, ok := i.Terminal(); !ok || ev != last {
		t.Fatalf("Terminal() = %+v, %v; want the emitted %+v", ev, ok, last)
	}
}

func (i *richInstance) Sample(context.Context) (execution.MetricsSample, error) {
	i.mu.Lock()
	defer i.mu.Unlock()
	return i.sample, i.sampleErr
}

// richDriver hands out a single richInstance.
type richDriver struct{ inst *richInstance }

func (d *richDriver) Start(_ context.Context, spec execution.InstanceSpec) (execution.Instance, error) {
	d.inst = newRichInstance(spec.ServerID)
	return d.inst, nil
}

// fakeClock drives the metrics ticker deterministically: After returns a channel
// the test fires via tick().
type fakeClock struct {
	mu sync.Mutex
	// chs holds the After channels currently waited on by pump goroutines.
	chs []chan time.Time
	// registers counts every After registration ever made. A live pump increments
	// it each time it re-parks in its select; once it stops increasing, the pump
	// has exited (used by waitForPumpExit).
	registers int
}

func (c *fakeClock) Now() time.Time { return time.Unix(0, 0) }

func (c *fakeClock) After(time.Duration) <-chan time.Time {
	ch := make(chan time.Time, 1)
	c.mu.Lock()
	c.chs = append(c.chs, ch)
	c.registers++
	c.mu.Unlock()
	return ch
}

// NewTimer satisfies session.Clock. The metrics ticker uses only After, so this
// returns a timer whose channel never fires.
func (c *fakeClock) NewTimer(time.Duration) session.Timer { return noopTimer{} }

// noopTimer is a session.Timer that never fires; the metrics ticker does not use
// NewTimer.
type noopTimer struct{}

func (noopTimer) C() <-chan time.Time { return nil }
func (noopTimer) Reset(time.Duration) {}
func (noopTimer) Stop()               {}

// registered reports how many After registrations have ever been made. A
// goroutine still in its loop re-registers before parking, so a growing count is
// the observable for "still running" (and a stable one for "exited").
func (c *fakeClock) registered() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.registers
}

// tick fires every pending After channel, advancing the metrics ticker one step.
func (c *fakeClock) tick() {
	c.mu.Lock()
	chs := c.chs
	c.chs = nil
	c.mu.Unlock()
	for _, ch := range chs {
		ch <- time.Unix(1, 0)
	}
}

func newRichManager(t *testing.T, d *richDriver, clk session.Clock) *Manager {
	t.Helper()
	m := New(map[string]execution.ExecutionDriver{"container": d}, t.TempDir(), regionfsck.Checker{},
		// No RCON wired: surface a dial failure (the real openControl never yields a nil
		// control without an error) so the #1007 stop-flush degrades gracefully instead
		// of dereferencing a nil control.
		func(context.Context, string, string, string) (execution.ServerControl, error) {
			return nil, fmt.Errorf("test: no rcon control configured")
		}).
		WithMetrics(clk, time.Hour)
	closeWithTest(t, m)
	return m
}

// Captured log lines flow from the instance through the manager to the merged
// Logs() stream, mapped to session.LogEvent.
func TestManagerForwardsLogs(t *testing.T) {
	d := &richDriver{}
	m := newRichManager(t, d, &fakeClock{})

	seedScratch(t, m, s1)
	res := m.Handle(context.Background(), startCmd())
	if !res.Success {
		t.Fatalf("start = %+v", res)
	}
	// drain the initial running status so the pump does not block.
	drainStatus(m)

	d.inst.logs <- execution.LogEvent{ServerID: s1, Line: "boot", Stream: execution.LogStreamStderr}

	select {
	case ev := <-m.Logs():
		if ev.ServerID != s1 || ev.Line != "boot" || ev.Stream != session.LogStreamStderr {
			t.Fatalf("log = %+v", ev)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for a forwarded log line")
	}
}

// The metrics pump samples on each clock tick and forwards a Metrics event.
func TestManagerEmitsMetricsOnCadence(t *testing.T) {
	d := &richDriver{}
	clk := &fakeClock{}
	m := newRichManager(t, d, clk)

	seedScratch(t, m, s1)
	res := m.Handle(context.Background(), startCmd())
	if !res.Success {
		t.Fatalf("start = %+v", res)
	}
	drainStatus(m)

	// Wait until the metrics pump has registered its first After channel, then tick.
	waitFor(t, func() bool {
		clk.mu.Lock()
		defer clk.mu.Unlock()
		return len(clk.chs) > 0
	})
	clk.tick()

	select {
	case ev := <-m.Metrics():
		if ev.ServerID != s1 || ev.CPUMillis != 100 || ev.MemoryBytes != 2048 || ev.PlayerCount != 2 ||
			!ev.PlayerNamesKnown || !slices.Equal(ev.PlayerNames, []string{"Alex", "Steve"}) {
			t.Fatalf("metrics = %+v", ev)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for a metrics event")
	}
}

// When the instance is not a StatsSource, the manager still emits an up-only
// sample on each tick (server id, zero stats) so the API learns it is running.
func TestManagerEmitsUpOnlyMetricsWithoutStatsSource(t *testing.T) {
	d := &fakeDriver{} // fakeInstance implements neither LogSource nor StatsSource
	clk := &fakeClock{}
	m := New(map[string]execution.ExecutionDriver{"container": d}, t.TempDir(), regionfsck.Checker{},
		func(context.Context, string, string, string) (execution.ServerControl, error) {
			return nil, fmt.Errorf("test: no rcon control configured")
		}).
		WithMetrics(clk, time.Hour)
	closeWithTest(t, m)

	seedScratch(t, m, s1)
	res := m.Handle(context.Background(), startCmd())
	if !res.Success {
		t.Fatalf("start = %+v", res)
	}
	drainStatus(m)

	waitFor(t, func() bool {
		clk.mu.Lock()
		defer clk.mu.Unlock()
		return len(clk.chs) > 0
	})
	clk.tick()

	select {
	case ev := <-m.Metrics():
		if ev.ServerID != s1 || ev.CPUMillis != 0 || ev.MemoryBytes != 0 {
			t.Fatalf("up-only metrics = %+v, want zero stats", ev)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for an up-only metrics event")
	}
}

// Stopping the instance tears down the metrics pump: once the pump goroutine has
// exited, no further metrics are emitted on subsequent ticks.
func TestMetricsPumpStopsAfterInstanceExit(t *testing.T) {
	d := &richDriver{}
	clk := &fakeClock{}
	m := newRichManager(t, d, clk)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("start = %+v", res)
	}
	drainStatus(m)

	// Wait until the pump is parked in its select loop (one After registered),
	// proving it is alive before we tear it down.
	waitFor(t, func() bool {
		clk.mu.Lock()
		defer clk.mu.Unlock()
		return len(clk.chs) > 0
	})

	stop := session.Command{CommandID: "c2", ServerID: s1, Kind: "StopServer"}
	if res := m.Handle(context.Background(), stop); !res.Success {
		t.Fatalf("stop = %+v", res)
	}

	// Wait until the pump goroutine has actually exited, then assert it emits no
	// further metrics. Firing a tick that races the teardown select is
	// non-deterministic (the pump may legitimately emit one straggler sample as done
	// closes), so instead we observe exit directly through the fake clock: a live
	// pump always re-registers an After channel before parking in its select, a dead
	// one never does. We keep firing pending ticks (draining any straggler metrics)
	// until the registration counter is stable across a tick that produces no new
	// registration — at that point the goroutine has returned for good.
	waitForPumpExit(t, clk, m)

	// The pump has exited. A subsequent tick (no After channels exist, so it is a
	// no-op) must not produce any metrics.
	clk.tick()
	select {
	case ev := <-m.Metrics():
		t.Fatalf("unexpected metrics after exit: %+v", ev)
	case <-time.After(50 * time.Millisecond):
		// No metrics emitted — the pump stopped. Pass.
	}
}

// blockingStatsInstance is a richInstance whose Sample blocks until its context
// is cancelled, recording that it observed the cancellation. It exercises the
// hung-Engine-stats teardown: when the instance terminates, the metrics pump
// must cancel the in-flight Sample and exit promptly rather than leaking on the
// stuck call.
type blockingStatsInstance struct {
	*richInstance
	entered   chan struct{}
	sampleMu  sync.Mutex
	cancelled bool
}

func (i *blockingStatsInstance) Sample(ctx context.Context) (execution.MetricsSample, error) {
	select {
	case i.entered <- struct{}{}:
	default:
	}
	<-ctx.Done()
	i.sampleMu.Lock()
	i.cancelled = true
	i.sampleMu.Unlock()
	return execution.MetricsSample{}, ctx.Err()
}

// blockingDriver hands out a blockingStatsInstance.
type blockingDriver struct{ inst *blockingStatsInstance }

func (d *blockingDriver) Start(_ context.Context, spec execution.InstanceSpec) (execution.Instance, error) {
	d.inst = &blockingStatsInstance{
		richInstance: newRichInstance(spec.ServerID),
		entered:      make(chan struct{}, 1),
	}
	return d.inst, nil
}

// A Sample that hangs is cancelled when the instance terminates: the metrics
// pump derives the sample context from its done signal, so teardown unblocks the
// stuck call instead of leaking the goroutine.
func TestMetricsSampleCancelledOnTeardown(t *testing.T) {
	d := &blockingDriver{}
	clk := &fakeClock{}
	m := New(map[string]execution.ExecutionDriver{"container": d}, t.TempDir(), regionfsck.Checker{},
		func(context.Context, string, string, string) (execution.ServerControl, error) {
			return nil, fmt.Errorf("test: no rcon control configured")
		}).
		WithMetrics(clk, time.Hour)
	closeWithTest(t, m)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("start = %+v", res)
	}
	drainStatus(m)

	// Drive one tick so the pump calls Sample, which then blocks on ctx.
	waitFor(t, func() bool {
		clk.mu.Lock()
		defer clk.mu.Unlock()
		return len(clk.chs) > 0
	})
	clk.tick()

	select {
	case <-d.inst.entered:
	case <-time.After(2 * time.Second):
		t.Fatal("Sample was never called")
	}

	// Terminate the instance: this closes the status pump's done channel, which
	// must cancel the in-flight Sample.
	stop := session.Command{CommandID: "c2", ServerID: s1, Kind: "StopServer"}
	if res := m.Handle(context.Background(), stop); !res.Success {
		t.Fatalf("stop = %+v", res)
	}

	// Teardown must cancel the hung Sample: cancelled flips true only because the
	// pump derived the sample context from its done signal. Without the fix the
	// Sample would block forever and the pump goroutine would leak.
	waitFor(t, func() bool {
		d.inst.sampleMu.Lock()
		defer d.inst.sampleMu.Unlock()
		return d.inst.cancelled
	})
}

// drainStatus consumes the merged status stream so the status pump never blocks.
func drainStatus(m *Manager) {
	go func() {
		for range m.Events() { //nolint:revive // intentionally draining to channel close
		}
	}()
}

// waitForPumpExit blocks until the metrics pump goroutine has returned, draining
// any straggler metrics it emits while tearing down. It fires each pending tick
// and then confirms exit: a pump still in its loop re-registers an After channel
// (registers grows) before parking, whereas an exited pump never registers again.
// When a tick is consumed without a new registration appearing and no After
// channels remain, the goroutine has exited for good.
func waitForPumpExit(t *testing.T, clk *fakeClock, m *Manager) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		clk.mu.Lock()
		before := clk.registers
		pending := len(clk.chs)
		clk.mu.Unlock()

		if pending == 0 {
			// Pump is parked on done with no live tick, or already exited. Either
			// way it will take the done branch and never register again. Confirm by
			// checking the counter is stable after a short grace period.
			time.Sleep(2 * time.Millisecond)
			clk.mu.Lock()
			stable := clk.registers == before && len(clk.chs) == 0
			clk.mu.Unlock()
			if stable {
				return
			}
			continue
		}

		// Fire the pending tick(s); drain any straggler metrics so the sink never
		// blocks the pump on its way out.
		clk.tick()
		drainMetrics(m)
	}
	t.Fatal("metrics pump did not exit before deadline")
}

// drainMetrics non-blockingly removes any buffered metrics events.
func drainMetrics(m *Manager) {
	for {
		select {
		case <-m.Metrics():
		default:
			return
		}
	}
}

// waitFor polls cond until true or fails after a deadline.
func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatal("condition not met before deadline")
}

// fakeLogSource feeds the manager-level log pump directly, bypassing the start
// machinery. Its channel is unbuffered so a send returns exactly when the pump
// has received the line — the pump receives line N+1 only after line N's
// forward attempt completed, which the drop tests use for sequencing.
type fakeLogSource struct{ ch chan execution.LogEvent }

func (s fakeLogSource) Logs() <-chan execution.LogEvent { return s.ch }

// syncSlogHandler captures records under a mutex: the pump goroutine logs
// concurrently with the test's assertions (capturingSlogHandler is
// synchronous-use only).
type syncSlogHandler struct {
	mu      sync.Mutex
	records []slog.Record
}

func (h *syncSlogHandler) Enabled(context.Context, slog.Level) bool { return true }
func (h *syncSlogHandler) Handle(_ context.Context, r slog.Record) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.records = append(h.records, r)
	return nil
}
func (h *syncSlogHandler) WithAttrs([]slog.Attr) slog.Handler { return h }
func (h *syncSlogHandler) WithGroup(string) slog.Handler      { return h }
func (h *syncSlogHandler) snapshot() []slog.Record {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]slog.Record(nil), h.records...)
}

// newDropTestManager builds a manager whose logger records into h; the log
// pump under test is driven directly, so no driver or metrics clock is wired.
func newDropTestManager(t *testing.T, h *syncSlogHandler) *Manager {
	t.Helper()
	m := New(map[string]execution.ExecutionDriver{}, t.TempDir(), regionfsck.Checker{},
		func(context.Context, string, string, string) (execution.ServerControl, error) {
			return nil, fmt.Errorf("test: no rcon control configured")
		}).
		WithLogger(slog.New(h))
	closeWithTest(t, m)
	return m
}

// assertOneDropWarn asserts h captured exactly one WARN carrying the server id
// and the aggregated drop count.
func assertOneDropWarn(t *testing.T, h *syncSlogHandler, serverID string, count int) {
	t.Helper()
	records := h.snapshot()
	if len(records) != 1 {
		t.Fatalf("got %d log records, want exactly 1 aggregated summary; records = %+v", len(records), records)
	}
	r := records[0]
	if r.Level != slog.LevelWarn {
		t.Fatalf("summary level = %v, want Warn", r.Level)
	}
	foundID, foundCount := false, false
	r.Attrs(func(a slog.Attr) bool {
		switch a.Key {
		case "server_id":
			foundID = a.Value.String() == serverID
		case "count":
			foundCount = a.Value.Kind() == slog.KindInt64 && a.Value.Int64() == int64(count)
		}
		return true
	})
	if !foundID || !foundCount {
		t.Fatalf("summary attrs missing server_id=%q or count=%d: %+v", serverID, count, r)
	}
}

// While the merged log sink is full, the manager-level log pump counts drops
// silently, and when the instance's stream ends it emits exactly one aggregated
// WARN carrying the count — not one WARN per dropped line, which flooded the
// worker's own log during control-plane outages (issue #1716). With the sink
// still full, no in-band marker is queued: the marker is best-effort and never
// displaces a real line.
func TestLogPumpAggregatesDropsIntoOneSummaryOnExit(t *testing.T) {
	h := &syncSlogHandler{}
	m := newDropTestManager(t, h)

	src := fakeLogSource{ch: make(chan execution.LogEvent)}
	done := make(chan struct{})
	go func() {
		m.logPump(s1, src)
		close(done)
	}()

	// Fill the sink to capacity; nothing drains it (the control plane is "down").
	fill := cap(m.Logs())
	for i := 0; i < fill; i++ {
		src.ch <- execution.LogEvent{ServerID: s1, Line: fmt.Sprintf("line-%d", i), Stream: execution.LogStreamStdout}
	}
	waitFor(t, func() bool { return len(m.Logs()) == fill })

	// Three more lines arrive against the full sink; every one is dropped.
	for i := 0; i < 3; i++ {
		src.ch <- execution.LogEvent{ServerID: s1, Line: "overflow", Stream: execution.LogStreamStdout}
	}

	// Terminal state: the stream ends and the pump flushes its drop count.
	close(src.ch)
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("log pump did not exit after its source closed")
	}

	assertOneDropWarn(t, h, s1, 3)

	// The sink still holds exactly the fill lines: dropped lines are gone and no
	// marker was forced into a full sink.
	for i := 0; i < fill; i++ {
		ev := <-m.Logs()
		if strings.HasPrefix(ev.Line, "[mcsd]") {
			t.Fatalf("unexpected marker in a full sink: %q", ev.Line)
		}
	}
	select {
	case ev := <-m.Logs():
		t.Fatalf("sink held more than the fill lines: %+v", ev)
	default:
	}
}

// When the sink drains and a line next gets through (the control-plane stream
// recovered), the pump reports the accumulated drops exactly once: one WARN on
// the worker's own logger and one in-band "[mcsd] dropped ..." marker on the
// merged stream so downstream log viewers learn about the gap (issue #1716).
func TestLogPumpReportsDropsOnceOnRecovery(t *testing.T) {
	h := &syncSlogHandler{}
	m := newDropTestManager(t, h)

	src := fakeLogSource{ch: make(chan execution.LogEvent)}
	defer close(src.ch)
	go m.logPump(s1, src)

	pushed := 0
	push := func(line string) {
		src.ch <- execution.LogEvent{ServerID: s1, Line: line, Stream: execution.LogStreamStdout}
		pushed++
	}

	fill := cap(m.Logs())
	for i := 0; i < fill; i++ {
		push("fill")
	}
	waitFor(t, func() bool { return len(m.Logs()) == fill })

	// Overflow while nothing drains. Once over-3's send returns, over-1 and
	// over-2 have definitively been attempted and dropped; over-3's attempt may
	// still be in flight.
	push("over-1")
	push("over-2")
	push("over-3")

	// Recovery: drain three slots, then push one more line. At most one pending
	// attempt (over-3's) can claim a freed slot, so the recovery line always
	// finds room — and at least one slot stays free for the marker after it.
	delivered := 0
	for i := 0; i < 3; i++ {
		<-m.Logs()
		delivered++
	}
	push("recovery")

	// Read until the marker appears. Depending on whether over-3's in-flight
	// attempt claimed a freed slot, the flush fires on over-3 (marker before the
	// recovery line) or on the recovery line (marker after it) — the invariant
	// is the count, not the position.
	var marker session.LogEvent
	timeout := time.After(2 * time.Second)
	for marker.Line == "" {
		select {
		case ev := <-m.Logs():
			if strings.HasPrefix(ev.Line, "[mcsd] dropped") {
				marker = ev
			} else {
				delivered++
			}
		case <-timeout:
			t.Fatal("no drop marker observed on the merged stream after recovery")
		}
	}
	if marker.ServerID != s1 || marker.Stream != session.LogStreamStderr {
		t.Fatalf("marker event = %+v, want server s1 on stderr", marker)
	}
	var dropped int
	if _, err := fmt.Sscanf(marker.Line, "[mcsd] dropped %d earlier log line(s); control-plane log stream backlogged", &dropped); err != nil {
		t.Fatalf("marker line = %q, want the dropped-count format: %v", marker.Line, err)
	}
	if dropped < 2 {
		t.Fatalf("marker count = %d, want at least 2 (over-1 and over-2 can never land)", dropped)
	}

	// Every pushed line is either delivered or aggregated into the one summary:
	// the remaining delivered lines arrive, no second marker ever does.
	for delivered < pushed-dropped {
		select {
		case ev := <-m.Logs():
			if strings.HasPrefix(ev.Line, "[mcsd] dropped") {
				t.Fatalf("second marker for a single congestion episode: %q", ev.Line)
			}
			delivered++
		case <-timeout:
			t.Fatalf("delivered %d of %d non-dropped lines before timeout", delivered, pushed-dropped)
		}
	}
	select {
	case ev := <-m.Logs():
		t.Fatalf("unexpected extra event: %+v", ev)
	default:
	}
	assertOneDropWarn(t, h, s1, dropped)
}

// tickAndSettle fires one metrics tick and waits until the pump has finished
// the iteration — sampled, attempted the send — and re-parked in its select,
// observed as a new After registration on the fake clock. It makes the drop
// tests deterministic: once it returns, the tick's send-or-drop has definitely
// happened.
func tickAndSettle(t *testing.T, clk *fakeClock) {
	t.Helper()
	waitFor(t, func() bool {
		clk.mu.Lock()
		defer clk.mu.Unlock()
		return len(clk.chs) > 0
	})
	clk.mu.Lock()
	before := clk.registers
	clk.mu.Unlock()
	clk.tick()
	waitFor(t, func() bool {
		clk.mu.Lock()
		defer clk.mu.Unlock()
		return clk.registers > before
	})
}

// While the merged metrics sink is full, the metrics pump counts drops
// silently, and when the instance terminates it emits exactly one aggregated
// WARN carrying the count — not one WARN per dropped sample, the same per-drop
// pattern issue #1716 removed from the log pump (issue #1783).
func TestMetricsPumpAggregatesDropsIntoOneSummaryOnExit(t *testing.T) {
	h := &syncSlogHandler{}
	clk := &fakeClock{}
	m := newDropTestManager(t, h).WithMetrics(clk, time.Hour)

	done := make(chan struct{})
	exited := make(chan struct{})
	go func() {
		m.metricsPump(s1, newRichInstance(s1), done)
		close(exited)
	}()

	// Fill the sink to capacity; nothing drains it (the control plane is "down").
	fill := cap(m.Metrics())
	for i := 0; i < fill; i++ {
		tickAndSettle(t, clk)
	}
	if got := len(m.Metrics()); got != fill {
		t.Fatalf("sink holds %d samples after %d ticks, want full (%d)", got, fill, fill)
	}

	// Three more ticks against the full sink; every sample is dropped.
	for i := 0; i < 3; i++ {
		tickAndSettle(t, clk)
	}

	// Terminal state: done closes and the pump flushes its drop count.
	close(done)
	select {
	case <-exited:
	case <-time.After(2 * time.Second):
		t.Fatal("metrics pump did not exit after done closed")
	}

	assertOneDropWarn(t, h, s1, 3)

	// The sink still holds exactly the fill samples: dropped samples are gone
	// and nothing was forced into a full sink.
	if got := len(m.Metrics()); got != fill {
		t.Fatalf("sink holds %d samples, want exactly %d", got, fill)
	}
}

// When the sink drains and a sample next gets through (the control-plane
// stream recovered), the pump reports the accumulated drops exactly once and
// resets: later successful sends — and the eventual exit — report nothing
// more (issue #1783).
func TestMetricsPumpReportsDropsOnceOnRecovery(t *testing.T) {
	h := &syncSlogHandler{}
	clk := &fakeClock{}
	m := newDropTestManager(t, h).WithMetrics(clk, time.Hour)

	done := make(chan struct{})
	exited := make(chan struct{})
	go func() {
		m.metricsPump(s1, newRichInstance(s1), done)
		close(exited)
	}()

	fill := cap(m.Metrics())
	for i := 0; i < fill; i++ {
		tickAndSettle(t, clk)
	}
	for i := 0; i < 3; i++ {
		tickAndSettle(t, clk)
	}

	// Congestion is ongoing: nothing has been reported yet.
	if records := h.snapshot(); len(records) != 0 {
		t.Fatalf("got %d log records while the sink is still full, want none: %+v", len(records), records)
	}

	// Recovery: one slot frees, the next sample gets through, and the pump
	// flushes the accumulated count.
	<-m.Metrics()
	tickAndSettle(t, clk)
	assertOneDropWarn(t, h, s1, 3)

	// The episode is over: a later successful send and the pump's exit add no
	// second summary.
	<-m.Metrics()
	tickAndSettle(t, clk)
	close(done)
	select {
	case <-exited:
	case <-time.After(2 * time.Second):
		t.Fatal("metrics pump did not exit after done closed")
	}
	assertOneDropWarn(t, h, s1, 3)
}
