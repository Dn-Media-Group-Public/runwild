# runwild

**Give an LLM a Python REPL, not a tool belt.** `runwild` drops a coding agent straight into
IPython, running inside a locked-down, disposable Docker sandbox with your project mounted in.
No bespoke tool-calling schema, no brittle JSON tool args: the model writes real Python, sees
real IPython output, and reaches you only through `human.ask(...)` / `human.tell(...)`. Pause it,
interrupt it, take the prompt yourself, or drop into `pdb` mid-cell, any time.

- **It's just Python.** Every reply from the model is a cell; every tool is a Python call
  (`Read`, `Edit`, `Write`, `Glob`, `pip install`, `subprocess`, whatever the model wants). No
  tool-call protocol to design around, no schema drift.
- **Sandboxed like it means it.** Dropped capabilities, seccomp, memory/CPU/pid limits, a
  filtered egress proxy, read-only `.git`, gVisor and NFS workspace isolation when available.
  Pentested; see [the security doc](docs/architecture/security.md).
- **You're always in control.** Ctrl-C pauses the loop immediately or at the end of the turn;
  take over with your own Python cells in the same kernel, or hand the model's stuck cell to a
  real debugger. Nothing is ever truncated silently without the transcript saying so.
- **Terminal or browser, your call.** The same session drives a full-screen terminal UI or a
  local web UI (FastAPI + React); same semantics, same schema-driven Settings editor.
- **Context management that isn't an afterthought.** Output is capped from creation, oldest
  outputs shrink first as the conversation grows, and a forced summarize-and-clear keeps long
  sessions from blowing the context window.

## Quick start

```sh
git clone <this repo> && cd runwild
pip install -e .
```

Requires `docker` on the host (gVisor and NFS workspace isolation are auto-detected extras;
neither is required).

Create `~/.runwild/config.yaml` with at least a model and credentials:

```yaml
llm:
  model: gpt-4.1
  auth:
    mode: api_key
    api_key: sk-...
```

(`base_url` defaults to `https://api.openai.com/v1`; point it at any OpenAI-compatible
endpoint. OAuth2 client-credentials and browser-login flows are also supported - see the
[getting started guide](docs/user/getting-started.md#llm-credentials).)

Then, from the project you want the agent to work on:

```sh
runwild            # terminal UI
runwild --web       # browser UI on 127.0.0.1
```

Your project directory is mounted read-write at `/workspace` inside a fresh, disposable
container; `.git` comes along read-only. Answer the first prompt ("What would you like help
with?") and watch it work. Ctrl-C any time to pause, interrupt, take the Python prompt
yourself, or attach a debugger.

## Documentation

- **[Getting started](docs/user/getting-started.md)** - install, `config.yaml` walkthrough,
  CLI flags, the Settings UI, every mode the session can be in, troubleshooting.
- **Architecture**
  - [Python-REPL agent](docs/architecture/python-repl-agent.md) - process split, the runner,
    the transcript and compaction model, the agent loop, LLM client/auth.
  - [Human UX](docs/architecture/human-ux.md) - the `Chat` object, both front-ends, pause and
    interrupt semantics, Settings, prompt history.
  - [Security](docs/architecture/security.md) - the sandbox's threat model, what's protected,
    pentest results, known caveats.
- **[API reference](docs/api/python-repl-agent.md)** - the Python API in the container
  (`human`, `clear`, `softtimeout`, `Read`/`Edit`/`Write`/`Glob`), the JSON-RPC protocol, the
  CLI, `config.yaml`, the web UI's HTTP API.
- **[Implemented plans](docs/implemented-plans/index.md)** - the design history, one plan per
  shipped feature.
