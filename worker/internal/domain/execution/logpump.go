package execution

import (
	"bufio"
	"fmt"
	"io"
	"regexp"
	"sync"
	"time"
)

// MaxLogLineBytes bounds a single captured log line. A longer line is truncated
// at this length and marked so the API and operators know it was cut, rather
// than streaming an unbounded line onto the control plane (FR-MON-2).
const MaxLogLineBytes = 8 * 1024

// truncationMarker is appended to a line that exceeded MaxLogLineBytes.
const truncationMarker = "…[truncated]"

// readyMarker matches the Minecraft server's startup-complete line, e.g.
// `[Server thread/INFO]: Done (12.345s)! For help, type "help"`. Vanilla, Paper
// and Forge all print this once the server is listening (RCON included), so it
// is the readiness signal a driver waits for before reporting StateRunning
// (issue #345).
var readyMarker = regexp.MustCompile(`Done \([0-9.]+s\)! For help`)

// LogPump captures a server's stdout/stderr line by line into a bounded, lossy
// per-instance buffer (FR-MON-2). Logs are best-effort: under backpressure the
// pump drops the oldest buffered line and counts it. When a later line finds
// room for both, or at Close, it first queues one marker line reporting every
// line dropped since the previous marker; until Close it keeps at most one such
// marker in the buffer (issue #4536). This mirrors the status event posture
// (issue #96) — log volume is the forcing function, so the capture path never
// blocks the server process. Logs are transient relay-only at M1
// (REQUIREMENTS.md Section 6.13): the pump streams, it does not persist.
type LogPump struct {
	serverID string
	out      chan LogEvent

	// ready is closed once a captured line matches readyMarker, signalling the
	// server is up and listening (issue #345). readyOnce guards the one-shot close.
	ready     chan struct{}
	readyOnce sync.Once

	// mu guards the fields below and every send on out, so only one goroutine
	// sends at a time and a send into a free slot never blocks.
	mu sync.Mutex
	// dropped counts the lost lines that no queued marker reports yet.
	dropped uint64
	// sent counts every event ever sent on out, so sent-len(out) is how many
	// have left it (to the consumer or by eviction).
	sent uint64
	// marker is the drop marker in out while markerQueued; markerCount is the
	// count it reports and markerSeq its place in the send order.
	marker       LogEvent
	markerCount  uint64
	markerSeq    uint64
	markerQueued bool
	closed       bool
}

// NewLogPump builds a pump for serverID with an out buffer of bufSize lines.
// A bufSize <= 0 is treated as 1 so the channel is always usable.
func NewLogPump(serverID string, bufSize int) *LogPump {
	if bufSize <= 0 {
		bufSize = 1
	}
	return &LogPump{
		serverID: serverID,
		out:      make(chan LogEvent, bufSize),
		ready:    make(chan struct{}),
	}
}

// Logs is the captured-line stream. It closes once every Scan goroutine has
// finished and Close has been called.
func (p *LogPump) Logs() <-chan LogEvent { return p.out }

// Ready is closed the first time a captured line reports the server finished
// starting (the Minecraft "Done (X.XXXs)! For help" line). A driver selects on
// it to hold StateStarting until the server is actually listening (issue #345).
// It never fires if the marker is never seen; the driver pairs it with a
// bounded fallback timeout.
func (p *LogPump) Ready() <-chan struct{} { return p.ready }

// markReadyIfDone closes the ready channel (once) when line is the startup-
// complete marker.
func (p *LogPump) markReadyIfDone(line string) {
	if readyMarker.MatchString(line) {
		p.readyOnce.Do(func() { close(p.ready) })
	}
}

// WaitReady blocks until the server signals readiness (ready closed), the
// fallback timeout elapses, or the instance exits first (exited closed). It
// reports whether the caller should transition starting→running: true when the
// server became ready or the fallback fired, false when the instance exited
// first (the exit path owns the terminal state). The fallback bounds the wait so
// a server whose log format omits the marker never sticks in starting forever
// (issue #345).
func WaitReady(ready, exited <-chan struct{}, fallback time.Duration) bool {
	timer := time.NewTimer(fallback)
	defer timer.Stop()
	select {
	case <-ready:
		return true
	case <-timer.C:
		return true
	case <-exited:
		return false
	}
}

// Scan reads r line by line and emits each as a LogEvent on the given stream
// until r reaches EOF or errors. It returns when r is exhausted; callers run it
// in a goroutine per stream (stdout, stderr). A line longer than MaxLogLineBytes
// is truncated with a marker and the scan continues — an oversized line never
// stops the stream. It uses a bufio.Reader ReadSlice loop rather than a
// bufio.Scanner so an over-long line is recovered (the Scanner surfaced it as
// ErrTooLong and stopped, losing the rest of the stream).
func (p *LogPump) Scan(r io.Reader, stream LogStream) {
	br := bufio.NewReader(r)
	for {
		// kept holds at most MaxLogLineBytes content bytes; truncated records that
		// the line exceeded the cap so the marker is appended. Excess bytes of an
		// oversized line are read and discarded until the newline arrives.
		var kept []byte
		truncated := false
		for {
			chunk, err := br.ReadSlice('\n')
			content := chunk
			if err == nil {
				content = trimLineEnd(chunk) // drop the trailing \n (and any \r).
			}
			if room := MaxLogLineBytes - len(kept); room > 0 {
				if len(content) > room {
					kept = append(kept, content[:room]...)
					truncated = true
				} else {
					kept = append(kept, content...)
				}
			} else if len(content) > 0 {
				truncated = true
			}

			if err == nil {
				break // ReadSlice stopped at a newline: the line is complete.
			}
			if err == bufio.ErrBufferFull {
				continue // line longer than bufio's buffer; keep reading it.
			}
			// io.EOF or a read error: emit any trailing partial, then stop.
			if len(kept) > 0 || truncated {
				p.emitScanLine(kept, truncated, stream)
			}
			return
		}
		// Strip a trailing \r that a buffer-boundary split left in kept:
		// when CRLF spans the ReadSlice boundary, trimLineEnd only sees the
		// final chunk (\n) and the \r from the previous chunk stays (#2067).
		if n := len(kept); n > 0 && kept[n-1] == '\r' {
			kept = kept[:n-1]
		}
		p.emitScanLine(kept, truncated, stream)
	}
}

