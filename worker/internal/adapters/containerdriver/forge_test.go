package containerdriver

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// forgeFakeDocker is a dockerAPI fake that tracks containers per id, so a Forge
// install+launch (two containers under one instance) can be driven distinctly. It
// is intentionally separate from fakeDocker, which models a single container.
type forgeFakeDocker struct {
	mu sync.Mutex

	createSpecs []CreateSpec
	nextID      int
	// started tracks the ids passed to Start in call order.
	started []string
	// exited maps a container id to its exit channel; Wait blocks on it, exit
	// closes it.
	exited  map[string]chan struct{}
	codes   map[string]int64
	errs    map[string]error
	removed []string
	// logBodies maps a container id to the multiplexed log stream Logs returns.
	logBodies map[string]string
	// waitGates, when non-nil for a given id, drives Wait for that container
	// result-by-result instead of the default exit-channel; each Wait call pops
	// one waitResult, so a test can script a transport error before a real exit.
	waitGates map[string]chan waitResult
	// inspectGate, when non-nil, scripts Inspect calls result-by-result.
	inspectGate chan inspectStep
	// oomKilled names the containers Inspect reports as OOM-killed (exited, with
	// the daemon's OOMKilled flag set) when no inspectGate is scripting it.
	oomKilled map[string]bool
	// onCreateHook, when non-nil, is called with the spec after a Create
	// succeeds. Tests use it to inject side effects (e.g., writing files) when
	// a specific container is created.
	onCreateHook func(spec CreateSpec)
	// onStopOrRemove, when non-nil, is called with "stop" or "remove" and the id
	// as a Stop or Remove begins, before it acts on the container.
	onStopOrRemove func(call, id string)
	// stopNoExitIDs prevents Stop from releasing Wait for the named containers,
	// so the Stop falls through to the kill escalation (mirroring fakeDocker's
	// stopNoExit for install-phase survived-kill tests).
	stopNoExitIDs map[string]bool
	// killNoExitIDs prevents Kill from releasing Wait for the named containers,
	// so the post-Kill waitExitDone times out and triggers the survived-kill
	// path.
	killNoExitIDs map[string]bool
	// removeStallIDs and startStallIDs model a stalled daemon: a Remove or Start
	// of a named container blocks until its context is cancelled and then returns
	// the context error.
	removeStallIDs map[string]bool
	startStallIDs  map[string]bool
	// removeErrIDs fails the Remove of a named container with the error, leaving
	// the container as it was.
	removeErrIDs map[string]error
	// running tracks the containers a Start ran that have neither exited nor been
	// removed, and present the containers created and not yet removed. When
	// reportsState is set, List reports the running ones and Inspect reports a
	// present one with its running state, as a daemon would: a stalled Start still
	// runs its container, as a daemon that does not answer in time may.
	// startErrIDs fails the Start of a named container with the error,
	// without running it, as a daemon that refuses the start does.
	running      map[string]bool
	present      map[string]bool
	reportsState bool
	startErrIDs  map[string]error
	// logStalls models a stalled install log follow: opening the
	// stream, or reading it once the container's log body is sent, blocks until
	// the follow's context is cancelled. logStallEnded is closed once the stalled
	// follow has let go of the stream.
	logStalls     map[string]logStall
	logStallEnded chan struct{}
	// logTrails maps a container id to output its log stream sends only after the
	// container has exited, just before the stream ends, as the daemon does with
	// the last lines it flushes.
	logTrails map[string]string
	// subnets is what NetworkSubnets returns for any network.
	subnets []netip.Prefix
}

// logStall is where a stalled log follow blocks.
type logStall int

const (
	logStallOpen logStall = iota + 1
	logStallRead
)

func newForgeFakeDocker() *forgeFakeDocker {
	return &forgeFakeDocker{
		exited:    map[string]chan struct{}{},
		codes:     map[string]int64{},
		errs:      map[string]error{},
		logBodies: map[string]string{},
		waitGates: map[string]chan waitResult{},
	}
}

func (f *forgeFakeDocker) Create(_ context.Context, spec CreateSpec) (string, error) {
	f.mu.Lock()
	f.createSpecs = append(f.createSpecs, spec)
	f.nextID++
	id := spec.Name // use the deterministic name as the id so tests can target it
	f.exited[id] = make(chan struct{})
	if f.present == nil {
		f.present = map[string]bool{}
	}
	f.present[id] = true
	hook := f.onCreateHook
	f.mu.Unlock()
	if hook != nil {
		hook(spec)
	}
	return id, nil
}

func (f *forgeFakeDocker) ImagePull(_ context.Context, _ string) error { return nil }

func (f *forgeFakeDocker) NetworkSubnets(context.Context, string) ([]netip.Prefix, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.subnets, nil
}

func (f *forgeFakeDocker) Start(ctx context.Context, id string) error {
	f.mu.Lock()
	f.started = append(f.started, id)
	stall := f.startStallIDs[id]
	if err := f.startErrIDs[id]; err != nil {
		f.mu.Unlock()
		return err
	}
	if f.running == nil {
		f.running = map[string]bool{}
	}
	f.running[id] = true
	f.mu.Unlock()
	if stall {
		<-ctx.Done()
		return ctx.Err()
	}
	return nil
}

func (f *forgeFakeDocker) Stop(_ context.Context, id string, _ time.Duration) error {
	f.mu.Lock()
	suppress := f.stopNoExitIDs[id]
	hook := f.onStopOrRemove
	f.mu.Unlock()
	if hook != nil {
		hook("stop", id)
	}
	if !suppress {
		f.exit(id, 0, nil)
	}
	return nil
}

// HandOff is a Worker shutdown giving a stop to the daemon; the
// Forge tests never shut down, so it only answers.
func (f *forgeFakeDocker) HandOff(context.Context, string, time.Duration) error {
	return nil
}

// Terminate is an instance stop's SIGTERM; it behaves as Stop.
func (f *forgeFakeDocker) Terminate(ctx context.Context, id string) error {
	return f.Stop(ctx, id, 0)
}

func (f *forgeFakeDocker) Kill(_ context.Context, id string) error {
	f.mu.Lock()
	suppress := f.killNoExitIDs[id]
	f.mu.Unlock()
	if !suppress {
		f.exit(id, 137, nil)
	}
	return nil
}

func (f *forgeFakeDocker) Wait(_ context.Context, id string) (int64, error) {
	f.mu.Lock()
	gate := f.waitGates[id]
	ch := f.exited[id]
	f.mu.Unlock()
	if gate != nil {
		r := <-gate
		return r.code, r.err
	}
	if ch != nil {
		<-ch
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.codes[id], f.errs[id]
}

func (f *forgeFakeDocker) Remove(ctx context.Context, id string) error {
	f.mu.Lock()
	f.removed = append(f.removed, id)
	stall := f.removeStallIDs[id]
	removeErr := f.removeErrIDs[id]
	hook := f.onStopOrRemove
	f.mu.Unlock()
	if hook != nil {
		hook("remove", id)
	}
	if stall {
		<-ctx.Done()
		return ctx.Err()
	}
	if removeErr != nil {
		return removeErr
	}
	f.mu.Lock()
	delete(f.running, id)
	delete(f.present, id)
	f.mu.Unlock()
	return nil
}

func (f *forgeFakeDocker) Inspect(ctx context.Context, name string) (ContainerInfo, error) {
	f.mu.Lock()
	gate := f.inspectGate
	oomKilled := f.oomKilled[name]
	present := f.reportsState && f.present[name]
	running := f.running[name]
	f.mu.Unlock()
	if gate != nil {
		// A call past the scripted steps waits out its context, as a daemon that
		// does not answer would.
		select {
		case step := <-gate:
			return step.info, step.err
		case <-ctx.Done():
			return ContainerInfo{}, ctx.Err()
		}
	}
	if oomKilled {
		return ContainerInfo{ID: name, OOMKilled: true}, nil
	}
	if present {
		return ContainerInfo{ID: name, Running: running}, nil
	}
	return ContainerInfo{}, errNotFound
}

func (f *forgeFakeDocker) List(_ context.Context, _, _ string) ([]Container, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.reportsState {
		return nil, nil
	}
	var containers []Container
	for id := range f.running {
		containers = append(containers, Container{ID: id, Name: "/" + id, State: containerStateRunning})
	}
	return containers, nil
}

// PublishedPorts reports the publications of the container created under id, as
// a daemon reports them once the container has started (assignHostPorts), and
// none once it has exited (exit).
func (f *forgeFakeDocker) PublishedPorts(_ context.Context, id string) ([]PortMapping, bool, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	select {
	case <-f.exited[id]:
		return nil, false, nil
	default:
	}
	for _, spec := range slices.Backward(f.createSpecs) {
		if spec.Name == id {
			return assignHostPorts(spec.Ports), true, nil
		}
	}
	return nil, false, errNotFound
}

func (f *forgeFakeDocker) Logs(ctx context.Context, id string) (io.ReadCloser, error) {
	f.mu.Lock()
	body := strings.NewReader(f.logBodies[id])
	stall := f.logStalls[id]
	ended := f.logStallEnded
	trail, trails := f.logTrails[id]
	exited := f.exited[id]
	f.mu.Unlock()
	switch {
	case stall == logStallOpen:
		<-ctx.Done()
		close(ended)
		return nil, ctx.Err()
	case stall == logStallRead:
		return stalledFollow{Reader: io.MultiReader(body, ctxFollowReader{ctx}), ended: ended}, nil
	case trails:
		return io.NopCloser(io.MultiReader(body, &trailingFollow{ctx: ctx, exited: exited, trail: trail})), nil
	}
	return io.NopCloser(body), nil
}

// stalledFollow is a log stream whose reads stall once its body is sent; Close
// reports that the follow let go of it.
type stalledFollow struct {
	io.Reader
	ended chan struct{}
}

func (s stalledFollow) Close() error {
	close(s.ended)
	return nil
}

// trailingFollow is the end of a log stream: it sends trail a little after the
// container exits, then ends.
type trailingFollow struct {
	ctx    context.Context
	exited <-chan struct{}
	trail  string
	sent   bool
}

func (r *trailingFollow) Read(p []byte) (int, error) {
	if r.sent {
		return 0, io.EOF
	}
	select {
	case <-r.exited:
	case <-r.ctx.Done():
		return 0, r.ctx.Err()
	}
	select {
	case <-time.After(20 * time.Millisecond):
	case <-r.ctx.Done():
		return 0, r.ctx.Err()
	}
	r.sent = true
	return copy(p, r.trail), nil
}

func (f *forgeFakeDocker) Stats(_ context.Context, _ string) (ContainerStats, error) {
	return ContainerStats{}, nil
}

// exit releases Wait for id with the given code/error.
func (f *forgeFakeDocker) exit(id string, code int64, err error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	ch := f.exited[id]
	if ch == nil {
		return
	}
	select {
	case <-ch:
	default:
		f.codes[id] = code
		f.errs[id] = err
		close(ch)
	}
	delete(f.running, id)
}

func (f *forgeFakeDocker) names() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []string
	for _, s := range f.createSpecs {
		out = append(out, s.Name)
	}
	return out
}

