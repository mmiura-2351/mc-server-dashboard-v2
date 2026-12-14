package containerdriver

import (
	"context"
	"errors"
	"io"
	"time"
)

// errNameConflict is the error Create returns when the daemon answers 409
// Conflict because the deterministic container name is already in use. The
// driver matches it with errors.Is to drive the remove-on-conflict retry (issue
// #226); any other Create failure is returned unwrapped and never triggers the
// retry.
var errNameConflict = errors.New("containerdriver: container name already in use")

// errNotFound is the error Inspect returns when the daemon answers 404 because
// the named container no longer exists. During conflict resolution the driver
// matches it with errors.Is to mean the conflict is already resolved — the async
// exit-watcher removed the container between the create's 409 and the inspect —
// so it retries the create directly instead of taking the conservative fallback
// (issue #229).
var errNotFound = errors.New("containerdriver: container not found")

// errRemovalInProgress is the error Remove returns when the daemon answers 409
// Conflict because a removal of the container is already in flight. During the
// wait-for-name-free loop the driver matches it with errors.Is to treat the
// in-progress removal as progress — the exit-watcher will free the name shortly
// — so it keeps polling instead of declining (issue #233).
var errRemovalInProgress = errors.New("containerdriver: container removal already in progress")

// Container label keys. The worker-id label scopes the startup orphan sweep to
// this Worker's containers; the server-id label identifies which server a
// container runs.
const (
	labelWorkerID = "mcsd.worker.id"
	labelServerID = "mcsd.server.id"
	// labelMCVersion records the Minecraft version a container runs, so the
	// startup sweep can read it back off a container left behind by a crashed
	// Worker: the version decides the charset that container's server.properties
	// -- and so its RCON password -- is read in (issue #3116), and the crash took
	// the StartServer command that carried it (issue #1710).
	labelMCVersion = "mcsd.mc.version"
	// labelRCONPort records the RCON port a launch container was created with,
	// for the same reason: the startup sweep dials a crashed Worker's orphan
	// there, not at the rcon.port its server.properties names now, which the
	// server's own code can rewrite while it runs (issue #4513). It is the
	// container port: with no network the sweep dials the host port the daemon
	// lists the container publishing it on (issue #4746).
	labelRCONPort = "mcsd.rcon.port"
)

// containerNamePrefix prefixes every container name so the deterministic name is
// recognisable and collision-free with non-Worker containers.
const containerNamePrefix = "mcsd-"

// containerName is the deterministic container name for a server id.
func containerName(serverID string) string {
	return containerNamePrefix + serverID
}

// installContainerName is the deterministic name for a server's supervised Forge
// install container (issue #305). The "-install" suffix keeps it distinct from the
// launch name (containerName), so the short-lived install container never collides
// with the launch container's deterministic name; both carry the worker-id label,
// so a crash-leaked install container is reaped by the startup sweep.
func installContainerName(serverID string) string {
	return containerNamePrefix + serverID + "-install"
}

// dockerAPI is the narrow Docker Engine seam the driver needs. The real adapter
// (dockerclient.go) speaks the Engine API over the unix socket; tests substitute
// a fake. Keeping the surface to the handful of endpoints the lifecycle uses
// keeps the hand-rolled client small.
type dockerAPI interface {
	// Create creates a container from spec and returns its id.
	Create(ctx context.Context, spec CreateSpec) (string, error)
	// ImagePull pulls the image ref ("name:tag") from its registry, draining the
	// Engine's progress stream to completion. It errors when the daemon rejects the
	// request outright OR when the progress stream ends on an error message (an
	// offline host, a denied or unknown image). The driver runs it once on an
	// image-missing create failure, then retries the create (issue #904).
	ImagePull(ctx context.Context, image string) error
	// Start starts a created container.
	Start(ctx context.Context, id string) error
	// Stop sends SIGTERM and, after timeout, SIGKILL (the `docker stop` semantics).
	Stop(ctx context.Context, id string, timeout time.Duration) error
	// Terminate sends SIGTERM and returns at once, leaving the wait and any SIGKILL
	// to the caller: a graceful stop escalates on the world's write progress
	// rather than a fixed grace (issue #3436).
	Terminate(ctx context.Context, id string) error
	// HandOff asks the daemon to stop the container with the given grace (the
	// `docker stop` semantics: SIGTERM, then SIGKILL once grace runs out) and
	// returns as soon as the daemon has the request, without waiting for the exit.
	// The daemon finishes a stop whose client has gone away, so the kill no longer
	// depends on the Worker staying up (issue #3436).
	HandOff(ctx context.Context, id string, grace time.Duration) error
	// Kill force-terminates a container (SIGKILL).
	Kill(ctx context.Context, id string) error
	// Wait blocks until the container exits and returns its exit code.
	Wait(ctx context.Context, id string) (int64, error)
	// Remove deletes the container (force).
	Remove(ctx context.Context, id string) error
	// Inspect returns the labels and running state of the container with the given
	// name (the deterministic mcsd-<server-id> name). It is used to resolve a
	// create name conflict (issue #226): the driver only removes the conflicting
	// container when it carries this Worker's label and is not running. A container
	// that no longer exists returns an error.
	Inspect(ctx context.Context, name string) (ContainerInfo, error)
	// List returns the containers carrying the given label key/value pair,
	// including stopped ones, each with its Engine container State (issue #336).
	List(ctx context.Context, labelKey, labelValue string) ([]Container, error)
	// PublishedPorts returns the host interface and port the daemon published
	// each of the container's TCP ports on, and whether the container is
	// running. A port published with no host port gets one from the daemon when
	// the container starts, so the driver reads it after the start (issue
	// #4746). A container that is no longer running publishes none.
	PublishedPorts(ctx context.Context, id string) (ports []PortMapping, running bool, err error)
	// Logs opens a following stdout+stderr log stream for a running container
	// (FR-MON-2). The returned reader carries Docker's multiplexed stream frames
	// (non-TTY); the caller demuxes them. Closing the reader ends the follow.
	//
	// Cancelling ctx must release both the open and any read of the returned
	// reader, whether in progress or still to come, even when the daemon stalls:
	// the install supervisor cancels a follow that has not ended by its drain bound
	// and then waits for it to return with no bound of its own (issue #3667).
	Logs(ctx context.Context, id string) (io.ReadCloser, error)
	// Stats reads a one-shot resource sample for a running container (FR-MON-3).
	Stats(ctx context.Context, id string) (ContainerStats, error)
}

