**English** | [简体中文](README.zh-CN.md)

# claude-skill-recovery

AI-native post-compaction skill governance and recovery for **Claude Code**. Unlike CLIs that drop all loaded skill bodies on compaction, Claude Code has a built-in, non-configurable post-compaction re-injection mechanism (`invoked_skills`)—yet its fixed MRU budget and cold-resume behavior still silently drop, truncate, or mis-retain critical skills. This fail-open single `SessionStart` (`matcher: "compact"`) hook surfaces a compact, prioritized candidate list right before the first post-compaction model turn so the active model autonomously decides which skills to keep as-is, reload via `Read`, or explicitly ignore.

Single-file script, Python 3.9+ standard library only, zero external dependencies, zero sidecar state files, zero sidecar LLM calls.

## Why It Exists

Claude Code natively re-injects previously invoked skills after compaction (`invoked_skills`), ordered most-recently-used (MRU) first, with a hard cap of **20,000 characters (~5K tokens) per skill** and **100,000 characters (~25K tokens) total**—and provides no setting to disable or tune it. In real long-running sessions, this fixed rule leaves **4 systematic gaps** plus **1 reverse-noise problem**:

1. **100K-char (~25K-token) MRU budget silently evicts long-lived manual skills**: Session-wide discipline or mode skills invoked early in a session—especially `manual-only` skills declaring `disable-model-invocation: true`—are silently evicted without warning once newer skills fill the 100K budget. Because `disable-model-invocation: true` also hides them from the system skill catalog and blocks the `Skill` tool, the model's only valid recovery path is calling `Read` on the exact `SKILL.md` path.
2. **100% amnesia on first compaction after a cold `--resume`**: If a session loads skills, exits without ever compacting, and later resumes with `--resume` and triggers its first compaction, native `invoked_skills` re-injects **0 skills**—because `--resume` rebuilds its in-memory table only from prior `invoked_skills` attachments, not from original `/skill` or `Skill` tool records.
3. **Silent tail truncation beyond 20,000 characters**: Any skill longer than 20,000 characters is truncated at its tail with only a generic footnote, so rules near the end silently stop taking effect unless the model proactively reads the missing tail.
4. **`Read`-only `SKILL.md` loads never enter native `invokedSkills`**: Skills opened directly via `Read`—including a `manual-only` skill you just rescued via `Read` after the previous compaction—never enter Claude Code's in-memory `invokedSkills` table, so they disappear again on the next compaction.
5. **Reverse noise from finished one-shot skills**: A just-completed one-shot skill sits at the top of the MRU list simply because it ran most recently—crowding out earlier long-lived skills and dragging stale instructions and old `ARGUMENTS` back into follow-up tasks.

**An AI-native middle ground**: Rather than fighting an un-disableable native mechanism or stuffing full skill bodies into a hook, `claude-skill-recovery` delivers a compact structured checklist on the first post-compaction frame and lets the active working model make a three-way decision: follow intact native skills without re-reading, call `Read` on exact disk paths to rescue missing skills or truncated tails (never calling `Skill` on `manual-only: yes`), explicitly ignore finished or unrelated skills even when natively re-injected, and report its decision in one concise line.

