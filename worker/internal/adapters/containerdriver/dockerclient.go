package containerdriver

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/netip"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
)

// statusError carries a non-2xx Engine response so callers can branch on the
// HTTP status code (e.g. Create distinguishing a 409 name conflict) while still
// surfacing the daemon's message via Error().
type statusError struct {
	method  string
	path    string
	code    int
	message string
}

func (e statusError) Error() string {
	return fmt.Sprintf("containerdriver: %s %s: status %d: %s", e.method, e.path, e.code, e.message)
}

// defaultDockerHost is the Docker Engine unix socket used when no host is
// configured.
const defaultDockerHost = "unix:///var/run/docker.sock"

// apiVersion pins the Engine API version path segment. 1.43 ships with Docker
// Engine 24+; the endpoints this client uses are stable well below it.
const apiVersion = "v1.43"

// gameServerCPUShares is the default CPU weight a container gets when the server
// has no per-server CPU allocation (InstanceSpec.CPUMillis == 0): double the
// Docker default of 1024, so a game server wins CPU contention against batch
// workloads (CI builds, test suites) sharing the host: under heavy host load an
// unprioritised MC server thread starves and stalls, dropping players.
// CPUShares is a relative weight, not a cap — the Engine
// translates it to cpu.weight on cgroup v2 — so it only arbitrates contention and
// does not change absolute capacity. A set allocation overrides this with a
// proportional weight (cpuShares).
const gameServerCPUShares = 2048

// EngineClient speaks the Docker Engine API over a unix socket using net/http.
// It is hand-rolled (no Docker SDK) to keep the SDK's dependency tree out of the
// module, matching the RCON client's posture (docs/dev/DEPENDENCIES.md); only the
// handful of endpoints the driver needs are implemented.
type EngineClient struct {
	http *http.Client
}

// NewEngineClient builds an EngineClient for the given Docker host. An empty host
// uses the default unix socket. Only unix:// hosts are supported; a tcp:// host
// is rejected.
func NewEngineClient(host string) (*EngineClient, error) {
	if host == "" {
		host = defaultDockerHost
	}
	socket, ok := unixSocketPath(host)
	if !ok {
		return nil, fmt.Errorf("containerdriver: unsupported docker host %q (only unix:// is supported)", host)
	}
	transport := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			var d net.Dialer
			return d.DialContext(ctx, "unix", socket)
		},
	}
	return &EngineClient{http: &http.Client{Transport: transport}}, nil
}

// unixSocketPath extracts the socket path from a unix:// host, reporting whether
// the scheme is supported.
func unixSocketPath(host string) (string, bool) {
	const prefix = "unix://"
	if len(host) <= len(prefix) || host[:len(prefix)] != prefix {
		return "", false
	}
	return host[len(prefix):], true
}

// createBody is the /containers/create request payload.
type createBody struct {
	Image            string              `json:"Image"`
	Cmd              []string            `json:"Cmd"`
	User             string              `json:"User,omitempty"`
	WorkingDir       string              `json:"WorkingDir"`
	Env              []string            `json:"Env,omitempty"`
	Labels           map[string]string   `json:"Labels,omitempty"`
	ExposedPorts     map[string]struct{} `json:"ExposedPorts,omitempty"`
	HostConfig       hostConfig          `json:"HostConfig"`
	NetworkingConfig *networkingConfig   `json:"NetworkingConfig,omitempty"`
}

