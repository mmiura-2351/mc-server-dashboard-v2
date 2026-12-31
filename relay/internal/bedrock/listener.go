// Package bedrock implements the relay's Bedrock tunnel: a QUIC listener that
// authenticates a Worker's outbound dial-out (the Bedrock analogue of the Java
// tunnel listener in relay/internal/tunnel), binds a per-server public port on
// UDP and TCP on acceptance, pumps client datagrams both directions over QUIC
// DATAGRAM frames (RFC 9221), and carries NetherNet's HTTP signaling over QUIC
// streams. The datagrams are forwarded without being parsed. Of the signaling
// the relay reads only the two join requests, and it writes its public
// address into each join answer. It holds no state beyond a live tunnel's
// flow table and a short-lived cache of its public address; the authenticated
// dial-out IS the registration, so there is no separate server table. See
// docs/app/BEDROCK_TUNNEL.md.
package bedrock

import (
	"context"
	"crypto/tls"
	"log/slog"
	"net"
	"sync"
	"time"

	"github.com/quic-go/quic-go"

	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/domain/ingress"
	bedrocktunnelv1 "github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/genproto/mcsd/bedrocktunnel/v1"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/ipcaps"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/metrics"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/netutil"
)

// ALPN is the QUIC application-layer protocol the Bedrock tunnel listener
// negotiates, distinguishing it on the wire from any other QUIC service that
// might share the relay's tunnel certificate (docs/app/BEDROCK_TUNNEL.md).
// Version 2 adds the signaling streams: a peer that offers another version
// fails at the dial.
const ALPN = "mcsd-bedrock/2"

// maxDatagramPayload is the largest client datagram the relay forwards in one
// QUIC DATAGRAM: 1280, the IPv6 minimum MTU, less the IPv6 and UDP headers.
// With the 4-byte flow id the frame is 1236 bytes, under the 1243 that
// quic-go accepts on a fresh connection over a path of at least 1340 bytes.
// See docs/app/BEDROCK_TUNNEL.md "Datagram MTU"; do not change without
// updating that doc.
const maxDatagramPayload = 1232

// maxIdleTimeout is the explicit QUIC idle timeout the listener applies to
// every tunnel connection (quic.Config.MaxIdleTimeout; the effective timeout
// is the minimum of both peers' values). Pinning it -- rather than inheriting
// quic-go's default, which can drift across upgrades -- bounds the
// bind-conflict window after an ungraceful Worker disconnect
// (docs/app/BEDROCK_TUNNEL.md Section 3.1) and is the value the Worker's
// mandated keepalive period must stay well under (Section 3).
const maxIdleTimeout = 15 * time.Second

// Validator confirms a Worker's declared Bedrock tunnel credential against the
// API (mcsd.relay.v1.RelayService.ValidateBedrockTunnel) -- the relay has no
// local waiter to match against for this API-initiated tunnel, unlike the
// per-player Java tunnel token (relay/internal/tunnel.TokenTable).
type Validator interface {
	ValidateBedrockTunnel(ctx context.Context, serverID string, bedrockPort uint32, token string) (bool, error)
}

// SessionRecorder records Bedrock flow sessions to the API, mirroring the Java
// game listener's SessionRecorder (relay/internal/game). A flow is reported
// once it crosses flowPromoteThreshold client->worker datagrams; the relay
// cannot see Floodgate identity, so username/uuid are empty and only player_ip
// (the true UDP source) is populated. *session.Reporter satisfies it.
type SessionRecorder interface {
	Start(serverID, slug, playerIP, username, playerUUID string, source ingress.Source) string
	End(id string)
}

// quicAcceptor abstracts the Accept/Close/Addr surface of *quic.Listener so
// tests can inject a fake.
type quicAcceptor interface {
	Accept(ctx context.Context) (*quic.Conn, error)
	Close() error
	Addr() net.Addr
}

