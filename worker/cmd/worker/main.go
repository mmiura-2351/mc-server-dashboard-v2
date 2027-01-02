// Command worker is the entry point (the edge / wiring layer) of the Worker
// execution agent. It loads configuration, constructs the gRPC control-plane
// client, and runs the session Runner until SIGINT/SIGTERM triggers a clean
// shutdown (CONTROL_PLANE.md Section 4; CONFIGURATION.md Section 1 keeps config
// reading at the edge).
package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"
	"unicode/utf8"

	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/grpclog"
	"google.golang.org/grpc/keepalive"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/bedrocktunnel"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/clock"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/config"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/containerdriver"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/controlplane"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/datatransfer"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/hostresources"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/rcon"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/regionfsck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/tunnel"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/application/instancemanager"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// version is the Worker build string advertised at registration. Overridden at
// build time via -ldflags "-X main.version=<tag>" (see worker/Dockerfile).
var version = "0.0.0-dev"

// configPathEnv names the env var pointing at the TOML config file (optional).
const configPathEnv = "MCD_WORKER_CONFIG"

func main() {
	cfg, err := config.Load(os.Getenv(configPathEnv), os.Getenv)
	if err != nil {
		// No log.format is loaded yet, so the error is a text record, escaped
		// like any other.
		newLogger(config.LogConfig{Format: "text"}).Error("worker failed", "error", err)
		os.Exit(1)
	}
	logger := newLogger(cfg.Log)
	routeLogs(logger)
	if err := run(context.Background(), cfg, logger); err != nil {
		logger.Error("worker failed", "error", err)
		os.Exit(1)
	}
}

