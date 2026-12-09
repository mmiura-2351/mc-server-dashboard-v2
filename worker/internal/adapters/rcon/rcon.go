// Package rcon implements the execution.ServerControl Port over the Source RCON
// protocol: forwarding console commands (FR-SRV-5) and issuing save-all / stop
// on the graceful-stop path (ARCHITECTURE.md Section 5.2).
//
// The protocol is hand-rolled rather than pulled in as a dependency: it is a
// trivial length-prefixed little-endian packet format (a few dozen lines), so a
// third-party module would add a supply-chain surface and a 7-day-cooldown gate
// for no real saving (docs/dev/DEPENDENCIES.md). The wire format is the
// documented Source RCON protocol.
package rcon

import (
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"strings"
	"syscall"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// Packet types from the Source RCON protocol.
const (
	typeResponseValue int32 = 0
	typeExecCommand   int32 = 2
	typeAuthResponse  int32 = 2
	typeAuth          int32 = 3
)

// maxBodyLen bounds a packet's length field so a misbehaving or hostile peer
// cannot exhaust memory. It is the largest packet vanilla sends: it splits a
// reply every 4,096 UTF-16 code units, not bytes, and encodes each piece as
// UTF-8, which takes at most 3 bytes per code unit (a surrogate pair is 4 bytes
// for 2 units). The 10 bytes are the id, the type and the two NUL terminators
// (issue #4753).
const maxBodyLen = 4096*3 + 10

// ErrAuthFailed is returned when the RCON password is rejected (auth response
// id = -1).
var ErrAuthFailed = errors.New("rcon: authentication failed")

// defaultExecuteTimeout is the per-leg ceiling: the TCP connect, the AUTH
// handshake and each Execute round trip are each bounded by it, or by the time
// the caller's ctx has left when that is shorter, whatever deadline ctx carries
// (issue #4031). The server sends a command's reply once the command has
// finished on its server thread, not once the disk writes it started are done:
// a plain save-all queues its region writes and answers before they land, which
// is why the quiesce and the stop flush wait for the save to settle afterwards.
// A reply is therefore normally sub-second, and one that takes longer than 30s
// means the server thread is stalled, not that the disk is slow. The ceiling
// makes such a server, or one that accepts the TCP connect but never replies,
// fail one leg within 30s rather than wedge the call — and thus the lane or a
// global concurrency slot — for the whole of a long context, or forever on one
// with no deadline. A var (not a const) so tests can shrink it.
var defaultExecuteTimeout = 30 * time.Second

// maxResponseSize bounds the total reassembled response body. A misbehaving
// server streaming fragments for the full deadline cannot grow memory past this.
const maxResponseSize = 1 << 20 // 1 MiB

// ErrResponseTooLarge is returned when the reassembled response exceeds
// maxResponseSize.
var ErrResponseTooLarge = errors.New("rcon: response too large")

// Client is a single authenticated RCON connection. It is not safe for
// concurrent use. Commands to one server over different connections are kept
// one at a time by the server's gate (Gates), which only a client opened
// through Gates has.
type Client struct {
	conn   net.Conn
	nextID int32
	broken bool
	// received counts the bytes read off conn, so Execute can tell a close
	// before any response byte (a dropped command) from a reply cut short.
	received int
	// addr and password are what the client was dialed with, kept for Redial.
	addr     string
	password string
	// gate is the server's slot from Gates, held while a command is in flight.
	// Nil means the commands are not gated.
	gate chan struct{}
}

// Dial opens an RCON connection to addr and authenticates with password. It
// returns ErrAuthFailed on a rejected password. The TCP connect and the
// handshake are each bounded by defaultExecuteTimeout, or by ctx's deadline when
// that comes sooner: a peer that never completes the SYN handshake (firewalled or
// gone) cannot ride the OS's ~2-minute SYN timeout, and one that accepts the
// connect but never sends an AUTH_RESPONSE cannot hold the read past the ceiling.
// It returns ctx.Err() when ctx cancellation caused the failure.
func Dial(ctx context.Context, addr, password string) (*Client, error) {
	// DialContext ends the connect at ctx's deadline or at Timeout, whichever comes
	// first, so the connect cannot hang on the OS SYN timeout.
	d := net.Dialer{Timeout: defaultExecuteTimeout}
	conn, err := d.DialContext(ctx, "tcp", addr)
	if err != nil {
		return nil, fmt.Errorf("rcon: dial %s: %w", addr, err)
	}
	return NewClient(ctx, conn, addr, password)
}

// NewClient authenticates with password over conn, an open connection to addr,
// and returns the Client that owns conn; Redial dials addr again. The handshake
// is bounded as Dial's is. It closes conn when the handshake fails.
func NewClient(ctx context.Context, conn net.Conn, addr, password string) (*Client, error) {
	c := &Client{conn: conn, nextID: 1, addr: addr, password: password}
	if err := c.withDeadline(ctx, func() error { return c.authenticate(password) }); err != nil {
		_ = conn.Close()
		return nil, err
	}
	return c, nil
}

// Redial opens a fresh connection with the address and password c was dialed
// with. A caller that must reconnect when the working set's storage may be stuck
// uses it instead of reading server.properties again (issue #3511). The fresh
// connection shares c's gate.
func (c *Client) Redial(ctx context.Context) (execution.ServerControl, error) {
	fresh, err := Dial(ctx, c.addr, c.password)
	if err != nil {
		return nil, err
	}
	fresh.gate = c.gate
	return fresh, nil
}

// Execute sends one command line and returns the server's reply body. Vanilla
// Minecraft's RCON server fragments replies longer than 4096 UTF-16 code units
// into multiple RESPONSE_VALUE packets with the same request id, with no end
// marker. Execute sends a second marker command (empty body) with its own id
// after the real command: the arrival of the marker's reply deterministically
// signals that all fragments for the real command have been received.
//
// The marker goes on the wire only once the command's first reply packet has
// been read, and never back-to-back with the command itself (issue #2618).
// Vanilla reads one packet per read() and drops the connection when the length
// prefix does not match the byte count that read returned, so two request
// packets landing in the same read are one malformed packet to it: it closes
// the connection without running either command. Waiting for a reply byte
// proves the server has consumed the command and is back at its next read, so
// the marker can only ever arrive alone.
//
// A gated client first waits for its server's gate (Gates) and holds it until
// the marker's reply is in, so no other connection's command runs in between
// (issue #4257). Only ctx bounds the wait: a wait that ends with ctx returns
// ctx.Err() having written nothing, so the connection stays usable.
//
// The round trip is bounded by defaultExecuteTimeout, or by ctx's deadline when
// that comes sooner, so a server that accepts the connection but never replies
// fails the call within the ceiling. It returns
// ctx.Err() when ctx cancellation caused the failure, execution.ErrConnBroken
// when the connection was poisoned by a prior failed round trip, and
// execution.ErrCommandDropped when the server closed the connection before
// sending any response byte.
func (c *Client) Execute(ctx context.Context, line string) (string, error) {
	if c.broken {
		return "", execution.ErrConnBroken
	}
	if c.gate != nil {
		select {
		case c.gate <- struct{}{}:
		case <-ctx.Done():
			return "", ctx.Err()
		}
		defer func() { <-c.gate }()
	}
	var body string
	err := c.withDeadline(ctx, func() error {
		cmdID := c.id()
		markerID := c.id()
		if err := c.write(cmdID, typeExecCommand, line); err != nil {
			return err
		}
		written := c.received
		var buf strings.Builder
		markerSent := false
		for {
			respID, typ, b, err := c.read()
			if err != nil {
				// Dropped only if not one response byte arrived: once any has, the
				// server was answering and may have run the command.
				if c.received == written && isConnClosed(err) {
					return fmt.Errorf("%w: %w", execution.ErrCommandDropped, err)
				}
				return err
			}
			if !markerSent {
				// The first reply byte proves the server has consumed the command
				// packet, so the marker cannot share a read with it.
				if err := c.write(markerID, typeExecCommand, ""); err != nil {
					return err
				}
				markerSent = true
			}
			if respID == markerID {
				break
			}
			if respID != cmdID {
				return fmt.Errorf("rcon: response id %d did not match request id %d or marker id %d", respID, cmdID, markerID)
			}
			if typ != typeResponseValue {
				return fmt.Errorf("rcon: unexpected packet type %d in response stream", typ)
			}
			buf.WriteString(b)
			if buf.Len() > maxResponseSize {
				return ErrResponseTooLarge
			}
		}
		body = buf.String()
		return nil
	})
	if err != nil {
		// A timeout or cancel can leave the stream mid-frame; poison the
		// connection so the next reuse fails fast and redials rather than reading
		// a stale response off a mis-framed stream.
		c.broken = true
		_ = c.conn.Close()
		return "", err
	}
	return body, nil
}

// isConnClosed reports whether a read failed because the peer closed the
// connection: EOF when it had read everything sent, a reset when bytes it never
// read were still queued.
func isConnClosed(err error) bool {
	return errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) || errors.Is(err, syscall.ECONNRESET)
}

