//go:build e2e

// This file drives the Bedrock relay protocol-level e2e:
// the REAL worker/internal/adapters/bedrocktunnel.Manager, opening a
// tunnel to the REAL relay/internal/bedrock.Listener (run by the sibling
// relay/test/e2e/bedrock_relay_e2e_test.go, see its package doc for why this
// needs two coordinating `go test` processes), forwarding to a REAL Docker
// container running the fake-Geyser stub image
// (worker/test/e2e/stub-geyser/main.go) on the REAL container ExecutionDriver's
// user-defined-network path (docs/app/BEDROCK_TUNNEL.md Section 2: the worker
// reaches Geyser over the docker network exactly as it reaches the Java port).
//
// This suite asserts the things the relay's and the worker's own
// package-level tests cannot: they fake the OTHER side (relay tests fake the
// Worker's QUIC client; worker tests fake the relay AND the container's UDP
// target). Here, a scripted "Bedrock client" -- a plain UDP socket sending a
// RakNet Unconnected Ping, and an HTTP client sending NetherNet's join
// requests -- proves, over REAL sockets throughout:
//  1. a datagram reaches the container, which the driver started hardened like
//     every server container, and the reply returns through the same flow
//     (TestBedrockTunnelEndToEnd's initial round trip),
//  2. two concurrent clients demux correctly (their pings never cross),
//  3. GET /v1/join on the public port's TCP side returns the container's
//     answer, and the container received the caller's address in
//     X-Forwarded-For; the answer to POST /v1/join/<id> names the relay's
//     public address in place of the container's candidate, and
//  4. tunnel teardown on server stop unbinds the relay's public port.
//
// Not proven here (explicitly out of scope): the API's OpenBedrockTunnel
// dispatch and ValidateBedrockTunnel credential minting (faked by
// the relay-side stubValidator), a real Geyser/Floodgate RakNet stack, and a
// full Bedrock login.
//
// Gated three ways, like restart_e2e_test.go:
//   - the `e2e` build tag,
//   - MCD_E2E_DOCKER must be set (a reachable Docker daemon), and
//   - MCD_BEDROCK_E2E_RELAY_ADDR / MCD_BEDROCK_E2E_CA_FILE / MCD_E2E_STUB_GEYSER_IMAGE
//     must all be set (scripts/run_bedrock_e2e.sh sets them after confirming the
//     relay-side process is listening).
package e2e

import (
	"context"
	"encoding/binary"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/bedrocktunnel"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/containerdriver"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
)

// Shared test fixture. Kept in sync with
// relay/test/e2e/bedrock_relay_e2e_test.go's matching declarations of the same
// name (bedrockE2EServerID, bedrockE2EToken, bedrockE2EDefaultBedrockPort,
// bedrockE2EPublicAddr, bedrockE2EPort) -- both files are maintained together
// in the same PR; change one, change both.
const (
	bedrockE2EServerID           = "bedrock-e2e-server"
	bedrockE2EToken              = "bedrock-e2e-token"
	bedrockE2EDefaultBedrockPort = 19140
	bedrockE2EPublicAddr         = "192.0.2.10"
)

// bedrockE2EPort returns the public bedrock_port fixture:
// MCD_BEDROCK_E2E_BEDROCK_PORT when set (scripts/run_bedrock_e2e.sh forwards
// it so the harness can run alongside a live bedrock-enabled relay-profile
// deployment already holding the default -- the same posture as
// scripts/run_relay_e2e.sh's port overrides), else the default. The default
// sits inside the compose-published client window (19132-19231, UDP and TCP).
func bedrockE2EPort(t *testing.T) uint32 {
	t.Helper()
	v := os.Getenv("MCD_BEDROCK_E2E_BEDROCK_PORT")
	if v == "" {
		return bedrockE2EDefaultBedrockPort
	}
	port, err := strconv.ParseUint(v, 10, 16)
	if err != nil || port == 0 {
		t.Fatalf("MCD_BEDROCK_E2E_BEDROCK_PORT %q is not a valid port", v)
	}
	return uint32(port)
}

const (
	raknetIDUnconnectedPing = 0x01
	raknetIDUnconnectedPong = 0x1c
)