func (f *forgeFakeDocker) wasRemoved(id string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, r := range f.removed {
		if r == id {
			return true
		}
	}
	return false
}

func forgeDriver(docker dockerAPI) *Driver {
	return New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{
		WorkerID:             "w1",
		StopTimeout:          50 * time.Millisecond,
		GameBindIP:           "0.0.0.0",
		ReadinessTimeout:     20 * time.Millisecond,
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     100 * time.Millisecond,
	})
}

func forgeSpec(dir string) execution.InstanceSpec {
	return execution.InstanceSpec{
		ServerID:         "s1",
		WorkingDir:       dir,
		MinecraftVersion: "1.21",
		JarRelpath:       "server.jar",
		LaunchMode:       execution.LaunchModeForgeArgsfile,
		WorkingSetLock:   execution.NewWorkingSetLock(),
	}
}

const forgeArgsRel = "libraries/net/minecraftforge/forge/1.20.1-47.2.0/unix_args.txt"

// neoforgeArgsRel is where a NeoForge install leaves its args file.
const neoforgeArgsRel = "libraries/net/neoforged/neoforge/21.1.268/unix_args.txt"

// installerModes are the launch modes that install the server before launching
// it, each with the loader its crash details name and the args file its install
// leaves.
var installerModes = []struct {
	loader  string
	mode    execution.LaunchMode
	argsRel string
}{
	{"forge", execution.LaunchModeForgeArgsfile, forgeArgsRel},
	{"neoforge", execution.LaunchModeNeoForgeArgsfile, neoforgeArgsRel},
}

func writeArgsfile(t *testing.T, dir string) {
	t.Helper()
	p := filepath.Join(dir, filepath.FromSlash(forgeArgsRel))
	if err := os.MkdirAll(filepath.Dir(p), 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte("-x"), 0o600); err != nil {
		t.Fatal(err)
	}
}

