package session

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math/rand/v2"
	"sync"
	"time"
	"unicode/utf8"
)

// ErrTerminal marks a connection failure the run loop must not retry: the same
// dial would fail the same way (e.g. the API aborted the stream for a bad/
// missing credential or a protocol violation). The transport adapter wraps such
// errors with this sentinel; transient failures are returned unwrapped so the
// loop reconnects with backoff. The domain stays transport-neutral — the adapter
// decides which wire failures are terminal (CONTROL_PLANE.md Section 4.1).
var ErrTerminal = errors.New("session: terminal connection error")

// Runner drives the Worker's control-plane session: it registers, heartbeats,
// acknowledges inbound commands, and reconnects with backoff. It owns no
// transport itself; the Dialer hands it a fresh Transport per connection.
type Runner struct {
	dialer  Dialer
	caps    Capabilities
	clock   Clock
	backoff Backoff
	logger  *slog.Logger
	handler CommandHandler
	// randFloat yields a value in [0,1) for backoff jitter; injectable for
	// deterministic tests.
	randFloat func() float64

	// sem bounds concurrent long-running lane work worker-wide (not per-stream)
	// so that maxConcurrentLanes is enforced even when in-flight goroutines
	// from a dropped stream outlive the dispatcher that started them (issue
	// #1617). Quick commands bypass it (issue #169).
	sem chan struct{}

	// undelivered is the status change whose send failed as its session ended,
	// as the handler queued it (issue #3746). The handler has handed it over, so
	// the next serve sends it before anything else. Everything still queued for
	// its server is newer, the next registration's resync reports included, so
	// it reaches the API in the order an unbroken stream would have sent it
	// (#3587). Only Run's goroutine touches it, so it needs no lock.
	undelivered *StatusEvent

	// dispatcher holds the per-server command lanes for the active stream. It is
	// (re)created on every serve and torn down with the stream; nil between
	// connections. Stored on the Runner so tests can observe lane lifecycle.
	mu         sync.Mutex
	dispatcher *dispatcher
}

// Option configures a Runner.
type Option func(*Runner)

// WithBackoff overrides the reconnect backoff policy.
func WithBackoff(b Backoff) Option { return func(r *Runner) { r.backoff = b } }

// WithRandFloat overrides the jitter source (tests inject a deterministic one).
func WithRandFloat(f func() float64) Option { return func(r *Runner) { r.randFloat = f } }

// WithCommandHandler wires the command handler (the instance manager) that
// executes lifecycle/console commands and emits status events. Without it the
// Runner answers every command with an "unsupported" CommandResult.
func WithCommandHandler(h CommandHandler) Option { return func(r *Runner) { r.handler = h } }

// NewRunner builds a Runner. dialer, clock, and logger are required Ports.
func NewRunner(dialer Dialer, caps Capabilities, clock Clock, logger *slog.Logger, opts ...Option) *Runner {
	r := &Runner{
		dialer:    dialer,
		caps:      caps,
		clock:     clock,
		backoff:   DefaultBackoff,
		logger:    logger,
		randFloat: rand.Float64,
		sem:       make(chan struct{}, maxConcurrentLanes),
	}
	for _, opt := range opts {
		opt(r)
	}
	return r
}

// Run connects and maintains the session until ctx is cancelled (clean
// shutdown) or a terminal connection error occurs. On a transient transport
// error it reconnects with backoff, re-registering from scratch each time
// (CONTROL_PLANE.md Section 4.4). It returns nil on a cancellation-driven
// shutdown and ErrTerminal when the API aborted the stream for a non-retryable
// reason (e.g. a refused registration).
func (r *Runner) Run(ctx context.Context) error {
	attempt := 0
	for {
		registered, err := r.runOnce(ctx)
		switch {
		case err == nil, errors.Is(err, context.Canceled):
			if ctx.Err() != nil {
				return nil
			}
		case errors.Is(err, ErrTerminal):
			r.logger.Error("terminal connection error; not reconnecting", "error", err)
			return err
		default:
			r.logger.Warn("session ended; will reconnect", "error", err)
		}

		if ctx.Err() != nil {
			return nil
		}

		// A connection that got far enough to register cleanly resets the
		// backoff: the next drop starts the sequence over rather than inheriting
		// the growth from earlier failures.
		if registered {
			attempt = 0
		}

		delay := r.backoff.Delay(attempt, r.randFloat())
		attempt++
		r.logger.Info("reconnecting after backoff", "attempt", attempt, "delay", delay)
		select {
		case <-ctx.Done():
			return nil
		case <-r.clock.After(delay):
		}
	}
}

