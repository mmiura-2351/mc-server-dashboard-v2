package main

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"maps"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/clock"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/config"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/controlplane"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/regionfsck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/application/instancemanager"
	controlplanev1 "github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/controlplane/mcsd/controlplane/v1"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// TestControlPlaneKeepaliveMatchesServerContract pins the client-side keepalive
// parameters the control-plane dial applies. The values are a
// cross-module contract with the API server's enforcement policy
// (api/src/mc_server_dashboard_api/fleet/adapters/grpc_server.py
// _keepalive_options): Time must stay at or above twice the server's
// grpc.http2.min_ping_interval_without_data_ms (10s) or the server answers the
// ping cadence with GOAWAY ENHANCE_YOUR_CALM, and at or above gRPC-Go's 10s
// client floor (below it the library raises it).
func TestControlPlaneKeepaliveMatchesServerContract(t *testing.T) {
	if got, want := controlPlaneKeepalive.Time, 20*time.Second; got != want {
		t.Errorf("controlPlaneKeepalive.Time = %v, want %v", got, want)
	}
	if got, want := controlPlaneKeepalive.Timeout, 10*time.Second; got != want {
		t.Errorf("controlPlaneKeepalive.Timeout = %v, want %v", got, want)
	}
	if !controlPlaneKeepalive.PermitWithoutStream {
		t.Error("controlPlaneKeepalive.PermitWithoutStream = false, want true (probe between Session streams)")
	}
}

// TestAnAttemptAfterAFailedOneConnectsAtOnce pins that the session loop's backoff is
// the only one: an attempt made right after a failed one tries the API itself. On a
// connection kept from the failed attempt it would fail with that attempt's error
// until gRPC's own backoff ran out, 1 s after the first failure and up to 120 s
// after later ones.
func TestAnAttemptAfterAFailedOneConnectsAtOnce(t *testing.T) {
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	addr := lis.Addr().String()
	_ = lis.Close()
	dialer, err := newSessionDialer(
		config.APIConfig{GRPCEndpoint: addr, Credential: "test-credential", TLS: config.TLSConfig{Insecure: true}},
		clock.System{}, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := dialer.Dial(ctx); err == nil {
		t.Fatal("Dial() with the API down = nil, want an error")
	}

	if lis, err = net.Listen("tcp", addr); err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer()
	controlplanev1.RegisterWorkerServiceServer(server, newRegistrationRecorder())
	go func() { _ = server.Serve(lis) }()
	t.Cleanup(server.Stop)
	transport, err := dialer.Dial(ctx)
	if err != nil {
		t.Fatalf("Dial() once the API listens = %v, want a session", err)
	}
	if err := transport.Close(); err != nil {
		t.Errorf("Close() = %v", err)
	}
}

// TestMainFailsFastOnMissingConfig verifies the wiring surfaces a fatal config
// error at boot when required keys are absent (CONFIGURATION.md Section 2): main
// exits 1 and says why. The child sees no MCD_WORKER_* variable, so Load sees
// nothing.
func TestMainFailsFastOnMissingConfig(t *testing.T) {
	if isChild(t) {
		main()
		return
	}
	stderr, code := runChild(t, nil)
	if code != 1 {
		t.Errorf("main() with no config exited %d, want 1", code)
	}
	if !strings.Contains(stderr, "config") {
		t.Errorf("main() wrote %q, want a config error", stderr)
	}
}

// childEnv marks a run of the test binary as runChild's child, by the name of the
// one test it runs.
const childEnv = "MCSD_TEST_CHILD"

// childTimeout bounds a child of runChild. Each exits within a second; the bound
// is there for a main that stops failing and serves instead.
const childTimeout = time.Minute

// runChild runs t again in a child process of the test binary, for a test that
// exits or changes process-wide state. The child sees no MCD_*, GRPC_GO_* or
// GODEBUG variable but those in env, so the ambient environment cannot steer it.
// It returns what the child wrote to stderr and its exit code. t must be a
// top-level test: the child runs t whole.
func runChild(t *testing.T, env map[string]string) (string, int) {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), childTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^"+t.Name()+"$")
	for _, kv := range os.Environ() {
		if !strings.HasPrefix(kv, "MCD_") && !strings.HasPrefix(kv, "GRPC_GO_") && !strings.HasPrefix(kv, "GODEBUG=") {
			cmd.Env = append(cmd.Env, kv)
		}
	}
	for k, v := range env {
		cmd.Env = append(cmd.Env, k+"="+v)
	}
	cmd.Env = append(cmd.Env, childEnv+"="+t.Name())
	var stderr strings.Builder
	cmd.Stderr = &stderr
	err := cmd.Run()
	if ctx.Err() != nil {
		t.Fatalf("the child did not exit within %v; it wrote:\n%s", childTimeout, stderr.String())
	}
	var exitErr *exec.ExitError
	if err != nil && !errors.As(err, &exitErr) {
		t.Fatalf("run the child: %v", err)
	}
	return stderr.String(), cmd.ProcessState.ExitCode()
}

// isChild reports whether this process is runChild's child for t.
func isChild(t *testing.T) bool {
	return os.Getenv(childEnv) == t.Name()
}

