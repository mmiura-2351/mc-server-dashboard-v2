// Package integration exercises the relay end to end: a real game listener and
// a real TLS tunnel listener, a fake API serving RelayService in-process, and a
// fake Worker dialing the tunnel — driving a real TCP login through both
// listeners and a status ping through the cache path.
package integration

import (
	"bufio"
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf16"

	"github.com/prometheus/client_golang/prometheus"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"

	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/adapters/apiclient"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/game"
	relayv1 "github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/genproto/mcsd/relay/v1"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/ipcaps"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/mc"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/metrics"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/relaysvc"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/session"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/tunnel"
)

const baseDomain = "mc.example.com"

// testServerID is the server_id the fake API returns on a TUNNEL decision; the
// relay must carry it into SessionStart.server_id (distinct from the slug).
const testServerID = "srv-uuid-1234"

// fakeAPI is an in-process RelayService. It returns a fixed token for TUNNEL
// resolves and captures reported sessions.
type fakeAPI struct {
	relayv1.UnimplementedRelayServiceServer
	token string

	// dialTunnel fires the token a TUNNEL resolve produced, mimicking the API's
	// real side effect of dispatching a TunnelDial command to the Worker. The
	// fake Worker waits on it so its dial-back never races the relay's token
	// registration (the registration happens inside ResolveJoin's caller, after
	// this RPC returns).
	dialTunnel chan string

	mu     sync.Mutex
	starts []*relayv1.SessionStart
	ends   []*relayv1.SessionEnd
}

func (a *fakeAPI) Register(_ context.Context, _ *relayv1.RegisterRequest) (*relayv1.RegisterResponse, error) {
	return &relayv1.RegisterResponse{BaseDomain: baseDomain}, nil
}

func (a *fakeAPI) ResolveJoin(_ context.Context, req *relayv1.ResolveJoinRequest) (*relayv1.ResolveJoinResponse, error) {
	if req.GetSlug() == "stopped" {
		return &relayv1.ResolveJoinResponse{
			Decision:    relayv1.JoinDecision_JOIN_DECISION_STOPPED,
			DisplayName: "Stopped Server",
			Motd:        stoppedMOTD,
		}, nil
	}
	// Mimic the real TunnelDial side effect: tell the fake Worker to dial back.
	// Non-blocking so a status resolve (which the test does not back with a
	// Worker) does not wedge the RPC.
	if a.dialTunnel != nil {
		select {
		case a.dialTunnel <- a.token:
		default:
		}
	}
	return &relayv1.ResolveJoinResponse{Decision: relayv1.JoinDecision_JOIN_DECISION_TUNNEL, Token: a.token, ServerId: testServerID}, nil
}

func (a *fakeAPI) ReportSessions(_ context.Context, req *relayv1.ReportSessionsRequest) (*relayv1.ReportSessionsResponse, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	for _, ev := range req.GetEvents() {
		if s := ev.GetStart(); s != nil {
			a.starts = append(a.starts, s)
		}
		if e := ev.GetEnd(); e != nil {
			a.ends = append(a.ends, e)
		}
	}
	return &relayv1.ReportSessionsResponse{}, nil
}

func (a *fakeAPI) sessionCounts() (int, int) {
	a.mu.Lock()
	defer a.mu.Unlock()
	return len(a.starts), len(a.ends)
}

