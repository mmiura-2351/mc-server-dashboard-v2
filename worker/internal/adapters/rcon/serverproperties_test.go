package rcon

import (
	"context"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/mmiura-2351/mc-server-dashboard-v2/worker/internal/adapters/serverproperties"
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

// TestOpenFromWorkingDirDefaultsToLoopback verifies an empty host dials loopback,
// preserving the historical bare-metal behavior.
func TestOpenFromWorkingDirDefaultsToLoopback(t *testing.T) {
	fs := newFakeServer(t, "pw")
	dir := t.TempDir()
	writeRCONProps(t, dir, listenPort(t, fs.addr()), "pw")

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	client, err := OpenFromWorkingDir(ctx, dir, "", "")
	if err != nil {
		t.Fatalf("OpenFromWorkingDir(host=\"\") error = %v", err)
	}
	_ = client.Close()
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
			client, err := OpenFromWorkingDir(ctx, dir, "", "")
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
	client, err := OpenFromWorkingDir(ctx, dir, "", "")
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
			client, err := OpenFromWorkingDir(ctx, dir, "", tc.mcVersion)
			if err != nil {
				t.Fatalf("OpenFromWorkingDir(mcVersion=%q) = %v, want nil", tc.mcVersion, err)
			}
			_ = client.Close()
		})
	}
}

// TestOpenFromWorkingDirUsesHostOverride verifies a non-empty host is used as the
// dial host (the container-name case), with the rcon.port from server.properties.
func TestOpenFromWorkingDirUsesHostOverride(t *testing.T) {
	fs := newFakeServer(t, "pw")
	dir := t.TempDir()
	writeRCONProps(t, dir, listenPort(t, fs.addr()), "pw")

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	// "localhost" resolves to the loopback listener; it differs from the literal
	// 127.0.0.1 default, proving the override host is the one dialed.
	client, err := OpenFromWorkingDir(ctx, dir, "localhost", "")
	if err != nil {
		t.Fatalf("OpenFromWorkingDir(host=\"localhost\") error = %v", err)
	}
	_ = client.Close()
}

// listenOnDefaultRCONPort listens on the default RCON port at a loopback address
// other than 127.0.0.1, which a real server on this host may hold, and returns
// the listener for the caller to serve. It skips the test when none is free.
func listenOnDefaultRCONPort(t *testing.T) net.Listener {
	t.Helper()
	for _, host := range []string{"127.0.83.45", "127.0.83.46", "127.0.83.47"} {
		ln, err := net.Listen("tcp", net.JoinHostPort(host, strconv.Itoa(serverproperties.DefaultRCONPort)))
		if err == nil {
			return ln
		}
	}
	t.Skip("no loopback address free on the default RCON port")
	return nil
}

// TestOpenFromWorkingDirDialsTheDefaultPortForANonIntegerPort pins that an
// rcon.port that is not an integer dials the default port, as Minecraft itself
// falls back to it (Integer.parseInt fails, the default is taken). That includes
// a backslash-continued port line, which folds the next line -- here a second
// password -- into the value; the address dialed is built from the number, so
// that text never reaches an error the container driver would log (issue #3345).
func TestOpenFromWorkingDirDialsTheDefaultPortForANonIntegerPort(t *testing.T) {
	for _, tc := range []struct {
		name     string
		body     string
		password string
	}{
		{
			name:     "continued line folds a password into the port",
			body:     "enable-rcon=true\nrcon.password=FIRST_SECRET\nrcon.port=25575\\\nrcon.password=SECOND_SECRET\n",
			password: "FIRST_SECRET",
		},
		{name: "not a number", body: "enable-rcon=true\nrcon.password=pw\nrcon.port=notaport\n", password: "pw"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ln := listenOnDefaultRCONPort(t)
			serveFake(t, ln, tc.password)
			host, _, _ := net.SplitHostPort(ln.Addr().String())
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, "server.properties"), []byte(tc.body), 0o600); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			client, err := OpenFromWorkingDir(ctx, dir, host, "")
			if err != nil {
				t.Fatalf("OpenFromWorkingDir = %v, want it to dial %s:%d and authenticate", err, host, serverproperties.DefaultRCONPort)
			}
			_ = client.Close()
		})
	}
}

// TestOpenFromWorkingDirRefusesAnOutOfRangePortWithoutEchoingIt pins that an
// integer rcon.port no server can bind is refused before any dial, with an error
// that does not repeat the value, because the container driver logs it (issue
// #3345).
func TestOpenFromWorkingDirRefusesAnOutOfRangePortWithoutEchoingIt(t *testing.T) {
	for _, tc := range []struct {
		name string
		body string
		// leak lists what the error must not contain.
		leak []string
	}{
		{name: "above 65535", body: "enable-rcon=true\nrcon.password=pw\nrcon.port=70000\n", leak: []string{"70000"}},
		{name: "zero", body: "enable-rcon=true\nrcon.password=pw\nrcon.port=0\n", leak: []string{":0"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, "server.properties"), []byte(tc.body), 0o600); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			client, err := OpenFromWorkingDir(ctx, dir, "", "")
			if err == nil {
				_ = client.Close()
				t.Fatal("OpenFromWorkingDir = nil error, want the malformed rcon.port refused")
			}
			if !strings.Contains(err.Error(), "rcon.port") || strings.Contains(err.Error(), "dial") {
				t.Fatalf("error = %q, want a refusal naming rcon.port, before any dial", err)
			}
			for _, leak := range tc.leak {
				if strings.Contains(err.Error(), leak) {
					t.Fatalf("error = %q, must not contain %q", err, leak)
				}
			}
		})
	}
}