// run wires the Worker from its loaded configuration and blocks until the
// session ends. It returns nil on a signal-driven clean shutdown and an error on
// a fatal wiring/registration failure.
func run(ctx context.Context, cfg config.Config, logger *slog.Logger) error {
	logger.Info("worker configuration loaded", "config", cfg)

	sysClock := clock.System{}
	dialer, err := newSessionDialer(cfg.API, sysClock, logger)
	if err != nil {
		return err
	}
	// Reclaim any snapshot-*.tar spool a crash mid-snapshot left in the scratch root:
	// nothing else GCs them, and each leaks a world-sized file. Run
	// before the held-server scan, which only walks directories and never sees them.
	datatransfer.SweepSnapshotSpools(cfg.Worker.ScratchDir)
	// Likewise the staged file of a files-API edit a crash left in the scratch root
	// between writing it and publishing it. No edit is in flight yet:
	// the session that dispatches them starts below.
	instancemanager.ReclaimEditStaging(cfg.Worker.ScratchDir)
	// The key every generation marker is signed and verified with,
	// created on the first boot. One key serves the boot scan and the manager, so they
	// agree on it and on which servers' failed verifications were already logged. An
	// unusable key does not stop the boot: it is logged, and no marker is believed.
	genKey := instancemanager.LoadGenerationKey(cfg.Worker.ScratchDir, logger)
	// Cancel on SIGINT/SIGTERM for a clean stream shutdown. Created before
	// buildInstanceManager so the tunnel Dialer's splice-teardown (closeAll) is
	// bound to a context that actually cancels on shutdown, not the never-cancelled
	// root ctx.
	sigCtx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()

	// Build the instance manager first: buildInstanceManager runs the container
	// orphan sweep (cd.Sweep), which force-removes every container this Worker
	// previously started. Orphaned containers keep writing to their bind-mounted
	// scratch dirs, so the fsck inside ScanHeldServers must not run until the sweep
	// has quiesced all live writers — and must not run at all when the sweep could not
	// establish that, which is what quiesced reports.
	manager, quiesced, err := buildInstanceManager(sigCtx, cfg, genKey, logger)
	if err != nil {
		return err
	}
	// The manager's background goroutines (the failed-stop-orphan convergers, the
	// status dispatcher, every running instance's status/log/metrics pumps and the
	// deleted-server scratch reclaim) end with the session that owns the manager.
	// Shutdown is ordered: a probe in flight is cancelled at once, and a retry
	// stop or a reclaim in flight is allowed to finish rather than being abandoned
	// half-escalated or half-removed.
	//
	// This runs AFTER runner.Run returns, so the session that drains the manager's
	// merged status/log/metrics streams is already gone. A status, log line or
	// metrics tick still in flight is therefore dropped, deliberately; the
	// individual drops are stated at each pump in instancemanager.go.
	defer manager.Close()
	// The two boot reclaims: every .sweeping-<id>-* tree a displaced-tree sweep or the
	// post-final-snapshot scratch removal renamed aside but did not finish removing, and
	// every .hydrate-<id>-*
	// tree an interrupted hydrate — or a GC path killed between its leftover sweep and its
	// scratch removal — left behind. Nothing else ever reclaims either once
	// the id's scratch dir is gone: the held-set scans skip both prefixes, so the id is
	// never advertised as held and no per-id sweep is offered it again. No hydrate can be
	// in flight to own one either — the session that dispatches hydrates starts below.
	//
	// BOTH ARE GATED ON THE ORPHAN SWEEP HAVING SUCCEEDED. They
	// delete world-sized trees outright, and they share one premise: no container this
	// Worker started is still writing into what is about to be recursively deleted. The
	// container orphan sweep inside buildInstanceManager is what establishes that premise,
	// and its failure is deliberately non-fatal — so the premise can simply be false here.
	//
	// A sweep that failed at an EARLIER boot can leave an orphan running with
	// <scratch>/<id> bind-mounted, and nothing re-adopts containers, so this Worker's
	// instance map does not know it exists. A HydrateTrigger for that id does not rename
	// that live tree aside while the orphan runs: handleHydrate asks the driver first and
	// refuses the hydrate UNAVAILABLE while the driver lists one of the server's
	// containers as live, or cannot list them.
	//
	// Skipping costs a delay: the trees wait for a boot whose sweep succeeds. The
	// leak is recoverable, the deletion is not, which is the same direction every
	// uncertainty in the sweep path already resolves to (sweepDisplaced, putBackSweptTree).
	if quiesced {
		instancemanager.ReclaimInterruptedDisplacedSweeps(cfg.Worker.ScratchDir)
		instancemanager.ReclaimHydrateLeftovers(cfg.Worker.ScratchDir)
	} else {
		logger.Warn("skipping the boot scratch reclaims: the container orphan sweep did not "+
			"establish that no container is still writing into a .sweeping-<id>-* or "+
			"a .hydrate-<id>-* tree here; the next boot whose sweep succeeds reclaims them "+
			"(issues #2799/#3167)",
			"scratch_dir", cfg.Worker.ScratchDir)
	}
	// Advertise the working sets already on the persistent scratch, each tagged
	// with its generation, so the API skips the destructive hydrate on a same-worker
	// restart only when the held generation is fresh enough: a hydrate
	// would unpack the last authoritative snapshot over the live, newer working set
	// and roll the world back, while a stale held set must still hydrate.
	// Invariant: the orphan sweep inside buildInstanceManager must complete before
	// this call; ScanHeldServers fscks region files and regionfsck requires a
	// quiesced working set — scanning a live world races the server's writes and
	// can false-positive a healthy region as corrupt.
	//
	// Completing is not the same as SUCCEEDING, so the sweep's own verdict is threaded
	// in. With quiescence unproven the scan advertises each set at the
	// generation its marker records and skips the fsck, because the torn verdict it
	// would reach on a running orphan's world is an artefact of reading it mid-write —
	// and a verdict blocks the server until an operator removes it.
	// Unlike the reclaims above, this call is NOT skipped: an advertisement withheld
	// reports nothing held, and the API then hydrates every server on this Worker. The
	// gate is on the judgement, not on the report.
	//
	// The list returned here is NOT what the first Register carries: the session
	// replaces it with manager.HeldServers() before every registration,
	// and that scan runs no fsck. A quiesced scan therefore writes its torn verdict to
	// a file beside the marker, which that scan reads, so the
	// verdict reaches the API on the first Register and on every reconnect after it.
	// The returned list still feeds the displaced-tree check below and the boot
	// Capabilities.
	heldServers := instancemanager.ScanHeldServers(cfg.Worker.ScratchDir, genKey, regionfsck.Checker{}, quiesced, logger)
	// Log a WARN for each .displaced-<id> tree whose server id is not in the held
	// set: those trees are orphaned recovery copies — the server was
	// deleted or re-placed elsewhere — and will never be GC'd automatically. The
	// operator should inspect them (STORAGE.md Section 4.6) and remove or recover
	// the world manually.
	instancemanager.WarnOrphanDisplacedTrees(cfg.Worker.ScratchDir, heldServers, logger)
	cpuCores := hostresources.CPUCores()
	memoryBytes := hostresources.MemoryBytes()
	logger.Info("detected host resources", "cpu_cores", cpuCores, "memory_bytes", memoryBytes)
	caps := session.Capabilities{
		WorkerID:      cfg.Worker.ID,
		WorkerVersion: version,
		Drivers:       cfg.Worker.Drivers,
		MaxServers:    cfg.Worker.MaxServers,
		HeldServers:   heldServers,
		Resources: session.HostResources{
			CPUCores:    cpuCores,
			MemoryBytes: memoryBytes,
		},
	}
	manager.WithMetrics(sysClock, time.Duration(cfg.Worker.MetricsIntervalSeconds)*time.Second)
	transferClient, err := buildTransferClient(cfg.API)
	if err != nil {
		return err
	}
	manager.WithTransfer(datatransfer.New(transferClient).WithLogger(logger))
	runner := session.NewRunner(dialer, caps, sysClock, logger, session.WithCommandHandler(manager))

	logger.Info("starting control-plane session", "endpoint", cfg.API.GRPCEndpoint)
	return runner.Run(sigCtx)
}

