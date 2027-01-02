package session

import (
	"context"
	"errors"
	"fmt"
	"time"
)

// Capabilities is what the Worker advertises at registration (FR-WRK-1,
// CONTROL_PLANE.md Section 4.1). It is a domain value; the adapter maps it onto
// the wire WorkerCapabilities message.
type Capabilities struct {
	WorkerID      string
	WorkerVersion string
	Drivers       []string
	MaxServers    uint32
	// HeldServers is the set of working sets this Worker already holds in its
	// persistent local scratch at registration, each tagged with the generation the
	// local working set is at. The adapter maps it onto the wire
	// Register.held_servers; the API uses it to skip the destructive hydrate on a
	// same-worker restart ONLY when the held generation is fresh enough (a hydrate
	// would clobber the Worker's live, newer working set with the last authoritative
	// snapshot).
	HeldServers []HeldServer
	// UnheldScratchServerIDs lists the servers whose scratch dir exists but holds
	// no working set: empty, or holding only the generation marker.
	// The adapter maps it onto the wire Register.unheld_scratch_server_ids. The
	// API only checks them for a delete, so a deleted one's dir is removed at
	// registration, after any container a failed start left behind is ended.
	UnheldScratchServerIDs []string
	// Resources advertises the host's hardware resources (CPU cores and total
	// memory) for the API's placement logic (FR-WRK-3). When
	// MemoryBytes is 0 the API skips the memory hard-gate, so this must be
	// populated from the actual host values at startup.
	Resources HostResources
}

// HostResources is a coarse description of a Worker host's hardware resources,
// used by the API's placement logic to enforce memory/CPU gates.
type HostResources struct {
	// CPUCores is the number of logical CPUs available to the Worker.
	CPUCores uint32
	// MemoryBytes is the total physical memory available to the Worker.
	MemoryBytes uint64
}

// HeldServer is one working set this Worker holds in local scratch, with the
// generation it is at. The adapter maps it onto the wire HeldServer
// message; the generation is the authoritative store generation the working set
// was last hydrated from or snapshotted to. Torn says the Worker holds a verdict
// that the set is torn: it neither launches the set nor hydrates
// over it.
type HeldServer struct {
	ServerID   string
	Generation uint64
	Torn       bool
}

// RegisterAck is the API's answer to a Register (CONTROL_PLANE.md Section 4.1).
type RegisterAck struct {
	HeartbeatInterval time.Duration
	// TransferDeadline bounds a hydrate download and a whole snapshot command
	// Worker-side. The API derives it from its
	// hydrate/snapshot budgets plus a margin, so it is always >= the API budget:
	// the API-side timeout fires first and this is the cleanup backstop that
	// closes the unbounded-upload case. A non-positive value leaves the transfer
	// unbounded.
	TransferDeadline time.Duration
	// UnknownHeldServerIDs is the subset of Register.held_servers and
	// Register.unheld_scratch_server_ids whose server no longer exists in the API
	// (deleted while the scratch was live). The Worker
	// reclaims the scratch dir and .hydrate-<id>-* leftovers for each id listed
	// here. .displaced-<id> trees are NOT reclaimed. An empty list
	// means nothing to reclaim.
	UnknownHeldServerIDs []string
}

