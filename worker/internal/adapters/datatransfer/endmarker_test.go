package datatransfer

import (
	"archive/tar"
	"bytes"
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/scratchformat"
)

// A hydrate body that does not end at the tar end-of-archive marker is refused
// before the swap (issue #4812). A store read that fails after the API sent its
// headers can cut the body short and still end it cleanly, and Go's archive/tar
// reports io.EOF, the walk's clean end, for a cut at each of these places. The
// Worker must not swap that partial tree in and start the server on it.
func TestHydrateRefusesABodyThatStopsShortOfTheEndMarker(t *testing.T) {
	reg := func(tw *tar.Writer, name string, data []byte) {
		t.Helper()
		if err := tw.WriteHeader(&tar.Header{Name: name, Typeflag: tar.TypeReg, Mode: 0o640, Size: int64(len(data))}); err != nil {
			t.Fatal(err)
		}
		if _, err := tw.Write(data); err != nil {
			t.Fatal(err)
		}
	}
	flush := func(tw *tar.Writer) {
		t.Helper()
		if err := tw.Flush(); err != nil {
			t.Fatal(err)
		}
	}
	// A region file whose data ends in more zero bytes than the end marker holds.
	zeroTailed := append(bytes.Repeat([]byte("r"), 512), make([]byte, 1536)...)
	cases := []struct {
		name string
		// cut writes the archive into buf and returns how many of its bytes the
		// body carries.
		cut func(tw *tar.Writer, buf *bytes.Buffer) int
	}{
		{
			name: "at the boundary after a member whose data ends in zeros",
			cut: func(tw *tar.Writer, buf *bytes.Buffer) int {
				reg(tw, "server.properties", []byte("motd=new"))
				reg(tw, "world/region/r.0.0.mca", zeroTailed)
				flush(tw)
				return buf.Len()
			},
		},
		{
			name: "after a member's data, before its padding",
			cut: func(tw *tar.Writer, buf *bytes.Buffer) int {
				reg(tw, "server.properties", []byte("motd=new"))
				return buf.Len()
			},
		},
		{
			name: "after one zero block",
			cut: func(tw *tar.Writer, buf *bytes.Buffer) int {
				reg(tw, "server.properties", []byte("motd=new"))
				flush(tw)
				buf.Write(make([]byte, 512))
				return buf.Len()
			},
		},
		{
			name: "after a PAX extended header and its records, before the real header",
			cut: func(tw *tar.Writer, buf *bytes.Buffer) int {
				reg(tw, "server.properties", []byte("motd=new"))
				long := "world/datapacks/" + strings.Repeat("p", 120)
				if err := tw.WriteHeader(&tar.Header{Name: long, Typeflag: tar.TypeReg, Mode: 0o640, Format: tar.FormatPAX}); err != nil {
					t.Fatal(err)
				}
				// WriteHeader wrote the extended header, its records and then the
				// member's own 512-byte header.
				return buf.Len() - 512
			},
		},
		{
			name: "at the boundary after a member the unpack skips",
			cut: func(tw *tar.Writer, buf *bytes.Buffer) int {
				reg(tw, "server.properties", []byte("motd=new"))
				reg(tw, scratchformat.GenerationMarkerFile, make([]byte, 2048))
				flush(tw)
				return buf.Len()
			},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var buf bytes.Buffer
			n := tc.cut(tar.NewWriter(&buf), &buf)
			body := buf.Bytes()[:n]
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("X-Working-Set-Generation", "7")
				w.WriteHeader(http.StatusOK)
				// Chunked, and ended with its terminator: the transfer itself is
				// complete.
				w.(http.Flusher).Flush()
				_, _ = w.Write(body)
			}))
			defer srv.Close()
			dest := filepath.Join(t.TempDir(), "server")
			writeTree(t, dest, map[string]string{"server.properties": "live"})

			_, err := New(srv.Client()).Hydrate(context.Background(), srv.URL, "tok", dest, "", plainMarker)

			if !errors.Is(err, scratchformat.ErrBeforeSwap) {
				t.Fatalf("Hydrate error = %v, want one that wraps ErrBeforeSwap", err)
			}
			assertWorkingDirAsItWas(t, dest, true)
			if _, err := os.Lstat(displacedDir(dest)); !os.IsNotExist(err) {
				t.Fatalf("%s exists after a refused hydrate (Lstat: %v), want it absent", displacedDir(dest), err)
			}
		})
	}
}
