// Package javaproperties parses a Java ".properties" file with the grammar of
// java.util.Properties.load, so the Worker reads a server.properties as the
// Minecraft server it supervises does (issue #2811). Which charset the server
// decodes the file in depends on its version: latin-1 before Minecraft 1.20
// (Parse), UTF-8 first with a latin-1 fallback from 1.20 (ParseUTF8, issue
// #3116). The two readings differ only in how a non-ASCII byte decodes, never in
// the ASCII structure the grammar walks (a UTF-8 multi-byte sequence holds no
// ASCII byte), so they agree on every pure-ASCII key and value.
//
// The three adapters that need values out of a server.properties -- the RCON
// credentials, the container driver's published ports, and the tunnel's game
// port -- used to carry a "key=value"-only copy of a parser each. Java accepts
// considerably more than that, so a respelled line ("rcon.password:evil",
// "server-port 25599", an escaped or \uXXXX-spelled key, a backslash
// continuation) read one way here and another way in the server. This package is
// the single reader all three share. Its one writer, ReplaceKeys, walks the same
// grammar, so the start replaces exactly the lines the server would read as the
// platform's keys (issue #4769).
//
// The grammar, following the reference implementation:
//
//   - Parse decodes bytes as latin-1 (ISO-8859-1), which is what
//     Properties.load does with an InputStream: every byte maps to the code
//     point of the same value. ParseUTF8 decodes them as UTF-8, or as latin-1
//     when the file is not valid UTF-8. Every rule below holds for both.
//   - A line ends at "\n", "\r\n" or a lone "\r". Leading whitespace (space, tab,
//     form feed) is skipped, and a line that is then empty is ignored.
//   - A line whose first non-whitespace character is '#' or '!' is a comment and
//     is dropped -- a comment does NOT continue on a trailing backslash.
//   - A line ending in an ODD number of backslashes continues onto the next
//     line, whose own leading whitespace is skipped. Once the continued line
//     has text in it, a continuation line is never a comment, and a blank one
//     ends the value. Until then -- a lone backslash, a zero-length
//     continuation -- the next line is read as the START of the logical line:
//     blank, it is skipped, and '#' or '!' make it a comment (issue #3041).
//     At EOF a lone backslash is an empty key with an empty value, unless its
//     line ends in "\r\n", after which Java reads one more, empty, line.
//   - The key runs to the first unescaped '=', ':' or whitespace. Whitespace
//     after the key, then one optional '=' or ':', then further whitespace are
//     skipped; everything remaining -- trailing whitespace included -- is the
//     value.
//   - "\t", "\r", "\n", "\f" and "\uXXXX" are decoded in both key and value; any
//     other escaped character stands for itself.
//   - A key repeated in the file takes its LAST occurrence's value.
package javaproperties

import (
	"bytes"
	"slices"
	"strings"
	"unicode/utf16"
	"unicode/utf8"
)

// Parse parses the contents of a Java .properties file into its key/value pairs,
// last occurrence winning, decoding it as latin-1 -- how a Minecraft server
// before 1.20 reads server.properties. It never fails: a .properties file has no
// syntax a reader can reject, and the one construct the reference implementation
// throws on -- a malformed \uXXXX escape -- is decoded here as the literal
// characters instead (see loadConvert). Callers own the I/O and its error
// policy; whole contents are parsed at once, so no line length truncates the
// parse.
func Parse(data []byte) map[string]string {
	return parse(latin1ToUTF8(data))
}

// ParseUTF8 is Parse with the charset a Minecraft 1.20+ server reads its
// server.properties in: UTF-8, or latin-1 for the WHOLE file when data is not
// valid UTF-8. The server's decoder reports the first malformed byte, and the
// server then reloads the file from the start as ISO-8859-1
// (Settings.loadFromFile).
func ParseUTF8(data []byte) map[string]string {
	if !utf8.Valid(data) {
		return Parse(data)
	}
	return parse(data)
}

// parse runs the grammar over text, which is UTF-8.
func parse(data []byte) map[string]string {
	out := map[string]string{}
	walk(data, func(logical []byte, _, _ int) {
		key, value := splitKeyValue(logical)
		out[key] = value
	})
	return out
}

