**English** | [简体中文](README.zh-CN.md)

# codex-run

A cross-agent skill and Python CLI runner that drives local `codex app-server --stdio` for bounded Codex tasks, supporting thread `--resume`, live mid-turn `--steer`, graceful `--cancel`, anti-early-exit subagent draining, external Codex profiles, and `--list-models` discovery.

## Key Features

- **Single-Process Foreground Lifecycle**: Blocks until the root turn and any unawaited internal `spawn_agent` descendants finish, letting host agents (Claude Code, Antigravity `agy`, Codex) wake up natively on process exit without polling or orphan daemons.
- **Anti-Early-Exit Drain & Auto-Continue**: Tracks child/grandchild subagent threads on the shared `app-server` stream; if the root turn ends with active subagents, waits for drain and triggers up to 3 bounded auto-continue turns, appending a visible notice to `stdout`, `stderr`, and `-o`.
- **Live Mid-Turn Steer, Graceful Cancel & Concurrency Lock**: Exposes a per-thread Unix domain socket (with bounded worker concurrency, single-lock terminal mutex, state-root-hashed `/tmp` fallback, pre-connect ownership/permission verification, and atomic timeout cancellation to prevent ghost steers) for `--steer` (`turn/steer` RPC) and out-of-band `--cancel` (stops the process group cleanly, exits `143` when cleanup is confirmed, preserves `-o` and initial thread metadata for `--resume`), and guards each thread with an exclusive `flock` to prevent concurrent `--resume` corruption.
- **External Profiles & Model Discovery (`--list-models`)**: Loads `$CODEX_HOME/<name>.config.toml` via JSON-RPC `thread/start` / `thread/resume` `config` + `modelProvider` (compatible with `codex-cli 0.173+` `app-server` and keeping profile settings off process `argv`), and inspects `$CODEX_HOME/models_cache.json` or profile catalogs with zero third-party dependencies (Python 3.9+ compatible).
- **Isolation, Unified Anti-Nesting, Policy Breaker & Redaction**: Runs in a fresh process group with an empty `ZDOTDIR`, non-login shell, excluded secret environment variables, startup-cwd binary normalization, UTF-8-safe I/O under `LC_ALL=C PYTHONUTF8=0`, unified three-runner anti-nesting (`CODEX_RUN_ACTIVE`, `CLAUDE_RUN_ACTIVE`, `AGY_RUN_ACTIVE` across run, `--resume`, `--steer`, and `--cancel`; standalone `--list-models` exempt), output secret redaction, sanitized bounded `raw_error` (`<= 2048` compact UTF-8 JSON bytes) passthrough in `CODEX_RUN_META`, and exit-`86` per-channel policy circuit breaking (`openai-main` / `codex-profile-<name>`) with persistent session-metadata tainting (`.sid` files store only the thread UUID; `policy_guard clear` resets only the channel breaker and does not untaint blocked session metadata; exit codes: `0` ok, `1` error, `2` usage, `3` `--cancel` no active run, `86` policy/circuit-breaker/tainted-session block, `124` timeout, `130` `SIGINT`, `143` `SIGTERM` / cancelled).

## Requirements

- **OS**: POSIX (macOS, Linux, or WSL2). Native Windows is not supported (`AF_UNIX`, `fcntl.flock`, and POSIX process-group signals are required).
- **Python**: Python 3.9+ (standard library only, zero external dependencies).
- **Codex CLI**: Local `codex` binary on `PATH` (or via `CODEX_BIN`), authenticated for Codex or configured with an external profile under `$CODEX_HOME`.

## Installation

Copy or symlink this `codex-run` directory into your agent's skills directory:

- **Claude Code**: `~/.claude/skills/codex-run`
- **Codex**: `~/.agents/skills/codex-run`
- **Antigravity (`agy`)**: `~/.gemini/config/skills/codex-run`

Example:

```bash
mkdir -p ~/.claude/skills
cp -R skills/codex-run ~/.claude/skills/codex-run
```

## Quick Examples

```bash
# List available models from local models_cache.json
python3 skills/codex-run/scripts/codex_run.py --list-models

# List models configured for an external profile ($CODEX_HOME/deepseek.config.toml)
python3 skills/codex-run/scripts/codex_run.py --list-models --profile deepseek

# Run a bounded task (default read-only; add --write for workspace edits or --yolo for full access)
python3 skills/codex-run/scripts/codex_run.py \
  -m gpt-5.4 -e medium \
  -C /path/to/repo --write \
  --session-id-file /tmp/codex-demo.sid \
  -o /tmp/codex-demo.out \
  "Review the auth module and fix the failing unit test"

# Run with an external profile
python3 skills/codex-run/scripts/codex_run.py \
  --profile deepseek -C /path/to/repo "Summarize the module architecture"

# Resume a finished thread
python3 skills/codex-run/scripts/codex_run.py \
  --resume /tmp/codex-demo.sid "Proceed with option B and run the test suite"

# Live-steer a currently running turn
python3 skills/codex-run/scripts/codex_run.py \
  --steer /tmp/codex-demo.sid "Skip the migration file; focus only on unit tests"

# Gracefully cancel an active run (exits 0 when accepted, 3 if no active run)
python3 skills/codex-run/scripts/codex_run.py --cancel /tmp/codex-demo.sid

# Inspect or manually clear a tripped policy circuit breaker (human interactive TTY only)
python3 skills/codex-run/scripts/_vendor/policy_guard.py status
python3 skills/codex-run/scripts/_vendor/policy_guard.py tail --limit 20
python3 skills/codex-run/scripts/_vendor/policy_guard.py clear <channel>
```

## Conditional Behavior Note

When `--profile deepseek` is passed, `codex_run.py` appends a prompt-level `DEEPSEEK_GUARD` instructing the delegated root not to invoke built-in `spawn_agent`. This works around current Codex V2 external-provider issues where child agent plaintext messages are not delivered reliably and full-history forks can replay the root delegation prompt. Standard Codex runs and other external profiles do not inject this guard.

## Running Tests

```bash
python3 -m unittest discover -s skills/codex-run/tests -p "test_*.py" -v
```

For architecture, JSON-RPC state machine, and lock invariants, see [DESIGN.md](DESIGN.md).
