"""What the model can use from its Python prompt.

    from runwild import human, softtimeout, clear

* ``human``        - talk to the human: ``await human.ask(...)``, ``human.tell(...)``
* ``clear()``      - start the visible transcript afresh (kernel state is kept)
* ``softtimeout``  - set how long a cell may run before a debugger opens
* ``HumanInterrupt`` - raised in your cell when the human interrupts it

Everything starting with an underscore is plumbing used by kernelrunner.py.
"""
import asyncio
import itertools
import queue
import signal
import sys
import threading

__all__ = ["human", "clear", "softtimeout", "HumanInterrupt"]


class HumanInterrupt(Exception):
    """The human interrupted your cell. ``str(exc)`` is their message to you."""


# ---------------------------------------------------------------------------
# plumbing (set up by kernelrunner)
# ---------------------------------------------------------------------------
class _Runtime:
    send = None            # send(dict): thread-safe write of a JSON-RPC message
    loop = None            # the event loop in the main thread
    cell_running = False
    cell_task = None       # asyncio.Task of the running cell
    soft_seconds = 120.0   # None = off
    paused_left = None     # itimer remainder while in ask()
    pending_msg = None     # message for the SIGUSR1 handler
    pdb_reading = False
    in_pdb = False


_rt = _Runtime()
_ids = itertools.count(1)
_asks = {}                          # id -> Future
_debug_inputs = queue.Queue()       # lines from the host, or _Interrupt
_CELL_PREFIX = "<ipython-input-"


class _Interrupt:
    def __init__(self, msg):
        self.msg = msg


class _Done:
    """An already-finished awaitable, so ``human.tell(x)`` works with or without await."""
    def __await__(self):
        return iter(())


def _on_response(msg):
    """Reader thread: a response to one of our requests (an ask)."""
    fut = _asks.get(msg.get("id"))
    if fut is None:
        return
    def resolve():
        if fut.done():
            return
        if "error" in msg:
            fut.set_exception(RuntimeError(msg["error"].get("message", "error")))
        else:
            fut.set_result(msg.get("result"))
    _rt.loop.call_soon_threadsafe(resolve)


class Chat:
    """The human you are working for.

    ``await human.ask(prompt)`` shows ``prompt`` to the human, waits for their answer and
    returns it as a str. Time spent waiting does not count towards the soft timeout.
    ``human.tell(text)`` shows ``text`` to the human without waiting (awaiting it is optional).
    The human only sees what you pass to these; they do not see your cells' output.
    """

    async def ask(self, prompt: str) -> str:
        """Ask the human a question; returns their answer as a str."""
        rid = next(_ids)
        fut = _rt.loop.create_future()
        _asks[rid] = fut
        _pause_timer()
        try:
            _rt.send({"jsonrpc": "2.0", "id": rid, "method": "ask", "params": {"prompt": str(prompt)}})
            return await fut
        except BaseException:
            _rt.send({"jsonrpc": "2.0", "method": "cancel_ask", "params": {"id": rid}})
            raise
        finally:
            _asks.pop(rid, None)
            _resume_timer()

    def tell(self, text: str):
        """Tell the human something. Returns immediately; awaiting the result is optional."""
        _rt.send({"jsonrpc": "2.0", "method": "tell", "params": {"text": str(text)}})
        return _Done()


human = Chat()


def clear():
    """Clear the transcript you see (variables and imports stay). Takes effect when the cell ends."""
    _rt.send({"jsonrpc": "2.0", "method": "clear", "params": {}})


def softtimeout(seconds):
    """Set how many seconds a cell may run before it is paused in a debugger (ipdb)
    so you can inspect it: ``c`` continues, ``q`` aborts the cell.
    ``softtimeout(None)`` turns this off. Stays in effect until you call it again."""
    _rt.soft_seconds = float(seconds) if seconds else None
    if _rt.cell_running and not _rt.in_pdb:
        _arm()


# ---------------------------------------------------------------------------
# soft timeout
# ---------------------------------------------------------------------------
def _arm(seconds=None):
    s = _rt.soft_seconds if seconds is None else seconds
    signal.setitimer(signal.ITIMER_REAL, s or 0)


def _disarm():
    signal.setitimer(signal.ITIMER_REAL, 0)


def _pause_timer():
    left = signal.getitimer(signal.ITIMER_REAL)[0]
    _rt.paused_left = left or None
    _disarm()


def _resume_timer():
    left, _rt.paused_left = _rt.paused_left, None
    if left and _rt.cell_running and not _rt.in_pdb:
        _arm(left)


def _cell_frame_in_stack(frame):
    while frame is not None:
        if frame.f_code.co_filename.startswith(_CELL_PREFIX):
            return True
        frame = frame.f_back
    return False


