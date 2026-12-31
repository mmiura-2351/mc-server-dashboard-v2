package bedrock

import (
	"bytes"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/quic-go/quic-go"

	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/ipcaps"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/metrics"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/netutil"
)

// NetherNet signaling limits (docs/app/BEDROCK_TUNNEL.md Section 8). The relay
// reads these requests from players before any login, and the answers from a
// server container that runs third-party code.
const (
	// signalingMaxBody is the largest request body the relay passes on: the
	// limit Geyser applies itself.
	signalingMaxBody = 8 << 10
	// signalingMaxHeader caps a request's header block.
	signalingMaxHeader = 8 << 10
	// signalingMaxAnswer caps the join answer the relay reads to rewrite.
	signalingMaxAnswer = 64 << 10
	// signalingTimeout bounds reading a request, the exchange with the
	// server, writing the answer, and an idle connection between requests
	// (Geyser's own idle timeout).
	signalingTimeout = 30 * time.Second
	// signalingMaxInFlight caps the requests one tunnel carries at once,
	// below quic-go's default of 100 incoming streams on the Worker, so
	// opening a stream never waits for the Worker to allow one.
	signalingMaxInFlight = 64
)

// Errors that fail an answer from the server, which the player then gets as
// a 502. A cut answer, one the relay cannot rewrite, and a protocol switch are
// never passed on.
var (
	errAnswerTooLarge = errors.New("join answer over the size limit")
	errAnswerEncoded  = errors.New("join answer has a content encoding")
	errAnswerEmpty    = errors.New("join answer is empty")
	errProtocolSwitch = errors.New("server switched protocols")
)

// signaling serves NetherNet's HTTP signaling on a tunnel's bedrock_port/tcp,
// over TLS too when the relay has a certificate for it. It passes only the two
// join requests on to the server, one QUIC stream per request, and writes the
// relay's public address into each join answer.
type signaling struct {
	srv       *http.Server
	ln        *sniffListener
	transport *http.Transport
	port      int
	public    *PublicAddrs
	inflight  chan struct{}
	logger    *slog.Logger
}

// newSignaling builds the signaling server for one bound tunnel. caps bounds
// the connections and the connection rate of each source address; port is
// the public port the answer's candidates name. tlsConf serves a connection
// that starts a TLS handshake; nil closes such a connection.
func newSignaling(tcpLn net.Listener, quicConn *quic.Conn, port int, caps *ipcaps.IPCaps, public *PublicAddrs, tlsConf *tls.Config, m *metrics.Metrics, logger *slog.Logger) *signaling {
	s := &signaling{
		ln:       newSniffListener(&capListener{Listener: tcpLn, caps: caps, metrics: m}, tlsConf),
		port:     port,
		public:   public,
		inflight: make(chan struct{}, signalingMaxInFlight),
		logger:   logger,
	}
	s.transport = &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			st, err := quicConn.OpenStreamSync(ctx)
			if err != nil {
				return nil, err
			}
			return &streamConn{Stream: st, local: quicConn.LocalAddr(), remote: quicConn.RemoteAddr()}, nil
		},
		DisableKeepAlives:      true,
		DisableCompression:     true,
		MaxResponseHeaderBytes: signalingMaxHeader,
	}
	s.srv = &http.Server{
		Handler:        s,
		ReadTimeout:    signalingTimeout,
		WriteTimeout:   signalingTimeout,
		IdleTimeout:    signalingTimeout,
		MaxHeaderBytes: signalingMaxHeader,
		ErrorLog:       slog.NewLogLogger(logger.Handler(), slog.LevelDebug),
	}
	return s
}

// serve answers signaling connections until close is called.
func (s *signaling) serve() {
	_ = s.srv.Serve(s.ln)
}

// close frees the TCP port at once, whether or not serve has started, and
// closes every open signaling connection.
func (s *signaling) close() {
	_ = s.ln.Close()
	_ = s.srv.Close()
}

