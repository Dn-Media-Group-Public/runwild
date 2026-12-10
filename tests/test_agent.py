import asyncio, os, tempfile, pytest
from host.chat import Chat
from host.config import Config
from host.history import HistoryLog
from host.loop import Agent, strip_fence
from session_local import LocalSession

PRE = ['from runwild import human, softtimeout, clear; await human.ask("What would you like help with?")']


class FakeLLM:
    """Scripted: each reply may be a str or fn(messages)->str. Records the messages it saw."""
    def __init__(self, replies):
        self.replies, self.seen, self.exhausted = list(replies), [], False

    async def complete(self, messages):
        self.seen.append(messages)
        if not self.replies:
            self.exhausted = True
            await asyncio.Event().wait()      # script exhausted: the loop parks here
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        if callable(r):
            r = await r(messages) if asyncio.iscoroutinefunction(r) else r(messages)
        return r, {"input": 1, "cached": 0, "output": 1}


def make(replies, softtimeout="120", **cfgextra):
    cfg = Config.build({"llm": {"model": "m"}, "preamble": PRE, **cfgextra})
    chat = Chat(cfg)
    session = LocalSession(softtimeout)
    llm = FakeLLM(replies)
    agent = Agent(cfg, chat, llm, session, log=HistoryLog(tempfile.mkdtemp()))
    return cfg, chat, agent, llm, session


async def human_answers(chat, answers):
    """Answers asks as they appear."""
    async for ev in chat.events():
        if ev["ev"] == "status" and ev["asks"] and answers:
            chat.answer(ev["asks"][0]["id"], answers.pop(0))


async def run_until(agent, cond, timeout=30):
    task = asyncio.ensure_future(agent.run())
    try:
        async def wait():
            while not cond():
                if task.done():
                    task.result()
                await asyncio.sleep(0.05)
        await asyncio.wait_for(wait(), timeout)
    finally:
        task.cancel()
        await agent.session.stop()


def test_strip_fence():
    assert strip_fence("```python\nx = 1\n```") == "x = 1"
    assert strip_fence("```\nx\n```\n") == "x"
    assert strip_fence("x = 1") == "x = 1"
    assert strip_fence("print('```')") == "print('```')"


def test_vertical_slice_transcript():
    async def go():
        cfg, chat, agent, llm, _ = make(["print('hi')", "```python\n1 + 1\n```", "undefined_name", "x = 3\ny = 4"])
        h = asyncio.ensure_future(human_answers(chat, ["build a thing"]))
        await run_until(agent, lambda: llm.exhausted)
        h.cancel()
        msgs = agent.t.render()
        # first user message = preamble cell with the human's answer echoed as Out[1]
        assert msgs[0]["content"] == ("In [1]: from runwild import human, softtimeout, clear; "
                                      "await human.ask(\"What would you like help with?\")\nOut[1]: 'build a thing'\n\nIn [2]: ")
        assert msgs[1] == {"role": "assistant", "content": "print('hi')"}
        assert msgs[2]["content"] == "\nhi\n\nIn [3]: "
        assert msgs[3]["content"] == "1 + 1"           # fence stripped
        assert msgs[4]["content"] == "\nOut[3]: 2\n\nIn [4]: "
        assert "NameError" in msgs[6]["content"] and "\x1b" not in msgs[6]["content"]
        assert msgs[-2]["content"] == "x = 3\n   ...: y = 4"    # continuation prompts in replay
        assert msgs[-1]["content"] == "\n\nIn [6]: "
    asyncio.run(go())


def test_human_interrupt_deferred_and_discard():
    async def go():
        interrupted = []
        def slow(messages):          # a reply that is "in flight" while the human interrupts
            chat.pause()
            chat.interrupt("deferred", "wrong direction")
            interrupted.append(1)
            return "print('should be discarded')"
        cfg, chat, agent, llm, _ = make([slow, "print('after')"])
        h = asyncio.ensure_future(human_answers(chat, ["go"]))
        await run_until(agent, lambda: llm.exhausted)
        h.cancel()
        text = "".join(m["content"] for m in agent.t.render())
        assert "should be discarded" not in text
        assert "HumanInterrupt: wrong direction" in text and "after" in text
        # the synthetic cell is a real cell and the model sees it before its next reply
        assert "raise HumanInterrupt('wrong direction')" in llm.seen[1][0]["content"] or any("wrong direction" in m["content"] for m in llm.seen[1])
    asyncio.run(go())


