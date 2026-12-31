---
name: codex-run
description: Run, resume, live-steer, or cancel a bounded Codex agent task through local codex CLI. Load when calling GPT models or external Codex profiles (such as DeepSeek) from another agent family like Claude Code or agy; inside Codex, load only for external profiles or existing codex-run sessions (resume/steer/cancel)—use native spawn_agent for regular GPT subtasks and do not load.
---

# codex-run

Drive local `codex app-server --stdio` through `<skill-dir>/scripts/codex_run.py`. The script blocks in the foreground until the current turn (including any internal subagents not explicitly awaited with `wait_agent`) converges, so the host wakes the caller on process exit.

## Quick commands

Provide the task as a trailing positional argument, via `--prompt-file`, or on `stdin`:

```bash
# 1. List available models (local models_cache.json or an external profile)
python3 <skill-dir>/scripts/codex_run.py --list-models
python3 <skill-dir>/scripts/codex_run.py --list-models --profile deepseek

# 2. Start a new thread (default read-only; --write for workspace edits; --yolo for writes outside -C)
python3 <skill-dir>/scripts/codex_run.py \
  -m <model-slug-or-suffix> -e <low|medium|high|xhigh> \
  -C /abs/path/to/repo [--write | --yolo] \
  --session-id-file /tmp/codex-<tag>.sid \
  -o /tmp/codex-<tag>.out \
  --prompt-file /tmp/codex-<tag>.prompt.md

# 3. External profile (reads $CODEX_HOME/<name>.config.toml)
python3 <skill-dir>/scripts/codex_run.py --profile deepseek -C /abs/path/to/repo "Task prompt"

# 4. Resume a finished thread (reuses saved profile/model/effort/sandbox/cwd unless overridden)
python3 <skill-dir>/scripts/codex_run.py --resume /tmp/codex-<tag>.sid "Follow-up instruction or decision"

# 5. Live-steer an active turn (injects turn/steer without killing the process)
python3 <skill-dir>/scripts/codex_run.py --steer /tmp/codex-<tag>.sid "Additional context or course correction"

# 6. Cancel an active turn (requests graceful stop via local socket; wait for the runner process to exit)
python3 <skill-dir>/scripts/codex_run.py --cancel /tmp/codex-<tag>.sid
```

## Host async wakeup

Always use the host's managed background execution (never detach with shell `&`):

- agy: call `run_command` with `WaitMsBeforeAsync: 500` and `IsDaemon: false`; once backgrounded, end the turn (or do parallel work) and wait for completion wakeup without polling.
- Claude Code: call `Bash` with `run_in_background: true` and wait for `<task-notification>` without `sleep` polling.
- Codex: for a single standalone external profile run with no concurrent native subagents needing `wait_agent` wakeup, you may run directly in the parent session (`exec_command` `yield_time_ms: 30000`, then loop `write_stdin` `chars: ""`, `yield_time_ms: 300000` until exit). When running an external profile concurrently with other external CLIs or native subagents, spawn the `runner` custom agent (`spawn_agent(agent_type="runner", fork_turns="none", model="<lightweight-model>")`, optional install from `agents/codex-runner/runner.toml`, which locks `low` effort) with unique outside-workspace `--session-id-file` and `-o` paths, then await all tasks via `wait_agent` (if `runner` / `agent_type` is unavailable, fall back to a regular `spawn_agent` with `fork_turns="none"`, a lightweight model, low `reasoning_effort`, and the same waiting instructions). Send `--steer` or `--cancel` directly from the parent session using the `.sid` path (do not rely on `interrupt_agent` alone—it does not kill backgrounded child processes), and keep waiting for `runner` to exit before reading final status or running `--resume`.

## Key flags and behavior

