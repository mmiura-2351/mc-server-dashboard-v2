// Package instancemanager is the Worker use case that turns control-plane
// lifecycle/console commands into ExecutionDriver calls and surfaces observed
// state transitions back onto the session (CONTROL_PLANE.md Section 5/6). It
// implements session.CommandHandler. It tracks one running instance per server
// id and owns the per-server working dir under the scratch root.
//
// Working-set posture: HydrateTrigger pulls the server's working set from the
// API data plane into scratchDir/<server_id> before launch; the API issues it
// before StartServer (FR-DATA-4). A server with no published working set yet
// hydrates to an empty dir (the endpoint is 204). SnapshotTrigger pushes the
// working set back. Hydrate/snapshot are long-running and run off the session's
// serial receive loop (issue #95); the session bounds their concurrency.
package instancemanager

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"math/rand/v2"
	"os"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/sys/unix"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/regioncheck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/scratchformat"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/javaproperties"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/nofollow"
)

// controlFunc opens an execution.ServerControl (RCON) for a running server,
// used by ServerCommand forwarding. driver is the execution driver that runs the
// server (the one recorded on its StartServer command), so the dial host can be
// resolved per the driver's topology — a container driver with a configured
// network reaches RCON over the network, every other driver over the host
// loopback (issue #218). mcVersion is the server's Minecraft version (the one on
// the same StartServer command), which decides the charset its server.properties
// -- and so the RCON password -- is read in (issue #3116).
type controlFunc func(ctx context.Context, serverID, driver, mcVersion string) (execution.ServerControl, error)

// resilientControl wraps a ServerControl and auto-redials on ErrConnBroken
// (#919). The rcon client poisons the connection on any Execute error, so a
// multi-command bracket (save-off → save-all → save-on, or the stop sequence)
// loses all commands after the first failure. This wrapper transparently
// redials once per Execute call so trailing commands in a bracket survive a
// mid-sequence timeout or error.
type resilientControl struct {
	inner    execution.ServerControl
	dial     func(ctx context.Context) (execution.ServerControl, error)
	logger   *slog.Logger
	serverID string
	// clock times each command into trips (issue #4038): any wait for another
	// connection's command to the same server to finish (the server's RCON gate,
	// issue #4257), plus the command's own round trip on the wire. It does not
	// time the redial in front of it.
	clock session.Clock
	trips rconRoundTrips
}

func (r *resilientControl) Execute(ctx context.Context, line string) (string, error) {
	reply, err := r.timed(ctx, line)
	if err == nil || !errors.Is(err, execution.ErrConnBroken) {
		return reply, err
	}
	r.logger.Warn("rcon connection poisoned; redialing for next command",
		"server_id", r.serverID, "line", line)
	_ = r.inner.Close()
	fresh, dialErr := r.dial(ctx)
	if dialErr != nil {
		return "", fmt.Errorf("redial after broken connection: %w", dialErr)
	}
	r.inner = fresh
	return r.timed(ctx, line)
}

// timed runs line on the current connection and records its round trip, unless
// the connection was already poisoned: then nothing went out.
func (r *resilientControl) timed(ctx context.Context, line string) (string, error) {
	start := r.clock.Now()
	reply, err := r.inner.Execute(ctx, line)
	if !errors.Is(err, execution.ErrConnBroken) {
		r.trips[line] = r.clock.Now().Sub(start)
	}
	return reply, err
}

func (r *resilientControl) Close() error { return r.inner.Close() }

// rconRoundTrips is how long each command of a quiesce or a stop flush took,
// keyed by command line and timed on the manager's clock (issue #4038): any wait
// for another connection's command to the same server to finish (the server's
// RCON gate, issue #4257), plus the command's own round trip on the wire. The
// bracket's log lines carry it. rcon's 30 s per-leg ceiling bounds only the
// round trip, so a value above 30 s means the command first waited for the
// gate. A command refused on a poisoned connection has no entry. One that
// failed has the time it took to fail, its wait for the gate included.
type rconRoundTrips map[string]time.Duration

// attr is the round trips as save_off_ms, save_all_ms and save_on_ms. Its group
// has no key, so a handler writes them as top-level fields.
func (r rconRoundTrips) attr() slog.Attr {
	var attrs []slog.Attr
	for _, f := range [...]struct{ line, key string }{
		{"save-off", "save_off_ms"}, {"save-all", "save_all_ms"}, {"save-on", "save_on_ms"},
	} {
		if d, ok := r[f.line]; ok {
			attrs = append(attrs, slog.Int64(f.key, d.Milliseconds()))
		}
	}
	return slog.Attr{Value: slog.GroupValue(attrs...)}
}

// Transfer is the data-plane Port: move a server's working set between the API's
// authoritative Storage and the local working dir (FR-DATA-3/4). The trigger
// command carries the URL + token; the bytes ride the HTTP data plane, off the
// control-plane stream (CONTROL_PLANE.md Section 5).
type Transfer interface {
	// Hydrate downloads the working set from url into workingDir (an empty/204
	// response leaves it empty), naming workerID as the Worker it is for: the API
	// serves it only to the Worker the server is assigned to (issue #4005). It
	// returns the authoritative store GENERATION the API served (the value of its
	// response header, issue #763); 0 when the header is absent (a server with no
	// published snapshot, or an older API). On a 200 it writes marker(generation) as
	// the generation marker into the unpacked tree before swapping it in (issue
	// #917); marker renders the signed form (issue #3349).
	Hydrate(ctx context.Context, url, token, workingDir, workerID string, marker func(gen uint64) []byte) (uint64, error)
	// PackSnapshot packs workingDir into a tar spool file and returns its path.
	// The returned cleanup function removes the spool; the caller must invoke it
	// when the spool is no longer needed. Only the pack reads the working
	// directory, so the caller can release the quiesce bracket after PackSnapshot
	// returns (issue #1710).
	PackSnapshot(ctx context.Context, workingDir string) (spoolPath string, cleanup func(), err error)
	// UploadSnapshot streams the spool file at spoolPath to url, declaring
	// baseGeneration and workerID for the API's publish-time generation guard
	// (issue #847). It returns the NEW store generation the publish produced.
	UploadSnapshot(ctx context.Context, url, token, spoolPath string, baseGeneration uint64, workerID string) (uint64, error)
	// Snapshot packs workingDir and uploads it to url, declaring baseGeneration as
	// the store generation this working set was hydrated from (issue #847) and
	// workerID as this Worker's own id (issue #847 bug 3): the API refuses the publish
	// if the store has since advanced past baseGeneration AND current was published by
	// a different worker. It returns the NEW authoritative store generation the publish
	// produced (the value of the API's response header, issue #763); 0 when the header
	// is absent (an older API).
	Snapshot(ctx context.Context, url, token, workingDir string, baseGeneration uint64, workerID string) (uint64, error)
}

// TunnelDialer is the relay dial-back Port (RELAY.md Section 5): for one player
// session it dials the relay's tunnel listener over TLS, presents the token, dials
// the local server's game port as its container was published with it, and
// splices the two. Dial returns once
// the splice is established (or with an error on dial/handshake failure); the
// splice runs on the adapter's own long-lived context, off this command, and is
// torn down on Worker shutdown.
type TunnelDialer interface {
	Dial(ctx context.Context, spec TunnelSpec) error
}

// TunnelSpec carries everything one TunnelDial needs: the local server (whose
// published game port the dialer resolves) and the relay endpoint, token, and
// optional CA bundle to dial back to (RELAY.md Section 5).
type TunnelSpec struct {
	ServerID string
	Endpoint string
	Token    string
	CAPEM    string
}

// BedrockTunneler is the Bedrock relay QUIC tunnel Port
// (docs/app/BEDROCK_TUNNEL.md, issue #1546): Open starts — or, for a repeated
// spec, idempotently confirms — the per-server QUIC tunnel that forwards
// RakNet datagrams to the container's Geyser port, reconnecting with backoff
// while it drops; Close tears it down gracefully (CONNECTION_CLOSE plus every
// per-flow socket). Both run off the caller: Open returns once the tunnel is
// registered, not once the handshake completes, and Close only signals
// teardown, so neither blocks the calling command. An OpenBedrockTunnel calls
// Open, and a CloseBedrockTunnel or a crash calls Close, with the Manager's mu
// held (handleOpenBedrockTunnel, handleCloseBedrockTunnel, forwardStatus; issue
// #3729), so neither may block or call back into the Manager.
type BedrockTunneler interface {
	Open(spec BedrockTunnelSpec) error
	Close(serverID string)
}

// BedrockTunnelSpec carries everything one OpenBedrockTunnel needs
// (docs/app/BEDROCK_TUNNEL.md Section 3): the relay's Bedrock tunnel endpoint,
// the public port it binds for this server, the tunnel-lifetime credential,
// and the optional CA bundle to verify the relay's QUIC certificate.
type BedrockTunnelSpec struct {
	ServerID      string
	RelayEndpoint string
	BedrockPort   uint32
	Token         string
	CAPEM         string
}

// systemClock is the default wall-clock used for the metrics ticker when
// WithMetrics injects no other clock. It satisfies session.Clock with stdlib
// time so the application layer stays adapter-free (ARCHITECTURE.md Section 2).
type systemClock struct{}

func (systemClock) Now() time.Time                         { return time.Now() }
func (systemClock) After(d time.Duration) <-chan time.Time { return time.After(d) }
func (systemClock) NewTimer(d time.Duration) session.Timer { return systemTimer{time.NewTimer(d)} }

// systemTimer adapts *time.Timer to session.Timer for the default clock.
type systemTimer struct{ t *time.Timer }

func (t systemTimer) C() <-chan time.Time   { return t.t.C }
func (t systemTimer) Reset(d time.Duration) { t.t.Reset(d) }
func (t systemTimer) Stop()                 { t.t.Stop() }

// defaultMetricsInterval is the metrics-sampling cadence when WithMetrics is not
// wired (or given a non-positive interval). It mirrors a typical heartbeat
// cadence so a server's resource picture stays roughly fresh (FR-MON-3).
const defaultMetricsInterval = 15 * time.Second

// Manager tracks running instances and dispatches commands to their drivers.
type Manager struct {
	drivers     map[string]execution.ExecutionDriver
	scratchDir  string
	regions     regioncheck.Checker
	openControl controlFunc
	transfer    Transfer
	tunnel      TunnelDialer
	bedrock     BedrockTunneler
	logger      *slog.Logger
	// workerID is this Worker's own id, stamped on a snapshot publish so the API's
	// publish-time generation guard can tell a same-Worker re-publish from a
	// different-Worker stale publish (issue #847 bug 3). Empty until WithWorkerID is
	// called (older wiring / tests): the guard then treats the publisher as unknown.
	workerID string

	// genKey signs every generation marker this manager writes and verifies every one
	// it reads (issue #3349). It is unusable until WithGenerationKey is called: no
	// marker is believed then, so every held set is advertised at generation 0.
	genKey *GenerationKey

	clock           session.Clock
	metricsInterval time.Duration

	// fsckRetryDelay is the backoff between pre-pack fsck attempts for a RUNNING
	// server's periodic snapshot (#907). A non-chunk writer can still tear a region
	// just after the async save settles, so a transient torn read must not veto the
	// snapshot; the check is retried snapshotFsckAttempts times with this delay. It
	// is a field (not a const) so tests can shrink it to zero; the stopped-server
	// (at-rest, fail-closed) path does not retry. Defaulted in New.
	fsckRetryDelay time.Duration

	// settlePollInterval / settleBudget tune the quiesce settle-wait for a RUNNING
	// server's periodic snapshot (#907): after the async save-all, the working set's
	// .mca files are polled every settlePollInterval and considered settled once two
	// consecutive scans observe identical (mtime, size) for every region file, bounded
	// by settleBudget (snapshotSettleCap). The stop flush's settle is bounded by its
	// context instead, and uses settleBudget only when that context has no deadline
	// (flushBeforeStopWithDriver). They are fields (not consts) so tests can shrink
	// them, mirroring fsckRetryDelay. Defaulted in New.
	settlePollInterval time.Duration
	settleBudget       time.Duration

	// scanRegion reads the (mtime, size) of a working set's .mca files for the
	// settle-wait. It is a field defaulted to scanRegionState in New so a test can
	// inject a deterministic "still changing" / "now stable" sequence without racing
	// the real filesystem.
	scanRegion func(root string) (regionState, error)

	// snapshotAfterRunningCheck, when non-nil, runs between handleSnapshot's
	// UNRESERVED running check and the stopped path's reserve() -- the window in
	// which a start can register an instance and turn that reserve() into the
	// "already running" INVALID_STATE refusal. Production leaves it nil; the
	// contract test sets it so the {SnapshotTrigger, snapshot_reserve_race} row of
	// proto/contract/command_error_contract.json is driven by the real interleaving
	// instead of asserted by prose (issue #2472). A field, not a package var, so it
	// belongs to the manager under test -- mirroring scanRegion above.
	snapshotAfterRunningCheck func(serverID string)

	// readWorkingDir lists a stopped id's working dir for the snapshot's
	// working-set guard, and readGeneration reads the marker the snapshot declares
	// as its base generation. Both are defaulted in New (os.ReadDir,
	// recordedGeneration) so a test can stall them where storage would (issue
	// #3511), mirroring scanRegion above.
	readWorkingDir func(dir string) ([]os.DirEntry, error)
	readGeneration func(key *GenerationKey, workingDir, serverID string, log *slog.Logger) uint64

	// syncfs and fsyncFd are the system calls the running-id snapshot makes its
	// working set durable with (syncOps), and markerTempSuffix names each generation-
	// marker temp this manager writes. New sets them to unix.Syncfs, unix.Fsync and
	// randomMarkerTempSuffix. They are fields, not package vars, so they belong to the
	// manager under test (issue #4017): the snapshot's committed tail may outlive its
	// command, so a test that wrote shared state could race a tail still reading it.
	syncfs           func(fd int) error
	fsyncFd          func(fd int) error
	markerTempSuffix func() string

	// snapshotContextHook, when non-nil, replaces snapshotContext so a test can end a
	// snapshot command's deadline at a chosen moment instead of by the clock.
	// snapshotBodyExited runs once a snapshot's body has exited, and
	// snapshotReleased once its attempt has released the id's claim, which also
	// waits for the handler's recovery work (issue #3511). Production leaves all
	// three nil.
	snapshotContextHook func(ctx context.Context, running bool) (context.Context, context.CancelFunc)
	snapshotBodyExited  func(serverID string)
	snapshotReleased    func(serverID string)

	// orphanProbeInterval / orphanProbeMaxInterval are the failed-stop-orphan
	// converger's probe cadence and its exponential-backoff cap (issue #2475).
	// They are fields (not consts) so tests can shrink them to milliseconds,
	// mirroring fsckRetryDelay. Defaulted in New; the waits go through m.clock.
	orphanProbeInterval    time.Duration
	orphanProbeMaxInterval time.Duration

	// shutdown is cancelled by Close and is the lifetime the background goroutines
	// the manager owns run under — the orphan convergers (issue #2493), the status
	// dispatcher, and the per-instance status/log/metrics pumps (issue #2777). Each
	// parks on it alongside whatever it normally waits for, so closing the manager
	// ends everything it started instead of leaving goroutines running against a
	// manager nobody owns any more. Two manager-owned goroutines do not park on it
	// that way, for different reasons: the metrics pump's teardown watcher parks on
	// the instance's done channel, so the cancellation reaches it one hop away,
	// through the status pump whose return closes that channel; and the
	// deleted-scratch reclaim reads it only at the top of its per-id loop, after a
	// release and before the next reserve (issue #2933), so the id already in
	// flight runs to its release uninterruptibly and Close reaches that one by
	// waiting (issue #2878).
	// background counts every one of them — both of those included — so Close can
	// join them: "signalled" is not "gone", and a signal a goroutine cannot act on
	// yet still has to be waited out. A converger caught mid-round is still driving
	// driver calls, and a pump past its WaitGroup Done still holds its frame.
	// background also counts each StopServer and restart stop leg executing on a
	// command lane, a goroutine the manager did not start (joinStop, issue #3168).
	// A restart's relaunch also runs under shutdown, on its command's lane rather
	// than a goroutine of the manager's, so it outlives the session that sent it
	// (issue #3304). Close cancels it, but background does not count it, so Close
	// does not wait for it.
	shutdown       context.Context
	stopBackground context.CancelFunc
	background     sync.WaitGroup

	// transferDeadlineNanos bounds a single data-plane transfer (snapshot upload /
	// hydrate download) Worker-side (issue #874). The session pushes it from the
	// RegisterAck after registration (SetTransferDeadline); the hydrate/snapshot
	// handlers apply it as a per-transfer context deadline. It is read on lane
	// goroutines and written on the session goroutine, so it is atomic. 0 (an
	// older API, or before the first ack) leaves the transfer unbounded as before.
	transferDeadlineNanos atomic.Int64

	// skippedScratchNames records the scratch-root directory names HeldServers has
	// already logged as not being server ids (issue #3395), so each is logged once.
	skippedScratchNames sync.Map

	mu        sync.Mutex
	instances map[string]execution.Instance
	// startCmds remembers the StartServer command per running server so a
	// RestartServer (which carries no driver/version) can relaunch with the same
	// spec.
	startCmds map[string]session.Command
	// orphans remembers instances whose driver Stop failed (could not confirm
	// termination, issue #211): take() already evicted them from instances, so a
	// retry stop would otherwise find no tracked instance and return
	// SERVER_NOT_FOUND, which the API's stop convergence reads as "no live process"
	// and unassigns — over a process/container that may still be lingering (issue
	// #251). Keeping the Instance and its driver name here lets a retry re-attempt
	// the driver Stop against the same handle and resolve RCON identically (issue
	// #1712), reporting success only on confirmed termination; until then every
	// other command over the id is refused naming the orphan, so no path claims
	// the server is not running about a process that is probably alive (issue
	// #2466). The refusal CODE splits by whether the refused command will succeed
	// once the orphan converges (issue #2476): BUSY for start / hydrate /
	// stopped-id snapshot through reserve, which the API retries until it is let
	// through; INVALID_STATE for restart through takeRunningReserve and console /
	// relay tunnel dial / Bedrock tunnel open through notRunningRefusal, which are
	// refused for what the state IS and are never executed later. CloseBedrockTunnel is
	// the deliberate exception: it takes no running check and stays a success, so
	// a tunnel that outlived its server can still be torn down. The instance's
	// status pump clears the record if the orphan finally exits on its own, and
	// the per-id converger (issue #2475) drives it to a settled outcome meanwhile
	// instead of leaving the id guarded until an operator intervenes.
	orphans map[string]orphanEntry
	// converging marks server ids that already have a convergeOrphan goroutine
	// running, so the orphan its own retry stop re-records does not spawn a second
	// one (issue #2475). It is claimed with the record in recordOrphan and cleared
	// in currentOrphan, in the same critical section that observes the record gone,
	// so the flag can never outlive its goroutine or block its successor.
	converging map[string]bool
	// pendingSaveOn names the servers a pre-stop flush MAY have disabled auto-save on
	// and whose stop has not resolved yet — the save-off bracket
	// flushBeforeStopWithDriver opens and only a confirmed termination (nothing to
	// restore) or a SUCCESSFUL restoreSaveOnAfterFailedStop (the survivor) closes; a
	// failed restore leaves it open for the next stop attempt and for Close (issue
	// #3485). It holds the
	// RCON target the restore needs, because by then the instance is evicted from
	// startCmds and controlTargetFor would answer empty (issue #2021).
	//
	// "MAY have" is the honest tense at both ends, and both are deliberate. The entry
	// is written BEFORE save-off goes on the wire, because rcon.Execute writes the
	// command and only then waits for a reply, so a failed round trip does not mean
	// the server did not run it; and it is removed only once a restore has succeeded
	// or termination is confirmed, never before the restore a failed stop triggers.
	// Both ends err towards one redundant, idempotent save-on rather than towards a
	// surviving world that saves nothing.
	//
	// A flush can also be REFUSED an entry, once saveOnSealed is set, and then it does
	// not disable auto-save at all. That is the third side of the same bias: past the
	// seal there is no longer anyone to restore, so the only safe bracket is the one
	// that is never opened.
	//
	// It exists so the bracket can be closed by the WORKER rather than by the next
	// boot (issue #3166). The escalation between the two points is tens of seconds
	// to minutes long — the kill call plus the post-kill exit confirmation after a
	// flush that succeeded, the whole stopDeadline before them after one that did
	// not — and a Worker that goes down inside it leaves a SURVIVING Minecraft
	// container with auto-save off: the container is not a Compose service, so
	// nothing stops it on the way out. Close drains this map and issues the save-on
	// itself, beside its join rather than in front of it and bounded by
	// closingSaveOnTimeout, so its worst-case bound is unchanged — and it also
	// reaches a stop Close does not wait for, one that began only after the
	// shutdown did (#3168).
	pendingSaveOn map[string]saveOnTarget
	// unsettledSaveOff maps each server a save-off may still be in effect on to the
	// GENERATION of its latest one: a flush issued it (marked with its pendingSaveOn
	// entry, before the write) and nothing has settled it since. It is the restore
	// DECISION, where pendingSaveOn is the restore JOB: Close takes the job out of
	// the ledger, but taking it settles nothing, so a stop still in flight must
	// still see the debt (issue #3485).
	//
	// A save-on settles the generations up to the one it covers, whichever path
	// issued it — a failed-stop restore covers the generation current when it
	// starts, a Close restore its entry's — so an older Close success can never
	// settle a newer save-off, while the save-off it did restore stops counting. A
	// confirmed termination settles everything. A settled server is dropped, so the
	// map holds only servers with a save-off in effect. Generations come from
	// saveOffSeq, which is manager-wide and never reused, so a drained target can
	// never be mistaken for a later save-off on the same server.
	unsettledSaveOff map[string]uint64
	saveOffSeq       uint64
	// saveOnSealed forbids any further entry in pendingSaveOn. Close sets it in the
	// same critical section as its LAST read of the ledger, which is what makes that
	// read final: a flush either lands its mark before the seal and is in the map
	// Close took, or observes the seal and does not disable auto-save at all. Without
	// it the drain would need a loop, and the loop's termination would be an argument
	// about whether some other lane can keep re-arming.
	saveOnSealed bool
	// closingSaveOnTimeout bounds each save-on Close issues from pendingSaveOn, and
	// for each running snapshot it cancels (issue #3176), which is the whole of the
	// latency these restores can add to a shutdown. A field (not the const it
	// defaults to) so a test can shrink it, mirroring fsckRetryDelay. Read only by
	// Close, which has already set closed under mu, so it needs no synchronisation
	// of its own.
	closingSaveOnTimeout time.Duration
	// closed records that Close has run, so a command still in flight during
	// shutdown does not spawn a background goroutine nothing will ever join — a
	// converger for an orphan it records (issue #2493), or the pumps for an
	// instance it starts (issue #2777). It is set under the SAME mu that guards
	// every spawn, which is what keeps the WaitGroup honest: a spawn either
	// happens before Close takes the lock (and is counted, so Close waits for it)
	// or observes the flag and does not happen at all — never an Add racing the
	// Wait.
	closed bool
	// reportedDeletes queues the ids the API reported deleted (ReclaimDeletedServer)
	// that the reclaim has not taken yet, and reclaimingReported says whether that
	// reclaim is running (issue #3679). One reclaim runs at a time: a report that
	// arrives while it runs only queues its id, and the running reclaim takes every
	// queued id in its next pass.
	reportedDeletes    []string
	reclaimingReported bool
	// reserved marks a server id as having a mutating lifecycle command in flight so
	// a duplicate re-issued after a stream reconnect cannot overlap the original
	// (issue #780). It is claimed under mu and held across the long operation, then
	// released (or, on a successful start, handed off to the registered instance
	// under the same mu so the id is never unclaimed). A command arriving while the
	// id is reserved is rejected with BUSY (issue #824) — distinct from the settled
	// "already running" INVALID_STATE, since the in-flight command's outcome is not
	// yet known, so the API retries rather than converging on it. Which commands
	// reserve, and over which window:
	//   - StartServer: before driver.Start, until the instance is registered, so a
	//     re-issued duplicate cannot pass the running check and launch a second
	//     process while the original is still mid-driver.Start (the primary window).
	//   - HydrateTrigger: across the transfer, so a re-issued hydrate (or a racing
	//     start/snapshot) cannot write the same working set concurrently.
	//   - StopServer / RestartServer: across the eviction -> stop-confirmed window
	//     (and a restart's relaunch). takeStoppableReserve / takeRunningReserve evict
	//     the instance AND reserve under one mu, so the id stays claimed while the
	//     detached stop confirms termination — a re-sent stop then gets BUSY (#824),
	//     not SERVER_NOT_FOUND, and the API keeps the assignment instead of unassigning
	//     over a still-live process.
	//   - SnapshotTrigger: only the STOPPED-id path (the set is at rest and the API
	//     has typically unassigned), to block a racing hydrate from rewriting the dir
	//     mid-pack, until the snapshot's body exits — which can be after the command
	//     answered at its deadline (issue #3511). A running-id snapshot does NOT
	//     reserve: a live instance already blocks reserve(), and its save-off bracket
	//     is the quiesce.
	// The file handlers (ReadFile / EditFile / ListFiles) act atomically on individual
	// files and take no reservation.
	//
	// Each reservation carries the leg its command is in, which ResyncStatus reports
	// for an id held only by the reservation, and whether it has (issue #3302).
	reserved map[string]reservation
	// runningSnapshots marks a running id whose snapshot body is still alive (issue
	// #3511). It refuses a second running SnapshotTrigger for the id with BUSY, and
	// nothing else: a running snapshot takes no reservation (above), so a stop or a
	// restart still proceeds over a body that is stuck. The body clears it on exit.
	runningSnapshots map[string]bool
	// snapshotSaveOffs holds each running snapshot whose quiesce has armed its
	// save-off, until the attempt releases its runningSnapshots mark (issue #3176).
	// Close reads it once, in the critical section that sets closed, and cancels each
	// attempt before it restores the save-on that attempt owes. That one read is
	// final: a quiesce arms under the same mu and is refused once closed is set, so
	// it then sends no save-off at all. The mark admits one attempt per running id,
	// so one entry per id is enough.
	snapshotSaveOffs map[string]*snapshotAttempt
	// bootSwept names the servers whose containers this boot's orphan sweep removed
	// (WithSweptServers). The first ResyncStatus reports them stopped and clears it,
	// so the report is made once per boot (issues #3486, #3514).
	bootSwept []string

	// workingSetLocks holds each server id's working-set lock (workingSetLock), which
	// keeps the Worker's own renames out of the driver's hand-over walk (issue #3371).
	// The reservation above cannot do that: a Forge install's supervisor walks the
	// working set again, long after the start that launched it released the id, and
	// the running-id snapshot's marker stamp holds no reservation at all.
	//
	// The walk proves a multiply-linked file is the working set's own by counting its
	// names, so a name that moves under it is counted twice. Whatever publishes a name
	// by renaming a temporary one therefore holds the lock from before the temporary
	// name exists until after the rename: an EditFile, and both generation-marker
	// stamps. Nothing else the Worker does moves a name inside a working set — a
	// hydrate and the scratch GC replace or remove the whole tree, and only add or
	// remove names within one, which the walk's link-count check already covers.
	//
	// It is a lock that is WAITED for, not a refusal like the reservation: what it
	// excludes is one pass over the tree or one small file write, never a transfer or
	// a daemon call, and the supervisor's walk has no command to refuse. The wait is
	// bounded all the same (lockWorkingSet): a walk over a huge or stalled tree must
	// not keep a command, its lane and its command slot for as long as it runs. A lock
	// is created on first use and kept for the life of the manager.
	workingSetLocks map[string]*execution.WorkingSetLock
	// workingSetLockWait bounds a command's wait for a working-set lock. A field (not
	// the const it defaults to) so a test can shrink it, mirroring fsckRetryDelay.
	workingSetLockWait time.Duration
	// workingSetLockContended, when non-nil, runs once a command has found a
	// working-set lock held and before it starts waiting. Production leaves it nil; a
	// test sets it to act while the command is known to be waiting, mirroring
	// snapshotAfterRunningCheck.
	workingSetLockContended func(serverID string)

	// sweepingSlot marks a server id whose .displaced-<id> slot a displaced sweep is
	// currently deciding about — from the Lstat that finds the tree through the rename
	// out of the slot to the put-back or the commit to remove (issue #3118, PR #3121
	// review round 3). Only that window is claimed, not the world-sized traversal that
	// follows it.
	//
	// It exists because the slot holds ONE tree and two sweeps for one id can reach it
	// at once: running-id snapshots take no reservation (#829 item 4), so an old dropped
	// stream's sweep can overlap a newer one's. While both are past their rename,
	// whatever one of them puts back occupies the slot against the other — and the other
	// may be holding the hydrate's live recovery copy, which then goes under .sweeping-
	// for the next boot to delete. No rule about the individual trees closes that: a tree
	// whose classification FAILED is retained on purpose (putBackSweptTree), and that
	// retention is what costs the other tree.
	//
	// The claim is NON-BLOCKING: a sweep that finds the id claimed declines, renaming
	// nothing and leaving the tree where it is. Declining is the established posture for
	// this GC — a declined sweep leaks one tree until the next successful snapshot
	// reclaims it (#906/#2291) — and it keeps a sweep from waiting on another sweep's
	// filesystem work. It is NOT the per-id reservation #829 item 4 declined: that one
	// would span a whole running-id snapshot and reject concurrent commands with BUSY,
	// while this is in-process, covers a handful of syscalls in the GC tail, and refuses
	// no command.
	sweepingSlot map[string]bool

	// events/logs/metrics are the merged streams the session forwards. Per-instance
	// pumps fan their events into them (FR-MON-2, FR-MON-3).
	events  chan session.StatusEvent
	logs    chan session.LogEvent
	metrics chan session.MetricsEvent

	// Status coalescing (issue #96): observed_state must converge to the latest
	// state per server even under sink backpressure, so status events are never
	// dropped. When the events sink is full, the newest status for a server
	// replaces any older pending one (latest-state-wins) in pendingStatus, and a
	// single statusDispatcher goroutine drains it into events as the sink admits.
	// coalescing marks a server whose status is being funneled through the
	// dispatcher; while set, every status for that server is routed through the
	// pending slot so a fast-path send can never overtake an in-flight dispatch
	// (order is preserved per server). dirtyStatus is the FIFO of servers awaiting
	// dispatch. statusNotify wakes the dispatcher (capacity 1: a coalesced signal).
	//
	// Lock order: mu before statusMu. ResyncStatus, the orphan converger's
	// reports, a launch's registration, a confirmed stop's handoff and a crash's
	// release hold the two together (issues #3587, #3596, #3597); nothing takes mu
	// while holding statusMu, and nothing that holds statusMu blocks: the queueing
	// in queueStatusLocked never waits on the sink, and an instance's Status and
	// Terminal, which are read there, never wait either (execution.Instance).
	statusMu      sync.Mutex
	pendingStatus map[string]session.StatusEvent
	coalescing    map[string]bool
	dirtyStatus   []string
	statusNotify  chan struct{}

	// forwarding holds each instance whose status pump may still forward events
	// for its id (issue #3597). An instance enters it in the critical section that
	// registers it, and leaves it when its pump forwards its terminal state or
	// exits, or when a handoff supersedes it (supersedeLocked): a stop that
	// confirmed its termination, or the orphan converger's retirement of its record.
	// The pump forwards an event only while its instance is here, checked under
	// statusMu when the event is queued, so nothing an old instance's pump still
	// holds can be queued after the events of the leg or the instance that took
	// its id over. Guarded by statusMu.
	forwarding map[execution.Instance]struct{}

	// beforeResyncReport, when non-nil, runs between ResyncStatus's read of an id's
	// state and the queueing of its report, so a test can try to end a command at
	// that point (issue #3587). Production leaves it nil. It runs under mu and
	// statusMu, so it must take neither.
	beforeResyncReport func(serverID string)

	// beforeOrphanReport, when non-nil, runs just before the orphan converger
	// queues a report for an id (issue #3596), so a test can try to end the
	// orphan's process or start a replacement at that point. Production leaves it
	// nil. It runs under mu and statusMu, so it must take neither.
	beforeOrphanReport func(serverID string)

	// beforePumpForward, when non-nil, runs in an instance's status pump between
	// its read of an event and the forwarding of it (issue #3597), so a test can
	// delay an old instance's pump across a handoff. Production leaves it nil. It
	// runs with no lock held.
	beforePumpForward func(inst execution.Instance, ev execution.StatusEvent)

	// beforeCrashReport, when non-nil, runs in a crashed instance's pump between
	// the release of its id and the queueing of its crash (issue #3597), so a test
	// can start a replacement at that point. Production leaves it nil. It runs
	// under mu and statusMu, so it must take neither.
	beforeCrashReport func(serverID string)
}

// New builds a Manager. drivers maps an advertised driver name to its adapter;
// scratchDir is the working-set root (worker.scratch_dir); regions is the region
// check a snapshot runs before it packs; openControl opens RCON for ServerCommand
// forwarding.
func New(drivers map[string]execution.ExecutionDriver, scratchDir string, regions regioncheck.Checker, openControl controlFunc) *Manager {
	m := &Manager{
		drivers:            drivers,
		scratchDir:         scratchDir,
		regions:            regions,
		openControl:        openControl,
		logger:             slog.Default(),
		clock:              systemClock{},
		metricsInterval:    defaultMetricsInterval,
		fsckRetryDelay:     defaultFsckRetryDelay,
		settlePollInterval: defaultSettlePollInterval,
		settleBudget:       snapshotSettleCap,
		scanRegion:         scanRegionState,
		readWorkingDir:     os.ReadDir,
		readGeneration:     recordedGeneration,
		syncfs:             unix.Syncfs,
		fsyncFd:            unix.Fsync,
		markerTempSuffix:   randomMarkerTempSuffix,
		genKey:             &GenerationKey{},
		runningSnapshots:   map[string]bool{},
		snapshotSaveOffs:   map[string]*snapshotAttempt{},
		instances:          map[string]execution.Instance{},
		startCmds:          map[string]session.Command{},
		orphans:            map[string]orphanEntry{},
		reserved:           map[string]reservation{},
		workingSetLocks:    map[string]*execution.WorkingSetLock{},
		workingSetLockWait: defaultWorkingSetLockWait,
		sweepingSlot:       map[string]bool{},
		events:             make(chan session.StatusEvent, 32),
		logs:               make(chan session.LogEvent, 256),
		metrics:            make(chan session.MetricsEvent, 32),
		pendingStatus:      map[string]session.StatusEvent{},
		coalescing:         map[string]bool{},
		statusNotify:       make(chan struct{}, 1),
		forwarding:         map[execution.Instance]struct{}{},

		orphanProbeInterval:    defaultOrphanProbeInterval,
		orphanProbeMaxInterval: defaultOrphanProbeMaxInterval,
		converging:             map[string]bool{},
		pendingSaveOn:          map[string]saveOnTarget{},
		unsettledSaveOff:       map[string]uint64{},
		closingSaveOnTimeout:   closingSaveOnTimeout,
	}
	m.shutdown, m.stopBackground = context.WithCancel(context.Background())
	m.goBackground(m.statusDispatcher)
	return m
}

// goBackground starts fn as a goroutine the manager owns and Close joins. It
// reports whether the goroutine was started: a CLOSED manager starts nothing,
// because Close has already run the Wait that a later Add would race — and,
// with the counter back at zero, panic against. The Add happens under the SAME
// mu that Close sets closed under, so a start either lands before Close takes
// the lock and is therefore waited for, or does not happen at all.
//
// recordOrphan performs the same Add inline rather than calling this: its spawn
// decision must also claim the per-id converging flag, and both have to be taken
// in one critical section.
func (m *Manager) goBackground(fn func()) bool {
	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return false
	}
	m.background.Add(1)
	m.mu.Unlock()
	go func() {
		defer m.background.Done()
		fn()
	}()
	return true
}

// joinStop counts a stop that is about to run on a command lane in the work Close
// joins, so a shutdown waits for a StopServer or a restart's stop leg exactly as it
// waits for the converger's retry stop (issue #3168): both run the same
// attemptStop. The caller runs the returned func once the stop has returned. On a
// closed manager it counts nothing and returns a no-op, for the reason goBackground
// gives: the Add happens under the mu Close sets closed under, so a stop that
// registers before Close takes the lock is waited for, and one that registers
// later runs unjoined, its kill still handed to the driver's backend.
func (m *Manager) joinStop() (done func()) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.closed {
		return func() {}
	}
	m.background.Add(1)
	return m.background.Done
}