// harness wires the relay around a fake API over a real loopback gRPC server.
type harness struct {
	api        *fakeAPI
	gameAddr   string
	tunnelAddr string
	wg         sync.WaitGroup
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))

	api := &fakeAPI{token: "test-token", dialTunnel: make(chan string, 1)}
	grpcLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	grpcSrv := grpc.NewServer()
	relayv1.RegisterRelayServiceServer(grpcSrv, api)
	go func() { _ = grpcSrv.Serve(grpcLn) }()

	conn, err := grpc.NewClient(grpcLn.Addr().String(), grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}

	apiClient := apiclient.New(conn, "relay-cred")
	m := metrics.New(prometheus.NewRegistry(), "test")
	reporter := session.NewReporter(apiClient, logger, time.Now, m).WithFlushInterval(50 * time.Millisecond)
	svc := relaysvc.New(apiClient, conn, reporter, "relay:25665", "", logger)

	tokens := tunnel.NewTokenTable(10*time.Second, time.Now)
	cache := game.NewStatusCache(5*time.Second, 1024, time.Now)
	caps := ipcaps.NewIPCaps(32, 10, 0, time.Now, logger)
	tunnelCaps := ipcaps.NewIPCaps(64, 0, 0, time.Now, logger)

	tunnelLn, err := tunnel.NewListener("127.0.0.1:0", selfSignedTLS(t), tokens, tunnelCaps, m, logger)
	if err != nil {
		t.Fatal(err)
	}
	gameLn, err := game.NewListener("127.0.0.1:0", svc, tokens, cache, caps, reporter, m, logger)
	if err != nil {
		t.Fatal(err)
	}

	h := &harness{
		api:        api,
		gameAddr:   gameLn.Addr().String(),
		tunnelAddr: tunnelLn.Addr().String(),
	}

	// Register so the relay learns base_domain.
	if err := svc.RegisterOnce(ctx); err != nil {
		t.Fatalf("register: %v", err)
	}

	h.wg.Add(3)
	go func() { defer h.wg.Done(); _ = tunnelLn.Serve(ctx) }()
	go func() { defer h.wg.Done(); _ = gameLn.Serve(ctx) }()
	go func() { defer h.wg.Done(); reporter.Run(ctx) }()

	t.Cleanup(func() {
		cancel()
		grpcSrv.Stop()
		_ = grpcLn.Close()
		h.wg.Wait()
	})
	return h
}

// TestLoginSplice drives a real login through the game listener, a fake Worker
// dial-back through the tunnel listener, and verifies the byte splice carries
// data both ways and the session is reported.
func TestLoginSplice(t *testing.T) {
	h := newHarness(t)

	// Fake Worker: the Worker is the dialing party; it dials back with the token
	// the fake API's TunnelDial side effect hands it.
	serverGot := make(chan []byte, 1)
	workerReplay := make(chan net.Conn, 1)
	go func() {
		// Wait for the API's TunnelDial side effect (mirrors the real Worker, which
		// dials only after the API dispatches the command).
		token := <-h.api.dialTunnel

		// Dial the tunnel listener, present the handshake + token, expect "OK\n".
		// Retry briefly: the relay registers the token waiter just after its
		// ResolveJoin RPC returns, so a dial that lands microseconds early finds no
		// waiter and is dropped — a real Worker's control-round-trip makes this race
		// vanishingly unlikely, but the in-process test must tolerate it.
		tlsConn := dialTunnelWithRetry(t, h.tunnelAddr, token)
		if tlsConn == nil {
			return
		}
		workerReplay <- tlsConn

		br := bufio.NewReader(tlsConn)
		if _, err := readOnePacket(br); err != nil {
			t.Errorf("read replayed handshake: %v", err)
			return
		}
		loginStart, err := readOnePacket(br)
		if err != nil {
			t.Errorf("read replayed login start: %v", err)
			return
		}
		serverGot <- loginStart

		// Echo a byte back to the player to prove the reverse splice direction.
		if _, err := tlsConn.Write([]byte{0xAB}); err != nil {
			t.Errorf("worker write back: %v", err)
		}

		// Drain until the relay half-closes (the player closed and the relay
		// propagated the close), then close our side so the splice completes and
		// the relay reports SessionEnd. This is what a real MC server does when the
		// client disconnects.
		_, _ = io.Copy(io.Discard, br)
		_ = tlsConn.Close()
	}()

	player, err := net.Dial("tcp", h.gameAddr)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = player.Close() }()

	hs := handshakePacket(765, "amber.mc.example.com", 25565, 2)
	ls := loginStartPacket("Steve")
	if _, err := player.Write(append(hs, ls...)); err != nil {
		t.Fatal(err)
	}

	// The worker replays and echoes; the player should receive 0xAB.
	<-workerReplay
	got := <-serverGot
	if !bytes.Equal(got, ls) {
		t.Errorf("worker received login start %x, want %x", got, ls)
	}

	_ = player.SetReadDeadline(time.Now().Add(2 * time.Second))
	echo := make([]byte, 1)
	if _, err := io.ReadFull(player, echo); err != nil {
		t.Fatalf("player read echo: %v", err)
	}
	if echo[0] != 0xAB {
		t.Errorf("player echo = %#x, want 0xAB", echo[0])
	}

	// Close the player; the session end should be reported.
	_ = player.Close()

	waitFor(t, 2*time.Second, func() bool {
		s, e := h.api.sessionCounts()
		return s >= 1 && e >= 1
	})
	h.api.mu.Lock()
	if len(h.api.starts) > 0 {
		start := h.api.starts[0]
		if start.GetUsername() != "Steve" {
			t.Errorf("reported username = %q, want Steve", start.GetUsername())
		}
		// server_id is the API's identifier from ResolveJoin, distinct from the
		// slug (the historical hostname label).
		if start.GetServerId() != testServerID {
			t.Errorf("reported server_id = %q, want %q", start.GetServerId(), testServerID)
		}
		if start.GetServerId() == start.GetSlug() {
			t.Errorf("server_id must not duplicate the slug (%q)", start.GetSlug())
		}
		// The game listener labels its sessions as Java-sourced.
		if start.GetSource() != relayv1.SessionSource_SESSION_SOURCE_JAVA {
			t.Errorf("reported source = %v, want SESSION_SOURCE_JAVA", start.GetSource())
		}
	}
	h.api.mu.Unlock()
}

