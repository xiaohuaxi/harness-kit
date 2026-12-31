#!/usr/bin/env python3
"""ACP (Agent Client Protocol) runtime core for agy_run.py.

Drives ``agy acp`` over stdio JSON-RPC in its own process group, supporting:
  - Immediate session creation/resumption and ``AGY_SESSION_ID`` publication
  - Model short-name / full-slug and reasoning effort configuration
  - Live mid-turn steering through a local Unix domain socket (``SteerServer``)
  - Automatic convergence wait when ``run_command`` exceeds ``WaitMsBeforeAsync``
    (10s max) and moves to agy's internal background task queue

Standard library only.
"""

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
import threading
import time
import uuid
from pathlib import Path

from _vendor import policy_guard
from _vendor.py_zerokit import atomic_io as pyzk_atomic_io
from _vendor.py_zerokit import file_lock as pyzk_file_lock

DEFAULT_AGY_BIN = "agy"
DELEGATE_MARKER = "AGY_RUN_ACTIVE"
ACTIVE_MARKERS = ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE")
FALSY_STRINGS = frozenset({"", "0", "false", "no", "off"})
SOCKET_PATH_MAX_BYTES = 95

# Environment handed to agy. A strict whitelist keeps GEMINI_API_KEY and
# AGY_LLM_GATEWAY_* out so runs stay on the user's subscription login.
ENV_KEEP = {
    "HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR", "TERM",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "AGY_MAX_AGENT_DEPTH", "AGY_CLI_AUTO_COMPACT_OVERRIDE",
}

SENSITIVE_ENV_KEY_RE = re.compile(
    r"(?:API_?KEY|ACCESS_KEY|SECRET_ACCESS_KEY|SECRET_KEY|PRIVATE_KEY|"
    r"AUTH_TOKEN|ACCESS_TOKEN|OAUTH_TOKEN|REFRESH_TOKEN|TOKEN|SECRET|"
    r"PASSWORD|PASSWD|CREDENTIAL)",
    re.IGNORECASE,
)

INTERNAL_TOOLS = frozenset({"manage_task", "finish", "enter_plan_mode", "exit_plan_mode"})
STOP_GRACE = 5.0

ACTION_TOOLS = {
    "read_file": ("view_file", "list_dir", "grep_search", "find_by_name", "read_file"),
    "write_file": (
        "write_to_file", "replace_file_content", "multi_replace_file_content",
        "notebook_edit", "write_file", "edit_file",
    ),
    "command": ("run_command",),
    "read_url": ("read_url_content",),
    "mcp": ("call_mcp_tool",),
}

EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<effort>low|medium|high|xhigh|max)\Z")
ORCHESTRATOR_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])orchestrator(?![A-Za-z0-9])", re.IGNORECASE)
AGY_FALLBACK_DIRS = (Path("/usr/local/bin"), Path("/opt/homebrew/bin"))


class AgyError(Exception):
    """A user-facing failure; ``kind`` selects the process exit code."""

    def __init__(self, message, kind="error", payload=None, meta_info=None):
        super().__init__(message)
        self.kind = kind
        self.payload = payload
        self.meta_info = meta_info


class Cancelled(BaseException):
    """SIGINT/SIGTERM arrived; unwinds past normal error handling."""

    def __init__(self, signum, meta_info=None):
        super().__init__(signum)
        self.signum = signum
        self.meta_info = meta_info


def raise_cancelled(signum, _frame):
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)
    raise Cancelled(signum)


def is_truthy_env(value):
    return value is not None and str(value).strip().lower() not in FALSY_STRINGS


def fs_to_utf8_text(path):
    text = str(path)
    try:
        raw = os.fsencode(text)
    except UnicodeEncodeError:
        return text
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def utf8_text_to_fs(text):
    s = str(text)
    try:
        return os.fsdecode(s.encode("utf-8"))
    except UnicodeEncodeError:
        return s


def decode_cli_text(value):
    if value is None:
        return None
    try:
        return os.fsencode(value).decode("utf-8")
    except UnicodeEncodeError:
        return value
    except UnicodeDecodeError as exc:
        raise AgyError(f"invalid UTF-8 byte sequence in CLI argument: {exc}") from exc


def read_stdin_utf8(stream):
    buf = getattr(stream, "buffer", None)
    if buf is None:
        return stream.read()
    try:
        return buf.read().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AgyError(f"stdin is not valid UTF-8: {exc}") from exc
    except OSError as exc:
        raise AgyError(f"failed to read stdin: {exc}") from exc


def _write_utf8(stream, text, errors):
    if stream is None:
        return
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        buf.write(text.encode("utf-8", errors=errors))
        buf.flush()
    else:
        stream.write(text)
        stream.flush()


def write_stdout_utf8(stream, text):
    _write_utf8(stream, text, errors="strict")


def write_stderr_utf8(stream, text):
    _write_utf8(stream, text, errors="replace")


def silence_broken_std_stream(stream):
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


def _secret_variants(value):
    out = [value]
    try:
        decoded = decode_cli_text(value)
        if decoded and decoded not in out:
            out.append(decoded)
    except AgyError:
        pass
    return out


def collect_secret_values(environment=None, extra_secrets=()):
    env = os.environ if environment is None else environment
    candidates = list(extra_secrets)
    for k, v in env.items():
        if isinstance(v, str) and SENSITIVE_ENV_KEY_RE.search(k):
            candidates.append(v)
    expanded = set()
    for raw in candidates:
        if isinstance(raw, str):
            for variant in _secret_variants(raw):
                if len(variant) >= 6:
                    expanded.add(variant)
    return sorted(expanded, key=len, reverse=True)


def sanitize(text, secrets=()):
    return policy_guard.redact_secrets(text, extra_secrets=secrets, env={})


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


def _summarize_error_value(val, env=None, secrets=()):
    if val is None:
        return ""
    if isinstance(val, str):
        return policy_guard.redact_secrets(val, extra_secrets=secrets, env=env)
    if isinstance(val, dict):
        raw_msg = val.get("message")
        if isinstance(raw_msg, str) and raw_msg.strip():
            return policy_guard.redact_secrets(raw_msg.strip(), extra_secrets=secrets, env=env)
        raw_det = val.get("detail")
        if isinstance(raw_det, str) and raw_det.strip():
            return policy_guard.redact_secrets(raw_det.strip(), extra_secrets=secrets, env=env)
    san, _ = policy_guard.sanitize_raw_error(val, extra_secrets=secrets, env=env)
    if isinstance(san, dict):
        msg = san.get("message") or san.get("detail")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return policy_guard.dumps_single_line_json(san)


def clip(text, limit=1500):
    text = str(text)
    return text if len(text) <= limit else "..." + text[-limit:]


def home_dir(environment=None):
    env = os.environ if environment is None else environment
    home = env.get("HOME")
    return Path(home) if home else Path.home()


def expand_path_with_env(raw_path, environment=None, base_dir=None):
    text = str(raw_path)
    home = str(home_dir(environment))
    if text == "~":
        path = home
    elif text.startswith("~/"):
        path = os.path.join(home, text[2:])
    else:
        path = os.path.expanduser(text)
    if not os.path.isabs(path):
        anchor = os.getcwd() if base_dir is None else str(base_dir)
        path = os.path.join(anchor, path)
    return os.path.normpath(path)


def _abs_search_path(raw_path, anchor):
    if raw_path is None:
        return ""
    base = os.path.abspath(str(anchor))
    return os.pathsep.join(
        os.path.normpath(entry) if os.path.isabs(entry) else os.path.normpath(os.path.join(base, entry or "."))
        for entry in raw_path.split(os.pathsep)
    )


def _verify_exec_file(candidate, anchor):
    if not candidate:
        return None
    abs_cand = os.path.normpath(candidate if os.path.isabs(candidate) else os.path.join(anchor, candidate))
    if os.path.isabs(abs_cand) and os.path.isfile(abs_cand) and os.access(abs_cand, os.X_OK):
        return abs_cand
    return None


def find_agy_binary(environment=None, startup_cwd=None):
    env = os.environ if environment is None else environment
    anchor = os.path.abspath(os.getcwd() if startup_cwd is None else str(startup_cwd))
    search_path = _abs_search_path(env.get("PATH"), anchor)
    custom = (env.get("AGY_BIN") or "").strip()
    if custom:
        if os.sep in custom or (os.altsep and os.altsep in custom) or custom.startswith("~"):
            expanded = expand_path_with_env(custom, env, base_dir=anchor)
            found = _verify_exec_file(expanded, anchor)
        else:
            raw_found = shutil.which(custom, path=search_path)
            found = _verify_exec_file(raw_found, anchor) if raw_found else None
        if found:
            return found
        raise AgyError(f"AGY_BIN is not an executable file: {fs_to_utf8_text(custom)}")

    raw_found = shutil.which("agy", path=search_path)
    found = _verify_exec_file(raw_found, anchor) if raw_found else None
    if found:
        return found

    home = home_dir(env)
    candidates = [home / ".local" / "bin" / "agy"] + [d / "agy" for d in AGY_FALLBACK_DIRS]
    for candidate in candidates:
        found = _verify_exec_file(str(candidate), anchor)
        if found:
            return found
    raise AgyError(f"{DEFAULT_AGY_BIN} not found on PATH (Antigravity CLI)")


def agy_bin(environment=None, startup_cwd=None):
    return find_agy_binary(environment=environment, startup_cwd=startup_cwd)


def agy_env(extra=None, environment=None, startup_cwd=None):
    src = os.environ if environment is None else environment
    env = {k: v for k, v in src.items() if k in ENV_KEEP or k.startswith("LC_")}
    all_proxy = env.get("ALL_PROXY") or env.get("all_proxy")
    if all_proxy:
        if not (env.get("HTTP_PROXY") or env.get("http_proxy")):
            env["HTTP_PROXY"] = all_proxy
        if not (env.get("HTTPS_PROXY") or env.get("https_proxy")):
            env["HTTPS_PROXY"] = all_proxy
    env[DELEGATE_MARKER] = "1"
    env.update(extra or {})
    if "PATH" in env:
        anchor = os.path.abspath(os.getcwd() if startup_cwd is None else str(startup_cwd))
        if env["PATH"] is None:
            env.pop("PATH", None)
        else:
            env["PATH"] = _abs_search_path(env["PATH"], anchor)
    return env


SID_WAIT_CAP_SECONDS = 3.0
SID_WAIT_POLL_SECONDS = 0.1


def validate_session_id(value):
    try:
        return str(uuid.UUID(str(value).strip()))
    except (AttributeError, TypeError, ValueError) as exc:
        raise AgyError(f"invalid session UUID: {value!r}") from exc


def _read_session_id_path(path, candidate_display):
    if path.is_dir():
        raise AgyError(f"session ID path is a directory, not a file: {candidate_display}")
    if not path.is_file():
        raise AgyError(f"session ID path is not a regular file: {candidate_display}")
    try:
        content = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        raise AgyError(f"failed to read session ID file {fs_to_utf8_text(path)}: {exc}") from exc
    if not content:
        raise AgyError(f"session ID file {candidate_display} is empty (expected a valid session UUID)")
    try:
        return str(uuid.UUID(content))
    except ValueError as exc:
        raise AgyError(
            f"session ID file {candidate_display} does not contain a valid session UUID"
        ) from exc


def resolve_session_id_arg(
    value,
    environment=None,
    startup_cwd=None,
    wait_timeout=0.0,
    missing_kind="error",
):
    candidate = str(value or "").strip()
    if not candidate:
        raise AgyError("invalid session UUID or path: ''")
    if "/" not in candidate and "\\" not in candidate:
        try:
            return str(uuid.UUID(candidate))
        except ValueError:
            pass

    expanded = expand_path_with_env(candidate, environment=environment, base_dir=startup_cwd)
    path = Path(expanded)
    cand_disp = fs_to_utf8_text(candidate)
    looks_like_path = (
        os.path.lexists(expanded)
        or "/" in candidate
        or "\\" in candidate
        or candidate.startswith("~")
        or candidate.startswith(".")
        or candidate.lower().endswith(".sid")
    )
    if not looks_like_path:
        raise AgyError(f"invalid session UUID or path: {cand_disp!r}")

    if os.path.lexists(expanded):
        return _read_session_id_path(path, cand_disp)

    wait_sec = float(wait_timeout or 0.0)
    if math.isfinite(wait_sec) and wait_sec > 0.0:
        deadline = time.monotonic() + min(SID_WAIT_CAP_SECONDS, wait_sec)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            time.sleep(min(SID_WAIT_POLL_SECONDS, rem))
            if os.path.lexists(expanded):
                return _read_session_id_path(path, cand_disp)

    raise AgyError(
        f"session ID file not ready or no active session found at {cand_disp}",
        kind=missing_kind,
    )


def atomic_write(path, text):
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    pyzk_atomic_io.atomic_write_text(target, text, mode=0o600)


# ---------------------------------------------------------------- agent files