// containerDriverOptions is the container driver's configuration, taken from the
// Worker's.
func containerDriverOptions(cfg config.Config, logger *slog.Logger) containerdriver.Options {
	c := cfg.Driver.Container
	return containerdriver.Options{
		WorkerID: cfg.Worker.ID, GameBindIP: c.GameBindIP, Network: c.Network, ScratchDir: cfg.Worker.ScratchDir,
		WorldProgress: instancemanager.WorldProgress, RunAsUID: c.User.UID, RunAsGID: c.User.GID,
		LogMaxSize: c.LogMaxSize, LogMaxFile: c.LogMaxFile, Logger: logger,
	}
}

// buildInstanceManager wires the advertised execution drivers and the instance
// manager that handles lifecycle/console commands. RCON for both
// graceful stop and ServerCommand forwarding is opened from the server's
// working-dir server.properties. A driver is constructed only when
// worker.drivers advertises it; the container driver also sweeps leftover
// containers from a previous run before any server is launched.
//
// The second return value reports whether that sweep ESTABLISHED QUIESCENCE: no container
// this Worker previously started is still running, and therefore none can still be writing
// into a scratch tree. It is false when a sweep failed — which stays non-fatal — and every
// boot step that rests on that premise is gated on it: the two scratch reclaims, which
// delete trees, and the held-set scan's region fsck, which judges
// them. Both gates are in run(). It is true when no container driver was
// built, because then this Worker has started no containers at all.
func buildInstanceManager(ctx context.Context, cfg config.Config, genKey *instancemanager.GenerationKey, logger *slog.Logger) (*instancemanager.Manager, bool, error) {
	wc := cfg.Worker
	quiesced := true
	// The servers whose containers the sweep removed, which the manager reports
	// stopped once registered.
	var swept []string

	// containerRconAddr resolves the RCON dial address for a server, as its launch
	// recorded it: at the host loopback, on the host port the daemon
	// published RCON on, or at the MC container's name when a network
	// is configured so RCON is reached over the docker network rather than the
	// unreachable host loopback. With no container driver built there
	// is no such port.
	containerRconAddr := func(serverID string) (string, error) {
		return "", fmt.Errorf("no container driver runs server %s", serverID)
	}
	// containerGameHost resolves the relay tunnel's game dial host for a server,
	// the same way containerRconAddr resolves the RCON host: empty (loopback)
	// unless a container driver with a configured network is built, then the MC
	// container's name so the tunnel reaches the game port over the docker network
	// rather than the worker's own unreachable loopback.
	containerGameHost := func(string) string { return "" }
	// containerGamePort resolves the game port the tunnel dials, the one the
	// server's launch container was created with.
	containerGamePort := func(serverID string) (int, error) {
		return 0, fmt.Errorf("no container driver runs server %s", serverID)
	}
	// containerGeyserAddr resolves the address the Bedrock tunnel sends a
	// server's datagrams to, as the container driver recorded it at launch: the
	// MC container's name when a network is configured, else the host loopback
	// port the daemon published Geyser's UDP port on.
	containerGeyserAddr := func(serverID string) (string, error) {
		return "", fmt.Errorf("no container driver runs server %s", serverID)
	}
	// Every RCON connection, the driver's and the manager's, opens through one
	// Gates, so commands to one server go out one at a time.
	gates := rcon.NewGates()

	drivers := map[string]execution.ExecutionDriver{}
	for _, name := range wc.Drivers {
		switch name {
		case "container":
			docker, err := containerdriver.NewEngineClient(cfg.Driver.Container.DockerHost)
			if err != nil {
				return nil, false, err
			}
			// The container driver dials RCON at the address the driver derives from its
			// topology (loopback when no network, the container name when a network is
			// configured) and the RCON port it recorded at launch; the graceful-stop
			// control func threads that address through.
			openContainerControl := func(ctx context.Context, spec execution.InstanceSpec, rconAddr string) (execution.ServerControl, error) {
				return gates.OpenFromWorkingDir(ctx, spec.ServerID, spec.WorkingDir, rconAddr, spec.MinecraftVersion)
			}
			cd := containerdriver.New(
				docker,
				containerdriver.NewImageSelector(cfg.Driver.Container.Images),
				openContainerControl,
				containerDriverOptions(cfg, logger),
			)
			containerRconAddr = cd.RconAddr
			containerGameHost = cd.GameHost
			containerGamePort = cd.GamePort
			containerGeyserAddr = cd.GeyserAddr
			// The sweep removes every container labelled for this Worker, stopping a
			// running one gracefully first: a Worker restart while servers are up
			// stops those servers. The API learns the result from the first status
			// resync after registration, which reports each removed server stopped;
			// a failed sweep still returns the servers whose containers it swept
			// cleanly.
			swept, err = cd.Sweep(ctx)
			if err != nil {
				// A failed sweep is logged, not fatal: leftover containers block the
				// affected servers' restart but must not stop the Worker from serving.
				// It does, however, leave quiescence UNPROVEN: an orphan may still be
				// running and writing into its bind-mounted scratch tree, which is why
				// the caller's boot reclaims decline rather than delete (run()).
				logger.Warn("container orphan sweep failed", "error", err)
				quiesced = false
			}
			drivers[name] = cd
		}
	}

	// ServerCommand forwarding and the pre-snapshot save-all open RCON by server
	// id; the dial address is resolved from the driver that actually runs that
	// server. Only a container-driven server has one: the RCON port its launch
	// recorded, over the network at its container name when one is
	// configured, else on the host loopback at the host port the daemon published.
	openControl := func(ctx context.Context, serverID, driver, mcVersion string) (execution.ServerControl, error) {
		addr, err := resolveRconAddr(driver, containerRconAddr, serverID)
		if err != nil {
			return nil, err
		}
		return gates.OpenFromWorkingDir(ctx, serverID, filepath.Join(wc.ScratchDir, serverID), addr, mcVersion)
	}
	// The relay dial-back dialer (RELAY.md Section 5) splices a player session to
	// the server's game port, the one its launch container was created with
	// (containerGamePort). ctx here is the signal-cancelled context
	// (run() passes sigCtx), so the splice goroutines are torn down when the Worker
	// receives SIGINT/SIGTERM. The dial host is resolved per server the same way
	// RCON's is: containerGameHost returns the container name when a user-defined
	// network is configured (reached over that network — the worker is itself a
	// container there), otherwise the game bind IP picks the loopback
	// (when 0.0.0.0). tunnelDialerAdapter bridges the application-layer TunnelSpec
	// to the adapter's own Spec, keeping the adapter free of an application-layer
	// import (ARCHITECTURE.md Section 2).
	tunnelDialer := tunnel.New(ctx, cfg.Driver.Container.GameBindIP, containerGameHost, containerGamePort, logger)
	// The Bedrock relay QUIC tunnel manager (docs/app/BEDROCK_TUNNEL.md) dials
	// the Geyser address the container driver resolves (containerGeyserAddr). It
	// shares ctx with the TCP tunnel dialer: cancelling it on SIGINT/SIGTERM
	// gracefully closes every open Bedrock tunnel too.
	bedrockTunnel := bedrocktunnel.New(ctx, containerGeyserAddr, logger)
	return instancemanager.New(drivers, wc.ScratchDir, regionfsck.Checker{}, openControl).
		WithLogger(logger).
		WithWorkerID(wc.ID).
		WithGenerationKey(genKey).
		WithSweptServers(swept).
		WithTunnelDialer(tunnelDialerAdapter{tunnelDialer}).
		WithBedrockTunneler(bedrockTunnelerAdapter{bedrockTunnel}), quiesced, nil
}

