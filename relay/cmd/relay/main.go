// Command relay is the entry point (the edge / wiring layer) of the game
// ingress relay. It loads configuration, dials the API's RelayService, binds
// the public game listener and the TLS tunnel listener, and runs them until
// SIGINT/SIGTERM triggers a clean shutdown (docs/app/RELAY.md Sections 2–7, 13;
// CONFIGURATION.md Section 1 keeps config reading at the edge).
package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/grpclog"
	"google.golang.org/grpc/keepalive"

	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/adapters/apiclient"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/adapters/config"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/bedrock"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/game"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/ipcaps"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/metrics"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/relaysvc"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/session"
	"github.com/mmiura-2351/mc-server-dashboard-v2/relay/internal/tunnel"
)

// firstFailure records the first non-nil error from a Serve goroutine
// (sync.Once-guarded so concurrent failures do not race).
type firstFailure struct {
	once sync.Once
	err  error
}

func (f *firstFailure) set(err error) {
	f.once.Do(func() { f.err = err })
}

func (f *firstFailure) get() error {
	return f.err
}

// tokenTTL is the single-use tunnel token lifetime. The API mints tokens with a
// 10 s TTL (RELAY.md Section 4); the relay's table tracks the same window so a
// late dial-back finds no waiter.
const tokenTTL = 10 * time.Second

// drainTimeout bounds how long the shutdown sequence waits for in-flight
// handlers to finish their TEARDOWN before the reporter is stopped. It is not
// a window for sessions to end by themselves: the shutdown signal ends every
// established session at once, and each records its End on the way out. The
// slowest bounded handlers take 15 s and hold no session: a Java login that
// has not spliced (game.preRouteDeadline + game.disconnectWriteTimeout) and a
// Bedrock dial-out still in its handshake (hello read, rejecting ack write and
// peer-close wait, each one bedrock.handshakeDeadline). The handlers that hold
// a session finish sooner: closing a spliced TLS connection waits at most the
// 5 s write deadline crypto/tls's Conn.Close sets on its close_notify alert,
// and a Bedrock tunnel's teardown does no network waiting. 20 s is that 15 s
// plus margin. A session whose handler does outlive it loses its End and is
// healed by the next Register's active_session_ids instead (RELAY.md Sections
// 6 and 10).
//
// compose.yaml's stop_grace_period on the relay service is sized from this
// constant plus session.DefaultShutdownTimeout; change them together.
const drainTimeout = 20 * time.Second

// version is the relay build string logged at startup. Overridden at build
// time via -ldflags "-X main.version=<tag>" (see relay/Dockerfile).
var version = "0.0.0-dev"

// configPathEnv names the env var pointing at the TOML config file (optional).
const configPathEnv = "MCD_RELAY_CONFIG"

func main() {
	cfg, err := config.Load(os.Getenv(configPathEnv), os.Getenv)
	if err != nil {
		// No log.format is loaded yet, so the error is a text record, escaped
		// like any other.
		newLogger(config.LogConfig{Format: "text"}).Error("relay failed", "error", err)
		os.Exit(1)
	}
	logger := newLogger(cfg.Log)
	routeLogs(logger)
	if err := run(context.Background(), cfg, logger); err != nil {
		logger.Error("relay failed", "error", err)
		os.Exit(1)
	}
}