// ReplaceKeys returns data with the lines that set keys replaced by seed's
// (issue #4769): seed's lines for keys, copied verbatim, then data without any
// logical line whose key Java reads as one of keys, however it is spelled --
// respelled, escaped, continued or repeated -- then seed's lines for keys once
// more. Every other byte of data is kept in order: comments, blank lines, line
// endings, and values in either charset. A seed line with no newline is given
// one. Seed's lines for other keys are not copied.
//
// Seed's lines go at both ends because the Java versions a server may run on do
// not all read data's lines alike, and this package reads them as Java 9 and
// later do (issue #5050). Java 7 and 8 read the line after a comment that ends
// in a backslash differently, and Java 7, 8 and 11 complete an escape cut off by
// the end of a key from an earlier line, so a kept line can be one of keys to an
// old server alone. Properties.load keeps a key's last occurrence, so where data
// loads, every Java reads the last copy. That copy must start a logical line of
// its own in every Java: data is ended by a newline, and when its last line ends
// in a backslash, by a line that ends the continuation it may start in any of
// them (continuationEnd). Where a kept line makes Properties.load throw, a
// server up to Minecraft 1.13.2 starts with what it read before the throw, which
// holds the first copy, and one from 1.14 refuses to start. A kept line that an
// old Java reads as one of keys before such a throw still overrides the first
// copy: that case is an accepted residual (issue #5050).
//
// Both charsets read the same lines as the same keys: the walk acts on ASCII
// bytes only, and a non-ASCII byte can be no part of an ASCII key in either.
func ReplaceKeys(data, seed []byte, keys []string) []byte {
	isReplaced := func(logical []byte) bool {
		key, _ := splitKeyValue(logical)
		return slices.Contains(keys, key)
	}
	var seedLines []byte
	walk(seed, func(logical []byte, start, end int) {
		if isReplaced(logical) {
			seedLines = append(seedLines, seed[start:end]...)
			if last := seedLines[len(seedLines)-1]; last != '\n' && last != '\r' {
				seedLines = append(seedLines, '\n')
			}
		}
	})
	out := make([]byte, 0, len(data)+2*len(seedLines)+3)
	out = append(out, seedLines...)
	kept := 0
	// emptyTail is whether the last logical line kept runs to the end of data
	// and is empty: a lone backslash that the end of data ends.
	emptyTail := false
	walk(data, func(logical []byte, start, end int) {
		if isReplaced(logical) {
			out = append(out, data[kept:start]...)
			kept = end
			emptyTail = false
			return
		}
		emptyTail = end == len(data) && len(logical) == 0
	})
	out = append(out, data[kept:]...)
	if len(out) > 0 && out[len(out)-1] != '\n' {
		out = append(out, '\n')
	}
	out = append(out, continuationEnd(out, emptyTail)...)
	return append(out, seedLines...)
}

