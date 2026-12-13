**English** | [简体中文](README.zh-CN.md)

# harness-kit

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Standalone CLI tools, skills, hooks, custom agent roles, agent-executable guides, and reusable building blocks for **Claude Code**, **Codex**, and **Antigravity (`agy`)**.

> Every module here is self-contained with zero third-party dependencies (Python standard library / stock Bash only), designed to drop directly into your existing coding agent setup without adopting a monolithic dotfiles repository.

---

## What's Included

| Category | Module | What It Does | Entry Point |
| --- | --- | --- | --- |
| **Tools** | `agy-quota-wakeup` | Zero-token polling & minimal chat-only weekly quota wakeup daemon (`launchd` / `systemd --user`) for Antigravity (`gemini-weekly` & `3p-weekly`). | [`tools/agy-quota-wakeup/README.md`](tools/agy-quota-wakeup/README.md) |
| **Tools** | `agy-statusline` | Soft 256-color, 6-segment `statusLine` command for Antigravity CLI (`agy`) with heuristic 5h quota alerts, transcript `CHECKPOINT` fallback, and atomic quota cache persistence. | [`tools/agy-statusline/README.md`](tools/agy-statusline/README.md) |
| **Tools** | `claude-statusline` | Soft 256-color, 6-segment `statusLine` command for Claude Code with graceful API-key / third-party fallback and opt-in quota history logging. | [`tools/claude-statusline/README.md`](tools/claude-statusline/README.md) |
| **Tools** | `codex-quota-wakeup` | Zero-token polling & isolated minimal read-only weekly quota wakeup daemon (`launchd` / `systemd --user`) for Codex CLI ChatGPT subscriptions. | [`tools/codex-quota-wakeup/README.md`](tools/codex-quota-wakeup/README.md) |
| **Hooks** | `agy-agent-depth-guard` | Fail-closed `PreToolUse` recursion depth guard hook for Antigravity CLI (`agy`) subagent delegation, capping `invoke_subagent` nesting depth via ancestry tracing. | [`hooks/agy-agent-depth-guard/README.md`](hooks/agy-agent-depth-guard/README.md) |
| **Hooks** | `agy-goal-guard` | Fail-open `PreInvocation` companion guard for Antigravity CLI (`agy`) built-in `/goal` continuations, adding a configurable per-turn soft wrap-up (default `8`), hard circuit breaker (`9`), and leftover-goal recovery hint. | [`hooks/agy-goal-guard/README.md`](hooks/agy-goal-guard/README.md) |
| **Hooks** | `agy-skill-recovery` | Fail-open `PreInvocation` + `PreToolUse` post-compaction skill recovery hook for Antigravity CLI (`agy`), presenting candidate skills and context usage so the model decides what to reload or drop. | [`hooks/agy-skill-recovery/README.md`](hooks/agy-skill-recovery/README.md) |
| **Hooks** | `claude-skill-recovery` | Fail-open `SessionStart` (`matcher: "compact"`) post-compaction skill governance & recovery hook for Claude Code, complementing native `invoked_skills` with candidate lists, `>20K` truncation alerts, and two-branch state tracking so the model decides what to keep, reload via `Read`, or drop. | [`hooks/claude-skill-recovery/README.md`](hooks/claude-skill-recovery/README.md) |
| **Hooks** | `codex-agent-depth-guard` | Fail-closed `PreToolUse` recursion depth guard hook for Codex CLI multi-agent (`multi_agent_v2`), capping `spawn_agent` nesting depth with authoritative transcript checks. | [`hooks/codex-agent-depth-guard/README.md`](hooks/codex-agent-depth-guard/README.md) |
| **Hooks** | `codex-skill-recovery` | Fail-open `SessionStart` (`compact|resume`) post-compaction skill recovery hook for Codex CLI, surfacing candidate skills and context usage under a hard token budget so the model decides what to reload or drop. | [`hooks/codex-skill-recovery/README.md`](hooks/codex-skill-recovery/README.md) |
| **Skills** | `agy-run` | Cross-agent skill and pure-stdlib Python runner for bounded Antigravity (`agy acp`) tasks with `--resume`, live `--steer`, `--cancel`, three-tier sandbox checks, and `--list-models`. | [`skills/agy-run/README.md`](skills/agy-run/README.md) |
| **Skills** | `claude-repo-memory-setup` | Zero-dependency skill and Bash utility to safely move Claude Code's project auto-memory into `<repo>/.agents/memory/` and symlink it back with fail-closed Git/SVN boundary guards. | [`skills/claude-repo-memory-setup/README.md`](skills/claude-repo-memory-setup/README.md) |
| **Skills** | `claude-run` | Cross-agent skill and pure-stdlib Python runner for bounded `claude -p` (`stream-json`) tasks with `--resume`, live `--steer`, `--cancel`, background task draining, three-tier sandboxing, external profiles, and `--list-models`. | [`skills/claude-run/README.md`](skills/claude-run/README.md) |
| **Skills** | `codex-run` | Cross-agent skill and pure-stdlib Python runner for bounded `codex app-server` tasks with `--resume`, live `--steer`, `--cancel`, anti-early-exit subagent draining, external profiles, and `--list-models`. | [`skills/codex-run/README.md`](skills/codex-run/README.md) |
| **Skills** | `gemini-image` | Cross-agent skill and pure-stdlib Python CLI for Gemini API (Nano Banana 3) image generation, multi-reference/masked editing, layered SVG, and 2K/4K/8K upscaling via `GEMINI_API_KEY`. | [`skills/gemini-image/README.md`](skills/gemini-image/README.md) |
| **Agents** | `codex-runner` | Lightweight model-agnostic Codex CLI (`multi_agent_v2`) custom agent role (`runner`) that runs long foreground commands (such as `agy-run`, `claude-run`, `codex-run`) to completion and wakes `wait_agent`. | [`agents/codex-runner/README.md`](agents/codex-runner/README.md) |
| **Guides** | `google-ai-perks` | Agent-executable guide to inspect, claim, configure, and verify Google AI Pro / Ultra subscription perks (Cloud credits, Colab GPU CU, Flow, Drive, YouTube, etc.). | [`guides/google-ai-perks/README.md`](guides/google-ai-perks/README.md) |

