# Plan: Sandbox network isolation (proxy as the only neighbour)

## Problem / Goal

In `restricted` mode the sandbox can reach any service on the host listening on `0.0.0.0` (and `none`
mode has the same hole), without going through the filtering proxy. Reproduced on Docker 26.1.5: a
`--cap-drop ALL` container on a network created like ours fetched a file from a host listener at the
bridge gateway IP (`172.x.0.1`).

Cause: the per-session network is a Docker bridge, i.e. one L2 segment that the **host is a member of**
(the bridge device carries the gateway IP). That subnet is on-link for the sandbox, so the default
route via the proxy never applies to it; packets go to the host's `INPUT` chain. The proxy's
`FORWARD` filtering only sees traffic that is routed *through* it.

Goal: the sandbox shares a segment with **nothing but the proxy**. All egress is routed through the
proxy, which filters it. Rules live in the proxy container / network topology, not in the sandbox
(the sandbox can't be trusted to keep its own netns rules). Applies to `restricted`; `none` gets the
same segment minus any forwarding.

Second exposure found on the way: `nfs/entrypoint.sh` runs `unfsd` with `--network host`, no bind
address, exports `0.0.0.0/0`. The sandbox can reach it through the bridge gateway and mount the
exports itself. (The workspace mount does not need it on the sandbox network: the Docker daemon mounts
the NFS volume from the host netns at `127.0.0.1`.)

Verified experimentally (Docker 26.1.5, Linux, no gVisor): see "Verification".

## Design

### 1. Network with no host address

Create the session network with
`--opt com.docker.network.bridge.enable_ip_masquerade=false --opt com.docker.network.bridge.inhibit_ipv4=true`
and an explicit `--subnet`. `inhibit_ipv4` leaves the bridge device without an IP, so the host has no
address on the segment: a sandbox that tries `<subnet>.1` or any host IP gets nothing (verified).
`--internal` is **not** usable: Docker's isolation rules would also stop the proxy forwarding out
(same finding as in `opencode-jail`).

* Subnet: runwild picks one per session from a private pool (default `10.231.0.0/16` carved into /28s;
  configurable `network.subnet_pool`), skipping any subnet that overlaps an existing Docker network or
  a local route. The proxy/sandbox only need a handful of addresses. Collisions: retry with the next one.
* Fail closed: after creating the network, `docker network inspect` / `ip addr show br-<id>` must show
  no IPv4 address on the bridge; otherwise abort the session start with an error (old Docker that
  ignores the option → refuse, never fall back to the leaky topology).

### 2. Control channel needs nothing

The host already talks to the runner via `docker exec -i` + an in-container relay (`open_stream`,
`host/launch.py`), not over the network, so the host does not need to reach the sandbox IP. Nothing to
build. (`self.ip` is used only in a log line.) The stale "host can still reach it by IP" wording in
the `--internal`/`none` comments and in `docs/architecture/security.md` is corrected.

### 3. Proxy filtering

All in `proxy/init.sh`, `restricted` mode.

**`INPUT` (traffic addressed to the proxy itself), default `DROP`:**
accept `lo`, `ESTABLISHED,RELATED`, and `eth0` UDP/TCP 53 (dnsmasq). Nothing from `eth1` (the
default-bridge side) is accepted: the proxy offers no services to anything but the sandbox's DNS.

**`FORWARD` destination filter — block all non-public IPv4 space** (before the port ACCEPTs, as now).
Today: `10/8, 172.16/12, 192.168/16, 127/8, 169.254/16, 100.64/10`. Extend to the full special-use set:

| Range | What |
|---|---|
| `0.0.0.0/8` | "this network" |
| `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16` | RFC 1918: **the whole LAN** |
| `100.64.0.0/10` | CGNAT / Tailscale |
| `127.0.0.0/8` | loopback |
| `169.254.0.0/16` | link-local / cloud metadata |
| `192.0.0.0/24`, `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24` | IETF protocol + documentation |
| `198.18.0.0/15` | benchmarking |
| `224.0.0.0/4`, `240.0.0.0/4` | multicast, reserved, broadcast |

A single `ipset`-free chain (`BLOCKED_DST`) holds these so it is one place to audit. **No LAN
exception option** in this plan: restricted mode means no private ranges, full stop. (Users who need a LAN
service use `--network unrestricted`.)

**Host's own addresses (best effort):** a destination that is one of the host's *public* addresses
loops back to host services via the proxy's `eth1`. At session start, runwild passes the host's
non-private global addresses (`ip -o addr show scope global` filtered by the table above) to the proxy
as `BLOCK_HOST_IPS`, which adds `DROP` rules for them. Does not cover addresses acquired later;
documented as a limitation.

**IPv6:** the session network has no IPv6 (Docker default). The proxy sets `ip6tables -P FORWARD DROP`
and `INPUT DROP` anyway and `net.ipv6.conf.all.disable_ipv6=1`, so adding IPv6 later can't silently
open a path.

**DNS:** add `stop-dns-rebind` and `rebind-localhost-ok` off to `dnsmasq.conf`, so names resolving to
private addresses are refused at DNS time too. (Harmless belt-and-braces: the `FORWARD` filter already
drops the connection.)

**Unchanged:** TCP 80/443 whitelist, `BLOCKED_PORTS`, `tc` shaping, MASQUERADE on `eth1`, fail-safe
`deny_all`.

### 4. NFS helper binds to loopback

`unfsd -l 127.0.0.1` and exports restricted to `127.0.0.1(...)` instead of `0.0.0.0/0`. The Docker
daemon mounts from the host netns so the workspace mount is unaffected; the sandbox can no longer
reach the exports at all. The startup probe in `host/launch.py` (`open_connection("127.0.0.1", port)`)
already connects via loopback.

### 5. Modes

| Mode | Change |
|---|---|
| `restricted` | new topology + proxy filtering above |
| `none` | same segment-without-host-IP network, **no proxy**: nothing on the segment but the sandbox, so no neighbour to reach at all |
| `unrestricted` | untouched (plain bridge; documented as able to reach the host and LAN) |

## Implementation order

1. `proxy/init.sh`: `INPUT` default-drop, extended `BLOCKED_DST` chain, `BLOCK_HOST_IPS`, ip6tables,
   dnsmasq rebind protection. Keep the `deny_all` fail-safe covering the new rules.
2. `host/launch.py`: subnet allocation, `inhibit_ipv4` network creation, fail-closed check, `none` mode
   network, pass `BLOCK_HOST_IPS` to the proxy, fix stale comments.
3. `nfs/entrypoint.sh`: bind to loopback, restrict exports.
4. `tests/test_docker.py`: isolation tests (below).
5. Docs.

## Verification

Done before this plan (throwaway networks/containers, Docker 26.1.5, Linux):

* Baseline network: sandbox → gateway IP → host `0.0.0.0` listener: **reachable** (the bug).
* `inhibit_ipv4` network: bridge has no IPv4; sandbox cannot reach `<subnet>.1` or `172.17.0.1`.
* Proxy on that network + default bridge, sandbox default route via proxy: TCP 443 to a public IP
  works; port 22 blocked; host `docker0` IP on 80 and on a listener port blocked.

New automated tests (`tests/test_docker.py`, using the existing `network` fixture, skipped without
Docker): sandbox cannot connect to the bridge-gateway/host listener in `restricted` and `none`; cannot
reach a LAN/RFC-1918 address; cannot reach the proxy on any port except DNS; can still reach a public
HTTPS host in `restricted`; session startup fails if the bridge has an IPv4 address.

Still to verify manually (not testable on the dev host):

* gVisor (`runsc`) sandbox on the new network: egress through the proxy and the isolation checks.
* Docker Desktop (macOS): that `inhibit_ipv4` is honoured and proxy forwarding still works.
* Minimum Docker version; the fail-closed check covers older daemons.

## Files to change

| File | What |
|---|---|
| `proxy/init.sh` | `INPUT` default-drop; extended blocked-destination chain; `BLOCK_HOST_IPS`; ip6tables; dnsmasq rebind protection |
| `host/launch.py` | `inhibit_ipv4` network + subnet allocation; fail-closed check; `none`-mode network; pass host IPs to proxy; comments |
| `nfs/entrypoint.sh` | `unfsd -l 127.0.0.1`; exports limited to loopback |
| `tests/test_docker.py` | isolation tests |
| `config.yaml` / config loader | optional `network.subnet_pool` |

## Docs to update

* `docs/architecture/security.md`: correct the "Reaching the host or LAN" row, document `inhibit_ipv4`,
  the extended range table, the host-public-address limitation, `none` mode, NFS loopback binding;
  state that `unrestricted` reaches the host/LAN.
* `docs/architecture/python-repl-agent.md`: network section.
* `docs/user/getting-started.md`: if it describes network modes.
* Each updated section gets a "See also" link to this plan; on implementation move the plan to
  `docs/implemented-plans/` and update its `index.md`.
