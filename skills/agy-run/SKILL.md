---
name: agy-run
description: Run, resume, live-steer, or cancel a bounded agent task through local agy (Antigravity CLI). Load when calling Gemini (including audio/video/PDF or image generation) or other agy-hosted models from another CLI such as Codex or Claude Code; inside agy, load only when resuming/steering/cancelling an existing agy-run session or delegating to a model, reasoning effort, or sandbox mode that native invoke_subagent cannot provide—otherwise handle directly or use invoke_subagent and do not load.
---

# agy-run

Drive local `agy acp` via `<skill-dir>/scripts/agy_run.py`. The script blocks in the foreground until the turn—including any >10s background command wakeup rounds—converges, so the host wakes the caller on process exit.

## Quick commands

Prompt input accepts a trailing positional argument, `--prompt-file`, or `stdin`:

```bash
# 0. One-time agent setup and model discovery
python3 <skill-dir>/scripts/agy_run.py --install-agents
python3 <skill-dir>/scripts/agy_run.py --list-models

# 1. Start a new session (default read-only sandbox; --write for workspace edits; --yolo for outside writes, unmounted $HOME toolchains, or image generation)
python3 <skill-dir>/scripts/agy_run.py \
  -m <model-slug-or-short-name> -e <low|medium|high|xhigh> \
  -C /abs/path/to/repo [--write | --yolo] [--add-dir /abs/extra] [--no-rules] \
  --session-id-file /tmp/agy-<tag>.sid \
  -o /tmp/agy-<tag>.out \
  --prompt-file /tmp/agy-<tag>.prompt.md

# 2. Standalone audio/video/PDF inspection or image generation (--no-rules saves ~25-35K input tokens; keep read-only for inspection, pass --yolo for image generation)
python3 <skill-dir>/scripts/agy_run.py -m <model> --no-rules -C /abs/target/dir "Inspect the media or PDF file"
python3 <skill-dir>/scripts/agy_run.py -m <model> --no-rules --yolo -C /abs/output/dir "Generate image and copy it to target path"

# 3. Resume a completed session (inherits saved config; -m/-e/sandbox can override, --add-dir accumulates, cwd and rules flag stay fixed)
python3 <skill-dir>/scripts/agy_run.py --resume /tmp/agy-<tag>.sid "Follow-up instructions"

# 4. Live-steer an active session (injects mid-turn guidance without killing the process)
python3 <skill-dir>/scripts/agy_run.py --steer /tmp/agy-<tag>.sid "Additional context or direction change"

# 5. Cancel an active session (requests graceful stop via local socket; wait for the runner process to exit)
python3 <skill-dir>/scripts/agy_run.py --cancel /tmp/agy-<tag>.sid
```

## Host async wakeup

Always use the host's managed background execution (never detach with shell `&`):
- agy: `run_command` with `WaitMsBeforeAsync: 500`, `IsDaemon: false`. Once backgrounded, end the turn (or do parallel work) and wait for exit wakeup—do not poll.
- Claude Code: `Bash` with `run_in_background: true`, wait for `<task-notification>`, do not `sleep`-poll.
- Codex: for a single standalone run with no concurrent native subagents needing `wait_agent` wakeup, you may run directly in the parent session (`exec_command` `yield_time_ms: 30000`, then loop `write_stdin` `chars: ""`, `yield_time_ms: 300000` until exit). When running concurrently with other external CLIs or native subagents, spawn the `runner` custom agent (`spawn_agent(agent_type="runner", fork_turns="none", model="<lightweight-model>")`, optional install from `agents/codex-runner/runner.toml`, which locks `low` effort) with unique outside-workspace `--session-id-file` and `-o` paths, then await all tasks via `wait_agent` (if `runner` / `agent_type` is unavailable, fall back to a regular `spawn_agent` with `fork_turns="none"`, a lightweight model, low `reasoning_effort`, and the same waiting instructions). Send `--steer` or `--cancel` directly from the parent session using the `.sid` path (do not rely on `interrupt_agent` alone—it does not kill backgrounded child processes), and keep waiting for `runner` to exit before reading final status or running `--resume`. While any `read-only` run is active, do not modify files in the same workspace from the parent session or parallel subagents (use separate git worktrees for concurrent edits), or post-run snapshots will report workspace changes.

