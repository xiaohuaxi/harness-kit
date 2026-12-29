#!/usr/bin/env python3
"""Core runtime for claude-run: protocol state machine, sandbox/env isolation,
workspace snapshots, concurrency locks, SteerServer, and process-group control.

Strictly Python 3.8+ standard library only.
"""

import base64, codecs, errno, hashlib, ipaddress, json, math, os, queue, re, select, shutil, signal, socket, stat, subprocess, sys, tempfile, threading, time, uuid
from collections import deque
from contextlib import contextmanager, suppress
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from _vendor.py_zerokit import atomic_io as pyzk_atomic_io
from _vendor.py_zerokit import file_lock as pyzk_file_lock

# ---------------------------------------------------------------- constants

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_NO_ACTIVE = 0, 1, 2, 3
EXIT_TIMEOUT, EXIT_SIGINT, EXIT_SIGTERM = 124, 130, 143

ACTIVE_MARKERS = ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE")
CLAUDE_ACTIVE_MARKER = "CLAUDE_RUN_ACTIVE"
SANDBOX_CHOICES, DEFAULT_SANDBOX = ("read-only", "workspace-write", "danger-full-access"), "read-only"
SANDBOX_RANK = {"read-only": 0, "workspace-write": 1, "danger-full-access": 2}
SANDBOX_PERMISSION_MODE = {"read-only": "dontAsk", "workspace-write": "acceptEdits", "danger-full-access": "bypassPermissions"}
EFFORT_CHOICES, DEFAULT_EFFORT = ("low", "medium", "high", "xhigh", "max"), "medium"
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_PORT_SUFFIX_RE = re.compile(r"^[1-9][0-9]{0,4}\Z")

DEFAULT_TIMEOUT_SECONDS, LIST_MODELS_DEFAULT_TIMEOUT = 3600.0, 45.0
HANDSHAKE_TIMEOUT_CAP, INTERRUPT_ACK_TIMEOUT = 30.0, 10.0
STEER_IO_TIMEOUT, STEER_CLIENT_MAX_TIMEOUT, CANCEL_CLIENT_DEFAULT_TIMEOUT = 5.0, 15.0, 15.0
SID_FILE_WAIT_CAP, SID_FILE_POLL_INTERVAL = 3.0, 0.1
READONLY_CANCEL_SNAPSHOT_TIMEOUT = 15.0
EOF_LEADER_WAIT_SECONDS, STOP_SIGTERM_GRACE, STOP_SIGKILL_GRACE = 5.0, 3.0, 3.0
STDERR_FAIL_WRITE_TIMEOUT = 2.0

MAX_SNAPSHOT_ENTRIES, MAX_INFLIGHT_STEERS = 300000, 32
MAX_STEER_MESSAGE_BYTES, SOCKET_PATH_MAX_BYTES = 1024 * 1024, 95
STDERR_RING_MAX_BYTES, STDERR_RING_MAX_LINES, STDIN_QUEUE_MAXSIZE = 64 * 1024, 500, 128

READ_ONLY_DISALLOWED_TOOLS = ("Edit", "Write", "NotebookEdit", "EnterWorktree", "ExitWorktree", "CronCreate", "CronDelete", "ScheduleWakeup")
SUBAGENT_TOOLS = ("Agent", "Task")
WORKSPACE_WRITE_SETTINGS = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False, "failIfUnavailable": True}}
YOLO_SETTINGS = {"sandbox": {"enabled": False}}
SESSION_ID_PREFIX, META_PREFIX = "CLAUDE_SESSION_ID=", "CLAUDE_RUN_META="

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+\Z")
ENV_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
SENSITIVE_KEY_RE = re.compile(r"(?:KEY|TOKEN|SECRET|AUTH|PASSWORD|CREDENTIAL)", re.IGNORECASE)
GENERIC_CRED_ENV_RE = re.compile(
    r"^(?:[A-Z0-9_]+_)?(?:API_?KEY|ACCESS_KEY|SECRET_ACCESS_KEY|SECRET_KEY|PRIVATE_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|CREDENTIALS)\Z",
    re.IGNORECASE,
)
UNRECOGNIZED_MODEL_RE = re.compile(r"^\[claude-code:unrecognized_model\]")
SESSION_IN_USE_RE = re.compile(r"Session ID\s+\S+\s+is already in use", re.IGNORECASE)
_EXACT_ABORT_TEXTS = frozenset({
    "aborted_tools",
    "aborted_streaming",
    "interrupted by user",
    "user interrupted",
    "request was interrupted",
    "request was interrupted by user",
    "request was interrupted by the user",
    "request interrupted by user",
    "request interrupted by the user",
    "interrupt requested by user",
    "interrupt requested by the user",
    "execution interrupted by user",
    "execution interrupted by the user",
    "execution was interrupted by user",
    "execution was interrupted by the user",
    "the user doesn't want to proceed",
    "[request interrupted by user]",
    "[request interrupted by user for tool use]",
})

def _normalize_abort_text(text: str) -> str:
    return " ".join(text.strip().lower().split()).rstrip(".!?:;")

STRIP_EXACT_ENV_VARS = frozenset({
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL_FORCE",
    "CLAUDE_CODE_EFFORT_LEVEL", "CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_SKIP_PROMPT_HISTORY",
    "CLAUDE_CODE_EXTRA_BODY", "CLAUDE_CODE_ENABLE_FAST_MODE", "BASH_ENV", "ENV",
    "PROMPT_COMMAND", "PYTHONSTARTUP", "PYTHONPATH", "NODE_OPTIONS", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES",
})
OFFICIAL_CONFLICT_ENV_KEYS = frozenset({
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
    "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
})
KNOWN_RESULT_ERROR_REASONS = frozenset({
    "error_during_execution", "error_max_turns", "error_max_budget_usd", "error_max_structured_output_retries",
})
RESERVED_LAUNCHER_FLAGS = frozenset({
    "-p", "--print", "--input-format", "--output-format", "--verbose", "--replay-user-messages",
    "--permission-mode", "--permission-prompts", "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--settings", "--setting-sources", "--session-id", "-r", "--resume", "-c", "--continue", "--fork-session",
    "--disallowedTools", "--disallowed-tools", "--allowedTools", "--allowed-tools", "--tools", "--model", "--effort",
    "--max-turns", "--max-budget-usd", "--add-dir", "--bare", "--restricted", "--no-session-persistence",
    "--append-system-prompt", "--system-prompt",
})
ALLOWED_OAUTH_TOKEN_SOURCES = frozenset({"", "oauth", "claude.ai", "claude_ai", "claudeai", "keychain", "subscription", "firstparty", "first_party", "login", "none"})
DISABLED_FAST_MODE_STATES = frozenset({"", "off", "disabled", "none", "false", "0", "no", "unavailable", "inactive"})
FALSY_STRINGS, CLAUDE_FALLBACK_DIRS = frozenset({"", "0", "false", "no"}), ("/usr/local/bin", "/opt/homebrew/bin")

STATE_HANDSHAKING, STATE_STARTING, STATE_RUNNING = "HANDSHAKING", "STARTING", "RUNNING"
STATE_INTERRUPTING, STATE_DRAINING_BG, STATE_CLOSING = "INTERRUPTING", "DRAINING_BG", "CLOSING"
STATE_DONE, STATE_FAILED = "DONE", "FAILED"

_DONE_TASK_STATUSES = frozenset({"completed", "failed", "killed", "cancelled", "stopped"})
_MODEL_USAGE_FIELDS = (
    ("input", "inputTokens", "input_tokens"),
    ("cache_creation", "cacheCreationInputTokens", "cache_creation_input_tokens"),
    ("cache_read", "cacheReadInputTokens", "cache_read_input_tokens"),
    ("output", "outputTokens", "output_tokens"),
    ("thinking", "thinkingTokens", "thinking_tokens"),
)


# ---------------------------------------------------------------- exceptions

