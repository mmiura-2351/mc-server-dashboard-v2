package instancemanager

import (
	"context"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/regionfsck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/regioncheck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

const fsckSector = 4096

// healthyRegion is a minimal structurally-sound region image: an 8 KiB header
// (location + timestamp tables) plus one chunk in sector 2.
func healthyRegion() []byte {
	image := make([]byte, 3*fsckSector)
	// Location-table entry 0: offset sector 2, one sector.
	image[2] = 2
	image[3] = 1
	// Chunk prefix at sector 2: length fills the sector, compression zlib (2).
	start := 2 * fsckSector
	length := uint32(fsckSector - 4)
	image[start] = byte(length >> 24)
	image[start+1] = byte(length >> 16)
	image[start+2] = byte(length >> 8)
	image[start+3] = byte(length)
	image[start+4] = 2
	return image
}

// unalignedLiveRegion is a structurally-sound region with the legitimate UNPADDED
// tail of a 26.x world (issue #923): an 8 KiB header plus one chunk in sector 2
// whose data ends mid-sector, so the file size is NOT a multiple of 4096 but the
// trailing chunk fits byte-precisely (offset*4096 + 4 + length == size). The single
// rule set (issue #927) accepts it on every path — running OR stopped.
func unalignedLiveRegion() []byte {
	const tail = 459 // partial final sector, mirroring the observed 922,059-byte file.
	size := 2*fsckSector + tail
	image := make([]byte, size)
	image[2] = 2 // location entry 0: offset sector 2.
	image[3] = 1 // one (partial) sector.
	start := 2 * fsckSector
	length := uint32(size - start - 4)
	image[start] = byte(length >> 24)
	image[start+1] = byte(length >> 16)
	image[start+2] = byte(length >> 8)
	image[start+3] = byte(length)
	image[start+4] = 2 // zlib.
	return image
}

// tornRegion is healthyRegion cut short: its chunk's byte extent overruns the
// file, which the region check reports as truncated_chunk. It is the shape a
// crash during a save leaves (issue #703).
func tornRegion() []byte {
	return healthyRegion()[:3*fsckSector-10]
}

// tornVerdictName is the torn verdict's name in a working dir (issue #3204),
// spelled out: it is persisted on disk, so a rename is a format change.
const tornVerdictName = ".mcsd_generation.torn"

// plantTornVerdict leaves a torn verdict in dir, as an earlier check would have.
func plantTornVerdict(t *testing.T, dir string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, tornVerdictName), nil, 0o640); err != nil {
		t.Fatal(err)
	}
}

// tornVerdictOnDisk reports whether dir holds a torn verdict, as a regular file.
func tornVerdictOnDisk(t *testing.T, dir string) bool {
	t.Helper()
	info, err := os.Lstat(filepath.Join(dir, tornVerdictName))
	if errors.Is(err, os.ErrNotExist) {
		return false
	}
	if err != nil {
		t.Fatal(err)
	}
	return info.Mode().IsRegular()
}

// treeOf maps every entry under root to what it holds: a file's content, or
// "<dir>" for a directory, so two reads of a tree compare byte for byte.
func treeOf(t *testing.T, root string) map[string]string {
	t.Helper()
	tree := map[string]string{}
	err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil || path == root {
			return err
		}
		rel, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		if d.IsDir() {
			tree[rel] = "<dir>"
			return nil
		}
		data, err := os.ReadFile(path)
		tree[rel] = string(data)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	return tree
}

// countingChecker is a region check that answers report and err, and counts
// the times it was asked.
type countingChecker struct {
	mu     sync.Mutex
	calls  int
	report regioncheck.Report
	err    error
}

func (c *countingChecker) CheckWorkingSet(context.Context, string) (regioncheck.Report, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.calls++
	return c.report, c.err
}

func (c *countingChecker) callCount() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.calls
}

// seedWorkingSet writes data into <scratch>/<serverID>/region/r.0.0.mca, plus the
// generation marker every real hydrate leaves alongside it — the launch guard's
// predicate since issue #2802, so a fixture without it cannot start a server.
func seedWorkingSet(t *testing.T, m *Manager, serverID string, data []byte) {
	t.Helper()
	dir := filepath.Join(m.scratchDir, serverID, "region")
	if err := os.MkdirAll(dir, 0o750); err != nil {
		t.Fatalf("mkdir working set: %v", err)
	}
	if err := os.WriteFile(filepath.Join(dir, "r.0.0.mca"), data, 0o640); err != nil {
		t.Fatalf("write region: %v", err)
	}
	marker := filepath.Join(m.scratchDir, serverID, generationFile)
	if err := os.WriteFile(marker, []byte("0"), 0o640); err != nil {
		t.Fatalf("write generation marker: %v", err)
	}
}

