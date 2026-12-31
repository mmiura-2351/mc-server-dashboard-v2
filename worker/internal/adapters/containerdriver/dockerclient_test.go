package containerdriver

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"
)

// fakeDaemon serves the Docker Engine API over a unix socket so the EngineClient
// is exercised end to end (request encoding, query params, response decoding)
// without a real Docker daemon. It records the requests it sees.
type fakeDaemon struct {
	socket   string
	server   *http.Server
	requests []recordedRequest
}

type recordedRequest struct {
	method string
	path   string
	query  string
	body   string
}

func startFakeDaemon(t *testing.T, handler http.HandlerFunc) *fakeDaemon {
	t.Helper()
	socket := filepath.Join(t.TempDir(), "docker.sock")
	ln, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatalf("listen unix: %v", err)
	}

	d := &fakeDaemon{socket: socket}
	d.server = &http.Server{
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			body, _ := io.ReadAll(r.Body)
			d.requests = append(d.requests, recordedRequest{
				method: r.Method,
				path:   r.URL.Path,
				query:  r.URL.RawQuery,
				body:   string(body),
			})
			handler(w, r)
		}),
		ReadHeaderTimeout: time.Second,
	}
	go func() { _ = d.server.Serve(ln) }()
	t.Cleanup(func() { _ = d.server.Close() })
	return d
}

func (d *fakeDaemon) client(t *testing.T) *EngineClient {
	t.Helper()
	c, err := NewEngineClient("unix://" + d.socket)
	if err != nil {
		t.Fatalf("NewEngineClient: %v", err)
	}
	return c
}

func TestEngineClientCreateEncodesSpec(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]string{"Id": "abc123"})
	})
	c := d.client(t)

	id, err := c.Create(context.Background(), CreateSpec{
		Name:       "mcsd-s1",
		Image:      "eclipse-temurin:21-jre",
		Cmd:        []string{"java", "-jar", "/data/server.jar", "nogui"},
		WorkingDir: "/data",
		Binds:      []string{"/scratch/s1:/data"},
		Ports:      []PortMapping{{ContainerPort: "25565", HostIP: "127.0.0.1", HostPort: "25565"}},
		Labels:     map[string]string{labelWorkerID: "w1"},
	})
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if id != "abc123" {
		t.Fatalf("id = %q, want abc123", id)
	}

	req := d.requests[0]
	if req.method != http.MethodPost || req.path != "/v1.43/containers/create" {
		t.Fatalf("request = %s %s", req.method, req.path)
	}
	if req.query != "name=mcsd-s1" {
		t.Fatalf("query = %q, want name=mcsd-s1", req.query)
	}

	var body createBody
	if err := json.Unmarshal([]byte(req.body), &body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if body.Image != "eclipse-temurin:21-jre" {
		t.Fatalf("Image = %q", body.Image)
	}
	if len(body.HostConfig.Binds) != 1 || body.HostConfig.Binds[0] != "/scratch/s1:/data" {
		t.Fatalf("Binds = %v", body.HostConfig.Binds)
	}
	pb, ok := body.HostConfig.PortBindings["25565/tcp"]
	if !ok || len(pb) != 1 || pb[0].HostPort != "25565" || pb[0].HostIP != "127.0.0.1" {
		t.Fatalf("PortBindings = %v", body.HostConfig.PortBindings)
	}
}

// A non-zero memory ceiling is encoded as the host-config Memory field (in bytes)
// so the daemon caps the container at that hard limit, and as
// MemorySwap with the same value so the container gets no swap on top of it:
// left unset, the daemon allows as much swap again as the limit.
func TestEngineClientCreateEncodesMemory(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]string{"Id": "abc123"})
	})
	c := d.client(t)

	const wantBytes = int64(2048) * 1024 * 1024
	if _, err := c.Create(context.Background(), CreateSpec{
		Name:             "mcsd-s1",
		Image:            "img",
		MemoryLimitBytes: wantBytes,
	}); err != nil {
		t.Fatalf("Create: %v", err)
	}
	var body struct {
		HostConfig struct {
			Memory     int64 `json:"Memory"`
			MemorySwap int64 `json:"MemorySwap"`
		} `json:"HostConfig"`
	}
	if err := json.Unmarshal([]byte(d.requests[0].body), &body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if body.HostConfig.Memory != wantBytes {
		t.Fatalf("HostConfig.Memory = %d, want %d", body.HostConfig.Memory, wantBytes)
	}
	if body.HostConfig.MemorySwap != wantBytes {
		t.Fatalf("HostConfig.MemorySwap = %d, want %d (equal to Memory)", body.HostConfig.MemorySwap, wantBytes)
	}
}

// A zero memory ceiling omits the Memory field from the wire payload (Memory has
// the omitempty tag), so the container runs unconstrained.
func TestEngineClientCreateOmitsMemoryWhenZero(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]string{"Id": "abc123"})
	})
	c := d.client(t)

	if _, err := c.Create(context.Background(), CreateSpec{Name: "mcsd-s1", Image: "img"}); err != nil {
		t.Fatalf("Create: %v", err)
	}
	if strings.Contains(d.requests[0].body, "\"Memory\"") {
		t.Fatalf("body carries Memory, want it omitted: %s", d.requests[0].body)
	}
}

