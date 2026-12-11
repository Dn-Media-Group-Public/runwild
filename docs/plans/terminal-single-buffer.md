# Plan: terminal history + input as one BufferControl

## Problem / Goal

In `host/ui_terminal.py` the history pane (`Window(FormattedTextControl)`) and the input (`TextArea`) are two
widgets. The unfinished line (prompt + typed text) is therefore drawn by two code paths that must be kept in
sync by hand: colours, newlines between the last output and the prompt, and the wrapped-height estimate
(`_rows_used`, `_cursor`, `_cursor_tail`). Multi-line prompts (`human.ask("a\nb")`) only work through a
workaround (all but the last prompt line pushed into the history, the last line used as `BeforeInput`).

Goal: history, prompt and input are **one document in one window**, so the screen behaves like a terminal / IPython
session: output is appended, the prompt is the unfinished last line, the cursor sits right after it, and
Enter commits. The sidebar stays a separate fixed pane.

Interim state (already implemented as a bugfix): `render_items` has no trailing newline and separates blocks with
one blank line; `_live()` returns the single `(style, text)` of the unfinished line; `_lines` puts all but its last
line in the history, `_prompt` returns the last line with the same style. This plan replaces that.

## Design

### One buffer, protected prefix

- `Buffer` text = `history_text + prompt_text + input_text`. `self.input_start` = offset where the editable
  part begins (just after the prompt).
- A `Buffer` subclass (`TermBuffer`) refuses any edit that touches text before `input_start`: override
  `insert_text`, `delete`, `delete_before_cursor`, `transform_region`, `set_document`, and clamp
  `cursor_position >= input_start` (Home / Ctrl-A / Left stop at the prompt).
- The history part is replaced **only by the UI**, through `TermBuffer.set_view(history, prompt)`:
  it swaps the prefix, keeps the typed text, and keeps the cursor at the same offset relative to `input_start`.
  It is called on every `Chat` event (the existing change hook that already triggers redraw), only when the
  rendered prefix actually changed.

### Styling

- `render_items` / `_live` still produce `(style, text)` fragments. A `Processor` (`FragmentProcessor`) looks up
  the fragments covering each line by offset and applies their styles for `[0, input_start)`; the input part is unstyled.
  (A lexer is not suitable: styles come from state, not syntax.)
- Grey (above a `clear()` bar / not seen by the model) stays a fragment style.

### Layout, scrolling

- A single `Window(BufferControl(buffer, input_processors=[FragmentProcessor, ...]), wrap_lines=True)` replaces
  `self.history`, `self.input` and `self.message`/`self.search` stay (search toolbar for Ctrl-R).
- Following the tail is native: the cursor is at the end, prompt_toolkit scrolls to keep it visible.
  Delete `_rows_used`, `_cursor`, `_cursor_tail` and the `get_vertical_scroll` lambda.
- PgUp/PgDn: scroll with `window.vertical_scroll`; any key that edits snaps back (`self.scroll = None` equivalent:
  move cursor to end). While scrolled up, `set_view` must not move the viewport.
- The `height` of the window becomes `Dimension()` (fills the pane); the input is at the bottom when the history
  is longer than the screen and directly after the history otherwise (native buffer behaviour).

### Modes

- Every mode keeps its prompt string; `_live()` is the only place that builds it. Read-only modes (`pause`,
  `python_when`, `decision`, `exit`, `settings`, `python_busy`, `idle` without ask) set `buffer.read_only` through the
  existing `Condition`, as the `TextArea` does today.
- Settings / edit mode: `set_view` with the settings form as the "history" and an empty prompt.
- Multi-line input (`python`, `edit`): continuation prefix `   ...: ` via `get_line_prefix`, but only for lines
  after the one containing `input_start`.
- Prompt text may contain newlines; no special handling is needed.

### History recall and completion

- Up/Down/Ctrl-R operate on the **input region only**: `TermBuffer.history_search`/`load_history_*` work on
  `text[input_start:]`; on recall, replace the region and keep the prefix. Simplest: keep the existing `_PTHistory`
  and wrap `Buffer.history_forward/backward` plus `_working_lines` so the prefix is stripped on load and re-added
  on display. Spike this first; it is the riskiest part.
- Completer (`WordCompleter`) gets `document.text_before_cursor` limited to the input region: wrap the completer to
  slice the document.
- Shift+Enter / Ctrl-J newline binding unchanged.

### Submit

- Enter handler reads `buffer.text[input_start:]` instead of `input.text`. After handling, the typed text is dropped
  by the next `set_view` (the answer reaches the history via the cell output, as today; nothing is committed into
  the history by the UI).

## Implementation order

1. Spike `TermBuffer` + `FragmentProcessor` in isolation (tests: edits before `input_start` are rejected, cursor
   clamps, `set_view` preserves typed text and relative cursor, wrapped prompt lines).
2. Spike history recall and completion on the input region (decide wrapping vs. buffer subclass).
3. Swap the layout in `TerminalUI.__init__`; port `_bindings` and every `self.input.*` use (`text`, `buffer`,
   `document`) to a small facade (`self.typed` property, `self.set_typed(text)`).
4. Remove `_rows_used`, `_cursor`, `_cursor_tail`, `self.scroll` handling replaced by window scrolling.
5. Port settings view and edit mode.
6. Manual pass through every mode (idle ask incl. multi-line and wrapped prompts, pause, python multi-line, debug,
   decision, exit, settings) at narrow and wide terminal sizes.

## Files to change

| File | Change |
|------|--------|
| `host/ui_terminal.py` | New `TermBuffer`, `FragmentProcessor`; single window; facade for typed text; delete height/cursor estimators |
| `host/render.py` | unchanged (already newline-clean); possibly return offsets for fragments |
| `tests/test_terminal_buffer.py` (new) | protected-prefix, `set_view`, recall-in-region tests |
| `tests/test_agent.py` | adjust if it touches `ui.input` / history pane internals |

## Docs to update

- `docs/architecture/human-ux.md`: terminal UI section (single buffer, protected prefix, prompt model);
  add a "See also" link to this plan once implemented.

## Risks

- prompt_toolkit's `Buffer` is not designed for a read-only prefix; every mutating entry point must be covered
  (the spike in step 1 enumerates them). Fallback: keep the two-widget layout and the current `_live()` model.
- Rebuilding the buffer text on each chat event for very long sessions: the prefix is rebuilt only when it
  changes, but `set_document` is O(n). If it shows up in profiling, cache fragment offsets and update incrementally.
