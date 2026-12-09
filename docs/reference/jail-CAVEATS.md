## Known Caveats

### 1. `apply_patch` is a best-effort override
The built-in `apply_patch` has tight integration with OpenCode internals
(undo/redo history, session diffs). The override runs `patch(1)` inside the
sandbox but does not wire into those internals, so `/undo` may not work
correctly after a sandboxed patch.

### 2. `.git` read-only mount does not prevent all git operations
Writing to `.git` is blocked (the bind mount is `:ro`), so `git commit`,
`git add` (index updates), and `git push` will fail. However, read-only git
operations (`git log`, `git diff`, `git status`) work normally. Porcelain
commands that need a lock file (e.g. `git fetch`) will also fail.

### 3. Other plugins' tools are denied, not sandboxed
The `"*": "deny"` permission blocks tools added by other plugins entirely. They
are not routed through the sandbox — they are just blocked. If you need a
third-party tool to work, either add an explicit `"toolname": "allow"` entry
(accepting that it runs on the host) or wrap it yourself.

### 4. `webfetch`, `websearch`, `lsp`, `task`, `skill`, `question`, `todowrite` run on the host
These tools have no filesystem or shell side-effects that benefit from
sandboxing. They are explicitly allowed but run in the host process, not inside
the sandbox.

### 5. Session sandbox is per-session, not per-worktree
Each OpenCode session gets its own sandbox. Subagent sessions (spawned by the
`task` tool) share the root session's sandbox — they do not get a new one.
If you open multiple sessions against the same directory simultaneously, each
sandbox has its own rw mount of the same host directory and concurrent writes
will race. Normal single-session use is unaffected.

### 6. Proxy image built on first use
On the very first session ever, the plugin builds the proxy Docker image
(`opencode-sandbox-proxy:latest`) from `proxy/Dockerfile`. This requires an
internet connection and takes ~10–20s depending on Alpine download speed. The
image is cached locally and reused for all subsequent sessions with no rebuild.

### 7. Proxy container and network are per-session
Each main session gets its own proxy container (`opencode-sandbox-proxy-<id>`)
and Docker network (`opencode-sandbox-net-<id>`), both created at session start
and destroyed at session end. Subagent sessions share their root session's
proxy and network.

### 8. `restricted` network mode requires Docker bridge connectivity
The proxy container uses the default Docker bridge (`bridge`) as its outbound
interface. If you have customised Docker's default network or disabled the
default bridge, the proxy may not have internet access.

### 10. NFS workspace mode adds a helper container per session

Each session starts an `opencode-sandbox-nfs-<id>` container running `rclone serve nfs`
and a `opencode-sandbox-vol-${id}` Docker volume. Both are torn down when the session ends.
On abnormal exit the cleanup runs on next startup. A crashed session may leave orphaned
containers/volumes visible in `docker ps -a` and `docker volume ls`; run
`docker rm -f $(docker ps -aq --filter name=opencode-sandbox-nfs-)` to clean manually.