---

## Quick Start

Clone the repository anywhere locally:

```bash
git clone https://github.com/xiaohuaxi/harness-kit.git
cd harness-kit
```

### 1. Quota Wakeup Tools (`tools/agy-quota-wakeup`, `tools/codex-quota-wakeup`)

Weekly quota windows for Antigravity and Codex only start their 7-day countdown after the first request following a reset. These single-file Python scripts poll status with zero tokens and send a minimal, isolated wakeup request only when an unactivated window is detected.

```bash
mkdir -p ~/.local/bin

# Antigravity (requires Python 3.9+ and logged-in agy >= 1.5.8)
cp tools/agy-quota-wakeup/agy-quota-wakeup ~/.local/bin/
chmod +x ~/.local/bin/agy-quota-wakeup
~/.local/bin/agy-quota-wakeup install
~/.local/bin/agy-quota-wakeup status

# Codex CLI (requires Python 3.9+ and logged-in codex >= 0.158.0)
cp tools/codex-quota-wakeup/codex-quota-wakeup ~/.local/bin/
chmod +x ~/.local/bin/codex-quota-wakeup
~/.local/bin/codex-quota-wakeup install
~/.local/bin/codex-quota-wakeup status
```

Full options, proxy inheritance, multi-machine `--minute-offset`, and Linux/WSL2 `systemd --user` notes are in each tool's README:
- [`tools/agy-quota-wakeup/README.md`](tools/agy-quota-wakeup/README.md)
- [`tools/codex-quota-wakeup/README.md`](tools/codex-quota-wakeup/README.md)

### 2. Antigravity Status Line (`tools/agy-statusline`)

