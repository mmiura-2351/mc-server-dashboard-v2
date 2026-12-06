package datatransfer

import (
	"archive/tar"
	"bytes"
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/scratchformat"
)

// A hydrate refuses a stored working set its own pack would refuse (issue #3976):
// a directory deeper than maxPackDepth, counted as the walk counts it (the root is
// level 0 and only directories count), or a member path longer than maxMemberPath,
// a file under a directory at that bound included. Such a tree would start and then
// never snapshot. The refusal comes before the swap and names the member-name rule,
// so the working dir keeps the tree it had. A tree at both bounds hydrates.
func TestHydrateRefusesAWorkingSetThePackWouldRefuse(t *testing.T) {
	deepest := strings.Repeat("d/", maxPackDepth) // a directory at the depth bound
	longest := pathOfLength(maxMemberPath)        // a directory at the path bound
	cases := []struct {
		name    string
		member  string
		dir     bool
		refused bool
	}{
		{name: "a directory at the depth bound", member: deepest, dir: true},
		{name: "a file in a directory at the depth bound", member: deepest + "f"},
		{name: "a directory past the depth bound", member: deepest + "d/", dir: true, refused: true},
		{name: "a file in a directory past the depth bound", member: deepest + "d/f", refused: true},
		{name: "a directory at the path bound", member: longest + "/", dir: true},
		{name: "a directory past the path bound", member: pathOfLength(maxMemberPath+1) + "/", dir: true, refused: true},
		// 4,216 bytes, the length the issue reproduced.
		{name: "a file under a directory at the path bound", member: longest + "/" + strings.Repeat("f", 120), refused: true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var buf bytes.Buffer
			tw := tar.NewWriter(&buf)
			hdr := &tar.Header{Name: tc.member, Typeflag: tar.TypeReg, Mode: 0o640}
			if tc.dir {
				hdr = &tar.Header{Name: tc.member, Typeflag: tar.TypeDir, Mode: 0o750}
			}
			if err := tw.WriteHeader(hdr); err != nil {
				t.Fatal(err)
			}
			if err := tw.Close(); err != nil {
				t.Fatal(err)
			}
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				_, _ = w.Write(buf.Bytes())
			}))
			defer srv.Close()
			dest := filepath.Join(t.TempDir(), "server")
			writeTree(t, dest, map[string]string{"server.properties": "live"})

			_, err := New(srv.Client()).Hydrate(context.Background(), srv.URL, "tok", dest, "", plainMarker)

			if !tc.refused {
				if err != nil {
					t.Fatalf("a member of %d bytes must hydrate: %.300v", len(tc.member), err)
				}
				return
			}
			if !errors.Is(err, scratchformat.ErrMemberNameRefused) {
				t.Fatalf("Hydrate = %.300v, want ErrMemberNameRefused", err)
			}
			if !errors.Is(err, scratchformat.ErrBeforeSwap) {
				t.Fatalf("Hydrate = %.300v, want a refusal from before the swap", err)
			}
			assertWorkingDirAsItWas(t, dest, true)
		})
	}
}

// The pack refuses a member whose name is longer than 255 bytes, Linux NAME_MAX,
// with the member-name rule's error (issue #3976), and does not leave that bound
// to the scratch filesystem. A name of 255 bytes packs.
func TestPackRefusesANameLongerThan255Bytes(t *testing.T) {
	work := filepath.Join(t.TempDir(), "work")
	atBound := strings.Repeat("n", maxComponentBytes)
	writeTree(t, work, map[string]string{atBound: "x"})
	if members := packMembers(t, work, slog.Default()); members[atBound] != "x" {
		t.Fatalf("a name of %d bytes must pack, got members %v", maxComponentBytes, members)
	}

	// No filesystem the tests run on holds a longer name, so the listing says it.
	pastBound := strings.Repeat("n", maxComponentBytes+1)
	orig := readDirNames
	readDirNames = func(dir *os.File) ([]string, error) {
		names, err := orig(dir)
		return append(names, pastBound), err
	}
	t.Cleanup(func() { readDirNames = orig })

	err := packTar(context.Background(), work, io.Discard, slog.Default())
	if !errors.Is(err, scratchformat.ErrMemberNameRefused) {
		t.Fatalf("a name of %d bytes must fail the pack with ErrMemberNameRefused, got: %v", maxComponentBytes+1, err)
	}
}
