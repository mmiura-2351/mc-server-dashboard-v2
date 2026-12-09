package instancemanager

import (
	"context"
	"errors"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/datatransfer"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/regionfsck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// fakeTransfer records hydrate/snapshot calls and returns a canned error. When
// seq is set, PackSnapshot appends a "pack" marker and UploadSnapshot appends an
// "upload" marker so a test can assert the ordering between the RCON save-off /
// save-on bracket (#694) and the split pack/upload phases (#1710).
type fakeTransfer struct {
	mu        sync.Mutex
	hydrated  []string // workingDir args
	snapshots []string
	packs     []string
	uploads   []string
	// snapshotHadWorkingSet records, per Snapshot call, whether the working dir
	// held a real working set at the moment the pack ran (issue #841): a graceful
	// stop must not GC the scratch before the post-stop final SnapshotTrigger packs
	// it, or the snapshot captures an empty/absent dir and is silently lost.
	snapshotHadWorkingSet []bool
	err                   error
	packErr               error
	uploadErr             error
	seq                   *[]string
	// gen is the store generation Hydrate/Snapshot report (issue #763); 0 by
	// default. The manager records it in the working set's generation marker.
	gen uint64
	// cancelDuringSnapshot, when set, is invoked at the start of Snapshot to model
	// the request context being cancelled mid-transfer; Snapshot then returns
	// context.Canceled. It proves the deferred save-on still runs (#694).
	cancelDuringSnapshot context.CancelFunc
	// snapshotBaseGenerations records, per Snapshot call, the base generation the
	// manager declared (issue #847): the store generation the set was hydrated from.
	snapshotBaseGenerations []uint64
	// snapshotWorkerIDs records, per Snapshot call, the worker id the manager
	// declared (issue #847 bug 3).
	snapshotWorkerIDs []string
	// blockUntilCtxDone, when set, makes Hydrate/Snapshot block until the passed
	// context is cancelled and then return ctx.Err(), modeling a stalled transfer
	// the per-transfer deadline (issue #874) must abort. gotCtxErr captures the
	// error the blocked transfer observed so a test can assert it was the deadline.
	blockUntilCtxDone bool
	gotCtxErr         error
	// stallPack, stallCleanup, stallUpload and stallSnapshot, when set, run at the
	// start of PackSnapshot, of the cleanup PackSnapshot returns, of UploadSnapshot and
	// of Snapshot, ignoring the context: a call stuck on storage the way a spool
	// create, an unlink or an upload's open can be (issue #3511). Set before use.
	stallPack, stallCleanup, stallUpload, stallSnapshot func()
	// duringUpload, when set, runs inside UploadSnapshot with the working dir the
	// preceding PackSnapshot was given — after the pack, before the caller's
	// post-upload tail (recordGenerationIfUnchanged -> sweepDisplaced). It models a
	// NEW stream's re-placement hydrate replacing the working dir while this (old,
	// dropped) stream's snapshot is still finishing that tail — the cross-stream window
	// issue #2284 closes for the marker stamp and issue #2291 for the displaced sweep.
	duringUpload func(workingDir string)
}

func (f *fakeTransfer) Hydrate(ctx context.Context, _, _, workingDir, _ string, _ func(uint64) []byte) (uint64, error) {
	f.mu.Lock()
	f.hydrated = append(f.hydrated, workingDir)
	block := f.blockUntilCtxDone
	f.mu.Unlock()
	if block {
		<-ctx.Done()
		f.mu.Lock()
		f.gotCtxErr = ctx.Err()
		f.mu.Unlock()
		return 0, ctx.Err()
	}
	return f.gen, f.err
}

func (f *fakeTransfer) PackSnapshot(_ context.Context, workingDir string) (string, func(), error) {
	if f.stallPack != nil {
		f.stallPack()
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.packs = append(f.packs, workingDir)
	if f.seq != nil {
		*f.seq = append(*f.seq, "pack")
	}
	if f.packErr != nil {
		return "", func() {}, f.packErr
	}
	return "/fake/spool.tar", func() {
		if f.stallCleanup != nil {
			f.stallCleanup()
		}
	}, nil
}

func (f *fakeTransfer) UploadSnapshot(ctx context.Context, _, _, _ string, baseGeneration uint64, workerID string) (uint64, error) {
	if f.stallUpload != nil {
		f.stallUpload()
	}
	f.mu.Lock()
	if f.blockUntilCtxDone {
		f.uploads = append(f.uploads, "upload")
		f.mu.Unlock()
		<-ctx.Done()
		f.mu.Lock()
		f.gotCtxErr = ctx.Err()
		f.mu.Unlock()
		return 0, ctx.Err()
	}
	f.uploads = append(f.uploads, "upload")
	f.snapshotBaseGenerations = append(f.snapshotBaseGenerations, baseGeneration)
	f.snapshotWorkerIDs = append(f.snapshotWorkerIDs, workerID)
	if f.seq != nil {
		*f.seq = append(*f.seq, "upload")
	}
	packedDir := ""
	if len(f.packs) > 0 {
		packedDir = f.packs[len(f.packs)-1]
	}
	cancel, uploadErr, duringUpload := f.cancelDuringSnapshot, f.uploadErr, f.duringUpload
	gen, err := f.gen, f.err
	// Unlocked explicitly rather than deferred so duringUpload runs OUTSIDE f.mu: the
	// hook does filesystem work and CI runs -race.
	f.mu.Unlock()

	if cancel != nil {
		cancel()
		return 0, context.Canceled
	}
	if uploadErr != nil {
		return 0, uploadErr
	}
	if duringUpload != nil {
		duringUpload(packedDir)
	}
	return gen, err
}

func (f *fakeTransfer) Snapshot(ctx context.Context, _, _, workingDir string, baseGeneration uint64, workerID string) (uint64, error) {
	if f.stallSnapshot != nil {
		f.stallSnapshot()
	}
	f.mu.Lock()
	if f.blockUntilCtxDone {
		f.snapshots = append(f.snapshots, workingDir)
		f.mu.Unlock()
		<-ctx.Done()
		f.mu.Lock()
		f.gotCtxErr = ctx.Err()
		f.mu.Unlock()
		return 0, ctx.Err()
	}
	defer f.mu.Unlock()
	f.snapshots = append(f.snapshots, workingDir)
	f.snapshotHadWorkingSet = append(f.snapshotHadWorkingSet, hasWorkingSet(workingDir))
	f.snapshotBaseGenerations = append(f.snapshotBaseGenerations, baseGeneration)
	f.snapshotWorkerIDs = append(f.snapshotWorkerIDs, workerID)
	if f.seq != nil {
		*f.seq = append(*f.seq, "transfer")
	}
	if f.cancelDuringSnapshot != nil {
		f.cancelDuringSnapshot()
		return 0, context.Canceled
	}
	return f.gen, f.err
}

// equalLines reports whether two RCON-line slices are element-wise equal.
func equalLines(got, want []string) bool {
	if len(got) != len(want) {
		return false
	}
	for i := range got {
		if got[i] != want[i] {
			return false
		}
	}
	return true
}

// containsLine reports whether line appears in lines.
func containsLine(lines []string, line string) bool {
	for _, l := range lines {
		if l == line {
			return true
		}
	}
	return false
}

func hydrateCmd() session.Command {
	return session.Command{
		CommandID: "h1", ServerID: s1, Kind: "HydrateTrigger",
		TransferURL: "https://api/working-set", TransferToken: "tok",
	}
}

func snapshotCmd() session.Command {
	return session.Command{
		CommandID: "p1", ServerID: s1, Kind: "SnapshotTrigger",
		TransferURL: "https://api/snapshot", TransferToken: "tok",
	}
}

func TestHydrateTriggerPullsIntoWorkingDir(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)

	res := m.Handle(context.Background(), hydrateCmd())
	if !res.Success {
		t.Fatalf("HydrateTrigger result = %+v, want success", res)
	}
	want := filepath.Join(m.scratchDir, s1)
	if len(tr.hydrated) != 1 || tr.hydrated[0] != want {
		t.Fatalf("hydrated = %v, want [%q]", tr.hydrated, want)
	}
}

// A hydrate names the Worker it is for (issue #4005): the API serves the working
// set only to the Worker the server is assigned to.
func TestHydrateSendsTheWorkerID(t *testing.T) {
	const worker = "22222222-2222-4222-8222-222222222222"
	got := make(chan string, 1)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got <- r.Header.Get("X-Worker-Id")
		w.WriteHeader(http.StatusNoContent)
	}))
	t.Cleanup(srv.Close)
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(datatransfer.New(srv.Client())).WithWorkerID(worker)
	hydrate := hydrateCmd()
	hydrate.TransferURL = srv.URL

	if res := m.Handle(context.Background(), hydrate); !res.Success {
		t.Fatalf("HydrateTrigger result = %+v, want success", res)
	}
	select {
	case id := <-got:
		if id != worker {
			t.Fatalf("X-Worker-Id = %q, want %q", id, worker)
		}
	default:
		t.Fatal("the hydrate never reached the data plane")
	}
}

