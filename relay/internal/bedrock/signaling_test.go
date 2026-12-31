package bedrock

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/quic-go/quic-go"

	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/ipcaps"
)

// noPublicAddrs is a PublicAddrs for tests that make no join: its name is not
// known, so it never looks anything up.
func noPublicAddrs() *PublicAddrs {
	return NewPublicAddrs(func() string { return "" }, testLogger())
}

// scriptedLookup stands in for DNS and the clock behind a PublicAddrs: the
// test sets what the relay's name resolves to and moves the time on.
type scriptedLookup struct {
	mu    sync.Mutex
	addrs []netip.Addr
	err   error
	now   time.Time
}

func (s *scriptedLookup) lookup(context.Context, string) ([]netip.Addr, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.addrs, s.err
}

func (s *scriptedLookup) clock() time.Time {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.now
}

func (s *scriptedLookup) set(addrs []netip.Addr, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.addrs, s.err = addrs, err
}

func (s *scriptedLookup) advance(d time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.now = s.now.Add(d)
}

func (s *scriptedLookup) publicAddrs() *PublicAddrs {
	return &PublicAddrs{name: func() string { return "relay.test" }, lookup: s.lookup, now: s.clock, logger: testLogger()}
}

// streamListener hands out each stream the relay opens on conn as one
// connection, the way the Worker copies it to Geyser, and counts them.
type streamListener struct {
	conn   *quic.Conn
	ctx    context.Context
	cancel context.CancelFunc
	opened atomic.Int32
}

func (l *streamListener) Accept() (net.Conn, error) {
	st, err := l.conn.AcceptStream(l.ctx)
	if err != nil {
		return nil, err
	}
	l.opened.Add(1)
	return &streamConn{Stream: st, local: l.conn.LocalAddr(), remote: l.conn.RemoteAddr()}, nil
}

// Close ends a pending Accept: http.Server.Close waits for Serve to return.
func (l *streamListener) Close() error {
	l.cancel()
	return nil
}

func (l *streamListener) Addr() net.Addr { return l.conn.LocalAddr() }

// runSignalingTunnel binds a tunnel on an OS-assigned port and runs it, with
// geyser answering every stream the relay opens on the Worker's side of the
// connection. signalingTLS is the relay's signaling certificate, or nil. It
// returns the plain HTTP base URL, the bound port, and the stream counter.
func runSignalingTunnel(t *testing.T, signalingCaps *ipcaps.IPCaps, public *PublicAddrs, signalingTLS *tls.Config, geyser http.Handler) (string, int, *streamListener) {
	t.Helper()
	server, client := quicConnPair(t)
	tun, err := bind(0, testServerID, server, ipcaps.NewIPCaps(0, 0, 0, nil, nil), signalingCaps, public, signalingTLS, noopRecorder{}, nil, testLogger())
	if err != nil {
		t.Fatalf("bind: %v", err)
	}
	port := tun.Addr().(*net.UDPAddr).Port

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		tun.run(ctx)
		close(done)
	}()
	t.Cleanup(func() {
		cancel()
		select {
		case <-done:
		case <-time.After(starvationBudget):
			t.Error("tun.run did not return after ctx cancel")
		}
	})

	streamsCtx, streamsCancel := context.WithCancel(context.Background())
	streams := &streamListener{conn: client, ctx: streamsCtx, cancel: streamsCancel}
	srv := &http.Server{Handler: geyser, ReadHeaderTimeout: starvationBudget}
	go func() { _ = srv.Serve(streams) }()
	t.Cleanup(func() { _ = srv.Close() })
	return fmt.Sprintf("http://127.0.0.1:%d", port), port, streams
}

// testAnswer is a join answer as Geyser writes it: CRLF line ends, host
// candidates for the container's own addresses, one of them apart from the
// others.
const testAnswer = "v=0\r\n" +
	"o=- 8735254407289596231 2 IN IP4 127.0.0.1\r\n" +
	"s=-\r\n" +
	"t=0 0\r\n" +
	"a=group:BUNDLE 0\r\n" +
	"m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n" +
	"c=IN IP4 0.0.0.0\r\n" +
	"a=candidate:1 1 UDP 2122260223 172.18.0.5 19132 typ host\r\n" +
	"a=candidate:2 1 UDP 2122194687 10.0.0.5 19132 typ host\r\n" +
	"a=ice-ufrag:Zx9q\r\n" +
	"a=ice-pwd:k1lG0dY4m6nQ2sT8vW0xZ3bC\r\n" +
	"a=candidate:3 1 UDP 2122129151 192.168.1.5 19132 typ host\r\n" +
	"a=fingerprint:sha-256 4A:AD:B9:B1:3F:82:18:3B:54:02:12:DF:3E:5D:49:6B:19:E5:7C:AB:4A:AD:B9:B1:3F:82:18:3B:54:02:12:DF\r\n" +
	"a=setup:active\r\n" +
	"a=mid:0\r\n" +
	"a=sctp-port:5000\r\n"

