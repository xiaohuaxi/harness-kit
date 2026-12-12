**English** | [简体中文](README.zh-CN.md)

# agy-goal-guard

Fail-open `PreInvocation` companion guard for **Antigravity CLI (`agy`)** built-in `/goal` continuations. Single-file script, Python 3.9+ standard library only, zero external dependencies.

> **Supported scope**: Verified against **Antigravity CLI (`agy`) `1.5.30`**. Because this guard matches the built-in `/goal` stop-hook message header in `transcript.jsonl`, it fails open (`{}`) if a future `agy` release changes that template.

## Why It Exists (External Patch for Current `agy` `/goal` Gaps)

Think of `agy-goal-guard` as a lightweight external patch around three concrete gaps observed in `agy 1.5.30`'s built-in `/goal` loop:

- **Prevents "zombie" `/goal` resurrection after hitting the native 10-continuation cliff**: In `agy 1.5.30`, an unconverged `/goal` hits an internal 10-continuation per-turn fuse and stops abruptly—**without summarizing progress and without closing the active `/goal` state**. On the very next unrelated user message (even a simple `"HI"`), the leftover `/goal` silently wakes back up and hijacks the turn for another 10 continuations unless the user explicitly cancels it. Setting the default cap to **`8`** (soft wrap-up at `8`, hard breaker at `9`) intervenes cleanly *before* hitting the native `10`-continuation cliff so the model summarizes and closes the goal properly.
- **Works around the stuck `Continuation: #1` counter & future-proofs against unlimited loops**: Built-in `/goal` currently prints `Continuation: #1` on every block instead of incrementing, so prompt-based rules cannot tell how many times it has looped. Meanwhile, official docs specify `/goal` has no iteration cap—if a future `agy` release raises or removes the internal 10-continuation fuse, this guard keeps a configurable cap in place.
- **Zero prompt boilerplate & non-invasive upgrades**: Ideal for voice-dictated workflows—invoke `/goal ...` normally without repeating continuation rules or marker names, while keeping `agy`'s native `/goal` stop hook intact so future upstream improvements continue to apply automatically.
- **Fail-open budget guard**: Unlike security barriers such as `agy-agent-depth-guard` (which fail closed), `agy-goal-guard` is a budget safety rail. Any I/O, JSON, or format anomaly quietly emits `{}` and exits `0` so normal sessions are never broken.

## How It Works

`agy-goal-guard` runs on `PreInvocation`, right after `agy`'s built-in `/goal` stop hook appends its continuation `SYSTEM_MESSAGE` to `transcript.jsonl` and right before the next model invocation:

1. **Bounded fast path**: Reads from EOF backwards using a bounded chunked scan (`fstat`-pinned initial size, capped at 4 MiB per line and 16 MiB total reverse scan). If the last non-`PreInvocation-SDK` step is not a verified built-in `/goal` stop-hook `SYSTEM_MESSAGE` (`type == "SYSTEM_MESSAGE"`, `source == "SYSTEM"`, matching the anchored built-in `/goal` header), the hook immediately returns `{}`. Normal conversations, tool-call loops, custom `Stop` hooks, and subagents incur zero injections.
2. **Per-turn counting across compactions and `/rewind`**: Walks backwards to the latest explicit user turn (`USER_INPUT` with `source == "USER_EXPLICIT"`), counting built-in `/goal` stop-hook blocks. `CHECKPOINT` compaction summaries between continuations and background task / subagent wakeups do not reset the count (a `CHECKPOINT` at the exact file tail passes through `{}`; a manual `/compact` recorded as `USER_EXPLICIT` starts a new turn boundary). When `/rewind` appends a branch with a lower `step_index`, abandoned branches covered by the rewind are skipped while valid active-branch history prior to the rewind point stays intact.
3. **Two-stage cap (default `N = 8`)**:
   - **Stage 1 — Soft wrap-up (at `count >= N` when no soft marker has been sent yet in this turn)**: Injects a concise `systemMessage` (`<!-- agy-goal-guard:v1 soft -->`, containing no literal HTML goal completion/cancellation comment markers) instructing the model to stop starting new work, summarize progress/blockers in the user's language, and close the goal cleanly with the completion or cancellation marker. With `N = 8`, continuations `1..7` run freely and continuation `8` is the wrap-up turn (finishing before `agy 1.5.30`'s native 10-continuation cliff).
   - **Stage 2 — Hard circuit breaker (next built-in `/goal` block after soft wrap-up)**: If the model ignores the wrap-up reminder (or auto-compaction drops it before the model sees it) and triggers another built-in `/goal` block in the same turn (continuation `9` under the default), the hook returns `terminationBehavior: "terminate"` with a marker and user-visible `errorMessage` before calling the model again.
