package main

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"log/slog"
	"math/big"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/config"
)

// writeSelfSignedCertKey writes a fresh self-signed cert/key PEM pair into dir
// and returns their paths. The pair is a valid tls.LoadX509KeyPair input so the
// mTLS client-cert branch under test loads real material, not a stub. The
// certificate names 127.0.0.1, so a loopback TLS server can present it.
func writeSelfSignedCertKey(t *testing.T, dir string) (certPath, keyPath string) {
	t.Helper()

	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatalf("generate key: %v", err)
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1),
		Subject:      pkix.Name{CommonName: "test"},
		IPAddresses:  []net.IP{net.IPv4(127, 0, 0, 1)},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(time.Hour),
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatalf("create certificate: %v", err)
	}
	keyDER, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		t.Fatalf("marshal key: %v", err)
	}

	certPath = filepath.Join(dir, "cert.pem")
	keyPath = filepath.Join(dir, "key.pem")
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER})
	if err := os.WriteFile(certPath, certPEM, 0o600); err != nil {
		t.Fatalf("write cert: %v", err)
	}
	if err := os.WriteFile(keyPath, keyPEM, 0o600); err != nil {
		t.Fatalf("write key: %v", err)
	}
	return certPath, keyPath
}

// TestBuildTLSConfigWithoutClientPair pins the control-channel TLS assembly with
// only a CA bundle: RootCAs is populated, TLS 1.3 is floored, and no client
// certificate is loaded (the mTLS branch stays inactive).
func TestBuildTLSConfigWithoutClientPair(t *testing.T) {
	dir := t.TempDir()
	caPath, _ := writeSelfSignedCertKey(t, dir)

	cfg, err := buildTLSConfig(config.TLSConfig{CAFile: caPath})
	if err != nil {
		t.Fatalf("buildTLSConfig() error = %v, want nil", err)
	}
	if cfg.RootCAs == nil {
		t.Error("buildTLSConfig() RootCAs = nil, want the CA pool populated")
	}
	if cfg.MinVersion != tls.VersionTLS13 {
		t.Errorf("buildTLSConfig() MinVersion = %x, want %x", cfg.MinVersion, tls.VersionTLS13)
	}
	if len(cfg.Certificates) != 0 {
		t.Errorf("buildTLSConfig() Certificates = %d, want 0 (no mTLS pair configured)", len(cfg.Certificates))
	}
}

// TestBuildTLSConfigWithClientPair pins the mTLS branch: when both
// client_cert_file and client_key_file are set, the loaded client certificate
// is attached to the config.
func TestBuildTLSConfigWithClientPair(t *testing.T) {
	dir := t.TempDir()
	caPath, _ := writeSelfSignedCertKey(t, dir)
	clientCert, clientKey := writeSelfSignedCertKey(t, mkdir(t, dir, "client"))

	cfg, err := buildTLSConfig(config.TLSConfig{
		CAFile:         caPath,
		ClientCertFile: clientCert,
		ClientKeyFile:  clientKey,
	})
	if err != nil {
		t.Fatalf("buildTLSConfig() error = %v, want nil", err)
	}
	if len(cfg.Certificates) != 1 {
		t.Errorf("buildTLSConfig() Certificates = %d, want 1 (mTLS client cert loaded)", len(cfg.Certificates))
	}
}

// TestBuildTLSConfigHalfClientPairIsRejected: a
// half-configured mTLS client pair (only one of client_cert_file /
// client_key_file) is a fatal config-validation error, so buildTLSConfig
// never sees one. The full both-direction / accept-side coverage lives in the
// config package's validator tests; this pins that main's Load path rejects it
// and names the missing half.
func TestBuildTLSConfigHalfClientPairIsRejected(t *testing.T) {
	env := map[string]string{
		"MCD_WORKER_API_GRPC_ENDPOINT":        "api:50051",
		"MCD_WORKER_API_CREDENTIAL":           "secret",
		"MCD_WORKER_API_TLS_CA_FILE":          "/etc/ssl/ca.pem",
		"MCD_WORKER_API_TLS_CLIENT_CERT_FILE": "/etc/ssl/client.pem",
		"MCD_WORKER_WORKER_SCRATCH_DIR":       t.TempDir(),
		"MCD_WORKER_WORKER_DRIVERS":           "container",
		"MCD_WORKER_DRIVER_CONTAINER_IMAGES":  "21=eclipse-temurin:21-jre",
	}

	_, err := config.Load("", func(k string) string { return env[k] })
	if err == nil {
		t.Fatal("config.Load() with a half mTLS client pair: want error, got nil")
	}
	if !strings.Contains(err.Error(), "client_key_file") {
		t.Errorf("error %q does not name the missing client_key_file", err.Error())
	}
}

