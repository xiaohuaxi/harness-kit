**English** | [简体中文](README.zh-CN.md)

# claude-run

A cross-agent skill and Python CLI runner that drives local `claude -p` over bidirectional `stream-json` for bounded Claude Code tasks, supporting three-tier sandbox isolation, session `--resume`, live mid-turn `--steer`, graceful `--cancel`, background task draining, declarative external profiles, and `--list-models` discovery. Pure Python 3.9+ standard library with zero third-party dependencies.

## Key Features

- **Single-Process Foreground Lifecycle & Background Drain**: Runs `claude -p` in its own process group, publishes `CLAUDE_SESSION_ID=<uuid>` as soon as the session is ready, automatically waits for background Bash or subagent auto-wakeup rounds to finish before exiting, and emits structured `CLAUDE_RUN_META={...}` on `stderr` on exit for start/`--resume` runs (default `--timeout` is `3600`s; `--list-models` defaults to `45`s, `--steer` and `--cancel` client waits default to `15`s, and none of the three emits session META).
- **Full Agent Environment Preserved**: Never passes `--bare` or `--restricted`, preserving Claude Code's native rules, skills, hooks, and session loading behavior.
- **Three-Tier Sandbox & Directory Boundaries**:
  - `read-only` (default): `dontAsk` + 8 write/worktree/schedule tools removed + zero-write path precheck + pre/post workspace snapshot verification across `-C` and all `--add-dir` roots.
  - `--write` (`workspace-write`): `acceptEdits` (governs built-in file edits within `-C` and `--add-dir`) + mandatory fail-closed OS sandbox (`failIfUnavailable: true`, outbound network not opened by default) that primarily constrains Bash and its child processes. Pass repeatable `--allow-domain HOST` (exact host or `*.example.com` subdomain wildcard, optional `:port`; bare `*` and `*.com` are rejected) to allow additional outbound domains inside the Bash sandbox for that run only (not persisted across `--resume`). Pass `--max-sandbox <tier>` to cap effective permissions including inherited `--resume` sessions. Hooks, MCP servers, and built-in `WebFetch` run outside the Bash OS sandbox, and isolation assumes loaded host/project settings have not relaxed sandbox or permission boundaries.
  - `--yolo` (`danger-full-access`): `bypassPermissions` + explicit `sandbox.enabled: false`, while keeping non-interactive mode, locking, anti-recursion, timeout cleanup, and secret redaction.
- **Session Resume, Live Steering & Graceful Cancellation**: Guards each session with an exclusive `flock` for safe `--resume` (omitting `--profile` inherits the saved profile, explicitly switching to a different profile fails with `resume_profile_mismatch`, and `cwd` and `profile_fingerprint` are pinned) and exposes a concurrent per-session Unix domain socket for `--steer` and `--cancel`. Plain `--steer` immediately queues guidance to the running session without interrupting the active tool call (the client acceptance ack confirms queue delivery, not that Claude has finished handling it); `--steer --interrupt` is available only for rare cases where a long-running tool is stuck or clearly off-track and immediate abort is required (already-written disk side effects are not rolled back). `--cancel` gracefully stops an active run out-of-band (client exits `0` when accepted or `3` when no active run; cancelled runner exits `143` once process-group cleanup is confirmed, preserves `-o` and initial session metadata for `--resume`, and still runs post-cancel read-only snapshot checks in `read-only` mode).
- **OAuth Isolation, External Profiles & Guardrails**: Strips conflicting `ANTHROPIC_*` / `CLAUDE_CODE_USE_*` / `CLAUDE_CODE_OAUTH_*` variables and scans `settings.json` in official mode, never enables Fast mode, rejects nested invocations whenever any of `CLAUDE_RUN_ACTIVE`, `CODEX_RUN_ACTIVE`, or `AGY_RUN_ACTIVE` is active (only valid standalone `--list-models` is exempt) while injecting `CLAUDE_RUN_ACTIVE=1` into the child process, and redacts secrets across outputs and metadata. Effort precedence is explicit `-e` > saved `--resume` value > profile `default_effort` > `medium` (always explicitly passed to override local settings).

## Requirements & Platform Support

- **Operating System**: POSIX hosts only (**macOS**, **Linux**, and **WSL2**). Native Windows is not supported (`AF_UNIX`, `fcntl.flock`, and POSIX process-group signals are required).
- **Python**: Python 3.9+ (standard library only, zero external packages).
- **Claude Code CLI**: Local `claude` binary authenticated via OAuth or configured with an external profile.
  - Binary discovery order: `CLAUDE_BIN` → `PATH` → `~/.local/bin/claude` → `/usr/local/bin/claude` → `/opt/homebrew/bin/claude`.
  - Proxy bridging: if `HTTP_PROXY` / `HTTPS_PROXY` are unset while `ALL_PROXY` / `all_proxy` is set, `claude-run` bridges `ALL_PROXY` automatically.