// withDeadline runs fn, one leg, while a deadline is set on the connection:
// defaultExecuteTimeout from now, or ctx's deadline when that comes sooner (issue
// #4031), so a hung read fails within the ceiling whatever deadline ctx carries.
// A watcher goroutine honours ctx cancellation: on ctx.Done() it sets
// an immediate connection deadline, the standard net.Conn idiom for unblocking
// an in-flight read from another goroutine. The watcher is closed and waited for
// before returning so it never touches the connection after fn returns. When ctx
// cancellation caused fn to fail, it returns ctx.Err() in place of the opaque
// i/o timeout.
func (c *Client) withDeadline(ctx context.Context, fn func() error) error {
	deadline := time.Now().Add(defaultExecuteTimeout)
	if d, ok := ctx.Deadline(); ok && d.Before(deadline) {
		deadline = d
	}
	_ = c.conn.SetDeadline(deadline)
	defer func() { _ = c.conn.SetDeadline(time.Time{}) }()

	watcherDone := make(chan struct{})
	stop := make(chan struct{})
	go func() {
		defer close(watcherDone)
		select {
		case <-ctx.Done():
			_ = c.conn.SetDeadline(time.Now())
		case <-stop:
		}
	}()
	defer func() {
		close(stop)
		<-watcherDone
	}()

	if err := fn(); err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return err
	}
	return nil
}