// Listener accepts Worker QUIC dial-outs, authenticates each one via the
// TunnelHello/TunnelHelloAck handshake, and on acceptance binds a per-server
// Tunnel (docs/app/BEDROCK_TUNNEL.md).
type Listener struct {
	ln        quicAcceptor
	validator Validator
	caps      *ipcaps.IPCaps
	newIPCaps func() *ipcaps.IPCaps
	public    *PublicAddrs
	// signalingTLS serves each tunnel's signaling over HTTPS as well; nil
	// serves plain HTTP only.
	signalingTLS *tls.Config
	sessions     SessionRecorder
	metrics      *metrics.Metrics
	logger       *slog.Logger

	// handshakeDeadline bounds each phase of a dial-out's pre-auth window
	// (accept the handshake stream, validate, await the peer's stream close).
	// NewListener defaults it to the handshakeDeadline const; it is a field so
	// tests can inject a short value instead of waiting the production 5 s.
	handshakeDeadline time.Duration

	// mu guards tunnels, the live port->Tunnel index used for takeover. This is
	// NOT a server table: it holds only ports with a currently bound Tunnel --
	// populated by bindOrTakeover on a successful bind and cleared by unregister
	// once that Tunnel's run() returns -- so a Worker that never dials leaves no
	// trace, matching the invariant that the authenticated dial-out IS the
	// registration.
	mu      sync.Mutex
	tunnels map[uint32]*Tunnel

	// inflight tracks handle goroutines so Drain can wait for them on shutdown,
	// mirroring the Java game.Listener.
	inflight sync.WaitGroup
}

// NewListener binds the Bedrock tunnel QUIC listener on addr. tlsConf should
// reuse the relay's existing tunnel certificate with ALPN overridden to
// bedrock.ALPN (docs/app/BEDROCK_TUNNEL.md); RFC 9221 datagram support is
// enabled unconditionally here via quic.Config (a TLS-level setting would not
// apply). caps bounds concurrent unauthenticated handshake windows per source
// IP, as on the TCP tunnel listener; only its connection cap is used. newIPCaps
// builds the per-server IPCaps of each accepted Tunnel, one for its UDP flows
// and one for its signaling connections (the public ingress hygiene caps);
// their lifetime matches the Tunnel's. public names the relay's public address
// in each join answer. signalingTLS, the relay's optional signaling
// certificate (SignalingCert.TLSConfig), serves signaling over HTTPS too; nil
// leaves it plain HTTP. sessions records promoted Bedrock flows as game_session
// rows; it is the same reporter the Java game listener uses. m is the shared
// relay metrics handle; a nil handle is a safe no-op.
func NewListener(addr string, tlsConf *tls.Config, validator Validator, caps *ipcaps.IPCaps, newIPCaps func() *ipcaps.IPCaps, public *PublicAddrs, signalingTLS *tls.Config, sessions SessionRecorder, m *metrics.Metrics, logger *slog.Logger) (*Listener, error) {
	quicConf := &quic.Config{EnableDatagrams: true, MaxIdleTimeout: maxIdleTimeout}
	ln, err := quic.ListenAddr(addr, tlsConf, quicConf)
	if err != nil {
		return nil, err
	}
	return &Listener{ln: ln, validator: validator, caps: caps, newIPCaps: newIPCaps, public: public, signalingTLS: signalingTLS, sessions: sessions, metrics: m, logger: logger, handshakeDeadline: handshakeDeadline, tunnels: make(map[uint32]*Tunnel)}, nil
}

// Addr returns the listener's bound address.
func (l *Listener) Addr() net.Addr { return l.ln.Addr() }

// Drain blocks until all in-flight tunnel handlers finish or the timeout
// elapses. Call after Serve returns to let each accepted tunnel tear down its
// flows and flush its promoted sessions' End events before shutting down
// downstream services (e.g. the session reporter), mirroring
// game.Listener.Drain. It returns true if all handlers drained within the
// deadline, false on timeout.
func (l *Listener) Drain(timeout time.Duration) bool {
	done := make(chan struct{})
	go func() {
		l.inflight.Wait()
		close(done)
	}()
	select {
	case <-done:
		return true
	case <-time.After(timeout):
		return false
	}
}

// Serve accepts Worker QUIC connections until ctx is cancelled or the
// listener closes.
func (l *Listener) Serve(ctx context.Context) error {
	go func() {
		<-ctx.Done()
		_ = l.ln.Close()
	}()
	var backoff netutil.AcceptBackoff
	for {
		conn, err := l.ln.Accept(ctx)
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			if netutil.IsTransientAcceptError(err) {
				l.logger.Warn("accept failed; retrying", "error", err)
				if !backoff.Sleep(ctx) {
					return nil
				}
				continue
			}
			return err
		}
		backoff.Reset()
		l.inflight.Add(1)
		go func() {
			defer l.inflight.Done()
			l.handle(ctx, conn)
		}()
	}
}

