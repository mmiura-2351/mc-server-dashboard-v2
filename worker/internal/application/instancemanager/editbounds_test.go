package instancemanager

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// An edit refuses a path the snapshot walk would refuse (issue #3976): a file in a
// directory deeper than maxEditDepth (the root is level 0 and only directories
// count), or a path longer than maxEditPath. It creates no directory for it. A path
// at both bounds is written.
func TestEditFileRefusesAPathThePackWouldRefuse(t *testing.T) {
	deepest := strings.Repeat("d/", maxEditDepth)            // a directory at the depth bound
	long := strings.Repeat(strings.Repeat("p", 254)+"/", 16) // 4,080 bytes, 16 levels
	cases := []struct {
		name    string
		path    string
		refused bool
	}{
		{name: "a file in a directory at the depth bound", path: deepest + "f"},
		{name: "a file in a directory past the depth bound", path: deepest + "d/f", refused: true},
		{name: "a path at the length bound", path: long + strings.Repeat("f", maxEditPath-len(long))},
		{name: "a path past the length bound", path: long + strings.Repeat("f", maxEditPath-len(long)+1), refused: true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			m := newManager(t, &fakeDriver{}, nil)
			root := filepath.Join(m.scratchDir, s1)
			if err := os.Mkdir(root, 0o750); err != nil {
				t.Fatal(err)
			}

			res := m.Handle(context.Background(), session.Command{
				CommandID: "c1", ServerID: s1, Kind: "EditFile", Path: tc.path, Content: []byte("x"),
			})

			if !tc.refused {
				if !res.Success {
					t.Fatalf("EditFile of a %d-byte path = %+v, want success", len(tc.path), res)
				}
				return
			}
			if res.Success || res.ErrorCode != session.CommandErrorFileAccessDenied {
				t.Fatalf("EditFile of a %d-byte path = %+v, want FileAccessDenied", len(tc.path), res)
			}
			if entries, err := os.ReadDir(root); err != nil || len(entries) != 0 {
				t.Fatalf("the refused edit left %v in the working dir (%v), want nothing created", entries, err)
			}
		})
	}
}
