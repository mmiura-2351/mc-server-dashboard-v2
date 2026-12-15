// Package containerdriver implements the execution.ExecutionDriver Port by
// running a server inside a Docker container (FR-EXE-2, FR-EXE-4). The Docker
// Engine interaction sits behind the narrow dockerAPI seam so unit tests run
// against a fake and no Docker daemon is needed in CI; the real client is a
// hand-rolled HTTP-over-unix-socket adapter (dockerclient.go), keeping the
// dependency tree empty as the RCON client did (docs/dev/DEPENDENCIES.md).
//
// Lifecycle: a successful create+start
// enters StateStarting and is held there until the server logs its startup-
// complete "Done (X.XXXs)! For help" line (by which point RCON is listening),
// then transitions to running; a bounded fallback timeout reports running anyway
// if the marker never appears (issue #345). The container exiting while no Stop
// is in flight is a crash (StateCrashed, FR-SRV-4); an exit during a Stop is a
// clean StateStopped.
//
// Stop semantics (ARCHITECTURE.md Section 5.2): a graceful stop prefers the
// in-band RCON "stop" command (reusing the ServerControl seam), then falls back
// to SIGTERM, then a direct `docker kill`. A forced stop skips the RCON step.
// Each wait lasts while the server's world files keep being written — its
// shutdown save — and escalates after an idle window or at a hard cap (issue
// #3436, stopWatch).
//
// Memory is enforced as a hard container limit: the create path sets the Docker
// host-config Memory and MemorySwap fields from InstanceSpec.MemoryLimitMB
// (MiB→bytes), so the container gets no swap and the kernel OOM-kills a runaway
// server at the container boundary rather than letting it starve the host (issues
// #707, #4819). An unset limit (0) sets no constraint, preserving the prior
// behavior. CPU is a per-server SOFT relative share: the
// create path sets the host-config CpuShares weight proportional to
// InstanceSpec.CPUMillis (1024 shares = 1 core), so a larger allocation wins more
// CPU under contention without any hard quota (NanoCpus is never set) that would
// throttle MC tick latency (issue #724); an unset allocation (0) keeps the fixed
// default weight (issue #518). Disk quotas remain deferred.
package containerdriver

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"maps"
	"math"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/serverproperties"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/javaproperties"
)

// defaultStopTimeout is a stop's idle window (issue #3436): once the server has
// been asked to stop (RCON "stop", then SIGTERM), the driver escalates to the
// next step only after the server's world files have gone this long without a
// write — a server still writing its shutdown save keeps its grace. The startup
// Sweep stops a running orphan by the same rule (issue #3445). It is also the
// grace of the Sweep's fixed `docker stop` for an orphan whose working set it
// cannot find, and the wait for a SIGKILLed container to be confirmed gone.
const defaultStopTimeout = 30 * time.Second

// defaultStopCap bounds how long a graceful stop may keep waiting on a server
// that keeps writing, measured from the moment the escalation starts (after the
// pre-stop flush). It is the stop's hard cap (issue #3436): a vanilla 1.20.1
// shutdown save measured 85-143 s on a host whose synchronous 4 KiB writes take
// ~124 ms (`sync-chunk-writes=true` opens region files O_DSYNC), and 360 s
// leaves 2.5x that. The cap has to fit the API's stop dispatch budget
// (control.stop_timeout_seconds=600) together with the flush, the kill call and
// the kill confirm: defaultFlushTimeout (90) + defaultStopCap (360) +
// stopDeadlineGrace (10) + stopKillCallTimeout (30) + defaultStopTimeout (30) =
// 520 s (MaxStopDuration). A stop that fails adds the manager's 30 s save-on
// restore, 550 s, still 50 s inside it, and the Worker's own shutdown grace in
// compose.yaml covers the same 550 s (instancemanager.CloseBound).
const defaultStopCap = 360 * time.Second

// defaultStopPollInterval is how often a stop's wait fingerprints the world
// (InstanceSpec.WorldProgress): a metadata-only walk of the working set, cheap
// enough to repeat on an I/O-constrained host. A wait never polls less often
// than its idle window allows (stopPollInterval).
const defaultStopPollInterval = 5 * time.Second

// stopKillCallTimeout bounds the docker kill call that ends an escalated stop.
// It is detached from the stop deadline so the kill always reaches the daemon.
const stopKillCallTimeout = 30 * time.Second

// MaxStopDuration is the longest a graceful Stop can take at the defaults the
// Worker runs with (cmd/worker sets none of these timeouts): the pre-stop flush,
// the escalation deadline (stopDeadline), the kill call and the kill confirm. They
// run one after another, each on its own detached context, so they add (issue
// #3436). The Worker's shutdown grace in compose.yaml (instancemanager.CloseBound)
// and the API's control.stop_timeout_seconds are both sized from it.
const MaxStopDuration = defaultFlushTimeout + defaultStopCap + stopDeadlineGrace + stopKillCallTimeout + defaultStopTimeout

// defaultFlushTimeout bounds the pre-stop flush (#1007): the RCON save-off /
// save-all plus the settle-wait that drives the live world's dirty chunks to
// disk before the container is terminated. The manager's settle-wait takes what
// the RCON round trips leave of it, less a 5 s margin (issue #3503). A hung RCON
// peer fails each RCON leg at rcon's 30 s per-leg ceiling (issue #4031), and this
// budget still caps the flush as a whole. The flush runs to completion before the
// stop escalation's own deadline starts (Stop), so this budget is additive to
// stopDeadline rather than carved out of it (issue #2622). Tests shrink it.
const defaultFlushTimeout = 90 * time.Second

// defaultSweepCallMargin is the slack added on top of each Sweep daemon call's
// expected duration to bound it against a wedged daemon (issue #338). The startup
// Sweep runs with context.Background() (cmd/worker), so without a per-call
// deadline a wedged Docker daemon would block worker startup indefinitely. A
// healthy daemon answers each call well inside the deadline, so the bound never
// fires on the success path; it only caps the wedged case. The graceful-stop call
// gets StopTimeout + this margin (the daemon needs the full grace before
// escalating to SIGKILL); the list/remove calls get this margin alone.
const defaultSweepCallMargin = 10 * time.Second

// defaultReadinessTimeout bounds how long the driver holds StateStarting waiting
// for the server's startup-complete log marker before falling back to running
// (issue #345). It is generous enough for a modded server's boot (tens of
// seconds) while never leaving a server stuck in starting when its log format
// omits the marker.
const defaultReadinessTimeout = 5 * time.Minute

// defaultConflictPollInterval and defaultConflictDeadline bound the
// wait-for-name-free loop createContainer runs on a create name conflict: it
// polls every interval until the deadline for the deterministic name to free as
// the async exit-watcher finishes the previous container's teardown (issue #233).
const (
	defaultConflictPollInterval = 250 * time.Millisecond
	defaultConflictDeadline     = 10 * time.Second
)

// waitTransportProbeInterval and waitTransportProbeDeadline bound the re-inspect
// loop supervise runs when docker.Wait returns a TRANSPORT error (a daemon
// restart/blip) rather than a confirmed exit. A transport error does not mean the
// container died, so supervise re-inspects the container to learn its real state
// before deciding a terminal: it polls every interval until the deadline,
// re-attaching a waiter if the container is still running, emitting the terminal
// if it is gone, and emitting nothing if the daemon stays unreachable past the
// deadline so the manager's last authoritative state stands (issue #865). The
// bound mirrors the wedged-daemon posture of the conflict loop (issue #233) and
// the startup Sweep (issue #338): a healthy daemon answers the first probe, so
// this only caps the wedged case. Vars (not consts) so tests can shrink them.
var (
	waitTransportProbeInterval = 250 * time.Millisecond
	waitTransportProbeDeadline = 30 * time.Second
)

// maxInstallRetries is the number of additional attempts after the first Forge
// install failure (3 total attempts). installRetryBackoff is the delay before
// each retry; a var so tests can shrink it.
const maxInstallRetries = 2

var installRetryBackoff = []time.Duration{5 * time.Second, 15 * time.Second}

// defaultImagePullTimeout bounds a lazy base-image pull (issue #904). A pull is
// hundreds of MB and the EngineClient has no http.Client timeout, so the create
// path gives the pull its own generous deadline rather than the create call's
// short budget; a slow first pull of a large tier completes within it on a
// healthy host, and the bound only caps a wedged/never-finishing pull. A var (not
// a const) so a future test can shrink it; none does today.
var defaultImagePullTimeout = 10 * time.Minute

// defaultGameBindIP is the host interface the game port is published on when
// Options.GameBindIP is unset: loopback, preserving the historical behavior.
// rconBindIP is fixed: RCON is a control channel and must not be exposed.
const (
	defaultGameBindIP = "127.0.0.1"
	rconBindIP        = "127.0.0.1"
)

// controlFunc opens an execution.ServerControl (RCON) for a server, used for the
// graceful-stop "stop" command. rconAddr is the host:port to dial RCON at: the
// host loopback (no network) or the container name when a user-defined network
// is configured (issue #218), at the RCON port the server's launch recorded (issue
// #4513): with no network, the host port the daemon published RCON on (issue
// #4746). It returns an error when RCON is unavailable; the driver then falls back
// to SIGTERM.
type controlFunc func(ctx context.Context, spec execution.InstanceSpec, rconAddr string) (execution.ServerControl, error)

// Options tunes the driver.
type Options struct {
	// WorkerID labels every container so a startup sweep can find and remove this
	// Worker's orphaned containers (crash-orphan recovery).
	WorkerID string
	// StopTimeout is a stop's idle window: how long the server's world files may
	// go unwritten before the stop escalates to its next signal (issue #3436). Zero
	// uses defaultStopTimeout.
	StopTimeout time.Duration
	// FlushTimeout bounds the pre-stop flush the caller supplies to Stop. Zero uses
	// defaultFlushTimeout; tests set a short value to keep the suite fast.
	FlushTimeout time.Duration
	// GameBindIP is the host interface the game port is published on. Empty uses
	// defaultGameBindIP (loopback), preserving the historical behavior.
	GameBindIP string
	// Network is the user-defined Docker network MC containers attach to. Empty
	// (the default) keeps the historical behavior: containers run on the default
	// bridge and RCON is published to the host loopback, on a host port the daemon
	// assigns per container (issue #4746). When set, the driver
	// attaches each container to this network, drops the RCON host publication, and
	// dials RCON at the container name over the network (issue #218).
	Network string
	// ConflictPollInterval and ConflictDeadline tune the wait-for-name-free loop
	// createContainer runs on a create name conflict (issue #233). Zero uses the
	// production defaults; tests set short values to keep the suite fast.
	ConflictPollInterval time.Duration
	ConflictDeadline     time.Duration
	// ReadinessTimeout bounds how long the driver holds StateStarting waiting for
	// the server's startup-complete log marker before falling back to running
	// (issue #345). Zero uses defaultReadinessTimeout.
	ReadinessTimeout time.Duration
	// SweepCallMargin is the slack added to each startup-Sweep daemon call's
	// deadline so a wedged daemon cannot hang worker startup (issue #338). Zero uses
	// defaultSweepCallMargin; tests set a short value to keep the suite fast.
	SweepCallMargin time.Duration
	// ScratchDir is the working-set scratch root. When set, the startup Sweep issues
	// a best-effort RCON save-on to running orphans before stopping them (issue
	// #1710): a worker crash mid-snapshot may have left auto-save disabled, and
	// stopping without restore would leave the server permanently save-off. Empty
	// skips the save-on (the pre-fix behavior).
	ScratchDir string
	// WorldProgress builds the world-progress probe for the working set at
	// workingDir (execution.InstanceSpec.WorldProgress). The startup Sweep watches a
	// running orphan's world with it, so a shutdown save still writing keeps its
	// grace (issue #3445). Nil leaves the sweep nothing to watch: it stops every
	// running orphan with the fixed StopTimeout grace.
	WorldProgress func(workingDir string) func() (execution.WorldProgress, error)
	// RunAsUID and RunAsGID are the uid:gid every container the driver creates runs
	// as, and the owner it hands the working set to before each create (issue
	// #2600). The Worker's wiring always sets them from driver.container.user, which
	// never resolves to root. A zero RunAsUID (unset) uses the Worker process's own
	// uid:gid, or DefaultRunAsUID:DefaultRunAsGID when the Worker is root.
	RunAsUID int
	RunAsGID int
	// LogMaxSize and LogMaxFile bound the json-file log of every container the
	// driver creates: it rotates at LogMaxSize (a size such as "50m") and keeps
	// at most LogMaxFile files, the live one included (issue #4150). The Worker's
	// wiring sets them from driver.container.log_max_size and log_max_file. Zero
	// uses DefaultLogMaxSize and DefaultLogMaxFile.
	LogMaxSize string
	LogMaxFile int
	// Logger records the lazy base-image pull (image name, duration) at INFO (issue
	// #904). Nil uses a discard logger.
	Logger *slog.Logger
}

// Driver is the container ExecutionDriver.
type Driver struct {
	docker      dockerAPI
	images      *ImageSelector
	openControl controlFunc
	workerID    string
	// stopRule is a stop's escalation rule and clock (issue #3436), which every
	// instance copies and the startup Sweep applies to a running orphan.
	stopRule
	// flushTimeout bounds the pre-stop flush (issue #2622).
	flushTimeout time.Duration
	gameBindIP   string
	network      string
	scratchDir   string
	// runAsUID and runAsGID are the uid:gid server containers run as, and chownAt
	// the call that hands a working-set entry to them (chownAtNoFollow; a test
	// seam, since only root can give a file away) (issue #2600). With an empty
	// name it hands over the file behind dirFd itself.
	runAsUID int
	runAsGID int
	chownAt  func(dirFd int, name string, uid, gid int) error
	// logConfig is the bounded json-file log every container gets (issue #4150).
	logConfig *LogConfig
	// conflictPoll and conflictDeadline bound the wait-for-name-free loop (#233).
	conflictPoll     time.Duration
	conflictDeadline time.Duration
	// readinessTimeout bounds the hold-on-starting wait (issue #345).
	readinessTimeout time.Duration
	// sweepCallMargin bounds each startup-Sweep daemon call (issue #338).
	sweepCallMargin time.Duration
	// worldProgress builds the probe the startup Sweep watches a running orphan's
	// world with (Options.WorldProgress, issue #3445); nil when none is wired.
	worldProgress func(workingDir string) func() (execution.WorldProgress, error)
	// imagePullTimeout bounds a lazy base-image pull (issue #904).
	imagePullTimeout time.Duration
	// exitRemoveTimeout bounds the removal of a container an instance is done
	// with (issues #3610, #3622).
	exitRemoveTimeout time.Duration
	// installStartTimeout bounds superviseInstall's docker start of a retry
	// installer or the post-install launch (issue #3622).
	installStartTimeout time.Duration
	// installLogDrainTimeout bounds how long superviseInstall lets an exited
	// installer's log follow finish before cancelling it (issue #3644).
	installLogDrainTimeout time.Duration
	// exitLogDrainTimeout bounds how long supervise lets a crashed server's log
	// follow finish before cancelling it (issue #3283).
	exitLogDrainTimeout time.Duration
	// initialCreateTimeout and postPullCreateTimeout bound createPullingOnMiss's
	// first docker create and the one retried after an image pull (issue #3643).
	initialCreateTimeout  time.Duration
	postPullCreateTimeout time.Duration
	// initialLaunchStartTimeout and initialInstallStartTimeout bound Start's docker
	// start of the launch container and of the first Forge installer (issue #3650).
	initialLaunchStartTimeout  time.Duration
	initialInstallStartTimeout time.Duration
	// unremoved records the containers failed docker starts left behind, for the
	// server's next create to remove (issue #3645).
	unremoved *unremovedStarts
	// unremovedStopTimeout bounds removeUnremoved's graceful stop of a recorded
	// container that is still running.
	unremovedStopTimeout time.Duration
	// launched records the ports each server's launch container was created
	// with, which its relay tunnel and RCON connections dial (issue #4513).
	launched *launchPorts
	// logger records the lazy base-image pull at INFO (issue #904).
	logger *slog.Logger
	// handOffs tracks the stops in flight on this driver's instances, so a Worker
	// shutdown can give each to the daemon (issue #3436, HandOffStops).
	handOffs *stopHandOffs
}

// New builds a container Driver. docker is the Engine seam; images resolves a
// base image from the Minecraft version; openControl opens RCON for graceful
// stop.
func New(docker dockerAPI, images *ImageSelector, openControl controlFunc, opts Options) *Driver {
	timeout := opts.StopTimeout
	if timeout <= 0 {
		timeout = defaultStopTimeout
	}
	flushTimeout := opts.FlushTimeout
	if flushTimeout <= 0 {
		flushTimeout = defaultFlushTimeout
	}
	gameBindIP := opts.GameBindIP
	if gameBindIP == "" {
		gameBindIP = defaultGameBindIP
	}
	conflictPoll := opts.ConflictPollInterval
	if conflictPoll <= 0 {
		conflictPoll = defaultConflictPollInterval
	}
	conflictDeadline := opts.ConflictDeadline
	if conflictDeadline <= 0 {
		conflictDeadline = defaultConflictDeadline
	}
	readinessTimeout := opts.ReadinessTimeout
	if readinessTimeout <= 0 {
		readinessTimeout = defaultReadinessTimeout
	}
	sweepCallMargin := opts.SweepCallMargin
	if sweepCallMargin <= 0 {
		sweepCallMargin = defaultSweepCallMargin
	}
	logger := opts.Logger
	if logger == nil {
		logger = slog.New(slog.DiscardHandler)
	}
	runAsUID, runAsGID := resolveRunAs(opts.RunAsUID, opts.RunAsGID, os.Getuid(), os.Getgid())
	logMaxSize := opts.LogMaxSize
	if logMaxSize == "" {
		logMaxSize = DefaultLogMaxSize
	}
	logMaxFile := opts.LogMaxFile
	if logMaxFile <= 0 {
		logMaxFile = DefaultLogMaxFile
	}
	d := &Driver{
		docker:      docker,
		images:      images,
		openControl: openControl,
		workerID:    opts.WorkerID,
		stopRule: stopRule{
			stopTimeout: timeout,
			stopCap:     defaultStopCap,
			stopPoll:    defaultStopPollInterval,
			now:         time.Now,
			after:       time.After,
			runScan:     func(f func()) { go f() },
		},
		flushTimeout:               flushTimeout,
		gameBindIP:                 gameBindIP,
		network:                    opts.Network,
		scratchDir:                 opts.ScratchDir,
		runAsUID:                   runAsUID,
		runAsGID:                   runAsGID,
		chownAt:                    chownAtNoFollow,
		logConfig:                  &LogConfig{Type: "json-file", Config: map[string]string{"max-size": logMaxSize, "max-file": strconv.Itoa(logMaxFile)}},
		conflictPoll:               conflictPoll,
		conflictDeadline:           conflictDeadline,
		readinessTimeout:           readinessTimeout,
		sweepCallMargin:            sweepCallMargin,
		worldProgress:              opts.WorldProgress,
		imagePullTimeout:           defaultImagePullTimeout,
		exitRemoveTimeout:          exitRemoveTimeout,
		installStartTimeout:        installStartTimeout,
		installLogDrainTimeout:     installLogDrainTimeout,
		exitLogDrainTimeout:        exitLogDrainTimeout,
		initialCreateTimeout:       initialCreateTimeout,
		postPullCreateTimeout:      postPullCreateTimeout,
		initialLaunchStartTimeout:  initialLaunchStartTimeout,
		initialInstallStartTimeout: initialInstallStartTimeout,
		unremoved:                  &unremovedStarts{},
		unremovedStopTimeout:       unremovedStopTimeout,
		launched:                   &launchPorts{ports: map[string]serverPorts{}},
		logger:                     logger,
	}
	d.handOffs = &stopHandOffs{d: d, stops: map[*inflightStop]struct{}{}}
	return d
}

// RconAddr returns the address RCON for serverID is dialed at, as its launch
// recorded it (issue #4513): when no network is configured, the host loopback at
// the host port the daemon published RCON on (issue #4746); when a user-defined
// network is configured, the container name at the RCON port the launch container
// was created with: the network's container-name DNS resolves it, so RCON is
// reached over the network rather than the unreachable host loopback (issue
// #218). It errors when no launch container of the server has started on this
// Worker.
func (d *Driver) RconAddr(serverID string) (string, error) {
	ports, err := d.launched.get(serverID)
	if err != nil {
		return "", err
	}
	return rconDialAddr(d.networkHost(serverID), ports.rcon), nil
}

// GamePort returns the game port serverID's launch container was created with,
// which the relay tunnel dials (issue #4513). It errors when this Worker has
// created no launch container for the server.
func (d *Driver) GamePort(serverID string) (int, error) {
	ports, err := d.launched.get(serverID)
	if err != nil {
		return 0, err
	}
	return ports.game, nil
}

// GameHost returns the host the relay tunnel dials serverID's game port at. Like
// RconAddr's host it is empty when no network is configured (the tunnel falls
// back to the published-port loopback) and the container name when a
// user-defined network is configured: the worker process is itself a container
// on that network, so the server's game port is reachable at the container name
// over the network, not at the worker's own loopback where the host publication
// does not exist (issue #979).
func (d *Driver) GameHost(serverID string) string {
	return d.networkHost(serverID)
}

// networkHost is the single decision the RCON and game dial hosts share: empty
// with no network (caller dials the host loopback), the container name over the
// user-defined network otherwise, so the RCON and tunnel dial hosts can never
// drift (issues #218, #979).
func (d *Driver) networkHost(serverID string) string {
	if d.network == "" {
		return ""
	}
	return containerName(serverID)
}

