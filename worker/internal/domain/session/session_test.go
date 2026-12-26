package session

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

func testCaps() Capabilities {
	return Capabilities{
		WorkerID:      "worker-1",
		WorkerVersion: "test",
		Drivers:       []string{"container"},
		MaxServers:    0,
	}
}

func acceptedAck() RegisterAck {
	return RegisterAck{HeartbeatInterval: 5 * time.Second}
}

// waitFor polls cond until true or the deadline, keeping the fake-clock tests
// free of real sleeps in the assertion path.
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

func TestRegisterPrecedesHeartbeat(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	r := NewRunner(dialer, testCaps(), clock, discardLogger())

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// The runner must register and arm the heartbeat timer before any beat.
	waitFor(t, func() bool {
		transport.mu.Lock()
		defer transport.mu.Unlock()
		return transport.registers == 1
	})
	var timer *fakeTimer
	waitFor(t, func() bool {
		timer = clock.firstTimer()
		return timer != nil
	})
	if transport.heartbeatCount() != 0 {
		t.Fatalf("heartbeat sent before timer fired: %d", transport.heartbeatCount())
	}

	// Fire the heartbeat timer once.
	timer.fire()
	waitFor(t, func() bool { return transport.heartbeatCount() == 1 })

	cancel()
	<-done
}

func TestHeartbeatCadence(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	r := NewRunner(dialer, testCaps(), clock, discardLogger())

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	var timer *fakeTimer
	waitFor(t, func() bool {
		timer = clock.firstTimer()
		return timer != nil
	})
	for beat := 1; beat <= 3; beat++ {
		timer.fire()
		want := beat
		waitFor(t, func() bool { return transport.heartbeatCount() == want })
	}

	cancel()
	<-done
}

// With a steady stream of inbound events arriving at sub-interval spacing across
// several intervals, the runner must still send a heartbeat at every interval
// boundary, or the API marks the Worker offline. The heartbeat deadline must be
// a persistent timer, reset only after a beat is sent, so its cadence is
// independent of event traffic.
func TestHeartbeatNotStarvedByEventTraffic(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{Success: true})
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// Wait for the runner to arm its heartbeat timer.
	var timer *fakeTimer
	waitFor(t, func() bool {
		timer = clock.firstTimer()
		return timer != nil
	})

	for beat := 1; beat <= 3; beat++ {
		// Deliver a burst of events at sub-interval spacing and confirm each is
		// processed, so the select keeps choosing event cases between beats.
		handler.logs <- LogEvent{}
		handler.metrics <- MetricsEvent{}
		handler.events <- StatusEvent{}
		want := beat
		waitFor(t, func() bool { return len(transport.logLinesCopy()) == want })
		waitFor(t, func() bool { return len(transport.metricsCopy()) == want })
		waitFor(t, func() bool { return len(transport.statusesCopy()) == want })

		// The interval boundary elapses: the persistent heartbeat timer fires.
		timer.fire()
		waitFor(t, func() bool { return transport.heartbeatCount() == want })
	}

	cancel()
	<-done
}

func TestTerminalErrorDoesNotReconnect(t *testing.T) {
	// The adapter wraps a non-retryable connection failure (e.g. the API aborts
	// the stream with UNAUTHENTICATED) as ErrTerminal; the run loop must stop.
	transport := newFakeTransport(RegisterAck{})
	transport.ackErr = fmt.Errorf("recv ack: %w", ErrTerminal)
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	r := NewRunner(dialer, testCaps(), clock, discardLogger())

	err := r.Run(context.Background())
	if !errors.Is(err, ErrTerminal) {
		t.Fatalf("Run() error = %v, want ErrTerminal", err)
	}
	if dialer.dialCount() != 1 {
		t.Errorf("dialed %d times, want exactly 1 (no reconnect on terminal error)", dialer.dialCount())
	}
}

func TestReconnectReRegisters(t *testing.T) {
	first := newFakeTransport(acceptedAck())
	second := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{first, second}}
	clock := newFakeClock()
	// Deterministic, zero jitter so the backoff timer fires immediately.
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithRandFloat(func() float64 { return 0 }))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// First connection registers.
	waitFor(t, func() bool {
		first.mu.Lock()
		defer first.mu.Unlock()
		return first.registers == 1
	})

	// Drop the first stream: closing commands makes RecvCommand return the
	// stream-closed error, ending serve and triggering a reconnect.
	close(first.commands)

	// Keep firing the pending backoff timer until the second connection
	// re-registers from scratch (CONTROL_PLANE.md Section 4.4).
	waitFor(t, func() bool {
		clock.fireNext()
		second.mu.Lock()
		defer second.mu.Unlock()
		return second.registers == 1
	})
	if dialer.dialCount() != 2 {
		t.Errorf("dialCount = %d, want 2", dialer.dialCount())
	}

	cancel()
	<-done
}

// A command the Worker does not handle is answered with the canned
// "unsupported" result (CommandErrorInternal) correlated to its id and never
// reaches a handler. The empty-ServerID guard only applies to handled kinds, so
// an orphan command of an unknown (or empty) Kind stays unsupported too.
func TestUnsupportedCommandIsAcknowledged(t *testing.T) {
	tests := []struct {
		name        string
		withHandler bool
		cmd         Command
	}{
		{"handled kind without a handler", false, Command{CommandID: "cmd-7", ServerID: "srv-1", Kind: "StartServer"}},
		// An unset/unknown command oneof (empty Kind) must stay unsupported even
		// with a handler wired.
		{"empty kind with a handler", true, Command{CommandID: "cmd-2", ServerID: "srv-1", Kind: ""}},
		{"orphan with empty kind", true, Command{CommandID: "empty", ServerID: "", Kind: ""}},
		{"orphan with unknown fleet kind", true, Command{CommandID: "fleet", ServerID: "", Kind: "SomeFutureFleetCommand"}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			transport := newFakeTransport(acceptedAck())
			dialer := &fakeDialer{transports: []*fakeTransport{transport}}
			clock := newFakeClock()
			handler := newFakeHandler(CommandResult{Success: true})
			var opts []Option
			if tc.withHandler {
				opts = append(opts, WithCommandHandler(handler))
			}
			r := NewRunner(dialer, testCaps(), clock, discardLogger(), opts...)

			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			done := make(chan struct{})
			go func() { _ = r.Run(ctx); close(done) }()

			transport.commands <- tc.cmd

			waitFor(t, func() bool { return len(transport.resultsCopy()) == 1 })
			got := transport.resultsCopy()[0]
			if got.CommandID != tc.cmd.CommandID {
				t.Errorf("result CommandID = %q, want %q (correlation)", got.CommandID, tc.cmd.CommandID)
			}
			if got.Success {
				t.Error("result Success = true, want false (unsupported)")
			}
			if got.ErrorCode != CommandErrorInternal {
				t.Errorf("result ErrorCode = %v, want CommandErrorInternal", got.ErrorCode)
			}
			if got.ErrorMessage == "" {
				t.Error("result ErrorMessage empty, want an explanation")
			}
			if n := len(handler.handledCopy()); n != 0 {
				t.Errorf("handler invoked %d times, want 0", n)
			}

			cancel()
			<-done
		})
	}
}

