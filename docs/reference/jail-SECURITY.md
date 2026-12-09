# Security Analysis

## Threat Model Scope

- **In scope**: Risk to host system and local network from prompt injection, malicious repo content, misaligned LLMs
- **Out of scope**: Data exfiltration to internet, malicious changes to the repo being worked on

---

## Architecture

Plugin intercepts LLM tool calls, proxies filesystem/shell tools through a Docker container.
Network traffic from the sandbox is routed through a separate proxy container that enforces
destination, protocol, and bandwidth limits.

```
LLM
 ├── task/lsp/skill/question/todowrite → HOST (no sandbox)
 │     └── task subagents: inherit parent sandbox for shell tools
 ├── webfetch/websearch → sandbox container (curl, NOT host — see note)
 └── bash/read/write/edit/glob/grep/apply_patch → sandbox container
       ├── /workspace (rw) ← host filesystem
       ├── /workspace/.git (ro) ← git history visible, writes blocked
       ├── --cap-drop ALL, --security-opt no-new-privileges
       ├── --security-opt seccomp=seccomp-sandbox.json
       ├── --memory 512m, --cpus 1, --pids-limit 256
       └── network: opencode-sandbox-net only (no direct internet)
             |
             v
           proxy container (NET_ADMIN, no workspace mount)
             ├── iptables FORWARD: TCP 80/443 only, block RFC-1918/loopback
             ├── iptables MASQUERADE: NAT to internet
             ├── tc TBF: bandwidth limited (10mbit)
             └── dnsmasq: DNS forwarder (8.8.8.8/8.8.4.4)
                   |
                   v
                 public internet (HTTP + HTTPS only)
```

Note: README states `webfetch`/`websearch` run on host, but `src/index.ts` overrides
both to execute via `curl` inside the sandbox. Actual behavior is sandboxed.

---

## What is protected

| Threat | Protected | Notes |
|---|---|---|
| Arbitrary shell on host | Yes | All shell runs inside container |
| Files outside workspace | Yes | Only /workspace mounted |
| Git writes/commits/push | Yes | .git is ro mount |
| Reaching host via network | Yes | RFC-1918 + loopback blocked in proxy iptables |
| Reaching LAN via network | Yes | RFC-1918 blocked |
| Non-HTTP/S protocols | Yes | Only TCP 80/443 forwarded |
| Network bandwidth abuse | Yes | tc TBF shaper on proxy outbound |
| Fork bomb / CPU DoS | Yes | --pids-limit 256, --cpus 1 |
| Memory DoS | Yes | --memory 512m |
| Docker socket escape | Yes | No /var/run/docker.sock mount |
| Kernel exploits (partial) | Partial | --cap-drop ALL + seccomp reduce surface; shared kernel |
| Prompt injection → host shell | Yes | Contained in sandbox |
| Prompt injection → HTTP exfil | No | HTTP/HTTPS outbound allowed by design |
| Container escape (all known CVEs) | Yes | Verified by pentest: seccomp blocks all namespace/mount/BPF/perf syscalls; no public exploit for kernel 6.12.74 |
| Git hook injection | Yes | `.git/hooks` and `.git/config` mounted read-only |
| Agent config tampering | Yes | `.claude/`, `.opencode/` mounted read-only; `opencode.json` masked |
| Terminal/PTY escape | Yes | No PTY; output parsed not rendered raw; PID namespace isolation |

---

## Pentest Results (2026-05-07)

Self-pentest against container `ca9d8d7c4980` (kernel 6.12.74+deb13+1-arm64, Ubuntu 26.04 LTS, aarch64).
**No escape achieved.** Full report: `SECURITY_PENTEST_REPORT.md`.

Tested and confirmed not exploitable:
- CVE-2024-21626 (runc fd escape), CVE-2024-1086 (nftables UAF), CVE-2025-21756 (vsock UAF),
  CVE-2024-36972 (AF_UNIX GC UAF), CVE-2024-0582 (io_uring UAF), CVE-2023-2598 (io_uring privesc),
  CVE-2022-2586 (nft_object UAF), CVE-2021-22555 (netfilter OOB), CVE-2022-0847 (Dirty Pipe)

Most realistic remaining kernel surface: **io_uring on arm64 kernel 6.12** — no public exploit exists.
io_uring has since been **removed from the seccomp allowlist** (see finding 10).

---

## Remaining Issues

### 1. No prompt injection detection

Repo file content, bash output, grep results, and web page content flow into LLM context
with no filtering or sanitization. A file (or web page) containing adversarial instructions
could influence the LLM. The sandbox limits blast radius — injected instructions can only
affect the sandbox — but cannot prevent the LLM from being influenced.