// tunnelDialerAdapter adapts a tunnel.Dialer to instancemanager.TunnelDialer,
// translating the application-layer TunnelSpec into the adapter's Spec at the
// wiring edge so neither layer imports the other's value type.
type tunnelDialerAdapter struct{ d *tunnel.Dialer }

func (a tunnelDialerAdapter) Dial(ctx context.Context, spec instancemanager.TunnelSpec) error {
	return a.d.Dial(ctx, tunnel.Spec{
		ServerID: spec.ServerID,
		Endpoint: spec.Endpoint,
		Token:    spec.Token,
		CAPEM:    spec.CAPEM,
	})
}

// bedrockTunnelerAdapter adapts a bedrocktunnel.Manager to
// instancemanager.BedrockTunneler, translating the application-layer
// BedrockTunnelSpec into the adapter's Spec at the wiring edge so neither
// layer imports the other's value type (mirrors tunnelDialerAdapter).
type bedrockTunnelerAdapter struct{ m *bedrocktunnel.Manager }

func (a bedrockTunnelerAdapter) Open(spec instancemanager.BedrockTunnelSpec) error {
	return a.m.Open(bedrocktunnel.Spec{
		ServerID:      spec.ServerID,
		RelayEndpoint: spec.RelayEndpoint,
		BedrockPort:   spec.BedrockPort,
		Token:         spec.Token,
		CAPEM:         spec.CAPEM,
	})
}