def agent_markdown(name, description, tools, inherit, body):
    """Markdown custom agent as agy reads it (frontmatter + system prompt body)."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise ValueError(f"bad agent name {name!r}")
    lines = [
        "---",
        f"name: {name}",
        "description: " + json.dumps(description),
        "inheritCustomizations: " + ("true" if inherit else "false"),
        "excludeDefaultComponents: " + ("false" if inherit else "true"),
        "subagent: false",
        "tools: [" + ", ".join(tools) + "]",
        "---",
        body.rstrip("\n"),
        "",
    ]
    return "\n".join(lines)


def parse_agent_frontmatter(text):
    """Minimal reader for the frontmatter written by agent_markdown (tests, checks)."""
    if not text.startswith("---\n"):
        raise ValueError("no frontmatter")
    head = text[4:].split("\n---\n", 1)[0]
    out = {}
    for line in head.splitlines():
        key, _, value = line.partition(":")
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            out[key.strip()] = [v.strip() for v in value[1:-1].split(",") if v.strip()]
        elif value in ("true", "false"):
            out[key.strip()] = value == "true"
        else:
            out[key.strip()] = value.strip('"')
    return out


# ---------------------------------------------------------------- process & signals

def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _close_proc_pipes(proc, skip_streams=()):
    skip_ids = {id(s) for s in skip_streams if s is not None}
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None and id(stream) not in skip_ids:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def stop_group(proc, grace=STOP_GRACE, pgid=None, raise_on_failure=True, close_pipes=True):
    """SIGINT first, then SIGTERM, then SIGKILL across the child session group.

    Returns True when the child and its process group have exited, False otherwise
    (when ``raise_on_failure=False``).
    """
    if proc is None:
        return True
    try:
        if pgid is None:
            try:
                pgid = os.getpgid(proc.pid)
            except (ProcessLookupError, PermissionError):
                pgid = proc.pid
        for sig, wait in ((signal.SIGINT, grace), (signal.SIGTERM, 3.0), (signal.SIGKILL, 5.0)):
            if proc.poll() is not None and not group_alive(pgid):
                return True
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if proc.poll() is not None and not group_alive(pgid):
                    return True
                time.sleep(0.05)
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        cleaned = proc.poll() is not None and not group_alive(pgid)
        if not cleaned and raise_on_failure:
            raise AgyError(f"could not stop agy process group {pgid}")
        return cleaned
    finally:
        try:
            if proc.poll() is not None:
                proc.wait(timeout=0.1)
        except Exception:
            pass
        if close_pipes:
            _close_proc_pipes(proc)


class signals_ignored:
    """Ignore SIGINT/SIGTERM inside the block (main thread only); restore afterwards."""

    def __enter__(self):
        self.saved = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self.saved[sig] = signal.signal(sig, signal.SIG_IGN)
            except ValueError:
                pass
        return self

    def __exit__(self, *exc):
        for sig, handler in self.saved.items():
            signal.signal(sig, handler)


class signals_held:
    """Hold SIGINT/SIGTERM during Popen start; release() re-raises any queued signal."""

    def __enter__(self):
        self.saved, self.pending = {}, []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self.saved[sig] = signal.signal(sig, lambda signum, _f: self.pending.append(signum))
            except ValueError:
                pass
        return self

    def __exit__(self, *exc):
        for sig, handler in self.saved.items():
            signal.signal(sig, handler)

    def release(self):
        pending, self.pending = self.pending, []
        for sig in dict.fromkeys(pending):
            signal.raise_signal(sig)


# ---------------------------------------------------------------- locks & steer socket

def _ensure_private_dir(path, label="directory"):
    p = str(path)
    try:
        if not os.path.lexists(p):
            os.makedirs(p, mode=0o700, exist_ok=True)
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise AgyError(f"unsafe {label} (symlink or not a directory): {fs_to_utf8_text(p)}")
        if st.st_uid != os.getuid():
            raise AgyError(f"unsafe {label} ownership (not owned by current user): {fs_to_utf8_text(p)}")
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(p, 0o700)
            st = os.lstat(p)
            if stat.S_IMODE(st.st_mode) != 0o700:
                raise AgyError(
                    f"{label} could not be restricted to mode 0700: {fs_to_utf8_text(p)}"
                )
    except AgyError:
        raise
    except OSError as exc:
        raise AgyError(f"failed to prepare {label} {fs_to_utf8_text(p)}: {exc}") from exc
    return Path(p)


def preferred_socket_path(state_dir, session_id):
    return Path(state_dir) / "active" / f"{session_id}.sock"


def fallback_socket_dir():
    return Path("/tmp") / f"agy-run-{os.getuid()}"


def compute_state_hash8(state_dir):
    real = os.path.realpath(os.path.abspath(os.path.expanduser(str(state_dir))))
    return hashlib.sha256(os.fsencode(real)).hexdigest()[:8]


def fallback_socket_path(state_dir, session_id):
    return fallback_socket_dir() / f"{compute_state_hash8(state_dir)}-{session_id}.sock"


def acquire_session_lock(state_dir, session_id):
    """Acquire an exclusive non-blocking flock for ``session_id``.

    The ``.lock`` file is intentionally never unlinked so concurrent processes
    cannot race on inode replacement.
    """
    active_dir = _ensure_private_dir(Path(state_dir) / "active", label="active state directory")
    lock_path = active_dir / f"{session_id}.lock"
    try:
        return pyzk_file_lock.acquire(lock_path, blocking=False, mode=0o600)
    except pyzk_file_lock.LockBusyError as exc:
        raise AgyError(
            f"session {session_id} already has an active agy-run turn running; "
            "use --steer or wait for it to finish"
        ) from exc
    except OSError as exc:
        raise AgyError(f"failed to open session lock {fs_to_utf8_text(lock_path)}: {exc}") from exc


def release_session_lock(lock):
    if lock is None:
        return
    try:
        lock.release()
    except OSError:
        pass


def _private_short_sock_dir():
    short_dir = fallback_socket_dir()
    try:
        if not os.path.lexists(str(short_dir)):
            try:
                os.mkdir(str(short_dir), 0o700)
            except FileExistsError:
                pass
    except OSError as exc:
        raise AgyError(f"failed to create fallback socket directory {short_dir}: {exc}") from exc
    return _ensure_private_dir(short_dir, label="fallback socket directory")


def _norm_endpoint_keys(path):
    ap = os.path.normpath(os.path.abspath(str(path)))
    par, base = os.path.dirname(ap), os.path.basename(ap)
    rp = os.path.join(os.path.realpath(par), base) if os.path.exists(par) else ap
    return {ap, rp}


def _validate_socket_endpoint(sock_path):
    sp = os.path.abspath(str(sock_path))
    parent = os.path.dirname(sp)
    try:
        pst = os.lstat(parent)
    except OSError as exc:
        raise AgyError(
            f"cannot inspect steer socket directory {fs_to_utf8_text(parent)}: {exc}"
        ) from exc
    if (
        stat.S_ISLNK(pst.st_mode)
        or not stat.S_ISDIR(pst.st_mode)
        or pst.st_uid != os.getuid()
        or stat.S_IMODE(pst.st_mode) != 0o700
    ):
        raise AgyError(
            "unsafe steer socket directory (must be real 0700 directory owned by current user): "
            f"{fs_to_utf8_text(parent)}"
        )
    try:
        st = os.lstat(sp)
    except OSError as exc:
        raise AgyError(
            f"cannot inspect steer socket {fs_to_utf8_text(sp)}: {exc}"
        ) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        raise AgyError(
            "unsafe steer socket endpoint (must be Unix socket owned by current user): "
            f"{fs_to_utf8_text(sp)}"
        )


class SteerRequest:
    """Thread-safe steer request with atomic claimed/abandoned state to prevent ghost delivery."""

    __slots__ = ("text", "deadline", "lock", "claimed", "abandoned", "replied", "reply_q")

    def __init__(self, text, deadline=None):
        self.text = text
        self.deadline = deadline
        self.lock = threading.Lock()
        self.claimed = False
        self.abandoned = False
        self.replied = False
        self.reply_q = queue.Queue(maxsize=1)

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


class SteerServer:
    """Per-session Unix domain socket server accepting live ``--steer`` messages."""

    def __init__(
        self,
        state_dir,
        session_id,
        handler,
        lock_fd=None,
        release_lock_on_close=True,
        sandbox="read-only",
        protected_roots=(),
        sid_file=None,
        out_file=None,
        secrets=(),
    ):
        self.state_dir = Path(state_dir)
        self.session_id = session_id
        self.handler = handler
        self.meta_path = self.state_dir / "active" / f"{session_id}.json"
        self.sock_path = None
        self.sandbox = sandbox
        self.protected_roots = list(protected_roots)
        self.sid_file = sid_file
        self.out_file = out_file
        self.secrets = list(secrets)
        self._lock_fd = lock_fd
        self._release_lock_on_close = release_lock_on_close
        self._server = None
        self._thread = None
        self._closed = False
        self._conn_sem = threading.Semaphore(16)

    def _bind_candidate(self, sock_path):
        sp = str(sock_path)
        if os.path.lexists(sp):
            try:
                st = os.lstat(sp)
            except OSError as exc:
                raise AgyError(f"cannot inspect existing steer socket {fs_to_utf8_text(sp)}: {exc}") from exc
            if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
                raise AgyError(
                    f"refusing to replace non-socket or foreign path at {fs_to_utf8_text(sp)}"
                )
            try:
                os.unlink(sp)
            except OSError as exc:
                raise AgyError(f"failed to remove stale socket {fs_to_utf8_text(sp)}: {exc}") from exc
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(sp)
            try:
                os.chmod(sp, 0o600)
            except OSError:
                pass
            srv.listen(8)
            srv.settimeout(0.2)
            return srv
        except Exception:
            srv.close()
            try:
                if os.path.lexists(sp) and stat.S_ISSOCK(os.lstat(sp).st_mode):
                    os.unlink(sp)
            except OSError:
                pass
            raise

    def start(self, initial_meta=None):
        _ensure_private_dir(self.meta_path.parent, label="active state directory")
        if self._lock_fd is None:
            self._lock_fd = acquire_session_lock(self.state_dir, self.session_id)

        preferred = preferred_socket_path(self.state_dir, self.session_id)
        fallback = fallback_socket_path(self.state_dir, self.session_id)
        candidates = []
        if len(os.fsencode(str(preferred))) <= SOCKET_PATH_MAX_BYTES:
            candidates.append((preferred, False))
        candidates.append((fallback, True))

        bound_srv = None
        bound_path = None
        for cand_path, is_fb in candidates:
            if is_fb:
                fb_dir = fallback_socket_dir()
                for target in (self.sid_file, self.out_file):
                    if target and path_is_within_root(target, fb_dir):
                        raise AgyError(
                            f"output/session file ({fs_to_utf8_text(target)}) conflicts with "
                            f"fallback socket directory ({fs_to_utf8_text(fb_dir)})"
                        )
                if self.sandbox == "read-only":
                    for root in self.protected_roots:
                        if root and path_is_within_root(fb_dir, root):
                            raise AgyError(
                                f"in read-only mode, fallback socket directory ({fs_to_utf8_text(fb_dir)}) "
                                f"falls inside protected workspace ({fs_to_utf8_text(root)})"
                            )
                _private_short_sock_dir()
                if len(os.fsencode(str(cand_path))) > SOCKET_PATH_MAX_BYTES:
                    raise AgyError(
                        f"fallback steer socket path exceeds {SOCKET_PATH_MAX_BYTES} bytes: "
                        f"{fs_to_utf8_text(cand_path)}"
                    )
            try:
                bound_srv = self._bind_candidate(cand_path)
                bound_path = cand_path
                break
            except AgyError:
                raise
            except OSError as exc:
                if not is_fb and exc.errno in (errno.EOPNOTSUPP, errno.EINVAL):
                    continue
                raise AgyError(
                    f"failed to start steer socket at {fs_to_utf8_text(cand_path)}: {exc}"
                ) from exc

        self._server = bound_srv
        self.sock_path = bound_path
        meta = dict(initial_meta or {})
        meta.update({
            "session_id": self.session_id,
            "pid": os.getpid(),
            "socket_path": fs_to_utf8_text(self.sock_path),
            "started_at": time.time(),
        })
        try:
            atomic_write(self.meta_path, json.dumps(meta, ensure_ascii=False) + "\n")
        except OSError as exc:
            raise AgyError(
                f"failed to write active session metadata {fs_to_utf8_text(self.meta_path)}: {exc}"
            ) from exc
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()
        return self._lock_fd

    def _serve_loop(self):
        while not self._closed and self._server is not None:
            try:
                conn, _ = self._server.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                break
            if self._closed or not self._conn_sem.acquire(blocking=False):
                try:
                    if not self._closed:
                        conn.sendall(
                            (
                                json.dumps(
                                    {
                                        "ok": False,
                                        "error": "too many concurrent steer/cancel connections",
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n"
                            ).encode("utf-8")
                        )
                except OSError:
                    pass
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
                name="agy-steer-conn",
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
        try:
            with conn:
                try:
                    conn.settimeout(5.0)
                    raw = b""
                    too_large = False
                    while True:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        raw += chunk
                        if b"\n" in raw:
                            break
                        if len(raw) >= 1024 * 1024:
                            too_large = True
                            break
                    if too_large:
                        resp = {"ok": False, "error": "request exceeds 1 MiB limit"}
                    else:
                        req = json.loads(raw.decode("utf-8", errors="replace").strip())
                        resp = self.handler(req)
                except Exception as exc:
                    resp = {"ok": False, "error": str(exc)}
                safe_resp = sanitize_json_value(resp, self.secrets)
                try:
                    conn.settimeout(5.0)
                    conn.sendall((json.dumps(safe_resp, ensure_ascii=False) + "\n").encode("utf-8"))
                except OSError:
                    pass
        finally:
            self._conn_sem.release()

    def close(self):
        self._closed = True
        cancelled_exc = None
        try:
            if self._server is not None:
                try:
                    self._server.close()
                except OSError:
                    pass
                self._server = None
            if self._thread is not None:
                try:
                    self._thread.join(timeout=1.0)
                except Cancelled as exc:
                    cancelled_exc = exc
                self._thread = None
        finally:
            if self._lock_fd is not None:
                if self.sock_path is not None:
                    sp = str(self.sock_path)
                    try:
                        if os.path.lexists(sp) and stat.S_ISSOCK(os.lstat(sp).st_mode):
                            os.unlink(sp)
                    except OSError:
                        pass
                try:
                    if os.path.lexists(str(self.meta_path)):
                        self.meta_path.unlink()
                except OSError:
                    pass
                if self._release_lock_on_close:
                    release_session_lock(self._lock_fd)
                self._lock_fd = None
        if cancelled_exc is not None:
            raise cancelled_exc


def _resolve_active_socket(state_dir, session_id, missing_kind="error", not_found_message=None):
    state_dir = Path(state_dir)
    meta_file = state_dir / "active" / f"{session_id}.json"

    expected_list = [
        preferred_socket_path(state_dir, session_id),
        fallback_socket_path(state_dir, session_id),
    ]
    expected_keys = {}
    for ep in expected_list:
        for k in _norm_endpoint_keys(ep):
            expected_keys[k] = ep

    ordered_cands = []
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            sp = meta.get("socket_path") if isinstance(meta, dict) else None
            if isinstance(sp, str) and sp:
                sp_fs = utf8_text_to_fs(sp)
                matched = next(
                    (expected_keys[k] for k in _norm_endpoint_keys(sp_fs) if k in expected_keys),
                    None,
                )
                if matched is None:
                    raise AgyError(
                        f"active metadata socket_path does not match expected state root/session: "
                        f"{fs_to_utf8_text(sp)}"
                    )
                ordered_cands.append(matched)
        except AgyError:
            raise
        except Exception:
            pass

    for ep in expected_list:
        if ep not in ordered_cands:
            ordered_cands.append(ep)

    for cand in ordered_cands:
        if os.path.lexists(str(cand)):
            _validate_socket_endpoint(cand)
            return cand

    msg = not_found_message or (
        f"no active agy-run turn found for session {session_id} (socket not present); "
        "use --resume instead"
    )
    raise AgyError(msg, kind=missing_kind)


def steer_active_session(state_dir, session_id, message, timeout=10.0):
    """Deliver a live steer message to a running agy_run.py process."""
    session_id = validate_session_id(session_id)
    if not message or not message.strip():
        raise AgyError("steer message cannot be empty")
    timeout_val = float(timeout)
    if not math.isfinite(timeout_val) or timeout_val <= 0:
        raise AgyError("steer timeout must be a finite positive number", kind="usage")
    sock_file = _resolve_active_socket(state_dir, session_id, missing_kind="error")
    deadline = time.monotonic() + timeout_val
    sent = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout("timed out before connecting to active turn socket")
            sock.settimeout(rem)
            sock.connect(str(sock_file))
            rem = deadline - time.monotonic()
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
            sent = True
            raw = b""
            while len(raw) < 1024 * 1024:
                rem = deadline - time.monotonic()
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
        if sent:
            raise AgyError(
                f"timed out waiting for steer response from session {session_id} after {timeout_val:g}s "
                "(request was sent; delivery outcome is unknown — check session state before retrying)",
                kind="timeout",
            ) from exc
        raise AgyError(
            f"timed out connecting to active turn socket for session {session_id} after {timeout_val:g}s "
            "(steer was not sent; safe to retry)",
            kind="timeout",
        ) from exc
    except OSError as exc:
        if sent:
            raise AgyError(
                f"lost connection waiting for steer response from session {session_id}: {exc} "
                "(request was sent; delivery outcome is unknown — check session state before retrying)"
            ) from exc
        raise AgyError(
            f"failed to connect to active turn socket for session {session_id}: {exc} "
            "(use --resume if the turn already finished)"
        ) from exc
    if not raw.strip():
        raise AgyError(
            f"empty response from active turn socket for session {session_id} "
            "(request was sent; delivery outcome is unknown)"
        )
    try:
        resp = json.loads(raw.decode("utf-8", errors="replace").strip())
    except ValueError as exc:
        raise AgyError(
            f"invalid response from active turn socket for session {session_id}: {exc}"
        ) from exc
    if not isinstance(resp, dict) or not resp.get("ok"):
        err = resp.get("error") if isinstance(resp, dict) else "invalid response"
        state = resp.get("delivery_state") if isinstance(resp, dict) else None
        kind = (
            "timeout"
            if (state in ("not_sent", "unknown") and "timed out" in str(err or "").lower())
            else "error"
        )
        raise AgyError(f"steer rejected for session {session_id}: {err or 'unknown error'}", kind=kind)
    return resp


def cancel_active_session(state_dir, session_id, timeout=15.0):
    """Request cancellation of a running agy_run.py process over its control socket."""
    session_id = validate_session_id(session_id)
    timeout_val = float(timeout)
    if not math.isfinite(timeout_val) or timeout_val <= 0:
        raise AgyError("cancel timeout must be a finite positive number", kind="usage")
    sock_file = _resolve_active_socket(
        state_dir,
        session_id,
        missing_kind="not_running",
        not_found_message=f"no active agy-run turn found for session {session_id} (socket not present)",
    )
    deadline = time.monotonic() + timeout_val
    sent = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout("timed out before connecting to active turn socket")
            sock.settimeout(rem)
            sock.connect(str(sock_file))
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout("timed out before sending cancel request")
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
            sent = True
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
    except socket.timeout as exc:
        if sent:
            raise AgyError(
                f"timed out waiting for cancel response from session {session_id} after {timeout_val:g}s "
                "(request was sent; cancellation outcome is unknown — check runner process)",
                kind="error",
            ) from exc
        raise AgyError(
            f"timed out connecting to active turn socket for session {session_id} after {timeout_val:g}s "
            "(cancel was not sent; safe to retry)",
            kind="timeout",
        ) from exc
    except OSError as exc:
        if sent:
            raise AgyError(
                f"lost connection waiting for cancel response from session {session_id}: {exc} "
                "(request was sent; cancellation outcome is unknown — check runner process)"
            ) from exc
        if exc.errno in (errno.ENOENT, errno.ECONNREFUSED):
            raise AgyError(
                f"no active agy-run turn found for session {session_id} (socket not accepting connections: {exc})",
                kind="not_running",
            ) from exc
        raise AgyError(
            f"failed to connect to active turn socket for session {session_id}: {exc}"
        ) from exc
    if not raw.strip():
        raise AgyError(
            f"empty response from active turn socket for session {session_id} "
            "(request was sent; cancellation outcome is unknown)"
        )
    try:
        resp = json.loads(raw.decode("utf-8", errors="replace").strip())
    except ValueError as exc:
        raise AgyError(
            f"invalid response from active turn socket for session {session_id}: {exc}"
        ) from exc
    if not isinstance(resp, dict):
        raise AgyError(f"invalid response from active turn socket for session {session_id}: expected JSON object")
    if not resp.get("ok"):
        state = resp.get("state")
        err = str(resp.get("error") or "")
        if state == "already_finishing":
            out_payload = dict(resp)
            out_payload.setdefault("ok", False)
            out_payload.setdefault("action", "cancel")
            out_payload.setdefault("state", "already_finishing")
            out_payload.setdefault("session_id", session_id)
            out_payload.setdefault("error", err or "turn already finishing or finished")
            raise AgyError(
                f"session {session_id} is already finishing or finished: "
                f"{err or 'turn already finishing or finished'}",
                kind="not_running",
                payload=out_payload,
            )
        err_lower = err.lower()
        if "invalid steer request action" in err_lower or "unknown action" in err_lower:
            raise AgyError("target runner is an older version that does not support --cancel")
        raise AgyError(f"cancel rejected for session {session_id}: {err or 'unknown error'}")
    state = resp.get("state")
    if state not in ("cancelling", "already_cancelling"):
        raise AgyError(f"unexpected cancel response state for session {session_id}: {state!r}")
    return resp


# ---------------------------------------------------------------- model & effort resolution

_VENDOR_PREFIX_PAT = r"(?P<vendor>[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z][A-Za-z0-9]*)*)"


def _parse_family_version(slug, short_name):
    """Extract ``(family_prefix, version_tuple)`` for versioned model slugs.

    Supports both ``<vendor>-<ver>-<short>`` (e.g. ``gemini-4-neon``, ``gemini-4-10-neon``,
    ``gemini-4.10-hydrogen``) and ``<vendor>-<short>-<ver>`` (e.g. ``claude-opus-5-5``,
    ``claude-sonnet-5.5``), always consuming the full numeric version block so partial
    version fragments like ``opus-5`` or ``10-neon`` cannot match half a version tuple.
    """
    if (
        not short_name
        or not re.search(r"[A-Za-z]", short_name)
        or re.match(r"^\d+(?:[.-]\d+)*-", short_name)
        or re.search(r"-\d+(?:[.-]\d+)*\Z", short_name)
    ):
        return None

    trailing_ver = re.match(r"^(?P<stem>.+?)-(?P<ver>\d+(?:[.-]\d+)*)\Z", slug)
    if trailing_ver:
        stem = trailing_ver.group("stem")
        suffix = "-" + short_name
        if stem.endswith(suffix):
            vendor = stem[:-len(suffix)]
            if re.fullmatch(_VENDOR_PREFIX_PAT, vendor):
                ver = tuple(int(p) for p in re.split(r"[.-]", trailing_ver.group("ver")))
                return vendor.lower(), ver
        return None

    suffix = "-" + short_name
    if slug.endswith(suffix):
        prefix = slug[:-len(suffix)]
        m = re.match(r"^" + _VENDOR_PREFIX_PAT + r"-(?P<ver>\d+(?:[.-]\d+)*)\Z", prefix)
        if m:
            ver = tuple(int(p) for p in re.split(r"[.-]", m.group("ver")))
            return m.group("vendor").lower(), ver
    return None


def _resolve_short_model(short_name, values):
    """Resolve a non-exact ``short_name`` (without effort stripping) against ``values``."""
    if (
        not short_name
        or not re.search(r"[A-Za-z]", short_name)
        or re.match(r"^\d+(?:[.-]\d+)*-", short_name)
        or re.search(r"-\d+(?:[.-]\d+)*\Z", short_name)
    ):
        return None, []

    allow_orchestrator = bool(ORCHESTRATOR_TOKEN_RE.search(short_name))
    candidates = [
        v for v in values if allow_orchestrator or not ORCHESTRATOR_TOKEN_RE.search(v)
    ]

    hits = []
    for v in candidates:
        parsed = _parse_family_version(v, short_name)
        if parsed is not None:
            family, ver = parsed
            hits.append((family, ver, v))
        elif not re.search(r"-\d+(?:[.-]\d+)*\Z", v) and v.endswith("-" + short_name):
            prefix = v[:-(len(short_name) + 1)]
            if prefix and re.search(r"[A-Za-z]", prefix):
                hits.append((prefix.lower(), None, v))

    if not hits:
        return None, []

    families = {family for family, _, _ in hits}
    if len(families) > 1:
        return None, [v for _, _, v in hits]

    versioned = [(ver, v) for _, ver, v in hits if ver is not None]
    if versioned:
        max_len = max(6, max(len(ver) for ver, _ in versioned))
        ranked = [
            (ver + (0,) * (max_len - len(ver)), v)
            for ver, v in versioned
        ]
        ranked.sort(key=lambda item: item[0], reverse=True)
        top_key = ranked[0][0]
        ties = [v for key, v in ranked if key == top_key]
        if len(ties) > 1:
            return None, ties
        return ranked[0][1], [ranked[0][1]]

    unversioned = [v for _, ver, v in hits if ver is None]
    if len(unversioned) == 1:
        return unversioned[0], unversioned
    return None, unversioned


def match_acp_model(requested_model, config_options):
    """Resolve ``requested_model`` against ACP's current ``model`` configOption values.

    Returns ``(target_model_id, implied_effort_or_None)``.
    Supports:
      - ``None``: keep current ACP model
      - Exact ACP model option value (e.g. ``gemini-4-carbon``, ``claude-opus-5-5``)
      - Full ``agy models`` slug with effort suffix (e.g. ``gemini-4-hydrogen-xhigh``)
      - Short tier/family alias matched against active ACP options
        (e.g. ``neon``, ``carbon``, ``hydrogen``, ``opus``, ``sonnet``, ``orchestrator``)
    """
    model_opt = next((c for c in (config_options or []) if c.get("id") == "model"), None)
    current = (model_opt or {}).get("currentValue")
    values = [
        o["value"]
        for o in ((model_opt or {}).get("options") or [])
        if isinstance(o, dict) and o.get("value")
    ]
    if not requested_model:
        return current, None
    if not values:
        return requested_model, None

    if requested_model in values:
        return requested_model, None

    whole_match, whole_ties = _resolve_short_model(requested_model, values)

    effort_match = None
    effort_level = None
    effort_ties = []
    m = EFFORT_SUFFIX_RE.match(requested_model)
    if m:
        base, effort_level = m.group("base"), m.group("effort")
        if base in values:
            effort_match = base
        else:
            effort_match, effort_ties = _resolve_short_model(base, values)

    if whole_match and effort_match and whole_match != effort_match:
        raise AgyError(
            f"model {requested_model!r} is ambiguous ({whole_match}, {effort_match}); pass the full model name"
        )
    if whole_ties and effort_match:
        merged = list(dict.fromkeys([*whole_ties, effort_match]))
        raise AgyError(
            f"model {requested_model!r} is ambiguous ({', '.join(merged)}); pass the full model name"
        )
    if whole_match and effort_ties:
        merged = list(dict.fromkeys([whole_match, *effort_ties]))
        raise AgyError(
            f"model {requested_model!r} is ambiguous ({', '.join(merged)}); pass the full model name"
        )
    if len(whole_ties) > 1:
        raise AgyError(
            f"model {requested_model!r} is ambiguous ({', '.join(whole_ties)}); pass the full model name"
        )
    if whole_match:
        return whole_match, None
    if len(effort_ties) > 1:
        raise AgyError(
            f"model {requested_model!r} is ambiguous ({', '.join(effort_ties)}); pass the full model name"
        )
    if effort_match:
        return effort_match, effort_level

    raise AgyError(f"unknown model {requested_model!r}; available: {', '.join(values)}")


def match_acp_effort(target_model, requested_effort, effort_explicit, config_options):
    """Validate and normalize ``requested_effort`` against ACP's ``thought_level`` option."""
    tl_opt = next((c for c in (config_options or []) if c.get("id") == "thought_level"), None)
    options = [
        o["value"]
        for o in ((tl_opt or {}).get("options") or [])
        if isinstance(o, dict) and o.get("value")
    ]
    if not options:
        if effort_explicit:
            raise AgyError(f"model {target_model!r} does not support --effort ({requested_effort!r})")
        return None

    effort = requested_effort or "medium"
    if effort == "extra" and "xhigh" in options:
        effort = "xhigh"
    if effort not in options:
        raise AgyError(
            f"model {target_model!r} does not support effort {effort!r}; "
            f"supported: {', '.join(options)}"
        )
    return effort