// fakeGeyser answers GET /v1/join with a status and any POST with
// testAnswer, as Geyser's signaling does.
var fakeGeyser = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
	_, _ = io.Copy(io.Discard, r.Body)
	if r.Method == http.MethodPost {
		_, _ = io.WriteString(w, testAnswer)
		return
	}
	_, _ = io.WriteString(w, `{"status":"ok"}`)
})

// signalingClient opens a fresh connection per request.
var signalingClient = &http.Client{Transport: &http.Transport{DisableKeepAlives: true}, Timeout: starvationBudget}

// postOffer sends a join offer and returns the response and its body.
func postOffer(t *testing.T, url string) (*http.Response, string) {
	t.Helper()
	resp, err := signalingClient.Post(url, "application/sdp", strings.NewReader("v=0\r\n"))
	if err != nil {
		t.Fatalf("POST %s: %v", url, err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read answer: %v", err)
	}
	return resp, string(body)
}

func srflx(foundation, priority int, addr string, port int, base string) string {
	return fmt.Sprintf("a=candidate:%d 1 UDP %d %s %d typ srflx raddr %s rport 0\r\n", foundation, priority, addr, port, base)
}

func TestSignalingJoinAnswerNamesPublicAddresses(t *testing.T) {
	lookup := &scriptedLookup{addrs: []netip.Addr{netip.MustParseAddr("203.0.113.7"), netip.MustParseAddr("2001:db8::7")}}
	base, port, _ := runSignalingTunnel(t, ipcaps.NewIPCaps(0, 0, 0, nil, nil), lookup.publicAddrs(), nil, fakeGeyser)

	resp, body := postOffer(t, base+"/v1/join/12345")
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}

	// Every host candidate is gone, the relay's lines stand where the first
	// one stood, and every other byte is the server's.
	want := "v=0\r\n" +
		"o=- 8735254407289596231 2 IN IP4 127.0.0.1\r\n" +
		"s=-\r\n" +
		"t=0 0\r\n" +
		"a=group:BUNDLE 0\r\n" +
		"m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n" +
		"c=IN IP4 0.0.0.0\r\n" +
		srflx(80000000, 1694498815, "203.0.113.7", port, "0.0.0.0") +
		srflx(80000001, 1694498559, "2001:db8::7", port, "::") +
		"a=ice-ufrag:Zx9q\r\n" +
		"a=ice-pwd:k1lG0dY4m6nQ2sT8vW0xZ3bC\r\n" +
		"a=fingerprint:sha-256 4A:AD:B9:B1:3F:82:18:3B:54:02:12:DF:3E:5D:49:6B:19:E5:7C:AB:4A:AD:B9:B1:3F:82:18:3B:54:02:12:DF\r\n" +
		"a=setup:active\r\n" +
		"a=mid:0\r\n" +
		"a=sctp-port:5000\r\n"
	if body != want {
		t.Errorf("answer =\n%q\nwant\n%q", body, want)
	}
	if resp.ContentLength != int64(len(want)) {
		t.Errorf("Content-Length = %d, want %d", resp.ContentLength, len(want))
	}
}