func (a bedrockTunnelerAdapter) Close(serverID string) { a.m.Close(serverID) }

// resolveRconAddr picks the RCON dial address for a server. Only a
// container-driven server has one: the address the container driver derives
// from its topology (its container name when a network is configured, the host
// loopback otherwise) and the RCON port its launch recorded. containerRconAddr
// is the container driver's resolver, or the no-container-driver stub that
// always errors. Any other
// driver errors: no port was recorded for it to dial.
func resolveRconAddr(driver string, containerRconAddr func(string) (string, error), serverID string) (string, error) {
	if driver == "container" {
		return containerRconAddr(serverID)
	}
	return "", fmt.Errorf("server %s runs on driver %q, which records no RCON port", serverID, driver)
}

// newLogger builds the structured logger from the log configuration. Secrets are
// masked by logging Config via its slog.LogValuer, never the raw struct.
func newLogger(cfg config.LogConfig) *slog.Logger {
	level := slog.LevelInfo
	_ = level.UnmarshalText([]byte(cfg.Level))

	opts := &slog.HandlerOptions{Level: level}
	out := escapingWriter{os.Stderr}
	var handler slog.Handler
	if cfg.Format == "text" {
		handler = slog.NewTextHandler(out, opts)
	} else {
		handler = slog.NewJSONHandler(out, opts)
	}
	return slog.New(handler)
}