# ---------------------------------------------------------------- transcript background drain

def brain_transcript_path(session_id, environment=None):
    env = os.environ if environment is None else environment
    brain_root = env.get("AGY_BRAIN_DIR")
    if brain_root:
        base = Path(brain_root).expanduser() / session_id
    else:
        base = home_dir(env) / ".gemini" / "antigravity-cli" / "brain" / session_id
    logs = base / ".system_generated" / "logs"
    full = logs / "transcript_full.jsonl"
    return full if full.exists() else (logs / "transcript.jsonl")


def count_complete_lines(path):
    try:
        data = Path(path).read_bytes()
    except OSError:
        return 0
    lines = data.splitlines(keepends=True)
    if lines and not lines[-1].endswith(b"\n"):
        lines.pop()
    return len(lines)


def _decode_transcript_args(raw_args):
    if not isinstance(raw_args, dict):
        return {}
    out = {}
    for k, v in raw_args.items():
        if isinstance(v, str):
            try:
                out[k] = json.loads(v)
                continue
            except ValueError:
                pass
        out[k] = v
    return out


def inspect_transcript_drain(session_id, start_line, environment=None):
    """Inspect transcript steps appended since ``start_line`` for background task convergence.

    Returns a dict:
      - ``spawned``: set of ``<sid>/task-<N>`` IDs started in this turn
      - ``pending``: set of spawned task IDs without a completion SYSTEM_MESSAGE yet
      - ``converged``: True once ``spawned`` is non-empty, ``pending`` is empty, and
        agy has written the final post-wakeup ``PLANNER_RESPONSE`` (status DONE, no tool_calls)
      - ``final_text``: content of that final wakeup ``PLANNER_RESPONSE``
      - ``wakeup_tool_calls``: tool calls issued during silent wakeup steps
      - ``wakeup_usage``: token counts summed over silent wakeup ``PLANNER_RESPONSE`` steps
    """
    path = brain_transcript_path(session_id, environment)
    empty = {
        "spawned": set(),
        "pending": set(),
        "converged": False,
        "final_text": "",
        "wakeup_tool_calls": [],
        "wakeup_usage": {},
        "error_steps": [],
    }
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return None

    raw_lines = raw_bytes.splitlines(keepends=True)
    if raw_lines and not raw_lines[-1].endswith(b"\n"):
        raw_lines.pop()
    if len(raw_lines) <= start_line:
        return empty

    steps = []
    for raw in raw_lines[start_line:]:
        try:
            steps.append(json.loads(raw.decode("utf-8", errors="replace")))
        except ValueError:
            continue

    sid_pat = re.escape(session_id)
    spawn_re = re.compile(
        rf"(?m)^Tool is running as a background task with task id:\s*({sid_pat}/task-\d+)\s*$"
    )
    done_re = re.compile(
        rf'\A\s*(?:(?:(?:The following is a <SYSTEM_MESSAGE>[^\n]*\n\s*)?<SYSTEM_MESSAGE>\s*)?'
        rf'\[Message\]\s+(?:(?!content=)\S+\s+)*content=)?'
        rf'Task id "({sid_pat}/task-\d+)" finished with result:'
    )

    spawned = set()
    completed = set()
    first_bg_pos = None
    last_sys_pos = -1
    wakeup_tool_calls = []
    wakeup_usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
    error_steps = []

    for idx, step in enumerate(steps):
        stype = step.get("type")
        raw_content = step.get("content")
        content = raw_content if isinstance(raw_content, str) else ""
        step_status = str(step.get("status") or "")
        if stype == "ERROR_MESSAGE" or (
            stype == "PLANNER_RESPONSE" and step_status.upper() == "ERROR"
        ):
            err_obj = step.get("error") if isinstance(step.get("error"), dict) else None
            err_msg = ""
            for cand in (
                raw_content,
                step.get("message"),
                err_obj.get("message") if err_obj else None,
                step.get("error"),
            ):
                if cand is not None and cand != "":
                    summarized = _summarize_error_value(cand, env=environment)
                    if summarized.strip():
                        err_msg = summarized
                        break
            err_entry = {
                "type": stype,
                "status": step_status or "ERROR",
                "message": err_msg,
            }
            if err_obj is not None:
                err_entry["error"] = err_obj
            code_val = (
                step.get("code")
                if step.get("code") is not None
                else step.get("error_code")
            )
            for obj_cand in (err_obj, raw_content, step.get("message")):
                if code_val is not None:
                    break
                if isinstance(obj_cand, dict):
                    for key in ("code", "error_code", "status", "type"):
                        val = obj_cand.get(key)
                        if isinstance(val, (str, int)) and not isinstance(val, bool):
                            if not isinstance(val, str) or val.strip():
                                code_val = val
                                break
            structured_payloads = [
                p
                for p in (err_obj, raw_content, step.get("message"), step.get("error"))
                if isinstance(p, (dict, list))
            ]
            step_pcode = policy_guard.classify_policy_signal(
                code=code_val,
                message=err_msg or None,
                payload=structured_payloads or None,
            )
            if step_pcode is not None:
                if (
                    code_val is not None
                    and policy_guard.classify_policy_signal(code=code_val) == step_pcode
                ):
                    err_entry["code"] = code_val
                else:
                    err_entry["code"] = step_pcode
            elif code_val is not None:
                err_entry["code"] = code_val
            error_steps.append(err_entry)
        if stype == "GENERIC":
            for m in spawn_re.finditer(content):
                spawned.add(m.group(1))
                if first_bg_pos is None:
                    first_bg_pos = idx
        elif stype == "SYSTEM_MESSAGE":
            m = done_re.match(content)
            if m:
                completed.add(m.group(1))
                last_sys_pos = idx
        elif stype == "PLANNER_RESPONSE" and first_bg_pos is not None and idx > last_sys_pos >= 0:
            for k in ("input_tokens", "output_tokens", "cache_read_tokens"):
                val = step.get(k)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    wakeup_usage[k] += int(val)
            for tc in step.get("tool_calls") or ():
                if isinstance(tc, dict) and tc.get("name"):
                    wakeup_tool_calls.append({
                        "name": tc["name"],
                        "parameters": _decode_transcript_args(tc.get("args") or {}),
                        "state": "DONE",
                    })

    pending = spawned - completed
    converged = False
    final_text = ""
    if spawned and not pending and last_sys_pos >= 0 and len(steps) > last_sys_pos + 1:
        last_step = steps[-1]
        if (
            last_step.get("type") == "PLANNER_RESPONSE"
            and last_step.get("status") == "DONE"
            and not last_step.get("tool_calls")
        ):
            converged = True
            final_text = last_step.get("content") or ""

    return {
        "spawned": spawned,
        "pending": pending,
        "converged": converged,
        "final_text": final_text,
        "wakeup_tool_calls": wakeup_tool_calls,
        "wakeup_usage": wakeup_usage,
        "error_steps": error_steps,
    }


