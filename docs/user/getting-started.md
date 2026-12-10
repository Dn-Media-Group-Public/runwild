# Getting started

## Install

```sh
git clone <this repo> && cd runwild
pip install -e .
```

Requires `docker` on the `PATH`. gVisor (`runsc` runtime) and an NFS client (`mount.nfs`) are
optional extras, auto-detected; without them a warning is printed and the sandbox still works,
it just leaks the host project path into `/proc/self/mountinfo` inside the container.

This installs the `runwild` command (`host/cli.py`). The web UI ships prebuilt in `web/dist`;
only rebuild it if you change `web/src`:

```sh
npm --prefix web install && npm --prefix web run build
```

## Configure

`runwild` needs `~/.runwild/config.yaml` to exist; it is not created for you. Layers, lowest
first: the packaged defaults (`host/config.yaml`, everything except `llm.model`/credentials),
your `~/.runwild/config.yaml` (required, deep-merged on top), and an optional
`./.runwild/config.yaml` in the project you run from (deep-merged on top of that; handy for
per-project model/preamble overrides). Dicts merge key by key; lists and scalars are replaced
wholesale (a local `preamble` replaces the global one, it does not append to it).

Minimal file, static API key:

```yaml
llm:
  model: gpt-4.1
  auth:
    mode: api_key
    api_key: sk-...
```

`base_url` defaults to `https://api.openai.com/v1`; point it at any OpenAI-compatible chat
completions endpoint. `llm.model` has no default anywhere and must come from your file.

### LLM credentials

Three `llm.auth.mode`s:

| Mode | What you set | Who logs in |
|---|---|---|
| `api_key` | `api_key` | nobody; a static key |
| `client_credentials` | `issuer` or `token_url`, `client_id`, `client_secret`, `scope` | nobody; OAuth2 client-credentials grant |
| `dcr` | `issuer`, `scope` | you, once, via a browser (dynamic client registration + authorization code flow) |

For `dcr`, a loopback listener on `127.0.0.1:1337` opens only during the login and closes right
after; the terminal prints the URL and tries to open a browser, the web UI shows a "Log in" card.
Tokens and the DCR registration are cached in `~/.runwild/tokens.json` (mode 0600), shared across
sessions; refresh and login take an exclusive file lock so two instances don't race.

### Other settings worth knowing about