// Close releases the connection.
func (c *Client) Close() error {
	return c.conn.Close()
}

// authenticate runs the AUTH handshake. The server replies with an
// AUTH_RESPONSE whose id is -1 on failure, echoing the request id on success.
func (c *Client) authenticate(password string) error {
	id := c.id()
	if err := c.write(id, typeAuth, password); err != nil {
		return err
	}
	for {
		respID, typ, _, err := c.read()
		if err != nil {
			return err
		}
		// The server may send a RESPONSE_VALUE before the AUTH_RESPONSE; the
		// AUTH_RESPONSE is the packet that carries the verdict.
		if typ != typeAuthResponse {
			continue
		}
		if respID == -1 {
			return ErrAuthFailed
		}
		if respID != id {
			return fmt.Errorf("rcon: auth response id %d did not match request id %d", respID, id)
		}
		return nil
	}
}

// id allocates the next request id, keeping it positive and avoiding -1 (the
// auth-failure sentinel) across int32 wraparound.
func (c *Client) id() int32 {
	id := c.nextID
	c.nextID = (c.nextID + 1) & 0x7FFFFFFF
	return id
}

// write encodes and sends one packet.
func (c *Client) write(id, typ int32, body string) error {
	payload := make([]byte, 8+len(body)+2)
	binary.LittleEndian.PutUint32(payload[0:4], uint32(id))
	binary.LittleEndian.PutUint32(payload[4:8], uint32(typ))
	copy(payload[8:], body)
	// Two trailing NUL bytes terminate the body and the packet.

	frame := make([]byte, 4+len(payload))
	binary.LittleEndian.PutUint32(frame[0:4], uint32(len(payload)))
	copy(frame[4:], payload)

	if _, err := c.conn.Write(frame); err != nil {
		return fmt.Errorf("rcon: write: %w", err)
	}
	return nil
}

// read decodes one packet.
// It counts every byte it receives in c.received, whole packet or not.
func (c *Client) read() (id, typ int32, body string, err error) {
	var prefix [4]byte
	n, err := io.ReadFull(c.conn, prefix[:])
	c.received += n
	if err != nil {
		return 0, 0, "", fmt.Errorf("rcon: read length: %w", err)
	}
	length := int32(binary.LittleEndian.Uint32(prefix[:]))
	if length < 10 || length > maxBodyLen {
		return 0, 0, "", fmt.Errorf("rcon: invalid packet length %d", length)
	}
	buf := make([]byte, length)
	n, err = io.ReadFull(c.conn, buf)
	c.received += n
	if err != nil {
		return 0, 0, "", fmt.Errorf("rcon: read body: %w", err)
	}
	id = int32(binary.LittleEndian.Uint32(buf[0:4]))
	typ = int32(binary.LittleEndian.Uint32(buf[4:8]))
	body = string(buf[8 : len(buf)-2]) // strip the two trailing NULs
	return id, typ, body, nil
}
