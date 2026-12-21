module github.com/mmiura-2351/mc-server-dashboard-v2/relay

// Require the Go 1.27.5 security fixes listed in docs/dev/DEPENDENCIES.md Section 4.
go 1.27.5

// The relay's mcsd.relay.v1 Go stubs are generated into internal/genproto by a
// dedicated buf template (proto/buf.gen.relay.yaml, run by `make proto-gen`):
// the primary template emits them under the worker module, which Go's internal/
// rule bars a sibling module from importing, so the relay keeps its own copy.
require (
	github.com/BurntSushi/toml v1.6.0
	github.com/google/uuid v1.6.0
	github.com/prometheus/client_golang v1.25.0
	github.com/prometheus/client_model v0.6.3
	github.com/quic-go/quic-go v0.66.0
	google.golang.org/grpc v1.86.0
	google.golang.org/protobuf v1.36.12
)

require (
	github.com/beorn7/perks v1.0.1 // indirect
	github.com/cespare/xxhash/v2 v2.3.0 // indirect
	github.com/kylelemons/godebug v1.1.0 // indirect
	github.com/munnerz/goautoneg v0.0.0-20191010083416-a7dc8b61c822 // indirect
	github.com/prometheus/common v0.72.0 // indirect
	github.com/prometheus/procfs v0.22.0 // indirect
	golang.org/x/crypto v0.60.0 // indirect
	golang.org/x/net v0.64.0 // indirect
	golang.org/x/sys v0.50.0 // indirect
	golang.org/x/text v0.44.0 // indirect
	google.golang.org/genproto/googleapis/rpc v0.0.0-20260921155816-b14227669459 // indirect
)