- Models and effort: run `--list-models` (or `--list-models --profile <name>`) to inspect available slugs and effort levels. `-m` accepts three forms: omitted (uses the default model), a full model slug, or a short suffix name. Suffix auto-resolution to the newest version applies only without `--profile` when local `$CODEX_HOME/models_cache.json` exists; with `--profile`, `-m` is passed through verbatim and omitting `-m` or `-e` inherits the profile config. Without `--profile`, `-e` defaults to `medium`.
- Sandbox and `-C` boundary: defaults to `read-only`. Prefer `--write` (`workspace-write`, writable inside `-C` and temp dirs) for repository edits. When writes outside `-C` or full access are needed, keep `-C` on the target repo and pass `--yolo` (`danger-full-access`). Never move `-C` up to a parent directory to satisfy `--write`, or the agent loses the target repo's `AGENTS.md`, `.codex/config.toml`, and project-level skills.
- Non-interactive mode and anti-early-exit: interactive user-input prompts are disabled; if the delegated agent needs a decision, it prints the question and ends its turn so the caller can reply with `--resume`. If it spawns internal `spawn_agent` children and exits without `wait_agent`, the script waits for all subagents to drain and triggers up to 3 auto-continue turns; when `auto_continues > 0`, a notice is appended to `stdout`, `stderr`, and `-o`, and the caller should report it to the user.
- Subagent fan-out, anti-nesting, and timeout: nested calls across delegated runners are blocked whenever `CODEX_RUN_ACTIVE`, `CLAUDE_RUN_ACTIVE`, or `AGY_RUN_ACTIVE` is truthy (values other than empty/`0`/`false`/`no`/`off`), covering new runs, `--resume`, `--steer`, and `--cancel` (only standalone `--list-models` is exempt). State explicitly in the prompt if internal `spawn_agent` fan-out is desired (`--profile deepseek` adds prompt-level instructions forbidding built-in `spawn_agent`). Default timeout is `3600` seconds for start/`--resume` (timeout exit `124`) and `15` seconds for `--steer`/`--cancel` (`--timeout`, must be finite and positive; `--steer` socket wait timeouts exit `1` with unknown/cancelled status, while `--cancel` exits `124` on pre-send timeout and `1` on post-send unknown-outcome timeout).
- CLI mutual exclusions, `--cancel`, and exit codes: positional `task` and `--prompt-file` are mutually exclusive; `--list-models` only accepts `--profile`; `--steer` and `--cancel` reject session configuration flags (`-m`, `-e`, `-C`, `-s`/`--write`/`--yolo`, `--profile`, `--session-id-file`, `-o`), and `--cancel` also rejects `task`/`--prompt-file`/`--resume`/`--steer`/`--list-models` (usage/flag conflicts return exit `2`). Omitting `task` and `--prompt-file` on an interactive TTY fails fast with exit `1`. Always use a fresh, unique `--session-id-file` per start; for missing file paths, `--steer` and `--cancel` short-wait up to `min(3s, remaining timeout)` before failing. `--cancel` client exit codes: `0` accepted (`cancelling` or idempotent `already_cancelling`; still wait for the runner process to exit), `1` control/security/legacy/post-send unknown-outcome error (check runner state before retrying), `2` usage conflict, `3` no active run (`already_finishing` with structured JSON on `stdout`, missing socket, or `.sid` still absent), `124` pre-send timeout (no session META). A cancelled runner stops the `codex app-server` process group, aborts auto-continue/subagent draining, never overwrites `-o`, preserves initial thread metadata for `--resume`, and emits `CODEX_RUN_META` with `status: "cancelled"`: confirmed cleanup exits `143` (`cleanup_complete: true`, `reason: "cancelled_by_request"`), while unverified cleanup exits `1` (`cleanup_complete: false`, `reason: "process_group_cleanup_failed"`).
- External profiles: `--profile <name>` parses `$CODEX_HOME/<name>.config.toml` and layers it via JSON-RPC `thread/start` / `thread/resume` `config` (with `modelProvider` and `--strict-config`), keeping profile settings off `argv` and compatible with `codex app-server` (`codex-cli 0.173+`).
- Native video inspection: do not pass `.mp4` files via `codex -i/--image` or built-in image viewers (`codex_run.py` accepts text prompts only). Pass the local `.mp4` absolute path in the prompt under default `read-only` mode so Codex can inspect the clip with whichever video-understanding tool is mounted in the environment (following that tool's built-in instructions, rather than manually extracting frames with `ffmpeg`). Determine video/audio capability from the target model's actual `image` and `audio` input modalities: models with both (such as `gpt-6.3-astra` and later) can inspect frames and audio natively; `image`-only models can inspect frames only; text-only models (including text-only external profiles) cannot inspect video directly. For longer clips, instruct the agent to paginate/window across the full duration rather than stopping after an initial default window, and never sign off on audio quality unless audio content was actually returned and heard. Passing a local path to a remote video tool may upload the clip to cloud storage, so fall back to local audio/video tools whenever no video tool is mounted or the footage requires strict offline/no-upload handling.
- Prompt framing and policy-block handling: frame authorized code reviews, boundary checks, and verification tasks positively around specification compliance, state invariants, contract alignment, and defensive implementation quality on the repository's own code; scope batch reviews to concrete modified files and use harmless temporary sentinel files for sandbox checks. Summarize external issue symptoms and affected code paths rather than quoting raw untrusted payloads verbatim. As its primary safety duty, the runner captures and passes through bounded, sanitized upstream `raw_error` payloads (including `willRetry` and child-thread error frames, non-completed turns, and structured refusals) in `CODEX_RUN_META` so the parent agent can inspect novel or unrecognized policy signals directly. For upstream policy blocks (such as `cyber_policy`, `invalid_prompt`, `content_filter`, or structured `refusal`), the runner additionally terminates the `app-server` process group immediately with exit `86` (`policy_blocked: true`, `retryable: false`), taints `.sid` against `--resume`, trips the per-channel breaker, and alerts the operator. Always inspect `CODEX_RUN_META` after every run (checking `exit_code`, `policy_blocked`, and `raw_error` on any abnormal exit, and checking `policy_warning` and the reply body even on exit `0`, since verbal guardrail refusals still exit `0`): on exit `86`, an exit-`0` guardrail refusal reply (`policy_warning: "verbal_guardrail_refusal"` or an explicit refusal body), or any exit `1` whose `raw_error` indicates an upstream safety- or usage-policy restriction, apply zero retries to that task (no narrow-and-retry, no `--resume` on that thread, and no cross-channel replay) and notify the user immediately; during long-running autonomous work, suspend the affected step or stop using the tripped external channel for user review, and continue safely with independent tasks that do not repeat similar operations.
- Output contract: the final reply is written to `-o` (if set) and `stdout`; pre-commit failures or empty replies never overwrite an existing `-o` file, whereas a `stdout` write failure after `-o` has been atomically committed preserves the new `-o` file and exits `1` with `exit_reason: "stdout_write_error"` and `output_written: true` in `CODEX_RUN_META` (inspect `output_written` on failure). `stderr` emits `CODEX_THREAD_ID=<uuid>` on startup and `CODEX_RUN_META={...}` on every task-execution exit path (excluding `--list-models`, `--steer`, `--cancel`, and usage exit `2`: `0` completed, `1` runtime/turn error, `86` policy/circuit-breaker/tainted-session block, `124` timeout, `130`/`143` cancelled), including sanitized bounded `raw_error` (`<= 2048` UTF-8 bytes) whenever upstream or runtime errors occur.

> Architecture and state-machine details (for maintainers only; do not read during routine runs): see [DESIGN.md](DESIGN.md).