// runOnce dials one stream, registers, and serves it until the stream ends or
// ctx is cancelled. The bool reports whether registration was accepted, so the
// caller can reset its backoff after a healthy connection drops.
func (r *Runner) runOnce(ctx context.Context) (registered bool, err error) {
	transport, err := r.dialer.Dial(ctx)
	if err != nil {
		return false, fmt.Errorf("dial: %w", err)
	}
	defer func() {
		if cerr := transport.Close(); cerr != nil {
			r.logger.Debug("transport close error", "error", cerr)
		}
	}()

	// Refresh the held-server inventory so each (re-)registration advertises
	// current generations, not the stale boot-time snapshot (issue #1711).
	if provider, ok := r.handler.(HeldServerProvider); ok {
		r.caps.HeldServers = provider.HeldServers()
	}
	if provider, ok := r.handler.(UnheldScratchProvider); ok {
		r.caps.UnheldScratchServerIDs = provider.UnheldScratchServerIDs()
	}

	if err := transport.SendRegister(ctx, r.caps); err != nil {
		return false, fmt.Errorf("send register: %w", err)
	}

	ack, err := transport.RecvRegisterAck(ctx)
	if err != nil {
		return false, fmt.Errorf("recv register ack: %w", err)
	}

	interval := ack.HeartbeatInterval
	if interval <= 0 {
		return true, errors.New("session: API ack gave a non-positive heartbeat interval")
	}
	r.logger.Info("registered with API",
		"worker_id", r.caps.WorkerID,
		"heartbeat_interval", interval,
		"transfer_deadline", ack.TransferDeadline,
	)

	// Hand the ack's data-plane transfer bound to the handler so it can apply a
	// per-transfer deadline (issue #874). The handler derives the bound from this
	// one source (the API's budget + margin); a non-positive value (an older API)
	// leaves transfers unbounded, the prior behavior.
	if setter, ok := r.handler.(TransferDeadlineSetter); ok {
		setter.SetTransferDeadline(ack.TransferDeadline)
	}

	// Reclaim scratch dirs for servers the API reports as deleted (issue #924),
	// held ones and ones whose dir holds no working set (issue #3794).
	// Defense in depth: intersect the ack's list with the ids this Register
	// actually listed, so a malformed ack cannot point the Worker at a server it
	// never claimed.
	if reclaimer, ok := r.handler.(ScratchReclaimer); ok && len(ack.UnknownHeldServerIDs) > 0 {
		listed := make(map[string]bool, len(r.caps.HeldServers)+len(r.caps.UnheldScratchServerIDs))
		for _, hs := range r.caps.HeldServers {
			listed[hs.ServerID] = true
		}
		for _, id := range r.caps.UnheldScratchServerIDs {
			listed[id] = true
		}
		var toReclaim []string
		for _, id := range ack.UnknownHeldServerIDs {
			if listed[id] {
				toReclaim = append(toReclaim, id)
			}
		}
		if len(toReclaim) > 0 {
			reclaimer.ReclaimDeletedScratches(toReclaim)
		}
	}

	// Re-emit the current state of every still-held instance so the API moves
	// them out of its post-restart observed=unknown state within seconds rather
	// than over the reconciler grace window (issue #985). These events flow
	// through the handler's Events() channel, which serve() begins draining onto
	// this fresh stream below; the handler's coalesce/pending buffer absorbs them
	// if they are emitted before serve() starts draining, so none are lost. On a
	// fresh process the handler holds no instances; it reports the servers whose
	// containers its boot sweep removed, once (issues #3486, #3514).
	if resyncer, ok := r.handler.(StatusResyncer); ok {
		resyncer.ResyncStatus()
	}

	return true, r.serve(ctx, transport, interval)
}

