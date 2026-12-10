# Python-REPL agent: API reference

See also: [Plan: Python-REPL Agent](../implemented-plans/python-repl-agent.md) ·
[Architecture](../architecture/python-repl-agent.md) · [Human UX](../architecture/human-ux.md) ·
[Getting started](../user/getting-started.md)

## Python API in the container (`runner/runwild.py`)

The default preamble imports `human`, `softtimeout`, `clear`, `new`, `Read`, `Edit`, `Write`, `Glob`. The model learns what they do from
their names and `help(...)`.

| Name | Meaning |
|---|---|
| `await human.ask(prompt) -> str` | Show `prompt` to the human and wait for the answer. Does not count towards the soft timeout. `HumanInterrupt` is raised inside the call if the human interrupts. |
| `human.tell(text)` | Show `text` to the human. Returns immediately; awaiting the result is optional. |
| `new()` | Start over entirely: new kernel (all variables lost), new transcript, config (`system_prompt`, `preamble`) re-read, preamble re-run, human pane wiped. Takes effect when the cell ends. Workspace files and the container are kept. |
| `clear()` | Start the visible transcript afresh (preamble copy + this cell). Takes effect when the cell ends. Variables, imports and the execution counter are kept. |
| `softtimeout(seconds)` / `softtimeout(None)` | Seconds a cell may run before IPython's debugger (`ipdb> `) opens; `None` turns it off. Lasts until called again. Default from `config.yaml` (120). |
| `Read(file_path, offset=None, limit=None)` | Prints the file `cat -n` style (1-based `offset`, `limit` lines, default 2000; long lines cut). Returns `None`. Records the file's `(mtime, size)`; partial reads count. Raises `FileNotFoundError("File does not exist.")` / `ValueError` for binary files. |
| `Edit(file_path, old_string, new_string, replace_all=False)` | Exact-string replace (straight/curly quotes equivalent); prints `The file … has been updated.` + a `cat -n` snippet. Raises `ValueError` with Claude Code's wording if not found, not unique without `replace_all`, or unchanged. Keeps CRLF. |
| `Write(file_path, content)` | Creates (with parent dirs) or overwrites a file. Prints a message. Returns `None`. |
| `Glob(pattern, path=None) -> list[str]` | Absolute paths, newest first; `**` supported; not `.gitignore`-aware. |
| `HumanInterrupt` | Exception; `str(exc)` is the human's message. Distinct from `BdbQuit` (`q` in the debugger). |

