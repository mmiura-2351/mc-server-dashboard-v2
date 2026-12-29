package config

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// noEnv is a getenv that always returns empty.
func noEnv(string) string { return "" }

// envMap builds a getenv from a map.
func envMap(m map[string]string) func(string) string {
	return func(k string) string { return m[k] }
}

func writeTOML(t *testing.T, body string) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "relay.toml")
	if err := os.WriteFile(p, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return p
}

const minimalTOML = `
[api]
grpc_endpoint = "api:50051"
credential = "secret"
[api.tls]
insecure = true
[tunnel]
public_endpoint = "relay.example.com:25665"
[tunnel.tls]
cert_file = "/tls/cert.pem"
key_file = "/tls/key.pem"
`

func TestLoadDefaults(t *testing.T) {
	cfg, err := Load(writeTOML(t, minimalTOML), noEnv)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Game.Listen != ":25565" {
		t.Errorf("game.listen default = %q", cfg.Game.Listen)
	}
	if cfg.Game.StatusCacheSeconds != 5 {
		t.Errorf("status_cache_seconds default = %d", cfg.Game.StatusCacheSeconds)
	}
	if cfg.Game.MaxConnsPerIP != 32 || cfg.Game.JoinsPerIPPerSecond != 10 {
		t.Errorf("ip caps defaults = %d/%d", cfg.Game.MaxConnsPerIP, cfg.Game.JoinsPerIPPerSecond)
	}
	if cfg.Tunnel.Listen != ":25665" {
		t.Errorf("tunnel.listen default = %q", cfg.Tunnel.Listen)
	}
	if cfg.Tunnel.MaxConnsPerIP != 64 {
		t.Errorf("tunnel.max_conns_per_ip default = %d", cfg.Tunnel.MaxConnsPerIP)
	}
	if cfg.Bedrock.Enabled {
		t.Error("bedrock.enabled default should be false")
	}
	if cfg.Bedrock.TunnelListen != ":25675" {
		t.Errorf("bedrock.tunnel_listen default = %q", cfg.Bedrock.TunnelListen)
	}
	if cfg.Bedrock.TunnelMaxConnsPerIP != 64 {
		t.Errorf("bedrock.tunnel_max_conns_per_ip default = %d", cfg.Bedrock.TunnelMaxConnsPerIP)
	}
	if cfg.Bedrock.MaxFlowsPerIP != 32 || cfg.Bedrock.NewFlowsPerIPPerSecond != 10 {
		t.Errorf("bedrock ip caps defaults = %d/%d", cfg.Bedrock.MaxFlowsPerIP, cfg.Bedrock.NewFlowsPerIPPerSecond)
	}
	if cfg.Metrics.Enabled {
		t.Error("metrics.enabled default should be false")
	}
	if cfg.Metrics.Listen != "127.0.0.1:9090" {
		t.Errorf("metrics.listen default = %q", cfg.Metrics.Listen)
	}
	if cfg.Log.Level != "info" || cfg.Log.Format != "json" {
		t.Errorf("log defaults = %q/%q", cfg.Log.Level, cfg.Log.Format)
	}
}