// Start resolves the base image and the launch plan, then either launches the
// server container directly or — for a Forge args-file launch whose working set
// is not yet installed — runs a supervised install container first and returns
// immediately; a supervisor goroutine runs the install to completion, then
// creates+starts the launch container as the SAME instance and removes the exited
// install container once the launch's fate is decided (issue #305). The install
// container carries a distinct name (mcsd-<id>-install) so it never collides with
// the deterministic launch name, so the #233 wait-for-name-free loop is not
// entered against the still-present install container. It emits starting then
// running (or crashed if the install fails); a successful return means the install
// or launch container was started.
//
// A Forge or NeoForge plan reads the working set, so it comes after the
// leftover/quiescence gate (issue #3355): a container of the server still
// running, such as an installer an unanswered start left, is ended first, and the
// plan reads what it left. A JAR plan reads nothing there, and its create's gate
// is the first.
func (d *Driver) Start(ctx context.Context, spec execution.InstanceSpec) (execution.Instance, error) {
	image, err := d.images.Select(spec.MinecraftVersion)
	if err != nil {
		return nil, fmt.Errorf("containerdriver: select image: %w", err)
	}

	if spec.LaunchMode.RunsInstaller() {
		if err := d.gateWorkingSet(ctx, spec); err != nil {
			return nil, fmt.Errorf("containerdriver: not planning the launch: %w", err)
		}
	}
	plan, err := execution.BuildLaunchPlan(spec, containerPathResolver(spec.WorkingDir, d.logger.With("server_id", spec.ServerID)))
	if err != nil {
		return nil, fmt.Errorf("containerdriver: plan launch: %w", err)
	}

	inst := &instance{
		spec:                   spec,
		docker:                 d.docker,
		image:                  image,
		network:                d.network,
		gameBindIP:             d.gameBindIP,
		labels:                 d.labels(spec.ServerID, spec.MinecraftVersion),
		createFn:               d.createServerContainer,
		installArgs:            plan.InstallArgs,
		installerFingerprint:   plan.InstallerFingerprint,
		cleanBeforeInstallFn:   d.cleanBeforeInstall,
		openControl:            d.openControl,
		rconHost:               d.networkHost(spec.ServerID),
		launched:               d.launched,
		stopRule:               d.stopRule,
		handOffs:               d.handOffs,
		flushTimeout:           d.flushTimeout,
		readinessTimeout:       d.readinessTimeout,
		exitRemoveTimeout:      d.exitRemoveTimeout,
		installStartTimeout:    d.installStartTimeout,
		installLogDrainTimeout: d.installLogDrainTimeout,
		exitLogDrainTimeout:    d.exitLogDrainTimeout,
		unremoved:              d.unremoved,
		logger:                 d.logger,
		events:                 make(chan execution.StatusEvent, 8),
		exited:                 make(chan struct{}),
		logPump:                execution.NewLogPump(spec.ServerID, logBufferLines),
	}
	inst.state.Store(int32(execution.StateStarting))
	inst.installCtx, inst.endInstall = context.WithCancel(context.Background())
	inst.emit(execution.StateStarting, "")

	if plan.NeedsInstall {
		if err := d.clearForgeInstall(spec); err != nil {
			return nil, fmt.Errorf("containerdriver: start install container: %w", err)
		}
		id, err := d.runInstallContainer(ctx, spec, image, plan)
		if err != nil {
			return nil, fmt.Errorf("containerdriver: start install container: %w", classifyStartError(err))
		}
		inst.setContainerID(id)
		go inst.superviseInstall(id)
		return inst, nil
	}

	id, err := d.launchContainer(ctx, spec, image, plan.LaunchArgs)
	if err != nil {
		return nil, fmt.Errorf("containerdriver: start container: %w", classifyStartError(err))
	}
	inst.beginLaunch(id)
	return inst, nil
}

// launchContainer creates and starts the server launch container, returning its
// id. It publishes the game (and, off-network, RCON) ports specPorts gives and
// runs the launch argv in exec form. It heals the deterministic-name conflict via
// createContainer (the #233 wait-for-name-free loop).
func (d *Driver) launchContainer(ctx context.Context, spec execution.InstanceSpec, image string, launchArgs []string) (string, error) {
	gamePort, rconPort, err := specPorts(spec)
	if err != nil {
		return "", err
	}
	// The game port binds to the configured host interface (driver.container.
	// game_bind_ip) so players can reach the server.
	portMappings := []PortMapping{
		{ContainerPort: strconv.Itoa(gamePort), HostIP: d.gameBindIP, HostPort: strconv.Itoa(gamePort)},
	}
	// RCON publication depends on the topology. With no network configured (bare-
	// metal parity) RCON is published on the host loopback and
	// dialed there, on a host port the daemon assigns at the start: every server
	// names the same rcon.port, which only one of them could hold on the host
	// (issue #4746). With a user-defined network configured, the host RCON
	// publication is DROPPED — RCON never leaves the docker network — and the
	// driver dials RCON at the container name over that network instead (issue
	// #218). It is a control channel that must never be exposed beyond loopback /
	// the docker network.
	if d.network == "" {
		portMappings = append(portMappings,
			PortMapping{ContainerPort: strconv.Itoa(rconPort), HostIP: rconBindIP})
	}
	create := CreateSpec{
		Name:             containerName(spec.ServerID),
		Image:            image,
		Cmd:              containerCmd(launchArgs),
		WorkingDir:       containerWorkDir,
		Binds:            []string{spec.WorkingDir + ":" + containerWorkDir},
		Ports:            portMappings,
		Network:          d.network,
		Labels:           launchLabels(d.labels(spec.ServerID, spec.MinecraftVersion), rconPort),
		MemoryLimitBytes: memoryLimitBytes(spec.MemoryLimitMB),
		CPUShares:        cpuShares(spec.CPUMillis),
	}

	id, err := d.createServerContainer(ctx, spec, create)
	if err != nil {
		return "", err
	}
	if err := d.startBounded(ctx, id, "container start", d.initialLaunchStartTimeout); err != nil {
		// Cleanup of the container the start failed on.
		d.removeCreated(ctx, spec.ServerID, id, err)
		return "", err
	}
	// The ports are recorded once the started container holds them, so a launch
	// that failed leaves no dial at a port it never held (issue #4746).
	rconDial, running, err := rconDialPort(ctx, d.docker, d.network, id, rconPort)
	if err != nil {
		d.removeCreated(ctx, spec.ServerID, id, err)
		return "", err
	}
	if running {
		d.launched.record(spec.ServerID, gamePort, rconDial)
	}
	return id, nil
}

// rconReadBackTimeout bounds rconDialPort's read of the RCON host port the start
// assigned. A healthy daemon answers it well inside the bound, the scale of the
// start's own; the bound only caps a stalled daemon, which would otherwise hold
// the start, or a Forge launch under the instance lock, where a Stop waits out
// the start and the read together, still inside its budget (installStartTimeout).
const rconReadBackTimeout = 10 * time.Second

// rconDialPort returns the port RCON in started launch container id is dialed
// at. With a network configured it is rconPort, the container port, dialed at
// the container name. With none it is the host port the daemon published
// container port rconPort on at the start, read back from the daemon (issue
// #4746).
//
// running is false when the container has already exited, as a JVM that fails
// fast does before a slow daemon answers the read: it publishes nothing, and
// there is no RCON to dial. The caller records no port for it and goes on with
// the launch, so the exit is reported with its code and log like one that comes
// later (supervise), as it was before the read existed.
//
// The error never carries the daemon's status: the container started, so the
// caller's cleanup must take it for one that may be running (removeCreated,
// removeFailedStart), whatever the read was answered with.
func rconDialPort(ctx context.Context, docker dockerAPI, network, id string, rconPort int) (port int, running bool, err error) {
	if network != "" {
		return rconPort, true, nil
	}
	readCtx, cancel := context.WithTimeout(ctx, rconReadBackTimeout)
	defer cancel()
	published, running, err := docker.PublishedPorts(readCtx, id)
	if err != nil {
		err = fmt.Errorf("containerdriver: read the RCON host port: %v", err)
		if ctx.Err() == nil && readCtx.Err() != nil {
			return 0, false, unavailable(err)
		}
		return 0, false, err
	}
	if !running {
		return 0, false, nil
	}
	port, err = publishedRCONPort(published, rconPort)
	return port, true, err
}

// publishedRCONPort returns the host port published publishes container port
// rconPort on at the RCON loopback.
func publishedRCONPort(published []PortMapping, rconPort int) (int, error) {
	containerPort := strconv.Itoa(rconPort)
	for _, p := range published {
		if p.ContainerPort != containerPort || p.HostIP != rconBindIP {
			continue
		}
		if port, err := strconv.Atoi(p.HostPort); err == nil && port > 0 {
			return port, nil
		}
	}
	return 0, fmt.Errorf("containerdriver: the daemon reports RCON port %d published on no %s port", rconPort, rconBindIP)
}

// startCleanupRemoveTimeout bounds removeCreated's best-effort Remove of a
// created-but-unstarted container after a failed Start. A healthy daemon
// answers a remove well inside it (the startup Sweep's remove calls carry the
// same 10s posture, issue #338); the bound only caps a wedged daemon.
const startCleanupRemoveTimeout = 10 * time.Second

// exitRemoveTimeout bounds each Remove of a container an instance is done with:
// the exited server container (supervise), and the install supervisor's exited
// installer or created-but-unstarted retry/launch container (superviseInstall). A
// healthy daemon answers a remove well inside it (the posture of
// startCleanupRemoveTimeout and the startup Sweep's remove calls); the bound only
// caps a stalled daemon, which would otherwise hold the instance's terminal, its
// event stream and any Stop waiting on it open indefinitely (issues #3610,
// #3622).
const exitRemoveTimeout = 10 * time.Second

// installStartTimeout bounds superviseInstall's docker start of a retry installer
// or the post-install launch container. Each runs under the instance lock (issues
// #306, #1987), which Stop takes first, so a stalled start would otherwise block
// every Stop of the instance indefinitely (issue #3622). A healthy daemon starts a
// container well inside it, and a Stop that waits it out still fits the API's
// stop budget, which a failed stop leaves 50 s of (defaultStopCap).
const installStartTimeout = 10 * time.Second

// installLogDrainTimeout bounds how long superviseInstall waits, once the
// installer's exit is observed, for that attempt's log follow to reach the end of
// the stream (issue #3644). The daemon ends an exited container's follow right
// after its last lines, so a healthy follow finishes well inside the bound and
// loses nothing; only a stalled open or read is cut off. The follow itself has no
// deadline while the installer runs, however long the install takes. The bound
// precedes the terminal of a stopped or failed install, so a Stop waiting on it
// can be held back by at most this, well inside its budget.
const installLogDrainTimeout = 5 * time.Second

// exitLogDrainTimeout bounds how long supervise waits, once a server's container
// has exited unbidden, for its log follow to reach the end of the stream (issue
// #3283): a JVM that refuses its runtime prints why as it exits, and the crash is
// explained only from the whole of that output. As for the install's log, the
// daemon ends an exited container's follow right after its last lines, so only a
// stalled open or read is cut off, and the bound is what it can hold back the
// crash's report.
const exitLogDrainTimeout = 5 * time.Second

// initialCreateTimeout and postPullCreateTimeout bound createPullingOnMiss's
// docker create: the first attempt, and the one retried after a lazy image pull,
// which keeps its own imagePullTimeout. Both run under the start's context with
// no deadline of their own otherwise, so a stalled daemon would hold the start,
// and a Forge launch's install supervisor, indefinitely (issue #3643). A healthy
// daemon creates a container well inside them, the scale of installStartTimeout.
// A container the daemon creates after the bound cut the call short is removed by
// the next create under its name (createContainer's wait-for-name-free loop) or by
// the next boot's Sweep.
const (
	initialCreateTimeout  = 10 * time.Second
	postPullCreateTimeout = 10 * time.Second
)

// initialLaunchStartTimeout and initialInstallStartTimeout bound Start's docker
// start of the launch container and of the first Forge installer. Each runs under
// the start's context, which carries the session's cancellation (for a restart's
// relaunch, the Worker's shutdown, issue #3304) but no deadline, so a stalled
// daemon would otherwise hold the start, and with it the server's reservation,
// indefinitely while the session stays connected (issue #3650). A healthy daemon
// starts a container well inside them, the scale of installStartTimeout. A start
// the bound cuts short may still have run the container, which removeCreated then
// removes (issue #3645).
const (
	initialLaunchStartTimeout  = 10 * time.Second
	initialInstallStartTimeout = 10 * time.Second
)

// removeCreated is the cleanup of a container whose Start failed. It runs
// detached from the command context (context.WithoutCancel, bounded by
// startCleanupRemoveTimeout): a failed Start is often *caused by* that context
// being cancelled (a dropped session stream), and a Remove on the same context
// fails instantly, leaking a Created container that pins the deterministic name
// until the #233 wait-for-name-free loop or a worker-restart Sweep reaps it (issue
// #1715). The detachment mirrors the driver's other cleanup calls (pullImage,
// Stop's escalation).
//
// A start the daemon did not answer (startErr is no daemon response: cut short by
// its bound or the caller, or lost to a transport error) may have run the
// container all the same; the force-remove stops it too. Such a container the
// removal leaves behind is recorded for the server's next create to remove
// (unremovedStarts), since the wait-for-name-free loop declines a running one
// (issue #3645). So is one whose removal the daemon reports already in progress
// (a 409), since the daemon may fail that removal; the next create's
// removeLeftover finds out. One the daemon refused to start is not running, and
// is left to that loop as before.
//
// Any status the daemon answers the start with, a 5xx included, counts as that
// refusal, as it did before this record existed. Should a daemon have run the
// container all the same, the next create still fails closed: awaitQuiescent
// refuses it while the container runs.
func (d *Driver) removeCreated(ctx context.Context, serverID, id string, startErr error) {
	removeCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), startCleanupRemoveTimeout)
	defer cancel()
	err := d.docker.Remove(removeCtx, id)
	switch {
	case err == nil || !isTransportError(startErr):
	case errors.Is(err, errRemovalInProgress):
		d.unremoved.add(serverID, id)
		d.logger.Debug("container after an unanswered start is being removed; the next create of the server checks it",
			"server_id", serverID, "container_id", id, "error", err)
	case !removedConcurrently(err):
		d.unremoved.add(serverID, id)
		d.logger.Warn("remove container after an unanswered start failed; the next create of the server removes it",
			"server_id", serverID, "container_id", id, "error", err)
	}
}

// startBounded is a docker start of a created container under a bound of its
// own (issue #3650). A start the bound cuts short fails as a timeout, which is
// the backend's unavailability (unavailable, issue #3673); the caller's own
// cancellation or deadline keeps its error.
func (d *Driver) startBounded(ctx context.Context, id, what string, timeout time.Duration) error {
	startCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	err := d.docker.Start(startCtx, id)
	if err != nil && ctx.Err() == nil && startCtx.Err() != nil {
		return unavailable(fmt.Errorf("%s timed out after %s: %w", what, timeout, err))
	}
	return err
}

// unavailable marks err as execution.ErrBackendUnavailable (issue #3673): the
// daemon did not answer a bounded call in time, or a container of the server
// that no instance tracks could not be removed or ruled out. The instance
// manager answers such a failure with a retryable code the API backs off,
// rather than the generic internal one. A bounded call or wait does not mark a
// failure the caller's own cancellation caused; a leftover that stays recorded
// is marked whatever cut its removal short.
func unavailable(err error) error {
	return fmt.Errorf("%w: %w", execution.ErrBackendUnavailable, err)
}

// unremovedStarts records, per server, the containers a docker start the daemon
// did not answer left behind because its cleanup removal failed too, or was
// answered as already in progress (issue #3645). Such a start may have run its
// container, which no instance then tracks: the quiescence wait would refuse
// every later create of the server while it runs, and the wait-for-name-free
// loop declines a running container, so only the next boot's sweep would remove
// it. Instead the server's next create removes the recorded containers first
// (removeUnremoved). The record lives as long as the Driver; a Worker restart
// loses it, and the boot's sweep removes the containers it named. Its mutex
// guards only the map, never a Docker call or an instance lock.
//
// removeUnremoved's take and the add of what it could not remove are two steps,
// not one. That relies on two invariants: the manager's reservation serializes
// the creates of one server, so no other create of it runs in between, and
// every record is written before the failed start that left the container
// returns, or before the instance's terminal, so the server's next create finds
// it.
type unremovedStarts struct {
	mu  sync.Mutex
	ids map[string][]string
}

// add records container id of serverID.
func (u *unremovedStarts) add(serverID, id string) {
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.ids == nil {
		u.ids = map[string][]string{}
	}
	u.ids[serverID] = append(u.ids[serverID], id)
}

// has reports whether any container is recorded for serverID.
func (u *unremovedStarts) has(serverID string) bool {
	u.mu.Lock()
	defer u.mu.Unlock()
	return len(u.ids[serverID]) > 0
}

// take returns the containers recorded for serverID and drops them from the
// record.
func (u *unremovedStarts) take(serverID string) []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	ids := u.ids[serverID]
	delete(u.ids, serverID)
	return ids
}

// unremovedStopTimeout bounds removeUnremoved's graceful stop of a recorded
// container that is still running. It covers the stop rule's 30 s idle window,
// its deadline grace and the kill call (defaultStopTimeout, stopDeadlineGrace,
// stopKillCallTimeout), so a container that ignores SIGTERM and writes nothing
// is still killed and removed. It also covers the fixed-grace `docker stop`
// with its margin. A container still writing its shutdown save when the bound
// fires is left running with no kill and stays recorded; the create is refused,
// and a later one, by when the save has usually finished, tries again. The bound
// is well short of the 360 s cap, since the stop holds up a start, and with it
// the server's reservation and the start's slot of the Worker's command cap. It
// can still outlast the API's 30 s start budget, as a lazy image pull
// (defaultImagePullTimeout) can: the API may then report a failed start that
// the Worker goes on to complete.
const unremovedStopTimeout = defaultStopTimeout + stopDeadlineGrace + stopKillCallTimeout

// removeUnremoved removes, by id, the containers failed starts of the server
// left behind (unremovedStarts), before the server's next create (issue #3645)
// or anything else its next start writes to the working set (gateWorkingSet,
// issue #3680).
// None of it runs under an instance lock. Each recorded container goes through
// removeLeftover. One whose removal is in progress does not refuse the create,
// but it stays recorded, because the daemon may fail that removal. The
// awaitQuiescent wait right after refuses the create while the container still
// runs, and the next create tries the removal again. Any other container that is
// not removed stays recorded and refuses the create, since it may be running
// against the working set; a later create tries again.
func (d *Driver) removeUnremoved(ctx context.Context, spec execution.InstanceSpec) error {
	var refusal error
	for _, id := range d.unremoved.take(spec.ServerID) {
		gone, err := d.removeLeftover(ctx, spec, id)
		if gone {
			continue
		}
		d.unremoved.add(spec.ServerID, id)
		// Marked unavailable whatever cut the removal short, the caller's own
		// cancellation included, unlike the bounded calls: the container stays
		// recorded and may still be running, which is leftover trouble either way,
		// and a cancelled caller reads no answer.
		if err != nil && refusal == nil {
			refusal = unavailable(fmt.Errorf("container %s, which a failed start may have left running, is not removed: %w", id, err))
		}
	}
	return refusal
}

// EndLeftovers implements execution.LeftoverGuard (issue #3672): it gives the
// containers failed starts of the server left behind the treatment the server's
// next create gives them (removeUnremoved), watching workingDir during a
// graceful stop. The manager calls it while it holds the server's reservation,
// which keeps removeUnremoved's take-then-add safe, as for a create.
func (d *Driver) EndLeftovers(ctx context.Context, serverID, workingDir string) error {
	if err := d.removeUnremoved(ctx, execution.InstanceSpec{ServerID: serverID, WorkingDir: workingDir}); err != nil {
		return fmt.Errorf("containerdriver: %w", err)
	}
	return nil
}

// HasLeftovers implements execution.LeftoverGuard (issue #3679): whether a
// container a failed start left behind is recorded for serverID. It reads the
// record only.
func (d *Driver) HasLeftovers(serverID string) bool {
	return d.unremoved.has(serverID)
}

// Busy implements execution.LeftoverGuard (issue #3672). A recorded leftover
// the daemon still knows makes the server busy whatever a List shows: a start
// the daemon did not answer may still run its container after a List showed it
// created. So each recorded container is inspected, bounded by
// exitRemoveTimeout. One the daemon answers 404 for is gone and is dropped, as
// removeLeftover drops it; without that, a removal answered 409 that then went
// through would refuse the server's stopped snapshot until its next start. Any
// other answer, a failed or stalled inspect included, is busy, and the record
// is kept. It stops and removes nothing. The manager calls it under the
// server's reservation, which keeps the take-then-add safe, as for a create.
//
// With no leftover recorded, awaitQuiescent decides, which fails closed and is
// bounded by the conflict window. It waits out a container still listed as
// running for a moment after its exit, as right after a stop (issue #226).
func (d *Driver) Busy(ctx context.Context, serverID string) error {
	var busy error
	for _, id := range d.unremoved.take(serverID) {
		inspectCtx, cancel := context.WithTimeout(ctx, d.exitRemoveTimeout)
		_, err := d.docker.Inspect(inspectCtx, id)
		cancel()
		if errors.Is(err, errNotFound) {
			continue
		}
		d.unremoved.add(serverID, id)
		// Marked unavailable whatever cut the inspect short, the caller's own
		// cancellation included, as in removeUnremoved: the record stays and the
		// container may be running.
		if busy == nil {
			busy = fmt.Errorf("container %s, which a failed start may have left running, is not removed", id)
			if err != nil {
				busy = fmt.Errorf("%w: inspect: %w", busy, err)
			}
			busy = fmt.Errorf("containerdriver: %w", unavailable(busy))
		}
	}
	if busy != nil {
		return busy
	}
	if err := d.awaitQuiescent(ctx, serverID); err != nil {
		return fmt.Errorf("containerdriver: %w", err)
	}
	return nil
}

