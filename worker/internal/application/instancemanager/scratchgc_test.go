package instancemanager

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/datatransfer"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/regionfsck"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/scratchformat"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// seedScratch creates a non-empty scratch working dir for serverID so a test can
// assert whether a stop/restart removed or retained it. It mirrors what a real
// hydrate/run leaves behind (at least one file under scratchDir/<id>), which
// includes the GENERATION MARKER: a 200 hydrate embeds it in
// the tree before the swap-in and a 204 stamps it as its only write,
// so a marker-less dir is not a state any hydrate leaves — and it is the exact
// state launchReserved's guard refuses. The content is the signed 0 a 204 hydrate
// stamps: readGeneration answers 0 for it, as for an unmarked dir (an
// unknown/never-hydrated set), and no reader warns about it.
func seedScratch(t *testing.T, m *Manager, serverID string) string {
	t.Helper()
	dir := filepath.Join(m.scratchDir, serverID)
	if err := os.MkdirAll(dir, 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "level.dat"), []byte("world"), 0o640); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, generationFile), testGenerationKey.seal(markerServerID(dir), 0), 0o640); err != nil {
		t.Fatal(err)
	}
	return dir
}

// A confirmed StopServer is an AUTHORITATIVE stop. The Worker must NOT GC the
// local working set on the stop itself: the API sends the final SnapshotTrigger
// for FR-DATA-7 only AFTER the stop's CommandResult (StopServer.__call__,
// lifecycle.py), so a stop-time GC would leave that snapshot nothing to pack
// and lose the world progressed since the last periodic snapshot. The scratch
// is GC'd only AFTER the post-stop final snapshot publishes
// (TestStoppedSnapshotRemovesScratchAfterPublish).
func TestStopRetainsScratchForFinalSnapshot(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	dir := seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())

	res := m.Handle(context.Background(), session.Command{CommandID: "stop", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("stop = %+v, want success", res)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("scratch dir removed by the stop itself (the post-stop final snapshot would pack an empty dir, issue #841): %v", err)
	}
}

// The API drives a graceful stop, then sends the final SnapshotTrigger for the
// same (now stopped, still assigned) id. The working set must still be present
// when that snapshot packs it, or the world progressed since the last periodic
// snapshot is silently lost.
func TestStopThenFinalSnapshotPacksWorkingSet(t *testing.T) {
	tr := &fakeTransfer{}
	d := &fakeDriver{}
	m := newManager(t, d, nil).WithTransfer(tr)
	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())

	if res := m.Handle(context.Background(), session.Command{CommandID: "stop", ServerID: s1, Kind: "StopServer"}); !res.Success {
		t.Fatalf("stop = %+v, want success", res)
	}
	// API ordering: final SnapshotTrigger AFTER the stop CommandResult.
	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("post-stop final snapshot = %+v, want success", res)
	}
	if len(tr.snapshotHadWorkingSet) != 1 || !tr.snapshotHadWorkingSet[0] {
		t.Fatalf("post-stop final snapshot packed an empty/absent working dir (world silently lost, issue #841): hadWorkingSet=%v", tr.snapshotHadWorkingSet)
	}
}

// A stopped server's scratch IS reclaimed, so scratch does not accumulate, but
// AFTER the post-stop final snapshot has published it — not before. Once the
// stopped-id snapshot succeeds the working set is captured authoritatively, so the
// local copy is safe to GC.
func TestStoppedSnapshotRemovesScratchAfterPublish(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	dir := seedScratch(t, m, s1) // stopped id: no running instance

	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("stopped-id snapshot = %+v, want success", res)
	}
	if len(tr.snapshotHadWorkingSet) != 1 || !tr.snapshotHadWorkingSet[0] {
		t.Fatalf("snapshot did not see the working set before GC: %v", tr.snapshotHadWorkingSet)
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("scratch dir not reclaimed after a successful stopped-id snapshot (breaks #762): stat err = %v", err)
	}
}

// A duplicate stopped-id SnapshotTrigger arriving AFTER the scratch was GC'd —
// the final snapshot published, removeScratch ran, but the CommandResult was lost
// on a dropped stream so the API re-dispatched — must be refused WITHOUT a
// transfer. Packing the absent dir would upload an empty tar declaring no base
// generation (readGeneration(absent) is 0, so the header is omitted), leaving the
// API-side empty-staging refusal as the only defense. The
// refusal is SERVER_NOT_FOUND, not TRANSFER_FAILED: no working set is held for
// the id, and no retry can succeed without a hydrate — a terminal condition, not
// a transient transfer failure.
func TestStoppedSnapshotAbsentWorkingDirRefusedWithoutTransfer(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	seedScratch(t, m, s1) // stopped id: no running instance

	// The first final snapshot publishes and GCs the scratch.
	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("first stopped-id snapshot = %+v, want success", res)
	}
	// The duplicate re-dispatch finds the working dir absent and must refuse.
	res := m.Handle(context.Background(), snapshotCmd())
	if res.Success || res.ErrorCode != session.CommandErrorServerNotFound {
		t.Fatalf("duplicate stopped-id snapshot after GC = %+v, want server-not-found refusal", res)
	}
	// The phrase is load-bearing: the API's final-snapshot path
	// matches it (with the SERVER_NOT_FOUND code) to downgrade this refusal from
	// its data-loss ERROR to a benign-duplicate INFO — _WORKING_SET_ABSENT_MARKER
	// in api/src/mc_server_dashboard_api/servers/application/lifecycle.py. A
	// reword here silently re-arms the false alarm unless done together.
	if !strings.Contains(res.ErrorMessage, "working dir absent") {
		t.Fatalf("refusal message = %q, want the API-pinned phrase \"working dir absent\"", res.ErrorMessage)
	}
	if len(tr.snapshots) != 1 {
		t.Fatalf("the duplicate must not pack/upload the absent dir; snapshots = %v", tr.snapshots)
	}
}

// interruptScratchRemoval publishes a stop's final snapshot of s1's working set and
// stops the scratch removal that follows it part-way, as a Worker death does: the
// removal deletes world/ from the tree it is handed and nothing more. The set holds
// content besides world/, so what is left still reads as a working set wherever it is.
func interruptScratchRemoval(t *testing.T, m *Manager) {
	t.Helper()
	dir := filepath.Join(m.scratchDir, s1)
	seedHydrateShapedTree(t, dir, 7)
	if err := os.WriteFile(filepath.Join(dir, "server.properties"), []byte("motd=x\n"), 0o640); err != nil {
		t.Fatal(err)
	}
	restore := removeScratchTree
	removeScratchTree = func(tree string) error { return os.RemoveAll(filepath.Join(tree, "world")) }
	t.Cleanup(func() { removeScratchTree = restore })
	if res := m.Handle(context.Background(), finalSnapshotCmd()); !res.Success {
		t.Fatalf("final snapshot = %+v, want success", res)
	}
}