// TestBuildTLSConfigCAErrors pins the CA read-failure and no-usable-certs paths.
func TestBuildTLSConfigCAErrors(t *testing.T) {
	dir := t.TempDir()
	missing := filepath.Join(dir, "missing.pem")
	emptyBundle := filepath.Join(dir, "empty.pem")
	if err := os.WriteFile(emptyBundle, []byte("not a pem"), 0o600); err != nil {
		t.Fatalf("write empty bundle: %v", err)
	}

	tests := []struct {
		name string
		tls  config.TLSConfig
	}{
		{name: "unreadable CA file", tls: config.TLSConfig{CAFile: missing}},
		{name: "CA file with no usable certs", tls: config.TLSConfig{CAFile: emptyBundle}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := buildTLSConfig(tc.tls); err == nil {
				t.Fatal("buildTLSConfig() error = nil, want a CA error")
			}
		})
	}
}

// TestBuildTLSConfigClientLoadFailure pins the mTLS load-failure path: both
// client paths set but pointing at unloadable material.
func TestBuildTLSConfigClientLoadFailure(t *testing.T) {
	dir := t.TempDir()
	caPath, _ := writeSelfSignedCertKey(t, dir)
	missing := filepath.Join(dir, "nope")

	if _, err := buildTLSConfig(config.TLSConfig{
		CAFile:         caPath,
		ClientCertFile: missing,
		ClientKeyFile:  missing,
	}); err == nil {
		t.Fatal("buildTLSConfig() error = nil, want an mTLS load error")
	}
}

// TestBuildTransferClient pins the data-plane HTTP client's TLS settings: with
// no CA file the transport sets no TLS config, so the transfer URL's scheme
// decides; a CA file yields a TLS config, and a CA error propagates.
func TestBuildTransferClient(t *testing.T) {
	dir := t.TempDir()
	caPath, _ := writeSelfSignedCertKey(t, dir)
	missing := filepath.Join(dir, "missing.pem")

	t.Run("insecure client leaves TLS unset", func(t *testing.T) {
		c, err := buildTransferClient(config.APIConfig{TLS: config.TLSConfig{Insecure: true}})
		if err != nil {
			t.Fatalf("buildTransferClient() error = %v, want nil", err)
		}
		if tr := c.Transport.(*http.Transport); tr.TLSClientConfig != nil {
			t.Error("buildTransferClient() TLSClientConfig set, want nil for a plaintext client")
		}
	})

	t.Run("CA file yields a TLS transport", func(t *testing.T) {
		c, err := buildTransferClient(config.APIConfig{TLS: config.TLSConfig{CAFile: caPath}})
		if err != nil {
			t.Fatalf("buildTransferClient() error = %v, want nil", err)
		}
		if tr := c.Transport.(*http.Transport); tr.TLSClientConfig == nil {
			t.Error("buildTransferClient() TLSClientConfig = nil, want a TLS config")
		}
	})

	t.Run("CA error propagates", func(t *testing.T) {
		if _, err := buildTransferClient(config.APIConfig{TLS: config.TLSConfig{CAFile: missing}}); err == nil {
			t.Fatal("buildTransferClient() error = nil, want a CA read error")
		}
	})
}

