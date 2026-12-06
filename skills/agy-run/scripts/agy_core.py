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
import fcntl
import hashlib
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
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[^\s,;\"']+")
_SK_RE = re.compile(r"(?i)\bsk-[A-Za-z0-9._*~-]{4,}")
_KV_PREFIX = (
    r"(?i)(?<![A-Za-z0-9_])([\"']?"
    r"(?:api[_ -]?key|access[_ -]?token|auth[_ -]?token|password|passwd|credential|secret|token)"
    r"[\"']?\s*[:=]\s*)"
)
_KV_QUOTED_RE = re.compile(_KV_PREFIX + r"([\"'])(.*?)\2")
_KV_UNQUOTED_RE = re.compile(_KV_PREFIX + r"[^\s,;\"']+")

FILTER_NOTICE = "This request was blocked by Gemini's filters"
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

    def __init__(self, message, kind="error"):
        super().__init__(message)
        self.kind = kind


class Cancelled(BaseException):
    """SIGINT/SIGTERM arrived; unwinds past normal error handling."""

    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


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
    out = str(text)
    for sec in secrets:
        if sec and len(sec) >= 6:
            out = out.replace(sec, "[REDACTED]")
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _SK_RE.sub("sk-[REDACTED]", out)
    out = _KV_QUOTED_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]{m.group(2)}", out)
    out = _KV_UNQUOTED_RE.sub(lambda m: f"{m.group(1)}[REDACTED]", out)
    return out


def sanitize_json_value(value, secrets=()):
    if isinstance(value, str):
        return sanitize(value, secrets)
    if isinstance(value, dict):
        return {k: sanitize_json_value(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_json_value(v, secrets) for v in value]
    if isinstance(value, tuple):
        return [sanitize_json_value(v, secrets) for v in value]
    return value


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


def validate_session_id(value):
    try:
        return str(uuid.UUID(str(value).strip()))
    except (AttributeError, TypeError, ValueError) as exc:
        raise AgyError(f"invalid session UUID: {value!r}") from exc


def resolve_session_id_arg(value, environment=None, startup_cwd=None):
    candidate = str(value or "").strip()
    if not candidate:
        raise AgyError("invalid session UUID: ''")
    try:
        return str(uuid.UUID(candidate))
    except ValueError:
        pass
    expanded = expand_path_with_env(candidate, environment=environment, base_dir=startup_cwd)
    path = Path(expanded)
    if path.is_dir():
        raise AgyError(f"session ID path is a directory, not a file: {fs_to_utf8_text(candidate)}")
    if path.is_file():
        try:
            content = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            raise AgyError(f"failed to read session ID file {fs_to_utf8_text(path)}: {exc}") from exc
        return validate_session_id(content)
    return validate_session_id(candidate)


def atomic_write(path, text):
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix="." + target.name + ".")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        tmp = None
    finally:
        if fd is not None:
            os.close(fd)
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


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


def _close_proc_pipes(proc):
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def stop_group(proc, grace=STOP_GRACE):
    """SIGINT first, then SIGTERM, then SIGKILL across the child session group."""
    if proc is None:
        return
    try:
        try:
            pgid = os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError):
            pgid = proc.pid
        for sig, wait in ((signal.SIGINT, grace), (signal.SIGTERM, 3.0), (signal.SIGKILL, 5.0)):
            if proc.poll() is not None and not group_alive(pgid):
                return
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if proc.poll() is not None and not group_alive(pgid):
                    return
                time.sleep(0.05)
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        if group_alive(pgid):
            raise AgyError(f"could not stop agy process group {pgid}")
    finally:
        try:
            if proc.poll() is not None:
                proc.wait(timeout=0.1)
        except Exception:
            pass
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
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise AgyError(f"failed to open session lock {fs_to_utf8_text(lock_path)}: {exc}") from exc
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise AgyError(
            f"session {session_id} already has an active agy-run turn running; "
            "use --steer or wait for it to finish"
        ) from exc
    return fd


def release_session_lock(lock_fd):
    if lock_fd is None:
        return
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(lock_fd)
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
            srv.listen(4)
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
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(5.0)
                    raw = b""
                    while len(raw) < 1024 * 1024:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        raw += chunk
                        if b"\n" in raw:
                            break
                    req = json.loads(raw.decode("utf-8", errors="replace").strip())
                    resp = self.handler(req)
                except Exception as exc:
                    resp = {"ok": False, "error": str(exc)}
                safe_resp = sanitize_json_value(resp, self.secrets)
                try:
                    conn.sendall((json.dumps(safe_resp, ensure_ascii=False) + "\n").encode("utf-8"))
                except OSError:
                    pass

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