// A Worker that dies part-way through removing a stopped server's scratch comes back,
// and the API, which never got the final snapshot's answer, sends it again. What the
// removal left is part of a world the store already holds whole, so the repeat must not
// pack it: an upload of it would replace that world. It is refused as a repeat after a
// finished removal is.
func TestRepeatedFinalSnapshotAfterAnInterruptedScratchRemovalIsRefused(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	interruptScratchRemoval(t, m)

	restarted := New(map[string]execution.ExecutionDriver{"container": &fakeDriver{}}, m.scratchDir,
		regionfsck.Checker{}, nil).WithGenerationKey(testGenerationKey).WithTransfer(tr)
	closeWithTest(t, restarted)
	res := restarted.Handle(context.Background(), finalSnapshotCmd())

	if res.Success || res.ErrorCode != session.CommandErrorServerNotFound ||
		!strings.Contains(res.ErrorMessage, "working dir absent") {
		t.Fatalf("repeated final snapshot after an interrupted scratch removal = %+v, "+
			"want the working_set_absent refusal", res)
	}
	if n := packCount(tr); n != 1 {
		t.Fatalf("packs = %d, want 1: the repeat packed what the interrupted removal left, "+
			"and publishing it would replace the whole world in the store", n)
	}
}

// A FAILED stopped-id snapshot must RETAIN the scratch: the working set was not
// captured, so GC-ing it would lose the world.
func TestStoppedSnapshotFailureRetainsScratch(t *testing.T) {
	tr := &fakeTransfer{err: errors.New("boom")}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	dir := seedScratch(t, m, s1)

	if res := m.Handle(context.Background(), snapshotCmd()); res.Success {
		t.Fatalf("snapshot = %+v, want failure", res)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("scratch dir removed after a FAILED snapshot (world would be lost, issue #841): %v", err)
	}
}

// The API answers a published snapshot with 204 alone, and no URL it hands the
// Worker redirects. A page that something in front of it serves with 200, directly
// or at the end of a redirect, is no publish: the final snapshot fails, with the
// real transfer client, and keeps the scratch, the only copy of the world.
func TestFinalSnapshotAnsweredByAPageKeepsTheScratch(t *testing.T) {
	for _, tc := range []struct {
		name string
		edge func(t *testing.T) http.HandlerFunc
	}{
		{"200", func(*testing.T) http.HandlerFunc {
			return func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				_, _ = io.WriteString(w, "<html>Back soon</html>")
			}
		}},
		{"redirect to a 200 page", func(t *testing.T) http.HandlerFunc {
			return func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/login" {
					t.Error("the snapshot followed the redirect")
					_, _ = io.WriteString(w, "<html>Sign in</html>")
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				http.Redirect(w, r, "/login", http.StatusFound)
			}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(tc.edge(t))
			t.Cleanup(srv.Close)
			m := newManager(t, &fakeDriver{}, nil).WithTransfer(datatransfer.New(srv.Client()))
			dir := seedScratch(t, m, s1)
			snapshot := finalSnapshotCmd()
			snapshot.TransferURL = srv.URL + "/snapshot"

			res := m.Handle(context.Background(), snapshot)
			if res.Success || res.ErrorCode != session.CommandErrorTransferFailed {
				t.Errorf("final snapshot = %+v, want TRANSFER_FAILED", res)
			}
			if _, err := os.Stat(filepath.Join(dir, "level.dat")); err != nil {
				t.Fatalf("the scratch is gone after a final snapshot the API never published: %v", err)
			}
		})
	}
}

// A RUNNING-id snapshot (the periodic FR-DATA-7 path) must NOT GC the scratch:
// the server is live and still owns its working set. Only the stopped-id snapshot
// — the post-stop final capture — reclaims it.
func TestRunningSnapshotRetainsScratch(t *testing.T) {
	tr := &fakeTransfer{}
	ctrl := &fakeControl{reply: "ok"}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)
	dir := seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())

	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("running-id snapshot = %+v, want success", res)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("scratch dir removed after a running-server snapshot: %v", err)
	}
}

// A crash mid-hydrate (datatransfer.unpackAndSwap) leaves
// .hydrate-<id>-* temp/trash siblings in the scratch root. The next start's
// leftover sweep only clears them if the id is re-placed onto this Worker, so the
// authoritative reclamation (server delete / re-placed elsewhere) must sweep this
// id's siblings too — otherwise the world-sized orphan leaks permanently. That
// reclamation runs on the stopped-id final snapshot, not on
// the stop itself: the scratch dir and this id's leftovers are reclaimed together.
func TestFinalSnapshotSweepsHydrateLeftovers(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	dir := seedScratch(t, m, s1) // stopped id: no running instance

	// A leftover temp/trash sibling for s1 from a crashed hydrate.
	leftover := filepath.Join(m.scratchDir, ".hydrate-"+s1+"-stale")
	if err := os.MkdirAll(leftover, 0o750); err != nil {
		t.Fatal(err)
	}
	// Another server's leftover must NOT be touched (exact-prefix match for s1 only).
	otherLeftover := filepath.Join(m.scratchDir, ".hydrate-"+s2+"-stale")
	if err := os.MkdirAll(otherLeftover, 0o750); err != nil {
		t.Fatal(err)
	}

	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("stopped-id snapshot = %+v, want success", res)
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("scratch dir not reclaimed after a successful stopped-id snapshot (breaks #762): stat err = %v", err)
	}
	if _, err := os.Stat(leftover); !os.IsNotExist(err) {
		t.Fatalf("s1 hydrate leftover still present after the final snapshot: stat err = %v", err)
	}
	if _, err := os.Stat(otherLeftover); err != nil {
		t.Fatalf("another server's hydrate leftover was swept (must match s1's prefix only): %v", err)
	}
}

// The hydrate leftovers go BEFORE the scratch dir, and the order is the whole point
// — the same hazard as on the deleted-server reclaim.
// <scratch>/<id> is what keeps the id advertised: both held-set scans skip
// .hydrate-<id>-* (isReservedScratchName), so the instant that dir goes the id leaves
// held_servers and no PER-ID pass is ever offered it again. A server deleted or
// re-placed elsewhere never gets another stopped-id snapshot, the API stops deriving the
// id into unknown_held_server_ids, and datatransfer's own sweep runs only if the server
// is re-placed onto this Worker. Sweeping AFTER the removal would therefore turn every
// interruption in that window into a world-sized tree that only a Worker BOOT reclaims
// (ReclaimHydrateLeftovers) — the backstop, not the plan.
//
// This path is MORE exposed than the deleted-server reclaim, not less. It runs on a
// session command lane, which shutdown abandons without waiting at all (Runner.serve
// joins no lane), so an ordinary SIGTERM reaches the window that a crash reaches on
// the reclaim path — which Close does join.
func TestStoppedIDGCSweepsHydrateLeftoversBeforeTheScratchDirGoes(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	dir := seedScratch(t, m, s1)
	leftover := filepath.Join(m.scratchDir, ".hydrate-"+s1+"-stale")
	if err := os.MkdirAll(leftover, 0o750); err != nil {
		t.Fatal(err)
	}

	// The rename seam IS the instant after which no per-id pass is ever offered this id
	// again, so it is where the leftover has to be gone already. The reclaim path pins
	// the same ordering on the log record its own removal emits; this one emits none on
	// its success path, so the seam stands in for that record.
	renamed := false
	restore := renameScratchTree
	renameScratchTree = func(from, to string) error {
		renamed = true
		if _, err := os.Stat(leftover); !os.IsNotExist(err) {
			t.Errorf("the s1 hydrate leftover was still there when the scratch dir was renamed away "+
				"(stat err = %v): an interruption in that window strands a world-sized tree no "+
				"per-id pass can reach again (issue #3167)", err)
		}
		return restore(from, to)
	}
	t.Cleanup(func() { renameScratchTree = restore })

	m.removeScratch(s1)

	if !renamed {
		t.Fatal("removeScratch did not rename the scratch dir away through the seam this test " +
			"observes the order through; the ordering is no longer pinned")
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("scratch dir not reclaimed after the final snapshot: stat err = %v", err)
	}
	if _, err := os.Stat(leftover); !os.IsNotExist(err) {
		t.Fatalf("s1 hydrate leftover not reclaimed: stat err = %v", err)
	}
}