// runFromEnv runs the Worker as main does, from the configuration the environment
// gives and with a logger over os.Stderr as it is at the call. It leaves routeLogs
// to main: grpclog's logger is not safe to change while another test's grpc runs.
func runFromEnv(ctx context.Context) error {
	cfg, err := config.Load(os.Getenv(configPathEnv), os.Getenv)
	if err != nil {
		return err
	}
	return run(ctx, cfg, newLogger(cfg.Log))
}

// The container driver bounds its containers' logs at the Worker's configured
// size and file count, not at the driver's own defaults.
func TestContainerDriverOptionsCarryTheLogBound(t *testing.T) {
	var cfg config.Config
	cfg.Driver.Container.LogMaxSize = "10m"
	cfg.Driver.Container.LogMaxFile = 3

	opts := containerDriverOptions(cfg, slog.New(slog.DiscardHandler))

	if opts.LogMaxSize != "10m" || opts.LogMaxFile != 3 {
		t.Fatalf("LogMaxSize, LogMaxFile = %q, %d, want 10m, 3", opts.LogMaxSize, opts.LogMaxFile)
	}
}

// TestResolveRconAddr pins the RCON address-resolution gate: only a
// container-driven server consults the container driver's
// resolver; every other server (and a worker with no container driver built) has
// no recorded RCON port, so there is nothing to dial.
func TestResolveRconAddr(t *testing.T) {
	containerResolver := func(serverID string) (string, error) {
		return "mc-" + serverID + ":25575", nil
	}
	noContainerDriver := func(string) (string, error) {
		return "", errors.New("no container driver")
	}

	tests := []struct {
		name              string
		driver            string
		containerRconAddr func(string) (string, error)
		want              string
		wantErr           bool
	}{
		{
			name:              "container driver resolves to the container driver's address",
			driver:            "container",
			containerRconAddr: containerResolver,
			want:              "mc-srv-1:25575",
		},
		{
			name:              "non-container driver has no address",
			driver:            "other",
			containerRconAddr: containerResolver,
			wantErr:           true,
		},
		{
			name:              "container driver with no container driver built has no address",
			driver:            "container",
			containerRconAddr: noContainerDriver,
			wantErr:           true,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := resolveRconAddr(tc.driver, tc.containerRconAddr, "srv-1")
			if (err != nil) != tc.wantErr || got != tc.want {
				t.Errorf("resolveRconAddr(%q, _, srv-1) = %q, %v, want %q (error %v)", tc.driver, got, err, tc.want, tc.wantErr)
			}
		})
	}
}

// The boot-time scratch reclaims are pinned HERE, at the call site, and not only as
// functions. Both are package-level helpers nothing else invokes, so a unit test of
// the function alone stays green when either call is deleted from run() and boot
// stops reclaiming world-sized trees.
//
// run() is reachable without Docker or a live API. The control-plane dial is lazy
// (grpc.NewClient connects on first use), the container driver's client construction only
// parses the docker host (NewEngineClient), and Run returns nil at once on a cancelled
// context. TestMainFailsFastOnMissingConfig already runs main() for the config leg; this
// covers the scratch legs.
//
// What this test must NOT fake is the orphan sweep's success: the
// reclaims are gated on it (see run()), so boot is given a docker socket that ANSWERS the
// sweep's container list — with no containers, which is the quiescence the reclaims
// require. The failed-sweep half is TestBootLeavesScratchLeftoversWhenTheOrphanSweepFails.
func TestBootReclaimsScratchLeftovers(t *testing.T) {
	scratch := t.TempDir()
	gone := []string{
		seedScratchTree(t, filepath.Join(scratch, ".hydrate-s1-123456")),
		seedScratchTree(t, filepath.Join(scratch, ".hydrate-s1-superseded-654321")),
		seedScratchTree(t, filepath.Join(scratch, ".sweeping-s1-123456")),
	}
	// A live working set and a displaced recovery tree are NOT boot garbage: the first
	// is what the held-set scan advertises, the second is retained for operator
	// recovery until a successful snapshot sweeps it.
	kept := []string{
		seedScratchTree(t, filepath.Join(scratch, "s1")),
		seedScratchTree(t, filepath.Join(scratch, ".displaced-s2")),
	}

	ctx, cancel := context.WithCancel(context.Background())
	// The session's first dial is the end of the boot sequence — everything asserted below
	// has already happened by then — so that connection is where this test sends the
	// shutdown, rather than pre-cancelling a context the orphan sweep's own Engine call
	// needs. The timer only backstops it: a boot that never reaches the session then fails
	// on the assertions instead of hanging the package.
	endpoint := cancelOnFirstDial(t, cancel)
	backstop := time.AfterFunc(30*time.Second, cancel)
	t.Cleanup(func() { backstop.Stop() })
	setBootEnv(t, scratch, fakeDockerSocket(t), endpoint)

	if err := runFromEnv(ctx); err != nil {
		t.Fatalf("run() = %v, want nil: this test needs the boot sequence to complete and the "+
			"session to return, as a clean shutdown does", err)
	}

	for _, dir := range gone {
		if _, err := os.Stat(dir); !os.IsNotExist(err) {
			t.Errorf("%s survived boot (stat err = %v): nothing else ever reclaims one — the "+
				"id's scratch dir is gone, so it is never advertised as held and no per-id "+
				"sweep is offered it again (issues #3167 / #2799)", filepath.Base(dir), err)
		}
	}
	for _, dir := range kept {
		if _, err := os.Stat(dir); err != nil {
			t.Errorf("boot removed %s, which is not boot garbage: %v", filepath.Base(dir), err)
		}
	}
}

