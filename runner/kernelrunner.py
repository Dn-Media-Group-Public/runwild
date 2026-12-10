"""In-container runner: an IPython shell behind one authenticated TCP port (JSON-RPC 2.0,
one JSON object per line).

host -> runner   execute{code,swallow_bdbquit?}  interrupt{kind,message}  debug_input{line}
runner -> host   output{stream,text}  done{n,ok}  debug_prompt{text,prompt}
                 tell{text}  ask{prompt} (request)  cancel_ask{id}  clear{}

The shell lives in this process (main thread, own event loop) so signals, async cells and
the debugger work directly. A reader thread keeps serving the socket while a cell blocks.
Exits when the host connection drops.
"""
import asyncio
import builtins
import contextlib
import hmac
import io
import json
import os
import select
import socket
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runwild  # noqa: E402

_rt = runwild._rt
SYNC = b"\x00RWSYNC:"


class Conn:
    def __init__(self, sock):
        self.f = sock.makefile("rwb", buffering=0)
        self.lock = threading.Lock()

    def send(self, obj):
        data = (json.dumps(obj) + "\n").encode()
        with self.lock:
            try:
                self.f.write(data)
            except OSError:
                os._exit(0)

    def lines(self):
        for line in self.f:
            if line.strip():
                yield json.loads(line)


class Capture:
    """Redirects fd 1 and 2 into pipes and forwards what arrives as output{stream,text}.
    Catches output of subprocesses too. sync() waits until everything written so far was forwarded."""

    def __init__(self, conn):
        self.conn = conn
        self.streams = {}
        self.cond = threading.Condition()
        self.seen = {1: 0, 2: 0}
        self.counter = 0
        for fd in (1, 2):
            r, w = os.pipe()
            os.dup2(w, fd)
            os.close(w)
            self.streams[r] = (fd, "stdout" if fd == 1 else "stderr", io.TextIOWrapper(io.BytesIO()))
        self.buf = {r: b"" for r in self.streams}
        import codecs
        self.dec = {r: codecs.getincrementaldecoder("utf-8")(errors="replace") for r in self.streams}
        for fd, name in ((1, "stdout"), (2, "stderr")):
            stream = io.TextIOWrapper(io.FileIO(fd, "w", closefd=False), encoding="utf-8",
                                      errors="replace", line_buffering=True, write_through=True)
            setattr(sys, name, stream)
            setattr(sys, "__%s__" % name, stream)
        threading.Thread(target=self.pump, daemon=True).start()

    def emit(self, r, data):
        if data:
            text = self.dec[r].decode(data)
            if text:
                self.conn.send({"jsonrpc": "2.0", "method": "output",
                                "params": {"stream": self.streams[r][1], "text": text}})

    def pump(self):
        while True:
            ready, _, _ = select.select(list(self.streams), [], [])
            for r in ready:
                chunk = os.read(r, 65536)
                if not chunk:
                    continue
                buf = self.buf[r] + chunk
                while True:
                    i = buf.find(SYNC)
                    if i < 0:
                        break
                    end = buf.find(b"\x00", i + 1)
                    if end < 0:
                        break
                    self.emit(r, buf[:i])
                    with self.cond:
                        self.seen[self.streams[r][0]] = int(buf[i + len(SYNC):end])
                        self.cond.notify_all()
                    buf = buf[end + 1:]
                cut = buf.rfind(b"\x00")
                if cut >= 0 and len(buf) - cut < 64:   # maybe the start of a token
                    self.emit(r, buf[:cut])
                    buf = buf[cut:]
                else:
                    self.emit(r, buf)
                    buf = b""
                self.buf[r] = buf

    def sync(self):
        for s in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                s.flush()
        self.counter += 1
        n = self.counter
        for fd in (1, 2):
            os.write(fd, SYNC + str(n).encode() + b"\x00")
        with self.cond:
            self.cond.wait_for(lambda: self.seen[1] >= n and self.seen[2] >= n, timeout=3)


class NoStdin:
    def _fail(self, *a, **k):
        from IPython.core.error import StdinNotImplementedError
        raise StdinNotImplementedError("raw_input was called, but this frontend does not support input requests.")
    read = readline = readlines = __next__ = _fail

    def isatty(self):
        return False


def make_shell(conn, capture):
    from IPython.core.interactiveshell import InteractiveShell
    from traitlets.config import Config
    cfg = Config()
    cfg.HistoryManager.hist_file = ":memory:"
    shell = InteractiveShell.instance(config=cfg, colors="NoColor")

    def showtraceback_out(self, etype, evalue, stb):   # tracebacks go to stderr, like the real terminal
        capture.sync()
        sys.stderr.write(self.InteractiveTB.stb2text(stb) + "\n")
    shell.system = shell.system_raw   # default uses a pexpect pty that forwards stdin: `!cat` would hang
    InteractiveShell._showtraceback = showtraceback_out
    structured = shell.InteractiveTB.structured_traceback

    def structured_trimmed(etype, evalue, etb, *a, **k):
        return structured(etype, evalue, runwild._trim_handler_frames(etb), *a, **k)
    shell.InteractiveTB.structured_traceback = structured_trimmed

    hook = type(shell.displayhook)
    orig_call = hook.__call__

    def displayhook_call(self, result=None):    # Out[n]: repr as its own stream
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            orig_call(self, result)
        if buf.getvalue():
            capture.sync()
            conn.send({"jsonrpc": "2.0", "method": "output",
                       "params": {"stream": "result", "text": buf.getvalue()}})
    hook.__call__ = displayhook_call
    return shell