// removeLeftover removes one container removeUnremoved found recorded, and
// reports whether it is gone. Such a container may be a live Minecraft server,
// reachable on its game port and holding unsaved world state. So the driver
// inspects it first, and stops a running one gracefully before the force-remove.
// The stop follows the rule the boot's Sweep applies to a running orphan
// (sweepStop, issues #336, #3445), watching the server's working set, and is
// bounded by unremovedStopTimeout. The inspect and the remove are each bounded
// by exitRemoveTimeout, all under the caller's context.
//
// A container the daemon does not know (a 404 to the inspect or the remove) is
// gone. A removal in progress (a 409) returns false with no error. A failed
// inspect, stop or remove returns false with the error. A container whose stop
// failed is not removed. A stop whose SIGTERM request failed but whose kill went
// through ended the container, so the force-remove follows, as in the Sweep.
func (d *Driver) removeLeftover(ctx context.Context, spec execution.InstanceSpec, id string) (bool, error) {
	inspectCtx, cancel := context.WithTimeout(ctx, d.exitRemoveTimeout)
	info, err := d.docker.Inspect(inspectCtx, id)
	cancel()
	switch {
	case errors.Is(err, errNotFound):
		return true, nil
	case err != nil:
		return false, fmt.Errorf("inspect: %w", err)
	}
	if info.Running {
		stopCtx, cancel := context.WithTimeout(ctx, d.unremovedStopTimeout)
		ended, err := d.sweepStop(stopCtx, Container{ID: id, Name: id, WorkingDir: spec.WorkingDir},
			"the stop of a container a failed start left running was cut short; abandoning it without a kill, "+
				"so it keeps running until the server's next start tries again")
		cancel()
		if !ended {
			return false, fmt.Errorf("graceful stop: %w", err)
		}
	}
	removeCtx, cancel := context.WithTimeout(ctx, d.exitRemoveTimeout)
	err = d.docker.Remove(removeCtx, id)
	cancel()
	switch {
	case err == nil:
		return true, nil
	case errors.Is(err, errRemovalInProgress):
		return false, nil
	case removedConcurrently(err):
		return true, nil
	}
	return false, err
}

// gateWorkingSet is the leftover/quiescence gate every read the launch planning
// and every write the driver makes to a server's working set on the start path
// come after: it removes the containers failed starts of the server left behind
// (removeUnremoved), then waits until no container of the server runs
// (awaitQuiescent). An error means one may still be running against the working
// set.
func (d *Driver) gateWorkingSet(ctx context.Context, spec execution.InstanceSpec) error {
	if err := d.removeUnremoved(ctx, spec); err != nil {
		return err
	}
	return d.awaitQuiescent(ctx, spec.ServerID)
}

// cleanBeforeInstall is clearForgeInstall for an install retry, once the gate
// (gateWorkingSet) passed; a refused gate clears nothing (issue #3680). Start
// passed the gate already, before its plan, and clears without it.
//
// The clearing unlinks what a container of the server may still be writing, such
// as an installer an unanswered start left running (issue #3645), hence the
// gate. The create that follows passes the gate again before its hand-over
// (createServerContainer), which every create goes through. Right after this one
// passed, that is one List, plus one inspect and remove of a record kept for a
// removal in progress.
func (d *Driver) cleanBeforeInstall(ctx context.Context, spec execution.InstanceSpec) error {
	if err := d.gateWorkingSet(ctx, spec); err != nil {
		return fmt.Errorf("containerdriver: not cleaning stale Forge install artifacts: %w", err)
	}
	return d.clearForgeInstall(spec)
}

// clearForgeInstall readies a gated working set for an install, first attempt or
// retry. It first removes the record of a completed install, so an install that
// does not complete leaves none (issue #3355); a record it cannot remove refuses
// the install. It then removes stale Forge install artifacts (args files, legacy
// jars), so the install starts from a clean slate and never hits ambiguous-match
// errors (issue #1127); a failure there is logged but does not block the
// install, since a stale artifact without the record reads as not installed.
func (d *Driver) clearForgeInstall(spec execution.InstanceSpec) error {
	if err := removeForgeInstalledMarker(spec.WorkingDir); err != nil {
		return fmt.Errorf("containerdriver: remove the record of a completed Forge install: %w", err)
	}
	if err := cleanForgeInstallArtifacts(spec.WorkingDir, spec.LaunchMode, d.logger.With("server_id", spec.ServerID)); err != nil {
		d.logger.Warn("failed to clean stale Forge artifacts before install",
			"server_id", spec.ServerID, "err", err)
	}
	return nil
}

// runInstallContainer creates and starts the supervised Forge install container,
// returning its id. It runs `java -jar <jar> --installServer` (exec form) against
// the same image and bind-mounted working dir as the launch, under a distinct
// name (mcsd-<id>-install) so it never collides with the launch name. It publishes
// no ports (the installer needs none). It joins the same network as the launch
// container: the installer is third-party code too, so it belongs on the servers
// network rather than the default bridge (issue #3300).
func (d *Driver) runInstallContainer(ctx context.Context, spec execution.InstanceSpec, image string, plan execution.LaunchPlan) (string, error) {
	create := CreateSpec{
		Name:             installContainerName(spec.ServerID),
		Image:            image,
		Cmd:              containerCmd(plan.InstallArgs),
		WorkingDir:       containerWorkDir,
		Binds:            []string{spec.WorkingDir + ":" + containerWorkDir},
		Network:          d.network,
		Labels:           d.labels(spec.ServerID, spec.MinecraftVersion),
		MemoryLimitBytes: memoryLimitBytes(spec.MemoryLimitMB),
		CPUShares:        cpuShares(spec.CPUMillis),
	}
	// createContainer carries the #233 wait-for-name-free loop, but the distinct
	// install name almost never hits it: a leftover install container from a crash
	// is reaped by the startup Sweep (which the worker-id label scopes), and the
	// loop self-heals the rare case where a prior install container under the same
	// name has not finished tearing down yet. Do not "simplify" this to a bare
	// docker.Create — that would lose the stale-install-container self-healing.
	id, err := d.createServerContainer(ctx, spec, create)
	if err != nil {
		return "", err
	}
	if err := d.startBounded(ctx, id, "install container start", d.initialInstallStartTimeout); err != nil {
		// Cleanup, detached from the command context (issue #1715).
		d.removeCreated(ctx, spec.ServerID, id, err)
		return "", err
	}
	return id, nil
}

// DefaultRunAsUID and DefaultRunAsGID are the uid:gid server containers run as
// under a Worker that runs as root (the shipped compose topology) when none is
// configured. It is a fixed id with no account behind it on the host or in the
// Java images, and deliberately not the 10001 the api and relay images run as:
// the working sets of untrusted server code must not share an owner with the
// API's storage volume.
const (
	DefaultRunAsUID = 25565
	DefaultRunAsGID = 25565
)

// resolveRunAs settles the uid:gid the driver runs containers as. No container
// it creates runs as root, whatever its caller left unset: an unset user (uid 0)
// is the Worker's own (ownUID:ownGID), and the fixed unprivileged default when
// the Worker itself is root.
func resolveRunAs(uid, gid, ownUID, ownGID int) (int, int) {
	if uid != 0 {
		return uid, gid
	}
	if ownUID != 0 {
		return ownUID, ownGID
	}
	return DefaultRunAsUID, DefaultRunAsGID
}

// droppedCapabilities empties the capability bounding set of every container the
// driver creates, and securityOptions keeps a process in it from gaining
// privileges through execve. Together they make "server-controlled code holds no
// capability" hold whatever the image ships: without them the unprivileged run-as
// user has no effective capability, but a setuid-root or file-capability binary
// in the image hands back whatever the bounding set still holds (CAP_MKNOD,
// CAP_CHOWN, CAP_DAC_OVERRIDE, CAP_SETUID, …). A Minecraft server and the Forge
// installer need none: they have run without an effective capability since issue
// #2600, and a container's ports are unprivileged from 0 up (issue #3343).
// Among the dropped ones is NET_RAW, which opens raw and packet sockets — the
// primitive behind ARP spoofing and sniffing on the shared servers bridge (issue
// #2600).
var (
	droppedCapabilities = []string{"ALL"}
	securityOptions     = []string{"no-new-privileges"}
)

// containerPidsLimit caps the tasks — processes and threads alike — in every
// container the driver creates, so a fork or thread bomb in server code stops at
// its own container instead of exhausting the host's pid space under the Worker
// and every other server. A modded server runs a few hundred threads; 4096
// leaves an order of magnitude of room (issue #3369).
const containerPidsLimit = 4096

// containerTmpfs is the one writable path outside the working set in a container
// whose root filesystem is read-only (issue #3369). /tmp is the JVM's user.home
// (containerHomeDir) and java.io.tmpdir, so it holds what the server and the
// Forge installer write outside /data: Java user preferences, temp files, and
// the native libraries JNA, Netty and profilers extract and then load. Loading
// them needs exec, which Docker's tmpfs default (noexec) would deny. In the
// shipped images the run-as user can write nothing else on the root filesystem
// apart from /var/tmp, /run/lock and a pebble state dir, which neither the JVM
// nor the installer use. A tmpfs is memory: what is in it counts against the
// container's memory limit, and the size bounds it for a server without one.
var containerTmpfs = map[string]string{containerHomeDir: "rw,exec,nosuid,nodev,size=256m"}

// DefaultLogMaxSize and DefaultLogMaxFile bound the json-file log of every
// container the driver creates when the Worker sets no bound of its own
// (Options.LogMaxSize, Options.LogMaxFile). A server writes its console to
// stdout, and the json-file driver otherwise keeps all of it, on the host's root
// filesystem, for as long as the container exists, which for a server that runs
// for weeks is weeks (issue #4150). They match the bound compose.yaml gives its
// own services: rotation at 50 MB and at most five files, 250 MB per container.
const (
	DefaultLogMaxSize = "50m"
	DefaultLogMaxFile = 5
)

// createServerContainer is the one path every container the driver creates goes
// through (TestEveryContainerCreateGoesThroughCreateServerContainer) — the launch
// container and the Forge install container, first attempt or retry, all of which
// run server-controlled code. It makes the container run as the unprivileged
// run-as user with no capabilities and no-new-privileges, under a task limit on a
// read-only root filesystem with a tmpfs /tmp (issue #3369), and first hands the
// bind-mounted working set to that user, so the server can write its world, logs
// and config (issue #2600). It then creates through createContainer.
//
// The hand-over runs before EVERY create rather than once at hydrate because the
// working set gains Worker-owned entries in between: a hydrate or restore writes
// the tree as the Worker's user, and a working set from before this change holds
// root-owned files from the days the server itself ran as root (the install log
// is not one of them: openInstallLog gives it its directory's owner). The walk itself,
// and the check that nothing is running against the tree, are in handover.go.
func (d *Driver) createServerContainer(ctx context.Context, spec execution.InstanceSpec, create CreateSpec) (string, error) {
	if spec.WorkingSetLock == nil {
		return "", errors.New("containerdriver: not handing over the working set: the spec carries no working-set lock")
	}
	begin := time.Now()
	if err := d.gateWorkingSet(ctx, spec); err != nil {
		return "", fmt.Errorf("containerdriver: not handing over the working set: %w", err)
	}
	// The server's code is gone; the lock keeps the Worker's own writers out of
	// the tree for the length of the walk (handOverLinked, issue #3371). A caller
	// that goes away while waiting for it hands nothing over.
	if err := spec.WorkingSetLock.Lock(ctx); err != nil {
		return "", fmt.Errorf("containerdriver: not handing over the working set: %w", err)
	}
	walk := time.Now()
	stats, err := d.handOverWorkingSet(ctx, spec.WorkingDir)
	spec.WorkingSetLock.Unlock()
	if err != nil {
		return "", fmt.Errorf("containerdriver: hand working set to uid:gid %d:%d: %w", d.runAsUID, d.runAsGID, err)
	}
	d.logger.Info("working set handed to the run-as user",
		"server_id", spec.ServerID, "container", create.Name,
		"entries", stats.entries, "changed", stats.changed,
		"quiescence_wait", walk.Sub(begin), "duration", time.Since(walk))
	if stats.skipped > 0 {
		d.logger.Warn("multiply-linked files not handed to the run-as user: not every name of theirs is in the working set",
			"server_id", spec.ServerID, "container", create.Name,
			"skipped", stats.skipped, "example", stats.skippedExample)
	}
	create.User = fmt.Sprintf("%d:%d", d.runAsUID, d.runAsGID)
	create.CapDrop = droppedCapabilities
	create.SecurityOpt = securityOptions
	create.PidsLimit = containerPidsLimit
	create.ReadonlyRootfs = true
	create.Tmpfs = containerTmpfs
	create.LogConfig = d.logConfig
	return d.createContainer(ctx, create)
}

// classifyStartError wraps a create/start failure with a sanitized execution
// sentinel (execution.ErrPortConflict / execution.ErrImageMissing) when the
// Docker daemon's message matches a known operational class, so the instance
// manager can surface a friendlier failure code than the generic internal one
// (issue #225). Any other error is returned unchanged (the default stays
// internal).
//
// FRAGILITY: the Docker Engine API has no machine-readable error class for these
// — it returns a 500/404 with a free-text daemon message — so detection is
// substring matching on that prose. A daemon-message wording change across Docker
// versions would silently drop a server back to the unclassified "internal" code
// (never a misclassification: an unmatched message simply falls through). The raw
// daemon text continues to ride the wrapped error into the Worker logs regardless,
// so a field diagnosis never depends on the classification succeeding.
func classifyStartError(err error) error {
	if err == nil {
		return nil
	}
	if strings.Contains(err.Error(), "port is already allocated") {
		return fmt.Errorf("%w: %v", execution.ErrPortConflict, err)
	}
	if isImageMissing(err) {
		return fmt.Errorf("%w: %v", execution.ErrImageMissing, err)
	}
	return err
}

// isImageMissing reports whether a create error is the daemon saying the base
// image is not present (or cannot be pulled). The detection is substring matching
// on the free-text daemon message (see classifyStartError's FRAGILITY note); the
// create path uses it to decide whether to attempt a lazy pull (issue #904) and
// classifyStartError uses it to sanitize the failure.
func isImageMissing(err error) bool {
	if err == nil {
		return false
	}
	msg := err.Error()
	return strings.Contains(msg, "No such image") || strings.Contains(msg, "pull access denied")
}

// createPullingOnMiss creates the container, and on an image-missing failure
// pulls the base image once and retries the create (issue #904). The container
// driver historically never pulled, so a fresh host's first start failed with
// image_missing even though DEPLOYMENT.md promised the worker would pull; this
// lazy pull-on-miss makes that promise true without the disk/bandwidth cost of
// eager startup pulls. A pull failure (offline host, denied/unknown image) is
// folded back into the original image-missing create error so the friendly
// ErrImageMissing classification (issue #225) is preserved and the operator never
// sees a raw 404 — the pull error rides along for diagnostics. The retry runs
// Create directly (not back through this helper) so a second image-missing
// genuinely fails rather than looping.
//
// Each create runs under a bound of its own (initialCreateTimeout,
// postPullCreateTimeout), started right before it, so a stalled daemon cannot
// hold the start indefinitely while the pull keeps its separate budget (issue
// #3643). A create the bound cuts short fails as a timeout, which is the
// backend's unavailability (unavailable, issue #3673); the caller's own
// cancellation or deadline keeps its error.
func (d *Driver) createPullingOnMiss(ctx context.Context, create CreateSpec) (string, error) {
	bounded := func(what string, timeout time.Duration) (string, error) {
		createCtx, cancel := context.WithTimeout(ctx, timeout)
		defer cancel()
		id, err := d.docker.Create(createCtx, create)
		if err != nil && ctx.Err() == nil && createCtx.Err() != nil {
			return "", unavailable(fmt.Errorf("%s timed out after %s: %w", what, timeout, err))
		}
		return id, err
	}
	id, err := bounded("container create", d.initialCreateTimeout)
	if !isImageMissing(err) {
		return id, err
	}
	if pullErr := d.pullImage(ctx, create.Image); pullErr != nil {
		return "", fmt.Errorf("%w (pull failed: %v)", err, pullErr)
	}
	return bounded("container create after the image pull", d.postPullCreateTimeout)
}

// pullImage pulls the base image under its own generous deadline (issue #904),
// logging the image and duration at INFO. The pull is hundreds of MB and the
// EngineClient has no http.Client timeout, so the create call's short context
// would cut it off; it runs on a detached context bounded by imagePullTimeout
// instead, so a slow first pull of a large tier is not aborted while a wedged
// pull is still capped. The pull persists on the host regardless of the caller's
// outcome, so even if a first pull outlasts the caller's start budget (the retry
// Create then fails on the cancelled ctx), the image is now cached and the
// reconciler's next start converges.
func (d *Driver) pullImage(ctx context.Context, image string) error {
	pullCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), d.imagePullTimeout)
	defer cancel()
	d.logger.Info("pulling base image", "image", image)
	start := time.Now()
	if err := d.docker.ImagePull(pullCtx, image); err != nil {
		return err
	}
	d.logger.Info("pulled base image", "image", image, "duration", time.Since(start))
	return nil
}

// createContainer creates the container, healing the create name conflict a
// back-to-back restart hits while the exit-watcher's async removal of the exited
// container has not yet freed the deterministic name. Three successive one-shot
// fixes each lost to a new interleaving of this race (#226 name conflict, #229
// inspect-404, #233 remove-already-in-progress), so on a 409 name conflict the
// driver runs a bounded wait-for-name-free loop instead of a single special case
// (issue #233): it polls (every conflictPoll, until conflictDeadline, honoring
// ctx) for the name to free. Each Inspect, Remove and Create in the loop runs under
// the loop deadline as well, so a stalled daemon call cannot outlast it (issue
// #3622).
//
// Each iteration inspects the conflicting name:
//   - 404: the name is free, so retry the create. Success returns; a fresh 409
//     means the name flickered while the daemon finishes teardown, so keep
//     polling; any other create error is returned.
//   - this Worker's label and not running: a stale leftover, so issue a remove.
//     A DELETE 409 ("removal in progress") is the watcher already removing it —
//     progress, keep polling. Any other remove error: the watcher may still win,
//     keep polling until the deadline.
//   - foreign label or running: fail immediately, never removing a container we
//     do not own or a live server (the conservative posture is unchanged). A
//     running one of ours raced past the quiescence gate the start already
//     passed, so it is the backend's unavailability, as the gate's own refusal of
//     a live container is (issue #3698); a foreign one is an operator problem and
//     is not marked.
//   - any other inspect error: transient, keep polling until the deadline.
//
// On deadline expiry the original conflict is returned wrapped with the last
// decline reason, so a field diagnosis does not require code reading (keeping
// #231's observability).
func (d *Driver) createContainer(ctx context.Context, create CreateSpec) (string, error) {
	id, err := d.createPullingOnMiss(ctx, create)
	if !errors.Is(err, errNameConflict) {
		return id, err
	}
	conflict := err

	loopCtx, cancel := context.WithTimeout(ctx, d.conflictDeadline)
	defer cancel()

	lastReason := "name still in use"
	for {
		info, inspectErr := d.docker.Inspect(loopCtx, create.Name)
		switch {
		case errors.Is(inspectErr, errNotFound):
			// The name is free; retry the create. This calls Create directly, not
			// createPullingOnMiss: reaching this loop at all means the first create
			// got past image resolution to the name-conflict check, so the base image
			// is already on the host and a pull-on-miss wrapper would never fire.
			id, createErr := d.docker.Create(loopCtx, create)
			switch {
			case createErr == nil:
				return id, nil
			case errors.Is(createErr, errNameConflict):
				lastReason = "create still conflicts after the name freed"
			case ctx.Err() == nil && loopCtx.Err() != nil:
				// The loop deadline cut the create short: report the timeout below.
				lastReason = fmt.Sprintf("create failed: %v", createErr)
			default:
				return "", createErr
			}
		case inspectErr != nil:
			lastReason = fmt.Sprintf("inspect failed: %v", inspectErr)
		case info.Labels[labelWorkerID] != d.workerID:
			return "", fmt.Errorf("declined conflict resolution: conflicting container not owned by this worker: %w", conflict)
		case info.Running:
			return "", unavailable(fmt.Errorf("declined conflict resolution: conflicting container is running: %w", conflict))
		default:
			if removeErr := d.docker.Remove(loopCtx, info.ID); removeErr != nil && !errors.Is(removeErr, errRemovalInProgress) {
				lastReason = fmt.Sprintf("remove failed: %v", removeErr)
			}
		}

		// Wait one poll interval for the name to free, honoring the deadline and
		// ctx cancellation.
		poll := time.NewTimer(d.conflictPoll)
		select {
		case <-loopCtx.Done():
			poll.Stop()
			if ctx.Err() != nil {
				return "", fmt.Errorf("conflict resolution cancelled (%s): %w", lastReason, ctx.Err())
			}
			return "", unavailable(fmt.Errorf("conflict resolution timed out (%s): %w", lastReason, conflict))
		case <-poll.C:
		}
	}
}

// logBufferLines bounds the per-instance captured-log buffer; matches the
// now-removed host-process driver's posture (drop-oldest + dropped-count marker, issue #96).
const logBufferLines = 256

// containerStateRunning is the Engine's container-state string for a running
// container (the State field /containers/json reports). The sweep gracefully
// stops a running orphan before removing it (issue #336).
const containerStateRunning = "running"

