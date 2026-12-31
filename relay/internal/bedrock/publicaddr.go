package bedrock

import (
	"context"
	"log/slog"
	"net"
	"net/netip"
	"slices"
	"sync"
	"time"
)

// publicAddrTTL is how long a lookup of the relay's public name is used
// before the name is resolved again. A failed lookup also waits this long
// before the next one, so a DNS outage costs one lookup per period, not one
// per join.
const publicAddrTTL = 30 * time.Second

// publicAddrLookupTimeout bounds one lookup of the relay's public name.
const publicAddrLookupTimeout = 5 * time.Second

// PublicAddrs is the relay's public address as players reach it: the
// addresses its base domain resolves to. The relay writes them into each
// NetherNet join answer (docs/app/BEDROCK_TUNNEL.md Section 5), so a change of
// the relay's address is followed from the next join without restarting any
// server. It holds only a short-lived cache, and keeps the last good result
// when a lookup fails. Safe for concurrent use.
type PublicAddrs struct {
	name   func() string
	lookup func(ctx context.Context, host string) ([]netip.Addr, error)
	now    func() time.Time
	logger *slog.Logger

	// mu serializes lookups, so concurrent joins share one.
	mu sync.Mutex
	// host is the name the cache holds a result for.
	host string
	// checked is when host was last looked up, successfully or not.
	checked time.Time
	// addrs is the last good result for host, sorted.
	addrs []netip.Addr
}

// NewPublicAddrs resolves the name that name returns, the base domain the
// relay learned from the API (relaysvc.Service.BaseDomain). An empty name
// means no address is known yet.
func NewPublicAddrs(name func() string, logger *slog.Logger) *PublicAddrs {
	return &PublicAddrs{
		name: name,
		lookup: func(ctx context.Context, host string) ([]netip.Addr, error) {
			return net.DefaultResolver.LookupNetIP(ctx, "ip", host)
		},
		now:    time.Now,
		logger: logger,
	}
}

// Get returns the relay's public addresses, sorted, or nil while none is
// known. The lookup is detached from any request, so a player that goes away
// mid-lookup cannot fail it for everyone else.
func (p *PublicAddrs) Get() []netip.Addr {
	host := p.name()
	if host == "" {
		return nil
	}

	p.mu.Lock()
	defer p.mu.Unlock()
	if host != p.host {
		p.host, p.checked, p.addrs = host, time.Time{}, nil
	}
	if !p.checked.IsZero() && p.now().Sub(p.checked) < publicAddrTTL {
		return p.addrs
	}
	p.checked = p.now()

	ctx, cancel := context.WithTimeout(context.Background(), publicAddrLookupTimeout)
	defer cancel()
	found, err := p.lookup(ctx, host)
	addrs := make([]netip.Addr, 0, len(found))
	for _, a := range found {
		addrs = append(addrs, a.Unmap())
	}
	slices.SortFunc(addrs, netip.Addr.Compare)
	addrs = slices.Compact(addrs)
	if err != nil || len(addrs) == 0 {
		p.logger.Warn("bedrock: cannot resolve the relay's public address; keeping the last one",
			"name", host, "error", err, "addresses", p.addrs)
		return p.addrs
	}
	if !slices.Equal(addrs, p.addrs) {
		p.logger.Info("bedrock public address", "name", host, "addresses", addrs)
	}
	p.addrs = addrs
	return addrs
}