// handle authenticates one Worker dial-out on the first bidirectional stream
// and, on acceptance, runs its Tunnel until the QUIC connection closes
// (docs/app/BEDROCK_TUNNEL.md). Any rejection closes the QUIC connection.
func (l *Listener) handle(ctx context.Context, conn *quic.Conn) {
	ip := netutil.HostOf(conn.RemoteAddr())

	// Per-IP concurrent cap on unauthenticated handshake windows, as on the TCP
	// tunnel listener: each pre-auth connection holds relay resources through
	// several handshakeDeadline-bounded phases, and a parseable TunnelHello drives
	// a ValidateBedrockTunnel RPC to the API, so bound how many windows one source
	// IP can hold. Over the cap is a silent close. The slot covers only the
	// pre-auth window -- released once the handshake resolves either way; an
	// accepted tunnel's lifetime is governed by its authenticated QUIC connection,
	// not this cap. Over-cap rejections share the {listener="bedrock",kind="conn"}
	// ip-cap series with the per-flow concurrent cap (tunnel.go).
	if !l.caps.Acquire(ip) {
		l.metrics.IPCapsReject(metrics.ListenerBedrock, metrics.CapKindConn)
		_ = conn.CloseWithError(0, "")
		return
	}
	tun, hello := l.handshake(ctx, conn)
	l.caps.Release(ip)
	if tun == nil {
		return
	}

	l.logger.Info("bedrock tunnel bound", "server_id", hello.GetServerId(), "bedrock_port", hello.GetBedrockPort())
	// Resolve the public address now, not at the first join, so the relay
	// logs it as soon as a tunnel binds.
	go l.public.Get()
	tun.run(ctx) // blocks until the connection closes or ctx is cancelled; unbinds on return
	l.unregister(hello.GetBedrockPort(), tun)
}

// handshake runs the pre-auth phase of one dial-out: accept the first
// bidirectional stream, read the TunnelHello, validate it against the API,
// bind the declared UDP port, and ack. On any failure it closes the QUIC
// connection and returns a nil Tunnel; on success the tunnel is bound, the
// accepting ack is sent, and the handshake stream is closed.
func (l *Listener) handshake(ctx context.Context, conn *quic.Conn) (*Tunnel, *bedrocktunnelv1.TunnelHello) {
	// Bound how long a connection can hold resources before opening the
	// handshake stream -- otherwise a peer that completes the QUIC/TLS
	// handshake and then never opens a stream is reclaimed only by the (much
	// longer) idle timeout.
	acceptCtx, acceptCancel := context.WithTimeout(ctx, l.handshakeDeadline)
	stream, err := conn.AcceptStream(acceptCtx)
	acceptCancel()
	if err != nil {
		l.logger.Debug("bedrock: no handshake stream", "remote", conn.RemoteAddr(), "error", err)
		l.metrics.BedrockTunnelRejected(metrics.BedrockRejectNoStream)
		_ = conn.CloseWithError(0, "handshake failed")
		return nil, nil
	}

	hello, err := readHello(stream)
	if err != nil {
		l.logger.Debug("bedrock: handshake read failed", "remote", conn.RemoteAddr(), "error", err)
		l.metrics.BedrockTunnelRejected(metrics.BedrockRejectHandshakeRead)
		_ = conn.CloseWithError(0, "handshake failed")
		return nil, nil
	}

	validateCtx, validateCancel := context.WithTimeout(ctx, l.handshakeDeadline)
	valid, err := l.validator.ValidateBedrockTunnel(validateCtx, hello.GetServerId(), hello.GetBedrockPort(), hello.GetToken())
	validateCancel()
	if err != nil {
		l.logger.Warn("bedrock: ValidateBedrockTunnel RPC failed", "server_id", hello.GetServerId(), "error", err)
		l.metrics.BedrockTunnelRejected(metrics.BedrockRejectValidateError)
		l.reject(conn, stream, "validation unavailable")
		return nil, nil
	}
	if !valid {
		l.logger.Debug("bedrock: rejected", "server_id", hello.GetServerId(), "bedrock_port", hello.GetBedrockPort())
		l.metrics.BedrockTunnelRejected(metrics.BedrockRejectInvalidCredential)
		l.reject(conn, stream, "invalid credential")
		return nil, nil
	}

	tun, err := l.bindOrTakeover(hello.GetBedrockPort(), hello.GetServerId(), conn, l.newIPCaps(), l.newIPCaps())
	if err != nil {
		l.logger.Warn("bedrock: bind failed", "bedrock_port", hello.GetBedrockPort(), "error", err)
		l.metrics.BedrockTunnelRejected(metrics.BedrockRejectBindFailed)
		l.reject(conn, stream, "bind failed")
		return nil, nil
	}

	if err := writeAck(stream, true, ""); err != nil {
		l.logger.Debug("bedrock: ack write failed", "error", err)
		l.metrics.BedrockTunnelRejected(metrics.BedrockRejectAckFailed)
		_ = stream.Close()
		tun.close("ack failed")
		l.unregister(hello.GetBedrockPort(), tun)
		return nil, nil
	}
	_ = stream.Close()
	l.metrics.BedrockTunnelOpened()
	return tun, hello
}