// A snapshot over a working set with a structurally corrupt region is refused
// before the pack/upload: the pre-pack fsck flags it and handleSnapshot returns a
// coded transfer-failed error, so no transfer happens (#741, fail fast at the
// source rather than after a full tar+upload the API gate would reject anyway).
// The refusal is named, so the API shows it on the server (issue #900).
//
// A stopped id's set is at rest, so its refusal is a fact about the world: it
// leaves the torn verdict, and the next start or hydrate is refused (issue
// #3204). A running id's refusal leaves none: its world is being written, and
// the tear may be one the game repairs.
func TestSnapshotTriggerCorruptWorkingSetRefusedPrePack(t *testing.T) {
	for _, tc := range []struct {
		name        string
		running     bool
		wantVerdict bool
	}{
		{name: "stopped", wantVerdict: true},
		{name: "running", running: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tr := &fakeTransfer{}
			m := newManager(t, &fakeDriver{}, &fakeControl{reply: "ok"}).WithTransfer(tr)
			m.fsckRetryDelay = 0
			if tc.running {
				startRunning(t, m)
			}

			// A torn region (size not a 4096 multiple) — the #703 reproduction shape.
			seedWorkingSet(t, m, s1, tornRegion())

			res := m.Handle(context.Background(), snapshotCmd())
			if res.Success || res.ErrorCode != session.CommandErrorTransferFailed ||
				res.TransferFailureReason != session.TransferFailureReasonWorkingSetCorrupt {
				t.Fatalf("SnapshotTrigger over corrupt set = %+v, want transfer-failed, named working set corrupt", res)
			}
			if len(tr.snapshots) != 0 || len(tr.packs) != 0 {
				t.Fatalf("corrupt working set must not be packed/uploaded; snapshots = %v, packs = %v", tr.snapshots, tr.packs)
			}
			if got := tornVerdictOnDisk(t, filepath.Join(m.scratchDir, s1)); got != tc.wantVerdict {
				t.Fatalf("torn verdict on disk = %v, want %v", got, tc.wantVerdict)
			}
		})
	}
}

// A start, and a restart's relaunch, over a torn working set are refused before
// the launch writes anything into it (issue #3204): not the server.properties
// seed, not the launch's edits, and the driver is not started. The set may hold
// the only copy of the world, and the game would rewrite the regions it cannot
// read. The refusal leaves the torn verdict.
func TestLaunchRefusesATornWorkingSet(t *testing.T) {
	edits := []session.FileEdit{{Path: "ops.json", Content: []byte("[]")}}
	t.Run("start", func(t *testing.T) {
		d := &fakeDriver{}
		m := newManager(t, d, nil)
		seedWorkingSet(t, m, s1, tornRegion())
		dir := filepath.Join(m.scratchDir, s1)
		cmd := startCmd()
		cmd.PropertiesSeed = []byte("server-port=25565\n")
		cmd.LaunchEdits = edits

		res := m.Handle(context.Background(), cmd)

		if res.Success || res.ErrorCode != session.CommandErrorWorkingSetTorn {
			t.Fatalf("start over a torn set = %+v, want working_set_torn", res)
		}
		if n := d.startCount(); n != 0 {
			t.Fatalf("driver started %d times, want none", n)
		}
		for _, name := range []string{serverPropertiesFile, "ops.json"} {
			if _, err := os.Lstat(filepath.Join(dir, name)); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("%s in the torn set after the refusal (err %v), want nothing written", name, err)
			}
		}
		if !tornVerdictOnDisk(t, dir) {
			t.Fatal("no torn verdict in the working dir after the refusal")
		}
	})
	t.Run("restart", func(t *testing.T) {
		d := &fakeDriver{}
		m := newManager(t, d, nil)
		startRunning(t, m)
		seedWorkingSet(t, m, s1, tornRegion())
		dir := filepath.Join(m.scratchDir, s1)
		cmd := session.Command{CommandID: "r1", ServerID: s1, Kind: "RestartServer", LaunchEdits: edits}

		res := m.Handle(context.Background(), cmd)

		if res.Success || res.ErrorCode != session.CommandErrorWorkingSetTorn {
			t.Fatalf("restart over a torn set = %+v, want working_set_torn", res)
		}
		if n := d.startCount(); n != 1 {
			t.Fatalf("driver started %d times, want only the start before the restart", n)
		}
		if _, err := os.Lstat(filepath.Join(dir, "ops.json")); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("ops.json in the torn set after the refusal (err %v), want nothing written", err)
		}
		if !tornVerdictOnDisk(t, dir) {
			t.Fatal("no torn verdict in the working dir after the refusal")
		}
	})
}