func TestLifecycleCommandDispatchedToHandler(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{Success: true, Output: "ok"})
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	transport.commands <- Command{CommandID: "cmd-1", ServerID: "srv-1", Kind: "StartServer"}

	waitFor(t, func() bool { return len(handler.handledCopy()) == 1 })
	waitFor(t, func() bool { return len(transport.resultsCopy()) == 1 })

	got := transport.resultsCopy()[0]
	if got.CommandID != "cmd-1" || !got.Success || got.Output != "ok" {
		t.Fatalf("dispatched result = %+v, want success cmd-1 output ok", got)
	}

	cancel()
	<-done
}

// recordAttr returns the value of the named attribute on a slog.Record as a
// string (via its Value), or "" if absent.
func recordAttr(rec slog.Record, key string) (string, bool) {
	var val string
	var found bool
	rec.Attrs(func(a slog.Attr) bool {
		if a.Key == key {
			val = a.Value.String()
			found = true
			return false
		}
		return true
	})
	return val, found
}

// TestFailedCommandLogsErrorCodeNameInJSON renders the line as the default log
// format does: slog's JSON handler calls no String method.
func TestFailedCommandLogsErrorCodeNameInJSON(t *testing.T) {
	var buf bytes.Buffer
	handler := newFakeHandler(CommandResult{ErrorCode: CommandErrorUnavailable})
	r := NewRunner(&fakeDialer{}, testCaps(), newFakeClock(), slog.New(slog.NewJSONHandler(&buf, nil)),
		WithCommandHandler(handler))

	r.handle(context.Background(), Command{CommandID: "cmd-9", ServerID: "srv-1", Kind: "StartServer"})

	if !strings.Contains(buf.String(), `"error_code":"unavailable"`) {
		t.Errorf("log line = %s, want error_code \"unavailable\"", buf.String())
	}
}

func TestFailedCommandResultIsLogged(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	logger, capture := captureLogger()
	handler := newFakeHandler(CommandResult{
		Success:      false,
		ErrorCode:    CommandErrorInvalidState,
		ErrorMessage: "instance already running",
	})
	r := NewRunner(dialer, testCaps(), clock, logger, WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	transport.commands <- Command{CommandID: "cmd-9", ServerID: "srv-1", Kind: "StartServer"}

	waitFor(t, func() bool { return len(capture.recordsAtLevel(slog.LevelWarn)) == 1 })
	rec := capture.recordsAtLevel(slog.LevelWarn)[0]

	if got, _ := recordAttr(rec, "command_id"); got != "cmd-9" {
		t.Errorf("warn command_id = %q, want cmd-9", got)
	}
	if got, _ := recordAttr(rec, "server_id"); got != "srv-1" {
		t.Errorf("warn server_id = %q, want srv-1", got)
	}
	if got, _ := recordAttr(rec, "kind"); got != "StartServer" {
		t.Errorf("warn kind = %q, want StartServer", got)
	}
	if got, _ := recordAttr(rec, "error_code"); got != CommandErrorInvalidState.String() {
		t.Errorf("warn error_code = %q, want %q", got, CommandErrorInvalidState.String())
	}
	if got, _ := recordAttr(rec, "error_message"); got != "instance already running" {
		t.Errorf("warn error_message = %q, want %q", got, "instance already running")
	}

	cancel()
	<-done
}

// A handler's error text can quote caller-controlled input (a path, a daemon
// error), so the WARN caps what it logs. The result sent to the API
// keeps the full text: only the log line is bounded.
func TestFailedCommandLogCapsTheErrorMessage(t *testing.T) {
	atCap := strings.Repeat("a", maxLoggedErrorMessageBytes)
	// "é" is two bytes, so the cap falls inside the last rune and must back off
	// to a rune boundary rather than log half of it.
	multibyte := strings.Repeat("a", maxLoggedErrorMessageBytes-1) + "é" + "tail"
	for _, tc := range []struct {
		name, message, want string
	}{
		{"at the cap", atCap, atCap},
		{"over the cap", atCap + "b", atCap + loggedErrorMessageTruncationMarker},
		{
			"over the cap inside a rune",
			multibyte,
			strings.Repeat("a", maxLoggedErrorMessageBytes-1) + loggedErrorMessageTruncationMarker,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			transport := newFakeTransport(acceptedAck())
			dialer := &fakeDialer{transports: []*fakeTransport{transport}}
			logger, capture := captureLogger()
			handler := newFakeHandler(CommandResult{
				Success:      false,
				ErrorCode:    CommandErrorInternal,
				ErrorMessage: tc.message,
			})
			r := NewRunner(dialer, testCaps(), newFakeClock(), logger, WithCommandHandler(handler))

			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			done := make(chan struct{})
			go func() { _ = r.Run(ctx); close(done) }()

			transport.commands <- Command{CommandID: "cmd-9", ServerID: "srv-1", Kind: "ServerCommand"}

			waitFor(t, func() bool { return len(capture.recordsAtLevel(slog.LevelWarn)) == 1 })
			rec := capture.recordsAtLevel(slog.LevelWarn)[0]
			if got, _ := recordAttr(rec, "error_message"); got != tc.want {
				t.Errorf("warn error_message is %d bytes, want %d (cap %d + marker)",
					len(got), len(tc.want), maxLoggedErrorMessageBytes)
			}
			waitFor(t, func() bool { return len(transport.resultsCopy()) == 1 })
			if got := transport.resultsCopy()[0].ErrorMessage; got != tc.message {
				t.Errorf("result ErrorMessage is %d bytes, want the full %d", len(got), len(tc.message))
			}

			cancel()
			<-done
		})
	}
}

