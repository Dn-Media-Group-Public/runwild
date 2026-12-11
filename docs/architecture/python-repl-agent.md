# Python-REPL agent: architecture

An agentic coding framework with no tool calls and no chat protocol. Every model reply is
Python and is executed; everything the model reads is IPython-style output. The model talks to
the human through `human` (`await human.ask(...)`, `human.tell(...)`).

See also: [Plan: Python-REPL Agent](../implemented-plans/python-repl-agent.md) ·
[Human UX](human-ux.md) · [Security](security.md) · [API reference](../api/python-repl-agent.md) ·
[Getting started](../user/getting-started.md)

## Process split

```
host process (Python/asyncio)                         container (per session)
┌──────────────────────────────┐    JSON-RPC/TCP     ┌────────────────────────────┐
│ cli → Chat ← UI (term / web) │  one port, token    │ kernelrunner.py            │
│       Agent (loop.py)        │◄───────────────────►│  IPython InteractiveShell  │
│  Transcript, compaction      │  container IP:7777  │  + reader thread           │
│  LLM client, auth, config    │                     │  runwild.py (human, …)     │
└──────────────────────────────┘                     └────────────────────────────┘
```

* The **host** holds the API key/tokens and the raw history, calls the LLM and drives the
  container. Tokens and secrets never enter the container (`host/auth.py`, `~/.runwild/`).
* The **container** is locked down like `opencode-jail` (`host/launch.py`, a port of
  `../opencode-jail/src/index.ts`; `sandbox/`, `proxy/`, `nfs/`, `seccomp-sandbox.json` are
  copied; the jail's own security notes are in `docs/reference/`): `--cap-drop ALL`,
  `no-new-privileges`, seccomp profile, memory/cpu/pids limits, `.git` and agent config
  directories read-only on top of the read-write `/workspace`, gVisor (`runsc`) when present,
  optional NFS workspace helper (hides the host path from `/proc/self/mountinfo`).
* **Network** (fixed per session, `--network`): `restricted` (default) = per-session bridge
  without masquerade + proxy container (TCP 80/443 only, private ranges blocked, dnsmasq,
  bandwidth shaping); `unrestricted` = default bridge; `none` = per-session bridge with no
  host IP and no proxy, so nothing is reachable. Session bridges use `inhibit_ipv4` and a /28 from
  `subnet_pool`; the host reaches the runner via `docker exec`. Nothing is published on the host. See also: [Plan: Sandbox network isolation](../implemented-plans/sandbox-network-isolation.md)
* The runner is started with `docker exec` (token via `-e RUNWILD_TOKEN`, copied from the host
  environment, so it is not in argv). It exits when the host connection drops; the container
  runs without a restart policy and is removed on exit (`Sandbox.stop`, `atexit`, SIGTERM/SIGHUP).
  No session resume.

## The runner

`runner/kernelrunner.py` hosts an IPython `InteractiveShell` **in-process** (not a Jupyter
kernel behind ZMQ): the main thread owns the shell and an asyncio loop, so signals, async cells
(top-level `await`) and the debugger work directly; a reader thread serves the socket while a cell
blocks. A kernel crash is a runner crash: the host restarts the runner process the same way.

* **Output**: fd 1 and 2 are redirected into pipes read by one thread, so subprocess output is
  captured too; `output{stream, text}` with stream `stdout` / `stderr` / `result`
  (`Out[n]: repr`). Tracebacks are written to stderr (colours off). A sync token written to both
  pipes orders `result`, tracebacks and `done` after everything printed before them.
* **Stdin** is not connected: `input()` raises `StdinNotImplementedError`.
* **Human interrupt**: a SIGUSR1 handler raises `HumanInterrupt(message)` in the main thread (also
  breaks out of blocking calls). If an `ask` is pending the exception is set on its future; in a
  pdb prompt the pending read raises. An async cell parked in the event loop is cancelled
  instead (`CancelledError: HumanInterrupt: <message>`).
* **Soft timeout**: `ITIMER_REAL`/SIGALRM; the handler opens IPython's debugger (`ipdb> `) at the
  interrupted frame with stdin/stdout wired to the RPC channel (`debug_prompt` / `debug_input`).
  `c` re-arms, `q` raises `BdbQuit`. For an async cell the debugger inspects only, and `q`
  cancels the cell. The timer is paused while the cell waits in `human.ask`. Known limit: a long
  blocking C call delays the prompt until it returns.
* **Human-driven pdb**: the runner patches `pdb.set_trace`/`post_mortem`/`pm` and `breakpoint()` to the same
  `RunwildPdb` (stock pdb would read the unconnected stdin). The host routes a `debug_prompt` by the cell's
  author: `model` cell → the LLM; `human` cell (Python mode, Ctrl-C `D`) → the human; `host` cell → auto `c`.
  `D` on a running model cell sets `Agent.human_debug` so that cell's prompts go to the human until `c`/`q`/ESC/
  cell end. See also: [Plan: Ctrl-C pdb](../implemented-plans/ctrl-c-pdb.md)

### Workspace venv

`/workspace/.runwild/venv` (namespaced so it never clashes with a project `.venv`) is created by
the runner on first start with `python -m venv --system-site-packages`, then the runner re-execs
itself from the venv's `python`; `ipykernel`-side packages (IPython in `/opt/venv`) stay visible
through a `.pth` file. `pip install` therefore lands in the workspace and survives sessions. The
runner also writes `.runwild/.gitignore` (`venv/`). If the venv's Python version differs from the
image's, the runner exits with a "stale venv" error and leaves it alone; delete it and retry.
Activation: `VIRTUAL_ENV` / `PATH` are image `ENV`, plus `/etc/profile.d/runwild-venv.sh` (sourced
from the system bashrc) for shells that reset `PATH`.

See also: [Plan: Workspace venv](../implemented-plans/workspace-venv.md)

## File tools

`Read`/`Edit`/`Write`/`Glob` in `runner/runwild.py` mirror Claude Code's tools (names, parameters,
messages, errors) so trained behaviour transfers. They are plain library code: no runner/host/RPC
changes. A module-global `_read_state` (`realpath -> (mtime_ns, size)`) implements the stale-read
guard; it lives in the kernel, so `clear()` and compaction do not touch it and a kernel restart
forgets it (the model re-`Read`s).

