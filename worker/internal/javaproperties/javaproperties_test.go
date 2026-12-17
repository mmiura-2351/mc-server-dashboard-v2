package javaproperties

import (
	"bufio"
	"strings"
	"testing"
)

// parityCases is the parse table mirrored one-for-one by the API's
// tests/servers/test_server_properties.py::PARITY_CASES. Same input, same
// parse -- that mirroring is the evidence that the platform-key guard and the
// worker read a server.properties alike (issue #2811). Keep the two tables in
// sync: a case added here but not there leaves the invariant unpinned. The table
// runs through Parse, whose latin-1 decode is the API's too; ParseUTF8 reads a
// valid-UTF-8 non-ASCII byte differently from both (issue #3116), so such an
// input is pinned in TestParseUTF8DecodesAsMinecraft120Does, not here. An
// UNPAIRED surrogate escape has no row either: a Go string cannot hold the lone
// UTF-16 unit Java keeps, so it is U+FFFD here while the API's Python string
// holds the surrogate itself (issue #3120); TestParseSurrogateEscapes pins it.
// The wants are what this package reads, which is what Properties.load of Java
// 16 and later reads where it does not throw. Java 7 and 8 read some rows
// otherwise, and Java 11 one of them; the API's table records those readings
// too (issue #5050).
var parityCases = []struct {
	name  string
	input string
	want  map[string]string
}{
	{
		name:  "equals separator",
		input: "server-port=25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "colon separator",
		input: "server-port:25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "whitespace separator",
		input: "server-port 25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "separator with surrounding whitespace",
		input: "server-port = 25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "whitespace then colon separator",
		input: "server-port : 25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "tab separator",
		input: "server-port\t25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "leading whitespace before the key",
		input: "   server-port=25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "a second separator belongs to the value",
		input: "server-port==25599\n",
		want:  map[string]string{"server-port": "=25599"},
	},
	{
		name:  "trailing whitespace is part of the value",
		input: "server-port=25599  \n",
		want:  map[string]string{"server-port": "25599  "},
	},
	{
		name:  "a key with no separator has an empty value",
		input: "server-port\n",
		want:  map[string]string{"server-port": ""},
	},
	{
		name:  "a hash comment is skipped",
		input: "#server-port=1\nserver-port=25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "a bang comment is skipped",
		input: "!server-port=1\nserver-port=25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "a comment does not continue on a trailing backslash",
		input: "#server-port=1\\\nserver-port=25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "blank lines are skipped",
		input: "\n   \nserver-port=25599\n",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "a backslash continues onto the next line",
		input: "rcon.password=one\\\n  two\n",
		want:  map[string]string{"rcon.password": "onetwo"},
	},
	{
		name:  "an even trailing backslash run does not continue",
		input: "rcon.password=one\\\\\nmotd=hi\n",
		want:  map[string]string{"rcon.password": `one\`, "motd": "hi"},
	},
	{
		name:  "a continuation of a non-empty line is never a comment",
		input: "rcon.password=one\\\n#two\n",
		want:  map[string]string{"rcon.password": "one#two"},
	},
	{
		name:  "a lone backslash continuing a non-empty line joins the next line",
		input: "motd=a\\\n  \\\n!b\n",
		want:  map[string]string{"motd": "a!b"},
	},
	{
		name:  "a blank continuation line ends the value",
		input: "rcon.password=one\\\n\nmotd=hi\n",
		want:  map[string]string{"rcon.password": "one", "motd": "hi"},
	},
	// A zero-length continuation: a lone backslash, blanks aside, continues a
	// logical line that is still empty, and Java reads the line after it as the
	// start of a logical line (issue #3041).
	{
		name:  "a zero-length continuation onto a blank line",
		input: "\\\n\n",
		want:  map[string]string{},
	},
	{
		name:  "a zero-length continuation onto a hash comment",
		input: "\\\n#comment\\\n",
		want:  map[string]string{},
	},
	{
		name:  "a zero-length continuation onto a bang comment",
		input: "\\\n!bang\n",
		want:  map[string]string{},
	},
	{
		name:  "a zero-length continuation onto a blank-led comment",
		input: "\\\n\t#c\nk=v\n",
		want:  map[string]string{"k": "v"},
	},
	{
		name:  "a zero-length continuation onto a property",
		input: "\\\n#c\\\nresource-pack=old\n",
		want:  map[string]string{"resource-pack": "old"},
	},
	{
		name:  "a zero-length continuation is an empty key at EOF",
		input: "\\\n",
		want:  map[string]string{"": ""},
	},
	{
		name:  "a zero-length continuation before a lone CR at EOF",
		input: "\\\r",
		want:  map[string]string{"": ""},
	},
	{
		name:  "a zero-length continuation before CRLF at EOF is nothing",
		input: "\\\r\n",
		want:  map[string]string{},
	},
	{
		name:  "two zero-length continuations ending in CRLF",
		input: "\\\n\\\r\n",
		want:  map[string]string{},
	},
	{
		name:  "a lone backslash after a hash comment is an empty key",
		input: "\\\n#c\\\n\\\n",
		want:  map[string]string{"": ""},
	},
	{
		name:  "a lone backslash after a bang comment is an empty key",
		input: "\\\n!c\\\n\\\n",
		want:  map[string]string{"": ""},
	},
	{
		name:  "a lone backslash after two comments is an empty key",
		input: "\\\n#a\\\n!b\\\n\\\n",
		want:  map[string]string{"": ""},
	},
	{
		name:  "a lone backslash after a comment ending in CRLF is nothing",
		input: "\\\n#c\\\n\\\r\n",
		want:  map[string]string{},
	},
	{
		name:  "an escaped dot in the key",
		input: `rcon\.password=tok` + "\n",
		want:  map[string]string{"rcon.password": "tok"},
	},
	{
		name:  "an escaped separator in the key",
		input: `rcon\=password=tok` + "\n",
		want:  map[string]string{"rcon=password": "tok"},
	},
	{
		name:  "an escaped hash in the key",
		input: `a\#b=tok` + "\n",
		want:  map[string]string{"a#b": "tok"},
	},
	{
		name:  "an escaped space in the key",
		input: `a\ b=tok` + "\n",
		want:  map[string]string{"a b": "tok"},
	},
	{
		name:  "an escaped bang in the key",
		input: `a\!b=tok` + "\n",
		want:  map[string]string{"a!b": "tok"},
	},
	{
		name:  "a unicode escape in the key",
		input: `\u0072con.password=tok` + "\n",
		want:  map[string]string{"rcon.password": "tok"},
	},
	{
		name:  "a unicode escape in the value",
		input: `motd=caf\u00e9` + "\n",
		want:  map[string]string{"motd": "café"},
	},
	{
		name:  "an escaped colon in the value",
		input: `motd=a\:b` + "\n",
		want:  map[string]string{"motd": "a:b"},
	},
	{
		name:  "an escaped leading hash in the value",
		input: `motd=\#hi` + "\n",
		want:  map[string]string{"motd": "#hi"},
	},
	{
		name:  "an escaped leading space in the value",
		input: `motd=\ hi` + "\n",
		want:  map[string]string{"motd": " hi"},
	},
	{
		name:  "control-character escapes in the value",
		input: `motd=a\tb\nc` + "\n",
		want:  map[string]string{"motd": "a\tb\nc"},
	},
	{
		name:  "a carriage-return escape in the value",
		input: `motd=a\rb` + "\n",
		want:  map[string]string{"motd": "a\rb"},
	},
	{
		name:  "a form-feed escape in the value",
		input: `motd=a\fb` + "\n",
		want:  map[string]string{"motd": "a\fb"},
	},
	{
		name:  "the last occurrence wins",
		input: "server-port=1\nserver-port:2\n",
		want:  map[string]string{"server-port": "2"},
	},
	{
		name:  "CRLF terminates a line",
		input: "server-port=25599\r\nmotd=hi\r\n",
		want:  map[string]string{"server-port": "25599", "motd": "hi"},
	},
	{
		name:  "a lone CR terminates a line",
		input: "server-port=25599\rmotd=hi\r",
		want:  map[string]string{"server-port": "25599", "motd": "hi"},
	},
	{
		name:  "a final line without a terminator is parsed",
		input: "server-port=25599",
		want:  map[string]string{"server-port": "25599"},
	},
	{
		name:  "a trailing lone backslash at EOF is dropped",
		input: `motd=hi\`,
		want:  map[string]string{"motd": "hi"},
	},
	{
		name:  "latin-1 bytes decode byte-for-byte",
		input: "motd=caf\xe9\n",
		want:  map[string]string{"motd": "café"},
	},
	{
		name:  "a malformed unicode escape keeps the u literal",
		input: `motd=a\uZZZZb` + "\n",
		want:  map[string]string{"motd": "auZZZZb"},
	},
	// Java 7 and 8 read the next two otherwise, and Java 11 the second, which
	// Java 16 and later refuse (issue #5050). The API's table records what each
	// of them reads; ReplaceKeys writes the seed so that they all read it.
	{
		name:  "a comment's trailing backslash before a backslash run",
		input: "motd=mine\n#\\\n\\\\\\\nrcon.password=OLD\n",
		want:  map[string]string{"motd": "mine", `\rcon.password`: "OLD"},
	},
	{
		name:  "a unicode escape cut off at the end of a key keeps the u literal",
		input: "aaaaaaaaaaaaaaaa64=1\nrcon.passwor\\u00\n",
		want:  map[string]string{"aaaaaaaaaaaaaaaa64": "1", "rcon.passworu00": ""},
	},
	{
		name:  "a surrogate pair escape is one character",
		input: `motd=\uD83D\uDE00` + "\n",
		want:  map[string]string{"motd": "\U0001F600"},
	},
	{
		name:  "an empty file has no properties",
		input: "",
		want:  map[string]string{},
	},
}

func TestParseParity(t *testing.T) {
	for _, tc := range parityCases {
		t.Run(tc.name, func(t *testing.T) {
			got := Parse([]byte(tc.input))
			if len(got) != len(tc.want) {
				t.Fatalf("Parse(%q) = %#v, want %#v", tc.input, got, tc.want)
			}
			for k, want := range tc.want {
				if v, ok := got[k]; !ok || v != want {
					t.Errorf("Parse(%q) = %#v, want %#v", tc.input, got, tc.want)
				}
			}
		})
	}
}

// TestParseUTF8KeepsTheGrammar runs the parity table through the 1.20+ reader:
// the charset changes how a non-ASCII byte decodes, never the grammar, and the
// table's one non-ASCII input is not valid UTF-8, so it falls back to latin-1.
// The other 55 inputs are pure ASCII and are asserted against the same wants
// TestParseParity asserts for Parse, which is what pins that the two readers
// agree on every ASCII key and value.
func TestParseUTF8KeepsTheGrammar(t *testing.T) {
	for _, tc := range parityCases {
		t.Run(tc.name, func(t *testing.T) {
			got := ParseUTF8([]byte(tc.input))
			if len(got) != len(tc.want) {
				t.Fatalf("ParseUTF8(%q) = %#v, want %#v", tc.input, got, tc.want)
			}
			for k, want := range tc.want {
				if v, ok := got[k]; !ok || v != want {
					t.Errorf("ParseUTF8(%q) = %#v, want %#v", tc.input, got, tc.want)
				}
			}
		})
	}
}

// TestParseUTF8DecodesAsMinecraft120Does pins the reader a Minecraft 1.20+
// server loads server.properties with (Settings.loadFromFile): UTF-8, and
// latin-1 for the WHOLE file when any byte of it is not valid UTF-8 (issue
// #3116).
func TestParseUTF8DecodesAsMinecraft120Does(t *testing.T) {
	for _, tc := range []struct {
		name  string
		input string
		want  map[string]string
	}{
		{
			name:  "a UTF-8 value decodes as UTF-8",
			input: "rcon.password=caf\xc3\xa9\n",
			want:  map[string]string{"rcon.password": "café"},
		},
		{
			name:  "a file that is not valid UTF-8 decodes as latin-1",
			input: "rcon.password=caf\xe9\n",
			want:  map[string]string{"rcon.password": "café"},
		},
		{
			name:  "one invalid byte turns the whole file latin-1",
			input: "motd=caf\xc3\xa9\nrcon.password=caf\xe9\n",
			want:  map[string]string{"motd": "cafÃ©", "rcon.password": "café"},
		},
		{
			name:  "an escaped UTF-8 character stands for itself",
			input: "rcon.password=caf\\\xc3\xa9\n",
			want:  map[string]string{"rcon.password": "café"},
		},
		{
			name:  "a unicode escape decodes as before",
			input: `rcon.password=caf\u00e9` + "\n",
			want:  map[string]string{"rcon.password": "café"},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := ParseUTF8([]byte(tc.input))
			if len(got) != len(tc.want) {
				t.Fatalf("ParseUTF8(%q) = %#v, want %#v", tc.input, got, tc.want)
			}
			for k, want := range tc.want {
				if got[k] != want {
					t.Errorf("ParseUTF8(%q)[%q] = %q, want %q", tc.input, k, got[k], want)
				}
			}
		})
	}
}

// TestParseSurrogateEscapes pins how a \uD800-\uDFFF escape decodes. A PAIR --
// a high half immediately followed by a low half, which is how
// Properties.store spells a supplementary character and therefore how a
// pre-1.20 server's own rewrite spells one -- is the single character its two
// UTF-16 units make, as Properties.load reads it (issue #3120). An UNPAIRED
// half is U+FFFD: Java holds the lone unit, which has no UTF-8 spelling for the
// Worker to send. That last row is the one place the two readers part, so these
// cases live here and not in parityCases.
func TestParseSurrogateEscapes(t *testing.T) {
	for _, tc := range []struct {
		name  string
		input string
		want  string
	}{
		{"a pair is one character", `motd=\uD83D\uDE00`, "\U0001F600"},
		{"text after a pair is kept", `motd=\uD83D\uDE00x`, "\U0001F600x"},
		{"text before a pair is kept", `motd=x\uD83D\uDE00`, "x\U0001F600"},
		{"two pairs in a row", `motd=\uD83D\uDE00\uD83D\uDE01`, "\U0001F600\U0001F601"},
		{"a high half followed by a BMP escape is not a pair", `motd=\uD83D\u0041`, "\uFFFDA"},
		{"a high half followed by another high half is not a pair", `motd=\uD83D\uD83D\uDE00`, "\uFFFD\U0001F600"},
		{"a high half followed by literal text is not a pair", `motd=\uD83Dx`, "\uFFFDx"},
		{"a high half at the end of the value is not a pair", `motd=\uD83D`, "\uFFFD"},
		{"a lone low half is not a pair", `motd=\uDE00`, "\uFFFD"},
		{"a low half followed by a high half is not a pair", `motd=\uDE00\uD83D`, "\uFFFD\uFFFD"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := Parse([]byte(tc.input + "\n"))
			if got["motd"] != tc.want {
				t.Errorf("Parse(%q)[\"motd\"] = %q, want %q", tc.input, got["motd"], tc.want)
			}
		})
	}
}

// TestParseHandlesLinesLongerThanTheScannerCap pins that the parser has no
// bufio.Scanner token cap: a huge motd used to truncate the parse and drop every
// key after it (issue #2811), which the container driver could only defend
// against by failing the start outright.
func TestParseHandlesLinesLongerThanTheScannerCap(t *testing.T) {
	huge := strings.Repeat("x", bufio.MaxScanTokenSize+1)
	props := Parse([]byte("motd=" + huge + "\nserver-port=26590\n"))

	if props["motd"] != huge {
		t.Errorf("motd length = %d, want %d", len(props["motd"]), len(huge))
	}
	if props["server-port"] != "26590" {
		t.Errorf("server-port = %q, want %q (a long line must not truncate the parse)", props["server-port"], "26590")
	}
}

// TestParseLongContinuedLogicalLine pins the parse of one logical line spread
// over many continued lines, which the parser accumulates in a single buffer
// rather than copying the whole line again per continuation (issue #3346). The
// backslash-run rows pin that whether a continuation line continues is decided
// by its own trailing run alone: the logical line it extends ends in an even
// run, so an even run on the new line ends the value and an odd one continues.
func TestParseLongContinuedLogicalLine(t *testing.T) {
	const n = 10000
	for _, tc := range []struct {
		name  string
		input string
		want  string
	}{
		{
			name:  "many short continued lines",
			input: "motd=" + strings.Repeat("ab\\\n  ", n) + "end\n",
			want:  strings.Repeat("ab", n) + "end",
		},
		{
			name:  "many continued lines of an odd backslash run",
			input: "motd=" + strings.Repeat("\\\\\\\n", n) + "end\n",
			want:  strings.Repeat(`\`, n) + "end",
		},
		{
			name:  "a continuation line of an even backslash run ends the value",
			input: "motd=a\\\n\\\\\n",
			want:  `a\`,
		},
		{
			name:  "a continuation line of an odd backslash run continues",
			input: "motd=a\\\n\\\\\\\nb\n",
			want:  `a\b`,
		},
		{
			name:  "a continuation line ending in an odd backslash run continues",
			input: "motd=a\\\nb\\\\\\\nc\n",
			want:  `ab\c`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			input := tc.input + "server-port=26590\n"
			data := []byte(input)
			for _, parse := range []func([]byte) map[string]string{Parse, ParseUTF8} {
				props := parse(data)
				if props["motd"] != tc.want {
					t.Errorf("motd = %q (length %d), want %q (length %d)",
						props["motd"], len(props["motd"]), tc.want, len(tc.want))
				}
				if props["server-port"] != "26590" {
					t.Errorf("server-port = %q, want %q", props["server-port"], "26590")
				}
			}
			if string(data) != input {
				t.Error("parsing modified the caller's input")
			}
		})
	}
}

// TestParseContinuationsAllocateLinearly pins the allocation side of issue
// #3346: a logical line of n continued lines is accumulated in one growing
// buffer, so its allocations stay logarithmic in n. Copying the logical line
// per continuation allocates at least once per line, which the generous n/10
// ceiling catches. Rescanning the logical line's trailing backslash run
// allocates nothing, so this test cannot see that path; the backslash-runs
// rows of BenchmarkParseContinuations measure it.
func TestParseContinuationsAllocateLinearly(t *testing.T) {
	const n = 10000
	for _, input := range []struct {
		name string
		data string
	}{
		{"short lines", strings.Repeat("k\\\n", n)},
		{"backslash runs", "k" + strings.Repeat("\\\\\\\n", n)},
	} {
		data := []byte(input.data)
		for _, parser := range []struct {
			name  string
			parse func([]byte) map[string]string
		}{{"Parse", Parse}, {"ParseUTF8", ParseUTF8}} {
			t.Run(input.name+"/"+parser.name, func(t *testing.T) {
				allocs := testing.AllocsPerRun(5, func() { parser.parse(data) })
				if allocs > n/10 {
					t.Errorf("%s allocated %.0f times for %d continued lines, want at most %d",
						parser.name, allocs, n, n/10)
				}
			})
		}
	}
}