// sweepHydrateLeftovers removes only the .hydrate-<id>-* siblings for the given id,
// leaving the server's own scratch dir and unrelated entries untouched.
func TestSweepHydrateLeftovers(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)

	staleA := filepath.Join(m.scratchDir, ".hydrate-"+s1+"-stale")
	staleB := filepath.Join(m.scratchDir, ".hydrate-"+s1+"-other")
	if err := os.MkdirAll(staleA, 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(staleB, 0o750); err != nil {
		t.Fatal(err)
	}
	keep := seedScratch(t, m, s1) // the live working dir, must be retained
	otherID := filepath.Join(m.scratchDir, ".hydrate-"+s1+"1-stale")
	if err := os.MkdirAll(otherID, 0o750); err != nil {
		t.Fatal(err)
	}

	m.sweepHydrateLeftovers(s1)

	for _, p := range []string{staleA, staleB} {
		if _, err := os.Stat(p); !os.IsNotExist(err) {
			t.Fatalf("leftover %s not removed: stat err = %v", p, err)
		}
	}
	if _, err := os.Stat(keep); err != nil {
		t.Fatalf("live scratch dir wrongly removed: %v", err)
	}
	if _, err := os.Stat(otherID); err != nil {
		t.Fatalf("different-id leftover (.hydrate-s11-) wrongly removed by s1 sweep: %v", err)
	}
}

// A RestartServer is a TRANSIENT restart: the API's RestartServer keeps the
// assignment (desired stays running) and the same Worker keeps its live working
// set so the held-set hydrate skip still applies on the next start. The Worker must
// RETAIN the scratch: it is the working set the restarted server runs on.
func TestRestartRetainsScratch(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	dir := seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())

	res := m.Handle(context.Background(), session.Command{CommandID: "restart", ServerID: s1, Kind: "RestartServer"})
	if !res.Success {
		t.Fatalf("restart = %+v, want success", res)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("scratch dir removed by a transient restart (breaks #698 hydrate-skip): %v", err)
	}
}

// A failed-stop orphan may still be alive (the driver could not confirm
// termination): the lingering process can still write the working
// set, so a failed StopServer must RETAIN the scratch. GC only on a CONFIRMED
// stop.
func TestFailedStopRetainsScratch(t *testing.T) {
	d := &orphanDriver{stopAfter: 1} // first Stop fails, leaving an orphan
	m := newManager(t, d, nil)
	dir := seedScratch(t, m, s1) // before the start: launchReserved refuses a marker-less dir
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("seed running instance: %+v", res)
	}

	res := m.Handle(context.Background(), session.Command{CommandID: "stop", ServerID: s1, Kind: "StopServer"})
	if res.Success {
		t.Fatalf("first stop = %+v, want failure (driver could not confirm termination)", res)
	}
	// The failure must be the ORPHAN one, not a short-circuit. A stop that never
	// reached the driver refuses with SERVER_NOT_FOUND before attemptStop runs, and
	// the retention assertion below then holds vacuously.
	if res.ErrorCode != session.CommandErrorInternal {
		t.Fatalf("first stop = %+v, want the unconfirmed-termination failure (INTERNAL); "+
			"a SERVER_NOT_FOUND here means no instance was registered and the orphan path never ran", res)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("scratch dir removed on a failed stop (the orphan may still be writing it): %v", err)
	}
}

// seedDisplaced creates a .displaced-<id> tree, as a prior hydrate would have left
// when it moved a retained-for-recovery scratch aside. Returns the path
// so a test can assert whether a snapshot reclaimed it.
func seedDisplaced(t *testing.T, m *Manager, serverID string) string {
	t.Helper()
	dir := filepath.Join(m.scratchDir, ".displaced-"+serverID)
	if err := os.MkdirAll(dir, 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "level.dat"), []byte("recoverable"), 0o640); err != nil {
		t.Fatal(err)
	}
	return dir
}

// A successful STOPPED-id snapshot reclaims the .displaced-<id> recovery tree a
// prior hydrate kept aside, alongside the scratch. The success does not prove the
// store holds that tree's world; the sweep compares nothing (STORAGE.md Section 4.6).
func TestStoppedSnapshotGCsDisplacedTree(t *testing.T) {
	tr := &fakeTransfer{}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	seedScratch(t, m, s1) // stopped id: no running instance
	displaced := seedDisplaced(t, m, s1)

	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("stopped-id snapshot = %+v, want success", res)
	}
	if _, err := os.Stat(displaced); !os.IsNotExist(err) {
		t.Fatalf("displaced tree not reclaimed after a successful stopped-id snapshot (issue #906): stat err = %v", err)
	}
}

// A successful RUNNING-id snapshot GCs .displaced-<id> too, without proving the
// store holds that tree's world. The live scratch dir itself is retained — the
// server still owns it.
func TestRunningSnapshotGCsDisplacedTree(t *testing.T) {
	tr := &fakeTransfer{}
	ctrl := &fakeControl{reply: "ok"}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)
	dir := seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())
	displaced := seedDisplaced(t, m, s1)

	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("running-id snapshot = %+v, want success", res)
	}
	if _, err := os.Stat(displaced); !os.IsNotExist(err) {
		t.Fatalf("displaced tree not reclaimed after a successful running-id snapshot (issue #906): stat err = %v", err)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("live scratch dir wrongly removed by a running-server snapshot: %v", err)
	}
}

// The sweep in the post-upload tail is gated on the same working-dir identity pin as
// the marker stamp beside it. With
// the working dir replaced mid-upload by a concurrent stream's hydrate, the tree at
// .displaced-<id> is that hydrate's recovery copy — the world as it stood before the
// swap, which this snapshot never published — so removing it would spend a copy this
// success does not supersede. The sweep is skipped instead, and the leaked tree is
// reclaimed by the next successful snapshot for the id (the displaced tree's
// GC-on-success contract). The publish itself still succeeds: only the GC is declined.
func TestRunningSnapshotSkipsDisplacedSweepWhenWorkingDirReplaced(t *testing.T) {
	tr := &fakeTransfer{gen: 12}
	ctrl := &fakeControl{reply: "ok"}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)
	seedScratch(t, m, s1)
	_ = m.Handle(context.Background(), startCmd())
	tr.duringUpload = func(workingDir string) { replaceWorkingDirLikeHydrate(t, workingDir, 7) }

	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("running-id snapshot = %+v, want success (the publish succeeded; only the sweep is skipped)", res)
	}

	// seedScratch wrote this content, and replaceWorkingDirLikeHydrate renamed that very
	// directory to .displaced-s1 — so reading it back proves the surviving tree is the
	// racing hydrate's recovery copy and not some other leftover.
	got, err := os.ReadFile(filepath.Join(m.scratchDir, ".displaced-"+s1, "level.dat"))
	if err != nil {
		t.Fatalf("displaced recovery tree removed by a snapshot of a working dir it no longer "+
			"packed: the sweep is not gated on the identity pin (issue #2291): %v", err)
	}
	if string(got) != "world" {
		t.Fatalf("displaced tree content = %q, want %q (the interleaving did not happen, "+
			"so this test proves nothing)", got, "world")
	}
}