4. **Residual goal recovery**: Because a hard stop exits before the model emits a completion/cancellation marker, `agy` keeps the previous `/goal` active. If the user's next clearly non-`/goal` message triggers that leftover goal at continuation `#1` (peeking up to 16 active steps past the turn boundary, skipping intervening bare `/compact` + `CHECKPOINT`), the hook detects its prior `hard` marker and injects a one-line hint telling the model to proceed if the user explicitly asked to continue or started a new `/goal`, or cancel the leftover goal otherwise (when `N = 1`, this residual guidance is merged into the `soft` wrap-up so the next block still hard-stops).

## Quick Install

Requirements: Python 3.9+ (standard library only) and Antigravity CLI (`agy`) with `PreInvocation` hook support.

1. Copy the script into your `agy` hooks directory and make it executable:

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-goal-guard/agy-goal-guard.py ~/.gemini/config/hooks/agy-goal-guard.py
chmod +x ~/.gemini/config/hooks/agy-goal-guard.py
```

2. Merge this hook entry into `~/.gemini/config/hooks.json` (macOS / Linux):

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

> **Windows note**: Expand `~` to an explicit path and use your Windows Python launcher (for example `py -3 "C:\Users\<you>\.gemini\config\hooks\agy-goal-guard.py"`). Windows execution has not been verified on native hardware yet.

> **Custom limit per config (macOS / Linux)**: Prefix the command without changing your shell profile:
> `"command": "AGY_GOAL_GUARD_MAX_CONTINUATIONS=3 python3 ~/.gemini/config/hooks/agy-goal-guard.py"`

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `AGY_GOAL_GUARD_MAX_CONTINUATIONS` | `8` | Maximum built-in `/goal` stop-hook continuations per user turn before soft wrap-up (`1..N-1` run freely, `N` requests graceful wrap-up, the next block after soft wrap-up hard-stops). Defaults to `8` so both soft wrap-up (`8`) and hard stop (`9`) stay ahead of `agy 1.5.30`'s native 10-continuation ceiling. Set to `0` to disable this guard and restore native `/goal` behavior. Invalid values (negative, non-integer, whitespace) log a warning to `stderr` and fall back to `8` instead of silently disabling protection. |

## Behavioral Notes & Boundaries

- **Counts stop-hook continuations, not tool calls**: One continuation can still run multiple tool calls, subagents, or background commands. If you want a tighter budget (e.g. `5`) or maximum headroom within `agy 1.5.30` (`9`), adjust `AGY_GOAL_GUARD_MAX_CONTINUATIONS` accordingly.
- **Native 10-continuation ceiling**: In `agy` `1.5.30`, the runtime itself stops after 10 per-turn stop-hook continuations without closing the active goal. Setting `N >= 10` means native stopping occurs before the local hard breaker (leaving no `hard` marker for Stage 0 residual recovery, or never reaching soft wrap-up when `N > 10`).
- **Headless / automated callers (`agy -p`)**: When Stage 2 hard-terminates, `agy -p` exits non-zero. Do not blindly retry non-zero exits in wrapper scripts without checking the error message, or retries can bypass the per-turn budget.
- **Offline `agy conversations compact`**: Only the active transcript file is inspected; if offline compaction rewrites older steps, the guard counts whatever remains and fails open safely.

## Running Tests

```bash
python3 hooks/agy-goal-guard/test_agy_goal_guard.py -v
```