func TestSuccessfulCommandResultIsNotWarnLogged(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	logger, capture := captureLogger()
	handler := newFakeHandler(CommandResult{Success: true, Output: "ok"})
	r := NewRunner(dialer, testCaps(), clock, logger, WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	transport.commands <- Command{CommandID: "cmd-1", ServerID: "srv-1", Kind: "StartServer"}

	waitFor(t, func() bool { return len(transport.resultsCopy()) == 1 })
	if n := len(capture.recordsAtLevel(slog.LevelWarn)); n != 0 {
		t.Errorf("warn records = %d, want 0 for a successful command", n)
	}

	cancel()
	<-done
}

// releasedFailure answers its command with a failure once the test releases it,
// whether or not the session is still alive by then, as a snapshot whose work
// outlives the session's end does.
type releasedFailure struct {
	entered chan struct{}
	release chan struct{}
	message string
}

func (h *releasedFailure) Handle(_ context.Context, cmd Command) CommandResult {
	close(h.entered)
	<-h.release
	return CommandResult{CommandID: cmd.CommandID, ErrorCode: CommandErrorTransferFailed, ErrorMessage: h.message}
}

func (h *releasedFailure) Events() <-chan StatusEvent   { return nil }
func (h *releasedFailure) Logs() <-chan LogEvent        { return nil }
func (h *releasedFailure) Metrics() <-chan MetricsEvent { return nil }

// recordsWithMessage returns the captured records at level whose message is msg.
func recordsWithMessage(capture *captureHandler, level slog.Level, msg string) []slog.Record {
	var out []slog.Record
	for _, rec := range capture.recordsAtLevel(level) {
		if rec.Message == msg {
			out = append(out, rec)
		}
	}
	return out
}

// A failure its session can still deliver is logged at WARN. One that comes back
// after the session ended reaches no one, so it is logged at INFO, with its kind
// and capped message: teardown is what failed it, and a WARN per in-flight command
// would alarm on every stream drop and shutdown.
func TestAFailedResultIsLoggedAtInfoOnceItsSessionHasEnded(t *testing.T) {
	const failedMsg = "command failed"
	const undeliveredMsg = "command result not delivered: its session ended before the command finished"
	message := strings.Repeat("a", maxLoggedErrorMessageBytes) + "b"
	capped := strings.Repeat("a", maxLoggedErrorMessageBytes) + loggedErrorMessageTruncationMarker
	for _, tc := range []struct {
		name         string
		sessionEnded bool
	}{
		{"delivered", false},
		{"after the session ended", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			transport := newFakeTransport(acceptedAck())
			dialer := &fakeDialer{transports: []*fakeTransport{transport}}
			logger, capture := captureLogger()
			handler := &releasedFailure{entered: make(chan struct{}), release: make(chan struct{}), message: message}
			r := NewRunner(dialer, testCaps(), newFakeClock(), logger, WithCommandHandler(handler))

			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			done := make(chan struct{})
			go func() { _ = r.Run(ctx); close(done) }()

			transport.commands <- Command{CommandID: "cmd-9", ServerID: "srv-1", Kind: "SnapshotTrigger"}
			<-handler.entered
			if tc.sessionEnded {
				cancel()
				<-done
			}
			close(handler.release)

			want, other := failedMsg, undeliveredMsg
			level, otherLevel := slog.LevelWarn, slog.LevelInfo
			if tc.sessionEnded {
				want, other = undeliveredMsg, failedMsg
				level, otherLevel = slog.LevelInfo, slog.LevelWarn
			}
			waitFor(t, func() bool { return len(recordsWithMessage(capture, level, want)) == 1 })
			rec := recordsWithMessage(capture, level, want)[0]
			for key, value := range map[string]string{
				"command_id":    "cmd-9",
				"server_id":     "srv-1",
				"kind":          "SnapshotTrigger",
				"error_code":    CommandErrorTransferFailed.String(),
				"error_message": capped,
			} {
				if got, _ := recordAttr(rec, key); got != value {
					t.Errorf("%s %q: %s is %d bytes %.20q, want %d bytes %.20q", rec.Level, want, key, len(got), got, len(value), value)
				}
			}
			if !tc.sessionEnded {
				waitFor(t, func() bool { return len(transport.resultsCopy()) == 1 })
				cancel()
				<-done
			}
			if n := len(recordsWithMessage(capture, otherLevel, other)); n != 0 {
				t.Errorf("%d %s %q records, want none", n, otherLevel, other)
			}
		})
	}
}

// gatedStatusTransport parks the serve loop in SendStatusChange until the test
// releases it, whatever the session's context says by then, as a send already
// under way when the session ends.
type gatedStatusTransport struct {
	*fakeTransport
	entered chan struct{}
	release chan struct{}
}

func (t *gatedStatusTransport) SendStatusChange(ctx context.Context, event StatusEvent) error {
	close(t.entered)
	<-t.release
	return t.fakeTransport.SendStatusChange(ctx, event)
}

// gatedDialer hands out its one gated transport.
type gatedDialer struct{ transport *gatedStatusTransport }

func (d gatedDialer) Dial(context.Context) (Transport, error) { return d.transport, nil }

// A result still waiting for the sender when Run is cancelled is never sent.
// The API failed that command with the rest of the session's
// in-flight commands, and a final snapshot the shutdown cancelled answers
// TRANSFER_FAILED, which would release the server the API holds for it. The
// serve loop picks at random among its ready cases, so each round runs a fresh
// Runner: a loop that can pick the result does so within a few rounds.
func TestServeSendsNoResultOnceItsSessionHasEnded(t *testing.T) {
	for round := range 100 {
		transport := &gatedStatusTransport{
			fakeTransport: newFakeTransport(acceptedAck()),
			entered:       make(chan struct{}),
			release:       make(chan struct{}),
		}
		handler := newFakeHandler(CommandResult{Success: true})
		r := NewRunner(gatedDialer{transport}, testCaps(), newFakeClock(), discardLogger(), WithCommandHandler(handler))

		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan struct{})
		go func() { _ = r.Run(ctx); close(done) }()

		// The sender is busy, so the quick command's lane queues its result and
		// exits.
		handler.events <- StatusEvent{ServerID: "srv-1", State: "running"}
		<-transport.entered
		transport.commands <- Command{CommandID: "cmd-1", ServerID: "srv-1", Kind: "ServerCommand"}
		waitFor(t, func() bool { return len(handler.handledCopy()) == 1 && r.laneCount() == 0 })

		cancel()
		close(transport.release)
		<-done
		if results := transport.resultsCopy(); len(results) != 0 {
			t.Fatalf("round %d: sent %+v after the session ended, want nothing", round, results)
		}
	}
}

func TestFileCommandDispatchedToHandler(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{Success: true, FileContent: []byte("data")})
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// ReadFile reaches the handler and its bytes ride the result
	// (ARCHITECTURE.md Section 7.2).
	transport.commands <- Command{CommandID: "cmd-3", ServerID: "srv-1", Kind: "ReadFile", Path: "server.properties"}

	waitFor(t, func() bool { return len(handler.handledCopy()) == 1 })
	waitFor(t, func() bool { return len(transport.resultsCopy()) == 1 })

	got := transport.resultsCopy()[0]
	if got.CommandID != "cmd-3" || !got.Success || string(got.FileContent) != "data" {
		t.Fatalf("dispatched result = %+v, want success cmd-3 content data", got)
	}

	cancel()
	<-done
}

func TestListFilesDispatchedToHandler(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{Success: true, FileListing: &FileListing{}})
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// ListFiles must reach the handler rather than be answered with the canned
	// "unsupported" result.
	transport.commands <- Command{CommandID: "cmd-4", ServerID: "srv-1", Kind: "ListFiles", Path: "."}

	waitFor(t, func() bool { return len(handler.handledCopy()) == 1 })
	waitFor(t, func() bool { return len(transport.resultsCopy()) == 1 })

	got := transport.resultsCopy()[0]
	if got.CommandID != "cmd-4" || !got.Success {
		t.Fatalf("dispatched result = %+v, want success cmd-4", got)
	}

	cancel()
	<-done
}

// blockingHandler blocks SnapshotTrigger on a release channel so a test can hold
// one in flight while sending another command; all other commands return at once.
type blockingHandler struct {
	mu          sync.Mutex
	handled     []Command
	releaseSnap chan struct{}
	events      chan StatusEvent
}

func newBlockingHandler() *blockingHandler {
	return &blockingHandler{releaseSnap: make(chan struct{}), events: make(chan StatusEvent)}
}

func (h *blockingHandler) Handle(ctx context.Context, cmd Command) CommandResult {
	if cmd.Kind == "SnapshotTrigger" {
		select {
		case <-h.releaseSnap:
		case <-ctx.Done():
		}
	}
	h.mu.Lock()
	h.handled = append(h.handled, cmd)
	h.mu.Unlock()
	return CommandResult{CommandID: cmd.CommandID, Success: true}
}

func (h *blockingHandler) Events() <-chan StatusEvent   { return h.events }
func (h *blockingHandler) Logs() <-chan LogEvent        { return nil }
func (h *blockingHandler) Metrics() <-chan MetricsEvent { return nil }