// Close ends EVERY goroutine the manager started and waits for them to exit: the
// failed-stop-orphan convergers (issue #2493), the status dispatcher New starts,
// the deleted-scratch reclaims ReclaimDeletedScratches and a delete report start
// (issues #2878, #3679), and the per-instance status/log/metrics pumps startPumps
// starts (issue #2777).
// Nothing joined the latter group before, and none of them ended on their own: a
// pump parks on an instance channel that a server still running never closes, and
// the dispatcher parks on a notify channel nothing ever closes. In the Worker that
// only ever showed up at process exit; in the test binary, where a manager's
// lifetime is one test, one package run left ~91k of them parked against managers
// their tests had finished with.
//
// The wait is the point: a converger caught mid-round is inside a driver call, so
// returning on the signal alone would leave exactly the window this closes. The
// probe is bound to the same cancelled context and returns at once, but a stop
// already in flight is not interruptible by design — the driver detaches the
// escalation from its caller's context so a dropped stream cannot abandon a
// half-stopped container (issue #770) — so Close can take that stop's remaining
// budget to return. That holds for a converger's retry stop and, through joinStop,
// for a StopServer or a restart's stop leg executing on a command lane (issue
// #3168): all three run the same attemptStop. Waiting out a stop the Worker is
// already driving is the right end of that trade: the alternative is exiting while
// a SIGKILL escalation is half-issued. The pumps and the dispatcher add nothing to
// that bound: each parks on the shutdown alongside its own wait and leaves at
// once. A reclaim in flight
// does add to it, for the same reason and by the same trade, but only for the ONE
// id it is on: that id's body is uninterruptible filesystem work, and the
// alternative is exiting mid-RemoveAll and leaving a half-removed working set
// behind (issue #2878). The ids after it cost nothing — the reclaim reads the
// shutdown at the top of its per-id loop, where it holds neither a reservation nor
// a half-done removal, and returns (issue #2933). The reservation it holds across
// the in-flight id is NOT part of the trade — reserved is in-memory and dies with
// the process.
//
// WHAT IS IN FLIGHT IS DROPPED, deliberately, and this changes nothing an operator
// or the API can observe. Close runs after the session runner has returned
// (main.go), so by then nothing drains the merged status/log/metrics streams —
// which is also why the dispatcher must observe the shutdown ON ITS SEND and not
// only between events, or a full sink would hold Close forever. The alternative,
// draining first, would deliver into channels no session reads, and before this
// the same events died with the process anyway. Each site states its own drop:
// pump, logPump, metricsPump, statusDispatcher.
//
// THIS WAIT IS WHAT compose.yaml's stop_grace_period ON THE WORKER IS SIZED FOR
// (issue #2934, owner decision 2026-09-23). Under compose the process gets that
// long between SIGTERM and SIGKILL, and the two numbers are a pair: change this
// bound and the compose value is wrong, and vice versa.
//
// The bound is 550 s (CloseBound). A stop already inside inst.Stop costs
// flushTimeout + stopDeadline + the kill call + the post-kill exit confirmation +
// restoreSaveTimeout (90 + 370 + 30 + 30 + 30 s at the containerdriver defaults;
// stopDeadline is the progress-aware stop's 360 s cap plus 10 s, issue #3436).
// Those last three ADD rather than share: the kill runs on a context detached from
// stopDeadline so it reaches the daemon even when the earlier phases consumed the
// whole budget, and waitExitDone honours no context at all. Stops in flight run
// side by side, so several cost what the longest one does. The one reclaim id in
// flight costs a RemoveAll per tree instead (3.4 s for a 4 GB / 21k-file working
// set, measured warm on ext4). Docker's 10 s default cut both.
//
// ONE LEG IS WHY THE VALUE EXISTS, and the other two are honest about not needing
// it:
//
//   - reserved, orphans and converging are in-memory and die with the process
//     either way — at 10 s or at 550 s.
//   - a reclaim cut anywhere in its per-id body leaves <scratch>/<id> on disk, and
//     that dir IS the listing that re-offers the id: the registration lists it,
//     held or, once it holds no working set, unheld (issue #3794), the API
//     re-derives unknown_held_server_ids from that listing, and the next
//     registration's reclaim finishes the removal. The sweep order in
//     reclaimDeletedScratches is what makes this true at every point in the body
//     rather than most of them.
//   - a stop cut between the flush's save-off and restoreSaveOnAfterFailedStop
//     leaves a SURVIVING MC container with auto-save disabled: the container is not
//     a compose service, so nothing stops it on the way out, and
//     containerdriver.sweepSaveOn (issue #1710) issues its RCON save-on to every
//     running orphan only at the NEXT Worker boot — which `restart: unless-stopped`
//     does not bring after an explicit stop, so `docker compose down` leaves that
//     container running and saving nothing until the stack returns.
//     THIS LEG NO LONGER WAITS FOR THE GRACE PERIOD: Close settles it up front,
//     from pendingSaveOn, at the moment the shutdown starts (issue #3166), and again
//     after the join for a bracket that was opened in between. What the timer still
//     buys on this leg is the escalation itself — a stop the Worker is already driving
//     gets to finish rather than being cut half-issued.
//     The drain's own cost is closingSaveOnTimeout (5 s), paid once and only when a
//     server does not answer, which leaves this bound where it was.
//
// The cost is bounded: the value is a CEILING, not a wait, so a Close with nothing
// in flight still returns in milliseconds and the timer is never observed. It
// covers the same escalation dispatched as an operator StopServer or a restart's
// stop leg: Close joins a stop that is executing when the shutdown begins, whoever
// dispatched it (#3168). What it does NOT reach is a stop that registers with
// joinStop only after Close has set closed, which runs unjoined. The drain above
// is keyed on the outstanding save-off rather than on which stop issued it, and so
// is the kill: Close hands every stop in flight, joined or not, to the driver's
// backend first (StopHandOff, issue #3436), so the daemon still SIGKILLs a server
// that never finishes after the Worker is gone.
//
// A RUNNING SNAPSHOT'S save-off is the same debt on a session lane: its save-on is
// the body's deferred restore or the command's, both on a session lane nothing
// joins, and its bracket spans the settle and the whole pack. Close does not join
// that lane. It cancels each snapshot whose save-off is armed
// (snapshotSaveOffs), then sends the save-on itself (issue #3176), beside the join
// and under the same closingSaveOnTimeout, which leaves this bound where it was. The
// snapshot is lost, as it already was.
//
// TWO CASES REMAIN UNCOVERED, by the drain and by the timer alike, because neither
// is a shutdown: a host power loss inside the bracket, and the MC server crashing
// inside it. Nothing runs Close in the first, and in the second the world the
// save-off was protecting is already lost. The only repair for them is
// containerdriver.sweepSaveOn at the next boot, which reaches a still-running
// container whenever a boot follows — and does not arrive at all while the stack
// stays down.
//
// Close is idempotent and terminal: it is safe to call on a manager that has
// already been closed (the flag is monotonic, cancelling a cancelled context is a
// no-op, and a settled WaitGroup returns from Wait immediately), and a closed
// manager still records orphans (the record is what guards the id) and still
// registers a started instance, but spawns no convergers and no pumps for them.
func (m *Manager) Close() {
	m.mu.Lock()
	m.closed = true
	snapshots := maps.Clone(m.snapshotSaveOffs)
	m.mu.Unlock()
	// Hand every stop still in flight to its backend FIRST (issue #3436). A driver
	// that escalates a stop from inside this process would otherwise take the final
	// SIGKILL down with it whenever the process exits first: a Worker killed at its
	// stop_grace_period, or a stop that registered only after closed was set, which
	// the join below does not wait for (#3168). A hung server would then stay up
	// until the next boot's Sweep. For a joined stop the join is what keeps the
	// process, and with it the hand-off's retries, alive until the stop ends. The
	// hand-off runs beside the rest of Close and is bounded by stopHandOffTimeout,
	// so it adds nothing to CloseBound; Close
	// returns only once it is done, so the request reaches the daemon before the
	// process exits.
	handOffs := m.handOffStops()
	defer handOffs.Wait()
	m.stopBackground()
	// Settle the outstanding save-off debts BESIDE the join, never in front of it
	// (issue #3166). Started here, each restore overlaps the escalation Close is
	// already waiting out, so a Close that had work to do pays nothing for them and
	// one with nothing outstanding starts none.
	//
	// THE LEDGER IS READ TWICE, and the second read is why. A stop has its own RCON
	// dial between the command and its save-off — a TCP connect and an AUTH
	// handshake, up to rcon's 30 s ceiling each — so it can open a bracket long after
	// the first read. A stop the join waits for (#3168) closes that bracket itself
	// before the join ends, unless its own restore fails and leaves the entry; a stop
	// that registered only after closed was set is not joined at all, and the Worker
	// would exit under a survivor with auto-save off. The second read happens
	// after the join, when nothing Close joins is left to arm anything,
	// and it SEALS the ledger in the same critical section, so a flush that arrives
	// later declines to disable auto-save instead. Two passes, no loop, and the
	// termination argument is local: after the seal no debt can exist.
	//
	// The second pass costs no extra time. Both passes share one WaitGroup and the
	// first pass's restores are already bounded, so the join below ends no earlier
	// than they do — the wait is still one closingSaveOnTimeout past the join, not two.
	//
	// THE WAIT IS JOINED AND BOUNDED, and both halves are required. Unjoined, the
	// process exit that follows Close (main.go returns immediately after) kills a
	// restore still in flight, which would move the loss rather than close it.
	// Unbounded, a server that never answers would put the failure path's generous
	// restoreSaveTimeout on a shutdown leg that nothing overlaps. So each restore
	// carries closingSaveOnTimeout instead — 5 s, derived at that constant — and
	// THE WHOLE ADDED LATENCY OF THIS CHANGE IS THAT ONE BOUND, paid once however
	// many servers are draining, and only when a server does not answer.
	//
	// Close's 550 s worst case is therefore unchanged, and so is the compose value
	// paired with it: 5 s is well inside the restoreSaveTimeout leg that bound already
	// counts. What CAN get slower is the best case — a quiesced stop that resolves in
	// the same instant leaves no join for its restore to hide behind, so a Close that
	// would have returned at once pays up to those 5 s, and only if the dial hangs
	// rather than being refused, which a just-exited container normally is.
	//
	// They ride a LOCAL WaitGroup, not m.background: the flag above is already set,
	// so goBackground would (correctly) refuse them, and joining them here is what
	// keeps them from outliving the manager the way issue #2777's pumps did.
	var restores sync.WaitGroup
	settle := func(pending map[string]saveOnTarget) {
		for serverID, target := range pending {
			restores.Add(1)
			go func() {
				defer restores.Done()
				m.restoreSaveOnWhileClosing(serverID, target)
			}()
		}
	}
	settle(m.takePendingSaveOn())
	// A running snapshot's save-off is the same debt on a lane Close does not join
	// (issue #3176). Each one is CANCELLED FIRST, synchronously, and only then
	// is its save-on sent: the pack checks the context before every write and the
	// upload does not start on a done context, so nothing the pack reads after the
	// save-on can reach the store. A read stuck in a system call is not interrupted,
	// which is why the order, not the pack's progress, is what makes the save-on
	// safe. The restore shares the restores WaitGroup and closingSaveOnTimeout with
	// the drain above, so the bound is unchanged.
	for serverID, att := range snapshots {
		att.cancel()
		if dial := att.owedSaveOn(); dial != nil {
			restores.Add(1)
			go func() {
				defer restores.Done()
				m.restoreSnapshotSaveOnWhileClosing(serverID, att, dial)
			}()
		}
	}
	m.background.Wait()
	settle(m.sealPendingSaveOn())
	restores.Wait()
}

// WithLogger sets the manager's logger.
func (m *Manager) WithLogger(l *slog.Logger) *Manager {
	m.logger = l
	return m
}

// WithTransfer wires the data-plane Transfer client used by HydrateTrigger /
// SnapshotTrigger. Without it, those commands fail with a transfer error.
func (m *Manager) WithTransfer(t Transfer) *Manager {
	m.transfer = t
	return m
}

// WithTunnelDialer wires the relay dial-back TunnelDialer used by TunnelDial
// (RELAY.md Section 5). Without it, a TunnelDial fails with an internal error.
func (m *Manager) WithTunnelDialer(t TunnelDialer) *Manager {
	m.tunnel = t
	return m
}

// WithBedrockTunneler wires the Bedrock relay QUIC tunnel used by
// OpenBedrockTunnel/CloseBedrockTunnel (docs/app/BEDROCK_TUNNEL.md, issue
// #1546). Without it, an OpenBedrockTunnel fails with an internal error and a
// CloseBedrockTunnel is a no-op success.
func (m *Manager) WithBedrockTunneler(t BedrockTunneler) *Manager {
	m.bedrock = t
	return m
}

// SetTransferDeadline records the per-transfer bound the API advertised in
// RegisterAck (session.TransferDeadlineSetter, issue #874). The hydrate/snapshot
// handlers apply it as a context deadline so an upload/download cannot outlive
// the API's budget indefinitely (#869). A non-positive value clears the bound,
// leaving transfers unbounded as before.
func (m *Manager) SetTransferDeadline(d time.Duration) {
	if d < 0 {
		d = 0
	}
	m.transferDeadlineNanos.Store(int64(d))
}

// transferContext derives the context a data-plane transfer runs under: the
// request ctx bounded by the configured transfer deadline (issue #874) when one
// is set, else the request ctx unchanged. The per-request deadline is the clean
// mechanism — it bounds one transfer without capping the http.Client's streaming
// reads globally. The returned cancel is always non-nil and must be called.
func (m *Manager) transferContext(ctx context.Context) (context.Context, context.CancelFunc) {
	d := time.Duration(m.transferDeadlineNanos.Load())
	if d <= 0 {
		return context.WithCancel(ctx)
	}
	return context.WithTimeout(ctx, d)
}

// snapshotAttempt is what a snapshot command's body shares with its handler (issue
// #3511). Exactly one of commit (the body, once its upload has published) and
// abandon (the handler, once the deadline passed) wins. Neither holds mu across
// any I/O, so the handler never waits on a blocked body here.
//
// An abandoned body does no destructive tail: no generation-marker stamp, no
// displaced-tree sweep, no scratch GC. The command answered a failure, so the
// scratch stays as on any failed snapshot, and the tail would otherwise run after
// the API had moved on. A committed body finishes its tail under its claim.
//
// The attempt also owns the id's claim (issue #3511 review): the stopped id's
// reservation or the running id's runningSnapshots mark. Two holders keep it, the
// body and the handler's recovery work, and release runs when the last of them
// drops. A handler-owned save-on restore that outlives the body therefore still
// keeps a second running snapshot out, so its save-on cannot land inside that
// snapshot's quiesce.
type snapshotAttempt struct {
	mu        sync.Mutex
	committed bool
	abandoned bool
	// dial reconnects RCON with the credentials the quiesce resolved. It is set
	// when the quiesce arms its save-off (armSnapshotSaveOff), just before save-off
	// goes out: a save-off written to the wire whose reply is lost may have been
	// applied (the policy of issue #3485), so from then on a save-on is owed until
	// the body's restore confirms one.
	dial     func(context.Context) (execution.ServerControl, error)
	restored bool
	holds    int
	release  func()
	// cancel ends the command's context (snapshotContext), so Close can stop the
	// snapshot before it restores save-on (issue #3176). written is closed once the
	// quiesce's save-off has returned, whatever it returned, so Close's save-on cannot
	// overtake it: the same edge as saveOnTarget.written. Both are set at creation.
	cancel  context.CancelFunc
	written chan struct{}
}

// newSnapshotAttempt returns an attempt held by its body and its handler; release
// runs once both have dropped it. cancel ends the command's context.
func newSnapshotAttempt(release func(), cancel context.CancelFunc) *snapshotAttempt {
	return &snapshotAttempt{holds: 2, release: release, cancel: cancel, written: make(chan struct{})}
}

// drop gives up one holder's share of the claim, releasing it with the last.
func (a *snapshotAttempt) drop() {
	a.mu.Lock()
	a.holds--
	last := a.holds == 0
	a.mu.Unlock()
	if last {
		a.release()
	}
}

// commit reports whether the body still owns the attempt, marking it committed.
func (a *snapshotAttempt) commit() bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.abandoned {
		return false
	}
	a.committed = true
	return true
}

// abandon marks the attempt abandoned unless the body already committed it, and
// reports whether it had.
func (a *snapshotAttempt) abandon() (committed bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.committed {
		return true
	}
	a.abandoned = true
	return false
}

// armSnapshotSaveOff records that serverID's running snapshot is about to send
// save-off, and how to restore save-on once it may have been applied, so Close can
// find the attempt (issue #3176). It reports false once Close has run: the caller
// must then not disable auto-save at all, since Close has already read the map for
// the last time and nothing would restore it.
func (m *Manager) armSnapshotSaveOff(serverID string, att *snapshotAttempt, dial func(context.Context) (execution.ServerControl, error)) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.closed {
		return false
	}
	att.mu.Lock()
	att.dial = dial
	att.mu.Unlock()
	m.snapshotSaveOffs[serverID] = att
	return true
}

// saveOnRestored records that the body's own restore confirmed a save-on.
func (a *snapshotAttempt) saveOnRestored() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.restored = true
}

// owedSaveOn returns the dial to restore save-on with when save-off may have gone
// out and the body has not confirmed a save-on since, or nil.
func (a *snapshotAttempt) owedSaveOn() func(context.Context) (execution.ServerControl, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.restored {
		return nil
	}
	return a.dial
}

// skipAbandonedTail ends a body whose upload published after its command had
// already answered a failure (issue #3511): the tail is skipped, and the result
// goes nowhere.
func (m *Manager) skipAbandonedTail(cmd session.Command) session.CommandResult {
	m.logger.Warn("abandoned snapshot published after its command answered; skipping the marker stamp, the displaced-tree sweep and the scratch GC",
		"server_id", cmd.ServerID)
	return fail(cmd.CommandID, session.CommandErrorTransferFailed,
		"instancemanager: snapshot published after its command was abandoned")
}

// snapshotCancelled ends a snapshot whose session ended before it finished
// (issue #3340): the stream dropped or the Worker is shutting down. That is a
// cancellation, not a failed snapshot, and not a deadline either. Its answer
// reaches no caller: a session sends nothing once it has ended, and the API
// failed the command when the stream went and recovers from that loss on its
// own. So it is logged as the cancellation it is, with what the work had
// reported in detail, and answered as such. The failure code is only what a
// result needs; no caller reads it.
//
// detail is logged capped at 1 KiB, with the session's own cap on the error it
// logs (issue #3363): the work's message can quote a path of about 4 KiB.
func (m *Manager) snapshotCancelled(cmd session.Command, detail string) session.CommandResult {
	m.logger.Info("snapshot cancelled: its session ended before it finished",
		"server_id", cmd.ServerID, "detail", session.CappedForLog(detail))
	return fail(cmd.CommandID, session.CommandErrorTransferFailed,
		"instancemanager: snapshot cancelled: its session ended before it finished")
}

// finishAttempt is the handler's last duty to an attempt (issue #3511): it
// restores save-on if one is owed, then drops the handler's share of the claim.
//
// A save-on is owed when save-off may have gone out and the body has not
// confirmed a save-on since. That covers the body abandoned at the deadline, and
// equally a body that answered first after losing the save-off's reply, whose own
// restore skips a save-off it saw fail. The handler then issues save-on on a fresh
// connection dialed with the quiesce's credentials: no read of server.properties,
// which sits on the storage that may be stuck. It waits at most
// restoreSaveTimeout, the share snapshotContext held back for it. The restore
// keeps the handler's share of the claim until it has finished, even past that
// wait, so no second running snapshot starts under it. A later save-on from the
// body is harmless: save-on is idempotent.
func (m *Manager) finishAttempt(serverID string, att *snapshotAttempt) {
	dial := att.owedSaveOn()
	if dial == nil {
		att.drop()
		return
	}
	restoreCtx, cancel := context.WithTimeout(context.Background(), restoreSaveTimeout)
	defer cancel()
	done := make(chan error, 1)
	go func() {
		defer att.drop()
		ctrl, err := dial(restoreCtx)
		if err != nil {
			done <- err
			return
		}
		defer func() { _ = ctrl.Close() }()
		_, err = ctrl.Execute(restoreCtx, "save-on")
		done <- err
	}()
	var err error
	select {
	case err = <-done:
	case <-restoreCtx.Done():
		err = restoreCtx.Err()
	}
	if err != nil {
		m.logger.Error("snapshot save-on NOT restored for a save-off that may have been applied; server left with auto-save disabled",
			"server_id", serverID, "error", err)
	}
}

// redialer is a ServerControl that reconnects with the credentials it was opened
// with (rcon.Client.Redial) instead of reading server.properties again.
type redialer interface {
	Redial(ctx context.Context) (execution.ServerControl, error)
}

// snapshotContext derives the one deadline a snapshot command runs under (issue
// #3511): the transfer deadline the API advertised in RegisterAck, measured from the
// command's start, so a stopped server's leftover guard (issue #4053), the quiesce,
// the pre-pack fsck, the pack and the upload share it. Before, it bounded only the pack and upload, and the pack ignored it, so a
// stuck pack or fsck held the command past it while heartbeats kept the session up.
//
// A running server's snapshot also owes the save-on restore, which runs detached
// from this context on its own restoreSaveTimeout so that auto-save comes back even
// after the deadline fired. That budget is held back from the phases, which end
// restoreSaveTimeout early: the command then answers within the deadline, restore
// included. The phases keep at least the API's snapshot_timeout_seconds, since the
// API adds a margin of 60 s to it and the restore takes 30 s of that. With no
// deadline set the command is unbounded, as transferContext leaves a transfer.
func (m *Manager) snapshotContext(ctx context.Context, running bool) (context.Context, context.CancelFunc) {
	d := time.Duration(m.transferDeadlineNanos.Load())
	if d <= 0 {
		return context.WithCancel(ctx)
	}
	if running {
		d -= restoreSaveTimeout
	}
	return context.WithTimeout(ctx, d)
}

// WithSweptServers records the servers whose containers the boot's orphan sweep
// removed, for the first ResyncStatus to report stopped (issues #3486, #3514).
func (m *Manager) WithSweptServers(serverIDs []string) *Manager {
	m.bootSwept = serverIDs
	return m
}

// WithWorkerID sets this Worker's own id, stamped on a snapshot publish so the
// API's publish-time generation guard can distinguish a same-Worker re-publish
// from a different-Worker stale publish (issue #847 bug 3).
func (m *Manager) WithWorkerID(id string) *Manager {
	m.workerID = id
	return m
}

// WithGenerationKey sets the key the generation markers under the scratch root are
// signed and verified with (issue #3349): LoadGenerationKey's, the same one the boot
// scan (ScanHeldServers) is given, so both agree on it and on which servers' failed
// verifications were already logged.
func (m *Manager) WithGenerationKey(key *GenerationKey) *Manager {
	m.genKey = key
	return m
}

// WithMetrics sets the clock and sampling interval for periodic Metrics events
// (FR-MON-3, worker.metrics_interval_seconds). A non-positive interval keeps the
// default; the clock is injectable for deterministic tests.
func (m *Manager) WithMetrics(clock session.Clock, interval time.Duration) *Manager {
	m.clock = clock
	if interval > 0 {
		m.metricsInterval = interval
	}
	return m
}

// Events streams observed state transitions for all managed servers.
func (m *Manager) Events() <-chan session.StatusEvent { return m.events }

// Logs streams captured console output for all managed servers (FR-MON-2).
func (m *Manager) Logs() <-chan session.LogEvent { return m.logs }

// Metrics streams periodic runtime samples for all running servers (FR-MON-3).
func (m *Manager) Metrics() <-chan session.MetricsEvent { return m.metrics }

// Handle dispatches one command (session.CommandHandler).
func (m *Manager) Handle(ctx context.Context, cmd session.Command) session.CommandResult {
	if err := validateServerID(cmd.ServerID); err != nil {
		return fail(cmd.CommandID, session.CommandErrorFileAccessDenied, err.Error())
	}
	switch cmd.Kind {
	case "StartServer":
		return m.handleStart(ctx, cmd)
	case "StopServer":
		return m.handleStop(ctx, cmd, !cmd.Force)
	case "RestartServer":
		return m.handleRestart(ctx, cmd)
	case "ServerCommand":
		return m.handleServerCommand(ctx, cmd)
	case "HydrateTrigger":
		return m.handleHydrate(ctx, cmd)
	case "SnapshotTrigger":
		return m.handleSnapshot(ctx, cmd)
	case "ReadFile":
		return m.handleReadFile(cmd)
	case "EditFile":
		return m.handleEditFile(ctx, cmd)
	case "ListFiles":
		return m.handleListFiles(cmd)
	case "TunnelDial":
		return m.handleTunnelDial(ctx, cmd)
	case "OpenBedrockTunnel":
		return m.handleOpenBedrockTunnel(ctx, cmd)
	case "CloseBedrockTunnel":
		return m.handleCloseBedrockTunnel(ctx, cmd)
	case "ReclaimDeletedServer":
		return m.handleReclaimDeletedServer(cmd)
	default:
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: unhandled command %q", cmd.Kind))
	}
}

// handleHydrate pulls the working set into the server's working dir. It is only
// valid when the instance is stopped: hydrating a running server would replace
// the live working set out from under the process. The API issues this before
// StartServer, so the not-running precondition holds on the start path.
func (m *Manager) handleHydrate(ctx context.Context, cmd session.Command) session.CommandResult {
	if m.transfer == nil {
		return failHydrate(cmd.CommandID, false, "instancemanager: no data-plane transfer client configured")
	}
	// Reserve the id for the duration of the transfer so a re-issued HydrateTrigger
	// (or a racing StartServer/SnapshotTrigger) cannot write the same working set
	// concurrently with the original after a stream reconnect (issue #780). The
	// reservation also subsumes the running / failed-stop-orphan preconditions —
	// hydrating either would replace the working set out from under a live process
	// (issue #251) — and is always released on return.
	if ok, code, msg := m.reserve(cmd.ServerID, legNone); !ok {
		return fail(cmd.CommandID, code, msg)
	}
	defer m.release(cmd.ServerID)

	workingDir := filepath.Join(m.scratchDir, cmd.ServerID)
	// A working set known to be torn is not replaced (issue #3204): it may hold the
	// only copy of the world, and the hydrate would park it at .displaced-<id>, or,
	// with that slot taken, discard it. The refusal comes before anything touches
	// the set, so it holds whatever the store would serve.
	if res, refused := m.refuseKnownTorn(cmd, workingDir, "hydrate"); refused {
		return res
	}
	// Bound the download with the per-transfer deadline (issue #874) so a stalled
	// hydrate cannot hang the lane indefinitely.
	transferCtx, cancel := m.transferContext(ctx)
	defer cancel()
	// No tracked instance means no process the Worker knows of, but a start the
	// daemon did not answer may have left its container running against the
	// working set (issue #3672). Its shutdown save lands on the working set as it
	// is at that moment, so it is ended BEFORE the pull, which then replaces what it
	// saved. Refusing instead would hold back the start that ends it, which the
	// API sends only after a successful hydrate. A container that cannot be ended,
	// or that the driver cannot rule out, refuses the hydrate as UNAVAILABLE, not
	// BUSY: no other command holds the id, so the API backs its retries off rather
	// than send one every tick, each of which may wait out another graceful stop
	// (issue #3678). A guard error the command's own cancellation or transfer
	// deadline caused is UNAVAILABLE too, deliberately: the leftover is still not
	// ruled out, which is all the refusal claims, and a cancelled command's answer
	// goes to a session that is gone, so no caller reads it as anything else.
	if err := m.endLeftovers(transferCtx, cmd.ServerID, workingDir); err != nil {
		return fail(cmd.CommandID, session.CommandErrorUnavailable, fmt.Sprintf(untrackedRefusalMsg, "hydrate", err))
	}
	// With the set at rest, a set the Worker holds is checked before it is replaced
	// (issue #3204): a tear found now refuses the hydrate as a verdict does, and is
	// recorded in one.
	if hasWorkingSet(workingDir) {
		if res, refused := m.refuseFoundTorn(transferCtx, cmd, workingDir, "hydrate"); refused {
			return res
		}
	}
	marker := func(gen uint64) []byte { return m.genKey.seal(cmd.ServerID, gen) }
	gen, err := m.transfer.Hydrate(transferCtx, cmd.TransferURL, cmd.TransferToken, workingDir, m.workerID, marker)
	if err != nil {
		// Only an error the transfer marked as from before its swap says the working
		// dir is as it was (issue #4041). Any other may come from the swap, so the
		// API is told the swap began, the safe direction.
		res := failHydrate(cmd.CommandID, !errors.Is(err, scratchformat.ErrBeforeSwap),
			fmt.Sprintf("instancemanager: hydrate: %v", err))
		// A stored working set the snapshot walk would refuse to pack is named, so
		// the API answers the start with it (issue #3976).
		if errors.Is(err, scratchformat.ErrMemberNameRefused) {
			res.TransferFailureReason = session.TransferFailureReasonMemberNameRefused
		}
		return res
	}
	// Record the generation the working set is now at (issue #763): the API served
	// the authoritative store at this generation, so the local scratch matches it.
	// A 0 (no published snapshot, or an older API) is recorded as-is — the API then
	// treats this set as older than any published store generation and re-hydrates,
	// the safe direction. On the 200 path the marker was already written atomically
	// into the temp tree before the swap-in rename (issue #917), so this call is
	// idempotent; on the 204 path it is the only write. Best-effort: a failure only
	// costs an extra hydrate next start, never correctness, so it is logged not
	// propagated.
	//
	// Declare the served generation to the API only when that stamp actually landed
	// (issue #2500). The API prefers this over its own pre-dispatch store read (#2477),
	// which can only understate; but a declaration the marker does not back would let a
	// later start skip a hydrate it needs, so the value is taken FROM recordGeneration's
	// report of the write — the same &gen it stamped — not from the transfer succeeding.
	// This is the snapshot path's argument (#2481) with its guard removed: handleHydrate
	// holds the per-id reservation across the whole transfer AND is the writer that
	// produced the tree, so no concurrent stream can have replaced it, and the marker
	// write is the sole thing that can decline to declare.
	var declaredGeneration *uint64
	if m.recordGeneration(ctx, workingDir, cmd.ServerID, gen) {
		declaredGeneration = &gen
	}
	return session.CommandResult{
		CommandID: cmd.CommandID, Success: true, HeldGeneration: declaredGeneration,
	}
}

// recordGeneration writes the working-set generation marker, logging (not failing) on
// error: a marker this call fails to write is one OLDER than the tree, which costs an
// extra hydrate and nothing else. It is unconditional, and its single caller is what
// makes that sound — handleHydrate holds a per-id reservation across the whole transfer
// AND is the writer that produced the tree, so the marker it writes always describes
// what is on disk. The running-id snapshot's tail holds no such reservation and goes
// through recordGenerationIfUnchanged instead. Do not gate this one: a marker that is
// never written reads as generation 0, so the API could never skip a hydrate again.
//
// It REPORTS whether the marker was published, and that return value is the sole source
// of the Worker-declared held generation on the hydrate's CommandResult (issue #2500).
// The API mirrors that declaration into the inventory its skip-hydrate gate reads, so the
// declaration has to be the write's own outcome rather than the transfer merely having
// succeeded: a marker this call could not write is older than the tree, so declaring the
// served generation anyway would let a later start skip the corrective hydrate. A marker
// written under an unusable key is reported as not published for the same reason: it
// reads as generation 0, so it backs no declaration (issue #3349).
func (m *Manager) recordGeneration(ctx context.Context, workingDir, serverID string, gen uint64) bool {
	// The marker is published by renaming a temporary name (workingSetLocks). A
	// stamp that cannot get the lock is not written, which is the safe direction.
	unlock, err := m.lockWorkingSet(ctx, serverID)
	if err != nil {
		m.logger.Warn("could not record working-set generation",
			"server_id", serverID, "generation", gen, "error", err)
		return false
	}
	defer unlock()
	if err := writeGeneration(m.genKey, workingDir, serverID, gen, m.markerTempSuffix); err != nil {
		m.logger.Warn("could not record working-set generation",
			"server_id", serverID, "generation", gen, "error", err)
		return false
	}
	return m.genKey.usable()
}

// recordGenerationIfUnchanged records the generation only while workingDir is still the
// directory ref pinned (issue #2284). It is the running-id snapshot's stamp, which runs
// in the one tail that holds no per-id reservation, so a NEW stream can have re-placed
// this server here and hydrated it while this (old, dropped) stream was uploading. The
// hydrate replaces the working dir by rename, so the identity check sees it.
//
// A mismatch SKIPS the stamp and the caller still returns success: the publish really
// did happen and minted this generation server-side, so failing the command would
// report a valid publish as a transfer failure. The marker then keeps the hydrate's
// generation, which is older than the store's, so the #767 gate does not skip and the
// API re-hydrates — one extra hydrate, correct world. Stamping instead would leave the
// marker NEWER than the tree, which makes that same gate skip the corrective hydrate and
// boot the wrong generation silently. Nothing is reported to the API (a CommandResult
// carries no warning channel); the WARN is the only signal.
//
// The check is repeated as writeGenerationGuarded's pre-rename guard, and that second
// check is what closes the one interleaving this one cannot: a replacement landing after
// the check here but before the marker temp is created gets a temp inside the REPLACEMENT
// tree, which then publishes cleanly. Once the write has opened the working dir the
// marker can no longer land in a replacement tree at all: every later step acts on that
// descriptor (issue #3336), so a replacement after it leaves the marker in the pinned
// tree, by then at .displaced-<id>, and the guard's second run after the rename keeps
// this function from reporting that stamp as held. See writeGenerationGuarded for the
// case analysis.
//
// It REPORTS whether the marker was published, and that return value is the sole source
// of the Worker-declared held generation on the snapshot's CommandResult (issue #2481).
// The API mirrors that declaration into the inventory its skip-hydrate gate reads, so the
// declaration has to be the marker write's own outcome rather than a second opinion about
// it: every skip above returns false through the same statement that suppresses the write,
// so no code path can report a generation this function did not stamp. As in
// recordGeneration, a marker written under an unusable key backs no declaration.
func (m *Manager) recordGenerationIfUnchanged(ctx context.Context, ref *workingDirRef, workingDir, serverID string, gen uint64) bool {
	// The marker is published by renaming a temporary name (workingSetLocks). A
	// stamp that cannot get the lock is not written, which is the safe direction.
	unlock, err := m.lockWorkingSet(ctx, serverID)
	if err != nil {
		m.logger.Warn("could not record working-set generation",
			"server_id", serverID, "generation", gen, "error", err)
		return false
	}
	defer unlock()
	reason := ""
	guard := func() bool {
		ok, why := ref.current()
		if !ok {
			reason = why
		}
		return ok
	}
	warnSkipped := func() {
		m.logger.Warn("skipped recording working-set generation: the working dir is no longer the directory this snapshot packed",
			"server_id", serverID, "generation", gen, "reason", reason)
	}
	if !guard() {
		warnSkipped()
		return false
	}
	if err := writeGenerationGuarded(m.genKey, workingDir, serverID, gen, m.markerTempSuffix, guard); err != nil {
		if errors.Is(err, errWorkingDirReplaced) {
			warnSkipped()
			return false
		}
		m.logger.Warn("could not record working-set generation",
			"server_id", serverID, "generation", gen, "error", err)
		return false
	}
	return m.genKey.usable()
}

// restoreSaveTimeout bounds the re-enable-auto-save RCON call on the snapshot
// exit path. It runs on a context detached from the request's (so a cancelled or
// timed-out request still re-enables auto-save), and must therefore carry its own
// deadline so the call cannot hang the goroutine forever.
const restoreSaveTimeout = 30 * time.Second

// stopHandOffTimeout bounds the hand-off Close asks of each driver (issue #3436):
// one Engine API request per stop in flight, which a healthy daemon receives in
// milliseconds. It runs beside Close's join, so it never lengthens CloseBound.
const stopHandOffTimeout = 5 * time.Second

// handOffStops starts, for each driver that implements execution.StopHandOff, the
// hand-off of its stops in flight, and returns the group to join. A failure is
// logged: the stop goes on in this process for as long as it lives, and the next
// boot's Sweep is the backstop.
func (m *Manager) handOffStops() *sync.WaitGroup {
	var wg sync.WaitGroup
	for name, d := range m.drivers {
		h, ok := d.(execution.StopHandOff)
		if !ok {
			continue
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			ctx, cancel := context.WithTimeout(context.Background(), stopHandOffTimeout)
			defer cancel()
			if err := h.HandOffStops(ctx); err != nil {
				m.logger.Warn("shutdown: could not hand every stop in flight to the driver's backend",
					"driver", name, "error", err)
			}
		}()
	}
	return &wg
}

// CloseBound is Manager.Close's worst case on a driver whose longest stop is
// maxStop: a stop already inside inst.Stop, then the save-on restore a
// failed stop runs after it (restoreSaveTimeout). compose.yaml's
// stop_grace_period on the Worker must cover it (issues #2934, #3436); a test in
// cmd/worker pins that against containerdriver.MaxStopDuration.
func CloseBound(maxStop time.Duration) time.Duration {
	return maxStop + restoreSaveTimeout
}

