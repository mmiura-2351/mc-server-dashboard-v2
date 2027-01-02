package instancemanager

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// The seed a start or a restart carries is the server.properties the API renders
// from the server's assigned game port, a fresh RCON password and the server's
// resource pack. These tests pin how the Worker applies it at every launch, a
// restart's relaunch included: whole when nothing is at the name, as its four
// port and RCON lines and its resource-pack lines over a regular file, whose
// resource-pack keys the seed has no line for go, and never over anything else.

const testSeed = "server-port=30001\nenable-rcon=true\nrcon.port=30002\nrcon.password=secret\n"

// restartSeed is a later seed for the same server, with another password.
const restartSeed = "server-port=30001\nenable-rcon=true\nrcon.port=30002\nrcon.password=rotated\n"

// packSeed is the seed of a server with a resource pack: the pack's four lines,
// its URL under the public base URL the API runs with now, then the port and
// RCON lines.
const packSeed = "resource-pack=https://mc.example.com/b.zip\nresource-pack-sha1=bbb\n" +
	"require-resource-pack=true\nresource-pack-prompt=\"B\"\n" + testSeed

// otherPackLines are the resource-pack lines of another pack, left in the file
// by a pack change whose write to it did not land.
const otherPackLines = "resource-pack=http://api:8000/a.zip\nresource-pack-sha1=aaa\n" +
	"require-resource-pack=false\nresource-pack-prompt=\"A\"\n"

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