- **OS Sandbox Dependencies for `--write`**:
  - **macOS**: uses built-in Seatbelt (no extra packages needed).
  - **Linux / WSL2**: requires `bubblewrap` (`bwrap`) and `socat`. If either is missing, `--write` fails closed with `sandbox_required_unavailable` (exit code `1`) rather than silently running unsandboxed.

## Installation

Copy or symlink the `claude-run` directory into your host agent's skills directory:

| Host | Skill directory |
| --- | --- |
| Claude Code | `~/.claude/skills/claude-run` |
| Codex | `~/.agents/skills/claude-run` |
| Antigravity (`agy`) | `~/.gemini/config/skills/claude-run` |

Example:

```bash
mkdir -p ~/.agents/skills
cp -R skills/claude-run ~/.agents/skills/claude-run
```

## Quick Examples

```bash
# List available models (official OAuth via initialize, or an external profile)
python3 skills/claude-run/scripts/claude_run.py --list-models
python3 skills/claude-run/scripts/claude_run.py --list-models --profile my-provider

# Run a read-only inspection (add --add-dir to allow reading reference files outside -C)
python3 skills/claude-run/scripts/claude_run.py \
  -m sonnet -e medium \
  -C /path/to/repo --add-dir /path/to/reference-docs \
  --session-id-file /tmp/claude-demo.sid \
  -o /tmp/claude-demo.out \
  "Review the authentication middleware and list concrete risks."

# Edit files inside an OS sandbox (--write) with an optional turn cap
python3 skills/claude-run/scripts/claude_run.py \
  -m opus -e high -C /path/to/repo --write --max-turns 20 \
  "Fix the parser edge case and run the unit test suite."

# Run against an external Anthropic-compatible provider profile
python3 skills/claude-run/scripts/claude_run.py \
  --profile my-provider -C /path/to/repo "Summarize the module boundaries."

# Resume a finished session (inherits saved cwd/profile/sandbox/model/effort/add-dirs;
# omitting --profile keeps the saved profile, while passing a different --profile fails with resume_profile_mismatch)
python3 skills/claude-run/scripts/claude_run.py \
  --resume /tmp/claude-demo.sid "List the regression tests needed to cover option B."

# Live-steer a currently running turn (immediately queues guidance without interrupting the active tool)
python3 skills/claude-run/scripts/claude_run.py \
  --steer /tmp/claude-demo.sid "Skip the migration script; focus only on unit tests."

# Hard-interrupt steer (use ONLY when a long-running tool is stuck or clearly off-track)
python3 skills/claude-run/scripts/claude_run.py \
  --steer /tmp/claude-demo.sid --interrupt "Stop the full build and run only test_auth.py."

# Gracefully cancel an active run (exits 0 when accepted, 3 if no active run)
python3 skills/claude-run/scripts/claude_run.py --cancel /tmp/claude-demo.sid
```

## External Profiles (`--profile`)

Named external profiles are loaded strictly from `<CLAUDE_CONFIG_DIR>/profiles/<name>.json` (default `~/.claude/profiles/<name>.json`; never auto-discovered from `-C`). Profile names must match `[A-Za-z0-9_-]+`.

Example `~/.claude/profiles/my-provider.json`:

```json
{
  "description": "External Anthropic-compatible provider profile",
  "required_env": ["PROVIDER_API_KEY"],
  "unset_env": ["ANTHROPIC_API_KEY"],
  "env": {
    "ANTHROPIC_BASE_URL": "https://api.example.com/anthropic",
    "ANTHROPIC_AUTH_TOKEN": "${PROVIDER_API_KEY}",
    "ANTHROPIC_MODEL": "provider-model-default"
  },
  "default_model": "provider-model-default",
  "default_effort": "medium",
  "disable_subagents": true,
  "models": [
    {"slug": "provider-model-default", "efforts": ["low", "medium", "high", "xhigh", "max"], "default": true},
    {"slug": "provider-model-fast", "efforts": ["low", "medium", "high", "xhigh", "max"]}
  ]
}
```

- `launcher` (optional): absolute path string or `argv` list for a trusted wrapper binary (relative paths and reserved runner flags are rejected).
- `${VAR}` values in `env` perform single-pass lookup against the parent environment (no shell evaluation); secrets are redacted across outputs, metadata, and error messages, and `cost_usd` is reported as `null`.
- A credential-free `profile_fingerprint` covering the declared endpoint, canonical launcher path/arguments, and effective child `CLAUDE_CONFIG_DIR` is saved in session metadata so `--resume` permits key rotation against the same endpoint while rejecting endpoint, config-root, or launcher changes. Note that an opaque wrapper at the same path silently rerouting upstream inside its own script cannot be detected by the fingerprint.

## Running Tests

Run the offline unit and fake-CLI protocol integration test suite (zero API quota spent):

```bash
python3 skills/claude-run/tests/test_claude_run.py -v
```

For architecture, bidirectional `stream-json` state machine, lock invariants, and security boundaries, see [DESIGN.md](DESIGN.md).