// maxConcurrentLanes bounds how many per-server command lanes execute commands
// at once off the receive loop (issue #95). A small cap keeps a burst of distinct
// servers from spawning unbounded goroutines while still letting independent
// servers' commands — including a slow graceful Stop — proceed in parallel. The
// cap limits concurrent execution, not routing: the receive loop never blocks on
// it, so a full pool delays only the start of additional servers' work, never the
// dispatch of further commands. Quick commands (ServerCommand) bypass the cap
// entirely so an instant op is never delayed by long-running lane work on other
// servers (issue #169); see runLane and isQuickCommand.
const maxConcurrentLanes = 4

// serve runs the steady state: a heartbeat ticker, an inbound-command receive
// loop, and a single serialized transport-send path, until the stream errors or
// ctx is cancelled. The receive loop runs in a goroutine so a blocking
// RecvCommand never starves the heartbeat; command results (from the per-server
// lanes and the inline path) flow back through the results channel so all
// transport Sends happen on this one goroutine (a gRPC stream is not safe for
// concurrent Send).
//
// serve joins no lane when it returns, at a Worker shutdown as at a dropped
// stream (issue #3168). A command still queued is discarded (runLane). A stop
// already executing, a StopServer or a RestartServer's stop leg, is waited for by
// the handler instead: the instance manager's Close joins it before the Worker
// exits. Every other command already executing is abandoned at a shutdown, a
// hydrate or a snapshot by design, since its blocked I/O cannot be interrupted.
func (r *Runner) serve(ctx context.Context, transport Transport, interval time.Duration) error {
	serveCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	results := make(chan outcome, maxConcurrentLanes+1)
	disp := newDispatcher(serveCtx, r, results)
	r.mu.Lock()
	r.dispatcher = disp
	r.mu.Unlock()
	defer func() {
		r.mu.Lock()
		r.dispatcher = nil
		r.mu.Unlock()
	}()

	recvErr := make(chan error, 1)
	go func() {
		recvErr <- r.receiveLoop(serveCtx, transport, disp)
	}()

	var events <-chan StatusEvent
	var logs <-chan LogEvent
	var metrics <-chan MetricsEvent
	if r.handler != nil {
		events = r.handler.Events()
		logs = r.handler.Logs()
		metrics = r.handler.Metrics()
	}

	// The heartbeat deadline is a persistent timer armed once and reset only after
	// a beat is sent. Sending other message types does not touch it, so the
	// cadence stays independent of event traffic — a never-idle select no longer
	// starves the heartbeat (issue #341). The old code re-armed clock.After on
	// every iteration, so a steady stream of inbound events kept resetting the
	// deadline and the heartbeat case could never win.
	heartbeat := r.clock.NewTimer(interval)
	defer heartbeat.Stop()

	if r.undelivered != nil {
		if err := r.sendStatusChange(serveCtx, transport, *r.undelivered); err != nil {
			return fmt.Errorf("send status change: %w", err)
		}
		r.undelivered = nil
	}

	for {
		select {
		case <-serveCtx.Done():
			return serveCtx.Err()
		case err := <-recvErr:
			return err
		case o := <-results:
			// select picks at random among ready cases, so it can take a result
			// after the session has ended. That result reaches no one, and a final
			// snapshot cancelled by the session's end would answer TRANSFER_FAILED,
			// releasing the server the API holds for it (issue #4007). Such a
			// result exists only once serveCtx is done, so this check catches it.
			if err := serveCtx.Err(); err != nil {
				return err
			}
			if err := r.sendResult(serveCtx, transport, o); err != nil {
				return fmt.Errorf("send command result: %w", err)
			}
		case event := <-events:
			if err := r.sendStatusChange(serveCtx, transport, event); err != nil {
				r.undelivered = &event
				return fmt.Errorf("send status change: %w", err)
			}
		case logEvent := <-logs:
			err := transport.SendLogLine(serveCtx, logEvent)
			if errors.Is(err, ErrMessageTooLarge) {
				// Logs are a transient relay (FR-MON-2): one line is dropped.
				r.logger.Warn("log line exceeds the control-plane message limit; dropping it",
					"server_id", logEvent.ServerID)
				err = nil
			}
			if err != nil {
				return fmt.Errorf("send log line: %w", err)
			}
		case metricsEvent := <-metrics:
			if err := transport.SendMetrics(serveCtx, metricsEvent); err != nil {
				return fmt.Errorf("send metrics: %w", err)
			}
		case <-heartbeat.C():
			if err := transport.SendHeartbeat(serveCtx); err != nil {
				return fmt.Errorf("send heartbeat: %w", err)
			}
			heartbeat.Reset(interval)
		}
	}
}