func TestHydrateTriggerOnRunningServerIsInvalidState(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("start failed: %+v", res)
	}
	res := m.Handle(context.Background(), hydrateCmd())
	if res.Success || res.ErrorCode != session.CommandErrorInvalidState {
		t.Fatalf("HydrateTrigger on running server = %+v, want invalid-state failure", res)
	}
	if len(tr.hydrated) != 0 {
		t.Fatal("a running server must not be hydrated")
	}
}

func TestHydrateTriggerTransferFailureIsCoded(t *testing.T) {
	tr := &fakeTransfer{err: errors.New("boom")}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)

	res := m.Handle(context.Background(), hydrateCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("HydrateTrigger failure = %+v, want transfer-failed", res)
	}
}

// A hydrate over a working set known to be torn is refused before any transfer
// (issue #3204): the set may hold the only copy of the world, and a hydrate would
// park it at .displaced-<id> or, with that slot occupied, discard it. It is known
// torn either by a verdict an earlier check left, or by the check the hydrate runs
// itself once the set is at rest. Either way the transfer is never called, so the
// refusal covers a 200 (a published set or a JAR-only tar) and a 204 alike, the
// occupied slot is left byte-identical, and the working dir gains nothing but the
// verdict.
func TestHydrateRefusesATornWorkingSet(t *testing.T) {
	for _, tc := range []struct {
		name    string
		region  []byte
		verdict bool
	}{
		{name: "verdict present", region: healthyRegion(), verdict: true},
		{name: "tear found now", region: tornRegion()},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tr := &fakeTransfer{gen: 3}
			m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
			seedWorkingSet(t, m, s1, tc.region)
			dir := filepath.Join(m.scratchDir, s1)
			if tc.verdict {
				plantTornVerdict(t, dir)
			}
			seedDisplaced(t, m, s1)
			before := treeOf(t, m.scratchDir)

			res := m.Handle(context.Background(), hydrateCmd())

			if res.Success || res.ErrorCode != session.CommandErrorWorkingSetTorn {
				t.Fatalf("hydrate over a torn set = %+v, want working_set_torn", res)
			}
			if len(tr.hydrated) != 0 {
				t.Fatalf("transfer hydrated %v, want no transfer over a torn set", tr.hydrated)
			}
			if !tornVerdictOnDisk(t, dir) {
				t.Fatal("no torn verdict in the working dir after the refusal")
			}
			after := treeOf(t, m.scratchDir)
			delete(after, filepath.Join(s1, tornVerdictName))
			delete(before, filepath.Join(s1, tornVerdictName))
			if !maps.Equal(after, before) {
				t.Fatalf("scratch root after the refusal = %v, want %v and the verdict", after, before)
			}
		})
	}
}