# ---------------------------------------------------------------- ACP command & turn loop

def build_acp_command(agent, add_dirs=(), extra_flags=(), environment=None, startup_cwd=None):
    cmd = [find_agy_binary(environment=environment, startup_cwd=startup_cwd), "acp", "--agent", agent]
    for d in add_dirs:
        cmd += ["--add-dir", utf8_text_to_fs(d)]
    cmd += list(extra_flags)
    return cmd


def tool_target(call):
    params = call.get("parameters") or {}
    for key in (
        "AbsolutePath", "TargetFile", "NotebookPath", "DirectoryPath",
        "SearchPath", "SearchDirectory", "Path", "Url", "CommandLine",
        "query", "Query",
    ):
        if params.get(key):
            return str(params[key])
    return json.dumps(params, ensure_ascii=False)[:200] if params else ""


def _start_reader(stream, tag, out_queue):
    def _loop():
        try:
            for line in iter(stream.readline, ""):
                out_queue.put((tag, line))
        except Exception:
            pass
        finally:
            out_queue.put(("eof_" + tag, ""))

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return t


def _classify_turn_reply_policy(errors, reply_text):
    """Unified recovery check shared by pre-steer gating and turn finalization.

    Ordinary safety-filter retries count as cleanly recovered only when the turn
    produced a non-empty reply free of anchored filter notices.
    """
    text = reply_text or ""
    anchor_hit = policy_guard.detect_agy_anchored_filter_notice(text)
    recovered_cleanly = bool(text.strip()) and anchor_hit is None
    tr_cls = (
        policy_guard.classify_agy_transcript_errors(
            errors, recovered_cleanly=recovered_cleanly
        )
        if errors
        else {"action": "none", "policy_code": None, "internal_filter_retries": 0}
    )
    return anchor_hit, tr_cls


def _empty_transcript_drain():
    return {
        "spawned": set(),
        "pending": set(),
        "converged": False,
        "final_text": "",
        "wakeup_tool_calls": [],
        "wakeup_usage": {},
        "error_steps": [],
    }


def _merge_usage(dest, acp_usage):
    if not isinstance(acp_usage, dict):
        return
    mapping = {
        "input_tokens": "inputTokens",
        "output_tokens": "outputTokens",
        "cache_read_tokens": "cachedReadTokens",
        "thinking_tokens": "thoughtTokens",
        "total_tokens": "totalTokens",
    }
    for out_k, in_k in mapping.items():
        val = acp_usage.get(in_k)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            dest[out_k] = dest.get(out_k, 0) + int(val)


def _is_daemon_call(call):
    if call.get("name") != "run_command":
        return False
    val = (call.get("parameters") or {}).get("IsDaemon")
    return val is True or (isinstance(val, str) and val.lower() == "true")


