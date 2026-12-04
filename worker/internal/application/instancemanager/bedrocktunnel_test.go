package instancemanager

import (
	"context"
	"errors"
	"sync"
	"testing"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// fakeBedrockTunneler records every Open/Close call, standing in for the
// bedrocktunnel adapter. With managerMu set, it also records, per call, whether
// that lock was held when the call came in (issue #3729).
type fakeBedrockTunneler struct {
	mu        sync.Mutex
	opened    []BedrockTunnelSpec
	openErr   error
	closed    []string
	managerMu *sync.Mutex
	openHeld  []bool
	closeHeld []bool
}

func (f *fakeBedrockTunneler) Open(spec BedrockTunnelSpec) error {
	held := f.managerMuHeld()
	f.mu.Lock()
	defer f.mu.Unlock()
	f.opened = append(f.opened, spec)
	f.openHeld = append(f.openHeld, held)
	return f.openErr
}

func (f *fakeBedrockTunneler) Close(serverID string) {
	held := f.managerMuHeld()
	f.mu.Lock()
	defer f.mu.Unlock()
	f.closed = append(f.closed, serverID)
	f.closeHeld = append(f.closeHeld, held)
}

// managerMuHeld reports whether managerMu is held, as a failed TryLock. It
// releases the lock when it took it.
func (f *fakeBedrockTunneler) managerMuHeld() bool {
	if f.managerMu == nil {
		return false
	}
	if f.managerMu.TryLock() {
		f.managerMu.Unlock()
		return false
	}
	return true
}

// heldCalls copies the per-call record of whether managerMu was held, for the
// Open calls and for the Close calls.
func (f *fakeBedrockTunneler) heldCalls() (opens, closes []bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]bool(nil), f.openHeld...), append([]bool(nil), f.closeHeld...)
}

func (f *fakeBedrockTunneler) lastOpen() (BedrockTunnelSpec, int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.opened) == 0 {
		return BedrockTunnelSpec{}, 0
	}
	return f.opened[len(f.opened)-1], len(f.opened)
}

func (f *fakeBedrockTunneler) closeCalls() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]string, len(f.closed))
	copy(out, f.closed)
	return out
}

func openBedrockCmd() session.Command {
	return session.Command{
		CommandID:            "b1",
		ServerID:             s1,
		Kind:                 "OpenBedrockTunnel",
		BedrockRelayEndpoint: "relay.example:25675",
		BedrockPort:          19132,
		BedrockToken:         "tok-abc",
		BedrockCAPEM:         "ca-pem",
	}
}

func closeBedrockCmd() session.Command {
	return session.Command{CommandID: "b2", ServerID: s1, Kind: "CloseBedrockTunnel"}
}

// An OpenBedrockTunnel against a running server delegates to the tunneler with
// the command's relay endpoint/port/token/CA and succeeds
// (docs/app/BEDROCK_TUNNEL.md Section 3).
func TestOpenBedrockTunnelDelegatesToTunneler(t *testing.T) {
	d := &fakeDriver{}
	bt := &fakeBedrockTunneler{}
	m := newManager(t, d, nil).WithBedrockTunneler(bt)
	startRunning(t, m)

	res := m.Handle(context.Background(), openBedrockCmd())
	if !res.Success {
		t.Fatalf("OpenBedrockTunnel = %+v, want success", res)
	}
	spec, calls := bt.lastOpen()
	if calls != 1 {
		t.Fatalf("Open called %d times, want 1", calls)
	}
	if spec.ServerID != s1 || spec.RelayEndpoint != "relay.example:25675" ||
		spec.BedrockPort != 19132 || spec.Token != "tok-abc" || spec.CAPEM != "ca-pem" {
		t.Fatalf("Open spec = %+v, missing command fields", spec)
	}
}