// run wires the relay from its loaded configuration and blocks until shutdown.
// It returns nil on a signal-driven clean shutdown, and an error on a fatal
// wiring/bind failure or a failure-driven listener shutdown (non-transient
// Accept error).
func run(ctx context.Context, cfg config.Config, logger *slog.Logger) error {
	logger.Info("relay configuration loaded", "config", cfg)

	// Dedicated registry (never the client_golang global default) plus the
	// Java-path metric handles, injected into each subsystem below. The HTTP
	// endpoint that exposes them is served later, only when enabled.
	reg := prometheus.NewRegistry()
	m := metrics.New(reg, version)

	// The tunnel CA the relay advertises to Workers (Register → TunnelDial) for
	// verifying the tunnel certificate (RELAY.md Section 5). Three cases keyed on
	// tunnel.tls.advertised_ca_file: unset → the listener cert PEM (self-signed
	// default); "system" → empty (Workers use system roots); a path → that PEM.
	tunnelCAPEM, err := advertisedTunnelCA(cfg.Tunnel.TLS)
	if err != nil {
		return err
	}

	conn, err := dial(cfg.API, logger)
	if err != nil {
		return err
	}
	defer func() { _ = conn.Close() }()

	apiClient := apiclient.New(conn, cfg.API.Credential)
	reporter := session.NewReporter(apiClient, logger, time.Now, m)
	svc := relaysvc.New(apiClient, conn, reporter, cfg.Tunnel.PublicEndpoint, tunnelCAPEM, logger)

	tokens := tunnel.NewTokenTable(tokenTTL, time.Now)
	cache := game.NewStatusCache(time.Duration(cfg.Game.StatusCacheSeconds)*time.Second, int(cfg.Game.StatusCacheMaxEntries), time.Now)
	caps := ipcaps.NewIPCaps(cfg.Game.MaxConnsPerIP, cfg.Game.JoinsPerIPPerSecond, 0, time.Now, logger)
	tunnelCaps := ipcaps.NewIPCaps(cfg.Tunnel.MaxConnsPerIP, 0, 0, time.Now, logger)

	tunnelTLS, err := buildTunnelTLS(cfg.Tunnel.TLS)
	if err != nil {
		return err
	}
	// The optional certificate for NetherNet signaling over HTTPS is loaded
	// only for a Bedrock relay, and before any listener binds: a file that
	// does not load stops the relay here.
	var signalingTLS *tls.Config
	if cfg.Bedrock.Enabled && cfg.Bedrock.SignalingTLS.CertFile != "" {
		cert, err := bedrock.LoadSignalingCert(cfg.Bedrock.SignalingTLS.CertFile, cfg.Bedrock.SignalingTLS.KeyFile, logger)
		if err != nil {
			return fmt.Errorf("load bedrock signaling TLS cert/key: %w", err)
		}
		signalingTLS = cert.TLSConfig()
	}
	tunnelLn, err := tunnel.NewListener(cfg.Tunnel.Listen, tunnelTLS, tokens, tunnelCaps, m, logger)
	if err != nil {
		return fmt.Errorf("bind tunnel listener %q: %w", cfg.Tunnel.Listen, err)
	}
	gameLn, err := game.NewListener(cfg.Game.Listen, svc, tokens, cache, caps, reporter, m, logger)
	if err != nil {
		return fmt.Errorf("bind game listener %q: %w", cfg.Game.Listen, err)
	}

	// The Bedrock tunnel listener is strictly opt-in (cfg.Bedrock.Enabled, default
	// false): a Java-only relay must neither bind nor require the Bedrock UDP
	// ports, so a host-port conflict on them cannot stop the relay and take Java
	// joins down. When enabled, it reuses the TCP tunnel's TLS certificate (same
	// CA the Worker already gets via Register -> OpenBedrockTunnel.tls_ca_pem,
	// docs/app/BEDROCK_TUNNEL.md); only the negotiated ALPN differs, so the two
	// listeners are distinguishable on the wire despite sharing a cert.
	var bedrockLn *bedrock.Listener
	if cfg.Bedrock.Enabled {
		bedrockTLS := tunnelTLS.Clone()
		bedrockTLS.NextProtos = []string{bedrock.ALPN}
		// Pre-auth handshake-window caps on the QUIC listener itself (mirroring
		// tunnelCaps above) -- distinct from the per-tunnel caps below, which govern
		// the public ingress of each bound tunnel: its UDP flows and, from a second
		// instance, its signaling connections.
		bedrockTunnelCaps := ipcaps.NewIPCaps(cfg.Bedrock.TunnelMaxConnsPerIP, 0, 0, time.Now, logger)
		newBedrockIPCaps := func() *ipcaps.IPCaps {
			return ipcaps.NewIPCaps(cfg.Bedrock.MaxFlowsPerIP, cfg.Bedrock.NewFlowsPerIPPerSecond, 0, time.Now, logger)
		}
		// The relay names its public address in each NetherNet join answer by
		// resolving the base domain players reach it at.
		public := bedrock.NewPublicAddrs(svc.BaseDomain, logger)
		bedrockLn, err = bedrock.NewListener(cfg.Bedrock.TunnelListen, bedrockTLS, apiClient, bedrockTunnelCaps, newBedrockIPCaps, public, signalingTLS, reporter, m, logger)
		if err != nil {
			return fmt.Errorf("bind bedrock tunnel listener %q: %w", cfg.Bedrock.TunnelListen, err)
		}
	} else {
		logger.Info("bedrock disabled")
	}

	sigCtx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()

	// Start background eviction for in-memory caches (defense-in-depth
	// against leaked entries).
	tokens.StartSweep(sigCtx)
	cache.StartSweep(sigCtx)

	// The reporter and relaysvc get their own context so their shutdown is
	// sequenced after in-flight handle goroutines drain.
	svcCtx, svcStop := context.WithCancel(ctx)
	defer svcStop()

	// bedrock_tunnel_listen is only logged when the Bedrock listener is bound:
	// nothing listens on it while Bedrock is disabled.
	startArgs := []any{"version", version, "game_listen", cfg.Game.Listen, "tunnel_listen", cfg.Tunnel.Listen}
	if cfg.Bedrock.Enabled {
		startArgs = append(startArgs, "bedrock_tunnel_listen", cfg.Bedrock.TunnelListen)
	}
	logger.Info("relay starting", startArgs...)

	// bedrockDrained is closed once the Bedrock listener has drained its in-flight
	// tunnel handlers, so their teardown session End events are buffered before
	// the reporter is stopped. It is pre-closed when Bedrock is disabled, making
	// the game goroutine's wait below a no-op.
	bedrockDrained := make(chan struct{})

	var fail firstFailure
	var wg sync.WaitGroup
	wg.Add(4)
	go func() { defer wg.Done(); svc.Run(svcCtx) }()
	go func() { defer wg.Done(); reporter.Run(svcCtx) }()
	go func() {
		defer wg.Done()
		if err := tunnelLn.Serve(sigCtx); err != nil {
			logger.Error("tunnel listener stopped", "error", err)
			fail.set(err)
			stop()
		}
	}()
	if bedrockLn != nil {
		wg.Add(1)
		go func() {
			defer wg.Done()
			defer close(bedrockDrained)
			if err := bedrockLn.Serve(sigCtx); err != nil {
				logger.Error("bedrock tunnel listener stopped", "error", err)
				fail.set(err)
				stop()
			}

			// The listener is closed; wait for in-flight tunnel handlers to tear down
			// their flows and flush their promoted sessions' End events before the
			// reporter shuts down, mirroring the Java gameLn.Drain barrier below. Serve
			// returned first, so every handler was counted on the listener's WaitGroup
			// before Drain waits.
			if !bedrockLn.Drain(drainTimeout) {
				logger.Warn("bedrock drain timeout; some sessions may not report End events", "timeout", drainTimeout)
			}
		}()
	} else {
		close(bedrockDrained)
	}
	go func() {
		defer wg.Done()
		if err := gameLn.Serve(sigCtx); err != nil {
			logger.Error("game listener stopped", "error", err)
			fail.set(err)
			stop()
		}

		// The listener is closed and Serve's return has ended every established
		// session; wait for the handlers to finish tearing down so their session
		// End events reach the reporter before it shuts down.
		if !gameLn.Drain(drainTimeout) {
			logger.Warn("drain timeout; some sessions may not report End events", "timeout", drainTimeout)
		}

		// Both listeners must drain before the reporter stops, so the Bedrock
		// listener's teardown End events are buffered too.
		<-bedrockDrained

		// Stop the reporter so it flushes any remaining End events.
		svcStop()
	}()

	// Metrics / health HTTP endpoint (RELAY.md Section 17), served only when
	// enabled. Unlike the game/tunnel binds, a metrics-bind failure is
	// NON-FATAL: observability must never take player ingress down, so it is
	// logged at Error and the relay keeps running without the endpoint.
	if cfg.Metrics.Enabled {
		srv := newMetricsServer(reg, logger)
		ln, lnErr := net.Listen("tcp", cfg.Metrics.Listen)
		if lnErr != nil {
			logger.Error("metrics listener bind failed; continuing without the metrics endpoint", "listen", cfg.Metrics.Listen, "error", lnErr)
		} else {
			logger.Info("metrics endpoint listening", "listen", cfg.Metrics.Listen)
			wg.Add(2)
			go func() {
				defer wg.Done()
				if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
					logger.Error("metrics server stopped", "error", err)
				}
			}()
			go func() {
				defer wg.Done()
				<-sigCtx.Done()
				shutdownCtx, cancel := context.WithTimeout(context.Background(), metricsShutdownTimeout)
				defer cancel()
				_ = srv.Shutdown(shutdownCtx)
			}()
		}
	}

	wg.Wait()
	return fail.get()
}