def run_acp_turn(
    *,
    agent,
    prompt,
    cwd,
    allowed_tools,
    state_dir,
    model=None,
    effort=None,
    effort_explicit=False,
    resume_session_id=None,
    pre_lock_fd=None,
    on_lock_acquired=None,
    add_dirs=(),
    extra_flags=(),
    timeout=3600.0,
    env=None,
    environment=None,
    startup_cwd=None,
    sandbox="read-only",
    protected_roots=(),
    sid_file=None,
    out_file=None,
    secrets=(),
    on_session_ready=None,
    stderr=None,
):
    """Run one bounded turn (including live steers and background command drain) via ``agy acp``."""
    cmd = build_acp_command(
        agent,
        add_dirs=add_dirs,
        extra_flags=extra_flags,
        environment=environment,
        startup_cwd=startup_cwd,
    )
    anchor = os.path.abspath(os.getcwd() if startup_cwd is None else str(startup_cwd))
    if env is not None:
        child_env = dict(env)
        if "PATH" in child_env:
            if child_env["PATH"] is None:
                child_env.pop("PATH", None)
            else:
                child_env["PATH"] = _abs_search_path(child_env["PATH"], anchor)
    else:
        child_env = agy_env(environment=environment, startup_cwd=anchor)
    cwd_fs = utf8_text_to_fs(cwd)
    cwd_utf8 = fs_to_utf8_text(cwd_fs)
    caller_owns_lock = on_lock_acquired is not None
    started = time.monotonic()
    deadline = started + float(timeout)

    event_q = queue.Queue()
    early_steers = []
    pending_steers = []
    pending_steers_lock = threading.Lock()
    state_lock = threading.Lock()
    turn_phase = "running"  # running -> cancelling -> cancelled | running -> finishing -> completed/failed
    cancel_reason = None
    cancel_requested = threading.Event()
    loop_closed = threading.Event()

    proc = None
    proc_pgid = None
    reader_entries = []
    steer_server = None
    watchdog = None
    watchdog_fired = threading.Event()
    watchdog_won = False
    next_rpc_id = 10

    session_id = resume_session_id
    effective_model = model
    effective_effort = effort
    turn_usage = {}
    tools_by_id = {}
    tool_order = []
    wakeup_tool_calls = []
    drained_bg_tasks = set()
    stderr_lines = []
    current_chunks = []
    final_wakeup_text = None
    transcript_start = None
    prior_transcript_errors = []
    turn_transcript_errors = []
    propagating_exc = None

    def _merge_transcript_errors(drain):
        if drain is not None:
            turn_transcript_errors[:] = prior_transcript_errors + drain["error_steps"]
            return list(turn_transcript_errors)
        if turn_transcript_errors:
            return list(turn_transcript_errors)
        return list(prior_transcript_errors)

    def _collect_transcript_errors():
        if session_id and transcript_start is not None:
            try:
                drain = inspect_transcript_drain(session_id, transcript_start, environment)
                return _merge_transcript_errors(drain)
            except Exception:
                if turn_transcript_errors:
                    return list(turn_transcript_errors)
        elif turn_transcript_errors:
            return list(turn_transcript_errors)
        return list(prior_transcript_errors)

    def _build_error_meta(source, msg, *, include_stderr=False, include_anchor=False):
        raw = {"source": source, "message": msg}
        if include_stderr:
            detail = "".join(stderr_lines).strip()
            if detail:
                raw["stderr_tail"] = detail
        tr_errs = _collect_transcript_errors()
        if tr_errs:
            raw["transcript_errors"] = tr_errs
        anchor_hit = None
        if include_anchor:
            resp_so_far = (
                final_wakeup_text
                if final_wakeup_text is not None
                else "".join(current_chunks)
            )
            anchor_hit = policy_guard.detect_agy_anchored_filter_notice(resp_so_far)
            if anchor_hit is not None:
                raw["filter_anchor"] = anchor_hit
        tr_code = None
        if tr_errs:
            tr_cls = policy_guard.classify_agy_transcript_errors(tr_errs, recovered_cleanly=False)
            if tr_cls["action"] == "block":
                tr_code = tr_cls["policy_code"]
        anchor_code = anchor_hit["policy_code"] if anchor_hit is not None else None
        obs_pcode = policy_guard.pick_higher_severity_policy_code(tr_code, anchor_code)
        meta_info = {
            "session_id": session_id,
            "model": effective_model,
            "effort": effective_effort,
            "raw_error": raw,
        }
        if obs_pcode is not None:
            meta_info["policy_code"] = obs_pcode
            meta_info["provider_error_code"] = (
                policy_guard.extract_provider_error_code(tr_errs, fallback=obs_pcode, env=environment)
                if (tr_code == obs_pcode and tr_errs)
                else obs_pcode
            )
        return meta_info

    def _is_policy_propagating_exc(exc):
        if not isinstance(exc, AgyError):
            return False
        minfo = exc.meta_info if isinstance(exc.meta_info, dict) else {}
        obs_pcode = minfo.get("policy_code")
        is_local_short_circuit = (
            bool(minfo.get("local_short_circuit"))
            or exc.kind in ("circuit_open", "tainted_session")
            or obs_pcode in ("circuit_open", "tainted_session", "session_tainted")
        )
        if is_local_short_circuit:
            return False
        return exc.kind == "policy_blocked" or bool(obs_pcode)

    def _attach_cancel_meta(cancel_exc):
        if not isinstance(cancel_exc, Cancelled):
            return cancel_exc
        existing = dict(cancel_exc.meta_info) if isinstance(cancel_exc.meta_info, dict) else {}
        resp_so_far = (
            final_wakeup_text
            if final_wakeup_text is not None
            else "".join(current_chunks)
        )
        with signals_ignored():
            tr_errs = _collect_transcript_errors()
        anchor_hit = policy_guard.detect_agy_anchored_filter_notice(resp_so_far)
        if not existing.get("session_id") and session_id:
            existing["session_id"] = session_id
        elif "session_id" not in existing:
            existing["session_id"] = session_id
        if not existing.get("model") and effective_model:
            existing["model"] = effective_model
        elif "model" not in existing:
            existing["model"] = effective_model
        if not existing.get("effort") and effective_effort:
            existing["effort"] = effective_effort
        elif "effort" not in existing:
            existing["effort"] = effective_effort
        if tr_errs or "transcript_errors" not in existing:
            existing["transcript_errors"] = tr_errs
        if anchor_hit is not None or "filter_anchor" not in existing:
            existing["filter_anchor"] = anchor_hit
        cancel_exc.meta_info = existing
        return cancel_exc

    cleanup_lock = threading.Lock()
    cleanup_started = False
    cleanup_done_ev = threading.Event()
    cleanup_ok = True
    cleanup_error = None

    def _run_cleanup(grace=STOP_GRACE):
        nonlocal cleanup_ok, cleanup_error
        try:
            if proc is not None:
                ok = stop_group(
                    proc,
                    grace=grace,
                    pgid=proc_pgid,
                    raise_on_failure=False,
                    close_pipes=False,
                )
                cleanup_ok = bool(ok)
                if not ok:
                    cleanup_error = f"could not stop agy process group {proc_pgid}"
            else:
                cleanup_ok = True
        except Exception as exc:
            cleanup_ok = False
            cleanup_error = str(exc)
        finally:
            cleanup_done_ev.set()

    def trigger_cleanup_async(grace=STOP_GRACE):
        nonlocal cleanup_started
        with cleanup_lock:
            if cleanup_started:
                return
            cleanup_started = True
        t = threading.Thread(
            target=_run_cleanup,
            args=(grace,),
            name="agy-pg-cleanup",
            daemon=True,
        )
        t.start()

    def ensure_cleaned_up(grace=STOP_GRACE):
        nonlocal cleanup_started
        should_run_here = False
        with cleanup_lock:
            if not cleanup_started:
                cleanup_started = True
                should_run_here = True
        if should_run_here:
            _run_cleanup(grace=grace)
        else:
            cleanup_done_ev.wait()
        return cleanup_ok, cleanup_error

    def send_rpc(payload):
        if proc is None or proc.stdin is None:
            raise AgyError("agy acp stdin is closed")
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise AgyError(f"failed to write to agy acp stdin: {exc}") from exc

    def drain_pending_steers(error_msg="turn already finished; use --resume instead"):
        rejected_resp = {
            "ok": False,
            "cancelled": True,
            "delivery_state": "not_sent",
            "error": error_msg,
        }
        with pending_steers_lock:
            reqs = list(pending_steers)
            pending_steers.clear()
        for sreq in reqs:
            if sreq.try_claim():
                sreq.reply(rejected_resp)

    def finish_cancelled():
        nonlocal turn_phase
        drain_pending_steers("session cancelling")
        if watchdog is not None:
            watchdog.cancel()
        with signals_ignored():
            cleanup_ok_val, cleanup_err_val = ensure_cleaned_up()
        with state_lock:
            turn_phase = "cancelled"
        resp_so_far = (
            final_wakeup_text
            if final_wakeup_text is not None
            else "".join(current_chunks)
        )
        anchor_hit = policy_guard.detect_agy_anchored_filter_notice(resp_so_far)
        return {
            "status": "cancelled",
            "reason": cancel_reason or "cancelled_by_request",
            "cleanup_complete": bool(cleanup_ok_val),
            "cleanup_error": cleanup_err_val,
            "response": "",
            "session_id": session_id,
            "model": effective_model,
            "effort": effective_effort,
            "turn_usage": turn_usage,
            "tool_calls": [tools_by_id[tid] for tid in tool_order] + wakeup_tool_calls,
            "bg_tasks_drained": len(drained_bg_tasks),
            "seconds": round(time.monotonic() - started, 1),
            "transcript_errors": _collect_transcript_errors(),
            "filter_anchor": anchor_hit,
        }

    def on_socket_request(req):
        nonlocal turn_phase, cancel_reason
        if not isinstance(req, dict):
            return {"ok": False, "cancelled": True, "delivery_state": "not_sent", "error": "invalid steer request action"}
        action = req.get("action")
        if action == "cancel":
            with state_lock:
                if turn_phase == "running":
                    turn_phase = "cancelling"
                    cancel_reason = "cancelled_by_request"
                    cancel_requested.set()
                    loop_closed.set()
                    resp = {
                        "ok": True,
                        "action": "cancel",
                        "state": "cancelling",
                        "session_id": session_id,
                    }
                    should_trigger = True
                elif turn_phase in ("cancelling", "cancelled"):
                    resp = {
                        "ok": True,
                        "action": "cancel",
                        "state": "already_cancelling",
                        "session_id": session_id,
                    }
                    should_trigger = False
                else:
                    resp = {
                        "ok": False,
                        "action": "cancel",
                        "state": "already_finishing",
                        "session_id": session_id,
                        "error": "turn already finishing or finished",
                    }
                    should_trigger = False
            if should_trigger:
                event_q.put(("cancel", "cancelled_by_request"))
                drain_pending_steers("session cancelling")
                trigger_cleanup_async()
            return resp

        if action != "steer":
            return {"ok": False, "cancelled": True, "delivery_state": "not_sent", "error": "invalid steer request action"}
        raw_text = req.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return {"ok": False, "cancelled": True, "delivery_state": "not_sent", "error": "empty steer message"}
        with state_lock:
            if turn_phase in ("cancelling", "cancelled"):
                return {
                    "ok": False,
                    "cancelled": True,
                    "delivery_state": "not_sent",
                    "error": "session cancelling",
                }
            if turn_phase != "running" or loop_closed.is_set():
                return {
                    "ok": False,
                    "cancelled": True,
                    "delivery_state": "not_sent",
                    "error": "turn already finished; use --resume instead",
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
        server_cap = 4.5
        if has_timeout:
            server_cap = min(server_cap, float(raw_timeout))
        if has_deadline:
            rem_budget = float(raw_deadline) - time.time()
            if rem_budget <= 0.0:
                return {
                    "ok": False,
                    "cancelled": True,
                    "delivery_state": "not_sent",
                    "error": (
                        "timed out before agy-run accepted steer request "
                        "(steer cancelled before delivery; safe to retry)"
                    ),
                }
            server_budget = min(server_cap, rem_budget)
        else:
            server_budget = server_cap
        grace = min(0.25, server_budget * 0.2)
        claim_wait = max(0.0, server_budget - grace)
        wait_until = time.monotonic() + claim_wait
        sreq = SteerRequest(raw_text.strip(), deadline=wait_until)
        with pending_steers_lock:
            pending_steers.append(sreq)
        event_q.put(("steer", sreq))
        with state_lock:
            phase_now = turn_phase
            closed_now = loop_closed.is_set()
        if phase_now in ("cancelling", "cancelled") and sreq.try_claim():
            return {
                "ok": False,
                "cancelled": True,
                "delivery_state": "not_sent",
                "error": "session cancelling",
            }
        if (phase_now != "running" or closed_now) and sreq.try_claim():
            return {
                "ok": False,
                "cancelled": True,
                "delivery_state": "not_sent",
                "error": "turn already finished; use --resume instead",
            }
        try:
            rem_wait = max(0.0, wait_until - time.monotonic())
            return sreq.reply_q.get(timeout=rem_wait)
        except queue.Empty:
            if sreq.try_abandon():
                return {
                    "ok": False,
                    "cancelled": True,
                    "delivery_state": "not_sent",
                    "error": (
                        "timed out waiting for agy-run event loop "
                        "(steer cancelled before delivery; safe to retry)"
                    ),
                }
            try:
                return sreq.reply_q.get(timeout=max(0.01, grace))
            except queue.Empty:
                return {
                    "ok": False,
                    "cancelled": False,
                    "delivery_state": "unknown",
                    "error": (
                        "timed out waiting for agy-run steer response after request was claimed "
                        "for upstream delivery (delivery result unknown; check session state before retrying)"
                    ),
                }

    def on_watchdog():
        nonlocal turn_phase, watchdog_won
        should_trigger = False
        with state_lock:
            watchdog_fired.set()
            if turn_phase == "running":
                turn_phase = "failed"
                watchdog_won = True
                loop_closed.set()
                should_trigger = True
        if should_trigger:
            trigger_cleanup_async()
            event_q.put(("timeout", ""))

    held = signals_held()
    popen_err = None
    try:
        with held:
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd_fs,
                    env=child_env,
                    start_new_session=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                proc_pgid = proc.pid
            except OSError as exc:
                popen_err = exc
        held.release()
        if proc is None:
            if isinstance(popen_err, FileNotFoundError):
                raise AgyError(f"{cmd[0]} not found on PATH (Antigravity CLI)")
            raise AgyError(f"failed to start {cmd[0]}: {popen_err}")

        watchdog = threading.Timer(float(timeout), on_watchdog)
        watchdog.daemon = True
        watchdog.start()

        reader_entries.append((proc.stdout, _start_reader(proc.stdout, "stdout", event_q)))
        reader_entries.append((proc.stderr, _start_reader(proc.stderr, "stderr", event_q)))

        def _timeout_error(msg):
            return AgyError(
                msg,
                kind="timeout",
                meta_info=_build_error_meta("timeout", msg, include_stderr=True),
            )

        def wait_rpc_response(expected_id, step_name):
            while True:
                if watchdog_fired.is_set() or time.monotonic() >= deadline:
                    raise _timeout_error(f"agy timed out after {timeout:.0f}s during {step_name}")
                wait_slice = max(0.05, min(0.5, deadline - time.monotonic()))
                try:
                    item = event_q.get(timeout=wait_slice)
                except queue.Empty:
                    if proc.poll() is not None:
                        detail = "".join(stderr_lines).strip()
                        raise AgyError(
                            f"agy acp exited ({proc.returncode}) during {step_name}"
                            + (f": {clip(detail)}" if detail else ""),
                            meta_info={
                                "raw_error": {
                                    "proc_exit": {
                                        "returncode": proc.returncode,
                                        "step": step_name,
                                        **({"stderr_tail": detail} if detail else {}),
                                    }
                                },
                                "session_id": session_id,
                                "model": effective_model,
                                "effort": effective_effort,
                            },
                        )
                    continue
                tag = item[0]
                if tag == "timeout":
                    raise _timeout_error(f"agy timed out after {timeout:.0f}s during {step_name}")
                if tag == "stderr":
                    stderr_lines.append(item[1])
                    continue
                if tag == "eof_stdout":
                    detail = "".join(stderr_lines).strip()
                    raise AgyError(
                        f"agy acp closed stdout during {step_name}"
                        + (f": {clip(detail)}" if detail else ""),
                        meta_info={
                            "raw_error": {
                                "proc_exit": {
                                    "returncode": proc.poll(),
                                    "step": step_name,
                                    **({"stderr_tail": detail} if detail else {}),
                                }
                            },
                            "session_id": session_id,
                            "model": effective_model,
                            "effort": effective_effort,
                        },
                    )
                if tag == "steer":
                    # Queue early steer until prompt starts
                    early_steers.append(item[1])
                    continue
                if tag != "stdout":
                    continue
                line = item[1].strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == expected_id and "method" not in msg:
                    if "error" in msg and msg["error"]:
                        err = msg["error"]
                        em = _summarize_error_value(err, env=environment, secrets=secrets)
                        raw_err = {"acp_error": err if isinstance(err, (dict, list)) else {"message": str(err)}}
                        pcode = policy_guard.classify_agy_protocol_error(err)
                        if pcode:
                            raise AgyError(
                                f"agy acp {step_name} blocked by upstream policy ({pcode}): {clip(em)}",
                                kind="policy_blocked",
                                meta_info={
                                    "policy_code": pcode,
                                    "provider_error_code": policy_guard.extract_provider_error_code(
                                        err, fallback=pcode, env=environment
                                    ),
                                    "raw_error": raw_err,
                                    "session_id": session_id,
                                    "model": effective_model,
                                    "effort": effective_effort,
                                },
                            )
                        raise AgyError(
                            f"agy acp {step_name} error: {clip(em)}",
                            meta_info={
                                "provider_error_code": policy_guard.extract_provider_error_code(
                                    err, env=environment
                                ),
                                "raw_error": raw_err,
                                "session_id": session_id,
                                "model": effective_model,
                                "effort": effective_effort,
                            },
                        )
                    return msg.get("result") or {}
                # Buffer any notifications arriving during handshake
                buffered_stdout.append(msg)

        buffered_stdout = []

        # 1. ACP handshake
        send_rpc({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": 1,
                "clientInfo": {"name": "agy-run", "version": "2.0"},
                "capabilities": {},
            },
        })
        wait_rpc_response(1, "initialize")

        # 2. Create or resume session
        if resume_session_id:
            send_rpc({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/resume",
                "params": {"sessionId": resume_session_id, "cwd": cwd_utf8, "mcpServers": []},
            })
            sess_res = wait_rpc_response(2, "session/resume")
        else:
            send_rpc({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {"cwd": cwd_utf8, "mcpServers": []},
            })
            sess_res = wait_rpc_response(2, "session/new")

        session_id = validate_session_id(sess_res.get("sessionId"))
        if resume_session_id and session_id != resume_session_id:
            raise AgyError(f"agy resumed session {session_id}, expected {resume_session_id}")

        config_options = sess_res.get("configOptions") or []

        # 3. Configure model & reasoning effort
        target_model, implied_effort = match_acp_model(model, config_options)
        current_model = next(
            (c.get("currentValue") for c in config_options if c.get("id") == "model"),
            None,
        )
        if target_model and target_model != current_model:
            send_rpc({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/set_config_option",
                "params": {"sessionId": session_id, "configId": "model", "value": target_model},
            })
            mod_res = wait_rpc_response(3, "set model")
            config_options = mod_res.get("configOptions") or config_options

        desired_effort = effort if effort_explicit else (implied_effort or effort or "medium")
        effective_effort = match_acp_effort(target_model, desired_effort, effort_explicit, config_options)
        current_effort = next(
            (c.get("currentValue") for c in config_options if c.get("id") == "thought_level"),
            None,
        )
        if effective_effort and effective_effort != current_effort:
            send_rpc({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/set_config_option",
                "params": {
                    "sessionId": session_id,
                    "configId": "thought_level",
                    "value": effective_effort,
                },
            })
            wait_rpc_response(4, "set effort")

        effective_model = target_model or current_model or model

        resolved_ch = policy_guard.derive_channel("agy-run", model=effective_model)
        active_breaker = policy_guard.check_breaker(resolved_ch, env=environment, stderr=stderr)
        if active_breaker is not None:
            b_info = policy_guard.describe_open_breaker(resolved_ch, active_breaker)
            raise AgyError(
                b_info["summary"],
                kind="circuit_open",
                meta_info={
                    "local_short_circuit": True,
                    "policy_code": "circuit_open",
                    "exit_reason": "circuit_open",
                    "channel": resolved_ch,
                    "breaker": active_breaker,
                    "provider_error_code": b_info["cause"],
                    "raw_error": b_info["raw_error"],
                    "session_id": session_id,
                    "model": effective_model,
                    "effort": effective_effort,
                },
            )

        # 4. Acquire/transfer session lock, start SteerServer, publish session ID
        caller_owns_lock = on_lock_acquired is not None
        caller_had_pre_lock = caller_owns_lock and pre_lock_fd is not None
        lock_to_pass = pre_lock_fd
        pre_lock_fd = None
        steer_server = SteerServer(
            state_dir,
            session_id,
            on_socket_request,
            lock_fd=lock_to_pass,
            release_lock_on_close=not caller_had_pre_lock,
            sandbox=sandbox,
            protected_roots=protected_roots,
            sid_file=sid_file,
            out_file=out_file,
            secrets=secrets,
        )
        acquired_fd = steer_server.start(initial_meta={
            "cwd": cwd_utf8,
            "model": effective_model,
            "effort": effective_effort,
        })
        if on_lock_acquired is not None:
            with signals_ignored():
                on_lock_acquired(acquired_fd)
                steer_server._release_lock_on_close = False
        if on_session_ready is not None:
            on_session_ready(session_id, effective_model, effective_effort)

        if cancel_requested.is_set():
            return finish_cancelled()

        # 5. Send initial prompt and run main event + background-drain loop
        transcript_start = count_complete_lines(brain_transcript_path(session_id, environment))

        in_flight_prompts = []
        superseded_prompts = set()
        denied_calls = []
        queued_steers = []
        waiting_bg_drain = False
        bg_grace_until = 0.0
        untracked_in_prog_cmds = []
        bg_announced = set()
        stdout_eof = False

        def mark_in_progress_commands_drained():
            for tid in tool_order:
                if (
                    tools_by_id[tid].get("name") == "run_command"
                    and tools_by_id[tid].get("state") in ("pending", "in_progress")
                ):
                    tools_by_id[tid]["state"] = "drained"

        def send_prompt_rpc(text_body):
            nonlocal next_rpc_id
            pid = next_rpc_id
            next_rpc_id += 1
            in_flight_prompts.append(pid)
            send_rpc({
                "jsonrpc": "2.0",
                "id": pid,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": text_body}],
                },
            })
            return pid

        send_prompt_rpc(prompt)

        # Flush any steers that arrived between SteerServer.start() and first prompt
        for sreq in early_steers:
            event_q.put(("steer", sreq))
        early_steers.clear()

        def _raise_if_policy_blocked_before_steer(errors, reply_text):
            anchor_hit, tr_pre = _classify_turn_reply_policy(errors, reply_text)
            tr_code = tr_pre["policy_code"] if tr_pre["action"] == "block" else None
            anchor_code = anchor_hit["policy_code"] if anchor_hit is not None else None
            best_pcode = policy_guard.pick_higher_severity_policy_code(tr_code, anchor_code)
            if best_pcode is not None:
                raw_err = {}
                if errors:
                    raw_err["transcript_errors"] = list(errors)
                if anchor_hit is not None:
                    raw_err["filter_anchor"] = anchor_hit
                prov_code = (
                    policy_guard.extract_provider_error_code(
                        errors, fallback=best_pcode, env=environment
                    )
                    if (tr_code == best_pcode and errors)
                    else best_pcode
                )
                raise AgyError(
                    f"Gemini safety/policy filter blocked the turn ({best_pcode}).",
                    kind="policy_blocked",
                    meta_info={
                        "policy_code": best_pcode,
                        "provider_error_code": prov_code,
                        "raw_error": raw_err,
                        "session_id": session_id,
                        "model": effective_model,
                        "effort": effective_effort,
                    },
                )

        def handle_acp_message(msg):
            nonlocal waiting_bg_drain, bg_grace_until, final_wakeup_text, transcript_start
            # ServerRequest (permission prompt or elicitation form)
            if "id" in msg and "method" in msg:
                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "session/request_permission":
                    tc = params.get("toolCall") or {}
                    opts = params.get("options") or []
                    rej_id = next(
                        (
                            o["optionId"]
                            for o in opts
                            if isinstance(o, dict)
                            and o.get("optionId")
                            and (
                                "reject" in str(o.get("kind", "")).lower()
                                or "reject" in str(o["optionId"]).lower()
                                or "deny" in str(o["optionId"]).lower()
                            )
                        ),
                        opts[-1]["optionId"] if opts and isinstance(opts[-1], dict) else "deny",
                    )
                    denied_calls.append({
                        "name": tc.get("name") or "?",
                        "parameters": tc.get("args") or tc.get("rawInput") or {},
                    })
                    send_rpc({
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {"outcome": {"outcome": "selected", "optionId": rej_id}},
                    })
                else:
                    send_rpc({
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {
                            "code": -32601,
                            "message": f"ServerRequest {method} is not supported in headless agy-run",
                        },
                    })
                return False

            # JSON-RPC Response to session/prompt
            if "id" in msg and "method" not in msg:
                rid = msg.get("id")
                if rid not in in_flight_prompts:
                    return False
                in_flight_prompts.remove(rid)
                if "error" in msg and msg["error"]:
                    err = msg["error"]
                    em = _summarize_error_value(err, env=environment, secrets=secrets)
                    code = err.get("code") if isinstance(err, dict) else None
                    raw_err = {"acp_error": err if isinstance(err, (dict, list)) else {"message": str(err)}}
                    err_drain = inspect_transcript_drain(session_id, transcript_start, environment)
                    all_err_steps = _merge_transcript_errors(err_drain)
                    if all_err_steps:
                        raw_err["transcript_errors"] = all_err_steps
                    proto_code = policy_guard.classify_agy_protocol_error(err)
                    tr_code = None
                    if all_err_steps:
                        tr_cls = policy_guard.classify_agy_transcript_errors(
                            all_err_steps, recovered_cleanly=False
                        )
                        if tr_cls["action"] == "block":
                            tr_code = tr_cls["policy_code"]
                    pcode = policy_guard.pick_higher_severity_policy_code(proto_code, tr_code)
                    if pcode:
                        prov_src = all_err_steps if (tr_code == pcode and proto_code != pcode) else err
                        raise AgyError(
                            f"agy prompt blocked by upstream policy ({pcode}): {clip(em)}",
                            kind="policy_blocked",
                            meta_info={
                                "policy_code": pcode,
                                "provider_error_code": policy_guard.extract_provider_error_code(
                                    prov_src, fallback=pcode, env=environment
                                ),
                                "raw_error": raw_err,
                                "session_id": session_id,
                                "model": effective_model,
                                "effort": effective_effort,
                            },
                        )
                    raise AgyError(
                        f"agy prompt error: {clip(em)}",
                        kind="api" if code == -32000 else "error",
                        meta_info={
                            "provider_error_code": policy_guard.extract_provider_error_code(
                                err, env=environment
                            ),
                            "raw_error": raw_err,
                            "session_id": session_id,
                            "model": effective_model,
                            "effort": effective_effort,
                        },
                    )
                res = msg.get("result") or {}
                _merge_usage(turn_usage, res.get("usage"))
                raw_stop_camel = res.get("stopReason")
                raw_stop_snake = res.get("stop_reason")
                stop_reason = raw_stop_camel if raw_stop_camel is not None else raw_stop_snake
                reason_pairs = [
                    (rk, res.get(rk).strip())
                    for rk in ("stopReason", "finishReason", "blockReason", "stop_reason", "finish_reason", "block_reason")
                    if isinstance(res.get(rk), str) and res.get(rk).strip()
                ]
                sr_hits = [
                    (rv, policy_guard.classify_agy_stop_reason(rv))
                    for _, rv in reason_pairs
                ]
                res_err_code = policy_guard.classify_agy_protocol_error(res.get("error")) if res.get("error") else None
                res_pcode = policy_guard.pick_higher_severity_policy_code(
                    *(pc for _, pc in sr_hits), res_err_code
                )
                was_superseded = rid in superseded_prompts
                if was_superseded:
                    superseded_prompts.discard(rid)
                    if not res_pcode:
                        return False
                if res_pcode or (stop_reason and stop_reason not in ("end_turn",)):
                    raw_err = {}
                    if raw_stop_camel is not None and raw_stop_snake is not None and raw_stop_camel != raw_stop_snake:
                        raw_err["stopReason"] = raw_stop_camel
                        raw_err["stop_reason"] = raw_stop_snake
                    elif stop_reason is not None:
                        raw_err["stop_reason"] = stop_reason
                    for extra_k in ("error", "reason", "details", "blockReason", "finishReason", "block_reason", "finish_reason"):
                        if res.get(extra_k) is not None:
                            raw_err[extra_k] = res[extra_k]
                    if was_superseded:
                        raw_err["superseded_prompt"] = True
                    sr_drain = inspect_transcript_drain(session_id, transcript_start, environment)
                    all_err_steps = _merge_transcript_errors(sr_drain)
                    if all_err_steps:
                        raw_err["transcript_errors"] = all_err_steps
                    tr_code = None
                    if all_err_steps:
                        tr_cls = policy_guard.classify_agy_transcript_errors(
                            all_err_steps, recovered_cleanly=False
                        )
                        if tr_cls["action"] == "block":
                            tr_code = tr_cls["policy_code"]
                    sr_reply = (
                        final_wakeup_text
                        if final_wakeup_text is not None
                        else "".join(current_chunks)
                    )
                    sr_anchor = policy_guard.detect_agy_anchored_filter_notice(sr_reply)
                    if sr_anchor is not None:
                        raw_err["filter_anchor"] = sr_anchor
                    sr_anchor_code = sr_anchor["policy_code"] if sr_anchor is not None else None
                    pcode = policy_guard.pick_higher_severity_policy_code(res_pcode, tr_code, sr_anchor_code)
                    if pcode:
                        matched_raw = next((rv for rv, pc in sr_hits if pc == pcode), None) or (
                            str(stop_reason) if stop_reason and stop_reason != "end_turn" else pcode
                        )
                        raise AgyError(
                            f"agy ended turn with policy stopReason={matched_raw!r}",
                            kind="policy_blocked",
                            meta_info={
                                "policy_code": pcode,
                                "provider_error_code": matched_raw,
                                "raw_error": raw_err,
                                "session_id": session_id,
                                "model": effective_model,
                                "effort": effective_effort,
                            },
                        )
                    raise AgyError(
                        f"agy ended turn with stopReason={stop_reason!r}",
                        meta_info={
                            "provider_error_code": str(stop_reason),
                            "raw_error": raw_err,
                            "session_id": session_id,
                            "model": effective_model,
                            "effort": effective_effort,
                        },
                    )
                if in_flight_prompts:
                    return False

                # Check for forbidden IsDaemon=true before waiting on background tasks
                daemon_hits = [
                    tool_target(tools_by_id[tid])
                    for tid in tool_order
                    if _is_daemon_call(tools_by_id[tid])
                ]
                if daemon_hits:
                    d_msg = (
                        "agy started a daemon command (IsDaemon=true), which is forbidden in bounded agy-run tasks: "
                        + "; ".join(daemon_hits)
                    )
                    raise AgyError(
                        d_msg,
                        meta_info=_build_error_meta("daemon_command", d_msg, include_stderr=True, include_anchor=True),
                    )

                # Did any run_command turn into a background task (>WaitMsBeforeAsync)?
                in_prog_cmds = [
                    tid for tid in tool_order
                    if tools_by_id[tid].get("name") == "run_command"
                    and tools_by_id[tid].get("state") in ("pending", "in_progress")
                ]
                raw_drain = inspect_transcript_drain(session_id, transcript_start, environment)
                _merge_transcript_errors(raw_drain)
                drain_state = raw_drain if raw_drain is not None else _empty_transcript_drain()
                if drain_state["spawned"] and not drain_state["converged"]:
                    waiting_bg_drain = True
                    return False
                if drain_state["converged"]:
                    mark_in_progress_commands_drained()
                    drained_bg_tasks.update(drain_state["spawned"])
                    wakeup_tool_calls.extend(drain_state["wakeup_tool_calls"])
                    for uk, uv in drain_state["wakeup_usage"].items():
                        turn_usage[uk] = turn_usage.get(uk, 0) + uv
                    if drain_state["final_text"].strip():
                        final_wakeup_text = drain_state["final_text"]
                elif in_prog_cmds:
                    untracked_in_prog_cmds[:] = [
                        tool_target(tools_by_id[tid]) or "run_command"
                        for tid in in_prog_cmds
                    ]
                    waiting_bg_drain = True
                    bg_grace_until = time.monotonic() + 5.0
                    return False

                if queued_steers:
                    prev_reply = (
                        final_wakeup_text
                        if final_wakeup_text is not None
                        else "".join(current_chunks)
                    )
                    _raise_if_policy_blocked_before_steer(turn_transcript_errors, prev_reply)
                    combined = "\n\n".join(queued_steers)
                    queued_steers.clear()
                    prior_transcript_errors[:] = list(turn_transcript_errors)
                    transcript_start = count_complete_lines(brain_transcript_path(session_id, environment))
                    current_chunks.clear()
                    final_wakeup_text = None
                    send_prompt_rpc("[Caller steer]\n" + combined)
                    return False
                return True

            # Notification (session/update)
            if msg.get("method") == "session/update":
                upd = (msg.get("params") or {}).get("update") or {}
                utype = upd.get("sessionUpdate")
                if utype == "agent_message_chunk":
                    txt = (upd.get("content") or {}).get("text") or ""
                    if txt:
                        current_chunks.append(txt)
                elif utype in ("tool_call", "tool_call_update"):
                    tc_id = upd.get("toolCallId") or f"anon_{len(tool_order)}"
                    if tc_id not in tools_by_id:
                        tools_by_id[tc_id] = {}
                        tool_order.append(tc_id)
                    entry = tools_by_id[tc_id]
                    if upd.get("name"):
                        entry["name"] = upd["name"]
                    params = upd.get("args") if upd.get("args") is not None else upd.get("rawInput")
                    if isinstance(params, dict) and params:
                        entry["parameters"] = params
                    if upd.get("status"):
                        entry["state"] = upd["status"]
            return False

        done = False
        for buffered in buffered_stdout:
            if cancel_requested.is_set():
                break
            if handle_acp_message(buffered):
                done = True
                break
        buffered_stdout.clear()

        while not done:
            if cancel_requested.is_set():
                break
            if watchdog_fired.is_set() or time.monotonic() >= deadline:
                raise _timeout_error(f"agy did not finish within {timeout:.0f}s; killed")

            if waiting_bg_drain and not in_flight_prompts:
                raw_drain = inspect_transcript_drain(session_id, transcript_start, environment)
                _merge_transcript_errors(raw_drain)
                drain_state = raw_drain if raw_drain is not None else _empty_transcript_drain()
                new_bg = drain_state["spawned"] - bg_announced
                if new_bg and stderr is not None:
                    bg_announced.update(new_bg)
                    names = ", ".join(t.split("/")[-1] for t in sorted(new_bg))
                    write_stderr_utf8(
                        stderr,
                        f"[agy-run] Background command running ({names}), waiting for convergence...\n",
                    )
                if drain_state["converged"]:
                    # Brief settle re-check to ensure transcript flush is complete
                    if cancel_requested.wait(0.1):
                        break
                    raw_drain2 = inspect_transcript_drain(session_id, transcript_start, environment)
                    _merge_transcript_errors(raw_drain2)
                    drain_state = raw_drain2 if raw_drain2 is not None else _empty_transcript_drain()
                    if drain_state["converged"]:
                        waiting_bg_drain = False
                        mark_in_progress_commands_drained()
                        drained_bg_tasks.update(drain_state["spawned"])
                        wakeup_tool_calls.extend(drain_state["wakeup_tool_calls"])
                        for uk, uv in drain_state["wakeup_usage"].items():
                            turn_usage[uk] = turn_usage.get(uk, 0) + uv
                        if drain_state["final_text"].strip():
                            final_wakeup_text = drain_state["final_text"]
                        if queued_steers:
                            prev_reply = (
                                final_wakeup_text
                                if final_wakeup_text is not None
                                else "".join(current_chunks)
                            )
                            _raise_if_policy_blocked_before_steer(turn_transcript_errors, prev_reply)
                            combined = "\n\n".join(queued_steers)
                            queued_steers.clear()
                            prior_transcript_errors[:] = list(turn_transcript_errors)
                            transcript_start = count_complete_lines(brain_transcript_path(session_id, environment))
                            current_chunks.clear()
                            final_wakeup_text = None
                            send_prompt_rpc("[Caller steer]\n" + combined)
                            continue
                        done = True
                        break
                elif not drain_state["spawned"] and bg_grace_until and time.monotonic() >= bg_grace_until:
                    bg_msg = (
                        "agy ended turn with run_command still in_progress, and no background task appeared in transcript: "
                        + "; ".join(untracked_in_prog_cmds or ["<run_command>"])
                    )
                    raise AgyError(
                        bg_msg,
                        meta_info=_build_error_meta("bg_drain_error", bg_msg, include_stderr=True, include_anchor=True),
                    )

            try:
                item = event_q.get(timeout=0.1)
            except queue.Empty:
                if cancel_requested.is_set():
                    break
                if stdout_eof and proc.poll() is not None:
                    detail = "".join(stderr_lines).strip()
                    eof_drain = inspect_transcript_drain(session_id, transcript_start, environment)
                    all_err_steps = _merge_transcript_errors(eof_drain)
                    raw_eof = {
                        "proc_exit": {
                            "returncode": proc.returncode,
                            **({"stderr_tail": detail} if detail else {}),
                        }
                    }
                    if all_err_steps:
                        raw_eof["transcript_errors"] = all_err_steps
                    tr_code = None
                    if all_err_steps:
                        tr_cls = policy_guard.classify_agy_transcript_errors(
                            all_err_steps, recovered_cleanly=False
                        )
                        if tr_cls["action"] == "block":
                            tr_code = tr_cls["policy_code"]
                    detail_pcode = policy_guard.classify_policy_signal(message=detail) if detail else None
                    pcode = policy_guard.pick_higher_severity_policy_code(tr_code, detail_pcode)
                    if pcode:
                        raise AgyError(
                            f"agy acp exited ({proc.returncode}) after policy block ({pcode})"
                            + (f": {clip(detail)}" if detail else ""),
                            kind="policy_blocked",
                            meta_info={
                                "policy_code": pcode,
                                "provider_error_code": policy_guard.extract_provider_error_code(
                                    all_err_steps, fallback=pcode, env=environment
                                ),
                                "raw_error": raw_eof,
                                "session_id": session_id,
                                "model": effective_model,
                                "effort": effective_effort,
                            },
                        )
                    raise AgyError(
                        f"agy acp exited unexpectedly ({proc.returncode}) before turn converged"
                        + (f": {clip(detail)}" if detail else ""),
                        meta_info={
                            "raw_error": raw_eof,
                            "session_id": session_id,
                            "model": effective_model,
                            "effort": effective_effort,
                        },
                    )
                continue

            tag = item[0]
            if tag == "cancel" or cancel_requested.is_set():
                break
            if tag == "timeout":
                raise _timeout_error(f"agy did not finish within {timeout:.0f}s; killed")
            if tag == "stderr":
                stderr_lines.append(item[1])
                continue
            if tag == "eof_stderr":
                continue
            if tag == "eof_stdout":
                stdout_eof = True
                continue
            if tag == "steer":
                sreq = item[1]
                if not sreq.try_claim():
                    continue
                if cancel_requested.is_set():
                    sreq.reply({
                        "ok": False,
                        "cancelled": True,
                        "delivery_state": "not_sent",
                        "error": "session cancelling",
                    })
                    break
                steer_text = sreq.text
                if not steer_text:
                    sreq.reply({"ok": False, "error": "empty steer message"})
                elif in_flight_prompts:
                    for old_id in in_flight_prompts:
                        superseded_prompts.add(old_id)
                    current_chunks.clear()
                    final_wakeup_text = None
                    try:
                        new_pid = send_prompt_rpc("[Caller steer]\n" + steer_text)
                    except Exception as exc:
                        if cancel_requested.is_set():
                            sreq.reply({
                                "ok": False,
                                "cancelled": True,
                                "delivery_state": "unknown",
                                "error": "session cancelling",
                            })
                            break
                        sreq.reply({
                            "ok": False,
                            "cancelled": False,
                            "delivery_state": "unknown",
                            "error": str(exc),
                        })
                        raise
                    sreq.reply({
                        "ok": True,
                        "session_id": session_id,
                        "prompt_id": new_pid,
                        "mode": "live_steer",
                    })
                elif waiting_bg_drain:
                    queued_steers.append(steer_text)
                    sreq.reply({
                        "ok": True,
                        "session_id": session_id,
                        "mode": "queued_for_bg_drain",
                    })
                else:
                    sreq.reply({"ok": False, "error": "turn already finished; use --resume instead"})
                continue

            if tag == "stdout":
                raw = item[1].strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if handle_acp_message(msg):
                    done = True

        # Atomic terminal transition: distinguish running -> finishing vs cancelling vs failed (e.g. watchdog)
        with state_lock:
            if turn_phase == "running":
                turn_phase = "finishing"
                loop_closed.set()
                terminal_state = "finishing"
            elif turn_phase in ("cancelling", "cancelled"):
                terminal_state = "cancelling"
            else:
                terminal_state = "failed"
        if terminal_state == "cancelling":
            return finish_cancelled()
        if terminal_state == "failed":
            if watchdog_fired.is_set() or time.monotonic() >= deadline:
                raise _timeout_error(f"agy did not finish within {timeout:.0f}s; killed")
            fail_msg = "agy turn failed before completion"
            raise AgyError(
                fail_msg,
                meta_info=_build_error_meta("runtime_error", fail_msg, include_stderr=True, include_anchor=True),
            )

        drain_pending_steers("turn already finished; use --resume instead")

        # Clean shutdown of ACP server
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        with signals_ignored():
            cleanup_ok_val, cleanup_err_val = ensure_cleaned_up()
        if not cleanup_ok_val:
            clean_msg = cleanup_err_val or f"could not stop agy process group {proc_pgid}"
            raise AgyError(
                clean_msg,
                meta_info=_build_error_meta("cleanup_failed", clean_msg, include_stderr=True, include_anchor=True),
            )

        # Post-turn stream & tool validations
        all_tool_calls = [tools_by_id[tid] for tid in tool_order] + wakeup_tool_calls
        for tc in wakeup_tool_calls:
            if _is_daemon_call(tc):
                d_msg = (
                    "agy started a daemon command (IsDaemon=true) during background wakeup: "
                    + tool_target(tc)
                )
                raise AgyError(
                    d_msg,
                    meta_info=_build_error_meta("daemon_command", d_msg, include_stderr=True, include_anchor=True),
                )

        if denied_calls:
            attempted = "; ".join(f"{c.get('name')} {tool_target(c)}".strip() for c in denied_calls)
            den_msg = f"agy requested interactive permission (denied in headless mode): {attempted}"
            raise AgyError(
                den_msg,
                kind="denied",
                meta_info=_build_error_meta("denied", den_msg, include_stderr=True, include_anchor=True),
            )

        allowed = set(allowed_tools) | INTERNAL_TOOLS
        bad_tools = [c for c in all_tool_calls if c.get("name") and c.get("name") not in allowed]
        if bad_tools:
            bad_msg = (
                "agy called tools outside this sandbox mode: "
                + "; ".join(f"{c.get('name')} {tool_target(c)}".strip() for c in bad_tools)
            )
            raise AgyError(
                bad_msg,
                kind="tool",
                meta_info=_build_error_meta("tool", bad_msg, include_stderr=True, include_anchor=True),
            )

        response = (
            final_wakeup_text
            if final_wakeup_text is not None
            else "".join(current_chunks)
        )
        final_drain = inspect_transcript_drain(session_id, transcript_start, environment)
        _merge_transcript_errors(final_drain)

        anchor_hit, tr_cls = _classify_turn_reply_policy(turn_transcript_errors, response)
        if tr_cls["action"] == "block":
            raw_err = {"transcript_errors": list(turn_transcript_errors)}
            if anchor_hit is not None:
                raw_err["filter_anchor"] = anchor_hit
            pcode = policy_guard.pick_higher_severity_policy_code(
                tr_cls["policy_code"],
                anchor_hit["policy_code"] if anchor_hit is not None else None,
            ) or tr_cls["policy_code"]
            raise AgyError(
                f"Gemini safety/policy filter blocked the turn ({pcode}).",
                kind="policy_blocked",
                meta_info={
                    "policy_code": pcode,
                    "provider_error_code": policy_guard.extract_provider_error_code(
                        turn_transcript_errors, fallback=pcode, env=environment
                    ),
                    "raw_error": raw_err,
                    "session_id": session_id,
                    "model": effective_model,
                    "effort": effective_effort,
                },
            )
        if anchor_hit is not None:
            pcode = anchor_hit["policy_code"]
            raw_err = {"filter_anchor": anchor_hit}
            if turn_transcript_errors:
                raw_err["transcript_errors"] = list(turn_transcript_errors)
            raise AgyError(
                f"Gemini's safety filter blocked the answer ({pcode}, form {anchor_hit['form']}).",
                kind="policy_blocked",
                meta_info={
                    "policy_code": pcode,
                    "provider_error_code": pcode,
                    "raw_error": raw_err,
                    "session_id": session_id,
                    "model": effective_model,
                    "effort": effective_effort,
                },
            )
        if not response.strip():
            detail = "".join(stderr_lines).strip()
            raw_err = {
                "proc_exit": {
                    "message": "agy returned an empty answer",
                    **({"stderr_tail": detail} if detail else {}),
                }
            }
            if turn_transcript_errors:
                raw_err["transcript_errors"] = list(turn_transcript_errors)
            raise AgyError(
                "agy returned an empty answer" + (f": {clip(detail, 500)}" if detail else ""),
                kind="empty_response",
                meta_info={
                    "exit_reason": "empty_response",
                    "raw_error": raw_err,
                    "session_id": session_id,
                    "model": effective_model,
                    "effort": effective_effort,
                },
            )

        with state_lock:
            turn_phase = "completed"

        return {
            "status": "completed",
            "response": response,
            "session_id": session_id,
            "model": effective_model,
            "effort": effective_effort,
            "turn_usage": turn_usage,
            "tool_calls": all_tool_calls,
            "bg_tasks_drained": len(drained_bg_tasks),
            "seconds": round(time.monotonic() - started, 1),
            "transcript_errors": list(turn_transcript_errors),
            "transcript_policy": tr_cls,
        }

    except BaseException as exc:
        propagating_exc = exc
        with signals_ignored():
            with state_lock:
                won_cancel = turn_phase in ("cancelling", "cancelled")
                won_timeout = watchdog_won or (
                    watchdog_fired.is_set() and turn_phase == "running"
                )
                if not won_cancel and turn_phase in ("running", "finishing"):
                    turn_phase = "failed"
                    loop_closed.set()
            if won_cancel:
                propagating_exc = None
                return finish_cancelled()
            if proc is not None:
                ensure_cleaned_up()
            if isinstance(exc, Cancelled):
                _attach_cancel_meta(exc)
            if (
                won_timeout
                and not isinstance(exc, (Cancelled, KeyboardInterrupt, SystemExit))
                and not (isinstance(exc, AgyError) and exc.kind in ("timeout", "sigint", "sigterm"))
            ):
                timeout_exc = _timeout_error(f"agy did not finish within {timeout:.0f}s; killed")
                propagating_exc = timeout_exc
                raise timeout_exc from exc
        raise
    finally:
        cleanup_cancelled = None
        cleanup_held = signals_held()
        with cleanup_held:
            with state_lock:
                if turn_phase == "running":
                    turn_phase = "failed"
                loop_closed.set()
                is_cancelled_phase = turn_phase in ("cancelling", "cancelled")
            drain_msg = (
                "session cancelling"
                if is_cancelled_phase
                else "turn already finished; use --resume instead"
            )
            try:
                drain_pending_steers(drain_msg)
            except Cancelled as c_exc:
                if cleanup_cancelled is None:
                    cleanup_cancelled = c_exc
            if watchdog is not None:
                try:
                    watchdog.cancel()
                except Cancelled as c_exc:
                    if cleanup_cancelled is None:
                        cleanup_cancelled = c_exc
            try:
                if proc is not None:
                    cleaned_ok = False
                    try:
                        cleaned_ok, _ = ensure_cleaned_up()
                    except Cancelled as c_exc:
                        if cleanup_cancelled is None:
                            cleanup_cancelled = c_exc
                    skip_streams = []
                    for stream, rt in reader_entries:
                        try:
                            rt.join(timeout=0.5 if cleaned_ok else 0.1)
                        except Cancelled as c_exc:
                            if cleanup_cancelled is None:
                                cleanup_cancelled = c_exc
                            try:
                                rt.join(timeout=0.5 if cleaned_ok else 0.1)
                            except Cancelled:
                                pass
                        if rt.is_alive():
                            skip_streams.append(stream)
                    try:
                        _close_proc_pipes(proc, skip_streams=skip_streams)
                    except Cancelled as c_exc:
                        if cleanup_cancelled is None:
                            cleanup_cancelled = c_exc
                        try:
                            _close_proc_pipes(proc, skip_streams=skip_streams)
                        except Cancelled:
                            pass
            finally:
                try:
                    if steer_server is not None:
                        try:
                            steer_server.close()
                        except Cancelled as c_exc:
                            if cleanup_cancelled is None:
                                cleanup_cancelled = c_exc
                finally:
                    try:
                        drain_pending_steers(drain_msg)
                    except Cancelled as c_exc:
                        if cleanup_cancelled is None:
                            cleanup_cancelled = c_exc
                    if pre_lock_fd is not None and not caller_owns_lock:
                        try:
                            release_session_lock(pre_lock_fd)
                        except Cancelled as c_exc:
                            if cleanup_cancelled is None:
                                cleanup_cancelled = c_exc
        if cleanup_cancelled is None and cleanup_held.pending:
            for sig in dict.fromkeys(cleanup_held.pending):
                if cleanup_held.saved.get(sig) is raise_cancelled:
                    cleanup_cancelled = Cancelled(sig)
                    break
        keep_propagating = (
            _is_policy_propagating_exc(propagating_exc)
            or isinstance(propagating_exc, Cancelled)
        )
        if cleanup_cancelled is not None:
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    if signal.getsignal(sig) is raise_cancelled:
                        signal.signal(sig, signal.SIG_IGN)
                except ValueError:
                    pass
            if not keep_propagating:
                raise _attach_cancel_meta(cleanup_cancelled)
        elif cleanup_held.pending and not keep_propagating:
            cleanup_held.release()


