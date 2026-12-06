package rcon

import (
	"context"
	"errors"
	"net"
	"slices"
	"sync"
	"testing"
	"testing/synctest"
	"time"
)

// Commands sent to one server over separate connections go out one at a time,
// and each reply carries only its own command's output (issue #4257). Minecraft
// collects the output of every RCON connection in one shared command source, so
// two commands in flight at once read each other's output: a console save-all
// answered with the driver's periodic list, a snapshot's save-on with the error
// for Execute's empty marker command.
func TestCommandsToOneServerRunOneAtATimeAndGetOnlyTheirOwnReply(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		src := newCommandSource(map[string]string{
			"say hi":   "[Server] hi",
			"list":     "There are 0 of a max of 5 players online:",
			"save-off": "Automatic saving is now disabled",
		})
		type result struct {
			line, reply string
			err         error
		}
		gates := NewGates()
		results := make(chan result, len(src.output))
		for line := range src.output {
			c := src.connect(t, gates, "srv-1")
			go func() {
				reply, err := c.Execute(context.Background(), line)
				results <- result{line, reply, err}
			}()
		}

		for range src.output {
			synctest.Wait()
			held := src.holding()
			if len(held) != 1 {
				t.Errorf("the server holds %q at once, want exactly one command", held)
			}
			src.release <- struct{}{}
			r := <-results
			if r.err != nil {
				t.Fatalf("Execute(%q): %v", r.line, r.err)
			}
			if r.reply != src.output[r.line] {
				t.Errorf("Execute(%q) = %q, want only its own output %q", r.line, r.reply, src.output[r.line])
			}
		}
	})
}

// A command waiting for its server's gate waits only as long as its caller's
// context allows, and has then written nothing: the connection is still good.
// That keeps the stop and the snapshot quiesce inside their own deadlines while
// another connection's command holds the gate for up to a whole per-leg ceiling.
func TestAGateWaitEndsAtTheCallersDeadline(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		gates := NewGates()
		hungConn, hungEnd := net.Pipe()
		go hungPeer(hungEnd, true)
		hung := gatedClient(t, hungConn, gates, "srv-1")
		holderDone := make(chan struct{})
		go func() {
			defer close(holderDone)
			_, _ = hung.Execute(context.Background(), "save-all")
		}()
		synctest.Wait() // the save-all is on the wire, holding the gate

		src := newCommandSource(map[string]string{"list": "There are 0 of a max of 5 players online:"})
		close(src.release) // commands finish at once
		c := src.connect(t, gates, "srv-1")
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()

		start := time.Now()
		_, err := c.Execute(ctx, "list")
		if elapsed := time.Since(start); elapsed != 5*time.Second {
			t.Fatalf("Execute returned after %v, want 5s: the caller's deadline", elapsed)
		}
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("Execute error = %v, want context.DeadlineExceeded", err)
		}
		synctest.Wait()
		if got := src.received(); len(got) != 0 {
			t.Fatalf("the server received %q from a command that never got the gate", got)
		}

		// The hung save-all gives the gate up at its 30 s ceiling.
		reply, err := c.Execute(context.Background(), "list")
		if err != nil || reply != src.output["list"] {
			t.Fatalf("Execute once the gate frees = %q, %v; want %q", reply, err, src.output["list"])
		}
		<-holderDone
	})
}

// gatedClient authenticates over conn and gates the client with the other
// connections to serverID in gates, as Gates.OpenFromWorkingDir does for one it
// dials. The connection is closed when the test ends.
func gatedClient(t *testing.T, conn net.Conn, gates *Gates, serverID string) *Client {
	t.Helper()
	c, err := NewClient(context.Background(), conn, "pipe", "secret")
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	t.Cleanup(func() { _ = c.Close() })
	c.gate = gates.gate(serverID)
	return c
}

// commandSource is the server end of RCON for one Minecraft server, serving any
// number of in-memory connections. Like vanilla, it keeps one output buffer for
// all of them: a command clears it and writes its own output there, and the
// reply is what the buffer holds when the command finishes. A command finishes
// only when the test sends on release, so a test can see how many are in flight
// at once. Execute's empty marker command is a command too: it writes vanilla's
// error for an empty command and finishes at once.
type commandSource struct {
	// output maps a command line to the output it writes.
	output  map[string]string
	release chan struct{}

	mu   sync.Mutex
	buf  string
	held []string
	got  []string
}

const unknownCommand = "Unknown or incomplete command, see below for error<--[HERE]"

func newCommandSource(output map[string]string) *commandSource {
	return &commandSource{output: output, release: make(chan struct{})}
}

// connect opens a connection to the source and returns its client, gated as
// gatedClient does.
func (s *commandSource) connect(t *testing.T, gates *Gates, serverID string) *Client {
	t.Helper()
	conn, peer := net.Pipe()
	go s.serve(peer)
	return gatedClient(t, conn, gates, serverID)
}

// holding is the commands in flight now.
func (s *commandSource) holding() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.held)
}

// received is every command line the source has read, markers excluded.
func (s *commandSource) received() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.got)
}

func (s *commandSource) serve(conn net.Conn) {
	defer func() { _ = conn.Close() }()
	for {
		id, typ, line, err := readPacket(conn)
		if err != nil {
			return
		}
		if typ == typeAuth {
			if writePacket(conn, id, typeAuthResponse, "") != nil {
				return
			}
			continue
		}
		var reply string
		if line == "" {
			s.mu.Lock()
			s.buf = unknownCommand
			reply = s.buf
			s.mu.Unlock()
		} else {
			reply = s.run(line)
		}
		if writePacket(conn, id, typeResponseValue, reply) != nil {
			return
		}
	}
}

// run writes line's output to the shared buffer, holds until released, and
// returns what the buffer holds then.
func (s *commandSource) run(line string) string {
	s.mu.Lock()
	s.got = append(s.got, line)
	s.buf = s.output[line]
	s.held = append(s.held, line)
	s.mu.Unlock()
	<-s.release
	s.mu.Lock()
	defer s.mu.Unlock()
	s.held = slices.DeleteFunc(s.held, func(h string) bool { return h == line })
	return s.buf
}