// bindOrTakeover binds bedrockPort to conn, displacing any tunnel already bound
// to that port instead of rejecting the dial (takeover semantics): a hello
// reaches here only after passing ValidateBedrockTunnel, so displacing a stale
// connection is not a new auth surface, and only the live tunnels index is
// consulted -- no server table. The whole displace-then-bind-then-register
// sequence (including bind's OS-level binds) runs under l.mu, so l.mu
// serializes any two concurrent hellos for the same port: they never reach the
// OS-level bind at once. The second blocks on l.mu, then when it proceeds it
// sees the first's tunnel as the current occupant and displaces it in turn --
// one takeover after another, never both binding the port simultaneously.
func (l *Listener) bindOrTakeover(bedrockPort uint32, serverID string, conn *quic.Conn, caps, signalingCaps *ipcaps.IPCaps) (*Tunnel, error) {
	l.mu.Lock()
	defer l.mu.Unlock()

	displaced := false
	if old, ok := l.tunnels[bedrockPort]; ok {
		// close is idempotent (sync.Once), so this races harmlessly with old's own
		// natural teardown. It also unblocks old's pumps (closed UDP socket, closed
		// QUIC connection), so its run() returns. It must run before bind below so
		// the port is free to rebind on UDP and TCP.
		old.close("displaced by new connection")
		displaced = true
	}

	tun, err := bind(bedrockPort, serverID, conn, caps, signalingCaps, l.public, l.signalingTLS, l.sessions, l.metrics, l.logger)
	if err != nil {
		delete(l.tunnels, bedrockPort)
		return nil, err
	}
	if displaced {
		// Log only after bind succeeds: on the error path above the caller
		// logs "bind failed", so claiming a successful takeover here would be
		// misleading (and doubly logged).
		l.logger.Info("bedrock: tunnel displaced by redial", "bedrock_port", bedrockPort)
	}
	l.tunnels[bedrockPort] = tun
	return tun, nil
}

// unregister removes tun from the port index if it is still the current
// occupant of bedrockPort -- a no-op if a later takeover has already
// replaced it. This compare-and-delete, combined with bindOrTakeover holding
// l.mu across its whole displace-then-bind-then-register sequence, guards
// the race between a tunnel's own natural teardown (calling this after
// run() returns) and a concurrent takeover of the same port: whichever of
// the two reaches l.mu second either finds its own entry already displaced
// (no-op here) or displaces the other first (old.close() above).
func (l *Listener) unregister(bedrockPort uint32, tun *Tunnel) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.tunnels[bedrockPort] == tun {
		delete(l.tunnels, bedrockPort)
	}
}

// reject answers the handshake stream with a rejecting ack (best-effort),
// waits for the Worker to finish reading it, and then closes the QUIC
// connection, per docs/app/BEDROCK_TUNNEL.md: "connection closed on
// rejection". The wait matters: closing the connection immediately after
// writing races the ack's delivery (a connection close can outrun buffered
// stream data that has not been acknowledged yet), so this blocks until the
// peer closes its side of the stream (the wire contract has the Worker close
// immediately after reading, proto/mcsd/bedrocktunnel/v1) or
// handshakeDeadline elapses, whichever comes first -- bounding how long a
// misbehaving or absent peer can delay the close.
func (l *Listener) reject(conn *quic.Conn, stream *quic.Stream, reason string) {
	_ = writeAck(stream, false, reason)
	_ = stream.Close()
	awaitStreamPeerClose(stream, l.handshakeDeadline)
	_ = conn.CloseWithError(0, reason)
}

// awaitStreamPeerClose blocks until the peer closes its side of stream or
// deadline elapses.
func awaitStreamPeerClose(stream *quic.Stream, deadline time.Duration) {
	_ = stream.SetReadDeadline(time.Now().Add(deadline))
	buf := make([]byte, 1)
	for {
		if _, err := stream.Read(buf); err != nil {
			return
		}
	}
}
