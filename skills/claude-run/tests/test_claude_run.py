#!/usr/bin/env python3
"""Comprehensive Layer 1 (U01-U33) and Layer 2 (I01-I29) test suite for claude-run.

Pure Python 3.8+ standard library (unittest only).
Tests real subprocess pipes, Unix domain sockets, flock, signals, process groups,
UTF-8 / LC_ALL=C boundaries, and high-fidelity bidirectional stream-json races.
"""

import ast
import base64
import errno
import fcntl
import io
import json
import os
import queue
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import suppress
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(TESTS_DIR)
SCRIPTS_DIR = os.path.join(SKILL_DIR, "scripts")
CLAUDE_RUN_SCRIPT = os.path.join(SCRIPTS_DIR, "claude_run.py")

for _p in (SCRIPTS_DIR, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import claude_core as core  # noqa: E402
import claude_run as cli  # noqa: E402
from fake_claude import FakeClaudeFixture  # noqa: E402


# ---------------------------------------------------------------- helpers


def _wait_for_file(path: str, timeout: float = 8.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if os.path.exists(path):
            return True
        time.sleep(0.015)
    return os.path.exists(path)


def _wait_for_pid_dead(pid: int, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.02)
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True


def _parse_meta(stderr_text: str) -> Optional[Dict[str, Any]]:
    meta = None
    for line in stderr_text.splitlines():
        if line.startswith(core.META_PREFIX):
            meta = json.loads(line[len(core.META_PREFIX):])
    return meta


def _parse_session_ids(stderr_text: str) -> List[str]:
    out: List[str] = []
    for line in stderr_text.splitlines():
        if line.startswith(core.SESSION_ID_PREFIX):
            out.append(line[len(core.SESSION_ID_PREFIX):].strip())
    return out


def _touch(path: str, text: str = "go\n") -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(text.encode("utf-8"))
    os.replace(tmp, path)


def _send_raw_socket(sock_path: str, payload: bytes, timeout: float = 5.0) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_path)
        try:
            s.sendall(payload)
        except OSError:
            pass
        chunks: List[bytes] = []
        while True:
            try:
                data = s.recv(65536)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        return b"".join(chunks)


class _MemBytesStream:
    """In-memory stream exposing .buffer and configurable .isatty()."""

    def __init__(self, initial: bytes = b"", tty: bool = False) -> None:
        self.buffer = io.BytesIO(initial)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty

    def getvalue_text(self) -> str:
        return self.buffer.getvalue().decode("utf-8", errors="replace")


def _clean_base_env(home_dir: str, state_dir: str, config_dir: str, fake: Optional[FakeClaudeFixture] = None) -> Dict[str, str]:
    env: Dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": home_dir,
        "CLAUDE_CONFIG_DIR": config_dir,
        "CLAUDE_RUN_STATE_DIR": state_dir,
    }
    if fake is not None:
        env["CLAUDE_BIN"] = fake.bin_path
        env["FAKE_CLAUDE_DIR"] = fake.data_dir
    return env


def _run_cli_subprocess(
    args: Sequence[str],
    env: Dict[str, str],
    cwd: Optional[str] = None,
    stdin_bytes: Optional[bytes] = None,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, CLAUDE_RUN_SCRIPT] + list(args),
        cwd=cwd,
        env=env,
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def _spawn_cli_subprocess(
    args: Sequence[str],
    env: Dict[str, str],
    cwd: Optional[str] = None,
) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, CLAUDE_RUN_SCRIPT] + list(args),
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _cleanup_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        with suppress(OSError):
            proc.kill()
    with suppress(Exception):
        proc.communicate(timeout=3.0)
    for s in (proc.stdin, proc.stdout, proc.stderr):
        if s is not None:
            with suppress(OSError):
                s.close()


# ---------------------------------------------------------------- Layer 1: Unit Tests (U01-U33)