Copy the script (requires Bash 3.2+ and Python 3.9+; `git` is optional) and enable `statusLine` in `~/.gemini/antigravity-cli/settings.json`:

```bash
mkdir -p ~/.gemini/antigravity-cli
cp tools/agy-statusline/agy-statusline ~/.gemini/antigravity-cli/agy-statusline
chmod +x ~/.gemini/antigravity-cli/agy-statusline
```

```json
{
  "statusLine": {
    "enabled": true,
    "type": "command",
    "command": "~/.gemini/antigravity-cli/agy-statusline"
  }
}
```

Path aliases (`AGY_STATUSLINE_PATH_ALIASES`), opt-in quota history logging (`AGY_STATUSLINE_QUOTA_LOG`), and state file details are documented in [`tools/agy-statusline/README.md`](tools/agy-statusline/README.md).

### 3. Claude Code Status Line (`tools/claude-statusline`)

Copy the script (requires Bash 3.2+ and Python 3.9+; `git` is optional) into `${CLAUDE_CONFIG_DIR:-$HOME/.claude}` and enable `statusLine` in `~/.claude/settings.json` (or `${CLAUDE_CONFIG_DIR}/settings.json`):

```bash
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
mkdir -p "$CLAUDE_DIR"
cp tools/claude-statusline/claude-statusline "$CLAUDE_DIR/claude-statusline"
chmod +x "$CLAUDE_DIR/claude-statusline"
```

```json
{
  "statusLine": {
    "type": "command",
    "command": "bash \"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/claude-statusline\""
  }
}
```

Path aliases (`CLAUDE_STATUSLINE_PATH_ALIASES`), opt-in quota history logging (`CLAUDE_STATUSLINE_QUOTA_LOG`), and state directory details (`CLAUDE_STATUSLINE_STATE_DIR`) are documented in [`tools/claude-statusline/README.md`](tools/claude-statusline/README.md).

### 4. Antigravity Subagent Depth Guard Hook (`hooks/agy-agent-depth-guard`)

Copy the hook script (requires Python 3.9+ and Antigravity CLI `agy` with `PreToolUse` hook support) and register it in `~/.gemini/config/hooks.json`:

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-agent-depth-guard/agy-agent-depth-guard.py ~/.gemini/config/hooks/agy-agent-depth-guard.py
chmod +x ~/.gemini/config/hooks/agy-agent-depth-guard.py
```

```json
{
  "agy-agent-depth-guard": {
    "PreToolUse": [
      {
        "matcher": "invoke_subagent",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.gemini/config/hooks/agy-agent-depth-guard.py"
          }
        ]
      }
    ]
  }
}
```

Depth hierarchy (`AGY_MAX_AGENT_DEPTH`, default `2` for 3 levels total) and fail-closed boundary details are documented in [`hooks/agy-agent-depth-guard/README.md`](hooks/agy-agent-depth-guard/README.md).

### 5. Antigravity `/goal` Continuation Guard Hook (`hooks/agy-goal-guard`)

Copy the hook script (requires Python 3.9+ and Antigravity CLI `agy` with `PreInvocation` hook support) and register it in `~/.gemini/config/hooks.json`:

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-goal-guard/agy-goal-guard.py ~/.gemini/config/hooks/agy-goal-guard.py
chmod +x ~/.gemini/config/hooks/agy-goal-guard.py
```

```json
{
  "agy-goal-guard": {
    "PreInvocation": [
      {
        "type": "command",
        "command": "python3 ~/.gemini/config/hooks/agy-goal-guard.py",
        "timeout": 5
      }
    ]
  }
}
```

