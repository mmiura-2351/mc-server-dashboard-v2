package instancemanager

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// The seed a start carries is the server.properties a newly created server is
// given, which the API renders from the server's assigned game port (issue
// #2826). Without it a working set with no server.properties launches on
// Minecraft's 25565 with RCON off. These tests pin when the Worker writes it:
// before the launch, again on a restart's relaunch, and only when nothing is at
// the name.

const testSeed = "server-port=30001\nenable-rcon=true\nrcon.port=30002\nrcon.password=secret\n"

// propertiesProbeDriver records what is at server.properties in the working dir
// each time an instance is started.
type propertiesProbeDriver struct {
	fakeDriver
	mu   sync.Mutex
	seen []string
}

func (d *propertiesProbeDriver) Start(ctx context.Context, spec execution.InstanceSpec) (execution.Instance, error) {
	d.mu.Lock()
	d.seen = append(d.seen, describeProperties(spec.WorkingDir))
	d.mu.Unlock()
	return d.fakeDriver.Start(ctx, spec)
}

func (d *propertiesProbeDriver) starts() []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return slices.Clone(d.seen)
}

// describeProperties says what is at server.properties without following a link.
func describeProperties(dir string) string {
	path := filepath.Join(dir, "server.properties")
	info, err := os.Lstat(path)
	switch {
	case errors.Is(err, os.ErrNotExist):
		return "<none>"
	case err != nil:
		return "<" + err.Error() + ">"
	case info.Mode()&os.ModeSymlink != 0:
		target, err := os.Readlink(path)
		if err != nil {
			return "<" + err.Error() + ">"
		}
		return "link:" + target
	}
	content, err := os.ReadFile(path)
	if err != nil {
		return "<" + err.Error() + ">"
	}
	return string(content)
}

// markerOnlyScratch makes the working set a 204 hydrate leaves: the generation
// marker and nothing else.
func markerOnlyScratch(t *testing.T, m *Manager, serverID string) string {
	t.Helper()
	dir := filepath.Join(m.scratchDir, serverID)
	if err := os.MkdirAll(dir, 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, generationFile), testGenerationKey.seal(markerServerID(dir), 0), 0o640); err != nil {
		t.Fatal(err)
	}
	return dir
}

func TestLaunchWritesTheSeedWhenServerPropertiesIsAbsent(t *testing.T) {
	tests := []struct {
		name    string
		restart bool
	}{
		{name: "start"},
		// The file is lost while the server runs; the restart carries no seed of
		// its own, so the relaunch writes the one its start recorded.
		{name: "restart's relaunch", restart: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			d := &propertiesProbeDriver{}
			m := newManager(t, d, nil)
			dir := markerOnlyScratch(t, m, s1)

			start := startCmd()
			start.PropertiesSeed = []byte(testSeed)
			if res := m.Handle(context.Background(), start); !res.Success {
				t.Fatalf("start = %+v, want success", res)
			}
			want := []string{testSeed}
			if tt.restart {
				if err := os.Remove(filepath.Join(dir, "server.properties")); err != nil {
					t.Fatal(err)
				}
				if res := m.Handle(context.Background(), restartCmd(nil)); !res.Success {
					t.Fatalf("restart = %+v, want success", res)
				}
				want = append(want, testSeed)
			}

			if got := d.starts(); !slices.Equal(got, want) {
				t.Fatalf("server.properties at each start = %q, want %q", got, want)
			}
		})
	}
}

func TestLaunchNeverReplacesWhatIsAtServerProperties(t *testing.T) {
	tests := []struct {
		name  string
		plant func(t *testing.T, path string)
		want  string
	}{
		{
			name: "regular file",
			plant: func(t *testing.T, path string) {
				if err := os.WriteFile(path, []byte("server-port=26000\n"), 0o640); err != nil {
					t.Fatal(err)
				}
			},
			want: "server-port=26000\n",
		},
		{
			// What the server's own code can put at the name (issue #3431). The
			// driver refuses it when it reads the ports; the seed does not paper
			// over it.
			name: "symlink",
			plant: func(t *testing.T, path string) {
				if err := os.Symlink("elsewhere", path); err != nil {
					t.Fatal(err)
				}
			},
			want: "link:elsewhere",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			d := &propertiesProbeDriver{}
			m := newManager(t, d, nil)
			dir := markerOnlyScratch(t, m, s1)
			tt.plant(t, filepath.Join(dir, "server.properties"))

			start := startCmd()
			start.PropertiesSeed = []byte(testSeed)
			if res := m.Handle(context.Background(), start); !res.Success {
				t.Fatalf("start = %+v, want success", res)
			}

			if got, want := d.starts(), []string{tt.want}; !slices.Equal(got, want) {
				t.Fatalf("server.properties at the start = %q, want %q", got, want)
			}
			if got := describeProperties(dir); got != tt.want {
				t.Fatalf("server.properties after the start = %q, want %q", got, tt.want)
			}
		})
	}
}
