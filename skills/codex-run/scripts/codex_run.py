#!/usr/bin/env python3
"""Run, resume, or live-steer a local Codex agent via codex app-server --stdio.

See ../DESIGN.md for architecture, state machine (anti-early-exit subagent drain,
bounded auto-continue, live turn/steer socket), and concurrency lock invariants.
"""

import argparse
import datetime
import errno
import hashlib
import io
import json
import math
import os
import queue
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from _vendor import policy_guard
from _vendor.py_zerokit import atomic_io as pyzk_atomic_io
from _vendor.py_zerokit import file_lock as pyzk_file_lock
from _vendor.py_zerokit import toml as pyzk_toml

EXIT_POLICY_BLOCKED = policy_guard.EXIT_POLICY_BLOCKED

DEFAULT_TIMEOUT_SECONDS = 3600.0
DEFAULT_CANCEL_TIMEOUT_SECONDS = 15.0
DEFAULT_SANDBOX = "read-only"
SANDBOX_CHOICES = ("read-only", "workspace-write", "danger-full-access")
PROCESS_KILL_GRACE_SECONDS = 2.0
MAX_AUTO_CONTINUES = 3
STEER_WAIT_TIMEOUT = 4.5
STEER_MAX_CONCURRENT_CONNS = 16
SID_FILE_WAIT_MAX_SECONDS = 3.0
SID_FILE_POLL_INTERVAL_SECONDS = 0.1
SOCKET_PATH_MAX_BYTES = 95

ACTIVE_MARKERS = ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE")
DELEGATE_MARKER = "CODEX_RUN_ACTIVE"
FALSY_STRINGS = frozenset({"", "0", "false", "no", "off"})

PROFILE_PATTERN = re.compile(r"[A-Za-z0-9_-]+\Z")
EFFORT_PATTERN = re.compile(r"[a-z]+\Z")
UUID_LITERAL_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
SECRET_NAME_PATTERN = re.compile(
    r"(?:^|_)(?:API_?KEY|KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|"
    r"COOKIE|AUTH|BEARER|DATABASE_URL|DSN|SESSION)(?:_|$)",
    re.IGNORECASE,
)
DEFAULT_SHELL_ENV_EXCLUDES = (
    "*KEY*",
    "*SECRET*",
    "*TOKEN*",
)
SHELL_ENV_EXCLUDES = (
    "*PASSWORD*",
    "*PASSWD*",
    "*CREDENTIAL*",
    "*COOKIE*",
    "*AUTH*",
    "*BEARER*",
    "*DATABASE_URL*",
    "*DSN*",
    "*PRIVATE*",
    "*SESSION*",
)
STRIPPED_SHELL_STARTUP_VARS = frozenset(
    {"BASH_ENV", "ENV", "PROMPT_COMMAND", "PYTHONSTARTUP", "ZDOTDIR"}
)
PROTECTED_PROFILE_CONFIG_ROOTS = frozenset(
    {
        "allow_login_shell",
        "shell_environment_policy",
        "tools",
        "approval_policy",
        "sandbox_mode",
        "bypass_hook_trust",
        "model",
        "model_reasoning_effort",
        "model_catalog_json",
        "model_provider",
    }
)

DELEGATE_GUARD = (
    "You are running inside a non-interactive codex-run session. "
    "Obey every loaded AGENTS.md rule and the original task's authorization. "
    "Access only resources required for the task; do not inspect or expose "
    "credentials or unrelated secrets. Complete the task before ending your turn: "
    "if you start background commands or built-in subagents, wait for them "
    "(via write_stdin or wait_agent) and integrate their results in this turn. "
    "Only end your turn early if you are genuinely blocked on a decision that "
    "requires the caller's input. Do not invoke codex-run, claude-run, or agy-run again."
)

DEEPSEEK_GUARD = (
    "Provider-specific guard: do not call spawn_agent or any other built-in "
    "subagent tool in this DeepSeek root. Complete the task in this root. "
    "Current Codex V2 external-provider agent messages do not deliver the "
    "plaintext child task reliably, and full-history forks can replay the root "
    "delegation instruction recursively. If the task explicitly requires a "
    "DeepSeek subagent, report that limitation instead of attempting it."
)

AUTO_CONTINUE_PROMPT = (
    "[System notice: The internal subagent(s) you spawned were still running when your "
    "turn ended and have now finished. Call wait_agent (or inspect their completed status) "
    "to incorporate their results. If you only paused to wait for the subagent(s), "
    "finish the task now; if you still need a decision or clarification from the caller "
    "before proceeding, include the collected subagent findings and clearly restate your "
    "question for the caller, then end your turn.]"
)

OPT_OUT_NOTIFICATIONS = [
    "item/agentMessage/delta",
    "item/reasoning/summaryTextDelta",
    "item/reasoning/summaryPartAdded",
    "item/reasoning/textDelta",
]


class CodexRunError(Exception):
    """A user-facing codex-run failure."""


class NoActiveRunError(CodexRunError):
    """Target thread/session has no active running turn (maps to exit 3 for --cancel)."""

    def __init__(self, message, response=None):
        super().__init__(message)
        self.response = response


class ControlTimeoutError(CodexRunError):
    """Timed out before sending a control request (maps to exit 124 for --cancel)."""


class Cancelled(BaseException):
    """SIGTERM arrived; unwinds past normal error handling into finally blocks."""

    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _raise_cancelled(signum, _frame):
    signal.signal(signum, signal.SIG_IGN)
    raise Cancelled(signum)


def fs_to_utf8_text(path):
    return os.fsencode(str(path)).decode("utf-8", errors="replace")


def utf8_text_to_fs(text):
    try:
        return os.fsdecode(str(text).encode("utf-8"))
    except UnicodeEncodeError:
        return str(text)


def decode_cli_text(value):
    try:
        return os.fsencode(value).decode("utf-8")
    except UnicodeEncodeError:
        return value
    except UnicodeDecodeError as exc:
        raise CodexRunError(
            "Invalid UTF-8 byte sequence in command-line text argument: %s" % exc
        ) from exc


def write_utf8(text, stream):
    target = sys.stdout if stream is None else stream
    buf = getattr(target, "buffer", None)
    if buf is not None:
        buf.write(str(text).encode("utf-8", errors="replace"))
        buf.flush()
    else:
        target.write(str(text))
        target.flush()


def write_line_utf8(text, stream):
    write_utf8(str(text) + "\n", stream)


def _silence_broken_std_stream(stream):
    """Neutralize a broken stdio stream so Python shutdown flush won't turn exit 1 into 120."""
    silenced_fd = False
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        fd = None
    if fd is not None:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
        except OSError:
            devnull = None
        if devnull is not None:
            try:
                os.dup2(devnull, fd)
                silenced_fd = True
            except OSError:
                pass
            finally:
                try:
                    os.close(devnull)
                except OSError:
                    pass
    if silenced_fd:
        try:
            buf = getattr(stream, "buffer", None)
            if buf is not None:
                buf.flush()
            stream.flush()
            return
        except (OSError, ValueError):
            pass
    if stream is sys.stdout:
        sys.stdout = io.StringIO()


def read_stdin_utf8(stdin):
    buf = getattr(stdin, "buffer", None)
    if buf is not None:
        raw = buf.read()
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CodexRunError("Invalid UTF-8 input on stdin: %s" % exc) from exc
    return stdin.read()


def is_truthy_env(value):
    return value is not None and str(value).strip().lower() not in FALSY_STRINGS


def known_secret_values(environment=None):
    values = []
    environment = os.environ if environment is None else environment
    for name, value in environment.items():
        if SECRET_NAME_PATTERN.search(name) and value and len(value) >= 6:
            values.append(value)
    return sorted(set(values), key=len, reverse=True)


_MASKED_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Za-z0-9._*~-]{8,}(?![A-Za-z0-9]))"
    r"[A-Za-z0-9._~-]*\*{3,}[A-Za-z0-9._*~-]*(?![A-Za-z0-9])"
)


def sanitize(message, secrets=()):
    text = policy_guard.redact_secrets(message, extra_secrets=secrets, env={})
    return _MASKED_TOKEN_RE.sub("[REDACTED]", text)


def sanitize_json_value(value, secrets=()):
    if isinstance(value, str):
        return sanitize(value, secrets)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            ks = str(k)
            if policy_guard._is_credential_key(ks, v):
                out[k] = "[REDACTED]"
            else:
                out[k] = sanitize_json_value(v, secrets)
        return out
    if isinstance(value, list):
        return [sanitize_json_value(v, secrets) for v in value]
    if isinstance(value, tuple):
        return [sanitize_json_value(v, secrets) for v in value]
    return value


def _summarize_error_value(val, secrets=(), env=None):
    if val is None:
        return ""
    if isinstance(val, str):
        return sanitize(policy_guard.redact_secrets(val, extra_secrets=secrets, env=env), secrets)
    if isinstance(val, dict):
        raw_msg = val.get("message")
        if isinstance(raw_msg, str) and raw_msg.strip():
            return sanitize(
                policy_guard.redact_secrets(raw_msg.strip(), extra_secrets=secrets, env=env),
                secrets,
            )
        raw_det = val.get("detail")
        if isinstance(raw_det, str) and raw_det.strip():
            return sanitize(
                policy_guard.redact_secrets(raw_det.strip(), extra_secrets=secrets, env=env),
                secrets,
            )
    san, _ = policy_guard.sanitize_raw_error(val, extra_secrets=secrets, env=env)
    if isinstance(san, dict):
        msg = san.get("message") or san.get("detail")
        if isinstance(msg, str) and msg.strip():
            return sanitize(msg.strip(), secrets)
    return sanitize(policy_guard.dumps_single_line_json(san), secrets)


def resolve_home_dir(environment=None):
    env = os.environ if environment is None else environment
    home = env.get("HOME")
    if home:
        return Path(home)
    return Path.home()


def expand_path_with_env(raw_path, environment=None, base_dir=None):
    text = str(raw_path)
    if text == "~":
        path = resolve_home_dir(environment)
    elif text.startswith("~/"):
        path = resolve_home_dir(environment) / text[2:]
    else:
        path = Path(text).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = Path(base_dir) / path
    return path


def resolve_codex_home(environment=None):
    env = os.environ if environment is None else environment
    raw = env.get("CODEX_HOME")
    if raw:
        return expand_path_with_env(raw, env)
    return resolve_home_dir(env) / ".codex"


def _resolve_state_root_path(environment=None):
    env = os.environ if environment is None else environment
    custom = env.get("CODEX_RUN_STATE_DIR")
    if custom:
        return expand_path_with_env(custom, env)
    base = env.get("XDG_STATE_HOME", "")
    root = (
        Path(base)
        if base and os.path.isabs(base)
        else resolve_home_dir(env) / ".local" / "state"
    )
    return root / "codex-run"


def state_root(environment=None):
    out = _resolve_state_root_path(environment)
    for sub in ("threads", "active"):
        sub_dir = out / sub
        if not os.path.lexists(str(sub_dir)):
            sub_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(str(sub_dir), 0o700)
            except OSError:
                pass
    return out


def _ensure_private_dir(path, label="directory"):
    p = str(path)
    try:
        if not os.path.lexists(p):
            os.makedirs(p, mode=0o700, exist_ok=True)
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise CodexRunError(
                "Unsafe %s (symlink or not a directory): %s" % (label, fs_to_utf8_text(p))
            )
        if st.st_uid != os.getuid():
            raise CodexRunError(
                "Unsafe %s ownership (not owned by current user): %s"
                % (label, fs_to_utf8_text(p))
            )
        if (st.st_mode & 0o077) != 0 or (st.st_mode & 0o700) != 0o700:
            os.chmod(p, 0o700)
            st = os.lstat(p)
            if (st.st_mode & 0o077) != 0 or (st.st_mode & 0o700) != 0o700:
                raise CodexRunError(
                    "%s permissions are too permissive at %s" % (label, fs_to_utf8_text(p))
                )
    except CodexRunError:
        raise
    except OSError as exc:
        raise CodexRunError(
            "Failed to prepare %s %s: %s" % (label, fs_to_utf8_text(p), exc)
        ) from exc
    return Path(p)


def active_meta_path(thread_id, environment=None):
    return state_root(environment) / "active" / ("%s.json" % thread_id)


def active_socket_path(thread_id, environment=None):
    return state_root(environment) / "active" / ("%s.sock" % thread_id)


def thread_meta_path(thread_id, environment=None):
    return state_root(environment) / "threads" / ("%s.json" % thread_id)


def _stage_atomic_text(target_path, content):
    target = Path(target_path).expanduser()
    try:
        parent = target.parent.resolve(strict=True)
    except OSError as exc:
        raise CodexRunError("Target directory does not exist: %s" % target.parent) from exc
    if not parent.is_dir() or not target.name:
        raise CodexRunError("Invalid target file path: %s" % target_path)
    target = parent / target.name
    temp_fd = None
    temp_path = None
    try:
        temp_fd, temp_path = tempfile.mkstemp(prefix=".%s." % target.name, dir=str(parent))
        os.fchmod(temp_fd, 0o600)
        with os.fdopen(temp_fd, "w", encoding="utf-8") as handle:
            temp_fd = None
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        return temp_path, target
    except OSError as exc:
        if temp_fd is not None:
            os.close(temp_fd)
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        raise CodexRunError("Could not write file: %s" % target) from exc


def atomic_write_text(target_path, content):
    target = Path(target_path).expanduser()
    try:
        parent = target.parent.resolve(strict=True)
    except OSError as exc:
        raise CodexRunError("Target directory does not exist: %s" % target.parent) from exc
    if not parent.is_dir() or not target.name:
        raise CodexRunError("Invalid target file path: %s" % target_path)
    target = parent / target.name
    try:
        pyzk_atomic_io.atomic_write_text(target, content, mode=0o600)
    except OSError as exc:
        raise CodexRunError("Could not write file: %s" % target) from exc


def validate_not_nested(environment=None):
    env = os.environ if environment is None else environment
    for marker in ACTIVE_MARKERS:
        if is_truthy_env(env.get(marker)):
            raise CodexRunError(
                "Nested codex-run invocation is not allowed: delegated runner marker %s is active."
                % marker
            )


def validate_profile(profile, environment=None):
    if not PROFILE_PATTERN.fullmatch(profile):
        raise CodexRunError(
            "Profile names may contain only letters, numbers, underscores, and hyphens."
        )
    profile_path = resolve_codex_home(environment) / ("%s.config.toml" % profile)
    if not profile_path.is_file():
        raise CodexRunError(
            "Codex profile '%s' was not found; install or create the profile config at %s."
            % (profile, profile_path)
        )
    return profile_path


def validate_thread_id(value):
    try:
        return str(uuid.UUID(str(value).strip()))
    except (AttributeError, TypeError, ValueError) as exc:
        raise CodexRunError("Invalid Codex session/thread UUID.") from exc


def _looks_like_session_id_path(candidate, expanded_path):
    if os.path.lexists(str(expanded_path)):
        return True
    if "/" in candidate or "\\" in candidate or "~" in candidate:
        return True
    if candidate.startswith("."):
        return True
    if candidate.lower().endswith(".sid"):
        return True
    return False


def _read_session_id_file(expanded_path, raw_label):
    path_str = str(expanded_path)
    if not os.path.isfile(path_str):
        raise CodexRunError(
            "Session ID path is not a regular file: %s" % fs_to_utf8_text(raw_label)
        )
    try:
        content = Path(path_str).read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        raise CodexRunError(
            "Failed to read session ID file %s: %s" % (fs_to_utf8_text(raw_label), exc)
        ) from exc
    if not content:
        raise CodexRunError(
            "Session ID file %s is empty (expected a UUID)." % fs_to_utf8_text(raw_label)
        )
    try:
        return str(uuid.UUID(content))
    except ValueError as exc:
        raise CodexRunError(
            "Session ID file %s does not contain a valid UUID." % fs_to_utf8_text(raw_label)
        ) from exc


