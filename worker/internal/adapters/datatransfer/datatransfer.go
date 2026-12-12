// Package datatransfer is the Worker's HTTP data-plane client: it moves a
// server's working set between the API's authoritative Storage and the local
// scratch dir (FR-DATA-3, FR-DATA-4). The control plane only triggers a
// transfer and hands over a URL + token (CONTROL_PLANE.md Section 5); this
// adapter does the bulk byte movement, off the gRPC stream.
//
//   - Hydrate: GET the working-set tar and stream-unpack it into the instance
//     working dir. Members are path-sanitized (absolute paths and "..", and any
//     symlink/hardlink escape, are rejected), mirroring the API-side filter="data"
//     discipline so a hostile archive cannot escape the working dir. A 204 No
//     Content means the server has no published working set yet; the Worker treats
//     it as an empty dir and launches fresh.
//   - Snapshot: pack the working dir into a tar spooled to a temp file (so RAM
//     stays bounded for multi-GB worlds), Stat it for a Content-Length, then
//     stream the file as the request body so the API's "proven complete" gate
//     can verify the streamed byte count (STORAGE.md Section 4.1, FR-DATA-6).
//
// Transport security mirrors the control channel (CONFIGURATION.md Section 6.1):
// the same CA bundle / mTLS / insecure-dev posture is reused via the injected
// *http.Client built in the wiring layer. The transfer token travels as
// "Authorization: Bearer <token>", the same credential model as the stream.
package datatransfer

import (
	"archive/tar"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"

	"golang.org/x/sys/unix"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/scratchformat"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/nofollow"
)

// generationHeader is the response header the API data plane stamps on a hydrate
// (the store generation served) and a snapshot (the new store generation
// published) so the Worker can record the generation of its local working set
// (issue #763). An absent or unparseable header is read as generation 0.
const generationHeader = "X-Working-Set-Generation"

// baseGenerationHeader is the REQUEST header the Worker stamps on a snapshot
// publish with the store generation its working set was hydrated from (issue
// #847). The API's publish-time generation guard refuses the publish if the store
// has since advanced past it, preventing a stale set from clobbering a newer
// authoritative copy. Omitted when 0 (an unknown/never-hydrated set): the guard
// then has no base to compare and the publish proceeds as before.
const baseGenerationHeader = "X-Working-Set-Base-Generation"

// workerIDHeader is the REQUEST header the Worker stamps with its own id. On a
// snapshot publish (issue #847 bug 3) the API records it alongside the generation so
// the guard can tell a same-Worker re-publish (lost-response self-heal) from a
// different-Worker stale-scratch publish (A->B->A). On a hydrate (issue #4005) the
// API serves the working set only to the Worker the server is assigned to, and
// refuses a request without the header. Omitted when empty (an unconfigured
// Worker): the publish guard then treats the publisher as unknown and stays
// permissive.
const workerIDHeader = "X-Worker-Id"

// parseGeneration reads the store generation from a response header, returning 0
// when it is absent or unparseable (the safe direction: the API treats 0 as older
// than any published store generation and re-hydrates).
func parseGeneration(h http.Header) uint64 {
	gen, err := strconv.ParseUint(h.Get(generationHeader), 10, 64)
	if err != nil {
		return 0
	}
	return gen
}

// Client moves working sets over the API HTTP data plane. It is safe for
// concurrent use (it holds only an *http.Client and a *slog.Logger).
type Client struct {
	http   *http.Client
	logger *slog.Logger
}

// New builds a Client over the given *http.Client (built with the control
// channel's TLS posture in the wiring layer).
func New(httpClient *http.Client) *Client {
	return &Client{http: httpClient, logger: slog.Default()}
}

// WithLogger sets the logger used for pack-time observability (cap/pad
// adjustments and vanished-file skips). The default is slog.Default(). l must
// not be nil; pass slog.Default() explicitly if no custom logger is available.
func (c *Client) WithLogger(l *slog.Logger) *Client {
	if l == nil {
		l = slog.Default()
	}
	c.logger = l
	return c
}

// Hydrate downloads the working-set tar from url into destDir, naming workerID as
// the Worker it is for (issue #4005), REPLACING destDir's contents wholesale: the
// tar is unpacked into a fresh temp sibling that is then
// atomically swapped into destDir, so a retained stale working set is replaced
// (not merged) and any symlink a previous run planted in destDir is never
// traversed (issue #772). The generation marker — marker(gen), the caller's signed
// rendering of the served generation (issue #3349) — is written into the temp tree
// before the swap-in rename so it is atomic with the new destDir (issue #917);
// the caller's recordGeneration call is still needed for the 204 path and is
// idempotent on the 200 path. A 204 response
// means "no published working set"; destDir is left empty and Hydrate returns nil
// (the Worker launches against an empty dir). Any archive member that would
// escape destDir is rejected and aborts the transfer, and so does a body that
// does not end at the tar end-of-archive marker, even one whose 200 ended
// cleanly (issue #4812). An error from before the
// swap's first rename wraps scratchformat.ErrBeforeSwap (issue #4041): destDir is
// as it was.
func (c *Client) Hydrate(ctx context.Context, url, token, destDir, workerID string, marker func(gen uint64) []byte) (uint64, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return 0, beforeSwap(fmt.Errorf("datatransfer: build hydrate request: %w", err))
	}
	req.Header.Set("Authorization", "Bearer "+token)
	if workerID != "" {
		req.Header.Set(workerIDHeader, workerID)
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return 0, beforeSwap(fmt.Errorf("datatransfer: hydrate request: %w", err))
	}
	defer func() { _ = resp.Body.Close() }()

	switch resp.StatusCode {
	case http.StatusNoContent:
		// No published working set yet; nothing to unpack. The store generation is
		// 0 (the API serves no generation header on a 204), so the Worker records 0.
		//
		// IMPLICIT CALLER DEPENDENCY: this returns WITHOUT touching destDir, so a
		// retained stale destDir from a prior placement is left in place (not
		// replaced). That is safe only because the caller never reaches a 204 with a
		// stale destDir to displace: store generation 0 + a held working set means the
		// API gates this off with skip_hydrate (lifecycle.py), so a 204 here only ever
		// hydrates onto an empty/absent destDir. Leaving the retained destDir is
		// intentional — do not add a blind destDir wipe here.
		//
		// A wipe would also be invisible to instancemanager's generation-stamp guard
		// (issue #2284), which detects a concurrent re-placement by the working dir's
		// IDENTITY: the 200 path replaces destDir by rename, but a wipe-in-place would
		// empty the very same directory object and the guard would see no change. Any
		// future destDir mutation here must REPLACE the directory, not empty it.
		return parseGeneration(resp.Header), nil
	case http.StatusOK:
	default:
		return 0, beforeSwap(fmt.Errorf("datatransfer: hydrate: unexpected status %s", resp.Status))
	}

	gen := parseGeneration(resp.Header)
	if err := unpackAndSwap(resp.Body, destDir, marker(gen), c.logger); err != nil {
		return 0, fmt.Errorf("datatransfer: unpack: %w", err)
	}
	// The store generation the API served, recorded by the caller alongside the
	// freshly unpacked working set (issue #763). The marker was already written into
	// the temp tree before the swap-in rename (issue #917), so this return value is
	// still used by the caller's recordGeneration for the 204 path and is idempotent
	// on the 200 path.
	return gen, nil
}

// snapshotSpoolPrefix is the temp-file prefix Snapshot uses for its tar spool in
// the scratch root. SweepSnapshotSpools matches it at startup to reclaim spools a
// crash mid-snapshot left behind.
const snapshotSpoolPrefix = "snapshot-"

