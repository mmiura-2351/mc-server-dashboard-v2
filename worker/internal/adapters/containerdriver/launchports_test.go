package containerdriver

import (
	"bytes"
	"context"
	"errors"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// The relay tunnel and RCON dial the ports a server's launch container was
// published with, also after the server's own code rewrites server.properties
// while it runs: with no network configured, a dial that followed the file would
// reach any port on the Worker host's loopback. With no network,
// RCON is published on no fixed host port, so that every server on the Worker
// can hold its own, and RCON is dialed at the host port the daemon reports after
// the start. The Bedrock tunnel likewise sends datagrams to the host port the
// daemon published Geyser's UDP port on. The launch container also carries its
// RCON container port as a label, which the startup sweep dials an orphan at once
// the Worker that recorded it is gone. Both launches record them: a JAR server's
// at Start, a Forge server's after its install.
func TestDialsUseThePortsPublishedAtLaunch(t *testing.T) {
	for _, tc := range []struct {
		name string
		// launch starts s1 from dir on d until it runs and returns the instance and
		// the launch container's create spec.
		launch func(t *testing.T, d func(dockerAPI) *Driver, dir string) (*Driver, execution.Instance, CreateSpec)
	}{
		{"jar launch at start", func(t *testing.T, d func(dockerAPI) *Driver, dir string) (*Driver, execution.Instance, CreateSpec) {
			docker := newFakeDocker()
			drv := d(docker)
			s := spec()
			s.WorkingDir = dir
			inst, err := drv.Start(context.Background(), s)
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			drainTo(t, inst.Events(), execution.StateRunning)
			return drv, inst, docker.createSpec
		}},
		{"forge launch after its install", func(t *testing.T, d func(dockerAPI) *Driver, dir string) (*Driver, execution.Instance, CreateSpec) {
			docker := newForgeFakeDocker()
			drv := d(docker)
			inst, err := drv.Start(context.Background(), forgeSpec(dir))
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			writeArgsfile(t, dir)
			docker.exit("mcsd-s1-install", 0, nil)
			drainTo(t, inst.Events(), execution.StateRunning)
			return drv, inst, docker.createSpecs[1]
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var rconDials []string
			newDriver := func(docker dockerAPI) *Driver {
				return New(docker, images(), func(_ context.Context, _ execution.InstanceSpec, rconAddr string) (execution.ServerControl, error) {
					mu.Lock()
					defer mu.Unlock()
					rconDials = append(rconDials, rconAddr)
					return nil, errors.New("no rcon")
				}, Options{
					WorkerID:         "w1",
					StopTimeout:      50 * time.Millisecond,
					GameBindIP:       "0.0.0.0",
					ReadinessTimeout: 20 * time.Millisecond,
				})
			}
			dir := t.TempDir()
			writeProperties(t, dir, "server-port=26590\nrcon.port=26591\n")
			d, inst, launch := tc.launch(t, newDriver, dir)

			for _, published := range []PortMapping{
				{ContainerPort: "26590", HostIP: "0.0.0.0", HostPort: "26590"},
				{ContainerPort: "26591", HostIP: rconBindIP, HostPort: ""},
			} {
				if !slices.Contains(launch.Ports, published) {
					t.Fatalf("launch Ports = %v, want %v published", launch.Ports, published)
				}
			}
			if got := launch.Labels[labelRCONPort]; got != "26591" {
				t.Errorf("launch label %s = %q, want the container port 26591", labelRCONPort, got)
			}
			rconAddr := "127.0.0.1:" + fakeAssignedHostPort

			// The server's own code points both ports at other services on the
			// Worker host's loopback.
			writeProperties(t, dir, "server-port=5432\nrcon.port=6379\n")

			if got, err := d.GamePort("s1"); got != 26590 || err != nil {
				t.Errorf("tunnel game port = %d, %v, want the published 26590", got, err)
			}
			if got, err := d.RconAddr("s1"); got != rconAddr || err != nil {
				t.Errorf("RCON address = %q, %v, want the published %s", got, err, rconAddr)
			}
			geyserAddr := "127.0.0.1:" + fakeAssignedUDPHostPort
			if got, err := d.GeyserAddr("s1"); got != geyserAddr || err != nil {
				t.Errorf("Geyser address = %q, %v, want the published %s", got, err, geyserAddr)
			}
			// The graceful stop's own RCON dial goes to the published port too.
			go drainClosed(inst.Events())
			if err := inst.Stop(context.Background(), true); err != nil {
				t.Fatalf("Stop: %v", err)
			}
			mu.Lock()
			defer mu.Unlock()
			if len(rconDials) == 0 {
				t.Fatal("the graceful stop dialed no RCON")
			}
			for _, addr := range rconDials {
				if addr != rconAddr {
					t.Errorf("RCON dials = %v, want each at the published %s", rconDials, rconAddr)
					break
				}
			}
		})
	}
}

// A start that carries ports publishes them, not the ones server.properties names
// when the launch container is created. The file is the server's
// own to rewrite, and a Forge installer runs the server's code with the working
// set mounted before the launch container is created. With no network the launch
// also publishes Geyser's UDP port on the loopback with no fixed host port, for
// the daemon to assign one: every server's Geyser is reached at the same
// container port.
func TestLaunchPublishesTheSpecPorts(t *testing.T) {
	for _, tc := range []struct {
		name string
		// launch starts s from dir until it runs and returns the driver and the
		// launch container's create spec.
		launch func(t *testing.T, dir string, s execution.InstanceSpec) (*Driver, CreateSpec)
	}{
		{"jar launch at start", func(t *testing.T, _ string, s execution.InstanceSpec) (*Driver, CreateSpec) {
			docker := newFakeDocker()
			drv := newTestDriver(docker, nil, errors.New("no rcon"))
			inst, err := drv.Start(context.Background(), s)
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			drainTo(t, inst.Events(), execution.StateRunning)
			return drv, docker.createSpec
		}},
		{"forge launch after the installer rewrote the file", func(t *testing.T, dir string, s execution.InstanceSpec) (*Driver, CreateSpec) {
			docker := newForgeFakeDocker()
			drv := forgeDriver(docker)
			s.LaunchMode = execution.LaunchModeForgeArgsfile
			inst, err := drv.Start(context.Background(), s)
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			writeArgsfile(t, dir)
			writeProperties(t, dir, "server-port=25567\nrcon.port=25576\n")
			docker.exit("mcsd-s1-install", 0, nil)
			drainTo(t, inst.Events(), execution.StateRunning)
			return drv, docker.createSpecs[1]
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			writeProperties(t, dir, "server-port=5432\nrcon.port=6379\n")
			s := spec()
			s.WorkingDir = dir
			s.GamePort, s.RCONPort = 26590, 26591
			d, launch := tc.launch(t, dir, s)

			want := []PortMapping{
				{ContainerPort: "26590", HostIP: "0.0.0.0", HostPort: "26590"},
				{ContainerPort: "26591", HostIP: rconBindIP, HostPort: ""},
				{ContainerPort: "19132", HostIP: "127.0.0.1", HostPort: "", UDP: true},
			}
			if !slices.Equal(launch.Ports, want) {
				t.Errorf("launch Ports = %v, want the spec's %v", launch.Ports, want)
			}
			if got := launch.Labels[labelRCONPort]; got != "26591" {
				t.Errorf("launch label %s = %q, want the spec's 26591", labelRCONPort, got)
			}
			if got, err := d.GamePort("s1"); got != 26590 || err != nil {
				t.Errorf("tunnel game port = %d, %v, want the spec's 26590", got, err)
			}
		})
	}
}

// A launch container whose server exits before the read of its RCON host port,
// as a JVM that fails fast does on a slow daemon, publishes nothing to read. The
// launch still goes on, so the exit is reported as the server's crash, explained
// from its output, as for one that exits a moment later, and not as a failed
// start. Both launches read the port: a JAR server's at Start, a
// Forge server's after its install.
func TestLaunchThatExitsBeforeTheRCONPortReadReportsItsCrash(t *testing.T) {
	refused := frame(dockerStreamStderr,
		"Error: LinkageError occurred while loading main class net.minecraft.bundler.Main\n"+
			"\tjava.lang.UnsupportedClassVersionError: net/minecraft/bundler/Main has been compiled by a more recent version "+
			"of the Java Runtime (class file version 65.0), this version of the Java Runtime only recognizes class file versions up to 61.0\n")
	for _, tc := range []struct {
		name string
		// launch starts s1 on a daemon whose launch container prints refused and
		// exits with code 1 as soon as it starts, and returns its instance.
		launch func(t *testing.T) execution.Instance
	}{
		{"jar launch at start", func(t *testing.T) execution.Instance {
			docker := newFakeDocker()
			docker.logBody = bytes.NewReader(refused)
			docker.onStart = func() { docker.exit(1, nil) }
			inst, err := newTestDriver(docker, nil, errors.New("no rcon")).Start(context.Background(), spec())
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			return inst
		}},
		{"forge launch after its install", func(t *testing.T) execution.Instance {
			forge := newForgeFakeDocker()
			forge.logBodies["mcsd-s1"] = string(refused)
			dir := t.TempDir()
			inst, err := forgeDriver(&exitAtStartDocker{forgeFakeDocker: forge, id: "mcsd-s1"}).Start(context.Background(), forgeSpec(dir))
			if err != nil {
				t.Fatalf("Start: %v", err)
			}
			writeArgsfile(t, dir)
			forge.exit("mcsd-s1-install", 0, nil)
			return inst
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			inst := tc.launch(t)
			ev := drainToEvent(t, inst.Events(), execution.StateCrashed)
			if ev.CrashReason != execution.CrashReasonJavaIncompatible {
				t.Fatalf("crash = %q (detail %q), want the server's own crash, java incompatible", ev.CrashReason, ev.Detail)
			}
			drainClosed(inst.Events())
		})
	}
}

// exitAtStartDocker is a Forge fake whose container id exits with code 1 as soon
// as a start runs it.
type exitAtStartDocker struct {
	*forgeFakeDocker
	id string
}

func (d *exitAtStartDocker) Start(ctx context.Context, id string) error {
	err := d.forgeFakeDocker.Start(ctx, id)
	if err == nil && id == d.id {
		d.exit(id, 1, nil)
	}
	return err
}
