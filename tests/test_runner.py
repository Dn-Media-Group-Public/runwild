import asyncio, os, sys, time
sys.path.insert(0, os.path.dirname(__file__))
import pytest
from runner_fixture import RunnerProc


@pytest.fixture
def r():
    p = RunnerProc(softtimeout="1")
    yield p
    p.close()


def test_basic_streams_and_result(r):
    o = r.run("print('a'); import sys; print('e', file=sys.stderr); 40+2")
    assert o["stdout"] == "a\n" and o["stderr"] == "e\n" and o["result"] == "Out[1]: 42\n"
    assert o["end"]["params"] == {"n": 1, "ok": True}
    o = r.run("import os; os.system('echo child')")
    assert "child\n" in o["stdout"]


def test_traceback_is_plain_stderr(r):
    o = r.run("1/0")
    assert "ZeroDivisionError" in o["stderr"] and "\x1b[" not in o["stderr"]
    assert o["end"]["params"]["ok"] is False
    o = r.run("def f(:")
    assert "SyntaxError" in o["stderr"]


def test_input_not_supported(r):
    o = r.run("input('x')")
    assert "StdinNotImplementedError" in o["stderr"]


def test_ask_tell_clear(r):
    o = r.run("from runwild import human, clear, softtimeout\nhuman.tell('hi')\nawait human.ask('q?')", answers=["yes"])
    kinds = [m.get("method") for m in o["msgs"]]
    assert "tell" in kinds and "ask" in kinds and o["result"] == "Out[1]: 'yes'\n"
    o = r.run("clear()")
    assert any(m.get("method") == "clear" for m in o["msgs"])
    o = r.run("from runwild import new\nnew()")
    assert any(m.get("method") == "new" for m in o["msgs"])


def test_human_interrupt_sync(r):
    r.call("execute", code="import time\nwhile True: time.sleep(0.05)")
    time.sleep(0.5)
    r.call("interrupt", kind="immediate", message="stop it")
    o = r.collect()
    assert "HumanInterrupt: stop it" in o["stderr"] and "_on_usr1" not in o["stderr"]
    assert o["stderr"].count("Cell In[1], line 2") == 1       # the model's frame once, no handler frame


def test_human_interrupt_blocking_sleep(r):
    r.call("execute", code="import time; time.sleep(30)")
    time.sleep(0.5)
    r.call("interrupt", kind="immediate", message="now")
    o = r.collect(timeout=5)
    assert "HumanInterrupt: now" in o["stderr"]


def test_human_interrupt_in_ask(r):
    r.call("execute", code="from runwild import human\nawait human.ask('?')")
    assert r.next()["method"] == "ask"
    r.call("interrupt", kind="immediate", message="enough")
    o = r.collect()
    assert "HumanInterrupt: enough" in o["stderr"]
    assert any(m.get("method") == "cancel_ask" for m in o["msgs"])


def test_human_interrupt_async_sleep(r):
    r.call("execute", code="import asyncio\nawait asyncio.sleep(30)")
    time.sleep(0.5)
    r.call("interrupt", kind="immediate", message="hey")
    o = r.collect(timeout=5)
    assert "HumanInterrupt: hey" in o["stderr"]


def test_softtimeout_pdb_continue_and_quit(r):
    o = r.run("import time\nfor i in range(100):\n    time.sleep(0.1)\n    x = i\nprint('finished', x)")
    assert o["end"]["method"] == "debug_prompt", o
    assert o["end"]["params"]["prompt"] == "ipdb> "
    r.call("debug_input", line="p i >= 0")
    o = r.collect()
    assert o["end"]["method"] == "debug_prompt" and "True" in o["end"]["params"]["text"]
    r.call("debug_input", line="q")
    o = r.collect()
    assert "BdbQuit" in o["stderr"] and o["end"]["method"] == "done"
    # continue: timer rearms, cell finishes
    r.call("execute", code="from runwild import softtimeout\nsofttimeout(0.5)\nimport time\ntime.sleep(1.2)\nprint('end')")
    o = r.collect()
    assert o["end"]["method"] == "debug_prompt"
    r.call("debug_input", line="c")
    o = r.collect()
    assert o["end"]["method"] == "done" and "end" in o["stdout"]


