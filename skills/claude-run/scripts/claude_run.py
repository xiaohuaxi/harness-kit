#!/usr/bin/env python3
"""Run, resume, or live-steer a local Claude Code agent via bidirectional stream-json.

3-tier sandbox permissions:
  - read-only (default): dontAsk + 8 write/worktree/schedule tools removed + path precheck + pre/post snapshot.
  - workspace-write (--write): acceptEdits + mandatory fail-closed OS sandbox (failIfUnavailable: true).
  - danger-full-access (--yolo): bypassPermissions + explicit sandbox.enabled: false.

Strictly Python 3.8+ standard library only.
"""

import argparse, json, math, os, sys, time, uuid
from contextlib import suppress
from typing import Any, Dict, List, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import claude_core as core  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="claude_run.py",
        description="Run, resume, or live-steer a bounded Claude Code task over bidirectional stream-json with 3-tier sandbox isolation, background task draining, and per-session concurrency locking.",
    )
    p.add_argument("task", nargs="?", default=None, help="Task prompt (or steer message with --steer). Mutually exclusive with --prompt-file.")
    p.add_argument("--prompt-file", default=None, help="Read UTF-8 task/steer prompt from a file (mutually exclusive with positional task).")
    p.add_argument("-m", "--model", default=None, help="Model alias (default/opus/sonnet/haiku/fable) or full model slug (preserves [1m] suffix).")
    p.add_argument("-e", "--effort", default=None, choices=core.EFFORT_CHOICES, help="Reasoning effort level (default: medium; explicitly passed to override local settings).")
    p.add_argument("-C", "--cwd", default=None, help="Target project/repository working directory (default: current directory).")
    p.add_argument("--add-dir", action="append", default=[], help="Additional accessible directory (repeatable; persists across --resume).")
    p.add_argument("-s", "--sandbox", default=None, choices=core.SANDBOX_CHOICES, help="Sandbox tier: read-only (default), workspace-write, or danger-full-access.")
    p.add_argument("--write", action="store_true", default=False, help="Shorthand for --sandbox workspace-write (mandatory fail-closed OS sandbox).")
    p.add_argument("--yolo", action="store_true", default=False, help="Shorthand for --sandbox danger-full-access (unsandboxed, bypassPermissions).")
    p.add_argument("--max-sandbox", default=None, choices=core.SANDBOX_CHOICES, help="Upper bound on effective sandbox tier (checked after resolving --resume inherited permissions).")
    p.add_argument("--allow-domain", action="append", default=[], metavar="HOST", help="Additional outbound domain permitted inside the --write Bash sandbox for this run only (repeatable; exact host or *.example.com; not persisted across --resume).")
    p.add_argument("--resume", default=None, help="Resume a managed session by UUID or .sid file path.")
    p.add_argument("--steer", default=None, help="Send a live mid-turn steer message to an active session (UUID or .sid file path).")
    p.add_argument("--cancel", default=None, help="Cancel an active session by UUID or .sid file path.")
    p.add_argument("--interrupt", action="store_true", default=False, help="Requires --steer. Hard-interrupt the active turn before injecting the steer message. CAUTION: default to plain --steer; only use --interrupt when a long-running tool is stuck or clearly off-track and immediate abort is required.")
    p.add_argument("--session-id-file", default=None, help="Atomically write the session UUID to this file once the session is ready.")
    p.add_argument("--thread-id-file", dest="session_id_file", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    p.add_argument("--conversation-file", dest="session_id_file", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    p.add_argument("-o", "--output", default=None, help="Atomically write the final verified reply to this file (never overwritten on failure).")
    p.add_argument("--timeout", type=float, default=None, help="Overall timeout in seconds (default: 3600; --list-models default: 45).")
    p.add_argument("--max-turns", type=int, default=None, help="Maximum agent turns allowed (positive integer >= 1).")
    p.add_argument("--list-models", action="store_true", default=False, help="List available models and supported effort levels, then exit (read-only).")
    p.add_argument("--profile", default=None, help="Named external provider profile from <CLAUDE_CONFIG_DIR>/profiles/<name>.json.")
    return p


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Enforce static mutual-exclusion and range constraints (exits with code 2 on error)."""
    explicit_sb = _explicit_cli_sandbox(args)
    raw_domains = getattr(args, "allow_domain", None) or ()
    max_sandbox = getattr(args, "max_sandbox", None)
    checks = (
        (args.task is not None and args.prompt_file is not None, "positional task and --prompt-file are mutually exclusive"),
        (args.resume is not None and args.steer is not None, "--resume and --steer are mutually exclusive"),
        (args.cancel is not None and args.resume is not None, "--cancel and --resume are mutually exclusive"),
        (args.cancel is not None and args.steer is not None, "--cancel and --steer are mutually exclusive"),
        (int(args.sandbox is not None) + int(bool(args.write)) + int(bool(args.yolo)) >= 2, "-s/--sandbox, --write, and --yolo are mutually exclusive"),
        (args.interrupt and args.steer is None, "--interrupt can only be used together with --steer"),
        (args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0), "--timeout must be a finite positive number"),
        (args.max_turns is not None and args.max_turns <= 0, "--max-turns must be a positive integer (>= 1)"),
        (
            args.list_models and any((
                args.task is not None, args.prompt_file is not None, args.model is not None, args.effort is not None,
                args.resume is not None, args.steer is not None, args.cancel is not None, args.interrupt, args.max_turns is not None,
                args.sandbox is not None, args.write, args.yolo, max_sandbox is not None, bool(raw_domains),
                args.cwd is not None, bool(args.add_dir), args.output is not None, args.session_id_file is not None,
            )),
            "--list-models only accepts --profile and --timeout; cannot combine with execution options",
        ),
        (
            args.steer is not None and any((
                args.model is not None, args.effort is not None, args.cwd is not None, bool(args.add_dir),
                args.sandbox is not None, args.write, args.yolo, max_sandbox is not None, bool(raw_domains),
                args.profile is not None, args.max_turns is not None, args.session_id_file is not None,
                args.output is not None, args.list_models, args.cancel is not None,
            )),
            "--steer cannot be combined with session configuration options (-m, -e, -C, --add-dir, -s/--write/--yolo, --max-sandbox, --allow-domain, --profile, --max-turns, --session-id-file, -o)",
        ),
        (
            args.cancel is not None and any((
                args.task is not None, args.prompt_file is not None,
                args.model is not None, args.effort is not None, args.cwd is not None, bool(args.add_dir),
                args.sandbox is not None, args.write, args.yolo, max_sandbox is not None, bool(raw_domains),
                args.profile is not None, args.max_turns is not None, args.session_id_file is not None,
                args.output is not None, args.list_models, args.resume is not None, args.steer is not None, args.interrupt,
            )),
            "--cancel only accepts --timeout; cannot combine with task, --prompt-file, or session options",
        ),
        (
            explicit_sb is not None and core.sandbox_exceeds_limit(explicit_sb, max_sandbox),
            "requested sandbox '%s' exceeds --max-sandbox '%s'" % (explicit_sb, max_sandbox),
        ),
        (
            bool(raw_domains) and explicit_sb is not None and explicit_sb != "workspace-write",
            "--allow-domain requires workspace-write (--write)",
        ),
        (
            bool(raw_domains) and args.resume is None and explicit_sb != "workspace-write",
            "--allow-domain requires --write (-s workspace-write)",
        ),
    )
    for bad, msg in checks:
        if bad:
            parser.error(msg)
    for raw_domain in raw_domains:
        try:
            core.validate_allow_domain(core.decode_cli_text(raw_domain))
        except (ValueError, core.ClaudeRunError) as exc:
            parser.error("--allow-domain: %s" % exc)


def read_prompt_input(
    args: argparse.Namespace, stdin_stream: Any = None, startup_cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None, deadline: Optional[float] = None,
    signal_ctrl: Optional[core.SignalController] = None,
) -> str:
    """Read UTF-8 prompt from positional task, --prompt-file, or non-TTY stdin."""
    if signal_ctrl is not None:
        signal_ctrl.check_cancelled()
    if deadline is not None and time.monotonic() >= deadline:
        raise core.TimeoutFailure("Timed out before reading task prompt.")
    if args.task is not None:
        text = core.decode_cli_text(args.task)
    elif args.prompt_file is not None:
        path = core.expand_path_with_env(args.prompt_file, env, base_dir=startup_cwd)
        if not os.path.isfile(path):
            raise core.ClaudeRunError("Prompt file does not exist: %s" % core.fs_to_utf8_text(path), reason="missing_prompt_file")
        text = core.read_file_utf8(path)
    else:
        src = sys.stdin if stdin_stream is None else stdin_stream
        if hasattr(src, "isatty") and src.isatty():
            raise core.ClaudeRunError("No task prompt provided and stdin is a TTY; pass a positional prompt, --prompt-file, or pipe UTF-8 input on stdin.", reason="missing_prompt")
        text = core.read_stdin_utf8(src, deadline=deadline, signal_ctrl=signal_ctrl)
    if not text.strip():
        raise core.ClaudeRunError("Task prompt cannot be empty or whitespace-only.", reason="empty_prompt")
    return text


def _explicit_cli_sandbox(args: argparse.Namespace) -> Optional[str]:
    return "workspace-write" if args.write else ("danger-full-access" if args.yolo else (str(args.sandbox) if args.sandbox is not None else None))


def _handle_simple_mode_error(exc: BaseException, label: str, secrets: Sequence[str], stderr_stream: Any) -> int:
    err_dl = time.monotonic() + core.STDERR_FAIL_WRITE_TIMEOUT
    if isinstance(exc, core.CancelledSignal):
        with suppress(OSError, core.TimeoutFailure):
            core.write_stderr_utf8("claude-run: %s cancelled by signal %d\n" % (label, exc.signum), stream=stderr_stream, deadline=err_dl)
        return exc.exit_code
    assert isinstance(exc, core.ClaudeRunError)
    with suppress(OSError, core.TimeoutFailure):
        core.write_stderr_utf8("claude-run: %s\n" % core.sanitize(str(exc), secrets), stream=stderr_stream, deadline=err_dl)
    return exc.exit_code


def _run_list_models(args: argparse.Namespace, env: Dict[str, str], startup_cwd: str, sig_ctrl: core.SignalController, stdout_stream: Any = None, stderr_stream: Any = None) -> int:
    secrets: List[str] = []
    try:
        timeout = args.timeout if args.timeout is not None else core.LIST_MODELS_DEFAULT_TIMEOUT
        deadline = time.monotonic() + timeout
        config_dir = core.resolve_config_dir(env, startup_cwd=startup_cwd)
        profile = core.load_profile(args.profile, config_dir) if args.profile is not None else None
        if profile is not None and profile["has_models_key"]:
            secrets = core.collect_profile_static_secrets(profile, env)
            lines = core.format_profile_static_models(profile)
        else:
            if profile is None:
                core.scan_official_settings_conflicts(config_dir, cwd=startup_cwd)
            launcher = profile["launcher"] if (profile and profile.get("launcher")) else [core.find_claude_binary(env, startup_cwd=startup_cwd)]
            child_env, secrets, _ = core.build_child_env(env, config_dir, "read-only", profile=profile, launcher_argv=launcher, startup_cwd=startup_cwd)
            lines = core.run_list_models_via_initialize(launcher, child_env, startup_cwd, timeout, sig_ctrl, secrets=secrets)
        safe_lines = [core.sanitize(ln, secrets) for ln in lines]
        try:
            core.write_stdout_utf8("\n".join(safe_lines) + "\n", stream=stdout_stream, deadline=deadline, signal_ctrl=sig_ctrl)
        except OSError as exc:
            raise core.ClaudeRunError("Failed writing --list-models output to stdout: %s" % exc, reason="io_error") from exc
        return core.EXIT_OK
    except (core.CancelledSignal, core.ClaudeRunError) as exc:
        return _handle_simple_mode_error(exc, "--list-models", secrets, stderr_stream)


def _run_steer(args: argparse.Namespace, env: Dict[str, str], startup_cwd: str, sig_ctrl: core.SignalController, stdin_stream: Any = None, stdout_stream: Any = None, stderr_stream: Any = None) -> int:
    try:
        core.check_not_nested(env)
        timeout = args.timeout if args.timeout is not None else core.STEER_CLIENT_MAX_TIMEOUT
        deadline = time.monotonic() + timeout
        sig_ctrl.set_raise_mode(False)
        session_id = core.resolve_session_id_arg(
            args.steer, environment=env, startup_cwd=startup_cwd,
            wait_missing_path=True, deadline=deadline, signal_ctrl=sig_ctrl,
            missing_exit_code=core.EXIT_ERROR, missing_reason="session_id_file_not_ready",
        )
        message = read_prompt_input(args, stdin_stream=stdin_stream, startup_cwd=startup_cwd, env=env, deadline=deadline, signal_ctrl=sig_ctrl)
        sig_ctrl.check_cancelled()
        resp = core.steer_active_session(
            core.resolve_state_dir(env, startup_cwd=startup_cwd), session_id, message,
            interrupt=bool(args.interrupt), timeout=timeout, deadline=deadline, signal_ctrl=sig_ctrl,
        )
        core.write_stdout_utf8(json.dumps(resp, ensure_ascii=False) + "\n", stream=stdout_stream)
        return core.EXIT_OK
    except (core.CancelledSignal, core.ClaudeRunError) as exc:
        secrets = core.collect_secret_values(parent_env=env)
        if isinstance(exc, core.ClaudeRunError) and exc.payload is not None:
            safe_payload = core.sanitize_json_value(exc.payload, secrets)
            core.write_stdout_utf8(json.dumps(safe_payload, ensure_ascii=False) + "\n", stream=stdout_stream)
        return _handle_simple_mode_error(exc, "--steer", secrets, stderr_stream)


def _run_cancel(args: argparse.Namespace, env: Dict[str, str], startup_cwd: str, sig_ctrl: core.SignalController, stdout_stream: Any = None, stderr_stream: Any = None) -> int:
    try:
        core.check_not_nested(env)
        timeout = args.timeout if args.timeout is not None else core.CANCEL_CLIENT_DEFAULT_TIMEOUT
        deadline = time.monotonic() + timeout
        sig_ctrl.set_raise_mode(False)
        session_id = core.resolve_session_id_arg(
            args.cancel, environment=env, startup_cwd=startup_cwd,
            wait_missing_path=True, deadline=deadline, signal_ctrl=sig_ctrl,
            missing_exit_code=core.EXIT_NO_ACTIVE, missing_reason="no_active_session",
        )
        sig_ctrl.check_cancelled()
        resp = core.cancel_active_session(
            core.resolve_state_dir(env, startup_cwd=startup_cwd), session_id,
            timeout=timeout, deadline=deadline, signal_ctrl=sig_ctrl,
        )
        out_resp = dict(resp)
        out_resp.setdefault("message", "cancellation requested; wait for runner process to exit")
        core.write_stdout_utf8(json.dumps(out_resp, ensure_ascii=False) + "\n", stream=stdout_stream)
        return core.EXIT_OK
    except (core.CancelledSignal, core.ClaudeRunError) as exc:
        secrets = core.collect_secret_values(parent_env=env)
        if isinstance(exc, core.ClaudeRunError) and exc.payload is not None:
            safe_payload = core.sanitize_json_value(exc.payload, secrets)
            core.write_stdout_utf8(json.dumps(safe_payload, ensure_ascii=False) + "\n", stream=stdout_stream)
        return _handle_simple_mode_error(exc, "--cancel", secrets, stderr_stream)


def _run_cancel_readonly_check(
    plan: Optional[Dict[str, Any]],
    pre_snapshot: Optional[Dict[str, Dict[str, Any]]],
    meta: Dict[str, Any],
    secrets: Sequence[str],
    stderr_stream: Any,
    sig_ctrl: core.SignalController,
) -> None:
    """Bounded, cancel-safe post-cancellation read-only workspace snapshot check.

    Emits a warning to stderr and sets meta['readonly_check'], without auto-rollback
    or altering the cancellation exit code.
    """
    if not plan or plan.get("sandbox") != "read-only":
        meta["readonly_check"] = "not_applicable"
        return
    if pre_snapshot is None:
        meta["readonly_check"] = "unverified"
        return
    try:
        with sig_ctrl.defer():
            snap_dl = time.monotonic() + core.READONLY_CANCEL_SNAPSHOT_TIMEOUT
            post_snap = core.snapshot_workspace(plan["protected_roots"], deadline=snap_dl, signal_ctrl=None)
            diffs = core.diff_snapshots(pre_snapshot, post_snap)
    except (core.ClaudeRunError, core.TimeoutFailure, OSError, Exception) as exc:
        meta["readonly_check"] = "unverified"
        with suppress(OSError, core.TimeoutFailure):
            core.write_stderr_utf8(
                "claude-run: WARNING: read-only workspace snapshot could not be verified after cancellation: %s\n" % core.sanitize(str(exc), secrets),
                stream=stderr_stream,
                deadline=time.monotonic() + core.STDERR_FAIL_WRITE_TIMEOUT,
            )
        return
    if diffs:
        meta["readonly_check"] = "changed"
        with suppress(OSError, core.TimeoutFailure):
            core.write_stderr_utf8(
                "claude-run: WARNING: read-only workspace was mutated before cancellation: %s\n" % core.sanitize("; ".join(diffs), secrets),
                stream=stderr_stream,
                deadline=time.monotonic() + core.STDERR_FAIL_WRITE_TIMEOUT,
            )
    else:
        meta["readonly_check"] = "unchanged"


def _resolve_locked_plan(
    args: argparse.Namespace, env: Dict[str, str], startup_cwd: str, config_dir: str,
    state_dir: str, session_id: str, is_resume: bool, cli_sandbox: Optional[str],
    cli_cwd: Optional[str], cli_add_dirs: List[str], sid_file: Optional[str],
    out_file: Optional[str], using_default_state: bool,
) -> Dict[str, Any]:
    """Resolve and validate authoritative session config while holding the session flock."""
    saved: Optional[Dict[str, Any]] = None
    if is_resume:
        saved = core.load_session_meta(state_dir, session_id, require_exists=True)
        assert saved is not None
        saved_cwd_fs, saved_add_fs_list = core.resolve_saved_session_paths(saved)
        cwd = core.canonicalize_existing_dir(saved_cwd_fs, "saved session working directory", environment=env)
        if cli_cwd is not None and cli_cwd != cwd:
            raise core.ClaudeRunError("--resume requires matching -C/--cwd: session was created in %s, cannot switch to %s." % (core.fs_to_utf8_text(cwd), core.fs_to_utf8_text(cli_cwd)), reason="resume_cwd_mismatch")
        saved_add_dirs: List[str] = []
        for hist_fs in saved_add_fs_list:
            if not os.path.isdir(hist_fs):
                raise core.ClaudeRunError("Cannot --resume session %s: previously registered --add-dir no longer exists: %s" % (session_id, core.fs_to_utf8_text(hist_fs)), reason="resume_add_dir_missing")
            saved_add_dirs.append(os.path.realpath(hist_fs))
        add_dirs = sorted(set(saved_add_dirs).union(cli_add_dirs))
        saved_profile = saved.get("profile")
        if args.profile is not None and args.profile != saved_profile:
            raise core.ClaudeRunError("Cannot change --profile on --resume (saved: %r, requested: %r)." % (saved_profile, args.profile), reason="resume_profile_mismatch")
        profile_name, sandbox = saved_profile, cli_sandbox or str(saved["sandbox"])
    else:
        cwd = cli_cwd or core.canonicalize_existing_dir(None, "working directory", startup_cwd, environment=env)
        add_dirs, profile_name, sandbox = list(cli_add_dirs), args.profile, cli_sandbox or core.DEFAULT_SANDBOX

    max_sandbox = getattr(args, "max_sandbox", None)
    if core.sandbox_exceeds_limit(sandbox, max_sandbox):
        raise core.ClaudeRunError(
            "Effective sandbox '%s' exceeds --max-sandbox '%s'; pass an allowed sandbox tier explicitly (e.g. -s read-only or --write)." % (sandbox, max_sandbox),
            reason="sandbox_exceeds_limit",
        )
    allowed_domains = core.normalize_allow_domains([core.decode_cli_text(d) for d in (getattr(args, "allow_domain", None) or ())])
    if allowed_domains and sandbox != "workspace-write":
        raise core.ClaudeRunError(
            "--allow-domain requires effective workspace-write sandbox (resolved sandbox: '%s')." % sandbox,
            reason="network_requires_workspace_write",
        )

    protected_roots = [cwd] + add_dirs
    core.precheck_output_and_state_paths(state_dir, sandbox, protected_roots, sid_file, out_file, using_default_state)

    profile = core.load_profile(profile_name, config_dir) if profile_name is not None else None
    launcher = profile["launcher"] if (profile and profile.get("launcher")) else [core.find_claude_binary(env, startup_cwd=startup_cwd)]
    child_env, secrets, profile_fp = core.build_child_env(env, config_dir, sandbox, profile=profile, launcher_argv=launcher, startup_cwd=startup_cwd)
    if is_resume and profile is not None and saved is not None and saved.get("profile_fingerprint") != profile_fp:
        raise core.ClaudeRunError("Cannot --resume session %s: profile '%s' endpoint/launcher fingerprint changed since the session was created." % (session_id, profile_name), reason="profile_fingerprint_mismatch")
    if profile is None:
        core.scan_official_settings_conflicts(config_dir, cwd=cwd)

    model = args.model if args.model is not None else (str(saved["model"]) if is_resume and saved and saved.get("model") else core.resolve_profile_default_model(profile))
    effort = (
        args.effort if args.effort is not None
        else (str(saved["effort"]) if is_resume and saved and saved.get("effort") in core.EFFORT_CHOICES
              else (str(profile["default_effort"]) if profile and profile.get("default_effort") else core.DEFAULT_EFFORT))
    )
    return {
        "cwd": cwd, "add_dirs": add_dirs, "protected_roots": protected_roots, "sandbox": sandbox,
        "allowed_domains": allowed_domains,
        "allow_yolo_hint": not core.sandbox_exceeds_limit("danger-full-access", max_sandbox),
        "profile_name": profile_name, "profile_fp": profile_fp, "model": model, "effort": effort,
        "child_env": child_env, "secrets": secrets, "launcher_argv": launcher,
        "disable_subagents": bool(profile and profile.get("disable_subagents")),
    }


def _finalize_and_publish(
    outcome: core.SessionOutcome, plan: Dict[str, Any], meta: Dict[str, Any],
    state_dir: str, session_id: str, sid_file: Optional[str], out_file: Optional[str],
    pre_snapshot: Optional[Dict[str, Dict[str, Any]]], start_time: float, deadline: float,
    sig_ctrl: core.SignalController, stdout_stream: Any, stderr_stream: Any,
    meta_emitted: List[bool], cancel_ro_checked: List[bool],
) -> int:
    secrets = plan["secrets"]
    if outcome.resolved_model:
        meta["model"] = core.sanitize(outcome.resolved_model, secrets)
    meta.update({
        "num_turns": outcome.num_turns, "bg_tasks_drained": outcome.bg_tasks_drained,
        "steers_applied": outcome.steers_applied, "tokens": dict(outcome.tokens),
        "session_tokens": dict(outcome.session_tokens) if outcome.session_tokens is not None else None,
        "cost_usd": None if plan["profile_name"] is not None else outcome.cost_usd,
        "sandbox_verified": outcome.sandbox_verified,
        "cleanup_complete": outcome.cleanup_complete,
    })
    if outcome.status == "cancelled":
        _run_cancel_readonly_check(plan, pre_snapshot, meta, secrets, stderr_stream, sig_ctrl)
        cancel_ro_checked[0] = True
        meta["status"], meta["reason"], meta["error"] = outcome.status, outcome.reason, outcome.error
        if outcome.error:
            with suppress(OSError, core.TimeoutFailure):
                core.write_stderr_utf8(
                    "claude-run: %s\n" % core.sanitize(outcome.error, secrets),
                    stream=stderr_stream,
                    deadline=time.monotonic() + core.STDERR_FAIL_WRITE_TIMEOUT,
                )
        return outcome.exit_code
    sig_ctrl.check_cancelled()
    if outcome.status == "ok" and plan["sandbox"] == "read-only":
        assert pre_snapshot is not None
        try:
            diffs = core.diff_snapshots(pre_snapshot, core.snapshot_workspace(plan["protected_roots"], deadline=deadline, signal_ctrl=sig_ctrl))
        except (core.ClaudeRunError, core.TimeoutFailure):
            meta["readonly_check"] = "unverified"
            raise
        if diffs:
            meta["readonly_check"] = "changed"
            outcome.status, outcome.reason, outcome.exit_code = "error", "readonly_workspace_mutated", core.EXIT_ERROR
            outcome.error = "Read-only workspace was mutated during execution: %s" % "; ".join(diffs)
        else:
            meta["readonly_check"] = "unchanged"
    elif plan["sandbox"] != "read-only":
        meta["readonly_check"] = "not_applicable"
    else:
        meta["readonly_check"] = "unverified"
    sig_ctrl.check_cancelled()
    if outcome.status == "ok" and outcome.exit_code == core.EXIT_OK:
        if sid_file is not None and out_file is not None and core.paths_alias(sid_file, out_file):
            raise core.ClaudeRunError("--session-id-file and -o/--output resolved to the same path/inode.", reason="path_isolation_conflict")
        if time.monotonic() >= deadline:
            raise core.TimeoutFailure("Timed out before publishing final output.")
        final_text = core.sanitize(outcome.reply_text or "", secrets)
        if not final_text.endswith("\n"):
            final_text += "\n"
        out_backup: Optional[Dict[str, Any]] = None
        meta_backup: Optional[Dict[str, Any]] = None
        out_tmp: Optional[str] = None
        out_dest: Optional[str] = None
        meta_tmp: Optional[str] = None
        meta_dest: Optional[str] = None
        out_replaced = False
        meta_replaced = False
        keep_out_backup = False
        keep_meta_backup = False
        try:
            if out_file is not None:
                out_tmp, out_dest = core.stage_atomic_write(out_file, final_text)
                out_backup = core.backup_file_state(out_dest)
            meta_tmp, meta_dest = core.stage_session_meta(
                state_dir, session_id, plan["cwd"], plan["add_dirs"], plan["sandbox"],
                plan["profile_name"], plan["profile_fp"], plan["model"], outcome.resolved_model, plan["effort"],
                secrets=secrets,
            )
            meta_backup = core.backup_file_state(meta_dest)
            sig_ctrl.check_cancelled()
            if time.monotonic() >= deadline:
                raise core.TimeoutFailure("Timed out before committing final output.")
            try:
                with sig_ctrl.defer():
                    if out_tmp is not None and out_dest is not None:
                        try:
                            os.replace(out_tmp, out_dest)
                            out_tmp = None
                            out_replaced = True
                        except OSError as exc:
                            raise core.ClaudeRunError("Could not publish output file %s: %s" % (core.fs_to_utf8_text(out_file or ""), exc), reason="io_error") from exc
                    assert meta_tmp is not None and meta_dest is not None
                    try:
                        os.replace(meta_tmp, meta_dest)
                        meta_tmp = None
                        meta_replaced = True
                    except OSError as exc:
                        raise core.ClaudeRunError("Could not commit session metadata: %s" % exc, reason="io_error") from exc
                sig_ctrl.check_cancelled()
                if time.monotonic() >= deadline:
                    raise core.TimeoutFailure("Timed out before writing final output to stdout.")
                try:
                    core.write_stdout_utf8(final_text, stream=stdout_stream, deadline=deadline, signal_ctrl=sig_ctrl)
                except OSError as exc:
                    raise core.ClaudeRunError("Failed writing final output to stdout: %s" % exc, reason="io_error") from exc
                sig_ctrl.poll_wakeup_fd()
                sig_ctrl.check_cancelled()
                if time.monotonic() >= deadline:
                    raise core.TimeoutFailure("Timed out before writing final CLAUDE_RUN_META.")
                meta["status"], meta["reason"], meta["error"] = "ok", None, None
                meta["seconds"] = round(max(0.0, time.monotonic() - start_time), 3)
                safe_meta = core.sanitize_json_value(meta, secrets)
                try:
                    core.write_stderr_utf8(
                        core.META_PREFIX + json.dumps(safe_meta, ensure_ascii=False) + "\n",
                        stream=stderr_stream,
                        deadline=deadline,
                        signal_ctrl=sig_ctrl,
                    )
                except OSError as exc:
                    raise core.ClaudeRunError("Failed writing final CLAUDE_RUN_META to stderr: %s" % exc, reason="io_error") from exc
                # Commit point: complete success CLAUDE_RUN_META has been written; do not roll back or re-emit META.
                meta_emitted[0] = True
                return core.EXIT_OK
            except BaseException as exc:
                rb_errors: List[str] = []
                if meta_replaced and meta_backup is not None:
                    try:
                        core.restore_file_state(meta_backup)
                    except OSError as rb_exc:
                        keep_meta_backup = True
                        bak_path = meta_backup.get("backup_path")
                        bak_note = (" (backup preserved at %s)" % core.fs_to_utf8_text(bak_path)) if bak_path else ""
                        rb_errors.append("session_meta(%s): %s%s" % (core.fs_to_utf8_text(meta_backup.get("dest", "")), rb_exc, bak_note))
                if out_replaced and out_backup is not None:
                    try:
                        core.restore_file_state(out_backup)
                    except OSError as rb_exc:
                        keep_out_backup = True
                        bak_path = out_backup.get("backup_path")
                        bak_note = (" (backup preserved at %s)" % core.fs_to_utf8_text(bak_path)) if bak_path else ""
                        rb_errors.append("output(%s): %s%s" % (core.fs_to_utf8_text(out_backup.get("dest", "")), rb_exc, bak_note))
                if rb_errors:
                    rb_detail = "; ".join(rb_errors)
                    with suppress(OSError, core.TimeoutFailure):
                        core.write_stderr_utf8(
                            "claude-run: CRITICAL rollback failed: %s\n" % core.sanitize(rb_detail, secrets),
                            stream=stderr_stream,
                            deadline=time.monotonic() + core.STDERR_FAIL_WRITE_TIMEOUT,
                        )
                    if isinstance(exc, core.TimeoutFailure):
                        raise core.TimeoutFailure("%s; rollback failed: %s" % (exc, rb_detail), reason=exc.reason) from exc
                    if isinstance(exc, core.ClaudeRunError):
                        raise core.ClaudeRunError("%s; rollback failed: %s" % (exc, rb_detail), reason=exc.reason, exit_code=exc.exit_code) from exc
                    with suppress(AttributeError):
                        setattr(exc, "rollback_error", rb_detail)
                raise
        finally:
            for tmp in (out_tmp, meta_tmp):
                if tmp is not None:
                    with suppress(OSError):
                        os.unlink(tmp)
            if not keep_out_backup:
                core.cleanup_file_backup(out_backup)
            if not keep_meta_backup:
                core.cleanup_file_backup(meta_backup)
    meta["status"], meta["reason"], meta["error"] = outcome.status, outcome.reason, outcome.error
    if outcome.error:
        with suppress(OSError, core.TimeoutFailure):
            core.write_stderr_utf8(
                "claude-run: %s\n" % core.sanitize(outcome.error, secrets),
                stream=stderr_stream,
                deadline=time.monotonic() + core.STDERR_FAIL_WRITE_TIMEOUT,
            )
    return outcome.exit_code


def _run_session(args: argparse.Namespace, env: Dict[str, str], startup_cwd: str, sig_ctrl: core.SignalController, stdin_stream: Any = None, stdout_stream: Any = None, stderr_stream: Any = None) -> int:
    start_time = time.monotonic()
    deadline = start_time + (args.timeout if args.timeout is not None else core.DEFAULT_TIMEOUT_SECONDS)
    is_resume = args.resume is not None
    meta: Dict[str, Any] = {
        "status": "error", "reason": None, "session_id": None, "model": args.model,
        "effort": args.effort or core.DEFAULT_EFFORT, "profile": args.profile,
        "sandbox": _explicit_cli_sandbox(args) or core.DEFAULT_SANDBOX, "allowed_domains": [], "cwd": None, "add_dirs": [],
        "num_turns": 0, "bg_tasks_drained": 0, "steers_applied": 0,
        "tokens": {"input": 0, "cache_creation": 0, "cache_read": 0, "output": 0, "thinking": 0, "total": 0},
        "session_tokens": None, "cost_usd": None, "seconds": 0.0, "sandbox_verified": None,
        "cleanup_complete": None, "readonly_check": "not_applicable", "error": None,
    }
    secrets: List[str] = []
    lock_fd: Optional[core.pyzk_file_lock.FileLock] = None
    steer_server: Optional[core.SteerServer] = None
    runner: Optional[core.ClaudeSessionRunner] = None
    plan: Optional[Dict[str, Any]] = None
    pre_snapshot: Optional[Dict[str, Dict[str, Any]]] = None
    state_dir: Optional[str] = None
    session_id: Optional[str] = None
    exit_code = core.EXIT_ERROR
    meta_emitted = [False]
    cancel_ro_checked = [False]
    err_stderr_deadline: Optional[float] = None

    def _err_stderr_dl() -> float:
        nonlocal err_stderr_deadline
        if err_stderr_deadline is None:
            err_stderr_deadline = time.monotonic() + core.STDERR_FAIL_WRITE_TIMEOUT
        return err_stderr_deadline

    try:
        try:
            core.check_not_nested(env)
            sig_ctrl.set_raise_mode(False)
            prompt_text = read_prompt_input(args, stdin_stream=stdin_stream, startup_cwd=startup_cwd, env=env, deadline=deadline, signal_ctrl=sig_ctrl)
            sig_ctrl.check_cancelled()

            session_id = core.resolve_session_id_arg(args.resume, environment=env, startup_cwd=startup_cwd) if is_resume else str(uuid.uuid4())
            meta["session_id"] = session_id
            config_dir = core.resolve_config_dir(env, startup_cwd=startup_cwd)
            state_dir = core.resolve_state_dir(env, startup_cwd=startup_cwd)
            using_default_state = not bool(env.get("CLAUDE_RUN_STATE_DIR", "").strip())

            cli_sandbox = _explicit_cli_sandbox(args)
            cli_cwd = core.canonicalize_existing_dir(args.cwd, "working directory", startup_cwd, environment=env) if args.cwd is not None else None
            cli_add_dirs = sorted({core.canonicalize_existing_dir(d, "--add-dir", startup_cwd, environment=env) for d in (args.add_dir or ())})
            sid_file = core.expand_path_with_env(args.session_id_file, env, base_dir=startup_cwd) if args.session_id_file else None
            out_file = core.expand_path_with_env(args.output, env, base_dir=startup_cwd) if args.output else None

            # Zero-write path isolation precheck before creating state_dir or acquiring flock
            pre_meta = core.load_session_meta(state_dir, session_id, require_exists=False) if is_resume else None
            pre_sandbox = cli_sandbox or (pre_meta["sandbox"] if pre_meta is not None else core.DEFAULT_SANDBOX)
            pre_roots: List[str] = [cli_cwd] if cli_cwd is not None else []
            if pre_meta is not None:
                pre_cwd_fs, pre_adds_fs = core.resolve_saved_session_paths(pre_meta)
                pre_roots.append(pre_cwd_fs)
                pre_roots.extend(pre_adds_fs)
            if not pre_roots:
                pre_roots.append(core.canonicalize_existing_dir(None, "working directory", startup_cwd, environment=env))
            core.precheck_output_and_state_paths(state_dir, pre_sandbox, pre_roots + cli_add_dirs, sid_file, out_file, using_default_state)

            lock_fd = core.acquire_session_lock(state_dir, session_id)
            sig_ctrl.check_cancelled()

            plan = _resolve_locked_plan(args, env, startup_cwd, config_dir, state_dir, session_id, is_resume, cli_sandbox, cli_cwd, cli_add_dirs, sid_file, out_file, using_default_state)
            secrets = plan["secrets"]
            meta.update({
                "cwd": core.fs_to_utf8_text(plan["cwd"]), "add_dirs": [core.fs_to_utf8_text(d) for d in plan["add_dirs"]],
                "sandbox": plan["sandbox"], "allowed_domains": list(plan["allowed_domains"]),
                "profile": plan["profile_name"], "model": plan["model"], "effort": plan["effort"],
            })

            pre_snapshot = core.snapshot_workspace(plan["protected_roots"], deadline=deadline, signal_ctrl=sig_ctrl) if plan["sandbox"] == "read-only" else None
            sig_ctrl.check_cancelled()
            if time.monotonic() >= deadline:
                raise core.TimeoutFailure("Timed out before launching claude.")

            cmd = core.build_claude_command(
                plan["launcher_argv"], plan["sandbox"], plan["effort"], session_id,
                is_resume=is_resume, model=plan["model"], max_turns=args.max_turns,
                add_dirs=plan["add_dirs"], disable_subagents=plan["disable_subagents"],
                allowed_domains=plan["allowed_domains"],
            )
            sock_holder: Dict[str, str] = {}

            def _on_ready(resolved_model: Optional[str]) -> None:
                assert state_dir is not None and session_id is not None
                created_meta = False
                with sig_ctrl.defer():
                    try:
                        if not is_resume:
                            core.save_session_meta(state_dir, session_id, plan["cwd"], plan["add_dirs"], plan["sandbox"], plan["profile_name"], plan["profile_fp"], plan["model"], resolved_model, plan["effort"], secrets=plan["secrets"])
                            created_meta = True
                        core.save_active_meta(state_dir, session_id, sock_holder["path"], overrides={"sandbox": plan["sandbox"], "model": plan["model"], "effort": plan["effort"], "add_dirs": meta["add_dirs"]})
                        if sid_file is not None:
                            core.atomic_write_text(sid_file, session_id + "\n")
                        core.write_stderr_utf8(core.SESSION_ID_PREFIX + session_id + "\n", stream=stderr_stream, deadline=deadline, signal_ctrl=sig_ctrl)
                    except BaseException:
                        core.remove_active_meta(state_dir, session_id)
                        if created_meta:
                            with suppress(OSError):
                                os.unlink(core.session_meta_path(state_dir, session_id))
                        raise

            runner = core.ClaudeSessionRunner(
                cmd, plan["cwd"], plan["child_env"], session_id, plan["sandbox"],
                plan["profile_name"], prompt_text, deadline, sig_ctrl, secrets,
                _on_ready, stderr_stream=stderr_stream, allow_yolo_hint=plan["allow_yolo_hint"],
            )
            steer_server = core.SteerServer(
                state_dir, session_id, runner.handle_steer_socket,
                secrets=secrets, sandbox=plan["sandbox"], protected_roots=plan["protected_roots"],
                sid_file=sid_file, out_file=out_file,
                cancel_handler=runner.handle_cancel_socket,
            )
            sock_holder["path"] = steer_server.start()

            outcome = runner.run()
            exit_code = _finalize_and_publish(outcome, plan, meta, state_dir, session_id, sid_file, out_file, pre_snapshot, start_time, deadline, sig_ctrl, stdout_stream, stderr_stream, meta_emitted, cancel_ro_checked)
            runner.mark_finished(completed=(exit_code == core.EXIT_OK))
        except (core.CancelledSignal, core.ClaudeRunError, Exception) as exc:
            if runner is not None:
                runner.mark_finished(completed=False)
                if meta["cleanup_complete"] is None:
                    meta["cleanup_complete"] = runner.outcome.cleanup_complete
            rb_err = getattr(exc, "rollback_error", None)
            err_dl = _err_stderr_dl()
            if isinstance(exc, core.CancelledSignal):
                if not cancel_ro_checked[0] and plan is not None:
                    _run_cancel_readonly_check(plan, pre_snapshot, meta, secrets, stderr_stream, sig_ctrl)
                    cancel_ro_checked[0] = True
                err_msg = "Cancelled by signal %d." % exc.signum
                if rb_err:
                    err_msg += " Rollback failed: %s" % rb_err
                meta["status"], meta["reason"], meta["error"], exit_code = "cancelled", exc.reason, err_msg, exc.exit_code
                with suppress(OSError, core.TimeoutFailure):
                    core.write_stderr_utf8("claude-run: cancelled by signal %d\n" % exc.signum, stream=stderr_stream, deadline=err_dl)
            elif isinstance(exc, core.TimeoutFailure):
                meta["status"], meta["reason"], meta["error"], exit_code = "timeout", exc.reason, str(exc), core.EXIT_TIMEOUT
                with suppress(OSError, core.TimeoutFailure):
                    core.write_stderr_utf8("claude-run: %s\n" % core.sanitize(str(exc), secrets), stream=stderr_stream, deadline=err_dl)
            elif isinstance(exc, core.ClaudeRunError):
                meta["status"], meta["reason"], meta["error"], exit_code = "error", exc.reason, str(exc), exc.exit_code
                with suppress(OSError, core.TimeoutFailure):
                    core.write_stderr_utf8("claude-run: %s\n" % core.sanitize(str(exc), secrets), stream=stderr_stream, deadline=err_dl)
            else:
                meta["status"], meta["reason"], meta["error"], exit_code = "error", "internal_error", "Unexpected internal error: %s" % exc, core.EXIT_ERROR
                with suppress(OSError, core.TimeoutFailure):
                    core.write_stderr_utf8("claude-run: unexpected internal error: %s\n" % core.sanitize(str(exc), secrets), stream=stderr_stream, deadline=err_dl)
        finally:
            if steer_server is not None:
                steer_server.close()
            if state_dir is not None and session_id is not None and lock_fd is not None:
                core.remove_active_meta(state_dir, session_id)
            if not meta_emitted[0]:
                meta["seconds"] = round(max(0.0, time.monotonic() - start_time), 3)
                safe_meta = core.sanitize_json_value(meta, secrets)
                with suppress(OSError, core.TimeoutFailure):
                    core.write_stderr_utf8(
                        core.META_PREFIX + json.dumps(safe_meta, ensure_ascii=False) + "\n",
                        stream=stderr_stream,
                        deadline=_err_stderr_dl(),
                    )
    finally:
        core.release_session_lock(lock_fd)
    return exit_code


def main(argv: Optional[Sequence[str]] = None, environment: Optional[Dict[str, str]] = None, stdin_stream: Any = None, stdout_stream: Any = None, stderr_stream: Any = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        validate_args(parser, args)
    except SystemExit as exc:
        return core.EXIT_OK if exc.code is None else (int(exc.code) if isinstance(exc.code, int) else core.EXIT_USAGE)

    env, startup_cwd, sig_ctrl = dict(os.environ if environment is None else environment), os.getcwd(), core.SignalController()
    sig_ctrl.install(raise_mode=False)
    try:
        if args.list_models:
            return _run_list_models(args, env, startup_cwd, sig_ctrl, stdout_stream, stderr_stream)
        if args.cancel is not None:
            return _run_cancel(args, env, startup_cwd, sig_ctrl, stdout_stream, stderr_stream)
        if args.steer is not None:
            return _run_steer(args, env, startup_cwd, sig_ctrl, stdin_stream, stdout_stream, stderr_stream)
        return _run_session(args, env, startup_cwd, sig_ctrl, stdin_stream, stdout_stream, stderr_stream)
    finally:
        sig_ctrl.restore()


if __name__ == "__main__":
    sys.exit(main())