// An OpenBedrockTunnel calls the tunneler inside the mu section of its running
// check (issue #3729). A crash closes the tunnel under mu, so it lands either
// before the check, which then refuses, or after the Open, whose tunnel it then
// closes. An Open made once mu is released could reopen the tunnel a crash had
// just closed.
func TestOpenBedrockTunnelOpensInsideItsRunningCheck(t *testing.T) {
	bt := &fakeBedrockTunneler{}
	m := newManager(t, &fakeDriver{}, nil).WithBedrockTunneler(bt)
	bt.managerMu = &m.mu
	startRunning(t, m)

	if res := m.Handle(context.Background(), openBedrockCmd()); !res.Success {
		t.Fatalf("OpenBedrockTunnel = %+v, want success", res)
	}
	if opens, _ := bt.heldCalls(); len(opens) != 1 || !opens[0] {
		t.Fatalf("mu held per Open call = %v, want [true]", opens)
	}
}

// An OpenBedrockTunnel for a server that is not running locally fails
// SERVER_NOT_FOUND and never reaches the tunneler.
func TestOpenBedrockTunnelServerNotRunning(t *testing.T) {
	bt := &fakeBedrockTunneler{}
	m := newManager(t, &fakeDriver{}, nil).WithBedrockTunneler(bt)

	res := m.Handle(context.Background(), openBedrockCmd())
	if res.Success {
		t.Fatalf("OpenBedrockTunnel on a not-running server = success, want failure")
	}
	if res.ErrorCode != session.CommandErrorServerNotFound {
		t.Fatalf("ErrorCode = %v, want server_not_found", res.ErrorCode)
	}
	if _, calls := bt.lastOpen(); calls != 0 {
		t.Fatalf("Open called %d times for a not-running server, want 0", calls)
	}
}

// A synchronous Open failure (e.g. a malformed tls_ca_pem) surfaces as an
// INTERNAL CommandResult error.
func TestOpenBedrockTunnelFailureSurfacesError(t *testing.T) {
	bt := &fakeBedrockTunneler{openErr: errors.New("bad CA")}
	m := newManager(t, &fakeDriver{}, nil).WithBedrockTunneler(bt)
	startRunning(t, m)

	res := m.Handle(context.Background(), openBedrockCmd())
	if res.Success {
		t.Fatalf("OpenBedrockTunnel with a failing tunneler = success, want failure")
	}
	if res.ErrorCode != session.CommandErrorInternal {
		t.Fatalf("ErrorCode = %v, want internal", res.ErrorCode)
	}
}

// Without a wired tunneler an OpenBedrockTunnel fails internally rather than
// panicking.
func TestOpenBedrockTunnelUnconfigured(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)
	startRunning(t, m)

	res := m.Handle(context.Background(), openBedrockCmd())
	if res.Success || res.ErrorCode != session.CommandErrorInternal {
		t.Fatalf("OpenBedrockTunnel without a tunneler = %+v, want internal failure", res)
	}
}

// A repeated OpenBedrockTunnel is dispatched to the tunneler every time
// (idempotency is Manager.Open's own responsibility, docs/app/BEDROCK_TUNNEL.md
// Section 3) -- the instancemanager handler itself is a thin, unconditional
// delegate.
func TestOpenBedrockTunnelRepeatedDelegatesEachTime(t *testing.T) {
	bt := &fakeBedrockTunneler{}
	m := newManager(t, &fakeDriver{}, nil).WithBedrockTunneler(bt)
	startRunning(t, m)

	for i := 0; i < 2; i++ {
		if res := m.Handle(context.Background(), openBedrockCmd()); !res.Success {
			t.Fatalf("OpenBedrockTunnel[%d] = %+v, want success", i, res)
		}
	}
	if _, calls := bt.lastOpen(); calls != 2 {
		t.Fatalf("Open called %d times, want 2", calls)
	}
}