// emitScanLine emits one scanned line, appending the truncation marker when the
// line overflowed MaxLogLineBytes.
func (p *LogPump) emitScanLine(kept []byte, truncated bool, stream LogStream) {
	line := string(kept)
	if truncated {
		line += truncationMarker
	}
	p.emit(line, stream)
}

// trimLineEnd drops a trailing \n and any preceding \r from a ReadSlice result.
func trimLineEnd(b []byte) []byte {
	if n := len(b); n > 0 && b[n-1] == '\n' {
		b = b[:n-1]
	}
	if n := len(b); n > 0 && b[n-1] == '\r' {
		b = b[:n-1]
	}
	return b
}

// Emit queues one already-formed line, truncating it to MaxLogLineBytes. It is
// the entry point for callers that demux their own framing (the container
// driver) rather than scanning a raw byte stream. It never blocks: see emit.
func (p *LogPump) Emit(line string, stream LogStream) {
	p.emit(truncate(line), stream)
}

// emit queues a line, dropping the oldest buffered event under backpressure.
// Before the line, it queues a marker for the lines dropped so far when no
// earlier marker is still queued and two slots are free: taking the line's own
// slot would evict a real line and cost another drop. It never blocks the
// caller (the server process's output).
func (p *LogPump) emit(line string, stream LogStream) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return
	}

	// Detect the readiness marker before queuing, so a Done line still fires Ready
	// even if backpressure later drops it from the buffer (issue #345).
	p.markReadyIfDone(line)

	if p.markerQueued && p.removed() > p.markerSeq {
		p.markerQueued = false // the consumer has received it
	}
	if p.dropped > 0 && !p.markerQueued && cap(p.out)-len(p.out) >= 2 {
		p.queueMarker()
	}

	ev := LogEvent{ServerID: p.serverID, Line: line, Stream: stream}
	if len(p.out) == cap(p.out) {
		p.evictOldest()
	}
	p.send(ev)
}

// removed reports how many events have left out, to the consumer or by
// eviction. Call it with mu held.
func (p *LogPump) removed() uint64 { return p.sent - uint64(len(p.out)) }

// send queues ev on out. Call it with mu held and a slot free: only the consumer
// acts on out concurrently, and receiving only frees more slots, so the send
// never blocks.
func (p *LogPump) send(ev LogEvent) {
	p.out <- ev
	p.sent++
}

// queueMarker queues a marker reporting every line dropped so far and resets
// the count. Call it with mu held and a slot free.
func (p *LogPump) queueMarker() {
	p.marker = LogEvent{
		ServerID: p.serverID,
		Line:     fmt.Sprintf("[mcsd] dropped %d log line(s) under backpressure", p.dropped),
		Stream:   LogStreamStderr,
	}
	p.markerCount, p.markerSeq, p.markerQueued = p.dropped, p.sent, true
	p.dropped = 0
	p.send(p.marker)
}

// evictOldest drops the oldest event in out to free a slot. A dropped line is
// counted; a dropped marker hands its count back, so the next marker reports
// it. Call it with mu held.
func (p *LogPump) evictOldest() {
	before := p.removed()
	select {
	case ev := <-p.out:
		// The marker left out during this receive when its place lies between
		// the counts before and after. The value check settles which of the two
		// receivers got it when the consumer received at the same time.
		if p.markerQueued && before <= p.markerSeq && p.markerSeq < p.removed() && ev == p.marker {
			p.dropped += p.markerCount
			p.markerQueued = false
			return
		}
		p.dropped++
	default: // the consumer emptied out meanwhile
	}
}

// Close marks the pump closed and shuts the out channel so the consumer's range
// ends. It must be called after every Scan goroutine has returned. Further emits
// after Close are dropped. Lines dropped since the last marker get a final
// marker, even beside one still queued, and it takes the oldest event's slot
// when out is full.
func (p *LogPump) Close() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return
	}
	p.closed = true
	if p.dropped > 0 {
		if len(p.out) == cap(p.out) {
			p.evictOldest()
		}
		p.queueMarker()
	}
	close(p.out)
}

// truncate caps line at MaxLogLineBytes, appending a marker when it was cut.
func truncate(line string) string {
	if len(line) <= MaxLogLineBytes {
		return line
	}
	return line[:MaxLogLineBytes] + truncationMarker
}