class _PdbIO:
    """stdin and stdout of the debugger: output is held until pdb asks for input,
    then sent to the host as one ``debug_prompt``."""

    def __init__(self):
        self.buf = []
        self.pdb = None

    def write(self, s):
        self.buf.append(s)
        return len(s)

    def flush(self):
        pass

    def readline(self):
        text, self.buf = "".join(self.buf), []
        prompt = self.pdb.prompt
        if text.endswith(prompt):
            text = text[: -len(prompt)]
        _rt.sync_output()
        _rt.send({"jsonrpc": "2.0", "method": "debug_prompt", "params": {"text": text, "prompt": prompt}})
        _rt.pdb_reading = True
        try:
            line = _debug_inputs.get()
        finally:
            _rt.pdb_reading = False
        if isinstance(line, _Interrupt):
            raise HumanInterrupt(line.msg)
        return line + "\n"


def _make_pdb():
    from IPython.core.debugger import Pdb

    class RunwildPdb(Pdb):
        quit_requested = False

        def do_continue(self, arg):
            _rt.in_pdb = False
            _arm()
            return super().do_continue(arg)
        do_c = do_cont = do_continue

        def do_quit(self, arg):
            self.quit_requested = True
            return super().do_quit(arg)
        do_q = do_exit = do_quit

    io = _PdbIO()
    p = RunwildPdb(stdin=io, stdout=io)
    io.pdb = p
    return p


def _set_trace(frame=None):
    """pdb.set_trace / breakpoint(): the debugger is driven over the debug_prompt channel."""
    _rt.in_pdb = True
    _disarm()
    _make_pdb().set_trace(frame or sys._getframe(1))


def _post_mortem(t=None):
    t = t or sys.exc_info()[2]
    if t is None:
        raise ValueError("A valid traceback must be passed if no exception is being handled")
    _rt.in_pdb = True
    _disarm()
    p = _make_pdb()
    p.reset()
    p.interaction(None, t)


def _pm():
    _post_mortem(getattr(sys, "last_traceback", None))


def _patch_pdb():
    """Stock pdb would read the (unconnected) stdin: route it over the debug channel instead."""
    import pdb
    pdb.set_trace, pdb.post_mortem, pdb.pm = _set_trace, _post_mortem, _pm
    sys.breakpointhook = lambda *a, **k: _set_trace(sys._getframe(1))


def _debug_now():
    """Reader thread, interrupt{kind: debug}: open pdb at once, as the soft timeout would."""
    if _rt.cell_running and not _rt.in_pdb:
        signal.pthread_kill(threading.main_thread().ident, signal.SIGALRM)


def _on_alarm(signum, frame):
    __tracebackhide__ = True
    if not _rt.cell_running or _rt.in_pdb:
        return
    _rt.in_pdb = True
    p = _make_pdb()
    if _cell_frame_in_stack(frame):
        # pdb stops at the next line event of the interrupted code
        p.set_trace(frame)
        return
    # async cell waiting in the event loop: inspect only; q cancels the cell
    user_frame = eval(compile("__import__('sys')._getframe()", "<runwild>", "eval"), _rt.user_ns)
    p.reset()
    p.interaction(user_frame, None)
    if p.quit_requested:
        _rt.in_pdb = False
        if _rt.cell_task:
            _rt.loop.call_soon_threadsafe(_rt.cell_task.cancel, "quit from the debugger (pdb q)")
    else:
        _rt.in_pdb = False
        _arm()


# ---------------------------------------------------------------------------
# human interrupt
# ---------------------------------------------------------------------------
def _deliver_interrupt(message):
    """Reader thread: raise HumanInterrupt in whatever the cell is doing now."""
    if not _rt.cell_running:
        return
    if _asks:
        def fail():
            for fut in list(_asks.values()):
                if not fut.done():
                    fut.set_exception(HumanInterrupt(message))
        _rt.loop.call_soon_threadsafe(fail)
    elif _rt.pdb_reading:
        _debug_inputs.put(_Interrupt(message))
    else:
        _rt.pending_msg = message
        signal.pthread_kill(threading.main_thread().ident, signal.SIGUSR1)


def _on_usr1(signum, frame):
    __tracebackhide__ = True
    msg = _rt.pending_msg
    if not _rt.cell_running:
        return
    if _cell_frame_in_stack(frame):
        raise HumanInterrupt(msg)
    # async cell parked in the event loop: cancel it (CancelledError carries the message)
    if _rt.cell_task:
        _rt.loop.call_soon_threadsafe(_rt.cell_task.cancel, "HumanInterrupt: %s" % msg)   # also wakes the loop


def _install_signals():
    signal.signal(signal.SIGALRM, _on_alarm)
    signal.signal(signal.SIGUSR1, _on_usr1)


def _trim_handler_frames(tb):
    """Cut the signal handlers off the end of a traceback so the model sees its own frames last."""
    prev, t = None, tb
    while t is not None:
        if t.tb_frame.f_code.co_filename == __file__ and t.tb_frame.f_code.co_name in ("_on_usr1", "_on_alarm"):
            if prev is not None:
                prev.tb_next = None
            break
        prev, t = t, t.tb_next
    return tb