// SweepSnapshotSpools removes snapshot-*.tar spool files a crash mid-Snapshot left
// in scratchRoot (issue #787). Snapshot spools its tar to a temp file there and
// removes it on every return path, but a worker death between create and that
// deferred remove leaks a world-sized file permanently: ScanHeldServers only walks
// directories, so the orphan is invisible while consuming disk per crash. This runs
// at startup alongside the held-server scan (cmd/worker/main.go). It is best-effort:
// an unreadable root or a failed remove is ignored (a leftover is wasted disk, never
// a correctness problem). Only top-level files matching the spool prefix and .tar
// suffix are touched, so a server's working-set subdir is never entered.
func SweepSnapshotSpools(scratchRoot string) {
	entries, err := os.ReadDir(scratchRoot)
	if err != nil {
		return
	}
	for _, e := range entries {
		name := e.Name()
		if !e.IsDir() && strings.HasPrefix(name, snapshotSpoolPrefix) && strings.HasSuffix(name, ".tar") {
			_ = os.Remove(filepath.Join(scratchRoot, name))
		}
	}
}

// PackSnapshot packs srcDir into a tar spooled to a temp file in srcDir's parent
// (the scratch root, so it shares srcDir's filesystem). It returns the spool path
// and a cleanup function that removes the spool. The caller can release the quiesce
// bracket after PackSnapshot returns because only the pack reads the working
// directory; the upload reads only the spool (issue #1710). A crash before the
// cleanup leaks the spool; SweepSnapshotSpools reclaims such leftovers at startup
// (issue #787).
//
// The pack stops early once ctx is done (issues #3511, #3340): the walk checks ctx
// before each entry and every write into the spool checks it, so a pack whose
// command ended — at its deadline or with its session — stops within one entry or
// one copy buffer and removes the spool instead of reading the rest of the working
// set. A system call that does not return is not bounded here; the snapshot command
// answers at its deadline whatever the pack is blocked on
// (instancemanager.handleSnapshot).
func (c *Client) PackSnapshot(ctx context.Context, srcDir string) (string, func(), error) {
	if err := ctx.Err(); err != nil {
		return "", func() {}, fmt.Errorf("datatransfer: pack: %w", err)
	}
	spool, err := os.CreateTemp(filepath.Dir(srcDir), snapshotSpoolPrefix+"*.tar")
	if err != nil {
		return "", func() {}, fmt.Errorf("datatransfer: create snapshot spool: %w", err)
	}
	spoolPath := spool.Name()
	if err := packTar(ctx, srcDir, spool, c.logger); err != nil {
		_ = spool.Close()
		_ = os.Remove(spoolPath)
		return "", func() {}, fmt.Errorf("datatransfer: pack: %w", err)
	}
	// The close can be where a write-back error such as ENOSPC is first reported,
	// so a spool that does not close is not known to hold the whole archive.
	if err := closeSpool(spool); err != nil {
		_ = os.Remove(spoolPath)
		return "", func() {}, fmt.Errorf("datatransfer: close snapshot spool: %w", err)
	}
	cleanup := func() { _ = os.Remove(spoolPath) }
	return spoolPath, cleanup, nil
}

// closeSpool closes the finished spool. It is a variable so a test can make the
// close fail; production never reassigns it.
var closeSpool = (*os.File).Close

// ctxWriter refuses every write once ctx is done, so a pack stops at its next
// header or copy buffer.
type ctxWriter struct {
	ctx context.Context
	w   io.Writer
}

func (cw ctxWriter) Write(p []byte) (int, error) {
	if err := cw.ctx.Err(); err != nil {
		return 0, err
	}
	return cw.w.Write(p)
}