// A Forge start with the install already completed launches one container (the
// launch container, deterministic name), reaching running, with no install
// container created.
func TestForgeContainerArgsfilePresentLaunches(t *testing.T) {
	dir := t.TempDir()
	writeInstalled(t, dir)
	docker := newForgeFakeDocker()
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	if got := docker.names(); len(got) != 1 || got[0] != "mcsd-s1" {
		t.Fatalf("created containers = %v, want [mcsd-s1]", got)
	}
	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// A Forge or NeoForge start with no args file creates the install container under
// the distinct mcsd-<id>-install name, runs it, then on success creates+starts the
// launch container under the deterministic name as the SAME instance, through the
// args file that loader's install left. The install
// container is removed before the launch create.
func TestForgeContainerInstallThenLaunch(t *testing.T) {
	for _, tc := range installerModes {
		t.Run(tc.loader, func(t *testing.T) {
			dir := t.TempDir()
			docker := newForgeFakeDocker()
			d := forgeDriver(docker)
			spec := forgeSpec(dir)
			spec.LaunchMode = tc.mode

			inst, err := d.Start(context.Background(), spec)
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			if inst.Status() != execution.StateStarting {
				t.Fatalf("Status during install = %v, want starting", inst.Status())
			}
			// Only the install container exists so far, under the distinct name.
			if got := docker.names(); len(got) != 1 || got[0] != "mcsd-s1-install" {
				t.Fatalf("created containers = %v, want [mcsd-s1-install]", got)
			}
			if !hasArg(docker.createSpecs[0].Cmd, "--installServer") {
				t.Fatalf("install Cmd = %v, want --installServer", docker.createSpecs[0].Cmd)
			}

			// The install produces its args files then exits cleanly.
			plant(t, filepath.Join(dir, "user_jvm_args.txt"), "")
			plant(t, filepath.Join(dir, filepath.FromSlash(tc.argsRel)), "-x")
			docker.exit("mcsd-s1-install", 0, nil)

			drainTo(t, inst.Events(), execution.StateRunning)

			got := docker.names()
			if len(got) != 2 || got[0] != "mcsd-s1-install" || got[1] != "mcsd-s1" {
				t.Fatalf("created containers = %v, want [mcsd-s1-install mcsd-s1]", got)
			}
			if !docker.wasRemoved("mcsd-s1-install") {
				t.Fatal("install container must be removed after it exits")
			}
			want := []string{"java", "-Duser.home=" + containerHomeDir,
				"@" + containerWorkDir + "/user_jvm_args.txt", "@" + containerWorkDir + "/" + tc.argsRel, "nogui"}
			if got := docker.createSpecs[1].Cmd; !slices.Equal(got, want) {
				t.Fatalf("launch Cmd = %v, want %v", got, want)
			}
			docker.exit("mcsd-s1", 0, nil)
			drainClosed(inst.Events())
		})
	}
}

// Both the Forge install container and the post-install launch container carry
// the per-server memory ceiling as the Docker host-config Memory limit, converted
// MiB→bytes.
func TestForgeContainerMemoryLimit(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	d := forgeDriver(docker)

	s := forgeSpec(dir)
	s.MemoryLimitMB = 1024
	inst, err := d.Start(context.Background(), s)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	const wantBytes = int64(1024) * 1024 * 1024
	if got := docker.createSpecs[0].MemoryLimitBytes; got != wantBytes {
		t.Fatalf("install MemoryLimitBytes = %d, want %d (1024 MiB)", got, wantBytes)
	}

	writeArgsfile(t, dir)
	docker.exit("mcsd-s1-install", 0, nil)
	drainTo(t, inst.Events(), execution.StateRunning)

	if len(docker.createSpecs) < 2 {
		t.Fatalf("createSpecs = %v, want install + launch", docker.createSpecs)
	}
	if got := docker.createSpecs[1].MemoryLimitBytes; got != wantBytes {
		t.Fatalf("launch MemoryLimitBytes = %d, want %d (1024 MiB)", got, wantBytes)
	}

	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// Both the Forge install container and the post-install launch container carry
// the per-server CPU weight, proportional to CPUMillis (1024 shares = 1 core),
// so 2000m → 2048.
func TestForgeContainerCPUShares(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	d := forgeDriver(docker)

	s := forgeSpec(dir)
	s.CPUMillis = 2000
	inst, err := d.Start(context.Background(), s)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	if got := docker.createSpecs[0].CPUShares; got != 2048 {
		t.Fatalf("install CPUShares = %d, want 2048 (2000m)", got)
	}

	writeArgsfile(t, dir)
	docker.exit("mcsd-s1-install", 0, nil)
	drainTo(t, inst.Events(), execution.StateRunning)

	if len(docker.createSpecs) < 2 {
		t.Fatalf("createSpecs = %v, want install + launch", docker.createSpecs)
	}
	if got := docker.createSpecs[1].CPUShares; got != 2048 {
		t.Fatalf("launch CPUShares = %d, want 2048 (2000m)", got)
	}

	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// A Forge install container exiting non-zero is retried up to maxInstallRetries
// times; after all attempts fail the instance reports crashed with an attempt
// count and never creates the launch container.
func TestForgeContainerInstallFailureCrashesNoLaunch(t *testing.T) {
	prev := installRetryBackoff
	installRetryBackoff = []time.Duration{time.Millisecond, time.Millisecond}
	t.Cleanup(func() { installRetryBackoff = prev })

	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	// The daemon answers a non-zero exit with the status code and no error, as
	// the real client's Wait returns it.
	docker.waitGates[installID] = make(chan waitResult, 3)
	docker.waitGates[installID] <- waitResult{code: 1}
	docker.waitGates[installID] <- waitResult{code: 1}
	docker.waitGates[installID] <- waitResult{code: 1}
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	drainTo(t, inst.Events(), execution.StateCrashed)
	// 1 initial install + 2 retry installs = 3 install containers, no launch.
	if got := docker.names(); len(got) != 3 {
		t.Fatalf("created containers = %v, want 3 install attempts", got)
	}
}

// Stop during the install phase terminates the install container and reports
// stopped; no launch container is created.
func TestForgeContainerStopDuringInstall(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if inst.Status() != execution.StateStarting {
		t.Fatalf("Status during install = %v, want starting", inst.Status())
	}

	if err := inst.Stop(context.Background(), false); err != nil {
		t.Fatalf("Stop during install: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	if got := docker.names(); len(got) != 1 {
		t.Fatalf("created containers = %v, want only the install container (no launch)", got)
	}
}

// The install container's output is captured to logs/forge-install.log in the
// working dir.
func TestForgeContainerInstallOutputWrittenToLog(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	var body strings.Builder
	body.Write(frame(dockerStreamStdout, "downloading libraries\n"))
	body.Write(frame(dockerStreamStderr, "a warning\n"))
	docker.logBodies["mcsd-s1-install"] = body.String()
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	writeArgsfile(t, dir)
	docker.exit("mcsd-s1-install", 0, nil)
	drainTo(t, inst.Events(), execution.StateRunning)

	data, err := os.ReadFile(filepath.Join(dir, filepath.FromSlash(execution.ForgeInstallLogRelpath)))
	if err != nil {
		t.Fatalf("read install log: %v", err)
	}
	text := string(data)
	if !strings.Contains(text, "downloading libraries") || !strings.Contains(text, "a warning") {
		t.Fatalf("install log = %q, want the installer output", text)
	}
	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// The JAR launch (default mode) keeps its in-container Cmd byte-for-byte:
// `java -Duser.home=/tmp -jar /data/server.jar nogui`.
func TestJarContainerCmdParity(t *testing.T) {
	docker := newForgeFakeDocker()
	d := forgeDriver(docker)
	s := execution.InstanceSpec{ServerID: "s1", WorkingDir: t.TempDir(), MinecraftVersion: "1.21", JarRelpath: "server.jar",
		WorkingSetLock: execution.NewWorkingSetLock()}

	inst, err := d.Start(context.Background(), s)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	want := []string{"java", "-Duser.home=/tmp", "-jar", "/data/server.jar", "nogui"}
	got := docker.createSpecs[0].Cmd
	if len(got) != len(want) {
		t.Fatalf("Cmd = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("Cmd = %v, want %v", got, want)
		}
	}
	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// A Stop that wins the stopping latch after the install container has exited but
// before the launch container is started must abort the launch: no launch
// container is started, Stop reports cleanly, and the instance ends stopped with
// no server left running. The beforeLaunch hook fires in the exact
// install-exit→launch window the critical section must close, driving a Stop to
// win the latch there. The launch container has been created at that point, so the
// abort must remove it before it can start.
func TestForgeContainerStopWinsLatchBeforeLaunch(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	contInst := inst.(*instance)

	stopErr := make(chan error, 1)
	contInst.beforeLaunch = func() {
		// The install container has exited and the launch container is created (but
		// not started); a Stop arriving now must win the latch and abort the launch.
		go func() { stopErr <- inst.Stop(context.Background(), false) }()
		for inst.Status() != execution.StateStopping {
			time.Sleep(time.Millisecond)
		}
	}

	// The install produces the args file, then exits cleanly, driving the supervisor
	// into the handoff window.
	writeArgsfile(t, dir)
	docker.exit("mcsd-s1-install", 0, nil)

	drainTo(t, inst.Events(), execution.StateStopped)

	if err := <-stopErr; err != nil {
		t.Fatalf("Stop returned %v, want clean nil (no orphan, no survived-kill)", err)
	}
	if inst.Status() != execution.StateStopped {
		t.Fatalf("final status = %v, want stopped (no server left running)", inst.Status())
	}
	if !docker.wasRemoved("mcsd-s1") {
		t.Fatal("the created-but-unstarted launch container must be removed on abort")
	}
}

// stallStartDocker holds the Docker Start of one container until release closes,
// as a daemon that stops answering mid-call does: the engine client has no
// deadline of its own.
type stallStartDocker struct {
	*forgeFakeDocker
	id      string
	entered chan struct{}
	release chan struct{}
}

func (d *stallStartDocker) Start(ctx context.Context, id string) error {
	if id == d.id {
		close(d.entered)
		<-d.release
	}
	return d.forgeFakeDocker.Start(ctx, id)
}

// Status never waits on the instance lock. The install-to-launch
// handoff holds that lock across the launch container's Docker Start, and the
// instance manager reads Status while holding its own locks, so a stalled daemon
// would otherwise stall the whole manager and its status stream.
func TestForgeStatusDoesNotWaitOnAStalledLaunchStart(t *testing.T) {
	dir := t.TempDir()
	docker := &stallStartDocker{
		forgeFakeDocker: newForgeFakeDocker(), id: "mcsd-s1",
		entered: make(chan struct{}), release: make(chan struct{}),
	}
	inst, err := forgeDriver(docker).Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	writeArgsfile(t, dir)
	docker.exit("mcsd-s1-install", 0, nil)
	select {
	case <-docker.entered:
	case <-time.After(30 * time.Second):
		t.Fatal("the launch container was never started")
	}

	got := make(chan execution.ServerState, 1)
	go func() { got <- inst.Status() }()
	select {
	case s := <-got:
		if s != execution.StateStarting {
			t.Errorf("Status = %v, want starting", s)
		}
	case <-time.After(2 * time.Second):
		t.Error("Status waited on the instance lock held across the launch's Docker Start")
	}
	close(docker.release)
	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// A Wait TRANSPORT error on the install container where the container is gone
// and no argsfile was produced still crashes — the re-plan check (not the stale
// transport error) is the authority: no install artifacts means the install
// failed.
func TestInstallWaitTransportErrorContainerGoneEmitsCrashed(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	docker.waitGates[installID] = make(chan waitResult)
	// Inspect: first call → errNotFound (container gone after blip).
	docker.inspectGate = make(chan inspectStep, 1)
	docker.inspectGate <- inspectStep{err: errNotFound}
	// Shrink the probe bound to keep the deadline path fast.
	prevDeadline, prevInterval := waitTransportProbeDeadline, waitTransportProbeInterval
	waitTransportProbeDeadline, waitTransportProbeInterval = 30*time.Millisecond, time.Millisecond
	t.Cleanup(func() {
		waitTransportProbeDeadline, waitTransportProbeInterval = prevDeadline, prevInterval
	})
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	// Deliver a transport error on the install Wait. The re-inspect returns
	// errNotFound → container is gone → waitErr cleared → re-plan finds no
	// argsfile → crashes with "no args file", not the stale transport error.
	docker.waitGates[installID] <- waitResult{err: errors.New("containerdriver: POST /wait: EOF")}

	drainTo(t, inst.Events(), execution.StateCrashed)
	if inst.Status() != execution.StateCrashed {
		t.Fatalf("Status = %v, want crashed after install container gone with no argsfile", inst.Status())
	}
}

// A Wait TRANSPORT error on the install container where the container is gone
// BUT the install actually succeeded (argsfile written) must fall through to the
// re-plan check and proceed to launch, not crash with the stale transport error.
func TestInstallWaitTransportErrorContainerGoneButArgsfileExistsLaunches(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	docker.waitGates[installID] = make(chan waitResult)
	// Inspect: first call → errNotFound (container gone after blip).
	docker.inspectGate = make(chan inspectStep, 1)
	docker.inspectGate <- inspectStep{err: errNotFound}
	prevDeadline, prevInterval := waitTransportProbeDeadline, waitTransportProbeInterval
	waitTransportProbeDeadline, waitTransportProbeInterval = 30*time.Millisecond, time.Millisecond
	t.Cleanup(func() {
		waitTransportProbeDeadline, waitTransportProbeInterval = prevDeadline, prevInterval
	})
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	// The install container ran and produced the argsfile before exiting.
	writeArgsfile(t, dir)

	// Deliver a transport error on the install Wait. The re-inspect returns
	// errNotFound → container is gone, but the argsfile exists → re-plan finds
	// a launchable configuration → proceeds to launch, not crash.
	docker.waitGates[installID] <- waitResult{err: errors.New("containerdriver: POST /wait: EOF")}

	drainTo(t, inst.Events(), execution.StateRunning)
	if inst.Status() != execution.StateRunning {
		t.Fatalf("Status = %v, want running after install transport error with argsfile present", inst.Status())
	}
	// Nothing says the install completed, so it is not recorded as complete and
	// the next start installs again.
	if _, err := os.Lstat(filepath.Join(dir, execution.ForgeInstalledMarker)); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("install record: %v, want none for an install whose exit status was lost", err)
	}
	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// A Wait TRANSPORT error on the install container while the container is STILL
// RUNNING means the daemon blipped but the install is ongoing: superviseInstall
// must re-attach a waiter and continue, not crash prematurely.
func TestInstallWaitTransportErrorContainerRunningContinuesSupervising(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	docker.waitGates[installID] = make(chan waitResult)
	// Inspect: first call → Running (install still going).
	docker.inspectGate = make(chan inspectStep, 1)
	docker.inspectGate <- inspectStep{info: ContainerInfo{ID: installID, Running: true}}
	prevDeadline, prevInterval := waitTransportProbeDeadline, waitTransportProbeInterval
	waitTransportProbeDeadline, waitTransportProbeInterval = 100*time.Millisecond, time.Millisecond
	t.Cleanup(func() {
		waitTransportProbeDeadline, waitTransportProbeInterval = prevDeadline, prevInterval
	})
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	// Transport error: re-inspect finds Running → re-attach. Second push lands only
	// after the re-attached Wait reads it, proving supervision continued.
	docker.waitGates[installID] <- waitResult{err: errors.New("containerdriver: POST /wait: connection reset")}

	// Now the install exits successfully and produces the args file.
	writeArgsfile(t, dir)
	docker.waitGates[installID] <- waitResult{code: 0}

	drainTo(t, inst.Events(), execution.StateRunning)
	if inst.Status() != execution.StateRunning {
		t.Fatalf("Status = %v, want running after install re-attach and clean exit", inst.Status())
	}
	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// A Forge install that produces a legacy forge-*.jar (no unix_args.txt) proceeds
// to launch via JAR mode instead of crashing.
func TestForgeContainerLegacyJarFallback(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	// The install produces a legacy forge jar (no args file).
	legacyJar := "forge-1.12.2-14.23.5.2860.jar"
	if err := os.WriteFile(filepath.Join(dir, legacyJar), []byte("jar"), 0o600); err != nil {
		t.Fatal(err)
	}
	docker.exit("mcsd-s1-install", 0, nil)

	drainTo(t, inst.Events(), execution.StateRunning)

	got := docker.names()
	if len(got) != 2 || got[0] != "mcsd-s1-install" || got[1] != "mcsd-s1" {
		t.Fatalf("created containers = %v, want [mcsd-s1-install mcsd-s1]", got)
	}
	if !docker.wasRemoved("mcsd-s1-install") {
		t.Fatal("install container must be removed after it exits")
	}
	// The launch container should use JAR mode with the legacy forge jar.
	if !hasArg(docker.createSpecs[1].Cmd, "-jar") {
		t.Fatalf("launch Cmd = %v, want -jar mode", docker.createSpecs[1].Cmd)
	}
	if !hasArg(docker.createSpecs[1].Cmd, containerWorkDir+"/"+legacyJar) {
		t.Fatalf("launch Cmd = %v, want legacy forge jar path", docker.createSpecs[1].Cmd)
	}
	if !hasArg(docker.createSpecs[1].Cmd, "nogui") {
		t.Fatalf("launch Cmd = %v, want nogui", docker.createSpecs[1].Cmd)
	}

	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// A Forge install that produces no args file and no legacy forge jar still
// crashes, and no launch container is created.
func TestForgeContainerNoArgsNoLegacyJarCrashes(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	// Install exits cleanly but produces nothing.
	docker.exit("mcsd-s1-install", 0, nil)

	drainTo(t, inst.Events(), execution.StateCrashed)
	if inst.Status() != execution.StateCrashed {
		t.Fatalf("Status = %v, want crashed", inst.Status())
	}
	if got := docker.names(); len(got) != 1 {
		t.Fatalf("created containers = %v, want only the install container", got)
	}
}

// First install attempt fails, second succeeds: the instance proceeds to launch
// without crashing.
func TestForgeInstallRetrySucceeds(t *testing.T) {
	prev := installRetryBackoff
	installRetryBackoff = []time.Duration{time.Millisecond, time.Millisecond}
	t.Cleanup(func() { installRetryBackoff = prev })

	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	docker.waitGates[installID] = make(chan waitResult, 2)
	docker.waitGates[installID] <- waitResult{code: 1}
	docker.waitGates[installID] <- waitResult{code: 0}
	// Write the argsfile when the retry creates the second install container.
	// This runs after cleanForgeInstallArtifacts and before Wait, so the
	// re-plan finds the argsfile exactly as in production (the install container
	// "produced" it).
	var createCount atomic.Int32
	docker.onCreateHook = func(spec CreateSpec) {
		n := createCount.Add(1)
		if n == 2 && spec.Name == installID {
			writeArgsfile(t, dir)
		}
	}
	d := forgeDriver(docker)

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	drainTo(t, inst.Events(), execution.StateRunning)

	// 2 install containers + 1 launch container.
	got := docker.names()
	if len(got) != 3 || got[2] != "mcsd-s1" {
		t.Fatalf("created containers = %v, want 2 installs + 1 launch", got)
	}
	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// The Forge install container, first attempt and retry, joins the configured
// servers network, as the launch container does, rather than the default bridge.
// Each of the three carries Geyser's tunnel settings, and leaves the transport as
// the server's Geyser config sets it.
func TestForgeInstallContainersJoinTheServersNetwork(t *testing.T) {
	prev := installRetryBackoff
	installRetryBackoff = []time.Duration{time.Millisecond, time.Millisecond}
	t.Cleanup(func() { installRetryBackoff = prev })

	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.subnets = []netip.Prefix{netip.MustParsePrefix("198.51.100.0/24")}
	installID := "mcsd-s1-install"
	docker.waitGates[installID] = make(chan waitResult, 2)
	docker.waitGates[installID] <- waitResult{code: 1}
	docker.waitGates[installID] <- waitResult{code: 0}
	var createCount atomic.Int32
	docker.onCreateHook = func(spec CreateSpec) {
		if createCount.Add(1) == 2 && spec.Name == installID {
			writeArgsfile(t, dir)
		}
	}
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{
		WorkerID:             "w1",
		StopTimeout:          50 * time.Millisecond,
		ReadinessTimeout:     20 * time.Millisecond,
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     100 * time.Millisecond,
		Network:              "mcsd-servers",
	})
	d.interfaceAddrs = func() ([]net.Addr, error) {
		return []net.Addr{&net.IPNet{IP: net.ParseIP("198.51.100.3"), Mask: net.CIDRMask(24, 32)}}, nil
	}
	wantEnv := []string{
		"GEYSER_BEDROCK_WEBRTC_PORT=0",
		"GEYSER_BEDROCK_SIGNALING_STUN_DISCOVERY=false",
		"GEYSER_ADVANCED_BEDROCK_SIGNALING_TRUSTED_PROXIES=198.51.100.3",
		"GEYSER_ADVANCED_BEDROCK_PREFER_SIGNALING_PROXY_ADDRESS=true",
	}

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateRunning)

	docker.mu.Lock()
	specs := slices.Clone(docker.createSpecs)
	docker.mu.Unlock()
	if got := docker.names(); !slices.Equal(got, []string{installID, installID, "mcsd-s1"}) {
		t.Fatalf("created containers = %v, want install, install retry, launch", got)
	}
	for _, s := range specs {
		if s.Network != "mcsd-servers" {
			t.Errorf("%s: Network = %q, want mcsd-servers", s.Name, s.Network)
		}
		if !slices.Equal(s.Env, wantEnv) {
			t.Errorf("%s: Env = %q, want %q", s.Name, s.Env, wantEnv)
		}
		if slices.ContainsFunc(s.Env, func(e string) bool { return strings.HasPrefix(e, "GEYSER_BEDROCK_TRANSPORT=") }) {
			t.Errorf("%s: Env sets GEYSER_BEDROCK_TRANSPORT, want the server's own transport left alone", s.Name)
		}
	}

	docker.exit("mcsd-s1", 0, nil)
	drainClosed(inst.Events())
}

// All install attempts fail: the instance crashes with an attempt-count message
// that names the loader the install was for.
func TestForgeInstallRetryExhausted(t *testing.T) {
	prev := installRetryBackoff
	installRetryBackoff = []time.Duration{time.Millisecond, time.Millisecond}
	t.Cleanup(func() { installRetryBackoff = prev })

	for _, tc := range installerModes {
		t.Run(tc.loader, func(t *testing.T) {
			dir := t.TempDir()
			docker := newForgeFakeDocker()
			installID := "mcsd-s1-install"
			docker.waitGates[installID] = make(chan waitResult, 3)
			docker.waitGates[installID] <- waitResult{code: 1}
			docker.waitGates[installID] <- waitResult{code: 1}
			docker.waitGates[installID] <- waitResult{code: 1}
			d := forgeDriver(docker)
			spec := forgeSpec(dir)
			spec.LaunchMode = tc.mode

			inst, err := d.Start(context.Background(), spec)
			if err != nil {
				t.Fatalf("Start: %v", err)
			}

			ev := drainToEvent(t, inst.Events(), execution.StateCrashed)
			if want := tc.loader + " install failed after 3 attempts: installer exited with code 1"; ev.Detail != want {
				t.Fatalf("crash detail = %q, want %q", ev.Detail, want)
			}
			// 3 install containers, no launch.
			if got := docker.names(); len(got) != 3 {
				t.Fatalf("created containers = %v, want 3 install attempts", got)
			}
		})
	}
}

// Stop during the retry backoff aborts the retry and reports stopped.
func TestForgeInstallRetryStopDuringBackoff(t *testing.T) {
	// Use a long backoff so Stop arrives during the sleep.
	prev := installRetryBackoff
	installRetryBackoff = []time.Duration{2 * time.Second, 2 * time.Second}
	t.Cleanup(func() { installRetryBackoff = prev })

	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	docker.waitGates[installID] = make(chan waitResult, 1)
	docker.waitGates[installID] <- waitResult{code: 1}
	// A generous StopTimeout so Stop's waitExitDone does not time out before the
	// supervisor's backoff poll notices the stopping latch (50ms tick).
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{
		WorkerID:             "w1",
		StopTimeout:          500 * time.Millisecond,
		GameBindIP:           "0.0.0.0",
		ReadinessTimeout:     20 * time.Millisecond,
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     100 * time.Millisecond,
	})

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	// Wait for the first attempt to fail and enter backoff, then Stop.
	// The first install is removed before backoff, so wait until that happens.
	deadline := time.After(30 * time.Second)
	for !docker.wasRemoved(installID) {
		select {
		case <-deadline:
			t.Fatal("timed out waiting for first install to be removed")
		default:
			time.Sleep(time.Millisecond)
		}
	}

	if err := inst.Stop(context.Background(), false); err != nil {
		t.Fatalf("Stop: %v", err)
	}
	drainTo(t, inst.Events(), execution.StateStopped)
	// Only 1 install container created (the retry never ran because Stop arrived).
	if got := docker.names(); len(got) != 1 {
		t.Fatalf("created containers = %v, want only 1 install (retry aborted)", got)
	}
}

// installBackoffOrStopping must detect a stop via the sticky stopRequested flag,
// not the transient stopping flag: a Stop whose kill fails or is survived clears
// stopping but leaves stopRequested set. Without the sticky read, the backoff
// poll misses the abort and the retry proceeds.
func TestInstallBackoffOrStoppingReadsStopRequested(t *testing.T) {
	inst := &instance{}
	// Simulate a Stop whose kill was survived: stopping is cleared but
	// stopRequested remains set.
	inst.stopRequested = true
	inst.stopping = false

	got := inst.installBackoffOrStopping(100 * time.Millisecond)
	if !got {
		t.Fatal("installBackoffOrStopping returned false with stopRequested=true, stopping=false; want true (issue #1442)")
	}
}

// An install container that survives docker kill and then dies after the
// survived-kill latch reset must still be recorded stopped (not a spurious
// crash): the sticky stopRequested flag tells superviseInstall the exit was
// operator-requested, even though the transient stopping latch was cleared by
// the survived-kill failure path, as in the launch phase.
func TestInstallSurvivedKillThenLateExitRecordsStopped(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	// Use waitGates so superviseInstall's Wait blocks until we push a result.
	docker.waitGates[installID] = make(chan waitResult)
	// Stop must not release the install Wait (falls through to kill), and Kill
	// must not release it either (the container "survives" the kill for the full
	// waitExitDone timeout).
	docker.stopNoExitIDs = map[string]bool{installID: true}
	docker.killNoExitIDs = map[string]bool{installID: true}
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{
		WorkerID:             "w1",
		StopTimeout:          50 * time.Millisecond,
		GameBindIP:           "0.0.0.0",
		ReadinessTimeout:     20 * time.Millisecond,
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     100 * time.Millisecond,
	})

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	// Stop escalates to kill, the kill "survives" the whole waitExitDone timeout,
	// so Stop returns an error and resets the stopping latch.
	if err := inst.Stop(context.Background(), false); err == nil {
		t.Fatal("expected Stop to fail when the install container survives docker kill")
	}

	// The install container finally exits. superviseInstall must read the sticky
	// stopRequested (not the cleared stopping) and report stopped.
	docker.waitGates[installID] <- waitResult{code: 137}

	drainTo(t, inst.Events(), execution.StateStopped)
	if got := inst.Status(); got != execution.StateStopped {
		t.Fatalf("Status = %v after the late install exit, want stopped (not a spurious crash)", got)
	}
}

// The exitObserved guard in the install phase prevents the survived-kill restore
// from stomping a terminal state that superviseInstall already set. The install
// container exits in the window between waitExitDone timing out and the
// survived-kill restore re-acquiring the lock; superviseInstall sets exitObserved
// under the lock, and the restore skips the reset, as in the launch phase.
func TestInstallSurvivedKillRestoreDoesNotStompTerminalState(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	// Use waitGates so superviseInstall's Wait blocks until we push a result.
	docker.waitGates[installID] = make(chan waitResult)
	// Stop falls through to kill; kill does not release the container.
	docker.stopNoExitIDs = map[string]bool{installID: true}
	docker.killNoExitIDs = map[string]bool{installID: true}
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{
		WorkerID:             "w1",
		StopTimeout:          50 * time.Millisecond,
		GameBindIP:           "0.0.0.0",
		ReadinessTimeout:     20 * time.Millisecond,
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     100 * time.Millisecond,
	})

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	contInst := inst.(*instance)

	contInst.beforeSurvivedReset = func() {
		// The install container exits in the window; wait for superviseInstall to
		// record the terminal state before the restore re-acquires the lock.
		docker.waitGates[installID] <- waitResult{code: 137}
		drainTo(t, inst.Events(), execution.StateStopped)
	}

	// The container exits during the window, so Stop succeeds rather than
	// reporting a survived-kill failure.
	if err := inst.Stop(context.Background(), false); err != nil {
		t.Fatalf("Stop = %v, want nil once the container exits in the wait window", err)
	}
	if got := inst.Status(); got != execution.StateStopped {
		t.Fatalf("Status = %v after the exit-in-window Stop, want stopped (not stomped back)", got)
	}
}

// A Stop that arrives after the first install attempt fails but before the retry
// container is started must win: the retry container is never started, Stop
// returns nil, and the instance reaches stopped. Without the guarded publish,
// Stop captures a stale containerID pointing at the removed old
// container, gets 404s, checks the stale exitObserved=true, and returns a false
// nil while the retried installer keeps running.
func TestForgeInstallRetryStopWinsLatchBeforeRetryStart(t *testing.T) {
	prev := installRetryBackoff
	installRetryBackoff = []time.Duration{time.Millisecond, time.Millisecond}
	t.Cleanup(func() { installRetryBackoff = prev })

	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	// Unbuffered: Wait blocks until we push a result, giving us time to set the
	// hook before the retry path runs.
	docker.waitGates[installID] = make(chan waitResult)

	hookCh := make(chan struct{})
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{
		WorkerID:             "w1",
		StopTimeout:          500 * time.Millisecond,
		GameBindIP:           "0.0.0.0",
		ReadinessTimeout:     20 * time.Millisecond,
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     100 * time.Millisecond,
	})

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	contInst := inst.(*instance)

	// Install the hook while the supervisor is blocked in Wait (attempt 0):
	// no data race because the supervisor cannot read the field until we push
	// the exit result below.
	contInst.beforeRetryStart = func() {
		// Signal the main goroutine to issue Stop.
		close(hookCh)
		// Wait for Stop to set the latch (give it plenty of time).
		deadline := time.After(30 * time.Second)
		for {
			contInst.mu.Lock()
			sr := contInst.stopRequested
			contInst.mu.Unlock()
			if sr {
				return
			}
			select {
			case <-deadline:
				return
			default:
				time.Sleep(time.Millisecond)
			}
		}
	}

	// Trigger attempt 0 failure → retry path.
	docker.waitGates[installID] <- waitResult{code: 1}

	// Wait for the hook to fire (meaning attempt 0 failed, retry container created).
	select {
	case <-hookCh:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for beforeRetryStart hook")
	}

	// Issue Stop: it must return nil (success) because the guarded publish
	// detects stopRequested and aborts the retry.
	if err := inst.Stop(context.Background(), false); err != nil {
		t.Fatalf("Stop: %v", err)
	}

	drainTo(t, inst.Events(), execution.StateStopped)

	// The retry container must never have been started (only the initial
	// attempt's container was started).
	docker.mu.Lock()
	startCount := 0
	for _, s := range docker.started {
		if s == installID {
			startCount++
		}
	}
	docker.mu.Unlock()
	if startCount > 1 {
		t.Fatalf("retry container %q was started %d times; want at most 1 (initial attempt only)", installID, startCount)
	}

	// The retry container must have been removed (cleanup of the unstarted container).
	if !docker.wasRemoved(installID) {
		t.Fatal("retry container was not removed after Stop aborted it")
	}
}

// When install attempt N exits (non-zero, triggering a retry) and attempt N+1
// starts a new container, exitObserved must be reset so a Stop during attempt
// N+1 whose kill is survived still triggers the survived-kill restore. Without
// the reset, exitObserved stays true from the old container and Stop returns a
// false nil — the new container is still alive.
func TestInstallRetryResetsExitObservedForNewContainer(t *testing.T) {
	prev := installRetryBackoff
	installRetryBackoff = []time.Duration{time.Millisecond, time.Millisecond}
	t.Cleanup(func() { installRetryBackoff = prev })

	dir := t.TempDir()
	docker := newForgeFakeDocker()
	installID := "mcsd-s1-install"
	// Attempt 0: non-zero exit → retry. Attempt 1: blocks on waitGate so Stop
	// can race it.
	docker.waitGates[installID] = make(chan waitResult, 1)
	docker.waitGates[installID] <- waitResult{code: 1}
	// Stop and Kill on the retry container must NOT release Wait (survived kill).
	docker.stopNoExitIDs = map[string]bool{installID: true}
	docker.killNoExitIDs = map[string]bool{installID: true}
	d := New(docker, images(), func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
		return nil, errors.New("no rcon")
	}, Options{
		WorkerID:             "w1",
		StopTimeout:          50 * time.Millisecond,
		GameBindIP:           "0.0.0.0",
		ReadinessTimeout:     20 * time.Millisecond,
		ConflictPollInterval: time.Millisecond,
		ConflictDeadline:     100 * time.Millisecond,
	})

	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	// Wait until the retry container is started, not just created: with the
	// guarded publish, a Stop that wins the lock before the Start aborts the retry
	// instead of racing the Wait. The install container name is reused, so count
	// Start calls.
	deadline := time.After(30 * time.Second)
	for {
		docker.mu.Lock()
		startCount := 0
		for _, s := range docker.started {
			if s == installID {
				startCount++
			}
		}
		docker.mu.Unlock()
		if startCount >= 2 {
			break
		}
		select {
		case <-deadline:
			t.Fatal("timed out waiting for retry install container to be started")
		default:
			time.Sleep(time.Millisecond)
		}
	}

	// Stop during attempt 1: the kill survives, so Stop must fail (not return
	// a false nil from a stale exitObserved left by attempt 0).
	if err := inst.Stop(context.Background(), false); err == nil {
		t.Fatal("expected Stop to fail when the retry container survives docker kill; got nil (stale exitObserved?)")
	}
}

// The launch after an install is a new container too: a Stop whose kill the
// launch container survives must fail, not return nil because the installer's
// exit was observed.
func TestForgeLaunchAfterInstallFailsAStopTheContainerSurvives(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	launchID := "mcsd-s1"
	docker.stopNoExitIDs = map[string]bool{launchID: true}
	docker.killNoExitIDs = map[string]bool{launchID: true}
	inst, err := forgeDriver(docker).Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	writeArgsfile(t, dir)
	docker.exit(forgeInstallID, 0, nil)
	drainTo(t, inst.Events(), execution.StateRunning)

	if err := inst.Stop(context.Background(), false); err == nil {
		t.Fatal("Stop = nil while the launch container survived docker kill, want an error")
	}
	if got := inst.Status(); got != execution.StateRunning {
		t.Fatalf("Status = %v after the failed Stop, want running", got)
	}

	docker.exit(launchID, 0, nil)
	drainClosed(inst.Events())
}

// stalledCallForgeDriver is forgeDriver with the install supervisor's Docker-call
// bounds shrunk, logging to logged, for the stalled-daemon tests.
// The stop's wait for the exit is lengthened far past the removal bound, so a Stop
// waiting out a stalled removal never reads it as a container that survived.
func stalledCallForgeDriver(docker dockerAPI, logged *syncBuffer) *Driver {
	d := forgeDriver(docker)
	d.logger = slog.New(slog.NewTextHandler(logged, nil))
	d.exitRemoveTimeout = 10 * time.Millisecond
	d.stopTimeout = 30 * time.Second
	return d
}

// awaitStreamClosed reads ch until it closes and returns the last event, failing
// if it stays open: a stalled Docker call must not hold the instance open.
func awaitStreamClosed(t *testing.T, ch <-chan execution.StatusEvent) execution.StatusEvent {
	t.Helper()
	deadline := time.After(30 * time.Second)
	var last execution.StatusEvent
	for {
		select {
		case ev, ok := <-ch:
			if !ok {
				return last
			}
			last = ev
		case <-deadline:
			t.Fatalf("event stream still open while a Docker call stalls (last event %v)", last.State)
		}
	}
}

// A failed install whose container removal stalls still finishes: the removal is
// bounded, the crash is the instance's Terminal, the event stream closes, and the
// failed removal is logged.
func TestForgeInstallCrashFinishesWhenTheInstallRemovalStalls(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.oomKilled = map[string]bool{forgeInstallID: true}
	docker.removeStallIDs = map[string]bool{forgeInstallID: true}
	logged := &syncBuffer{}
	inst, err := stalledCallForgeDriver(docker, logged).Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	docker.exit(forgeInstallID, 137, nil)

	last := awaitStreamClosed(t, inst.Events())
	if last.State != execution.StateCrashed || last.CrashReason != execution.CrashReasonForgeInstallOutOfMemory {
		t.Fatalf("last event = %+v, want the out-of-memory install crash", last)
	}
	if got, ok := inst.Terminal(); !ok || got != last {
		t.Fatalf("Terminal = %+v, %v, want %+v", got, ok, last)
	}
	if got := logged.String(); !strings.Contains(got, "level=WARN") || !strings.Contains(got, forgeInstallID) ||
		!strings.Contains(got, context.DeadlineExceeded.Error()) {
		t.Fatalf("stalled removal not logged at WARN; got %q", got)
	}
}

// A Stop during the install is released even when the stopped install
// container's removal stalls: the removal is bounded and the instance reports
// stopped.
func TestForgeStopDuringInstallReturnsWhenTheInstallRemovalStalls(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.removeStallIDs = map[string]bool{forgeInstallID: true}
	inst, err := stalledCallForgeDriver(docker, &syncBuffer{}).Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	stopped := make(chan error, 1)
	go func() { stopped <- inst.Stop(context.Background(), false) }()
	last := awaitStreamClosed(t, inst.Events())
	select {
	case err := <-stopped:
		if err != nil {
			t.Fatalf("Stop: %v", err)
		}
	case <-time.After(30 * time.Second):
		t.Fatal("Stop still waiting while the install container's removal stalls")
	}
	if last.State != execution.StateStopped {
		t.Fatalf("last event = %+v, want stopped", last)
	}
}

// A successful install whose container removal stalls still hands over to the
// launch: the removal is bounded and the server reaches running.
func TestForgeLaunchReachesRunningWhenTheInstallRemovalStalls(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.removeStallIDs = map[string]bool{forgeInstallID: true}
	inst, err := stalledCallForgeDriver(docker, &syncBuffer{}).Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	writeArgsfile(t, dir)
	docker.exit(forgeInstallID, 0, nil)

	drainTo(t, inst.Events(), execution.StateRunning)
	docker.exit("mcsd-s1", 0, nil)
	awaitStreamClosed(t, inst.Events())
}

// A post-install launch whose docker start stalls fails within its bound instead
// of holding the instance lock forever: the instance crashes, both containers are
// removed, and the event stream closes.
func TestForgeLaunchStartStallCrashesTheInstance(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.startStallIDs = map[string]bool{"mcsd-s1": true}
	d := stalledCallForgeDriver(docker, &syncBuffer{})
	d.installStartTimeout = 10 * time.Millisecond
	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	writeArgsfile(t, dir)
	docker.exit(forgeInstallID, 0, nil)

	last := awaitStreamClosed(t, inst.Events())
	if last.State != execution.StateCrashed || !strings.Contains(last.Detail, context.DeadlineExceeded.Error()) {
		t.Fatalf("last event = %+v, want a crash naming the stalled start", last)
	}
	if !docker.wasRemoved("mcsd-s1") || !docker.wasRemoved(forgeInstallID) {
		t.Fatalf("removed = %v, want the unstarted launch and the install container", docker.removed)
	}
}

// A docker start of the first Forge installer that stalls cannot hold a start
// indefinitely: Start runs it under a bound of its own, and one the bound cuts
// short fails as the timeout it is.
func TestForgeStalledInstallerStartReturnsWithinItsBound(t *testing.T) {
	docker := newForgeFakeDocker()
	docker.startStallIDs = map[string]bool{forgeInstallID: true}
	d := stalledCallForgeDriver(docker, &syncBuffer{})
	d.initialInstallStartTimeout = 20 * time.Millisecond

	err := startWithin(context.Background(), t, d, forgeSpec(t.TempDir()))
	if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), "install container start timed out") ||
		!errors.Is(err, execution.ErrBackendUnavailable) {
		t.Fatalf("err = %v, want the installer start's timeout, classified as the backend's unavailability", err)
	}
}

// The first installer's start times out after the daemon did start it, and the
// force-remove of it fails too, so a running installer is left that no instance
// tracks. The server's next start removes it and goes ahead, instead of being
// refused until the next boot's sweep. The failure stands in for a
// stalled removal, which the cleanup's fixed 10 s bound would make the test wait
// out.
func TestForgeNextStartRemovesTheFirstInstallerAnAmbiguousStartLeftRunning(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.reportsState = true
	docker.startStallIDs = map[string]bool{forgeInstallID: true}
	docker.removeErrIDs = map[string]error{forgeInstallID: errors.New("daemon busy")}
	d := stalledCallForgeDriver(docker, &syncBuffer{})
	d.initialInstallStartTimeout = 20 * time.Millisecond

	err := startWithin(context.Background(), t, d, forgeSpec(dir))
	if !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), "install container start timed out") {
		t.Fatalf("first start err = %v, want the installer start's timeout", err)
	}
	if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{forgeInstallID}) {
		t.Fatalf("recorded = %v, want the installer the start left running", got)
	}

	docker.mu.Lock()
	docker.startStallIDs, docker.removeErrIDs = nil, nil
	docker.mu.Unlock()
	next, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("next Start: %v, want the leftover installer removed and the server started", err)
	}
	if got := unremovedOf(d, "s1"); len(got) != 0 {
		t.Fatalf("recorded = %v, want the record cleared", got)
	}
	writeArgsfile(t, dir)
	docker.exit(forgeInstallID, 0, nil)
	drainTo(t, next.Events(), execution.StateRunning)
	docker.exit("mcsd-s1", 0, nil)
	awaitStreamClosed(t, next.Events())
}

