package controlplane_test

import (
	"context"
	"slices"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/controlplane"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/domain/session"
)

// The players' names cross a real gRPC stack with their presence: set with the
// names, set and empty when nobody is online, and unset with the count alone when
// the Worker could not read them, so the API can tell "nobody" from "not known"
// (issue #4985).
func TestSendMetricsCarriesThePlayerNamesWithTheirPresence(t *testing.T) {
	cases := []struct {
		name  string
		event session.MetricsEvent
		want  []string // nil: player_names unset
	}{
		{"names", session.MetricsEvent{ServerID: "server-a", PlayerCount: 2, PlayerNames: []string{"Alex", "Steve"}, PlayerNamesKnown: true}, []string{"Alex", "Steve"}},
		{"nobody online", session.MetricsEvent{ServerID: "server-a", PlayerNamesKnown: true}, []string{}},
		{"not known", session.MetricsEvent{ServerID: "server-a", PlayerCount: 2}, nil},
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

			if err := tr.SendMetrics(ctx, tc.event); err != nil {
				t.Fatalf("SendMetrics: %v", err)
			}
			select {
			case msg := <-api.events:
				metrics := msg.GetEvent().GetMetrics()
				if got := metrics.GetPlayerCount(); got != tc.event.PlayerCount {
					t.Fatalf("player_count = %d, want %d", got, tc.event.PlayerCount)
				}
				names := metrics.GetPlayerNames()
				if (names != nil) != (tc.want != nil) || !slices.Equal(names.GetNames(), tc.want) {
					t.Fatalf("player_names = %v (set %v), want %q (set %v)", names.GetNames(), names != nil, tc.want, tc.want != nil)
				}
			case <-time.After(10 * time.Second):
				t.Fatal("no metrics arrived")
			}
		})
	}
}
