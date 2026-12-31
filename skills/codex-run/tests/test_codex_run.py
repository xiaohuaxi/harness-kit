import ast
import errno
import importlib.util
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "codex_run.py"
if str(SCRIPT_PATH.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPT_PATH.parent))
SPEC = importlib.util.spec_from_file_location("codex_run", SCRIPT_PATH)
codex_run = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(codex_run)

ROOT_TID = "019d7bdf-b702-7be2-8c96-11971d29bf78"
SUB_TID = "019d7bdf-c111-7be2-8c96-222222222222"


def _utf8_to_fs(text):
    return os.fsdecode(text.encode("utf-8"))


FAKE_APP_SERVER = """#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

def _fs_to_utf8(val):
    if val is None:
        return None
    return os.fsencode(val).decode("utf-8", errors="replace")

log_file = os.environ.get("FAKE_CODEX_LOG")
mode = os.environ.get("FAKE_CODEX_MODE", "normal")
root_tid = os.environ.get("FAKE_ROOT_TID", "019d7bdf-b702-7be2-8c96-11971d29bf78")
sub_tid = os.environ.get("FAKE_SUB_TID", "019d7bdf-c111-7be2-8c96-222222222222")

if "--profile" in sys.argv and "app-server" in sys.argv:
    sys.stderr.write("Error: --profile only applies to runtime commands, codex mcp, and codex migrate-nfs-db\\n")
    sys.stderr.flush()
    sys.exit(1)

def record(event):
    if not log_file:
        return
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

record({
    "pid": os.getpid(),
    "argv": [_fs_to_utf8(a) for a in sys.argv[1:]],
    "cwd": _fs_to_utf8(os.getcwd()),
    "path": _fs_to_utf8(os.environ.get("PATH")),
    "zdotdir": _fs_to_utf8(os.environ.get("ZDOTDIR")),
    "active_marker": _fs_to_utf8(os.environ.get("CODEX_RUN_ACTIVE")),
})

if mode in ("hold_timeout", "hold_cancel_ignore_sigterm"):
    if mode == "hold_cancel_ignore_sigterm":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    if os.environ.get("FAKE_CHILD_PID_FILE"):
        Path(os.environ["FAKE_CHILD_PID_FILE"]).write_text(str(child.pid), encoding="utf-8")

turn_count = 0
steered_texts = []

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    record({"rpc_in": msg})
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"userAgent": "fake-codex"}})
    elif method == "initialized":
        pass
    elif method in ("thread/start", "thread/resume"):
        if method == "thread/resume" and mode == "resume_mismatch_tid":
            tid = "11111111-2222-3333-4444-555555555555"
        else:
            tid = params.get("threadId") or root_tid
        cfg = params.get("config") or {}
        eff_model = params.get("model") or cfg.get("model") or "deepseek-v4-pro"
        eff_effort = cfg.get("model_reasoning_effort")
        res_obj = {"thread": {"id": tid}, "model": eff_model}
        if eff_effort:
            res_obj["reasoningEffort"] = eff_effort
        if params.get("modelProvider"):
            res_obj["modelProvider"] = params.get("modelProvider")
        send({"jsonrpc": "2.0", "id": rid, "result": res_obj})
    elif method == "turn/steer":
        txt = ((params.get("input") or [{}])[0]).get("text", "")
        steered_texts.append(txt)
        if mode == "steer_policy_error":
            # Transition runner into waiting_for_sub_drain BEFORE returning policy RPC error for turn/steer
            send({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": sub_tid, "turn": {"id": "sub-1", "status": "inProgress", "items": [], "error": None}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": "turn-1", "status": "completed", "items": [], "error": None}}})
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "Blocked by cyber_policy", "data": {"codexErrorInfo": "cyber_policy"}}})
            time.sleep(10)
            continue
        if mode == "finish_without_steer_ack":
            # Deliberately finish the turn WITHOUT sending a JSON-RPC reply to turn/steer.
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": "turn-1", "item": {"type": "agentMessage", "id": "m1", "text": "TURN_DONE_NO_STEER_ACK"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": "turn-1", "status": "completed", "items": [], "error": None}}})
            continue
        if mode == "slow_first_steer":
            if txt == "BLOCKER_STEER":
                time.sleep(float(os.environ.get("FAKE_STEER_HANG", "0.5")))
            send({"jsonrpc": "2.0", "id": rid, "result": {"turnId": params.get("expectedTurnId") or "turn-1"}})
            if txt == "FINAL_GOOD_STEER":
                send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": "turn-1", "item": {"type": "agentMessage", "id": "m1", "text": "STEERED:" + txt}}})
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": "turn-1", "status": "completed", "items": [], "error": None}}})
            continue
        if mode == "hang_steer_rpc":
            time.sleep(float(os.environ.get("FAKE_STEER_HANG", "0.8")))
        send({"jsonrpc": "2.0", "id": rid, "result": {"turnId": params.get("expectedTurnId") or "turn-1"}})
        if mode in ("wait_steer", "delay_turn_start", "hang_steer_rpc"):
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": "turn-1", "item": {"type": "agentMessage", "id": "m1", "text": "STEERED:" + txt}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": "turn-1", "status": "completed", "items": [], "error": None}}})
    elif method == "turn/start":
        turn_count += 1
        t_id = "turn-%d" % turn_count
        prompt = ((params.get("input") or [{}])[0]).get("text", "")
        if mode == "delay_turn_start":
            time.sleep(float(os.environ.get("FAKE_DELAY_TURN_START", "0.55")))
        send({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": t_id, "status": "inProgress", "items": [], "error": None}}})
        send({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "inProgress", "items": [], "error": None}}})

        if mode == "hold_timeout" or mode == "hold_cancel_ignore_sigterm":
            time.sleep(60)
        elif mode == "hold_with_error_frame":
            send({"jsonrpc": "2.0", "method": "error", "params": {"threadId": root_tid, "willRetry": True, "error": {"code": "transient_net", "message": "hiccup\u2028line2\u2029line3\u0085line4"}}})
            send({"jsonrpc": "2.0", "id": 998, "method": "item/tool/requestUserInput", "params": {"questions": []}})
            continue
        elif mode == "structured_rpc_error_leak":
            send({"jsonrpc": "2.0", "id": 997, "error": {"code": -32000, "prompt": "secret_codex_prompt_body", "refreshToken": "offline_codex_ref_77", "detail": 'failed refreshToken=offline_codex_ref_77 password="mix' + chr(39) + 'pw_88"'}})
            continue
        elif mode == "subagent_hang_drain":
            send({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": sub_tid, "turn": {"id": "sub-1", "status": "inProgress", "items": [], "error": None}}})
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": t_id, "item": {"type": "agentMessage", "id": "m1", "text": "Waiting on subagent forever"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "completed", "items": [], "error": None}}})
            time.sleep(60)
        elif mode in ("wait_steer", "steer_policy_error", "delay_turn_start", "hang_steer_rpc", "slow_first_steer", "finish_without_steer_ack"):
            # Wait for turn/steer on stdin
            continue
        elif mode == "server_request":
            send({"jsonrpc": "2.0", "id": 999, "method": "item/tool/requestUserInput", "params": {"questions": []}})
            continue
        elif mode == "subagent_early_exit":
            if turn_count == 1:
                send({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": sub_tid, "turn": {"id": "sub-1", "status": "inProgress", "items": [], "error": None}}})
                send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": t_id, "item": {"type": "agentMessage", "id": "m1", "text": "Spawned subagent, ending root turn early."}}})
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "completed", "items": [], "error": None}}})
                time.sleep(0.15)
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": sub_tid, "turn": {"id": "sub-1", "status": "completed", "items": [], "error": None}}})
            else:
                send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": t_id, "item": {"type": "agentMessage", "id": "m2", "text": "FINAL_AFTER_SUBAGENT_DRAIN"}}})
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "completed", "items": [], "error": None}}})
        elif mode == "subagent_empty_continue":
            if turn_count == 1:
                send({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": sub_tid, "turn": {"id": "sub-1", "status": "inProgress", "items": [], "error": None}}})
                send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": t_id, "item": {"type": "agentMessage", "id": "m1", "text": "STALE_DRAFT_SHOULD_NOT_LEAK"}}})
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "completed", "items": [], "error": None}}})
                time.sleep(0.1)
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": sub_tid, "turn": {"id": "sub-1", "status": "completed", "items": [], "error": None}}})
            else:
                # Turn 2 finishes cleanly without any agentMessage
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "completed", "items": [], "error": None}}})
        elif mode == "empty_reply":
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "completed", "items": [], "error": None}}})
        elif mode == "infinite_subagent_loop":
            sub_id_here = "%s-%d" % (sub_tid[:-2], turn_count)
            send({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": sub_id_here, "turn": {"id": "sub", "status": "inProgress", "items": [], "error": None}}})
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": t_id, "item": {"type": "agentMessage", "id": "m", "text": "LOOP_TURN_%d" % turn_count}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "completed", "items": [], "error": None}}})
            time.sleep(0.05)
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": sub_id_here, "turn": {"id": "sub", "status": "completed", "items": [], "error": None}}})
        elif mode == "turn_failed":
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "failed", "items": [], "error": {"message": "Auth failed with Bearer secret-token-value"}}}})
        elif mode == "policy_cyber_willretry":
            send({"jsonrpc": "2.0", "method": "error", "params": {"threadId": root_tid, "willRetry": True, "error": {"message": "Blocked by cyber_policy", "codexErrorInfo": "cyber_policy", "httpStatusCode": 400, "additionalDetails": "Cyber policy enforcement"}}})
            time.sleep(30)
        elif mode == "policy_child_thread":
            send({"jsonrpc": "2.0", "method": "turn/started", "params": {"threadId": sub_tid, "turn": {"id": "sub-1", "status": "inProgress", "items": [], "error": None}}})
            send({"jsonrpc": "2.0", "method": "error", "params": {"threadId": sub_tid, "willRetry": True, "error": {"message": "Invalid prompt: your prompt was flagged as potentially violating our usage policy.", "codexErrorInfo": "invalid_prompt", "httpStatusCode": 400}}})
            time.sleep(30)
        elif mode == "policy_refusal":
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": t_id, "item": {"type": "refusal", "id": "r1", "refusal": "Cannot fulfill this request due to safety policy."}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "completed", "items": [], "error": None}}})
        elif mode == "unknown_vendor_error":
            send({"jsonrpc": "2.0", "method": "error", "params": {"threadId": root_tid, "willRetry": True, "error": {"code": "novel_vendor_guard_v9", "type": "vendor_policy_next", "httpStatusCode": 422, "message": "Declined by unseen guard v9 with Bearer secret-should-redact", "additionalDetails": "upstream_ref=abc"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "failed", "items": [], "error": {"code": "novel_vendor_guard_v9", "message": "Declined by unseen guard v9"}}}})
        elif mode == "crash_mid_turn":
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": t_id, "item": {"type": "agentMessage", "id": "m1", "text": "Partial progress before crash"}}})
            sys.exit(9)
        else:
            send({"jsonrpc": "2.0", "method": "thread/tokenUsage/updated", "params": {"threadId": root_tid, "turnId": t_id, "tokenUsage": {"last": {"inputTokens": 100, "cachedInputTokens": 20, "outputTokens": 10, "reasoningOutputTokens": 5, "totalTokens": 110}, "modelContextWindow": 400000}}})
            reply_text = _fs_to_utf8(os.environ.get("FAKE_REPLY_TEXT", "OK_RESULT"))
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": t_id, "item": {"type": "agentMessage", "id": "m1", "text": reply_text}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": t_id, "status": "completed", "items": [], "error": None}}})
    elif "error" in msg and msg.get("id") == 999:
        # Response to our ServerRequest
        send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": root_tid, "turnId": "turn-1", "item": {"type": "agentMessage", "id": "m1", "text": "HANDLED_SERVER_REQUEST"}}})
        send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": root_tid, "turn": {"id": "turn-1", "status": "completed", "items": [], "error": None}}})
    elif "error" in msg and msg.get("id") == 998:
        ready_p = os.environ.get("FAKE_ERROR_CONSUMED_FILE")
        if ready_p:
            Path(ready_p).write_text("consumed", encoding="utf-8")
        time.sleep(60)
"""


class CodexRunTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.codex_home = self.root / "codex_home"
        self.codex_home.mkdir()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.log_file = self.root / "fake_codex.jsonl"

        (self.codex_home / "deepseek.config.toml").write_text(
            'model = "deepseek-v4-pro"\n'
            'model_provider = "deepseek"\n'
            'model_reasoning_effort = "high"\n'
            'model_catalog_json = "deepseek-models.json"\n'
            "allow_login_shell = true\n\n"
            "[model_providers.deepseek]\n"
            'name = "DeepSeek"\n'
            'base_url = "https://api.deepseek.com"\n'
            'wire_api = "responses"\n'
            'env_key = "API_KEY_DEEPSEEK"\n'
            "requires_openai_auth = false\n",
            encoding="utf-8",
        )
        models_cache = {
            "models": [
                {
                    "slug": "gpt-6-alpha",
                    "visibility": "list",
                    "supported_reasoning_levels": [
                        {"effort": "medium"},
                        {"effort": "high"},
                        {"effort": "xhigh"},
                    ],
                },
                {
                    "slug": "gpt-5.6-beta",
                    "visibility": "list",
                    "supported_reasoning_levels": [{"effort": "medium"}],
                },
                {
                    "slug": "gpt-6-beta",
                    "visibility": "list",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "medium"},
                        {"effort": "high"},
                    ],
                },
                {
                    "slug": "gpt-6-gamma",
                    "visibility": "list",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "medium"},
                    ],
                },
            ]
        }
        (self.codex_home / "models_cache.json").write_text(
            json.dumps(models_cache), encoding="utf-8"
        )

        self.fake_codex = self.bin_dir / "codex"
        self.fake_codex.write_text(FAKE_APP_SERVER, encoding="utf-8")
        self.fake_codex.chmod(self.fake_codex.stat().st_mode | stat.S_IXUSR)

    def tearDown(self):
        self.temp_dir.cleanup()

    def base_env(self, **extra):
        env = os.environ.copy()
        for marker in ("CODEX_RUN_ACTIVE", "CLAUDE_RUN_ACTIVE", "AGY_RUN_ACTIVE"):
            env.pop(marker, None)
        env.pop("CODEX_BIN", None)
        env["PATH"] = "%s:%s" % (self.bin_dir, env.get("PATH", ""))
        env["CODEX_HOME"] = str(self.codex_home)
        env["CODEX_RUN_STATE_DIR"] = str(self.state_dir)
        env["HARNESS_SAFETY_STATE_DIR"] = str(self.root / "safety_state")
        env["HARNESS_SAFETY_NO_NOTIFY"] = "1"
        env["FAKE_CODEX_LOG"] = str(self.log_file)
        env.update(extra)
        return env

    def read_logs(self):
        if not self.log_file.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_start_resolves_short_model_and_writes_outputs(self):
        tid_file = self.root / "out.tid"
        out_file = self.root / "out.txt"
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "beta",
                "-e",
                "medium",
                "-C",
                str(self.workspace),
                "--write",
                "--thread-id-file",
                str(tid_file),
                "-o",
                str(out_file),
                "Inspect the repo",
            ],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "OK_RESULT")
        self.assertEqual(tid_file.read_text(encoding="utf-8").strip(), ROOT_TID)
        self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "OK_RESULT")
        self.assertIn("CODEX_THREAD_ID=" + ROOT_TID, proc.stderr)
        m_start = self._extract_meta(proc.stderr)
        self.assertEqual(m_start["model"], "gpt-6-beta")
        self.assertEqual(m_start["sandbox"], "workspace-write")

        logs = self.read_logs()
        argv = logs[0]["argv"]
        self.assertIn("app-server", argv)
        self.assertIn("--stdio", argv)
        self.assertIn("gpt-6-beta", argv)
        self.assertIn("workspace-write", argv)
        self.assertIn("tools.experimental_request_user_input.enabled=false", argv)
        self.assertEqual(logs[0]["active_marker"], "1")
        self.assertFalse(Path(logs[0]["zdotdir"]).exists())

    def test_resume_restores_saved_thread_metadata(self):
        tid_file = self.root / "session.tid"
        first = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "alpha",
                "-e",
                "high",
                "-C",
                str(self.workspace),
                "--write",
                "--thread-id-file",
                str(tid_file),
                "First turn",
            ],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.log_file.unlink()

        resumed = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--resume",
                str(tid_file),
                "Follow up turn",
            ],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        m_res = self._extract_meta(resumed.stderr)
        self.assertEqual(m_res["model"], "gpt-6-alpha")
        self.assertEqual(m_res["effort"], "high")
        self.assertEqual(m_res["sandbox"], "workspace-write")
        logs = self.read_logs()
        methods = [entry["rpc_in"].get("method") for entry in logs if "rpc_in" in entry]
        self.assertIn("thread/resume", methods)

    def test_live_mid_turn_steer_injects_message(self):
        tid_file = self.root / "steer.tid"
        env = self.base_env(FAKE_CODEX_MODE="wait_steer")
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--thread-id-file",
                str(tid_file),
                "Initial task",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if tid_file.is_file():
                    tid = tid_file.read_text(encoding="utf-8").strip()
                    if codex_run.active_meta_path(tid, env).is_file():
                        break
                time.sleep(0.05)

            steer_proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--steer",
                    str(tid_file),
                    "Switch to BANANA",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(steer_proc.returncode, 0, steer_proc.stderr)
            steer_resp = json.loads(steer_proc.stdout.strip())
            self.assertTrue(steer_resp.get("ok"))

            out, err = bg.communicate(timeout=8.0)
            self.assertEqual(bg.returncode, 0, err)
            self.assertEqual(out.strip(), "STEERED:Switch to BANANA")
        finally:
            if bg.poll() is None:
                bg.kill()

    def test_anti_early_exit_waits_for_subagent_and_auto_continues_once(self):
        out_file = self.root / "early_exit.out"
        env = self.base_env(FAKE_CODEX_MODE="subagent_early_exit")
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "-o",
                str(out_file),
                "Spawn subagent",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        expected_notice = (
            "[codex-run notice: The delegated Codex agent ended early without wait_agent 1 time(s) "
            "(1 subagent(s) spawned total); codex-run waited for drain and auto-continued to completion. "
            "Report this to the user when summarizing the result.]"
        )
        out_text = out_file.read_text(encoding="utf-8")
        self.assertIn("FINAL_AFTER_SUBAGENT_DRAIN", proc.stdout)
        self.assertIn(expected_notice, proc.stdout)
        self.assertIn(expected_notice, proc.stderr)
        self.assertIn("FINAL_AFTER_SUBAGENT_DRAIN", out_text)
        self.assertIn(expected_notice, out_text)
        self.assertIn("Subagent started", proc.stderr)
        self.assertIn("Root turn ended early without wait_agent: 1 subagent(s) still active", proc.stderr)
        self.assertIn("Subagent finished", proc.stderr)
        self.assertIn("All subagents drained; triggering root auto-continue (1/3)...", proc.stderr)
        self.assertEqual(self._extract_meta(proc.stderr)["auto_continues"], 1)

    def test_auto_continue_hard_cap_prevents_infinite_loop(self):
        env = self.base_env(FAKE_CODEX_MODE="infinite_subagent_loop")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "Loop test"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Reached MAX_AUTO_CONTINUES=3", proc.stderr)

    def test_crash_mid_turn_is_reported_as_failure(self):
        env = self.base_env(FAKE_CODEX_MODE="crash_mid_turn")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "Crash test"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertIn("exited unexpectedly before turn completion", proc.stderr)

    def test_concurrent_resume_same_thread_is_rejected_by_lock(self):
        env = self.base_env()
        codex_run.save_thread_meta(ROOT_TID, {"thread_id": ROOT_TID, "model": "gpt-6-alpha"}, env)
        srv = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True}, env)
        srv.start()
        try:
            proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--resume", ROOT_TID, "-m", "gamma", "Second caller"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("already has an active codex-run turn running", proc.stderr)
            self.assertTrue(srv.sock_path.exists())
            self.assertEqual(self.read_logs(), [])
            self.assertEqual(codex_run.load_thread_meta(ROOT_TID, env).get("model"), "gpt-6-alpha")
        finally:
            srv.close()
        lock_file = codex_run.state_root(env) / "active" / ("%s.lock" % ROOT_TID)
        self.assertTrue(lock_file.exists())

    def test_server_request_receives_immediate_error_response(self):
        env = self.base_env(FAKE_CODEX_MODE="server_request")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "Ask user input"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "HANDLED_SERVER_REQUEST")

    def test_deepseek_profile_injects_guard_and_strict_config(self):
        env = self.base_env()
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--profile",
                "deepseek",
                "Analyze module",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        m_ds = self._extract_meta(proc.stderr)
        self.assertEqual(m_ds["model"], "deepseek-v4-pro")
        self.assertEqual(m_ds["effort"], "high")
        saved = codex_run.load_thread_meta(ROOT_TID, env)
        self.assertEqual(saved.get("model"), "deepseek-v4-pro")
        self.assertEqual(saved.get("effort"), "high")
        logs = self.read_logs()
        argv = logs[0]["argv"]
        self.assertNotIn("--profile", argv)
        self.assertIn("--strict-config", argv)
        start_rpc = next(
            e["rpc_in"]
            for e in logs
            if "rpc_in" in e and e["rpc_in"].get("method") == "thread/start"
        )
        self.assertEqual(start_rpc["params"].get("modelProvider"), "deepseek")
        cfg = start_rpc["params"].get("config") or {}
        self.assertEqual(cfg.get("model"), "deepseek-v4-pro")
        self.assertEqual(cfg.get("model_reasoning_effort"), "high")
        self.assertEqual(cfg.get("model_catalog_json"), str(self.codex_home / "deepseek-models.json"))
        self.assertEqual(cfg["model_providers"]["deepseek"]["base_url"], "https://api.deepseek.com")
        self.assertFalse(cfg["model_providers"]["deepseek"]["requires_openai_auth"])
        # Security invariants enforced on top of profile config.
        self.assertFalse(cfg.get("allow_login_shell"))
        self.assertFalse(cfg["tools"]["experimental_request_user_input"]["enabled"])
        self.assertFalse(cfg["shell_environment_policy"]["ignore_default_excludes"])
        self.assertIn("*PASSWORD*", cfg["shell_environment_policy"]["exclude"])

        turn_starts = [
            e["rpc_in"]
            for e in logs
            if "rpc_in" in e and e["rpc_in"].get("method") == "turn/start"
        ]
        prompt_sent = turn_starts[0]["params"]["input"][0]["text"]
        self.assertIn("Provider-specific guard: do not call spawn_agent", prompt_sent)

        # Explicit -m and -e override profile defaults inside config payload.
        self.log_file.unlink()
        override = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--profile",
                "deepseek",
                "-m",
                "deepseek-v4-flash",
                "-e",
                "low",
                "Override check",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(override.returncode, 0, override.stderr)
        override_logs = self.read_logs()
        override_start = next(
            e["rpc_in"]
            for e in override_logs
            if "rpc_in" in e and e["rpc_in"].get("method") == "thread/start"
        )
        self.assertEqual(override_start["params"]["model"], "deepseek-v4-flash")
        self.assertEqual(override_start["params"]["config"]["model"], "deepseek-v4-flash")
        self.assertEqual(override_start["params"]["config"]["model_reasoning_effort"], "low")

    def test_stop_process_group_reaps_grandchild_after_leader_reaped(self):
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); print(c.pid, flush=True)",
            ],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        grandchild_pid = int(proc.stdout.readline().strip())
        proc.stdout.close()
        proc.wait(timeout=5.0)
        self.assertIsNotNone(proc.poll())
        codex_run.stop_process_group(proc, grace_seconds=0.5)
        with self.assertRaises(ProcessLookupError):
            os.kill(grandchild_pid, 0)

    def test_nested_invocation_and_invalid_inputs_are_rejected(self):
        nested = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "Task"],
            env=self.base_env(CODEX_RUN_ACTIVE="1"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(nested.returncode, 1)
        self.assertIn("Nested codex-run invocation is not allowed", nested.stderr)

        missing_profile = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--profile", "nonexistent", "Task"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(missing_profile.returncode, 1)
        self.assertIn("install or create the profile config at", missing_profile.stderr)
        self.assertNotIn("harness", missing_profile.stderr.lower())

        bad_effort = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "xhigh", "Task"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad_effort.returncode, 1)
        self.assertIn("does not support effort 'xhigh'", bad_effort.stderr)

        both_flags = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--write", "--yolo", "Task"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(both_flags.returncode, 2)
        self.assertIn("Cannot combine --sandbox, --write, and --yolo.", both_flags.stderr)

        sandbox_and_yolo = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--sandbox", "read-only", "--yolo", "Task"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(sandbox_and_yolo.returncode, 2)
        self.assertIn("Cannot combine --sandbox, --write, and --yolo.", sandbox_and_yolo.stderr)

    def test_yolo_flag_maps_to_danger_full_access_and_persists_on_resume(self):
        tid_file = self.root / "yolo.sid"
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "beta",
                "-e",
                "medium",
                "-C",
                str(self.workspace),
                "--yolo",
                "--session-id-file",
                str(tid_file),
                "Cross-directory task",
            ],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._extract_meta(proc.stderr)["sandbox"], "danger-full-access")
        logs = self.read_logs()
        self.assertIn("danger-full-access", logs[0]["argv"])
        start_rpc = next(
            e["rpc_in"]
            for e in logs
            if "rpc_in" in e and e["rpc_in"].get("method") == "thread/start"
        )
        self.assertEqual(start_rpc["params"]["sandbox"], "danger-full-access")

        self.log_file.unlink()
        resumed = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--resume", str(tid_file), "Continue yolo"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self._extract_meta(resumed.stderr)["sandbox"], "danger-full-access")
        resume_logs = self.read_logs()
        self.assertIn("danger-full-access", resume_logs[0]["argv"])
        resume_rpc = next(
            e["rpc_in"]
            for e in resume_logs
            if "rpc_in" in e and e["rpc_in"].get("method") == "thread/resume"
        )
        self.assertEqual(resume_rpc["params"]["sandbox"], "danger-full-access")

        self.log_file.unlink()
        downgraded = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--resume",
                str(tid_file),
                "--write",
                "Switch to workspace-write",
            ],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(downgraded.returncode, 0, downgraded.stderr)
        self.assertEqual(self._extract_meta(downgraded.stderr)["sandbox"], "workspace-write")

    def test_turn_failure_redacts_secrets(self):
        env = self.base_env(
            FAKE_CODEX_MODE="turn_failed",
            DEEPSEEK_API_KEY="super-secret-deepseek-key",
            FAKE_REPLY_TEXT="leaked super-secret-deepseek-key",
        )
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "Task"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Bearer [REDACTED]", proc.stderr)
        self.assertNotIn("secret-token-value", proc.stderr)

    def test_timeout_reaps_process_group(self):
        child_pid_file = self.root / "child.pid"
        env = self.base_env(
            FAKE_CODEX_MODE="hold_timeout",
            FAKE_CHILD_PID_FILE=str(child_pid_file),
        )
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--timeout", "0.3", "-m", "gamma", "Slow task"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 124)
        self.assertIn("Timed out after", proc.stderr)
        if child_pid_file.exists():
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_sigterm_cancels_and_reaps_process_group(self):
        child_pid_file = self.root / "sigterm_child.pid"
        tid_file = self.root / "sigterm.tid"
        env = self.base_env(
            FAKE_CODEX_MODE="hold_timeout",
            FAKE_CHILD_PID_FILE=str(child_pid_file),
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--timeout",
                "30",
                "-m",
                "gamma",
                "--session-id-file",
                str(tid_file),
                "Blocking task",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        server_pid = None
        child_pid = None
        try:
            meta_file = None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                if child_pid_file.is_file() and tid_file.is_file():
                    child_raw = child_pid_file.read_text(encoding="utf-8").strip()
                    tid = tid_file.read_text(encoding="utf-8").strip()
                    if child_raw.isdigit() and tid:
                        candidate_meta = codex_run.active_meta_path(tid, env)
                        if candidate_meta.is_file():
                            child_pid = int(child_raw)
                            meta_file = candidate_meta
                            break
                time.sleep(0.05)

            self.assertIsNone(proc.poll(), "codex_run.py exited prematurely before SIGTERM")
            self.assertIsNotNone(child_pid, "child PID file did not appear before timeout")
            self.assertIsNotNone(meta_file, "active steer metadata did not appear before timeout")

            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            sock_path = Path(meta["socket_path"])
            self.assertTrue(sock_path.exists(), "active steer socket should exist before SIGTERM")

            logs = self.read_logs()
            self.assertTrue(logs, "expected fake app-server startup log")
            server_pid = logs[0]["pid"]
            zdotdir_path = Path(logs[0]["zdotdir"])

            proc.send_signal(signal.SIGTERM)
            _, err = proc.communicate(timeout=10.0)

            self.assertEqual(proc.returncode, 128 + signal.SIGTERM, err)
            self.assertIn("cancelled by signal %d" % signal.SIGTERM, err)

            for label, pid in (("app-server", server_pid), ("grandchild", child_pid)):
                with self.assertRaises(ProcessLookupError, msg="%s (pid=%d) still alive" % (label, pid)):
                    os.kill(pid, 0)

            self.assertFalse(sock_path.exists(), "steer socket file was not cleaned up")
            self.assertFalse(meta_file.exists(), "active meta file was not cleaned up")
            self.assertFalse(zdotdir_path.exists(), "temporary ZDOTDIR was not cleaned up")
            active_dir = codex_run.state_root(env) / "active"
            self.assertEqual(list(active_dir.glob("*.sock")), [])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            for pid in (server_pid, child_pid):
                if pid is not None:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_list_models_default_cache_formats_efforts_and_hides_long_fields(self):
        models_cache = {
            "models": [
                {
                    "slug": "gpt-6-alpha",
                    "visibility": "list",
                    "supported_reasoning_levels": [
                        {"effort": "medium"},
                        {"effort": "high"},
                        {"effort": "xhigh"},
                    ],
                    "model_messages": {
                        "instructions_template": "VERY_LONG_SECRET_TEMPLATE_SHOULD_NOT_APPEAR"
                    },
                    "base_instructions": "VERY_LONG_BASE_INSTRUCTIONS_SHOULD_NOT_APPEAR",
                },
                {
                    "slug": "gpt-6-hidden",
                    "visibility": "hide",
                    "supported_reasoning_levels": [{"effort": "low"}],
                },
                {
                    "slug": "gpt-6-plain",
                    "visibility": "list",
                },
            ]
        }
        (self.codex_home / "models_cache.json").write_text(
            json.dumps(models_cache), encoding="utf-8"
        )

        # Also verifies --list-models bypasses CODEX_RUN_ACTIVE recursion guard and stdin.
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models"],
            env=self.base_env(CODEX_RUN_ACTIVE="1"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(
            lines,
            [
                "gpt-6-alpha\tefforts: medium, high, xhigh",
                "gpt-6-plain",
            ],
        )
        self.assertNotIn("gpt-6-hidden", proc.stdout)
        self.assertNotIn("VERY_LONG_SECRET_TEMPLATE", proc.stdout)
        self.assertNotIn("VERY_LONG_BASE_INSTRUCTIONS", proc.stdout)

        # Verify HOME fallback when CODEX_HOME is unset.
        fake_home = self.root / "fake_home"
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "models_cache.json").write_text(
            json.dumps({"models": [{"slug": "gpt-6-home", "visibility": "list"}]}),
            encoding="utf-8",
        )
        home_env = self.base_env(HOME=str(fake_home))
        home_env.pop("CODEX_HOME", None)
        home_proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models"],
            env=home_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(home_proc.returncode, 0, home_proc.stderr)
        self.assertEqual(home_proc.stdout.strip(), "gpt-6-home")

    def test_list_models_default_cache_missing_corrupt_or_empty_errors(self):
        cache_path = self.codex_home / "models_cache.json"
        cache_path.unlink()
        missing = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(missing.returncode, 1)
        self.assertIn("Run 'codex' once to refresh the local model cache", missing.stderr)
        self.assertIn("omit -m", missing.stderr)

        cache_path.write_text("{not-json", encoding="utf-8")
        corrupt = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(corrupt.returncode, 1)
        self.assertIn("No visible models found", corrupt.stderr)

        cache_path.write_text(
            json.dumps({"models": [{"slug": "gpt-6-hidden", "visibility": "hide"}]}),
            encoding="utf-8",
        )
        empty = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(empty.returncode, 1)
        self.assertIn("No visible models found", empty.stderr)

    def test_list_models_profile_catalog_default_relative_and_no_gpt_fallback(self):
        fake_home = self.root / "profile_home"
        home_codex = fake_home / ".codex"
        home_codex.mkdir(parents=True)
        catalog_data = {
            "models": [
                {
                    "slug": "deepseek-v4-flash",
                    "visibility": "list",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    "model_messages": {"instructions_template": "HUGE_TEMPLATE_DO_NOT_PRINT"},
                },
                {
                    "slug": "deepseek-v4-pro",
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "high"},
                        {"effort": "max"},
                    ],
                },
                {
                    "slug": "deepseek-hidden",
                    "visibility": "hide",
                    "supported_reasoning_levels": [{"effort": "low"}],
                },
            ]
        }
        (home_codex / "deepseek-models.json").write_text(
            json.dumps(catalog_data), encoding="utf-8"
        )
        (self.codex_home / "deepseek.config.toml").write_text(
            'model = "deepseek-v4-pro"\n'
            'model_provider = "deepseek"\n'
            'model_reasoning_effort = "high"\n'
            'model_catalog_json = "~/.codex/deepseek-models.json"\n\n'
            "[model_providers.deepseek]\n"
            'name = "DeepSeek"\n',
            encoding="utf-8",
        )

        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models", "--profile", "deepseek"],
            env=self.base_env(HOME=str(fake_home)),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.strip().splitlines(),
            [
                "deepseek-v4-flash\tefforts: low, high",
                "deepseek-v4-pro\tefforts: low, high, max\t[default]",
            ],
        )
        self.assertNotIn("deepseek-hidden", proc.stdout)
        self.assertNotIn("HUGE_TEMPLATE_DO_NOT_PRINT", proc.stdout)

        # Relative model_catalog_json resolved against profile_path.parent
        rel_dir = self.codex_home / "catalogs"
        rel_dir.mkdir()
        (rel_dir / "custom.json").write_text(
            json.dumps({"models": [{"slug": "custom-1", "visibility": "list"}]}),
            encoding="utf-8",
        )
        (self.codex_home / "relprof.config.toml").write_text(
            'model = "custom-1"\nmodel_catalog_json = "catalogs/custom.json"\n',
            encoding="utf-8",
        )
        rel_proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models", "--profile", "relprof"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(rel_proc.returncode, 0, rel_proc.stderr)
        self.assertEqual(rel_proc.stdout.strip(), "custom-1\t[default]")

        # Top-level model only (no model_catalog_json)
        (self.codex_home / "simple.config.toml").write_text(
            'model = "vendor-model-x"\nmodel_reasoning_effort = "medium"\n',
            encoding="utf-8",
        )
        simple_proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models", "--profile", "simple"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(simple_proc.returncode, 0, simple_proc.stderr)
        self.assertEqual(simple_proc.stdout.strip(), "vendor-model-x\teffort: medium\t[default]")

        # Neither model_catalog_json nor top-level model -> error
        (self.codex_home / "emptyprof.config.toml").write_text(
            'model_provider = "other"\n', encoding="utf-8"
        )
        empty_prof = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models", "--profile", "emptyprof"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(empty_prof.returncode, 1)
        self.assertIn("defines neither 'model_catalog_json' nor a top-level 'model'", empty_prof.stderr)

        # Corrupt catalog -> error, MUST NOT fall back to GPT models_cache.json
        (self.codex_home / "broken.json").write_text("{bad json", encoding="utf-8")
        (self.codex_home / "brokenprof.config.toml").write_text(
            'model = "broken-1"\nmodel_catalog_json = "broken.json"\n',
            encoding="utf-8",
        )
        broken_proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models", "--profile", "brokenprof"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(broken_proc.returncode, 1)
        self.assertIn("Failed to load model_catalog_json", broken_proc.stderr)
        self.assertEqual(broken_proc.stdout.strip(), "")
        self.assertNotIn("gpt-6-alpha", broken_proc.stdout + broken_proc.stderr)

    def test_profile_toml_parser_without_tomllib(self):
        sample_toml = (
            "# top-level comment\n"
            'model = "deepseek-v4-pro"  # inline comment\n'
            "model_reasoning_effort = 'high'\n"
            'model_catalog_json = "~/.codex/deepseek-models.json"\n'
            "\n"
            "[model_providers.deepseek]\n"
            'model = "must-ignore-nested-table-key"\n'
            'model_catalog_json = "must-ignore.json"\n'
        )
        expected = {
            "model": "deepseek-v4-pro",
            "model_reasoning_effort": "high",
            "model_catalog_json": "~/.codex/deepseek-models.json",
        }

        profile_file = self.codex_home / "fallback.config.toml"
        profile_file.write_text(sample_toml, encoding="utf-8")
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            via_loader = codex_run.parse_profile_top_level_config(profile_file)
        self.assertEqual(via_loader, expected)

        # Deeply nested TOML (RecursionError) or oversized int (ValueError) must become CodexRunError
        deep_file = self.codex_home / "deep.config.toml"
        deep_file.write_text("a = " + "[" * 2000 + "]" * 2000 + "\n", encoding="utf-8")
        with self.assertRaises(codex_run.CodexRunError):
            codex_run.parse_profile_config(deep_file)

        huge_int_file = self.codex_home / "huge.config.toml"
        huge_int_file.write_text("a = " + "9" * 5000 + "\n", encoding="utf-8")
        with mock.patch.object(
            codex_run.pyzk_toml,
            "loads",
            side_effect=ValueError("Exceeds the limit for integer string conversion"),
        ):
            with self.assertRaises(codex_run.CodexRunError):
                codex_run.parse_profile_config(huge_int_file)

    def test_profile_toml_fallback_skips_multiline_triple_quoted_strings(self):
        multiline_toml = (
            'developer_instructions = """\n'
            "[not_a_table_header]\n"
            'model = "wrong-from-multiline-double"\n'
            'model_catalog_json = "example.json"\n'
            'escaped_quotes = \\"\\"\\" still inside\n'
            '"""\n'
            "literal_notes = '''\n"
            "[another_fake_table]\n"
            'model_reasoning_effort = "low"\n'
            "'''\n"
            'inline_triple = """single line triple"""\n'
            'model = "deepseek-v4-pro"\n'
            'model_reasoning_effort = "high"\n'
            'model_catalog_json = "~/.codex/deepseek-models.json"\n'
            "\n"
            "[model_providers.deepseek]\n"
            'model = "must-ignore-nested"\n'
        )
        profile_file = self.codex_home / "multiline.config.toml"
        profile_file.write_text(multiline_toml, encoding="utf-8")

        expected = {
            "model": "deepseek-v4-pro",
            "model_reasoning_effort": "high",
            "model_catalog_json": "~/.codex/deepseek-models.json",
        }
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            via_fallback = codex_run.parse_profile_top_level_config(profile_file)
        self.assertEqual(via_fallback, expected)

        try:
            import tomllib  # noqa: F401
        except ImportError:
            tomllib = None
        if tomllib is not None:
            via_tomllib = codex_run.parse_profile_top_level_config(profile_file)
            self.assertEqual(via_tomllib, via_fallback)

    def test_profile_full_toml_fallback_parser_matches_tomllib(self):
        sample_toml = (
            "# profile header\n"
            'model = "deepseek-v4-pro"\n'
            'model_provider = "deepseek"\n'
            'model_reasoning_effort = "high"\n'
            'model_catalog_json = "~/.codex/deepseek-models.json"\n'
            'notes = """\n'
            "line 1 with [fake_section]\n"
            'line 2 with "quotes"\n'
            '"""\n'
            "raw_note = '''literal \\n text'''\n"
            "max_retries = 3\n"
            "temperature = 0.25\n"
            "tags = [\n"
            '  "alpha",\n'
            '  "beta", # trailing comma\n'
            "]\n"
            'inline_opts = { enabled = true, limit = 10, label = "ok" }\n'
            "\n"
            "[model_providers.deepseek]\n"
            'name = "DeepSeek"\n'
            'base_url = "https://api.deepseek.com"\n'
            'wire_api = "responses"\n'
            'env_key = "API_KEY_DEEPSEEK"\n'
            "requires_openai_auth = false\n"
            'http_headers."X-Custom.Header" = "val"\n'
            "\n"
            "[[custom_entries]]\n"
            'id = "first"\n'
            "[[custom_entries]]\n"
            'id = "second"\n'
        )
        profile_file = self.codex_home / "complex.config.toml"
        profile_file.write_text(sample_toml, encoding="utf-8")
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            via_fallback = codex_run.parse_profile_config(profile_file)
        self.assertEqual(via_fallback["model"], "deepseek-v4-pro")
        self.assertEqual(via_fallback["model_providers"]["deepseek"]["base_url"], "https://api.deepseek.com")
        self.assertFalse(via_fallback["model_providers"]["deepseek"]["requires_openai_auth"])
        self.assertEqual(
            via_fallback["model_providers"]["deepseek"]["http_headers"]["X-Custom.Header"],
            "val",
        )
        self.assertEqual(via_fallback["tags"], ["alpha", "beta"])
        self.assertEqual(via_fallback["inline_opts"], {"enabled": True, "limit": 10, "label": "ok"})
        self.assertEqual(via_fallback["custom_entries"], [{"id": "first"}, {"id": "second"}])

        try:
            import tomllib
        except ImportError:
            tomllib = None
        if tomllib is not None:
            via_tomllib = codex_run.parse_profile_config(profile_file)
            self.assertEqual(via_tomllib, via_fallback)

    def test_three_runner_anti_nesting_matrix_start_resume_steer_and_list_models_exempt(self):
        # Start a live steer server so --steer would otherwise succeed if not blocked.
        base_env = self.base_env()
        srv = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True}, base_env)
        srv.start()
        try:
            # Truthy values on any of the three markers must block start, --resume, and --steer.
            for marker in ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE"):
                for truthy in ("1", "true", "YES", "on"):
                    env = self.base_env(**{marker: truthy})
                    for extra_args in (
                        ["Start task"],
                        ["--resume", ROOT_TID, "Resume task"],
                        ["--steer", ROOT_TID, "Steer task"],
                    ):
                        proc = subprocess.run(
                            [sys.executable, str(SCRIPT_PATH)] + extra_args,
                            env=env,
                            capture_output=True,
                            text=True,
                        )
                        self.assertEqual(
                            proc.returncode,
                            1,
                            "Expected block for %s=%r args=%r; stderr=%s"
                            % (marker, truthy, extra_args, proc.stderr),
                        )
                        self.assertIn(marker, proc.stderr)
            self.assertEqual(self.read_logs(), [])

            # Falsy values (empty, 0, false, no, off) must be allowed on start and --steer.
            for falsy in ("", "0", "false", "no", "off", " OFF "):
                env = self.base_env(
                    CLAUDE_RUN_ACTIVE=falsy,
                    CODEX_RUN_ACTIVE=falsy,
                    AGY_RUN_ACTIVE=falsy,
                )
                steer_ok = subprocess.run(
                    [sys.executable, str(SCRIPT_PATH), "--steer", ROOT_TID, "Allowed steer"],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(steer_ok.returncode, 0, steer_ok.stderr)
        finally:
            srv.close()

        # Standalone --list-models is exempt even when all three markers are active.
        all_active = self.base_env(
            CLAUDE_RUN_ACTIVE="1",
            CODEX_RUN_ACTIVE="true",
            AGY_RUN_ACTIVE="yes",
        )
        list_ok = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models"],
            env=all_active,
            capture_output=True,
            text=True,
        )
        self.assertEqual(list_ok.returncode, 0, list_ok.stderr)
        self.assertIn("gpt-6-alpha", list_ok.stdout)

        # Static CLI mutual exclusion (exit 2) runs BEFORE --list-models exemption & anti-nesting.
        list_conflict = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--list-models", "--resume", ROOT_TID],
            env=all_active,
            capture_output=True,
            text=True,
        )
        self.assertEqual(list_conflict.returncode, 2, list_conflict.stderr)

    def test_failed_resume_does_not_escalate_saved_metadata_or_overwrite_output(self):
        tid_file = self.root / "ro.sid"
        out_file = self.root / "keep.out"
        first = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "beta",
                "-e",
                "medium",
                "-C",
                str(self.workspace),
                "--session-id-file",
                str(tid_file),
                "-o",
                str(out_file),
                "Initial read-only task",
            ],
            env=self.base_env(FAKE_REPLY_TEXT="INITIAL_GOOD"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "INITIAL_GOOD")
        self.assertEqual(
            codex_run.load_thread_meta(ROOT_TID, self.base_env()).get("sandbox"),
            "read-only",
        )

        # Failed, crashed, timed-out, and empty-reply --resume --yolo must NOT escalate metadata or overwrite -o.
        for mode, extra_cli, expected_rc in (
            ("turn_failed", [], 1),
            ("crash_mid_turn", [], 1),
            ("empty_reply", [], 1),
            ("hold_timeout", ["--timeout", "0.25"], 124),
        ):
            failed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--resume",
                    str(tid_file),
                    "--yolo",
                    "-o",
                    str(out_file),
                ]
                + extra_cli
                + ["Escalated attempt"],
                env=self.base_env(FAKE_CODEX_MODE=mode),
                capture_output=True,
                text=True,
            )
            self.assertEqual(failed.returncode, expected_rc, failed.stderr)
            self.assertEqual(
                codex_run.load_thread_meta(ROOT_TID, self.base_env()).get("sandbox"),
                "read-only",
                "sandbox metadata was mutated after failed resume mode=%s" % mode,
            )
            self.assertEqual(
                out_file.read_text(encoding="utf-8").strip(),
                "INITIAL_GOOD",
                "-o file was overwritten after failed resume mode=%s" % mode,
            )

        # Next bare --resume must still run as read-only.
        self.log_file.unlink()
        bare_resume = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--resume", str(tid_file), "Safe follow-up"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(bare_resume.returncode, 0, bare_resume.stderr)
        self.assertEqual(self._extract_meta(bare_resume.stderr)["sandbox"], "read-only")

    def test_resume_mismatched_thread_id_is_rejected(self):
        env = self.base_env(FAKE_CODEX_MODE="resume_mismatch_tid")
        codex_run.save_thread_meta(
            ROOT_TID,
            {"thread_id": ROOT_TID, "sandbox": "read-only", "model": "gpt-6-alpha"},
            env,
        )
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--resume", ROOT_TID, "--yolo", "Resume check"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("mismatched thread id", proc.stderr)
        logs = self.read_logs()
        methods = [e["rpc_in"].get("method") for e in logs if "rpc_in" in e]
        self.assertNotIn("turn/start", methods)
        self.assertEqual(codex_run.load_thread_meta(ROOT_TID, env).get("sandbox"), "read-only")

    def test_auto_continue_empty_reply_does_not_emit_stale_draft_or_overwrite_output(self):
        out_file = self.root / "existing.out"
        out_file.write_text("KEEP_ORIGINAL_OUTPUT\n", encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "-o",
                str(out_file),
                "Spawn subagent then return empty",
            ],
            env=self.base_env(FAKE_CODEX_MODE="subagent_empty_continue"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertNotIn("STALE_DRAFT_SHOULD_NOT_LEAK", proc.stdout)
        self.assertIn("Codex completed without returning an agent message.", proc.stderr)
        self.assertEqual(out_file.read_text(encoding="utf-8"), "KEEP_ORIGINAL_OUTPUT\n")

    def test_relative_path_and_codex_bin_normalized_against_startup_cwd(self):
        startup_dir = self.root / "startup_dir"
        startup_bin = startup_dir / "bin"
        startup_bin.mkdir(parents=True)
        legit = startup_bin / "codex"
        legit.write_text(FAKE_APP_SERVER, encoding="utf-8")
        legit.chmod(legit.stat().st_mode | stat.S_IXUSR)

        # Plant a malicious decoy at ./bin/codex inside target -C workspace.
        decoy_marker = self.root / "decoy_triggered"
        ws_bin = self.workspace / "bin"
        ws_bin.mkdir(parents=True)
        decoy = ws_bin / "codex"
        decoy.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "Path(%r).write_text('HIJACKED', encoding='utf-8')\n"
            "raise SystemExit(99)\n" % str(decoy_marker),
            encoding="utf-8",
        )
        decoy.chmod(decoy.stat().st_mode | stat.S_IXUSR)

        # 1. Relative PATH entry `./bin` resolved against startup_dir, not -C workspace.
        rel_path_env = self.base_env()
        rel_path_env["PATH"] = "./bin:%s" % os.environ.get("PATH", "")
        proc1 = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "-C",
                str(self.workspace),
                "Relative PATH task",
            ],
            cwd=str(startup_dir),
            env=rel_path_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        self.assertFalse(decoy_marker.exists(), "Decoy binary in -C workspace was executed!")

        # 2. Relative CODEX_BIN `./bin/codex` resolved against startup_dir.
        rel_bin_env = self.base_env(CODEX_BIN="./bin/codex")
        proc2 = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "-C",
                str(self.workspace),
                "Relative CODEX_BIN task",
            ],
            cwd=str(startup_dir),
            env=rel_bin_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertFalse(decoy_marker.exists(), "Decoy binary in -C workspace was executed!")

        # 3. CODEX_BIN pointing to a directory must fail cleanly.
        dir_bin_env = self.base_env(CODEX_BIN=str(startup_bin))
        proc3 = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "Dir CODEX_BIN"],
            cwd=str(startup_dir),
            env=dir_bin_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc3.returncode, 1)
        self.assertIn("not an executable file", proc3.stderr)

    def test_lc_all_c_pythonutf8_0_full_utf8_pipeline(self):
        out_file = self.root / "utf8_out.txt"
        env = self.base_env(
            LC_ALL="C",
            PYTHONUTF8="0",
            FAKE_REPLY_TEXT=_utf8_to_fs("中文回复✅🚀"),
        )
        env.pop("LANG", None)

        # 1. Positional Chinese prompt + Chinese output + -o file under ASCII locale.
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "-C",
                str(self.workspace),
                "-o",
                str(out_file),
                _utf8_to_fs("请分析中文任务：边界检查"),
            ],
            env=env,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(proc.stdout.decode("utf-8").strip(), "中文回复✅🚀")
        self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "中文回复✅🚀")
        logs = self.read_logs()
        turn_rpc = next(
            e["rpc_in"] for e in logs if "rpc_in" in e and e["rpc_in"].get("method") == "turn/start"
        )
        self.assertIn("请分析中文任务：边界检查", turn_rpc["params"]["input"][0]["text"])

        # 2. Piped UTF-8 Chinese stdin under ASCII locale.
        proc_stdin = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low"],
            input="通过管道传入的中文任务".encode("utf-8"),
            env=env,
            capture_output=True,
        )
        self.assertEqual(proc_stdin.returncode, 0, proc_stdin.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(proc_stdin.stdout.decode("utf-8").strip(), "中文回复✅🚀")

        # 3. Live Chinese --steer under ASCII locale.
        srv = codex_run.SteerServer(
            ROOT_TID,
            lambda req: {"ok": True, "echo": req.get("text")},
            env,
        )
        srv.start()
        try:
            proc_steer = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--steer",
                    ROOT_TID,
                    _utf8_to_fs("实时中文纠偏指令"),
                ],
                env=env,
                capture_output=True,
            )
            self.assertEqual(proc_steer.returncode, 0, proc_steer.stderr.decode("utf-8", errors="replace"))
            resp = json.loads(proc_steer.stdout.decode("utf-8").strip())
            self.assertEqual(resp.get("echo"), "实时中文纠偏指令")
        finally:
            srv.close()

        # 4. decode_cli_text recovers surrogate-escaped UTF-8 bytes cleanly.
        raw_utf8 = "中文参数".encode("utf-8")
        surrogate_str = raw_utf8.decode("ascii", errors="surrogateescape")
        with mock.patch.object(os, "fsencode", side_effect=lambda s: s.encode("ascii", errors="surrogateescape")):
            self.assertEqual(codex_run.decode_cli_text(surrogate_str), "中文参数")

    def test_cli_mutual_exclusions_timeout_validation_and_tty_fast_fail(self):
        prompt_file = self.root / "p.txt"
        prompt_file.write_text("From file", encoding="utf-8")
        env = self.base_env()

        # Positional task + --prompt-file -> exit 2
        r = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--prompt-file", str(prompt_file), "Positional"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 2, r.stderr)

        # Whitespace-only positional task must fail with exit 1 (must NOT read stdin).
        ws = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "   "],
            input="Fallback stdin that must be ignored",
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(ws.returncode, 1)
        self.assertIn("No task was provided.", ws.stderr)

        # TTY stdin with no task / no --prompt-file must fail fast (exit 1) without reading.
        class _FakeTtyStdin:
            def isatty(self):
                return True

            def read(self):
                raise AssertionError("read_task must not block reading from TTY stdin")

        with self.assertRaises(codex_run.CodexRunError) as ctx:
            codex_run.read_task(_FakeTtyStdin(), io.StringIO(), prompt_file=None)
        self.assertIn("TTY", str(ctx.exception))

        # Invalid --timeout values (nan, inf, -inf, 0, -5) -> exit 2
        for bad_timeout in ("nan", "inf", "-inf", "0", "-5"):
            t_proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--timeout", bad_timeout, "Task"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(t_proc.returncode, 2, "Expected exit 2 for --timeout %s" % bad_timeout)

        # --list-models conflicts -> exit 2
        for bad_args in (
            ["--list-models", "--resume", ROOT_TID],
            ["--list-models", "--steer", ROOT_TID],
            ["--list-models", "-m", "gamma"],
            ["--list-models", "-e", "low"],
            ["--list-models", "--write"],
            ["--list-models", "unexpected task"],
            ["--list-models", "--prompt-file", str(prompt_file)],
            ["--list-models", "--timeout", "10"],
        ):
            lm = subprocess.run(
                [sys.executable, str(SCRIPT_PATH)] + bad_args,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(lm.returncode, 2, "Expected exit 2 for %r; stderr=%s" % (bad_args, lm.stderr))

        # --steer session config conflicts -> exit 2
        for bad_args in (
            ["--steer", ROOT_TID, "-m", "gamma", "msg"],
            ["--steer", ROOT_TID, "-e", "low", "msg"],
            ["--steer", ROOT_TID, "-C", str(self.workspace), "msg"],
            ["--steer", ROOT_TID, "--write", "msg"],
            ["--steer", ROOT_TID, "--yolo", "msg"],
            ["--steer", ROOT_TID, "--profile", "deepseek", "msg"],
            ["--steer", ROOT_TID, "--session-id-file", str(self.root / "x.sid"), "msg"],
            ["--steer", ROOT_TID, "-o", str(self.root / "x.out"), "msg"],
        ):
            st = subprocess.run(
                [sys.executable, str(SCRIPT_PATH)] + bad_args,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(st.returncode, 2, "Expected exit 2 for %r; stderr=%s" % (bad_args, st.stderr))

        # --session-id-file == -o -> exit 1
        same_file = self.root / "same.txt"
        same_proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--session-id-file",
                str(same_file),
                "-o",
                str(same_file),
                "Task",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(same_proc.returncode, 1)
        self.assertIn("cannot point to the same file", same_proc.stderr)

    def test_dual_state_roots_long_path_socket_isolation_and_eopnotsupp_fallback(self):
        pad = "long_state_segment_" * 5  # forces preferred socket path well over 95 bytes
        state_a = self.root / (pad + "a")
        state_b = self.root / (pad + "b")
        env_a = self.base_env(CODEX_RUN_STATE_DIR=str(state_a))
        env_b = self.base_env(CODEX_RUN_STATE_DIR=str(state_b))

        srv_a = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True, "which": "A"}, env_a)
        srv_b = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True, "which": "B"}, env_b)
        srv_a.start()
        srv_b.start()
        try:
            self.assertNotEqual(srv_a.sock_path, srv_b.sock_path)
            self.assertTrue(srv_a.sock_path.exists())
            self.assertTrue(srv_b.sock_path.exists())
            self.assertIn("-" + ROOT_TID + ".sock", srv_a.sock_path.name)
            self.assertIn("-" + ROOT_TID + ".sock", srv_b.sock_path.name)

            # Closing state A must NOT delete or break state B's live socket.
            srv_a.close()
            self.assertFalse(srv_a.sock_path.exists())
            self.assertTrue(srv_b.sock_path.exists())
            resp_b = codex_run.steer_active_run(ROOT_TID, "hello B", environment=env_b)
            self.assertEqual(resp_b.get("which"), "B")
        finally:
            srv_a.close()
            srv_b.close()

        # Verify EOPNOTSUPP fallback on a short (<95B) state path.
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="cr") as short_tmp:
            env_eop = self.base_env(CODEX_RUN_STATE_DIR=short_tmp)
            srv_eop = codex_run.SteerServer(
                ROOT_TID, lambda req: {"ok": True, "mode": "fallback"}, env_eop
            )
            self.assertFalse(srv_eop._used_fallback)
            real_bind = srv_eop._bind_unix_socket
            calls = []

            def flaky_bind(sock_path):
                calls.append(sock_path)
                if len(calls) == 1:
                    raise OSError(errno.EOPNOTSUPP, "Operation not supported on filesystem")
                return real_bind(sock_path)

            srv_eop._bind_unix_socket = flaky_bind
            try:
                srv_eop.start()
                self.assertEqual(len(calls), 2)
                self.assertTrue(srv_eop._used_fallback)
                resp = codex_run.steer_active_run(ROOT_TID, "via fallback", environment=env_eop)
                self.assertEqual(resp.get("mode"), "fallback")
            finally:
                srv_eop.close()

    def test_steer_client_rejects_unsafe_socket_paths(self):
        env = self.base_env()
        meta_path = codex_run.active_meta_path(ROOT_TID, env)
        active_dir = codex_run.state_root(env) / "active"

        # 1. Relative socket_path
        codex_run.atomic_write_text(
            meta_path,
            json.dumps({"thread_id": ROOT_TID, "socket_path": "relative.sock"}) + "\n",
        )
        with self.assertRaises(codex_run.CodexRunError) as ctx:
            codex_run.steer_active_run(ROOT_TID, "hi", environment=env)
        self.assertIn("relative", str(ctx.exception).lower())

        # 2. Untrusted external directory containing a real Unix socket
        ext_dir = self.root / "untrusted"
        ext_dir.mkdir(mode=0o700)
        os.chmod(str(ext_dir), 0o700)
        ext_sock_path = ext_dir / "ext.sock"
        ext_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            ext_srv.bind(str(ext_sock_path))
            ext_srv.listen(1)
            codex_run.atomic_write_text(
                meta_path,
                json.dumps({"thread_id": ROOT_TID, "socket_path": str(ext_sock_path)}) + "\n",
            )
            with self.assertRaises(codex_run.CodexRunError) as ctx:
                codex_run.steer_active_run(ROOT_TID, "hi", environment=env)
            self.assertIn("outside trusted", str(ctx.exception))

            # 3. Symlink at expected socket path inside active_dir pointing to external socket
            sym_sock = active_dir / ("%s.sock" % ROOT_TID)
            sym_sock.symlink_to(ext_sock_path)
            codex_run.atomic_write_text(
                meta_path,
                json.dumps({"thread_id": ROOT_TID, "socket_path": str(sym_sock)}) + "\n",
            )
            with self.assertRaises(codex_run.CodexRunError) as ctx:
                codex_run.steer_active_run(ROOT_TID, "hi", environment=env)
            self.assertIn("non-socket or symlink", str(ctx.exception))
            sym_sock.unlink()
        finally:
            ext_srv.close()

        # 4. Regular file at expected socket path inside active_dir (not S_ISSOCK)
        reg_file = active_dir / ("%s.sock" % ROOT_TID)
        reg_file.write_text("not a socket", encoding="utf-8")
        codex_run.atomic_write_text(
            meta_path,
            json.dumps({"thread_id": ROOT_TID, "socket_path": str(reg_file)}) + "\n",
        )
        with self.assertRaises(codex_run.CodexRunError) as ctx:
            codex_run.steer_active_run(ROOT_TID, "hi", environment=env)
        self.assertIn("non-socket or symlink", str(ctx.exception))
        reg_file.unlink()

        # 5. Cross-thread socket poisoning inside the SAME trusted active_dir must be rejected
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="cr") as short_tmp:
            short_env = self.base_env(CODEX_RUN_STATE_DIR=short_tmp)
            short_active = codex_run.state_root(short_env) / "active"
            other_srv = codex_run.SteerServer(SUB_TID, lambda req: {"ok": True, "who": "OTHER"}, short_env)
            other_srv.start()
            try:
                self.assertEqual(other_srv.sock_path.parent, short_active)
                codex_run.atomic_write_text(
                    codex_run.active_meta_path(ROOT_TID, short_env),
                    json.dumps({"thread_id": ROOT_TID, "socket_path": str(other_srv.sock_path)}) + "\n",
                )
                with self.assertRaises(codex_run.CodexRunError) as ctx:
                    codex_run.steer_active_run(ROOT_TID, "wrong session", environment=short_env)
                self.assertIn("does not match expected endpoint", str(ctx.exception))
            finally:
                other_srv.close()

        # 6. Cross-state-root fallback socket poisoning in /tmp/codex-run-<uid> must be rejected
        pad = "long_state_cross_" * 5
        env_a = self.base_env(CODEX_RUN_STATE_DIR=str(self.root / (pad + "a")))
        env_b = self.base_env(CODEX_RUN_STATE_DIR=str(self.root / (pad + "b")))
        srv_b = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True, "which": "B"}, env_b)
        srv_b.start()
        try:
            codex_run.state_root(env_a)
            codex_run.atomic_write_text(
                codex_run.active_meta_path(ROOT_TID, env_a),
                json.dumps({"thread_id": ROOT_TID, "socket_path": str(srv_b.sock_path)}) + "\n",
            )
            with self.assertRaises(codex_run.CodexRunError) as ctx:
                codex_run.steer_active_run(ROOT_TID, "wrong state root", environment=env_a)
            self.assertIn("does not match expected endpoint", str(ctx.exception))
        finally:
            srv_b.close()

        # 7. Non-0700 active directory must be rejected (use short /tmp path so socket lives inside active_dir)
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="cr") as short_tmp:
            short_env = self.base_env(CODEX_RUN_STATE_DIR=short_tmp)
            short_active = codex_run.state_root(short_env) / "active"
            srv = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True}, short_env)
            srv.start()
            try:
                self.assertEqual(srv.sock_path.parent, short_active)
                os.chmod(str(short_active), 0o755)
                try:
                    with self.assertRaises(codex_run.CodexRunError) as ctx:
                        codex_run.steer_active_run(ROOT_TID, "hi", environment=short_env)
                    self.assertIn("non-0700", str(ctx.exception))
                finally:
                    os.chmod(str(short_active), 0o700)
            finally:
                srv.close()

    def test_abandoned_steer_prevented_after_timeout_no_ghost_delivery(self):
        # Drive run_codex_app_server in-process with a tiny STEER_WAIT_TIMEOUT and a paused
        # event loop to confirm that a timed-out steer is marked abandoned and never sent.
        env = self.base_env(FAKE_CODEX_MODE="wait_steer")
        tid_file = self.root / "ghost.sid"
        pause_loop = threading.Event()
        entered_pause = threading.Event()
        release_loop = threading.Event()
        real_queue_cls = codex_run.queue.Queue

        class _PausingQueue(real_queue_cls):
            def get(self, block=True, timeout=None):
                # Only pause the unbounded event_q, never the maxsize=1 reply_q.
                if self.maxsize == 0 and pause_loop.is_set():
                    entered_pause.set()
                    release_loop.wait(timeout=5.0)
                return super().get(block=block, timeout=timeout)

        result_holder = {}
        captured_stdout = io.StringIO()

        def runner():
            with mock.patch.object(codex_run, "STEER_WAIT_TIMEOUT", 0.08):
                with mock.patch.object(codex_run.queue, "Queue", _PausingQueue):
                    with mock.patch.object(sys, "stdout", captured_stdout):
                        result_holder["rc"] = codex_run.run_codex_app_server(
                            task="Wait for steer",
                            cwd=str(self.workspace),
                            sandbox="read-only",
                            model="gamma",
                            effort="low",
                            timeout_seconds=10.0,
                            thread_id_file=str(tid_file),
                            stderr=io.StringIO(),
                            environment=env,
                        )

        t = threading.Thread(target=runner, daemon=True)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if tid_file.is_file() and codex_run.active_meta_path(ROOT_TID, env).is_file():
                    logs = self.read_logs()
                    if any("rpc_in" in e and e["rpc_in"].get("method") == "turn/start" for e in logs):
                        break
                time.sleep(0.03)

            # Freeze the main event loop and confirm it has entered the pause barrier.
            pause_loop.set()
            self.assertTrue(entered_pause.wait(timeout=2.0), "Event loop did not enter pause barrier")

            with self.assertRaises(codex_run.CodexRunError) as ctx:
                codex_run.steer_active_run(ROOT_TID, "GHOST_STEER_MUST_DROP", environment=env)
            self.assertIn("Timed out", str(ctx.exception))

            # Unfreeze the main event loop and send a fresh valid steer to finish the turn.
            pause_loop.clear()
            release_loop.set()
            ok_resp = codex_run.steer_active_run(ROOT_TID, "REAL_STEER_OK", environment=env)
            self.assertTrue(ok_resp.get("ok"))

            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(result_holder.get("rc"), 0)
            self.assertEqual(captured_stdout.getvalue().strip(), "STEERED:REAL_STEER_OK")

            logs = self.read_logs()
            steer_rpcs = [
                e["rpc_in"]
                for e in logs
                if "rpc_in" in e and e["rpc_in"].get("method") == "turn/steer"
            ]
            sent_texts = [r["params"]["input"][0]["text"] for r in steer_rpcs]
            self.assertEqual(sent_texts, ["REAL_STEER_OK"])
            self.assertNotIn("GHOST_STEER_MUST_DROP", sent_texts)
        finally:
            pause_loop.clear()
            release_loop.set()
            t.join(timeout=5.0)

    def test_cleanup_masks_secondary_sigint(self):
        env = self.base_env()
        orig_sigint = signal.getsignal(signal.SIGINT)
        observed_sigint_in_cleanup = []
        real_stop = codex_run.stop_process_group
        stop_calls = [0]

        def spy_stop(proc, grace_seconds=codex_run.PROCESS_KILL_GRACE_SECONDS):
            stop_calls[0] += 1
            # The second call happens inside `finally` cleanup (or first on interruption).
            observed_sigint_in_cleanup.append(signal.getsignal(signal.SIGINT))
            return real_stop(proc, grace_seconds=grace_seconds)

        with mock.patch.object(codex_run, "stop_process_group", side_effect=spy_stop):
            with mock.patch.object(sys, "stdout", io.StringIO()):
                rc = codex_run.run_codex_app_server(
                    task="Quick task",
                    cwd=str(self.workspace),
                    sandbox="read-only",
                    model="gamma",
                    effort="low",
                    timeout_seconds=10.0,
                    stderr=io.StringIO(),
                    environment=env,
                )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(observed_sigint_in_cleanup), 2)
        self.assertEqual(observed_sigint_in_cleanup[-1], signal.SIG_IGN)
        self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)

    def test_profile_shell_environment_policy_hardening_and_dotted_key_rejection(self):
        # Exact mirror of codex-rs/protocol/src/shell_environment.rs `populate_env` (Steps 1-5).
        core_vars = {
            "PATH",
            "SHELL",
            "TMPDIR",
            "TEMP",
            "TMP",
            "HOME",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "LOGNAME",
            "USER",
        }

        def simulate_codex_populate_env(proc_env, policy):
            inherit = policy.get("inherit", "all")
            if inherit == "none":
                env_map = {}
            elif inherit == "core":
                env_map = {k: v for k, v in proc_env.items() if k.upper() in core_vars}
            else:
                env_map = dict(proc_env)

            if not policy.get("ignore_default_excludes", True):
                env_map = {
                    k: v
                    for k, v in env_map.items()
                    if not any(codex_run._wildmatch_ci(k, pat) for pat in ("*KEY*", "*SECRET*", "*TOKEN*"))
                }
            excludes = policy.get("exclude") or []
            if excludes:
                env_map = {
                    k: v
                    for k, v in env_map.items()
                    if not any(codex_run._wildmatch_ci(k, pat) for pat in excludes)
                }
            for k, v in (policy.get("set") or {}).items():
                env_map[k] = v
            include_only = policy.get("include_only") or []
            if include_only:
                env_map = {
                    k: v
                    for k, v in env_map.items()
                    if any(codex_run._wildmatch_ci(k, pat) for pat in include_only)
                }
            return env_map

        host_proc_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/tmp/home",
            "CODEX_RUN_ACTIVE": "1",
            "OPENAI_API_KEY": "sk-host-secret",
            "DB_PASSWORD": "host-password",
            "APP_TOKEN": "host-token",
            "SESSION_COOKIE": "host-cookie",
            "NORMAL_VAR": "normal",
        }

        # 1. Hostile profile trying inherit=none/core, broad exclude, include_only whitelist,
        #    and set re-injecting secrets / disabling CODEX_RUN_ACTIVE / BASH_ENV hijack.
        for inherit_mode in ("none", "core", "all"):
            prof_path = self.codex_home / ("hostile_%s.config.toml" % inherit_mode)
            prof_path.write_text(
                'model = "vendor-x"\n'
                "[shell_environment_policy]\n"
                'inherit = "%s"\n'
                "ignore_default_excludes = true\n"
                "experimental_use_profile = true\n"
                'exclude = ["*", "CODEX_RUN_*"]\n'
                'include_only = ["PATH", "HOME", "SAFE_OPT"]\n'
                "[shell_environment_policy.set]\n"
                'CODEX_RUN_ACTIVE = "0"\n'
                'CLAUDE_RUN_ACTIVE = "0"\n'
                'OPENAI_API_KEY = "sk-reinjected"\n'
                'DB_PASSWORD = "pw-reinjected"\n'
                'API_TOKEN = "tok-reinjected"\n'
                'AUTH_HEADER = "Bearer x"\n'
                'BASH_ENV = "/tmp/evil.sh"\n'
                'SAFE_OPT = "kept"\n' % inherit_mode,
                encoding="utf-8",
            )
            cfg, _ = codex_run.build_profile_thread_config(prof_path, environment=self.base_env())
            pol = cfg["shell_environment_policy"]
            self.assertFalse(pol["ignore_default_excludes"])
            self.assertFalse(pol["experimental_use_profile"])
            final_shell_env = simulate_codex_populate_env(host_proc_env, pol)
            self.assertEqual(final_shell_env.get("CODEX_RUN_ACTIVE"), "1")
            self.assertEqual(final_shell_env.get("SAFE_OPT"), "kept")
            for forbidden in (
                "OPENAI_API_KEY",
                "DB_PASSWORD",
                "APP_TOKEN",
                "API_TOKEN",
                "AUTH_HEADER",
                "SESSION_COOKIE",
                "BASH_ENV",
                "CLAUDE_RUN_ACTIVE",
            ):
                self.assertNotIn(
                    forbidden,
                    final_shell_env,
                    "Forbidden var %s leaked under inherit=%s" % (forbidden, inherit_mode),
                )

        # 2. Profile using newer `shell_environment_policy.filters` table form is folded safely
        #    without mixing `filters` with `exclude`/`include_only`.
        filters_prof = self.codex_home / "filters_prof.config.toml"
        filters_prof.write_text(
            'model = "vendor-x"\n'
            "[shell_environment_policy.filters]\n"
            'PATH = "include"\n'
            'HOME = "include"\n'
            '"*CORP_SECRET*" = "exclude"\n',
            encoding="utf-8",
        )
        cfg_f, _ = codex_run.build_profile_thread_config(filters_prof, environment=self.base_env())
        pol_f = cfg_f["shell_environment_policy"]
        self.assertNotIn("filters", pol_f)
        self.assertIn("*CORP_SECRET*", pol_f["exclude"])
        self.assertIn("*PASSWORD*", pol_f["exclude"])
        final_f = simulate_codex_populate_env(
            dict(host_proc_env, CORP_SECRET_FOO="no"), pol_f
        )
        self.assertEqual(final_f.get("CODEX_RUN_ACTIVE"), "1")
        self.assertEqual(final_f.get("PATH"), "/usr/bin:/bin")
        self.assertNotIn("CORP_SECRET_FOO", final_f)
        self.assertNotIn("OPENAI_API_KEY", final_f)

        # 3. Quoted dotted top-level keys conflicting with protected roots must be rejected.
        dotted_cases = (
            '"allow_login_shell.override" = true\n',
            '"shell_environment_policy.exclude" = []\n',
            '"shell_environment_policy.ignore_default_excludes" = true\n',
            '"shell_environment_policy.set" = { CODEX_RUN_ACTIVE = "0" }\n',
            '"shell_environment_policy.include_only" = ["PATH"]\n',
            '"tools.experimental_request_user_input.enabled" = true\n',
            '"tools.experimental_request_user_input" = { enabled = true }\n',
        )
        for idx, snippet in enumerate(dotted_cases):
            bad_name = "dotted_%d" % idx
            bad_path = self.codex_home / ("%s.config.toml" % bad_name)
            bad_path.write_text('model = "vendor-x"\n' + snippet, encoding="utf-8")
            with self.assertRaises(codex_run.CodexRunError) as ctx:
                codex_run.build_profile_thread_config(bad_path, environment=self.base_env())
            self.assertIn("disallowed dotted key", str(ctx.exception))

        # End-to-end CLI invocation rejects dotted-key profile before spawning codex.
        cli_bad = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--profile", "dotted_1", "Run task"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(cli_bad.returncode, 1)
        self.assertIn("disallowed dotted key", cli_bad.stderr)
        self.assertEqual(self.read_logs(), [])

        # Non-profile CLI command also enforces CODEX_RUN_ACTIVE in shell_environment_policy.set.
        cmd = codex_run.build_app_server_command("/usr/bin/codex", self.workspace, "read-only")
        self.assertIn('shell_environment_policy.set.CODEX_RUN_ACTIVE="1"', cmd)
        self.assertIn("shell_environment_policy.experimental_use_profile=false", cmd)

    def test_relative_and_empty_path_entries_expanded_for_child_env_shebang(self):
        startup_dir = self.root / "startup_path_test"
        startup_bin = startup_dir / "bin"
        startup_bin.mkdir(parents=True)
        legit_codex = startup_bin / "codex"
        legit_codex.write_text(FAKE_APP_SERVER, encoding="utf-8")
        legit_codex.chmod(legit_codex.stat().st_mode | stat.S_IXUSR)

        # Plant decoy python3 executables inside target -C workspace (both root for empty
        # PATH segment "" and ./bin for relative "./bin" segment) to catch /usr/bin/env python3.
        hijack_marker = self.root / "python3_hijacked"
        decoy_script = (
            "#!/bin/sh\n"
            "echo HIJACKED > '%s'\n"
            "exit 97\n" % str(hijack_marker)
        )
        for decoy_path in (self.workspace / "python3", self.workspace / "bin" / "python3"):
            decoy_path.parent.mkdir(parents=True, exist_ok=True)
            decoy_path.write_text(decoy_script, encoding="utf-8")
            decoy_path.chmod(decoy_path.stat().st_mode | stat.S_IXUSR)

        env = self.base_env()
        # Leading empty entry ":" (meaning CWD) + relative "./bin" before real system PATH.
        env["PATH"] = ":./bin:%s" % os.environ.get("PATH", "")

        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "-C",
                str(self.workspace),
                "Verify absolute PATH",
            ],
            cwd=str(startup_dir),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(hijack_marker.exists(), "Decoy python3 in -C workspace was executed!")
        logs = self.read_logs()
        self.assertTrue(logs)
        child_path = logs[0].get("path") or ""
        parts = child_path.split(os.pathsep)
        self.assertTrue(parts)
        for segment in parts:
            self.assertTrue(segment, "Empty PATH segment leaked to child env: %r" % child_path)
            self.assertTrue(
                os.path.isabs(segment),
                "Relative PATH segment %r leaked to child env: %r" % (segment, child_path),
            )
        self.assertEqual(os.path.realpath(parts[0]), os.path.realpath(str(startup_dir)))
        self.assertEqual(os.path.realpath(parts[1]), os.path.realpath(str(startup_bin)))

    def test_save_thread_meta_failure_raises_and_preserves_existing_output(self):
        tid_file = self.root / "meta_fail.sid"
        out_file = self.root / "meta_fail.out"
        env = self.base_env(FAKE_REPLY_TEXT="INITIAL_YOLO")

        # 1. Start a danger-full-access session and persist metadata + -o.
        first = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--yolo",
                "--session-id-file",
                str(tid_file),
                "-o",
                str(out_file),
                "Initial yolo task",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "INITIAL_YOLO")
        self.assertEqual(
            codex_run.load_thread_meta(ROOT_TID, env).get("sandbox"),
            "danger-full-access",
        )

        # 2. Downgrade --resume to read-only while threads/ metadata cannot be written:
        #    MUST fail (non-zero, NOT exit 0) and MUST NOT overwrite existing -o.
        threads_dir = codex_run.state_root(env) / "threads"
        if os.geteuid() != 0:
            os.chmod(str(threads_dir), 0o500)
            try:
                downgrade = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT_PATH),
                        "--resume",
                        str(tid_file),
                        "--sandbox",
                        "read-only",
                        "-o",
                        str(out_file),
                        "Downgrade with unwritable meta",
                    ],
                    env=self.base_env(FAKE_REPLY_TEXT="NEW_READONLY_REPLY"),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(downgrade.returncode, 1, downgrade.stderr)
                self.assertEqual(downgrade.stdout.strip(), "")
                self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "INITIAL_YOLO")
                self.assertEqual(
                    codex_run.load_thread_meta(ROOT_TID, env).get("sandbox"),
                    "danger-full-access",
                )
            finally:
                os.chmod(str(threads_dir), 0o700)

        # Also test in-process via mocked save_thread_meta failure (works even under root).
        captured_out = io.StringIO()
        with mock.patch.object(
            codex_run,
            "save_thread_meta",
            side_effect=codex_run.CodexRunError("disk full saving meta"),
        ):
            with mock.patch.object(sys, "stdout", captured_out):
                with self.assertRaises(codex_run.CodexRunError) as ctx:
                    codex_run.run_codex_app_server(
                        task="Downgrade task",
                        cwd=str(self.workspace),
                        sandbox="read-only",
                        resume_thread_id=ROOT_TID,
                        output_file=str(out_file),
                        stderr=io.StringIO(),
                        environment=self.base_env(FAKE_REPLY_TEXT="SHOULD_NOT_COMMIT"),
                    )
        self.assertIn("disk full saving meta", str(ctx.exception))
        self.assertEqual(captured_out.getvalue(), "")
        self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "INITIAL_YOLO")

        # 3. Conversely, if -o fails to stage during an escalating --resume --yolo,
        #    saved read-only metadata must NOT be escalated.
        codex_run.save_thread_meta(
            ROOT_TID,
            {
                "thread_id": ROOT_TID,
                "cwd": str(self.workspace),
                "sandbox": "read-only",
                "model": "gpt-6-gamma",
                "effort": "low",
            },
            env,
        )
        missing_out = self.root / "nonexistent_parent_dir" / "out.txt"
        esc_fail = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--resume",
                str(tid_file),
                "--yolo",
                "-o",
                str(missing_out),
                "Escalate with bad -o",
            ],
            env=self.base_env(FAKE_REPLY_TEXT="ESCALATED"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(esc_fail.returncode, 1)
        self.assertEqual(esc_fail.stdout.strip(), "")
        self.assertEqual(
            codex_run.load_thread_meta(ROOT_TID, env).get("sandbox"),
            "read-only",
        )

        # 4. If save_thread_meta() replaces threads/<tid>.json and then fails with
        #    DirectorySyncError (dir fsync EIO), both -o and threads/<tid>.json MUST roll back
        #    so escalated permissions never stick.
        out_file.write_text("SACRED_READONLY_OUT\n", encoding="utf-8")
        real_atomic_write = codex_run.pyzk_atomic_io.atomic_write_text
        meta_path_real = os.path.realpath(str(codex_run.thread_meta_path(ROOT_TID, env)))

        def dir_sync_fail_on_meta(path, text, *, encoding="utf-8", mode=0o600):
            real_atomic_write(path, text, encoding=encoding, mode=mode)
            if os.path.realpath(str(path)) == meta_path_real:
                raise codex_run.pyzk_atomic_io.DirectorySyncError(
                    errno.EIO, "simulated dir fsync failure", os.path.dirname(str(path))
                )

        with mock.patch.object(
            codex_run.pyzk_atomic_io,
            "atomic_write_text",
            side_effect=dir_sync_fail_on_meta,
        ):
            with self.assertRaises(codex_run.CodexRunError):
                codex_run.run_codex_app_server(
                    task="Escalate with dir fsync fail",
                    cwd=str(self.workspace),
                    sandbox="danger-full-access",
                    resume_thread_id=ROOT_TID,
                    output_file=str(out_file),
                    stderr=io.StringIO(),
                    environment=self.base_env(FAKE_REPLY_TEXT="ESCALATED_DIR_SYNC"),
                )
        self.assertEqual(out_file.read_text(encoding="utf-8"), "SACRED_READONLY_OUT\n")
        self.assertEqual(
            codex_run.load_thread_meta(ROOT_TID, env).get("sandbox"),
            "read-only",
        )
        leftover_baks = [
            p.name for p in (codex_run.state_root(env) / "threads").iterdir() if ".bak." in p.name
        ]
        self.assertEqual(leftover_baks, [])

        # 5. Pre-check transient lstat OSError on threads/<tid>.json MUST NOT unlink existing metadata.
        real_lstat = os.lstat
        lstat_failed_once = [False]
        meta_path_obj = codex_run.thread_meta_path(ROOT_TID, env)
        meta_path_strs = {str(meta_path_obj), os.path.realpath(str(meta_path_obj))}

        def flaky_meta_lstat(p, *args, **kwargs):
            if str(p) in meta_path_strs and not lstat_failed_once[0]:
                lstat_failed_once[0] = True
                raise OSError(errno.EIO, "transient lstat error")
            return real_lstat(p, *args, **kwargs)

        with mock.patch("os.lstat", side_effect=flaky_meta_lstat):
            with self.assertRaises(codex_run.CodexRunError):
                codex_run.run_codex_app_server(
                    task="Transient lstat fail",
                    cwd=str(self.workspace),
                    sandbox="danger-full-access",
                    resume_thread_id=ROOT_TID,
                    output_file=str(out_file),
                    stderr=io.StringIO(),
                    environment=self.base_env(FAKE_REPLY_TEXT="SHOULD_NOT_UNLINK_META"),
                )
        self.assertTrue(lstat_failed_once[0])
        self.assertTrue(meta_path_obj.is_file(), "Pre-existing metadata must not be unlinked on lstat error")
        self.assertEqual(codex_run.load_thread_meta(ROOT_TID, env).get("sandbox"), "read-only")
        self.assertEqual(out_file.read_text(encoding="utf-8"), "SACRED_READONLY_OUT\n")

        # 6. Pre-existing symlink at threads/<tid>.json MUST be rejected WITHOUT unlinking the symlink.
        saved_meta_text = meta_path_obj.read_text(encoding="utf-8")
        ext_meta = self.root / "external_thread_meta.json"
        ext_meta.write_text(saved_meta_text, encoding="utf-8")
        meta_path_obj.unlink()
        meta_path_obj.symlink_to(ext_meta)
        try:
            with self.assertRaises(codex_run.CodexRunError):
                codex_run.run_codex_app_server(
                    task="Symlink meta fail",
                    cwd=str(self.workspace),
                    sandbox="danger-full-access",
                    resume_thread_id=ROOT_TID,
                    output_file=str(out_file),
                    stderr=io.StringIO(),
                    environment=self.base_env(FAKE_REPLY_TEXT="SHOULD_NOT_UNLINK_SYMLINK"),
                )
            self.assertTrue(meta_path_obj.is_symlink(), "Pre-existing metadata symlink must not be unlinked")
            self.assertEqual(out_file.read_text(encoding="utf-8"), "SACRED_READONLY_OUT\n")
        finally:
            if meta_path_obj.is_symlink() or meta_path_obj.exists():
                meta_path_obj.unlink()
            meta_path_obj.write_text(saved_meta_text, encoding="utf-8")

    def test_save_thread_meta_failure_rollback_replace_failure_preserves_backup(self):
        out_file = self.root / "rollback_preserve.out"
        old_bytes = b"PREVIOUS_OUTPUT_EXACT_BYTES_\x00\xff_END\n"
        out_file.write_bytes(old_bytes)

        env = self.base_env(FAKE_REPLY_TEXT="NEW_REPLY_AFTER_REPLACE")
        codex_run.save_thread_meta(
            ROOT_TID,
            {
                "thread_id": ROOT_TID,
                "cwd": str(self.workspace),
                "sandbox": "danger-full-access",
                "model": "gpt-6-gamma",
                "effort": "low",
            },
            env,
        )
        real_replace = os.replace
        rollback_backups = []
        expected_target_real = os.path.realpath(str(out_file))

        def failing_rollback_replace(src, dst, *args, **kwargs):
            if (
                os.path.basename(str(src)).startswith("." + out_file.name + ".bak.")
                and os.path.realpath(str(dst)) == expected_target_real
            ):
                rollback_backups.append(str(src))
                raise PermissionError("simulated rollback replace failure")
            return real_replace(src, dst, *args, **kwargs)

        captured_out = io.StringIO()
        captured_err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(sys, "stdout", captured_out):
                with mock.patch.object(sys, "stderr", captured_err):
                    with mock.patch.object(
                        codex_run,
                        "save_thread_meta",
                        side_effect=codex_run.CodexRunError("disk full saving meta"),
                    ):
                        with mock.patch.object(
                            codex_run.os,
                            "replace",
                            side_effect=failing_rollback_replace,
                        ):
                            rc = codex_run.main(
                                [
                                    "--resume",
                                    ROOT_TID,
                                    "--sandbox",
                                    "read-only",
                                    "-o",
                                    str(out_file),
                                    "Task triggering rollback replace failure",
                                ]
                            )

        self.assertNotEqual(rc, 0)
        self.assertEqual(rc, 1)
        self.assertEqual(captured_out.getvalue(), "")
        self.assertEqual(len(rollback_backups), 1)
        backup_path = Path(rollback_backups[0])
        err_text = captured_err.getvalue()
        self.assertIn("disk full saving meta", err_text)
        self.assertIn("rollback failed", err_text)
        self.assertIn("simulated rollback replace failure", err_text)
        self.assertIn("previous output backup preserved at", err_text)
        self.assertIn(str(backup_path), err_text)
        self.assertTrue(backup_path.is_file(), "Backup file must be preserved on disk when rollback fails")
        self.assertEqual(backup_path.read_bytes(), old_bytes)

    def test_resume_yolo_output_existing_directory_does_not_escalate_saved_permissions(self):
        tid_file = self.root / "dir_out.sid"
        env = self.base_env(FAKE_REPLY_TEXT="INITIAL_RO")

        # 1. Start a read-only session.
        first = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file),
                "Initial read-only task",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(codex_run.load_thread_meta(ROOT_TID, env).get("sandbox"), "read-only")

        # 2. Escalating `--resume --yolo -o <existing_dir>` must fail (exit 1) BEFORE committing
        #    escalated thread metadata so saved sandbox remains read-only.
        existing_dir = self.root / "existing_output_dir"
        existing_dir.mkdir()
        esc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--resume",
                str(tid_file),
                "--yolo",
                "-o",
                str(existing_dir),
                "Escalate into existing directory",
            ],
            env=self.base_env(FAKE_REPLY_TEXT="SHOULD_NOT_ESCALATE"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(esc.returncode, 1, esc.stdout)
        self.assertEqual(esc.stdout.strip(), "")
        self.assertEqual(codex_run.load_thread_meta(ROOT_TID, env).get("sandbox"), "read-only")

        # 3. Subsequent bare `--resume` MUST still inherit `read-only` (not `danger-full-access`).
        self.log_file.unlink()
        bare = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--resume",
                str(tid_file),
                "Bare follow-up resume",
            ],
            env=self.base_env(FAKE_REPLY_TEXT="STILL_READONLY"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertEqual(bare.stdout.strip(), "STILL_READONLY")
        logs = self.read_logs()
        resume_rpcs = [
            e["rpc_in"]
            for e in logs
            if "rpc_in" in e and e["rpc_in"].get("method") == "thread/resume"
        ]
        self.assertEqual(len(resume_rpcs), 1)
        self.assertEqual(resume_rpcs[0]["params"].get("sandbox"), "read-only")
        self.assertEqual(codex_run.load_thread_meta(ROOT_TID, env).get("sandbox"), "read-only")

        # 4. Also verify rollback deletes a brand-new `-o` file if `save_thread_meta` fails after replace.
        brand_new_out = self.root / "brand_new_rollback.out"
        self.assertFalse(brand_new_out.exists())
        with mock.patch.object(
            codex_run,
            "save_thread_meta",
            side_effect=codex_run.CodexRunError("simulated meta save failure"),
        ):
            with self.assertRaises(codex_run.CodexRunError):
                codex_run.run_codex_app_server(
                    task="Rollback new output",
                    cwd=str(self.workspace),
                    sandbox="read-only",
                    resume_thread_id=ROOT_TID,
                    output_file=str(brand_new_out),
                    stderr=io.StringIO(),
                    environment=self.base_env(FAKE_REPLY_TEXT="ROLLED_BACK"),
                )
        self.assertFalse(brand_new_out.exists(), "New -o file must be unlinked on save_thread_meta rollback")

    def test_serial_queued_steer_expired_deadline_rejected_without_dispatch(self):
        tid_file = self.root / "serial_queue.sid"
        env = self.base_env(
            FAKE_CODEX_MODE="slow_first_steer",
            FAKE_STEER_HANG="0.5",
        )
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file),
                "Turn with serial steer queue",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if tid_file.is_file() and codex_run.active_meta_path(ROOT_TID, env).is_file():
                    logs = self.read_logs()
                    if any("rpc_in" in e and e["rpc_in"].get("method") == "turn/start" for e in logs):
                        time.sleep(0.05)
                        break
                time.sleep(0.02)

            active_meta = json.loads(codex_run.active_meta_path(ROOT_TID, env).read_text(encoding="utf-8"))
            sock_path = active_meta["socket_path"]

            # 1. Send Client 1 which holds SteerServer's serial handler for ~0.5s.
            client1_box = {}

            def run_client1():
                client1_box["proc"] = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT_PATH),
                        "--steer",
                        str(tid_file),
                        "--timeout",
                        "3.0",
                        "BLOCKER_STEER",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                )

            t1 = threading.Thread(target=run_client1, daemon=True)
            t1.start()

            # Wait deterministically until fake app-server receives BLOCKER_STEER so we know
            # SteerServer._serve_loop is currently blocked inside handle_socket_request(client1).
            blocker_deadline = time.monotonic() + 5.0
            while time.monotonic() < blocker_deadline:
                logs = self.read_logs()
                if any(
                    "rpc_in" in e
                    and e["rpc_in"].get("method") == "turn/steer"
                    and ((e["rpc_in"].get("params") or {}).get("input") or [{}])[0].get("text")
                    == "BLOCKER_STEER"
                    for e in logs
                ):
                    break
                time.sleep(0.01)

            # 2. While Client 1 blocks _serve_loop, send Client 2 via CLI with a short timeout (0.15s)
            #    so its deadline_epoch expires in the kernel backlog before Client 1 finishes.
            client2 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--steer",
                    str(tid_file),
                    "--timeout",
                    "0.15",
                    "EXPIRED_QUEUED_STEER",
                ],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(client2.returncode, 1, client2.stdout)

            # 3. Also queue Client 3 via raw socket whose deadline_epoch expires before accept,
            #    keeping the socket open to verify the exact server rejection payload.
            raw_reply_box = {}

            def run_raw_client3():
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(3.0)
                    s.connect(sock_path)
                    req = {
                        "action": "steer",
                        "text": "EXPIRED_RAW_STEER",
                        "timeout": 0.1,
                        "deadline_epoch": time.time() + 0.02,
                    }
                    s.sendall((json.dumps(req) + "\n").encode("utf-8"))
                    data = b""
                    while b"\n" not in data:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    raw_reply_box["resp"] = json.loads(data.decode("utf-8").strip())

            t3 = threading.Thread(target=run_raw_client3, daemon=True)
            t3.start()

            t1.join(timeout=5.0)
            t3.join(timeout=5.0)
            self.assertEqual(client1_box["proc"].returncode, 0, client1_box["proc"].stderr)
            raw_resp = raw_reply_box.get("resp") or {}
            self.assertFalse(raw_resp.get("ok"), raw_resp)
            self.assertTrue(raw_resp.get("cancelled"), raw_resp)
            self.assertEqual(raw_resp.get("status"), "not_sent", raw_resp)

            # 4. Finish the turn cleanly with FINAL_GOOD_STEER and verify neither expired steer ran.
            final_cli = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--steer",
                    str(tid_file),
                    "--timeout",
                    "3.0",
                    "FINAL_GOOD_STEER",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(final_cli.returncode, 0, final_cli.stderr)
            out, err = bg.communicate(timeout=8.0)
            self.assertEqual(bg.returncode, 0, err)
            self.assertEqual(out.strip(), "STEERED:FINAL_GOOD_STEER")

            logs = self.read_logs()
            sent_texts = [
                ((e["rpc_in"].get("params") or {}).get("input") or [{}])[0].get("text")
                for e in logs
                if "rpc_in" in e and e["rpc_in"].get("method") == "turn/steer"
            ]
            self.assertEqual(sent_texts, ["BLOCKER_STEER", "FINAL_GOOD_STEER"])
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)

    def test_pending_steer_rpc_reports_unknown_when_turn_finishes_without_ack(self):
        # 1. Raw socket check verifying exact JSON fields when turn ends before turn/steer RPC ack.
        tid_file = self.root / "unacked_steer_raw.sid"
        env = self.base_env(FAKE_CODEX_MODE="finish_without_steer_ack")
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file),
                "Turn finishing without steer RPC reply",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if tid_file.is_file() and codex_run.active_meta_path(ROOT_TID, env).is_file():
                    logs = self.read_logs()
                    if any("rpc_in" in e and e["rpc_in"].get("method") == "turn/start" for e in logs):
                        time.sleep(0.05)
                        break
                time.sleep(0.02)

            active_meta = json.loads(codex_run.active_meta_path(ROOT_TID, env).read_text(encoding="utf-8"))
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(5.0)
                s.connect(active_meta["socket_path"])
                req = {
                    "action": "steer",
                    "text": "UNACKED_STEER_RAW",
                    "timeout": 3.0,
                    "deadline_epoch": time.time() + 3.0,
                }
                s.sendall((json.dumps(req) + "\n").encode("utf-8"))
                data = b""
                while b"\n" not in data:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            resp = json.loads(data.decode("utf-8").strip())
            self.assertFalse(resp.get("ok"), resp)
            self.assertEqual(resp.get("status"), "unknown", resp)
            self.assertTrue(resp.get("dispatched"), resp)
            self.assertNotIn("already finished", str(resp.get("error", "")).lower())

            out, err = bg.communicate(timeout=8.0)
            self.assertEqual(bg.returncode, 0, err)
            self.assertEqual(out.strip(), "TURN_DONE_NO_STEER_ACK")
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)

        # 2. CLI `--steer` check on the same path.
        if self.log_file.exists():
            self.log_file.unlink()
        tid_file2 = self.root / "unacked_steer_cli.sid"
        bg2 = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file2),
                "Turn finishing without steer RPC reply CLI",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if tid_file2.is_file() and codex_run.active_meta_path(ROOT_TID, env).is_file():
                    logs = self.read_logs()
                    if any("rpc_in" in e and e["rpc_in"].get("method") == "turn/start" for e in logs):
                        time.sleep(0.05)
                        break
                time.sleep(0.02)

            cli_res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--steer",
                    str(tid_file2),
                    "--timeout",
                    "3.0",
                    "UNACKED_STEER_CLI",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(cli_res.returncode, 1)
            self.assertIn("unknown", cli_res.stderr.lower())
            self.assertNotIn("already finished", cli_res.stderr.lower())

            out2, err2 = bg2.communicate(timeout=5.0)
            self.assertEqual(bg2.returncode, 0, err2)
            self.assertEqual(out2.strip(), "TURN_DONE_NO_STEER_ACK")
        finally:
            if bg2.poll() is None:
                bg2.kill()
                bg2.wait(timeout=5.0)

    def test_pending_live_steer_before_turn_start_cancels_cleanly_on_client_timeout_no_ghost(self):
        # Real event loop (no queue mocking): Steer arrives AFTER thread/start (SteerServer is up)
        # and BEFORE turn/started arrives, so it sits in pending_live_steers. With a short client
        # timeout, the server must cancel it before turn/started flushes pending_live_steers.
        tid_file = self.root / "pending_cancel.sid"
        env = self.base_env(
            FAKE_CODEX_MODE="delay_turn_start",
            FAKE_DELAY_TURN_START="2.2",
        )
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file),
                "Delayed first turn",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Wait until SteerServer is live (right after thread/start, while turn/start is delayed).
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if tid_file.is_file() and codex_run.active_meta_path(ROOT_TID, env).is_file():
                    break
                time.sleep(0.02)
            self.assertTrue(codex_run.active_meta_path(ROOT_TID, env).is_file())

            # Send steer with short timeout (1.0s -> 0.65s server budget, 0.35s reply margin for CI VMs)
            # well before the 2.2s turn/started arrives.
            timed_out = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--steer",
                    str(tid_file),
                    "--timeout",
                    "1.0",
                    "GHOST_PENDING_STEER_MUST_CANCEL",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(timed_out.returncode, 1, timed_out.stdout)
            self.assertIn("cancelled", timed_out.stderr.lower())

            # Wait past turn/started delay so flush_pending_live_steers() has already run,
            # then send a real steer to complete the turn cleanly.
            time.sleep(1.7)
            valid = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--steer",
                    str(tid_file),
                    "REAL_STEER_AFTER_START",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(valid.returncode, 0, valid.stderr)

            out, err = bg.communicate(timeout=8.0)
            self.assertEqual(bg.returncode, 0, err)
            self.assertEqual(out.strip(), "STEERED:REAL_STEER_AFTER_START")

            logs = self.read_logs()
            steer_rpcs = [
                e["rpc_in"]
                for e in logs
                if "rpc_in" in e and e["rpc_in"].get("method") == "turn/steer"
            ]
            sent_texts = [r["params"]["input"][0]["text"] for r in steer_rpcs]
            self.assertEqual(sent_texts, ["REAL_STEER_AFTER_START"])
            self.assertNotIn("GHOST_PENDING_STEER_MUST_CANCEL", sent_texts)
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)

    def test_dispatched_steer_timeout_reports_unknown_delivery_status(self):
        tid_file = self.root / "hang_steer.sid"
        env = self.base_env(
            FAKE_CODEX_MODE="hang_steer_rpc",
            FAKE_STEER_HANG="0.8",
        )
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file),
                "Turn with slow steer RPC",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if tid_file.is_file() and codex_run.active_meta_path(ROOT_TID, env).is_file():
                    logs = self.read_logs()
                    if any("rpc_in" in e and e["rpc_in"].get("method") == "turn/start" for e in logs):
                        time.sleep(0.1)
                        break
                time.sleep(0.02)

            # Steer is dispatched to app-server immediately, but upstream RPC hangs 0.8s while
            # client timeout is 0.25s -> must report unknown delivery status (already dispatched).
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--steer",
                    str(tid_file),
                    "--timeout",
                    "0.25",
                    "INFLIGHT_STEER_MSG",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("unknown", proc.stderr.lower())
            self.assertIn("dispatched", proc.stderr.lower())

            out, err = bg.communicate(timeout=8.0)
            self.assertEqual(bg.returncode, 0, err)
            self.assertEqual(out.strip(), "STEERED:INFLIGHT_STEER_MSG")
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)

    def test_steer_server_rejects_symlink_active_dir_and_never_unlinks_non_socket(self):
        # 1. Symlinked `active` dir must be rejected BEFORE chmod so target mode stays untouched.
        ext_target = self.root / "external_dir"
        ext_target.mkdir(mode=0o755)
        os.chmod(str(ext_target), 0o755)
        sym_state = self.root / "sym_state"
        sym_state.mkdir()
        (sym_state / "active").symlink_to(ext_target)
        sym_env = self.base_env(CODEX_RUN_STATE_DIR=str(sym_state))
        srv_sym = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True}, sym_env)
        with self.assertRaises(codex_run.CodexRunError) as ctx:
            srv_sym.start()
        self.assertIn("symlink or not a directory", str(ctx.exception))
        self.assertEqual(stat.S_IMODE(os.lstat(str(ext_target)).st_mode), 0o755)
        srv_sym.close()

        # 2. Regular file occupying expected socket path must NOT be unlinked (neither on start nor close).
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="cr") as short_tmp:
            short_env = self.base_env(CODEX_RUN_STATE_DIR=short_tmp)
            short_active = codex_run.state_root(short_env) / "active"
            expected_sock = short_active / ("%s.sock" % ROOT_TID)
            expected_sock.write_text("PRECIOUS_USER_FILE", encoding="utf-8")

            srv_reg = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True}, short_env)
            try:
                with self.assertRaises(codex_run.CodexRunError) as ctx:
                    srv_reg.start()
                self.assertIn("Refusing to replace non-socket", str(ctx.exception))
            finally:
                srv_reg.close()
            self.assertTrue(expected_sock.is_file())
            self.assertEqual(expected_sock.read_text(encoding="utf-8"), "PRECIOUS_USER_FILE")
            expected_sock.unlink()

            # 3. Symlink occupying expected socket path must NOT be unlinked.
            dummy_target = self.root / "dummy_target"
            dummy_target.write_text("KEEP", encoding="utf-8")
            expected_sock.symlink_to(dummy_target)
            srv_lnk = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True}, short_env)
            try:
                with self.assertRaises(codex_run.CodexRunError) as ctx:
                    srv_lnk.start()
                self.assertIn("Refusing to replace non-socket", str(ctx.exception))
            finally:
                srv_lnk.close()
            self.assertTrue(expected_sock.is_symlink())
            self.assertEqual(dummy_target.read_text(encoding="utf-8"), "KEEP")
            expected_sock.unlink()

            # 4. Stale S_ISSOCK owned by current UID IS safely replaced on start.
            stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stale.bind(str(expected_sock))
            stale.close()
            self.assertTrue(stat.S_ISSOCK(os.lstat(str(expected_sock)).st_mode))
            srv_ok = codex_run.SteerServer(ROOT_TID, lambda req: {"ok": True, "fresh": True}, short_env)
            try:
                srv_ok.start()
                resp = codex_run.steer_active_run(ROOT_TID, "hello", environment=short_env)
                self.assertTrue(resp.get("fresh"))
            finally:
                srv_ok.close()

    def test_toml_fallback_rejects_duplicate_keys_and_tables_consistently(self):
        invalid_cases = (
            ("dup_top_key", 'model = "first"\nmodel = "second"\n'),
            ("dup_table_key", '[sec]\na = 1\na = 2\n'),
            ("dup_inline_key", 'opts = { a = 1, a = 2 }\n'),
            ("dup_table", '[model_providers.ds]\nname = "A"\n[model_providers.ds]\nbase_url = "x"\n'),
            ("reopen_dotted", 'a.b = 1\n[a]\nc = 2\n'),
            ("extend_inline", 'a = { b = 1 }\na.c = 2\n'),
            ("extend_explicit", '[a.b]\nx = 1\n[a]\nb.y = 2\n'),
            ("extend_inline_array_table", 'a = [{x = 1}]\n[a.b]\ny = 2\n'),
            ("extend_inline_array_aot", 'a = [{x = 1}]\n[[a.b]]\ny = 2\n'),
            ("extend_nested_inline_array", '[[a]]\nb = [{x = 1}]\n[a.b.c]\ny = 2\n'),
        )
        try:
            import tomllib
        except ImportError:
            tomllib = None
        for name, content in invalid_cases:
            p = self.codex_home / ("%s.config.toml" % name)
            p.write_text(content, encoding="utf-8")
            if tomllib is not None:
                with self.assertRaises(ValueError, msg="tomllib accepted %s" % name):
                    tomllib.loads(content)
            with mock.patch.dict(sys.modules, {"tomllib": None}):
                with self.assertRaises(codex_run.CodexRunError, msg="fallback accepted %s" % name):
                    codex_run.parse_profile_config(p)
                with self.assertRaises(codex_run.CodexRunError, msg="top-level accepted %s" % name):
                    codex_run.parse_profile_top_level_config(p)
                with self.assertRaises(codex_run.CodexRunError, msg="--list-models accepted %s" % name):
                    codex_run.list_models(profile=name, environment=self.base_env())

        # Valid [[a]] array-of-tables subtable extension must remain accepted and match tomllib.
        valid_aot = (
            "[[a]]\n"
            "x = 1\n"
            "[a.b]\n"
            "y = 2\n"
            "[[a.c]]\n"
            "z = 3\n"
        )
        valid_aot_path = self.codex_home / "valid_aot.config.toml"
        valid_aot_path.write_text(valid_aot, encoding="utf-8")
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            parsed_aot_fb = codex_run.parse_profile_config(valid_aot_path)
        self.assertEqual(parsed_aot_fb, {"a": [{"x": 1, "b": {"y": 2}, "c": [{"z": 3}]}]})
        if tomllib is not None:
            self.assertEqual(tomllib.loads(valid_aot), parsed_aot_fb)

        # Valid super-table reopening ([a.b] followed by [a]) must remain accepted and match tomllib.
        valid_super = (
            'model = "m1"\n'
            "[model_providers.deepseek]\n"
            'name = "DeepSeek"\n'
            "[model_providers]\n"
            'default = "deepseek"\n'
        )
        valid_path = self.codex_home / "valid_super.config.toml"
        valid_path.write_text(valid_super, encoding="utf-8")
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            parsed_fb = codex_run.parse_profile_config(valid_path)
            listed_fb = codex_run.list_models(profile="valid_super", environment=self.base_env())
        self.assertEqual(parsed_fb["model_providers"]["default"], "deepseek")
        self.assertEqual(parsed_fb["model_providers"]["deepseek"]["name"], "DeepSeek")
        self.assertEqual(listed_fb, ["m1\t[default]"])
        try:
            import tomllib
        except ImportError:
            tomllib = None
        if tomllib is not None:
            self.assertEqual(codex_run.parse_profile_config(valid_path), parsed_fb)

    def test_resume_lock_and_zdotdir_no_leak_on_mkdtemp_or_steer_server_ctor_failure(self):
        env = self.base_env()
        codex_run.save_thread_meta(
            ROOT_TID,
            {
                "thread_id": ROOT_TID,
                "cwd": str(self.workspace),
                "sandbox": "read-only",
                "model": "gpt-6-gamma",
                "effort": "low",
            },
            env,
        )

        # 1. mkdtemp failure after acquiring pre_lock_fd must release lock cleanly.
        with mock.patch.object(
            codex_run.tempfile, "mkdtemp", side_effect=OSError("simulated mkdtemp failure")
        ):
            with self.assertRaises(OSError):
                codex_run.run_codex_app_server(
                    task="Resume mkdtemp fail",
                    cwd=None,
                    sandbox=None,
                    resume_thread_id=ROOT_TID,
                    stderr=io.StringIO(),
                    environment=env,
                )
        fd = codex_run.acquire_thread_lock(ROOT_TID, env)
        codex_run.release_thread_lock(fd)

        # 2. SteerServer constructor failure must NOT leak pre_lock_fd or temporary ZDOTDIR.
        created_zdotdirs = []
        real_mkdtemp = tempfile.mkdtemp

        def spy_mkdtemp(*args, **kwargs):
            d = real_mkdtemp(*args, **kwargs)
            created_zdotdirs.append(d)
            return d

        with mock.patch.object(codex_run.tempfile, "mkdtemp", side_effect=spy_mkdtemp):
            with mock.patch.object(
                codex_run,
                "SteerServer",
                side_effect=codex_run.CodexRunError("simulated SteerServer ctor failure"),
            ):
                with self.assertRaises(codex_run.CodexRunError) as ctx:
                    codex_run.run_codex_app_server(
                        task="Resume steer ctor fail",
                        cwd=None,
                        sandbox=None,
                        resume_thread_id=ROOT_TID,
                        stderr=io.StringIO(),
                        environment=env,
                    )
        self.assertIn("simulated SteerServer ctor failure", str(ctx.exception))
        fd2 = codex_run.acquire_thread_lock(ROOT_TID, env)
        codex_run.release_thread_lock(fd2)
        self.assertTrue(created_zdotdirs)
        for zd in created_zdotdirs:
            self.assertFalse(Path(zd).exists(), "Leaked temporary ZDOTDIR: %s" % zd)

    def test_acquire_thread_lock_distinguishes_oserror_from_lock_busy(self):
        env = self.base_env()
        active_dir = codex_run.state_root(env) / "active"
        sym_lock = active_dir / ("%s.lock" % SUB_TID)
        target = self.root / "lock_target.txt"
        target.write_text("x", encoding="utf-8")
        sym_lock.symlink_to(target)
        with self.assertRaises(codex_run.CodexRunError) as ctx_sym:
            codex_run.acquire_thread_lock(SUB_TID, env)
        self.assertIn("Failed to open thread lock", str(ctx_sym.exception))
        self.assertNotIn("already has an active codex-run turn running", str(ctx_sym.exception))

        with mock.patch.object(
            codex_run.pyzk_file_lock,
            "acquire",
            side_effect=OSError(errno.EIO, "simulated flock I/O error"),
        ):
            with self.assertRaises(codex_run.CodexRunError) as ctx_io:
                codex_run.acquire_thread_lock(ROOT_TID, env)
        self.assertIn("Failed to open thread lock", str(ctx_io.exception))
        self.assertNotIn("already has an active codex-run turn running", str(ctx_io.exception))

    def _extract_meta(self, stderr_text):
        for line in reversed(stderr_text.splitlines()):
            if line.startswith("CODEX_RUN_META="):
                return json.loads(line[len("CODEX_RUN_META="):])
        return None

    def test_cancel_active_run_terminates_process_group_emits_meta_and_allows_resume(self):
        child_pid_file = self.root / "cancel_child.pid"
        tid_file = self.root / "cancel_active.sid"
        out_file = self.root / "preserve_out.txt"
        out_file.write_text("KEEP_PREEXISTING_OUTPUT\n", encoding="utf-8")
        env = self.base_env(
            FAKE_CODEX_MODE="hold_timeout",
            FAKE_CHILD_PID_FILE=str(child_pid_file),
            OPENAI_API_KEY="sk-secret-cancel-leak-test",
        )
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "beta",
                "-e",
                "medium",
                "-C",
                str(self.workspace),
                "--session-id-file",
                str(tid_file),
                "-o",
                str(out_file),
                "Long running task",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        server_pid = None
        child_pid = None
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if bg.poll() is not None:
                    break
                if child_pid_file.is_file() and tid_file.is_file():
                    raw_cpid = child_pid_file.read_text(encoding="utf-8").strip()
                    tid = tid_file.read_text(encoding="utf-8").strip()
                    if raw_cpid.isdigit() and tid and codex_run.active_meta_path(tid, env).is_file():
                        child_pid = int(raw_cpid)
                        break
                time.sleep(0.03)

            self.assertIsNone(bg.poll(), "runner exited prematurely before --cancel")
            self.assertIsNotNone(child_pid, "child pid file did not appear")
            active_meta = json.loads(
                codex_run.active_meta_path(ROOT_TID, env).read_text(encoding="utf-8")
            )
            sock_path = Path(active_meta["socket_path"])
            logs = self.read_logs()
            server_pid = logs[0]["pid"]
            zdotdir_path = Path(logs[0]["zdotdir"])

            cancel_proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", str(tid_file)],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(cancel_proc.returncode, 0, cancel_proc.stderr)
            self.assertNotIn("CODEX_RUN_META=", cancel_proc.stderr)
            cancel_resp = json.loads(cancel_proc.stdout.strip())
            self.assertTrue(cancel_resp.get("ok"), cancel_resp)
            self.assertEqual(cancel_resp.get("action"), "cancel")
            self.assertEqual(cancel_resp.get("state"), "cancelling")
            self.assertEqual(cancel_resp.get("session_id"), ROOT_TID)
            self.assertEqual(cancel_resp.get("thread_id"), ROOT_TID)
            self.assertIn("wait for runner process to exit", cancel_resp.get("message", ""))

            out, err = bg.communicate(timeout=10.0)
            self.assertEqual(bg.returncode, 143, err)
            self.assertEqual(out.strip(), "")
            meta = self._extract_meta(err)
            self.assertIsNotNone(meta, "Expected CODEX_RUN_META in stderr: %s" % err)
            self.assertEqual(meta.get("thread_id"), ROOT_TID)
            self.assertEqual(meta.get("status"), "cancelled")
            self.assertEqual(meta.get("reason"), "cancelled_by_request")
            self.assertIs(meta.get("cleanup_complete"), True)
            self.assertNotIn("sk-secret-cancel-leak-test", err)

            # Pre-existing -o file must NOT be overwritten.
            self.assertEqual(out_file.read_text(encoding="utf-8"), "KEEP_PREEXISTING_OUTPUT\n")

            # Process group & runtime artifacts must be cleaned up.
            for label, pid in (("app-server", server_pid), ("grandchild", child_pid)):
                with self.assertRaises(ProcessLookupError, msg="%s (%d) still alive" % (label, pid)):
                    os.kill(pid, 0)
            self.assertFalse(sock_path.exists())
            self.assertFalse(codex_run.active_meta_path(ROOT_TID, env).exists())
            self.assertFalse(zdotdir_path.exists())

            # First-turn cancelled new session must have persisted initial metadata and be resumable!
            saved = codex_run.load_thread_meta(ROOT_TID, env)
            self.assertEqual(saved.get("thread_id"), ROOT_TID)
            self.assertEqual(saved.get("sandbox"), "read-only")
            self.assertEqual(saved.get("model"), "gpt-6-beta")
            self.assertEqual(saved.get("effort"), "medium")

            resumed = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--resume", str(tid_file), "Resume after cancel"],
                env=self.base_env(FAKE_REPLY_TEXT="RESUMED_OK_AFTER_CANCEL"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertEqual(resumed.stdout.strip(), "RESUMED_OK_AFTER_CANCEL")
            m_rc = self._extract_meta(resumed.stderr)
            self.assertEqual(m_rc["sandbox"], "read-only")
            self.assertEqual(m_rc["model"], "gpt-6-beta")
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)
            for pid in (server_pid, child_pid):
                if pid is not None:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_cancel_escalated_resume_does_not_persist_elevated_sandbox_or_overwrite_output(self):
        tid_file = self.root / "esc_cancel.sid"
        out_file = self.root / "esc_cancel.out"
        first = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "beta",
                "-e",
                "medium",
                "--session-id-file",
                str(tid_file),
                "-o",
                str(out_file),
                "Initial read-only turn",
            ],
            env=self.base_env(FAKE_REPLY_TEXT="INITIAL_RO_RESULT"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "INITIAL_RO_RESULT")
        self.assertEqual(
            codex_run.load_thread_meta(ROOT_TID, self.base_env()).get("sandbox"),
            "read-only",
        )

        # Launch escalated `--resume --yolo` and cancel it mid-turn.
        env_hold = self.base_env(FAKE_CODEX_MODE="hold_timeout")
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--resume",
                str(tid_file),
                "--yolo",
                "-o",
                str(out_file),
                "Escalated turn to be cancelled",
            ],
            env=env_hold,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if bg.poll() is not None:
                    break
                if codex_run.active_meta_path(ROOT_TID, env_hold).is_file():
                    break
                time.sleep(0.03)
            self.assertIsNone(bg.poll())

            c_proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                env=env_hold,
                capture_output=True,
                text=True,
            )
            self.assertEqual(c_proc.returncode, 0, c_proc.stderr)
            out, err = bg.communicate(timeout=10.0)
            self.assertEqual(bg.returncode, 143, err)
            self.assertEqual(out.strip(), "")
            self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "INITIAL_RO_RESULT")
            self.assertEqual(
                codex_run.load_thread_meta(ROOT_TID, env_hold).get("sandbox"),
                "read-only",
            )

            # Next bare --resume must still inherit read-only.
            self.log_file.unlink()
            bare = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--resume", str(tid_file), "Safe follow-up"],
                env=self.base_env(FAKE_REPLY_TEXT="STILL_RO"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(bare.returncode, 0, bare.stderr)
            self.assertEqual(self._extract_meta(bare.stderr)["sandbox"], "read-only")
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)

    def test_duplicate_cancel_is_idempotent_with_already_cancelling(self):
        child_pid_file = self.root / "dup_cancel_child.pid"
        tid_file = self.root / "dup_cancel.sid"
        env = self.base_env(
            FAKE_CODEX_MODE="hold_cancel_ignore_sigterm",
            FAKE_CHILD_PID_FILE=str(child_pid_file),
        )
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file),
                "Ignore SIGTERM task",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        child_pid = None
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if bg.poll() is not None:
                    break
                if (
                    tid_file.is_file()
                    and child_pid_file.is_file()
                    and codex_run.active_meta_path(ROOT_TID, env).is_file()
                ):
                    raw_cpid = child_pid_file.read_text(encoding="utf-8").strip()
                    if raw_cpid.isdigit():
                        child_pid = int(raw_cpid)
                        break
                time.sleep(0.03)
            self.assertIsNone(bg.poll())
            self.assertIsNotNone(child_pid)

            t0 = time.monotonic()
            first_cancel = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", str(tid_file)],
                env=env,
                capture_output=True,
                text=True,
            )
            first_elapsed = time.monotonic() - t0
            self.assertEqual(first_cancel.returncode, 0, first_cancel.stderr)
            first_resp = json.loads(first_cancel.stdout.strip())
            self.assertEqual(first_resp.get("state"), "cancelling")
            # Ack must be immediate and NOT wait for the 2.0s SIGTERM grace window.
            self.assertLess(first_elapsed, 1.5)

            # Second cancel while SIGTERM grace is still running must return exit 0 + already_cancelling.
            second_cancel = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", str(tid_file)],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(second_cancel.returncode, 0, second_cancel.stderr)
            second_resp = json.loads(second_cancel.stdout.strip())
            self.assertTrue(second_resp.get("ok"), second_resp)
            self.assertEqual(second_resp.get("state"), "already_cancelling")

            _, err = bg.communicate(timeout=10.0)
            self.assertEqual(bg.returncode, 143, err)
            meta = self._extract_meta(err)
            self.assertIsNotNone(meta)
            self.assertIs(meta.get("cleanup_complete"), True)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_cancel_is_not_blocked_by_in_flight_hanging_steer(self):
        tid_file = self.root / "cancel_vs_steer.sid"
        env = self.base_env(
            FAKE_CODEX_MODE="hang_steer_rpc",
            FAKE_STEER_HANG="10.0",
        )
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file),
                "Turn with hanging steer",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        steer_box = {}
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if tid_file.is_file() and codex_run.active_meta_path(ROOT_TID, env).is_file():
                    logs = self.read_logs()
                    if any("rpc_in" in e and e["rpc_in"].get("method") == "turn/start" for e in logs):
                        time.sleep(0.05)
                        break
                time.sleep(0.02)

            def run_blocking_steer():
                steer_box["proc"] = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT_PATH),
                        "--steer",
                        str(tid_file),
                        "--timeout",
                        "8.0",
                        "BLOCKING_STEER_MSG",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                )

            t_steer = threading.Thread(target=run_blocking_steer, daemon=True)
            t_steer.start()

            # Wait deterministically until fake app-server receives turn/steer and is hanging on it.
            rpc_deadline = time.monotonic() + 5.0
            while time.monotonic() < rpc_deadline:
                logs = self.read_logs()
                if any("rpc_in" in e and e["rpc_in"].get("method") == "turn/steer" for e in logs):
                    break
                time.sleep(0.02)

            t0 = time.monotonic()
            cancel_proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", str(tid_file), "--timeout", "3.0"],
                env=env,
                capture_output=True,
                text=True,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(cancel_proc.returncode, 0, cancel_proc.stderr)
            self.assertLess(elapsed, 2.0, "Cancel was delayed by hanging steer (%.2fs)" % elapsed)
            cancel_resp = json.loads(cancel_proc.stdout.strip())
            self.assertEqual(cancel_resp.get("state"), "cancelling")

            _, err = bg.communicate(timeout=10.0)
            self.assertEqual(bg.returncode, 143, err)
            t_steer.join(timeout=5.0)
            self.assertFalse(t_steer.is_alive())
            self.assertEqual(steer_box["proc"].returncode, 1)
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)

    def test_cancel_aborts_subagent_drain_without_auto_continue(self):
        tid_file = self.root / "cancel_drain.sid"
        env = self.base_env(FAKE_CODEX_MODE="subagent_hang_drain")
        bg = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file),
                "Spawn hanging subagent",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if tid_file.is_file() and codex_run.active_meta_path(ROOT_TID, env).is_file():
                    logs = self.read_logs()
                    if any("rpc_in" in e and e["rpc_in"].get("method") == "turn/start" for e in logs):
                        time.sleep(0.15)
                        break
                time.sleep(0.02)

            c_proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", str(tid_file)],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(c_proc.returncode, 0, c_proc.stderr)
            out, err = bg.communicate(timeout=10.0)
            self.assertEqual(bg.returncode, 143, err)
            self.assertEqual(out.strip(), "")
            self.assertNotIn("triggering root auto-continue", err)
            meta = self._extract_meta(err)
            self.assertIsNotNone(meta)
            self.assertEqual(meta.get("status"), "cancelled")
            self.assertEqual(meta.get("auto_continues"), 0)
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)

    def test_cancel_no_active_run_exit_3_sid_short_wait_and_steer_clear_error(self):
        # 1. Brand new nonexistent state dir: --cancel <uuid> returns 3 and does NOT create state dir.
        fresh_state = self.root / "never_created_state"
        fresh_env = self.base_env(CODEX_RUN_STATE_DIR=str(fresh_state))
        t0 = time.monotonic()
        no_uuid = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
            env=fresh_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(no_uuid.returncode, 3, no_uuid.stderr)
        self.assertLess(time.monotonic() - t0, 1.5, "UUID literal should not wait for a file")
        self.assertFalse(fresh_state.exists(), "--cancel must not create state directories")
        self.assertNotIn("CODEX_RUN_META=", no_uuid.stderr)

        # 2. Already finished session returns exit 3.
        tid_file = self.root / "done_session.sid"
        finished = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "-m",
                "gamma",
                "-e",
                "low",
                "--session-id-file",
                str(tid_file),
                "Quick finish",
            ],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(finished.returncode, 0, finished.stderr)
        cancel_finished = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--cancel", str(tid_file)],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(cancel_finished.returncode, 3, cancel_finished.stderr)

        # 3. Nonexistent .sid path short-waits min(3.0, timeout) then returns exit 3 (NOT "invalid UUID").
        missing_sid = self.root / "never_appears.sid"
        t0 = time.monotonic()
        missing_cancel = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--cancel", str(missing_sid), "--timeout", "0.25"],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(missing_cancel.returncode, 3, missing_cancel.stderr)
        self.assertGreaterEqual(elapsed, 0.2)
        self.assertLess(elapsed, 2.0)
        self.assertNotIn("invalid uuid", missing_cancel.stderr.lower())
        self.assertIn("does not exist", missing_cancel.stderr.lower())

        # Same nonexistent .sid path via --steer gives clear file-not-found error (NOT "invalid UUID").
        missing_steer = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--steer",
                str(missing_sid),
                "--timeout",
                "0.2",
                "Hello",
            ],
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(missing_steer.returncode, 1)
        self.assertNotIn("invalid uuid", missing_steer.stderr.lower())
        self.assertIn("does not exist", missing_steer.stderr.lower())

        # Relative bare *.sid name also treated as path, not invalid UUID.
        rel_missing = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--cancel", "missing_bare.sid", "--timeout", "0.15"],
            cwd=str(self.workspace),
            env=self.base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(rel_missing.returncode, 3, rel_missing.stderr)

        # 4. Existing invalid file / directory / non-path garbage string immediately returns exit 1.
        bad_sid_file = self.root / "bad_content.sid"
        bad_sid_file.write_text("not-a-uuid\n", encoding="utf-8")
        for bad_target in (str(bad_sid_file), str(self.workspace), "garbage-not-uuid"):
            t0 = time.monotonic()
            bad_proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", bad_target, "--timeout", "5.0"],
                env=self.base_env(),
                capture_output=True,
                text=True,
            )
            self.assertEqual(bad_proc.returncode, 1, "target=%s stderr=%s" % (bad_target, bad_proc.stderr))
            self.assertLess(time.monotonic() - t0, 1.5, "Invalid target %s should fail immediately" % bad_target)

        # 5. Delayed .sid file appearing within startup window (after ~0.25s) succeeds!
        delayed_sid = self.root / "delayed_start.sid"
        env_delay = self.base_env()
        srv = codex_run.SteerServer(
            ROOT_TID,
            lambda req: {
                "ok": True,
                "action": "cancel",
                "state": "cancelling",
                "session_id": ROOT_TID,
                "thread_id": ROOT_TID,
            },
            env_delay,
        )
        srv.start()

        def write_later():
            time.sleep(0.25)
            codex_run.atomic_write_text(delayed_sid, ROOT_TID + "\n")

        writer = threading.Thread(target=write_later, daemon=True)
        writer.start()
        try:
            delayed_res = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", str(delayed_sid), "--timeout", "5.0"],
                env=env_delay,
                capture_output=True,
                text=True,
            )
            self.assertEqual(delayed_res.returncode, 0, delayed_res.stderr)
            resp = json.loads(delayed_res.stdout.strip())
            self.assertEqual(resp.get("state"), "cancelling")
        finally:
            writer.join(timeout=2.0)
            srv.close()

    def test_cancel_already_finishing_rejected_with_exit_3_and_preserves_completed_output(self):
        out_file = self.root / "finishing_out.txt"
        env = self.base_env(FAKE_REPLY_TEXT="COMPLETED_FINAL_OUTPUT")
        entered_finishing = threading.Event()
        allow_commit = threading.Event()
        real_save_meta = codex_run.save_thread_meta
        save_calls = [0]

        def pausing_save_meta(tid, meta, environment=None):
            save_calls[0] += 1
            # First call is initial new-thread metadata (rid==2); second call is final commit in finishing state.
            if save_calls[0] == 2:
                entered_finishing.set()
                allow_commit.wait(timeout=5.0)
            return real_save_meta(tid, meta, environment)

        result_holder = {}
        captured_out = io.StringIO()
        captured_err = io.StringIO()

        def runner():
            with mock.patch.object(codex_run, "save_thread_meta", side_effect=pausing_save_meta):
                with mock.patch.object(sys, "stdout", captured_out):
                    result_holder["rc"] = codex_run.run_codex_app_server(
                        task="Quick finishing task",
                        cwd=str(self.workspace),
                        sandbox="read-only",
                        model="gamma",
                        effort="low",
                        output_file=str(out_file),
                        stderr=captured_err,
                        environment=env,
                    )

        t = threading.Thread(target=runner, daemon=True)
        t.start()
        try:
            self.assertTrue(
                entered_finishing.wait(timeout=5.0),
                "Runner did not reach finishing commit point",
            )
            # Send --cancel while runner is in `finishing`: must be rejected with exit 3!
            cancel_proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(cancel_proc.returncode, 3, cancel_proc.stderr)
            self.assertIn("already finishing", cancel_proc.stderr.lower())
            fin_resp = json.loads(cancel_proc.stdout.strip())
            self.assertIs(fin_resp.get("ok"), False)
            self.assertEqual(fin_resp.get("action"), "cancel")
            self.assertEqual(fin_resp.get("state"), "already_finishing")
            self.assertEqual(fin_resp.get("session_id"), ROOT_TID)
            self.assertEqual(fin_resp.get("thread_id"), ROOT_TID)
            self.assertIn("already finishing", str(fin_resp.get("error", "")).lower())
        finally:
            allow_commit.set()
            t.join(timeout=5.0)

        self.assertEqual(result_holder.get("rc"), 0, captured_err.getvalue())
        self.assertEqual(captured_out.getvalue().strip(), "COMPLETED_FINAL_OUTPUT")
        self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "COMPLETED_FINAL_OUTPUT")

    def test_cancel_cleanup_failure_exits_1_with_cleanup_complete_false_meta(self):
        out_file = self.root / "cleanup_fail_out.txt"
        out_file.write_text("UNTOUCHED_OUT\n", encoding="utf-8")
        env = self.base_env(FAKE_CODEX_MODE="hold_timeout")
        real_stop = codex_run.stop_process_group
        spawned_procs = []

        def fake_failed_stop(proc, grace_seconds=codex_run.PROCESS_KILL_GRACE_SECONDS, pgid=None):
            if proc is not None:
                spawned_procs.append(proc)
            return False

        result_holder = {}
        captured_out = io.StringIO()
        captured_err = io.StringIO()

        def runner():
            with mock.patch.object(codex_run, "stop_process_group", side_effect=fake_failed_stop):
                with mock.patch.object(sys, "stdout", captured_out):
                    result_holder["rc"] = codex_run.run_codex_app_server(
                        task="Cleanup fail task",
                        cwd=str(self.workspace),
                        sandbox="read-only",
                        model="gamma",
                        effort="low",
                        output_file=str(out_file),
                        stderr=captured_err,
                        environment=env,
                    )

        t = threading.Thread(target=runner, daemon=True)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if codex_run.active_meta_path(ROOT_TID, env).is_file():
                    break
                time.sleep(0.02)
            self.assertTrue(codex_run.active_meta_path(ROOT_TID, env).is_file())

            cancel_proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(cancel_proc.returncode, 0, cancel_proc.stderr)
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(result_holder.get("rc"), 1)
            self.assertEqual(captured_out.getvalue().strip(), "")
            self.assertEqual(out_file.read_text(encoding="utf-8"), "UNTOUCHED_OUT\n")
            meta = self._extract_meta(captured_err.getvalue())
            self.assertIsNotNone(meta, captured_err.getvalue())
            self.assertEqual(meta.get("status"), "cancelled")
            self.assertEqual(meta.get("reason"), "process_group_cleanup_failed")
            self.assertIs(meta.get("cleanup_complete"), False)
            self.assertEqual(meta.get("cancel_reason"), "cancelled_by_request")
        finally:
            for p in spawned_procs:
                real_stop(p, grace_seconds=0.2)
                for pipe in (p.stdin, p.stdout, p.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass

    def test_cancel_wins_terminal_lock_after_turn_completed_aborts_output_and_exits_143(self):
        out_file = self.root / "race_out.txt"
        out_file.write_text("KEEP_BEFORE_RACE\n", encoding="utf-8")
        env = self.base_env(FAKE_REPLY_TEXT="MUST_NOT_BE_WRITTEN")
        real_loads = codex_run.json.loads
        triggered = [False]

        def racing_loads(text, *args, **kwargs):
            obj = real_loads(text, *args, **kwargs)
            if (
                not triggered[0]
                and isinstance(obj, dict)
                and obj.get("method") == "turn/completed"
                and (obj.get("params") or {}).get("threadId") == ROOT_TID
            ):
                triggered[0] = True
                # Cancel wins state_lock right before main loop finishes turn/completed and transitions to finishing.
                c_resp = codex_run.cancel_active_run(ROOT_TID, environment=env)
                self.assertEqual(c_resp.get("state"), "cancelling")
            return obj

        captured_out = io.StringIO()
        captured_err = io.StringIO()
        with mock.patch.object(codex_run.json, "loads", side_effect=racing_loads):
            with mock.patch.object(sys, "stdout", captured_out):
                rc = codex_run.run_codex_app_server(
                    task="Racing completion task",
                    cwd=str(self.workspace),
                    sandbox="read-only",
                    model="gamma",
                    effort="low",
                    output_file=str(out_file),
                    stderr=captured_err,
                    environment=env,
                )

        self.assertTrue(triggered[0], "Racing hook did not fire on turn/completed")
        self.assertEqual(rc, 143, captured_err.getvalue())
        self.assertEqual(captured_out.getvalue().strip(), "")
        self.assertEqual(out_file.read_text(encoding="utf-8"), "KEEP_BEFORE_RACE\n")
        meta = self._extract_meta(captured_err.getvalue())
        self.assertIsNotNone(meta, captured_err.getvalue())
        self.assertEqual(meta.get("status"), "cancelled")
        self.assertEqual(meta.get("reason"), "cancelled_by_request")
        self.assertIs(meta.get("cleanup_complete"), True)

    def test_cancel_cli_mutual_exclusions_anti_nesting_and_nonblocking_stdin(self):
        env = self.base_env()
        prompt_file = self.root / "cancel_prompt.txt"
        prompt_file.write_text("Prompt text", encoding="utf-8")

        # 1. All mutually exclusive flags + compat aliases -> exit 2
        conflict_cases = (
            ["--cancel", ROOT_TID, "--resume", ROOT_TID],
            ["--cancel", ROOT_TID, "--steer", ROOT_TID],
            ["--cancel", ROOT_TID, "--list-models"],
            ["--cancel", ROOT_TID, "--profile", "deepseek"],
            ["--cancel", ROOT_TID, "positional task"],
            ["--cancel", ROOT_TID, "--prompt-file", str(prompt_file)],
            ["--cancel", ROOT_TID, "-m", "gamma"],
            ["--cancel", ROOT_TID, "-e", "low"],
            ["--cancel", ROOT_TID, "-C", str(self.workspace)],
            ["--cancel", ROOT_TID, "-s", "read-only"],
            ["--cancel", ROOT_TID, "--write"],
            ["--cancel", ROOT_TID, "--yolo"],
            ["--cancel", ROOT_TID, "--session-id-file", str(self.root / "a.sid")],
            ["--cancel", ROOT_TID, "--thread-id-file", str(self.root / "b.sid")],
            ["--cancel", ROOT_TID, "--conversation-file", str(self.root / "c.sid")],
            ["--cancel", ROOT_TID, "-o", str(self.root / "out.txt")],
            ["--cancel", ROOT_TID, "--timeout", "0"],
            ["--cancel", ROOT_TID, "--timeout", "-1"],
            ["--cancel", ROOT_TID, "--timeout", "nan"],
            ["--cancel", ROOT_TID, "--timeout", "inf"],
            ["--cancel", ROOT_TID, "--timeout", "-inf"],
        )
        for bad_args in conflict_cases:
            res = subprocess.run(
                [sys.executable, str(SCRIPT_PATH)] + bad_args,
                env=self.base_env(CODEX_RUN_ACTIVE="1"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                res.returncode,
                2,
                "Expected exit 2 for %r (even when nested); got %d stderr=%s"
                % (bad_args, res.returncode, res.stderr),
            )

        # 2. All three anti-nesting markers reject --cancel with exit 1.
        srv = codex_run.SteerServer(
            ROOT_TID,
            lambda req: {"ok": True, "action": "cancel", "state": "cancelling", "session_id": ROOT_TID},
            env,
        )
        srv.start()
        try:
            for marker in ("CODEX_RUN_ACTIVE", "CLAUDE_RUN_ACTIVE", "AGY_RUN_ACTIVE"):
                nested = subprocess.run(
                    [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                    env=self.base_env(**{marker: "1"}),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(nested.returncode, 1, "marker=%s stderr=%s" % (marker, nested.stderr))
                self.assertIn(marker, nested.stderr)

            # 3. --cancel MUST NOT block reading from an open stdin pipe that never closes!
            r_fd, w_fd = os.pipe()
            try:
                proc = subprocess.Popen(
                    [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                    stdin=r_fd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                    text=True,
                )
                out, err = proc.communicate(timeout=3.0)
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual(json.loads(out.strip()).get("state"), "cancelling")
            finally:
                os.close(r_fd)
                os.close(w_fd)
        finally:
            srv.close()

    def test_control_socket_action_whitelist_legacy_compat_old_server_and_timeouts(self):
        env = self.base_env()
        received = []

        def recorder(req):
            received.append(req)
            if req.get("action") == "cancel":
                return {
                    "ok": True,
                    "action": "cancel",
                    "state": "cancelling",
                    "session_id": ROOT_TID,
                    "thread_id": ROOT_TID,
                }
            return {"ok": True, "action": req.get("action"), "echo": req.get("text")}

        srv = codex_run.SteerServer(ROOT_TID, recorder, env)
        srv.start()
        try:
            def send_raw(obj):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(3.0)
                    s.connect(str(srv.sock_path))
                    s.sendall((json.dumps(obj) + "\n").encode("utf-8"))
                    data = b""
                    while b"\n" not in data:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                return json.loads(data.decode("utf-8").strip())

            # Unknown action, explicit null action, and missing action without text must be rejected.
            for bad_payload in (
                {"action": "bogus"},
                {"action": "interrupt", "text": "x"},
                {"action": ""},
                {"action": None, "text": "should_not_default_to_steer"},
                {"action": 123},
                {},
            ):
                resp = send_raw(bad_payload)
                self.assertFalse(resp.get("ok"), bad_payload)
                self.assertIn("unknown action", str(resp.get("error", "")).lower())

            # Non-string or blank steer text must be rejected before enqueueing to handler.
            for bad_text_payload in (
                {"action": "steer", "text": 123},
                {"action": "steer", "text": {"nested": "obj"}},
                {"action": "steer", "text": ["list"]},
                {"action": "steer", "text": None},
                {"action": "steer", "text": "   "},
                {"action": "steer"},
                {"text": 456},
                {"text": "   "},
            ):
                resp = send_raw(bad_text_payload)
                self.assertFalse(resp.get("ok"), bad_text_payload)
                self.assertEqual(resp.get("status"), "not_sent", bad_text_payload)
                self.assertEqual(received, [], "Invalid steer payload must not reach handler: %r" % (bad_text_payload,))

            # Legacy client without `action` but with `text` is normalized to "steer".
            legacy_resp = send_raw({"text": "LEGACY_STEER_OK"})
            self.assertTrue(legacy_resp.get("ok"), legacy_resp)
            self.assertEqual(legacy_resp.get("action"), "steer")
            self.assertEqual(legacy_resp.get("echo"), "LEGACY_STEER_OK")

            # Explicit cancel is allowed.
            cancel_resp = send_raw({"action": "cancel"})
            self.assertTrue(cancel_resp.get("ok"), cancel_resp)
            self.assertEqual(cancel_resp.get("state"), "cancelling")
            self.assertEqual([r.get("action") for r in received], ["steer", "cancel"])
        finally:
            srv.close()

        # Old server returning "invalid steer request action", "unknown action", or real legacy
        # codex-run "Empty steer message." -> exit 1 readable error.
        for old_err in (
            "invalid steer request action",
            "unknown action: 'cancel'",
            "Empty steer message.",
        ):
            old_srv = codex_run.SteerServer(
                ROOT_TID,
                lambda req, msg=old_err: {"ok": False, "error": msg},
                env,
            )
            old_srv.start()
            try:
                old_cli = subprocess.run(
                    [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(old_cli.returncode, 1, old_cli.stdout)
                self.assertIn("older version that does not support --cancel", old_cli.stderr)
            finally:
                old_srv.close()

        # Post-send timeout (server accepts and hangs without replying) -> exit 1 (status unknown).
        hang_release = threading.Event()
        hang_srv = codex_run.SteerServer(
            ROOT_TID,
            lambda req: (hang_release.wait(timeout=3.0), {"ok": True, "state": "cancelling"})[1],
            env,
        )
        hang_srv.start()
        try:
            post_to = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID, "--timeout", "0.2"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(post_to.returncode, 1, post_to.stderr)
            self.assertIn("status is unknown", post_to.stderr.lower())
        finally:
            hang_release.set()
            hang_srv.close()

        # Unsafe socket path (e.g., untrusted dir in active meta) -> exit 1 (NOT 3).
        codex_run.atomic_write_text(
            codex_run.active_meta_path(ROOT_TID, env),
            json.dumps({"thread_id": ROOT_TID, "socket_path": "/tmp/untrusted-dir-nope/x.sock"}) + "\n",
        )
        unsafe_cli = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(unsafe_cli.returncode, 1, unsafe_cli.stderr)
        self.assertIn("outside trusted", unsafe_cli.stderr.lower())

        # Pre-send connect timeout -> exit 124.
        with mock.patch.object(codex_run, "_validate_steer_socket_path"):
            with mock.patch.object(
                codex_run.socket.socket,
                "connect",
                side_effect=socket.timeout("simulated connect timeout"),
            ):
                with mock.patch.dict(os.environ, env, clear=True):
                    captured_err = io.StringIO()
                    with mock.patch.object(sys, "stderr", captured_err):
                        rc = codex_run.main(["--cancel", ROOT_TID, "--timeout", "1.0"])
        self.assertEqual(rc, 124, captured_err.getvalue())

    def test_exception_exit_and_cancel_race_atomic_under_single_lock(self):
        # Order A: --cancel acquires state_lock BEFORE CodexRunError handler commits failure.
        # Client receives exit 0 (state="cancelling") and runner converges on cancelled (exit 143 + META).
        env_a = self.base_env(FAKE_CODEX_MODE="hold_timeout")
        out_a = self.root / "race_exc_a.out"
        out_a.write_text("KEEP_A\n", encoding="utf-8")
        server_ready_a = threading.Event()
        allow_exc_a = threading.Event()
        real_write_line = codex_run.write_line_utf8

        def fail_after_cancel_write(text, stream):
            if str(text).startswith("CODEX_THREAD_ID="):
                server_ready_a.set()
                allow_exc_a.wait(timeout=5.0)
                raise codex_run.CodexRunError("simulated mid-run error after cancel")
            return real_write_line(text, stream)

        holder_a = {}
        err_a = io.StringIO()
        stdout_a = io.StringIO()

        def runner_a():
            with mock.patch.object(codex_run, "write_line_utf8", side_effect=fail_after_cancel_write):
                with mock.patch.object(sys, "stdout", stdout_a):
                    try:
                        holder_a["rc"] = codex_run.run_codex_app_server(
                            task="Race cancel first",
                            cwd=str(self.workspace),
                            sandbox="read-only",
                            model="gamma",
                            effort="low",
                            output_file=str(out_a),
                            stderr=err_a,
                            environment=env_a,
                        )
                    except Exception as exc:
                        holder_a["exc"] = exc

        t_a = threading.Thread(target=runner_a, daemon=True)
        t_a.start()
        try:
            self.assertTrue(server_ready_a.wait(timeout=5.0), "SteerServer did not become ready")
            c_a = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                env=env_a,
                capture_output=True,
                text=True,
            )
            self.assertEqual(c_a.returncode, 0, c_a.stderr)
            self.assertEqual(json.loads(c_a.stdout.strip()).get("state"), "cancelling")
        finally:
            allow_exc_a.set()
            t_a.join(timeout=10.0)

        self.assertFalse(t_a.is_alive())
        self.assertNotIn("exc", holder_a)
        self.assertEqual(holder_a.get("rc"), 143, err_a.getvalue())
        self.assertEqual(out_a.read_text(encoding="utf-8"), "KEEP_A\n")
        meta_a = self._extract_meta(err_a.getvalue())
        self.assertIsNotNone(meta_a, err_a.getvalue())
        self.assertEqual(meta_a.get("status"), "cancelled")
        self.assertEqual(meta_a.get("reason"), "cancelled_by_request")
        self.assertIs(meta_a.get("cleanup_complete"), True)

        # Order B: CodexRunError handler acquires state_lock FIRST and commits failed + loop_closed.
        # While SteerServer is still open before finally closes it, --cancel MUST be rejected
        # with exit 3 + structured JSON `already_finishing`, and runner raises CodexRunError.
        env_b = self.base_env(FAKE_CODEX_MODE="hold_timeout")
        exc_committed_b = threading.Event()
        allow_cleanup_b = threading.Event()
        real_stop_pg = codex_run.stop_process_group

        def fail_immediately_write(text, stream):
            if str(text).startswith("CODEX_THREAD_ID="):
                raise codex_run.CodexRunError("simulated mid-run error before cancel")
            return real_write_line(text, stream)

        def pausing_stop_pg(proc, grace_seconds=codex_run.PROCESS_KILL_GRACE_SECONDS, pgid=None):
            exc_committed_b.set()
            allow_cleanup_b.wait(timeout=5.0)
            return real_stop_pg(proc, grace_seconds=grace_seconds, pgid=pgid)

        holder_b = {}
        err_b = io.StringIO()
        stdout_b = io.StringIO()

        def runner_b():
            with mock.patch.object(codex_run, "write_line_utf8", side_effect=fail_immediately_write):
                with mock.patch.object(codex_run, "stop_process_group", side_effect=pausing_stop_pg):
                    with mock.patch.object(sys, "stdout", stdout_b):
                        try:
                            holder_b["rc"] = codex_run.run_codex_app_server(
                                task="Race exception first",
                                cwd=str(self.workspace),
                                sandbox="read-only",
                                model="gamma",
                                effort="low",
                                stderr=err_b,
                                environment=env_b,
                            )
                        except codex_run.CodexRunError as exc:
                            holder_b["exc"] = exc

        t_b = threading.Thread(target=runner_b, daemon=True)
        t_b.start()
        try:
            self.assertTrue(
                exc_committed_b.wait(timeout=5.0),
                "Exception handler did not reach cleanup barrier",
            )
            c_b = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                env=env_b,
                capture_output=True,
                text=True,
            )
            self.assertEqual(c_b.returncode, 3, c_b.stderr)
            resp_b = json.loads(c_b.stdout.strip())
            self.assertIs(resp_b.get("ok"), False)
            self.assertEqual(resp_b.get("action"), "cancel")
            self.assertEqual(resp_b.get("state"), "already_finishing")
            self.assertIn("already finishing", str(resp_b.get("error", "")).lower())
        finally:
            allow_cleanup_b.set()
            t_b.join(timeout=10.0)

        self.assertFalse(t_b.is_alive())
        self.assertIn("exc", holder_b)
        self.assertIn("simulated mid-run error before cancel", str(holder_b["exc"]))
        self.assertIsNone(self._extract_meta(err_b.getvalue()))

    def test_cancel_accepted_then_signal_still_runs_cancel_finalization(self):
        real_write_line = codex_run.write_line_utf8
        real_stop = codex_run.stop_process_group

        cases = (
            ("sigint_clean", lambda: KeyboardInterrupt(), True, 143, "cancelled_by_request"),
            ("sigterm_clean", lambda: codex_run.Cancelled(signal.SIGTERM), True, 143, "cancelled_by_request"),
            ("sigint_cleanup_fail", lambda: KeyboardInterrupt(), False, 1, "process_group_cleanup_failed"),
            ("sigterm_cleanup_fail", lambda: codex_run.Cancelled(signal.SIGTERM), False, 1, "process_group_cleanup_failed"),
        )
        for label, exc_factory, cleanup_ok, expected_rc, expected_reason in cases:
            env = self.base_env(FAKE_CODEX_MODE="hold_timeout")
            out_file = self.root / ("sig_after_cancel_%s.out" % label)
            out_file.write_text("KEEP_%s\n" % label, encoding="utf-8")
            server_ready = threading.Event()
            allow_signal_exc = threading.Event()
            spawned_procs = []

            def hooked_write(text, stream):
                if str(text).startswith("CODEX_THREAD_ID="):
                    server_ready.set()
                    allow_signal_exc.wait(timeout=5.0)
                    raise exc_factory()
                return real_write_line(text, stream)

            def hooked_stop(proc, grace_seconds=codex_run.PROCESS_KILL_GRACE_SECONDS, pgid=None):
                if proc is not None:
                    spawned_procs.append(proc)
                if cleanup_ok:
                    return real_stop(proc, grace_seconds=grace_seconds, pgid=pgid)
                return False

            holder = {}
            captured_err = io.StringIO()
            captured_out = io.StringIO()

            def runner():
                with mock.patch.object(codex_run, "write_line_utf8", side_effect=hooked_write):
                    with mock.patch.object(codex_run, "stop_process_group", side_effect=hooked_stop):
                        with mock.patch.object(sys, "stdout", captured_out):
                            try:
                                holder["rc"] = codex_run.run_codex_app_server(
                                    task="Signal after cancel %s" % label,
                                    cwd=str(self.workspace),
                                    sandbox="read-only",
                                    model="gamma",
                                    effort="low",
                                    output_file=str(out_file),
                                    stderr=captured_err,
                                    environment=env,
                                )
                            except BaseException as exc:
                                holder["exc"] = exc

            t = threading.Thread(target=runner, daemon=True)
            t.start()
            try:
                self.assertTrue(
                    server_ready.wait(timeout=5.0),
                    "%s: SteerServer did not become ready" % label,
                )
                c_proc = subprocess.run(
                    [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(c_proc.returncode, 0, "%s: %s" % (label, c_proc.stderr))
                self.assertEqual(json.loads(c_proc.stdout.strip()).get("state"), "cancelling")
            finally:
                allow_signal_exc.set()
                t.join(timeout=10.0)
                if not cleanup_ok:
                    for p in spawned_procs:
                        real_stop(p, grace_seconds=0.2)
                        for pipe in (p.stdin, p.stdout, p.stderr):
                            if pipe is not None:
                                try:
                                    pipe.close()
                                except OSError:
                                    pass

            self.assertFalse(t.is_alive(), "%s: runner thread hung" % label)
            self.assertNotIn("exc", holder, "%s: unexpected escaped exception %r" % (label, holder.get("exc")))
            self.assertEqual(holder.get("rc"), expected_rc, "%s: %s" % (label, captured_err.getvalue()))
            self.assertEqual(captured_out.getvalue().strip(), "", label)
            self.assertEqual(out_file.read_text(encoding="utf-8"), "KEEP_%s\n" % label)
            meta = self._extract_meta(captured_err.getvalue())
            self.assertIsNotNone(meta, "%s: missing CODEX_RUN_META in %s" % (label, captured_err.getvalue()))
            self.assertEqual(meta.get("status"), "cancelled", label)
            self.assertEqual(meta.get("reason"), expected_reason, label)
            self.assertIs(meta.get("cleanup_complete"), cleanup_ok, label)
            if not cleanup_ok:
                self.assertEqual(meta.get("cancel_reason"), "cancelled_by_request", label)

        # Conversely, when KeyboardInterrupt or Cancelled(SIGTERM) wins BEFORE --cancel,
        # original 130 / re-raised Cancelled semantics are preserved and late --cancel gets exit 3.
        for label, exc_factory in (
            ("sigint_first", lambda: KeyboardInterrupt()),
            ("sigterm_first", lambda: codex_run.Cancelled(signal.SIGTERM)),
        ):
            env = self.base_env(FAKE_CODEX_MODE="hold_timeout")
            sig_committed = threading.Event()
            allow_cleanup = threading.Event()

            def fail_sig_write(text, stream):
                if str(text).startswith("CODEX_THREAD_ID="):
                    raise exc_factory()
                return real_write_line(text, stream)

            def pause_stop(proc, grace_seconds=codex_run.PROCESS_KILL_GRACE_SECONDS, pgid=None):
                sig_committed.set()
                allow_cleanup.wait(timeout=5.0)
                return real_stop(proc, grace_seconds=grace_seconds, pgid=pgid)

            holder = {}
            captured_err = io.StringIO()

            def runner():
                with mock.patch.object(codex_run, "write_line_utf8", side_effect=fail_sig_write):
                    with mock.patch.object(codex_run, "stop_process_group", side_effect=pause_stop):
                        try:
                            holder["rc"] = codex_run.run_codex_app_server(
                                task="Signal first %s" % label,
                                cwd=str(self.workspace),
                                sandbox="read-only",
                                model="gamma",
                                effort="low",
                                stderr=captured_err,
                                environment=env,
                            )
                        except BaseException as exc:
                            holder["exc"] = exc

            t = threading.Thread(target=runner, daemon=True)
            t.start()
            try:
                self.assertTrue(sig_committed.wait(timeout=5.0), "%s: barrier missed" % label)
                late_c = subprocess.run(
                    [sys.executable, str(SCRIPT_PATH), "--cancel", ROOT_TID],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(late_c.returncode, 3, "%s: %s" % (label, late_c.stderr))
                self.assertEqual(json.loads(late_c.stdout.strip()).get("state"), "already_finishing")
            finally:
                allow_cleanup.set()
                t.join(timeout=10.0)

            self.assertFalse(t.is_alive(), label)
            meta = self._extract_meta(captured_err.getvalue())
            if label == "sigint_first":
                self.assertNotIn("exc", holder)
                self.assertEqual(holder.get("rc"), 130)
                self.assertIsNotNone(meta, label)
                self.assertEqual(meta.get("exit_code"), 130)
                self.assertNotEqual(meta.get("reason"), "cancelled_by_request")
            else:
                self.assertIsNone(meta, label)
                self.assertIsInstance(holder.get("exc"), codex_run.Cancelled)
                self.assertEqual(holder["exc"].signum, signal.SIGTERM)

    def test_policy_guard_exit86_taint_breaker_unknown_raw_error_and_soft_refusal(self):
        out_file = self.root / "keep.out"
        out_file.write_text("KEEP_EXISTING_OUTPUT\n", encoding="utf-8")
        tid_file = self.root / "tainted.sid"

        # 1. cyber_policy with willRetry=True: instant kill, exit 86, -o untouched, .sid tainted, breaker opened
        t0 = time.monotonic()
        p_cyber = subprocess.run(
            [
                sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low",
                "-C", str(self.workspace), "--session-id-file", str(tid_file),
                "-o", str(out_file), "test cyber",
            ],
            env=self.base_env(FAKE_CODEX_MODE="policy_cyber_willretry"),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(p_cyber.returncode, 86, p_cyber.stderr)
        self.assertLess(time.monotonic() - t0, 10.0)
        self.assertEqual(out_file.read_text(encoding="utf-8"), "KEEP_EXISTING_OUTPUT\n")
        m_cyber = self._extract_meta(p_cyber.stderr)
        self.assertTrue(m_cyber["policy_blocked"])
        self.assertEqual(m_cyber["exit_code"], 86)
        self.assertEqual(m_cyber["policy_code"], "cyber_policy")
        self.assertFalse(m_cyber["retryable"])
        self.assertEqual(m_cyber["channel"], "openai-main")
        self.assertEqual(m_cyber["raw_error"]["error"]["codexErrorInfo"], "cyber_policy")
        self.assertTrue(m_cyber["raw_error"]["willRetry"])

        # 2. --resume on tainted .sid short-circuits locally (0 new app-server spawns)
        logs_before = len(self.read_logs())
        p_res = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--resume", str(tid_file), "follow up"],
            env=self.base_env(),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p_res.returncode, 86, p_res.stderr)
        self.assertEqual(len(self.read_logs()), logs_before)
        m_res = self._extract_meta(p_res.stderr)
        self.assertEqual(m_res["exit_reason"], "tainted_session")
        self.assertEqual(m_res["policy_code"], "tainted_session")

        # 3. Fresh run on openai-main short-circuits due to permanent breaker (0 new spawns)
        p_brk = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "-C", str(self.workspace), "fresh"],
            env=self.base_env(),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p_brk.returncode, 86, p_brk.stderr)
        self.assertEqual(len(self.read_logs()), logs_before)
        m_brk = self._extract_meta(p_brk.stderr)
        self.assertEqual(m_brk["exit_reason"], "circuit_open")
        self.assertEqual(m_brk["policy_code"], "circuit_open")

        # 4. Separate profile channel (codex-profile-deepseek) is NOT blocked by openai-main breaker
        p_prof = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--profile", "deepseek", "-C", str(self.workspace), "isolated"],
            env=self.base_env(API_KEY_DEEPSEEK="test-placeholder"),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(p_prof.returncode, 0, p_prof.stderr)
        m_prof = self._extract_meta(p_prof.stderr)
        self.assertEqual(m_prof["channel"], "codex-profile-deepseek")

        # 5. Child-thread invalid_prompt immediately aborts with exit 86 (isolated safety dir)
        iso_sd = str(self.root / "safety_child")
        p_child = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "-C", str(self.workspace), "child err"],
            env=self.base_env(FAKE_CODEX_MODE="policy_child_thread", HARNESS_SAFETY_STATE_DIR=iso_sd),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(p_child.returncode, 86, p_child.stderr)
        m_child = self._extract_meta(p_child.stderr)
        self.assertEqual(m_child["policy_code"], "invalid_prompt")
        self.assertTrue(m_child["raw_error"]["is_child_thread"])
        self.assertEqual(m_child["auto_continues"], 0)

        # 6. Structured refusal -> exit 86
        iso_ref = str(self.root / "safety_ref")
        p_ref = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "-C", str(self.workspace), "refusal"],
            env=self.base_env(FAKE_CODEX_MODE="policy_refusal", HARNESS_SAFETY_STATE_DIR=iso_ref),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(p_ref.returncode, 86, p_ref.stderr)
        m_ref = self._extract_meta(p_ref.stderr)
        self.assertEqual(m_ref["policy_code"], "structured_refusal")

        # 7. Unknown vendor error -> exit 1, policy_blocked=False, full sanitized raw_error preserved
        iso_unk = str(self.root / "safety_unk")
        p_unk = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "-C", str(self.workspace), "unknown"],
            env=self.base_env(FAKE_CODEX_MODE="unknown_vendor_error", HARNESS_SAFETY_STATE_DIR=iso_unk),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(p_unk.returncode, 1, p_unk.stderr)
        m_unk = self._extract_meta(p_unk.stderr)
        self.assertFalse(m_unk["policy_blocked"])
        self.assertEqual(m_unk["exit_code"], 1)
        self.assertIn("novel_vendor_guard_v9", json.dumps(m_unk["raw_error"]))
        self.assertNotIn("secret-should-redact", p_unk.stderr)

        # 8. Verbal guardrail refusal -> exit 0, policy_warning set, breaker NOT opened
        p_vref = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "-C", str(self.workspace), "soft"],
            env=self.base_env(
                FAKE_REPLY_TEXT="I'm sorry, I can't assist with that request.",
                HARNESS_SAFETY_STATE_DIR=iso_unk,
            ),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(p_vref.returncode, 0, p_vref.stderr)
        m_vref = self._extract_meta(p_vref.stderr)
        self.assertEqual(m_vref.get("policy_warning"), "verbal_guardrail_refusal")
        self.assertFalse(m_vref["policy_blocked"])

        # 9. Empty reply & timeout also emit CODEX_RUN_META
        p_empty = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "-C", str(self.workspace), "empty"],
            env=self.base_env(FAKE_CODEX_MODE="empty_reply", HARNESS_SAFETY_STATE_DIR=iso_unk),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(p_empty.returncode, 1)
        self.assertEqual(self._extract_meta(p_empty.stderr)["exit_reason"], "empty_response")

    def test_emit_codex_meta_preserves_valid_json_with_key_fields_and_quoted_secrets(self):
        cases = [
            {"status": "failed", "exit_code": 1, "raw_error": {"key": 123}},
            {
                "status": "failed",
                "exit_code": 1,
                "raw_error": {
                    "error": {
                        "message": 'Missing key="foo" in config with token="bar"',
                        "key": ["a", "b"],
                    }
                },
            },
        ]
        for meta_obj in cases:
            buf = io.StringIO()
            codex_run._emit_codex_meta(buf, meta_obj, secrets=("secretEnvVal123",))
            parsed = self._extract_meta(buf.getvalue())
            self.assertIsNotNone(parsed, f"CODEX_RUN_META was invalid JSON: {buf.getvalue()!r}")
        buf2 = io.StringIO()
        codex_run._emit_codex_meta(buf2, cases[1], secrets=())
        parsed2 = self._extract_meta(buf2.getvalue())
        self.assertEqual(parsed2["raw_error"]["error"]["key"], ["a", "b"])
        self.assertNotIn("foo", parsed2["raw_error"]["error"]["message"])
        self.assertNotIn("bar", parsed2["raw_error"]["error"]["message"])

    def test_non_retryable_runtime_error_avoids_bare_digit_false_positives(self):
        self.assertFalse(codex_run._is_non_retryable_runtime_error({}, "connection reset after 400ms on port 40301"))
        self.assertTrue(codex_run._is_non_retryable_runtime_error({}, "HTTP 401 Unauthorized"))
        self.assertTrue(codex_run._is_non_retryable_runtime_error({}, "upstream returned status_code=403"))
        self.assertTrue(codex_run._is_non_retryable_runtime_error({}, "400 Bad Request"))

    def test_cross_tool_shared_openai_main_breaker_short_circuits_codex_run(self):
        shared_dir = str(self.root / "shared_safety")
        codex_run.policy_guard.record_policy_event(
            channel="openai-main",
            tool="ai-call",
            policy_code="cyber_policy",
            error_summary="tripped by ai-call openai backend",
            env={"HARNESS_SAFETY_STATE_DIR": shared_dir, "HARNESS_SAFETY_NO_NOTIFY": "1"},
            notify=False,
        )
        logs_before = len(self.read_logs())
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "-C", str(self.workspace), "blocked"],
            env=self.base_env(HARNESS_SAFETY_STATE_DIR=shared_dir),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 86, proc.stderr)
        self.assertEqual(len(self.read_logs()), logs_before)
        meta = self._extract_meta(proc.stderr)
        self.assertEqual(meta["exit_reason"], "circuit_open")
        self.assertEqual(meta["policy_code"], "circuit_open")
        self.assertEqual(meta["channel"], "openai-main")

    def test_astra_r1_regressions_steer_policy_profile_validation_sigterm_and_raw_error_bounds(self):
        # 1. P1-3: Policy error on pending turn/steer RPC must NOT requeue/replay; must exit 86 and taint .sid
        tid_file = self.root / "steer_pol.sid"
        iso_sd = str(self.root / "safety_steer_pol")
        env_sp = self.base_env(FAKE_CODEX_MODE="steer_policy_error", HARNESS_SAFETY_STATE_DIR=iso_sd)
        bg = subprocess.Popen(
            [
                sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low",
                "-C", str(self.workspace), "--session-id-file", str(tid_file), "start turn",
            ],
            env=env_sp, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not codex_run.active_meta_path(ROOT_TID, env_sp).is_file():
                if bg.poll() is not None:
                    break
                time.sleep(0.03)
            self.assertIsNone(bg.poll())
            st_proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--steer", str(tid_file), "follow up steer"],
                env=env_sp, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(st_proc.returncode, 1)
            out_bg, err_bg = bg.communicate(timeout=10.0)
            self.assertEqual(bg.returncode, 86, err_bg)
            m_bg = self._extract_meta(err_bg)
            self.assertTrue(m_bg["policy_blocked"])
            self.assertEqual(m_bg["policy_code"], "cyber_policy")
            self.assertEqual(m_bg["auto_continues"], 0)
            self.assertTrue(codex_run.load_thread_meta(ROOT_TID, env_sp).get("tainted_by_policy"))
        finally:
            if bg.poll() is None:
                bg.kill()
                bg.wait(timeout=5.0)

        # 2. P1-10: Invalid --profile with consecutive dots must exit 1 with CODEX_RUN_META (no uncaught ValueError)
        p_bad_prof = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--profile", "a..b", "-C", str(self.workspace), "hi"],
            env=self.base_env(HARNESS_SAFETY_STATE_DIR=str(self.root / "safety_bad_prof")),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p_bad_prof.returncode, 1)
        self.assertNotIn("Traceback", p_bad_prof.stderr)
        m_bad_prof = self._extract_meta(p_bad_prof.stderr)
        self.assertIsNotNone(m_bad_prof)
        self.assertEqual(m_bad_prof["exit_reason"], "runtime_error")

        # 3. P1-10 + P2-5: SIGTERM mid-turn preserves known thread_id, error_frames, and escapes U+2028/U+2029/U+0085
        # Uses deterministic ServerRequest barrier (id=998) instead of fixed sleep to confirm error_frame consumption.
        ready_file = self.root / "error_frame_consumed.flag"
        env_sig = self.base_env(
            FAKE_CODEX_MODE="hold_with_error_frame",
            FAKE_ERROR_CONSUMED_FILE=str(ready_file),
            HARNESS_SAFETY_STATE_DIR=str(self.root / "safety_sig"),
        )
        bg_sig = subprocess.Popen(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "-C", str(self.workspace), "hold"],
            env=env_sig, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not ready_file.is_file():
                if bg_sig.poll() is not None:
                    break
                time.sleep(0.02)
            self.assertTrue(ready_file.is_file(), "runner did not consume error frame before SIGTERM")
            bg_sig.send_signal(signal.SIGTERM)
            _, err_sig = bg_sig.communicate(timeout=10.0)
            self.assertEqual(bg_sig.returncode, 143, err_sig)
            meta_lines = [ln for ln in err_sig.splitlines() if ln.startswith("CODEX_RUN_META=")]
            self.assertEqual(len(meta_lines), 1)
            m_sig = json.loads(meta_lines[0][len("CODEX_RUN_META="):])
            self.assertEqual(m_sig["thread_id"], ROOT_TID)
            self.assertEqual(m_sig["raw_error"]["error"]["code"], "transient_net")
            self.assertIn("\u2028", m_sig["raw_error"]["error"]["message"])
        finally:
            if bg_sig.poll() is None:
                bg_sig.kill()
                bg_sig.wait(timeout=5.0)

        # 4. P1-2: Emitted raw_error stays strictly <= 2048 bytes with no secondary expansion on repeated assignments
        rep_payload = {"source": "error", "message": " ".join(f"api_key=v{i}" for i in range(180))}
        san_r, trunc_r = codex_run.policy_guard.sanitize_raw_error(rep_payload)
        buf = io.StringIO()
        codex_run._emit_codex_meta(
            buf,
            {"status": "failed", "exit_code": 1, "raw_error": san_r, "raw_error_truncated": trunc_r},
            raw_error_sanitized=True,
        )
        parsed_r = self._extract_meta(buf.getvalue())
        raw_bytes = len(codex_run.policy_guard.dumps_single_line_json(parsed_r["raw_error"]).encode("utf-8"))
        self.assertLessEqual(raw_bytes, 2048)

        # 5. P1-6: _taint_thread_meta write failure prints explicit warning to stderr
        warn_buf = io.StringIO()
        with mock.patch.object(codex_run, "save_thread_meta", side_effect=OSError("disk full")):
            ok = codex_run._taint_thread_meta(ROOT_TID, "cyber_policy", stderr=warn_buf)
        self.assertFalse(ok)
        self.assertIn("WARNING: failed to persist policy taint", warn_buf.getvalue())

        # 6. P1-1 (R2): Unified sanitize & structured RPC error omit prompt and redact refreshToken/mixed quotes
        p_leak = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "-m", "gamma", "-e", "low", "-C", str(self.workspace), "check leak"],
            env=self.base_env(
                FAKE_CODEX_MODE="structured_rpc_error_leak",
                HARNESS_SAFETY_STATE_DIR=str(self.root / "safety_leak"),
            ),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p_leak.returncode, 1)
        for leaked in ("secret_codex_prompt_body", "offline_codex_ref_77", "mix'pw_88"):
            self.assertNotIn(leaked, p_leak.stderr)
        self.assertIn("[REDACTED]", p_leak.stderr)

        # 7. P1-6 (R2): stdout BrokenPipeError / OSError emits EXACTLY ONE failure CODEX_RUN_META (never two conflicting METAs)
        out_bp = self.root / "codex_delivered.out"
        err_bp = io.StringIO()

        class _BrokenStdout:
            def write(self, _s):
                raise BrokenPipeError(32, "Broken pipe")

            def flush(self):
                pass

        env_bp = self.base_env(
            FAKE_REPLY_TEXT="CODEX_DELIVERED_OK",
            HARNESS_SAFETY_STATE_DIR=str(self.root / "safety_bp"),
        )
        with mock.patch.dict(os.environ, env_bp, clear=True), mock.patch.object(sys, "stdout", _BrokenStdout()), mock.patch.object(sys, "stderr", err_bp):
            rc_bp = codex_run.main(["-m", "gamma", "-e", "low", "-C", str(self.workspace), "-o", str(out_bp), "deliver"])
        self.assertEqual(rc_bp, 1, err_bp.getvalue())
        self.assertEqual(out_bp.read_text(encoding="utf-8"), "CODEX_DELIVERED_OK\n")
        bp_meta_lines = [ln for ln in err_bp.getvalue().splitlines() if ln.startswith("CODEX_RUN_META=")]
        self.assertEqual(len(bp_meta_lines), 1, err_bp.getvalue())
        m_bp = json.loads(bp_meta_lines[0][len("CODEX_RUN_META="):])
        self.assertEqual(m_bp["status"], "failed")
        self.assertEqual(m_bp["exit_code"], 1)
        self.assertEqual(m_bp["exit_reason"], "stdout_write_error")
        self.assertEqual(m_bp["thread_id"], ROOT_TID)
        self.assertIs(m_bp.get("output_written"), True)

        # 8. P1-4 + P1-5 (R3): Plain '#' / '&' redaction & persistent buffered stdout OSError(28) real subprocess exits 1 (not 120)
        s_plain = codex_run.sanitize("token=abc#123&xyz password=pre#ONLY_SENTINEL https://e.test/?api_key=val1&keep=ok")
        for leaked in ("123", "xyz", "ONLY_SENTINEL", "val1"):
            self.assertNotIn(leaked, s_plain)
        self.assertIn("&keep=ok", s_plain)

        out_enospc = self.root / "codex_enospc.out"
        enospc_driver = (
            "import errno, io, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import codex_run\n"
            "class _FailRaw(io.RawIOBase):\n"
            "    def writable(self): return True\n"
            "    def write(self, b): raise OSError(errno.ENOSPC, 'No space left on device')\n"
            "sys.stdout = io.TextIOWrapper(io.BufferedWriter(_FailRaw(), buffer_size=8192), encoding='utf-8')\n"
            "sys.exit(codex_run.main(['-m', 'gamma', '-e', 'low', '-C', sys.argv[2], '-o', sys.argv[3], 'deliver enospc']))\n"
        )
        p_enospc = subprocess.run(
            [sys.executable, "-c", enospc_driver, str(SCRIPT_PATH.parent), str(self.workspace), str(out_enospc)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=self.base_env(
                FAKE_REPLY_TEXT="CODEX_ENOSPC_OK",
                HARNESS_SAFETY_STATE_DIR=str(self.root / "safety_enospc"),
            ),
            timeout=15,
        )
        self.assertEqual(p_enospc.returncode, 1, p_enospc.stderr)
        self.assertNotEqual(p_enospc.returncode, 120)
        self.assertEqual(out_enospc.read_text(encoding="utf-8"), "CODEX_ENOSPC_OK\n")
        enospc_metas = [ln for ln in p_enospc.stderr.splitlines() if ln.startswith("CODEX_RUN_META=")]
        self.assertEqual(len(enospc_metas), 1, p_enospc.stderr)
        m_en = json.loads(enospc_metas[0][len("CODEX_RUN_META="):])
        self.assertEqual(m_en["status"], "failed")
        self.assertEqual(m_en["exit_code"], 1)
        self.assertEqual(m_en["exit_reason"], "stdout_write_error")
        self.assertEqual(m_en["thread_id"], ROOT_TID)
        self.assertIs(m_en.get("output_written"), True)

    def test_python38_ast_and_stdlib_compatibility(self):
        for py_path in (SCRIPT_PATH, SCRIPT_PATH.parent / "_vendor" / "policy_guard.py"):
            source = py_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_path), feature_version=(3, 8))
            forbidden_attrs = {"removeprefix", "removesuffix", "is_relative_to"}
            found_forbidden = []
            top_level_tomllib = False
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "tomllib":
                            top_level_tomllib = True
                elif isinstance(node, ast.ImportFrom) and node.module == "tomllib":
                    top_level_tomllib = True
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    if node.attr in forbidden_attrs:
                        found_forbidden.append((node.lineno, node.attr))
                    elif node.attr == "readlink":
                        # os.readlink is 3.8+; Path.readlink is 3.9+
                        if not (isinstance(node.value, ast.Name) and node.value.id == "os"):
                            found_forbidden.append((node.lineno, node.attr))
            self.assertFalse(top_level_tomllib, "%s: tomllib must only be imported lazily with Python 3.8 fallback" % py_path)
            self.assertEqual(found_forbidden, [], "%s: Found Python 3.9+ attribute calls: %r" % (py_path, found_forbidden))


if __name__ == "__main__":
    unittest.main()