// The reclaims run AFTER the container orphan sweep, and that order is the load-bearing
// one: the sweep is what stops a container from still writing into a tree it holds under
// its pre-park-aside name, and both reclaims rest on "no writer is left". The sweep
// lives inside buildInstanceManager, so this test fails the manager build outright — an
// unsupported docker host, which NewEngineClient refuses without contacting Docker — and
// asserts the trees are untouched. Hoisting either reclaim above buildInstanceManager
// therefore fails here.
//
// The remaining ordering — the two reclaims against ScanHeldServers below them — is not
// pinned, and cannot regress into a fault: both scans skip .hydrate- and .sweeping- names
// by prefix (isReservedScratchName, pinned by
// TestHydrateScratchIsDiscoveredAndCrashLeftTreesAreReclaimed and
// TestInterruptedDisplacedSweepIsNotAdvertisedAsHeld), so the held set is identical
// whichever side of the scan the reclaims run on.
func TestBootReclaimsWaitForTheContainerOrphanSweep(t *testing.T) {
	scratch := t.TempDir()
	leftovers := []string{
		seedScratchTree(t, filepath.Join(scratch, ".hydrate-s1-123456")),
		seedScratchTree(t, filepath.Join(scratch, ".sweeping-s1-123456")),
	}
	// The endpoint is never dialled: the context is already cancelled, so the session
	// returns before it would be.
	setBootEnv(t, scratch, "tcp://127.0.0.1:2375", "127.0.0.1:1")

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	err := runFromEnv(ctx)
	if err == nil {
		t.Fatal("run() with an unsupported docker host returned nil, want the instance-manager " +
			"build to fail: this test places that failure between the orphan sweep and the " +
			"reclaims, and cannot observe the order without it")
	}

	for _, dir := range leftovers {
		if _, statErr := os.Stat(dir); statErr != nil {
			t.Errorf("%s was reclaimed although the instance-manager build failed (%v): the boot "+
				"reclaims must run after the container orphan sweep, which that build owns — a "+
				"container still writing into the tree would otherwise be swept out from under "+
				"(issues #3167 / #2799); stat err = %v", filepath.Base(dir), err, statErr)
		}
	}
}

// A FAILED container orphan sweep leaves the boot reclaims with nothing to stand on, so
// they must delete nothing. Both of them rest on one premise —
// no container this Worker started is still writing into a tree they are about to
// recursively delete — and the sweep is what establishes it. A failed sweep is
// deliberately non-fatal (buildInstanceManager logs it: a docker socket flap must not stop
// the Worker from serving), so the premise can simply be false here.
//
// The path that makes it dangerous rather than untidy: a sweep that failed at an EARLIER
// boot leaves an orphan running with <scratch>/<id> bind-mounted, and the Worker does not
// know about it (nothing re-adopts containers, so its instance map is empty). A
// HydrateTrigger for that id therefore proceeds and renames the live tree aside — to
// .hydrate-<id>-superseded-* when the .displaced-<id> slot is occupied, and
// to .displaced-<id> otherwise, from where a later successful snapshot's sweep renames it
// to .sweeping-<id>-*. The orphan's mount follows the inode, so it keeps writing into the
// renamed tree. A boot whose sweep fails again would then delete a LIVE world, and the
// server's open descriptors would keep writing into unlinked inodes, losing everything
// after that too.
//
// Skipping costs a delay: the trees wait for a boot whose sweep succeeds, and that is
// strictly better than deleting a live world, because the leak is recoverable and the
// deletion is not.
func TestBootLeavesScratchLeftoversWhenTheOrphanSweepFails(t *testing.T) {
	scratch := t.TempDir()
	leftovers := []string{
		seedScratchTree(t, filepath.Join(scratch, ".hydrate-s1-123456")),
		seedScratchTree(t, filepath.Join(scratch, ".hydrate-s1-superseded-654321")),
		seedScratchTree(t, filepath.Join(scratch, ".sweeping-s1-123456")),
	}
	// A docker socket that does not exist: the sweep's container list fails, which
	// buildInstanceManager logs and does not treat as fatal, so boot continues.
	setBootEnv(t, scratch, "unix://"+filepath.Join(t.TempDir(), "no-such-docker.sock"), "127.0.0.1:1")

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := runFromEnv(ctx); err != nil {
		t.Fatalf("run() = %v, want nil: a failed orphan sweep is non-fatal by design, and this "+
			"test needs boot to reach the reclaims and decline them", err)
	}

	for _, dir := range leftovers {
		if _, err := os.Stat(dir); err != nil {
			t.Errorf("%s was reclaimed although the container orphan sweep failed: the sweep is "+
				"what proves no orphan is still writing into that tree, and without it this can "+
				"be a running server's live world (%v)", filepath.Base(dir), err)
		}
	}
}

// s1 is the held server the boot tests below seed. The held-set scans advertise only
// directories named by a server id, which is a UUID.
const s1 = "5d3c2b1a-0f9e-4d8c-8b7a-6f5e4d3c2b1a"

