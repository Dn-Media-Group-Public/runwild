# Security

See also: [Plan: Python-REPL Agent](../implemented-plans/python-repl-agent.md) ·
[Architecture](python-repl-agent.md) · [Getting started](../user/getting-started.md)

The sandbox (`sandbox/`, `proxy/`, `nfs/`, `seccomp-sandbox.json`) is carried over from
`opencode-jail`, which copied it from: `--cap-drop ALL`, `no-new-privileges`, a custom seccomp
profile, memory/CPU/pids limits, read-only `.git`, a filtering egress proxy, and optional
gVisor/NFS workspace isolation. The reference material below (`docs/reference/jail-*.md`) is
that project's own security analysis and caveats, unedited; it documents the Docker/seccomp/
proxy mechanics that `runwild` reuses as-is. Two differences from where it was written:

* There is no tool-calling layer to route through the sandbox (`task`/`webfetch`/etc. in the
  jail's threat model) — the model's only interface is the Python REPL running *inside* the
  same locked-down container. There is nothing for it to reach "instead of" the sandbox.
* The model's code runs in the same OS process as `kernelrunner.py`, so it can in principle read
  the runner's JSON-RPC token from its own memory. That token only authenticates the runner port
  on the per-session Docker network; it is not a privilege boundary between the model and the
  container it is already running in.

## Threat model

In scope: damage to the host or local network from prompt injection, a malicious repository, or
a misaligned model. Out of scope: data exfiltration to the internet over the allowed HTTP/HTTPS
egress, and malicious changes the model makes to the repository it was asked to work on (that's
what `git diff` / code review is for).

## What's protected

See also: [Plan: Sandbox network isolation](../implemented-plans/sandbox-network-isolation.md)

| Threat | Protected |
|---|---|
| Arbitrary shell access to the host | Yes — everything the model runs is inside the container |
| Files outside `/workspace` | Yes — only `/workspace` is mounted |
| `.git` writes/commits/push | Yes — `.git` is a read-only mount |
| Reaching the host or LAN over the network | Yes in `restricted`/`none` — the session bridge has no host IP (`inhibit_ipv4`), so the proxy is the sandbox's only neighbour; the proxy drops all non-public IPv4 space (RFC-1918, CGNAT, loopback, link-local, multicast, reserved) and the host's public addresses at session start (addresses acquired later are not covered); its `INPUT` only accepts DNS. **`unrestricted` can reach the host and LAN.** The NFS helper listens on `127.0.0.1` only |
| Non-HTTP(S) protocols out | Yes — only TCP 80/443 are forwarded (`restricted`, the default) |
| Network bandwidth abuse | Yes — `tc` shaping on the proxy |
| Fork bombs / CPU exhaustion | Yes — `--pids-limit`, `--cpus` |
| Memory exhaustion | Yes — `--memory`; the kernel is OOM-killed and restarted, workspace files survive |
| Docker socket escape | Yes — the socket is never mounted in |
| Known container-escape CVEs | Yes, per a pentest — seccomp blocks the namespace/mount/BPF/perf syscalls they need |
| Kernel exploits in general | Partial — `--cap-drop ALL` + seccomp shrink the surface, but the kernel is shared |
| Data exfiltration over HTTP/HTTPS | No, by design — out of scope (see above) |

Full detail, the finding-by-finding pentest writeup, and the open caveats:
[`docs/reference/jail-SECURITY.md`](../reference/jail-SECURITY.md) and
[`docs/reference/jail-CAVEATS.md`](../reference/jail-CAVEATS.md).

## Sandbox user and workspace ownership

At startup runwild picks the strongest tier the host supports (never refuses over ownership; it logs
`tier: N` and warns if a probe file in `/workspace` is not owned by the host user):

| Tier | When | Sandbox `--user` | Escape lands as |
|---|---|---|---|
| 1. NFS | `nfs` not off, `mount.nfs` present, volume probe works | fixed `sandbox_uid:sandbox_gid` (10001; +1 if equal to the host's) | daemon's container root (unprivileged under `userns-remap`) |
| 2. Rootless Docker | `docker info` lists `rootless` | `0:0` | host user |
| 3. `userns-remap` passing the host uid through | `/proc/self/uid_map` maps the host uid to itself | host `uid:gid` | host user |
| 4. Plain bind mount | none of the above | host `uid:gid` | host root on a plain daemon; remapped uid under an unrelated remap |

In tier 1 `unfsd` runs as the host user (`--user`, `--cap-drop ALL`) and squashes all access to it
(`anonuid`/`anongid` from `HOST_UID`/`HOST_GID`). Under an unrelated `userns-remap` in tier 4 files get
the wrong owner: enable `userns-remap` with a `/etc/subuid` layout that maps the host uid to itself, or install `nfs-common`.
Detection only: runwild never edits daemon config.

See also: [Plan: Host-owned workspace files](../implemented-plans/host-uid-ownership.md)

## Defaults worth knowing

* **Network modes** (`--network`, fixed per session): `restricted` (default) routes all egress
  through a per-session proxy container limited to TCP 80/443, with private IP ranges blocked and
  bandwidth shaped; `unrestricted` uses the plain Docker bridge; `none` gives the sandbox no egress
  at all (the host can still reach it by IP, since it has to run the kernel protocol over TCP).
* **gVisor** (`runsc`), when registered with the Docker daemon, is used automatically so the host's
  project path never leaks through `/proc/self/mountinfo` inside the sandbox; without it, a warning
  is printed and the session still runs.
* **NFS workspace mode**, when available, serves the workspace to the container over a loopback NFS
  helper instead of a bind mount, for the same reason (hiding the real host path).
* The sandbox is removed (`--rm`-equivalent teardown) when the session ends; nothing persists
  outside `/workspace`, and sessions do not resume.