// TestLoginSplicePipelinedBytes verifies that bytes a client pipelines right
// after Login Start (pulled into the relay's read buffer before the splice) are
// forwarded to the Worker, not stranded.
func TestLoginSplicePipelinedBytes(t *testing.T) {
	h := newHarness(t)

	const sentinel = byte(0xCC)
	gotSentinel := make(chan byte, 1)
	go func() {
		token := <-h.api.dialTunnel
		tlsConn := dialTunnelWithRetry(t, h.tunnelAddr, token)
		if tlsConn == nil {
			return
		}
		br := bufio.NewReader(tlsConn)
		// handshake, login start, then the pipelined sentinel byte.
		if _, err := readOnePacket(br); err != nil {
			t.Errorf("read handshake: %v", err)
			return
		}
		if _, err := readOnePacket(br); err != nil {
			t.Errorf("read login start: %v", err)
			return
		}
		b, err := br.ReadByte()
		if err != nil {
			t.Errorf("read pipelined byte: %v", err)
			return
		}
		gotSentinel <- b
		_, _ = io.Copy(io.Discard, br)
		_ = tlsConn.Close()
	}()

	player, err := net.Dial("tcp", h.gameAddr)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = player.Close() }()

	// Send handshake + login start + a sentinel byte in ONE write, so the
	// sentinel lands in the relay's read buffer behind the parsed packets.
	payload := append(handshakePacket(765, "amber.mc.example.com", 25565, 2), loginStartPacket("Steve")...)
	payload = append(payload, sentinel)
	if _, err := player.Write(payload); err != nil {
		t.Fatal(err)
	}

	select {
	case b := <-gotSentinel:
		if b != sentinel {
			t.Errorf("worker got pipelined byte %#x, want %#x", b, sentinel)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("worker never received the pipelined byte")
	}
}

// nonUTF8Name is a Login Start name whose bytes are not valid UTF-8. A proto
// string cannot carry it.
const nonUTF8Name = "\xff\xfe"

// TestLoginWithNonUTF8NameRecordedWithNullUsername verifies that a login whose
// name is not valid UTF-8 is spliced and its session still reaches the API,
// with an empty username (RELAY.md Section 7: an unparseable Login Start is
// recorded with a null username).
func TestLoginWithNonUTF8NameRecordedWithNullUsername(t *testing.T) {
	h := newHarness(t)

	spliceOneLogin(t, h, nonUTF8Name)

	waitFor(t, 2*time.Second, func() bool {
		s, _ := h.api.sessionCounts()
		return s >= 1
	})
	h.api.mu.Lock()
	defer h.api.mu.Unlock()
	if got := h.api.starts[0].GetUsername(); got != "" {
		t.Errorf("reported username = %q, want empty", got)
	}
}