func TestSignalingFollowsPublicAddressChange(t *testing.T) {
	lookup := &scriptedLookup{err: errors.New("no such host"), now: time.Unix(1_800_000_000, 0)}
	base, port, _ := runSignalingTunnel(t, ipcaps.NewIPCaps(0, 0, 0, nil, nil), lookup.publicAddrs(), nil, fakeGeyser)
	url := base + "/v1/join/12345"

	// No address is known yet: the join is refused, and the server's own
	// answer never reaches the player.
	resp, body := postOffer(t, url)
	if resp.StatusCode != http.StatusServiceUnavailable {
		t.Errorf("status with no public address = %d, want 503", resp.StatusCode)
	}
	if strings.Contains(body, "a=candidate:") {
		t.Errorf("answer with no public address carries candidates: %q", body)
	}

	// The name resolves.
	lookup.set([]netip.Addr{netip.MustParseAddr("203.0.113.7")}, nil)
	lookup.advance(publicAddrTTL)
	if _, body := postOffer(t, url); !strings.Contains(body, srflx(80000000, 1694498815, "203.0.113.7", port, "0.0.0.0")) {
		t.Fatalf("answer does not name 203.0.113.7: %q", body)
	}

	// The name moves to another address: the next answer after the cached
	// result expires names it, on the same tunnel.
	lookup.set([]netip.Addr{netip.MustParseAddr("203.0.113.8")}, nil)
	lookup.advance(publicAddrTTL)
	_, body = postOffer(t, url)
	if !strings.Contains(body, srflx(80000000, 1694498815, "203.0.113.8", port, "0.0.0.0")) || strings.Contains(body, "203.0.113.7") {
		t.Errorf("answer after the move does not name 203.0.113.8 alone: %q", body)
	}
}

