package controlplane_test

import (
	"context"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/controlplane"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// A listed name that is not valid UTF-8 is delivered escaped, over a real gRPC
// stack: gRPC refuses to marshal such a proto string and ends the stream (issue
// #4586). Each byte outside a valid UTF-8 sequence becomes DEL and its two hex
// digits, and a DEL becomes DEL 7f, the notation the API uses for object keys.
func TestAListedNameThatIsNotUTF8IsDeliveredEscaped(t *testing.T) {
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

	result := session.CommandResult{CommandID: "list-1", Success: true, FileListing: &session.FileListing{
		Entries: []session.FileEntry{
			{Name: "a\xffb\x7fé�.dat", Kind: session.FileEntryKindFile, Size: 1},
		},
	}}
	if err := tr.SendCommandResult(ctx, result); err != nil {
		t.Fatalf("SendCommandResult: %v", err)
	}
	select {
	case msg := <-api.results:
		entries := msg.GetCommandResult().GetFileListing().GetEntries()
		if len(entries) != 1 {
			t.Fatalf("entries = %v, want one", entries)
		}
		if got, want := entries[0].GetName(), "a\x7fffb\x7f7fé�.dat"; got != want {
			t.Fatalf("name = %q, want %q", got, want)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("no command result arrived")
	}
}