// TestNonUTF8LoginDoesNotStopLaterSessionReports verifies that a login whose
// name is not valid UTF-8 does not hold back the session records of later
// logins.
func TestNonUTF8LoginDoesNotStopLaterSessionReports(t *testing.T) {
	h := newHarness(t)

	spliceOneLogin(t, h, nonUTF8Name)
	spliceOneLogin(t, h, "Steve")

	waitFor(t, 2*time.Second, func() bool {
		h.api.mu.Lock()
		defer h.api.mu.Unlock()
		for _, s := range h.api.starts {
			if s.GetUsername() == "Steve" {
				return true
			}
		}
		return false
	})
}

// spliceOneLogin drives one login with the given Login Start name through the
// relay to a fake Worker, checks the Worker receives the Login Start verbatim
// and the player receives the Worker's reply, then closes the player and waits
// until the Worker side has finished.
func spliceOneLogin(t *testing.T, h *harness, name string) {
	t.Helper()
	serverGot := make(chan []byte, 1)
	workerDone := make(chan struct{})
	go func() {
		defer close(workerDone)
		var token string
		select {
		case token = <-h.api.dialTunnel:
		case <-time.After(2 * time.Second):
			t.Error("relay never resolved the login to a tunnel")
			return
		}
		tlsConn := dialTunnelWithRetry(t, h.tunnelAddr, token)
		if tlsConn == nil {
			return
		}
		defer func() { _ = tlsConn.Close() }()
		br := bufio.NewReader(tlsConn)
		if _, err := readOnePacket(br); err != nil {
			t.Errorf("read replayed handshake: %v", err)
			return
		}
		loginStart, err := readOnePacket(br)
		if err != nil {
			t.Errorf("read replayed login start: %v", err)
			return
		}
		serverGot <- loginStart
		if _, err := tlsConn.Write([]byte{0xAB}); err != nil {
			t.Errorf("worker write back: %v", err)
			return
		}
		// Drain until the relay propagates the player's close.
		_, _ = io.Copy(io.Discard, br)
	}()

	player, err := net.Dial("tcp", h.gameAddr)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = player.Close() }()
	ls := loginStartPacket(name)
	if _, err := player.Write(append(handshakePacket(765, "amber.mc.example.com", 25565, 2), ls...)); err != nil {
		t.Fatal(err)
	}

	select {
	case got := <-serverGot:
		if !bytes.Equal(got, ls) {
			t.Errorf("worker received login start %x, want %x", got, ls)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("worker never received the login start")
	}
	_ = player.SetReadDeadline(time.Now().Add(2 * time.Second))
	echo := make([]byte, 1)
	if _, err := io.ReadFull(player, echo); err != nil {
		t.Fatalf("player read echo: %v", err)
	}
	if echo[0] != 0xAB {
		t.Errorf("player echo = %#x, want 0xAB", echo[0])
	}

	_ = player.Close()
	select {
	case <-workerDone:
	case <-time.After(3 * time.Second):
		t.Fatal("worker side of the splice never finished")
	}
}

// stoppedMOTD is the §-coded MOTD the fake API returns for the stopped server.
const stoppedMOTD = "§aSakura SMP §7- §lsurvival\n§c§oClosed for tonight§r, back §ntomorrow"

// TestStatusStoppedSynthesized verifies a status ping to a stopped server gets
// the synthesized in-protocol response (no tunnel involved), its description
// the server's MOTD as a text component.
func TestStatusStoppedSynthesized(t *testing.T) {
	h := newHarness(t)

	player, err := net.Dial("tcp", h.gameAddr)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = player.Close() }()

	hs := handshakePacket(765, "stopped.mc.example.com", 25565, 1)
	statusReq := []byte{0x01, 0x00} // empty Status Request
	if _, err := player.Write(append(hs, statusReq...)); err != nil {
		t.Fatal(err)
	}

	_ = player.SetReadDeadline(time.Now().Add(2 * time.Second))
	br := bufio.NewReader(player)
	body, err := readOnePacketBody(br)
	if err != nil {
		t.Fatalf("read status response: %v", err)
	}
	// body = id(0x00) + VarInt-string JSON.
	if body[0] != 0x00 {
		t.Fatalf("status response id = 0x%02x", body[0])
	}
	br = bufio.NewReader(bytes.NewReader(body[1:]))
	n, err := readVarInt(br)
	if err != nil {
		t.Fatal(err)
	}
	statusJSON := make([]byte, n)
	if _, err := io.ReadFull(br, statusJSON); err != nil {
		t.Fatal(err)
	}
	t.Logf("status response: %s", statusJSON)
	var status struct {
		Description json.RawMessage `json:"description"`
	}
	if err := json.Unmarshal(statusJSON, &status); err != nil {
		t.Fatalf("status JSON %q: %v", statusJSON, err)
	}
	const want = `{"text":"","extra":[` +
		`{"text":"Sakura SMP ","color":"green"},` +
		`{"text":"- ","color":"gray"},` +
		`{"text":"survival\n","color":"gray","bold":true},` +
		`{"text":"Closed for tonight","color":"red","italic":true},` +
		`{"text":", back ","color":"gray","bold":true},` +
		`{"text":"tomorrow","color":"gray","bold":true,"underlined":true}]}`
	if string(status.Description) != want {
		t.Errorf("description =\n  %s\nwant\n  %s", status.Description, want)
	}
}