// A slow snapshot for one server must not block a fast command (e.g. a stop of
// another server) — the long-running transfer runs off the serial receive loop.
func TestSlowSnapshotDoesNotBlockOtherCommands(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newBlockingHandler()
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// A snapshot that blocks, then a stop for a different server.
	transport.commands <- Command{CommandID: "snap", ServerID: "s1", Kind: "SnapshotTrigger"}
	transport.commands <- Command{CommandID: "stop", ServerID: "s2", Kind: "StopServer"}

	// The stop must complete and answer while the snapshot is still blocked.
	waitFor(t, func() bool {
		for _, r := range transport.resultsCopy() {
			if r.CommandID == "stop" && r.Success {
				return true
			}
		}
		return false
	})

	// The snapshot has not answered yet (still blocked).
	for _, r := range transport.resultsCopy() {
		if r.CommandID == "snap" {
			t.Fatal("snapshot answered before release; it did not block as set up")
		}
	}

	// Release the snapshot; it now completes too.
	close(handler.releaseSnap)
	waitFor(t, func() bool {
		for _, r := range transport.resultsCopy() {
			if r.CommandID == "snap" && r.Success {
				return true
			}
		}
		return false
	})

	cancel()
	<-done
}

// laneHandler blocks any command (regardless of kind) whose ServerID matches
// blockServer until released, and records the order in which it handles each
// command per server. It models a slow graceful Stop on one server.
type laneHandler struct {
	mu          sync.Mutex
	handled     []Command
	blockServer string
	release     chan struct{}
}

func newLaneHandler(blockServer string) *laneHandler {
	return &laneHandler{blockServer: blockServer, release: make(chan struct{})}
}

func (h *laneHandler) Handle(ctx context.Context, cmd Command) CommandResult {
	if cmd.ServerID == h.blockServer {
		select {
		case <-h.release:
		case <-ctx.Done():
		}
	}
	h.mu.Lock()
	h.handled = append(h.handled, cmd)
	h.mu.Unlock()
	return CommandResult{CommandID: cmd.CommandID, Success: true}
}

func (h *laneHandler) Events() <-chan StatusEvent   { return nil }
func (h *laneHandler) Logs() <-chan LogEvent        { return nil }
func (h *laneHandler) Metrics() <-chan MetricsEvent { return nil }

func (h *laneHandler) handledIDs() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	ids := make([]string, len(h.handled))
	for i, c := range h.handled {
		ids[i] = c.CommandID
	}
	return ids
}

// A slow graceful Stop on s1 must not delay a command for a different server s2:
// per-server lanes run concurrently across servers.
func TestSlowStopDoesNotBlockOtherServer(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newLaneHandler("s1")
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// A slow stop on s1, then a stop for a different server s2.
	transport.commands <- Command{CommandID: "stop-s1", ServerID: "s1", Kind: "StopServer"}
	transport.commands <- Command{CommandID: "stop-s2", ServerID: "s2", Kind: "StopServer"}

	// s2 must complete while s1 is still blocked.
	waitFor(t, func() bool {
		for _, res := range transport.resultsCopy() {
			if res.CommandID == "stop-s2" && res.Success {
				return true
			}
		}
		return false
	})

	for _, res := range transport.resultsCopy() {
		if res.CommandID == "stop-s1" {
			t.Fatal("s1 stop answered before release; lanes did not run concurrently")
		}
	}

	close(handler.release)
	waitFor(t, func() bool {
		for _, res := range transport.resultsCopy() {
			if res.CommandID == "stop-s1" && res.Success {
				return true
			}
		}
		return false
	})

	cancel()
	<-done
}

// Commands for the SAME server stay strictly ordered even under a burst: a lane
// executes its server's commands serially in arrival order.
func TestSameServerCommandsStayOrdered(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	// Block nothing; we only care about handling order.
	handler := newLaneHandler("")
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	const n = 20
	want := make([]string, n)
	for i := 0; i < n; i++ {
		id := fmt.Sprintf("c%02d", i)
		want[i] = id
		transport.commands <- Command{CommandID: id, ServerID: "s1", Kind: "ServerCommand", Line: id}
	}

	waitFor(t, func() bool { return len(handler.handledIDs()) == n })

	got := handler.handledIDs()
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("same-server handling order = %v, want %v", got, want)
		}
	}

	cancel()
	<-done
}

// After a server's lane goes idle, its goroutine and map entry are torn down so
// an ever-growing roster of servers does not leak goroutines.
func TestIdleLaneIsTornDown(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newLaneHandler("")
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	transport.commands <- Command{CommandID: "c1", ServerID: "s1", Kind: "ServerCommand"}
	waitFor(t, func() bool { return len(transport.resultsCopy()) == 1 })

	// Once the command is answered the lane should drain and remove itself.
	waitFor(t, func() bool { return r.laneCount() == 0 })

	cancel()
	<-done
}

// gateHandler blocks every command whose Kind is in slowKinds until released,
// recording handling order. Commands whose Kind is not slow (e.g. ServerCommand)
// return immediately. It models long-running lane work (hydrate/stop) saturating
// the concurrency cap while an instant ServerCommand wants to run. When detached
// is true, slow commands block only on release (ignoring ctx cancellation),
// modeling a ctx-detached stop that outlives its stream.
type gateHandler struct {
	mu        sync.Mutex
	handled   []Command
	inflight  int
	slowKinds map[string]bool
	release   chan struct{}
	detached  bool
}

func newGateHandler(slowKinds ...string) *gateHandler {
	set := make(map[string]bool, len(slowKinds))
	for _, k := range slowKinds {
		set[k] = true
	}
	return &gateHandler{slowKinds: set, release: make(chan struct{})}
}

func (h *gateHandler) Handle(ctx context.Context, cmd Command) CommandResult {
	if h.slowKinds[cmd.Kind] {
		h.mu.Lock()
		h.inflight++
		h.mu.Unlock()
		if h.detached {
			<-h.release
		} else {
			select {
			case <-h.release:
			case <-ctx.Done():
			}
		}
	}
	h.mu.Lock()
	h.handled = append(h.handled, cmd)
	h.mu.Unlock()
	return CommandResult{CommandID: cmd.CommandID, Success: true}
}

func (h *gateHandler) inflightCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.inflight
}

func (h *gateHandler) Events() <-chan StatusEvent   { return nil }
func (h *gateHandler) Logs() <-chan LogEvent        { return nil }
func (h *gateHandler) Metrics() <-chan MetricsEvent { return nil }

// A burst of slow long-running ops on maxConcurrentLanes distinct servers
// saturates the global concurrency cap. An instant ServerCommand for a further,
// otherwise-idle server must still complete promptly — the quick-command bypass
// lets it skip the cap. Without the bypass it blocks on a lane slot
// and this test times out.
func TestQuickCommandBypassesSaturatedCap(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newGateHandler("HydrateTrigger")
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// Saturate the cap with one slow hydrate per distinct server.
	for i := 0; i < maxConcurrentLanes; i++ {
		id := fmt.Sprintf("slow-%d", i)
		transport.commands <- Command{CommandID: id, ServerID: id, Kind: "HydrateTrigger"}
	}

	// Wait until all slow ops are actually in-flight (each holding a cap slot)
	// before issuing the quick command, so the cap is genuinely saturated.
	waitFor(t, func() bool { return handler.inflightCount() == maxConcurrentLanes })

	// An instant ServerCommand for a different, idle server must still complete
	// while all slow lanes hold the cap.
	transport.commands <- Command{CommandID: "quick", ServerID: "quick-server", Kind: "ServerCommand"}

	waitFor(t, func() bool {
		for _, res := range transport.resultsCopy() {
			if res.CommandID == "quick" && res.Success {
				return true
			}
		}
		return false
	})

	// The slow hydrates must still be blocked: only the quick command got through.
	for _, res := range transport.resultsCopy() {
		if res.CommandID != "quick" {
			t.Fatalf("slow op %q answered before release; cap was not actually saturated", res.CommandID)
		}
	}

	close(handler.release)
	cancel()
	<-done
}

