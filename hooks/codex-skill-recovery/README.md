**English** | [简体中文](README.zh-CN.md)

# codex-skill-recovery

AI-native post-compaction skill recovery for **Codex CLI**. When manual `/compact` or automatic compaction evicts loaded skill bodies from context, this fail-open single `SessionStart` hook surfaces a compact candidate list—along with optional post-compaction context usage and each skill's size—so the active model autonomously decides which skills to reload and which to drop.

Single-file script, Python 3.8+ standard library only, zero external dependencies, zero sidecar state files, zero sidecar LLM calls.

## Why It Exists

- **Compaction evicts loaded skill bodies**: Both manual `/compact` and automatic compaction (`PreTurn`, `MidTurn`, `PostTurn`) remove previously loaded skill bodies from the compacted prefix—whether invoked explicitly via `$skill` or read implicitly via shell/file tools.
- **`manual-only` skills cannot auto-recover**: Skills declaring `policy.allow_implicit_invocation: false` in `agents/openai.yaml` are omitted from the re-rendered `Available skills` catalog. Once evicted, the model loses both their rules and any catalog entry to rediscover them, risking silent rule drift unless you remember to manually invoke `$skill` again.
- **An AI-native middle ground**: Blindly dropping everything breaks active workflows, while unconditionally re-injecting every historical skill body pollutes unrelated follow-up tasks and quickly hits Codex's 2,500-token `additionalContext` output-spill limit. Instead, this hook gives the active working model a concise, token-budgeted summary so it can weigh retention against the ongoing task, reload only what still applies, drop the rest, and briefly report its decision in one line.