// A hydrate that lands WHILE a successful snapshot's sweep is still removing the
// displaced tree must find the slot empty, never the half-deleted tree.
// The removal is a traversal that takes seconds for a world-sized tree, and the
// hydrate's oldest-wins check (datatransfer.displacedSlotHoldsWorkingSet, the same
// "holds a working set" test as hasWorkingSet) reads the slot BY NAME: a tree still
// being traversed there reads as an occupied slot, so the hydrate retains it — while
// the traversal finishes deleting it — and drops the live set it displaces. The
// identity pin on the sweep does not cover this: the working dir is still
// the packed tree when the sweep starts, and it is the HYDRATE that misreads the slot.
//
// The removal seam lands a racing hydrate part-way through the traversal, the one
// interleaving the sweep has to hold for, rather than racing for it.
func TestHydrateDuringDisplacedSweepFindsTheSlotEmpty(t *testing.T) {
	tr := &fakeTransfer{}
	ctrl := &fakeControl{reply: "ok"}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr)
	live := seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("start = %+v, want success", res)
	}
	slot := seedDisplaced(t, m, s1)
	// A second entry, so removing one of them models a traversal already under way
	// with the rest of the world still on disk.
	if err := os.MkdirAll(filepath.Join(slot, "world", "region"), 0o750); err != nil {
		t.Fatal(err)
	}

	var interleaved, droppedLive bool
	restore := removeDisplacedTree
	removeDisplacedTree = func(path string) error {
		interleaved = true
		if err := os.Remove(filepath.Join(path, "level.dat")); err != nil {
			t.Fatalf("model the traversal's first unlink: %v", err)
		}
		// The racing hydrate's slot decision lands here, mid-traversal.
		if hasWorkingSet(slot) {
			droppedLive = true // oldest-wins: retain the slot, discard the live set
		} else {
			replaceWorkingDirLikeHydrate(t, live, 7) // ordinary displace: park the live set in the slot
		}
		return restore(path)
	}
	t.Cleanup(func() { removeDisplacedTree = restore })

	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("running-id snapshot = %+v, want success", res)
	}

	if !interleaved {
		t.Fatal("the sweep never reached its removal, so no hydrate interleaved and this test proves nothing")
	}
	if droppedLive {
		t.Fatal("a hydrate landing mid-sweep found a half-deleted tree in the .displaced-s1 slot: " +
			"oldest-wins retains it (and the sweep then finishes deleting it) while the live set " +
			"it displaces is dropped (issue #2799)")
	}
	// seedScratch wrote "world" into the live set, so reading it back from the slot
	// proves the hydrate's recovery copy survived the rest of the sweep's traversal.
	got, err := os.ReadFile(filepath.Join(slot, "level.dat"))
	if err != nil || string(got) != "world" {
		t.Fatalf("slot level.dat = %q (err %v), want %q: the sweep removed the racing "+
			"hydrate's recovery copy along with the tree it was sweeping", got, err, "world")
	}
	// Only the hydrated working dir and the hydrate's recovery copy remain: the swept
	// tree is gone, under whatever name it was removed from.
	entries, err := os.ReadDir(m.scratchDir)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, e := range entries {
		names = append(names, e.Name())
	}
	if len(names) != 2 || names[0] != ".displaced-"+s1 || names[1] != s1 {
		t.Fatalf("scratch root = %v, want [.displaced-s1 s1]: the swept tree must be removed in full", names)
	}
}

// A running-id sweep must not take a recovery copy a hydrate parked in the slot AFTER
// the caller's identity pin passed. The pin gates the sweep,
// but it keeps passing right up to the moment the racing hydrate renames the working dir
// aside — and what the sweep's rename takes out of the slot is whatever sits there at
// THAT instant, not what its Lstat saw. The shape: the slot held
// marker-only junk (a 204 hydrate where no dir was before it leaves a world-less
// <scratch>/<id> that the next hydrate parks here by the ordinary displace path),
// the hydrate clears that junk and parks its live set directly in the slot as its
// recovery copy, and the sweep then
// renames that live set out and removes it — a tree this snapshot never published,
// holding the published state plus everything written since its pack.
//
// The rename seam lands the hydrate's park in that gap, the one interleaving the
// post-rename re-check has to hold for, rather than racing for it.
func TestDisplacedSweepKeepsARecoveryCopyParkedAfterThePinCheck(t *testing.T) {
	tr := &fakeTransfer{}
	ctrl := &fakeControl{reply: "ok"}
	h := &capturingSlogHandler{}
	m := newManager(t, &fakeDriver{}, ctrl).WithTransfer(tr).WithLogger(slog.New(h))
	live := seedScratch(t, m, s1)
	if res := m.Handle(context.Background(), startCmd()); !res.Success {
		t.Fatalf("start = %+v, want success", res)
	}
	slot := filepath.Join(m.scratchDir, ".displaced-"+s1)
	if err := os.MkdirAll(slot, 0o750); err != nil {
		t.Fatal(err)
	}
	if err := stampGeneration(slot, 3); err != nil {
		t.Fatal(err)
	}

	var interleaved bool
	restore := renameSweptTree
	renameSweptTree = func(from, to string) error {
		interleaved = true
		// The racing hydrate lands here: it clears the world-less junk
		// (datatransfer.displacedSlotHoldsWorkingSet) and takes the ordinary displace
		// path, which parks the live set DIRECTLY in the slot as its recovery copy.
		if err := os.RemoveAll(slot); err != nil {
			t.Fatalf("model the hydrate's junk clear: %v", err)
		}
		replaceWorkingDirLikeHydrate(t, live, 7)
		return restore(from, to)
	}
	t.Cleanup(func() { renameSweptTree = restore })

	if res := m.Handle(context.Background(), snapshotCmd()); !res.Success {
		t.Fatalf("running-id snapshot = %+v, want success (the publish succeeded; only the GC is at stake)", res)
	}

	if !interleaved {
		t.Fatal("the sweep never reached its rename, so no hydrate interleaved and this test proves nothing")
	}
	// seedScratch wrote "world" into the live set and replaceWorkingDirLikeHydrate
	// renamed that very directory into the slot, so reading it back proves the surviving
	// tree is the hydrate's recovery copy — not the junk the sweep set out to remove.
	got, err := os.ReadFile(filepath.Join(slot, "level.dat"))
	if err != nil || string(got) != "world" {
		t.Fatalf("slot level.dat = %q (err %v), want %q: the sweep took a recovery copy the "+
			"hydrate parked after the identity pin passed (issue #3118)", got, err, "world")
	}
	// The hydrated tree is in place and nothing is left under a .sweeping-<id>-* name:
	// the sweep put back what it took rather than stranding it for the boot reclaim.
	assertScratchRoot(t, m, ".displaced-"+s1, s1)
	assertSweepInfo(t, h, "put back the displaced tree", "retained", slot)
}

// assertSweepInfo fails unless the records hold an INFO whose message starts with prefix
// and names path under key: the two outcomes of the sweep's re-check decide what the next
// boot deletes, so STORAGE.md Section 4.6 documents both lines for the operator.
func assertSweepInfo(t *testing.T, h *capturingSlogHandler, prefix, key, path string) {
	t.Helper()
	for _, rec := range h.records {
		if rec.Level != slog.LevelInfo || !strings.HasPrefix(rec.Message, prefix) {
			continue
		}
		named := false
		rec.Attrs(func(a slog.Attr) bool {
			if a.Key == key && a.Value.String() == path {
				named = true
			}
			return true
		})
		if named {
			return
		}
	}
	t.Fatalf("no INFO %q naming %s=%s; records = %v", prefix, key, path, h.records)
}

