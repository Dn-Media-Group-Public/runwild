# Plan: Host-owned workspace files and tiered sandbox user

Status: **implemented.** Step 1 experiments not run (no `mount.nfs` on the dev host): NFS root-ownership and userns-remap client behaviour are unverified; tiers 2/3 detection is covered only by the pure-function test.

## Problem / Goal

Files the model creates in `/workspace` must be owned by the host user, while keeping the
sandbox as contained as possible.

Today (`host/launch.py`):
- The sandbox image is built with `UID`/`GID` = the host user's, and the runner is exec'd with
  `--user host_uid:host_gid`. Ownership is right on a plain Docker daemon, and only there.
- The container's PID 1 (`sleep infinity`) still runs as container root, which is host root on a
  daemon without `userns-remap`.
- With `userns-remap` the container's uids are shifted (e.g. +100000), so workspace files end up
  owned by an unrelated host uid.
- NFS mode exports with `all_squash,anonuid=0,anongid=0` and `unfsd` runs as root, so (to be
  verified in step 1) files created through it are probably root-owned on the host.

Goal: pick the strongest containment the host supports, and keep file ownership correct on every
path. Never refuse to start because of ownership; warn instead.

## Design

### 1. Tier ladder (chosen at runtime)

The host uid/gid is read at runtime (`os.getuid()`/`os.getgid()`), never assumed.

| Tier | Condition | Sandbox `--user` | Ownership comes from | Escape lands as |
|---|---|---|---|---|
| 1. NFS | `nfs` not `off`, `mount.nfs` present, NFS volume probe succeeds (existing logic) | fixed unused uid/gid (`sandbox_uid`/`sandbox_gid`, default 10001) | `unfsd` squashes all access to the host uid/gid | daemon's container root (unprivileged if `userns-remap` is on) |
| 2. Rootless Docker | `docker info` security options contain `rootless` | `0:0` | daemon maps container root to the host user | host user |
| 3. Remap with host uid passed through | probe container's `/proc/self/uid_map` maps container uid = host uid to itself | host `uid:gid` | identity mapping | host user |
| 4. Plain bind mount | none of the above | host `uid:gid` | correct on a plain daemon; wrong under a remap that does not pass the host uid through | host root on a plain daemon; unprivileged remapped uid under an unrelated remap |

Notes:
- NFS cannot work under rootless Docker (it cannot mount NFS volumes), so tier 2 is a separate path
  rather than a variant of tier 1. If NFS setup fails, the existing fallback to a bind mount
  continues into tier 2/3/4 detection.
- If `sandbox_uid` equals the host uid, use `sandbox_uid + 1` (and likewise for the gid).
- Tiers 2 and 3 are weaker than tier 1 against a kernel escape: it lands as the host user.
  This is stated in the log line and in the security docs.

### 2. NFS server (tier 1)

- `nfs/entrypoint.sh`: exports use `anonuid=$HOST_UID,anongid=$HOST_GID` (env vars, validated as
  integers) in place of `0`.
- `host/launch.py` `nfs_mounts()`: run the `unfsd` container with `--user uid:gid --cap-drop ALL
  --security-opt no-new-privileges`. It then creates files as the host user and never needs root.
  The data mount must stay readable/writable by that user (it is the user's own workspace).
- Open point resolved in step 1: whether the NFS client inside the sandbox adds permission checks
  on top of the server's squashing, in particular under `userns-remap`. If it does, the plan's
  tier 1 uid choice is revisited before anything else is built.

### 3. Sandbox container user

- `docker run` for the sandbox gets `--user <tier user>` (table above), so PID 1 is no longer root
  in tiers 1, 3 and 4. The runner exec keeps its own `--user`, the same value.
- `sandbox/Dockerfile`: the `UID`/`GID` build args default to the fixed sandbox uid/gid and stop
  being passed per host user. The image tag drops the host uid/gid, so the image is shareable.
  (Tiers 3 and 4 run as host `uid:gid` through `--user` with no matching passwd entry; the
  runner and IPython must not need one. Verified in step 3.)

### 4. Detection and reporting

- New `detect_userns()` in `host/launch.py`: reads `docker info` (`rootless`, `userns` in
  security options) and runs one throwaway container to read `/proc/self/uid_map`.
  It runs only when tier 1 is not in use.
- After startup, an ownership check for every tier: the runner creates
  `/workspace/.runwild/ownership-probe`, the host `stat`s it and compares the owner with
  `os.getuid()`/`os.getgid()`, then deletes it. A mismatch **logs a warning**, never aborts. The
  warning names the tier and shows the `daemon.json` / `/etc/subuid` snippet that would fix it.
- The existing "sandbox ... up (network, gvisor, nfs, ip)" log line gains `tier: N` and, for
  tiers 2 and 3, "container escape lands as the host user".
- Detection only: the code never edits daemon configuration or system files.

### 5. Config

`host/config.yaml` / `host/config.py` `Defaults`: `sandbox_uid: 10001`, `sandbox_gid: 10001`
(integers, used by tier 1 only).

## Implementation order

1. Experiments (no code): with the current `nfs` image, check (a) whether files created through
   NFS are root-owned on the host, and (b) whether the NFS client in a container under
   `userns-remap` permits writes when the server squashes to the host uid. Record results at the
   top of this plan's implemented version.
2. Config fields and fixed-uid image build (Dockerfile args, image tag).
3. NFS: entrypoint env, `--user` for `unfsd`, sandbox `--user` fixed uid in tier 1.
4. `detect_userns()` and tier selection; tier 2 and 3 `--user` handling.
5. `docker run --user` for the sandbox in every tier.
6. Ownership probe and the log line.
7. Tests for tier selection (pure function over parsed `docker info` / `uid_map` text) and the
   uid-collision bump.
8. Docs.

## Files to change

| File | Change |
|---|---|
| `host/launch.py` | tier selection, `detect_userns()`, `--user` on sandbox and `unfsd`, ownership probe, log line, image tag |
| `host/config.py`, `host/config.yaml` | `sandbox_uid`, `sandbox_gid` |
| `sandbox/Dockerfile` | fixed default uid/gid |
| `nfs/entrypoint.sh` | `anonuid`/`anongid` from env |
| `runner/` | small probe handler to create the ownership-probe file |
| `tests/` | tier selection tests |

## Docs to update

- `docs/architecture/security.md`: tier ladder, what an escape lands as per tier, `userns-remap`
  recommendation.
- `docs/reference/jail-SECURITY.md` item 5 (user namespace remapping): replace the "adjust
  permissions or use ACLs" caveat with the tier behaviour.
- `docs/architecture/python-repl-agent.md`: sandbox startup description.
- `docs/user/getting-started.md`: short note on rootless Docker and the optional identity-map
  `subuid` layout for tier 3.
- `docs/implemented-plans/index.md` and each updated section: "See also" link on implementation.