// Sweep removes leftover containers labelled for this Worker, recovering from a
// crash that left a server's container running or stopped. It is called once at
// startup before any server is launched; the deterministic name plus the
// worker-id label scope it to this Worker's own containers so it never touches
// unrelated ones.
//
// A RUNNING orphan is stopped gracefully first, so the MC server's shutdown hook
// saves the world before the container goes away; a plain force-remove would
// SIGKILL it and lose unsaved data (issue #336). The stop follows the same rule as
// a graceful stop of a tracked server (issue #3445, stopWatch): SIGTERM, then a
// wait that lasts while the orphan's world keeps being written, and a SIGKILL only
// once the world has gone the idle window without a write or the stop's cap has
// passed. The world is the working set bind-mounted at the container's working
// directory (Container.WorkingDir). An orphan whose working set cannot be found,
// or a driver with no WorldProgress, gets the fixed StopTimeout grace of a
// `docker stop` instead, with a WARN, since that grace can cut a slow save short.
//
// The orphans are swept concurrently, so a boot with several saving orphans waits
// one cap rather than one per orphan. A stop failure does not leak the container:
// the remove runs regardless, and the stop error is surfaced in the joined result.
// Exited/created orphans are force-removed directly (no graceful stop).
// Removal/stop errors for individual containers are returned joined so the caller
// can log them, but a partial sweep does not block startup.
//
// It also returns, once per server, the server id (the server-id label) of every
// server whose containers it swept without an error, so the Worker can report
// those servers stopped after it registers (issues #3486, #3514). A server counts
// only when EVERY container listed under its id was stopped (if running) and
// removed cleanly: a Forge server can leave its installer beside its launch
// container, and removing one says nothing about the other. Any stop or remove
// error leaves the server out, so a failed sweep reports only what it finished
// and never a server that may still be running.
//
// Each daemon call runs under a deadline derived from ctx so a wedged daemon
// cannot block worker startup indefinitely (issue #338): the startup Sweep is
// invoked with context.Background() and the EngineClient has no http.Client
// timeout, so without these bounds a hung daemon would hang startup forever. The
// watched stop runs under the stop's cap plus stopDeadlineGrace and its kill under
// stopKillCallTimeout; the fixed-grace stop gets StopTimeout + a margin (the
// daemon needs the full grace to escalate to SIGKILL); list/remove get the margin
// alone. A healthy daemon answers each call well inside its deadline, so the bound
// never fires on the success path.
func (d *Driver) Sweep(ctx context.Context) ([]string, error) {
	listCtx, cancel := context.WithTimeout(ctx, d.sweepCallMargin)
	containers, err := d.docker.List(listCtx, labelWorkerID, d.workerID)
	cancel()
	if err != nil {
		return nil, fmt.Errorf("containerdriver: list orphans: %w", err)
	}
	errs := make([]error, len(containers))
	var wg sync.WaitGroup
	for n, c := range containers {
		wg.Go(func() { errs[n] = d.sweepContainer(ctx, c) })
	}
	wg.Wait()
	// A server is clean only if every one of its containers was swept without an
	// error: a Forge server can leave an installer beside its launch container.
	var ids []string
	clean := map[string]bool{}
	for n, c := range containers {
		id := c.Labels[labelServerID]
		if id == "" {
			continue
		}
		if _, seen := clean[id]; !seen {
			ids = append(ids, id)
			clean[id] = true
		}
		clean[id] = clean[id] && errs[n] == nil
	}
	var swept []string
	for _, id := range ids {
		if clean[id] {
			swept = append(swept, id)
		}
	}
	return swept, errors.Join(errs...)
}

// sweepContainer stops one orphan if it is running, then removes it.
func (d *Driver) sweepContainer(ctx context.Context, c Container) error {
	var errs []error
	if c.State == containerStateRunning {
		// Best-effort save-on (issue #1710): a worker crash mid-snapshot may have
		// left auto-save disabled via the quiesce bracket's save-off. Issuing save-on
		// before stop ensures the MC server's shutdown hook (triggered by the SIGTERM)
		// can auto-save the world. Failure is logged and does not block the stop — the
		// pre-fix behavior was no save-on at all.
		d.sweepSaveOn(ctx, c.Name, c.Labels[labelMCVersion], c.Labels[labelRCONPort], c.Ports)
		if _, err := d.sweepStop(ctx, c, "sweep: the worker is shutting down; abandoning the orphan's stop without a kill, "+
			"so it keeps running until the next boot's sweep"); err != nil {
			errs = append(errs, fmt.Errorf("stop %s (%s): %w", c.Name, c.ID, err))
		}
	}
	removeCtx, cancel := context.WithTimeout(ctx, d.sweepCallMargin)
	err := d.docker.Remove(removeCtx, c.ID)
	cancel()
	if err != nil {
		errs = append(errs, fmt.Errorf("remove %s (%s): %w", c.Name, c.ID, err))
	}
	return errors.Join(errs...)
}

// sweepStop stops a running orphan under the graceful stop's rule (issue #3445):
// SIGTERM, a wait while its world keeps being written (stopWatch), and a SIGKILL
// at the idle window or the cap. Without a working set to watch it falls back to
// a fixed-grace `docker stop`.
//
// The kill this stop sends after the idle window or at the cap is the case where
// the orphan's shutdown save is cut short, which can leave the stop-leg snapshot
// unpadded (live-format) regions (issue #927), so it is logged at WARN with why
// and when the world was last written.
//
// A Worker that shuts down mid-sweep cancels ctx, and the stop is abandoned with
// no kill: the orphan keeps running until the next boot's sweep (issue #3515).
// abandoned is the WARN logged then, which states that consequence for the
// caller; removeLeftover's stop is abandoned when its own bound runs out. The
// other two WARNs, the fixed-grace fallback's and the kill's, keep their
// `sweep:` text when removeLeftover stops a leftover.
//
// ended reports that the container is known to have stopped: it exited, the
// fixed-grace stop succeeded, or the kill went through. A failed SIGTERM request
// followed by a kill that went through returns ended with that request's error.
func (d *Driver) sweepStop(ctx context.Context, c Container, abandoned string) (bool, error) {
	if c.WorkingDir == "" || d.worldProgress == nil {
		d.logger.Warn("sweep: no working set to watch for this orphan; stopping it with the fixed grace, "+
			"which can cut a shutdown save short",
			"container", c.Name, "grace", d.stopTimeout)
		stopCtx, cancel := context.WithTimeout(ctx, d.stopTimeout+d.sweepCallMargin)
		defer cancel()
		err := d.docker.Stop(stopCtx, c.ID, d.stopTimeout)
		return err == nil, err
	}
	stopCtx, cancel := context.WithTimeout(ctx, d.stopCap+stopDeadlineGrace)
	defer cancel()
	exited := make(chan struct{})
	go func() {
		// A Wait that errors says nothing about the exit; the rule still ends the
		// wait at the idle window or the cap.
		if _, err := d.docker.Wait(stopCtx, c.ID); err == nil {
			close(exited)
		}
	}()
	requested := d.now()
	w := newStopWatch(d.stopRule, exited, d.worldProgress(c.WorkingDir))
	// A SIGTERM request that errors does not prove no SIGTERM landed, so the wait
	// follows the same rule whatever it returned (as in instance.Stop).
	termErr := d.docker.Terminate(stopCtx, c.ID)
	reason := w.wait(stopCtx)
	if reason == "" {
		return true, nil
	}
	if err := ctx.Err(); err != nil {
		d.logger.Warn(abandoned, "container", c.Name, "elapsed", d.now().Sub(requested))
		return false, errors.Join(termErr, fmt.Errorf("stop abandoned: %w", err))
	}
	d.logger.Warn("sweep: the orphan did not exit after SIGTERM; killing it",
		append([]any{"container", c.Name}, w.escalationArgs(requested, reason)...)...)
	killCtx, killCancel := context.WithTimeout(ctx, stopKillCallTimeout)
	defer killCancel()
	if err := d.docker.Kill(killCtx, c.ID); err != nil {
		return false, errors.Join(termErr, fmt.Errorf("kill: %w", err))
	}
	return true, termErr
}

// sweepSaveOn issues a best-effort RCON save-on to a running orphan container
// before it is stopped (issue #1710). A worker crash mid-snapshot leaves the MC
// server with auto-save disabled; restoring it before the SIGTERM ensures the
// shutdown save captures the world. Install containers (suffix "-install") are
// skipped — they are not MC servers. Failure is logged and never blocks the stop.
//
// mcVersion comes from the container's own mc-version label, which is the only
// place left to read it: the Worker this sweep cleans up after crashed, taking
// the StartServer command with it. It decides the charset the server.properties
// this dial reads its RCON password from is decoded in (issue #3116) — without
// it a 1.20+ server's non-ASCII password reads as latin-1, auth fails, and the
// stop below runs with auto-save still off. A container labelled by an older
// Worker carries no version and falls back to latin-1, the reader that Worker
// itself used.
//
// rconPort comes from the container's rcon-port label for the same reason: it is
// the RCON port the container was created with, which is where its server
// listens, while the rcon.port its server.properties names now is whatever the
// server's own code last wrote there (issue #4513). A container without the
// label is stopped without the save-on. With no network configured the dial goes
// to the host port the daemon published that container port on (published), a
// port it assigned at the start (issue #4746); a container that publishes none is
// stopped without the save-on too.
func (d *Driver) sweepSaveOn(ctx context.Context, containerName, mcVersion, rconPort string, published []PortMapping) {
	if d.openControl == nil || d.scratchDir == "" {
		return
	}
	serverID := d.serverIDFromName(containerName)
	if serverID == "" {
		return
	}
	// Skip install containers — they are not MC servers.
	if strings.HasSuffix(serverID, "-install") {
		return
	}
	port, err := strconv.Atoi(rconPort)
	if err != nil {
		d.logger.Warn("sweep save-on: the container records no RCON port; stopping without restore",
			"server_id", serverID)
		return
	}
	if d.network == "" {
		if port, err = publishedRCONPort(published, port); err != nil {
			d.logger.Warn("sweep save-on: the container publishes no RCON port; stopping without restore",
				"server_id", serverID, "error", err)
			return
		}
	}
	spec := execution.InstanceSpec{
		ServerID:         serverID,
		WorkingDir:       filepath.Join(d.scratchDir, serverID),
		MinecraftVersion: mcVersion,
	}
	saveOnCtx, cancel := context.WithTimeout(ctx, d.sweepCallMargin)
	defer cancel()
	ctrl, err := d.openControl(saveOnCtx, spec, rconDialAddr(d.networkHost(serverID), port))
	if err != nil {
		d.logger.Warn("sweep save-on: open rcon failed; stopping without restore",
			"server_id", serverID, "error", err)
		return
	}
	defer func() { _ = ctrl.Close() }()
	if _, err := ctrl.Execute(saveOnCtx, "save-on"); err != nil {
		d.logger.Warn("sweep save-on: save-on failed; stopping without restore",
			"server_id", serverID, "error", err)
	}
}

// serverIDFromName extracts the server ID from a Docker container name. Docker
// List returns names prefixed with "/" (e.g. "/mcsd-abc123"). Returns empty when
// the name does not match the expected prefix.
func (d *Driver) serverIDFromName(name string) string {
	// Strip the leading "/" Docker prefixes.
	name = strings.TrimPrefix(name, "/")
	if !strings.HasPrefix(name, containerNamePrefix) {
		return ""
	}
	return strings.TrimPrefix(name, containerNamePrefix)
}

// labels are attached to every container: a worker-id label scopes the orphan
// sweep, a server-id label identifies the server, and an mc-version label
// records the Minecraft version, which the sweep needs after a crash took the
// StartServer command that carried it (issue #3116).
func (d *Driver) labels(serverID, mcVersion string) map[string]string {
	return map[string]string{
		labelWorkerID:  d.workerID,
		labelServerID:  serverID,
		labelMCVersion: mcVersion,
	}
}

// containerWorkDir is the in-container path the working dir is bind-mounted to
// and the server's working directory.
const containerWorkDir = "/data"

// containerCmd builds the in-container command (exec form) from a launch argv:
// the base image provides the `java` binary, so the command is `java` followed by
// the resolved JVM arguments. The argv is built by execution.BuildLaunchPlan
// against the in-container path resolver, so paths are already /data-relative.
//
// It also gives the JVM a home. The run-as uid has no passwd entry in the Java
// images, and a JVM up to 17 then reports user.home as the literal "?" — which
// libraries resolve against the working dir, leaving a "?" directory (the Forge
// installer's JNA cache, measured) in the working set and so in every snapshot.
// /tmp is in the container's own filesystem: writable by any uid and discarded
// with the container, as /root was while the server ran as root (issue #2600).
func containerCmd(args []string) []string {
	return append([]string{"java", "-Duser.home=" + containerHomeDir}, args...)
}

// containerHomeDir is the user.home every server JVM is launched with.
const containerHomeDir = "/tmp"

// memoryLimitBytes converts the per-server memory ceiling from mebibytes (the
// InstanceSpec unit, issue #706) to bytes for the Docker host-config Memory
// field (issue #707). A zero ceiling stays zero — no constraint.
func memoryLimitBytes(limitMB uint32) int64 {
	return int64(limitMB) * 1024 * 1024
}

// cpuShares converts the per-server CPU allocation from millicores (the
// InstanceSpec unit, issue #723) to a Docker relative CPU weight (issue #724),
// at Docker's baseline of 1024 shares = 1 core: round(millis * 1024 / 1000) (so
// 2000m → 2048). An unset allocation (0) keeps the fixed default weight
// (gameServerCPUShares), preserving the pre-#724 behavior for existing servers.
// The result is a SOFT share that only arbitrates contention; no hard CPU quota
// (NanoCpus) is set.
func cpuShares(cpuMillis uint32) int64 {
	if cpuMillis == 0 {
		return gameServerCPUShares
	}
	return (int64(cpuMillis)*1024 + 500) / 1000
}

// instance is one running container. Across a Forge install+launch it owns two
// containers in succession (the install container, then the launch container);
// containerID is the current one, guarded by mu (issue #305).
type instance struct {
	spec        execution.InstanceSpec
	docker      dockerAPI
	containerID string
	// image/network/gameBindIP/labels/createFn carry what superviseInstall needs to
	// create the launch container after the install container exits (issue #305).
	image       string
	network     string
	gameBindIP  string
	labels      map[string]string
	createFn    func(ctx context.Context, spec execution.InstanceSpec, create CreateSpec) (string, error)
	openControl controlFunc

	// installArgs is the installer step of the start's plan, which every install
	// attempt runs.
	installArgs []string
	// installerFingerprint is the fingerprint of the installer installArgs runs,
	// which a completed install records (issue #4058).
	installerFingerprint string
	// cleanBeforeInstallFn is Driver.cleanBeforeInstall, which an install retry
	// runs before its container is created.
	cleanBeforeInstallFn func(ctx context.Context, spec execution.InstanceSpec) error

	// installCtx is what superviseInstall creates its containers under — the
	// install retry and the launch container, each of which first waits for the
	// working-set lock and walks the working set (issue #3371). endInstall cancels
	// it the moment a Stop is requested, so neither the wait nor the walk goes on
	// for an instance that is being stopped; nothing else ends the supervisor
	// early, as before. It carries no deadline: the same walk under Start has none
	// either, and a working set that takes long to walk still has to be handed
	// over before its server can run.
	installCtx context.Context
	endInstall context.CancelFunc
	// rconHost is the host the instance's RCON connections dial: empty for the
	// host loopback, the container name when a user-defined network is configured.
	rconHost string
	// launched is the driver's record of the ports each started launch container
	// is dialed at; the instance's RCON connections dial its RCON port (issues
	// #4513, #4746).
	launched *launchPorts
	// stopRule is the stop's escalation rule and clock, the driver's (issue #3436;
	// see stopWatch).
	stopRule
	// handOffs is the driver's registry of stops in flight (HandOffStops).
	handOffs *stopHandOffs
	// flushTimeout bounds the pre-stop flush preFallback (issue #2622).
	flushTimeout time.Duration
	// readinessTimeout bounds the hold-on-starting wait before falling back to
	// running (issue #345).
	readinessTimeout time.Duration
	// exitRemoveTimeout bounds the removal of a container the instance is done
	// with (removeContainer, issues #3610 and #3622).
	exitRemoveTimeout time.Duration
	// installStartTimeout bounds superviseInstall's docker start of a retry
	// installer or the post-install launch (issue #3622).
	installStartTimeout time.Duration
	// unremoved is the Driver's record of containers failed starts left behind
	// (issue #3645).
	unremoved *unremovedStarts
	// installLogDrainTimeout bounds the wait for an exited installer's log follow
	// (installLogFollow.finish, issue #3644).
	installLogDrainTimeout time.Duration
	// exitLogDrainTimeout bounds the wait for a crashed server's log follow
	// (drainLogs, issue #3283).
	exitLogDrainTimeout time.Duration
	// logger records the graceful-stop -> kill escalation at WARN (issue #927), so a
	// stop that timed out (leaving the world's regions unpadded for the stop-leg
	// snapshot) is diagnosable. Never nil: Start copies the Driver's logger, which
	// defaults to a discard handler.
	logger *slog.Logger

	events chan execution.StatusEvent
	// exited is closed by terminate once the instance has reached a terminal
	// state; a stop's wait (stopWatch.wait) selects on it.
	exited chan struct{}

	// logPump captures the demuxed container log stream; logWG tracks the capture
	// goroutine and logCancel ends its follow on container exit.
	logPump   *execution.LogPump
	logWG     sync.WaitGroup
	logCancel context.CancelFunc
	// launchScan is what the launch container's output said about why the server
	// might not run (issue #3283). The capture goroutine writes it; supervise reads
	// it once that goroutine has returned (drainLogs).
	launchScan launchOutputScan

	// beforeLaunch is a test-only hook fired inside superviseInstall after the
	// launch container is created but immediately before the latch-check-and-start
	// critical section, so a test can drive a Stop into the exact
	// install-exit→launch window the section must close (issue #306). Nil in
	// production.
	beforeLaunch func()

	// beforeRetryStart is a test-only hook fired inside superviseInstall after the
	// retry install container is created but before the latch-check-and-start
	// critical section, so a test can drive a Stop into the exact retry-setup
	// window (issue #1987). Nil in production.
	beforeRetryStart func()

	// beforeReadyPublish is a test-only hook fired inside awaitReady after
	// state is set to Running but before emitLocked publishes the event, under
	// i.mu. A test spawns Stop here; pre-fix Stop could interleave (the lock was
	// released between state write and emit), post-fix Stop blocks on the held
	// lock (issue #2022). Nil in production.
	beforeReadyPublish func()

	// beforeSurvivedReset is a test-only hook fired inside Stop after the post-kill
	// confirm wait times out but before re-acquiring the lock to reset the latch, so
	// a test can drive the container exit (and supervise) into the exact window the
	// survived-kill restore must not stomp (issue #392). Nil in production.
	beforeSurvivedReset func()

	// installLogSink is a test-only hook that wraps the opened forge-install.log
	// before the install follow writes to it, so a test can stand in for a write
	// the filesystem fails (issue #3744). Nil in production.
	installLogSink func(f *os.File) installLogFile

	// metricsMu guards the cached metrics RCON connection reused across player-count
	// samples (issue #1622). It is a dedicated lock — never i.mu — held only for the
	// duration of a sample's dial+"list" or the terminal close, so a slow RCON round
	// trip cannot stall the state machine (Status/Stop/supervise). The connection is
	// kept separate from the console-command and graceful-stop RCON paths (each of
	// which dials its own transient connection), so no cross-path locking arises.
	metricsMu sync.Mutex
	// metricsControl is the persistent RCON connection player-count sampling reuses;
	// nil before the first dial and after a poisoned connection is discarded. The
	// rcon client is not safe for concurrent use and poisons itself on any Execute
	// error, so access is serialized by metricsMu and a broken connection is
	// discarded to force a redial on the next sample.
	metricsControl execution.ServerControl
	// metricsOpenErr is the cause (openFailureCause) of the last logged player-count
	// RCON open failure, cleared by a successful open. A failure with the same cause
	// is not logged again, so a persistent one (a refused server.properties, issue
	// #3345) costs one line rather than one per metrics tick. Guarded by metricsMu.
	metricsOpenErr string
	// metricsClosed latches once the instance terminates and closeMetricsControl has
	// run, so a late in-flight sample does not redial a connection nobody would
	// close.
	metricsClosed bool

	mu sync.Mutex
	// state is written under mu, where it is read with the fields beside it, and
	// read without mu by Status, which must never wait: mu is held across Docker
	// calls such as a Forge launch's Start (issue #3587).
	state    atomic.Int32
	stopping bool
	// stopRequested is a sticky record that a Stop was ever requested. Unlike
	// stopping (which the survived-kill failure path resets so a retry re-runs the
	// escalation, issue #253), it is never cleared, so supervise reports the
	// eventual exit as stopped — not a spurious crash — even when the container
	// survived the kill window and then died after the latch reset (issue #257).
	stopRequested bool
	// exitObserved is set by supervise under the lock the moment it observes the
	// container exit, before recording the terminal state. The survived-kill restore
	// checks it under the same lock and skips the reset when set, so it cannot stomp
	// a terminal state supervise reached during the post-kill wait window (#392).
	exitObserved bool
	closed       bool
	// terminalLatched is set by emit the first time a terminal state is published.
	// Once latched, emit drops any later non-terminal event: awaitReady's running
	// and Stop's stopping can race past supervise's stopped|crashed, and a
	// latest-wins consumer would otherwise transiently report a dead container as
	// running/stopping. The latch is read and set under i.mu, which emit already
	// holds, so the terminal emit and these post-terminal emits are serialized
	// (issue #835).
	terminalLatched bool
	// terminal is the first terminal event, recorded by terminate under mu before
	// the state and the emit, and read without mu by Terminal (execution.Instance,
	// issue #3597). Once set, terminate is a no-op (issue #3652).
	terminal atomic.Pointer[execution.StatusEvent]
}

// setContainerID records the instance's current container under the lock (the
// install container during the install phase, the launch container after).
func (i *instance) setContainerID(id string) {
	i.mu.Lock()
	i.containerID = id
	i.mu.Unlock()
}

// currentContainerID returns the instance's current container id under the lock.
func (i *instance) currentContainerID() string {
	i.mu.Lock()
	defer i.mu.Unlock()
	return i.containerID
}

// beginLaunch wires the launch container's log capture, marks the instance
// running, and starts the exit supervisor. It is the shared tail of a direct
// launch and a post-install launch, so a Forge install+launch reaches running
// through the same path as a plain start (issue #305).
func (i *instance) beginLaunch(id string) {
	i.setContainerID(id)
	i.beginLaunchTail(id)
}

// beginLaunchTail wires log capture, starts the exit supervisor, and holds
// StateStarting until the server reports readiness (the startup-complete log
// marker) before transitioning to running (issue #345). superviseInstall calls
// it after publishing and starting the launch under the latch lock, so the
// publish and the stopping re-check stay one critical section (issue #306).
func (i *instance) beginLaunchTail(id string) {
	// Follow the container's multiplexed log stream into the per-instance pump.
	// The follow is bound to logCtx so supervise can end it on container exit;
	// supervise then waits on logWG before closing the pump (FR-MON-2).
	logCtx, logCancel := context.WithCancel(context.Background())
	i.mu.Lock()
	i.logCancel = logCancel
	i.mu.Unlock()
	i.logWG.Add(1)
	go i.captureLogs(logCtx, id)

	go i.supervise()
	go i.awaitReady()
}

