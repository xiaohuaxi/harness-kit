---
name: claude-run
description: Run, resume, live-steer, or cancel a bounded Claude Code agent task through local claude CLI. Load when delegating to native Claude Code CLI or external Claude profiles from another host such as Codex or agy (use agy-run instead when targeting agy-hosted models); inside Claude Code, load only for external profiles or existing claude-run sessions (resume/steer/cancel)—use native subagent tools for regular Claude subtasks and do not load.
---

# claude-run

Drive local `claude -p` over bidirectional `stream-json` via `<skill-dir>/scripts/claude_run.py`. The script blocks in the foreground until the active turn—including any background Bash or subagent auto-wakeup rounds—converges, so the host wakes the caller on process exit.

## Quick commands

Provide the prompt as a trailing positional argument, via `--prompt-file`, or on non-TTY `stdin`:

```bash
# 1. List available models (official OAuth via initialize, or an external profile)
python3 <skill-dir>/scripts/claude_run.py --list-models
python3 <skill-dir>/scripts/claude_run.py --list-models --profile <name>

# 2. Start a new session (default read-only; --write for OS-sandboxed edits; --allow-domain HOST repeatable with --write for per-run outbound allowlist; --max-sandbox TIER caps effective sandbox including --resume; --yolo for full access)
python3 <skill-dir>/scripts/claude_run.py \
  -m <alias-or-full-slug> -e <low|medium|high|xhigh|max> \
  -C /abs/path/to/repo [--write [--allow-domain HOST ...] | --yolo] [--max-sandbox <tier>] [--add-dir /abs/extra] \
  [--max-turns N] \
  --session-id-file /tmp/claude-<tag>.sid \
  -o /tmp/claude-<tag>.out \
  --prompt-file /tmp/claude-<tag>.prompt.md

# 3. External profile (reads <CLAUDE_CONFIG_DIR>/profiles/<name>.json)
python3 <skill-dir>/scripts/claude_run.py --profile <name> -C /abs/path/to/repo "Task prompt"

# 4. Resume a finished session (inherits saved profile/cwd/sandbox/model/effort/add-dirs; omitting --profile keeps the saved profile, switching profiles fails with resume_profile_mismatch; -m/-e/sandbox override, --add-dir accumulates)
python3 <skill-dir>/scripts/claude_run.py --resume /tmp/claude-<tag>.sid "Follow-up instruction or decision"

# 5. Live-steer an active session (default soft steer queues guidance without aborting the active tool; add --interrupt ONLY when immediate abort is required)
python3 <skill-dir>/scripts/claude_run.py --steer /tmp/claude-<tag>.sid "Additional context or course correction"
python3 <skill-dir>/scripts/claude_run.py --steer /tmp/claude-<tag>.sid --interrupt "Abort stuck tool and switch approach"

# 6. Cancel an active session (requests graceful stop via local socket; wait for the runner process to exit)
python3 <skill-dir>/scripts/claude_run.py --cancel /tmp/claude-<tag>.sid
```

## Host async wakeup

Always use the host's managed background execution (never detach with shell `&`):

- agy: call `run_command` with `WaitMsBeforeAsync: 500` and `IsDaemon: false`; once backgrounded, end the turn (or do parallel work) and wait for exit wakeup without polling.
- Claude Code: call `Bash` with `run_in_background: true` and wait for `<task-notification>` without `sleep` polling.
- Codex: for a single standalone run with no concurrent native subagents needing `wait_agent` wakeup, you may run directly in the parent session (`exec_command` `yield_time_ms: 30000`, then loop `write_stdin` `chars: ""`, `yield_time_ms: 300000` until exit). When running concurrently with other external CLIs or native subagents, spawn the `runner` custom agent (`spawn_agent(agent_type="runner", fork_turns="none", model="<lightweight-model>")`, optional install from `agents/codex-runner/runner.toml`, which locks `low` effort) with unique outside-workspace `--session-id-file` and `-o` paths, then await all tasks via `wait_agent` (if `runner` / `agent_type` is unavailable, fall back to a regular `spawn_agent` with `fork_turns="none"`, a lightweight model, low `reasoning_effort`, and the same waiting instructions). Send `--steer` or `--cancel` directly from the parent session using the `.sid` path (do not rely on `interrupt_agent` alone—it does not kill backgrounded child processes), and keep waiting for `runner` to exit before reading final status or running `--resume`. While any `read-only` run is active, do not modify files in the same workspace from the parent session or parallel subagents (use separate git worktrees for concurrent edits), or post-run snapshots will report workspace changes.

