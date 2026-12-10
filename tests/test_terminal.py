import asyncio, tempfile
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from host.chat import Chat
from host.config import Config
from host.history import HistoryLog
from host.loop import Agent
from host.ui_terminal import TerminalUI
from session_local import LocalSession
from test_agent import FakeLLM, PRE


async def wait_for(cond, t=20):
    for _ in range(int(t / 0.05)):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timeout")


def test_keys_drive_ask_pause_interrupt_and_python_mode():
    async def go():
        cfg = Config.model_validate({"llm": {"model": "m"}, "preamble": PRE})
        chat = Chat(cfg)
        async def slow(messages):
            await asyncio.sleep(1.5)       # an LLM call that is in flight when the human presses Ctrl-C
            return "print('stale reply, must be dropped')"
        llm = FakeLLM(["print('one')", "import time\ntime.sleep(60)", slow])
        agent = Agent(cfg, chat, llm, LocalSession(), log=HistoryLog(tempfile.mkdtemp()))
        with create_pipe_input() as inp:
            ui = TerminalUI(chat, input=inp, output=DummyOutput())
            uitask = asyncio.ensure_future(ui.run())
            atask = asyncio.ensure_future(agent.run())
            await wait_for(lambda: chat.asks)
            assert ui._prompt().endswith("> ")
            inp.send_text("do it\r")
            await wait_for(lambda: agent.phase == "runner" and agent.n >= 3)
            inp.send_text("\x03")                                   # Ctrl-C -> pause prompt, loop held
            await wait_for(lambda: ui.mode == "pause" and not chat.go.is_set())
            inp.send_text("i")
            await wait_for(lambda: ui.mode == "pause_msg")
            inp.send_text("stop that\r")
            await wait_for(lambda: len(llm.seen) == 3)                # back at the LLM after the interrupt traceback
            assert chat.go.is_set() and ui.mode == "idle"
            assert "HumanInterrupt: stop that" in "".join(m["content"] for m in agent.t.render())
            inp.send_text("\x03"); await wait_for(lambda: ui.mode == "pause")
            inp.send_text("p")                                      # LLM in flight: no 'when' question
            await wait_for(lambda: ui.mode == "python")
            inp.send_text("x = 20\r")
            await wait_for(lambda: agent.n >= 5)
            inp.send_text("def f():\rreturn x + 22\r\r")           # multi-line like IPython: auto-indent
            await wait_for(lambda: agent.n >= 6)
            inp.send_text("f()\r")
            await wait_for(lambda: agent.n >= 7)
            assert "stale reply" not in "".join(m["content"] for m in agent.t.render())
            inp.send_text("\x1b")                                   # ESC leaves Python mode
            await wait_for(lambda: ui.mode == "idle" and chat.go.is_set())
            text = "".join(m["content"] for m in agent.t.render())
            assert "Out[6]: 42" in text and "def f():\n   ...:     return x + 22" in text
            # F12 settings: edit the soft timeout through the schema form
            inp.send_text("\x1b[24~")
            await wait_for(lambda: ui.mode == "settings")
            rows = ui._rows()
            ui.sel = [r["name"] for r in rows].index("softtimeout")
            inp.send_text("\r"); await wait_for(lambda: ui.mode == "edit")
            ui.input.text = "77"; inp.send_text("\r")
            await wait_for(lambda: cfg.softtimeout == 77)
            inp.send_text("\x1b"); await wait_for(lambda: ui.mode == "idle")
            for t in (uitask, atask): t.cancel()
            await agent.session.stop()
    asyncio.run(go())


def test_decision_prompt_shows_error_and_survives_settings():
    from host.llm import UnknownLLMError
    async def go():
        cfg = Config.model_validate({"llm": {"model": "m"}, "preamble": PRE})
        chat = Chat(cfg)
        llm = FakeLLM([UnknownLLMError("boom: model not found"), "print('recovered')"])
        agent = Agent(cfg, chat, llm, LocalSession(), log=HistoryLog(tempfile.mkdtemp()))
        with create_pipe_input() as inp:
            ui = TerminalUI(chat, input=inp, output=DummyOutput())
            uitask = asyncio.ensure_future(ui.run()); atask = asyncio.ensure_future(agent.run())
            await wait_for(lambda: chat.asks); inp.send_text("go\r")
            await wait_for(lambda: ui.mode == "decision")
            assert "boom: model not found" in ui.msg                       # the one-line prompt shows the error
            assert ui._prompt() == "Retry (R) / Switch model (S) / Exit (X)> "
            inp.send_text("s"); await wait_for(lambda: ui.mode == "settings")
            ui.sel = [r["name"] for r in ui._rows()].index("model")
            inp.send_text("\r"); await wait_for(lambda: ui.mode == "edit")
            ui.input.text = "better-model"; inp.send_text("\r")
            await wait_for(lambda: cfg.llm.model == "better-model" and ui.mode == "settings")
            inp.send_text("\x1b")                                           # ESC: the decision prompt must come back
            await wait_for(lambda: ui.mode == "decision" and chat.decision)
            inp.send_text("r")
            await wait_for(lambda: llm.exhausted)
            assert "recovered" in "".join(m["content"] for m in agent.t.render()) and ui.mode == "idle"
            for t in (uitask, atask): t.cancel()
            await agent.session.stop()
    asyncio.run(go())


