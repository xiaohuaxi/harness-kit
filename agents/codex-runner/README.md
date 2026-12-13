**English** | [简体中文](README.zh-CN.md)

# codex-runner

A lightweight custom agent role (`runner`) for **Codex CLI** (`multi_agent_v2`) that executes a caller-specified long-running foreground command (such as `agy-run`, `claude-run`, `codex-run`, or a long build/test suite) until it exits and delivers its completion back through Codex's native `wait_agent` mailbox.

## Why It Exists

In Codex CLI, background shell commands do not wake an idle session or interrupt `wait_agent` when they finish. When a parent session runs both native Codex subagents (`spawn_agent`) and external agent CLIs (or multiple external CLIs concurrently), wrapping each external CLI call inside a `runner` subagent brings all of them onto the same native `wait_agent` event bus:

- **Unified completion wakeup**: Any finishing native subagent or external CLI `runner` immediately wakes `wait_agent`, and user steering interrupts `wait_agent` cleanly.
- **Direct out-of-band steering and cancellation**: Because a subagent blocked inside `exec_command` / `write_stdin` does not receive parent mailbox messages until the tool call returns, the parent session pre-assigns a unique `--session-id-file` path outside the workspace and invokes `--steer <sid-file>` or `--cancel <sid-file>` directly. Once `--cancel` is accepted, keep waiting for `runner` to exit and inspect the runner's exit code and `cleanup_complete` field to confirm process-group cleanup.
- **Model-agnostic and upgrade-safe**: `runner.toml` intentionally omits `model` and only locks `model_reasoning_effort = "low"`. The parent session spawns it with `fork_turns="none"` and selects an appropriate lightweight model from its active model catalog, so the role never breaks across model upgrades.
- **Minimal context overhead**: Disables unused `apps`, `plugins`, `memory_tool`, `request_permissions_tool`, and automatic skill instructions while keeping shell execution intact.

## Quick Install

Requirements: Codex CLI with `multi_agent_v2` enabled and custom agent role discovery (`${CODEX_HOME:-$HOME/.codex}/agents/*.toml`).

Copy `runner.toml` as a **regular file** into your Codex agents directory (do **not** symlink it—Codex opens role files with `O_NOFOLLOW` at `spawn_agent` runtime and rejects symlinked `.toml` files with `agent type is currently not available`, even though `codex debug prompt-input` lists them; also do not overwrite an existing `runner.toml` without checking it first):

```bash
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
mkdir -p "$CODEX_DIR/agents"
if [ -e "$CODEX_DIR/agents/runner.toml" ] || [ -L "$CODEX_DIR/agents/runner.toml" ]; then
  echo "Refusing to overwrite existing $CODEX_DIR/agents/runner.toml" >&2
  exit 1
fi
cp agents/codex-runner/runner.toml "$CODEX_DIR/agents/runner.toml"
```

### Verify Installation

Run `codex debug prompt-input` and confirm `spawn_agent` exposes `agent_type` with the `runner` role listed and no startup warnings:

```bash
codex debug prompt-input | grep -F "runner"
```

> Note: Defining any custom agent role causes Codex to expose the `agent_type` parameter on `spawn_agent` alongside the built-in roles (`default`, `explorer`, `worker`). Leaving `agent_type` unset still resolves to `default`.

## Parent Session Usage Pattern

| Intent | Parent Session Action |
| --- | --- |
| Start external CLI | `spawn_agent(agent_type="runner", fork_turns="none", model="<lightweight-model>", task_name="...", message="Run this command: ...")` with unique `--session-id-file` and `-o` outside the workspace |
| Wait for mixed internal + external tasks | Call `wait_agent` with a long timeout (e.g. `600000` ms) |
| Live-steer running external CLI | After user input wakes `wait_agent`, run `<runner>.py --steer /tmp/<unique>.sid "..."` directly from the parent session, then resume `wait_agent` |
| Cancel running external CLI | Run `<runner>.py --cancel /tmp/<unique>.sid` directly from the parent session and wait for `runner` to report exit (do not rely on `interrupt_agent` alone—interrupting a subagent does not terminate already-backgrounded `unified_exec` child processes) |
| Follow-up / resume finished session | Send a new `--resume /tmp/<unique>.sid "..."` command via `runner` |

> **Read-only snapshot safety**: When delegating external runners that enforce zero-change workspace snapshots (such as `agy-run` and `claude-run`) in `read-only` mode, do not modify files inside the same workspace concurrently from the parent session or other subagents until those read-only runners exit, or their post-run snapshots will report workspace modifications. Use separate git worktrees for concurrent edits.
>
> **Single run & fallback**: For a single standalone external command with no concurrent native subagents needing `wait_agent` wakeup, you may run it directly in the parent session (`exec_command` + `write_stdin`). When concurrent wakeup is needed but a host hides `agent_type` or lacks `runner.toml`, fall back to a regular `spawn_agent` with `fork_turns="none"`, a lightweight model, low `reasoning_effort`, and the same waiting instructions.

## Uninstall

Remove `${CODEX_HOME:-$HOME/.codex}/agents/runner.toml`.

## Running Tests

```bash
python3 -m unittest discover -s agents/codex-runner -v
```
