// Package config loads the Worker's runtime configuration. It lives in the
// adapters layer because reading configuration is an edge concern
// (docs/app/CONFIGURATION.md Section 1): the wiring layer reads it and injects
// already-constructed values into the domain/application layers.
//
// Precedence mirrors the API side and CONFIGURATION.md Section 2:
//
//	defaults (in code) < config file (TOML) < environment variables
//
// Environment variables use the MCD_WORKER_ prefix; the logical key path is
// upper-cased with dots replaced by underscores (e.g. api.grpc_endpoint becomes
// MCD_WORKER_API_GRPC_ENDPOINT). A required key missing from every source, or a
// malformed value, is a fatal startup error (CONFIGURATION.md Section 2). Secret
// values are never logged; see Config.LogValue.
package config

import (
	"errors"
	"fmt"
	"math"
	"net"
	"net/netip"
	"os"
	"regexp"
	"strconv"
	"strings"

	"github.com/BurntSushi/toml"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/containerdriver"
)

// EnvPrefix is the environment-variable prefix for every Worker key
// (CONFIGURATION.md Section 2).
const EnvPrefix = "MCD_WORKER_"

// Config is the Worker's resolved configuration (CONFIGURATION.md Section 6).
type Config struct {
	API    APIConfig
	Worker WorkerConfig
	Driver DriverConfig
	Log    LogConfig
}

// APIConfig is the API connection and authentication surface
// (CONFIGURATION.md Section 6.1).
type APIConfig struct {
	// GRPCEndpoint is the API control-plane gRPC address the Worker dials.
	GRPCEndpoint string
	// Credential authenticates the Worker to the API. Secret: never logged.
	Credential string
	// TLS holds the control-channel TLS material.
	TLS TLSConfig
}

// TLSConfig is the control-channel TLS material (CONFIGURATION.md Section 6.1).
type TLSConfig struct {
	// CAFile is the CA bundle verifying the API's TLS. When set, the Worker dials
	// with TLS verified against it.
	CAFile string
	// Insecure opts in to a plaintext (no-TLS) dial. It is only honoured when
	// CAFile is empty, and is for local development or a private network of
	// first-party services, such as the shipped compose stack's.
	// With neither CAFile nor Insecure, config validation fails fast.
	Insecure bool
	// ClientCertFile is the Worker's mTLS client certificate.
	ClientCertFile string
	// ClientKeyFile is the Worker's mTLS private key. Secret: never logged.
	ClientKeyFile string
}

// WorkerConfig is identity, advertised capabilities, and scratch space
// (CONFIGURATION.md Sections 6.1-6.3).
type WorkerConfig struct {
	// ID is the stable identifier the Worker registers under. It must be a UUID
	// (the API rejects non-UUID worker ids). When unset, a UUID is generated and
	// persisted at <scratch_dir>/worker-id on first boot and reused thereafter
	// (see resolveWorkerID).
	ID string
	// Drivers is the ExecutionDriver set this Worker advertises.
	Drivers []string
	// MaxServers is the free-capacity hint; 0 means "no advertised cap".
	MaxServers uint32
	// ScratchDir is the local working-set root.
	ScratchDir string
	// MetricsIntervalSeconds is the cadence for periodic per-server Metrics events
	// (FR-MON-3). 0 keeps the in-code default.
	MetricsIntervalSeconds uint32
}

// DriverConfig holds per-driver settings (CONFIGURATION.md Section 6.3).
type DriverConfig struct {
	// Container configures the container (Docker) ExecutionDriver. It is consulted
	// only when worker.drivers advertises "container".
	Container ContainerConfig
}

