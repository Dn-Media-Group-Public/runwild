# Plan: Command history (arrow up/down, Ctrl-R) and multiline editing for text prompts

## Problem / Goal

Every full-text prompt the human types into — the `ask` answer box, the "message to the model"
box shown when pausing, and the Python-mode cell input — currently has no recall: no arrow-up/down
to previous entries, no Ctrl-R incremental search, and (for the two free-text boxes) no way to
enter a newline at all, since Enter always submits. The Python-mode input already behaves like a
real IPython multi-line cell (`TransformerManager().check_complete`); that part needs no change,
only the missing history feature.

Goal: real IPython-style history recall (arrow up/down, Ctrl-R) on all three prompt kinds, in both
the terminal UI and the web UI, backed by one shared on-disk store so the two front-ends see the
same history; plus a way to insert a newline in the two free-text boxes.

## Design (decided with the user)

* **Two history kinds, not three.** `ask` covers both the `ask`-answer box and the "message to the
  model" box shown on pause/interrupt (both are free-text messages to the model/human loop, same
  shape); `python` covers Python-mode cells in both UIs. Settings-field editing (`edit` mode) keeps
  no history — it edits a single typed value, not a conversation. *(Flag if you'd rather split `ask`
  into two.)*
* **Storage: one shared class on the host, global per kind, persisted to disk, fire-and-forget.**
  New `host/prompt_history.py`:
  * `PromptHistory(kind)` — `kind` is `"ask"` or `"python"`. Backing file
    `~/.runwild/history/{kind}.jsonl`, one JSON object per line: `{"t": time.time(), "text": text}`.
    Loaded once into memory per process (`PromptHistory.get(kind)` is a process-wide singleton per
    kind, loads lazily).
  * `append(text)`: no-op for blank text or an exact repeat of the last entry (readline-style
    de-dup); otherwise appends in memory and best-effort appends a line to the file (`except
    OSError: pass` — this is fire-and-forget, never raises into a UI handler).
  * `list()`: in-memory entries, oldest first.
  * A fixed cap (e.g. 2000 entries/kind): trimmed in memory on load and on append; the file itself
    is rewritten (keep only the last `cap` lines) the first time it is loaded past
    `2 * cap` lines, so it doesn't grow forever.
  * Global across sessions and across both UIs, as decided — not per-session, not per-sandbox.
  * No connection to `HistoryLog` (`host/history.py`): that is the per-session audit log in
    `~/.runwild/sessions/.../history.jsonl`, a different thing kept as is.