// A TunnelDial (a player join) must also bypass the saturated cap: a join must
// not queue behind a hydrate (RELAY.md Section 5). This mirrors the
// ServerCommand bypass with a TunnelDial as the quick command.
func TestTunnelDialBypassesSaturatedCap(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newGateHandler("HydrateTrigger")
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// Saturate the cap with one slow hydrate per distinct server.
	for i := 0; i < maxConcurrentLanes; i++ {
		id := fmt.Sprintf("slow-%d", i)
		transport.commands <- Command{CommandID: id, ServerID: id, Kind: "HydrateTrigger"}
	}
	waitFor(t, func() bool { return handler.inflightCount() == maxConcurrentLanes })

	// A join (TunnelDial) for a different, idle server must still complete while all
	// slow lanes hold the cap.
	transport.commands <- Command{CommandID: "join", ServerID: "join-server", Kind: "TunnelDial"}

	waitFor(t, func() bool {
		for _, res := range transport.resultsCopy() {
			if res.CommandID == "join" && res.Success {
				return true
			}
		}
		return false
	})

	for _, res := range transport.resultsCopy() {
		if res.CommandID != "join" {
			t.Fatalf("slow op %q answered before release; cap was not actually saturated", res.CommandID)
		}
	}

	close(handler.release)
	cancel()
	<-done
}

// OpenBedrockTunnel must also bypass the saturated cap
// (docs/app/BEDROCK_TUNNEL.md): Open returns once the tunnel is registered, not
// once the handshake completes, so it must not queue behind a hydrate either.
// This mirrors TestTunnelDialBypassesSaturatedCap with OpenBedrockTunnel as the
// quick command.
func TestOpenBedrockTunnelBypassesSaturatedCap(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newGateHandler("HydrateTrigger")
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// Saturate the cap with one slow hydrate per distinct server.
	for i := 0; i < maxConcurrentLanes; i++ {
		id := fmt.Sprintf("slow-%d", i)
		transport.commands <- Command{CommandID: id, ServerID: id, Kind: "HydrateTrigger"}
	}
	waitFor(t, func() bool { return handler.inflightCount() == maxConcurrentLanes })

	// An OpenBedrockTunnel for a different, idle server must still complete while
	// all slow lanes hold the cap.
	transport.commands <- Command{CommandID: "open", ServerID: "bedrock-server", Kind: "OpenBedrockTunnel"}

	waitFor(t, func() bool {
		for _, res := range transport.resultsCopy() {
			if res.CommandID == "open" && res.Success {
				return true
			}
		}
		return false
	})

	for _, res := range transport.resultsCopy() {
		if res.CommandID != "open" {
			t.Fatalf("slow op %q answered before release; cap was not actually saturated", res.CommandID)
		}
	}

	close(handler.release)
	cancel()
	<-done
}

// The bypass must not break per-server FIFO/safety: a ServerCommand queued behind
// a same-server long-running op must still wait for that op, never racing ahead
// of it. A command must not run against a server mid-hydrate.
func TestQuickCommandStillSerializesWithinServer(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newGateHandler("HydrateTrigger")
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// A slow hydrate then a ServerCommand for the SAME server.
	transport.commands <- Command{CommandID: "hydrate", ServerID: "s1", Kind: "HydrateTrigger"}
	transport.commands <- Command{CommandID: "cmd", ServerID: "s1", Kind: "ServerCommand"}

	// The same-server quick command must not bypass ahead of the in-flight
	// hydrate: while the hydrate is blocked, nothing for s1 may complete.
	waitFor(t, func() bool { return r.laneCount() == 1 })
	for _, res := range transport.resultsCopy() {
		if res.CommandID == "cmd" {
			t.Fatal("same-server ServerCommand bypassed an in-flight hydrate; FIFO broken")
		}
	}

	// Release the hydrate; both complete in FIFO order.
	close(handler.release)
	waitFor(t, func() bool { return len(transport.resultsCopy()) == 2 })
	got := transport.resultsCopy()
	if got[0].CommandID != "hydrate" || got[1].CommandID != "cmd" {
		t.Fatalf("same-server order = [%s %s], want [hydrate cmd]", got[0].CommandID, got[1].CommandID)
	}

	cancel()
	<-done
}

// Each event stream the handler emits is forwarded onto its own transport frame
// with every field carried unchanged.
func TestHandlerEventsForwardedAsFrames(t *testing.T) {
	status := StatusEvent{ServerID: "srv-1", State: "running", Detail: "ready"}
	logLine := LogEvent{ServerID: "srv-1", Line: "hello", Stream: LogStreamStderr}
	metrics := MetricsEvent{
		ServerID: "srv-1", CPUMillis: 250, MemoryBytes: 4096,
		PlayerCount: 3, PlayerNames: []string{"Alex", "Steve", "Notch"}, PlayerNamesKnown: true,
	}
	tests := []struct {
		name   string
		emit   func(h *fakeHandler)
		frames func(tr *fakeTransport) []any
		want   any
	}{
		{
			name:   "status event as status change",
			emit:   func(h *fakeHandler) { h.events <- status },
			frames: func(tr *fakeTransport) []any { return anys(tr.statusesCopy()) },
			want:   status,
		},
		{
			name:   "log event as log line",
			emit:   func(h *fakeHandler) { h.logs <- logLine },
			frames: func(tr *fakeTransport) []any { return anys(tr.logLinesCopy()) },
			want:   logLine,
		},
		{
			name:   "metrics event as metrics",
			emit:   func(h *fakeHandler) { h.metrics <- metrics },
			frames: func(tr *fakeTransport) []any { return anys(tr.metricsCopy()) },
			want:   metrics,
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			transport := newFakeTransport(acceptedAck())
			dialer := &fakeDialer{transports: []*fakeTransport{transport}}
			clock := newFakeClock()
			handler := newFakeHandler(CommandResult{})
			r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			done := make(chan struct{})
			go func() { _ = r.Run(ctx); close(done) }()

			waitFor(t, func() bool {
				transport.mu.Lock()
				defer transport.mu.Unlock()
				return transport.registers == 1
			})

			tc.emit(handler)

			waitFor(t, func() bool { return len(tc.frames(transport)) == 1 })
			if got := tc.frames(transport)[0]; !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("forwarded frame = %+v, want %+v", got, tc.want)
			}

			cancel()
			<-done
		})
	}
}

// anys widens a typed frame slice so the forwarding table can compare frames of
// different types through one assertion.
func anys[T any](in []T) []any {
	out := make([]any, len(in))
	for i, v := range in {
		out[i] = v
	}
	return out
}

func TestCleanShutdownOnCancel(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	r := NewRunner(dialer, testCaps(), clock, discardLogger())

	ctx, cancel := context.WithCancel(context.Background())
	var (
		err error
		wg  sync.WaitGroup
	)
	wg.Add(1)
	go func() { defer wg.Done(); err = r.Run(ctx) }()

	waitFor(t, func() bool {
		transport.mu.Lock()
		defer transport.mu.Unlock()
		return transport.registers == 1
	})

	cancel()
	wg.Wait()

	if err != nil {
		t.Errorf("Run() on cancel returned %v, want nil (clean shutdown)", err)
	}
	transport.mu.Lock()
	closed := transport.closed
	transport.mu.Unlock()
	if !closed {
		t.Error("transport not closed on shutdown")
	}
}

