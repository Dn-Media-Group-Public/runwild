"""Terminal UI (prompt_toolkit): sidebar left, history pane right, prompt at the bottom.

Modes of the bottom prompt: ask (``MESSAGE> ``), pause (I/E/P), pause message, python-when,
Python mode (IPython prompts, multi-line like IPython), decision (retry/switch/exit),
exit confirmation, settings (F12, schema-driven form)."""
from __future__ import annotations

import asyncio
import json
import time

from prompt_toolkit.application import Application
from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, is_searching
from prompt_toolkit.history import History, InMemoryHistory
from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.search import stop_search
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.layout import ConditionalContainer, Dimension, FormattedTextControl, HSplit, Layout, VSplit, Window
from prompt_toolkit.widgets import SearchToolbar, TextArea
from pydantic import ValidationError

from . import settings_form as sf
from .config import Config
from .prompt_history import PromptHistory
from .render import render_items

SIDEBAR_W = 34
# Shift+Enter as sent by kitty / xterm (CSI-u, modifyOtherKeys) behaves like Ctrl-J: a newline in the free-text boxes.
# prompt_toolkit has no "s-enter" key; plain terminals can't tell Shift+Enter from Enter, Ctrl-J always works.
ANSI_SEQUENCES["\x1b[13;2u"] = ANSI_SEQUENCES["\x1b[27;2;13~"] = Keys.ControlJ
HISTORY_KIND = {"idle": "ask", "pause_msg": "ask", "python": "python"}      # modes with recall; others (edit, debug, ...) have none


class _PTHistory(History):
    """prompt_toolkit view of a shared PromptHistory (which stays the source of truth)."""
    def __init__(self, ph):
        super().__init__()
        self.ph = ph

    def load_history_strings(self):
        return reversed(self.ph.list())

    def store_string(self, string):
        self.ph.append(string)