// Command is an inbound API command, reduced to the fields the session and its
// CommandHandler need (CONTROL_PLANE.md Section 5). Every kind IsHandledKind
// lists is dispatched to the handler. An unset command oneof is answered with an
// "unsupported" CommandResult, never silently dropped.
type Command struct {
	CommandID string
	ServerID  string
	// Kind is the command name, both for logging and for dispatch
	// (e.g. "StartServer"); empty when the command oneof is unset.
	Kind string
	// Driver is the requested execution backend for StartServer.
	Driver string
	// LaunchMode is the requested launch shape for StartServer. It is
	// the wire LaunchMode name ("jar" / "forge-argsfile" / "neoforge-argsfile");
	// empty (an unset field) is treated as the JAR launch.
	LaunchMode string
	// JarRelpath is the server JAR path for StartServer (relative to the working
	// set).
	JarRelpath string
	// MinecraftVersion drives Java runtime selection for StartServer, and the
	// charset server.properties is read in for RCON.
	MinecraftVersion string
	// MemoryLimitBytes is the per-server memory ceiling for StartServer (the
	// operator-declared limit). 0 means unset — the driver picks a
	// default heap. The instance manager converts it to MiB for the InstanceSpec.
	MemoryLimitBytes uint64
	// CPUMillis is the per-server CPU allocation in millicores for StartServer (the
	// operator-declared soft share). 0 means unset — the driver applies
	// its default weight. Carried as-is onto the InstanceSpec; no derivation.
	CPUMillis uint32
	// Force skips the graceful path for StopServer.
	Force bool
	// Line is the console/RCON line for ServerCommand.
	Line string
	// TransferURL addresses the API HTTP data plane for a HydrateTrigger /
	// SnapshotTrigger; the bulk bytes move there, off this stream (Section 5).
	TransferURL string
	// TransferToken is the short-lived credential authorizing one transfer.
	TransferToken string
	// Final marks a SnapshotTrigger as a stop's final snapshot. A
	// stopped-id snapshot that carries it first ends what the driver's failed
	// starts left running for the server; one without it ends nothing.
	Final bool
	// Path is the working-set-relative path for ReadFile / EditFile
	// (ARCHITECTURE.md Section 7.2).
	Path string
	// Content is the bytes to write for EditFile.
	Content []byte
	// LaunchEdits are the files a StartServer or RestartServer writes into the
	// working set right before it launches; empty writes nothing.
	LaunchEdits []FileEdit
	// PropertiesSeed is the server.properties seed a StartServer applies to the
	// working set before it launches: whole when the set has none, and over a
	// regular file as its port, RCON and resource-pack lines, the file's
	// resource-pack keys it has no line for dropped. Empty writes nothing. A
	// RestartServer's relaunch applies its own on the same terms, or its
	// start's when it carries none. It holds the RCON password, so it is never
	// logged.
	PropertiesSeed []byte
	// TunnelEndpoint is the relay tunnel endpoint to dial for a TunnelDial,
	// host:port (RELAY.md Section 5).
	TunnelEndpoint string
	// TunnelToken is the single-use session token presented to the relay after the
	// TLS handshake for a TunnelDial (RELAY.md Section 5).
	TunnelToken string
	// TunnelCAPEM is the optional PEM CA bundle to verify the relay's tunnel
	// certificate for a TunnelDial; empty means system roots (RELAY.md Section 5).
	TunnelCAPEM string
	// BedrockRelayEndpoint is the relay's Bedrock tunnel endpoint to dial for an
	// OpenBedrockTunnel, host:port (docs/app/BEDROCK_TUNNEL.md Section 3).
	BedrockRelayEndpoint string
	// BedrockPort is the public UDP port the relay binds for this server for an
	// OpenBedrockTunnel (docs/app/BEDROCK_TUNNEL.md Section 3).
	BedrockPort uint32
	// BedrockToken is the credential presented on the Worker's QUIC dial-out for
	// an OpenBedrockTunnel; unlike TunnelToken it is valid for the whole tunnel
	// lifetime, not single-use (docs/app/BEDROCK_TUNNEL.md Section 3).
	BedrockToken string
	// BedrockCAPEM is the optional PEM CA bundle to verify the relay's Bedrock
	// tunnel QUIC certificate for an OpenBedrockTunnel; empty means system roots
	// (docs/app/BEDROCK_TUNNEL.md Section 4).
	BedrockCAPEM string
	// ExpiresAfter is how long the session may hold the command before it starts
	// executing it, measured from when the receive loop received it.
	// A command still waiting in its lane or for a cap slot when this
	// runs out is answered CommandErrorExpired and never reaches the handler.
	// Zero (the wire field unset) means the command never expires.
	ExpiresAfter time.Duration
}