// markerOnlyScratch makes the working set a 204 hydrate leaves where no dir was
// before it: the generation marker and nothing else.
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
		name string
		// restarts are the seeds of the restarts after the start, in order; an
		// empty one is a restart that carries none.
		restarts []string
		want     []string
	}{
		{name: "start", want: []string{testSeed}},
		// The file is lost while the server runs. A restart that carries no seed
		// of its own relaunches on the one its start recorded. One that carries a
		// seed relaunches on it, and a later restart that carries none relaunches
		// on that seed, not the start's.
		{
			name:     "restart's relaunch",
			restarts: []string{"", restartSeed, ""},
			want:     []string{testSeed, testSeed, restartSeed, restartSeed},
		},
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
			for _, seed := range tt.restarts {
				if err := os.Remove(filepath.Join(dir, "server.properties")); err != nil {
					t.Fatal(err)
				}
				restart := restartCmd(nil)
				if seed != "" {
					restart.PropertiesSeed = []byte(seed)
				}
				if res := m.Handle(context.Background(), restart); !res.Success {
					t.Fatalf("restart = %+v, want success", res)
				}
			}

			if got := d.starts(); !slices.Equal(got, tt.want) {
				t.Fatalf("server.properties at each start = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestLaunchAppliesTheSeedToWhatIsAtServerProperties(t *testing.T) {
	tests := []struct {
		name string
		// seed is the start's seed; empty is testSeed.
		seed  string
		plant func(t *testing.T, path string)
		// seen is what the driver's start finds at the name; empty when the
		// start is refused before the driver.
		seen     []string
		wantCode session.CommandErrorCode
		after    string
	}{
		{
			// A file the last run left, with a port and a password of its own: the
			// seed's four lines replace them, before and after the server's own
			// keys, which stay.
			name: "regular file",
			plant: func(t *testing.T, path string) {
				if err := os.WriteFile(path, []byte("motd=mine\nserver-port=26000\nrcon.password=learned\n"), 0o640); err != nil {
					t.Fatal(err)
				}
			},
			seen:  []string{testSeed + "motd=mine\n" + testSeed},
			after: testSeed + "motd=mine\n" + testSeed,
		},
		{
			// A file that holds another pack's lines: the seed's resource-pack
			// lines replace all four.
			name: "resource-pack lines",
			seed: packSeed,
			plant: func(t *testing.T, path string) {
				if err := os.WriteFile(path, []byte(otherPackLines+"motd=mine\n"), 0o640); err != nil {
					t.Fatal(err)
				}
			},
			seen:  []string{packSeed + "motd=mine\n" + packSeed},
			after: packSeed + "motd=mine\n" + packSeed,
		},
		{
			// The file of a server with no pack that still holds a pack's lines:
			// the seed has none, so they all go.
			name: "no pack",
			plant: func(t *testing.T, path string) {
				if err := os.WriteFile(path, []byte(otherPackLines+"motd=mine\n"), 0o640); err != nil {
					t.Fatal(err)
				}
			},
			seen:  []string{testSeed + "motd=mine\n" + testSeed},
			after: testSeed + "motd=mine\n" + testSeed,
		},
		{
			// What the server's own code can put at the name. The
			// seed cannot be applied to it, so the start is refused and the link
			// is left as it is.
			name: "symlink",
			plant: func(t *testing.T, path string) {
				if err := os.Symlink("elsewhere", path); err != nil {
					t.Fatal(err)
				}
			},
			wantCode: session.CommandErrorServerPropertiesUnreadable,
			after:    "link:elsewhere",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			d := &propertiesProbeDriver{}
			m := newManager(t, d, nil)
			dir := markerOnlyScratch(t, m, s1)
			tt.plant(t, filepath.Join(dir, "server.properties"))

			start := startCmd()
			start.PropertiesSeed = []byte(cmp.Or(tt.seed, testSeed))
			res := m.Handle(context.Background(), start)
			if res.Success != (tt.wantCode == 0) || res.ErrorCode != tt.wantCode {
				t.Fatalf("start = %+v, want error code %v", res, tt.wantCode)
			}

			if got := d.starts(); !slices.Equal(got, tt.seen) {
				t.Fatalf("server.properties at the start = %q, want %q", got, tt.seen)
			}
			if got := describeProperties(dir); got != tt.after {
				t.Fatalf("server.properties after the start = %q, want %q", got, tt.after)
			}
		})
	}
}

// The resource-pack keys a launch replaces are the ones the API writes, clears
// and seeds: both lists are pinned to the shared contract file.
func TestResourcePackKeysAreTheOnesTheAPIHolds(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "proto", "contract", "resource_pack_keys.json"))
	if err != nil {
		t.Fatalf("read the resource-pack keys contract: %v", err)
	}
	var contract struct {
		Keys []string `json:"keys"`
	}
	if err := json.Unmarshal(data, &contract); err != nil {
		t.Fatalf("parse the resource-pack keys contract: %v", err)
	}
	if !slices.Equal(resourcePackKeys, contract.Keys) {
		t.Fatalf("resourcePackKeys = %q, the contract says %q", resourcePackKeys, contract.Keys)
	}
}

// The driver is given the seed's ports, so the container publishes them whatever
// the file it reads names.
func TestLaunchStartsTheDriverOnTheSeedPorts(t *testing.T) {
	d := &propertiesProbeDriver{}
	m := newManager(t, d, nil)
	dir := markerOnlyScratch(t, m, s1)
	if err := os.WriteFile(filepath.Join(dir, "server.properties"), []byte("server-port=26000\nrcon.port=26001\n"), 0o640); err != nil {
		t.Fatal(err)
	}

	start := startCmd()
	start.PropertiesSeed = []byte(testSeed)
	if res := m.Handle(context.Background(), start); !res.Success {
		t.Fatalf("start = %+v, want success", res)
	}

	d.fakeDriver.mu.Lock()
	defer d.fakeDriver.mu.Unlock()
	if len(d.started) != 1 {
		t.Fatalf("driver starts = %d, want 1", len(d.started))
	}
	if got := d.started[0]; got.GamePort != 30001 || got.RCONPort != 30002 {
		t.Fatalf("spec ports = %d, %d, want the seed's 30001, 30002", got.GamePort, got.RCONPort)
	}
}