// metricsShutdownTimeout bounds the metrics HTTP server's graceful shutdown on
// SIGINT/SIGTERM before its connections are forcibly closed.
const metricsShutdownTimeout = 5 * time.Second

// newMetricsServer builds the metrics / health HTTP server over reg. Its own
// lines (accept errors, handler panics) are ERROR records of logger.
func newMetricsServer(reg *prometheus.Registry, logger *slog.Logger) *http.Server {
	return &http.Server{
		Handler: metricsHandler(reg),
		// Bound the header read so an idle/slow client cannot pin a
		// connection on the metrics listener.
		ReadHeaderTimeout: 5 * time.Second,
		ErrorLog:          slog.NewLogLogger(logger.Handler(), slog.LevelError),
	}
}

// metricsHandler builds the metrics/health mux: /metrics exposes reg's series
// via promhttp; /healthz is a static liveness 200. Both answer GET (and so
// HEAD) only; any other method, CONNECT included, gets a 405.
func metricsHandler(reg *prometheus.Registry) http.Handler {
	mux := http.NewServeMux()
	mux.Handle("GET /metrics", promhttp.HandlerFor(reg, promhttp.HandlerOpts{}))
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	return mux
}

// newLogger builds the structured logger from the log configuration. Secrets are
// masked by logging Config via its slog.LogValuer, never the raw struct.
func newLogger(cfg config.LogConfig) *slog.Logger {
	level := slog.LevelInfo
	_ = level.UnmarshalText([]byte(cfg.Level))

	opts := &slog.HandlerOptions{Level: level}
	out := escapingWriter{os.Stderr}
	var handler slog.Handler
	if cfg.Format == "text" {
		handler = slog.NewTextHandler(out, opts)
	} else {
		handler = slog.NewJSONHandler(out, opts)
	}
	return slog.New(handler)
}