// The run-as user is encoded as the top-level User field, and the dropped
// capabilities and security options as the host-config CapDrop and SecurityOpt
// lists, which is where the Engine reads them; the process
// limit, the read-only root filesystem and its tmpfs mounts as PidsLimit,
// ReadonlyRootfs and Tmpfs. The host config carries nothing else
// for this spec: no capability is added back and the container is not
// privileged.
func TestEngineClientCreateEncodesHardening(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]string{"Id": "abc123"})
	})
	c := d.client(t)

	if _, err := c.Create(context.Background(), CreateSpec{
		Name:           "mcsd-s1",
		Image:          "img",
		User:           "25565:25565",
		CapDrop:        []string{"ALL"},
		SecurityOpt:    []string{"no-new-privileges"},
		PidsLimit:      4096,
		ReadonlyRootfs: true,
		Tmpfs:          map[string]string{"/tmp": "rw,exec,nosuid,nodev,size=256m"},
	}); err != nil {
		t.Fatalf("Create: %v", err)
	}
	var body struct {
		User       string                     `json:"User"`
		HostConfig map[string]json.RawMessage `json:"HostConfig"`
	}
	if err := json.Unmarshal([]byte(d.requests[0].body), &body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if body.User != "25565:25565" {
		t.Fatalf("User = %q, want 25565:25565", body.User)
	}
	got := map[string]string{}
	for k, v := range body.HostConfig {
		got[k] = string(v)
	}
	want := map[string]string{
		"CapDrop":        `["ALL"]`,
		"SecurityOpt":    `["no-new-privileges"]`,
		"PidsLimit":      `4096`,
		"ReadonlyRootfs": `true`,
		"Tmpfs":          `{"/tmp":"rw,exec,nosuid,nodev,size=256m"}`,
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("HostConfig = %v, want exactly %v", got, want)
	}
}

// The log config is encoded as the host-config LogConfig: the log driver as Type
// and its options, all strings, as Config, which is where the Engine reads them.
func TestEngineClientCreateEncodesLogConfig(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]string{"Id": "abc123"})
	})
	c := d.client(t)

	if _, err := c.Create(context.Background(), CreateSpec{
		Name:      "mcsd-s1",
		Image:     "img",
		LogConfig: &LogConfig{Type: "json-file", Config: map[string]string{"max-size": "50m", "max-file": "5"}},
	}); err != nil {
		t.Fatalf("Create: %v", err)
	}
	var body struct {
		HostConfig struct {
			LogConfig json.RawMessage `json:"LogConfig"`
		} `json:"HostConfig"`
	}
	if err := json.Unmarshal([]byte(d.requests[0].body), &body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if got, want := string(body.HostConfig.LogConfig), `{"Type":"json-file","Config":{"max-file":"5","max-size":"50m"}}`; got != want {
		t.Fatalf("HostConfig.LogConfig = %s, want %s", got, want)
	}
}

// A configured network is encoded as a NetworkingConfig endpoint so the daemon
// attaches the container to that user-defined network at create time. An empty
// network omits it, keeping the default bridge.
//
// The fixture is the network the shipped compose file actually points the driver
// at: `mcsd-servers`, the dedicated MC-server network, NOT the control-plane
// `mcsd`. This client encodes whatever name it is handed — the
// segmentation itself is a deployment property, owned by `compose.yaml`
// (MCD_WORKER_DRIVER_CONTAINER_NETWORK) and described in
// docs/app/SECURITY.md — so this test pins the encoding, not the choice.
func TestEngineClientCreateEncodesNetwork(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]string{"Id": "abc123"})
	})
	c := d.client(t)

	if _, err := c.Create(context.Background(), CreateSpec{
		Name:    "mcsd-s1",
		Image:   "eclipse-temurin:21-jre",
		Network: "mcsd-servers",
	}); err != nil {
		t.Fatalf("Create: %v", err)
	}

	var body createBody
	if err := json.Unmarshal([]byte(d.requests[0].body), &body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if body.NetworkingConfig == nil {
		t.Fatal("NetworkingConfig = nil, want an mcsd-servers endpoint")
	}
	if _, ok := body.NetworkingConfig.EndpointsConfig["mcsd-servers"]; !ok {
		t.Fatalf("EndpointsConfig = %v, want an mcsd-servers endpoint", body.NetworkingConfig.EndpointsConfig)
	}
}

