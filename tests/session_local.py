"""Test-only session: the kernelrunner as a local subprocess instead of a container."""
import asyncio, os, socket, sys
from host.rpc import RunnerClient
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LocalSession:
    def __init__(self, softtimeout="120"):
        self.softtimeout, self.proc = softtimeout, None

    async def _spawn(self):
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        env = dict(os.environ, RUNWILD_TOKEN="tok", RUNWILD_PORT=str(port), RUNWILD_SOFTTIMEOUT=self.softtimeout)
        self.proc = await asyncio.create_subprocess_exec(sys.executable, os.path.join(ROOT, "runner", "kernelrunner.py"), env=env,
                                                         stderr=asyncio.subprocess.DEVNULL)
        async def open_stream():
            for _ in range(150):
                try:
                    return await asyncio.open_connection("127.0.0.1", port, limit=2**26)
                except OSError:
                    await asyncio.sleep(0.2)
            raise OSError("runner did not come up")
        return await RunnerClient.connect(open_stream, "tok")

    start = _spawn

    async def restart(self):
        await self.stop()
        return await self._spawn()

    async def wait_exit(self):
        return await self.proc.wait()

    async def stop(self):
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