// closingSaveOnTimeout bounds the SAME RCON call when Close issues it for a stop
// bracket still outstanding at shutdown (issue #3166). It is deliberately far
// shorter than restoreSaveTimeout above, and the reason is what the two budgets
// have to overlap with rather than any difference in the work:
//
//   - restoreSaveTimeout is spent inside a Close that is already waiting out the
//     escalation it follows, so it is hidden. This one has nothing to hide behind —
//     the join may hold no stop at all — so whatever it spends is added to the
//     Worker's shutdown, which is the cost the whole change exists to avoid.
//   - the work is one rcon.Dial (TCP connect plus the AUTH handshake) and one
//     Execute round trip, both of which are sub-second whenever the server answers
//     at all — rcon's own defaultExecuteTimeout comment says so, and its 30 s is a
//     ceiling against a wedged peer rather than a duration anything spends.
//   - a server that has NOT answered within this bound is, in this exact window, a
//     server whose stop is escalating precisely because it is not answering. Holding
//     the shutdown open longer for it buys nothing: containerdriver.sweepSaveOn
//     repairs a container that survives at the next boot, and one that does not
//     survive needs no restore. containerdriver bounds that same boot-time dial with
//     sweepCallMargin for the same reason.
//
// 5 s is an order of magnitude above the healthy case and half of Docker's own 10 s
// default grace, so the drain can never be what an unconfigured deployment is
// SIGKILLed for. It is also the WHOLE of the latency this change can add to a
// shutdown: Close's restores run concurrently, so a drain of any size costs at most
// this once, and Close's 550 s worst case — which compose's stop_grace_period is
// sized for — is untouched, since 5 s is well inside the restoreSaveTimeout leg that
// bound already counts.
//
// Manager.closingSaveOnTimeout defaults to it so a test can shrink it, mirroring
// fsckRetryDelay.
const closingSaveOnTimeout = 5 * time.Second

// snapshotFsckAttempts is how many times the pre-pack region fsck is run for a
// RUNNING server's periodic snapshot before the snapshot is refused (#907). The
// quiesce settle-wait already blocks until the async save's region writes have
// stopped changing, so the chunk-save tearing is gone by the time the fsck runs;
// this small retry is the secondary backstop for a residual tear from a NON-chunk
// writer (a plugin or background task save-off does not gate) racing the scan. The
// first failing attempt is retried (snapshotFsckAttempts-1 retries) with
// defaultFsckRetryDelay backoff, and the snapshot proceeds as soon as one attempt
// is clean. The stopped-server (at-rest) path uses a single fail-closed attempt —
// a failure there is real signal, not a mid-write race.
const snapshotFsckAttempts = 3

// defaultFsckRetryDelay is the default backoff between the running-server fsck
// attempts above. Three attempts with two ~2s gaps stay well within the snapshot
// command budget (control.snapshot_timeout_seconds=600). Tests shrink it to zero.
const defaultFsckRetryDelay = 2 * time.Second

// defaultSettlePollInterval / snapshotSettleCap bound the quiesce settle-wait
// (#907): after the async save-all the working set's .mca files are re-scanned
// every defaultSettlePollInterval, and the save is considered settled once two
// consecutive scans observe identical (mtime, size) for every region file. The
// wait gives up after snapshotSettleCap and the snapshot is refused
// quiesce_unavailable (the next tick retries). The cap is 180 s, the owner's
// decision on issue #3503: a shutdown save on a slow disk took 85-143 s (#3436),
// but no running server's save has been measured against it there. A fast disk
// still settles in seconds, since the wait ends once the writes stop. The
// quiesce's RCON calls, the settle, the fsck, the pack and the upload all run
// under the snapshot command's one deadline (snapshotContext), so none of them
// can run past it; a save that uses the whole cap leaves at most 420 s of the
// API's 600 s default (control.snapshot_timeout_seconds) for the rest. While it
// waits, auto-save is off and the snapshot holds the server's lane against every
// command but a console line or a join, and one of the Worker's command slots.
// Tests shrink both (the cap through Manager.settleBudget).
const (
	defaultSettlePollInterval = 2 * time.Second
	snapshotSettleCap         = 180 * time.Second
)

// flushSettleMargin is how much of the stop flush's context its settle-wait leaves
// unused (issue #3503). The wait checks its budget only after a poll and a scan, so
// it can end up to one defaultSettlePollInterval and a scan past it; the margin
// covers that for a scan of up to about 3 s, so the settle gives up, and says so,
// before the context ends under it. A longer scan can end the wait up to its own
// length past the context; the flush then still reports whether the world
// settled. Under the driver's 90 s flush budget the settle gets up to 85 s, less
// what the RCON round trips took.
const flushSettleMargin = 5 * time.Second

// handleSnapshot packs the server's working dir and uploads it. For a running
// server it brackets the working-dir copy with RCON save-off / save-on so the
// Minecraft server does not write to the world mid-copy and a region file cannot
// be captured torn (#694, CONTROL_PLANE.md Section 6.9): it issues save-off to
// disable auto-save, a plain non-blocking save-all to drive the world to disk,
// then a settle-wait that polls the region files until their (mtime, size) stops
// changing across a quiet window — so the asynchronous save has provably completed
// before the fsck/copy reads it — runs the transfer over the now-quiescent working
// dir, then save-on to re-enable auto-save.
//
// We deliberately do NOT use save-all flush. The synchronous flush runs on the
// Minecraft main thread and, on a live world with a player online, parked the tick
// past max-tick-time and tripped the Server Watchdog into forcibly shutting the
// server down mid-saveAllChunks — a demonstrated production crash (issue #693,
// survival-main 2026-06-08, a 13 MB world on defaults; removed by commit 0bf86a6).
// The async save + settle-wait quiesces the on-disk state (a plain non-blocking
// save-all returns before the asynchronous save completes, so an immediate fsck
// would race the in-flight writes and read healthy regions as torn — the #907
// false-positive of 35/35 region files reported corrupt on a world that scans
// clean at rest) without ever parking the main thread.
//
// For a RUNNING server the quiesce is fail-closed (#907): if RCON cannot be
// opened, save-off / save-all fail, or the save never settles within the budget,
// the working set is NOT actually quiesced, so packing it would reproduce exactly
// those torn-read false positives and waste a full tar+upload the API gate would
// reject. The periodic snapshot is instead refused with a distinct
// quiesce_unavailable error so operators can tell "could not quiesce" from "world
// is corrupt"; the next tick (5 min) retries. The tradeoff: a server whose RCON is
// permanently broken never gets a PERIODIC snapshot — but its FINAL post-stop
// snapshot (the stopped-id path below, which needs no RCON) still captures the
// world, so this bounds the loss to progression since the last good periodic
// snapshot, not the whole world. Once save-off succeeds, save-on is guaranteed on
// every exit path — success, transfer error, or a cancelled/timed-out request
// context — via a deferred restore that runs on a detached context (redialing RCON
// if the connection was poisoned), so the server is never left with auto-save
// disabled.
//
// Once the working set is quiesced (bracketed above for a running server, at rest
// for a stopped one), a structural region fsck runs before the transfer (#741):
// on detected corruption the snapshot is refused with a coded error — failing fast
// at the source instead of after a full tar+upload the API gate would reject — and
// the deferred restore still re-enables auto-save. For a RUNNING server the fsck is
// retried a small bounded number of times with backoff (#907): the settle-wait has
// already absorbed the chunk-save tearing, so this retry is the secondary backstop
// for a residual tear from a non-chunk writer (one save-off does not gate) racing
// the scan. The STOPPED (at-rest) path stays single-shot fail-closed — a failure
// there is real corruption signal, not a race. A fsck I/O error is best-effort
// (logged, the transfer proceeds) so it cannot wedge the snapshot.
func (m *Manager) handleSnapshot(ctx context.Context, cmd session.Command) session.CommandResult {
	if m.transfer == nil {
		return fail(cmd.CommandID, session.CommandErrorTransferFailed,
			"instancemanager: no data-plane transfer client configured")
	}
	m.mu.Lock()
	_, running := m.instances[cmd.ServerID]
	inFlight := running && m.runningSnapshots[cmd.ServerID]
	if running && !inFlight {
		m.runningSnapshots[cmd.ServerID] = true
	}
	m.mu.Unlock()
	if inFlight {
		// The body of an earlier snapshot of this running server is still alive: it
		// was abandoned at its deadline and is blocked on storage, or it is a
		// cross-stream duplicate still running (issue #3511). A second quiesce would
		// interleave its save-off with that body's late save-on, so this one waits.
		return fail(cmd.CommandID, session.CommandErrorBusy,
			"instancemanager: a snapshot of this running server is still in flight")
	}
	// The running flag is read outside any reservation, so a start can register an
	// instance between here and the stopped path's reserve() below; the contract
	// table records what that race emits, and this seam is how the test enters it
	// deterministically (issue #2472).
	if hook := m.snapshotAfterRunningCheck; hook != nil {
		hook(cmd.ServerID)
	}
	release := func() {
		m.mu.Lock()
		// The mark admits one attempt per running id, so an armed entry here is this
		// attempt's (issue #3176).
		delete(m.runningSnapshots, cmd.ServerID)
		delete(m.snapshotSaveOffs, cmd.ServerID)
		m.mu.Unlock()
	}
	if !running {
		// Stopped-id snapshot: the set is at rest and the API has typically already
		// unassigned (a graceful stop snapshots after unassign, so a user start can
		// re-place this id on the same Worker concurrently). Reserve the id for the
		// pack so a racing HydrateTrigger (or start) cannot rewrite the working dir
		// while it is mid-fsck/tar — a mixed capture whose .mca files are each valid
		// would slip past the #749 integrity gate (the snapshot×hydrate cross-race the
		// #780 review confirmed). A reservation already held by such a racing command
		// rejects with BUSY. Running-id snapshots stay reservation-free: a
		// running instance already blocks reserve(), and the save-off bracket below is
		// their quiesce. The body releases it when it exits, which can be after this
		// command has answered (issue #3511).
		if ok, code, msg := m.reserve(cmd.ServerID, legNone); !ok {
			return fail(cmd.CommandID, code, msg)
		}
		release = func() { m.release(cmd.ServerID) }
	}
	// One deadline bounds the whole command (issue #3511, snapshotContext). The body
	// runs on its own goroutine and this handler answers at the deadline whatever the
	// body is blocked on: a stalled read, open, unlink or upload on the working set's
	// storage cannot be interrupted, so it is abandoned rather than waited for. The
	// attempt keeps the id's claim — the reservation of a stopped id, the
	// runningSnapshots mark of a running one — until both the body has exited and
	// the handler's save-on recovery has finished, and an abandoned body skips its
	// destructive tail (snapshotAttempt). Close does not wait for either, but it
	// cancels a running snapshot whose save-off is armed and restores the save-on it
	// owes itself (issue #3176). The deadline is taken once the id is claimed, so it
	// also bounds the leftover guard below, and with it the ending of a stopped
	// server's leftovers.
	newContext := m.snapshotContext
	if hook := m.snapshotContextHook; hook != nil {
		newContext = hook
	}
	cmdCtx, cancel := newContext(ctx, running)
	defer cancel()
	if !running {
		// The reservation rules out only the processes the Worker tracks; a start the
		// daemon did not answer may have left its container running against the set
		// (issue #3672). Packing a set it is writing is a mixed capture, so the
		// snapshot is refused as UNAVAILABLE, as the hydrate is (issue #3678), while
		// the driver cannot rule one out.
		//
		// A stop's final snapshot (cmd.Final, issue #4053) first ends those
		// containers, as the hydrate does, before the working-set check, the fsck and
		// the pack. What it then packs is their shutdown save over the set: the
		// progression the stop's snapshot exists to keep. Nothing else ends them while
		// the server stays stopped, and the snapshot would otherwise be refused every
		// time. A periodic or on-demand snapshot ends nothing: a stopped id does
		// not tell the Worker that the server is meant to stay stopped, and under a
		// running intent the re-sent start's hydrate ends the leftover. Either way a
		// container that is not ended, or that the driver cannot rule out, refuses
		// before anything is read.
		//
		// The guard runs under the command's deadline. The driver bounds ending each
		// recorded container at about 90 s, summed from its constants and not
		// measured: an inspect and a removal of 10 s each, and a graceful stop of
		// 30 + 10 + 30 s (unremovedStopTimeout). A guard error the deadline or the
		// command's own cancellation caused is UNAVAILABLE too, as in handleHydrate:
		// nothing was ruled out, and a cancelled command's answer reaches no caller.
		var err error
		if cmd.Final {
			err = m.endLeftovers(cmdCtx, cmd.ServerID, filepath.Join(m.scratchDir, cmd.ServerID))
		} else {
			err = m.untrackedBusy(cmdCtx, cmd.ServerID)
		}
		if err != nil {
			release()
			return fail(cmd.CommandID, session.CommandErrorUnavailable, fmt.Sprintf(untrackedRefusalMsg, "snapshot", err))
		}
	}
	att := newSnapshotAttempt(func() {
		release()
		if hook := m.snapshotReleased; hook != nil {
			hook(cmd.ServerID)
		}
	}, cancel)
	done := make(chan session.CommandResult, 1)
	go func() {
		res := m.snapshotBody(ctx, cmdCtx, cmd, running, att)
		if hook := m.snapshotBodyExited; hook != nil {
			hook(cmd.ServerID)
		}
		att.drop()
		done <- res
	}()
	var res session.CommandResult
	finished := false
	select {
	case res = <-done:
		finished = true
	case <-cmdCtx.Done():
		select {
		case res = <-done:
			finished = true
		default:
		}
	}
	if finished {
		m.finishAttempt(cmd.ServerID, att)
		if !res.Success && ctx.Err() != nil {
			return m.snapshotCancelled(cmd, res.ErrorMessage)
		}
		return res
	}
	if att.abandon() {
		// The commit flag won: the upload had returned a publish before the deadline
		// passed, so the answer is a success. It declares no generation (issue #2481),
		// since the marker stamp has not landed; the API then records nothing in its
		// held inventory, which can only cost a hydrate. The body finishes its tail
		// under its claim.
		m.logger.Warn("snapshot deadline passed after the upload published; answering success and letting the attempt finish",
			"server_id", cmd.ServerID)
		m.finishAttempt(cmd.ServerID, att)
		return session.CommandResult{CommandID: cmd.CommandID, Success: true}
	}
	m.finishAttempt(cmd.ServerID, att)
	if ctx.Err() != nil {
		return m.snapshotCancelled(cmd, "the attempt keeps the server's claim until its blocked call returns")
	}
	m.logger.Warn("snapshot abandoned at its deadline; the attempt keeps the server's claim until its blocked call returns",
		"server_id", cmd.ServerID, "error", cmdCtx.Err())
	return fail(cmd.CommandID, session.CommandErrorTransferFailed,
		fmt.Sprintf("instancemanager: snapshot abandoned at its deadline: %v", cmdCtx.Err()))
}

// snapshotBody is a snapshot command's work, run off the handler's goroutine
// (handleSnapshot). ctx is the request's context, cmdCtx the command's deadline.
func (m *Manager) snapshotBody(ctx, cmdCtx context.Context, cmd session.Command, running bool, att *snapshotAttempt) session.CommandResult {
	workingDir := filepath.Join(m.scratchDir, cmd.ServerID)
	// restore re-enables auto-save after the quiesce. Declared here so it is
	// accessible after the if/else for the explicit restore() call between pack and
	// upload (issue #1710). Made idempotent via sync.Once so the deferred safety-net
	// and the explicit call do not double-issue save-on.
	var restore func()
	// trips is the quiesce's RCON round trips, which the running path's lines below
	// carry (issue #4038).
	trips := rconRoundTrips{}
	// pin guards the running path's marker stamp; nil (and unused) on the stopped path,
	// which records no generation. Declared here so the post-upload tail below can see it.
	var pin *workingDirRef
	// declaredGeneration is what this command DECLARES the Worker still holds when it
	// returns (issue #2481); nil declares nothing. It has exactly one assignment, in
	// the running branch's tail, and its value comes from recordGenerationIfUnchanged
	// reporting that the marker write landed — so the declaration cannot disagree with
	// the marker, and the stopped-id branch (which calls removeScratch instead of that
	// function, and is the else of the same if) has no statement that can set it.
	//
	// Deliberately NOT named heldGeneration: that is the package function
	// (scratchscan.go) computing the register-time advertisement this value mirrors,
	// and shadowing it here would hide the very identifier a reader needs to follow to
	// see that the two report the same marker.
	var declaredGeneration *uint64
	if running {
		// Pin the working dir's IDENTITY for the whole window, from before the quiesce
		// to the post-upload marker stamp (issue #2284). Because this branch takes no
		// reservation (see below), a concurrent stream can replace this directory while
		// the snapshot runs; the stamp must then not claim the newly published
		// generation for a tree it never packed. Captured this early rather than just
		// before the pack because it is strictly more conservative at zero cost in
		// normal operation — reserve() rejects a hydrate while the instance is
		// registered, and it is registered precisely because we are in this branch, so
		// the only thing that can replace the dir from here on is the cross-stream
		// stop-then-hydrate this detects. The running path always has the dir (the
		// start created it). Closed on every return out of this handler.
		pin = pinWorkingDir(workingDir)
		defer pin.close()

		// The running-id snapshot takes NO reservation across its quiesce window, and
		// that is safe (issue #829, item 4):
		//   - Same stream: SnapshotTrigger and a StopServer/RestartServer for one id are
		//     queued on the same per-server lane (session dispatcher, #95), which runs a
		//     stop or restart only once the snapshot ahead of it has returned, so a
		//     same-stream stop cannot overlap it.
		//   - Cross stream: an old dropped stream's snapshot can still be running when a
		//     new stream's lane runs a stop/restart, which (holding no reservation here)
		//     evicts and terminates the process mid-tar. The worst this yields is a TORN
		//     capture — the stop's shutdown re-saves regions while the tar reads them.
		//     A tear that happens DURING the tar is caught downstream by the API's #739
		//     content-integrity gate. That gate runs the byte-precise region check (issue
		//     #927: one rule set, no source-keyed mode), which still catches realistic
		//     tears: any referenced chunk whose byte extent overruns EOF, any entry
		//     pointing at/past EOF, garbage prefixes. Those the gate REFUSES — the publish
		//     aborts, the staging area is dropped, and current/
		//     keeps the last good generation: no silent corruption and no overwrite. The
		//     only escape from the byte-precise bound is a truncation landing exactly at
		//     the final referenced chunk's byte boundary with no entries beyond; that one
		//     PASSES the gate, which is acceptable because it is indistinguishable from a
		//     consistent older state (the lost bytes are unreferenced). And this is a
		//     PERIODIC snapshot of a still-running server, not
		//     the post-stop FINAL one (a stopped-id snapshot, which DOES reserve below),
		//     so a refused capture simply retries on the next tick — nothing is lost.
		// A reservation would only convert that refused-and-retried outcome into a
		// BUSY-rejected one — same net effect, more coordination state — so it
		// is intentionally not taken.
		//
		// The same no-reservation choice leaves TWO further cross-stream edges in the
		// post-upload tail, and BOTH are closed by the one mechanism pinned above — the
		// working dir's identity. Neither needed a reservation, so the item-4 decision
		// stands for both.
		//
		// The sharper one (issue #2284) was the marker stamp: a stale snapshot writing the
		// newly published generation onto a tree a concurrent hydrate had just swapped in,
		// leaving a marker NEWER than its tree — which does not merely cost a hydrate, it
		// defeats the #767 gate that would have corrected the tree, so the server boots the
		// wrong generation silently. The stamp is refused when the identity no longer
		// matches.
		//
		// The second, narrower edge (issue #917 item 3, closed by issue #2291): an old
		// dropped stream's snapshot can SUCCEED and call
		// sweepDisplaced(serverID) below while a NEW stream's re-placement hydrate for the
		// same id has just renamed the live working set aside to .displaced-<id>
		// (datatransfer.unpackAndSwap step (2)) — an ungated sweep then deletes THAT
		// hydrate's recovery copy. Same-stream overlap is excluded by the per-server FIFO
		// lanes as above. Cross-stream is bounded by a ctx asymmetry: the upload runs on
		// the command's context (snapshotContext), derived from the stream's serveCtx, so a
		// stream drop cancels the in-flight upload and the snapshot fails before any sweep.
		// Only the post-upload tail was exposed — and the new stream must meanwhile
		// reconnect, register, and download+unpack a whole working set to reach its
		// displace. PackSnapshot ignored ctx until issue #3511, which is why the
		// torn-capture case above was wide while this one was narrow to begin with.
		//
		// What made it worth closing rather than accepting is what the snapshot's success
		// does NOT prove. It publishes the state as of its PACK, not the tree the sweep
		// would remove: restore() re-enables auto-save at the pack/upload split (below),
		// and a GRACEFUL stop on the racing stream additionally drives a shutdown save into
		// the same dir before the hydrate displaces it (a forced stop does not, but the
		// resumed auto-save has already written), so that tree is the published prefix PLUS
		// an unpublished delta — bounded by the pack, not by the displacement, so if two
		// hydrate cycles fit inside one upload window it can be an entire session. And the
		// bound assumes the racing hydrate CREATED the tree: under oldest-wins (issue
		// #2278) a hydrate finding the slot occupied creates none, so an ungated sweep
		// destroys the older RETAINED tree instead, whose age no bound here describes, and
		// since that hydrate also drops the set it superseded the race could leave no local
		// branch at all — only the store's pack generation. Gating the sweep also removes
		// the derived failure where the hydrate's own swap-in fails and its restore rename
		// finds the parked tree gone (ENOENT), leaving destDir absent.
		//
		// The cost, stated plainly: the GC will occasionally decline to reclaim disk it
		// would have reclaimed before. That is the safe direction — a declined sweep leaks
		// one world-sized tree until the next successful snapshot for the id reclaims it,
		// which is the #906 GC-on-success contract itself, where the ungated sweep's
		// failure was an unrecoverable delete. The microseconds between the check and the
		// sweep's rename (issue #2799: the removal itself runs on the renamed tree, off
		// the slot) were left open on the reading that they could only leak. They could
		// not: the check passes until the racing hydrate renames the working dir aside, so
		// the hydrate can clear world-less junk from the slot and park its own live set
		// there in between, and the rename takes THAT (issue #3118). The pin therefore
		// goes into sweepDisplaced as well and is checked again after the rename, while
		// putting the tree back is still possible — closing the window without the per-id
		// reservation item 4 declined, so that decision still stands.
		var quiesced bool
		var rawRestore func()
		var cause error
		quiesced, rawRestore, cause = m.quiesceRunning(cmdCtx, cmd.ServerID, workingDir, att, trips)
		var once sync.Once
		restore = func() { once.Do(rawRestore) }
		defer restore()
		if !quiesced {
			// The world could not be quiesced (RCON down, save-off/save-all failed, the
			// settle scan failed, or the async save never settled within the budget):
			// packing it live is what produced the #907 35/35 false positives, a wasted
			// tar+upload the API gate rejects. Refuse this PERIODIC snapshot with a
			// distinct classification so operators can tell "could not quiesce" from
			// "world is corrupt", naming the cause (issue #3977); the next tick retries.
			// The post-stop FINAL snapshot still covers a permanently-RCON-broken server
			// (the stopped-id path needs no RCON).
			m.logger.Warn("snapshot refused: could not quiesce running world",
				"server_id", cmd.ServerID, "reason", "quiesce_unavailable", "error", cause, trips.attr())
			if errors.Is(cause, execution.ErrServerPropertiesUnreadable) {
				// RCON could not be opened because server.properties is refused: a
				// cause the user can fix, so it is named rather than retried in
				// silence. A manual backup of the running server reports it (issue
				// #3347).
				return fail(cmd.CommandID, session.CommandErrorServerPropertiesUnreadable,
					fmt.Sprintf("instancemanager: snapshot refused: could not quiesce running world: %v", cause))
			}
			// A settle scan the member-name rule refused is named (issue #3342): the
			// pack would refuse the same tree, so no tick's retry clears it.
			return failSnapshot(cmd.CommandID, cause,
				fmt.Sprintf("instancemanager: snapshot refused: quiesce_unavailable (could not quiesce running world: %v)", cause))
		}
	}

	if !running {
		// Refuse a stopped-id snapshot whose scratch holds no working set (issue
		// #1713): there is nothing to capture, so packing would upload an empty tar
		// as a candidate new generation with the staleness guard disabled
		// (recordedGeneration on an unmarked dir is 0, so the base-generation header is
		// omitted) — leaving the API-side empty-staging refusal as the only defense
		// and burning a full pack+upload+refusal cycle, again on every scheduler
		// tick. The usual cause is a benign duplicate: the final snapshot published,
		// removeScratch GC'd the dir, but the CommandResult was lost on a dropped
		// stream so the API re-dispatched. The worker keeps no tombstone that could
		// tell that apart from a genuinely missing working set (e.g. never
		// hydrated), so one distinct refusal covers both. SERVER_NOT_FOUND (not
		// TRANSFER_FAILED): no working set is held for this id and no retry can
		// succeed without a hydrate — a terminal condition, not a transient transfer
		// failure. The check is race-free: the reservation above already holds off
		// any hydrate/start that could create the working set concurrently. The
		// running path needs no guard — a tracked instance's working dir was created
		// by its start.
		//
		// The PREDICATE is the working set's CONTENT, not a directory stat (issue
		// #2813): a scratch emptied in place, and one holding only the generation
		// marker (or a crashed stamp's ".mcsd_generation-*" temp), passed the stat and
		// reached the pack — which excludes exactly those files, so the upload staged
		// zero files and the API refused it 400 empty_snapshot after the whole cycle,
		// reporting the environment-dependent transfer_failed that points away from
		// the cause. It is deliberately NOT the launch guard's marker predicate (issue
		// #2802), which the sibling refusal below uses: what a launch needs is the
		// held-claim token, so a marker-ONLY dir passes there (the 204 fresh-boot
		// contract), while what a snapshot needs is something to capture, so the same
		// dir is refused here. Content WITHOUT a marker packs, which is right — there
		// is a world to publish, and that direction is pinned by
		// TestSnapshotTriggerPacksContentWithoutGenerationMarker.
		//
		// The directory is read HERE rather than through hasWorkingSet (PR #2840
		// review): that helper answers false when it cannot read, which is the safe
		// direction for the scans that ADVERTISE held sets but the wrong one for this
		// decision. The refusal below is what makes StopServer._final_snapshot
		// downgrade its data-loss ERROR to a benign-duplicate INFO, so reporting it on
		// an EACCES/EMFILE/EIO would say "nothing was lost" about a world that was
		// never captured — the #841 swallowed-failure shape, and a direct
		// contradiction of is_working_set_absent_refusal's own contract. Only
		// os.IsNotExist IS the statement (the dir is gone); every other read error is
		// a failed operation and carries the unpinned transfer_failed, the same call
		// datatransfer.displacedSlotHoldsWorkingSet already made for its own
		// durability decision.
		//
		// The "working dir absent" phrase in the message is load-bearing (issue
		// #1790): the API's final-snapshot path keys on it (together with the
		// SERVER_NOT_FOUND code) to downgrade this refusal from its data-loss
		// ERROR to a benign-duplicate INFO, and the periodic scheduler reads the same
		// pair as "nothing left to capture" (issue #2480) — see
		// _WORKING_SET_ABSENT_MARKER in
		// api/src/mc_server_dashboard_api/servers/application/lifecycle.py.
		// Reword only together with that discriminator (and both sides' tests): the
		// message below is declared as "working_set_absent.snapshot" in
		// proto/contract/command_error_contract.json, which TestCommandErrorContract
		// asserts this emission against and the API's fixtures are built from, so a
		// reword here is red until that declaration and the API's phrase follow (issue
		// #2843). It is kept verbatim for the emptied and marker-only shapes too: the
		// prose is a shade imprecise there, but the discriminator is exact — the same
		// trade the launch guard made.
		entries, err := m.readWorkingDir(workingDir)
		if err != nil && !os.IsNotExist(err) {
			return fail(cmd.CommandID, session.CommandErrorTransferFailed,
				fmt.Sprintf("instancemanager: snapshot: read working dir: %v", err))
		}
		if !holdsWorkingSet(entries) {
			m.logger.Warn("snapshot refused: working dir absent for stopped id",
				"server_id", cmd.ServerID, "reason", "working_set_absent")
			return fail(cmd.CommandID, session.CommandErrorServerNotFound,
				"instancemanager: snapshot refused: working dir absent (no working set held for this id: "+
					"scratch already GC'd after a published final snapshot, emptied out of band, or never hydrated)")
		}
	}

	// Pre-pack structural region fsck (#741): fail fast at the source if the
	// working set is already corrupt (e.g. a region torn by a crash-during-save,
	// #703), so we refuse the snapshot here — clear signal, no wasted tar+upload —
	// rather than after a full transfer the API gate (#749) would reject anyway.
	// The set is quiesced at this point: a running server is bracketed by save-off +
	// async save-all + settle-wait above (#694/#907), and a stopped one is not being
	// written. For a running server the check is retried with backoff (#907) so a
	// residual tear from a non-chunk writer racing the scan after the save settled
	// cannot, as a transient torn read, veto a periodic snapshot; a stopped (at-rest)
	// set is checked once, fail-closed. The check is fail-closed on detected
	// corruption but best-effort on a fsck I/O error
	// — an error reading the set must not wedge the snapshot, so it is logged and the
	// transfer proceeds (the API gate remains the correctness guarantee).
	//
	// The fsck runs under the command's deadline (issue #3511). One that runs it out
	// fails the command rather than proceeding: nothing is left of the budget to pack
	// and upload with.
	if report, err := m.checkWorkingSet(cmdCtx, cmd.ServerID, workingDir, running); cmdCtx.Err() != nil {
		return fail(cmd.CommandID, session.CommandErrorTransferFailed,
			fmt.Sprintf("instancemanager: snapshot pre-pack region fsck: %v", cmdCtx.Err()))
	} else if err != nil {
		m.logger.Warn("snapshot pre-pack region fsck failed; proceeding without it",
			"server_id", cmd.ServerID, "error", err)
	} else if !report.Healthy() {
		// A stopped server's set is at rest, so the tear is a fact about the world:
		// it is recorded in a verdict, which refuses the next launch and hydrate
		// (issue #3204). A running server's world is being written, and its tear
		// may be one the game repairs, so it records none.
		if !running {
			m.recordTorn(cmdCtx, cmd.ServerID, workingDir, report)
		}
		first := report.Corrupt[0]
		res := fail(cmd.CommandID, session.CommandErrorTransferFailed,
			fmt.Sprintf("instancemanager: snapshot refused: %d/%d region files corrupt (e.g. %s: %s)",
				len(report.Corrupt), report.Scanned, filepath.Base(first.Path), first.Reason))
		// Named, so the API shows the refusal on the server (issue #900).
		res.TransferFailureReason = session.TransferFailureReasonWorkingSetCorrupt
		return res
	} else if report.Skipped > 0 {
		m.logger.Info("snapshot pre-pack region fsck skipped entries that vanished or changed type mid-scan",
			"server_id", cmd.ServerID, "skipped", report.Skipped, "scanned", report.Scanned)
	}

	// Declare the store generation this set was hydrated from (issue #847) so the API
	// can refuse the publish if the store advanced past it. 0 (an unknown/never-
	// hydrated set, or one whose marker the read refuses, issue #3336) leaves the guard
	// to compare against the store's current value.
	baseGeneration := m.readGeneration(m.genKey, workingDir, cmd.ServerID, m.logger)

	if running {
		// Running-server snapshot (issue #1710): split pack from upload so save-on is
		// restored as soon as the pack (the only phase that reads the live working dir)
		// completes. The upload reads only the spool file and does not need the server
		// quiesced. A multi-GB upload can take minutes; keeping auto-save disabled for
		// that entire window risked permanent save-off on a worker crash mid-upload.
		spoolPath, cleanup, err := m.transfer.PackSnapshot(cmdCtx, workingDir)
		if err != nil {
			return failSnapshot(cmd.CommandID, err, fmt.Sprintf("instancemanager: snapshot pack: %v", err))
		}
		// The spool is removed on every path out of here, and once only: the tail below
		// removes it early, before the tree sync (issue #3999).
		var removeOnce sync.Once
		removeSpool := func() { removeOnce.Do(cleanup) }
		defer removeSpool()
		// Restore save-on immediately after the pack — the working dir is no longer
		// being read, so auto-save can safely resume. The deferred restore() is still
		// in place as a safety net for early returns above this point.
		restore()
		gen, err := m.transfer.UploadSnapshot(cmdCtx, cmd.TransferURL, cmd.TransferToken, spoolPath, baseGeneration, m.workerID)
		if err != nil {
			return fail(cmd.CommandID, session.CommandErrorTransferFailed,
				fmt.Sprintf("instancemanager: snapshot upload: %v", err))
		}
		if !att.commit() {
			return m.skipAbandonedTail(cmd)
		}
		// Make the tree durable before the marker stamp below names it (issue #3999).
		// The server writes it through the page cache, so a marker made durable over
		// it alone can outlive it on a power loss, and the skip-hydrate gate then boots
		// the older world the marker does not describe. The sync runs here, after the
		// upload and outside the save-off window: what the marker needs is a durable
		// tree no older than the generation it names, and a sync started now flushes
		// everything the tree held at the pack together with what the server has
		// written since. The spool goes first, so that the sync drops its pages
		// instead of writing them to disk. A tree that cannot be made durable is still
		// published, since the store gains the newest world either way, but it is not
		// stamped: the marker keeps its older generation, which costs the next start a
		// hydrate. ctx, not cmdCtx: this is the committed tail, which may outlive the
		// command's deadline, as the stamp it gates does. The sync's duration is logged,
		// so its cost on a real host can be read off the Worker's log.
		removeSpool()
		treeDurable := true
		syncStart := time.Now()
		if err := (syncOps{syncfs: m.syncfs, fsync: m.fsyncFd}).syncWorkingSet(ctx, workingDir); err != nil {
			treeDurable = false
			m.logger.Warn("snapshot could not make the working set durable; it is published, but the generation marker is not advanced",
				"server_id", cmd.ServerID, "error", err, trips.attr())
		} else {
			m.logger.Info("snapshot made the working set durable",
				"server_id", cmd.ServerID, "sync_ms", time.Since(syncStart).Milliseconds(), trips.attr())
		}
		// Record the NEW generation the publish produced (issue #763): the scratch we
		// just pushed is the source of this store generation, so its local generation
		// advances to match. This keeps a same-Worker restart's held generation equal to
		// the store generation (the API then skips the destructive hydrate). Best-effort
		// (logged, not failed) — see recordGeneration.
		//
		// Conditional on the identity pinned above (issue #2284): this is the unreserved
		// tail, so the tree that was packed may already have been replaced by a new
		// stream's hydrate. Stamping the published generation onto THAT tree is the one
		// outcome that must not happen — it is what the skip-hydrate gate reads, so a
		// marker newer than its tree makes the API skip the hydrate that would correct
		// it. Skipped instead: see recordGenerationIfUnchanged.
		//
		// Declare the generation to the API only when that stamp actually landed (issue
		// #2481). The API mirrors the declaration into the same inventory the gate reads,
		// so a declaration the marker does not back would defeat the guard above over the
		// wire instead of on disk — hence the value is taken FROM the write's report, not
		// from being in this branch.
		//
		// Conditional as well on the tree having been made durable above (issue #3999),
		// for the same reason: a marker durable over a tree that is not can be newer
		// than what a power loss leaves.
		if treeDurable && m.recordGenerationIfUnchanged(ctx, pin, workingDir, cmd.ServerID, gen) {
			declaredGeneration = &gen
		}
		// GC the displaced tree a prior hydrate kept aside (issue #906): a successful
		// publish proves the store now holds (and supersedes) this server's world, so the
		// recovery copy is no longer needed. Mirrors the #845 GC-on-success pattern.
		//
		// Conditional on the same identity pin as the stamp above (issue #2291): what the
		// success supersedes is the tree this snapshot PACKED, so once a concurrent
		// hydrate has replaced that tree the proof no longer covers whatever now sits at
		// .displaced-<id> — which is that hydrate's own recovery copy. Checked against the
		// pin directly rather than against the stamp's return value: that value is also
		// false for an ordinary marker-write I/O error, which is no reason to decline the
		// GC. The tradeoff is stated in STORAGE.md Section 4.6 — the sweep now sometimes
		// leaks a tree it would have reclaimed, until the next successful snapshot for the
		// id reclaims it.
		//
		// The pin goes INTO the sweep as well (issue #3118), because this check cannot
		// cover what the sweep's rename takes: it passes until the racing hydrate renames
		// the working dir aside, and the hydrate can park its live set in the slot in
		// between. The sweep checks again once the tree is out of the slot, while putting
		// it back is still possible.
		if ok, why := pin.current(); ok {
			m.sweepDisplaced(cmd.ServerID, pin.current)
		} else {
			m.logger.Info("skipped sweeping the displaced recovery tree: the working dir is no longer the directory this snapshot packed",
				"server_id", cmd.ServerID, "reason", why)
		}
	} else {
		// Stopped-id snapshot: the set is at rest, no quiesce bracket needed. Use the
		// combined Snapshot (pack+upload) — there is no save-off to release between them.
		_, err := m.transfer.Snapshot(cmdCtx, cmd.TransferURL, cmd.TransferToken, workingDir, baseGeneration, m.workerID)
		if err != nil {
			return failSnapshot(cmd.CommandID, err, fmt.Sprintf("instancemanager: snapshot: %v", err))
		}
		if !att.commit() {
			return m.skipAbandonedTail(cmd)
		}
		// Stopped-id snapshot succeeded: this is the post-stop FINAL snapshot (or a
		// snapshot of an at-rest set). The working set is now captured authoritatively
		// and the API has typically already unassigned this Worker, so the local scratch
		// is redundant — GC it now to reclaim disk and shrink the stale-leftover surface
		// (#762's anti-accumulation goal, relocated here from the stop path so the final
		// snapshot can no longer pack an empty dir, issue #841). The GC is deferred to
		// AFTER a successful publish: a failed snapshot returned above with the scratch
		// intact, so nothing is lost. The reservation taken in the stopped branch is
		// still held (released by the deferred release on return), so no racing hydrate
		// or start can recreate the dir between the publish and this removal. Recording
		// the new generation would be pointless work on a dir we are about to delete —
		// and declaring one to the API (issue #2481) would be a lie about what this
		// Worker holds: the API would record held == store for a scratch that no longer
		// exists, take the short held-start grace, and start with skip_hydrate over
		// nothing. That start is now REFUSED at launch rather than booted into an empty
		// directory (handleStart, issue #2499), so the declaration would cost a refusal
		// and a corrective hydrate instead of a #696-class world rollback — still wrong,
		// and still not worth making the guard earn its keep on.
		m.removeScratch(cmd.ServerID)
	}
	return session.CommandResult{
		CommandID: cmd.CommandID, Success: true, HeldGeneration: declaredGeneration,
	}
}