// receiveLoop reads inbound commands and routes each, never blocking on a
// slow command for one server. A command targeting a server is handed to that
// server's lane, which executes the server's commands in arrival order (so
// start/stop for one server never interleave; runLane has the one exception)
// while different servers' lanes run concurrently —
// a slow graceful Stop on one server no longer delays commands for another (issue
// #95). A command with no server id (or an unset/unknown oneof) has no lane to
// order against, so it is handled inline; the inline path is guaranteed instant:
// for an empty id, handleCommand either rejects a handled (server-scoped) kind
// with CommandErrorServerNotFound (issue #1618) or returns the canned
// "unsupported" result. A command is never silently dropped (CONTROL_PLANE.md
// Section 5). Every result is pushed to results, drained by the single sender in
// serve.
//
// The receipt time is taken here, on the session's clock, because a command's
// ExpiresAfter budget runs from its receipt (issue #3305): the lane checks it
// just before the command would start.
func (r *Runner) receiveLoop(ctx context.Context, transport Transport, disp *dispatcher) error {
	for {
		cmd, err := transport.RecvCommand(ctx)
		if err != nil {
			return err
		}

		if cmd.ServerID == "" {
			r.emitResult(ctx, disp.results, r.handle(ctx, cmd))
			continue
		}

		disp.dispatch(queuedCommand{cmd: cmd, receivedAt: r.clock.Now()})
	}
}

// sendStatusChange sends a status change. One the transport refuses as over the
// control-plane message limit is sent again without its detail.
func (r *Runner) sendStatusChange(ctx context.Context, transport Transport, event StatusEvent) error {
	err := transport.SendStatusChange(ctx, event)
	if errors.Is(err, ErrMessageTooLarge) {
		// The transition is what the API reconciles on; only the free-text
		// detail can be this large, so it is what gives way.
		r.logger.Warn("status change exceeds the control-plane message limit; sending it without its detail",
			"server_id", event.ServerID, "state", event.State)
		event.Detail = ""
		err = transport.SendStatusChange(ctx, event)
	}
	return err
}

// outcome is a command's result on its way to the single serialized sender,
// with the command context a CommandResult does not carry, for the sender's log.
type outcome struct {
	result   CommandResult
	serverID string
	kind     string
}

// tooLargeMessage is the error text of a result replaced for exceeding the
// control-plane message limit.
const tooLargeMessage = "session: the result exceeds the control-plane message limit"

// sendResult sends a command's result. A result the transport refuses as over
// the control-plane message limit is replaced by one that fits, so an oversized
// payload costs its own command and never the stream every server on this
// Worker shares (issue #3360).
func (r *Runner) sendResult(ctx context.Context, transport Transport, o outcome) error {
	result := o.result
	err := transport.SendCommandResult(ctx, result)
	for errors.Is(err, ErrMessageTooLarge) {
		smaller, ok := shrinkResult(result)
		if !ok {
			break
		}
		r.logger.Warn("command result exceeds the control-plane message limit; sending a smaller one",
			"command_id", result.CommandID, "server_id", o.serverID, "kind", o.kind)
		result = smaller
		err = transport.SendCommandResult(ctx, result)
	}
	return err
}