// assertScratchRoot fails unless the scratch root holds exactly want, in order. os.ReadDir
// sorts by name, so the wanted names are listed sorted.
func assertScratchRoot(t *testing.T, m *Manager, want ...string) {
	t.Helper()
	entries, err := os.ReadDir(m.scratchDir)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, e := range entries {
		names = append(names, e.Name())
	}
	if len(names) != len(want) {
		t.Fatalf("scratch root = %v, want %v", names, want)
	}
	for i := range want {
		if names[i] != want[i] {
			t.Fatalf("scratch root = %v, want %v", names, want)
		}
	}
}

// TWO running-id sweeps for one id can reach the .displaced-<id> slot at once — they take
// no cross-stream reservation — and while both sit between their rename and
// their decision, whatever one of them puts back occupies the slot against the other.
// That loses a recovery copy through world-less junk, and through a tree whose
// classification merely FAILED, which is retained on purpose:
//
//	B Lstat J -> B renames J out (slot empty) -> the hydrate parks its live set L in the
//	slot -> A renames L out -> B cannot classify J and puts it back -> A finds the slot
//	occupied and leaves L under .sweeping-, which the next boot deletes.
//
// No rule about J alone closes that: keeping an unclassifiable tree is the safe direction
// for J, and it is exactly what costs L. The sweeps have to stop competing for the slot,
// so a sweep that finds another one already holding this id's slot DECLINES — it renames
// nothing, and the tree it would have swept stays where it is. A decline costs a leak the
// next successful snapshot reclaims, which is the displaced tree's GC-on-success contract.
//
// The invariant each row proves: a tree that holds a working set is never deleted because
// some OTHER tree's classification came out junk (row 1) or uncertain (row 2).
func TestOverlappingDisplacedSweepsKeepTheRecoveryCopy(t *testing.T) {
	for _, tc := range []struct {
		name       string
		unreadable bool
	}{
		{"the other sweep holds junk it can classify", false},
		{"the other sweep holds a tree it cannot read", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m := newManager(t, &fakeDriver{}, nil)
			live := seedScratch(t, m, s1)
			slot := filepath.Join(m.scratchDir, ".displaced-"+s1)
			if err := os.MkdirAll(slot, 0o750); err != nil {
				t.Fatal(err)
			}
			if err := stampGeneration(slot, 3); err != nil {
				t.Fatal(err)
			}
			replaced := func() (bool, string) { return false, "working_dir_replaced" }

			// aRenamed fires only if the second sweep gets into its own window; aDone fires
			// either way, so the first sweep waits on both and this never deadlocks on the
			// sweep that is supposed to decline.
			aRenamed, aDone, bDecided := make(chan struct{}), make(chan struct{}), make(chan struct{})
			var mu sync.Mutex
			renames := 0
			aStarted := false
			bTrash := ""
			restoreRename, restoreRead := renameSweptTree, readSweptTree
			renameSweptTree = func(from, to string) error {
				mu.Lock()
				renames++
				n := renames
				mu.Unlock()
				if err := restoreRename(from, to); err != nil {
					return err
				}
				if n > 1 {
					close(aRenamed)
					return nil
				}
				bTrash = to
				// B has emptied the slot. The hydrate finds it empty and parks its live set
				// there by the ordinary displace path, and sweep A starts on it.
				replaceWorkingDirLikeHydrate(t, live, 7)
				aStarted = true
				go func() {
					m.sweepDisplaced(s1, replaced)
					close(aDone)
				}()
				select {
				case <-aRenamed: // A reached its own window: the overlap this test is about
				case <-aDone: // A declined: there is no overlap to wait for
				}
				return nil
			}
			readSweptTree = func(path string) ([]os.DirEntry, error) {
				if path == bTrash {
					if tc.unreadable {
						return nil, errors.New("injected read failure")
					}
					return restoreRead(path)
				}
				// A's own classification lands after B has decided, so B's put-back is the one
				// that gets the empty slot — the ordering the loss needs.
				<-bDecided
				return restoreRead(path)
			}
			t.Cleanup(func() { renameSweptTree, readSweptTree = restoreRename, restoreRead })

			m.sweepDisplaced(s1, replaced) // sweep B, holding what was in the slot
			close(bDecided)
			if aStarted {
				// Skipped when the first sweep never reached its rename, so a sweep that
				// stops renaming fails the assertions below instead of parking here.
				<-aDone
			}

			// seedScratch wrote "world" into the live set and replaceWorkingDirLikeHydrate
			// renamed that very directory into the slot, so reading it back proves the
			// hydrate's recovery copy is what survived.
			got, err := os.ReadFile(filepath.Join(slot, "level.dat"))
			if err != nil || string(got) != "world" {
				t.Fatalf("slot level.dat = %q (err %v), want %q: the other sweep put the tree it was "+
					"holding back into the slot, so the sweep holding the hydrate's recovery copy had "+
					"to leave it under .sweeping- for the next boot to delete (issue #3118)",
					got, err, "world")
			}
			mu.Lock()
			n := renames
			mu.Unlock()
			if n != 1 {
				t.Fatalf("sweep renames = %d, want 1: the second sweep took this id's slot while "+
					"another sweep was still deciding what to do with it", n)
			}
			// The first sweep's tree is where the boot reclaim expects it, and it is the only
			// thing left there.
			left, err := filepath.Glob(filepath.Join(m.scratchDir, sweepingPrefix+s1+"-*"))
			if err != nil || len(left) != 1 {
				t.Fatalf("renamed trees = %v (err %v), want exactly one", left, err)
			}
			if hasWorkingSet(left[0]) {
				t.Fatalf("%s holds a working set, want the world-less junk: the sweeps swapped which "+
					"tree was left for the boot reclaim", filepath.Base(left[0]))
			}
		})
	}
}

// The sweep's "is this worth putting back" rule must answer exactly as the hydrate's slot
// rule does (datatransfer.displacedSlotHoldsWorkingSet), and this is its twin test:
// each side asserts the SAME fixtures from its own package, so a rule
// that drifts fails CI here instead of degrading a durability decision silently. The
// counterpart is TestJunkDisplacedSlotDoesNotShadowLiveSet in
// worker/internal/adapters/datatransfer.
//
// The SYMLINK row is why the rule cannot be hasWorkingSet: that one reads through a
// symlink and would call a link to a populated directory a working set, while the hydrate
// calls it junk. A sweep believing it holds a working set puts the link back into the
// slot, and the slot is then occupied against a concurrent sweep holding the real
// recovery tree.
func TestSweptTreeClassifierMatchesTheHydrateSlotRule(t *testing.T) {
	populated := filepath.Join(t.TempDir(), "elsewhere")
	seedHydrateShapedTree(t, populated, 7)

	cases := []struct {
		name  string
		build func(t *testing.T, path string)
		want  bool
	}{
		{"working set", func(t *testing.T, path string) { seedHydrateShapedTree(t, path, 7) }, true},
		{"empty dir", func(t *testing.T, path string) {
			if err := os.MkdirAll(path, 0o750); err != nil {
				t.Fatal(err)
			}
		}, false},
		{"regular file", func(t *testing.T, path string) {
			if err := os.WriteFile(path, []byte("leftover"), 0o640); err != nil {
				t.Fatal(err)
			}
		}, false},
		{"marker only", func(t *testing.T, path string) {
			if err := os.MkdirAll(path, 0o750); err != nil {
				t.Fatal(err)
			}
			if err := stampGeneration(path, 7); err != nil {
				t.Fatal(err)
			}
		}, false},
		{"marker temp sibling only", func(t *testing.T, path string) {
			if err := os.MkdirAll(path, 0o750); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(path, generationFile+"-abc123"), []byte("7"), 0o640); err != nil {
				t.Fatal(err)
			}
		}, false},
		{"symlink to a populated dir", func(t *testing.T, path string) {
			if err := os.Symlink(populated, path); err != nil {
				t.Fatal(err)
			}
		}, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), ".sweeping-s1-123")
			tc.build(t, path)

			holds, err := sweptTreeHoldsWorkingSet(path)
			if err != nil {
				t.Fatalf("classifying %s = error %v, want a decision", tc.name, err)
			}
			if holds != tc.want {
				t.Fatalf("%s holds a working set = %v, want %v: the sweep's rule has drifted from "+
					"the hydrate's slot rule (datatransfer.displacedSlotHoldsWorkingSet)", tc.name, holds, tc.want)
			}
		})
	}
}

