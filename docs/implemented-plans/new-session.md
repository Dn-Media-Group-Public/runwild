# Plan: `new()` — start the session over

## Problem / Goal

`clear()` only resets what the model *sees*: the kernel keeps its variables, the preamble is not re-run. There is no way
to get a pristine session without restarting runwild. Add `new()` to the model's library: new Python kernel, new
transcript, preamble re-run (system prompt included), human pane wiped — the same as restarting runwild, without
restarting the host (and without re-creating the sandbox container, which is kept: workspace, venv and network
settings are per-session and unchanged).

## Design

Decisions (change any before implementing):

1. **Mechanism mirrors `clear()`.** `new()` in `runner/runwild.py` sends a `new` notification (no params). The host sets
   `Agent.new_flag` in `pump()`; the reset runs when the cell has ended, never mid-cell. If both `clear()` and `new()`
   were called in one cell, `new` wins.
2. **Reset = what `start_kernel` already does, on a fresh state.** In `Agent`: after the cell closes, `reset()`:
   * `self.t = Transcript(...)` (same construction as `__init__`; factor into a helper), `clear_flag`/`new_flag`,
     `deferred`, `human_debug`, `in_pdb`, `pdb_pending`, `runner_interrupted`, `discard` all back to initial values;
   * `await self.start_kernel(first=True)` — **but** `first=True` calls `session.start()`, which creates the container.
     Split: `start_kernel(restart=…, pinned=…)` so that `new` calls `session.restart()` (kills the runner, starts a
     new one) with `pinned=True` preamble cells. Numbering restarts at `In [1]`.
   * Kernel state (variables, `_read_state`, working directory, the pip-installed workspace venv packages on disk)
     follow normal restart semantics: memory is lost, files on disk survive.