> **Background**: For empirical compaction analysis across coding agents and the rationale behind model-driven skill retention, see [this X post](https://x.com/xiaohuaxi28/status/2127056891130126396).

## Highlights

- **Single `SessionStart` hook (`matcher = "compact|resume"`), zero `PreToolUse`**: Codex routes all Root-session compaction paths into `SessionStart(source="compact")` before the first post-compaction model turn—meaning zero per-tool-call hook overhead and zero blind steps in Root sessions.
- **Full compaction coverage + precise `/resume` fallback**: Covers manual `/compact`, `PreTurn` / `MidTurn` / `PostTurn` auto-compaction, and the "compact, exit immediately, then `/resume`" gap (where Codex's in-memory `compact` trigger is lost across restarts), with idempotent `v1` deduplication so ordinary `/resume` sessions never misfire.
- **Dual-source tracking & faithful rollout replay**:
  - Tracks both explicit `$skill` invocations (`origin: manual`) and implicit `SKILL.md` reads via `CommandExecution` / compatible tool calls (`origin: auto`), keyed by canonical `realpath` so same-name skills at different paths stay independent.
  - Follows `history_base` chains to stay accurate across `thread/revert` and referenced forks.
  - Checks `compacted.payload.replacement_history` to skip skills that already survived in a background compaction's live suffix.
  - Enforces a built-in **2,200-token hard output budget** (with graceful degradation) so Codex's 2,500-token `output_spill` never truncates or corrupts the protocol header.
- **Zero dependencies & fail-open**: Python 3.8+ standard library only, no sidecar state files, no auxiliary LLM calls; reads raw UTF-8 bytes, emits strictly ASCII JSON, and always exits `0` with `{}` on any unexpected input or error.

## Quick Install

Requirements: **Codex CLI** with `SessionStart` hook support (verified on `codex-cli 0.172.0`, where hooks are enabled by default) and **Python 3.8+** (standard library only).

### 1. Install the script

Copy `codex-skill-recovery.py` into your Codex hooks directory and make it executable:

```bash
mkdir -p "${CODEX_HOME:-$HOME/.codex}/hooks"
cp hooks/codex-skill-recovery/codex-skill-recovery.py "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"
chmod +x "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"
```

### 2. Register the `SessionStart` hook

Choose **one** of the two configuration formats below at the `~/.codex/` layer:

#### Option A: `~/.codex/config.toml`

```toml
[[hooks.SessionStart]]
matcher = "compact|resume"

[[hooks.SessionStart.hooks]]
type = "command"
command = 'python3 "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"'
statusMessage = "codex-skill-recovery: let model recover skills after compaction"
```

#### Option B: `~/.codex/hooks.json`

If `~/.codex/hooks.json` already exists, merge the `SessionStart` entry into `"hooks"`:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "compact|resume",
        "hooks": [
          {
            "type": "command",
            "command": "python3 \"${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py\"",
            "statusMessage": "codex-skill-recovery: let model recover skills after compaction"
          }
        ]
      }
    ]
  }
}
```

### Important Setup Notes

1. **Choose ONLY ONE representation per config layer (`config.toml` OR `hooks.json`)**: If the same layer (such as `~/.codex/`) defines non-empty hooks in both `config.toml` and `hooks.json`, Codex emits an error-level warning on every startup (`loading hooks from both ... prefer a single representation for this layer`).
2. **Approve Hook Trust before first use**: Starting in **Codex `0.172.0+`**, unmanaged user-level and project-level hooks default to `Untrusted` and will not run until approved. After adding or editing the hook configuration, start an interactive Codex TUI session and trust the hook from the startup review prompt or the `/hooks` panel (Codex persists the trust record automatically under `[hooks.state]` in `~/.codex/config.toml`). For non-interactive automation or CI runs, pass `--dangerously-bypass-hook-trust`.
3. **Optional `additionalContextLimit`**: Codex defaults to spilling `additionalContext` above `2,500` tokens. Because `codex-skill-recovery.py` enforces its own built-in `2,200`-token hard budget out of the box, no extra setting is needed. If you want to raise or disable Codex's spill ceiling on this handler (for instance in environments combining multiple hooks or custom budgets), you can optionally add `additionalContextLimit = 4096` (or `0` to disable spilling) to the command hook entry.
4. **Optional `statusMessage`**: `statusMessage` sets the hook's status prompt while running and also serves as its display name in Codex's `/hooks` panel.

## How It Works

1. **Single-hook lifecycle & `/resume` precision guard**:
   - Manual `/compact` and `PreTurn` / `MidTurn` / `PostTurn` auto-compaction all flush `type: "compacted"` to the rollout and invoke `SessionStart(source="compact")` before the first post-compaction model turn.
   - If the user exits right after compaction and later runs `/resume`, `SessionStart(source="resume")` runs the exact same recovery **only** when no `v1` recovery marker and no post-compaction conversation or tool progress exist after the latest compaction boundary.
2. **Model-driven selective recovery**:
   - Tracks explicit `$skill` injections (`origin: manual`) and completed read commands targeting installed `SKILL.md` files (`origin: auto`), reading `<skill_dir>/agents/openai.yaml` to detect `policy.allow_implicit_invocation: false` (`manual-only: yes`).
   - Checks the post-compaction `world_state` catalog to omit redundant `path` and `description` fields for non-ambiguous `manual-only: no` skills already visible in `Available skills`, while always preserving full paths for `manual-only: yes`, system, ambiguous, or catalog-absent skills.
   - Reports authoritative post-compaction token usage from the rollout's `event_msg.token_count` when available (never guessing from external config files), and instructs the model to reload kept skills from disk using its available file/shell tool before acting, drop the rest, and report its decision in one concise line.
3. **Stateless replay & hard-budget protocol**:
   - Reconstructs active history directly from `transcript_path` and its `history_base` chain, replays multi-compaction epochs with interrupted-turn pending protection, excludes skills already surviving in `replacement_history`, and prefixes output with an anti-spoofed `<!-- codex-skill-recovery:v1 ... -->` header guaranteed to match the rendered candidates under the 2,200-token ceiling.
4. **Fail-open safety**:
   - Decodes `stdin` as raw UTF-8 bytes and writes single-line ASCII JSON, preventing crashes under non-UTF-8 locales (`LC_ALL=C`). Unparseable individual rollout lines are skipped while recovery continues over the remaining valid history; any unsupported event, subagent session, missing/unreadable file, or unexpected runtime exception fails open by outputting `{}` and exiting `0`.

> **Architecture & Protocol Spec**: For the complete multi-epoch state machine, frozen `codex-skill-recovery:v1` wire contract, `history_base` reconstruction, anti-spoofing rules, and verification details, see [DESIGN.md](DESIGN.md) (in Chinese).

## Verification & Troubleshooting

Run the unit test suite from the `codex-skill-recovery` directory (standard library `unittest`, no network or external dependencies):

```bash
python3 test_codex_skill_recovery.py -v
```

Quick fail-open sanity check against the installed script:

```bash
printf '{}' | python3 "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"
# Expected: {} (exit 0)
```

Common troubleshooting checks:

- **Hook never fires after compaction**:
  - Verify Hook Trust has been approved in Codex TUI's startup prompt or `/hooks` (or pass `--dangerously-bypass-hook-trust` in non-interactive runs).
  - Verify `"${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"` exists, has execute permission (`chmod +x`), and `python3 --version` is 3.8+.
  - Confirm `matcher` is `"compact|resume"` under `SessionStart`.
- **Startup error about loading hooks from both `config.toml` and `hooks.json`**: Keep all user-level hooks in only one of `~/.codex/config.toml` or `~/.codex/hooks.json`, and remove hooks from the other file.
- **A previously used skill is missing from the candidate list**: Check that the `SKILL.md` file still exists on disk, was not already preserved in `replacement_history` or reloaded after the latest compaction, and—for `origin: auto`—was read with a recognized read-only command that exited `0`.

## Known Boundaries

- **Root sessions only (no subagent compaction)**: In Codex `0.172.0`, subagent compaction skips `SessionStart(compact)` and `SubagentStart`, while `PostCompact` cannot inject `additionalContext`. Covering subagents would require a global `PreToolUse` hook on every Root tool call plus role filtering for inherited skills; v1 therefore intentionally targets Root sessions only.
- **Cold `.jsonl.zst` ancestors in `history_base`**: To stay dependency-free on Python 3.8+, `history_base` traversal reads plain `.jsonl` files only. If a referenced ancestor rollout has already been compressed to `.jsonl.zst`, traversal stops gracefully and recovers from locally readable records without error.
- **Dynamically constructed or obfuscated shell reads**: Structured `parsed_cmd` reads and direct read-only shell commands (`cat`, `sed`, `head`, `tail`, `bat`, `nl`, `awk`, `less`, `more`) targeting `SKILL.md` are tracked accurately, but reads hidden inside wrapper scripts or dynamically computed paths cannot be statically inferred.
- **Deleted, uninstalled, or remote/cloud-only skills**: Candidates resolve strictly against local `SKILL.md` files on disk (standard project/user/system/admin locations plus local roots listed in `world_state`). Deleted local skills are silently skipped, and remote cloud-only skills are out of discovery scope.
- **Skills disabled in `config.toml` that remain on disk**: The hook does not parse `[[skills.config]]` disable entries in `config.toml`. If a disabled skill's `SKILL.md` was manually inspected via shell and surfaces as `origin: auto`, the recovery prompt instructs the model to drop non-active `origin: auto` candidates directly.