| Key | What |
|---|---|
| `softtimeout` | Seconds a cell may run before a debugger (`ipdb>`) opens on it (0 = off). The model can change it live with `softtimeout(...)`. |
| `system_prompt` | Sent with every "write the next cell" call. Default asks for bare code: no prose, no fences, no echoed prompts. |
| `preamble` | Python cells run for real before the first LLM turn - this *is* the system prompt. Default: import the tools, `clear()`, `Read` `CLAUDE.md`/`AGENTS.md` if present, then `human.ask("What would you like help with?")`. Editing it applies at the next kernel restart or new session. |
| `compaction` / `summarizer` | How the transcript is kept under the context window - see [architecture](../architecture/python-repl-agent.md#truncation-and-compaction). |
| `retry` | LLM call retry policy (429/5xx/network). |
| `defaults` | Per-session defaults only (`network`, `gvisor`, `nfs`, base image, container limits); fixed for a session by CLI flags, not editable live. |

Full typed schema: `host/config.py`; reference table: [API reference](../api/python-repl-agent.md).

## Run it

From the project directory you want the agent to work on (mounted read-write at `/workspace`,
`.git` read-only on top):

```sh
cd my-project
runwild            # terminal UI
runwild --web       # browser UI on 127.0.0.1
```

The first thing you'll see is the preamble's `human.ask("What would you like help with?")` -
answer it and the agent starts working autonomously: write code, run it, read the output, repeat.

CLI flags (`runwild --help`):

* `--workspace DIR` - project directory to mount (default: cwd).
* `--network` - `restricted` (default: egress via a filtering proxy, TCP 80/443 only, private
  ranges blocked) / `unrestricted` (plain Docker bridge) / `none` (no egress at all; the host can
  still reach the container by IP).
* `--gvisor` / `--nfs` - force `on`/`off` instead of auto-detecting; both only affect how well the
  host path is hidden from the sandbox, not functionality.
* `--port N` - web UI port (default: a random free port).
* `--config FILE` - use a config file other than `~/.runwild/config.yaml`.

These are fixed for the life of the session (`defaults.*` in `config.yaml` only supplies their
defaults); everything else can be changed live from Settings.

## While it's running: the modes

The sidebar always shows the current state:

* **LLM** - waiting on a model reply.
* **Python** - a cell (the model's or yours) is executing.
* **pdb** - a debugger is attached, either because `softtimeout` fired or you chose Debug.
* **human** - the loop is waiting on you: an `ask`, the pause prompt, or a decision prompt.

**Ctrl-C** (terminal) / **Ctrl-C or Cancel** (web) opens the pause prompt and holds the loop
right there - it will not call the model again until you act:

* **I**/**E** - type a message; it reaches the model as a `HumanInterrupt`, either immediately
  (even inside a running cell or `human.ask`) or once the current turn ends.
* **P** - take the Python prompt yourself. Your cells run in the *same kernel*, sharing the
  *same* `In [n]` counter, and show up to the model next turn exactly like its own cells. ESC
  leaves Python mode in one keystroke, discarding any unsubmitted input, and hands control back.
* **D** - Debug mode: pdb opens (on the cell in flight, if one is running) and you drive it
  directly at an `ipdb>` prompt, one line at a time; `c`/`q`/ESC end it.
* **ESC** - back out of the pause prompt without doing anything.

A second Ctrl-C at the pause prompt asks `Exit (E) the entire program or new session (N)`; N starts over (new kernel, empty transcript, preamble re-run; workspace files are kept). The model can do the same with `new()`.

See also: [Plan: new()](../implemented-plans/new-session.md)

**F12** (terminal) or the **Settings** button (web sidebar) opens a schema-driven editor over
`config.yaml`, from any state. Edits apply immediately (a preamble edit applies at the next
kernel restart) and are saved to `./.runwild/config.yaml` if one exists in the cwd, otherwise to
`~/.runwild/config.yaml`. Secrets are masked and only overwritten by typing a new value.

If an LLM call fails in a way retries can't fix (exhausted retries, an unrecognised error, login
required), you get a **decision prompt**: Retry / Switch model... (opens Settings) / Exit.

See [Human UX](../architecture/human-ux.md) for the full state machine: what every key does in
every situation, in both front-ends.

## Troubleshooting

* **`docker not found`** - install Docker and make sure it is on `PATH` for the user running
  `runwild`.
* **`<path> not found. Create it, e.g.: ...`** - `~/.runwild/config.yaml` does not exist yet;
  see Configure above.
* **`gvisor "on" but the runsc runtime is not registered with Docker`** - either install
  [gVisor](https://gvisor.dev/docs/user_guide/install/) and register `runsc` with the Docker
  daemon, or drop `--gvisor on` (the default, `auto`, uses it opportunistically and only warns).
* **"WARNING: tier N: files created in /workspace are owned by ..."** - the Docker daemon's user
  namespace setup maps the sandbox user to another host uid. Rootless Docker works as is (tier 2); with
  `userns-remap`, map your host uid to itself in `/etc/subuid` (tier 3) or install `nfs-common` (tier 1).
  See [security](../architecture/security.md#sandbox-user-and-workspace-ownership).
* **"WARNING: nfs-common not found" / gVisor-absent warnings** - cosmetic: without them, the
  host's project path is visible inside the sandbox's `/proc/self/mountinfo`. Harmless unless
  that path encodes something sensitive (e.g. your username).
* **web UI: `web UI not built: run npm --prefix web install && npm --prefix web run build`** -
  you edited `web/src` without rebuilding, or `web/dist` is missing from your checkout.
* **A session ends with `error: ...` printed after exit** - sessions do not resume: the
  container, the token and all kernel state die with the process. Start a new session; project
  files on disk (and anything written before the error) survive.
* **`Kernel died (exit 137, likely out of memory). Restarted; all variables are lost.`** - the
  in-container Python process was OOM-killed; raise `defaults.memory` in `config.yaml` if this
  keeps happening. The container itself is still alive; only kernel state was lost.
* Stray containers/networks/volumes from a killed host process are cleaned up automatically the
  next time you start `runwild`; to do it by hand:
  `docker rm -f $(docker ps -aq --filter name=runwild-sandbox-)`.

## Where to go next

* [Architecture: Python-REPL agent](../architecture/python-repl-agent.md) - how it's built.
* [Architecture: Human UX](../architecture/human-ux.md) - the full UI state machine.
* [Architecture: Security](../architecture/security.md) - the sandbox's threat model.
* [API reference](../api/python-repl-agent.md) - the Python API, JSON-RPC protocol, CLI, config
  schema, and the web UI's HTTP API.
