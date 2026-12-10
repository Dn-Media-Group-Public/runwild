"""Host side of the JSON-RPC 2.0 link to the kernelrunner (one JSON object per line)."""
import asyncio
import json


class RunnerClient:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.events = asyncio.Queue()        # ("output"|"done"|"debug_prompt"|"clear"|"tell"|"closed", params)
        self.on_ask = None                   # fn(id, prompt)
        self.on_cancel_ask = None            # fn(id)
        self._task = asyncio.ensure_future(self._read())

    @classmethod
    async def connect(cls, host, port, token, timeout=30):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                reader, writer = await asyncio.open_connection(host, port, limit=2**26)
                break
            except OSError:
                if loop.time() > deadline:
                    raise
                await asyncio.sleep(0.2)
        writer.write((json.dumps({"jsonrpc": "2.0", "id": 0, "method": "auth", "params": {"token": token}}) + "\n").encode())
        line = await reader.readline()
        if not line or json.loads(line).get("result") is not True:
            raise ConnectionError("runner rejected the token")
        return cls(reader, writer)

    async def _read(self):
        try:
            while True:
                line = await self.reader.readline()
                if not line:
                    break
                msg = json.loads(line)
                m, p = msg.get("method"), msg.get("params", {})
                if m == "ask":
                    if self.on_ask:
                        self.on_ask(msg["id"], p["prompt"])
                elif m == "cancel_ask":
                    if self.on_cancel_ask:
                        self.on_cancel_ask(p["id"])
                elif m:
                    self.events.put_nowait((m, p))
        except (ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        self.events.put_nowait(("closed", {}))

    def notify(self, method, **params):
        try:
            self.writer.write((json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n").encode())
        except Exception:
            pass

    def respond(self, id, result):
        try:
            self.writer.write((json.dumps({"jsonrpc": "2.0", "id": id, "result": result}) + "\n").encode())
        except Exception:
            pass

    def execute(self, code, swallow_bdbquit=False):
        self.notify("execute", code=code, **({"swallow_bdbquit": True} if swallow_bdbquit else {}))

    def interrupt(self, kind, message):
        self.notify("interrupt", kind=kind, message=message)

    def debug_input(self, line):
        self.notify("debug_input", line=line)

    def close(self):
        self._task.cancel()
        self.writer.close()