> **Background**: For empirical compaction analysis across coding agents and the rationale behind model-driven skill retention, see [this X post](https://x.com/xiaohuaxi28/status/2127056891130126396).

## Highlights

- **Single `SessionStart` hook (`matcher: "compact"`), zero `PreCompact` / `PreToolUse`**: Fires synchronously before the first post-compaction model request for both manual `/compact` and mid-turn auto-compaction—zero blind steps and zero per-tool-call overhead. Deliberately omits `PreCompact` (which dumps raw stdout to the terminal and pollutes compaction summaries on manual `/compact`) and `SessionStart(resume)` (the hook's `additionalContext` flushes with the compaction batch and remains visible after compact-exit-resume).
- **Two-branch multi-compaction state machine**: Built specifically around Claude Code's native re-injection—candidates genuinely absent from native retention are pruned after a clean decision turn without reload, while candidates retained natively (via `invoked_skills` or full-content `attachment(type="file")`) are never falsely pruned just because the model needed no `Read` call to keep following them. Interrupted, errored, unconverged, or uncertain turns conservatively stay pending.
- **Strict subagent isolation & active-branch tree reconstruction**: Avoids Claude Code's subagent hook pitfall where `transcript_path` still points to the parent transcript even when `agent_id` is set—validates `agent_id`, `session_id`, and directory/symlink/hardlink boundaries before reading the subagent's own transcript, and never falls back to parent or sibling logs. Walks `parentUuid` / `logicalParentUuid` across multiple `compact_boundary` nodes to reconstruct the exact active branch across `/rewind` forks and `/btw` sidechains.
- **Anti-spoofed extraction & 5-level hard budget protection**: Accepts only structured native records (manual `/skill`, successful `Skill` tool, and exact case-sensitive `Read` of `SKILL.md`), deduplicates by canonical `realpath` while preserving readable `SKILL.md` entry paths, flags `>20K` UTF-16 char skills as `likely-truncated`, and enforces `<= 8,500` UTF-16 code units across 5 degradation levels (L0–L4) to stay safely under Claude Code's 10,000-character `additionalContext` spill cap with strict 1:1 `v1` header parity.
- **Zero dependencies & fail-open**: Single-file Python 3.9+ standard library only, no external state files, no auxiliary LLM calls; reads raw UTF-8 `stdin`, emits single-line ASCII JSON (safe under `LC_ALL=C`), and exits `0` with `{}` on any non-target event, missing file, or unexpected error.

## Quick Install

Requirements: **Claude Code** with `SessionStart` hook support (verified on `2.1.331` / `2.1.335`) and **Python 3.9+** (standard library only).

### 1. Install the script

Copy (or symlink) `claude-skill-recovery.py` into `~/.claude/hooks/` and make it executable:

```bash
mkdir -p ~/.claude/hooks
cp hooks/claude-skill-recovery/claude-skill-recovery.py ~/.claude/hooks/claude-skill-recovery.py
chmod +x ~/.claude/hooks/claude-skill-recovery.py
```

*(You can also use `ln -sf /path/to/claude-skill-recovery.py ~/.claude/hooks/claude-skill-recovery.py` and ensure the target script has `+x` permission.)*

### 2. Register the `SessionStart` hook

Add the following entry under `hooks.SessionStart` in `~/.claude/settings.json` (if `hooks.SessionStart` already exists, append the `{ "matcher": "compact", ... }` object to the existing array):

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

### Important Setup Notes

1. **Coexists safely with other `SessionStart` hooks**: `hooks.SessionStart` is a list of matcher groups. Appending the `"matcher": "compact"` entry preserves all existing user-level and project-level `SessionStart` hooks without overwriting them, and the script accurately locates its own `v1` header even when multiple hooks' outputs are merged in the transcript.
2. **Accept workspace trust in new directories**: When starting an interactive Claude Code session in an untrusted workspace for the first time, accept the workspace trust prompt first; once trusted, user-level hooks in `~/.claude/settings.json` activate automatically.
3. **`timeout` and `statusMessage`**: `timeout: 10` gives the local stdlib script ample headroom (typical runs complete in tens of milliseconds), and `statusMessage` shows users a clear notice that the hook is handing post-compaction skill decisions to the model rather than blindly re-injecting everything.

## How It Works

1. **Single-hook synchronous lifecycle**:
   - Both manual `/compact` and mid-turn auto-compaction execute `PreCompact` → in-memory compaction → synchronous `SessionStart(source="compact")` directly before the first post-compaction model turn, followed by a single batch flush writing `compact_boundary`, `isCompactSummary`, native `invoked_skills`, and this hook's `hook_additional_context`.
   - Because injection completes before the first post-compaction inference and persists with the compaction batch, neither `PreCompact`, `PreToolUse`, `PostCompact`, `UserPromptSubmit`, nor `SessionStart(resume)` is needed.
2. **Model-driven three-way recovery & truncation alerts**:
   - Extracts structured manual `/skill` (`origin: manual`), successful `Skill` tool calls, and successful `Read` calls on exact `SKILL.md` files (`origin: auto`, while never downgrading an existing `manual` origin).
   - Safely parses bounded YAML frontmatter (up to 64 KiB, block-scalar safe) to detect `disable-model-invocation: true` (`manual-only: yes`) and streams UTF-16 length checks (fast-skipping files `<= 20,000` bytes) to flag `likely-truncated: yes (>20K chars)`.
   - Guides the model to follow intact native skills without re-reading, call `Read` on exact disk paths before acting for missing or truncated skills (reminding it that `Read`'s `offset` is a 1-based line number—not `20000` chars—and never to call `Skill` for `manual-only: yes`), explicitly drop finished or unrelated skills even if natively re-injected, and report its choice in one line.
3. **Stateless tree replay, subagent isolation & hard-budget protocol**:
   - Reconstructs the active linear chain directly from the transcript tree across compactions and `/rewind` branches, isolates subagents strictly to their own validated transcript path, and runs the two-branch multi-compaction state machine.
   - Emits an anti-spoofed `<!-- claude-skill-recovery:v1 ... -->` first-line header strictly 1:1 with rendered candidates, degrading gracefully across L0–L4 to guarantee `utf16_len <= 8,500` (leaving a 1,500-char safety margin under Claude Code's 10,000-char spill limit).
4. **Fail-open & locale safety**:
   - Decodes `stdin` as raw UTF-8 bytes (`errors="replace"`) and emits single-line ASCII JSON (`ensure_ascii=True`), tolerates malformed trailing JSONL lines, and fails open with `{}` and exit code `0` on any invalid event, invalid identity, missing disk candidate, or runtime error.

> **Architecture & Protocol Spec**: For the complete two-branch state machine, frozen `claude-skill-recovery:v1` wire contract, subagent boundary checks, anti-spoofing rules, and test matrix, see [DESIGN.md](DESIGN.md) (in Chinese).

## Verification & Troubleshooting

Run the offline unit test suite from the `claude-skill-recovery` directory (standard library `unittest`, no network or external dependencies):

```bash
python3 test_claude_skill_recovery.py -v
```

Quick fail-open sanity check against the installed script:

```bash
printf '{}' | "$HOME/.claude/hooks/claude-skill-recovery.py"
# Expected: {} (exit 0)
```

Common troubleshooting checks:

- **Hook never fires after compaction**:
  - Confirm you accepted the workspace trust prompt if running interactively in a newly opened directory.
  - Verify `~/.claude/hooks/claude-skill-recovery.py` exists and is executable (`chmod +x`), and `python3 --version` is 3.9+.
  - Verify `~/.claude/settings.json` is valid JSON with `"matcher": "compact"` under `hooks.SessionStart`.
- **A previously used skill is missing from the candidate list**: Confirm the `SKILL.md` file still exists on disk (exact case-sensitive filename `SKILL.md`), was not opened solely via `Bash` or a wrapper script instead of `Read`, was not discarded by `/rewind`, and was not already dropped in a prior clean post-compaction decision turn where it was absent from native retention.
- **No parent skills appear when a subagent compacts**: This is intentional isolation. Parent skills are never leaked into subagents; a subagent only recovers skills from its own validated subagent transcript, or fails open with `{}` if none exist.

## Known Boundaries

- **Cannot disable native `invoked_skills` or reclaim its context budget**: Claude Code does not expose any setting, environment variable, or hook output field to disable or filter native post-compaction re-injection (up to 100,000 characters). This hook closes the 4 native omission gaps and instructs the model to ignore finished skills behaviorally, but cannot physically strip natively re-injected entries or reclaim their tokens.
- **Recovery and compliance remain model-driven**: The hook only injects a structured candidate list and decision guidance after `compact`; whether to read, follow, or drop each skill—and how accurately rules are followed—remains up to the active working model.
- **Delayed retirement for ignored natively retained skills**: If the model silently or verbally ignores a skill that Claude Code natively retained, no tool event distinguishes "ignored" from "quietly followed." To guarantee active native skills are never falsely pruned, the state machine keeps such candidates until a future compaction drops them from native retention, after which they exit cleanly.
- **No post-compaction token usage or live native-retention list on the current compaction**: Because `SessionStart(compact)` runs before the new compaction batch flushes to disk, the script deliberately avoids misreporting pre-compaction `usage` as post-compaction context size; instead it reports each candidate's disk size and `>20K` truncation warning while letting the model check what is already intact above.
- **Local on-disk `SKILL.md` and standard channels only**: Deleted or uninstalled `SKILL.md` files are silently skipped (historical bodies are never replayed from transcripts), and indirect reads via `Bash` or custom scripts instead of the `Read` tool are outside tracking scope.
- **Unflushed subagent transcripts & `/rewind` zero-byte flush boundary**: If a subagent's own transcript has not flushed to disk yet (or a future Claude Code version changes subagent log layout), the hook strictly fails open with `{}` rather than reading the parent log. Similarly, in `2.1.335`, `/rewind` itself writes 0 bytes to disk until a new user message branches off the rewind target—so an immediate `/compact` before sending a new message cannot infer the rewind from disk alone, whereas once a new message is sent on the rewound branch, abandoned side-branch skills are cleanly excluded.
