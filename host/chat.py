"""``Chat``: the one object both UIs drive (plain async calls, no UI protocol).

out: ``events()`` (single subscriber), ``snapshot()``
in:  ``answer``, ``pause``, ``resume``, ``interrupt``, ``begin_python`` / ``run_python`` /
     ``end_python``, ``debug`` / ``debug_input`` / ``end_debug``, ``choose``, ``update_settings``, ``new_session``, ``exit``

``items`` is the raw, full, append-only history pane: cells (kernel output), tell, ask/answer, bars.
With no UI attached everything still accumulates in ``items``; a UI rebuilds from ``snapshot()``.
"""
from __future__ import annotations

import asyncio
import copy
import itertools
import time

DEFAULT_PYTHON_INTERRUPT = "Interrupted by the human to run Python"


class Chat:
    def __init__(self, cfg, network="restricted"):
        self.cfg = cfg
        self.items: list[dict] = []
        self._listeners: list = []          # sync callbacks fed in emit() order (UIs)
        self._ids = itertools.count(1)
        self.go = asyncio.Event()           # cleared = the human holds the stop
        self.go.set()
        self.agent = None
        self.state, self.label, self.since = "LLM", "", time.time()
        self.asks: dict = {}                # ask id -> item (pending, in order)
        self.pause_open = False
        self.python_mode = False
        self.debug_mode = False             # the human types pdb commands (D, or a human cell hit pdb)
        self.debug_holds = False            # D keeps the pause gate held until the session ends
        self.debug_started = False          # ... and the session itself has begun (earlier cells ending do not count)
        self.decision = None                # {"error": str, "future": Future}
        self.login_url = None
        self.shell_busy = False
        self.usage = self._new_usage()
        self.facts = {"n": 1, "epoch": 0, "softtimeout": cfg.softtimeout, "network": network}
        self.exit_requested = asyncio.Event()

    def _new_usage(self):
        return {"model": self.cfg.llm.model, "last": {"input": 0, "cached": 0, "output": 0},
                "total": {"input": 0, "cached": 0, "output": 0}, "context_tokens": 0, "compactions": 0}

    # ------------------------------------------------------------------ out
    async def events(self):
        """Async iterator of UI events from now on (what happened before is in snapshot())."""
        q: asyncio.Queue = asyncio.Queue()
        unlisten = self.listen(q.put_nowait)
        try:
            while True:
                yield await q.get()
        finally:
            unlisten()

    def listen(self, fn):
        """Call ``fn(event)`` synchronously for every event; returns an unsubscribe function.
        Taking snapshot() and listen() in the same synchronous step cannot miss or repeat an event."""
        self._listeners.append(fn)
        return lambda: self._listeners.remove(fn)

    def emit(self, ev: dict):
        if "item" in ev:                    # items are mutated later; listeners get the state at this moment
            ev = {**ev, "item": copy.deepcopy(ev["item"])}
        for fn in list(self._listeners):
            fn(ev)

    def status(self) -> dict:
        waiting = self.pause_open or self.decision or (self.python_mode and not self.shell_busy) or self.asks
        return {"ev": "status", "state": "human" if waiting else self.state, "label": self.label, "since": self.since,
                "usage": self.usage, "facts": self.facts, "model": self.cfg.llm.model,
                "asks": [{"id": i["ask_id"], "prompt": i["prompt"]} for i in self.asks.values()],
                "running": bool(self.agent and self.agent.phase == "runner" and not self.agent.in_pdb),
                "pause_open": self.pause_open, "python_mode": self.python_mode, "debug_mode": self.debug_mode, "login_url": self.login_url,
                "decision": {"error": self.decision["error"]} if self.decision else None,
                "H": self.cfg.compaction.high_tokens, "L": self.cfg.compaction.low_tokens}

    def snapshot(self) -> dict:
        return {"items": self.items, "status": self.status()}

    def _status(self):
        self.emit(self.status())

    def _item(self, **kw) -> dict:
        it = {"id": next(self._ids), **kw}
        self.items.append(it)
        self.emit({"ev": "item", "item": it})
        return it

    # ------------------------------------------------------------------ called by the agent
    def set_state(self, state, label=""):
        if (state, label) != (self.state, self.label):
            self.state, self.label, self.since = state, label, time.time()
        self._status()

    def set_fact(self, **kw):
        self.facts.update(kw)
        self._status()

    def cell_open(self, e):
        e_item = self._item(type="cell", entry=e.id, kind=e.kind, author=e.author, prompt=e.prompt, code=e.code, n=e.n,
                            chunks=[], lines=None)
        e.item = e_item
        self.shell_busy = True
        self._status()

    def cell_output(self, e, stream, text):
        # hard cap: stream the head live, buffer the rest; cell_close prints marker + tail
        if e.cap is not None and not e.pinned:
            seen = e.item["seen"] = e.item.get("seen", 0) + len(text)
            if seen > e.cap * self.agent.t.head_frac:
                return
        ch = e.item["chunks"]
        if ch and ch[-1][0] == stream:
            ch[-1][1] += text
        else:
            ch.append([stream, text])
        self.emit({"ev": "append", "id": e.item["id"], "stream": stream, "text": text})

    def cell_close(self, e):
        if e.cap is not None and not e.pinned and e.raw_len() > e.cap:
            ch = []
            for s, l in self.agent.t.display_lines(e):
                if ch and ch[-1][0] == s:
                    ch[-1][1] += l
                else:
                    ch.append([s, l])
            e.item["chunks"] = ch
            self.emit({"ev": "item", "item": e.item})
        self.shell_busy = False
        self._status()

    def tell(self, text):
        self._item(type="tell", text=text)

    def notice(self, text):
        self._item(type="notice", text=text)

    def ask_added(self, ask_id, prompt):
        it = self._item(type="ask", ask_id=ask_id, prompt=prompt, answer=None)
        self.asks[ask_id] = it
        self._status()

    def ask_removed(self, ask_id):
        it = self.asks.pop(ask_id, None)
        if it:
            it["cancelled"] = True
            self.emit({"ev": "item", "item": it})
        self._status()

    def shade(self, entries, transcript):
        """After a compaction event: tell the UIs which output lines the model no longer sees."""
        from .transcript import truncate
        for e in entries:
            shown = transcript.display_lines(e)
            flags, _ = truncate(shown, e.cap, transcript.head_frac)
            it = e.item
            it["lines"] = [{"stream": s, "text": l, "kept": k} for (s, l), k in zip(shown, flags)]
            self.emit({"ev": "item", "item": it})
        self.usage["compactions"] = transcript.compactions
        self._status()

    def bar(self, preamble_entries, clear_entry):
        """clear(): the human history stays; a bar, a copy of the preamble as the model sees it, then a
        copy of the clear-calling cell (the original above the bar is grey: the model no longer sees it)."""
        self._item(type="bar", preamble=[{"prompt": e.prompt, "code": e.code, "chunks": [list(c) for c in e.chunks]}
                                         for e in preamble_entries])
        old = clear_entry.item
        clear_entry.item = self._item(type="cell", entry=clear_entry.id, kind=old["kind"], author=old["author"], prompt=old["prompt"],
                                      code=old["code"], n=old["n"], chunks=copy.deepcopy(old["chunks"]), lines=old.get("lines"))

    def reset(self):
        """new(): the human pane is wiped, pending asks (the old kernel's) are dropped, usage starts over."""
        self.items.clear()
        self.asks.clear()
        self.usage = self._new_usage()
        self.shell_busy = self.python_mode = self.debug_mode = self.debug_holds = self.debug_started = False
        self.emit({"ev": "reset"})
        self._status()

    def add_usage(self, usage, context_tokens):
        self.usage["last"] = usage
        for k in ("input", "cached", "output"):
            self.usage["total"][k] += usage.get(k, 0)
        self.usage["context_tokens"] = context_tokens
        self._status()

    async def decide(self, error: str) -> str:
        """Decision prompt (retries exhausted, unknown error, login required): 'retry' or 'exit'."""
        fut = asyncio.get_running_loop().create_future()
        self.notice(error)
        self.decision = {"error": error, "future": fut}
        self._status()
        try:
            return await fut
        finally:
            self.decision = None
            self._status()

    # ------------------------------------------------------------------ called by the UIs
    def answer(self, ask_id, text):
        it = self.asks.pop(ask_id, None)
        if it is None:
            return
        it["answer"] = text
        self.emit({"ev": "item", "item": it})
        self.agent.client.respond(ask_id, text)
        self._status()

    def pause(self):
        """Ctrl-C / Cancel: open the pause prompt and hold the loop."""
        self.pause_open = True
        self.go.clear()
        self._status()

    def resume(self):
        """ESC at the pause prompt."""
        self.pause_open = False
        self.go.set()
        self._status()

    def interrupt(self, kind: str, message: str):
        """kind: 'immediate' | 'deferred'. Releases the stop."""
        self.agent.on_interrupt(kind, message)
        self.resume()

    async def begin_python(self, immediate: bool):
        """Pause prompt, P: wait until the kernel is free (interrupting the running cell first if
        ``immediate``), then human Python cells may run. The stop stays held."""
        self.pause_open = False
        self.agent.prepare_python(immediate)
        await self.agent.parked.wait()
        self.python_mode = True
        self._status()

    async def run_python(self, code: str):
        await self.agent.run_human_cell(code)

    def end_python(self):
        self.python_mode = False
        self.go.set()
        self._status()

    def debug(self):
        """Pause prompt, D: open pdb at once for the human. A running cell is interrupted into pdb (as the soft
        timeout does); otherwise the human runs ``pdb.set_trace()`` as a Python-mode cell (a task is returned).
        The stop stays held until the session ends (``debug_ended``)."""
        a = self.agent
        self.pause_open, self.debug_mode, self.debug_holds = False, True, True
        self._status()
        if a.phase == "runner" and not a.in_pdb:
            a.human_debug = self.debug_started = True
            a.client.interrupt("debug", "")
            return None
        a.prepare_python(True)
        return asyncio.ensure_future(self._debug_cell())

    async def _debug_cell(self):
        a = self.agent
        await a.parked.wait()
        self.debug_started = True
        try:
            await a.run_human_cell("import pdb; pdb.set_trace()", swallow_bdbquit=True)
        finally:
            a.end_debug()

    def debug_input(self, line: str):
        self.agent.debug_input(line)

    def end_debug(self):
        """ESC in debug mode: continue the cell (or end the D cell) and hand control back."""
        self.agent.end_debug(send_continue=True)

    def set_debug(self, on: bool):
        if self.debug_mode != on:
            self.debug_mode = on
            self._status()

    def debug_ended(self):
        if self.debug_holds and not self.debug_started:
            return
        self.debug_mode = False
        if self.debug_holds:
            self.debug_holds = self.debug_started = False
            if not self.python_mode:
                self.go.set()
        self._status()

    def choose(self, choice: str):
        if self.decision and not self.decision["future"].done():
            self.decision["future"].set_result(choice)

    def update_settings(self, new: dict):
        self.cfg.update(new)
        self.usage["model"] = self.cfg.llm.model
        self._status()

    def set_login(self, url):
        """OAuth login needed: UIs show a link ("Log in" card / printed URL)."""
        self.login_url = url
        self.notice("Log in: " + url)
        self._status()

    async def models(self):
        return await self.llm.list_models() if getattr(self, "llm", None) else []

    def new_session(self):
        """Human: start the session over now (cancels whatever the agent is doing and releases the pause gate)."""
        self.pause_open = False
        self.agent.request_reset()

    def exit(self):
        self.exit_requested.set()