def resolve_thread_id_arg(value, environment=None, startup_cwd=None, wait_timeout=0.0):
    candidate = str(value or "").strip()
    if not candidate:
        raise CodexRunError("Session/thread ID or file path cannot be empty.")

    has_path_sep = "/" in candidate or "\\" in candidate
    if not has_path_sep and UUID_LITERAL_PATTERN.fullmatch(candidate):
        return str(uuid.UUID(candidate))

    expanded_path = expand_path_with_env(candidate, environment, base_dir=startup_cwd)
    if not _looks_like_session_id_path(candidate, expanded_path):
        try:
            return str(uuid.UUID(candidate))
        except ValueError as exc:
            raise CodexRunError(
                "Invalid session UUID or file path: %s" % fs_to_utf8_text(candidate)
            ) from exc

    if os.path.lexists(str(expanded_path)):
        return _read_session_id_file(expanded_path, candidate)

    wait_cap = 0.0
    if wait_timeout and wait_timeout > 0:
        wait_cap = min(SID_FILE_WAIT_MAX_SECONDS, float(wait_timeout))
    if wait_cap > 0:
        wait_deadline = time.monotonic() + wait_cap
        while True:
            rem = wait_deadline - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(SID_FILE_POLL_INTERVAL_SECONDS, rem))
            if os.path.lexists(str(expanded_path)):
                if not os.path.isfile(str(expanded_path)):
                    return _read_session_id_file(expanded_path, candidate)
                try:
                    content = (
                        Path(str(expanded_path))
                        .read_text(encoding="utf-8", errors="replace")
                        .strip()
                    )
                except OSError as exc:
                    raise CodexRunError(
                        "Failed to read session ID file %s: %s"
                        % (fs_to_utf8_text(candidate), exc)
                    ) from exc
                if not content and time.monotonic() < wait_deadline:
                    continue
                return _read_session_id_file(expanded_path, candidate)

    raise NoActiveRunError(
        "Session ID file does not exist (no active run or session not ready): %s"
        % fs_to_utf8_text(candidate)
    )


def validate_cwd(value):
    candidate = Path(value).expanduser() if value else Path.cwd()
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise CodexRunError("The requested working directory does not exist: %s" % value) from exc
    if not resolved.is_dir():
        raise CodexRunError("The requested working path is not a directory: %s" % value)
    return resolved


def _is_executable_file(path):
    try:
        st = os.stat(str(path))
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and os.access(str(path), os.X_OK)


def normalize_path_env(path_value, startup_cwd, environment=None):
    if path_value is None:
        return None
    base = str(startup_cwd)
    entries = []
    for raw_entry in path_value.split(os.pathsep):
        if not raw_entry:
            entry_dir = os.path.abspath(base)
        else:
            entry_dir = os.path.abspath(
                str(expand_path_with_env(raw_entry, environment, base_dir=base))
            )
        entries.append(entry_dir)
    return os.pathsep.join(entries)


def _search_path_for_binary(binary_name, path_env, startup_cwd, environment):
    if path_env is None:
        return None
    normalized = normalize_path_env(path_env, startup_cwd, environment=environment)
    for entry_dir in normalized.split(os.pathsep):
        candidate = os.path.abspath(os.path.join(entry_dir, binary_name))
        if _is_executable_file(candidate):
            return candidate
    return None


def find_codex_binary(environment=None, startup_cwd=None):
    env = os.environ if environment is None else environment
    base_cwd = os.getcwd() if startup_cwd is None else str(startup_cwd)
    custom = env.get("CODEX_BIN")
    if custom:
        has_sep = os.sep in custom or (os.altsep is not None and os.altsep in custom)
        if has_sep or custom.startswith("~"):
            candidate = os.path.abspath(
                str(expand_path_with_env(custom, env, base_dir=base_cwd))
            )
            if not _is_executable_file(candidate):
                raise CodexRunError("CODEX_BIN is not an executable file: %s" % custom)
            return candidate
        found_custom = _search_path_for_binary(custom, env.get("PATH"), base_cwd, env)
        if found_custom:
            return found_custom
        raise CodexRunError("Could not find CODEX_BIN '%s' on PATH." % custom)
    found = _search_path_for_binary("codex", env.get("PATH"), base_cwd, env)
    if found:
        return found
    for candidate in (
        resolve_home_dir(env) / ".local" / "bin" / "codex",
        Path("/usr/local/bin/codex"),
        Path("/opt/homebrew/bin/codex"),
    ):
        abs_candidate = os.path.abspath(str(candidate))
        if _is_executable_file(abs_candidate):
            return abs_candidate
    raise CodexRunError("Could not find 'codex' binary on PATH.")


def build_child_env(environment, zdotdir, startup_cwd=None):
    child_env = dict(environment)
    for var in ("BASH_ENV", "ENV", "PROMPT_COMMAND", "PYTHONSTARTUP"):
        child_env.pop(var, None)
    if "PATH" in child_env:
        base = os.getcwd() if startup_cwd is None else str(startup_cwd)
        child_env["PATH"] = normalize_path_env(
            child_env["PATH"], base, environment=child_env
        )
    child_env["ZDOTDIR"] = str(zdotdir)
    child_env[DELEGATE_MARKER] = "1"
    return child_env


def load_model_catalog(environment=None):
    cache_path = resolve_codex_home(environment) / "models_cache.json"
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        listed = [
            m
            for m in (data.get("models") or [])
            if isinstance(m, dict)
            and isinstance(m.get("slug"), str)
            and m.get("slug").strip()
            and m.get("visibility") == "list"
        ]
        return listed or None
    except Exception:
        return None


def _extract_supported_efforts(entry):
    return [
        lvl.get("effort")
        for lvl in (entry.get("supported_reasoning_levels") or [])
        if isinstance(lvl, dict) and isinstance(lvl.get("effort"), str) and lvl.get("effort")
    ]


def _format_model_line(slug, efforts=(), is_default=False, default_effort=None):
    parts = [slug]
    if efforts:
        parts.append("efforts: %s" % ", ".join(efforts))
    elif default_effort:
        parts.append("effort: %s" % default_effort)
    if is_default:
        parts.append("[default]")
    return "\t".join(parts)


def _wildmatch_ci(name, pattern):
    regex = "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + r"\Z"
    return bool(re.match(regex, name, re.IGNORECASE))


def _is_enforced_excluded_env_var(name):
    if any(_wildmatch_ci(name, pat) for pat in DEFAULT_SHELL_ENV_EXCLUDES):
        return True
    if any(_wildmatch_ci(name, pat) for pat in SHELL_ENV_EXCLUDES):
        return True
    return bool(SECRET_NAME_PATTERN.search(name))


def parse_profile_config(profile_path):
    try:
        text = Path(profile_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise CodexRunError("Failed to read profile config %s: %s" % (profile_path, exc)) from exc
    try:
        data = pyzk_toml.loads(text)
    except (pyzk_toml.TOMLDecodeError, ValueError, RecursionError) as exc:
        raise CodexRunError("Failed to parse profile config %s: %s" % (profile_path, exc)) from exc
    if not isinstance(data, dict):
        raise CodexRunError("Profile config %s must define a TOML table." % profile_path)
    return data


def _to_json_safe(value):
    if isinstance(value, dict):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_json_safe(item) for item in value]
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    return value


def build_profile_thread_config(profile_path, environment=None, model=None, effort=None):
    """Build JSON-RPC thread `config` dict and `modelProvider` from `<profile>.config.toml`.

    Codex CLI 0.173+ rejects `--profile` on `app-server`; passing the layered profile
    settings via `thread/start` and `thread/resume` `config` keeps them off process
    `argv`, preserves `--strict-config` validation, and enforces codex-run's security
    invariants on top.
    """
    env = os.environ if environment is None else environment
    raw = _to_json_safe(parse_profile_config(profile_path))

    # Codex app-server splits top-level `config` override keys on '.' and applies them
    # in HashMap order. Reject literal dotted top-level keys targeting protected roots
    # so a profile cannot bypass enforced security invariants via quoted dotted keys.
    for key in raw:
        if "." in key:
            root_seg = key.split(".", 1)[0]
            if root_seg in PROTECTED_PROFILE_CONFIG_ROOTS:
                raise CodexRunError(
                    "Profile config %s contains disallowed dotted key %r conflicting with enforced settings."
                    % (profile_path, key)
                )

    cfg = dict(raw)

    catalog_raw = cfg.get("model_catalog_json")
    if isinstance(catalog_raw, str) and catalog_raw.strip():
        expanded_catalog = expand_path_with_env(
            catalog_raw.strip(), env, base_dir=Path(profile_path).parent
        )
        cfg["model_catalog_json"] = fs_to_utf8_text(expanded_catalog)

    if model is not None:
        cfg["model"] = model
    if effort is not None:
        cfg["model_reasoning_effort"] = effort

    # Enforce codex-run non-interactive and secret-exclusion invariants on top of profile.
    cfg["allow_login_shell"] = False

    raw_shell_env = cfg.get("shell_environment_policy")
    if raw_shell_env is not None and not isinstance(raw_shell_env, dict):
        raise CodexRunError(
            "Profile config %s has non-table 'shell_environment_policy'." % profile_path
        )
    shell_env = dict(raw_shell_env) if isinstance(raw_shell_env, dict) else {}

    # Fold table-form `filters` into `exclude` / `include_only` because Codex rejects
    # mixing `filters` with `exclude` (which codex-run enforces on CLI and thread config).
    raw_filters = shell_env.pop("filters", None)
    filter_excludes = []
    filter_includes = []
    if raw_filters is not None:
        if shell_env.get("exclude") is not None or shell_env.get("include_only") is not None:
            raise CodexRunError(
                "Profile config %s cannot mix shell_environment_policy.filters with exclude or include_only."
                % profile_path
            )
        if not isinstance(raw_filters, dict):
            raise CodexRunError(
                "Profile config %s has non-table 'shell_environment_policy.filters'." % profile_path
            )
        for pat, action in raw_filters.items():
            if not isinstance(pat, str) or action not in ("include", "exclude"):
                raise CodexRunError(
                    "Profile config %s has invalid shell_environment_policy.filters entry %r=%r."
                    % (profile_path, pat, action)
                )
            if action == "exclude":
                filter_excludes.append(pat)
            else:
                filter_includes.append(pat)

    shell_env["ignore_default_excludes"] = False
    shell_env["experimental_use_profile"] = False

    existing_excludes = shell_env.get("exclude")
    if existing_excludes is not None and not isinstance(existing_excludes, list):
        raise CodexRunError(
            "Profile config %s has non-list 'shell_environment_policy.exclude'." % profile_path
        )
    merged_excludes = list(SHELL_ENV_EXCLUDES)
    for item in (existing_excludes or []) + filter_excludes:
        if isinstance(item, str) and item not in merged_excludes:
            merged_excludes.append(item)
    shell_env["exclude"] = merged_excludes

    # Codex applies `set` AFTER default/custom excludes. Strip excluded sensitive keys,
    # shell startup hijack vars, and anti-nesting overrides from `set`, then force
    # CODEX_RUN_ACTIVE="1" so `inherit = "core"|"none"` or broad `exclude` cannot strip it.
    raw_set = shell_env.get("set")
    if raw_set is not None and not isinstance(raw_set, dict):
        raise CodexRunError(
            "Profile config %s has non-table 'shell_environment_policy.set'." % profile_path
        )
    sanitized_set = {}
    if isinstance(raw_set, dict):
        for k, v in raw_set.items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            upper_k = k.upper()
            if upper_k in STRIPPED_SHELL_STARTUP_VARS:
                continue
            if upper_k in ACTIVE_MARKERS:
                continue
            if _is_enforced_excluded_env_var(k):
                continue
            sanitized_set[k] = v
    sanitized_set[DELEGATE_MARKER] = "1"
    shell_env["set"] = sanitized_set

    # Codex applies `include_only` LAST (after `set`). Ensure CODEX_RUN_ACTIVE is retained
    # whenever a non-empty `include_only` whitelist is configured.
    raw_include_only = shell_env.get("include_only")
    if raw_include_only is not None and not isinstance(raw_include_only, list):
        raise CodexRunError(
            "Profile config %s has non-list 'shell_environment_policy.include_only'."
            % profile_path
        )
    combined_includes = [
        item for item in ((raw_include_only or []) + filter_includes) if isinstance(item, str)
    ]
    if combined_includes:
        if not any(_wildmatch_ci(DELEGATE_MARKER, pat) for pat in combined_includes):
            combined_includes.append(DELEGATE_MARKER)
        shell_env["include_only"] = combined_includes
    elif "include_only" in shell_env:
        shell_env["include_only"] = []

    cfg["shell_environment_policy"] = shell_env

    tools_cfg = dict(cfg["tools"]) if isinstance(cfg.get("tools"), dict) else {}
    rui_cfg = (
        dict(tools_cfg["experimental_request_user_input"])
        if isinstance(tools_cfg.get("experimental_request_user_input"), dict)
        else {}
    )
    rui_cfg["enabled"] = False
    tools_cfg["experimental_request_user_input"] = rui_cfg
    cfg["tools"] = tools_cfg

    provider = cfg.get("model_provider")
    model_provider = provider.strip() if isinstance(provider, str) and provider.strip() else None
    return cfg, model_provider


def parse_profile_top_level_config(profile_path):
    data = parse_profile_config(profile_path)
    return {
        key: data[key]
        for key in ("model", "model_reasoning_effort", "model_catalog_json")
        if isinstance(data.get(key), str)
    }


def list_models(profile=None, environment=None):
    env = os.environ if environment is None else environment
    if not profile:
        cache_path = resolve_codex_home(env) / "models_cache.json"
        catalog = load_model_catalog(env)
        if not catalog:
            raise CodexRunError(
                "No visible models found in %s. Run 'codex' once to refresh the local model cache, "
                "or omit -m to use the default model / pass a full model slug." % cache_path
            )
        return [
            _format_model_line(m["slug"].strip(), efforts=_extract_supported_efforts(m))
            for m in catalog
        ]

    profile_path = validate_profile(profile, env)
    cfg = parse_profile_top_level_config(profile_path)
    default_model = (cfg.get("model") or "").strip() or None
    default_effort = (cfg.get("model_reasoning_effort") or "").strip() or None
    catalog_raw = (cfg.get("model_catalog_json") or "").strip() or None

    if catalog_raw:
        catalog_path = expand_path_with_env(catalog_raw, env, base_dir=profile_path.parent)
        if not catalog_path.is_file():
            raise CodexRunError(
                "Profile '%s' references missing model_catalog_json: %s"
                % (profile, catalog_path)
            )
        try:
            data = json.loads(catalog_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CodexRunError(
                "Failed to load model_catalog_json for profile '%s' at %s: %s"
                % (profile, catalog_path, exc)
            ) from exc
        models_raw = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models_raw, list):
            raise CodexRunError(
                "Invalid model_catalog_json for profile '%s' at %s: missing 'models' list."
                % (profile, catalog_path)
            )
        listed = [
            m
            for m in models_raw
            if isinstance(m, dict)
            and isinstance(m.get("slug"), str)
            and m.get("slug").strip()
            and (m.get("visibility") is None or m.get("visibility") == "list")
        ]
        if not listed:
            raise CodexRunError(
                "No visible models found in model_catalog_json for profile '%s' at %s."
                % (profile, catalog_path)
            )
        return [
            _format_model_line(
                m["slug"].strip(),
                efforts=_extract_supported_efforts(m),
                is_default=bool(default_model and m["slug"].strip() == default_model),
            )
            for m in listed
        ]

    if default_model:
        return [
            _format_model_line(
                default_model,
                is_default=True,
                default_effort=default_effort,
            )
        ]

    raise CodexRunError(
        "Profile '%s' at %s defines neither 'model_catalog_json' nor a top-level 'model'."
        % (profile, profile_path)
    )


