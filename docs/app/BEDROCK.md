# Bedrock (Geyser) Support

> Status: **Implemented** · Audience: contributors to `api/`,
> `worker/`, `webui/`, operators
>
> This document is the feature-level overview of Bedrock (Geyser) support:
> letting Bedrock-edition players join Java servers through the relay,
> worker-NAT-hidden. It covers what a user/operator needs to know — how
> Bedrock gets enabled on a server, how players find it, and the known
> limitations. For the network design (the QUIC datagram tunnel, the UDP
> ingress, flow demultiplexing, framing), see
> [`BEDROCK_TUNNEL.md`](BEDROCK_TUNNEL.md); this document does not repeat that
> material. For the Java path the Bedrock tunnel rides alongside, see
> [`RELAY.md`](RELAY.md). For settings, see
> [`CONFIGURATION.md`](CONFIGURATION.md) Sections 5.8 and 5.13. For deployment
> (firewall rules, `.env`, manual verification against a real Bedrock client),
> see [`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) "Bedrock (Geyser)".

## Table of Contents

1. [Scope](#1-scope)
2. [Activation](#2-activation)
3. [Address model](#3-address-model)
4. [Known limitations](#4-known-limitations)

## 1. Scope

The relay, tunnel, port-allocation, and Geyser-detection machinery are all
**server-type-agnostic**: Geyser detection and `bedrock_port` allocation do not
consult the server type, whether Geyser arrives from the plugin catalog or a
local upload (Section 4 lists the manifest ids detection keys on). Bedrock
support by server type:

- **Paper**, **Fabric** and **NeoForge** are supported. The plugin catalog
  queries Modrinth with the server type's loader (`paper`, `fabric`,
  `neoforge`), and the Geyser project publishes builds for all three.
- **Forge** (MinecraftForge) is unsupported. The catalog queries Modrinth with
  the loader `forge`, and the Geyser project publishes no build for that
  loader, so the catalog offers no Geyser version on a Forge server.
- **Vanilla** is unsupported: it has no plugin/mod directory, so there is
  nowhere to install Geyser.

Where these docs emphasise **Paper**, that is about validation coverage only: a
real Bedrock client join is exercised end-to-end on Paper (with Floodgate;
Section 4's version-skew note bounds which server versions such a join works
against). Fabric and NeoForge are not covered by that end-to-end verification.

## 2. Activation

There is no dedicated "enable Bedrock" toggle and no auto-install. Installing
Geyser through the regular plugin flow **is** the enablement switch: the
dashboard detects Geyser on a server and automatically wires the network path
(allocates a `bedrock_port`, opens the relay tunnel once the server is
running). Only a copy that the server loads counts: one that is enabled and whose
side is not `client`. This also covers existing servers — install the plugin at rest and
the same detection applies on the next start.

Both install from the plugin catalog, though from different sources because the
two plugins ship differently — latest resolved at install time either way, no
pinning, no bundling:

- **Geyser**: from Modrinth, like any other plugin.
- **Floodgate**: Modrinth carries no Spigot/Paper build of Floodgate, so the
  catalog resolves it from GeyserMC's own download API instead; uploading the
  jar from [geysermc.org](https://geysermc.org/download#floodgate) is a
  supported fallback. Geyser auto-detects an installed Floodgate at runtime
  (`auth-type: FLOODGATE`) — no manual configuration is needed on either plugin.

The Worker owns four of Geyser's options. It sets them as environment variables
on every server container it attaches to the servers network
(`driver.container.network`, `CONFIGURATION.md` Section 6.3, which the shipped
Compose file sets). Geyser 2.13.0-b1360 or later, the build they were run with,
reads them over its config file, so the server's own Geyser config cannot
change them:

| Variable | Value | Why |
|---|---|---|
| `GEYSER_BEDROCK_WEBRTC_PORT` | `0` | Geyser's default: WebRTC on the Bedrock port, the one the tunnel carries. |
| `GEYSER_BEDROCK_SIGNALING_STUN_DISCOVERY` | `false` | The relay replaces every address in Geyser's join answer with its own, so Geyser need not ask public STUN servers for one at every start. |
| `GEYSER_ADVANCED_BEDROCK_SIGNALING_TRUSTED_PROXIES` | the Worker's address on the servers network | Geyser reads the player's address from the `X-Forwarded-For` header the relay sets, and does not apply its per-address connection limit to the Worker. |
| `GEYSER_ADVANCED_BEDROCK_PREFER_SIGNALING_PROXY_ADDRESS` | `true` | Geyser uses that address for the player's session too, and not the Worker's. |

The Worker reads its address at each container create: its own interface
address inside the subnets Docker lists for the servers network. It names that
address and not the subnet, because every container on the network runs
third-party code and could otherwise forge a player's address to another
server's Geyser. If the address cannot be read, the Worker logs a warning and
leaves out the last two options: joins still work, and Geyser takes the
Worker's address for every Bedrock player. Geyser then also applies its limit
of 8 signaling connections per address to the Worker, so every player shares
that limit. A Worker with no servers network sets none of the four. The Worker
leaves `transport` as the server's Geyser config sets it, and the relay
carries Geyser's default, `nethernet`. A server set to `both` keeps only
RakNet: Geyser logs an ERROR at start because RakNet and NetherNet would share
the Bedrock port, and the fix it suggests, a different `webrtc-port`, has no
effect while the Worker sets that variable (measured on Geyser Standalone
2.13.0-b1360).

The deployment-wide Bedrock gate (`relay.enabled` AND `relay.bedrock_enabled`,
`GET /api/meta` `bedrock_enabled`) must also be on, or Geyser detection
allocates nothing (`CONFIGURATION.md` Section 5.13). See
`../dev/DEPLOYMENT.md` "Bedrock (Geyser)" for turning it on.

## 3. Address model

RakNet has no SNI equivalent and Bedrock has no SRV record, so the relay
cannot route Bedrock the way it routes Java (by hostname read off the wire,
`RELAY.md` Section 3). The only viable discriminator is the destination UDP
port, so each Bedrock-enabled server gets its own public UDP port from a
dedicated window (`ports.bedrock_range_start..end`, default `19132..19231`,
`CONFIGURATION.md` Section 5.8).

A server's Bedrock address is therefore **`<base_domain>:<bedrock_port>`** —
the same base domain the Java path uses, but as the **bare apex** (which the
relay's `*.<base_domain>` wildcard does not cover — see
[`../dev/DEPLOYMENT.md`](../dev/DEPLOYMENT.md) "Bedrock (Geyser)" for the apex
`A`/`AAAA` record) with a per-server **port** instead of a per-server
**subdomain**, and the player must type that port (a Bedrock client's "Add
Server" screen has separate host and port fields). Server responses carry
`bedrock_address` / `bedrock_port` (null when the server loads no Geyser, as
when it is disabled or its side is `client`, or the deployment gate is off); the
Web UI surfaces them as a copyable badge
next to the Java `join_hostname` badge (see `../ui/WEBUI_SPEC.md`).

## 4. Known limitations

- **Only a NetherNet player's own address reaches Geyser.** The relay sets
  `X-Forwarded-For` on each NetherNet join request, and Geyser 2.13.0-b1360 or
  later takes the player's address from it, because the Worker names itself
  Geyser's trusted proxy (Section 2). A player who joins over RakNet still shows
  as the Worker's forwarder address, to Geyser and the server, so per-client IP
  bans/rate-limits/logs are not accurate for them: passthrough for RakNet (PROXY
  protocol v2, minding its interaction with RakNet's connection cookie) is not
  provided. The relay's own ingress rate-limiting (`BEDROCK_TUNNEL.md`
  Section 8) sees the true client address either way.
- **Floodgate's auth model does not cover Bedrock players in moderation
  tooling keyed on Java identity.** Bedrock players join without a Java
  account (a Floodgate-prefixed username and a Floodgate UUID). Any
  whitelist/ban/group membership keyed on a Java username or UUID does not
  match them.
- **Geyser/server version skew.** The Geyser catalog always resolves the
  latest release, which targets the newest Java Minecraft version. Geyser
  still boots and answers RakNet against an older server, but a real Bedrock
  client's join needs the two protocol versions to line up — either update
  the server or install ViaVersion on it to bridge the gap.
- **Detection trusts jar-declared identity.** Geyser detection keys on the
  jar's declared manifest id — `Geyser-Spigot` (Paper `plugin.yml` `name`),
  `geyser-fabric` (Fabric `fabric.mod.json` `id`), or `geyser_neoforge`
  (NeoForge `neoforge.mods.toml` `modId`, a descriptor the manifest parsers of
  the `neoforge` and `forge` types read) — or the Modrinth project id
  (`is_geyser_plugin`), so a hostile locally-uploaded jar that merely declares
  one of those identities self-allocates a Bedrock UDP port once loaded and,
  once the server is running, opens a relay tunnel to its container port — both
  only while the deployment gate (`relay.enabled` AND `relay.bedrock_enabled`,
  Section 2) is on. Accepted without a code guard: uploading any plugin already
  grants in-container code execution, and the gate bounds the exposure to a
  single inbound public UDP port on the uploader's own container.