// joinRequest reports whether r is one of the two NetherNet join requests the
// relay passes on, and whether it is the POST whose answer carries the
// candidates. It reads the path as sent, so an escaped form of a route, which
// the server would decode, does not pass.
func joinRequest(r *http.Request) (pass, offer bool) {
	path := r.URL.EscapedPath()
	if r.Method == http.MethodGet && path == "/v1/join" {
		return true, false
	}
	if r.Method == http.MethodPost {
		id, ok := strings.CutPrefix(path, "/v1/join/")
		return ok && networkID(id), true
	}
	return false, false
}

// networkID reports whether id is one path segment of unreserved characters
// (RFC 3986 Section 2.3), and not a dot-segment.
func networkID(id string) bool {
	if id == "" || id == "." || id == ".." {
		return false
	}
	for _, c := range id {
		if !strings.ContainsRune("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~", c) {
			return false
		}
	}
	return true
}

// ServeHTTP answers anything but the two join requests itself, refuses a body
// over signalingMaxBody, and resolves the public address of a join before it
// opens a stream: none of those refusals reaches the server.
func (s *signaling) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	pass, offer := joinRequest(r)
	if !pass {
		http.NotFound(w, r)
		return
	}
	if r.ContentLength > signalingMaxBody {
		http.Error(w, http.StatusText(http.StatusRequestEntityTooLarge), http.StatusRequestEntityTooLarge)
		return
	}
	// A body without a Content-Length is read into a bounded buffer first, so
	// an oversized one is refused here and not by a failed proxy request.
	body, err := io.ReadAll(io.LimitReader(r.Body, signalingMaxBody+1))
	if err != nil {
		http.Error(w, http.StatusText(http.StatusBadRequest), http.StatusBadRequest)
		return
	}
	if len(body) > signalingMaxBody {
		http.Error(w, http.StatusText(http.StatusRequestEntityTooLarge), http.StatusRequestEntityTooLarge)
		return
	}
	r.Body = io.NopCloser(bytes.NewReader(body))
	r.ContentLength = int64(len(body))
	r.TransferEncoding = nil

	var addrs []netip.Addr
	if offer {
		// Without a public address the answer would name the server's own
		// candidates, which players cannot reach.
		if addrs = s.public.Get(); len(addrs) == 0 {
			http.Error(w, http.StatusText(http.StatusServiceUnavailable), http.StatusServiceUnavailable)
			return
		}
	}

	select {
	case s.inflight <- struct{}{}:
		defer func() { <-s.inflight }()
	default:
		http.Error(w, http.StatusText(http.StatusServiceUnavailable), http.StatusServiceUnavailable)
		return
	}

	ctx, cancel := context.WithTimeout(r.Context(), signalingTimeout)
	defer cancel()
	proxy := &httputil.ReverseProxy{
		Rewrite: func(pr *httputil.ProxyRequest) {
			// The stream is the connection, so the URL's host is only a
			// placeholder. SetXForwarded replaces any forwarding header the
			// player sent with the player's own address.
			pr.Out.URL.Scheme = "http"
			pr.Out.URL.Host = "signaling"
			pr.Out.Host = pr.In.Host
			pr.SetXForwarded()
			// An encoded answer could not be rewritten.
			pr.Out.Header.Del("Accept-Encoding")
			// No request turns into a raw connection: the upgrade the
			// player asked for is not passed on.
			pr.Out.Header.Del("Connection")
			pr.Out.Header.Del("Upgrade")
		},
		Transport: s.transport,
		ModifyResponse: func(resp *http.Response) error {
			// No upgrade was asked for, so this is refused, and the error
			// closes the stream.
			if resp.StatusCode == http.StatusSwitchingProtocols {
				return errProtocolSwitch
			}
			// Every success answer to the offer is rewritten, so the
			// server's own candidates never reach the player.
			if !offer || resp.StatusCode < 200 || resp.StatusCode > 299 {
				return nil
			}
			return s.rewriteAnswer(resp, addrs)
		},
		ErrorHandler: func(w http.ResponseWriter, _ *http.Request, err error) {
			s.logger.Debug("bedrock signaling: request to the server failed", "bedrock_port", s.port, "error", err)
			w.WriteHeader(http.StatusBadGateway)
		},
	}
	proxy.ServeHTTP(w, r.WithContext(ctx))
}