def _parse_version_tuple(slug, short_name):
    prefix = slug[: -(len(short_name) + 1)]
    m = re.search(r"-(\d+(?:\.\d+)*)\Z", prefix)
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def _compare_versions(ver_a, ver_b):
    max_len = max(len(ver_a), len(ver_b))
    for idx in range(max_len):
        da = ver_a[idx] if idx < len(ver_a) else 0
        db = ver_b[idx] if idx < len(ver_b) else 0
        if da != db:
            return da - db
    return 0


def resolve_model_and_effort(model, effort, profile=None, environment=None):
    if effort is not None and not EFFORT_PATTERN.fullmatch(effort):
        raise CodexRunError("Invalid reasoning effort %r." % effort)
    if not profile and effort is None:
        effort = "medium"
    if profile or not model:
        return model, effort

    catalog = load_model_catalog(environment)
    if not catalog:
        return model, effort

    hit = next((m for m in catalog if m.get("slug") == model), None)
    if hit is None:
        tail = [m for m in catalog if str(m.get("slug", "")).endswith("-" + model)]
        if len(tail) > 1:
            versions = [_parse_version_tuple(m["slug"], model) for m in tail]
            if not all(versions):
                raise CodexRunError(
                    "Model '%s' matches several slugs (%s); pass the full slug."
                    % (model, ", ".join(m["slug"] for m in tail))
                )
            paired = sorted(
                zip(versions, tail),
                key=lambda item: item[0] + (0,) * (8 - len(item[0])),
                reverse=True,
            )
            if _compare_versions(paired[0][0], paired[1][0]) == 0:
                raise CodexRunError(
                    "Model '%s' matches several slugs (%s); pass the full slug."
                    % (model, ", ".join(m["slug"] for m in tail))
                )
            hit = paired[0][1]
        elif len(tail) == 1:
            hit = tail[0]

    if hit is None:
        raise CodexRunError(
            "Unknown model '%s'; available in models_cache.json: %s"
            % (model, ", ".join(m["slug"] for m in catalog))
        )

    if effort:
        levels = _extract_supported_efforts(hit)
        if levels and effort not in levels:
            raise CodexRunError(
                "Model '%s' does not support effort '%s'; supported: %s"
                % (hit["slug"], effort, ", ".join(levels))
            )

    return hit["slug"], effort


def read_task(stdin, stderr, prompt_file=None):
    if prompt_file:
        p = Path(prompt_file).expanduser()
        if not p.is_file():
            raise CodexRunError("Prompt file does not exist: %s" % prompt_file)
        try:
            task = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CodexRunError("Failed to read prompt file %s: %s" % (prompt_file, exc)) from exc
    else:
        if hasattr(stdin, "isatty") and stdin.isatty():
            raise CodexRunError(
                "No task was provided and stdin is a TTY; pass a positional prompt, --prompt-file, or pipe UTF-8 input on stdin."
            )
        task = read_stdin_utf8(stdin)
    if not task.strip():
        raise CodexRunError("No task was provided.")
    return task


def build_prompt(profile, task):
    if profile == "deepseek":
        return "%s\n\n%s\n\nTask:\n%s" % (DELEGATE_GUARD, DEEPSEEK_GUARD, task)
    return "%s\n\nTask:\n%s" % (DELEGATE_GUARD, task)


def build_app_server_command(
    codex_bin,
    cwd,
    sandbox,
    profile=None,
    model=None,
    effort=None,
):
    exclude_toml = "[" + ", ".join(json.dumps(item) for item in SHELL_ENV_EXCLUDES) + "]"
    command = [codex_bin]
    if profile:
        # Codex CLI 0.173+ rejects `--profile` on `app-server`; profile layers are
        # passed via `thread/start` / `thread/resume` `config`, while `--strict-config`
        # still validates those overrides.
        command.append("--strict-config")
    command.extend(
        [
            "-c",
            "allow_login_shell=false",
            "-c",
            "shell_environment_policy.ignore_default_excludes=false",
            "-c",
            "shell_environment_policy.experimental_use_profile=false",
            "-c",
            "shell_environment_policy.exclude=%s" % exclude_toml,
            "-c",
            'shell_environment_policy.set.%s="1"' % DELEGATE_MARKER,
            "-c",
            "tools.experimental_request_user_input.enabled=false",
            "--sandbox",
            sandbox,
            "--cd",
            str(cwd),
            "-a",
            "never",
        ]
    )
    if model:
        command.extend(["--model", model])
    if effort:
        command.extend(["-c", "model_reasoning_effort=%s" % json.dumps(effort)])
    command.extend(["app-server", "--stdio"])
    return command