class ClaudeRunError(Exception):
    def __init__(self, message: str, reason: str = "error", exit_code: int = EXIT_ERROR, payload: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.reason, self.exit_code, self.payload = reason, exit_code, payload


class TimeoutFailure(ClaudeRunError):
    def __init__(self, message: str, reason: str = "timeout") -> None:
        super().__init__(message, reason=reason, exit_code=EXIT_TIMEOUT)


class CancelledSignal(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum

    @property
    def exit_code(self) -> int:
        return {signal.SIGINT: EXIT_SIGINT, signal.SIGTERM: EXIT_SIGTERM}.get(self.signum, 128 + int(self.signum))

    @property
    def reason(self) -> str:
        return {signal.SIGINT: "cancelled_sigint", signal.SIGTERM: "cancelled_sigterm"}.get(self.signum, "cancelled_signal")


# ---------------------------------------------------------------- UTF-8 I/O, redaction & recursion guard

def fs_to_utf8_text(path: str) -> str: return os.fsencode(path).decode("utf-8", errors="replace")

def utf8_text_to_fs(text: str) -> str:
    try:
        return os.fsdecode(text.encode("utf-8"))
    except UnicodeEncodeError:
        return text

def _is_strict_utf8_fs(path: str) -> bool:
    try:
        os.fsencode(path).decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False

def encode_fs_path_b64(path: str) -> str: return base64.b64encode(os.fsencode(path)).decode("ascii")

def decode_persisted_fs_path(text_val: str, raw_b64: Optional[str] = None) -> str:
    if raw_b64 is not None:
        if not isinstance(raw_b64, str) or not raw_b64:
            raise ClaudeRunError("Corrupt raw path encoding in session metadata.", reason="corrupt_session_meta")
        try:
            return os.fsdecode(base64.b64decode(raw_b64.encode("ascii"), validate=True))
        except (ValueError, UnicodeEncodeError) as exc:
            raise ClaudeRunError("Corrupt base64 path in session metadata: %s" % exc, reason="corrupt_session_meta") from exc
    return utf8_text_to_fs(text_val)

def fs_path_fingerprint_token(path: str) -> str:
    raw = os.fsencode(path)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return "b64:" + base64.b64encode(raw).decode("ascii")

def decode_cli_text(value: str) -> str:
    try:
        return os.fsencode(value).decode("utf-8")
    except UnicodeEncodeError:
        return value
    except UnicodeDecodeError as exc:
        raise ClaudeRunError("Invalid UTF-8 byte sequence in command-line text argument: %s" % exc, reason="invalid_encoding") from exc

def _write_utf8(text: str, stream: Any, default_stream: Any, errors: str) -> None:
    target = default_stream if stream is None else stream
    buf = getattr(target, "buffer", None)
    (buf.write(text.encode("utf-8", errors=errors)), buf.flush()) if buf is not None else (target.write(text), target.flush())

def _write_utf8_bounded(
    text: str, stream: Any, default_stream: Any, errors: str, label: str,
    deadline: Optional[float] = None, signal_ctrl: Optional["SignalController"] = None,
    post_check: bool = True,
) -> None:
    if deadline is None and signal_ctrl is None:
        _write_utf8(text, stream, default_stream, errors)
        return
    if signal_ctrl is not None:
        signal_ctrl.poll_wakeup_fd()
        signal_ctrl.check_cancelled()
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutFailure("Timed out writing %s." % label)
    target = default_stream if stream is None else stream
    buf = getattr(target, "buffer", None)
    fd: Optional[int] = None
    with suppress(AttributeError, OSError, ValueError):
        fd = (buf if buf is not None else target).fileno()
    if fd is None:
        _write_utf8(text, stream, default_stream, errors)
        if post_check:
            if signal_ctrl is not None:
                signal_ctrl.poll_wakeup_fd()
                signal_ctrl.check_cancelled()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutFailure("Timed out writing %s." % label)
        return
    data = text.encode("utf-8", errors=errors)
    if not data:
        return
    view = memoryview(data)
    offset = 0
    orig_blocking: Optional[bool] = None
    with suppress(OSError):
        orig_blocking = os.get_blocking(fd)
    wake_ctx = signal_ctrl.wakeup_fd_context() if signal_ctrl is not None else None
    wake_fd: Optional[int] = None
    try:
        if orig_blocking is not None:
            os.set_blocking(fd, False)
        if wake_ctx is not None:
            wake_fd = wake_ctx.__enter__()
        sig_own_wake = signal_ctrl.wakeup_read_fd() if signal_ctrl is not None else None
        while offset < len(data):
            if signal_ctrl is not None:
                signal_ctrl.poll_wakeup_fd()
                signal_ctrl.check_cancelled()
            timeout = 0.05
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutFailure("Timed out writing %s." % label)
                timeout = min(rem, 0.05)
            rlist = [wake_fd] if wake_fd is not None else []
            try:
                r_ready, w_ready, _ = select.select(rlist, [fd], [], timeout)
            except InterruptedError:
                continue
            except (OSError, ValueError):
                if wake_fd is not None:
                    wake_fd = None
                    continue
                raise
            if wake_fd is not None and wake_fd in r_ready:
                if sig_own_wake is not None and wake_fd == sig_own_wake and signal_ctrl is not None:
                    signal_ctrl.poll_wakeup_fd()
                else:
                    with suppress(OSError):
                        os.read(wake_fd, 64)
                if signal_ctrl is not None:
                    signal_ctrl.check_cancelled()
            if fd not in w_ready:
                continue
            try:
                written = os.write(fd, view[offset:offset + 65536])
            except BlockingIOError:
                continue
            except InterruptedError:
                continue
            if written <= 0:
                raise OSError(errno.EIO, "Short or zero write to %s" % label)
            offset += written
    finally:
        if wake_ctx is not None:
            with suppress(Exception):
                wake_ctx.__exit__(None, None, None)
        if orig_blocking is not None:
            with suppress(OSError):
                os.set_blocking(fd, orig_blocking)

def write_stdout_utf8(
    text: str, stream: Any = None,
    deadline: Optional[float] = None, signal_ctrl: Optional["SignalController"] = None,
) -> None:
    _write_utf8_bounded(text, stream, sys.stdout, "strict", "final output to stdout", deadline=deadline, signal_ctrl=signal_ctrl, post_check=True)

def write_stderr_utf8(
    text: str, stream: Any = None,
    deadline: Optional[float] = None, signal_ctrl: Optional["SignalController"] = None,
) -> None:
    _write_utf8_bounded(text, stream, sys.stderr, "replace", "output to stderr", deadline=deadline, signal_ctrl=signal_ctrl, post_check=False)

def read_file_utf8(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ClaudeRunError("File is not valid UTF-8 (%s): %s" % (fs_to_utf8_text(path), exc), reason="invalid_encoding") from exc
    except OSError as exc:
        raise ClaudeRunError("Failed to read file %s: %s" % (fs_to_utf8_text(path), exc), reason="io_error") from exc

def read_stdin_utf8(stream: Any = None, deadline: Optional[float] = None, signal_ctrl: Optional["SignalController"] = None) -> str:
    src = sys.stdin if stream is None else stream
    if signal_ctrl is not None:
        signal_ctrl.check_cancelled()
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutFailure("Timed out before reading task prompt from stdin.")
    buf = getattr(src, "buffer", None)
    if buf is None:
        return src.read()
    fd: Optional[int] = None
    if deadline is not None or signal_ctrl is not None:
        with suppress(AttributeError, OSError, ValueError):
            fd = buf.fileno()
    if fd is None:
        try:
            return buf.read().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ClaudeRunError("stdin is not valid UTF-8: %s" % exc, reason="invalid_encoding") from exc
    raw = bytearray()
    wake_fd = signal_ctrl.wakeup_read_fd() if signal_ctrl is not None else None
    try:
        while True:
            if signal_ctrl is not None:
                signal_ctrl.check_cancelled()
            timeout = 0.1
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutFailure("Timed out reading task prompt from stdin.")
                timeout = min(rem, 0.1)
            rlist = [fd] + ([wake_fd] if wake_fd is not None else [])
            try:
                ready, _, _ = select.select(rlist, [], [], timeout)
            except InterruptedError:
                continue
            except (OSError, ValueError):
                wake_fd = None
                continue
            if wake_fd is not None and wake_fd in ready and signal_ctrl is not None:
                signal_ctrl.poll_wakeup_fd()
                signal_ctrl.check_cancelled()
            if fd not in ready:
                continue
            chunk = buf.read1(65536) if hasattr(buf, "read1") else os.read(fd, 65536)
            if not chunk:
                break
            raw.extend(chunk)
        return bytes(raw).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ClaudeRunError("stdin is not valid UTF-8: %s" % exc, reason="invalid_encoding") from exc
    except OSError as exc:
        raise ClaudeRunError("Failed to read stdin: %s" % exc, reason="io_error") from exc

def stage_atomic_write(target_path: str, content: str, create_parents: bool = False, dir_mode: int = 0o700, file_mode: int = 0o600) -> Tuple[str, str]:
    """Create, write UTF-8, fchmod, and fsync a same-directory temp file; returns (tmp_path, dest_path)."""
    abs_path = os.path.abspath(os.path.expanduser(target_path))
    parent, base_name = os.path.dirname(abs_path), os.path.basename(abs_path)
    if not base_name or base_name in (".", ".."):
        raise ClaudeRunError("Invalid target file path: %s" % fs_to_utf8_text(target_path), reason="io_error")
    if create_parents:
        try:
            os.makedirs(parent, mode=dir_mode, exist_ok=True)
        except OSError as exc:
            raise ClaudeRunError("Could not create parent directory %s: %s" % (fs_to_utf8_text(parent), exc), reason="io_error") from exc
    if not os.path.isdir(parent):
        raise ClaudeRunError("Target directory does not exist: %s" % fs_to_utf8_text(parent), reason="io_error")
    parent_real, tmp_fd, tmp_path = os.path.realpath(parent), None, None
    try:
        tmp_fd, tmp_path = tempfile.mkstemp(prefix="." + base_name + ".", dir=parent_real)
        os.fchmod(tmp_fd, file_mode)
        with os.fdopen(tmp_fd, "wb") as fh:
            tmp_fd = None
            fh.write(content.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        return tmp_path, os.path.join(parent_real, base_name)
    except OSError as exc:
        for fn, arg in ((os.close, tmp_fd), (os.unlink, tmp_path)):
            if arg is not None:
                with suppress(OSError):
                    fn(arg)
        raise ClaudeRunError("Could not stage file %s: %s" % (fs_to_utf8_text(target_path), exc), reason="io_error") from exc

def backup_file_state(target_path: str) -> Dict[str, Any]:
    """Prepare a same-directory zero-write rollback backup before transactional replacement.

    Prefers os.link (hardlink) for regular files, falling back to a pre-staged fsynced copy
    before commit so rollback only requires os.replace (no new temp files or writes on error).
    """
    abs_path = os.path.abspath(os.path.expanduser(target_path))
    parent, base_name = os.path.dirname(abs_path), os.path.basename(abs_path)
    parent_real = os.path.realpath(parent) if os.path.isdir(parent) else parent
    dest = os.path.join(parent_real, base_name)
    if not os.path.lexists(dest):
        return {"exists": False, "dest": dest, "backup_path": None}
    try:
        st = os.lstat(dest)
    except OSError as exc:
        raise ClaudeRunError("Could not inspect target file %s: %s" % (fs_to_utf8_text(target_path), exc), reason="io_error") from exc
    if stat.S_ISLNK(st.st_mode):
        try:
            link_target = os.readlink(dest)
        except OSError as exc:
            raise ClaudeRunError("Could not read symlink target %s: %s" % (fs_to_utf8_text(target_path), exc), reason="io_error") from exc
        for _ in range(16):
            bak_path = os.path.join(parent_real, ".%s.bak.%d.%s" % (base_name, os.getpid(), uuid.uuid4().hex[:8]))
            try:
                os.symlink(link_target, bak_path)
                return {"exists": True, "dest": dest, "is_symlink": True, "backup_path": bak_path}
            except FileExistsError:
                continue
            except OSError as exc:
                raise ClaudeRunError("Could not prepare rollback backup for symlink %s: %s" % (fs_to_utf8_text(target_path), exc), reason="io_error") from exc
        raise ClaudeRunError("Could not allocate unique rollback backup name for %s." % fs_to_utf8_text(target_path), reason="io_error")
    if not stat.S_ISREG(st.st_mode):
        raise ClaudeRunError("Target path is not a regular file: %s" % fs_to_utf8_text(target_path), reason="io_error")
    for _ in range(16):
        bak_path = os.path.join(parent_real, ".%s.bak.%d.%s" % (base_name, os.getpid(), uuid.uuid4().hex[:8]))
        try:
            os.link(dest, bak_path)
            return {"exists": True, "dest": dest, "is_symlink": False, "backup_path": bak_path}
        except FileExistsError:
            continue
        except OSError:
            break
    tmp_fd, tmp_path = None, None
    try:
        with open(dest, "rb") as src_fh:
            data = src_fh.read()
        tmp_fd, tmp_path = tempfile.mkstemp(prefix="." + base_name + ".bak.", dir=parent_real)
        os.fchmod(tmp_fd, stat.S_IMODE(st.st_mode))
        with os.fdopen(tmp_fd, "wb") as dst_fh:
            tmp_fd = None
            dst_fh.write(data)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        return {"exists": True, "dest": dest, "is_symlink": False, "backup_path": tmp_path}
    except OSError as exc:
        for fn, arg in ((os.close, tmp_fd), (os.unlink, tmp_path)):
            if arg is not None:
                with suppress(OSError):
                    fn(arg)
        raise ClaudeRunError("Could not prepare rollback backup for %s: %s" % (fs_to_utf8_text(target_path), exc), reason="io_error") from exc

def restore_file_state(backup: Dict[str, Any]) -> None:
    """Zero-write atomic rollback using pre-staged backup; propagates OSError on failure."""
    dest = backup["dest"]
    if not backup.get("exists"):
        if os.path.lexists(dest):
            os.unlink(dest)
        return
    bak_path = backup.get("backup_path")
    if not bak_path:
        raise OSError(errno.ENOENT, "Rollback backup file is missing", dest)
    try:
        os.replace(bak_path, dest)
    except OSError:
        backup["preserve"] = True
        raise
    backup["backup_path"] = None

def cleanup_file_backup(backup: Optional[Dict[str, Any]]) -> None:
    """Remove any unconsumed pre-staged rollback backup file (preserves backups whose restore failed)."""
    if not backup or backup.get("preserve"):
        return
    bak_path = backup.get("backup_path")
    if bak_path:
        backup["backup_path"] = None
        with suppress(OSError):
            if os.path.lexists(bak_path):
                os.unlink(bak_path)

def atomic_write_text(target_path: str, content: str, create_parents: bool = False, dir_mode: int = 0o700, file_mode: int = 0o600) -> None:
    """Atomically write UTF-8 text via same-directory temp file + fsync + os.replace."""
    abs_path = os.path.abspath(os.path.expanduser(target_path))
    parent, base_name = os.path.dirname(abs_path), os.path.basename(abs_path)
    if not base_name or base_name in (".", ".."):
        raise ClaudeRunError("Invalid target file path: %s" % fs_to_utf8_text(target_path), reason="io_error")
    if create_parents:
        try:
            os.makedirs(parent, mode=dir_mode, exist_ok=True)
        except OSError as exc:
            raise ClaudeRunError("Could not create parent directory %s: %s" % (fs_to_utf8_text(parent), exc), reason="io_error") from exc
    if not os.path.isdir(parent):
        raise ClaudeRunError("Target directory does not exist: %s" % fs_to_utf8_text(parent), reason="io_error")
    dest_path = os.path.join(os.path.realpath(parent), base_name)
    try:
        pyzk_atomic_io.atomic_write_text(dest_path, content, mode=file_mode)
    except OSError as exc:
        raise ClaudeRunError("Could not write file %s: %s" % (fs_to_utf8_text(target_path), exc), reason="io_error") from exc

def _secret_text_variants(value: str) -> List[str]:
    """Return raw value plus canonical Unicode protocol text (decodes Linux LC_ALL=C surrogateescape)."""
    out: List[str] = [value]
    with suppress(ClaudeRunError):
        decoded = decode_cli_text(value)
        if decoded not in out:
            out.append(decoded)
    try:
        mixed = value.encode("utf-8", errors="surrogateescape").decode("utf-8")
        if mixed not in out:
            out.append(mixed)
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return out

def collect_secret_values(extra_secrets: Iterable[str] = (), profile_env: Optional[Dict[str, str]] = None, parent_env: Optional[Dict[str, str]] = None) -> List[str]:
    cand = (
        list(extra_secrets)
        + [v for k, v in (profile_env or {}).items() if SENSITIVE_KEY_RE.search(k)]
        + [(parent_env or {}).get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN")]
    )
    expanded: Set[str] = set()
    for raw in cand:
        if isinstance(raw, str):
            for variant in _secret_text_variants(raw):
                if len(variant) >= 6:
                    expanded.add(variant)
    return sorted(expanded, key=len, reverse=True)

def collect_profile_static_secrets(profile: Dict[str, Any], parent_env: Dict[str, str]) -> List[str]:
    """Collect profile literal & currently-set env secrets for offline static --list-models without requiring unset vars."""
    extra_secrets: List[str] = []
    profile_env: Dict[str, str] = {}
    for req_var in profile.get("required_env", ()):
        val = parent_env.get(req_var)
        if val:
            extra_secrets.append(val)
    for env_key, raw_val in (profile.get("env") or {}).items():
        all_resolved = True
        def _sub(m: Any) -> str:
            nonlocal all_resolved
            vn = m.group(1)
            v = parent_env.get(vn)
            if v:
                extra_secrets.append(v)
                return v
            all_resolved = False
            return m.group(0)
        resolved = ENV_VAR_REF_RE.sub(_sub, raw_val)
        if SENSITIVE_KEY_RE.search(env_key):
            if all_resolved:
                profile_env[env_key] = resolved
            else:
                for lit in ENV_VAR_REF_RE.split(raw_val)[0::2]:
                    if len(lit) >= 6:
                        extra_secrets.append(lit)
    return collect_secret_values(extra_secrets, profile_env, parent_env)

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[^\s,;\"']+")
_SK_RE = re.compile(r"(?i)\bsk-[A-Za-z0-9._*~-]{4,}")
_KV_PREFIX = r"(?i)(?<![A-Za-z0-9_])([\"']?(?:api[_ -]?key|access[_ -]?token|auth[_ -]?token|password|credential|secret|token|key)[\"']?\s*[:=]\s*)"
_KV_QUOTED_RE = re.compile(_KV_PREFIX + r"([\"'])(.*?)\2")
_KV_UNQUOTED_RE = re.compile(_KV_PREFIX + r"[^\s,;\"']+")
_KV_UNCLOSED_DOUBLE_RE = re.compile(_KV_PREFIX + r'"[^"\r\n]*\Z')
_KV_UNCLOSED_SINGLE_RE = re.compile(_KV_PREFIX + r"'[^'\r\n]*\Z")
_SANITIZE_PATTERNS = (
    _BEARER_RE, _SK_RE, _KV_QUOTED_RE, _KV_UNQUOTED_RE,
    _KV_UNCLOSED_DOUBLE_RE, _KV_UNCLOSED_SINGLE_RE,
)
_CONT_PATTERNS: Dict[str, Any] = {
    "unquoted": re.compile(r"^[^\s,;\"']+"),
    "sk": re.compile(r"^[A-Za-z0-9._*~-]+"),
    'quote:"': re.compile(r'^[^"\r\n]+'),
    "quote:'": re.compile(r"^[^'\r\n]+"),
}

def _find_secret_safe_cut(buf: str, cut: int, secrets: Sequence[str]) -> int:
    """Shift raw cut left so no registered secret straddles the split."""
    changed = True
    while changed and cut > 0:
        changed = False
        for sec in secrets:
            if not sec or len(sec) < 6:
                continue
            lo = max(0, cut - len(sec) + 1)
            hi = min(len(buf), cut + len(sec) - 1)
            idx = buf.find(sec, lo, hi)
            if idx != -1 and idx < cut < idx + len(sec):
                cut = idx
                changed = True
    return cut

def _find_safe_raw_cut(buf: str, cut: int, tail_keep: int, secrets: Sequence[str]) -> int:
    """Shift raw cut left so neither registered secrets nor generic credential tokens straddle the split."""
    changed = True
    while changed and cut > 0:
        changed = False
        sec_cut = _find_secret_safe_cut(buf, cut, secrets)
        if sec_cut != cut:
            cut = sec_cut
            changed = True
        win_start = max(0, cut - tail_keep)
        win_end = min(len(buf), cut + tail_keep)
        window = buf[win_start:win_end]
        for pat in _SANITIZE_PATTERNS:
            for m in pat.finditer(window):
                m_start, m_end = win_start + m.start(), win_start + m.end()
                if m_start < cut < m_end:
                    cut = m_start
                    changed = True
                    break
    return cut

def _sanitize_chunk(
    text: str,
    secrets: Sequence[str] = (),
    allow_trailing_open_quote: bool = False,
) -> Tuple[str, Optional[str]]:
    """Redact secrets and generic tokens; also report active token continuation mode at end of chunk."""
    for secret in secrets:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "[REDACTED]")

    bearer_hit_end = False
    text_len = len(text)
    def _sub_bearer(m: Any) -> str:
        nonlocal bearer_hit_end
        if m.end() == text_len:
            bearer_hit_end = True
        return "Bearer [REDACTED]"
    text = _BEARER_RE.sub(_sub_bearer, text)

    sk_hit_end = False
    text_len = len(text)
    def _sub_sk(m: Any) -> str:
        nonlocal sk_hit_end
        if m.end() == text_len:
            sk_hit_end = True
        return "sk-[REDACTED]"
    text = _SK_RE.sub(_sub_sk, text)

    text = _KV_QUOTED_RE.sub(lambda m: "%s%s[REDACTED]%s" % (m.group(1), m.group(2), m.group(2)), text)

    open_quote: Optional[str] = None
    if allow_trailing_open_quote:
        m_d = _KV_UNCLOSED_DOUBLE_RE.search(text)
        m_s = _KV_UNCLOSED_SINGLE_RE.search(text)
        chosen: Optional[Tuple[Any, str]] = None
        if m_d is not None and m_s is not None:
            chosen = (m_d, '"') if m_d.start() <= m_s.start() else (m_s, "'")
        elif m_d is not None:
            chosen = (m_d, '"')
        elif m_s is not None:
            chosen = (m_s, "'")
        if chosen is not None:
            m_q, q_ch = chosen
            text = text[:m_q.start()] + ("%s%s[REDACTED]%s" % (m_q.group(1), q_ch, q_ch))
            open_quote = q_ch

    kv_unquoted_hit_end = False
    text_len = len(text)
    def _sub_kv_unquoted(m: Any) -> str:
        nonlocal kv_unquoted_hit_end
        if m.end() == text_len:
            kv_unquoted_hit_end = True
        return "%s[REDACTED]" % m.group(1)
    text = _KV_UNQUOTED_RE.sub(_sub_kv_unquoted, text)

    if open_quote is not None:
        cont_mode: Optional[str] = "quote:" + open_quote
    elif bearer_hit_end or kv_unquoted_hit_end:
        cont_mode = "unquoted"
    elif sk_hit_end:
        cont_mode = "sk"
    else:
        cont_mode = None
    return text, cont_mode

def _consume_redacted_continuation(
    buf: str,
    cont_mode: Optional[str],
    secrets: Sequence[str],
    max_sec: int,
    is_eof: bool,
) -> Tuple[str, Optional[str]]:
    """Consume leading continuation characters of an already-redacted cross-chunk token."""
    if cont_mode is None or not buf:
        return buf, (None if is_eof else cont_mode)
    pat = _CONT_PATTERNS[cont_mode]
    while buf and cont_mode is not None:
        m = pat.match(buf)
        pos = m.end() if m is not None else 0
        if pos == len(buf):
            if is_eof:
                return "", None
            if max_sec > 0 and len(buf) > max_sec:
                return buf[-max_sec:], cont_mode
            return (buf if max_sec > 0 else ""), cont_mode
        end = pos
        closed_quote = False
        if cont_mode in ('quote:"', "quote:'") and buf[pos] == cont_mode[-1]:
            end = pos + 1
            closed_quote = True
        if end > 0 and not is_eof and max_sec > 0 and (len(buf) - end) < max_sec:
            keep_from = max(0, end - max_sec)
            return buf[keep_from:], cont_mode
        extended = False
        if end > 0 and secrets:
            for sec in secrets:
                if not sec or len(sec) < 6:
                    continue
                lo = max(0, end - len(sec) + 1)
                hi = min(len(buf), end + len(sec) - 1)
                idx = buf.find(sec, lo, hi)
                if idx != -1 and idx < end < idx + len(sec):
                    buf = buf[idx + len(sec):]
                    if cont_mode == "sk" or closed_quote:
                        return buf, None
                    extended = True
                    break
        if extended:
            continue
        return buf[end:], None
    return buf, (None if is_eof else cont_mode)

def sanitize(message: Any, secrets: Sequence[str] = ()) -> str:
    return _sanitize_chunk(str(message), secrets, allow_trailing_open_quote=False)[0]

def sanitize_json_value(value: Any, secrets: Sequence[str] = ()) -> Any:
    if isinstance(value, str):
        return sanitize(value, secrets)
    if isinstance(value, dict):
        return {k: sanitize_json_value(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_json_value(v, secrets) for v in value]
    if isinstance(value, tuple):
        return [sanitize_json_value(v, secrets) for v in value]
    return value

def clip_text(text: str, limit: int = 1500) -> str: return text if len(text) <= limit else ("..." + text[-limit:])
def is_truthy_env(value: Optional[str]) -> bool: return value is not None and value.strip().lower() not in FALSY_STRINGS

def check_not_nested(environment: Optional[Dict[str, str]] = None) -> None:
    env = os.environ if environment is None else environment
    for marker in ACTIVE_MARKERS:
        if is_truthy_env(env.get(marker)):
            raise ClaudeRunError("Nested delegated runner invocation blocked: environment marker %s is active." % marker, reason="recursive_invocation")

# ---------------------------------------------------------------- paths, UUIDs & isolation precheck

def resolve_home_dir(environment: Optional[Dict[str, str]] = None) -> str: return (os.environ if environment is None else environment).get("HOME") or os.path.expanduser("~")

def expand_path_with_env(raw_path: str, environment: Optional[Dict[str, str]] = None, base_dir: Optional[str] = None) -> str:
    text = str(raw_path)
    path = resolve_home_dir(environment) if text == "~" else (os.path.join(resolve_home_dir(environment), text[2:]) if text.startswith("~/") else os.path.expanduser(text))
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd() if base_dir is None else base_dir, path)
    return os.path.normpath(path)

def resolve_config_dir(environment: Optional[Dict[str, str]] = None, startup_cwd: Optional[str] = None) -> str:
    env = os.environ if environment is None else environment
    raw = (env.get("CLAUDE_CONFIG_DIR") or "").strip()
    return os.path.realpath(expand_path_with_env(raw, env, startup_cwd) if raw else os.path.join(resolve_home_dir(env), ".claude"))

def resolve_state_dir(environment: Optional[Dict[str, str]] = None, startup_cwd: Optional[str] = None) -> str:
    env = os.environ if environment is None else environment
    custom = (env.get("CLAUDE_RUN_STATE_DIR") or "").strip()
    if custom:
        return expand_path_with_env(custom, env, startup_cwd)
    xdg = env.get("XDG_STATE_HOME", "")
    if xdg and os.path.isabs(xdg):
        return os.path.normpath(os.path.join(xdg, "claude-run"))
    return os.path.normpath(os.path.join(resolve_home_dir(env), ".local", "state", "claude-run"))

def canonicalize_existing_dir(raw_path: Optional[str], label: str = "working directory", startup_cwd: Optional[str] = None, environment: Optional[Dict[str, str]] = None) -> str:
    anchor = os.getcwd() if startup_cwd is None else startup_cwd
    cand = anchor if raw_path is None else expand_path_with_env(raw_path, environment, base_dir=anchor)
    if not os.path.isdir(cand):
        msg = "does not exist" if not os.path.exists(cand) else "is not a directory"
        raise ClaudeRunError("The requested %s %s: %s" % (label, msg, fs_to_utf8_text(cand)), reason="invalid_directory")
    return os.path.realpath(cand)

def validate_session_id(value: Any) -> str:
    try:
        return str(uuid.UUID(str(value).strip()))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ClaudeRunError("Invalid session UUID: %r" % (value,), reason="invalid_session_id") from exc

def _looks_like_session_id_path(candidate: str) -> bool:
    if not candidate:
        return False
    if "/" in candidate or "\\" in candidate or os.sep in candidate:
        return True
    if candidate == "~" or candidate.startswith("~"):
        return True
    if candidate.startswith("."):
        return True
    return candidate.lower().endswith(".sid")


def _sleep_poll_interval(duration: float, signal_ctrl: Optional["SignalController"] = None) -> None:
    if duration <= 0:
        return
    wake_fd = signal_ctrl.wakeup_read_fd() if signal_ctrl is not None else None
    if wake_fd is None:
        time.sleep(duration)
        return
    try:
        r_rdy, _, _ = select.select([wake_fd], [], [], duration)
        if wake_fd in r_rdy and signal_ctrl is not None:
            signal_ctrl.poll_wakeup_fd()
    except InterruptedError:
        if signal_ctrl is not None:
            signal_ctrl.poll_wakeup_fd()
    except (OSError, ValueError):
        time.sleep(min(duration, 0.05))


def resolve_session_id_arg(
    value: str,
    environment: Optional[Dict[str, str]] = None,
    startup_cwd: Optional[str] = None,
    *,
    wait_missing_path: bool = False,
    deadline: Optional[float] = None,
    signal_ctrl: Optional["SignalController"] = None,
    missing_exit_code: int = EXIT_ERROR,
    missing_reason: str = "invalid_session_id",
) -> str:
    candidate = str(value or "").strip()
    if not candidate:
        raise ClaudeRunError("Session ID cannot be empty.", reason="invalid_session_id")
    if "/" not in candidate and "\\" not in candidate and os.sep not in candidate:
        with suppress(ValueError):
            return str(uuid.UUID(candidate))

    expanded = expand_path_with_env(candidate, environment, base_dir=startup_cwd)
    is_path = _looks_like_session_id_path(candidate) or os.path.lexists(expanded)
    if not is_path:
        raise ClaudeRunError("Invalid session UUID or file path: %r" % (candidate,), reason="invalid_session_id")

    initially_missing = not os.path.lexists(expanded)
    wait_end: Optional[float] = None
    if initially_missing:
        if wait_missing_path:
            if signal_ctrl is not None:
                signal_ctrl.poll_wakeup_fd()
                signal_ctrl.check_cancelled()
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise TimeoutFailure("Timed out waiting for session ID file: %s" % fs_to_utf8_text(candidate))
            wait_end = min(now + SID_FILE_WAIT_CAP, deadline) if deadline is not None else (now + SID_FILE_WAIT_CAP)
            while not os.path.lexists(expanded):
                if signal_ctrl is not None:
                    signal_ctrl.poll_wakeup_fd()
                    signal_ctrl.check_cancelled()
                rem = wait_end - time.monotonic()
                if rem <= 0:
                    break
                _sleep_poll_interval(min(SID_FILE_POLL_INTERVAL, rem), signal_ctrl=signal_ctrl)
        if not os.path.lexists(expanded):
            raise ClaudeRunError(
                "Session ID file does not exist or no active run is ready: %s" % fs_to_utf8_text(candidate),
                reason=missing_reason,
                exit_code=missing_exit_code,
            )

    while True:
        if os.path.isdir(expanded):
            raise ClaudeRunError("Session ID path is a directory, not a file: %s" % fs_to_utf8_text(candidate), reason="invalid_session_id")
        if not os.path.isfile(expanded):
            raise ClaudeRunError("Session ID path is not a regular file: %s" % fs_to_utf8_text(candidate), reason="invalid_session_id")
        try:
            with open(expanded, "rb") as fh:
                raw_bytes = fh.read()
        except OSError as exc:
            raise ClaudeRunError("Failed to read session ID file %s: %s" % (fs_to_utf8_text(candidate), exc), reason="io_error") from exc
        try:
            content = raw_bytes.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise ClaudeRunError("Session ID file is not valid UTF-8: %s" % fs_to_utf8_text(candidate), reason="invalid_encoding") from exc
        if not content and initially_missing and wait_end is not None:
            if signal_ctrl is not None:
                signal_ctrl.poll_wakeup_fd()
                signal_ctrl.check_cancelled()
            rem = wait_end - time.monotonic()
            if rem > 0:
                _sleep_poll_interval(min(SID_FILE_POLL_INTERVAL, rem), signal_ctrl=signal_ctrl)
                continue
        try:
            return str(uuid.UUID(content))
        except ValueError as exc:
            raise ClaudeRunError(
                "Session ID file does not contain a valid UUID: %s" % fs_to_utf8_text(candidate),
                reason="invalid_session_id",
            ) from exc

def _stat_dev_ino(path: str, follow_symlinks: bool = True) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(path) if follow_symlinks else os.lstat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None

def _is_subpath_lexical(child: str, parent: str) -> bool:
    c, p = os.path.normpath(child), os.path.normpath(parent)
    return c == p or c.startswith(p if p == os.sep else p + os.sep)

def path_is_within_root(candidate_path: str, root_dir: str) -> bool:
    cand_abs, root_abs = os.path.abspath(os.path.expanduser(candidate_path)), os.path.abspath(os.path.expanduser(root_dir))
    cand_real, root_real = os.path.realpath(cand_abs), os.path.realpath(root_abs)
    if _is_subpath_lexical(cand_real, root_real) or _is_subpath_lexical(cand_abs, root_abs) or _is_subpath_lexical(os.path.realpath(os.path.dirname(cand_abs)), root_real):
        return True
    root_id = _stat_dev_ino(root_real, True)
    if root_id is None:
        return False
    for cur in (cand_abs, cand_real):
        seen: Set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            if _stat_dev_ino(cur, True) == root_id or _stat_dev_ino(cur, False) == root_id:
                return True
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    return False

def _dir_is_case_insensitive(dir_path: str) -> bool:
    """Zero-write probe of whether dir_path's volume treats ASCII filenames case-insensitively."""
    try:
        base_st = os.lstat(dir_path)
    except OSError:
        return sys.platform == "darwin"
    target_dev = base_st.st_dev
    with suppress(OSError):
        with os.scandir(dir_path) as it:
            for idx, entry in enumerate(it):
                if idx >= 64:
                    break
                swapped = entry.name.swapcase()
                if swapped == entry.name:
                    continue
                st_orig = _stat_dev_ino(entry.path, False)
                st_swap = _stat_dev_ino(os.path.join(dir_path, swapped), False)
                if st_orig is not None:
                    return st_swap == st_orig
    cur = dir_path
    seen: Set[str] = set()
    while cur and cur not in seen:
        seen.add(cur)
        parent, name = os.path.dirname(cur), os.path.basename(cur)
        if not parent or parent == cur:
            break
        pst = _stat_dev_ino(parent, True)
        if pst is None or pst[0] != target_dev:
            break
        swapped = name.swapcase()
        if swapped != name:
            st_orig = _stat_dev_ino(cur, False)
            st_swap = _stat_dev_ino(os.path.join(parent, swapped), False)
            if st_orig is not None:
                return st_swap == st_orig
        cur = parent
    return sys.platform == "darwin"

def paths_alias(path_a: str, path_b: str) -> bool:
    abs_a, abs_b = os.path.abspath(os.path.expanduser(path_a)), os.path.abspath(os.path.expanduser(path_b))
    real_a, real_b = os.path.realpath(abs_a), os.path.realpath(abs_b)
    if real_a == real_b or abs_a == abs_b:
        return True
    if any(_stat_dev_ino(abs_a, f) is not None and _stat_dev_ino(abs_a, f) == _stat_dev_ino(abs_b, f) for f in (True, False)):
        return True
    par_a, par_b = os.path.dirname(real_a), os.path.dirname(real_b)
    pid_a = _stat_dev_ino(par_a, True)
    if pid_a is not None and pid_a == _stat_dev_ino(par_b, True):
        na, nb = os.path.basename(real_a), os.path.basename(real_b)
        return na == nb or (na.lower() == nb.lower() and _dir_is_case_insensitive(par_a))
    # Both parents may not exist yet: walk up to deepest existing ancestors
    def _split_missing(p: str) -> Tuple[str, List[str]]:
        tail: List[str] = []
        cur = p
        while cur and not os.path.exists(cur):
            parent, name = os.path.dirname(cur), os.path.basename(cur)
            if parent == cur or not name:
                break
            tail.append(name)
            cur = parent
        tail.reverse()
        return cur, tail
    anc_a, tail_a = _split_missing(real_a)
    anc_b, tail_b = _split_missing(real_b)
    aid_a = _stat_dev_ino(anc_a, True)
    if aid_a is not None and aid_a == _stat_dev_ino(anc_b, True) and len(tail_a) == len(tail_b) and tail_a:
        if tail_a == tail_b:
            return True
        if [x.lower() for x in tail_a] == [x.lower() for x in tail_b] and _dir_is_case_insensitive(anc_a):
            return True
    return False

def precheck_output_and_state_paths(
    state_dir: str, sandbox: str, protected_roots: Sequence[str],
    session_id_file: Optional[str] = None, output_file: Optional[str] = None, using_default_state_dir: bool = False,
) -> None:
    """Zero-write path isolation precheck run BEFORE creating state_dir or taking flock."""
    del using_default_state_dir
    if session_id_file and output_file and paths_alias(session_id_file, output_file):
        raise ClaudeRunError("--session-id-file and -o/--output must not point to the same path.", reason="path_isolation_conflict")
    fb_dir = fallback_socket_dir()
    file_targets = (("--session-id-file", session_id_file), ("-o/--output", output_file))
    for flag, target in file_targets:
        if target and (path_is_within_root(target, state_dir) or path_is_within_root(target, fb_dir)):
            raise ClaudeRunError("%s (%s) must not point inside the runner state/socket directory." % (flag, fs_to_utf8_text(target)), reason="path_isolation_conflict")
    if sandbox != "read-only":
        return
    needs_fb = len(os.fsencode(preferred_socket_path(state_dir, "0" * 36))) > SOCKET_PATH_MAX_BYTES
    state_targets: List[str] = [state_dir, os.path.join(state_dir, "active"), os.path.join(state_dir, "sessions")]
    if needs_fb:
        state_targets.append(fb_dir)
    for root in normalize_protected_roots(protected_roots):
        for flag, target in file_targets:
            if target and path_is_within_root(target, root):
                raise ClaudeRunError("In read-only mode, %s (%s) cannot be inside protected workspace (%s)." % (flag, fs_to_utf8_text(target), fs_to_utf8_text(root)), reason="path_isolation_conflict")
        if any(path_is_within_root(st_t, root) for st_t in state_targets):
            raise ClaudeRunError(
                "In read-only mode, runner state/socket directory (%s) falls inside protected workspace (%s). "
                "Set CLAUDE_RUN_STATE_DIR=/tmp/claude-run-state (outside the protected workspace) to run read-only here."
                % (fs_to_utf8_text(fb_dir if needs_fb and path_is_within_root(fb_dir, root) else state_dir), fs_to_utf8_text(root)),
                reason="path_isolation_conflict",
            )


# ---------------------------------------------------------------- read-only snapshots

def normalize_protected_roots(roots: Sequence[str]) -> List[str]:
    kept: List[str] = []
    kept_ids: Set[Tuple[int, int]] = set()
    cands = sorted({os.path.realpath(r) for r in roots if r}, key=lambda p: (p.count(os.sep), len(p), p))
    for cand in cands:
        if any(_is_subpath_lexical(cand, existing) for existing in kept):
            continue
        cur, covered = cand, False
        seen_p: Set[str] = set()
        while cur and cur not in seen_p:
            seen_p.add(cur)
            cid = _stat_dev_ino(cur, True)
            if cid is not None and cid in kept_ids:
                covered = True
                break
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        if covered:
            continue
        kept.append(cand)
        cid = _stat_dev_ino(cand, True)
        if cid is not None:
            kept_ids.add(cid)
    return kept

def snapshot_workspace(
    roots: Sequence[str], max_entries: int = MAX_SNAPSHOT_ENTRIES,
    deadline: Optional[float] = None, signal_ctrl: Optional["SignalController"] = None,
) -> Dict[str, Dict[str, Tuple[Any, ...]]]:
    """Per-root zero-change snapshot across protected roots (deliberately excludes directory mtime_ns)."""
    result: Dict[str, Dict[str, Tuple[Any, ...]]] = {}
    total = 0

    def _abort_check() -> None:
        if signal_ctrl is not None:
            signal_ctrl.check_cancelled()
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutFailure("Timed out during read-only workspace snapshot.")

    def _bump() -> None:
        nonlocal total
        total += 1
        if total % 256 == 0:
            _abort_check()
        if total > max_entries:
            raise ClaudeRunError("Read-only workspace snapshot exceeded maximum entry limit (%d)." % max_entries, reason="readonly_snapshot_incomplete")

    for root in normalize_protected_roots(roots):
        _abort_check()
        try:
            root_st = os.lstat(root)
            if not stat.S_ISDIR(root_st.st_mode):
                raise ClaudeRunError("Read-only snapshot root is not a directory: %s" % fs_to_utf8_text(root), reason="readonly_snapshot_incomplete")
            root_map: Dict[str, Tuple[Any, ...]] = {"": ("dir", root_st.st_mode)}
            _bump()
            stack: List[Tuple[str, str]] = [(root, "")]
            while stack:
                _abort_check()
                cur_dir, rel_dir = stack.pop()
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        _bump()
                        rel = entry.name if not rel_dir else (rel_dir + "/" + entry.name)
                        st = entry.stat(follow_symlinks=False)
                        mode = st.st_mode
                        if stat.S_ISLNK(mode):
                            root_map[rel] = ("symlink", os.readlink(entry.path))
                        elif stat.S_ISREG(mode):
                            root_map[rel] = ("file", mode, st.st_size, st.st_mtime_ns, st.st_ino)
                        elif stat.S_ISDIR(mode):
                            root_map[rel] = ("dir", mode)
                            stack.append((entry.path, rel))
                        else:
                            root_map[rel] = ("other", mode, st.st_ino)
            result[root] = root_map
        except ClaudeRunError:
            raise
        except OSError as exc:
            raise ClaudeRunError("Read-only snapshot failed under %s: %s" % (fs_to_utf8_text(root), exc), reason="readonly_snapshot_incomplete") from exc
    return result

def diff_snapshots(before: Dict[str, Dict[str, Tuple[Any, ...]]], after: Dict[str, Dict[str, Tuple[Any, ...]]], limit: int = 20) -> List[str]:
    diffs: List[str] = []
    for root in sorted(set(before).union(after)):
        b_map, a_map, rdisp = before.get(root, {}), after.get(root, {}), fs_to_utf8_text(root)
        for rel in sorted(set(b_map).union(a_map)):
            bv, av = b_map.get(rel), a_map.get(rel)
            if bv != av:
                tag = "added" if bv is None else ("deleted" if av is None else "modified")
                diffs.append("%s: %s" % (tag, rdisp if not rel else (rdisp + "/" + fs_to_utf8_text(rel))))
                if len(diffs) >= limit:
                    return diffs
    return diffs


# ---------------------------------------------------------------- binary, profiles & env isolation

def _abs_search_path(raw_path: str, anchor: str) -> str:
    if not raw_path:
        return ""
    return os.pathsep.join(
        entry if os.path.isabs(entry) else os.path.normpath(os.path.join(anchor, entry or "."))
        for entry in raw_path.split(os.pathsep)
    )

def _verify_exec_file(candidate: str, anchor: str) -> Optional[str]:
    if not candidate:
        return None
    abs_cand = os.path.normpath(candidate if os.path.isabs(candidate) else os.path.join(anchor, candidate))
    if os.path.isabs(abs_cand) and os.path.isfile(abs_cand) and os.access(abs_cand, os.X_OK):
        return abs_cand
    return None

def find_claude_binary(environment: Optional[Dict[str, str]] = None, startup_cwd: Optional[str] = None) -> str:
    env = os.environ if environment is None else environment
    anchor = os.path.abspath(os.getcwd() if startup_cwd is None else startup_cwd)
    search_path = _abs_search_path(env.get("PATH", ""), anchor)
    custom = (env.get("CLAUDE_BIN") or "").strip()
    if custom:
        if os.sep in custom or (os.altsep and os.altsep in custom):
            found = _verify_exec_file(custom, anchor)
        else:
            raw_found = shutil.which(custom, path=search_path)
            found = _verify_exec_file(raw_found, anchor) if raw_found else None
        if found:
            return found
        raise ClaudeRunError("CLAUDE_BIN is not an executable binary: %s" % fs_to_utf8_text(custom), reason="binary_not_found")
    raw_found = shutil.which("claude", path=search_path)
    found = _verify_exec_file(raw_found, anchor) if raw_found else None
    if found:
        return found
    for cand in [os.path.join(resolve_home_dir(env), ".local", "bin", "claude")] + [os.path.join(d, "claude") for d in CLAUDE_FALLBACK_DIRS]:
        verified = _verify_exec_file(cand, anchor)
        if verified:
            return verified
    raise ClaudeRunError("Could not find executable 'claude' binary on PATH or standard install locations.", reason="binary_not_found")

def validate_profile_name(name: str) -> str:
    if not isinstance(name, str) or not PROFILE_NAME_RE.fullmatch(name):
        raise ClaudeRunError("Invalid profile name %r: only [A-Za-z0-9_-] characters are allowed." % (name,), reason="invalid_profile")
    return name

def validate_launcher(raw_launcher: Any) -> List[str]:
    if isinstance(raw_launcher, str) and raw_launcher.strip():
        argv = [utf8_text_to_fs(raw_launcher)]
    elif isinstance(raw_launcher, list) and raw_launcher and all(isinstance(x, str) and x for x in raw_launcher):
        argv = [utf8_text_to_fs(x) for x in raw_launcher]
    else:
        raise ClaudeRunError("Profile 'launcher' must be an absolute path string or non-empty string list.", reason="invalid_profile")
    if not os.path.isabs(argv[0]) or not os.path.isfile(argv[0]) or not os.access(argv[0], os.X_OK):
        raise ClaudeRunError("Profile 'launcher' must be an existing executable absolute path: %s" % fs_to_utf8_text(argv[0]), reason="invalid_profile")
    for arg in argv[1:]:
        flag = fs_to_utf8_text(arg).split("=", 1)[0]
        if flag in RESERVED_LAUNCHER_FLAGS:
            raise ClaudeRunError("Profile 'launcher' contains reserved/conflicting CLI flag: %s" % flag, reason="invalid_profile")
    return argv

def _is_fast_mode_disable_key(key: str) -> bool:
    ku = str(key).upper()
    if "FAST_MODE" not in ku and "FASTMODE" not in ku:
        return False
    return ("DISABLE" in ku) or ("OPT_IN" in ku) or ("OPTIN" in ku)

def _is_fast_mode_enable_key(key: str) -> bool:
    ku = str(key).upper()
    if "FAST_MODE" not in ku and "FASTMODE" not in ku:
        return False
    return not _is_fast_mode_disable_key(key)

def _profile_err(pname: str, detail: str, reason: str = "invalid_profile") -> ClaudeRunError: return ClaudeRunError("Profile '%s': %s" % (pname, detail), reason=reason)
def _is_truthy_setting(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return (value.strip().lower() not in DISABLED_FAST_MODE_STATES) if isinstance(value, str) else (value is not None)

def load_profile(profile_name: str, config_dir: str) -> Dict[str, Any]:
    """Load and strictly validate <config_dir>/profiles/<name>.json."""
    validate_profile_name(profile_name)
    profile_path = os.path.join(config_dir, "profiles", "%s.json" % profile_name)
    def _req(ok: bool, detail: str, reason: str = "invalid_profile") -> None:
        if not ok:
            raise _profile_err(profile_name, detail, reason=reason)
    _req(os.path.isfile(profile_path), "not found at %s." % fs_to_utf8_text(profile_path))
    try:
        data = json.loads(read_file_utf8(profile_path))
    except ValueError as exc:
        raise _profile_err(profile_name, "JSON is invalid (%s): %s" % (fs_to_utf8_text(profile_path), exc)) from exc
    _req(isinstance(data, dict), "top-level JSON must be an object.")
    _req(data.get("description") is None or isinstance(data["description"], str), "'description' must be a string.")

    def _str_list(key: str) -> List[str]:
        val = data.get(key)
        if val is None:
            return []
        _req(isinstance(val, list) and all(isinstance(x, str) and x.strip() for x in val), "'%s' must be a list of non-empty strings." % key)
        return [x.strip() for x in val]

    launcher_argv = validate_launcher(data["launcher"]) if data.get("launcher") is not None else None
    required_env, unset_env = _str_list("required_env"), _str_list("unset_env")
    _req(CLAUDE_ACTIVE_MARKER not in unset_env, "'unset_env' must not remove %s." % CLAUDE_ACTIVE_MARKER)

    raw_env: Dict[str, str] = {}
    if data.get("env") is not None:
        _req(isinstance(data["env"], dict), "'env' must be an object.")
        for k, v in data["env"].items():
            _req(isinstance(k, str) and bool(k.strip()) and isinstance(v, str), "'env' keys and values must be strings.")
            ks = k.strip()
            _req(ks != CLAUDE_ACTIVE_MARKER, "'env' must not override %s." % CLAUDE_ACTIVE_MARKER)
            _req(not (_is_fast_mode_enable_key(ks) and _is_truthy_setting(v)), "enabling Fast mode via env.%s is forbidden." % ks, reason="auth_route_conflict")
            raw_env[ks] = v

    dm, de, ds = data.get("default_model"), data.get("default_effort"), False if data.get("disable_subagents") is None else data["disable_subagents"]
    _req(dm is None or (isinstance(dm, str) and bool(dm.strip())), "'default_model' must be a non-empty string.")
    _req(de is None or (isinstance(de, str) and de.strip() in EFFORT_CHOICES), "'default_effort' must be one of %s." % ", ".join(EFFORT_CHOICES))
    _req(isinstance(ds, bool), "'disable_subagents' must be a boolean.")

    has_models_key, models_list = "models" in data, None
    if has_models_key:
        raw_models = data["models"]
        _req(isinstance(raw_models, list) and bool(raw_models), "'models' must be a non-empty list of model objects.")
        models_list = []
        for idx, item in enumerate(raw_models):
            _req(isinstance(item, dict) and isinstance(item.get("slug"), str) and bool(item["slug"].strip()), "models[%d] must be an object with non-empty string 'slug'." % idx)
            eff, is_def = item.get("efforts"), False if item.get("default") is None else item["default"]
            _req(eff is None or (isinstance(eff, list) and all(isinstance(e, str) and e in EFFORT_CHOICES for e in eff)), "models[%d].efforts contains invalid effort values." % idx)
            _req(isinstance(is_def, bool), "models[%d].default must be a boolean." % idx)
            models_list.append({"slug": item["slug"].strip(), "efforts": list(eff) if eff else [], "default": is_def})

    return {
        "name": profile_name, "path": profile_path, "config_dir": config_dir, "launcher": launcher_argv,
        "required_env": required_env, "unset_env": unset_env, "env": raw_env,
        "default_model": dm.strip() if dm is not None else None,
        "default_effort": de.strip() if de is not None else None,
        "disable_subagents": ds, "has_models_key": has_models_key, "models": models_list,
    }

def resolve_profile_default_model(profile: Optional[Dict[str, Any]]) -> Optional[str]:
    if not profile:
        return None
    if profile.get("default_model"):
        return str(profile["default_model"])
    return next((str(m["slug"]) for m in (profile.get("models") or ()) if m.get("default")), None)

def compute_profile_fingerprint(
    config_dir: str, profile: Dict[str, Any], resolved_env: Dict[str, str],
    launcher_argv: Optional[Sequence[str]] = None,
    child_env: Optional[Dict[str, str]] = None,
    startup_cwd: Optional[str] = None,
) -> str:
    launcher = list(launcher_argv) if launcher_argv else (list(profile["launcher"]) if profile.get("launcher") else [])
    if child_env is not None:
        eff_config_root = resolve_config_dir(child_env, startup_cwd=startup_cwd)
    elif (resolved_env.get("CLAUDE_CONFIG_DIR") or "").strip():
        eff_config_root = os.path.realpath(expand_path_with_env(resolved_env["CLAUDE_CONFIG_DIR"].strip(), resolved_env, startup_cwd))
    else:
        eff_config_root = os.path.realpath(config_dir)
    payload = {
        "config_root": fs_path_fingerprint_token(os.path.realpath(eff_config_root)),
        "launcher": fs_path_fingerprint_token(os.path.realpath(launcher[0])) if launcher else "",
        "launcher_args": [fs_path_fingerprint_token(a) for a in launcher[1:]] if launcher else [],
        "base_url": (resolved_env.get("ANTHROPIC_BASE_URL") or "").strip().rstrip("/"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

def build_child_env(
    parent_env: Dict[str, str], config_dir: str, sandbox: str,
    profile: Optional[Dict[str, Any]] = None, launcher_argv: Optional[Sequence[str]] = None,
    startup_cwd: Optional[str] = None,
) -> Tuple[Dict[str, str], List[str], Optional[str]]:
    """5-step env pipeline: clean -> required_env -> single-pass ${VAR} -> unset_env -> env + CLAUDE_RUN_ACTIVE=1."""
    child_env = {
        k: v for k, v in parent_env.items()
        if not (
            k.upper().startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_", "CLAUDE_CODE_OAUTH_"))
            or _is_fast_mode_enable_key(k)
            or k in STRIP_EXACT_ENV_VARS or k.upper() in STRIP_EXACT_ENV_VARS or GENERIC_CRED_ENV_RE.fullmatch(k)
        )
    }
    if parent_env.get("CLAUDE_CONFIG_DIR", "").strip():
        child_env["CLAUDE_CONFIG_DIR"] = config_dir
    all_proxy = child_env.get("ALL_PROXY") or child_env.get("all_proxy")
    if all_proxy:
        for pk in ("HTTP_PROXY", "HTTPS_PROXY"):
            if not (child_env.get(pk) or child_env.get(pk.lower())):
                child_env[pk] = all_proxy

    extra_secrets, profile_fp, resolved_env = [], None, {}
    if profile is not None:
        pname = profile["name"]
        for req_var in profile.get("required_env", ()):
            val = parent_env.get(req_var)
            if not val:
                raise ClaudeRunError("Profile '%s' requires environment variable '%s' to be set and non-empty." % (pname, req_var), reason="missing_required_env")
            extra_secrets.append(val)
        for env_key, raw_val in (profile.get("env") or {}).items():
            def _sub(m: Any, _ek: str = env_key) -> str:
                vn = m.group(1)
                v = parent_env.get(vn)
                if not v:
                    raise ClaudeRunError("Profile '%s' env.%s references unset or empty '%s'." % (pname, _ek, vn), reason="missing_required_env")
                extra_secrets.append(v)
                try:
                    return decode_cli_text(v)
                except ClaudeRunError:
                    return v
            resolved_env[env_key] = ENV_VAR_REF_RE.sub(_sub, raw_val)
        for key in profile.get("unset_env", ()):
            if key == CLAUDE_ACTIVE_MARKER:
                raise _profile_err(pname, "may not unset %s." % CLAUDE_ACTIVE_MARKER)
            child_env.pop(key, None)
        for k, v in resolved_env.items():
            if k == CLAUDE_ACTIVE_MARKER:
                raise _profile_err(pname, "may not override %s." % CLAUDE_ACTIVE_MARKER)
            if _is_fast_mode_enable_key(k) and _is_truthy_setting(v):
                raise _profile_err(pname, "may not enable Fast mode via env.%s." % k, reason="auth_route_conflict")
            child_env[utf8_text_to_fs(k)] = utf8_text_to_fs(v)
        if child_env.get("CLAUDE_CONFIG_DIR", "").strip():
            child_env["CLAUDE_CONFIG_DIR"] = resolve_config_dir(child_env, startup_cwd=startup_cwd)
        eff_config_dir = resolve_config_dir(child_env, startup_cwd=startup_cwd)
        eff_launcher = list(launcher_argv) if launcher_argv else (list(profile["launcher"]) if profile.get("launcher") else [find_claude_binary(parent_env, startup_cwd=startup_cwd)])
        profile_fp = compute_profile_fingerprint(eff_config_dir, profile, resolved_env, launcher_argv=eff_launcher, child_env=child_env, startup_cwd=startup_cwd)

    if sandbox == "read-only":
        child_env["GIT_OPTIONAL_LOCKS"], child_env["PYTHONDONTWRITEBYTECODE"] = "0", "1"
    child_env[CLAUDE_ACTIVE_MARKER] = "1"
    return child_env, collect_secret_values(extra_secrets, resolved_env, parent_env), profile_fp

def scan_official_settings_conflicts(config_dir: str, cwd: Optional[str] = None) -> None:
    """Static pre-launch scan of settings.json chain for official OAuth mode (never prints values)."""
    candidates = [("user settings", os.path.join(config_dir, "settings.json"))] + (
        [("project settings", os.path.join(cwd, ".claude", "settings.json")), ("project local settings", os.path.join(cwd, ".claude", "settings.local.json"))] if cwd else []
    )
    seen: Set[str] = set()
    for label, path in candidates:
        if not os.path.isfile(path) or os.path.realpath(path) in seen:
            continue
        seen.add(os.path.realpath(path))
        try:
            data = json.loads(read_file_utf8(path))
        except (ClaudeRunError, ValueError) as exc:
            raise ClaudeRunError("Malformed JSON in %s prevents official OAuth verification." % label, reason="auth_route_conflict") from exc
        if not isinstance(data, dict):
            raise ClaudeRunError("Top-level JSON in %s must be an object." % label, reason="auth_route_conflict")
        bad = (
            ("key 'apiKeyHelper' is set" if data.get("apiKeyHelper") else None)
            or next(("key '%s' enables Fast mode" % tk for tk, tv in data.items() if _is_fast_mode_enable_key(str(tk)) and _is_truthy_setting(tv)), None)
            or next((
                "env.%s is set/enabled" % k
                for k, v in (data.get("env") if isinstance(data.get("env"), dict) else {}).items()
                if v is not None and not (isinstance(v, str) and not v.strip())
                and (
                    str(k).upper() in OFFICIAL_CONFLICT_ENV_KEYS
                    or ((str(k).upper().startswith("CLAUDE_CODE_USE_") or _is_fast_mode_enable_key(str(k))) and _is_truthy_setting(v))
                )
            ), None)
        )
        if bad:
            raise ClaudeRunError("Conflicting auth/route or Fast mode configuration in %s: %s." % (label, bad), reason="auth_route_conflict")


# ---------------------------------------------------------------- command builder & state persistence

def sandbox_exceeds_limit(sandbox: str, max_sandbox: Optional[str]) -> bool:
    return max_sandbox is not None and SANDBOX_RANK[sandbox] > SANDBOX_RANK[max_sandbox]


def _parse_optional_port(suffix: str) -> Optional[int]:
    if not _PORT_SUFFIX_RE.match(suffix):
        return None
    port = int(suffix)
    return port if 1 <= port <= 65535 else None


def validate_allow_domain(raw: str) -> str:
    """Validate and normalize a sandbox.network.allowedDomains entry.

    Mirrors Claude Code / sandbox-runtime domain pattern rules: accepts exact
    domains (e.g. 'registry.npmjs.org'), subdomain wildcards with at least two
    labels after '*.' (e.g. '*.npmjs.org'), 'localhost', IPv4, or bracketed
    IPv6 literals, each with an optional ':port' (1-65535). Rejects bare '*',
    overly broad wildcards like '*.com', protocols, paths, and whitespace.
    """
    if not isinstance(raw, str) or not raw:
        raise ValueError("allowed domain must be a non-empty string")
    val = raw.strip()
    if not val or val != raw or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in val):
        raise ValueError("allowed domain must not contain whitespace or control characters: %r" % (raw,))
    if "://" in val or "/" in val or "\\" in val:
        raise ValueError("allowed domain must be a host pattern without protocol or path: %r" % (raw,))

    port_part = ""
    host_raw = val
    if val.startswith("["):
        close = val.find("]")
        if close == -1:
            raise ValueError("unclosed IPv6 bracket in allowed domain: %r" % (raw,))
        inner = val[1:close]
        rest = val[close + 1:]
        if "%" in inner:
            raise ValueError("IPv6 zone ID is not allowed in allowed domain: %r" % (raw,))
        try:
            ip6 = ipaddress.IPv6Address(inner)
        except ValueError as exc:
            raise ValueError("invalid IPv6 literal in allowed domain: %r" % (raw,)) from exc
        if rest:
            if not rest.startswith(":"):
                raise ValueError("invalid trailing characters after IPv6 literal: %r" % (raw,))
            port = _parse_optional_port(rest[1:])
            if port is None:
                raise ValueError("invalid port in allowed domain: %r" % (raw,))
            port_part = ":%d" % port
        return "[%s]%s" % (ip6.compressed, port_part)

    colon_count = val.count(":")
    if colon_count >= 2:
        raise ValueError("IPv6 literals must be bracketed (e.g. '[::1]'): %r" % (raw,))
    if colon_count == 1:
        host_raw, raw_port = val.rsplit(":", 1)
        port = _parse_optional_port(raw_port)
        if port is None:
            raise ValueError("invalid port in allowed domain: %r" % (raw,))
        port_part = ":%d" % port

    host = host_raw.lower()
    if host == "localhost":
        return "localhost" + port_part
    if host.startswith("*."):
        base = host[2:]
        if "*" in base or not base or base.startswith(".") or base.endswith(".") or len(base) > 253:
            raise ValueError("invalid wildcard domain (bare '*' and '*.com' are not allowed; use e.g. '*.example.com'): %r" % (raw,))
        parts = base.split(".")
        if len(parts) < 2 or not all(_DNS_LABEL_RE.match(p) for p in parts) or parts[-1].isdigit():
            raise ValueError("invalid wildcard domain (bare '*' and '*.com' are not allowed; use e.g. '*.example.com'): %r" % (raw,))
        return "*.%s%s" % (base, port_part)
    if "*" in host:
        raise ValueError("invalid wildcard domain (bare '*' and partial wildcards are not allowed; use e.g. '*.example.com'): %r" % (raw,))
    try:
        ip4 = ipaddress.IPv4Address(host)
        return "%s%s" % (str(ip4), port_part)
    except ValueError:
        pass
    if "." not in host or host.startswith(".") or host.endswith(".") or len(host) > 253:
        raise ValueError("invalid domain pattern (expected e.g. 'example.com' or '*.example.com'): %r" % (raw,))
    parts = host.split(".")
    if not all(_DNS_LABEL_RE.match(p) for p in parts):
        raise ValueError("invalid domain label in allowed domain: %r" % (raw,))
    return "%s%s" % (host, port_part)


def normalize_allow_domains(domains: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for item in domains:
        norm = validate_allow_domain(item)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def build_workspace_write_settings(allowed_domains: Sequence[str] = ()) -> Dict[str, Any]:
    sandbox_cfg: Dict[str, Any] = dict(WORKSPACE_WRITE_SETTINGS["sandbox"])
    if allowed_domains:
        sandbox_cfg["network"] = {"allowedDomains": list(allowed_domains)}
    return {"sandbox": sandbox_cfg}


def build_claude_command(
    launcher_argv: Sequence[str], sandbox: str, effort: str, session_id: str,
    is_resume: bool = False, model: Optional[str] = None, max_turns: Optional[int] = None,
    add_dirs: Sequence[str] = (), disable_subagents: bool = False,
    allowed_domains: Sequence[str] = (),
) -> List[str]:
    cmd = list(launcher_argv) + [
        "-p", "--input-format", "stream-json", "--output-format", "stream-json",
        "--verbose", "--replay-user-messages", "--permission-prompts", "none",
        "--permission-mode", SANDBOX_PERMISSION_MODE[sandbox], "--effort", effort,
        "--resume" if is_resume else "--session-id", session_id,
    ]
    if model:
        cmd.extend(["--model", utf8_text_to_fs(model)])
    if max_turns is not None:
        cmd.extend(["--max-turns", str(max_turns)])
    settings_obj = build_workspace_write_settings(allowed_domains) if sandbox == "workspace-write" else (YOLO_SETTINGS if sandbox == "danger-full-access" else None)
    if settings_obj is not None:
        cmd.extend(["--settings", json.dumps(settings_obj, separators=(",", ":"))])
    disallowed = list(READ_ONLY_DISALLOWED_TOOLS) if sandbox == "read-only" else []
    if disable_subagents:
        disallowed.extend(t for t in SUBAGENT_TOOLS if t not in disallowed)
    if disallowed:
        cmd.extend(["--disallowedTools", ",".join(disallowed)])
    for d in add_dirs:
        cmd.extend(["--add-dir", d])
    return cmd

def build_list_models_command(launcher_argv: Sequence[str]) -> List[str]:
    return list(launcher_argv) + ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--permission-prompts", "none"]

def session_meta_path(state_dir: str, session_id: str) -> str: return os.path.join(state_dir, "sessions", "%s.json" % session_id)
def active_meta_path(state_dir: str, session_id: str) -> str: return os.path.join(state_dir, "active", "%s.json" % session_id)
def active_lock_path(state_dir: str, session_id: str) -> str: return os.path.join(state_dir, "active", "%s.lock" % session_id)
def preferred_socket_path(state_dir: str, session_id: str) -> str: return os.path.join(state_dir, "active", "%s.sock" % session_id)
def fallback_socket_dir() -> str: return os.path.join("/tmp", "claude-run-%d" % os.getuid())
def compute_state_hash8(state_dir: str) -> str: return hashlib.sha256(os.fsencode(os.path.realpath(os.path.abspath(os.path.expanduser(state_dir))))).hexdigest()[:8]
def fallback_socket_path(state_dir: str, session_id: str) -> str: return os.path.join(fallback_socket_dir(), "%s-%s.sock" % (compute_state_hash8(state_dir), session_id))

def ensure_state_dirs(state_dir: str) -> None:
    for path in (state_dir, os.path.join(state_dir, "sessions"), os.path.join(state_dir, "active")):
        try:
            if not os.path.lexists(path):
                os.makedirs(path, mode=0o700, exist_ok=True)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise ClaudeRunError("State directory path is not a real directory: %s" % fs_to_utf8_text(path), reason="state_dir_error")
            if st.st_uid != os.getuid():
                raise ClaudeRunError("State directory is not owned by current user: %s" % fs_to_utf8_text(path), reason="state_dir_error")
            if stat.S_IMODE(st.st_mode) != 0o700:
                os.chmod(path, 0o700)
                st = os.lstat(path)
                if stat.S_IMODE(st.st_mode) != 0o700:
                    raise ClaudeRunError("State directory %s could not be restricted to mode 0700 (effective mode %04o)." % (fs_to_utf8_text(path), stat.S_IMODE(st.st_mode)), reason="state_dir_error")
        except ClaudeRunError:
            raise
        except OSError as exc:
            raise ClaudeRunError("Failed to prepare state directory %s: %s" % (fs_to_utf8_text(path), exc), reason="state_dir_error") from exc

def acquire_session_lock(state_dir: str, session_id: str) -> pyzk_file_lock.FileLock:
    """Acquire exclusive non-blocking flock for session_id. Never unlinks .lock."""
    ensure_state_dirs(state_dir)
    lock_path = active_lock_path(state_dir, session_id)
    try:
        return pyzk_file_lock.acquire(lock_path, blocking=False, mode=0o600)
    except pyzk_file_lock.LockBusyError as exc:
        raise ClaudeRunError("Session %s already has an active claude-run turn running; use --steer or wait for it to finish." % session_id, reason="lock_conflict") from exc
    except OSError as exc:
        raise ClaudeRunError("Failed to open session lock %s: %s" % (fs_to_utf8_text(lock_path), exc), reason="state_dir_error") from exc

def release_session_lock(lock: Optional[pyzk_file_lock.FileLock]) -> None:
    if lock is not None:
        with suppress(OSError):
            lock.release()

def load_session_meta(state_dir: str, session_id: str, require_exists: bool = True) -> Optional[Dict[str, Any]]:
    path, disp = session_meta_path(state_dir, session_id), fs_to_utf8_text(session_meta_path(state_dir, session_id))
    if not os.path.exists(path):
        if require_exists:
            raise ClaudeRunError("Session %s is not managed by claude-run (metadata not found at %s)." % (session_id, disp), reason="session_not_found")
        return None
    if not os.path.isfile(path):
        raise ClaudeRunError("Session metadata path is not a regular file: %s" % disp, reason="corrupt_session_meta")
    try:
        data = json.loads(read_file_utf8(path))
    except ValueError as exc:
        raise ClaudeRunError("Session metadata JSON is corrupt (%s): %s" % (disp, exc), reason="corrupt_session_meta") from exc
    if not isinstance(data, dict) or data.get("session_id") != session_id or not isinstance(data.get("cwd"), str) or not data["cwd"] or data.get("sandbox") not in SANDBOX_CHOICES or ("add_dirs" in data and not isinstance(data["add_dirs"], list)):
        raise ClaudeRunError("Session metadata has invalid or mismatched fields in %s." % disp, reason="corrupt_session_meta")
    if "cwd_raw_b64" in data and data["cwd_raw_b64"] is not None:
        decode_persisted_fs_path(data["cwd"], data["cwd_raw_b64"])
    if "add_dirs_raw_b64" in data and data["add_dirs_raw_b64"] is not None:
        raw_list = data["add_dirs_raw_b64"]
        if not isinstance(raw_list, list) or len(raw_list) != len(data.get("add_dirs") or ()):
            raise ClaudeRunError("Session metadata has mismatched add_dirs_raw_b64 in %s." % disp, reason="corrupt_session_meta")
        for idx, b64v in enumerate(raw_list):
            if b64v is not None:
                decode_persisted_fs_path("", b64v)
    return data

def resolve_saved_session_paths(saved: Dict[str, Any]) -> Tuple[str, List[str]]:
    cwd_fs = decode_persisted_fs_path(saved["cwd"], saved.get("cwd_raw_b64"))
    raw_adds = saved.get("add_dirs") or ()
    raw_b64s = saved.get("add_dirs_raw_b64")
    add_dirs_fs: List[str] = []
    for idx, entry in enumerate(raw_adds):
        if not isinstance(entry, str) or not entry:
            raise ClaudeRunError("Corrupt add_dirs entry in saved session metadata.", reason="corrupt_session_meta")
        b64v = raw_b64s[idx] if isinstance(raw_b64s, list) and idx < len(raw_b64s) else None
        add_dirs_fs.append(decode_persisted_fs_path(entry, b64v))
    return cwd_fs, add_dirs_fs

def build_session_meta_json(
    session_id: str, cwd: str, add_dirs: Sequence[str], sandbox: str,
    profile: Optional[str], profile_fingerprint: Optional[str], model: Optional[str], resolved_model: Optional[str], effort: str,
    secrets: Sequence[str] = (),
) -> str:
    safe_resolved_model = sanitize(resolved_model, secrets) if resolved_model is not None else None
    payload: Dict[str, Any] = {
        "schema_version": 1, "session_id": session_id, "cwd": fs_to_utf8_text(cwd),
        "add_dirs": [fs_to_utf8_text(d) for d in add_dirs], "sandbox": sandbox,
        "profile": profile, "profile_fingerprint": profile_fingerprint,
        "model": model, "resolved_model": safe_resolved_model, "effort": effort,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if not _is_strict_utf8_fs(cwd):
        payload["cwd_raw_b64"] = encode_fs_path_b64(cwd)
    if any(not _is_strict_utf8_fs(d) for d in add_dirs):
        payload["add_dirs_raw_b64"] = [None if _is_strict_utf8_fs(d) else encode_fs_path_b64(d) for d in add_dirs]
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

def stage_session_meta(
    state_dir: str, session_id: str, cwd: str, add_dirs: Sequence[str], sandbox: str,
    profile: Optional[str], profile_fingerprint: Optional[str], model: Optional[str], resolved_model: Optional[str], effort: str,
    secrets: Sequence[str] = (),
) -> Tuple[str, str]:
    content = build_session_meta_json(session_id, cwd, add_dirs, sandbox, profile, profile_fingerprint, model, resolved_model, effort, secrets=secrets)
    return stage_atomic_write(session_meta_path(state_dir, session_id), content, create_parents=True)

def save_session_meta(
    state_dir: str, session_id: str, cwd: str, add_dirs: Sequence[str], sandbox: str,
    profile: Optional[str], profile_fingerprint: Optional[str], model: Optional[str], resolved_model: Optional[str], effort: str,
    secrets: Sequence[str] = (),
) -> None:
    content = build_session_meta_json(session_id, cwd, add_dirs, sandbox, profile, profile_fingerprint, model, resolved_model, effort, secrets=secrets)
    atomic_write_text(session_meta_path(state_dir, session_id), content, create_parents=True)

def save_active_meta(state_dir: str, session_id: str, socket_path: str, overrides: Optional[Dict[str, Any]] = None) -> None:
    payload: Dict[str, Any] = {"session_id": session_id, "socket_path": fs_to_utf8_text(socket_path), "pid": os.getpid(), "started_at": time.time()}
    if not _is_strict_utf8_fs(socket_path):
        payload["socket_path_raw_b64"] = encode_fs_path_b64(socket_path)
    if overrides:
        payload["overrides"] = overrides
    atomic_write_text(active_meta_path(state_dir, session_id), json.dumps(payload, ensure_ascii=False) + "\n", create_parents=True)

def remove_active_meta(state_dir: str, session_id: str) -> None:
    with suppress(OSError):
        path = active_meta_path(state_dir, session_id)
        if os.path.lexists(path):
            os.unlink(path)


# ---------------------------------------------------------------- signals & process groups

class SignalController:
    """User-space deferred signal handling + wakeup pipe (never masks signals across Popen)."""

    def __init__(self) -> None:
        self._signum: Optional[int] = None
        self._defer_depth, self._raise_mode, self._installed, self._prev_wakeup_fd = 0, False, False, -1
        self._saved_handlers: Dict[int, Any] = {}
        self._wake_r: Optional[int] = None
        self._wake_w: Optional[int] = None
        self._extra_wake_w: Optional[int] = None
        self._event_q: Optional[queue.Queue] = None
        self._wake_thread: Optional[threading.Thread] = None

    @property
    def signum(self) -> Optional[int]: return self._signum
    def is_cancelled(self) -> bool: return self._signum is not None
    def check_cancelled(self) -> None:
        if self._signum is not None:
            raise CancelledSignal(self._signum)

    def wakeup_read_fd(self) -> Optional[int]:
        return self._wake_r if (self._wake_r is not None and self._wake_thread is None) else None

    @contextmanager
    def wakeup_fd_context(self) -> Iterable[Optional[int]]:
        existing = self.wakeup_read_fd()
        if existing is not None:
            yield existing
            return
        r_fd: Optional[int] = None
        w_fd: Optional[int] = None
        prev = self._extra_wake_w
        try:
            r_fd, w_fd = os.pipe()
            os.set_blocking(w_fd, False)
            self._extra_wake_w = w_fd
            if self._signum is not None:
                with suppress(OSError):
                    os.write(w_fd, b"\x01")
            yield r_fd
        except OSError:
            yield None
        finally:
            self._extra_wake_w = prev
            for fd in (w_fd, r_fd):
                if fd is not None:
                    with suppress(OSError):
                        os.close(fd)

    def poll_wakeup_fd(self) -> None:
        if self._wake_r is None or self._wake_thread is not None:
            return
        with suppress(OSError, ValueError):
            ready, _, _ = select.select([self._wake_r], [], [], 0.0)
            if ready:
                data = os.read(self._wake_r, 64)
                if data and self._signum is None:
                    self._signum = data[0] if data[0] in (signal.SIGINT, signal.SIGTERM) else signal.SIGTERM

    def set_raise_mode(self, enabled: bool) -> None:
        self._raise_mode = enabled
        if enabled and self._defer_depth == 0 and self._signum is not None:
            raise CancelledSignal(self._signum)

    def _handler(self, signum: int, _frame: Any) -> None:
        self._signum = self._signum or signum
        ew = self._extra_wake_w
        if ew is not None:
            with suppress(OSError):
                os.write(ew, b"\x01")
        if self._raise_mode and self._defer_depth == 0:
            raise CancelledSignal(signum)

    def install(self, raise_mode: bool = False) -> None:
        self._raise_mode = raise_mode
        if self._installed:
            return
        try:
            r_fd, w_fd = os.pipe()
            os.set_blocking(w_fd, False)
            self._wake_r, self._wake_w = r_fd, w_fd
            self._prev_wakeup_fd = signal.set_wakeup_fd(w_fd, warn_on_full_buffer=False)
            self._saved_handlers = {sig: signal.signal(sig, self._handler) for sig in (signal.SIGINT, signal.SIGTERM)}
            self._installed = True
        except ValueError:
            self._close_pipe()

    def attach_queue(self, event_q: queue.Queue) -> None:
        self._event_q = event_q
        if self._wake_r is None or self._wake_thread is not None:
            return
        wake_r = self._wake_r
        def _pump() -> None:
            while True:
                try:
                    data = os.read(wake_r, 64)
                except OSError:
                    break
                if not data:
                    break
                if self._signum is None:
                    self._signum = data[0] if data[0] in (signal.SIGINT, signal.SIGTERM) else signal.SIGTERM
                if self._event_q is not None:
                    self._event_q.put(("signal", self._signum))
        self._wake_thread = threading.Thread(target=_pump, name="claude-sig-wakeup", daemon=True)
        self._wake_thread.start()

    @contextmanager
    def defer(self) -> Iterable[None]:
        self._defer_depth += 1
        try:
            yield
        finally:
            self._defer_depth -= 1
            if self._defer_depth == 0 and self._raise_mode and self._signum is not None:
                raise CancelledSignal(self._signum)

    def _close_pipe(self) -> None:
        if self._wake_w is not None:
            with suppress(OSError):
                os.close(self._wake_w)
        if self._wake_thread is not None:
            self._wake_thread.join(timeout=0.5)
        if self._wake_r is not None:
            with suppress(OSError):
                os.close(self._wake_r)
        self._wake_w = self._wake_r = self._wake_thread = None

    def restore(self) -> None:
        self._raise_mode, self._event_q = False, None
        if self._installed:
            for sig, handler in self._saved_handlers.items():
                with suppress(ValueError):
                    signal.signal(sig, handler)
            with suppress(ValueError, OSError):
                signal.set_wakeup_fd(self._prev_wakeup_fd)
            self._saved_handlers.clear()
            self._prev_wakeup_fd, self._installed = -1, False
        self._close_pipe()

def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

def _close_proc_pipes(proc: Optional[subprocess.Popen]) -> None:
    if proc is not None:
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s is not None:
                with suppress(OSError, ValueError):
                    s.close()

def _spawn_claude_proc(cmd: Sequence[str], cwd: str, child_env: Dict[str, str], signal_ctrl: SignalController, err_prefix: str) -> Tuple[subprocess.Popen, int]:
    with signal_ctrl.defer():
        try:
            proc = subprocess.Popen(list(cmd), cwd=cwd, env=child_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, start_new_session=True)
        except OSError as exc:
            raise ClaudeRunError("%s: %s" % (err_prefix, exc), reason="launch_failed") from exc
        try:
            return proc, os.getpgid(proc.pid)
        except OSError:
            return proc, proc.pid

def stop_process_group(proc: Optional[subprocess.Popen], pgid: Optional[int] = None, term_grace: float = STOP_SIGTERM_GRACE, kill_grace: float = STOP_SIGKILL_GRACE) -> Tuple[bool, bool]:
    """Terminate the child process group (SIGTERM -> SIGKILL), confirm group exit, and reap leader.

    Returns (leader_reaped, group_clear).
    """
    if proc is None:
        return True, True
    if pgid is None:
        try:
            pgid = os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError, OSError):
            pgid = proc.pid
    try:
        for sig, wait_sec in ((signal.SIGTERM, term_grace), (signal.SIGKILL, kill_grace)):
            if proc.poll() is not None and not group_alive(pgid):
                return True, True
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, sig)
            end = time.monotonic() + wait_sec
            while time.monotonic() < end:
                if proc.poll() is not None and not group_alive(pgid):
                    return True, True
                time.sleep(0.03)
        if proc.poll() is None:
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
        return (proc.poll() is not None), (not group_alive(pgid))
    finally:
        with suppress(Exception):
            if proc.poll() is not None:
                proc.wait(timeout=0.1)
        _close_proc_pipes(proc)


# ---------------------------------------------------------------- async stdio threads

class WriteItem:
    __slots__ = ("payload", "kind", "record", "steer_req", "state", "is_close")

    def __init__(self, payload: bytes, kind: str = "frame", record: Optional["MessageRecord"] = None, steer_req: Optional["SteerRequest"] = None, is_close: bool = False) -> None:
        self.payload, self.kind, self.record, self.steer_req, self.state, self.is_close = payload, kind, record, steer_req, "queued", is_close


class StdinWriter:
    """Dedicated FIFO writer thread so large stdin writes never block the main loop."""

    def __init__(self, stdin_stream: Any, event_q: queue.Queue, maxsize: int = STDIN_QUEUE_MAXSIZE) -> None:
        self._stream, self._event_q, self._closed_queued, self._lock = stdin_stream, event_q, False, threading.Lock()
        self._q: queue.Queue = queue.Queue(maxsize=maxsize)
        self._thread = threading.Thread(target=self._loop, name="claude-stdin-writer", daemon=True)
        self._thread.start()

    def submit(self, item: WriteItem) -> bool:
        with self._lock:
            if self._closed_queued:
                return False
            if item.is_close:
                self._closed_queued = True
        try:
            self._q.put(item, block=False)
            return True
        except queue.Full:
            return False

    def submit_close(self) -> None:
        if not self.submit(WriteItem(b"", kind="close", is_close=True)):
            with suppress(OSError, ValueError):
                self._stream.close()

    def _mark(self, item: WriteItem, st: str) -> None:
        item.state = st
        if item.record is not None:
            item.record.write_state = st

    def _close_stream(self) -> None:
        with suppress(OSError, ValueError):
            self._stream.close()
        self._event_q.put(("stdin_closed", None))

    def _fail_item(self, item: WriteItem, phase: str, err: str) -> None:
        self._mark(item, "failed_" + phase)
        self._event_q.put(("stdin_write_error", item, phase, err))

    def _drain_pending_as_failed(self, broken: str) -> bool:
        saw_close = False
        while True:
            try:
                rem = self._q.get_nowait()
            except queue.Empty:
                return saw_close
            if rem.is_close:
                saw_close = True
                continue
            self._fail_item(rem, "queued", broken)

    def _loop(self) -> None:
        broken: Optional[str] = None
        cur_item: Optional[WriteItem] = None
        try:
            while True:
                item = self._q.get()
                if item.is_close:
                    self._close_stream()
                    return
                if broken is not None:
                    self._fail_item(item, "queued", broken)
                    continue
                cur_item = item
                self._mark(item, "writing")
                try:
                    view, total = memoryview(item.payload), 0
                    while total < len(item.payload):
                        n = self._stream.write(view[total:])
                        if not n:
                            raise OSError("short write to child stdin")
                        total += n
                    if getattr(self._stream, "flush", None) is not None:
                        self._stream.flush()
                except Exception as exc:
                    broken = str(exc)
                    cur_item = None
                    self._fail_item(item, "writing", broken)
                    if self._drain_pending_as_failed(broken):
                        self._close_stream()
                        return
                    continue
                cur_item = None
                self._mark(item, "written")
                self._event_q.put(("stdin_written", item))
        except Exception as exc:
            err = str(exc)
            if cur_item is not None:
                self._fail_item(cur_item, "writing", err)
            self._drain_pending_as_failed(err)
            self._close_stream()

    def join(self, timeout: float = 1.0) -> None: self._thread.join(timeout=timeout)


class StdoutReader:
    """Strict incremental UTF-8 JSONL reader for Claude stdout protocol stream."""

    def __init__(self, stdout_stream: Any, event_q: queue.Queue) -> None:
        self._stream, self._event_q = stdout_stream, event_q
        self._thread = threading.Thread(target=self._loop, name="claude-stdout-reader", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        decoder, buf = codecs.getincrementaldecoder("utf-8")("strict"), ""
        try:
            while True:
                try:
                    chunk = self._stream.read(65536)
                    if not chunk:
                        buf += decoder.decode(b"", final=True)
                        if buf:
                            self._event_q.put(("protocol_error", "truncated trailing frame without newline at stdout EOF"))
                        break
                    buf += decoder.decode(chunk, final=False)
                except (OSError, UnicodeDecodeError, ValueError) as exc:
                    self._event_q.put(("protocol_error", "stdout stream error: %s" % exc))
                    break
                while "\n" in buf:
                    raw_line, buf = buf.split("\n", 1)
                    line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception as exc:
                        self._event_q.put(("protocol_error", "malformed JSON frame on stdout: %s" % exc))
                        return
                    if not isinstance(obj, dict) or not isinstance(obj.get("type"), str) or not obj["type"]:
                        self._event_q.put(("protocol_error", "stdout JSON frame is not an object with string 'type'"))
                        return
                    self._event_q.put(("frame", obj))
        except Exception as exc:
            self._event_q.put(("protocol_error", "stdout reader error: %s" % exc))
        finally:
            self._event_q.put(("stdout_eof", None))

    def join(self, timeout: float = 1.0) -> None:
        self._thread.join(timeout=timeout)


class StderrReader:
    """Fault-tolerant UTF-8 (errors='replace') draining thread with bounded ring buffer and pre-clip redaction."""

    def __init__(self, stderr_stream: Any, secrets: Sequence[str] = ()) -> None:
        self._stream, self._lock, self._done = stderr_stream, threading.Lock(), threading.Event()
        self._secrets: List[str] = list(secrets)
        self._lines: Deque[str] = deque()
        self._total_chars = 0
        self._thread = threading.Thread(target=self._loop, name="claude-stderr-reader", daemon=True)
        self._thread.start()

    def _append_sanitized(self, safe_line: str) -> None:
        if len(safe_line) > STDERR_RING_MAX_BYTES:
            safe_line = safe_line[-STDERR_RING_MAX_BYTES:]
        with self._lock:
            self._lines.append(safe_line)
            self._total_chars += len(safe_line)
            while (len(self._lines) > STDERR_RING_MAX_LINES or self._total_chars > STDERR_RING_MAX_BYTES) and len(self._lines) > 1:
                self._total_chars -= len(self._lines.popleft())

    def _append(self, line: str) -> None:
        self._append_sanitized(sanitize(line, self._secrets))

    def _loop(self) -> None:
        decoder, buf = codecs.getincrementaldecoder("utf-8")("replace"), ""
        max_sec = max((len(s) for s in self._secrets), default=0)
        tail_keep = max(256, max_sec + 32)
        flush_threshold = max(STDERR_RING_MAX_BYTES, tail_keep * 2)
        cont_mode: Optional[str] = None
        try:
            while True:
                try:
                    chunk = self._stream.read(65536)
                except (OSError, ValueError):
                    break
                if not chunk:
                    buf += decoder.decode(b"", final=True)
                    if cont_mode is not None:
                        buf, cont_mode = _consume_redacted_continuation(buf, cont_mode, self._secrets, max_sec, is_eof=True)
                        if buf.startswith("\r\n"):
                            buf = buf[2:]
                        elif buf.startswith("\n"):
                            buf = buf[1:]
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        self._append(line.rstrip("\r"))
                    if buf:
                        self._append(buf.rstrip("\r\n"))
                    break
                buf += decoder.decode(chunk, final=False)
                if cont_mode is not None:
                    buf, cont_mode = _consume_redacted_continuation(buf, cont_mode, self._secrets, max_sec, is_eof=False)
                    if cont_mode is None:
                        if buf.startswith("\r\n"):
                            buf = buf[2:]
                        elif buf.startswith("\n"):
                            buf = buf[1:]
                if cont_mode is not None:
                    continue
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    self._append(line.rstrip("\r"))
                while cont_mode is None and len(buf) > flush_threshold:
                    target_cut = len(buf) - tail_keep
                    cut = _find_safe_raw_cut(buf, target_cut, tail_keep, self._secrets)
                    if cut <= 0:
                        cut = _find_secret_safe_cut(buf, target_cut, self._secrets)
                    if cut > 0:
                        safe_prefix, cont_mode = _sanitize_chunk(buf[:cut], self._secrets, allow_trailing_open_quote=True)
                        self._append_sanitized(safe_prefix)
                        buf = buf[cut:]
                    else:
                        safe_all, cont_mode = _sanitize_chunk(buf, self._secrets, allow_trailing_open_quote=True)
                        self._append_sanitized(safe_all)
                        buf = ""
                    if cont_mode is not None:
                        buf, cont_mode = _consume_redacted_continuation(buf, cont_mode, self._secrets, max_sec, is_eof=False)
                        if cont_mode is None:
                            if buf.startswith("\r\n"):
                                buf = buf[2:]
                            elif buf.startswith("\n"):
                                buf = buf[1:]
        finally:
            self._done.set()

    def join(self, timeout: float = 1.0) -> None:
        self._done.wait(timeout=timeout)
        self._thread.join(timeout=timeout)

    def diagnostic_lines(self) -> List[str]:
        with self._lock:
            return [ln for ln in self._lines if ln.strip() and not UNRECOGNIZED_MODEL_RE.match(ln.strip())]

    def diagnostic_summary(self, limit: int = 1500, secrets: Optional[Sequence[str]] = None) -> str:
        lines = self.diagnostic_lines()
        if not lines:
            return ""
        eff_secrets = self._secrets if secrets is None else secrets
        return clip_text(sanitize("\n".join(lines), eff_secrets), limit=limit)


# ---------------------------------------------------------------- SteerServer & client

class MessageRecord:
    __slots__ = ("req_id", "wire_uuid", "text", "kind", "write_state", "status")

    def __init__(self, req_id: str, wire_uuid: str, text: str, kind: str) -> None:
        self.req_id, self.wire_uuid, self.text, self.kind, self.write_state, self.status = req_id, wire_uuid, text, kind, "queued", "pending"


class SteerRequest:
    __slots__ = ("req_id", "text", "interrupt", "deadline", "lock", "claimed", "abandoned", "reply_q", "replied")

    def __init__(self, req_id: str, text: str, interrupt: bool, deadline: float) -> None:
        self.req_id, self.text, self.interrupt, self.deadline = req_id, text, interrupt, deadline
        self.lock, self.claimed, self.replied, self.abandoned = threading.Lock(), False, False, threading.Event()
        self.reply_q: queue.Queue = queue.Queue(maxsize=1)

    def reply(self, payload: Dict[str, Any]) -> None:
        with self.lock:
            if self.replied:
                return
            self.replied = True
            with suppress(queue.Full):
                self.reply_q.put_nowait(payload)

def _steer_err(msg: str, retryable: bool = False, **extra: Any) -> Dict[str, Any]:
    return {"ok": False, "error": msg, "retryable": retryable, **extra}

def ensure_safe_fallback_socket_dir() -> str:
    """Ensure /tmp/claude-run-<uid> is a real 0700 directory owned by current UID."""
    short_dir = fallback_socket_dir()
    try:
        if not os.path.lexists(short_dir):
            with suppress(FileExistsError):
                os.mkdir(short_dir, 0o700)
        st = os.lstat(short_dir)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise ClaudeRunError("Unsafe fallback socket directory (symlink or wrong owner): %s" % short_dir, reason="socket_error")
        os.chmod(short_dir, 0o700)
        st = os.lstat(short_dir)
        if stat.S_IMODE(st.st_mode) != 0o700:
            raise ClaudeRunError("Fallback socket directory could not be restricted to mode 0700: %s" % short_dir, reason="socket_error")
    except ClaudeRunError:
        raise
    except OSError as exc:
        raise ClaudeRunError("Failed to prepare fallback socket directory %s: %s" % (short_dir, exc), reason="socket_error") from exc
    return short_dir

def _validate_socket_endpoint(sock_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(sock_path))
    try:
        pst = os.lstat(parent)
    except OSError as exc:
        raise ClaudeRunError("Cannot inspect steer socket directory %s: %s" % (fs_to_utf8_text(parent), exc), reason="socket_error") from exc
    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode) or pst.st_uid != os.getuid() or stat.S_IMODE(pst.st_mode) != 0o700:
        raise ClaudeRunError("Unsafe steer socket directory (must be real 0700 directory owned by current user): %s" % fs_to_utf8_text(parent), reason="socket_error")
    try:
        st = os.lstat(sock_path)
    except OSError as exc:
        raise ClaudeRunError("Cannot inspect steer socket %s: %s" % (fs_to_utf8_text(sock_path), exc), reason="socket_error") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        raise ClaudeRunError("Unsafe steer socket endpoint (must be Unix socket owned by current user): %s" % fs_to_utf8_text(sock_path), reason="socket_error")


def _recv_sock_line(sock: socket.socket, max_bytes: int = MAX_STEER_MESSAGE_BYTES) -> Tuple[bytes, bool]:
    raw = bytearray()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return bytes(raw), False
        raw.extend(chunk)
        if len(raw) > max_bytes:
            return b"", True
        if b"\n" in chunk:
            return bytes(raw).split(b"\n", 1)[0], False


class SteerServer:
    """Per-session Unix domain socket server accepting live --steer and --cancel requests."""

    def __init__(
        self, state_dir: str, session_id: str, handler: Callable[[SteerRequest], Dict[str, Any]],
        secrets: Sequence[str] = (), sandbox: str = "read-only", protected_roots: Sequence[str] = (),
        sid_file: Optional[str] = None, out_file: Optional[str] = None,
        cancel_handler: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        self.state_dir, self.session_id, self.handler = state_dir, session_id, handler
        self.cancel_handler = cancel_handler
        self.secrets, self.sandbox, self.protected_roots = list(secrets), sandbox, list(protected_roots)
        self.sid_file, self.out_file = sid_file, out_file
        self.sock_path: Optional[str] = None
        self._server: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._closed, self._conn_sem = False, threading.Semaphore(16)

    def _bind_path(self, path: str) -> socket.socket:
        if os.path.lexists(path):
            try:
                st = os.lstat(path)
                if not stat.S_ISSOCK(st.st_mode):
                    raise ClaudeRunError("Cannot bind socket: existing path is not a Unix socket: %s" % fs_to_utf8_text(path), reason="socket_error")
                if st.st_uid != os.getuid():
                    raise ClaudeRunError("Cannot remove stale socket owned by another user: %s" % fs_to_utf8_text(path), reason="socket_error")
                os.unlink(path)
            except ClaudeRunError:
                raise
            except OSError as exc:
                raise ClaudeRunError("Failed to remove stale socket %s: %s" % (fs_to_utf8_text(path), exc), reason="socket_error") from exc
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(path)
            os.chmod(path, 0o600)
            srv.listen(8)
            srv.settimeout(0.2)
            return srv
        except Exception:
            srv.close()
            with suppress(OSError):
                if os.path.lexists(path) and stat.S_ISSOCK(os.lstat(path).st_mode):
                    os.unlink(path)
            raise

    def start(self) -> str:
        ensure_state_dirs(self.state_dir)
        preferred = preferred_socket_path(self.state_dir, self.session_id)
        candidates: List[Tuple[str, bool]] = ([(preferred, False)] if len(os.fsencode(preferred)) <= SOCKET_PATH_MAX_BYTES else []) + [(fallback_socket_path(self.state_dir, self.session_id), True)]
        for path, is_fb in candidates:
            if is_fb:
                fb_dir = fallback_socket_dir()
                for target in (self.sid_file, self.out_file):
                    if target and path_is_within_root(target, fb_dir):
                        raise ClaudeRunError("Output/session file (%s) conflicts with fallback socket directory (%s)." % (fs_to_utf8_text(target), fs_to_utf8_text(fb_dir)), reason="path_isolation_conflict")
                if self.sandbox == "read-only":
                    for root in normalize_protected_roots(self.protected_roots):
                        if path_is_within_root(fb_dir, root):
                            raise ClaudeRunError("In read-only mode, fallback socket directory (%s) falls inside protected workspace (%s)." % (fs_to_utf8_text(fb_dir), fs_to_utf8_text(root)), reason="path_isolation_conflict")
                ensure_safe_fallback_socket_dir()
                if len(os.fsencode(path)) > SOCKET_PATH_MAX_BYTES:
                    raise ClaudeRunError("Fallback steer socket path exceeds %d UTF-8 bytes: %s" % (SOCKET_PATH_MAX_BYTES, fs_to_utf8_text(path)), reason="socket_error")
            try:
                self._server, self.sock_path = self._bind_path(path), path
                break
            except OSError as exc:
                if not is_fb and exc.errno in (errno.EOPNOTSUPP, errno.EINVAL):
                    continue
                raise ClaudeRunError("Failed to bind steer socket at %s: %s" % (fs_to_utf8_text(path), exc), reason="socket_error") from exc
        self._thread = threading.Thread(target=self._serve_loop, name="claude-steer-server", daemon=True)
        self._thread.start()
        assert self.sock_path is not None
        return self.sock_path

    def _serve_loop(self) -> None:
        while not self._closed and self._server is not None:
            try:
                conn, _ = self._server.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                break
            if self._closed or not self._conn_sem.acquire(blocking=False):
                with suppress(OSError):
                    if not self._closed:
                        conn.sendall((json.dumps(_steer_err("too many concurrent steer connections", retryable=True)) + "\n").encode("utf-8"))
                    conn.close()
                if self._closed:
                    break
                continue
            threading.Thread(target=self._handle_conn, args=(conn,), name="claude-steer-conn", daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            with conn:
                try:
                    conn.settimeout(STEER_IO_TIMEOUT)
                    raw_line, too_large = _recv_sock_line(conn)
                    if too_large:
                        resp = _steer_err("steer message exceeds 1 MiB limit")
                    else:
                        obj = json.loads(raw_line.decode("utf-8").strip())
                        action = obj.get("action") if isinstance(obj, dict) else None
                        if action == "cancel":
                            if self.cancel_handler is None:
                                resp = _steer_err("invalid steer request action")
                            else:
                                resp = self.cancel_handler(obj)
                        elif action == "steer":
                            if not isinstance(obj.get("text"), str) or not obj["text"].strip():
                                resp = _steer_err("steer text cannot be empty")
                            elif not isinstance(obj.get("interrupt", False), bool):
                                resp = _steer_err("'interrupt' must be a boolean")
                            else:
                                iv = obj.get("interrupt", False)
                                resp = self.handler(SteerRequest(str(uuid.uuid4()), obj["text"], iv, time.monotonic() + (INTERRUPT_ACK_TIMEOUT if iv else STEER_IO_TIMEOUT)))
                        else:
                            resp = _steer_err("invalid steer request action")
                except (UnicodeDecodeError, ValueError) as exc:
                    resp = _steer_err("invalid UTF-8/JSON in steer request: %s" % exc)
                except (socket.timeout, TimeoutError):
                    resp = _steer_err("steer socket read timed out", retryable=True)
                except Exception as exc:
                    resp = _steer_err(str(exc))
                safe_resp = sanitize_json_value(resp, self.secrets)
                with suppress(OSError):
                    conn.settimeout(STEER_IO_TIMEOUT)
                    conn.sendall((json.dumps(safe_resp, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            self._conn_sem.release()

    def close(self) -> None:
        self._closed = True
        if self._server is not None:
            with suppress(OSError):
                self._server.close()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if self.sock_path is not None and os.path.lexists(self.sock_path):
            with suppress(OSError):
                if stat.S_ISSOCK(os.lstat(self.sock_path).st_mode):
                    os.unlink(self.sock_path)
        self._server = self._thread = None

def _norm_endpoint_keys(path: str) -> Set[str]:
    ap = os.path.normpath(os.path.abspath(path))
    par, base = os.path.dirname(ap), os.path.basename(ap)
    rp = os.path.join(os.path.realpath(par), base) if os.path.exists(par) else ap
    return {ap, rp}

def _locate_active_socket(state_dir: str, session_id: str, missing_exit_code: int = EXIT_ERROR, missing_hint: str = "; use --resume instead") -> str:
    expected_list = [preferred_socket_path(state_dir, session_id), fallback_socket_path(state_dir, session_id)]
    expected_keys: Dict[str, str] = {}
    for ep in expected_list:
        for k in _norm_endpoint_keys(ep):
            expected_keys[k] = ep

    ordered_cands: List[str] = []
    if os.path.isfile(active_meta_path(state_dir, session_id)):
        try:
            ameta = json.loads(read_file_utf8(active_meta_path(state_dir, session_id)))
            sp = ameta.get("socket_path") if isinstance(ameta, dict) else None
            if isinstance(sp, str) and sp:
                sp_fs = decode_persisted_fs_path(sp, ameta.get("socket_path_raw_b64"))
                matched = next((expected_keys[k] for k in _norm_endpoint_keys(sp_fs) if k in expected_keys), None)
                if matched is None:
                    raise ClaudeRunError("Active metadata socket_path does not match expected state root/session: %s" % fs_to_utf8_text(sp_fs), reason="socket_error")
                ordered_cands.append(matched)
        except ClaudeRunError:
            raise
        except Exception:
            pass
    for ep in expected_list:
        if ep not in ordered_cands:
            ordered_cands.append(ep)

    for cand in ordered_cands:
        if os.path.lexists(cand):
            _validate_socket_endpoint(cand)
            return cand
    raise ClaudeRunError(
        "No active claude-run turn found for session %s (socket not present)%s." % (session_id, missing_hint),
        reason="no_active_session",
        exit_code=missing_exit_code,
    )


def steer_active_session(
    state_dir: str, session_id: str, message: str, interrupt: bool = False,
    timeout: float = STEER_CLIENT_MAX_TIMEOUT, deadline: Optional[float] = None,
    signal_ctrl: Optional[SignalController] = None,
) -> Dict[str, Any]:
    session_id = validate_session_id(session_id)
    if not isinstance(message, str) or not message.strip():
        raise ClaudeRunError("Steer message cannot be empty.", reason="empty_steer")
    if signal_ctrl is not None:
        signal_ctrl.check_cancelled()
    eff_deadline = time.monotonic() + min(float(timeout), STEER_CLIENT_MAX_TIMEOUT)
    if deadline is not None:
        eff_deadline = min(eff_deadline, deadline)
    if time.monotonic() >= eff_deadline:
        raise TimeoutFailure("Timed out before connecting to active session %s." % session_id)

    sock_path = _locate_active_socket(state_dir, session_id, missing_exit_code=EXIT_ERROR, missing_hint="; use --resume instead")

    payload = (json.dumps({"action": "steer", "text": message, "interrupt": bool(interrupt)}, ensure_ascii=False) + "\n").encode("utf-8")
    sent = False
    wake_fd = signal_ctrl.wakeup_read_fd() if signal_ctrl is not None else None
    raw_line = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            rem = eff_deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutFailure("Timed out before connecting to active session %s." % session_id)
            sock.settimeout(rem)
            sock.connect(sock_path)
            sock.setblocking(False)
            view, total = memoryview(payload), 0
            while total < len(payload):
                if signal_ctrl is not None and signal_ctrl.is_cancelled():
                    sig = signal_ctrl.signum or signal.SIGTERM
                    if sent:
                        unk_msg = "Steer transmission to session %s interrupted by signal %d; delivery status is UNKNOWN." % (session_id, sig)
                        raise ClaudeRunError(unk_msg, reason="steer_delivery_unknown", exit_code=CancelledSignal(sig).exit_code, payload=_steer_err(unk_msg, delivery_unknown=True))
                    raise CancelledSignal(sig)
                rem = eff_deadline - time.monotonic()
                if rem <= 0:
                    if sent:
                        unk_msg = "Steer transmission to session %s timed out mid-write; delivery status is UNKNOWN." % session_id
                        raise ClaudeRunError(unk_msg, reason="steer_delivery_unknown", payload=_steer_err(unk_msg, delivery_unknown=True))
                    raise TimeoutFailure("Timed out sending steer to session %s." % session_id)
                rlist = [wake_fd] if wake_fd is not None else []
                try:
                    r_rdy, w_rdy, _ = select.select(rlist, [sock], [], min(rem, 0.1))
                except InterruptedError:
                    continue
                if wake_fd is not None and wake_fd in r_rdy and signal_ctrl is not None:
                    signal_ctrl.poll_wakeup_fd()
                    continue
                if sock in w_rdy:
                    try:
                        n = sock.send(view[total:])
                    except BlockingIOError:
                        continue
                    if n <= 0:
                        raise OSError("socket send returned 0")
                    sent = True
                    total += n
            raw_buf = bytearray()
            while True:
                if signal_ctrl is not None and signal_ctrl.is_cancelled():
                    sig = signal_ctrl.signum or signal.SIGTERM
                    unk_msg = "Steer transmitted to session %s, but wait for ack interrupted by signal %d; delivery status is UNKNOWN." % (session_id, sig)
                    raise ClaudeRunError(unk_msg, reason="steer_delivery_unknown", exit_code=CancelledSignal(sig).exit_code, payload=_steer_err(unk_msg, delivery_unknown=True))
                rem = eff_deadline - time.monotonic()
                if rem <= 0:
                    unk_msg = "Steer transmitted to session %s, but ack timed out; delivery status is UNKNOWN." % session_id
                    raise ClaudeRunError(unk_msg, reason="steer_delivery_unknown", payload=_steer_err(unk_msg, delivery_unknown=True))
                rlist = [sock] + ([wake_fd] if wake_fd is not None else [])
                try:
                    r_rdy, _, _ = select.select(rlist, [], [], min(rem, 0.1))
                except InterruptedError:
                    continue
                if wake_fd is not None and wake_fd in r_rdy and signal_ctrl is not None:
                    signal_ctrl.poll_wakeup_fd()
                    continue
                if sock in r_rdy:
                    try:
                        chunk = sock.recv(65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        raw_line = bytes(raw_buf)
                        break
                    raw_buf.extend(chunk)
                    if len(raw_buf) > MAX_STEER_MESSAGE_BYTES:
                        raise ClaudeRunError("Steer response from %s exceeded size limit; delivery status is UNKNOWN." % session_id, reason="steer_delivery_unknown")
                    if b"\n" in chunk:
                        raw_line = bytes(raw_buf).split(b"\n", 1)[0]
                        break
    except (ClaudeRunError, CancelledSignal):
        raise
    except (socket.timeout, TimeoutError, OSError) as exc:
        if sent:
            unk_msg = "Steer transmitted to session %s, but ack timed out/dropped (%s); delivery status is UNKNOWN." % (session_id, exc)
            raise ClaudeRunError(unk_msg, reason="steer_delivery_unknown", payload=_steer_err(unk_msg, delivery_unknown=True)) from exc
        raise ClaudeRunError("Failed to connect to active socket for session %s: %s (use --resume if finished)." % (session_id, exc), reason="no_active_session") from exc
    if not raw_line.strip():
        unk_msg = "Connection closed without response after sending steer to %s; delivery status is UNKNOWN." % session_id
        raise ClaudeRunError(unk_msg, reason="steer_delivery_unknown", payload=_steer_err(unk_msg, delivery_unknown=True))
    try:
        resp = json.loads(raw_line.decode("utf-8").strip())
    except (UnicodeDecodeError, ValueError) as exc:
        raise ClaudeRunError("Malformed steer response from %s; delivery status is UNKNOWN: %s" % (session_id, exc), reason="steer_delivery_unknown") from exc
    if not isinstance(resp, dict):
        raise ClaudeRunError("Unexpected non-object steer response from session %s." % session_id, reason="steer_delivery_unknown")
    if not resp.get("ok"):
        raise ClaudeRunError(
            "Steer rejected for session %s: %s" % (session_id, resp.get("error") or "unknown error"),
            reason="steer_delivery_unknown" if resp.get("delivery_unknown") else "steer_rejected",
            payload=resp,
        )
    return resp


def cancel_active_session(
    state_dir: str, session_id: str,
    timeout: float = CANCEL_CLIENT_DEFAULT_TIMEOUT, deadline: Optional[float] = None,
    signal_ctrl: Optional[SignalController] = None,
) -> Dict[str, Any]:
    session_id = validate_session_id(session_id)
    if signal_ctrl is not None:
        signal_ctrl.poll_wakeup_fd()
        signal_ctrl.check_cancelled()
    now = time.monotonic()
    eff_deadline = now + float(timeout)
    if deadline is not None:
        eff_deadline = min(eff_deadline, deadline)
    if now >= eff_deadline:
        raise TimeoutFailure("Timed out before connecting to active session %s." % session_id)

    sock_path = _locate_active_socket(state_dir, session_id, missing_exit_code=EXIT_NO_ACTIVE, missing_hint="")
    rem_initial = max(0.0, eff_deadline - time.monotonic())
    if rem_initial <= 0:
        raise TimeoutFailure("Timed out before connecting to active session %s." % session_id)
    req_obj = {
        "action": "cancel",
        "timeout": round(rem_initial, 3),
        "deadline_epoch": round(time.time() + rem_initial, 3),
    }
    payload = (json.dumps(req_obj, ensure_ascii=False) + "\n").encode("utf-8")
    sent = False
    wake_fd = signal_ctrl.wakeup_read_fd() if signal_ctrl is not None else None
    raw_line = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            rem = eff_deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutFailure("Timed out before connecting to active session %s." % session_id)
            sock.settimeout(rem)
            sock.connect(sock_path)
            sock.setblocking(False)
            view, total = memoryview(payload), 0
            while total < len(payload):
                if signal_ctrl is not None and signal_ctrl.is_cancelled():
                    sig = signal_ctrl.signum or signal.SIGTERM
                    if sent:
                        unk_msg = "Cancel transmission to session %s interrupted by signal %d; cancellation status is UNKNOWN." % (session_id, sig)
                        raise ClaudeRunError(
                            unk_msg, reason="cancel_status_unknown",
                            exit_code=CancelledSignal(sig).exit_code,
                            payload={"ok": False, "action": "cancel", "error": unk_msg, "delivery_unknown": True},
                        )
                    raise CancelledSignal(sig)
                rem = eff_deadline - time.monotonic()
                if rem <= 0:
                    if sent:
                        unk_msg = "Cancel transmission to session %s timed out mid-write; cancellation status is UNKNOWN." % session_id
                        raise ClaudeRunError(
                            unk_msg, reason="cancel_status_unknown",
                            exit_code=EXIT_ERROR,
                            payload={"ok": False, "action": "cancel", "error": unk_msg, "delivery_unknown": True},
                        )
                    raise TimeoutFailure("Timed out sending cancel to session %s." % session_id)
                rlist = [wake_fd] if wake_fd is not None else []
                try:
                    r_rdy, w_rdy, _ = select.select(rlist, [sock], [], min(rem, 0.1))
                except InterruptedError:
                    continue
                if wake_fd is not None and wake_fd in r_rdy and signal_ctrl is not None:
                    signal_ctrl.poll_wakeup_fd()
                    continue
                if sock in w_rdy:
                    try:
                        n = sock.send(view[total:])
                    except BlockingIOError:
                        continue
                    if n <= 0:
                        raise OSError("socket send returned 0")
                    sent = True
                    total += n
            raw_buf = bytearray()
            while True:
                if signal_ctrl is not None and signal_ctrl.is_cancelled():
                    sig = signal_ctrl.signum or signal.SIGTERM
                    unk_msg = "Cancel transmitted to session %s, but wait for ack interrupted by signal %d; cancellation status is UNKNOWN." % (session_id, sig)
                    raise ClaudeRunError(
                        unk_msg, reason="cancel_status_unknown",
                        exit_code=CancelledSignal(sig).exit_code,
                        payload={"ok": False, "action": "cancel", "error": unk_msg, "delivery_unknown": True},
                    )
                rem = eff_deadline - time.monotonic()
                if rem <= 0:
                    unk_msg = "Cancel transmitted to session %s, but ack timed out; cancellation status is UNKNOWN." % session_id
                    raise ClaudeRunError(
                        unk_msg, reason="cancel_status_unknown",
                        exit_code=EXIT_ERROR,
                        payload={"ok": False, "action": "cancel", "error": unk_msg, "delivery_unknown": True},
                    )
                rlist = [sock] + ([wake_fd] if wake_fd is not None else [])
                try:
                    r_rdy, _, _ = select.select(rlist, [], [], min(rem, 0.1))
                except InterruptedError:
                    continue
                if wake_fd is not None and wake_fd in r_rdy and signal_ctrl is not None:
                    signal_ctrl.poll_wakeup_fd()
                    continue
                if sock in r_rdy:
                    try:
                        chunk = sock.recv(65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        raw_line = bytes(raw_buf)
                        break
                    raw_buf.extend(chunk)
                    if len(raw_buf) > MAX_STEER_MESSAGE_BYTES:
                        raise ClaudeRunError("Cancel response from %s exceeded size limit; cancellation status is UNKNOWN." % session_id, reason="cancel_status_unknown")
                    if b"\n" in chunk:
                        raw_line = bytes(raw_buf).split(b"\n", 1)[0]
                        break
    except (ClaudeRunError, CancelledSignal):
        raise
    except (socket.timeout, TimeoutError) as exc:
        if sent:
            unk_msg = "Cancel transmitted to session %s, but ack timed out (%s); cancellation status is UNKNOWN." % (session_id, exc)
            raise ClaudeRunError(
                unk_msg, reason="cancel_status_unknown", exit_code=EXIT_ERROR,
                payload={"ok": False, "action": "cancel", "error": unk_msg, "delivery_unknown": True},
            ) from exc
        raise TimeoutFailure("Timed out connecting to active socket for session %s." % session_id) from exc
    except OSError as exc:
        if sent:
            unk_msg = "Cancel transmitted to session %s, but connection dropped (%s); cancellation status is UNKNOWN." % (session_id, exc)
            raise ClaudeRunError(
                unk_msg, reason="cancel_status_unknown", exit_code=EXIT_ERROR,
                payload={"ok": False, "action": "cancel", "error": unk_msg, "delivery_unknown": True},
            ) from exc
        if exc.errno in (errno.ENOENT, errno.ECONNREFUSED):
            raise ClaudeRunError(
                "No active claude-run turn found for session %s (%s)." % (session_id, exc),
                reason="no_active_session",
                exit_code=EXIT_NO_ACTIVE,
            ) from exc
        raise ClaudeRunError("Failed to connect to active socket for session %s: %s" % (session_id, exc), reason="socket_error", exit_code=EXIT_ERROR) from exc

    if not raw_line.strip():
        unk_msg = "Connection closed without response after sending cancel to %s; cancellation status is UNKNOWN." % session_id
        raise ClaudeRunError(
            unk_msg, reason="cancel_status_unknown", exit_code=EXIT_ERROR,
            payload={"ok": False, "action": "cancel", "error": unk_msg, "delivery_unknown": True},
        )
    try:
        resp = json.loads(raw_line.decode("utf-8").strip())
    except (UnicodeDecodeError, ValueError) as exc:
        raise ClaudeRunError("Malformed cancel response from %s; cancellation status is UNKNOWN: %s" % (session_id, exc), reason="cancel_status_unknown") from exc
    if not isinstance(resp, dict):
        raise ClaudeRunError("Unexpected non-object cancel response from session %s." % session_id, reason="cancel_status_unknown")
    if not resp.get("ok"):
        state = resp.get("state")
        err_text = str(resp.get("error") or "")
        err_low = err_text.lower()
        if state == "already_finishing":
            raise ClaudeRunError(
                "Cannot cancel session %s: %s" % (session_id, err_text or "turn already finishing or finished"),
                reason="already_finishing",
                exit_code=EXIT_NO_ACTIVE,
                payload=resp,
            )
        if "invalid steer request action" in err_low or "unknown action" in err_low:
            raise ClaudeRunError(
                "target runner is an older version that does not support --cancel",
                reason="unsupported_cancel",
                exit_code=EXIT_ERROR,
                payload=resp,
            )
        raise ClaudeRunError(
            "Cancel rejected for session %s: %s" % (session_id, err_text or "unknown error"),
            reason="cancel_rejected",
            exit_code=EXIT_ERROR,
            payload=resp,
        )
    state = resp.get("state")
    if state not in ("cancelling", "already_cancelling"):
        raise ClaudeRunError("Unexpected cancel response state %r from session %s." % (state, session_id), reason="cancel_status_unknown", payload=resp)
    return resp


# ---------------------------------------------------------------- protocol helpers & --list-models

def _safe_int(value: Any) -> int:
    return 0 if isinstance(value, bool) else (value if isinstance(value, int) else (int(value) if isinstance(value, float) and math.isfinite(value) else 0))

def _parse_control_response(frame: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], Any, Any]:
    resp = frame.get("response")
    if isinstance(resp, dict) and ("request_id" in resp or "subtype" in resp):
        return resp.get("request_id"), resp.get("subtype"), resp.get("response"), resp.get("error")
    return frame.get("request_id"), frame.get("subtype"), resp, frame.get("error")

def _extract_startup_failure_reason(frame: Dict[str, Any]) -> Optional[str]:
    resp, err = frame.get("response"), frame.get("error")
    objs = [o for o in (frame, resp, err, resp.get("response") if isinstance(resp, dict) else None, err.get("response") if isinstance(err, dict) else None) if isinstance(o, dict)]
    return next((o["startup_failure_reason"].strip() for o in objs if isinstance(o.get("startup_failure_reason"), str) and o["startup_failure_reason"].strip()), None)

def _sandbox_unavailable_message(detail: str = "", allow_yolo_hint: bool = True) -> str:
    base = "Workspace-write OS sandbox is required but unavailable (sandbox_required_unavailable). On Linux/WSL2, install 'bubblewrap' (bwrap) and 'socat'"
    base = (base + "; or if unsandboxed execution is explicitly authorized, re-run with --yolo.") if allow_yolo_hint else (base + ".")
    return ("%s Detail: %s" % (base, detail)) if detail else base

def _json_frame(obj: Dict[str, Any]) -> bytes: return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
def format_model_line(slug: str, efforts: Sequence[str] = (), is_default: bool = False) -> str:
    return "\t".join([slug] + (["efforts: %s" % ", ".join(efforts)] if efforts else []) + (["[default]"] if is_default else []))

def _normalize_startup_reason(sfr: str) -> str:
    return "sandbox_required_unavailable" if sfr == "sandbox_required_unavailable" else "startup_failed"

def _normalize_result_error_reason(subtype: str) -> str:
    return subtype if subtype in KNOWN_RESULT_ERROR_REASONS else "result_error"

def _is_user_prompt_submit_hook_rejection(frame: Dict[str, Any]) -> bool:
    if frame.get("type") != "system" or frame.get("subtype") != "hook_response":
        return False
    if str(frame.get("hook_event") or "") != "UserPromptSubmit" and "UserPromptSubmit" not in str(frame.get("hook_name") or ""):
        return False
    ec = frame.get("exit_code")
    if isinstance(ec, int) and not isinstance(ec, bool) and ec == 2:
        return True
    outcome = str(frame.get("outcome") or "").strip().lower()
    if outcome in ("block", "blocked", "deny", "denied", "reject", "rejected"):
        return True
    return any(isinstance(o, dict) and (str(o.get("decision") or "").strip().lower() in ("block", "deny") or o.get("continue") is False) for o in (frame, frame.get("hookSpecificOutput")))

def format_profile_static_models(profile: Dict[str, Any]) -> List[str]:
    models = profile.get("models")
    if not isinstance(models, list) or not models:
        raise _profile_err(profile["name"], "static 'models' list is empty or invalid.")
    dm = profile.get("default_model")
    return [format_model_line(m["slug"], m.get("efforts") or (), bool(m.get("default") or (dm and m["slug"] == dm))) for m in models]

def run_list_models_via_initialize(launcher_argv: Sequence[str], child_env: Dict[str, str], cwd: str, timeout: float, signal_ctrl: SignalController, secrets: Sequence[str] = ()) -> List[str]:
    event_q: queue.Queue = queue.Queue()
    signal_ctrl.set_raise_mode(False)
    signal_ctrl.attach_queue(event_q)
    deadline, proc, pgid, sw, sr, er = time.monotonic() + timeout, None, None, None, None, None
    cleaned_up = False
    try:
        proc, pgid = _spawn_claude_proc(build_list_models_command(launcher_argv), cwd, child_env, signal_ctrl, "Failed to launch claude for --list-models")
        signal_ctrl.check_cancelled()
        sw, sr, er = StdinWriter(proc.stdin, event_q), StdoutReader(proc.stdout, event_q), StderrReader(proc.stderr, secrets=secrets)
        init_id = "init-" + str(uuid.uuid4())
        sw.submit(WriteItem(_json_frame({"type": "control_request", "request_id": init_id, "request": {"subtype": "initialize"}}), kind="init"))
        models_raw: Optional[List[Any]] = None
        while True:
            signal_ctrl.check_cancelled()
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutFailure("Timed out after %.1fs waiting for --list-models initialize response." % timeout)
            try:
                ev = event_q.get(timeout=min(rem, 0.2))
            except queue.Empty:
                continue
            if ev[0] == "signal":
                raise CancelledSignal(ev[1])
            if ev[0] == "protocol_error":
                raise ClaudeRunError("Protocol error during --list-models: %s" % sanitize(ev[1], secrets), reason="protocol_error")
            if ev[0] == "stdout_eof":
                break
            if ev[0] != "frame":
                continue
            frame = ev[1]
            sfr = _extract_startup_failure_reason(frame)
            if sfr:
                raise ClaudeRunError("Startup failure during --list-models: %s" % sanitize(sfr, secrets), reason=_normalize_startup_reason(sfr))
            if frame.get("type") == "control_response":
                req_id, subtype, payload, err = _parse_control_response(frame)
                if req_id != init_id:
                    continue
                if subtype != "success" or not isinstance(payload, dict):
                    raise ClaudeRunError("initialize failed during --list-models: %s" % sanitize(err or subtype or "unknown error", secrets), reason="handshake_failed")
                if not isinstance(payload.get("models"), list):
                    raise ClaudeRunError("initialize response missing 'models' list.", reason="protocol_error")
                models_raw = payload["models"]
                break
        if models_raw is None:
            if er is not None:
                er.join(timeout=0.5)
            tail = er.diagnostic_summary(secrets=secrets) if er else ""
            raise ClaudeRunError("claude exited before returning initialize models list." + ((" stderr: " + tail) if tail else ""), reason="handshake_failed")
        lines = [
            format_model_line(
                sanitize(val.strip(), secrets),
                [str(e) for e in (entry.get("supportedEffortLevels") or entry.get("efforts") or ()) if isinstance(e, str) and e in EFFORT_CHOICES],
                bool(entry.get("default") or val.strip() == "default"),
            )
            for entry in models_raw if isinstance(entry, dict)
            for val in (entry.get("value") or entry.get("slug") or entry.get("id"),) if isinstance(val, str) and val.strip()
        ]
        if not lines:
            raise ClaudeRunError("No models returned by claude initialize.", reason="empty_models")
        if sw is not None:
            sw.submit_close()
        leader_reaped, group_clear = stop_process_group(proc, pgid)
        cleaned_up = True
        for worker in (sw, sr, er):
            if worker is not None:
                worker.join(timeout=0.5)
        signal_ctrl.check_cancelled()
        if time.monotonic() >= deadline:
            raise TimeoutFailure("Timed out during --list-models process cleanup.")
        if not (leader_reaped and group_clear):
            raise ClaudeRunError("Failed to confirm child process group cleanup after --list-models.", reason="process_group_cleanup_failed")
        return lines
    finally:
        if not cleaned_up:
            if sw is not None:
                sw.submit_close()
            stop_process_group(proc, pgid)
            for worker in (sw, sr, er):
                if worker is not None:
                    worker.join(timeout=0.5)


# ---------------------------------------------------------------- session state machine

class PendingInterrupt:
    __slots__ = ("req_id", "record", "steer_req", "ack_deadline", "ack_received", "turn_settled", "preserved_queued_uuids", "pre_interrupt_uuids", "settled_uuids")

    def __init__(self, req_id: str, record: MessageRecord, steer_req: SteerRequest, ack_deadline: float, pre_interrupt_uuids: Set[str]) -> None:
        self.req_id, self.record, self.steer_req, self.ack_deadline = req_id, record, steer_req, ack_deadline
        self.ack_received, self.turn_settled = False, False
        self.preserved_queued_uuids: Set[str] = set()
        self.pre_interrupt_uuids, self.settled_uuids = set(pre_interrupt_uuids), set()


class SessionOutcome:
    def __init__(self) -> None:
        self.status, self.reason, self.exit_code, self.error = "error", None, EXIT_ERROR, None
        self.reply_text: Optional[str] = None
        self.resolved_model: Optional[str] = None
        self.sandbox_verified: Optional[str] = None
        self.num_turns = self.bg_tasks_drained = self.steers_applied = 0
        self.tokens: Dict[str, int] = {"input": 0, "cache_creation": 0, "cache_read": 0, "output": 0, "thinking": 0, "total": 0}
        self.session_tokens: Optional[Dict[str, int]] = None
        self.cost_usd: Optional[float] = None
        self.session_ready_published = False
        self.cleanup_complete: Optional[bool] = None


class ClaudeSessionRunner:
    """Single-event-loop bidirectional stream-json session controller."""

    def __init__(
        self, cmd: Sequence[str], cwd: str, child_env: Dict[str, str], session_id: str,
        sandbox: str, profile_name: Optional[str], initial_prompt: str, deadline: float,
        signal_ctrl: SignalController, secrets: Sequence[str],
        on_session_ready: Callable[[Optional[str]], None], stderr_stream: Any = None,
        allow_yolo_hint: bool = True,
    ) -> None:
        self.cmd, self.cwd, self.child_env, self.session_id = list(cmd), cwd, child_env, session_id
        self.sandbox, self.profile_name, self.initial_prompt = sandbox, profile_name, initial_prompt
        self.deadline, self.signal_ctrl, self.secrets = deadline, signal_ctrl, list(secrets)
        self.on_session_ready, self.stderr_stream, self.allow_yolo_hint = on_session_ready, stderr_stream, bool(allow_yolo_hint)
        self.event_q: queue.Queue = queue.Queue()
        self.state, self.accepting_steers = STATE_HANDSHAKING, True
        self._terminal_lock = threading.Lock()
        self._lifecycle_phase = "running"
        self._cancel_reason: Optional[str] = None
        self._cancel_requested_event = threading.Event()
        self._cleanup_lock = threading.Lock()
        self._cleanup_done = False
        self._cleanup_complete: Optional[bool] = None
        self._pending_steer_reqs: List[SteerRequest] = []
        self.proc: Optional[subprocess.Popen] = None
        self.pgid: Optional[int] = None
        self.stdin_writer: Optional[StdinWriter] = None
        self.stdout_reader: Optional[StdoutReader] = None
        self.stderr_reader: Optional[StderrReader] = None
        self.init_req_id, self.outcome, self.ledger = "init-" + str(uuid.uuid4()), SessionOutcome(), {}  # type: Tuple[str, SessionOutcome, Dict[str, MessageRecord]]
        self.unreplayed_uuids, self.unanswered_uuids, self.superseded_by_interrupt, self.seen_result_uuids = set(), set(), set(), set()  # type: Tuple[Set[str], Set[str], Set[str], Set[str]]
        self.queued_steers: Deque[MessageRecord] = deque()
        self.active_bg_tasks, self.seen_bg_tasks = set(), set()  # type: Tuple[Set[Tuple[str, str]], Set[Tuple[str, str]]]
        self.bg_drain_pending = self._bg_milestone_logged = self._stdout_eof_seen = False
        self.handshake_verified = self.init_verified = False
        self.initial_wire_uuid: Optional[str] = None
        self.candidate_reply: Optional[str] = None
        self.pending_interrupt: Optional[PendingInterrupt] = None
        self._turn_thinking_tokens = 0

    def _log_milestone(self, message: str) -> None:
        with suppress(OSError, TimeoutFailure):
            write_stderr_utf8(
                "[claude-run] %s\n" % sanitize(message, self.secrets),
                stream=self.stderr_stream,
                deadline=min(self.deadline, time.monotonic() + STDERR_FAIL_WRITE_TIMEOUT),
            )

    def _safe_steer_err(self, msg: str, retryable: bool = False, **extra: Any) -> Dict[str, Any]:
        return _steer_err(sanitize(msg, self.secrets), retryable=retryable, **extra)

    def _steer_closed_msg(self) -> str:
        return "session cancelling" if self._cancel_requested_event.is_set() else "turn already finished; use --resume instead"

    def _drain_reject_steers(self) -> None:
        kept: List[Any] = []
        msg = self._steer_closed_msg()
        while True:
            try:
                ev = self.event_q.get_nowait()
            except queue.Empty:
                break
            if ev[0] == "steer_request":
                ev[1].reply(_steer_err(msg))
            else:
                kept.append(ev)
        for ev in kept:
            self.event_q.put(ev)

    def handle_cancel_socket(self, _req_obj: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Fast-path cancel handler invoked directly on SteerServer worker thread."""
        trigger = False
        with self._terminal_lock:
            phase = self._lifecycle_phase
            if phase == "running":
                self._lifecycle_phase = "cancelling"
                self._cancel_reason = "cancelled_by_request"
                self.accepting_steers = False
                self._cancel_requested_event.set()
                trigger = True
                resp: Dict[str, Any] = {
                    "ok": True,
                    "action": "cancel",
                    "state": "cancelling",
                    "session_id": self.session_id,
                }
            elif phase in ("cancelling", "cancelled"):
                resp = {
                    "ok": True,
                    "action": "cancel",
                    "state": "already_cancelling",
                    "session_id": self.session_id,
                }
            else:
                resp = {
                    "ok": False,
                    "action": "cancel",
                    "state": "already_finishing",
                    "session_id": self.session_id,
                    "error": "turn already finishing or finished",
                }
        if trigger:
            self.event_q.put(("cancel_request", "cancelled_by_request"))
        return resp

    def mark_finished(self, completed: bool) -> None:
        with self._terminal_lock:
            if self._lifecycle_phase == "finishing":
                self._lifecycle_phase = "completed" if completed else "failed"

    def _ensure_process_group_cleaned(self) -> bool:
        """Single cleanup owner: terminate and confirm process group exit exactly once."""
        with self._cleanup_lock:
            if self._cleanup_done:
                return bool(self._cleanup_complete)
            if self.proc is None:
                self._cleanup_done = True
                self._cleanup_complete = True
                self.outcome.cleanup_complete = True
                return True
            ok = False
            try:
                if self.proc.poll() is not None and (self.pgid is None or not group_alive(self.pgid)):
                    with suppress(Exception):
                        self.proc.wait(timeout=0.1)
                    ok = True
                else:
                    leader_reaped, group_clear = stop_process_group(self.proc, self.pgid)
                    ok = bool(leader_reaped and group_clear)
            finally:
                _close_proc_pipes(self.proc)
                self._cleanup_done = True
                self._cleanup_complete = ok
                self.outcome.cleanup_complete = ok
            return ok

    def handle_steer_socket(self, steer_req: SteerRequest) -> Dict[str, Any]:
        """Called on SteerServer worker thread; hands request to main loop safely."""
        with self._terminal_lock:
            if self._lifecycle_phase in ("cancelling", "cancelled"):
                return _steer_err("session cancelling")
            if not self.accepting_steers or self._lifecycle_phase != "running":
                return _steer_err("turn already finished; use --resume instead")
        self.event_q.put(("steer_request", steer_req))
        try:
            return steer_req.reply_q.get(timeout=max(0.0, steer_req.deadline - time.monotonic()))
        except queue.Empty:
            with steer_req.lock:
                with suppress(queue.Empty):
                    return steer_req.reply_q.get_nowait()
                steer_req.abandoned.set()
                if not steer_req.claimed:
                    return _steer_err("steer request timed out before admission", retryable=True, delivery_unknown=False)
                return _steer_err("steer request timed out after admission; delivery status unknown", delivery_unknown=True)

    def _fail_cancel_request(self) -> None:
        with self._terminal_lock:
            if self._lifecycle_phase == "running":
                self._lifecycle_phase = "cancelling"
            self._cancel_reason = self._cancel_reason or "cancelled_by_request"
            self.accepting_steers = False
            self._cancel_requested_event.set()
        self.state = STATE_FAILED
        self.candidate_reply = None
        self.outcome.status = "cancelled"
        self.outcome.reason = "cancelled_by_request"
        self.outcome.exit_code = EXIT_SIGTERM
        self.outcome.error = "Cancelled by request."
        if self.pending_interrupt is not None:
            self.pending_interrupt.steer_req.reply(_steer_err("session cancelling"))
        self._drain_reject_steers()

    def _fail(self, message: str, reason: str, exit_code: int = EXIT_ERROR, status: str = "error") -> None:
        with self._terminal_lock:
            if self._lifecycle_phase in ("cancelling", "cancelled"):
                cancelled_already = True
            else:
                cancelled_already = False
                if self._lifecycle_phase == "running":
                    self._lifecycle_phase = "failed"
                self.accepting_steers = False
        if cancelled_already:
            self._fail_cancel_request()
            return
        if self.state == STATE_FAILED:
            return
        self.state, self.accepting_steers = STATE_FAILED, False
        self.outcome.status, self.outcome.reason, self.outcome.exit_code, self.outcome.error = status, reason, exit_code, sanitize(message, self.secrets)
        if self.pending_interrupt is not None:
            self.pending_interrupt.steer_req.reply(_steer_err(self.outcome.error))

    def _fail_signal(self, signum: int) -> None:
        exc = CancelledSignal(signum)
        self._fail("Cancelled by signal %d." % signum, reason=exc.reason, exit_code=exc.exit_code, status="cancelled")

    def _send_user_record(self, rec: MessageRecord, steer_req: Optional[SteerRequest] = None) -> None:
        self.ledger[rec.wire_uuid] = rec
        self.unreplayed_uuids.add(rec.wire_uuid)
        self.unanswered_uuids.add(rec.wire_uuid)
        if rec.kind == "initial":
            self.initial_wire_uuid = rec.wire_uuid
        else:
            self.candidate_reply = None
            self.outcome.steers_applied += 1
        frame = _json_frame({"type": "user", "uuid": rec.wire_uuid, "message": {"role": "user", "content": rec.text}, "session_id": self.session_id, "parent_tool_use_id": None})
        assert self.stdin_writer is not None
        if steer_req is not None:
            self._pending_steer_reqs.append(steer_req)
        if not self.stdin_writer.submit(WriteItem(frame, kind="initial" if rec.kind == "initial" else "user", record=rec, steer_req=steer_req)):
            if steer_req is not None:
                steer_req.reply(_steer_err("stdin writer queue saturated or closed", delivery_unknown=False))
                with suppress(ValueError):
                    self._pending_steer_reqs.remove(steer_req)
            self._fail("stdin writer queue saturated or closed", reason="stdin_closed")

    def _flush_queued_steers(self) -> None:
        while self.queued_steers and self.state != STATE_FAILED:
            self._send_user_record(self.queued_steers.popleft())

    def _verify_initialize_gates(self, payload: Dict[str, Any]) -> None:
        expected_perm, cur_perm = SANDBOX_PERMISSION_MODE[self.sandbox], payload.get("current_permission_mode")
        if cur_perm is not None and (not isinstance(cur_perm, str) or cur_perm != expected_perm):
            return self._fail("Permission mode mismatch at initialize: expected '%s', got '%s'." % (expected_perm, cur_perm), reason="permission_mode_mismatch")
        if payload.get("fast_mode_state") is not None and _is_truthy_setting(payload["fast_mode_state"]):
            return self._fail("Fast mode is enabled (fast_mode_state=%r); forbidden by runner policy." % (payload["fast_mode_state"],), reason="auth_route_conflict")
        has_sb = "sandbox_enabled" in payload
        se = payload.get("sandbox_enabled")
        if has_sb and not isinstance(se, bool):
            return self._fail("Invalid non-boolean sandbox_enabled (%r) in initialize response." % (se,), reason="protocol_error")
        if self.sandbox == "workspace-write":
            if has_sb and se is False:
                return self._fail(_sandbox_unavailable_message("initialize reported sandbox_enabled=false.", allow_yolo_hint=self.allow_yolo_hint), reason="sandbox_required_unavailable")
            self.outcome.sandbox_verified = "true" if (has_sb and se is True) else "enforced"
        elif self.sandbox == "danger-full-access":
            if has_sb and se is True:
                return self._fail("Sandbox policy conflict at initialize: --yolo requested unsandboxed execution, but sandbox_enabled=true.", reason="sandbox_policy_conflict")
            self.outcome.sandbox_verified = "disabled"
        else:
            self.outcome.sandbox_verified = "readonly_snapshot"
        if self.profile_name is None and isinstance(payload.get("account"), dict):
            ap, ts = payload["account"].get("apiProvider"), payload["account"].get("tokenSource")
            if isinstance(ap, str) and ap.strip() and ap.strip() != "firstParty":
                self._fail("Official OAuth mode rejected non-firstParty account.apiProvider (%s)." % ap.strip(), reason="auth_route_conflict")
            elif isinstance(ts, str) and ts.strip() and ts.strip().lower() not in ALLOWED_OAUTH_TOKEN_SOURCES:
                self._fail("Official OAuth mode rejected non-OAuth account.tokenSource (%s)." % ts.strip(), reason="auth_route_conflict")

    def _validate_frame_session_id(self, frame: Dict[str, Any], require_present: bool = False) -> bool:
        sid = frame.get("session_id")
        if sid is None:
            if require_present:
                self._fail("Protocol frame missing required 'session_id' (expected %s)." % self.session_id, reason="protocol_error")
                return False
            return True
        if not isinstance(sid, str) or not sid.strip() or sid.strip().lower() != self.session_id.lower():
            self._fail("Protocol frame session_id invalid or mismatch (expected %s, got %r)." % (self.session_id, sid), reason="protocol_error")
            return False
        return True

    def _accumulate_result_stats(self, frame: Dict[str, Any]) -> None:
        self.outcome.num_turns += _safe_int(frame.get("num_turns"))
        usage = frame.get("usage")
        if isinstance(usage, dict):
            t = self.outcome.tokens
            for dst, _, snake in _MODEL_USAGE_FIELDS[:4]:
                t[dst] += _safe_int(usage.get(snake))
            t["thinking"] += _safe_int(usage.get("thinking_tokens")) or self._turn_thinking_tokens
            t["total"] = t["input"] + t["cache_creation"] + t["cache_read"] + t["output"]
        self._turn_thinking_tokens = 0
        mu = frame.get("modelUsage")
        if isinstance(mu, dict) and mu:
            totals = {dst: 0 for dst, _, _ in _MODEL_USAGE_FIELDS}
            for entry in mu.values():
                if isinstance(entry, dict):
                    for dst, camel, snake in _MODEL_USAGE_FIELDS:
                        totals[dst] += _safe_int(entry[camel] if camel in entry else entry.get(snake))
            totals["total"] = totals["input"] + totals["cache_creation"] + totals["cache_read"] + totals["output"]
            self.outcome.session_tokens = totals
        else:
            self.outcome.session_tokens = None
        cost = frame.get("total_cost_usd")
        if self.profile_name is not None:
            self.outcome.cost_usd = None
        elif isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost):
            self.outcome.cost_usd = float(cost)
        else:
            self.outcome.cost_usd = None

    def _extract_result_uuids(self, frame: Dict[str, Any]) -> Tuple[bool, Optional[Set[str]]]:
        if frame.get("user_message_uuids") is not None:
            raw = frame["user_message_uuids"]
            if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
                self._fail("result.user_message_uuids must be a list of non-empty strings.", reason="protocol_error")
                return False, None
            return True, {x.strip().lower() for x in raw}
        if frame.get("user_message_uuid") is not None:
            raw = frame["user_message_uuid"]
            if not isinstance(raw, str) or not raw.strip():
                self._fail("result.user_message_uuid must be a string.", reason="protocol_error")
                return False, None
            return True, {raw.strip().lower()}
        return True, None

    def _settle_result_uuids(self, frame: Dict[str, Any]) -> Tuple[bool, Set[str], Optional[Set[str]]]:
        ok, covered = self._extract_result_uuids(frame)
        if not ok:
            return False, set(), None
        if covered is not None:
            matched: Set[str] = set()
            for u in list(self.unanswered_uuids):
                if u.lower() in covered:
                    self.unanswered_uuids.discard(u)
                    self.unreplayed_uuids.discard(u)
                    matched.add(u)
                    if u in self.ledger:
                        self.ledger[u].status = "answered"
            return True, matched, covered
        if not self.unanswered_uuids:
            return True, set(), None
        if self.unreplayed_uuids or len(self.unanswered_uuids) > 1:
            self._fail("Ambiguous result frame without user_message_uuids while multiple or unreplayed inputs are in flight.", reason="protocol_error")
            return False, set(), None
        only_u = self.unanswered_uuids.pop()
        if only_u in self.ledger:
            self.ledger[only_u].status = "answered"
        return True, {only_u}, None

    def _handle_bg_event(self, frame: Dict[str, Any]) -> None:
        if frame.get("parent_tool_use_id") is not None or frame.get("owned_by_subagent") is True:
            return
        st, key = frame.get("subtype"), (str(frame.get("task_id") or frame.get("id") or ""), str(frame.get("run_id") or ""))
        if st == "task_started" and frame.get("is_backgrounded") is True:
            self.active_bg_tasks.add(key)
        elif st == "background_tasks_changed":
            raw_tasks = frame.get("tasks")
            if not isinstance(raw_tasks, list):
                self._fail("system/background_tasks_changed missing list 'tasks'.", reason="protocol_error")
                return
            self.active_bg_tasks = {
                (str(t.get("task_id") or t.get("id") or ""), str(t.get("run_id") or ""))
                for t in raw_tasks if isinstance(t, dict) and t.get("owned_by_subagent") is not True and str(t.get("status") or "").lower() not in _DONE_TASK_STATUSES
            }
        elif st == "task_notification":
            if str(frame.get("status") or "").lower() in _DONE_TASK_STATUSES or not frame.get("status"):
                self.active_bg_tasks.discard(key)
            return
        else:
            return
        if self.active_bg_tasks:
            self.seen_bg_tasks.update(self.active_bg_tasks)
            self.bg_drain_pending, self.candidate_reply = True, None
            if not self._bg_milestone_logged:
                self._bg_milestone_logged = True
                self._log_milestone("background task active; will wait for drain")

    def _complete_interrupt_if_ready(self) -> None:
        pi = self.pending_interrupt
        if pi is None or not (pi.ack_received and pi.turn_settled):
            return
        preserved_lower = {u.lower() for u in pi.preserved_queued_uuids}
        for u in pi.pre_interrupt_uuids.union(pi.settled_uuids):
            if u.lower() not in preserved_lower:
                self.unreplayed_uuids.discard(u)
                self.unanswered_uuids.discard(u)
                self.superseded_by_interrupt.add(u)
                if u in self.ledger and self.ledger[u].status != "answered":
                    self.ledger[u].status = "superseded_by_interrupt"
        self.candidate_reply, self.pending_interrupt, self.state = None, None, STATE_RUNNING
        self._log_milestone("interrupt settled; sending new instruction")
        self._send_user_record(pi.record)
        if self.state != STATE_FAILED:
            self._flush_queued_steers()

    def _handle_control_response(self, frame: Dict[str, Any]) -> None:
        req_id, subtype, payload, err = _parse_control_response(frame)
        if self.state == STATE_HANDSHAKING and req_id == self.init_req_id:
            if subtype != "success" or not isinstance(payload, dict):
                sfr = _extract_startup_failure_reason(frame)
                if sfr:
                    msg = _sandbox_unavailable_message(str(err or ""), allow_yolo_hint=self.allow_yolo_hint) if sfr == "sandbox_required_unavailable" else ("initialize control_request failed (%s): %s" % (sfr, err or subtype or "unknown"))
                    self._fail(msg, reason=_normalize_startup_reason(sfr))
                else:
                    self._fail("initialize control_request failed: %s" % (err or subtype or "unknown"), reason="handshake_failed")
                return
            self._verify_initialize_gates(payload)
            if self.state != STATE_FAILED:
                self.handshake_verified = True
                self.state = STATE_STARTING
                self._send_user_record(MessageRecord("initial", str(uuid.uuid4()), self.initial_prompt, "initial"))
        elif self.state == STATE_INTERRUPTING and self.pending_interrupt is not None and req_id == self.pending_interrupt.req_id:
            pi = self.pending_interrupt
            if pi.ack_received:
                return
            if subtype != "success":
                msg = sanitize("interrupt control_request rejected: %s" % (err or subtype or "error"), self.secrets)
                pi.steer_req.reply(_steer_err(msg))
                self._fail(msg, reason="interrupt_rejected")
                return
            if not isinstance(payload, dict):
                msg = "interrupt control_response.response must be an object"
                pi.steer_req.reply(_steer_err(msg))
                self._fail(msg, reason="protocol_error")
                return
            preserved: Set[str] = set()
            if "still_queued" in payload:
                sq = payload["still_queued"]
                try:
                    if not isinstance(sq, list) or not all(isinstance(x, str) for x in sq):
                        raise ValueError("not a list of strings")
                    preserved = {str(uuid.UUID(x.strip())) for x in sq}
                except ValueError:
                    msg = "interrupt control_response.still_queued must be a list of valid UUID strings"
                    pi.steer_req.reply(_steer_err(msg))
                    self._fail(msg, reason="protocol_error")
                    return
            pi.preserved_queued_uuids, pi.ack_received = preserved, True
            pi.steer_req.reply({"ok": True, "session_id": self.session_id, "message_uuid": pi.record.wire_uuid, "mode": "hard_interrupt"})
            self._complete_interrupt_if_ready()

    def _is_positive_abort_evidence(self, frame: Dict[str, Any], pi: PendingInterrupt) -> bool:
        if frame.get("subtype") != "error_during_execution" or frame.get("is_error") is not True:
            return False
        ok, covered = self._extract_result_uuids(frame)
        if not ok:
            return False
        pre_lower = {u.lower() for u in pi.pre_interrupt_uuids}
        if covered is not None and len(covered) > 0 and not (covered & pre_lower):
            return False
        if frame.get("terminal_reason") is not None:
            return frame["terminal_reason"] in ("aborted_tools", "aborted_streaming")
        if not (covered and (covered & pre_lower)):
            return False
        if frame.get("interrupted") is True:
            return True
        if str(frame.get("stop_reason") or "").strip().lower() in ("interrupted", "user_interrupted", "aborted_tools", "aborted_streaming"):
            return True
        candidates: List[str] = []
        for key in ("result", "error"):
            val = frame.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val)
            elif val not in (None, ""):
                return False
        errs = frame.get("errors")
        if isinstance(errs, list):
            for item in errs:
                if isinstance(item, str) and item.strip():
                    candidates.append(item)
                elif item not in (None, ""):
                    return False
        elif errs not in (None, ""):
            return False
        if not candidates:
            return False
        return all(_normalize_abort_text(c) in _EXACT_ABORT_TEXTS for c in candidates)

    def _finish_or_flush_steers(self, reply_text: str) -> None:
        self.bg_drain_pending = False
        if self.queued_steers:
            self.state, self.candidate_reply = STATE_RUNNING, None
            self._flush_queued_steers()
        elif self.state not in (STATE_CLOSING, STATE_DONE, STATE_FAILED):
            self.candidate_reply, self.state, self.accepting_steers = reply_text, STATE_CLOSING, False
            if self.stdin_writer is not None:
                self.stdin_writer.submit_close()

    def _handle_result_frame(self, frame: Dict[str, Any]) -> None:
        if frame.get("parent_tool_use_id") is not None or not self._validate_frame_session_id(frame, require_present=True):
            return
        if self.state == STATE_HANDSHAKING or not self.handshake_verified:
            self._fail("Received result frame before completing initialize handshake.", reason="protocol_error")
            return
        f_uuid = frame.get("uuid")
        if isinstance(f_uuid, str) and f_uuid.strip():
            if f_uuid in self.seen_result_uuids:
                return
            self.seen_result_uuids.add(f_uuid)

        subtype, is_error = str(frame.get("subtype") or ""), bool(frame.get("is_error"))
        res_str, num_turns_val = frame["result"] if isinstance(frame.get("result"), str) else "", _safe_int(frame.get("num_turns"))

        if self.state == STATE_INTERRUPTING and self.pending_interrupt is not None:
            pi = self.pending_interrupt
            if not is_error and subtype == "success":
                if not pi.turn_settled:
                    ok, matched, _cov = self._settle_result_uuids(frame)
                    if not ok:
                        return
                    pre_lower = {u.lower() for u in pi.pre_interrupt_uuids}
                    if matched and ({u.lower() for u in matched} & pre_lower):
                        self._accumulate_result_stats(frame)
                        pi.settled_uuids.update(matched)
                        self.candidate_reply, pi.turn_settled = None, True
                        self._complete_interrupt_if_ready()
                return
            if not pi.turn_settled and self._is_positive_abort_evidence(frame, pi):
                ok, covered = self._extract_result_uuids(frame)
                if ok:
                    pi.settled_uuids.update(covered or ())
                    self.candidate_reply, pi.turn_settled = None, True
                    self._complete_interrupt_if_ready()
                return

        if is_error or subtype != "success":
            reason = _normalize_result_error_reason(subtype)
            self._fail("Claude execution failed (%s): %s" % (subtype or reason, res_str or frame.get("error") or frame.get("errors") or reason), reason=reason)
            return

        if self.state == STATE_STARTING or not self.init_verified:
            self._fail("Received result frame before system/init.", reason="protocol_error")
            return

        is_empty = not res_str.strip()
        if num_turns_val == 0 or (self.bg_drain_pending and is_empty):
            if self.state in (STATE_DRAINING_BG, STATE_CLOSING) and self.bg_drain_pending:
                return
            if self.state == STATE_CLOSING:
                return
            ok, matched, _cov = self._settle_result_uuids(frame)
            if not ok or not matched:
                return
            if self.active_bg_tasks or (self.state == STATE_RUNNING and self.bg_drain_pending):
                self.candidate_reply, self.bg_drain_pending, self.state = None, True, STATE_DRAINING_BG
            elif not self.unanswered_uuids and not self.bg_drain_pending:
                self._finish_or_flush_steers("")
            return

        ok, matched, covered = self._settle_result_uuids(frame)
        if not ok:
            return
        is_bg_wakeup = (covered is None or len(covered) == 0) and not self.unanswered_uuids and self.bg_drain_pending
        if not matched and not is_bg_wakeup:
            return

        self._accumulate_result_stats(frame)
        if self.state == STATE_CLOSING:
            if self.active_bg_tasks:
                self.candidate_reply, self.bg_drain_pending = None, True
            elif not is_empty:
                self.candidate_reply, self.bg_drain_pending = res_str, False
        elif self.unanswered_uuids:
            self.candidate_reply = None
        elif self.active_bg_tasks or (self.state == STATE_RUNNING and self.bg_drain_pending and not is_bg_wakeup):
            self.candidate_reply, self.bg_drain_pending, self.state = None, True, STATE_DRAINING_BG
        else:
            self._finish_or_flush_steers(res_str)

    def _handle_frame(self, frame: Dict[str, Any]) -> None:
        sfr = _extract_startup_failure_reason(frame)
        if sfr:
            self._fail(_sandbox_unavailable_message(allow_yolo_hint=self.allow_yolo_hint) if sfr == "sandbox_required_unavailable" else ("Claude startup failed: %s" % sfr), reason=_normalize_startup_reason(sfr))
            return
        ftype = frame.get("type")
        if ftype == "control_response":
            self._handle_control_response(frame)
        elif ftype == "system":
            st = frame.get("subtype")
            if st == "init" and frame.get("parent_tool_use_id") is None and self._validate_frame_session_id(frame, require_present=True):
                if isinstance(frame.get("model"), str) and frame["model"].strip():
                    self.outcome.resolved_model = sanitize(frame["model"].strip(), self.secrets)
                if self.state == STATE_STARTING and self.handshake_verified:
                    try:
                        self.on_session_ready(self.outcome.resolved_model)
                    except ClaudeRunError as exc:
                        self._fail(str(exc), reason=exc.reason, exit_code=exc.exit_code)
                        return
                    self.init_verified = True
                    self.outcome.session_ready_published, self.state = True, STATE_RUNNING
            elif st in ("task_started", "background_tasks_changed", "task_notification") and self._validate_frame_session_id(frame):
                self._handle_bg_event(frame)
            elif st == "hook_response" and frame.get("parent_tool_use_id") is None:
                if self._validate_frame_session_id(frame, require_present=True) and _is_user_prompt_submit_hook_rejection(frame):
                    has_steer = any(u in self.ledger and self.ledger[u].kind != "initial" for u in self.unanswered_uuids)
                    for u in self.unanswered_uuids:
                        if u in self.ledger and (not has_steer or self.ledger[u].kind != "initial"):
                            self.ledger[u].status = "rejected"
                    self._fail("UserPromptSubmit hook rejected/dropped the submitted message.", reason="steer_rejected_by_hook" if has_steer else "prompt_rejected_by_hook")
            elif st == "thinking_tokens" and frame.get("parent_tool_use_id") is None:
                self._turn_thinking_tokens += next((v for k in ("thinking_tokens", "tokens", "count") for v in (_safe_int(frame.get(k)),) if v > 0), 0)
        elif ftype == "user" and frame.get("isReplay") is True and frame.get("parent_tool_use_id") is None:
            if self._validate_frame_session_id(frame, require_present=True) and isinstance(frame.get("uuid"), str) and frame["uuid"].strip():
                norm_u = frame["uuid"].strip().lower()
                for tracked in list(self.unreplayed_uuids):
                    if tracked.lower() == norm_u:
                        self.unreplayed_uuids.discard(tracked)
                        rec = self.ledger.get(tracked)
                        if rec is not None:
                            rec.status = "replayed" if rec.status == "pending" else rec.status
                            if rec.kind != "initial":
                                self.candidate_reply = None
        elif ftype == "result":
            self._handle_result_frame(frame)

    def _handle_steer_request(self, req: SteerRequest) -> None:
        with req.lock:
            if req.abandoned.is_set() or time.monotonic() >= req.deadline:
                return
            req.claimed = True
        if self._cancel_requested_event.is_set():
            return req.reply(_steer_err("session cancelling"))
        if self.state in (STATE_HANDSHAKING, STATE_STARTING):
            return req.reply(_steer_err("session is still starting; retry shortly", retryable=True))
        if not self.accepting_steers or self.state in (STATE_CLOSING, STATE_DONE, STATE_FAILED):
            return req.reply(_steer_err(self._steer_closed_msg()))
        inflight = sum(1 for u in self.unanswered_uuids if u in self.ledger and self.ledger[u].kind != "initial") + len(self.queued_steers) + (1 if self.pending_interrupt else 0)
        if inflight >= MAX_INFLIGHT_STEERS:
            return req.reply(_steer_err("too many in-flight steer messages (limit %d); retry shortly" % MAX_INFLIGHT_STEERS, retryable=True))
        if self.state in (STATE_DRAINING_BG, STATE_INTERRUPTING):
            rec = MessageRecord(req.req_id, str(uuid.uuid4()), req.text, "soft_steer")
            self.queued_steers.append(rec)
            return req.reply({"ok": True, "session_id": self.session_id, "message_uuid": rec.wire_uuid, "mode": "queued_for_bg_drain" if self.state == STATE_DRAINING_BG else "queued_after_interrupt", "status": "accepted_by_host"})
        if self.state != STATE_RUNNING:
            return req.reply(_steer_err("session cannot accept steer in state %s" % self.state))
        if req.interrupt:
            int_id, rec = "int-" + str(uuid.uuid4()), MessageRecord(req.req_id, str(uuid.uuid4()), req.text, "hard_interrupt")
            self.pending_interrupt = PendingInterrupt(int_id, rec, req, min(self.deadline, req.deadline, time.monotonic() + INTERRUPT_ACK_TIMEOUT), set(self.unanswered_uuids))
            self.state = STATE_INTERRUPTING
            self._log_milestone("sending hard interrupt control_request")
            assert self.stdin_writer is not None
            self._pending_steer_reqs.append(req)
            if not self.stdin_writer.submit(WriteItem(_json_frame({"type": "control_request", "request_id": int_id, "request": {"subtype": "interrupt"}}), kind="interrupt", steer_req=req)):
                req.reply(_steer_err("failed to enqueue interrupt control_request"))
                with suppress(ValueError):
                    self._pending_steer_reqs.remove(req)
                self._fail("failed to enqueue interrupt control_request", reason="stdin_closed")
            return
        self._send_user_record(MessageRecord(req.req_id, str(uuid.uuid4()), req.text, "soft_steer"), steer_req=req)

    def _stderr_summary(self) -> str:
        if self.stderr_reader is not None:
            self.stderr_reader.join(timeout=0.5)
            return self.stderr_reader.diagnostic_summary()
        return ""

    def _finalize_on_eof(self) -> None:
        self._stdout_eof_seen = True
        self.accepting_steers = False
        self._drain_reject_steers()
        if self._cancel_requested_event.is_set():
            return self._fail_cancel_request()
        if self.state == STATE_FAILED:
            return
        if self.state != STATE_CLOSING:
            err_sum = self._stderr_summary()
            low, tail = err_sum.lower(), (" stderr: " + err_sum) if err_sum else ""
            if "sandbox_required_unavailable" in err_sum or (self.sandbox == "workspace-write" and ("bubblewrap" in low or "socat" in low or ("sandbox" in low and "unavailable" in low))):
                self._fail(_sandbox_unavailable_message(err_sum, allow_yolo_hint=self.allow_yolo_hint), reason="sandbox_required_unavailable")
            elif SESSION_IN_USE_RE.search(err_sum):
                self._fail(err_sum, reason="session_id_in_use")
            elif self.state == STATE_HANDSHAKING:
                self._fail("claude exited before completing initialize handshake." + tail, reason="startup_failed")
            elif self.state == STATE_DRAINING_BG or self.bg_drain_pending:
                self._fail("claude exited before emitting a non-empty background wakeup result." + tail, reason="bg_drain_incomplete")
            else:
                self._fail(("claude exited unexpectedly (EOF in state %s)." % self.state) + tail, reason="unexpected_eof")
            return

        assert self.proc is not None
        eof_grace_limit = time.monotonic() + EOF_LEADER_WAIT_SECONDS
        wait_limit, rc = min(self.deadline, eof_grace_limit), self.proc.poll()
        while rc is None and time.monotonic() < wait_limit and not self.signal_ctrl.is_cancelled() and not self._cancel_requested_event.is_set():
            self._drain_reject_steers()
            time.sleep(0.03)
            rc = self.proc.poll()
        if self._cancel_requested_event.is_set():
            return self._fail_cancel_request()
        if self.signal_ctrl.is_cancelled():
            return self._fail_signal(self.signal_ctrl.signum or signal.SIGTERM)
        if rc is None:
            now = time.monotonic()
            self._ensure_process_group_cleaned()
            if now >= self.deadline:
                return self._fail("Execution timed out waiting for claude process to exit after stdout EOF.", reason="timeout", exit_code=EXIT_TIMEOUT, status="timeout")
            return self._fail("claude process did not exit within %.1fs after stdout EOF." % EOF_LEADER_WAIT_SECONDS, reason="process_exit_timeout")
        group_clear = self._ensure_process_group_cleaned()
        if self._cancel_requested_event.is_set():
            return self._fail_cancel_request()
        if time.monotonic() >= self.deadline:
            self._fail("Execution timed out during final process cleanup.", reason="timeout", exit_code=EXIT_TIMEOUT, status="timeout")
        elif rc != 0:
            tail = self._stderr_summary()
            self._fail("claude exited with non-zero code %d.%s" % (rc, (" stderr: " + tail) if tail else ""), reason="nonzero_exit")
        elif not group_clear:
            self._fail("Failed to confirm child process group cleanup after exit.", reason="process_group_cleanup_failed")
        elif not (self.handshake_verified and self.init_verified and self.outcome.session_ready_published):
            self._fail("Session ended without completing initialize handshake and system/init.", reason="protocol_error")
        elif self.initial_wire_uuid is None or self.initial_wire_uuid not in self.ledger or self.ledger[self.initial_wire_uuid].status not in ("answered", "superseded_by_interrupt"):
            self._fail("Session ended without settling initial prompt.", reason="protocol_error")
        elif self.unanswered_uuids:
            self._fail("Session ended with %d unanswered message(s)." % len(self.unanswered_uuids), reason="unsettled_messages")
        elif self.bg_drain_pending or self.active_bg_tasks:
            self._fail("Session ended before background task drain completed.", reason="bg_drain_incomplete")
        elif self.candidate_reply is None or not self.candidate_reply.strip():
            self._fail("Session converged with an empty final reply.", reason="empty_reply")
        else:
            with self._terminal_lock:
                if self._lifecycle_phase != "running":
                    cancelled_race = self._lifecycle_phase in ("cancelling", "cancelled")
                else:
                    self._lifecycle_phase = "finishing"
                    self.accepting_steers = False
                    cancelled_race = False
            if cancelled_race:
                self._fail_cancel_request()
                return
            self.outcome.status, self.outcome.reason, self.outcome.exit_code, self.outcome.error = "ok", None, EXIT_OK, None
            self.outcome.reply_text, self.outcome.bg_tasks_drained, self.state = self.candidate_reply, len(self.seen_bg_tasks), STATE_DONE

    def run(self) -> SessionOutcome:
        """Launch claude subprocess and run the state machine until convergence or failure."""
        self.signal_ctrl.set_raise_mode(False)
        self.signal_ctrl.attach_queue(self.event_q)
        wd_stop, wd_thread = threading.Event(), None

        def _watch() -> None:
            while not wd_stop.is_set():
                rem = self.deadline - time.monotonic()
                if rem > 0:
                    wd_stop.wait(min(rem, 0.5))
                    continue
                self.event_q.put(("timeout", None))
                if not wd_stop.wait(1.5):
                    self._ensure_process_group_cleaned()
                return

        try:
            if self._cancel_requested_event.is_set():
                self._fail_cancel_request()
                return self.outcome
            try:
                self.proc, self.pgid = _spawn_claude_proc(self.cmd, self.cwd, self.child_env, self.signal_ctrl, "Failed to launch claude process")
            except ClaudeRunError as exc:
                self._fail(str(exc), reason=exc.reason, exit_code=exc.exit_code)
                return self.outcome
            if self._cancel_requested_event.is_set():
                self._fail_cancel_request()
                return self.outcome
            if self.signal_ctrl.is_cancelled():
                self._fail_signal(self.signal_ctrl.signum or signal.SIGTERM)
                return self.outcome

            wd_thread = threading.Thread(target=_watch, name="claude-watchdog", daemon=True)
            wd_thread.start()
            self.stdin_writer, self.stdout_reader, self.stderr_reader = StdinWriter(self.proc.stdin, self.event_q), StdoutReader(self.proc.stdout, self.event_q), StderrReader(self.proc.stderr, secrets=self.secrets)
            hs_deadline = min(self.deadline, time.monotonic() + HANDSHAKE_TIMEOUT_CAP)
            self.stdin_writer.submit(WriteItem(_json_frame({"type": "control_request", "request_id": self.init_req_id, "request": {"subtype": "initialize"}}), kind="init"))

            while self.state not in (STATE_DONE, STATE_FAILED):
                now, pi = time.monotonic(), self.pending_interrupt
                if self._cancel_requested_event.is_set():
                    self._fail_cancel_request()
                elif self.signal_ctrl.is_cancelled():
                    self._fail_signal(self.signal_ctrl.signum or signal.SIGTERM)
                elif now >= self.deadline:
                    self._fail("Execution timed out.", reason="timeout", exit_code=EXIT_TIMEOUT, status="timeout")
                elif self.state == STATE_HANDSHAKING and now >= hs_deadline:
                    self._fail("Timed out waiting for claude initialize handshake (%.1fs)." % HANDSHAKE_TIMEOUT_CAP, reason="handshake_timeout", exit_code=EXIT_TIMEOUT, status="timeout")
                elif self.state == STATE_INTERRUPTING and pi is not None and not pi.ack_received and now >= pi.ack_deadline:
                    pi.steer_req.reply(_steer_err("Timed out waiting for interrupt control_response."))
                    self._fail("Timed out waiting for interrupt control_response.", reason="interrupt_timeout")
                if self.state == STATE_FAILED:
                    break
                next_wake = min(self.deadline, hs_deadline if self.state == STATE_HANDSHAKING else (pi.ack_deadline if self.state == STATE_INTERRUPTING and pi is not None and not pi.ack_received else self.deadline))
                try:
                    ev = self.event_q.get(timeout=max(0.01, min(0.2, next_wake - now)))
                except queue.Empty:
                    continue
                et = ev[0]
                if et == "cancel_request":
                    self._fail_cancel_request()
                elif et == "signal":
                    self._fail_signal(ev[1])
                elif et == "timeout":
                    self._fail("Execution timed out.", reason="timeout", exit_code=EXIT_TIMEOUT, status="timeout")
                elif et == "protocol_error":
                    self._fail("Protocol error: %s" % ev[1], reason="protocol_error")
                elif et == "frame":
                    self._handle_frame(ev[1])
                elif et == "steer_request":
                    self._handle_steer_request(ev[1])
                elif et == "stdin_written":
                    it = ev[1]
                    if it.kind == "user" and it.steer_req is not None and it.record is not None:
                        it.steer_req.reply({"ok": True, "session_id": self.session_id, "message_uuid": it.record.wire_uuid, "mode": "soft_steer"})
                        with suppress(ValueError):
                            self._pending_steer_reqs.remove(it.steer_req)
                elif et == "stdin_write_error":
                    it, fs, em = ev[1], ev[2], ev[3]
                    unk = fs == "writing"
                    if it.steer_req is not None:
                        it.steer_req.reply(self._safe_steer_err(("stdin write interrupted while writing; delivery status is UNKNOWN: %s" if unk else "stdin closed before steer could be written: %s") % em, delivery_unknown=unk))
                        with suppress(ValueError):
                            self._pending_steer_reqs.remove(it.steer_req)
                    if self.state not in (STATE_CLOSING, STATE_DONE, STATE_FAILED) and not (self.state in (STATE_HANDSHAKING, STATE_STARTING) and it.kind in ("init", "initial")):
                        self._fail("Failed writing to claude stdin (%s): %s" % (fs, em), reason="stdin_write_error")
                elif et == "stdout_eof":
                    self._finalize_on_eof()
                    break

            self.outcome.bg_tasks_drained = len(self.seen_bg_tasks)
            return self.outcome
        finally:
            self.accepting_steers = False
            wd_stop.set()
            cleanup_ok = self._ensure_process_group_cleaned()
            self.outcome.bg_tasks_drained = len(self.seen_bg_tasks)
            if self._cancel_requested_event.is_set():
                with self._terminal_lock:
                    self._lifecycle_phase = "cancelled"
                if cleanup_ok:
                    self.outcome.status = "cancelled"
                    self.outcome.reason = "cancelled_by_request"
                    self.outcome.exit_code = EXIT_SIGTERM
                    self.outcome.error = "Cancelled by request."
                    self.outcome.cleanup_complete = True
                else:
                    self.outcome.status = "cancelled"
                    self.outcome.reason = "process_group_cleanup_failed"
                    self.outcome.exit_code = EXIT_ERROR
                    self.outcome.error = "Cancelled by request (cancelled_by_request), but failed to confirm child process group cleanup."
                    self.outcome.cleanup_complete = False
            elif self.state == STATE_DONE and not cleanup_ok:
                with self._terminal_lock:
                    self._lifecycle_phase = "failed"
                self.state = STATE_FAILED
                self.outcome.status = "error"
                self.outcome.reason = "process_group_cleanup_failed"
                self.outcome.exit_code = EXIT_ERROR
                self.outcome.error = "Failed to confirm child process group cleanup."
                self.outcome.cleanup_complete = False
            if self.stdin_writer is not None:
                self.stdin_writer.submit_close()
                self.stdin_writer.join(timeout=0.5)
            close_msg = self._steer_closed_msg()
            if self.pending_interrupt is not None:
                self.pending_interrupt.steer_req.reply(self._safe_steer_err("session cancelling" if self._cancel_requested_event.is_set() else (self.outcome.error or "session ended before interrupt settled")))
            while True:
                try:
                    pev = self.event_q.get_nowait()
                except queue.Empty:
                    break
                if pev[0] == "steer_request":
                    pev[1].reply(_steer_err(close_msg))
                elif pev[0] == "stdin_write_error":
                    it, fs, em = pev[1], pev[2], pev[3]
                    unk = fs == "writing"
                    if it.steer_req is not None:
                        it.steer_req.reply(self._safe_steer_err(("stdin write interrupted while writing; delivery status is UNKNOWN: %s" if unk else "stdin closed before steer could be written: %s") % em, delivery_unknown=unk))
                elif pev[0] == "stdin_written":
                    it = pev[1]
                    if it.kind == "user" and it.steer_req is not None:
                        it.steer_req.reply(_steer_err("stdin write completed as host exited; delivery status is UNKNOWN", delivery_unknown=True))
            for pending_req in list(self._pending_steer_reqs):
                pending_req.reply(_steer_err(close_msg))
            self._pending_steer_reqs.clear()
            for worker in (self.stdout_reader, self.stderr_reader, wd_thread):
                if worker is not None:
                    worker.join(timeout=0.5)