3. **Config is re-read.** `cfg.preamble` and `cfg.system_prompt` are reloaded from the packaged + project-local
   `config.yaml` so edits take effect without restarting the host ("new system prompt"). If the file is invalid, keep
   the old config and `chat.notice(...)` the error — never fail the reset. (Today the settings editor says "applies at
   next kernel restart"; `new()` is that restart.)
4. **History log.** Same `history.jsonl`, append a `type="new"` line; the epoch counter keeps counting up (it does not
   reset), so log lines stay unambiguous. Nothing is deleted.
5. **UI.** New chat event `reset`: the human pane is wiped completely (not a bar like `clear`), outstanding `ask`s are
   cancelled (they belonged to the old kernel), then the preamble cells show up as at startup — including the
   `human.ask("What would you like help with?")`. Both `ui_terminal.py` and `ui_web.py` handle it. Usage stats reset
   too: `Chat.usage` is rebuilt as in `Chat.__init__` (last/total input/cached/output, `context_tokens`, `compactions`
   all 0; `model` from the reloaded config).
6. **Who can call it.** Any cell author (model, or human in Python mode). No confirmation prompt: the human can
   Ctrl-C, and workspace files are untouched. The doc string warns the model that it loses all context and
   variables, and that it should write anything it needs to keep into the workspace first.
7. **Pause gate**: a `new()` reset leaves it as it is. A UI-triggered reset (made from the pause prompt) releases it
   (`chat.resume()`), since the new session should start running.

Not doing: re-creating the container; clearing the workspace.

### Human trigger (terminal)

The second Ctrl-C prompt (today `Exit the entire program? (Y/N)> `, mode `exit` in `host/ui_terminal.py`) becomes
`Exit (E) the entire program or new session (N)> `. `E` exits as `Y` did; `N` starts a new session; `Y` is no longer
bound; ESC goes back to the pause prompt, as today; a third Ctrl-C at this prompt exits the program, same as `E` (today it does nothing in mode `exit`; add `exit` to the `c-c` handler). `N` calls a new `Chat.new_session()`, which asks the agent to
`reset()` (below). Unlike `new()`, the human can press it while a cell is running or an LLM call is in flight (the loop
is held at the pause gate, or not yet), so `reset()` must first cancel that work — see below.

UI-triggered cancellation (decided): the robust way is to not depend on what the loop or kernel is doing. `host/cli.py`
cancels the `agent.run()` task (this aborts a cell wait, an LLM call in flight or the pause gate wherever it is), then
runs `Agent.reset()` (which kills the runner via `session.restart()`, whatever state it is in) and starts a new
`agent.run()` task. A reset from `new()` runs inside the loop after the cell ends; both paths share `reset()`.
`reset()` must therefore not assume the loop was at a clean point (also release the pause gate state it held).

### Human trigger (web)

The `window.confirm("Exit the entire program?")` in `web/src/App.jsx` (second Ctrl-C and the sidebar Exit button)
becomes a card (like the existing pause/decision cards) with Exit (E) / New session (N) / Cancel (ESC), same keys as
the terminal, and Ctrl-C while the card is open exits. The sidebar gets the same card via its Exit button; a `new_session` command is added to the WebSocket
protocol next to `exit`, calling `Chat.new_session()`. `web/dist` is rebuilt.

### `Agent.reset()` in order

1. Wait until the calling cell is closed (`_close(e)` done, `done` received).
2. `log.write(type="new")`.
3. Drop all per-session agent state: new `Transcript`; `clear_flag = new_flag = False`; `deferred = None`;
   `discard = False`; `human_debug = in_pdb = pdb_pending = runner_interrupted = False`; `cur = None`; `last_llm = None`.
   Not touched: `chat.go` (pause gate), `llm`/`tokens` (auth), `log`, `session` (container).
4. `cfg` reload (decision 3); on failure keep the old one and notice.
5. `chat.reset()`: cancel pending asks, empty `items`, reset `usage`, clear debug/decision flags, emit `reset`.
6. `await start_kernel(restart=True, pinned=True)`: `session.restart()`, `epoch += 1`, `n = 1`, preamble cells run
   for real.
7. Return to `run()`'s loop, which calls the LLM with the fresh transcript.

### API change

| Name | Meaning |
|---|---|
| `new()` | Start over entirely: new kernel (all variables lost), new transcript, config re-read, preamble re-run. Takes effect when the cell ends. Workspace files are kept. |

runner → host: `new` notification, no params.

## Implementation order

1. `runner/runwild.py`: `new()`, add to `__all__`.
2. `host/loop.py`: `new_flag` in `pump()`; factor transcript construction; `reset()`; split `start_kernel` so it can
   restart (not create) with pinned preamble; call `reset()` where `clear_flag` is handled (also in the pdb path,
   `~line 245`, which has its own copy of that block — make both go through one helper).
3. `host/config.py`: a `reload()` helper reusing the existing loader; error → keep old.
4. `host/history.py`: `type="new"` marker (use `log.write`).
5. `host/chat.py`: `reset()` emitting `{"type": "reset"}` and cancelling asks; `host/ui_terminal.py`,
   `host/ui_web.py` (+ `web/` JS): handle it.
6. Tests in `tests/`: runner sends `new`; after a cell calling `new()` the transcript has only fresh preamble cells,
   `In [1]` numbering, a variable set before is gone, epoch incremented, a `new()`+`clear()` cell yields `new`.
7. Default preamble does not need changes. Add one line to the default `system_prompt` only if the model should know
   `new()` exists without `help()` (it reads the import line; `new` must be imported by the preamble:
   `from runwild import …, new`) — add it to the default preamble import.

## Files to change

| File | Change |
|---|---|
| `runner/runwild.py` | `new()`, `__all__` |
| `host/loop.py` | `new_flag`, `reset()`, `start_kernel` split, shared clear/new post-cell handling |
| `host/config.py` | reload helper |
| `host/history.py` | `new` marker (via `write`) |
| `host/chat.py` | `reset()` event, cancel asks |
| `host/cli.py` | cancel/restart the `agent.run()` task for a UI-triggered reset |
| `host/ui_terminal.py`, `host/ui_web.py`, `web/*` | handle `reset`; terminal exit prompt `(E)xit / (N)ew session`; `Chat.new_session()` |
| `host/config.yaml` | preamble imports `new` |
| `tests/…` | as above |

## Docs to update

* `docs/api/python-repl-agent.md`: `new()` in the table and preamble import list; `new` in runner → host methods.
* `docs/architecture/python-repl-agent.md`: Transcript section (`new()` next to `clear()`), Agent loop section (reset =
  restart kernel + fresh transcript + config reload; contrast with kernel-death restart).
* `docs/architecture/human-ux.md`: human pane is wiped on `new()`.
* `docs/user/getting-started.md`: mention `new()` if `clear()` is mentioned there.
* `docs/implemented-plans/index.md`: link this plan once implemented.