// shrinkResult returns a strictly smaller stand-in for a result that exceeded
// the control-plane message limit, or false when there is nothing left to
// shrink. A directory listing is clipped to half its entries and marked
// truncated — truncation is already that result's contract. Any other result
// becomes a failure carrying no payload: a file read as the oversized-payload
// refusal the file cap itself produces, a failure under its own code, and
// anything else as an internal error.
func shrinkResult(result CommandResult) (CommandResult, bool) {
	if l := result.FileListing; result.Success && l != nil && len(l.Entries) > 0 {
		result.FileListing = &FileListing{Entries: l.Entries[:len(l.Entries)/2], Truncated: true}
		return result, true
	}
	if result.ErrorMessage == tooLargeMessage {
		return result, false
	}
	failed := CommandResult{CommandID: result.CommandID, ErrorCode: CommandErrorInternal, ErrorMessage: tooLargeMessage}
	switch {
	case !result.Success:
		failed.ErrorCode, failed.FileAccessReason = result.ErrorCode, result.FileAccessReason
	case result.FileContent != nil:
		failed.ErrorCode, failed.FileAccessReason = CommandErrorFileAccessDenied, FileAccessReasonPayloadTooLarge
	}
	return failed, true
}

// emitResult hands a result to the single serialized sender, abandoning it only
// if the session is tearing down (the stream will be discarded anyway).
func (r *Runner) emitResult(ctx context.Context, results chan<- outcome, o outcome) {
	select {
	case results <- o:
	case <-ctx.Done():
	}
}

// expired reports the EXPIRED outcome for a queued command whose ExpiresAfter
// budget has run out by now, or false when it may still run (issue #3305). The
// API stopped waiting for such a command, so running it now would act on an
// intent the API may already have moved past; it is answered instead, never
// dropped. Only a command that has not started can expire: the check runs just
// before handle, and a running command is never interrupted.
func (r *Runner) expired(q queuedCommand) (outcome, bool) {
	cmd := q.cmd
	if cmd.ExpiresAfter <= 0 {
		return outcome{}, false
	}
	waited := r.clock.Now().Sub(q.receivedAt)
	if waited < cmd.ExpiresAfter {
		return outcome{}, false
	}
	r.logger.Info("command expired before it started; not executing it",
		"command_id", cmd.CommandID,
		"server_id", cmd.ServerID,
		"kind", cmd.Kind,
		"waited", waited,
		"expires_after", cmd.ExpiresAfter,
	)
	result := CommandResult{
		CommandID: cmd.CommandID,
		ErrorCode: CommandErrorExpired,
		ErrorMessage: fmt.Sprintf("session: command expired after waiting %s to start (budget %s); not executed",
			waited, cmd.ExpiresAfter),
	}
	return outcome{result: result, serverID: cmd.ServerID, kind: cmd.Kind}, true
}

// handle dispatches a command to the handler when it is a handled kind and a
// handler is wired; otherwise it returns the "unsupported" result. Every result
// flows back through here, so a single failure-logging site (issue #194) covers
// every handler: a failed result is logged at WARN with the command context the
// CommandResult itself does not carry (server_id, kind).
//
// A failure that comes back after the session's context is done is logged at
// INFO instead (issue #3940): the session sends nothing once it has ended, the
// API has already failed the command with the rest of that session's in-flight
// commands, and the cause is almost always the teardown itself, so a WARN per
// in-flight command would alarm on every stream drop and shutdown.
func (r *Runner) handle(ctx context.Context, cmd Command) outcome {
	result := r.handleCommand(ctx, cmd)
	if !result.Success {
		attrs := []any{
			"command_id", cmd.CommandID,
			"server_id", cmd.ServerID,
			"kind", cmd.Kind,
			"error_code", result.ErrorCode,
			"error_message", CappedForLog(result.ErrorMessage),
		}
		if ctx.Err() != nil {
			r.logger.Info("command result not delivered: its session ended before the command finished", attrs...)
		} else {
			r.logger.Warn("command failed", attrs...)
		}
	}
	return outcome{result: result, serverID: cmd.ServerID, kind: cmd.Kind}
}