// awaitReady holds StateStarting until the server's startup-complete log marker
// appears (RCON is listening by then), the readiness fallback elapses, or the
// container exits first; only the first two transition to running (issue #345).
// The transition is gated under the lock on the instance still being in
// StateStarting, so a container that crashed while booting (supervise set
// crashed) or a Stop that latched stopping is never overwritten with running.
func (i *instance) awaitReady() {
	if !execution.WaitReady(i.logPump.Ready(), i.exited, i.readinessTimeout) {
		return // the container exited first; supervise owns the terminal state.
	}
	i.mu.Lock()
	defer i.mu.Unlock()
	if execution.ServerState(i.state.Load()) != execution.StateStarting {
		return
	}
	i.state.Store(int32(execution.StateRunning))
	if i.beforeReadyPublish != nil {
		i.beforeReadyPublish()
	}
	i.emitLocked(execution.StateRunning, "", execution.CrashReasonUnspecified)
}

// superviseInstall waits for the supervised install container to exit, captures
// its output to logs/forge-install.log alongside the wait (a stalled log stream
// cannot hold back the exit, issue #3644), then creates+starts the launch
// container as the SAME instance (issue #305). On a non-zero install exit the
// instance goes crashed and no launch container is created; a Stop that
// terminated the install container reports stopped. Every crash of the install
// itself carries a CrashReason, so a client can tell it from a runtime crash and point at the
// install log (issue #1093). The install container is removed once its fate is
// decided (in every terminal branch, and after the launch is published): keeping
// it as the current container until then gives a concurrent Stop a valid target
// through the install-exit→launch handoff window (issue #306). Its distinct name
// (mcsd-<id>-install) means the launch create never contends with it. Each
// removal, and each docker start under the lock, is bounded (removeContainer,
// startInstallPhase), so a stalled daemon cannot hold back the terminal, the
// event stream or a Stop (issue #3622).
//
// Retry-publish invariant (issue #1987): the retry container is created outside
// the lock, then {stop re-check, docker.Start, containerID publish,
// exitObserved reset} form one critical section — mirroring the install→launch
// handoff (issue #306). This prevents Stop from capturing a stale containerID
// and returning false success against a removed container while the retried
// installer keeps running.
func (i *instance) superviseInstall(installID string) {
	// Every crash detail opens with the loader the install is for (issue #4986).
	loader := strings.ToLower(i.loader())
	// Retry loop: on a non-zero install exit, clean artifacts and re-run the
	// install container up to maxInstallRetries additional times before giving
	// up (issue #1128). Transport-error re-attach is per-attempt (issue #881).
	var (
		exitCode int64
		waitErr  error
		// exitUnknown is set when the attempt's container was gone with its exit
		// status lost (below).
		exitUnknown bool
	)
	// One log for the whole install: emptied here, as the start's install begins,
	// and kept across its retries (issue #3282).
	sequenceLog := i.startInstallLog()
	defer sequenceLog.close()
	for attempt := 0; ; attempt++ {
		follow := i.followInstallOutput(installID, sequenceLog)

		// Re-attach on transport errors the same way supervise does: a daemon
		// blip does not mean the install container died (issue #881).
		//
		// recovered is the exited container's own record when the Wait result was
		// lost to such a blip: Wait then returned no exit status at all, so the one
		// the daemon kept on the container stands in for it and the attempt is
		// judged like any other (issue #1093). A container already gone has no
		// record; its exit status stays unknown, the stale transport error is
		// dropped, and the re-plan's artifact check decides (issue #895). Nothing
		// says such an install completed, so it is launched but not recorded as
		// complete (issue #3355).
		var recovered *ContainerInfo
		exitUnknown = false
		for {
			exitCode, waitErr = i.docker.Wait(context.Background(), installID)
			if waitErr == nil {
				break
			}
			if !isTransportError(waitErr) {
				break
			}
			if exited, info, found := i.exitAfterTransportError(installID); exited {
				exitCode, waitErr, exitUnknown = 0, nil, !found
				if found {
					exitCode, recovered = info.ExitCode, &info
				}
				break
			}
			time.Sleep(waitTransportProbeInterval)
		}

		i.mu.Lock()
		// Mark the install exit observed so the survived-kill restore, re-acquiring
		// the lock, skips its reset rather than stomping the terminal state set
		// below (mirrors supervise's exitObserved guard, issue #595/#392). Read
		// the sticky stop intent: a container that survived the kill window and
		// then died after the latch was reset is still a requested stop, so report
		// stopped (mirrors issue #257).
		//
		// Observing the exit is the cutoff for stop intent, as in supervise: only a
		// Stop latched by now makes this attempt's exit a stop. A Stop that arrives
		// later, during the log drain below, does not turn a failure this attempt
		// already produced (an explained one, or the last retry's) into stopped;
		// Stop returns nil once that crash is published. It still keeps anything
		// further from starting: the retry and launch paths re-read the stop intent
		// and report stopped (issue #3667).
		i.exitObserved = true
		stopping := i.stopRequested
		i.mu.Unlock()

		// The attempt's log is complete before anything reads it or appends to it:
		// the failure explanation, the next attempt and the launch.
		scan := follow.finish(i.installLogDrainTimeout)

		if stopping {
			i.removeContainer(installID)
			i.finishTerminal(execution.StateStopped, "")
			return
		}

		// A Wait that returned cleanly reports the installer's own exit code, and
		// only exit 0 is a successful install: the daemon answers a non-zero exit
		// with a nil error too (issue #1093).
		if waitErr == nil && exitCode == 0 {
			break // install succeeded, proceed to re-plan
		}

		// Install failed. A failure the Worker can explain is deterministic — the
		// same memory limit or Java runtime fails the next attempt the same way —
		// so it is reported at once instead of being retried (issue #1093). The
		// container is inspected before it is removed, unless the recovery above
		// already did.
		oomKilled := false
		if recovered != nil {
			oomKilled = recovered.OOMKilled
		} else {
			oomKilled = i.oomKilled(installID)
		}
		reason, detail, explained := i.explainInstallFailure(scan, oomKilled)
		i.removeContainer(installID)
		if explained {
			i.finishInstallCrash(reason, detail)
			return
		}

		// Anything else may be transient. Can we retry?
		if attempt >= maxInstallRetries {
			failure := fmt.Sprintf("installer exited with code %d", exitCode)
			if waitErr != nil {
				failure = waitErr.Error()
			}
			i.finishInstallCrash(execution.CrashReasonForgeInstallFailed,
				fmt.Sprintf("%s install failed after %d attempts: %s", loader, attempt+1, failure))
			return
		}

		// Backoff before retry, polling for Stop so a concurrent Stop is
		// observed promptly rather than sleeping the full backoff (issue #1128).
		if i.installBackoffOrStopping(installRetryBackoff[attempt]) {
			i.finishTerminal(execution.StateStopped, "")
			return
		}

		// Re-check stopRequested after backoff: a Stop may have arrived in the
		// window between Remove and the backoff start that was too late for
		// the backoff polling to observe (issue #1128). Use the sticky
		// stopRequested, consistent with installBackoffOrStopping (issue #1442).
		i.mu.Lock()
		stopping = i.stopRequested
		i.mu.Unlock()
		if stopping {
			i.finishTerminal(execution.StateStopped, "")
			return
		}

		// Clean stale artifacts and create (but do not start) the retry container
		// outside the lock (issue #1127). The latch re-check, Start, containerID
		// publish, and exitObserved reset are one critical section — mirroring the
		// install→launch handoff (issue #306) — so a Stop racing this window either
		// wins the lock first (aborting and removing the unstarted container) or
		// blocks for the one Start call and then acts on the already-started retry
		// container. There is therefore no published-but-unstarted sub-window for
		// Stop to mishandle (issue #1987).
		newID, err := i.createInstallRetryContainer()
		if err != nil {
			if i.stopWasRequested() {
				// The Stop that cancelled the create is what ended it.
				i.finishTerminal(execution.StateStopped, "")
				return
			}
			i.finishInstallCrash(execution.CrashReasonForgeInstallFailed, loader+" install retry failed: "+err.Error())
			return
		}
		if i.beforeRetryStart != nil {
			i.beforeRetryStart()
		}
		i.mu.Lock()
		if i.stopRequested {
			i.mu.Unlock()
			i.removeContainer(newID)
			i.finishTerminal(execution.StateStopped, "")
			return
		}
		if err := i.startInstallPhase(newID); err != nil {
			i.mu.Unlock()
			i.removeFailedStart(newID, err)
			i.finishInstallCrash(execution.CrashReasonForgeInstallFailed, loader+" install retry failed: "+err.Error())
			return
		}
		i.containerID = newID
		i.exitObserved = false
		i.mu.Unlock()
		installID = newID
	}

	// The install exited cleanly. A Stop that arrived after the wait returned
	// but before the re-plan still wins — report stopped and clean up. Read the
	// sticky stopRequested, consistent with the in-loop check (issue #595).
	i.mu.Lock()
	stopping := i.stopRequested
	i.mu.Unlock()
	if stopping {
		i.removeContainer(installID)
		i.finishTerminal(execution.StateStopped, "")
		return
	}

	paths := containerPathResolver(i.spec.WorkingDir, i.logger.With("server_id", i.spec.ServerID))
	launchArgs, found, err := execution.ForgeInstalledLaunch(i.spec, paths)
	if err != nil {
		i.removeContainer(installID)
		i.finishInstallCrash(execution.CrashReasonForgeInstallFailed, loader+" re-plan after install failed: "+err.Error())
		return
	}
	if !found {
		i.removeContainer(installID)
		i.finishInstallCrash(execution.CrashReasonForgeInstallFailed, loader+" install produced no args file")
		return
	}
	// An install that exited 0 completed: record it with its installer, so the
	// next start with that installer launches what it left instead of installing
	// again (issues #3355, #4058). A record not written costs that next start an
	// install and nothing else, so the launch goes ahead.
	if !exitUnknown {
		if err := markForgeInstalled(i.spec.WorkingDir, i.installerFingerprint); err != nil {
			i.logger.Warn("forge install not recorded as complete; the next start installs again",
				"server_id", i.spec.ServerID, "err", err)
		}
	}

	// Create the launch container outside the lock: the create rides the Docker API
	// and may run the #233 wait-for-name-free loop, so it must not block a
	// concurrent Stop. The launch name differs from the install name, so the create
	// does not contend with the still-present install container; the install
	// container is removed only after the launch decision, so until then it remains
	// the current container and a concurrent Stop has a valid target (issue #306).
	// The created launch container is not started yet.
	id, gamePort, rconPort, err := i.createLaunchContainer(launchArgs)
	if err != nil {
		i.removeContainer(installID)
		if i.stopWasRequested() {
			// The Stop that cancelled the create is what ended it.
			i.finishTerminal(execution.StateStopped, "")
			return
		}
		i.finishTerminal(execution.StateCrashed, loader+" launch after install failed: "+err.Error())
		return
	}

	if i.beforeLaunch != nil {
		i.beforeLaunch()
	}

	// The latch re-check, the publish, and the start are one critical section
	// (issue #306). Holding the lock across the single docker start (not the
	// expensive create above) is the container analogue of the now-removed host-process driver
	// holding the lock across cmd.Start: a Stop racing this window either wins the
	// lock first — observed below, aborting and removing the unstarted launch
	// container — or blocks for the one start call and then acts on the
	// already-started launch. There is therefore no published-but-unstarted
	// sub-window for Stop to mishandle. The read of the RCON host port the start
	// assigned is in it too, so a Stop that acts on the launch dials RCON where the
	// launch holds it (issue #4746).
	i.mu.Lock()
	if i.stopping {
		// A Stop won the latch after the install exited but before the launch
		// started. The current container is still the (exited) install container, so
		// Stop acts on a valid target; remove the unstarted launch container we
		// created and the install container, then report stopped. Stop's wait is
		// released by finishTerminal closing i.exited (issue #306).
		i.mu.Unlock()
		i.removeContainer(id)
		i.removeContainer(installID)
		i.finishTerminal(execution.StateStopped, "")
		return
	}
	if err := i.startInstallPhase(id); err != nil {
		i.mu.Unlock()
		i.removeFailedStart(id, err)
		i.removeContainer(installID)
		i.finishTerminal(execution.StateCrashed, loader+" launch after install failed: "+err.Error())
		return
	}
	rconDial, running, err := rconDialPort(context.Background(), i.docker, i.network, id, rconPort)
	if err != nil {
		i.mu.Unlock()
		i.removeFailedStart(id, err)
		i.removeContainer(installID)
		i.finishTerminal(execution.StateCrashed, loader+" launch after install failed: "+err.Error())
		return
	}
	if running {
		i.launched.record(i.spec.ServerID, gamePort, rconDial)
	}
	i.containerID = id
	i.mu.Unlock()

	// The launch is now the current container; reap the exited install container.
	i.removeContainer(installID)

	i.beginLaunchTail(id)
}

// stopWasRequested reports the sticky stop intent (stopRequested).
func (i *instance) stopWasRequested() bool {
	i.mu.Lock()
	defer i.mu.Unlock()
	return i.stopRequested
}

// createLaunchContainer creates (but does not start) the launch container after a
// successful install, reusing the driver's create helper through the captured
// fields, and returns the game and RCON container ports it was created with.
// Starting is deferred to the latch-guarded critical section so a Stop can
// abort the launch before it starts (issue #306). It publishes the ports as
// launchContainer does: the spec's, not what the installer, which ran the
// server's own code with the working set mounted, left in server.properties.
func (i *instance) createLaunchContainer(launchArgs []string) (id string, gamePort, rconPort int, err error) {
	gamePort, rconPort, err = specPorts(i.spec)
	if err != nil {
		return "", 0, 0, err
	}
	portMappings := []PortMapping{
		{ContainerPort: strconv.Itoa(gamePort), HostIP: i.gameBindIP, HostPort: strconv.Itoa(gamePort)},
	}
	if i.network == "" {
		portMappings = append(portMappings,
			PortMapping{ContainerPort: strconv.Itoa(rconPort), HostIP: rconBindIP})
	}
	create := CreateSpec{
		Name:             containerName(i.spec.ServerID),
		Image:            i.image,
		Cmd:              containerCmd(launchArgs),
		WorkingDir:       containerWorkDir,
		Binds:            []string{i.spec.WorkingDir + ":" + containerWorkDir},
		Ports:            portMappings,
		Network:          i.network,
		Labels:           launchLabels(i.labels, rconPort),
		MemoryLimitBytes: memoryLimitBytes(i.spec.MemoryLimitMB),
		CPUShares:        cpuShares(i.spec.CPUMillis),
	}
	id, err = i.createFn(i.installCtx, i.spec, create)
	if err != nil {
		return "", 0, 0, err
	}
	return id, gamePort, rconPort, nil
}

// installBackoffOrStopping sleeps for d in small increments, checking the
// sticky stopRequested flag between each tick so a concurrent Stop is observed
// within one tick rather than after the full delay. Returns true if a stop was
// requested (the caller should abort), false if the full delay elapsed.
// stopRequested is used instead of the transient stopping flag because a Stop
// whose kill fails or is survived clears stopping but leaves stopRequested set
// (issue #1442).
func (i *instance) installBackoffOrStopping(d time.Duration) bool {
	const tick = 50 * time.Millisecond
	remaining := d
	for remaining > 0 {
		sleep := tick
		if sleep > remaining {
			sleep = remaining
		}
		time.Sleep(sleep)
		remaining -= sleep
		i.mu.Lock()
		stopping := i.stopRequested
		i.mu.Unlock()
		if stopping {
			return true
		}
	}
	return false
}

// createInstallRetryContainer cleans the failed attempt's artifacts, then
// creates (but does not start) a new install container for a retry attempt,
// reusing the instance's captured fields. Starting is deferred to the
// latch-guarded critical section so a Stop can abort the retry before it starts
// (issue #1987). It mirrors Driver.runInstallContainer's create but omits Start,
// like createLaunchContainer for the install→launch handoff (issue #306).
//
// The retry runs the start's installer step again whatever the failed attempt
// left: with the record of a completed install removed, nothing in the working
// set reads as installed (issue #3355).
func (i *instance) createInstallRetryContainer() (string, error) {
	if err := i.cleanBeforeInstallFn(i.installCtx, i.spec); err != nil {
		return "", err
	}
	create := CreateSpec{
		Name:             installContainerName(i.spec.ServerID),
		Image:            i.image,
		Cmd:              containerCmd(i.installArgs),
		WorkingDir:       containerWorkDir,
		Binds:            []string{i.spec.WorkingDir + ":" + containerWorkDir},
		Network:          i.network,
		Labels:           i.labels,
		MemoryLimitBytes: memoryLimitBytes(i.spec.MemoryLimitMB),
		CPUShares:        cpuShares(i.spec.CPUMillis),
	}
	return i.createFn(i.installCtx, i.spec, create)
}

// installLogFollow is one install attempt's log follow, running alongside the
// wait for the installer's exit (issue #3644).
type installLogFollow struct {
	cancel context.CancelFunc
	done   chan struct{}
	// scan is set before done closes.
	scan *installOutputScan
}

// followInstallOutput starts captureInstallOutput for installID on its own
// context, which has no deadline: a healthy install's log is followed for as
// long as the installer runs.
func (i *instance) followInstallOutput(installID string, log *installLog) *installLogFollow {
	ctx, cancel := context.WithCancel(context.Background())
	f := &installLogFollow{cancel: cancel, done: make(chan struct{})}
	go func() {
		defer close(f.done)
		f.scan = i.captureInstallOutput(ctx, installID, log)
	}()
	return f
}

// finish is called once the installer's exit is observed. It gives the follow up
// to drain to reach the end of the stream, which a healthy follow does right after
// the exit, then cancels it and waits for it to return, and reports what the
// attempt's output said. The wait after the cancel has no bound of its own: the
// dockerAPI.Logs contract is that cancelling the follow's context releases its
// open and its reads (issue #3667). The follow's write to forge-install.log does
// not watch the context, but openInstallLog only hands back a regular file with a
// single name, so that write blocks only if the filesystem under the working dir
// stalls. Bounding the wait instead would leave a goroutine writing the log while
// the next attempt writes to it (installLog).
func (f *installLogFollow) finish(drain time.Duration) *installOutputScan {
	timer := time.NewTimer(drain)
	defer timer.Stop()
	select {
	case <-f.done:
	case <-timer.C:
	}
	f.cancel()
	<-f.done
	return f.scan
}

// captureInstallOutput follows the install container's log stream and writes it,
// as one attempt of the install, to the install's log (logs/forge-install.log in
// the working dir), so an operator can read the install diagnostics via the files
// API (issue #305). It is best-effort: a failure to open the stream leaves the
// attempt out of the log rather than failing the install (the install's own exit
// code is the authority on success), and a log that could not be opened
// (startInstallLog) takes no output.
//
// It returns what this attempt's output said about why it might have failed. The
// log holds earlier attempts too and drops output past its bound (issue #3282),
// so the stream — not the file — is what gets scanned (issue #1093); it is
// scanned whether or not the log could be opened, and to its end when a write to
// it fails (issue #3744). Cancelling ctx ends the follow.
func (i *instance) captureInstallOutput(ctx context.Context, installID string, log *installLog) *installOutputScan {
	scan := &installOutputScan{}
	log.beginAttempt()
	rc, err := i.docker.Logs(ctx, installID)
	if err != nil {
		return scan
	}
	defer func() { _ = rc.Close() }()
	demuxLogsTo(rc, &installLogTee{scan: scan, log: log})
	return scan
}

// installLogTee feeds the install output to the scan and to the install log.
// Unlike io.MultiWriter it never fails, and neither does the log (installLog.write),
// so the scan goes on to the end of the stream (issue #3744).
type installLogTee struct {
	scan *installOutputScan
	log  *installLog
}

func (t *installLogTee) Write(p []byte) (int, error) {
	_, _ = t.scan.Write(p)
	t.log.write(p)
	return len(p), nil
}

// The strings a failed Forge installer leaves in its output for the two failures
// the Worker explains (issue #1093). Both are the JVM's own fully qualified error
// names, so they appear only when that error was actually thrown: the installer's
// class listings spell classes with slashes ("java/lang/OutOfMemoryError").
//
//   - An installer whose heap is too small dies in a processor with
//     "java.lang.OutOfMemoryError: Java heap space" and exit 1.
//   - An installer the runtime is too old to load dies at once with
//     "java.lang.UnsupportedClassVersionError: ... Unsupported major.minor
//     version N" (or "... compiled by a more recent version of the Java Runtime")
//     and exit 1.
var (
	installOutOfMemoryMarker      = []byte("java.lang.OutOfMemoryError")
	installJavaIncompatibleMarker = []byte("java.lang.UnsupportedClassVersionError")
)

// installOutputScan is the io.Writer one install attempt's output is teed
// through: it records whether either failure marker appeared, holding back only
// enough of the stream to find a marker split across two writes.
type installOutputScan struct {
	outOfMemory      bool
	javaIncompatible bool
	tail             []byte
}

func (s *installOutputScan) Write(p []byte) (int, error) {
	buf := append(s.tail, p...)
	s.outOfMemory = s.outOfMemory || bytes.Contains(buf, installOutOfMemoryMarker)
	s.javaIncompatible = s.javaIncompatible || bytes.Contains(buf, installJavaIncompatibleMarker)
	// One byte short of the longer marker: a marker cut by the write boundary is
	// whole in the next buf, and nothing already searched is kept beyond that.
	if keep := len(installJavaIncompatibleMarker) - 1; len(buf) > keep {
		buf = buf[len(buf)-keep:]
	}
	s.tail = append(s.tail[:0], buf...)
	return len(p), nil
}