# ---------------------------------------------------------------- files & memory helpers

def _stat_dev_ino(path, follow_symlinks=True):
    try:
        st = os.stat(str(path)) if follow_symlinks else os.lstat(str(path))
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _is_subpath_lexical(child, parent):
    c = os.path.normpath(str(child))
    p = os.path.normpath(str(parent))
    return c == p or c.startswith(p if p == os.sep else p + os.sep)


def path_is_within_root(candidate_path, root_dir):
    cand_abs = os.path.abspath(os.path.expanduser(str(candidate_path)))
    root_abs = os.path.abspath(os.path.expanduser(str(root_dir)))
    cand_real = os.path.realpath(cand_abs)
    root_real = os.path.realpath(root_abs)
    parent_real = os.path.realpath(os.path.dirname(cand_abs))
    replace_loc = os.path.join(parent_real, os.path.basename(cand_abs))
    if (
        _is_subpath_lexical(cand_real, root_real)
        or _is_subpath_lexical(cand_abs, root_abs)
        or _is_subpath_lexical(replace_loc, root_real)
    ):
        return True
    root_id = _stat_dev_ino(root_real, True)
    if root_id is None:
        return False
    for cur in (cand_abs, cand_real):
        seen = set()
        while cur and cur not in seen:
            seen.add(cur)
            if _stat_dev_ino(cur, True) == root_id or _stat_dev_ino(cur, False) == root_id:
                return True
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    return False