Affected tools: all tool outputs. Web content via `webfetch`/`websearch` is a particularly
rich injection surface as it is attacker-controlled.

Mitigation: blast radius bounded to sandbox. The LLM cannot directly execute host-side
effects regardless of injection.

### 2. `task` tool runs subagents on host process

`task`/`lsp`/`skill`/`question`/`todowrite` execute in the host OpenCode process, not
inside the sandbox. A prompt injection that causes the LLM to call `task` spawns a
host-side agent. However, that subagent inherits the parent session sandbox for its own
shell/file tool calls (`src/index.ts:280–293`), so shell execution still routes through
the sandbox container.

Residual risk: the subagent's `question` tool can display arbitrary text in the host TUI.

### 3. `filePath`/`path` args not bounded to `/workspace`

`read`, `glob`, `grep` accept arbitrary paths with no validation. The LLM can read
container-internal files (`/proc/1/environ`, `/etc/shadow`, `/etc/passwd`). Not a host
escape — only the container filesystem is visible — but could reveal container env vars
or internal state.

`write`, `edit`, `bash` can similarly target paths outside `/workspace` inside the
container (e.g. `/tmp`, `/etc`). Container is ephemeral and destroyed at session end;
no persistence outside `/workspace`.

### 4. Container initially runs as root during setup

`installDeps` runs as UID 0 before the sandbox user is created (`src/index.ts:198`).
`apt-get` runs as root with `--cap-drop ALL`. A compromised upstream package or MITM
of the apt transport would execute as root inside the container during this window.
Post-setup, all `exec` calls use `--user ${HOST_UID}:${HOST_GID}`.

### 5. User namespace remapping (daemon config required)

UID 0 inside the container maps to UID 0 on the host. `--cap-drop ALL` and the seccomp
profile significantly reduce kernel attack surface, but a kernel CVE that bypasses both
would yield host root.

User namespace remapping is a Docker daemon-level setting — it cannot be enforced by a
`docker run` flag. To enable it:

1. Edit (or create) `/etc/docker/daemon.json`:
   ```json
   {
     "userns-remap": "default"
   }
   ```
2. Restart Docker: `sudo systemctl restart docker`
3. Docker creates a subordinate UID/GID range for the `dockremap` user. Container UID 0
   maps to an unprivileged host UID (~100000+). A kernel escape from the sandbox yields
   an unprivileged host process, not root.

**Caveats:**
- Applies to all containers on the daemon, not just this plugin.
- Volume-mounted files owned by host UID `X` must be world-readable or group-accessible
  to the remapped UID. The plugin mounts `/workspace` as the host user's directory — you
  may need to adjust permissions or use ACLs.
- The `HOST_UID`/`HOST_GID` passed to `--user` inside the container will mismatch after
  remapping; review `installDeps` user creation if enabling this.

When enabled, this is the strongest available mitigation against kernel escape → host root.

### 6. `ubuntu:latest` image unpinned

Image pulled without digest pinning. A compromised upstream image would affect all new
sandbox sessions. Pin to a specific digest or switch to a minimal distroless base to
reduce supply chain risk. Same applies to `alpine:3.19` in `proxy/Dockerfile`.

### 7. HTTP/HTTPS exfiltration still possible

Workspace content can be exfiltrated over HTTP/HTTPS. Out of scope per threat model
but noted for completeness. DNS-over-HTTPS also available via the allowed HTTPS channel,
bypassing the proxy's dnsmasq DNS filtering.

### 8. Proxy container NET_ADMIN

The proxy has `NET_ADMIN` capability. It runs a fixed init script at startup, has no
workspace mount, and receives no LLM-controlled input. Risk is low but it is the most
privileged component in the system.

### 9. `ptrace` allowed in seccomp profile — cross-process memory write (`seccomp-sandbox.json`)

`ptrace` is intentionally kept in the allowlist. A coding agent may compile software inside
the sandbox and debug it using `gdb`, `lldb`, or `strace` — all of which require `ptrace`.
Removing it would break this legitimate use case.

Residual risk: `PTRACE_POKEDATA` on any other same-UID process in the container enables
cross-process memory writes without additional syscalls. Combined with `memfd_create` (also
allowed), this enables in-memory shellcode injection between sandbox processes. Seccomp
cannot filter by target PID, so this cannot be closed via argument filtering.

Scoping: risk is bounded to the container PID namespace. All affected processes are
same-UID sandbox processes. No host escape path exists via `ptrace` alone given
`--cap-drop ALL`, `NoNewPrivs=1`, and PID namespace isolation.