// ContainerConfig configures the container driver (CONFIGURATION.md Section 6.3).
type ContainerConfig struct {
	// DockerHost is the Docker daemon endpoint (unix:// socket). Empty uses the
	// daemon default socket.
	DockerHost string
	// Images maps a Java major version to the base container image providing that
	// JRE. The driver selects the image for the major a server's Minecraft version
	// requires.
	Images map[int]string
	// GameBindIP is the host interface the driver publishes each server's game
	// port on. The in-code default is 127.0.0.1 (loopback-only); set 0.0.0.0 to
	// accept players from outside the host.
	// RCON always stays on loopback regardless of this value.
	GameBindIP string
	// Network is the user-defined Docker network the driver attaches each MC
	// container to. Empty (the default): containers
	// run on the default bridge and RCON is published to the host loopback. When
	// set — the shipped compose topology, where the Worker itself is a container —
	// the driver attaches MC containers to this network, drops the host RCON
	// publication, and dials RCON at the container's name on the network (the
	// network's container-name DNS resolves it). The game-port publication is
	// unchanged either way.
	Network string
	// User is the uid:gid the driver runs each MC container as and hands the
	// server's working set to. After Load it is always set and never
	// root: an unset key resolves to defaultContainerUser for a Worker running as
	// root, and to the Worker's own uid:gid otherwise (see resolveContainerUser).
	User ContainerUser
	// LogMaxSize and LogMaxFile bound each MC container's json-file log: it
	// rotates at LogMaxSize, a positive integer plus k, m or g, and keeps at most
	// LogMaxFile files.
	LogMaxSize string
	LogMaxFile int
}

// ContainerUser is a numeric uid:gid. The zero value means "unset": uid 0 is
// never a valid setting.
type ContainerUser struct {
	UID int
	GID int
}

func (u ContainerUser) String() string {
	return fmt.Sprintf("%d:%d", u.UID, u.GID)
}

// defaultContainerUser is the uid:gid MC containers run as under a Worker that
// runs as root; the driver owns the value and the reasoning.
var defaultContainerUser = ContainerUser{UID: containerdriver.DefaultRunAsUID, GID: containerdriver.DefaultRunAsGID}

// LogConfig is the observability surface (CONFIGURATION.md Section 6.4).
type LogConfig struct {
	Level  string
	Format string
}

// fileConfig mirrors Config with TOML tags so the file form nests each logical
// key under its group (CONFIGURATION.md Section 2). Pointers distinguish "unset"
// (keep the default) from a zero value the file explicitly supplied.
type fileConfig struct {
	API struct {
		GRPCEndpoint *string `toml:"grpc_endpoint"`
		Credential   *string `toml:"credential"`
		TLS          struct {
			CAFile         *string `toml:"ca_file"`
			Insecure       *bool   `toml:"insecure"`
			ClientCertFile *string `toml:"client_cert_file"`
			ClientKeyFile  *string `toml:"client_key_file"`
		} `toml:"tls"`
	} `toml:"api"`
	Worker struct {
		ID                     *string  `toml:"id"`
		Drivers                []string `toml:"drivers"`
		MaxServers             *uint32  `toml:"max_servers"`
		ScratchDir             *string  `toml:"scratch_dir"`
		MetricsIntervalSeconds *uint32  `toml:"metrics_interval_seconds"`
	} `toml:"worker"`
	Driver struct {
		Container struct {
			DockerHost *string `toml:"docker_host"`
			GameBindIP *string `toml:"game_bind_ip"`
			Network    *string `toml:"network"`
			User       *string `toml:"user"`
			LogMaxSize *string `toml:"log_max_size"`
			LogMaxFile *int    `toml:"log_max_file"`
			// Images maps a Java major (string key, e.g. "21") to the base image
			// ref. TOML table keys are strings; they are parsed to ints.
			Images map[string]string `toml:"images"`
		} `toml:"container"`
	} `toml:"driver"`
	Log struct {
		Level  *string `toml:"level"`
		Format *string `toml:"format"`
	} `toml:"log"`
}