// UploadSnapshot streams the tar spool file at spoolPath to url, declaring
// baseGeneration and workerID for the API's publish-time generation guard (issue
// #847). It returns the NEW store generation the publish produced (the value of the
// API's response header, issue #763); 0 when the header is absent (an older API).
func (c *Client) UploadSnapshot(ctx context.Context, url, token, spoolPath string, baseGeneration uint64, workerID string) (uint64, error) {
	f, err := os.Open(spoolPath)
	if err != nil {
		return 0, fmt.Errorf("datatransfer: open snapshot spool: %w", err)
	}
	defer func() { _ = f.Close() }()

	info, err := f.Stat()
	if err != nil {
		return 0, fmt.Errorf("datatransfer: stat snapshot spool: %w", err)
	}
	size := info.Size()

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, f)
	if err != nil {
		return 0, fmt.Errorf("datatransfer: build snapshot request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/x-tar")
	if baseGeneration != 0 {
		req.Header.Set(baseGenerationHeader, strconv.FormatUint(baseGeneration, 10))
	}
	if workerID != "" {
		req.Header.Set(workerIDHeader, workerID)
	}
	req.ContentLength = size

	resp, err := c.http.Do(req)
	if err != nil {
		return 0, fmt.Errorf("datatransfer: snapshot request: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()

	if resp.StatusCode != http.StatusNoContent && resp.StatusCode != http.StatusOK {
		return 0, fmt.Errorf("datatransfer: snapshot: unexpected status %s", resp.Status)
	}
	return parseGeneration(resp.Header), nil
}

// Snapshot packs srcDir into a tar and uploads it to url in one step. It composes
// PackSnapshot + UploadSnapshot for callers that do not need to release a quiesce
// bracket between pack and upload (e.g. the stopped-id path and e2e tests).
func (c *Client) Snapshot(ctx context.Context, url, token, srcDir string, baseGeneration uint64, workerID string) (uint64, error) {
	spoolPath, cleanup, err := c.PackSnapshot(ctx, srcDir)
	if err != nil {
		return 0, err
	}
	defer cleanup()
	return c.UploadSnapshot(ctx, url, token, spoolPath, baseGeneration, workerID)
}

// unpackAndSwap unpacks the tar stream into a fresh temp sibling of destDir, then
// atomically swaps it into place (issue #772). Unpacking into a brand-new tree —
// rather than over the retained scratch — gives REPLACE semantics (files deleted
// upstream do not survive) and means a symlink a previous run planted in destDir
// is never traversed (the destination tree has no pre-existing entries). The
// generation marker, whose content is marker, is written into the temp tree BEFORE
// the swap-in rename (issue #917) so it is atomic with the new destDir (issue #763).
//
// The temp dir is a dot-prefixed sibling in destDir's parent (the scratch root).
// ScanHeldServers (scratchscan.go) skips the .displaced-<id> sibling and never
// reports a .hydrate-* temp leftover as a held server it assigned, so a
// crash-leftover .hydrate-* sibling is never matched; a stale one is also reclaimed
// by the next hydrate's leftover sweep below (if the id is re-placed here), by
// the post-final-snapshot scratch GC, which sweeps this id's .hydrate-<id>-* siblings
// BEFORE removing scratchDir/<id> once the stopped-id final snapshot publishes
// (issue #766/#841/#842/#3167, instancemanager.removeScratch), and — for an id that
// never comes back, which none of those reach — by the boot reclaim
// (instancemanager.ReclaimHydrateLeftovers, issue #3167).
//
// Displaced-tree retention (issue #906): the old working set this hydrate replaces
// is NOT deleted — it is renamed aside to the per-server .displaced-<id> sibling.
// When the final stop snapshot definitively failed (e.g. refused by an integrity
// gate, #905), #845 retained the scratch precisely so the only copy of the world
// survives; deleting it here on the next start's hydrate would destroy that copy.
// Moving it aside keeps it recoverable by an operator after such an incident. The
// displaced tree is dot-prefixed so it is never mistaken for a live scratch:
// ScanHeldServers skips the .displaced-<id> prefix (scratchscan.go) so it is never
// reported as a held server. At most one displaced tree exists per server, and it is
// GC'd on the next SUCCESSFUL snapshot for this id, the moment the store provably
// supersedes it (instancemanager.sweepDisplaced, mirroring the #845 GC-on-success
// pattern).
//
// OLDEST-WINS when the slot is already occupied (issue #2278): a hydrate that finds a
// .displaced-<id> already there KEEPS it and discards the working set it just displaced.
// The rule rests on one near-provable fact — every successful snapshot for this id calls
// sweepDisplaced, so a surviving .displaced-<id> means ZERO successful snapshots since it
// was created. The exception to that is a CLASS, not a single case: a snapshot whose
// SWEEP did not remove the tree. Three deliberate routes reach it — the running-id caller
// declines before the sweep starts, because the working dir is no longer provably the tree
// it packed (issue #2291); the sweep renames the tree out of the slot, re-checks that same
// pin, finds the working dir replaced and puts the tree BACK (issue #3118); or another
// sweep for this id already holds the id's slot claim, so this one declines without
// renaming (issue #3118, PR #3121). A survivor from any of them MAY hold a published
// prefix plus the delta since that pack, which is why oldest-wins keeps it — a successful
// snapshot is not proof the tree is redundant. Otherwise both trees are
// unpublished branches, and the discarded one can be strictly NEWER; the swap emits a
// WARN naming both paths because of that. The rationale and the rejected alternatives
// are in the swap block below and in issue #2278.
//
// Crash safety (park-aside-first swap): the temp tree is built fully (including the
// generation marker, issue #917) before any rename. When a live destDir is present, the
// swap then does, in order, (1) park the live destDir aside — DIRECTLY at .displaced-<id>
// when that slot is free, so the recovery copy is never left under a .hydrate-<id>-* name
// the NEXT hydrate's sweepHydrateLeftovers would delete (issue #910); at a
// .hydrate-<id>-superseded-* name when the slot is occupied, because oldest-wins retains
// what is already there and this set is the one elected to be dropped — and (2) rename
// temp -> destDir. On a (2) failure the parked set is renamed straight back, so the
// failure loses nothing. On success the parked set is deleted only in the
// slot-was-occupied case, and only while the slot is still occupied; a slot a concurrent
// sweep emptied receives the set instead (issue #3112) (best-effort).
//
// A crash between (1) and (2) leaves destDir absent but every copy on disk: the parked
// set, any retained .displaced-<id>, and the new tree at the temp name. Nothing is lost —
// the next start re-hydrates (the missing destDir reports as "holding nothing"), the temp
// and superseded leftovers are swept, and the retained .displaced-<id> tree, which no
// hydrate-time sweep touches, stays recoverable until the next SUCCESSFUL snapshot GCs it.
// That converges on exactly the state a clean run produces.
//
// A retained .displaced-<id> is never renamed and never unlinked by this path, so its
// survival needs NO fsync at all: no power loss anywhere in the swap can roll it into a
// missing state. Only the parked-aside rename and the swap-in depend on the fsyncDir
// below. Invariant: from the moment destDir is parked aside, the world it held always
// exists under some name until the swap-in provably succeeds.
//
// Nothing at .displaced-<id> is touched unless a live destDir exists to displace. If
// destDir is ABSENT (this very crash window from a prior interrupted hydrate), the
// existing .displaced-<id> may be the ONLY copy of the world; this hydrate has nothing to
// displace and leaves it untouched, so re-running the interrupted hydrate never destroys
// the recovery copy (issue #910).
//
// Generation marker atomicity (issue #917): the generation marker is written into the
// temp tree BEFORE the swap-in rename so it is atomic with the new destDir. A crash
// after swap-in but before a post-swap marker write would leave a destDir with no
// marker — the API reads gen 0 and re-dispatches hydrate, and that spurious retry
// discards this working set whenever a .displaced-<id> is retained (issue #2278).
// Writing it pre-swap closes that window.
//
// A failure before the swap's first rename, (1) or, with destDir absent, (2), wraps
// scratchformat.ErrBeforeSwap: destDir is as it was (issue #4041). One from that rename
// on does not, since destDir may then be absent or the new tree.
func unpackAndSwap(r io.Reader, destDir string, marker []byte, log *slog.Logger) (err error) {
	swapBegan := false
	defer func() {
		if err != nil && !swapBegan {
			err = beforeSwap(err)
		}
	}()
	parent := filepath.Dir(destDir)
	if err := os.MkdirAll(parent, 0o750); err != nil {
		return err
	}
	// Reclaim any temp/trash siblings a previous crashed hydrate left behind before
	// allocating new ones, so they never accumulate.
	sweepHydrateLeftovers(parent, filepath.Base(destDir))

	tmpDir, err := os.MkdirTemp(parent, hydrateTmpPrefix(destDir)+"*")
	if err != nil {
		return err
	}
	// Best-effort cleanup of the temp tree: harmless once it has been renamed into
	// place (RemoveAll on a now-absent path is a no-op).
	defer func() { _ = os.RemoveAll(tmpDir) }()

	// Everything below the temp dir is named relative to this descriptor, never by
	// its joined path (issue #3341): the temp dir's own path can be of any length,
	// and a member at the snapshot's path limit joined to it can be longer than
	// PATH_MAX.
	var tmpFd int
	if err := ignoringEINTR(func() (err error) {
		tmpFd, err = unix.Open(tmpDir, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
		return err
	}); err != nil {
		return &os.PathError{Op: "open", Path: tmpDir, Err: err}
	}
	defer func() { _ = unix.Close(tmpFd) }()

	if err := unpackTar(r, tmpFd); err != nil {
		return err
	}

	// Write the generation marker into the temp tree BEFORE the swap-in rename
	// (issue #917): the marker must be atomic with the new destDir so a crash after
	// swap-in never leaves a destDir with no marker. Without this, the API reads
	// gen 0 and re-dispatches hydrate, and that spurious retry discards this working
	// set whenever a .displaced-<id> is retained (issue #2278). writeFile fsyncs the
	// contents; fsyncTree below makes the dir entry durable.
	if err := writeFile(tmpFd, scratchformat.GenerationMarkerFile, bytes.NewReader(marker), 0o640); err != nil {
		return err
	}

	// Durability ordering (issue #787): make the fully built temp tree durable
	// BEFORE the swap renames. unpackTar already fsynced each file's contents; this
	// fsyncs every directory in the tree so the dir entries (the names pointing at
	// those files) are durable too. A power loss after the swap must never persist
	// the new destDir and the generation marker over a tree whose files or names are
	// not yet on disk — the #767 skip gate would boot that torn world.
	if err := fsyncTree(tmpFd, "."); err != nil {
		return err
	}

	// Displace-first swap (issue #906/#910/#917): move the old working set ASIDE
	// BEFORE swapping the new tree in. When the .displaced-<id> slot is free the aside
	// name IS that recovery name, so the old world is never parked under an intermediate
	// trash name a later sweep would delete. The displaced tree is the only copy of the
	// world whenever the final stop snapshot definitively failed and #845 retained the
	// scratch for recovery; it is GC'd only on the next SUCCESSFUL snapshot
	// (instancemanager.sweepDisplaced).
	//
	// Superseded-set deferral (issue #917 bug 2, #2278): the live working set is parked
	// ASIDE, never deleted, before the swap-in. Whichever name it is parked under, a
	// swap-in failure renames it straight back, so no path deletes a world before the
	// replacement is provably in place.
	//
	// Disk cost of that deferral: THREE world-sized copies of this one server — the
	// unpacked temp tree, the retained .displaced-<id>, and the live set parked aside
	// until the swap-in succeeds — are live ACROSS the swap. Scratch capacity planning
	// must budget for it through swap completion (STORAGE.md Section 4.6).
	displaced := displacedDir(destDir)
	asideAt := ""      // where the live destDir was parked; empty when there was nothing to displace
	dropAside := false // true when asideAt is the sweepable name, i.e. an older displaced tree is being kept
	if _, err := os.Lstat(destDir); err == nil {
		// A live working set is present to displace.
		//
		// OLDEST-WINS (issue #2278). When .displaced-<id> is already occupied, the
		// existing tree is KEPT — never renamed, never removed by this path — and the
		// set this hydrate displaces is parked under a sweepable name and dropped once
		// the swap-in succeeds, provided the kept tree is still there (issue #3112, at the
		// drop below).
		//
		// What that choice rests on, precisely: every snapshot that succeeds ON THIS
		// WORKER for this id calls sweepDisplaced, so a .displaced-<id> still present at
		// hydrate time means the retained tree was not published from here — bar the class
		// where a snapshot's SWEEP did not remove the tree, which three deliberate routes
		// reach: a running-id snapshot declines before the sweep starts, because the working
		// dir is no longer provably the tree it packed (issue #2291); the sweep re-checks
		// that pin after renaming the tree out of the slot, finds the working dir replaced
		// and puts the tree back (issue #3118); or another sweep for this id holds the id's
		// slot claim, so this one declines without renaming (issue #3118). A survivor from
		// any of them may hold a published prefix plus the delta since that pack. The scope
		// matters — sweepDisplaced only ever walks this Worker's scratch, so a snapshot
		// that succeeded for this id on ANOTHER Worker (an A->B->A re-placement) leaves
		// this tree in place. The tree can therefore be arbitrarily old even while the id
		// snapshotted successfully elsewhere; what stays true is that a success on B
		// publishes B's set, never this tree.
		//
		// What it does NOT rest on: it is NOT true that the set being displaced is
		// "merely the store copy" and therefore cheap. It is the store copy PLUS
		// everything Minecraft wrote since, and by the very argument above none of that
		// progression was published either. BOTH trees are unpublished branches and the
		// one dropped here can be strictly NEWER (e.g. an operator's restore_backup bumps
		// the store generation, so the skip gate does not skip, and this hydrate discards
		// days of unsnapshotted play while retaining the older tree). That is the accepted
		// cost of the policy, chosen because the alternative loses the intact world in the
		// torn-world case (#834: a torn destDir advertises generation 0, a hydrate is
		// dispatched, and newest-wins would retain the torn tree over an intact older one).
		// The WARN below names both paths so the cost is never silent.
		//
		// Deliberately NOT health-aware: no fsck, no mtime comparison to pick the "better"
		// tree. That is option C in issue #2278 and was rejected — do not "improve" this
		// into it.
		info, held, slotErr := displacedSlotHoldsWorkingSet(displaced)
		if slotErr != nil {
			return slotErr
		}
		if held {
			log.Warn("hydrate: an older displaced recovery tree already exists; keeping it and discarding the working set this hydrate replaces (oldest-wins, issue #2278; see STORAGE.md Section 4.6)",
				"server_id", filepath.Base(destDir),
				"retained", displaced,
				"retained_mtime", info.ModTime().UTC().Format(time.RFC3339),
				"discarded", destDir)
			aside, mkErr := os.MkdirTemp(parent, hydrateTmpPrefix(destDir)+"superseded-*")
			if mkErr != nil {
				return mkErr
			}
			// MkdirTemp creates the dir; remove it so Rename can use the name.
			_ = os.Remove(aside)
			asideAt, dropAside = aside, true
		} else {
			// The slot is free (or held only junk, already cleared): take the ordinary
			// displace path, which parks the live set DIRECTLY at .displaced-<id> — never
			// under an intermediate name a later sweep would delete (issue #910).
			asideAt = displaced
		}
		swapBegan = true
		if err := asideRename(destDir, asideAt); err != nil {
			return err
		}
	} else if !os.IsNotExist(err) {
		return err
	}
	swapBegan = true
	if err := swapRename(tmpDir, destDir); err != nil {
		if asideAt != "" {
			// Restore the live working set so the failure does not lose it. If this
			// restore itself fails the set still survives under asideAt, and any retained
			// .displaced-<id> was never touched, so no state here has zero copies.
			//
			// Note this is why the WARN above is phrased as intent: on this path the
			// discard does not actually happen.
			_ = os.Rename(asideAt, destDir)
		}
		return err
	}
	// Swap succeeded. When an older displaced tree was retained instead, the set parked
	// aside is the one the policy elected to drop. Best-effort: a failure here leaks a
	// .hydrate-<id>-* tree that every sweeper reclaims later.
	//
	// The slot is re-checked first (issue #3112): the drop is justified only by the
	// retained tree still being there, and a running-id sweep, which takes no per-id
	// reservation, can have renamed it away since the check above — its identity pin
	// passes until destDir was parked aside. Dropping regardless would leave no local
	// tree. An emptied slot receives the parked set instead, the outcome this hydrate
	// reaches when the sweep lands before its check. A slot that is neither provably
	// occupied nor provably empty, or a failed re-park, leaves the set under its superseded
	// name, which the next leftover sweep removes: no worse than the unconditional drop
	// this replaces, and never a delete on a guess.
	if dropAside {
		if _, err := os.Lstat(displaced); err == nil {
			_ = os.RemoveAll(asideAt)
		} else if os.IsNotExist(err) && os.Rename(asideAt, displaced) == nil {
			log.Info("hydrate: the retained displaced tree was swept by a concurrent snapshot before the discard; keeping the replaced working set in its slot instead (issue #3112)",
				"server_id", filepath.Base(destDir),
				"retained", displaced)
		}
	}
	// fsync the scratch root so BOTH swap renames (the displace-aside and the swap-in),
	// and a re-park above, are durable: a power loss must not roll the displace rename
	// back, and the marker the caller writes next (writeGeneration, also fsynced) can
	// then never become durable before the destDir tree it describes (issue #787).
	if err := fsyncParent(parent); err != nil {
		return err
	}
	return nil
}

// displacedSlotHoldsWorkingSet reports whether the .displaced-<id> slot holds a
// retainable recovery tree, returning its FileInfo for the discard WARN. Junk in the
// slot — a regular file, a symlink, an empty directory, or a directory holding only
// Worker-private generation-marker state — is cleared (best-effort) and reported as NOT
// holding a working set.
//
// The guard exists because oldest-wins (issue #2278) reads the slot as a DECISION, not
// as an obstacle: under the previous newest-wins policy junk was simply overwritten,
// whereas here a slot that merely looks occupied would make the hydrate preserve garbage
// and destroy a real world.
//
// "Holds a working set" is deliberately the predicate the rest of the codebase already
// uses — instancemanager.hasWorkingSet: at least one child that is NOT the generation
// marker, matched by PREFIX so writeGeneration's ".mcsd_generation-XXXX" temp siblings
// count as marker state too (issues #2279/#2283/#834). Reusing it matters because a
// marker-only directory is ROUTINE, not exotic: a 204 hydrate returns without creating
// destDir and the caller's writeGeneration then creates <scratch>/<id> holding only the
// marker, which hasWorkingSet reports as not-held — so the next 200 hydrate parks that
// world-less directory at .displaced-<id> by the ordinary path. Retaining it over a real
// world would be exactly the loss this guard exists to prevent.
//
// This is NOT a health check on the retained world (option C in #2278, rejected): it
// applies the existing "holds a working set" test, and inspects nothing inside the world.
//
// Reading the slot by name is sound only because it never holds a tree mid-removal:
// instancemanager.sweepDisplaced renames the tree out of the slot before traversing it
// (issue #2799), so this check finds the whole tree or nothing. Were the tree removed in
// place, a check landing mid-traversal would read the half-deleted tree as occupied and
// retain it over the live set. The junk clear below is the one remaining in-place
// removal of the slot, and it is safe: it only ever removes a non-directory, an empty
// directory or a marker-only one, so any part-way state reads as junk too, and the
// hydrate runs under its per-id reservation, so no other hydrate reads the slot meanwhile.
//
// Clearing junk loses nothing and is required anyway: renaming a directory onto an
// existing FILE fails with ENOTDIR, so the ordinary displace path could not proceed
// otherwise. Unlike hasWorkingSet — which answers false when it cannot read, the safe
// direction for advertising held servers — an unexpected error here is RETURNED and
// fails the hydrate. Nothing is deleted and nothing is discarded on that path, and a
// failed hydrate is simply retried (STORAGE.md Section 4.6); silently reclassifying a
// transient EACCES/EMFILE into "discard the live working set" is not an acceptable
// trade for a durability decision.
func displacedSlotHoldsWorkingSet(displaced string) (os.FileInfo, bool, error) {
	info, err := os.Lstat(displaced)
	if os.IsNotExist(err) {
		return nil, false, nil
	}
	if err != nil {
		return nil, false, err
	}
	if info.IsDir() {
		entries, readErr := readDir(displaced)
		if readErr != nil {
			return nil, false, readErr
		}
		for _, e := range entries {
			if !strings.HasPrefix(e.Name(), scratchformat.GenerationMarkerFile) {
				return info, true, nil
			}
		}
	}
	_ = os.RemoveAll(displaced)
	return nil, false, nil
}

// displacedDir is the per-server path the swap moves a displaced old working set to
// (issue #906): a dot-prefixed sibling of destDir so it cannot collide with a
// server-id scratch dir and is never matched to an assigned id by the API. One per
// server (no random suffix): the name is written only when the slot is free, so exactly
// one displaced tree per server exists at any time (issue #2278).
func displacedDir(destDir string) string {
	return filepath.Join(filepath.Dir(destDir), displacedPrefix+filepath.Base(destDir))
}

// displacedPrefix is the dot-prefixed name prefix for a displaced old working set
// (issue #906), kept aside by a hydrate and GC'd on the next successful snapshot for
// the server (instancemanager.sweepDisplaced).
const displacedPrefix = ".displaced-"

// swapRename is the final temp->destDir swap rename, indirected through a package
// var so a test can force it to fail and exercise the displaced-restore path (the swap
// renames within one parent dir are symmetric, so there is no static-perms way to
// fail only this one). Production always uses os.Rename.
var swapRename = os.Rename

// beforeSwap marks err as a hydrate failure from before the swap's first rename, which
// left the working dir as it was (scratchformat.ErrBeforeSwap, issue #4041).
func beforeSwap(err error) error {
	return fmt.Errorf("%w (%w)", err, scratchformat.ErrBeforeSwap)
}

// asideRename is the rename that parks the live working set aside before the swap-in,
// and fsyncParent the scratch root's fsync after the swap. Both go through a package
// var so a test can fail each of them (issue #4041), for the reason swapRename does.
// Production always uses os.Rename and fsyncDir.
var (
	asideRename = os.Rename
	fsyncParent = fsyncDir
)

// readDir lists a directory by path. displacedSlotHoldsWorkingSet reads the
// .displaced-<id> slot through it, so a test can inject a permission failure on
// the slot without a chmod fixture that would silently stop testing anything when
// the suite runs as root (issue #2278). Production always uses os.ReadDir.
var readDir = os.ReadDir

// fsyncTree fsyncs every directory in the tree rooted at rel below the directory
// behind rootFd (post-order, so a child dir is durable before its parent's entry
// for it). File contents are already fsynced as written (writeFile); this makes
// the directory entries durable so a crash cannot lose a just-created name. Issue
// #787. Each directory is named relative to rootFd (issue #3341), and is open only
// while it is listed or synced, so the walk holds no descriptor per level.
func fsyncTree(rootFd int, rel string) error {
	dir, err := openDirAt(rootFd, rel)
	if err != nil {
		return err
	}
	entries, err := dir.ReadDir(-1)
	_ = dir.Close()
	if err != nil {
		return err
	}
	for _, e := range entries {
		if e.IsDir() {
			if err := fsyncTree(rootFd, path.Join(rel, e.Name())); err != nil {
				return err
			}
		}
	}
	if dir, err = openDirAt(rootFd, rel); err != nil {
		return err
	}
	defer func() { _ = dir.Close() }()
	return dir.Sync()
}

// ignoringEINTR calls fn again for as long as it fails with EINTR, as the os
// package does around its own system calls, and returns its first other
// outcome. The hydrate's *at calls go through it, and so do the snapshot walk's
// root open and stats, so a scratch filesystem that interrupts them (FUSE, NFS,
// CIFS) fails a hydrate or a snapshot no more often than the os calls they
// replaced did.
func ignoringEINTR(fn func() error) error {
	for {
		if err := fn(); !errors.Is(err, unix.EINTR) {
			return err
		}
	}
}

// openDirAt opens the directory rel below the directory behind rootFd.
func openDirAt(rootFd int, rel string) (*os.File, error) {
	var fd int
	if err := ignoringEINTR(func() (err error) {
		fd, err = unix.Openat(rootFd, rel, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
		return err
	}); err != nil {
		return nil, &os.PathError{Op: "openat", Path: rel, Err: err}
	}
	return os.NewFile(uintptr(fd), rel), nil
}

// fsyncDir fsyncs a directory so renames/creates within it are durable. The dir is
// opened read-only (the only mode a directory fsync needs).
func fsyncDir(dir string) error {
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer func() { _ = d.Close() }()
	return d.Sync()
}

// hydrateTmpPrefix is the dot-prefixed name prefix for the per-hydrate temp dir,
// derived from destDir's basename so a crash leftover is recognizable and the
// leftover sweep can match it.
func hydrateTmpPrefix(destDir string) string {
	return scratchformat.HydratePrefix + filepath.Base(destDir) + "-"
}

// sweepHydrateLeftovers removes temp/trash dirs a previous crashed hydrate for the
// same server left in parent. It is best-effort: a removal failure is ignored (the
// stale dir is harmless — ScanHeldServers never matches it to an assigned id).
func sweepHydrateLeftovers(parent, serverID string) {
	entries, err := os.ReadDir(parent)
	if err != nil {
		return
	}
	prefix := scratchformat.HydratePrefix + serverID + "-"
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), prefix) {
			_ = os.RemoveAll(filepath.Join(parent, e.Name()))
		}
	}
}

// unpackTar extracts a tar stream into the directory behind destFd, rejecting any
// member whose path escapes it (absolute paths, "..", and link members). This
// mirrors the API-side filter="data" sandbox. Every member is created by its last
// name relative to its parent directory's descriptor, which openDirAllAt reaches
// from destFd without following a link at any directory on the way (issue
// #3940); a member's path is never joined to destFd's own (issue #3341), so the
// length of the directory's path does not count against a member's.
//
// The archive must end at its end-of-archive marker, two zero blocks (issue
// #4812). archive/tar also reports io.EOF, its clean end, for an archive cut at
// a member boundary, inside a member's padding, after one zero block, or after
// an extended header before its member's own header: a hydrate the API cut
// short after its headers is refused here rather than swapped in.
func unpackTar(r io.Reader, destFd int) error {
	body := &zeroTail{r: r}
	tr := tar.NewReader(body)
	for {
		// Only what Next reads may count as the end marker: the rest of the
		// current member's data, which can end in zeros of its own, is read
		// before the count starts.
		if _, err := io.Copy(io.Discard, tr); err != nil {
			return err
		}
		body.zeros = 0
		header, err := tr.Next()
		if err == io.EOF {
			if body.zeros < tarEndMarkerSize {
				return errors.New("datatransfer: the archive ends before its end-of-archive marker")
			}
			return nil
		}
		if err != nil {
			return err
		}

		target, err := safeRel(header.Name)
		if err != nil {
			return err
		}

		// Leave out every root member the snapshot walk leaves out (walkInto): a
		// root entry named with the generation marker's prefix is Worker-private
		// by name, never part of the world (issue #3433). A stored working set can
		// still hold one — planted at rest before the API reserved the name — and
		// unpacked as a directory it took the marker's name, so the marker write
		// below failed with EISDIR and every hydrate failed with it.
		if isRootGenerationMarkerMember(header.Name) {
			continue
		}

		switch header.Typeflag {
		case tar.TypeDir:
			if err := checkMemberBounds(target, true); err != nil {
				return err
			}
			dirFd, err := openDirAllAt(destFd, target)
			if err != nil {
				return err
			}
			_ = unix.Close(dirFd)
		case tar.TypeReg:
			if err := checkMemberBounds(target, false); err != nil {
				return err
			}
			dirFd, err := openDirAllAt(destFd, path.Dir(target))
			if err != nil {
				return err
			}
			err = writeFile(dirFd, target, tr, os.FileMode(header.Mode))
			_ = unix.Close(dirFd)
			if err != nil {
				return err
			}
		case tar.TypeSymlink, tar.TypeLink:
			// Reject links outright: a symlink/hardlink is the classic escape
			// vector, and a Minecraft working set has no legitimate need for one.
			return fmt.Errorf("datatransfer: refusing link member %q", header.Name)
		default:
			// Skip devices, fifos, and other special members; they are never part
			// of a legitimate working set.
			continue
		}
	}
}

// tarEndMarkerSize is the size of the tar end-of-archive marker: two zero blocks.
const tarEndMarkerSize = 2 * 512

// zeroTail is a reader that counts the zero bytes ending what was read through
// it since zeros was last set to 0 (issue #4812).
type zeroTail struct {
	r     io.Reader
	zeros int
}

func (z *zeroTail) Read(p []byte) (int, error) {
	n, err := z.r.Read(p)
	last := n - 1
	for last >= 0 && p[last] == 0 {
		last--
	}
	if last < 0 {
		z.zeros += n
	} else {
		z.zeros = n - 1 - last
	}
	return n, err
}

// checkMemberBounds refuses a member the snapshot walk would refuse to pack (issue
// #3976): one in a directory deeper than maxPackDepth, or one whose path is longer
// than maxMemberPath. target is the member's clean path (safeRel) and isDir says
// whether it is a directory. Depth is counted as the walk counts it: the root is
// level 0 and only directories count, so a directory's last component is a level
// and a file's is not. A tree the walk cannot pack would start and then never
// snapshot, so the hydrate refuses it whole, before its swap.
func checkMemberBounds(target string, isDir bool) error {
	depth := strings.Count(target, "/")
	if isDir {
		depth++
	}
	if depth > maxPackDepth {
		return fmt.Errorf("datatransfer: member %q is nested deeper than %d directories: %w",
			target, maxPackDepth, scratchformat.ErrMemberNameRefused)
	}
	if scratchformat.PathBytes(target) > maxMemberPath {
		return fmt.Errorf("datatransfer: member path is longer than %d bytes at %q: %w",
			maxMemberPath, target, scratchformat.ErrMemberNameRefused)
	}
	return nil
}

// isRootGenerationMarkerMember reports whether a tar member lies at or under a
// root entry whose name starts with the generation marker's — the same prefix
// match walkInto excludes from a snapshot. Called only on a name safeRel
// accepted, so there is no ".." component to clean away.
func isRootGenerationMarkerMember(name string) bool {
	first, _, _ := strings.Cut(path.Clean(filepath.ToSlash(name)), "/")
	return strings.HasPrefix(first, scratchformat.GenerationMarkerFile)
}

// writeFile creates target, copies the member body into it, and fsyncs the
// contents before close (issue #787): the unpacked tree is swapped into place with
// renames, and a rename only orders metadata — without this fsync a power loss
// could persist the swap (and the generation marker) while a just-written file is
// still all zeros or truncated, and the #767 skip gate would then boot that torn
// world. fsyncing per file as it is written keeps the cost proportional to the data
// already streamed (one extra flush per file, not a re-read of the whole tree); the
// per-dir entries are made durable by a single recursive dir-fsync after unpack.
//
// dirFd is the directory that holds target, and only target's last name is
// opened relative to it (issue #3940); target labels errors.
func writeFile(dirFd int, target string, src io.Reader, mode os.FileMode) error {
	if mode == 0 {
		mode = 0o640
	}
	// O_EXCL creates the name or fails with EEXIST (issue #3940): whatever is
	// already at it — a symlink, dangling or not, or a hard link to a file outside
	// the tree — is never opened, so nothing is written through it. The unpack
	// target is a brand-new temp tree, and neither the Worker's pack nor the API's
	// emits a member name twice, so a hydrate meets no such entry; this keeps the
	// write self-defending all the same.
	var fd int
	if err := ignoringEINTR(func() (err error) {
		fd, err = unix.Openat(dirFd, path.Base(target), unix.O_CREAT|unix.O_EXCL|unix.O_WRONLY|unix.O_CLOEXEC, uint32(mode.Perm()))
		return err
	}); err != nil {
		return &os.PathError{Op: "open", Path: target, Err: err}
	}
	out := os.NewFile(uintptr(fd), target)
	defer func() { _ = out.Close() }()
	if _, err := io.Copy(out, src); err != nil {
		return err
	}
	if err := out.Sync(); err != nil {
		return err
	}
	return out.Close()
}

// safeRel returns name as a clean path relative to the unpack root ("." for the
// root itself). Absolute paths and any ".." component are rejected outright (not
// clamped), mirroring the API-side filter="data" discipline; a relative path with
// no ".." component cannot clean to one that leaves the root.
func safeRel(name string) (string, error) {
	slashed := filepath.ToSlash(name)
	if path.IsAbs(slashed) {
		return "", fmt.Errorf("datatransfer: refusing absolute member %q", name)
	}
	for _, part := range strings.Split(slashed, "/") {
		if part == ".." {
			return "", fmt.Errorf("datatransfer: refusing path escape %q", name)
		}
	}
	return path.Clean(slashed), nil
}

// openDirAllAt opens the directory rel below the directory behind rootFd,
// creating it and any missing parents first, as os.MkdirAll does (mode 0o750),
// and returns its descriptor, which the caller closes.
//
// rel is walked one name at a time from rootFd (issue #3940): each directory is
// opened relative to its parent's descriptor without following a link
// (openDirBeneath), and a missing one is created by its single name relative to
// that descriptor, then opened the same way. A symlink at any directory on the
// path therefore fails the walk instead of redirecting a write, whether it points
// out of rootFd or at another directory inside it. The walk holds at most two
// descriptors at a time.
//
// A mkdirat that answers EEXIST is opened past too: an interrupted one that had
// already created the directory answers so on its EINTR retry. The open is what
// judges the name, refusing a link or anything that is not a directory.
func openDirAllAt(rootFd int, rel string) (int, error) {
	dirFd := rootFd
	for _, name := range strings.Split(rel, "/") {
		op := "open"
		fd, err := openDirBeneath(dirFd, name)
		if errors.Is(err, unix.ENOENT) {
			op = "mkdir"
			err = ignoringEINTR(func() error { return unix.Mkdirat(dirFd, name, 0o750) })
			if err == nil || errors.Is(err, unix.EEXIST) {
				op = "open"
				fd, err = openDirBeneath(dirFd, name)
			}
		}
		if dirFd != rootFd {
			_ = unix.Close(dirFd)
		}
		if err != nil {
			return -1, &os.PathError{Op: op, Path: rel, Err: err}
		}
		dirFd = fd
	}
	return dirFd, nil
}

// openDirBeneath opens the directory name of the directory behind dirFd, refusing
// a symlink at it. The kernel resolves it with openat2 RESOLVE_BENEATH|
// RESOLVE_NO_SYMLINKS, which also refuses a name that would leave dirFd. Where
// openat2 is unavailable (a kernel before Linux 5.6, or a seccomp profile that
// denies it), O_NOFOLLOW refuses the link instead, the fallback
// instancemanager.openParentBeneath takes too.
func openDirBeneath(dirFd int, name string) (int, error) {
	fd, err := openat2Beneath(dirFd, name)
	if !errors.Is(err, unix.ENOSYS) {
		return fd, err
	}
	return nofollow.OpenAt(dirFd, name, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
}

// openat2Beneath is nofollow.Openat2Beneath, held in a variable so a test can
// take the path taken where openat2 is unavailable; production never reassigns
// it.
var openat2Beneath = nofollow.Openat2Beneath

// The snapshot walk (packTar, walkInto, packDir, packRegular) never resolves a
// path below the working-set root (issue #3334). A snapshot is taken of a RUNNING
// server too: its code — which the operator does not control — has the working
// set bind-mounted and can replace any entry at any moment, and under the shipped
// topology the Worker walking it is root. A walk that decided what an entry was
// and then opened it by path would follow a symlink swapped in between the two
// and pack a host file into the snapshot, which a restore then hands to the
// tenant. So, like the hand-over walk (containerdriver/handover.go):
//
//   - the root is opened once; every directory is opened relative to its parent's
//     descriptor with O_NOFOLLOW|O_DIRECTORY, every file relative to its
//     directory's descriptor with O_NOFOLLOW — the refusal of a link and the open
//     are one system call;
//   - what is archived (kind, mode, size) is read with fstat from the descriptor
//     that was opened, i.e. from the very object whose bytes are then copied.
//
// The lstat before the open is only a hint: it picks the open flags and lets the
// walk leave out, unopened, what it never archives. A hint the open then
// contradicts means the entry was replaced in between; it is skipped with a Warn.
//
// What the walk does with each kind of entry (as the path-based walk did, unless
// noted):
//
//   - directory, regular file: archived.
//   - symlink: left out, never read and never followed — a restore rejects link
//     members anyway (unpackTar).
//   - FIFO, socket, device: left out, never opened. One swapped in for a regular
//     file after the hint is opened O_NONBLOCK|O_NOCTTY (so a FIFO without a
//     writer cannot block the snapshot), recognised by fstat, and closed unread.
//   - hard link: each name is archived as an independent regular member holding
//     the file's content; no link member is ever written. A second name is not
//     a way out of the tree for the server: it can only link what it can already
//     read inside its own mount (link(2) does not cross a mount).
//   - an entry that vanishes mid-walk: skipped with a Warn.
//   - a file that changes size mid-copy: see writeRegular.
//
// packOpenDirFlags and packOpenFileFlags are the only flags the walk opens with.
const (
	packOpenDirFlags  = unix.O_RDONLY | unix.O_DIRECTORY | unix.O_NOFOLLOW | unix.O_CLOEXEC
	packOpenFileFlags = unix.O_RDONLY | unix.O_NOFOLLOW | unix.O_NONBLOCK | unix.O_NOCTTY | unix.O_CLOEXEC
)

// maxPackDepth bounds how deep the walk descends. The walk holds one descriptor
// per level, and the tree's shape is the server's to choose: without a bound a
// deliberately deep tree would exhaust the Worker's descriptor table, which every
// other server on the Worker shares. A working set nested deeper fails its
// snapshot (a Minecraft tree is around ten levels deep).
const maxPackDepth = 128

// maxMemberPath is the longest path a snapshot member may have relative to the
// working-set root, counted by scratchformat.PathBytes: the member-name rule's
// path bound (issue #3979), what a 1024-byte object key carries below the API's
// longest key prefix. It is fixed rather than derived from a data root, because
// the Worker that restores a snapshot need not be the one that packed it, and the
// staging directory a hydrate unpacks into can lie under a root of any length
// (issue #3341). The hydrate never joins a member's path to that directory's: it
// creates each member one name at a time from that directory's descriptor
// (unpackTar), and its fsync walk names each directory by its path relative to
// that descriptor (fsyncTree). So the joined path never has to fit in PATH_MAX.
const maxMemberPath = 847

// maxComponentBytes is the longest name one snapshot member may have, in bytes:
// NAME_MAX, the member-name rule's component bound (issue #3976). The walk checks
// it itself rather than leave it to the scratch filesystem's own limit.
const maxComponentBytes = unix.NAME_MAX

// statAt lstats the entry name of the directory behind dirFd (the walk's hint),
// and openAt opens it. Both act relative to a descriptor only. They are variables
// so a test can make an entry vanish, or replace it, at an exact point of the
// walk without racing real filesystem timings; production never reassigns them.
var (
	statAt = func(dirFd int, name string, st *unix.Stat_t) error {
		return unix.Fstatat(dirFd, name, st, unix.AT_SYMLINK_NOFOLLOW)
	}
	openAt = func(dirFd int, name string, flags int) (int, error) {
		for {
			fd, err := unix.Openat(dirFd, name, flags, 0)
			if !errors.Is(err, unix.EINTR) {
				return fd, err
			}
		}
	}
)

// readDirNames lists a directory the walk has open. It is a variable so a test can
// list a name no filesystem it runs on can hold (issue #3976); production never
// reassigns it.
var readDirNames = func(dir *os.File) ([]string, error) { return dir.Readdirnames(-1) }

// packTar writes a tar of srcDir's contents (entries relative to srcDir) into w,
// in a deterministic (lexicographic) order. The Worker-private generation marker
// at the scratch root is excluded (issue #763); nothing else is. log is used to
// emit observability lines for vanished-file skips and cap/pad adjustments. Once
// ctx is done the walk stops before its next entry and every write fails with
// ctx's error.
func packTar(ctx context.Context, srcDir string, w io.Writer, log *slog.Logger) error {
	w = ctxWriter{ctx: ctx, w: w}
	root, err := filepath.Abs(srcDir)
	if err != nil {
		return err
	}
	// The root is the one name resolved by path: it is the Worker's own entry in
	// the scratch root, which the server (confined to what is beneath it) cannot
	// replace.
	var rootFd int
	err = ignoringEINTR(func() (err error) {
		rootFd, err = unix.Open(root, packOpenDirFlags, 0)
		return err
	})
	if errors.Is(err, unix.ENOENT) {
		// An empty/absent working dir snapshots to an empty tar.
		return tar.NewWriter(w).Close()
	}
	if errors.Is(err, unix.ENOTDIR) {
		return fmt.Errorf("datatransfer: snapshot source %q is not a directory", srcDir)
	}
	if err != nil {
		return &os.PathError{Op: "open", Path: srcDir, Err: err}
	}

	tw := tar.NewWriter(w)
	if err := walkInto(ctx, tw, rootFd, "", 0, log); err != nil {
		_ = tw.Close()
		return err
	}
	return tw.Close()
}

// walkInto adds the contents of the directory behind dirFd to tw, recursing in
// lexicographic order for a deterministic-ish archive. It takes ownership of
// dirFd. rel is the directory's slash-separated path below the root ("" for the
// root itself); it names members and labels errors and is never resolved. depth
// is the directory's level below the root. It returns ctx's error before the next
// entry once ctx is done, so an entry that writes nothing to the archive (one left
// out) is not walked past it either.
func walkInto(ctx context.Context, tw *tar.Writer, dirFd int, rel string, depth int, log *slog.Logger) error {
	dir := os.NewFile(uintptr(dirFd), rel)
	defer func() { _ = dir.Close() }()
	names, err := readDirNames(dir)
	if errors.Is(err, unix.ENOENT) {
		// Removed since its open: skipped like a directory gone before the open.
		log.Warn("snapshot: directory vanished between walk and read; skipping",
			"path", rel)
		return nil
	}
	if err != nil {
		return &os.PathError{Op: "readdir", Path: rel, Err: err}
	}
	// Byte order, as os.ReadDir sorted the path-based walk's entries.
	sort.Strings(names)
	for _, name := range names {
		if err := ctx.Err(); err != nil {
			return err
		}
		// Exclude the Worker-private generation marker at the scratch root so it
		// never lands in the authoritative stored working set (issue #763). The match
		// is by PREFIX, not exact name (issue #834): writeGeneration writes the marker
		// atomically via a ".mcsd_generation-XXXX" temp sibling + rename, so a crash
		// before the rename leaves such a temp at the root — an exact-name exclusion
		// would let it leak into the snapshot. It only ever lives at the root, so the
		// root guard keeps a same-prefixed file in a sub-tree (which would be part of
		// the legitimate world) untouched.
		if rel == "" && strings.HasPrefix(name, scratchformat.GenerationMarkerFile) {
			continue
		}
		entryRel := name
		if rel != "" {
			entryRel = rel + "/" + name
		}
		if len(name) > maxComponentBytes {
			return fmt.Errorf("datatransfer: snapshot member name is longer than %d bytes at %q: %w",
				maxComponentBytes, entryRel, scratchformat.ErrMemberNameRefused)
		}
		if scratchformat.PathBytes(entryRel) > maxMemberPath {
			return fmt.Errorf("datatransfer: snapshot member path is longer than %d bytes at %q: %w",
				maxMemberPath, entryRel, scratchformat.ErrMemberNameRefused)
		}

		var hint unix.Stat_t
		if err := ignoringEINTR(func() error { return statAt(dirFd, name, &hint) }); err != nil {
			if errors.Is(err, unix.ENOENT) {
				// The entry vanished between this directory's listing and the lstat
				// (e.g. log rotation, plugin temp cleanup) — a member of the
				// #820/#853/#854 vanish-race family. Skip it with a Warn rather than
				// failing the whole snapshot: by the same argument as those, a world's
				// region files cannot vanish under quiesce (Minecraft never unlinks
				// them mid-write), and a partial-loss of region files is caught
				// downstream by the API missing-region gate (#854).
				log.Warn("snapshot: entry vanished between walk and stat; skipping",
					"path", entryRel)
				continue
			}
			return &os.PathError{Op: "stat", Path: entryRel, Err: err}
		}
		switch hint.Mode & unix.S_IFMT {
		case unix.S_IFDIR:
			err = packDir(ctx, tw, dirFd, name, entryRel, depth+1, log)
		case unix.S_IFREG:
			err = packRegular(tw, dirFd, name, entryRel, log)
		default:
			// Symlinks and special files: a legitimate working set is plain files
			// and dirs. They are left out without being opened.
		}
		if err != nil {
			return err
		}
	}
	return nil
}

// packDir archives the directory name of the directory behind parentFd, then
// everything beneath it. depth is the level of the directory being archived.
func packDir(ctx context.Context, tw *tar.Writer, parentFd int, name, rel string, depth int, log *slog.Logger) error {
	if depth > maxPackDepth {
		return fmt.Errorf("datatransfer: snapshot source is nested deeper than %d directories at %q: %w",
			maxPackDepth, rel, scratchformat.ErrMemberNameRefused)
	}
	// Open before writing the header, so the member describes the directory that
	// is then walked.
	fd, err := openAt(parentFd, name, packOpenDirFlags)
	if err != nil {
		switch {
		case errors.Is(err, unix.ENOENT):
			// The directory vanished between the parent's walk and this open
			// (rotated log dirs, plugin temp dirs) — the directory analog of the
			// #853 file-vanish race. Skip the subtree with a Warn rather than
			// failing the whole snapshot: by the same argument as #853 this is a
			// non-world dir (a world's region dirs cannot vanish under quiesce —
			// Minecraft never unlinks them mid-write), and a partial-loss of region
			// files is now caught downstream by the API missing-region gate (#854).
			log.Warn("snapshot: directory vanished between walk and read; skipping",
				"path", rel)
			return nil
		case errors.Is(err, unix.ENOTDIR), errors.Is(err, unix.ELOOP):
			// No longer a directory: replaced since the hint by a symlink (refused,
			// not followed) or by a file.
			log.Warn("snapshot: entry changed type between stat and open; skipping",
				"path", rel)
			return nil
		}
		return &os.PathError{Op: "open", Path: rel, Err: err}
	}
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		_ = unix.Close(fd)
		return &os.PathError{Op: "stat", Path: rel, Err: err}
	}
	if err := tw.WriteHeader(&tar.Header{
		Name:     rel + "/",
		Typeflag: tar.TypeDir,
		Mode:     int64(st.Mode & 0o777),
	}); err != nil {
		_ = unix.Close(fd)
		return err
	}
	return walkInto(ctx, tw, fd, rel, depth, log)
}

// packRegular archives the regular file name of the directory behind dirFd.
func packRegular(tw *tar.Writer, dirFd int, name, rel string, log *slog.Logger) error {
	// Open before writing the header so a vanished file can be skipped cleanly
	// without leaving an uncommitted partial entry in the archive.
	fd, err := openAt(dirFd, name, packOpenFileFlags)
	if err != nil {
		switch {
		case errors.Is(err, unix.ENOENT):
			// File vanished between the walk and the open (e.g. log rotation).
			// Minecraft never unlinks region files mid-write, and quiesce is
			// best-effort (RCON failure leaves the server running unbracketed),
			// so a vanished .mca would not be caught by any downstream integrity
			// gate. Warn so the event clears alerting thresholds if it occurs.
			log.Warn("snapshot: file vanished between walk and open; skipping",
				"path", rel)
			return nil
		case errors.Is(err, unix.ELOOP), errors.Is(err, unix.ENXIO):
			// Replaced since the hint by a symlink (refused, not followed) or by a
			// socket (which cannot be opened).
			log.Warn("snapshot: entry changed type between stat and open; skipping",
				"path", rel)
			return nil
		}
		return &os.PathError{Op: "open", Path: rel, Err: err}
	}
	defer func() { _ = unix.Close(fd) }()

	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return &os.PathError{Op: "stat", Path: rel, Err: err}
	}
	if st.Mode&unix.S_IFMT != unix.S_IFREG {
		// Replaced since the hint by a directory, FIFO or device; nothing is read
		// from it.
		log.Warn("snapshot: entry changed type between stat and open; skipping",
			"path", rel)
		return nil
	}
	return writeRegular(tw, rel, fdReader(fd), st.Size, int64(st.Mode&0o777), log)
}