Configurable cap (`AGY_GOAL_GUARD_MAX_CONTINUATIONS`, default `8` soft wrap-up / `9` hard breaker ahead of `agy 1.5.30`'s native 10-continuation ceiling), `/rewind` & compaction handling, and residual-goal recovery are documented in [`hooks/agy-goal-guard/README.md`](hooks/agy-goal-guard/README.md).

### 6. Antigravity Post-Compaction Skill Recovery Hook (`hooks/agy-skill-recovery`)

Copy the hook script (requires Python 3.9+ and Antigravity CLI `agy` with `PreInvocation` and `PreToolUse` hook support) and register both hooks in `~/.gemini/config/hooks.json`:

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-skill-recovery/agy-skill-recovery.py ~/.gemini/config/hooks/agy-skill-recovery.py
chmod +x ~/.gemini/config/hooks/agy-skill-recovery.py
```

```json
{
  "agy-skill-recovery": {
    "PreInvocation": [
      {
        "type": "command",
        "command": "python3 ~/.gemini/config/hooks/agy-skill-recovery.py"
      }
    ],
    "PreToolUse": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.gemini/config/hooks/agy-skill-recovery.py"
          }
        ]
      }
    ]
  }
}
```

Optional auto-compact threshold display (`AGY_CLI_AUTO_COMPACT_OVERRIDE`), two-hook flow, and known boundaries are documented in [`hooks/agy-skill-recovery/README.md`](hooks/agy-skill-recovery/README.md).

### 7. Claude Code Post-Compaction Skill Recovery Hook (`hooks/claude-skill-recovery`)

Copy the hook script (requires Python 3.9+ and Claude Code with `SessionStart` hook support) and register it under `hooks.SessionStart` in `~/.claude/settings.json`:

```bash
mkdir -p ~/.claude/hooks
cp hooks/claude-skill-recovery/claude-skill-recovery.py ~/.claude/hooks/claude-skill-recovery.py
chmod +x ~/.claude/hooks/claude-skill-recovery.py
```

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "compact",
        "hooks": [
          {
            "type": "command",
            "command": "\"$HOME/.claude/hooks/claude-skill-recovery.py\"",
            "timeout": 10,
            "statusMessage": "claude-skill-recovery: let model recover skills after compaction"
          }
        ]
      }
    ]
  }
}
```

Two-branch state machine around native `invoked_skills`, subagent isolation, `>20K` truncation warnings, and known boundaries are documented in [`hooks/claude-skill-recovery/README.md`](hooks/claude-skill-recovery/README.md).

### 8. Codex Multi-Agent Depth Guard Hook (`hooks/codex-agent-depth-guard`)

Copy the hook script (requires Python 3.9+ and a Codex CLI release supporting `PreToolUse` hooks) and wire it into `${CODEX_HOME:-$HOME/.codex}/config.toml` (default: `~/.codex/config.toml`):

```bash
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
mkdir -p "$CODEX_DIR/hooks"
cp hooks/codex-agent-depth-guard/codex-agent-depth-guard.py "$CODEX_DIR/hooks/codex-agent-depth-guard.py"
chmod +x "$CODEX_DIR/hooks/codex-agent-depth-guard.py"
```

```toml
[features]
hooks = true
enable_fanout = false

[[hooks.PreToolUse]]
matcher = "spawn_agent$"

[[hooks.PreToolUse.hooks]]
type = "command"
command = '"${CODEX_HOME:-$HOME/.codex}/hooks/codex-agent-depth-guard.py"'
statusMessage = "codex-agent-depth-guard: enforce subagent depth limit"
timeout = 10
```

Depth hierarchy (`CODEX_MAX_AGENT_DEPTH`, default `2` for 3 levels total) and fail-closed boundary details are documented in [`hooks/codex-agent-depth-guard/README.md`](hooks/codex-agent-depth-guard/README.md).

### 9. Codex Post-Compaction Skill Recovery Hook (`hooks/codex-skill-recovery`)

Copy the hook script (requires Python 3.9+ and a Codex CLI release supporting `SessionStart` hooks) and wire it into `${CODEX_HOME:-$HOME/.codex}/config.toml` (default: `~/.codex/config.toml`; or use `hooks.json` instead—choose only one representation per config layer):

```bash
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
mkdir -p "$CODEX_DIR/hooks"
cp hooks/codex-skill-recovery/codex-skill-recovery.py "$CODEX_DIR/hooks/codex-skill-recovery.py"
chmod +x "$CODEX_DIR/hooks/codex-skill-recovery.py"
```