class TestLayer1Unit(unittest.TestCase):
    """Millisecond-scale pure unit tests covering DESIGN.md U01-U33."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(dir="/tmp", prefix="cr-u-")
        self.root = os.path.realpath(self._td.name)
        self.home = os.path.join(self.root, "home")
        self.state = os.path.join(self.root, "state")
        self.config = os.path.join(self.root, "config")
        self.ws = os.path.join(self.root, "ws")
        for d in (self.home, self.state, self.config, self.ws):
            os.makedirs(d, exist_ok=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _run_main_captured(
        self,
        argv: Sequence[str],
        env: Optional[Dict[str, str]] = None,
        stdin_bytes: bytes = b"",
        stdin_tty: bool = False,
    ) -> Tuple[int, str, str]:
        in_s = _MemBytesStream(stdin_bytes, tty=stdin_tty)
        out_s = _MemBytesStream()
        err_s = _MemBytesStream()
        base_env = _clean_base_env(self.home, self.state, self.config)
        if env:
            base_env.update(env)
        # Capture argparse SystemExit stderr too
        buf_err = io.StringIO()
        buf_out = io.StringIO()
        with mock.patch("sys.stderr", buf_err), mock.patch("sys.stdout", buf_out):
            rc = cli.main(argv=argv, environment=base_env, stdin_stream=in_s, stdout_stream=out_s, stderr_stream=err_s)
        return rc, out_s.getvalue_text() + buf_out.getvalue(), err_s.getvalue_text() + buf_err.getvalue()

    # U01: CLI mutual exclusions -> exit 2
    def test_u01_cli_mutual_exclusions_and_exit2(self) -> None:
        u = str(uuid.uuid4())
        bad_cases: List[List[str]] = [
            ["hello", "--prompt-file", "/tmp/x"],
            ["--resume", u, "--steer", u, "msg"],
            ["-s", "read-only", "--write", "hi"],
            ["-s", "read-only", "--yolo", "hi"],
            ["--write", "--yolo", "hi"],
            ["-s", "workspace-write", "--write", "--yolo", "hi"],
            ["--interrupt", "hi"],
            ["--resume", u, "--interrupt", "hi"],
            # --steer combined with session config options
            ["--steer", u, "-m", "opus", "msg"],
            ["--steer", u, "-e", "high", "msg"],
            ["--steer", u, "-C", self.ws, "msg"],
            ["--steer", u, "--add-dir", self.ws, "msg"],
            ["--steer", u, "-s", "read-only", "msg"],
            ["--steer", u, "--write", "msg"],
            ["--steer", u, "--yolo", "msg"],
            ["--steer", u, "--profile", "ext", "msg"],
            ["--steer", u, "--max-turns", "2", "msg"],
            ["--steer", u, "--session-id-file", "/tmp/a.sid", "msg"],
            ["--steer", u, "-o", "/tmp/out.txt", "msg"],
            # --list-models combined with disallowed execution options
            ["--list-models", "prompt"],
            ["--list-models", "--prompt-file", "/tmp/p"],
            ["--list-models", "-m", "opus"],
            ["--list-models", "-e", "high"],
            ["--list-models", "--resume", u],
            ["--list-models", "--steer", u],
            ["--list-models", "--interrupt"],
            ["--list-models", "--max-turns", "2"],
            ["--list-models", "-s", "read-only"],
            ["--list-models", "--write"],
            ["--list-models", "--yolo"],
            ["--list-models", "-C", self.ws],
            ["--list-models", "--add-dir", self.ws],
            ["--list-models", "-o", "/tmp/out.txt"],
            ["--list-models", "--session-id-file", "/tmp/a.sid"],
        ]
        for argv in bad_cases:
            rc, _out, err = self._run_main_captured(argv)
            self.assertEqual(rc, core.EXIT_USAGE, "Expected exit 2 for %r, got %d (%s)" % (argv, rc, err))
            self.assertNotIn(core.META_PREFIX, err, "Usage error should not emit META for %r" % (argv,))

    # U02: effort enum & unset None distinction
    def test_u02_cli_effort_enum_and_unset_none(self) -> None:
        parser = cli.build_parser()
        args_none = parser.parse_args(["hello"])
        cli.validate_args(parser, args_none)
        self.assertIsNone(args_none.effort)
        self.assertIsNone(args_none.model)
        self.assertIsNone(args_none.sandbox)
        for val in ("low", "medium", "high", "xhigh", "max"):
            args = parser.parse_args(["-e", val, "hello"])
            cli.validate_args(parser, args)
            self.assertEqual(args.effort, val)
        for bad in ("minimal", "ultra", "HIGH", "none", ""):
            rc, _o, _e = self._run_main_captured(["-e", bad, "hello"])
            self.assertEqual(rc, core.EXIT_USAGE, "Expected exit 2 for -e %r" % (bad,))

    # U03: timeout and max-turns validation
    def test_u03_cli_timeout_and_max_turns_validation(self) -> None:
        for bad_t in ("0", "-1", "-0.01", "nan", "NaN", "inf", "-inf", "abc"):
            rc, _o, _e = self._run_main_captured(["--timeout", bad_t, "hello"])
            self.assertEqual(rc, core.EXIT_USAGE, "Expected exit 2 for --timeout %r" % (bad_t,))
        for bad_mt in ("0", "-1", "-5", "1.5", "abc"):
            rc, _o, _e = self._run_main_captured(["--max-turns", bad_mt, "hello"])
            self.assertEqual(rc, core.EXIT_USAGE, "Expected exit 2 for --max-turns %r" % (bad_mt,))
        parser = cli.build_parser()
        a1 = parser.parse_args(["--list-models", "--profile", "p1", "--timeout", "12.5"])
        cli.validate_args(parser, a1)
        self.assertTrue(a1.list_models)
        self.assertEqual(a1.timeout, 12.5)
        a2 = parser.parse_args(["--max-turns", "3", "--timeout", "10", "hello"])
        cli.validate_args(parser, a2)
        self.assertEqual(a2.max_turns, 3)

    # U04: --help content & hidden compatibility aliases
    def test_u04_cli_help_and_hidden_aliases(self) -> None:
        parser = cli.build_parser()
        help_text = parser.format_help()
        self.assertIn("--session-id-file", help_text)
        self.assertIn("--interrupt", help_text)
        self.assertIn("CAUTION", help_text)
        self.assertIn("plain --steer", help_text)
        self.assertNotIn("--thread-id-file", help_text)
        self.assertNotIn("--conversation-file", help_text)
        a1 = parser.parse_args(["--thread-id-file", "/tmp/a.sid", "hi"])
        self.assertEqual(a1.session_id_file, "/tmp/a.sid")
        a2 = parser.parse_args(["--conversation-file", "/tmp/b.sid", "hi"])
        self.assertEqual(a2.session_id_file, "/tmp/b.sid")

    # U05: Three-way recursion guard matrix
    def test_u05_recursion_guard_matrix(self) -> None:
        for marker in ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE"):
            for truthy in ("1", "true", "TRUE", "yes", "active"):
                with self.assertRaises(core.ClaudeRunError) as ctx:
                    core.check_not_nested({marker: truthy})
                self.assertEqual(ctx.exception.reason, "recursive_invocation")
                self.assertIn(marker, str(ctx.exception))
            for falsy in ("", "0", "false", "FALSE", "no", "  no  "):
                core.check_not_nested({marker: falsy})
            # In main(): blocked before creating state_dir or reading stdin
            fresh_state = os.path.join(self.root, "never-created-" + marker)
            rc, _o, err = self._run_main_captured(["hello"], env={marker: "1", "CLAUDE_RUN_STATE_DIR": fresh_state})
            self.assertEqual(rc, core.EXIT_ERROR)
            self.assertFalse(os.path.exists(fresh_state))
            meta = _parse_meta(err)
            self.assertIsNotNone(meta)
            self.assertEqual(meta["reason"], "recursive_invocation")
            # --steer is also blocked
            rc_s, _os, err_s = self._run_main_captured(["--steer", str(uuid.uuid4()), "go"], env={marker: "1"})
            self.assertEqual(rc_s, core.EXIT_ERROR)
            self.assertIn(marker, err_s)
            # --list-models with invalid extra flag still exits 2 even when marker active
            rc_bad, _ob, _eb = self._run_main_captured(["--list-models", "-m", "opus"], env={marker: "1"})
            self.assertEqual(rc_bad, core.EXIT_USAGE)

    # U06: Prompt input sources & UTF-8 & TTY check
    def test_u06_prompt_input_sources_and_utf8(self) -> None:
        parser = cli.build_parser()
        # Positional UTF-8
        args = parser.parse_args(["你好世界 🚀"])
        self.assertEqual(cli.read_prompt_input(args), "你好世界 🚀")
        # --prompt-file UTF-8
        pfile = os.path.join(self.root, core.utf8_text_to_fs("prompt_中文.txt"))
        with open(pfile, "wb") as fh:
            fh.write("第一行\n第二行中文".encode("utf-8"))
        args_f = parser.parse_args(["--prompt-file", pfile])
        self.assertEqual(cli.read_prompt_input(args_f), "第一行\n第二行中文")
        # Non-TTY stdin UTF-8
        args_in = parser.parse_args([])
        self.assertEqual(cli.read_prompt_input(args_in, stdin_stream=_MemBytesStream("管道输入中文".encode("utf-8"), tty=False)), "管道输入中文")
        # TTY stdin with no prompt -> exit 1
        with self.assertRaises(core.ClaudeRunError) as ctx_tty:
            cli.read_prompt_input(args_in, stdin_stream=_MemBytesStream(b"", tty=True))
        self.assertEqual(ctx_tty.exception.reason, "missing_prompt")
        # Empty / whitespace prompt -> exit 1
        for empty_arg in ("", "   \n\t  "):
            with self.assertRaises(core.ClaudeRunError) as ctx_e:
                cli.read_prompt_input(parser.parse_args([empty_arg]))
            self.assertEqual(ctx_e.exception.reason, "empty_prompt")

    # U07-U08: UUID normalization & .sid file reading
    def test_u07_u08_uuid_normalization_and_sid_file(self) -> None:
        u = uuid.uuid4()
        canon = str(u)
        self.assertEqual(core.resolve_session_id_arg(canon.upper()), canon)
        self.assertEqual(core.resolve_session_id_arg(u.hex.upper()), canon)
        self.assertEqual(core.resolve_session_id_arg("  " + canon.upper() + "\n"), canon)
        # Existing .sid file
        sid_file = os.path.join(self.root, "my.sid")
        with open(sid_file, "wb") as fh:
            fh.write(("  " + u.hex.upper() + "\n").encode("utf-8"))
        self.assertEqual(core.resolve_session_id_arg(sid_file), canon)
        # Non-existent path -> error
        with self.assertRaises(core.ClaudeRunError) as ctx1:
            core.resolve_session_id_arg(os.path.join(self.root, "missing.sid"))
        self.assertEqual(ctx1.exception.reason, "invalid_session_id")
        # Directory path -> error
        with self.assertRaises(core.ClaudeRunError) as ctx2:
            core.resolve_session_id_arg(self.ws)
        self.assertEqual(ctx2.exception.reason, "invalid_session_id")
        # File with invalid content -> error
        bad_sid = os.path.join(self.root, "bad.sid")
        with open(bad_sid, "wb") as fh:
            fh.write(b"not-a-uuid\n")
        with self.assertRaises(core.ClaudeRunError) as ctx3:
            core.resolve_session_id_arg(bad_sid)
        self.assertEqual(ctx3.exception.reason, "invalid_session_id")

    # U09-U11: Socket path UTF-8 95B boundary, DrvFs fallback, dual-root isolation, dir safety
    def test_u09_u10_u11_socket_path_utf8_drvfs_and_dir_safety(self) -> None:
        sid = str(uuid.uuid4())
        # Construct CJK path where Python char length < 95 but UTF-8 byte length > 95!
        cjk_state = os.path.join(self.root, core.utf8_text_to_fs("中" * 10))
        os.makedirs(cjk_state, exist_ok=True)
        pref = core.preferred_socket_path(cjk_state, sid)
        while len(os.fsencode(pref)) <= core.SOCKET_PATH_MAX_BYTES:
            cjk_state = cjk_state + core.utf8_text_to_fs("中")
            os.makedirs(cjk_state, exist_ok=True)
            pref = core.preferred_socket_path(cjk_state, sid)
        self.assertLess(len(core.fs_to_utf8_text(pref)), core.SOCKET_PATH_MAX_BYTES, "Path char len should be < 95 while UTF-8 bytes > 95")
        self.assertGreater(len(os.fsencode(pref)), core.SOCKET_PATH_MAX_BYTES)

        # Fallback socket dir isolation with mock fallback_socket_dir inside temp dir
        fb_dir = os.path.join(self.root, "fb-sock")
        with mock.patch.object(core, "fallback_socket_dir", return_value=fb_dir):
            srv1 = core.SteerServer(cjk_state, sid, lambda _r: {"ok": True})
            p1 = srv1.start()
            try:
                self.assertTrue(p1.startswith(fb_dir + os.sep))
                self.assertIn(core.compute_state_hash8(cjk_state) + "-" + sid + ".sock", p1)
                self.assertEqual(stat.S_IMODE(os.lstat(fb_dir).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.lstat(p1).st_mode), 0o600)
                # Second distinct state root with SAME UUID does NOT collide
                cjk_state2 = os.path.join(self.root, core.utf8_text_to_fs("另中文路" * 6))
                os.makedirs(cjk_state2, exist_ok=True)
                srv2 = core.SteerServer(cjk_state2, sid, lambda _r: {"ok": True})
                p2 = srv2.start()
                try:
                    self.assertNotEqual(p1, p2)
                    self.assertTrue(os.path.exists(p1))
                    self.assertTrue(os.path.exists(p2))
                finally:
                    srv2.close()
            finally:
                srv1.close()

            # Simulate DrvFs EOPNOTSUPP and EINVAL on preferred path -> triggers fallback
            for err_no in (errno.EOPNOTSUPP, errno.EINVAL):
                short_state = os.path.join(self.root, "st-%d" % err_no)
                os.makedirs(short_state, exist_ok=True)
                srv_drv = core.SteerServer(short_state, sid, lambda _r: {"ok": True})
                orig_bind = srv_drv._bind_path

                def _flaky_bind(path: str, _orig=orig_bind, _eno=err_no, _fb=fb_dir) -> socket.socket:
                    if not path.startswith(_fb):
                        raise OSError(_eno, "operation not supported on DrvFs")
                    return _orig(path)

                with mock.patch.object(srv_drv, "_bind_path", side_effect=_flaky_bind):
                    bound = srv_drv.start()
                    try:
                        self.assertTrue(bound.startswith(fb_dir + os.sep))
                    finally:
                        srv_drv.close()

        # Unsafe fallback dir: symlink rejected
        target_dir = os.path.join(self.root, "real-target")
        os.makedirs(target_dir, exist_ok=True)
        symlink_fb = os.path.join(self.root, "sym-fb")
        os.symlink(target_dir, symlink_fb)
        with mock.patch.object(core, "fallback_socket_dir", return_value=symlink_fb):
            with self.assertRaises(core.ClaudeRunError) as ctx_sym:
                core.ensure_safe_fallback_socket_dir()
            self.assertEqual(ctx_sym.exception.reason, "socket_error")

        # Unsafe fallback dir: wrong UID rejected
        other_fb = os.path.join(self.root, "other-uid-fb")
        os.makedirs(other_fb, mode=0o700, exist_ok=True)
        real_st = os.lstat(other_fb)
        fake_st = os.stat_result((
            real_st.st_mode, real_st.st_ino, real_st.st_dev, real_st.st_nlink,
            os.getuid() + 1, real_st.st_gid, real_st.st_size, real_st.st_atime, real_st.st_mtime, real_st.st_ctime,
        ))
        with mock.patch.object(core, "fallback_socket_dir", return_value=other_fb):
            with mock.patch("os.lstat", return_value=fake_st):
                with self.assertRaises(core.ClaudeRunError) as ctx_uid:
                    core.ensure_safe_fallback_socket_dir()
                self.assertEqual(ctx_uid.exception.reason, "socket_error")

    # U12-U14: Atomic writes, permissions, path aliasing, corrupt session meta
    def test_u12_u13_u14_atomic_write_aliasing_and_corrupt_meta(self) -> None:
        sid = str(uuid.uuid4())
        out_f = os.path.join(self.root, "out.txt")
        core.atomic_write_text(out_f, "original\n")
        self.assertEqual(stat.S_IMODE(os.lstat(out_f).st_mode), 0o600)
        self.assertEqual(core.read_file_utf8(out_f), "original\n")

        # Interrupted atomic write leaves existing file untouched and cleans temp file
        before_entries = set(os.listdir(self.root))
        with mock.patch("os.replace", side_effect=OSError(errno.EIO, "disk error")):
            with self.assertRaises(core.ClaudeRunError):
                core.atomic_write_text(out_f, "corrupt\n")
        self.assertEqual(core.read_file_utf8(out_f), "original\n")
        self.assertEqual(set(os.listdir(self.root)), before_entries)

        # Session & active meta permissions 0600
        core.save_session_meta(self.state, sid, self.ws, [], "read-only", None, None, "opus", "claude-opus", "medium")
        core.save_active_meta(self.state, sid, os.path.join(self.state, "active", sid + ".sock"))
        self.assertEqual(stat.S_IMODE(os.lstat(core.session_meta_path(self.state, sid)).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(core.active_meta_path(self.state, sid)).st_mode), 0o600)

        # Path aliasing across all 3 sandbox tiers
        sym_out = os.path.join(self.root, "link_to_out.txt")
        os.symlink(out_f, sym_out)
        sym_state = os.path.join(self.root, "link_to_state")
        os.symlink(self.state, sym_state)
        for tier in core.SANDBOX_CHOICES:
            # .sid == -o (via symlink)
            with self.assertRaises(core.ClaudeRunError) as c1:
                core.precheck_output_and_state_paths(self.state, tier, [self.ws], session_id_file=out_f, output_file=sym_out)
            self.assertEqual(c1.exception.reason, "path_isolation_conflict")
            # -o inside state_dir (.lock)
            with self.assertRaises(core.ClaudeRunError) as c2:
                core.precheck_output_and_state_paths(self.state, tier, [self.ws], output_file=core.active_lock_path(self.state, sid))
            self.assertEqual(c2.exception.reason, "path_isolation_conflict")
            # .sid via symlink into state_dir
            with self.assertRaises(core.ClaudeRunError) as c3:
                core.precheck_output_and_state_paths(self.state, tier, [self.ws], session_id_file=os.path.join(sym_state, "x.sid"))
            self.assertEqual(c3.exception.reason, "path_isolation_conflict")

        # Corrupt session metadata
        bad_sid = str(uuid.uuid4())
        os.makedirs(os.path.join(self.state, "sessions"), exist_ok=True)
        with open(core.session_meta_path(self.state, bad_sid), "wb") as fh:
            fh.write(b"{not-json")
        with self.assertRaises(core.ClaudeRunError) as c4:
            core.load_session_meta(self.state, bad_sid)
        self.assertEqual(c4.exception.reason, "corrupt_session_meta")
        # Mismatched session_id field
        with open(core.session_meta_path(self.state, bad_sid), "wb") as fh:
            fh.write(json.dumps({"session_id": str(uuid.uuid4()), "cwd": self.ws, "sandbox": "read-only"}).encode("utf-8"))
        with self.assertRaises(core.ClaudeRunError) as c5:
            core.load_session_meta(self.state, bad_sid)
        self.assertEqual(c5.exception.reason, "corrupt_session_meta")

        # Non-busy OSError (symlink lock target or flock EIO) must not be misreported as lock_conflict
        core.ensure_state_dirs(self.state)
        sym_sid = str(uuid.uuid4())
        dummy_target = os.path.join(self.root, "lock_target.txt")
        core.atomic_write_text(dummy_target, "x\n")
        os.symlink(dummy_target, core.active_lock_path(self.state, sym_sid))
        with self.assertRaises(core.ClaudeRunError) as c6:
            core.acquire_session_lock(self.state, sym_sid)
        self.assertEqual(c6.exception.reason, "state_dir_error")
        self.assertIn("Failed to open session lock", str(c6.exception))

        with mock.patch.object(
            core.pyzk_file_lock,
            "acquire",
            side_effect=OSError(errno.EIO, "simulated flock I/O error"),
        ):
            with self.assertRaises(core.ClaudeRunError) as c7:
                core.acquire_session_lock(self.state, sid)
        self.assertEqual(c7.exception.reason, "state_dir_error")
        self.assertIn("Failed to open session lock", str(c7.exception))

    # U15-U19: Profiles, launcher security, env pipeline, fingerprint, model precedence
    def test_u15_u16_u17_u18_u19_profiles_launcher_and_fingerprint(self) -> None:
        pdir = os.path.join(self.config, "profiles")
        os.makedirs(pdir, exist_ok=True)

        # Invalid profile names
        for bad_name in ("../evil", "a/b", "", "bad name", "a.b", "a\\b"):
            with self.assertRaises(core.ClaudeRunError) as ctx:
                core.load_profile(bad_name, self.config)
            self.assertEqual(ctx.exception.reason, "invalid_profile")

        # Never loads profile from workspace
        ws_pdir = os.path.join(self.ws, "profiles")
        os.makedirs(ws_pdir, exist_ok=True)
        with open(os.path.join(ws_pdir, "repo_only.json"), "wb") as fh:
            fh.write(b"{}")
        with self.assertRaises(core.ClaudeRunError):
            core.load_profile("repo_only", self.config)

        # Relative CLAUDE_CONFIG_DIR resolved against startup_cwd before chdir
        rel_cfg_dir = os.path.join(self.root, "rel-base")
        os.makedirs(os.path.join(rel_cfg_dir, "mycfg"), exist_ok=True)
        resolved = core.resolve_config_dir({"CLAUDE_CONFIG_DIR": "./mycfg"}, startup_cwd=rel_cfg_dir)
        self.assertEqual(resolved, os.path.realpath(os.path.join(rel_cfg_dir, "mycfg")))

        # Launcher validation: reject relative, empty, dir, non-exec, reserved flags; allow trusted symlink
        exe_file = os.path.join(self.root, "real_launcher.sh")
        with open(exe_file, "wb") as fh:
            fh.write(b"#!/bin/sh\nexit 0\n")
        os.chmod(exe_file, 0o755)
        sym_exe = os.path.join(self.root, "sym_launcher.sh")
        os.symlink(exe_file, sym_exe)
        non_exe = os.path.join(self.root, "not_exec.sh")
        with open(non_exe, "wb") as fh:
            fh.write(b"#!/bin/sh\n")
        os.chmod(non_exe, 0o644)

        self.assertEqual(core.validate_launcher(sym_exe), [sym_exe])
        self.assertEqual(core.validate_launcher([exe_file, "--custom-flag"]), [exe_file, "--custom-flag"])
        for bad_l in ("./rel_bin", "", [], [self.ws], [non_exe], [exe_file, "--bare"], [exe_file, "--permission-mode=bypassPermissions"]):
            with self.assertRaises(core.ClaudeRunError):
                core.validate_launcher(bad_l)

        # Profile with single-pass ${VAR}, required_env, disable_subagents, models
        prof_obj = {
            "description": "Generic external provider",
            "launcher": sym_exe,
            "required_env": ["PROV_SECRET_KEY"],
            "unset_env": ["CUSTOM_REMOVE_ME"],
            "env": {
                "ANTHROPIC_BASE_URL": "https://api.example.invalid/v1/",
                "ANTHROPIC_AUTH_TOKEN": "${PROV_SECRET_KEY}",
                "LITERAL_TOKEN": "literal-super-secret-value",
                "SHORT_FLAG": "1",
            },
            "default_effort": "high",
            "disable_subagents": True,
            "models": [
                {"slug": "ext-model-a", "efforts": ["low", "medium", "high"], "default": True},
                {"slug": "ext-model-b", "efforts": ["medium"]},
            ],
        }
        with open(os.path.join(pdir, "ext_ok.json"), "wb") as fh:
            fh.write(json.dumps(prof_obj).encode("utf-8"))
        prof = core.load_profile("ext_ok", self.config)
        self.assertEqual(core.resolve_profile_default_model(prof), "ext-model-a")

        # disable_subagents appends Agent,Task
        cmd_ro = core.build_claude_command([sym_exe], "read-only", "high", str(uuid.uuid4()), disable_subagents=True)
        idx_dt = cmd_ro.index("--disallowedTools")
        disallowed_set = set(cmd_ro[idx_dt + 1].split(","))
        self.assertTrue({"Agent", "Task", "Edit", "Write"}.issubset(disallowed_set))

        # Missing required_env fails without leaking values
        with self.assertRaises(core.ClaudeRunError) as ctx_req:
            core.build_child_env({"CUSTOM_REMOVE_ME": "yes"}, self.config, "read-only", profile=prof)
        self.assertEqual(ctx_req.exception.reason, "missing_required_env")

        # Single-pass ${VAR}: nested ${SECOND} inside parent value is NOT expanded
        parent_env = {
            "PROV_SECRET_KEY": "tok-${DO_NOT_EXPAND}-123456",
            "DO_NOT_EXPAND": "SHOULD_NOT_APPEAR",
            "CUSTOM_REMOVE_ME": "gone",
            "ANTHROPIC_API_KEY": "stale-parent-key-999999",
        }
        cenv, secrets, fp1 = core.build_child_env(parent_env, self.config, "read-only", profile=prof)
        self.assertEqual(cenv["ANTHROPIC_AUTH_TOKEN"], "tok-${DO_NOT_EXPAND}-123456")
        self.assertNotIn("ANTHROPIC_API_KEY", cenv)
        self.assertNotIn("CUSTOM_REMOVE_ME", cenv)
        self.assertEqual(cenv["CLAUDE_RUN_ACTIVE"], "1")
        self.assertIn("tok-${DO_NOT_EXPAND}-123456", secrets)
        self.assertIn("literal-super-secret-value", secrets)
        self.assertNotIn("1", secrets)

        # Fingerprint stability: same endpoint + rotated key -> SAME fingerprint; changed endpoint -> DIFFERENT
        parent_env2 = dict(parent_env)
        parent_env2["PROV_SECRET_KEY"] = "rotated-secret-value-abcdef"
        _, _, fp2 = core.build_child_env(parent_env2, self.config, "read-only", profile=prof)
        self.assertEqual(fp1, fp2)

        prof_changed = dict(prof)
        prof_changed["env"] = dict(prof["env"])
        prof_changed["env"]["ANTHROPIC_BASE_URL"] = "https://other.example.invalid/v1"
        _, _, fp3 = core.build_child_env(parent_env2, self.config, "read-only", profile=prof_changed)
        self.assertNotEqual(fp1, fp3)

        # Profile cannot unset or override CLAUDE_RUN_ACTIVE or enable Fast mode
        for bad_prof in (
            {"unset_env": ["CLAUDE_RUN_ACTIVE"]},
            {"env": {"CLAUDE_RUN_ACTIVE": "0"}},
            {"env": {"CLAUDE_CODE_ENABLE_FAST_MODE": "1"}},
            {"models": []},
            {"models": [{"slug": ""}]},
        ):
            pfile = os.path.join(pdir, "bad_p.json")
            with open(pfile, "wb") as fh:
                fh.write(json.dumps(bad_prof).encode("utf-8"))
            with self.assertRaises(core.ClaudeRunError):
                core.load_profile("bad_p", self.config)

    # U20-U22: Official OAuth stripping, settings.json conflict scan, full sanitize
    def test_u20_u21_u22_oauth_strip_settings_scan_and_sanitize(self) -> None:
        dirty_env = {
            "HOME": self.home,
            "PATH": "/usr/bin:/bin",
            "ALL_PROXY": "socks5://127.0.0.1:1080",
            "ANTHROPIC_API_KEY": "sk-ant-1234567890",
            "ANTHROPIC_AUTH_TOKEN": "tok-" + "abcdef123456",
            "ANTHROPIC_BASE_URL": "https://proxy.example.invalid",
            "ANTHROPIC_MODEL": "override-model",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_USE_VERTEX": "1",
            "CLAUDE_CODE_OAUTH_TOKEN": "oauth-secret-999999",
            "CLAUDE_CODE_SUBAGENT_MODEL": "haiku",
            "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
            "CLAUDE_CODE_EFFORT_LEVEL": "max",
            "CLAUDE_CODE_SIMPLE": "1",
            "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1",
            "CLAUDE_CODE_EXTRA_BODY": "{}",
            "CLAUDE_CODE_ENABLE_FAST_MODE": "1",
            "BASH_ENV": "/tmp/evil.sh",
            "NODE_OPTIONS": "--require /tmp/evil.js",
            "PYTHONPATH": "/tmp/evil_py",
            "LD_PRELOAD": "/tmp/evil.so",
            "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
            "THIRD_PARTY_API_KEY": "tp-secret-abcdef",
        }
        cenv, secrets, fp = core.build_child_env(dirty_env, self.config, "read-only", profile=None)
        self.assertIsNone(fp)
        for stripped in (
            "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
            "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL_FORCE", "CLAUDE_CODE_EFFORT_LEVEL",
            "CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_SKIP_PROMPT_HISTORY", "CLAUDE_CODE_EXTRA_BODY",
            "CLAUDE_CODE_ENABLE_FAST_MODE", "BASH_ENV", "NODE_OPTIONS", "PYTHONPATH",
            "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "THIRD_PARTY_API_KEY",
        ):
            self.assertNotIn(stripped, cenv, "%s must be stripped" % stripped)
        self.assertEqual(cenv["HTTP_PROXY"], "socks5://127.0.0.1:1080")
        self.assertEqual(cenv["HTTPS_PROXY"], "socks5://127.0.0.1:1080")
        self.assertEqual(cenv["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(cenv["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(cenv["CLAUDE_RUN_ACTIVE"], "1")

        # Static settings.json conflict scan (user & project)
        conflict_payloads = [
            {"apiKeyHelper": "/usr/local/bin/secret-helper --token=XYZ123"},
            {"fastMode": True},
            {"env": {"ANTHROPIC_BASE_URL": "https://secret-endpoint.example.invalid"}},
            {"env": {"ANTHROPIC_AUTH_TOKEN": "super-secret-token-777"}},
            {"env": {"CLAUDE_CODE_USE_CUSTOM": "1"}},
            {"env": {"CLAUDE_CODE_ENABLE_FAST_MODE": "true"}},
        ]
        user_settings = os.path.join(self.config, "settings.json")
        for payload in conflict_payloads:
            with open(user_settings, "wb") as fh:
                fh.write(json.dumps(payload).encode("utf-8"))
            with self.assertRaises(core.ClaudeRunError) as ctx:
                core.scan_official_settings_conflicts(self.config, cwd=self.ws)
            self.assertEqual(ctx.exception.reason, "auth_route_conflict")
            # Never prints secret values
            self.assertNotIn("XYZ123", str(ctx.exception))
            self.assertNotIn("super-secret-token-777", str(ctx.exception))
            self.assertNotIn("secret-endpoint.example.invalid", str(ctx.exception))
        # Safe settings passes
        with open(user_settings, "wb") as fh:
            fh.write(json.dumps({"fastMode": False, "env": {"CLAUDE_CODE_ENABLE_FAST_MODE": "0"}}).encode("utf-8"))
        core.scan_official_settings_conflicts(self.config, cwd=self.ws)

        # sanitize() redacts secrets longest-first, Bearer, sk-, kv pairs, without touching short values
        sec_list = core.collect_secret_values(
            extra_secrets=["short", "abc123", "abc123-longer-secret"],
            profile_env={"MY_TOKEN": "tok-literal-9999", "FLAG": "1"},
        )
        raw = "prefix abc123-longer-secret mid abc123 tok-literal-9999 Bearer xyz98765 sk-test12345 password='p1' flag=1"
        cleaned = core.sanitize(raw, sec_list)
        self.assertNotIn("abc123-longer-secret", cleaned)
        self.assertNotIn("abc123", cleaned)
        self.assertNotIn("tok-literal-9999", cleaned)
        self.assertNotIn("xyz98765", cleaned)
        self.assertNotIn("sk-test12345", cleaned)
        self.assertNotIn("'p1'", cleaned)
        self.assertIn("flag=1", cleaned)

    # U23-U28: Per-root read-only snapshots & zero-write precheck before lock
    def test_u23_to_u28_readonly_snapshots_and_zero_write_precheck(self) -> None:
        r1 = os.path.join(self.root, "root1")
        r2 = os.path.join(self.root, "root2")
        os.makedirs(os.path.join(r1, "src"), exist_ok=True)
        os.makedirs(os.path.join(r2, "src"), exist_ok=True)
        f1 = os.path.join(r1, "src", "a.py")
        f2 = os.path.join(r2, "src", "a.py")
        with open(f1, "wb") as fh:
            fh.write(b"one\n")
        with open(f2, "wb") as fh:
            fh.write(b"two\n")
        # Dangling symlink recorded cleanly without error
        dangling = os.path.join(r1, "dangling_link")
        os.symlink("/nonexistent/target/alpha", dangling)

        snap_before = core.snapshot_workspace([r1, r2])
        self.assertEqual(len(snap_before), 2)
        self.assertIn("src/a.py", snap_before[os.path.realpath(r1)])
        self.assertIn("src/a.py", snap_before[os.path.realpath(r2)])
        self.assertEqual(snap_before[os.path.realpath(r1)]["dangling_link"], ("symlink", "/nonexistent/target/alpha"))

        # Directory mtime jitter (temp file created & deleted) -> NO false positive
        tmp_child = os.path.join(r1, "src", ".temp_jitter")
        with open(tmp_child, "wb") as fh:
            fh.write(b"x")
        os.unlink(tmp_child)
        os.utime(os.path.join(r1, "src"), (time.time() + 10, time.time() + 10))
        self.assertEqual(core.diff_snapshots(snap_before, core.snapshot_workspace([r1, r2])), [])

        # chmod change detected on r2/src/a.py without colliding with r1/src/a.py
        old_mode = stat.S_IMODE(os.lstat(f2).st_mode)
        os.chmod(f2, 0o755 if old_mode != 0o755 else 0o644)
        diffs_chmod = core.diff_snapshots(snap_before, core.snapshot_workspace([r1, r2]))
        self.assertEqual(len(diffs_chmod), 1)
        self.assertIn("root2/src/a.py", diffs_chmod[0])
        os.chmod(f2, old_mode)

        # Symlink target change detected
        os.unlink(dangling)
        os.symlink("/nonexistent/target/beta", dangling)
        diffs_sym = core.diff_snapshots(snap_before, core.snapshot_workspace([r1, r2]))
        self.assertTrue(any("dangling_link" in d for d in diffs_sym))
        os.unlink(dangling)
        os.symlink("/nonexistent/target/alpha", dangling)

        # max_entries counted ACROSS all roots combined
        total_count = sum(len(m) for m in snap_before.values())
        with self.assertRaises(core.ClaudeRunError) as ctx_max:
            core.snapshot_workspace([r1, r2], max_entries=total_count - 1)
        self.assertEqual(ctx_max.exception.reason, "readonly_snapshot_incomplete")

        # PermissionError hard failure (skip only if running as root UID 0)
        if os.geteuid() != 0:
            locked_dir = os.path.join(r1, "unreadable")
            os.makedirs(locked_dir, exist_ok=True)
            os.chmod(locked_dir, 0o000)
            try:
                with self.assertRaises(core.ClaudeRunError) as ctx_perm:
                    core.snapshot_workspace([r1])
                self.assertEqual(ctx_perm.exception.reason, "readonly_snapshot_incomplete")
            finally:
                os.chmod(locked_dir, 0o700)
                os.rmdir(locked_dir)

        # Zero-write precheck BEFORE creating state_dir or .lock:
        # Case 1: state_dir inside protected read-only workspace (simulating -C "$HOME")
        ws_home = os.path.join(self.root, "fake-home-ws")
        os.makedirs(ws_home, exist_ok=True)
        rc, _o, err = self._run_main_captured(
            ["-C", ws_home, "inspect"],
            env={"HOME": ws_home, "CLAUDE_RUN_STATE_DIR": ""},
        )
        self.assertEqual(rc, core.EXIT_ERROR)
        self.assertIn("CLAUDE_RUN_STATE_DIR", err)
        self.assertEqual(os.listdir(ws_home), [], "No files or .lock may be created inside protected workspace")

        # Case 2: -o inside read-only workspace -> rejected before creating state_dir/.lock
        fresh_state = os.path.join(self.root, "fresh-state-u28")
        rc2, _o2, err2 = self._run_main_captured(
            ["-C", ws_home, "-o", os.path.join(ws_home, "out.txt"), "inspect"],
            env={"CLAUDE_RUN_STATE_DIR": fresh_state},
        )
        self.assertEqual(rc2, core.EXIT_ERROR)
        self.assertFalse(os.path.exists(fresh_state), "state_dir/.lock must not be created when precheck fails")
        self.assertEqual(os.listdir(ws_home), [])

    # U29-U32: META, dual token accounting, cost_usd null for profile, stderr noise filter
    def test_u29_to_u32_meta_tokens_and_noise_filter(self) -> None:
        sig = core.SignalController()
        runner = core.ClaudeSessionRunner(
            ["/bin/true"], self.ws, {}, str(uuid.uuid4()), "read-only", None, "hi",
            time.monotonic() + 60.0, sig, (), lambda _m: None,
        )
        # First valid result frame with thinking_tokens system event
        runner._turn_thinking_tokens = 25
        runner._accumulate_result_stats({
            "num_turns": 2,
            "usage": {"input_tokens": 100, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 20, "output_tokens": 40},
            "modelUsage": {"claude-opus": {"inputTokens": 100, "cacheCreationInputTokens": 10, "cacheReadInputTokens": 20, "outputTokens": 40, "thinkingTokens": 25}},
            "total_cost_usd": 0.05,
        })
        # Second valid result frame: usage is incremental, modelUsage is cumulative
        runner._accumulate_result_stats({
            "num_turns": 1,
            "usage": {"input_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 30, "output_tokens": 20, "thinking_tokens": 15},
            "modelUsage": {"claude-opus": {"inputTokens": 150, "cacheCreationInputTokens": 10, "cacheReadInputTokens": 50, "outputTokens": 60, "thinkingTokens": 40}},
            "total_cost_usd": 0.08,
        })
        self.assertEqual(runner.outcome.num_turns, 3)
        # total = input + cache_creation + cache_read + output (thinking NOT double-counted!)
        self.assertEqual(runner.outcome.tokens, {
            "input": 150, "cache_creation": 10, "cache_read": 50, "output": 60, "thinking": 40, "total": 270,
        })
        # session_tokens takes LAST frame modelUsage (NOT summed across frames!)
        self.assertEqual(runner.outcome.session_tokens, {
            "input": 150, "cache_creation": 10, "cache_read": 50, "output": 60, "thinking": 40, "total": 270,
        })
        self.assertAlmostEqual(runner.outcome.cost_usd or 0.0, 0.08)

        # External profile forces cost_usd to None
        runner_prof = core.ClaudeSessionRunner(
            ["/bin/true"], self.ws, {}, str(uuid.uuid4()), "workspace-write", "ext-p", "hi",
            time.monotonic() + 60.0, sig, (), lambda _m: None,
        )
        runner_prof._accumulate_result_stats({"num_turns": 1, "total_cost_usd": 0.99})
        self.assertIsNone(runner_prof.outcome.cost_usd)

        # sandbox_verified distinction: 2.1.335 (True -> "true"), 2.1.330 (missing -> "enforced"), read-only, yolo
        runner_prof._verify_initialize_gates({"current_permission_mode": "acceptEdits", "sandbox_enabled": True})
        self.assertEqual(runner_prof.outcome.sandbox_verified, "true")
        runner_prof._verify_initialize_gates({"current_permission_mode": "acceptEdits"})
        self.assertEqual(runner_prof.outcome.sandbox_verified, "enforced")

        # StderrReader exact filter for [claude-code:unrecognized_model]
        raw_err = io.BytesIO(
            b"[claude-code:unrecognized_model] unknown slug foo\n"
            b"real error line 1\n"
            b"prefix [claude-code:unrecognized_model] not at start\n"
        )
        er = core.StderrReader(raw_err)
        er.join(timeout=2.0)
        lines = er.diagnostic_lines()
        self.assertEqual(lines, ["real error line 1", "prefix [claude-code:unrecognized_model] not at start"])

    # U33: Python 3.8 AST compatibility + no PEP 585/604 + no 3.9+ API + no SIG_BLOCK + purity gate
    def test_u33_python38_compatibility_and_purity_gate(self) -> None:
        targets = [
            os.path.join(SCRIPTS_DIR, "claude_core.py"),
            os.path.join(SCRIPTS_DIR, "claude_run.py"),
            os.path.join(TESTS_DIR, "fake_claude.py"),
            os.path.join(TESTS_DIR, "test_claude_run.py"),
        ]
        pep585_builtins = {"list", "dict", "set", "frozenset", "tuple", "type"}
        py39_attrs = {"is_relative_to", "removeprefix", "removesuffix", "with_stem"}

        # Generic path purity gate (no hardcoded local user home paths)
        hardcoded_home_re = re.compile(r"/(?:Users|home)/[A-Za-z0-9_.-]+")

        for path in targets:
            with open(path, "rb") as fh:
                src = fh.read().decode("utf-8")
            tree = ast.parse(src, filename=path, feature_version=(3, 8))

            # Collect annotation AST nodes
            ann_nodes: Set[int] = set()
            for node in ast.walk(tree):
                for attr in ("annotation", "returns"):
                    sub = getattr(node, attr, None)
                    if sub is not None:
                        for n in ast.walk(sub):
                            ann_nodes.add(id(n))

            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr in py39_attrs:
                    self.fail("%s uses Python 3.9+ attribute .%s at line %d" % (os.path.basename(path), node.attr, node.lineno))
                if id(node) in ann_nodes:
                    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id in pep585_builtins:
                        self.fail("%s uses PEP 585 builtin generic %s[...] at line %d" % (os.path.basename(path), node.value.id, node.lineno))
                    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                        self.fail("%s uses PEP 604 union X | Y at line %d" % (os.path.basename(path), node.lineno))

            # Production scripts must not use SIG_BLOCK
            if path.startswith(SCRIPTS_DIR):
                self.assertNotIn("SIG_BLOCK", src, "%s must never use SIG_BLOCK" % os.path.basename(path))

            self.assertIsNone(hardcoded_home_re.search(src), "%s contains hardcoded home directory path" % os.path.basename(path))

    # Regressions for P0-2, P1-5, P1-6, P1-8, P1-9, P1-10, P1-11, P2-1, P2-2, P2-3
    def test_u34_review_unit_regressions(self) -> None:
        # P0-2: find_claude_binary resolves relative PATH and relative CLAUDE_BIN against startup_cwd
        rel_anchor = os.path.join(self.root, "anchor_dir")
        rel_bin_dir = os.path.join(rel_anchor, "relbin")
        os.makedirs(rel_bin_dir, exist_ok=True)
        rel_claude = os.path.join(rel_bin_dir, "claude")
        with open(rel_claude, "wb") as fh:
            fh.write(b"#!/bin/sh\nexit 0\n")
        os.chmod(rel_claude, 0o755)
        resolved_from_rel_path = core.find_claude_binary({"PATH": "./relbin", "HOME": self.home}, startup_cwd=rel_anchor)
        self.assertTrue(os.path.isabs(resolved_from_rel_path))
        self.assertEqual(os.path.realpath(resolved_from_rel_path), os.path.realpath(rel_claude))
        resolved_from_rel_bin = core.find_claude_binary({"CLAUDE_BIN": "./relbin/claude", "HOME": self.home}, startup_cwd=rel_anchor)
        self.assertTrue(os.path.isabs(resolved_from_rel_bin))
        self.assertEqual(os.path.realpath(resolved_from_rel_bin), os.path.realpath(rel_claude))
        # Directory as CLAUDE_BIN rejected
        with self.assertRaises(core.ClaudeRunError):
            core.find_claude_binary({"CLAUDE_BIN": rel_bin_dir, "HOME": self.home}, startup_cwd=rel_anchor)

        # P0-2: Omitted launcher uses resolved CLAUDE_BIN in profile_fingerprint
        alt_claude = os.path.join(rel_bin_dir, "claude_alt")
        with open(alt_claude, "wb") as fh:
            fh.write(b"#!/bin/sh\nexit 0\n")
        os.chmod(alt_claude, 0o755)
        pdir = os.path.join(self.config, "profiles")
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "no_launcher.json"), "wb") as fh:
            fh.write(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://ep.example.invalid"}}).encode("utf-8"))
        prof_nl = core.load_profile("no_launcher", self.config)
        _, _, fp_a = core.build_child_env({"CLAUDE_BIN": rel_claude, "HOME": self.home}, self.config, "read-only", profile=prof_nl, startup_cwd=rel_anchor)
        _, _, fp_b = core.build_child_env({"CLAUDE_BIN": alt_claude, "HOME": self.home}, self.config, "read-only", profile=prof_nl, startup_cwd=rel_anchor)
        self.assertIsNotNone(fp_a)
        self.assertNotEqual(fp_a, fp_b)

        # P1-5: Cred stripping expanded & Fast-disabling keys preserved
        env_p15 = {
            "HOME": self.home,
            "PATH": "/usr/bin:/bin",
            "AWS_SECRET_ACCESS_KEY": "aws-secret-" + "123456",
            "DB_PASSWORD": "db-password-123456",
            "GITHUB_TOKEN": "ghp-token-123456",
            "APP_SECRET": "app-secret-123456",
            "CLAUDE_CODE_OAUTH_REFRESH_TOKEN": "refresh-secret-123456",
            "CLAUDE_CODE_ENABLE_FAST_MODE": "1",
            "CLAUDE_CODE_DISABLE_FAST_MODE": "1",
        }
        cenv_p15, _, _ = core.build_child_env(env_p15, self.config, "read-only", profile=None)
        for stripped in ("AWS_SECRET_ACCESS_KEY", "DB_PASSWORD", "GITHUB_TOKEN", "APP_SECRET", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "CLAUDE_CODE_ENABLE_FAST_MODE"):
            self.assertNotIn(stripped, cenv_p15, "%s must be stripped" % stripped)
        self.assertEqual(cenv_p15.get("CLAUDE_CODE_DISABLE_FAST_MODE"), "1")

        user_settings = os.path.join(self.config, "settings.json")
        # fastModePerSessionOptIn: true & CLAUDE_CODE_DISABLE_FAST_MODE: "1" MUST be allowed
        with open(user_settings, "wb") as fh:
            fh.write(json.dumps({"fastModePerSessionOptIn": True, "env": {"CLAUDE_CODE_DISABLE_FAST_MODE": "1"}}).encode("utf-8"))
        core.scan_official_settings_conflicts(self.config, cwd=self.ws)
        # CLAUDE_CODE_OAUTH_TOKEN & ANTHROPIC_CUSTOM_HEADERS in user settings MUST be rejected
        for bad_env in ({"CLAUDE_CODE_OAUTH_TOKEN": "tok-" + "123456"}, {"ANTHROPIC_CUSTOM_HEADERS": "X-Auth: secret-" + "123456"}):
            with open(user_settings, "wb") as fh:
                fh.write(json.dumps({"env": bad_env}).encode("utf-8"))
            with self.assertRaises(core.ClaudeRunError) as ctx_s:
                core.scan_official_settings_conflicts(self.config, cwd=self.ws)
            self.assertEqual(ctx_s.exception.reason, "auth_route_conflict")
        os.unlink(user_settings)

        # P1-6: --write rejects explicit sandbox_enabled=None; --yolo rejects sandbox_enabled=True
        sig = core.SignalController()
        r_wr = core.ClaudeSessionRunner(["/bin/true"], self.ws, {}, str(uuid.uuid4()), "workspace-write", None, "hi", time.monotonic() + 30.0, sig, (), lambda _m: None)
        r_wr._verify_initialize_gates({"current_permission_mode": "acceptEdits", "sandbox_enabled": None})
        self.assertEqual(r_wr.state, core.STATE_FAILED)
        self.assertEqual(r_wr.outcome.reason, "protocol_error")

        r_yolo = core.ClaudeSessionRunner(["/bin/true"], self.ws, {}, str(uuid.uuid4()), "danger-full-access", None, "hi", time.monotonic() + 30.0, sig, (), lambda _m: None)
        r_yolo._verify_initialize_gates({"current_permission_mode": "bypassPermissions", "sandbox_enabled": True})
        self.assertEqual(r_yolo.state, core.STATE_FAILED)
        self.assertEqual(r_yolo.outcome.reason, "sandbox_policy_conflict")

        # P1-9: _bind_path refuses to unlink regular file; ensure_state_dirs fails when chmod fails; precheck checks fallback dir
        sid = str(uuid.uuid4())
        reg_sock = os.path.join(self.root, "not_a_socket.sock")
        with open(reg_sock, "wb") as fh:
            fh.write(b"keep-regular-file")
        srv = core.SteerServer(self.state, sid, lambda _r: {"ok": True})
        with self.assertRaises(core.ClaudeRunError) as ctx_bind:
            srv._bind_path(reg_sock)
        self.assertEqual(ctx_bind.exception.reason, "socket_error")
        self.assertEqual(core.read_file_utf8(reg_sock), "keep-regular-file")

        bad_state = os.path.join(self.root, "chmod_fail_state")
        os.makedirs(bad_state, mode=0o755, exist_ok=True)
        os.chmod(bad_state, 0o755)
        with mock.patch("os.chmod", side_effect=OSError(errno.EPERM, "chmod denied")):
            with self.assertRaises(core.ClaudeRunError) as ctx_ch:
                core.ensure_state_dirs(bad_state)
            self.assertEqual(ctx_ch.exception.reason, "state_dir_error")

        # Read-only precheck rejects long state_dir when fallback_socket_dir falls inside protected root
        long_st = os.path.join(self.root, "long-state-" + ("a" * 80))
        fb_inside_ws = os.path.join(self.ws, "fb-inside")
        with mock.patch.object(core, "fallback_socket_dir", return_value=fb_inside_ws):
            with self.assertRaises(core.ClaudeRunError) as ctx_fb:
                core.precheck_output_and_state_paths(long_st, "read-only", [self.ws])
            self.assertEqual(ctx_fb.exception.reason, "path_isolation_conflict")

        # Client steer_active_session rejects regular file masquerading as socket & foreign active_meta socket_path
        core.ensure_state_dirs(self.state)
        fake_sock = core.preferred_socket_path(self.state, sid)
        with open(fake_sock, "wb") as fh:
            fh.write(b"not-a-sock")
        with self.assertRaises(core.ClaudeRunError) as ctx_ns:
            core.steer_active_session(self.state, sid, "hi")
        self.assertEqual(ctx_ns.exception.reason, "socket_error")
        os.unlink(fake_sock)
        core.save_active_meta(self.state, sid, os.path.join(self.root, "foreign.sock"))
        with self.assertRaises(core.ClaudeRunError) as ctx_for:
            core.steer_active_session(self.state, sid, "hi")
        self.assertEqual(ctx_for.exception.reason, "socket_error")
        core.remove_active_meta(self.state, sid)

        # P1-10: Reversible non-UTF-8 raw OS bytes round-trip in session metadata
        raw_cwd_bytes = os.fsencode(self.ws) + b"/dir_\xff\xfe_raw"
        raw_add_bytes = os.fsencode(self.root) + b"/add_\x80\x81_raw"
        raw_cwd_fs = os.fsdecode(raw_cwd_bytes)
        raw_add_fs = os.fsdecode(raw_add_bytes)
        sid_raw = str(uuid.uuid4())
        core.save_session_meta(self.state, sid_raw, raw_cwd_fs, [raw_add_fs], "read-only", None, None, None, None, "medium")
        loaded_raw = core.load_session_meta(self.state, sid_raw)
        assert loaded_raw is not None
        dec_cwd, dec_adds = core.resolve_saved_session_paths(loaded_raw)
        self.assertEqual(os.fsencode(dec_cwd), raw_cwd_bytes)
        self.assertEqual([os.fsencode(d) for d in dec_adds], [raw_add_bytes])
        # Normal UTF-8 paths do NOT bloat metadata with *_raw_b64 keys
        sid_u8 = str(uuid.uuid4())
        core.save_session_meta(self.state, sid_u8, self.ws, [], "read-only", None, None, None, None, "medium")
        loaded_u8 = core.load_session_meta(self.state, sid_u8)
        assert loaded_u8 is not None
        self.assertNotIn("cwd_raw_b64", loaded_u8)
        self.assertNotIn("add_dirs_raw_b64", loaded_u8)

        # P1-11: Volume-aware paths_alias & inode-based normalize_protected_roots deduplication
        p_lower = os.path.join(self.ws, "out_case.txt")
        p_upper = os.path.join(self.ws, "OUT_CASE.TXT")
        with mock.patch.object(core, "_dir_is_case_insensitive", return_value=True):
            self.assertTrue(core.paths_alias(p_lower, p_upper))
        with mock.patch.object(core, "_dir_is_case_insensitive", return_value=False):
            self.assertFalse(core.paths_alias(p_lower, p_upper))
        # Deduplicate case-alias / same-inode roots
        sub_a = os.path.join(self.ws, "CaseDir")
        sub_child = os.path.join(sub_a, "nested")
        os.makedirs(sub_child, exist_ok=True)
        sym_alias = os.path.join(self.root, "alias_casedir")
        os.symlink(sub_a, sym_alias)
        deduped = core.normalize_protected_roots([sub_a, sym_alias, sub_child])
        self.assertEqual(len(deduped), 1)
        # Simulated case-insensitive alias where realpath strings differ but (st_dev, st_ino) match
        fake_alias_str = os.path.join(self.ws, "casedir")
        orig_stat = core._stat_dev_ino
        real_id = orig_stat(sub_a, True)
        with mock.patch.object(core, "_stat_dev_ino", side_effect=lambda p, f=True: real_id if p == fake_alias_str else orig_stat(p, f)):
            deduped2 = core.normalize_protected_roots([sub_a, fake_alias_str])
            self.assertEqual(len(deduped2), 1)

        # P2-1: StdoutReader non-ValueError & StdinWriter closed-stream ValueError emit explicit error events
        ev_q: queue.Queue = queue.Queue()
        class _BoomStream:
            def read(self, _n: int = 65536) -> bytes:
                raise RuntimeError("unexpected reader boom")
        sr = core.StdoutReader(_BoomStream(), ev_q)
        sr.join(timeout=2.0)
        events = []
        while not ev_q.empty():
            events.append(ev_q.get_nowait())
        self.assertEqual([e[0] for e in events], ["protocol_error", "stdout_eof"])

        ev_q2: queue.Queue = queue.Queue()
        closed_buf = io.BytesIO()
        closed_buf.close()
        sw = core.StdinWriter(closed_buf, ev_q2)
        sreq = core.SteerRequest("r1", "hi", False, time.monotonic() + 5.0)
        sw.submit(core.WriteItem(b"hello\n", kind="user", steer_req=sreq))
        sw.submit_close()
        sw.join(timeout=2.0)
        events2 = []
        while not ev_q2.empty():
            events2.append(ev_q2.get_nowait())
        self.assertTrue(any(e[0] == "stdin_write_error" and e[2] == "writing" for e in events2))

        # P2-2: SteerRequest.reply atomically enqueues under lock & handle_steer_socket rejects immediately when closed
        req_p22 = core.SteerRequest("r22", "hi", False, time.monotonic() + 5.0)
        req_p22.reply({"ok": True})
        self.assertTrue(req_p22.replied)
        self.assertEqual(req_p22.reply_q.get_nowait(), {"ok": True})
        r_closed = core.ClaudeSessionRunner(["/bin/true"], self.ws, {}, str(uuid.uuid4()), "read-only", None, "hi", time.monotonic() + 30.0, sig, (), lambda _m: None)
        r_closed.accepting_steers = False
        t0 = time.monotonic()
        resp_closed = r_closed.handle_steer_socket(core.SteerRequest("r-late", "hi", False, time.monotonic() + 5.0))
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertFalse(resp_closed["ok"])

        # P2-3: _accumulate_result_stats clears session_tokens & cost_usd to None when missing on later valid result
        r_stat = core.ClaudeSessionRunner(["/bin/true"], self.ws, {}, str(uuid.uuid4()), "read-only", None, "hi", time.monotonic() + 30.0, sig, (), lambda _m: None)
        r_stat._accumulate_result_stats({
            "num_turns": 1,
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "modelUsage": {"claude-opus": {"inputTokens": 10, "outputTokens": 5}},
            "total_cost_usd": 0.05,
        })
        self.assertIsNotNone(r_stat.outcome.session_tokens)
        self.assertAlmostEqual(r_stat.outcome.cost_usd or 0.0, 0.05)
        r_stat._accumulate_result_stats({
            "num_turns": 1,
            "usage": {"input_tokens": 20, "output_tokens": 10},
        })
        self.assertIsNone(r_stat.outcome.session_tokens)
        self.assertIsNone(r_stat.outcome.cost_usd)

    # U34: --cancel CLI exclusions, recursion guard, target resolution, legacy compat, and terminal state machine
    def test_u34_cancel_cli_exclusions_recursion_target_resolution_and_state_machine(self) -> None:
        u = str(uuid.uuid4())
        parser = cli.build_parser()
        self.assertIn("--cancel", parser.format_help())

        # Valid --cancel combinations
        a_ok = parser.parse_args(["--cancel", u])
        cli.validate_args(parser, a_ok)
        self.assertEqual(a_ok.cancel, u)
        a_ok_t = parser.parse_args(["--cancel", u, "--timeout", "5.5"])
        cli.validate_args(parser, a_ok_t)
        self.assertEqual(a_ok_t.timeout, 5.5)

        # All static mutual exclusions -> exit 2, no META
        bad_cancel_cases: List[List[str]] = [
            ["--cancel", u, "--resume", u],
            ["--cancel", u, "--steer", u],
            ["--cancel", u, "--interrupt"],
            ["--cancel", u, "--list-models"],
            ["--cancel", u, "--max-turns", "2"],
            ["--cancel", u, "--profile", "ext"],
            ["--cancel", u, "positional-task"],
            ["--cancel", u, "--prompt-file", "/tmp/p.txt"],
            ["--cancel", u, "-m", "opus"],
            ["--cancel", u, "-e", "high"],
            ["--cancel", u, "-C", self.ws],
            ["--cancel", u, "--add-dir", self.ws],
            ["--cancel", u, "-s", "read-only"],
            ["--cancel", u, "--write"],
            ["--cancel", u, "--yolo"],
            ["--cancel", u, "--session-id-file", "/tmp/a.sid"],
            ["--cancel", u, "--thread-id-file", "/tmp/a.sid"],
            ["--cancel", u, "--conversation-file", "/tmp/a.sid"],
            ["--cancel", u, "-o", "/tmp/out.txt"],
            ["--cancel", u, "--timeout", "0"],
            ["--cancel", u, "--timeout", "-1"],
            ["--cancel", u, "--timeout", "nan"],
            ["--cancel", u, "--timeout", "inf"],
            ["--cancel", u, "--timeout", "abc"],
        ]
        for argv in bad_cancel_cases:
            rc, _out, err = self._run_main_captured(argv)
            self.assertEqual(rc, core.EXIT_USAGE, "Expected exit 2 for %r, got %d (%s)" % (argv, rc, err))
            self.assertNotIn(core.META_PREFIX, err)

        # Three-way recursion guard blocks --cancel with exit 1, no state_dir creation, no META
        for marker in ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE"):
            fresh_state = os.path.join(self.root, "cancel-no-state-" + marker)
            rc, _out, err = self._run_main_captured(
                ["--cancel", u],
                env={marker: "1", "CLAUDE_RUN_STATE_DIR": fresh_state},
            )
            self.assertEqual(rc, core.EXIT_ERROR)
            self.assertIn(marker, err)
            self.assertFalse(os.path.exists(fresh_state))
            self.assertNotIn(core.META_PREFIX, err)
            # Invalid flag combination still exits 2 before recursion guard
            rc_bad, _ob, _eb = self._run_main_captured(["--cancel", u, "--write"], env={marker: "1"})
            self.assertEqual(rc_bad, core.EXIT_USAGE)

        # Target resolution: neither UUID nor path -> immediate exit 1
        rc_inv, _oi, err_inv = self._run_main_captured(["--cancel", "not-a-uuid-at-all"])
        self.assertEqual(rc_inv, core.EXIT_ERROR)
        self.assertIn("Invalid session UUID or file path", err_inv)

        # Existing directory / bad content .sid -> immediate exit 1 (does not wait)
        t0_bad = time.monotonic()
        rc_dir, _od, err_dir = self._run_main_captured(["--cancel", self.ws])
        self.assertEqual(rc_dir, core.EXIT_ERROR)
        self.assertLess(time.monotonic() - t0_bad, 1.0)
        self.assertIn("directory", err_dir)

        bad_sid = os.path.join(self.root, "corrupt.sid")
        with open(bad_sid, "wb") as fh:
            fh.write(b"garbage-content\n")
        t0_corrupt = time.monotonic()
        rc_corrupt, out_corrupt, err_corrupt = self._run_main_captured(["--cancel", bad_sid])
        self.assertEqual(rc_corrupt, core.EXIT_ERROR)
        self.assertLess(time.monotonic() - t0_corrupt, 1.0)
        self.assertIn("valid UUID", err_corrupt)
        self.assertIn("corrupt.sid", err_corrupt)
        self.assertNotIn("garbage-content", out_corrupt)
        self.assertNotIn("garbage-content", err_corrupt)

        # Sensitive file mistakenly passed as .sid to --resume/--steer/--cancel must NEVER echo file content
        secret_sentinel = "SYNTHETIC_SENSITIVE_FILE_CONTENT_9f8e7d6c5b4a"
        secret_sid = os.path.join(self.root, "not_actually_sid.txt")
        with open(secret_sid, "wb") as fh:
            fh.write((secret_sentinel + "\n").encode("utf-8"))
        for mode_argv in (
            ["--cancel", secret_sid],
            ["--steer", secret_sid, "steer msg"],
            ["--resume", secret_sid, "resume prompt"],
        ):
            rc_sec, out_sec, err_sec = self._run_main_captured(mode_argv)
            self.assertEqual(rc_sec, core.EXIT_ERROR, "Expected exit 1 for %r" % (mode_argv,))
            self.assertIn("not_actually_sid.txt", err_sec)
            self.assertNotIn(secret_sentinel, out_sec, "Secret file content leaked to stdout for %r" % (mode_argv,))
            self.assertNotIn(secret_sentinel, err_sec, "Secret file content leaked to stderr for %r" % (mode_argv,))

        # Missing explicit .sid path -> short-waits min(3.0, remaining_timeout) then:
        # --cancel returns exit 3, --steer returns exit 1 with clear file-not-ready error (NOT "Invalid session UUID")
        missing_sid = os.path.join(self.root, "never_created.sid")
        rc_cm, _ocm, err_cm = self._run_main_captured(["--cancel", missing_sid, "--timeout", "0.25"])
        self.assertEqual(rc_cm, core.EXIT_NO_ACTIVE)
        self.assertNotIn("Invalid session UUID", err_cm)
        self.assertNotIn(core.META_PREFIX, err_cm)

        rc_sm, _osm, err_sm = self._run_main_captured(["--steer", missing_sid, "--timeout", "0.25", "hi"])
        self.assertEqual(rc_sm, core.EXIT_ERROR)
        self.assertNotIn("Invalid session UUID", err_sm)

        # Legacy server without cancel_handler -> translated clear error & exit 1
        core.ensure_state_dirs(self.state)
        legacy_sid = str(uuid.uuid4())
        legacy_srv = core.SteerServer(self.state, legacy_sid, lambda _r: {"ok": True})
        legacy_srv.start()
        try:
            rc_leg, _ol, err_leg = self._run_main_captured(["--cancel", legacy_sid])
            self.assertEqual(rc_leg, core.EXIT_ERROR)
            self.assertIn("target runner is an older version that does not support --cancel", err_leg)
        finally:
            legacy_srv.close()

        # Unsafe socket endpoint (regular file / foreign active_meta) -> exit 1
        bad_sock_sid = str(uuid.uuid4())
        fake_sock = core.preferred_socket_path(self.state, bad_sock_sid)
        with open(fake_sock, "wb") as fh:
            fh.write(b"not-a-socket")
        try:
            rc_ns, _ons, err_ns = self._run_main_captured(["--cancel", bad_sock_sid])
            self.assertEqual(rc_ns, core.EXIT_ERROR)
            self.assertIn("Unsafe steer socket", err_ns)
        finally:
            os.unlink(fake_sock)

        core.save_active_meta(self.state, bad_sock_sid, os.path.join(self.root, "foreign.sock"))
        try:
            rc_for, _ofor, err_for = self._run_main_captured(["--cancel", bad_sock_sid])
            self.assertEqual(rc_for, core.EXIT_ERROR)
            self.assertIn("does not match expected state root", err_for)
        finally:
            core.remove_active_meta(self.state, bad_sock_sid)

        # Terminal mutex state machine: running -> cancelling -> already_cancelling & steer rejected
        sig = core.SignalController()
        r_cancel = core.ClaudeSessionRunner(
            ["/bin/true"], self.ws, {}, u, "read-only", None, "hi",
            time.monotonic() + 30.0, sig, (), lambda _m: None,
        )
        ack1 = r_cancel.handle_cancel_socket({"action": "cancel"})
        self.assertEqual(ack1, {"ok": True, "action": "cancel", "state": "cancelling", "session_id": u})
        ack2 = r_cancel.handle_cancel_socket({"action": "cancel"})
        self.assertEqual(ack2, {"ok": True, "action": "cancel", "state": "already_cancelling", "session_id": u})
        st_rej = r_cancel.handle_steer_socket(core.SteerRequest("s1", "hello", False, time.monotonic() + 5.0))
        self.assertFalse(st_rej["ok"])
        self.assertIn("session cancelling", st_rej["error"])

        # Legacy server returning "unknown action" also translates cleanly -> exit 1
        unk_sid = str(uuid.uuid4())
        unk_srv = core.SteerServer(
            self.state, unk_sid, lambda _r: {"ok": True},
            cancel_handler=lambda _obj: {"ok": False, "error": "unknown action: cancel"},
        )
        unk_srv.start()
        try:
            rc_unk, _ou, err_unk = self._run_main_captured(["--cancel", unk_sid])
            self.assertEqual(rc_unk, core.EXIT_ERROR)
            self.assertIn("target runner is an older version that does not support --cancel", err_unk)
        finally:
            unk_srv.close()

        # Client connect timeout before send -> exit 124
        to_sid = str(uuid.uuid4())
        to_srv = core.SteerServer(self.state, to_sid, lambda _r: {"ok": True}, cancel_handler=lambda _o: {"ok": True, "action": "cancel", "state": "cancelling", "session_id": to_sid})
        to_srv.start()
        try:
            with mock.patch("socket.socket.connect", side_effect=socket.timeout("timed out")):
                rc_to, _oto, err_to = self._run_main_captured(["--cancel", to_sid, "--timeout", "0.5"])
            self.assertEqual(rc_to, core.EXIT_TIMEOUT)
            self.assertNotIn(core.META_PREFIX, err_to)
        finally:
            to_srv.close()

        # Client timeout AFTER send while waiting for ack -> exit 1 + delivery_unknown JSON
        ack_to_sid = str(uuid.uuid4())
        release_hang = threading.Event()

        def _slow_cancel_handler(_obj: Dict[str, Any]) -> Dict[str, Any]:
            release_hang.wait(timeout=3.0)
            return {"ok": True, "action": "cancel", "state": "cancelling", "session_id": ack_to_sid}

        ack_to_srv = core.SteerServer(self.state, ack_to_sid, lambda _r: {"ok": True}, cancel_handler=_slow_cancel_handler)
        ack_to_srv.start()
        try:
            rc_ack_to, out_ack_to, err_ack_to = self._run_main_captured(["--cancel", ack_to_sid, "--timeout", "0.25"])
            self.assertEqual(rc_ack_to, core.EXIT_ERROR)
            j_ack_to = json.loads(out_ack_to.strip())
            self.assertFalse(j_ack_to["ok"])
            self.assertTrue(j_ack_to.get("delivery_unknown"))
            self.assertNotIn(core.META_PREFIX, err_ack_to)
        finally:
            release_hang.set()
            ack_to_srv.close()

        # Terminal mutex: running -> finishing -> already_finishing
        r_fin = core.ClaudeSessionRunner(
            ["/bin/true"], self.ws, {}, u, "read-only", None, "hi",
            time.monotonic() + 30.0, sig, (), lambda _m: None,
        )
        with r_fin._terminal_lock:
            r_fin._lifecycle_phase = "finishing"
            r_fin.accepting_steers = False
        ack_fin = r_fin.handle_cancel_socket({"action": "cancel"})
        self.assertFalse(ack_fin["ok"])
        self.assertEqual(ack_fin["state"], "already_finishing")

        # Terminal mutex race: cancel wins before _finalize_on_eof transitions to finishing -> abandons reply
        r_race = core.ClaudeSessionRunner(
            ["/bin/true"], self.ws, {}, u, "read-only", None, "hi",
            time.monotonic() + 30.0, sig, (), lambda _m: None,
        )
        init_u = str(uuid.uuid4())
        rec_init = core.MessageRecord("initial", init_u, "hi", "initial")
        rec_init.status = "answered"
        r_race.ledger[init_u] = rec_init
        r_race.initial_wire_uuid = init_u
        r_race.handshake_verified = r_race.init_verified = r_race.outcome.session_ready_published = True
        r_race.state = core.STATE_CLOSING
        r_race.candidate_reply = "MUST_NOT_PUBLISH"
        r_race.proc = mock.Mock()
        r_race.proc.poll.return_value = 0
        r_race.pgid = None
        ack_race = r_race.handle_cancel_socket({"action": "cancel"})
        self.assertEqual(ack_race["state"], "cancelling")
        r_race._finalize_on_eof()
        self.assertEqual(r_race.outcome.status, "cancelled")
        self.assertEqual(r_race.outcome.reason, "cancelled_by_request")
        self.assertEqual(r_race.outcome.exit_code, core.EXIT_SIGTERM)
        self.assertIsNone(r_race.outcome.reply_text)


# ---------------------------------------------------------------- Layer 2: Integration Tests (I01-I29)


class TestLayer2Integration(unittest.TestCase):
    """High-fidelity Fake Claude subprocess integration tests covering DESIGN.md I01-I29."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(dir="/tmp", prefix="cr-i-")
        self.root = os.path.realpath(self._td.name)
        self.home = os.path.join(self.root, "home")
        self.state = os.path.join(self.root, "state")
        self.config = os.path.join(self.root, "config")
        self.ws = os.path.join(self.root, "ws")
        self.extra_dir = os.path.join(self.root, "extra")
        self.barriers = os.path.join(self.root, "barriers")
        for d in (self.home, self.state, self.config, self.ws, self.extra_dir, self.barriers):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(self.ws, "sample.txt"), "wb") as fh:
            fh.write(b"hello workspace\n")
        self.fake = FakeClaudeFixture(os.path.join(self.root, "fake"))

    def tearDown(self) -> None:
        self._td.cleanup()

    def _env(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        e = _clean_base_env(self.home, self.state, self.config, self.fake)
        if extra:
            e.update(extra)
        return e

    def _b(self, name: str) -> str:
        return os.path.join(self.barriers, name)

    # I00: Basic first-turn success, -o atomic publish, .sid publish, CLAUDE_SESSION_ID & META
    def test_i00_basic_session_and_outputs(self) -> None:
        self.fake.set_spec({"scenario": "basic", "reply": "ALL_GOOD_REPLY", "resolved_model": "claude-opus-4-6[1m]"})
        sid_file = os.path.join(self.root, "out.sid")
        out_file = os.path.join(self.root, "out.txt")
        cp = _run_cli_subprocess(["-C", self.ws, "--session-id-file", sid_file, "-o", out_file, "say hi"], env=self._env())
        self.assertEqual(cp.returncode, 0, cp.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp.stdout.decode("utf-8"), "ALL_GOOD_REPLY\n")
        self.assertEqual(core.read_file_utf8(out_file), "ALL_GOOD_REPLY\n")
        self.assertEqual(stat.S_IMODE(os.lstat(out_file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(sid_file).st_mode), 0o600)
        stderr_txt = cp.stderr.decode("utf-8")
        sids = _parse_session_ids(stderr_txt)
        self.assertEqual(len(sids), 1)
        self.assertEqual(core.read_file_utf8(sid_file).strip(), sids[0])
        meta = _parse_meta(stderr_txt)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["status"], "ok")
        self.assertEqual(meta["session_id"], sids[0])
        self.assertEqual(meta["model"], "claude-opus-4-6[1m]")
        self.assertEqual(meta["sandbox_verified"], "readonly_snapshot")

    # I01: Late bg snapshot, fast empty-before-result edge, empty placeholder -> EOF, pre-empty snapshot
    def test_i01_bg_snapshot_late_and_empty_placeholder_eof(self) -> None:
        # (a) snapshot arrives after main premature result
        self.fake.set_spec({"scenario": "bg_drain", "bg_mode": "snapshot_after_result"})
        cp = _run_cli_subprocess(["-C", self.ws, "run bg"], env=self._env())
        self.assertEqual(cp.returncode, 0, cp.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp.stdout.decode("utf-8"), "FINAL\n")
        self.assertNotIn("PREMATURE", cp.stdout.decode("utf-8"))

        # (b) task_started + tasks:[] arrive BEFORE main premature result (must still enter DRAINING_BG, NOT close stdin!)
        probe_fast = self._b("i01_fast_probe")
        self.fake.set_spec({"scenario": "bg_drain", "bg_mode": "empty_before_main_result", "probe_file": probe_fast})
        cp_fast = _run_cli_subprocess(["-C", self.ws, "run fast bg"], env=self._env())
        self.assertEqual(cp_fast.returncode, 0, cp_fast.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_fast.stdout.decode("utf-8"), "FINAL_FAST\n")
        self.assertFalse(json.loads(core.read_file_utf8(probe_fast))["stdin_eof"], "stdin must NOT close after premature main result while bg_drain_pending")

        # (b2) Same sequence but EOF immediately after PREMATURE_FAST without wakeup -> MUST fail, never publish PREMATURE_FAST
        self.fake.set_spec({"scenario": "bg_drain", "bg_mode": "empty_before_main_result", "eof_after_premature": True})
        cp_fast_eof = _run_cli_subprocess(["-C", self.ws, "run fast bg eof"], env=self._env())
        self.assertEqual(cp_fast_eof.returncode, 1)
        self.assertEqual(cp_fast_eof.stdout.decode("utf-8"), "")
        self.assertEqual(_parse_meta(cp_fast_eof.stderr.decode("utf-8"))["reason"], "bg_drain_incomplete")

        # (c) empty placeholder result(num_turns=0, result="") then EOF -> exit 1, must NOT publish STARTED
        self.fake.set_spec({"scenario": "bg_drain", "bg_mode": "empty_placeholder_then_eof"})
        cp_eof = _run_cli_subprocess(["-C", self.ws, "run bg eof"], env=self._env())
        self.assertEqual(cp_eof.returncode, 1)
        self.assertEqual(cp_eof.stdout.decode("utf-8"), "")
        meta = _parse_meta(cp_eof.stderr.decode("utf-8"))
        self.assertEqual(meta["reason"], "bg_drain_incomplete")

        # (d) pre-empty snapshot before main turn -> succeeds normally
        self.fake.set_spec({"scenario": "bg_drain", "bg_mode": "pre_empty_snapshot"})
        cp_pre = _run_cli_subprocess(["-C", self.ws, "run pre empty"], env=self._env())
        self.assertEqual(cp_pre.returncode, 0, cp_pre.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_pre.stdout.decode("utf-8"), "MAIN_AFTER_EMPTY_SNAP\n")

    # I02: tasks:[] followed by delayed wakeup -> stdin stays open, no synthetic user
    def test_i02_bg_tasks_empty_then_delayed_wakeup(self) -> None:
        empty_f = self._b("i02_empty")
        wake_b = self._b("i02_wake")
        probe_f = self._b("i02_probe")
        self.fake.set_spec({
            "scenario": "bg_drain",
            "bg_mode": "tasks_empty_wait_barrier",
            "tasks_empty_file": empty_f,
            "wakeup_barrier": wake_b,
            "probe_file": probe_f,
        })
        proc = _spawn_cli_subprocess(["-C", self.ws, "bg wait"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(empty_f))
            time.sleep(0.15)
            _touch(wake_b)
            out, err = proc.communicate(timeout=10.0)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            self.assertEqual(out.decode("utf-8"), "WAKEUP_FINAL\n")
            probe = json.loads(core.read_file_utf8(probe_f))
            self.assertFalse(probe["stdin_eof"], "stdin must remain open while awaiting bg wakeup")
            self.assertEqual(probe["user_count"], 1, "runner must NOT send synthetic user nudge")
        finally:
            _cleanup_proc(proc)

    # I03: Late bg wakeup after stdin EOF (> EOF_LEADER_WAIT_SECONDS) & missing wakeup fails
    def test_i03_closing_late_bg_over_eof_wait_and_missing_wakeup(self) -> None:
        # (a) Run in-process with patched EOF_LEADER_WAIT_SECONDS=0.35 and late_delay_seconds=0.85
        self.fake.set_spec({
            "scenario": "bg_drain",
            "bg_mode": "late_bg_after_stdin_eof",
            "late_delay_seconds": 0.85,
        })
        out_s, err_s = _MemBytesStream(), _MemBytesStream()
        with mock.patch.object(core, "EOF_LEADER_WAIT_SECONDS", 0.35):
            rc = cli.main(
                argv=["-C", self.ws, "late bg"],
                environment=self._env(),
                stdout_stream=out_s,
                stderr_stream=err_s,
            )
        self.assertEqual(rc, 0, err_s.getvalue_text())
        self.assertEqual(out_s.getvalue_text(), "LATE_SECOND_FINAL\n")

        # (b) Late bg observed in CLOSING then EOF without wakeup -> exit 1, no stale answer
        self.fake.set_spec({
            "scenario": "bg_drain",
            "bg_mode": "late_bg_after_stdin_eof",
            "late_delay_seconds": 0.1,
            "missing_wakeup": True,
        })
        cp = _run_cli_subprocess(["-C", self.ws, "late bg missing"], env=self._env())
        self.assertEqual(cp.returncode, 1)
        self.assertEqual(cp.stdout.decode("utf-8"), "")
        self.assertEqual(_parse_meta(cp.stderr.decode("utf-8"))["reason"], "bg_drain_incomplete")

    # I04: Steer vs close stdin four race points
    def test_i04_steer_vs_close_stdin_four_race_points(self) -> None:
        # (a) Written but unreplayed when u1 result arrives -> waits for u2 replay & answer
        ready_a = self._b("i04_a_ready")
        sid_a = os.path.join(self.root, "i04a.sid")
        self.fake.set_spec({"scenario": "soft_steer", "steer_mode": "race_written_unreplayed", "ready_file": ready_a})
        proc_a = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_a, "task a"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_a) and _wait_for_file(sid_a))
            cp_s = _run_cli_subprocess(["--steer", sid_a, "steer a"], env=self._env())
            self.assertEqual(cp_s.returncode, 0, cp_s.stderr.decode("utf-8", "replace"))
            out_a, err_a = proc_a.communicate(timeout=10.0)
            self.assertEqual(proc_a.returncode, 0, err_a.decode("utf-8", "replace"))
            self.assertEqual(out_a.decode("utf-8"), "FINAL_AFTER_REPLAY\n")
        finally:
            _cleanup_proc(proc_a)

        # (b) Replayed but unanswered when u1 result arrives -> waits for u2 answer
        ready_b = self._b("i04_b_ready")
        replayed_b = self._b("i04_b_rep")
        fin_b = self._b("i04_b_fin")
        sid_b = os.path.join(self.root, "i04b.sid")
        self.fake.set_spec({
            "scenario": "soft_steer", "steer_mode": "race_replayed_unanswered",
            "ready_file": ready_b, "replayed_file": replayed_b, "finish_u2_barrier": fin_b,
        })
        proc_b = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_b, "task b"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_b) and _wait_for_file(sid_b))
            cp_sb = _run_cli_subprocess(["--steer", sid_b, "steer b"], env=self._env())
            self.assertEqual(cp_sb.returncode, 0)
            self.assertTrue(_wait_for_file(replayed_b))
            time.sleep(0.08)
            self.assertIsNone(proc_b.poll(), "Runner must not exit after u1 result while u2 is unanswered")
            _touch(fin_b)
            out_b, err_b = proc_b.communicate(timeout=10.0)
            self.assertEqual(proc_b.returncode, 0, err_b.decode("utf-8", "replace"))
            self.assertEqual(out_b.decode("utf-8"), "FINAL_U2_ANSWERED\n")
        finally:
            _cleanup_proc(proc_b)

        # (c) After cutoff (CLOSING state): steer rejected immediately with {"ok": false}
        closing_f = self._b("i04_c_closing")
        exit_b = self._b("i04_c_exit")
        sid_c = os.path.join(self.root, "i04c.sid")
        self.fake.set_spec({
            "scenario": "soft_steer", "steer_mode": "race_after_close",
            "closing_ready_file": closing_f, "exit_barrier": exit_b,
        })
        proc_c = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_c, "task c"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(closing_f) and _wait_for_file(sid_c))
            cp_sc = _run_cli_subprocess(["--steer", sid_c, "too late"], env=self._env())
            self.assertEqual(cp_sc.returncode, 1)
            resp_c = json.loads(cp_sc.stdout.decode("utf-8"))
            self.assertFalse(resp_c["ok"])
            self.assertFalse(resp_c["retryable"])
            _touch(exit_b)
            out_c, err_c = proc_c.communicate(timeout=10.0)
            self.assertEqual(proc_c.returncode, 0, err_c.decode("utf-8", "replace"))
            self.assertEqual(out_c.decode("utf-8"), "DONE_BEFORE_LATE_STEER\n")
        finally:
            _cleanup_proc(proc_c)

        # (d) Socket connected & parsed, NOT yet admitted by main loop when u1 result closes session -> rejected cleanly, u1 published
        ready_d = self._b("i04_d_ready")
        wait_d = self._b("i04_d_wait")
        sid_d = os.path.join(self.root, "i04d.sid")
        self.fake.set_spec({"scenario": "basic", "reply": "U1_BEFORE_ADMIT", "ready_file": ready_d, "wait_barrier": wait_d})
        connected_ev, release_admit_ev = threading.Event(), threading.Event()
        orig_handle_sock = core.ClaudeSessionRunner.handle_steer_socket

        def _delayed_admit(runner_self: core.ClaudeSessionRunner, sreq: core.SteerRequest) -> Dict[str, Any]:
            connected_ev.set()
            release_admit_ev.wait(timeout=8.0)
            return orig_handle_sock(runner_self, sreq)

        out_d, err_d = _MemBytesStream(), _MemBytesStream()
        box_d: Dict[str, int] = {}

        def _host_d() -> None:
            with mock.patch.object(core.ClaudeSessionRunner, "handle_steer_socket", _delayed_admit):
                box_d["rc"] = cli.main(argv=["-C", self.ws, "--session-id-file", sid_d, "task d"], environment=self._env(), stdout_stream=out_d, stderr_stream=err_d)

        th_d = threading.Thread(target=_host_d, daemon=True)
        th_d.start()
        self.assertTrue(_wait_for_file(ready_d) and _wait_for_file(sid_d))
        steer_d_box: Dict[str, Any] = {}

        def _steer_d() -> None:
            steer_d_box["cp"] = _run_cli_subprocess(["--steer", sid_d, "late before admit"], env=self._env())

        th_sd = threading.Thread(target=_steer_d, daemon=True)
        th_sd.start()
        self.assertTrue(connected_ev.wait(timeout=5.0))
        _touch(wait_d)  # Let u1 finish and close stdin while steer is paused pre-admission
        time.sleep(0.15)
        release_admit_ev.set()
        th_sd.join(timeout=8.0)
        th_d.join(timeout=8.0)
        self.assertEqual(box_d.get("rc"), 0, err_d.getvalue_text())
        self.assertEqual(out_d.getvalue_text(), "U1_BEFORE_ADMIT\n")
        self.assertEqual(steer_d_box["cp"].returncode, 1)
        self.assertEqual(len(self.fake.user_frames(0)), 1)

        # (e) Admitted by main loop into StdinWriter, NOT yet written to child stdin when u1 result arrives -> waits for u2!
        ready_e = self._b("i04_e_ready")
        sid_e = os.path.join(self.root, "i04e.sid")
        self.fake.set_spec({"scenario": "soft_steer", "steer_mode": "race_written_unreplayed", "ready_file": ready_e})
        admitted_u2_ev, release_write_ev = threading.Event(), threading.Event()
        orig_mark = core.StdinWriter._mark

        def _hold_u2_write(sw_self: core.StdinWriter, item: core.WriteItem, st: str) -> None:
            if item.kind == "user" and st == "writing":
                admitted_u2_ev.set()
                release_write_ev.wait(timeout=8.0)
            orig_mark(sw_self, item, st)

        out_e, err_e = _MemBytesStream(), _MemBytesStream()
        box_e: Dict[str, int] = {}

        def _host_e() -> None:
            with mock.patch.object(core.StdinWriter, "_mark", _hold_u2_write):
                box_e["rc"] = cli.main(argv=["-C", self.ws, "--session-id-file", sid_e, "task e"], environment=self._env(), stdout_stream=out_e, stderr_stream=err_e)

        th_e = threading.Thread(target=_host_e, daemon=True)
        th_e.start()
        self.assertTrue(_wait_for_file(ready_e) and _wait_for_file(sid_e))
        steer_e_box: Dict[str, Any] = {}

        def _steer_e() -> None:
            steer_e_box["cp"] = _run_cli_subprocess(["--steer", sid_e, "admitted not written"], env=self._env())

        th_se = threading.Thread(target=_steer_e, daemon=True)
        th_se.start()
        self.assertTrue(admitted_u2_ev.wait(timeout=5.0))
        time.sleep(0.1)
        release_write_ev.set()
        th_se.join(timeout=8.0)
        th_e.join(timeout=8.0)
        self.assertEqual(steer_e_box["cp"].returncode, 0)
        self.assertEqual(box_e.get("rc"), 0, err_e.getvalue_text())
        self.assertEqual(out_e.getvalue_text(), "FINAL_AFTER_REPLAY\n")

    # I05: Tool-period soft steer -> command_lifecycle(queued) -> replay -> single merged result [u1, u2]
    def test_i05_soft_steer_tool_period_merged_result(self) -> None:
        ready_f = self._b("i05_ready")
        u2_f = self._b("i05_u2")
        rel_b = self._b("i05_rel")
        sid_file = os.path.join(self.root, "i05.sid")
        self.fake.set_spec({
            "scenario": "soft_steer",
            "steer_mode": "merge_single_result",
            "auto_command_lifecycle": True,
            "ready_file": ready_f,
            "u2_received_file": u2_f,
            "release_barrier": rel_b,
        })
        proc = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_file, "initial task"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_f) and _wait_for_file(sid_file))
            # Soft steer returns ok IMMEDIATELY without waiting for tool completion / isReplay
            cp_s = _run_cli_subprocess(["--steer", sid_file, "change direction"], env=self._env())
            self.assertEqual(cp_s.returncode, 0, cp_s.stderr.decode("utf-8", "replace"))
            resp = json.loads(cp_s.stdout.decode("utf-8"))
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["mode"], "soft_steer")
            self.assertTrue(_wait_for_file(u2_f))
            self.assertEqual(core.read_file_utf8(u2_f).strip(), resp["message_uuid"])
            _touch(rel_b)
            out, err = proc.communicate(timeout=10.0)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            self.assertEqual(out.decode("utf-8"), "MERGED: change direction\n")
            meta = _parse_meta(err.decode("utf-8"))
            self.assertEqual(meta["steers_applied"], 1)
        finally:
            _cleanup_proc(proc)

    # I06: Stale result collision, UserPromptSubmit hook rejection, wrong session_id, duplicate result
    def test_i06_soft_steer_stale_hook_reject_wrong_sid_duplicate(self) -> None:
        # (a) Stale [u1] result arrives before [u2] result
        ready_a = self._b("i06_a_ready")
        sid_a = os.path.join(self.root, "i06a.sid")
        self.fake.set_spec({"scenario": "soft_steer", "steer_mode": "stale_result_first", "ready_file": ready_a})
        proc_a = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_a, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_a) and _wait_for_file(sid_a))
            self.assertEqual(_run_cli_subprocess(["--steer", sid_a, "u2_msg"], env=self._env()).returncode, 0)
            out_a, err_a = proc_a.communicate(timeout=10.0)
            self.assertEqual(proc_a.returncode, 0, err_a.decode("utf-8", "replace"))
            self.assertEqual(out_a.decode("utf-8"), "FRESH_U2: u2_msg\n")
        finally:
            _cleanup_proc(proc_a)

        # (b) UserPromptSubmit hook rejects/drops steer -> exit 1, reason=steer_rejected_by_hook, no stale output
        ready_b = self._b("i06_b_ready")
        sid_b = os.path.join(self.root, "i06b.sid")
        self.fake.set_spec({"scenario": "soft_steer", "steer_mode": "hook_reject_steer", "ready_file": ready_b})
        proc_b = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_b, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_b) and _wait_for_file(sid_b))
            _run_cli_subprocess(["--steer", sid_b, "blocked steer"], env=self._env())
            out_b, err_b = proc_b.communicate(timeout=10.0)
            self.assertEqual(proc_b.returncode, 1)
            self.assertEqual(out_b.decode("utf-8"), "")
            self.assertEqual(_parse_meta(err_b.decode("utf-8"))["reason"], "steer_rejected_by_hook")
        finally:
            _cleanup_proc(proc_b)

        # (c) Wrong session_id on result frame -> protocol_error
        self.fake.set_spec({"scenario": "soft_steer", "steer_mode": "wrong_session_result"})
        cp_c = _run_cli_subprocess(["-C", self.ws, "u1"], env=self._env())
        self.assertEqual(cp_c.returncode, 1)
        self.assertEqual(_parse_meta(cp_c.stderr.decode("utf-8"))["reason"], "protocol_error")

        # (d) Duplicate result with same uuid -> idempotent stats (num_turns=1, not 2)
        self.fake.set_spec({"scenario": "basic", "reply": "DEDUP_OK", "duplicate_result": True, "num_turns": 1})
        cp_d = _run_cli_subprocess(["-C", self.ws, "dedup"], env=self._env())
        self.assertEqual(cp_d.returncode, 0)
        self.assertEqual(_parse_meta(cp_d.stderr.decode("utf-8"))["num_turns"], 1)

    # I07: Hard --steer --interrupt (normal + u1 -> soft u2 -> hard u3 with still_queued=[u2])
    def test_i07_hard_interrupt_normal_and_still_queued_u2(self) -> None:
        # (a) Normal hard interrupt
        ready_a = self._b("i07_a_ready")
        sid_a = os.path.join(self.root, "i07a.sid")
        self.fake.set_spec({"scenario": "hard_interrupt", "interrupt_mode": "normal", "ready_file": ready_a})
        proc_a = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_a, "slow task"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_a) and _wait_for_file(sid_a))
            cp_int = _run_cli_subprocess(["--steer", sid_a, "--interrupt", "pivot now"], env=self._env())
            self.assertEqual(cp_int.returncode, 0, cp_int.stderr.decode("utf-8", "replace"))
            resp = json.loads(cp_int.stdout.decode("utf-8"))
            self.assertEqual(resp["mode"], "hard_interrupt")
            out_a, err_a = proc_a.communicate(timeout=10.0)
            self.assertEqual(proc_a.returncode, 0, err_a.decode("utf-8", "replace"))
            self.assertEqual(out_a.decode("utf-8"), "REDIRECTED: pivot now\n")
            # CLAUDE_SESSION_ID printed ONLY ONCE despite re-emitted system/init
            self.assertEqual(len(_parse_session_ids(err_a.decode("utf-8"))), 1)
            # New instruction sent only once (u1 + u2 = 2 total users)
            self.assertEqual(len(self.fake.user_frames(0)), 2)
        finally:
            _cleanup_proc(proc_a)

        # (b) u1 -> soft u2 -> hard u3 with still_queued=[u2]: u2 preserved, never resent!
        ready_b = self._b("i07_b_ready")
        u2_b = self._b("i07_b_u2")
        sid_b = os.path.join(self.root, "i07b.sid")
        self.fake.set_spec({
            "scenario": "hard_interrupt", "interrupt_mode": "normal_with_soft_queued",
            "ready_file": ready_b, "u2_received_file": u2_b,
        })
        proc_b = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_b, "u1_orig"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_b) and _wait_for_file(sid_b))
            cp_u2 = _run_cli_subprocess(["--steer", sid_b, "u2_soft"], env=self._env())
            self.assertEqual(cp_u2.returncode, 0)
            self.assertTrue(_wait_for_file(u2_b))
            cp_u3 = _run_cli_subprocess(["--steer", sid_b, "--interrupt", "u3_hard"], env=self._env())
            self.assertEqual(cp_u3.returncode, 0)
            out_b, err_b = proc_b.communicate(timeout=10.0)
            self.assertEqual(proc_b.returncode, 0, err_b.decode("utf-8", "replace"))
            self.assertEqual(out_b.decode("utf-8"), "COMBINED: u2_soft + u3_hard\n")
            # Exactly 3 user frames sent (u1, u2, u3) -> u2 was NOT resent!
            uframes = self.fake.user_frames(0)
            self.assertEqual(len(uframes), 3)
            self.assertEqual([u["message"]["content"] for u in uframes], ["u1_orig", "u2_soft", "u3_hard"])
        finally:
            _cleanup_proc(proc_b)

    # I08: Interrupt ack delayed >2.5s while natural result/success arrives first -> no 2s blind wait
    def test_i08_hard_interrupt_late_ack_and_natural_success_race(self) -> None:
        ready_f = self._b("i08_ready")
        probe_f = self._b("i08_pre_ack")
        sid_file = os.path.join(self.root, "i08.sid")
        self.fake.set_spec({
            "scenario": "hard_interrupt",
            "interrupt_mode": "natural_success_before_ack",
            "ack_delay_seconds": 2.6,
            "ready_file": ready_f,
            "pre_ack_probe_file": probe_f,
        })
        proc = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_file, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_f) and _wait_for_file(sid_file))
            cp_int = _run_cli_subprocess(["--steer", sid_file, "--interrupt", "u2_after_ack"], env=self._env())
            self.assertEqual(cp_int.returncode, 0, cp_int.stderr.decode("utf-8", "replace"))
            out, err = proc.communicate(timeout=12.0)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            self.assertEqual(out.decode("utf-8"), "AFTER_LATE_ACK: u2_after_ack\n")
            probe = json.loads(core.read_file_utf8(probe_f))
            self.assertEqual(probe["user_count_before_ack"], 1, "New instruction must NOT be sent before matching interrupt ack")
            self.assertEqual(len(self.fake.user_frames(0)), 2)
        finally:
            _cleanup_proc(proc)

    # I09: Interrupt reject/timeout, real error not swallowed, concurrent 2xhard+1xsoft, empty reply after interrupt
    def test_i09_hard_interrupt_errors_concurrency_and_empty_reply(self) -> None:
        # (a1) wrong request_id ignored + matching reject -> fails without sending new user
        ready_a = self._b("i09_a_ready")
        sid_a = os.path.join(self.root, "i09a.sid")
        self.fake.set_spec({"scenario": "hard_interrupt", "interrupt_mode": "wrong_req_id_then_reject", "ready_file": ready_a})
        proc_a = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_a, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_a) and _wait_for_file(sid_a))
            cp_int = _run_cli_subprocess(["--steer", sid_a, "--interrupt", "should not send"], env=self._env())
            self.assertEqual(cp_int.returncode, 1)
            out_a, err_a = proc_a.communicate(timeout=10.0)
            self.assertEqual(proc_a.returncode, 1)
            self.assertEqual(_parse_meta(err_a.decode("utf-8"))["reason"], "interrupt_rejected")
            self.assertEqual(len(self.fake.user_frames(0)), 1)
        finally:
            _cleanup_proc(proc_a)

        # (a2) interrupt ack timeout (patched INTERRUPT_ACK_TIMEOUT=0.45)
        ready_t = self._b("i09_t_ready")
        sid_t = os.path.join(self.root, "i09t.sid")
        self.fake.set_spec({"scenario": "hard_interrupt", "interrupt_mode": "hang_ack", "hang_seconds": 10.0, "ready_file": ready_t})
        out_t, err_t = _MemBytesStream(), _MemBytesStream()
        result_box: Dict[str, int] = {}

        def _run_host() -> None:
            with mock.patch.object(core, "INTERRUPT_ACK_TIMEOUT", 0.45):
                result_box["rc"] = cli.main(
                    argv=["-C", self.ws, "--session-id-file", sid_t, "u1"],
                    environment=self._env(),
                    stdout_stream=out_t,
                    stderr_stream=err_t,
                )

        th = threading.Thread(target=_run_host, daemon=True)
        th.start()
        self.assertTrue(_wait_for_file(ready_t) and _wait_for_file(sid_t))
        cp_to = _run_cli_subprocess(["--steer", sid_t, "--interrupt", "never sent"], env=self._env())
        self.assertEqual(cp_to.returncode, 1)
        th.join(timeout=8.0)
        self.assertEqual(result_box.get("rc"), 1)
        self.assertEqual(_parse_meta(err_t.getvalue_text())["reason"], "interrupt_timeout")
        self.assertEqual(len(self.fake.user_frames(0)), 1)

        # (b) real errors during interrupt NOT swallowed (max_turns, provider_500_with_uuid, no_evidence)
        expected_reasons = {
            "max_turns": "error_max_turns",
            "provider_500_with_uuid": "error_during_execution",
            "no_evidence": "error_during_execution",
        }
        for err_kind, exp_reason in expected_reasons.items():
            ready_b = self._b("i09_b_" + err_kind)
            sid_b = os.path.join(self.root, "i09b_%s.sid" % err_kind)
            self.fake.set_spec({
                "scenario": "hard_interrupt", "interrupt_mode": "real_error_during_interrupt",
                "real_error_kind": err_kind, "ready_file": ready_b,
            })
            proc_b = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_b, "u1"], env=self._env())
            try:
                self.assertTrue(_wait_for_file(ready_b) and _wait_for_file(sid_b))
                _run_cli_subprocess(["--steer", sid_b, "--interrupt", "u2"], env=self._env())
                _ob, err_b = proc_b.communicate(timeout=10.0)
                self.assertEqual(proc_b.returncode, 1, "Real error %s must not be swallowed" % err_kind)
                self.assertEqual(_parse_meta(err_b.decode("utf-8"))["reason"], exp_reason)
                self.assertEqual(len(self.fake.user_frames(0)), 1, "Must NOT send new user after real error %s" % err_kind)
            finally:
                _cleanup_proc(proc_b)

        # (b2) corrupt interrupt ACK container (response is string instead of dict) -> protocol_error, no new user sent
        ready_bad_ack = self._b("i09_bad_ack")
        sid_bad_ack = os.path.join(self.root, "i09_bad_ack.sid")
        self.fake.set_spec({"scenario": "hard_interrupt", "interrupt_mode": "corrupt_ack_container", "ready_file": ready_bad_ack})
        proc_ba = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_bad_ack, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_bad_ack) and _wait_for_file(sid_bad_ack))
            cp_ba = _run_cli_subprocess(["--steer", sid_bad_ack, "--interrupt", "u2"], env=self._env())
            self.assertEqual(cp_ba.returncode, 1)
            _oba, err_ba = proc_ba.communicate(timeout=10.0)
            self.assertEqual(proc_ba.returncode, 1)
            self.assertEqual(_parse_meta(err_ba.decode("utf-8"))["reason"], "protocol_error")
            self.assertEqual(len(self.fake.user_frames(0)), 1)
        finally:
            _cleanup_proc(proc_ba)

        # (c) Concurrent 2x hard + 1x soft -> all 3 accounted for and delivered once each
        ready_c = self._b("i09_c_ready")
        int_ready_c = self._b("i09_c_int_ready")
        rel_ack_c = self._b("i09_c_rel_ack")
        sid_c = os.path.join(self.root, "i09c.sid")
        self.fake.set_spec({
            "scenario": "hard_interrupt", "interrupt_mode": "concurrent_2hard_1soft",
            "ready_file": ready_c, "interrupting_ready_file": int_ready_c, "release_ack_barrier": rel_ack_c,
        })
        proc_c = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_c, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_c) and _wait_for_file(sid_c))
            h1_box: Dict[str, Any] = {}

            def _do_hard1() -> None:
                h1_box["cp"] = _run_cli_subprocess(["--steer", sid_c, "--interrupt", "H1"], env=self._env())

            t_h1 = threading.Thread(target=_do_hard1, daemon=True)
            t_h1.start()
            self.assertTrue(_wait_for_file(int_ready_c))
            # While in INTERRUPTING, send 2nd hard and 1st soft -> both accepted & queued
            cp_h2 = _run_cli_subprocess(["--steer", sid_c, "--interrupt", "H2"], env=self._env())
            cp_s1 = _run_cli_subprocess(["--steer", sid_c, "S1"], env=self._env())
            self.assertEqual(cp_h2.returncode, 0, cp_h2.stderr.decode("utf-8", "replace"))
            self.assertEqual(cp_s1.returncode, 0, cp_s1.stderr.decode("utf-8", "replace"))
            self.assertEqual(json.loads(cp_h2.stdout.decode("utf-8"))["mode"], "queued_after_interrupt")
            self.assertEqual(json.loads(cp_s1.stdout.decode("utf-8"))["mode"], "queued_after_interrupt")
            _touch(rel_ack_c)
            t_h1.join(timeout=8.0)
            self.assertEqual(h1_box["cp"].returncode, 0)
            out_c, err_c = proc_c.communicate(timeout=10.0)
            self.assertEqual(proc_c.returncode, 0, err_c.decode("utf-8", "replace"))
            self.assertEqual(out_c.decode("utf-8"), "ALL3: H1 | H2 | S1\n")
            self.assertEqual(len(self.fake.user_frames(0)), 4)
        finally:
            _cleanup_proc(proc_c)

        # (d) Empty reply after interrupt -> exit 1, never publishes stale draft
        ready_d = self._b("i09_d_ready")
        sid_d = os.path.join(self.root, "i09d.sid")
        self.fake.set_spec({"scenario": "hard_interrupt", "interrupt_mode": "empty_reply_after_interrupt", "ready_file": ready_d})
        proc_d = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_d, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_d) and _wait_for_file(sid_d))
            self.assertEqual(_run_cli_subprocess(["--steer", sid_d, "--interrupt", "u2"], env=self._env()).returncode, 0)
            out_d, err_d = proc_d.communicate(timeout=10.0)
            self.assertEqual(proc_d.returncode, 1)
            self.assertEqual(out_d.decode("utf-8"), "")
            self.assertEqual(_parse_meta(err_d.decode("utf-8"))["reason"], "empty_reply")
        finally:
            _cleanup_proc(proc_d)

    # I10: Multi-bg same task_id different run_id + nested owned_by_subagent + empty placeholder
    def test_i10_multi_bg_same_task_id_subagent_noise_and_empty_placeholder(self) -> None:
        probe_f = self._b("i10_probe")
        self.fake.set_spec({
            "scenario": "bg_drain",
            "bg_mode": "multi_bg_subagent_and_queued_steers",
            "after_placeholder_probe_file": probe_f,
            "expect_queued_steers": 0,
        })
        cp = _run_cli_subprocess(["-C", self.ws, "multi bg"], env=self._env())
        self.assertEqual(cp.returncode, 0, cp.stderr.decode("utf-8", "replace"))
        out_txt = cp.stdout.decode("utf-8")
        self.assertEqual(out_txt, "WAKEUP_AFTER_MULTI_BG\n")
        self.assertNotIn("LEAK_SUBAGENT_TEXT", out_txt)
        probe = json.loads(core.read_file_utf8(probe_f))
        self.assertFalse(probe["stdin_eof"], "Empty placeholder must NOT close stdin")
        meta = _parse_meta(cp.stderr.decode("utf-8"))
        self.assertEqual(meta["bg_tasks_drained"], 2)

    # I11: Noise filtering vs strict corrupt frames (preserving existing -o)
    def test_i11_noise_vs_corrupt_frames_and_preserve_old_output(self) -> None:
        # (a) Subagent frames and system/thinking_tokens cleanly filtered
        self.fake.set_spec({"scenario": "basic", "reply": "CLEAN_ROOT", "subagent_noise": True, "thinking_tokens": 55})
        cp_ok = _run_cli_subprocess(["-C", self.ws, "noise test"], env=self._env())
        self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_ok.stdout.decode("utf-8"), "CLEAN_ROOT\n")
        self.assertEqual(_parse_meta(cp_ok.stderr.decode("utf-8"))["tokens"]["thinking"], 55)

        # (b) Corrupt trailing frames / no result rc=0 / nonzero exit after success -> exit 1 & old -o preserved
        out_file = os.path.join(self.root, "preserved.txt")
        core.atomic_write_text(out_file, "OLD_SACRED_CONTENT\n")
        bad_specs = [
            {"scenario": "basic", "reply": "OK", "post_result_raw_stdout_b64": base64.b64encode(b'{"type":"partial').decode("ascii")},
            {"scenario": "basic", "reply": "OK", "post_result_raw_stdout_b64": base64.b64encode(b'[1, 2, 3]\n').decode("ascii")},
            {"scenario": "basic", "reply": "OK", "post_result_raw_stdout_b64": base64.b64encode(b'\xe4\xb8').decode("ascii")},
            {"scenario": "basic", "omit_result": True, "exit_code": 0},
            {"scenario": "basic", "reply": "OK", "exit_code": 7},
        ]
        for idx, spec in enumerate(bad_specs):
            self.fake.set_spec(spec)
            cp = _run_cli_subprocess(["-C", self.ws, "-o", out_file, "corrupt %d" % idx], env=self._env())
            self.assertEqual(cp.returncode, 1, "Expected fail for corrupt case %d" % idx)
            self.assertEqual(cp.stdout.decode("utf-8"), "")
            self.assertEqual(core.read_file_utf8(out_file), "OLD_SACRED_CONTENT\n", "Old -o must remain untouched for case %d" % idx)

    # I12: Blocking stdin write deadlock protection (timeout 124, SIGTERM 143, partial steer unknown) & stderr flood
    def test_i12_stdin_blocking_write_and_stderr_flood(self) -> None:
        big_prompt_file = os.path.join(self.root, "i12_big_prompt.txt")
        with open(big_prompt_file, "wb") as fh:
            fh.write(b"P" * (384 * 1024))
        big_steer_file = os.path.join(self.root, "i12_big_steer.txt")
        with open(big_steer_file, "wb") as fh:
            fh.write(b"S" * (384 * 1024))
        out_file = os.path.join(self.root, "i12_old.txt")
        core.atomic_write_text(out_file, "KEEP_ME\n")

        # (a1) Blocking write (via --prompt-file, avoiding Linux 128 KiB argv E2BIG) + --timeout -> exit 124
        gc1 = self._b("i12_gc1.pid")
        r1 = self._b("i12_r1")
        p1 = self._b("i12_p1")
        self.fake.set_spec({
            "stop_reading_after_init": True,
            "stop_reading_after_prefix_bytes": 16,
            "prefix_received_file": p1,
            "ready_file": r1,
            "grandchild": {"pid_file": gc1, "sleep_seconds": 60.0},
        })
        t0 = time.monotonic()
        cp_to = _run_cli_subprocess(["-C", self.ws, "-o", out_file, "--timeout", "0.7", "--prompt-file", big_prompt_file], env=self._env(), timeout=15.0)
        elapsed = time.monotonic() - t0
        self.assertEqual(cp_to.returncode, 124, cp_to.stderr.decode("utf-8", "replace"))
        self.assertLess(elapsed, 8.0)
        self.assertEqual(core.read_file_utf8(out_file), "KEEP_ME\n")
        self.assertTrue(_wait_for_pid_dead(int(core.read_file_utf8(gc1).strip())))

        # (a2) Blocking write + deterministic prefix barrier + SIGTERM -> exit 143, grandchild dead, old -o intact
        gc2 = self._b("i12_gc2.pid")
        r2 = self._b("i12_r2")
        p2 = self._b("i12_p2")
        self.fake.set_spec({
            "stop_reading_after_init": True,
            "stop_reading_after_prefix_bytes": 16,
            "prefix_received_file": p2,
            "ready_file": r2,
            "grandchild": {"pid_file": gc2, "sleep_seconds": 60.0},
        })
        proc_sig = _spawn_cli_subprocess(["-C", self.ws, "-o", out_file, "--prompt-file", big_prompt_file], env=self._env())
        try:
            self.assertTrue(_wait_for_file(p2) and _wait_for_file(gc2))
            proc_sig.send_signal(signal.SIGTERM)
            _o, _e = proc_sig.communicate(timeout=10.0)
            self.assertEqual(proc_sig.returncode, 143)
            self.assertEqual(core.read_file_utf8(out_file), "KEEP_ME\n")
            self.assertTrue(_wait_for_pid_dead(int(core.read_file_utf8(gc2).strip())))
        finally:
            _cleanup_proc(proc_sig)

        # (a3) Blocking steer (~384 KiB via --prompt-file) + deterministic prefix barrier -> delivery_unknown reported
        r3 = self._b("i12_r3")
        p3 = self._b("i12_p3")
        sid3 = os.path.join(self.root, "i12_s3.sid")
        self.fake.set_spec({
            "stop_reading_after_first_user": True,
            "stop_reading_after_prefix_bytes": 16,
            "prefix_received_file": p3,
            "ready_file": r3,
        })
        proc_s3 = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid3, "short init"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(r3) and _wait_for_file(sid3))
            steer_box: Dict[str, Any] = {}

            def _do_big_steer() -> None:
                steer_box["cp"] = _run_cli_subprocess(["--steer", sid3, "--timeout", "4.0", "--prompt-file", big_steer_file], env=self._env(), timeout=12.0)

            th = threading.Thread(target=_do_big_steer, daemon=True)
            th.start()
            self.assertTrue(_wait_for_file(p3), "Fake must confirm partial steer prefix received before SIGTERM")
            proc_s3.send_signal(signal.SIGTERM)
            proc_s3.communicate(timeout=10.0)
            th.join(timeout=8.0)
            cp_st = steer_box["cp"]
            self.assertEqual(cp_st.returncode, 1)
            stdout_st = cp_st.stdout.decode("utf-8", "replace").strip()
            self.assertTrue(stdout_st, "Client must receive structured JSON payload on delivery_unknown")
            resp_st = json.loads(stdout_st)
            self.assertFalse(resp_st["ok"])
            self.assertTrue(resp_st.get("delivery_unknown"))
            combined = stdout_st + cp_st.stderr.decode("utf-8", "replace")
            self.assertIn("UNKNOWN", combined.upper())
        finally:
            _cleanup_proc(proc_s3)

        # (b) >256 KiB stderr flood with invalid UTF-8 bytes -> zero crash, zero deadlock
        self.fake.set_spec({"scenario": "basic", "reply": "SURVIVED_FLOOD", "stderr_flood_kb": 300})
        cp_fl = _run_cli_subprocess(["-C", self.ws, "flood"], env=self._env(), timeout=15.0)
        self.assertEqual(cp_fl.returncode, 0, cp_fl.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_fl.stdout.decode("utf-8"), "SURVIVED_FLOOD\n")

    # I13: No SIG_BLOCK inherited (child receives SIGTERM sentinel), grandchild reaped, post-snapshot SIGTERM -> 143
    def test_i13_signals_no_sigblock_grandchild_reap_and_post_snapshot_cancel(self) -> None:
        # (a) SIGTERM to runner -> child writes SIGTERM sentinel (proving no SIG_BLOCK!) & grandchild reaped
        sig_sent = self._b("i13_sigterm_sentinel")
        gc_pid_f = self._b("i13_gc.pid")
        ready_f = self._b("i13_ready")
        sid_f = os.path.join(self.root, "i13.sid")
        self.fake.set_spec({
            "scenario": "basic",
            "ready_file": ready_f,
            "sleep_seconds": 30.0,
            "sigterm_sentinel": sig_sent,
            "exit_on_sigterm": True,
            "grandchild": {"pid_file": gc_pid_f, "ignore_sigterm": True, "sleep_seconds": 60.0},
        })
        proc = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_f, "wait"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_f) and _wait_for_file(gc_pid_f) and _wait_for_file(sid_f))
            sid = core.read_file_utf8(sid_f).strip()
            proc.send_signal(signal.SIGTERM)
            _o, _e = proc.communicate(timeout=10.0)
            self.assertEqual(proc.returncode, 143)
            self.assertTrue(os.path.exists(sig_sent), "Child must receive SIGTERM (proving SIG_BLOCK was NOT inherited)")
            self.assertTrue(_wait_for_pid_dead(int(core.read_file_utf8(gc_pid_f).strip())))
            self.assertFalse(os.path.exists(core.preferred_socket_path(self.state, sid)))
            self.assertFalse(os.path.exists(core.active_meta_path(self.state, sid)))
        finally:
            _cleanup_proc(proc)

        # (b) SIGINT -> exit 130
        ready_i = self._b("i13_sigint_ready")
        self.fake.set_spec({"scenario": "basic", "ready_file": ready_i, "sleep_seconds": 30.0})
        proc_i = _spawn_cli_subprocess(["-C", self.ws, "wait int"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_i))
            proc_i.send_signal(signal.SIGINT)
            proc_i.communicate(timeout=10.0)
            self.assertEqual(proc_i.returncode, 130)
        finally:
            _cleanup_proc(proc_i)

        # (c) Leader exits rc=0 while grandchild holds open pipes -> killed by killpg on timeout/cleanup
        gc_hold = self._b("i13_gc_hold.pid")
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "LEADER_EXITED",
            "grandchild": {"pid_file": gc_hold, "hold_pipes": True, "sleep_seconds": 60.0},
        })
        cp_h = _run_cli_subprocess(["-C", self.ws, "--timeout", "1.0", "hold pipes"], env=self._env(), timeout=12.0)
        self.assertEqual(cp_h.returncode, 124)
        self.assertTrue(_wait_for_pid_dead(int(core.read_file_utf8(gc_hold).strip())))

        # (d) SIGTERM during post-run read-only snapshot -> returns 143 and does NOT publish output
        out_f = os.path.join(self.root, "i13_post.txt")
        core.atomic_write_text(out_f, "BEFORE_POST_CANCEL\n")
        self.fake.set_spec({"scenario": "basic", "reply": "SHOULD_NOT_PUBLISH"})
        call_count = [0]
        orig_snap = core.snapshot_workspace

        def _snap_send_sigterm(*a: Any, **kw: Any) -> Dict[str, Dict[str, Tuple[Any, ...]]]:
            call_count[0] += 1
            if call_count[0] == 2:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.05)
            return orig_snap(*a, **kw)

        out_s, err_s = _MemBytesStream(), _MemBytesStream()
        with mock.patch.object(core, "snapshot_workspace", side_effect=_snap_send_sigterm):
            rc = cli.main(argv=["-C", self.ws, "-o", out_f, "post sig"], environment=self._env(), stdout_stream=out_s, stderr_stream=err_s)
        self.assertEqual(rc, 143)
        self.assertEqual(out_s.getvalue_text(), "")
        self.assertEqual(core.read_file_utf8(out_f), "BEFORE_POST_CANCEL\n")

    # I14: Concurrent flock rejection & lock held across post-run snapshot and meta commit
    def test_i14_concurrent_flock_and_lock_held_across_post_snapshot(self) -> None:
        # First create a valid managed session
        sid_f = os.path.join(self.root, "i14.sid")
        self.fake.set_spec({"scenario": "basic", "reply": "INIT_OK"})
        cp0 = _run_cli_subprocess(["-C", self.ws, "--session-id-file", sid_f, "init"], env=self._env())
        self.assertEqual(cp0.returncode, 0)
        sid = core.read_file_utf8(sid_f).strip()

        # Start active --resume holding flock; concurrent --resume rejected without disturbing socket/sid
        ready_f = self._b("i14_ready")
        rel_b = self._b("i14_rel")
        self.fake.set_spec({"scenario": "basic", "reply": "RESUME_1_OK", "ready_file": ready_f, "wait_barrier": rel_b})
        proc1 = _spawn_cli_subprocess(["--resume", sid_f, "turn 2"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_f))
            cp_conflict = _run_cli_subprocess(["--resume", sid_f, "conflict turn"], env=self._env())
            self.assertEqual(cp_conflict.returncode, 1)
            self.assertEqual(_parse_meta(cp_conflict.stderr.decode("utf-8"))["reason"], "lock_conflict")
            # Active socket and .sid still intact
            self.assertTrue(os.path.exists(core.preferred_socket_path(self.state, sid)))
            self.assertEqual(core.read_file_utf8(sid_f).strip(), sid)
            _touch(rel_b)
            out1, err1 = proc1.communicate(timeout=10.0)
            self.assertEqual(proc1.returncode, 0, err1.decode("utf-8", "replace"))
            self.assertEqual(out1.decode("utf-8"), "RESUME_1_OK\n")
            # .lock file remains on disk (never unlinked!)
            self.assertTrue(os.path.exists(core.active_lock_path(self.state, sid)))
        finally:
            _cleanup_proc(proc1)

        # Verify lock is still held during post-run snapshot (probe from child subprocess to avoid same-process flock quirk)
        self.fake.set_spec({"scenario": "basic", "reply": "SNAP_LOCK_OK"})
        lock_probe: List[bool] = []
        call_n = [0]
        orig_snap = core.snapshot_workspace
        lock_path = core.active_lock_path(self.state, sid)

        def _probe_snap(*a: Any, **kw: Any) -> Dict[str, Dict[str, Tuple[Any, ...]]]:
            call_n[0] += 1
            if call_n[0] == 2:
                probe_code = (
                    "import fcntl, os, sys\n"
                    "fd = os.open(sys.argv[1], os.O_RDWR)\n"
                    "try:\n"
                    "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                    "    sys.exit(0)\n"
                    "except BlockingIOError:\n"
                    "    sys.exit(42)\n"
                )
                rc_p = subprocess.run([sys.executable, "-c", probe_code, lock_path]).returncode
                lock_probe.append(rc_p == 42)
            return orig_snap(*a, **kw)

        out_s, err_s = _MemBytesStream(), _MemBytesStream()
        with mock.patch.object(core, "snapshot_workspace", side_effect=_probe_snap):
            rc = cli.main(argv=["--resume", sid, "check lock"], environment=self._env(), stdout_stream=out_s, stderr_stream=err_s)
        self.assertEqual(rc, 0, err_s.getvalue_text())
        self.assertEqual(lock_probe, [True], "Session flock must remain held during post-run snapshot")

    # I15: Session ID already in use, mismatched/missing system/init session_id, SteerServer bind failure
    def test_i15_session_id_in_use_mismatch_and_bind_failure(self) -> None:
        sid_f = os.path.join(self.root, "existing.sid")
        core.atomic_write_text(sid_f, "PRESERVED_OLD_SID\n")

        # (a) Session ID already in use
        self.fake.set_spec({
            "early_exit": True,
            "exit_code": 1,
            "stderr_lines": ["Error: Session ID 11111111-1111-1111-1111-111111111111 is already in use."],
        })
        cp_a = _run_cli_subprocess(["-C", self.ws, "--session-id-file", sid_f, "dup"], env=self._env())
        self.assertEqual(cp_a.returncode, 1)
        self.assertEqual(_parse_meta(cp_a.stderr.decode("utf-8"))["reason"], "session_id_in_use")
        self.assertEqual(core.read_file_utf8(sid_f), "PRESERVED_OLD_SID\n")

        # (b) system/init mismatched session_id
        self.fake.set_spec({"scenario": "basic", "system_init_override": {"session_id": str(uuid.uuid4())}})
        cp_b = _run_cli_subprocess(["-C", self.ws, "--session-id-file", sid_f, "mis"], env=self._env())
        self.assertEqual(cp_b.returncode, 1)
        self.assertEqual(_parse_meta(cp_b.stderr.decode("utf-8"))["reason"], "protocol_error")
        self.assertEqual(core.read_file_utf8(sid_f), "PRESERVED_OLD_SID\n")

        # (b2) system/init MISSING session_id must ALSO fail with protocol_error
        self.fake.set_spec({"scenario": "basic", "system_init_override": {"session_id": "__DELETE__"}})
        cp_b2 = _run_cli_subprocess(["-C", self.ws, "--session-id-file", sid_f, "missing sid"], env=self._env())
        self.assertEqual(cp_b2.returncode, 1)
        self.assertEqual(_parse_meta(cp_b2.stderr.decode("utf-8"))["reason"], "protocol_error")
        self.assertEqual(core.read_file_utf8(sid_f), "PRESERVED_OLD_SID\n")

        # (c) SteerServer bind failure -> clean exit, no lock leaked, .sid untouched
        out_s, err_s = _MemBytesStream(), _MemBytesStream()
        with mock.patch.object(core.SteerServer, "start", side_effect=core.ClaudeRunError("bind failed", reason="socket_error")):
            rc = cli.main(argv=["-C", self.ws, "--session-id-file", sid_f, "bind fail"], environment=self._env(), stdout_stream=out_s, stderr_stream=err_s)
        self.assertEqual(rc, 1)
        self.assertEqual(_parse_meta(err_s.getvalue_text())["reason"], "socket_error")
        self.assertEqual(core.read_file_utf8(sid_f), "PRESERVED_OLD_SID\n")

    # I16: CJK long socket fallback + live steer, dual state roots same UUID, unsafe fallback dir
    def test_i16_cjk_long_socket_fallback_and_dual_roots(self) -> None:
        long_xdg = os.path.join(self.root, core.utf8_text_to_fs("中文长目录" * 8))
        os.makedirs(long_xdg, exist_ok=True)
        env_cjk = self._env({"XDG_STATE_HOME": long_xdg, "CLAUDE_RUN_STATE_DIR": ""})
        ready_f = self._b("i16_ready")
        sid_f = os.path.join(self.root, "i16.sid")
        self.fake.set_spec({"scenario": "soft_steer", "steer_mode": "merge_single_result", "ready_file": ready_f})
        proc = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_f, "u1"], env=env_cjk)
        try:
            self.assertTrue(_wait_for_file(ready_f) and _wait_for_file(sid_f))
            cp_s = _run_cli_subprocess(["--steer", sid_f, core.utf8_text_to_fs("中文纠偏")], env=env_cjk)
            self.assertEqual(cp_s.returncode, 0, cp_s.stderr.decode("utf-8", "replace"))
            out, err = proc.communicate(timeout=10.0)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            self.assertEqual(out.decode("utf-8"), "MERGED: 中文纠偏\n")
        finally:
            _cleanup_proc(proc)

        # Dual distinct long CJK state roots running the SAME UUID concurrently without collision
        shared_uuid = str(uuid.uuid4())
        st_a = os.path.join(self.root, core.utf8_text_to_fs("状态根甲" * 8))
        st_b = os.path.join(self.root, core.utf8_text_to_fs("状态根乙" * 8))
        core.save_session_meta(st_a, shared_uuid, self.ws, [], "read-only", None, None, None, None, "medium")
        core.save_session_meta(st_b, shared_uuid, self.ws, [], "read-only", None, None, None, None, "medium")
        ra, rb = self._b("i16_ra"), self._b("i16_rb")
        self.fake.set_queue([
            {"scenario": "soft_steer", "steer_mode": "merge_single_result", "ready_file": ra},
            {"scenario": "soft_steer", "steer_mode": "merge_single_result", "ready_file": rb},
        ])
        env_a = self._env({"CLAUDE_RUN_STATE_DIR": st_a})
        env_b = self._env({"CLAUDE_RUN_STATE_DIR": st_b})
        pa = _spawn_cli_subprocess(["--resume", shared_uuid, "a1"], env=env_a)
        pb = _spawn_cli_subprocess(["--resume", shared_uuid, "b1"], env=env_b)
        try:
            self.assertTrue(_wait_for_file(ra) and _wait_for_file(rb))
            self.assertEqual(_run_cli_subprocess(["--steer", shared_uuid, "steer_A"], env=env_a).returncode, 0)
            self.assertEqual(_run_cli_subprocess(["--steer", shared_uuid, "steer_B"], env=env_b).returncode, 0)
            oa, ea = pa.communicate(timeout=10.0)
            ob, eb = pb.communicate(timeout=10.0)
            self.assertEqual(pa.returncode, 0, ea.decode("utf-8", "replace"))
            self.assertEqual(pb.returncode, 0, eb.decode("utf-8", "replace"))
            self.assertEqual(oa.decode("utf-8"), "MERGED: steer_A\n")
            self.assertEqual(ob.decode("utf-8"), "MERGED: steer_B\n")
        finally:
            _cleanup_proc(pa)
            _cleanup_proc(pb)

    # I17: read-only 8 disallowed tools + env + post-run snapshot catches mutation / add-dir / chmod
    def test_i17_readonly_tools_and_post_snapshot_catches_mutations(self) -> None:
        # Clean run checks CLI flags & env
        self.fake.set_spec({"scenario": "basic", "reply": "RO_CLEAN"})
        cp_ok = _run_cli_subprocess(["-C", self.ws, "--add-dir", self.extra_dir, "check ro"], env=self._env())
        self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr.decode("utf-8", "replace"))
        call = self.fake.calls()[0]
        idx_dt = call["argv"].index("--disallowedTools")
        self.assertEqual(
            set(call["argv"][idx_dt + 1].split(",")),
            {"Edit", "Write", "NotebookEdit", "EnterWorktree", "ExitWorktree", "CronCreate", "CronDelete", "ScheduleWakeup"},
        )
        self.assertEqual(call["env"].get("GIT_OPTIONAL_LOCKS"), "0")
        self.assertEqual(call["env"].get("PYTHONDONTWRITEBYTECODE"), "1")

        # Mutations in cwd, add-dir, and chmod are all caught
        out_f = os.path.join(self.root, "i17_out.txt")
        core.atomic_write_text(out_f, "UNCHANGED\n")
        extra_file = os.path.join(self.extra_dir, "target.txt")
        with open(extra_file, "wb") as fh:
            fh.write(b"v1\n")

        cases = [
            [{"action": "write", "path": os.path.join(self.ws, "sneaky.txt"), "content": "x"}],
            [{"action": "write", "path": extra_file, "content": "v2\n"}],
            [{"action": "chmod", "path": os.path.join(self.ws, "sample.txt"), "mode": 0o755}],
        ]
        for muts in cases:
            self.fake.set_spec({"scenario": "basic", "reply": "FAKE_SUCCESS", "mutations": muts})
            cp_m = _run_cli_subprocess(["-C", self.ws, "--add-dir", self.extra_dir, "-o", out_f, "mutate"], env=self._env())
            self.assertEqual(cp_m.returncode, 1)
            self.assertEqual(cp_m.stdout.decode("utf-8"), "")
            self.assertEqual(core.read_file_utf8(out_f), "UNCHANGED\n")
            self.assertEqual(_parse_meta(cp_m.stderr.decode("utf-8"))["reason"], "readonly_workspace_mutated")

    # I18: --write handshake gates (2.1.335 sandbox_enabled=false / startup_failure_reason / 2.1.330 missing)
    def test_i18_write_handshake_gate_and_fail_closed_both_versions(self) -> None:
        sid_f = os.path.join(self.root, "i18.sid")
        # (a) 2.1.335 sandbox_enabled: false -> rejected BEFORE first user sent
        self.fake.set_spec({
            "protocol_version": "2.1.335",
            "init_response_override": {"payload": {"sandbox_enabled": False}},
        })
        cp_false = _run_cli_subprocess(["-C", self.ws, "--write", "--session-id-file", sid_f, "edit"], env=self._env())
        self.assertEqual(cp_false.returncode, 1)
        self.assertEqual(self.fake.user_frames(0), [], "Initial user must NOT be sent when sandbox_enabled=false")
        self.assertFalse(os.path.exists(sid_f))
        err_txt = cp_false.stderr.decode("utf-8")
        self.assertEqual(_parse_meta(err_txt)["reason"], "sandbox_required_unavailable")
        self.assertIn("bubblewrap", err_txt)
        self.assertIn("--yolo", err_txt)

        # (b) startup_failure_reason: sandbox_required_unavailable
        self.fake.set_spec({
            "early_exit": True,
            "exit_code": 1,
            "early_stdout_frames": [{"type": "system", "subtype": "error", "startup_failure_reason": "sandbox_required_unavailable"}],
        })
        cp_sfr = _run_cli_subprocess(["-C", self.ws, "--write", "--session-id-file", sid_f, "edit"], env=self._env())
        self.assertEqual(cp_sfr.returncode, 1)
        self.assertEqual(_parse_meta(cp_sfr.stderr.decode("utf-8"))["reason"], "sandbox_required_unavailable")
        self.assertFalse(os.path.exists(sid_f))

        # (c) 2.1.335 sandbox_enabled=true -> passes, no permissions.allow:["Bash"], sandbox_verified=="true"
        self.fake.set_spec({"protocol_version": "2.1.335", "scenario": "basic", "reply": "WRITE_335"})
        cp_335 = _run_cli_subprocess(["-C", self.ws, "--write", "edit"], env=self._env())
        self.assertEqual(cp_335.returncode, 0, cp_335.stderr.decode("utf-8", "replace"))
        self.assertEqual(_parse_meta(cp_335.stderr.decode("utf-8"))["sandbox_verified"], "true")
        call = self.fake.calls()[0]
        settings_arg = json.loads(call["argv"][call["argv"].index("--settings") + 1])
        self.assertNotIn("permissions", settings_arg)
        self.assertTrue(settings_arg["sandbox"]["failIfUnavailable"])

        # (d) 2.1.330 omits sandbox_enabled -> passes with sandbox_verified=="enforced"
        self.fake.set_spec({"protocol_version": "2.1.330", "scenario": "basic", "reply": "WRITE_330"})
        cp_330 = _run_cli_subprocess(["-C", self.ws, "--write", "edit"], env=self._env())
        self.assertEqual(cp_330.returncode, 0, cp_330.stderr.decode("utf-8", "replace"))
        self.assertEqual(_parse_meta(cp_330.stderr.decode("utf-8"))["sandbox_verified"], "enforced")

    # I19: --yolo disables sandbox & rejects permission mode override before first user
    def test_i19_yolo_disables_sandbox_and_rejects_mode_override(self) -> None:
        self.fake.set_spec({"scenario": "basic", "reply": "YOLO_OK"})
        cp_ok = _run_cli_subprocess(["-C", self.ws, "--yolo", "run"], env=self._env())
        self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr.decode("utf-8", "replace"))
        call = self.fake.calls()[0]
        self.assertEqual(call["argv"][call["argv"].index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(json.loads(call["argv"][call["argv"].index("--settings") + 1]), {"sandbox": {"enabled": False}})
        self.assertEqual(_parse_meta(cp_ok.stderr.decode("utf-8"))["sandbox_verified"], "disabled")

        # Managed policy forces acceptEdits -> rejected before sending initial user
        self.fake.set_spec({"init_response_override": {"payload": {"current_permission_mode": "acceptEdits"}}})
        cp_rej = _run_cli_subprocess(["-C", self.ws, "--yolo", "run"], env=self._env())
        self.assertEqual(cp_rej.returncode, 1)
        self.assertEqual(self.fake.user_frames(0), [])
        self.assertEqual(_parse_meta(cp_rej.stderr.decode("utf-8"))["reason"], "permission_mode_mismatch")

    # I20: OAuth env isolation, default --effort medium, settings.json & handshake auth/fast gates
    def test_i20_oauth_isolation_handshake_gates_and_fast_redline(self) -> None:
        self.fake.set_spec({"scenario": "basic", "reply": "OAUTH_OK"})
        dirty = self._env({
            "ANTHROPIC_API_KEY": "sk-ant-dirty",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_SIMPLE": "1",
            "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1",
            "CLAUDE_CODE_ENABLE_FAST_MODE": "1",
        })
        cp = _run_cli_subprocess(["-C", self.ws, "oauth"], env=dirty)
        self.assertEqual(cp.returncode, 0, cp.stderr.decode("utf-8", "replace"))
        call = self.fake.calls()[0]
        self.assertEqual(call["argv"][call["argv"].index("--effort") + 1], "medium")
        for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_SKIP_PROMPT_HISTORY", "CLAUDE_CODE_ENABLE_FAST_MODE"):
            self.assertNotIn(k, call["env"])

        # Handshake gates: non-OAuth tokenSource, non-firstParty apiProvider, fast_mode_state="on"
        for payload_ov in (
            {"account": {"apiProvider": "firstParty", "tokenSource": "ANTHROPIC_AUTH_TOKEN"}},
            {"account": {"apiProvider": "thirdParty", "tokenSource": "none"}},
            {"fast_mode_state": "on"},
        ):
            self.fake.set_spec({"init_response_override": {"payload": payload_ov}})
            cp_bad = _run_cli_subprocess(["-C", self.ws, "blocked"], env=self._env())
            self.assertEqual(cp_bad.returncode, 1)
            self.assertEqual(self.fake.user_frames(0), [], "User frame must NOT be sent for %r" % (payload_ov,))
            self.assertEqual(_parse_meta(cp_bad.stderr.decode("utf-8"))["reason"], "auth_route_conflict")

        # settings.json conflict blocks before spawning fake
        ws_claude = os.path.join(self.ws, ".claude")
        os.makedirs(ws_claude, exist_ok=True)
        with open(os.path.join(ws_claude, "settings.json"), "wb") as fh:
            fh.write(json.dumps({"apiKeyHelper": "/bin/echo secret"}).encode("utf-8"))
        self.fake.set_spec({"scenario": "basic", "reply": "NEVER"})
        cp_set = _run_cli_subprocess(["-C", self.ws, "blocked"], env=self._env())
        self.assertEqual(cp_set.returncode, 1)
        self.assertEqual(self.fake.calls(), [])
        self.assertEqual(_parse_meta(cp_set.stderr.decode("utf-8"))["reason"], "auth_route_conflict")

    # I21: Profile execution (launcher + env), unrecognized_model ignored, full secret redaction, cost_usd null
    def test_i21_profile_execution_unrecognized_model_and_redaction(self) -> None:
        pdir = os.path.join(self.config, "profiles")
        os.makedirs(pdir, exist_ok=True)
        prof_path = os.path.join(pdir, "ext_srv.json")
        with open(prof_path, "wb") as fh:
            fh.write(json.dumps({
                "launcher": self.fake.bin_path,
                "required_env": ["EXT_PROV_KEY"],
                "env": {
                    "ANTHROPIC_BASE_URL": "https://api.example.invalid/anthropic",
                    "ANTHROPIC_AUTH_TOKEN": "${EXT_PROV_KEY}",
                    "CUSTOM_SECRET_TOKEN": "literal-topsecret-88888",
                },
                "default_model": "ext-pro",
                "disable_subagents": True,
            }).encode("utf-8"))

        env = self._env({
            "EXT_PROV_KEY": "expanded-topsecret-99999",
            "ANTHROPIC_API_KEY": "parent-stale-key-77777",
        })
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "PROFILE_OK expanded-topsecret-99999 literal-topsecret-88888",
            "stderr_lines": ["[claude-code:unrecognized_model] ext-pro"],
            "total_cost_usd": 1.23,
        })
        out_f = os.path.join(self.root, "i21_out.txt")
        cp = _run_cli_subprocess(["-C", self.ws, "--profile", "ext_srv", "-o", out_f, "run"], env=env)
        self.assertEqual(cp.returncode, 0, cp.stderr.decode("utf-8", "replace"))
        out_txt = cp.stdout.decode("utf-8")
        self.assertNotIn("expanded-topsecret-99999", out_txt)
        self.assertNotIn("literal-topsecret-88888", out_txt)
        self.assertEqual(core.read_file_utf8(out_f), out_txt)
        meta = _parse_meta(cp.stderr.decode("utf-8"))
        self.assertIsNone(meta["cost_usd"])
        call = self.fake.calls()[0]
        self.assertNotIn("ANTHROPIC_API_KEY", call["env"])
        self.assertEqual(call["env"]["ANTHROPIC_AUTH_TOKEN"], "expanded-topsecret-99999")
        self.assertEqual(call["env"]["CLAUDE_RUN_ACTIVE"], "1")

        # Failure path also redacts secrets in stderr & META.error
        self.fake.set_spec({
            "early_exit": True,
            "exit_code": 1,
            "stderr_lines": [
                "[claude-code:unrecognized_model] ignore this",
                "auth failed with expanded-topsecret-99999 and literal-topsecret-88888",
            ],
        })
        cp_fail = _run_cli_subprocess(["-C", self.ws, "--profile", "ext_srv", "fail"], env=env)
        self.assertEqual(cp_fail.returncode, 1)
        err_fail = cp_fail.stderr.decode("utf-8")
        self.assertNotIn("expanded-topsecret-99999", err_fail)
        self.assertNotIn("literal-topsecret-88888", err_fail)
        self.assertNotIn("unrecognized_model", _parse_meta(err_fail)["error"])

    # I22: Three-way recursion guard integration matrix
    def test_i22_three_way_recursion_guard_integration(self) -> None:
        self.fake.set_spec({"scenario": "basic", "reply": "SHOULD_NOT_RUN"})
        sid = str(uuid.uuid4())
        for marker in ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE"):
            fresh_state = os.path.join(self.root, "state-i22-" + marker)
            env = self._env({marker: "1", "CLAUDE_RUN_STATE_DIR": fresh_state})
            # normal, --resume, --steer all blocked without touching fake or state_dir
            for argv in (["-C", self.ws, "hi"], ["--resume", sid, "hi"], ["--steer", sid, "hi"]):
                cp = _run_cli_subprocess(argv, env=env)
                self.assertEqual(cp.returncode, 1, "Expected block for %s %r" % (marker, argv))
                self.assertFalse(os.path.exists(fresh_state))
            self.assertEqual(self.fake.calls(), [])
            # standalone --list-models IS exempt and succeeds
            cp_lm = _run_cli_subprocess(["--list-models"], env=env)
            self.assertEqual(cp_lm.returncode, 0, cp_lm.stderr.decode("utf-8", "replace"))
            self.assertIn("opus", cp_lm.stdout.decode("utf-8"))
            self.fake.set_spec({"scenario": "basic", "reply": "SHOULD_NOT_RUN"})

    # I23: --resume full matrix & failed escalation never mutates saved session meta
    def test_i23_resume_full_matrix_and_failure_never_escalates(self) -> None:
        pdir = os.path.join(self.config, "profiles")
        os.makedirs(pdir, exist_ok=True)
        prof_file = os.path.join(pdir, "fp_prof.json")
        with open(prof_file, "wb") as fh:
            fh.write(json.dumps({
                "launcher": self.fake.bin_path,
                "required_env": ["FP_KEY"],
                "env": {"ANTHROPIC_BASE_URL": "https://ep1.example.invalid", "ANTHROPIC_AUTH_TOKEN": "${FP_KEY}"},
            }).encode("utf-8"))

        # Create read-only managed session
        sid_f = os.path.join(self.root, "i23.sid")
        self.fake.set_spec({"scenario": "basic", "reply": "T1"})
        cp1 = _run_cli_subprocess(["-C", self.ws, "-m", "sonnet", "-e", "low", "--session-id-file", sid_f, "t1"], env=self._env())
        self.assertEqual(cp1.returncode, 0)
        sid = core.read_file_utf8(sid_f).strip()

        # Different -C rejected
        cp_bad_cwd = _run_cli_subprocess(["--resume", sid, "-C", self.extra_dir, "t2"], env=self._env())
        self.assertEqual(cp_bad_cwd.returncode, 1)
        self.assertEqual(_parse_meta(cp_bad_cwd.stderr.decode("utf-8"))["reason"], "resume_cwd_mismatch")

        # Switching to profile rejected
        cp_bad_prof = _run_cli_subprocess(["--resume", sid, "--profile", "fp_prof", "t2"], env=self._env({"FP_KEY": "secret-111111"}))
        self.assertEqual(cp_bad_prof.returncode, 1)
        self.assertEqual(_parse_meta(cp_bad_prof.stderr.decode("utf-8"))["reason"], "resume_profile_mismatch")

        # Escalation attempt (--resume --write --add-dir extra) fails at 5 stages:
        # 1) before ready (handshake fail), 2) after ready (fatal result), 3) pre-commit (corrupt trailing frame),
        # 4) real -o replacement failure, 5) real stdout write failure (BrokenPipeError)
        fail_specs = [
            {"early_exit": True, "exit_code": 1, "stderr_lines": ["fail pre-ready"]},
            {"scenario": "basic", "result_subtype": "error_during_execution", "result_is_error": True, "reply": "boom"},
            {"scenario": "basic", "reply": "OK", "post_result_raw_stdout_b64": base64.b64encode(b"{bad").decode("ascii")},
        ]
        for idx, fspec in enumerate(fail_specs):
            self.fake.set_spec(fspec)
            cp_f = _run_cli_subprocess(["--resume", sid_f, "--write", "--add-dir", self.extra_dir, "esc %d" % idx], env=self._env())
            self.assertEqual(cp_f.returncode, 1, "Escalation fail stage %d must fail" % idx)

        # Stage 4: real -o os.replace failure -> old -o preserved AND saved session meta still read-only without extra_dir!
        i23_out = os.path.join(self.root, "i23_sacred.txt")
        core.atomic_write_text(i23_out, "OLD_I23_SACRED\n")
        self.fake.set_spec({"scenario": "basic", "reply": "SHOULD_NOT_COMMIT_OUT"})
        orig_replace = os.replace
        real_i23_out = os.path.realpath(i23_out)

        def _fail_out_replace(src: str, dst: str) -> None:
            if os.path.realpath(dst) == real_i23_out:
                raise OSError(errno.EIO, "injected output replace failure")
            orig_replace(src, dst)

        out_s4, err_s4 = _MemBytesStream(), _MemBytesStream()
        with mock.patch("os.replace", side_effect=_fail_out_replace):
            rc4 = cli.main(
                argv=["--resume", sid_f, "--write", "--add-dir", self.extra_dir, "-o", i23_out, "esc out fail"],
                environment=self._env(), stdout_stream=out_s4, stderr_stream=err_s4,
            )
        self.assertEqual(rc4, 1)
        self.assertEqual(core.read_file_utf8(i23_out), "OLD_I23_SACRED\n")

        # Stage 5: real stdout write failure (BrokenPipeError) -> old -o AND saved session meta both rolled back!
        self.fake.set_spec({"scenario": "basic", "reply": "SHOULD_ROLLBACK_ON_STDOUT_FAIL"})
        class _BrokenStdout:
            def write(self, _data: Any) -> int:
                raise BrokenPipeError(errno.EPIPE, "broken stdout pipe")
            def flush(self) -> None:
                pass
        err_s5 = _MemBytesStream()
        rc5 = cli.main(
            argv=["--resume", sid_f, "--write", "--add-dir", self.extra_dir, "-o", i23_out, "esc stdout fail"],
            environment=self._env(), stdout_stream=_BrokenStdout(), stderr_stream=err_s5,
        )
        self.assertEqual(rc5, 1)
        self.assertEqual(core.read_file_utf8(i23_out), "OLD_I23_SACRED\n")

        # Bare --resume afterwards MUST still inherit read-only, sonnet, low, and NO extra_dir!
        self.fake.set_spec({"scenario": "basic", "reply": "STILL_READONLY"})
        cp_bare = _run_cli_subprocess(["--resume", sid_f, "bare resume"], env=self._env())
        self.assertEqual(cp_bare.returncode, 0, cp_bare.stderr.decode("utf-8", "replace"))
        call_bare = self.fake.calls()[0]
        self.assertEqual(call_bare["argv"][call_bare["argv"].index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(call_bare["argv"][call_bare["argv"].index("--model") + 1], "sonnet")
        self.assertEqual(call_bare["argv"][call_bare["argv"].index("--effort") + 1], "low")
        self.assertNotIn("--add-dir", call_bare["argv"])

        # Add a temporary add-dir successfully, then delete it -> next --resume must reject missing add-dir
        temp_add = os.path.join(self.root, "temp_add_dir")
        os.makedirs(temp_add, exist_ok=True)
        self.fake.set_spec({"scenario": "basic", "reply": "ADDED_OK"})
        self.assertEqual(_run_cli_subprocess(["--resume", sid, "--add-dir", temp_add, "add"], env=self._env()).returncode, 0)
        os.rmdir(temp_add)
        cp_miss = _run_cli_subprocess(["--resume", sid, "after rm"], env=self._env())
        self.assertEqual(cp_miss.returncode, 1)
        self.assertEqual(_parse_meta(cp_miss.stderr.decode("utf-8"))["reason"], "resume_add_dir_missing")

        # Profile inheritance on bare --resume, explicit mismatch rejection, and fingerprint pinning
        other_prof_file = os.path.join(pdir, "other_prof.json")
        with open(other_prof_file, "wb") as fh:
            fh.write(json.dumps({
                "launcher": self.fake.bin_path,
                "required_env": ["FP_KEY"],
                "env": {"ANTHROPIC_BASE_URL": "https://other.example.invalid", "ANTHROPIC_AUTH_TOKEN": "${FP_KEY}"},
            }).encode("utf-8"))

        sid_p = os.path.join(self.root, "i23p.sid")
        self.fake.set_spec({"scenario": "basic", "reply": "P1"})
        cp_p1 = _run_cli_subprocess(["-C", self.ws, "--profile", "fp_prof", "--session-id-file", sid_p, "p1"], env=self._env({"FP_KEY": "key-v1-123456"}))
        self.assertEqual(cp_p1.returncode, 0, cp_p1.stderr.decode("utf-8", "replace"))

        # Bare --resume (omitting --profile) MUST inherit saved profile 'fp_prof' and allow key rotation
        self.fake.set_spec({"scenario": "basic", "reply": "P2_BARE_INHERITED"})
        cp_p_bare = _run_cli_subprocess(["--resume", sid_p, "p2 bare"], env=self._env({"FP_KEY": "key-v2-654321"}))
        self.assertEqual(cp_p_bare.returncode, 0, cp_p_bare.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_p_bare.stdout.decode("utf-8").strip(), "P2_BARE_INHERITED")
        meta_p_bare = _parse_meta(cp_p_bare.stderr.decode("utf-8"))
        self.assertEqual(meta_p_bare["profile"], "fp_prof")
        self.assertIsNone(meta_p_bare["cost_usd"])
        call_p_bare = self.fake.calls()[0]
        self.assertEqual(call_p_bare["env"].get("ANTHROPIC_BASE_URL"), "https://ep1.example.invalid")
        self.assertEqual(call_p_bare["env"].get("ANTHROPIC_AUTH_TOKEN"), "key-v2-654321")

        # Explicit matching --profile also succeeds with key rotation
        self.fake.set_spec({"scenario": "basic", "reply": "P2_ROTATED"})
        cp_p2 = _run_cli_subprocess(["--resume", sid_p, "--profile", "fp_prof", "p2"], env=self._env({"FP_KEY": "key-v3-777777"}))
        self.assertEqual(cp_p2.returncode, 0, cp_p2.stderr.decode("utf-8", "replace"))

        # Explicit different --profile (A -> B) rejected with resume_profile_mismatch
        cp_p_switch = _run_cli_subprocess(["--resume", sid_p, "--profile", "other_prof", "p_switch"], env=self._env({"FP_KEY": "key-v3-777777"}))
        self.assertEqual(cp_p_switch.returncode, 1)
        self.assertEqual(_parse_meta(cp_p_switch.stderr.decode("utf-8"))["reason"], "resume_profile_mismatch")

        # Change endpoint in same-name profile -> rejected (both bare --resume and explicit --profile)
        with open(prof_file, "wb") as fh:
            fh.write(json.dumps({
                "launcher": self.fake.bin_path,
                "required_env": ["FP_KEY"],
                "env": {"ANTHROPIC_BASE_URL": "https://ep2-different.example.invalid", "ANTHROPIC_AUTH_TOKEN": "${FP_KEY}"},
            }).encode("utf-8"))
        cp_p3_bare = _run_cli_subprocess(["--resume", sid_p, "p3 bare"], env=self._env({"FP_KEY": "key-v3-777777"}))
        self.assertEqual(cp_p3_bare.returncode, 1)
        self.assertEqual(_parse_meta(cp_p3_bare.stderr.decode("utf-8"))["reason"], "profile_fingerprint_mismatch")
        cp_p3 = _run_cli_subprocess(["--resume", sid_p, "--profile", "fp_prof", "p3"], env=self._env({"FP_KEY": "key-v3-777777"}))
        self.assertEqual(cp_p3.returncode, 1)
        self.assertEqual(_parse_meta(cp_p3.stderr.decode("utf-8"))["reason"], "profile_fingerprint_mismatch")

    # I24: --max-turns passthrough & structured error_max_turns
    def test_i24_max_turns_passthrough_and_structured_error(self) -> None:
        out_f = os.path.join(self.root, "i24.txt")
        core.atomic_write_text(out_f, "OLD_I24\n")
        self.fake.set_spec({
            "scenario": "basic",
            "result_subtype": "error_max_turns",
            "result_is_error": True,
            "reply": "Hit max turns limit",
        })
        cp = _run_cli_subprocess(["-C", self.ws, "--max-turns", "1", "-o", out_f, "run"], env=self._env())
        self.assertEqual(cp.returncode, 1)
        call = self.fake.calls()[0]
        self.assertEqual(call["argv"][call["argv"].index("--max-turns") + 1], "1")
        self.assertEqual(_parse_meta(cp.stderr.decode("utf-8"))["reason"], "error_max_turns")
        self.assertEqual(core.read_file_utf8(out_f), "OLD_I24\n")

    # I25: --list-models integration (initialize, timeout 124 + grandchild reap, profile static & corrupt)
    def test_i25_list_models_integration(self) -> None:
        self.fake.set_spec({"scenario": "basic"})
        cp = _run_cli_subprocess(["--list-models"], env=self._env())
        self.assertEqual(cp.returncode, 0, cp.stderr.decode("utf-8", "replace"))
        out = cp.stdout.decode("utf-8")
        self.assertIn("default\tefforts:", out)
        self.assertIn("opus\tefforts:", out)
        self.assertNotIn("firstParty", out)
        self.assertNotIn("account", out)

        # Timeout 124 & grandchild cleanup
        gc = self._b("i25_gc.pid")
        self.fake.set_spec({"hang_handshake": True, "grandchild": {"pid_file": gc, "sleep_seconds": 60.0}})
        cp_to = _run_cli_subprocess(["--list-models", "--timeout", "0.45"], env=self._env(), timeout=10.0)
        self.assertEqual(cp_to.returncode, 124)
        if os.path.exists(gc):
            self.assertTrue(_wait_for_pid_dead(int(core.read_file_utf8(gc).strip())))

        # Profile static models & corrupt static models (no fallback)
        pdir = os.path.join(self.config, "profiles")
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "static_m.json"), "wb") as fh:
            fh.write(json.dumps({"models": [{"slug": "m-one", "efforts": ["low", "high"], "default": True}]}).encode("utf-8"))
        cp_st = _run_cli_subprocess(["--list-models", "--profile", "static_m"], env=self._env())
        self.assertEqual(cp_st.returncode, 0)
        self.assertEqual(cp_st.stdout.decode("utf-8").strip(), "m-one\tefforts: low, high\t[default]")

        with open(os.path.join(pdir, "broken_m.json"), "wb") as fh:
            fh.write(json.dumps({"models": []}).encode("utf-8"))
        cp_br = _run_cli_subprocess(["--list-models", "--profile", "broken_m"], env=self._env())
        self.assertEqual(cp_br.returncode, 1)
        self.assertEqual(cp_br.stdout.decode("utf-8"), "")

    # I26: LC_ALL=C PYTHONUTF8=0 + CJK paths/prompt/steer/reply + 1-byte split UTF-8 + truncated UTF-8 error
    def test_i26_lc_all_c_chunked_utf8_and_truncated_utf8(self) -> None:
        cjk_ws = os.path.join(self.root, core.utf8_text_to_fs("中文工作区"))
        os.makedirs(cjk_ws, exist_ok=True)
        cjk_out = os.path.join(self.root, core.utf8_text_to_fs("输出_结果.txt"))
        cjk_sid = os.path.join(self.root, core.utf8_text_to_fs("会话_编号.sid"))
        ready_f = self._b("i26_ready")
        c_env = self._env({"LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0"})

        self.fake.set_spec({
            "scenario": "soft_steer",
            "steer_mode": "merge_single_result",
            "ready_file": ready_f,
            "chunk_utf8_bytes": 1,  # Splits every multi-byte CJK character across os.write calls!
        })
        proc = _spawn_cli_subprocess(["-C", cjk_ws, "--session-id-file", cjk_sid, "-o", cjk_out, core.utf8_text_to_fs("初始中文提示 🚀")], env=c_env)
        try:
            self.assertTrue(_wait_for_file(ready_f) and _wait_for_file(cjk_sid))
            cp_s = _run_cli_subprocess(["--steer", cjk_sid, core.utf8_text_to_fs("纠偏中文指令 ✨")], env=c_env)
            self.assertEqual(cp_s.returncode, 0, cp_s.stderr.decode("utf-8", "replace"))
            out, err = proc.communicate(timeout=15.0)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            expected = "MERGED: 纠偏中文指令 ✨\n".encode("utf-8")
            self.assertEqual(out, expected)
            with open(cjk_out, "rb") as fh:
                self.assertEqual(fh.read(), expected)
        finally:
            _cleanup_proc(proc)

        # Trailing half UTF-8 character at EOF -> protocol_error
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "中文正常",
            "post_result_raw_stdout_b64": base64.b64encode(b"\xe4\xb8").decode("ascii"),
        })
        cp_bad = _run_cli_subprocess(["-C", cjk_ws, "bad utf8"], env=c_env)
        self.assertEqual(cp_bad.returncode, 1)
        self.assertEqual(_parse_meta(cp_bad.stderr.decode("utf-8", "replace"))["reason"], "protocol_error")

    # I27: Queued steers during DRAINING_BG (2 distinct steers flushed in order) & MAX_INFLIGHT_STEERS limit
    def test_i27_queued_steers_during_bg_drain_and_inflight_limit(self) -> None:
        draining_f = self._b("i27_draining")
        queued_b = self._b("i27_queued_b")
        probe_f = self._b("i27_after_ph")
        sid_f = os.path.join(self.root, "i27.sid")
        self.fake.set_spec({
            "scenario": "bg_drain",
            "bg_mode": "multi_bg_subagent_and_queued_steers",
            "draining_ready_file": draining_f,
            "wait_steers_queued_barrier": queued_b,
            "after_placeholder_probe_file": probe_f,
            "expect_queued_steers": 2,
        })
        proc = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_f, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(draining_f) and _wait_for_file(sid_f))
            # Allow runner main loop a moment to process MAIN_STARTED -> DRAINING_BG
            time.sleep(0.08)
            s1 = _run_cli_subprocess(["--steer", sid_f, "queued_first"], env=self._env())
            s2 = _run_cli_subprocess(["--steer", sid_f, "queued_second"], env=self._env())
            self.assertEqual(s1.returncode, 0, s1.stderr.decode("utf-8", "replace"))
            self.assertEqual(s2.returncode, 0, s2.stderr.decode("utf-8", "replace"))
            r1 = json.loads(s1.stdout.decode("utf-8"))
            r2 = json.loads(s2.stdout.decode("utf-8"))
            self.assertEqual(r1["mode"], "queued_for_bg_drain")
            self.assertEqual(r2["mode"], "queued_for_bg_drain")
            self.assertNotEqual(r1["message_uuid"], r2["message_uuid"])
            _touch(queued_b)
            out, err = proc.communicate(timeout=10.0)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            self.assertEqual(out.decode("utf-8"), "APPLIED: queued_first | queued_second\n")
            # Confirm empty placeholder did NOT flush queued steers early
            probe = json.loads(core.read_file_utf8(probe_f))
            self.assertEqual(probe["user_count"], 1)
        finally:
            _cleanup_proc(proc)

        # MAX_INFLIGHT_STEERS limit returns retryable rejection (patched limit=2 for speed)
        ready_lim = self._b("i27_lim_ready")
        rel_lim = self._b("i27_lim_rel")
        sid_lim = os.path.join(self.root, "i27_lim.sid")
        self.fake.set_spec({"scenario": "soft_steer", "steer_mode": "wait_many_steers", "ready_file": ready_lim, "release_barrier": rel_lim})
        out_l, err_l = _MemBytesStream(), _MemBytesStream()
        box: Dict[str, int] = {}

        def _host_lim() -> None:
            with mock.patch.object(core, "MAX_INFLIGHT_STEERS", 2):
                box["rc"] = cli.main(argv=["-C", self.ws, "--session-id-file", sid_lim, "u1"], environment=self._env(), stdout_stream=out_l, stderr_stream=err_l)

        th = threading.Thread(target=_host_lim, daemon=True)
        th.start()
        self.assertTrue(_wait_for_file(ready_lim) and _wait_for_file(sid_lim))
        self.assertEqual(_run_cli_subprocess(["--steer", sid_lim, "s1"], env=self._env()).returncode, 0)
        self.assertEqual(_run_cli_subprocess(["--steer", sid_lim, "s2"], env=self._env()).returncode, 0)
        cp_3 = _run_cli_subprocess(["--steer", sid_lim, "s3_over_limit"], env=self._env())
        self.assertEqual(cp_3.returncode, 1)
        r3 = json.loads(cp_3.stdout.decode("utf-8"))
        self.assertFalse(r3["ok"])
        self.assertTrue(r3["retryable"])
        _touch(rel_lim)
        th.join(timeout=8.0)
        self.assertEqual(box.get("rc"), 0)

    # I28: Socket >1 MiB rejection, HANDSHAKING/STARTING retryable:true, abandoned client timeout never writes stdin
    def test_i28_socket_oversize_starting_retryable_and_abandoned(self) -> None:
        # (a) HANDSHAKING & STARTING return retryable:true without writing to stdin; >1 MiB rejected
        hs_ready = self._b("i28_hs_ready")
        hs_rel = self._b("i28_hs_rel")
        st_ready = self._b("i28_st_ready")
        st_rel = self._b("i28_st_rel")
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "I28_OK",
            "handshaking_ready_file": hs_ready,
            "hold_in_handshaking_barrier": hs_rel,
            "starting_ready_file": st_ready,
            "hold_in_starting_barrier": st_rel,
        })
        proc = _spawn_cli_subprocess(["-C", self.ws, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(hs_ready))
            active_dir = os.path.join(self.state, "active")
            socks = [f for f in os.listdir(active_dir) if f.endswith(".sock")]
            self.assertEqual(len(socks), 1)
            sock_path = os.path.join(active_dir, socks[0])

            # Connect during HANDSHAKING -> retryable: true
            raw_hs = _send_raw_socket(sock_path, (json.dumps({"action": "steer", "text": "early hs", "interrupt": False}) + "\n").encode("utf-8"))
            resp_hs = json.loads(raw_hs.decode("utf-8"))
            self.assertFalse(resp_hs["ok"])
            self.assertTrue(resp_hs["retryable"])

            # >1 MiB payload rejected
            oversize = b'{"action":"steer","text":"' + (b"A" * (1024 * 1024 + 128)) + b'"}\n'
            raw_big = _send_raw_socket(sock_path, oversize)
            resp_big = json.loads(raw_big.decode("utf-8"))
            self.assertFalse(resp_big["ok"])
            self.assertIn("1 MiB", resp_big["error"])

            _touch(hs_rel)
            self.assertTrue(_wait_for_file(st_ready))

            # Connect during STARTING -> retryable: true
            raw_st = _send_raw_socket(sock_path, (json.dumps({"action": "steer", "text": "early st", "interrupt": False}) + "\n").encode("utf-8"))
            resp_st = json.loads(raw_st.decode("utf-8"))
            self.assertFalse(resp_st["ok"])
            self.assertTrue(resp_st["retryable"])

            _touch(st_rel)
            out, err = proc.communicate(timeout=10.0)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            self.assertEqual(out.decode("utf-8"), "I28_OK\n")
            # Confirm neither early steer was written to stdin
            self.assertEqual(len(self.fake.user_frames(0)), 1)
        finally:
            _cleanup_proc(proc)

        # (b) Real concurrent thread race between handle_steer_socket timeout and main-loop admission
        for delay_ms in (0.0, 0.01, 0.03, 0.06):
            sig = core.SignalController()
            sid_r = str(uuid.uuid4())
            runner = core.ClaudeSessionRunner(
                ["/bin/true"], self.ws, {}, sid_r, "read-only", None, "u1",
                time.monotonic() + 30.0, sig, (), lambda _m: None,
            )
            runner.handshake_verified = runner.init_verified = runner.outcome.session_ready_published = True
            runner.state = core.STATE_RUNNING
            submitted: List[Any] = []
            runner.stdin_writer = mock.Mock()
            def _rec_submit(it: core.WriteItem, _sub=submitted) -> bool:
                _sub.append(it)
                if it.steer_req is not None and it.record is not None:
                    it.steer_req.reply({"ok": True, "session_id": sid_r, "message_uuid": it.record.wire_uuid, "mode": "soft_steer"})
                return True
            runner.stdin_writer.submit.side_effect = _rec_submit

            req = core.SteerRequest("r-race", "race text", False, time.monotonic() + 0.025)
            resp_box: Dict[str, Any] = {}

            def _client_worker(_req=req, _box=resp_box) -> None:
                _box["resp"] = runner.handle_steer_socket(_req)

            def _main_loop_worker(_d=delay_ms) -> None:
                ev = runner.event_q.get(timeout=2.0)
                if _d > 0:
                    time.sleep(_d)
                runner._handle_steer_request(ev[1])

            t_cli = threading.Thread(target=_client_worker, daemon=True)
            t_main = threading.Thread(target=_main_loop_worker, daemon=True)
            t_cli.start()
            t_main.start()
            t_cli.join(timeout=5.0)
            t_main.join(timeout=5.0)
            resp = resp_box["resp"]
            if resp.get("ok"):
                self.assertEqual(len(submitted), 1, "Admitted steer must submit exactly once")
            else:
                if resp.get("delivery_unknown") is False:
                    self.assertEqual(len(submitted), 0, "Pre-admission timeout must NEVER submit to StdinWriter")

    # I29: Cross-process --resume dual token accounting (incremental tokens vs cumulative session_tokens)
    def test_i29_cross_process_resume_dual_token_accounting(self) -> None:
        sid_f = os.path.join(self.root, "i29.sid")
        self.fake.set_queue([
            {
                "scenario": "basic",
                "reply": "TURN1",
                "num_turns": 1,
                "usage": {"input_tokens": 100, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 20, "output_tokens": 30},
                "modelUsage": {"claude-opus": {"inputTokens": 100, "cacheCreationInputTokens": 10, "cacheReadInputTokens": 20, "outputTokens": 30, "thinkingTokens": 0}},
                "total_cost_usd": 0.02,
            },
            {
                "scenario": "basic",
                "reply": "TURN2",
                "num_turns": 1,
                "usage": {"input_tokens": 50, "cache_creation_input_tokens": 5, "cache_read_input_tokens": 10, "output_tokens": 15},
                "modelUsage": {"claude-opus": {"inputTokens": 150, "cacheCreationInputTokens": 15, "cacheReadInputTokens": 30, "outputTokens": 45, "thinkingTokens": 0}},
                "total_cost_usd": 0.035,
            },
        ])
        cp1 = _run_cli_subprocess(["-C", self.ws, "--session-id-file", sid_f, "turn 1"], env=self._env())
        self.assertEqual(cp1.returncode, 0, cp1.stderr.decode("utf-8", "replace"))
        m1 = _parse_meta(cp1.stderr.decode("utf-8"))
        self.assertEqual(m1["tokens"]["total"], 160)
        self.assertEqual(m1["session_tokens"]["total"], 160)

        cp2 = _run_cli_subprocess(["--resume", sid_f, "turn 2"], env=self._env())
        self.assertEqual(cp2.returncode, 0, cp2.stderr.decode("utf-8", "replace"))
        m2 = _parse_meta(cp2.stderr.decode("utf-8"))
        # Turn 2 tokens = incremental (50+5+10+15 = 80), NOT double-counted!
        self.assertEqual(m2["tokens"]["total"], 80)
        # Turn 2 session_tokens = cumulative (150+15+30+45 = 240)
        self.assertEqual(m2["session_tokens"]["total"], 240)
        self.assertAlmostEqual(m2["cost_usd"], 0.035)

    # I30: P0-2 relative PATH/-C & implicit launcher fingerprint + P0-3 full outbound secret redaction
    def test_i30_relative_path_fingerprint_and_full_outbound_redaction(self) -> None:
        # (a) Relative PATH resolved in startup_cwd even when -C points to a different workspace with a decoy binary
        decoy_dir = os.path.join(self.ws, "fake-bin")
        os.makedirs(decoy_dir, exist_ok=True)
        decoy_bin = os.path.join(decoy_dir, "claude")
        with open(decoy_bin, "wb") as fh:
            fh.write(b"#!/bin/sh\necho DECOY_EXECUTED\nexit 99\n")
        os.chmod(decoy_bin, 0o755)
        self.fake.set_spec({"scenario": "basic", "reply": "FROM_STARTUP_CWD_BIN"})
        env_rel = self._env({"PATH": "./fake-bin:" + os.environ.get("PATH", "/usr/bin:/bin")})
        env_rel.pop("CLAUDE_BIN", None)
        cp_rel = _run_cli_subprocess(["-C", self.ws, "run rel"], env=env_rel, cwd=self.fake.root_dir)
        self.assertEqual(cp_rel.returncode, 0, cp_rel.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_rel.stdout.decode("utf-8"), "FROM_STARTUP_CWD_BIN\n")

        # (b) Profile omitting launcher records resolved CLAUDE_BIN in fingerprint -> changing CLAUDE_BIN rejects --resume
        pdir = os.path.join(self.config, "profiles")
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "implicit_bin.json"), "wb") as fh:
            fh.write(json.dumps({
                "required_env": ["IMP_SECRET"],
                "env": {
                    "ANTHROPIC_BASE_URL": "https://ep-imp.example.invalid",
                    "ANTHROPIC_AUTH_TOKEN": "${IMP_SECRET}",
                },
            }).encode("utf-8"))
        alt_fake = FakeClaudeFixture(os.path.join(self.root, "fake_alt"))
        alt_fake.set_spec({"scenario": "basic", "reply": "ALT_NEVER"})
        sid_imp = os.path.join(self.root, "i30_imp.sid")
        self.fake.set_spec({"scenario": "basic", "reply": "IMP_OK"})
        imp_val = "imp-secret-" + "val-999"
        cp_imp1 = _run_cli_subprocess(
            ["-C", self.ws, "--profile", "implicit_bin", "--session-id-file", sid_imp, "t1"],
            env=self._env({"IMP_SECRET": imp_val}),
        )
        self.assertEqual(cp_imp1.returncode, 0, cp_imp1.stderr.decode("utf-8", "replace"))
        cp_imp2 = _run_cli_subprocess(
            ["--resume", sid_imp, "--profile", "implicit_bin", "t2"],
            env=self._env({"IMP_SECRET": imp_val, "CLAUDE_BIN": alt_fake.bin_path}),
        )
        self.assertEqual(cp_imp2.returncode, 1)
        self.assertEqual(_parse_meta(cp_imp2.stderr.decode("utf-8"))["reason"], "profile_fingerprint_mismatch")

        # (c) P0-3: Full outbound redaction on interrupt rejection steer client, host stderr, full META (model/reason/error), and --list-models
        sec = "TOPSECRET-REDACT-778899"
        ready_s = self._b("i30_sec_ready")
        sid_s = os.path.join(self.root, "i30_sec.sid")
        self.fake.set_spec({
            "scenario": "hard_interrupt",
            "interrupt_mode": "reject_with_secret",
            "reject_error": "upstream rejected with " + sec,
            "resolved_model": "model-leak-" + sec,
            "ready_file": ready_s,
        })
        proc_s = _spawn_cli_subprocess(["-C", self.ws, "--profile", "implicit_bin", "--session-id-file", sid_s, "u1"], env=self._env({"IMP_SECRET": sec}))
        try:
            self.assertTrue(_wait_for_file(ready_s) and _wait_for_file(sid_s))
            cp_st = _run_cli_subprocess(["--steer", sid_s, "--interrupt", "pivot"], env=self._env({"IMP_SECRET": sec}))
            self.assertEqual(cp_st.returncode, 1)
            self.assertNotIn(sec, cp_st.stdout.decode("utf-8", "replace"))
            self.assertNotIn(sec, cp_st.stderr.decode("utf-8", "replace"))
            out_s, err_s = proc_s.communicate(timeout=10.0)
            self.assertEqual(proc_s.returncode, 1)
            self.assertNotIn(sec, out_s.decode("utf-8", "replace"))
            self.assertNotIn(sec, err_s.decode("utf-8", "replace"))
            meta_s = _parse_meta(err_s.decode("utf-8"))
            self.assertNotIn(sec, json.dumps(meta_s))
            # P0-2: Persisted sessions/<uuid>.json must also redact resolved_model!
            sid_val = core.read_file_utf8(sid_s).strip()
            sess_path = core.session_meta_path(self.state, sid_val)
            self.assertTrue(os.path.isfile(sess_path))
            sess_raw = core.read_file_utf8(sess_path)
            self.assertNotIn(sec, sess_raw)
            self.assertIn("[REDACTED]", json.loads(sess_raw)["resolved_model"])
        finally:
            _cleanup_proc(proc_s)

        # Upstream secret in result subtype is clamped to internal enum 'result_error' and sanitized
        self.fake.set_spec({
            "scenario": "basic",
            "result_subtype": "weird_" + sec,
            "result_is_error": True,
            "reply": "failed " + sec,
        })
        cp_sub = _run_cli_subprocess(["-C", self.ws, "--profile", "implicit_bin", "sub"], env=self._env({"IMP_SECRET": sec}))
        self.assertEqual(cp_sub.returncode, 1)
        err_sub = cp_sub.stderr.decode("utf-8")
        self.assertNotIn(sec, err_sub)
        self.assertEqual(_parse_meta(err_sub)["reason"], "result_error")

        # Dynamic --list-models redacts secrets in model names
        self.fake.set_spec({
            "scenario": "basic",
            "models": [{"value": "custom-model-" + sec, "supportedEffortLevels": ["medium"]}],
        })
        cp_lm = _run_cli_subprocess(["--list-models", "--profile", "implicit_bin"], env=self._env({"IMP_SECRET": sec}))
        self.assertEqual(cp_lm.returncode, 0, cp_lm.stderr.decode("utf-8", "replace"))
        self.assertNotIn(sec, cp_lm.stdout.decode("utf-8"))
        self.assertIn("[REDACTED]", cp_lm.stdout.decode("utf-8"))

    # I31: P1-1 pre-handshake result rejection + P1-2 strict SID/UUID attribution/num_turns==0 + P1-3 duplicate ACK/natural race
    def test_i31_handshake_gate_strict_attribution_and_interrupt_edge_cases(self) -> None:
        # (a) P1-1: empty + substantive result during HANDSHAKING -> protocol_error, no .sid/output committed
        sid_hs = os.path.join(self.root, "i31_hs.sid")
        out_hs = os.path.join(self.root, "i31_hs.txt")
        self.fake.set_spec({"send_empty_result_in_handshaking": True})
        cp_hs = _run_cli_subprocess(["-C", self.ws, "--session-id-file", sid_hs, "-o", out_hs, "hi"], env=self._env())
        self.assertEqual(cp_hs.returncode, 1)
        self.assertEqual(cp_hs.stdout.decode("utf-8"), "")
        self.assertFalse(os.path.exists(sid_hs))
        self.assertFalse(os.path.exists(out_hs))
        self.assertEqual(_parse_meta(cp_hs.stderr.decode("utf-8"))["reason"], "protocol_error")

        # (b) P1-2: root result missing session_id -> protocol_error
        self.fake.set_spec({"scenario": "basic", "reply": "NO_SID", "result_session_id": "__OMIT__"})
        cp_nosid = _run_cli_subprocess(["-C", self.ws, "hi"], env=self._env())
        self.assertEqual(cp_nosid.returncode, 1)
        self.assertEqual(_parse_meta(cp_nosid.stderr.decode("utf-8"))["reason"], "protocol_error")

        # (c) P1-2: root isReplay missing session_id -> protocol_error
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "OK",
            "pre_result_frames": [{"type": "user", "uuid": str(uuid.uuid4()), "isReplay": True, "parent_tool_use_id": None}],
        })
        cp_rep = _run_cli_subprocess(["-C", self.ws, "hi"], env=self._env())
        self.assertEqual(cp_rep.returncode, 1)
        self.assertEqual(_parse_meta(cp_rep.stderr.decode("utf-8"))["reason"], "protocol_error")

        # (d) P1-2: foreign UUID result does NOT settle u1 and does NOT overwrite valid candidate reply in CLOSING
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "GOOD_ANSWER",
            "post_result_frames": [{
                "type": "result", "subtype": "success", "is_error": False,
                "uuid": "res-foreign-1", "session_id": None, "parent_tool_use_id": None,
                "result": "HIJACKED_FOREIGN", "num_turns": 1, "user_message_uuids": [str(uuid.uuid4())],
            }],
        })
        # Also test foreign UUID with matching session_id in CLOSING via unit runner
        sig = core.SignalController()
        sid_u = str(uuid.uuid4())
        r = core.ClaudeSessionRunner(["/bin/true"], self.ws, {}, sid_u, "read-only", None, "u1", time.monotonic() + 30.0, sig, (), lambda _m: None)
        r.stdin_writer = mock.Mock()
        r.stdin_writer.submit.return_value = True
        r.handshake_verified = r.init_verified = r.outcome.session_ready_published = True
        r.state = core.STATE_RUNNING
        rec1 = core.MessageRecord("initial", str(uuid.uuid4()), "u1", "initial")
        r._send_user_record(rec1)
        # Foreign UUID while RUNNING -> does NOT settle rec1!
        r._handle_result_frame({"type": "result", "subtype": "success", "is_error": False, "uuid": "r-f1", "session_id": sid_u, "result": "FOREIGN_IN_RUNNING", "num_turns": 1, "user_message_uuids": [str(uuid.uuid4())]})
        self.assertEqual(r.state, core.STATE_RUNNING)
        self.assertIn(rec1.wire_uuid, r.unanswered_uuids)
        # Valid result for rec1 -> enters CLOSING with GOOD_MAIN
        r._handle_result_frame({"type": "result", "subtype": "success", "is_error": False, "uuid": "r-ok", "session_id": sid_u, "result": "GOOD_MAIN", "num_turns": 1, "user_message_uuids": [rec1.wire_uuid]})
        self.assertEqual(r.state, core.STATE_CLOSING)
        self.assertEqual(r.candidate_reply, "GOOD_MAIN")
        # Late foreign UUID in CLOSING -> MUST NOT overwrite GOOD_MAIN!
        r._handle_result_frame({"type": "result", "subtype": "success", "is_error": False, "uuid": "r-f2", "session_id": sid_u, "result": "OVERWRITE_ATTEMPT", "num_turns": 1, "user_message_uuids": [str(uuid.uuid4())]})
        self.assertEqual(r.candidate_reply, "GOOD_MAIN")

        # (e) P1-2: num_turns == 0 with NON-EMPTY placeholder text must NEVER be published
        self.fake.set_spec({"scenario": "basic", "reply": "NONEMPTY_ZERO_TURN_PLACEHOLDER", "num_turns": 0})
        cp_z = _run_cli_subprocess(["-C", self.ws, "zero turn"], env=self._env())
        self.assertEqual(cp_z.returncode, 1)
        self.assertEqual(cp_z.stdout.decode("utf-8"), "")
        self.assertEqual(_parse_meta(cp_z.stderr.decode("utf-8"))["reason"], "empty_reply")

        # (f) P1-2 + P1-3: late superseded old-turn result, duplicate interrupt ACK, and non-matching natural success during INTERRUPTING
        r2 = core.ClaudeSessionRunner(["/bin/true"], self.ws, {}, sid_u, "read-only", None, "u1", time.monotonic() + 30.0, sig, (), lambda _m: None, stderr_stream=_MemBytesStream())
        r2.stdin_writer = mock.Mock()
        r2.stdin_writer.submit.return_value = True
        r2.handshake_verified = r2.init_verified = r2.outcome.session_ready_published = True
        r2.state = core.STATE_RUNNING
        rec_u1 = core.MessageRecord("initial", str(uuid.uuid4()), "u1", "initial")
        rec_u2 = core.MessageRecord("soft", str(uuid.uuid4()), "u2", "soft_steer")
        r2._send_user_record(rec_u1)
        r2._send_user_record(rec_u2)
        sreq_int = core.SteerRequest("h1", "u3", True, time.monotonic() + 10.0)
        r2._handle_steer_request(sreq_int)
        assert r2.pending_interrupt is not None
        int_req_id = r2.pending_interrupt.req_id
        # First valid ACK preserves rec_u2
        r2._handle_control_response({"type": "control_response", "response": {"subtype": "success", "request_id": int_req_id, "response": {"still_queued": [rec_u2.wire_uuid]}, "error": None}})
        self.assertEqual(r2.pending_interrupt.preserved_queued_uuids, {rec_u2.wire_uuid})
        # Duplicate ACK with empty still_queued MUST NOT overwrite preserved_queued_uuids!
        r2._handle_control_response({"type": "control_response", "response": {"subtype": "success", "request_id": int_req_id, "response": {"still_queued": []}, "error": None}})
        self.assertEqual(r2.pending_interrupt.preserved_queued_uuids, {rec_u2.wire_uuid})
        # Natural result/success with foreign UUID does NOT set turn_settled!
        r2._handle_result_frame({"type": "result", "subtype": "success", "is_error": False, "uuid": "r-stray", "session_id": sid_u, "result": "STRAY", "num_turns": 1, "user_message_uuids": [str(uuid.uuid4())]})
        self.assertFalse(r2.pending_interrupt.turn_settled)
        # Matching aborted_tools settles interrupt -> transitions back to RUNNING, sends u3
        r2._handle_result_frame({"type": "result", "subtype": "error_during_execution", "is_error": True, "uuid": "r-ab", "session_id": sid_u, "result": "", "num_turns": 1, "terminal_reason": "aborted_tools", "user_message_uuids": [rec_u1.wire_uuid]})
        self.assertEqual(r2.state, core.STATE_RUNNING)
        # Late old result for superseded u1 must NOT close session or set candidate_reply!
        r2._handle_result_frame({"type": "result", "subtype": "success", "is_error": False, "uuid": "r-late-u1", "session_id": sid_u, "result": "LATE_OLD_U1", "num_turns": 1, "user_message_uuids": [rec_u1.wire_uuid]})
        self.assertEqual(r2.state, core.STATE_RUNNING)
        self.assertIsNone(r2.candidate_reply)

    # I32: P1-4 Hook 4 scenarios + P1-5 official --list-models conflict scan + P1-6 --yolo/--write sandbox handshake
    def test_i32_hooks_list_models_scan_and_sandbox_handshake(self) -> None:
        # (a1) Non-blocking UserPromptSubmit hook (exit_code=1, outcome=error) followed by valid result -> succeeds!
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "PASSED_NONBLOCKING_HOOK",
            "pre_result_frames": [{
                "type": "system", "subtype": "hook_response", "session_id": "__MATCH__",
                "parent_tool_use_id": None, "hook_event": "UserPromptSubmit",
                "outcome": "error", "exit_code": 1,
            }],
        })
        cp_h1 = _run_cli_subprocess(["-C", self.ws, "h1"], env=self._env())
        self.assertEqual(cp_h1.returncode, 0, cp_h1.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_h1.stdout.decode("utf-8"), "PASSED_NONBLOCKING_HOOK\n")

        # (a2) Blocking UserPromptSubmit hook (exit_code=2) -> rejected with prompt_rejected_by_hook
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "SHOULD_FAIL",
            "pre_result_frames": [{
                "type": "system", "subtype": "hook_response", "session_id": "__MATCH__",
                "parent_tool_use_id": None, "hook_event": "UserPromptSubmit",
                "outcome": "error", "exit_code": 2,
            }],
        })
        cp_h2 = _run_cli_subprocess(["-C", self.ws, "h2"], env=self._env())
        self.assertEqual(cp_h2.returncode, 1)
        self.assertEqual(_parse_meta(cp_h2.stderr.decode("utf-8"))["reason"], "prompt_rejected_by_hook")

        # (a3) Subagent hook_response (parent_tool_use_id != None, exit_code=2) -> ignored, root succeeds!
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "SUBAGENT_HOOK_IGNORED",
            "pre_result_frames": [{
                "type": "system", "subtype": "hook_response", "session_id": "__MATCH__",
                "parent_tool_use_id": "toolu_sub_9", "hook_event": "UserPromptSubmit",
                "outcome": "blocked", "exit_code": 2, "decision": "block",
            }],
        })
        cp_h3 = _run_cli_subprocess(["-C", self.ws, "h3"], env=self._env())
        self.assertEqual(cp_h3.returncode, 0, cp_h3.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_h3.stdout.decode("utf-8"), "SUBAGENT_HOOK_IGNORED\n")

        # (a4) Root hook_response with wrong session_id -> protocol_error
        self.fake.set_spec({
            "scenario": "basic",
            "reply": "WRONG_SID_HOOK",
            "pre_result_frames": [{
                "type": "system", "subtype": "hook_response", "session_id": str(uuid.uuid4()),
                "parent_tool_use_id": None, "hook_event": "UserPromptSubmit",
                "outcome": "success", "exit_code": 0,
            }],
        })
        cp_h4 = _run_cli_subprocess(["-C", self.ws, "h4"], env=self._env())
        self.assertEqual(cp_h4.returncode, 1)
        self.assertEqual(_parse_meta(cp_h4.stderr.decode("utf-8"))["reason"], "protocol_error")

        # (b) P1-5: Official dynamic --list-models scans settings conflicts, while static profile stays offline
        user_settings = os.path.join(self.config, "settings.json")
        with open(user_settings, "wb") as fh:
            fh.write(json.dumps({"env": {"CLAUDE_CODE_OAUTH_TOKEN": "bad-static-oauth-12345"}}).encode("utf-8"))
        self.fake.set_spec({"scenario": "basic"})
        cp_lm_bad = _run_cli_subprocess(["--list-models"], env=self._env())
        self.assertEqual(cp_lm_bad.returncode, 1)
        self.assertEqual(self.fake.calls(), [], "Official --list-models must fail before spawning claude on settings conflict")
        pdir = os.path.join(self.config, "profiles")
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "offline_m.json"), "wb") as fh:
            fh.write(json.dumps({"models": [{"slug": "off-1", "default": True}]}).encode("utf-8"))
        cp_lm_static = _run_cli_subprocess(["--list-models", "--profile", "offline_m"], env=self._env())
        self.assertEqual(cp_lm_static.returncode, 0)
        self.assertIn("off-1", cp_lm_static.stdout.decode("utf-8"))
        os.unlink(user_settings)

        # (c) P1-6: --yolo with sandbox_enabled=True rejected before first user; --write with explicit null rejected
        self.fake.set_spec({"init_response_override": {"payload": {"current_permission_mode": "bypassPermissions", "sandbox_enabled": True}}})
        cp_yolo = _run_cli_subprocess(["-C", self.ws, "--yolo", "run"], env=self._env())
        self.assertEqual(cp_yolo.returncode, 1)
        self.assertEqual(self.fake.user_frames(0), [])
        self.assertEqual(_parse_meta(cp_yolo.stderr.decode("utf-8"))["reason"], "sandbox_policy_conflict")

        self.fake.set_spec({"init_response_override": {"payload": {"current_permission_mode": "acceptEdits", "sandbox_enabled": None}}})
        cp_wnull = _run_cli_subprocess(["-C", self.ws, "--write", "run"], env=self._env())
        self.assertEqual(cp_wnull.returncode, 1)
        self.assertEqual(self.fake.user_frames(0), [])
        self.assertEqual(_parse_meta(cp_wnull.stderr.decode("utf-8"))["reason"], "protocol_error")

    # I33: P1-7 deadline/cancel across EOF wait, stdin, steer + P1-8 unconfirmed process group cleanup
    def test_i33_deadlines_stdin_steer_cancel_and_group_cleanup_failure(self) -> None:
        # (a) P1-7: Global deadline expiring after stdout EOF -> exit 124/timeout (NOT 1/process_exit_timeout)
        self.fake.set_spec({"scenario": "basic", "reply": "EOF_HANG", "hang_after_stdout_close": 4.0})
        cp_eof_to = _run_cli_subprocess(["-C", self.ws, "--timeout", "0.8", "eof to"], env=self._env(), timeout=12.0)
        self.assertEqual(cp_eof_to.returncode, 124, cp_eof_to.stderr.decode("utf-8", "replace"))
        self.assertEqual(_parse_meta(cp_eof_to.stderr.decode("utf-8"))["reason"], "timeout")

        # (b) P1-7: Non-TTY stdin pipe with no EOF respects --timeout (exit 124)
        r_pipe, w_pipe = os.pipe()
        proc_in = subprocess.Popen(
            [sys.executable, CLAUDE_RUN_SCRIPT, "-C", self.ws, "--timeout", "0.5"],
            env=self._env(),
            stdin=r_pipe,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        os.close(r_pipe)
        try:
            # Keep w_pipe open so child stdin never sees EOF!
            proc_in.wait(timeout=8.0)
            out_in = proc_in.stdout.read() if proc_in.stdout else b""
            err_in = proc_in.stderr.read() if proc_in.stderr else b""
            self.assertEqual(proc_in.returncode, 124, err_in.decode("utf-8", "replace"))
            self.assertEqual(_parse_meta(err_in.decode("utf-8"))["reason"], "timeout")
            self.assertEqual(out_in, b"")
        finally:
            with suppress(OSError):
                os.close(w_pipe)
            _cleanup_proc(proc_in)

        # (c) P1-7: --steer client interrupted by SIGTERM after transmitting while waiting for ACK -> exit 143 + delivery_unknown
        ready_st = self._b("i33_st_ready")
        sid_st = os.path.join(self.root, "i33_st.sid")
        self.fake.set_spec({"scenario": "hard_interrupt", "interrupt_mode": "hang_ack", "hang_seconds": 15.0, "ready_file": ready_st})
        proc_host = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_st, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_st) and _wait_for_file(sid_st))
            proc_cli = _spawn_cli_subprocess(["--steer", sid_st, "--interrupt", "--timeout", "10.0", "pivot"], env=self._env())
            try:
                # Wait until Fake actually received the interrupt frame (proving steer was transmitted!)
                deadline_rx = time.monotonic() + 5.0
                while time.monotonic() < deadline_rx:
                    if any(f.get("type") == "control_request" and (f.get("request") or {}).get("subtype") == "interrupt" for f in self.fake.rx_frames(0)):
                        break
                    time.sleep(0.02)
                proc_cli.send_signal(signal.SIGTERM)
                out_c, err_c = proc_cli.communicate(timeout=8.0)
                self.assertEqual(proc_cli.returncode, 143, err_c.decode("utf-8", "replace"))
                resp_c = json.loads(out_c.decode("utf-8").strip())
                self.assertFalse(resp_c["ok"])
                self.assertTrue(resp_c.get("delivery_unknown"))
            finally:
                _cleanup_proc(proc_cli)
        finally:
            _cleanup_proc(proc_host)

        # (d) P1-8: Unconfirmed process group cleanup upgrades success to process_group_cleanup_failed & forbids publish
        out_p8 = os.path.join(self.root, "i33_p8.txt")
        core.atomic_write_text(out_p8, "KEEP_P8\n")
        self.fake.set_spec({"scenario": "basic", "reply": "SHOULD_NOT_PUBLISH_P8"})
        out_s, err_s = _MemBytesStream(), _MemBytesStream()
        with mock.patch.object(core, "group_alive", return_value=True), mock.patch.object(core, "stop_process_group", return_value=(True, False)):
            rc_p8 = cli.main(argv=["-C", self.ws, "-o", out_p8, "p8"], environment=self._env(), stdout_stream=out_s, stderr_stream=err_s)
        self.assertEqual(rc_p8, 1)
        self.assertEqual(out_s.getvalue_text(), "")
        self.assertEqual(core.read_file_utf8(out_p8), "KEEP_P8\n")
        self.assertEqual(_parse_meta(err_s.getvalue_text())["reason"], "process_group_cleanup_failed")

    # I34: P1-10 ASCII locale Chinese profile launcher + P1-11 post-.sid inode alias check + P2-3 Fake omit stats
    def test_i34_ascii_locale_cjk_profile_post_sid_alias_and_omit_stats(self) -> None:
        # (a) P1-10: LC_ALL=C PYTHONUTF8=0 with UTF-8 profile JSON whose launcher path & args contain Chinese
        cjk_dir = os.path.join(self.root, core.utf8_text_to_fs("中文启动器目录"))
        os.makedirs(cjk_dir, exist_ok=True)
        cjk_launcher = os.path.join(cjk_dir, core.utf8_text_to_fs("启动脚本.sh"))
        wrapper = "#!/bin/sh\nexec %s \"$@\"\n" % self.fake.bin_path
        with open(cjk_launcher, "wb") as fh:
            fh.write(wrapper.encode("utf-8"))
        os.chmod(cjk_launcher, 0o755)
        pdir = os.path.join(self.config, "profiles")
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "cjk_prof.json"), "wb") as fh:
            fh.write(json.dumps({
                "launcher": [core.fs_to_utf8_text(cjk_launcher), "--x-label=中文参数"],
                "env": {"ANTHROPIC_BASE_URL": "https://ep-cjk.example.invalid", "CUSTOM_CJK": "中文环境值"},
            }, ensure_ascii=False).encode("utf-8"))
        c_env = self._env({"LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0"})
        sid_cjk = os.path.join(self.root, "i34_cjk.sid")
        self.fake.set_spec({"scenario": "basic", "reply": "CJK_PROF_OK"})
        cp_c1 = _run_cli_subprocess(["-C", self.ws, "--profile", "cjk_prof", "--session-id-file", sid_cjk, core.utf8_text_to_fs("你好")], env=c_env)
        self.assertEqual(cp_c1.returncode, 0, cp_c1.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_c1.stdout.decode("utf-8"), "CJK_PROF_OK\n")
        self.fake.set_spec({"scenario": "basic", "reply": "CJK_PROF_RESUMED"})
        cp_c2 = _run_cli_subprocess(["--resume", sid_cjk, "--profile", "cjk_prof", core.utf8_text_to_fs("继续")], env=c_env)
        self.assertEqual(cp_c2.returncode, 0, cp_c2.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_c2.stdout.decode("utf-8"), "CJK_PROF_RESUMED\n")

        # (b) P1-11: Post-.sid inode alias check in _finalize_and_publish blocks overwriting .sid
        sid_f = os.path.join(self.root, "i34_same.sid")
        out_f = os.path.join(self.root, "i34_diff.txt")
        self.fake.set_spec({"scenario": "basic", "reply": "MUST_NOT_CLOBBER_SID"})
        call_n = [0]
        orig_alias = core.paths_alias
        def _alias_after_precheck(a: str, b: str) -> bool:
            call_n[0] += 1
            if call_n[0] >= 3:
                return True
            return orig_alias(a, b)
        out_s, err_s = _MemBytesStream(), _MemBytesStream()
        with mock.patch.object(core, "paths_alias", side_effect=_alias_after_precheck):
            rc_al = cli.main(argv=["-C", self.ws, "--session-id-file", sid_f, "-o", out_f, "alias"], environment=self._env(), stdout_stream=out_s, stderr_stream=err_s)
        self.assertEqual(rc_al, 1)
        self.assertEqual(_parse_meta(err_s.getvalue_text())["reason"], "path_isolation_conflict")
        self.assertFalse(os.path.exists(out_f))

        # (c) P2-3: Fake distinguishes __OMIT__ vs explicit None on modelUsage/total_cost_usd
        self.fake.set_spec({"scenario": "basic", "reply": "OMIT_STATS", "modelUsage": "__OMIT__", "total_cost_usd": "__OMIT__"})
        cp_om = _run_cli_subprocess(["-C", self.ws, "omit stats"], env=self._env())
        self.assertEqual(cp_om.returncode, 0, cp_om.stderr.decode("utf-8", "replace"))
        m_om = _parse_meta(cp_om.stderr.decode("utf-8"))
        self.assertIsNone(m_om["session_tokens"])
        self.assertIsNone(m_om["cost_usd"])

    # I35: Final review P0-1, P0-2, P1-1, P1-2, P1-3, P1-4 anti-false-green regressions
    def test_i35_final_review_p0_p1_regressions(self) -> None:
        # ---- P0-1: Zero-write rollback under ENOSPC + restore_file_state error propagation + META broken pipe rollback & unlock ----
        sid_p01 = os.path.join(self.root, "p01.sid")
        out_p01 = os.path.join(self.root, "p01_out.txt")
        core.atomic_write_text(out_p01, "OLD_P01_SACRED\n")
        os.chmod(out_p01, 0o640)
        self.fake.set_spec({"scenario": "basic", "reply": "INIT_P01"})
        cp_init = _run_cli_subprocess(
            ["-C", self.ws, "-m", "sonnet", "-e", "low", "--session-id-file", sid_p01, "init p01"],
            env=self._env(),
        )
        self.assertEqual(cp_init.returncode, 0, cp_init.stderr.decode("utf-8", "replace"))
        sid_val = core.read_file_utf8(sid_p01).strip()

        # P0-1a: stdout broken pipe + target dirs reject new temp files (simulated ENOSPC during rollback!)
        self.fake.set_spec({"scenario": "basic", "reply": "NEW_P01_ENOSPC_ROLLBACK"})
        enospc_armed = [False]
        orig_mkstemp = tempfile.mkstemp

        def _mkstemp_enospc(*args: Any, **kwargs: Any) -> Tuple[int, str]:
            if enospc_armed[0]:
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_mkstemp(*args, **kwargs)

        class _ArmEnospcAndBreakStdout:
            def write(self, _data: Any) -> int:
                enospc_armed[0] = True
                raise BrokenPipeError(errno.EPIPE, "broken stdout pipe")
            def flush(self) -> None:
                pass

        err_enospc = _MemBytesStream()
        with mock.patch("tempfile.mkstemp", side_effect=_mkstemp_enospc):
            rc_enospc = cli.main(
                argv=["--resume", sid_p01, "--write", "--add-dir", self.extra_dir, "-o", out_p01, "upgrade enospc"],
                environment=self._env(),
                stdout_stream=_ArmEnospcAndBreakStdout(),
                stderr_stream=err_enospc,
            )
        self.assertEqual(rc_enospc, 1)
        self.assertEqual(core.read_file_utf8(out_p01), "OLD_P01_SACRED\n")
        self.assertEqual(stat.S_IMODE(os.lstat(out_p01).st_mode), 0o640)
        meta_after_enospc = core.load_session_meta(self.state, sid_val)
        assert meta_after_enospc is not None
        self.assertEqual(meta_after_enospc["sandbox"], "read-only")
        self.assertEqual(meta_after_enospc["add_dirs"], [])
        # No leftover .bak files in output dir or sessions dir
        for d in (self.root, os.path.join(self.state, "sessions")):
            self.assertFalse(any(".bak." in name for name in os.listdir(d)), "Leftover backup file in %s" % d)

        # P0-1b: restore_file_state MUST NOT swallow OSError when os.replace itself fails AND must preserve .bak
        fail_rb_target = os.path.join(self.root, "rb_err.txt")
        core.atomic_write_text(fail_rb_target, "ORIG_RB\n")
        bak_rb = core.backup_file_state(fail_rb_target)
        rb_bak_path = bak_rb["backup_path"]
        assert rb_bak_path is not None
        try:
            with mock.patch("os.replace", side_effect=OSError(errno.EIO, "injected rollback replace error")):
                with self.assertRaises(OSError):
                    core.restore_file_state(bak_rb)
            core.cleanup_file_backup(bak_rb)
            self.assertTrue(os.path.exists(rb_bak_path), "cleanup_file_backup must preserve .bak after failed restore")
            self.assertEqual(core.read_file_utf8(rb_bak_path), "ORIG_RB\n")
        finally:
            with suppress(OSError):
                os.unlink(rb_bak_path)

        # P0-1b2: Publish-entry rollback replace failure preserves .bak on disk with complete old bytes and reports path!
        self.fake.set_spec({"scenario": "basic", "reply": "NEW_P01_RB_FAIL"})
        out_p01_real = os.path.realpath(out_p01)
        out_p01_dir, out_p01_base = os.path.dirname(out_p01_real), os.path.basename(out_p01_real)
        orig_replace_rb = os.replace
        preserved_baks_before = {f for f in os.listdir(out_p01_dir) if f.startswith("." + out_p01_base + ".bak.")}

        def _fail_only_out_rollback_replace(src: str, dst: str) -> None:
            if os.path.realpath(dst) == out_p01_real and (".bak." in os.path.basename(src)):
                raise OSError(errno.EIO, "injected publish rollback replace failure")
            orig_replace_rb(src, dst)

        out_rbf, err_rbf = _MemBytesStream(), _MemBytesStream()
        with mock.patch("os.replace", side_effect=_fail_only_out_rollback_replace), \
             mock.patch.object(core, "write_stdout_utf8", side_effect=BrokenPipeError(errno.EPIPE, "broken stdout during publish")):
            rc_rbf = cli.main(
                argv=["--resume", sid_p01, "--write", "--add-dir", self.extra_dir, "-o", out_p01, "rb fail publish"],
                environment=self._env(),
                stdout_stream=out_rbf,
                stderr_stream=err_rbf,
            )
        self.assertEqual(rc_rbf, 1)
        err_rbf_text = err_rbf.getvalue_text()
        self.assertIn("backup preserved at", err_rbf_text)
        preserved_baks_after = {f for f in os.listdir(out_p01_dir) if f.startswith("." + out_p01_base + ".bak.")} - preserved_baks_before
        self.assertEqual(len(preserved_baks_after), 1, "Expected preserved .bak file after rollback replace failure")
        preserved_bak_full = os.path.join(out_p01_dir, next(iter(preserved_baks_after)))
        self.assertIn(os.path.basename(preserved_bak_full), err_rbf_text)
        self.assertEqual(core.read_file_utf8(preserved_bak_full), "OLD_P01_SACRED\n")
        # Restore out_p01 from preserved .bak for subsequent sub-checks
        os.replace(preserved_bak_full, out_p01_real)
        self.assertEqual(core.read_file_utf8(out_p01), "OLD_P01_SACRED\n")
        # Session meta rollback succeeded independently -> still read-only
        meta_after_rbf = core.load_session_meta(self.state, sid_val)
        assert meta_after_rbf is not None
        self.assertEqual(meta_after_rbf["sandbox"], "read-only")
        self.assertEqual(meta_after_rbf["add_dirs"], [])

        # P0-1c: Only final CLAUDE_RUN_META= write to stderr raises BrokenPipeError -> rollback + unlock + next bare --resume keeps old perms!
        self.fake.set_spec({"scenario": "basic", "reply": "NEW_P01_META_BROKEN"})

        class _BreakOnlyMetaStderr:
            def __init__(self) -> None:
                self.chunks: List[str] = []
            def write(self, data: Any) -> int:
                text = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else str(data)
                if core.META_PREFIX in text:
                    raise BrokenPipeError(errno.EPIPE, "broken stderr on META")
                self.chunks.append(text)
                return len(data)
            def flush(self) -> None:
                pass

        out_meta_bp = _MemBytesStream()
        err_meta_bp = _BreakOnlyMetaStderr()
        rc_meta_bp = cli.main(
            argv=["--resume", sid_p01, "--write", "--add-dir", self.extra_dir, "-o", out_p01, "upgrade meta fail"],
            environment=self._env(),
            stdout_stream=out_meta_bp,
            stderr_stream=err_meta_bp,
        )
        self.assertEqual(rc_meta_bp, 1)
        self.assertEqual(core.read_file_utf8(out_p01), "OLD_P01_SACRED\n")
        meta_after_bp = core.load_session_meta(self.state, sid_val)
        assert meta_after_bp is not None
        self.assertEqual(meta_after_bp["sandbox"], "read-only")
        self.assertEqual(meta_after_bp["add_dirs"], [])
        # Lock MUST have been released -> acquire_session_lock succeeds immediately
        probe_lock = core.acquire_session_lock(self.state, sid_val)
        core.release_session_lock(probe_lock)
        # Next bare --resume MUST succeed and inherit old read-only / sonnet / low / no add-dir!
        self.fake.set_spec({"scenario": "basic", "reply": "BARE_P01_OK"})
        cp_bare_p01 = _run_cli_subprocess(["--resume", sid_p01, "bare after failures"], env=self._env())
        self.assertEqual(cp_bare_p01.returncode, 0, cp_bare_p01.stderr.decode("utf-8", "replace"))
        call_b = self.fake.calls()[0]
        self.assertEqual(call_b["argv"][call_b["argv"].index("--permission-mode") + 1], "dontAsk")
        self.assertNotIn("--add-dir", call_b["argv"])

        # ---- P0-2: 3 remaining redaction edges (static --list-models, LC_ALL=C surrogateescape, StderrReader pre-clip & buffer boundary) ----
        # P0-2b: Static --list-models --profile redacts profile literal & currently-set ${VAR} secrets without requiring unset vars or launching CLI
        pdir = os.path.join(self.config, "profiles")
        os.makedirs(pdir, exist_ok=True)
        lit_sec = "LIT-STATIC-SECRET-991122"
        env_sec = "ENV-STATIC-SECRET-334455"
        with open(os.path.join(pdir, "static_sec.json"), "wb") as fh:
            fh.write(json.dumps({
                "required_env": ["UNSET_REQUIRED_FOR_RUN_ONLY"],
                "env": {
                    "ANTHROPIC_AUTH_TOKEN": lit_sec,
                    "EXTRA_API_KEY": "${PRESENT_REF_SECRET}",
                    "OPTIONAL_TOKEN": "${UNSET_OPTIONAL_SECRET}",
                },
                "models": [
                    {"slug": "model-a-" + lit_sec, "efforts": ["medium"], "default": True},
                    {"slug": "model-b-" + env_sec, "efforts": ["high"]},
                ],
            }).encode("utf-8"))
        self.fake.set_spec({"scenario": "basic"})
        cp_st_sec = _run_cli_subprocess(
            ["--list-models", "--profile", "static_sec"],
            env=self._env({"PRESENT_REF_SECRET": env_sec}),
        )
        self.assertEqual(cp_st_sec.returncode, 0, cp_st_sec.stderr.decode("utf-8", "replace"))
        self.assertEqual(self.fake.calls(), [], "Static --list-models must remain offline and not launch CLI")
        st_out = cp_st_sec.stdout.decode("utf-8")
        self.assertNotIn(lit_sec, st_out)
        self.assertNotIn(env_sec, st_out)
        self.assertIn("model-a-[REDACTED]", st_out)
        self.assertIn("model-b-[REDACTED]", st_out)

        # P0-2c: Non-ASCII secret under LC_ALL=C PYTHONUTF8=0 (synthetic surrogateescape unit + real subprocess)
        non_ascii_sec = "密码令牌-非ASCII-889900"
        surr_sec = non_ascii_sec.encode("utf-8").decode("ascii", errors="surrogateescape")
        collected_na = core.collect_secret_values(extra_secrets=[surr_sec])
        self.assertIn(non_ascii_sec, collected_na)
        self.assertEqual(core.sanitize("leaked=" + non_ascii_sec + " end", collected_na), "leaked=[REDACTED] end")

        with open(os.path.join(pdir, "nonascii_sec.json"), "wb") as fh:
            fh.write(json.dumps({
                "required_env": ["NA_SECRET"],
                "env": {
                    "ANTHROPIC_BASE_URL": "https://ep-na.example.invalid",
                    "ANTHROPIC_AUTH_TOKEN": "${NA_SECRET}",
                },
            }).encode("utf-8"))
        out_na = os.path.join(self.root, "p02_na_out.txt")
        self.fake.set_spec({"scenario": "basic", "reply": "REPLY_WITH_" + non_ascii_sec})
        c_env_na = self._env({
            "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0",
            "NA_SECRET": core.utf8_text_to_fs(non_ascii_sec),
        })
        cp_na = _run_cli_subprocess(
            ["-C", self.ws, "--profile", "nonascii_sec", "-o", out_na, "echo secret"],
            env=c_env_na,
        )
        self.assertEqual(cp_na.returncode, 0, cp_na.stderr.decode("utf-8", "replace"))
        self.assertNotIn(non_ascii_sec, cp_na.stdout.decode("utf-8"))
        self.assertIn("[REDACTED]", cp_na.stdout.decode("utf-8"))
        self.assertNotIn(non_ascii_sec, core.read_file_utf8(out_na))
        self.assertIn("[REDACTED]", core.read_file_utf8(out_na))

        # P0-2d: StderrReader redacts BEFORE 1500-char clip AND across 64KiB buffer boundary!
        cut_sec = "CUTPOINT-SECRET-XYZ-99887766"
        # Straddles the 1500-char tail cutoff: tail of 1500 chars would cut right inside cut_sec
        payload_1500 = ("A" * 500 + cut_sec + "B" * 1490 + "\n").encode("utf-8")
        er_1500 = core.StderrReader(io.BytesIO(payload_1500), secrets=[cut_sec])
        er_1500.join(timeout=2.0)
        sum_1500 = er_1500.diagnostic_summary(limit=1500)
        self.assertNotIn("99887766", sum_1500)
        self.assertNotIn("XYZ-99887766", sum_1500)
        self.assertNotIn(cut_sec, sum_1500)
        self.assertIn("[REDACTED]", sum_1500)

        # Straddles the 65536-byte read chunk / STDERR_RING_MAX_BYTES boundary without newlines!
        class _ChunkedStream:
            def __init__(self, chunks: List[bytes]) -> None:
                self._chunks = list(chunks)
            def read(self, _n: int = 65536) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

        half = len(cut_sec) // 2
        c1 = (b"X" * (core.STDERR_RING_MAX_BYTES - half + 10)) + cut_sec[:half].encode("utf-8")
        c2 = cut_sec[half:].encode("utf-8") + (b"Y" * 200)
        er_64k = core.StderrReader(_ChunkedStream([c1, c2]), secrets=[cut_sec])
        er_64k.join(timeout=2.0)
        sum_64k = er_64k.diagnostic_summary(limit=1500)
        self.assertNotIn(cut_sec[half:], sum_64k)
        self.assertNotIn(cut_sec, sum_64k)
        self.assertIn("[REDACTED]", sum_64k)

        # Synthetic registered sk-<long> straddling genuine 65,536-byte read boundaries (real io.BytesIO, no newlines)!
        sk_sec = "sk-synth-AABBCCDDEEFF001122334455-SUFFIXMARKER998877"
        sk_prefix = sk_sec[:22]
        sk_suffix = sk_sec[22:]
        for label_sk, raw_sk in (
            ("straddle_131072", b"X" * (2 * 65536 - len(sk_prefix)) + sk_sec.encode("utf-8") + b"Y" * 200),
            ("straddle_65536", b"A" * (65536 - len(sk_prefix)) + sk_sec.encode("utf-8") + b"B" * 200),
            ("straddle_raw_cut", b"M" * (2 * 65536 - 256 - len(sk_prefix)) + sk_sec.encode("utf-8") + b"N" * 400),
        ):
            er_sk = core.StderrReader(io.BytesIO(raw_sk), secrets=[sk_sec])
            er_sk.join(timeout=2.0)
            sum_sk = er_sk.diagnostic_summary(limit=1500)
            self.assertNotIn(sk_sec, sum_sk, label_sk)
            self.assertNotIn(sk_suffix, sum_sk, label_sk)
            self.assertNotIn("SUFFIXMARKER998877", sum_sk, label_sk)
            self.assertIn("[REDACTED]", sum_sk, label_sk)
        # Also verify explicit >64KiB chunk split directly on sk- prefix/suffix
        c1_sk = b"Q" * (core.STDERR_RING_MAX_BYTES + 10) + sk_prefix.encode("utf-8")
        c2_sk = sk_suffix.encode("utf-8") + b"R" * 180
        er_sk_c = core.StderrReader(_ChunkedStream([c1_sk, c2_sk]), secrets=[sk_sec])
        er_sk_c.join(timeout=2.0)
        sum_sk_c = er_sk_c.diagnostic_summary(limit=1500)
        self.assertNotIn(sk_sec, sum_sk_c)
        self.assertNotIn(sk_suffix, sum_sk_c)
        self.assertNotIn("SUFFIXMARKER998877", sum_sk_c)
        self.assertIn("[REDACTED]", sum_sk_c)

        # P0-2e: Unregistered ultra-long (>65,536B) generic tokens whose header precedes _find_safe_raw_cut window!
        # Compare StderrReader diagnostic_summary directly against whole-string core.sanitize() -> zero suffix leak.
        long_body_bearer = ("A" * 70000) + "BEARERTAIL998877"
        bearer_cases = (
            ("bearer_eof", "err: Authorization: Bearer " + long_body_bearer, "Bearer [REDACTED]", None),
            ("bearer_with_tail", "err: Authorization: Bearer " + long_body_bearer + " AFTER_BEARER_OK", "Bearer [REDACTED]", "AFTER_BEARER_OK"),
            ("bearer_multi_chunk_nl", "err: Bearer " + ("K" * 140000) + "BEARERTAIL998877\nNEXT_LINE_SAFE\n", "Bearer [REDACTED]", "NEXT_LINE_SAFE"),
            ("bearer_nested_sk", "err: Bearer sk-" + ("M" * 70000) + "+EXTRA/BEARERTAIL998877 AFTER_NESTED_OK", "Bearer [REDACTED]", "AFTER_NESTED_OK"),
        )
        for label_b, raw_str_b, expect_redacted, expect_tail in bearer_cases:
            whole_b = core.sanitize(raw_str_b)
            self.assertNotIn("BEARERTAIL998877", whole_b, label_b)
            self.assertIn(expect_redacted, whole_b, label_b)
            er_b = core.StderrReader(io.BytesIO(raw_str_b.encode("utf-8")), secrets=())
            er_b.join(timeout=2.0)
            sum_b = er_b.diagnostic_summary(limit=1500)
            self.assertNotIn("BEARERTAIL998877", sum_b, label_b)
            self.assertNotIn("AAAA", sum_b, label_b)
            self.assertNotIn("KKKK", sum_b, label_b)
            self.assertNotIn("MMMM", sum_b, label_b)
            self.assertNotIn("+EXTRA/", sum_b, label_b)
            self.assertIn(expect_redacted, sum_b, label_b)
            self.assertEqual(sum_b.count("[REDACTED]"), 1, "%s must not duplicate [REDACTED]: %r" % (label_b, sum_b))
            if expect_tail is not None:
                self.assertIn(expect_tail, sum_b, label_b)

        # Ultra-long unregistered sk-<70000 chars> straddling 65,536B cut
        long_sk_str = "warn: sk-" + ("B" * 70000) + "SKTAILMARKER776655=AFTER_SK_OK"
        whole_sk = core.sanitize(long_sk_str)
        self.assertEqual(whole_sk, "warn: sk-[REDACTED]=AFTER_SK_OK")
        er_long_sk = core.StderrReader(io.BytesIO(long_sk_str.encode("utf-8")), secrets=())
        er_long_sk.join(timeout=2.0)
        sum_long_sk = er_long_sk.diagnostic_summary(limit=1500)
        self.assertNotIn("SKTAILMARKER776655", sum_long_sk)
        self.assertNotIn("BBBB", sum_long_sk)
        self.assertIn("sk-[REDACTED]", sum_long_sk)
        self.assertIn("=AFTER_SK_OK", sum_long_sk)
        self.assertEqual(sum_long_sk.count("[REDACTED]"), 1)

        # Ultra-long unregistered token=<70000 chars> (unquoted & quoted) straddling 65,536B cut
        long_kv_unquoted = "ctx: token=" + ("C" * 70000) + "KVTAILMARKER554433,AFTER_KV_OK"
        whole_kv_u = core.sanitize(long_kv_unquoted)
        self.assertEqual(whole_kv_u, "ctx: token=[REDACTED],AFTER_KV_OK")
        er_kv_u = core.StderrReader(io.BytesIO(long_kv_unquoted.encode("utf-8")), secrets=())
        er_kv_u.join(timeout=2.0)
        sum_kv_u = er_kv_u.diagnostic_summary(limit=1500)
        self.assertNotIn("KVTAILMARKER554433", sum_kv_u)
        self.assertNotIn("CCCC", sum_kv_u)
        self.assertIn("token=[REDACTED]", sum_kv_u)
        self.assertIn(",AFTER_KV_OK", sum_kv_u)
        self.assertEqual(sum_kv_u.count("[REDACTED]"), 1)

        long_kv_quoted = 'ctx: token="' + ("D" * 70000) + ' QUOTEDTAIL332211" AFTER_QUOTED_OK'
        whole_kv_q = core.sanitize(long_kv_quoted)
        self.assertEqual(whole_kv_q, 'ctx: token="[REDACTED]" AFTER_QUOTED_OK')
        er_kv_q = core.StderrReader(io.BytesIO(long_kv_quoted.encode("utf-8")), secrets=())
        er_kv_q.join(timeout=2.0)
        sum_kv_q = er_kv_q.diagnostic_summary(limit=1500)
        self.assertNotIn("QUOTEDTAIL332211", sum_kv_q)
        self.assertNotIn("DDDD", sum_kv_q)
        self.assertIn('token="[REDACTED]"', sum_kv_q)
        self.assertIn("AFTER_QUOTED_OK", sum_kv_q)
        self.assertEqual(sum_kv_q.count("[REDACTED]"), 1)

        # Arbitrary-length registered secret (>65,536B) & space-containing registered secret after ultra-long Bearer
        huge_reg_sec = "HUGESECRET-" + ("E" * 70000) + "-HUGETAIL112233"
        raw_huge_sec = ("Z" * 100000 + huge_reg_sec + " AFTER_HUGE_OK").encode("utf-8")
        er_huge = core.StderrReader(io.BytesIO(raw_huge_sec), secrets=[huge_reg_sec])
        er_huge.join(timeout=2.0)
        sum_huge = er_huge.diagnostic_summary(limit=1500)
        self.assertNotIn("HUGETAIL112233", sum_huge)
        self.assertNotIn("EEEE", sum_huge)
        self.assertIn("[REDACTED]", sum_huge)
        self.assertIn("AFTER_HUGE_OK", sum_huge)

        spaced_sec = "alphaSPACED secretTAIL9876"
        raw_spaced = ("Bearer " + ("F" * 70000) + spaced_sec + " AFTER_SPACED_OK").encode("utf-8")
        er_spaced = core.StderrReader(io.BytesIO(raw_spaced), secrets=[spaced_sec])
        er_spaced.join(timeout=2.0)
        sum_spaced = er_spaced.diagnostic_summary(limit=1500)
        self.assertNotIn("secretTAIL9876", sum_spaced)
        self.assertNotIn("alphaSPACED", sum_spaced)
        self.assertNotIn("FFFF", sum_spaced)
        self.assertIn("Bearer [REDACTED]", sum_spaced)
        self.assertIn("AFTER_SPACED_OK", sum_spaced)

        # ---- P1-1: Cancellation recheck during publish + cancellable/deadline-bounded stdout write on full pipe ----
        # P1-1a: SIGTERM injected during os.replace of session metadata -> returns 143 and rolls back BOTH -o and session meta!
        self.fake.set_spec({"scenario": "basic", "reply": "CANCEL_DURING_REPLACE"})
        orig_replace = os.replace
        sess_real = os.path.realpath(core.session_meta_path(self.state, sid_val))

        def _sigterm_on_meta_replace(src: str, dst: str) -> None:
            orig_replace(src, dst)
            if os.path.realpath(dst) == sess_real:
                os.kill(os.getpid(), signal.SIGTERM)

        out_p11a, err_p11a = _MemBytesStream(), _MemBytesStream()
        with mock.patch("os.replace", side_effect=_sigterm_on_meta_replace):
            rc_p11a = cli.main(
                argv=["--resume", sid_p01, "--write", "--add-dir", self.extra_dir, "-o", out_p01, "sigterm replace"],
                environment=self._env(),
                stdout_stream=out_p11a,
                stderr_stream=err_p11a,
            )
        self.assertEqual(rc_p11a, 143)
        self.assertEqual(core.read_file_utf8(out_p01), "OLD_P01_SACRED\n")
        meta_after_p11a = core.load_session_meta(self.state, sid_val)
        assert meta_after_p11a is not None
        self.assertEqual(meta_after_p11a["sandbox"], "read-only")
        self.assertEqual(meta_after_p11a["add_dirs"], [])

        # P1-1b: Full stdout pipe with non-reading consumer aborts boundedly on deadline (124) AND rolls back!
        big_reply = "Z" * (1024 * 1024)  # 1 MiB > OS pipe buffer (16-64 KiB)
        self.fake.set_spec({"scenario": "basic", "reply": big_reply})
        r_full, w_full = os.pipe()
        proc_full = subprocess.Popen(
            [sys.executable, CLAUDE_RUN_SCRIPT, "--resume", sid_p01, "--write", "--add-dir", self.extra_dir, "-o", out_p01, "--timeout", "1.2", "full pipe timeout"],
            env=self._env(),
            stdin=subprocess.DEVNULL,
            stdout=w_full,
            stderr=subprocess.PIPE,
        )
        os.close(w_full)
        try:
            # Deliberately do NOT read r_full so stdout pipe fills and blocks!
            proc_full.wait(timeout=10.0)
            err_full = proc_full.stderr.read().decode("utf-8", "replace") if proc_full.stderr else ""
            self.assertEqual(proc_full.returncode, 124, err_full)
            self.assertEqual(core.read_file_utf8(out_p01), "OLD_P01_SACRED\n")
            meta_after_full = core.load_session_meta(self.state, sid_val)
            assert meta_after_full is not None
            self.assertEqual(meta_after_full["sandbox"], "read-only")
            self.assertEqual(meta_after_full["add_dirs"], [])
        finally:
            with suppress(OSError):
                os.close(r_full)
            _cleanup_proc(proc_full)

        # P1-1c: write_stdout_utf8 on full pipe wakes immediately on SIGTERM (exit 143 via CancelledSignal)
        r_sig, w_sig = os.pipe()
        w_fh = os.fdopen(w_sig, "wb", buffering=0)
        sig_w = core.SignalController()
        sig_w.install(raise_mode=False)
        try:
            def _send_sig() -> None:
                time.sleep(0.15)
                os.kill(os.getpid(), signal.SIGTERM)
            t_sig = threading.Thread(target=_send_sig, daemon=True)
            t_sig.start()
            t0_w = time.monotonic()
            with self.assertRaises(core.CancelledSignal) as ctx_w:
                core.write_stdout_utf8(big_reply, stream=w_fh, deadline=time.monotonic() + 10.0, signal_ctrl=sig_w)
            self.assertEqual(ctx_w.exception.signum, signal.SIGTERM)
            self.assertLess(time.monotonic() - t0_w, 2.0)
            t_sig.join(timeout=1.0)
        finally:
            sig_w.restore()
            with suppress(OSError):
                w_fh.close()
            with suppress(OSError):
                os.close(r_sig)

        # P1-1d: Full stderr pipe hits deadline on final CLAUDE_RUN_META -> exits 124 boundedly, NEVER emits status=ok,
        # rolls back both -o and session meta, does NOT emit duplicate META, and releases session lock!
        for drain_after_dl in (False, True):
            self.fake.set_spec({"scenario": "basic", "reply": "FULL_STDERR_META_REPLY"})
            r_ef, w_ef = os.pipe()
            w_ef_fh = os.fdopen(w_ef, "wb", buffering=0)
            out_ef = _MemBytesStream()
            orig_write_stdout = core.write_stdout_utf8
            filled_evt = threading.Event()
            rc_holder: List[int] = []

            def _fill_stderr_after_stdout(*a: Any, **kw: Any) -> None:
                orig_write_stdout(*a, **kw)
                os.set_blocking(w_ef_fh.fileno(), False)
                try:
                    while True:
                        os.write(w_ef_fh.fileno(), b"P" * 4096)
                except BlockingIOError:
                    pass
                finally:
                    os.set_blocking(w_ef_fh.fileno(), True)
                filled_evt.set()

            drained_chunks: List[bytes] = []

            def _drain_pipe_later() -> None:
                filled_evt.wait(timeout=5.0)
                rem_to_dl = (t0_ef + 1.15) - time.monotonic()
                if rem_to_dl > 0:
                    time.sleep(rem_to_dl)
                os.set_blocking(r_ef, False)
                t_end = time.monotonic() + 2.0
                while time.monotonic() < t_end:
                    try:
                        chunk = os.read(r_ef, 65536)
                        if not chunk:
                            break
                        drained_chunks.append(chunk)
                    except BlockingIOError:
                        time.sleep(0.02)

            drainer = threading.Thread(target=_drain_pipe_later, daemon=True) if drain_after_dl else None

            def _run_full_err() -> None:
                with mock.patch.object(core, "write_stdout_utf8", side_effect=_fill_stderr_after_stdout), \
                     mock.patch.object(core, "STDERR_FAIL_WRITE_TIMEOUT", 0.8):
                    rc_holder.append(cli.main(
                        argv=["--resume", sid_p01, "--write", "--add-dir", self.extra_dir, "-o", out_p01, "--timeout", "1.0", "full stderr meta"],
                        environment=self._env(),
                        stdout_stream=out_ef,
                        stderr_stream=w_ef_fh,
                    ))

            t_ef = threading.Thread(target=_run_full_err, daemon=True)
            t0_ef = time.monotonic()
            if drainer is not None:
                drainer.start()
            t_ef.start()
            t_ef.join(timeout=8.0)
            elapsed_ef = time.monotonic() - t0_ef
            try:
                self.assertFalse(t_ef.is_alive(), "Full stderr pipe must not block publish/unlock indefinitely")
                self.assertLess(elapsed_ef, 5.0)
                self.assertEqual(rc_holder, [124])
                # Lock MUST already be released even if stderr pipe was never drained!
                probe_ef_lock = core.acquire_session_lock(self.state, sid_val)
                core.release_session_lock(probe_ef_lock)
                # Both -o and session meta MUST have rolled back
                self.assertEqual(core.read_file_utf8(out_p01), "OLD_P01_SACRED\n")
                meta_after_ef = core.load_session_meta(self.state, sid_val)
                assert meta_after_ef is not None
                self.assertEqual(meta_after_ef["sandbox"], "read-only")
                self.assertEqual(meta_after_ef["add_dirs"], [])
            finally:
                with suppress(OSError):
                    w_ef_fh.close()
                if drainer is not None:
                    drainer.join(timeout=3.0)
                os.set_blocking(r_ef, False)
                while True:
                    try:
                        chunk = os.read(r_ef, 65536)
                        if not chunk:
                            break
                        drained_chunks.append(chunk)
                    except (BlockingIOError, OSError):
                        break
                with suppress(OSError):
                    os.close(r_ef)

            stderr_ef_text = b"".join(drained_chunks).decode("utf-8", "replace")
            meta_lines_ef = [ln for ln in stderr_ef_text.splitlines() if core.META_PREFIX in ln]
            self.assertLessEqual(len(meta_lines_ef), 1, "Must never emit duplicate CLAUDE_RUN_META: %r" % meta_lines_ef)
            for mline in meta_lines_ef:
                idx_m = mline.index(core.META_PREFIX) + len(core.META_PREFIX)
                parsed_m = json.loads(mline[idx_m:])
                self.assertNotEqual(parsed_m.get("status"), "ok", "Must NEVER emit status=ok when exiting 124")
                self.assertEqual(parsed_m.get("status"), "timeout")

        # ---- P1-2: Hard interrupt foreign UUID aborted_tools + current UUID upstream connection aborted ----
        for err_kind in ("aborted_tools_foreign_uuid", "upstream_conn_aborted_current_uuid"):
            ready_ab = self._b("p12_" + err_kind)
            sid_ab = os.path.join(self.root, "p12_%s.sid" % err_kind)
            self.fake.set_spec({
                "scenario": "hard_interrupt",
                "interrupt_mode": "real_error_during_interrupt",
                "real_error_kind": err_kind,
                "ready_file": ready_ab,
            })
            proc_ab = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_ab, "u1"], env=self._env())
            try:
                self.assertTrue(_wait_for_file(ready_ab) and _wait_for_file(sid_ab))
                cp_st_ab = _run_cli_subprocess(["--steer", sid_ab, "--interrupt", "pivot"], env=self._env())
                self.assertEqual(cp_st_ab.returncode, 0, cp_st_ab.stderr.decode("utf-8", "replace"))
                out_ab, err_ab = proc_ab.communicate(timeout=10.0)
                self.assertEqual(proc_ab.returncode, 1, err_ab.decode("utf-8", "replace"))
                self.assertEqual(out_ab, b"")
                # CRITICAL: Fake must receive ONLY initial u1 (0 new user frames!)
                self.assertEqual(len(self.fake.user_frames(0)), 1, "Expected 0 new user frames for %s" % err_kind)
            finally:
                _cleanup_proc(proc_ab)

        # Unit check: legacy exact user-interrupt phrase with matching UUID DOES match, while transport abort does NOT
        sig_u = core.SignalController()
        sid_u = str(uuid.uuid4())
        ru = core.ClaudeSessionRunner(["/bin/true"], self.ws, {}, sid_u, "read-only", None, "u1", time.monotonic() + 30.0, sig_u, (), lambda _m: None)
        u1_id = str(uuid.uuid4())
        pi_u = core.PendingInterrupt("int-1", core.MessageRecord("r1", str(uuid.uuid4()), "u2", "hard_interrupt"), core.SteerRequest("r1", "u2", True, time.monotonic() + 10.0), time.monotonic() + 10.0, {u1_id})
        self.assertFalse(ru._is_positive_abort_evidence({
            "subtype": "error_during_execution", "is_error": True,
            "user_message_uuids": [u1_id], "result": "upstream connection aborted by remote peer",
        }, pi_u))
        self.assertFalse(ru._is_positive_abort_evidence({
            "subtype": "error_during_execution", "is_error": True,
            "user_message_uuids": [u1_id], "result": "request was interrupted by a transport timeout",
        }, pi_u))
        self.assertFalse(ru._is_positive_abort_evidence({
            "subtype": "error_during_execution", "is_error": True,
            "user_message_uuids": [u1_id], "result": "", "errors": ["request was interrupted by a transport timeout"],
        }, pi_u))
        self.assertFalse(ru._is_positive_abort_evidence({
            "subtype": "error_during_execution", "is_error": True,
            "user_message_uuids": [u1_id], "result": "Request was interrupted by user", "errors": ["transport timeout"],
        }, pi_u))
        self.assertFalse(ru._is_positive_abort_evidence({
            "subtype": "error_during_execution", "is_error": True,
            "terminal_reason": "aborted_tools", "user_message_uuids": [str(uuid.uuid4())],
        }, pi_u))
        self.assertTrue(ru._is_positive_abort_evidence({
            "subtype": "error_during_execution", "is_error": True,
            "user_message_uuids": [u1_id], "result": "Request was interrupted by user.",
        }, pi_u))
        self.assertTrue(ru._is_positive_abort_evidence({
            "subtype": "error_during_execution", "is_error": True,
            "user_message_uuids": [u1_id], "result": "[Request interrupted by user]",
        }, pi_u))

        # End-to-end subprocess check: matching UUID + "request was interrupted by a transport timeout" MUST fail
        # with execution error AND send 0 new user frames to Fake!
        tt_wrapper = os.path.join(self.root, "fake_transport_timeout_wrap.py")
        with open(tt_wrapper, "w", encoding="utf-8") as fh:
            fh.write(
                "#!%s\n"
                "import subprocess, sys\n"
                "p = subprocess.Popen([%r] + sys.argv[1:], stdin=sys.stdin.buffer, stdout=subprocess.PIPE, stderr=sys.stderr.buffer)\n"
                "assert p.stdout is not None\n"
                "for line in iter(p.stdout.readline, b''):\n"
                "    sys.stdout.buffer.write(line.replace(b'upstream connection aborted by remote peer', b'request was interrupted by a transport timeout'))\n"
                "    sys.stdout.buffer.flush()\n"
                "sys.exit(p.wait())\n" % (sys.executable, self.fake.bin_path)
            )
        os.chmod(tt_wrapper, 0o755)
        with open(os.path.join(pdir, "tt_wrap.json"), "wb") as fh:
            fh.write(json.dumps({
                "launcher": tt_wrapper,
                "env": {"ANTHROPIC_BASE_URL": "https://ep-tt.example.invalid", "ANTHROPIC_AUTH_TOKEN": "tt-token-123456"},
            }).encode("utf-8"))
        ready_tt = self._b("p12_transport_timeout")
        sid_tt = os.path.join(self.root, "p12_transport_timeout.sid")
        self.fake.set_spec({
            "scenario": "hard_interrupt",
            "interrupt_mode": "real_error_during_interrupt",
            "real_error_kind": "upstream_conn_aborted_current_uuid",
            "ready_file": ready_tt,
        })
        proc_tt = _spawn_cli_subprocess(["-C", self.ws, "--profile", "tt_wrap", "--session-id-file", sid_tt, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_tt) and _wait_for_file(sid_tt))
            cp_st_tt = _run_cli_subprocess(["--steer", sid_tt, "--interrupt", "pivot"], env=self._env())
            self.assertEqual(cp_st_tt.returncode, 0, cp_st_tt.stderr.decode("utf-8", "replace"))
            out_tt, err_tt = proc_tt.communicate(timeout=10.0)
            err_tt_s = err_tt.decode("utf-8", "replace")
            self.assertEqual(proc_tt.returncode, 1, err_tt_s)
            self.assertEqual(out_tt, b"")
            self.assertIn("request was interrupted by a transport timeout", err_tt_s)
            self.assertEqual(len(self.fake.user_frames(0)), 1, "Expected 0 new user frames for transport timeout")
        finally:
            _cleanup_proc(proc_tt)

        # ---- P1-3: profile_fingerprint binds child's effective CLAUDE_CONFIG_DIR (while allowing key rotation) ----
        cfg_a = os.path.join(self.root, "eff_cfg_a")
        cfg_b = os.path.join(self.root, "eff_cfg_b")
        os.makedirs(cfg_a, exist_ok=True)
        os.makedirs(cfg_b, exist_ok=True)
        cfg_prof_path = os.path.join(pdir, "cfg_root_prof.json")
        with open(cfg_prof_path, "wb") as fh:
            fh.write(json.dumps({
                "launcher": self.fake.bin_path,
                "required_env": ["CFG_PROF_KEY"],
                "env": {
                    "ANTHROPIC_BASE_URL": "https://ep-cfg.example.invalid",
                    "ANTHROPIC_AUTH_TOKEN": "${CFG_PROF_KEY}",
                    "CLAUDE_CONFIG_DIR": cfg_a,
                },
            }).encode("utf-8"))
        sid_cfg = os.path.join(self.root, "p13_cfg.sid")
        self.fake.set_spec({"scenario": "basic", "reply": "CFG_A_T1"})
        cp_cfg1 = _run_cli_subprocess(
            ["-C", self.ws, "--profile", "cfg_root_prof", "--session-id-file", sid_cfg, "t1"],
            env=self._env({"CFG_PROF_KEY": "cfg-key-v1-111111"}),
        )
        self.assertEqual(cp_cfg1.returncode, 0, cp_cfg1.stderr.decode("utf-8", "replace"))
        self.assertEqual(os.path.realpath(self.fake.calls()[0]["env"]["CLAUDE_CONFIG_DIR"]), os.path.realpath(cfg_a))

        # Same effective config dir + rotated key -> allowed!
        self.fake.set_spec({"scenario": "basic", "reply": "CFG_A_T2_KEY_ROTATED"})
        cp_cfg2 = _run_cli_subprocess(
            ["--resume", sid_cfg, "--profile", "cfg_root_prof", "t2"],
            env=self._env({"CFG_PROF_KEY": "cfg-key-v2-222222"}),
        )
        self.assertEqual(cp_cfg2.returncode, 0, cp_cfg2.stderr.decode("utf-8", "replace"))

        # Change env.CLAUDE_CONFIG_DIR in same profile -> fingerprint changes -> rejected!
        with open(cfg_prof_path, "wb") as fh:
            fh.write(json.dumps({
                "launcher": self.fake.bin_path,
                "required_env": ["CFG_PROF_KEY"],
                "env": {
                    "ANTHROPIC_BASE_URL": "https://ep-cfg.example.invalid",
                    "ANTHROPIC_AUTH_TOKEN": "${CFG_PROF_KEY}",
                    "CLAUDE_CONFIG_DIR": cfg_b,
                },
            }).encode("utf-8"))
        self.fake.set_spec({"scenario": "basic", "reply": "CFG_B_SHOULD_FAIL"})
        cp_cfg3 = _run_cli_subprocess(
            ["--resume", sid_cfg, "--profile", "cfg_root_prof", "t3"],
            env=self._env({"CFG_PROF_KEY": "cfg-key-v2-222222"}),
        )
        self.assertEqual(cp_cfg3.returncode, 1)
        self.assertEqual(_parse_meta(cp_cfg3.stderr.decode("utf-8"))["reason"], "profile_fingerprint_mismatch")
        self.assertEqual(self.fake.calls(), [], "Must reject before spawning child on config root change")

        # ---- P1-4: Dynamic --list-models verifies stop_process_group (leader_reaped, group_clear) ----
        for bad_pair in ((True, False), (False, True)):
            self.fake.set_spec({"scenario": "basic"})
            out_lm, err_lm = _MemBytesStream(), _MemBytesStream()
            orig_stop = core.stop_process_group

            def _fake_bad_stop(proc: Any, pgid: Any = None, *args: Any, _pair: Tuple[bool, bool] = bad_pair, **kwargs: Any) -> Tuple[bool, bool]:
                orig_stop(proc, pgid, *args, **kwargs)
                return _pair

            with mock.patch.object(core, "stop_process_group", side_effect=_fake_bad_stop):
                rc_lm = cli.main(argv=["--list-models"], environment=self._env(), stdout_stream=out_lm, stderr_stream=err_lm)
            self.assertEqual(rc_lm, 1)
            self.assertEqual(out_lm.getvalue_text(), "")
            self.assertIn("process group cleanup", err_lm.getvalue_text().lower())

        # Earlier timeout (124) takes precedence over cleanup failure
        self.fake.set_spec({"hang_handshake": True})
        out_lm_to, err_lm_to = _MemBytesStream(), _MemBytesStream()
        orig_stop2 = core.stop_process_group

        def _fake_bad_stop_to(proc: Any, pgid: Any = None, *args: Any, **kwargs: Any) -> Tuple[bool, bool]:
            orig_stop2(proc, pgid, *args, **kwargs)
            return (False, False)

        with mock.patch.object(core, "stop_process_group", side_effect=_fake_bad_stop_to):
            rc_lm_to = cli.main(argv=["--list-models", "--timeout", "0.35"], environment=self._env(), stdout_stream=out_lm_to, stderr_stream=err_lm_to)
        self.assertEqual(rc_lm_to, 124)
        self.assertEqual(out_lm_to.getvalue_text(), "")

    # I36: Active --cancel terminates runner (143), reaps grandchild, preserves -o, allows first-turn --resume,
    # refuses escalating --resume persistence on cancel, and reports cleanup failure (exit 1)
    def test_i36_cancel_active_resume_preserve_output_and_no_escalation(self) -> None:
        # (a) Active run with grandchild + pre-existing -o -> --cancel succeeds (0), runner exits 143, -o preserved,
        #     META complete & redacted, grandchild reaped, and first-turn cancelled session can be resumed!
        ready_f = self._b("i36_ready")
        gc_pid_f = self._b("i36_gc.pid")
        sid_f = os.path.join(self.root, "i36.sid")
        out_f = os.path.join(self.root, "i36_out.txt")
        core.atomic_write_text(out_f, "SACRED_PREEXISTING_OUTPUT\n")

        self.fake.set_spec({
            "scenario": "basic",
            "ready_file": ready_f,
            "sleep_seconds": 30.0,
            "grandchild": {"pid_file": gc_pid_f, "ignore_sigterm": True, "sleep_seconds": 60.0},
        })
        proc = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_f, "-o", out_f, "long task"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_f) and _wait_for_file(gc_pid_f) and _wait_for_file(sid_f))
            sid = core.read_file_utf8(sid_f).strip()
            cp_c = _run_cli_subprocess(["--cancel", sid_f], env=self._env())
            self.assertEqual(cp_c.returncode, 0, cp_c.stderr.decode("utf-8", "replace"))
            c_json = json.loads(cp_c.stdout.decode("utf-8").strip())
            self.assertTrue(c_json["ok"])
            self.assertEqual(c_json["action"], "cancel")
            self.assertEqual(c_json["state"], "cancelling")
            self.assertEqual(c_json["session_id"], sid)
            self.assertIn("wait for runner process to exit", c_json.get("message", ""))
            self.assertNotIn(core.META_PREFIX, cp_c.stderr.decode("utf-8", "replace"))

            out, err = proc.communicate(timeout=12.0)
            err_s = err.decode("utf-8", "replace")
            self.assertEqual(proc.returncode, 143, err_s)
            self.assertEqual(out, b"")
            self.assertEqual(core.read_file_utf8(out_f), "SACRED_PREEXISTING_OUTPUT\n")
            self.assertTrue(_wait_for_pid_dead(int(core.read_file_utf8(gc_pid_f).strip())))
            self.assertFalse(os.path.exists(core.preferred_socket_path(self.state, sid)))
            self.assertFalse(os.path.exists(core.active_meta_path(self.state, sid)))
            meta = _parse_meta(err_s)
            self.assertIsNotNone(meta)
            assert meta is not None
            self.assertEqual(meta["status"], "cancelled")
            self.assertEqual(meta["reason"], "cancelled_by_request")
            self.assertTrue(meta["cleanup_complete"])
            self.assertEqual(meta["readonly_check"], "unchanged")
        finally:
            _cleanup_proc(proc)

        # (b) First-turn cancelled session can be resumed cleanly!
        self.fake.set_spec({"scenario": "basic", "reply": "RESUMED_AFTER_FIRST_CANCEL"})
        cp_res = _run_cli_subprocess(["--resume", sid_f, "-o", out_f, "continue after cancel"], env=self._env())
        self.assertEqual(cp_res.returncode, 0, cp_res.stderr.decode("utf-8", "replace"))
        self.assertEqual(cp_res.stdout.decode("utf-8"), "RESUMED_AFTER_FIRST_CANCEL\n")
        self.assertEqual(core.read_file_utf8(out_f), "RESUMED_AFTER_FIRST_CANCEL\n")

        # (c) Escalated --resume (--write + --add-dir) cancelled mid-run MUST NOT persist escalated sandbox/add_dirs
        ready_esc = self._b("i36_esc_ready")
        self.fake.set_spec({"scenario": "basic", "ready_file": ready_esc, "sleep_seconds": 30.0})
        proc_esc = _spawn_cli_subprocess(
            ["--resume", sid_f, "--write", "--add-dir", self.extra_dir, "-o", out_f, "escalated work"],
            env=self._env(),
        )
        try:
            self.assertTrue(_wait_for_file(ready_esc))
            cp_c2 = _run_cli_subprocess(["--cancel", sid], env=self._env())
            self.assertEqual(cp_c2.returncode, 0, cp_c2.stderr.decode("utf-8", "replace"))
            out_e, err_e = proc_esc.communicate(timeout=12.0)
            err_es = err_e.decode("utf-8", "replace")
            self.assertEqual(proc_esc.returncode, 143, err_es)
            self.assertEqual(out_e, b"")
            self.assertEqual(core.read_file_utf8(out_f), "RESUMED_AFTER_FIRST_CANCEL\n")
            meta_e = _parse_meta(err_es)
            self.assertIsNotNone(meta_e)
            assert meta_e is not None
            self.assertEqual(meta_e["status"], "cancelled")
            self.assertEqual(meta_e["reason"], "cancelled_by_request")
            self.assertTrue(meta_e["cleanup_complete"])
            self.assertEqual(meta_e["readonly_check"], "not_applicable")
            saved_after = core.load_session_meta(self.state, sid)
            assert saved_after is not None
            self.assertEqual(saved_after["sandbox"], "read-only")
            self.assertEqual(saved_after["add_dirs"], [])
        finally:
            _cleanup_proc(proc_esc)

        # (d) Unconfirmed process-group cleanup on --cancel -> runner exits 1 with cleanup_complete=False & process_group_cleanup_failed
        ready_cf = self._b("i36_cf_ready")
        sid_cf = os.path.join(self.root, "i36_cf.sid")
        out_cf = os.path.join(self.root, "i36_cf.txt")
        core.atomic_write_text(out_cf, "KEEP_CF_OUT\n")
        self.fake.set_spec({"scenario": "basic", "ready_file": ready_cf, "sleep_seconds": 30.0})
        orig_stop = core.stop_process_group

        def _fail_stop(proc_obj: Any, pgid: Any = None, *a: Any, **kw: Any) -> Tuple[bool, bool]:
            orig_stop(proc_obj, pgid, *a, **kw)
            return (True, False)

        out_s_cf, err_s_cf = _MemBytesStream(), _MemBytesStream()
        rc_box: List[int] = []

        def _run_host_cf() -> None:
            with mock.patch.object(core, "stop_process_group", side_effect=_fail_stop):
                rc_box.append(cli.main(
                    argv=["-C", self.ws, "--session-id-file", sid_cf, "-o", out_cf, "cf task"],
                    environment=self._env(), stdout_stream=out_s_cf, stderr_stream=err_s_cf,
                ))

        t_cf = threading.Thread(target=_run_host_cf, daemon=True)
        t_cf.start()
        try:
            self.assertTrue(_wait_for_file(ready_cf) and _wait_for_file(sid_cf))
            cp_c_cf = _run_cli_subprocess(["--cancel", sid_cf], env=self._env())
            self.assertEqual(cp_c_cf.returncode, 0, cp_c_cf.stderr.decode("utf-8", "replace"))
            t_cf.join(timeout=12.0)
            self.assertFalse(t_cf.is_alive())
            self.assertEqual(rc_box, [core.EXIT_ERROR])
            self.assertEqual(out_s_cf.getvalue_text(), "")
            self.assertEqual(core.read_file_utf8(out_cf), "KEEP_CF_OUT\n")
            meta_cf = _parse_meta(err_s_cf.getvalue_text())
            self.assertIsNotNone(meta_cf)
            assert meta_cf is not None
            self.assertEqual(meta_cf["status"], "cancelled")
            self.assertEqual(meta_cf["reason"], "process_group_cleanup_failed")
            self.assertFalse(meta_cf["cleanup_complete"])
            self.assertIn("cancelled_by_request", meta_cf.get("error") or "")
        finally:
            t_cf.join(timeout=5.0)

    # I37: Repeat --cancel is idempotent (already_cancelling) & --cancel is NOT blocked by hanging --steer
    def test_i37_cancel_repeat_idempotent_and_unblocked_by_hanging_steer(self) -> None:
        # (a) Duplicate --cancel while child ignores SIGTERM (gives ~3s window before SIGKILL) -> 2nd returns exit 0 + already_cancelling
        ready_dup = self._b("i37_dup_ready")
        sig_sent = self._b("i37_dup_sigterm")
        sid_dup = os.path.join(self.root, "i37_dup.sid")
        self.fake.set_spec({
            "scenario": "basic",
            "ready_file": ready_dup,
            "sleep_seconds": 30.0,
            "sigterm_sentinel": sig_sent,
            "exit_on_sigterm": False,
        })
        proc_dup = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_dup, "dup cancel"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_dup) and _wait_for_file(sid_dup))
            cp1 = _run_cli_subprocess(["--cancel", sid_dup], env=self._env())
            self.assertEqual(cp1.returncode, 0, cp1.stderr.decode("utf-8", "replace"))
            j1 = json.loads(cp1.stdout.decode("utf-8").strip())
            self.assertEqual(j1["state"], "cancelling")

            cp2 = _run_cli_subprocess(["--cancel", sid_dup], env=self._env())
            self.assertEqual(cp2.returncode, 0, cp2.stderr.decode("utf-8", "replace"))
            j2 = json.loads(cp2.stdout.decode("utf-8").strip())
            self.assertTrue(j2["ok"])
            self.assertEqual(j2["state"], "already_cancelling")

            _out, err = proc_dup.communicate(timeout=12.0)
            self.assertEqual(proc_dup.returncode, 143, err.decode("utf-8", "replace"))
            self.assertTrue(os.path.exists(sig_sent))
            meta_dup = _parse_meta(err.decode("utf-8", "replace"))
            assert meta_dup is not None
            self.assertEqual(meta_dup["status"], "cancelled")
            self.assertEqual(meta_dup["reason"], "cancelled_by_request")
            self.assertTrue(meta_dup["cleanup_complete"])
        finally:
            _cleanup_proc(proc_dup)

        # (b) Blocking --steer --interrupt (fake hangs interrupt ACK) -> --cancel fast-path succeeds immediately & unblocks steer
        ready_hang = self._b("i37_hang_ready")
        sid_hang = os.path.join(self.root, "i37_hang.sid")
        self.fake.set_spec({
            "scenario": "hard_interrupt",
            "interrupt_mode": "hang_ack",
            "hang_seconds": 30.0,
            "ready_file": ready_hang,
        })
        proc_host = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_hang, "u1"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_hang) and _wait_for_file(sid_hang))
            proc_steer = _spawn_cli_subprocess(["--steer", sid_hang, "--interrupt", "--timeout", "12.0", "blocked steer"], env=self._env())
            try:
                # Wait until fake received interrupt frame so we know steer is actively blocking in SteerServer worker
                dl_rx = time.monotonic() + 5.0
                while time.monotonic() < dl_rx:
                    if any(f.get("type") == "control_request" and (f.get("request") or {}).get("subtype") == "interrupt" for f in self.fake.rx_frames(0)):
                        break
                    time.sleep(0.02)
                self.assertIsNone(proc_steer.poll(), "Steer must still be blocking before --cancel")

                t0_cancel = time.monotonic()
                cp_cancel = _run_cli_subprocess(["--cancel", sid_hang], env=self._env(), timeout=5.0)
                cancel_elapsed = time.monotonic() - t0_cancel
                self.assertEqual(cp_cancel.returncode, 0, cp_cancel.stderr.decode("utf-8", "replace"))
                self.assertLess(cancel_elapsed, 2.0, "--cancel must not be blocked behind hanging steer")
                jc = json.loads(cp_cancel.stdout.decode("utf-8").strip())
                self.assertEqual(jc["state"], "cancelling")

                out_h, err_h = proc_host.communicate(timeout=10.0)
                self.assertEqual(proc_host.returncode, 143, err_h.decode("utf-8", "replace"))
                self.assertEqual(out_h, b"")
                meta_h = _parse_meta(err_h.decode("utf-8", "replace"))
                assert meta_h is not None
                self.assertEqual(meta_h["status"], "cancelled")
                self.assertEqual(meta_h["reason"], "cancelled_by_request")
                self.assertTrue(meta_h["cleanup_complete"])

                out_st, err_st = proc_steer.communicate(timeout=5.0)
                self.assertEqual(proc_steer.returncode, 1)
                st_resp = json.loads(out_st.decode("utf-8").strip())
                self.assertFalse(st_resp["ok"])
                self.assertIn("session cancelling", st_resp.get("error", ""))
            finally:
                _cleanup_proc(proc_steer)
        finally:
            _cleanup_proc(proc_host)

    # I38: Exit 3 for finished/nonexistent UUID/missing .sid, .sid short-wait success,
    # already_finishing preserves -o, and --cancel never blocks on open stdin pipe
    def test_i38_cancel_no_active_sid_wait_already_finishing_and_no_stdin_block(self) -> None:
        # (a) Non-existent UUID -> exit 3; open stdin pipe with no EOF does NOT block --cancel
        r_pipe, w_pipe = os.pipe()
        t0_pipe = time.monotonic()
        proc_c_pipe = subprocess.Popen(
            [sys.executable, CLAUDE_RUN_SCRIPT, "--cancel", str(uuid.uuid4())],
            cwd=self.ws, env=self._env(), stdin=r_pipe, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        os.close(r_pipe)
        try:
            out_p, err_p = proc_c_pipe.communicate(timeout=5.0)
            self.assertEqual(proc_c_pipe.returncode, core.EXIT_NO_ACTIVE, err_p.decode("utf-8", "replace"))
            self.assertLess(time.monotonic() - t0_pipe, 2.5)
            self.assertNotIn(core.META_PREFIX, err_p.decode("utf-8", "replace"))
        finally:
            with suppress(OSError):
                os.close(w_pipe)
            _cleanup_proc(proc_c_pipe)

        # (b) Finished session -> exit 3 (by both UUID and .sid file)
        sid_done = os.path.join(self.root, "i38_done.sid")
        self.fake.set_spec({"scenario": "basic", "reply": "DONE_ALREADY"})
        cp_done = _run_cli_subprocess(["-C", self.ws, "--session-id-file", sid_done, "quick"], env=self._env())
        self.assertEqual(cp_done.returncode, 0)
        done_uuid = core.read_file_utf8(sid_done).strip()
        for target in (done_uuid, sid_done):
            cp_c_done = _run_cli_subprocess(["--cancel", target], env=self._env())
            self.assertEqual(cp_c_done.returncode, core.EXIT_NO_ACTIVE, cp_c_done.stderr.decode("utf-8", "replace"))

        # (c) Missing .sid path that appears within the 3s short-wait window -> succeeds!
        ready_sw = self._b("i38_sw_ready")
        sid_sw = os.path.join(self.root, "i38_delayed.sid")
        self.fake.set_spec({"scenario": "basic", "ready_file": ready_sw, "sleep_seconds": 30.0})
        proc_sw = _spawn_cli_subprocess(["-C", self.ws, "delayed sid"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_sw))
            active_dir = os.path.join(self.state, "active")
            socks = [f for f in os.listdir(active_dir) if f.endswith(".sock")]
            self.assertEqual(len(socks), 1)
            real_sid = socks[0][:-len(".sock")]

            def _write_sid_later() -> None:
                time.sleep(0.25)
                core.atomic_write_text(sid_sw, real_sid + "\n")

            writer_th = threading.Thread(target=_write_sid_later, daemon=True)
            writer_th.start()
            cp_sw_c = _run_cli_subprocess(["--cancel", sid_sw], env=self._env(), timeout=8.0)
            writer_th.join(timeout=3.0)
            self.assertEqual(cp_sw_c.returncode, 0, cp_sw_c.stderr.decode("utf-8", "replace"))
            self.assertEqual(json.loads(cp_sw_c.stdout.decode("utf-8").strip())["state"], "cancelling")
            _o_sw, err_sw = proc_sw.communicate(timeout=10.0)
            self.assertEqual(proc_sw.returncode, 143, err_sw.decode("utf-8", "replace"))
        finally:
            _cleanup_proc(proc_sw)

        # (d) already_finishing: cancel arrives after runner transitioned to finishing (during post-snapshot) ->
        #     cancel returns exit 3 + state=="already_finishing", and runner still publishes -o & exits 0!
        sid_fin = os.path.join(self.root, "i38_fin.sid")
        out_fin = os.path.join(self.root, "i38_fin.txt")
        core.atomic_write_text(out_fin, "OLD_FIN\n")
        self.fake.set_spec({"scenario": "basic", "reply": "FINAL_PROTECTED_RESULT"})
        in_post_evt = threading.Event()
        release_post_evt = threading.Event()
        snap_calls = [0]
        orig_snap = core.snapshot_workspace

        def _pause_post_snap(*a: Any, **kw: Any) -> Dict[str, Dict[str, Tuple[Any, ...]]]:
            snap_calls[0] += 1
            if snap_calls[0] == 2:
                in_post_evt.set()
                release_post_evt.wait(timeout=8.0)
            return orig_snap(*a, **kw)

        out_s_fin, err_s_fin = _MemBytesStream(), _MemBytesStream()
        rc_fin: List[int] = []

        def _run_fin_host() -> None:
            with mock.patch.object(core, "snapshot_workspace", side_effect=_pause_post_snap):
                rc_fin.append(cli.main(
                    argv=["-C", self.ws, "--session-id-file", sid_fin, "-o", out_fin, "finish race"],
                    environment=self._env(), stdout_stream=out_s_fin, stderr_stream=err_s_fin,
                ))

        t_fin = threading.Thread(target=_run_fin_host, daemon=True)
        t_fin.start()
        try:
            self.assertTrue(in_post_evt.wait(timeout=8.0))
            cp_c_fin = _run_cli_subprocess(["--cancel", sid_fin], env=self._env(), timeout=5.0)
            release_post_evt.set()
            t_fin.join(timeout=8.0)
            self.assertEqual(cp_c_fin.returncode, core.EXIT_NO_ACTIVE, cp_c_fin.stderr.decode("utf-8", "replace"))
            j_fin = json.loads(cp_c_fin.stdout.decode("utf-8").strip())
            self.assertFalse(j_fin["ok"])
            self.assertEqual(j_fin["state"], "already_finishing")
            self.assertEqual(rc_fin, [core.EXIT_OK])
            self.assertEqual(out_s_fin.getvalue_text(), "FINAL_PROTECTED_RESULT\n")
            self.assertEqual(core.read_file_utf8(out_fin), "FINAL_PROTECTED_RESULT\n")
        finally:
            release_post_evt.set()
            t_fin.join(timeout=5.0)

    # I39: Read-only cancellation snapshot check (changed warns & keeps exit 143 without rollback; unverified warns & keeps 143)
    def test_i39_cancel_readonly_snapshot_changed_and_unverified(self) -> None:
        # (a) Read-only workspace mutated before --cancel -> stderr WARNING, META readonly_check=="changed",
        #     exit stays 143, mutation is NOT auto-rolled back
        target_file = os.path.join(self.ws, "guarded.txt")
        core.atomic_write_text(target_file, "INITIAL_GUARDED\n")
        ready_mut = self._b("i39_mut_ready")
        sid_mut = os.path.join(self.root, "i39_mut.sid")
        self.fake.set_spec({
            "scenario": "basic",
            "ready_file": ready_mut,
            "sleep_seconds": 30.0,
            "mutate_before_ready": True,
            "mutations": [{"action": "write", "path": target_file, "content": "MUTATED_BEFORE_CANCEL\n"}],
        })
        proc_mut = _spawn_cli_subprocess(["-C", self.ws, "--session-id-file", sid_mut, "ro mutate"], env=self._env())
        try:
            self.assertTrue(_wait_for_file(ready_mut) and _wait_for_file(sid_mut))
            cp_c = _run_cli_subprocess(["--cancel", sid_mut], env=self._env())
            self.assertEqual(cp_c.returncode, 0, cp_c.stderr.decode("utf-8", "replace"))
            out_m, err_m = proc_mut.communicate(timeout=12.0)
            err_ms = err_m.decode("utf-8", "replace")
            self.assertEqual(proc_mut.returncode, 143, err_ms)
            self.assertEqual(out_m, b"")
            self.assertIn("WARNING: read-only workspace was mutated before cancellation", err_ms)
            self.assertIn("guarded.txt", err_ms)
            # Not auto-rolled back
            self.assertEqual(core.read_file_utf8(target_file), "MUTATED_BEFORE_CANCEL\n")
            meta_m = _parse_meta(err_ms)
            self.assertIsNotNone(meta_m)
            assert meta_m is not None
            self.assertEqual(meta_m["status"], "cancelled")
            self.assertEqual(meta_m["reason"], "cancelled_by_request")
            self.assertTrue(meta_m["cleanup_complete"])
            self.assertEqual(meta_m["readonly_check"], "changed")
        finally:
            _cleanup_proc(proc_mut)

        # (b) Snapshot failure during cancel cleanup -> stderr WARNING, META readonly_check=="unverified", exit stays 143
        ready_uv = self._b("i39_uv_ready")
        sid_uv = os.path.join(self.root, "i39_uv.sid")
        self.fake.set_spec({"scenario": "basic", "ready_file": ready_uv, "sleep_seconds": 30.0})
        snap_n = [0]
        orig_snap = core.snapshot_workspace

        def _fail_second_snap(*a: Any, **kw: Any) -> Dict[str, Dict[str, Tuple[Any, ...]]]:
            snap_n[0] += 1
            if snap_n[0] == 2:
                raise core.ClaudeRunError("Simulated snapshot limit", reason="readonly_snapshot_incomplete")
            return orig_snap(*a, **kw)

        out_uv, err_uv = _MemBytesStream(), _MemBytesStream()
        rc_uv: List[int] = []

        def _run_uv_host() -> None:
            with mock.patch.object(core, "snapshot_workspace", side_effect=_fail_second_snap):
                rc_uv.append(cli.main(
                    argv=["-C", self.ws, "--session-id-file", sid_uv, "ro unverified"],
                    environment=self._env(), stdout_stream=out_uv, stderr_stream=err_uv,
                ))

        t_uv = threading.Thread(target=_run_uv_host, daemon=True)
        t_uv.start()
        try:
            self.assertTrue(_wait_for_file(ready_uv) and _wait_for_file(sid_uv))
            cp_c_uv = _run_cli_subprocess(["--cancel", sid_uv], env=self._env())
            self.assertEqual(cp_c_uv.returncode, 0, cp_c_uv.stderr.decode("utf-8", "replace"))
            t_uv.join(timeout=12.0)
            self.assertFalse(t_uv.is_alive())
            self.assertEqual(rc_uv, [143])
            err_uv_s = err_uv.getvalue_text()
            self.assertIn("WARNING: read-only workspace snapshot could not be verified after cancellation", err_uv_s)
            meta_uv = _parse_meta(err_uv_s)
            assert meta_uv is not None
            self.assertEqual(meta_uv["status"], "cancelled")
            self.assertEqual(meta_uv["reason"], "cancelled_by_request")
            self.assertTrue(meta_uv["cleanup_complete"])
            self.assertEqual(meta_uv["readonly_check"], "unverified")
        finally:
            t_uv.join(timeout=5.0)

    def test_i40_max_sandbox_and_allow_domain_validation_and_non_persistence(self) -> None:
        # (a) Unit checks for domain pattern validation & normalization
        self.assertEqual(
            core.normalize_allow_domains([
                "Registry.NPMJS.org",
                "*.GitHubUserContent.com:443",
                "registry.npmjs.org",
                "localhost:8080",
                "127.0.0.1:9000",
                "[::1]:443",
            ]),
            ["registry.npmjs.org", "*.githubusercontent.com:443", "localhost:8080", "127.0.0.1:9000", "[::1]:443"],
        )
        for bad in ("", " ", "*", "*.com", "*.", "foo.*.com", "https://pypi.org",
                    "pypi.org/simple", "pypi.org:0", "pypi.org:70000", "pypi.org:0443",
                    "no-dot", ".example.com", "example.com.", "*.1.2", "::1", "[::1%lo0]", "a b.com"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    core.validate_allow_domain(bad)

        # build_workspace_write_settings never mutates WORKSPACE_WRITE_SETTINGS
        orig_ww = json.dumps(core.WORKSPACE_WRITE_SETTINGS, sort_keys=True)
        cfg_net = core.build_workspace_write_settings(["pypi.org", "*.pythonhosted.org"])
        self.assertEqual(cfg_net["sandbox"]["network"]["allowedDomains"], ["pypi.org", "*.pythonhosted.org"])
        self.assertEqual(json.dumps(core.WORKSPACE_WRITE_SETTINGS, sort_keys=True), orig_ww)
        self.assertNotIn("network", core.build_workspace_write_settings()["sandbox"])

        # (b) CLI static exclusions (exit 2)
        for argv in (
            ["-C", self.ws, "--allow-domain", "pypi.org", "ro-disallowed"],
            ["-C", self.ws, "-s", "read-only", "--allow-domain", "pypi.org", "ro-disallowed"],
            ["-C", self.ws, "--yolo", "--allow-domain", "pypi.org", "yolo-disallowed"],
            ["-C", self.ws, "--write", "--allow-domain", "*", "bare-star"],
            ["-C", self.ws, "--write", "--allow-domain", "*.com", "broad-tld"],
            ["-C", self.ws, "--yolo", "--max-sandbox", "workspace-write", "exceeds"],
            ["-C", self.ws, "--write", "--max-sandbox", "read-only", "exceeds-ro"],
            ["--list-models", "--allow-domain", "pypi.org"],
            ["--list-models", "--max-sandbox", "workspace-write"],
        ):
            cp = _run_cli_subprocess(argv, env=self._env())
            self.assertEqual(cp.returncode, 2, (argv, cp.stderr.decode("utf-8", "replace")))
        # Non-UTF-8 bytes in --allow-domain must fail cleanly with exit 2 (not uncaught exception)
        bad_bytes_domain = os.fsdecode(b"pypi.org\xff")
        cp_bad_utf8 = _run_cli_subprocess(
            ["-C", self.ws, "--write", "--allow-domain", bad_bytes_domain, "bad-utf8"],
            env=self._env(),
        )
        self.assertEqual(cp_bad_utf8.returncode, 2, cp_bad_utf8.stderr.decode("utf-8", "replace"))
        self.assertNotIn(b"Traceback", cp_bad_utf8.stderr)

        # (c) --write + --allow-domain injects allowedDomains, does NOT persist to --resume,
        # and --resume --allow-domain works on saved workspace-write but fails on read-only
        sid_w = os.path.join(self.root, "i40_w.sid")
        self.fake.set_spec({"scenario": "basic", "version": "2.1.335", "sandbox_enabled": True})
        cp1 = _run_cli_subprocess(
            ["-C", self.ws, "--write", "--allow-domain", "registry.npmjs.org", "--allow-domain", "*.npmjs.org",
             "--session-id-file", sid_w, "install step"],
            env=self._env(),
        )
        self.assertEqual(cp1.returncode, 0, cp1.stderr.decode("utf-8", "replace"))
        meta1 = _parse_meta(cp1.stderr.decode("utf-8"))
        assert meta1 is not None
        self.assertEqual(meta1["allowed_domains"], ["registry.npmjs.org", "*.npmjs.org"])
        # Directly verify persisted session metadata file never stores allowed_domains
        persisted_path = core.session_meta_path(self.state, meta1["session_id"])
        with open(persisted_path, "r", encoding="utf-8") as fh:
            persisted_raw = fh.read()
        persisted_meta = json.loads(persisted_raw)
        self.assertNotIn("allowed_domains", persisted_meta)
        self.assertNotIn("registry.npmjs.org", persisted_raw)

        cp2 = _run_cli_subprocess(["--resume", sid_w, "offline follow-up"], env=self._env())
        self.assertEqual(cp2.returncode, 0, cp2.stderr.decode("utf-8", "replace"))
        meta2 = _parse_meta(cp2.stderr.decode("utf-8"))
        assert meta2 is not None
        self.assertEqual(meta2["allowed_domains"], [])

        cp3 = _run_cli_subprocess(["--resume", sid_w, "--allow-domain", "pypi.org", "second net"], env=self._env())
        self.assertEqual(cp3.returncode, 0, cp3.stderr.decode("utf-8", "replace"))

        calls = self.fake.calls()
        s1 = json.loads(calls[-3]["argv"][calls[-3]["argv"].index("--settings") + 1])["sandbox"]
        s2 = json.loads(calls[-2]["argv"][calls[-2]["argv"].index("--settings") + 1])["sandbox"]
        s3 = json.loads(calls[-1]["argv"][calls[-1]["argv"].index("--settings") + 1])["sandbox"]
        self.assertEqual(s1["network"]["allowedDomains"], ["registry.npmjs.org", "*.npmjs.org"])
        self.assertNotIn("network", s2)
        self.assertEqual(s3["network"]["allowedDomains"], ["pypi.org"])

        # Saved read-only session rejects --resume --allow-domain under lock
        sid_ro = os.path.join(self.root, "i40_ro.sid")
        cp_ro = _run_cli_subprocess(["-C", self.ws, "--session-id-file", sid_ro, "ro init"], env=self._env())
        self.assertEqual(cp_ro.returncode, 0, cp_ro.stderr.decode("utf-8", "replace"))
        cp_ro_net = _run_cli_subprocess(["--resume", sid_ro, "--allow-domain", "pypi.org", "bad"], env=self._env())
        self.assertEqual(cp_ro_net.returncode, 1)
        meta_rn = _parse_meta(cp_ro_net.stderr.decode("utf-8"))
        assert meta_rn is not None
        self.assertEqual(meta_rn["reason"], "network_requires_workspace_write")

        # (d) --max-sandbox blocks resuming a saved --yolo session under lock and omits --yolo hint on sandbox failure
        sid_y = os.path.join(self.root, "i40_yolo.sid")
        self.fake.set_spec({"scenario": "basic", "version": "2.1.335", "sandbox_enabled": False})
        cp_y = _run_cli_subprocess(["-C", self.ws, "--yolo", "--session-id-file", sid_y, "yolo init"], env=self._env())
        self.assertEqual(cp_y.returncode, 0, cp_y.stderr.decode("utf-8", "replace"))
        cp_y_blk = _run_cli_subprocess(["--resume", sid_y, "--max-sandbox", "workspace-write", "blocked"], env=self._env())
        self.assertEqual(cp_y_blk.returncode, 1)
        meta_yb = _parse_meta(cp_y_blk.stderr.decode("utf-8"))
        assert meta_yb is not None
        self.assertEqual(meta_yb["reason"], "sandbox_exceeds_limit")
        cp_y_dn = _run_cli_subprocess(["--resume", sid_y, "-s", "read-only", "--max-sandbox", "workspace-write", "ok"], env=self._env())
        self.assertEqual(cp_y_dn.returncode, 0, cp_y_dn.stderr.decode("utf-8", "replace"))

        self.fake.set_spec({"scenario": "basic", "version": "2.1.335", "init_response_override": {"payload": {"sandbox_enabled": False}}})
        cp_sb = _run_cli_subprocess(["-C", self.ws, "--write", "--max-sandbox", "workspace-write", "no sb"], env=self._env())
        self.assertEqual(cp_sb.returncode, 1)
        err_sb = cp_sb.stderr.decode("utf-8")
        self.assertIn("sandbox_required_unavailable", err_sb)
        self.assertNotIn("--yolo", err_sb)


if __name__ == "__main__":
    unittest.main()