// The post-install launch's start times out after the daemon did start the
// container, and the force-remove of it stalls too, so a running launch container
// is left that the crashed instance no longer tracks. The server's next start
// removes it and starts, instead of being refused until the next boot's sweep.
// A removal the daemon reports already in progress keeps the id
// too, since the daemon may fail that removal and leave the container running.
func TestForgeNextStartRemovesTheLaunchAnAmbiguousStartLeftRunning(t *testing.T) {
	for _, tc := range []struct {
		name       string
		stalls     bool
		removeErrs map[string]error
	}{
		{name: "removal stalls", stalls: true},
		{name: "removal in progress", removeErrs: map[string]error{"mcsd-s1": errRemovalInProgress}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			docker := newForgeFakeDocker()
			docker.reportsState = true
			docker.startStallIDs = map[string]bool{"mcsd-s1": true}
			docker.removeStallIDs = map[string]bool{"mcsd-s1": tc.stalls}
			docker.removeErrIDs = tc.removeErrs
			d := stalledCallForgeDriver(docker, &syncBuffer{})
			d.installStartTimeout = 10 * time.Millisecond
			inst, err := d.Start(context.Background(), forgeSpec(dir))
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			writeArgsfile(t, dir)
			docker.exit(forgeInstallID, 0, nil)
			if last := awaitStreamClosed(t, inst.Events()); last.State != execution.StateCrashed {
				t.Fatalf("last event = %+v, want the launch start's crash", last)
			}
			if got := unremovedOf(d, "s1"); !slices.Equal(got, []string{"mcsd-s1"}) {
				t.Fatalf("recorded = %v, want the launch the start left running", got)
			}

			docker.mu.Lock()
			docker.startStallIDs, docker.removeStallIDs, docker.removeErrIDs = nil, nil, nil
			docker.mu.Unlock()
			next, err := d.Start(context.Background(), forgeSpec(dir))
			if err != nil {
				t.Fatalf("next Start: %v, want the leftover launch removed and the server started", err)
			}
			drainTo(t, next.Events(), execution.StateRunning)
			docker.exit("mcsd-s1", 0, nil)
			awaitStreamClosed(t, next.Events())
		})
	}
}

