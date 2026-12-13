#!/usr/bin/env python3
"""Programmable high-fidelity Fake Claude bidirectional stream-json subprocess.

Used by Layer 2 integration tests in test_claude_run.py.
Strictly Python 3.8+ standard library only, UTF-8 binary-safe under LC_ALL=C.
"""

import base64
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple


DEFAULT_MODELS_2335 = [
    {"value": "default", "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
    {"value": "opus", "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
    {"value": "sonnet", "supportedEffortLevels": ["low", "medium", "high", "max"]},
    {"value": "haiku", "supportedEffortLevels": ["low", "medium", "high"]},
]
_DEFAULT_FIELD = object()


def _write_bytes_exact(fd: int, data: bytes, chunk_size: Optional[int] = None, delay: float = 0.0) -> None:
    if not data:
        return
    if chunk_size is None or chunk_size <= 0:
        view = memoryview(data)
        total = 0
        while total < len(data):
            n = os.write(fd, view[total:])
            if n <= 0:
                break
            total += n
        return
    offset = 0
    while offset < len(data):
        piece = data[offset:offset + chunk_size]
        n = os.write(fd, piece)
        if n <= 0:
            break
        offset += n
        if delay > 0 and offset < len(data):
            time.sleep(delay)


def _touch_file(path: Optional[str], content: str = "ready\n") -> None:
    if not path:
        return
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "wb") as fh:
        fh.write(content.encode("utf-8"))
        fh.flush()
    os.replace(tmp, path)


def _wait_file(path: Optional[str], timeout: float = 10.0) -> bool:
    if not path:
        return True
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if os.path.exists(path):
            return True
        time.sleep(0.015)
    return os.path.exists(path)


def _parse_cli_flags(argv: Sequence[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "permission_mode": "dontAsk",
        "session_id": None,
        "resume": None,
        "model": None,
        "effort": None,
        "settings": None,
        "max_turns": None,
        "add_dirs": [],
        "disallowed_tools": None,
    }
    i = 0
    while i < len(argv):
        tok = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if tok == "--permission-mode" and nxt is not None:
            out["permission_mode"] = nxt
            i += 2
            continue
        if tok == "--session-id" and nxt is not None:
            out["session_id"] = nxt
            i += 2
            continue
        if tok == "--resume" and nxt is not None:
            out["resume"] = nxt
            i += 2
            continue
        if tok == "--model" and nxt is not None:
            out["model"] = nxt
            i += 2
            continue
        if tok == "--effort" and nxt is not None:
            out["effort"] = nxt
            i += 2
            continue
        if tok == "--settings" and nxt is not None:
            try:
                out["settings"] = json.loads(nxt)
            except ValueError:
                out["settings"] = nxt
            i += 2
            continue
        if tok == "--max-turns" and nxt is not None:
            out["max_turns"] = nxt
            i += 2
            continue
        if tok == "--add-dir" and nxt is not None:
            out["add_dirs"].append(nxt)
            i += 2
            continue
        if tok == "--disallowedTools" and nxt is not None:
            out["disallowed_tools"] = nxt
            i += 2
            continue
        i += 1
    return out


class _FakeClaudeProcess:
    def __init__(self, base_dir: str, call_index: int, spec: Dict[str, Any], argv: Sequence[str]) -> None:
        self.base_dir = base_dir
        self.call_index = call_index
        self.spec = spec
        self.argv = list(argv)
        self.flags = _parse_cli_flags(argv)
        self.session_id = str(
            spec.get("force_session_id")
            or self.flags["session_id"]
            or self.flags["resume"]
            or str(uuid.uuid4())
        )
        self.protocol_version = str(spec.get("protocol_version") or "2.1.335")
        self.resolved_model = str(spec.get("resolved_model") or self.flags["model"] or "claude-opus-4-6[1m]")
        self.out_lock = threading.Lock()
        self.rx_path = os.path.join(base_dir, "rx-%d.jsonl" % call_index)
        self.rx_lock = threading.Lock()
        self.received_frames: List[Dict[str, Any]] = []
        self.user_frames: List[Dict[str, Any]] = []
        self.interrupt_frames: List[Dict[str, Any]] = []
        self.stdin_eof = threading.Event()
        self.user_event = threading.Event()
        self.interrupt_event = threading.Event()
        self.init_event = threading.Event()
        self.init_req_id: Optional[str] = None
        self.stop_reading_event = threading.Event()
        self.stdout_fd = sys.stdout.fileno()
        self.stderr_fd = sys.stderr.fileno()
        self.chunk_size = spec.get("chunk_utf8_bytes")
        self.chunk_delay = float(spec.get("chunk_utf8_delay", 0.0))

    def _log_rx(self, frame: Dict[str, Any]) -> None:
        with self.rx_lock:
            self.received_frames.append(frame)
            with open(self.rx_path, "ab") as fh:
                fh.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))

    def send_frame(self, frame: Dict[str, Any]) -> None:
        data = (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self.out_lock:
            _write_bytes_exact(self.stdout_fd, data, chunk_size=self.chunk_size, delay=self.chunk_delay)

    def send_raw_stdout(self, raw: bytes) -> None:
        with self.out_lock:
            _write_bytes_exact(self.stdout_fd, raw, chunk_size=self.chunk_size, delay=self.chunk_delay)

    def send_stderr_text(self, text: str) -> None:
        _write_bytes_exact(self.stderr_fd, text.encode("utf-8"))

    def send_stderr_raw(self, raw: bytes) -> None:
        _write_bytes_exact(self.stderr_fd, raw)

    def emit_stderr_configured(self) -> None:
        for line in self.spec.get("stderr_lines") or ():
            self.send_stderr_text(str(line) + "\n")
        b64 = self.spec.get("stderr_raw_bytes_b64")
        if b64:
            self.send_stderr_raw(base64.b64decode(b64))
        repeat_kb = int(self.spec.get("stderr_flood_kb") or 0)
        if repeat_kb > 0:
            block = (b"stderr-noise-\xff\xfe-invalid-utf8-" + (b"x" * 990) + b"\n")
            for _ in range(repeat_kb):
                self.send_stderr_raw(block)

    def spawn_grandchild_if_requested(self) -> None:
        gc = self.spec.get("grandchild")
        if not isinstance(gc, dict):
            return
        pid_file = str(gc["pid_file"])
        ignore_term = bool(gc.get("ignore_sigterm", False))
        hold_pipes = bool(gc.get("hold_pipes", False))
        sleep_sec = float(gc.get("sleep_seconds", 60.0))
        code = (
            "import os, signal, sys, time\n"
            "if sys.argv[2] == '1':\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "p = sys.argv[1]\n"
            "tmp = p + '.tmp'\n"
            "with open(tmp, 'wb') as fh:\n"
            "    fh.write(str(os.getpid()).encode('ascii'))\n"
            "os.replace(tmp, p)\n"
            "time.sleep(float(sys.argv[3]))\n"
        )
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": None if hold_pipes else subprocess.DEVNULL,
            "stderr": None if hold_pipes else subprocess.DEVNULL,
        }
        subprocess.Popen(
            [sys.executable, "-c", code, pid_file, "1" if ignore_term else "0", str(sleep_sec)],
            **kwargs
        )
        _wait_file(pid_file, timeout=5.0)

    def build_init_control_response(self, req_id: str) -> Dict[str, Any]:
        ov = self.spec.get("init_response_override")
        if isinstance(ov, dict) and ov.get("raw_frame"):
            frame = dict(ov["raw_frame"])
            if "request_id" in frame and frame["request_id"] == "__MATCH__":
                frame["request_id"] = req_id
            if isinstance(frame.get("response"), dict) and frame["response"].get("request_id") == "__MATCH__":
                frame["response"] = dict(frame["response"])
                frame["response"]["request_id"] = req_id
            return frame

        settings = self.flags["settings"] if isinstance(self.flags["settings"], dict) else {}
        sb_cfg = settings.get("sandbox") if isinstance(settings.get("sandbox"), dict) else {}
        sb_enabled = bool(sb_cfg.get("enabled"))
        payload: Dict[str, Any] = {
            "current_permission_mode": self.flags["permission_mode"],
            "fast_mode_state": "off",
            "account": {"apiProvider": "firstParty", "tokenSource": "none"},
            "models": self.spec.get("models") if "models" in self.spec else DEFAULT_MODELS_2335,
        }
        if self.protocol_version != "2.1.330":
            payload["sandbox_enabled"] = sb_enabled
            payload["capabilities"] = {"mcp_call_soft_error_result_v1": True}
        if isinstance(ov, dict):
            if "payload" in ov and isinstance(ov["payload"], dict):
                for k, v in ov["payload"].items():
                    if v == "__DELETE__":
                        payload.pop(k, None)
                    else:
                        payload[k] = v
            subtype = str(ov.get("subtype") or "success")
            err = ov.get("error")
            resp_obj: Dict[str, Any] = {
                "subtype": subtype,
                "request_id": req_id if ov.get("request_id") is None else ov["request_id"],
                "response": payload if subtype == "success" else ov.get("error_response"),
                "error": err,
            }
            if ov.get("startup_failure_reason"):
                resp_obj["startup_failure_reason"] = ov["startup_failure_reason"]
            return {"type": "control_response", "response": resp_obj}
        return {
            "type": "control_response",
            "response": {"subtype": "success", "request_id": req_id, "response": payload, "error": None},
        }

    def send_system_init(self) -> None:
        ov = self.spec.get("system_init_override")
        frame: Dict[str, Any] = {
            "type": "system",
            "subtype": "init",
            "session_id": self.session_id,
            "model": self.resolved_model,
            "tools": ["Read", "Bash"],
        }
        if isinstance(ov, dict):
            for k, v in ov.items():
                if v == "__DELETE__":
                    frame.pop(k, None)
                else:
                    frame[k] = v
        self.send_frame(frame)

    def send_replay(self, user_frame: Dict[str, Any]) -> None:
        self.send_frame({
            "type": "user",
            "uuid": user_frame.get("uuid"),
            "isReplay": True,
            "session_id": self.session_id,
            "parent_tool_use_id": None,
            "message": user_frame.get("message") or {"role": "user", "content": ""},
        })

    def make_result_frame(
        self,
        text: str,
        user_uuids: Optional[Sequence[str]] = None,
        subtype: str = "success",
        is_error: bool = False,
        num_turns: int = 1,
        usage: Optional[Dict[str, Any]] = None,
        model_usage: Any = _DEFAULT_FIELD,
        total_cost_usd: Any = 0.0123,
        result_uuid: Optional[str] = None,
        session_id: Any = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        frame: Dict[str, Any] = {
            "type": "result",
            "subtype": subtype,
            "is_error": is_error,
            "uuid": result_uuid or ("res-" + str(uuid.uuid4())),
            "parent_tool_use_id": None,
            "result": text,
            "num_turns": num_turns,
            "usage": usage if usage is not None else {
                "input_tokens": 100,
                "cache_creation_input_tokens": 10,
                "cache_read_input_tokens": 20,
                "output_tokens": 30,
            },
        }
        if session_id != "__OMIT__":
            frame["session_id"] = self.session_id if session_id is None else session_id
        if total_cost_usd != "__OMIT__":
            frame["total_cost_usd"] = total_cost_usd
        if model_usage == "__OMIT__":
            pass
        elif model_usage is _DEFAULT_FIELD:
            canonical = self.resolved_model.replace("[1m]", "")
            frame["modelUsage"] = {
                canonical: {
                    "canonicalModel": canonical,
                    "inputTokens": 100,
                    "cacheCreationInputTokens": 10,
                    "cacheReadInputTokens": 20,
                    "outputTokens": 30,
                    "thinkingTokens": 0,
                }
            }
        else:
            frame["modelUsage"] = model_usage
        if user_uuids is not None:
            frame["user_message_uuids"] = list(user_uuids)
        if extra:
            frame.update(extra)
        return frame

    def start_stdin_reader(self) -> threading.Thread:
        def _wait_prefix_and_stop(stdin_fd: int, buf: bytes) -> None:
            need = int(self.spec.get("stop_reading_after_prefix_bytes") or 0)
            got = len(buf)
            while got < need:
                try:
                    c = os.read(stdin_fd, max(1, need - got))
                except OSError:
                    break
                if not c:
                    self.stdin_eof.set()
                    break
                got += len(c)
            if self.spec.get("prefix_received_file"):
                _touch_file(self.spec.get("prefix_received_file"), "prefix-%d\n" % got)
            self.stop_reading_event.set()

        def _reader() -> None:
            stdin_fd = sys.stdin.fileno()
            buf = b""
            read_sz = 16 if self.spec.get("stop_reading_after_prefix_bytes") else 65536
            while not self.stop_reading_event.is_set():
                try:
                    chunk = os.read(stdin_fd, read_sz)
                except OSError:
                    break
                if not chunk:
                    self.stdin_eof.set()
                    break
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    if not raw_line.strip():
                        continue
                    try:
                        obj = json.loads(raw_line.decode("utf-8"))
                    except Exception:
                        continue
                    self._log_rx(obj)
                    ftype = obj.get("type")
                    if ftype == "control_request":
                        req = obj.get("request") if isinstance(obj.get("request"), dict) else {}
                        sub = req.get("subtype")
                        if sub == "initialize":
                            self.init_req_id = obj.get("request_id")
                            self.init_event.set()
                            if self.spec.get("stop_reading_after_init"):
                                _wait_prefix_and_stop(stdin_fd, buf)
                                return
                        elif sub == "interrupt":
                            self.interrupt_frames.append(obj)
                            self.interrupt_event.set()
                    elif ftype == "user":
                        self.user_frames.append(obj)
                        self.user_event.set()
                        if self.spec.get("stop_reading_after_first_user") and len(self.user_frames) >= 1:
                            _wait_prefix_and_stop(stdin_fd, buf)
                            return
                        if self.spec.get("auto_command_lifecycle") and len(self.user_frames) >= 2:
                            self.send_frame({
                                "type": "command_lifecycle",
                                "command_uuid": obj.get("uuid"),
                                "state": "queued",
                                "session_id": self.session_id,
                            })

        th = threading.Thread(target=_reader, daemon=True)
        th.start()
        return th

    def wait_user_count(self, count: int, timeout: float = 10.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if len(self.user_frames) >= count:
                return True
            if self.stdin_eof.is_set():
                return len(self.user_frames) >= count
            self.user_event.wait(timeout=0.02)
            self.user_event.clear()
        return len(self.user_frames) >= count

    def wait_interrupt_count(self, count: int, timeout: float = 10.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if len(self.interrupt_frames) >= count:
                return True
            if self.stdin_eof.is_set():
                return len(self.interrupt_frames) >= count
            self.interrupt_event.wait(timeout=0.02)
            self.interrupt_event.clear()
        return len(self.interrupt_frames) >= count

    def apply_workspace_mutations(self) -> None:
        muts = self.spec.get("mutations") or ()
        for m in muts:
            act = m.get("action")
            path = m.get("path")
            if act == "write":
                with open(path, "wb") as fh:
                    fh.write(str(m.get("content", "mutated")).encode("utf-8"))
            elif act == "chmod":
                os.chmod(path, int(m["mode"]))
            elif act == "unlink":
                if os.path.lexists(path):
                    os.unlink(path)

    def _emit_post_result_injection(self) -> None:
        raw_b64 = self.spec.get("post_result_raw_stdout_b64")
        if raw_b64:
            self.send_raw_stdout(base64.b64decode(raw_b64))
        for frame in self.spec.get("post_result_frames") or ():
            self.send_frame(frame)

    def run(self) -> int:
        # Install SIGTERM sentinel handler if requested (proves no SIG_BLOCK inherited)
        sigterm_sentinel = self.spec.get("sigterm_sentinel")
        if sigterm_sentinel:
            exit_on_term = bool(self.spec.get("exit_on_sigterm", True))

            def _on_sigterm(_signum: int, _frame: Any) -> None:
                _touch_file(sigterm_sentinel, "sigterm-received\n")
                if exit_on_term:
                    os._exit(143)

            signal.signal(signal.SIGTERM, _on_sigterm)

        self.spawn_grandchild_if_requested()
        self.emit_stderr_configured()

        if self.spec.get("early_exit"):
            for frame in self.spec.get("early_stdout_frames") or ():
                self.send_frame(frame)
            if self.spec.get("early_sleep"):
                time.sleep(float(self.spec["early_sleep"]))
            return int(self.spec.get("exit_code", 1))

        self.start_stdin_reader()

        if not self.init_event.wait(timeout=10.0):
            return int(self.spec.get("exit_code", 1))

        if self.spec.get("hold_in_handshaking_barrier"):
            _touch_file(self.spec.get("handshaking_ready_file"), "handshaking\n")
            _wait_file(self.spec["hold_in_handshaking_barrier"], timeout=10.0)

        if self.spec.get("send_empty_result_in_handshaking"):
            self.send_frame(self.make_result_frame("", user_uuids=[], num_turns=0))
            self.send_frame(self.make_result_frame("SPOOFED_BEFORE_HANDSHAKE", user_uuids=[], num_turns=1))
            return 0

        if self.spec.get("hang_handshake"):
            _touch_file(self.spec.get("ready_file"), "hanging-handshake\n")
            time.sleep(float(self.spec.get("hang_seconds", 30.0)))
            return 0

        assert self.init_req_id is not None
        self.send_frame(self.build_init_control_response(self.init_req_id))

        if self.spec.get("stop_reading_after_init"):
            _touch_file(self.spec.get("ready_file"), "stopped-after-init\n")
            time.sleep(float(self.spec.get("hang_seconds", 30.0)))
            return 0

        # Wait for initial user message (or stdin EOF for --list-models / rejected handshake)
        if not self.wait_user_count(1, timeout=float(self.spec.get("wait_first_user_timeout", 5.0))):
            return int(self.spec.get("exit_code", 0))

        if self.spec.get("hold_in_starting_barrier"):
            _touch_file(self.spec.get("starting_ready_file"), "starting\n")
            _wait_file(self.spec["hold_in_starting_barrier"], timeout=10.0)

        if self.spec.get("send_result_before_init"):
            self.send_frame(self.make_result_frame("PRE_INIT", user_uuids=[self.user_frames[0]["uuid"]]))
            return 0

        self.send_system_init()

        if self.spec.get("stop_reading_after_first_user"):
            _touch_file(self.spec.get("ready_file"), "stopped-after-user1\n")
            time.sleep(float(self.spec.get("hang_seconds", 30.0)))
            return 0

        scenario = str(self.spec.get("scenario") or "basic")
        if scenario == "basic":
            return self._run_basic()
        if scenario == "bg_drain":
            return self._run_bg_drain()
        if scenario == "soft_steer":
            return self._run_soft_steer()
        if scenario == "hard_interrupt":
            return self._run_hard_interrupt()
        return self._run_basic()

    def _run_basic(self) -> int:
        u1 = self.user_frames[0]
        self.send_replay(u1)
        if self.spec.get("mutate_before_ready"):
            self.apply_workspace_mutations()
        _touch_file(self.spec.get("ready_file"), "running\n")
        if self.spec.get("wait_barrier"):
            _wait_file(self.spec["wait_barrier"], timeout=10.0)
        if self.spec.get("sleep_seconds"):
            time.sleep(float(self.spec["sleep_seconds"]))

        if not self.spec.get("mutate_before_ready"):
            self.apply_workspace_mutations()

        if self.spec.get("subagent_noise"):
            self.send_frame({
                "type": "assistant",
                "session_id": self.session_id,
                "parent_tool_use_id": "toolu_sub_1",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "SUBAGENT_SECRET_TEXT"}]},
            })
            self.send_frame({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": self.session_id,
                "parent_tool_use_id": "toolu_sub_1",
                "result": "SUBAGENT_RESULT_LEAK",
                "num_turns": 1,
            })
            self.send_frame({
                "type": "system",
                "subtype": "thinking_tokens",
                "session_id": self.session_id,
                "parent_tool_use_id": None,
                "thinking_tokens": int(self.spec.get("thinking_tokens", 42)),
            })
            self.send_frame({
                "type": "system",
                "subtype": "unknown_benign_notice",
                "session_id": self.session_id,
                "info": "ignore me",
            })

        if self.spec.get("pre_result_frames"):
            for pf in self.spec["pre_result_frames"]:
                frame_copy = dict(pf)
                if frame_copy.get("session_id") == "__MATCH__":
                    frame_copy["session_id"] = self.session_id
                self.send_frame(frame_copy)

        if self.spec.get("omit_result"):
            self.stdin_eof.wait(timeout=0.2)
            return int(self.spec.get("exit_code", 0))

        reply_text = self.spec.get("reply")
        if reply_text is None:
            user_content = u1.get("message", {}).get("content", "")
            reply_text = "ECHO: " + str(user_content)

        res = self.make_result_frame(
            text=str(reply_text),
            user_uuids=self.spec.get("result_user_uuids", [u1["uuid"]]),
            subtype=str(self.spec.get("result_subtype") or "success"),
            is_error=bool(self.spec.get("result_is_error", False)),
            num_turns=int(self.spec.get("num_turns", 1)),
            usage=self.spec.get("usage"),
            model_usage=self.spec.get("modelUsage", _DEFAULT_FIELD),
            total_cost_usd=self.spec.get("total_cost_usd", 0.0123),
            session_id=self.spec.get("result_session_id"),
            extra=self.spec.get("result_extra"),
        )
        self.send_frame(res)
        if self.spec.get("duplicate_result"):
            self.send_frame(res)
        self._emit_post_result_injection()

        if self.spec.get("wait_stdin_eof", True):
            self.stdin_eof.wait(timeout=5.0)
        if self.spec.get("hang_after_stdout_close"):
            os.close(self.stdout_fd)
            time.sleep(float(self.spec.get("hang_after_stdout_close", 5.0)))
        return int(self.spec.get("exit_code", 0))

    def _run_bg_drain(self) -> int:
        u1 = self.user_frames[0]
        self.send_replay(u1)
        mode = str(self.spec.get("bg_mode") or "snapshot_after_result")
        _touch_file(self.spec.get("ready_file"), "bg-running\n")

        if mode == "pre_empty_snapshot":
            self.send_frame({"type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id, "tasks": []})
            self.send_frame(self.make_result_frame("MAIN_AFTER_EMPTY_SNAP", user_uuids=[u1["uuid"]]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "snapshot_after_result":
            # task_started + premature result first, then snapshot, then notification + empty tasks + final wakeup
            self.send_frame({
                "type": "system", "subtype": "task_started", "session_id": self.session_id,
                "task_id": "bg1", "run_id": "run1", "is_backgrounded": True, "owned_by_subagent": False,
            })
            self.send_frame(self.make_result_frame("PREMATURE", user_uuids=[u1["uuid"]]))
            time.sleep(0.05)
            self.send_frame({
                "type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id,
                "tasks": [{"task_id": "bg1", "run_id": "run1", "status": "running", "owned_by_subagent": False}],
            })
            self.send_frame({
                "type": "system", "subtype": "task_notification", "session_id": self.session_id,
                "task_id": "bg1", "run_id": "run1", "status": "completed", "owned_by_subagent": False,
            })
            self.send_frame({"type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id, "tasks": []})
            self.send_frame(self.make_result_frame("FINAL", user_uuids=[]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "empty_before_main_result":
            # Edge case: task_started and tasks:[] arrive BEFORE main premature result;
            # runner must still enter DRAINING_BG (NOT close stdin and NOT publish PREMATURE_FAST).
            self.send_frame({
                "type": "system", "subtype": "task_started", "session_id": self.session_id,
                "task_id": "bg_fast", "run_id": "r1", "is_backgrounded": True, "owned_by_subagent": False,
            })
            self.send_frame({"type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id, "tasks": []})
            self.send_frame(self.make_result_frame("PREMATURE_FAST", user_uuids=[u1["uuid"]]))
            time.sleep(0.08)
            _touch_file(self.spec.get("probe_file"), json.dumps({"stdin_eof": self.stdin_eof.is_set()}))
            if self.spec.get("eof_after_premature"):
                return 0
            self.send_frame(self.make_result_frame("FINAL_FAST", user_uuids=[]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "empty_placeholder_then_eof":
            self.send_frame({
                "type": "system", "subtype": "task_started", "session_id": self.session_id,
                "task_id": "bg1", "run_id": "r1", "is_backgrounded": True, "owned_by_subagent": False,
            })
            self.send_frame(self.make_result_frame("STARTED", user_uuids=[u1["uuid"]]))
            self.send_frame({"type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id, "tasks": []})
            self.send_frame(self.make_result_frame("", user_uuids=[], num_turns=0))
            return 0

        if mode == "tasks_empty_wait_barrier":
            self.send_frame({
                "type": "system", "subtype": "task_started", "session_id": self.session_id,
                "task_id": "bg1", "run_id": "r1", "is_backgrounded": True, "owned_by_subagent": False,
            })
            self.send_frame(self.make_result_frame("STARTED", user_uuids=[u1["uuid"]]))
            self.send_frame({"type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id, "tasks": []})
            _touch_file(self.spec.get("tasks_empty_file"), "empty\n")
            _wait_file(self.spec.get("wakeup_barrier"), timeout=10.0)
            # Record whether stdin stayed open and no synthetic user arrived
            _touch_file(
                self.spec.get("probe_file"),
                json.dumps({"stdin_eof": self.stdin_eof.is_set(), "user_count": len(self.user_frames)}),
            )
            self.send_frame(self.make_result_frame("WAKEUP_FINAL", user_uuids=[]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "late_bg_after_stdin_eof":
            # Main result causes runner to close stdin (CLOSING).
            # After stdin EOF, delay beyond EOF_LEADER_WAIT_SECONDS, emit late bg snapshot + second task + final result.
            self.send_frame(self.make_result_frame("MAIN_EARLY", user_uuids=[u1["uuid"]]))
            self.stdin_eof.wait(timeout=5.0)
            delay = float(self.spec.get("late_delay_seconds", 0.9))
            time.sleep(delay)
            self.send_frame({
                "type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id,
                "tasks": [{"task_id": "late1", "run_id": "r1", "status": "running", "owned_by_subagent": False}],
            })
            if self.spec.get("missing_wakeup"):
                return 0
            time.sleep(0.05)
            self.send_frame({"type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id, "tasks": []})
            self.send_frame(self.make_result_frame("LATE_FIRST", user_uuids=[]))
            # Spawn second background task before exiting
            self.send_frame({
                "type": "system", "subtype": "task_started", "session_id": self.session_id,
                "task_id": "late2", "run_id": "r2", "is_backgrounded": True, "owned_by_subagent": False,
            })
            time.sleep(0.05)
            self.send_frame({"type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id, "tasks": []})
            self.send_frame(self.make_result_frame("LATE_SECOND_FINAL", user_uuids=[]))
            return 0

        if mode == "multi_bg_subagent_and_queued_steers":
            # Same task_id with different run_ids, nested owned_by_subagent=true, duplicate notifications,
            # empty placeholder result (must not flush queued_steers early), then wakeup result, then handle queued steers!
            self.send_frame({
                "type": "system", "subtype": "task_started", "session_id": self.session_id,
                "task_id": "shared_task", "run_id": "run_a", "is_backgrounded": True, "owned_by_subagent": False,
            })
            self.send_frame({
                "type": "system", "subtype": "task_started", "session_id": self.session_id,
                "task_id": "shared_task", "run_id": "run_b", "is_backgrounded": True, "owned_by_subagent": False,
            })
            # Nested subagent synchronous command noise
            self.send_frame({
                "type": "system", "subtype": "task_started", "session_id": self.session_id,
                "task_id": "sub_cmd", "run_id": "sub_r1", "is_backgrounded": False, "owned_by_subagent": True,
            })
            self.send_frame({
                "type": "assistant", "session_id": self.session_id, "parent_tool_use_id": "toolu_sub_bg",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "LEAK_SUBAGENT_TEXT"}]},
            })
            self.send_frame(self.make_result_frame("MAIN_STARTED", user_uuids=[u1["uuid"]]))
            _touch_file(self.spec.get("draining_ready_file"), "draining\n")
            if self.spec.get("wait_steers_queued_barrier"):
                _wait_file(self.spec["wait_steers_queued_barrier"], timeout=10.0)
            # Duplicate task_notification for run_a and subagent notification
            self.send_frame({
                "type": "system", "subtype": "task_notification", "session_id": self.session_id,
                "task_id": "sub_cmd", "run_id": "sub_r1", "status": "completed", "owned_by_subagent": True,
            })
            self.send_frame({
                "type": "system", "subtype": "task_notification", "session_id": self.session_id,
                "task_id": "shared_task", "run_id": "run_a", "status": "completed", "owned_by_subagent": False,
            })
            self.send_frame({
                "type": "system", "subtype": "task_notification", "session_id": self.session_id,
                "task_id": "shared_task", "run_id": "run_a", "status": "completed", "owned_by_subagent": False,
            })
            # Snapshot with only run_b remaining plus owned_by_subagent entry
            self.send_frame({
                "type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id,
                "tasks": [
                    {"task_id": "shared_task", "run_id": "run_b", "status": "running", "owned_by_subagent": False},
                    {"task_id": "sub_cmd", "run_id": "sub_r2", "status": "running", "owned_by_subagent": True},
                ],
            })
            # Empty placeholder while run_b still running or right after empty snapshot
            self.send_frame({"type": "system", "subtype": "background_tasks_changed", "session_id": self.session_id, "tasks": []})
            self.send_frame(self.make_result_frame("", user_uuids=[], num_turns=0))
            time.sleep(0.05)
            # Verify queued steers were NOT flushed on empty placeholder
            _touch_file(
                self.spec.get("after_placeholder_probe_file"),
                json.dumps({"user_count": len(self.user_frames), "stdin_eof": self.stdin_eof.is_set()}),
            )
            self.send_frame(self.make_result_frame("WAKEUP_AFTER_MULTI_BG", user_uuids=[]))
            expected_queued = int(self.spec.get("expect_queued_steers", 0))
            if expected_queued > 0:
                self.wait_user_count(1 + expected_queued, timeout=5.0)
                queued_frames = self.user_frames[1:]
                for qf in queued_frames:
                    self.send_replay(qf)
                texts = [str(qf.get("message", {}).get("content", "")) for qf in queued_frames]
                uuids = [qf["uuid"] for qf in queued_frames]
                self.send_frame(self.make_result_frame("APPLIED: " + " | ".join(texts), user_uuids=uuids))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        return 0

    def _run_soft_steer(self) -> int:
        u1 = self.user_frames[0]
        self.send_replay(u1)
        mode = str(self.spec.get("steer_mode") or "merge_single_result")
        _touch_file(self.spec.get("ready_file"), "ready-for-steer\n")

        if mode == "merge_single_result":
            # Tool executing -> wait for u2 -> command_lifecycle(queued) already sent by reader ->
            # wait optional barrier -> emit isReplay(u2) -> single merged result [u1, u2]
            if not self.wait_user_count(2, timeout=8.0):
                return 1
            u2 = self.user_frames[1]
            _touch_file(self.spec.get("u2_received_file"), str(u2.get("uuid")))
            if self.spec.get("release_barrier"):
                _wait_file(self.spec["release_barrier"], timeout=8.0)
            self.send_replay(u2)
            u2_text = str(u2.get("message", {}).get("content", ""))
            self.send_frame(self.make_result_frame("MERGED: " + u2_text, user_uuids=[u1["uuid"], u2["uuid"]]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "stale_result_first":
            if not self.wait_user_count(2, timeout=8.0):
                return 1
            u2 = self.user_frames[1]
            self.send_replay(u2)
            # First emit stale result covering ONLY u1
            self.send_frame(self.make_result_frame("STALE_U1", user_uuids=[u1["uuid"]]))
            time.sleep(0.05)
            # Then emit real result covering u2
            u2_text = str(u2.get("message", {}).get("content", ""))
            self.send_frame(self.make_result_frame("FRESH_U2: " + u2_text, user_uuids=[u2["uuid"]]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "hook_reject_steer":
            if not self.wait_user_count(2, timeout=8.0):
                return 1
            self.send_frame({
                "type": "system",
                "subtype": "hook_response",
                "session_id": self.session_id,
                "hook_event": "UserPromptSubmit",
                "hook_name": "UserPromptSubmit:guard",
                "outcome": "blocked",
                "exit_code": 2,
                "decision": "block",
            })
            # Even if an old result arrives afterwards, runner must have failed
            self.send_frame(self.make_result_frame("OLD_STALE_ANSWER", user_uuids=[u1["uuid"]]))
            self.stdin_eof.wait(timeout=2.0)
            return 0

        if mode == "wrong_session_result":
            self.send_frame(self.make_result_frame("WRONG_SID", user_uuids=[u1["uuid"]], session_id=str(uuid.uuid4())))
            self.stdin_eof.wait(timeout=2.0)
            return 0

        if mode == "race_after_close":
            # Finish u1 immediately so runner enters CLOSING and closes stdin, then wait on barrier before exiting
            # so test can attempt a late steer against CLOSING state while socket is still open
            self.send_frame(self.make_result_frame("DONE_BEFORE_LATE_STEER", user_uuids=[u1["uuid"]]))
            self.stdin_eof.wait(timeout=5.0)
            _touch_file(self.spec.get("closing_ready_file"), "closing\n")
            _wait_file(self.spec.get("exit_barrier"), timeout=8.0)
            return 0

        if mode == "race_replayed_unanswered":
            if not self.wait_user_count(2, timeout=8.0):
                return 1
            u2 = self.user_frames[1]
            self.send_replay(u2)
            _touch_file(self.spec.get("replayed_file"), str(u2.get("uuid")))
            # Emit u1 result while u2 is replayed but unanswered
            self.send_frame(self.make_result_frame("OLD_U1_IGNORED", user_uuids=[u1["uuid"]]))
            _wait_file(self.spec.get("finish_u2_barrier"), timeout=8.0)
            self.send_frame(self.make_result_frame("FINAL_U2_ANSWERED", user_uuids=[u2["uuid"]]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "race_written_unreplayed":
            if not self.wait_user_count(2, timeout=8.0):
                return 1
            u2 = self.user_frames[1]
            # Do NOT send isReplay(u2) yet; emit u1 result first
            self.send_frame(self.make_result_frame("OLD_U1_WHILE_UNREPLAYED", user_uuids=[u1["uuid"]]))
            time.sleep(0.05)
            self.send_replay(u2)
            self.send_frame(self.make_result_frame("FINAL_AFTER_REPLAY", user_uuids=[u2["uuid"]]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "wait_many_steers":
            # Hold open until release_barrier, then answer all received users
            _wait_file(self.spec.get("release_barrier"), timeout=10.0)
            uuids = [uf["uuid"] for uf in self.user_frames]
            for uf in self.user_frames[1:]:
                self.send_replay(uf)
            self.send_frame(self.make_result_frame("ANSWERED_%d" % len(uuids), user_uuids=uuids))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        return 0

    def _run_hard_interrupt(self) -> int:
        u1 = self.user_frames[0]
        self.send_replay(u1)
        mode = str(self.spec.get("interrupt_mode") or "normal")
        _touch_file(self.spec.get("ready_file"), "ready-for-interrupt\n")

        if mode == "normal_with_soft_queued":
            # Wait for soft u2 first, then interrupt
            if not self.wait_user_count(2, timeout=8.0):
                return 1
            u2 = self.user_frames[1]
            _touch_file(self.spec.get("u2_received_file"), str(u2["uuid"]))
            if not self.wait_interrupt_count(1, timeout=8.0):
                return 1
            int_req = self.interrupt_frames[0]
            self.send_frame({
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": int_req["request_id"],
                    "response": {"still_queued": [u2["uuid"]]},
                    "error": None,
                },
            })
            self.send_frame(self.make_result_frame(
                "",
                user_uuids=[u1["uuid"]],
                subtype="error_during_execution",
                is_error=True,
                num_turns=2,
                extra={"terminal_reason": "aborted_tools", "stop_reason": "tool_use"},
            ))
            # Now runner should send ONLY u3 (not resend u2!)
            if not self.wait_user_count(3, timeout=8.0):
                return 1
            u3 = self.user_frames[2]
            self.send_system_init()
            self.send_replay(u2)
            self.send_replay(u3)
            self.send_frame(self.make_result_frame(
                "COMBINED: %s + %s" % (u2["message"]["content"], u3["message"]["content"]),
                user_uuids=[u2["uuid"], u3["uuid"]],
            ))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if not self.wait_interrupt_count(1, timeout=8.0):
            return 1
        int_req = self.interrupt_frames[0]
        req_id = int_req["request_id"]

        if mode == "normal":
            self.send_frame({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"still_queued": []}, "error": None},
            })
            self.send_frame(self.make_result_frame(
                "",
                user_uuids=[u1["uuid"]],
                subtype="error_during_execution",
                is_error=True,
                num_turns=2,
                extra={"terminal_reason": "aborted_tools", "stop_reason": "tool_use"},
            ))
            if not self.wait_user_count(2, timeout=8.0):
                return 1
            u2 = self.user_frames[1]
            self.send_system_init()
            self.send_replay(u2)
            self.send_frame(self.make_result_frame("REDIRECTED: " + str(u2["message"]["content"]), user_uuids=[u2["uuid"]]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "natural_success_before_ack":
            # Emit natural result/success for u1 immediately, wait >2.5s before sending ack!
            self.send_frame(self.make_result_frame("OLD_NATURAL_DISCARDED", user_uuids=[u1["uuid"]]))
            delay = float(self.spec.get("ack_delay_seconds", 2.6))
            time.sleep(delay)
            # Record whether new user arrived prematurely before ack
            _touch_file(
                self.spec.get("pre_ack_probe_file"),
                json.dumps({"user_count_before_ack": len(self.user_frames)}),
            )
            self.send_frame({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"still_queued": []}, "error": None},
            })
            if not self.wait_user_count(2, timeout=8.0):
                return 1
            u2 = self.user_frames[1]
            self.send_system_init()
            self.send_replay(u2)
            self.send_frame(self.make_result_frame("AFTER_LATE_ACK: " + str(u2["message"]["content"]), user_uuids=[u2["uuid"]]))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "wrong_req_id_then_reject":
            # Send wrong request_id first (must be ignored), then reject matching request_id
            self.send_frame({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": "wrong-req-id", "response": {"still_queued": []}, "error": None},
            })
            time.sleep(0.05)
            self.send_frame({
                "type": "control_response",
                "response": {"subtype": "error", "request_id": req_id, "response": None, "error": "cannot interrupt now"},
            })
            self.stdin_eof.wait(timeout=2.0)
            return 0

        if mode == "hang_ack":
            time.sleep(float(self.spec.get("hang_seconds", 15.0)))
            return 0

        if mode == "real_error_during_interrupt":
            # Send control_response ok, then a real non-abort error (e.g. error_max_turns or error_during_execution without evidence)
            self.send_frame({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"still_queued": []}, "error": None},
            })
            err_kind = str(self.spec.get("real_error_kind") or "no_evidence")
            if err_kind == "max_turns":
                self.send_frame(self.make_result_frame(
                    "Reached max turns", user_uuids=[u1["uuid"]], subtype="error_max_turns", is_error=True, num_turns=1
                ))
            elif err_kind == "provider_500_with_uuid":
                # error_during_execution WITH matching u1 UUID, NO terminal_reason, normal server error text
                self.send_frame(self.make_result_frame(
                    "Internal provider error 500", user_uuids=[u1["uuid"]], subtype="error_during_execution", is_error=True, num_turns=1
                ))
            elif err_kind == "aborted_tools_foreign_uuid":
                # terminal_reason="aborted_tools" but foreign user_message_uuids -> MUST NOT settle!
                self.send_frame(self.make_result_frame(
                    "", user_uuids=[str(uuid.uuid4())], subtype="error_during_execution", is_error=True, num_turns=1,
                    extra={"terminal_reason": "aborted_tools", "stop_reason": "tool_use"},
                ))
            elif err_kind == "upstream_conn_aborted_current_uuid":
                # Matching u1 UUID, NO terminal_reason, real transport abort error -> MUST NOT settle!
                self.send_frame(self.make_result_frame(
                    "upstream connection aborted by remote peer", user_uuids=[u1["uuid"]], subtype="error_during_execution", is_error=True, num_turns=1
                ))
            else:
                # error_during_execution with NO terminal_reason and NO matching user_message_uuids
                self.send_frame(self.make_result_frame(
                    "Internal provider error", user_uuids=[], subtype="error_during_execution", is_error=True, num_turns=1
                ))
            self.stdin_eof.wait(timeout=2.0)
            return 0

        if mode == "reject_with_secret":
            self.send_frame({
                "type": "control_response",
                "response": {"subtype": "error", "request_id": req_id, "response": None, "error": str(self.spec.get("reject_error") or "reject error")},
            })
            self.stdin_eof.wait(timeout=2.0)
            return 0

        if mode == "corrupt_ack_container":
            self.send_frame({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": "corrupt-string-not-dict", "error": None},
            })
            self.stdin_eof.wait(timeout=2.0)
            return 0

        if mode == "empty_reply_after_interrupt":
            self.send_frame({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"still_queued": []}, "error": None},
            })
            self.send_frame(self.make_result_frame(
                "", user_uuids=[u1["uuid"]], subtype="error_during_execution", is_error=True,
                extra={"terminal_reason": "aborted_tools"},
            ))
            if not self.wait_user_count(2, timeout=8.0):
                return 1
            u2 = self.user_frames[1]
            self.send_replay(u2)
            self.send_frame(self.make_result_frame("   ", user_uuids=[u2["uuid"]], num_turns=1))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        if mode == "concurrent_2hard_1soft":
            # Hold ack until test confirms the 2nd hard and 1st soft have been queued during INTERRUPTING
            _touch_file(self.spec.get("interrupting_ready_file"), "interrupting\n")
            _wait_file(self.spec.get("release_ack_barrier"), timeout=10.0)
            self.send_frame({
                "type": "control_response",
                "response": {"subtype": "success", "request_id": req_id, "response": {"still_queued": []}, "error": None},
            })
            self.send_frame(self.make_result_frame(
                "", user_uuids=[u1["uuid"]], subtype="error_during_execution", is_error=True,
                extra={"terminal_reason": "aborted_streaming"},
            ))
            # Expect 3 new user messages: hard1, plus queued hard2 and soft1
            if not self.wait_user_count(4, timeout=8.0):
                return 1
            new_users = self.user_frames[1:4]
            self.send_system_init()
            for uf in new_users:
                self.send_replay(uf)
            texts = [str(uf["message"]["content"]) for uf in new_users]
            uuids = [uf["uuid"] for uf in new_users]
            self.send_frame(self.make_result_frame("ALL3: " + " | ".join(texts), user_uuids=uuids))
            self.stdin_eof.wait(timeout=5.0)
            return 0

        return 0


def _claim_call_index_and_spec(base_dir: str, argv: Sequence[str]) -> Tuple[int, Dict[str, Any]]:
    os.makedirs(base_dir, exist_ok=True)
    lock_path = os.path.join(base_dir, "calls.lock")
    log_path = os.path.join(base_dir, "calls.jsonl")
    with open(lock_path, "a+b") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        existing_lines: List[bytes] = []
        if os.path.isfile(log_path):
            with open(log_path, "rb") as rf:
                existing_lines = [ln for ln in rf.read().splitlines() if ln.strip()]
        idx = len(existing_lines)
        queue_path = os.path.join(base_dir, "queue.json")
        spec_path = os.path.join(base_dir, "spec.json")
        spec: Dict[str, Any] = {}
        if os.path.isfile(queue_path):
            with open(queue_path, "rb") as qf:
                qdata = json.loads(qf.read().decode("utf-8"))
            if isinstance(qdata, list) and idx < len(qdata):
                spec = qdata[idx]
            elif isinstance(qdata, list) and qdata:
                spec = qdata[-1]
        elif os.path.isfile(spec_path):
            with open(spec_path, "rb") as sf:
                spec = json.loads(sf.read().decode("utf-8"))
        record = {
            "index": idx,
            "pid": os.getpid(),
            "pgid": os.getpgid(0),
            "argv": [os.fsencode(a).decode("utf-8", errors="replace") for a in argv],
            "cwd": os.fsencode(os.getcwd()).decode("utf-8", errors="replace"),
            "env": {
                os.fsencode(k).decode("utf-8", errors="replace"): os.fsencode(v).decode("utf-8", errors="replace")
                for k, v in os.environ.items()
            },
        }
        with open(log_path, "ab") as wf:
            wf.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
            wf.flush()
        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    return idx, spec


def _entrypoint() -> int:
    base_dir = os.environ.get("FAKE_CLAUDE_DIR") or os.path.join(os.environ.get("HOME", "/tmp"), "fake-claude")
    idx, spec = _claim_call_index_and_spec(base_dir, sys.argv[1:])
    runner = _FakeClaudeProcess(base_dir, idx, spec, sys.argv[1:])
    return runner.run()


# ---------------------------------------------------------------- test harness helper


class FakeClaudeFixture:
    """Helper to install an executable fake claude shim and inspect its call logs."""

    def __init__(self, root_dir: str) -> None:
        self.root_dir = root_dir
        self.bin_dir = os.path.join(root_dir, "fake-bin")
        self.data_dir = os.path.join(root_dir, "fake-data")
        self.bin_path = os.path.join(self.bin_dir, "claude")
        os.makedirs(self.bin_dir, exist_ok=True)
        os.makedirs(self.data_dir, exist_ok=True)
        script = "#!%s\nimport os, sys\nsys.path.insert(0, %r)\nimport fake_claude\nsys.exit(fake_claude._entrypoint())\n" % (
            sys.executable,
            os.path.dirname(os.path.abspath(__file__)),
        )
        with open(self.bin_path, "wb") as fh:
            fh.write(script.encode("utf-8"))
        os.chmod(self.bin_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    def set_queue(self, specs: Sequence[Dict[str, Any]]) -> None:
        for fname in ("calls.jsonl", "spec.json", "queue.json"):
            p = os.path.join(self.data_dir, fname)
            if os.path.exists(p):
                os.unlink(p)
        for name in os.listdir(self.data_dir):
            if name.startswith("rx-") and name.endswith(".jsonl"):
                os.unlink(os.path.join(self.data_dir, name))
        with open(os.path.join(self.data_dir, "queue.json"), "wb") as fh:
            fh.write(json.dumps(list(specs), ensure_ascii=False).encode("utf-8"))

    def set_spec(self, spec: Dict[str, Any]) -> None:
        self.set_queue([spec])

    def calls(self) -> List[Dict[str, Any]]:
        path = os.path.join(self.data_dir, "calls.jsonl")
        if not os.path.isfile(path):
            return []
        with open(path, "rb") as fh:
            return [json.loads(ln.decode("utf-8")) for ln in fh.read().splitlines() if ln.strip()]

    def rx_frames(self, call_index: int = 0) -> List[Dict[str, Any]]:
        path = os.path.join(self.data_dir, "rx-%d.jsonl" % call_index)
        if not os.path.isfile(path):
            return []
        with open(path, "rb") as fh:
            return [json.loads(ln.decode("utf-8")) for ln in fh.read().splitlines() if ln.strip()]

    def user_frames(self, call_index: int = 0) -> List[Dict[str, Any]]:
        return [f for f in self.rx_frames(call_index) if f.get("type") == "user"]


if __name__ == "__main__":
    sys.exit(_entrypoint())