// A region check that fails to read the set does not lift a torn verdict (issue
// #3204): the hydrate and the launch are still refused. The check is best
// effort, so its error lets a set with no verdict through; a verdict is what an
// earlier check of the set at rest found.
func TestACheckErrorDoesNotLiftATornVerdict(t *testing.T) {
	for _, kind := range []string{"HydrateTrigger", "StartServer"} {
		t.Run(kind, func(t *testing.T) {
			d := &fakeDriver{}
			tr := &fakeTransfer{}
			m := newManager(t, d, nil).WithTransfer(tr)
			m.regions = &countingChecker{err: errors.New("test: region read failed")}
			seedWorkingSet(t, m, s1, healthyRegion())
			plantTornVerdict(t, filepath.Join(m.scratchDir, s1))
			cmd := hydrateCmd()
			if kind == "StartServer" {
				cmd = startCmd()
			}

			res := m.Handle(context.Background(), cmd)

			if res.Success || res.ErrorCode != session.CommandErrorWorkingSetTorn {
				t.Fatalf("%s over a set with a verdict = %+v, want working_set_torn", kind, res)
			}
			if len(tr.hydrated) != 0 || d.startCount() != 0 {
				t.Fatalf("hydrated %v, started %d times; want neither", tr.hydrated, d.startCount())
			}
		})
	}
}

// A launch first ends what the driver left running for the server, so that the
// set it checks is at rest (issue #3204). A leftover it cannot end refuses the
// launch UNAVAILABLE, as it refuses a hydrate (issue #3678), and nothing is
// judged: a tear read while a container may still write is no fact about the
// world, and a verdict from it would block the server for good.
func TestALaunchWhoseLeftoverCannotBeEndedRunsNoCheck(t *testing.T) {
	g := &fakeGuard{endErr: errLeftover}
	d := &fakeDriver{}
	m := newManager(t, guardedDriver{d, g}, nil)
	checker := &countingChecker{report: regioncheck.Report{
		Scanned: 1, Corrupt: []regioncheck.Finding{{Path: "region/r.0.0.mca", Reason: regioncheck.ReasonTruncatedChunk}},
	}}
	m.regions = checker
	seedWorkingSet(t, m, s1, tornRegion())

	res := m.Handle(context.Background(), startCmd())

	if res.Success || res.ErrorCode != session.CommandErrorUnavailable {
		t.Fatalf("start with a leftover it cannot end = %+v, want unavailable", res)
	}
	if n := checker.callCount(); n != 0 {
		t.Fatalf("region check ran %d times, want none", n)
	}
	if tornVerdictOnDisk(t, filepath.Join(m.scratchDir, s1)) {
		t.Fatal("a torn verdict was written without the set at rest")
	}
	if n := d.startCount(); n != 0 {
		t.Fatalf("driver started %d times, want none", n)
	}
}

// A snapshot over a structurally sound working set proceeds: the pre-pack fsck
// passes and the transfer runs.
func TestSnapshotTriggerHealthyWorkingSetProceeds(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)

	seedWorkingSet(t, m, s1, healthyRegion())

	res := m.Handle(context.Background(), snapshotCmd())
	if !res.Success {
		t.Fatalf("SnapshotTrigger over healthy set = %+v, want success", res)
	}
	if len(tr.snapshots) != 1 {
		t.Fatalf("healthy working set must be uploaded; snapshots = %v", tr.snapshots)
	}
}