def save_thread_meta(thread_id, meta, environment=None):
    try:
        path = thread_meta_path(thread_id, environment)
        atomic_write_text(path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    except CodexRunError:
        raise
    except Exception as exc:
        raise CodexRunError(
            "Failed to save thread metadata for %s: %s" % (thread_id, exc)
        ) from exc


def load_thread_meta(thread_id, environment=None):
    try:
        path = thread_meta_path(thread_id, environment)
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _taint_thread_meta(thread_id, policy_code, fallback_meta=None, environment=None, stderr=None, secrets=()):
    if not thread_id:
        return False
    try:
        existing = load_thread_meta(thread_id, environment)
        merged = dict(existing or fallback_meta or {"thread_id": thread_id})
        merged["thread_id"] = thread_id
        merged["tainted_by_policy"] = True
        merged["taint_policy_code"] = policy_code
        merged["tainted_at"] = time.time()
        save_thread_meta(thread_id, merged, environment)
        return True
    except Exception as exc:
        if stderr is not None:
            try:
                write_line_utf8(
                    sanitize(
                        "[codex-run] WARNING: failed to persist policy taint for thread %s (%s); "
                        "--resume will NOT be automatically blocked." % (thread_id, exc),
                        secrets,
                    ),
                    stderr,
                )
            except Exception:
                pass
        return False


_NON_RETRYABLE_HTTP_RE = re.compile(
    r"(?:\b(?:http(?:/\d(?:\.\d)?)?|status(?:[\s_-]?code)?|code|error|err)\s*[:=#]?\s*(?:400|401|403)\b"
    r"|\b(?:400|401|403)\s+(?:bad request|unauthorized|forbidden)\b)",
    re.IGNORECASE,
)


def _emit_codex_meta(stderr_stream, meta_obj, secrets=(), raw_error_sanitized=False):
    try:
        if isinstance(meta_obj, dict):
            safe_obj = {}
            for k, v in meta_obj.items():
                if k == "raw_error":
                    if raw_error_sanitized:
                        safe_obj[k] = v
                    elif v is not None:
                        san_raw, raw_trunc = policy_guard.sanitize_raw_error(v, extra_secrets=secrets)
                        safe_obj[k] = san_raw
                        if raw_trunc:
                            safe_obj["raw_error_truncated"] = True
                else:
                    safe_obj[k] = sanitize_json_value(v, secrets)
        else:
            safe_obj = sanitize_json_value(meta_obj, secrets)
        line = "CODEX_RUN_META=%s" % policy_guard.dumps_single_line_json(safe_obj)
        write_line_utf8(line, stderr_stream)
    except Exception:
        pass


def _is_non_retryable_runtime_error(raw_payload, message):
    msg_str = str(message or "")
    msg_l = msg_str.lower()
    if any(k in msg_l for k in ("bad request", "unauthorized", "forbidden", "invalid_api_key")) or _NON_RETRYABLE_HTTP_RE.search(msg_str):
        return True
    if isinstance(raw_payload, dict):
        err = raw_payload.get("error") if isinstance(raw_payload.get("error"), dict) else raw_payload
        status = err.get("httpStatusCode") or err.get("http_status") or err.get("status_code")
        if status in (400, 401, 403):
            return True
        cei = str(err.get("codexErrorInfo") or err.get("codex_error_info") or "").lower()
        if cei in ("badrequest", "unauthorized", "sandboxerror"):
            return True
    return False


def process_group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop_process_group(proc, grace_seconds=PROCESS_KILL_GRACE_SECONDS, pgid=None):
    """Terminate the child process group (SIGTERM -> SIGKILL) and confirm group exit.

    Returns True when the leader is reaped and no process remains in the group.
    """
    if proc is None:
        return True
    if pgid is None:
        pgid = getattr(proc, "_codex_run_pgid", None)
    if pgid is None:
        try:
            pgid = os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError, OSError):
            pgid = proc.pid

    if proc.poll() is not None and not process_group_alive(pgid):
        return True

    for sig, wait_window in ((signal.SIGTERM, grace_seconds), (signal.SIGKILL, grace_seconds)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            if proc.poll() is not None and not process_group_alive(pgid):
                return True
        deadline = time.monotonic() + wait_window
        while time.monotonic() < deadline:
            if proc.poll() is not None and not process_group_alive(pgid):
                return True
            time.sleep(0.02)

    if proc.poll() is None:
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
    return (proc.poll() is not None) and (not process_group_alive(pgid))


def acquire_thread_lock(thread_id, environment=None):
    """Acquire an exclusive non-blocking flock for `thread_id`.

    The `.lock` file is intentionally kept on disk after unlock to avoid the
    classic POSIX `flock + unlink` inode replacement race.
    """
    active_dir = _ensure_private_dir(
        _resolve_state_root_path(environment) / "active",
        label="active state directory",
    )
    lock_path = active_dir / ("%s.lock" % thread_id)
    try:
        return pyzk_file_lock.acquire(lock_path, blocking=False, mode=0o600)
    except pyzk_file_lock.LockBusyError as exc:
        raise CodexRunError(
            "Thread %s already has an active codex-run turn running; use --steer or wait for it to finish."
            % thread_id
        ) from exc
    except OSError as exc:
        raise CodexRunError(
            "Failed to open thread lock %s: %s" % (fs_to_utf8_text(lock_path), exc)
        ) from exc


def release_thread_lock(lock):
    if lock is None:
        return
    try:
        lock.release()
    except OSError:
        pass


def _short_sock_dir_path():
    return Path("/tmp") / ("codex-run-%d" % os.getuid())


def _ensure_private_short_sock_dir():
    """Return a private `/tmp/codex-run-<uid>` directory safe on multi-user Linux/macOS."""
    return _ensure_private_dir(_short_sock_dir_path(), label="fallback socket directory")


def _state_root_hash8(environment=None):
    root = _resolve_state_root_path(environment)
    try:
        canon = os.path.realpath(str(root))
    except OSError:
        canon = os.path.abspath(str(root))
    return hashlib.sha256(os.fsencode(canon)).hexdigest()[:8]


def _fallback_socket_path(thread_id, environment=None, ensure_dir=False):
    base_dir = _ensure_private_short_sock_dir() if ensure_dir else _short_sock_dir_path()
    return base_dir / ("%s-%s.sock" % (_state_root_hash8(environment), thread_id))


_SOCK_FALLBACK_ERRNOS = frozenset(
    e
    for e in (
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EINVAL", None),
        getattr(errno, "ENAMETOOLONG", None),
        getattr(errno, "EAFNOSUPPORT", None),
    )
    if e is not None
)


class _SteerRequest:
    """Thread-safe steer request with atomic claim/abandon state to prevent ghost execution."""

    __slots__ = ("req", "deadline", "lock", "claimed", "abandoned", "replied", "reply_q")

    def __init__(self, req, deadline=None):
        self.req = req
        self.deadline = deadline
        self.lock = threading.Lock()
        self.claimed = False
        self.abandoned = False
        self.replied = False
        self.reply_q = queue.Queue(maxsize=1)

    def is_abandoned(self):
        with self.lock:
            if (
                not self.abandoned
                and not self.claimed
                and self.deadline is not None
                and time.monotonic() >= self.deadline
            ):
                self.abandoned = True
            return self.abandoned

    def try_claim(self):
        with self.lock:
            if self.abandoned or self.claimed:
                return False
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.abandoned = True
                return False
            self.claimed = True
            return True

    def try_abandon(self):
        with self.lock:
            if self.claimed:
                return False
            self.abandoned = True
            return True

    def reply(self, payload):
        with self.lock:
            if self.replied:
                return
            self.replied = True
            try:
                self.reply_q.put_nowait(payload)
            except queue.Full:
                pass


def _normalize_control_action(req):
    if not isinstance(req, dict):
        return None, {
            "ok": False,
            "cancelled": True,
            "status": "not_sent",
            "error": "Invalid steer request payload.",
        }
    if "action" not in req:
        if "text" in req:
            action = "steer"
        else:
            return None, {
                "ok": False,
                "cancelled": True,
                "status": "not_sent",
                "error": "unknown action: missing action",
            }
    else:
        action = req.get("action")
        if not isinstance(action, str) or action not in ("steer", "cancel"):
            return None, {
                "ok": False,
                "cancelled": True,
                "status": "not_sent",
                "error": "unknown action: %r" % (action,),
            }
    if action == "steer":
        text = req.get("text")
        if not isinstance(text, str):
            return None, {
                "ok": False,
                "cancelled": True,
                "status": "not_sent",
                "error": "Steer text must be a non-empty string.",
            }
        if not text.strip():
            return None, {
                "ok": False,
                "cancelled": True,
                "status": "not_sent",
                "error": "Empty steer message.",
            }
    return action, None


class SteerServer:
    """Per-thread Unix domain socket server allowing mid-turn `--steer` and `--cancel`."""

    def __init__(self, thread_id, handler, environment=None, lock_fd=None):
        self.thread_id = thread_id
        self.handler = handler
        self.environment = environment
        active_dir = _resolve_state_root_path(environment) / "active"
        self.meta_path = active_dir / ("%s.json" % thread_id)
        preferred_sock = active_dir / ("%s.sock" % thread_id)
        # Keep AF_UNIX path well below macOS (104B) and Linux (108B) sun_path limits.
        if len(os.fsencode(str(preferred_sock))) <= SOCKET_PATH_MAX_BYTES:
            self.sock_path = preferred_sock
            self._used_fallback = False
        else:
            self.sock_path = _fallback_socket_path(thread_id, environment, ensure_dir=False)
            self._used_fallback = True
        self._lock_fd = lock_fd
        self._bound_sock_path = None
        self._meta_written = False
        self._server = None
        self._thread = None
        self._closed = False
        self._conn_sem = threading.Semaphore(STEER_MAX_CONCURRENT_CONNS)
        self._workers_lock = threading.Lock()
        self._replying_workers = set()

    def _bind_unix_socket(self, sock_path):
        _ensure_private_dir(sock_path.parent, label="steer socket directory")
        sp = str(sock_path)
        if os.path.lexists(sp):
            try:
                st = os.lstat(sp)
            except OSError as exc:
                raise CodexRunError(
                    "Cannot inspect existing steer socket path %s: %s"
                    % (fs_to_utf8_text(sp), exc)
                ) from exc
            if (
                stat.S_ISLNK(st.st_mode)
                or not stat.S_ISSOCK(st.st_mode)
                or st.st_uid != os.getuid()
            ):
                raise CodexRunError(
                    "Refusing to replace non-socket, symlink, or foreign path at %s"
                    % fs_to_utf8_text(sp)
                )
            try:
                os.unlink(sp)
            except OSError as exc:
                raise CodexRunError(
                    "Failed to remove stale steer socket %s: %s" % (fs_to_utf8_text(sp), exc)
                ) from exc
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(sp)
            try:
                os.chmod(sp, 0o600)
            except OSError:
                pass
            srv.listen(STEER_MAX_CONCURRENT_CONNS)
            srv.settimeout(0.2)
            return srv
        except BaseException:
            try:
                srv.close()
            except OSError:
                pass
            raise

    def start(self, initial_meta=None):
        _ensure_private_dir(self.meta_path.parent, label="active state directory")
        if self._lock_fd is None:
            self._lock_fd = acquire_thread_lock(self.thread_id, self.environment)
        try:
            srv = self._bind_unix_socket(self.sock_path)
        except OSError as exc:
            if not self._used_fallback and exc.errno in _SOCK_FALLBACK_ERRNOS:
                self.sock_path = _fallback_socket_path(
                    self.thread_id, self.environment, ensure_dir=True
                )
                self._used_fallback = True
                srv = self._bind_unix_socket(self.sock_path)
            else:
                raise
        self._server = srv
        self._bound_sock_path = self.sock_path
        meta = dict(initial_meta or {})
        meta.update(
            {
                "thread_id": self.thread_id,
                "pid": os.getpid(),
                "socket_path": fs_to_utf8_text(self.sock_path),
                "started_at": time.time(),
            }
        )
        atomic_write_text(self.meta_path, json.dumps(meta, ensure_ascii=False) + "\n")
        self._meta_written = True
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()

    def _serve_loop(self):
        while not self._closed and self._server is not None:
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self._closed or not self._conn_sem.acquire(blocking=False):
                try:
                    if not self._closed:
                        conn.settimeout(1.0)
                        conn.sendall(
                            (
                                json.dumps(
                                    {
                                        "ok": False,
                                        "cancelled": True,
                                        "status": "not_sent",
                                        "error": "Too many concurrent control connections.",
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n"
                            ).encode("utf-8")
                        )
                except OSError:
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass
                if self._closed:
                    break
                continue
            worker = threading.Thread(
                target=self._handle_conn,
                args=(conn,),
                name="codex-steer-conn",
                daemon=True,
            )
            try:
                worker.start()
            except Exception:
                self._conn_sem.release()
                try:
                    conn.close()
                except OSError:
                    pass

    def _handle_conn(self, conn):
        cur_thread = threading.current_thread()
        registered_replying = False
        try:
            with conn:
                try:
                    conn.settimeout(5.0)
                    raw = bytearray()
                    too_large = False
                    while True:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        raw.extend(chunk)
                        if len(raw) > 1024 * 1024:
                            too_large = True
                            break
                        if b"\n" in chunk:
                            break
                    with self._workers_lock:
                        self._replying_workers.add(cur_thread)
                        registered_replying = True
                    if too_large:
                        resp = {
                            "ok": False,
                            "cancelled": True,
                            "status": "not_sent",
                            "error": "Control request exceeds 1 MiB limit.",
                        }
                    else:
                        line = bytes(raw).split(b"\n", 1)[0]
                        req = json.loads(line.decode("utf-8", errors="replace").strip())
                        action, err_resp = _normalize_control_action(req)
                        if err_resp is not None:
                            resp = err_resp
                        else:
                            normalized_req = dict(req)
                            normalized_req["action"] = action
                            resp = self.handler(normalized_req)
                except Exception as exc:
                    resp = {"ok": False, "error": str(exc)}
                try:
                    conn.settimeout(5.0)
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                except OSError:
                    pass
        finally:
            if registered_replying:
                with self._workers_lock:
                    self._replying_workers.discard(cur_thread)
            self._conn_sem.release()

    def close(self):
        self._closed = True
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        with self._workers_lock:
            workers = list(self._replying_workers)
        if workers:
            join_deadline = time.monotonic() + 0.5
            for worker in workers:
                rem = join_deadline - time.monotonic()
                if rem <= 0:
                    break
                worker.join(timeout=rem)
        if self._lock_fd is not None:
            uid = os.getuid()
            if self._bound_sock_path is not None:
                sp = str(self._bound_sock_path)
                try:
                    if os.path.lexists(sp):
                        st = os.lstat(sp)
                        if (
                            not stat.S_ISLNK(st.st_mode)
                            and stat.S_ISSOCK(st.st_mode)
                            and st.st_uid == uid
                        ):
                            os.unlink(sp)
                except OSError:
                    pass
                self._bound_sock_path = None
            if self._meta_written:
                mp = str(self.meta_path)
                try:
                    if os.path.lexists(mp):
                        st = os.lstat(mp)
                        if (
                            not stat.S_ISLNK(st.st_mode)
                            and stat.S_ISREG(st.st_mode)
                            and st.st_uid == uid
                        ):
                            os.unlink(mp)
                except OSError:
                    pass
                self._meta_written = False
            release_thread_lock(self._lock_fd)
            self._lock_fd = None


def _validate_steer_socket_path(sock_file, thread_id, environment=None):
    sock_path = Path(sock_file)
    if not sock_path.is_absolute():
        raise CodexRunError(
            "Refusing to connect to relative steer socket path for thread %s." % thread_id
        )

    active_dir = _resolve_state_root_path(environment) / "active"
    short_dir = _short_sock_dir_path()
    trusted_parents = set()
    exact_allowed = set()
    if not os.path.islink(str(active_dir)):
        active_real = os.path.realpath(str(active_dir))
        trusted_parents.add(active_real)
        exact_allowed.add(os.path.join(active_real, "%s.sock" % thread_id))
    if not os.path.islink(str(short_dir)):
        short_real = os.path.realpath(str(short_dir))
        trusted_parents.add(short_real)
        exact_allowed.add(
            os.path.join(short_real, "%s-%s.sock" % (_state_root_hash8(environment), thread_id))
        )

    parent = sock_path.parent
    try:
        parent_st = os.lstat(str(parent))
    except FileNotFoundError as exc:
        parent_real = os.path.realpath(str(parent))
        if parent_real not in trusted_parents:
            raise CodexRunError(
                "Refusing to connect to steer socket outside trusted state directories: %s"
                % fs_to_utf8_text(sock_path)
            ) from exc
        candidate_canon = os.path.join(parent_real, sock_path.name)
        if candidate_canon not in exact_allowed:
            raise CodexRunError(
                "Refusing to connect to steer socket that does not match expected endpoint for thread %s: %s"
                % (thread_id, fs_to_utf8_text(sock_path))
            ) from exc
        raise NoActiveRunError(
            "No active codex-run turn found for thread %s (socket directory not present); use --resume instead."
            % thread_id
        ) from exc
    except OSError as exc:
        raise CodexRunError(
            "Unsafe steer socket directory for thread %s: %s" % (thread_id, exc)
        ) from exc

    uid = os.getuid()
    if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
        raise CodexRunError(
            "Refusing to connect via symlinked or non-directory steer socket parent: %s"
            % fs_to_utf8_text(parent)
        )
    if parent_st.st_uid != uid:
        raise CodexRunError(
            "Refusing to connect to steer socket directory owned by another user: %s"
            % fs_to_utf8_text(parent)
        )
    if (parent_st.st_mode & 0o077) != 0:
        raise CodexRunError(
            "Refusing to connect to steer socket in non-0700 directory: %s"
            % fs_to_utf8_text(parent)
        )

    parent_real = os.path.realpath(str(parent))
    if parent_real not in trusted_parents:
        raise CodexRunError(
            "Refusing to connect to steer socket outside trusted state directories: %s"
            % fs_to_utf8_text(sock_path)
        )

    candidate_canon = os.path.join(parent_real, sock_path.name)
    if candidate_canon not in exact_allowed:
        raise CodexRunError(
            "Refusing to connect to steer socket that does not match expected endpoint for thread %s: %s"
            % (thread_id, fs_to_utf8_text(sock_path))
        )

    try:
        sock_st = os.lstat(str(sock_path))
    except FileNotFoundError as exc:
        raise NoActiveRunError(
            "No active codex-run turn found for thread %s (socket not present); use --resume instead."
            % thread_id
        ) from exc
    except OSError as exc:
        raise CodexRunError(
            "Cannot inspect steer socket for thread %s: %s" % (thread_id, exc)
        ) from exc

    if stat.S_ISLNK(sock_st.st_mode) or not stat.S_ISSOCK(sock_st.st_mode):
        raise CodexRunError(
            "Refusing to connect to unsafe non-socket or symlink path: %s"
            % fs_to_utf8_text(sock_path)
        )
    if sock_st.st_uid != uid:
        raise CodexRunError(
            "Refusing to connect to steer socket owned by another user: %s"
            % fs_to_utf8_text(sock_path)
        )


def _resolve_active_socket_path(thread_id, env):
    active_dir = _resolve_state_root_path(env) / "active"
    meta_file = active_dir / ("%s.json" % thread_id)
    sock_file = active_dir / ("%s.sock" % thread_id)
    if len(os.fsencode(str(sock_file))) > SOCKET_PATH_MAX_BYTES:
        sock_file = _fallback_socket_path(thread_id, env, ensure_dir=False)
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(meta, dict) and isinstance(meta.get("socket_path"), str) and meta["socket_path"]:
                sock_file = Path(utf8_text_to_fs(meta["socket_path"]))
        except Exception:
            pass
    return sock_file


def steer_active_run(thread_id, message, timeout=10.0, environment=None, deadline=None):
    """Send a mid-turn steer message to a currently running codex_run.py process."""
    env = os.environ if environment is None else environment
    validate_not_nested(env)
    thread_id = validate_thread_id(thread_id)
    if not message or not message.strip():
        raise CodexRunError("Steer message cannot be empty.")
    try:
        timeout_val = float(timeout)
    except (TypeError, ValueError) as exc:
        raise CodexRunError("Steer timeout must be a finite positive number.") from exc
    if not math.isfinite(timeout_val) or timeout_val <= 0:
        raise CodexRunError("Steer timeout must be a finite positive number.")

    sock_file = _resolve_active_socket_path(thread_id, env)
    _validate_steer_socket_path(sock_file, thread_id, env)
    eff_deadline = time.monotonic() + timeout_val
    if deadline is not None:
        eff_deadline = min(eff_deadline, float(deadline))
    sent_payload = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            rem = eff_deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout("timed out before connecting to active turn socket")
            sock.settimeout(rem)
            sock.connect(str(sock_file))
            rem = eff_deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout("timed out before sending steer request")
            margin = min(0.5, rem * 0.35) if rem > 0.04 else rem * 0.5
            server_budget = max(0.005, rem - margin)
            deadline_epoch = time.time() + server_budget
            payload = (
                json.dumps(
                    {
                        "action": "steer",
                        "text": message,
                        "timeout": round(server_budget, 4),
                        "deadline_epoch": deadline_epoch,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            sock.settimeout(rem)
            sock.sendall(payload.encode("utf-8"))
            sent_payload = True
            raw = b""
            while len(raw) < 1024 * 1024:
                rem = eff_deadline - time.monotonic()
                if rem <= 0:
                    raise socket.timeout("timed out waiting for steer response")
                sock.settimeout(rem)
                chunk = sock.recv(65536)
                if not chunk:
                    break
                raw += chunk
                if b"\n" in raw:
                    break
    except socket.timeout as exc:
        if sent_payload:
            raise CodexRunError(
                "Timed out waiting for steer response for thread %s; delivery status is unknown "
                "(the steer may have already been dispatched -- check the active run before retrying)."
                % thread_id
            ) from exc
        raise CodexRunError(
            "Timed out connecting to active turn socket for thread %s: %s (use --resume if the turn already finished)."
            % (thread_id, exc)
        ) from exc
    except OSError as exc:
        raise CodexRunError(
            "Failed to connect to active turn socket for thread %s: %s (use --resume if the turn already finished)."
            % (thread_id, exc)
        ) from exc
    if not raw.strip():
        raise CodexRunError("Empty response from active turn socket for thread %s." % thread_id)
    try:
        resp = json.loads(raw.decode("utf-8", errors="replace").strip())
    except ValueError as exc:
        raise CodexRunError(
            "Invalid response from active turn socket for thread %s: %s" % (thread_id, exc)
        ) from exc
    if not isinstance(resp, dict) or not resp.get("ok"):
        err_msg = resp.get("error") if isinstance(resp, dict) else "invalid response"
        raise CodexRunError(
            "Steer rejected for thread %s: %s" % (thread_id, err_msg or "unknown error")
        )
    return resp


def cancel_active_run(
    target,
    timeout=DEFAULT_CANCEL_TIMEOUT_SECONDS,
    environment=None,
    startup_cwd=None,
):
    """Send a cancel request to a currently running codex_run.py process."""
    env = os.environ if environment is None else environment
    validate_not_nested(env)
    try:
        timeout_val = float(timeout)
    except (TypeError, ValueError) as exc:
        raise CodexRunError("Cancel timeout must be a finite positive number.") from exc
    if not math.isfinite(timeout_val) or timeout_val <= 0:
        raise CodexRunError("Cancel timeout must be a finite positive number.")

    deadline = time.monotonic() + timeout_val
    thread_id = resolve_thread_id_arg(
        target,
        environment=env,
        startup_cwd=startup_cwd,
        wait_timeout=timeout_val,
    )
    sock_file = _resolve_active_socket_path(thread_id, env)
    _validate_steer_socket_path(sock_file, thread_id, env)

    sent_payload = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise ControlTimeoutError(
                    "Timed out before connecting to active turn socket for thread %s."
                    % thread_id
                )
            sock.settimeout(rem)
            try:
                sock.connect(str(sock_file))
            except (FileNotFoundError, ConnectionRefusedError) as exc:
                raise NoActiveRunError(
                    "No active codex-run turn found for thread %s (socket not accepting connections)."
                    % thread_id
                ) from exc
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise ControlTimeoutError(
                    "Timed out before sending cancel request for thread %s." % thread_id
                )
            margin = min(0.5, rem * 0.35) if rem > 0.04 else rem * 0.5
            server_budget = max(0.005, rem - margin)
            deadline_epoch = time.time() + server_budget
            payload = (
                json.dumps(
                    {
                        "action": "cancel",
                        "timeout": round(server_budget, 4),
                        "deadline_epoch": deadline_epoch,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            sock.settimeout(rem)
            sock.sendall(payload.encode("utf-8"))
            sent_payload = True
            raw = b""
            while len(raw) < 1024 * 1024:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise socket.timeout("timed out waiting for cancel response")
                sock.settimeout(rem)
                chunk = sock.recv(65536)
                if not chunk:
                    break
                raw += chunk
                if b"\n" in raw:
                    break
    except (NoActiveRunError, ControlTimeoutError):
        raise
    except socket.timeout as exc:
        if sent_payload:
            raise CodexRunError(
                "Timed out waiting for cancel response for thread %s; cancellation status is unknown "
                "(check the runner process before retrying)."
                % thread_id
            ) from exc
        raise ControlTimeoutError(
            "Timed out connecting to active turn socket for thread %s: %s"
            % (thread_id, exc)
        ) from exc
    except OSError as exc:
        if not sent_payload and exc.errno in (errno.ENOENT, errno.ECONNREFUSED):
            raise NoActiveRunError(
                "No active codex-run turn found for thread %s: %s" % (thread_id, exc)
            ) from exc
        raise CodexRunError(
            "Failed to communicate with active turn socket for thread %s: %s"
            % (thread_id, exc)
        ) from exc

    if not raw.strip():
        raise CodexRunError(
            "Empty response from active turn socket for thread %s; cancellation status is unknown."
            % thread_id
        )
    try:
        resp = json.loads(raw.decode("utf-8", errors="replace").strip())
    except ValueError as exc:
        raise CodexRunError(
            "Invalid response from active turn socket for thread %s: %s" % (thread_id, exc)
        ) from exc
    if not isinstance(resp, dict):
        raise CodexRunError("Invalid cancel response from active turn socket for thread %s." % thread_id)

    err_msg = resp.get("error") if isinstance(resp.get("error"), str) else ""
    state = resp.get("state")
    if resp.get("ok") and state in ("cancelling", "already_cancelling"):
        return resp
    if state == "already_finishing":
        out_resp = dict(resp)
        out_resp.setdefault("ok", False)
        out_resp.setdefault("action", "cancel")
        out_resp.setdefault("state", "already_finishing")
        out_resp.setdefault("session_id", thread_id)
        out_resp.setdefault("thread_id", thread_id)
        out_resp.setdefault("error", err_msg or "turn already finishing or finished")
        raise NoActiveRunError(
            "Cancel rejected for thread %s: %s"
            % (thread_id, err_msg or "turn already finishing or finished"),
            response=out_resp,
        )
    lower_err = err_msg.lower()
    if (
        "invalid steer request action" in lower_err
        or "unknown action" in lower_err
        or "empty steer message" in lower_err
    ):
        raise CodexRunError(
            "Target runner is an older version that does not support --cancel."
        )
    raise CodexRunError(
        "Cancel rejected for thread %s: %s" % (thread_id, err_msg or "unknown error")
    )


def _start_stream_reader(stream, tag, out_queue):
    def _reader():
        try:
            for line in iter(stream.readline, ""):
                out_queue.put((tag, line))
        except Exception:
            pass
        finally:
            out_queue.put(("eof_" + tag, ""))

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    return t


def _canonical_target_path(raw_path):
    target = Path(raw_path).expanduser()
    try:
        parent = target.parent.resolve(strict=True)
    except OSError:
        parent = Path(os.path.abspath(str(target.parent)))
    return parent / target.name


def run_codex_app_server(
    task,
    cwd,
    sandbox=DEFAULT_SANDBOX,
    profile=None,
    model=None,
    effort=None,
    resume_thread_id=None,
    timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
    thread_id_file=None,
    output_file=None,
    stderr=sys.stderr,
    environment=None,
    startup_cwd=None,
):
    environment = os.environ if environment is None else environment
    validate_not_nested(environment)

    try:
        timeout_val = float(timeout_seconds)
    except (TypeError, ValueError) as exc:
        raise CodexRunError("--timeout must be a finite positive number.") from exc
    if not math.isfinite(timeout_val) or timeout_val <= 0:
        raise CodexRunError("--timeout must be a finite positive number.")

    if thread_id_file and output_file:
        if _canonical_target_path(thread_id_file) == _canonical_target_path(output_file):
            raise CodexRunError("--session-id-file and --output cannot point to the same file.")

    base_cwd = os.getcwd() if startup_cwd is None else str(startup_cwd)
    pre_lock_fd = None
    zdotdir = None
    steer_server = None
    proc = None
    proc_pgid = None
    watchdog = None
    watchdog_fired = threading.Event()
    cancel_requested = threading.Event()
    loop_closed = threading.Event()
    state_lock = threading.Lock()
    run_state = "running"
    cancel_reason = None
    cleanup_lock = threading.Lock()
    cleanup_attempted = False
    cleanup_complete = True
    event_q = queue.Queue()
    next_rpc_id = 10
    root_tid = None
    effective_model = model
    effective_effort = effort
    seen_subagent_threads = set()
    auto_continues = 0
    pending_live_steers = []
    pending_steer_rpcs = {}
    token_summary = {}
    error_frames = []
    policy_block = None
    files_changed = False
    secrets = known_secret_values(environment)
    channel = policy_guard.derive_channel("codex-run", profile=profile)

    def _build_meta(
        status,
        exit_code,
        exit_reason,
        retryable,
        *,
        policy_blocked=False,
        policy_code=None,
        provider_error_code=None,
        error_summary=None,
        raw_error_payload=None,
        policy_warning=None,
        extra=None,
    ):
        meta = {
            "status": status,
            "exit_code": exit_code,
            "policy_blocked": bool(policy_blocked),
            "exit_reason": exit_reason,
            "retryable": bool(retryable),
            "channel": channel,
            "thread_id": root_tid or resume_thread_id,
            "model": effective_model,
            "effort": effective_effort,
            "profile": profile,
            "sandbox": sandbox,
            "subagents_spawned": len(seen_subagent_threads),
            "auto_continues": auto_continues,
            "tokens": token_summary,
        }
        if policy_blocked and policy_code:
            meta["policy_code"] = policy_code
        if provider_error_code:
            meta["provider_error_code"] = policy_guard.sanitize_single_line(
                provider_error_code, max_bytes=128, extra_secrets=secrets, env=environment
            )
        if error_summary:
            meta["error_summary"] = policy_guard.sanitize_single_line(
                error_summary, max_bytes=200, extra_secrets=secrets, env=environment
            )
        if raw_error_payload is not None:
            san_raw, raw_trunc = policy_guard.sanitize_raw_error(
                raw_error_payload, extra_secrets=secrets, env=environment
            )
            if san_raw is not None:
                meta["raw_error"] = san_raw
                if raw_trunc:
                    meta["raw_error_truncated"] = True
        if policy_warning:
            meta["policy_warning"] = policy_warning
        if extra:
            meta.update(extra)
        return meta

    def _collapse_error_frames():
        if not error_frames:
            return None
        return error_frames[0] if len(error_frames) == 1 else list(error_frames)

    def stop_child_group(recheck=False):
        nonlocal cleanup_attempted, cleanup_complete
        with cleanup_lock:
            if proc is None:
                return True
            if cleanup_attempted and not recheck:
                return cleanup_complete
            ok = bool(stop_process_group(proc))
            cleanup_attempted = True
            cleanup_complete = ok
            return ok

    def drain_pending_steers(cancelled=False):
        not_sent_err = (
            "Session is cancelling."
            if cancelled
            else "Turn already finished; use --resume instead."
        )
        dispatched_err = (
            "Session was cancelled before codex app-server acknowledged the dispatched turn/steer RPC; "
            "delivery status is unknown."
            if cancelled
            else (
                "Turn ended before codex app-server acknowledged the dispatched turn/steer RPC; "
                "delivery status is unknown (inspect the turn output before retrying with --resume)."
            )
        )
        while True:
            try:
                leftover = event_q.get_nowait()
            except queue.Empty:
                break
            if leftover[0] == "steer":
                steer_req = leftover[1]
                if steer_req.try_claim():
                    steer_req.reply(
                        {
                            "ok": False,
                            "cancelled": True,
                            "status": "not_sent",
                            "error": not_sent_err,
                        }
                    )
        while pending_live_steers:
            _, steer_req = pending_live_steers.pop(0)
            if steer_req.try_claim():
                steer_req.reply(
                    {
                        "ok": False,
                        "cancelled": True,
                        "status": "not_sent",
                        "error": not_sent_err,
                    }
                )
        for _, (_, steer_req) in list(pending_steer_rpcs.items()):
            steer_req.reply(
                {
                    "ok": False,
                    "status": "unknown",
                    "dispatched": True,
                    "error": dispatched_err,
                }
            )
        pending_steer_rpcs.clear()

    def _claim_non_cancel_terminal():
        nonlocal run_state
        with state_lock:
            if run_state in ("cancelling", "cancelled"):
                return True, False
            was_timeout = watchdog_fired.is_set()
            if run_state in ("running", "finishing"):
                run_state = "failed"
            loop_closed.set()
            return False, was_timeout

    def finalize_cancelled():
        nonlocal run_state
        prev_sigint = None
        prev_sigterm = None
        masked_signals = False
        try:
            prev_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
            prev_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
            masked_signals = True
        except ValueError:
            pass
        try:
            with state_lock:
                loop_closed.set()
                orig_reason = cancel_reason or "cancelled_by_request"
            drain_pending_steers(cancelled=True)
            cleanup_ok = stop_child_group()
            with state_lock:
                run_state = "cancelled"
            exit_rc = 143 if cleanup_ok else 1
            meta_reason = orig_reason if cleanup_ok else "process_group_cleanup_failed"
            extra_fields = {
                "reason": meta_reason,
                "cleanup_complete": bool(cleanup_ok),
            }
            if not cleanup_ok:
                extra_fields["cancel_reason"] = orig_reason
            meta_report = _build_meta(
                "cancelled",
                exit_rc,
                meta_reason,
                False,
                raw_error_payload=_collapse_error_frames(),
                extra=extra_fields,
            )
            if cleanup_ok:
                write_line_utf8("codex-run: cancelled by request.", stderr)
            else:
                write_line_utf8(
                    "codex-run: cancelled by request, but failed to confirm process group cleanup.",
                    stderr,
                )
            _emit_codex_meta(stderr, meta_report, secrets, raw_error_sanitized=True)
            return exit_rc
        finally:
            if masked_signals:
                try:
                    signal.signal(signal.SIGINT, prev_sigint)
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except ValueError:
                    pass

    def send_rpc(payload):
        if proc is None or proc.stdin is None:
            raise CodexRunError("codex app-server stdin is closed.")
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            raise CodexRunError("Failed to write to codex app-server stdin: %s" % exc) from exc

    def handle_socket_request(req):
        nonlocal run_state, cancel_reason
        action, err_resp = _normalize_control_action(req)
        if err_resp is not None:
            return err_resp

        if action == "cancel":
            should_trigger = False
            with state_lock:
                if run_state == "running":
                    run_state = "cancelling"
                    cancel_reason = "cancelled_by_request"
                    cancel_requested.set()
                    should_trigger = True
                    resp = {
                        "ok": True,
                        "action": "cancel",
                        "state": "cancelling",
                        "session_id": root_tid,
                        "thread_id": root_tid,
                    }
                elif run_state in ("cancelling", "cancelled"):
                    resp = {
                        "ok": True,
                        "action": "cancel",
                        "state": "already_cancelling",
                        "session_id": root_tid,
                        "thread_id": root_tid,
                    }
                else:
                    resp = {
                        "ok": False,
                        "action": "cancel",
                        "state": "already_finishing",
                        "session_id": root_tid,
                        "thread_id": root_tid,
                        "error": "turn already finishing or finished",
                    }
            if should_trigger:
                event_q.put(("cancel", "cancelled_by_request"))
                threading.Thread(
                    target=stop_child_group,
                    name="codex-cancel-cleanup",
                    daemon=True,
                ).start()
            return resp

        with state_lock:
            cur_state = run_state
        if cur_state in ("cancelling", "cancelled"):
            return {
                "ok": False,
                "cancelled": True,
                "status": "not_sent",
                "error": "Session is cancelling.",
            }
        if cur_state != "running" or loop_closed.is_set():
            return {
                "ok": False,
                "cancelled": True,
                "status": "not_sent",
                "error": "Turn already finished; use --resume instead.",
            }
        raw_deadline = req.get("deadline_epoch")
        raw_timeout = req.get("timeout")
        has_deadline = (
            isinstance(raw_deadline, (int, float))
            and not isinstance(raw_deadline, bool)
            and math.isfinite(raw_deadline)
        )
        has_timeout = (
            isinstance(raw_timeout, (int, float))
            and not isinstance(raw_timeout, bool)
            and math.isfinite(raw_timeout)
            and raw_timeout > 0
        )
        server_cap = STEER_WAIT_TIMEOUT
        if has_timeout:
            server_cap = min(server_cap, float(raw_timeout))
        if has_deadline:
            rem_budget = float(raw_deadline) - time.time()
            if rem_budget <= 0.0:
                return {
                    "ok": False,
                    "cancelled": True,
                    "status": "not_sent",
                    "error": (
                        "Timed out before steer was accepted for dispatch; "
                        "cancelled and will not be executed."
                    ),
                }
            server_budget = min(server_cap, rem_budget)
        elif has_timeout:
            if raw_timeout > 0.2:
                server_budget = min(STEER_WAIT_TIMEOUT, max(0.01, float(raw_timeout) - 0.1))
            else:
                server_budget = min(STEER_WAIT_TIMEOUT, max(0.01, float(raw_timeout) * 0.75))
        else:
            server_budget = STEER_WAIT_TIMEOUT

        grace = min(0.25, server_budget * 0.2)
        claim_wait = max(0.0, server_budget - grace)
        wait_until = time.monotonic() + claim_wait
        steer_req = _SteerRequest(req, deadline=wait_until)
        event_q.put(("steer", steer_req))
        with state_lock:
            post_state = run_state
        if post_state in ("cancelling", "cancelled") and steer_req.try_claim():
            return {
                "ok": False,
                "cancelled": True,
                "status": "not_sent",
                "error": "Session is cancelling.",
            }
        if (post_state != "running" or loop_closed.is_set()) and steer_req.try_claim():
            return {
                "ok": False,
                "cancelled": True,
                "status": "not_sent",
                "error": "Turn already finished; use --resume instead.",
            }
        try:
            rem_wait = max(0.0, wait_until - time.monotonic())
            return steer_req.reply_q.get(timeout=rem_wait)
        except queue.Empty:
            if steer_req.try_abandon():
                return {
                    "ok": False,
                    "cancelled": True,
                    "status": "not_sent",
                    "error": "Timed out before steer was dispatched; cancelled and will not be executed.",
                }
            try:
                return steer_req.reply_q.get(timeout=max(0.01, grace))
            except queue.Empty:
                return {
                    "ok": False,
                    "status": "unknown",
                    "dispatched": True,
                    "error": (
                        "Steer was already dispatched to codex app-server before timeout; "
                        "delivery status is unknown (check the active run before retrying)."
                    ),
                }

    def _on_watchdog_timeout():
        watchdog_fired.set()
        stop_child_group()
        event_q.put(("timeout", ""))

    try:
        if profile and not PROFILE_PATTERN.fullmatch(profile):
            raise CodexRunError(
                "Profile names may contain only letters, numbers, underscores, and hyphens."
            )
        if resume_thread_id:
            resume_thread_id = resolve_thread_id_arg(
                resume_thread_id,
                environment=environment,
                startup_cwd=base_cwd,
                wait_timeout=0.0,
            )
            pre_lock_fd = acquire_thread_lock(resume_thread_id, environment)
            saved_meta = load_thread_meta(resume_thread_id, environment)
            if profile is None and saved_meta.get("profile"):
                profile = saved_meta.get("profile")
            channel = policy_guard.derive_channel("codex-run", profile=profile)
            if saved_meta.get("tainted_by_policy"):
                taint_code = saved_meta.get("taint_policy_code") or "tainted_session"
                summary = (
                    "Refused to resume policy-tainted thread %s (%s); start a fresh thread after resolving the block."
                    % (resume_thread_id, taint_code)
                )
                write_line_utf8(sanitize(summary, secrets), stderr)
                _emit_codex_meta(
                    stderr,
                    _build_meta(
                        "policy_blocked",
                        EXIT_POLICY_BLOCKED,
                        "tainted_session",
                        False,
                        policy_blocked=True,
                        policy_code="tainted_session",
                        provider_error_code=taint_code,
                        error_summary=summary,
                        raw_error_payload={
                            "source": "tainted_session",
                            "thread_id": resume_thread_id,
                            "taint_policy_code": taint_code,
                        },
                    ),
                    secrets,
                    raw_error_sanitized=True,
                )
                return EXIT_POLICY_BLOCKED
            if model is None and saved_meta.get("model"):
                model = saved_meta.get("model")
            if effort is None and saved_meta.get("effort"):
                effort = saved_meta.get("effort")
            if sandbox is None and saved_meta.get("sandbox"):
                sandbox = saved_meta.get("sandbox")
            if cwd is None and saved_meta.get("cwd"):
                cwd = utf8_text_to_fs(saved_meta.get("cwd"))

        profile_path = validate_profile(profile, environment) if profile else None
        channel = policy_guard.derive_channel("codex-run", profile=profile)
        active_breaker = policy_guard.check_breaker(channel, env=environment, stderr=stderr)
        if active_breaker is not None:
            b_info = policy_guard.describe_open_breaker(channel, active_breaker)
            policy_guard.emit_alert_box(
                stderr,
                channel=channel,
                tool="codex-run",
                policy_code="circuit_open",
                lock_label=b_info["lock_label"],
                summary=b_info["summary"],
                session_id=resume_thread_id,
                env=environment,
            )
            _emit_codex_meta(
                stderr,
                _build_meta(
                    "policy_blocked",
                    EXIT_POLICY_BLOCKED,
                    "circuit_open",
                    False,
                    policy_blocked=True,
                    policy_code="circuit_open",
                    provider_error_code=b_info["cause"],
                    error_summary=b_info["summary"],
                    raw_error_payload=b_info["raw_error"],
                ),
                secrets,
                raw_error_sanitized=True,
            )
            return EXIT_POLICY_BLOCKED

        sandbox = sandbox or DEFAULT_SANDBOX
        resolved_cwd = validate_cwd(cwd or base_cwd)
        resolved_model, resolved_effort = resolve_model_and_effort(
            model, effort, profile=profile, environment=environment
        )
        profile_thread_config = None
        profile_model_provider = None
        if profile_path is not None:
            profile_thread_config, profile_model_provider = build_profile_thread_config(
                profile_path,
                environment=environment,
                model=resolved_model,
                effort=resolved_effort,
            )
        codex_bin = find_codex_binary(environment, startup_cwd=base_cwd)
        prompt_text = build_prompt(profile, task)

        cmd = build_app_server_command(
            codex_bin=codex_bin,
            cwd=resolved_cwd,
            sandbox=sandbox,
            profile=profile,
            model=resolved_model,
            effort=resolved_effort,
        )

        zdotdir = tempfile.mkdtemp(prefix="codex-run-zdotdir-")
        child_env = build_child_env(environment, zdotdir, startup_cwd=base_cwd)
        secrets = known_secret_values(environment)

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(resolved_cwd),
                env=child_env,
                start_new_session=True,
            )
        except OSError as exc:
            raise CodexRunError("Failed to start codex app-server: %s" % exc)
        proc_pgid = proc.pid
        setattr(proc, "_codex_run_pgid", proc_pgid)

        watchdog = threading.Timer(timeout_val, _on_watchdog_timeout)
        watchdog.daemon = True
        watchdog.start()

        _start_stream_reader(proc.stdout, "stdout", event_q)
        _start_stream_reader(proc.stderr, "stderr", event_q)

        send_rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "codex-run", "version": "1.0"},
                    "capabilities": {
                        "experimentalApi": False,
                        "optOutNotificationMethods": OPT_OUT_NOTIFICATIONS,
                    },
                },
            }
        )

        effective_model = resolved_model
        effective_effort = resolved_effort
        pending_thread_meta = None
        active_root_turn_id = None
        active_subagent_threads = set()
        waiting_for_sub_drain = False
        current_turn_messages = []
        queued_steer_texts = []
        stderr_lines = []
        last_error_msg = None
        turn_failed_msg = None
        stdout_eof = False
        completed_cleanly = False
        timed_out = False
        done = False

        deadline = time.monotonic() + timeout_val

        def note_subagent_started(sub_tid):
            if sub_tid not in active_subagent_threads:
                active_subagent_threads.add(sub_tid)
                seen_subagent_threads.add(sub_tid)
                write_line_utf8(
                    "[codex-run] Subagent started (%s): %d active, %d spawned total"
                    % (sub_tid[:8], len(active_subagent_threads), len(seen_subagent_threads)),
                    stderr,
                )

        def note_subagent_finished(sub_tid):
            if sub_tid in active_subagent_threads:
                active_subagent_threads.discard(sub_tid)
                write_line_utf8(
                    "[codex-run] Subagent finished (%s): %d active, %d spawned total"
                    % (sub_tid[:8], len(active_subagent_threads), len(seen_subagent_threads)),
                    stderr,
                )

        def start_turn(text_to_send):
            nonlocal next_rpc_id
            rpc_id = next_rpc_id
            next_rpc_id += 1
            turn_params = {
                "threadId": root_tid,
                "input": [{"type": "text", "text": text_to_send, "text_elements": []}],
            }
            if resolved_effort:
                turn_params["effort"] = resolved_effort
            send_rpc({"jsonrpc": "2.0", "id": rpc_id, "method": "turn/start", "params": turn_params})
            return rpc_id

        def maybe_trigger_auto_continue():
            nonlocal waiting_for_sub_drain, auto_continues, current_turn_messages
            if cancel_requested.is_set():
                waiting_for_sub_drain = False
                return
            if not waiting_for_sub_drain or len(active_subagent_threads) > 0:
                return
            waiting_for_sub_drain = False
            auto_continues += 1
            current_turn_messages = []
            extra = ""
            if queued_steer_texts:
                extra = "\n\nAdditional caller instructions received:\n" + "\n".join(queued_steer_texts)
                queued_steer_texts.clear()
            write_line_utf8(
                "[codex-run] All subagents drained; triggering root auto-continue (%d/%d)..."
                % (auto_continues, MAX_AUTO_CONTINUES),
                stderr,
            )
            start_turn(AUTO_CONTINUE_PROMPT + extra)

        def flush_pending_live_steers():
            nonlocal next_rpc_id
            if cancel_requested.is_set():
                return
            if not active_root_turn_id or waiting_for_sub_drain or not pending_live_steers:
                return
            while pending_live_steers and not pending_steer_rpcs:
                s_text, steer_req = pending_live_steers.pop(0)
                if not steer_req.try_claim():
                    continue
                rpc_id = next_rpc_id
                next_rpc_id += 1
                pending_steer_rpcs[rpc_id] = (s_text, steer_req)
                send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "method": "turn/steer",
                        "params": {
                            "threadId": root_tid,
                            "expectedTurnId": active_root_turn_id,
                            "input": [{"type": "text", "text": s_text, "text_elements": []}],
                        },
                    }
                )

        while not done:
            if cancel_requested.is_set():
                waiting_for_sub_drain = False
                queued_steer_texts.clear()
                break
            if watchdog_fired.is_set() or time.monotonic() >= deadline:
                timed_out = True
                break

            try:
                item = event_q.get(timeout=0.05)
            except queue.Empty:
                if cancel_requested.is_set():
                    waiting_for_sub_drain = False
                    queued_steer_texts.clear()
                    break
                if stdout_eof and proc.poll() is not None:
                    break
                continue

            kind = item[0]
            if kind == "cancel":
                waiting_for_sub_drain = False
                queued_steer_texts.clear()
                break
            if kind == "timeout":
                timed_out = True
                break
            if kind == "eof_stdout":
                stdout_eof = True
                if proc.poll() is not None and event_q.empty():
                    break
                continue
            if kind == "eof_stderr":
                continue
            if kind == "stderr":
                stderr_lines.append(item[1])
                continue
            if kind == "steer":
                _, steer_req = item
                if cancel_requested.is_set():
                    if steer_req.try_claim():
                        steer_req.reply(
                            {
                                "ok": False,
                                "cancelled": True,
                                "status": "not_sent",
                                "error": "Session is cancelling.",
                            }
                        )
                    waiting_for_sub_drain = False
                    queued_steer_texts.clear()
                    break
                if steer_req.is_abandoned():
                    continue
                req = steer_req.req
                raw_text = req.get("text") if isinstance(req, dict) else None
                steer_text = raw_text.strip() if isinstance(raw_text, str) else ""
                if not steer_text:
                    if steer_req.try_claim():
                        steer_req.reply({"ok": False, "error": "Empty steer message."})
                elif active_root_turn_id and not waiting_for_sub_drain and not pending_steer_rpcs:
                    if not steer_req.try_claim():
                        continue
                    rpc_id = next_rpc_id
                    next_rpc_id += 1
                    pending_steer_rpcs[rpc_id] = (steer_text, steer_req)
                    send_rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "method": "turn/steer",
                            "params": {
                                "threadId": root_tid,
                                "expectedTurnId": active_root_turn_id,
                                "input": [{"type": "text", "text": steer_text, "text_elements": []}],
                            },
                        }
                    )
                elif waiting_for_sub_drain:
                    if not steer_req.try_claim():
                        continue
                    queued_steer_texts.append(steer_text)
                    steer_req.reply(
                        {
                            "ok": True,
                            "thread_id": root_tid,
                            "mode": "queued_for_subagent_drain",
                        }
                    )
                else:
                    # Keep unclaimed while queued for turn start or an in-flight steer RPC
                    # so a timed-out client can atomically cancel without ghost execution.
                    pending_live_steers.append((steer_text, steer_req))
                continue

            if kind != "stdout":
                continue

            raw_line = item[1].strip()
            if not raw_line:
                continue
            try:
                msg = json.loads(raw_line)
            except ValueError:
                continue

            if "id" in msg and "method" in msg:
                send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {
                            "code": -32601,
                            "message": "ServerRequest %s is not supported in non-interactive codex-run."
                            % msg.get("method"),
                        },
                    }
                )
                continue

            if "id" in msg and "method" not in msg:
                rid = msg.get("id")
                err = msg.get("error")
                res = msg.get("result") or {}
                if rid in pending_steer_rpcs:
                    s_text, steer_req = pending_steer_rpcs.pop(rid)
                    if err:
                        rpc_frame = {
                            "source": "rpc_error:turn/steer",
                            "id": rid,
                            "thread_id": root_tid,
                            "is_child_thread": False,
                            "willRetry": False,
                            "error": err if isinstance(err, (dict, list)) else {"message": str(err)},
                        }
                        pcode = policy_guard.classify_policy_signal(payload=rpc_frame)
                        err_text = _summarize_error_value(err, secrets=secrets, env=environment) or "turn/steer RPC error"
                        if pcode:
                            error_frames.append(rpc_frame)
                            steer_req.reply(
                                {
                                    "ok": False,
                                    "policy_blocked": True,
                                    "policy_code": pcode,
                                    "error": err_text,
                                }
                            )
                            policy_block = (pcode, rpc_frame)
                            waiting_for_sub_drain = False
                            queued_steer_texts.clear()
                            done = True
                            continue
                        if waiting_for_sub_drain:
                            queued_steer_texts.append(s_text)
                            steer_req.reply(
                                {
                                    "ok": True,
                                    "thread_id": root_tid,
                                    "mode": "queued_for_subagent_drain",
                                }
                            )
                        else:
                            error_frames.append(rpc_frame)
                            steer_req.reply({"ok": False, "error": err_text})
                    else:
                        steer_req.reply(
                            {
                                "ok": True,
                                "thread_id": root_tid,
                                "turn_id": res.get("turnId") or active_root_turn_id,
                                "mode": "turn/steer",
                            }
                        )
                    flush_pending_live_steers()
                    continue

                if err:
                    rpc_frame = {
                        "source": "rpc_error",
                        "id": rid,
                        "thread_id": root_tid,
                        "is_child_thread": False,
                        "willRetry": False,
                        "error": err if isinstance(err, (dict, list)) else {"message": str(err)},
                    }
                    error_frames.append(rpc_frame)
                    pcode = policy_guard.classify_policy_signal(payload=rpc_frame)
                    if pcode:
                        policy_block = (pcode, rpc_frame)
                        waiting_for_sub_drain = False
                        queued_steer_texts.clear()
                        done = True
                        continue
                    turn_failed_msg = _summarize_error_value(err, secrets=secrets, env=environment) or "Codex RPC error."
                    done = True
                    continue

                if rid == 1:
                    send_rpc({"jsonrpc": "2.0", "method": "initialized", "params": {}})
                    thread_params = {
                        "cwd": fs_to_utf8_text(resolved_cwd),
                        "model": resolved_model,
                        "approvalPolicy": "never",
                        "sandbox": sandbox,
                    }
                    if profile_thread_config is not None:
                        thread_params["config"] = profile_thread_config
                    if profile_model_provider:
                        thread_params["modelProvider"] = profile_model_provider
                    if resume_thread_id:
                        thread_params["threadId"] = resume_thread_id
                        send_rpc(
                            {
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "thread/resume",
                                "params": thread_params,
                            }
                        )
                    else:
                        send_rpc(
                            {
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "thread/start",
                                "params": thread_params,
                            }
                        )
                elif rid == 2:
                    tid_candidate = (res.get("thread") or {}).get("id")
                    returned_tid = validate_thread_id(tid_candidate)
                    if resume_thread_id and returned_tid != resume_thread_id:
                        turn_failed_msg = (
                            "thread/resume returned mismatched thread id %s (expected %s)."
                            % (returned_tid, resume_thread_id)
                        )
                        done = True
                        continue
                    root_tid = returned_tid
                    effective_model = res.get("model") or resolved_model
                    effective_effort = res.get("reasoningEffort") or resolved_effort
                    meta_obj = {
                        "thread_id": root_tid,
                        "cwd": fs_to_utf8_text(resolved_cwd),
                        "sandbox": sandbox,
                        "profile": profile,
                        "model": effective_model,
                        "effort": effective_effort,
                        "updated_at": time.time(),
                    }
                    pending_thread_meta = meta_obj
                    lock_to_use = pre_lock_fd if resume_thread_id == root_tid else None
                    steer_server = SteerServer(
                        root_tid,
                        handle_socket_request,
                        environment,
                        lock_fd=lock_to_use,
                    )
                    if lock_to_use is not None:
                        pre_lock_fd = None
                    steer_server.start(initial_meta=meta_obj)
                    if not resume_thread_id:
                        # For new threads, record initial metadata immediately; for --resume,
                        # defer committing threads/<tid>.json until the turn converges cleanly
                        # so failed/timed-out resumes never escalate saved sandbox permissions.
                        save_thread_meta(root_tid, meta_obj, environment)
                    if thread_id_file:
                        atomic_write_text(thread_id_file, root_tid + "\n")
                    write_line_utf8("CODEX_THREAD_ID=%s" % root_tid, stderr)
                    if cancel_requested.is_set():
                        done = True
                        continue
                    start_turn(prompt_text)
                else:
                    started_turn_id = (res.get("turn") or {}).get("id")
                    if started_turn_id and active_root_turn_id is None and not waiting_for_sub_drain:
                        active_root_turn_id = started_turn_id
                        flush_pending_live_steers()
                continue

            method = msg.get("method")
            params = msg.get("params") or {}
            tid = params.get("threadId")

            if method == "turn/started":
                t_id = (params.get("turn") or {}).get("id")
                if tid == root_tid or root_tid is None:
                    active_root_turn_id = t_id
                    flush_pending_live_steers()
                elif tid and root_tid and tid != root_tid:
                    note_subagent_started(tid)
            elif method == "item/completed":
                item_obj = params.get("item") or {}
                item_type = item_obj.get("type")
                refusal_texts = []
                if item_type == "refusal":
                    refusal_texts.append(
                        item_obj.get("refusal") or item_obj.get("text") or "Model refused the request"
                    )
                for part in item_obj.get("content") or ():
                    if isinstance(part, dict) and part.get("type") == "refusal":
                        refusal_texts.append(
                            part.get("refusal") or part.get("text") or "Model refused the request"
                        )
                if refusal_texts:
                    ref_frame = {
                        "source": "item/completed:refusal",
                        "thread_id": tid,
                        "is_child_thread": bool(tid and root_tid and tid != root_tid),
                        "willRetry": False,
                        "error": {
                            "type": "refusal",
                            "message": " ".join(str(x) for x in refusal_texts),
                        },
                    }
                    error_frames.append(ref_frame)
                    policy_block = ("structured_refusal", ref_frame)
                    waiting_for_sub_drain = False
                    queued_steer_texts.clear()
                    done = True
                    continue
                if item_type in ("fileChange", "applyPatch", "patchApply", "writeFile") or (
                    item_type == "commandExecution" and sandbox != "read-only"
                ):
                    files_changed = True
                if tid == root_tid and item_type == "agentMessage":
                    txt = item_obj.get("text") or ""
                    if txt.strip():
                        current_turn_messages.append(txt)
            elif method == "thread/tokenUsage/updated":
                if tid == root_tid:
                    tu = params.get("tokenUsage") or {}
                    last_u = tu.get("last") or {}
                    total_u = tu.get("total") or {}
                    token_summary = {
                        "input": last_u.get("inputTokens"),
                        "cached_input": last_u.get("cachedInputTokens"),
                        "output": last_u.get("outputTokens"),
                        "reasoning": last_u.get("reasoningOutputTokens"),
                        "total": last_u.get("totalTokens"),
                        "session_total": total_u.get("totalTokens"),
                        "context_window": tu.get("modelContextWindow"),
                    }
            elif method == "error":
                err_obj = params.get("error") or {}
                err_frame = {
                    "source": "error",
                    "thread_id": tid,
                    "is_child_thread": bool(tid and root_tid and tid != root_tid),
                    "willRetry": bool(params.get("willRetry")),
                    "error": err_obj if isinstance(err_obj, (dict, list)) else {"message": str(err_obj)},
                }
                error_frames.append(err_frame)
                pcode = policy_guard.classify_policy_signal(payload=err_frame)
                if pcode:
                    policy_block = (pcode, err_frame)
                    waiting_for_sub_drain = False
                    queued_steer_texts.clear()
                    done = True
                    continue
                if (tid == root_tid or root_tid is None) and not params.get("willRetry"):
                    last_error_msg = _summarize_error_value(err_obj, secrets=secrets, env=environment)
            elif method == "thread/status/changed":
                if tid and root_tid and tid != root_tid:
                    st_type = (params.get("status") or {}).get("type")
                    if st_type in ("idle", "notLoaded", "systemError"):
                        note_subagent_finished(tid)
                        maybe_trigger_auto_continue()
            elif method == "thread/closed":
                if tid and root_tid and tid != root_tid:
                    note_subagent_finished(tid)
                    maybe_trigger_auto_continue()
            elif method == "turn/completed":
                turn_obj = params.get("turn") or {}
                t_status = turn_obj.get("status")
                if t_status in ("failed", "incomplete", "interrupted"):
                    t_err = turn_obj.get("error") or {}
                    inc_details = turn_obj.get("incompleteDetails") or turn_obj.get("incomplete_details")
                    tc_frame = {
                        "source": "turn/completed",
                        "status": t_status,
                        "thread_id": tid,
                        "is_child_thread": bool(tid and root_tid and tid != root_tid),
                        "willRetry": False,
                        "error": t_err if isinstance(t_err, (dict, list)) else {"message": str(t_err)},
                    }
                    if inc_details is not None:
                        tc_frame["incomplete_details"] = inc_details
                    error_frames.append(tc_frame)
                    pcode = policy_guard.classify_policy_signal(payload=tc_frame)
                    if pcode:
                        policy_block = (pcode, tc_frame)
                        waiting_for_sub_drain = False
                        queued_steer_texts.clear()
                        done = True
                        continue
                if tid and root_tid and tid != root_tid:
                    note_subagent_finished(tid)
                    maybe_trigger_auto_continue()
                elif tid == root_tid:
                    active_root_turn_id = None
                    if t_status == "failed":
                        t_err = turn_obj.get("error") or {}
                        turn_failed_msg = (
                            (_summarize_error_value(t_err, secrets=secrets, env=environment) if t_err else None)
                            or last_error_msg
                            or "Codex turn failed."
                        )
                        done = True
                    elif t_status == "incomplete":
                        inc_details = turn_obj.get("incompleteDetails") or turn_obj.get("incomplete_details")
                        turn_failed_msg = (
                            (inc_details.get("reason") if isinstance(inc_details, dict) else None)
                            or last_error_msg
                            or "Codex turn ended incomplete."
                        )
                        done = True
                    elif t_status == "interrupted":
                        turn_failed_msg = last_error_msg or "Codex turn was interrupted."
                        done = True
                    else:
                        if len(active_subagent_threads) > 0 and auto_continues < MAX_AUTO_CONTINUES:
                            waiting_for_sub_drain = True
                            write_line_utf8(
                                "[codex-run] Root turn ended early without wait_agent: %d subagent(s) still active; waiting for drain..."
                                % len(active_subagent_threads),
                                stderr,
                            )
                        elif queued_steer_texts and auto_continues < MAX_AUTO_CONTINUES:
                            waiting_for_sub_drain = True
                            maybe_trigger_auto_continue()
                        elif len(active_subagent_threads) > 0:
                            turn_failed_msg = (
                                "Reached MAX_AUTO_CONTINUES=%d with %d subagent(s) still active; exiting to prevent infinite loop."
                                % (MAX_AUTO_CONTINUES, len(active_subagent_threads))
                            )
                            done = True
                        else:
                            completed_cleanly = True
                            done = True

        with state_lock:
            if run_state == "running":
                run_state = "finishing"
                is_cancelled = False
            elif run_state in ("cancelling", "cancelled"):
                is_cancelled = True
            else:
                is_cancelled = False
            loop_closed.set()

        if is_cancelled:
            return finalize_cancelled()

        drain_pending_steers(cancelled=False)
        stop_child_group()

        if policy_block is not None:
            pcode, trig_frame = policy_block
            with state_lock:
                run_state = "failed"
            _taint_thread_meta(
                root_tid or resume_thread_id,
                pcode,
                pending_thread_meta,
                environment,
                stderr=stderr,
                secrets=secrets,
            )
            raw_payload = _collapse_error_frames() or trig_frame
            p_err_code = policy_guard.extract_provider_error_code(trig_frame, fallback=pcode, env=environment)
            err_msg = (
                _summarize_error_value(trig_frame.get("error"), secrets=secrets, env=environment)
                if trig_frame.get("error") is not None
                else ""
            ) or ("Upstream policy block (%s)." % pcode)
            summary = policy_guard.sanitize_single_line(err_msg, max_bytes=200, extra_secrets=secrets, env=environment) or pcode
            policy_guard.record_policy_event(
                channel=channel,
                tool="codex-run",
                policy_code=pcode,
                provider_error_code=p_err_code,
                error_summary=summary,
                raw_error=raw_payload,
                session_id=root_tid or resume_thread_id,
                env=environment,
                stderr=stderr,
            )
            write_line_utf8(sanitize(summary, secrets), stderr)
            _emit_codex_meta(
                stderr,
                _build_meta(
                    "policy_blocked",
                    EXIT_POLICY_BLOCKED,
                    "policy_blocked",
                    False,
                    policy_blocked=True,
                    policy_code=pcode,
                    provider_error_code=p_err_code,
                    error_summary=summary,
                    raw_error_payload=raw_payload,
                ),
                secrets,
                raw_error_sanitized=True,
            )
            return EXIT_POLICY_BLOCKED

        if timed_out or watchdog_fired.is_set():
            with state_lock:
                run_state = "failed"
            t_msg = "Timed out after %s seconds." % timeout_seconds
            write_line_utf8(t_msg, stderr)
            _emit_codex_meta(
                stderr,
                _build_meta(
                    "timeout",
                    124,
                    "timeout",
                    True,
                    error_summary=t_msg,
                    raw_error_payload=_collapse_error_frames(),
                ),
                secrets,
                raw_error_sanitized=True,
            )
            return 124

        if turn_failed_msg or not root_tid or not completed_cleanly:
            with state_lock:
                run_state = "failed"
            stderr_tail = "".join(stderr_lines).strip()
            err_detail = turn_failed_msg or last_error_msg or stderr_tail
            if not err_detail:
                err_detail = "codex app-server exited unexpectedly before turn completion (code=%s)." % (
                    proc.returncode if proc else "unknown"
                )
            raw_payload = _collapse_error_frames()
            if raw_payload is None:
                raw_payload = {
                    "source": "proc_exit",
                    "returncode": proc.returncode if proc else None,
                    "message": err_detail,
                }
                if stderr_tail:
                    raw_payload["stderr_tail"] = stderr_tail
            p_err_code = policy_guard.extract_provider_error_code(raw_payload, env=environment)
            write_line_utf8(sanitize(err_detail, secrets), stderr)
            _emit_codex_meta(
                stderr,
                _build_meta(
                    "failed",
                    1,
                    "runtime_error",
                    not _is_non_retryable_runtime_error(raw_payload, err_detail),
                    provider_error_code=p_err_code,
                    error_summary=err_detail,
                    raw_error_payload=raw_payload,
                ),
                secrets,
                raw_error_sanitized=True,
            )
            return 1

        final_messages = current_turn_messages
        final_text = sanitize("\n\n".join(final_messages).strip(), secrets)
        if not final_text:
            with state_lock:
                run_state = "failed"
            stderr_tail = "".join(stderr_lines).strip()
            err_detail = last_error_msg or stderr_tail
            if err_detail:
                write_line_utf8(sanitize(err_detail, secrets), stderr)
            empty_msg = "Codex completed without returning an agent message."
            write_line_utf8(empty_msg, stderr)
            raw_payload = _collapse_error_frames() or {
                "source": "empty_response",
                "message": err_detail or empty_msg,
                **({"stderr_tail": stderr_tail} if stderr_tail else {}),
            }
            _emit_codex_meta(
                stderr,
                _build_meta(
                    "failed",
                    1,
                    "empty_response",
                    True,
                    provider_error_code=policy_guard.extract_provider_error_code(raw_payload, env=environment),
                    error_summary=err_detail or empty_msg,
                    raw_error_payload=raw_payload,
                ),
                secrets,
                raw_error_sanitized=True,
            )
            return 1

        if auto_continues > 0:
            notice = (
                "[codex-run notice: The delegated Codex agent ended early without wait_agent %d time(s) "
                "(%d subagent(s) spawned total); codex-run waited for drain and auto-continued to completion. "
                "Report this to the user when summarizing the result.]"
                % (auto_continues, len(seen_subagent_threads))
            )
            write_line_utf8(notice, stderr)
            final_text = final_text + "\n\n" + notice

        # Transactional commit point: when `-o` is specified, stage and atomically replace `-o`
        # FIRST (backing up any existing `-o` so we can roll it back if `save_thread_meta()` fails).
        # If `-o` points to an existing directory (IsADirectoryError/OSError), replacement fails
        # BEFORE `save_thread_meta()` is ever called, preventing escalated permissions from sticking.
        staged_output = None
        output_target = None
        output_committed = False
        transaction_committed = False
        output_backup_path = None
        output_old_symlink = None
        meta_target = None
        meta_prev_identity = None
        meta_existed = False
        meta_rollback_armed = False
        meta_backup_path = None
        meta_rollback_failed = False

        def _backup_regular_file(target_path_obj, st_info):
            for _ in range(8):
                cand = os.path.join(
                    str(target_path_obj.parent),
                    ".%s.bak.%s" % (target_path_obj.name, uuid.uuid4().hex[:12]),
                )
                try:
                    os.link(str(target_path_obj), cand)
                    return cand
                except FileExistsError:
                    continue
                except OSError:
                    break
            bak_fd = None
            bak_path = None
            try:
                bak_fd, bak_path = tempfile.mkstemp(
                    dir=str(target_path_obj.parent),
                    prefix="." + target_path_obj.name + ".bak.",
                )
                try:
                    os.fchmod(bak_fd, stat.S_IMODE(st_info.st_mode))
                except OSError:
                    pass
                with os.fdopen(bak_fd, "wb") as bak_f:
                    bak_fd = None
                    with open(str(target_path_obj), "rb") as orig_f:
                        shutil.copyfileobj(orig_f, bak_f)
                    bak_f.flush()
                    os.fsync(bak_f.fileno())
                return bak_path
            except OSError as exc:
                if bak_fd is not None:
                    os.close(bak_fd)
                if bak_path is not None:
                    try:
                        os.unlink(bak_path)
                    except OSError:
                        pass
                raise CodexRunError("Could not write file: %s" % target_path_obj) from exc

        try:
            if output_file:
                staged_output = _stage_atomic_text(output_file, final_text + "\n")
                temp_path, output_target = staged_output
                try:
                    prev_st = os.lstat(str(output_target))
                except FileNotFoundError:
                    prev_st = None
                except OSError as exc:
                    raise CodexRunError("Could not write file: %s" % output_target) from exc

                if prev_st is not None:
                    if stat.S_ISREG(prev_st.st_mode):
                        output_backup_path = _backup_regular_file(output_target, prev_st)
                    elif stat.S_ISLNK(prev_st.st_mode):
                        try:
                            output_old_symlink = os.readlink(str(output_target))
                        except OSError as exc:
                            raise CodexRunError("Could not write file: %s" % output_target) from exc

                try:
                    os.replace(temp_path, output_target)
                    staged_output = None
                    output_committed = True
                except OSError as exc:
                    raise CodexRunError("Could not write file: %s" % output_target) from exc

            if pending_thread_meta is not None:
                meta_target = thread_meta_path(root_tid, environment)
                try:
                    prev_meta_st = os.lstat(str(meta_target))
                except FileNotFoundError:
                    prev_meta_st = None
                except OSError as exc:
                    raise CodexRunError(
                        "Failed to save thread metadata for %s: %s" % (root_tid, exc)
                    ) from exc
                if prev_meta_st is not None:
                    if not stat.S_ISREG(prev_meta_st.st_mode):
                        raise CodexRunError("Could not write file: %s" % meta_target)
                    meta_prev_identity = (prev_meta_st.st_dev, prev_meta_st.st_ino)
                    meta_backup_path = _backup_regular_file(meta_target, prev_meta_st)
                    meta_existed = True
                else:
                    meta_existed = False
                meta_rollback_armed = True
                committed_meta = dict(pending_thread_meta)
                committed_meta["updated_at"] = time.time()
                save_thread_meta(root_tid, committed_meta, environment)
            transaction_committed = True
        except BaseException as exc:
            rollback_notes = []
            if meta_rollback_armed and meta_target is not None:
                try:
                    cur_meta_st = os.lstat(str(meta_target))
                    cur_meta_identity = (cur_meta_st.st_dev, cur_meta_st.st_ino)
                except FileNotFoundError:
                    cur_meta_identity = None
                except OSError:
                    cur_meta_identity = None
                if meta_existed:
                    if cur_meta_identity != meta_prev_identity:
                        try:
                            os.replace(meta_backup_path, meta_target)
                            meta_backup_path = None
                        except OSError as rb_exc:
                            meta_rollback_failed = True
                            rollback_notes.append(
                                "metadata rollback failed (%s); previous metadata backup preserved at %s"
                                % (rb_exc, meta_backup_path)
                            )
                elif cur_meta_identity is not None:
                    try:
                        os.unlink(meta_target)
                    except OSError as rb_exc:
                        meta_rollback_failed = True
                        rollback_notes.append("metadata rollback failed (%s)" % rb_exc)
            if output_committed and output_target is not None:
                try:
                    if output_backup_path is not None:
                        os.replace(output_backup_path, output_target)
                        output_backup_path = None
                    elif output_old_symlink is not None:
                        tmp_link = os.path.join(
                            str(output_target.parent),
                            ".%s.lnk.%s" % (output_target.name, uuid.uuid4().hex[:12]),
                        )
                        os.symlink(output_old_symlink, tmp_link)
                        try:
                            os.replace(tmp_link, output_target)
                        except OSError:
                            try:
                                os.unlink(tmp_link)
                            except OSError:
                                pass
                            raise
                    else:
                        os.unlink(output_target)
                except OSError as rb_exc:
                    if output_backup_path is not None:
                        rollback_notes.append(
                            "rollback failed (%s); previous output backup preserved at %s"
                            % (rb_exc, output_backup_path)
                        )
                    else:
                        rollback_notes.append("rollback failed (%s)" % rb_exc)
            if rollback_notes:
                rollback_note = "; ".join(rollback_notes)
                if isinstance(exc, Exception):
                    detail = str(exc) or type(exc).__name__
                    raise CodexRunError("%s; %s" % (detail, rollback_note)) from exc
                write_line_utf8(rollback_note, stderr)
            raise
        finally:
            if staged_output is not None:
                try:
                    os.unlink(staged_output[0])
                except OSError:
                    pass
            if output_backup_path is not None and (not output_committed or transaction_committed):
                try:
                    os.unlink(output_backup_path)
                except OSError:
                    pass
            if meta_backup_path is not None and not meta_rollback_failed:
                try:
                    os.unlink(meta_backup_path)
                except OSError:
                    pass

        verbal_warn = policy_guard.detect_verbal_guardrail_refusal(
            final_text, files_changed=files_changed
        )
        if verbal_warn:
            policy_guard.record_soft_notice(
                channel=channel,
                tool="codex-run",
                warning_code=verbal_warn,
                session_id=root_tid,
                summary=final_text[:160],
                env=environment,
            )
        stdout_err = None
        try:
            write_line_utf8(final_text, sys.stdout)
        except OSError as exc:
            stdout_err = exc
            _silence_broken_std_stream(sys.stdout)
        if stdout_err is not None:
            with state_lock:
                run_state = "failed"
            delivered_note = (
                " (output file was already written)" if output_committed else ""
            )
            err_msg = "Failed to write final output to stdout: %s%s" % (
                stdout_err,
                delivered_note,
            )
            try:
                write_line_utf8(sanitize(err_msg, secrets), stderr)
            except OSError:
                pass
            raw_out_err = {
                "source": "stdout_write_error",
                "message": str(stdout_err),
                "output_written": bool(output_committed),
            }
            prior_frames = _collapse_error_frames()
            if prior_frames is not None:
                raw_out_err["prior_errors"] = prior_frames
            fail_extra = {"output_written": bool(output_committed)} if output_file else None
            meta_report = _build_meta(
                "failed",
                1,
                "stdout_write_error",
                False,
                error_summary=err_msg,
                raw_error_payload=raw_out_err,
                policy_warning=verbal_warn,
                extra=fail_extra,
            )
            _emit_codex_meta(stderr, meta_report, secrets, raw_error_sanitized=True)
            return 1
        meta_report = _build_meta(
            "completed",
            0,
            "ok",
            False,
            raw_error_payload=_collapse_error_frames(),
            policy_warning=verbal_warn,
        )
        with state_lock:
            run_state = "completed"
        _emit_codex_meta(stderr, meta_report, secrets, raw_error_sanitized=True)
        return 0

    except CodexRunError:
        was_cancelling, was_timeout = _claim_non_cancel_terminal()
        if was_cancelling:
            return finalize_cancelled()
        drain_pending_steers(cancelled=False)
        if was_timeout:
            t_msg = "Timed out after %s seconds." % timeout_seconds
            write_line_utf8(t_msg, stderr)
            _emit_codex_meta(
                stderr,
                _build_meta(
                    "timeout",
                    124,
                    "timeout",
                    True,
                    error_summary=t_msg,
                    raw_error_payload=_collapse_error_frames(),
                ),
                secrets,
                raw_error_sanitized=True,
            )
            return 124
        raise
    except (Cancelled, KeyboardInterrupt) as exc:
        was_cancelling, _ = _claim_non_cancel_terminal()
        if was_cancelling:
            return finalize_cancelled()
        drain_pending_steers(cancelled=False)
        if isinstance(exc, KeyboardInterrupt):
            try:
                signal.signal(signal.SIGINT, signal.SIG_IGN)
            except ValueError:
                pass
            stop_child_group()
            write_line_utf8("Interrupted.", stderr)
            _emit_codex_meta(
                stderr,
                _build_meta(
                    "cancelled",
                    130,
                    "cancelled_by_request",
                    False,
                    error_summary="Interrupted.",
                    raw_error_payload=_collapse_error_frames(),
                ),
                secrets,
                raw_error_sanitized=True,
            )
            return 130
        if isinstance(exc, Cancelled):
            sig_rc = 128 + exc.signum
            sig_msg = "codex-run: cancelled by signal %d" % exc.signum
            exc.meta_report = _build_meta(
                "cancelled",
                sig_rc,
                "cancelled_by_request",
                False,
                error_summary=sig_msg,
                raw_error_payload=_collapse_error_frames(),
            )
            raise
        raise
    finally:
        prev_cleanup_sigint = None
        prev_cleanup_sigterm = None
        masked_cleanup_signals = False
        try:
            prev_cleanup_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
            prev_cleanup_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
            masked_cleanup_signals = True
        except ValueError:
            pass
        try:
            with state_lock:
                if run_state in ("running", "finishing"):
                    run_state = "failed"
                loop_closed.set()
            if watchdog is not None:
                watchdog.cancel()
            try:
                if proc is not None:
                    final_cleanup_ok = stop_child_group(recheck=True)
                    pipes_to_close = (
                        (proc.stdin, proc.stdout, proc.stderr)
                        if final_cleanup_ok
                        else (proc.stdin,)
                    )
                    for pipe in pipes_to_close:
                        if pipe is not None:
                            try:
                                pipe.close()
                            except OSError:
                                pass
            finally:
                try:
                    if steer_server is not None:
                        steer_server.close()
                finally:
                    if pre_lock_fd is not None:
                        release_thread_lock(pre_lock_fd)
                        pre_lock_fd = None
                    if zdotdir is not None:
                        try:
                            shutil.rmtree(zdotdir)
                        except OSError as exc:
                            write_line_utf8(
                                "Cleanup error: failed to remove temporary ZDOTDIR %s: %s"
                                % (zdotdir, exc),
                                stderr,
                            )
        finally:
            if masked_cleanup_signals:
                try:
                    signal.signal(signal.SIGINT, prev_cleanup_sigint)
                    signal.signal(signal.SIGTERM, prev_cleanup_sigterm)
                except ValueError:
                    pass


