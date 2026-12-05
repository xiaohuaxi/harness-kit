**English** | [简体中文](README.zh-CN.md)

# agy-skill-recovery

AI-native post-compaction skill recovery for **Antigravity CLI (`agy`)**. When `/compact` or mid-turn auto-compaction evicts loaded skill bodies from context, this fail-open `PreInvocation` + `PreToolUse` hook presents a compact candidate list—along with post-compaction context usage and skill sizes—so the active model autonomously decides which skills to reload and which to drop.

Single-file script, Python 3.9+ standard library only, zero external dependencies, zero sidecar state files.

## Why It Exists

- **Compaction drops loaded skill bodies**: Both manual `/compact` and automatic compaction (`CHECKPOINT`) remove previously loaded skill bodies from the model's context window—whether invoked manually via `/skill` or loaded via `read_file`.
- **`manual-only` skills cannot auto-recover**: Skills with `disable-model-invocation: true` are omitted from the `<skills>` catalog. Once evicted, the model has no path to reload them unless you remember to manually invoke `/skill` again.
- **Mid-turn auto-compaction has a blind-step gap**: During mid-turn auto-compaction (and `/compact <message>`), `agy` writes `CHECKPOINT` *after* `PreInvocation` has already returned and immediately calls the model without firing a second `PreInvocation`. Pairing `PreInvocation` with a one-shot `PreToolUse` gate stops the first unrecovered tool batch before actions execute.
- **Selective recovery over all-or-nothing rules**: Instead of dropping every skill or blindly re-injecting every historical skill body on every compaction, the hook reports the post-compaction context footprint and each candidate's metadata and token size. The active model keeps only what still governs the ongoing task, drops the rest, and briefly reports its decision in one line.

