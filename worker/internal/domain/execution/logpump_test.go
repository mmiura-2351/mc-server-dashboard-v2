package execution

import (
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"testing"
)

// drainLogs reads every event until the channel closes.
func drainLogs(ch <-chan LogEvent) []LogEvent {
	var out []LogEvent
	for ev := range ch {
		out = append(out, ev)
	}
	return out
}

func TestLogPumpScanEmitsLinesPerStream(t *testing.T) {
	p := NewLogPump("s1", 16)
	var wg = make(chan struct{}, 2)
	go func() { p.Scan(strings.NewReader("alpha\nbeta\n"), LogStreamStdout); wg <- struct{}{} }()
	go func() { p.Scan(strings.NewReader("oops\n"), LogStreamStderr); wg <- struct{}{} }()
	<-wg
	<-wg
	p.Close()

	got := drainLogs(p.Logs())
	if len(got) != 3 {
		t.Fatalf("got %d lines, want 3: %+v", len(got), got)
	}
	for _, ev := range got {
		if ev.ServerID != "s1" {
			t.Fatalf("ServerID = %q, want s1", ev.ServerID)
		}
	}
	// stdout lines preserve content and stream.
	if got[0].Line != "alpha" && got[1].Line != "alpha" {
		t.Fatalf("missing alpha line: %+v", got)
	}
}

// A single line far longer than any read buffer is truncated with a marker, AND
// the stream keeps flowing: the line after the giant one is still emitted. The
// old bufio.Scanner path surfaced ErrTooLong on such a line and stopped
// scanning, losing every subsequent line; the ReadSlice reader recovers instead.
func TestLogPumpScanTruncatesOversizedLineAndContinues(t *testing.T) {
	p := NewLogPump("s1", 16)
	huge := strings.Repeat("z", 4*1024*1024) // well past any bufio default buffer
	r := strings.NewReader(huge + "\n" + "after\n")
	p.Scan(r, LogStreamStdout)
	p.Close()

	got := drainLogs(p.Logs())
	if len(got) != 2 {
		t.Fatalf("got %d lines, want 2 (truncated giant + the line after it): lengths=%v", len(got), summarize(got))
	}
	want := strings.Repeat("z", MaxLogLineBytes) + truncationMarker
	if got[0].Line != want {
		t.Fatalf("first line len=%d, want truncated to %d + marker", len(got[0].Line), MaxLogLineBytes)
	}
	if got[1].Line != "after" {
		t.Fatalf("second line = %q, want the line after the oversized one", got[1].Line)
	}
}

// A final line with no trailing newline (the stream ends at EOF mid-line) is
// still emitted: Scan flushes the trailing partial when ReadSlice returns EOF.
func TestLogPumpScanEmitsUnterminatedFinalLine(t *testing.T) {
	p := NewLogPump("s1", 16)
	p.Scan(strings.NewReader("abc"), LogStreamStdout)
	p.Close()

	got := drainLogs(p.Logs())
	if len(got) != 1 || got[0].Line != "abc" {
		t.Fatalf("got %+v, want one line %q", got, "abc")
	}
}

// summarize renders just the line lengths so a failure does not dump megabytes.
func summarize(evs []LogEvent) []int {
	out := make([]int, len(evs))
	for i, e := range evs {
		out[i] = len(e.Line)
	}
	return out
}

func TestLogPumpTruncatesLongLine(t *testing.T) {
	p := NewLogPump("s1", 4)
	long := strings.Repeat("x", MaxLogLineBytes+50)
	p.Emit(long, LogStreamStdout)
	p.Close()

	got := drainLogs(p.Logs())
	if len(got) != 1 {
		t.Fatalf("got %d lines, want 1", len(got))
	}
	want := strings.Repeat("x", MaxLogLineBytes) + truncationMarker
	if got[0].Line != want {
		t.Fatalf("line length = %d, want truncated to %d + marker", len(got[0].Line), MaxLogLineBytes)
	}
}

// countDelivered splits drained events into real lines and drop markers, and
// sums the counts the markers report. A marker must be on stderr.
func countDelivered(t *testing.T, evs []LogEvent) (lines, markers, reported int) {
	t.Helper()
	re := regexp.MustCompile(`^\[mcsd\] dropped (\d+) log line\(s\) under backpressure$`)
	for _, ev := range evs {
		m := re.FindStringSubmatch(ev.Line)
		if m == nil {
			lines++
			continue
		}
		if ev.Stream != LogStreamStderr {
			t.Fatalf("drop marker should be on stderr, got stream %v", ev.Stream)
		}
		n, err := strconv.Atoi(m[1])
		if err != nil {
			t.Fatalf("marker count %q: %v", m[1], err)
		}
		markers++
		reported += n
	}
	return lines, markers, reported
}