var raknetMagic = [16]byte{0x00, 0xff, 0xff, 0x00, 0xfe, 0xfe, 0xfe, 0xfe, 0xfd, 0xfd, 0xfd, 0xfd, 0x12, 0x34, 0x56, 0x78}

func buildUnconnectedPing(pingTime, clientGUID int64) []byte {
	buf := make([]byte, 1+8+16+8)
	buf[0] = raknetIDUnconnectedPing
	binary.BigEndian.PutUint64(buf[1:9], uint64(pingTime))
	copy(buf[9:25], raknetMagic[:])
	binary.BigEndian.PutUint64(buf[25:33], uint64(clientGUID))
	return buf
}

// parseUnconnectedPong extracts the echoed ping-time field from a well-formed
// Unconnected Pong, or returns an error.
func parseUnconnectedPong(data []byte) (pingTime int64, err error) {
	const minLen = 1 + 8 + 8 + 16 + 2
	if len(data) < minLen {
		return 0, fmt.Errorf("short pong: %d bytes, want at least %d", len(data), minLen)
	}
	if data[0] != raknetIDUnconnectedPong {
		return 0, fmt.Errorf("message id 0x%02x, want 0x%02x", data[0], raknetIDUnconnectedPong)
	}
	return int64(binary.BigEndian.Uint64(data[1:9])), nil
}

// pingRelay sends one Unconnected Ping to the relay's public Bedrock port and
// returns the pong's echoed ping-time field.
func pingRelay(relayPublicAddr string, pingTime int64) (int64, error) {
	conn, err := net.Dial("udp", relayPublicAddr)
	if err != nil {
		return 0, err
	}
	defer func() { _ = conn.Close() }()
	if err := conn.SetDeadline(time.Now().Add(3 * time.Second)); err != nil {
		return 0, err
	}
	if _, err := conn.Write(buildUnconnectedPing(pingTime, pingTime)); err != nil {
		return 0, err
	}
	buf := make([]byte, 2048)
	n, err := conn.Read(buf)
	if err != nil {
		return 0, err
	}
	return parseUnconnectedPong(buf[:n])
}

// signalingRequest sends one NetherNet signaling request to the relay's public
// port and returns the status, the body, and the X-Forwarded-For the stub
// reported.
func signalingRequest(method, url string) (status int, body, forwardedFor string, err error) {
	req, err := http.NewRequest(method, url, strings.NewReader(""))
	if err != nil {
		return 0, "", "", err
	}
	client := &http.Client{Timeout: 5 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return 0, "", "", err
	}
	defer func() { _ = resp.Body.Close() }()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		return 0, "", "", err
	}
	return resp.StatusCode, string(data), resp.Header.Get("X-Stub-Forwarded-For"), nil
}

// pollUntil retries cond every 200ms until it returns true or timeout elapses,
// failing the test on timeout.
func pollUntil(t *testing.T, timeout time.Duration, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(200 * time.Millisecond)
	}
	if !cond() {
		t.Fatalf("%s: condition not met within %s", what, timeout)
	}
}

// containerIPAddress shells out to `docker inspect` for containerName's address
// on network -- the containerdriver.EngineClient has no such accessor (the real
// driver only ever needs a container NAME, resolved via the docker network's
// own embedded DNS from inside another container on that network; this test
// process runs on the bare host, which has no access to that resolver, so it
// reads the IP directly instead). Kept local to this test file rather than
// added to the production driver, which has no use for it.
func containerIPAddress(ctx context.Context, t *testing.T, containerName, network string) string {
	t.Helper()
	// `index` (not dotted field access) because a docker-network name may
	// contain '-', which Go's text/template parser rejects mid-identifier.
	format := fmt.Sprintf(`{{(index .NetworkSettings.Networks %q).IPAddress}}`, network)
	out, err := exec.CommandContext(ctx, "docker", "inspect", "-f", format, containerName).CombinedOutput()
	if err != nil {
		t.Fatalf("docker inspect %s: %v: %s", containerName, err, out)
	}
	ip := strings.TrimSpace(string(out))
	if ip == "" {
		t.Fatalf("docker inspect %s: empty IP on network %s", containerName, network)
	}
	return ip
}