func TestLoadEnvOverride(t *testing.T) {
	env := envMap(map[string]string{
		"MCD_RELAY_GAME_LISTEN":                     ":30000",
		"MCD_RELAY_GAME_MAX_CONNS_PER_IP":           "8",
		"MCD_RELAY_GAME_STATUS_CACHE_SECONDS":       "12",
		"MCD_RELAY_API_CREDENTIAL":                  "envsecret",
		"MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT":          "other:25665",
		"MCD_RELAY_TUNNEL_MAX_CONNS_PER_IP":         "128",
		"MCD_RELAY_BEDROCK_ENABLED":                 "true",
		"MCD_RELAY_BEDROCK_TUNNEL_LISTEN":           ":30675",
		"MCD_RELAY_BEDROCK_TUNNEL_MAX_CONNS_PER_IP": "48",
		"MCD_RELAY_BEDROCK_MAX_FLOWS_PER_IP":        "16",
		"MCD_RELAY_METRICS_ENABLED":                 "true",
		"MCD_RELAY_METRICS_LISTEN":                  "0.0.0.0:9100",
	})
	cfg, err := Load(writeTOML(t, minimalTOML), env)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Game.Listen != ":30000" {
		t.Errorf("env override game.listen = %q", cfg.Game.Listen)
	}
	if cfg.Game.MaxConnsPerIP != 8 {
		t.Errorf("env override max_conns_per_ip = %d", cfg.Game.MaxConnsPerIP)
	}
	if cfg.Game.StatusCacheSeconds != 12 {
		t.Errorf("env override status_cache_seconds = %d", cfg.Game.StatusCacheSeconds)
	}
	if cfg.API.Credential != "envsecret" {
		t.Errorf("env override credential = %q", cfg.API.Credential)
	}
	if cfg.Tunnel.PublicEndpoint != "other:25665" {
		t.Errorf("env override public_endpoint = %q", cfg.Tunnel.PublicEndpoint)
	}
	if cfg.Tunnel.MaxConnsPerIP != 128 {
		t.Errorf("env override tunnel.max_conns_per_ip = %d", cfg.Tunnel.MaxConnsPerIP)
	}
	if !cfg.Bedrock.Enabled {
		t.Error("env override bedrock.enabled should be true")
	}
	if cfg.Bedrock.TunnelListen != ":30675" {
		t.Errorf("env override bedrock.tunnel_listen = %q", cfg.Bedrock.TunnelListen)
	}
	if cfg.Bedrock.TunnelMaxConnsPerIP != 48 {
		t.Errorf("env override bedrock.tunnel_max_conns_per_ip = %d", cfg.Bedrock.TunnelMaxConnsPerIP)
	}
	if cfg.Bedrock.MaxFlowsPerIP != 16 {
		t.Errorf("env override bedrock.max_flows_per_ip = %d", cfg.Bedrock.MaxFlowsPerIP)
	}
	if !cfg.Metrics.Enabled {
		t.Error("env override metrics.enabled should be true")
	}
	if cfg.Metrics.Listen != "0.0.0.0:9100" {
		t.Errorf("env override metrics.listen = %q", cfg.Metrics.Listen)
	}
}

// TestAdvertisedCASystemSentinelWireValue pins the documented literal "system"
// for tunnel.tls.advertised_ca_file (RELAY.md Section 13). It is written out
// rather than taken from SystemRootsCA, so a change of the constant's value
// fails here instead of silently breaking operator configs.
func TestAdvertisedCASystemSentinelWireValue(t *testing.T) {
	body := `
[api]
grpc_endpoint = "api:50051"
credential = "secret"
[api.tls]
insecure = true
[tunnel]
public_endpoint = "relay.example.com:25665"
[tunnel.tls]
cert_file = "/tls/cert.pem"
key_file = "/tls/key.pem"
advertised_ca_file = "system"
`
	cfg, err := Load(writeTOML(t, body), noEnv)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.Tunnel.TLS.AdvertisedCAFile != SystemRootsCA {
		t.Errorf("parsing the documented operator value %q did not resolve to the SystemRootsCA sentinel %q", "system", SystemRootsCA)
	}
}

func TestValidateMissingRequired(t *testing.T) {
	if _, err := Load("", noEnv); err == nil {
		t.Error("empty config should fail validation")
	}
}