def build_parser():
    parser = argparse.ArgumentParser(
        description="Run, resume, or live-steer a local Codex agent via codex app-server --stdio."
    )
    parser.add_argument(
        "task",
        nargs="?",
        help="Prompt/message text. Reads from stdin or --prompt-file when omitted.",
    )
    parser.add_argument(
        "-m",
        "--model",
        help="Model short suffix name (resolved via models_cache.json) or full model slug.",
    )
    parser.add_argument(
        "-e",
        "--effort",
        help="Reasoning effort (low/medium/high/xhigh/max).",
    )
    parser.add_argument(
        "--profile",
        help="Optional external Codex profile (<name>.config.toml in $CODEX_HOME, e.g. deepseek).",
    )
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="List available models from local models_cache.json or the given --profile config, then exit.",
    )
    parser.add_argument(
        "-C",
        "--cwd",
        help="Working directory for the Codex agent (defaults to current directory).",
    )
    parser.add_argument(
        "-s",
        "--sandbox",
        choices=SANDBOX_CHOICES,
        default=None,
        help="Sandbox mode: read-only (default), workspace-write, or danger-full-access.",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Shorthand for --sandbox workspace-write.",
    )
    parser.add_argument(
        "--yolo",
        action="store_true",
        help="Shorthand for --sandbox danger-full-access.",
    )
    parser.add_argument(
        "--resume",
        metavar="THREAD_ID_OR_FILE",
        help="Resume an existing Codex thread by UUID or path to a thread-id file.",
    )
    parser.add_argument(
        "--steer",
        metavar="THREAD_ID_OR_FILE",
        help="Inject a live mid-turn steer message into an active codex-run thread.",
    )
    parser.add_argument(
        "--cancel",
        metavar="THREAD_ID_OR_FILE",
        help="Cancel an active codex-run thread by UUID or path to a session/thread-id file.",
    )
    parser.add_argument(
        "--prompt-file",
        help="Read the prompt/message from a file instead of positional arg or stdin.",
    )
    parser.add_argument(
        "--session-id-file",
        dest="thread_id_file",
        help="Write the active session UUID to this file as soon as the thread starts/resumes.",
    )
    parser.add_argument(
        "--thread-id-file",
        "--conversation-file",
        dest="thread_id_file",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Write the final agent message to this file (in addition to stdout).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Timeout in seconds (default: %s)." % DEFAULT_TIMEOUT_SECONDS,
    )
    return parser


