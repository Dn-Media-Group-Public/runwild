"""Starts a real kernelrunner as a local subprocess and talks JSON-RPC to it (no docker)."""
import json, os, socket, subprocess, sys, threading, time, queue
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class RunnerProc:
    def __init__(self, softtimeout="120"):
        s = socket.socket(); s.bind(("127.0.0.1", 0)); self.port = s.getsockname()[1]; s.close()
        env = dict(os.environ, RUNWILD_TOKEN="tok", RUNWILD_PORT=str(self.port), RUNWILD_SOFTTIMEOUT=softtimeout)
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "runner", "kernelrunner.py")], env=env,
                                     stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                self.sock = socket.create_connection(("127.0.0.1", self.port)); break
            except OSError:
                time.sleep(0.1)
        self.f = self.sock.makefile("rwb", buffering=0)
        self.send({"jsonrpc": "2.0", "id": 0, "method": "auth", "params": {"token": "tok"}})
        assert json.loads(self.f.readline())["result"] is True
        self.q = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.f:
            self.q.put(json.loads(line))

    def send(self, obj):
        self.f.write((json.dumps(obj) + "\n").encode())

    def call(self, method, **params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def next(self, timeout=20):
        return self.q.get(timeout=timeout)

    def run(self, code, answers=None, timeout=20, until=("done", "debug_prompt")):
        """execute and collect messages up to done/debug_prompt; answers: reply to asks."""
        self.call("execute", code=code)
        return self.collect(answers, timeout, until)

    def collect(self, answers=None, timeout=20, until=("done", "debug_prompt")):
        out = {"stdout": "", "stderr": "", "result": "", "msgs": []}
        while True:
            m = self.next(timeout)
            out["msgs"].append(m)
            meth = m.get("method")
            if meth == "output":
                out[m["params"]["stream"]] += m["params"]["text"]
            elif meth == "ask":
                self.send({"jsonrpc": "2.0", "id": m["id"], "result": (answers or ["ans"]).pop(0)})
            if meth in until:
                out["end"] = m
                return out

    def close(self):
        self.proc.kill()
