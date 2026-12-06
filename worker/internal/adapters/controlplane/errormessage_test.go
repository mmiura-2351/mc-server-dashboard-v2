package controlplane_test

import (
	"context"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/controlplane"
	controlplanev1 "github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/controlplane/mcsd/controlplane/v1"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// A command error whose message quotes a name that is not valid UTF-8 is
// delivered escaped, over a real gRPC stack, and the session survives: gRPC
// refused to marshal the message, and the next heartbeat saw EOF (issue #4604).
// The name is escaped as a listed name is (issue #4586).
func TestACommandErrorThatIsNotUTF8IsDeliveredEscaped(t *testing.T) {
	api := newAPIServer()
	conn := api.start(t, limitedAPI(), controlplane.MessageSizeDialOption())
	ctx := context.Background()
	tr, err := controlplane.NewDialer(conn, "the-secret", realClock{}).Dial(ctx)
	if err != nil {
		t.Fatalf("Dial: %v", err)
	}
	t.Cleanup(func() { _ = tr.Close() })
	if err := tr.SendRegister(ctx, testCaps()); err != nil {
		t.Fatalf("SendRegister: %v", err)
	}
	if _, err := tr.RecvRegisterAck(ctx); err != nil {
		t.Fatalf("RecvRegisterAck: %v", err)
	}

	result := session.CommandResult{
		CommandID:    "snapshot-1",
		ErrorCode:    session.CommandErrorTransferFailed,
		ErrorMessage: "open world/\xff.dat: permission denied",
	}
	if err := tr.SendCommandResult(ctx, result); err != nil {
		t.Errorf("SendCommandResult: %v", err)
	}
	if err := tr.SendHeartbeat(ctx); err != nil {
		t.Fatalf("SendHeartbeat after the result: %v (the session dropped)", err)
	}
	select {
	case msg := <-api.results:
		cmdErr := msg.GetCommandResult().GetError()
		if got := cmdErr.GetCode(); got != controlplanev1.CommandErrorCode_COMMAND_ERROR_CODE_TRANSFER_FAILED {
			t.Errorf("code = %v, want TRANSFER_FAILED", got)
		}
		if got, want := cmdErr.GetMessage(), "open world/\x7fff.dat: permission denied"; got != want {
			t.Fatalf("message = %q, want %q", got, want)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("no command result arrived")
	}
}