// explainInstallFailure reports the specific reason a FAILED install attempt
// failed, when the Worker can tell (issue #1093). oomKilled is the daemon's
// record of a kernel OOM kill, read off the install container before it is
// removed. Out of memory is either that record (the installer never gets to
// print anything; exit 137 alone is not enough, since any SIGKILL exits 137) or
// the JVM's own heap error in the output. ok is false for every other failure, which
// stays a generic, retryable one — a missed explanation costs a vaguer message,
// a wrong one sends the operator after the wrong fix.
func (i *instance) explainInstallFailure(scan *installOutputScan, oomKilled bool) (reason execution.CrashReason, detail string, ok bool) {
	name := i.loader()
	loader := strings.ToLower(name)
	if scan.outOfMemory || oomKilled {
		detail = loader + " install ran out of memory: no memory limit is set for this server, " +
			"so the host or the JVM's default heap was exhausted"
		if i.spec.MemoryLimitMB > 0 {
			detail = fmt.Sprintf("%s install ran out of memory: the installer did not fit in the server's "+
				"%d MiB memory limit; raise the limit and start the server again", loader, i.spec.MemoryLimitMB)
		}
		return execution.CrashReasonForgeInstallOutOfMemory, detail, true
	}
	if scan.javaIncompatible {
		return execution.CrashReasonForgeInstallJavaIncompatible, fmt.Sprintf(
			"%s install failed: the installer cannot run on the Java runtime selected for Minecraft %s "+
				"(image %s): java.lang.UnsupportedClassVersionError, the runtime is older than this %s version needs",
			loader, i.spec.MinecraftVersion, i.image, name), true
	}
	return execution.CrashReasonUnspecified, "", false
}

// loader names the loader the spec's install phase installs, "Forge" or
// "NeoForge", for the crash details a user reads (issue #4986). It comes from the
// launch mode alone, never from the working set.
func (i *instance) loader() string {
	if i.spec.LaunchMode == execution.LaunchModeNeoForgeArgsfile {
		return "NeoForge"
	}
	return "Forge"
}

// oomKilled reports whether the daemon recorded an OOM kill for the exited
// container. It is best-effort and bounded like the other post-exit probes: an
// unreachable daemon or an already-gone container is "not known to be", never a
// guess.
func (i *instance) oomKilled(id string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), waitTransportProbeDeadline)
	defer cancel()
	info, err := i.docker.Inspect(ctx, id)
	return err == nil && info.OOMKilled
}

// finishTerminal records a terminal state reached during the install phase (no
// launch container started), emits it, and closes the event/exited channels so
// the manager's pump and any in-flight Stop wait observe the end (issue #305).
func (i *instance) finishTerminal(state execution.ServerState, detail string) {
	i.finish(state, detail, execution.CrashReasonUnspecified)
}

// finishInstallCrash is finishTerminal for a crash of the install itself, tagged
// with why so a client can tell it from a runtime crash (issue #1093).
func (i *instance) finishInstallCrash(reason execution.CrashReason, detail string) {
	i.finish(execution.StateCrashed, detail, reason)
}

func (i *instance) finish(state execution.ServerState, detail string, reason execution.CrashReason) {
	if !i.terminate(state, detail, reason) {
		return
	}
	i.logPump.Close()
	i.mu.Lock()
	i.closed = true
	close(i.events)
	i.mu.Unlock()
	// Release the cached metrics RCON connection so it never outlives the instance
	// (issue #1622). Closing i.events above stops the metrics pump, so this cannot
	// contend with a sample for long.
	i.closeMetricsControl()
}

func (i *instance) Status() execution.ServerState {
	return execution.ServerState(i.state.Load())
}

func (i *instance) Terminal() (execution.StatusEvent, bool) {
	if ev := i.terminal.Load(); ev != nil {
		return *ev, true
	}
	return execution.StatusEvent{}, false
}

// ProbeAlive reports whether the container is running right now, from a live
// Inspect and never from i.state (execution.Instance, issue #2473). It is
// single-shot by contract: the classification is inspectAlive's decision table
// and the caller owns the retry cadence, so an unreachable daemon returns an
// error here rather than being polled out as exitedAfterTransportError does.
func (i *instance) ProbeAlive(ctx context.Context) (bool, error) {
	return i.inspectAlive(ctx, i.currentContainerID())
}

func (i *instance) Events() <-chan execution.StatusEvent { return i.events }

// Logs streams the container's captured console output (execution.LogSource).
func (i *instance) Logs() <-chan execution.LogEvent { return i.logPump.Logs() }

// captureLogs opens the container's following log stream and demuxes it into the
// pump until the stream ends (container exit) or logCtx is cancelled. A failure
// to open the stream is non-fatal: logs are best-effort relay (FR-MON-2), so the
// goroutine simply exits and the server runs without log capture.
func (i *instance) captureLogs(ctx context.Context, id string) {
	defer i.logWG.Done()
	rc, err := i.docker.Logs(ctx, id)
	if err != nil {
		return
	}
	defer func() { _ = rc.Close() }()
	demuxLogs(rc, launchLogSink{scan: &i.launchScan, pump: i.logPump})
}

// Sample reads a one-shot resource sample from the Engine stats endpoint
// (execution.StatsSource, FR-MON-3). An error (daemon unreachable, container
// gone) makes the manager fall back to an up-only sample. The players are
// queried best-effort via RCON "list"; a failure leaves the count zero and the
// names not known (issues #1068, #4985).
func (i *instance) Sample(ctx context.Context) (execution.MetricsSample, error) {
	stats, err := i.docker.Stats(ctx, i.currentContainerID())
	if err != nil {
		return execution.MetricsSample{}, err
	}
	players := i.queryPlayers(ctx)
	return execution.MetricsSample{
		ServerID:         i.spec.ServerID,
		CPUMillis:        stats.CPUMillis,
		MemoryBytes:      stats.MemoryBytes,
		PlayerCount:      players.count,
		PlayerNames:      players.names,
		PlayerNamesKnown: players.namesKnown,
	}, nil
}

// queryPlayers reuses a persistent per-instance RCON connection and sends
// "list" to get the online players. Dialing once and reusing the connection
// across samples keeps the vanilla server from logging a "Thread RCON Client
// started/shutting down" pair on every metrics tick (issue #1622).
//
// It is best-effort: any error (RCON not ready, dial failure, unparseable
// response) returns a count of 0 and names not known, so the metrics sample is
// still emitted with honest zeroes rather than failing the whole sample. The rcon
// client poisons itself on any Execute error, so a failed sample discards the
// connection and the next sample redials a fresh one — at most one redial per
// tick, never a hot loop. Access is serialized by metricsMu so the terminal close
// (closeMetricsControl) cannot race a sample. An open failure is logged once per
// cause (metricsOpenErr).
func (i *instance) queryPlayers(ctx context.Context) playerList {
	i.metricsMu.Lock()
	defer i.metricsMu.Unlock()

	// The instance has terminated and its connection was closed; do not redial —
	// nothing would close a fresh connection.
	if i.metricsClosed {
		return playerList{}
	}

	if i.metricsControl == nil {
		ctrl, err := i.openRCON(ctx)
		if err != nil {
			if cause := openFailureCause(err); cause != i.metricsOpenErr {
				i.metricsOpenErr = cause
				i.logger.Warn("player count: open rcon failed; reporting 0 players until it opens (logged once per cause)",
					"server_id", i.spec.ServerID, "error", err)
			}
			return playerList{}
		}
		i.metricsOpenErr = ""
		i.metricsControl = ctrl
	}

	reply, err := i.metricsControl.Execute(ctx, "list")
	if err != nil {
		// The rcon client poisoned this connection; discard it so the next sample
		// redials rather than reading off a broken stream.
		_ = i.metricsControl.Close()
		i.metricsControl = nil
		return playerList{}
	}
	return parsePlayerList(reply)
}

// openFailureCause is the key queryPlayers de-duplicates RCON open failures
// on. A network error is reduced to its operation and underlying error, because
// its addresses include the client's ephemeral port, which differs on every
// attempt even when the cause does not (a peer resetting each handshake, issue
// #3345). Any other error keys on its text, which carries no per-attempt detail.
func openFailureCause(err error) string {
	var opErr *net.OpError
	if errors.As(err, &opErr) {
		return opErr.Op + ": " + opErr.Err.Error()
	}
	return err.Error()
}

// closeMetricsControl closes the cached metrics RCON connection (if any) and
// latches metricsClosed so a late in-flight sample does not redial a connection
// nobody would close. Called from the terminal paths so the connection never
// outlives the instance (issue #1622).
func (i *instance) closeMetricsControl() {
	i.metricsMu.Lock()
	defer i.metricsMu.Unlock()
	i.metricsClosed = true
	if i.metricsControl != nil {
		_ = i.metricsControl.Close()
		i.metricsControl = nil
	}
}

const (
	// maxPlayerNames is the most names one sample carries. The count stays the
	// full number (issue #4985).
	maxPlayerNames = 100
	// maxPlayerNameBytes bounds one name. A longer piece is not a name the
	// server printed for a player, so the names are not known.
	maxPlayerNameBytes = 128
)

// playerList is what a "list" reply says about the connected players. The zero
// value is a count of 0 with the names not known.
type playerList struct {
	count uint32
	// names are the first maxPlayerNames names in the reply's order. They are
	// meaningful only when namesKnown is set.
	names      []string
	namesKnown bool
}

// parsePlayerList reads a Minecraft "list" reply. Minecraft 1.13+ replies
// "There are N of a max of M players online: A, B" (1.13.2 "of a max M"), 1.3.1
// to 1.12.2 "There are N/M players online:A, B" (issue #4752), and 1.2.5 and
// earlier "Connected players: A, B" with no count, so the names are counted
// (issue #4850). The count is 0 when the format is unrecognised. The names are
// those that follow "players online:" or "Connected players:", read by
// splitPlayerNames (issue #4985).
func parsePlayerList(reply string) playerList {
	const prefix = "There are "
	idx := strings.Index(reply, prefix)
	if idx < 0 {
		_, text, ok := strings.Cut(reply, "Connected players:")
		if !ok {
			return playerList{}
		}
		text = strings.TrimSpace(text)
		var count uint32
		if text != "" {
			count = uint32(strings.Count(text, ",") + 1)
		}
		names, known := splitPlayerNames(text, count)
		return playerList{count: count, names: names, namesKnown: known}
	}
	rest := reply[idx+len(prefix):]
	end := strings.IndexByte(rest, ' ')
	if end <= 0 {
		return playerList{}
	}
	count, _, _ := strings.Cut(rest[:end], "/")
	n, err := strconv.ParseUint(count, 10, 32)
	if err != nil {
		return playerList{}
	}
	list := playerList{count: uint32(n)}
	if _, text, ok := strings.Cut(rest, "players online:"); ok {
		list.names, list.namesKnown = splitPlayerNames(strings.TrimSpace(text), list.count)
	}
	return list
}

// splitPlayerNames splits the trimmed names text of a "list" reply on ", ". The
// names are known only if the text holds exactly count names, each 1 to
// maxPlayerNameBytes bytes of valid UTF-8 without a control character. That one
// rule turns away a plugin's own format, a multi-line reply and a team prefix
// that contains ", ", and lets no text through that gRPC would refuse to send.
// An empty text is no names. It stops at the first piece that fails and keeps
// only the first maxPlayerNames names, however long the reply.
func splitPlayerNames(text string, count uint32) ([]string, bool) {
	names := []string{}
	var seen uint32
	for text != "" {
		var name string
		name, text, _ = strings.Cut(text, ", ")
		name = strings.TrimSpace(name)
		if seen == count || !validPlayerName(name) {
			return nil, false
		}
		seen++
		if len(names) < maxPlayerNames {
			// A copy, so a kept name does not hold the whole reply in memory.
			names = append(names, strings.Clone(name))
		}
	}
	if seen != count {
		return nil, false
	}
	return names, true
}

// validPlayerName reports whether name is 1 to maxPlayerNameBytes bytes of valid
// UTF-8 without a control character.
func validPlayerName(name string) bool {
	return name != "" && len(name) <= maxPlayerNameBytes && utf8.ValidString(name) &&
		!strings.ContainsFunc(name, unicode.IsControl)
}

// Stop ends the instance. A graceful stop tries RCON "stop", then SIGTERM, then a
// direct `docker kill`; a forced stop skips the RCON step. Each wait escalates on
// the world's write progress rather than a fixed grace (issue #3436, stopWatch).
// Any terminal state makes Stop a prompt no-op success.
func (i *instance) Stop(ctx context.Context, graceful bool, preFallback ...func(context.Context) bool) error {
	i.mu.Lock()
	if i.stopping || isTerminal(execution.ServerState(i.state.Load())) {
		i.mu.Unlock()
		return nil
	}
	i.stopping = true
	// Record the stop intent stickily so supervise reports the eventual exit as
	// stopped even if the survived-kill failure path later clears stopping (#257).
	i.stopRequested = true
	// Nothing superviseInstall still means to create is wanted any more.
	i.endInstall()
	// Capture the pre-stop state before overwriting it with stopping: the
	// survived-kill failure path (below) restores it rather than hardcoding running,
	// so a stop escalation that hits the survived-kill error while the instance is
	// still starting — Stop is reachable from starting since the readiness gating of
	// issue #350 holds starting through the MC boot — does not relabel a still-booting
	// container as running and misreport it to the control plane (issue #352).
	prior := execution.ServerState(i.state.Load())
	i.state.Store(int32(execution.StateStopping))
	// Capture the current container under the same lock that latches stopping, so
	// the install→launch handoff (which only proceeds when stopping is unset)
	// cannot race this read: Stop acts on whichever container is current, and a
	// concurrent install supervisor sees stopping set and launches nothing (#305).
	id := i.containerID
	i.mu.Unlock()
	i.emit(execution.StateStopping, "")
	requested := i.now()
	// Until this Stop returns, a Worker shutdown hands it to the daemon (issue
	// #3436): the Worker sends the final SIGKILL itself now, so a Worker that exits
	// mid-stop must leave that kill with someone. killBy is the latest the Worker's
	// own stop would kill — the flush's budget (when one runs) plus the cap, until
	// the escalation starts and narrows it.
	killBy := requested.Add(i.stopCap)
	if graceful && len(preFallback) > 0 && preFallback[0] != nil {
		killBy = killBy.Add(i.flushTimeout)
	}
	inflight := i.handOffs.register(i.spec.ServerID, id, killBy)
	defer i.handOffs.unregister(inflight)

	// Always flush before stop on the graceful path (#1007/#1008): MC's own
	// shutdown save (via RCON "stop") does NOT reliably flush dirty region
	// chunks when a player was connected — observed on MC 26.1.2 with
	// relay/tunnel connections. The flush (RCON save-all + settleWorkingSet)
	// ensures chunks are on disk BEFORE the process terminates.
	//
	// It runs on a context detached from the caller's (same reason the
	// escalation below is detached: a dropped session stream must not abort a
	// stop already under way, #770) and bounded by its own flushTimeout — and it
	// runs BEFORE the escalation deadline starts. The two budgets are therefore
	// additive, not shared: however long the flush takes, up to flushTimeout, the
	// escalation still gets the whole stopDeadline for the RCON wait and the
	// SIGTERM wait. Charging the flush to the escalation instead left a
	// wedged-RCON flush ~10 s of a 100 s budget for a 30 s SIGTERM grace, which is
	// the killed-instead-of-stopped failure this whole path exists to prevent
	// (issue #2622). The worst case for a graceful stop is flushTimeout +
	// stopDeadline + the kill call + the kill confirm (90 + 370 + 30 + 30 = 520 s
	// by default, MaxStopDuration; see defaultStopCap), inside the API's stop
	// dispatch budget (control.stop_timeout_seconds=600).
	//
	// When the flush succeeds (returns true), RCON "stop" and docker stop
	// (SIGTERM) are SKIPPED: both trigger MC's own shutdown save, which
	// re-writes ALL loaded region files. If that save is interrupted by a kill
	// (the MC 26.1.2 shutdown-hang observed with relay/tunnel connections), the
	// half-written regions overwrite the safely-flushed data and corrupt the
	// post-stop snapshot — the root cause of the world-rollback bug. SIGKILL
	// cannot be intercepted, so the flushed files stay intact.
	flushed := false
	if graceful && len(preFallback) > 0 && preFallback[0] != nil {
		flushCtx, flushCancel := context.WithTimeout(context.WithoutCancel(ctx), i.flushTimeout)
		flushed = preFallback[0](flushCtx)
		flushCancel()
	}

	// Once a stop has begun, detach the escalation from the caller's context. The
	// graceful stop usually runs on a per-server lane whose ctx is the gRPC
	// session stream's serveCtx; if the stream drops mid-stop, a cancelled ctx
	// would fail the docker Stop/Kill HTTP calls and the waits immediately, so a
	// still-healthy, still-stopping container gets recorded as a failed-stop
	// orphan — spurious churn that blocks start/hydrate until a retried stop
	// clears it (issue #770). Decouple instead: run the escalation against a
	// detached context bound by stopDeadline so the container keeps its full
	// grace period regardless of the caller, while the bound still caps a hung
	// daemon call. The post-Kill confirm (waitExitDone) already ignores caller
	// cancellation, so it stays as is.
	//
	// The deadline starts here, after the flush, so it bounds only the escalation
	// it was sized for (issue #2622).
	stopCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), i.stopDeadline())
	defer cancel()
	inflight.setKillBy(i.now().Add(i.stopCap))

	// The shutdown save Minecraft runs on RCON "stop" and on SIGTERM alike writes
	// every unsaved chunk, and with sync-chunk-writes=true (the vanilla default)
	// each write waits for the disk: measured at 85-143 s for a small vanilla 1.20.1
	// world on a host with slow synchronous writes, against the 30 s fixed grace
	// that used to SIGKILL it mid-save (issue #3436). So each wait below lasts as
	// long as the world keeps being written, and escalates only once it has gone
	// stopTimeout without a write or the stop's cap is reached (stopWatch). Only a
	// graceful stop observes the world: a forced one escalates after the idle
	// window, as the fixed grace did.
	//
	// ONE OWNER PER KILL (issue #3436 review). A shutdown hand-off (HandOffStops)
	// gives the stop to the daemon; from then on the Worker sends no RCON stop, no
	// SIGTERM and no SIGKILL for it, and only waits for the exit (awaitHandedOff).
	// Each of the Worker's own signals checks that it still owns the stop, and its
	// SIGKILL commits under the stop's lock first, so a hand-off and that kill
	// exclude each other: a hand-off that comes after the commit matches it with a
	// daemon kill, never a SIGTERM. A save started by any SIGTERM is therefore
	// killed only under the idle/cap rule or by the daemon's own grace.
	var w *stopWatch
	reason := ""
	if !flushed {
		progress := i.spec.WorldProgress
		if !graceful {
			progress = nil
		}
		w = newStopWatch(i.stopRule, i.exited, progress)
		if graceful && inflight.workerOwns() && i.tryRCONStop(stopCtx) {
			if reason = w.wait(stopCtx); reason == "" {
				i.logStopExit(requested)
				return nil
			}
			if reason != stopReasonCap && inflight.workerOwns() {
				i.logEscalation("rcon stop", "SIGTERM", requested, w, reason)
			}
		}
		if reason != stopReasonCap {
			// A SIGTERM request that errors does not prove no SIGTERM landed — the
			// daemon may have delivered it and failed the reply — so a save may be
			// running either way, and the wait follows the same idle/cap rule
			// whatever the request returned; a server that writes nothing is still
			// killed after the idle window.
			if inflight.workerOwns() {
				if err := i.docker.Terminate(stopCtx, id); err != nil {
					i.logger.Warn("stop: the SIGTERM request failed; waiting out the idle window "+
						"in case it was delivered or a save is already running",
						"server_id", i.spec.ServerID, "error", err)
				}
			}
			w.restartIdle()
			if reason = w.wait(stopCtx); reason == "" {
				i.logStopExit(requested)
				return nil
			}
		}
	}
	// The Worker's own kill. A flushed world is killed at once, never SIGTERMed: a
	// shutdown save cut short by the kill would overwrite the regions the flush just
	// wrote. Every kill commits first, and a stop a hand-off already owns is left to
	// the daemon.
	if !inflight.commitKill() {
		return i.awaitHandedOff(inflight, requested, prior)
	}
	// The stop is escalating to a direct kill, which is exactly the case where
	// Minecraft's shutdown save may be cut short: the world is left partly saved and
	// the stop-leg snapshot may capture unpadded (live-format) regions (issue #927).
	// The one line says why (idle or cap), how long the stop had run and when the
	// world was last written, so a partial save traces back to it. A forced stop
	// (graceful=false) skips RCON by design, so "graceful stop" would misdescribe it.
	switch {
	case flushed:
		i.logger.Info("flush succeeded; terminating container",
			"server_id", i.spec.ServerID)
	case graceful:
		i.logEscalation("graceful stop", "kill", requested, w, reason)
	default:
		i.logger.Warn("forced stop; killing container directly",
			"server_id", i.spec.ServerID, "idle_window", i.stopTimeout, "reason", reason)
	}

	// Use a detached context for the kill call so it is never starved by
	// the stopDeadline — a kill MUST reach the daemon even when the prior
	// RCON and SIGTERM phases consumed the entire budget (observed with
	// MC 26.1.2 shutdown-save hangs under relay/tunnel connections).
	killCtx, killCancel := context.WithTimeout(context.WithoutCancel(stopCtx), stopKillCallTimeout)
	defer killCancel()
	if err := i.docker.Kill(killCtx, id); err != nil {
		// The kill call itself errored (e.g. a hung or erroring daemon), so this Stop
		// failed without confirming the container died. Reset the stopping latch (and
		// restore the pre-stop state) so a retried Stop re-runs the full sequence
		// instead of short-circuiting on the entry guard and returning a false nil
		// success — which would otherwise let the API remove the orphan record and GC
		// the authoritative-stop scratch (#766) while the container may still be alive
		// (issue #816). Mirror the survived-kill reset (#253): keep the same
		// exitObserved guard, since the container can exit concurrently and supervise
		// then owns the terminal state (#392), and leave stopRequested sticky so a
		// later exit is recorded stopped rather than a spurious crash (#257).
		i.mu.Lock()
		if i.exitObserved {
			i.mu.Unlock()
			return nil
		}
		i.stopping = false
		i.state.Store(int32(prior))
		i.mu.Unlock()
		return fmt.Errorf("containerdriver: kill: %w", err)
	}
	// Confirm the kill actually terminated the container. A container that survives
	// docker kill leaves this final wait timing out; report it as a stop failure so
	// the manager reports the command failed, the API keeps the assignment, and the
	// reconciler retries (issue #211). Reporting success here would let the API
	// unassign while the container lingers. The instance was already evicted from
	// the manager's map (handleStop's take()), so the linger is owned by the startup
	// sweep and the reconciler, not re-tracked here.
	//
	// This wait does not honor ctx cancellation: the kill is already issued, so a
	// cancelled caller context must not be read as a lingering container when the
	// container did in fact exit. Only the timeout means it survived.
	if !i.waitExitDone(i.stopTimeout) {
		if i.beforeSurvivedReset != nil {
			i.beforeSurvivedReset()
		}
		// The container survived the kill, so this Stop failed but the container is
		// still alive. Reset the stopping latch (and the recorded state back to its
		// pre-stop value, since the container is still alive) so a subsequent Stop
		// re-runs the full graceful→docker stop→docker kill→confirm sequence instead
		// of short-circuiting on the entry guard and returning a false success (issue
		// #253). Restoring the prior state rather than hardcoding running keeps a
		// still-starting instance labelled starting (issue #352). The reset is
		// confined to this failure path: a successful stop keeps stopping latched so
		// concurrent stops still dedupe.
		//
		// But the container can exit during the wait above, between waitExitDone
		// timing out and re-acquiring the lock: supervise then sets a terminal state
		// and the reset would stomp it back to prior, misreporting a dead container as
		// alive (issue #392). Skip the reset entirely when supervise has observed the
		// exit — the container is gone, supervise owns the terminal state, and there
		// is nothing to retry. stopRequested stays set regardless, so supervise
		// records stopped rather than a spurious crash (issue #257).
		i.mu.Lock()
		if i.exitObserved {
			i.mu.Unlock()
			return nil
		}
		i.stopping = false
		i.state.Store(int32(prior))
		i.mu.Unlock()
		return fmt.Errorf("containerdriver: container survived docker kill after %s", i.stopTimeout)
	}
	return nil
}