* **Terminal UI (`host/ui_terminal.py`):**
  * A thin adapter `class _PTHistory(prompt_toolkit.history.History)` wraps a `PromptHistory`:
    `load_history_strings()` → `reversed(ph.list())`, `store_string(s)` → `ph.append(s)`.
  * `self.input` (the single reused `TextArea`) gets its `buffer.history` attribute switched to the
    right `_PTHistory` instance whenever the mode changes to `idle`/`pause_msg` (kind `ask`) or
    `python` (kind `python`); unused in `settings`/`edit`.
  * Arrow up/down need no new key bindings: `prompt_toolkit`'s own `Buffer.auto_up`/`auto_down`
    (already bound to Up/Down by `load_basic_bindings`) already fall through to
    `history_backward`/`history_forward` when the cursor is on the first/last line of a multi-line
    buffer — exactly the IPython-terminal behaviour wanted. We only had no `history` object
    attached.
  * Ctrl-R: `TextArea(..., search_field=SearchToolbar())`, one shared `SearchToolbar` added to the
    layout right above `self.input` (it is itself a `ConditionalContainer`, invisible except while
    searching, so it costs no screen space otherwise). This enables `prompt_toolkit`'s built-in
    `c-r` / `c-g` / accept-on-Enter incremental search for free (`load_emacs_search_bindings`,
    already part of the default key bindings loaded by `Application`).
  * On submit (the existing `enter` handler, for `idle`, `pause_msg`, `python`), call
    `self.input.buffer.history.append_string(text)` explicitly — we read `self.input.text` and
    clear it ourselves rather than using `Buffer.validate_and_handle()`, so this doesn't happen
    automatically.
  * Newline insertion in free-text boxes (`idle`'s ask-answer, `pause_msg`): Shift+Enter inserts
    `"\n"`, as decided — matching the web UI's existing Shift+Enter behaviour. `prompt_toolkit`
    reports this key as `"s-enter"` when the terminal/terminfo supports distinguishing it (modern
    terminals with a `kitty`/xterm-modifyOtherKeys-style protocol do; some older terminals do not,
    in which case Shift+Enter is indistinguishable from plain Enter and silently submits instead —
    a terminal limitation, not something to work around here). New binding:
    `@kb.add("s-enter", filter=m("idle", "pause_msg"))` inserts a newline at the cursor.
  * The prompt hint text (`_prompt()`) for `idle`/`pause_msg` gains a short suffix, e.g.
    `"(waiting; Ctrl-C to interrupt, Shift+Enter for newline) "`, so the key isn't undiscoverable.

* **Web UI:** same two kinds, same backing store, read via a small REST endpoint and written
  fire-and-forget:
  * `GET /api/history/<kind>` → `{"entries": [...]}" (oldest first), kind in `{"ask", "python"}`,
    else 404. Guarded by the existing token middleware like every other route.
  * `POST /api/history/<kind>` with `{"text": ...}` → `chat`-independent, calls
    `PromptHistory.get(kind).append(text)`, returns `{}`. Fire-and-forget from the browser's point
    of view (the call is awaited for the HTTP round trip but the result is ignored; no UI state
    depends on it succeeding).
  * New `web/src/useHistory.js`: a small hook `useHistory(kind)` used by `AskCard`, `PauseCard`'s
    message `<textarea>`, and `PythonCard`:
    * Fetches the entry list once (on mount).
    * Tracks a local cursor into `[...entries, draft]`; ArrowUp moves to the previous entry only
      when the caret is on the textarea's first line (mirrors `auto_up`'s "top line" rule, checked
      via `selectionStart`/`value.indexOf("\n")`); ArrowDown mirrors that for the last line, falling
      back to the saved draft once past the newest entry.
    * Ctrl-R opens an inline reverse-search affordance (a one-line `(reverse-i-search)\`query\`:
      match` replacing the textarea's first line while active, same look prompt_toolkit gives);
      typing refines the query against the full entry list (most recent match), repeated Ctrl-R
      cycles to the next older match, Enter accepts into the textarea, Escape restores the text from
      before the search started.
    * On submit, the existing send handlers also call the hook's `commit(text)`, which both resets
      the local cursor and fires `POST /api/history/<kind>`.
    * Shift+Enter already inserts a newline in all three web textareas (existing behaviour) — no
      web-side change needed there, only matched on the terminal side (see above).

## Small defaults the plan fixes (flag in review if you disagree)

* Cap: 2000 entries per kind, consecutive-duplicate de-dup, no cross-kind merging.
* No UI/settings toggle to disable history; it's always on (nothing secret passes through either
  prompt kind that isn't already visible in the transcript).
* `host/prompt_history.py` is new rather than folding into `host/history.py`, because the two have
  different lifetimes and shapes (per-session audit trail vs. global recall store) despite the
  superficial JSONL similarity.

## Implementation order

1. `host/prompt_history.py` + `tests/test_prompt_history.py` (load/append/dedupe/cap/file rewrite,
   two independent kinds, survives "restart" by constructing a fresh instance against the same
   directory).
2. Terminal: `_PTHistory` adapter, `SearchToolbar` in the layout, buffer-history switching on mode
   change, `append_string` on submit, Shift+Enter newline binding, prompt hint text. Extend
   `tests/test_terminal.py`: type something, submit, reopen the same prompt kind, Up recalls it;
   Ctrl-R finds an older entry; Shift+Enter inserts a literal newline without submitting.
3. Web: the two REST routes in `host/ui_web.py`; extend `tests/test_web.py`.
4. Web: `web/src/useHistory.js` and wiring into `AskCard`, `PauseCard`, `PythonCard` in
   `web/src/App.jsx`; a Playwright test if `tests/` has a place for one (check existing web test
   setup — `pyproject.toml` lists `playwright` as a test dependency but no test file uses it yet; if
   there is none, add `tests/test_web_e2e.py` for this, otherwise it's manual-only for the web
   front-end JS behaviour).
5. Docs: update `docs/architecture/human-ux.md` (history is shared/global/on-disk, two kinds,
   Shift+Enter for newline in both UIs); move this plan to
   `docs/implemented-plans/` and link it from `docs/implemented-plans/index.md`.

## Files to change

| File | What changes |
|---|---|
| `host/prompt_history.py` | new: `PromptHistory` (load/append/list/cap/dedupe, JSONL on disk, process-wide singleton per kind) |
| `tests/test_prompt_history.py` | new: unit tests |
| `host/ui_terminal.py` | `_PTHistory` adapter; `SearchToolbar` in the layout; switch `self.input.buffer.history` on mode change; `append_string` on submit; Shift+Enter newline binding in `idle`/`pause_msg`; prompt hint text |
| `tests/test_terminal.py` | extend: history recall, Ctrl-R, Shift+Enter newline |
| `host/ui_web.py` | `GET`/`POST /api/history/<kind>` |
| `tests/test_web.py` | extend: the two routes |
| `web/src/useHistory.js` | new: arrow recall + Ctrl-R inline search hook |
| `web/src/App.jsx` | wire the hook into `AskCard`, `PauseCard`, `PythonCard` |
| `docs/architecture/human-ux.md` | document history (kinds, storage, keys) |
| `docs/plans/edit-history.md` → `docs/implemented-plans/edit-history.md` | moved on completion |
| `docs/implemented-plans/index.md` | link the new plan |

## Decisions from review

* Shift+Enter (not Alt+Enter) inserts a newline in the terminal's ask/pause-message boxes, matching
  the web UI.
* `ask` and `pause_msg` share one history kind (`"ask"`), as drafted.
* Implementation is deferred to a separate session; this plan is left in `docs/plans/` until then.