// fdReader reads a regular file through its raw descriptor. The descriptor keeps
// the O_NONBLOCK it was opened with, which has no effect on a regular file.
type fdReader int

func (fd fdReader) Read(p []byte) (int, error) {
	for {
		n, err := unix.Read(int(fd), p)
		switch {
		case errors.Is(err, unix.EINTR):
			continue
		case err != nil:
			return 0, err
		case n == 0:
			return 0, io.EOF
		}
		return n, nil
	}
}

// writeRegular writes one regular file, read from f, as the tar member rel.
//
// size is what fstat reported on the open file, but the file may grow or shrink
// between that stat and the actual read (e.g. logs/latest.log written by a
// running Minecraft server even while save-off is active).
//
//   - Growth: io.LimitedReader caps the read at Size bytes, so extra bytes that
//     arrive after the header was committed are silently ignored. The cap is
//     logged so a later 422 working_set_corrupt is diagnosable.
//   - Shrink: after the LimitedReader drains the (shorter) file, the remaining
//     byte count is padded with zeros so bytes-written == header.Size (the tar
//     must be internally consistent: header size == bytes in the entry). The
//     pad delta is logged for the same reason.
func writeRegular(tw *tar.Writer, rel string, f io.Reader, size, mode int64, log *slog.Logger) error {
	if err := tw.WriteHeader(&tar.Header{
		Name:     rel,
		Typeflag: tar.TypeReg,
		Mode:     mode,
		Size:     size,
	}); err != nil {
		return err
	}

	// Copy exactly Size bytes: a LimitedReader caps a grown file at Size so the
	// tar writer never sees more bytes than the header declared.
	lr := &io.LimitedReader{R: f, N: size}
	written, err := io.Copy(tw, lr)
	if err != nil {
		return err
	}
	if remaining := size - written; remaining > 0 {
		// File shrank between the walk stat and the copy: pad with zeros so the
		// tar entry equals header.Size (the tar must be internally consistent).
		log.Info("snapshot: file shrank between walk and copy; zero-padded",
			"path", rel, "bytes", remaining)
		if _, err := io.CopyN(tw, zeroReader{}, remaining); err != nil {
			return err
		}
	} else {
		// lr.N reaches 0 when the file had >= Size bytes: either exactly Size
		// (no adjustment) or larger (capped). Peek one byte to distinguish.
		var peek [1]byte
		if n, _ := f.Read(peek[:]); n > 0 {
			log.Info("snapshot: file grew between walk and copy; capped",
				"path", rel, "bytes_declared", size)
		}
	}
	return nil
}

// zeroReader is an infinite source of zero bytes used to pad shrunk files.
type zeroReader struct{}

func (zeroReader) Read(p []byte) (int, error) {
	for i := range p {
		p[i] = 0
	}
	return len(p), nil
}