func TestHydrateTriggerWithoutTransferClientFails(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil) // no WithTransfer
	res := m.Handle(context.Background(), hydrateCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("HydrateTrigger with no client = %+v, want transfer-failed", res)
	}
}

func TestSnapshotTriggerPacksWorkingDir(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	seedScratch(t, m, s1) // an at-rest working set; absent is refused (#1713)

	res := m.Handle(context.Background(), snapshotCmd())
	if !res.Success {
		t.Fatalf("SnapshotTrigger result = %+v, want success", res)
	}
	want := filepath.Join(m.scratchDir, s1)
	if len(tr.snapshots) != 1 || tr.snapshots[0] != want {
		t.Fatalf("snapshots = %v, want [%q]", tr.snapshots, want)
	}
}

func TestSnapshotTriggerTransferFailureIsCoded(t *testing.T) {
	tr := &fakeTransfer{err: errors.New("boom")}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	seedScratch(t, m, s1) // an at-rest working set; absent is refused (#1713)

	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger failure = %+v, want transfer-failed", res)
	}
}

// A stopped id's snapshot of a working set nested deeper than the member-name
// rule's depth is refused by the real pack, after the region check skipped the
// same tree, and the refusal carries MEMBER_NAME_REFUSED (issue #3342), as the
// hydrate's does (issue #3976). Nothing reaches the data plane.
func TestStoppedSnapshotOfAnOverDepthTreeIsMemberNameRefused(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("the refused snapshot reached the data plane: %s %s", r.Method, r.URL.Path)
		w.WriteHeader(http.StatusInternalServerError)
	}))
	t.Cleanup(srv.Close)
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(datatransfer.New(srv.Client()))
	root := seedScratch(t, m, s1)
	if err := os.MkdirAll(filepath.Join(root, strings.Repeat("d/", settleScanMaxDepth+1)), 0o750); err != nil {
		t.Fatal(err)
	}
	snapshot := snapshotCmd()
	snapshot.TransferURL = srv.URL

	res := m.Handle(context.Background(), snapshot)
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed ||
		res.TransferFailureReason != session.TransferFailureReasonMemberNameRefused {
		t.Fatalf("SnapshotTrigger = %+v, want TRANSFER_FAILED with MEMBER_NAME_REFUSED", res)
	}
}