// A symlink in the slot is junk by that shared rule, so the sweep must not put one back:
// it would occupy the slot against a concurrent sweep holding the real recovery tree,
// which then has nowhere to restore it and leaves it for the boot reclaim to delete.
func TestDisplacedSweepDoesNotPutBackASymlinkSlot(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	populated := filepath.Join(t.TempDir(), "elsewhere")
	seedHydrateShapedTree(t, populated, 7)
	slot := filepath.Join(m.scratchDir, ".displaced-"+s1)
	if err := os.Symlink(populated, slot); err != nil {
		t.Fatal(err)
	}

	m.sweepDisplaced(s1, func() (bool, string) { return false, "working_dir_replaced" })

	if _, err := os.Lstat(slot); !os.IsNotExist(err) {
		t.Fatalf(".displaced-s1 exists after the sweep (lstat err = %v), want the slot left empty: "+
			"the sweep read THROUGH the symlink, called it a working set and put it back (issue #3118)", err)
	}
	left, err := filepath.Glob(filepath.Join(m.scratchDir, sweepingPrefix+s1+"-*"))
	if err != nil || len(left) != 1 {
		t.Fatalf("renamed entries = %v (err %v), want exactly one (the symlink)", left, err)
	}
	// The link went to .sweeping- as itself, and its target was never touched: the sweep
	// must not follow it, neither to classify it nor to remove it.
	if info, lerr := os.Lstat(left[0]); lerr != nil || info.Mode()&os.ModeSymlink == 0 {
		t.Fatalf("%s mode = %v (err %v), want a symlink", filepath.Base(left[0]), info, lerr)
	}
	if got, rerr := os.ReadFile(filepath.Join(populated, "world", "level.dat")); rerr != nil || string(got) != "x" {
		t.Fatalf("symlink target level.dat = %q (err %v), want %q untouched", got, rerr, "x")
	}
}

// A tree the sweep cannot READ is kept, not dropped. The
// classification answers "is this copy worth keeping", so a transient EACCES/EMFILE/EIO
// must not silently become "world-less junk, leave it for the boot reclaim to delete" —
// the same direction datatransfer takes on its side (TestUnreadableDisplacedSlotFails-
// HydrateWithoutDiscarding). Putting an unclassifiable tree back costs at worst an
// occupied slot; leaving it costs the only copy of the unpublished delta.
//
// The failure is injected through a seam rather than a chmod fixture: a mode-000 dir is
// readable by root, so a chmod-based test silently stops asserting anything as root.
func TestDisplacedSweepKeepsATreeItCannotClassify(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	slot := filepath.Join(m.scratchDir, ".displaced-"+s1)
	seedHydrateShapedTree(t, slot, 7)

	restore := readSweptTree
	readSweptTree = func(string) ([]os.DirEntry, error) { return nil, errors.New("injected read failure") }
	t.Cleanup(func() { readSweptTree = restore })

	m.sweepDisplaced(s1, func() (bool, string) { return false, "working_dir_replaced" })

	if got, err := os.ReadFile(filepath.Join(slot, "world", "level.dat")); err != nil || string(got) != "x" {
		t.Fatalf("slot world/level.dat = %q (err %v), want %q: a tree the sweep could not read was "+
			"classified as junk and left under .sweeping- for the next boot to delete (issue #3118)", got, err, "x")
	}
	assertScratchRoot(t, m, ".displaced-"+s1)
}

// A tree the sweep cannot put back stays WHOLE under its .sweeping-<id>-* name for the
// boot reclaim. With the working dir replaced mid-sweep the tree may be a
// recovery copy the snapshot never published, and a slot that has filled again holds
// another one: renaming over that would spend a copy, and removing the tree would be a
// delete on a guess. The drop is deferred to ReclaimInterruptedDisplacedSweeps instead.
func TestDisplacedSweepLeavesATreeItCannotPutBack(t *testing.T) {
	h := &capturingSlogHandler{}
	m := newManager(t, &fakeDriver{}, nil).WithLogger(slog.New(h))
	slot := filepath.Join(m.scratchDir, ".displaced-"+s1)
	seedHydrateShapedTree(t, slot, 7)

	removed := false
	restoreRename, restoreRemove := renameSweptTree, removeDisplacedTree
	renameSweptTree = func(from, to string) error {
		if err := restoreRename(from, to); err != nil {
			return err
		}
		// A hydrate parks the working set it displaces in the now-empty slot.
		seedHydrateShapedTree(t, slot, 9)
		return nil
	}
	removeDisplacedTree = func(string) error { removed = true; return nil }
	t.Cleanup(func() { renameSweptTree, removeDisplacedTree = restoreRename, restoreRemove })

	m.sweepDisplaced(s1, func() (bool, string) { return false, "working_dir_replaced" })

	if removed {
		t.Fatal("the sweep removed the tree it had taken from the slot although the working dir " +
			"was replaced meanwhile: that tree may be a recovery copy the snapshot never published (issue #3118)")
	}
	if got := readGeneration(slot); got != 9 {
		t.Fatalf(".displaced-s1 generation = %d, want 9: the put-back renamed over the copy that "+
			"filled the slot instead of leaving the swept tree aside (issue #3118)", got)
	}
	left, err := filepath.Glob(filepath.Join(m.scratchDir, sweepingPrefix+s1+"-*"))
	if err != nil || len(left) != 1 {
		t.Fatalf("renamed trees = %v (err %v), want exactly one for the boot reclaim to take", left, err)
	}
	if got, err := os.ReadFile(filepath.Join(left[0], "world", "level.dat")); err != nil || string(got) != "x" {
		t.Fatalf("%s holds level.dat %q (err %v), want the whole tree: %q",
			filepath.Base(left[0]), got, err, "x")
	}
	// Without this line the tree under .sweeping- reads as an ordinary interrupted
	// sweep, which is exactly what it is not.
	assertSweepInfo(t, h, "left a swept displaced tree", "swept_to", left[0])
}

