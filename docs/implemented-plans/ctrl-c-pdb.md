# Plan: `pdb` option in the Ctrl-C prompt (human-driven debugger)

## Problem / Goal

The Ctrl-C prompt offers `Interrupt immediately (I) / at end of turn (E) / run Python (P)`. The only way
into a debugger today is `softtimeout`, whose `ipdb>` prompt is driven by the **LLM** over the RPC channel.
Add `Debug (D)`: open pdb at once, but with the **human** typing the pdb commands.

## Design (decided with the user)

* **Prompt**: `Interrupt immediately (I) / at end of turn (E) / run Python (P) / Debug (D)>`. Terminal key
  `d`; web gets a matching button. Loop stays held (the pause gate) for the whole session; the
  soft-timeout timer is paused (`in_pdb` set, re-armed only on `c`, as softtimeout already does).
* **pdb is patched in the runner, for everyone.** `pdb.set_trace`, `pdb.post_mortem`/`pm` and
  `sys.breakpointhook` (so `breakpoint()`) are replaced to use `RunwildPdb` over `_PdbIO` (the
  `debug_prompt`/`debug_input` channel), exactly like softtimeout. Stock pdb would read the unconnected
  stdin. No `runwild.debug()` helper is needed.
* **Who answers a `debug_prompt` follows the cell's author**: a human cell (Python mode, or the `D` cell
  below) that hits pdb, whether via `pdb.set_trace()`, `breakpoint()` or code calling them, lands the
  **human** at the prompt; the same code in a model cell lands the **LLM** (as softtimeout does today).
  This replaces today's `auto_continue` for human cells (which auto-sends `c`). Host/loop-generated cells
  keep `auto_continue`. The only exception is `D` on a running model cell, which hands that cell's pdb to
  the human (flag below).
* **No cell running** (`phase != "runner"`): behaves like Python mode. The host runs a human cell
  `import pdb; pdb.set_trace()` (author `human`, a normal `In [n]:` cell, logged in the transcript and
  visible to the LLM like any Python-mode cell, followed by the `ipdb>` exchange). pdb stops in that
  cell's own frame (kernel globals, not the loop's frames).
  * `c`, `q` or ESC end the cell and hand control back to the model.
  * `q`'s `BdbQuit` traceback is suppressed so the model does not see a spurious error.
* **A cell is running**: same mechanism as `softtimeout` (`_on_alarm` path in `runner/runwild.py`):
  pdb opens at the interrupted frame; no new cell is created, the `ipdb>` exchange is output of the running
  cell (as for softtimeout today).
  * `c` or ESC: detach and continue the cell (ESC sends `c`).
  * `q`: raises `BdbQuit` in the cell (existing `do_quit`).
  * Async cell parked in the event loop: inspect only, `q` cancels the cell (existing limit kept).
* **Routing**: today `Agent.run_cell` answers every `debug_prompt` from the LLM (`llm_reply`) unless
  `auto_continue`. New rule: `human_debug = author == "human" or <flag set by D on a running model cell>`;
  when true the prompt is shown to the human and their line goes via `client.debug_input(line)`. The
  flag is cleared when the pdb session ends (`c`/`q`/ESC/cell done).
* **Human input**: reuse the Python-mode input line in a new UI mode `debug` (terminal and web): prompt
  shows `ipdb> `, each line goes to `chat.debug_input(line)`, output streams into the cell as usual.
  ESC = `c` (running cell) / end session (no cell). Ctrl-C inside debug mode is not special-cased
  (second Ctrl-C keeps its current `Exit the entire program?` meaning).

## Protocol / API

* `Chat.debug(immediate=True)` (in-method, from the pause prompt `D`): clears `pause_open`, keeps the gate
  held, sets `agent.human_debug`, then either `agent.run_human_cell("import pdb; pdb.set_trace()")`
  (idle) or `client.interrupt("debug", "")` (cell running); sets `chat.debug_mode = True` and `_status()`.
* `Chat.debug_input(line)` → `agent.client.debug_input(line)`; `Chat.end_debug()` → sends `c` if a prompt
  is pending, clears `human_debug` and `debug_mode`, keeps the gate held until the cell completes, then
  `go.set()`.
* Runner: patch `pdb.set_trace`/`post_mortem`/`pm` and `sys.breakpointhook` at kernel start (also keeps
  `in_pdb` and the timer behaviour consistent for every entry path). `interrupt{kind:"debug"}` in `runner/kernelrunner.py` triggers the `_on_alarm` code path from the
  reader thread (SIGUSR2 handler → `_on_alarm`, or direct call guarded by `cell_running`/`in_pdb`).
  `_on_alarm` already ignores the call when `in_pdb` is set.
* `q` in the idle `D` cell: the cell is run with `execute{..., swallow_bdbquit: true}` so the runner
  drops the `BdbQuit` traceback; a model cell's or Python-mode cell's `q` still raises normally.
* `web/src/App.jsx` + `host/ui_web.py`: new message `{"cmd": "debug"}` and `{"cmd": "debug_input"}`;
  status gains `debug_mode`.

## Implementation order

1. Runner: patch `pdb.set_trace`/`post_mortem`/`breakpointhook`, `swallow_bdbquit` execute flag, and the
   `interrupt` kind `"debug"` → `_on_alarm` path; unit test in `tests/test_runner.py`.
2. `host/loop.py`: author-based routing plus `human_debug` flag; in `run_cell`/`pump` route `debug_prompt`
   to the human when set (replacing `auto_continue` for human cells); clear it on done.
3. `host/chat.py`: `debug()`, `debug_input()`, `end_debug()`, `debug_mode` in status.
4. `host/ui_terminal.py`: `D` in `_pause_key`, new `debug` mode (prompt `ipdb> `, ESC handling, prompt
   text for the pause line).
5. `host/ui_web.py` + `web/src/App.jsx`: Debug button, debug input, ESC/Cancel.
6. Tests: `tests/test_agent.py` (idle and running-cell flows, LLM transcript contents, `q` suppression,
   loop stays held), `tests/test_terminal.py` (keys), `tests/test_web.py` (messages).
7. Docs, then move this plan to `docs/implemented-plans/`.

## Files to change

| File | Change |
|---|---|
| `runner/runwild.py` | patch `pdb.set_trace`/`pm`/`breakpointhook` to `RunwildPdb`; `"debug"` interrupt triggers `_on_alarm` path |
| `runner/kernelrunner.py` | handle `interrupt{kind:"debug"}`; `swallow_bdbquit` execute flag |
| `host/loop.py` | `human_debug` flag; route `debug_prompt` to human |
| `host/chat.py` | `debug`, `debug_input`, `end_debug`, `debug_mode` status |
| `host/ui_terminal.py` | `D` key, `debug` mode, pause prompt text |
| `host/ui_web.py`, `web/src/App.jsx` | Debug button, `debug`/`debug_input` messages, debug input mode |
| `tests/test_runner.py`, `test_agent.py`, `test_terminal.py`, `test_web.py` | new cases |

## Docs to update

* `docs/architecture/human-ux.md` — "Pause and interrupts": add `D` and a "Debug mode" paragraph.
* `docs/architecture/python-repl-agent.md` — Soft timeout / Agent loop: human-driven pdb, `human_debug`.
* `docs/api/python-repl-agent.md` — `interrupt` kind `debug`, patched `pdb`/`breakpoint()` semantics, Chat in-calls
  (`debug`, `debug_input`, `end_debug`).
* `docs/implemented-plans/index.md` — link after implementation.