// The RegisterAck's transfer_deadline is pushed onto a handler that implements
// the optional TransferDeadlineSetter after registration, so the
// instance manager can bound its data-plane transfers from one source.
func TestRegisterAckTransferDeadlinePlumbedToHandler(t *testing.T) {
	ack := acceptedAck()
	ack.TransferDeadline = 11 * time.Minute
	transport := newFakeTransport(ack)
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{Success: true})
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	waitFor(t, func() bool {
		_, set := handler.transferDeadlineCopy()
		return set
	})
	got, _ := handler.transferDeadlineCopy()
	if got != 11*time.Minute {
		t.Fatalf("pushed transfer deadline = %v, want 11m", got)
	}

	cancel()
	<-done
}

// After a (re-)register the session asks a handler that implements the optional
// StatusResyncer to re-emit its live instances' state, and those
// re-emitted events are forwarded as StatusChange on the freshly registered
// stream — so an API restart moves a still-running server out of observed=unknown
// within seconds instead of over the reconciler grace window.
func TestRegisterTriggersStatusResyncOnNewStream(t *testing.T) {
	first := newFakeTransport(acceptedAck())
	second := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{first, second}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{})
	// The handler re-emits a running server on every resync, modeling a live
	// instance the worker still holds across the control-plane reconnect.
	handler.resyncEmit = []StatusEvent{{ServerID: "srv-1", State: "running"}}
	r := NewRunner(dialer, testCaps(), clock, discardLogger(),
		WithCommandHandler(handler), WithRandFloat(func() float64 { return 0 }))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// First register fires the resync; the re-emitted running status is forwarded
	// on the first stream.
	waitFor(t, func() bool { return first.registerCount() == 1 })
	waitFor(t, func() bool { return len(first.statusesCopy()) == 1 })
	if got := first.statusesCopy()[0]; got.ServerID != "srv-1" || got.State != "running" {
		t.Fatalf("resync status on first stream = %+v, want srv-1 running", got)
	}

	// Drop the first stream; the worker reconnects and re-registers, and the
	// resync re-emits the running status onto the SECOND (new) stream.
	close(first.commands)
	waitFor(t, func() bool {
		clock.fireNext()
		return second.registerCount() == 1
	})
	waitFor(t, func() bool { return len(second.statusesCopy()) == 1 })
	if got := second.statusesCopy()[0]; got.ServerID != "srv-1" || got.State != "running" {
		t.Fatalf("resync status on second stream = %+v, want srv-1 running", got)
	}
	if calls := handler.resyncCallsCopy(); calls != 2 {
		t.Fatalf("ResyncStatus calls = %d, want 2 (one per register)", calls)
	}

	cancel()
	<-done
}

// The resync waits for a registration the API acknowledged: a session that drops
// before the ack does not resync, so a one-shot report the handler makes on its
// first resync (the boot sweep's stopped servers) is kept
// for the next session instead of being spent on one that never served.
func TestRegisterWithoutAnAckDoesNotResync(t *testing.T) {
	first := newFakeTransport(acceptedAck())
	first.ackErr = errStreamClosed
	second := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{first, second}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{})
	r := NewRunner(dialer, testCaps(), clock, discardLogger(),
		WithCommandHandler(handler), WithRandFloat(func() float64 { return 0 }))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	waitFor(t, func() bool {
		clock.fireNext()
		return second.registerCount() == 1
	})
	// A heartbeat on the second stream proves its serve loop runs, so both
	// sessions are past the point where they would have resynced. The first
	// session never served, so the only heartbeat timer is the second's.
	var timer *fakeTimer
	waitFor(t, func() bool {
		timer = clock.firstTimer()
		return timer != nil
	})
	timer.fire()
	waitFor(t, func() bool { return second.heartbeatCount() >= 1 })
	if calls := handler.resyncCallsCopy(); calls != 1 {
		t.Fatalf("ResyncStatus calls = %d, want 1 (the acknowledged register only)", calls)
	}

	cancel()
	<-done
}

// A handler that re-emits nothing on resync (the empty-instance-map case, e.g. a
// fresh worker process) produces no spurious StatusChange after register.
func TestRegisterStatusResyncEmptyEmitsNothing(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{}) // resyncEmit is nil: a no-op resync
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	waitFor(t, func() bool { return handler.resyncCallsCopy() == 1 })

	// Drive a heartbeat so the serve loop has demonstrably run past register; no
	// status should have been forwarded.
	var timer *fakeTimer
	waitFor(t, func() bool {
		timer = clock.firstTimer()
		return timer != nil
	})
	timer.fire()
	waitFor(t, func() bool { return transport.heartbeatCount() >= 1 })
	if n := len(transport.statusesCopy()); n != 0 {
		t.Fatalf("statuses forwarded = %d, want 0 (empty resync is a no-op)", n)
	}

	cancel()
	<-done
}

// A status change whose send fails is sent on the next session.
// The handler has handed it over, so nothing else would report it again: the
// next resync covers only what the Worker still holds, and a crashed instance
// is already forgotten.
func TestFailedStatusChangeIsSentOnTheNextSession(t *testing.T) {
	first := newFakeTransport(acceptedAck())
	first.statusErr = errStreamClosed
	second := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{first, second}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{})
	r := NewRunner(dialer, testCaps(), clock, discardLogger(),
		WithCommandHandler(handler), WithRandFloat(func() float64 { return 0 }))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	waitFor(t, func() bool { return first.registerCount() == 1 })
	crashed := StatusEvent{ServerID: "s1", State: "crashed", Detail: "exit code 1"}
	handler.events <- crashed

	waitFor(t, func() bool {
		clock.fireNext()
		return second.registerCount() == 1
	})
	waitFor(t, func() bool { return len(second.statusesCopy()) == 1 })
	if got := second.statusesCopy()[0]; got != crashed {
		t.Fatalf("status on the next session = %+v, want %+v", got, crashed)
	}

	cancel()
	<-done
}

// The status change held from a failed send goes out ahead of every event the
// next session queues, so it never lands after a newer state for its server:
// the API stamps each report as it reads it.
func TestResentStatusChangeDoesNotOvertakeANewerOne(t *testing.T) {
	first := newFakeTransport(acceptedAck())
	first.statusErr = errStreamClosed
	second := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{first, second}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{})
	r := NewRunner(dialer, testCaps(), clock, discardLogger(),
		WithCommandHandler(handler), WithRandFloat(func() float64 { return 0 }))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// The newer state is the next registration's resync report, queued before the
	// next session sends anything.
	waitFor(t, func() bool { return handler.resyncCallsCopy() == 1 })
	handler.mu.Lock()
	handler.resyncEmit = []StatusEvent{{ServerID: "s1", State: "stopped"}}
	handler.mu.Unlock()
	handler.events <- StatusEvent{ServerID: "s1", State: "crashed"}

	waitFor(t, func() bool {
		clock.fireNext()
		return second.registerCount() == 1
	})
	waitFor(t, func() bool {
		return slices.ContainsFunc(second.statusesCopy(), func(ev StatusEvent) bool { return ev.State == "stopped" })
	})
	var states []string
	for _, ev := range second.statusesCopy() {
		states = append(states, ev.State)
	}
	if want := []string{"crashed", "stopped"}; !slices.Equal(states, want) {
		t.Fatalf("statuses on the next session = %v, want %v", states, want)
	}

	cancel()
	<-done
}

