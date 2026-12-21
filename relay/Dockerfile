# The relay needs no JRE or Docker socket. Tags are pinned, no `latest`
# (docs/dev/DEPENDENCIES.md Section 1).

# Go 1.27.5 security fixes: docs/dev/DEPENDENCIES.md Section 4.
FROM golang:1.27.5 AS builder

WORKDIR /src

# Resolve modules first (cached across source-only changes).
COPY go.mod go.sum ./
RUN go mod download

COPY . .

ARG VERSION=0.0.0-dev

# CGO disabled -> a static binary that runs on the slim runtime base.
RUN CGO_ENABLED=0 GOOS=linux go build -ldflags "-X main.version=${VERSION}" -o /out/relay ./cmd/relay

FROM debian:bookworm-20261123-slim AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /out/relay /usr/local/bin/relay

# Unprivileged: every default listen port is above 1024.
RUN useradd --no-create-home --uid 10001 --shell /usr/sbin/nologin app
USER app

ENTRYPOINT ["/usr/local/bin/relay"]
