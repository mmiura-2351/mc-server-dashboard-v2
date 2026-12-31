# Bedrock (Geyser) Support

> Status: **Implemented** · Audience: contributors to `api/`,
> `worker/`, `webui/`, operators
>
> This document is the feature-level overview of Bedrock (Geyser) support:
> letting Bedrock-edition players join Java servers through the relay,
> worker-NAT-hidden. It covers what a user/operator needs to know — how
> Bedrock gets enabled on a server, how players find it, and the known
> limitations. For the network design (the QUIC datagram tunnel, the UDP
> and TCP ingress, flow demultiplexing, framing, signaling), see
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

The deployment-wide Bedrock gate (`relay.enabled` AND `relay.bedrock_enabled`,
`GET /api/meta` `bedrock_enabled`) must also be on, or Geyser detection
allocates nothing (`CONFIGURATION.md` Section 5.13). See
`../dev/DEPLOYMENT.md` "Bedrock (Geyser)" for turning it on.

## 3. Address model

RakNet has no SNI equivalent and Bedrock has no SRV record, so the relay
cannot route Bedrock the way it routes Java (by hostname read off the wire,
`RELAY.md` Section 3). The only viable discriminator is the destination
port, so each Bedrock-enabled server gets its own public port, on UDP and TCP,
from a dedicated window (`ports.bedrock_range_start..end`, default `19132..19231`,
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

- **The server does not see the real client IP.** Geyser and the server see
  the Worker's forwarder address, not the Bedrock player's real IP — per-client
  IP bans/rate-limits/logs are not accurate for Bedrock players. Real-IP
  passthrough (PROXY protocol v2, minding its interaction with RakNet's
  connection cookie) is not provided. The relay's own UDP ingress rate-limiting
  (`BEDROCK_TUNNEL.md` Section 8) does see the true client address — only the
  *server's* view is affected.
- **Without a signaling certificate, players confirm each server once.**
  Geyser signs each NetherNet join answer with a key it creates for the
  server. Mojang's NetherNet onboarding guide (Section 5.2) says that a client
  that reached the join signaling over plain HTTP asks the player to confirm
  that key the first time it sees it, and that one that reached it over TLS
  with a valid server certificate accepts it without asking. The relay serves
  the signaling over HTTPS when the operator gives it a certificate for the
  bare `<base_domain>` (`../dev/DEPLOYMENT.md` "Bedrock (Geyser)"). Geyser
  needs no setting for it and keeps signing. The certificate names the
  domain, so it does not cover a player who adds the server by IP address.
  Without one, the relay closes a TLS hello unanswered, as Geyser itself
  does, so a client that tries HTTPS first goes on as it would against Geyser
  directly. Neither the prompt nor that fallback has been checked with a
  retail Bedrock client.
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
  one of those identities self-allocates a Bedrock port once loaded and,
  once the server is running, opens a relay tunnel to its container port — both
  only while the deployment gate (`relay.enabled` AND `relay.bedrock_enabled`,
  Section 2) is on. Accepted without a code guard: uploading any plugin already
  grants in-container code execution, and the gate bounds the exposure to a
  single inbound public port, on UDP and TCP, on the uploader's own container.
