package scratchformat_test

import (
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/scratchformat"
)

// A path counts toward the member-name rule's path bound in the bytes of the
// object key that holds it (issue #3979): DEL and each byte outside a valid UTF-8
// sequence are 3. The API counts the same way, both pinned to the contract file's
// vectors.
func TestPathBytesAreTheContractVectors(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "proto", "contract", "member_name_limits.json"))
	if err != nil {
		t.Fatalf("read the member-name contract: %v", err)
	}
	var limits struct {
		Vectors []struct {
			PathHex string `json:"path_hex"`
			Bytes   int    `json:"bytes"`
		} `json:"path_bytes_vectors"`
	}
	if err := json.Unmarshal(data, &limits); err != nil {
		t.Fatalf("parse the member-name contract: %v", err)
	}
	if len(limits.Vectors) == 0 {
		t.Fatal("the contract holds no path_bytes_vectors")
	}
	for _, v := range limits.Vectors {
		path, err := hex.DecodeString(v.PathHex)
		if err != nil {
			t.Fatalf("vector %q: %v", v.PathHex, err)
		}
		if got := scratchformat.PathBytes(string(path)); got != v.Bytes {
			t.Errorf("PathBytes(%q) = %d, the contract says %d", v.PathHex, got, v.Bytes)
		}
	}
}
