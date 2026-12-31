package bedrock

import (
	"crypto/tls"
	"log/slog"
	"os"
	"sync"
	"time"
)

// SignalingCert is the certificate the relay serves NetherNet signaling with
// over HTTPS (docs/app/BEDROCK_TUNNEL.md Section 5.1), read from a certificate
// file and a key file. A handshake loads the files again once the modification
// time of either one has changed, so a renewal copied in is served without a
// restart. Files that do not load leave the last good certificate in use, and
// are tried again at each handshake until they load, so a fix that changes no
// modification time, such as a chmod, is picked up too; the error is logged
// once per change of the files. One SignalingCert serves every tunnel. Safe
// for concurrent use.
type SignalingCert struct {
	certFile, keyFile string
	logger            *slog.Logger

	mu   sync.Mutex
	cert *tls.Certificate
	// certMod and keyMod are the modification times of the files last
	// tried, loaded or not; the zero time for a file that could not be
	// read.
	certMod, keyMod time.Time
	// failed is whether the files last tried did not load.
	failed bool
}

// LoadSignalingCert loads the certificate and key at once. A file that is
// missing, does not parse, or a key that does not match the certificate fails
// here, so the relay stops at start.
func LoadSignalingCert(certFile, keyFile string, logger *slog.Logger) (*SignalingCert, error) {
	c := &SignalingCert{certFile: certFile, keyFile: keyFile, logger: logger}
	c.certMod, c.keyMod = c.modTimes()
	cert, err := tls.LoadX509KeyPair(certFile, keyFile)
	if err != nil {
		return nil, err
	}
	c.cert = &cert
	c.logLoaded()
	return c, nil
}

// TLSConfig returns the server configuration for the signaling port. It
// offers no ALPN protocol, so every HTTPS request is HTTP/1.1, and it accepts
// TLS 1.2 and later.
func (c *SignalingCert) TLSConfig() *tls.Config {
	return &tls.Config{GetCertificate: c.getCertificate, MinVersion: tls.VersionTLS12}
}

func (c *SignalingCert) getCertificate(*tls.ClientHelloInfo) (*tls.Certificate, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	certMod, keyMod := c.modTimes()
	changed := !certMod.Equal(c.certMod) || !keyMod.Equal(c.keyMod)
	if !changed && !c.failed {
		return c.cert, nil
	}
	c.certMod, c.keyMod = certMod, keyMod
	cert, err := tls.LoadX509KeyPair(c.certFile, c.keyFile)
	if err != nil {
		if changed {
			c.logger.Error("bedrock: cannot load the changed signaling certificate; keeping the last one",
				"cert_file", c.certFile, "error", err)
		}
		c.failed = true
		return c.cert, nil
	}
	c.failed = false
	c.cert = &cert
	c.logLoaded()
	return c.cert, nil
}

// modTimes returns the modification time of each file, or the zero time for
// one that cannot be read.
func (c *SignalingCert) modTimes() (certMod, keyMod time.Time) {
	if st, err := os.Stat(c.certFile); err == nil {
		certMod = st.ModTime()
	}
	if st, err := os.Stat(c.keyFile); err == nil {
		keyMod = st.ModTime()
	}
	return certMod, keyMod
}

func (c *SignalingCert) logLoaded() {
	leaf := c.cert.Leaf
	c.logger.Info("bedrock signaling certificate loaded", "cert_file", c.certFile,
		"names", leaf.DNSNames, "not_after", leaf.NotAfter.UTC().Format(time.RFC3339))
}