def steer_active_session(state_dir, session_id, message, timeout=10.0):
    """Deliver a live steer message to a running agy_run.py process."""
    session_id = validate_session_id(session_id)
    if not message or not message.strip():
        raise AgyError("steer message cannot be empty")
    timeout_val = float(timeout)
    if not math.isfinite(timeout_val) or timeout_val <= 0:
        raise AgyError("steer timeout must be a finite positive number", kind="usage")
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

    sock_file = None
    for cand in ordered_cands:
        if os.path.lexists(str(cand)):
            _validate_socket_endpoint(cand)
            sock_file = cand
            break

    if sock_file is None:
        raise AgyError(
            f"no active agy-run turn found for session {session_id} (socket not present); "
            "use --resume instead"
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
    }
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return empty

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

    for idx, step in enumerate(steps):
        stype = step.get("type")
        content = step.get("content") or ""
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
    loop_closed = threading.Event()
    proc = None
    steer_server = None
    watchdog = None
    watchdog_fired = threading.Event()
    next_rpc_id = 10

    def send_rpc(payload):
        if proc is None or proc.stdin is None:
            raise AgyError("agy acp stdin is closed")
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            raise AgyError(f"failed to write to agy acp stdin: {exc}") from exc

    def drain_pending_steers():
        finished_resp = {
            "ok": False,
            "cancelled": True,
            "delivery_state": "not_sent",
            "error": "turn already finished; use --resume instead",
        }
        for sreq in early_steers:
            if sreq.try_claim():
                sreq.reply(finished_resp)
        early_steers.clear()
        while True:
            try:
                ev = event_q.get_nowait()
            except queue.Empty:
                break
            if ev[0] == "steer":
                sreq = ev[1]
                if sreq.try_claim():
                    sreq.reply(finished_resp)

    def on_socket_request(req):
        if not isinstance(req, dict) or req.get("action") != "steer":
            return {"ok": False, "cancelled": True, "delivery_state": "not_sent", "error": "invalid steer request action"}
        raw_text = req.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return {"ok": False, "cancelled": True, "delivery_state": "not_sent", "error": "empty steer message"}
        if loop_closed.is_set():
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
        event_q.put(("steer", sreq))
        if loop_closed.is_set() and sreq.try_claim():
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
        watchdog_fired.set()
        if proc is not None:
            try:
                stop_group(proc)
            except Exception:
                pass
        event_q.put(("timeout", ""))

    held = signals_held()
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
            except FileNotFoundError:
                pass
        held.release()
        if proc is None:
            raise AgyError(f"{cmd[0]} not found on PATH (Antigravity CLI)")

        watchdog = threading.Timer(float(timeout), on_watchdog)
        watchdog.daemon = True
        watchdog.start()

        _start_reader(proc.stdout, "stdout", event_q)
        _start_reader(proc.stderr, "stderr", event_q)

        stderr_lines = []

        def wait_rpc_response(expected_id, step_name):
            while True:
                if watchdog_fired.is_set() or time.monotonic() >= deadline:
                    raise AgyError(f"agy timed out after {timeout:.0f}s during {step_name}", kind="timeout")
                wait_slice = max(0.05, min(0.5, deadline - time.monotonic()))
                try:
                    item = event_q.get(timeout=wait_slice)
                except queue.Empty:
                    if proc.poll() is not None:
                        detail = "".join(stderr_lines).strip()
                        raise AgyError(
                            f"agy acp exited ({proc.returncode}) during {step_name}"
                            + (f": {clip(detail)}" if detail else "")
                        )
                    continue
                tag = item[0]
                if tag == "timeout":
                    raise AgyError(f"agy timed out after {timeout:.0f}s during {step_name}", kind="timeout")
                if tag == "stderr":
                    stderr_lines.append(item[1])
                    continue
                if tag == "eof_stdout":
                    detail = "".join(stderr_lines).strip()
                    raise AgyError(
                        f"agy acp closed stdout during {step_name}"
                        + (f": {clip(detail)}" if detail else "")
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
                        em = err.get("message") if isinstance(err, dict) else str(err)
                        raise AgyError(f"agy acp {step_name} error: {clip(em)}")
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

        # 5. Send initial prompt and run main event + background-drain loop
        transcript_start = count_complete_lines(brain_transcript_path(session_id, environment))

        in_flight_prompts = []
        superseded_prompts = set()
        current_chunks = []
        tools_by_id = {}
        tool_order = []
        denied_calls = []
        turn_usage = {}
        queued_steers = []
        waiting_bg_drain = False
        bg_grace_until = 0.0
        untracked_in_prog_cmds = []
        bg_announced = set()
        drained_bg_tasks = set()
        final_wakeup_text = None
        wakeup_tool_calls = []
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
                    em = err.get("message") if isinstance(err, dict) else str(err)
                    code = err.get("code") if isinstance(err, dict) else None
                    raise AgyError(f"agy prompt error: {clip(em)}", kind="api" if code == -32000 else "error")
                res = msg.get("result") or {}
                _merge_usage(turn_usage, res.get("usage"))
                stop_reason = res.get("stopReason")
                if rid in superseded_prompts:
                    superseded_prompts.discard(rid)
                    return False
                if stop_reason and stop_reason not in ("end_turn",):
                    raise AgyError(f"agy ended turn with stopReason={stop_reason!r}")
                if in_flight_prompts:
                    return False

                # Check for forbidden IsDaemon=true before waiting on background tasks
                daemon_hits = [
                    tool_target(tools_by_id[tid])
                    for tid in tool_order
                    if _is_daemon_call(tools_by_id[tid])
                ]
                if daemon_hits:
                    raise AgyError(
                        "agy started a daemon command (IsDaemon=true), which is forbidden in bounded agy-run tasks: "
                        + "; ".join(daemon_hits)
                    )

                # Did any run_command turn into a background task (>WaitMsBeforeAsync)?
                in_prog_cmds = [
                    tid for tid in tool_order
                    if tools_by_id[tid].get("name") == "run_command"
                    and tools_by_id[tid].get("state") in ("pending", "in_progress")
                ]
                drain_state = inspect_transcript_drain(session_id, transcript_start, environment)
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
                    combined = "\n\n".join(queued_steers)
                    queued_steers.clear()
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
            if handle_acp_message(buffered):
                done = True
                break
        buffered_stdout.clear()

        while not done:
            if watchdog_fired.is_set() or time.monotonic() >= deadline:
                raise AgyError(f"agy did not finish within {timeout:.0f}s; killed", kind="timeout")

            if waiting_bg_drain and not in_flight_prompts:
                drain_state = inspect_transcript_drain(session_id, transcript_start, environment)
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
                    time.sleep(0.1)
                    drain_state = inspect_transcript_drain(session_id, transcript_start, environment)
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
                            combined = "\n\n".join(queued_steers)
                            queued_steers.clear()
                            transcript_start = count_complete_lines(brain_transcript_path(session_id, environment))
                            current_chunks.clear()
                            final_wakeup_text = None
                            send_prompt_rpc("[Caller steer]\n" + combined)
                            continue
                        done = True
                        break
                elif not drain_state["spawned"] and bg_grace_until and time.monotonic() >= bg_grace_until:
                    raise AgyError(
                        "agy ended turn with run_command still in_progress, and no background task appeared in transcript: "
                        + "; ".join(untracked_in_prog_cmds or ["<run_command>"])
                    )

            try:
                item = event_q.get(timeout=0.1)
            except queue.Empty:
                if stdout_eof and proc.poll() is not None:
                    detail = "".join(stderr_lines).strip()
                    raise AgyError(
                        f"agy acp exited unexpectedly ({proc.returncode}) before turn converged"
                        + (f": {clip(detail)}" if detail else "")
                    )
                continue

            tag = item[0]
            if tag == "timeout":
                raise AgyError(f"agy did not finish within {timeout:.0f}s; killed", kind="timeout")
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

        loop_closed.set()
        drain_pending_steers()

        # Clean shutdown of ACP server
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        with signals_ignored():
            stop_group(proc)

        # Post-turn stream & tool validations
        all_tool_calls = [tools_by_id[tid] for tid in tool_order] + wakeup_tool_calls
        for tc in wakeup_tool_calls:
            if _is_daemon_call(tc):
                raise AgyError(
                    "agy started a daemon command (IsDaemon=true) during background wakeup: "
                    + tool_target(tc)
                )

        if denied_calls:
            attempted = "; ".join(f"{c.get('name')} {tool_target(c)}".strip() for c in denied_calls)
            raise AgyError(
                f"agy requested interactive permission (denied in headless mode): {attempted}",
                kind="denied",
            )

        allowed = set(allowed_tools) | INTERNAL_TOOLS
        bad_tools = [c for c in all_tool_calls if c.get("name") and c.get("name") not in allowed]
        if bad_tools:
            raise AgyError(
                "agy called tools outside this sandbox mode: "
                + "; ".join(f"{c.get('name')} {tool_target(c)}".strip() for c in bad_tools),
                kind="tool",
            )

        response = (
            final_wakeup_text
            if final_wakeup_text is not None
            else "".join(current_chunks)
        )
        if FILTER_NOTICE in response:
            raise AgyError(
                "Gemini's safety filter blocked the answer. Retry or rephrase the prompt.",
                kind="filtered",
            )
        if not response.strip():
            detail = "".join(stderr_lines).strip()
            raise AgyError("agy returned an empty answer" + (f": {clip(detail, 500)}" if detail else ""))

        return {
            "response": response,
            "session_id": session_id,
            "model": effective_model,
            "effort": effective_effort,
            "turn_usage": turn_usage,
            "tool_calls": all_tool_calls,
            "bg_tasks_drained": len(drained_bg_tasks),
            "seconds": round(time.monotonic() - started, 1),
        }

    except BaseException:
        if proc is not None:
            with signals_ignored():
                stop_group(proc)
        raise
    finally:
        loop_closed.set()
        drain_pending_steers()
        if watchdog is not None:
            watchdog.cancel()
        try:
            if proc is not None:
                with signals_ignored():
                    stop_group(proc)
        finally:
            try:
                if steer_server is not None:
                    steer_server.close()
            finally:
                drain_pending_steers()
                if pre_lock_fd is not None and not caller_owns_lock:
                    release_session_lock(pre_lock_fd)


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