// stopDeadlineGrace pads the detached stop-escalation deadline beyond the stop's
// cap, leaving headroom for the RCON open/"stop" and the SIGTERM call so a healthy
// stop never trips the bound; it only caps a hung daemon call.
const stopDeadlineGrace = 10 * time.Second

// stopDeadline bounds the detached escalation context (issue #770). Both waits —
// after RCON "stop" and after SIGTERM — end by the stop's cap, which runs from the
// start of the escalation (stopWatch), so the cap plus a grace for the daemon and
// RCON calls bounds the whole sequence; the docker kill that may follow carries its
// own stopKillCallTimeout, and its confirm waits stopTimeout. This replaces the
// fixed-grace 3*stopTimeout bound, which counted a daemon-side `docker stop` grace
// and a post-stop wait the sequence never spent in full (issue #3436).
//
// The pre-stop flush is deliberately NOT part of this budget: Stop starts the
// deadline after the flush has returned or its own flushTimeout has expired, so
// this value is sized for the escalation alone (issue #2622).
func (i *instance) stopDeadline() time.Duration {
	return i.stopCap + stopDeadlineGrace
}

// stopRule is a stop's escalation rule and its clock (issue #3436): the idle
// window (stopTimeout), the hard cap (stopCap) and how often the wait fingerprints
// the world (stopPoll), with now and after as its clock. An instance's stop and the
// startup Sweep's stop of a running orphan apply the same rule (issue #3445). The
// clock and runScan are fields so a test can drive a wait on a fake clock;
// production keeps the defaults New sets.
type stopRule struct {
	stopTimeout time.Duration
	stopCap     time.Duration
	stopPoll    time.Duration
	now         func() time.Time
	after       func(time.Duration) <-chan time.Time
	// runScan runs a stop's world scan off the wait's goroutine (stopWatch); a test
	// runs it inline to keep the fake clock deterministic.
	runScan func(func())
}

// Why a stop wait gave up on the server exiting by itself (stopWatch.wait).
const (
	stopReasonIdle     = "idle"
	stopReasonCap      = "cap"
	stopReasonDeadline = "deadline"
)

// stopWatch applies a stop's escalation rule (issue #3436): wait while the world's
// files keep being written, escalate once they have gone the idle window
// (stopTimeout) without a write or the stop's cap has passed since the watch began.
// A server writing its shutdown save — which can take minutes when every chunk
// write is synchronous — keeps its grace; a hung server, which writes nothing, is
// escalated as soon as the fixed grace used to.
//
// The probe walks a filesystem, which can stall, and since the daemon no longer
// escalates on its own a stalled probe must not hold the stop: every scan runs off
// the wait's goroutine (runScan), the wait gives it at most stopScanTimeout while
// still watching for the exit and ctx, and a scan that has not answered is
// "unknown", counted as a write. A scan that answers with an error, failed or
// incomplete (an entry changed under it), is no write (issue #3977), and the next
// complete scan is compared with the last complete one, so a write made meanwhile
// still shows: one that fails every time, as a scan refused for the working set's
// depth does, would otherwise hold every stop to the cap. A second scan is never
// started while one is outstanding. So the cap
// and the stop deadline fire whatever the probe does, at most one scan timeout
// late, and a stop leaks at most one stalled scan.
type stopWatch struct {
	rule stopRule
	// exited is closed once the container has exited.
	exited <-chan struct{}
	// probe fingerprints the world (InstanceSpec.WorldProgress); nil observes
	// nothing, so the wait escalates after the idle window.
	probe func() (execution.WorldProgress, error)
	// start is the cap's origin, idleFrom the idle window's (the last poll that
	// counted as progress or the last escalation step), and lastWrite the newest
	// mtime of the last scan that changed (zero if none): when the world was last
	// seen written. An unanswered scan keeps the wait alive but is no write, one
	// that answers with an error is neither (issue #3977), and a changed scan with
	// no mtime (no region files) has no write time, so all three leave lastWrite
	// alone (issue #3515). An mtime ahead of the clock cannot be aged, so the poll
	// that saw it stands in, with lastWriteFuture set.
	start           time.Time
	idleFrom        time.Time
	lastWrite       time.Time
	lastWriteFuture bool
	// scan carries the outstanding scan's result, nil when none is in flight. The
	// first result taken is the baseline the later ones are compared with.
	scan      chan stopScan
	baselined bool
	prev      execution.WorldProgress
	havePrev  bool
}

// stopScan is one probe result.
type stopScan struct {
	progress execution.WorldProgress
	err      error
}

// newStopWatch starts a watch now and starts the baseline scan, which the first
// poll takes; nothing waits for it here, so a stalled scan never delays the step
// the caller takes next.
func newStopWatch(rule stopRule, exited <-chan struct{}, probe func() (execution.WorldProgress, error)) *stopWatch {
	now := rule.now()
	w := &stopWatch{rule: rule, exited: exited, probe: probe, start: now, idleFrom: now}
	w.startScan()
	return w
}

// startScan starts a scan unless the watch has no probe or one is outstanding.
func (w *stopWatch) startScan() {
	if w.probe == nil || w.scan != nil {
		return
	}
	ch := make(chan stopScan, 1)
	probe := w.probe
	w.rule.runScan(func() {
		p, err := probe()
		ch <- stopScan{progress: p, err: err}
	})
	w.scan = ch
}

// restartIdle gives the next step its full idle window: a server that has just
// been sent SIGTERM gets stopTimeout to show it is saving.
func (w *stopWatch) restartIdle() {
	w.idleFrom = w.rule.now()
}

// wait blocks until the container exits (returning "") or the rule gives up,
// returning why: stopReasonIdle, stopReasonCap, or stopReasonDeadline when ctx
// ends first.
func (w *stopWatch) wait(ctx context.Context) string {
	for {
		select {
		case <-w.exited:
			return ""
		case <-ctx.Done():
			return stopReasonDeadline
		case <-w.rule.after(w.rule.stopPollInterval()):
		}
		if w.probe != nil {
			written, ended, reason := w.observe(ctx)
			if ended {
				return reason
			}
			if written {
				w.idleFrom = w.rule.now()
			}
		}
		now := w.rule.now()
		select {
		case <-w.exited:
			return ""
		default:
		}
		if now.Sub(w.start) >= w.rule.stopCap {
			return stopReasonCap
		}
		if now.Sub(w.idleFrom) >= w.rule.stopTimeout {
			return stopReasonIdle
		}
	}
}

// observe takes one poll's observation: it starts a scan unless one is still
// outstanding and waits at most stopScanTimeout for it, reporting whether the
// world was written. A scan that does not answer in time is unknown and counts as
// a write. When the container exits or ctx ends meanwhile, ended is set and
// reason is what wait returns ("" for the exit).
func (w *stopWatch) observe(ctx context.Context) (written, ended bool, reason string) {
	w.startScan()
	select {
	case r := <-w.scan:
		return w.take(r), false, ""
	default:
	}
	select {
	case r := <-w.scan:
		return w.take(r), false, ""
	case <-w.exited:
		return false, true, ""
	case <-ctx.Done():
		return false, true, stopReasonDeadline
	case <-w.rule.after(w.rule.stopScanTimeout()):
		return true, false, ""
	}
}

// take consumes the outstanding scan's result and reports whether the world
// changed since the previous one, recording a change's newest mtime as lastWrite.
// The first result is the baseline (no change); a scan that answers with an
// error, failed or incomplete, counts as no write and leaves the previous result
// to compare the next one with.
func (w *stopWatch) take(r stopScan) bool {
	w.scan = nil
	if !w.baselined {
		w.baselined = true
		if r.err == nil {
			w.prev, w.havePrev = r.progress, true
		}
		return false
	}
	if r.err != nil {
		return false
	}
	changed := !w.havePrev || r.progress != w.prev
	w.prev, w.havePrev = r.progress, true
	if changed && !r.progress.Newest.IsZero() {
		now := w.rule.now()
		w.lastWrite, w.lastWriteFuture = r.progress.Newest, r.progress.Newest.After(now)
		if w.lastWriteFuture {
			w.lastWrite = now
		}
	}
	return changed
}

// stopPollInterval is how often a stop's wait polls: defaultStopPollInterval
// unless the idle window is shorter, so the window is never overshot by a poll.
func (r stopRule) stopPollInterval() time.Duration {
	return min(r.stopPoll, r.stopTimeout)
}

// stopScanTimeout is how long a poll waits for its scan before counting it
// unknown: one poll interval, which also bounds how late the cap can fire.
func (r stopRule) stopScanTimeout() time.Duration {
	return r.stopPollInterval()
}

// logEscalation records one escalation step at WARN (issue #3436): the step it
// leaves and the one it takes, why (idle or cap), how long since the stop was
// requested, and when the world was last seen written.
func (i *instance) logEscalation(from, to string, requested time.Time, w *stopWatch, reason string) {
	i.logger.Warn("graceful stop escalating: the server did not exit",
		append([]any{"server_id", i.spec.ServerID, "from", from, "to", to}, w.escalationArgs(requested, reason)...)...)
}

// escalationArgs are the log fields every stop escalation carries: why the wait
// gave up (idle or cap), how long since the stop was requested, the rule's values,
// and when the world was last seen written.
func (w *stopWatch) escalationArgs(requested time.Time, reason string) []any {
	now := w.rule.now()
	args := []any{"reason", reason, "elapsed", now.Sub(requested),
		"idle_window", w.rule.stopTimeout, "cap", w.rule.stopCap}
	if w.lastWrite.IsZero() {
		return append(args, "last_write", "none observed")
	}
	args = append(args, "last_write", w.lastWrite, "since_last_write", now.Sub(w.lastWrite))
	if w.lastWriteFuture {
		args = append(args, "last_write_mtime_in_future", true)
	}
	return args
}

// stopHandOffCallTimeout bounds one hand-off request, and stopHandOffRetryInterval
// is the pause before a failed one is sent again (stopHandOffs.deliver). The
// timeout is a var so a test can shrink it.
var stopHandOffCallTimeout = 5 * time.Second

const stopHandOffRetryInterval = time.Second

// stopHandOffs is a driver's registry of the stops in flight on its instances
// (issue #3436). Before that issue the daemon sent a stop's final SIGKILL
// (`docker stop -t`); now the Worker does, after watching the world, so a Worker
// that exits mid-stop would leave a hung server running until the next boot's
// Sweep. HandOffStops closes that gap: it gives each stop in flight to the daemon
// as `docker stop` with the grace the Worker's own stop had left, and the daemon
// finishes it whatever becomes of the Worker.
type stopHandOffs struct {
	d  *Driver
	mu sync.Mutex
	// stops are the stops in flight; closed is set once HandOffStops has run, after
	// which a stop hands itself off as it registers.
	stops  map[*inflightStop]struct{}
	closed bool
}

// inflightStop is one stop in flight: its server, its container, and killBy, the
// latest the Worker's own stop would kill it (unix nanoseconds). mu decides who
// owns the kill (issue #3436 review): killing is set when the Worker has
// committed to its own SIGKILL, handedOff when a hand-off gave the stop to the
// daemon, whose kill is due at daemonKillAt. The two exclude each other.
type inflightStop struct {
	serverID     string
	containerID  string
	killBy       atomic.Int64
	mu           sync.Mutex
	killing      bool
	handedOff    bool
	daemonKillAt time.Time
}

func (s *inflightStop) setKillBy(t time.Time) {
	s.killBy.Store(t.UnixNano())
}

// workerOwns reports whether the Worker may still signal the server itself: true
// until a hand-off gives the stop to the daemon.
func (s *inflightStop) workerOwns() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return !s.handedOff
}

// commitKill commits the Worker to its own SIGKILL, unless a hand-off already gave
// the stop to the daemon, in which case it reports false and the Worker must not
// kill.
func (s *inflightStop) commitKill() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.handedOff {
		return false
	}
	s.killing = true
	return true
}

// claim is a hand-off's side of the decision. When the Worker has committed to its
// own kill, the hand-off must match it (kill). Otherwise the hand-off takes the
// stop with grace, the time the Worker's own stop had left (at least 1 s, rounded
// up to whole seconds, the unit the Engine takes). The claim is irreversible: a
// request that fails, times out or may or may not have landed leaves the stop with
// the daemon, since one that did land may already have started a save the Worker
// must not then kill (issue #3436 review).
func (s *inflightStop) claim(now time.Time) (kill bool, grace time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.killing {
		return true, 0
	}
	left := time.Unix(0, s.killBy.Load()).Sub(now)
	grace = max(time.Duration(math.Ceil(left.Seconds()))*time.Second, time.Second)
	s.handedOff, s.daemonKillAt = true, now.Add(grace)
	return false, grace
}

func (s *inflightStop) daemonKillDue() time.Time {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.daemonKillAt
}

// register records a stop starting now. After HandOffStops has run it also hands
// the stop off, since nothing else will: the claim is taken here, so the Worker
// never signals the server itself, and the request goes out in the background, so
// the stop is not delayed and its budget (MaxStopDuration) stays what it is.
func (h *stopHandOffs) register(serverID, containerID string, killBy time.Time) *inflightStop {
	s := &inflightStop{serverID: serverID, containerID: containerID}
	s.setKillBy(killBy)
	h.mu.Lock()
	h.stops[s] = struct{}{}
	closed := h.closed
	h.mu.Unlock()
	if closed {
		kill, _ := s.claim(h.d.now())
		go h.deliver(s, kill, make(chan error, 1))
	}
	return s
}

func (h *stopHandOffs) unregister(s *inflightStop) {
	h.mu.Lock()
	delete(h.stops, s)
	h.mu.Unlock()
}

// deliver carries out a claim, reporting its first attempt on first (buffered).
// A stop the Worker has committed to killing is killed through the daemon too: a
// SIGTERM would start a shutdown save that kill would cut short. Any other stop
// goes to the daemon as `docker stop` with the grace left until the daemon's kill
// is due; the daemon SIGTERMs it — harmless to a server already shutting down —
// and SIGKILLs it when that grace runs out.
//
// A `docker stop` that is not confirmed written is sent again every
// stopHandOffRetryInterval, its grace recomputed against the same due time, until
// one is written or the due time passes; a repeat on a stopping container is
// harmless, the daemon still owning the kill. The retries run here, in the
// background, so they add nothing to the stop or to Close. If none ever lands —
// the daemon unreachable for the whole window while the Worker shuts down — the
// stop fails at the due time (awaitHandedOff) and the next Worker boot's Sweep
// owns the container.
func (h *stopHandOffs) deliver(s *inflightStop, kill bool, first chan<- error) {
	if kill {
		ctx, cancel := context.WithTimeout(context.Background(), stopHandOffCallTimeout)
		err := h.d.docker.Kill(ctx, s.containerID)
		cancel()
		first <- err
		if err != nil {
			h.d.logger.Warn("worker shutting down mid-stop: the matching daemon kill failed; "+
				"the Worker's own kill is still on its way",
				"server_id", s.serverID, "error", err)
			return
		}
		h.d.logger.Warn("worker shutting down mid-stop: the server the Worker was killing was killed through the docker daemon",
			"server_id", s.serverID)
		return
	}
	due := s.daemonKillDue()
	gaveUp := func(attempts int, err error) {
		h.d.logger.Warn("worker shutting down mid-stop: no hand-off reached the docker daemon before its kill was due; "+
			"the next Worker boot's sweep owns the container",
			"server_id", s.serverID, "attempts", attempts, "error", err)
	}
	var err error
	for attempt := 1; ; attempt++ {
		// The time is read right before each request, and again after a failed
		// one: no request starts once the daemon's kill is due, however long the
		// last call or pause took (issue #3436 review). The first always goes out;
		// its claim was just made, at least 1 s before the due time.
		now := h.d.now()
		if attempt > 1 && !now.Before(due) {
			gaveUp(attempt-1, err)
			return
		}
		grace := max(time.Duration(math.Ceil(due.Sub(now).Seconds()))*time.Second, time.Second)
		ctx, cancel := context.WithTimeout(context.Background(), stopHandOffCallTimeout)
		err = h.d.docker.HandOff(ctx, s.containerID, grace)
		cancel()
		if attempt == 1 {
			first <- err
		}
		if err == nil {
			h.d.logger.Warn("worker shutting down mid-stop: the docker daemon now owns the kill",
				"server_id", s.serverID, "grace", grace, "attempt", attempt)
			return
		}
		if !h.d.now().Before(due) {
			gaveUp(attempt, err)
			return
		}
		if attempt == 1 {
			h.d.logger.Warn("worker shutting down mid-stop: the hand-off to the docker daemon failed; retrying until its kill is due",
				"server_id", s.serverID, "grace", grace, "error", err)
		}
		<-h.d.after(stopHandOffRetryInterval)
	}
}

// HandOffStops implements execution.StopHandOff (issue #3436): it hands every stop
// in flight to the daemon, in parallel, and makes every later one hand itself off
// as it starts. It returns once each hand-off's first request has been answered
// or ctx ends; one that failed keeps retrying in the background (deliver).
// A stop handed off is the daemon's to end from then on: the Worker's own stop
// only waits for the exit (awaitHandedOff).
func (d *Driver) HandOffStops(ctx context.Context) error {
	d.handOffs.mu.Lock()
	d.handOffs.closed = true
	stops := make([]*inflightStop, 0, len(d.handOffs.stops))
	for s := range d.handOffs.stops {
		stops = append(stops, s)
	}
	d.handOffs.mu.Unlock()

	firsts := make([]chan error, len(stops))
	for n, s := range stops {
		kill, _ := s.claim(d.now())
		firsts[n] = make(chan error, 1)
		go d.handOffs.deliver(s, kill, firsts[n])
	}
	errs := make([]error, len(stops))
	for n, first := range firsts {
		select {
		case errs[n] = <-first:
		case <-ctx.Done():
			errs[n] = ctx.Err()
		}
	}
	return errors.Join(errs...)
}

// awaitHandedOff waits out a stop a shutdown hand-off gave to the daemon (issue
// #3436 review): the Worker sends no signal of its own any more, so the stop ends
// when the container exits — by itself or by the daemon's kill — and fails, like a
// kill the container survived, once that kill is overdue by stopDeadlineGrace.
// The wait is no longer than the Worker's own stop would have been: the daemon's
// grace is what that stop had left.
func (i *instance) awaitHandedOff(s *inflightStop, requested time.Time, prior execution.ServerState) error {
	wait := max(s.daemonKillDue().Add(stopDeadlineGrace).Sub(i.now()), 0)
	select {
	case <-i.exited:
		i.logStopExit(requested)
		return nil
	case <-i.after(wait):
	}
	i.mu.Lock()
	if i.exitObserved {
		i.mu.Unlock()
		return nil
	}
	i.stopping = false
	i.state.Store(int32(prior))
	i.mu.Unlock()
	return fmt.Errorf("containerdriver: container still running %s after its stop was handed to the daemon", wait)
}

// logStopExit records a stop that outlasted the idle window and still ended with
// the server exiting by itself at INFO: the shutdown save finished, however long
// it took (issue #3436).
func (i *instance) logStopExit(requested time.Time) {
	if elapsed := i.now().Sub(requested); elapsed >= i.stopTimeout {
		i.logger.Info("server exited after its shutdown save",
			"server_id", i.spec.ServerID, "elapsed", elapsed)
	}
}

// waitExitDone reports whether the container reached a terminal state within d,
// observing only the exit and the timeout (not caller-context cancellation). It
// confirms a kill terminated the container (issue #211).
func (i *instance) waitExitDone(d time.Duration) bool {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-i.exited:
		return true
	case <-timer.C:
		return false
	}
}

// isTerminal reports whether s is a state the container can no longer leave.
func isTerminal(s execution.ServerState) bool {
	return s == execution.StateStopped || s == execution.StateCrashed
}