// A handled-kind command with an empty ServerID must be rejected with
// CommandErrorServerNotFound and never reach the handler. Every
// handled kind is server-scoped by contract; an empty id bypasses the
// per-server lane machinery and would run inline on the receive goroutine.
func TestHandledKindWithEmptyServerIDRejected(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{Success: true})
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	handledKinds := []string{
		"StartServer", "StopServer", "RestartServer", "ServerCommand",
		"HydrateTrigger", "SnapshotTrigger", "ReadFile", "EditFile", "ListFiles",
		"TunnelDial", "OpenBedrockTunnel", "CloseBedrockTunnel", "ReclaimDeletedServer",
	}
	for i, kind := range handledKinds {
		transport.commands <- Command{
			CommandID: fmt.Sprintf("cmd-%d", i),
			ServerID:  "",
			Kind:      kind,
		}
	}

	waitFor(t, func() bool { return len(transport.resultsCopy()) == len(handledKinds) })

	for i, res := range transport.resultsCopy() {
		if res.CommandID != fmt.Sprintf("cmd-%d", i) {
			t.Errorf("result[%d] CommandID = %q, want cmd-%d", i, res.CommandID, i)
		}
		if res.Success {
			t.Errorf("result[%d] (%s) Success = true, want false", i, handledKinds[i])
		}
		if res.ErrorCode != CommandErrorServerNotFound {
			t.Errorf("result[%d] (%s) ErrorCode = %v, want CommandErrorServerNotFound", i, handledKinds[i], res.ErrorCode)
		}
		if res.ErrorMessage == "" {
			t.Errorf("result[%d] (%s) ErrorMessage empty, want a description", i, handledKinds[i])
		}
	}

	if n := len(handler.handledCopy()); n != 0 {
		t.Errorf("handler invoked %d times, want 0 (empty ServerID must not reach handler)", n)
	}

	cancel()
	<-done
}