// defaults returns a Config holding the in-code default values
// (CONFIGURATION.md Section 6). Keys with no default stay zero and are checked
// in validate.
func defaults() Config {
	return Config{
		Worker: WorkerConfig{
			// No default driver: the only shipped driver is "container", which
			// requires driver.container.images, so there is no zero-config driver to
			// fall back to. worker.drivers is therefore effectively required and
			// validate() rejects an empty set.
			MaxServers: 0,
		},
		Driver: DriverConfig{
			Container: ContainerConfig{
				GameBindIP: "127.0.0.1",
				LogMaxSize: containerdriver.DefaultLogMaxSize,
				LogMaxFile: containerdriver.DefaultLogMaxFile,
			},
		},
		Log: LogConfig{
			Level:  "info",
			Format: "json",
		},
	}
}

// Load resolves the configuration from defaults, an optional TOML file, and
// environment variables (in that precedence), then validates it. An empty path
// skips the file layer. A required key missing everywhere or a malformed value
// is a fatal error the caller surfaces at boot (CONFIGURATION.md Section 2).
func Load(path string, getenv func(string) string) (Config, error) {
	cfg := defaults()

	if path != "" {
		if err := applyFile(&cfg, path); err != nil {
			return Config{}, err
		}
	}

	if err := applyEnv(&cfg, getenv); err != nil {
		return Config{}, err
	}

	// A blank required or secret key reads as unset (CONFIGURATION.md Section 3).
	// Collapse it on the resolved value, before validate, so the
	// value the rest of the Worker reads is the one validate judged.
	collapseBlank(
		&cfg.API.GRPCEndpoint,
		&cfg.API.Credential,
		&cfg.API.TLS.CAFile,
		&cfg.API.TLS.ClientCertFile,
		&cfg.API.TLS.ClientKeyFile,
		&cfg.Worker.ScratchDir,
	)

	if err := cfg.validate(); err != nil {
		return Config{}, err
	}

	user, err := resolveContainerUser(cfg.Driver.Container.User, os.Geteuid(), os.Getegid())
	if err != nil {
		return Config{}, err
	}
	cfg.Driver.Container.User = user

	// Resolve worker.id after validate so worker.scratch_dir is guaranteed set:
	// an unset id is persisted under it (see resolveWorkerID).
	if err := resolveWorkerID(&cfg); err != nil {
		return Config{}, err
	}

	return cfg, nil
}

// applyFile overlays the TOML file onto cfg. Only keys present in the file
// override the defaults already in cfg.
func applyFile(cfg *Config, path string) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("config: read file %q: %w", path, err)
	}

	var fc fileConfig
	if err := toml.Unmarshal(data, &fc); err != nil {
		// A ParseError's message, and its LastKey, can quote text from the file:
		// part of a secret written unquoted, or written alone on a line.
		// Report the line it failed on, not what it read. Not the
		// column: the parser counts it from the previous line when the error
		// starts a line. The other decode errors name only types and keys.
		var pe toml.ParseError
		if errors.As(err, &pe) {
			return fmt.Errorf("config: parse file %q: line %d: invalid TOML syntax or value",
				path, pe.Position.Line)
		}
		return fmt.Errorf("config: parse file %q: %w", path, err)
	}

	setString(&cfg.API.GRPCEndpoint, fc.API.GRPCEndpoint)
	setString(&cfg.API.Credential, fc.API.Credential)
	setString(&cfg.API.TLS.CAFile, fc.API.TLS.CAFile)
	if fc.API.TLS.Insecure != nil {
		cfg.API.TLS.Insecure = *fc.API.TLS.Insecure
	}
	setString(&cfg.API.TLS.ClientCertFile, fc.API.TLS.ClientCertFile)
	setString(&cfg.API.TLS.ClientKeyFile, fc.API.TLS.ClientKeyFile)
	setString(&cfg.Worker.ID, fc.Worker.ID)
	if fc.Worker.Drivers != nil {
		cfg.Worker.Drivers = fc.Worker.Drivers
	}
	if fc.Worker.MaxServers != nil {
		cfg.Worker.MaxServers = *fc.Worker.MaxServers
	}
	if fc.Worker.MetricsIntervalSeconds != nil {
		cfg.Worker.MetricsIntervalSeconds = *fc.Worker.MetricsIntervalSeconds
	}
	setString(&cfg.Worker.ScratchDir, fc.Worker.ScratchDir)
	setString(&cfg.Driver.Container.DockerHost, fc.Driver.Container.DockerHost)
	setString(&cfg.Driver.Container.GameBindIP, fc.Driver.Container.GameBindIP)
	setString(&cfg.Driver.Container.Network, fc.Driver.Container.Network)
	if fc.Driver.Container.User != nil {
		user, err := parseContainerUser(*fc.Driver.Container.User)
		if err != nil {
			return fmt.Errorf("config: driver.container.user: %w", err)
		}
		cfg.Driver.Container.User = user
	}
	setString(&cfg.Driver.Container.LogMaxSize, fc.Driver.Container.LogMaxSize)
	if fc.Driver.Container.LogMaxFile != nil {
		cfg.Driver.Container.LogMaxFile = *fc.Driver.Container.LogMaxFile
	}
	if fc.Driver.Container.Images != nil {
		images, err := parseMajorMap("driver.container.images", fc.Driver.Container.Images)
		if err != nil {
			return err
		}
		cfg.Driver.Container.Images = images
	}
	setString(&cfg.Log.Level, fc.Log.Level)
	setString(&cfg.Log.Format, fc.Log.Format)

	return nil
}