// A stopped-id snapshot over a scratch that holds NO WORKING SET is refused before
// any pack or upload (issue #2813). The guard was a bare existence stat, so a
// scratch emptied in place — or one holding only the generation marker — passed it:
// the Worker packed nothing, the upload staged zero files, and the API's
// 400 empty_snapshot staging gate refused the transfer only after the full cycle,
// again on every scheduler tick, reporting a transfer failure that points away from
// the cause. The predicate is hasWorkingSet (CONTENT), deliberately not the launch
// guard's marker predicate (issue #2802): a marker-only dir boots a fresh world
// there — the 204 contract — but has nothing to capture here.
//
// SERVER_NOT_FOUND carrying the "working dir absent" phrase, the same refusal an
// absent dir earns (issue #1713): the API keys on the pair to read it as "nothing
// left to capture" (_WORKING_SET_ABSENT_MARKER, lifecycle.py; issue #2480).
func TestSnapshotTriggerRefusedWhenScratchHoldsNoWorkingSet(t *testing.T) {
	for _, tc := range []struct {
		name string
		seed func(t *testing.T, dir string)
	}{
		{
			name: "emptied in place",
			seed: func(*testing.T, string) {},
		},
		{
			name: "marker only",
			seed: func(t *testing.T, dir string) {
				t.Helper()
				if err := os.WriteFile(filepath.Join(dir, generationFile), []byte("7"), 0o640); err != nil {
					t.Fatal(err)
				}
			},
		},
		{
			name: "marker temp only",
			seed: func(t *testing.T, dir string) {
				t.Helper()
				if err := os.WriteFile(filepath.Join(dir, generationFile+"-123"), []byte("7"), 0o640); err != nil {
					t.Fatal(err)
				}
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tr := &fakeTransfer{}
			m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
			dir := filepath.Join(m.scratchDir, s1)
			if err := os.MkdirAll(dir, 0o750); err != nil {
				t.Fatal(err)
			}
			tc.seed(t, dir)

			res := m.Handle(context.Background(), snapshotCmd())

			if res.Success {
				t.Fatalf("SnapshotTrigger over a scratch holding no working set = %+v, want a refusal", res)
			}
			if res.ErrorCode != session.CommandErrorServerNotFound {
				t.Fatalf("ErrorCode = %v, want %v", res.ErrorCode, session.CommandErrorServerNotFound)
			}
			if !strings.Contains(res.ErrorMessage, "working dir absent") {
				t.Fatalf("refusal message = %q, want the API-pinned phrase %q", res.ErrorMessage, "working dir absent")
			}
			// The whole point of the guard: nothing packed and nothing uploaded. Both the
			// combined and the split entry points are asserted so a regression cannot route
			// around the check through either.
			if len(tr.snapshots) != 0 || len(tr.packs) != 0 || len(tr.uploads) != 0 {
				t.Fatalf("transfer calls = snapshots %v, packs %v, uploads %v; want none: the refusal must precede the pack",
					tr.snapshots, tr.packs, tr.uploads)
			}
			// The refusal must not GC what it refused over: removeScratch runs only after a
			// PUBLISHED snapshot, and eating a marker-only dir would destroy the held-claim
			// token the launch guard reads (issue #2802).
			if _, err := os.Stat(dir); err != nil {
				t.Fatalf("working dir stat err = %v, want the refusal to leave the scratch in place", err)
			}
			// The stopped path's reservation is released, so the corrective hydrate is not
			// refused BUSY behind this refusal (the leak shape of issue #1950).
			m.mu.Lock()
			_, leaked := m.reserved[s1]
			m.mu.Unlock()
			if leaked {
				t.Fatal("reserved[s1] leaked after the working-set refusal: the corrective hydrate would be refused BUSY")
			}
		})
	}
}

