// Package scratchformat holds what the transfer adapter and the instance manager
// share about the Worker's scratch: the names of its entries, which are persisted
// on disk, the mark of a hydrate that failed before it touched the working dir,
// and the mark of a member the member-name rule refuses.
package scratchformat

import "errors"

// GenerationMarkerFile records the authoritative generation of a local working
// set inside scratchDir/<server_id>. The marker shares that tree's lifecycle.
const GenerationMarkerFile = ".mcsd_generation"

// HydratePrefix starts the names of per-hydrate temp and superseded trees at
// the scratch root. Held-set scans skip them and cleanup sweeps reclaim them.
const HydratePrefix = ".hydrate-"

// ErrBeforeSwap marks a hydrate error from before the swap's first rename, which
// left the working dir as it was (issue #4041). A hydrate error that does not wrap
// it may come from the swap, after which the working dir can be changed or absent.
var ErrBeforeSwap = errors.New("before the swap")

// ErrMemberNameRefused marks a working-set member the member-name rule refuses
// (proto/contract/member_name_limits.json, issue #3976): a directory deeper than
// 128 levels, a name longer than 255 bytes, or a path longer than 4,095 bytes. The
// snapshot walk refuses to pack a name longer than 255 bytes with it, and a hydrate
// refuses with it, before its swap, a stored working set the walk would refuse to
// pack.
var ErrMemberNameRefused = errors.New("refused by the member-name rule")