// CloseBedrockTunnel delegates to the tunneler's Close for the command's
// server id and always succeeds.
func TestCloseBedrockTunnelDelegatesToTunneler(t *testing.T) {
	bt := &fakeBedrockTunneler{}
	m := newManager(t, &fakeDriver{}, nil).WithBedrockTunneler(bt)

	res := m.Handle(context.Background(), closeBedrockCmd())
	if !res.Success {
		t.Fatalf("CloseBedrockTunnel = %+v, want success", res)
	}
	if calls := bt.closeCalls(); len(calls) != 1 || calls[0] != s1 {
		t.Fatalf("Close calls = %v, want [s1]", calls)
	}
}

// A CloseBedrockTunnel calls the tunneler inside the mu section of its context
// check, as an Open does (issue #3729). A new session's ResyncStatus takes mu
// before that session receives any command, so an old session's Close that
// passed its check reaches the tunneler before the new session's Open can run.
// A Close made outside mu could land after that Open and leave a running
// server's tunnel closed.
func TestCloseBedrockTunnelClosesInsideItsContextCheck(t *testing.T) {
	bt := &fakeBedrockTunneler{}
	m := newManager(t, &fakeDriver{}, nil).WithBedrockTunneler(bt)
	bt.managerMu = &m.mu

	if res := m.Handle(context.Background(), closeBedrockCmd()); !res.Success {
		t.Fatalf("CloseBedrockTunnel = %+v, want success", res)
	}
	if _, closes := bt.heldCalls(); len(closes) != 1 || !closes[0] {
		t.Fatalf("mu held per Close call = %v, want [true]", closes)
	}
}

// CloseBedrockTunnel succeeds even for a server this Worker has no tracked
// instance for (it arrives after the instance is already evicted, or for a
// server this Worker never opened a tunnel for) -- Close is idempotent
// (docs/app/BEDROCK_TUNNEL.md Section 3).
func TestCloseBedrockTunnelSucceedsWithoutRunningInstance(t *testing.T) {
	m := newManager(t, &fakeDriver{}, nil)

	res := m.Handle(context.Background(), closeBedrockCmd())
	if !res.Success {
		t.Fatalf("CloseBedrockTunnel = %+v, want success even unconfigured/not running", res)
	}
}

