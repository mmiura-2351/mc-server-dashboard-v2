package controlplane

import (
	"context"
	"fmt"
	"testing"

	controlplanev1 "github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/controlplane/mcsd/controlplane/v1"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// A failed hydrate's word on its swap reaches the wire as it was said (issue #4041):
// true and false both present, and nothing said stays absent. The API puts back its
// awaiting_hydrate mark only on a present false, so false must not be dropped, and an
// unsaid one must not arrive as false.
func TestCommandErrorCarriesWhetherTheHydratesSwapBegan(t *testing.T) {
	yes, no := true, false
	cases := []struct {
		name string
		said *bool
	}{
		{"began", &yes},
		{"did not begin", &no},
		{"not said", nil},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			tr, stream := newCapturingTransport()

			if err := tr.SendCommandResult(context.Background(), session.CommandResult{
				CommandID: "h1", ErrorCode: session.CommandErrorTransferFailed, SwapBegan: tc.said,
			}); err != nil {
				t.Fatal(err)
			}

			got := sentCommandResult(t, stream).GetError().SwapBegan
			if fmtBool(got) != fmtBool(tc.said) {
				t.Fatalf("swap_began = %s on the wire, want %s", fmtBool(got), fmtBool(tc.said))
			}
		})
	}
}

// A failed transfer's named reason reaches the wire: the API answers a hydrate's
// start with it (issue #3976), and shows a snapshot's on the server (issue #900).
func TestCommandErrorCarriesTheTransferFailureReason(t *testing.T) {
	cases := []struct {
		reason session.TransferFailureReason
		want   controlplanev1.TransferFailureReason
	}{
		{session.TransferFailureReasonMemberNameRefused, controlplanev1.TransferFailureReason_TRANSFER_FAILURE_REASON_MEMBER_NAME_REFUSED},
		{session.TransferFailureReasonWorkingSetCorrupt, controlplanev1.TransferFailureReason_TRANSFER_FAILURE_REASON_WORKING_SET_CORRUPT},
	}
	for _, tc := range cases {
		t.Run(tc.want.String(), func(t *testing.T) {
			tr, stream := newCapturingTransport()

			if err := tr.SendCommandResult(context.Background(), session.CommandResult{
				CommandID: "h1", ErrorCode: session.CommandErrorTransferFailed,
				TransferFailureReason: tc.reason,
			}); err != nil {
				t.Fatal(err)
			}

			got := sentCommandResult(t, stream).GetError().GetTransferFailureReason()
			if got != tc.want {
				t.Fatalf("transfer_failure_reason = %v on the wire, want %v", got, tc.want)
			}
		})
	}
}

func fmtBool(b *bool) string {
	if b == nil {
		return "absent"
	}
	return fmt.Sprint(*b)
}