// The held-set scan's region fsck rests on the SAME premise as the two boot reclaims —
// nobody is writing into what it reads — and the container orphan sweep is what
// establishes it, so it is gated on the sweep too. The two tests below are
// that gate's legs at the real call site: the fsck exists to catch a durable gen-N marker
// left next to a torn world by a power loss, and its verdict is only
// meaningful on a quiesced set, which regionfsck states as its own contract. After a
// FAILED sweep an orphan can still be running with <scratch>/<id> bind-mounted and the
// Worker does not know it (nothing re-adopts containers), so the scan can read a
// mid-write world and call it torn — a false verdict that blocks a live server until an
// operator removes it.
//
// Both legs are asserted at the Register payload, which is how the verdict reaches the
// API. run() hands its scan result to session.NewRunner, but Runner.runOnce
// REPLACES caps.HeldServers with the command handler's in-session HeldServers() before
// every registration, including the first (session.go), and that scan runs
// no fsck. The boot verdict reaches the wire only because a quiesced boot writes it to a
// file that scan reads; a verdict kept only in the boot list is overwritten before the
// first Register leaves. The WARN assertions stay alongside: the line is what an operator
// reads, and it names the generation and the corrupt file a recovery needs (STORAGE.md
// Section 4.7).
func TestBootDoesNotJudgeHeldWorldsWhenTheOrphanSweepFails(t *testing.T) {
	scratch := t.TempDir()
	seedTornWorkingSet(t, filepath.Join(scratch, s1), 9)
	seeded, err := os.ReadFile(filepath.Join(scratch, s1, ".mcsd_generation"))
	if err != nil {
		t.Fatal(err)
	}
	cp := newRegistrationRecorder()
	// A docker socket that does not exist: the sweep's container list fails, which
	// buildInstanceManager logs and does not treat as fatal, so boot continues unquiesced.
	setBootEnv(t, scratch, "unix://"+filepath.Join(t.TempDir(), "no-such-docker.sock"), cp.start(t))
	t.Setenv("MCD_WORKER_LOG_LEVEL", "warn")
	logged := captureStderr(t)

	stop := runInBackground(t)
	first := cp.nextRegister(t)
	stop()

	// The set must still be ENUMERATED, at its recorded generation: dropping it from the
	// advertisement would report nothing held and make the API hydrate every server on this
	// Worker, and a torn verdict could block what may be a running orphan's live world.
	if want := map[string]advertised{s1: {gen: 9}}; !maps.Equal(first, want) {
		t.Errorf("Register #1 held_servers = %v, want %v: a boot whose orphan sweep failed must "+
			"advertise the recorded generation unjudged (issue #3171)", first, want)
	}
	if got, err := os.ReadFile(filepath.Join(scratch, s1, ".mcsd_generation")); err != nil || string(got) != string(seeded) {
		t.Errorf("s1 marker = %q (err %v) after an unquiesced boot, want %q untouched", got, err, seeded)
	}
	if _, err := os.Lstat(filepath.Join(scratch, s1, ".mcsd_generation.torn")); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("s1 torn verdict stat err = %v after an unquiesced boot, want none written: a boot "+
			"that cannot prove no orphan is writing must not persist a torn verdict (issue #3171)", err)
	}
	out := logged()
	if strings.Contains(out, "has a corrupt region") {
		t.Errorf("boot judged s1's world torn although the container orphan sweep failed: the "+
			"sweep is what proves nothing is writing into it, and a mid-write read of a running "+
			"orphan's live world reads as torn (issue #3171)\nboot log:\n%s", out)
	}
	for _, want := range []string{"skipping the held-set region fsck", `"server_id":"` + s1 + `"`, `"generation":9`} {
		if !strings.Contains(out, want) {
			t.Errorf("boot log does not contain %q: the scan must still advertise s1 at the "+
				"generation its marker records (issue #3171)\nboot log:\n%s", want, out)
		}
	}
}

// The quiesced leg: on a boot whose sweep DID establish that nothing is writing, a
// genuinely torn set must be advertised torn, at the generation its marker records —
// on the FIRST Register and on every re-registration after it. The
// API replaces its held map wholesale on each Register, so a reconnect that dropped the
// verdict would lose it.
//
// This leg is also what keeps the failed-sweep leg honest: both use the same fixture, so
// if that image ever stopped reading as torn, this test fails instead of the other one
// passing vacuously.
func TestBootJudgesATornHeldWorldWhenTheOrphanSweepSucceeds(t *testing.T) {
	scratch := t.TempDir()
	seedTornWorkingSet(t, filepath.Join(scratch, s1), 9)
	cp := newRegistrationRecorder()
	// The sweep must SUCCEED here, so boot is given a docker socket that answers its
	// container list — the same arrangement TestBootReclaimsScratchLeftovers needs.
	setBootEnv(t, scratch, fakeDockerSocket(t), cp.start(t))
	t.Setenv("MCD_WORKER_LOG_LEVEL", "warn")
	logged := captureStderr(t)

	stop := runInBackground(t)
	// The recorder ends each stream right after its ack, so the second Register is the
	// Worker's reconnect within the same process — no reboot, no second boot scan.
	first := cp.nextRegister(t)
	second := cp.nextRegister(t)
	stop()

	want := map[string]advertised{s1: {gen: 9, torn: true}}
	for i, got := range []map[string]advertised{first, second} {
		if !maps.Equal(got, want) {
			t.Errorf("Register #%d held_servers = %v, want %v: a torn held set must reach the API "+
				"torn, at its recorded generation, on every registration of a boot whose orphan "+
				"sweep succeeded (issues #3178, #3204)", i+1, got, want)
		}
	}
	out := logged()
	for _, want := range []string{
		"held set has a corrupt region; recorded it torn",
		`"server_id":"` + s1 + `"`,
		// What an operator recovering the set needs (STORAGE.md Section 4.7).
		`"recorded_generation":9`,
		`"example":"r.0.0.mca"`,
	} {
		if !strings.Contains(out, want) {
			t.Errorf("boot log does not contain %q (issues #834, #3178)\nboot log:\n%s", want, out)
		}
	}
}

