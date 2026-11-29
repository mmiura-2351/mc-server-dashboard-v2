package mc

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

// TestLegacyText runs the shared case table: the webui's MOTD renderer reads the
// same file, so the relay and the dashboard format a MOTD alike.
func TestLegacyText(t *testing.T) {
	raw, err := os.ReadFile("testdata/legacy_text_cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name  string          `json:"name"`
		Input string          `json:"input"`
		Extra []TextComponent `json:"extra"`
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			got := LegacyText(tc.Input)
			if !reflect.DeepEqual(got, TextComponent{Extra: got.Extra}) {
				t.Errorf("root = %+v, want an empty, unstyled root", got)
			}
			if len(got.Extra) == 0 && len(tc.Extra) == 0 {
				return
			}
			if !reflect.DeepEqual(got.Extra, tc.Extra) {
				t.Errorf("LegacyText(%q).Extra =\n  %+v\nwant\n  %+v", tc.Input, got.Extra, tc.Extra)
			}
		})
	}
}
