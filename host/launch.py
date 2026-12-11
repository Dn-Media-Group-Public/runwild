"""Docker lifecycle for one session: sandbox container (locked down like opencode-jail), per-session
network + proxy container, optional NFS workspace helper, and the kernelrunner inside it.
Ported from ../opencode-jail/src/index.ts (the spec for the exact flags).

The host talks to the runner via ``docker exec``; nothing is published on the host. Session networks
are bridges with no host IP (``inhibit_ipv4``), so the sandbox's only neighbour is the filtering proxy
(``restricted``) or nothing (``none``).
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import os
import random
import re
import secrets
import shutil
import socket
import sys
import tempfile
from pathlib import Path

from .rpc import RunnerClient

ROOT = Path(__file__).resolve().parent.parent
RUNNER_PORT = 7777
# stdio <-> runner socket, run inside the container; retries until the runner listens (up to 30s)
RELAY = """import os,socket,sys,threading,time
for _ in range(150):
    try: s = socket.create_connection(("127.0.0.1", %d)); break
    except OSError: time.sleep(0.2)
else: sys.exit(1)
def up():
    while (d := os.read(0, 65536)): s.sendall(d)
    s.shutdown(socket.SHUT_WR)
threading.Thread(target=up, daemon=True).start()
while (d := s.recv(65536)): os.write(1, d)
"""
PROXY_IMAGE = "runwild-sandbox-proxy:latest"
PORT_LIST_RE = re.compile(r"^(\d{1,5})(,\d{1,5})*$")
PREFIX = "runwild-sandbox"


sink = None       # set by the CLI to Chat.notice: stderr writes would scroll a full-screen terminal UI


def log(msg):
    if sink:
        sink(msg)
    else:
        print("[runwild] " + msg, file=sys.stderr, flush=True)


async def docker(*args, check=True, env=None):
    p = await asyncio.create_subprocess_exec("docker", *args, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE, env=env)
    out, err = await p.communicate()
    if check and p.returncode != 0:
        raise RuntimeError("docker %s failed (%d): %s" % (" ".join(args[:2]), p.returncode, (err or out).decode().strip()))
    return p.returncode, out.decode(), err.decode()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def host_public_ips():
    """Host's global IPv4 addresses (comma-separated): the proxy refuses them, they would loop back to the host."""
    out = os.popen("ip -4 -o addr show scope global 2>/dev/null").read()
    ips = [m for m in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out) if ipaddress.ip_address(m).is_global]
    return ",".join(ips)


async def detect_gvisor():
    rc, out, _ = await docker("info", "--format", "{{json .Runtimes}}", check=False)
    return rc == 0 and '"runsc"' in out


def detect_nfs():
    return bool(shutil.which("mount.nfs") or os.access("/usr/sbin/mount.nfs", os.X_OK))


def parse_uid_map(text):
    return [tuple(int(x) for x in l.split()) for l in text.splitlines() if len(l.split()) == 3]


def pick_tier(use_nfs, security_opts, uid_map, uid):
    """1 NFS, 2 rootless Docker, 3 userns-remap passing the host uid through, 4 plain bind mount."""
    if use_nfs:
        return 1
    if "rootless" in security_opts:
        return 2
    if "userns" in security_opts and any(i <= uid < i + n and o + uid - i == uid for i, o, n in uid_map):
        return 3
    return 4


def sandbox_ids(uid, gid, d):
    """Fixed sandbox uid/gid for tier 1, bumped when it collides with the host user's."""
    return d.sandbox_uid + (d.sandbox_uid == uid), d.sandbox_gid + (d.sandbox_gid == gid)


async def detect_userns():
    """(docker security options text, /proc/self/uid_map of a throwaway container)."""
    _, opts, _ = await docker("info", "--format", "{{.SecurityOptions}}", check=False)
    _, m, _ = await docker("run", "--rm", "alpine", "cat", "/proc/self/uid_map", check=False)
    return opts, parse_uid_map(m)


FIXES = {
    2: "", 3: "",
    4: 'enable user namespace remapping with host uid passed through: "userns-remap" in /etc/docker/daemon.json plus '
       '"<user>:<hostuid>:1\n<user>:100000:65536"-style /etc/subuid entries (see docs/architecture/security.md), or install NFS (nfs-common)',
    1: "check that the nfs helper runs with --user and anonuid/anongid from HOST_UID/HOST_GID",
}


