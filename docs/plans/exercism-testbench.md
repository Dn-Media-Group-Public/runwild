# Plan: Exercism Testbench (runwild vs Claude Code)

Status: **draft for review.** Decisions marked *Decided* were agreed in the planning
session; items under "To confirm on review" are defaults I chose and need your OK.

## Problem / Goal

A small, pure-Python bench that solves N exercises from the Exercism Python track
with **runwild** and with **Claude Code** (each run separately, same model), then
scores both on pass/fail and compares token usage. Goal: see how much of the result
and cost comes from the harness, not the model.

Depends on [Plan: Python-REPL Agent](python-repl-agent.md) being implemented: the
bench imports its host loop and `Chat`.

## Design

### 1. Layout and isolation — *Decided*
- The bench is a Python package/script run **on the host** (which has the Docker
  socket runwild needs). Scoring itself needs no Docker: `pytest` in a venv.
- Each trial gets its **own fresh copy** of the exercise directory under a tmp dir.
  - runwild: that copy is the `/workspace` mount of a new jail (new container and
    kernel per trial; nothing carries over).
  - Claude Code: that copy is the `cwd` of `claude -p`, running unjailed with its
    normal tooling. This is a weaker sandbox than runwild's; accepted.
- Same Claude model on both sides (*Decided*): `--model` for Claude Code, and the
  model name at an OpenAI-compatible endpoint serving that same model for runwild.
  Both are required bench flags with no default in code.

### 2. Tasks — *Decided*
- Source: a pinned checkout of `exercism/python`; the commit hash is written into the
  results.
- Selection: a **seeded random sample** of N exercises (`--n`, `--seed`), the same
  list for both sides. `--repeats K` runs each exercise K times per side (K is a
  command-line flag, as is N).
- Prompt, identical text for both: the exercise's `.docs/instructions.md` (plus
  `instructions.append.md` if present), the stub file name, and "make the tests pass".
  The test file is visible in the workspace so the agent can run it itself.

### 3. Driving runwild — *Decided: import host loop + `Chat`*
- The bench creates the host loop and `Chat` in-process, with no UI attached.
- Preamble ask: the default preamble blocks in `human.ask("What would you like help
  with?")`; the bench answers it with the task prompt via `chat.answer(ask_id, text)`.
- Completion: the loop is autonomous and never ends by itself. A trial is **done when
  the model raises a further `human.ask`** (it is waiting for the human). This is a
  runwild-specific signal; see "To confirm" for the reply the bench gives.
- Timeout: `chat.interrupt(...)`, then tear down the container.
- Token stats: read from the per-call usage the loop already tracks for the sidebar
  (input / cached / output, call count).

### 4. Driving Claude Code
- `claude -p "<prompt>" --model <m> --output-format json` in the trial copy; usage
  (input, cache read, cache creation, output) and number of turns come from the JSON
  result. Done when the process exits. Timeout: kill the process.
- Permissions: see "To confirm".

### 5. Scoring — *Decided*
- After the trial ends (finished, timed out or errored), copy in the **pristine test
  file** over the workspace one (the agent may have edited it) and run `pytest` on it
  with the host's Python in a venv.
- Pass = pytest exits 0. Status per trial: `pass`, `fail`, `timeout`, `error`
  (harness crash, no result).
- Secondary metrics: wall time, tokens, calls/turns.

### 6. Tokens and limits — *Decided*
- Report **input, cached input and output separately**, plus call count; no single
  "total" is forced, because caching differs between the harnesses (runwild relies on
  automatic prefix caching, Claude Code on explicit breakpoints).
- A **bench-side wall-clock timeout per trial** (`--timeout`, default 15 min). There
  is no token budget and no cap inside runwild, matching its design.

### 7. Output
- One JSON line per trial in `results/<run-id>.jsonl`: harness, exercise, repeat,
  status, tokens (input/cached/output), calls, wall seconds, model, runwild commit,
  claude version, exercism commit, seed.
- A summary printed at the end and written to `results/<run-id>.md`: per-harness pass
  rate, mean/median tokens per trial (all trials and passing trials only), and a
  per-exercise table of the two sides side by side. With K>1, the pass count is shown
  as `k/K`.

### To confirm on review
1. **Later `ask` after the first:** the bench ends the trial on it, then discards the
   reply. Alternative: answer "No human is available; continue on your own." and keep
   going until the timeout, which changes the token comparison.
2. **Claude Code permissions:** `--permission-mode bypassPermissions` in the throwaway
   copy, so it is not stopped on prompts. It then runs unjailed with full access to the
   host as the same user; a weaker sandbox than the jail, and the only protection is
   that the cwd is a tmp copy.
3. **Run order and concurrency:** trials run **sequentially**, alternating harness per
   exercise, so API load and rate limits affect both equally. Parallel trials are out
   of scope.

## Implementation order

1. Exercise sampling and workspace preparation (checkout pin, seeded sample, prompt
   builder, tmp copy).
2. Scorer: pristine-test overwrite, venv, `pytest`, status mapping.
3. Claude Code driver (`claude -p`, JSON usage parsing, timeout).
4. Runwild driver (loop + `Chat`, answer the first ask, completion detection, usage
   read-out, teardown).
5. Runner: flags, sequential loop, JSONL output, summary.
6. Self-check: fake driver that "solves" or "fails" exercises, to test the scorer and
   summary without model calls; one real exercise per harness by hand.

## Files to change

| File | What |
|---|---|
| `bench/exercism.py` | pinned checkout, seeded sampling, prompt builder, workspace copy |
| `bench/score.py` | pristine-test overwrite, venv, `pytest` run, status |
| `bench/drivers/claude_code.py` | `claude -p` driver and usage parsing |
| `bench/drivers/runwild.py` | in-process loop + `Chat` driver and usage read-out |
| `bench/run.py` | CLI (`--n`, `--seed`, `--repeats`, `--timeout`, two model flags), runner, results |
| `bench/report.py` | summary table (markdown) |
| `tests/test_bench.py` | self-check with a fake driver |

## Docs to update

- `docs/architecture/` — a short page for the testbench (what it measures, how each
  harness is driven, scoring).
- On implementation: move this plan to `docs/implemented-plans/` and update its index.
- Any runwild doc that gains an in-process usage-stats accessor if one has to be added
  for this (flag it in the runwild architecture page; see the dependency above).