// The retry installer's start times out after the daemon did start it, and the
// force-remove of it stalls too, so a running installer is left that the crashed
// instance no longer tracks. The server's next start removes it and starts,
// instead of being refused until the next boot's sweep.
func TestForgeNextStartRemovesTheRetryInstallerAnAmbiguousStartLeftRunning(t *testing.T) {
	prev := installRetryBackoff
	installRetryBackoff = []time.Duration{time.Millisecond, time.Millisecond}
	t.Cleanup(func() { installRetryBackoff = prev })

	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.reportsState = true
	docker.waitGates[forgeInstallID] = make(chan waitResult, 1)
	docker.waitGates[forgeInstallID] <- waitResult{code: 1}
	// The retry, the second installer, is the one whose start and removal stall.
	var installs atomic.Int32
	docker.onCreateHook = func(spec CreateSpec) {
		if spec.Name == forgeInstallID && installs.Add(1) == 2 {
			docker.mu.Lock()
			docker.startStallIDs = map[string]bool{forgeInstallID: true}
			docker.removeStallIDs = map[string]bool{forgeInstallID: true}
			docker.mu.Unlock()
		}
	}
	d := stalledCallForgeDriver(docker, &syncBuffer{})
	d.installStartTimeout = 10 * time.Millisecond
	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	if last := awaitStreamClosed(t, inst.Events()); last.State != execution.StateCrashed ||
		!strings.Contains(last.Detail, "forge install retry failed") {
		t.Fatalf("last event = %+v, want the retry start's crash", last)
	}

	docker.mu.Lock()
	docker.startStallIDs, docker.removeStallIDs = nil, nil
	delete(docker.waitGates, forgeInstallID)
	docker.mu.Unlock()
	next, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("next Start: %v, want the leftover installer removed and the server started", err)
	}
	writeArgsfile(t, dir)
	docker.exit(forgeInstallID, 0, nil)
	drainTo(t, next.Events(), execution.StateRunning)
	docker.exit("mcsd-s1", 0, nil)
	awaitStreamClosed(t, next.Events())
}