// rewriteAnswer replaces the candidates of a join answer with the relay's
// public addresses. An answer it cannot rewrite, encoded or empty, fails.
func (s *signaling) rewriteAnswer(resp *http.Response, addrs []netip.Addr) error {
	if len(resp.Header.Values("Content-Encoding")) > 0 {
		_ = resp.Body.Close()
		return errAnswerEncoded
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, signalingMaxAnswer+1))
	_ = resp.Body.Close()
	if err != nil {
		return err
	}
	if len(body) > signalingMaxAnswer {
		return errAnswerTooLarge
	}
	if len(body) == 0 {
		return errAnswerEmpty
	}
	body = replaceCandidates(body, addrs, s.port)
	resp.Body = io.NopCloser(bytes.NewReader(body))
	resp.ContentLength = int64(len(body))
	resp.TransferEncoding = nil
	resp.Header.Set("Content-Length", strconv.Itoa(len(body)))
	return nil
}

// replaceCandidates removes every a=candidate line of an SDP answer and
// writes one server-reflexive candidate per address on port where the first
// removed line stood (before a=end-of-candidates, or at the end, if the answer
// had no candidate). Every other byte is kept, line ends included, except a
// CRLF that ends the server's last line when the relay's lines follow it. No
// empty line is added: CloudburstMC/Network notes that libwebrtc rejects a
// description that ends in one. The line is the one Geyser writes itself when
// it is configured with a relay.
func replaceCandidates(sdp []byte, addrs []netip.Addr, port int) []byte {
	var lines bytes.Buffer
	for i, a := range addrs {
		base := "0.0.0.0"
		if a.Is6() {
			base = "::"
		}
		fmt.Fprintf(&lines, "a=candidate:%d 1 UDP %d %s %d typ srflx raddr %s rport 0\r\n",
			80000000+i, 1694498815-256*i, a, port, base)
	}

	out := make([]byte, 0, len(sdp)+lines.Len())
	written := false
	for _, line := range bytes.SplitAfter(sdp, []byte("\n")) {
		if !written && (bytes.HasPrefix(line, []byte("a=candidate:")) || bytes.HasPrefix(line, []byte("a=end-of-candidates"))) {
			out = append(out, lines.Bytes()...)
			written = true
		}
		if bytes.HasPrefix(line, []byte("a=candidate:")) {
			continue
		}
		out = append(out, line...)
	}
	if !written {
		if len(out) > 0 && out[len(out)-1] != '\n' {
			out = append(out, '\r', '\n')
		}
		out = append(out, lines.Bytes()...)
	}
	return out
}

// streamConn is one QUIC stream used as the connection of one signaling
// request.
type streamConn struct {
	*quic.Stream
	local, remote net.Addr
}

func (c *streamConn) LocalAddr() net.Addr  { return c.local }
func (c *streamConn) RemoteAddr() net.Addr { return c.remote }

// Close ends both directions: the request is done once its answer is read.
func (c *streamConn) Close() error {
	c.CancelRead(0)
	return c.Stream.Close()
}

// tlsRecordHandshake is the first byte of a TLS ClientHello: the content type
// of a handshake record. No HTTP request starts with it.
const tlsRecordHandshake = 0x16

// sniffListener hands out each signaling connection once its first byte has
// arrived: as TLS with tlsConf when the byte starts a TLS handshake, as plain
// HTTP otherwise. Without tlsConf a TLS handshake is closed unanswered, as
// Geyser closes one, so a client that tries HTTPS first falls back to HTTP.
// Each first byte is awaited in a goroutine of its own, for at most
// signalingTimeout, so a connection that sends nothing holds up no other.
type sniffListener struct {
	net.Listener
	tlsConf *tls.Config

	start   sync.Once
	results chan acceptResult
	done    chan struct{}
	stop    sync.Once

	mu sync.Mutex
	// open holds every accepted connection until it closes; nil once the
	// listener is closed.
	open map[*sniffedConn]struct{}
}

type acceptResult struct {
	conn net.Conn
	err  error
}