// TestUnknownHostDropped verifies an unknown hostname gets no protocol response.
func TestUnknownHostDropped(t *testing.T) {
	h := newHarness(t)

	player, err := net.Dial("tcp", h.gameAddr)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = player.Close() }()

	hs := handshakePacket(765, "evil.attacker.com", 25565, 1)
	if _, err := player.Write(hs); err != nil {
		t.Fatal(err)
	}

	// The relay drops silently: the player's next read should hit EOF, not data.
	// The read deadline is under the relay's 5 s pre-route deadline, so a closed
	// connection here is the drop, not the relay timing out.
	_ = player.SetReadDeadline(time.Now().Add(2 * time.Second))
	n, err := player.Read(make([]byte, 1))
	if n > 0 || err == nil || errors.Is(err, os.ErrDeadlineExceeded) {
		t.Errorf("read = (%d bytes, %v); want the connection closed with no response", n, err)
	}
}

// TestUnknownNextStateDropped verifies a handshake whose next_state is not
// status, login or transfer is malformed: even with a Status Request behind it,
// the relay closes the connection without a response.
func TestUnknownNextStateDropped(t *testing.T) {
	h := newHarness(t)

	for _, next := range []int32{0, 99} {
		t.Run(fmt.Sprintf("next_state=%d", next), func(t *testing.T) {
			player, err := net.Dial("tcp", h.gameAddr)
			if err != nil {
				t.Fatal(err)
			}
			defer func() { _ = player.Close() }()

			hs := handshakePacket(765, "stopped.mc.example.com", 25565, next)
			statusReq := []byte{0x01, 0x00} // empty Status Request
			if _, err := player.Write(append(hs, statusReq...)); err != nil {
				t.Fatal(err)
			}

			// The read deadline is under the relay's 5 s pre-route deadline, so a
			// closed connection here is the drop, not the relay timing out. A close
			// with unread bytes may arrive as a reset rather than EOF.
			_ = player.SetReadDeadline(time.Now().Add(2 * time.Second))
			n, err := player.Read(make([]byte, 1))
			if n > 0 || err == nil || errors.Is(err, os.ErrDeadlineExceeded) {
				t.Errorf("read = (%d bytes, %v); want the connection closed with no response", n, err)
			}
		})
	}
}

// TestStatusRunningThroughTunnel verifies the status-through-tunnel path for a
// running server: the relay resolves a TUNNEL decision, opens a tunnel to the
// fake Worker, exchanges the status protocol, and returns the live status JSON
// to the player.
func TestStatusRunningThroughTunnel(t *testing.T) {
	pingRunningServer(t, `{"version":{"name":"1.21","protocol":765},"players":{"max":20,"online":3},"description":{"text":"A live server"}}`)
}