// checkWorkingSet runs the pre-pack region fsck (issue #927: ONE rule set — a
// non-4096-aligned tail is the normal on-disk shape, not a tear, on both the
// running and the stopped path; the `stopped => padded` invariant the old strict
// mode relied on does not survive a sweep-stop timeout / SIGKILL / crash). For a
// stopped (at-rest) set it is a single fail-closed scan. For a RUNNING server it
// retries on detected corruption up to snapshotFsckAttempts times with
// fsckRetryDelay backoff (#907): the quiesce settle-wait has already let the async
// save's region writes complete, so a residual tear is a non-chunk writer racing
// the scan, and that transient should not veto a periodic snapshot — so the latest
// clean attempt wins, and only a corruption that persists across every attempt
// refuses the snapshot. A fsck I/O error is returned as-is (the caller treats it as
// best-effort) and is not retried. On ctx cancellation it returns ctx.Err() (not the
// last corrupt report) so a cancelled snapshot is not misclassified as corruption.
func (m *Manager) checkWorkingSet(ctx context.Context, serverID, workingDir string, running bool) (regioncheck.Report, error) {
	if !running {
		return m.regions.CheckWorkingSet(ctx, workingDir)
	}
	var report regioncheck.Report
	for attempt := 1; ; attempt++ {
		var err error
		report, err = m.regions.CheckWorkingSet(ctx, workingDir)
		if err != nil || report.Healthy() || attempt >= snapshotFsckAttempts {
			return report, err
		}
		m.logger.Warn("snapshot pre-pack region fsck found corruption on a running world; retrying",
			"server_id", serverID, "attempt", attempt, "corrupt", len(report.Corrupt), "scanned", report.Scanned)
		select {
		case <-ctx.Done():
			// A cancelled/timed-out snapshot must not surface the last (corrupt) report
			// with a nil error — that would misclassify the cancel as "N/N region files
			// corrupt". Return ctx.Err(); the caller fails the command on it (issue #3511).
			return report, ctx.Err()
		case <-time.After(m.fsckRetryDelay):
		}
	}
}

// quiesceRunning brackets a running-server snapshot so the world is not written
// during the working-dir copy (#694). It opens RCON, disables auto-save
// (save-off), issues a plain non-blocking save-all, then waits for the
// asynchronous save to settle (settleWorkingSet: the region files' (mtime, size)
// stop changing across a quiet window) so the fsck/copy reads a fully-written
// world. It returns (quiesced, restore, cause). quiesced is true only when the
// on-disk state is actually quiesced — RCON opened AND save-off AND save-all
// succeeded AND the save settled within the budget; the caller refuses the
// periodic snapshot otherwise rather than packing a live world (#907). cause is
// why it is not quiesced, which the refusal names: the RCON open failure, so the
// caller can name a refused server.properties (issue #3347), the failed command,
// or why the settle-wait gave up (issue #3977). Each command's round trip,
// the restore's save-on included, is recorded in trips for the caller's log
// lines as well as this bracket's own (issue #4038).
//
// It deliberately uses a non-blocking save-all, NOT save-all flush: the
// synchronous flush runs on the Minecraft main thread and crashed survival-main in
// production on 2026-06-08 by parking a tick past max-tick-time and tripping the
// Server Watchdog (issue #693). The settle-wait recovers the on-disk guarantee a
// plain save-all lacks (it returns before the async save completes) without ever
// parking the main thread.
//
// The save-on restore is still guaranteed whenever save-off succeeded: the
// returned restore re-enables auto-save with save-on (only when save-off actually
// succeeded) and always closes the RCON connection. It runs save-on on a context
// detached from ctx (carrying restoreSaveTimeout) so a cancelled or timed-out
// request still re-enables auto-save. Because the rcon client poisons its
// connection on ANY Execute error (a failed/timed-out save-all leaves the same
// client returning ErrConnBroken), the restore redials a fresh connection — with
// the credentials this open resolved, when the connection can (issue #3511) — and
// retries save-on once if the first attempt fails — otherwise a
// running server would be left with auto-save permanently OFF (#694 hard
// requirement). A final failure is logged loudly: auto-save stuck off is
// operator-actionable.
//
// That restore runs on the snapshot's session lane, which a Worker shutdown does
// not join, so the bracket is also armed with Close before save-off goes out
// (armSnapshotSaveOff, issue #3176): Close cancels the snapshot, then restores the
// save-on itself. Once the Worker is closing, the bracket is not opened: no
// save-off is sent and the world is reported not quiesced.
func (m *Manager) quiesceRunning(ctx context.Context, serverID, workingDir string, att *snapshotAttempt, trips rconRoundTrips) (bool, func(), error) {
	driverName, mcVersion := m.controlTargetFor(serverID)
	raw, err := m.openControl(ctx, serverID, driverName, mcVersion)
	if err != nil {
		m.logger.Warn("snapshot quiesce: open rcon failed", "server_id", serverID, "error", err)
		return false, func() {}, err
	}
	// Every redial of this bracket reuses the credentials the open just resolved
	// when the connection offers that (issue #3511): server.properties lives on the
	// working set's storage, and a read stuck there must not hold the save-on.
	dial := func(dialCtx context.Context) (execution.ServerControl, error) {
		if r, ok := raw.(redialer); ok {
			return r.Redial(dialCtx)
		}
		return m.openControl(dialCtx, serverID, driverName, mcVersion)
	}
	// Wrap in resilientControl (#919): a mid-bracket Execute error poisons the
	// rcon connection, so save-all after a timed-out save-off (or save-on after
	// a timed-out save-all) would return ErrConnBroken instantly. The wrapper
	// auto-redials so the bracket's trailing commands still reach the server.
	ctrl := &resilientControl{
		inner:    raw,
		dial:     dial,
		logger:   m.logger,
		serverID: serverID,
		clock:    m.clock,
		trips:    trips,
	}

	// Arm the debt before save-off goes on the wire, so Close finds this attempt
	// (issue #3176). Refused, the Worker is closing: Close has read the map for the
	// last time, so nothing would restore a save-off sent now, and none is sent.
	saveOff := m.armSnapshotSaveOff(serverID, att, dial)
	var cause error
	if !saveOff {
		cause = errors.New("worker closing")
	} else {
		_, err := ctrl.Execute(ctx, "save-off")
		// Close's restore holds on this edge, so it is closed as soon as the write is
		// back, on an error too: a round trip that failed may still have landed.
		close(att.written)
		if err != nil {
			m.logger.Warn("snapshot save-off failed; snapshot will not be quiesced",
				"server_id", serverID, "error", err, trips.attr())
			saveOff = false
			cause = fmt.Errorf("save-off: %w", err)
		} else if _, err := ctrl.Execute(ctx, "save-all"); err != nil {
			m.logger.Warn("snapshot save-all failed", "server_id", serverID, "error", err, trips.attr())
			cause = fmt.Errorf("save-all: %w", err)
		} else {
			cause = m.settleWorkingSet(ctx, settleForSnapshot, serverID, workingDir, m.settleBudget)
		}
	}

	return cause == nil, func() {
		defer func() { _ = ctrl.Close() }()
		if !saveOff {
			return
		}
		if m.restoreSaveOn(ctx, serverID, ctrl, dial, trips) {
			att.saveOnRestored()
		}
	}, cause
}

// flushBeforeStopWithDriver drives the live world's dirty chunks to disk before
// a graceful stop (issue #1007). The driver calls it always before tryRCONStop
// on the graceful path, because MC's own shutdown save does NOT reliably flush
// dirty region chunks when a player was connected.
//
// It issues a non-blocking save-all (the SAME mechanism quiesceRunning uses —
// NOT save-all flush, whose synchronous flush parked a tick past max-tick-time
// and tripped the Server Watchdog into a production crash, #693) and waits for
// the asynchronous save to settle (settleWorkingSet: the region files' (mtime,
// size) stop changing) so the chunks have landed on disk before the terminate.
//
// driverName is the driver that runs this server and mcVersion its Minecraft
// version, both captured before the instance was evicted from the manager's map
// (controlTargetFor would return empty after eviction).
//
// It is best-effort and bounded: any failure — RCON cannot be opened, save-off or
// save-all errors, the settle scan fails, or the save never settles within the
// budget — is logged with its cause and the stop proceeds anyway. Wedging a stop
// on a save failure would be strictly worse than the pre-fix behavior; the common
// path completes the flush. The settle may use what ctx has left once save-all has
// answered, less flushSettleMargin (issue #3503): the driver bounds the whole
// flush with ctx (defaultFlushTimeout, 90 s), so the settle stays inside the stop
// budget sized from it, and gives up before ctx ends under it. A ctx with no deadline (the driver always sets one) leaves
// the settle m.settleBudget.
//
// save-off is issued first to disable MC's auto-save disk writes (#1038): without
// it, an active player's actions continuously generate new chunk writes, so
// settleWorkingSet never converges within the budget. save-on is NOT sent — the
// server is about to be stopped, so there is nothing to restore, and re-enabling
// writes during the settle window would reintroduce the convergence problem.
//
// That leaves auto-save off on a server that is still running until the stop
// resolves, so a save-off that LANDED is recorded in pendingSaveOn: a stop that
// confirms termination has nothing to restore, one that fails reaches
// restoreSaveOnAfterFailedStop, and a Worker that starts closing before either
// happens settles the debt itself rather than leaving it to the next boot (issue
// #3166).
func (m *Manager) flushBeforeStopWithDriver(ctx context.Context, serverID, driverName, mcVersion string) bool {
	raw, err := m.openControl(ctx, serverID, driverName, mcVersion)
	if errors.Is(err, execution.ErrServerPropertiesUnreadable) {
		// RCON's credentials are in the refused file, so there is nothing to dial.
		// The stop is not failed for it and the API is not told (issue #3347). The
		// driver falls back to its stop signal and waits while the server's own
		// shutdown save keeps writing, but a server killed after the idle window or at
		// the cap is left with a partial save (issue #3436), so the WARN promises none.
		m.logger.Warn("stop flush: server.properties is not a regular file or is too large, so RCON cannot be opened; "+
			"skipping the final save-all and falling back to a stop signal: the server's own shutdown save is "+
			"waited for while it keeps writing, but a server killed after the idle window or at the cap is left "+
			"with a partial save",
			"server_id", serverID, "error", err)
		return false
	}
	if err != nil {
		m.logger.Warn("stop flush: open rcon failed; stopping without a final save",
			"server_id", serverID, "error", err)
		return false
	}
	// Wrap in resilientControl (#919/#1040): a save-off failure poisons the rcon
	// connection, so save-all on the same client returns ErrConnBroken instantly.
	// The wrapper auto-redials so save-all degrades to the pre-save-off behavior
	// (flush without quiesce) instead of silently losing the flush entirely. It
	// records each command's round trip in trips, which the lines below carry
	// (issue #4038).
	trips := rconRoundTrips{}
	ctrl := &resilientControl{
		inner: raw,
		dial: func(dialCtx context.Context) (execution.ServerControl, error) {
			return m.openControl(dialCtx, serverID, driverName, mcVersion)
		},
		logger:   m.logger,
		serverID: serverID,
		clock:    m.clock,
		trips:    trips,
	}
	defer func() { _ = ctrl.Close() }()

	// Record the debt BEFORE the command goes on the wire, not after it answers.
	// rcon.Execute writes save-off and only then waits for a reply, so a round trip
	// that times out says nothing about whether Minecraft ran it — and even a clean
	// success can be interrupted between the reply and the record. Recording first is
	// the only ordering with no window, and it errs the way that costs least: a debt
	// for a save-off that never landed is one idempotent save-on, while a missing one
	// is a surviving world that saves nothing (issue #3166).
	//
	// The bracket is opened here rather than at the dial above because a flush that
	// could not dial never sends anything, and the forced stop path never calls this
	// function at all (TestForcedFailedStopSkipsSaveOn).
	//
	// A REFUSED debt means the ledger is sealed, and then auto-save must not be
	// disabled at all: Close has joined everything it joins and read the ledger for
	// the last time, so nothing would ever re-enable it. This lane reaches the dial
	// only because it was dispatched before the shutdown began, and it is not joined,
	// so the process exits under it mid-escalation — the stop the quiesce exists to
	// protect never completes anyway. Skipping costs this one stop its quiesce, no
	// more than a save-off that fails already does (#1038), and it is the only shape
	// that cannot leave auto-save off: nothing was turned off.
	written, quiesce := m.markPendingSaveOn(serverID, driverName, mcVersion)

	// Disable auto-save so settleWorkingSet converges quickly even with active
	// players (#1038). Best-effort: if save-off fails, save-all still runs — the
	// settle may time out but the flush is no worse than before this fix.
	if !quiesce {
		m.logger.Warn("stop flush: worker is closing; skipping save-off so auto-save cannot be left disabled",
			"server_id", serverID)
	} else {
		_, err := ctrl.Execute(ctx, "save-off")
		// Close the edge the moment the write is back, before anything is done with its
		// outcome: a shutdown restore for this id is holding on it, and what it needs to
		// know is that the command is no longer in flight — not whether it was answered.
		// Closed on the error path too, for the same reason the entry was recorded before
		// the write: a round trip that failed may still have disabled auto-save.
		close(written)
		if err != nil {
			m.logger.Warn("stop flush: save-off failed; proceeding with save-all",
				"server_id", serverID, "error", err, trips.attr())
		}
	}

	if _, err := ctrl.Execute(ctx, "save-all"); err != nil {
		m.logger.Warn("stop flush: save-all failed; stopping without a final save",
			"server_id", serverID, "error", err, trips.attr())
		return false
	}
	budget := m.settleBudget
	if deadline, ok := ctx.Deadline(); ok {
		budget = max(deadline.Sub(m.clock.Now())-flushSettleMargin, 0)
	}
	if err := m.settleWorkingSet(ctx, settleForStop, serverID, filepath.Join(m.scratchDir, serverID), budget); err != nil {
		m.logger.Warn("stop flush: working set did not settle; stopping anyway",
			"server_id", serverID, "error", err, trips.attr())
		return false
	}
	// The one line a clean flush writes, so its round trips are logged as well as a
	// failed one's (issue #4038).
	m.logger.Info("stop flush: working set settled", "server_id", serverID, trips.attr())
	return true
}

// restoreSaveOn re-enables auto-save after a running-server snapshot quiesce.
// It runs on a context detached from the request's (carrying restoreSaveTimeout)
// so a cancelled/timed-out snapshot still re-enables auto-save. The save-all/settle
// step may have failed and poisoned ctrl's connection (the rcon client marks the
// connection broken on any Execute error), so a save-on on the same ctrl can return
// ErrConnBroken instantly; on any failure it redials a fresh RCON connection with
// dial (quiesceRunning's: the open's own credentials where the connection can
// reuse them, issue #3511) and retries save-on once with a short backoff inside the timeout, so
// a running server is never left with auto-save permanently OFF (#694). A final
// failure is logged loudly — auto-save stuck off is operator-actionable. ctrl
// records the first save-on's round trip in trips, and the retry's is recorded
// here, so trips holds the last attempt's (issue #4038).
func (m *Manager) restoreSaveOn(ctx context.Context, serverID string, ctrl execution.ServerControl, dial func(context.Context) (execution.ServerControl, error), trips rconRoundTrips) bool {
	restoreCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), restoreSaveTimeout)
	defer cancel()

	_, err := ctrl.Execute(restoreCtx, "save-on")
	if err == nil {
		return true
	}
	m.logger.Warn("snapshot save-on failed on the quiesce connection; redialing",
		"server_id", serverID, "error", err, trips.attr())

	// The quiesce connection is poisoned (a prior failed Execute closed it). Back
	// off briefly inside the restore budget, then redial a fresh connection and
	// retry save-on once.
	select {
	case <-restoreCtx.Done():
		m.logger.Error("snapshot save-on NOT restored; server left with auto-save disabled",
			"server_id", serverID, "error", restoreCtx.Err(), trips.attr())
		return false
	case <-time.After(m.fsckRetryDelay):
	}

	fresh, err := dial(restoreCtx)
	if err != nil {
		m.logger.Error("snapshot save-on NOT restored; redial failed, server left with auto-save disabled",
			"server_id", serverID, "error", err, trips.attr())
		return false
	}
	defer func() { _ = fresh.Close() }()
	start := m.clock.Now()
	_, err = fresh.Execute(restoreCtx, "save-on")
	trips["save-on"] = m.clock.Now().Sub(start)
	if err != nil {
		m.logger.Error("snapshot save-on NOT restored after redial; server left with auto-save disabled",
			"server_id", serverID, "error", err, trips.attr())
		return false
	}
	return true
}

// restoreSaveOnAfterFailedStop re-enables auto-save on a server whose graceful
// stop failed (the container/process survived Kill). The pre-stop flush issued
// save-off to quiesce the world; because the stop never confirmed termination,
// the server keeps running with auto-save disabled — every block edit, chest
// open, and mob move since the flush is at risk if the JVM crashes before the
// reconciler retries (issue #2021).
//
// Unlike restoreSaveOn (the snapshot path), the caller's RCON connection is
// already closed and the instance was evicted from startCmds by
// takeStoppableReserve, so controlTargetFor would return empty. The helper
// accepts driverName and mcVersion explicitly (captured before eviction) and
// dials a fresh RCON connection on a context detached from the (possibly
// cancelled) request.
//
// It is no longer the only closer of that bracket: restoreSaveOnWhileClosing
// settles the same debt from pendingSaveOn when the Worker starts closing with the
// escalation still in flight (issue #3166). The two are independent and both
// idempotent — this one runs whenever the graceful stop failed, whether or not the
// shutdown already pre-empted it.
//
// gen is the save-off generation current when the restore starts. Only a restore
// that succeeds settles it. A failed one leaves the ledger entry in place, so a
// retry stop whose own flush cannot reach save-off still restores, and Close still
// drains it (issue #3485).
func (m *Manager) restoreSaveOnAfterFailedStop(ctx context.Context, serverID, driverName, mcVersion string, gen uint64) {
	if err := m.dialAndSaveOn(ctx, restoreSaveTimeout, serverID, driverName, mcVersion); err != nil {
		// A Close restore may have settled the save-off while this dial was in
		// flight, and then there is nothing left disabled to report (issue #3485).
		if m.unsettledSaveOffGen(serverID) == 0 {
			m.logger.Info("failed stop: save-on did not reach the server, but its save-off was already settled; nothing to restore",
				"server_id", serverID, "driver", driverName, "error", err)
			return
		}
		m.logger.Error("failed stop: auto-save NOT restored; surviving server is running with auto-save disabled",
			"server_id", serverID, "driver", driverName, "error", err)
		return
	}
	m.settleSaveOff(serverID, gen)
	m.logger.Warn("stop failed with the server possibly still alive; re-enabled auto-save on the survivor",
		"server_id", serverID)
}

// restoreSaveOnWhileClosing re-enables auto-save on a server whose pre-stop flush
// disabled it and whose stop is STILL IN FLIGHT when the Worker starts closing
// (issue #3166). It is the same RCON call restoreSaveOnAfterFailedStop makes,
// issued at the start of the shutdown instead of at the end of the escalation:
// both outcomes of that escalation are fine to have pre-empted — a stop that
// confirms termination leaves nobody to read the setting, and one that does not
// reaches its own restore, which is idempotent.
//
// It differs from that one in two ways beyond its logging, which says "the stop has
// not finished" rather than "the stop failed" because that is the true thing to tell
// an operator here. First, it HOLDS until the bracket's save-off write has returned:
// the ledger entry exists from before that write, so the entry alone does not say the
// command has gone out, and a restore that overtook it would leave auto-save off (the
// second clause of the ledger invariant, saveOnTarget). Second, it carries a much
// shorter budget (closingSaveOnTimeout) covering the hold and the restore together:
// the failed-stop restore is hidden inside a join Close is doing anyway, while this
// one is added to the Worker's shutdown.
func (m *Manager) restoreSaveOnWhileClosing(serverID string, target saveOnTarget) {
	// Do not overtake the save-off this bracket may still be writing. The entry exists
	// from before the command goes on the wire, so reading it says nothing about
	// whether the write has happened; the edge says that, and it is the second clause
	// of the ledger invariant (saveOnTarget).
	// The hold and the restore share ONE budget, so the drain still costs at most one
	// closingSaveOnTimeout rather than two. A write that returns at the very last
	// instant leaves a non-positive remainder, which makes the dial below fail at once
	// through its own error path — no separate branch for it.
	deadline := time.Now().Add(m.closingSaveOnTimeout)
	hold := time.NewTimer(m.closingSaveOnTimeout)
	defer hold.Stop()
	select {
	case <-target.written:
	case <-hold.C:
		// DECLINE rather than guess, and this is the honest inference rather than a
		// concession: a save-off whose write has not returned within the budget is one
		// the server is not answering, so it most likely never landed and auto-save is
		// still on — while a save-on issued over a save-off that lands afterwards leaves
		// auto-save OFF, which is the state being repaired. Such a server is exactly the
		// one containerdriver.sweepSaveOn reaches at the next boot (issue #1710).
		m.logger.Error("worker closing: auto-save NOT restored; the server never confirmed its save-off, so a restore could be overtaken by it",
			"server_id", serverID, "driver", target.driver, "timeout", m.closingSaveOnTimeout)
		return
	}
	if err := m.dialAndSaveOn(context.Background(), time.Until(deadline), serverID, target.driver, target.mcVersion); err != nil {
		// A stop lane may have settled the save-off meanwhile — its own restore
		// succeeded, or the process is confirmed gone — and then there is nothing
		// left disabled to report (issue #3485).
		if m.unsettledSaveOffGen(serverID) == 0 {
			m.logger.Info("worker closing: save-on did not reach the server, but its save-off was already settled by its stop; nothing to restore",
				"server_id", serverID, "driver", target.driver, "error", err)
			return
		}
		m.logger.Error("worker closing: auto-save NOT restored on a server whose stop is still in flight; if it survives the stop it runs with auto-save disabled until the next Worker boot",
			"server_id", serverID, "driver", target.driver, "error", err)
		return
	}
	m.settleSaveOff(serverID, target.gen)
	m.logger.Warn("worker closing: re-enabled auto-save on a server whose stop is still in flight",
		"server_id", serverID)
}

// restoreSnapshotSaveOnWhileClosing re-enables auto-save on a server whose running
// snapshot Close has just cancelled (issue #3176). It keeps restoreSaveOnWhileClosing's
// two rules under one closingSaveOnTimeout: it holds until the quiesce's save-off
// has returned, and declines if that has not happened within the budget, since a
// save-on the save-off overtakes leaves auto-save off. The same budget covers the
// wait for the server's RCON gate (issue #4257). It dials with the quiesce's own
// credentials (dial), not openControl, because server.properties sits on the
// storage that may be stuck (issue #3511).
func (m *Manager) restoreSnapshotSaveOnWhileClosing(serverID string, att *snapshotAttempt, dial func(context.Context) (execution.ServerControl, error)) {
	ctx, cancel := context.WithTimeout(context.Background(), m.closingSaveOnTimeout)
	defer cancel()
	select {
	case <-att.written:
	case <-ctx.Done():
		m.logger.Error("worker closing: auto-save NOT restored on a cancelled snapshot; the server never confirmed its save-off, so a restore could be overtaken by it",
			"server_id", serverID, "timeout", m.closingSaveOnTimeout)
		return
	}
	ctrl, err := dial(ctx)
	if err == nil {
		_, err = ctrl.Execute(ctx, "save-on")
		_ = ctrl.Close()
	}
	if err != nil {
		m.logger.Error("worker closing: auto-save NOT restored on a cancelled snapshot; the server runs with auto-save disabled until the next Worker boot",
			"server_id", serverID, "error", err)
		return
	}
	att.saveOnRestored()
	m.logger.Warn("worker closing: cancelled the running snapshot and re-enabled auto-save",
		"server_id", serverID)
}

// dialAndSaveOn dials a FRESH RCON connection for serverID and issues save-on on
// a context detached from ctx and bounded by restoreSaveTimeout, so a cancelled
// request — or a Worker already shutting down — still re-enables auto-save. It is
// the mechanism both out-of-band restores share; each caller logs its own framing.
//
// A fresh dial rather than a reused one is the point: the caller's connection is
// closed by then (the flush's ctrl) or poisoned (the rcon client marks the
// connection broken on any Execute error), and the instance is evicted from
// startCmds, so driverName and mcVersion have to be passed in — controlTargetFor
// would answer empty (issues #2021, #1712, #3116).
func (m *Manager) dialAndSaveOn(ctx context.Context, timeout time.Duration, serverID, driverName, mcVersion string) error {
	restoreCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), timeout)
	defer cancel()
	ctrl, err := m.openControl(restoreCtx, serverID, driverName, mcVersion)
	if err != nil {
		return fmt.Errorf("open rcon: %w", err)
	}
	defer func() { _ = ctrl.Close() }()
	if _, err := ctrl.Execute(restoreCtx, "save-on"); err != nil {
		return fmt.Errorf("save-on: %w", err)
	}
	return nil
}

// saveOnTarget is one entry in the ledger: the RCON target of an outstanding
// pre-stop save-off — the driver that runs the server and its Minecraft version, the
// pair every out-of-band save-on needs to resolve the dial host (#1712) and the
// password's charset (#3116) after the instance has been evicted — plus the edge that
// orders the restore after the write.
//
// THE LEDGER INVARIANT, which the three windows of issues #3166's review rounds were
// all failures of, stated once so the protocol is a rule rather than a series of
// boundary fixes:
//
//	For every save-off this manager writes, exactly one of these restores it:
//	  - the lane, when attemptStop's outcome calls for restoreSaveOnAfterFailedStop;
//	    the entry is cleared only once that has succeeded, so the clear cannot race
//	    it, and a failed one leaves the entry for a later attempt or Close;
//	  - a Close drain, and only after the write has RETURNED, so the restore can
//	    never precede the save-off it undoes.
//	A save-off is never written for a bracket the seal refused, and no bracket is
//	opened after the seal.
//
// The invariant covers the stop's bracket. A running snapshot's bracket has its own
// drain under the same two rules (issue #3176): snapshotSaveOffs instead of the
// ledger, Close's restore holds on snapshotAttempt.written, and no bracket is armed
// once closed is set, which takes the seal's place.
//
// written is that second clause's mechanism: the flush creates the entry before the
// command goes on the wire and closes this channel once the Execute has returned,
// whatever it returned. A drain waits on it before dialing. Everything between the
// mark and the write therefore sits on one side of a real happens-before edge — the
// statement gap, a preemption of any length, a slow write, resilientControl's redial
// retry — instead of racing the drain.
//
// The rejected alternative was a claim the sender re-checks: the drain takes the
// entry, and a flush that no longer owns one does not write. It cannot be made total.
// check-then-write is two steps, so a drain claiming between them still lands its
// save-on first, and closing THAT would need m.mu held across RCON I/O — which would
// serialise every server's flush behind one lock. Ordering the write ahead of the
// restore needs no lock at all, because the flush is the only writer of the edge and
// the drain only reads it.
type saveOnTarget struct {
	driver    string
	mcVersion string
	written   chan struct{}
	// gen is the save-off generation this entry restores (see unsettledSaveOff).
	gen uint64
}

// markPendingSaveOn records that serverID's pre-stop flush is about to disable
// auto-save, and returns the edge the caller MUST close once its save-off write has
// returned — see saveOnTarget for the ledger invariant this pair implements. It also
// reports whether the debt was taken on, and a FALSE means the caller must not disable
// auto-save at all: the ledger is sealed, Close has already read it for the last time,
// and a bracket opened now would be closed by nobody.
//
// The seal is what bounds Close's drain to two passes instead of a loop. Without it
// the drain would have to keep re-reading — a stop dispatched before the shutdown
// began has its own RCON dial (a TCP connect plus an AUTH handshake, up to rcon's
// 30 s ceiling) between the command and its save-off, so it can arm a debt long after
// the first read — and a loop whose exit depends on no lane re-arming is a loop whose
// termination is an argument about other code. Refusing instead makes it a local
// invariant: after the seal, no debt can exist, so the pass that set it is the last
// one needed.
func (m *Manager) markPendingSaveOn(serverID, driverName, mcVersion string) (chan struct{}, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.saveOnSealed {
		return nil, false
	}
	written := make(chan struct{})
	m.saveOffSeq++
	m.pendingSaveOn[serverID] = saveOnTarget{driver: driverName, mcVersion: mcVersion, written: written, gen: m.saveOffSeq}
	m.unsettledSaveOff[serverID] = m.saveOffSeq
	return written, true
}

// clearPendingSaveOnLocked settles every save-off on serverID, because the process
// is confirmed gone. Without it a later Close or retry stop would dial a server
// that no longer exists. The caller must hold m.mu.
func (m *Manager) clearPendingSaveOnLocked(serverID string) {
	delete(m.pendingSaveOn, serverID)
	delete(m.unsettledSaveOff, serverID)
}

// settleSaveOff records that a save-on restored serverID's save-offs up to
// generation gen. A newer save-off, and its ledger entry, stay outstanding.
func (m *Manager) settleSaveOff(serverID string, gen uint64) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if g, ok := m.unsettledSaveOff[serverID]; ok && g <= gen {
		delete(m.unsettledSaveOff, serverID)
	}
	if e, ok := m.pendingSaveOn[serverID]; ok && e.gen <= gen {
		delete(m.pendingSaveOn, serverID)
	}
}

// unsettledSaveOffGen returns the generation of the latest save-off that may still
// be in effect on serverID, or 0 when none is (issue #3485).
func (m *Manager) unsettledSaveOffGen(serverID string) uint64 {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.unsettledSaveOff[serverID]
}

// takePendingSaveOn hands Close the whole outstanding set and empties it, so the
// restores it issues cannot be issued a second time.
func (m *Manager) takePendingSaveOn() map[string]saveOnTarget {
	return m.drainPendingSaveOn(false)
}

// sealPendingSaveOn is Close's LAST read: it takes the outstanding set and, in the
// same critical section, forbids any further debt. Doing both under one lock is what
// makes it final — a mark either lands before this and is in the map it returns, or
// observes the seal and never opens a bracket at all.
func (m *Manager) sealPendingSaveOn() map[string]saveOnTarget {
	return m.drainPendingSaveOn(true)
}

func (m *Manager) drainPendingSaveOn(seal bool) map[string]saveOnTarget {
	m.mu.Lock()
	defer m.mu.Unlock()
	if seal {
		m.saveOnSealed = true
	}
	pending := m.pendingSaveOn
	m.pendingSaveOn = map[string]saveOnTarget{}
	return pending
}

// settleWorkingSet waits for an asynchronous save-all to finish writing the
// working set's region files before the fsck/copy reads them (#907). It snapshots
// the (mtime, size) of every .mca under workingDir, re-scans every settlePollInterval,
// and returns nil once two consecutive scans are identical — the save's region
// writes have stopped. Otherwise it returns why the world did not settle: once
// budget has passed on the manager's clock it gives up with errSettleBudget, so a
// world that never settles refuses the periodic snapshot (quiesce_unavailable)
// instead of waiting unbounded, and on ctx cancellation it returns ctx's error. A
// scan that met an entry swapped under it (errSettleUncertain) is "not yet
// settled" and retried within the budget: only two consecutive complete scans can
// settle. Any other scan error ends the wait at once and is returned (issue
// #3977): the scan cannot run, so no later one can settle either, and waiting out
// the budget would only hide the cause, such as a working set nested deeper than
// settleScanMaxDepth. The budget-exhausted WARN counts the uncertain scans, so a
// refusal caused by entries changing under the scan says so, and it is prefixed
// with caller, the operation that ran the wait (issue #3445).
func (m *Manager) settleWorkingSet(ctx context.Context, caller, serverID, workingDir string, budget time.Duration) error {
	deadline := m.clock.Now().Add(budget)
	uncertain := 0
	// scan reports whether the scan was complete, and returns a failed one's error.
	scan := func() (regionState, bool, error) {
		state, err := m.scanRegion(workingDir)
		if errors.Is(err, errSettleUncertain) {
			uncertain++
			return nil, false, nil
		}
		if err != nil {
			return nil, false, fmt.Errorf("settle scan: %w", err)
		}
		return state, true, nil
	}
	prev, complete, err := scan()
	if err != nil {
		return err
	}
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(m.settlePollInterval):
		}
		cur, curComplete, err := scan()
		if err != nil {
			return err
		}
		if complete && curComplete && regionStateEqual(prev, cur) {
			return nil
		}
		if m.clock.Now().After(deadline) {
			m.logger.Warn(caller+": working set did not settle within budget",
				"server_id", serverID, "budget", budget, "uncertain_scans", uncertain)
			return errSettleBudget
		}
		prev, complete = cur, curComplete
	}
}

// errSettleBudget is a settle-wait whose budget passed before two consecutive
// complete scans agreed.
var errSettleBudget = errors.New("instancemanager: working set did not settle within budget")

// The operations that run settleWorkingSet, which its timeout WARN names.
const (
	settleForStop     = "stop flush"
	settleForSnapshot = "snapshot quiesce"
)

// worldProgress is the probe a graceful stop's wait polls (issue #3436,
// InstanceSpec.WorldProgress): the count, total size and newest mtime of the
// working set's .mca files. It comes from the settle-wait's own scan, so it reads
// metadata alone and walks a running server's tree the way that scan does, and an
// incomplete or failed scan is an error the driver counts as no write.
func (m *Manager) worldProgress(root string) func() (execution.WorldProgress, error) {
	return worldProgressOf(m.scanRegion, root)
}

// WorldProgress is worldProgress over the settle scan itself, for a caller with no
// Manager: the startup Sweep, which runs before one exists, watches a running
// orphan's world with it (issue #3445).
func WorldProgress(root string) func() (execution.WorldProgress, error) {
	return worldProgressOf(scanRegionState, root)
}

// worldProgressOf builds the world-progress probe for root from scan.
func worldProgressOf(scan func(root string) (regionState, error), root string) func() (execution.WorldProgress, error) {
	return func() (execution.WorldProgress, error) {
		state, err := scan(root)
		if err != nil {
			return execution.WorldProgress{}, err
		}
		var p execution.WorldProgress
		for _, f := range state {
			p.Files++
			p.Bytes += f.size
			if f.modTime.After(p.Newest) {
				p.Newest = f.modTime
			}
		}
		return p, nil
	}
}

// regionState is a region file's identity for settle detection: its path mapped to
// (mtime, size). Two scans are equal when every file matches on both.
type regionState map[string]struct {
	modTime time.Time
	size    int64
}

// scanRegionState records the (mtime, size) of every .mca under root. An absent
// root yields an empty map (a server with no published working set), not an error.
//
// It runs as root over a RUNNING server's working set, which that server's code can
// rearrange at any moment, so it walks the way the region check and the snapshot
// that follow it do (issue #3388; regionfsck.CheckWorkingSet): root is the one name
// resolved by path, every directory below it is opened relative to its parent's
// descriptor with O_NOFOLLOW|O_DIRECTORY, and a region file's (mtime, size) is an
// lstat relative to its directory's descriptor. A directory swapped for a link
// between the listing and the open is not followed out of the working set.
//
// A directory gone or of another kind by the time the scan opens it, one removed
// between its open and its listing, one whose listing changed while it was read,
// or a region file gone by the time the scan lstats it, ends the scan with
// errSettleUncertain:
// the scan is incomplete, and an incomplete scan must never be one of the two that
// certify a settled save — a skipped directory may be a region directory still
// being written. So server code that keeps swapping names under the scan keeps its
// own settle-wait polling until the budget, as server code that keeps writing a
// region file does; neither can be told apart from a save still in flight.
//
// A region file replaced by something else is lstat'ed as whatever replaced it,
// and compared as a rewrite of it would be.
func scanRegionState(root string) (regionState, error) {
	rootFd, err := unix.Open(root, settleDirFlags, 0)
	if errors.Is(err, unix.ENOENT) {
		return regionState{}, nil
	}
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: root, Err: err}
	}
	state := regionState{}
	if err := scanRegionDir(rootFd, root, 0, state); err != nil {
		return nil, err
	}
	return state, nil
}

