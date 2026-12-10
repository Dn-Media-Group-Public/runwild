"""The agent loop: LLM reply -> run as a Python cell -> output back to the LLM, autonomously.
Owns the transcript, compaction, interrupts, kernel restarts and LLM error handling."""
from __future__ import annotations

import asyncio
import re
import time

from .auth import LoginRequired
from .chat import DEFAULT_PYTHON_INTERRUPT, Chat
from .history import HistoryLog
from .llm import AuthError, ContextLengthError, RetryableError, UnknownLLMError
from .transcript import Transcript


class SessionEnded(Exception):
    pass


FENCE = re.compile(r"```(?:python|py)?[ \t]*\n(.*?)(?:\n?```|\Z)", re.S)


PROMPT = re.compile(r"In \[\d+\]: ?")
CONT = re.compile(r"[ \t]*\.\.\.: ?")


def strip_prompts(code: str) -> str:
    """Drop IPython ``In [n]: `` / ``   ...: `` prompts the model echoes. A further ``In [n]:`` starts
    a new input, so it gets a blank line before it (IPython needs one to end an indented block)."""
    out = []
    for i, line in enumerate(code.split("\n")):
        m = PROMPT.match(line)
        if m and i:
            out.append("")
        while m or (m := CONT.match(line)):
            line = line[m.end():]
            m = PROMPT.match(line)
        out.append(line)
    return "\n".join(out)


def strip_fence(reply: str) -> str:
    """Strip prompts (the model may put them before a fence), then, if the reply has fenced blocks,
    return only their contents joined by blank lines: prose around them is dropped, the last may be unclosed."""
    reply = strip_prompts(reply)
    blocks = [b.strip("\n") for b in FENCE.findall(reply)]
    return "\n\n".join(blocks) if blocks else reply