// TestStatusOfLargeForgePackThroughTunnel pings a server whose reply carries
// Forge's mod list for 400 mods and a server icon: within the protocol's 32767
// UTF-16 code units, but over 32767 bytes of UTF-8.
func TestStatusOfLargeForgePackThroughTunnel(t *testing.T) {
	icon := base64.StdEncoding.EncodeToString(make([]byte, 9000))
	statusJSON := `{"version":{"name":"1.20.1","protocol":763},"players":{"max":20,"online":3},` +
		`"description":{"text":"A live server"},"favicon":"data:image/png;base64,` + icon + `",` +
		`"forgeData":{"fmlNetworkVersion":3,"d":` + jsonString(t, forgeModList(400)) + `}}`
	if units := len(utf16.Encode([]rune(statusJSON))); units > 32767 || len(statusJSON) <= 32767 {
		t.Fatalf("reply is %d UTF-16 units and %d bytes; the test needs a legal one over 32767 bytes", units, len(statusJSON))
	}
	pingRunningServer(t, statusJSON)
}

// forgeModList encodes n synthetic mods as Forge 1.20.1's ServerStatusPing does
// for the status JSON's "d": the bytes packed 15 bits to a UTF-16 code unit.
func forgeModList(n int) string {
	b := []byte{0, byte(n >> 8), byte(n)}
	for i := 0; i < n; i++ {
		b = appendVarInt(b, 1<<1) // one channel
		b = appendString(b, fmt.Sprintf("mod%011d", i))
		b = appendString(b, "1.20.1-15.2.0")
		b = appendString(b, "main")
		b = appendString(b, "1")
		b = append(b, 1)
	}
	b = append(b, 0)
	units := []uint16{uint16(len(b) & 0x7fff), uint16(len(b) >> 15)}
	var buf, bits uint32
	for _, c := range b {
		if bits >= 15 {
			units = append(units, uint16(buf&0x7fff))
			buf >>= 15
			bits -= 15
		}
		buf |= uint32(c) << bits
		bits += 8
	}
	units = append(units, uint16(buf&0x7fff))
	return string(utf16.Decode(units))
}

func jsonString(t *testing.T, s string) string {
	t.Helper()
	b, err := json.Marshal(s)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// pingRunningServer pings a running server whose Status Response is
// liveStatusJSON, a reply with the MOTD "A live server", and checks that the
// player gets it.
func pingRunningServer(t *testing.T, liveStatusJSON string) {
	t.Helper()
	h := newHarness(t)

	// Fake Worker: when the API dispatches a TunnelDial, dial back the tunnel
	// listener, read the replayed handshake + status request, and write a real
	// Status Response.
	go func() {
		token := <-h.api.dialTunnel
		tlsConn := dialTunnelWithRetry(t, h.tunnelAddr, token)
		if tlsConn == nil {
			return
		}
		defer func() { _ = tlsConn.Close() }()

		br := bufio.NewReader(tlsConn)
		if _, err := readOnePacket(br); err != nil {
			t.Errorf("read replayed handshake: %v", err)
			return
		}
		if _, err := readOnePacket(br); err != nil {
			t.Errorf("read status request: %v", err)
			return
		}
		if _, err := tlsConn.Write(mc.StatusResponsePacket(liveStatusJSON)); err != nil {
			t.Errorf("write status response: %v", err)
		}
	}()

	player, err := net.Dial("tcp", h.gameAddr)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = player.Close() }()

	hs := handshakePacket(765, "amber.mc.example.com", 25565, 1)
	statusReq := []byte{0x01, 0x00} // empty Status Request
	if _, err := player.Write(append(hs, statusReq...)); err != nil {
		t.Fatal(err)
	}

	_ = player.SetReadDeadline(time.Now().Add(5 * time.Second))
	br := bufio.NewReader(player)
	body, err := readOnePacketBody(br)
	if err != nil {
		t.Fatalf("read status response: %v", err)
	}
	// body = id(0x00) + VarInt-string JSON.
	if body[0] != 0x00 {
		t.Fatalf("status response id = 0x%02x", body[0])
	}
	if !strings.Contains(string(body), "A live server") {
		t.Errorf("live MOTD missing from status response: %q", string(body))
	}
}