// TestBedrockTunnelEndToEnd is documented in this file's package doc comment.
func TestBedrockTunnelEndToEnd(t *testing.T) {
	if os.Getenv("MCD_E2E_DOCKER") == "" {
		t.Skip("MCD_E2E_DOCKER not set; skipping Bedrock e2e (needs a Docker daemon)")
	}
	relayAddr := env(t, "MCD_BEDROCK_E2E_RELAY_ADDR")
	caFile := env(t, "MCD_BEDROCK_E2E_CA_FILE")
	image := env(t, "MCD_E2E_STUB_GEYSER_IMAGE")

	caPEM, err := os.ReadFile(caFile)
	if err != nil {
		t.Fatalf("read CA file %s: %v", caFile, err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
	defer cancel()

	// A dedicated user-defined network, like the `mcsd-servers` network
	// compose.yaml puts the MC containers on for container-name DNS
	// (docs/dev/DEPLOYMENT.md Section 7): the default bridge has none.
	networkName := "mcsd-bedrock-e2e-" + newServerID(t)
	if out, err := exec.CommandContext(ctx, "docker", "network", "create", networkName).CombinedOutput(); err != nil {
		t.Fatalf("docker network create %s: %v: %s", networkName, err, out)
	}
	t.Cleanup(func() {
		cleanupCtx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		_ = exec.CommandContext(cleanupCtx, "docker", "network", "rm", networkName).Run()
	})

	docker, err := containerdriver.NewEngineClient("")
	if err != nil {
		t.Fatalf("docker engine client: %v", err)
	}

	// Started through the Driver, the Worker's own create path, so the fake
	// Geyser runs in a container hardened exactly like a server's: run-as user,
	// no capabilities, no-new-privileges, the task limit, a read-only root and a
	// tmpfs /tmp, attached to the configured network. The
	// Driver's `java ...` command reaches the image's ENTRYPOINT as arguments,
	// which stub-geyser ignores. The worker-id prefix lets the e2e reaper reclaim
	// a container a killed run leaves behind.
	serverID := newServerID(t)
	containerName := "mcsd-" + serverID
	driver := containerdriver.New(
		docker,
		containerdriver.NewImageSelector(map[int]string{stubJavaMajor: image}),
		func(context.Context, execution.InstanceSpec, string) (execution.ServerControl, error) {
			return nil, errNoRCON
		},
		containerdriver.Options{
			WorkerID:    e2eWorkerIDPrefix + "bedrock-" + serverID,
			StopTimeout: 5 * time.Second,
			Network:     networkName,
		},
	)
	// The driver publishes the game port it reads from server.properties; a free
	// one keeps it off any other server's.
	scratchDir := t.TempDir()
	seedWorkingSet(t, scratchDir, serverID, map[string]string{
		"server.properties": "server-port=" + freePort(t) + "\n",
	})
	inst, err := driver.Start(ctx, execution.InstanceSpec{
		ServerID:         serverID,
		WorkingDir:       filepath.Join(scratchDir, serverID),
		MinecraftVersion: stubMCVersion,
		JarRelpath:       "server.jar",
		WorkingSetLock:   execution.NewWorkingSetLock(),
	})
	if err != nil {
		t.Fatalf("driver start: %v", err)
	}
	t.Cleanup(func() {
		cleanupCtx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		_ = inst.Stop(cleanupCtx, false)
		if info, err := docker.Inspect(cleanupCtx, containerName); err == nil {
			_ = docker.Remove(cleanupCtx, info.ID)
		}
	})
	assertHardenedContainer(ctx, t, containerName)

	containerIP := containerIPAddress(ctx, t, containerName, networkName)

	logger := slog.New(slog.NewTextHandler(os.Stderr, nil))
	mgrCtx, mgrCancel := context.WithCancel(context.Background())
	defer mgrCancel()
	// gameHost returns the discovered container IP regardless of the requested
	// server id: this harness opens exactly one tunnel.
	m := bedrocktunnel.New(mgrCtx, "0.0.0.0", func(string) string { return containerIP }, logger)

	bedrockPort := bedrockE2EPort(t)
	spec := bedrocktunnel.Spec{
		ServerID:      bedrockE2EServerID,
		RelayEndpoint: relayAddr,
		BedrockPort:   bedrockPort,
		Token:         bedrockE2EToken,
		CAPEM:         string(caPEM),
	}
	if err := m.Open(spec); err != nil {
		t.Fatalf("Open: %v", err)
	}

	relayPublicAddr := fmt.Sprintf("127.0.0.1:%d", bedrockPort)

	// 1. A scripted client's datagram reaches the container and the reply
	// returns through the same flow. The tunnel dial/handshake/bind chain is
	// asynchronous (Manager.Open only registers it), so this also doubles as
	// the "tunnel is up" readiness poll.
	var firstReply int64
	pollUntil(t, 30*time.Second, "initial ping round trip", func() bool {
		got, err := pingRelay(relayPublicAddr, 111)
		if err != nil {
			return false
		}
		firstReply = got
		return true
	})
	if firstReply != 111 {
		t.Fatalf("pong ping-time = %d, want 111 (echoed from the ping)", firstReply)
	}

	// 2. Two concurrent clients demux correctly: each sends a distinct ping
	// time and must get back exactly its own value, never the other's.
	var wg sync.WaitGroup
	results := make([]int64, 2)
	errs := make([]error, 2)
	pingTimes := []int64{222, 333}
	for i := range 2 {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			results[i], errs[i] = pingRelay(relayPublicAddr, pingTimes[i])
		}(i)
	}
	wg.Wait()
	for i := range 2 {
		if errs[i] != nil {
			t.Fatalf("concurrent client %d: %v", i, errs[i])
		}
		if results[i] != pingTimes[i] {
			t.Fatalf("concurrent client %d: pong ping-time = %d, want %d (its own value, not the other client's)", i, results[i], pingTimes[i])
		}
	}

	// 3. NetherNet signaling rides the tunnel to the container's TCP port. The
	// status request returns the stub's answer, which received this client's
	// address in X-Forwarded-For.
	status, body, forwardedFor, err := signalingRequest(http.MethodGet, "http://"+relayPublicAddr+"/v1/join")
	if err != nil {
		t.Fatalf("GET /v1/join: %v", err)
	}
	if status != http.StatusOK || body != `{"stub":"geyser"}` {
		t.Fatalf("GET /v1/join = %d %q, want 200 with the stub's status", status, body)
	}
	if forwardedFor != "127.0.0.1" {
		t.Fatalf("stub received X-Forwarded-For %q, want the caller's address 127.0.0.1", forwardedFor)
	}
	// The join answer names the relay's public address on the public port, and
	// not the container's own candidate.
	status, body, _, err = signalingRequest(http.MethodPost, "http://"+relayPublicAddr+"/v1/join/12345")
	if err != nil {
		t.Fatalf("POST /v1/join/12345: %v", err)
	}
	wantCandidate := fmt.Sprintf("a=candidate:80000000 1 UDP 1694498815 %s %d typ srflx raddr 0.0.0.0 rport 0\r\n", bedrockE2EPublicAddr, bedrockPort)
	if status != http.StatusOK || !strings.Contains(body, wantCandidate) || strings.Contains(body, "typ host") {
		t.Fatalf("POST /v1/join/12345 = %d %q, want 200 naming only %q", status, body, wantCandidate)
	}

	// 4. Tunnel teardown on server stop unbinds the relay's public port.
	// Close is what the worker's OpenBedrockTunnel/CloseBedrockTunnel command
	// handler calls on a server stop (worker/internal/application/instancemanager);
	// driven directly here since this suite's job is the tunnel/data-path
	// behavior, not that command-dispatch wiring (already unit-tested in
	// instancemanager/bedrocktunnel_test.go).
	m.Close(bedrockE2EServerID)
	pollUntil(t, 10*time.Second, "relay port unbind", func() bool {
		l, err := net.ListenPacket("udp", relayPublicAddr)
		if err != nil {
			return false
		}
		_ = l.Close()
		tl, err := net.Listen("tcp", relayPublicAddr)
		if err != nil {
			return false
		}
		_ = tl.Close()
		return true
	})
}
