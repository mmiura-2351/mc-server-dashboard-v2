// Package scratchformat holds what the transfer adapter and the instance manager
// share about the Worker's scratch: the names of its entries, which are persisted
// on disk, the mark of a hydrate that failed before it touched the working dir,
// and the mark of a member the member-name rule refuses.
package scratchformat

import (
	"errors"
	"unicode/utf8"
)

// GenerationMarkerFile records the authoritative generation of a local working
// set inside scratchDir/<server_id>. The marker shares that tree's lifecycle.
const GenerationMarkerFile = ".mcsd_generation"

// TornVerdictFile records inside scratchDir/<server_id> that a region check of
// the working set at rest found a corrupt region file (issue #3204). While it is
// there the Worker neither launches the set nor hydrates over it. Only an
// operator removes it. It carries GenerationMarkerFile's prefix, so every site
// that keeps the marker Worker-private keeps it so too: a snapshot leaves it out,
// a held-set scan does not count it as world content, and the API refuses an edit
// or an upload of it.
const TornVerdictFile = GenerationMarkerFile + ".torn"

// HydratePrefix starts the names of per-hydrate temp and superseded trees at
// the scratch root. Held-set scans skip them and cleanup sweeps reclaim them.
const HydratePrefix = ".hydrate-"

// ErrBeforeSwap marks a hydrate error from before the swap's first rename, which
// left the working dir as it was (issue #4041). A hydrate error that does not wrap
// it may come from the swap, after which the working dir can be changed or absent.
var ErrBeforeSwap = errors.New("before the swap")

// ErrMemberNameRefused marks a working-set member the member-name rule refuses
// (proto/contract/member_name_limits.json, issue #3976): a directory deeper than
// 128 levels, a name longer than 255 bytes, or a path longer than 847 bytes as
// PathBytes counts it. The snapshot walk refuses to pack such a member with it, as
// does the running snapshot's settle scan a directory past the depth (issue
// #3342), and a hydrate refuses with it, before its swap, a stored working set the
// walk would refuse to pack.
var ErrMemberNameRefused = errors.New("refused by the member-name rule")

// PathBytes is the length the member-name rule gives path: the bytes of the
// object key that holds it (issue #3979). The API's object store escapes DEL and
// each byte outside a valid UTF-8 sequence into 3 bytes of the key (issue #4503),
// so each counts 3 and every other byte 1. A path no longer than the rule's bound
// fits the store's 1024-byte keys on its longest prefix. The API counts the same
// way (member_name.key_bytes), both pinned to the contract's path_bytes_vectors.
func PathBytes(path string) int {
	n := 0
	for i := 0; i < len(path); {
		r, size := utf8.DecodeRuneInString(path[i:])
		if (r == utf8.RuneError && size == 1) || r == 0x7f {
			n += 3
		} else {
			n += size
		}
		i += size
	}
	return n
}