def test_display_clean_strips_ansi_resolves_cr_expands_tabs():
    from host.render import clean
    assert clean("\x1b[31mred\x1b[0m\n10%\r50%\r100%\r\na\tb\r\n") == "red\n100%\na       b\n"


def test_debug_key_drives_a_running_cells_pdb():
    async def go():
        cfg = Config.model_validate({"llm": {"model": "m"}, "preamble": PRE})
        chat = Chat(cfg)
        llm = FakeLLM(["import time\nfor i in range(200): time.sleep(0.1)\nprint('fin')"])
        agent = Agent(cfg, chat, llm, LocalSession("0"), log=HistoryLog(tempfile.mkdtemp()))
        with create_pipe_input() as inp:
            ui = TerminalUI(chat, input=inp, output=DummyOutput())
            uitask = asyncio.ensure_future(ui.run())
            atask = asyncio.ensure_future(agent.run())
            await wait_for(lambda: chat.asks)
            inp.send_text("go\r")
            await wait_for(lambda: agent.phase == "runner" and agent.n >= 2)
            inp.send_text("\x03"); await wait_for(lambda: ui.mode == "pause")
            assert "Debug (D)" in ui._prompt()
            inp.send_text("d")
            await wait_for(lambda: ui.mode == "debug" and agent.pdb_pending)
            assert ui._prompt() == "ipdb> " and not chat.go.is_set()
            inp.send_text("p i >= 0\r")
            await wait_for(lambda: "True" in "".join(c[1] for it in chat.items if it.get("n") == 2 for c in it["chunks"]))
            inp.send_text("\x1b")                                   # ESC = c
            await wait_for(lambda: ui.mode == "idle" and chat.go.is_set() and agent.n >= 3)
            assert "ipdb> p i >= 0" in "".join(m["content"] for m in agent.t.render())
            atask.cancel(); uitask.cancel(); await agent.session.stop()
    asyncio.run(go())


def test_history_recall_ctrl_r_and_newline(tmp_path):
    from host.prompt_history import PromptHistory
    PromptHistory._instances = {k: PromptHistory(k, tmp_path) for k in ("ask", "python")}
    PromptHistory.get("ask").append("older one")
    async def go():
        chat = Chat(Config.model_validate({"llm": {"model": "m"}, "preamble": PRE}))
        got = []
        chat.answer = lambda id, text: got.append(text)
        chat.ask_added(1, "q?")
        with create_pipe_input() as inp:
            ui = TerminalUI(chat, input=inp, output=DummyOutput())
            t = asyncio.ensure_future(ui.run())
            await asyncio.sleep(0.2)
            inp.send_text("first\r"); await wait_for(lambda: got == ["first"])
            chat.ask_added(2, "q2?")
            inp.send_text("\x12older\r"); await wait_for(lambda: ui.input.text == "older one")   # Ctrl-R finds the persisted entry
            assert not ui.app.layout.is_searching and len(got) == 1                           # Enter accepted the search, didn't submit
            ui.input.buffer.reset(); ui.app.invalidate(); await asyncio.sleep(0.3)      # a render reloads the history
            inp.send_text("\x1b[A"); await wait_for(lambda: ui.input.text == "first")
            ui.input.text = ""
            inp.send_text("a\x1b[13;2ub\x0ac")                                                # Shift+Enter, Ctrl-J: newlines, no submit
            await wait_for(lambda: ui.input.text == "a\nb\nc")
            assert len(got) == 1 and PromptHistory.get("ask").list() == ["older one", "first"]
            ui.mode = "python"                                                                # separate kind
            assert ui.input.buffer.history.ph is PromptHistory.get("python")
            t.cancel()
    asyncio.run(go())