// dialTunnelWithRetry dials the tunnel listener and presents the token,
// retrying until the relay acks "OK\n" (the token waiter is registered) or the
// attempts run out. Returns the live connection, or nil after reporting a
// failure.
func dialTunnelWithRetry(t *testing.T, addr, token string) net.Conn {
	t.Helper()
	for attempt := 0; attempt < 50; attempt++ {
		tlsConn, err := tls.Dial("tcp", addr, &tls.Config{InsecureSkipVerify: true}) //nolint:gosec // test self-signed cert
		if err != nil {
			t.Errorf("worker dial: %v", err)
			return nil
		}
		if _, err := tlsConn.Write([]byte("MCSD-TUNNEL/1\n" + token + "\n")); err != nil {
			_ = tlsConn.Close()
			time.Sleep(5 * time.Millisecond)
			continue
		}
		ack := make([]byte, 3)
		_ = tlsConn.SetReadDeadline(time.Now().Add(time.Second))
		if _, err := io.ReadFull(tlsConn, ack); err != nil || string(ack) != "OK\n" {
			// No waiter yet (relay closed without an ack): retry.
			_ = tlsConn.Close()
			time.Sleep(5 * time.Millisecond)
			continue
		}
		_ = tlsConn.SetReadDeadline(time.Time{})
		return tlsConn
	}
	t.Error("worker could not establish a tunnel within the retry budget")
	return nil
}

func handshakePacket(protocol int32, addr string, port uint16, next int32) []byte {
	var body []byte
	body = appendVarInt(body, protocol)
	body = appendString(body, addr)
	body = append(body, byte(port>>8), byte(port))
	body = appendVarInt(body, next)
	return framePacket(0x00, body)
}

func loginStartPacket(name string) []byte {
	body := appendString(nil, name)
	body = append(body, make([]byte, 16)...) // 16-byte UUID (protocol 765 form)
	return framePacket(0x00, body)
}

func framePacket(id int32, body []byte) []byte {
	inner := appendVarInt(nil, id)
	inner = append(inner, body...)
	out := appendVarInt(nil, int32(len(inner)))
	return append(out, inner...)
}

func appendVarInt(dst []byte, v int32) []byte {
	u := uint32(v)
	for {
		b := byte(u & 0x7F)
		u >>= 7
		if u != 0 {
			b |= 0x80
		}
		dst = append(dst, b)
		if u == 0 {
			return dst
		}
	}
}

func appendString(dst []byte, s string) []byte {
	dst = appendVarInt(dst, int32(len(s)))
	return append(dst, s...)
}

func readVarInt(r *bufio.Reader) (int32, error) {
	var value uint32
	for n := 0; n < 5; n++ {
		b, err := r.ReadByte()
		if err != nil {
			return 0, err
		}
		value |= uint32(b&0x7F) << (7 * n)
		if b&0x80 == 0 {
			return int32(value), nil
		}
	}
	return 0, io.ErrUnexpectedEOF
}

// readOnePacket reads one length-prefixed packet and returns the bytes including
// the length prefix.
func readOnePacket(r *bufio.Reader) ([]byte, error) {
	length, err := readVarInt(r)
	if err != nil {
		return nil, err
	}
	body := make([]byte, length)
	if _, err := io.ReadFull(r, body); err != nil {
		return nil, err
	}
	raw := appendVarInt(nil, length)
	return append(raw, body...), nil
}

// readOnePacketBody reads one packet and returns just the body (no length prefix).
func readOnePacketBody(r *bufio.Reader) ([]byte, error) {
	length, err := readVarInt(r)
	if err != nil {
		return nil, err
	}
	body := make([]byte, length)
	if _, err := io.ReadFull(r, body); err != nil {
		return nil, err
	}
	return body, nil
}

func waitFor(t *testing.T, d time.Duration, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(d)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("condition not met within deadline")
}

// selfSignedTLS builds a one-off self-signed server TLS config for the tunnel
// listener.
func selfSignedTLS(t *testing.T) *tls.Config {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1),
		Subject:      pkix.Name{CommonName: "relay-test"},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(time.Hour),
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyDER, _ := x509.MarshalPKCS8PrivateKey(key)
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: keyDER})

	dir := t.TempDir()
	certFile := filepath.Join(dir, "cert.pem")
	keyFile := filepath.Join(dir, "key.pem")
	_ = os.WriteFile(certFile, certPEM, 0o600)
	_ = os.WriteFile(keyFile, keyPEM, 0o600)

	cert, err := tls.LoadX509KeyPair(certFile, keyFile)
	if err != nil {
		t.Fatal(err)
	}
	return &tls.Config{Certificates: []tls.Certificate{cert}, MinVersion: tls.VersionTLS12}
}
