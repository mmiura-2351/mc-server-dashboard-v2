package rcon

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"io"
	"math"
	"net"
	"os"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// mcReadSettle is how long the fake server waits for the wire to go quiet before
// each command read, so "what one read() returns" is what the client has actually
// put on the wire rather than a race. Two packets written back-to-back land within
// microseconds on loopback, so this window makes a client that keeps two request
// packets in flight fail deterministically; a client that keeps only one in
// flight is unaffected however long the window is.
//
// The settle covers only the post-auth (command) read, not the auth read: the
// sequencing it catches is a property of the EXEC_COMMAND path (a command written
// back-to-back with its end-of-response marker, issue #2618), and the auth
// handshake only ever puts a single packet on the wire. Keeping the auth read off
// the settle also keeps this constant decoupled from Dial's handshake deadline —
// raising it no longer eats into that budget (issue #2624). See serve().
const mcReadSettle = 25 * time.Millisecond

// errMCFraming is what the fake reports when a read carried something other than
// exactly one packet. See readPacketMC.
var errMCFraming = errors.New("fake mc server: read did not carry exactly one packet")

// fakeServer is an in-process RCON server for tests. It authenticates a single
// password and echoes a canned reply per command, recording what it saw.
//
// It frames reads the way Minecraft's own RCON server does, not the way a
// stream-oriented client would — see readPacketMC. That distinction is the whole
// point of the fake: a stub that reassembles the request stream accepts wire
// traffic vanilla Minecraft rejects, which is exactly how issue #2618 survived
// a full test suite.
type fakeServer struct {
	ln       net.Listener
	password string
	// reply maps a received command body to the reply body it returns.
	reply map[string]string
	// fragmentReply maps a received command body to multiple reply fragments
	// sent as separate RESPONSE_VALUE packets with the same id.
	fragmentReply map[string][]string
	// authFails forces the auth handshake to reject (id=-1).
	authFails bool
	// silent makes the server authenticate but never reply to an EXEC_COMMAND,
	// modelling an MC server hung mid-tick that accepts the TCP connect but goes
	// silent. The client's read then blocks until the test ends.
	silent bool
	// silentAuth makes the server accept the TCP connect but never send an
	// AUTH_RESPONSE, modelling a peer that wedges the dial+authenticate handshake.
	silentAuth bool

	got chan string
	// framingViolation carries the byte count of a read that did not carry
	// exactly one packet, so a test can report the cause instead of the bare EOF
	// the client sees once the server drops the connection.
	framingViolation chan int
}

func newFakeServer(t *testing.T, password string) *fakeServer {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	return serveFake(t, ln, password)
}

// serveFake runs a fakeServer on ln, which it closes at test cleanup.
func serveFake(t *testing.T, ln net.Listener, password string) *fakeServer {
	t.Helper()
	fs := &fakeServer{
		ln:               ln,
		password:         password,
		reply:            map[string]string{},
		fragmentReply:    map[string][]string{},
		got:              make(chan string, 8),
		framingViolation: make(chan int, 1),
	}
	go fs.serve()
	t.Cleanup(func() { _ = ln.Close() })
	return fs
}

func (fs *fakeServer) addr() string { return fs.ln.Addr().String() }

func (fs *fakeServer) serve() {
	conn, err := fs.ln.Accept()
	if err != nil {
		return
	}
	defer func() { _ = conn.Close() }()

	// settle turns on once the handshake is done, so the settle window covers the
	// command reads (where a client can keep two request packets in flight) but
	// not the single-packet auth read. See mcReadSettle.
	settle := false
	for {
		id, typ, body, n, err := readPacketMC(conn, settle)
		if errors.Is(err, errMCFraming) {
			// Vanilla drops the connection on a malformed read without executing
			// anything. Record the byte count first so a test can name the cause.
			select {
			case fs.framingViolation <- n:
			default:
			}
			return
		}
		if err != nil {
			return
		}
		switch typ {
		case typeAuth:
			if fs.silentAuth {
				continue // Deliberately never send an AUTH_RESPONSE.
			}
			respID := id
			if fs.authFails || body != fs.password {
				respID = -1
			}
			// Server sends an (empty) RESPONSE_VALUE then the AUTH_RESPONSE.
			_ = writePacket(conn, id, typeResponseValue, "")
			_ = writePacket(conn, respID, typeAuthResponse, "")
			settle = true // command reads settle; the auth read did not.
		case typeExecCommand:
			fs.got <- body
			if fs.silent {
				continue // Deliberately never reply.
			}
			if fragments, ok := fs.fragmentReply[body]; ok {
				for _, frag := range fragments {
					_ = writePacket(conn, id, typeResponseValue, frag)
				}
			} else {
				_ = writePacket(conn, id, typeResponseValue, fs.reply[body])
			}
		}
	}
}

