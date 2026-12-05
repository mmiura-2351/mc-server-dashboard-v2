package rcon

import (
	"context"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"testing"
	"time"
)

// writeRCONProps writes a server.properties enabling RCON on the given port with
// the given password into workingDir.
func writeRCONProps(t *testing.T, workingDir, port, password string) {
	t.Helper()
	body := "enable-rcon=true\nrcon.port=" + port + "\nrcon.password=" + password + "\n"
	if err := os.WriteFile(filepath.Join(workingDir, "server.properties"), []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
}

// listenPort splits the port out of a fakeServer's loopback listen address.
func listenPort(t *testing.T, addr string) string {
	t.Helper()
	_, port, err := net.SplitHostPort(addr)
	if err != nil {
		t.Fatalf("split host port %q: %v", addr, err)
	}
	if _, err := strconv.Atoi(port); err != nil {
		t.Fatalf("port %q not numeric: %v", port, err)
	}
	return port
}

// TestOpenFromWorkingDirReadsJavaSpellings verifies the credential is read from
// the spellings java.util.Properties.load accepts — a colon separator, a
// whitespace separator, and an escaped key — so the Worker dials with what the
// Minecraft server itself read rather than missing the line entirely (#2811).
func TestOpenFromWorkingDirReadsJavaSpellings(t *testing.T) {
	for _, tc := range []struct {
		name string
		// body renders the server.properties once the fake server's port is known.
		body func(port string) string
	}{
		{"colon separator", func(p string) string {
			return "enable-rcon:true\nrcon.port:" + p + "\nrcon.password:pw\n"
		}},
		{"whitespace separator", func(p string) string {
			return "enable-rcon true\nrcon.port " + p + "\nrcon.password pw\n"
		}},
		{"escaped key", func(p string) string {
			return "enable-rcon=true\nrcon.port=" + p + "\nrcon\\.password=pw\n"
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// A fakeServer accepts exactly one connection, so each case needs its own.
			fs := newFakeServer(t, "pw")
			dir := t.TempDir()
			body := tc.body(listenPort(t, fs.addr()))
			if err := os.WriteFile(filepath.Join(dir, "server.properties"), []byte(body), 0o600); err != nil {
				t.Fatal(err)
			}

			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			client, err := OpenFromWorkingDir(ctx, dir, fs.addr(), "")
			if err != nil {
				t.Fatalf("OpenFromWorkingDir = %v, want nil", err)
			}
			_ = client.Close()
		})
	}
}

// TestOpenFromWorkingDirUsesTheLastOccurrence verifies a key respelled and
// appended after an untouched first line wins, as it does for the Minecraft
// server — reading the stale first value would lose RCON control (#2811).
func TestOpenFromWorkingDirUsesTheLastOccurrence(t *testing.T) {
	fs := newFakeServer(t, "pw")
	dir := t.TempDir()
	port := listenPort(t, fs.addr())
	body := "enable-rcon=true\nrcon.port=" + port + "\nrcon.password=stale\nrcon.password:pw\n"
	if err := os.WriteFile(filepath.Join(dir, "server.properties"), []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	client, err := OpenFromWorkingDir(ctx, dir, fs.addr(), "")
	if err != nil {
		t.Fatalf("OpenFromWorkingDir = %v, want nil (the appended password must win)", err)
	}
	_ = client.Close()
}

// TestOpenFromWorkingDirReadsThePasswordAsTheServerVersionDoes pins that a
// non-ASCII rcon.password authenticates (issue #3116). The fake server compares
// the password's wire bytes with its own UTF-8 bytes -- vanilla's RconClient
// decodes the AUTH payload as UTF-8 and String.equals it with the password it
// loaded -- so the Worker has to decode server.properties in the charset the
// server's version loaded it in: latin-1 before 1.20, UTF-8 first with a
// whole-file latin-1 fallback from 1.20. A 1.20+ server rewrites the file in
// UTF-8 at every start, so "caf\xc3\xa9" is the spelling a running one leaves.
func TestOpenFromWorkingDirReadsThePasswordAsTheServerVersionDoes(t *testing.T) {
	for _, tc := range []struct {
		name      string
		mcVersion string
		// fileValue is rcon.password as the file's raw bytes.
		fileValue string
		// serverHolds is the password the server loaded from those bytes.
		serverHolds string
	}{
		{"1.20 leaves an ASCII password alone", "1.20.1", "pw", "pw"},
		{"1.20 reads UTF-8", "1.20.1", "caf\xc3\xa9", "café"},
		{"year-numbered versions read UTF-8", "26.3", "caf\xc3\xa9", "café"},
		{"1.20 falls back to latin-1 for a file that is not UTF-8", "1.20.1", "caf\xe9", "café"},
		{"before 1.20 reads latin-1", "1.19.4", "caf\xc3\xa9", "cafÃ©"},
		// A pre-release or release candidate reads as the release it precedes,
		// as the API's reads_properties_as_utf8 does (issue #4340).
		{"a 1.20 pre-release reads UTF-8", "1.20-pre1", "caf\xc3\xa9", "café"},
		{"a 1.21 pre-release reads UTF-8", "1.21-pre1", "caf\xc3\xa9", "café"},
		{"a pre-release before 1.20 reads latin-1", "1.13-pre7", "caf\xc3\xa9", "cafÃ©"},
		{"an unknown version reads latin-1", "", "caf\xc3\xa9", "cafÃ©"},
		// A pre-1.20 server rewrites the file with Properties.store(OutputStream)
		// at every start, which re-escapes every non-ASCII character as \uXXXX --
		// one escape per UTF-16 unit, so a supplementary character is spelled as
		// the surrogate PAIR its two units make. That spelling is therefore what
		// such a server always runs with once the password holds one, and
		// Properties.load pairs the two escapes back into the character (issue
		// #3120).
		{"before 1.20 pairs a surrogate-pair escape", "1.19.4", `pw\uD83D\uDE00`, "pw\U0001F600"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// A fakeServer accepts exactly one connection, so each case needs its own.
			fs := newFakeServer(t, tc.serverHolds)
			dir := t.TempDir()
			writeRCONProps(t, dir, listenPort(t, fs.addr()), tc.fileValue)

			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			client, err := OpenFromWorkingDir(ctx, dir, fs.addr(), tc.mcVersion)
			if err != nil {
				t.Fatalf("OpenFromWorkingDir(mcVersion=%q) = %v, want nil", tc.mcVersion, err)
			}
			_ = client.Close()
		})
	}
}