// Geyser trusts the Worker's own address on the servers network for the player's
// address: the one of the Worker's addresses that lies in the subnet the daemon
// lists for that network, and not the subnet, which every server container on
// it shares. The create request carries it as a top-level Env entry.
func TestServerContainerTrustsTheWorkersOwnAddressOnTheServersNetwork(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/v1.43/containers/json":
			_ = json.NewEncoder(w).Encode([]any{})
		case r.Method == http.MethodGet && r.URL.Path == "/v1.43/networks/mcsd-servers":
			_, _ = io.WriteString(w, `{"Name":"mcsd-servers","IPAM":{"Driver":"default","Config":[{"Subnet":"198.51.100.0/24","Gateway":"198.51.100.1"}]}}`)
		case r.Method == http.MethodPost && r.URL.Path == "/v1.43/containers/create":
			_ = json.NewEncoder(w).Encode(map[string]string{"Id": "abc123"})
		default:
			http.Error(w, "unexpected request", http.StatusInternalServerError)
		}
	})
	driver := New(d.client(t), images(), nil, Options{WorkerID: "w1", Network: "mcsd-servers", RunAsUID: testRunAsUID, RunAsGID: testRunAsGID})
	driver.chownAt = (&chownRecorder{}).chownAt
	driver.interfaceAddrs = func() ([]net.Addr, error) {
		return []net.Addr{
			&net.IPNet{IP: net.ParseIP("127.0.0.1"), Mask: net.CIDRMask(8, 32)},
			&net.IPNet{IP: net.ParseIP("192.0.2.5"), Mask: net.CIDRMask(24, 32)},
			&net.IPNet{IP: net.ParseIP("198.51.100.3"), Mask: net.CIDRMask(24, 32)},
		}, nil
	}

	if _, err := driver.createServerContainer(context.Background(), specIn(t.TempDir()),
		CreateSpec{Name: "mcsd-s1", Image: "img", Network: "mcsd-servers"}); err != nil {
		t.Fatalf("createServerContainer: %v", err)
	}

	var body struct {
		Env []string `json:"Env"`
	}
	create := d.requests[len(d.requests)-1]
	if create.path != "/v1.43/containers/create" {
		t.Fatalf("last request = %s %s, want the create", create.method, create.path)
	}
	if err := json.Unmarshal([]byte(create.body), &body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	const want = "GEYSER_ADVANCED_BEDROCK_SIGNALING_TRUSTED_PROXIES=198.51.100.3"
	if !slices.Contains(body.Env, want) {
		t.Fatalf("create Env = %q, want it to hold %s", body.Env, want)
	}
}

// An empty network omits NetworkingConfig entirely, preserving the default-bridge
// behavior.
func TestEngineClientCreateOmitsNetworkWhenEmpty(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]string{"Id": "abc123"})
	})
	c := d.client(t)

	if _, err := c.Create(context.Background(), CreateSpec{Name: "mcsd-s1", Image: "img"}); err != nil {
		t.Fatalf("Create: %v", err)
	}
	var body createBody
	if err := json.Unmarshal([]byte(d.requests[0].body), &body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if body.NetworkingConfig != nil {
		t.Fatalf("NetworkingConfig = %v, want nil when no network configured", body.NetworkingConfig)
	}
}

// The CreateSpec's per-server CPU weight rides through to the host-config
// CpuShares field, the relative weight the Engine translates to cpu.weight on
// cgroup v2. It is a soft share, never a hard quota: no
// NanoCpus (or any hard CPU cap) is encoded.
func TestEngineClientCreateEncodesCPUShares(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]string{"Id": "abc123"})
	})
	c := d.client(t)

	const wantShares = int64(2048)
	if _, err := c.Create(context.Background(), CreateSpec{
		Name:      "mcsd-s1",
		Image:     "img",
		CPUShares: wantShares,
	}); err != nil {
		t.Fatalf("Create: %v", err)
	}
	var body createBody
	if err := json.Unmarshal([]byte(d.requests[0].body), &body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if body.HostConfig.CPUShares != wantShares {
		t.Fatalf("CPUShares = %d, want %d", body.HostConfig.CPUShares, wantShares)
	}
	if strings.Contains(d.requests[0].body, "NanoCpus") {
		t.Fatalf("body carries a hard CPU quota (NanoCpus), want only soft CpuShares: %s", d.requests[0].body)
	}
}

func TestEngineClientWaitDecodesStatusCode(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]int{"StatusCode": 137})
	})
	c := d.client(t)

	code, err := c.Wait(context.Background(), "abc123")
	if err != nil {
		t.Fatalf("Wait: %v", err)
	}
	if code != 137 {
		t.Fatalf("code = %d, want 137", code)
	}
}

// Terminate is SIGTERM through the kill endpoint, with no grace the daemon would
// end in a SIGKILL of its own: the driver owns the wait.
func TestEngineClientTerminateSendsSIGTERM(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	})
	c := d.client(t)

	if err := c.Terminate(context.Background(), "abc123"); err != nil {
		t.Fatalf("Terminate: %v", err)
	}
	if len(d.requests) != 1 {
		t.Fatalf("requests = %+v, want one", d.requests)
	}
	r := d.requests[0]
	if r.method != http.MethodPost || !strings.HasSuffix(r.path, "/containers/abc123/kill") || r.query != "signal=SIGTERM" {
		t.Fatalf("request = %s %s?%s, want POST .../containers/abc123/kill?signal=SIGTERM", r.method, r.path, r.query)
	}
}