> **Background**: For empirical compaction data across Claude Code, Codex, and Antigravity CLI (10,800+ sessions, 1,300+ compactions) and the rationale behind model-driven skill retention, see [this X post](https://x.com/xiaohuaxi28/status/2127056891130126396).

## Quick Install

Requirements: **Antigravity CLI (`agy`)** with `PreInvocation` and `PreToolUse` hook support (verified on `agy 1.5.20` and `1.5.25`) and **Python 3.9+** (standard library only).

1. Copy the script into your `agy` hooks directory and make it executable:

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-skill-recovery/agy-skill-recovery.py ~/.gemini/config/hooks/agy-skill-recovery.py
chmod +x ~/.gemini/config/hooks/agy-skill-recovery.py
```

2. Register both `PreInvocation` and `PreToolUse` in `~/.gemini/config/hooks.json` (if the file already exists, merge the `"agy-skill-recovery"` entry into the top-level JSON object; leave `timeout` unset to keep `agy`'s default 30-second timeout):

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

> **Why register both hooks?** `PreInvocation` handles bare `/compact` and injects the recovery checklist. `PreToolUse` (`"matcher": "*"`) acts as a one-shot gate that intercepts only the first unrecovered tool batch after mid-turn auto-compaction (or `/compact <message>`), routing cleanly into `PreInvocation` before tools run. Omitting `PreToolUse` still works for bare `/compact`, but leaves mid-turn auto-compaction unguarded until the next user turn.

## Optional Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `AGY_CLI_AUTO_COMPACT_OVERRIDE` | *(unset)* | Optional positive ASCII integer matching `agy`'s own auto-compact threshold override (e.g., `35000` or `200000`). When set in `agy`'s environment (or prefixed to the `PreInvocation` command), the recovery notice shows both post-compaction usage and threshold (e.g., `Context after compaction: ~15.5k / 35.0k tokens (auto-compact threshold)`). When unset or invalid, the hook never guesses a default threshold and reports only the post-compaction token usage. |

## How It Works

1. **Two-hook flow without deadlocks**:
   - After bare `/compact`, the next user message triggers `PreInvocation`, which injects the recovery checklist once (idempotent via a `v1` HTML comment marker).
   - After mid-turn auto-compaction or `/compact <message>`, if the first post-`CHECKPOINT` model turn proposes tool calls, `PreToolUse` denies the entire concurrent batch atomically and hands control straight into `PreInvocation`. Once the loop advances past that first post-`CHECKPOINT` model turn, `PreToolUse` always allows—guaranteeing zero deadlocks even if `PreInvocation` is omitted or fails open.
2. **Model-driven selective recovery**:
   - Tracks both manually invoked `/skill` (`origin: manual`) and completed `read_file` loads of installed `SKILL.md` files (`origin: auto`).
   - Displays post-compaction context usage alongside each candidate's `origin`, `manual-only` flag, retention status (`active` vs `retained`), and estimated size/tokens. To save tokens, `path` and `description` are omitted for regular non-built-in, non-ambiguous `manual-only: no` skills already listed in `<skills>`, and always shown for `manual-only: yes`, built-in skills, and duplicate-name disambiguation.
   - Instructs the model to reload any chosen skills first (using only `read_file` in its first tool batch), or skip reloading to drop them, and report its decision to the user in one concise line (skipped only when the reply must follow a strict machine-readable format such as raw JSON).
3. **Stateless transcript replay & fast path**:
   - Uses zero sidecar state files. Reconstructs the active branch directly from `agy`'s transcript (`transcript_full.jsonl` preferred), staying accurate across `/rewind`, multi-compaction epochs, user interrupts, and post-compaction reloads.
   - Discovers installed skills in `agy`'s precedence order: workspace ancestors up to `.git` (`.agents/`, `.agent/`, `_agents/`, `_agent/` `skills/`, `skills.json`, and `plugins/`), user global directories (`~/.gemini/config/`, `~/.gemini/antigravity-cli/skills`, `~/.agents/skills`), and built-in skills (`~/.gemini/antigravity-cli/builtin/skills`), honoring `~/.gemini/config/config.json` plugin enable/disable overrides.
   - Uses a fast reverse-lookup path so normal non-compacted or already-recovered turns exit in tens of milliseconds without full transcript scans.
4. **Fail-open safety**:
   - Reads `stdin` as raw bytes and emits strictly ASCII JSON, avoiding crashes on Unicode input under non-UTF-8 locales (`LC_ALL=C`, `PYTHONIOENCODING=ascii`).
   - On unsupported events, malformed input, missing transcripts, or any unexpected runtime error, always exits `0` fail-open: returns `{"decision": "allow"}` for `PreToolUse` (preserving `agy`'s native tool permission prompts rather than bypassing them) and `{}` for `PreInvocation`.

> **Architecture & Protocol Spec**: For the full state machine, frozen `agy-skill-recovery:v1` marker contract, `/rewind` monotonic stack, `mmap` fast path, and empirical findings against `agy 1.5.20`–`1.5.25`, see [DESIGN.md](DESIGN.md) (in Chinese).

## Known Boundaries

- **Text-only blind step after auto-compaction or `/compact <message>`**: If the first post-compaction model response emits plain text with zero tool calls, `PreToolUse` does not fire; recovery runs automatically on the next user turn's `PreInvocation`.
- **`/fork` sessions**: In `agy 1.5.20`, `/fork` creates a fresh transcript containing only post-fork steps, so skills loaded before the fork are not visible to the hook. Re-invoke any needed skill once after forking.
- **Skills deleted from disk**: Candidates are resolved strictly against installed `SKILL.md` files on disk without replaying historical bodies inline from transcripts. Skills removed, uninstalled, or excluded before compaction are silently skipped. Manual `/skill` records that include an explicit skill file path (`agy 1.5.25+`) are matched strictly against the discovered index without falling back to a same-name substitute; name-based fallback applies only to legacy path-less transcript records.
- **Non-`SKILL.md` symlink aliases**: Fast-path pre-screening checks for quoted `SKILL.md` paths to ignore prose mentions, so auto-loaded skills opened only through custom symlink filenames not ending in `SKILL.md` are not auto-discovered.

## Verification & Troubleshooting

Run the unit test suite (standard library `unittest`, no network or external dependencies):

```bash
python3 hooks/agy-skill-recovery/test_agy_skill_recovery.py -v
```

Quick checks if something looks unexpected:

- **Sanity-check fail-open execution**: Verify your Python environment runs the installed script cleanly:

```bash
printf '{}' | python3 ~/.gemini/config/hooks/agy-skill-recovery.py
# Expected: {} (exit 0)

printf '{"hookEventName":"PreToolUse"}' | python3 ~/.gemini/config/hooks/agy-skill-recovery.py
# Expected: {"decision": "allow"} (exit 0)
```

- **Hook never triggers after compaction**: Confirm `~/.gemini/config/hooks/agy-skill-recovery.py` exists and is executable (`chmod +x`), `python3 --version` is 3.9+, and `~/.gemini/config/hooks.json` is valid JSON with `PreInvocation` as a flat array and `PreToolUse` wrapped in `{"matcher": "*", "hooks": [...]}`.
- **A previously used skill is missing from the candidate list**: Verify the skill still exists on disk under a discovered skill directory (or an enabled plugin), was not already re-invoked or successfully `read_file`-loaded after the latest `CHECKPOINT`, and—for `origin: auto`—that its `read_file` call completed successfully rather than failing or being denied.
- **One tool batch was denied immediately after auto-compaction**: This is expected from the one-shot `PreToolUse` gate so `PreInvocation` can inject skill recovery before tools execute. The model immediately receives the candidate list on the next step, and subsequent tool calls proceed normally.
