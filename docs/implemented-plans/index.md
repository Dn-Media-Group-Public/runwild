# Implemented plans

- [Python-REPL Agent](python-repl-agent.md) — LLM speaks Python in a locked-down container; terminal and web UI.
- [Per-output hard cap](output-hard-cap.md) — no single output exceeds a ceiling derived from L, from creation.
- [Workspace venv](workspace-venv.md) — writable, always-active virtualenv in `/workspace/.runwild/venv` for model-installed packages.
- [Terminal garble fix](terminal-garble-fix.md) — sidebar fg, prompt in the right column, display sanitiser for history.
- [Ctrl-C pdb](ctrl-c-pdb.md) — `Debug (D)` at the pause prompt: human-driven pdb; patched `pdb`/`breakpoint()`.
- [File tools](file-tools.md) — `Read`/`Edit`/`Write`/`Glob` in the model's Python library, with a stale-read guard.
- [Edit history](edit-history.md) — arrow/Ctrl-R recall and newline entry in all text prompts, shared on-disk store.
- [System prompt and config](system-prompt-and-config.md) — packaged `config.yaml` defaults, project-local override, preamble shows CLAUDE.md/AGENTS.md.
- [New session](new-session.md) — `new()` and the human's N at the exit prompt: fresh kernel, transcript, config and preamble.
- [Host-owned workspace files](host-uid-ownership.md) — tiered sandbox user (NFS / rootless / remap / bind), ownership probe and warning.
- [Sandbox network isolation](sandbox-network-isolation.md) — bridge without host IP, proxy as only neighbour, full private-range block, NFS on loopback.