def tree_hash(*paths):
    h = hashlib.sha256()
    for p in paths:
        for f in sorted(Path(p).rglob("*")) if Path(p).is_dir() else [Path(p)]:
            if f.is_file() and "__pycache__" not in f.parts:
                h.update(str(f.relative_to(ROOT)).encode()); h.update(f.read_bytes())
    return h.hexdigest()[:12]


async def image_exists(tag):
    return (await docker("image", "inspect", tag, check=False))[0] == 0


async def cleanup_orphans():
    """Remove leftovers of crashed sessions (exited containers, unused networks, NFS volumes)."""
    _, out, _ = await docker("ps", "-a", "--filter", "name=%s-" % PREFIX, "--filter", "status=exited",
                             "--filter", "status=dead", "--filter", "status=created", "--format", "{{.Names}}", check=False)
    for name in out.split():
        await docker("rm", "-f", name, check=False)
    _, out, _ = await docker("network", "ls", "--filter", "name=%s-net-" % PREFIX, "--format", "{{.Name}}", check=False)
    for net in out.split():
        _, n, _ = await docker("network", "inspect", net, "--format", "{{len .Containers}}", check=False)
        if n.strip() == "0":
            await docker("network", "rm", net, check=False)
    _, out, _ = await docker("volume", "ls", "--filter", "name=%s-vol-" % PREFIX, "--format", "{{.Name}}", check=False)
    for v in out.split():
        await docker("volume", "rm", v, check=False)


