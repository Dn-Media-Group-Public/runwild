# Plan: Terminal UI garbling (history bleeds into sidebar, black-on-black sidebar)

## Problem / Goal

In terminal mode (`host/ui_terminal.py`) the history pane's text runs into the sidebar, and the
sidebar shows black text on a black background. Make the layout hold on any terminal and any
output content. Bugfix: no architecture change.

## Analysis

Layout: `VSplit([sidebar (width 34, style bg:#202020), Window(width=1, "│"), history])`. The
history is `FormattedTextControl(render_items(chat.items))`, `wrap_lines=True`.

**Ruled out: raw control characters.** `Chat.cell_output` stores unfiltered output in
`items[].chunks`. ANSI stripping in `Entry.add` only affects the model's transcript, not the
display. But prompt_toolkit's `Char` renders `\r`, `\x1b`, `\x08`, `\t` as `^M`, `^[`, `^H`,
`^I` (checked, 3.0.53), so they never reach the terminal as cursor moves. They do render as
ugly `^[[31m` noise, though.

**Cause A (black on black, near-certain).** `sidebar = Window(..., style="bg:#202020")` sets a
background but no foreground. Unstyled fragments (`("", ...)`, `("bold", ...)`) use the
terminal's default foreground. On a light-theme terminal, or one whose default fg is black,
that is black on #202020. The `fg:#808080` hint lines are fine; everything else is not.

**Cause B (history running into the sidebar, probable, not yet reproduced).** prompt_toolkit
positions each cell by its own width table (`wcwidth`). If the terminal disagrees on a
character's width (emoji, ZWJ sequences, variation selectors U+FE0F, some CJK/box
symbols, zero-width chars), every later cell on that row lands off by one or more columns.
Tool output and model text contain these often. The row then overflows past the history
window, or the right-hand border shifts, and the history appears to run into the sidebar.
Because the sidebar is redrawn at full width on the same rows, the sidebar colouring breaks
too.

**Cause C (possible).** `get_cursor_position` returns `Point(0, n)` where `n` counts `\n`
over the unwrapped text. With `wrap_lines=True`, a wrapped long line makes the real row
count larger than `n`, so the "follow the tail" scroll is off. This causes mis-scrolling,
not column bleed, but it would look broken alongside A and B. Needs checking, not assumed.

**Cause D (prompt spans the full width, layout, certain).** The layout is
`HSplit([VSplit([sidebar, │, history]), message, input])`, so the message line and prompt are
siblings of the whole VSplit and run under the sidebar by construction. This is a layout choice,
not a rendering glitch. The prompt should live in the right-hand column only.

**Whole screen scrolled up (probable, same root as B).** A full-screen prompt_toolkit app
never emits more rows than the terminal has, unless the terminal wraps a line itself. A row
containing a character the terminal draws wider than prompt_toolkit expects wraps at the
last column, which scrolls the screen by one row per occurrence. A wrong terminal size
(for example a stale size after a resize) would give the same symptom, so the repro test
also asserts that the output never exceeds `rows` lines.

## Design

1. **Reproduce first** (no code change): in `tests/test_terminal.py`-style harness, render
   `TerminalUI` to a `Vt100_Output` on a `StringIO` (or add `pyte` as a dev dependency) at 80x24
   with items containing: emoji, ZWJ sequences, `\r` progress bars, `\x1b[31m` colour, tabs,
   100+ char lines. Assert that column 34 (the sidebar) and the `│` column are identical on
   every row. This decides whether B and C are real.
2. **Fix D:** change the layout to
   `VSplit([sidebar, Window(width=1, char="│"), HSplit([history, message, input])])`. The
   sidebar and border then span the full height and the prompt sits under the history only.
   `focused_element=self.input` is unchanged. The prompt width shrinks by 35 columns, so the
   long mode prompts ("Interrupt immediately (I) / at end of turn (E) / run Python (P)> ")
   wrap on narrow terminals; `wrap_lines=True` on the input already handles that.
3. **Fix A:** give the sidebar an explicit foreground: `style="bg:#202020 fg:#d0d0d0"`. Check
   the `ask`/`tell` colours still read on the default background (they use ANSI named colours,
   so the terminal theme controls them).
4. **Sanitise display text** in `render_items` (not in `Chat`, which keeps raw output for
   the web UI): strip ANSI with `transcript.ANSI`, resolve `\r` (keep text after the last `\r`
   per line, as a terminal would), expand tabs to 8 columns. Removes the `^[[31m` noise.
5. **Fix B (if reproduced):** normalise width-ambiguous characters in the same sanitiser: drop
   U+200B/U+200D/U+FE0F/U+FE0E, and replace characters where `wcwidth` is 0 or -1 and that
   are not combining marks with `?`. Keep emoji as they are unless the repro shows the terminal
   disagrees, then replace with `?`. This is a display-only change and never touches the
   transcript.
6. **Fix C (if reproduced):** compute the cursor row from wrapped line count (`wcwidth`
   aware, using the history window's `render_info.window_width`), or set the scroll to
   `Window.vertical_scroll` end instead of faking a cursor.

## Implementation order

1. Repro test (step 1), commit to `tests/test_terminal.py` as a failing test for what reproduces.
2. Layout change (D) and sidebar foreground (A).
3. Sanitiser in `render.py` (step 4), then B and C only if step 1 shows them.
4. Re-run `tests/test_terminal.py` and `tests/test_transcript.py`.

## Files to change

| File | Change |
|---|---|
| `host/ui_terminal.py` | prompt/message moved into the right column; sidebar `style` gets an explicit fg; cursor row calc if C is real |
| `host/render.py` | display sanitiser (ANSI, `\r`, tabs, width-ambiguous chars) |
| `tests/test_terminal.py` | render-to-screen test asserting the sidebar/border columns are intact |

## Docs to update

`docs/architecture/human-ux.md`, Terminal section: note that history text is sanitised for
display (raw output stays in `Chat.items`), and the sidebar has a fixed fg/bg pair.

## Open questions for you

- Which terminal emulator and theme (light or dark)? That confirms A and tells me whether to
  expect B.
- Roughly what was on screen when it garbled (progress bars, emoji, long unbroken lines, wide
  tables)? One concrete example would let me skip guessing in step 1.
- Note: `host/render.py` and `web/src/App.jsx` have uncommitted changes (ask/answer rendering)
  unrelated to this plan. The sanitiser edit to `render.py` will sit on top of them.