// errSettleUncertain is a scan that met an entry gone or of another kind since its
// directory was listed, or a directory whose listing changed while it was read: it
// is incomplete, and says nothing about whether the save has settled.
var errSettleUncertain = errors.New("instancemanager: an entry changed under the settle scan")

// settleDirFlags opens a directory of the settle scan without following a link.
const settleDirFlags = unix.O_RDONLY | unix.O_DIRECTORY | unix.O_NOFOLLOW | unix.O_CLOEXEC

// settleScanMaxDepth bounds how deep the settle scan descends, at the bound of the
// region check and the snapshot walk that follow it (regionfsck.maxWalkDepth,
// datatransfer.maxPackDepth) and for their reason: the scan holds one descriptor per
// level, in a descriptor table every server on the Worker shares, and the tree's
// shape is the server's to choose.
const settleScanMaxDepth = 128

// settleOpenDirAt opens the directory name below dirFd, settleStatAt lstats the
// entry name below dirFd, and settleReadDir lists the open directory d; the first
// two resolve that one name only. They are variables so a test can swap an entry
// at an exact point of the scan without racing real filesystem timings;
// production never reassigns them.
var (
	settleOpenDirAt = func(dirFd int, name string) (int, error) {
		return unix.Openat(dirFd, name, settleDirFlags, 0)
	}
	settleStatAt = func(dirFd int, name string, st *unix.Stat_t) error {
		return unix.Fstatat(dirFd, name, st, unix.AT_SYMLINK_NOFOLLOW)
	}
	settleReadDir = func(d *os.File) ([]os.DirEntry, error) {
		return d.ReadDir(-1)
	}
)

// scanRegionDir records into state every .mca beneath the directory behind dirFd,
// which it closes. path is the directory's path as the caller spelled root; it keys
// state and labels errors and is never resolved. depth is the directory's level
// below root.
func scanRegionDir(dirFd int, path string, depth int, state regionState) error {
	dir := os.NewFile(uintptr(dirFd), path)
	defer func() { _ = dir.Close() }()
	// A listing that takes several getdents64 calls is not atomic against a rename
	// between them: a directory and a file exchanged by renameat2(RENAME_EXCHANGE)
	// can both list as files, and the scan would skip the directory unopened (issue
	// #3390). So the directory is listed twice, and two listings that disagree make
	// the scan uncertain.
	entries, err := settleReadDir(dir)
	var again []os.DirEntry
	if err == nil {
		// The rewind also drops what os.File buffered from the first listing.
		if _, err = dir.Seek(0, io.SeekStart); err == nil {
			again, err = settleReadDir(dir)
		}
	}
	if errors.Is(err, unix.ENOENT) {
		// Removed since its open.
		return errSettleUncertain
	}
	if err != nil {
		return &os.PathError{Op: "readdir", Path: path, Err: err}
	}
	if !sameListing(entries, again) {
		return errSettleUncertain
	}
	for _, entry := range entries {
		name := entry.Name()
		entryPath := filepath.Join(path, name)
		if entry.IsDir() {
			if depth+1 > settleScanMaxDepth {
				return fmt.Errorf("instancemanager: working set is nested deeper than %d directories at %q: %w",
					settleScanMaxDepth, entryPath, scratchformat.ErrMemberNameRefused)
			}
			fd, err := settleOpenDirAt(dirFd, name)
			if errors.Is(err, unix.ENOENT) || errors.Is(err, unix.ENOTDIR) {
				// Gone, or replaced by anything else (a link included), since the
				// listing.
				return errSettleUncertain
			}
			if err != nil {
				return &os.PathError{Op: "open", Path: entryPath, Err: err}
			}
			if err := scanRegionDir(fd, entryPath, depth+1, state); err != nil {
				return err
			}
			continue
		}
		if !strings.HasSuffix(name, ".mca") {
			continue
		}
		var st unix.Stat_t
		err := settleStatAt(dirFd, name, &st)
		if errors.Is(err, unix.ENOENT) {
			return errSettleUncertain
		}
		if err != nil {
			return &os.PathError{Op: "lstat", Path: entryPath, Err: err}
		}
		state[entryPath] = struct {
			modTime time.Time
			size    int64
		}{time.Unix(st.Mtim.Unix()), st.Size}
	}
	return nil
}

// sameListing reports whether two listings of one directory hold the same
// (name, type) pairs, in any order: os.File.ReadDir does not sort.
func sameListing(a, b []os.DirEntry) bool {
	if len(a) != len(b) {
		return false
	}
	type listed struct {
		name string
		typ  os.FileMode
	}
	counts := make(map[listed]int, len(a))
	for _, e := range a {
		counts[listed{e.Name(), e.Type()}]++
	}
	for _, e := range b {
		k := listed{e.Name(), e.Type()}
		if counts[k] == 0 {
			return false
		}
		counts[k]--
	}
	return true
}

// regionStateEqual reports whether two region-state scans are identical: the same
// set of files, each with the same (mtime, size). Any add/remove/change means the
// save is still in flight.
func regionStateEqual(a, b regionState) bool {
	if len(a) != len(b) {
		return false
	}
	for p, sa := range a {
		sb, ok := b[p]
		if !ok || !sa.modTime.Equal(sb.modTime) || sa.size != sb.size {
			return false
		}
	}
	return true
}

func (m *Manager) handleStart(ctx context.Context, cmd session.Command) session.CommandResult {
	driver, ok := m.drivers[cmd.Driver]
	if !ok {
		return fail(cmd.CommandID, session.CommandErrorDriverUnavailable,
			fmt.Sprintf("instancemanager: driver %q not offered by this Worker", cmd.Driver))
	}

	launchMode, ok := launchModeFor(cmd.LaunchMode)
	if !ok {
		// An unrecognized launch mode is a malformed command, not a per-precondition
		// case in the #294 contract table; it surfaces as the unpinned INTERNAL code.
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: unknown launch mode %q", cmd.LaunchMode))
	}
	if res, refused := m.refuseLaunchEdits(cmd); refused {
		return res
	}

	// Reserve the id before driver.Start so a duplicate StartServer re-issued after
	// a stream reconnect cannot pass the running check and launch a second instance
	// while the original is still mid-driver.Start (issue #780). The reservation is
	// released on every exit path below — including a failed start — so a retry can
	// proceed. It is not released on success: the registered instance then holds the
	// id (a duplicate sees the running instance), so releasing the reservation only
	// after registration keeps the id continuously claimed across the handoff.
	if ok, code, msg := m.reserve(cmd.ServerID, legStarting); !ok {
		return fail(cmd.CommandID, code, msg)
	}

	// The edits are this launch's alone: the recorded spec a restart relaunches
	// with does not carry them, or a later restart would write them again over
	// what the game has changed since.
	edits := cmd.LaunchEdits
	cmd.LaunchEdits = nil
	return m.launchReserved(ctx, cmd, driver, launchMode, edits)
}

// refuseLaunchEdits answers the refusal of a start or restart carrying an edit
// that could never be written (issue #3271): content over the file cap, or a path
// outside the working set. It is checked before the id is reserved and before a
// restart stops anything, so such a command changes nothing. The edits are
// written in launchReserved.
func (m *Manager) refuseLaunchEdits(cmd session.Command) (session.CommandResult, bool) {
	root := filepath.Join(m.scratchDir, cmd.ServerID)
	for _, e := range cmd.LaunchEdits {
		if len(e.Content) > MaxFileBytes {
			return failFileAccess(cmd.CommandID, session.FileAccessReasonPayloadTooLarge,
				fmt.Sprintf("instancemanager: edit of %q before the launch exceeds the %d-byte cap", e.Path, MaxFileBytes)), true
		}
		if _, err := safeJoin(root, e.Path); err != nil {
			return fail(cmd.CommandID, session.CommandErrorFileAccessDenied,
				fmt.Sprintf("instancemanager: edit before the launch: %v", err)), true
		}
	}
	return session.CommandResult{}, false
}

// launchReserved performs the start under an ALREADY-HELD reservation (taken by
// handleStart or carried across a restart's stop, issue #780): it refuses a launch
// whose working set this Worker does not hold, runs driver.Start, and registers the
// instance, releasing the reservation on every failure path and handing the id off
// to the registered instance under one mu critical section on success — so the id is
// never unclaimed.
//
// The working-set guard lives HERE rather than in handleStart (issue #2802) because
// this is the single place a launch happens: handleStart's start and handleRestart's
// RELAUNCH both pass through it. While it sat in handleStart only, a restart of a
// running server whose scratch had been destroyed out of band went straight to the
// MkdirAll this function used to open with and booted the live server into an empty
// directory — #2499's hole reached through a different verb. Replacing that MkdirAll
// with the refusal also removes the "silently manufacture an empty dir" hazard
// structurally: nothing here creates a working dir any more, so past the guard the
// directory is known to be one the Worker really holds.
func (m *Manager) launchReserved(ctx context.Context, cmd session.Command, driver execution.ExecutionDriver, launchMode execution.LaunchMode, edits []session.FileEdit) session.CommandResult {
	// Refuse a launch whose working set is not on disk (issue #2499, extended to the
	// restart's relaunch and to an emptied-in-place scratch by issue #2802). The API
	// issues a HydrateTrigger before every StartServer that needs one
	// (control_plane.proto, StartServer), so by the time a launch happens the working
	// set is always held: a 200 hydrate swaps the unpacked tree in, and even a 204
	// ("nothing published yet") stamps the generation marker (writeGenerationGuarded).
	// A missing one therefore means the API skipped the hydrate — its held-working-set
	// inventory says this Worker holds a generation at least as fresh as the store
	// (skip_hydrate = held >= store, lifecycle.py) — over a working set this Worker
	// does not actually hold. Every input to that belief is honest about the moment it
	// was taken (the register-time scan, issue #2477's hydrate-side recording, issue
	// #2481's publish-side declaration) and none of them re-checks at launch, so an
	// out-of-band destruction of a live Worker's scratch has no floor between two
	// registrations. Without this check the start boots into a directory holding
	// nothing: the world is replaced by nothing, and the next snapshot publishes that
	// — the #696 class, and the one residual of the inventory design that fails toward
	// a SKIPPED hydrate instead of an extra one.
	//
	// The PREDICATE is the GENERATION MARKER, not a directory stat (issue #2802): the
	// marker is precisely the claim the skipped hydrate relied on. The register-time
	// advertisement reads it (scratchscan.go, recordedGeneration), a 200 hydrate embeds it
	// in the tree before the swap-in rename (issue #917), a 204 stamps it as its only
	// write, and the Worker declares a held generation to the API only when the stamp
	// landed (issue #2500). One stat covers both destructions: the dir gone (ENOENT on
	// the path) and the dir emptied in place (the marker gone with the contents), which
	// a bare directory stat passed. The name is matched EXACTLY — a ".mcsd_generation-*"
	// temp sibling from a crashed stamp is not a marker to any consumer, so it does not
	// count here either. Nor does anything that is not a regular file (issue #3336): the
	// server's own code can plant a link, a FIFO or a directory at the name, the
	// advertisement reads such a thing as generation 0 (readGenerationMarker), so it is
	// not the claim a skipped hydrate relied on, and it is judged without following it
	// (generationMarkerPresent). A marker-ONLY dir PASSES: that is the 204 nothing-published
	// contract, where booting a fresh world is intended — which is why a content
	// predicate ("level.dat present") would be wrong. Residual: a destruction that
	// spares the marker but eats the content still boots.
	//
	// REFUSE rather than hydrate here (the owner's call on issue #2499). Hydrating
	// anyway would be self-healing and invisible, which is its weakness: it masks a
	// host whose disk is being destroyed underneath a running Worker and the operator
	// learns nothing. The refusal is the loud version of the same recovery — the API
	// answers a start by re-launching WITH a full hydrate (_launch, lifecycle.py), and
	// a restart's refused relaunch by leaving the server down for the reconciler's
	// redispatch_start, which meets this same guard and takes that replay. So the
	// recovery is stop (the restart's own) -> hydrate -> start, assembled from shipped
	// parts. The WARN below plus the API's own WARN are what tell the operator it
	// happened.
	//
	// The check is race-free: the reservation is already held, so it holds off the
	// hydrate or start that could create the working set concurrently. It sits after
	// reserve() so the unsettled states keep their own codes — a running instance still
	// answers INVALID_STATE and an orphan/in-flight command still answers BUSY, which
	// the API converges and retries on respectively.
	//
	// SERVER_NOT_FOUND, with the same "working dir absent" phrase handleSnapshot's
	// sibling refusal uses (issue #1713): no working set is held for this id and no
	// retry can succeed without a hydrate. The phrase is load-bearing — the API keys
	// on it together with the code (_WORKING_SET_ABSENT_MARKER in
	// api/src/mc_server_dashboard_api/servers/application/lifecycle.py) to tell this
	// refusal from a plain SERVER_NOT_FOUND. It is kept verbatim for the emptied case
	// too: the prose is a shade imprecise there, but the discriminator is exact, and
	// rewording it would mean touching every pinned site on both sides at once — which
	// is now enforced rather than remembered: the message below is declared as
	// "working_set_absent.launch" in proto/contract/command_error_contract.json,
	// TestCommandErrorContract asserts this emission against that declaration, and the
	// API's phrase is pinned to the same entry (issue #2843).
	workingDir := filepath.Join(m.scratchDir, cmd.ServerID)
	if err := generationMarkerPresent(workingDir); err != nil {
		m.releaseFailedLaunch(ctx, cmd.ServerID)
		m.logger.Warn("launch refused: working dir absent",
			"server_id", cmd.ServerID, "working_dir", workingDir, "reason", "working_set_absent", "marker", err)
		return fail(cmd.CommandID, session.CommandErrorServerNotFound,
			fmt.Sprintf("instancemanager: start refused: working dir absent (%s): the hydrate was "+
				"skipped for a working set this Worker does not hold", workingDir))
	}

	// Refuse a launch of a torn working set (issue #3204), before anything below
	// writes into it: the game would rewrite the regions it cannot read, and the set
	// may hold the only copy of the world. A set already known to be torn is refused
	// at once. Otherwise what the driver left running for the server is ended first,
	// as the driver's own create gate would end it, so the check reads a set at rest
	// and a tear it finds is a fact about the world, recorded in a verdict. A
	// leftover that cannot be ended refuses the launch UNAVAILABLE, as it refuses a
	// hydrate (issue #3678), and nothing is judged. A check that fails proceeds, as
	// the hydrate's does. This runs on every launch, a restart's relaunch included,
	// and costs one read of the region headers (CONTROL_PLANE.md Section 4.1).
	if res, refused := m.refuseKnownTorn(cmd, workingDir, "start"); refused {
		m.releaseFailedLaunch(ctx, cmd.ServerID)
		return res
	}
	if err := m.endLeftovers(ctx, cmd.ServerID, workingDir); err != nil {
		m.releaseFailedLaunch(ctx, cmd.ServerID)
		return fail(cmd.CommandID, session.CommandErrorUnavailable, fmt.Sprintf(untrackedRefusalMsg, "start", err))
	}
	if res, refused := m.refuseFoundTorn(ctx, cmd, workingDir, "start"); refused {
		m.releaseFailedLaunch(ctx, cmd.ServerID)
		return res
	}

	// Apply the server.properties seed at every launch (issues #2826, #4769):
	// the start's, or on a restart's relaunch the restart's own when it carries
	// one (handleRestart). The API renders one for each start and each restart
	// from the server's assigned game port and a fresh RCON password, and the
	// driver is given its two ports, so the launch container publishes them
	// whatever the file names when it is created. The file is the server's own
	// code's to rewrite, so the launch never trusts its port or RCON lines. It
	// is written past the guard above, so only into a working set the Worker
	// holds, and past endLeftovers, so no process of the server runs and no RCON
	// connection spans the new password. An empty seed, a server with no
	// assigned port, writes nothing, and the driver reads the ports from the
	// file.
	var gamePort, rconPort int
	if len(cmd.PropertiesSeed) > 0 {
		var res session.CommandResult
		if gamePort, rconPort, res = m.applyPropertiesSeed(ctx, cmd, workingDir); !res.Success {
			m.releaseFailedLaunch(ctx, cmd.ServerID)
			return res
		}
	}

	// Write the launch's edits (issue #3271): the player-group files the API
	// regenerated for a change made while the server ran. The reservation rules
	// out a running instance of the server, which could write the files from its
	// own memory, and the guard above has found the working set held, so they
	// land in the set the process is about to load. Each is written as an
	// EditFile is. One that fails fails the launch: starting would load the files
	// the edit was to replace.
	for _, e := range edits {
		if res := m.writeFile(ctx, cmd.CommandID, cmd.ServerID, e.Path, e.Content); !res.Success {
			m.releaseFailedLaunch(ctx, cmd.ServerID)
			res.ErrorMessage = fmt.Sprintf("instancemanager: start refused: writing %q before the launch: %s",
				e.Path, res.ErrorMessage)
			return res
		}
	}

	inst, err := driver.Start(ctx, execution.InstanceSpec{
		ServerID:         cmd.ServerID,
		WorkingDir:       workingDir,
		MinecraftVersion: cmd.MinecraftVersion,
		JarRelpath:       cmd.JarRelpath,
		LaunchMode:       launchMode,
		GamePort:         gamePort,
		RCONPort:         rconPort,
		// The wire carries the memory LIMIT in bytes (#706); the spec carries it in
		// MiB. 0 stays 0 (unset -> default heap). Truncating to MiB is exact for any
		// real limit (the API only ever sends whole-MiB values).
		MemoryLimitMB: uint32(cmd.MemoryLimitBytes / (1024 * 1024)),
		// The CPU allocation (millicores, #723) is carried as-is onto the spec; no
		// derivation. 0 stays 0 (unset -> default weight).
		CPUMillis: cmd.CPUMillis,
		// What the driver holds while it re-owns the working set (workingSetLocks).
		WorkingSetLock: m.workingSetLock(cmd.ServerID),
		// What a graceful stop watches to tell a shutdown save still writing from a
		// hung server (issue #3436).
		WorldProgress: m.worldProgress(workingDir),
	})
	if err != nil {
		m.releaseFailedLaunch(ctx, cmd.ServerID)
		return fail(cmd.CommandID, startErrorCode(err),
			fmt.Sprintf("instancemanager: start: %v", err))
	}

	// Register the instance, then drop the reservation under the same mu: the
	// tracked instance now holds the id, so there is no window where neither the
	// reservation nor the instance claims it (a concurrent duplicate always sees
	// one or the other, issue #780). Its pump's forwarding starts in the same
	// section, before a stop can take the instance and supersede it (issue #3597).
	m.mu.Lock()
	m.instances[cmd.ServerID] = inst
	m.startCmds[cmd.ServerID] = cmd
	delete(m.reserved, cmd.ServerID)
	m.statusMu.Lock()
	m.forwarding[inst] = struct{}{}
	m.statusMu.Unlock()
	m.mu.Unlock()
	m.startPumps(cmd.ServerID, inst)

	return session.CommandResult{CommandID: cmd.CommandID, Success: true}
}

// serverPropertiesFile is the server's own config file in the root of its
// working set (serverproperties.FileName, an adapter this layer does not import).
const serverPropertiesFile = "server.properties"

// seededKeys are the server.properties keys a launch takes from its seed (issue
// #4769): the port the platform assigned the server and the RCON triple
// the Worker reaches it with. The seed's other line, sync-chunk-writes, is a
// default for a new file and is never applied to an existing one.
var seededKeys = []string{"server-port", "enable-rcon", "rcon.port", "rcon.password"}

// applyPropertiesSeed writes the launch's seed into the working set's
// server.properties and returns the game and RCON ports the seed names. With
// nothing at the name the seed is written whole, as a newly created server's
// file. Over a regular file the seed's seededKeys lines replace the file's, and
// every other line is kept (javaproperties.ReplaceKeys). Anything else at the
// name -- a link, a FIFO, a directory or a file over the cap, which the server's
// own code can plant -- refuses the launch SERVER_PROPERTIES_UNREADABLE and is
// left as it is. The file is written as an EditFile is, and a write that fails
// fails the launch. A seed that names no usable port fails it before anything
// is read. The seed holds the RCON password, so no result or log line carries
// it.
func (m *Manager) applyPropertiesSeed(ctx context.Context, cmd session.Command, workingDir string) (gamePort, rconPort int, res session.CommandResult) {
	seed := javaproperties.Parse(cmd.PropertiesSeed)
	gamePort, gameOK := seedPort(seed["server-port"])
	rconPort, rconOK := seedPort(seed["rcon.port"])
	if !gameOK || !rconOK {
		// A malformed command, like an unknown launch mode: the API renders both.
		return 0, 0, fail(cmd.CommandID, session.CommandErrorInternal,
			"instancemanager: start refused: the server.properties seed names no usable server-port and rcon.port")
	}

	dirFd, err := nofollow.OpenDir(workingDir)
	if err != nil {
		return 0, 0, fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: start refused: opening the working dir to apply the %s seed: %v", serverPropertiesFile, err))
	}
	current, err := nofollow.ReadFileAt(dirFd, serverPropertiesFile, MaxFileBytes)
	_ = unix.Close(dirFd)
	if errors.Is(err, unix.ENXIO) {
		// A socket cannot even be opened; it is refused like any other special file.
		err = nofollow.ErrNotRegular
	}
	absent := errors.Is(err, unix.ENOENT)
	content := cmd.PropertiesSeed
	switch {
	case absent:
	case errors.Is(err, nofollow.ErrSymlink), errors.Is(err, nofollow.ErrNotRegular), errors.Is(err, nofollow.ErrTooLarge):
		return 0, 0, fail(cmd.CommandID, session.CommandErrorServerPropertiesUnreadable,
			fmt.Sprintf("instancemanager: start refused: %s %v", filepath.Join(workingDir, serverPropertiesFile), err))
	case err != nil:
		return 0, 0, fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: start refused: reading %s to apply its seed: %v", filepath.Join(workingDir, serverPropertiesFile), err))
	default:
		content = javaproperties.ReplaceKeys(current, cmd.PropertiesSeed, seededKeys)
	}

	if res := m.writeFile(ctx, cmd.CommandID, cmd.ServerID, serverPropertiesFile, content); !res.Success {
		res.ErrorMessage = fmt.Sprintf("instancemanager: start refused: writing the %s seed before the launch: %s",
			serverPropertiesFile, res.ErrorMessage)
		return 0, 0, res
	}
	if absent {
		m.logger.Warn("launch seeded server.properties: the working set had none", "server_id", cmd.ServerID)
	}
	return gamePort, rconPort, session.CommandResult{CommandID: cmd.CommandID, Success: true}
}

// seedPort reads a port of the launch's seed: a decimal integer in 1-65535.
func seedPort(value string) (int, bool) {
	p, err := strconv.Atoi(value)
	return p, err == nil && p >= 1 && p <= 65535
}

// startPumps launches the per-instance fan-in goroutines for an instance:
// status events, captured logs (if the instance is a LogSource), and periodic
// metrics (always; up-only when the instance is not a StatsSource). The status
// pump owns a done channel it closes when the instance reaches a terminal state;
// the log and metrics pumps watch it so all three tear down cleanly on
// stop/crash/eviction without leaking goroutines (FR-MON-2, FR-MON-3).
//
// A terminal state is the only thing that used to end them, and a server the
// Worker is shut down underneath never reaches one — so they are manager-owned
// goroutines Close joins (issue #2777). A start that lands on an already-closed
// manager therefore starts NONE of them: the instance is registered (the map is
// what guards the id) but its events go nowhere, which is what they did anyway
// with no session left to forward them to. The status pump is started first and
// gates the other two, so the pumps that watch its done channel can never be
// started without the pump that closes it.
func (m *Manager) startPumps(serverID string, inst execution.Instance) {
	done := make(chan struct{})
	if !m.goBackground(func() { m.pump(serverID, inst, done) }) {
		m.endForwarding(inst)
		return
	}
	if src, ok := inst.(execution.LogSource); ok {
		m.goBackground(func() { m.logPump(serverID, src) })
	}
	m.goBackground(func() { m.metricsPump(serverID, inst, done) })
}

func (m *Manager) handleStop(ctx context.Context, cmd session.Command, graceful bool) session.CommandResult {
	inst, driver, mcVersion, outcome := m.takeStoppableReserve(cmd.ServerID)
	switch outcome {
	case takeNotFound:
		// No instance or orphan is tracked, but a start the daemon did not answer
		// may have left a container running against the working set (issue #3672).
		// The API releases the server on this answer, and a start may then place it
		// on another Worker, so it is given only once no container of the server
		// may run here (issue #3923). What the driver left behind is ended first,
		// as a stop's final snapshot does (issue #4053): no start follows a stop,
		// so nothing else would end it.
		defer m.release(cmd.ServerID)
		if err := m.endLeftovers(ctx, cmd.ServerID, filepath.Join(m.scratchDir, cmd.ServerID)); err != nil {
			return fail(cmd.CommandID, session.CommandErrorUnavailable, fmt.Sprintf(untrackedRefusalMsg, "stop", err))
		}
		return fail(cmd.CommandID, session.CommandErrorServerNotFound,
			"instancemanager: server not running")
	case takeInFlight:
		// A lifecycle command is already reserved in flight for this id (issue #780):
		// most importantly, a DETACHED stop from a dropped stream's lane is still
		// confirming termination — takeStoppableReserve evicted the instance and holds
		// the reservation across inst.Stop (up to the stop cap). A re-sent StopServer
		// on the reconnected stream must NOT get SERVER_NOT_FOUND here: that makes the
		// API converge observed=stopped and unassign while the old process is still
		// alive and writing, after which a re-placed start's HydrateTrigger would clobber
		// the live working set. Returning BUSY (issue #824) makes the API's redispatch_stop
		// keep the assignment and retry on a later tick (lifecycle.py), converging safely
		// once the detached stop finishes (the id then becomes genuinely SERVER_NOT_FOUND).
		return fail(cmd.CommandID, session.CommandErrorBusy,
			"instancemanager: a lifecycle command is already in flight for this server")
	}
	// A shutdown waits for this stop, its release included (issue #3168).
	done := m.joinStop()
	defer done()
	// The id is now reserved across the eviction -> stop-confirmed window so the
	// detached stop is the sole writer; released on every return below (issue #780).
	defer m.release(cmd.ServerID)
	if err := m.attemptStop(ctx, cmd.ServerID, inst, graceful, driver, mcVersion); err != nil {
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: stop: %v", err))
	}
	// Do NOT GC the scratch here, even though a confirmed StopServer is an
	// AUTHORITATIVE stop (issue #841). The API sends the FINAL snapshot for this id
	// only AFTER this stop's CommandResult (StopServer.__call__, lifecycle.py,
	// FR-DATA-7): a stop-time GC would leave that SnapshotTrigger to pack an empty
	// dir, silently losing the world progressed since the last periodic snapshot.
	// The #762 reclamation moves to AFTER the post-stop final snapshot publishes
	// (handleSnapshot's stopped-id branch) — see removeScratch.
	return session.CommandResult{CommandID: cmd.CommandID, Success: true}
}

// removeScratchTree is the os.RemoveAll removeScratch takes the scratch dir out with,
// indirected through a package var (mirroring removeDisplacedTree) so a test can observe
// the exact instant the id stops being advertised — the point after which no per-id pass
// is ever offered it again, and therefore the point the hydrate-leftover sweep has to
// precede (issue #3167). The deleted-server reclaim needs no such seam: its own removal
// logs on success, so the test there parks on that record. Production always uses
// os.RemoveAll.
var removeScratchTree = os.RemoveAll

// removeScratch sweeps any .hydrate-<id>-* temp/trash siblings a crash mid-hydrate left
// behind for this id (datatransfer.unpackAndSwap, issue #772, swept via
// sweepHydrateLeftovers) and then deletes the server's local working-set scratch dir.
// That order is load-bearing rather than incidental — see the body (issue #3167).
// It is best-effort: a removal failure is logged, never surfaced — the working
// set has already been captured (the snapshot that triggers it succeeded), and
// leftover scratch is a hygiene problem, not a failure. A missing dir is a no-op
// (os.RemoveAll returns nil).
//
// Reclamation contract (issue #841, preserving #762's anti-accumulation goal):
//   - GC runs ONLY after a successful STOPPED-id SnapshotTrigger — the post-stop
//     final snapshot (or a snapshot of an at-rest set). At that point the working
//     set is captured authoritatively and the API has typically unassigned this
//     Worker, so the local copy is redundant and safe to reclaim. The scratch dir
//     and this id's hydrate leftovers (#842) are reclaimed together at that moment.
//   - It does NOT run on the stop itself (the final snapshot has not happened yet),
//     on a FAILED snapshot (nothing was captured — losing it would be the #841 bug),
//     or on a RUNNING-id snapshot (the live server still owns its working set).
//   - If the final snapshot NEVER arrives (API crash between stop and snapshot, or
//     the Worker/stream dropping before it lands), the scratch persists. It is then
//     reclaimed by the next authoritative event for that id: a later start hydrates
//     a fresh working set over it, or — on a same-Worker restart — ScanHeldServers
//     reports it as held and the API's generation-gated hydrate (#763/#767) either
//     reuses it (still current) or re-hydrates (stale). This bounds accumulation to
//     at most one at-rest working set per stopped server, never an unbounded leak.
//   - A server DELETED while its scratch was live is reclaimed at the next
//     registration via ReclaimDeletedScratches (issue #924). The API computes the
//     unknown subset of the held and unheld ids the Worker lists (issue #3794)
//     and returns it in RegisterAck; the Worker removes the scratch dir and
//     hydrate leftovers but NOT .displaced-<id> trees (issue #911).
func (m *Manager) removeScratch(serverID string) {
	// The leftovers go FIRST, and the order is load-bearing (issue #3167, the same
	// hazard issue #2934 closed on the deleted-server reclaim). <scratch>/<id> is what
	// keeps the id advertised — both held-set scans skip .hydrate-<id>-*
	// (isReservedScratchName) — so the instant it is removed the id leaves held_servers
	// and no PER-ID pass is ever offered it again: a deleted or re-placed-elsewhere
	// server gets no further stopped-id snapshot, the API stops deriving the id into
	// unknown_held_server_ids, and datatransfer's own sweep runs only if the server comes
	// back to this Worker. Sweeping after the removal therefore left every interruption
	// in that window a world-sized tree only a Worker BOOT reclaims
	// (ReclaimHydrateLeftovers) — the backstop, not the plan, on a Worker that runs for
	// months. This way round, an interruption anywhere in here leaves the scratch dir
	// standing, and with it the advertisement that re-offers the id.
	//
	// This path is MORE exposed than that reclaim, not less: it runs on a session command
	// lane, which shutdown abandons without waiting at all (Runner.serve joins no lane),
	// so an ordinary SIGTERM reaches the window a crash reaches there.
	m.sweepHydrateLeftovers(serverID)
	dir := filepath.Join(m.scratchDir, serverID)
	if err := removeScratchTree(dir); err != nil {
		m.logger.Warn("failed to remove scratch dir after final snapshot",
			"server_id", serverID, "dir", dir, "error", err)
	}
	// The successful stopped-id snapshot proves the store supersedes this server's
	// world, so a displaced tree a prior hydrate kept aside for recovery (issue #906)
	// is now redundant and reclaimed alongside the scratch. No identity re-check is
	// passed: this path holds the per-id reservation, so no hydrate can park a fresh
	// recovery copy in the slot mid-sweep (issue #3118).
	//
	// It does NOT follow that this path removes whatever it finds. The id's slot claim is
	// taken here exactly as it is on the running-id path (detachDisplacedTree), and a claim
	// another sweep already holds is this path's one DELIBERATE decline: the reservation
	// rejects hydrates and starts, not a running-id sweep from an older, already-dropped
	// stream, which takes no reservation of its own and whose lanes are a different
	// stream's — so such a sweep can be holding the claim when this one arrives.
	//
	// It is not the only way the tree is left behind. Every step is best-effort, so a slot
	// Lstat cannot read, a .sweeping- name MkdirTemp cannot create and a failed rename out
	// of the slot leave it exactly where a held claim does (an ABSENT slot is not this case:
	// there is simply no tree to sweep). What is specific to this path is where all of them
	// land — the removal above has just retired the advertisement that keeps the id eligible
	// for any later per-id pass, so a tree left in the slot waits for a re-placement onto
	// this Worker or for an operator (STORAGE.md Section 4.6); no next tick reclaims it.
	// Only past the rename does a failure leave the tree under .sweeping- instead, which the
	// next boot's ReclaimInterruptedDisplacedSweeps takes.
	m.sweepDisplaced(serverID, nil)
}

// sweepDisplaced removes the .displaced-<id> tree a prior hydrate moved aside for
// recovery (issue #906). It runs on the next SUCCESSFUL snapshot for the id — the
// moment the store provably supersedes the displaced world — mirroring the #845
// GC-on-success reclamation. The name matches datatransfer.displacedDir exactly
// (".displaced-<id>"), so only this id's displaced tree is touched. Best-effort: a
// failure is ignored (the leftover is wasted disk, never a correctness problem). A
// missing tree is a no-op.
//
// RENAME, THEN REMOVE (issue #2799). The tree is first renamed out of the slot to a
// unique .sweeping-<id>-* sibling, and only that name is traversed. The slot is what a
// hydrate's oldest-wins check (datatransfer.displacedSlotHoldsWorkingSet) reads, by
// name, and removing the tree in place is a traversal that takes seconds for a
// world-sized tree: a check landing inside it read the half-deleted tree as an occupied
// slot, retained it — while the traversal went on deleting it — and dropped the live set
// the hydrate displaced. The rename empties the slot atomically before any traversal
// starts, so a hydrate finds either the whole tree or nothing; the scratch root is
// fsynced before the traversal, so not even a power loss can put a half-deleted tree
// back in the slot. A failed rename therefore returns WITHOUT removing anything: falling
// back to an in-place removal would reopen that window, and declining costs only a leak,
// retried by the next successful snapshot. A traversal that does not finish (a crash,
// or a removal error) leaves the tree under its .sweeping- name, which
// ReclaimInterruptedDisplacedSweeps removes at the next Worker boot.
//
// The function itself removes nothing unconditionally; the CALLERS establish that the
// success really does supersede the tree being removed, and they do it differently. The
// stopped-id caller (removeScratch) holds a per-id reservation, so no hydrate can be
// racing it and it passes a nil stillPinned. The running-id caller takes no reservation
// (#829 item 4), so it gates this call on the working-dir identity pin instead (issue
// #2291, reusing the #2284 pin) and hands that pin's check in as stillPinned: an old
// dropped stream's snapshot can still succeed after a NEW stream re-placed the server
// here and hydrated it, and the .displaced-<id> it would sweep is then that hydrate's
// recovery copy — a tree this snapshot never published, holding the published state
// plus whatever the world progressed since its PACK — rather than a world the success
// supersedes. That is the window issue #917 item 3 named and left open.
//
// RE-CHECK AFTER THE RENAME (issue #3118), because the caller's gate alone cannot cover
// what the rename takes. The pin keeps passing right up to the moment the racing hydrate
// renames the working dir aside, and the rename below takes whatever sits in the slot at
// THAT instant, not what the Lstat above saw: a hydrate can clear world-less junk from
// the slot and park its live set there in between, so the sweep's residual was never a
// leak-only direction — it could take the fresh recovery copy. The identity is therefore
// checked again once the tree is out of the slot and before anything is unlinked. A
// removal then happens only while the working dir is still the tree this snapshot
// packed; a tree that holds a working set and was taken from a slot whose working dir was
// replaced meanwhile goes back where it came from, and only when the slot is empty —
// putBackSweptTree has the full rule and what it costs. Every uncertainty resolves to "not current"
// (workingDirRef.current), so an unreadable identity puts the tree back too: the leak
// direction, at worst one more tree until the next successful snapshot.
//
// What a decline costs is that LEAK — one world-sized tree until the next successful
// snapshot for the id reclaims it, which is the #906 contract itself. The one loss left
// is crash-conditional: a power loss after the rename out of the slot and before the
// put-back is durable rolls the tree back to its .sweeping- name, which the next boot
// reclaims. That window is strictly narrower than the unconditional removal it replaced,
// and the boot reclaim is deliberately not taught to put trees back — a .sweeping- tree
// is garbage in every other case.
func (m *Manager) sweepDisplaced(serverID string, stillPinned func() (bool, string)) {
	trash, remove := m.detachDisplacedTree(serverID, stillPinned)
	if !remove {
		return
	}
	// Make the rename durable before the traversal unlinks anything, so a power loss
	// cannot roll it back over a half-deleted tree and put that tree back in the slot.
	// Both still happen after the rename and before the first unlink (#2799); they run
	// OUTSIDE the slot claim because they no longer touch the slot, and a world-sized
	// traversal is not something another sweep for this id should have to wait behind.
	if err := syncSweepScratchRoot(m.scratchDir); err != nil {
		return
	}
	_ = removeDisplacedTree(trash)
}