def _dir_is_case_insensitive(dir_path):
    """Zero-write probe of whether dir_path's volume treats ASCII filenames case-insensitively."""
    try:
        base_st = os.lstat(dir_path)
    except OSError:
        return sys.platform == "darwin"
    target_dev = base_st.st_dev
    try:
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
    except OSError:
        pass
    cur = dir_path
    seen = set()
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


def paths_alias(path_a, path_b):
    abs_a = os.path.abspath(os.path.expanduser(str(path_a)))
    abs_b = os.path.abspath(os.path.expanduser(str(path_b)))
    real_a = os.path.realpath(abs_a)
    real_b = os.path.realpath(abs_b)
    if real_a == real_b or abs_a == abs_b:
        return True
    for follow in (True, False):
        st_a = _stat_dev_ino(abs_a, follow)
        if st_a is not None and st_a == _stat_dev_ino(abs_b, follow):
            return True
    par_a, par_b = os.path.dirname(real_a), os.path.dirname(real_b)
    pid_a = _stat_dev_ino(par_a, True)
    if pid_a is not None and pid_a == _stat_dev_ino(par_b, True):
        na, nb = os.path.basename(real_a), os.path.basename(real_b)
        return na == nb or (na.lower() == nb.lower() and _dir_is_case_insensitive(par_a))

    def _split_missing(p):
        tail = []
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

def claude_memory_dir(cwd, environment=None):
    """Claude Code's project memory directory for cwd, or None when there is none."""
    # 1. Repo-local .agents/memory/MEMORY.md
    local_mem = Path(cwd) / ".agents" / "memory"
    if (local_mem / "MEMORY.md").is_file():
        return local_mem
    # 2. ~/.claude/projects/<encoded-path>/memory/MEMORY.md
    projects = home_dir(environment) / ".claude" / "projects"
    seen = []
    for form in (os.path.abspath(str(cwd)), os.path.realpath(str(cwd))):
        name = re.sub(r"[^A-Za-z0-9]", "-", form)
        if name in seen:
            continue
        seen.append(name)
        candidate = projects / name / "memory"
        if (candidate / "MEMORY.md").is_file():
            return candidate
    return None


def is_within(path, root):
    try:
        Path(os.path.realpath(str(path))).relative_to(os.path.realpath(str(root)))
        return True
    except ValueError:
        return False