type hostConfig struct {
	Binds        []string                 `json:"Binds,omitempty"`
	PortBindings map[string][]portBinding `json:"PortBindings,omitempty"`
	// CPUShares is the container's relative CPU weight, per-server and
	// proportional to the CPU allocation. The Engine translates
	// it to cpu.weight on cgroup v2. It is a soft share, not a hard quota — no
	// NanoCpus is ever set, so MC tick latency is not throttled.
	CPUShares int64 `json:"CpuShares,omitempty"`
	// Memory is the hard container memory limit in bytes. The Engine
	// translates it to memory.max on cgroup v2; the kernel OOM-kills the container
	// when it exceeds this. Zero (omitted) leaves the container unconstrained.
	// MemorySwap is memory plus swap, set equal to Memory so the container gets
	// no swap: left unset, the Engine allows as much swap again as Memory, and a
	// server over its limit swaps instead of being killed. It is
	// omitted with Memory, since the Engine refuses a swap limit without a memory
	// limit.
	Memory     int64 `json:"Memory,omitempty"`
	MemorySwap int64 `json:"MemorySwap,omitempty"`
	// CapDrop lists the capabilities removed from the container's default set.
	CapDrop []string `json:"CapDrop,omitempty"`
	// SecurityOpt lists the Engine security options, e.g. "no-new-privileges".
	SecurityOpt []string `json:"SecurityOpt,omitempty"`
	// PidsLimit, ReadonlyRootfs and Tmpfs bound the container's tasks and make its
	// root filesystem read-only with tmpfs mounts as the writable exceptions.
	PidsLimit      int64             `json:"PidsLimit,omitempty"`
	ReadonlyRootfs bool              `json:"ReadonlyRootfs,omitempty"`
	Tmpfs          map[string]string `json:"Tmpfs,omitempty"`
	// LogConfig bounds the container's log; nil (omitted) leaves
	// the daemon's default.
	LogConfig *LogConfig `json:"LogConfig,omitempty"`
}

type portBinding struct {
	HostIP   string `json:"HostIp"`
	HostPort string `json:"HostPort"`
}

// networkingConfig attaches the container to a user-defined network at create
// time. The Engine keys EndpointsConfig by network name; an empty endpoint object
// is enough to join, and a user-defined network then resolves the container's
// name via its embedded DNS.
type networkingConfig struct {
	EndpointsConfig map[string]struct{} `json:"EndpointsConfig"`
}

// Create creates a container and returns its id.
func (c *EngineClient) Create(ctx context.Context, spec CreateSpec) (string, error) {
	body := createBody{
		Image:      spec.Image,
		Cmd:        spec.Cmd,
		User:       spec.User,
		WorkingDir: spec.WorkingDir,
		Env:        spec.Env,
		Labels:     spec.Labels,
		HostConfig: hostConfig{
			Binds: spec.Binds, CPUShares: spec.CPUShares,
			Memory: spec.MemoryLimitBytes, MemorySwap: spec.MemoryLimitBytes,
			CapDrop: spec.CapDrop, SecurityOpt: spec.SecurityOpt,
			PidsLimit: spec.PidsLimit, ReadonlyRootfs: spec.ReadonlyRootfs, Tmpfs: spec.Tmpfs,
			LogConfig: spec.LogConfig,
		},
	}
	if len(spec.Ports) > 0 {
		body.ExposedPorts = map[string]struct{}{}
		body.HostConfig.PortBindings = map[string][]portBinding{}
		for _, p := range spec.Ports {
			key := p.ContainerPort + "/tcp"
			body.ExposedPorts[key] = struct{}{}
			body.HostConfig.PortBindings[key] = []portBinding{{HostIP: p.HostIP, HostPort: p.HostPort}}
		}
	}
	if spec.Network != "" {
		body.NetworkingConfig = &networkingConfig{
			EndpointsConfig: map[string]struct{}{spec.Network: {}},
		}
	}

	var resp struct {
		ID string `json:"Id"`
	}
	q := url.Values{"name": {spec.Name}}
	if err := c.do(ctx, http.MethodPost, "/containers/create", q, body, &resp); err != nil {
		var status statusError
		if errors.As(err, &status) && status.code == http.StatusConflict {
			// Surface a typed conflict so the driver can run its remove-on-conflict
			// retry; keep the daemon message for diagnostics.
			return "", fmt.Errorf("%w: %v", errNameConflict, err)
		}
		return "", err
	}
	return resp.ID, nil
}

// ImagePull pulls the image ref from its registry via POST /images/create,
// draining the progress stream to completion. The Engine returns a
// 200 immediately and then streams newline-delimited JSON progress objects; the
// pull is only complete when the stream ends, and a failure (offline host, denied
// or unknown image) surfaces as an "error"/"errorDetail" object in the stream
// rather than a non-2xx status — so a successful HTTP response is not a successful
// pull. The stream is drained and scanned for that error; the daemon message is
// kept for the diagnostic the driver attaches to ErrImageMissing.
func (c *EngineClient) ImagePull(ctx context.Context, image string) error {
	name, tag := splitImageTag(image)
	q := url.Values{"fromImage": {name}}
	if tag != "" {
		q.Set("tag", tag)
	}
	u := "http://docker/" + apiVersion + "/images/create?" + q.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u, nil)
	if err != nil {
		return fmt.Errorf("containerdriver: build image pull request: %w", err)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("containerdriver: POST image pull: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return statusError{method: http.MethodPost, path: "/images/create", code: resp.StatusCode, message: string(bytes.TrimSpace(msg))}
	}
	return drainPullStream(resp.Body)
}

