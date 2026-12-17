// Package controlplane is the gRPC adapter for the Worker's control-plane
// session Port (internal/domain/session). It dials the API, attaches the Worker
// credential, opens the bidirectional Session stream, and translates between the
// domain's transport-neutral types and the generated control-plane messages.
//
// Authentication: the Worker credential travels as gRPC call metadata
// ("authorization: Bearer <credential>"), not as a proto field — the Register
// message carries no credential (CONTROL_PLANE.md Sections 2 and 4.1; the
// credential is configuration, Section 6.1). Transport security (TLS/mTLS) sits
// below this contract; the wiring layer builds the gRPC credentials (cmd/worker
// dial).
package controlplane

import (
	"context"
	"fmt"
	"strings"
	"sync/atomic"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/timestamppb"

	controlplanev1 "github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/controlplane/mcsd/controlplane/v1"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// authMetadataKey is the metadata key carrying the Worker credential. The API's
// control-plane server reads it to authenticate the stream.
const authMetadataKey = "authorization"

// MaxMessageBytes is the largest encoded control-plane message either side sends
// or accepts, inclusive (CONTROL_PLANE.md Section 3.1). It is the file cap
// (instancemanager.MaxFileBytes, 4 MiB) plus 64 KiB for the envelope and the
// path, so a ReadFile result or an EditFile command at exactly the cap fits. The
// API holds the same number; both are pinned to
// proto/contract/control_plane_limits.json by a test on each side.
const MaxMessageBytes = 4*1024*1024 + 64*1024

// MessageSizeDialOption sets MaxMessageBytes as the connection's gRPC send and
// receive limit. gRPC-Go's defaults are 4 MiB to receive — 4 MiB of file plus
// its envelope did not fit, and the refused Recv ended the whole Session — and
// unlimited to send, which left the API's receive limit as the only bound.
func MessageSizeDialOption() grpc.DialOption {
	return grpc.WithDefaultCallOptions(
		grpc.MaxCallRecvMsgSize(MaxMessageBytes),
		grpc.MaxCallSendMsgSize(MaxMessageBytes),
	)
}

// registerAckTimeout bounds how long RecvRegisterAck waits for the API's opening
// RegisterAck (CONTROL_PLANE.md Section 4.1). Without it, an API that accepts the
// stream but never acks would wedge the run loop until process shutdown: the run
// loop blocks in RecvRegisterAck before it ever reaches the serve/heartbeat loop,
// so nothing else can notice the stall or tear the stream down (issue #786). The
// value is generous against a slow-but-live API yet far below any operator's
// patience for a stuck Worker. There is no transport-timeout config knob today
// (config.go carries none), and inventing one for an internal failsafe is not
// warranted; it is a package var rather than a const only so tests can lower it.
// The API ends a registration its database has not served within a third of it
// (issue #4050), so it is pinned to proto/contract/control_plane_limits.json by a
// test on each side.
var registerAckTimeout = 30 * time.Second

// sendStallTimeout bounds how long a single stream.Send may block before the
// transport is torn down. Under sustained backpressure (log flood, slow-reading
// API) a Send can wedge on a full HTTP/2 flow-control window. While blocked,
// heartbeats cannot be sent; if the stall outlasts the API's heartbeat timeout
// the watchdog kills the session. sendBounded wraps every Send with this
// deadline so a stalled write surfaces as an error and triggers a reconnect
// instead of a silent session kill (issue #1714). Package var so tests can
// lower it.
var sendStallTimeout = 10 * time.Second

// Dialer opens a fresh Session stream per Dial, implementing session.Dialer.
type Dialer struct {
	conn       grpc.ClientConnInterface
	credential string
	clock      session.Clock
}

// NewDialer builds a Dialer over an established client connection. The
// credential is attached to every stream's metadata; clock stamps emitted_at.
func NewDialer(conn grpc.ClientConnInterface, credential string, clock session.Clock) *Dialer {
	return &Dialer{conn: conn, credential: credential, clock: clock}
}

// Dial opens the bidirectional Session stream and returns it as a
// session.Transport. The credential is injected as outgoing metadata on the
// stream context.
func (d *Dialer) Dial(ctx context.Context) (session.Transport, error) {
	client := controlplanev1.NewWorkerServiceClient(d.conn)
	// The stream rides a per-stream cancellable context, not the long-lived Run
	// ctx directly, so Close can cancel it and unblock a Recv that is otherwise
	// stranded — RecvCommand's stream.Recv ignores the ctx it is passed and waits
	// only on this stream context (issue #786).
	streamCtx, cancel := context.WithCancel(ctx)
	authCtx := metadata.AppendToOutgoingContext(streamCtx, authMetadataKey, "Bearer "+d.credential)

	stream, err := client.Session(authCtx)
	if err != nil {
		cancel()
		return nil, fmt.Errorf("controlplane: open session: %w", classify(err))
	}
	return &transport{stream: stream, clock: d.clock, cancel: cancel}, nil
}

// transport adapts one open Session stream to session.Transport.
//
// The per-call ctx on the Send methods is deliberately unused (issue #1709):
// in gRPC-Go a stream send's blocking is governed by the stream-lifetime
// context fixed at Dial, not a per-send deadline, and a small send "succeeds"
// locally once buffered into the HTTP/2 transport regardless of any deadline —
// so a per-send timeout cannot detect a silently dead path. That is instead
// the job of client-side keepalive on the underlying connection (cmd/worker
// dial): it closes the dead transport, which errors the pending and subsequent
// Send/Recv calls so the run loop tears down the stream and reconnects.
//
// However, keepalive cannot detect a live-but-window-exhausted path: the
// connection is healthy, but the HTTP/2 flow-control window is full so Send
// blocks indefinitely. sendBounded wraps every Send with an internal stall
// watchdog (sendStallTimeout) that cancels the stream when a single send
// exceeds the deadline, surfacing the stall as an error (issue #1714).
type transport struct {
	stream controlplanev1.WorkerService_SessionClient
	clock  session.Clock
	// cancel tears down the per-stream context; Close calls it after CloseSend so
	// an in-flight Recv returns instead of lingering (issue #786).
	cancel context.CancelFunc
}

func (t *transport) SendRegister(_ context.Context, caps session.Capabilities) error {
	msg := &controlplanev1.WorkerMessage{
		CorrelationId: uuid.New().String(),
		EmittedAt:     timestamppb.New(t.clock.Now()),
		Payload: &controlplanev1.WorkerMessage_Register{
			Register: &controlplanev1.Register{
				WorkerId:      caps.WorkerID,
				WorkerVersion: caps.WorkerVersion,
				// held_servers advertises the working sets this Worker already holds,
				// each with its generation, so the API skips a destructive hydrate on a
				// same-worker restart only when the held generation is fresh (#763).
				HeldServers: mapHeldServers(caps.HeldServers),
				// unheld_scratch_server_ids lists the scratch dirs that hold no working
				// set; the API only checks them for a delete (#3794).
				UnheldScratchServerIds: caps.UnheldScratchServerIDs,
				Capabilities: &controlplanev1.WorkerCapabilities{
					Drivers:    mapDrivers(caps.Drivers),
					MaxServers: caps.MaxServers,
					Resources: &controlplanev1.HostResources{
						CpuCores:    caps.Resources.CPUCores,
						MemoryBytes: caps.Resources.MemoryBytes,
					},
				},
			},
		},
	}
	if err := t.sendBounded(msg); err != nil {
		return fmt.Errorf("controlplane: send register: %w", err)
	}
	return nil
}

func (t *transport) RecvRegisterAck(_ context.Context) (session.RegisterAck, error) {
	// Bound the wait: an API that opens the stream but never acks must not wedge
	// the run loop forever (issue #786). The timer cancels the stream context,
	// which unblocks the pending stream.Recv with a context error.
	//
	// settled decides which of the two paths owns the outcome when the ack lands
	// exactly at the deadline (issue #2020): a tick already buffered in the timer
	// channel cannot be retracted by Stop, and closing done does not stop the
	// watcher from taking the deadline arm. Whichever path wins this single CAS
	// wins the race — the watcher cancels only if it wins, and an ack that loses
	// is reported as a timeout rather than returned on a context this call no
	// longer owns.
	var settled atomic.Bool
	deadline := t.clock.NewTimer(registerAckTimeout)
	defer deadline.Stop()
	done := make(chan struct{})
	defer close(done)
	go func() {
		select {
		case <-deadline.C():
			if settled.CompareAndSwap(false, true) {
				t.cancel()
			}
		case <-done:
		}
	}()

	msg, err := t.recvClassified()
	if err != nil {
		return session.RegisterAck{}, fmt.Errorf("controlplane: recv register ack: %w", err)
	}
	if !settled.CompareAndSwap(false, true) {
		return session.RegisterAck{}, fmt.Errorf("controlplane: recv register ack: no ack within %s", registerAckTimeout)
	}
	ack := msg.GetRegisterAck()
	if ack == nil {
		return session.RegisterAck{}, fmt.Errorf("controlplane: first API message was not a RegisterAck")
	}
	return session.RegisterAck{
		HeartbeatInterval:    ack.GetHeartbeatInterval().AsDuration(),
		TransferDeadline:     ack.GetTransferDeadline().AsDuration(),
		UnknownHeldServerIDs: ack.GetUnknownHeldServerIds(),
	}, nil
}

func (t *transport) SendHeartbeat(_ context.Context) error {
	msg := &controlplanev1.WorkerMessage{
		CorrelationId: uuid.New().String(),
		EmittedAt:     timestamppb.New(t.clock.Now()),
		Payload: &controlplanev1.WorkerMessage_Event{
			Event: &controlplanev1.Event{
				Event: &controlplanev1.Event_Heartbeat{Heartbeat: &controlplanev1.Heartbeat{}},
			},
		},
	}
	if err := t.sendBounded(msg); err != nil {
		return fmt.Errorf("controlplane: send heartbeat: %w", err)
	}
	return nil
}

func (t *transport) SendCommandResult(_ context.Context, result session.CommandResult) error {
	// held_generation rides alongside the result oneof rather than in it: it is not
	// a command's OUTPUT but the Worker's declaration about its own local scratch
	// (issue #2481), and it is carried through verbatim — nil stays absent, so a
	// snapshot that GC'd the scratch or skipped its marker stamp declares nothing
	// and the API keeps hydrating.
	cr := &controlplanev1.CommandResult{Success: result.Success, HeldGeneration: result.HeldGeneration}
	if result.Success {
		// A successful ServerCommand carries its console output, a ReadFile its
		// bytes, and a ListFiles its directory listing (mutually exclusive); other
		// successes have no payload (CONTROL_PLANE.md Section 5). FileListing and
		// FileContent are checked first so an empty listing / empty file (non-nil
		// but zero-length) still rides its own arm of the result oneof.
		switch {
		case result.FileListing != nil:
			cr.Result = &controlplanev1.CommandResult_FileListing{
				FileListing: toFileListing(result.FileListing),
			}
		case result.FileContent != nil:
			cr.Result = &controlplanev1.CommandResult_FileContent{FileContent: result.FileContent}
		case result.Output != "":
			// The console output is the game server's text (escapeText).
			cr.Result = &controlplanev1.CommandResult_CommandOutput{CommandOutput: escapeText(result.Output)}
		}
	} else {
		cr.Error = &controlplanev1.CommandError{
			Code: mapErrorCode(result.ErrorCode),
			// The message can quote a file name or a daemon's text (escapeText,
			// issue #4604).
			Message: escapeText(result.ErrorMessage),
			// FileAccessReason refines a FILE_ACCESS_DENIED failure (issue #548);
			// it is UNSPECIFIED for every other code, the proto3 default.
			FileAccessReason: mapFileAccessReason(result.FileAccessReason),
			// SwapBegan is carried through verbatim (issue #4041): nil stays
			// absent, which the API reads as "may have begun".
			SwapBegan: result.SwapBegan,
			// TransferFailureReason refines a TRANSFER_FAILED failure (issue
			// #3976); it is UNSPECIFIED for every other code.
			TransferFailureReason: mapTransferFailureReason(result.TransferFailureReason),
		}
	}
	msg := &controlplanev1.WorkerMessage{
		// correlation_id MUST equal the originating command_id (CONTROL_PLANE.md
		// Section 3) so the API pairs the result to its command.
		CorrelationId: result.CommandID,
		EmittedAt:     timestamppb.New(t.clock.Now()),
		Payload:       &controlplanev1.WorkerMessage_CommandResult{CommandResult: cr},
	}
	if err := t.sendBounded(msg); err != nil {
		return fmt.Errorf("controlplane: send command result: %w", err)
	}
	return nil
}

// SendStatusChange sends a status change. Its detail is made valid UTF-8 first:
// it can carry text from outside the Worker, such as a Docker error body cut at
// a byte limit, and gRPC refuses to marshal a proto string that is not valid
// UTF-8 and ends the stream. The session sends a change whose send failed again
// first on the next session (issue #3746), so a send must not fail on content.
func (t *transport) SendStatusChange(_ context.Context, event session.StatusEvent) error {
	msg := &controlplanev1.WorkerMessage{
		CorrelationId: uuid.New().String(),
		EmittedAt:     timestamppb.New(t.clock.Now()),
		Payload: &controlplanev1.WorkerMessage_Event{
			Event: &controlplanev1.Event{
				ServerId: event.ServerID,
				Event: &controlplanev1.Event_StatusChange{
					StatusChange: &controlplanev1.StatusChange{
						State:       mapServerState(event.State),
						Detail:      strings.ToValidUTF8(event.Detail, "\uFFFD"),
						CrashReason: mapCrashReason(event.CrashReason),
					},
				},
			},
		},
	}
	if err := t.sendBounded(msg); err != nil {
		return fmt.Errorf("controlplane: send status change: %w", err)
	}
	return nil
}

func (t *transport) SendLogLine(_ context.Context, event session.LogEvent) error {
	msg := &controlplanev1.WorkerMessage{
		CorrelationId: uuid.New().String(),
		EmittedAt:     timestamppb.New(t.clock.Now()),
		Payload: &controlplanev1.WorkerMessage_Event{
			Event: &controlplanev1.Event{
				ServerId: event.ServerID,
				Event: &controlplanev1.Event_LogLine{
					LogLine: &controlplanev1.LogLine{
						// The game server's text (escapeText, issue #4466).
						Line:   escapeText(event.Line),
						Stream: mapLogStream(event.Stream),
					},
				},
			},
		},
	}
	if err := t.sendBounded(msg); err != nil {
		return fmt.Errorf("controlplane: send log line: %w", err)
	}
	return nil
}

func (t *transport) SendMetrics(_ context.Context, event session.MetricsEvent) error {
	metrics := &controlplanev1.Metrics{
		CpuMillis:   event.CPUMillis,
		MemoryBytes: event.MemoryBytes,
		PlayerCount: event.PlayerCount,
	}
	// Set even when empty: a set, empty list is "nobody online", unset is "not
	// known". The driver lets no name through that is not valid UTF-8, which gRPC
	// would refuse to marshal (issue #4985).
	if event.PlayerNamesKnown {
		metrics.PlayerNames = &controlplanev1.PlayerNames{Names: event.PlayerNames}
	}
	msg := &controlplanev1.WorkerMessage{
		CorrelationId: uuid.New().String(),
		EmittedAt:     timestamppb.New(t.clock.Now()),
		Payload: &controlplanev1.WorkerMessage_Event{
			Event: &controlplanev1.Event{
				ServerId: event.ServerID,
				Event:    &controlplanev1.Event_Metrics{Metrics: metrics},
			},
		},
	}
	if err := t.sendBounded(msg); err != nil {
		return fmt.Errorf("controlplane: send metrics: %w", err)
	}
	return nil
}

func (t *transport) RecvCommand(_ context.Context) (session.Command, error) {
	for {
		msg, err := t.recvClassified()
		if err != nil {
			return session.Command{}, err
		}
		cmd := msg.GetApiCommand()
		if cmd == nil {
			// Ignore non-command API messages (none defined besides RegisterAck
			// today); keep reading rather than treating it as a stream error.
			continue
		}
		return toCommand(cmd), nil
	}
}

// Close releases the stream. It half-closes the send direction first (CloseSend)
// to signal a graceful end, then cancels the per-stream context so any in-flight
// Recv returns instead of lingering on a half-closed-but-not-torn-down stream
// (issue #786). The run loop discards the transport and dials a fresh stream on
// every reconnect, so there is no path that wants the stream to outlive Close;
// the cancel is therefore unconditional and immediate rather than a separate
// teardown method.
func (t *transport) Close() error {
	err := t.stream.CloseSend()
	t.cancel()
	return err
}

// classify maps a gRPC stream error to the domain's terminal/transient
// distinction. The API aborts the stream with a status code for a bad/missing
// credential or a protocol violation (a registration refusal is never carried
// in the ack; CONTROL_PLANE.md Section 4.1): those codes are terminal so the run
// loop stops instead of reconnecting forever with the same rejected input. All
// other failures (UNAVAILABLE, DEADLINE_EXCEEDED, mid-stream drops) stay
// transient and keep the backoff-reconnect path. err must be non-nil.
func classify(err error) error {
	switch status.Code(err) {
	case codes.Unauthenticated, codes.PermissionDenied, codes.FailedPrecondition, codes.InvalidArgument:
		return fmt.Errorf("%w: %w", session.ErrTerminal, err)
	default:
		return err
	}
}

// sendBounded wraps stream.Send with a stall watchdog: if the send does not
// complete within sendStallTimeout, the stream context is cancelled so the
// blocked Send returns with a context error. This prevents a single backpressured
// send from starving the heartbeat goroutine (issue #1714).
//
// settled decides which of the two paths owns the outcome when the send
// completes exactly at the deadline (issue #2397): a tick already buffered in
// the timer channel cannot be retracted by Stop, and closing done does not stop
// the watchdog from taking the deadline arm. Whichever path wins this single CAS
// wins the race — the watchdog cancels only if it wins, and a send that loses is
// reported as a stall rather than as a success on a stream this call no longer
// owns. The stall error carries no ErrTerminal, so the run loop classifies it
// transient and reconnects (session.Run), exactly as it does for a genuine stall.
//
// A message over MaxMessageBytes is refused here, unsent, with
// session.ErrMessageTooLarge: handing it to gRPC would end the stream — and with
// it every server's commands on this Worker — on either side's size limit
// (issue #3360).
func (t *transport) sendBounded(msg *controlplanev1.WorkerMessage) error {
	if size := proto.Size(msg); size > MaxMessageBytes {
		return fmt.Errorf("%w: %d bytes encoded, the limit is %d", session.ErrMessageTooLarge, size, MaxMessageBytes)
	}
	var settled atomic.Bool
	deadline := t.clock.NewTimer(sendStallTimeout)
	defer deadline.Stop()
	done := make(chan struct{})
	defer close(done)
	go func() {
		select {
		case <-deadline.C():
			if settled.CompareAndSwap(false, true) {
				t.cancel()
			}
		case <-done:
		}
	}()
	if err := t.stream.Send(msg); err != nil {
		return err
	}
	if !settled.CompareAndSwap(false, true) {
		return fmt.Errorf("send stalled: not completed within %s", sendStallTimeout)
	}
	return nil
}

// recvClassified reads the next stream message, classifying any error so the run
// loop can distinguish a terminal abort from a transient drop (see classify).
func (t *transport) recvClassified() (*controlplanev1.ApiMessage, error) {
	msg, err := t.stream.Recv()
	if err != nil {
		return nil, classify(err)
	}
	return msg, nil
}

// mapDrivers translates configured driver names to the wire enum. Unknown names
// are validated away in config; an unexpected one maps to UNSPECIFIED.
func mapDrivers(names []string) []controlplanev1.ExecutionDriverKind {
	out := make([]controlplanev1.ExecutionDriverKind, 0, len(names))
	for _, n := range names {
		switch n {
		case "container":
			out = append(out, controlplanev1.ExecutionDriverKind_EXECUTION_DRIVER_KIND_CONTAINER)
		default:
			out = append(out, controlplanev1.ExecutionDriverKind_EXECUTION_DRIVER_KIND_UNSPECIFIED)
		}
	}
	return out
}

// mapHeldServers translates the held working sets to the wire HeldServer messages
// the API reads on Register (issue #763).
func mapHeldServers(held []session.HeldServer) []*controlplanev1.HeldServer {
	out := make([]*controlplanev1.HeldServer, 0, len(held))
	for _, h := range held {
		out = append(out, &controlplanev1.HeldServer{
			ServerId:   h.ServerID,
			Generation: h.Generation,
			Torn:       h.Torn,
		})
	}
	return out
}

// mapErrorCode translates a domain error code to the wire enum (CONTROL_PLANE.md
// Section 7).
func mapErrorCode(code session.CommandErrorCode) controlplanev1.CommandErrorCode {
	switch code {
	case session.CommandErrorServerNotFound:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_SERVER_NOT_FOUND
	case session.CommandErrorInvalidState:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_INVALID_STATE
	case session.CommandErrorDriverUnavailable:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_DRIVER_UNAVAILABLE
	case session.CommandErrorTransferFailed:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_TRANSFER_FAILED
	case session.CommandErrorFileAccessDenied:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_FILE_ACCESS_DENIED
	case session.CommandErrorPortConflict:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_PORT_CONFLICT
	case session.CommandErrorImageMissing:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_IMAGE_MISSING
	case session.CommandErrorBusy:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_BUSY
	case session.CommandErrorCommandDropped:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_COMMAND_DROPPED
	case session.CommandErrorServerPropertiesUnreadable:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_SERVER_PROPERTIES_UNREADABLE
	case session.CommandErrorExpired:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_EXPIRED
	case session.CommandErrorUnavailable:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_UNAVAILABLE
	case session.CommandErrorWorkingSetTorn:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_WORKING_SET_TORN
	default:
		return controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_INTERNAL
	}
}

// mapFileAccessReason translates the domain file-access reason to the wire enum
// (issue #548). The zero value (and any unrecognized value) maps to UNSPECIFIED,
// the generic path denial.
func mapFileAccessReason(reason session.FileAccessReason) controlplanev1.FileAccessReason {
	switch reason {
	case session.FileAccessReasonIsADirectory:
		return controlplanev1.FileAccessReason_FILE_ACCESS_REASON_IS_A_DIRECTORY
	case session.FileAccessReasonNotADirectory:
		return controlplanev1.FileAccessReason_FILE_ACCESS_REASON_NOT_A_DIRECTORY
	case session.FileAccessReasonSymlinkRefused:
		return controlplanev1.FileAccessReason_FILE_ACCESS_REASON_SYMLINK_REFUSED
	case session.FileAccessReasonPayloadTooLarge:
		return controlplanev1.FileAccessReason_FILE_ACCESS_REASON_PAYLOAD_TOO_LARGE
	default:
		return controlplanev1.FileAccessReason_FILE_ACCESS_REASON_UNSPECIFIED
	}
}

// mapTransferFailureReason translates the domain transfer-failure reason to the
// wire enum (issue #3976). The zero value maps to UNSPECIFIED.
func mapTransferFailureReason(reason session.TransferFailureReason) controlplanev1.TransferFailureReason {
	switch reason {
	case session.TransferFailureReasonMemberNameRefused:
		return controlplanev1.TransferFailureReason_TRANSFER_FAILURE_REASON_MEMBER_NAME_REFUSED
	case session.TransferFailureReasonWorkingSetCorrupt:
		return controlplanev1.TransferFailureReason_TRANSFER_FAILURE_REASON_WORKING_SET_CORRUPT
	default:
		return controlplanev1.TransferFailureReason_TRANSFER_FAILURE_REASON_UNSPECIFIED
	}
}

// mapServerState translates a domain status name to the wire ServerState enum
// (CONTROL_PLANE.md Section 6).
func mapServerState(state string) controlplanev1.ServerState {
	switch state {
	case "starting":
		return controlplanev1.ServerState_SERVER_STATE_STARTING
	case "running":
		return controlplanev1.ServerState_SERVER_STATE_RUNNING
	case "stopping":
		return controlplanev1.ServerState_SERVER_STATE_STOPPING
	case "stopped":
		return controlplanev1.ServerState_SERVER_STATE_STOPPED
	case "restarting":
		return controlplanev1.ServerState_SERVER_STATE_RESTARTING
	case "crashed":
		return controlplanev1.ServerState_SERVER_STATE_CRASHED
	case "unknown":
		// The Worker cannot currently confirm the instance's fate: it neither
		// observed a clean exit nor can it see the process (issue #2474). Without
		// this case the name falls through to UNSPECIFIED, which the API ingest
		// drops — leaving the row asserting a staler state as fact.
		return controlplanev1.ServerState_SERVER_STATE_UNKNOWN
	default:
		return controlplanev1.ServerState_SERVER_STATE_UNSPECIFIED
	}
}

// mapCrashReason translates a domain crash-reason name to the wire CrashReason
// enum (CONTROL_PLANE.md Section 6). The empty name — an unclassified transition
// — and any unrecognized one are UNSPECIFIED.
func mapCrashReason(reason string) controlplanev1.CrashReason {
	switch reason {
	case "forge_install_failed":
		return controlplanev1.CrashReason_CRASH_REASON_FORGE_INSTALL_FAILED
	case "forge_install_out_of_memory":
		return controlplanev1.CrashReason_CRASH_REASON_FORGE_INSTALL_OUT_OF_MEMORY
	case "forge_install_java_incompatible":
		return controlplanev1.CrashReason_CRASH_REASON_FORGE_INSTALL_JAVA_INCOMPATIBLE
	case "java_incompatible":
		return controlplanev1.CrashReason_CRASH_REASON_JAVA_INCOMPATIBLE
	case "out_of_memory":
		return controlplanev1.CrashReason_CRASH_REASON_OUT_OF_MEMORY
	default:
		return controlplanev1.CrashReason_CRASH_REASON_UNSPECIFIED
	}
}

// mapLogStream translates a domain log stream to the wire LogStream enum.
func mapLogStream(stream session.LogStream) controlplanev1.LogStream {
	switch stream {
	case session.LogStreamStderr:
		return controlplanev1.LogStream_LOG_STREAM_STDERR
	default:
		return controlplanev1.LogStream_LOG_STREAM_STDOUT
	}
}

// toCommand maps a wire ApiCommand to the domain Command, extracting the
// payload fields the handled commands need.
func toCommand(cmd *controlplanev1.ApiCommand) session.Command {
	out := session.Command{
		CommandID: cmd.GetCommandId(),
		ServerID:  cmd.GetServerId(),
		Kind:      commandKind(cmd),
		// An unset expires_after reads as zero: the command never expires.
		ExpiresAfter: cmd.GetExpiresAfter().AsDuration(),
	}
	switch c := cmd.GetCommand().(type) {
	case *controlplanev1.ApiCommand_Start:
		out.Driver = driverName(c.Start.GetDriver())
		out.LaunchMode = launchModeName(c.Start.GetLaunchMode())
		out.JarRelpath = c.Start.GetJarRelpath()
		out.MinecraftVersion = c.Start.GetMinecraftVersion()
		out.MemoryLimitBytes = c.Start.GetMemoryLimitBytes()
		out.CPUMillis = c.Start.GetCpuMillis()
		out.LaunchEdits = toFileEdits(c.Start.GetEditsBeforeLaunch())
		out.PropertiesSeed = c.Start.GetServerPropertiesSeed()
	case *controlplanev1.ApiCommand_Stop:
		out.Force = c.Stop.GetForce()
	case *controlplanev1.ApiCommand_Restart:
		out.LaunchEdits = toFileEdits(c.Restart.GetEditsBeforeLaunch())
		out.PropertiesSeed = c.Restart.GetServerPropertiesSeed()
	case *controlplanev1.ApiCommand_ServerCommand:
		out.Line = c.ServerCommand.GetLine()
	case *controlplanev1.ApiCommand_Hydrate:
		out.TransferURL = c.Hydrate.GetTransferUrl()
		out.TransferToken = c.Hydrate.GetTransferToken()
	case *controlplanev1.ApiCommand_Snapshot:
		out.TransferURL = c.Snapshot.GetTransferUrl()
		out.TransferToken = c.Snapshot.GetTransferToken()
		out.Final = c.Snapshot.GetFinal()
	case *controlplanev1.ApiCommand_ReadFile:
		out.Path = c.ReadFile.GetPath()
	case *controlplanev1.ApiCommand_EditFile:
		out.Path = c.EditFile.GetPath()
		out.Content = c.EditFile.GetContent()
	case *controlplanev1.ApiCommand_ListFiles:
		out.Path = c.ListFiles.GetPath()
	case *controlplanev1.ApiCommand_TunnelDial:
		out.TunnelEndpoint = c.TunnelDial.GetEndpoint()
		out.TunnelToken = c.TunnelDial.GetToken()
		out.TunnelCAPEM = c.TunnelDial.GetTlsCaPem()
	case *controlplanev1.ApiCommand_OpenBedrockTunnel:
		out.BedrockRelayEndpoint = c.OpenBedrockTunnel.GetRelayEndpoint()
		out.BedrockPort = c.OpenBedrockTunnel.GetBedrockPort()
		out.BedrockToken = c.OpenBedrockTunnel.GetToken()
		out.BedrockCAPEM = c.OpenBedrockTunnel.GetTlsCaPem()
	}
	return out
}

// toFileEdits maps a launch's wire edits onto the domain ones (issue #3271).
func toFileEdits(edits []*controlplanev1.EditFile) []session.FileEdit {
	if len(edits) == 0 {
		return nil
	}
	out := make([]session.FileEdit, 0, len(edits))
	for _, e := range edits {
		out = append(out, session.FileEdit{Path: e.GetPath(), Content: e.GetContent()})
	}
	return out
}

// toFileListing maps the domain listing onto the wire FileListing message. Each
// name is escaped first (escapeText): a name is bytes, and gRPC refuses to
// marshal a proto string that is not valid UTF-8 and ends the stream (issue
// #4586).
func toFileListing(listing *session.FileListing) *controlplanev1.FileListing {
	entries := make([]*controlplanev1.FileEntry, 0, len(listing.Entries))
	for _, e := range listing.Entries {
		entries = append(entries, &controlplanev1.FileEntry{
			Name: escapeText(e.Name),
			Kind: mapFileEntryKind(e.Kind),
			Size: e.Size,
		})
	}
	return &controlplanev1.FileListing{Entries: entries, Truncated: listing.Truncated}
}

// escapeText returns text as valid UTF-8 that keeps every byte of it, in the
// notation the API escapes a name into an object key with (STORAGE.md Section
// 7.3): valid UTF-8 passes through, except DEL (0x7F), which becomes DEL "7f",
// and each byte outside a valid UTF-8 sequence becomes DEL and its two lowercase
// hex digits, so the byte 0xFF becomes DEL "ff". A listed name, a command's error
// message and console output, and a log line go through it, since gRPC refuses
// to marshal a proto string that is not valid UTF-8 and ends the stream. A status
// change's detail is made valid with U+FFFD instead (SendStatusChange).
func escapeText(text string) string {
	var out strings.Builder
	for i := 0; i < len(text); {
		r, size := utf8.DecodeRuneInString(text[i:])
		switch {
		case r == utf8.RuneError && size == 1, r == 0x7f:
			fmt.Fprintf(&out, "\x7f%02x", text[i])
		default:
			out.WriteString(text[i : i+size])
		}
		i += size
	}
	return out.String()
}

// mapFileEntryKind translates a domain entry kind to the wire enum; a value the
// domain does not define is sent as OTHER, which nothing offers to open.
func mapFileEntryKind(kind session.FileEntryKind) controlplanev1.FileEntryKind {
	switch kind {
	case session.FileEntryKindFile:
		return controlplanev1.FileEntryKind_FILE_ENTRY_KIND_FILE
	case session.FileEntryKindDirectory:
		return controlplanev1.FileEntryKind_FILE_ENTRY_KIND_DIRECTORY
	case session.FileEntryKindSymlink:
		return controlplanev1.FileEntryKind_FILE_ENTRY_KIND_SYMLINK
	default:
		return controlplanev1.FileEntryKind_FILE_ENTRY_KIND_OTHER
	}
}

// driverName maps the wire driver enum to the configured driver name used by the
// handler and capability config.
func driverName(kind controlplanev1.ExecutionDriverKind) string {
	switch kind {
	case controlplanev1.ExecutionDriverKind_EXECUTION_DRIVER_KIND_CONTAINER:
		return "container"
	default:
		return ""
	}
}

// launchModeName maps the wire LaunchMode enum to the launch-mode name the
// instancemanager consumes (issue #305). UNSPECIFIED maps to the empty name,
// which the manager treats as the historical JAR launch — so a command from an
// API that does not set the field behaves exactly as before.
func launchModeName(mode controlplanev1.LaunchMode) string {
	switch mode {
	case controlplanev1.LaunchMode_LAUNCH_MODE_JAR:
		return "jar"
	case controlplanev1.LaunchMode_LAUNCH_MODE_FORGE_ARGSFILE:
		return "forge-argsfile"
	case controlplanev1.LaunchMode_LAUNCH_MODE_NEOFORGE_ARGSFILE:
		return "neoforge-argsfile"
	default:
		return ""
	}
}

// commandKind names the command oneof for logging and the unsupported-error
// message (CONTROL_PLANE.md Section 5).
func commandKind(cmd *controlplanev1.ApiCommand) string {
	switch cmd.GetCommand().(type) {
	case *controlplanev1.ApiCommand_Start:
		return "StartServer"
	case *controlplanev1.ApiCommand_Stop:
		return "StopServer"
	case *controlplanev1.ApiCommand_Restart:
		return "RestartServer"
	case *controlplanev1.ApiCommand_ServerCommand:
		return "ServerCommand"
	case *controlplanev1.ApiCommand_Hydrate:
		return "HydrateTrigger"
	case *controlplanev1.ApiCommand_Snapshot:
		return "SnapshotTrigger"
	case *controlplanev1.ApiCommand_ReadFile:
		return "ReadFile"
	case *controlplanev1.ApiCommand_EditFile:
		return "EditFile"
	case *controlplanev1.ApiCommand_ListFiles:
		return "ListFiles"
	case *controlplanev1.ApiCommand_TunnelDial:
		return "TunnelDial"
	case *controlplanev1.ApiCommand_OpenBedrockTunnel:
		return "OpenBedrockTunnel"
	case *controlplanev1.ApiCommand_CloseBedrockTunnel:
		return "CloseBedrockTunnel"
	case *controlplanev1.ApiCommand_ReclaimDeletedServer:
		return "ReclaimDeletedServer"
	default:
		return "unknown"
	}
}