// HandOff returns as soon as the daemon has the stop request, without waiting for
// its answer (which comes only when the container exits), so a Worker that is
// shutting down can leave the SIGKILL with the daemon.
func TestEngineClientHandOffReturnsOnceTheDaemonHasTheRequest(t *testing.T) {
	release := make(chan struct{})
	got := make(chan string, 1)
	d := startFakeDaemon(t, func(w http.ResponseWriter, r *http.Request) {
		got <- r.Method + " " + r.URL.Path + "?" + r.URL.RawQuery
		<-release
		w.WriteHeader(http.StatusNoContent)
	})
	t.Cleanup(func() { close(release) })
	c := d.client(t)

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := c.HandOff(ctx, "abc123", 345*time.Second); err != nil {
		t.Fatalf("HandOff: %v", err)
	}
	select {
	case req := <-got:
		if !strings.HasPrefix(req, "POST ") || !strings.HasSuffix(req, "/containers/abc123/stop?t=345") {
			t.Fatalf("request = %q, want POST .../containers/abc123/stop?t=345", req)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the daemon never received the stop request")
	}
}

// An orphan with no working-set bind that exits between the Sweep's list and its
// fixed-grace stop gets a 304 from the daemon's stop. It is stopped either way,
// so once it is removed the Sweep reports its server.
func TestSweepReportsAnOrphanTheDaemonFoundAlreadyStopped(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/containers/json"):
			_ = json.NewEncoder(w).Encode([]map[string]any{{
				"Id": "abc", "Names": []string{"/mcsd-s1"}, "State": "running",
				"Labels": map[string]string{labelWorkerID: "w1", labelServerID: "s1"},
			}})
		case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/containers/abc/stop"):
			w.WriteHeader(http.StatusNotModified)
		case r.Method == http.MethodDelete && strings.HasSuffix(r.URL.Path, "/containers/abc"):
			w.WriteHeader(http.StatusNoContent)
		default:
			http.Error(w, "unexpected request", http.StatusInternalServerError)
		}
	})
	driver := New(d.client(t), images(), nil, Options{WorkerID: "w1", StopTimeout: time.Second})

	swept, err := driver.Sweep(context.Background())
	if err != nil {
		t.Fatalf("Sweep: %v", err)
	}
	if len(swept) != 1 || swept[0] != "s1" {
		t.Fatalf("swept = %v, want [s1]", swept)
	}
}

// The sweep watches an orphan's world while it stops it, so List
// carries the host directory bind-mounted at the container's working directory,
// and nothing for a container without that mount.
func TestEngineClientListReadsTheWorkingDirMount(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode([]map[string]any{
			{"Id": "a", "Names": []string{"/mcsd-s1"}, "State": "running", "Mounts": []map[string]any{
				{"Type": "volume", "Source": "/var/lib/docker/volumes/x", "Destination": "/cache"},
				{"Type": "bind", "Source": "/scratch/s1", "Destination": containerWorkDir},
			}},
			{"Id": "b", "Names": []string{"/mcsd-s2"}, "State": "running", "Mounts": []map[string]any{
				{"Type": "volume", "Source": "/var/lib/docker/volumes/y", "Destination": containerWorkDir},
			}},
		})
	})
	c := d.client(t)

	got, err := c.List(context.Background(), labelWorkerID, "w1")
	if err != nil {
		t.Fatalf("List: %v", err)
	}
	if len(got) != 2 || got[0].WorkingDir != "/scratch/s1" || got[1].WorkingDir != "" {
		t.Fatalf("List = %+v, want s1's bind at %s and nothing for s2's volume", got, containerWorkDir)
	}
}

func TestEngineClientListFiltersByLabel(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode([]map[string]any{
			{
				"Id":     "a",
				"Names":  []string{"/mcsd-s1"},
				"State":  "running",
				"Labels": map[string]string{labelWorkerID: "w1", labelMCVersion: "1.20.1"},
			},
		})
	})
	c := d.client(t)

	got, err := c.List(context.Background(), labelWorkerID, "w1")
	if err != nil {
		t.Fatalf("List: %v", err)
	}
	if len(got) != 1 || got[0].ID != "a" || got[0].Name != "/mcsd-s1" || got[0].State != "running" {
		t.Fatalf("List = %v", got)
	}
	// The sweep reads a swept container's Minecraft version off its labels, so
	// List must carry them.
	if got[0].Labels[labelMCVersion] != "1.20.1" {
		t.Fatalf("Labels = %v, want the container's labels", got[0].Labels)
	}
	req := d.requests[0]
	if req.method != http.MethodGet || req.path != "/v1.43/containers/json" {
		t.Fatalf("request = %s %s", req.method, req.path)
	}
	q, err := url.ParseQuery(req.query)
	if err != nil {
		t.Fatalf("parse query %q: %v", req.query, err)
	}
	if q.Get("all") != "true" {
		t.Fatalf("all = %q, want true", q.Get("all"))
	}
	var filters map[string][]string
	if err := json.Unmarshal([]byte(q.Get("filters")), &filters); err != nil {
		t.Fatalf("decode filters %q: %v", q.Get("filters"), err)
	}
	want := map[string][]string{"label": {labelWorkerID + "=w1"}}
	if !reflect.DeepEqual(filters, want) {
		t.Fatalf("filters = %v, want %v", filters, want)
	}
}