func newSniffListener(inner net.Listener, tlsConf *tls.Config) *sniffListener {
	return &sniffListener{
		Listener: inner,
		tlsConf:  tlsConf,
		results:  make(chan acceptResult),
		done:     make(chan struct{}),
		open:     make(map[*sniffedConn]struct{}),
	}
}

// Accept returns the next connection whose first byte has arrived, or the
// inner listener's error, which http.Server retries when it is temporary.
func (l *sniffListener) Accept() (net.Conn, error) {
	l.start.Do(func() { go l.acceptLoop() })
	select {
	case r := <-l.results:
		return r.conn, r.err
	case <-l.done:
		return nil, net.ErrClosed
	}
}

// Close closes the inner listener and every connection it accepted, the
// ones still waiting for their first byte included. It closes each TCP
// connection itself, under any TLS, so a TLS close_notify, which can wait 5 s
// for a peer that reads nothing, never holds up the close of a tunnel.
func (l *sniffListener) Close() error {
	err := l.Listener.Close()
	l.stop.Do(func() {
		close(l.done)
		l.mu.Lock()
		open := l.open
		l.open = nil
		l.mu.Unlock()
		for c := range open {
			_ = c.Conn.Close()
		}
	})
	return err
}

func (l *sniffListener) acceptLoop() {
	for {
		raw, err := l.Listener.Accept()
		if err != nil {
			if !l.deliver(acceptResult{err: err}) {
				return
			}
			continue
		}
		c := &sniffedConn{Conn: raw, l: l}
		l.mu.Lock()
		if l.open == nil {
			l.mu.Unlock()
			_ = raw.Close()
			return
		}
		l.open[c] = struct{}{}
		l.mu.Unlock()
		go l.sniff(c)
	}
}

// deliver hands r to Accept, and reports false once the listener is closed.
func (l *sniffListener) deliver(r acceptResult) bool {
	select {
	case l.results <- r:
		return true
	case <-l.done:
		return false
	}
}

func (l *sniffListener) sniff(c *sniffedConn) {
	var first [1]byte
	_ = c.SetReadDeadline(time.Now().Add(signalingTimeout))
	_, err := io.ReadFull(c.Conn, first[:])
	_ = c.SetReadDeadline(time.Time{})
	if err != nil || (first[0] == tlsRecordHandshake && l.tlsConf == nil) {
		_ = c.Close()
		return
	}
	c.r = io.MultiReader(bytes.NewReader(first[:]), c.Conn)
	var conn net.Conn = c
	if first[0] == tlsRecordHandshake {
		conn = tls.Server(c, l.tlsConf)
	}
	if !l.deliver(acceptResult{conn: conn}) {
		_ = c.Close()
	}
}

// sniffedConn reads the first byte again before the rest of the connection.
type sniffedConn struct {
	net.Conn
	r io.Reader
	l *sniffListener
}

func (c *sniffedConn) Read(p []byte) (int, error) { return c.r.Read(p) }

func (c *sniffedConn) Close() error {
	c.l.mu.Lock()
	delete(c.l.open, c)
	c.l.mu.Unlock()
	return c.Conn.Close()
}

// capListener admits a signaling connection only within the per-address caps
// of its tunnel, and closes one over them before reading a byte.
type capListener struct {
	net.Listener
	caps    *ipcaps.IPCaps
	metrics *metrics.Metrics
}

func (l *capListener) Accept() (net.Conn, error) {
	for {
		c, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		ip := netutil.HostOf(c.RemoteAddr())
		if !l.caps.AllowJoin(ip) {
			l.metrics.IPCapsReject(metrics.ListenerBedrock, metrics.CapKindRate)
			_ = c.Close()
			continue
		}
		if !l.caps.Acquire(ip) {
			l.metrics.IPCapsReject(metrics.ListenerBedrock, metrics.CapKindConn)
			_ = c.Close()
			continue
		}
		return &capConn{Conn: c, release: sync.OnceFunc(func() { l.caps.Release(ip) })}, nil
	}
}

// capConn releases its per-address slot once, when it closes.
type capConn struct {
	net.Conn
	release func()
}

func (c *capConn) Close() error {
	c.release()
	return c.Conn.Close()
}