// maxLoggedErrorMessageBytes caps the error text the "command failed" WARN
// carries (issue #3363). A handler's message can quote caller-controlled input (a
// path, a daemon error), so without a cap one failed command writes a log line
// as large as the control-plane message limit. The CommandResult sent to the API
// keeps the full text.
const maxLoggedErrorMessageBytes = 1024

// loggedErrorMessageTruncationMarker ends a capped error message.
const loggedErrorMessageTruncationMarker = "…[truncated]"

// CappedForLog returns message cut to maxLoggedErrorMessageBytes on a rune
// boundary, with the truncation marker appended when it was cut. The instance
// manager caps the detail it logs with it too.
func CappedForLog(message string) string {
	if len(message) <= maxLoggedErrorMessageBytes {
		return message
	}
	cut := maxLoggedErrorMessageBytes
	for cut > 0 && !utf8.RuneStart(message[cut]) {
		cut--
	}
	return message[:cut] + loggedErrorMessageTruncationMarker
}

// handleCommand produces the CommandResult for a command, dispatching to the
// handler for a handled kind and answering "unsupported" otherwise. A handled
// kind with an empty ServerID is rejected with CommandErrorServerNotFound
// rather than dispatched: every handled kind is server-scoped by contract, so
// an empty id means the command cannot reach any server (issue #1618).
func (r *Runner) handleCommand(ctx context.Context, cmd Command) CommandResult {
	if r.handler != nil && IsHandledKind(cmd.Kind) {
		if cmd.ServerID == "" {
			return CommandResult{
				CommandID:    cmd.CommandID,
				Success:      false,
				ErrorCode:    CommandErrorServerNotFound,
				ErrorMessage: fmt.Sprintf("session: server-scoped command %q arrived with an empty server id", cmd.Kind),
			}
		}
		r.logger.Info("dispatching command",
			"command_id", cmd.CommandID, "server_id", cmd.ServerID, "kind", cmd.Kind)
		return r.handler.Handle(ctx, cmd)
	}

	r.logger.Info("received unsupported command; replying with error",
		"command_id", cmd.CommandID, "server_id", cmd.ServerID, "kind", cmd.Kind)
	return CommandResult{
		CommandID:    cmd.CommandID,
		Success:      false,
		ErrorCode:    CommandErrorInternal,
		ErrorMessage: fmt.Sprintf("command %q not supported by this Worker yet", cmd.Kind),
	}
}

// IsHandledKind reports whether a command kind is dispatched to the handler.
// It must stay in lockstep with the handler's own switch (the instance
// manager's Manager.Handle): a kind the handler accepts but this filter omits
// is answered with the canned "unsupported" result and never reaches the
// handler (issue #219). An instancemanager test guards that contract.
//
// Every kind listed here is server-scoped; a future worker-scoped (fleet-wide)
// command kind must NOT be added to this list without revisiting the empty-
// ServerID guard in handleCommand (issue #1618).
func IsHandledKind(kind string) bool {
	switch kind {
	case "StartServer", "StopServer", "RestartServer", "ServerCommand",
		"HydrateTrigger", "SnapshotTrigger", "ReadFile", "EditFile", "ListFiles",
		"TunnelDial", "OpenBedrockTunnel", "CloseBedrockTunnel", "ReclaimDeletedServer":
		return true
	default:
		return false
	}
}

// dispatcher routes commands to per-server lanes (issue #95). Each lane runs one
// server's commands in order on its own goroutine (runLane); lanes run
// concurrently up to sem's capacity. A lane is created on first use and removed
// once its queue drains and its snapshot has finished, so an ever-growing roster
// of servers leaks no goroutines. All state is guarded by mu; the lane queue
// lives inline on the lane so enqueue and the drain-and-exit decision are made
// under the same lock, closing the race where a command arrives just as a lane
// decides to exit.
type dispatcher struct {
	r       *Runner
	ctx     context.Context
	results chan<- outcome

	mu    sync.Mutex
	lanes map[string]*lane
}

// lane is one server's serial command queue.
type lane struct {
	queue []queuedCommand
	// wake tells a lane waiting on its running snapshot that a command was
	// queued, so it can run one that may pass the snapshot.
	wake chan struct{}
}