func TestEngineClientStatsComputesCPU(t *testing.T) {
	// cpuDelta=2_000_000_000, systemDelta=8_000_000_000, 2 cpus →
	// (0.25) * 2 * 1000 = 500 millis.
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{
			"cpu_stats": {"cpu_usage": {"total_usage": 3000000000}, "system_cpu_usage": 10000000000, "online_cpus": 2},
			"precpu_stats": {"cpu_usage": {"total_usage": 1000000000}, "system_cpu_usage": 2000000000},
			"memory_stats": {"usage": 1048576}
		}`))
	})
	c := d.client(t)

	stats, err := c.Stats(context.Background(), "abc123")
	if err != nil {
		t.Fatalf("Stats: %v", err)
	}
	if stats.CPUMillis != 500 {
		t.Fatalf("CPUMillis = %d, want 500", stats.CPUMillis)
	}
	if stats.MemoryBytes != 1048576 {
		t.Fatalf("MemoryBytes = %d, want 1048576", stats.MemoryBytes)
	}
	req := d.requests[0]
	if req.method != http.MethodGet || req.path != "/v1.43/containers/abc123/stats" {
		t.Fatalf("request = %s %s", req.method, req.path)
	}
	q, err := url.ParseQuery(req.query)
	if err != nil {
		t.Fatalf("parse query: %v", err)
	}
	if q.Get("stream") != "false" {
		t.Fatalf("stream = %q, want false", q.Get("stream"))
	}
	// one-shot must NOT be set: without it the daemon collects two internal
	// samples and returns meaningful precpu_stats; with it the daemon returns
	// immediately with precpu_stats zeroed, making the CPU delta cover the
	// entire container lifetime and truncating to 0 on a long-running host.
	if q.Get("one-shot") != "" {
		t.Fatalf("one-shot = %q, want absent", q.Get("one-shot"))
	}
}

// The memory figure is the one `docker stats` shows: usage without the inactive
// file cache, which grows with every file the server reads or writes. This
// memory_stats document was recorded from the stats endpoint
// (Docker Engine 29.5.3, cgroup v2) for a busybox container with a 512 MiB limit
// that had written a 200 MiB file and read it back, and trimmed to a few keys.
func TestEngineClientStatsSubtractsInactiveFileOnCgroupV2(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{
			"memory_stats": {
				"usage": 216391680,
				"limit": 536870912,
				"stats": {"anon": 126976, "file": 209715200, "inactive_file": 209715200, "active_file": 0, "shmem": 0}
			}
		}`))
	})
	stats, err := d.client(t).Stats(context.Background(), "abc123")
	if err != nil {
		t.Fatalf("Stats: %v", err)
	}
	if want := uint64(216391680 - 209715200); stats.MemoryBytes != want {
		t.Fatalf("MemoryBytes = %d, want usage - inactive_file = %d", stats.MemoryBytes, want)
	}
}