// A hydrate over a set the boot judged torn is refused WORKING_SET_TORN on the wire, and
// the set stays advertised torn: the set may hold the only copy of the
// world, so no hydrate replaces it, and only an operator removes the verdict.
//
// run() cannot host this leg (it builds the real data-plane client), so the composition is
// rebuilt from the same real parts — the quiesced boot scan, a real Manager, the real
// control-plane adapter and session Runner — with only the data plane faked: a Transfer
// that would swap in a sound tree, were it called.
func TestHydrateOverABootJudgedTornSetIsRefusedAndTheSetStaysTorn(t *testing.T) {
	scratch := t.TempDir()
	seedTornWorkingSet(t, filepath.Join(scratch, s1), 9)
	key := instancemanager.LoadGenerationKey(scratch, nil)
	boot := instancemanager.ScanHeldServers(scratch, key, regionfsck.Checker{}, true, nil)
	manager := instancemanager.New(nil, scratch, regionfsck.Checker{}, nil).WithGenerationKey(key).WithTransfer(soundTreeTransfer{gen: 9})
	t.Cleanup(manager.Close)

	cp := newRegistrationRecorder()
	results := make(chan *controlplanev1.CommandResult, 1)
	// On the first stream only, play the API's part: dispatch a hydrate, wait for its
	// result, then end the stream so the Worker re-registers.
	cp.afterAck = func(n int, stream controlplanev1.WorkerService_SessionServer) error {
		if n != 1 {
			return nil
		}
		if err := stream.Send(&controlplanev1.ApiMessage{
			CorrelationId: "hydrate-s1",
			Payload: &controlplanev1.ApiMessage_ApiCommand{ApiCommand: &controlplanev1.ApiCommand{
				CommandId: "hydrate-s1",
				ServerId:  s1,
				Command: &controlplanev1.ApiCommand_Hydrate{Hydrate: &controlplanev1.HydrateTrigger{
					TransferUrl: "http://data-plane.invalid/hydrate", TransferToken: "token",
				}},
			}},
		}); err != nil {
			return err
		}
		for {
			msg, err := stream.Recv()
			if err != nil {
				return err
			}
			if r := msg.GetCommandResult(); r != nil {
				results <- r
				return nil
			}
		}
	}
	conn, err := grpc.NewClient(cp.start(t), grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	runner := session.NewRunner(
		controlplane.NewDialer(conn, "test-credential", clock.System{}),
		session.Capabilities{WorkerID: "worker-repair", Drivers: []string{"container"}, HeldServers: boot},
		clock.System{}, slog.New(slog.NewTextHandler(io.Discard, nil)),
		session.WithCommandHandler(manager),
		session.WithBackoff(session.Backoff{Initial: time.Millisecond, Max: time.Millisecond, Multiplier: 2}),
	)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { _ = runner.Run(ctx); close(done) }()
	t.Cleanup(func() { cancel(); <-done })

	want := map[string]advertised{s1: {gen: 9, torn: true}}
	if got := cp.nextRegister(t); !maps.Equal(got, want) {
		t.Fatalf("Register #1 held_servers = %v, want %v: the boot judged s1 torn (issue #3204)", got, want)
	}
	select {
	case r := <-results:
		if r.GetSuccess() || r.GetError().GetCode() != controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_WORKING_SET_TORN {
			t.Fatalf("hydrate result = %v, want refused WORKING_SET_TORN", r)
		}
	case <-time.After(30 * time.Second):
		t.Fatal("no CommandResult for the hydrate reached the control plane")
	}
	if got := cp.nextRegister(t); !maps.Equal(got, want) {
		t.Errorf("Register #2 held_servers = %v, want %v: a refused hydrate leaves the set torn (issue #3204)", got, want)
	}
}

// A server whose container the boot's orphan sweep removed is reported stopped once the
// Worker has registered: nothing else ever tells the API. The sweep's
// result has to reach the manager at the call site, which is what this pins: the fake
// daemon lists one exited container for s1 and accepts its remove.
func TestBootReportsTheServerItsOrphanSweepRemovedStopped(t *testing.T) {
	statuses := make(chan *controlplanev1.Event, 4)
	cp := newRegistrationRecorder()
	cp.afterAck = func(_ int, stream controlplanev1.WorkerService_SessionServer) error {
		for {
			msg, err := stream.Recv()
			if err != nil {
				return err
			}
			if ev := msg.GetEvent(); ev.GetStatusChange() != nil {
				statuses <- ev
			}
		}
	}
	setBootEnv(t, t.TempDir(), sweptDockerSocket(t, s1), cp.start(t))
	stop := runInBackground(t)
	defer stop()
	cp.nextRegister(t)

	select {
	case ev := <-statuses:
		if ev.GetServerId() != s1 || ev.GetStatusChange().GetState() != controlplanev1.ServerState_SERVER_STATE_STOPPED {
			t.Fatalf("first status after Register = %s %v, want %s STOPPED",
				ev.GetServerId(), ev.GetStatusChange().GetState(), s1)
		}
	case <-time.After(30 * time.Second):
		t.Fatal("no StatusChange reached the control plane for the swept server")
	}
}

// soundTreeTransfer is the refused hydrate's data plane: Hydrate would replace the working
// set with a structurally sound one and report gen as the store generation it served, so
// a hydrate that reached it would clear the tear. The embedded Transfer is nil, so any
// other data-plane call panics the test — nothing else should be reached.
type soundTreeTransfer struct {
	instancemanager.Transfer
	gen uint64
}

func (s soundTreeTransfer) Hydrate(_ context.Context, _, _, workingDir, _ string, _ func(uint64) []byte) (uint64, error) {
	if err := os.RemoveAll(workingDir); err != nil {
		return 0, err
	}
	if err := os.MkdirAll(filepath.Join(workingDir, "region"), 0o750); err != nil {
		return 0, err
	}
	// Two zeroed header sectors: a region file that references no chunk, which no rule can
	// call torn.
	return s.gen, os.WriteFile(filepath.Join(workingDir, "region", "r.0.0.mca"), make([]byte, 2*4096), 0o640)
}

// registrationRecorder is an in-process control plane that records the held_servers of
// every Register, acks it, and then runs afterAck — by default nothing, which ends the
// stream and so drives the Worker's reconnect and its next Register.
type registrationRecorder struct {
	controlplanev1.UnimplementedWorkerServiceServer

	registers chan map[string]advertised
	afterAck  func(n int, stream controlplanev1.WorkerService_SessionServer) error

	mu sync.Mutex
	n  int
}

func newRegistrationRecorder() *registrationRecorder {
	return &registrationRecorder{registers: make(chan map[string]advertised, 16)}
}

// advertised is one held_servers entry of a Register: the generation and whether the
// Worker reports the set torn.
type advertised struct {
	gen  uint64
	torn bool
}

func (s *registrationRecorder) Session(stream controlplanev1.WorkerService_SessionServer) error {
	first, err := stream.Recv()
	if err != nil {
		return err
	}
	if first.GetRegister() == nil {
		return status.Error(codes.FailedPrecondition, "first message must be Register")
	}
	held := map[string]advertised{}
	for _, h := range first.GetRegister().GetHeldServers() {
		held[h.GetServerId()] = advertised{gen: h.GetGeneration(), torn: h.GetTorn()}
	}
	s.mu.Lock()
	s.n++
	n := s.n
	s.mu.Unlock()
	select {
	case s.registers <- held:
	case <-stream.Context().Done():
		return stream.Context().Err()
	}
	if err := stream.Send(&controlplanev1.ApiMessage{
		Payload: &controlplanev1.ApiMessage_RegisterAck{RegisterAck: &controlplanev1.RegisterAck{
			HeartbeatInterval: durationpb.New(time.Minute),
		}},
	}); err != nil {
		return err
	}
	if s.afterAck != nil {
		return s.afterAck(n, stream)
	}
	return nil
}

// start serves the recorder on a loopback TCP port — run() dials a real endpoint — and
// returns its address.
func (s *registrationRecorder) start(t *testing.T) string {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	gs := grpc.NewServer()
	controlplanev1.RegisterWorkerServiceServer(gs, s)
	go func() { _ = gs.Serve(l) }()
	t.Cleanup(gs.Stop)
	return l.Addr().String()
}

// nextRegister returns the held_servers of the next Register the recorder received.
// The budget only bounds a boot that never registers; it is generous because the
// boot before the first Register fsyncs (the torn verdict's write):
// under a parallel `make check` that has outlasted thirty seconds, and under
// artificial disk load a minute.
func (s *registrationRecorder) nextRegister(t *testing.T) map[string]advertised {
	t.Helper()
	select {
	case held := <-s.registers:
		return held
	case <-time.After(5 * time.Minute):
		t.Fatal("no Register reached the control plane")
		return nil
	}
}

// runInBackground starts run() and returns the func that shuts it down, as a signal does,
// and checks it returned nil. The shutdown is also registered as cleanup — after
// captureStderr's when called after it, so it runs first — so a t.Fatal in between cannot
// leave boot running into a restored stderr.
func runInBackground(t *testing.T) func() {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- runFromEnv(ctx) }()
	var once sync.Once
	stop := func() {
		once.Do(func() {
			cancel()
			if err := <-done; err != nil {
				t.Errorf("run() = %v, want nil: boot must reach the session, and a clean "+
					"shutdown returns nil", err)
			}
		})
	}
	t.Cleanup(stop)
	return stop
}