func TestSignalingRefusesOtherRequestsWithoutStream(t *testing.T) {
	// A known public address, so a join that got past the checks would open a
	// stream.
	lookup := &scriptedLookup{addrs: []netip.Addr{netip.MustParseAddr("203.0.113.7")}}
	base, _, streams := runSignalingTunnel(t, ipcaps.NewIPCaps(0, 0, 0, nil, nil), lookup.publicAddrs(), nil, fakeGeyser)

	oversized := bytes.Repeat([]byte{'a'}, signalingMaxBody+1)
	cases := []struct {
		name   string
		method string
		path   string
		body   io.Reader
		want   int
	}{
		{"another path", http.MethodGet, "/v1/status", nil, http.StatusNotFound},
		{"another method", http.MethodPut, "/v1/join", nil, http.StatusNotFound},
		// Only the two routes as written pass, not a form the server would
		// decode or resolve to one.
		{"an escaped path", http.MethodGet, "/v1/%6aoin", nil, http.StatusNotFound},
		{"a dot-segment id", http.MethodPost, "/v1/join/..", nil, http.StatusNotFound},
		{"a body over 8 KiB with a length", http.MethodPost, "/v1/join/12345", bytes.NewReader(oversized), http.StatusRequestEntityTooLarge},
		// A reader of unknown length makes the client send the body chunked.
		{"a body over 8 KiB without a length", http.MethodPost, "/v1/join/12345", io.MultiReader(bytes.NewReader(oversized)), http.StatusRequestEntityTooLarge},
	}
	for _, tc := range cases {
		req, err := http.NewRequest(tc.method, base+tc.path, tc.body)
		if err != nil {
			t.Fatalf("%s: %v", tc.name, err)
		}
		resp, err := signalingClient.Do(req)
		if err != nil {
			t.Fatalf("%s: %v", tc.name, err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != tc.want {
			t.Errorf("%s: status = %d, want %d", tc.name, resp.StatusCode, tc.want)
		}
	}

	// A status request is passed on, on the first stream the relay opens.
	resp, err := signalingClient.Get(base + "/v1/join")
	if err != nil {
		t.Fatalf("GET /v1/join: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Errorf("GET /v1/join status = %d, want 200", resp.StatusCode)
	}
	if got := streams.opened.Load(); got != 1 {
		t.Errorf("streams opened = %d, want 1 (the status request alone)", got)
	}
}

func TestSignalingConnectionOverPerAddressCapClosed(t *testing.T) {
	// One signaling connection per source address.
	_, port, _ := runSignalingTunnel(t, ipcaps.NewIPCaps(1, 0, 0, nil, nil), noPublicAddrs(), nil, fakeGeyser)
	addr := fmt.Sprintf("127.0.0.1:%d", port)

	held, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer func() { _ = held.Close() }()
	// A request answered on the first connection shows the relay holds its
	// slot.
	if _, err := io.WriteString(held, "GET /v1/join HTTP/1.1\r\nHost: relay.test\r\n\r\n"); err != nil {
		t.Fatalf("write: %v", err)
	}
	_ = held.SetReadDeadline(time.Now().Add(starvationBudget))
	if n, err := held.Read(make([]byte, 64)); n == 0 {
		t.Fatalf("no answer on the first connection: %v", err)
	}

	// The second connection from the same address is closed unanswered.
	over, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer func() { _ = over.Close() }()
	_, _ = io.WriteString(over, "GET /v1/join HTTP/1.1\r\nHost: relay.test\r\n\r\n")
	_ = over.SetReadDeadline(time.Now().Add(starvationBudget))
	n, err := over.Read(make([]byte, 64))
	if n != 0 || err == nil {
		t.Fatalf("over-cap connection read %d bytes (err %v), want it closed unanswered", n, err)
	}
	var ne net.Error
	if errors.As(err, &ne) && ne.Timeout() {
		t.Fatalf("over-cap connection was left open: %v", err)
	}
}

func TestSignalingNeverSwitchesProtocols(t *testing.T) {
	// A server that switches protocols, asked to or not, and reports whether
	// it was asked.
	asked := make(chan string, 1)
	geyser := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked <- r.Header.Get("Upgrade")
		conn, brw, err := http.NewResponseController(w).Hijack()
		if err != nil {
			return
		}
		defer func() { _ = conn.Close() }()
		_, _ = brw.WriteString("HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: raw\r\n\r\n")
		_ = brw.Flush()
	})
	_, port, _ := runSignalingTunnel(t, ipcaps.NewIPCaps(0, 0, 0, nil, nil), noPublicAddrs(), nil, geyser)

	c, err := net.Dial("tcp", fmt.Sprintf("127.0.0.1:%d", port))
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer func() { _ = c.Close() }()
	if _, err := io.WriteString(c, "GET /v1/join HTTP/1.1\r\nHost: relay.test\r\nConnection: Upgrade\r\nUpgrade: raw\r\n\r\n"); err != nil {
		t.Fatalf("write: %v", err)
	}
	_ = c.SetReadDeadline(time.Now().Add(starvationBudget))
	resp, err := http.ReadResponse(bufio.NewReader(c), nil)
	if err != nil {
		t.Fatalf("read answer: %v", err)
	}
	if resp.StatusCode != http.StatusBadGateway {
		t.Errorf("status = %d, want 502", resp.StatusCode)
	}
	if got := <-asked; got != "" {
		t.Errorf("the server was asked to switch to %q", got)
	}
}

func TestSignalingNeverPassesTheServersCandidates(t *testing.T) {
	lookup := &scriptedLookup{addrs: []netip.Addr{netip.MustParseAddr("203.0.113.7")}}
	geyser := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		switch strings.TrimPrefix(r.URL.Path, "/v1/join/") {
		case "created":
			w.WriteHeader(http.StatusCreated)
			_, _ = io.WriteString(w, testAnswer)
		case "gzip":
			w.Header().Set("Content-Encoding", "gzip")
			gz := gzip.NewWriter(w)
			_, _ = io.WriteString(gz, testAnswer)
			_ = gz.Close()
		case "empty":
			w.WriteHeader(http.StatusNoContent)
		}
	})
	base, port, _ := runSignalingTunnel(t, ipcaps.NewIPCaps(0, 0, 0, nil, nil), lookup.publicAddrs(), nil, geyser)
	relayLine := srflx(80000000, 1694498815, "203.0.113.7", port, "0.0.0.0")

	// Every success answer is rewritten, and one that cannot be is refused.
	cases := []struct {
		id   string
		want int
	}{
		{"created", http.StatusCreated},
		{"empty", http.StatusBadGateway},
		{"gzip", http.StatusBadGateway},
	}
	for _, tc := range cases {
		resp, body := postOffer(t, base+"/v1/join/"+tc.id)
		if resp.StatusCode != tc.want {
			t.Errorf("%s: status = %d, want %d", tc.id, resp.StatusCode, tc.want)
		}
		if strings.Contains(body, "typ host") {
			t.Errorf("%s: the server's candidates reached the player: %q", tc.id, body)
		}
		if tc.want == http.StatusCreated && !strings.Contains(body, relayLine) {
			t.Errorf("%s: answer does not name the relay: %q", tc.id, body)
		}
	}
}

func TestReplaceCandidatesEndsTheServersLastLine(t *testing.T) {
	// An answer with no candidate and no final line end.
	got := string(replaceCandidates([]byte("v=0\r\na=mid:0"), []netip.Addr{netip.MustParseAddr("203.0.113.7")}, 19132))
	want := "v=0\r\na=mid:0\r\n" + srflx(80000000, 1694498815, "203.0.113.7", 19132, "0.0.0.0")
	if got != want {
		t.Errorf("answer = %q, want %q", got, want)
	}
}