// routeLogs sends the lines other packages log through logger's handler: the
// standard log package's, as Warn records, since each one in these binaries'
// dependencies reports something abnormal, and grpc-go's. Both are
// process-wide, and grpclog's is not safe to change once grpc runs, so main
// calls it once, before anything dials.
func routeLogs(logger *slog.Logger) {
	slog.SetDefault(logger)
	slog.SetLogLoggerLevel(slog.LevelWarn)
	grpclog.SetLoggerV2(newGRPCLogger(logger, os.Getenv))
}

// escapingWriter writes each log line with the characters slog leaves raw
// escaped: DEL in either format, and the C1 and bidi controls in json. Text a
// peer controls could otherwise put a terminal escape sequence or a reordering
// of the line into the log. slog escapes C0, U+2028 and U+2029 itself, and in
// text quotes and escapes any value holding one of these but a lone DEL. Each
// is written as \uXXXX, which a json string decodes back to the same text. slog
// hands over a whole record per Write, so no character is split across two.
type escapingWriter struct{ w io.Writer }

func (e escapingWriter) Write(p []byte) (int, error) {
	// Almost every record has nothing to escape: hand it on without a copy.
	if bytes.IndexFunc(p, escapedInLog) < 0 {
		return e.w.Write(p)
	}
	out := make([]byte, 0, len(p))
	for i := 0; i < len(p); {
		r, size := utf8.DecodeRune(p[i:])
		if escapedInLog(r) {
			out = fmt.Appendf(out, `\u%04x`, r)
		} else {
			out = append(out, p[i:i+size]...)
		}
		i += size
	}
	if _, err := e.w.Write(out); err != nil {
		return 0, err
	}
	return len(p), nil
}