// queuedCommand is a command waiting in its lane, with the time the receive loop
// received it, from which its ExpiresAfter budget runs (issue #3305).
type queuedCommand struct {
	cmd        Command
	receivedAt time.Time
}

func newDispatcher(ctx context.Context, r *Runner, results chan<- outcome) *dispatcher {
	return &dispatcher{
		r:       r,
		ctx:     ctx,
		results: results,
		lanes:   make(map[string]*lane),
	}
}

// dispatch queues cmd on its server's lane, starting the lane's worker if it is
// not already running. It never blocks on command execution or the concurrency
// cap, so a slow command for one server cannot delay routing for another.
func (d *dispatcher) dispatch(q queuedCommand) {
	serverID := q.cmd.ServerID
	d.mu.Lock()
	l, ok := d.lanes[serverID]
	if !ok {
		l = &lane{wake: make(chan struct{}, 1)}
		d.lanes[serverID] = l
	}
	l.queue = append(l.queue, q)
	d.mu.Unlock()

	if !ok {
		go d.runLane(serverID, l)
		return
	}
	select {
	case l.wake <- struct{}{}:
	default:
	}
}

// runLane takes a server's commands in arrival order until its queue is empty
// and its snapshot, if one runs, has finished, then removes the lane and exits.
// The lane preserves per-server FIFO: one goroutine takes the server's commands
// in arrival order, so a command never races ahead of an earlier same-server op.
// The one exception is a SnapshotTrigger (issue #3659): it runs on its own
// goroutine, and while it runs the lane goes on with the ServerCommands and
// TunnelDials queued directly behind it (passesSnapshot), since a running
// server's backup can take minutes and a player join or a console line must not
// wait for it. Any other command at the head of the queue waits for the snapshot
// to finish, and everything queued behind it waits too. So a lifecycle command
// never runs beside a snapshot or ahead of a quick command sent before it, and a
// quick command never passes a lifecycle command. The lane stays registered
// while its snapshot runs, even with an empty queue, so a command that arrives
// then still waits for it.
//
// The global concurrency cap (sem) is acquired per-command and only for
// long-running ops; quick commands bypass it (issue #169), so an instant
// ServerCommand for an otherwise-idle server is not delayed by other servers'
// slow hydrate/stop work holding every cap slot. The bypass touches only the
// global cap — the same-server ordering above is unaffected.
//
// A command is checked for expiry immediately before it would start, on both
// paths: a quick command after the lane reaches it, a capped one after it has
// also acquired its slot, since the wait for the slot counts too (issue #3305).
//
// Once the session's stream has dropped, the lane discards every command still
// queued, quick ones included, and exits (issue #3658). The lane does not
// interrupt a command already executing, but its handler sees d.ctx cancelled:
// a Bedrock tunnel Open or Close that has not yet reached the tunneler does
// nothing, and a ctx-bound step such as a TunnelDial's dial is cut short.
func (d *dispatcher) runLane(serverID string, l *lane) {
	// snapshot is closed once the SnapshotTrigger this lane started has finished;
	// nil while none runs.
	var snapshot chan struct{}
	for {
		d.mu.Lock()
		if len(l.queue) == 0 && snapshot == nil {
			delete(d.lanes, serverID)
			d.mu.Unlock()
			return
		}
		if len(l.queue) == 0 || (snapshot != nil && !passesSnapshot(l.queue[0].cmd.Kind)) {
			d.mu.Unlock()
			select {
			case <-snapshot:
				snapshot = nil
			case <-l.wake:
			case <-d.ctx.Done():
				d.removeLane(serverID)
				return
			}
			continue
		}
		q := l.queue[0]
		l.queue = l.queue[1:]
		d.mu.Unlock()
		cmd := q.cmd

		// A dead-generation lane (stream already dropped) runs nothing more, quick
		// or capped: the API failed its commands at teardown, no result can reach
		// it, and a stale one run now would act after a newer session's commands
		// (issue #3658). Bailing here also keeps it from taking a worker-wide cap
		// slot (issue #1617).
		if d.ctx.Err() != nil {
			d.removeLane(serverID)
			return
		}

		switch {
		case isQuickCommand(cmd.Kind):
			if o, ok := d.r.expired(q); ok {
				d.r.emitResult(d.ctx, d.results, o)
				continue
			}
			d.r.emitResult(d.ctx, d.results, d.r.handle(d.ctx, cmd))
		case cmd.Kind == "SnapshotTrigger":
			snapshot = make(chan struct{})
			go func(done chan struct{}) {
				defer close(done)
				d.runCapped(q)
			}(snapshot)
		default:
			if !d.runCapped(q) {
				d.removeLane(serverID)
				return
			}
		}
	}
}