def test_clear_and_pinned_preamble():
    async def go():
        cfg, chat, agent, llm, _ = make(["x = 41", "clear()", "x + 1"])
        h = asyncio.ensure_future(human_answers(chat, ["hello"]))
        await run_until(agent, lambda: llm.exhausted)
        h.cancel()
        last = llm.seen[-1]
        assert last[0] == {"role": "system", "content": cfg.system_prompt}
        last = last[1:]
        assert last[0]["content"].startswith("In [1]: from runwild import")
        assert "x = 41" not in "".join(m["content"] for m in last)      # cleared from the transcript
        assert last[1]["content"] == "clear()"
        assert "Out[4]: 42" in agent.t.render()[-1]["content"]          # but kernel state survived, counter not reset
        types = [i["type"] for i in chat.items]
        bar = types.index("bar")                                        # human pane: bar, preamble copy, then the clear cell
        clears = [k for k, i in enumerate(chat.items) if i["type"] == "cell" and i["code"] == "clear()"]
        assert len(clears) == 2 and clears[0] < bar < clears[1]         # the original is above (grey), the copy below
        from host.render import GREY, render_items
        frags = render_items(chat.items)
        grey = "".join(t for st, t in frags if st == GREY)
        assert "x = 41" in grey and "In [3]: clear()" in grey            # above the bar: no longer seen
        assert "In [3]: clear()" in "".join(t for st, t in frags[-8:] if st != GREY) # the copy the model still sees is not grey
        assert agent.t.entries[2].item is chat.items[clears[1]]         # later shading targets the visible copy
    asyncio.run(go())


def test_new_session():
    async def go():
        cfg, chat, agent, llm, _ = make(["x = 41", "from runwild import new; clear(); new()", "print(globals().get('x'))"])
        h = asyncio.ensure_future(human_answers(chat, ["one", "two"]))
        await run_until(agent, lambda: llm.exhausted)
        h.cancel()
        text = "".join(m["content"] for m in llm.seen[-1][1:])
        assert "x = 41" not in text and "new()" not in text.split('In [1]')[0] and text.startswith("In [1]: from runwild") and "In [2]: print(globals" in text
        assert agent.epoch == 2 and [i["type"] for i in chat.items][0] == "cell" and "x = 41" not in str(chat.items)
        assert chat.usage["total"]["input"] == 1               # reset after the 2nd call, one call since
        assert any('"type": "new"' in l for l in open(agent.log.path))
    asyncio.run(go())


def test_new_session_requested_by_human():
    async def go():
        cfg, chat, agent, llm, _ = make(["x = 41", "await asyncio.sleep(60)", "print(globals().get('x'))"])
        h = asyncio.ensure_future(human_answers(chat, ["one", "two"]))
        task = asyncio.ensure_future(agent.run())
        while not any(i["type"] == "cell" and "sleep" in i["code"] for i in chat.items):
            await asyncio.sleep(0.05)
        chat.pause()
        chat.new_session()
        while not llm.exhausted:
            await asyncio.sleep(0.05)
        h.cancel(); task.cancel(); await agent.session.stop()
        assert chat.go.is_set() and not chat.pause_open and agent.epoch == 2
        assert "x = 41" not in str(llm.seen[-1])
    asyncio.run(go())


def test_kernel_crash_restart_reruns_preamble():
    async def go():
        cfg, chat, agent, llm, _ = make(["import os; os._exit(137)", "print('alive')"])
        h = asyncio.ensure_future(human_answers(chat, ["first", "second"]))
        await run_until(agent, lambda: llm.exhausted and "alive" in "".join(m["content"] for m in agent.t.render()), 40)
        h.cancel()
        text = "".join(m["content"] for m in agent.t.render())
        assert "Kernel died (exit 137, likely out of memory). Restarted; all variables are lost." in text
        assert "Out[1]: 'second'" in text and agent.epoch == 2
    asyncio.run(go())


def test_soft_timeout_pdb_exchange():
    async def go():
        cfg, chat, agent, llm, _ = make(["import time\nfor i in range(100): time.sleep(0.1)", "q", "print('done')"], softtimeout="1")
        h = asyncio.ensure_future(human_answers(chat, ["go"]))
        await run_until(agent, lambda: llm.exhausted, 40)
        h.cancel()
        msgs = agent.t.render()
        assert any(m["content"].endswith("ipdb> ") for m in msgs if m["role"] == "user")
        assert any(m["role"] == "assistant" and m["content"] == "q" for m in msgs)
        assert any("BdbQuit" in m["content"] for m in msgs)
    asyncio.run(go())