// drainPullStream reads the /images/create progress stream to completion,
// returning the in-stream error if the pull failed mid-stream. The
// stream is a sequence of JSON objects; an object carrying an "error" (or the
// "errorDetail.message") field is the daemon reporting the pull failed. Draining
// to EOF is what makes the pull synchronous: the image is on the host only once
// the stream ends without an error.
func drainPullStream(r io.Reader) error {
	dec := json.NewDecoder(r)
	for {
		var msg struct {
			Error       string `json:"error"`
			ErrorDetail struct {
				Message string `json:"message"`
			} `json:"errorDetail"`
		}
		if err := dec.Decode(&msg); err != nil {
			if errors.Is(err, io.EOF) {
				return nil
			}
			return fmt.Errorf("containerdriver: decode image pull stream: %w", err)
		}
		if msg.Error != "" || msg.ErrorDetail.Message != "" {
			detail := msg.Error
			if detail == "" {
				detail = msg.ErrorDetail.Message
			}
			return fmt.Errorf("containerdriver: image pull failed: %s", detail)
		}
	}
}

// splitImageTag splits an image ref into its name and tag, defaulting the tag to
// "latest" when none is given. It splits on the LAST colon only when that colon
// is not part of a registry host:port (which always precedes a "/"), so
// "host:5000/img" stays untagged (→ latest) while "img:1.21" and
// "host:5000/img:1.21" split correctly.
//
// A digest-pinned ref ("name@sha256:...") is returned whole as the name with an
// empty tag: the Engine's /images/create contract pulls by digest from fromImage
// alone, with no tag param (ImagePull omits it for an empty tag). Splitting on the
// digest's own colon would send fromImage="name@sha256" and tag="<hex>", which the
// Engine rejects, so lazy pull would never succeed for a digest-pinned image.
func splitImageTag(image string) (name, tag string) {
	if strings.Contains(image, "@") {
		return image, ""
	}
	lastColon := strings.LastIndex(image, ":")
	if lastColon < 0 || strings.Contains(image[lastColon:], "/") {
		return image, "latest"
	}
	return image[:lastColon], image[lastColon+1:]
}

// Inspect returns the labels and running state of the named container, used to
// resolve a create name conflict.
func (c *EngineClient) Inspect(ctx context.Context, name string) (ContainerInfo, error) {
	var resp struct {
		ID    string `json:"Id"`
		State struct {
			Running   bool  `json:"Running"`
			OOMKilled bool  `json:"OOMKilled"`
			ExitCode  int64 `json:"ExitCode"`
		} `json:"State"`
		Config struct {
			Labels map[string]string `json:"Labels"`
		} `json:"Config"`
	}
	if err := c.do(ctx, http.MethodGet, "/containers/"+name+"/json", nil, nil, &resp); err != nil {
		var status statusError
		if errors.As(err, &status) && status.code == http.StatusNotFound {
			// Surface a typed not-found so the driver treats the conflict as already
			// resolved and retries the create; keep the daemon message.
			return ContainerInfo{}, fmt.Errorf("%w: %v", errNotFound, err)
		}
		return ContainerInfo{}, err
	}
	return ContainerInfo{
		ID: resp.ID, Labels: resp.Config.Labels,
		Running: resp.State.Running, OOMKilled: resp.State.OOMKilled, ExitCode: resp.State.ExitCode,
	}, nil
}

// Start starts a created container.
func (c *EngineClient) Start(ctx context.Context, id string) error {
	return c.do(ctx, http.MethodPost, "/containers/"+id+"/start", nil, nil, nil)
}

// Stop sends SIGTERM and, after timeout, SIGKILL.
//
// The daemon answers 304 Not Modified when the container is already stopped,
// such as one that exited after the caller listed it. The container is stopped
// either way, so Stop returns nil for it.
func (c *EngineClient) Stop(ctx context.Context, id string, timeout time.Duration) error {
	q := url.Values{"t": {fmt.Sprintf("%d", int(timeout.Seconds()))}}
	err := c.do(ctx, http.MethodPost, "/containers/"+id+"/stop", q, nil, nil)
	var status statusError
	if errors.As(err, &status) && status.code == http.StatusNotModified {
		return nil
	}
	return err
}