// FileEdit is one file a launch writes into the working set before it starts
// the process, written as an EditFile is.
type FileEdit struct {
	Path    string
	Content []byte
}

// CommandResult answers a Command. A failure carries an ErrorCode and message;
// a ServerCommand success carries Output, a ReadFile success carries
// FileContent, and a ListFiles success carries FileListing
// (CONTROL_PLANE.md Section 7).
type CommandResult struct {
	CommandID    string
	Success      bool
	Output       string
	FileContent  []byte
	FileListing  *FileListing
	ErrorCode    CommandErrorCode
	ErrorMessage string
	// FileAccessReason refines a CommandErrorFileAccessDenied failure into the
	// specific condition (is-a-directory, symlink refusal, oversized payload,
	// etc.) so the API surfaces an honest problem reason rather than collapsing
	// every file denial into "invalid path". It is meaningful only
	// when ErrorCode is CommandErrorFileAccessDenied; the zero value
	// (FileAccessReasonUnspecified) is the generic path denial.
	FileAccessReason FileAccessReason
	// HeldGeneration is the Worker's DECLARATION that it still holds this
	// server's working set locally, at this generation, now that the command has
	// finished. Set only by a HydrateTrigger or a SnapshotTrigger, and only when the
	// Worker's own generation marker was published at that value — the same
	// on-disk fact ScanHeldServers re-advertises in Register.held_servers, so the
	// declaration and the advertisement are one number, not two.
	//
	// nil means "declared nothing", which is what a snapshot that DELETED the
	// scratch (the stopped-id branch's removeScratch) and a hydrate or snapshot
	// whose marker stamp was skipped report. The API records a held
	// generation only from a non-nil value, so nil leaves its inventory stale and
	// the next start hydrates — the safe direction. A pointer, not a 0 sentinel:
	// generation 0 already means "held at an unknown generation" in
	// Register.held_servers, so "held at 0" and "nothing declared" must stay
	// distinguishable.
	HeldGeneration *uint64
	// SwapBegan says whether a failed HydrateTrigger got as far as replacing the
	// working dir: set on every CommandErrorTransferFailed the
	// hydrate handler answers, and on nothing else. True from the first rename
	// that moves the working dir aside or the new tree in; false when the
	// hydrate failed before it, and the working dir is as it was. nil means
	// "not said", which the API reads as true.
	SwapBegan *bool
	// TransferFailureReason refines a CommandErrorTransferFailed failure into the
	// condition the Worker named. The zero value
	// (TransferFailureReasonUnspecified) names none.
	TransferFailureReason TransferFailureReason
}

// FileListing is a directory listing returned by a ListFiles command. Entries is
// sorted by name. Truncated is set when the directory held more entries than the
// per-listing cap and Entries was clipped to the first of them.
type FileListing struct {
	Entries   []FileEntry
	Truncated bool
}

// FileEntry is one child of a listed directory. The API unifies it with its
// authoritative-Storage listing (name / kind / size).
type FileEntry struct {
	Name string
	Kind FileEntryKind
	Size uint64
}

// FileEntryKind is what a listed directory entry itself is, judged without
// following a link. The adapter maps each value to the generated
// enum.
type FileEntryKind int

const (
	// FileEntryKindFile is a regular file.
	FileEntryKindFile FileEntryKind = iota + 1
	// FileEntryKindDirectory is a directory.
	FileEntryKindDirectory
	// FileEntryKindSymlink is a symbolic link, dangling or not.
	FileEntryKindSymlink
	// FileEntryKindOther is a FIFO, socket or device.
	FileEntryKindOther
)