// On cgroup v1 the stats map carries both the cgroup's own inactive_file and the
// hierarchical total_inactive_file; `docker stats` subtracts the latter. No
// cgroup v1 host was available, so this document is built from the key set
// moby's statsV1 reports, not recorded.
func TestEngineClientStatsSubtractsTotalInactiveFileOnCgroupV1(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{
			"memory_stats": {
				"usage": 300000000,
				"limit": 536870912,
				"stats": {
					"cache": 210000000, "rss": 60000000, "inactive_file": 1000000, "active_file": 0,
					"total_cache": 230000000, "total_rss": 70000000, "total_inactive_file": 220000000, "total_active_file": 10000000
				}
			}
		}`))
	})
	stats, err := d.client(t).Stats(context.Background(), "abc123")
	if err != nil {
		t.Fatalf("Stats: %v", err)
	}
	if want := uint64(300000000 - 220000000); stats.MemoryBytes != want {
		t.Fatalf("MemoryBytes = %d, want usage - total_inactive_file = %d", stats.MemoryBytes, want)
	}
}

func TestEngineClientLogsStreamsBody(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("multiplexed-bytes"))
	})
	c := d.client(t)

	rc, err := c.Logs(context.Background(), "abc123")
	if err != nil {
		t.Fatalf("Logs: %v", err)
	}
	defer func() { _ = rc.Close() }()
	body, err := io.ReadAll(rc)
	if err != nil {
		t.Fatalf("read logs: %v", err)
	}
	if string(body) != "multiplexed-bytes" {
		t.Fatalf("body = %q", body)
	}
	req := d.requests[0]
	if req.method != http.MethodGet || req.path != "/v1.43/containers/abc123/logs" {
		t.Fatalf("request = %s %s", req.method, req.path)
	}
	q, err := url.ParseQuery(req.query)
	if err != nil {
		t.Fatalf("parse query: %v", err)
	}
	if q.Get("follow") != "true" || q.Get("stdout") != "true" || q.Get("stderr") != "true" {
		t.Fatalf("query = %q", req.query)
	}
}

// logsCancelBound is how long a cancelled Logs open or read may take to return.
// Cancellation releases it at once; the bound only turns a broken contract into a
// failure rather than a hang.
const logsCancelBound = 10 * time.Second

// stallingLogsDaemon serves a logs request that stalls, before its response
// header or, with prefix set, after sending prefix as the start of the body. Each
// request reaching the stall is announced on the returned channel. A stalled
// handler returns once the client goes away or the test ends.
func stallingLogsDaemon(t *testing.T, prefix string) (*EngineClient, <-chan struct{}) {
	t.Helper()
	stalled := make(chan struct{}, 1)
	release := make(chan struct{})
	d := startFakeDaemon(t, func(w http.ResponseWriter, r *http.Request) {
		if prefix != "" {
			_, _ = w.Write([]byte(prefix))
			w.(http.Flusher).Flush()
		}
		stalled <- struct{}{}
		select {
		case <-r.Context().Done():
		case <-release:
		}
	})
	t.Cleanup(func() { close(release) })
	return d.client(t), stalled
}

// Cancelling the context releases a Logs open whose response header stalls:
// the install supervisor cancels a stalled follow and then waits for
// it with no bound of its own, so the dockerAPI.Logs contract is that cancellation
// alone ends the open.
func TestEngineClientLogsOpenIsReleasedByCancel(t *testing.T) {
	c, stalled := stallingLogsDaemon(t, "")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	opened := make(chan error, 1)
	go func() {
		rc, err := c.Logs(ctx, "abc123")
		if err == nil {
			_ = rc.Close()
		}
		opened <- err
	}()
	select {
	case <-stalled:
	case err := <-opened:
		t.Fatalf("Logs = %v before the daemon stalled", err)
	case <-time.After(logsCancelBound):
		t.Fatal("the logs request never reached the daemon")
	}
	cancel()

	select {
	case err := <-opened:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("Logs = %v, want the cancellation", err)
		}
	case <-time.After(logsCancelBound):
		t.Fatal("a cancelled Logs open is still waiting for the response header")
	}
}

// Cancelling the context releases a read of an open Logs stream whose body stalls,
// for the same reason as the open: the follow the supervisor cancels
// is usually parked in a read, but may also reach its next read only after the
// cancel. Both halves of the contract are checked.
func TestEngineClientLogsReadIsReleasedByCancel(t *testing.T) {
	// A read parked on the stall is not observable from outside net/http: the read
	// goroutine announces itself just before it calls Read, so the cancel lands on a
	// parked read with high probability rather than by construction.
	t.Run("in progress", func(t *testing.T) {
		rc, cancel := openStalledLogsStream(t)
		reading := make(chan struct{})
		read := make(chan error, 1)
		go func() {
			close(reading)
			_, err := rc.Read(make([]byte, 1))
			read <- err
		}()
		<-reading
		cancel()
		assertReadCancelled(t, read)
	})
	// A read issued after the cancel is checked by construction.
	t.Run("after cancel", func(t *testing.T) {
		rc, cancel := openStalledLogsStream(t)
		cancel()
		read := make(chan error, 1)
		go func() {
			_, err := rc.Read(make([]byte, 1))
			read <- err
		}()
		assertReadCancelled(t, read)
	})
}

// openStalledLogsStream opens a Logs stream whose body stalls after its first
// bytes, which it has read, and returns it with the cancel of its context. Every
// step is bounded, so a regression in the open fails rather than hangs.
func openStalledLogsStream(t *testing.T) (io.ReadCloser, context.CancelFunc) {
	t.Helper()
	const prefix = "multiplexed-bytes"
	c, stalled := stallingLogsDaemon(t, prefix)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)

	type opened struct {
		rc  io.ReadCloser
		err error
	}
	open := make(chan opened, 1)
	go func() {
		rc, err := c.Logs(ctx, "abc123")
		if err == nil {
			got := make([]byte, len(prefix))
			if _, err = io.ReadFull(rc, got); err == nil && string(got) != prefix {
				err = fmt.Errorf("read %q, want %q", got, prefix)
			}
			if err != nil {
				_ = rc.Close()
			}
		}
		open <- opened{rc, err}
	}()
	var o opened
	select {
	case o = <-open:
	case <-time.After(logsCancelBound):
		t.Fatal("the logs stream never sent the body before its stall")
	}
	if o.err != nil {
		t.Fatalf("open the logs stream and read its first bytes: %v", o.err)
	}
	t.Cleanup(func() { _ = o.rc.Close() })
	select {
	case <-stalled:
	case <-time.After(logsCancelBound):
		t.Fatal("the logs request never reached its stall")
	}
	return o.rc, cancel
}

// assertReadCancelled fails unless the read reports the cancellation within
// logsCancelBound.
func assertReadCancelled(t *testing.T, read <-chan error) {
	t.Helper()
	select {
	case err := <-read:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("Read = %v, want the cancellation", err)
		}
	case <-time.After(logsCancelBound):
		t.Fatal("a read of a cancelled Logs stream is still waiting for the body")
	}
}

func TestEngineClientNonUnixHostRejected(t *testing.T) {
	if _, err := NewEngineClient("tcp://127.0.0.1:2375"); err == nil {
		t.Fatal("expected NewEngineClient to reject a non-unix host")
	}
}

func TestEngineClientSurfacesDaemonError(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"message":"no such container"}`))
	})
	c := d.client(t)

	if err := c.Start(context.Background(), "missing"); err == nil {
		t.Fatal("expected an error on a non-2xx daemon response")
	}
}