See also: [Plan: File tools](../implemented-plans/file-tools.md)

## Transcript (`host/transcript.py`)

The model sees an IPython session as alternating chat messages: assistant = the code the model
wrote (echoed `In [n]:` / `...:` prompts and markdown fences are stripped before running, `strip_fence` in `host/loop.py`; the `system_prompt` config option asks the model not to emit them), user
= output + the next prompt (`In [n+1]: `, or `ipdb> `). The first user message holds the
**preamble cells** (the "system prompt": real cells, default: import the tools and `clear()`;
`Read("CLAUDE.md")` / `Read("AGENTS.md")` if they exist in the cwd, in a later cell so the output survives the clear;
then `human.ask("What would you like help with?")`), pinned, never compacted. See also: [Plan: System prompt and config](../implemented-plans/system-prompt-and-config.md). Multi-line inputs are rendered with `   ...: ` continuation prompts.
Human cells (Python mode), the preamble and loop-generated cells appear inside the user
message as ordinary `In [n]:` entries. `tell`/`ask`/answers are UI-only, never in the transcript.

`Transcript.entries` is the raw append-only history; the rendering is a pure function of the
entries and each entry's `cap`.

### Truncation and compaction

* Per output, `truncate()` keeps `cap` chars: `Out[n]` repr first, then stderr, then stdout; of
  each, 30% from the start and 70% from the end, on line boundaries; each gap becomes
  `[... N lines, M chars truncated ...]`.
* Goal: protect the provider's prefix cache. A message's rendering changes only at **compaction
  events**, which re-cap many messages at once; between events the rendering is append-only. Caps
  only shrink.
* **Hard cap**: every non-pinned output starts with `cap = c = max(floor, max_output_fraction·L·chars_per_token)`,
  so no output exceeds `c` from creation; the same capped text goes to the model and the UI.
  See also: [Plan: Per-output hard cap](../implemented-plans/output-hard-cap.md)