// TestValidateBlankRequired pins the whitespace-only half of the secret-blank
// rule (CONFIGURATION.md Section 3): a blank required key reads as missing, not
// as a value, whichever layer supplied it. The env case also pins that a
// whitespace-only env value overrides the file and then reads as missing, as a
// blank MCD_API_* value does on the API. (An empty env value is still ignored
// by setEnvString and falls through to the file.)
func TestValidateBlankRequired(t *testing.T) {
	requiredKeys := []string{
		"api.grpc_endpoint", "api.credential", "tunnel.public_endpoint",
		"tunnel.tls.cert_file", "tunnel.tls.key_file",
	}

	t.Run("file", func(t *testing.T) {
		body := `
[api]
grpc_endpoint = "   "
credential = "   "
[api.tls]
insecure = true
[tunnel]
public_endpoint = "   "
[tunnel.tls]
cert_file = "   "
key_file = "   "
`
		_, err := Load(writeTOML(t, body), noEnv)
		if err == nil {
			t.Fatal("whitespace-only required keys in the file should fail validation")
		}
		for _, key := range requiredKeys {
			if !strings.Contains(err.Error(), key) {
				t.Errorf("error %q does not mention blank key %q", err.Error(), key)
			}
		}
	})

	t.Run("env", func(t *testing.T) {
		env := envMap(map[string]string{
			"MCD_RELAY_API_GRPC_ENDPOINT":      "   ",
			"MCD_RELAY_API_CREDENTIAL":         "   ",
			"MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT": "   ",
			"MCD_RELAY_TUNNEL_TLS_CERT_FILE":   "   ",
			"MCD_RELAY_TUNNEL_TLS_KEY_FILE":    "   ",
		})
		_, err := Load(writeTOML(t, minimalTOML), env)
		if err == nil {
			t.Fatal("whitespace-only required keys in the env should fail validation")
		}
		for _, key := range requiredKeys {
			if !strings.Contains(err.Error(), key) {
				t.Errorf("error %q does not mention blank key %q", err.Error(), key)
			}
		}
	})
}

// TestLoadKeepsNonBlankCredentialVerbatim pins the other side of the blank
// rule: only a whitespace-only value is collapsed. A non-blank credential is
// not trimmed, because the API's end of this shared secret (relay.credential,
// _blank_to_none) keeps it verbatim too.
func TestLoadKeepsNonBlankCredentialVerbatim(t *testing.T) {
	env := envMap(map[string]string{"MCD_RELAY_API_CREDENTIAL": " secret "})
	cfg, err := Load(writeTOML(t, minimalTOML), env)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.API.Credential != " secret " {
		t.Errorf("credential = %q, want %q verbatim", cfg.API.Credential, " secret ")
	}
}

// An unquoted credential is a TOML syntax error, and the parser's message
// quotes the token it stopped at. The error names the file and the line, and
// carries no text from the file.
func TestLoadParseErrorQuotesNothingFromTheFile(t *testing.T) {
	path := writeTOML(t, "[api]\ncredential = SuperSecretCred\n")

	_, err := Load(path, noEnv)
	if err == nil {
		t.Fatal("Load with an unquoted credential: want error, got nil")
	}
	want := fmt.Sprintf("config: parse file %q: line 2: invalid TOML syntax or value", path)
	if err.Error() != want {
		t.Errorf("Load error = %q, want %q", err.Error(), want)
	}
}

func TestValidateTLSRequired(t *testing.T) {
	body := `
[api]
grpc_endpoint = "api:50051"
credential = "secret"
[tunnel]
public_endpoint = "relay:25665"
[tunnel.tls]
cert_file = "/c"
key_file = "/k"
`
	if _, err := Load(writeTOML(t, body), noEnv); err == nil {
		t.Error("missing api.tls.ca_file without insecure should fail")
	}
}

// TestValidateTLSCAFileBlank pins that a whitespace-only api.tls.ca_file counts
// as unset, so it cannot stand in for the required CA bundle.
func TestValidateTLSCAFileBlank(t *testing.T) {
	body := `
[api]
grpc_endpoint = "api:50051"
credential = "secret"
[api.tls]
ca_file = "   "
[tunnel]
public_endpoint = "relay:25665"
[tunnel.tls]
cert_file = "/c"
key_file = "/k"
`
	_, err := Load(writeTOML(t, body), noEnv)
	if err == nil {
		t.Fatal("whitespace-only api.tls.ca_file without insecure should fail")
	}
	if !strings.Contains(err.Error(), "api.tls.ca_file") {
		t.Errorf("error %q does not mention api.tls.ca_file", err.Error())
	}
}