`Edit`, and `Write` over an existing file, raise `File has not been read yet…` unless the file was `Read`
first, and `File has been modified since read…` if its mtime/size changed since. The state lives in the
kernel (survives `clear()` and compaction, lost on kernel restart). Paths may be relative (to the
kernel's cwd) or `~`-prefixed.

See also: [Plan: File tools](../implemented-plans/file-tools.md)

At the `ipdb> ` prompt the model's reply is sent to the debugger instead of being executed:
`c` continues (timer re-arms), `q` aborts the cell (`BdbQuit`; for an async cell `CancelledError`).

## JSON-RPC 2.0 (host ↔ runner)

Transport: TCP, one JSON object per line, runner port 7777 on the container's IP. The first message
must be `{"method": "auth", "params": {"token": "…"}}` (request, answered `true`); anything else
closes the connection.

host → runner

| Method | Params | Notes |
|---|---|---|
| `execute` | `code` | One cell. Answered by `output…` then `done`, or `debug_prompt`. |
| `interrupt` | `kind`, `message` | Raise `HumanInterrupt(message)` now (in the cell, an `ask`, or the pdb read). `kind` is informational; deferral is the host's decision. |
| `debug_input` | `line` | One line for the debugger, in answer to `debug_prompt`. |
| *(response)* | `id`, `result` | Answer to a runner `ask` request. |

runner → host

| Method | Params | Notes |
|---|---|---|
| `output` | `stream` (`stdout`/`stderr`/`result`), `text` | Notification. `result` is `Out[n]: repr`. |
| `done` | `n`, `ok` | The cell with execution count `n` finished. |
| `debug_prompt` | `text`, `prompt` | Soft timeout, `D`, `pdb.set_trace()` or `breakpoint()` (patched to use this channel): the debugger waits. `text` is the debugger output since the last prompt; `prompt` is `ipdb> `. |
| `tell` | `text` | |
| `ask` | `prompt` | **Request** (has `id`); several may be outstanding. |
| `cancel_ask` | `id` | The `ask` was interrupted. |
| `clear` | – | `clear()` was called in this cell. |
| `new` | – | `new()` was called in this cell (wins over `clear`). |

If the connection drops the runner exits. A dead runner is restarted by the host.

## Command line

```
runwild [--web] [--port N] [--workspace DIR] [--network restricted|unrestricted|none]
        [--gvisor auto|on|off] [--nfs auto|on|off] [--config FILE]
```

`--network`, `--gvisor`, `--nfs` and the workspace are fixed per session; `config.yaml` only holds
their defaults (`defaults.*`).

## `~/.runwild/config.yaml`

Typed definition and JSON Schema: `host/config.py` (`Config.schema()`); the models have no defaults.
Every default lives in the packaged `host/config.yaml` (prompts included). Layers, lowest first:
packaged defaults, `~/.runwild/config.yaml` (required), optional `./.runwild/config.yaml` (cwd at
startup). Deep merge: dicts merge recursively, lists and scalars are replaced (a local `preamble`
replaces the global one). `llm.model` has no default and must come from a user file. Main sections:

| Key | Contents |
|---|---|
| `llm` | `base_url`, `model`, `auth` (`mode`: `api_key` / `client_credentials` / `dcr`, `api_key`, `issuer`, `token_url`, `client_id`, `client_secret`, `scope`) |
| `softtimeout` | default soft-timeout seconds (0 = off) |
| `system_prompt` | system message sent with every next-cell model call (default: reply with only code, no prose/fences/prompts; `""` = none) |
| `preamble` | list of Python cells run before the first LLM round. Default: import the tools and `clear()`; `Read` `CLAUDE.md` / `AGENTS.md` from the cwd if present; `human.ask(...)`. A custom preamble does not read them unless it includes equivalent cells |
| `compaction` | `high_tokens` (H), `low_tokens` (L), `idle_high_tokens`, `idle_seconds`, `h` (default 10), `max_output_fraction` (default 1/8; hard per-output cap as a fraction of L), `floor`, `head_fraction`, `chars_per_token` |
| `summarizer` | `hard_limit_tokens`, `chunk_tokens`, `prompt` |
| `retry` | `max_attempts`, `base_delay`, `max_delay` |
| `defaults` | per-session defaults: `network`, `gvisor`, `nfs`, `base_image`, bandwidth, ports, `memory`, `cpus`, `pids` |

`~/.runwild/tokens.json` (0600): access/refresh tokens and the DCR registration, shared between
instances. `~/.runwild/sessions/*/history.jsonl`: raw history (audit; not for resume). Set
`RUNWILD_HOME` to relocate the directory.

See also: [Plan: System prompt and config](../implemented-plans/system-prompt-and-config.md)

## Web UI HTTP API (`host/ui_web.py`)

All requests need the start-up token (`?token=…` once, then a cookie).

| Route | |
|---|---|
| `GET /ws` | WebSocket. First message `{"ev": "snapshot", items, status}`, then `item`, `append`, `status`, `error` events. Commands: `answer`, `pause`, `resume`, `interrupt`, `debug`, `debug_input` (`line`), `end_debug`, `begin_python`, `run_python`, `end_python`, `choose`, `interrupt_cell`, `exit`. |
| `GET/POST /api/settings` | JSON Schema + uiSchema + data / apply an edit (422 on validation errors). |
| `GET /api/models` | Model ids from the endpoint's `/models`. |
| `POST /api/check_complete` | IPython's input completeness check for Python mode. |

## Debugger (Ctrl-C `D`)

See also: [Plan: Ctrl-C pdb](../implemented-plans/ctrl-c-pdb.md)

* host → runner `interrupt{kind: "debug"}`: open pdb at once at the running cell's frame (the soft-timeout
  path); ignored if no cell runs or pdb is already open. `execute{code, swallow_bdbquit: true}`: a `BdbQuit`
  ending the cell is not reported as an error.
* `pdb.set_trace()`, `pdb.post_mortem()`, `pdb.pm()` and `breakpoint()` use the `debug_prompt` / `debug_input`
  channel. Who answers follows the cell's author (model: the LLM, human: the human, host: auto `c`).
* `Chat.debug()` (pause prompt `D`; returns a task when it starts a human cell), `Chat.debug_input(line)`,
  `Chat.end_debug()`; status field `debug_mode`.