// A running-server snapshot runs the pre-pack fsck inside the #694 save-off/save-on
// bracket: on corruption it still re-enables auto-save (the deferred save-on) and
// refuses the upload, so the server is never left with auto-save disabled. The
// corruption here is persistent (the seeded file never changes), so it survives the
// #907 fsck retries and the snapshot is ultimately refused.
func TestSnapshotTriggerCorruptRunningServerRefusesAndRestoresSaveOn(t *testing.T) {
	ctrl := &fakeControl{reply: "ok"}
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)
	m.fsckRetryDelay = 0
	m.settlePollInterval = 0

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	seedWorkingSet(t, m, s1, healthyRegion()[:3*fsckSector-10])

	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger over corrupt running set = %+v, want transfer-failed", res)
	}
	if len(tr.snapshots) != 0 {
		t.Fatalf("corrupt working set must not be uploaded; snapshots = %v", tr.snapshots)
	}
	// save-off quiesced, then save-on re-enabled auto-save despite the refusal.
	if !containsLine(ctrl.lines, "save-off") || !containsLine(ctrl.lines, "save-on") {
		t.Fatalf("rcon lines = %v, want both save-off and save-on around the refused snapshot", ctrl.lines)
	}
}

// A running-server periodic snapshot retries the pre-pack fsck on transient
// corruption (#907): a region write still in flight just after the save-all flush
// can read as torn, but that must not veto the snapshot. Here the first scan reads
// a torn region; the file is repaired to a healthy region during the retry backoff,
// so a later attempt is clean and the snapshot proceeds.
func TestSnapshotTriggerRunningServerFsckRetriesPastTransientCorruption(t *testing.T) {
	ctrl := &fakeControl{reply: "ok"}
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)
	m.fsckRetryDelay = 50 * time.Millisecond
	// The settle-wait sees the seeded torn region as already static (the rewrite
	// happens later, during the fsck backoff), so it settles immediately and the
	// fsck retry — not the settle-wait — is what absorbs the transient corruption.
	m.settlePollInterval = 0

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	// Seed a torn region so the first fsck attempt fails.
	region := filepath.Join(m.scratchDir, s1, "region", "r.0.0.mca")
	seedWorkingSet(t, m, s1, healthyRegion()[:3*fsckSector-10])

	// Repair the region mid-backoff (after the first attempt, before a later one), as
	// an in-flight write completing would. The 10ms lead vs the 50ms backoff gives the
	// rewrite ample margin before the second scan.
	go func() {
		time.Sleep(10 * time.Millisecond)
		_ = os.WriteFile(region, healthyRegion(), 0o640)
	}()

	res := m.Handle(context.Background(), snapshotCmd())
	if !res.Success {
		t.Fatalf("SnapshotTrigger = %+v, want success after the transient corruption clears on retry", res)
	}
	if len(tr.packs) != 1 {
		t.Fatalf("packs = %v, want one once a retry reads the set clean", tr.packs)
	}
}

// The quiesce settle-wait blocks until the async save's region files stop changing
// before the fsck/copy runs (#907): a file still being written between scans delays
// the snapshot, and only once two consecutive scans observe an identical
// (mtime, size) does the snapshot proceed. Here a writer rewrites the region for a
// short burst after save-all, then stops; the settle-wait waits out the burst and
// the snapshot then publishes.
func TestSnapshotTriggerRunningServerSettlesThenProceeds(t *testing.T) {
	ctrl := &fakeControl{reply: "ok"}
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)
	m.settlePollInterval = 0
	m.settleBudget = 5 * time.Second
	m.fsckRetryDelay = 0
	// The on-disk working set is a healthy, static region; the fsck after the settle
	// reads it clean. The injected scanner reports the region state CHANGING for the
	// first few scans (size growing, the async save still draining), then stable — so
	// the settle-wait must wait out the changes and proceed only once two consecutive
	// scans match. Deterministic — no filesystem race.
	seedWorkingSet(t, m, s1, healthyRegion())
	var calls int
	m.scanRegion = func(string) (regionState, error) {
		calls++
		size := int64(calls)
		if calls >= 4 {
			size = 4 // stable from the 4th scan on: scans 4 and 5 match -> settled.
		}
		return regionState{"r.0.0.mca": {modTime: time.Unix(0, 0), size: size}}, nil
	}

	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}

	res := m.Handle(context.Background(), snapshotCmd())
	if !res.Success {
		t.Fatalf("SnapshotTrigger = %+v, want success once the region settles", res)
	}
	if len(tr.packs) != 1 {
		t.Fatalf("packs = %v, want one once the working set settles", tr.packs)
	}
	// The settle-wait must have polled past the changing scans before proceeding, not
	// proceeded on the first scan: at least the prime scan + the scans up to stability.
	if calls < 5 {
		t.Fatalf("scanRegion called %d times, want >=5 (settle-wait waited out the changes)", calls)
	}
}

