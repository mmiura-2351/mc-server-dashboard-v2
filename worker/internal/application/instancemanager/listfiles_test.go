package instancemanager

import (
	"context"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"sort"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// listNames returns the entry names of a successful ListFiles result, sorted, so
// assertions do not depend on directory iteration order.
func listNames(t *testing.T, res session.CommandResult) []string {
	t.Helper()
	if !res.Success {
		t.Fatalf("ListFiles result = %+v, want success", res)
	}
	if res.FileListing == nil {
		t.Fatal("FileListing is nil on a successful ListFiles")
	}
	names := make([]string, 0, len(res.FileListing.Entries))
	for _, e := range res.FileListing.Entries {
		names = append(names, e.Name)
	}
	sort.Strings(names)
	return names
}

// The order is the API's at-rest listing's: by code point, folders and files mixed.
func TestListFilesSortsByName(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	want := []string{"Zoo.txt", "cache", "help.yml", "plugins", "server.properties", "world", "world_nether", "é.txt", "\uffee.txt", "\U0001f600.txt"}
	dirs := []string{"cache", "plugins", "world", "world_nether"}
	for _, i := range []int{4, 9, 0, 7, 2, 5, 8, 1, 6, 3} {
		rel := want[i]
		if slices.Contains(dirs, rel) {
			rel += "/file"
		}
		writeWorkingFile(t, m, s1, rel, nil)
	}
	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: ".",
	})
	if !res.Success || res.FileListing == nil {
		t.Fatalf("ListFiles result = %+v, want success with a listing", res)
	}
	var got []string
	for _, e := range res.FileListing.Entries {
		got = append(got, e.Name)
	}
	if !slices.Equal(got, want) {
		t.Fatalf("entries = %q, want %q", got, want)
	}
}

func TestListFilesReturnsEntries(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	writeWorkingFile(t, m, s1, "server.properties", []byte("motd=hi"))
	writeWorkingFile(t, m, s1, "world/level.dat", []byte("data"))

	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: ".",
	})
	if got := listNames(t, res); len(got) != 2 || got[0] != "server.properties" || got[1] != "world" {
		t.Fatalf("entries = %v, want [server.properties world]", got)
	}
	if res.FileListing.Truncated {
		t.Fatal("Truncated set on a small listing")
	}

	// Sizes / types: server.properties is a 7-byte file, world is a directory.
	byName := map[string]session.FileEntry{}
	for _, e := range res.FileListing.Entries {
		byName[e.Name] = e
	}
	if e := byName["server.properties"]; e.Kind != session.FileEntryKindFile || e.Size != 7 {
		t.Fatalf("server.properties entry = %+v, want file size 7", e)
	}
	if e := byName["world"]; e.Kind != session.FileEntryKindDirectory || e.Size != 0 {
		t.Fatalf("world entry = %+v, want dir size 0", e)
	}
}

// Each entry carries its kind: a FIFO and a socket are "other", so
// the browse view does not offer them as files a read would refuse.
func TestListFilesReportsTheKindOfSpecialEntries(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	root := workingRoot(t, m)
	want := map[string]session.FileEntryKind{
		"fifo": session.FileEntryKindOther,
		"sock": session.FileEntryKindOther,
		"link": session.FileEntryKindSymlink,
	}
	plantFifo(t, filepath.Join(root, "fifo"))
	// A unix socket path is limited to ~100 bytes, which a temp root can exceed, so
	// bind it by a short relative name.
	t.Chdir(root)
	sock, err := net.Listen("unix", "sock")
	if err != nil {
		t.Fatalf("planting the socket: %v", err)
	}
	t.Cleanup(func() { _ = sock.Close() })
	if err := os.Symlink("server.properties", filepath.Join(root, "link")); err != nil {
		t.Fatal(err)
	}

	res := handleWithin(t, m, session.Command{CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: "."}, quickBudget)
	if !res.Success {
		t.Fatalf("ListFiles result = %+v, want success", res)
	}

	got := map[string]session.FileEntryKind{}
	for _, e := range res.FileListing.Entries {
		got[e.Name] = e.Kind
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("kinds = %v, want %v", got, want)
	}
}

func TestListFilesEmptyDirReturnsEmptyListing(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	if err := os.MkdirAll(filepath.Join(m.scratchDir, s1, "plugins"), 0o750); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: "plugins",
	})
	if !res.Success || res.FileListing == nil {
		t.Fatalf("ListFiles result = %+v, want success with a listing", res)
	}
	if len(res.FileListing.Entries) != 0 {
		t.Fatalf("entries = %v, want empty", res.FileListing.Entries)
	}
}

func TestListFilesMissingDirIsServerNotFound(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: "nope",
	})
	if res.Success {
		t.Fatal("ListFiles of a missing dir should fail")
	}
	if res.ErrorCode != session.CommandErrorServerNotFound {
		t.Fatalf("ErrorCode = %v, want CommandErrorServerNotFound", res.ErrorCode)
	}
}

func TestListFilesMissingWorkingDirIsServerNotFound(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	// No working dir created at all: listing the root must not error internally.
	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: ".",
	})
	if res.Success {
		t.Fatal("ListFiles of an absent working dir should fail")
	}
	if res.ErrorCode != session.CommandErrorServerNotFound {
		t.Fatalf("ErrorCode = %v, want CommandErrorServerNotFound", res.ErrorCode)
	}
}