## Key flags and behavior

- Models, effort, and Fast mode: run `--list-models` (or `--list-models --profile <name>`, default timeout `45`s, no session META) to inspect available models and effort levels. `-m` accepts native aliases (`default`/`opus`/`sonnet`/`haiku`/`fable`) or a full slug (preserving suffixes like `[1m]`). `-e` accepts `low`, `medium`, `high`, `xhigh`, or `max` with precedence: explicit `-e` > saved value on `--resume` > profile `default_effort` > `medium` (always explicitly passed to override local settings). Never enable Fast mode; the runner rejects sessions if local settings or handshake state enable Fast mode.
- Sandbox modes and directory boundaries:
  - Default `read-only`: runs `dontAsk`, removes 8 write/worktree/schedule tools (`Edit`, `Write`, `NotebookEdit`, `EnterWorktree`, `ExitWorktree`, `CronCreate`, `CronDelete`, `ScheduleWakeup`), and enforces pre/post zero-change snapshots across `-C` and all `--add-dir` roots (refuses >300,000 entries or unreadable dirs; keep `--session-id-file`, `-o`, and `CLAUDE_RUN_STATE_DIR` outside the protected workspace, e.g. `/tmp`). Not a kernel sandbox—use `--write` for tests or builds that write files.
  - Workspace edits (`--write` / `-s workspace-write`): runs `acceptEdits` (governs built-in file edits within `-C` and `--add-dir`) with a mandatory fail-closed OS sandbox (`failIfUnavailable: true`, outbound network not opened by default) that primarily constrains Bash and its child processes. Pass repeatable `--allow-domain HOST` (exact host such as `registry.npmjs.org` or subdomain wildcard such as `*.npmjs.org`, optional `:port`; bare `*` and `*.com` are rejected) to permit specific outbound domains inside the Bash sandbox for the current run only (not persisted across `--resume`, and rejected when effective sandbox is not `workspace-write`). Pass `--max-sandbox <tier>` to cap the effective sandbox tier after resolving inherited `--resume` permissions (for example `--max-sandbox workspace-write` blocks resuming an older `--yolo` session without explicit downgrade and omits `--yolo` hints on sandbox failure). Hooks, MCP servers, and built-in `WebFetch` run outside the Bash OS sandbox, and isolation assumes loaded host/project settings have not relaxed sandbox or permission boundaries. Uses Seatbelt on macOS; Linux/WSL2 require `bubblewrap` and `socat` and fail fast with `sandbox_required_unavailable` (exit `1`) if missing.
  - Full access (`--yolo` / `-s danger-full-access`): runs `bypassPermissions` with `sandbox.enabled: false`, while keeping non-interactive `--permission-prompts none`, anti-recursion, per-session `flock`, timeout process-group cleanup, and secret redaction.
  - Directory scope (`-C` and `--add-dir`): never move `-C` up to a parent directory just to widen access, or Claude loses the target repo's native project rules, skills, and hooks. Claude blocks `Read` outside `-C` by default—pass repeatable `--add-dir` to read reference files outside the repo. Remember that saved `--add-dir` paths persist across `--resume`, so resuming a `read-only` session with `--write` also makes previously added directories writable.
