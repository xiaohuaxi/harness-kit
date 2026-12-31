#!/usr/bin/env python3
"""Self-contained offline unit tests for vendored _vendor/policy_guard.py."""

from __future__ import annotations

import ast
import io
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
VENDOR_MOD_PATH = SCRIPTS_DIR / "_vendor" / "policy_guard.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _vendor import policy_guard as pg  # noqa: E402


class _FakeStream(io.StringIO):
    def __init__(self, initial: str = "", *, tty: bool = False) -> None:
        super().__init__(initial)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class VendoredPolicyGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="pg-vendor-test-")
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name) / "safety-state"
        self.base_env = {
            "HOME": self.tmp.name,
            "HARNESS_SAFETY_STATE_DIR": str(self.state_dir),
            "HARNESS_SAFETY_NO_NOTIFY": "1",
        }

    def test_python38_ast_and_self_contained_import(self) -> None:
        source = VENDOR_MOD_PATH.read_text(encoding="utf-8")
        ast.parse(source, filename=str(VENDOR_MOD_PATH), feature_version=(3, 8))
        self.assertEqual(Path(pg.__file__).resolve(), VENDOR_MOD_PATH.resolve())

    def test_sanitize_raw_error_redacts_camel_case_lists_text_assignments_and_bounds_2048b(self) -> None:
        fake_sk = "sk" + "-proj-" + "AbCdEf1234567890"
        fake_aiza = "AIza" + "SyDummyKey0123456789abcd"
        fake_gh = "ghp" + "_" + "0123456789abcdef012345"
        fake_jwt = "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0In0" + "." + "sigValue12345"
        env_secret = "EnvSuperSecretVal999"
        env = {**self.base_env, "CUSTOM_API_TOKEN": env_secret}

        v_priv = "raw-private" + "-key-111"
        v_acc = "raw-access" + "-tok-222"
        v_ref = "raw-refresh" + "-tok-333"
        v_apikey = "raw-camel" + "-apikey-444"
        v_goog = "raw_goog" + "_key_999"
        v_hapi = "raw_api" + "_key_777"
        v_hpriv = "raw_priv" + "_key_666"
        v_plain = "plain_assign" + "_leak_1"
        v_qpriv = "quoted_priv" + "_leak_2"
        v_qacc = "quoted_acc" + "_leak_3"

        payload = {
            "source": "http_error",
            "http_status": 400,
            "code": "cyber_policy",
            "prompt": "sensitive user prompt body",
            "messages": [{"role": "user", "content": "secret source"}],
            "systemPrompt": "secret system prompt",
            "privateKey": v_priv,
            "accessToken": v_acc,
            "refreshToken": v_ref,
            "apiKey": v_apikey,
            "headers": {
                "x-goog-api-key": v_goog,
                "api-key": v_hapi,
                "private-key": v_hpriv,
            },
            "tokens": ["secret_arr_tok_1", "secret_arr_tok_2"],
            "access_tokens": ["opaque_tok_123456"],
            "usage": {
                "tokens": 165,
                "token_count": 165,
                "input_tokens": 120,
                "output_tokens": 45,
                "cache_read_tokens": 10,
                "input_tokens_details": {"cached_tokens": 10},
            },
            "details": [
                f"api_key={v_plain}",
                f"privateKey='{v_qpriv}'",
                f'accessToken="{v_qacc}"',
                "Cookie: theme=dark; session_id=SUPER_SECRET_123; csrftoken=XYZ_COOKIE\n"
                "Set-Cookie: sid=SET_SECRET_AAA; Path=/\nkeep_after_headers=visible",
            ],
            "message": (
                f"Authorization: Bearer topSecretVal; key={fake_sk}; g={fake_aiza}; "
                f"gh={fake_gh}; jwt={fake_jwt}; env={env_secret}; "
                "url=https://api.example.test/v1?api_key=leakKey99&keep=ok"
            ),
        }
        san, _ = pg.sanitize_raw_error(payload, max_bytes=2048, env=env)
        dumped = pg.dumps_single_line_json(san)
        self.assertLessEqual(len(dumped.encode("utf-8")), 2048)
        parsed = json.loads(dumped)
        self.assertEqual(parsed["prompt"], "[omitted_input]")
        self.assertEqual(parsed["messages"], "[omitted_input]")
        self.assertEqual(parsed["systemPrompt"], "[omitted_input]")
        self.assertEqual(parsed["privateKey"], "[REDACTED]")
        self.assertEqual(parsed["accessToken"], "[REDACTED]")
        self.assertEqual(parsed["refreshToken"], "[REDACTED]")
        self.assertEqual(parsed["apiKey"], "[REDACTED]")
        self.assertEqual(parsed["tokens"], "[REDACTED]")
        self.assertEqual(parsed["access_tokens"], "[REDACTED]")
        self.assertEqual(parsed["usage"]["tokens"], 165)
        self.assertEqual(parsed["usage"]["input_tokens"], 120)
        self.assertEqual(parsed["usage"]["input_tokens_details"]["cached_tokens"], 10)
        for leaked in (
            v_priv, v_acc, v_ref, v_apikey,
            v_goog, v_hapi, v_hpriv, "secret_arr_tok_1", "secret_arr_tok_2",
            "opaque_tok_123456", v_plain, v_qpriv, v_qacc,
            "SUPER_SECRET_123", "XYZ_COOKIE", "SET_SECRET_AAA",
            fake_sk, fake_aiza, fake_gh, fake_jwt, env_secret, "topSecretVal", "leakKey99",
        ):
            self.assertNotIn(leaked, dumped)
        self.assertIn("keep=ok", dumped)
        self.assertIn("keep_after_headers=visible", dumped)

    def test_sanitize_raw_error_special_values_line_separators_and_never_hollows(self) -> None:
        # Lone surrogates, NaN/Inf, huge int (10**5000), Unicode line separators, and repeated assignments
        tricky = {
            "source": "error",
            "bad_surrogate": "prefix-\ud800-suffix",
            "nan_val": float("nan"),
            "inf_val": float("inf"),
            "neg_inf": float("-inf"),
            "huge_int": 10**5000,
            "line_seps": "a\u2028b\u2029c\u0085d",
            "repeated_kv": " ".join(f"api_key=v{i}" for i in range(180)),
        }
        san, trunc = pg.sanitize_raw_error(tricky, max_bytes=2048, env=self.base_env)
        self.assertTrue(trunc)
        dumped = pg.dumps_single_line_json(san)
        self.assertEqual(len(dumped.splitlines()), 1)
        self.assertLessEqual(len(dumped.encode("utf-8")), 2048)
        parsed = json.loads(dumped)
        self.assertIsInstance(parsed, dict)
        # Re-sanitizing must be idempotent and never expand past 2048 bytes
        san2, _ = pg.sanitize_raw_error(parsed, max_bytes=2048, env=self.base_env)
        self.assertLessEqual(len(pg.dumps_single_line_json(san2).encode("utf-8")), 2048)

        # Unknown nested dict & list must never be hollowed to {}
        nested_unknown = {
            "http_status": 422,
            "error": {
                "vendor_code": "NOVEL_V9",
                "vendor_msg": "policy rejected",
                **{f"f{i}": ("x" * 200) for i in range(30)},
            },
        }
        san_d, trunc_d = pg.sanitize_raw_error(nested_unknown, max_bytes=2048, env=self.base_env)
        self.assertTrue(trunc_d)
        dumped_d = pg.dumps_single_line_json(san_d)
        self.assertLessEqual(len(dumped_d.encode("utf-8")), 2048)
        self.assertIn("NOVEL_V9", dumped_d)

        # Frame folding keeps first + omitted count + last 4
        frames = [{"source": "error", "code": f"e{i}", "message": f"msg-{i}"} for i in range(8)]
        folded, f_trunc = pg.sanitize_raw_error(frames, max_bytes=2048, env=self.base_env)
        self.assertTrue(f_trunc)
        self.assertEqual(folded[0]["code"], "e0")
        self.assertEqual(folded[1], {"_omitted_frames": 3})
        self.assertEqual([f["code"] for f in folded[2:]], ["e4", "e5", "e6", "e7"])

    def test_policy_classification_precision_and_form_abc_extraction(self) -> None:
        # P1-9: ordinary invalid_prompt_* errors must NOT trigger high-risk invalid_prompt
        self.assertIsNone(pg.classify_policy_signal(code="invalid_prompt_length", message="Prompt exceeds token budget"))
        self.assertIsNone(pg.classify_policy_signal(code="bad_request", message="Invalid prompt file format"))
        # Official exact code & OpenAI usage policy phrase MUST still match
        self.assertEqual(pg.classify_policy_signal(code="invalid_prompt"), "invalid_prompt")
        self.assertEqual(
            pg.classify_policy_signal(
                code="bad_request",
                message="Your prompt was flagged as potentially violating our usage policy.",
            ),
            "invalid_prompt",
        )

        # Form B & C reason extraction
        hit_c_proh = pg.detect_agy_anchored_filter_notice(
            "This request was blocked by Gemini's filters (reason: PROHIBITED_CONTENT)."
        )
        self.assertIsNotNone(hit_c_proh)
        self.assertEqual(hit_c_proh["form"], "C")
        self.assertEqual(hit_c_proh["policy_code"], "prohibited_content")
        hit_b_proh = pg.detect_agy_anchored_filter_notice(
            "⚠ This request was blocked by Gemini's filters (reason: PROHIBITED_CONTENT)."
        )
        self.assertIsNotNone(hit_b_proh)
        self.assertEqual(hit_b_proh["form"], "B")
        self.assertEqual(hit_b_proh["policy_code"], "prohibited_content")

        # P1-9: Form C must NOT trigger on short prose explaining the filter string
        self.assertIsNone(
            pg.detect_agy_anchored_filter_notice(
                "This request was blocked by Gemini's filters is the exact string emitted on safety moderation."
            )
        )
        self.assertIsNone(
            pg.detect_agy_anchored_filter_notice(
                "Your previous response was blocked by content safety filters — handled by level 3/4 checks."
            )
        )

        # derive_channel must collapse consecutive dots so normalize_channel never fails
        ch = pg.derive_channel("codex-run", profile="a..b")
        self.assertEqual(pg.normalize_channel(ch), ch)
        self.assertNotIn("..", ch)

    def test_multiprocess_flock_monotonicity_and_high_risk_root_cause_preserved(self) -> None:
        worker_code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from _vendor import policy_guard as pg\n"
            "pg.record_policy_event(\n"
            "    channel=sys.argv[2], tool='worker', policy_code=sys.argv[3],\n"
            "    escalate_immediately=(sys.argv[4] == '1'), now=float(sys.argv[5]), notify=False,\n"
            ")\n"
        )
        t0 = 1_700_000_000.0
        env = {**self.base_env, "PATH": os.environ.get("PATH", "")}

        # Concurrent ordinary hits -> escalate to PERMANENT
        p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(SCRIPTS_DIR), "agy-gemini", "content_filter", "0", str(t0)], env=env)
        p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(SCRIPTS_DIR), "agy-gemini", "content_filter", "0", str(t0 + 1)], env=env)
        self.assertEqual(p1.wait(timeout=15), 0)
        self.assertEqual(p2.wait(timeout=15), 0)
        b_esc = pg.check_breaker("agy-gemini", env=self.base_env, now=t0 + 500)
        self.assertIsNotNone(b_esc)
        self.assertTrue(b_esc["permanent"])

        # P2-2: High-risk PERMANENT cause (account_policy) must NOT be overwritten by escalate_immediately ordinary event
        pg.record_policy_event(
            channel="openai-main", tool="ai-call", policy_code="account_policy",
            error_summary="account deactivated", env=self.base_env, now=t0, notify=False,
        )
        pg.record_policy_event(
            channel="openai-main", tool="agy-run", policy_code="content_filter",
            error_summary="2x recovered", escalate_immediately=True, env=self.base_env, now=t0 + 5, notify=False,
        )
        b_perm = pg.check_breaker("openai-main", env=self.base_env, now=t0 + 999999)
        self.assertIsNotNone(b_perm)
        self.assertTrue(b_perm["permanent"])
        self.assertEqual(b_perm["policy_code"], "account_policy")

    def test_corrupt_breakers_overflow_and_lock_write_failure_honesty(self) -> None:
        bdir = self.state_dir / "breakers"
        bdir.mkdir(parents=True, exist_ok=True)
        # P2-3: Huge integer timestamp triggering OverflowError in float() must not crash
        cases = {
            "bad-exp": json.dumps({"state": "open", "expires_at": "not-a-number"}),
            "huge-exp": '{"state": "open", "expires_at": ' + ("9" * 400) + "}",
            "huge-recent": '{"state": "closed", "recent_events": [' + ("9" * 400) + "]}",
            "non-dict": json.dumps([1, 2, 3]),
            "bad-json": "{broken",
        }
        for name, raw in cases.items():
            (bdir / f"{name}.json").write_text(raw, encoding="utf-8")
            self.assertIsNone(pg.check_breaker(name, env=self.base_env))

        # P1-6: Lock failure during record_policy_event must warn stderr and mark persisted=False
        err_buf = _FakeStream()
        with mock.patch.object(pg, "_channel_lock", side_effect=OSError("simulated lock failure")):
            res = pg.record_policy_event(
                channel="openai-main", tool="codex-run", policy_code="cyber_policy",
                error_summary="blocked", env=self.base_env, stderr=err_buf, notify=False,
            )
        self.assertIs(res.get("persisted"), False)
        self.assertIn("WARNING: failed to persist circuit breaker", err_buf.getvalue())
        self.assertIn("[UNPERSISTED]", err_buf.getvalue())

        # P1-6: Lock failure during clear must fail non-zero and NOT delete breaker file
        pg.record_policy_event(
            channel="openai-main", tool="codex-run", policy_code="cyber_policy",
            error_summary="blocked", env=self.base_env, notify=False,
        )
        out_c, err_c = _FakeStream(), _FakeStream(tty=True)
        with mock.patch.object(pg, "_channel_lock", side_effect=OSError("lock busy")):
            rc = pg.main(
                ["clear", "openai-main"],
                stdin=_FakeStream(tty=True), stdout=out_c, stderr=err_c, env=self.base_env,
            )
        self.assertEqual(rc, 1)
        self.assertIn("failed to lock/clear", err_c.getvalue())
        self.assertIsNotNone(pg.check_breaker("openai-main", env=self.base_env))

    def test_notifications_argv_shared_dir_mode_and_human_clear_gate(self) -> None:
        # P1-8: Pre-existing shared parent directory mode (0755) must NOT be chmod'd to 0700
        shared_dir = Path(self.tmp.name) / "shared-state"
        shared_dir.mkdir(mode=0o755)
        os.chmod(shared_dir, 0o755)
        env = {"HOME": self.tmp.name, "HARNESS_SAFETY_STATE_DIR": str(shared_dir)}
        t0 = 1_700_000_000.0

        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(pg.shutil, "which", return_value="/usr/bin/osascript"), mock.patch.object(pg.subprocess, "run") as mrun:
            self.assertTrue(pg.send_desktop_notification('Title "q"', 'Body "; do shell script "id"', channel="openai-main", env=env, now=t0))
            cmd = mrun.call_args[0][0]
            self.assertEqual(cmd[0], "osascript")
            self.assertIn("on run argv", cmd[2])
            self.assertEqual(cmd[3], "--")
            self.assertFalse(pg.send_desktop_notification("t", "b", channel="openai-main", env=env, now=t0 + 30))
            self.assertTrue(pg.send_desktop_notification("t", "b", channel="agy-gemini", env=env, now=t0 + 1))
        self.assertEqual(stat.S_IMODE(shared_dir.stat().st_mode), 0o755)

        # Dynamic human unlock hint: harness-policy-guard when on PATH, python3 <module> when absent
        buf_installed, buf_standalone = _FakeStream(), _FakeStream()
        with mock.patch.object(pg.shutil, "which", return_value="/usr/local/bin/harness-policy-guard"):
            pg.emit_alert_box(buf_installed, channel="openai-main", tool="codex-run", policy_code="cyber_policy", lock_label="PERMANENT", env=env)
        self.assertIn("human unlock: harness-policy-guard clear openai-main", buf_installed.getvalue())
        with mock.patch.object(pg.shutil, "which", return_value=None):
            pg.emit_alert_box(buf_standalone, channel="openai-main", tool="codex-run", policy_code="cyber_policy", lock_label="PERMANENT", env=env)
        self.assertIn(f"human unlock: python3 {VENDOR_MOD_PATH.resolve()} clear openai-main", buf_standalone.getvalue())

        # All 10 AGENT_ACTIVE_ENV_VARS + non-TTY refuse clear
        pg.record_policy_event(
            channel="openai-main", tool="codex-run", policy_code="cyber_policy",
            error_summary="locked", env=self.base_env, notify=False,
        )
        self.assertEqual(len(pg.AGENT_ACTIVE_ENV_VARS), 10)
        rc_notty = pg.main(
            ["clear", "openai-main"],
            stdin=_FakeStream(tty=False), stdout=_FakeStream(), stderr=_FakeStream(tty=False), env=self.base_env,
        )
        self.assertEqual(rc_notty, 1)
        for var in pg.AGENT_ACTIVE_ENV_VARS:
            err_v = _FakeStream(tty=True)
            rc_v = pg.main(
                ["clear", "openai-main"],
                stdin=_FakeStream(tty=True), stdout=_FakeStream(), stderr=err_v,
                env={**self.base_env, var: "1"},
            )
            self.assertEqual(rc_v, 1, f"{var}=1 must block clear")
            self.assertIn(var, err_v.getvalue())

        # Clean TTY succeeds
        out_ok, err_ok = _FakeStream(), _FakeStream(tty=True)
        rc_ok = pg.main(
            ["clear", "openai-main", "--reason", "manual review complete"],
            stdin=_FakeStream(tty=True), stdout=out_ok, stderr=err_ok, env=self.base_env,
        )
        self.assertEqual(rc_ok, 0, err_ok.getvalue())
        self.assertIsNone(pg.check_breaker("openai-main", env=self.base_env))

    def test_r2_mixed_quotes_bigints_camelcase_io_error_and_notify_claim(self) -> None:
        v_mix1 = "foo'bar_" + "s1"
        v_mix2 = 'baz"qux_' + "s2"
        red = pg.redact_secrets(f'password="{v_mix1}" password=\'{v_mix2}\' refreshToken=off_val_99', env=self.base_env)
        for leaked in ("s1", "s2", "off_val_99"):
            self.assertNotIn(leaked, red)

        huge = 10**5000
        self.assertIn("bits]", pg.sanitize_raw_error(huge, env=self.base_env)[0]["text"])
        self.assertEqual(list(pg.sanitize_raw_error({huge: "v"}, env=self.base_env)[0].values()), ["v"])

        self.assertIsNone(
            pg.classify_policy_signal(
                code="bad_request",
                payload={"systemPrompt": {"message": "cyber_policy"}, "fileContent": "PROHIBITED_CONTENT", "sourceCode": "cyber_policy"},
            )
        )

        t0 = 1_700_000_000.0
        pg.record_policy_event(
            channel="openai-main", tool="codex-run", policy_code="cyber_policy",
            env=self.base_env, now=t0, notify=False,
        )
        bpath = self.state_dir / "breakers" / "openai-main.json"
        orig = bpath.read_bytes()
        real_read_text = Path.read_text

        def deny_read(self_path, *args, **kwargs):
            if self_path == bpath:
                raise PermissionError("denied")
            return real_read_text(self_path, *args, **kwargs)

        chk_err, rec_err = _FakeStream(), _FakeStream()
        with mock.patch.object(Path, "read_text", autospec=True, side_effect=deny_read):
            self.assertIsNone(pg.check_breaker("openai-main", env=self.base_env, now=t0 + 1, stderr=chk_err))
            r = pg.record_policy_event(
                channel="openai-main", tool="codex-run", policy_code="content_filter",
                soft_recovered=True, env=self.base_env, now=t0 + 2, stderr=rec_err, notify=False,
            )
        self.assertIn("WARNING: failed to read circuit breaker", chk_err.getvalue())
        self.assertIs(r.get("persisted"), False)
        self.assertEqual(bpath.read_bytes(), orig)


if __name__ == "__main__":
    unittest.main()
