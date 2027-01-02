"""Edge configuration loader (CONFIGURATION.md Sections 1-3).

Read **only** at the edge / wiring layer (ARCHITECTURE.md Section 2.1). Sources,
lowest to highest precedence: code defaults < TOML config file < ``MCD_API_``
environment variables. Secrets come from the environment and are masked in any
dump. A missing required key or an unknown key is a fatal startup error: the
loader raises rather than starting half-configured.
"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from ipaddress import IPv4Network, IPv6Network, ip_network
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)
from sqlalchemy import make_url
from sqlalchemy.exc import ArgumentError

from mc_server_dashboard_api.fleet.domain.control_plane import EXPIRY_MARGIN_SECONDS
from mc_server_dashboard_api.identity.domain.password_policy import PRESETS
from mc_server_dashboard_api.logging import LINE_ESCAPES
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CEILING_MB,
    MEMORY_LIMIT_FLOOR_MB,
)
from mc_server_dashboard_api.servers.domain.snapshot_cadence import (
    MAX_OVERRIDE_SECONDS,
)

_MASK = "***"


def _blank_to_none(value: str | None) -> str | None:
    """Treat a blank value as missing for an optional secret.

    compose interpolates an unset/blank ``${VAR}`` to an EMPTY string rather than
    dropping the variable, so an optional secret sourced from the environment can
    arrive as ``""`` (or whitespace). Collapse that to ``None`` so the edge's
    ``is None`` fail-fast guards (app factory, CONFIGURATION.md Section 3) treat a
    blank value as missing instead of booting with an empty key/credential.
    """

    if value is not None and not value.strip():
        return None
    return value


def _require_nonblank(value: str) -> str:
    """Reject a blank value for a required secret-bearing setting.

    The required setting has no default, so pydantic only enforces presence — an
    empty string from a blank ``${VAR}`` interpolation passes that check and boots
    a broken deployment. Fail fast at load instead.
    """

    if not value.strip():
        raise ValueError("must not be blank")
    return value


# A hostname as a client can look it up: dot-separated ASCII labels, an underscore
# allowed as in a compose service name.
_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
_HOSTNAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")
_ORIGIN = re.compile(
    rf"(?i:https?)://(?:{_HOSTNAME.pattern}\.?|\[(?P<ipv6>[^\]]+)\])"
    r"(?::(?P<port>[0-9]{1,5}))?"
)


def _origin(value: str | None) -> str | None:
    """Hold a base URL to an origin, which the API's paths are appended to.

    A trailing slash means the same and is dropped, as ``scripts/deploy.sh`` drops it.
    """

    value = _blank_to_none(value)
    if value is None:
        return None
    origin = value.removesuffix("/")
    match = _ORIGIN.fullmatch(origin)
    if (
        match is None
        or not 1 <= int(match["port"] or 80) <= 65535
        or (match["ipv6"] is not None and not _is_ipv6(match["ipv6"]))
    ):
        raise ValueError(
            "must be an origin, http(s)://host[:port] with no path, such as "
            "https://mc.example.com"
        )
    return origin


def _is_ipv6(value: str) -> bool:
    try:
        ipaddress.IPv6Address(value)
    except ValueError:
        return False
    return True


def _bare_hostname(value: str | None) -> str | None:
    """Hold the routing domain to a hostname, without a leading or trailing dot.

    The relay learns the value from here, so the rule for the dots has one place.
    """

    value = _blank_to_none(value)
    if value is None:
        return None
    hostname = value.removeprefix(".").removesuffix(".")
    if _HOSTNAME.fullmatch(hostname) is None:
        raise ValueError(
            "must be a hostname alone, such as mc.example.com: no scheme, port or "
            "wildcard"
        )
    return hostname


def _metadata_secret(value: str | None) -> str | None:
    """Refuse a credential that gRPC metadata cannot carry."""

    value = _blank_to_none(value)
    if value is not None and not (value.isascii() and value.isprintable()):
        raise ValueError(
            "must hold printable ASCII characters only: gRPC metadata carries no other"
        )
    return value


# Minimum HS256 signing-key length: the key is the shared-secret entropy of the
# MAC, so it should be at least as long as the 256-bit (32-byte) digest
# (CONFIGURATION.md Section 5.3).
_HS256_MIN_KEY_BYTES = 32

# Floor for the reconciler's backoff-entry expiry slack. The crash-loop damping
# keeps a flapping server's backoff entry alive
# until ``now`` is past ``next_eligible_at`` by ``backoff_max_seconds`` of slack;
# a still-diverged server that briefly drops out of the reconcilable set (sitting
# in ``starting`` during a slow modded boot) must re-arrive and refresh its entry
# within that slack, or its failure count is silently reset and the boot-crash
# loop re-arms. The slack therefore has to comfortably exceed the longest
# plausible ``starting`` window.
_RECONCILER_BACKOFF_EXPIRY_SLACK_FLOOR_SECONDS = 600


class _Section(BaseModel):
    # Reject unknown keys (fail-fast) and forbid mutation after load.
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServerSettings(_Section):
    """HTTP + control-plane transport (CONFIGURATION.md Section 5.1)."""

    # Bind address for BOTH listeners this process hosts: the HTTP API
    # (``serve.py`` hands it to uvicorn) and the control-plane gRPC server
    # (``app.py``). The container image's ``CMD`` passes no ``--host``: a flag
    # there would silently outrank this key. Under compose keep the default, since
    # the bind happens inside the container's own network namespace and loopback
    # there leaves the published port unreachable from the host.
    host: str = "0.0.0.0"
    # 0..65535: 0 binds an OS-assigned ephemeral port.
    #
    # Under compose ``http_port`` is the CONTAINER-side port, which the
    # publish target, the healthcheck and the internal base URLs all interpolate;
    # the HOST-side port is ``API_HTTP_PORT``.
    http_port: int = Field(default=8000, ge=0, le=65535)
    grpc_port: int = Field(default=50051, ge=0, le=65535)
    # Externally reachable base URL of the API's HTTP data plane, advertised to
    # Workers in the hydrate/snapshot transfer triggers (CONFIGURATION.md
    # Section 5.1, REQUIREMENTS.md Section 5.2). Optional, so a process that never
    # dispatches a transfer need not supply it; dispatching one with neither base
    # URL set fails.
    public_base_url: str | None = None
    # Base URL Workers use for hydrate/snapshot transfers instead of
    # ``public_base_url``, which it falls back to when unset
    # (``effective_data_plane_base_url``). A single-host deployment
    # whose public URL routes through a body-size-capped edge (e.g. Cloudflare
    # Tunnel, ~100 MB) sets this to an internal address instead, so a co-located
    # Worker's working-set upload bypasses the edge rather than hairpinning
    # through it and 413ing.
    data_plane_base_url: str | None = None

    _origins = field_validator("public_base_url", "data_plane_base_url")(_origin)

    @property
    def effective_data_plane_base_url(self) -> str | None:
        """The base URL to hand Workers for hydrate/snapshot transfers.

        ``data_plane_base_url`` when set, else ``public_base_url``.
        """

        return self.data_plane_base_url or self.public_base_url


class ControlTlsSettings(_Section):
    """Control-channel TLS material for the gRPC listener (CONFIGURATION.md
    Section 5.1, REQUIREMENTS.md NFR-SEC-1).

    ``cert_file`` and ``key_file`` are the server certificate / private key the gRPC
    listener presents; both must be set together to serve over TLS. ``insecure`` opts
    in to a plaintext listener, with a ``WARN`` at startup. It is for local
    development, a TLS-terminating proxy in front, or a private network of
    first-party services with the gRPC port unpublished, and never for a Worker on
    another host. With neither the cert/key pair nor ``insecure=true`` set, the app
    factory fails startup.

    ``client_ca_file`` is reserved for client-certificate (mTLS) verification and
    unused: the shared credential authenticates the Worker (NFR-SEC-1), and the
    listener does server-side TLS only.
    """

    cert_file: str | None = None
    key_file: str | None = None
    insecure: bool = False
    client_ca_file: str | None = None

    # A blank ``${MCD_API_CONTROL__TLS__CERT_FILE}`` / ``KEY_FILE`` arrives as ""
    # rather than unset; collapse it to None so the app factory's control-TLS
    # fail-fast treats a blank as missing instead of the gRPC listener failing on
    # ``open("")`` at startup.
    _blank_files = field_validator("cert_file", "key_file")(_blank_to_none)


class ControlSettings(_Section):
    """Control-plane (Worker channel) settings (CONFIGURATION.md Section 5.1).

    ``enabled`` gates whether the API hosts the control-plane gRPC server in
    this process; ``heartbeat_timeout_seconds`` is the liveness window past
    which a Worker missing heartbeats is marked offline (FR-WRK-2). The
    ``heartbeat_interval`` the API advertises in ``RegisterAck`` is derived from
    the timeout so a Worker normally beats several times before the window
    lapses.

    ``worker_credential`` is the shared secret a Worker presents to authenticate
    its stream (NFR-SEC-1); it is the API-side counterpart of the Worker's
    ``api.credential`` (CONFIGURATION.md Section 6.1). Like the token signing key
    it is declared optional here so a process that disables the control plane
    need not supply it; the app factory fails fast when the control plane is
    enabled without a credential (Section 3, fail-fast on a missing required
    secret).
    """

    enabled: bool = True
    # A zero/negative liveness window would mark every Worker offline immediately;
    # require a positive number of seconds.
    heartbeat_timeout_seconds: int = Field(default=30, gt=0)
    # Deadline for a dispatched ApiCommand to be answered by a CommandResult
    # (CONTROL_PLANE.md Section 4.2); a command unanswered within it is a typed
    # timeout the lifecycle layer treats as a failure. It, and the three budgets
    # below, must exceed the command expiry margin (``_exceed_expiry_margin``).
    command_timeout_seconds: int = 30
    # Separate, generous deadline for the HYDRATE phase of a start: a working-set
    # pull for a large world routinely exceeds the general command timeout. Raising
    # ``command_timeout_seconds`` instead would loosen every command it governs and
    # widen the duplicate-start window (the grace invariant in app.py).
    hydrate_timeout_seconds: int = 600
    # Separate, generous deadline for a SNAPSHOT dispatch, which must span a full
    # working-set upload (minutes for a large world). A stop holds the assignment
    # until its final snapshot settles. A dispatch that times out sooner keeps the
    # hold until the late answer or the reconciler's stale-stop arm.
    snapshot_timeout_seconds: int = 600
    # Separate, generous deadline for the STOP command's worker round-trip: a
    # graceful stop flushes the world and then kills the server, or, if the flush
    # fails, escalates (RCON stop, SIGTERM, SIGKILL), 550 s at worst
    # (CONFIGURATION.md Section 5.1). A dispatch that
    # times out first answers 503 for a stop the worker completes, and leaves the
    # row at (stopped, stopped, assigned) until the reconciler's stale-stop arm
    # clears it. ``reconciler.grace_seconds`` must stay above this
    # (``app._warn_reconciler_grace_floor``).
    stop_timeout_seconds: int = 600
    worker_credential: str | None = None
    tls: ControlTlsSettings = Field(default_factory=ControlTlsSettings)

    # A blank ``${MCD_API_CONTROL__WORKER_CREDENTIAL}`` arrives as "" rather than
    # unset; collapse it to None so the app factory's fail-fast (control enabled
    # without a credential) treats a blank as missing.
    _credential = field_validator("worker_credential")(_metadata_secret)

    @field_validator(
        "command_timeout_seconds",
        "hydrate_timeout_seconds",
        "snapshot_timeout_seconds",
        "stop_timeout_seconds",
    )
    @classmethod
    def _exceed_expiry_margin(cls, value: int) -> int:
        # A command is sent only while more than the expiry margin is left of its
        # budget, so a budget at or below it never dispatches at
        # all, even to an idle Worker. Reject it at load (fail-fast).
        if value <= EXPIRY_MARGIN_SECONDS:
            raise ValueError(
                f"must be greater than the {EXPIRY_MARGIN_SECONDS:g} s command "
                "expiry margin: a command is sent only while more than that is "
                "left of its budget, so a smaller budget never dispatches"
            )
        return value

    @property
    def restart_timeout_seconds(self) -> int:
        """Deadline for the RESTART command's worker round-trip.

        One RestartServer dispatch carries the same graceful stop leg as a stop
        (budgeted by ``stop_timeout_seconds``) and
        then the relaunch (the StartServer leg, budgeted by
        ``command_timeout_seconds``), so its deadline is the sum of the two —
        derived rather than a separate knob, so it can never drift below either leg.
        Not a term of the reconciler grace floor: the reconciler never replays a
        restart, and the start it may re-dispatch meanwhile cannot double-launch:
        it queues behind the restart in the Worker's per-server lane, or on a new
        session is refused BUSY by the reservation held across the whole restart.
        The reconciler reads this budget as how long it holds that start back while
        the row still reports the stop leg.
        """
        return self.stop_timeout_seconds + self.command_timeout_seconds


class LogSettings(_Section):
    """Observability (CONFIGURATION.md Section 5.10)."""

    level: Literal["debug", "info", "warning", "error"] = "info"
    format: Literal["json", "text"] = "json"


class MetricsSettings(_Section):
    """Prometheus exposition listener (CONFIGURATION.md Section 5.10).

    The exposition is served on its **own** HTTP listener, never on the public
    API port: the bundled Compose deployment fronts the API with ``cloudflared``,
    which forwards the whole public hostname to ``api:8000``, so a route there is
    a route on the internet. Like the relay's metrics endpoint (RELAY.md Section
    13) this listener is **opt-in and off by default** — a deployment that does
    not scrape binds no second port at all.

    ``host`` deliberately defaults to ``0.0.0.0`` and NOT to the relay's
    loopback. The API's canonical deployment is a container, where loopback means
    "reachable only from inside the API container" — no sibling service on the
    ``mcsd`` network, which is where a scraper runs, could ever reach it. **The
    protection is not the bind address**: it is that the port is never published
    to the host (``compose.yaml`` publishes only the HTTP API port) and that
    ``cloudflared`` targets ``:8000`` only. This mirrors ``server.host``, which
    binds ``0.0.0.0`` in the container for the same reason. An operator running
    the API outside a container — or publishing this port — must set ``host`` to
    a private address or firewall the port themselves (SECURITY.md Section 5).
    """

    enabled: bool = False
    host: str = "0.0.0.0"
    # 0..65535, with 0 meaning "bind an OS-assigned ephemeral port", matching
    # ``server.http_port``.
    port: int = Field(default=9090, ge=0, le=65535)


class DocsSettings(_Section):
    """OpenAPI schema and docs pages (CONFIGURATION.md Section 5.10).

    ``enabled`` mounts ``/api/openapi.json``, ``/api/docs``, ``/api/redoc`` and
    their ``/api/docs-assets`` on the HTTP API port. Off by default: under the
    bundled tunnel topology every route on that port is on the internet
    (SECURITY.md Section 5), and the schema is the complete route inventory. The
    webui client export reads ``app.openapi()`` in-process, so it does not need
    the route.
    """

    enabled: bool = False


class DatabaseSettings(_Section):
    """Persistence (CONFIGURATION.md Section 5.2).

    ``url`` and ``password`` are secrets. Loading puts ``user``, ``password`` and
    ``name`` in ``url``, which is all that a connection needs.
    """

    # Declared before ``url``, whose validator reads them.
    user: str | None = None
    password: str | None = None
    name: str | None = None
    url: str
    # Connection-pool sizing. The defaults are SQLAlchemy's own.
    pool_size: int = Field(default=5, gt=0)
    max_overflow: int = Field(default=10, ge=0)
    # How long a checkout waits for a connection while all of them are in use.
    # Explicit so an exhausted pool fails as an outage within a
    # known ceiling, rather than after SQLAlchemy's 30 s default.
    pool_timeout_seconds: float = Field(default=10.0, gt=0)
    # The driver's bounds on a database that hangs rather than refuses: a new
    # connection, its authentication included, and each exchange
    # with the server on one. Explicit so a hang fails as an outage within a known
    # ceiling, rather than after asyncpg's 60 s connect default or, for a
    # statement, never. A connection gone silent fails at up to twice the
    # statement bound: the driver waits the bound once more for the server to
    # confirm its cancel. Migrations are held to neither (migrations/env.py).
    connect_timeout_seconds: float = Field(default=5.0, gt=0)
    statement_timeout_seconds: float = Field(default=60.0, gt=0)

    # ``url`` is required and carries the DB password; a blank value (a blank
    # ``${MCD_API_DATABASE__URL}`` interpolation) passes the presence check but
    # boots an engine that cannot connect. Reject it at load.
    _nonblank_url = field_validator("url")(_require_nonblank)
    _blank_parts = field_validator("user", "password", "name")(_blank_to_none)

    @field_validator("url")
    @classmethod
    def _add_parts(cls, value: str, info: ValidationInfo) -> str:
        try:
            url = make_url(value)
            # The first ``@`` after the password's ``:`` ends the password, so with
            # one more the rest of it reads as a host, a database or a connect
            # option, and an error from the connection could name it.
            rest = value.partition("://")[2].partition(":")[2].partition("@")[2]
            readable = url.password is None or "@" not in rest
        except (ArgumentError, ValueError):
            # A port that is not a number is a plain ``ValueError``.
            readable = False
        if not readable:
            # Raised out here, so not chained: the error above can quote the URL, the
            # password included.
            raise ValueError(
                "must be a valid database URL: percent-encode the special characters "
                "in it, such as an @ in the password, or leave the password out and "
                "set database.password"
            )
        # compose cannot percent-encode the values it is given, so it passes them
        # apart from the URL. What the URL itself holds wins.
        user = None if url.username else info.data.get("user")
        password = None if url.password is not None else info.data.get("password")
        name = None if url.database else info.data.get("name")
        if password is not None and url.username is None and user is None:
            # A URL without a user has no place for a password. An empty one, as in
            # ``@host``, has: the user can then come from ``?user=`` or ``PGUSER``.
            raise ValueError(
                "must name a user before the host, as in user@host, or database.user "
                "must be set, when database.password is set"
            )
        if user is None and password is None and name is None:
            return value
        # ``set`` leaves a part given as ``None`` as it is.
        url = url.set(username=user, password=password, database=name)
        return url.render_as_string(hide_password=False)

    @model_validator(mode="after")
    def _enforce_lifecycle_lock_headroom(self) -> DatabaseSettings:
        # A lifecycle-gated operation holds its lock on one pooled connection and
        # opens its unit of work on another, so a one-connection pool deadlocks it
        # until ``database.pool_timeout_seconds``. Reject at load
        # (CONFIGURATION.md Section 5.2, fail-fast).
        if self.pool_size + self.max_overflow < 2:
            raise ValueError(
                "database.pool_size + database.max_overflow must be >= 2: a "
                "lifecycle-locked operation needs one connection for the lock and "
                "one for its unit of work"
            )
        return self


class StorageFsSettings(_Section):
    """Filesystem-backend settings (CONFIGURATION.md Section 5.2).

    ``root`` is the directory the ``fs`` adapter roots its tree at (STORAGE.md
    Section 2). Read when ``storage.backend`` is ``fs`` or ``remote-fs``; for
    ``remote-fs`` point it at the POSIX mount path (STORAGE.md Section 7.2).
    """

    root: str = "./data"


class StorageObjectSettings(_Section):
    """Object-storage-backend settings (CONFIGURATION.md Section 5.2).

    The S3-compatible endpoint/bucket and the access-key/secret-key credentials
    behind the ``object`` adapter (STORAGE.md Section 7.3). Validated whatever
    the backend, and used only when ``storage.backend = object``;
    endpoint/bucket/access_key/secret_key are required in that case, enforced at
    the edge. ``access_key`` / ``secret_key``
    are secrets sourced from the environment and masked in any dump (Section 5.2
    marks them secret); the timeout/retry knobs are non-secret.
    """

    endpoint: str | None = None
    bucket: str | None = None
    access_key: str | None = None
    secret_key: str | None = None
    # Explicit botocore transport budget so every object operation fails within a
    # known ceiling instead of inheriting botocore's hidden 60s connect/read +
    # legacy retries. Threaded into ``make_s3_client_factory``.
    # ``connect_timeout`` gates only the TCP connect, which should complete
    # quickly; a stalled connect need not burn a full read budget.
    connect_timeout_seconds: float = Field(default=10.0, gt=0)
    # ``read_timeout`` bounds a SINGLE socket read, not a whole transfer: a
    # multi-GB hydrate/snapshot/backup streams in bounded chunks (``_PART``), each
    # read carrying its own budget, so 60s is generous per chunk while still
    # capping a genuinely stalled read rather than hanging indefinitely. With
    # ``connect_timeout`` it also bounds how long the body of an upload request, a
    # PutObject or an UploadPart, may go without a chunk moving.
    read_timeout_seconds: float = Field(default=60.0, gt=0)
    # Total attempts (initial + retries) under the ``standard`` retry mode, which
    # replaces botocore's legacy mode with capped exponential backoff and a
    # broader retryable-error set. 5 matches the legacy de-facto attempt count.
    retry_max_attempts: int = Field(default=5, ge=1)
    # The SeaweedFS volume server's HTTP base URL, whose ``/status`` the capacity
    # probe reads (STORAGE.md Section 7.5). Unset or blank: the
    # object store's capacity is not measured.
    seaweedfs_volume_url: str | None = None


class StorageSettings(_Section):
    """Storage adapter selection + tuning (CONFIGURATION.md Section 5.2).

    ``backend`` selects the :class:`Storage` Port adapter. ``object`` binds the
    S3-compatible adapter (STORAGE.md Section 7.3) and fails fast at the edge
    without the keys it requires; ``remote-fs`` reuses the ``fs`` adapter over a
    POSIX mount (Section 7.2). ``version_retention`` bounds per-file retained versions
    (STORAGE.md Section 5).
    """

    backend: Literal["fs", "remote-fs", "object"] = "fs"
    fs: StorageFsSettings = Field(default_factory=StorageFsSettings)
    object: StorageObjectSettings = Field(default_factory=StorageObjectSettings)
    # 0 retains no prior versions (keep only the live file); a negative count is
    # meaningless.
    version_retention: int = Field(default=10, ge=0)


class SnapshotSettings(_Section):
    """Snapshot cadence (CONFIGURATION.md Section 5.4, FR-DATA-7).

    ``default_interval_seconds`` is the global periodic interval applied to every
    running server; a per-server override (stored on the ``Server`` config blob,
    DATABASE.md Section 7) replaces it. ``min_interval_seconds`` is the floor an
    override may not go below, guarding against snapshot thrash; the effective
    interval is clamped to at least this value. The default is capped at the
    override's one-year maximum: a larger one overflows the cadence tick's
    due-time math on every wake.
    """

    default_interval_seconds: int = Field(default=3600, gt=0, le=MAX_OVERRIDE_SECONDS)
    min_interval_seconds: int = Field(default=300, gt=0)

    @model_validator(mode="after")
    def _enforce_floor_below_default(self) -> SnapshotSettings:
        # The default interval is itself an effective cadence and is clamped to
        # the floor; a floor above the default would force every server above
        # the configured default, which is contradictory. Reject at load
        # (CONFIGURATION.md Section 5.4, fail-fast). Equal is fine.
        if self.min_interval_seconds > self.default_interval_seconds:
            raise ValueError(
                "snapshot.min_interval_seconds must be <= "
                "snapshot.default_interval_seconds"
            )
        return self


class ScheduleSettings(_Section):
    """General-scheduler tick cadence.

    Schedules themselves (cron / interval, per-server) live in the ``schedule``
    table; this only tunes how often the runner *wakes* to poll ``next_run_at``.
    ``tick_seconds`` is the loop resolution — a schedule can fire as often as
    every minute (the domain interval floor, matching cron's granularity); it
    defaults to twenty seconds. Capped at the runner's fixed late-run grace
    (``LATE_RUN_GRACE``, 300 s). A non-backup occurrence later than the grace is
    skipped as stale only on the first tick after the API starts, or when it
    came due before the previous tick began; one that waited for an earlier run
    of its own server, or for a free slot of the cap on long runs, is never
    stale. The first tick comes one ``tick_seconds`` after the start, so a
    coarser tick would skip there an occurrence that came due while the API was
    already up.

    Player warnings on stop/restart schedules key off this cadence too, in a pass
    of their own beside the tick, so a long scheduled action on any server does
    not delay them. Their send grace is ``max(60 s, tick_seconds)``, so a warning
    fires at worst one tick late, always strictly before the action, unless a
    warning pass itself runs long on a Worker slow to answer, or the server is
    mid-transition at the warn instant (a restart or a stop in flight). That
    warning is held: it goes out if the server runs again within the grace; it is
    consumed unsent, with only a DEBUG log, if the server reaches rest within it;
    and it is logged as missed, with a WARNING, if the server is still
    mid-transition when the grace runs out or the occurrence comes. A step whose
    offset is smaller than the tick can be skipped entirely — logged, never silent.

    ``shutdown_drain_seconds`` is how long an API shutdown waits for the runs
    in flight, a scheduled backup for one, before it cancels them. The default,
    zero, cancels at once: the api service has no ``stop_grace_period`` in
    ``compose.yaml``, so Docker kills it 10 s after the stop. A non-zero drain
    needs a grace above the drain, the backup's cleanup bound and the teardown, or
    Docker kills the API mid-drain and no cleanup runs.
    """

    tick_seconds: int = Field(default=20, gt=0, le=300)
    shutdown_drain_seconds: int = Field(default=0, ge=0)


class ReconcilerSettings(_Section):
    """Desired/observed divergence reconciler (CONFIGURATION.md Section 5.6).

    The reconciler periodically re-dispatches durable-but-unsent lifecycle intent
    (a start/stop committed before a crash, or a compensation-failure orphan) so a
    desired/observed divergence converges instead of lingering. It is gated on the
    control plane like the snapshot and schedule loops: with no Worker channel
    there is nothing to re-dispatch.

    ``interval_seconds`` is the loop resolution: how often it wakes to scan for
    diverged servers. ``grace_seconds`` is how long a divergence must persist
    before it is acted on, giving the normal in-flight lifecycle path time to
    converge (a mid-launch start reports ``starting``, not a divergence) before the
    reconciler intervenes. It is dominated by the hydrate budget because a start
    re-dispatch is hydrate-then-start and must not race an in-flight original
    dispatch. ``held_start_grace_seconds`` is the SHORTER grace applied
    only to a ``redispatch_start`` whose assigned Worker is connected AND already
    holds a fresh-enough working set, so the start skips hydrate and is
    command-only: the cross-worker duplicate-live-instance race the long grace
    guards cannot occur on
    a re-dispatch to the same already-connected Worker (its double-start guard
    rejects a second live start). All other paths keep the full ``grace_seconds``.
    ``refused_stop_grace_seconds`` is the SHORTER grace applied to a
    ``redispatch_stop`` whose previous stop dispatch the Worker REFUSED: the only
    thing the full grace protects on that path is ``> stop_timeout_seconds`` (never
    replay a stop whose first dispatch may
    still be running), and a returned refusal is the end of that round trip. It
    also applies to either stop-side action (``redispatch_stop`` or
    ``clear_stale_assignment``) for a stop that finished but whose write failed:
    that is recorded only while no stop and no final-snapshot upload
    can be in flight. Every other path —
    including a stop divergence with neither record, which may never have been
    dispatched at all — keeps the full ``grace_seconds``.
    ``backoff_base_seconds`` / ``backoff_max_seconds`` bound the per-server
    exponential backoff that prevents a persistently failing server from being
    retried every tick.
    """

    interval_seconds: int = Field(default=60, gt=0)
    grace_seconds: int = Field(default=660, gt=0)
    held_start_grace_seconds: int = Field(default=90, gt=0)
    # No timeout-derived floor, unlike the two graces above: they budget for a round
    # trip that may still be running, while this one is taken only once the Worker
    # has ANSWERED. The stock 30 matches ``backoff_base_seconds`` and sits below
    # ``interval_seconds``, so the first tick after a refusal acts on it.
    refused_stop_grace_seconds: int = Field(default=30, gt=0)
    backoff_base_seconds: int = Field(default=30, gt=0)
    backoff_max_seconds: int = Field(default=3600, gt=0)

    @model_validator(mode="after")
    def _enforce_backoff_ordering(self) -> ReconcilerSettings:
        # The exponential backoff caps the per-server delay at backoff_max_seconds;
        # a max below the base would clamp the very first retry below its base,
        # making the cap meaningless. Reject the inverted range at load (fail-fast).
        if self.backoff_max_seconds < self.backoff_base_seconds:
            raise ValueError(
                "reconciler.backoff_max_seconds must be >= "
                "reconciler.backoff_base_seconds"
            )
        # backoff_max_seconds is also the slack past next_eligible_at that keeps a
        # flapping server's backoff entry alive while it briefly sits in starting.
        # Too small a slack lets a still-diverged server in a slow modded
        # boot expire and reset its failure count, re-arming the crash-loop. Reject
        # a slack below the floor that a plausible boot window could outlast.
        if self.backoff_max_seconds < _RECONCILER_BACKOFF_EXPIRY_SLACK_FLOOR_SECONDS:
            raise ValueError(
                "reconciler.backoff_max_seconds must be >= "
                f"{_RECONCILER_BACKOFF_EXPIRY_SLACK_FLOOR_SECONDS}: it doubles as "
                "the backoff-entry expiry slack that keeps crash-loop damping "
                "alive across a slow (modded) boot's starting window; a smaller "
                "slack lets a still-diverged server expire and reset its failure "
                "count, re-arming the boot-crash loop"
            )
        return self


class JarGcSettings(_Section):
    """JAR-pool garbage collection cadence (CONFIGURATION.md Section 5.7).

    The GC reclaims pooled JARs no live server row references (a bounded DB scan
    diffed against the pool). The loop is gated on the control plane like the
    snapshot, schedule and reconciler loops. ``interval_seconds`` is how often it
    wakes to sweep; a pool grows slowly (one entry per distinct resolved JAR), so
    a daily default is ample. A platform admin can also trigger a sweep on demand.
    """

    interval_seconds: int = Field(default=86400, gt=0)


class PluginCacheGcSettings(_Section):
    """Plugin-cache garbage collection cadence (CONFIGURATION.md Section 5.12).

    The GC reclaims cached plugin/mod blobs no ``server_plugin`` row references.
    It runs on the object backend only, whether or not the control plane is
    enabled. ``interval_seconds`` is how
    often the loop wakes to sweep; a daily default matches the jar-pool GC.
    """

    interval_seconds: int = Field(default=86400, gt=0)


class StorageSweepSettings(_Section):
    """Crash-recovery storage sweep cadence (CONFIGURATION.md Section 5.15).

    The sweep is the backend-agnostic GC of orphan staging/snapshot prefixes
    plus orphan in-progress multipart aborts (STORAGE.md Section 4.3). It runs at
    startup and then every ``interval_seconds``, on every backend, whether or not
    the control plane is enabled. A pass that overlaps a live publish
    keeps the snapshot it is still filling. The resource-pack GC runs on the same
    interval, on the object backend only. Each pass, and the startup sweep, is
    followed by the row-less backup archive reclaim, which deletes
    a live server's archives no backup row names once
    ``rowless_archive_grace_seconds`` (7 days by default) has passed since a pass
    first saw them so, and a deleted server's archives but the one
    its delete kept once they are older than it. The grace must be
    longer than any backup takes to write.
    """

    interval_seconds: int = Field(default=86400, gt=0)
    rowless_archive_grace_seconds: int = Field(default=604800, gt=0)


class PortsSettings(_Section):
    """Game-port range for create-time auto-assignment.

    The API tracks each server's Minecraft game port (``server.game_port``,
    DATABASE.md Section 7) and assigns the lowest free in-range port at create,
    unique deployment-wide. ``range_start`` / ``range_end`` bound the assignable
    range (inclusive); the default ``25565..25664`` is a hundred-port window from
    the conventional Minecraft port. Both must be a valid TCP port (1..65535) and
    ``range_start <= range_end`` (an inverted range admits no assignable port).

    ``bedrock_range_start`` / ``bedrock_range_end`` bound the dedicated **UDP**
    window for per-server public Bedrock ports (``server.bedrock_port``),
    allocated when a server gets a Geyser plugin that it loads. An
    independent namespace from the TCP game-port range above (TCP and UDP ports
    do not collide); the default ``19132..19231`` starts at Bedrock's
    conventional port so the first allocation lands there.
    """

    range_start: int = Field(default=25565, gt=0, le=65535)
    range_end: int = Field(default=25664, gt=0, le=65535)
    bedrock_range_start: int = Field(default=19132, gt=0, le=65535)
    bedrock_range_end: int = Field(default=19231, gt=0, le=65535)

    @model_validator(mode="after")
    def _enforce_start_below_end(self) -> PortsSettings:
        # An inverted range (start > end) admits no port to assign; reject it at
        # load (fail-fast). Equal is fine (a single assignable port).
        if self.range_start > self.range_end:
            raise ValueError("ports.range_start must be <= ports.range_end")
        if self.bedrock_range_start > self.bedrock_range_end:
            raise ValueError(
                "ports.bedrock_range_start must be <= ports.bedrock_range_end"
            )
        return self


class MemoryLimitSettings(_Section):
    """Operator-configurable memory-limit defaults and ceiling.

    ``default_mb`` is the application-wide default memory allocation (MiB) for
    new servers when the create request omits ``memory_limit_mb``. ``None``
    leaves the server's limit blank. ``max_mb`` replaces the hardcoded 1 TiB
    ceiling, and a server with a blank limit runs under it;
    ``None`` preserves the 1 TiB ceiling, and a blank limit means no limit. Both
    must be at least the validation floor (512 MiB) and ``default_mb <= max_mb``
    when both are set.
    """

    default_mb: int | None = None
    max_mb: int | None = None

    @model_validator(mode="after")
    def _enforce_bounds(self) -> MemoryLimitSettings:
        floor = MEMORY_LIMIT_FLOOR_MB
        ceiling = MEMORY_LIMIT_CEILING_MB
        if self.default_mb is not None and self.default_mb < floor:
            raise ValueError(f"memory_limit.default_mb must be >= {floor}")
        if self.max_mb is not None and self.max_mb < floor:
            raise ValueError(f"memory_limit.max_mb must be >= {floor}")
        if (
            self.default_mb is not None
            and self.max_mb is not None
            and self.default_mb > self.max_mb
        ):
            raise ValueError("memory_limit.default_mb must be <= memory_limit.max_mb")
        # When max_mb is unset the runtime falls back to the hardcoded ceiling;
        # reject a default that exceeds it so the misconfiguration is caught at
        # startup rather than at every server-create request (fail-fast).
        if (
            self.default_mb is not None
            and self.max_mb is None
            and self.default_mb > ceiling
        ):
            raise ValueError(
                f"memory_limit.default_mb must be <= {ceiling} "
                f"(the built-in ceiling) when max_mb is not set"
            )
        return self


class RelaySettings(_Section):
    """Game-ingress relay control surface (CONFIGURATION.md, RELAY.md Section 13).

    ``enabled`` is the master switch (default off, RELAY.md Section 9): it gates
    serving ``RelayService`` on the gRPC listener, exposing ``join_hostname`` on
    server responses, and the session prune loop. ``credential`` is
    the shared secret the relay presents (a separate credential from the Worker's
    so they rotate independently, RELAY.md Section 6); ``base_domain`` builds
    ``<slug>.<base_domain>`` for ``join_hostname`` and is returned to the relay on
    Register. Both are required when ``enabled`` is true, enforced at the edge
    (app factory) like the Worker credential — declared optional here so a
    deployment that leaves the relay off need not supply them.
    ``session_retention_days`` is the ``game_session`` prune window.

    ``game_port`` / ``tunnel_port`` are the relay container's published host
    binds (RELAY.md Section 13): the game listener (players join here, fixed at
    25565 to keep joins port-less) and the Worker dial-back tunnel (25665). When
    ``enabled``, the allocator excludes any of these that fall inside the
    assignable game-port range so a server is never assigned a port the relay
    already holds on the host; they are otherwise unused here.
    """

    enabled: bool = False
    credential: str | None = None
    base_domain: str | None = None
    game_port: int = Field(default=25565, gt=0, le=65535)
    tunnel_port: int = Field(default=25665, gt=0, le=65535)
    # Bedrock ingress capability. ``bedrock_enabled`` gates
    # ``bedrock_port`` allocation, the Bedrock response surface and the tunnel
    # open; the deployment gate is ``enabled`` AND ``bedrock_enabled`` (a
    # Bedrock port has no meaning without the relay's UDP ingress path).
    # ``bedrock_tunnel_port`` is the relay container's published Bedrock tunnel
    # (QUIC) UDP listener host port; when the gate is on, the allocator excludes
    # it from the assignable Bedrock window like the TCP binds above.
    bedrock_enabled: bool = False
    bedrock_tunnel_port: int = Field(default=25675, gt=0, le=65535)
    # The prune window for game_session rows (RELAY.md Section 8). A zero window
    # would prune every session on each pass; require a positive number of days.
    session_retention_days: int = Field(default=90, gt=0)

    # A blank ``${MCD_API_RELAY__CREDENTIAL}`` / ``BASE_DOMAIN`` arrives as ""
    # rather than unset; collapse it to None so the app factory's fail-fast (relay
    # enabled without a credential or base domain) treats a blank as missing.
    _credential = field_validator("credential")(_metadata_secret)
    _base_domain = field_validator("base_domain")(_bare_hostname)


class WebuiSettings(_Section):
    """Built Web UI static-serving (CONFIGURATION.md Section 5.11, WEBUI_SPEC 7.7).

    ``dist_dir`` points at the built SPA directory (``webui/dist``). When set, the
    API mounts it as same-origin static files with an SPA fallback, so deep links
    and reloads resolve to ``index.html`` while API routes keep precedence. When
    unset (the default), nothing is mounted — dev (Vite proxy) and tests are
    unaffected. The path must be an existing directory containing an
    ``index.html`` when set; otherwise startup fails fast (Section 3).
    """

    dist_dir: str | None = None


class PasswordSettings(_Section):
    """Password hashing + policy (CONFIGURATION.md Sections 5.3 and 7.1).

    ``hash`` selects the :class:`PasswordHasher` adapter (Section 4). ``policy``
    selects the password-strength preset enforced at registration and password
    change (SECURITY.md Section 1); the preset fixes which strength rules fire.
    ``max_length`` stays an independent DoS guard.
    """

    hash: Literal["argon2", "bcrypt"] = "argon2"
    policy: Literal["low", "middle", "high"] = "middle"
    max_length: int = Field(default=128, gt=0)

    @model_validator(mode="after")
    def _enforce_preset_min_below_max(self) -> PasswordSettings:
        # A preset minimum length above the configured maximum admits no valid
        # password. Each preset ships a small min (<= 12), so this only fires
        # when an operator drives max_length unusually low; reject at load
        # (SECURITY.md Section 1, fail-fast). Equal is fine.
        if PRESETS[self.policy].min_length > self.max_length:
            raise ValueError(
                f"auth.password.policy={self.policy} requires "
                f"min_length {PRESETS[self.policy].min_length} <= max_length "
                f"{self.max_length}"
            )
        return self


class TokenSettings(_Section):
    """Token issuing/verification (CONFIGURATION.md Section 5.3).

    Parameters of the single ``TokenService`` JWT adapter (Section 4 note):
    ``algorithm`` is HS256, the only algorithm the API can sign with;
    ``signing_key`` is the secret used to sign access tokens. The key is
    declared optional here so the loader does not force it on processes that
    mount no auth endpoints; the app factory fails fast when it mounts the auth
    routers without a key (Section 3, fail-fast on a missing required secret).
    """

    # Constrained to the supported algorithm so a miscased/typo value fails at
    # load rather than slipping past the HS256 key-length floor below and only
    # failing at first JWT use (CONFIGURATION.md Section 5.3).
    algorithm: Literal["HS256"] = "HS256"
    signing_key: str | None = None
    access_ttl_seconds: int = Field(default=900, gt=0)

    # A blank ``${MCD_API_AUTH__TOKEN__SIGNING_KEY}`` arrives as "" rather than
    # unset; collapse it to None so the app factory's fail-fast (signing key
    # required to mount auth) treats a blank as missing rather than booting with
    # an empty key.
    _blank_signing_key = field_validator("signing_key")(_blank_to_none)
    refresh_ttl_seconds: int = Field(default=1209600, gt=0)
    # Grace window after a refresh token is rotated within which re-presenting the
    # predecessor is treated as a legitimate concurrent refresh (a fresh pair is
    # issued, the token family is kept) rather than theft. Outside the
    # window the reuse still revokes the whole family. Must be positive.
    refresh_reuse_grace_seconds: int = Field(default=60, gt=0)
    # Refresh-token httpOnly-cookie transport for the Web UI session.
    # The cookie name and the Secure flag are operator-configurable; the cookie's
    # Max-Age tracks ``refresh_ttl_seconds`` and its Path/SameSite are fixed in the
    # auth router (SameSite=Strict; Path=/api/auth). ``refresh_cookie_secure`` defaults
    # to True (HTTPS only); turn it off for plain-HTTP localhost dev so the browser
    # stores the cookie.
    refresh_cookie_name: str = Field(default="mcd_refresh", min_length=1)
    refresh_cookie_secure: bool = True
    # Lifetime of a download grant (a backup, a server export or a file) — the
    # self-authenticating URL a browser streams it from. Grants are TTL-only, not
    # single-use, so this window is the whole exposure of one leaking into an
    # access log; it only has to cover the round trip from mint to the browser
    # starting the download.
    download_grant_ttl_seconds: int = Field(default=30, gt=0)
    # Lifetime of the download cookie a redeemed grant is exchanged for — the
    # credential that survives an interrupted transfer, so a browser's
    # retry authenticates after the 30 s query-string window has closed. It never
    # reaches an access log, a browser history or a Referer (httpOnly, and no URL
    # carries it), so it can be longer than the grant; it is still the window in
    # which a leftover cookie in a shared browser re-reads its one resource, so it
    # defaults to ``access_ttl_seconds`` — no longer than an access token the same
    # user already holds. Its Path/SameSite/httpOnly are fixed in
    # ``download_cookie.py``; ``download_cookie_secure`` defaults to True (HTTPS
    # only), turn it off for plain-HTTP localhost dev so the browser stores it.
    download_cookie_ttl_seconds: int = Field(default=900, gt=0)
    download_cookie_secure: bool = True

    @field_validator("algorithm", mode="before")
    @classmethod
    def _reject_unsupported_algorithm(cls, value: object) -> object:
        # PyJWT signs the asymmetric algorithms (RS*/PS*/ES*/EdDSA) only with the
        # optional ``cryptography`` package, which the API does not ship, so one
        # would pass load and then fail at the first token issue. Fail
        # here instead, naming the one accepted value; this runs before the
        # Literal check so its generic message does not hide the reason. The
        # asymmetric explanation is added only for those families, so a typo
        # such as "hs256" is not blamed on missing asymmetric support.
        if value != "HS256":
            reason = ""
            if isinstance(value, str) and value.upper().startswith(
                ("RS", "PS", "ES", "ED")
            ):
                reason = (
                    ": asymmetric algorithms are not supported (PyJWT needs the "
                    "cryptography package for them, which the API does not ship)"
                )
            raise ValueError(
                "auth.token.algorithm must be HS256 (case-sensitive), "
                f"got {value!r}{reason}"
            )
        return value

    @model_validator(mode="after")
    def _enforce_hs256_key_length(self) -> TokenSettings:
        # For the symmetric HS256 the signing key is shared-secret entropy; a key
        # shorter than the 256-bit (32-byte) digest weakens the MAC. Reject a
        # too-short key at load (CONFIGURATION.md Section 5.3, fail-fast).
        if (
            self.signing_key is not None
            and len(self.signing_key.encode("utf-8")) < _HS256_MIN_KEY_BYTES
        ):
            raise ValueError(
                "auth.token.signing_key must be at least "
                f"{_HS256_MIN_KEY_BYTES} bytes for HS256"
            )
        return self

    @model_validator(mode="after")
    def _enforce_access_below_refresh(self) -> TokenSettings:
        # The refresh token exists to outlive the short-lived access token; an
        # access TTL >= the refresh TTL means the refresh expires no later than
        # the access token, defeating the refresh mechanism. Strict ``<``:
        # equal lifetimes are just as nonsensical. Reject at load
        # (CONFIGURATION.md Section 5.3, fail-fast).
        if self.access_ttl_seconds >= self.refresh_ttl_seconds:
            raise ValueError(
                "auth.token.access_ttl_seconds must be < auth.token.refresh_ttl_seconds"
            )
        return self


class BruteForceSettings(_Section):
    """Brute-force protection (CONFIGURATION.md Section 7.2).

    Per-username and per-IP failure thresholds over sliding windows, lockout with
    exponential back-off, and the artificial failure delay against timing-based
    enumeration (SECURITY.md Section 2).
    """

    enabled: bool = True
    # Thresholds must be >= 1 (a 0 threshold would lock out on the first attempt);
    # windows and lockout durations must be > 0 (a 0 window never accumulates, so
    # a threshold never trips and protection is silently disabled).
    username_threshold: int = Field(default=5, ge=1)
    username_window_seconds: int = Field(default=900, gt=0)
    ip_threshold: int = Field(default=20, ge=1)
    ip_window_seconds: int = Field(default=300, gt=0)
    lockout_base_seconds: int = Field(default=900, gt=0)
    lockout_max_seconds: int = Field(default=86400, gt=0)
    # The artificial failure delay against timing enumeration (SECURITY.md
    # Section 2). >= 0: 0 explicitly disables the delay; a negative value is
    # meaningless. Disabling it forgoes the timing-uniformity guarantee, so it is
    # an explicit operator choice rather than a silent default.
    delay_ms: int = Field(default=200, ge=0)
    # How often the background loop prunes ``login_attempt`` rows older than the
    # longest sliding window, independent of login events (SECURITY.md Section 3).
    # A failures-only attack never triggers the on-success prune, so this keeps
    # the append-only table bounded. Defaults to one hour.
    prune_interval_seconds: int = Field(default=3600, gt=0)

    @model_validator(mode="after")
    def _enforce_lockout_base_below_max(self) -> BruteForceSettings:
        # The lockout doubles from the base on each repeat and is capped at the
        # max (SECURITY.md Section 2); a base above the cap means the very first
        # lockout already exceeds its own ceiling, which is contradictory.
        # Reject at load (fail-fast). Equal is fine (a fixed-duration lockout).
        if self.lockout_base_seconds > self.lockout_max_seconds:
            raise ValueError(
                "auth.brute_force.lockout_base_seconds must be <= "
                "auth.brute_force.lockout_max_seconds"
            )
        return self


class RegistrationSettings(_Section):
    """Open-registration abuse controls (CONFIGURATION.md Section 7.4).

    ``POST /users`` is unauthenticated open registration (FR-AUTH-1); these knobs
    cover the abuse surface that authentication's FR-AUTH-4 hardening does not.
    ``open`` is the master switch: turning it off makes a private,
    admin-provisioned deployment reject self-registration while the admin surface
    keeps creating accounts. The per-IP cap reuses FR-AUTH-4's
    ``login_attempt``-backed sliding window and the same trusted-proxy client-IP
    resolution.
    """

    open: bool = True
    ip_limit_enabled: bool = True
    # Registrations per source IP before throttling. Must be at least 1 (a 0
    # threshold would block the first attempt), mirroring the brute-force
    # thresholds.
    ip_threshold: int = Field(default=5, ge=1)
    # Sliding window for the per-IP registration count. Must be positive (a 0
    # window never accumulates, silently disabling the cap). An hour is far wider
    # than the 5-minute login window: registration is a rare, deliberate action,
    # so a long window catches a slow flood.
    ip_window_seconds: int = Field(default=3600, gt=0)


class ProxySettings(_Section):
    """Reverse-proxy trust (CONFIGURATION.md Section 7.3).

    Forwarded client IPs, and the forwarded scheme, are honored only from
    explicitly trusted proxy peers (SECURITY.md Section 4); the per-IP
    brute-force counter depends on a trustworthy client IP.
    """

    trust_forwarded_headers: bool = False
    trusted_proxies: tuple[IPv4Network | IPv6Network, ...] = ()

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _parse_trusted_proxies(cls, value: object) -> object:
        # Each entry is an IP or a CIDR, parsed once here; host bits are allowed.
        # An entry that is neither, such as the hostname `cloudflared`, would match
        # no peer: the proxy would stay untrusted and every client behind it would
        # count as one. Reject it at load.
        if not isinstance(value, list | tuple):
            return value
        networks = []
        for entry in value:
            if not isinstance(entry, str):
                raise ValueError(f"{entry!r} is not an IP address or CIDR")
            networks.append(ip_network(entry, strict=False))
        return tuple(networks)


class AuthSettings(_Section):
    """Authentication configuration (CONFIGURATION.md Sections 5.3 and 7)."""

    password: PasswordSettings = Field(default_factory=PasswordSettings)
    token: TokenSettings = Field(default_factory=TokenSettings)
    brute_force: BruteForceSettings = Field(default_factory=BruteForceSettings)
    registration: RegistrationSettings = Field(default_factory=RegistrationSettings)
    proxy: ProxySettings = Field(default_factory=ProxySettings)


class Settings(BaseSettings):
    """The fully-resolved configuration injected into the wiring layer."""

    # ``extra="forbid"`` fails fast on unknown TOML keys. The env source feeds
    # only declared fields, so an ``MCD_API_*`` name that is under none of them is
    # silently ignored: the environment is shared and may legitimately carry
    # unrelated names. One under a known section reaches that section's own
    # ``extra="forbid"`` and is fatal.
    model_config = SettingsConfigDict(
        env_prefix="MCD_API_",
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
    )

    server: ServerSettings = Field(default_factory=ServerSettings)
    control: ControlSettings = Field(default_factory=ControlSettings)
    log: LogSettings = Field(default_factory=LogSettings)
    metrics: MetricsSettings = Field(default_factory=MetricsSettings)
    docs: DocsSettings = Field(default_factory=DocsSettings)
    database: DatabaseSettings
    storage: StorageSettings = Field(default_factory=StorageSettings)
    snapshot: SnapshotSettings = Field(default_factory=SnapshotSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    reconciler: ReconcilerSettings = Field(default_factory=ReconcilerSettings)
    jar_gc: JarGcSettings = Field(default_factory=JarGcSettings)
    plugin_cache_gc: PluginCacheGcSettings = Field(
        default_factory=PluginCacheGcSettings
    )
    storage_sweep: StorageSweepSettings = Field(default_factory=StorageSweepSettings)
    ports: PortsSettings = Field(default_factory=PortsSettings)
    memory_limit: MemoryLimitSettings = Field(default_factory=MemoryLimitSettings)
    webui: WebuiSettings = Field(default_factory=WebuiSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    relay: RelaySettings = Field(default_factory=RelaySettings)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Reorder so environment outranks the explicitly-passed file values
        # (init kwargs): env > TOML file > code defaults (CONFIGURATION.md
        # Section 2). dotenv / file-secret sources are unused by this loader.
        return (env_settings, init_settings)

    def masked_dump(self) -> dict[str, Any]:
        """Config snapshot safe to log: secret values replaced with ``***``."""

        auth = self.auth.model_dump()
        # The token signing key is a secret (CONFIGURATION.md Section 5.3); mask
        # it whenever present. ``None`` (no key configured) is not a secret.
        if auth["token"]["signing_key"] is not None:
            auth["token"]["signing_key"] = _MASK
        control = self.control.model_dump()
        # The Worker credential is a secret (CONFIGURATION.md Section 5.1); mask
        # it whenever present. ``None`` (control plane disabled) is not a secret.
        if control["worker_credential"] is not None:
            control["worker_credential"] = _MASK
        # The TLS private-key path is a secret (CONFIGURATION.md Section 5.1);
        # mask it whenever present. ``None`` (TLS not configured) is not a secret.
        if control["tls"]["key_file"] is not None:
            control["tls"]["key_file"] = _MASK
        storage = self.storage.model_dump()
        # The object-store access/secret keys are secrets (CONFIGURATION.md
        # Section 5.2); mask each whenever present. ``None`` (object backend
        # unused) is not a secret.
        for secret_key in ("access_key", "secret_key"):
            if storage["object"][secret_key] is not None:
                storage["object"][secret_key] = _MASK
        relay = self.relay.model_dump()
        # The relay credential is a secret (RELAY.md Section 6); mask it whenever
        # present. ``None`` (relay disabled) is not a secret.
        if relay["credential"] is not None:
            relay["credential"] = _MASK
        database = self.database.model_dump()
        # The database URL carries the DB password (CONFIGURATION.md Section
        # 5.2); mask both but keep the non-secret pool-sizing fields.
        database["url"] = _MASK
        if database["password"] is not None:
            database["password"] = _MASK
        return {
            "server": self.server.model_dump(),
            "control": control,
            "log": self.log.model_dump(),
            "metrics": self.metrics.model_dump(),
            "docs": self.docs.model_dump(),
            "database": database,
            "storage": storage,
            "snapshot": self.snapshot.model_dump(),
            "schedule": self.schedule.model_dump(),
            "reconciler": self.reconciler.model_dump(),
            "jar_gc": self.jar_gc.model_dump(),
            "plugin_cache_gc": self.plugin_cache_gc.model_dump(),
            "storage_sweep": self.storage_sweep.model_dump(),
            "ports": self.ports.model_dump(),
            "memory_limit": self.memory_limit.model_dump(),
            "webui": self.webui.model_dump(),
            "auth": auth,
            "relay": relay,
        }


def _read_toml(config_file: Path) -> dict[str, Any]:
    with config_file.open("rb") as handle:
        return tomllib.load(handle)


def load_settings(config_file: Path | None) -> Settings:
    """Load and validate settings with defaults < file < env precedence.

    Raises ``ValueError`` (pydantic ``ValidationError``) on a missing required
    key or an unknown key, so the caller fails fast at boot (CONFIGURATION.md
    Section 2).
    """

    file_values = _read_toml(config_file) if config_file is not None else {}
    return Settings(**file_values)


def describe_settings_error(exc: ValueError | OSError) -> str:
    """One line for a :func:`load_settings` failure, at startup or in a command.

    pydantic's own message runs over several lines, so a ``ValidationError`` is
    its first failing key and message and how many keys failed. A
    config file that cannot be read or parsed is its error's type and message.
    No validator here puts a secret's value in its message. A control character,
    such as one in a quoted TOML key, is written as an escape, as the log lines
    write it, so the line stays one line and cannot drive the terminal.
    """

    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        key = ".".join(str(part) for part in first["loc"]) or "settings"
        count = exc.error_count()
        errors = "1 error" if count == 1 else f"first of {count} errors"
        line = f"{key}: {first['msg']} ({errors})"
    else:
        line = f"{type(exc).__name__}: {exc}"
    return line.translate(LINE_ESCAPES)