```toml
[[hooks.SessionStart]]
matcher = "compact|resume"

[[hooks.SessionStart.hooks]]
type = "command"
command = 'python3 "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"'
statusMessage = "codex-skill-recovery: let model recover skills after compaction"
```

Approve Hook Trust in Codex TUI (`0.172.0+`, or pass `--dangerously-bypass-hook-trust` in non-interactive runs). Alternative `hooks.json` syntax, optional `additionalContextLimit`, and known boundaries are documented in [`hooks/codex-skill-recovery/README.md`](hooks/codex-skill-recovery/README.md).

### 10. Cross-Agent Runner Skills (`skills/agy-run`, `skills/claude-run`, `skills/codex-run`)

All three skills require a POSIX host (macOS, Linux, or WSL2), Python 3.9+, and the corresponding local CLI (`agy` / `claude` / `codex`). Copy or symlink each skill directory into your host agent's skill directory:

| Host | Skill directory |
| --- | --- |
| Claude Code | `~/.claude/skills/<skill>` |
| Codex | `~/.agents/skills/<skill>` |
| Antigravity (`agy`) | `~/.gemini/config/skills/<skill>` |

```bash
# Example: install into Claude Code's skill directory (adjust target for Codex or agy)
mkdir -p ~/.claude/skills
cp -R skills/agy-run ~/.claude/skills/agy-run
cp -R skills/claude-run ~/.claude/skills/claude-run
cp -R skills/codex-run ~/.claude/skills/codex-run

# agy-run (required one-time setup: installs 6 managed agent definitions under ~/.gemini/config/agents)
python3 ~/.claude/skills/agy-run/scripts/agy_run.py --install-agents
python3 ~/.claude/skills/agy-run/scripts/agy_run.py --list-models

# claude-run (list models via official OAuth or --profile <name>; --write on Linux/WSL2 requires bubblewrap + socat)
python3 ~/.claude/skills/claude-run/scripts/claude_run.py --list-models

# codex-run (list models from local models_cache.json, or pass --profile <name>)
python3 ~/.claude/skills/codex-run/scripts/codex_run.py --list-models
```

Full flags (`--write`, `--yolo`, `--resume`, `--steer`, `--cancel`, `--profile`), sandbox scope, and architecture notes are in each skill's README:
- [`skills/agy-run/README.md`](skills/agy-run/README.md)
- [`skills/claude-run/README.md`](skills/claude-run/README.md)
- [`skills/codex-run/README.md`](skills/codex-run/README.md)

### 11. Claude Code Repository Memory Setup (`skills/claude-repo-memory-setup`)

Requires a POSIX host (macOS, Linux, or WSL2) and Bash 3.2+ (`git`/`svn` optional). Copy or symlink the skill into your host agent's skill directory (same paths as above) and optionally link the script onto `PATH`:

```bash
mkdir -p ~/.claude/skills ~/.local/bin
cp -R skills/claude-repo-memory-setup ~/.claude/skills/claude-repo-memory-setup
ln -s "$HOME/.claude/skills/claude-repo-memory-setup/claude-repo-memory-setup.sh" ~/.local/bin/claude-repo-memory-setup

# Read-only preflight check, then migrate & symlink a repository's Claude auto-memory
claude-repo-memory-setup --check-only /path/to/repo
claude-repo-memory-setup /path/to/repo
```

Comparison with native `autoMemoryDirectory`, fail-closed Git/SVN guardrails, explicit skill invocation (`/claude-repo-memory-setup` / `$claude-repo-memory-setup`), and optional `AGENTS.md` snippet for Codex / `agy` are in [`skills/claude-repo-memory-setup/README.md`](skills/claude-repo-memory-setup/README.md).

### 12. Gemini Image Generation & Upscaling (`skills/gemini-image`)

