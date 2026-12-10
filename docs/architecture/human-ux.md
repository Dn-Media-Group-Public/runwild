# Human UX: `Chat` and the two front-ends

See also: [Plan: Python-REPL Agent](../implemented-plans/python-repl-agent.md) ·
[Architecture](python-repl-agent.md) · [API reference](../api/python-repl-agent.md) ·
[Getting started](../user/getting-started.md)

`runwild` (terminal, default) or `runwild --web` (FastAPI + React). One UI per run.

## `Chat` (`host/chat.py`)

A single object in the host process; both UIs drive it with plain calls, there is no UI protocol.

* out: `events()` (async iterator from now on), `listen(fn)` (sync callbacks; take `snapshot()`
  and `listen()` in the same step to miss or repeat nothing), `snapshot()`.
* in: `answer`, `pause`, `resume`, `interrupt(kind, message)`, `begin_python(immediate)`,
  `run_python(code)`, `end_python`, `choose('retry'|'exit')`, `update_settings`, `exit`.
* `items` is the raw, full, append-only history pane (cells, `tell`, `ask`+answer, notices,
  `clear()` bars). With no UI attached `tell`s accumulate and asks wait.
* Output shows the hard-capped text (head streamed live, then marker and tail at cell end); the full
  output is only in `Out[n]` / host history. See also: [Plan: Per-output hard cap](../implemented-plans/output-hard-cap.md)
* After a compaction event each affected cell item gets `lines: [{stream, text, kept}]`; UIs grey
  the lines the model no longer sees. Everything above the last bar is grey too.

## Layout (both UIs)

Sidebar: state (`LLM`, `Python`, `pdb`, `human`; labels `retrying`, `compacting`,
`kernel restarting`; elapsed timer), usage in tokens (last call input/cached/output, totals,
context against `H` with a bar, compactions), session facts (`In [n]`, kernel epoch,
soft-timeout, network). History pane on the right. `human.tell` is cyan, `ask` yellow, answers
green; kernel output is plain, stderr red.

## Pause and interrupts

Ctrl-C (terminal) / Ctrl-C or Cancel (web) opens the pause prompt **and** holds the loop:

`Interrupt immediately (I) / at end of turn (E) / run Python (P) / Debug (D)>`

* `I`/`E`: ask for a message, send `HumanInterrupt`, release the hold. During an LLM call both
  mean "at the start of the next cell".
* `P`: with a cell running asks `immediately (I) / at end of turn (E)?` (`I` interrupts with the
  fixed text `Interrupted by the human to run Python`), otherwise starts Python mode at once.
* `D`: **Debug mode**, pdb at once with the human typing the commands (prompt `ipdb> `, one line per
  Enter, output streams into the cell). The loop stays held and the soft timer is paused for the whole
  session. With a cell running, pdb opens at its interrupted frame (as the soft timeout does; `c`/ESC continue
  the cell, `q` raises `BdbQuit`). Otherwise a human cell `import pdb; pdb.set_trace()` runs (visible to the
  model like any Python-mode cell); `c`, `q` or ESC end it and `q` shows no traceback. A model cell caught in
  `D` is the only model cell whose pdb the human answers; a human cell that hits `pdb.set_trace()` /
  `breakpoint()` always lands the human at the prompt. Limit: with the model sitting in its own pdb, `D`
  interrupts that cell and debugs from a fresh cell. See also: [Plan: Ctrl-C pdb](../implemented-plans/ctrl-c-pdb.md)
* ESC / Cancel: back out and release. Second Ctrl-C at the prompt: `Exit (E) the entire program or new session (N)` (web: a card with the same keys; a further Ctrl-C exits, ESC goes back). New session wipes the human pane and restarts the kernel; `new()` from the model does the same. See also: [Plan: new()](../implemented-plans/new-session.md)

**Python mode**: cells run in the same kernel and counter, shown to the model as ordinary
`In [n]:` cells; multi-line input follows IPython's own completeness check. ESC leaves it in one
press, discards unsubmitted input and hands control back to the model.

## Decision prompt

Retries exhausted, unknown LLM error, login required: a non-minimizable card (web) or one-line
prompt (terminal) with the error and Retry / Switch model… (opens Settings) / Exit.

## Settings

F12 (terminal) / sidebar button (web), from every state. A schema-driven editor over
`~/.runwild/config.yaml`; the typed definition in `host/config.py` generates the JSON Schema.
Terminal: tree form (`host/settings_form.py`) with inline edit, list add/delete, multi-line
strings (Ctrl-S saves), model name completion from the endpoint's `/models`. Web: `@rjsf/core`
with a model datalist. Secrets are `writeOnly`: masked, replaced only by typing a new value. Edits apply
immediately and are written to the local `./.runwild/config.yaml` if it exists (only keys that differ from the
global config, so secrets are never copied there), otherwise to `~/.runwild/config.yaml`. The editor never creates a
local file. See also: [Plan: System prompt and config](../implemented-plans/system-prompt-and-config.md). Fixed per session (network, gVisor, NFS, workspace,
container limits) are not editable here. A preamble edit applies at the next kernel restart.

## Terminal (`host/ui_terminal.py`)

`prompt_toolkit` full screen: a full-height sidebar (fixed fg/bg pair) and `│` border on the left;
the right column holds history, one-line message and prompt (`MESSAGE> ` for an `ask`, IPython
prompts in Python mode, pause/decision prompts). Asks are queued one by one with a count in the
sidebar. Short escape timeout for ESC vs Alt. PageUp/PageDown scroll. History text is sanitised for
display only (`render.clean`: ANSI dropped, `\r` resolved, tabs expanded); raw output stays in
`Chat.items`.

See also: [Plan: Terminal garble fix](../implemented-plans/terminal-garble-fix.md)

## Web (`host/ui_web.py`, `web/`)

Bound to `127.0.0.1`; a token generated at start is in the URL (and then a `SameSite=Strict`
cookie); HTTP and WebSocket without it are rejected, as are WebSockets from other origins. A
browser is opened at start-up, otherwise the URL is printed. Asks are cards with a minimize button;
minimized asks live in the sidebar. Reloading the tab rebuilds the view from `snapshot()`. Build
the frontend with `npm --prefix web install && npm --prefix web run build` (output `web/dist`).
Text output only.

## Prompt history (`host/prompt_history.py`)

Two recall kinds, shared by both UIs: `ask` (ask answers and the pause "message to the model") and
`python` (Python-mode cells); settings/debug inputs have none. One global store per kind,
`~/.runwild/history/<kind>.jsonl` (`{"t", "text"}` per line), loaded once per process, consecutive
duplicates and blanks dropped, capped at 2000 entries (file rewritten when it passes twice that);
disk errors are swallowed (fire-and-forget). Unrelated to the per-session audit `HistoryLog`.

* Terminal: `_PTHistory` adapts it to `prompt_toolkit`; the input buffer's history follows the mode.
  Up/Down recall (from the first/last line of a multi-line buffer), Ctrl-R incremental search via a
  `SearchToolbar`. Newline in the free-text boxes: Ctrl-J, or Shift+Enter on terminals that send it
  distinguishably (kitty/CSI-u, xterm modifyOtherKeys; plain terminals send a bare Enter).
* Web: `GET`/`POST /api/history/<kind>`; `web/src/useHistory.jsx` does Up/Down (caret on first/last
  line) and Ctrl-R (a `(reverse-i-search)` line above the textarea). Shift+Enter inserts a newline.

See also: [Plan: Edit history](../implemented-plans/edit-history.md)