// CommandErrorCode mirrors the wire CommandErrorCode classes the session can
// emit (CONTROL_PLANE.md Section 7); the adapter maps each to the generated enum.
type CommandErrorCode int

const (
	// CommandErrorInternal is the unclassified-failure code (also used for the
	// not-yet-supported commands).
	CommandErrorInternal CommandErrorCode = iota
	// CommandErrorServerNotFound marks a command targeting a server unknown to
	// this Worker.
	CommandErrorServerNotFound
	// CommandErrorInvalidState marks a command invalid for the current state.
	CommandErrorInvalidState
	// CommandErrorDriverUnavailable marks a requested driver this Worker does not
	// offer.
	CommandErrorDriverUnavailable
	// CommandErrorTransferFailed marks a failed hydrate/snapshot data-plane
	// transfer (CONTROL_PLANE.md Section 7).
	CommandErrorTransferFailed
	// CommandErrorFileAccessDenied marks a rejected file access: a traversal-unsafe
	// path or an oversized read/edit (FR-FILE-4, CONTROL_PLANE.md Section 7).
	CommandErrorFileAccessDenied
	// CommandErrorPortConflict marks a StartServer or a RestartServer's relaunch
	// whose driver could not publish a host port already in use. The container
	// driver classifies it from the docker start error, whose text the result
	// message quotes.
	CommandErrorPortConflict
	// CommandErrorImageMissing marks a StartServer or a RestartServer's relaunch
	// whose driver could not find or pull the server's container image. The
	// container driver classifies it from the docker create error, whose text the
	// result message quotes.
	CommandErrorImageMissing
	// CommandErrorBusy marks a command refused because another mutating lifecycle
	// command is already in flight for the id.
	// Distinct from CommandErrorInvalidState: the in-flight command's outcome is
	// not yet known, so the API must keep its assignment/intent and retry on a
	// later tick rather than converge an observed state.
	CommandErrorBusy
	// CommandErrorCommandDropped marks a ServerCommand the game server's RCON
	// listener dropped: it closed the connection after the command was written,
	// without replying. Distinct from CommandErrorInternal so the
	// user can tell a dropped command from a server that cannot be reached.
	CommandErrorCommandDropped
	// CommandErrorServerPropertiesUnreadable marks a command that failed because the
	// server's server.properties is not a regular file or is too large to read:
	// a StartServer, a RestartServer's relaunch, a ServerCommand or a
	// running SnapshotTrigger. Distinct from CommandErrorInternal so the user is
	// told to restore a regular file.
	CommandErrorServerPropertiesUnreadable
	// CommandErrorExpired marks a command the session did not execute because its
	// ExpiresAfter budget ran out while it waited in its lane or for a cap slot.
	// The API has stopped waiting for it, or is about to. The command was
	// definitively not applied. The session emits it, never the handler.
	CommandErrorExpired
	// CommandErrorUnavailable marks a command the Worker could not apply because
	// its execution backend did not answer a bounded call in time, or because a
	// process of the server that no instance tracks could not be ended or ruled
	// out. Distinct from CommandErrorBusy: no other command
	// holds the id, so the refusal does not clear once one settles. The API retries
	// it under its backoff.
	CommandErrorUnavailable
	// CommandErrorWorkingSetTorn marks a StartServer, a RestartServer's relaunch or
	// a HydrateTrigger refused because the server's working set is torn:
	// a region check of the set at rest found a corrupt region file, now or
	// earlier. No retry succeeds until an operator has removed the set.
	CommandErrorWorkingSetTorn
)