// ContainerStats is a one-shot resource sample from the Engine stats endpoint
// (FR-MON-3). Fields the daemon does not report are zero.
type ContainerStats struct {
	// CPUMillis is CPU usage in thousandths of a core, derived from the cpu/
	// precpu deltas the stats endpoint reports.
	CPUMillis uint32
	// MemoryBytes is the memory the container holds, not counting its inactive
	// file cache (the figure `docker stats` shows).
	MemoryBytes uint64
}

// CreateSpec describes a container to create. Only the fields the driver sets are
// modelled. Memory is enforced as a hard container limit (issue #707); CPU is a
// soft per-server relative share (issue #724); disk limits remain deferred.
type CreateSpec struct {
	Name       string
	Image      string
	Cmd        []string
	WorkingDir string
	// Binds are host:container bind-mount specs.
	Binds []string
	// Ports are the container→host port publications.
	Ports []PortMapping
	// Network is the user-defined Docker network the container attaches to. Empty
	// leaves the container on the default bridge (issue #218).
	Network string
	// Labels are attached for identification and the orphan sweep.
	Labels map[string]string
	// MemoryLimitBytes is the hard container memory ceiling in bytes, derived from
	// InstanceSpec.MemoryLimitMB (MiB→bytes). It sets both the host-config Memory
	// and MemorySwap, so the container gets no swap beyond it (issue #4819). Zero
	// leaves the container unconstrained, preserving the pre-#707 behavior. The
	// JVM heap (`-Xmx`) is derived to sit safely below this ceiling (issue #706),
	// so the kernel OOM killer caps a runaway server at the container boundary
	// rather than starving the host.
	MemoryLimitBytes int64
	// CPUShares is the container's relative CPU weight, derived from
	// InstanceSpec.CPUMillis (1024 shares = 1 core). It is a SOFT share that only
	// arbitrates contention — never a hard quota — so MC tick latency is not
	// throttled (issue #724). An unset allocation (CPUMillis == 0) falls back to
	// the fixed default weight (issue #518).
	CPUShares int64
	// User is the numeric "uid:gid" the container's process runs as, CapDrop the
	// capabilities removed from its default set, and SecurityOpt the Engine
	// security options. The driver sets all three on every container it creates
	// (Driver.createServerContainer, issues #2600 and #3343); empty leaves the
	// Engine defaults (the image's user, the full default capability set, a process
	// that may gain privileges through a setuid or file-capability binary).
	User        string
	CapDrop     []string
	SecurityOpt []string
	// PidsLimit caps the container's tasks (processes and threads), ReadonlyRootfs
	// makes its root filesystem read-only, and Tmpfs maps the paths mounted as a
	// tmpfs to their mount options. The driver sets them on every container it
	// creates too (issue #3369); zero values leave the Engine defaults (no task
	// limit, a writable root filesystem, no tmpfs).
	PidsLimit      int64
	ReadonlyRootfs bool
	Tmpfs          map[string]string
	// LogConfig is the container's log driver and its options. The driver sets a
	// bounded json-file log on every container it creates (issue #4150); nil
	// leaves the daemon's default driver and log-opts.
	LogConfig *LogConfig
}

// LogConfig is a container's log driver (Type) and that driver's options
// (Config), in the shape of the Engine's HostConfig.LogConfig.
type LogConfig struct {
	Type   string            `json:"Type"`
	Config map[string]string `json:"Config,omitempty"`
}

// PortMapping publishes a container TCP port on a host interface/port. An empty
// HostPort leaves the daemon to pick a free one when the container starts (issue
// #4746).
type PortMapping struct {
	ContainerPort string
	HostIP        string
	HostPort      string
}

// Container is a listed container: its id, name, and state, used by the orphan
// sweep. State is the Engine's container state string ("running", "exited",
// "created", ...); the sweep gracefully stops a "running" orphan before removing
// it so the MC server's SIGTERM shutdown hook can save (issue #336).
type Container struct {
	ID    string
	Name  string
	State string
	// Labels are the container's labels, the ones labels() attached at create.
	// The sweep reads the Minecraft version from them (issue #3116).
	Labels map[string]string
	// WorkingDir is the host directory bind-mounted at the container's working
	// directory (containerWorkDir): the server's working set, whose world the sweep
	// watches while it stops the container (issue #3445). Empty when the container
	// has no such mount.
	WorkingDir string
	// Ports are the container's TCP ports the daemon published on the host. With
	// no network the sweep dials an orphan's RCON at its host port (issue #4746).
	Ports []PortMapping
}

// ContainerInfo is the subset of a container inspection the driver needs to
// resolve a create name conflict (issue #226): the id to remove it, the labels
// to confirm it is this Worker's, and whether it is running. OOMKilled is the
// daemon's record that the kernel OOM-killed a process in the container, and
// ExitCode the exit status of an exited one; the install supervisor reads both to
// explain a failed Forge install (issue #1093).
type ContainerInfo struct {
	ID        string
	Labels    map[string]string
	Running   bool
	OOMKilled bool
	ExitCode  int64
}