// The ACCEPT side of the same boundary, driven rather than asserted in prose (PR
// #2840 review): a scratch holding CONTENT but NO generation marker still packs.
// It is the shape that separates this guard's predicate from the launch guard's
// (issue #2802) in the other direction — a marker is the held-CLAIM token a launch
// needs, not what makes a world worth capturing — and until this test existed a
// predicate that also refused it left the whole worker package green, because every
// other stopped-id snapshot test seeds through seedScratch, which writes both the
// world file and the marker.
func TestSnapshotTriggerPacksContentWithoutGenerationMarker(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	dir := filepath.Join(m.scratchDir, s1)
	if err := os.MkdirAll(dir, 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "level.dat"), []byte("world"), 0o640); err != nil {
		t.Fatal(err)
	}

	res := m.Handle(context.Background(), snapshotCmd())

	if !res.Success {
		t.Fatalf("SnapshotTrigger over an unmarked world = %+v, want it packed: an unmarked set is still a world to publish", res)
	}
	if len(tr.snapshots) != 1 || tr.snapshots[0] != dir {
		t.Fatalf("snapshots = %v, want [%q]", tr.snapshots, dir)
	}
	// What the pack SAW, not just that it was called: an unmarked set declares base
	// generation 0, which leaves the publish-time staleness guard to compare against
	// the store's own value (issue #847).
	if len(tr.snapshotBaseGenerations) != 1 || tr.snapshotBaseGenerations[0] != 0 {
		t.Fatalf("base generations = %v, want [0]", tr.snapshotBaseGenerations)
	}
}

// An UNREADABLE stopped-id scratch must NOT take the benign working-set refusal (PR
// #2840 review). hasWorkingSet answers false when it cannot read the directory,
// which is the safe direction where it is used to ADVERTISE held sets — a set the
// Worker cannot prove it holds must not be advertised — and the wrong one for a
// DURABILITY decision: SERVER_NOT_FOUND plus the "working dir absent" phrase is
// exactly what makes StopServer._final_snapshot downgrade its data-loss ERROR to a
// benign-duplicate INFO (lifecycle.py), so an EACCES / EMFILE / EIO would report
// "nothing was lost" about a world that was never captured — the #841
// swallowed-failure shape. The one other site that had to make this call already
// made it the same way: datatransfer.displacedSlotHoldsWorkingSet returns the read
// error rather than reusing the swallow.
func TestSnapshotTriggerUnreadableScratchIsNotTheWorkingSetRefusal(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	dir := seedScratch(t, m, s1)
	if err := os.Chmod(dir, 0o000); err != nil {
		t.Fatal(err)
	}
	// Restored before t.TempDir()'s own cleanup, which was registered first and
	// therefore runs last (LIFO), so the scratch root can still be removed.
	t.Cleanup(func() { _ = os.Chmod(dir, 0o750) })

	res := m.Handle(context.Background(), snapshotCmd())

	if res.Success {
		t.Fatalf("SnapshotTrigger over an unreadable scratch = %+v, want a failure", res)
	}
	if res.ErrorCode == session.CommandErrorServerNotFound || strings.Contains(res.ErrorMessage, "working dir absent") {
		t.Fatalf("unreadable scratch answered the working-set refusal (%v, %q): the API reads that pair as "+
			"'nothing was lost' and would downgrade a real data loss to a benign INFO", res.ErrorCode, res.ErrorMessage)
	}
	if res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("ErrorCode = %v, want %v: a scratch we cannot read is a failed operation, not a precondition",
			res.ErrorCode, session.CommandErrorTransferFailed)
	}
	if len(tr.snapshots) != 0 {
		t.Fatalf("snapshots = %v, want none: the read failure must precede the pack", tr.snapshots)
	}
}

// A running-server snapshot brackets the working-dir copy with save-off →
// save-all → settle-wait → save-on (#694/#907): save-off disables auto-save so a
// region file cannot be captured torn mid-copy, a plain non-blocking save-all
// drives the world to disk (NOT the blocking "save-all flush", which parked the MC
// main thread and tripped the watchdog into crashing survival-main in production —
// issue #693), the settle-wait then blocks until the async save's region files stop
// changing so the fsck does not race in-flight writes (the #907 false positive),
// and save-on re-enables auto-save afterwards.
func TestSnapshotTriggerRunningServerBracketsCopyWithSaveOffOn(t *testing.T) {
	ctrl := &fakeControl{reply: "ok"}
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("SnapshotTrigger result = %+v, want success", res)
	}
	want := []string{"save-off", "save-all", "save-on"}
	if !equalLines(ctrl.lines, want) {
		t.Fatalf("rcon lines = %v, want %v", ctrl.lines, want)
	}
}

// save-off brackets the PACK only (issue #1710): save-on is restored immediately
// after the pack completes, before the upload begins. This narrows the window
// where auto-save is disabled to the minimum needed (reading the working dir).
func TestSnapshotTriggerRunningServerSaveOffBracketsTheTransfer(t *testing.T) {
	var seq []string
	ctrl := &fakeControl{reply: "ok", seq: &seq}
	tr := &fakeTransfer{seq: &seq}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("SnapshotTrigger result = %+v, want success", res)
	}
	want := []string{"save-off", "save-all", "pack", "save-on", "upload"}
	if !equalLines(seq, want) {
		t.Fatalf("operation order = %v, want %v", seq, want)
	}
}