func TestListFilesOnRegularFileIsDenied(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	writeWorkingFile(t, m, s1, "server.properties", []byte("motd=hi"))

	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: "server.properties",
	})
	if res.Success {
		t.Fatal("ListFiles of a regular file should be denied")
	}
	if res.ErrorCode != session.CommandErrorFileAccessDenied {
		t.Fatalf("ErrorCode = %v, want FileAccessDenied", res.ErrorCode)
	}
	// A file (not a directory) is its own reason, not invalid_path.
	if res.FileAccessReason != session.FileAccessReasonNotADirectory {
		t.Fatalf("FileAccessReason = %v, want NotADirectory", res.FileAccessReason)
	}
}

func TestListFilesIntermediateSymlinkReasonSymlinkRefused(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	workingDir := filepath.Join(m.scratchDir, s1)
	if err := os.MkdirAll(workingDir, 0o750); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	// An intermediate-component symlink the MC process could plant; the hardened
	// O_NOFOLLOW walk refuses it with ELOOP, distinct from a final-component file.
	outsideDir := t.TempDir()
	if err := os.Symlink(outsideDir, filepath.Join(workingDir, "sub")); err != nil {
		t.Fatalf("symlink: %v", err)
	}

	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: "sub/child",
	})
	if res.Success || res.ErrorCode != session.CommandErrorFileAccessDenied {
		t.Fatalf("ListFiles through an intermediate symlink result = %+v, want FileAccessDenied", res)
	}
	if res.FileAccessReason != session.FileAccessReasonSymlinkRefused {
		t.Fatalf("FileAccessReason = %v, want SymlinkRefused", res.FileAccessReason)
	}
}

func TestListFilesTraversalReasonUnspecified(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: "../escape",
	})
	if res.Success || res.ErrorCode != session.CommandErrorFileAccessDenied {
		t.Fatalf("ListFiles traversal result = %+v, want FileAccessDenied", res)
	}
	// A genuine path denial carries no refined reason, so the API keeps invalid_path.
	if res.FileAccessReason != session.FileAccessReasonUnspecified {
		t.Fatalf("FileAccessReason = %v, want Unspecified", res.FileAccessReason)
	}
}

func TestListFilesTraversalIsDenied(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	for _, bad := range []string{"../escape", "/etc", "a/../../escape"} {
		res := m.Handle(context.Background(), session.Command{
			CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: bad,
		})
		if res.Success {
			t.Fatalf("ListFiles %q should be denied", bad)
		}
		if res.ErrorCode != session.CommandErrorFileAccessDenied {
			t.Fatalf("ListFiles %q ErrorCode = %v, want FileAccessDenied", bad, res.ErrorCode)
		}
	}
}

func TestListFilesSymlinkDirEscapeIsDenied(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	workingDir := filepath.Join(m.scratchDir, s1)
	if err := os.MkdirAll(workingDir, 0o750); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	// A symlink the running MC process could plant, pointing outside the root.
	outsideDir := t.TempDir()
	if err := os.Symlink(outsideDir, filepath.Join(workingDir, "evil")); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: "evil",
	})
	if res.Success {
		t.Fatal("ListFiles through a symlink should be denied")
	}
	if res.ErrorCode != session.CommandErrorFileAccessDenied {
		t.Fatalf("ErrorCode = %v, want FileAccessDenied", res.ErrorCode)
	}
}

func TestListFilesSymlinkChildIsNotFollowed(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	workingDir := filepath.Join(m.scratchDir, s1)
	if err := os.MkdirAll(workingDir, 0o750); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	// A symlink child of the listed dir whose target is a directory. The listing
	// must stat the link itself (AT_SYMLINK_NOFOLLOW), never follow it: the entry
	// reports a symlink with the link's own size (the target path's length).
	target := t.TempDir() // a real directory, to prove it is not followed
	if err := os.Symlink(target, filepath.Join(workingDir, "link")); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: ".",
	})
	if !res.Success || res.FileListing == nil {
		t.Fatalf("ListFiles result = %+v, want success with a listing", res)
	}
	var link *session.FileEntry
	for i := range res.FileListing.Entries {
		if res.FileListing.Entries[i].Name == "link" {
			link = &res.FileListing.Entries[i]
		}
	}
	if link == nil {
		t.Fatalf("entries = %+v, want a 'link' entry", res.FileListing.Entries)
	}
	if link.Kind != session.FileEntryKindSymlink {
		t.Fatalf("symlink child reported kind %v: want a symlink, the target not followed", link.Kind)
	}
	if link.Size != uint64(len(target)) {
		t.Fatalf("symlink size = %d, want %d (the link's own target length)", link.Size, len(target))
	}
}

func TestListFilesBoundedWithTruncationMarker(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	dir := filepath.Join(m.scratchDir, s1, "many")
	if err := os.MkdirAll(dir, 0o750); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	// Past the cap, and past a second read batch, so the listing is clipped.
	for i := 0; i < 2*MaxDirEntries+1; i++ {
		f := filepath.Join(dir, fmt.Sprintf("f%05d", i))
		if err := os.WriteFile(f, nil, 0o640); err != nil {
			t.Fatalf("seed %d: %v", i, err)
		}
	}
	res := m.Handle(context.Background(), session.Command{
		CommandID: "c1", ServerID: s1, Kind: "ListFiles", Path: "many",
	})
	if !res.Success || res.FileListing == nil {
		t.Fatalf("ListFiles result = %+v, want success with a listing", res)
	}
	if len(res.FileListing.Entries) != MaxDirEntries {
		t.Fatalf("entries = %d, want %d (capped)", len(res.FileListing.Entries), MaxDirEntries)
	}
	if !res.FileListing.Truncated {
		t.Fatal("Truncated not set on an over-cap listing")
	}
	for i, e := range res.FileListing.Entries {
		if want := fmt.Sprintf("f%05d", i); e.Name != want {
			t.Fatalf("entry %d = %q, want %q (the clip keeps the first names)", i, e.Name, want)
		}
	}
}