// continuationEnd returns the line that ends any continuation the last line of
// text may start, text ending in a newline, so that a line written after it is
// a logical line of its own in every Java. Only a last line that ends in a
// backslash can continue: an odd run does in every Java, and after a comment
// that ends in a backslash Java 7 and 8 count the comment's backslash into the
// run, so for them an even run does (issue #5050).
//
// An empty line ends it, and this package reads the continued line as the end
// of the file left it: its value ran to the end, and an empty continuation adds
// nothing. Not when the line is empty, a lone backslash the end of the file
// ended (emptyTail): that reads as an empty key with an empty value, while
// followed by an empty line it reads as nothing. "=" ends it as the same key.
func continuationEnd(text []byte, emptyTail bool) []byte {
	last := bytes.TrimSuffix(bytes.TrimSuffix(text, []byte("\n")), []byte("\r"))
	if !bytes.HasSuffix(last, []byte(`\`)) {
		return nil
	}
	if emptyTail {
		return []byte("=\n")
	}
	return []byte("\n")
}

// walk calls yield for each logical line of data that holds a key, in order,
// with its text, continuations joined, and the span data[start:end] it was read
// from: from its first natural line, a lone backslash that led into it
// included, through its last line's terminator. Comments and blank lines are
// not yielded. Every byte the grammar acts on is ASCII and no byte of a UTF-8
// multi-byte sequence is, so this byte-wise walk splits UTF-8 text exactly where
// Java's char-wise one splits the decoded file, and raw bytes at the same places
// in either charset.
func walk(data []byte, yield func(logical []byte, start, end int)) {
	for i := 0; i < len(data); {
		start := i
		line, next := naturalLine(data, i)
		line = trimLeadingBlanks(line)
		i = next
		for isLoneBackslash(line) && i < len(data) {
			line, i = naturalLine(data, i)
			line = trimLeadingBlanks(line)
		}
		if isLoneBackslash(line) && bytes.HasSuffix(data, []byte("\r\n")) {
			continue
		}
		if len(line) == 0 || line[0] == '#' || line[0] == '!' {
			continue
		}
		logical := line
		continued := endsWithOddBackslash(line)
		if continued {
			// One buffer of its own for the whole logical line, so each
			// continuation appends in place -- linear in the file, never a
			// copy of the line so far per continuation (issue #3346) -- and
			// never into data.
			logical = append([]byte(nil), line...)
		}
		for continued {
			logical = logical[:len(logical)-1]
			if i >= len(data) {
				break
			}
			line, next = naturalLine(data, i)
			line = trimLeadingBlanks(line)
			logical = append(logical, line...)
			i = next
			// logical ended in an even run before line was appended, so
			// line's own trailing run decides; rescanning logical would be
			// quadratic on a file of backslash-run lines.
			continued = endsWithOddBackslash(line)
		}
		yield(logical, start, i)
	}
}

// latin1ToUTF8 decodes data as latin-1 (ISO-8859-1) into UTF-8 text: every byte
// becomes the code point of the same value.
func latin1ToUTF8(data []byte) []byte {
	out := make([]byte, 0, len(data))
	for _, c := range data {
		out = utf8.AppendRune(out, rune(c))
	}
	return out
}

// naturalLine returns the bytes of the line starting at off, without its
// terminator, and the offset of the next line. "\r\n", a lone "\r" and a lone
// "\n" all terminate; an unterminated final line runs to the end.
func naturalLine(data []byte, off int) (line []byte, next int) {
	end := off
	for end < len(data) && data[end] != '\n' && data[end] != '\r' {
		end++
	}
	if end >= len(data) {
		return data[off:end], end
	}
	if data[end] == '\r' && end+1 < len(data) && data[end+1] == '\n' {
		return data[off:end], end + 2
	}
	return data[off:end], end + 1
}

// trimLeadingBlanks drops the leading space / tab / form feed run.
func trimLeadingBlanks(line []byte) []byte {
	i := 0
	for i < len(line) && isBlank(line[i]) {
		i++
	}
	return line[i:]
}

func isBlank(c byte) bool { return c == ' ' || c == '\t' || c == '\f' }

// isLoneBackslash reports whether line, already stripped of its leading blanks,
// is a zero-length continuation: a single backslash, which continues a logical
// line without adding anything to it.
func isLoneBackslash(line []byte) bool { return len(line) == 1 && line[0] == '\\' }

// endsWithOddBackslash reports whether line ends in an odd-length backslash run,
// which is what makes it continue onto the next line (an even run is a sequence
// of escaped backslashes and terminates the logical line).
func endsWithOddBackslash(line []byte) bool {
	n := 0
	for i := len(line) - 1; i >= 0 && line[i] == '\\'; i-- {
		n++
	}
	return n%2 == 1
}

// splitKeyValue splits one logical line (already stripped of its leading
// whitespace) into its decoded key and value.
func splitKeyValue(line []byte) (key, value string) {
	keyEnd := len(line)
	valueStart := len(line)
	hasSep := false
	backslash := false
	for i := 0; i < len(line); i++ {
		c := line[i]
		if !backslash && (c == '=' || c == ':') {
			keyEnd, valueStart, hasSep = i, i+1, true
			break
		}
		if !backslash && isBlank(c) {
			keyEnd, valueStart = i, i+1
			break
		}
		backslash = c == '\\' && !backslash
	}
	for valueStart < len(line) {
		c := line[valueStart]
		if !isBlank(c) {
			if hasSep || (c != '=' && c != ':') {
				break
			}
			hasSep = true
		}
		valueStart++
	}
	return loadConvert(line[:keyEnd]), loadConvert(line[valueStart:])
}

// loadConvert resolves the .properties escapes in raw, which is UTF-8 text,
// mirroring Properties.loadConvert. A malformed \uXXXX -- which the reference
// implementation rejects with an exception -- yields the literal 'u' followed by
// whatever came after it, so a hand-mangled file is read rather than turning
// every caller into an error path. Properties.load throws on such a file: a
// server from Minecraft 1.14 refuses to start, and one up to 1.13.2 starts with
// the properties it read before the line, none from the line or after it, which
// this package does not follow either. Java 7, 8 and 11 complete an escape cut
// off by the end of a key or value from what an earlier line left in their line
// buffer, which this package does not follow (issue #5050).
//
// A \uD800-\uDFFF escape spells one UTF-16 unit of a surrogate pair. Two such
// escapes side by side -- a high half then a low half -- spell one supplementary
// character, which is how Properties.store writes anything above the BMP and so
// how a pre-1.20 server's own boot rewrite spells it; they are combined here
// into that character, as Properties.load does (issue #3120). An UNPAIRED half
// becomes U+FFFD, since a Go string cannot hold the lone unit Java keeps; that
// is the one place the parse is not byte-identical to Java's, and the result is
// still stable.
func loadConvert(raw []byte) string {
	var b strings.Builder
	b.Grow(len(raw))
	for i := 0; i < len(raw); i++ {
		c := raw[i]
		if c != '\\' || i+1 >= len(raw) {
			b.WriteByte(c)
			continue
		}
		i++
		switch esc := raw[i]; esc {
		case 'u':
			if v, n, ok := unicodeEscape(raw, i+1); ok {
				b.WriteRune(v)
				i += n
			} else {
				b.WriteByte('u')
			}
		case 't':
			b.WriteByte('\t')
		case 'r':
			b.WriteByte('\r')
		case 'n':
			b.WriteByte('\n')
		case 'f':
			b.WriteByte('\f')
		default:
			// Only the escape's first byte is consumed here; an escaped
			// multi-byte character's remaining bytes follow as ordinary text.
			b.WriteByte(esc)
		}
	}
	return b.String()
}

// unicodeEscape decodes the \uXXXX escape whose four hex digits start at off,
// returning the rune it spells and how many bytes from off it consumed. A
// high-surrogate escape IMMEDIATELY followed by a low-surrogate one spells a
// single supplementary character, so both escapes are consumed and the pair is
// decoded into it (issue #3120); utf16.DecodeRune settles which ordering counts
// as a pair, returning utf8.RuneError for anything else. An unpaired half is
// returned as the surrogate it is, which strings.Builder.WriteRune writes as
// U+FFFD.
func unicodeEscape(raw []byte, off int) (r rune, consumed int, ok bool) {
	v, ok := hex4(raw, off)
	if !ok {
		return 0, 0, false
	}
	if utf16.IsSurrogate(v) && off+6 <= len(raw) && raw[off+4] == '\\' && raw[off+5] == 'u' {
		if lo, ok := hex4(raw, off+6); ok {
			if paired := utf16.DecodeRune(v, lo); paired != utf8.RuneError {
				return paired, 10, true
			}
		}
	}
	return v, 4, true
}

// hex4 decodes the four hex digits at off into the code point they spell.
func hex4(raw []byte, off int) (rune, bool) {
	if off+4 > len(raw) {
		return 0, false
	}
	v := 0
	for _, c := range raw[off : off+4] {
		switch {
		case c >= '0' && c <= '9':
			v = v<<4 + int(c-'0')
		case c >= 'a' && c <= 'f':
			v = v<<4 + int(c-'a') + 10
		case c >= 'A' && c <= 'F':
			v = v<<4 + int(c-'A') + 10
		default:
			return 0, false
		}
	}
	return rune(v), true
}