// The put-back is fsynced too: it undoes a rename the sweep was about to
// make durable, and a power loss that rolled the put-back back would strand
// the tree under a .sweeping-<id>-* name the next boot reclaims — turning a recovery copy
// into garbage. No test can stage the power loss, so the sync and removal seams record
// the order instead: one sync, with the tree already back in the slot, and no traversal.
func TestDisplacedSweepSyncsTheTreeItPutsBack(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	slot := filepath.Join(m.scratchDir, ".displaced-"+s1)
	seedHydrateShapedTree(t, slot, 7)

	var syncedWithSlotBack []bool
	removed := false
	restoreSync, restoreRemove := syncSweepScratchRoot, removeDisplacedTree
	syncSweepScratchRoot = func(dir string) error {
		if dir != m.scratchDir {
			t.Errorf("synced %q, want the scratch root %q", dir, m.scratchDir)
		}
		_, err := os.Lstat(slot)
		syncedWithSlotBack = append(syncedWithSlotBack, err == nil)
		return nil
	}
	removeDisplacedTree = func(string) error { removed = true; return nil }
	t.Cleanup(func() { syncSweepScratchRoot, removeDisplacedTree = restoreSync, restoreRemove })

	m.sweepDisplaced(s1, func() (bool, string) { return false, "working_dir_absent" })

	if removed {
		t.Fatal("the sweep traversed a tree it had decided to put back (issue #3118)")
	}
	if len(syncedWithSlotBack) != 1 || !syncedWithSlotBack[0] {
		t.Fatalf("scratch-root syncs (slot back in place at each) = %v, want exactly one with the "+
			"tree already restored: an un-fsynced put-back can roll back into a .sweeping- name "+
			"the next boot reclaims (issue #3118)", syncedWithSlotBack)
	}
	assertScratchRoot(t, m, ".displaced-"+s1)
}