def test_compaction_event_changes_only_old_outputs():
    async def go():
        replies = ["print('y' * 3000)"] * 12 + ["pass"]
        cfg, chat, agent, llm, _ = make(replies, compaction={"high_tokens": 2000, "low_tokens": 1200, "floor": 100})
        h = asyncio.ensure_future(human_answers(chat, ["go"]))
        await run_until(agent, lambda: llm.exhausted, 60)
        h.cancel()
        assert agent.t.compactions >= 1
        shaded = [i for i in chat.items if i["type"] == "cell" and i["lines"]]
        assert shaded
        assert any(not l["kept"] for i in shaded for l in i["lines"])
        # between events the prefix is stable: consecutive LLM calls only append
        for a, b in zip(llm.seen, llm.seen[1:]):
            if agent.t.compactions == 0:
                assert b[:len(a) - 1] == a[:-1]
    asyncio.run(go())


def test_llm_errors_retry_decide_and_forced_clear():
    from host.llm import ContextLengthError, RetryableError
    async def go():
        cfg, chat, agent, llm, _ = make(
            [RetryableError("429"), "x = 1",                                               # one backoff, then success
             RetryableError("down"), RetryableError("down"), "x += 1",                   # retries exhausted -> decision -> retry
             ContextLengthError("too long"), "THE SUMMARY", "print(x)"],                  # forced clear with a summary call
            retry={"max_attempts": 1, "base_delay": 0.01})
        h = asyncio.ensure_future(human_answers(chat, ["go"]))

        async def decider():
            async for ev in chat.events():
                if ev["ev"] == "status" and ev["decision"]:
                    assert "down" in ev["decision"]["error"]
                    chat.choose("retry")
        d = asyncio.ensure_future(decider())
        await run_until(agent, lambda: llm.exhausted, 40)
        h.cancel(); d.cancel()
        # the summarizer is a separate call: its prompt holds the transcript and the summarizing instruction
        summary_call = [m for m in llm.seen if len(m) == 1 and "Transcript:" in m[0]["content"]]
        assert len(summary_call) == 1 and "x = 1" in summary_call[0][0]["content"]
        text = "".join(m["content"] for m in agent.t.render())
        # two real cells; only the second survives, so the summary appears once, as its output
        assert "clear(); print(__msg__); human.tell(__msg__)\nTHE SUMMARY" in text and text.count("THE SUMMARY") == 1
        assert "__msg__ = " not in text and "x += 1" not in text
        assert any(i["type"] == "tell" and i["text"] == "THE SUMMARY" for i in chat.items)   # the human sees it too
    asyncio.run(go())


def test_human_debug_idle_cell_and_running_cell():
    async def slow(messages):
        await asyncio.sleep(1)
        return "print('stale')"

    async def go():
        cfg, chat, agent, llm, _ = make(["import time\nfor i in range(100): time.sleep(0.1)\nprint('fin')", slow], softtimeout="0")
        h = asyncio.ensure_future(human_answers(chat, ["go"]))
        task = asyncio.ensure_future(agent.run())
        async def until(c):
            for _ in range(400):
                if c(): return
                await asyncio.sleep(0.05)
            raise AssertionError("timeout")
        try:
            # running cell: D hands its pdb to the human, the gate stays held, c continues
            await until(lambda: agent.phase == "runner" and agent.n >= 2)
            chat.pause()
            chat.debug()
            await until(lambda: agent.pdb_pending)
            assert agent.human_debug and not chat.go.is_set() and chat.debug_mode
            chat.debug_input("p i >= 0")
            await until(lambda: agent.pdb_pending)
            chat.end_debug()
            await until(lambda: chat.go.is_set() and agent.phase != "runner" and agent.n >= 3)
            assert not chat.debug_mode and not agent.human_debug
            text = "".join(m["content"] for m in agent.t.render())
            assert "ipdb> p i >= 0\nTrue" in text and "fin" in text
            # idle: a human cell `pdb.set_trace()`; q is not a spurious error for the model
            await until(lambda: len(llm.seen) == 2 and agent.phase == "llm")
            chat.pause()
            chat.debug()
            await until(lambda: agent.pdb_pending)
            chat.debug_input("q")
            await until(lambda: chat.go.is_set() and llm.exhausted and not chat.debug_mode)
            text = "".join(m["content"] for m in agent.t.render())
            assert "stale" not in text and "import pdb; pdb.set_trace()" in text and "BdbQuit" not in text
        finally:
            h.cancel(); task.cancel(); await agent.session.stop()
    asyncio.run(go())