// detachDisplacedTree performs the slot-visible half of a sweep under this id's slot
// claim (sweepingSlot): find the tree, rename it out of the slot, re-check the caller's
// identity pin and either hand the tree over for removal or put it back. It reports the
// name the tree now sits under and whether removing it is justified.
//
// Everything that reads or writes .displaced-<id> is inside the claim, and nothing else
// is. A sweep that cannot take the claim returns having touched nothing: the tree it
// would have swept stays in the slot, and the next successful snapshot for the id sweeps
// it instead. That decline is what keeps two sweeps from deciding about one slot at once,
// which is the precondition for a put-back of one tree costing the other (issue #3118).
func (m *Manager) detachDisplacedTree(serverID string, stillPinned func() (bool, string)) (string, bool) {
	if !m.claimDisplacedSlot(serverID) {
		return "", false
	}
	defer m.releaseDisplacedSlot(serverID)
	displaced := filepath.Join(m.scratchDir, displacedPrefix+serverID)
	if _, err := os.Lstat(displaced); err != nil {
		return "", false
	}
	trash, err := os.MkdirTemp(m.scratchDir, sweepingPrefix+serverID+"-*")
	if err != nil {
		return "", false
	}
	// MkdirTemp creates the dir; remove it so Rename can use the name.
	_ = os.Remove(trash)
	if err := renameSweptTree(displaced, trash); err != nil {
		return "", false
	}
	pinned, why := true, ""
	if stillPinned != nil {
		pinned, why = stillPinned()
	}
	if !pinned {
		m.putBackSweptTree(serverID, displaced, trash, why)
		return "", false
	}
	return trash, true
}

// claimDisplacedSlot takes this id's displaced-slot claim for the window above, reporting
// whether it was free. Mirrors reserve/release, and like them it must be paired with
// releaseDisplacedSlot on every exit path. It never waits: see the sweepingSlot field.
func (m *Manager) claimDisplacedSlot(serverID string) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.sweepingSlot[serverID] {
		return false
	}
	m.sweepingSlot[serverID] = true
	return true
}

// releaseDisplacedSlot drops the claim so the next sweep for the id can take it.
func (m *Manager) releaseDisplacedSlot(serverID string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.sweepingSlot, serverID)
}

// putBackSweptTree renames a tree the sweep had taken out of the .displaced-<id> slot
// back into it, for the re-check above (issue #3118). It runs before any unlink, so the
// tree is still whole.
//
// THE TREE must hold a working set, by sweptTreeHoldsWorkingSet — the rule the HYDRATE
// applies to this same slot, type-aware and error-returning, pinned to the adapter's copy
// by a twin test rather than shared through an import the layering does not allow. It is
// deliberately not hasWorkingSet: that one reads through a symlink and folds every read
// failure into "no working set", and both answers are "delete this at the next boot" here
// (PR #3121 review, round 2). Running-id sweeps take NO cross-stream
// reservation, so TWO sweeps for one id can be in this window at once — only a running-id
// one ever reaches this put-back, but the sweep it would block may be the stopped-id one,
// whose reservation does not exclude a sweep that takes none — and world-less junk put back
// by one of them occupies the slot against the other, which may be holding the hydrate's
// live set. That set would then go under .sweeping- for the next boot to delete, which is
// the loss this function exists to prevent (PR #3121 review, round 1). Junk is left under
// .sweeping- instead: it is the garbage the boot reclaim expects, and what this sweep was
// going to do with it anyway.
//
// THE SLOT must be empty, and empty is the whole rule, not a proxy for "holds nothing
// worth keeping": os.Rename REFUSES any existing directory as its target (an EEXIST it
// raises itself, before the syscall — unlike rename(2), which would replace an empty
// one), so a slot holding marker-only junk blocks the put-back whatever this function
// decides about it. Emptying it first is not an option: the sweep holds no reservation,
// so RemoveAll on the slot is exactly the in-place removal issue #2799 forbids — a
// hydrate can clear that junk and park its live set between the read and the removal, and
// the removal would then delete a live world. Only the hydrate, under its per-id
// reservation, can clear the slot. The Lstat is therefore an early-out and a log
// distinction; what makes the put-back safe is the rename refusing to clobber whatever a
// concurrent hydrate parked since.
//
// ON READ UNCERTAINTY the tree is KEPT, not dropped: an unclassifiable tree falls through
// to the put-back. The asymmetry is the point — putting back a tree that turns out to be
// junk costs at worst an occupied slot, while leaving one that turns out to be real costs
// the only copy of the unpublished delta at the next boot. It is the direction the
// hydrate takes on the same read (an unreadable slot fails the hydrate rather than being
// reclassified into a discard).
//
// That retention is only safe because THIS id's slot claim (sweepingSlot) makes this
// function the only sweep deciding about the slot: the tree put back here can no longer
// occupy the slot against a concurrent sweep holding a proven recovery tree. The
// invariant the pair upholds: a tree that holds a working set is never deleted because
// some OTHER tree's classification was junk or uncertain.
//
// A tree that cannot go back stays under its .sweeping- name for
// ReclaimInterruptedDisplacedSweeps, and that is logged: it decides what the next boot
// deletes, and a .sweeping- tree is garbage everywhere else. Junk left behind is not
// logged — it IS ordinary garbage, indistinguishable from an interrupted sweep's.
//
// The put-back can also lose a race to a LATER hydrate's own park into the same empty
// slot: that park then fails with ENOTEMPTY and fails the hydrate, which deletes nothing
// before its park (datatransfer.unpackAndSwap) and is simply retried.
func (m *Manager) putBackSweptTree(serverID, displaced, trash, why string) {
	if holds, err := sweptTreeHoldsWorkingSet(trash); err == nil && !holds {
		// PROVABLY world-less junk is not worth putting back, and putting it back is
		// actively harmful: it occupies the slot against a CONCURRENT sweep that is
		// holding the real thing. Left under .sweeping-, where it is the garbage the boot
		// reclaim expects — which is also what this sweep would have done with it.
		// A tree that could not be classified falls through and is kept.
		return
	}
	back := false
	if _, err := os.Lstat(displaced); os.IsNotExist(err) {
		back = os.Rename(trash, displaced) == nil
	}
	if !back {
		m.logger.Info("left a swept displaced tree for the next boot to reclaim: the working dir was replaced while this snapshot swept it, and it could not go back into the slot",
			"server_id", serverID, "swept_to", trash, "reason", why)
		return
	}
	// The put-back needs the durability its rename out of the slot was about to get: a
	// power loss that rolled it back would strand the tree under a name the next boot
	// reclaims. Best-effort, like every other step of the sweep.
	_ = syncSweepScratchRoot(m.scratchDir)
	m.logger.Info("put back the displaced tree this snapshot was sweeping: the working dir was replaced mid-sweep, so the tree may be the replacing hydrate's recovery copy",
		"server_id", serverID, "retained", displaced, "reason", why)
}

// renameSweptTree is the os.Rename sweepDisplaced empties the slot with, indirected
// through a package var (mirroring removeDisplacedTree) so a test can land a racing
// hydrate's park in the one gap that decides what this rename takes — between the Lstat
// that found the slot occupied and the rename itself — rather than race for it. Only the
// rename OUT of the slot goes through it; putBackSweptTree renames back with os.Rename
// directly, so a test's seam cannot also intercept the recovery. Production always uses
// os.Rename.
var renameSweptTree = os.Rename

// syncSweepScratchRoot is the fsyncDir sweepDisplaced makes its rename durable with,
// indirected through a package var (mirroring removeDisplacedTree) so a test can pin
// that the sync lands between the rename and the removal, and that a failed sync stops
// the sweep before the traversal unlinks anything — an ordering no power loss can be
// staged to observe. Production always uses fsyncDir.
var syncSweepScratchRoot = fsyncDir

// removeDisplacedTree is the os.RemoveAll sweepDisplaced removes a swept tree with,
// indirected through a package var (mirroring statWorkingDirRef) so a test can land a
// racing hydrate INSIDE the removal — a traversal that takes seconds for a world-sized
// tree — rather than race for it, and can stop it short the way a crash does.
// Production always uses os.RemoveAll.
var removeDisplacedTree = os.RemoveAll

// sweepHydrateLeftovers removes the .hydrate-<id>-* temp/trash siblings a crashed
// hydrate for serverID left in the scratch root. The next start's leftover sweep
// (datatransfer.sweepHydrateLeftovers) clears them too, but only if the server is
// re-placed onto this Worker; a deleted/re-placed-elsewhere id would otherwise leak
// the world-sized orphan until the next Worker boot, where ReclaimHydrateLeftovers takes
// it (issue #3167) — months away on a Worker that does not restart, which is why this
// per-id sweep stays the one that runs at the time it matters, and why its CALLERS run it
// before the scratch removal that ends the id's advertisement.
//
// The prefix is built from the name the held-set scans skip on, and matches
// datatransfer.hydrateTmpPrefix
// exactly (".hydrate-<id>-"), so only this id's leftovers are touched — not another
// server's dir or a similarly named one. Best-effort: a removal failure is ignored
// (a leftover is wasted disk, never a correctness problem).
func (m *Manager) sweepHydrateLeftovers(serverID string) {
	entries, err := os.ReadDir(m.scratchDir)
	if err != nil {
		return
	}
	prefix := scratchformat.HydratePrefix + serverID + "-"
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), prefix) {
			_ = os.RemoveAll(filepath.Join(m.scratchDir, e.Name()))
		}
	}
}

// ReclaimDeletedScratches removes scratch dirs for server ids the API confirmed
// no longer exist (issue #924). It runs asynchronously on a goroutine so it does
// not block heartbeats or command dispatch. Per id it validates the id, claims a
// reservation (skipping running/orphaned/reserved ids), sweeps this id's hydrate
// leftovers, removes the scratch dir, then releases the reservation. That order
// is load-bearing rather than incidental — see the body. .displaced-<id> trees are
// intentionally NOT reclaimed (issue #911: retained for operator recovery).
//
// Reclamation contract update (issue #924, extending #841):
//   - The post-stop final snapshot path (removeScratch) remains the primary GC.
//   - This method covers the gap: a server deleted while its scratch was live
//     (the final snapshot never arrived). It is reclaimed when the API reports the
//     delete to the connected Worker (ReclaimDeletedServer, issue #3679), and at
//     the next registration as the backstop.
//   - Phase 2 (refresh held inventory per re-registration) is implemented:
//     HeldServers() (issue #1711) refreshes the advertised set each register.
//
// The goroutine is manager-owned, so it goes through goBackground and Close JOINS
// it (issue #2878). The join is what lets the PER-ID body stay uninterruptible: from
// reserve to release the id holds a reservation and, for part of that window, a
// half-removed working set, so a cancellation landing there would let the process
// exit inside exactly the window the join closes. Between ids nothing is held, so
// the loop TOP does read the shutdown (issue #2933) and what Close pays is the one
// id already in flight rather than every id still on the list.
//
// A reclaim requested AFTER Close is dropped whole, and silently: goBackground
// starts nothing on a closed manager, and ScratchReclaimer is void so there is
// nothing to report back to the session. Nothing is lost either — the API
// recomputes the unknown subset of the ids the Worker lists on every registration,
// and a scratch dir keeps its id listed (held_servers, or unheld_scratch_server_ids
// once it holds no working set, issue #3794), so an id dropped here is offered
// again at the next one.
func (m *Manager) ReclaimDeletedScratches(serverIDs []string) {
	m.goBackground(func() { m.reclaimDeletedScratches(serverIDs) })
}

// handleReclaimDeletedServer answers the API's report that the server was deleted
// (issue #3679). Before it, a Worker that stayed connected kept a deleted server's
// leftover container and scratch until it next registered.
//
// It acts only for an id this Worker has a scratch dir for, or one its driver
// records a leftover container for (issue #3794). The dir need not hold a working
// set: a server that never published anything hydrates to a dir holding only the
// generation marker, which the launch guard accepts, so a start the daemon did not
// answer can leave a container recorded for it, and a dir can be empty. A
// registration lists every such dir (HeldServers, or UnheldScratchServerIDs once it
// holds no working set), and the session offers a registration's reclaim only ids
// it listed. The record alone covers a container whose dir is gone. The API
// reports a delete to every connected Worker, and one with neither for the id
// answers without asking the backend anything.
//
// An admitted id is queued for the reclaim, which runs as background work Close joins,
// so the per-id body keeps the join it relies on (issue #2878), and the command
// answers at once. The reclaim is single-flight: one runs at a time, and a report
// that arrives while it runs only queues its id for the running reclaim's next
// pass. The spawn decision and the flag are taken in one critical section with the
// WaitGroup Add, as recordOrphan does, so a report either is queued for a reclaim
// Close will wait for or, on a closed manager, is refused. The answer therefore
// says only that the reclaim will run. An id the reclaim skips keeps its scratch
// dir, so the next registration offers it again; a recorded container with no dir
// is left to the next boot's sweep.
func (m *Manager) handleReclaimDeletedServer(cmd session.Command) session.CommandResult {
	// Lstat, as the listings' DirEntry.IsDir does: a symlink named like the id is
	// no scratch dir, and no registration would list it again.
	info, err := os.Lstat(filepath.Join(m.scratchDir, cmd.ServerID))
	if hasDir := err == nil && info.IsDir(); !hasDir && !m.recordsLeftovers(cmd.ServerID) {
		return session.CommandResult{CommandID: cmd.CommandID, Success: true}
	}
	m.mu.Lock()
	if m.closed {
		m.mu.Unlock()
		return fail(cmd.CommandID, session.CommandErrorInternal,
			"instancemanager: shutting down; the deleted server is left for the next registration or boot")
	}
	m.reportedDeletes = append(m.reportedDeletes, cmd.ServerID)
	if m.reclaimingReported {
		m.mu.Unlock()
		return session.CommandResult{CommandID: cmd.CommandID, Success: true}
	}
	m.reclaimingReported = true
	m.background.Add(1)
	m.mu.Unlock()
	go func() {
		defer m.background.Done()
		m.reclaimReportedDeletes()
	}()
	return session.CommandResult{CommandID: cmd.CommandID, Success: true}
}

// recordsLeftovers reports whether any LeftoverGuard driver records a leftover
// for serverID. It asks the backend nothing.
func (m *Manager) recordsLeftovers(serverID string) bool {
	for _, d := range m.drivers {
		if g, ok := d.(execution.LeftoverGuard); ok && g.HasLeftovers(serverID) {
			return true
		}
	}
	return false
}

// reclaimPassMsg is the DEBUG record each pass of reclaimReportedDeletes emits.
const reclaimPassMsg = "reclaiming the scratch of servers the API reported deleted"

// reclaimReportedDeletes is the single-flight reclaim handleReclaimDeletedServer
// starts. Each pass takes every id queued so far and reclaims them with the
// registration's body; it ends, clearing its flag, on a pass that finds nothing
// queued. After Close nothing more is queued, and each remaining pass returns at
// the body's shutdown check, so the loop ends and Close's join returns.
func (m *Manager) reclaimReportedDeletes() {
	for {
		m.mu.Lock()
		ids := m.reportedDeletes
		m.reportedDeletes = nil
		if len(ids) == 0 {
			m.reclaimingReported = false
			m.mu.Unlock()
			return
		}
		m.mu.Unlock()
		m.logger.Debug(reclaimPassMsg, "server_ids", ids)
		m.reclaimDeletedScratches(ids)
	}
}

// reclaimDeletedScratches is the synchronous body of ReclaimDeletedScratches.
// Tests call this directly to avoid timing dependencies on the goroutine.
func (m *Manager) reclaimDeletedScratches(serverIDs []string) {
	for _, id := range serverIDs {
		// The body's one cancellation point, deliberately HERE and nowhere else
		// (issue #2933). The loop top sits after the previous id's release and
		// before this id's reserve, so a return holds no reservation and leaves no
		// half-removed working set — safe by the same reasoning that makes Close's
		// join safe, and it bounds Close to the id already in flight instead of
		// every id still on the list. The ids left unreached are re-offered, not
		// lost: they still have their scratch dirs, so the next registration lists
		// them again (held_servers, or unheld_scratch_server_ids, issue #3794) and the
		// API re-derives the unknown subset from that listing. One a delete report
		// queued for a recorded container alone, with no dir, is left to the next
		// boot's sweep.
		if m.shutdown.Err() != nil {
			return
		}
		if err := validateServerID(id); err != nil {
			m.logger.Warn("refusing to reclaim scratch for unsafe server id",
				"server_id", id, "error", err)
			continue
		}
		ok, _, _ := m.reserve(id, legNone)
		if !ok {
			// The id is running, has a failed-stop orphan, or is reserved for
			// an in-flight command — skip it rather than interfere.
			continue
		}
		dir := filepath.Join(m.scratchDir, id)
		// A start the daemon did not answer may have left the deleted server's
		// container running, and nothing else would end it before the next boot's
		// sweep (issue #3672). It is ended here, with the working set still in place
		// for its graceful stop to watch, under the shutdown context, so a Close
		// abandons that stop rather than waits it out. While a container may still be
		// running, nothing is removed: the scratch would be pulled from under it. A
		// scratch dir that stays keeps the id listed, so the next registration offers
		// it again, and the boot's sweep is the backstop.
		if err := m.endLeftovers(m.shutdown, id, dir); err != nil {
			m.logger.Warn("not reclaiming deleted-server scratch: a container the Worker does not track may be running against it",
				"server_id", id, "dir", dir, "error", err)
			m.release(id)
			continue
		}
		// The leftovers go FIRST, and the order is load-bearing (issue #2934).
		// <scratch>/<id> is what keeps the id listed — in held_servers, or in
		// unheld_scratch_server_ids once it holds no working set (issue #3794); every
		// scan skips .hydrate-<id>-* (isReservedScratchName) — so the instant it is
		// removed the id leaves both lists, the API stops deriving it into
		// unknown_held_server_ids, and this pass is the only one that would ever be
		// offered the id again; only a Worker BOOT reclaims a .hydrate- tree
		// (ReclaimHydrateLeftovers, issue #3167), and that is the backstop rather than
		// the plan — a Worker runs for months between boots. Sweeping after the removal
		// made every interruption in that window a world-sized leak nothing on this
		// Worker's runtime ever reclaims. This way round, an interruption anywhere
		// in the body leaves the scratch dir standing, and with it the listing that
		// re-offers the id — which is what makes "a partial reclaim is finished
		// idempotently by the next registration" true at EVERY point in the body,
		// not merely at most of them. It is also what keeps this leg out of the
		// shutdown budget: compose.yaml's stop_grace_period is sized for Close's
		// retry-stop leg, and an interruption here costs nothing at any value of it —
		// or in a crash or a power loss, which no value reaches.
		m.sweepHydrateLeftovers(id)
		if _, statErr := os.Stat(dir); statErr == nil {
			if err := os.RemoveAll(dir); err != nil {
				m.logger.Warn("failed to reclaim deleted-server scratch",
					"server_id", id, "dir", dir, "error", err)
			} else {
				m.logger.Info("reclaimed orphaned scratch for deleted server",
					"server_id", id, "dir", dir)
			}
		}
		// NOTE: .displaced-<id> trees are intentionally NOT reclaimed here
		// (issue #911). They are retained for operator recovery.
		m.release(id)
	}
}

// orphanEntry pairs a failed-stop orphan instance with the execution driver name
// and Minecraft version it was started under, so the retry stop can resolve the
// RCON dial host exactly as stop #1 did (issue #1712) and read the RCON password
// in the same charset (issue #3116).
type orphanEntry struct {
	inst      execution.Instance
	driver    string
	mcVersion string
}

// takeOutcome is the result of takeStoppableReserve / takeRunningReserve: an
// instance was taken and reserved, no live instance exists (genuinely unknown ->
// SERVER_NOT_FOUND), a lifecycle command is already reserved in flight for the id
// (a detached stop still confirming, or a start/hydrate mid-operation -> BUSY,
// issue #780/#824), or a failed-stop orphan is recorded for the id (a process
// this Worker could not confirm dead -> INVALID_STATE, issue #2466).
// takeOrphaned is reachable only from takeRunningReserve: takeStoppableReserve
// TAKES the orphan (that is the retry path that terminates it).
type takeOutcome int

const (
	takeFound takeOutcome = iota
	takeNotFound
	takeInFlight
	takeOrphaned
)

// orphanPendingMsg is the precondition message every command refused over a
// recorded failed-stop orphan carries. One constant so the reserve()-gated
// commands (start/hydrate/stopped-id snapshot) and the ones that check the
// orphan directly (restart/console/tunnel dial) say the same thing about the
// same state — the point of issue #2466 is that the refusal reads honestly
// wherever it surfaces. The API discriminates on the CODE, not this text, and
// the code deliberately differs between those two groups (issue #2476): the
// message describes the STATE, which is identical; the code answers whether THIS
// command will succeed once the converger resolves it, which is not.
const orphanPendingMsg = "instancemanager: server has a failed-stop orphan pending termination"

// takeStoppableReserve atomically (under mu) selects the instance to stop for
// serverID and claims an in-flight reservation across the eviction -> stop-confirmed
// window so a re-sent StopServer arriving while the detached stop is still confirming
// termination is rejected rather than treated as SERVER_NOT_FOUND (issue #780).
//
// It drains either a tracked running instance (evicting it as take does) or a
// previously recorded failed-stop orphan (left in place until the retry confirms
// termination, issue #251), reserving the id in the same critical section. If neither
// is tracked it reports takeInFlight when the id is already reserved (another
// lifecycle command — typically the original detached stop — is in flight) and
// takeNotFound only for genuinely unknown ids, which it reserves too, so the
// caller can end a container no instance tracks (issue #3923). The caller must
// release on every return path but takeInFlight.
//
// The returned driver is the execution driver name for the instance and
// mcVersion its Minecraft version: read from startCmds for a running instance
// (before deletion), or from the orphan entry for a failed-stop orphan (issues
// #1712, #3116). This makes the capture atomic with the take, eliminating the
// TOCTOU between a separate controlTargetFor call and the eviction.
func (m *Manager) takeStoppableReserve(serverID string) (execution.Instance, string, string, takeOutcome) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if inst, ok := m.instances[serverID]; ok {
		start := m.startCmds[serverID]
		delete(m.instances, serverID)
		delete(m.startCmds, serverID)
		m.reserved[serverID] = reservation{leg: legStopping, inst: inst}
		return inst, start.Driver, start.MinecraftVersion, takeFound
	}
	// Check the reservation BEFORE the orphan branch. A failed-stop orphan retains
	// its instance record while a stop for the id is in flight (attemptStop deletes
	// the orphan only on a confirmed termination), so an orphan-retry stop1 holds
	// the reservation AND keeps the orphan recorded across its inst.Stop. If a
	// re-sent stop2 walked into the orphan branch here it would take the same orphan
	// instance a second time; both stops then run their deferred release, and stop1's
	// release steals the reservation out from under the still-running stop2 — worst
	// case leaving stop2 to drive removeScratch unreserved. Honoring the reservation
	// first rejects stop2 with takeInFlight (-> BUSY) instead, exactly as it
	// already does for a detached running-instance stop (issue #780).
	if _, held := m.reserved[serverID]; held {
		return nil, "", "", takeInFlight
	}
	if entry, ok := m.orphans[serverID]; ok {
		m.reserved[serverID] = reservation{leg: legStopping, inst: entry.inst}
		return entry.inst, entry.driver, entry.mcVersion, takeFound
	}
	m.reserved[serverID] = reservation{leg: legNone}
	return nil, "", "", takeNotFound
}

// attemptStop runs the driver Stop for serverID's instance. On failure it
// records the instance as a failed-stop orphan so a retry can re-attempt
// termination against the same handle rather than returning SERVER_NOT_FOUND; on
// success it forgets any orphan record for the id (issue #251) and closes the
// server's Bedrock relay tunnel, if any (docs/app/BEDROCK_TUNNEL.md, issue
// #1546) — a Worker-local safety net so the tunnel comes down as soon as this
// Worker confirms the stop, without waiting on the API's own CloseBedrockTunnel
// dispatch to arrive. Close is idempotent, so this is a no-op for a non-Bedrock
// server or one with no tunnel open. attemptStop is shared by StopServer and
// the stop phase of RestartServer, so a restart also closes and later reopens
// the tunnel — matching the API's own "any transition away from running closes
// it" semantics (PR #1558).
//
// driverName is the driver that runs this server and mcVersion its Minecraft
// version (returned atomically by takeStoppableReserve / takeRunningReserve
// alongside the instance). On a graceful stop, attemptStop passes a pre-fallback
// flush closure so the driver can flush the live world (save-all + settle) before
// stop — the driver calls it always before tryRCONStop on the graceful path
// (#1007). On failure both are preserved on the orphan entry so a retry resolves
// RCON identically (issues #1712, #3116).
func (m *Manager) attemptStop(ctx context.Context, serverID string, inst execution.Instance, graceful bool, driverName, mcVersion string) error {
	var preFallback func(context.Context) bool
	if graceful {
		preFallback = func(flushCtx context.Context) bool {
			return m.flushBeforeStopWithDriver(flushCtx, serverID, driverName, mcVersion)
		}
	}
	err := inst.Stop(ctx, graceful, preFallback)
	// The flush's save-off stays in pendingSaveOn until it is settled: a confirmed
	// termination below leaves nobody to restore it for, and a failure keeps it until
	// restoreSaveOnAfterFailedStop succeeds. A restore that fails leaves it for the next
	// attempt and for Close (issue #3485). Never cleared before that restore — a drain
	// landing in between would find an empty map, and if the restore then failed, or
	// the stop is one Close does not join (#3168), let the process exit under a
	// survivor with auto-save still off (issue #3166).
	if err != nil {
		// Record the orphan and hand it to a converger, so the Worker keeps working
		// the stop on its own instead of waiting for an operator to notice (issue
		// #2475). recordOrphan is idempotent on the converger: the retries the
		// converger itself issues land back here and re-record without spawning a
		// second one.
		m.recordOrphan(serverID, inst, driverName, mcVersion)
		// The orphan record is otherwise invisible: nothing enumerates m.orphans, so
		// "why is every command for this server refused?" was a code-reading exercise
		// (issue #2466). Say it once, at the moment the state is entered — the id is
		// now guarded against start / hydrate / restart / console / relay tunnel
		// dial / Bedrock tunnel open until a retry stop confirms termination or the
		// process exits on its own.
		m.logger.Warn("recorded failed-stop orphan; the process may still be running",
			"server_id", serverID, "driver", driverName, "graceful", graceful, "error", err)
		// Close the Bedrock relay tunnel here too, not only on a confirmed stop
		// (issue #2468 item 2): the stop intent is the operator's, and an instance
		// this Worker is still trying to terminate must not keep taking joins for
		// however long convergence takes. Close is idempotent and takes no running
		// check, so the operator can still tear it down by hand either way.
		if m.bedrock != nil {
			m.bedrock.Close(serverID)
		}
		// A save-off this attempt or an earlier one issued may still be in effect,
		// and because the stop failed the server may still be alive with auto-save
		// disabled. Re-enable it so player progress is not silently lost (issue
		// #2021). The decision reads unsettledSaveOff, not the ledger: Close may have
		// taken the entry, and only its successful save-on settles it. With no
		// save-off in effect — no flush reached one (RCON could not be dialed, or the
		// ledger was sealed), or a save-on already restored it — there is nothing to
		// restore (issue #3485).
		if gen := m.unsettledSaveOffGen(serverID); gen != 0 {
			m.restoreSaveOnAfterFailedStop(ctx, serverID, driverName, mcVersion, gen)
		} else if graceful {
			m.logger.Info("failed stop: no save-off is outstanding on this server, so auto-save is still enabled; nothing to restore",
				"server_id", serverID)
		}
		return err
	}
	// The termination is confirmed, so inst hands the id over here (issue #3597):
	// the caller releases it, or a restart moves it to its relaunch, only after
	// this. inst's pump may not have forwarded the terminal yet, and a late one
	// would follow the events of the next leg or instance, so the terminal is
	// queued here in its place and the pump drops its own. It is inst's own
	// terminal, a crash's Detail and CrashReason included, and a bare `stopped`
	// only when inst has none. The section never blocks: the queueing does not
	// wait on the sink, nor Terminal on the driver.
	m.mu.Lock()
	delete(m.orphans, serverID)
	m.clearPendingSaveOnLocked(serverID)
	m.statusMu.Lock()
	if m.supersedeLocked(inst) {
		m.queueStatusLocked(terminalReport(inst, session.StatusEvent{ServerID: serverID, State: execution.StateStopped.String()}))
	}
	m.statusMu.Unlock()
	m.mu.Unlock()
	if m.bedrock != nil {
		m.bedrock.Close(serverID)
	}
	return nil
}

// takeRunningReserve atomically (under mu) evicts the tracked running instance for
// serverID, captures its original StartServer spec, and claims an in-flight
// reservation so the id stays continuously claimed across the restart's
// stop -> relaunch window (issue #780). It reports takeInFlight when no instance is
// tracked but the id is already reserved (a detached stop or another lifecycle
// command still in flight) and takeNotFound for a genuinely unknown id. A restart
// applies only to a tracked running instance, so a recorded orphan is NOT taken
// here (it is left for the stop-retry path, issue #251) — it reports takeOrphaned,
// so the restart is refused as a settled INVALID_STATE naming the orphan rather
// than as SERVER_NOT_FOUND, which would tell the operator the server is not
// running about a process that is probably still alive (issue #2466). The
// reservation is checked BEFORE the orphan for the same reason as in
// takeStoppableReserve: while an orphan-retry stop is in flight the id carries
// both, and the in-flight command's outcome is not yet known, so BUSY (retry
// later) is the honest answer rather than a settled state.
func (m *Manager) takeRunningReserve(serverID string) (execution.Instance, session.Command, takeOutcome) {
	m.mu.Lock()
	defer m.mu.Unlock()
	inst, ok := m.instances[serverID]
	if !ok {
		if _, held := m.reserved[serverID]; held {
			return nil, session.Command{}, takeInFlight
		}
		if _, orphaned := m.orphans[serverID]; orphaned {
			return nil, session.Command{}, takeOrphaned
		}
		return nil, session.Command{}, takeNotFound
	}
	start := m.startCmds[serverID]
	delete(m.instances, serverID)
	delete(m.startCmds, serverID)
	m.reserved[serverID] = reservation{leg: legStopping, inst: inst}
	return inst, start, takeFound
}

func (m *Manager) handleRestart(ctx context.Context, cmd session.Command) session.CommandResult {
	if res, refused := m.refuseLaunchEdits(cmd); refused {
		return res
	}
	// Single atomic take: this is the sole decision point for the restart path.
	// It distinguishes all three outcomes without a TOCTOU window (issue #1950).
	inst, start, outcome := m.takeRunningReserve(cmd.ServerID)
	switch outcome {
	case takeNotFound:
		return fail(cmd.CommandID, session.CommandErrorServerNotFound,
			"instancemanager: server not running")
	case takeOrphaned:
		// A prior stop for this id could not confirm termination, so the process is
		// probably still alive — restarting it is refused, but as the settled state
		// it is, not as "not running" (issue #2466). The retry stop (StopServer) is
		// the path that terminates the orphan; only once it confirms does the id
		// become genuinely unknown.
		return fail(cmd.CommandID, session.CommandErrorInvalidState, orphanPendingMsg)
	case takeInFlight:
		// A lifecycle command (e.g. a detached stop from a dropped stream, or a start/
		// hydrate mid-operation) is already reserved in flight for this id (issue #780).
		// Rejecting with BUSY (issue #824) rather than SERVER_NOT_FOUND keeps the API from
		// unassigning a server whose process may still be alive.
		return fail(cmd.CommandID, session.CommandErrorBusy,
			"instancemanager: a lifecycle command is already in flight for this server")
	}
	// Resolve the driver and launch mode from the authoritative start spec returned
	// by takeRunningReserve. This is defensive (the recorded spec came from a
	// StartServer that already validated both); on failure we re-register the instance
	// so the still-running process stays tracked and reachable.
	driver, ok := m.drivers[start.Driver]
	if !ok {
		m.restoreRunning(cmd.ServerID, inst, start)
		return fail(cmd.CommandID, session.CommandErrorDriverUnavailable,
			fmt.Sprintf("instancemanager: driver %q not offered by this Worker", start.Driver))
	}
	launchMode, ok := launchModeFor(start.LaunchMode)
	if !ok {
		m.restoreRunning(cmd.ServerID, inst, start)
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: unknown launch mode %q", start.LaunchMode))
	}
	// The id is reserved from here across the stop and the relaunch; it is handed off
	// to the re-registered instance on a successful relaunch (launchReserved) and
	// released on every failure path so the id is never left unclaimed under the still-
	// stopping process (issue #780).
	//
	// A restart whose stop cannot confirm termination leaves the same failed-stop
	// orphan as a plain StopServer would, so the reconciler's retry path can still
	// terminate it rather than double-instancing over it (issue #251). The reservation
	// is dropped on this failure path; the orphan record then guards the id instead.
	//
	// A shutdown waits for the stop leg as it does for a StopServer (issue #3168),
	// but not for the relaunch, so the join ends as soon as the stop returns. It is
	// taken here rather than at the take, where the restoreRunning returns above
	// would leave it counted.
	done := m.joinStop()
	err := m.attemptStop(ctx, cmd.ServerID, inst, true, start.Driver, start.MinecraftVersion)
	done()
	if err != nil {
		m.release(cmd.ServerID)
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: restart stop: %v", err))
	}
	// The stop is confirmed: the reservation is the relaunch's from here (issue #3302).
	m.mu.Lock()
	m.reserved[cmd.ServerID] = reservation{leg: legStarting}
	m.mu.Unlock()
	// A restart that carries its own server.properties seed, with a fresh RCON
	// password, relaunches on it instead of the start's (issue #4769), and
	// launchReserved records it with the spec, so a later restart that carries
	// none applies it rather than an older password. One that carries none
	// relaunches on the recorded seed.
	if len(cmd.PropertiesSeed) > 0 {
		start.PropertiesSeed = cmd.PropertiesSeed
	}
	// Relaunch with the original StartServer spec under the still-held reservation;
	// RestartServer carries no driver/jar/version of its own. Its edits are its
	// own, written by the relaunch now that the stop has confirmed (issue #3271).
	//
	// If the relaunch fails (stop succeeded, but Start does not, or an edit could
	// not be written), the server is left down and already evicted from the
	// manager. We do not attempt recovery here: the API sees the coded
	// CommandResult error plus the observed stopped/crashed status event, and
	// desired-state reconciliation (bringing the server back to its intended
	// state) is the API's job, not the Worker's.
	//
	// The relaunch runs on the manager's lifetime, not the session's (issue
	// #3304). The stop above is already detached, so a session that drops during
	// it would otherwise leave a stopped server whose relaunch fails at once on
	// the dead context, down until the reconciler redispatches a start. Only
	// Close cancels it, and Close does not wait for it.
	res := m.launchReserved(m.shutdown, start, driver, launchMode, cmd.LaunchEdits)
	// Carry the RestartServer's correlation id so the API can match the result to
	// the command it issued, not the internal StartServer command.
	res.CommandID = cmd.CommandID
	return res
}

// notRunningRefusal reports whether serverID has no tracked running instance and,
// when it has none, the coded refusal the command must fail with. Both facts are
// read in one critical section so the classification cannot straddle a concurrent
// orphan record.
//
// A recorded failed-stop orphan is refused as INVALID_STATE naming the orphan,
// not SERVER_NOT_FOUND: this Worker could not confirm the process dead, so it is
// probably still alive, holding its port and writing its world, and "server not
// running" is a false statement about it (issue #2466). Every other untracked id
// keeps SERVER_NOT_FOUND — the code stays reserved for ids this Worker genuinely
// knows nothing about.
func (m *Manager) notRunningRefusal(serverID string) (session.CommandErrorCode, string, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.notRunningRefusalLocked(serverID)
}

// notRunningRefusalLocked is notRunningRefusal for a caller that holds mu.
func (m *Manager) notRunningRefusalLocked(serverID string) (session.CommandErrorCode, string, bool) {
	if _, running := m.instances[serverID]; running {
		return 0, "", false
	}
	if _, orphaned := m.orphans[serverID]; orphaned {
		return session.CommandErrorInvalidState, orphanPendingMsg, true
	}
	return session.CommandErrorServerNotFound, "instancemanager: server not running", true
}

// MaxConsoleLineBytes bounds a ServerCommand line, in bytes (issue #3363). It is
// the largest command the game server's RCON listener accepts: vanilla (and so
// Paper, Forge, Fabric, …) reads each request with one read() into a 1,460-byte
// buffer and drops the connection, without answering, when the packet's length
// prefix does not match what that read returned. A packet is the 4-byte length,
// the 4-byte id, the 4-byte type, the body and two NUL terminators, so the body
// tops out at 1,460 - 14 = 1,446 bytes. A longer line is refused here as that
// command's failure instead of being written to RCON. The API holds the same
// number (MAX_CONSOLE_LINE_BYTES) and refuses the line at its HTTP edge.
const MaxConsoleLineBytes = 1446