// A successful StopServer also tears down the server's Bedrock tunnel locally
// (attemptStop), without waiting on a separate CloseBedrockTunnel dispatch to
// arrive (issue #1546, docs/app/BEDROCK_TUNNEL.md Section 3).
func TestStopServerClosesBedrockTunnel(t *testing.T) {
	d := &fakeDriver{}
	bt := &fakeBedrockTunneler{}
	m := newManager(t, d, nil).WithBedrockTunneler(bt)
	startRunning(t, m)

	res := m.Handle(context.Background(), session.Command{CommandID: "s", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("StopServer = %+v, want success", res)
	}
	if calls := bt.closeCalls(); len(calls) != 1 || calls[0] != s1 {
		t.Fatalf("Close calls = %v, want [s1]", calls)
	}
}

// StopServer without a wired tunneler must not panic (the bedrock field is
// optional, same posture as tunnel).
func TestStopServerWithoutBedrockTunnelerConfigured(t *testing.T) {
	d := &fakeDriver{}
	m := newManager(t, d, nil)
	startRunning(t, m)

	res := m.Handle(context.Background(), session.Command{CommandID: "s", ServerID: s1, Kind: "StopServer"})
	if !res.Success {
		t.Fatalf("StopServer = %+v, want success", res)
	}
}

// A stale OpenBedrockTunnel whose session has dropped (its context cancelled)
// does not reopen the tunnel a newer session's Close took down (issue #3658):
// the handler opens nothing on a done context.
func TestStaleOpenBedrockTunnelDoesNotReopenClosedTunnel(t *testing.T) {
	bt := &fakeBedrockTunneler{}
	m := newManager(t, &fakeDriver{}, nil).WithBedrockTunneler(bt)
	startRunning(t, m)

	if res := m.Handle(context.Background(), closeBedrockCmd()); !res.Success {
		t.Fatalf("CloseBedrockTunnel = %+v, want success", res)
	}
	dropped, cancel := context.WithCancel(context.Background())
	cancel()
	if res := m.Handle(dropped, openBedrockCmd()); res.Success {
		t.Fatalf("OpenBedrockTunnel on a dropped session = success, want failure")
	}
	if _, calls := bt.lastOpen(); calls != 0 {
		t.Fatalf("Open called %d times on a dropped session, want 0", calls)
	}
}

// A stale CloseBedrockTunnel whose session has dropped does not take down the
// tunnel a newer session opened (issue #3658).
func TestStaleCloseBedrockTunnelDoesNotCloseReopenedTunnel(t *testing.T) {
	bt := &fakeBedrockTunneler{}
	m := newManager(t, &fakeDriver{}, nil).WithBedrockTunneler(bt)
	startRunning(t, m)

	if res := m.Handle(context.Background(), openBedrockCmd()); !res.Success {
		t.Fatalf("OpenBedrockTunnel = %+v, want success", res)
	}
	dropped, cancel := context.WithCancel(context.Background())
	cancel()
	if res := m.Handle(dropped, closeBedrockCmd()); res.Success {
		t.Fatalf("CloseBedrockTunnel on a dropped session = success, want failure")
	}
	if calls := bt.closeCalls(); len(calls) != 0 {
		t.Fatalf("Close calls = %v on a dropped session, want none", calls)
	}
}

// An instance that crashes closes its server's Bedrock tunnel (issue #3729):
// nothing else is sure to, since the API's CloseBedrockTunnel for the crash is
// lost if the session drops first. The close shares the section, under mu,
// that releases the id, and comes before the crash is queued:
// beforeCrashReport runs in that section, after the release and before the
// queueing, so the close must already be recorded when the hook runs, and
// recorded under mu.
func TestCrashClosesBedrockTunnel(t *testing.T) {
	d := &fakeDriver{}
	bt := &fakeBedrockTunneler{}
	m := newManager(t, d, nil).WithBedrockTunneler(bt)
	bt.managerMu = &m.mu
	var atReport []string
	m.beforeCrashReport = func(string) { atReport = bt.closeCalls() }
	startRunning(t, m)
	if res := m.Handle(context.Background(), openBedrockCmd()); !res.Success {
		t.Fatalf("OpenBedrockTunnel = %+v, want success", res)
	}

	d.inst.end(classifiedCrash)
	collectUntil(t, m, execution.StateCrashed.String())

	if len(atReport) != 1 || atReport[0] != s1 {
		t.Fatalf("Close calls when the crash was queued = %v, want [s1]", atReport)
	}
	if _, closes := bt.heldCalls(); len(closes) != 1 || !closes[0] {
		t.Fatalf("mu held per Close call = %v, want [true]", closes)
	}
}

// A crash the pump forwards only after a restart has taken the id over closes
// nothing (issue #3729): the tunnel is the relaunch's by then, opened for it
// after the restart's stop leg closed the old one.
func TestLateCrashKeepsRelaunchsBedrockTunnel(t *testing.T) {
	d := &fakeDriver{}
	bt := &fakeBedrockTunneler{}
	m := newManager(t, d, nil).WithBedrockTunneler(bt)
	h := holdFirst(t, m, execution.StateCrashed)
	startRunning(t, m)
	old := d.inst

	old.end(classifiedCrash)
	awaitEnter(t, h.held)
	if res := m.Handle(context.Background(), session.Command{CommandID: "r", ServerID: s1, Kind: "RestartServer"}); !res.Success {
		t.Fatalf("RestartServer = %+v, want success", res)
	}
	if res := m.Handle(context.Background(), openBedrockCmd()); !res.Success {
		t.Fatalf("OpenBedrockTunnel for the relaunch = %+v, want success", res)
	}
	h.finish(t, old.events)

	if calls := bt.closeCalls(); len(calls) != 1 || calls[0] != s1 {
		t.Fatalf("Close calls = %v, want only the stop leg's [s1]", calls)
	}
}