// TestLoadCollapsesBlankCAFileWithInsecure pins that the value the rest of the
// relay reads agrees with what validation judged: a whitespace-only
// api.tls.ca_file with api.tls.insecure=true is unset, so the dial wiring takes
// the plaintext branch rather than reading a file named "   ".
func TestLoadCollapsesBlankCAFileWithInsecure(t *testing.T) {
	env := envMap(map[string]string{"MCD_RELAY_API_TLS_CA_FILE": "   "})
	cfg, err := Load(writeTOML(t, minimalTOML), env)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.API.TLS.CAFile != "" {
		t.Errorf("api.tls.ca_file = %q, want a blank value collapsed to empty", cfg.API.TLS.CAFile)
	}
}

func TestValidateMissingTunnelTLS(t *testing.T) {
	body := `
[api]
grpc_endpoint = "api:50051"
credential = "secret"
[api.tls]
insecure = true
[tunnel]
public_endpoint = "relay:25665"
`
	if _, err := Load(writeTOML(t, body), noEnv); err == nil {
		t.Error("missing tunnel.tls cert/key should fail")
	}
}

// Load rejects a single invalid primitive value on an otherwise valid config, and
// the error names the offending key so the operator can find it.
func TestValidateRejectsInvalidValue(t *testing.T) {
	tests := []struct {
		name    string
		envKey  string
		value   string
		wantKey string
	}{
		{"endpoint with a scheme", "MCD_RELAY_API_GRPC_ENDPOINT", "https://api.example.com:50051", "api.grpc_endpoint"},
		{"non-ASCII credential", "MCD_RELAY_API_CREDENTIAL", "pässwörd", "api.credential"},
		{"public endpoint without a port", "MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT", "relay.example.com", "tunnel.public_endpoint"},
		{"public endpoint with a scheme", "MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT", "https://relay.example.com:25665", "tunnel.public_endpoint"},
		{"public endpoint without a host", "MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT", ":25665", "tunnel.public_endpoint"},
		{"public endpoint port out of range", "MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT", "relay:99999", "tunnel.public_endpoint"},
		{"public endpoint port zero", "MCD_RELAY_TUNNEL_PUBLIC_ENDPOINT", "relay:0", "tunnel.public_endpoint"},
		{"zero status_cache_max_entries", "MCD_RELAY_GAME_STATUS_CACHE_MAX_ENTRIES", "0", "status_cache_max_entries"},
		{"unknown log level", "MCD_RELAY_LOG_LEVEL", "trace", "log.level"},
		{"log level typo", "MCD_RELAY_LOG_LEVEL", "debgu", "log.level"},
		{"unknown log format", "MCD_RELAY_LOG_FORMAT", "yaml", "log.format"},
		{"non-boolean metrics.enabled", "MCD_RELAY_METRICS_ENABLED", "notabool", "METRICS_ENABLED"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			env := envMap(map[string]string{tc.envKey: tc.value})
			_, err := Load(writeTOML(t, minimalTOML), env)
			if err == nil {
				t.Fatalf("%s=%q should fail validation", tc.envKey, tc.value)
			}
			if !strings.Contains(err.Error(), tc.wantKey) {
				t.Errorf("error %q does not mention %s", err.Error(), tc.wantKey)
			}
		})
	}
}

func TestValidateMetricsListenRequiredWhenEnabled(t *testing.T) {
	// The whitespace-only case pins the secret-blank rule.
	for _, listen := range []string{"", "   "} {
		body := minimalTOML + `
[metrics]
enabled = true
listen = "` + listen + `"
`
		_, err := Load(writeTOML(t, body), noEnv)
		if err == nil {
			t.Errorf("metrics.enabled=true with metrics.listen %q should fail", listen)
			continue
		}
		if !strings.Contains(err.Error(), "metrics.listen") {
			t.Errorf("error %q does not mention metrics.listen", err.Error())
		}
	}
}