func TestDialExecute(t *testing.T) {
	fs := newFakeServer(t, "secret")
	fs.reply["list"] = "There are 2 players online"

	ctx := context.Background()
	c, err := Dial(ctx, fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	defer func() { _ = c.Close() }()

	out, err := c.Execute(ctx, "list")
	if err != nil {
		t.Fatalf("Execute: %v", err)
	}
	if out != "There are 2 players online" {
		t.Fatalf("Execute reply = %q", out)
	}
	select {
	case got := <-fs.got:
		if got != "list" {
			t.Fatalf("server received %q, want list", got)
		}
	case <-time.After(time.Second):
		t.Fatal("server never received command")
	}
}

// newSilentFakeServer accepts and authenticates but never replies to an
// EXEC_COMMAND. See fakeServer.silent. Its listener is a closingListener, so the
// cleanup that closes it also ends a client read still waiting on the server.
func newSilentFakeServer(t *testing.T, password string) *fakeServer {
	t.Helper()
	raw, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	ln := &closingListener{Listener: raw}
	fs := &fakeServer{
		ln:               ln,
		password:         password,
		reply:            map[string]string{},
		fragmentReply:    map[string][]string{},
		silent:           true,
		got:              make(chan string, 8),
		framingViolation: make(chan int, 1),
	}
	go fs.serve()
	t.Cleanup(func() { _ = ln.Close() })
	return fs
}

// With no deadline on ctx, Execute against a silent server must not block
// forever: it falls back to the default per-call deadline and returns an error.
func TestExecuteDefaultDeadlineUnblocksSilentServer(t *testing.T) {
	prev := defaultExecuteTimeout
	defaultExecuteTimeout = 100 * time.Millisecond
	t.Cleanup(func() { defaultExecuteTimeout = prev })

	fs := newSilentFakeServer(t, "secret")
	c, err := Dial(context.Background(), fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	defer func() { _ = c.Close() }()

	var wg sync.WaitGroup
	done := make(chan error, 1)
	wg.Add(1)
	go func() {
		defer wg.Done()
		_, err := c.Execute(context.Background(), "list")
		done <- err
	}()
	// Close the connection on cleanup so a hung Execute unblocks, then wait for
	// the goroutine to finish: it can never be left running past the test (racing
	// the t.Cleanup that restores defaultExecuteTimeout) even on the failure path.
	t.Cleanup(func() {
		_ = c.Close()
		wg.Wait()
	})
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("Execute returned nil against a silent server, want timeout error")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Execute hung past the default deadline against a silent server")
	}
}

// Cancelling ctx must unblock a read that is waiting on a silent server promptly,
// well before the default deadline.
func TestExecuteCtxCancellationUnblocksSilentServer(t *testing.T) {
	prev := defaultExecuteTimeout
	defaultExecuteTimeout = time.Hour // ensure it is cancellation, not the deadline, that unblocks
	t.Cleanup(func() { defaultExecuteTimeout = prev })

	fs := newSilentFakeServer(t, "secret")
	c, err := Dial(context.Background(), fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	defer func() { _ = c.Close() }()

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { _, err := c.Execute(ctx, "list"); done <- err }()

	// Wait until the server has received the command, so the client is blocked
	// in read, then cancel.
	select {
	case <-fs.got:
	case <-time.After(time.Second):
		t.Fatal("server never received command")
	}
	cancel()

	select {
	case err := <-done:
		// The failure was caused by ctx cancellation, so Execute must surface
		// ctx.Err() rather than the opaque underlying i/o timeout.
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("Execute error = %v, want context.Canceled", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Execute did not unblock promptly after ctx cancellation")
	}
}

// Execute must never keep two request packets in flight (issue #2618): vanilla
// Minecraft reads one packet per read() and drops the connection when the length
// prefix does not match the bytes that read returned, so a command written
// back-to-back with its end-of-response marker lands in one read and kills the
// connection before either command runs. Against a real 1.21.1 server that made
// every save-off / save-all fail with "rcon: read length: EOF", so no running
// server could be quiesced.
func TestExecuteKeepsOneRequestPacketInFlight(t *testing.T) {
	fs := newFakeServer(t, "secret")
	fs.reply["save-off"] = "Automatic saving is now disabled"

	ctx := context.Background()
	c, err := Dial(ctx, fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	defer func() { _ = c.Close() }()

	out, execErr := c.Execute(ctx, "save-off")
	select {
	case n := <-fs.framingViolation:
		t.Fatalf("server read %d bytes in one read: Execute put two request packets on the wire at once, "+
			"which vanilla Minecraft rejects as one malformed packet (Execute error = %v)", n, execErr)
	default:
	}
	if execErr != nil {
		t.Fatalf("Execute: %v", execErr)
	}
	if want := "Automatic saving is now disabled"; out != want {
		t.Fatalf("Execute reply = %q, want %q", out, want)
	}
}

// A command whose reply body is empty must still complete. Vanilla always sends
// at least one RESPONSE_VALUE per command — measured on 1.21.1, where `say` and
// `me` reply with a zero-byte body rather than nothing at all — which is what
// lets Execute wait for the first reply before writing its marker. A server that
// answered some command with no packet would strand that wait, so pin the
// boundary.
func TestExecuteEmptyReplyCompletes(t *testing.T) {
	fs := newFakeServer(t, "secret")
	fs.reply["say hello"] = ""

	ctx := context.Background()
	c, err := Dial(ctx, fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	defer func() { _ = c.Close() }()

	out, err := c.Execute(ctx, "say hello")
	if err != nil {
		t.Fatalf("Execute: %v", err)
	}
	if out != "" {
		t.Fatalf("Execute reply = %q, want empty", out)
	}
}

// recordingConn records the bytes of every Write call, so a test can see how the
// client split its traffic across writes.
type recordingConn struct {
	net.Conn
	mu     sync.Mutex
	writes [][]byte
}

func (r *recordingConn) Write(p []byte) (int, error) {
	r.mu.Lock()
	r.writes = append(r.writes, append([]byte(nil), p...))
	r.mu.Unlock()
	return r.Conn.Write(p)
}

// Vanilla RCON accepts a packet only when it arrives in ONE read (measured on
// 1.16.5, issue #3366): a packet written in two parts more than ~1 ms apart was
// dropped 100/100 times, even a 114-byte one, and two back-to-back writes were
// dropped 23-37% of the time. So every packet the client sends -- the auth, the
// command and the end-of-response marker -- must leave in a single Write that
// carries exactly that packet. The command is the largest one the server accepts
// (MaxConsoleLineBytes in instancemanager), so a split at any size shows here.
func TestEveryPacketIsOneWrite(t *testing.T) {
	srv, cli := net.Pipe()
	rec := &recordingConn{Conn: cli}
	t.Cleanup(func() { _ = cli.Close() })

	go func() {
		defer func() { _ = srv.Close() }()
		authID, _, _, err := readPacket(srv)
		if err != nil {
			return
		}
		_ = writePacket(srv, authID, typeAuthResponse, "")
		cmdID, _, _, err := readPacket(srv)
		if err != nil {
			return
		}
		_ = writePacket(srv, cmdID, typeResponseValue, "ok")
		markerID, _, _, err := readPacket(srv)
		if err != nil {
			return
		}
		_ = writePacket(srv, markerID, typeResponseValue, "")
	}()

	c := &Client{conn: rec, nextID: 1}
	if err := c.authenticate("secret"); err != nil {
		t.Fatalf("authenticate: %v", err)
	}
	if _, err := c.Execute(context.Background(), strings.Repeat("a", 1446)); err != nil {
		t.Fatalf("Execute: %v", err)
	}

	rec.mu.Lock()
	defer rec.mu.Unlock()
	if len(rec.writes) != 3 {
		t.Fatalf("client made %d Write calls for 3 packets (auth, command, marker), want exactly one each",
			len(rec.writes))
	}
	for i, w := range rec.writes {
		if len(w) < 4 || int(binary.LittleEndian.Uint32(w[0:4])) != len(w)-4 {
			t.Fatalf("Write %d carried %d bytes that are not exactly one whole packet: vanilla RCON drops "+
				"a packet that does not arrive in one read", i, len(w))
		}
	}
}

// A server that closes the connection without replying to a command dropped it:
// vanilla does that, without running the command, to a packet that did not arrive
// in one read (issue #3366). Execute names that case so it can be told apart from
// any other RCON failure. A close shows up as EOF when the server had read
// everything, and as a reset when bytes it never read were still queued -- the
// tail of a packet split across TCP segments.
func TestExecuteReportsADroppedCommand(t *testing.T) {
	t.Run("eof", func(t *testing.T) {
		srv, cli := net.Pipe()
		t.Cleanup(func() { _ = cli.Close() })
		go func() {
			_, _, _, _ = readPacket(srv)
			_ = srv.Close()
		}()

		c := &Client{conn: cli, nextID: 1}
		if _, err := c.Execute(context.Background(), "list"); !errors.Is(err, execution.ErrCommandDropped) {
			t.Fatalf("Execute error = %v, want execution.ErrCommandDropped", err)
		}
	})

	t.Run("reset", func(t *testing.T) {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatalf("listen: %v", err)
		}
		t.Cleanup(func() { _ = ln.Close() })
		go func() {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			_, _, _, _ = readPacket(conn)
			// Linger 0 makes Close send a RST, as a close with unread bytes does.
			_ = conn.(*net.TCPConn).SetLinger(0)
			_ = conn.Close()
		}()

		cli, err := net.Dial("tcp", ln.Addr().String())
		if err != nil {
			t.Fatalf("dial: %v", err)
		}
		t.Cleanup(func() { _ = cli.Close() })
		c := &Client{conn: cli, nextID: 1}
		if _, err := c.Execute(context.Background(), "list"); !errors.Is(err, execution.ErrCommandDropped) {
			t.Fatalf("Execute error = %v, want execution.ErrCommandDropped", err)
		}
	})
}

// scriptedConn answers every Write and then serves reply byte by byte as the
// server's response, failing with err once reply is used up. It pins exactly how
// many response bytes reached the client before the connection ended.
type scriptedConn struct {
	net.Conn
	reply []byte
	err   error
}

func (s *scriptedConn) Write(p []byte) (int, error) { return len(p), nil }

func (s *scriptedConn) Read(p []byte) (int, error) {
	if len(s.reply) == 0 {
		return 0, s.err
	}
	n := copy(p, s.reply)
	s.reply = s.reply[n:]
	return n, nil
}

func (s *scriptedConn) SetDeadline(time.Time) error { return nil }
func (s *scriptedConn) Close() error                { return nil }

// A command is dropped only when NO response byte arrived after it was written.
// Once any byte has arrived the server was answering -- it may have run the
// command and died mid-reply -- so the ordinary failure stands. The auth handshake
// is never a dropped command either.
func TestExecuteResponseBytesMeanNotDropped(t *testing.T) {
	var reply bytes.Buffer
	if err := writePacket(&reply, 1, typeResponseValue, "There are 2 players online"); err != nil {
		t.Fatal(err)
	}
	full := reply.Bytes()
	reset := &net.OpError{Op: "read", Net: "tcp", Err: os.NewSyscallError("read", syscall.ECONNRESET)}

	cases := []struct {
		name  string
		reply []byte
		err   error
	}{
		{"truncated length prefix", full[:2], io.EOF},
		{"complete prefix, truncated body", full[:7], io.EOF},
		{"reset after response bytes", full[:7], reset},
		// The whole first reply arrived, so the marker went out; the connection
		// then ended mid-stream (a lost marker reply or a later fragment).
		{"close after the first reply", full, io.EOF},
		{"reset after the first reply", full, reset},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c := &Client{conn: &scriptedConn{reply: tc.reply, err: tc.err}, nextID: 1}
			_, err := c.Execute(context.Background(), "list")
			if err == nil || errors.Is(err, execution.ErrCommandDropped) {
				t.Fatalf("Execute error = %v, want a failure that is not execution.ErrCommandDropped", err)
			}
		})
	}

	t.Run("auth", func(t *testing.T) {
		c := &Client{conn: &scriptedConn{err: io.EOF}, nextID: 1}
		err := c.authenticate("secret")
		if err == nil || errors.Is(err, execution.ErrCommandDropped) {
			t.Fatalf("authenticate error = %v, want a failure that is not execution.ErrCommandDropped", err)
		}
	})
}

// A server that stays silent has not dropped the command, it is hung: the round
// trip times out, and that must not read as a drop.
func TestExecuteTimeoutIsNotADroppedCommand(t *testing.T) {
	prev := defaultExecuteTimeout
	defaultExecuteTimeout = 100 * time.Millisecond
	t.Cleanup(func() { defaultExecuteTimeout = prev })

	// Cleanups run LIFO: register wg.Wait before the server, so the server's
	// closingListener, which also closes the connection it accepted, and the
	// client's Close both run before it. A hung Execute then ends, and a
	// regression fails at the guard below instead of at go test's timeout.
	var wg sync.WaitGroup
	t.Cleanup(func() { wg.Wait() })
	fs := newSilentFakeServer(t, "secret")
	c, err := Dial(context.Background(), fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	t.Cleanup(func() { _ = c.Close() })

	done := make(chan error, 1)
	wg.Add(1)
	go func() {
		defer wg.Done()
		_, err := c.Execute(context.Background(), "list")
		done <- err
	}()
	select {
	case err := <-done:
		if err == nil || errors.Is(err, execution.ErrCommandDropped) {
			t.Fatalf("Execute error = %v, want a timeout that is not execution.ErrCommandDropped", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Execute hung past the default deadline against a silent server")
	}
}

func TestDialAuthFailure(t *testing.T) {
	fs := newFakeServer(t, "secret")
	_, err := Dial(context.Background(), fs.addr(), "wrong")
	if !errors.Is(err, ErrAuthFailed) {
		t.Fatalf("Dial error = %v, want ErrAuthFailed", err)
	}
}

// With no deadline on ctx, Dial against an address that never completes the SYN
// handshake (firewalled / blackholed) must bound the TCP connect at the default
// fallback rather than ride the OS's ~2-minute SYN timeout (issue #832). It uses
// a TEST-NET-3 address (RFC 5737, guaranteed non-routable) so the SYN is dropped
// with no RST, exercising the connect bound rather than a fast refusal.
func TestDialDefaultDeadlineBoundsConnect(t *testing.T) {
	prev := defaultExecuteTimeout
	defaultExecuteTimeout = 100 * time.Millisecond
	t.Cleanup(func() { defaultExecuteTimeout = prev })

	done := make(chan error, 1)
	go func() {
		_, err := Dial(context.Background(), "203.0.113.1:25575", "secret")
		done <- err
	}()

	select {
	case err := <-done:
		if err == nil {
			t.Fatal("Dial returned nil against a non-accepting address, want timeout error")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Dial hung past the default deadline against a non-accepting address")
	}
}

// With no deadline on ctx, Dial against a peer that TCP-accepts but never sends
// an AUTH_RESPONSE must not block forever: the handshake falls back to the
// default per-call deadline and returns an error.
func TestDialDefaultDeadlineUnblocksSilentAuthServer(t *testing.T) {
	prev := defaultExecuteTimeout
	defaultExecuteTimeout = 100 * time.Millisecond
	t.Cleanup(func() { defaultExecuteTimeout = prev })

	raw, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	ln := &closingListener{Listener: raw}
	fs := &fakeServer{
		ln:               ln,
		password:         "secret",
		reply:            map[string]string{},
		silentAuth:       true,
		got:              make(chan string, 8),
		framingViolation: make(chan int, 1),
	}
	go fs.serve()

	// Cleanups run LIFO: register wg.Wait first so ln.Close (registered after)
	// runs before it. A hung Dial would otherwise block wg.Wait forever. Closing
	// the listener alone does not unblock it, because the connection the server
	// accepted stays open; ln.Close closes that connection too, so the blocked
	// read in Dial ends and a regression fails at the guard below.
	var wg sync.WaitGroup
	t.Cleanup(func() { wg.Wait() })
	t.Cleanup(func() { _ = ln.Close() })

	done := make(chan error, 1)
	wg.Add(1)
	go func() {
		defer wg.Done()
		_, err := Dial(context.Background(), fs.addr(), "secret")
		done <- err
	}()

	select {
	case err := <-done:
		if err == nil {
			t.Fatal("Dial returned nil against a silent-auth server, want timeout error")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Dial hung past the default deadline against a silent-auth server")
	}
}

// closingListener is a net.Listener whose Close also closes every connection it
// accepted. Closing a plain listener leaves its accepted connections open.
type closingListener struct {
	net.Listener
	mu       sync.Mutex
	accepted []net.Conn
}

func (l *closingListener) Accept() (net.Conn, error) {
	conn, err := l.Listener.Accept()
	if err == nil {
		l.mu.Lock()
		l.accepted = append(l.accepted, conn)
		l.mu.Unlock()
	}
	return conn, err
}

func (l *closingListener) Close() error {
	l.mu.Lock()
	defer l.mu.Unlock()
	for _, conn := range l.accepted {
		_ = conn.Close()
	}
	return l.Listener.Close()
}

// After a round trip fails mid-stream, the connection is poisoned: a subsequent
// Execute on the same Client fails fast with execution.ErrConnBroken instead of
// reading a stale, mis-framed response. This forces the only reuser (instancemanager's
// quiesce save-on, on the next snapshot) to redial rather than act on garbage.
func TestExecutePoisonsConnAfterIOError(t *testing.T) {
	prev := defaultExecuteTimeout
	defaultExecuteTimeout = 100 * time.Millisecond
	t.Cleanup(func() { defaultExecuteTimeout = prev })

	// Cleanups run LIFO, as in TestExecuteTimeoutIsNotADroppedCommand: a hung
	// Execute ends before wg.Wait, and a regression fails at the guard below.
	var wg sync.WaitGroup
	t.Cleanup(func() { wg.Wait() })
	fs := newSilentFakeServer(t, "secret")
	c, err := Dial(context.Background(), fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	t.Cleanup(func() { _ = c.Close() })

	done := make(chan error, 1)
	wg.Add(1)
	go func() {
		defer wg.Done()
		_, err := c.Execute(context.Background(), "save-off")
		done <- err
	}()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("first Execute returned nil against a silent server, want timeout error")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("first Execute hung past the default deadline against a silent server")
	}

	// The connection is now poisoned; the next Execute must fail fast without
	// touching the wire.
	_, err = c.Execute(context.Background(), "save-on")
	if !errors.Is(err, execution.ErrConnBroken) {
		t.Fatalf("second Execute error = %v, want execution.ErrConnBroken", err)
	}
}

// An oversized frame (length prefix beyond maxBodyLen) is rejected before any
// body allocation, with a clean error and no panic.
func TestReadRejectsOversizedFrame(t *testing.T) {
	srv, cli := net.Pipe()
	c := &Client{conn: cli, nextID: 1}
	t.Cleanup(func() { _ = cli.Close() })

	go func() {
		defer func() { _ = srv.Close() }()
		var length int32 = maxBodyLen + 1
		_ = binary.Write(srv, binary.LittleEndian, length)
	}()

	done := make(chan error, 1)
	go func() { _, _, _, err := c.read(); done <- err }()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("read accepted an oversized frame, want error")
		}
	case <-time.After(time.Second):
		t.Fatal("read hung on an oversized frame")
	}
}

// A truncated frame (length prefix promises more body than is delivered before
// the peer closes) yields a clean read error and no hang.
func TestReadRejectsTruncatedFrame(t *testing.T) {
	srv, cli := net.Pipe()
	c := &Client{conn: cli, nextID: 1}
	t.Cleanup(func() { _ = cli.Close() })

	go func() {
		// Promise a 100-byte body but send only a few bytes, then close.
		_ = binary.Write(srv, binary.LittleEndian, int32(100))
		_, _ = srv.Write([]byte{1, 2, 3})
		_ = srv.Close()
	}()

	done := make(chan error, 1)
	go func() { _, _, _, err := c.read(); done <- err }()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("read accepted a truncated frame, want error")
		}
	case <-time.After(time.Second):
		t.Fatal("read hung on a truncated frame")
	}
}

// A fragmented reply (multiple RESPONSE_VALUE packets with the same id) is
// reassembled into a single string by Execute.
func TestExecuteFragmentedReply(t *testing.T) {
	fs := newFakeServer(t, "secret")
	fs.fragmentReply["help"] = []string{"fragment-1-", "fragment-2-", "fragment-3"}

	ctx := context.Background()
	c, err := Dial(ctx, fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	defer func() { _ = c.Close() }()

	out, err := c.Execute(ctx, "help")
	if err != nil {
		t.Fatalf("Execute: %v", err)
	}
	want := "fragment-1-fragment-2-fragment-3"
	if out != want {
		t.Fatalf("Execute reply = %q, want %q", out, want)
	}
}

// Vanilla splits a reply every 4,096 UTF-16 code units and encodes each piece as
// UTF-8, so one reply packet can carry 4,096 three-byte characters: the largest
// packet it sends (issue #4753).
func TestExecuteReadsAFullPacketOfThreeByteCharacters(t *testing.T) {
	fs := newFakeServer(t, "secret")
	want := strings.Repeat("あ", 4096)
	fs.reply["data get storage probe:ja"] = want

	ctx := context.Background()
	c, err := Dial(ctx, fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	defer func() { _ = c.Close() }()

	out, err := c.Execute(ctx, "data get storage probe:ja")
	if err != nil {
		t.Fatalf("Execute: %v", err)
	}
	if out != want {
		t.Fatalf("Execute reply is %d bytes, want the %d-byte reply intact", len(out), len(want))
	}
}

// After a fragmented reply, the next Execute on the same connection must return
// the correct reply with no desync from leftover fragments.
func TestExecuteFragmentedThenNormal(t *testing.T) {
	fs := newFakeServer(t, "secret")
	fs.fragmentReply["help"] = []string{"frag-a-", "frag-b"}
	fs.reply["list"] = "There are 0 players online"

	ctx := context.Background()
	c, err := Dial(ctx, fs.addr(), "secret")
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	defer func() { _ = c.Close() }()

	out1, err := c.Execute(ctx, "help")
	if err != nil {
		t.Fatalf("Execute(help): %v", err)
	}
	if want := "frag-a-frag-b"; out1 != want {
		t.Fatalf("Execute(help) = %q, want %q", out1, want)
	}

	out2, err := c.Execute(ctx, "list")
	if err != nil {
		t.Fatalf("Execute(list): %v", err)
	}
	if want := "There are 0 players online"; out2 != want {
		t.Fatalf("Execute(list) = %q, want %q", out2, want)
	}
}

// Execute must reject a reassembled response whose total size exceeds
// maxResponseSize, returning ErrResponseTooLarge.
func TestExecuteRejectsOversizedResponse(t *testing.T) {
	srv, cli := net.Pipe()
	t.Cleanup(func() { _ = cli.Close() })

	go func() {
		defer func() { _ = srv.Close() }()
		cmdID, _, _, err := readPacket(srv)
		if err != nil {
			return
		}
		// Execute writes the marker only after the command's first reply packet
		// arrives (#2618), so send one fragment, drain the marker, then send the
		// rest — fragments totalling > maxResponseSize.
		frag := strings.Repeat("X", 4096)
		if err := writePacket(srv, cmdID, typeResponseValue, frag); err != nil {
			return
		}
		if _, _, _, err := readPacket(srv); err != nil { // marker
			return
		}
		for i := 0; i < 299; i++ {
			if err := writePacket(srv, cmdID, typeResponseValue, frag); err != nil {
				return
			}
		}
	}()

	c := &Client{conn: cli, nextID: 1}
	_, err := c.Execute(context.Background(), "list")
	if !errors.Is(err, ErrResponseTooLarge) {
		t.Fatalf("Execute error = %v, want ErrResponseTooLarge", err)
	}
}

// id() must stay positive and never return -1 (the auth-failure sentinel),
// even after int32 overflow.
func TestIDWrapsPositiveAndSkipsNegativeOne(t *testing.T) {
	c := &Client{nextID: math.MaxInt32 - 1}

	ids := make([]int32, 5)
	for i := range ids {
		ids[i] = c.id()
	}
	for i, id := range ids {
		if id < 0 {
			t.Fatalf("id() call %d returned negative id %d", i, id)
		}
		if id == -1 {
			t.Fatalf("id() call %d returned -1 (auth-failure sentinel)", i)
		}
	}
}

// The reassembly loop must reject a fragment whose packet type is not
// typeResponseValue, surfacing a protocol desync error.
func TestExecuteRejectsWrongPacketType(t *testing.T) {
	srv, cli := net.Pipe()
	t.Cleanup(func() { _ = cli.Close() })

	go func() {
		defer func() { _ = srv.Close() }()
		cmdID, _, _, err := readPacket(srv)
		if err != nil {
			return
		}
		// Execute writes the marker only after the command's first reply packet
		// arrives (#2618), so send one valid fragment, drain the marker, then send
		// a fragment with the wrong packet type.
		_ = writePacket(srv, cmdID, typeResponseValue, "good")
		if _, _, _, err := readPacket(srv); err != nil { // marker
			return
		}
		_ = writePacket(srv, cmdID, typeAuth, "bad-type")
	}()

	c := &Client{conn: cli, nextID: 1}
	_, err := c.Execute(context.Background(), "list")
	if err == nil {
		t.Fatal("Execute accepted a fragment with wrong packet type, want error")
	}
	if !strings.Contains(err.Error(), "unexpected packet type") {
		t.Fatalf("Execute error = %v, want error mentioning unexpected packet type", err)
	}
}

// readPacketMC reads one request packet the way vanilla Minecraft's RCON server
// does. Measured against a real 1.21.1 server for issue #2618: it performs ONE
// read() per loop iteration into a fixed 1460-byte buffer and requires the
// length prefix to equal the bytes that read returned, minus the 4 prefix bytes.
// Anything else — including two well-formed packets that happened to arrive in
// the same read — is a malformed packet, and the server closes the connection
// without executing either.
//
// So a client must never keep two request packets in flight: writing a command
// and its end-of-response marker back-to-back puts both in one read and kills
// the connection. A stream-oriented reader (readPacket below) reassembles that
// traffic happily and hides the defect, which is why the fake models the real
// framing instead.
//
// n is the byte count the read returned, reported so a framing violation can be
// described rather than surfacing as a bare EOF on the client.
//
// settle gates the pre-read settle window (mcReadSettle): the caller passes true
// for command reads, where a client can keep two request packets in flight, and
// false for the single-packet auth read, which has nothing to settle for.
func readPacketMC(conn net.Conn, settle bool) (id, typ int32, body string, n int, err error) {
	// Let the wire settle first, so a client that put two packets on it is seen
	// to have done so rather than racing the read.
	if settle {
		time.Sleep(mcReadSettle)
	}

	buf := make([]byte, 1460) // vanilla's RconClient buffer size
	n, err = conn.Read(buf)
	if err != nil {
		return 0, 0, "", n, err
	}
	if n < 10 {
		return 0, 0, "", n, errMCFraming
	}
	if length := int32(binary.LittleEndian.Uint32(buf[0:4])); length != int32(n-4) {
		return 0, 0, "", n, errMCFraming
	}
	id = int32(binary.LittleEndian.Uint32(buf[4:8]))
	typ = int32(binary.LittleEndian.Uint32(buf[8:12]))
	body = string(buf[12 : n-2]) // strip the two trailing NULs
	return id, typ, body, n, nil
}

// readPacket reads one RCON packet from the test server side.
func readPacket(r io.Reader) (id, typ int32, body string, err error) {
	var length int32
	if err = binary.Read(r, binary.LittleEndian, &length); err != nil {
		return 0, 0, "", err
	}
	buf := make([]byte, length)
	if _, err = io.ReadFull(r, buf); err != nil {
		return 0, 0, "", err
	}
	id = int32(binary.LittleEndian.Uint32(buf[0:4]))
	typ = int32(binary.LittleEndian.Uint32(buf[4:8]))
	// body is buf[8:] minus the two trailing NUL bytes.
	body = string(buf[8 : len(buf)-2])
	return id, typ, body, nil
}

// writePacket writes one RCON packet from the test server side.
func writePacket(w io.Writer, id, typ int32, body string) error {
	payload := make([]byte, 8+len(body)+2)
	binary.LittleEndian.PutUint32(payload[0:4], uint32(id))
	binary.LittleEndian.PutUint32(payload[4:8], uint32(typ))
	copy(payload[8:], body)
	out := make([]byte, 4+len(payload))
	binary.LittleEndian.PutUint32(out[0:4], uint32(len(payload)))
	copy(out[4:], payload)
	_, err := w.Write(out)
	return err
}