// save-on MUST still run when the upload fails: the restore re-enables auto-save
// before the upload (issue #1710), so an upload error never leaves the server with
// auto-save disabled. The ordering is: save-off, save-all, pack, save-on, upload.
func TestSnapshotTriggerRunningServerSaveOnRunsOnTransferError(t *testing.T) {
	var seq []string
	ctrl := &fakeControl{reply: "ok", seq: &seq}
	tr := &fakeTransfer{seq: &seq, uploadErr: errors.New("boom")}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger = %+v, want transfer-failed", res)
	}
	want := []string{"save-off", "save-all", "pack", "save-on", "upload"}
	if !equalLines(seq, want) {
		t.Fatalf("operation order = %v, want %v (save-on must run before upload)", seq, want)
	}
}

// save-on MUST still run when the request context is already cancelled: the
// deferred restore runs on a context detached from the request's, so a
// cancelled/timed-out snapshot still re-enables auto-save rather than leaving the
// server unable to persist (#694).
func TestSnapshotTriggerRunningServerSaveOnRunsWhenContextCancelled(t *testing.T) {
	// failOnCancelled makes the RCON Execute fail on a dead context, so save-on can
	// only succeed if the restore runs on a live, detached context.
	ctrl := &fakeControl{reply: "ok", failOnCancelled: true}
	m := newManager(t, &fakeDriver{}, ctrl)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}

	ctx, cancel := context.WithCancel(context.Background())
	// The transfer cancels the request context mid-copy (a cancelled/timed-out
	// snapshot), after save-off has already disabled auto-save.
	m.WithTransfer(&fakeTransfer{cancelDuringSnapshot: cancel})

	res := m.Handle(ctx, snapshotCmd())
	if res.Success {
		t.Fatalf("SnapshotTrigger = %+v, want failure under cancelled context", res)
	}
	// save-on ran (it would have errored on the cancelled request context, so its
	// presence proves the restore used a live, detached context).
	if !containsLine(ctrl.lines, "save-on") {
		t.Fatalf("rcon lines = %v, want a save-on (restore must run on a detached context)", ctrl.lines)
	}
}

// When save-off fails the running world is NOT quiesced, so the periodic snapshot
// is refused fail-closed (quiesce_unavailable, #907) rather than packing the live
// world — that unquiesced pack is exactly what produced the 35/35 torn-read false
// positives. No upload happens. save-all is NOT attempted after a failed save-off:
// the real rcon client has already poisoned its connection, so it would be a
// guaranteed ErrConnBroken. The next tick retries. A save-on IS issued: a save-off
// written to the wire whose reply is lost may have been applied (issue #3485's
// policy, adopted for the snapshot in issue #3511), and save-on is idempotent.
func TestSnapshotTriggerRunningServerSaveOffFailureRefusesQuiesceUnavailable(t *testing.T) {
	ctrl := &fakeControl{err: errors.New("rcon: read length: EOF")}
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger result = %+v, want transfer-failed (quiesce_unavailable)", res)
	}
	if !strings.Contains(res.ErrorMessage, "quiesce_unavailable") {
		t.Fatalf("error message = %q, want it to name quiesce_unavailable", res.ErrorMessage)
	}
	if len(tr.snapshots) != 0 {
		t.Fatalf("unquiesced world must not be packed; snapshots = %v", tr.snapshots)
	}
	if containsLine(ctrl.lines, "save-all") {
		t.Fatalf("rcon lines = %v, want no save-all attempted after save-off failed", ctrl.lines)
	}
	if !containsLine(ctrl.lines, "save-on") {
		t.Fatalf("rcon lines = %v, want a save-on for the save-off that may have landed", ctrl.lines)
	}
}

// newManagerWithControls builds a Manager whose openControl hands out the given
// clients in order (the first dial returns ctrls[0], the next ctrls[1], ...), and
// the last for any further dial. It models the quiesce restore redialing a fresh
// RCON connection after the quiesce client's connection was poisoned (#907/#919).
func newManagerWithControls(t *testing.T, d execution.ExecutionDriver, ctrls ...*fakeControl) *Manager {
	t.Helper()
	scratch := t.TempDir()
	var i int
	m := New(map[string]execution.ExecutionDriver{"container": d}, scratch, regionfsck.Checker{},
		func(context.Context, string, string, string) (execution.ServerControl, error) {
			c := ctrls[i]
			if i < len(ctrls)-1 {
				i++
			}
			return c, nil
		})
	m.settlePollInterval = 0
	m.fsckRetryDelay = 0
	m.WithGenerationKey(testGenerationKey)
	closeWithTest(t, m)
	return m
}