## Key flags and behavior

- Model, effort, timeout, and `--cancel`: `-m` supports three forms—omitted (keeps `agy`'s current default model), a full slug from `--list-models` (with or without an effort suffix), or a unique versioned family short name such as `neon`, `carbon`, `hydrogen`, `opus`, or `sonnet` (resolves to the highest matching version). `-e` sets `low`, `medium`, `high`, or `xhigh` (defaults to `medium` when supported; omitted automatically if the model lacks `thought_level` and `-e` was not passed). `--timeout` must be a finite positive number (default `3600`s for start/`--resume`, `45`s for `--list-models`, `15`s for `--steer`/`--cancel`; pre-send or run timeout exits `124`; `SIGINT` exits `130`, `SIGTERM` exits `143`). Both `--steer` and `--cancel` reject session-configuration flags (`-m`, `-e`, `-C`, `--add-dir`, `-s/--write/--yolo`, `--no-rules`, `--session-id-file`, `-o`; exit `2`), and `--cancel` also rejects `task`/`--prompt-file`/`--resume`/`--steer`/`--list-models`/`--install-agents`/`--write-agent-files`. Always use a fresh, unique `--session-id-file` per start; for missing file paths, `--steer` and `--cancel` wait up to `min(3s, remaining timeout)` before failing. `--cancel` client exit codes: `0` accepted (`cancelling` or idempotent `already_cancelling`; still wait for the runner process to exit), `1` control/security/legacy/post-send unknown-outcome error (check runner state before retrying), `2` usage conflict, `3` no active run (`already_finishing` with structured JSON on `stdout`, missing socket, or `.sid` still absent), `124` pre-send timeout (no session META). A cancelled runner never overwrites `-o`, keeps initial session metadata so first-turn cancelled runs can `--resume`, runs post-cancel read-only snapshot checks with warnings, and emits `AGY_RUN_META` with `status: "cancelled"`: confirmed process-group cleanup exits `143` (`cleanup_complete: true`, `reason: "cancelled_by_request"`), while unverified cleanup exits `1` (`cleanup_complete: false`, `reason: "process_group_cleanup_failed"`).
- Sandbox modes and directory boundaries:
  - Default `read-only`: enables file reads, built-in web search, and `--sandbox` commands, plus post-run zero-change workspace snapshot and `BypassSandbox` checks. Refuses workspaces over 300,000 entries or unreadable subtrees; keep `--session-id-file` and `-o` outside the read-only workspace (e.g. `/tmp`). If `-C` contains the runner state directory (such as a workspace-local `XDG_STATE_HOME`), set `AGY_RUN_STATE_DIR` outside the workspace; parent directories containing `agy`'s own runtime data directory (`$HOME/.gemini/antigravity-cli`, e.g. `-C "$HOME"`) cannot run read-only snapshots—point `-C` at a project subdirectory instead. Across all modes, `--session-id-file` and `-o` cannot alias each other or point inside the state/socket directory.
  - Workspace edits (`--write`): adds workspace file editing and `--sandbox` commands; post-run outside-workspace write checks cover built-in file-write tool targets (not arbitrary shell writes). `--sandbox` isolation of `~/.ssh`, `.env`, unmounted home paths, and terminal network is verified on macOS Seatbelt (Linux/WSL2 isolation depends on the platform `agy` build); use `--yolo` when tasks need unmounted home toolchains or terminal network.
  - Full access (`--yolo`): disables terminal sandboxing and enables `generate_image`. Generated images start in agy's internal directory and are copied to the requested path; verify the actual image format on receipt (occasionally JPEG with a `.png` suffix).
  - Scope limits: Seatbelt isolates `run_command` only, while built-in read tools can still read outside the workspace because interactive approvals are skipped—guard against prompt injection on untrusted repos or web pages. `--add-dir` adds extra directories and accumulates across `--resume` (e.g. `--add-dir <main-repo/.git>` for git worktrees). Never move `-C` to a parent directory just to widen write access; keep `-C` on the target repo so its rules and config load properly.
- Rules and Claude project memory: rules load by default, and any matching Claude project memory (`.agents/memory/` or `~/.claude/projects/<encoded>/memory/`) is mounted read-only (edits under `--write` or `--yolo` fail post-run SHA-256 checks). Pass `--no-rules` for standalone media, search, or image tasks.
- Native video inspection (`~18 MiB` limit): Gemini models in `agy` natively inspect full video clips (frames + audio) through built-in `read_file` with `VideoOptions` (`ContentLayers: ["frames", "audio"]` or `["frames", "transcript"]`, `StartTime`/`EndTime` in ms, `FPS`, `MediaResolution: "low"|"medium"|"high"`, up to 600 frames per call). Start with a low-fps full-clip pass (e.g. `FPS: 0.2–0.5`, `MediaResolution: "low"`), then zoom into problem windows at higher `FPS` and resolution instead of manual `ffmpeg` frame extraction. Two runtime limits apply: (1) local video files above the observed `~18 MiB` single-file limit return `omitted: unavailable` despite the general 100 MB `read_file` limit; (2) reading multiple videos in a single turn can exceed the per-turn media cap and omit extra files. Inspect one video per turn, and compress larger masters to a `<= 15 MB` review proxy in a fresh temp directory; check the output size with `ls -lh` and re-encode with a higher `-crf` or lower frame rate/resolution (e.g. `-r 24`) if a long clip still exceeds `15 MB`:
  ```bash
  tmp=$(mktemp -d)
  ffmpeg -i input.mp4 -vf "scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2" -c:v libx264 -crf 28 -preset veryfast -pix_fmt yuv420p -c:a aac -b:a 96k -movflags +faststart "$tmp/review-proxy.mp4"
  ls -lh "$tmp/review-proxy.mp4"
  ```
- Headless guardrails: interactive permission prompts are denied immediately; `IsDaemon: true` commands fail and abort the turn; finite commands exceeding 10s are drained automatically until wakeup converges. Built-in subagents and MCP tools are disabled; unified three-runner anti-nesting blocks startup, `--resume`, `--steer`, and `--cancel` whenever any truthy `CLAUDE_RUN_ACTIVE`, `CODEX_RUN_ACTIVE`, or `AGY_RUN_ACTIVE` marker is set (only valid standalone `--list-models`, `--install-agents`, and `--write-agent-files` are exempt), and `claude` / `codex` are blocked via `PATH` stubs plus post-run command-position scanning. Common credentials (`Bearer`, `sk-`, sensitive env values, and key-value secrets) are redacted from `stdout`, `-o`, and `stderr`.
- Output and troubleshooting: final text goes to `stdout` (and `-o`); `stderr` emits `AGY_SESSION_ID=<uuid>` first and `AGY_RUN_META={...}` last (actual model, effort, tokens, seconds, drained background tasks, `sandbox_check`). Treat `sandbox_check: "unverified"` as potentially unsandboxed. Retry with rephrased prompts on sporadic Gemini safety filter blocks, avoid unrelated sensitive paths such as `~/.ssh` in prompts to prevent verbal refusals (which still exit `0`), inspect workspace state before retrying failed runs (disk edits are not rolled back), and run `agy -p /usage` to check quota at zero token cost.

> Architecture and ACP state machine details (for maintainers only, do not read during routine runs): see [`DESIGN.md`](DESIGN.md).