// TestDialGate pins the worker control-plane dial's CA-file/insecure gate
// (CONFIGURATION.md Section 6.1): the insecure dial's warning and the CA read
// error. grpc.NewClient does not connect, so a dial without an error shows only
// that the client was built, not which credentials it uses;
// TestDialVerifiesTheAPIAgainstTheCAFile checks the credentials with a handshake.
func TestDialGate(t *testing.T) {
	dir := t.TempDir()
	caPath, _ := writeSelfSignedCertKey(t, dir)
	missing := filepath.Join(dir, "missing.pem")

	logger := newLogger(config.LogConfig{})

	t.Run("insecure dial with no CA file", func(t *testing.T) {
		var buf bytes.Buffer
		logger := slog.New(slog.NewJSONHandler(&buf, nil))
		if _, err := dial(config.APIConfig{GRPCEndpoint: "127.0.0.1:1", TLS: config.TLSConfig{Insecure: true}}, logger); err != nil {
			t.Fatalf("dial() error = %v, want nil", err)
		}
		// The warning names the posture CONFIGURATION.md gives api.tls.insecure.
		const want = "dialing the API control plane WITHOUT TLS (api.tls.insecure=true); use only for local " +
			"development or on a private network whose only members are first-party services, such as the " +
			"shipped compose stack's; never for a Worker on another host"
		var rec struct{ Level, Msg string }
		if err := json.Unmarshal(buf.Bytes(), &rec); err != nil {
			t.Fatalf("not one json record: %q", buf.String())
		}
		if rec.Level != "WARN" || rec.Msg != want {
			t.Errorf("dial() logged %s %q, want WARN %q", rec.Level, rec.Msg, want)
		}
	})

	t.Run("TLS dial with a valid CA file", func(t *testing.T) {
		if _, err := dial(config.APIConfig{GRPCEndpoint: "127.0.0.1:1", TLS: config.TLSConfig{CAFile: caPath}}, logger); err != nil {
			t.Fatalf("dial() error = %v, want nil", err)
		}
	})

	t.Run("unreadable CA file is a fatal error", func(t *testing.T) {
		if _, err := dial(config.APIConfig{GRPCEndpoint: "127.0.0.1:1", TLS: config.TLSConfig{CAFile: missing}}, logger); err == nil {
			t.Fatal("dial() error = nil, want a CA read error")
		}
	})
}

// TestDialVerifiesTheAPIAgainstTheCAFile pins that a dial with a CA file speaks
// TLS to the API and trusts only a server that CA vouches for. A TLS 1.3 server
// finishes its handshake only once the client has accepted its certificate.
func TestDialVerifiesTheAPIAgainstTheCAFile(t *testing.T) {
	dir := t.TempDir()
	apiCert, apiKey := writeSelfSignedCertKey(t, dir)
	otherCA, _ := writeSelfSignedCertKey(t, mkdir(t, dir, "other"))
	serverCert, err := tls.LoadX509KeyPair(apiCert, apiKey)
	if err != nil {
		t.Fatalf("load the API's cert/key: %v", err)
	}

	tests := []struct {
		name          string
		caFile        string
		wantHandshake bool
	}{
		{name: "the API's CA", caFile: apiCert, wantHandshake: true},
		{name: "another CA", caFile: otherCA, wantHandshake: false},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			ln, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			defer func() { _ = ln.Close() }()
			handshake := make(chan error, 1)
			go func() {
				c, err := ln.Accept()
				if err != nil {
					handshake <- err
					return
				}
				defer func() { _ = c.Close() }()
				_ = c.SetDeadline(time.Now().Add(5 * time.Second))
				handshake <- tls.Server(c, &tls.Config{
					Certificates: []tls.Certificate{serverCert},
					MinVersion:   tls.VersionTLS13,
					NextProtos:   []string{"h2"},
				}).Handshake()
			}()

			connect, err := dial(config.APIConfig{GRPCEndpoint: ln.Addr().String(), TLS: config.TLSConfig{CAFile: tc.caFile}},
				newLogger(config.LogConfig{}))
			if err != nil {
				t.Fatalf("dial() error = %v, want nil", err)
			}
			conn, err := connect()
			if err != nil {
				t.Fatalf("connect() error = %v, want nil", err)
			}
			defer func() { _ = conn.Close() }()
			conn.Connect()

			if err := <-handshake; (err == nil) != tc.wantHandshake {
				t.Fatalf("server handshake error = %v, want success %v", err, tc.wantHandshake)
			}
		})
	}
}

// mkdir makes a subdirectory under parent and returns its path, so a second
// cert/key pair can be written without colliding with the first pair's names.
func mkdir(t *testing.T, parent, name string) string {
	t.Helper()
	p := filepath.Join(parent, name)
	if err := os.Mkdir(p, 0o700); err != nil {
		t.Fatalf("mkdir %q: %v", p, err)
	}
	return p
}