// applyEnv overlays MCD_WORKER_ environment variables onto cfg (highest
// precedence). Each known key reads its prefixed, upper-cased name.
func applyEnv(cfg *Config, getenv func(string) string) error {
	setEnvString(&cfg.API.GRPCEndpoint, getenv, "API_GRPC_ENDPOINT")
	setEnvString(&cfg.API.Credential, getenv, "API_CREDENTIAL")
	setEnvString(&cfg.API.TLS.CAFile, getenv, "API_TLS_CA_FILE")
	if v := getenv(EnvPrefix + "API_TLS_INSECURE"); v != "" {
		b, err := strconv.ParseBool(v)
		if err != nil {
			return fmt.Errorf("config: %sAPI_TLS_INSECURE: %w", EnvPrefix, err)
		}
		cfg.API.TLS.Insecure = b
	}
	setEnvString(&cfg.API.TLS.ClientCertFile, getenv, "API_TLS_CLIENT_CERT_FILE")
	setEnvString(&cfg.API.TLS.ClientKeyFile, getenv, "API_TLS_CLIENT_KEY_FILE")
	setEnvString(&cfg.Worker.ID, getenv, "WORKER_ID")
	setEnvString(&cfg.Worker.ScratchDir, getenv, "WORKER_SCRATCH_DIR")
	setEnvString(&cfg.Log.Level, getenv, "LOG_LEVEL")
	setEnvString(&cfg.Log.Format, getenv, "LOG_FORMAT")

	if v := getenv(EnvPrefix + "WORKER_DRIVERS"); v != "" {
		cfg.Worker.Drivers = splitList(v)
	}
	if v := getenv(EnvPrefix + "WORKER_MAX_SERVERS"); v != "" {
		n, err := strconv.ParseUint(v, 10, 32)
		if err != nil {
			return fmt.Errorf("config: %sWORKER_MAX_SERVERS: %w", EnvPrefix, err)
		}
		cfg.Worker.MaxServers = uint32(n)
	}
	if v := getenv(EnvPrefix + "WORKER_METRICS_INTERVAL_SECONDS"); v != "" {
		n, err := strconv.ParseUint(v, 10, 32)
		if err != nil {
			return fmt.Errorf("config: %sWORKER_METRICS_INTERVAL_SECONDS: %w", EnvPrefix, err)
		}
		cfg.Worker.MetricsIntervalSeconds = uint32(n)
	}

	setEnvString(&cfg.Driver.Container.DockerHost, getenv, "DRIVER_CONTAINER_DOCKER_HOST")
	setEnvString(&cfg.Driver.Container.GameBindIP, getenv, "DRIVER_CONTAINER_GAME_BIND_IP")
	setEnvString(&cfg.Driver.Container.Network, getenv, "DRIVER_CONTAINER_NETWORK")
	if v := getenv(EnvPrefix + "DRIVER_CONTAINER_USER"); v != "" {
		user, err := parseContainerUser(v)
		if err != nil {
			return fmt.Errorf("config: driver.container.user: %sDRIVER_CONTAINER_USER: %w", EnvPrefix, err)
		}
		cfg.Driver.Container.User = user
	}
	setEnvString(&cfg.Driver.Container.LogMaxSize, getenv, "DRIVER_CONTAINER_LOG_MAX_SIZE")
	if v := getenv(EnvPrefix + "DRIVER_CONTAINER_LOG_MAX_FILE"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil {
			return fmt.Errorf("config: driver.container.log_max_file: %sDRIVER_CONTAINER_LOG_MAX_FILE: %w", EnvPrefix, err)
		}
		cfg.Driver.Container.LogMaxFile = n
	}

	// DRIVER_CONTAINER_IMAGES is a comma-separated list of major=image pairs, e.g.
	// "17=eclipse-temurin:17-jre,21=eclipse-temurin:21-jre".
	if v := getenv(EnvPrefix + "DRIVER_CONTAINER_IMAGES"); v != "" {
		images, err := parseRuntimePairs(v)
		if err != nil {
			return fmt.Errorf("config: %sDRIVER_CONTAINER_IMAGES: %w", EnvPrefix, err)
		}
		cfg.Driver.Container.Images = images
	}

	return nil
}