// The post-install launch's start is refused by the daemon (a status error), so
// it did not run the container, and the force-remove of it stalls. The container
// is left to the next create's wait-for-name-free loop and the next boot's sweep:
// the server's next start is not refused for it.
func TestForgeNextStartIsNotHeldBackByALaunchARefusedStartLeft(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.reportsState = true
	docker.startErrIDs = map[string]error{
		"mcsd-s1": statusError{method: "POST", path: "/containers/mcsd-s1/start", code: 500, message: "OCI runtime create failed"},
	}
	docker.removeStallIDs = map[string]bool{"mcsd-s1": true}
	d := stalledCallForgeDriver(docker, &syncBuffer{})
	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	writeArgsfile(t, dir)
	docker.exit(forgeInstallID, 0, nil)
	if last := awaitStreamClosed(t, inst.Events()); last.State != execution.StateCrashed ||
		!strings.Contains(last.Detail, "OCI runtime create failed") {
		t.Fatalf("last event = %+v, want the launch start's refusal", last)
	}

	// The refused launch is still present and its removal still stalls, so a
	// record of it would refuse the next start.
	docker.mu.Lock()
	docker.startErrIDs = nil
	docker.mu.Unlock()
	next, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("next Start: %v, want it not refused for the launch the refused start left", err)
	}
	drainTo(t, next.Events(), execution.StateRunning)
	docker.exit("mcsd-s1", 0, nil)
	awaitStreamClosed(t, next.Events())
}

