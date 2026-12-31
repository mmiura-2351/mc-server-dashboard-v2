// Command stub-geyser stands in for Geyser inside a Minecraft server
// container, for the Bedrock relay e2e.
// On 19132/udp it answers only RakNet's Unconnected Ping (0x01) with an
// Unconnected Pong (0x1c), echoing back the ping's time field -- enough to
// prove datagrams reach the container and a reply routes back through the same
// flow. On 19132/tcp it answers NetherNet's two join requests: GET /v1/join
// with a fixed status, and POST /v1/join/<id> with a fixed SDP answer that
// holds a private host candidate, and it returns the X-Forwarded-For it
// received in X-Stub-Forwarded-For. All of this without booting a real Geyser
// (a Modrinth/GeyserMC download would make CI flaky).
// See docs/app/BEDROCK.md and worker/test/e2e/bedrock_e2e_test.go,
// which drives the real bedrocktunnel.Manager and a real container running
// this image against the real relay listener.
//
// RakNet offline-message framing (minecraft.wiki/w/RakNet):
//
//	Unconnected Ping (client -> server): 1 (id) + 8 (time) + 16 (magic) + 8 (client GUID)
//	Unconnected Pong (server -> client): 1 (id) + 8 (time, echoed) + 8 (server GUID) + 16 (magic) + 2 (string length) + N (server id string)
package main

import (
	"encoding/binary"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"
)

const (
	idUnconnectedPing = 0x01
	idUnconnectedPong = 0x1c
	pingLen           = 1 + 8 + 16 + 8 // id + time + magic + client guid
	geyserPort        = 19132
	serverGUID        = int64(0x1122334455667788)
)

// joinStatus and joinAnswer are the stub's fixed signaling answers. The
// answer's one candidate is a private address the relay must replace.
const (
	joinStatus = `{"stub":"geyser"}`
	joinAnswer = "v=0\r\n" +
		"o=- 1 2 IN IP4 127.0.0.1\r\n" +
		"s=-\r\n" +
		"t=0 0\r\n" +
		"m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n" +
		"c=IN IP4 0.0.0.0\r\n" +
		"a=candidate:1 1 UDP 2122260223 172.31.0.5 19132 typ host\r\n" +
		"a=mid:0\r\n"
)

// raknetMagic is RakNet's fixed offline-message magic sequence.
var raknetMagic = [16]byte{0x00, 0xff, 0xff, 0x00, 0xfe, 0xfe, 0xfe, 0xfe, 0xfd, 0xfd, 0xfd, 0xfd, 0x12, 0x34, 0x56, 0x78}

// serveJoin answers NetherNet's two join requests, and echoes the
// X-Forwarded-For header it received.
func serveJoin(w http.ResponseWriter, r *http.Request) {
	_, _ = io.Copy(io.Discard, r.Body)
	w.Header().Set("X-Stub-Forwarded-For", r.Header.Get("X-Forwarded-For"))
	switch {
	case r.Method == http.MethodGet && r.URL.Path == "/v1/join":
		_, _ = io.WriteString(w, joinStatus)
	case r.Method == http.MethodPost && strings.HasPrefix(r.URL.Path, "/v1/join/"):
		_, _ = io.WriteString(w, joinAnswer)
	default:
		http.NotFound(w, r)
	}
}

func main() {
	conn, err := net.ListenUDP("udp", &net.UDPAddr{Port: geyserPort})
	if err != nil {
		log.Fatalf("stub-geyser: listen :%d: %v", geyserPort, err)
	}
	defer func() { _ = conn.Close() }()
	log.Printf("stub-geyser: listening on :%d/udp", geyserPort)

	tcpLn, err := net.Listen("tcp", fmt.Sprintf(":%d", geyserPort))
	if err != nil {
		log.Fatalf("stub-geyser: listen :%d/tcp: %v", geyserPort, err)
	}
	signaling := &http.Server{Handler: http.HandlerFunc(serveJoin), ReadHeaderTimeout: 10 * time.Second}
	go func() { _ = signaling.Serve(tcpLn) }()
	log.Printf("stub-geyser: listening on :%d/tcp", geyserPort)

	// Close the socket and exit with status 0 on `docker stop`'s SIGTERM. Without
	// this the Go runtime ends the process too, with a non-zero status.
	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGTERM)
	go func() {
		<-sigCh
		_ = conn.Close()
		os.Exit(0)
	}()

	buf := make([]byte, 2048)
	for {
		n, addr, err := conn.ReadFromUDP(buf)
		if err != nil {
			return // closed (SIGTERM) or a fatal socket error either way.
		}
		if n < pingLen || buf[0] != idUnconnectedPing {
			continue // not an Unconnected Ping: ignore, matching RakNet's silent drop of junk.
		}
		pingTime := buf[1:9]

		reply := make([]byte, 0, 1+8+8+16+2)
		reply = append(reply, idUnconnectedPong)
		reply = append(reply, pingTime...)
		var guidBuf [8]byte
		binary.BigEndian.PutUint64(guidBuf[:], uint64(serverGUID))
		reply = append(reply, guidBuf[:]...)
		reply = append(reply, raknetMagic[:]...)
		motd := []byte("mcsd-stub-geyser")
		var lenBuf [2]byte
		binary.BigEndian.PutUint16(lenBuf[:], uint16(len(motd)))
		reply = append(reply, lenBuf[:]...)
		reply = append(reply, motd...)

		if _, err := conn.WriteToUDP(reply, addr); err != nil {
			log.Printf("stub-geyser: write to %s: %v", addr, err)
		}
	}
}