// When save-off succeeds but save-all fails on a running server, the world is NOT
// quiesced, so the periodic snapshot is refused quiesce_unavailable (#907) — the
// partial-quiesce path bug 2 lives on. The failed save-all poisons the quiesce RCON
// connection (the real client marks it broken on any Execute error), so a save-on on
// the SAME client returns ErrConnBroken instantly and auto-save would be left OFF.
// The restore must therefore redial a fresh connection and re-issue save-on — the
// #694 guarantee that save-on is delivered on every exit path. No upload happens.
func TestSnapshotTriggerRunningServerSaveAllFailureRefusesButRestoresSaveOnViaRedial(t *testing.T) {
	// The quiesce client: save-off succeeds, save-all fails and poisons the
	// connection, so its later save-on returns ErrConnBroken.
	quiesce := &fakeControl{reply: "ok", poison: true, failLines: map[string]error{
		"save-all": errors.New("rcon: read length: EOF"),
	}}
	// The redial client: a fresh connection on which save-on succeeds.
	fresh := &fakeControl{reply: "ok"}
	tr := &fakeTransfer{}
	m := newManagerWithControls(t, &fakeDriver{}, quiesce, fresh).WithTransfer(tr)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger result = %+v, want transfer-failed (quiesce_unavailable)", res)
	}
	if !strings.Contains(res.ErrorMessage, "quiesce_unavailable") {
		t.Fatalf("error message = %q, want it to name quiesce_unavailable", res.ErrorMessage)
	}
	if len(tr.snapshots) != 0 {
		t.Fatalf("unquiesced world must not be packed; snapshots = %v", tr.snapshots)
	}
	// save-off and save-all were attempted on the quiesce client; its poisoned
	// save-on is not recorded (ErrConnBroken short-circuits before append).
	if !containsLine(quiesce.lines, "save-off") || !containsLine(quiesce.lines, "save-all") {
		t.Fatalf("quiesce rcon lines = %v, want save-off and save-all", quiesce.lines)
	}
	// save-on was delivered on the redialed fresh connection: auto-save is restored
	// despite the poisoned quiesce connection (#694).
	if !containsLine(fresh.lines, "save-on") {
		t.Fatalf("redial rcon lines = %v, want save-on (restore must survive a poisoned connection)", fresh.lines)
	}
}

// When the async save never settles (the working set's region files keep changing
// past the settle budget), the running snapshot is refused quiesce_unavailable
// (#907) rather than packing a world still being written, and the deferred restore
// still runs save-on so auto-save is re-enabled. The next tick retries.
func TestSnapshotTriggerRunningServerSettleTimeoutRefusesAndRestores(t *testing.T) {
	ctrl := &fakeControl{reply: "ok"}
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)
	m.settleBudget = 30 * time.Millisecond
	m.settlePollInterval = 1 * time.Millisecond
	// Inject a scanner whose region state changes on EVERY scan (the size strictly
	// grows), so no two consecutive scans ever match and the settle-wait is forced to
	// hit its budget. Deterministic — no filesystem race.
	var calls int
	m.scanRegion = func(string) (regionState, error) {
		calls++
		return regionState{"r.0.0.mca": {modTime: time.Unix(0, 0), size: int64(calls)}}, nil
	}

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}

	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger result = %+v, want transfer-failed (settle timeout)", res)
	}
	if !strings.Contains(res.ErrorMessage, "quiesce_unavailable") {
		t.Fatalf("error message = %q, want it to name quiesce_unavailable", res.ErrorMessage)
	}
	if len(tr.snapshots) != 0 {
		t.Fatalf("unsettled world must not be packed; snapshots = %v", tr.snapshots)
	}
	// The restore still re-enabled auto-save despite the refusal (save-off succeeded).
	if !containsLine(ctrl.lines, "save-on") {
		t.Fatalf("rcon lines = %v, want save-on after a settle-timeout refusal", ctrl.lines)
	}
}

// A snapshot upload that exceeds the per-transfer deadline (issue #874) is
// aborted Worker-side: SetTransferDeadline bounds the transfer's context, so a
// stalled upload returns a deadline error rather than hanging the lane forever
// (the unbounded-upload case #869 recovers from API-side).
func TestSnapshotTriggerUploadExceedingDeadlineAborts(t *testing.T) {
	tr := &fakeTransfer{blockUntilCtxDone: true}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	m.SetTransferDeadline(20 * time.Millisecond)
	seedScratch(t, m, s1) // an at-rest working set; absent is refused (#1713)
	exited := awaitSnapshotReleased(m)

	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger over deadline = %+v, want transfer-failed", res)
	}
	// The command answers at its deadline (issue #3511); the transfer reports what
	// it saw once the body has exited.
	awaitEnter(t, exited)
	tr.mu.Lock()
	gotErr := tr.gotCtxErr
	tr.mu.Unlock()
	if !errors.Is(gotErr, context.DeadlineExceeded) {
		t.Fatalf("transfer ctx err = %v, want context.DeadlineExceeded", gotErr)
	}
}