// setBootEnv gives run() the configuration Load accepts, pointed at the test's own scratch
// dir, docker host and control-plane endpoint — the three knobs that decide what the boot
// sequence does. No MCD_WORKER_* value is inherited: a malformed ambient one would fail
// these tests during configuration loading instead of at the boot step they exercise.
// The variables are bootEnv's, some of them set to empty.
func setBootEnv(t *testing.T, scratch, dockerHost, grpcEndpoint string) {
	t.Helper()
	keys := bootEnv(scratch, dockerHost, grpcEndpoint)
	for k, v := range keys {
		t.Setenv(k, v)
	}
	// The claim above is checked, not trusted: an MCD_WORKER_* variable this map does not
	// name is one the ambient environment still controls, and a malformed value there fails
	// these tests in configuration loading instead of at the boot step they exercise. Only
	// a variable that is actually SET can do that, which is exactly what this sees — so a
	// key added to applyEnv and missed here surfaces the first time anyone's environment
	// carries it, including CI's.
	for _, kv := range os.Environ() {
		name, _, _ := strings.Cut(kv, "=")
		if !strings.HasPrefix(name, "MCD_WORKER_") {
			continue
		}
		if _, isolated := keys[name]; !isolated {
			t.Fatalf("%s is set in the environment but setBootEnv does not isolate it: these "+
				"tests would exercise the ambient value, and a malformed one would fail them "+
				"in config loading rather than at the boot step under test", name)
		}
	}
}