// A 409 from /containers/create is surfaced as errNameConflict so the driver can
// run its remove-on-conflict retry.
func TestEngineClientCreateConflictIsTyped(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"message":"Conflict. The container name \"/mcsd-s1\" is already in use"}`))
	})
	c := d.client(t)

	_, err := c.Create(context.Background(), CreateSpec{Name: "mcsd-s1", Image: "img"})
	if !errors.Is(err, errNameConflict) {
		t.Fatalf("Create err = %v, want errNameConflict", err)
	}
}

// A non-409 create failure is not reported as a name conflict.
func TestEngineClientCreateNonConflictIsNotTyped(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"message":"boom"}`))
	})
	c := d.client(t)

	_, err := c.Create(context.Background(), CreateSpec{Name: "mcsd-s1", Image: "img"})
	if err == nil {
		t.Fatal("expected Create to fail")
	}
	if errors.Is(err, errNameConflict) {
		t.Fatalf("Create err = %v, want a plain error (not a name conflict)", err)
	}
}

// ImagePull splits the image ref into fromImage/tag, drains the progress stream
// to completion, and returns nil when the stream ends without an error.
func TestEngineClientImagePullDrainsStream(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"status":"Pulling from library/eclipse-temurin"}` + "\n"))
		_, _ = w.Write([]byte(`{"status":"Download complete"}` + "\n"))
	})
	c := d.client(t)

	if err := c.ImagePull(context.Background(), "eclipse-temurin:21-jre"); err != nil {
		t.Fatalf("ImagePull: %v", err)
	}
	req := d.requests[0]
	if req.method != http.MethodPost || req.path != "/v1.43/images/create" {
		t.Fatalf("request = %s %s", req.method, req.path)
	}
	q, err := url.ParseQuery(req.query)
	if err != nil {
		t.Fatalf("parse query %q: %v", req.query, err)
	}
	if q.Get("fromImage") != "eclipse-temurin" || q.Get("tag") != "21-jre" {
		t.Fatalf("query = %q, want fromImage=eclipse-temurin&tag=21-jre", req.query)
	}
}

// A pull whose progress stream ends on an error object (an offline host, a denied
// or unknown image) fails even though the HTTP status was 200: the Engine returns
// 200 then reports the failure in the stream.
func TestEngineClientImagePullStreamErrorFails(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"status":"Pulling from library/eclipse-temurin"}` + "\n"))
		_, _ = w.Write([]byte(`{"errorDetail":{"message":"pull access denied"},"error":"pull access denied"}` + "\n"))
	})
	c := d.client(t)

	err := c.ImagePull(context.Background(), "eclipse-temurin:21-jre")
	if err == nil {
		t.Fatal("expected ImagePull to fail on an in-stream error")
	}
	if !strings.Contains(err.Error(), "pull access denied") {
		t.Fatalf("ImagePull err = %v, want it to carry the daemon's pull error", err)
	}
}

// A non-2xx response (the daemon rejecting the request outright) fails the pull
// directly.
func TestEngineClientImagePullNon2xxFails(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"message":"boom"}`))
	})
	c := d.client(t)

	if err := c.ImagePull(context.Background(), "img"); err == nil {
		t.Fatal("expected ImagePull to fail on a non-2xx daemon response")
	}
}

// splitImageTag splits on the tag colon, defaulting to latest when none is given
// and leaving a registry host:port (which precedes a "/") untagged. A
// digest-pinned ref (name@sha256:...) stays whole as the fromImage with no tag, so
// the Engine pulls by digest rather than choking on a "tag" of the hex digest.
func TestSplitImageTag(t *testing.T) {
	cases := []struct {
		image, name, tag string
	}{
		{"eclipse-temurin:21-jre", "eclipse-temurin", "21-jre"},
		{"azul/zulu-openjdk:7", "azul/zulu-openjdk", "7"},
		{"img", "img", "latest"},
		{"registry:5000/img", "registry:5000/img", "latest"},
		{"registry:5000/img:1.21", "registry:5000/img", "1.21"},
		{"img@sha256:abc123", "img@sha256:abc123", ""},
		{"eclipse-temurin@sha256:abc123", "eclipse-temurin@sha256:abc123", ""},
		{"registry:5000/img@sha256:abc123", "registry:5000/img@sha256:abc123", ""},
	}
	for _, tc := range cases {
		name, tag := splitImageTag(tc.image)
		if name != tc.name || tag != tc.tag {
			t.Errorf("splitImageTag(%q) = (%q, %q), want (%q, %q)", tc.image, name, tag, tc.name, tc.tag)
		}
	}
}

// ImagePull passes a digest-pinned ref as fromImage with no tag param, the Engine
// /images/create contract for pulling by digest; splitting it on the last colon
// would send tag=<hex digest>, which the Engine rejects, so lazy pull would never
// succeed for a digest-pinned base image.
func TestEngineClientImagePullByDigest(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"status":"Download complete"}` + "\n"))
	})
	c := d.client(t)

	const ref = "eclipse-temurin@sha256:abc123"
	if err := c.ImagePull(context.Background(), ref); err != nil {
		t.Fatalf("ImagePull: %v", err)
	}
	q, err := url.ParseQuery(d.requests[0].query)
	if err != nil {
		t.Fatalf("parse query %q: %v", d.requests[0].query, err)
	}
	if q.Get("fromImage") != ref {
		t.Fatalf("fromImage = %q, want %q", q.Get("fromImage"), ref)
	}
	if _, ok := q["tag"]; ok {
		t.Fatalf("tag = %q, want no tag param for a digest pull", q.Get("tag"))
	}
}