// A hydrate download is bounded symmetrically (issue #874): the same
// per-transfer deadline aborts a stalled download.
func TestHydrateTriggerDownloadExceedingDeadlineAborts(t *testing.T) {
	tr := &fakeTransfer{blockUntilCtxDone: true}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	m.SetTransferDeadline(20 * time.Millisecond)

	res := m.Handle(context.Background(), hydrateCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("HydrateTrigger over deadline = %+v, want transfer-failed", res)
	}
	tr.mu.Lock()
	gotErr := tr.gotCtxErr
	tr.mu.Unlock()
	if !errors.Is(gotErr, context.DeadlineExceeded) {
		t.Fatalf("transfer ctx err = %v, want context.DeadlineExceeded", gotErr)
	}
}

// With no transfer deadline set (an older API that omits the RegisterAck field,
// or before the first ack), a transfer runs unbounded — the prior behavior. The
// blocked transfer only returns when the request context itself is cancelled.
func TestSnapshotTriggerWithoutDeadlineRunsUnbounded(t *testing.T) {
	tr := &fakeTransfer{blockUntilCtxDone: true}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	seedScratch(t, m, s1) // an at-rest working set; absent is refused (#1713)
	// No SetTransferDeadline call: the bound is 0 (unbounded).
	exited := awaitSnapshotReleased(m)

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan session.CommandResult, 1)
	go func() { done <- m.Handle(ctx, snapshotCmd()) }()

	// The transfer must still be blocked (no deadline fired); cancelling the
	// request context is the only thing that releases it.
	select {
	case res := <-done:
		t.Fatalf("snapshot returned %+v before the request context was cancelled; deadline must be unbounded", res)
	case <-time.After(50 * time.Millisecond):
	}
	cancel()
	res := <-done
	if res.Success {
		t.Fatalf("snapshot = %+v, want failure after request cancel", res)
	}
	awaitEnter(t, exited)
	tr.mu.Lock()
	gotErr := tr.gotCtxErr
	tr.mu.Unlock()
	if !errors.Is(gotErr, context.Canceled) {
		t.Fatalf("transfer ctx err = %v, want context.Canceled (request cancel, not a deadline)", gotErr)
	}
}

// An upload failure must not prevent save-on from running: save-on is issued
// BEFORE the upload begins (issue #1710), so save-on is always present in the
// sequence regardless of upload outcome.
func TestSnapshotTriggerUploadFailureSaveOnAlreadyRestored(t *testing.T) {
	var seq []string
	ctrl := &fakeControl{reply: "ok", seq: &seq}
	tr := &fakeTransfer{seq: &seq, uploadErr: errors.New("upload boom")}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger = %+v, want transfer-failed", res)
	}
	// save-on must precede upload in the sequence.
	saveOnIdx := -1
	uploadIdx := -1
	for i, s := range seq {
		if s == "save-on" {
			saveOnIdx = i
		}
		if s == "upload" {
			uploadIdx = i
		}
	}
	if saveOnIdx < 0 {
		t.Fatalf("sequence = %v, want save-on present", seq)
	}
	if uploadIdx < 0 {
		t.Fatalf("sequence = %v, want upload present", seq)
	}
	if saveOnIdx >= uploadIdx {
		t.Fatalf("sequence = %v, save-on (idx %d) must precede upload (idx %d)", seq, saveOnIdx, uploadIdx)
	}
}

// A pack failure must restore save-on and skip the upload entirely (issue #1710).
func TestSnapshotTriggerPackFailureRestoresSaveOnAndSkipsUpload(t *testing.T) {
	var seq []string
	ctrl := &fakeControl{reply: "ok", seq: &seq}
	tr := &fakeTransfer{seq: &seq, packErr: errors.New("pack boom")}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)

	seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}
	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
		t.Fatalf("SnapshotTrigger = %+v, want transfer-failed", res)
	}
	if !containsLine(seq, "save-on") {
		t.Fatalf("sequence = %v, want save-on present after pack failure", seq)
	}
	if len(tr.uploads) != 0 {
		t.Fatalf("uploads = %d, want 0 (upload must be skipped on pack failure)", len(tr.uploads))
	}
}