// Terminate sends SIGTERM through the kill endpoint and returns without waiting
// for the container to exit.
func (c *EngineClient) Terminate(ctx context.Context, id string) error {
	q := url.Values{"signal": {"SIGTERM"}}
	return c.do(ctx, http.MethodPost, "/containers/"+id+"/kill", q, nil, nil)
}

// HandOff sends `docker stop` with grace and returns once the request is on the
// wire (or answered, or ctx ends), leaving the call running on a detached context
// until the daemon answers or the process exits. Docker Engine finishes a stop
// whose client disconnects — verified on 29.5.3: a stop?t=6 whose client hung up
// after 1 s still SIGKILLed its container at 6 s — so once the daemon has the
// request, the SIGKILL is the daemon's to send.
func (c *EngineClient) HandOff(ctx context.Context, id string, grace time.Duration) error {
	written := make(chan struct{})
	var once sync.Once
	trace := &httptrace.ClientTrace{WroteRequest: func(info httptrace.WroteRequestInfo) {
		if info.Err == nil {
			once.Do(func() { close(written) })
		}
	}}
	reqCtx := httptrace.WithClientTrace(context.WithoutCancel(ctx), trace)
	answered := make(chan error, 1)
	go func() { answered <- c.Stop(reqCtx, id, grace) }()
	select {
	case <-written:
		return nil
	case err := <-answered:
		return err
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Kill force-terminates a container.
func (c *EngineClient) Kill(ctx context.Context, id string) error {
	return c.do(ctx, http.MethodPost, "/containers/"+id+"/kill", nil, nil, nil)
}

// Wait blocks until the container exits and returns its exit code.
func (c *EngineClient) Wait(ctx context.Context, id string) (int64, error) {
	var resp struct {
		StatusCode int64 `json:"StatusCode"`
	}
	if err := c.do(ctx, http.MethodPost, "/containers/"+id+"/wait", nil, nil, &resp); err != nil {
		return 0, err
	}
	return resp.StatusCode, nil
}

// Remove force-deletes a container.
func (c *EngineClient) Remove(ctx context.Context, id string) error {
	q := url.Values{"force": {"true"}}
	if err := c.do(ctx, http.MethodDelete, "/containers/"+id, q, nil, nil); err != nil {
		var status statusError
		if errors.As(err, &status) && status.code == http.StatusConflict {
			// Mapping a DELETE 409 to "removal in progress" is sound only because
			// this request always sends force=true (set above): with force, the
			// daemon returns 409 solely for a removal already in flight. Without
			// force, a 409 also means "container is running", which this branch
			// would silently misclassify — so keep force=true if this ever changes.
			//
			// Surface a typed conflict so the wait-for-name-free loop treats an
			// in-flight removal as progress; keep the daemon message for
			// diagnostics.
			return fmt.Errorf("%w: %v", errRemovalInProgress, err)
		}
		return err
	}
	return nil
}

// List returns containers (including stopped) carrying labelKey=labelValue.
func (c *EngineClient) List(ctx context.Context, labelKey, labelValue string) ([]Container, error) {
	filters, err := json.Marshal(map[string][]string{
		"label": {labelKey + "=" + labelValue},
	})
	if err != nil {
		return nil, fmt.Errorf("containerdriver: marshal list filter: %w", err)
	}
	q := url.Values{"all": {"true"}, "filters": {string(filters)}}

	var raw []struct {
		ID     string            `json:"Id"`
		Names  []string          `json:"Names"`
		State  string            `json:"State"`
		Labels map[string]string `json:"Labels"`
		Mounts []struct {
			Type        string `json:"Type"`
			Source      string `json:"Source"`
			Destination string `json:"Destination"`
		} `json:"Mounts"`
		Ports []struct {
			IP          string `json:"IP"`
			PrivatePort int    `json:"PrivatePort"`
			PublicPort  int    `json:"PublicPort"`
			Type        string `json:"Type"`
		} `json:"Ports"`
	}
	if err := c.do(ctx, http.MethodGet, "/containers/json", q, nil, &raw); err != nil {
		return nil, err
	}
	out := make([]Container, 0, len(raw))
	for _, r := range raw {
		name := ""
		if len(r.Names) > 0 {
			name = r.Names[0]
		}
		// The working set is the bind the driver mounts at containerWorkDir.
		workingDir := ""
		for _, m := range r.Mounts {
			if m.Type == "bind" && m.Destination == containerWorkDir {
				workingDir = m.Source
			}
		}
		// An exposed port the daemon did not publish is listed with no PublicPort.
		var ports []PortMapping
		for _, p := range r.Ports {
			if p.Type == "tcp" && p.PublicPort != 0 {
				ports = append(ports, PortMapping{
					ContainerPort: strconv.Itoa(p.PrivatePort), HostIP: p.IP, HostPort: strconv.Itoa(p.PublicPort),
				})
			}
		}
		out = append(out, Container{ID: r.ID, Name: name, State: r.State, Labels: r.Labels, WorkingDir: workingDir, Ports: ports})
	}
	return out, nil
}

// PublishedPorts returns the host bindings of the container's published TCP
// ports, as the daemon reports them once the container has started, and whether
// it is running: the daemon reports no bindings for one that has exited.
func (c *EngineClient) PublishedPorts(ctx context.Context, id string) ([]PortMapping, bool, error) {
	var resp struct {
		State struct {
			Running bool `json:"Running"`
		} `json:"State"`
		NetworkSettings struct {
			Ports map[string][]portBinding `json:"Ports"`
		} `json:"NetworkSettings"`
	}
	if err := c.do(ctx, http.MethodGet, "/containers/"+id+"/json", nil, nil, &resp); err != nil {
		return nil, false, err
	}
	var out []PortMapping
	for key, bindings := range resp.NetworkSettings.Ports {
		port, ok := strings.CutSuffix(key, "/tcp")
		if !ok {
			continue
		}
		for _, b := range bindings {
			out = append(out, PortMapping{ContainerPort: port, HostIP: b.HostIP, HostPort: b.HostPort})
		}
	}
	return out, resp.State.Running, nil
}

// Logs opens a following stdout+stderr log stream for a running container
// (FR-MON-2). The container has no TTY, so the body carries Docker's multiplexed
// stream frames; demuxLogs (logdemux.go) splits them back into stdout/stderr.
// Closing the returned reader ends the follow. The request is bound to ctx for its
// whole life, so cancelling ctx releases a stalled open or read (the dockerAPI.Logs
// contract).
func (c *EngineClient) Logs(ctx context.Context, id string) (io.ReadCloser, error) {
	q := url.Values{
		"follow":     {"true"},
		"stdout":     {"true"},
		"stderr":     {"true"},
		"timestamps": {"false"},
	}
	u := "http://docker/" + apiVersion + "/containers/" + id + "/logs?" + q.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, fmt.Errorf("containerdriver: build logs request: %w", err)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("containerdriver: GET logs: %w", err)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		_ = resp.Body.Close()
		return nil, fmt.Errorf("containerdriver: GET logs: status %d: %s", resp.StatusCode, bytes.TrimSpace(msg))
	}
	return resp.Body, nil
}

// Stats reads a one-shot resource sample for a container (FR-MON-3). stream=false
// without one-shot makes the daemon collect two internal samples (~1 s apart) and
// return precpu_stats from the first and cpu_stats from the second, so the CPU
// delta is a recent interval measurement. With one-shot=true the daemon returns
// immediately with precpu_stats zeroed (the handler reinitialises its cached
// preCPUStats to zero on each request), making the delta cover the entire
// container lifetime; on a long-running host uint32 truncation rounds that average
// to zero.
func (c *EngineClient) Stats(ctx context.Context, id string) (ContainerStats, error) {
	var raw statsResponse
	q := url.Values{"stream": {"false"}}
	if err := c.do(ctx, http.MethodGet, "/containers/"+id+"/stats", q, nil, &raw); err != nil {
		return ContainerStats{}, err
	}
	return raw.toStats(), nil
}

// NetworkSubnets returns the subnets in the named network's IPAM configuration.
func (c *EngineClient) NetworkSubnets(ctx context.Context, name string) ([]netip.Prefix, error) {
	var resp struct {
		IPAM struct {
			Config []struct {
				Subnet string `json:"Subnet"`
			} `json:"Config"`
		} `json:"IPAM"`
	}
	if err := c.do(ctx, http.MethodGet, "/networks/"+name, nil, nil, &resp); err != nil {
		return nil, err
	}
	subnets := make([]netip.Prefix, 0, len(resp.IPAM.Config))
	for _, cfg := range resp.IPAM.Config {
		subnet, err := netip.ParsePrefix(cfg.Subnet)
		if err != nil {
			return nil, fmt.Errorf("containerdriver: network %s: %w", name, err)
		}
		subnets = append(subnets, subnet)
	}
	return subnets, nil
}

// statsResponse is the subset of the Engine stats document the driver reads.
type statsResponse struct {
	CPUStats struct {
		CPUUsage struct {
			TotalUsage uint64 `json:"total_usage"`
		} `json:"cpu_usage"`
		SystemCPUUsage uint64 `json:"system_cpu_usage"`
		OnlineCPUs     uint32 `json:"online_cpus"`
	} `json:"cpu_stats"`
	PreCPUStats struct {
		CPUUsage struct {
			TotalUsage uint64 `json:"total_usage"`
		} `json:"cpu_usage"`
		SystemCPUUsage uint64 `json:"system_cpu_usage"`
	} `json:"precpu_stats"`
	MemoryStats struct {
		Usage uint64            `json:"usage"`
		Stats map[string]uint64 `json:"stats"`
	} `json:"memory_stats"`
}

// toStats converts the raw stats document to ContainerStats, computing CPU in
// thousandths of a core from the cpu/precpu deltas (the formula `docker stats`
// uses). A zero or negative system delta yields cpu_millis=0. Memory is also the
// figure `docker stats` shows: the memory the container holds, not
// counting its inactive file cache. That is usage minus total_inactive_file on
// cgroup v1 or inactive_file on cgroup v2, each only when below usage; else usage.
func (r statsResponse) toStats() ContainerStats {
	cpuDelta := float64(r.CPUStats.CPUUsage.TotalUsage) - float64(r.PreCPUStats.CPUUsage.TotalUsage)
	systemDelta := float64(r.CPUStats.SystemCPUUsage) - float64(r.PreCPUStats.SystemCPUUsage)
	var cpuMillis uint32
	if systemDelta > 0 && cpuDelta > 0 {
		cores := r.CPUStats.OnlineCPUs
		if cores == 0 {
			cores = 1
		}
		cpuMillis = uint32((cpuDelta / systemDelta) * float64(cores) * 1000)
	}
	memory := r.MemoryStats.Usage
	if v, ok := r.MemoryStats.Stats["total_inactive_file"]; ok && v < memory {
		memory -= v
	} else if v := r.MemoryStats.Stats["inactive_file"]; v < memory {
		memory -= v
	}
	return ContainerStats{CPUMillis: cpuMillis, MemoryBytes: memory}
}

// do performs one Engine API request. body, when non-nil, is JSON-encoded; out,
// when non-nil, is the JSON-decoded response. A non-2xx status is an error
// carrying the daemon's message.
func (c *EngineClient) do(ctx context.Context, method, path string, query url.Values, body, out any) error {
	var reqBody io.Reader
	if body != nil {
		buf, err := json.Marshal(body)
		if err != nil {
			return fmt.Errorf("containerdriver: marshal request: %w", err)
		}
		reqBody = bytes.NewReader(buf)
	}

	// The host is ignored for a unix socket but required to form a valid URL.
	u := "http://docker/" + apiVersion + path
	if len(query) > 0 {
		u += "?" + query.Encode()
	}
	req, err := http.NewRequestWithContext(ctx, method, u, reqBody)
	if err != nil {
		return fmt.Errorf("containerdriver: build request: %w", err)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("containerdriver: %s %s: %w", method, path, err)
	}
	defer func() { _ = resp.Body.Close() }()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return statusError{method: method, path: path, code: resp.StatusCode, message: string(bytes.TrimSpace(msg))}
	}

	if out != nil {
		if err := json.NewDecoder(resp.Body).Decode(out); err != nil {
			return fmt.Errorf("containerdriver: decode response: %w", err)
		}
	}
	return nil
}

// ensure EngineClient satisfies the seam.
var _ dockerAPI = (*EngineClient)(nil)