// Under backpressure the pump drops the oldest line and reports every dropped
// line in a marker (issue #4536): the real lines delivered plus the marker
// counts add up to the lines produced. With no consumer the buffer ends up
// holding a single marker, not one "dropped 1" marker per overflow.
func TestLogPumpDropsOldestWithMarker(t *testing.T) {
	const bufSize = 4
	const produced = 1000

	// No consumer: a burst overflows the buffer, then it is drained.
	p := NewLogPump("s1", bufSize)
	for i := 0; i < produced; i++ {
		p.Emit(fmt.Sprintf("line-%d", i), LogStreamStdout)
	}
	p.Close()
	lines, markers, reported := countDelivered(t, drainLogs(p.Logs()))
	if markers != 1 || lines+reported != produced {
		t.Fatalf("no consumer: %d real lines and %d marker(s) reporting %d dropped; want 1 marker and lines+dropped = %d",
			lines, markers, reported, produced)
	}

	// A consumer drains while the producer overflows the buffer: markers are
	// queued, received, and evicted along the way, and none of their counts may
	// be lost.
	p = NewLogPump("s1", bufSize)
	done := make(chan []LogEvent, 1)
	go func() { done <- drainLogs(p.Logs()) }()
	for i := 0; i < 20*produced; i++ {
		p.Emit(fmt.Sprintf("line-%d", i), LogStreamStdout)
	}
	p.Close()
	lines, markers, reported = countDelivered(t, <-done)
	if lines+reported != 20*produced {
		t.Fatalf("draining consumer: %d real lines and %d marker(s) reporting %d dropped; want lines+dropped = %d",
			lines, markers, reported, 20*produced)
	}

	// One line overflows, then the consumer keeps exact pace: it receives one
	// event per emitted line, so each emit finds exactly one free slot. Queueing
	// the marker there would cost a real line, so after the first overflow no
	// further line may be lost. The consumer then empties the full buffer before
	// Close, so the final marker takes no line's slot.
	p = NewLogPump("s1", bufSize)
	var got []LogEvent
	for i := 0; i <= bufSize; i++ {
		p.Emit(fmt.Sprintf("line-%d", i), LogStreamStdout)
	}
	for i := bufSize + 1; i < produced; i++ {
		got = append(got, <-p.Logs())
		p.Emit(fmt.Sprintf("line-%d", i), LogStreamStdout)
	}
	for i := 0; i < bufSize; i++ {
		got = append(got, <-p.Logs())
	}
	p.Close()
	lines, markers, reported = countDelivered(t, append(got, drainLogs(p.Logs())...))
	if lines != produced-1 || lines+reported != produced {
		t.Fatalf("lockstep consumer: %d real lines and %d marker(s) reporting %d dropped; want %d lines and lines+dropped = %d",
			lines, markers, reported, produced-1, produced)
	}
}

// Emits after Close are dropped and never panic on the closed channel.
func TestLogPumpEmitAfterCloseIsNoOp(t *testing.T) {
	p := NewLogPump("s1", 2)
	p.Close()
	p.Emit("late", LogStreamStdout) // must not panic
	if _, ok := <-p.Logs(); ok {
		t.Fatal("expected no lines after Close")
	}
}

// The pump fires its readiness signal when a Minecraft "Done (X.XXXs)! For
// help" startup line passes through, so a driver can hold StateStarting until
// the server is actually accepting connections (issue #345).
func TestLogPumpReadyOnDoneLine(t *testing.T) {
	p := NewLogPump("s1", 16)
	p.Emit(`[12:00:00] [Server thread/INFO]: Done (12.345s)! For help, type "help"`, LogStreamStdout)

	select {
	case <-p.Ready():
	default:
		t.Fatal("expected Ready to fire on the Done startup line")
	}
}

// A line that is not the readiness marker leaves Ready unfired.
func TestLogPumpNotReadyOnOtherLines(t *testing.T) {
	p := NewLogPump("s1", 16)
	p.Emit("[Server thread/INFO]: Preparing spawn area: 23%", LogStreamStdout)

	select {
	case <-p.Ready():
		t.Fatal("Ready fired on a non-readiness line")
	default:
	}
}

// When the CRLF line ending spans the 4096-byte ReadSlice buffer boundary
// (content length ≡ 4095 mod 4096 so the CR is the last byte of one read and
// the LF begins the next), the trailing CR must still be stripped — matching
// the container demux path (issue #2067).
func TestLogPumpScanTrimsCRLFAcrossReadSliceBoundary(t *testing.T) {
	p := NewLogPump("s1", 16)
	// 4095 content bytes + \r\n: the CR lands on the 4096th byte (last in the
	// default bufio buffer), triggering ErrBufferFull, and the LF starts the
	// next read.
	content := strings.Repeat("a", 4095)
	r := strings.NewReader(content + "\r\n")
	p.Scan(r, LogStreamStdout)
	p.Close()

	got := drainLogs(p.Logs())
	if len(got) != 1 {
		t.Fatalf("got %d lines, want 1", len(got))
	}
	if got[0].Line != content {
		t.Fatalf("trailing CR not stripped: len(line)=%d, want %d (line suffix %q)",
			len(got[0].Line), len(content), got[0].Line[len(got[0].Line)-5:])
	}
}

// Ready is a one-shot: a second matching line does not re-close the channel
// (which would panic).
func TestLogPumpReadyFiresOnce(t *testing.T) {
	p := NewLogPump("s1", 16)
	p.Emit(`Done (1.000s)! For help, type "help"`, LogStreamStdout)
	p.Emit(`Done (2.000s)! For help, type "help"`, LogStreamStdout)

	select {
	case <-p.Ready():
	default:
		t.Fatal("expected Ready to fire")
	}
}