// String renders the error code as a stable name for logs.
func (c CommandErrorCode) String() string {
	switch c {
	case CommandErrorInternal:
		return "internal"
	case CommandErrorServerNotFound:
		return "server_not_found"
	case CommandErrorInvalidState:
		return "invalid_state"
	case CommandErrorDriverUnavailable:
		return "driver_unavailable"
	case CommandErrorTransferFailed:
		return "transfer_failed"
	case CommandErrorFileAccessDenied:
		return "file_access_denied"
	case CommandErrorPortConflict:
		return "port_conflict"
	case CommandErrorImageMissing:
		return "image_missing"
	case CommandErrorBusy:
		return "busy"
	case CommandErrorCommandDropped:
		return "command_dropped"
	case CommandErrorServerPropertiesUnreadable:
		return "server_properties_unreadable"
	case CommandErrorExpired:
		return "expired"
	case CommandErrorUnavailable:
		return "unavailable"
	case CommandErrorWorkingSetTorn:
		return "working_set_torn"
	default:
		return fmt.Sprintf("CommandErrorCode(%d)", int(c))
	}
}

// FileAccessReason refines a CommandErrorFileAccessDenied failure.
// The Worker emits CommandErrorFileAccessDenied for several conditions that are NOT
// path-syntax problems; this value carries which one so the adapter sets the
// wire FileAccessReason and the API maps each to an honest problem reason. The
// adapter maps each value to the generated enum.
type FileAccessReason int

const (
	// FileAccessReasonUnspecified is the zero value: a generic path denial (a
	// traversal-unsafe path, or a resolution refusal that is not one of the
	// refined cases below), an edit whose path is too deep or too long to
	// snapshot, or a read of a FIFO, socket or device. The API maps it to 422
	// invalid_path.
	FileAccessReasonUnspecified FileAccessReason = iota
	// FileAccessReasonIsADirectory marks a read/edit whose path is a directory.
	FileAccessReasonIsADirectory
	// FileAccessReasonNotADirectory marks a list whose path is a regular file.
	FileAccessReasonNotADirectory
	// FileAccessReasonSymlinkRefused marks a refused final/intermediate symlink.
	FileAccessReasonSymlinkRefused
	// FileAccessReasonPayloadTooLarge marks an oversized read result or edit
	// payload (the control-plane file cap).
	FileAccessReasonPayloadTooLarge
)

// String renders the file-access reason as a stable name for logs.
func (r FileAccessReason) String() string {
	switch r {
	case FileAccessReasonUnspecified:
		return "unspecified"
	case FileAccessReasonIsADirectory:
		return "is_a_directory"
	case FileAccessReasonNotADirectory:
		return "not_a_directory"
	case FileAccessReasonSymlinkRefused:
		return "symlink_refused"
	case FileAccessReasonPayloadTooLarge:
		return "payload_too_large"
	default:
		return fmt.Sprintf("FileAccessReason(%d)", int(r))
	}
}

// TransferFailureReason refines a CommandErrorTransferFailed failure.
// The adapter maps each value to the generated enum.
type TransferFailureReason int

const (
	// TransferFailureReasonUnspecified is the zero value: a transfer failure the
	// Worker does not name.
	TransferFailureReasonUnspecified TransferFailureReason = iota
	// TransferFailureReasonMemberNameRefused marks a hydrate that refused the
	// stored working set because it holds a member the snapshot walk would refuse
	// to pack, and a snapshot refused for such a member
	// (scratchformat.ErrMemberNameRefused).
	TransferFailureReasonMemberNameRefused
	// TransferFailureReasonWorkingSetCorrupt marks a snapshot refused because the
	// pre-pack region check found corrupt region files.
	TransferFailureReasonWorkingSetCorrupt
)

// StatusEvent is an observed server-state transition the session emits as a
// StatusChange event (CONTROL_PLANE.md Section 6). State is the wire state name
// (e.g. "running"); the adapter maps it to the generated ServerState enum.
// CrashReason is likewise the wire crash-reason name (e.g.
// "forge_install_failed"), empty for an unclassified transition.
type StatusEvent struct {
	ServerID    string
	State       string
	Detail      string
	CrashReason string
}

// LogStream identifies which output stream a LogEvent came from; the adapter
// maps it to the wire LogStream enum.
type LogStream int