// A stalled install log follow does not hold back the install's exit
// supervision: whether the stream's open or a read stalls, an
// installer that exits hands over to the launch, and a Stop during the install is
// released with stopped. Each time the follow is cancelled after its drain bound
// and lets go of the stream, and output it read before the stall is kept.
func TestForgeInstallFinishesWhenTheInstallLogStalls(t *testing.T) {
	for _, tc := range []struct {
		name  string
		stall logStall
	}{
		{"open", logStallOpen},
		{"read", logStallRead},
	} {
		t.Run(tc.name+"/launch", func(t *testing.T) {
			dir := t.TempDir()
			docker := stalledLogForgeDocker(tc.stall)
			inst, err := stalledLogForgeDriver(docker).Start(context.Background(), forgeSpec(dir))
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			writeArgsfile(t, dir)
			docker.exit(forgeInstallID, 0, nil)

			drainTo(t, inst.Events(), execution.StateRunning)
			assertStalledFollowEnded(t, docker, dir, tc.stall)
			docker.exit("mcsd-s1", 0, nil)
			awaitStreamClosed(t, inst.Events())
		})
		t.Run(tc.name+"/stop", func(t *testing.T) {
			dir := t.TempDir()
			docker := stalledLogForgeDocker(tc.stall)
			inst, err := stalledLogForgeDriver(docker).Start(context.Background(), forgeSpec(dir))
			if err != nil {
				t.Fatalf("Start: %v", err)
			}

			stopped := make(chan error, 1)
			go func() { stopped <- inst.Stop(context.Background(), false) }()
			last := awaitStreamClosed(t, inst.Events())
			select {
			case err := <-stopped:
				if err != nil {
					t.Fatalf("Stop: %v", err)
				}
			case <-time.After(30 * time.Second):
				t.Fatal("Stop still waiting while the install log stalls")
			}
			if last.State != execution.StateStopped {
				t.Fatalf("last event = %+v, want stopped", last)
			}
			if got, ok := inst.Terminal(); !ok || got != last {
				t.Fatalf("Terminal = %+v, %v, want %+v", got, ok, last)
			}
			assertStalledFollowEnded(t, docker, dir, tc.stall)
		})
	}
}