// runCapped runs a command that takes a slot of the Worker-wide cap: it waits
// for a slot, answers EXPIRED when the command's budget ran out meanwhile, and
// otherwise runs it. It reports false when the session ended before a slot came
// free.
func (d *dispatcher) runCapped(q queuedCommand) bool {
	select {
	case d.r.sem <- struct{}{}:
	case <-d.ctx.Done():
		return false
	}
	if o, ok := d.r.expired(q); ok {
		<-d.r.sem
		d.r.emitResult(d.ctx, d.results, o)
		return true
	}
	d.r.emitResult(d.ctx, d.results, d.r.handle(d.ctx, q.cmd))
	<-d.r.sem
	return true
}

// passesSnapshot reports whether a command kind may run while a SnapshotTrigger
// queued ahead of it for the same server is still running (issue #3659). A
// snapshot neither starts nor stops the server, so a join or a console line gets
// the same answer beside it as after it. The other quick kinds keep their place.
// A Bedrock player's join rides the tunnel already open, not a command, so
// OpenBedrockTunnel and CloseBedrockTunnel are sent on state changes that nobody
// waits on, and a ReclaimDeletedServer run beside a stopped server's snapshot
// would find the id reserved and skip it.
func passesSnapshot(kind string) bool {
	return kind == "ServerCommand" || kind == "TunnelDial"
}

// isQuickCommand reports whether a command kind is an instant op that bypasses
// the global concurrency cap. ServerCommand qualifies: it sends one console/RCON
// line to an already-running server and returns at once. TunnelDial qualifies too
// (RELAY.md Section 5): it dials the relay, completes the token handshake, and
// returns once the splice is established — the long-lived splice runs on its own
// goroutines off the lane, so the command itself is instant and a join must not
// queue behind a hydrate (issue #958). OpenBedrockTunnel/CloseBedrockTunnel
// qualify for the same reason (docs/app/BEDROCK_TUNNEL.md, issue #1546): Open
// returns once the tunnel is registered, and its dial/handshake/reconnect-with-
// backoff run off the lane on the tunnel's own long-lived context, so neither
// command should queue behind a hydrate. ReclaimDeletedServer qualifies too (issue
// #3679): it hands the reclaim to the handler's background work and returns. Every
// other server-scoped kind
// (StartServer/StopServer/RestartServer, HydrateTrigger/SnapshotTrigger, and the
// file ops) can run long and stays bounded by the cap (issue #169). The bypass
// keeps per-server FIFO: it changes only whether a lane acquires a cap slot for a
// command, never the order in which a server's commands run.
func isQuickCommand(kind string) bool {
	switch kind {
	case "ServerCommand", "TunnelDial", "OpenBedrockTunnel", "CloseBedrockTunnel", "ReclaimDeletedServer":
		return true
	default:
		return false
	}
}

// removeLane drops a lane that never started draining (ctx already cancelled).
func (d *dispatcher) removeLane(serverID string) {
	d.mu.Lock()
	delete(d.lanes, serverID)
	d.mu.Unlock()
}

// laneCount reports the number of live lanes on the active stream's dispatcher,
// for tests asserting idle teardown. It is zero when no stream is being served.
func (r *Runner) laneCount() int {
	r.mu.Lock()
	disp := r.dispatcher
	r.mu.Unlock()
	if disp == nil {
		return 0
	}
	disp.mu.Lock()
	defer disp.mu.Unlock()
	return len(disp.lanes)
}