// rconPhaseCap bounds the RCON open+"stop" exchange to its own slice of the stop
// budget. It mirrors rcon's defaultExecuteTimeout: a healthy exchange is
// sub-second, so this ceiling never trips a real stop; it only caps a hung peer.
// A var (not a const) so tests can shrink it.
var rconPhaseCap = 30 * time.Second

// rconStopDeadline gives the RCON phase its own sub-budget within the detached
// stopCtx. stopCtx carries the whole escalation deadline, and rcon's own 30 s
// ceiling bounds each leg of the exchange (the connect, the AUTH handshake and
// the stop round trip) rather than the exchange as a whole; a pathological peer
// could otherwise drag the exchange through all three and, on a short budget,
// leave the docker Stop/Kill waits near-zero grace (the #703-adjacent shape,
// issue #832). Cap the phase at min(rconPhaseCap, remaining/3): the /3 reserves
// the bulk of the remaining budget for the escalation steps that follow, and the
// cap keeps the phase short on a large budget.
func rconStopDeadline(ctx context.Context) time.Time {
	phase := rconPhaseCap
	if deadline, ok := ctx.Deadline(); ok {
		if third := time.Until(deadline) / 3; third < phase {
			phase = third
		}
	}
	return time.Now().Add(phase)
}

// openRCON opens an RCON connection to the instance's server at the RCON port its
// launch recorded (launchPorts), never at the rcon.port its server.properties
// names now: the server's own code can rewrite that file while it runs (issue
// #4513).
func (i *instance) openRCON(ctx context.Context) (execution.ServerControl, error) {
	ports, err := i.launched.get(i.spec.ServerID)
	if err != nil {
		return nil, err
	}
	return i.openControl(ctx, i.spec, rconDialAddr(i.rconHost, ports.rcon))
}

// tryRCONStop opens RCON and sends "stop", reporting whether the in-band stop was
// issued successfully. A failure returns false so Stop falls back to `docker
// stop`; an open failure is logged with its cause (issue #3345). The exchange
// runs under a phase deadline so a hung peer cannot consume the whole stop budget
// (issue #832).
func (i *instance) tryRCONStop(ctx context.Context) bool {
	ctx, cancel := context.WithDeadline(ctx, rconStopDeadline(ctx))
	defer cancel()
	ctrl, err := i.openRCON(ctx)
	if err != nil {
		i.logger.Warn("graceful stop: open rcon failed; falling back to a stop signal",
			"server_id", i.spec.ServerID, "error", err)
		return false
	}
	defer func() { _ = ctrl.Close() }()
	if _, err := ctrl.Execute(ctx, "stop"); err != nil {
		return false
	}
	return true
}

// supervise blocks on the container exit and emits the terminal state: stopped
// when a stop was requested, crashed otherwise (FR-SRV-4). It removes the
// container afterwards and closes the event and log streams.
//
// A Wait TRANSPORT error (a daemon restart/blip) is not a confirmed exit: the
// container may still be running, so emitting a terminal here would wrongly
// report a live server as crashed and — once the terminal latch (issue #835)
// fires — permanently suppress the later running emit (issue #865). Instead the
// loop re-inspects the container with a bounded poll: a still-running container
// re-attaches a waiter and supervision continues; a gone container falls through
// to the terminal emit; a daemon still unreachable past the bound re-attaches a
// waiter too, emitting nothing so the manager's last authoritative state stands
// until the next observation. A confirmed exit (clean Wait, or a non-transport
// error such as a 404 the inspect also resolves as gone) breaks the loop
// directly.
func (i *instance) supervise() {
	id := i.currentContainerID()

	var waitErr error
	for {
		_, waitErr = i.docker.Wait(context.Background(), id)
		if waitErr == nil || !isTransportError(waitErr) || i.exitedAfterTransportError(id) {
			break
		}
		// Throttle re-attach so back-to-back transport errors do not hot-spin
		// against the daemon socket (issue #881).
		time.Sleep(waitTransportProbeInterval)
	}

	i.mu.Lock()
	// Mark the exit observed before recording the terminal state so the
	// survived-kill restore, re-acquiring the lock, skips its reset rather than
	// stomping the terminal state set below (issue #392). Read the sticky stop
	// intent here too: a container that survived the kill window and then died after
	// the latch was reset is still a requested stop, so report stopped (issue #257).
	i.exitObserved = true
	stopping := i.stopRequested
	i.mu.Unlock()

	state, detail, reason := execution.StateStopped, "", execution.CrashReasonUnspecified
	if !stopping {
		state, detail = execution.StateCrashed, "container exited unexpectedly"
		if waitErr != nil {
			detail = waitErr.Error()
		}
		// A crash the Worker has unambiguous evidence for is reported as such
		// (issue #3283); the evidence is read before the container is removed.
		i.drainLogs(i.exitLogDrainTimeout)
		if r, d, ok := i.explainCrash(id); ok {
			reason, detail = r, d
		}
	}
	// Record the terminal and release any in-flight stop wait. Only the first
	// terminal tears the instance down (issue #3652).
	if !i.terminate(state, detail, reason) {
		return
	}

	// End the log follow and wait for the capture goroutine before closing the
	// pump so Logs() consumers finish cleanly (no goroutine leak).
	i.logCancel()
	i.logWG.Wait()
	i.logPump.Close()

	// Remove the exited container so a later start can reuse the deterministic name.
	// The removal is bounded so a stalled daemon cannot hold the event stream and
	// the instance's resources open (issue #3610).
	i.removeContainer(id)

	i.mu.Lock()
	i.closed = true
	close(i.events)
	i.mu.Unlock()

	// Release the cached metrics RCON connection now the container is gone so it
	// does not leak an fd into the next container (issue #1622). This runs after the
	// container removal above so it never delays a restart; closing i.events stops
	// the metrics pump, so any in-flight sample unblocks and this acquires the lock
	// without waiting out a full sample.
	i.closeMetricsControl()
}

// drainLogs gives the exited container's log follow up to drain to reach the end
// of the stream, which a healthy follow does right after the exit, then cancels
// it and waits for it to return, as installLogFollow.finish does for an
// installer. The whole of the output has then been through the pump and the
// launch scan, and nothing writes the scan any more.
func (i *instance) drainLogs(drain time.Duration) {
	done := make(chan struct{})
	go func() {
		i.logWG.Wait()
		close(done)
	}()
	timer := time.NewTimer(drain)
	defer timer.Stop()
	select {
	case <-done:
	case <-timer.C:
	}
	i.logCancel()
	<-done
}

// explainCrash reports the specific reason the server's container exited
// unbidden, when the Worker has unambiguous evidence for one (issue #3283):
//
//   - out of memory, on the daemon's record that the kernel OOM-killed it, read
//     off the exited container (exit 137 alone is not enough, since any SIGKILL
//     exits 137). It counts whenever in the run it happened.
//   - Java incompatible, on the launch scan's report, for a server that never
//     printed it had started: a server that reached that line ran on its Java.
//     Paper exits 0 on it, so the exit code is not consulted.
//
// ok is false for every other crash, which keeps the generic detail: a missed
// explanation costs a vaguer message, a wrong one sends the operator after the
// wrong fix. An Inspect that fails, or finds the container gone, is not
// evidence.
func (i *instance) explainCrash(id string) (reason execution.CrashReason, detail string, ok bool) {
	if i.oomKilled(id) {
		detail = "server ran out of memory: the kernel killed it, and no memory limit is set for this server, " +
			"so the host's memory was exhausted"
		if i.spec.MemoryLimitMB > 0 {
			detail = fmt.Sprintf("server ran out of memory: the kernel killed it at the server's %d MiB memory limit; "+
				"raise the limit, or reduce what the server holds in memory", i.spec.MemoryLimitMB)
		}
		return execution.CrashReasonOutOfMemory, detail, true
	}
	select {
	case <-i.logPump.Ready():
		return execution.CrashReasonUnspecified, "", false
	default:
	}
	if !i.launchScan.javaIncompatible {
		return execution.CrashReasonUnspecified, "", false
	}
	needs := "a newer Java"
	if n := i.launchScan.requiredJava; n > 0 {
		needs = fmt.Sprintf("Java %d or newer", n)
	}
	return execution.CrashReasonJavaIncompatible, fmt.Sprintf(
		"server cannot run on the Java runtime selected for Minecraft %s (image %s): it needs %s",
		i.spec.MinecraftVersion, i.image, needs), true
}

// removeContainer removes a container the instance is done with under
// exitRemoveTimeout, detached from any caller, so a stalled daemon cannot hold
// back what follows the removal: the terminal, the event stream and a Stop waiting
// on them, or the hand-over to the launch (issues #3610, #3622). A removal that
// lost to another removal of the same container is logged at DEBUG; any other
// failure, a timeout included, at WARN. A container left behind that is not
// running is removed by the next create under its name (createContainer's
// wait-for-name-free loop, which declines a running one) or by the next boot's
// Sweep; one an unanswered start may have run, by the server's next create
// (removeFailedStart).
func (i *instance) removeContainer(id string) {
	i.removeLogged(id, "remove container failed; the next create under its name removes it unless it is running, else the next boot's sweep does")
}

// removeFailedStart removes a container superviseInstall's start failed on. A
// start the daemon did not answer (startErr is no daemon response, the bound
// included) may have run it, so such a container the removal leaves behind is
// recorded for the server's next create to remove (unremovedStarts, issue
// #3645), as is one whose removal the daemon reports already in progress (a
// 409), since the daemon may fail that removal. It runs after the instance lock
// is released, and before the terminal, so the next start of the server finds
// the record. A start the daemon answered with an error status, a 5xx included,
// is taken as refused, as in removeCreated: awaitQuiescent fails closed should
// the container be running anyway.
func (i *instance) removeFailedStart(id string, startErr error) {
	if !isTransportError(startErr) {
		i.removeContainer(id)
		return
	}
	if !i.removeLogged(id, "remove container after an unanswered start failed; the next create of the server removes it") {
		i.unremoved.add(i.spec.ServerID, id)
	}
}

// removeLogged is removeContainer's removal, logging a failure with failure, and
// reports whether the container is gone. One whose removal is in progress (a 409)
// is not known to be: the daemon may fail that removal.
func (i *instance) removeLogged(id, failure string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), i.exitRemoveTimeout)
	defer cancel()
	switch err := i.docker.Remove(ctx, id); {
	case err == nil:
	case removedConcurrently(err):
		i.logger.Debug("container already removed or being removed",
			"server_id", i.spec.ServerID, "container_id", id, "error", err)
		return !errors.Is(err, errRemovalInProgress)
	default:
		i.logger.Warn(failure, "server_id", i.spec.ServerID, "container_id", id, "error", err)
		return false
	}
	return true
}

// startInstallPhase is superviseInstall's docker start of a retry installer or
// the post-install launch, bounded by installStartTimeout: it runs under the
// instance lock, so a stalled daemon would otherwise block every Stop (issue
// #3622). A start the bound cuts short fails like any other, and the caller
// removes the container, which the force-remove also stops should the daemon
// have started it after all (removeFailedStart).
func (i *instance) startInstallPhase(id string) error {
	ctx, cancel := context.WithTimeout(context.Background(), i.installStartTimeout)
	defer cancel()
	return i.docker.Start(ctx, id)
}

// removedConcurrently reports whether a failed Remove lost to another removal of
// the same container, such as a restart's wait-for-name-free loop: the daemon
// answered 404 (already gone) or 409 (removal in progress). Either way the name is
// freed without this call (issue #3610).
func removedConcurrently(err error) bool {
	var status statusError
	return errors.Is(err, errRemovalInProgress) || (errors.As(err, &status) && status.code == http.StatusNotFound)
}

// isTransportError reports whether err from a docker call is a transport-level
// failure (daemon restart/blip, socket gone) rather than a daemon HTTP response.
// A non-2xx response is carried by statusError; everything else returned from a
// docker call is a transport failure. supervise uses this to distinguish a Wait
// daemon blip (re-inspect) from a confirmed exit or a 404-gone (terminal).
func isTransportError(err error) bool {
	if err == nil {
		return false
	}
	var status statusError
	return !errors.As(err, &status)
}

// inspectAlive classifies ONE Inspect of container id into the driver's liveness
// decision table, shared by the single-shot ProbeAlive and the bounded re-inspect
// loop (exitAfterTransportError) so the two cannot drift. errNotFound (a 404)
// is not an error: a container the daemon does not know is definitively not
// alive. Any other Inspect error means the daemon is unreachable and the answer
// is genuinely unavailable — never a guessed false.
func (i *instance) inspectAlive(ctx context.Context, id string) (bool, error) {
	info, _, err := i.inspectState(ctx, id)
	return info.Running, err
}

// inspectState is the Inspect behind inspectAlive, keeping what the daemon said:
// found is false, with a zero info, for a container it does not know (a 404).
func (i *instance) inspectState(ctx context.Context, id string) (info ContainerInfo, found bool, err error) {
	info, err = i.docker.Inspect(ctx, id)
	switch {
	case errors.Is(err, errNotFound):
		return ContainerInfo{}, false, nil
	case err != nil:
		return ContainerInfo{}, false, err
	default:
		return info, true, nil
	}
}

// exitedAfterTransportError re-inspects the container after a Wait transport
// error to learn its real state, bounding the daemon-unreachable case with a
// poll deadline (issue #865). It returns true when the container is confirmed
// gone or exited (supervise should emit the terminal), and false when it is
// still running or the daemon stays unreachable past the deadline (supervise
// should re-attach a waiter and keep supervising, emitting nothing). The
// gone/exited/alive classification is inspectAlive's; a daemon-unreachable error
// from it is retried until the deadline. Each Inspect call carries a context
// derived from the probe deadline so a wedged-but-connected daemon cannot hold a
// single Inspect call past the bound (issue #881).
func (i *instance) exitedAfterTransportError(id string) bool {
	exited, _, _ := i.exitAfterTransportError(id)
	return exited
}

// exitAfterTransportError is exitedAfterTransportError keeping the inspection
// that confirmed the exit: found is true, with the exited container's info, when
// the container still exists, and false when it is already gone (issue #1093).
func (i *instance) exitAfterTransportError(id string) (exited bool, info ContainerInfo, found bool) {
	deadline := time.Now().Add(waitTransportProbeDeadline)
	for {
		ctx, cancel := context.WithDeadline(context.Background(), deadline)
		info, found, err := i.inspectState(ctx, id)
		cancel()
		if err == nil {
			return !info.Running, info, found
		}
		// Daemon still unreachable: retry until the deadline, then re-attach a
		// waiter rather than guess a terminal.
		if time.Now().After(deadline) {
			return false, ContainerInfo{}, false
		}
		time.Sleep(waitTransportProbeInterval)
	}
}

// terminate finalizes the instance: it records the terminal event, for Terminal,
// then the state, for Status, so whoever sees the terminal Status can read the
// event (execution.Instance, issue #3597), emits it and closes exited. The first
// terminal wins: it does all of this under i.mu as one step, and a later call
// changes nothing and returns false, leaving the rest of the teardown (closing
// the event stream) to the first caller (issue #3652).
func (i *instance) terminate(state execution.ServerState, detail string, reason execution.CrashReason) bool {
	i.mu.Lock()
	defer i.mu.Unlock()
	if i.terminal.Load() != nil {
		return false
	}
	ev := execution.StatusEvent{ServerID: i.spec.ServerID, State: state, Detail: detail, CrashReason: reason}
	i.terminal.Store(&ev)
	i.state.Store(int32(state))
	i.emitLocked(state, detail, reason)
	close(i.exited)
	return true
}

// emit publishes a status event without ever blocking supervision. When the
// buffer is full it coalesces latest-state-wins: the oldest buffered event is
// discarded to make room for this one, mirroring the manager's coalescing (issue
// #96) so the terminal event is never dropped (issue #790). It returns silently
// once the stream is closed.
//
// A terminal state latches: once one is emitted, any later non-terminal event is
// dropped. awaitReady's running and Stop's stopping can be emitted after
// supervise's stopped|crashed (the terminal emit is not guaranteed to be the last
// call), and a latest-wins consumer would otherwise transiently report a dead
// container as running/stopping (issue #835).
func (i *instance) emit(state execution.ServerState, detail string) {
	i.mu.Lock()
	defer i.mu.Unlock()
	i.emitLocked(state, detail, execution.CrashReasonUnspecified)
}

// emitLocked is the lock-free core of emit. Caller must hold i.mu. reason
// classifies a crashed state the driver can explain (issue #1093).
func (i *instance) emitLocked(state execution.ServerState, detail string, reason execution.CrashReason) {
	if i.closed {
		return
	}
	if i.terminalLatched && !isTerminal(state) {
		return
	}
	if isTerminal(state) {
		i.terminalLatched = true
	}
	ev := execution.StatusEvent{ServerID: i.spec.ServerID, State: state, Detail: detail, CrashReason: reason}
	for {
		select {
		case i.events <- ev:
			return
		default:
		}
		// Buffer full: drop the oldest buffered event and retry so the latest
		// state wins. The retry can race a concurrent reader that just freed a
		// slot, in which case the drain misses and we loop back to the send.
		select {
		case <-i.events:
		default:
		}
	}
}

// ensure the driver satisfies the ExecutionDriver Port, and the LeftoverGuard
// capability the instance manager type-asserts (issue #3672).
var (
	_ execution.ExecutionDriver = (*Driver)(nil)
	_ execution.LeftoverGuard   = (*Driver)(nil)
)

// instance implements the optional log/metrics capabilities the instance manager
// type-asserts (FR-MON-2, FR-MON-3).
var (
	_ execution.LogSource   = (*instance)(nil)
	_ execution.StatsSource = (*instance)(nil)
)

// specPorts returns the game and RCON ports a launch container is created
// with. They are the spec's when it carries them: the ports of the start's
// server.properties seed, which the instance manager wrote into the file before
// the start (issue #4769). The file is the server's own code's to rewrite, a
// Forge installer's run included, so it is not read for them. A start that
// carried no seed, a server with no assigned port, reads them from the file.
func specPorts(spec execution.InstanceSpec) (game, rcon int, err error) {
	if spec.GamePort != 0 {
		return spec.GamePort, spec.RCONPort, nil
	}
	return ports(spec.WorkingDir)
}

// ports reads the server's game and RCON ports from its working-dir
// server.properties, for a start that carried no seed (specPorts), falling
// back to the Minecraft defaults when the file is absent or a key is unset or
// not an integer, as the server does (an out-of-range one is an error). Start
// publishes the game port on the configured host interface at the same host
// port, and RCON on loopback (with no network) at a host port the daemon
// assigns, and records where each is dialed: the relay tunnel and every RCON
// connection dial the recorded ports, never the file again (issue #4513). The
// no-network RCON dial uses the host port the daemon reports after the start,
// not the container port read here (issue #4746).
// The file itself is read by the shared no-follow reader
// (adapters/serverproperties) and parsed by the shared Java-compatible parser
// (internal/javaproperties).
//
// An unreadable file fails the start instead of falling back: the fallback is
// 25565, the relay's port, so a failed read turns a correctly tracked server
// into a host-port collision that never starts (issue #2621). Only an ABSENT file
// still takes the defaults (a legacy server whose working set was never seeded).
// A file the reader refuses — a symlink, dangling or not, a FIFO or other
// non-regular file, an oversized one (issue #3335) — is unreadable, not absent.
func ports(workingDir string) (game, rcon int, err error) {
	data, err := serverproperties.Read(workingDir)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return 0, 0, fmt.Errorf("containerdriver: %w", err)
	}
	props := javaproperties.Parse(data)
	// Each port is resolved as the Minecraft server resolves it, so the port
	// published is the one the server binds, and built from the number: the value
	// read can carry the next line of the file (issues #3345, #3417).
	gamePort, err := serverproperties.GamePort(props["server-port"])
	if err != nil {
		return 0, 0, fmt.Errorf("containerdriver: %w", err)
	}
	rconPort, err := serverproperties.RCONPort(props["rcon.port"])
	if err != nil {
		return 0, 0, fmt.Errorf("containerdriver: %w", err)
	}
	return gamePort, rconPort, nil
}

// serverPorts is where one started launch container's game port and RCON are
// dialed: the game port it was created with, and its RCON port as rconDialPort
// returned it.
type serverPorts struct{ game, rcon int }

// launchPorts records, by server id, the ports each server's started launch
// container is dialed at (issues #4513, #4746). The relay tunnel and every RCON
// connection dial these, not the ports server.properties names at the dial: the
// server's own code can rewrite that file while it runs, and with no network
// configured a dial that followed it would reach any port on the Worker host's
// loopback. A record is made once the launch container has started and its ports
// were read, so a launch that failed, or exited before the read, leaves none at a
// port it does not hold (rconDialPort). It is replaced by the
// server's next started launch and never dropped, so it still serves a dial to a
// container that outlived a failed stop: one entry per server this Worker has
// launched.
type launchPorts struct {
	mu    sync.Mutex
	ports map[string]serverPorts
}

// record stores the ports serverID's launch container, just started, is dialed
// at.
func (l *launchPorts) record(serverID string, game, rcon int) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.ports[serverID] = serverPorts{game: game, rcon: rcon}
}

// get returns the ports serverID's last started launch container is dialed at.
// It errors when none has started on this Worker, as before a server's first
// Forge install finishes; a relaunch still reads the previous launch's ports until
// its own launch container has started.
func (l *launchPorts) get(serverID string) (serverPorts, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	p, ok := l.ports[serverID]
	if !ok {
		return serverPorts{}, fmt.Errorf("containerdriver: no launch container of server %s has started, so it has no ports to dial", serverID)
	}
	return p, nil
}

// launchLabels is a launch container's labels: base, which the driver puts on
// every container of the server, plus the RCON port the startup sweep dials an
// orphan at (labelRCONPort).
func launchLabels(base map[string]string, rconPort int) map[string]string {
	labels := maps.Clone(base)
	labels[labelRCONPort] = strconv.Itoa(rconPort)
	return labels
}

// rconDialAddr is the address an RCON connection dials: host, or the loopback
// RCON is published on when host is empty (no network), at port.
func rconDialAddr(host string, port int) string {
	if host == "" {
		host = rconBindIP
	}
	return net.JoinHostPort(host, strconv.Itoa(port))
}
