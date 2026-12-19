package rcon

import (
	"context"
	"fmt"
	"regexp"
	"strconv"
	"strings"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/serverproperties"
	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/javaproperties"
)

// OpenFromWorkingDir dials RCON for a server at addr, with the enable-rcon and
// rcon.password of its working-dir server.properties (the canonical source of a
// server's RCON credential). addr is the caller's: the container driver passes
// the RCON port the server's launch container was created with, never the
// rcon.port the file names now, which the server's own code can rewrite while it
// runs (issue #4513), at the host loopback or, when its containers run on a
// user-defined network, at the MC container's name (issue #218). mcVersion is
// the server's Minecraft version, which decides the charset the file is read in
// (issue #3116). It errors when RCON is not enabled/configured; the
// graceful-stop path then falls back to signals. No error carries a value read
// from the file, because the container driver logs them (issue #3345).
func OpenFromWorkingDir(ctx context.Context, workingDir, addr, mcVersion string) (*Client, error) {
	props, err := readProperties(workingDir, mcVersion)
	if err != nil {
		return nil, err
	}
	if props["enable-rcon"] != "true" {
		return nil, fmt.Errorf("rcon: not enabled in server.properties")
	}
	password := props["rcon.password"]
	if password == "" {
		return nil, fmt.Errorf("rcon: no rcon.password in server.properties")
	}
	return Dial(ctx, addr, password)
}

// readProperties reads and parses the server.properties of workingDir with the
// shared Java-compatible reader (internal/javaproperties), in the charset a server
// of mcVersion loads it in, so the credential dialed with is the one the Minecraft
// server itself read: a "rcon.password:secret", an escaped or \uXXXX-spelled
// key, or a backslash continuation is no longer invisible here (issue #2811),
// and a non-ASCII password reaches the server as the text it holds (issue
// #3116). The exception is the accepted residual of issue #5050, in which the
// Java 7, 8 or 11 of a server up to Minecraft 1.13.2 reads another password.
//
// The bytes come from the shared no-follow reader (adapters/serverproperties),
// because the password read here is then sent to the server's own container: a
// server.properties the server replaced with a link to another server's file
// would otherwise disclose that server's password (issue #3335). Any read
// failure is an error -- an absent file, and a file the reader refuses (a
// symlink, a FIFO or other non-regular file, an oversized one). There is no
// default and no remembered password to fall back on: without one read from this
// file, now, there is nothing to dial, and the caller falls back to signals.
func readProperties(workingDir, mcVersion string) (map[string]string, error) {
	data, err := serverproperties.Read(workingDir)
	if err != nil {
		return nil, fmt.Errorf("rcon: read server.properties: %w", err)
	}
	if readsUTF8(mcVersion) {
		return javaproperties.ParseUTF8(data), nil
	}
	return javaproperties.Parse(data), nil
}

// preRelease matches the suffix of a pre-release or release candidate, in the
// spellings javaruntime accepts: "1.20-pre1", "1.20-rc1", "26.3-rc-3",
// "1.7.10_pre4".
var preRelease = regexp.MustCompile(`[-_](?:pre|rc)-?[0-9]+$`)

// readsUTF8 reports whether a Minecraft server of version mcVersion loads its
// server.properties as UTF-8 first, which it does from 1.20 on, the
// year-numbered releases (26.1 and later) included. A pre-release or release
// candidate reads as the release it precedes, as the API's
// reads_properties_as_utf8 does (issue #4340): "1.20-pre1" as 1.20. An empty or
// unparseable version keeps latin-1, the reader the Worker used before it knew
// the version.
func readsUTF8(mcVersion string) bool {
	parts := strings.Split(preRelease.ReplaceAllString(mcVersion, ""), ".")
	major, err := strconv.Atoi(parts[0])
	if err != nil {
		return false
	}
	if major != 1 {
		return major > 1
	}
	if len(parts) < 2 {
		return false
	}
	minor, err := strconv.Atoi(parts[1])
	return err == nil && minor >= 20
}