// bootEnv is the configuration setBootEnv gives run(), as variable names and values. The
// comment on each is what the boot path does with it.
func bootEnv(scratch, dockerHost, grpcEndpoint string) map[string]string {
	return map[string]string{
		"MCD_WORKER_CONFIG":                          "", // no TOML layer: defaults + env only
		"MCD_WORKER_API_GRPC_ENDPOINT":               grpcEndpoint,
		"MCD_WORKER_API_CREDENTIAL":                  "test-credential",
		"MCD_WORKER_API_TLS_INSECURE":                "true", // no CA file to build, plaintext dial
		"MCD_WORKER_API_TLS_CA_FILE":                 "",
		"MCD_WORKER_API_TLS_CLIENT_CERT_FILE":        "",
		"MCD_WORKER_API_TLS_CLIENT_KEY_FILE":         "",
		"MCD_WORKER_WORKER_ID":                       "11111111-1111-1111-1111-111111111111",
		"MCD_WORKER_WORKER_SCRATCH_DIR":              scratch,
		"MCD_WORKER_WORKER_DRIVERS":                  "container", // the only driver config accepts
		"MCD_WORKER_WORKER_MAX_SERVERS":              "1",
		"MCD_WORKER_WORKER_METRICS_INTERVAL_SECONDS": "15", // the stock cadence
		"MCD_WORKER_DRIVER_CONTAINER_IMAGES":         "21=eclipse-temurin:21-jre",
		"MCD_WORKER_DRIVER_CONTAINER_NETWORK":        "",
		"MCD_WORKER_DRIVER_CONTAINER_GAME_BIND_IP":   "127.0.0.1", // validated as an IP
		"MCD_WORKER_DRIVER_CONTAINER_DOCKER_HOST":    dockerHost,
		// The boot path warns about the plaintext dial and, in the failed-sweep tests,
		// about the sweep it could not run; neither is what these tests assert, so keep
		// the suite output clean.
		"MCD_WORKER_LOG_LEVEL":  "error",
		"MCD_WORKER_LOG_FORMAT": "json",
	}
}

// dockerSocket is the fake Engine's socket, bound and dialled by this name relative to
// the test's own temp dir: a unix socket path holds at most 107 bytes, so the absolute
// path under a long tmp root would not bind.
const dockerSocket = "docker.sock"

// listenDockerSocket makes the test's working directory a fresh temp dir and binds
// dockerSocket in it. It closes the listener before the working directory is
// restored, so the close unlinks this test's socket and no other file.
func listenDockerSocket(t *testing.T) net.Listener {
	t.Helper()
	t.Chdir(t.TempDir())
	l, err := net.Listen("unix", dockerSocket)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = l.Close() })
	return l
}

// fakeDockerSocket serves the one Engine call a no-container orphan sweep makes — the
// labelled container list — over a unix socket, so cd.Sweep SUCCEEDS and boot's quiescence
// premise holds for real rather than by assumption. Anything else the sweep might call is
// a test failure, not a 404 to shrug at: it would mean this fake no longer stands in for
// the sweep it is imitating.
func fakeDockerSocket(t *testing.T) string {
	t.Helper()
	l := listenDockerSocket(t)
	srv := &http.Server{
		ReadHeaderTimeout: 5 * time.Second,
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if !strings.HasSuffix(r.URL.Path, "/containers/json") {
				t.Errorf("fake docker: unexpected Engine call %s %s, want only the orphan "+
					"sweep's container list", r.Method, r.URL.Path)
				http.NotFound(w, r)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte("[]"))
		}),
	}
	go func() { _ = srv.Serve(l) }()
	t.Cleanup(func() { _ = srv.Close() })
	return "unix://" + dockerSocket
}