// escapedInLog reports whether r is one of the characters the API's log
// formats escape (CONFIGURATION.md Section 5.10) other than those slog escapes
// itself: C0, U+2028 and U+2029.
func escapedInLog(r rune) bool {
	switch {
	case r >= 0x7f && r < 0xa0,
		r == 0x061c, r == 0x200e, r == 0x200f,
		r >= 0x202a && r <= 0x202e,
		r >= 0x2066 && r <= 0x2069:
		return true
	}
	return false
}

// controlPlaneKeepalive is the client-side HTTP/2 keepalive for the control
// plane connection: without it a silently dead path (NAT/proxy mapping dropped
// with no FIN/RST) blinds the Relay for the kernel TCP retransmission timeout
// (~15 min on Linux defaults), during which sends buffer "successfully" and no
// events arrive. A PING fires after Time without inbound frames; no ACK within
// Timeout closes the transport, which surfaces errors on the Relay's gRPC calls
// and lets it reconnect. PermitWithoutStream keeps probing even when no RPC is
// in flight. Contract: the API server permits this cadence (grpc_server.py
// _keepalive_options sets min_ping_interval_without_data_ms to half of Time and
// permits pings without calls); a faster cadence than the server's floor is
// answered with GOAWAY ENHANCE_YOUR_CALM.
var controlPlaneKeepalive = keepalive.ClientParameters{
	Time:                20 * time.Second,
	Timeout:             10 * time.Second,
	PermitWithoutStream: true,
}

// dial opens the gRPC client connection to the API. A configured CA file
// verifies the API's TLS; api.tls.insecure=true selects a plaintext dial, for
// local development or a private network of first-party services, with a loud
// warning. Config validation guarantees exactly one is set (mirrors the Worker,
// RELAY.md Section 13).
func dial(api config.APIConfig, logger *slog.Logger) (*grpc.ClientConn, error) {
	var creds credentials.TransportCredentials
	if api.TLS.CAFile == "" {
		logger.Warn("dialing the API WITHOUT TLS (api.tls.insecure=true); use only for local development " +
			"or on a private network whose only members are first-party services, such as the shipped " +
			"compose stack's; never for a Relay on another host")
		creds = insecure.NewCredentials()
	} else {
		caPEM, err := os.ReadFile(api.TLS.CAFile)
		if err != nil {
			return nil, fmt.Errorf("read CA file %q: %w", api.TLS.CAFile, err)
		}
		pool := x509.NewCertPool()
		if !pool.AppendCertsFromPEM(caPEM) {
			return nil, fmt.Errorf("CA file %q contained no usable certificates", api.TLS.CAFile)
		}
		creds = credentials.NewTLS(&tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS13})
	}

	conn, err := grpc.NewClient(api.GRPCEndpoint,
		grpc.WithTransportCredentials(creds),
		grpc.WithKeepaliveParams(controlPlaneKeepalive),
	)
	if err != nil {
		return nil, fmt.Errorf("dial API %q: %w", api.GRPCEndpoint, err)
	}
	return conn, nil
}

// advertisedTunnelCA returns the CA PEM the relay advertises to Workers for
// verifying the tunnel certificate (RELAY.md Section 5), per
// tunnel.tls.advertised_ca_file: unset → the listener cert PEM (self-signed
// default); SystemRootsCA → "" (Workers use system roots); a path → that file.
func advertisedTunnelCA(t config.TunnelTLSConfig) (string, error) {
	switch t.AdvertisedCAFile {
	case "":
		pem, err := os.ReadFile(t.CertFile)
		if err != nil {
			return "", fmt.Errorf("read tunnel cert %q: %w", t.CertFile, err)
		}
		return string(pem), nil
	case config.SystemRootsCA:
		return "", nil
	default:
		pem, err := os.ReadFile(t.AdvertisedCAFile)
		if err != nil {
			return "", fmt.Errorf("read advertised tunnel CA %q: %w", t.AdvertisedCAFile, err)
		}
		return string(pem), nil
	}
}

// buildTunnelTLS loads the tunnel listener's server certificate.
func buildTunnelTLS(t config.TunnelTLSConfig) (*tls.Config, error) {
	cert, err := tls.LoadX509KeyPair(t.CertFile, t.KeyFile)
	if err != nil {
		return nil, fmt.Errorf("load tunnel TLS cert/key: %w", err)
	}
	return &tls.Config{Certificates: []tls.Certificate{cert}, MinVersion: tls.VersionTLS13}, nil
}