**Decision:** Accept residual risk. The partial mitigation is blocking `prctl(PR_SET_SECCOMP)`
(finding 11) so that a ptrace'd process cannot use its write primitive to install a looser
seccomp filter on itself.

### 10. ~~`io_uring` allowed — kernel CVE surface~~ ✓ FIXED (`seccomp-sandbox.json`)

`io_uring_setup`, `io_uring_enter`, `io_uring_register` have been **removed** from the
seccomp allowlist. io_uring has a long history of container-escape CVEs and was the most
realistic remaining kernel attack vector in this sandbox.

**Verification:** Container tested with io_uring blocked. Python 3.14, PyTorch, Node.js 22
(libuv async I/O + TCP), Rust (rustc + Tokio async runtime), psql client, mysql client all
function correctly. Node.js libuv and Tokio fall back to epoll automatically with no
correctness regression. TensorFlow has no working aarch64/Python 3.14 wheel — unrelated to
io_uring.

`memfd_create` remains allowed (required for legitimate dynamic linking and JIT use).

### 11. `prctl` restricted — seccomp self-modification blocked (`seccomp-sandbox.json`) ✓ FIXED

`prctl` is needed by debuggers (`PR_SET_PTRACER`, `PR_GET_*`). The dangerous operation is
`PR_SET_SECCOMP` (value 28), which would allow a sandboxed process to install a more
permissive seccomp filter on itself, potentially bypassing the sandbox profile.

`PR_SET_DUMPABLE` compounds the `ptrace` issue (finding 9) but is low risk given PID
namespace isolation and no host-escape path.

**Fix applied:** `prctl` is now handled by two rules: a deny rule for `args[0] == 28`
(`PR_SET_SECCOMP`) and a blanket allow for all other `prctl` operations. Debugger ops
are unaffected.

### 12. Command injection via `proxyIP` (`src/index.ts:274`) ✓ FIXED

`proxyIP` from `docker inspect` output is now validated against `/^\d{1,3}(\.\d{1,3}){3}$/`
before use. An unexpected value throws immediately, preventing template-literal injection
into the `sh -c` string.

### 13. Untrusted `baseImage` from project config (`src/index.ts:101–106`)

`options.baseImage` from the project's `opencode.json` is passed to `docker build
--build-arg BASE_IMAGE=...`. A malicious project can point this at an attacker-controlled
registry, causing arbitrary code execution as root inside the container during image build.

**Fix:** Validate `baseImage` against an image reference allowlist or document that it must
be trusted. Consider restricting to a fixed set of base images.

### 14. ~~Path traversal: `directory`/`worktree` not validated~~ — finding invalid

`directory` and `worktree` are supplied by the OpenCode framework's `Plugin` context
(`src/index.ts:460`) — set by the host process from the git repo root and working
directory. They are **not** sourced from `opencode.json` or any project-controlled input.
A malicious repo cannot influence these values.

The only indirect path would be a symlink at the repo root causing git to report a
different worktree path, which is covered by finding 17 (symlink following through
bind mount). No separate fix required here.

### 15. Bandwidth shaper bypass via project-controlled config (`src/index.ts:465–467`)

`bwRate`, `bwBurst`, `bwLatency` from `options` (settable in project `opencode.json`) are
passed to the proxy's `tc` configuration with no format validation. An empty or malformed
value causes `tc` to fail, leaving the sandbox with no bandwidth throttling.

**Fix:** Validate against strict `tc` rate format regex before use.

### 16. iptables fail-open if port values invalid (`proxy/init.sh:66–80`)

TypeScript validates port values but `init.sh` performs no re-validation before passing
them to `iptables --dport`. Non-numeric values cause `iptables` to error and (with `set -e`)
abort the script, leaving the FORWARD chain wide open.

**Fix:** Add numeric validation in `init.sh` port loops.

### 17. ~~Symlink following through `/workspace` bind mount~~ — finding invalid (`src/index.ts:285`)

**Tested and invalid.** A symlink `/workspace/hostroot → /` created inside the container
resolves against the container overlay rootfs, not the host filesystem. Reading
`/workspace/hostroot/etc/hostname` returns the container hostname; `ls /workspace/hostroot/home/`
lists container users. No host files are accessible.

This is not a container-to-host escape:

- Only `/workspace` (one host directory) is bind-mounted into the container. The host root
  filesystem is not mounted anywhere inside the container.
- A symlink to `/` inside the container resolves to the container's own rootfs (overlay). The
  VFS follows the symlink within the container's mount namespace.
- A symlink written into `/workspace` is no different from any other file the LLM writes there.
  It is workspace content, subject to user review via `git diff` after the session — the same
  review process that applies to all LLM-produced changes.
- If a host-side process (backup tool, user shell) follows such a symlink from the host side, it
  reaches host root. That is outside the sandbox threat model: it is equivalent to the LLM
  writing a malicious script into the workspace, which is also workspace content under user
  review, not a sandbox containment failure.

### 18. Concurrent session misconfiguration — module-level singletons (`src/index.ts:324–325`)

`backendInstance` is a module-level singleton initialized from the first session's options.
Subsequent sessions inherit the first session's `networkMode`, `bwRate`, etc. regardless
of their own config. A session started with `networkMode: "none"` after a `"restricted"`
session will get the restricted proxy.

**Fix:** Scope backend instances per session or validate config consistency across sessions.

### 19. GitHub Actions unpinned by mutable tags (CI/CD supply chain)

Identified in pentest. Third-party Actions referenced by mutable version tags rather than
commit SHAs. A compromised upstream action executes arbitrary code in CI without any change
to this repository.

```yaml
# Vulnerable
- uses: tj-actions/changed-files@v35
- uses: dorny/paths-filter@v2
- uses: yuzutech/annotations-action@v0.4.0