func (m *Manager) handleServerCommand(ctx context.Context, cmd session.Command) session.CommandResult {
	if code, msg, refused := m.notRunningRefusal(cmd.ServerID); refused {
		return fail(cmd.CommandID, code, msg)
	}

	if len(cmd.Line) > MaxConsoleLineBytes {
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: console line is %d bytes, over the %d-byte RCON limit",
				len(cmd.Line), MaxConsoleLineBytes))
	}

	driverName, mcVersion := m.controlTargetFor(cmd.ServerID)
	ctrl, err := m.openControl(ctx, cmd.ServerID, driverName, mcVersion)
	if err != nil {
		return fail(cmd.CommandID, serverPropertiesErrorCode(err),
			fmt.Sprintf("instancemanager: open rcon: %v", err))
	}
	defer func() { _ = ctrl.Close() }()

	out, err := ctrl.Execute(ctx, cmd.Line)
	if err != nil {
		code := session.CommandErrorInternal
		if errors.Is(err, execution.ErrCommandDropped) {
			code = session.CommandErrorCommandDropped
		}
		return fail(cmd.CommandID, code, fmt.Sprintf("instancemanager: server command: %v", err))
	}
	return session.CommandResult{CommandID: cmd.CommandID, Success: true, Output: out}
}

// handleTunnelDial opens a relay dial-back tunnel for one player session (RELAY.md
// Section 5). The server must be running locally — a not-running server returns
// SERVER_NOT_FOUND, a failed-stop orphan INVALID_STATE (issue #2466) — and the
// dialer resolves the game port its container was published with (issue
// #4513), dials the relay endpoint, presents the token, and splices the
// two. It returns once the splice is established; the splice itself runs on the
// dialer's own long-lived context, off this command, so it outlives the result. A
// TunnelDial is a quick command: it bypasses the slow-lane cap (session layer) so
// a join never queues behind a hydrate.
//
// The dial is dispatched fire-and-forget (RELAY.md Section 4): the API awaits no
// result and the relay's real answer is the dial-back arriving, so this refusal
// reaches nobody but the API's diagnostic log
// (fleet/adapters/control_plane.py _log_fire_and_forget_result, which logs the
// message at WARN). The joining player's experience is unchanged either way —
// the join stalls until the relay times it out, because the route still says
// running. Only the log line differs, and that is exactly the line an operator
// reads when a "running" server refuses joins.
func (m *Manager) handleTunnelDial(ctx context.Context, cmd session.Command) session.CommandResult {
	if code, msg, refused := m.notRunningRefusal(cmd.ServerID); refused {
		return fail(cmd.CommandID, code, msg)
	}
	if m.tunnel == nil {
		return fail(cmd.CommandID, session.CommandErrorInternal,
			"instancemanager: tunnel dialer not configured")
	}

	if err := m.tunnel.Dial(ctx, TunnelSpec{
		ServerID: cmd.ServerID,
		Endpoint: cmd.TunnelEndpoint,
		Token:    cmd.TunnelToken,
		CAPEM:    cmd.TunnelCAPEM,
	}); err != nil {
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: tunnel dial: %v", err))
	}
	return session.CommandResult{CommandID: cmd.CommandID, Success: true}
}

// handleOpenBedrockTunnel starts (or, for a repeated command with the same
// credential, idempotently confirms) this server's Bedrock relay QUIC tunnel
// (docs/app/BEDROCK_TUNNEL.md, issue #1546). Like TunnelDial, the server must
// be running locally, and a failed-stop orphan is refused as INVALID_STATE
// rather than SERVER_NOT_FOUND (issue #2466) — an orphan reaches this handler
// because the API dispatches Open off an observed=running WRITE (the sink's hook
// on an applied StatusChange(running), or a lifecycle convergence;
// servers/adapters/bedrock_tunnel_sync.py) and that dispatch is fire-and-forget,
// so a stop whose driver Stop cannot confirm termination in the gap records the
// orphan before the command lands: the API's cached running state does not move
// until the Worker's own next report. The refusal therefore reaches only the
// API's WARN log, which must not say the server is not running about a process
// that may still be alive. This verb keeps INVALID_STATE where start / hydrate /
// stopped-id snapshot moved to BUSY (issue #2476): it is refused for what the
// state IS and is never carried out once the orphan converges, so BUSY would
// promise a success that never comes.
//
// Unlike TunnelDial, Open does not itself dial/handshake
// synchronously: it registers the tunnel and returns, while the QUIC dial,
// handshake, datagram pump, and any reconnect-with-backoff run off this
// command on the tunneler's own long-lived context — a slow or rejected relay
// dial must not hold up the command result.
//
// A done ctx means the session that sent the command has dropped, so the Open
// is stale and opens nothing: run late, it could reopen a tunnel a newer
// session has closed (issue #3658).
//
// The running check, the ctx check and the Open share one mu section (issue
// #3729). A crash closes the tunnel under mu (forwardStatus), so it lands
// either before the check, which then refuses, or after the Open, whose tunnel
// it then closes. A new session's ResyncStatus takes mu before that session
// receives any command, so an Open that passed its ctx check reaches the
// tunneler before the new session's Close can run, and one that takes mu
// later finds its ctx done.
func (m *Manager) handleOpenBedrockTunnel(ctx context.Context, cmd session.Command) session.CommandResult {
	m.mu.Lock()
	defer m.mu.Unlock()
	if code, msg, refused := m.notRunningRefusalLocked(cmd.ServerID); refused {
		return fail(cmd.CommandID, code, msg)
	}
	if m.bedrock == nil {
		return fail(cmd.CommandID, session.CommandErrorInternal,
			"instancemanager: bedrock tunneler not configured")
	}
	if err := ctx.Err(); err != nil {
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: bedrock tunnel open: %v; not opened", err))
	}

	if err := m.bedrock.Open(BedrockTunnelSpec{
		ServerID:      cmd.ServerID,
		RelayEndpoint: cmd.BedrockRelayEndpoint,
		BedrockPort:   cmd.BedrockPort,
		Token:         cmd.BedrockToken,
		CAPEM:         cmd.BedrockCAPEM,
	}); err != nil {
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: bedrock tunnel open: %v", err))
	}
	return session.CommandResult{CommandID: cmd.CommandID, Success: true}
}

// handleCloseBedrockTunnel tears down this server's Bedrock relay tunnel, if
// any (docs/app/BEDROCK_TUNNEL.md Section 3, issue #1546). Unlike Open it does
// not require the server to still be tracked as running: it is also the
// Worker-local safety net a successful StopServer triggers on its own
// (attemptStop), so a Close arriving after the instance is already evicted —
// or for a server this Worker never opened a tunnel for — must still succeed,
// not SERVER_NOT_FOUND.
//
// That makes it the one running-server command with nothing for the failed-stop
// orphan refusal to fix (issue #2466): it takes no running check at all, so it
// never reported an orphan as not-running, and over an orphan it does the useful
// thing — a failed stop leaves the tunnel open (issue #2468) and this closes it.
// Refusing it for an orphan would remove the only way to take that tunnel down
// without terminating the process.
//
// Like Open, a Close whose session has dropped (done ctx) is stale and closes
// nothing: run late, it could take down a tunnel a newer session has opened
// (issue #3658). The stop path's own teardown calls the tunneler directly and
// is unaffected.
//
// The ctx check and the Close share one mu section, as Open's do (issue
// #3729). A new session's ResyncStatus takes mu before that session receives
// any command, so a Close that passed its ctx check reaches the tunneler
// before the new session's Open can run, and one that takes mu later finds
// its ctx done.
func (m *Manager) handleCloseBedrockTunnel(ctx context.Context, cmd session.Command) session.CommandResult {
	m.mu.Lock()
	defer m.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: bedrock tunnel close: %v; not closed", err))
	}
	if m.bedrock != nil {
		m.bedrock.Close(cmd.ServerID)
	}
	return session.CommandResult{CommandID: cmd.CommandID, Success: true}
}

// MaxFileBytes bounds a ReadFile response and an EditFile payload. File access
// rides the control plane for small, interactive files (ARCHITECTURE.md
// Section 7.2), not bulk world data — that moves on the data plane. 4 MiB matches
// the API edge cap; an oversized read or edit is refused with a coded
// FILE_ACCESS_DENIED error rather than streaming megabytes onto the stream.
const MaxFileBytes = 4 * 1024 * 1024

// handleReadFile reads a working-set-relative file and returns its bytes
// (Section 6.9, 7.2). The path is sanitized against traversal (FR-FILE-4); a
// missing file maps to SERVER_NOT_FOUND (the API turns it into a 404) and an
// oversized file to FILE_ACCESS_DENIED. It is executed on the server's
// per-server lane (issue #95): a small file read is fast, but it waits for the
// server's commands ahead of it, a bulk transfer included.
func (m *Manager) handleReadFile(cmd session.Command) session.CommandResult {
	root := filepath.Join(m.scratchDir, cmd.ServerID)
	target, err := safeJoin(root, cmd.Path)
	if err != nil {
		return fail(cmd.CommandID, session.CommandErrorFileAccessDenied,
			fmt.Sprintf("instancemanager: read file: %v", err))
	}
	// Resolve the parent to a dirfd that is guaranteed beneath the root, then
	// open the leaf relative to that fd: a symlink on any intermediate component
	// (which the running MC process can plant inside its own working set) is
	// refused rather than followed, and the open acts on the same resolved fd, so
	// a concurrent symlink swap between resolution and open cannot redirect it.
	// The leaf is the server's to replace at any moment (issue #3337), so it is
	// opened without following a link or blocking, judged on the opened descriptor
	// and read up to the cap (nofollow): a FIFO cannot stall the lane and a file
	// growing under the read cannot exceed MaxFileBytes.
	parentFd, leaf, err := openParentBeneath(root, target, false)
	if err != nil {
		if errors.Is(err, unix.ENOENT) {
			// A missing working dir or intermediate dir: the file is simply not
			// there, not an escape attempt.
			return fail(cmd.CommandID, session.CommandErrorServerNotFound,
				fmt.Sprintf("instancemanager: read file: %q not found", cmd.Path))
		}
		// O_NOFOLLOW refused an intermediate-component symlink (ELOOP); any other
		// resolution failure is the generic path denial.
		if errors.Is(err, unix.ELOOP) {
			return failFileAccess(cmd.CommandID, session.FileAccessReasonSymlinkRefused,
				fmt.Sprintf("instancemanager: read file: %v", err))
		}
		return fail(cmd.CommandID, session.CommandErrorFileAccessDenied,
			fmt.Sprintf("instancemanager: read file: %v", err))
	}
	defer func() { _ = unix.Close(parentFd) }()

	content, err := readLeafAt(parentFd, leaf, MaxFileBytes)
	switch {
	case errors.Is(err, nofollow.ErrIsDir):
		return failFileAccess(cmd.CommandID, session.FileAccessReasonIsADirectory,
			fmt.Sprintf("instancemanager: %q is a directory", cmd.Path))
	case errors.Is(err, nofollow.ErrNotRegular), errors.Is(err, unix.ENXIO):
		// A FIFO or device the server planted, or a socket (which cannot even be
		// opened: ENXIO). It has no content to return, and none was read.
		return fail(cmd.CommandID, session.CommandErrorFileAccessDenied,
			fmt.Sprintf("instancemanager: read file: %q is not a regular file", cmd.Path))
	case errors.Is(err, nofollow.ErrTooLarge):
		return failFileAccess(cmd.CommandID, session.FileAccessReasonPayloadTooLarge,
			fmt.Sprintf("instancemanager: %q exceeds the %d-byte read cap", cmd.Path, MaxFileBytes))
	case errors.Is(err, nofollow.ErrSymlink):
		// O_NOFOLLOW refused a final-component symlink: the classic escape vector.
		return failFileAccess(cmd.CommandID, session.FileAccessReasonSymlinkRefused,
			fmt.Sprintf("instancemanager: refusing symlink %q", cmd.Path))
	case errors.Is(err, unix.ENOENT):
		return fail(cmd.CommandID, session.CommandErrorServerNotFound,
			fmt.Sprintf("instancemanager: read file: %q not found", cmd.Path))
	case err != nil:
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: read file: %v", err))
	}
	// Use a non-nil empty slice so an empty file still rides the file_content arm
	// of the result oneof (the transport distinguishes nil from empty).
	if content == nil {
		content = []byte{}
	}
	return session.CommandResult{CommandID: cmd.CommandID, Success: true, FileContent: content}
}

// handleEditFile writes bytes to a working-set-relative file (Section 6.9, 7.2).
// The path is sanitized against traversal and the payload is size-bounded; the
// write is atomic (staged file + rename) so a concurrent reader never sees a
// torn file. It is executed on the server's per-server lane, issue #95 (a small,
// interactive edit).
func (m *Manager) handleEditFile(ctx context.Context, cmd session.Command) session.CommandResult {
	return m.writeFile(ctx, cmd.CommandID, cmd.ServerID, cmd.Path, cmd.Content)
}

// maxEditDepth and maxEditPath bound the path an edit writes, at the snapshot
// walk's bounds (datatransfer's maxPackDepth and maxMemberPath, issue #3976): an
// edit that created a directory deeper than 128 levels, or a path longer than 847
// bytes as scratchformat.PathBytes counts it (issue #3979), would leave a working
// set the next snapshot refuses. The root is level 0 and only directories count,
// so a file may sit in a directory at maxEditDepth.
const (
	maxEditDepth = 128
	maxEditPath  = 847
)

