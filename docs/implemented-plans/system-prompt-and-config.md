# Plan: Project-local config override and a default preamble that shows CLAUDE.md / AGENTS.md

## Problem / Goal

Config comes only from `~/.runwild/config.yaml`, so per-project settings (model, preamble, limits)
cannot be set without touching the global file. The default "system prompt" (the `preamble`) also
tells the model nothing about the project it is working in, although projects commonly carry
`CLAUDE.md` / `AGENTS.md` instructions.

Goal: (1) an optional `./.runwild/config.yaml` deep-merged over the global config; (2) the settings
editor saves to the project file when one exists; (3) the default preamble shows `CLAUDE.md` /
`AGENTS.md` to the model via `Read()`; (4) all defaults live in one packaged `config.yaml`
instead of being scattered through the Python code.

## Design (decided with the user)

### Packaged defaults

* New file `host/config.yaml`, shipped as package data (`[tool.setuptools.package-data]
  host = ["config.yaml"]` in `pyproject.toml`), read with `importlib.resources`. It is the single
  source of every default: all current `Field(<default>)` / `= Auth()` / `= Compaction()` values,
  `softtimeout`, `system_prompt`, `summarizer.prompt`, `defaults.*`, and the new default `preamble`.
* Removed from `host/config.py`: `SYSTEM_PROMPT`, `SUMMARY_PROMPT`, `DEFAULT_PREAMBLE` and every
  field default. The pydantic models keep types and `description=` (the JSON Schema for the editors
  is generated from them, unchanged) but have no defaults, so a field missing from the merged dict
  is a validation error. This makes the packaged file the one place a default can come from.
* `llm.model` has no default and is therefore absent from the packaged file; it must still come
  from the global or local file (so the global file is still required, as today).
* Long strings (prompts) are stored as JSON strings in `config.yaml`; the preamble as a list of
  strings. Nothing else in the repo may duplicate a default (grep for the old constants and for
  hardcoded copies, e.g. in `cli.py`, `launch.py`, `loop.py`, the web UI).

### Config layering

* Lowest: packaged `host/config.yaml` (defaults, above).
* Base: `~/.runwild/config.yaml` (`CONFIG_PATH`, unchanged, still required).
* Override: `.runwild/config.yaml` in the process's cwd at startup (the "local file"). Optional.
* Merge: **deep merge** of the raw JSON dicts, packaged < global < local — dicts merge recursively; lists
  and scalars are replaced wholesale (so a local `preamble` replaces the global list; a local
  `{"llm": {"model": "x"}}` keeps the global `llm.base_url` and `llm.auth`). The result is
  validated as `Config`. Not shallow `dict.update` (decided: shallow would drop `llm.auth`).
  `host/config.py` already has `_merge(base, new)` used by `Config.update`; reuse it if it has
  these semantics, otherwise fix it to. Caveat: today's `_merge` skips empty-string
  `api_key`/`client_secret` ("unchanged" for the editor). File layering must not skip them — split
  into a plain `deep_merge` for layering and keep the secret rule only for editor edits.
* Secrets stay global unless a project deliberately overrides them. `tokens.json` is unaffected.

### Edit window (F12 / web sidebar) save semantics

* It edits the merged config (as today, via `Config.update` / `public_json`).
* Save target: the local file **if it exists**, otherwise the global file. The editor never
  creates a local file.
* Saving to the **global** file: unchanged (write the full config).
* Saving to the **local** file: write only the leaf keys whose value differs from the global
  config, as a nested dict (small recursive diff of `model_dump()` against the validated
  packaged+global config, i.e. the merge without the local layer). Consequences, documented:
  * secrets and unchanged values are never copied into the project directory and keep following
    later global edits;
  * a key edited back to the global value drops out of the local file;
  * a global key cannot be "deleted" locally; lists are written whole when they differ.
* Existing behavior kept: the blanked-secret (`writeOnly`) edit means "unchanged"; the local file
  is written 0600 like the global one (atomic temp + replace).
* Fixed-per-session settings remain non-editable; preamble edits still apply at next kernel restart.

### Default preamble

The default `preamble` (now in `host/config.yaml`) becomes three cells:

1. `from runwild import human, softtimeout, clear, Read, Edit, Write, Glob; import os; clear()`
2. `for f in ("CLAUDE.md", "AGENTS.md"):` — `if os.path.exists(f): Read(f)` (cwd only, no parent
   walk, no `~/.claude`; decided). Output lands right after `clear()`, before any `ask`.
3. `await human.ask("What would you like help with?")`

Notes / caveats to record in docs:

* This is plain Python in config, visible to the model as ordinary cells; no new host code.
* Anyone who sets a custom `preamble` (global or local) does not get the CLAUDE.md reading unless
  they include equivalent cells.
* `Read` defaults to 2000 lines with long lines cut; that is the intended cap for these files.
* `clear()` takes effect when its cell ends, so the `Read` output must be in a **later** cell than
  `clear()` (hence separate cells 1 and 2). Verify while implementing that the preamble copy
  retained by `clear()` includes cells 1–3 and that the Read output survives.
* `Read` records the file's mtime/size, so the model can `Edit` CLAUDE.md without re-reading.

## Implementation order

1. Create `host/config.yaml` from the current Python defaults (values identical, except the new
   preamble); add package-data to `pyproject.toml`. Strip all defaults and the three constants
   from `host/config.py`.
2. `host/config.py`: add `LOCAL_CONFIG_PATH = Path.cwd() / ".runwild" / "config.yaml"` (resolved at
   load time, not import time); make `Config.load` read packaged defaults, global, then local if
   present, deep-merge, validate. Remember in the config object which file is the save target (`_path` = local if it
   exists else global) and keep the global dict for diffing.
3. `host/config.py`: `Config.save` / `update`: when the target is the local file, write the diff
   against global (new helper `_diff(base, new)`); otherwise unchanged.
4. Grep the repo for the removed constants / duplicated defaults; check `host/cli.py` / `launch.py` for other uses of `CONFIG_PATH` or `Config.load(path)` and the
   `RUNWILD_HOME` env override; keep them working.
5. Test: a small `test_*.py` for packaged defaults loading (equal to the old values), deep merge, diff-on-save (local exists / not), and that secrets
   are not written to the local file.
6. Run the app and confirm the transcript shows CLAUDE.md after the cleared preamble.
7. Docs.

## Files to change

| File | What changes |
|---|---|
| `host/config.yaml` (new) | all defaults, incl. prompts and the new default preamble |
| `pyproject.toml` | package-data for `host/config.yaml` |
| `host/config.py` | drop all defaults + prompt constants; packaged/global/local layered `load`, `deep_merge`, `_diff`, save-target logic |
| `host/cli.py`, `host/launch.py` | only if they hardcode `CONFIG_PATH` (check) |
| `tests/test_config_layering.py` (or beside existing tests) | merge, diff-save, secret-not-copied |

## Docs to update

| File | Section |
|---|---|
| `docs/api/python-repl-agent.md` | `~/.runwild/config.yaml`: add packaged defaults file, local override, deep-merge rule, new default preamble |
| `docs/architecture/python-repl-agent.md` | preamble paragraph: new default cells (clear + Read CLAUDE.md/AGENTS.md) |
| `docs/architecture/human-ux.md` | settings editor: save target (local if it exists else global) and diff-on-save |
| `docs/implemented-plans/index.md` | link this plan once implemented (move to `docs/implemented-plans/`) |

Each updated section gets a "See also" link to this plan, per project rules.