// interruptDisplacedSweep runs sweepDisplaced for serverID over a seeded displaced tree
// holding a full working set, with the removal stopped before it starts — the state a
// crash between the sweep's rename and its traversal leaves — and returns the path the
// tree was left under. The path is found by what appeared in the scratch root rather
// than built from the prefix, so the tests below follow what the sweep really leaves.
func interruptDisplacedSweep(t *testing.T, m *Manager, serverID string) string {
	t.Helper()
	seedHydrateShapedTree(t, filepath.Join(m.scratchDir, ".displaced-"+serverID), 7)
	before := map[string]bool{}
	entries, err := os.ReadDir(m.scratchDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range entries {
		before[e.Name()] = true
	}

	restore := removeDisplacedTree
	removeDisplacedTree = func(string) error { return nil }
	m.sweepDisplaced(serverID, nil)
	removeDisplacedTree = restore

	entries, err = os.ReadDir(m.scratchDir)
	if err != nil {
		t.Fatal(err)
	}
	var left []string
	for _, e := range entries {
		if !before[e.Name()] {
			left = append(left, e.Name())
		}
	}
	if len(left) != 1 {
		t.Fatalf("an interrupted displaced sweep left %v in the scratch root, want exactly one renamed tree", left)
	}
	return filepath.Join(m.scratchDir, left[0])
}

// The tree an interrupted sweep leaves is a full working set with a generation marker,
// under a name that is not a server id: the held-set scans must skip it exactly as they
// skip the .displaced- and .hydrate- siblings, or the Worker advertises a
// server id the API never assigned and region-fscks a world-sized tree at every boot
// until it is reclaimed.
func TestInterruptedDisplacedSweepIsNotAdvertisedAsHeld(t *testing.T) {
	// A UUID: the held-set scans advertise only directories named by a server id.
	const s1 = "f0000000-0000-4000-8000-000000000001"
	m := newManager(t, &fakeDriver{}, nil)
	seedHydrateShapedTree(t, filepath.Join(m.scratchDir, s1), 7)
	leftover := interruptDisplacedSweep(t, m, s1)

	for _, scan := range []struct {
		name string
		got  []session.HeldServer
	}{
		{"ScanHeldServers", ScanHeldServers(m.scratchDir, testGenerationKey, regionfsck.Checker{}, true, nil)},
		{"HeldServers", m.HeldServers()},
	} {
		if len(scan.got) != 1 || scan.got[0].ServerID != s1 {
			t.Fatalf("%s = %v, want only s1: the tree an interrupted displaced sweep left at %s "+
				"must never be enumerated as a held server (issue #2799)",
				scan.name, scan.got, filepath.Base(leftover))
		}
	}
}

// The tree an interrupted sweep leaves is reclaimed at the next Worker boot, and by
// nothing else: a crash inside the stopped-id GC (removeScratch) leaves it
// with the scratch dir already gone, so the id is never advertised as held again and the
// deleted-server reclaim is never offered it. At boot it is deleted without a per-tree
// check: nothing sweeps at boot, and run() calls the reclaim only once the container
// orphan sweep has stopped every writer.
// Everything else in the scratch root — a live scratch, another server's recovery tree,
// a crashed hydrate's leftover — is not this reclaim's to touch.
func TestBootReclaimsInterruptedDisplacedSweeps(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	leftover := interruptDisplacedSweep(t, m, s1)
	hydrateLeftover := filepath.Join(m.scratchDir, ".hydrate-"+s1+"-123456")
	if err := os.MkdirAll(hydrateLeftover, 0o750); err != nil {
		t.Fatal(err)
	}
	keep := []string{seedScratch(t, m, s1), seedDisplaced(t, m, s2), hydrateLeftover}

	ReclaimInterruptedDisplacedSweeps(m.scratchDir)

	if _, err := os.Stat(leftover); !os.IsNotExist(err) {
		t.Fatalf("interrupted displaced sweep %s survived the boot reclaim (stat err = %v): "+
			"nothing else ever reclaims it (issue #2799)", filepath.Base(leftover), err)
	}
	for _, p := range keep {
		if _, err := os.Stat(p); err != nil {
			t.Fatalf("boot reclaim removed %s, which is not an interrupted displaced sweep: %v", filepath.Base(p), err)
		}
	}
}

// What an interrupted removal of a stopped server's scratch leaves is deleted at the
// next Worker boot. Nothing else reclaims it: the id is no longer listed as held, so no
// per-id pass is offered it again.
func TestBootReclaimsAnInterruptedScratchRemoval(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(&fakeTransfer{})
	interruptScratchRemoval(t, m)

	ReclaimInterruptedDisplacedSweeps(m.scratchDir)

	assertScratchRoot(t, m)
}

// A .hydrate-<id>-* tree left by an interrupted hydrate — or by a GC path killed
// between its leftover sweep and the scratch removal that ends the id's advertisement —
// is reclaimed at the next Worker boot, and by nothing else once that
// scratch dir is gone: both held-set scans skip .hydrate- names, so the id is never
// advertised again, the API never re-derives it into unknown_held_server_ids, and
// datatransfer's own sweep runs only if the server is re-placed onto this Worker.
// Without it, a server deleted or re-placed elsewhere would leak a world-sized tree
// permanently.
//
// At boot they are deleted without a per-tree check: no hydrate is in flight — the
// session that dispatches one does not exist until after this call — run() calls the
// reclaim only once the container orphan sweep has stopped every writer, and a
// .hydrate- tree is never the copy worth keeping. A hydrate parks the live
// set it displaces DIRECTLY at .displaced-<id> precisely so the recovery copy is never
// under a sweepable name; what a .hydrate- name holds is either the temp
// tree unpacked from the store or the superseded set oldest-wins elected to drop, which
// unpackAndSwap leaves for the next leftover sweep when its own drop declines or fails.
//
// Everything else in the scratch root — a live scratch, a recovery tree, an interrupted
// displaced sweep's tree — is not this reclaim's to touch. The persisted prefix
// is pinned by the shared scratchformat contract test.
func TestBootReclaimsHydrateLeftovers(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	// Both crash-left forms: the per-hydrate temp tree and the superseded live set. Each
	// is a FULL working set carrying a generation marker, indistinguishable from a server
	// dir except by name.
	leftovers := []string{
		filepath.Join(m.scratchDir, scratchformat.HydratePrefix+s1+"-123456"),
		filepath.Join(m.scratchDir, scratchformat.HydratePrefix+s1+"-superseded-654321"),
	}
	for _, dir := range leftovers {
		seedHydrateShapedTree(t, dir, 7)
	}
	keep := []string{seedScratch(t, m, s1), seedDisplaced(t, m, s2), interruptDisplacedSweep(t, m, "s3")}

	ReclaimHydrateLeftovers(m.scratchDir)

	for _, dir := range leftovers {
		if _, err := os.Stat(dir); !os.IsNotExist(err) {
			t.Fatalf("hydrate leftover %s survived the boot reclaim (stat err = %v): nothing "+
				"else ever reclaims one once the id's scratch dir is gone (issue #3167)",
				filepath.Base(dir), err)
		}
	}
	for _, p := range keep {
		if _, err := os.Stat(p); err != nil {
			t.Fatalf("boot reclaim removed %s, which is not a hydrate leftover: %v", filepath.Base(p), err)
		}
	}
}

// The sweep fsyncs the scratch root AFTER its rename and BEFORE its traversal.
// Without that barrier a power loss can persist the traversal's unlinks yet roll
// back the un-fsynced rename, putting a half-deleted tree back in the .displaced-<id>
// slot, where a later hydrate's oldest-wins check retains it over the live set. No test
// can stage the power loss, so the sync and removal seams record the order instead.
func TestDisplacedSweepSyncsTheRenameBeforeRemoving(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	slot := filepath.Join(m.scratchDir, ".displaced-"+s1)
	seedHydrateShapedTree(t, slot, 7)

	var calls []string
	restoreSync, restoreRemove := syncSweepScratchRoot, removeDisplacedTree
	syncSweepScratchRoot = func(dir string) error {
		calls = append(calls, "sync "+dir)
		if _, err := os.Lstat(slot); !os.IsNotExist(err) {
			t.Errorf("the scratch root was synced while the tree was still in the slot (lstat err = %v): "+
				"a sync before the rename makes nothing durable", err)
		}
		return nil
	}
	removeDisplacedTree = func(path string) error {
		calls = append(calls, "remove "+path)
		return nil
	}
	t.Cleanup(func() { syncSweepScratchRoot, removeDisplacedTree = restoreSync, restoreRemove })

	m.sweepDisplaced(s1, nil)

	if len(calls) != 2 || calls[0] != "sync "+m.scratchDir ||
		!strings.HasPrefix(calls[1], "remove "+filepath.Join(m.scratchDir, sweepingPrefix+s1+"-")) {
		t.Fatalf("sweep calls = %q, want the scratch root synced and then the renamed tree removed: "+
			"a traversal the rename is not yet durable under can leave a half-deleted tree in the "+
			"slot after a power loss (issue #2799)", calls)
	}
}

// A failed sync stops the sweep before its traversal: removing a tree whose
// rename is not durable is exactly what a power loss can turn into a half-deleted tree
// back in the slot. The tree stays whole under its .sweeping-<id>-* name, off the slot,
// for the next boot's ReclaimInterruptedDisplacedSweeps to take.
func TestDisplacedSweepSyncFailureLeavesTheTreeWhole(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	slot := filepath.Join(m.scratchDir, ".displaced-"+s1)
	seedHydrateShapedTree(t, slot, 7)

	removed := false
	restoreSync, restoreRemove := syncSweepScratchRoot, removeDisplacedTree
	syncSweepScratchRoot = func(string) error { return errors.New("injected fsync failure") }
	removeDisplacedTree = func(path string) error {
		removed = true
		return restoreRemove(path)
	}
	t.Cleanup(func() { syncSweepScratchRoot, removeDisplacedTree = restoreSync, restoreRemove })

	m.sweepDisplaced(s1, nil)

	if removed {
		t.Fatal("the sweep removed the tree although the scratch root sync failed: its rename " +
			"may not be durable, so a power loss can put the half-deleted tree back in the slot (issue #2799)")
	}
	if _, err := os.Lstat(slot); !os.IsNotExist(err) {
		t.Fatalf("the .displaced-s1 slot survived the sweep's rename (lstat err = %v), want it empty", err)
	}
	left, err := filepath.Glob(filepath.Join(m.scratchDir, sweepingPrefix+s1+"-*"))
	if err != nil || len(left) != 1 {
		t.Fatalf("renamed trees = %v (err %v), want exactly one for the boot reclaim to take", left, err)
	}
	got, err := os.ReadFile(filepath.Join(left[0], "world", "level.dat"))
	if err != nil || string(got) != "x" || readGenerationOf(left[0], s1) != 7 {
		t.Fatalf("%s holds level.dat %q (err %v) at generation %d, want the whole tree: %q at 7",
			filepath.Base(left[0]), got, err, readGenerationOf(left[0], s1), "x")
	}
}

// A FAILED snapshot must RETAIN the displaced recovery tree: the store did not
// capture the world, so the .displaced-<id> copy is still the only one — GC-ing it
// would defeat the recovery insurance entirely.
func TestSnapshotFailureRetainsDisplacedTree(t *testing.T) {
	tr := &fakeTransfer{err: errors.New("boom")}
	m := newManager(t, &fakeDriver{}, nil).WithTransfer(tr)
	seedScratch(t, m, s1)
	displaced := seedDisplaced(t, m, s1)

	if res := m.Handle(context.Background(), snapshotCmd()); res.Success {
		t.Fatalf("snapshot = %+v, want failure", res)
	}
	if _, err := os.Stat(displaced); err != nil {
		t.Fatalf("displaced tree removed after a FAILED snapshot (recovery copy lost, issue #906): %v", err)
	}
}

// A .displaced-<id> tree must never be treated as a LIVE scratch: it is dot-prefixed
// so it cannot collide with a server-id scratch dir, and the id-scoped sweeps touch
// only their own server's siblings. ScanHeldServers must SKIP the
// .displaced- prefix entirely: reporting it would trigger a per-boot header
// fsck of a world-sized recovery tree and a confusing server_id=.displaced-<id>
// corrupt warning.
func TestDisplacedTreeNotTreatedAsLiveScratch(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	displaced := seedDisplaced(t, m, s1)

	// A held-server scan never reports the displaced tree at all: neither under the
	// assigned id s1 nor under its on-disk ".displaced-" + s1 name.
	for _, h := range ScanHeldServers(m.scratchDir, testGenerationKey, regionfsck.Checker{}, true, nil) {
		if h.ServerID == s1 || strings.HasPrefix(h.ServerID, ".displaced-") {
			t.Fatalf("displaced tree reported as held server id %q (issue #910: must be skipped)", h.ServerID)
		}
	}
	// The hydrate-leftover sweep for s1 must not remove the displaced tree (different
	// prefix), and a displaced sweep for a DIFFERENT id must not touch s1's displaced.
	m.sweepHydrateLeftovers(s1)
	if _, err := os.Stat(displaced); err != nil {
		t.Fatalf("displaced tree removed by the s1 hydrate-leftover sweep: %v", err)
	}
	m.sweepDisplaced(s2, nil)
	if _, err := os.Stat(displaced); err != nil {
		t.Fatalf("displaced tree for s1 removed by an s2 displaced sweep (wrong id): %v", err)
	}
}
