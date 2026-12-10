# Plan: Workspace Virtualenv for Model-Installed Packages

Status: **implemented** (activation env is image `ENV` in `sandbox/Dockerfile` rather than `host/launch.py`, so `PATH` expands against the image's). All decisions below were agreed in the planning session; no open questions.
Amends [python-repl-agent.md](python-repl-agent.md) (sections 1, 10 and question 16).

## Problem / Goal

Many distros forbid system-wide `pip install` (PEP 668), and the container's root
filesystem may be read-only or the runner non-root. A model running
`os.system("pip install numpy")` would fail or land somewhere the kernel does not
see. Packages the model installs should also be cached between sessions, like the
source files in the workspace.

Goal: a writable virtualenv in the workspace that is always active — for the kernel
and for every process it spawns — so `pip install x` followed by `import x` works
and survives across sessions.

## Design

### 1. Location — *Decided*
- `/workspace/.runwild/venv`. Namespaced so it never clashes with a project's own
  `.venv`; `.runwild/` is also the home for other cached runwild state later.

### 2. Layout — *Decided*
- Created with `python -m venv --system-site-packages`, using the image's Python.
- The kernel runs from the venv's `python`. It sees `ipykernel` and the runner
  (installed in the image) through system site-packages; the model's `pip install`
  goes only into the venv.

### 3. Creation — *Decided*
- The kernelrunner entrypoint creates the venv **if missing**, before starting the
  kernel. It runs inside the container with the container's Python, so the venv
  matches the image. No network needed (`--system-site-packages`, no pip bootstrap
  beyond `ensurepip`).
- The runner also writes `/workspace/.runwild/.gitignore` containing `venv/`, so only
  the venv is ignored (other future `.runwild/` state is not). The project's own
  `.gitignore` is never edited.
- A kernel restart (question 8 of the main plan) reuses the existing venv.

### 4. Staleness — *Decided: fail loudly*
- At startup the runner checks that `venv/bin/python` runs and that its version
  matches the image's Python. If not (e.g. the image's Python was upgraded), the
  runner **exits with a clear error and does not touch the venv**.
- The host shows the error in the decision prompt (main plan 8.5); the human deletes
  `/workspace/.runwild/venv` (or fixes the image) and retries.

### 5. Activation — *Decided: env plus rc hooks*
- **Container env** at `docker run`: `VIRTUAL_ENV=/workspace/.runwild/venv` and
  `PATH=/workspace/.runwild/venv/bin:$PATH`. Every child of the kernel
  (`os.system`, `subprocess`, spawned shells) inherits it, and `pip` / `python` on
  `PATH` are the venv's.
- **rc hooks** for shells that reset `PATH` (login shells, `bash -l`, `sh -c` through
  profile): a file in `/etc/profile.d/` and a line in the system `bashrc` (both baked
  into the image) that re-prepend the venv `bin` to `PATH` if it is not already first.
  Hooks do nothing if the venv directory is absent.

## Implementation order

1. Runner entrypoint: venv creation, staleness check, `.gitignore`, start the kernel
   from the venv's `python`.
2. Launch logic: `VIRTUAL_ENV` / `PATH` env on `docker run`.
3. Image: `/etc/profile.d/` hook and system `bashrc` line.
4. Self-check test (container-level): fresh workspace → `pip install` a small
   wheel-less pure-Python package (or a local path) → `import` it in a second
   `execute`; a stale venv makes the runner exit non-zero; a `bash -lc 'which pip'`
   resolves into the venv.

## Files to change

| File | What |
|---|---|
| `runner/kernelrunner.py` | create / check venv, write `.gitignore`, exec kernel from venv python |
| `host/launch.py` | pass `VIRTUAL_ENV` and `PATH` env to the container |
| `sandbox/` (image) | `/etc/profile.d/runwild-venv.sh`, system `bashrc` line |

## Docs to update

- `docs/architecture/` — the new python-repl-agent page: workspace venv section
  (location, layout, staleness behaviour, activation).
- Main plan [python-repl-agent.md](python-repl-agent.md): sections 1 and 10 (workspace
  now holds `.runwild/venv`), and a pointer from the open-question 16 preamble text
  telling the model to prefer `python -m pip`.
- On implementation: move this plan to `docs/implemented-plans/` and update its index.