* Event: `cap_i = min(c, max(floor, k·f(age_i)))`, `f(age) = 1/(1+age/h)`; `k` by bisection so the
  transcript reaches the low-water mark `L`. Triggers: size over `H` (hysteresis), or the cache
  being cold (idle gap) and size over `H_idle`. If code and prompts alone exceed `L`, outputs
  drop to the floor and the human is told to use `clear()`.
* **Forced clear**: transcript over `summarizer.hard_limit_tokens` after compaction, or an LLM
  context-length error → a separate LLM call summarizes the history (chunked, oldest first), then
  two real cells run: `__msg__ = "…"` (removed by the clear) and
  `clear(); print(__msg__); human.tell(__msg__)` (the survivor).
* `clear()`: takes effect when the cell ends; the model then sees a copy of the preamble cells and
  outputs (not re-run), the clear-calling cell and what follows. The execution counter and kernel
  state are untouched; the human pane gets a bar instead of being cleared.
* `new()` (or the human's N at the second Ctrl-C prompt): `Agent.reset()` after the cell ends: new `Transcript`, per-session
  flags dropped, `system_prompt`/`preamble` re-read (an invalid file keeps the old config and notices), `Chat.reset()`
  (human pane, asks and usage wiped; `reset` event), then `session.restart()` and the preamble re-run pinned, `In [1]`.
  The epoch keeps counting and `history.jsonl` gets a `type="new"` line. Unlike a kernel-death restart there is no
  banner and the transcript is not kept. The human trigger cancels the turn loop task (wherever it waits) and `run()`
  resets, releasing the pause gate.

  See also: [Plan: new()](../implemented-plans/new-session.md)

## Agent loop (`host/loop.py`)

Autonomous: reply → run → output → reply. No runaway cap; the human controls it with Ctrl-C.

* **Pause / interrupt**: `Chat.pause()` clears a gate the loop waits on before every LLM call, so it
  cannot return to the model until the human answers. `HumanInterrupt` is delivered immediately
  to a running cell (also inside `ask` and pdb) or deferred: at the start of the next cell the loop
  runs the real cell `from runwild import HumanInterrupt; raise HumanInterrupt('…')` *before*
  calling the LLM. A reply from an LLM call in flight is discarded and never enters the transcript.
* **LLM errors**: 429/5xx/network → exponential backoff up to `retry.max_attempts`, then the
  decision prompt; 401 → one token refresh; context length → forced clear then one retry;
  anything else → decision prompt (Retry / Switch model… / Exit).
* **Kernel death**: the host restarts the runner, appends the banner
  `Kernel died (exit 137, likely out of memory). Restarted; all variables are lost.`, re-runs the
  preamble for real, and numbering restarts (`In [1]`); the raw history log tags entries with the
  kernel epoch. If the container is gone the session ends.

## LLM client and auth

OpenAI-compatible chat completions through the `openai` library (`host/llm.py`); the provider's
automatic prefix caching is relied upon (no explicit breakpoints). `host/auth.py`: a static API key,
OAuth2 client credentials (id + secret, no human), or dynamic client registration + authorization
code flow with PKCE and a loopback listener on `127.0.0.1:1337` that is up only during the login.
`~/.runwild/tokens.json` (0600) is shared between instances; refresh and login run under an
exclusive `flock` and re-read the file after taking it.

## Security notes

* A single token authenticates the runner port, so any client that can chat can also execute code:
  UI clients are trusted. The web UI binds `127.0.0.1`, requires a start-up token (cookie / URL) on
  HTTP and WebSocket, and checks the WebSocket `Origin`.
* The model's code runs in the same process as the runner, so it can read the runner token; the
  token only guards against other containers/hosts on the session bridge.
* In `restricted`/`none` the sandbox cannot reach host services (the bridge has no host address);
  `unrestricted` uses the default bridge and can.
* After a hard kill of the host (SIGKILL) the container keeps running until the next start's orphan
  cleanup removes it once it has exited; the runner itself exits when the connection drops.

## Sandbox user

The sandbox container's PID 1 and the runner run as a tier-dependent `--user` (see [security](security.md#sandbox-user-and-workspace-ownership)); the image is shared across host users (fixed uid 10001 user, tag has no uid/gid). `Sandbox.start()` logs the tier and runs an ownership probe.

See also: [Plan: Host-owned workspace files](../implemented-plans/host-uid-ownership.md)