// stalledLogForgeDocker is a forge fake whose install log follow stalls.
func stalledLogForgeDocker(stall logStall) *forgeFakeDocker {
	docker := newForgeFakeDocker()
	docker.logBodies[forgeInstallID] = string(frame(dockerStreamStdout, installLogOutput))
	docker.logStalls = map[string]logStall{forgeInstallID: stall}
	docker.logStallEnded = make(chan struct{})
	return docker
}

// stalledLogForgeDriver is stalledCallForgeDriver with the install log drain bound
// shrunk, so a stalled follow is cancelled at once.
func stalledLogForgeDriver(docker dockerAPI) *Driver {
	d := stalledCallForgeDriver(docker, &syncBuffer{})
	d.installLogDrainTimeout = 10 * time.Millisecond
	return d
}

// assertStalledFollowEnded fails unless the stalled follow has already let go of
// its stream, and, for a read stall, unless the output read before it is in the
// install log.
func assertStalledFollowEnded(t *testing.T, docker *forgeFakeDocker, dir string, stall logStall) {
	t.Helper()
	select {
	case <-docker.logStallEnded:
	default:
		t.Fatal("the stalled install log follow is still running")
	}
	if stall == logStallRead {
		if got := readInstallLog(t, dir); got != installLogOutput {
			t.Fatalf("install log = %q, want %q", got, installLogOutput)
		}
	}
}

// Output the installer's log stream sends only after the container exited is
// still captured within the drain bound: it lands in the install
// log and is what explains the failure.
func TestForgeInstallLogCapturesOutputSentAfterTheExit(t *testing.T) {
	dir := t.TempDir()
	docker := newForgeFakeDocker()
	docker.logBodies[forgeInstallID] = string(frame(dockerStreamStdout, installLogOutput))
	const trail = "java.lang.OutOfMemoryError: Java heap space\n"
	docker.logTrails = map[string]string{forgeInstallID: string(frame(dockerStreamStderr, trail))}
	inst := startForgeInstall(t, docker, forgeSpec(dir))
	docker.exit(forgeInstallID, 1, nil)

	crash := drainToEvent(t, inst.Events(), execution.StateCrashed)
	if crash.CrashReason != execution.CrashReasonForgeInstallOutOfMemory {
		t.Fatalf("crash = %+v, want the out-of-memory install crash", crash)
	}
	if got := readInstallLog(t, dir); got != installLogOutput+trail {
		t.Fatalf("install log = %q, want %q", got, installLogOutput+trail)
	}
}

// gatedTrailDocker holds the end of the install's log stream until release
// closes, then sends trail and ends it, so a test can act while the supervisor
// drains the log of an installer whose exit it has already observed.
type gatedTrailDocker struct {
	*forgeFakeDocker
	trail   string
	release chan struct{}
}

func (d *gatedTrailDocker) Logs(ctx context.Context, id string) (io.ReadCloser, error) {
	rc, err := d.forgeFakeDocker.Logs(ctx, id)
	if err != nil || id != forgeInstallID {
		return rc, err
	}
	return io.NopCloser(io.MultiReader(rc, &gatedTrail{ctx: ctx, release: d.release, trail: d.trail})), nil
}

type gatedTrail struct {
	ctx     context.Context
	release <-chan struct{}
	trail   string
	sent    bool
}

func (r *gatedTrail) Read(p []byte) (int, error) {
	if r.sent {
		return 0, io.EOF
	}
	select {
	case <-r.release:
	case <-r.ctx.Done():
		return 0, r.ctx.Err()
	}
	r.sent = true
	return copy(p, r.trail), nil
}

// Observing the installer's exit is the cutoff for stop intent, as
// in supervise: a Stop that arrives while the supervisor drains the log of an
// installer it already saw fail does not turn that failure into stopped. The
// out-of-memory crash the log explains is published, and Stop returns nil.
func TestForgeStopDuringTheInstallLogDrainKeepsTheExplainedCrash(t *testing.T) {
	dir := t.TempDir()
	docker := &gatedTrailDocker{
		forgeFakeDocker: newForgeFakeDocker(),
		trail:           string(frame(dockerStreamStderr, "java.lang.OutOfMemoryError: Java heap space\n")),
		release:         make(chan struct{}),
	}
	d := forgeDriver(docker)
	d.installLogDrainTimeout = time.Minute
	d.stopTimeout = 30 * time.Second
	inst, err := d.Start(context.Background(), forgeSpec(dir))
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	contInst := inst.(*instance)
	docker.exit(forgeInstallID, 1, nil)
	awaitCondition(t, "the install exit to be observed", func() bool {
		contInst.mu.Lock()
		defer contInst.mu.Unlock()
		return contInst.exitObserved
	})

	stopped := make(chan error, 1)
	go func() { stopped <- inst.Stop(context.Background(), false) }()
	drainTo(t, inst.Events(), execution.StateStopping)
	close(docker.release)

	last := awaitStreamClosed(t, inst.Events())
	if last.State != execution.StateCrashed || last.CrashReason != execution.CrashReasonForgeInstallOutOfMemory {
		t.Fatalf("last event = %+v, want the out-of-memory install crash", last)
	}
	select {
	case err := <-stopped:
		if err != nil {
			t.Fatalf("Stop: %v", err)
		}
	case <-time.After(30 * time.Second):
		t.Fatal("Stop still waiting after the install crash was published")
	}
	if got, ok := inst.Terminal(); !ok || got != last {
		t.Fatalf("Terminal = %+v, %v, want %+v", got, ok, last)
	}
}

// drainToEvent collects status events until it sees want, returning the matching
// event so the caller can inspect its Detail field.
func drainToEvent(t *testing.T, ch <-chan execution.StatusEvent, want execution.ServerState) execution.StatusEvent {
	t.Helper()
	deadline := time.After(30 * time.Second)
	for {
		select {
		case ev, ok := <-ch:
			if !ok {
				t.Fatalf("event channel closed before reaching %v", want)
			}
			if ev.State == want {
				return ev
			}
		case <-deadline:
			t.Fatalf("timed out waiting for %v", want)
		}
	}
}

func hasArg(args []string, want string) bool {
	for _, a := range args {
		if a == want {
			return true
		}
	}
	return false
}