async def run_cell(shell, conn, capture, code, swallow_bdbquit=False):
    _rt.cell_running = True
    runwild._arm()
    task = None
    ok = True
    n = shell.execution_count
    try:
        try:
            transformed = shell.transform_cell(code)
            exc = None
        except Exception:
            transformed, exc = code, sys.exc_info()
        task = _rt.cell_task = asyncio.ensure_future(shell.run_cell_async(
            code, store_history=True, silent=False, shell_futures=True,
            transformed_cell=transformed, preprocessing_exc_tuple=exc))
        try:
            res = await task
            ok = res.error_before_exec is None and res.error_in_exec is None
            import bdb
            if isinstance(res.error_in_exec, bdb.BdbQuit):    # IPython swallows it; the model must see it
                e = res.error_in_exec
                if swallow_bdbquit:                           # ... unless it is the human's own `q`
                    ok = True
                else:
                    shell.showtraceback(exc_tuple=(type(e), e, e.__traceback__))
        except asyncio.CancelledError as e:
            ok = False
            sys.stderr.write("CancelledError: %s\n" % (e.args[0] if e.args else ""))
    finally:
        runwild._disarm()
        _rt.cell_running = _rt.in_pdb = False
        _rt.cell_task = None
        capture.sync()
    conn.send({"jsonrpc": "2.0", "method": "done", "params": {"n": n, "ok": ok}})


def serve_socket(port, token):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(1)
    while True:
        s, _ = srv.accept()
        conn = Conn(s)
        try:
            msg = next(conn.lines())
            if msg.get("method") == "auth" and hmac.compare_digest(
                    str(msg.get("params", {}).get("token", "")), token):
                conn.send({"jsonrpc": "2.0", "id": msg.get("id"), "result": True})
                return conn
        except Exception:
            pass
        s.close()


def ensure_venv():
    """Create /workspace/.runwild/venv if missing, fail loudly if stale, re-exec from its python."""
    import subprocess
    import sysconfig
    base = os.environ.get("RUNWILD_HOME", "/workspace/.runwild")
    venv = os.path.join(base, "venv")
    py = os.path.join(venv, "bin", "python")
    if os.path.realpath(sys.prefix) == os.path.realpath(venv):
        return
    os.makedirs(base, exist_ok=True)
    with open(os.path.join(base, ".gitignore"), "w") as f:
        f.write("venv/\n")
    if not os.path.exists(py):
        try:
            subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", venv], check=True)
        except BaseException:
            import shutil
            shutil.rmtree(venv, ignore_errors=True)   # no half-made venv to be mistaken for a good one
            raise
        # our python is itself a venv (/opt/venv, holds ipython): make its packages visible too
        site = subprocess.check_output([py, "-c", "import sysconfig;print(sysconfig.get_paths()['purelib'])"], text=True).strip()
        with open(os.path.join(site, "runwild-image.pth"), "w") as f:
            f.write(sysconfig.get_paths()["purelib"] + "\n")
    want = "%d.%d.%d" % sys.version_info[:3]
    r = subprocess.run([py, "-c", "import sys;print('%d.%d.%d' % sys.version_info[:3])"], capture_output=True, text=True)
    if r.returncode or r.stdout.strip() != want:
        sys.exit("workspace venv %s is stale (its python: %s, image python: %s); delete it and retry"
                 % (venv, r.stdout.strip() or "does not run", want))
    os.execv(py, [py] + sys.argv)


def main():
    ensure_venv()
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)   # every process we or the cell spawn get EOF, not the container's stdin
    token = os.environ.pop("RUNWILD_TOKEN")
    port = int(os.environ.get("RUNWILD_PORT", "7777"))
    conn = serve_socket(port, token)
    capture = Capture(conn)
    shell = make_shell(conn, capture)
    import builtins
    builtins.input = NoStdin()._fail
    sys.stdin = NoStdin()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _rt.loop, _rt.send, _rt.sync_output, _rt.user_ns = loop, conn.send, capture.sync, shell.user_ns
    runwild._install_signals()
    runwild._patch_pdb()
    runwild._rt.soft_seconds = float(os.environ.get("RUNWILD_SOFTTIMEOUT", "120")) or None
    jobs = asyncio.Queue()

    def reader():
        try:
            for msg in conn.lines():
                m = msg.get("method")
                p = msg.get("params", {})
                if m == "execute":
                    loop.call_soon_threadsafe(jobs.put_nowait, (p["code"], bool(p.get("swallow_bdbquit"))))
                elif m == "interrupt" and p.get("kind") == "debug":
                    runwild._debug_now()
                elif m == "interrupt":
                    runwild._deliver_interrupt(p.get("message", ""))
                elif m == "debug_input":
                    runwild._debug_inputs.put(p["line"])
                elif m is None:
                    runwild._on_response(msg)
        finally:
            os._exit(0)
    threading.Thread(target=reader, daemon=True).start()

    async def main_loop():
        while True:
            code, swallow = await jobs.get()
            await run_cell(shell, conn, capture, code, swallow)
    loop.run_until_complete(main_loop())


if __name__ == "__main__":
    main()
