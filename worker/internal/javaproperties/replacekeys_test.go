package javaproperties

import (
	"maps"
	"testing"
)

// The keys a start replaces in an existing server.properties, and a seed as the
// API renders it: the four lines, then the default a new file gets, which an
// existing file must never be given (issue #4769).
var (
	replacedKeys = []string{"server-port", "enable-rcon", "rcon.port", "rcon.password"}
	replaceSeed  = "server-port=30001\nenable-rcon=true\nrcon.port=30002\nrcon.password=fresh\nsync-chunk-writes=false\n"
	seedLines    = "server-port=30001\nenable-rcon=true\nrcon.port=30002\nrcon.password=fresh\n"
)

// ReplaceKeys puts the seed's lines for the four keys first and copies the rest
// of the file byte for byte, minus every line Java reads as one of the four, in
// whatever spelling. Both readers then read the seed's four values and the
// file's own value for every other key.
func TestReplaceKeysKeepsEverythingButTheReplacedKeys(t *testing.T) {
	for _, tc := range []struct {
		name  string
		input string
		// kept is the input outside the removed lines.
		kept string
	}{
		{
			name:  "plain file",
			input: "motd=mine\nserver-port=25567\nenable-rcon=false\nrcon.port=25575\nrcon.password=learned\nmax-players=20\n",
			kept:  "motd=mine\nmax-players=20\n",
		},
		{
			name:  "respelled keys",
			input: "rcon.password:old\nserver-port 25567\n\\u0065nable-rcon=false\nrcon\\.port=1\nmotd=mine\n",
			kept:  "motd=mine\n",
		},
		{
			// The second continued line swallows a line that is no key of its own.
			name:  "continued values",
			input: "motd=mine\nrcon.password=lea\\\n    rned\nserver-port=2\\\nlevel-name=swallowed\nlevel-seed=1\n",
			kept:  "motd=mine\nlevel-seed=1\n",
		},
		{
			name:  "repeated key",
			input: "server-port=1\nmotd=mine\nserver-port=2\n",
			kept:  "motd=mine\n",
		},
		{
			name:  "no trailing newline after a replaced line",
			input: "motd=mine\nrcon.password=learned",
			kept:  "motd=mine\n",
		},
		{
			name:  "no trailing newline after a kept line",
			input: "server-port=1\nmotd=mine",
			kept:  "motd=mine",
		},
		{
			name:  "CRLF",
			input: "motd=mine\r\nserver-port=25567\r\nlevel-name=world\r\n",
			kept:  "motd=mine\r\nlevel-name=world\r\n",
		},
		{
			name:  "dangling continuation on a replaced line",
			input: "motd=mine\nserver-port=25567\\",
			kept:  "motd=mine\n",
		},
		{
			name:  "dangling continuation on a kept line",
			input: "server-port=25567\nmotd=mine\\",
			kept:  "motd=mine\\",
		},
		{
			// A lone backslash continues into the line after it, so it goes with it.
			name:  "lone backslash before a replaced line",
			input: "motd=mine\n\\\nserver-port=1\nlevel-name=world\n",
			kept:  "motd=mine\nlevel-name=world\n",
		},
		{
			name:  "the file's sync-chunk-writes against the seed's",
			input: "sync-chunk-writes=true\nserver-port=1\n",
			kept:  "sync-chunk-writes=true\n",
		},
		{
			// A comment does not continue on a trailing backslash.
			name:  "comments and blank lines",
			input: "#header\n\nserver-port=1\n! note\\\nmotd=mine\n",
			kept:  "#header\n\n! note\\\nmotd=mine\n",
		},
		{
			name:  "keys that only start like replaced ones",
			input: "server-portal=1\nrcon.password2=x\n",
			kept:  "server-portal=1\nrcon.password2=x\n",
		},
		{
			name:  "latin-1 value",
			input: "motd=caf\xe9\nrcon.password=learned\n",
			kept:  "motd=caf\xe9\n",
		},
		{
			name:  "UTF-8 value",
			input: "motd=caf\xc3\xa9\nrcon.password=learned\n",
			kept:  "motd=caf\xc3\xa9\n",
		},
		{
			name:  "empty file",
			input: "",
			kept:  "",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := ReplaceKeys([]byte(tc.input), []byte(replaceSeed), replacedKeys)
			if want := seedLines + tc.kept; string(got) != want {
				t.Fatalf("ReplaceKeys(%q) = %q, want %q", tc.input, got, want)
			}
			for _, reader := range []struct {
				name  string
				parse func([]byte) map[string]string
			}{{"Parse", Parse}, {"ParseUTF8", ParseUTF8}} {
				out, in, seed := reader.parse(got), reader.parse([]byte(tc.input)), reader.parse([]byte(replaceSeed))
				for _, k := range replacedKeys {
					if out[k] != seed[k] {
						t.Errorf("%s: %s = %q, want the seed's %q", reader.name, k, out[k], seed[k])
					}
					delete(out, k)
					delete(in, k)
				}
				if !maps.Equal(out, in) {
					t.Errorf("%s: other keys = %#v, want the input's %#v", reader.name, out, in)
				}
			}
		})
	}
}