- Full agent environment preserved: never passes `--bare` or `--restricted`, preserving Claude Code's native rules, skills, hooks, and session loading behavior. Official mode strips conflicting `ANTHROPIC_*` / `CLAUDE_CODE_USE_*` / `CLAUDE_CODE_OAUTH_*` env vars and scans `settings.json` before launch to keep subscription OAuth intact; `--profile <name>` loads strictly from `<CLAUDE_CONFIG_DIR>/profiles/<name>.json` (never from `-C`) and pins `profile_fingerprint` across `--resume`. On `--resume`, omitting `--profile` inherits the saved profile; explicitly passing a different `--profile` fails with `resume_profile_mismatch`.
- Live `--steer` vs `--cancel`: always use a fresh, unique `--session-id-file` per start; for missing file paths, `--steer` and `--cancel` short-wait up to `min(3s, remaining timeout)` before failing (client timeout default `15`s, no session META). Default to plain `--steer`, which immediately queues guidance to the running session without interrupting the active tool call (client ack confirms queue delivery, not completion). Add `--interrupt` **only** when a long-running tool is stuck or clearly off-track and immediate abort is necessary (already-written disk side effects are not rolled back). `--cancel <uuid-or-sid-file>` rejects `task`/`--prompt-file`/`--resume`/`--steer`/`--interrupt`/`--list-models`/`--max-turns`/`--profile` and session-configuration flags (exit `2`), and returns client exit codes: `0` accepted (`cancelling` or idempotent `already_cancelling`; still wait for the runner process to exit), `1` control/security/legacy/post-send unknown-outcome error (check runner state before retrying), `2` usage conflict, `3` no active run (`already_finishing` with structured JSON on `stdout`, missing socket, or `.sid` still absent), `124` pre-send timeout. A cancelled runner never overwrites `-o`, preserves initial session metadata for `--resume`, runs bounded post-cancel read-only snapshot checks (`readonly_check` in META with stderr warning), and emits `CLAUDE_RUN_META` with `status: "cancelled"`: confirmed process-group cleanup exits `143` (`cleanup_complete: true`, `reason: "cancelled_by_request"`), while unverified cleanup exits `1` (`cleanup_complete: false`, `reason: "process_group_cleanup_failed"`).
- Background drain, recursion guard, and limits: when Claude spawns background Bash tasks or subagents, the runner waits for them to drain and for Claude's automatic wakeup turn to finish before exiting (filtering subagent chatter so only the root reply is emitted). When any of `CLAUDE_RUN_ACTIVE`, `CODEX_RUN_ACTIVE`, or `AGY_RUN_ACTIVE` is active, `claude-run` rejects nested invocations across start, `--resume`, `--steer`, and `--cancel` (only valid standalone `--list-models` is exempt) and injects `CLAUDE_RUN_ACTIVE=1` into the child process. Pass `--max-turns N` (`>= 1`) to cap turns (`error_max_turns` exits `1`). Default `--timeout` is `3600`s for start/`--resume`, `45`s for `--list-models`, and `15`s for `--steer`/`--cancel` (run/list/pre-send timeout exits `124`; post-send `--steer`/`--cancel` ack timeout exits `1` with unknown outcome; `SIGINT` `130`, `SIGTERM` `143`, CLI usage errors `2`).
- Output contract: verified final reply goes to `stdout` (and atomically to `-o`, never overwritten on failure or cancel); for start/`--resume`, `stderr` emits `CLAUDE_SESSION_ID=<uuid>` when ready and `CLAUDE_RUN_META={...}` on exit (status, reason, effective model, effort, `num_turns`, `bg_tasks_drained`, `steers_applied`, per-call `tokens` and cumulative `session_tokens`, `cost_usd`—`null` under `--profile`, `seconds`, `sandbox_verified`, `cleanup_complete`, `readonly_check`). `--list-models`, `--steer`, and `--cancel` do not emit session META.

> Architecture, protocol state machine, and security invariants (for maintainers only; do not read during routine runs): see [DESIGN.md](DESIGN.md).