Requires Python 3.9+ (stdlib only) and `GEMINI_API_KEY`. Copy or symlink `skills/gemini-image` into your host agent's skill directory (same paths as above):

```bash
mkdir -p ~/.claude/skills
cp -R skills/gemini-image ~/.claude/skills/gemini-image

# Recommended workflow: iterate on free 1K subscription drafts, then upscale to 4K
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py upscale draft.png --size 4K -o final.png

# Direct 2K transparent PNG or editable layered SVG
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  --size 2K --aspect-ratio 16:9 --background transparent -o icon.png "Minimalist glass prism icon"
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  --svg --thinking high --size 2K -o diagram.svg "Clean layered badge with text 'NB3'"
```

> **Billing & Google AI subscription credits**: This skill bills pay-as-you-go against `GEMINI_API_KEY` (nothing is called if unset). If you subscribe to Google AI Pro or Ultra, point your agent to [`guides/google-ai-perks/README.md`](guides/google-ai-perks/README.md) first to claim and configure your monthly `$10 / $40 / $100` Google Cloud / Gemini API credits.

Full capabilities (up to 14 reference images, binary PNG `--mask` edits, `--search` grounding, `--thinking`, safety guardrails) are in [`skills/gemini-image/README.md`](skills/gemini-image/README.md).

### 13. Codex Custom Agent Role (`agents/codex-runner`)

Installs a model-agnostic `runner` subagent role (locking `low` reasoning effort and trimming unused capabilities) so a Codex `multi_agent_v2` parent session can run external CLIs (`agy-run`, `claude-run`, `codex-run`) alongside native subagents on the unified `wait_agent` bus while sending `--steer` / `--cancel` directly via `.sid` files. Copy `runner.toml` as a **regular file** (do **not** symlink—Codex opens role files with `O_NOFOLLOW` at `spawn_agent` runtime):

```bash
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
mkdir -p "$CODEX_DIR/agents"
cp agents/codex-runner/runner.toml "$CODEX_DIR/agents/runner.toml"
codex debug prompt-input | grep -F "runner"
```

Full usage pattern, fallback notes, and verification details are in [`agents/codex-runner/README.md`](agents/codex-runner/README.md).

### 14. Agent Guides (`guides/google-ai-perks`)

Point your AI agent (Antigravity / Claude Code / Codex) to [`guides/google-ai-perks/google-ai-perks-agent-guide.md`](guides/google-ai-perks/google-ai-perks-agent-guide.md) and ask it to inspect, claim, configure, and verify your Google AI subscription perks. See [`guides/google-ai-perks/README.md`](guides/google-ai-perks/README.md) for details.

---

## Running Tests

Each tool, hook, and skill includes standalone unit tests using Python's built-in `unittest`:

```bash
python3 agents/codex-runner/test_runner_role.py -v
python3 tools/agy-quota-wakeup/test_agy_quota_wakeup.py -v
python3 tools/agy-statusline/test_agy_statusline.py -v
python3 tools/claude-statusline/test_claude_statusline.py -v
python3 tools/codex-quota-wakeup/test_codex_quota_wakeup.py -v
python3 hooks/agy-agent-depth-guard/test_agy_agent_depth_guard.py -v
python3 hooks/agy-goal-guard/test_agy_goal_guard.py -v
python3 hooks/agy-skill-recovery/test_agy_skill_recovery.py -v
python3 hooks/claude-skill-recovery/test_claude_skill_recovery.py -v
python3 hooks/codex-agent-depth-guard/test_codex_agent_depth_guard.py -v
python3 hooks/codex-skill-recovery/test_codex_skill_recovery.py -v
python3 skills/agy-run/tests/test_agy_run.py -v
python3 skills/claude-repo-memory-setup/tests/test_claude_repo_memory_setup.py -v
python3 skills/claude-run/tests/test_claude_run.py -v
python3 skills/codex-run/tests/test_codex_run.py -v
python3 skills/gemini-image/tests/test_gemini_image.py -v
```

---

## License

Licensed under the [Apache License 2.0](LICENSE).