// routeLogs sends the lines other packages log through logger's handler: the
// standard log package's, as Warn records, since each one in these
// binaries' dependencies reports something abnormal, and grpc-go's. Both are
// process-wide, and grpclog's is not safe to change once grpc runs, so main
// calls it once, before anything dials.
func routeLogs(logger *slog.Logger) {
	slog.SetDefault(logger)
	slog.SetLogLoggerLevel(slog.LevelWarn)
	grpclog.SetLoggerV2(newGRPCLogger(logger, os.Getenv))
}

// escapingWriter writes each log line with the characters slog leaves raw
// escaped: DEL in either format, and the C1 and bidi controls in
// json. Text a peer controls could otherwise put a terminal escape sequence or a
// reordering of the line into the log. slog escapes C0, U+2028 and U+2029
// itself, and in text quotes and escapes any value holding one of these but a
// lone DEL. Each is written as \uXXXX, which a json string decodes back to the
// same text. slog hands over a whole record per Write, so no character is split
// across two.
type escapingWriter struct{ w io.Writer }

func (e escapingWriter) Write(p []byte) (int, error) {
	// Almost every record has nothing to escape: hand it on without a copy.
	if bytes.IndexFunc(p, escapedInLog) < 0 {
		return e.w.Write(p)
	}
	out := make([]byte, 0, len(p))
	for i := 0; i < len(p); {
		r, size := utf8.DecodeRune(p[i:])
		if escapedInLog(r) {
			out = fmt.Appendf(out, `\u%04x`, r)
		} else {
			out = append(out, p[i:i+size]...)
		}
		i += size
	}
	if _, err := e.w.Write(out); err != nil {
		return 0, err
	}
	return len(p), nil
}

// escapedInLog reports whether r is one of the characters the API's log
// formats escape (CONFIGURATION.md Section 5.10) other than those slog escapes
// itself: C0, U+2028 and U+2029.
func escapedInLog(r rune) bool {
	switch {
	case r >= 0x7f && r < 0xa0,
		r == 0x061c, r == 0x200e, r == 0x200f,
		r >= 0x202a && r <= 0x202e,
		r >= 0x2066 && r <= 0x2069:
		return true
	}
	return false
}

// controlPlaneKeepalive is the client-side HTTP/2 keepalive for the control
// plane connection: without it a silently dead path (NAT/proxy mapping dropped
// with no FIN/RST) blinds the Worker for
// the kernel TCP retransmission timeout (~15 min on Linux defaults), during
// which sends buffer "successfully" and no commands arrive. A
// PING fires after Time without inbound frames; no ACK within Timeout closes
// the transport, which errors the Session stream and starts the run loop's
// reconnect/backoff. Worst-case detection is Time+Timeout (~30s), symmetric
// with the API-side liveness window (control.heartbeat_timeout_seconds,
// default 30s). PermitWithoutStream also probes a connection whose Session stream
// is not open. Contract: the API server permits this cadence
// (grpc_server.py _keepalive_options sets min_ping_interval_without_data_ms
// to half of Time and permits pings without calls); a faster cadence than the
// server's floor is answered with GOAWAY ENHANCE_YOUR_CALM.
var controlPlaneKeepalive = keepalive.ClientParameters{
	Time:                20 * time.Second,
	Timeout:             10 * time.Second,
	PermitWithoutStream: true,
}

// sessionDialer opens each Session on a gRPC connection of its own, which closing
// the Session's Transport closes. So the session loop's backoff is the only one: a
// grpc.ClientConn that outlives a failed attempt waits out backoffs of its own, up
// to 120 s, before it connects or resolves the API's name again, and the attempts
// meanwhile fail without trying. The one for the name cannot be configured.
type sessionDialer struct {
	connect    func() (*grpc.ClientConn, error)
	credential string
	clock      session.Clock
}

// newSessionDialer builds the session loop's Dialer. An API endpoint or TLS
// configuration that cannot work is an error here, at boot, not at each attempt.
func newSessionDialer(api config.APIConfig, clock session.Clock, logger *slog.Logger) (*sessionDialer, error) {
	connect, err := dial(api, logger)
	if err != nil {
		return nil, err
	}
	return &sessionDialer{connect: connect, credential: api.Credential, clock: clock}, nil
}