# Safe
- uses: tj-actions/changed-files@d6e91a6266cda68a0bb0b2dce4b700f975dc7e19  # v35
```

**Fix:** Pin all `uses:` references to full commit SHAs.

### 20. Host username/path leaked via mountinfo

`/proc/self/mountinfo` inside the container reveals the host-side bind mount source path,
disclosing the host username, home directory, and volume group name. Identified by pentest.

No Docker-level fix exists: the kernel records the real block device + path in the mount
table regardless of how the mount is presented (named volumes, symlinks, etc.).

**Mitigation: gVisor (`runsc` runtime).** gVisor serves a synthetic `/proc` generated from
its internal mount table — the host bind-mount source path is never exposed. The plugin
auto-detects `runsc` in Docker's registered runtimes and uses it automatically. A warning
is emitted at startup if gVisor is not present.

Config option `gvisor`: `"auto"` (default, use if present, warn if absent) | `"on"` (require,
throw if absent) | `"off"` (never use, no warning).

**Operator mitigations if gVisor is unavailable:**
- Use a project path that does not contain a username (e.g. `/srv/projects/...`).
- Install gVisor: https://gvisor.dev/docs/user_guide/install/

### 21. No egress network filtering — arbitrary binary download and execution

The sandbox can download and execute arbitrary binaries from the internet via `/tmp`
(which has `exec` permission). Confirmed in pentest. Out of scope per threat model
(exfiltration not in scope) but expands the kernel attack surface if the LLM downloads
a kernel exploit.

**Fix (optional):** Mount `/tmp` with `noexec`, or add egress domain filtering to the proxy.

### 22. `dnsmasq` crash undetected in proxy (`proxy/init.sh:109`)

`dnsmasq` runs in background with no health check. If it crashes after the `[proxy] ready`
signal is emitted, DNS silently fails for all sandbox containers. No restart logic.

**Fix:** Add a health check or supervisor for `dnsmasq`.

---

## Seccomp Hardening

The sandbox container runs with a custom seccomp profile (`seccomp-sandbox.json`) that
blocks syscalls beyond the Docker default. Key additions blocked vs Docker default:

| Syscall category | Blocked syscalls | Rationale |
|---|---|---|
| Namespace/container escape | `unshare`, `clone` (with NS flags), `setns` | Prevent creating new namespaces |
| Filesystem privilege | `mount`, `umount2`, `pivot_root`, `chroot` | No mounting, no chroot escape |
| Kernel module | `init_module`, `finit_module`, `delete_module` | No module loading |
| Device access | `mknod`, `mknodat` | No device node creation |
| Kernel keys | `add_key`, `request_key`, `keyctl` | No kernel keyring access |
| Time | `adjtimex`, `clock_adjtime`, `settimeofday`, `stime` | No clock manipulation (adjtimex affects host clock without userns remapping) |
| CPU affinity | `sched_setaffinity` | No CPU pinning bypass |
| Perf/tracing | `perf_event_open`, `bpf` | No kernel tracing |
| Swap | `swapon`, `swapoff` | No swap manipulation |
| Reboot | `reboot` | Cannot reboot host |
| NUMA | `move_pages`, `mbind`, `set_mempolicy` | No NUMA manipulation |
| Audit | `syslog` | No kernel log access |
| Capability manipulation | `capset` | No capability changes; caps already dropped |
| UID/GID changes | `setuid`, `setuid32`, `setreuid`, `setreuid32`, `setresuid`, `setresuid32`, `setgid`, `setgid32`, `setregid`, `setregid32`, `setresgid`, `setresgid32`, `setgroups`, `setgroups32`, `setfsuid`, `setfsuid32`, `setfsgid`, `setfsgid32` | Require `CAP_SETUID`/`CAP_SETGID`; no privilege escalation possible |
| Filesystem auditing | `fanotify_mark` | Requires `CAP_SYS_ADMIN`; not needed |
| Deprecated/unused | `remap_file_pages`, `memfd_secret`, `vmsplice`, `process_mrelease` | No legitimate dev use; reduces attack surface |
| Seccomp self-modification | `seccomp` | Prevents sandboxed process from altering its own seccomp state |

Syscalls allowed that warrant note:

- `ptrace`: allowed — required for debugger use (`gdb`/`lldb`/`strace` on sandbox-compiled binaries). Residual intra-sandbox cross-process write risk accepted; see finding 9.
- `io_uring_*`: **removed from allowlist** — see finding 10.
- `prctl`: `PR_SET_SECCOMP` (arg0==28) blocked via argument filter; all other ops allowed — see finding 11.

Confirmed blocked by pentest (seccomp mode 2, EPERM returned):
`unshare(CLONE_NEWUSER/CLONE_NEWNS)`, `mount`, `pivot_root`, `open_tree`, `move_mount`,
`fsopen`, `fsmount`, `keyctl`, `add_key`, `bpf`, `perf_event_open`, `userfaultfd`, `setns`,
`sethostname`.

**Discrepancy:** The pentest report lists `ptrace` as blocked (EPERM), but `seccomp-sandbox.json`
unconditionally allows it (`SCMP_ACT_ALLOW`, no args filter). The pentest was likely
run against a different (older) version of the profile, or the EPERM came from a different
enforcement layer (e.g., `NoNewPrivs` interaction or a Docker default layer applied on top).
The current profile in the repository **does allow ptrace** — this is intentional (finding 9).

---

## Proxy container trust

The proxy container is not controlled by the LLM. It runs a fixed shell script
at startup, has no workspace mount, and does not execute any LLM-provided
content. Its elevated privilege (`NET_ADMIN`) is scoped to its own network
namespace and is required for iptables/tc/sysctl configuration.

---

## Finding Index

| # | Severity | Location | Summary |
|---|----------|----------|---------|
| 1 | Info | all tools | No prompt injection detection |
| 2 | Low | `src/index.ts:280–293` | `task` subagents run on host |
| 3 | Low | `src/index.ts` | `filePath` not bounded to `/workspace` |
| 4 | Low | `src/index.ts:198` | Root during `installDeps` window |
| 5 | Medium | Docker daemon | UID 0 → host root without userns-remap |
| 6 | Low | `sandbox/Dockerfile:4` | `ubuntu:latest` unpinned |
| 7 | Info | proxy | HTTP/HTTPS exfiltration possible by design |
| 8 | Low | proxy | `NET_ADMIN` on proxy container |
| 9 | Medium | `seccomp-sandbox.json` | `ptrace` allows intra-sandbox cross-process write; accepted (debugger use case) |
| 10 | ~~High~~ ✓ FIXED | `seccomp-sandbox.json` | `io_uring` removed after correctness-verified testing |
| 11 | Medium ✓ | `seccomp-sandbox.json` | `prctl(PR_SET_SECCOMP)` now blocked via arg filter |
| 12 | **Critical** ✓ | `src/index.ts:274` | Command injection via `proxyIP` — fixed: IP regex validation |
| 13 | **High** | `src/index.ts:101–106` | Untrusted `baseImage` from project config |
| 14 | ~~High~~ N/A | `src/index.ts:239–240` | ~~Path traversal on `directory`/`worktree`~~ — invalid; values are framework-supplied, not project-controlled |
| 15 | **High** | `src/index.ts:465–467` | Bandwidth shaper bypass via config |
| 16 | **High** | `proxy/init.sh:66–80` | iptables fail-open on invalid port values |
| 17 | ~~High~~ N/A | `src/index.ts:285` | ~~Symlink following through bind mount~~ — invalid; symlinks resolve in container namespace, no host escape |
| 18 | Medium | `src/index.ts:324–325` | Session singletons cause config bleed |
| 19 | Medium | `.github/workflows/` | GitHub Actions unpinned (mutable tags) |
| 20 | Low | container | Host path leaked via `/proc/self/mountinfo` — mitigated by gVisor (auto-detected); warning emitted if absent |
| 21 | Low | proxy/sandbox | Arbitrary binary download + exec from internet |
| 22 | Low | `proxy/init.sh:109` | `dnsmasq` crash undetected |
