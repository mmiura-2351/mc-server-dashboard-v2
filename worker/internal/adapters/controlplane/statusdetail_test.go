package controlplane_test

import (
	"context"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/controlplane"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// A status change whose detail is not valid UTF-8 is delivered with the invalid
// bytes replaced, over a real gRPC stack: gRPC refuses to marshal such a proto
// string and ends the stream, and the session sends a change whose send failed
// again first on the next session (issue #3746).
func TestAStatusDetailThatIsNotUTF8IsDelivered(t *testing.T) {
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

	event := session.StatusEvent{ServerID: "server-a", State: "crashed", Detail: "exit \xff\xfe"}
	if err := tr.SendStatusChange(ctx, event); err != nil {
		t.Fatalf("SendStatusChange: %v", err)
	}
	select {
	case msg := <-api.events:
		if got, want := msg.GetEvent().GetStatusChange().GetDetail(), "exit \uFFFD"; got != want {
			t.Fatalf("detail = %q, want %q", got, want)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("no status change arrived")
	}
}
