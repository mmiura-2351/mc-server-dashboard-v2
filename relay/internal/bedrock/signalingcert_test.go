package bedrock

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"errors"
	"fmt"
	"math/big"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/ipcaps"
)

// signalingName is the name players reach the relay at in these tests: the
// relay's base domain.
const signalingName = "relay.test"

// writeSignalingCert writes a certificate for signalingName with serial, and
// its key, to certFile and keyFile, and returns the certificate. It is its own
// issuer, so a client that trusts it verifies the name against it.
func writeSignalingCert(t *testing.T, certFile, keyFile string, serial int64) *x509.Certificate {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(serial),
		Subject:      pkix.Name{CommonName: signalingName},
		DNSNames:     []string{signalingName},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(time.Hour),
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(certFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(keyFile, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: keyDER}), 0o600); err != nil {
		t.Fatal(err)
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	return cert
}

// loadSignalingCert writes a certificate with serial 1 and loads it as the
// relay does at start. It returns the files and the certificate written.
func loadSignalingCert(t *testing.T) (certFile, keyFile string, issued *x509.Certificate, cert *SignalingCert) {
	t.Helper()
	dir := t.TempDir()
	certFile, keyFile = filepath.Join(dir, "signaling-cert.pem"), filepath.Join(dir, "signaling-key.pem")
	issued = writeSignalingCert(t, certFile, keyFile, 1)
	cert, err := LoadSignalingCert(certFile, keyFile, testLogger())
	if err != nil {
		t.Fatalf("LoadSignalingCert: %v", err)
	}
	return certFile, keyFile, issued, cert
}

func TestSignalingServesHTTPSAndHTTPOnOnePort(t *testing.T) {
	_, _, issued, cert := loadSignalingCert(t)
	_, port, _ := runSignalingTunnel(t, ipcaps.NewIPCaps(0, 0, 0, nil, nil), noPublicAddrs(), cert.TLSConfig(), fakeGeyser)

	// The client trusts the certificate's issuer, and the name resolves to
	// the relay under test.
	roots := x509.NewCertPool()
	roots.AddCert(issued)
	client := &http.Client{Timeout: starvationBudget, Transport: &http.Transport{
		DisableKeepAlives: true,
		TLSClientConfig:   &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12},
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, fmt.Sprintf("127.0.0.1:%d", port))
		},
	}}

	for _, scheme := range []string{"https", "http"} {
		resp, err := client.Get(fmt.Sprintf("%s://%s:%d/v1/join", scheme, signalingName, port))
		if err != nil {
			t.Fatalf("GET over %s: %v", scheme, err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Errorf("GET over %s: status = %d, want 200", scheme, resp.StatusCode)
		}
	}
}

// presentedSerial makes a fresh handshake with the relay's signaling port
// and returns the serial of the certificate it presents.
func presentedSerial(t *testing.T, port int) int64 {
	t.Helper()
	conn, err := tls.DialWithDialer(&net.Dialer{Timeout: starvationBudget}, "tcp", fmt.Sprintf("127.0.0.1:%d", port),
		&tls.Config{ServerName: signalingName, InsecureSkipVerify: true}) //nolint:gosec // the serial is the subject here
	if err != nil {
		t.Fatalf("handshake: %v", err)
	}
	defer func() { _ = conn.Close() }()
	return conn.ConnectionState().PeerCertificates[0].SerialNumber.Int64()
}

// renewSignalingCert writes a certificate with serial beside the files, its
// key with keyMode, and renames both over the files, later than the first.
func renewSignalingCert(t *testing.T, certFile, keyFile string, serial int64, keyMode os.FileMode) {
	t.Helper()
	old, err := os.Stat(certFile)
	if err != nil {
		t.Fatal(err)
	}
	later := old.ModTime().Add(time.Second)
	newCert, newKey := certFile+".new", keyFile+".new"
	writeSignalingCert(t, newCert, newKey, serial)
	if err := os.Chmod(newKey, keyMode); err != nil {
		t.Fatal(err)
	}
	for _, pair := range [][2]string{{newKey, keyFile}, {newCert, certFile}} {
		if err := os.Chtimes(pair[0], later, later); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(pair[0], pair[1]); err != nil {
			t.Fatal(err)
		}
	}
}