class Agent:
    def __init__(self, cfg, chat: Chat, llm, session, tokens=None, log: HistoryLog | None = None):
        self.cfg, self.chat, self.llm, self.session, self.tokens = cfg, chat, llm, session, tokens
        self.log = log or HistoryLog()
        chat.agent = self
        self.t = self._new_transcript()
        self.client = None
        self.epoch = 0
        self.n = 1                       # next execution count
        self.phase = "idle"              # "llm" | "runner" | "idle"
        self.in_pdb = False
        self.human_debug = False         # the human answers debug prompts of the running (model) cell
        self.pdb_pending = False         # a debug_prompt is waiting for a line
        self.cur = None                  # entry the running cell's output goes to
        self.deferred = None             # HumanInterrupt message to run as a cell before the next LLM call
        self.discard = False             # drop the reply of the LLM call in flight
        self.runner_interrupted = False
        self.last_llm = None
        self.parked = asyncio.Event()    # the loop is waiting at the gate (stop held)
        self.clear_flag = False
        self.new_flag = False
        self.turns = None                # the task running the turn loop
        self.resetting = False           # the human asked for a new session: turns was cancelled for it

    def _new_transcript(self):
        cc = self.cfg.compaction   # ceiling c: never below floor
        return Transcript(cc.head_fraction, max(cc.floor, int(cc.max_output_fraction * cc.low_tokens * cc.chars_per_token)))

    # ------------------------------------------------------------------ lifecycle
    async def run(self):
        await self.start_kernel(create=True, pinned=True)
        while True:
            self.turns = asyncio.ensure_future(self._turns())
            try:
                await self.turns
            except asyncio.CancelledError:
                if not self.resetting:
                    raise
            self.resetting = False
            await self.reset(release=True)       # the human's new session: the loop was cut off wherever it was

    async def _turns(self):
        while True:
            await self.turn()

    def request_reset(self):
        """Human: new session now. Cancelling the turn loop aborts a cell wait, an LLM call or the pause gate;
        run() then resets. Before the first kernel is up there is nothing to reset."""
        if self.turns is not None and not self.turns.done():
            self.resetting = True
            self.turns.cancel()

    async def reset(self, release=False):
        """new(): drop all session state, re-read config, wipe the human pane, restart the kernel (the container stays)."""
        self.log.write(type="new")
        self.t = self._new_transcript()
        self.clear_flag = self.new_flag = self.discard = False
        self.human_debug = self.in_pdb = self.pdb_pending = self.runner_interrupted = False
        self.deferred = self.cur = self.last_llm = None
        self.phase = "idle"
        try:
            self.cfg.reload()
            err = None
        except Exception as e:
            err = str(e)
        self.chat.reset()
        if err:
            self.chat.notice("Config not reloaded, keeping the old one: %s" % err)
        if release:
            self.chat.resume()
        self.chat.set_state("Python", "new session")
        await self.start_kernel(pinned=True)

    async def start_kernel(self, create=False, banner=None, pinned=False):
        self.client = await self.session.start() if create else await self.session.restart()
        self.client.on_ask = self.chat.ask_added
        self.client.on_cancel_ask = self.chat.ask_removed
        self.epoch += 1
        self.n = 1
        self.t.next_prompt = "In [1]: "
        if banner:
            e = self.t.new_entry(epoch=self.epoch, kind="banner", author="host", code=banner)
            self.log.entry(e)
            self.chat.notice(banner)
        self.chat.set_fact(epoch=self.epoch, n=1)
        for code in self.cfg.preamble:
            await self.run_cell(code, "host", pinned=pinned)

    async def restart_kernel(self):
        code = await self.session.wait_exit()
        why = "Kernel died (exit %s%s). Restarted; all variables are lost." % (
            code, ", likely out of memory" if code == 137 else "")
        self.chat.set_state("Python", "kernel restarting")
        await self.start_kernel(banner=why)

    # ------------------------------------------------------------------ one turn
    async def gate(self):
        if not self.chat.go.is_set():
            self.parked.set()
            try:
                await self.chat.go.wait()
            finally:
                self.parked.clear()

    async def turn(self):
        await self.gate()
        if self.deferred is not None:
            msg, self.deferred = self.deferred, None
            await self.run_cell("from runwild import HumanInterrupt; raise HumanInterrupt(%r)" % msg, "host")
            return
        reply = await self.llm_reply()
        if reply is not None:
            await self.run_cell(strip_fence(reply), "model")

    # ------------------------------------------------------------------ LLM
    async def llm_reply(self):
        """The model's next reply, or None if the human discarded it."""
        await self.gate()
        await self.maybe_compact()
        self.phase = "llm"
        self.chat.set_state("pdb" if self.in_pdb else "LLM")
        try:
            sys = [{"role": "system", "content": self.cfg.system_prompt}] if self.cfg.system_prompt else []
            text, usage = await self.call_llm(sys + self.t.render())
        finally:
            self.phase = "idle"
        self.last_llm = time.time()
        if self.chat.login_url:                      # a login that was needed has happened
            self.chat.login_url = None
        self.chat.add_usage(usage, int(self.t.rendered_chars() / self.cfg.compaction.chars_per_token))
        for _ in range(2):          # dropped before or while the human decides at the pause prompt
            if self.discard:
                self.discard = False
                return None
            await self.gate()
        return text

    async def call_llm(self, messages, forced_done=False):
        attempt, refreshed = 0, False
        while True:
            try:
                return await self.llm.complete(messages)
            except RetryableError as e:
                attempt += 1
                if attempt <= self.cfg.retry.max_attempts:
                    self.chat.set_state(self.chat.state, "retrying")
                    await asyncio.sleep(min(self.cfg.retry.base_delay * 2 ** (attempt - 1), self.cfg.retry.max_delay))
                    self.chat.set_state(self.chat.state)
                    continue
                err = "LLM unreachable or overloaded: %s" % e
            except AuthError as e:
                if self.tokens and not refreshed:
                    refreshed = True
                    try:
                        await self.tokens.refresh()
                        continue
                    except LoginRequired as le:
                        err = "Login required: %s" % le
                    except Exception as ex:
                        err = "Token refresh failed: %s" % ex
                else:
                    err = "Authentication failed: %s" % e
            except LoginRequired as e:
                err = "Login required: %s" % e
            except ContextLengthError as e:
                if forced_done or self.in_pdb:
                    err = "Context length exceeded: %s" % e
                else:
                    await self.forced_clear()
                    messages, forced_done = self.t.render(), True
                    continue
            except UnknownLLMError as e:
                err = "LLM error: %s" % e
            if await self.chat.decide(err) == "exit":
                self.chat.exit()
                raise SessionEnded(err)
            attempt, refreshed = 0, False

    # ------------------------------------------------------------------ compaction
    async def maybe_compact(self):
        cc, cpt = self.cfg.compaction, self.cfg.compaction.chars_per_token
        tokens = self.t.rendered_chars() / cpt
        idle = self.last_llm is not None and time.time() - self.last_llm > cc.idle_seconds
        if tokens > cc.high_tokens or (idle and tokens > cc.idle_high_tokens):
            self.chat.set_state(self.chat.state, "compacting")
            fits, changed = self.t.compact(cc.low_tokens * cpt, cc.h, cc.floor)
            if changed:
                self.chat.shade(changed, self.t)
                self.log.write(type="compaction", entries=[e.id for e in changed])
            if not fits:
                self.chat.notice("The transcript is mostly code and prompts; compaction cannot shrink it. "
                                 "Tell the model to use clear().")
            self.chat.set_state(self.chat.state)
            tokens = self.t.rendered_chars() / cpt
        if tokens > self.cfg.summarizer.hard_limit_tokens and not self.in_pdb:
            await self.forced_clear()

    async def forced_clear(self):
        """Summarize the history (chunked, oldest first) with a separate LLM call, then clear with two real cells."""
        s, cpt = self.cfg.summarizer, self.cfg.compaction.chars_per_token
        text = "".join(m["content"] + ("\n" if m["role"] == "assistant" else "") for m in self.t.render())
        step = int(s.chunk_tokens * cpt)
        chunks, cur = [], ""
        for line in text.splitlines(keepends=True):
            if len(cur) + len(line) > step and cur:
                chunks.append(cur); cur = ""
            cur += line
        chunks.append(cur)
        summary = ""
        for ch in chunks:
            prompt = s.prompt + ("\n\nSummary of the earlier part:\n" + summary if summary else "") + "\n\nTranscript:\n" + ch
            summary, _ = await self.call_llm([{"role": "user", "content": prompt}], forced_done=True)
        await self.run_cell("__msg__ = %r" % summary, "host")
        await self.run_cell("clear(); print(__msg__); human.tell(__msg__)", "host")

    # ------------------------------------------------------------------ cells
    async def run_cell(self, code, author, pinned=False, swallow_bdbquit=False):
        e = first = self._open(code, "python", author, self.t.next_prompt, self.n, pinned)
        self.phase, self.clear_flag, self.new_flag, self.runner_interrupted = "runner", False, False, False
        self.chat.set_state("Python")
        self.client.execute(code, swallow_bdbquit)
        kind = await self.pump(e, author)
        while kind == "pdb":
            self._close(e)
            self.in_pdb = True
            reply = await self.llm_reply()
            if reply is None:       # human interrupted while the debugger waited for the model
                e = self._open("", "pdb", "host", "ipdb> ", None)
                msg, self.deferred = self.deferred or DEFAULT_PYTHON_INTERRUPT, None   # delivered now, no later cell
                if not self.runner_interrupted:
                    self.client.interrupt("immediate", msg)
            else:
                e = self._open(strip_fence(reply), "pdb", "model", "ipdb> ", None)
                self.client.debug_input(strip_fence(reply).strip())
            self.phase = "runner"
            self.chat.set_state("pdb" if reply is not None else "Python")
            kind = await self.pump(e, "model")
        self.in_pdb = False
        self.end_debug()
        self._close(e)
        if kind == "died":
            await self.restart_kernel()
        elif self.new_flag and author != "host":     # (a preamble that called new() would loop forever)
            await self.reset()
        elif self.clear_flag:
            self.t.clear(first)
            self.chat.bar([x for x in self.t.entries if x.pinned], first)
        self.phase = "idle"
        self.chat.set_state("LLM")

    def _open(self, code, kind, author, prompt, n, pinned=False):
        e = self.t.new_entry(epoch=self.epoch, kind=kind, author=author, code=code, prompt=prompt, n=n, pinned=pinned)
        self.chat.cell_open(e)
        return e

    def _close(self, e):
        self.log.entry(e)
        self.chat.cell_close(e)

    async def pump(self, e, author):
        """Collect runner events into ``e`` until the cell is done, paused in pdb (for the model), or the kernel died.
        A debug prompt goes to the human for human cells (or after D on a model cell), to the model for
        model cells, and is answered ``c`` for host cells."""
        self.cur = e
        while True:
            m, p = await self.client.events.get()
            if m == "output":
                e.add(p["stream"], p["text"])
                self.chat.cell_output(e, p["stream"], p["text"])
            elif m == "tell":
                self.chat.tell(p["text"])
                self.log.write(type="tell", text=p["text"])
            elif m == "clear":
                self.clear_flag = True
            elif m == "new":
                self.new_flag = True
            elif m == "debug_prompt":
                if author == "human" or (author == "model" and self.human_debug):
                    text = p["text"] + p["prompt"]
                    e.add("stdout", text)
                    self.chat.cell_output(e, "stdout", text)
                    self.pdb_pending = True
                    self.chat.set_debug(True)
                    continue
                if author == "host":         # nobody to type pdb commands
                    self.client.debug_input("c")
                    continue
                e.add("stdout", p["text"])
                self.chat.cell_output(e, "stdout", p["text"])
                self.t.next_prompt = p["prompt"]
                return "pdb"
            elif m == "done":
                self.end_debug()
                self.n = p["n"] + 1
                self.t.next_prompt = "In [%d]: " % self.n
                self.chat.set_fact(n=self.n)
                return "done"
            elif m == "closed":
                self.end_debug()
                return "died"

    # ------------------------------------------------------------------ human-driven pdb
    def debug_input(self, line):
        """The human's line for a pending debug prompt (echoed into the cell like a terminal would)."""
        if not self.pdb_pending:
            return
        self.pdb_pending = False
        if self.cur is not None:
            self.cur.add("stdout", line + "\n")
            self.chat.cell_output(self.cur, "stdout", line + "\n")
        self.client.debug_input(line)
        words = line.split()
        if words and words[0] in ("c", "cont", "continue", "q", "quit", "exit"):
            self.end_debug()

    def end_debug(self, send_continue=False):
        """The human's pdb session is over (c / q / ESC / cell done)."""
        if send_continue and self.pdb_pending:
            self.debug_input("c")
        self.human_debug = self.pdb_pending = False
        self.chat.debug_ended()

    async def run_human_cell(self, code, swallow_bdbquit=False):
        """Python mode: the human's cell in the same kernel, shown to the model as an ordinary cell."""
        await self.run_cell(code, "human", swallow_bdbquit=swallow_bdbquit)
        self.chat.set_state("human")

    # ------------------------------------------------------------------ interrupts
    def on_interrupt(self, kind, message):
        """A HumanInterrupt from the pause prompt. During an LLM call both kinds mean 'at the start of
        the next cell' and the reply is discarded; a running cell gets it now ('immediate') or later."""
        if self.phase == "llm":
            self.discard = True
            self.deferred = message
            if self.in_pdb:
                self.client.interrupt("immediate", message)
                self.runner_interrupted = True
        elif self.phase == "runner" and kind == "immediate":
            self.client.interrupt("immediate", message)
        else:
            self.deferred = message

    def prepare_python(self, immediate):
        """Human wants to run Python: free the kernel; a held LLM reply is stale, so drop it."""
        if self.phase == "llm":
            self.discard = True
            if self.in_pdb:
                self.client.interrupt("immediate", DEFAULT_PYTHON_INTERRUPT)
                self.runner_interrupted = True
        elif self.phase == "runner" and (immediate or self.in_pdb or self.chat.asks):   # a cell parked in human.ask never ends by itself
            self.client.interrupt("immediate", DEFAULT_PYTHON_INTERRUPT)
