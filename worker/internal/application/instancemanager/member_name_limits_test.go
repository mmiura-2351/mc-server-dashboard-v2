package instancemanager

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// The settle scan's and the tree sync's depth bounds, and the bounds of the path
// an edit writes, are the ones the API's member-name rule holds (issues #3973,
// #3976), pinned to the shared contract file.
func TestBoundsAreTheMemberNameRule(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "proto", "contract", "member_name_limits.json"))
	if err != nil {
		t.Fatalf("read the member-name contract: %v", err)
	}
	var limits struct {
		MaxDirectoryDepth int `json:"max_directory_depth"`
		MaxPathBytes      int `json:"max_path_bytes"`
	}
	if err := json.Unmarshal(data, &limits); err != nil {
		t.Fatalf("parse the member-name contract: %v", err)
	}
	if settleScanMaxDepth != limits.MaxDirectoryDepth {
		t.Fatalf("settleScanMaxDepth = %d, the contract says %d", settleScanMaxDepth, limits.MaxDirectoryDepth)
	}
	if maxSyncDepth != limits.MaxDirectoryDepth {
		t.Fatalf("maxSyncDepth = %d, the contract says %d", maxSyncDepth, limits.MaxDirectoryDepth)
	}
	if maxEditDepth != limits.MaxDirectoryDepth {
		t.Fatalf("maxEditDepth = %d, the contract says %d", maxEditDepth, limits.MaxDirectoryDepth)
	}
	if maxEditPath != limits.MaxPathBytes {
		t.Fatalf("maxEditPath = %d, the contract says %d", maxEditPath, limits.MaxPathBytes)
	}
}