class Sandbox:
    """One session's containers. ``start()`` -> RunnerClient; ``restart()`` re-runs the runner."""

    def __init__(self, workspace, defaults, softtimeout=120, network=None, gvisor=None, nfs=None):
        self.dir = Path(workspace).resolve()
        self.d = defaults
        self.network = network or defaults.network
        self.gvisor_opt, self.nfs_opt = gvisor or defaults.gvisor, nfs or defaults.nfs
        self.softtimeout = softtimeout
        self.id = secrets.token_hex(6)
        self.token = secrets.token_urlsafe(32)
        self.name = "%s-%s" % (PREFIX, self.id)
        self.net_name = "%s-net-%s" % (PREFIX, self.id)
        self.proxy_name = "%s-proxy-%s" % (PREFIX, self.id)
        self.nfs_name = "%s-nfs-%s" % (PREFIX, self.id)
        self.volumes: list[str] = []
        self.tmp = None
        self.proc = None
        self.ip = None
        self.uid, self.gid = os.getuid(), os.getgid()
        self.tier, self.user = 4, "%d:%d" % (self.uid, self.gid)
        for p in (self.d.allowed_ports, self.d.blocked_ports):
            if p and not PORT_LIST_RE.match(p):
                raise ValueError("invalid port list: %r" % p)

    # ------------------------------------------------------------------ images
    async def ensure_images(self):
        if self.network == "restricted" and not await image_exists(PROXY_IMAGE):
            log("building proxy image ...")
            await docker("build", "-t", PROXY_IMAGE, str(ROOT / "proxy"))
        safe = re.sub(r"[^a-zA-Z0-9]+", "-", self.d.base_image).strip("-")
        self.image = "runwild-sandbox-%s-%s:latest" % (safe, tree_hash(ROOT / "sandbox", ROOT / "runner"))
        if not await image_exists(self.image):
            log("building sandbox image %s ..." % self.image)
            await docker("build", "-f", str(ROOT / "sandbox" / "Dockerfile"), "--build-arg", "BASE_IMAGE=" + self.d.base_image,
                         "-t", self.image, str(ROOT))

    # ------------------------------------------------------------------ network
    async def create_isolated_network(self):
        pool = ipaddress.ip_network(self.d.subnet_pool)
        subnets = list(pool.subnets(new_prefix=28))
        for _ in range(10):      # Docker rejects a subnet overlapping a network or local route: try another
            rc, _, err = await docker("network", "create", "--driver", "bridge", "--subnet", str(random.choice(subnets)),
                                      "--opt", "com.docker.network.bridge.enable_ip_masquerade=false",
                                      "--opt", "com.docker.network.bridge.inhibit_ipv4=true", self.net_name, check=False)
            if rc == 0:
                break
        else:
            raise RuntimeError("could not create session network: " + err.strip())
        # fail closed: an old Docker ignoring inhibit_ipv4 would leave the host reachable on the segment
        nid = (await docker("network", "inspect", "--format", "{{.Id}}", self.net_name))[1].strip()[:12]
        p = await asyncio.create_subprocess_exec("ip", "-4", "-o", "addr", "show", "dev", "br-" + nid,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await p.communicate()
        if out.strip():
            await docker("network", "rm", self.net_name, check=False)
            raise RuntimeError("session network bridge has a host IPv4 address (Docker too old for inhibit_ipv4?): "
                               + out.decode().strip())
    async def start_network(self):
        if self.network == "unrestricted":
            return []
        # restricted / none: a bridge the host has no address on, so the sandbox can't reach host services
        # (--internal would also stop the proxy forwarding out). No masquerade: the proxy does the NAT.
        await self.create_isolated_network()
        if self.network == "none":
            return ["--network", self.net_name]
        d = self.d
        await docker("run", "-d", "--name", self.proxy_name, "--network", self.net_name, "--cap-add", "NET_ADMIN",
                     "--sysctl", "net.ipv4.ip_forward=1", "--security-opt", "no-new-privileges",
                     "-e", "BW_RATE=" + d.bw_rate, "-e", "BW_BURST=" + d.bw_burst, "-e", "BW_LATENCY=" + d.bw_latency,
                     "-e", "BLOCK_HOST_IPS=" + host_public_ips(), "-e", "ALLOWED_PORTS=" + d.allowed_ports, "-e", "BLOCKED_PORTS=" + d.blocked_ports, PROXY_IMAGE)
        await docker("network", "connect", "bridge", self.proxy_name)
        for _ in range(60):
            _, out, err = await docker("logs", self.proxy_name, check=False)
            if "[proxy] ready" in out + err:
                break
            await asyncio.sleep(0.5)
        else:
            raise RuntimeError("proxy container %s did not become ready" % self.proxy_name)
        fmt = '{{index (index .NetworkSettings.Networks "%s") "IPAddress"}}' % self.net_name
        self.proxy_ip = (await docker("inspect", "--format", fmt, self.proxy_name))[1].strip()
        if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", self.proxy_ip):
            raise RuntimeError("proxy IP has unexpected format: %r" % self.proxy_ip)
        return ["--network", self.net_name, "--dns", self.proxy_ip]

    # ------------------------------------------------------------------ workspace mounts
    def _stubs(self):
        self.tmp = Path(tempfile.mkdtemp(prefix=PREFIX + "-"))
        for name in ("empty", "cursor", "vscode"):
            (self.tmp / name).mkdir()
            (self.tmp / name).chmod(0o555)
        (self.tmp / "empty-config").write_text("")
        (self.tmp / "empty-config").chmod(0o444)

    def _bind_mounts(self):
        t, ws = self.tmp, self.dir
        m = ["-v", "%s:/workspace:rw" % ws]
        if (ws / ".git").exists():       # a missing bind source would be created on the host
            m += ["-v", "%s/.git:/workspace/.git:ro" % ws]
            if (ws / ".git").is_dir():
                m += ["-v", "%s/empty:/workspace/.git/hooks:ro" % t]
        return m + ["-v", "%s/empty:/workspace/.claude:ro" % t, "-v", "/dev/null:/workspace/.aider.conf.yml:ro",
                    "-v", "%s/cursor:/workspace/.cursor:ro" % t, "-v", "%s/vscode:/workspace/.vscode:ro" % t]

    async def nfs_mounts(self):
        """unfs3 helper + NFS volumes: mountinfo inside the sandbox shows an NFS server, not the host path."""
        img = "runwild-sandbox-nfs:%s" % tree_hash(ROOT / "nfs")
        await docker("build", "-t", img, str(ROOT / "nfs")) if not await image_exists(img) else None
        port, sid = free_port(), self.id
        await docker("run", "-d", "--name", self.nfs_name, "--network", "host", "-e", "NFS_PORT=%d" % port, "-e", "SESSION_ID=" + sid,
                     "-e", "HOST_UID=%d" % self.uid, "-e", "HOST_GID=%d" % self.gid, "--user", "%d:%d" % (self.uid, self.gid), "--cap-drop", "ALL",
                     "-v", "%s:/sessions/%s/data:rw" % (self.dir, sid), "-v", "%s/.git:/sessions/%s/git:ro" % (self.dir if (self.dir / ".git").exists() else self.tmp / "empty", sid),
                     "-v", "%s:/sessions/%s/stubs:ro" % (self.tmp, sid), "--security-opt", "no-new-privileges", img)
        for _ in range(20):
            try:
                _, w = await asyncio.open_connection("127.0.0.1", port); w.close(); break
            except OSError:
                await asyncio.sleep(0.5)
        else:
            _, o, e = await docker("logs", self.nfs_name, check=False); logs = o + e
            raise RuntimeError("NFS helper did not start on port %d: %s" % (port, logs.strip()[-300:]))

        async def vol(name, device, ro):
            opts = "addr=127.0.0.1,port=%d,mountport=%d,nfsvers=3,nolock,soft,%s" % (port, port, "ro" if ro else "rw")
            await docker("volume", "create", "--driver", "local", "--opt", "type=nfs", "--opt", "o=" + opts,
                         "--opt", "device=" + device, name)
            self.volumes.append(name)
        v = "%s-vol-%s-" % (PREFIX, sid)
        await vol(v + "ws", ":/sessions/%s/data" % sid, False)
        await vol(v + "git", ":/sessions/%s/git" % sid, True)
        await vol(v + "stubs", ":/sessions/%s/stubs" % sid, True)
        rc, _, err = await docker("run", "--rm", "--mount", "type=volume,source=%sws,target=/probe" % v, "alpine", "ls", "/probe", check=False)
        if rc != 0:
            raise RuntimeError("NFS volume probe failed: " + err)
        m = ["--mount", "type=volume,source=%sws,target=/workspace" % v, "--mount", "type=volume,source=%sgit,target=/workspace/.git" % v]
        for sub in (".claude", ".cursor", ".vscode"):
            m += ["--mount", "type=volume,source=%sstubs,target=/workspace/%s" % (v, sub)]
        return m

    # ------------------------------------------------------------------ start / stop
    async def start(self) -> RunnerClient:
        if not shutil.which("docker"):
            raise RuntimeError("docker not found")
        if not self.dir.is_dir():
            raise RuntimeError("workspace %s is not a directory" % self.dir)
        await cleanup_orphans()
        use_gvisor = False
        present = await detect_gvisor()
        if self.gvisor_opt == "on" and not present:
            raise RuntimeError('gvisor "on" but the runsc runtime is not registered with Docker')
        if self.gvisor_opt != "off":
            use_gvisor = present
            if not present:
                log("WARNING: gVisor (runsc) not found; the host path is visible in /proc/self/mountinfo inside the sandbox")
        use_nfs = self.nfs_opt != "off" and detect_nfs()
        if self.nfs_opt == "on" and not use_nfs:
            raise RuntimeError('nfs "on" but nfs-common (mount.nfs) is missing')
        if self.nfs_opt == "auto" and not use_nfs:
            log("WARNING: nfs-common not found; the host path is visible in /proc/self/mountinfo inside the sandbox")
        try:
            await self.ensure_images()
            self._stubs()
            net_args = await self.start_network()
            mounts = None
            if use_nfs:
                try:
                    mounts = await self.nfs_mounts()
                except Exception as e:
                    log("WARNING: NFS workspace failed (%s); falling back to a bind mount" % e)
                    await self._rm_nfs()
            opts, uid_map = ("", []) if mounts else await detect_userns()
            self.tier = pick_tier(bool(mounts), opts, uid_map, self.uid)
            su, sg = sandbox_ids(self.uid, self.gid, self.d)
            self.user = {1: "%d:%d" % (su, sg), 2: "0:0"}.get(self.tier, self.user)
            mounts = mounts or self._bind_mounts()
            d = self.d
            await docker("run", "-d", "--name", self.name, *net_args, *(["--runtime=runsc"] if use_gvisor else []), *mounts, "--user", self.user,
                         "--workdir", "/workspace", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                         "--security-opt", "seccomp=%s" % (ROOT / "seccomp-sandbox.json"),
                         "--memory", d.memory, "--cpus", str(d.cpus), "--pids-limit", str(d.pids), self.image)
            if self.network == "restricted":     # default route through the proxy, set from a helper sharing the netns
                await docker("run", "--rm", "--network", "container:" + self.name, "--cap-add", "NET_ADMIN",
                             "--security-opt", "no-new-privileges", "alpine", "sh", "-c",
                             "ip route replace default via %s && ip route show" % self.proxy_ip)
            fmt = '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}'
            ips = (await docker("inspect", "--format", fmt, self.name))[1].split()
            self.ip = ips[0]
            log("sandbox %s up (network: %s, gvisor: %s, nfs: %s, ip %s, tier: %d%s)" % (
                self.name, self.network, use_gvisor, bool(self.volumes), self.ip, self.tier,
                "; container escape lands as the host user" if self.tier in (2, 3) else ""))
            await self.check_ownership()
            return await self.restart()
        except BaseException:
            await self.stop()
            raise

    async def check_ownership(self):
        """Warn (never abort) when a file the sandbox creates is not owned by the host user."""
        probe = "/workspace/.runwild/ownership-probe"
        rc, _, _ = await docker("exec", "--user", self.user, self.name, "sh", "-c", "mkdir -p /workspace/.runwild && touch " + probe, check=False)
        try:
            st = os.stat(self.dir / ".runwild" / "ownership-probe")
        except OSError:
            return log("WARNING: ownership probe failed; could not verify workspace file ownership")
        await docker("exec", "--user", self.user, self.name, "rm", "-f", probe, check=False)
        if (st.st_uid, st.st_gid) != (self.uid, self.gid):
            log("WARNING: tier %d: files created in /workspace are owned by %d:%d, not %d:%d. Fix: %s" % (
                self.tier, st.st_uid, st.st_gid, self.uid, self.gid, FIXES[self.tier] or "check the Docker daemon's user namespace setup"))

    async def restart(self) -> RunnerClient:
        """(Re)start the runner process in the running container and connect to it."""
        await self.kill_runner()
        env = dict(os.environ, RUNWILD_TOKEN=self.token)       # `-e NAME` copies it from our env: not in argv
        self.proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "--user", self.user, "-w", "/workspace", "-e", "RUNWILD_TOKEN",
            "-e", "RUNWILD_PORT=%d" % RUNNER_PORT, "-e", "RUNWILD_SOFTTIMEOUT=%s" % self.softtimeout,
            self.name, "/opt/venv/bin/python", "/opt/runwild/kernelrunner.py", env=env,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            return await RunnerClient.connect(self.open_stream, self.token)
        except OSError as e:
            if await self.container_gone():
                raise SessionGone("the sandbox container is gone")
            raise

    async def open_stream(self):
        """Reach the runner through `docker exec -i` (relay to localhost inside the container).
        Container IPs are not routable from the host on Docker Desktop (macOS/Windows)."""
        p = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", "--user", self.user, self.name, "/opt/venv/bin/python", "-c", RELAY % RUNNER_PORT,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=2**26)
        return p.stdout, p.stdin

    async def kill_runner(self):
        if self.proc and self.proc.returncode is None:
            await docker("exec", self.name, "pkill", "-f", "kernelrunner.py", check=False)
            await self.proc.wait()

    async def container_gone(self):
        _, out, _ = await docker("inspect", "--format", "{{.State.Running}}", self.name, check=False)
        return out.strip() != "true"

    async def wait_exit(self):
        """Exit code of the runner (e.g. 137 = killed, likely out of memory)."""
        code = await self.proc.wait()
        if await self.container_gone():
            raise SessionGone("the sandbox container is gone")
        return code

    async def _rm_nfs(self):
        for v in self.volumes:
            await docker("volume", "rm", v, check=False)
        self.volumes = []
        await docker("rm", "-f", self.nfs_name, check=False)

    async def stop(self):
        await docker("rm", "-f", self.name, check=False)
        await self._rm_nfs()
        if self.network != "unrestricted":
            await docker("rm", "-f", self.proxy_name, check=False)
            await docker("network", "rm", self.net_name, check=False)
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def stop_sync(self):
        """Best effort for atexit: remove everything with plain subprocess calls."""
        import subprocess
        for args in (["rm", "-f", self.name, self.proxy_name, self.nfs_name], ["network", "rm", self.net_name]):
            subprocess.run(["docker", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for v in self.volumes:
            subprocess.run(["docker", "volume", "rm", v], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)


class SessionGone(Exception):
    """The container no longer exists: the session ends."""