// The stopped-id (at-rest) snapshot does NOT retry the fsck (#907): the world is at
// rest there, so a detected corruption is real signal, not a mid-write race, and is
// refused fail-closed on the first scan with NO retry backoff.
func TestSnapshotTriggerStoppedServerFsckNotRetried(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	// A non-zero delay that would be observable if the at-rest path ever retried: the
	// test would block on it. The stopped path must not wait at all.
	m.fsckRetryDelay = time.Hour

	seedWorkingSet(t, m, s1, healthyRegion()[:3*fsckSector-10])

	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger over at-rest corrupt set = %+v, want transfer-failed", res)
	}
	if len(tr.snapshots) != 0 {
		t.Fatalf("at-rest corrupt set must not be uploaded; snapshots = %v", tr.snapshots)
	}
}

// A RUNNING server's periodic snapshot over a working set with the legitimate
// unpadded tail of a 26.x world (non-4096-aligned but byte-precisely valid)
// PROCEEDS: the single rule set treats the unpadded tail as the on-disk format, not
// corruption (#927).
func TestSnapshotTriggerRunningServerUnalignedTailProceeds(t *testing.T) {
	ctrl := &fakeControl{reply: "ok"}
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)
	m.fsckRetryDelay = 0
	m.settlePollInterval = 0

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	seedWorkingSet(t, m, s1, unalignedLiveRegion())

	res := m.Handle(context.Background(), snapshotCmd())
	if !res.Success {
		t.Fatalf("SnapshotTrigger over an unaligned working set = %+v, want success", res)
	}
	if len(tr.packs) != 1 {
		t.Fatalf("unaligned set must be uploaded; packs = %v", tr.packs)
	}
}

// The #927 regression case: the STOPPED-id (at-rest) snapshot over the SAME unaligned
// tail now PROCEEDS. The old strict mode refused it on the `stopped => 4096-padded`
// assumption, which does not hold after a sweep-stop timeout / SIGKILL / crash — so
// the stop-leg checkpoint failed exactly when it was the last chance to capture the
// world. The single rule set accepts the byte-precisely-valid unpadded set.
func TestSnapshotTriggerStoppedServerUnalignedTailProceeds(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)

	seedWorkingSet(t, m, s1, unalignedLiveRegion())

	res := m.Handle(context.Background(), snapshotCmd())
	if !res.Success {
		t.Fatalf("SnapshotTrigger over an at-rest unaligned set = %+v, want success", res)
	}
	if len(tr.snapshots) != 1 {
		t.Fatalf("at-rest unaligned set must be uploaded; snapshots = %v", tr.snapshots)
	}
}

// When RCON cannot be opened for a RUNNING server, the periodic snapshot is refused
// with the distinct quiesce_unavailable classification (#907) rather than packing
// the unquiesced live world (the 35/35 false-positive source). The next tick
// retries; the post-stop final snapshot still covers a permanently-RCON-broken
// server.
func TestSnapshotTriggerRunningServerRconUnavailableRefusesQuiesceUnavailable(t *testing.T) {
	tr := &fakeTransfer{}
	scratch := t.TempDir()
	openErr := errors.New("dial tcp 127.0.0.1:25575: connect: connection refused")
	m := New(map[string]execution.ExecutionDriver{"container": &fakeDriver{}}, scratch, regionfsck.Checker{},
		func(context.Context, string, string, string) (execution.ServerControl, error) { return nil, openErr }).
		WithTransfer(tr)
	closeWithTest(t, m)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	seedWorkingSet(t, m, s1, healthyRegion())

	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger with RCON down = %+v, want transfer-failed (quiesce_unavailable)", res)
	}
	if !strings.Contains(res.ErrorMessage, "quiesce_unavailable") {
		t.Fatalf("error message = %q, want it to name quiesce_unavailable", res.ErrorMessage)
	}
	if len(tr.snapshots) != 0 {
		t.Fatalf("unquiesced world must not be packed; snapshots = %v", tr.snapshots)
	}
}