// parseMajorMap converts a string-keyed Java-major map (from TOML) to an
// int-keyed one, erroring on a non-integer major. key names the config key for
// the error message.
func parseMajorMap(key string, in map[string]string) (map[int]string, error) {
	out := make(map[int]string, len(in))
	for k, value := range in {
		major, err := strconv.Atoi(k)
		if err != nil {
			return nil, fmt.Errorf("config: %s: key %q is not a Java major version: %w", key, k, err)
		}
		out[major] = value
	}
	return out, nil
}

// parseRuntimePairs parses a comma-separated major=image list.
func parseRuntimePairs(v string) (map[int]string, error) {
	out := map[int]string{}
	for _, pair := range strings.Split(v, ",") {
		pair = strings.TrimSpace(pair)
		if pair == "" {
			continue
		}
		key, path, ok := strings.Cut(pair, "=")
		if !ok {
			return nil, fmt.Errorf("entry %q is not in major=path form", pair)
		}
		major, err := strconv.Atoi(strings.TrimSpace(key))
		if err != nil {
			return nil, fmt.Errorf("entry %q has a non-integer Java major: %w", pair, err)
		}
		out[major] = strings.TrimSpace(path)
	}
	return out, nil
}

// parseContainerUser parses a driver.container.user value. It takes numeric ids
// only — a name would be looked up in each Java image's own passwd file, and the
// Worker hands the working set over by number — and refuses uid 0, which would
// put the server back in the container as root.
func parseContainerUser(v string) (ContainerUser, error) {
	uidText, gidText, ok := strings.Cut(v, ":")
	if !ok {
		return ContainerUser{}, fmt.Errorf("%q is not in numeric uid:gid form", v)
	}
	uid, uidErr := strconv.ParseUint(uidText, 10, 31)
	gid, gidErr := strconv.ParseUint(gidText, 10, 31)
	if uidErr != nil || gidErr != nil {
		return ContainerUser{}, fmt.Errorf("%q is not in numeric uid:gid form", v)
	}
	if uid == 0 {
		return ContainerUser{}, fmt.Errorf("%q runs the server as root (uid 0); use an unprivileged uid", v)
	}
	return ContainerUser{UID: int(uid), GID: int(gid)}, nil
}