const (
	// LogStreamStdout is the server process's standard output.
	LogStreamStdout LogStream = iota
	// LogStreamStderr is the server process's standard error.
	LogStreamStderr
)

// LogEvent is one captured line of a server's console output the session emits
// as a LogLine event (FR-MON-2). The Worker streams logs and does not store
// them.
type LogEvent struct {
	ServerID string
	Line     string
	Stream   LogStream
}

// MetricsEvent is a best-effort runtime sample the session emits as a Metrics
// event (FR-MON-3). A field the Worker cannot measure is zero; emitting at all
// signals the server is up.
type MetricsEvent struct {
	ServerID    string
	CPUMillis   uint32
	MemoryBytes uint64
	PlayerCount uint32
	// PlayerNames are the connected players' names, at most 100, when
	// PlayerNamesKnown is set. It is unset when the Worker could not read them.
	PlayerNames      []string
	PlayerNamesKnown bool
}

// CommandHandler executes the lifecycle/console commands and surfaces observed
// state transitions, log lines, and metrics. It is the application-layer
// instance manager; the session stays transport-neutral and forwards its
// results and events onto the stream.
type CommandHandler interface {
	// Handle executes cmd and returns the result keyed to cmd.CommandID. It must
	// not block on long-running work beyond the command's own semantics.
	Handle(ctx context.Context, cmd Command) CommandResult
	// Events streams observed state transitions for all managed servers. The
	// session forwards each as a StatusChange event.
	Events() <-chan StatusEvent
	// Logs streams captured console output for all managed servers. The session
	// forwards each as a LogLine event (FR-MON-2).
	Logs() <-chan LogEvent
	// Metrics streams periodic runtime samples for all running servers. The
	// session forwards each as a Metrics event (FR-MON-3).
	Metrics() <-chan MetricsEvent
}

// TransferDeadlineSetter is an optional CommandHandler capability: the session
// pushes the RegisterAck's data-plane transfer bound onto the handler after
// registration so it can apply a per-transfer deadline. It is a
// separate interface because the bound arrives from the ack, not on each
// command; a handler that does not implement it simply runs transfers unbounded.
type TransferDeadlineSetter interface {
	// SetTransferDeadline records the bound for one data-plane transfer (snapshot
	// upload / hydrate download). A non-positive value leaves transfers unbounded.
	SetTransferDeadline(d time.Duration)
}

// ScratchReclaimer is an optional CommandHandler capability: after registration
// the session hands the handler the server ids it listed, held or unheld, that the
// API reports as deleted. The handler reclaims the scratch
// dir and hydrate leftovers for each id, but NOT .displaced-<id> trees.
type ScratchReclaimer interface {
	// ReclaimDeletedScratches removes scratch dirs for server ids the API
	// confirmed no longer exist. It runs asynchronously and must not block
	// heartbeats or command dispatch.
	ReclaimDeletedScratches(serverIDs []string)
}

// StatusResyncer is an optional CommandHandler capability: after a successful
// (re-)register the session asks the handler to re-emit the current state of
// every instance it still holds. On an API restart the worker
// process stays alive with its servers running, but the API resets their
// observed state to unknown on boot; without this re-emit they sit at unknown
// for the full reconciler grace window and the relay treats them as stopped.
// Re-emitting moves them out of unknown within seconds. A handler that does not
// implement it simply skips the resync.
type StatusResyncer interface {
	// ResyncStatus re-emits a StatusChange for each currently-held instance, and
	// on the first call after boot one for each server the boot's orphan sweep
	// removed. It must be a no-op when the handler has
	// nothing to report.
	ResyncStatus()
}

// HeldServerProvider is an optional CommandHandler capability: before each
// registration the session asks the handler for the current held-server
// inventory so re-registrations advertise fresh generations instead of the
// stale boot-time snapshot. A handler that does not implement it
// keeps the original caps unchanged.
type HeldServerProvider interface {
	// HeldServers returns the working sets this Worker currently holds in its
	// local scratch, each tagged with its recorded generation.
	HeldServers() []HeldServer
}

