# Plan: File tools in the model's Python library (`Read`, `Edit`, `Write`, `Glob`)

## Problem / Goal

The model edits files from the REPL with `open().write()`, `sed` or `subprocess`. That is
error-prone: whole-file rewrites lose content, and there is no guard against editing from a stale
view (outputs are truncated and compacted, so the model's picture of a file can be old).

Claude Code and opencode have `Read` / `Edit` / `Write` / `Glob` tools that the model has seen in
training. Goal: offer the same four as plain Python functions in `runwild`, so the trained
behaviour transfers and the API stays as simple as possible. **Fidelity to Claude Code's tool
names, parameter names, messages and errors is the design principle**; where Python forces a
deviation, it is listed below.

Pure library code in `runner/runwild.py`: no runner, host, RPC or transcript changes.

## Design (all decided with the user)

### Surface

```python
Read(file_path, offset=None, limit=None)                       # prints cat -n text, returns None
Edit(file_path, old_string, new_string, replace_all=False)     # prints a message, returns None
Write(file_path, content)                                      # prints a message, returns None
Glob(pattern, path=None) -> list[str]                          # returns, so it can be used in code
```

* Capitalised names (strongest trigger for trained behaviour); added to the default preamble import
  and `__all__`.
* `Read`/`Edit`/`Write` **print** Claude Code's result text and return `None`, because a returned
  string would show up escaped as `Out[n]: '…\n…'`. Errors are **raised** (exception type
  below) with Claude Code's wording.
* `Glob` **returns** a list of absolute path strings sorted by mtime, newest first. Not
  `.gitignore`-aware.
* No `Grep` and no `Bash` equivalent: the model has `rg` / `subprocess` / `!cmd`.

### Paths

Accepts anything: `os.path.expanduser`, then relative paths resolved against the kernel's cwd,
then `os.path.realpath`. The resolved path is the key of the read-state dict. Messages show the
path as the model passed it. (Claude Code requires absolute paths; this is a deliberate
relaxation.)

### Stale-read guard

Module-global dict `_read_state: {realpath: (mtime_ns, size)}` in `runwild.py`.

* Filled by a successful `Read` (also partial: any `offset`/`limit`), and updated after every
  successful `Edit` and `Write`.
* `Edit` and `Write` on an **existing** file raise
  `File has not been read yet. Read it first before writing to it.` if there is no entry, and
  `File has been modified since read, either by the user or by a linter. Read it again before
  attempting to write it.` if `(mtime_ns, size)` differ.
* `Write` to a path that does not exist needs no prior read.
* State lives in the kernel: untouched by `clear()` and compaction, lost on kernel restart (the
  model re-`Read`s). Edits made outside these functions are caught by the mtime check.

### `Read`

* `offset` is the 1-based first line, `limit` a line count, default `limit=2000`.
* Output is `cat -n` style: `f"{n:>6}\t{line}"`. Lines over 2000 chars are cut and marked
  `… [N chars truncated]`.
* If the file is longer than the window, a final line
  `[showing lines A-B of N; use offset/limit to read more]` is printed.
* Empty file: print `<system-reminder>`-free warning line `Warning: the file exists but is empty.`
  and still record it as read.
* Missing file: `FileNotFoundError("File does not exist.")`.
* Binary (NUL in the first 8 KiB, or not valid UTF-8): `ValueError("File appears to be binary and cannot be read as text.")`; nothing recorded. Images/PDFs are not supported (the model only
  sees text); the error tells it to use a Python library.
* A partial read satisfies the guard.

### `Edit`

* Exact string match against the file's text, with one normalisation: straight and curly quotes are
  treated as equivalent when searching. No other fuzzy matching and no "closest line" hint
  (explicitly decided).
* Errors (`ValueError`): `String to replace not found in file.`;
  `Found N matches of the string to replace, but replace_all is false. To replace all occurrences,
  set replace_all to true. To replace only one occurrence, please provide more context to uniquely
  identify the instance.`; `No changes to make: old_string and new_string are exactly the same.`
* Empty `old_string` is an error (use `Write` to create files).
* On success prints `The file {file_path} has been updated.` followed by a `cat -n` snippet of the
  changed region (a few lines of context), as Claude Code does.
* Preserves the file's newline style (LF/CRLF) and UTF-8; writes in place (keeps mode/ownership).

### `Write`

* Creates parent directories; overwrites if the file exists (guarded as above).
* Prints `File created successfully at: {file_path}` or `The file {file_path} has been updated.`
  (+ snippet of the beginning), updates `_read_state`.

### Small defaults the plan fixes (flag in review if you disagree)

* Everything stays in `runner/runwild.py` (single file the container already ships); no new module.
* Exception types: `FileNotFoundError` for missing files, `ValueError` for everything else
  (including the guard errors), message text only is what the model reads.
* No atomic write (temp file + rename), to keep ownership/mode and NFS behaviour simple.

## Implementation order

1. Add the helpers and the four functions to `runner/runwild.py`; extend `__all__`, the module
   docstring and the `Chat`-style docstrings (the model learns from `help(...)`).
2. Add the unit tests (`tests/test_file_tools.py`): import `runwild` directly, use `tmp_path` and
   `capsys`; cover uniqueness / `replace_all`, quote normalisation, guard (not read, modified since,
   partial read, new file), CRLF preservation, binary/missing, `Read` windows and truncation, `Glob`
   ordering, relative-vs-absolute path equivalence.
3. Add one runner-level test in `tests/test_runner.py` running a `Read` → `Edit` cell through the
   kernel and checking the output text.
4. Update `DEFAULT_PREAMBLE` in `host/config.py`.
5. Update docs (below), move this plan to `docs/implemented-plans/`.

## Files to change

| File | What changes |
|---|---|
| `runner/runwild.py` | `Read`, `Edit`, `Write`, `Glob`, `_read_state`, helpers; `__all__`, docstring |
| `host/config.py` | `DEFAULT_PREAMBLE` imports the new names |
| `tests/test_file_tools.py` | new: unit tests |
| `tests/test_runner.py` | one kernel-level test |
| `docs/plans/file-tools.md` → `docs/implemented-plans/file-tools.md` | moved on completion |
| `docs/implemented-plans/index.md` | link the new plan |

`tests/test_agent.py` pins its own `PRE` constant, so it is unaffected by the default preamble.

## Docs to update

* `docs/api/python-repl-agent.md`: add the four functions to the "Python API in the container"
  table (signatures, print-vs-return, error behaviour, the guard) and update the default preamble
  sentence. See also link to this plan.
* `docs/architecture/python-repl-agent.md`: short "File tools" section (design principle, guard
  state is kernel-local and survives `clear()`/compaction), and the `Transcript` preamble example.
  See also link to this plan.