// sweptDockerSocket serves the Engine calls a sweep of one exited orphan makes: the
// labelled container list, naming one exited container of serverID, and its remove.
func sweptDockerSocket(t *testing.T, serverID string) string {
	t.Helper()
	l := listenDockerSocket(t)
	srv := &http.Server{
		ReadHeaderTimeout: 5 * time.Second,
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			switch {
			case r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/containers/json"):
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`[{"Id":"c1","Names":["/mcsd-` + serverID + `"],"State":"exited",` +
					`"Labels":{"mcsd.worker.id":"11111111-1111-1111-1111-111111111111","mcsd.server.id":"` + serverID + `"}}]`))
			case r.Method == http.MethodDelete && strings.HasSuffix(r.URL.Path, "/containers/c1"):
				w.WriteHeader(http.StatusNoContent)
			default:
				t.Errorf("fake docker: unexpected Engine call %s %s", r.Method, r.URL.Path)
				http.NotFound(w, r)
			}
		}),
	}
	go func() { _ = srv.Serve(l) }()
	t.Cleanup(func() { _ = srv.Close() })
	return "unix://" + dockerSocket
}

// cancelOnFirstDial returns a control-plane endpoint whose first inbound connection
// cancels the boot context. The session's dial is the first thing in run() to open that
// connection (grpc.NewClient is lazy, so nothing before the session touches it), which
// makes it a signal that the whole boot sequence has run — without pre-cancelling a
// context the orphan sweep's own Engine call needs.
func cancelOnFirstDial(t *testing.T, cancel context.CancelFunc) string {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = l.Close() })
	go func() {
		for {
			conn, err := l.Accept()
			if err != nil {
				return
			}
			cancel()
			_ = conn.Close()
		}
	}()
	return l.Addr().String()
}

// seedTornWorkingSet creates a held working set whose one region file is GENUINELY torn,
// alongside the generation marker the scan reads: an 8 KiB file holding only the two
// header sectors, whose location entry 0 points at sector 2 — exactly EOF — so the chunk
// it references starts past the end of the file (regionfsck's sector_out_of_bounds). This
// is the shape a crash mid-chunk-save leaves, and the one the fsck exists to catch.
//
// The image is spelled out here rather than shared with the instancemanager fixtures,
// which are behind an internal package's test files; the two boot tests are paired so
// the shape cannot rot silently — the sweep-succeeded leg fails the moment this stops
// reading as torn.
func seedTornWorkingSet(t *testing.T, dir string, gen int) {
	t.Helper()
	// The marker is the Worker's own, signed under the key at the scratch root that boot
	// loads too, so it is written the way the Worker writes it: by a hydrate
	// through a manager given that key, whose data plane leaves the tree as it is. The
	// hydrate runs before the region is torn, since a hydrate over a torn set is refused.
	scratch, id := filepath.Dir(dir), filepath.Base(dir)
	m := instancemanager.New(nil, scratch, regionfsck.Checker{}, nil).
		WithGenerationKey(instancemanager.LoadGenerationKey(scratch, nil)).
		WithTransfer(stampOnlyTransfer{gen: uint64(gen)})
	defer m.Close()
	if res := m.Handle(context.Background(), session.Command{CommandID: "seed", ServerID: id, Kind: "HydrateTrigger"}); !res.Success {
		t.Fatalf("stamping %s's marker: %+v", id, res)
	}
	region := make([]byte, 2*4096)
	region[2] = 2 // location entry 0: sector offset 2, which is EOF in an 8 KiB file.
	region[3] = 1 // one sector.
	if err := os.MkdirAll(filepath.Join(dir, "region"), 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "region", "r.0.0.mca"), region, 0o640); err != nil {
		t.Fatal(err)
	}
}

// stampOnlyTransfer is a data plane whose hydrate leaves the working set as it is and
// reports gen, so the marker the manager writes after it is the hydrate's only effect.
// The embedded Transfer is nil, so any other data-plane call panics the test.
type stampOnlyTransfer struct {
	instancemanager.Transfer
	gen uint64
}

func (s stampOnlyTransfer) Hydrate(context.Context, string, string, string, string, func(uint64) []byte) (uint64, error) {
	return s.gen, nil
}

// captureStderr redirects os.Stderr to a pipe for the rest of the test and returns the
// reader for what boot logged there — runFromEnv builds boot's logger over os.Stderr
// (newLogger), so this is where a test of the wiring observes a boot decision that nothing
// else exposes. The returned func restores os.Stderr and reads the pipe once; it is also
// registered as cleanup, so a t.Fatal inside the captured window cannot leave the process
// logging into a closed pipe. The pipe's buffer bounds what may be logged before the read:
// at level warn the whole boot writes a handful of lines, far under it, and a boot that
// exceeded it would block rather than lose output.
func captureStderr(t *testing.T) func() string {
	t.Helper()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	orig := os.Stderr
	os.Stderr = w
	var once sync.Once
	var out string
	read := func() string {
		once.Do(func() {
			os.Stderr = orig
			_ = w.Close()
			b, readErr := io.ReadAll(r)
			_ = r.Close()
			if readErr != nil {
				t.Errorf("read captured stderr: %v", readErr)
			}
			out = string(b)
		})
		return out
	}
	t.Cleanup(func() { read() })
	return read
}

// seedScratchTree creates a world-shaped directory: what a live working set, a crash-left
// hydrate tree and an interrupted displaced sweep's tree all look like on disk, which is
// the point — only the NAME tells the boot reclaims which is which.
func seedScratchTree(t *testing.T, dir string) string {
	t.Helper()
	if err := os.MkdirAll(filepath.Join(dir, "world"), 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "world", "level.dat"), []byte("x"), 0o640); err != nil {
		t.Fatal(err)
	}
	return dir
}
