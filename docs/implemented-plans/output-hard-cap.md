# Plan: Per-output hard cap

## Problem / Goal

Output truncation only happens at compaction events (transcript passes `H`). Between events a
single cell (for example an `os.walk` over a big repo, `cat` of a large file, a verbose test run)
can add 100k+ tokens to the context and flood the terminal. Compaction then reacts afterwards, and
even at an event the newest output can get a cap of up to about `L`.

Goal: no single output can exceed a fixed ceiling `c`, from the moment it is produced. The same
capped text goes to the terminal/web UI and to the model.

See [Python-REPL Agent plan, section 6](../implemented-plans/python-repl-agent.md) for the
compaction design this extends.

## Design (all decided)

1. **Ceiling `c` is derived from the allocator.** `c = max_output_fraction * low_tokens *
   chars_per_token` chars. Default `max_output_fraction = 1/8` (7.5k tokens, 30k chars at the
   defaults). It scales with `L`.
2. **Allocator clamps to `c`.** `cap_i = min(c, max(floor, k * f(age_i)))`. `k` is still found by
   bisection so the transcript total reaches `L`; `k` may now exceed `c` (it is a scale, not a
   cap). The "everything fits, no caps" shortcut becomes "every cap is `c`". Monotone rule is
   unchanged: `new cap = min(previous cap, new cap)`.
3. **Hard cap at creation.** Every non-pinned output entry starts with `cap = c` instead of
   `None`. The existing middle-truncation (head fraction, line boundaries, stderr priority,
   `Out[n]` repr reserved first, marker `[... N lines, M chars truncated ...]`) does the cutting.
   The model's own code and pinned preamble entries are never truncated.
4. **Rendered form is stable.** The cap is a constant, so an output's rendering at creation never
   changes except at compaction events. The cache-stability rule from section 6 holds.
5. **Terminal and model see the same text.** The UI shows the capped rendering only (marker
   included), not the full output greyed out. Greying after compaction events keeps working for
   the further shrinking that compaction does on top of `c`.
6. **Full value stays retrievable** through `Out[n]`, `_` and the raw history on the host. No new
   mechanism.
7. **`h` default raised from 5 to 10.** With the ceiling in place, a flatter age curve keeps
   `L` used in long sessions instead of settling well under it. Rough check: 50 cells with
   `h = 5` gives a sum of `f` of about 12, so 12 * `c` = 360k chars against `L` = 240k chars; `h = 10`
   gives a comfortable margin.
8. **Everything is overridable in `~/.runwild/config.json`** under `compaction`:
   `max_output_fraction` (new), `h` (new default), plus the existing `high_tokens`, `low_tokens`,
   `idle_high_tokens`, `idle_seconds`, `floor`, `head_fraction`, `chars_per_token`. Nothing is
   hard-coded; the new field goes through `Config.schema()` so the settings UI picks it up.
   `H` and `L` defaults are unchanged.

## Detail for review at the plan gate

- **Streaming.** Output reaches the terminal as it is produced, but middle truncation needs the
  end of the output. Proposed: stream the head live up to `head_fraction * c`; after that, buffer;
  at cell end print the marker and the tail. The model only sees the final capped text, so this
  affects the UI only. If you prefer another behaviour (for example stop streaming after the head
  and print the marker immediately), change it here before implementation.
- If `max_output_fraction * L` falls below `floor`, the ceiling is `floor` (so `floor <= c`
  always holds).

## Implementation order

1. `host/config.py`: add `max_output_fraction` to `Compaction`; change `h` default to 10.
2. `host/transcript.py`: `allocate()` takes the ceiling and clamps; `compact()` takes and passes
   it; `Transcript` takes the ceiling and sets `e.cap = c` for new non-pinned output entries.
3. `host/loop.py`: compute `c` from the config and pass it to `Transcript` and `compact()`.
4. UIs (`host/ui_*`): show the capped rendering for outputs, with the streaming behaviour above.
5. Tests: allocator with the ceiling (clamp, monotone, `fits` unchanged); a 1M-char output is
   cut to `c` at creation in both the model rendering and the UI text.
6. Docs, then move this plan to `docs/implemented-plans/`.

## Files to change

| File | Change |
|---|---|
| `host/config.py` | New `max_output_fraction`; `h` default 10 |
| `host/transcript.py` | Ceiling in `allocate()`, `compact()`, initial `cap` on new output entries |
| `host/loop.py` | Derive `c` from config, pass it through |
| `host/ui_*.py` | Capped display and streaming behaviour |
| tests | Allocator and creation-time cap tests |

## Docs to update

- `docs/architecture/python-repl-agent.md`: output truncation / compaction section (hard cap).
- `docs/api/python-repl-agent.md`: `compaction` row in the config table (new key, new `h` default).
- `docs/architecture/human-ux.md`: UI shows the capped output; greyed lines only for compaction.
- `docs/implemented-plans/python-repl-agent.md`: "See also" link from section 6.
- `docs/implemented-plans/index.md`: link this plan once moved.