// writeFile is the write an EditFile makes, and each of a launch's edits
// (launchReserved, issue #3271). It answers the EditFile's result: a success, or
// the coded failure, the refusals of a path or of what is at it carrying their
// FileAccessReason.
func (m *Manager) writeFile(ctx context.Context, commandID, serverID, path string, content []byte) session.CommandResult {
	if len(content) > MaxFileBytes {
		return failFileAccess(commandID, session.FileAccessReasonPayloadTooLarge,
			fmt.Sprintf("instancemanager: edit exceeds the %d-byte cap", MaxFileBytes))
	}

	root := filepath.Join(m.scratchDir, serverID)
	target, err := safeJoin(root, path)
	if err != nil {
		return fail(commandID, session.CommandErrorFileAccessDenied,
			fmt.Sprintf("instancemanager: edit file: %v", err))
	}
	// Judged on the clean path below the root, before any directory is created.
	rel := filepath.ToSlash(strings.TrimPrefix(target, root+string(os.PathSeparator)))
	if depth := strings.Count(rel, "/"); depth > maxEditDepth || scratchformat.PathBytes(rel) > maxEditPath {
		return fail(commandID, session.CommandErrorFileAccessDenied,
			fmt.Sprintf("instancemanager: edit file: a path deeper than %d directories or longer than %d bytes cannot be snapshotted",
				maxEditDepth, maxEditPath))
	}

	// Resolve (and, for missing intermediate dirs, create) the parent as a dirfd
	// beneath the root via a per-component O_NOFOLLOW walk, then write relative to
	// that fd. An intermediate-component symlink the MC process could plant is
	// refused rather than followed, the dir creation cannot traverse a link out of
	// the root, and the publishing rename acts on the same resolved fd, so a
	// concurrent symlink swap between the walk and the rename cannot redirect it.
	parentFd, leaf, err := openParentBeneath(root, target, true)
	if err != nil {
		// O_NOFOLLOW refused an intermediate-component symlink (ELOOP); any other
		// resolution failure is the generic path denial.
		if errors.Is(err, unix.ELOOP) {
			return failFileAccess(commandID, session.FileAccessReasonSymlinkRefused,
				fmt.Sprintf("instancemanager: edit file: %v", err))
		}
		return fail(commandID, session.CommandErrorFileAccessDenied,
			fmt.Sprintf("instancemanager: edit file: %v", err))
	}
	defer func() { _ = unix.Close(parentFd) }()

	// The replacement is staged under a name in the scratch root (atomicWriteAt),
	// which is the operator's configured path and the Worker's own directory.
	stageFd, err := nofollow.OpenAt(unix.AT_FDCWD, m.scratchDir, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
	if err != nil {
		return fail(commandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: edit file: opening the scratch root: %v", err))
	}
	defer func() { _ = unix.Close(stageFd) }()

	// The write publishes by a rename onto a name of the working set, so it holds
	// the working-set lock from before its staged name exists until after the
	// rename, and waits out a hand-over walk in progress (workingSetLocks, issue
	// #3371). An edit that cannot get the lock — its command is gone, or the walk
	// outlasts the wait — writes nothing.
	unlock, err := m.lockWorkingSet(ctx, serverID)
	if err != nil {
		return fail(commandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: edit file: waiting for the working set to be handed over: %v", err))
	}
	err = atomicWriteAt(stageFd, parentFd, leaf, content)
	unlock()
	if err != nil {
		switch {
		case errors.Is(err, errPublishedNotDurable):
			// The edit is in place and readable; only its survival of a host crash
			// is unconfirmed. Failing it would report an edit the server already
			// sees as not made, so it succeeds with a WARN (atomicWriteAt).
			m.logger.Warn("file edit published but not confirmed durable",
				"server_id", serverID, "path", path, "error", err)
		case errors.Is(err, errIsDir):
			return failFileAccess(commandID, session.FileAccessReasonIsADirectory,
				fmt.Sprintf("instancemanager: %q is a directory", path))
		case errors.Is(err, unix.ELOOP):
			return failFileAccess(commandID, session.FileAccessReasonSymlinkRefused,
				fmt.Sprintf("instancemanager: refusing symlink %q", path))
		default:
			return fail(commandID, session.CommandErrorInternal,
				fmt.Sprintf("instancemanager: edit file: %v", err))
		}
	}
	return session.CommandResult{CommandID: commandID, Success: true}
}

// MaxDirEntries bounds a ListFiles response. A pathological directory (a world
// with tens of thousands of region files) must not fill the control-plane stream
// with one enormous result; the listing is clipped to this many entries and the
// result carries a Truncated marker the browse view surfaces. The cap is generous
// enough for any realistic config directory.
const MaxDirEntries = 4096

// handleListFiles lists a directory in the live working set (Section 6.9, 7.2).
// The listing is read-only. The path is sanitized against traversal (FR-FILE-4)
// exactly like read/edit, the directory is opened through the hardened dirfd
// resolution refusing intermediate or final symlinks, and the result is bounded
// to MaxDirEntries with a truncation marker. A missing directory maps to
// SERVER_NOT_FOUND (the API turns it into a 404); a path that is a regular file
// (not a directory) is FILE_ACCESS_DENIED. It is executed on the server's
// per-server lane (issue #95): a single directory read is fast, but it waits for
// the server's commands ahead of it, a bulk transfer included.
func (m *Manager) handleListFiles(cmd session.Command) session.CommandResult {
	root := filepath.Join(m.scratchDir, cmd.ServerID)

	dirFd, err := m.openListDir(root, cmd.Path)
	switch {
	case errors.Is(err, unix.ELOOP):
		return failFileAccess(cmd.CommandID, session.FileAccessReasonSymlinkRefused,
			fmt.Sprintf("instancemanager: refusing symlink %q", cmd.Path))
	case errors.Is(err, unix.ENOTDIR):
		return failFileAccess(cmd.CommandID, session.FileAccessReasonNotADirectory,
			fmt.Sprintf("instancemanager: %q is not a directory", cmd.Path))
	case errors.Is(err, unix.ENOENT):
		return fail(cmd.CommandID, session.CommandErrorServerNotFound,
			fmt.Sprintf("instancemanager: list files: %q not found", cmd.Path))
	case errors.Is(err, errPathDenied):
		return fail(cmd.CommandID, session.CommandErrorFileAccessDenied,
			fmt.Sprintf("instancemanager: list files: %v", err))
	case err != nil:
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: list files: %v", err))
	}
	defer func() { _ = unix.Close(dirFd) }()

	listing, err := readDirEntries(dirFd)
	if err != nil {
		return fail(cmd.CommandID, session.CommandErrorInternal,
			fmt.Sprintf("instancemanager: list files: %v", err))
	}
	return session.CommandResult{CommandID: cmd.CommandID, Success: true, FileListing: listing}
}

// openListDir resolves the directory at relPath beneath root to a dirfd, refusing
// to follow any intermediate or final symlink. relPath == "." (or empty) lists
// the working-set root directly (safeJoin rejects the root as a file path, so the
// listing handles it here). For any other path it reuses the same hardened
// resolution as read/edit (openParentBeneath) and opens the leaf as a directory
// relative to the resolved parent fd, so a concurrent symlink swap cannot
// redirect it. The caller owns the returned fd.
func (m *Manager) openListDir(root, relPath string) (int, error) {
	if relPath == "" || relPath == "." {
		return nofollow.OpenDir(root)
	}
	target, err := safeJoin(root, relPath)
	if err != nil {
		return -1, errPathDenied
	}
	parentFd, leaf, err := openParentBeneath(root, target, false)
	if err != nil {
		return -1, err
	}
	defer func() { _ = unix.Close(parentFd) }()

	// O_DIRECTORY makes opening a regular file fail with ENOTDIR, and O_NOFOLLOW
	// makes a final-component symlink fail with ELOOP; both surface as denials.
	return nofollow.OpenAt(parentFd, leaf,
		unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
}

// readDirEntries reads the immediate children of dirFd (not recursive), bounded
// to MaxDirEntries. It dups the fd into an *os.File so os.File.ReadDir does the
// getdents loop; the dup keeps the caller's fd ownership intact (os.File closes
// its own copy). Each entry is stat'd relative to dirFd without following a
// symlink, so an entry's type/size reflect the link itself, not its target.
func readDirEntries(dirFd int) (*session.FileListing, error) {
	dup, err := unix.Dup(dirFd)
	if err != nil {
		return nil, err
	}
	dir := os.NewFile(uintptr(dup), ".")
	defer func() { _ = dir.Close() }()

	names, err := dir.Readdirnames(MaxDirEntries + 1)
	if err != nil && !errors.Is(err, io.EOF) {
		return nil, err
	}
	truncated := false
	if len(names) > MaxDirEntries {
		names = names[:MaxDirEntries]
		truncated = true
	}

	entries := make([]session.FileEntry, 0, len(names))
	for _, name := range names {
		var st unix.Stat_t
		if err := unix.Fstatat(dirFd, name, &st, unix.AT_SYMLINK_NOFOLLOW); err != nil {
			// An entry that vanished between readdir and stat is simply skipped; a
			// live working set mutates under the listing and a best-effort snapshot
			// is the documented contract.
			continue
		}
		kind := entryKind(st.Mode)
		size := uint64(0)
		if kind != session.FileEntryKindDirectory && st.Size > 0 {
			size = uint64(st.Size)
		}
		entries = append(entries, session.FileEntry{Name: name, Kind: kind, Size: size})
	}
	return &session.FileListing{Entries: entries, Truncated: truncated}, nil
}

// entryKind classifies a listed entry by its lstat mode (issue #3359), so the
// browse view offers to open only what ReadFile and ListFiles accept: a regular
// file or a directory. A symlink is refused by both, and a FIFO, socket or device
// is refused by ReadFile.
func entryKind(mode uint32) session.FileEntryKind {
	switch mode & unix.S_IFMT {
	case unix.S_IFREG:
		return session.FileEntryKindFile
	case unix.S_IFDIR:
		return session.FileEntryKindDirectory
	case unix.S_IFLNK:
		return session.FileEntryKindSymlink
	default:
		return session.FileEntryKindOther
	}
}

// validateServerID rejects a ServerID that is not a server id before any handler
// joins it into a scratch path (issue #782). A server id is the canonical text
// form of a UUID (isServerIDName), the one rule the Worker applies to server ids:
// the API sends str(uuid), and the held-set scans advertise only scratch dirs so
// named (issue #3395), so a command for any other id would act on a working set
// the Worker could never report holding (issue #3399). The rule also carries the
// path safety this guard exists for: a canonical UUID is a single non-empty path
// component with no separator, NUL byte or "." / ".." meaning, whereas an empty id
// would make a filepath.Join collapse onto the scratch ROOT (so SnapshotTrigger
// would tar every server's world) and a "../x" id would escape it.
func validateServerID(id string) error {
	if !isServerIDName(id) {
		return fmt.Errorf("refusing server id that is not a canonical UUID %q", id)
	}
	return nil
}

// safeJoin joins name under root and verifies the result stays inside root.
// Absolute paths and any ".." component are rejected outright (not clamped),
// mirroring the data-plane extractor's discipline (FR-FILE-4). The string-level
// check below does not resolve symlinks; the handlers additionally resolve the
// parent through openParentBeneath (a per-component O_NOFOLLOW walk beneath root)
// and act on the resulting dirfd, so no in-path link can redirect the access.
func safeJoin(root, name string) (string, error) {
	slashed := filepath.ToSlash(name)
	if path.IsAbs(slashed) {
		return "", fmt.Errorf("refusing absolute path %q", name)
	}
	for _, part := range strings.Split(slashed, "/") {
		if part == ".." {
			return "", fmt.Errorf("refusing path escape %q", name)
		}
	}
	joined := filepath.Join(root, filepath.FromSlash(slashed))
	if joined != root && !strings.HasPrefix(joined, root+string(os.PathSeparator)) {
		return "", fmt.Errorf("refusing path escape %q", name)
	}
	if joined == root {
		// The working-set root itself is a directory, never a readable/writable
		// file; reject "." / "" so the caller gets a coded error, not an EISDIR.
		return "", fmt.Errorf("refusing working-set root as a file path")
	}
	return joined, nil
}

// errIsDir is the sentinel result of the edit's leaf helpers for a directory at
// the target, mapped by the handler to its coded FILE_ACCESS_DENIED response.
var (
	errIsDir = errors.New("path is a directory")
	// errPathDenied marks a ListFiles path rejected by the lexical traversal check
	// (safeJoin), mapped by the handler to a FILE_ACCESS_DENIED response.
	errPathDenied = errors.New("path rejected")
)

// readLeafAt reads the leaf of the directory behind the resolved parent
// descriptor. It is a variable so a test can replace the leaf at the exact point
// between the resolution and the open; production never reassigns it.
var readLeafAt = nofollow.ReadFileAt

// atomicWriteAt writes data to a new file and renames it over leaf of the
// directory behind parentFd, so a concurrent reader sees either the old or the
// complete new content, never a partial write. The publishing rename acts on
// parentFd (already resolved beneath the root), so it cannot be redirected by a
// concurrently swapped intermediate symlink. An existing symlink or directory at
// leaf is refused before the write (errIsDir / ELOOP) rather than replaced
// silently.
//
// The directory is the server's to write (issue #3337), so nothing in it is ever
// opened, and no name is ever created in it (issue #3359). The file is created
// without a name (O_TMPFILE) on parentFd and written there, and only then given a
// name: one reserved for the Worker (editStagePrefix) in the directory
// behind stageFd, the scratch root. That directory is not the server's — it is
// outside every working set, so no container can see it — and so the name the
// rename publishes is the file this call wrote: nothing can replace it in between.
// A crash before the link leaves no name at all; a crash between the link and the
// rename leaves the staged name in the scratch root, outside the working set, so
// no snapshot packs it and no held-set scan counts it, and the next boot removes
// it (ReclaimEditStaging).
//
// Durability against a host crash: the file is fsynced once its content and owner
// are final, before the rename, and both directories the rename changed are
// fsynced after it. A failure of that last step is not a failed edit — the new
// content is already what every reader sees — so it is returned as
// errPublishedNotDurable, which the handler logs and answers as a success.
//
// The rename replaces the NAME leaf: a FIFO there is never opened, another name of
// a hard-linked file keeps the old content, and a symlink swapped in after the
// check above is replaced as a link, not written through. A directory swapped in
// is the one thing a rename cannot replace, and is refused as one.
//
// The scratch root and the working set must be one mount: a rename (and the link)
// cannot cross one, and the edit then fails with EXDEV. The hydrate's swap of
// .hydrate-<id>-* trees into place rests on the same premise. Naming the unnamed
// file goes through /proc/self/fd (as the install log does, containerdriver's
// createInstallLog), so the edit fails where that is not accessible. On a
// filesystem without unnamed files (EOPNOTSUPP, or EISDIR from a kernel that
// predates them) the file is created under its staged name from the start
// (createEditStage): the same private directory, so the same guarantees, except
// that a crash while writing also leaves the staged name for the boot to remove.
func atomicWriteAt(stageFd, parentFd int, leaf string, data []byte) (err error) {
	if err := refuseExistingLeaf(parentFd, leaf); err != nil {
		return err
	}

	var name string // the staged name, once this call has one
	fd, err := editOpenUnnamed(parentFd)
	unnamed := err == nil
	if unnamedFilesUnsupported(err) {
		name, fd, err = createEditStage(stageFd)
	}
	if err != nil {
		return &os.PathError{Op: "create", Path: leaf, Err: err}
	}
	tmp := os.NewFile(uintptr(fd), leaf)
	// Until the rename has published it the staged name is nothing but this call's
	// litter.
	defer func() {
		if err != nil {
			_ = tmp.Close()
			if name != "" {
				_ = unix.Unlinkat(stageFd, name, 0)
			}
		}
	}()

	if _, err := tmp.Write(data); err != nil {
		return err
	}
	if unnamed {
		// The /proc form needs no capability; naming the descriptor directly
		// (AT_EMPTY_PATH) would need CAP_DAC_READ_SEARCH. The file is still the
		// Worker's own here, so protected hard links do not refuse the link.
		proc := fmt.Sprintf("/proc/self/fd/%d", fd)
		if name, err = stageEditName(func(n string) error {
			return unix.Linkat(unix.AT_FDCWD, proc, stageFd, n, unix.AT_SYMLINK_FOLLOW)
		}); err != nil {
			return &os.PathError{Op: "link", Path: leaf, Err: err}
		}
	}
	// The replacement is the Worker's creation; give it the directory's owner
	// before it is published, so a server running as another user can still read
	// and rewrite its own file (issue #2600).
	if err := inheritOwner(parentFd, fd); err != nil {
		return fmt.Errorf("setting owner: %w", err)
	}
	// Content and owner are final: make them durable before the name is.
	if err := tmp.Sync(); err != nil {
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := unix.Renameat(stageFd, name, parentFd, leaf); err != nil {
		if errors.Is(err, unix.EISDIR) {
			return errIsDir
		}
		return &os.LinkError{Op: "rename", Old: name, New: leaf, Err: err}
	}
	name = "" // published: nothing of this call's is left to remove
	// The rename moved a name between two directories; both must reach the disk
	// for the edit to survive a host crash (and for no staged name to reappear).
	// The edit is published by now, so a failure here is reported as such rather
	// than as a failed edit (errPublishedNotDurable).
	if err := errors.Join(syncEditDir(parentFd), syncEditDir(stageFd)); err != nil {
		return fmt.Errorf("%w: %w", errPublishedNotDurable, err)
	}
	return nil
}

// errPublishedNotDurable marks an edit that atomicWriteAt published but whose
// directory fsync failed: readers see the new content, but whether it survives a
// host crash is unknown. handleEditFile answers it as a success with a WARN.
var errPublishedNotDurable = errors.New("published, but syncing its directories failed")

// syncEditDir fsyncs a directory an edit's rename changed; a variable so a test
// can fail it.
var syncEditDir = unix.Fsync

// editStagePrefix starts the name an edit's file has in the scratch root between
// being written and being published (atomicWriteAt). Server-id scratch dirs never
// start with a dot, and ReclaimEditStaging removes what a crash left under it.
const editStagePrefix = ".edit-"

// editOpenUnnamed creates a file with no name on the filesystem of the directory
// behind dirFd; replaced to stand in for a filesystem that has no such files.
var editOpenUnnamed = func(dirFd int) (int, error) {
	return nofollow.OpenAt(dirFd, ".", unix.O_TMPFILE|unix.O_WRONLY|unix.O_CLOEXEC, 0o640)
}

// unnamedFilesUnsupported reports whether err is a filesystem (EOPNOTSUPP) or a
// kernel from before O_TMPFILE (EISDIR) declining to create a file with no name.
func unnamedFilesUnsupported(err error) bool {
	return errors.Is(err, unix.EOPNOTSUPP) || errors.Is(err, unix.EISDIR)
}

// editTempSuffix draws the random part of one staged name. It is a variable so a
// test can predict the name, plant something at it, or act at the moment a name
// is drawn; production never reassigns it.
var editTempSuffix = func() string { return strconv.FormatUint(rand.Uint64(), 36) }

// stageEditName calls place with a fresh staged name until place does not report
// the name taken (EEXIST), and returns the name place succeeded with. A name can
// only be taken by another edit or a crashed one's leftover; nothing else writes
// there. On failure it returns no name, so the caller never removes an entry that
// is not its own.
func stageEditName(place func(name string) error) (string, error) {
	var err error
	for range 16 {
		name := editStagePrefix + editTempSuffix()
		if err = place(name); err == nil {
			return name, nil
		}
		if !errors.Is(err, unix.EEXIST) {
			break
		}
	}
	return "", err
}

// createEditStage creates an edit's file under a staged name in the directory
// behind stageFd, for a filesystem without unnamed files, and returns the name and
// the open descriptor. O_EXCL makes the create fail on any existing entry and
// O_NOFOLLOW keeps it from resolving a link, so the file written is always one
// this call created.
func createEditStage(stageFd int) (string, int, error) {
	fd := -1
	name, err := stageEditName(func(n string) error {
		var err error
		fd, err = nofollow.OpenAt(stageFd, n,
			unix.O_WRONLY|unix.O_CREAT|unix.O_EXCL|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0o640)
		return err
	})
	return name, fd, err
}

// ReclaimEditStaging removes the staged files a crashed edit left in scratchDir
// (atomicWriteAt): a Worker death between naming an edit's file and publishing it
// strands one. It runs once at boot, before the session exists, so no edit is in
// flight and every staged name is a leftover. Only non-directory entries of the
// scratch root carrying editStagePrefix are touched; the scratch root is not the
// servers', so none of them is a server's file, and no working set is entered.
// Best-effort: an unreadable root or a failed removal is ignored and retried at
// the next boot.
func ReclaimEditStaging(scratchDir string) {
	entries, err := os.ReadDir(scratchDir)
	if err != nil {
		return
	}
	for _, e := range entries {
		if !e.IsDir() && strings.HasPrefix(e.Name(), editStagePrefix) {
			_ = os.Remove(filepath.Join(scratchDir, e.Name()))
		}
	}
}

// refuseExistingLeaf rejects an existing symlink or directory at leaf relative to
// parentFd, so the atomic rename never silently replaces a symlink (the escape
// vector) and never targets a directory.
func refuseExistingLeaf(parentFd int, leaf string) error {
	var st unix.Stat_t
	if err := unix.Fstatat(parentFd, leaf, &st, unix.AT_SYMLINK_NOFOLLOW); err != nil {
		if errors.Is(err, unix.ENOENT) {
			return nil
		}
		return err
	}
	switch st.Mode & unix.S_IFMT {
	case unix.S_IFLNK:
		return unix.ELOOP
	case unix.S_IFDIR:
		return errIsDir
	}
	return nil
}

// controlTargetFor returns the execution driver and Minecraft version recorded
// for serverID's running instance (its StartServer command's Driver and
// MinecraftVersion), so the RCON dial host can be resolved per driver and the
// RCON password read in the charset of that version (issue #3116). Both are
// empty for a server that is not running, in which case the caller resolves the
// loopback host — but every caller first confirms the server is running, so the
// recorded command is present.
func (m *Manager) controlTargetFor(serverID string) (driver, mcVersion string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	start := m.startCmds[serverID]
	return start.Driver, start.MinecraftVersion
}

// reservationLeg is what the command holding a reservation is doing to the
// server, for ResyncStatus to report when nothing else names the id (issue #3302).
type reservationLeg int

const (
	// legNone: a hydrate, a stopped-id snapshot or the scratch reclaim, which
	// change no lifecycle state; the resync reports nothing for them.
	legNone reservationLeg = iota
	// legStarting: a start, or a restart's relaunch, until the instance registers.
	legStarting
	// legStopping: a stop, or a restart's stop leg, until termination is confirmed.
	legStopping
)

// reservation is one id's claim by an in-flight command (Manager.reserved).
type reservation struct {
	leg reservationLeg
	// inst is the instance a legStopping reservation is stopping, nil for the
	// other legs. Its terminal state, once reached, is what ResyncStatus reports
	// in place of the leg (issue #3587).
	inst execution.Instance
	// reported is set when ResyncStatus reported leg for the id. A launch that then
	// ends without registering an instance owes the API the `stopped` that
	// replaces it (releaseFailedLaunch).
	reported bool
}

// reserve claims serverID for an in-flight mutating lifecycle command (issue
// #780), recording leg as what that command is doing (issue #3302). It atomically
// rejects — under the same mu held for the running/orphan
// checks, so there is no check-then-act gap — when the id is already running, has
// a failed-stop orphan pending, or already carries a reservation, and otherwise
// marks it reserved. ok reports whether the claim was taken; on a rejection, code
// classifies the failure (CommandErrorInvalidState for the one SETTLED state this
// gate sees, "already running"; CommandErrorBusy for the two unsettled ones, the
// reservation race of issue #824 and the pending orphan of issue #2476) and msg is
// the precondition message the caller fails with. It must be paired with release
// on every exit path.
func (m *Manager) reserve(serverID string, leg reservationLeg) (ok bool, code session.CommandErrorCode, msg string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if _, running := m.instances[serverID]; running {
		return false, session.CommandErrorInvalidState, "instancemanager: server already running"
	}
	if _, orphaned := m.orphans[serverID]; orphaned {
		// A prior stop could not confirm termination: the process/container may
		// still be lingering. Starting/hydrating now would double-instance over it,
		// so the command is refused (issue #251) — but as BUSY, not INVALID_STATE
		// (issue #2476). Since issue #2475 the orphan is never a settled state: a
		// converger is probing the process, retrying the stop while it is alive and
		// retiring the record once it is confirmed gone, so THIS command succeeds on
		// a later retry. That is exactly the BUSY contract (issue #824) — outcome not
		// yet known, retry rather than converge.
		//
		// INVALID_STATE here was the #2467 wedge: reserve() cannot tell an orphan
		// whose process is alive from one already dead, yet it answered the same code
		// the API reads as "already running" on a start, so a dead orphan's refusal
		// manufactured observed=running on a server that was down. The verbs that
		// check m.orphans directly — restart / console / tunnel dial / Bedrock tunnel
		// open — keep INVALID_STATE on purpose: they are refused for what the state
		// IS and will never be executed later, so BUSY would promise a success that
		// never comes.
		return false, session.CommandErrorBusy, orphanPendingMsg
	}
	if _, held := m.reserved[serverID]; held {
		// A re-issued duplicate arriving while the original is still in flight after
		// a stream reconnect (issue #780): reject it as BUSY rather than overlap the
		// original. The original's outcome is unknown, so the API must NOT converge
		// observed=running on this — it keeps the assignment and retries (issue #824).
		return false, session.CommandErrorBusy, "instancemanager: a lifecycle command is already in flight for this server"
	}
	m.reserved[serverID] = reservation{leg: leg}
	return true, 0, ""
}

// defaultWorkingSetLockWait is how long a command waits for a working-set lock
// before it gives up (issue #3371). The lock is held for one pass over a working
// set or one small file write, so a healthy wait is far shorter; the bound is for a
// walk over a huge or stalled tree: whatever the walk does, the command gives its
// lane and its command slot back within it.
//
// It is NOT aligned with the API's command budget, and cannot be: that budget
// (control.command_timeout_seconds, 30 s by default, configurable) starts at
// dispatch, while this wait starts only once the command has its lane and slot and
// has resolved the target's directory, and the Worker is handed the session's
// context, not the dispatch deadline. 20 s sits below the default budget, so an
// unqueued edit under the default usually gets the Worker's own answer; a queued
// one, or a shorter budget, can time out at the API first — and that edit still
// publishes if the lock frees within this wait.
const defaultWorkingSetLockWait = 20 * time.Second

// lockWorkingSet takes serverID's working-set lock for a command and returns the
// call that releases it. It waits for a held lock no longer than ctx lives or
// workingSetLockWait lasts, and then returns the context's error: the caller
// must not write.
func (m *Manager) lockWorkingSet(ctx context.Context, serverID string) (unlock func(), err error) {
	lock := m.workingSetLock(serverID)
	if lock.TryLock() {
		return lock.Unlock, nil
	}
	if hook := m.workingSetLockContended; hook != nil {
		hook(serverID)
	}
	ctx, cancel := context.WithTimeout(ctx, m.workingSetLockWait)
	defer cancel()
	if err := lock.Lock(ctx); err != nil {
		return nil, err
	}
	return lock.Unlock, nil
}

// workingSetLock returns serverID's working-set lock (see workingSetLocks).
func (m *Manager) workingSetLock(serverID string) *execution.WorkingSetLock {
	m.mu.Lock()
	defer m.mu.Unlock()
	lock, ok := m.workingSetLocks[serverID]
	if !ok {
		lock = execution.NewWorkingSetLock()
		m.workingSetLocks[serverID] = lock
	}
	return lock
}

// release drops serverID's in-flight reservation so a later command (a retry
// after a failure, or the next lifecycle op) can claim it again (issue #780).
func (m *Manager) release(serverID string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.reserved, serverID)
}

// untrackedBusy asks every driver that can leave a server's process running
// where no instance tracks it (execution.LeftoverGuard) whether one of serverID's
// may be running against its working set (issue #3672). Its error is that
// driver's answer, nil when none may be. Hydrate and snapshot commands name no
// driver, so every one is asked. The caller holds serverID's reservation and
// tracks no instance of it; a running server's paths do not call it, so they pay
// no daemon round-trip.
func (m *Manager) untrackedBusy(ctx context.Context, serverID string) error {
	for _, d := range m.drivers {
		if g, ok := d.(execution.LeftoverGuard); ok {
			if err := g.Busy(ctx, serverID); err != nil {
				return err
			}
		}
	}
	return nil
}

// endLeftovers first has every LeftoverGuard driver end what it left running for
// serverID, as the server's next start would: a graceful stop watching
// workingDir, then a removal (issue #3672). It then answers as untrackedBusy. A
// command that is a precondition of that start, the hydrate, uses it rather than
// untrackedBusy alone: a refusal there would hold back the start that ends the
// leftover. So does a stop's final snapshot (issue #4053): no start follows it, so
// a refusal there would leave the leftover running and the snapshot refused.
func (m *Manager) endLeftovers(ctx context.Context, serverID, workingDir string) error {
	for _, d := range m.drivers {
		if g, ok := d.(execution.LeftoverGuard); ok {
			if err := g.EndLeftovers(ctx, serverID, workingDir); err != nil {
				return err
			}
		}
	}
	return m.untrackedBusy(ctx, serverID)
}

// untrackedRefusalMsg is the UNAVAILABLE refusal of a command that would touch
// the working set while a container no instance tracks may be running against it
// (issues #3672, #3678). Every LeftoverGuard error is that case: the guard fails
// closed on daemon or leftover trouble, and never on another command holding the
// id, which reserve() refuses BUSY before the guard is asked.
const untrackedRefusalMsg = "instancemanager: %s refused: a container of the server the Worker does not track may be running against the working set: %v"

// workingSetTornMsg is the WORKING_SET_TORN refusal of a hydrate or a launch
// (issue #3204). It names the working dir and the runbook an operator follows.
const workingSetTornMsg = "instancemanager: %s refused: the working set in %s is torn (a region check of it " +
	"at rest found a corrupt region file); it may hold the only copy of the world, so the Worker neither " +
	"launches it nor replaces it until an operator has recovered it (STORAGE.md Section 4.7)"

// refuseKnownTorn refuses a hydrate or a launch WORKING_SET_TORN when workingDir
// carries a torn verdict (issue #3204): an earlier check of the set at rest found it
// torn, and only an operator removes the verdict.
func (m *Manager) refuseKnownTorn(cmd session.Command, workingDir, verb string) (session.CommandResult, bool) {
	if !tornVerdictPresent(workingDir) {
		return session.CommandResult{}, false
	}
	m.logger.Warn(verb+" refused: the working set carries a torn verdict (STORAGE.md Section 4.7)",
		"server_id", cmd.ServerID, "working_dir", workingDir,
		"recorded_generation", recordedGeneration(m.genKey, workingDir, cmd.ServerID, m.logger))
	return fail(cmd.CommandID, session.CommandErrorWorkingSetTorn, fmt.Sprintf(workingSetTornMsg, verb, workingDir)), true
}

// refuseFoundTorn checks a working set at rest, and refuses a hydrate or a launch
// WORKING_SET_TORN when the check finds a corrupt region file (issue #3204). The
// caller has ended what the driver left running for the server (endLeftovers), so the
// tear is a fact about the world, and it is recorded (recordTorn). A check that fails
// refuses nothing: it is best effort, as the snapshot's is, and it is logged.
func (m *Manager) refuseFoundTorn(ctx context.Context, cmd session.Command, workingDir, verb string) (session.CommandResult, bool) {
	report, err := m.regions.CheckWorkingSet(ctx, workingDir)
	if err != nil {
		m.logger.Warn(verb+" region check failed; proceeding without it",
			"server_id", cmd.ServerID, "working_dir", workingDir, "error", err)
		return session.CommandResult{}, false
	}
	if report.Healthy() {
		return session.CommandResult{}, false
	}
	m.recordTorn(ctx, cmd.ServerID, workingDir, report)
	return fail(cmd.CommandID, session.CommandErrorWorkingSetTorn, fmt.Sprintf(workingSetTornMsg, verb, workingDir)), true
}

// recordTorn writes the torn verdict of serverID's working set at rest, which a check
// found torn (issue #3204), and logs it with the recorded generation and the first
// corrupt file, which a recovery needs (STORAGE.md Section 4.7). It holds the
// working-set lock across the write, since the write publishes a name by a rename
// (workingSetLocks). A verdict it cannot write is logged; the caller refuses all the
// same, and the next check of the set finds the tear again.
func (m *Manager) recordTorn(ctx context.Context, serverID, workingDir string, report regioncheck.Report) {
	first := report.Corrupt[0]
	attrs := []any{"server_id", serverID, "working_dir", workingDir,
		"recorded_generation", recordedGeneration(m.genKey, workingDir, serverID, m.logger),
		"corrupt", len(report.Corrupt), "scanned", report.Scanned,
		"example", filepath.Base(first.Path), "reason", first.Reason.String()}
	unlock, err := m.lockWorkingSet(ctx, serverID)
	if err == nil {
		err = writeTornVerdict(workingDir, m.markerTempSuffix)
		unlock()
	}
	if err != nil {
		m.logger.Warn("working set has a corrupt region, but its torn verdict could not be written",
			append(attrs, "error", err)...)
		return
	}
	m.logger.Warn("working set has a corrupt region; recorded it torn: the Worker neither launches it "+
		"nor hydrates over it until an operator recovers it (STORAGE.md Section 4.7)", attrs...)
}

// releaseFailedLaunch releases the reservation of a launch that ended without
// registering an instance: refused, failed, cancelled or past its deadline. When a
// resync reported the launch `starting` (issue #3302), it first reports the server
// `stopped`, or `crashed` while a container may have been left running (below).
// Nothing else would
// correct that report. The failed launch emits no status of its own, its command
// result goes to the session the command arrived on, which is the one that dropped,
// and a restart's own `stopped` from its stop leg went out before the resync. The
// API row would sit at (running, starting) for good, which the reconciler never
// selects; at `stopped` it redispatches the start under its usual rules.
//
// A launch no resync reported says nothing, as before: the API settles it from the
// command result, and a status beside that result would overwrite the row's
// observed state (a `crashed` the operator is restarting, say) in a race with the
// API's own compensation.
//
// The report goes out while the id is still reserved, so a replacement command,
// which cannot claim the id until the release below, enqueues its events after it.
// The reservation is first marked leg-less under mu, so a resync that comes later
// reports nothing for the id instead of `starting` again.
//
// `stopped` holds only if no process was left behind, and a start the daemon did
// not answer may have left its container running (issue #3672). So the report
// first asks the driver (untrackedBusy), on a context the launch's own
// cancellation does not end, since a cancelled launch is one of the cases here.
// While a container may be running it reports `crashed` with the driver's answer
// as its detail: the start did fail, and the reconciler redispatches a crashed
// server's start as it does a stopped one's, under its crash backoff. That start
// is what ends the leftover. A failed launch no resync reported asks nothing.
func (m *Manager) releaseFailedLaunch(ctx context.Context, serverID string) {
	m.mu.Lock()
	reported := m.reserved[serverID].reported
	m.reserved[serverID] = reservation{leg: legNone}
	m.mu.Unlock()
	if reported {
		ev := session.StatusEvent{ServerID: serverID, State: execution.StateStopped.String()}
		if err := m.untrackedBusy(context.WithoutCancel(ctx), serverID); err != nil {
			ev.State = execution.StateCrashed.String()
			ev.Detail = fmt.Sprintf("the start failed, and a container of the server may still be running: %v", err)
		}
		m.sendStatus(ev)
	}
	m.release(serverID)
}

// restoreRunning reverses a takeRunningReserve: it puts the instance and its
// start spec back into the tracked maps and clears the reservation, so the
// still-running process remains reachable. Used when post-eviction validation
// fails (e.g. driver no longer offered) and the process must stay tracked.
func (m *Manager) restoreRunning(serverID string, inst execution.Instance, start session.Command) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.instances[serverID] = inst
	m.startCmds[serverID] = start
	delete(m.reserved, serverID)
}

// pump forwards an instance's status events onto the merged stream, mapping the
// domain state to its wire name. It also forgets a crashed instance so the server
// id can be started again. It exits when the instance closes its event channel —
// or when the manager is closed (issue #2777), because a server that is still
// running when the Worker goes down never closes it — closing done either way to
// release the log/metrics pumps for the same instance.
//
// It forwards an event only while inst may still report for the id (forwarding):
// once a handoff supersedes inst, or once it has forwarded its terminal state,
// what it still reads is dropped (forwardStatus).
func (m *Manager) pump(serverID string, inst execution.Instance, done chan struct{}) {
	defer close(done)
	defer m.endForwarding(inst)
	events := inst.Events()
	for {
		select {
		case ev, ok := <-events:
			if !ok {
				// The instance closed its stream: it reached a terminal state on its
				// own. If it was recorded as a failed-stop orphan (issue #251), forget
				// the record so a later stop for the id is a genuinely unknown server,
				// not a lingering retry target.
				m.forgetOrphanIf(serverID, inst)
				return
			}
			if hook := m.beforePumpForward; hook != nil {
				hook(inst, ev)
			}
			m.forwardStatus(serverID, inst, ev)
		case <-m.shutdown.Done():
			// Close. A status the instance has already queued is DROPPED: nothing
			// drains the merged stream by then (Close runs after the session runner
			// returns, main.go), so forwarding it would only move it into a channel
			// no one reads — which is what happened before, one process exit later.
			// The orphan record is left alone on this path: the instance has NOT
			// exited, and retiring its record would claim a fate the Worker never
			// observed.
			return
		}
	}
}

// forwardStatus queues one of inst's events, unless inst no longer forwards
// (issue #3597). The check and the queueing share one statusMu section, which a
// handoff holds to supersede inst, so the event is either queued before the
// handoff, and therefore before the events of whatever took the id over, or
// dropped. A dropped event is never the only report of the instance's end: the
// handoff queued its terminal when the pump still owed it. A terminal state ends
// the forwarding, as it ends the instance's stream.
//
// A crash is itself a handoff: it releases serverID if inst still holds it, and a
// replacement can claim the id at once. So the release shares the section, under
// mu as well, and the crash is queued ahead of whatever the replacement reports.
//
// A crash that releases the id also closes the server's Bedrock relay tunnel
// (issue #3729), as a confirmed stop does in attemptStop: the API's
// CloseBedrockTunnel for the crash is lost if the session drops first, and
// nothing re-sends it. Only the release closes it: a crash that comes after a
// stop or restart took inst over leaves the tunnel to that stop, and to the
// relaunch that may have reopened it since. The close stays under mu, and an
// OpenBedrockTunnel runs its running check and its Open in one mu section, so
// an Open that comes before the release is closed by it, and one that comes
// after sees the release, or opens for a replacement only after the close.
func (m *Manager) forwardStatus(serverID string, inst execution.Instance, ev execution.StatusEvent) {
	crashed := ev.State == execution.StateCrashed
	if crashed {
		m.mu.Lock()
		defer m.mu.Unlock()
		if m.forgetIfLocked(serverID, inst) && m.bedrock != nil {
			m.bedrock.Close(serverID)
		}
	}
	m.statusMu.Lock()
	defer m.statusMu.Unlock()
	if hook := m.beforeCrashReport; crashed && hook != nil {
		hook(serverID)
	}
	if _, ok := m.forwarding[inst]; !ok {
		return
	}
	if ev.State == execution.StateStopped || crashed {
		delete(m.forwarding, inst)
	}
	m.queueStatusLocked(wireStatus(ev))
}

// wireStatus maps one of an instance's events to its wire form.
func wireStatus(ev execution.StatusEvent) session.StatusEvent {
	return session.StatusEvent{
		ServerID: ev.ServerID, State: ev.State.String(), Detail: ev.Detail,
		CrashReason: ev.CrashReason.String(),
	}
}

// terminalReport is the report a handoff that superseded inst queues in its
// pump's place (issue #3597), and the one ResyncStatus makes for inst (issue
// #3621): inst's own terminal event, its Detail and CrashReason included, or
// fallback when inst has none, because it has not ended.
func terminalReport(inst execution.Instance, fallback session.StatusEvent) session.StatusEvent {
	if ev, ok := inst.Terminal(); ok {
		return wireStatus(ev)
	}
	return fallback
}

// supersedeLocked ends inst's forwarding at a handoff of its id (issue #3597):
// a stop that confirmed inst's termination, or the orphan converger's retirement
// of its record. From here the id belongs to whatever comes next, and the events
// inst's pump still holds are dropped instead of being queued after that. It
// reports whether the pump had yet to forward inst's terminal, which the caller
// then owes the API in its place. The caller holds statusMu.
func (m *Manager) supersedeLocked(inst execution.Instance) bool {
	_, owed := m.forwarding[inst]
	delete(m.forwarding, inst)
	return owed
}

// endForwarding drops inst from forwarding once its pump is gone, or was never
// started.
func (m *Manager) endForwarding(inst execution.Instance) {
	m.statusMu.Lock()
	defer m.statusMu.Unlock()
	delete(m.forwarding, inst)
}

// forgetOrphanIf removes serverID's failed-stop orphan record only if it is still
// the given inst, so it does not clear a record belonging to a different instance
// (issue #251). It reports whether it removed anything: the pump ignores that (it
// is retiring a record that may not exist), while the converger, through
// forgetOrphanLocked, emits the terminal report only when its call is the one
// that actually retired the record (issue #2475).
func (m *Manager) forgetOrphanIf(serverID string, inst execution.Instance) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.forgetOrphanLocked(serverID, inst)
}

// forgetOrphanLocked is forgetOrphanIf for a caller that holds mu.
func (m *Manager) forgetOrphanLocked(serverID string, inst execution.Instance) bool {
	if e, ok := m.orphans[serverID]; ok && e.inst == inst {
		delete(m.orphans, serverID)
		// The process is gone, so a save-off left outstanding on it has nobody
		// left to restore it for (issue #3485).
		m.clearPendingSaveOnLocked(serverID)
		return true
	}
	return false
}

// ResyncStatus re-emits a StatusChange for every instance the manager still
// holds, so a control-plane (re-)register moves those servers out of the API's
// post-restart observed=unknown state within seconds instead of waiting out the
// reconciler grace window (issue #985). The instance manager persists across
// control-plane reconnects, so its instances map still names the live servers;
// re-emitting their current Status() reflects reality (running/starting/etc.).
// On a fresh process both maps are empty (the orphan sweep removed leftovers and
// no instances are re-created).
//
// Failed-stop orphans are reported too, as `unknown` (issue #2468 item 3): they
// have been evicted from instances, so a resync that snapshotted only that map
// left the reconnected API's row asserting a staler state as fact about a process
// this Worker could not confirm dead. `unknown` is the honest answer and the one
// the API's #1599 arm already redispatches a stop for. The two maps are disjoint —
// an instance is evicted before its orphan record is written — so no id is
// reported twice.
//
// An id held only by a reservation is reported at the leg of the command holding
// it (issue #3302): `stopping` for a stop or a restart's stop leg, `starting` for
// a start or a restart's relaunch before the instance registers, and nothing for
// the reservations that change no lifecycle state (reservationLeg). Without it, a
// session interruption mid-stop left the row at the `unknown` the disconnect
// wrote until the stop's terminal report, where the reconciler cannot recognise a
// restart's stop leg and redispatches a start the reservation refuses BUSY. A
// reserved id is never also an instance (the take evicts and the launch hands
// off under one mu); one that is also an orphan, which an orphan's retry stop
// holds, is reported `unknown` as above and not at the leg: whether that process
// is gone is what the Worker cannot say, and the retry being in flight does not
// change that. A reported `starting` whose launch then ends without an instance is
// corrected to `stopped` (releaseFailedLaunch).
//
// The servers whose containers the boot's orphan sweep removed are reported
// `stopped` on the first resync and never again (issues #3486, #3514). That
// sweep runs before the first registration and its removals are never reported
// otherwise, so without this the API row of an exited container a handed-off
// stop left behind sat at `unknown`, and that of a running orphan the sweep
// stopped at `running`, until the reconciler's slow path. A swept id that now has
// a live instance, an orphan record or a reservation is skipped: what the Worker
// holds for it says more than the sweep did. The session resyncs only after a
// registration the API acknowledged, so a session that drops before that keeps
// the report for the next one. From the resync on, the report is an ordinary
// status event: one still queued when the session drops goes out on the next.
//
// Each report is queued in the same critical section, under mu and statusMu,
// that reads it (issue #3587). The API stamps a report on receipt, so one queued
// after a newer event for its id would overwrite that event with an older state,
// which is what the snapshot taken under mu and sent after unlocking did. Under
// mu, no command can change what is read until the reports are queued, and every
// event such a change causes is queued after them: the pump forwards a stop's
// terminal only after the stop has evicted the instance, and releaseFailedLaunch
// and the orphan converger send theirs only after they have changed the record
// under mu. Under statusMu, a pump cannot queue an instance's event between the
// read of that instance's state and the report of it.
//
// The one event that leaves the record behind is the instance's own terminal: a
// stopped orphan, or a stop leg's instance, has it on the stream before the stop
// or the pump retires the record. Such an id is reported at that terminal
// instead of `unknown` or `stopping`, which would overwrite it.
//
// An instance that has ended, whichever map holds it, is reported with its own
// terminal event, a crash's Detail and CrashReason included (terminalReport,
// issue #3621), never a bare state. A reconnected API would otherwise receive a
// crash nobody can explain, and on a full sink the report coalesces into the
// server's pending slot, over the classified crash the pump may have parked there.
func (m *Manager) ResyncStatus() {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.statusMu.Lock()
	defer m.statusMu.Unlock()
	report := func(ev session.StatusEvent) {
		if hook := m.beforeResyncReport; hook != nil {
			hook(ev.ServerID)
		}
		m.queueStatusLocked(ev)
	}
	at := func(serverID, state string) session.StatusEvent {
		return session.StatusEvent{ServerID: serverID, State: state}
	}
	for serverID, inst := range m.instances {
		report(terminalReport(inst, at(serverID, inst.Status().String())))
	}
	for serverID, e := range m.orphans {
		report(terminalReport(e.inst, at(serverID, orphanUnknownState)))
	}
	for serverID, r := range m.reserved {
		if _, orphan := m.orphans[serverID]; orphan {
			continue
		}
		var ev session.StatusEvent
		switch r.leg {
		case legStarting:
			ev = at(serverID, execution.StateStarting.String())
		case legStopping:
			ev = terminalReport(r.inst, at(serverID, execution.StateStopping.String()))
		default:
			continue
		}
		r.reported = true
		m.reserved[serverID] = r
		report(ev)
	}
	for _, serverID := range m.bootSwept {
		_, live := m.instances[serverID]
		_, orphan := m.orphans[serverID]
		_, reserved := m.reserved[serverID]
		if live || orphan || reserved {
			continue
		}
		report(at(serverID, execution.StateStopped.String()))
	}
	m.bootSwept = nil
}

// sendStatus forwards a status event with latest-state-wins coalescing under
// backpressure (issue #96); see queueStatusLocked.
func (m *Manager) sendStatus(ev session.StatusEvent) {
	m.statusMu.Lock()
	defer m.statusMu.Unlock()
	m.queueStatusLocked(ev)
}

// queueStatusLocked queues a status event; the caller holds statusMu. It never
// blocks. The fast path is a non-blocking send onto events, which preserves
// order and every transition while the sink has room. When the
// sink is full, the event is parked in the per-server pending slot (replacing any
// older pending status for that server) and the dispatcher is woken to deliver it
// once the sink drains. While a server is being routed through the dispatcher
// (coalescing), every event for it goes through the slot so a fast-path send can
// never overtake an in-flight dispatch: per-server ordering is preserved and only
// superseded intermediate states are skipped.
func (m *Manager) queueStatusLocked(ev session.StatusEvent) {
	if m.coalescing[ev.ServerID] {
		m.pendingStatus[ev.ServerID] = ev
		return
	}
	select {
	case m.events <- ev:
		return
	default:
	}
	m.coalescing[ev.ServerID] = true
	m.pendingStatus[ev.ServerID] = ev
	m.dirtyStatus = append(m.dirtyStatus, ev.ServerID)
	select {
	case m.statusNotify <- struct{}{}:
	default:
	}
}

// statusDispatcher drains coalesced status events onto the events sink, one
// server at a time in arrival order, using blocking sends so backpressure is
// absorbed (not dropped). It runs for the Manager's lifetime and ends with Close
// (issue #2777): statusNotify is never closed, so before that it simply parked
// forever on a quiet sink, one leaked goroutine per manager ever built.
//
// It observes the shutdown on BOTH waits, and the send is the one that matters:
// Close runs after the session runner has returned (main.go), so nothing drains
// events any more, and a dispatcher watching the shutdown only between events
// would hold Close forever on a full sink. Whatever is parked in pendingStatus
// at that moment is DROPPED — the same fate it had when the process exited under
// this goroutine, and the coalescing contract is about converging observed_state
// for a session that is still there to read it.
func (m *Manager) statusDispatcher() {
	for {
		select {
		case <-m.statusNotify:
		case <-m.shutdown.Done():
			return
		}
		for {
			m.statusMu.Lock()
			if len(m.dirtyStatus) == 0 {
				m.statusMu.Unlock()
				break
			}
			serverID := m.dirtyStatus[0]
			m.dirtyStatus = m.dirtyStatus[1:]
			ev := m.pendingStatus[serverID]
			delete(m.pendingStatus, serverID)
			m.statusMu.Unlock()

			select {
			case m.events <- ev:
			case <-m.shutdown.Done():
				return
			}

			m.statusMu.Lock()
			if _, ok := m.pendingStatus[serverID]; ok {
				// A newer status arrived while we were sending; keep coalescing
				// and requeue so the latest is delivered after this one, in order.
				m.dirtyStatus = append(m.dirtyStatus, serverID)
			} else {
				delete(m.coalescing, serverID)
			}
			m.statusMu.Unlock()
		}
	}
}

// logPump forwards an instance's captured log lines onto the merged log stream
// (FR-MON-2). It exits when the instance closes its log channel (terminal
// state). Under sink backpressure it drops the line: logs are a stream, not
// state, so they keep the lossy posture (unlike status, which coalesces; issue
// #96). The per-instance LogPump already bounds and marks drops at the capture
// edge. Drops here are counted silently and reported as one aggregated summary
// per congestion episode — when a line next gets through, or when the stream
// ends — instead of one WARN per dropped line, which flooded the worker's own
// log for the whole length of a control-plane outage (issue #1716). The counter
// is goroutine-local: one pump goroutine runs per server, so no locking is
// needed.
//
// Like the status pump it also ends on the manager's shutdown (issue #2777): a
// server still running when the Worker goes down never closes its log stream.
// Lines still queued in it are DROPPED, which is the posture this pump already
// has for a congested sink, and by then nothing drains the merged stream anyway.
func (m *Manager) logPump(serverID string, src execution.LogSource) {
	dropped := 0
	logs := src.Logs()
loop:
	for {
		select {
		case ev, ok := <-logs:
			if !ok {
				break loop
			}
			select {
			case m.logs <- session.LogEvent{ServerID: ev.ServerID, Line: ev.Line, Stream: mapLogStream(ev.Stream)}:
				if dropped > 0 {
					m.reportDroppedLogs(serverID, dropped)
					dropped = 0
				}
			default:
				dropped++
			}
		case <-m.shutdown.Done():
			break loop
		}
	}
	if dropped > 0 {
		m.reportDroppedLogs(serverID, dropped)
	}
}

// reportDroppedLogs emits the aggregated summary for one sink-congestion
// episode: a single WARN on the worker's own logger (operator observability)
// and, best-effort, an in-band marker on the merged stream so downstream log
// viewers learn about the gap — mirroring the per-instance LogPump's
// dropped-count marker (execution/logpump.go). The marker send never blocks
// and never displaces a real line: it is only attempted after a real line got
// through (or the stream ended), and is skipped when the sink is still full —
// the WARN already carries the count.
func (m *Manager) reportDroppedLogs(serverID string, dropped int) {
	m.logger.Warn("dropped log lines; sink full", "server_id", serverID, "count", dropped)
	select {
	case m.logs <- session.LogEvent{
		ServerID: serverID,
		Line:     fmt.Sprintf("[mcsd] dropped %d earlier log line(s); control-plane log stream backlogged", dropped),
		Stream:   session.LogStreamStderr,
	}:
	default:
	}
}

// metricsPump samples the instance on the configured interval and forwards a
// Metrics event per tick until the instance terminates (done closed). When the
// instance is not a StatsSource, or a sample errors, it emits an up-only sample
// (server id with zero stats) so the API still learns the server is running
// (FR-MON-3). A full sink drops the sample: metrics are a stream, not state, so
// they keep the lossy posture (unlike status, which coalesces; issue #96).
// Drops are counted silently and reported as one aggregated WARN per congestion
// episode — when a sample next gets through, or when the pump exits — mirroring
// logPump (issues #1716, #1783). The counter is goroutine-local: one pump
// goroutine runs per server, so no locking is needed.
func (m *Manager) metricsPump(serverID string, inst execution.Instance, done chan struct{}) {
	stats, _ := inst.(execution.StatsSource)

	// Bound every Sample by a context cancelled when the instance tears down (done
	// closes) or when the manager is closed, so a hung Engine stats call does not
	// leak this goroutine past stop/crash and cannot hold Close (issue #2777).
	// Each sample additionally carries a timeout proportionate to the interval so
	// a single slow-but-not-stuck call cannot stall the cadence. The watcher is a
	// manager-owned goroutine too: it parks on done, so Close has to join it to be
	// able to say nothing of the manager's is still running.
	pumpCtx, cancel := context.WithCancel(m.shutdown)
	defer cancel()
	m.goBackground(func() {
		<-done
		cancel()
	})

	dropped := 0
	for {
		// The tick is not taken at teardown, and an unfired one is not waited out:
		// metrics are a periodic stream, not state, so a sample the shutdown lands
		// on is simply never produced — a gap consumers already read as missing
		// points. The shutdown is watched here as well as through done so the
		// cadence (15s in production) can never sit between Close and the exit.
		stop := false
		select {
		case <-done:
			stop = true
		case <-m.shutdown.Done():
			stop = true
		case <-m.clock.After(m.metricsInterval):
		}
		if stop {
			if dropped > 0 {
				m.reportDroppedMetrics(serverID, dropped)
			}
			return
		}

		sample := session.MetricsEvent{ServerID: serverID}
		if stats != nil {
			if s, err := sampleWithTimeout(pumpCtx, stats, m.metricsInterval); err == nil {
				sample.CPUMillis = s.CPUMillis
				sample.MemoryBytes = s.MemoryBytes
				sample.PlayerCount = s.PlayerCount
				sample.PlayerNames = s.PlayerNames
				sample.PlayerNamesKnown = s.PlayerNamesKnown
			} else {
				m.logger.Debug("metrics sample failed; emitting up-only", "server_id", serverID, "error", err)
			}
		}

		select {
		case m.metrics <- sample:
			if dropped > 0 {
				m.reportDroppedMetrics(serverID, dropped)
				dropped = 0
			}
		default:
			dropped++
		}
	}
}

// reportDroppedMetrics emits the aggregated summary for one metrics
// sink-congestion episode: a single WARN with the drop count, the metrics
// counterpart of reportDroppedLogs. Unlike logs, no in-band marker is sent:
// MetricsEvent has no field for a marker, so a marker would have to be a
// fabricated sample, and a gap in a periodic series is already visible to
// consumers as missing points.
func (m *Manager) reportDroppedMetrics(serverID string, dropped int) {
	m.logger.Warn("dropped metrics samples; sink full", "server_id", serverID, "count", dropped)
}

// sampleWithTimeout calls Sample under a context that is cancelled when parent is
// (instance teardown) or when the per-sample timeout elapses, whichever comes
// first. The timeout is the sampling interval: a sample that has not returned by
// the time the next one is due is abandoned so a stuck Engine call cannot wedge
// the cadence.
func sampleWithTimeout(parent context.Context, stats execution.StatsSource, timeout time.Duration) (execution.MetricsSample, error) {
	ctx, cancel := context.WithTimeout(parent, timeout)
	defer cancel()
	return stats.Sample(ctx)
}

// mapLogStream maps a domain log stream onto the session log stream.
func mapLogStream(s execution.LogStream) session.LogStream {
	if s == execution.LogStreamStderr {
		return session.LogStreamStderr
	}
	return session.LogStreamStdout
}

// forgetIfLocked removes serverID's instance only if it is still the given inst,
// so a crash event does not evict a freshly restarted instance. It reports
// whether it removed it. The caller holds mu.
func (m *Manager) forgetIfLocked(serverID string, inst execution.Instance) bool {
	if m.instances[serverID] != inst {
		return false
	}
	delete(m.instances, serverID)
	delete(m.startCmds, serverID)
	return true
}

// launchModeFor maps the command's wire launch-mode name to the execution
// LaunchMode, reporting false for an unrecognized name (issue #305). An empty
// name (an unset field) maps to LaunchModeJar, so a command from an API that
// does not set the field launches exactly as before this field existed.
func launchModeFor(name string) (execution.LaunchMode, bool) {
	switch name {
	case "", "jar":
		return execution.LaunchModeJar, true
	case "forge-argsfile":
		return execution.LaunchModeForgeArgsfile, true
	case "neoforge-argsfile":
		return execution.LaunchModeNeoForgeArgsfile, true
	default:
		return 0, false
	}
}

// startErrorCode classifies a driver Start failure into a CommandResult error
// code. A driver (the container driver) wraps a known operational failure with a
// sanitized execution sentinel so the API can surface a friendlier 409 reason
// than the generic one; any other failure stays internal (issue #225). A
// server.properties the driver refused to read is one such failure (issue
// #3347). So is a backend that did not answer in time, or a leftover container
// the driver could not remove (issue #3673): retryable, but the API backs it off.
func startErrorCode(err error) session.CommandErrorCode {
	switch {
	case errors.Is(err, execution.ErrPortConflict):
		return session.CommandErrorPortConflict
	case errors.Is(err, execution.ErrImageMissing):
		return session.CommandErrorImageMissing
	case errors.Is(err, execution.ErrServerPropertiesUnreadable):
		return session.CommandErrorServerPropertiesUnreadable
	case errors.Is(err, execution.ErrBackendUnavailable):
		return session.CommandErrorUnavailable
	default:
		return session.CommandErrorInternal
	}
}

// serverPropertiesErrorCode classifies the failure of a step that reads the
// server's server.properties before it can act: the RCON open (its
// credentials). The relay tunnel dial reads no file: it dials the game port the
// launch container was published with (issue #4513). A refused file is reported
// with its own code so the user is told to restore a regular one (issue #3347);
// anything else stays internal.
func serverPropertiesErrorCode(err error) session.CommandErrorCode {
	if errors.Is(err, execution.ErrServerPropertiesUnreadable) {
		return session.CommandErrorServerPropertiesUnreadable
	}
	return session.CommandErrorInternal
}

// fail builds a failed CommandResult.
func fail(commandID string, code session.CommandErrorCode, msg string) session.CommandResult {
	return session.CommandResult{
		CommandID:    commandID,
		Success:      false,
		ErrorCode:    code,
		ErrorMessage: msg,
	}
}

// failHydrate builds the CommandErrorTransferFailed result of a hydrate, saying
// whether its swap began (issue #4041).
func failHydrate(commandID string, swapBegan bool, msg string) session.CommandResult {
	res := fail(commandID, session.CommandErrorTransferFailed, msg)
	res.SwapBegan = &swapBegan
	return res
}

// failSnapshot builds the CommandErrorTransferFailed result of a snapshot that
// failed with err. A working set one of its walks refuses by the member-name rule
// is named, as the hydrate names it, so the API answers a backup with it (issue
// #3342).
func failSnapshot(commandID string, err error, msg string) session.CommandResult {
	res := fail(commandID, session.CommandErrorTransferFailed, msg)
	if errors.Is(err, scratchformat.ErrMemberNameRefused) {
		res.TransferFailureReason = session.TransferFailureReasonMemberNameRefused
	}
	return res
}

// failFileAccess builds a CommandErrorFileAccessDenied result carrying the
// specific reason that refines it (issue #548). The API maps the reason to an
// honest problem reason and HTTP status instead of a blanket invalid_path.
func failFileAccess(commandID string, reason session.FileAccessReason, msg string) session.CommandResult {
	return session.CommandResult{
		CommandID:        commandID,
		Success:          false,
		ErrorCode:        session.CommandErrorFileAccessDenied,
		ErrorMessage:     msg,
		FileAccessReason: reason,
	}
}

// ensure the satisfied-interface assertion stays compile-checked.
var _ session.CommandHandler = (*Manager)(nil)