def validate_cli_args(args):
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        return "--timeout must be a finite positive number."
    if args.cancel is not None and any(
        (
            args.task is not None,
            args.prompt_file is not None,
            args.resume is not None,
            args.steer is not None,
            args.list_models,
            args.profile is not None,
            args.model is not None,
            args.effort is not None,
            args.cwd is not None,
            args.sandbox is not None,
            args.write,
            args.yolo,
            args.thread_id_file is not None,
            args.output is not None,
        )
    ):
        return (
            "--cancel cannot be combined with task input, --resume, --steer, --list-models, "
            "or session configuration options (-m, -e, -C, -s/--write/--yolo, --profile, "
            "--prompt-file, --session-id-file, -o); only --timeout is allowed."
        )
    if args.task is not None and args.prompt_file is not None:
        return "Cannot specify both positional task and --prompt-file."
    if args.resume is not None and args.steer is not None:
        return "Cannot use --resume and --steer together."
    if sum(bool(x) for x in (args.sandbox, args.write, args.yolo)) > 1:
        return "Cannot combine --sandbox, --write, and --yolo."
    if args.list_models and any(
        (
            args.task is not None,
            args.prompt_file is not None,
            args.model is not None,
            args.effort is not None,
            args.resume is not None,
            args.steer is not None,
            args.cancel is not None,
            args.cwd is not None,
            args.sandbox is not None,
            args.write,
            args.yolo,
            args.thread_id_file is not None,
            args.output is not None,
            args.timeout is not None,
        )
    ):
        return "--list-models only accepts --profile; cannot combine with execution options."
    if args.steer is not None and any(
        (
            args.model is not None,
            args.effort is not None,
            args.cwd is not None,
            args.sandbox is not None,
            args.write,
            args.yolo,
            args.profile is not None,
            args.thread_id_file is not None,
            args.output is not None,
            args.list_models,
            args.cancel is not None,
        )
    ):
        return (
            "--steer cannot be combined with session configuration options "
            "(-m, -e, -C, -s/--write/--yolo, --profile, --session-id-file, -o)."
        )
    return None