// UnheldScratchProvider is an optional CommandHandler capability: before each
// registration the session asks the handler which scratch dirs it has that hold
// no working set. A handler that does not implement it lists none.
type UnheldScratchProvider interface {
	// UnheldScratchServerIDs returns the servers whose scratch dir exists but
	// holds no working set.
	UnheldScratchServerIDs() []string
}

// ErrMessageTooLarge is returned by a Transport Send method for a message whose
// encoded form exceeds the control-plane message limit (CONTROL_PLANE.md Section
// 3.1). Nothing was sent and the stream is intact: the caller sends something
// smaller in its place rather than tearing the session down.
var ErrMessageTooLarge = errors.New("session: message exceeds the control-plane message limit")

// Transport is the Port over a single live control-plane stream. One Transport
// value corresponds to one open Session stream; the run loop discards it on any
// error and dials a fresh one to reconnect (CONTROL_PLANE.md Section 4.4). The
// adapters layer implements it over gRPC; tests implement it in memory.
type Transport interface {
	// SendRegister sends the opening Register message; it MUST be the first
	// thing sent on a fresh stream (CONTROL_PLANE.md Section 4.1).
	SendRegister(ctx context.Context, caps Capabilities) error
	// RecvRegisterAck blocks for the API's RegisterAck.
	RecvRegisterAck(ctx context.Context) (RegisterAck, error)
	// SendHeartbeat emits one Heartbeat event (CONTROL_PLANE.md Section 4.3).
	SendHeartbeat(ctx context.Context) error
	// SendCommandResult replies to an inbound command.
	SendCommandResult(ctx context.Context, result CommandResult) error
	// SendStatusChange emits one StatusChange event (CONTROL_PLANE.md Section 6).
	SendStatusChange(ctx context.Context, event StatusEvent) error
	// SendLogLine emits one LogLine event (FR-MON-2).
	SendLogLine(ctx context.Context, event LogEvent) error
	// SendMetrics emits one Metrics event (FR-MON-3).
	SendMetrics(ctx context.Context, event MetricsEvent) error
	// RecvCommand blocks for the next inbound API command. It returns an error
	// when the stream ends (clean close or transport failure).
	RecvCommand(ctx context.Context) (Command, error)
	// Close releases the stream.
	Close() error
}

// Dialer opens a fresh Transport (one Session stream). The run loop calls it on
// startup and on every reconnect.
type Dialer interface {
	Dial(ctx context.Context) (Transport, error)
}

// Clock is the injectable time source so the heartbeat cadence and backoff are
// tested with a fake clock rather than wall time (TESTING.md Section 4).
type Clock interface {
	// Now reports the current time.
	Now() time.Time
	// After returns a channel that fires once after d elapses, like time.After.
	After(d time.Duration) <-chan time.Time
	// NewTimer returns a persistent, resettable timer (like time.NewTimer). The
	// heartbeat deadline uses it so the cadence stays independent of event traffic:
	// the timer is armed once and reset only after a heartbeat is sent, rather than
	// re-armed via After on every select iteration.
	NewTimer(d time.Duration) Timer
}

// Timer is a single-shot deadline that can be re-armed, mirroring time.Timer.
// It is the seam that keeps the heartbeat cadence deterministic under a fake
// clock while staying independent of inbound event traffic.
type Timer interface {
	// C is the channel on which the tick is delivered when the deadline elapses.
	// Unlike After, the channel is stable across Reset.
	C() <-chan time.Time
	// Reset re-arms the timer to fire after d. It is called only after a heartbeat
	// is sent, so other message types never re-arm the deadline.
	Reset(d time.Duration)
	// Stop halts the timer when the session tears down.
	Stop()
}
