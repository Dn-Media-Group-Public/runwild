"""``runwild`` entry point. One UI per run: terminal by default, ``--web`` for the browser UI."""
from __future__ import annotations

import argparse
import asyncio
import atexit
import sys

from .auth import TokenSource
from .chat import Chat
from .config import Config
from . import launch
from .launch import Sandbox, SessionGone
from .llm import LLM
from .loop import Agent, SessionEnded


def parse(argv=None):
    ap = argparse.ArgumentParser(prog="runwild", description="Python-REPL agent: the LLM speaks Python, in a locked-down container.")
    ap.add_argument("--web", action="store_true", help="serve the web UI on 127.0.0.1 instead of the terminal UI")
    ap.add_argument("--port", type=int, default=0, help="web UI port (default: random free port)")
    ap.add_argument("--workspace", default=".", help="project directory, mounted at /workspace (default: cwd)")
    ap.add_argument("--network", choices=["restricted", "unrestricted", "none"], help="default from config.json (restricted)")
    ap.add_argument("--gvisor", choices=["auto", "on", "off"])
    ap.add_argument("--nfs", choices=["auto", "on", "off"])
    ap.add_argument("--config", help="config file (default ~/.runwild/config.json)")
    return ap.parse_args(argv)


async def amain(args):
    from pathlib import Path
    from .config import CONFIG_PATH
    cfg = Config.load(Path(args.config) if args.config else CONFIG_PATH)
    sandbox = Sandbox(args.workspace, cfg.defaults, softtimeout=cfg.softtimeout, network=args.network,
                      gvisor=args.gvisor, nfs=args.nfs)
    atexit.register(sandbox.stop_sync)
    chat = Chat(cfg, network=sandbox.network)
    launch.sink = chat.notice
    def on_login_url(url):
        chat.set_login(url)                       # web: a "Log in" card; terminal: the URL in the history pane
        if not args.web:
            import webbrowser
            try:
                webbrowser.open(url)
            except Exception:
                pass
    tokens = TokenSource(cfg, on_login_url=on_login_url)
    agent = Agent(cfg, chat, LLM(cfg, tokens), sandbox, tokens)
    chat.tokens, chat.llm = tokens, agent.llm
    if args.web:
        from .ui_web import run_web
        ui = run_web(chat, args.port)
    else:
        from .ui_terminal import run_terminal
        ui = run_terminal(chat)
    import signal
    for sig in (signal.SIGTERM, signal.SIGHUP):      # tear the containers down on kill/terminal close too
        asyncio.get_running_loop().add_signal_handler(sig, chat.exit)
    tasks = [asyncio.ensure_future(agent.run()), asyncio.ensure_future(ui), asyncio.ensure_future(chat.exit_requested.wait())]
    reason = None
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            e = None if t.cancelled() else t.exception()
            if e is not None:
                reason = "session ended: %s" % e if isinstance(e, (SessionEnded, SessionGone)) else "error: %r" % e
    finally:
        for t in tasks:
            t.cancel()
        await sandbox.stop()
    if reason:                       # after the UI is gone, so it stays on the screen
        print("runwild:", reason, file=sys.stderr)


def main(argv=None):
    try:
        asyncio.run(amain(parse(argv)))
    except KeyboardInterrupt:
        pass