// resolveContainerUser settles the uid:gid MC containers run as, given the
// configured value (zero when unset) and the Worker process's own effective ids.
//
// The server and the Worker both work on the bind-mounted working set, so the
// answer depends on who the Worker is. Running as root — the shipped compose
// topology, where it needs the Docker socket — it can read, snapshot and delete
// whatever any uid wrote and can hand the tree to any uid, so the containers get
// the configured user, defaultContainerUser when none is set. Running
// unprivileged it can do neither, so the containers must run as the Worker's own
// uid:gid; a configured user that says otherwise is an error rather than a
// server that cannot write its world.
func resolveContainerUser(configured ContainerUser, euid, egid int) (ContainerUser, error) {
	unset := configured == ContainerUser{}
	if euid == 0 {
		if unset {
			return defaultContainerUser, nil
		}
		return configured, nil
	}
	own := ContainerUser{UID: euid, GID: egid}
	if !unset && configured != own {
		return ContainerUser{}, fmt.Errorf(
			"config: driver.container.user: %s differs from the worker's own %s, and only a worker running as root can run servers as another user (leave the key unset)",
			configured, own)
	}
	return own, nil
}

// validate enforces the required keys with no default (CONFIGURATION.md Section
// 6) and the documented value sets. Transport security is required unless
// explicitly opted out: a CA file enables TLS, api.tls.insecure=true permits a
// plaintext dial, and neither set is a fatal error (CONFIGURATION.md Section
// 6.1).
func (c Config) validate() error {
	var missing []string
	if c.API.GRPCEndpoint == "" {
		missing = append(missing, "api.grpc_endpoint")
	}
	if c.API.Credential == "" {
		missing = append(missing, "api.credential")
	}
	if c.Worker.ScratchDir == "" {
		missing = append(missing, "worker.scratch_dir")
	}
	if len(missing) > 0 {
		return fmt.Errorf("config: missing required key(s): %s", strings.Join(missing, ", "))
	}

	if err := checkHostPort("api.grpc_endpoint", c.API.GRPCEndpoint); err != nil {
		return err
	}
	if err := checkCredential("api.credential", c.API.Credential); err != nil {
		return err
	}

	if c.API.TLS.CAFile == "" && !c.API.TLS.Insecure {
		return fmt.Errorf("config: api.tls.ca_file is required (or set api.tls.insecure=true for a plaintext dev dial)")
	}

	// The mTLS client pair is all-or-nothing: a half-configured pair is a silent
	// security downgrade (no client cert loaded, no error), so reject it and name
	// the missing half.
	if c.API.TLS.ClientCertFile == "" && c.API.TLS.ClientKeyFile != "" {
		return fmt.Errorf("config: api.tls.client_cert_file is required when api.tls.client_key_file is set")
	}
	if c.API.TLS.ClientKeyFile == "" && c.API.TLS.ClientCertFile != "" {
		return fmt.Errorf("config: api.tls.client_key_file is required when api.tls.client_cert_file is set")
	}

	if len(c.Worker.Drivers) == 0 {
		return fmt.Errorf("config: worker.drivers: must advertise at least one driver (want container)")
	}
	for _, d := range c.Worker.Drivers {
		if d != "container" {
			return fmt.Errorf("config: worker.drivers: unknown driver %q (want container)", d)
		}
		if d == "container" && len(c.Driver.Container.Images) == 0 {
			return fmt.Errorf("config: driver.container.images is required when worker.drivers advertises \"container\"")
		}
	}

	switch c.Log.Level {
	case "debug", "info", "warn", "error":
	default:
		return fmt.Errorf("config: log.level: unknown level %q (want debug, info, warn, or error)", c.Log.Level)
	}

	switch c.Log.Format {
	case "json", "text":
	default:
		return fmt.Errorf("config: log.format: unknown format %q (want json or text)", c.Log.Format)
	}

	if net.ParseIP(c.Driver.Container.GameBindIP) == nil {
		return fmt.Errorf("config: driver.container.game_bind_ip: %q is not a valid IP address", c.Driver.Container.GameBindIP)
	}

	// The Engine accepts a bound it cannot use at container create and refuses
	// it at every start, so every server start would fail; refuse it at boot
	// instead.
	if !logSize.MatchString(c.Driver.Container.LogMaxSize) {
		return fmt.Errorf("config: driver.container.log_max_size: %q is not a size like 50m (a positive integer plus k, m or g)", c.Driver.Container.LogMaxSize)
	}
	size := logSizeBytes(c.Driver.Container.LogMaxSize)
	if size >= 1<<63 {
		return fmt.Errorf("config: driver.container.log_max_size: %q is too large: Docker refuses a size of 2^63 bytes or more", c.Driver.Container.LogMaxSize)
	}
	// The Worker reads each server's console, and the startup-complete line
	// that marks it ready, through this log. On Docker 29.5.3
	// that read lost lines as the log rotated at a size of 10k or 1k,
	// and with a single file, so the bound has a floor of 1m and 2 files.
	if size < 1e6 {
		return fmt.Errorf("config: driver.container.log_max_size: %q is below 1m: the Worker reads each server's console through this log, and a smaller size can lose lines", c.Driver.Container.LogMaxSize)
	}
	if c.Driver.Container.LogMaxFile < 2 {
		return fmt.Errorf("config: driver.container.log_max_file: %d is below 2: the Worker reads each server's console through this log, and a single file can lose lines", c.Driver.Container.LogMaxFile)
	}

	return nil
}

