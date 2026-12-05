package rcon

import (
	"context"
	"sync"
)

// Gates keeps one command in flight per server across every RCON connection to
// it (issue #4257). Minecraft collects the output of all RCON connections in one
// shared command source, so two commands in flight at once each read the other's
// output; Execute's empty marker command is a command too. Every party that sends
// a server commands — the console, the snapshot bracket, the stop flush, the
// driver's player count — dials its own connection, so the serialization is per
// server, not per connection. Build one Gates at the composition root and open
// every connection through it.
//
// An entry is never dropped: one empty channel per server this Worker has
// served.
type Gates struct {
	mu    sync.Mutex
	gates map[string]chan struct{}
}

// NewGates returns a Gates with no server yet.
func NewGates() *Gates {
	return &Gates{gates: map[string]chan struct{}{}}
}

// OpenFromWorkingDir opens RCON as the package OpenFromWorkingDir does, and
// gates the client's commands with every other connection opened here for
// serverID.
func (g *Gates) OpenFromWorkingDir(ctx context.Context, serverID, workingDir, addr, mcVersion string) (*Client, error) {
	c, err := OpenFromWorkingDir(ctx, workingDir, addr, mcVersion)
	if err != nil {
		return nil, err
	}
	c.gate = g.gate(serverID)
	return c, nil
}

// gate is serverID's one-slot channel: a command holds the slot while it is in
// flight.
func (g *Gates) gate(serverID string) chan struct{} {
	g.mu.Lock()
	defer g.mu.Unlock()
	ch, ok := g.gates[serverID]
	if !ok {
		ch = make(chan struct{}, 1)
		g.gates[serverID] = ch
	}
	return ch
}