// An empty-ServerID handled-kind command must not block the receive loop: it
// is rejected instantly with CommandErrorServerNotFound, so a subsequent command
// for a real server proceeds without delay.
func TestEmptyServerIDCommandDoesNotBlockReceiveLoop(t *testing.T) {
	transport := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newLaneHandler("")
	r := NewRunner(dialer, testCaps(), clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// Send an empty-ServerID handled-kind, then a real server command.
	transport.commands <- Command{CommandID: "hyd", ServerID: "", Kind: "HydrateTrigger"}
	transport.commands <- Command{CommandID: "stop-s2", ServerID: "s2", Kind: "StopServer"}

	// stop-s2 must complete successfully.
	waitFor(t, func() bool {
		for _, res := range transport.resultsCopy() {
			if res.CommandID == "stop-s2" && res.Success {
				return true
			}
		}
		return false
	})

	// hyd must have been rejected with CommandErrorServerNotFound.
	var hydResult *CommandResult
	for _, res := range transport.resultsCopy() {
		if res.CommandID == "hyd" {
			r := res
			hydResult = &r
		}
	}
	if hydResult == nil {
		t.Fatal("hyd result not found")
	}
	if hydResult.Success {
		t.Error("hyd Success = true, want false")
	}
	if hydResult.ErrorCode != CommandErrorServerNotFound {
		t.Errorf("hyd ErrorCode = %v, want CommandErrorServerNotFound", hydResult.ErrorCode)
	}

	// The handler must have processed only stop-s2, never hyd.
	ids := handler.handledIDs()
	if len(ids) != 1 || ids[0] != "stop-s2" {
		t.Errorf("handler processed %v, want only [stop-s2]", ids)
	}

	cancel()
	<-done
}

// The RegisterAck's unknown_held_server_ids is pushed onto a handler that
// implements the optional ScratchReclaimer after registration,
// intersected with the held set this Register actually advertised.
func TestRegisterAckUnknownHeldServerIDsPlumbedToReclaimer(t *testing.T) {
	ack := acceptedAck()
	ack.UnknownHeldServerIDs = []string{"srv-a", "srv-b"}
	transport := newFakeTransport(ack)
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{Success: true})
	// The caps advertise srv-a and srv-c as held; srv-b is NOT in held.
	caps := testCaps()
	caps.HeldServers = []HeldServer{
		{ServerID: "srv-a", Generation: 1},
		{ServerID: "srv-c", Generation: 2},
	}
	r := NewRunner(dialer, caps, clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// Wait until the reclaimer has been called.
	waitFor(t, func() bool { return len(handler.reclaimedIDsCopy()) > 0 })
	got := handler.reclaimedIDsCopy()
	// Only srv-a should be reclaimed (it was in both unknown and held); srv-b
	// was in unknown but not held, so it should be filtered out.
	if len(got) != 1 || got[0] != "srv-a" {
		t.Fatalf("reclaimed ids = %v, want [srv-a]", got)
	}

	cancel()
	<-done
}

// A server whose scratch dir holds no working set is listed on the Register
// apart from the held ones. The ack's unknown ids are intersected
// with both lists, so the reclaimer gets a deleted id from either, and never one
// the Register did not list.
func TestRegisterAckUnknownUnheldScratchServerIDsPlumbedToReclaimer(t *testing.T) {
	ack := acceptedAck()
	ack.UnknownHeldServerIDs = []string{"srv-a", "srv-b", "srv-x"}
	transport := newFakeTransport(ack)
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	handler := &fakeUnheldScratchHandler{
		fakeHandler: newFakeHandler(CommandResult{Success: true}),
		unheldIDs:   []string{"srv-b"},
	}
	caps := testCaps()
	caps.HeldServers = []HeldServer{{ServerID: "srv-a", Generation: 1}}
	r := NewRunner(dialer, caps, newFakeClock(), discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// ResyncStatus runs after the reclaim hand-off, so the ack has been acted on.
	waitFor(t, func() bool { return handler.resyncCallsCopy() > 0 })
	registered := transport.registeredCaps()
	if len(registered) != 1 || !slices.Equal(registered[0].UnheldScratchServerIDs, []string{"srv-b"}) {
		t.Fatalf("registered caps = %+v, want one Register listing srv-b as unheld", registered)
	}
	if got := handler.reclaimedIDsCopy(); !slices.Equal(got, []string{"srv-a", "srv-b"}) {
		t.Fatalf("reclaimed ids = %v, want [srv-a srv-b]: the held and the unheld id, not srv-x", got)
	}

	cancel()
	<-done
}

// A handler that does not implement ScratchReclaimer is a no-op (no panic).
func TestRegisterAckUnknownHeldServerIDsNoReclaimer(t *testing.T) {
	ack := acceptedAck()
	ack.UnknownHeldServerIDs = []string{"srv-a"}
	transport := newFakeTransport(ack)
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	// A nil handler means no ScratchReclaimer is available.
	r := NewRunner(dialer, testCaps(), clock, discardLogger())

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	waitFor(t, func() bool { return transport.registerCount() == 1 })
	// No panic, no reclamation — the test passes by reaching here.

	cancel()
	<-done
}

// An empty unknown_held_server_ids list does not invoke the reclaimer.
func TestRegisterAckEmptyUnknownHeldServerIDsSkipsReclaimer(t *testing.T) {
	ack := acceptedAck()
	// Explicitly empty list.
	ack.UnknownHeldServerIDs = []string{}
	transport := newFakeTransport(ack)
	dialer := &fakeDialer{transports: []*fakeTransport{transport}}
	clock := newFakeClock()
	handler := newFakeHandler(CommandResult{Success: true})
	caps := testCaps()
	caps.HeldServers = []HeldServer{{ServerID: "srv-a", Generation: 1}}
	r := NewRunner(dialer, caps, clock, discardLogger(), WithCommandHandler(handler))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// Wait for ResyncStatus (called after the reclaimer check in the register
	// flow) to confirm ack processing completed.
	waitFor(t, func() bool { return handler.resyncCallsCopy() > 0 })
	if got := handler.reclaimedIDsCopy(); len(got) != 0 {
		t.Fatalf("reclaimed ids = %v, want empty", got)
	}

	cancel()
	<-done
}

// TestReRegistrationRefreshesHeldServers verifies that after a reconnect, the
// Runner uses the handler's current held-server inventory rather than the stale
// boot-time snapshot. The test sets up two transports: the first
// stream's close triggers a reconnect onto the second, and the handler's
// HeldServers() return is changed between the two registrations so the test
// can assert that the second Register carries the updated inventory.
func TestReRegistrationRefreshesHeldServers(t *testing.T) {
	// First transport: closes immediately after registration to trigger reconnect.
	t1 := newFakeTransport(acceptedAck())
	close(t1.commands) // stream ends right after register → reconnect
	// Second transport: stays open so we can observe the caps it received.
	t2 := newFakeTransport(acceptedAck())

	dialer := &fakeDialer{transports: []*fakeTransport{t1, t2}}
	clock := newFakeClock()
	base := newFakeHandler(CommandResult{Success: true})
	handler := &fakeHeldServerHandler{fakeHandler: base}

	// The provider's first inventory has server-a at generation 1.
	initialHeld := []HeldServer{{ServerID: "server-a", Generation: 1}}
	// The handler will return a newer inventory on the second call.
	updatedHeld := []HeldServer{
		{ServerID: "server-a", Generation: 5},
		{ServerID: "server-b", Generation: 2},
	}
	handler.setHeldServers(initialHeld)

	// The boot list differs from the provider's, so the first Register shows which one the
	// Runner sent. The provider must win from the very first registration: the Worker's
	// boot scan persists its torn verdicts in a file beside the generation marker
	// (scratchformat.TornVerdictFile) that the provider reads, so the provider — not the
	// boot list — is the one source of truth.
	caps := testCaps()
	caps.HeldServers = []HeldServer{{ServerID: "server-a", Generation: 99}}
	r := NewRunner(dialer, caps, clock, discardLogger(),
		WithCommandHandler(handler),
		WithBackoff(Backoff{Initial: time.Millisecond, Max: time.Millisecond}),
	)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// Wait for the first registration.
	waitFor(t, func() bool { return t1.registerCount() == 1 })

	// The first registration must carry the provider's held servers, not the boot list.
	caps1 := t1.registeredCaps()
	if len(caps1) != 1 {
		t.Fatalf("expected 1 register on t1, got %d", len(caps1))
	}
	if len(caps1[0].HeldServers) != 1 || caps1[0].HeldServers[0].Generation != 1 {
		t.Fatalf("first register held = %+v, want the provider's generation 1, not the boot "+
			"list's 99", caps1[0].HeldServers)
	}

	// Simulate a generation advance: the handler now returns updatedHeld.
	handler.setHeldServers(updatedHeld)

	// Fire the backoff timer to trigger the reconnect.
	waitFor(t, func() bool { return clock.fireNext() })

	// Wait for the second registration on the second transport.
	waitFor(t, func() bool { return t2.registerCount() == 1 })

	caps2 := t2.registeredCaps()
	if len(caps2) != 1 {
		t.Fatalf("expected 1 register on t2, got %d", len(caps2))
	}
	got := caps2[0].HeldServers
	if len(got) != 2 {
		t.Fatalf("second register held = %+v, want 2 entries", got)
	}
	// Verify the updated generations are advertised.
	byID := make(map[string]uint64, len(got))
	for _, hs := range got {
		byID[hs.ServerID] = hs.Generation
	}
	if byID["server-a"] != 5 {
		t.Errorf("server-a generation = %d, want 5", byID["server-a"])
	}
	if byID["server-b"] != 2 {
		t.Errorf("server-b generation = %d, want 2", byID["server-b"])
	}

	cancel()
	<-done
}

// TestLaneCapEnforcedAcrossReconnect verifies that maxConcurrentLanes is
// enforced worker-wide, not per-connection generation. When a stream drops
// mid-command, the in-flight lane goroutines still hold their
// cap slots, so the new dispatcher must not allow more than maxConcurrentLanes
// total.
func TestLaneCapEnforcedAcrossReconnect(t *testing.T) {
	t1 := newFakeTransport(acceptedAck())
	t2 := newFakeTransport(acceptedAck())
	dialer := &fakeDialer{transports: []*fakeTransport{t1, t2}}
	clock := newFakeClock()
	handler := newGateHandler("HydrateTrigger")
	handler.detached = true
	r := NewRunner(dialer, testCaps(), clock, discardLogger(),
		WithCommandHandler(handler), WithRandFloat(func() float64 { return 0 }))

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = r.Run(ctx); close(done) }()

	// Wait for first registration.
	waitFor(t, func() bool { return t1.registerCount() == 1 })

	// Saturate the cap with maxConcurrentLanes slow hydrates on distinct servers.
	for i := 0; i < maxConcurrentLanes; i++ {
		id := fmt.Sprintf("slow-%d", i)
		t1.commands <- Command{CommandID: id, ServerID: id, Kind: "HydrateTrigger"}
	}
	waitFor(t, func() bool { return handler.inflightCount() == maxConcurrentLanes })

	// Drop stream 1 (close commands channel). The in-flight detached hydrates
	// continue running (they ignore ctx cancellation).
	close(t1.commands)

	// Fire backoff timer to trigger reconnect onto t2.
	waitFor(t, func() bool {
		clock.fireNext()
		return t2.registerCount() == 1
	})

	// On the new stream, send a 5th hydrate (should be blocked by the worker-wide
	// cap since maxConcurrentLanes slots are still held) and a quick command (which
	// bypasses the cap).
	t2.commands <- Command{CommandID: "excess", ServerID: "new-server", Kind: "HydrateTrigger"}
	t2.commands <- Command{CommandID: "quick", ServerID: "quick-server", Kind: "ServerCommand"}

	// The quick command must complete (it bypasses the cap).
	waitFor(t, func() bool {
		for _, res := range t2.resultsCopy() {
			if res.CommandID == "quick" && res.Success {
				return true
			}
		}
		return false
	})

	// The 5th hydrate must NOT have started: inflightCount should still be
	// maxConcurrentLanes (the 4 from stream 1), not maxConcurrentLanes+1.
	if got := handler.inflightCount(); got != maxConcurrentLanes {
		t.Fatalf("inflight after reconnect = %d, want %d (excess hydrate should be blocked)", got, maxConcurrentLanes)
	}

	// Release the gate; all hydrates (including the excess) complete.
	close(handler.release)
	waitFor(t, func() bool {
		for _, res := range t2.resultsCopy() {
			if res.CommandID == "excess" && res.Success {
				return true
			}
		}
		return false
	})

	cancel()
	<-done
}