class TerminalUI:
    def __init__(self, chat, input=None, output=None):
        self.chat = chat
        self._mode, self._hkind = "idle", "-"
        self.mode = "idle"            # idle | pause | pause_msg | python_when | python | python_busy | debug | decision | exit | settings | edit
        self.pending_kind = None      # 'immediate' | 'deferred' while asking for the interrupt message
        self.stash = ""
        self.scroll = None            # None = follow the tail; else first visible line
        self.sel = 0                  # settings row
        self.edit_row = None
        self.models = []
        self.prev_mode = "idle"       # mode to return to when Settings closes
        self.settings_stash = ""
        self.msg = ""                 # one-line message above the prompt
        self._tm = None

        self.search = SearchToolbar()         # Ctrl-R incremental search; invisible unless searching
        self.input = TextArea(search_field=self.search, height=Dimension(min=1, max=8), prompt=self._prompt, multiline=True,
                              get_line_prefix=lambda n, w: "   ...: " if n > 0 and self.mode in ("python", "edit") else "",
                              read_only=Condition(lambda: self.mode in ("pause", "python_when", "decision", "exit", "python_busy", "settings")
                                                  or (self.mode == "idle" and not self.chat.asks)),
                              wrap_lines=True)
        # exactly as tall as its content (capped by the screen), so the prompt sits right under the last line
        self.history = Window(FormattedTextControl(self._history_text, get_cursor_position=self._cursor), wrap_lines=True, always_hide_cursor=True,
                              height=lambda: Dimension(min=1, preferred=self._rows_used(), max=self._rows_used()),
                              get_vertical_scroll=lambda w: self.scroll or 0)      # following the tail: restart from 0, the cursor scrolls minimally
        self.sidebar = Window(FormattedTextControl(self._sidebar_text), width=SIDEBAR_W, style="bg:#202020 fg:#d0d0d0")
        self.message = Window(FormattedTextControl(lambda: [("fg:ansiyellow", self.msg)]), height=lambda: 1 if self.msg else 0)
        layout = Layout(VSplit([self.sidebar, Window(width=1, char="│"), HSplit([self.history, self.message, self.search, self.input])]), focused_element=self.input)
        self.app = Application(layout=layout, key_bindings=self._bindings(), full_screen=True, input=input, output=output, mouse_support=False)
        self.app.ttimeoutlen = 0.15       # short escape timeout: ESC vs Alt-key
        self.mode = self._mode            # attach the history now that the input exists

    @property
    def mode(self):
        return self._mode

    @mode.setter
    def mode(self, m):
        self._mode = m
        kind = HISTORY_KIND.get(m)
        inp = getattr(self, "input", None)
        if inp is not None and kind != self._hkind:      # switch which history the up/down/Ctrl-R recall draws on
            self._hkind = kind
            b = inp.buffer
            b.history = _PTHistory(PromptHistory.get(kind)) if kind else InMemoryHistory()
            b.reset(Document(b.text, len(b.text)))

    def _remember(self, text):
        b = self.input.buffer
        b.history.append_string(text)
        b.reset(Document(b.text, len(b.text)))      # working lines must include the new entry

    # ------------------------------------------------------------------ rendering
    def _lines(self):
        if self.mode in ("settings", "edit"):
            return self._settings_lines()
        out = render_items(self.chat.items)
        st, text = self._live()
        head = text.rpartition("\n")[0]
        if head:        # the unfinished line may span several lines: all but the last belong to the history, the input continues the last
            out = out + ([("", "\n")] if out else []) + [(st, head)]
        elif self.mode == "python" and out:
            out = out + [("", "\n")]        # IPython's blank line before In [n]:
        return out

    def _history_text(self):
        return self._lines()

    def _rows_used(self):
        """Screen rows the history needs at the current width (wrapped)."""
        w = max(1, self.app.output.get_size().columns - SIDEBAR_W - 1)
        lines = "".join(t for _, t in self._lines()).split("\n")
        return sum(max(1, -(-sum(get_cwidth(c) for c in l) // w)) for l in lines)

    def _cursor(self):
        lines = "".join(t for _, t in self._lines()).split("\n")
        if self.scroll is not None:
            return Point(0, min(self.scroll, len(lines) - 1))
        return Point(len(lines[-1]), len(lines) - 1)      # end of the last line: the whole wrapped tail stays visible

    def _sidebar_text(self):
        s = self.chat.status()
        u, last, tot = s["usage"], s["usage"]["last"], s["usage"]["total"]
        ctx = u["context_tokens"]
        fill = min(20, int(20 * ctx / max(s["H"], 1)))
        f = s["facts"]
        elapsed = int(time.time() - s["since"])
        lines = [("bold", " state: %s%s\n" % (s["state"], " (%s)" % s["label"] if s["label"] else "")),
                 ("", " %02d:%02d\n\n" % (elapsed // 60, elapsed % 60)),
                 ("bold", " usage (tokens)\n"),
                 ("", " model %s\n last in %d / cached %d\n last out %d\n total in %d / out %d\n" % (
                     s["model"][:20], last["input"], last["cached"], last["output"], tot["input"], tot["output"])),
                 ("", " context %dk / H %dk\n [%s%s]\n compactions: %d\n\n" % (ctx // 1000, s["H"] // 1000, "#" * fill, "-" * (20 - fill), u["compactions"])),
                 ("bold", " session\n"),
                 ("", " In [%d]  epoch %d\n softtimeout %s\n network %s\n" % (f["n"], f["epoch"], f["softtimeout"], f["network"]))]
        if len(s["asks"]) > 1:
            lines.append(("fg:ansiyellow", "\n %d asks queued\n" % (len(s["asks"]) - 1)))
        lines.append(("fg:#808080", "\n Ctrl-C pause\n F12 settings\n PgUp/PgDn scroll\n"))
        return lines

    def _live(self):
        """(style, text) of the unfinished line at the end of the history; the input widget continues its last line."""
        m, s = self.mode, self.chat.status()
        if m == "idle" and s["asks"]:
            return "fg:ansiyellow", s["asks"][0]["prompt"] + "> "
        return "", {"debug": "ipdb> ",
                    "idle": "(waiting on %s; Ctrl-C to interrupt) " % self.chat.state,
                    "pause": "Interrupt immediately (I) / at end of turn (E) / run Python (P) / Debug (D)> ",
                    "pause_msg": "Message to the model (Shift+Enter/Ctrl-J for newline)> ",
                    "python_when": "Start Python immediately (I) / at end of turn (E)? ",
                    "python": "In [%d]: " % s["facts"]["n"], "python_busy": "",
                    "decision": "Retry (R) / Switch model (S) / Exit (X)> ",
                    "exit": "Exit (E) the entire program or new session (N)> ", "settings": "settings: Enter edit, ESC close> ",
                    "edit": "edit (Enter save, ESC cancel)> "}[m]

    def _prompt(self):
        st, text = self._live()
        return [(st, text.rpartition("\n")[2])]

    def _multiline(self):
        return self.mode == "python" or (self.mode == "edit" and self.edit_row is not None and sf.is_multiline(self.edit_row))

    # ------------------------------------------------------------------ settings view
    def _rows(self):
        return sf.rows(Config.schema(), self.chat.cfg.public_json())

    def _settings_lines(self):
        out = [("bold", "Settings (applied immediately; Enter edit, a add, d delete, ESC close)\n\n")]
        for i, r in enumerate(self._rows()):
            sel = i == self.sel
            line = "  " * r["depth"] + ("%s: %s" % (r["name"], sf.display(r)) if r["kind"] in ("leaf", "item") else r["name"])
            out.append(("reverse" if sel else ("bold" if r["kind"] in ("object", "list") else ""), line + "\n"))
            if sel and r["schema"].get("description"):
                out.append(("fg:#808080", "  " * r["depth"] + "  " + r["schema"]["description"] + "\n"))
        return out

    # ------------------------------------------------------------------ keys
    def _bindings(self):
        kb = KeyBindings()
        m = lambda *modes: Condition(lambda: self.mode in modes) & ~is_searching      # Enter etc. belong to a running Ctrl-R search

        @kb.add("c-c")
        def _(e):
            if self.mode in ("idle", "python", "python_busy", "decision"):
                if self.mode == "python_busy":      # a human cell is running: interrupt it
                    self.chat.agent.on_interrupt("immediate", "Interrupted by the human")
                elif self.mode != "decision":
                    self._enter("pause")
            elif self.mode in ("pause", "pause_msg", "python_when"):
                self._enter("exit")
            elif self.mode == "exit":
                self.chat.exit()

        @kb.add("escape", eager=True)
        def _(e):
            if self.app.layout.is_searching:
                stop_search()
            elif self.mode in ("pause", "pause_msg", "python_when"):
                self._leave_pause(resume=True)
            elif self.mode == "exit":
                self._enter("pause")
            elif self.mode == "debug":
                self.input.text = ""
                self.chat.end_debug()
                self._sync()
            elif self.mode == "python":
                self.input.text = ""
                self.mode = "idle"
                self.chat.end_python()
            elif self.mode == "edit":
                self.input.text = ""
                self.mode = "settings"
            elif self.mode == "settings":
                self._close_settings()

        @kb.add("f12")
        def _(e):
            if self.mode == "settings":
                self._close_settings()
            elif self.mode not in ("edit", "exit"):
                self._open_settings()

        @kb.add("pageup")
        def _(e):
            top = self.history.vertical_scroll if self.scroll is None else self.scroll
            self.scroll = max(0, top - 15)

        @kb.add("pagedown")
        def _(e):
            if self.scroll is not None:
                self.scroll += 15
                if self.scroll + (self.history.render_info.window_height if self.history.render_info else 0) >= self._cursor_tail():
                    self.scroll = None

        for key in "iepdIEPD":
            @kb.add(key, filter=m("pause", "python_when"))
            def _(e, k=key):
                self._pause_key(k.lower())
        for key in "rsxRSX":
            @kb.add(key, filter=m("decision"))
            def _(e, k=key):
                k = k.lower()
                if k == "s":
                    self._open_settings()
                else:
                    self.chat.choose("retry" if k == "r" else "exit")
        for key in "eEnN":
            @kb.add(key, filter=m("exit"))
            def _(e, k=key):
                if k.lower() == "e":
                    self.chat.exit()
                else:
                    self.mode, self.scroll, self.stash = "idle", None, ""
                    self.input.text = ""
                    self.chat.new_session()

        # "(waiting...)" is a status line, not a prompt: no history recall there
        for key in ("up", "down", "c-r"):
            @kb.add(key, filter=Condition(lambda: self.mode == "idle" and not self.chat.asks))
            def _(e):
                pass

        @kb.add("up", filter=m("settings"))
        def _(e):
            self.sel = max(0, self.sel - 1)

        @kb.add("down", filter=m("settings"))
        def _(e):
            self.sel = min(len(self._rows()) - 1, self.sel + 1)

        @kb.add("a", filter=m("settings"))
        def _(e):
            r = self._rows()[self.sel]
            if r["kind"] in ("list", "add", "item"):
                self._list_edit(r, "add")

        @kb.add("d", filter=m("settings"))
        def _(e):
            r = self._rows()[self.sel]
            if r["kind"] == "item":
                self._list_edit(r, "del")

        @kb.add("enter", filter=m("settings"))
        def _(e):
            r = self._rows()[self.sel]
            if r["kind"] in ("leaf", "item"):
                self._start_edit(r)
            elif r["kind"] == "add":
                self._list_edit(r, "add")

        @kb.add("c-s", filter=m("edit"))
        def _(e):
            self._commit_edit()

        @kb.add("c-j", filter=m("idle", "pause_msg"))
        def _(e):
            e.current_buffer.insert_text("\n")

        @kb.add("enter", filter=m("idle", "pause_msg", "python", "edit", "debug"))
        def _(e):
            text = self.input.text
            if self.mode == "idle":
                s = self.chat.status()
                if s["asks"]:
                    self._remember(text)
                    self.input.text = ""
                    self.chat.answer(s["asks"][0]["id"], text)
            elif self.mode == "pause_msg":
                self._remember(text)
                self.input.text = ""
                kind = self.pending_kind
                self.mode = "idle"
                self.chat.interrupt(kind, text)
                self.input.text = self._ask_stash()
            elif self.mode == "debug":
                self.input.text = ""
                self.chat.debug_input(text)
            elif self.mode == "python":
                self._python_enter(text)
            elif self.mode == "edit":
                if self._multiline():
                    e.current_buffer.insert_text("\n")
                else:
                    self._commit_edit()
        return kb

    def _cursor_tail(self):
        return "".join(t for _, t in self._lines()).count("\n")

    def _ask_stash(self):
        s, self.stash = self.stash, ""
        return s

    def _open_settings(self):
        self.prev_mode, self.settings_stash = self.mode, self.input.text
        self.input.text = ""
        self.mode = "settings"
        asyncio.ensure_future(self._load_models())

    def _close_settings(self):
        """Back to where we were (a decision prompt or pause prompt must not be lost)."""
        self.mode = self.prev_mode
        self.input.text = self.settings_stash
        self.settings_stash = ""
        self._sync()

    # ------------------------------------------------------------------ pause flow
    def _enter(self, mode):
        if mode == "pause" and self.mode not in ("pause", "pause_msg", "python_when", "exit"):
            self.stash = self.input.text
            self.input.text = ""
            self.chat.pause()
        self.mode = mode

    def _leave_pause(self, resume):
        self.mode = "python" if self.chat.python_mode else "idle"
        self.input.text = self._ask_stash()
        if resume:
            self.chat.resume()

    def _pause_key(self, k):
        if self.mode == "pause":
            if k in "ie":
                self.pending_kind = "immediate" if k == "i" else "deferred"
                self.mode = "pause_msg"
            elif k == "p":
                a = self.chat.agent
                if a.phase == "runner" and not a.in_pdb:     # a cell is running: ask when
                    self.mode = "python_when"
                else:
                    asyncio.ensure_future(self._begin_python(True))
            elif k == "d":
                self.mode = "debug"
                self.input.text = ""
                self.chat.debug()
        elif self.mode == "python_when":
            asyncio.ensure_future(self._begin_python(k == "i"))

    async def _begin_python(self, immediate):
        self.mode = "python_busy"
        self.msg = "waiting for the kernel to be free ..."
        await self.chat.begin_python(immediate)
        self.msg = ""
        self.chat.notice("Python mode: ESC leaves it and hands control back to the model")
        self.mode = "python"
        self.input.text = ""

    def _python_enter(self, text):
        from IPython.core.inputtransformer2 import TransformerManager
        status, indent = TransformerManager().check_complete(text)
        if status == "incomplete":
            self.input.buffer.insert_text("\n" + " " * (indent or 0))
            return
        if not text.strip():
            return
        self._remember(text)
        self.input.text = ""
        self.mode = "python_busy"

        async def go():
            try:
                await self.chat.run_python(text)
            finally:
                after = "python" if self.chat.python_mode else "idle"
                if self.mode == "python_busy":
                    self.mode = after
                elif self.prev_mode == "python_busy":
                    self.prev_mode = after
        asyncio.ensure_future(go())

    # ------------------------------------------------------------------ settings editing
    async def _load_models(self):
        self.models = await self.chat.models()

    def _start_edit(self, r):
        self.edit_row = r
        self.mode = "edit"
        self.input.completer = WordCompleter(self.models) if r["path"] == ("llm", "model") else None
        self.input.text = "" if sf.is_secret(r["schema"]) else str(r["value"])

    def _commit_edit(self):
        r, text = self.edit_row, self.input.text
        try:
            if r["kind"] == "item":
                lst = list(self._value_at(r["path"][:-1]))
                lst[r["path"][-1]] = text
                upd = sf.update_for(r["path"][:-1], lst)
            else:
                if sf.is_secret(r["schema"]) and text == "":
                    self.mode, self.edit_row = "settings", None
                    return
                upd = sf.update_for(r["path"], sf.coerce(r["schema"], text))
            self.chat.update_settings(upd)
            self.msg = ""
        except (ValidationError, ValueError) as e:
            self.msg = "invalid: " + str(e).splitlines()[0][:100]
            return
        self.input.text = ""
        self.mode, self.edit_row = "settings", None

    def _value_at(self, path):
        v = self.chat.cfg.public_json()
        for k in path:
            v = v[k]
        return v

    def _list_edit(self, r, op):
        path = r["path"] if r["kind"] != "item" else r["path"][:-1]
        lst = list(self._value_at(path))
        if op == "add":
            lst.append("")
        else:
            del lst[r["path"][-1]]
        try:
            self.chat.update_settings(sf.update_for(path, lst))
            self.msg = ""
        except ValidationError as e:
            self.msg = "invalid: " + str(e).splitlines()[0][:100]

    def _sync(self):
        """Modes that follow chat state: the decision prompt appears and disappears by itself."""
        if self.chat.debug_mode and self.mode in ("python_busy", "idle", "python"):
            self.input.text, self.mode = "", "debug"
        elif not self.chat.debug_mode and self.mode == "debug":
            self.mode = "python" if self.chat.python_mode else "idle"
            self.input.text = self._ask_stash()
        d = self.chat.decision
        if d and self.mode in ("idle", "python"):
            self.stash, self.input.text, self.mode = self.input.text, "", "decision"
        elif not d and self.mode == "decision":
            self.mode, self.msg = "idle", ""
            self.input.text = self._ask_stash()
        elif not d and self.prev_mode == "decision":
            self.prev_mode = "idle"
        if d and self.mode == "decision":
            self.msg = d["error"].splitlines()[0][:200]      # the one-line prompt shows the error

    # ------------------------------------------------------------------ run
    async def run(self):
        async def ticker():          # redraw on events and every second (elapsed timer)
            async for _ in self.chat.events():
                self._sync()
                self.app.invalidate()
        async def clock():
            while True:
                await asyncio.sleep(1)
                self._sync()
                self.app.invalidate()
        tasks = [asyncio.ensure_future(ticker()), asyncio.ensure_future(clock())]
        if not self.chat.cfg.llm.model:      # unconfigured: straight to Settings
            self._open_settings()
        try:
            await self.app.run_async()
        finally:
            for t in tasks:
                t.cancel()


async def run_terminal(chat, input=None, output=None):
    ui = TerminalUI(chat, input, output)
    await ui.run()
    chat.exit()