func (d *sessionDialer) Dial(ctx context.Context) (session.Transport, error) {
	conn, err := d.connect()
	if err != nil {
		return nil, err
	}
	transport, err := controlplane.NewDialer(conn, d.credential, d.clock).Dial(ctx)
	if err != nil {
		_ = conn.Close()
		return nil, err
	}
	return ownedTransport{Transport: transport, conn: conn}, nil
}

// ownedTransport is a Session's Transport with the connection it alone uses.
type ownedTransport struct {
	session.Transport
	conn *grpc.ClientConn
}

func (t ownedTransport) Close() error {
	return errors.Join(t.Transport.Close(), t.conn.Close())
}

// dial returns the function that opens a gRPC client connection to the API control
// plane, having opened and closed one to check the endpoint. A configured CA file verifies the API's TLS (with optional mTLS when a client cert/key pair
// is set); api.tls.insecure=true selects a plaintext dial, for local development
// or a private network of first-party services, with a loud warning. Config
// validation guarantees at least one of the two is set, and a set CA file wins
// (CONFIGURATION.md Section 6.1).
func dial(api config.APIConfig, logger *slog.Logger) (func() (*grpc.ClientConn, error), error) {
	var creds credentials.TransportCredentials
	if api.TLS.CAFile == "" {
		logger.Warn("dialing the API control plane WITHOUT TLS (api.tls.insecure=true); use only for local " +
			"development or on a private network whose only members are first-party services, such as the " +
			"shipped compose stack's; never for a Worker on another host")
		creds = insecure.NewCredentials()
	} else {
		tlsCfg, err := buildTLSConfig(api.TLS)
		if err != nil {
			return nil, err
		}
		creds = credentials.NewTLS(tlsCfg)
	}

	connect := func() (*grpc.ClientConn, error) {
		conn, err := grpc.NewClient(api.GRPCEndpoint,
			grpc.WithTransportCredentials(creds),
			grpc.WithKeepaliveParams(controlPlaneKeepalive),
			controlplane.MessageSizeDialOption(),
		)
		if err != nil {
			return nil, fmt.Errorf("dial API %q: %w", api.GRPCEndpoint, err)
		}
		return conn, nil
	}
	conn, err := connect()
	if err != nil {
		return nil, err
	}
	_ = conn.Close()
	return connect, nil
}

// buildTransferClient builds the HTTP client for the data plane. A set CA file
// verifies the API's TLS with the same CA bundle and client cert/key pair as the
// control channel (CONFIGURATION.md Section 6.1). Without one
// (api.tls.insecure=true) the transport sets no TLS config, so the scheme of the
// transfer URL the API hands over decides: plaintext for http, or TLS verified
// against the system roots for https.
func buildTransferClient(api config.APIConfig) (*http.Client, error) {
	transport := &http.Transport{}
	if api.TLS.CAFile != "" {
		tlsCfg, err := buildTLSConfig(api.TLS)
		if err != nil {
			return nil, err
		}
		transport.TLSClientConfig = tlsCfg
	}
	return &http.Client{Transport: transport}, nil
}

// buildTLSConfig assembles the control-channel TLS config from the CA bundle and
// an optional mTLS client certificate.
func buildTLSConfig(tlsCfg config.TLSConfig) (*tls.Config, error) {
	caPEM, err := os.ReadFile(tlsCfg.CAFile)
	if err != nil {
		return nil, fmt.Errorf("read CA file %q: %w", tlsCfg.CAFile, err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(caPEM) {
		return nil, fmt.Errorf("CA file %q contained no usable certificates", tlsCfg.CAFile)
	}

	out := &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS13}

	if tlsCfg.ClientCertFile != "" && tlsCfg.ClientKeyFile != "" {
		cert, err := tls.LoadX509KeyPair(tlsCfg.ClientCertFile, tlsCfg.ClientKeyFile)
		if err != nil {
			return nil, fmt.Errorf("load mTLS client cert/key: %w", err)
		}
		out.Certificates = []tls.Certificate{cert}
	}

	return out, nil
}
