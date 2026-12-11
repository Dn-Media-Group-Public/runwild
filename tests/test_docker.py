"""Real containers (needs docker, builds images, uses the network). Opt in: RUNWILD_DOCKER_TESTS=1."""
import asyncio, os, subprocess, tempfile
import pytest
from host.chat import Chat
from host.config import Config, Defaults
from host.history import HistoryLog
from host.launch import Sandbox
from host.loop import Agent
from test_agent import FakeLLM, PRE, human_answers

pytestmark = pytest.mark.skipif(not os.environ.get("RUNWILD_DOCKER_TESTS"), reason="set RUNWILD_DOCKER_TESTS=1")


@pytest.mark.parametrize("network", ["restricted", "none"])
def test_session_in_container(network):
    ws = tempfile.mkdtemp()
    subprocess.run("git init -q . && echo hi > a.txt && git add . && git -c user.email=a@b -c user.name=x commit -qm i", shell=True, cwd=ws, check=True)
    probe = "import subprocess; print(subprocess.run('curl -sS -m 10 -o /dev/null -w %{http_code} https://example.com; curl -sS -m 4 http://10.0.0.1/', shell=True, capture_output=True, text=True))"
    async def go():
        cfg = Config.build({"llm": {"model": "m"}, "preamble": PRE})
        chat = Chat(cfg, network=network)
        sb = Sandbox(ws, Defaults(), network=network, nfs="off")
        llm = FakeLLM(["import os\nprint(os.getuid(), os.getcwd())", "open('.git/x', 'w')", "open('new.txt', 'w').write('ok')",
                       probe, "import os; os._exit(137)", "print('after restart')",
                       "import sys, shutil, IPython; print('VENV', sys.prefix, shutil.which('pip'))"])
        agent = Agent(cfg, chat, llm, sb, log=HistoryLog(tempfile.mkdtemp()))
        h = asyncio.ensure_future(human_answers(chat, ["go", "again"]))
        task = asyncio.ensure_future(agent.run())
        try:
            for _ in range(1200):
                if llm.exhausted:
                    break
                if task.done():
                    task.result()
                await asyncio.sleep(0.1)
            text = "".join(m["content"] for m in agent.t.render())
        finally:
            h.cancel(); task.cancel(); await sb.stop()
        assert str(os.getuid()) in text and "/workspace" in text
        assert "Read-only file system" in text                              # .git is read-only
        assert open(os.path.join(ws, "new.txt")).read() == "ok"             # workspace is writable
        assert "timed out" in text or "Failed to connect to 10.0.0.1" in text   # 10.0.0.1 is blocked in both modes
        assert ("stdout='200'" if network == "restricted" else "stdout='000'") in text   # example.com via the proxy / not at all
        assert "Kernel died (exit 137, likely out of memory)" in text and "after restart" in text
        assert "VENV /workspace/.runwild/venv /workspace/.runwild/venv/bin/pip" in text   # workspace venv, ipython still visible
        assert open(os.path.join(ws, ".runwild", ".gitignore")).read() == "venv/\n"
    asyncio.run(go())
    out = subprocess.run("docker ps -a --filter name=runwild-sandbox -q; docker network ls --filter name=runwild-sandbox -q", shell=True, capture_output=True, text=True).stdout
    assert out.strip() == ""                                                # nothing left behind


def test_nfs_workspace_hides_host_path():
    ws = tempfile.mkdtemp(prefix="hostpathmarker")
    subprocess.run("git init -q . && echo hi > a.txt", shell=True, cwd=ws, check=True)
    async def go():
        cfg = Config.build({"llm": {"model": "m"}, "preamble": PRE})
        chat = Chat(cfg, network="none")
        sb = Sandbox(ws, Defaults(), network="none", nfs="on")
        llm = FakeLLM(["open('w.txt', 'w').write('ok')", "open('.git/x', 'w')",
                       "print('hostpathmarker' in open('/proc/self/mountinfo').read(), 'nfs' in open('/proc/self/mountinfo').read())"])
        agent = Agent(cfg, chat, llm, sb, log=HistoryLog(tempfile.mkdtemp()))
        h = asyncio.ensure_future(human_answers(chat, ["go"]))
        task = asyncio.ensure_future(agent.run())
        try:
            for _ in range(1200):
                if llm.exhausted:
                    break
                if task.done():
                    task.result()
                await asyncio.sleep(0.1)
            text = "".join(m["content"] for m in agent.t.render())
            assert sb.volumes, "NFS mode did not engage"
        finally:
            h.cancel(); task.cancel(); await sb.stop()
        assert open(os.path.join(ws, "w.txt")).read() == "ok" and "Read-only file system" in text
        assert "False True" in text                                         # host path hidden, NFS visible
    asyncio.run(go())
    assert subprocess.run("docker ps -a --filter name=runwild-sandbox -q; docker volume ls --filter name=runwild-sandbox -q", shell=True, capture_output=True, text=True).stdout.strip() == ""


def test_session_network_has_no_host_ip():
    async def go():
        sb = Sandbox(tempfile.mkdtemp(), Defaults(), network="none", nfs="off")
        await sb.create_isolated_network()
        try:
            nid = subprocess.run(["docker", "network", "inspect", "-f", "{{.Id}}", sb.net_name], capture_output=True, text=True).stdout.strip()[:12]
            out = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", "br-" + nid], capture_output=True, text=True).stdout
            assert out.strip() == ""
        finally:
            await sb.stop()
    asyncio.run(go())
