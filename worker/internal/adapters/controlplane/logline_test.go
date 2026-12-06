package controlplane_test

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/controlplane"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/execution"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// A log line that is not valid UTF-8 is delivered escaped, over a real gRPC
// stack, and the session survives: gRPC refused to marshal the line, and the next
// heartbeat saw EOF (issue #4466). Both shapes are covered: raw invalid bytes from
// the server, and a line the pump's 8 KiB cap cut inside a character.
func TestALogLineThatIsNotUTF8IsDeliveredEscaped(t *testing.T) {
	// 2,731 'あ' (3 bytes each) is one character over the cap: the pump keeps
	// 2,730 whole characters and the first 2 bytes of the next.
	pump := execution.NewLogPump("server-a", 1)
	pump.Emit(strings.Repeat("あ", execution.MaxLogLineBytes/3+1), execution.LogStreamStdout)
	cut := (<-pump.Logs()).Line

	cases := []struct {
		name, line, want string
	}{
		{"raw invalid bytes", "chat \xff\xfe", "chat \x7fff\x7ffe"},
		{"cut inside a character by the pump's cap", cut, strings.Repeat("あ", 2730) + "\x7fe3\x7f81…[truncated]"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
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

			if err := tr.SendLogLine(ctx, session.LogEvent{ServerID: "server-a", Line: tc.line}); err != nil {
				t.Errorf("SendLogLine: %v", err)
			}
			if err := tr.SendHeartbeat(ctx); err != nil {
				t.Fatalf("SendHeartbeat after the log line: %v (the session dropped)", err)
			}
			select {
			case msg := <-api.events:
				if got := msg.GetEvent().GetLogLine().GetLine(); got != tc.want {
					t.Fatalf("line = %q, want %q", got, tc.want)
				}
			case <-time.After(10 * time.Second):
				t.Fatal("no log line arrived")
			}
		})
	}
}