// logSize is a driver.container.log_max_size value: the json-file driver's
// max-size, a positive integer plus a unit k, m or g, in either case.
var logSize = regexp.MustCompile(`^[1-9][0-9]*[kKmMgG]$`)

// logSizeBytes is the size in bytes Docker reads from a value that logSize
// matches. The json-file driver parses max-size with go-units' FromHumanSize:
// the number as a float64, times the unit in decimal (k 1e3, m 1e6, g 1e9),
// converted to an int64. A product of 2^63 or more does not fit, and Docker
// 29.5.3 refuses it. This repeats Docker's float64 arithmetic, so a size just
// below 2^63 bytes that rounds up to it is refused too, as Docker refuses it.
// A number too large for a float64 is +Inf.
func logSizeBytes(s string) float64 {
	n, err := strconv.ParseFloat(s[:len(s)-1], 64)
	if err != nil {
		return math.Inf(1)
	}
	switch strings.ToLower(s[len(s)-1:]) {
	case "k":
		n *= 1e3
	case "m":
		n *= 1e6
	case "g":
		n *= 1e9
	}
	return n
}

// hostname matches a DNS name a client can look up, an underscore allowed as in
// a compose service name.
var hostname = regexp.MustCompile(`^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*\.?$`)

// checkHostPort refuses an address that is not host:port with a dialable port.
// A dial would report it too, but only at each attempt, without naming the key.
func checkHostPort(key, v string) error {
	host, port, err := net.SplitHostPort(v)
	if err == nil {
		n, portErr := strconv.ParseUint(port, 10, 16)
		_, ipErr := netip.ParseAddr(host)
		if portErr == nil && n > 0 && (ipErr == nil || hostname.MatchString(host)) {
			return nil
		}
	}
	return fmt.Errorf("config: %s: %q is not host:port, with no scheme and a port from 1 to 65535", key, v)
}

// checkCredential refuses a credential that gRPC metadata cannot carry: every
// call would fail in the client before anything is sent. The value is a secret,
// so the error does not quote it.
func checkCredential(key, v string) error {
	for _, r := range v {
		if r < ' ' || r > '~' {
			return fmt.Errorf("config: %s must hold printable ASCII characters only: gRPC metadata carries no other", key)
		}
	}
	return nil
}

func setString(dst *string, src *string) {
	if src != nil {
		*dst = *src
	}
}

func setEnvString(dst *string, getenv func(string) string, key string) {
	if v := getenv(EnvPrefix + key); v != "" {
		*dst = v
	}
}

// collapseBlank resets each whitespace-only value to "" — the blank a
// `${VAR}` compose interpolation can produce. A non-blank value is kept
// verbatim (not trimmed), matching the API's _blank_to_none.
func collapseBlank(values ...*string) {
	for _, v := range values {
		if strings.TrimSpace(*v) == "" {
			*v = ""
		}
	}
}

func splitList(v string) []string {
	parts := strings.Split(v, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}