def test_softtimeout_off_and_ask_pauses_timer(r):
    o = r.run("from runwild import softtimeout, human\nsofttimeout(None)\nimport time; time.sleep(1.5); 7")
    assert o["end"]["method"] == "done" and "7" in o["result"]
    r.run("softtimeout(1)", until=("done",))
    r.call("execute", code="await human.ask('slow')")
    m = r.next(); assert m["method"] == "ask"
    time.sleep(2)   # longer than the soft timeout; must not open pdb
    r.send({"jsonrpc": "2.0", "id": m["id"], "result": "ok"})
    o = r.collect()
    assert o["end"]["method"] == "done"


def test_async_soft_timeout_quit(r):
    r.call("execute", code="import asyncio\nawait asyncio.sleep(30)")
    o = r.collect()
    assert o["end"]["method"] == "debug_prompt"
    r.call("debug_input", line="q")
    o = r.collect(timeout=5)
    assert "CancelledError" in o["stderr"] and o["end"]["method"] == "done"


def test_breakpoint_and_set_trace_use_the_debug_channel(r):
    o = r.run("x = 5\nbreakpoint()\nprint('after', x)")
    assert o["end"]["method"] == "debug_prompt" and o["end"]["params"]["prompt"] == "ipdb> "
    r.call("debug_input", line="p x")
    o = r.collect()
    assert "5" in o["end"]["params"]["text"]
    r.call("debug_input", line="c")
    o = r.collect()
    assert "after 5" in o["stdout"] and o["end"]["method"] == "done"


def test_interrupt_debug_opens_pdb_and_swallow_bdbquit(r):
    r.run("from runwild import softtimeout; softtimeout(None)", until=("done",))
    r.call("execute", code="import time\nfor i in range(300): time.sleep(0.1)")
    time.sleep(0.5)
    r.call("interrupt", kind="debug", message="")
    o = r.collect()
    assert o["end"]["method"] == "debug_prompt"
    r.call("debug_input", line="c")
    r.call("interrupt", kind="immediate", message="enough")
    assert "HumanInterrupt" in r.collect()["stderr"]
    r.call("execute", code="import pdb; pdb.set_trace()", swallow_bdbquit=True)
    assert r.collect()["end"]["method"] == "debug_prompt"
    r.call("debug_input", line="q")
    o = r.collect()
    assert "BdbQuit" not in o["stderr"] and o["end"]["params"]["ok"] is True


def test_file_tools_read_edit(r, tmp_path):
    f = tmp_path / "t.txt"
    f.write_text("hello\n")
    o = r.run(f"from runwild import Read, Edit; Read({str(f)!r}); Edit({str(f)!r}, 'hello', 'bye')")
    assert "     1\thello" in o["stdout"] and "has been updated" in o["stdout"]
    assert f.read_text() == "bye\n"


def test_tier_selection():
    from host.launch import pick_tier, parse_uid_map, sandbox_ids
    ident, shifted = parse_uid_map("0 0 4294967295\n"), parse_uid_map("0 100000 65536\n")
    assert pick_tier(True, "", [], 1000) == 1
    assert pick_tier(False, "[name=rootless]", shifted, 1000) == 2
    assert pick_tier(False, "[name=userns]", parse_uid_map("0 100000 65536\n1000 1000 1\n"), 1000) == 3
    assert pick_tier(False, "[name=userns]", shifted, 1000) == 4
    assert pick_tier(False, "[name=seccomp]", ident, 1000) == 4
    class D: sandbox_uid = sandbox_gid = 10001
    assert sandbox_ids(10001, 5, D) == (10002, 10001)