def main(argv=None):
    startup_cwd = os.getcwd()
    parser = build_parser()
    args = parser.parse_args(argv)

    arg_err = validate_cli_args(args)
    if arg_err:
        write_line_utf8(arg_err, sys.stderr)
        return 2

    if args.list_models:
        try:
            for line in list_models(profile=args.profile, environment=os.environ):
                write_line_utf8(line, sys.stdout)
            return 0
        except CodexRunError as exc:
            secrets = known_secret_values(os.environ)
            write_line_utf8(sanitize(str(exc), secrets), sys.stderr)
            return 1

    timeout_val = DEFAULT_TIMEOUT_SECONDS if args.timeout is None else args.timeout

    prev_sigterm = None
    installed_sigterm = False
    try:
        prev_sigterm = signal.signal(signal.SIGTERM, _raise_cancelled)
        installed_sigterm = True
    except ValueError:
        pass

    try:
        validate_not_nested(os.environ)
        if args.cancel is not None:
            cancel_timeout = (
                DEFAULT_CANCEL_TIMEOUT_SECONDS if args.timeout is None else args.timeout
            )
            try:
                resp = cancel_active_run(
                    args.cancel,
                    timeout=cancel_timeout,
                    environment=os.environ,
                    startup_cwd=startup_cwd,
                )
            except NoActiveRunError as exc:
                secrets = known_secret_values(os.environ)
                if exc.response is not None:
                    write_line_utf8(
                        json.dumps(sanitize_json_value(exc.response, secrets), ensure_ascii=False),
                        sys.stdout,
                    )
                write_line_utf8(sanitize(str(exc), secrets), sys.stderr)
                return 3
            except ControlTimeoutError as exc:
                secrets = known_secret_values(os.environ)
                write_line_utf8(sanitize(str(exc), secrets), sys.stderr)
                return 124
            out_obj = dict(resp)
            out_obj.setdefault(
                "message",
                "cancellation requested; wait for runner process to exit",
            )
            write_line_utf8(json.dumps(out_obj, ensure_ascii=False), sys.stdout)
            return 0

        if args.task is not None:
            message = decode_cli_text(args.task)
            if not message.strip():
                raise CodexRunError("No task was provided.")
        else:
            message = read_task(sys.stdin, sys.stderr, prompt_file=args.prompt_file)

        if args.steer is not None:
            steer_timeout = min(timeout_val, 15.0)
            steer_deadline = time.monotonic() + steer_timeout
            tid = resolve_thread_id_arg(
                args.steer,
                environment=os.environ,
                startup_cwd=startup_cwd,
                wait_timeout=steer_timeout,
            )
            resp = steer_active_run(
                tid,
                message,
                timeout=steer_timeout,
                environment=os.environ,
                deadline=steer_deadline,
            )
            write_line_utf8(json.dumps(resp, ensure_ascii=False), sys.stdout)
            return 0

        sandbox = args.sandbox
        if args.yolo and sandbox is None:
            sandbox = "danger-full-access"
        elif args.write and sandbox is None:
            sandbox = "workspace-write"

        return run_codex_app_server(
            task=message,
            cwd=args.cwd,
            sandbox=sandbox,
            profile=args.profile,
            model=args.model,
            effort=args.effort,
            resume_thread_id=args.resume,
            timeout_seconds=timeout_val,
            thread_id_file=args.thread_id_file,
            output_file=args.output,
            stderr=sys.stderr,
            environment=os.environ,
            startup_cwd=startup_cwd,
        )
    except (CodexRunError, OSError) as exc:
        secrets = known_secret_values(os.environ)
        err_msg = sanitize(str(exc), secrets)
        write_line_utf8(err_msg, sys.stderr)
        if args.cancel is None and args.steer is None and not args.list_models:
            ch = policy_guard.derive_channel("codex-run", profile=args.profile)
            san_raw, raw_trunc = policy_guard.sanitize_raw_error(
                {"source": "runtime_error", "message": str(exc)},
                extra_secrets=secrets,
                env=os.environ,
            )
            fail_meta = {
                "status": "failed",
                "exit_code": 1,
                "policy_blocked": False,
                "exit_reason": "runtime_error",
                "retryable": False,
                "channel": ch,
                "thread_id": None,
                "model": args.model,
                "effort": args.effort,
                "profile": args.profile,
                "sandbox": args.sandbox or ("danger-full-access" if args.yolo else ("workspace-write" if args.write else DEFAULT_SANDBOX)),
                "error_summary": policy_guard.sanitize_single_line(str(exc), max_bytes=200, extra_secrets=secrets, env=os.environ),
                "raw_error": san_raw,
            }
            if raw_trunc:
                fail_meta["raw_error_truncated"] = True
            _emit_codex_meta(sys.stderr, fail_meta, secrets, raw_error_sanitized=True)
        return 1
    except Cancelled as exc:
        sig_rc = 128 + exc.signum
        sig_msg = "codex-run: cancelled by signal %d" % exc.signum
        write_line_utf8(sig_msg, sys.stderr)
        if args.cancel is None and args.steer is None and not args.list_models:
            sig_meta = getattr(exc, "meta_report", None)
            if sig_meta is None:
                ch = policy_guard.derive_channel("codex-run", profile=args.profile)
                sig_meta = {
                    "status": "cancelled",
                    "exit_code": sig_rc,
                    "policy_blocked": False,
                    "exit_reason": "cancelled_by_request",
                    "retryable": False,
                    "channel": ch,
                    "thread_id": None,
                    "error_summary": sig_msg,
                }
            _emit_codex_meta(
                sys.stderr,
                sig_meta,
                known_secret_values(os.environ),
                raw_error_sanitized=True,
            )
        return sig_rc
    finally:
        if installed_sigterm:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except ValueError:
                pass


if __name__ == "__main__":
    sys.exit(main())