// Inspect decodes the container id, labels, and running state used to resolve a
// create name conflict.
func TestEngineClientInspectDecodesLabelsAndState(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{
			"Id": "abc123",
			"State": {"Running": false},
			"Config": {"Labels": {"mcsd.worker.id": "w1", "mcsd.server.id": "s1"}}
		}`))
	})
	c := d.client(t)

	info, err := c.Inspect(context.Background(), "mcsd-s1")
	if err != nil {
		t.Fatalf("Inspect: %v", err)
	}
	if info.ID != "abc123" || info.Running {
		t.Fatalf("info = %+v, want id abc123, not running", info)
	}
	if info.Labels[labelWorkerID] != "w1" || info.Labels[labelServerID] != "s1" {
		t.Fatalf("Labels = %v", info.Labels)
	}
	req := d.requests[0]
	if req.method != http.MethodGet || req.path != "/v1.43/containers/mcsd-s1/json" {
		t.Fatalf("request = %s %s", req.method, req.path)
	}
}

// Inspect decodes the daemon's OOMKilled flag and exit code, which the install
// supervisor reads to tell a memory-limit kill from any other failure and to
// recover the exit status of an install whose Wait result was lost.
func TestEngineClientInspectDecodesOOMKilled(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"Id": "abc123", "State": {"Running": false, "OOMKilled": true, "ExitCode": 137}}`))
	})
	c := d.client(t)

	info, err := c.Inspect(context.Background(), "mcsd-s1-install")
	if err != nil {
		t.Fatalf("Inspect: %v", err)
	}
	if !info.OOMKilled || info.ExitCode != 137 {
		t.Fatalf("info = %+v, want OOMKilled with exit code 137", info)
	}
}

// A 404 from Inspect is surfaced as errNotFound so the driver treats the
// conflict as already resolved and retries the create.
func TestEngineClientInspectNotFoundIsTyped(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"message":"No such container: mcsd-s1"}`))
	})
	c := d.client(t)

	_, err := c.Inspect(context.Background(), "mcsd-s1")
	if !errors.Is(err, errNotFound) {
		t.Fatalf("Inspect err = %v, want errNotFound", err)
	}
}

// A non-404 Inspect failure is not reported as not-found, so the driver keeps
// polling rather than retrying the create.
func TestEngineClientInspectNonNotFoundIsNotTyped(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"message":"boom"}`))
	})
	c := d.client(t)

	_, err := c.Inspect(context.Background(), "mcsd-s1")
	if err == nil {
		t.Fatal("expected Inspect to fail")
	}
	if errors.Is(err, errNotFound) {
		t.Fatalf("Inspect err = %v, want a plain error (not errNotFound)", err)
	}
}

// A 409 from Remove ("removal already in progress") is surfaced as
// errRemovalInProgress so the wait-for-name-free loop treats the in-flight
// removal as progress and keeps polling.
func TestEngineClientRemoveInProgressIsTyped(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"message":"removal of container mcsd-s1 is already in progress"}`))
	})
	c := d.client(t)

	if err := c.Remove(context.Background(), "mcsd-s1"); !errors.Is(err, errRemovalInProgress) {
		t.Fatalf("Remove err = %v, want errRemovalInProgress", err)
	}
}

// A non-409 Remove failure is not reported as removal-in-progress.
func TestEngineClientRemoveNonConflictIsNotTyped(t *testing.T) {
	d := startFakeDaemon(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte(`{"message":"boom"}`))
	})
	c := d.client(t)

	err := c.Remove(context.Background(), "mcsd-s1")
	if err == nil {
		t.Fatal("expected Remove to fail")
	}
	if errors.Is(err, errRemovalInProgress) {
		t.Fatalf("Remove err = %v, want a plain error (not removal-in-progress)", err)
	}
}