func TestSignalingServesARenewedCertificateWithoutRestart(t *testing.T) {
	certFile, keyFile, _, cert := loadSignalingCert(t)
	base, port, streams := runSignalingTunnel(t, ipcaps.NewIPCaps(0, 0, 0, nil, nil), noPublicAddrs(), cert.TLSConfig(), fakeGeyser)
	if got := presentedSerial(t, port); got != 1 {
		t.Fatalf("serial before the renewal = %d, want 1", got)
	}

	renewSignalingCert(t, certFile, keyFile, 2, 0o600)

	if got := presentedSerial(t, port); got != 2 {
		t.Errorf("serial after the renewal = %d, want 2", got)
	}
	// The same tunnel still passes requests on.
	resp, err := signalingClient.Get(base + "/v1/join")
	if err != nil {
		t.Fatalf("GET /v1/join: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || streams.opened.Load() != 1 {
		t.Errorf("after the renewal: status %d with %d streams, want 200 with 1", resp.StatusCode, streams.opened.Load())
	}
}

func TestSignalingLoadsARenewalOnceItsKeyIsReadable(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root reads through any mode bits")
	}
	certFile, keyFile, _, cert := loadSignalingCert(t)
	_, port, _ := runSignalingTunnel(t, ipcaps.NewIPCaps(0, 0, 0, nil, nil), noPublicAddrs(), cert.TLSConfig(), fakeGeyser)

	// A renewal whose key the relay cannot read keeps the first certificate.
	renewSignalingCert(t, certFile, keyFile, 2, 0)
	if got := presentedSerial(t, port); got != 1 {
		t.Fatalf("serial with an unreadable key = %d, want 1", got)
	}

	// A permission fix changes no modification time.
	if err := os.Chmod(keyFile, 0o600); err != nil {
		t.Fatal(err)
	}
	if got := presentedSerial(t, port); got != 2 {
		t.Errorf("serial once the key is readable = %d, want 2", got)
	}
}

// countingConn counts the bytes the relay sends.
type countingConn struct {
	net.Conn
	read int
}

func (c *countingConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	c.read += n
	return n, err
}

func TestSignalingClosesTLSWithoutCertificate(t *testing.T) {
	base, port, streams := runSignalingTunnel(t, ipcaps.NewIPCaps(0, 0, 0, nil, nil), noPublicAddrs(), nil, fakeGeyser)

	raw, err := net.Dial("tcp", fmt.Sprintf("127.0.0.1:%d", port))
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer func() { _ = raw.Close() }()
	_ = raw.SetDeadline(time.Now().Add(starvationBudget))
	conn := &countingConn{Conn: raw}
	err = tls.Client(conn, &tls.Config{ServerName: signalingName, InsecureSkipVerify: true}).Handshake() //nolint:gosec // no certificate is expected
	if err == nil {
		t.Fatal("TLS handshake succeeded without a certificate")
	}
	if conn.read != 0 {
		t.Errorf("the relay answered the TLS hello with %d bytes, want it closed unanswered", conn.read)
	}
	var ne net.Error
	if errors.As(err, &ne) && ne.Timeout() {
		t.Fatalf("the TLS hello was left open: %v", err)
	}

	// Plain HTTP is served as before.
	resp, err := signalingClient.Get(base + "/v1/join")
	if err != nil {
		t.Fatalf("GET /v1/join: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || streams.opened.Load() != 1 {
		t.Errorf("plain HTTP: status %d with %d streams, want 200 with 1", resp.StatusCode, streams.opened.Load())
	}
}
