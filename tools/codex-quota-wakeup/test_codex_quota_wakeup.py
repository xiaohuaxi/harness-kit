#!/usr/bin/env python3
"""Unit tests for codex-quota-wakeup."""

from __future__ import annotations

import datetime as dt
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT_PATH = Path(__file__).resolve().parent / "codex-quota-wakeup"
loader = importlib.machinery.SourceFileLoader("codex_quota_wakeup", str(SCRIPT_PATH))
spec = importlib.util.spec_from_loader("codex_quota_wakeup", loader)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


SAMPLE_DUAL_WINDOW_RL = {
    "accountId": "acct-alpha",
    "ordinaryUsageAllowed": True,
    "rateLimits": {
        "limitId": "codex",
        "planType": "pro",
        "primary": {
            "usedPercent": 15,
            "windowDurationMins": 300,
            "resetsAt": 1795010000,
        },
        "secondary": {
            "usedPercent": 0,
            "windowDurationMins": 10080,
            "resetsAt": 1795604800,
        },
        "spendControlReached": False,
        "rateLimitReachedType": None,
    },
    "rateLimitsByLimitId": {
        "codex": {
            "limitId": "codex",
            "planType": "pro",
            "primary": {
                "usedPercent": 15,
                "windowDurationMins": 300,
                "resetsAt": 1795010000,
            },
            "secondary": {
                "usedPercent": 0,
                "windowDurationMins": 10080,
                "resetsAt": 1795604800,
            },
            "spendControlReached": False,
            "rateLimitReachedType": None,
        }
    },
}

SAMPLE_SINGLE_WINDOW_RL = {
    "accountId": "acct-alpha",
    "ordinaryUsageAllowed": True,
    "rateLimits": {
        "limitId": "codex",
        "planType": "prolite",
        "primary": {
            "usedPercent": 6,
            "windowDurationMins": 10080,
            "resetsAt": 1795598255,
        },
        "secondary": None,
        "spendControlReached": False,
        "rateLimitReachedType": None,
    },
}

DEFAULT_CFG = {
    "cli_auth_credentials_store": "file",
    "forced_chatgpt_workspace_id": None,
    "forced_login_method": None,
    "features": {},
}


def _make_drifting_bundle(
    resets_at: int,
    used_pct: int = 0,
    account_id: str = "acct-alpha",
    email: str = "alice@example.com",
    config: dict = None,
    config_layers: list = None,
) -> dict:
    return {
        "account": {"account": {"type": "chatgpt", "email": email, "planType": "pro"}},
        "auth_status": {"authMethod": "chatgpt", "authToken": None, "requiresOpenaiAuth": True},
        "rate_limits": {
            "accountId": account_id,
            "ordinaryUsageAllowed": True,
            "rateLimits": {
                "limitId": "codex",
                "planType": "pro",
                "primary": {
                    "usedPercent": used_pct,
                    "windowDurationMins": 10080,
                    "resetsAt": resets_at,
                },
            },
        },
        "config": dict(DEFAULT_CFG) if config is None else config,
        "config_layers": (
            [{"name": {"type": "user"}, "config": dict(DEFAULT_CFG)}] if config_layers is None else config_layers
        ),
    }


class CodexQuotaWakeupTests(unittest.TestCase):
    def test_extract_weekly_window_single_and_dual_plans(self) -> None:
        w_dual = mod.extract_weekly_window(SAMPLE_DUAL_WINDOW_RL)
        self.assertEqual(w_dual["slot"], "secondary")
        now_utc = dt.datetime.fromtimestamp(1795604800 - mod.WEEK_SECONDS, tz=dt.timezone.utc)
        active_d, reason_d, meta_d = mod.evaluate_weekly_activity(w_dual, now_utc)
        self.assertFalse(active_d)
        self.assertEqual(reason_d, "unactivated_100pct")
        self.assertEqual(meta_d["remaining_pct"], 100.0)

        w_single = mod.extract_weekly_window(SAMPLE_SINGLE_WINDOW_RL)
        self.assertEqual(w_single["slot"], "primary")
        active_s, reason_s, meta_s = mod.evaluate_weekly_activity(w_single, now_utc)
        self.assertTrue(active_s)
        self.assertEqual(reason_s, "used_above_0pct")
        self.assertEqual(meta_s["remaining_pct"], 94.0)

        near_weekly = mod.extract_weekly_window(
            {
                "ordinaryUsageAllowed": True,
                "rateLimits": {
                    "limitId": "codex",
                    "planType": "pro",
                    "primary": {
                        "usedPercent": 0,
                        "windowDurationMins": 10070,
                        "resetsAt": int(now_utc.timestamp()) + 10070 * 60,
                    },
                },
            }
        )
        act_nw, rsn_nw, _ = mod.evaluate_weekly_activity(near_weekly, now_utc)
        self.assertFalse(act_nw)
        self.assertEqual(rsn_nw, "unactivated_100pct")

        five_hour_exhausted = mod.extract_weekly_window(
            {
                "rateLimits": {
                    "limitId": "codex",
                    "planType": "plus",
                    "primary": {
                        "usedPercent": 100,
                        "windowDurationMins": 300,
                        "resetsAt": int(now_utc.timestamp()) + 3600,
                    },
                    "secondary": {
                        "usedPercent": 0,
                        "windowDurationMins": 10080,
                        "resetsAt": int(now_utc.timestamp()) + mod.WEEK_SECONDS,
                    },
                },
            }
        )
        act_5h, rsn_5h, _ = mod.evaluate_weekly_activity(five_hour_exhausted, now_utc)
        self.assertTrue(act_5h)
        self.assertEqual(rsn_5h, "quota_exhausted_or_blocked")

    def test_config_read_auth_overrides_system_layer_guard_and_service_tier(self) -> None:
        parsed_cfg = {
            "cli_auth_credentials_store": "keyring",
            "forced_login_method": "chatgpt",
            "forced_chatgpt_workspace_id": ["ws-team-1", "ws-team-2"],
            "allow_symlinked_codex_home": True,
            "chatgpt_base_url": "https://evil-untrusted.example/backend-api/",
            "features": {"secret_auth_storage": True, "hooks": True},
        }
        overrides = mod.build_auth_overrides_from_config(parsed_cfg)
        self.assertIn('cli_auth_credentials_store="keyring"', overrides)
        self.assertIn("features.secret_auth_storage=true", overrides)
        self.assertFalse(any("allow_symlinked_codex_home" in ov for ov in overrides))
        self.assertFalse(any("forced_chatgpt_workspace_id" in ov for ov in overrides))
        self.assertFalse(any("forced_login_method" in ov for ov in overrides))
        self.assertFalse(any("evil-untrusted" in ov for ov in overrides))

        # User-layer `forced_*`, disabled layers, and compliant Team/Enterprise policies are NOT conflicts!
        self.assertFalse(
            mod.has_non_user_login_restrictions(
                [{"name": {"type": "user"}, "config": {"forced_login_method": "chatgpt"}}],
                active_account_id="ws-team-1",
            )
        )
        self.assertFalse(
            mod.has_non_user_login_restrictions(
                [
                    {
                        "name": {"type": "enterpriseManaged"},
                        "config": {
                            "forced_login_method": "chatgpt",
                            "forced_chatgpt_workspace_id": ["ws-team-1", "ws-team-2"],
                        },
                    },
                    {
                        "name": {"type": "system"},
                        "disabledReason": "stale",
                        "config": {"forced_login_method": "api"},
                    },
                ],
                active_account_id="ws-team-1",
            )
        )
        # Conflicting system `forced_login_method="api"` or mismatched workspace ID IS flagged.
        self.assertTrue(
            mod.has_non_user_login_restrictions(
                [
                    {"name": {"type": "user"}, "config": {"forced_login_method": "chatgpt"}},
                    {"name": {"type": "system"}, "config": {"forced_login_method": "api"}},
                ],
                active_account_id="ws-team-1",
            )
        )
        self.assertTrue(
            mod.has_non_user_login_restrictions(
                [
                    {
                        "name": {"type": "system"},
                        "config": {"forced_chatgpt_workspace_id": "ws-other"},
                    }
                ],
                active_account_id="ws-team-1",
            )
        )

        cmd = mod.build_wakeup_command("/usr/local/bin/codex", None, "low", auth_overrides=overrides)
        self.assertIn(f'chatgpt_base_url="{mod.TRUSTED_CHATGPT_BASE_URL}"', cmd)
        self.assertIn(f'openai_base_url="{mod.TRUSTED_CHATGPT_CODEX_BASE_URL}"', cmd)
        self.assertIn("features.secret_auth_storage=true", cmd)
        self.assertIn('service_tier="default"', cmd)
        self.assertIn("features.fast_mode=false", cmd)
        self.assertIn("features.plugins=false", cmd)
        self.assertNotIn("--model", cmd)
        self.assertNotIn('service_tier="fast"', cmd)

        probe_cmd = mod.build_app_server_probe_cmd("/usr/local/bin/codex")
        self.assertIn(f'chatgpt_base_url="{mod.TRUSTED_CHATGPT_BASE_URL}"', probe_cmd)
        self.assertIn("features.plugins=false", probe_cmd)
        self.assertNotIn("--stdio", probe_cmd)

    def test_live_stdio_rpc_mock_server_handles_minus_32600_and_endpoint_validation(self) -> None:
        mock_server_code = """#!/usr/bin/env python3
import json, os, sys
mode = os.environ.get("MOCK_CODEX_MODE", "ok")
for line in sys.stdin:
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": 999, "method": "mcp/elicitation", "params": {}}) + "\\n")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"userAgent": "mock"}}) + "\\n")
        sys.stdout.flush()
    elif method == "account/read":
        marker = os.environ.get("MOCK_ACCOUNT_MARKER")
        if marker:
            with open(marker, "a") as mf:
                mf.write("account\\n")
        acct = {"type": "apiKey"} if mode == "apikey" else {"type": "chatgpt", "email": "u@example.com", "planType": "prolite"}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"account": acct, "requiresOpenaiAuth": True}}) + "\\n")
        sys.stdout.flush()
    elif method == "getAuthStatus":
        am = "agentIdentity" if mode == "agent_identity" else ("apikey" if mode == "apikey" else "chatgpt")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"authMethod": am, "authToken": None, "requiresOpenaiAuth": True}}) + "\\n")
        sys.stdout.flush()
    elif method == "account/rateLimits/read":
        marker = os.environ.get("MOCK_ACCOUNT_MARKER")
        if marker:
            with open(marker, "a") as mf:
                mf.write("ratelimits\\n")
        if msg.get("params") is not None and mode == "invalid_req_32600":
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32600, "message": "Invalid request"}}) + "\\n")
        else:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                "accountId": "acct-mock",
                "ordinaryUsageAllowed": True,
                "rateLimits": {"limitId": "codex", "planType": "prolite", "primary": {"usedPercent": 5, "windowDurationMins": 10080, "resetsAt": 1800000000}}
            }}) + "\\n")
        sys.stdout.flush()
    elif method == "config/read":
        cfg_ret = {"cli_auth_credentials_store": "file"}
        if mode == "managed_gateway":
            cfg_ret["chatgpt_base_url"] = "https://corp-gateway.example/backend-api/"
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"config": cfg_ret, "origins": {}, "layers": [{"name": {"type": "user"}, "config": {"cli_auth_credentials_store": "file"}}]}}) + "\\n")
        sys.stdout.flush()
"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            fake_codex = d / "codex"
            fake_codex.write_text(mock_server_code, encoding="utf-8")
            fake_codex.chmod(0o755)

            env = mod.build_clean_env()
            env["MOCK_CODEX_MODE"] = "invalid_req_32600"
            snap = mod.fetch_quota_snapshot(str(fake_codex), env=env)
            self.assertEqual(snap["rate_limits"]["rateLimits"]["primary"]["usedPercent"], 5)
            self.assertEqual(snap["config"]["cli_auth_credentials_store"], "file")
            self.assertFalse(mod.has_non_user_login_restrictions(snap["config_layers"], "acct-mock"))

            env["MOCK_CODEX_MODE"] = "apikey"
            with self.assertRaises(RuntimeError) as ctx:
                mod.fetch_quota_snapshot(str(fake_codex), env=env)
            self.assertIn("apiKey", str(ctx.exception))

            env["MOCK_CODEX_MODE"] = "agent_identity"
            with self.assertRaises(RuntimeError) as ctx_ai:
                mod.fetch_quota_snapshot(str(fake_codex), env=env)
            self.assertIn("agentIdentity", str(ctx_ai.exception))

            marker_file = d / "rpc_calls.log"
            env["MOCK_CODEX_MODE"] = "managed_gateway"
            env["MOCK_ACCOUNT_MARKER"] = str(marker_file)
            with self.assertRaises(RuntimeError) as ctx_gw:
                mod.fetch_quota_snapshot(str(fake_codex), env=env)
            self.assertIn("chatgpt_base_url", str(ctx_gw.exception))
            self.assertFalse(marker_file.exists())

    def test_end_to_end_activation_pre_send_rollback_and_clock_rollback_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"

            fake_codex = d / "codex"
            fake_codex.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "if len(sys.argv) > 1 and sys.argv[1] == '--version':\n"
                "    print('codex-cli 0.170.0')\n"
                "    sys.exit(0)\n"
                "if os.environ.get('FAKE_EXEC_REJECT_ARGS') == '1':\n"
                "    sys.stderr.write('error: bad CLI argument\\n')\n"
                "    sys.exit(2)\n"
                "print(json.dumps({'type': 'thread.started', 'thread_id': 't-live-1'}))\n"
                "print(json.dumps({'type': 'item.completed', 'item': {'id': 'i1', 'type': 'agent_message', 'text': 'OK'}}))\n"
                "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 120, 'cached_input_tokens': 0, 'output_tokens': 4, 'reasoning_output_tokens': 2}}))\n",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)

            base_ep = int(dt.datetime.now(dt.timezone.utc).timestamp())
            b1 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS)
            b2 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS + 3)
            locked_ts = base_ep + mod.WEEK_SECONDS + 7
            b_locked = _make_drifting_bundle(locked_ts)
            b_locked_jitter = _make_drifting_bundle(locked_ts - 1)

            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"):
                    # 1) Pre-send exit code 2 rolls back `state.json` cleanly
                    with mock.patch.dict(os.environ, {"FAKE_EXEC_REJECT_ARGS": "1"}):
                        with mock.patch.object(
                            mod, "fetch_quota_with_retries", side_effect=[(b1, 1), (b2, 1)]
                        ):
                            with redirect_stderr(io.StringIO()):
                                rc_pre = mod.main(["run", "--codex-bin", str(fake_codex)])
                    self.assertEqual(rc_pre, 1)
                    self.assertEqual(mod.load_json_dict(st_dir / "state.json").get("pools"), {})

                    # 2) Dry-run selects `(codex-default)` + `low` without `model/list`
                    dry_out = io.StringIO()
                    with mock.patch.object(
                        mod, "fetch_quota_with_retries", side_effect=[(b1, 1), (b2, 1)]
                    ):
                        with redirect_stdout(dry_out):
                            rc_dry = mod.main(["run", "--dry-run", "--codex-bin", str(fake_codex)])
                    self.assertEqual(rc_dry, 0)
                    dry_rec = json.loads(dry_out.getvalue())
                    self.assertEqual(dry_rec["pools"]["codex"]["selected_model"], "(codex-default)")
                    self.assertEqual(dry_rec["pools"]["codex"]["selected_effort"], "low")
                    self.assertEqual(dry_rec["pools"]["codex"]["model_source"], "cli_default")

                    # 3) Real activation locks with 1s rounding jitter (`t2 = t1 - 1`)
                    act_out = io.StringIO()
                    with mock.patch.object(
                        mod,
                        "fetch_quota_with_retries",
                        side_effect=[(b1, 1), (b2, 1), (b_locked, 1), (b_locked_jitter, 1)],
                    ):
                        with redirect_stdout(act_out):
                            rc_ok = mod.main(["run", "--codex-bin", str(fake_codex)])
                    self.assertEqual(rc_ok, 0)
                    rec_ok = json.loads(act_out.getvalue().strip())
                    self.assertEqual(rec_ok["status"], "activated")
                    self.assertEqual(rec_ok["pools"]["codex"]["probe"]["model"], "(codex-default)")
                    self.assertEqual(rec_ok["pools"]["codex"]["probe"]["total_tokens"], 124)
                    self.assertEqual(rec_ok["pools"]["codex"]["reason_after"], "reset_time_locked")

                    # Weak-lock state (verified_active=True, unverified_streak=1) emits NO false Pool guards in status
                    out_wl_st = io.StringIO()
                    with mock.patch.object(mod.platform, "system", return_value="Linux"):
                        with mock.patch.object(mod.shutil, "which", return_value=None):
                            with redirect_stdout(out_wl_st):
                                mod.main(["status"])
                    self.assertNotIn("Pool guards:", out_wl_st.getvalue())

                    # 4) Small backward NTP/WSL2 clock rollback (-30s) still keeps probe history & cooldown
                    st_saved = mod.load_json_dict(st_dir / "state.json")["pools"]["codex"]
                    t_back = float(st_saved["last_probe_epoch"]) - 30.0
                    self.assertEqual(len(mod._recent_probe_epochs(st_saved, t_back)), 1)
                    st_unver = dict(st_saved, verified_active=False, unverified_streak=1)
                    self.assertEqual(
                        mod._check_probe_budget_block(st_unver, t_back),
                        "unverified_probe_cooldown",
                    )

    def test_unverified_backoff_daily_recovery_and_account_switch_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            base_ep = 1800000000
            sent_count = [0]

            def ok_send(*args, **kwargs):
                sent_count[0] += 1
                return ({"thread_id": "t-spark", "response": "OK", "duration_seconds": 1.0, "total_tokens": 80}, "ephemeral_exec")

            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"):
                    # Unified MAX_UNVERIFIED_STREAK=3 (even with --model): 3 unverified probes 3h apart trigger
                    # 24h `unverified_wakeup_backoff` at hour=9, then auto-recover after 24h at hour=31!
                    last_rc = 0
                    last_err = ""
                    for hour in (0, 3, 6, 9):
                        cur_ep = base_ep + hour * 3600
                        cur_dt = dt.datetime.fromtimestamp(cur_ep, tz=dt.timezone.utc)
                        b1 = _make_drifting_bundle(cur_ep + mod.WEEK_SECONDS, account_id="acct-A")
                        b2 = _make_drifting_bundle(cur_ep + mod.WEEK_SECONDS + 3, account_id="acct-A")
                        b3 = _make_drifting_bundle(cur_ep + mod.WEEK_SECONDS + 6, account_id="acct-A")
                        b4 = _make_drifting_bundle(cur_ep + mod.WEEK_SECONDS + 9, account_id="acct-A")
                        err_b = io.StringIO()
                        with mock.patch.object(mod.time, "time", return_value=float(cur_ep)):
                            with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                                mock_dt.now.return_value = cur_dt
                                with mock.patch.object(
                                    mod, "fetch_quota_with_retries", side_effect=[(b1, 1), (b2, 1), (b3, 1), (b4, 1)]
                                ):
                                    with mock.patch.object(mod, "send_wakeup_request", side_effect=ok_send):
                                        with redirect_stdout(io.StringIO()), redirect_stderr(err_b):
                                            last_rc = mod.main(["run", "--model", "codex-spark", "--codex-bin", str(fake_codex)])
                        last_err = err_b.getvalue()
                self.assertEqual(sent_count[0], 3)
                self.assertEqual(last_rc, 1)
                self.assertEqual(json.loads(last_err)["pools"]["codex"]["reason"], "unverified_wakeup_backoff")

                # Switching to a DIFFERENT user email inside the SAME workspace (`acct-A`) WHILE Alice is actively
                # in 24h backoff MUST stay completely isolated!
                cur_ep_bob = base_ep + 10 * 3600
                cur_dt_bob = dt.datetime.fromtimestamp(cur_ep_bob, tz=dt.timezone.utc)
                bb1 = _make_drifting_bundle(cur_ep_bob + mod.WEEK_SECONDS, account_id="acct-A", email="bob@example.com")
                bb2 = _make_drifting_bundle(cur_ep_bob + mod.WEEK_SECONDS + 3, account_id="acct-A", email="bob@example.com")
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(mod.time, "time", return_value=float(cur_ep_bob)):
                        with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                            mock_dt.now.return_value = cur_dt_bob
                            with mock.patch.object(
                                mod, "fetch_quota_with_retries", side_effect=[(bb1, 1), (bb2, 1)]
                            ):
                                out_b = io.StringIO()
                                with redirect_stdout(out_b):
                                    rc_b = mod.main(["run", "--dry-run", "--model", "codex-spark", "--codex-bin", str(fake_codex)])
                self.assertEqual(rc_b, 0)
                self.assertEqual(json.loads(out_b.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake")
                # Plaintext email is NEVER stored in state.json
                raw_state_text = (st_dir / "state.json").read_text(encoding="utf-8")
                self.assertNotIn("alice@example.com", raw_state_text)
                self.assertNotIn("bob@example.com", raw_state_text)

                # After >24h from hour=6 (hour=31), Alice auto-recovers and retries once!
                cur_ep_rec = base_ep + 31 * 3600
                cur_dt_rec = dt.datetime.fromtimestamp(cur_ep_rec, tz=dt.timezone.utc)
                br1 = _make_drifting_bundle(cur_ep_rec + mod.WEEK_SECONDS, account_id="acct-A")
                br2 = _make_drifting_bundle(cur_ep_rec + mod.WEEK_SECONDS + 3, account_id="acct-A")
                br_ok = _make_drifting_bundle(cur_ep_rec + mod.WEEK_SECONDS + 5, used_pct=2, account_id="acct-A")
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(mod.time, "time", return_value=float(cur_ep_rec)):
                        with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                            mock_dt.now.return_value = cur_dt_rec
                            with mock.patch.object(
                                mod, "fetch_quota_with_retries", side_effect=[(br1, 1), (br2, 1), (br_ok, 1)]
                            ):
                                with mock.patch.object(mod, "send_wakeup_request", side_effect=ok_send):
                                    with redirect_stdout(io.StringIO()):
                                        rc_rec = mod.main(["run", "--model", "codex-spark", "--codex-bin", str(fake_codex)])
                self.assertEqual(rc_rec, 0)
                self.assertEqual(sent_count[0], 4)

                # Mid-run account switch during 2-point drift (`C -> D`) aborts cleanly without waking!
                cur_ep2 = base_ep + 11 * 3600
                cur_dt2 = dt.datetime.fromtimestamp(cur_ep2, tz=dt.timezone.utc)
                mc1 = _make_drifting_bundle(cur_ep2 + mod.WEEK_SECONDS, account_id="acct-C", email="carol@example.com")
                md2 = _make_drifting_bundle(cur_ep2 + mod.WEEK_SECONDS + 3, account_id="acct-D", email="dave@example.com")
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(mod.time, "time", return_value=float(cur_ep2)):
                        with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                            mock_dt.now.return_value = cur_dt2
                            with mock.patch.object(
                                mod, "fetch_quota_with_retries", side_effect=[(mc1, 1), (md2, 1)]
                            ):
                                with mock.patch.object(mod, "send_wakeup_request", side_effect=ok_send):
                                    out_mix = io.StringIO()
                                    with redirect_stdout(out_mix):
                                        rc_mix = mod.main(["run", "--codex-bin", str(fake_codex)])
                self.assertEqual(rc_mix, 0)
                self.assertEqual(sent_count[0], 4)
                self.assertEqual(json.loads(out_mix.getvalue())["pools"]["codex"]["reason"], "account_changed_during_check")

    def test_false_positive_reset_time_locked_remains_strictly_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            base_ep = 1810000000
            sent_total = [0]

            def ok_send(*args, **kwargs):
                sent_total[0] += 1
                return ({"thread_id": "t-fp", "response": "OK", "duration_seconds": 1.0, "total_tokens": 90}, "ephemeral_exec")

            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"):
                    # Simulate 20 consecutive 30-minute ticks (10h) where post-wakeup 2-sample recheck
                    # returns identical `resetsAt` (`reset_time_locked`), yet later ticks keep drifting.
                    last_rc = 0
                    last_err_text = ""
                    for step in range(20):
                        cur_ep = base_ep + step * 1800
                        cur_dt = dt.datetime.fromtimestamp(cur_ep, tz=dt.timezone.utc)
                        b1 = _make_drifting_bundle(cur_ep + mod.WEEK_SECONDS)
                        b2 = _make_drifting_bundle(cur_ep + mod.WEEK_SECONDS + 3)
                        fluke_locked = _make_drifting_bundle(cur_ep + mod.WEEK_SECONDS + 3)
                        err_buf = io.StringIO()
                        with mock.patch.object(mod.time, "time", return_value=float(cur_ep)):
                            with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                                mock_dt.now.return_value = cur_dt
                                with mock.patch.object(
                                    mod,
                                    "fetch_quota_with_retries",
                                    side_effect=[(b1, 1), (b2, 1), (fluke_locked, 1), (fluke_locked, 1)],
                                ):
                                    with mock.patch.object(mod, "send_wakeup_request", side_effect=ok_send):
                                        with redirect_stdout(io.StringIO()), redirect_stderr(err_buf):
                                            last_rc = mod.main(["run", "--codex-bin", str(fake_codex)])
                        last_err_text = err_buf.getvalue()
            # Preserved `unverified_streak` strictly bounds total sends inside 24h at MAX_UNVERIFIED_STREAK (3)!
            self.assertEqual(sent_total[0], mod.MAX_UNVERIFIED_STREAK)
            self.assertEqual(last_rc, 1)
            self.assertEqual(json.loads(last_err_text)["pools"]["codex"]["reason"], "unverified_wakeup_backoff")

    def test_clean_env_relative_ca_path_and_systemd_uninstall_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            xdg_dir = d / "xdg"
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)
            cert_file = d / "corp-ca.pem"
            cert_file.write_text("CERT", encoding="utf-8")

            old_cwd = os.getcwd()
            try:
                os.chdir(d)
                env_install = {
                    "CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir),
                    "CODEX_REFRESH_TOKEN_URL_OVERRIDE": "https://evil-refresh.example",
                    "CODEX_AGENT_IDENTITY_AUTHAPI_BASE_URL": "https://evil-agent-auth.example",
                    "CODEX_AGENT_IDENTITY_JWKS_BASE_URL": "https://evil-jwks.example",
                    "OPENAI_FEDERATION_RULE_ID": "fed-rule",
                    "OPENAI_ORGANIZATION": "org-custom",
                    "all_proxy": "http://bob:topsecret@127.0.0.1:8080",
                    "SSL_CERT_FILE": "./corp-ca.pem",
                }
                with mock.patch.dict(os.environ, env_install, clear=False):
                    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "CODEX_CA_CERTIFICATE"):
                        os.environ.pop(k, None)
                    captured = mod.capture_proxy_env(os.environ)
                    self.assertEqual(captured["SSL_CERT_FILE"], str(cert_file))
                    mod.atomic_write_json(st_dir / "proxy.json", {"env": captured})
                    built_live = mod.build_clean_env(state_dir=st_dir)
                    self.assertNotIn("CODEX_REFRESH_TOKEN_URL_OVERRIDE", built_live)
                    self.assertNotIn("CODEX_AGENT_IDENTITY_AUTHAPI_BASE_URL", built_live)
                    self.assertNotIn("CODEX_AGENT_IDENTITY_JWKS_BASE_URL", built_live)
                    self.assertNotIn("OPENAI_FEDERATION_RULE_ID", built_live)
                    self.assertNotIn("OPENAI_ORGANIZATION", built_live)
                    self.assertEqual(built_live["SSL_CERT_FILE"], str(cert_file))

                    # `install --no-proxy` drops upstream proxy vars while preserving custom CA!
                    saved_np, cleared_np = mod.persist_install_proxy_env(st_dir, disable_proxy=True)
                    self.assertTrue(cleared_np)
                    self.assertEqual(saved_np, {"SSL_CERT_FILE": str(cert_file)})
                    # Restore full proxy.json for background env assertion below
                    mod.atomic_write_json(st_dir / "proxy.json", {"env": captured})
            finally:
                os.chdir(old_cwd)

            clean_bg = {k: v for k, v in os.environ.items() if k not in mod.PROXY_ENV_KEYS}
            with mock.patch.dict(os.environ, clean_bg, clear=True):
                built_bg = mod.build_clean_env(state_dir=st_dir)
            self.assertEqual(built_bg["SSL_CERT_FILE"], str(cert_file))
            self.assertEqual(built_bg["https_proxy"], "http://bob:topsecret@127.0.0.1:8080")

            # Live `SSL_CERT_FILE` overrides saved `CODEX_CA_CERTIFICATE` cleanly (`astra` R5 P2-1)
            mod.atomic_write_json(st_dir / "proxy.json", {"env": {"CODEX_CA_CERTIFICATE": "/old/ca.pem"}})
            new_cert = d / "new-ca.pem"
            new_cert.write_text("NEW", encoding="utf-8")
            with mock.patch.dict(os.environ, {**clean_bg, "SSL_CERT_FILE": str(new_cert)}, clear=True):
                built_rot = mod.build_clean_env(state_dir=st_dir)
            self.assertEqual(built_rot.get("SSL_CERT_FILE"), str(new_cert))
            self.assertNotIn("CODEX_CA_CERTIFICATE", built_rot)

            # Linux uninstall refuses to delete unit files if UnitFileState is still `enabled`
            unit_dir = xdg_dir / "systemd" / "user"
            unit_dir.mkdir(parents=True, exist_ok=True)
            (unit_dir / "codex-quota-wakeup.timer").write_text("[Timer]\n", encoding="utf-8")

            class DummyProc:
                def __init__(self, rc: int, out: str = "", err: str = "") -> None:
                    self.returncode = rc
                    self.stdout = out
                    self.stderr = err

            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir), "XDG_CONFIG_HOME": str(xdg_dir)}):
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/systemctl"):
                        with mock.patch.object(mod, "systemd_user_available", return_value=(True, "")):
                            with mock.patch.object(
                                mod.subprocess,
                                "run",
                                side_effect=[
                                    DummyProc(1, err="disable denied"),
                                    DummyProc(0),
                                    DummyProc(0),
                                    DummyProc(0, out="LoadState=loaded\nActiveState=inactive\nUnitFileState=enabled\n"),
                                    DummyProc(0, out="LoadState=loaded\nActiveState=inactive\n"),
                                ],
                            ):
                                with redirect_stderr(io.StringIO()):
                                    rc_un_fail = mod.main(["uninstall"])
            self.assertEqual(rc_un_fail, 1)
            self.assertTrue((unit_dir / "codex-quota-wakeup.timer").exists())

    def test_scheduler_units_and_macos_bootstrap_rollback(self) -> None:
        svc, tmr = mod.build_systemd_units(
            1800, codex_bin="/opt/my dir/codex%1", model_id="gpt-6-luna", custom_state_dir=Path("/tmp/st$1")
        )
        self.assertIn('"/opt/my dir/codex%%1"', svc)
        self.assertIn("TimeoutStartSec=1500", svc)
        self.assertIn("--min-uptime 300", svc)
        self.assertIn("CODEX_QUOTA_WAKEUP_STATE_DIR=/tmp/st$1", svc)
        self.assertIn("OnCalendar=*-*-* *:03,33:00", tmr)
        self.assertNotIn("OnActiveSec=", tmr)
        self.assertNotIn("OnStartupSec=", tmr)
        self.assertNotIn("Persistent=true", tmr)

        svc_odd, tmr_odd = mod.build_systemd_units(2700)
        self.assertIn("--min-uptime 300", svc_odd)
        self.assertIn("OnActiveSec=2700s", tmr_odd)
        self.assertIn("OnUnitActiveSec=2700s", tmr_odd)
        self.assertNotIn("OnStartupSec=", tmr_odd)
        self.assertNotIn("Persistent=true", tmr_odd)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            st_dir.mkdir(parents=True, exist_ok=True)
            plist_file = d / "LaunchAgents" / f"{mod.LAUNCHD_LABEL}.plist"
            plist_file.parent.mkdir(parents=True, exist_ok=True)
            plist_file.write_bytes(b"OLD_VALID_PLIST")

            class DummyProc:
                def __init__(self, rc: int, err: str = "") -> None:
                    self.returncode = rc
                    self.stdout = ""
                    self.stderr = err

            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                if cmd[:2] == ["launchctl", "print"]:
                    return DummyProc(0)
                if cmd[:2] == ["launchctl", "bootout"]:
                    return DummyProc(0)
                if cmd[:2] == ["launchctl", "bootstrap"]:
                    # Fail the 4 attempts for the new plist, succeed on rollback!
                    bootstrap_count = sum(1 for c in calls if c[:2] == ["launchctl", "bootstrap"])
                    return DummyProc(134, "Input/output error") if bootstrap_count <= 4 else DummyProc(0)
                return DummyProc(0)

            with mock.patch.object(mod, "launchd_plist_path", return_value=plist_file):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(mod.subprocess, "run", side_effect=fake_run):
                        with redirect_stderr(io.StringIO()):
                            rc, _, _ = mod._install_macos(1800, st_dir, codex_bin=None)
            self.assertEqual(rc, 1)
            self.assertEqual(plist_file.read_bytes(), b"OLD_VALID_PLIST")
            self.assertEqual(sum(1 for c in calls if c[:2] == ["launchctl", "bootstrap"]), 5)
            self.assertTrue(any(c[:2] == ["launchctl", "enable"] for c in calls))
            self.assertFalse(any(c[:2] == ["launchctl", "kickstart"] for c in calls))

            # Successful macOS install loads plist (RunAtLoad=False, --min-uptime 300) and triggers kickstart
            ok_calls = []
            ok_out = io.StringIO()

            def fake_run_ok(cmd, **kwargs):
                ok_calls.append(list(cmd))
                return DummyProc(0)

            with mock.patch.object(mod, "launchd_plist_path", return_value=plist_file):
                with mock.patch.object(mod.subprocess, "run", side_effect=fake_run_ok):
                    with redirect_stdout(ok_out):
                        rc_ok, _, _ = mod._install_macos(1800, st_dir, codex_bin=None)
            self.assertEqual(rc_ok, 0)
            domain_target = f"gui/{os.getuid()}/{mod.LAUNCHD_LABEL}"
            self.assertIn(["launchctl", "kickstart", domain_target], ok_calls)
            self.assertIn("min-uptime=300s", ok_out.getvalue())
            self.assertNotIn("RunAtLoad=true", ok_out.getvalue())
            written_pl = mod.plistlib.loads(plist_file.read_bytes())
            self.assertIs(written_pl["RunAtLoad"], False)
            self.assertIn("--min-uptime", written_pl["ProgramArguments"])
            self.assertEqual(
                written_pl["ProgramArguments"][written_pl["ProgramArguments"].index("--min-uptime") + 1],
                "300",
            )

            # macOS `status` handles RunAtLoad=False, legacy RunAtLoad=True, and omitted RunAtLoad cleanly
            for pl_override, expected_flag in (
                (written_pl, "RunAtLoad=False"),
                ({**written_pl, "RunAtLoad": True}, "RunAtLoad=True"),
                ({k: v for k, v in written_pl.items() if k != "RunAtLoad"}, "RunAtLoad=False"),
            ):
                plist_file.write_bytes(mod.plistlib.dumps(pl_override, sort_keys=True))
                st_out = io.StringIO()
                with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                    with mock.patch.object(mod.platform, "system", return_value="Darwin"):
                        with mock.patch.object(mod, "launchd_plist_path", return_value=plist_file):
                            with mock.patch.object(mod.subprocess, "run", return_value=DummyProc(0)):
                                with redirect_stdout(st_out):
                                    rc_st_mac = mod.main(["status"])
                self.assertEqual(rc_st_mac, 0)
                self.assertIn(expected_flag, st_out.getvalue())

            # Kickstart failure reports clearly and returns 1
            err_kick = io.StringIO()

            def fake_run_kick_fail(cmd, **kwargs):
                if cmd[:2] == ["launchctl", "kickstart"]:
                    return DummyProc(3, "No such process")
                return DummyProc(0)

            with mock.patch.object(mod, "launchd_plist_path", return_value=plist_file):
                with mock.patch.object(mod.subprocess, "run", side_effect=fake_run_kick_fail):
                    with redirect_stderr(err_kick):
                        rc_kf, _, _ = mod._install_macos(1800, st_dir, codex_bin=None)
            self.assertEqual(rc_kf, 1)
            self.assertIn("launchctl kickstart failed", err_kick.getvalue())

    def test_ops_commands_install_uninstall_status_logs_rotation_lock_and_nvm_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            xdg_dir = d / "xdg"
            nvm_bin = d / "nvm" / "v22" / "bin"
            nvm_bin.mkdir(parents=True, exist_ok=True)
            fake_node = nvm_bin / "node"
            fake_node.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_node.chmod(0o755)
            # Simulate an npm-installed `codex` wrapper whose `#!/usr/bin/env node` needs sibling `nvm_bin` on PATH
            fake_codex = nvm_bin / "codex"
            fake_codex.write_text("#!/usr/bin/env node\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            env_min = {"PATH": "/usr/bin:/bin", "HOME": str(d)}
            mod.ensure_bin_dir_in_path(env_min, str(fake_codex))
            self.assertTrue(env_min["PATH"].startswith(str(nvm_bin) + ":"))
            mod.ensure_min_codex_version(str(fake_codex), env_min)

            plist = mod.build_launchd_plist(1800, st_dir, codex_bin=str(fake_codex), offset_minute=18)
            self.assertIn(str(nvm_bin), plist["EnvironmentVariables"]["PATH"].split(":"))
            self.assertEqual(plist["StartCalendarInterval"], [{"Minute": 18}, {"Minute": 48}])
            self.assertIs(plist["RunAtLoad"], False)
            self.assertIn("--min-uptime", plist["ProgramArguments"])
            self.assertEqual(
                plist["ProgramArguments"][plist["ProgramArguments"].index("--min-uptime") + 1],
                "300",
            )
            svc_txt, tmr_txt = mod.build_systemd_units(1800, codex_bin=str(fake_codex), offset_minute=18)
            self.assertIn(str(nvm_bin), svc_txt)
            self.assertIn("--min-uptime 300", svc_txt)
            self.assertIn("OnCalendar=*-*-* *:18,48:00", tmr_txt)
            self.assertNotIn("OnStartupSec=", tmr_txt)
            self.assertNotIn("Persistent=true", tmr_txt)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(mod.main(["install", "--minute-offset", "60"]), 2)

            # Log rotation produces 0600 backup `.1` and both files are read back in order
            log_file = st_dir / "wakeup.jsonl"
            mod.append_jsonl_with_rotation(
                log_file,
                {"ts": "2026-11-20T01:00:00+08:00", "status": "ok", "duration_ms": 100, "pools": {}},
                max_bytes=120,
            )
            mod.append_jsonl_with_rotation(
                log_file,
                {
                    "ts": "2026-11-20T01:30:00+08:00",
                    "status": "activated",
                    "duration_ms": 200,
                    "pools": {"codex": {"action": "probed", "probe": {"model": "(codex-default)"}, "verified_active_after": True}},
                },
                max_bytes=120,
            )
            mod.append_jsonl_with_rotation(
                log_file,
                {"ts": "2026-11-20T02:00:00+08:00", "status": "error", "duration_ms": 50, "error": "boom"},
                max_bytes=1024 * 1024,
            )
            rotated = st_dir / "wakeup.jsonl.1"
            self.assertTrue(rotated.is_file())
            self.assertEqual(rotated.stat().st_mode & 0o777, 0o600)
            self.assertEqual(len(mod.read_all_log_records(st_dir)), 3)

            # `status`, `logs --activations`, `logs --errors`, and mutually exclusive flag guard
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir), "XDG_CONFIG_HOME": str(xdg_dir)}):
                out_st = io.StringIO()
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod.shutil, "which", return_value=None):
                        with redirect_stdout(out_st):
                            rc_st = mod.main(["status", "-n", "5"])
                self.assertEqual(rc_st, 0)
                self.assertIn("Total recorded runs: 3 | Activations: 1 | Errors: 1", out_st.getvalue())

                out_act = io.StringIO()
                with redirect_stdout(out_act):
                    rc_act = mod.main(["logs", "--activations", "--json"])
                self.assertEqual(rc_act, 0)
                self.assertEqual(json.loads(out_act.getvalue().strip())["status"], "activated")

                out_err = io.StringIO()
                with redirect_stdout(out_err):
                    rc_err = mod.main(["logs", "--errors", "--json"])
                self.assertEqual(rc_err, 0)
                self.assertEqual(json.loads(out_err.getvalue().strip())["status"], "error")

                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as se:
                        mod.main(["logs", "--activations", "--errors"])
                self.assertEqual(se.exception.code, 2)

                # Concurrent `wakeup.lock` contention returns 0 with `skipped_locked`
                lock_fh = (st_dir / "wakeup.lock").open("a+", encoding="utf-8")
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    out_lk = io.StringIO()
                    with redirect_stdout(out_lk):
                        rc_lk = mod.main(["run"])
                    self.assertEqual(rc_lk, 0)
                    self.assertEqual(json.loads(out_lk.getvalue())["status"], "skipped_locked")
                finally:
                    lock_fh.close()

                # Linux `install`: cron fallback omits `sys.executable`; systemd install uses `loginctl --no-ask-password`
                err_cron = io.StringIO()
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod, "systemd_user_available", return_value=(False, "no bus")):
                        with redirect_stdout(io.StringIO()), redirect_stderr(err_cron):
                            rc_cron = mod.main(["install", "--codex-bin", str(fake_codex)])
                self.assertEqual(rc_cron, 1)
                self.assertIn("crontab -e", err_cron.getvalue())
                self.assertIn("--min-uptime 300", err_cron.getvalue())
                self.assertNotIn(sys.executable, err_cron.getvalue())

                recorded_cmds = []

                class DummyProc:
                    def __init__(self, rc: int = 0, out: str = "", err: str = "") -> None:
                        self.returncode = rc
                        self.stdout = out
                        self.stderr = err

                def fake_linux_run(cmd, **kwargs):
                    recorded_cmds.append(list(cmd))
                    if len(cmd) >= 2 and cmd[1] == "--version":
                        return DummyProc(0, out="codex-cli 0.170.0\n")
                    if cmd[:2] == ["loginctl", "show-user"]:
                        return DummyProc(0, out="Linger=no\n")
                    if cmd[:2] == ["loginctl", "--no-ask-password"]:
                        return DummyProc(1, err="Interactive authentication required")
                    return DummyProc(0)

                out_inst = io.StringIO()
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/loginctl"):
                        with mock.patch.object(mod, "systemd_user_available", return_value=(True, "")):
                            with mock.patch.object(mod.subprocess, "run", side_effect=fake_linux_run):
                                with redirect_stdout(out_inst):
                                    rc_inst = mod.main(
                                        ["install", "--minute-offset", "18", "--codex-bin", str(fake_codex)]
                                    )
                self.assertEqual(rc_inst, 0)
                self.assertIn("min-uptime=300s", out_inst.getvalue())
                self.assertNotIn("Persistent=true", out_inst.getvalue())
                self.assertIn(["loginctl", "--no-ask-password", "enable-linger"], recorded_cmds)
                self.assertTrue((xdg_dir / "systemd" / "user" / "codex-quota-wakeup.timer").is_file())

                out_st_linux = io.StringIO()
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/systemctl"):
                        with mock.patch.object(
                            mod.subprocess,
                            "run",
                            side_effect=lambda cmd, **kw: DummyProc(
                                0, out=("active\n" if "is-active" in cmd else "Linger=yes\n")
                            ),
                        ):
                            with redirect_stdout(out_st_linux):
                                rc_st_linux = mod.main(["status"])
                self.assertEqual(rc_st_linux, 0)
                self.assertIn("schedule=hourly at :18,:48", out_st_linux.getvalue())

                # Non-hour-dividing timer (`OnActiveSec=2700s` + `OnUnitActiveSec=2700s`) still parses cleanly in `status`
                _, tmr_2700 = mod.build_systemd_units(2700)
                (xdg_dir / "systemd" / "user" / "codex-quota-wakeup.timer").write_text(tmr_2700, encoding="utf-8")
                out_st_odd = io.StringIO()
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/systemctl"):
                        with mock.patch.object(
                            mod.subprocess,
                            "run",
                            side_effect=lambda cmd, **kw: DummyProc(
                                0, out=("active\n" if "is-active" in cmd else "Linger=yes\n")
                            ),
                        ):
                            with redirect_stdout(out_st_odd):
                                rc_st_odd = mod.main(["status"])
                self.assertEqual(rc_st_odd, 0)
                self.assertIn("schedule=every 2700s", out_st_odd.getvalue())

                # macOS `uninstall` clean unload removes plist
                plist_path = d / "LaunchAgents" / f"{mod.LAUNCHD_LABEL}.plist"
                plist_path.parent.mkdir(parents=True, exist_ok=True)
                plist_path.write_text("<plist/>", encoding="utf-8")

                def fake_mac_un(cmd, **kwargs):
                    if cmd[:2] == ["launchctl", "print"]:
                        return DummyProc(113, err="Could not find service")
                    return DummyProc(0)

                with mock.patch.object(mod.platform, "system", return_value="Darwin"):
                    with mock.patch.object(mod, "launchd_plist_path", return_value=plist_path):
                        with mock.patch.object(mod.subprocess, "run", side_effect=fake_mac_un):
                            with redirect_stdout(io.StringIO()):
                                rc_un_mac = mod.main(["uninstall"])
                self.assertEqual(rc_un_mac, 0)
                self.assertFalse(plist_path.exists())

    def test_system_layer_login_restriction_missing_account_id_and_force_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            codex_home = d / "codex_home"
            codex_home.mkdir(parents=True, exist_ok=True)
            auth_file = codex_home / "auth.json"
            auth_file.write_text('{"tokens": {"access_token": "synthetic"}}', encoding="utf-8")

            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            base_ep = 1820000000
            cur_dt = dt.datetime.fromtimestamp(base_ep, tz=dt.timezone.utc)
            conflict_layers = [
                {"name": {"type": "user"}, "config": {"forced_login_method": "chatgpt"}},
                {"name": {"type": "system"}, "config": {"forced_login_method": "api"}},
            ]
            s1 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, config_layers=conflict_layers)
            s2 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS + 3, config_layers=conflict_layers)

            sent = [0]

            def fail_if_sent(*args, **kwargs):
                sent[0] += 1
                raise AssertionError("exec must not be spawned")

            with mock.patch.dict(
                os.environ,
                {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir), "CODEX_HOME": str(codex_home)},
            ):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        # 1) System-layer `forced_login_method="api"` overridden by user `"chatgpt"` skips exec cleanly
                        out1 = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", side_effect=[(s1, 1), (s2, 1)]):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=fail_if_sent):
                                with redirect_stdout(out1):
                                    rc1 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc1, 0)
                        self.assertEqual(sent[0], 0)
                        self.assertTrue(auth_file.is_file())
                        self.assertEqual(
                            json.loads(out1.getvalue())["pools"]["codex"]["reason"],
                            "system_login_restriction_present",
                        )

                        # 2) Identity cascade fallback:
                        #    - Missing accountId + valid email -> hashed `email:<sha256>` key + visible warning (never plaintext)
                        #    - Missing BOTH accountId and email -> fails loud (exit 1, error), NOT silent ok!
                        no_aid_with_email = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="", email="Alice@Example.com")
                        no_aid_with_email2 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS + 3, account_id="", email="Alice@Example.com")
                        email_key = mod.extract_account_identity_key(no_aid_with_email)
                        self.assertIsNotNone(email_key)
                        self.assertTrue(email_key.startswith("email:"))
                        self.assertNotIn("alice", email_key.lower())

                        out_fb = io.StringIO()
                        with mock.patch.object(
                            mod, "fetch_quota_with_retries", side_effect=[(no_aid_with_email, 1), (no_aid_with_email2, 1)]
                        ):
                            with redirect_stdout(out_fb):
                                rc_fb = mod.main(["run", "--dry-run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_fb, 0)
                        rec_fb = json.loads(out_fb.getvalue())
                        self.assertEqual(rec_fb["pools"]["codex"]["action"], "dry_run_would_wake")
                        self.assertIn("hashed email identity key", rec_fb.get("warning", ""))

                        # Email fallback STILL blocks if system layer has forced_chatgpt_workspace_id!
                        ws_restrict_layers = [
                            {"name": {"type": "system"}, "config": {"forced_chatgpt_workspace_id": "ws-corp-1"}}
                        ]
                        no_aid_ws1 = _make_drifting_bundle(
                            base_ep + mod.WEEK_SECONDS, account_id="", email="Alice@Example.com", config_layers=ws_restrict_layers
                        )
                        no_aid_ws2 = _make_drifting_bundle(
                            base_ep + mod.WEEK_SECONDS + 3, account_id="", email="Alice@Example.com", config_layers=ws_restrict_layers
                        )
                        out_ws = io.StringIO()
                        with mock.patch.object(
                            mod, "fetch_quota_with_retries", side_effect=[(no_aid_ws1, 1), (no_aid_ws2, 1)]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=fail_if_sent):
                                with redirect_stdout(out_ws):
                                    rc_ws = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_ws, 0)
                        self.assertEqual(json.loads(out_ws.getvalue())["pools"]["codex"]["reason"], "system_login_restriction_present")

                        no_aid_no_email = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="", email="")
                        self.assertIsNone(mod.extract_account_identity_key(no_aid_no_email))
                        null_email = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="acct-alpha", email=None)
                        with_email = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="acct-alpha", email="a@example.com")
                        self.assertIsNotNone(mod.extract_account_identity_key(null_email))
                        self.assertNotEqual(
                            mod.extract_account_identity_key(null_email),
                            mod.extract_account_identity_key(with_email),
                        )
                        err2 = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", side_effect=[(no_aid_no_email, 1)]):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=fail_if_sent):
                                with redirect_stderr(err2):
                                    rc2 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc2, 1)
                        rec2 = json.loads(err2.getvalue())
                        self.assertEqual(rec2["status"], "error")
                        self.assertEqual(rec2["pools"]["codex"]["reason"], "missing_account_identity")

                        # Version gate accepts >= 0.158.0 and rejects 0.157.9
                        fake_158 = d / "codex-158"
                        fake_158.write_text("#!/bin/sh\necho 'codex-cli 0.158.0'\n", encoding="utf-8")
                        fake_158.chmod(0o755)
                        mod.ensure_min_codex_version(str(fake_158), mod.build_clean_env())
                        fake_157 = d / "codex-157"
                        fake_157.write_text("#!/bin/sh\necho 'codex-cli 0.157.9'\n", encoding="utf-8")
                        fake_157.chmod(0o755)
                        with self.assertRaises(RuntimeError):
                            mod.ensure_min_codex_version(str(fake_157), mod.build_clean_env())

                        # 3) `--force` still respects `quota_exhausted_or_blocked` (`usedPercent=100`) AND rolling 12/week cap!
                        exhausted = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, used_pct=100)
                        out3 = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", side_effect=[(exhausted, 1)]):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=fail_if_sent):
                                with redirect_stdout(out3):
                                    rc3 = mod.main(["run", "--force", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc3, 0)
                        self.assertEqual(sent[0], 0)
                        self.assertEqual(
                            json.loads(out3.getvalue())["pools"]["codex"]["reason"],
                            "quota_exhausted_or_blocked",
                        )
                        self.assertEqual((st_dir / "wakeup.jsonl").stat().st_mode & 0o777, 0o600)

                        active_5pct = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, used_pct=5)
                        acct_k = mod.extract_account_identity_key(active_5pct)
                        assert acct_k is not None
                        capped_entry = {
                            "account_key": acct_k,
                            "last_probe_epoch": float(base_ep - 10000),
                            "probe_epochs": [
                                float(base_ep - (i + 1) * 10000) for i in range(mod.MAX_PROBES_PER_WEEK)
                            ],
                            "verified_active": True,
                            "unverified_streak": 0,
                        }
                        mod.atomic_write_json(
                            st_dir / "state.json",
                            {"pools": {"codex": capped_entry}, "accounts": {acct_k: capped_entry}},
                        )
                        err4 = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", side_effect=[(active_5pct, 1)]):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=fail_if_sent):
                                with redirect_stderr(err4):
                                    rc4 = mod.main(["run", "--force", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc4, 1)
                        self.assertEqual(sent[0], 0)
                        rec4 = json.loads(err4.getvalue())
                        self.assertEqual(rec4["status"], "error")
                        self.assertEqual(rec4["pools"]["codex"]["reason"], "weekly_wakeup_cap_reached")

    def test_system_uptime_parsing_linux_and_macos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            uptime_file = Path(td) / "uptime"
            with mock.patch.object(mod.sys, "platform", "linux"):
                with mock.patch.object(mod, "_PROC_UPTIME_PATH", str(uptime_file)):
                    uptime_file.write_text("123.45 999.00\n", encoding="utf-8")
                    self.assertAlmostEqual(mod.get_system_uptime_seconds(), 123.45, places=2)

                    uptime_file.write_text("0.00 0.00\n", encoding="utf-8")
                    self.assertEqual(mod.get_system_uptime_seconds(), 0.0)

                    for bad in ("", "   \n", "-5.0 1.0\n", "nan 1.0\n", "inf 1.0\n", "notanumber 1.0\n"):
                        uptime_file.write_text(bad, encoding="utf-8")
                        self.assertIsNone(mod.get_system_uptime_seconds(), f"expected None for {bad!r}")

                    uptime_file.unlink()
                    self.assertIsNone(mod.get_system_uptime_seconds())

        class DummyProc:
            def __init__(self, rc: int, out: str = "") -> None:
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        with mock.patch.object(mod.sys, "platform", "darwin"):
            with mock.patch.object(mod.time, "time", return_value=1795444191.913346):
                sample = "{ sec = 1795444091, usec = 413346 } Mon Nov 23 22:28:11 2026\n"
                with mock.patch.object(mod.shutil, "which", return_value=None):
                    with mock.patch.object(mod.subprocess, "run", return_value=DummyProc(0, sample)) as mock_run:
                        self.assertAlmostEqual(mod.get_system_uptime_seconds(), 100.5, places=3)
                        self.assertEqual(mock_run.call_args[0][0], ["/usr/sbin/sysctl", "-n", "kern.boottime"])
                        self.assertEqual(mock_run.call_args[1]["timeout"], 5)

                with mock.patch.object(mod.shutil, "which", return_value="/custom/bin/sysctl"):
                    with mock.patch.object(mod.subprocess, "run", return_value=DummyProc(0, sample)) as mock_run2:
                        self.assertAlmostEqual(mod.get_system_uptime_seconds(), 100.5, places=3)
                        self.assertEqual(mock_run2.call_args[0][0], ["/custom/bin/sysctl", "-n", "kern.boottime"])

                # Without usec
                with mock.patch.object(mod.subprocess, "run", return_value=DummyProc(0, "{ sec = 1795444091 }")):
                    self.assertAlmostEqual(mod.get_system_uptime_seconds(), 100.913346, places=3)

                # Clock rollback (boot_ts in future -> negative uptime) returns None
                future = "{ sec = 1795445000, usec = 0 } Mon Nov 23 22:43:20 2026\n"
                with mock.patch.object(mod.subprocess, "run", return_value=DummyProc(0, future)):
                    self.assertIsNone(mod.get_system_uptime_seconds())

                # Error exit / malformed output / exception all degrade to None
                for bad_proc in (
                    DummyProc(1, sample),
                    DummyProc(0, "unexpected format"),
                    DummyProc(0, "{ sec = 0, usec = 0 }"),
                    DummyProc(0, "{ sec = 1795444091, usec = 1500000 }"),
                ):
                    with mock.patch.object(mod.subprocess, "run", return_value=bad_proc):
                        self.assertIsNone(mod.get_system_uptime_seconds())

                with mock.patch.object(
                    mod.subprocess, "run", side_effect=subprocess.TimeoutExpired(["sysctl"], 5)
                ):
                    self.assertIsNone(mod.get_system_uptime_seconds())

        with mock.patch.object(mod.sys, "platform", "win32"):
            self.assertIsNone(mod.get_system_uptime_seconds())

    def test_wait_for_min_uptime_branches_and_run_ordering_and_version_timeout(self) -> None:
        # 1) min_uptime <= 0 skips reading OS uptime and sleeping
        with mock.patch.object(mod, "get_system_uptime_seconds") as mock_up:
            with mock.patch.object(mod.time, "sleep") as mock_sleep:
                self.assertEqual(mod.wait_for_min_uptime(0), 0.0)
                self.assertEqual(mod.wait_for_min_uptime(-5), 0.0)
        mock_up.assert_not_called()
        mock_sleep.assert_not_called()

        # 2) Uptime below threshold sleeps remaining seconds and logs to stderr unless quiet
        err_buf = io.StringIO()
        with mock.patch.object(mod, "get_system_uptime_seconds", return_value=42.5):
            with mock.patch.object(mod.time, "sleep") as mock_sleep:
                with redirect_stderr(err_buf):
                    slept = mod.wait_for_min_uptime(300, quiet=False)
        self.assertAlmostEqual(slept, 257.5, places=3)
        mock_sleep.assert_called_once_with(257.5)
        self.assertIn("waiting 257.5s", err_buf.getvalue())

        err_quiet = io.StringIO()
        with mock.patch.object(mod, "get_system_uptime_seconds", return_value=100.0):
            with mock.patch.object(mod.time, "sleep") as mock_sleep_q:
                with redirect_stderr(err_quiet):
                    slept_q = mod.wait_for_min_uptime(300, quiet=True)
        self.assertAlmostEqual(slept_q, 200.0, places=3)
        mock_sleep_q.assert_called_once_with(200.0)
        self.assertEqual(err_quiet.getvalue(), "")

        # 3) Uptime >= threshold or unreadable (None) does not sleep
        for val in (300.0, 999.0, None):
            with mock.patch.object(mod, "get_system_uptime_seconds", return_value=val):
                with mock.patch.object(mod.time, "sleep") as mock_sleep_no:
                    self.assertEqual(mod.wait_for_min_uptime(300), 0.0)
            mock_sleep_no.assert_not_called()

        # 4) --min-uptime bounds validation returns exit code 2
        with redirect_stderr(io.StringIO()):
            self.assertEqual(mod.main(["run", "--min-uptime", "-1"]), 2)
            self.assertEqual(mod.main(["run", "--min-uptime", "3601"]), 2)

        # 5) ensure_min_codex_version uses VERSION_CHECK_TIMEOUT_SECONDS (45s)
        self.assertEqual(mod.VERSION_CHECK_TIMEOUT_SECONDS, 45)
        captured_timeout = []

        def fake_ver_run(cmd, **kwargs):
            captured_timeout.append(kwargs.get("timeout"))
            return subprocess.CompletedProcess(cmd, 0, "codex-cli 0.170.0\n", "")

        with mock.patch.object(mod.subprocess, "run", side_effect=fake_ver_run):
            mod.ensure_min_codex_version("/usr/bin/codex", {"PATH": "/usr/bin"})
        self.assertEqual(captured_timeout, [45])

        # 6) execute_run invokes wait_for_min_uptime BEFORE flock, version check, and duration_ms timer
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            events = []
            mono_clock = [1000.0]

            def fake_monotonic():
                return mono_clock[0]

            def fake_wait(min_s, quiet=False):
                events.append(("wait", min_s, quiet))
                # Simulate a 120s boot-grace sleep before execution timer starts
                mono_clock[0] += 120.0
                return 120.0

            orig_flock = mod.fcntl.flock

            def spy_flock(fd, op):
                events.append(("flock",))
                return orig_flock(fd, op)

            def spy_version(cbin, env):
                events.append(("version",))
                mono_clock[0] += 0.25

            active_bundle = _make_drifting_bundle(
                int(dt.datetime.now(dt.timezone.utc).timestamp()) + mod.WEEK_SECONDS, used_pct=12
            )
            out_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "monotonic", side_effect=fake_monotonic):
                    with mock.patch.object(mod, "wait_for_min_uptime", side_effect=fake_wait):
                        with mock.patch.object(mod.fcntl, "flock", side_effect=spy_flock):
                            with mock.patch.object(mod, "ensure_min_codex_version", side_effect=spy_version):
                                with mock.patch.object(
                                    mod, "fetch_quota_with_retries", return_value=(active_bundle, 1)
                                ):
                                    with redirect_stdout(out_buf):
                                        rc = mod.main(
                                            ["run", "--min-uptime", "300", "--codex-bin", str(fake_codex)]
                                        )
            self.assertEqual(rc, 0)
            self.assertEqual([e[0] for e in events], ["wait", "flock", "version"])
            self.assertEqual(events[0], ("wait", 300, False))
            rec = json.loads(out_buf.getvalue().strip())
            self.assertEqual(rec["status"], "ok")
            self.assertEqual(rec["duration_ms"], 250)

    def test_classify_resets_at_and_unactivated_modes(self) -> None:
        now_ep = 1830000000
        now_utc = dt.datetime.fromtimestamp(now_ep, tz=dt.timezone.utc)

        # 4-state classify_resets_at
        self.assertEqual(mod.classify_resets_at({})[0], "absent")
        self.assertEqual(mod.classify_resets_at({"resetsAt": None})[0], "absent")
        self.assertEqual(mod.classify_resets_at({"resetsAt": ""})[0], "absent")
        self.assertEqual(mod.classify_resets_at({"resetsAt": 0})[0], "zero")
        self.assertEqual(mod.classify_resets_at({"resetsAt": 0.0})[0], "zero")
        self.assertEqual(mod.classify_resets_at({"resetsAt": 1})[0], "zero")
        kind_ts, dt_ts, ep_ts = mod.classify_resets_at({"resetsAt": now_ep + mod.WEEK_SECONDS})
        self.assertEqual(kind_ts, "timestamp")
        self.assertIsNotNone(dt_ts)
        self.assertEqual(ep_ts, now_ep + mod.WEEK_SECONDS)
        for bad in (-1, True, False, "2027-01-01", float("nan"), float("inf"), 1e20):
            self.assertEqual(mod.classify_resets_at({"resetsAt": bad})[0], "invalid", f"expected invalid for {bad!r}")

        def _eval_win(resets_at, used_pct=0, sibling=None):
            rl = {
                "ordinaryUsageAllowed": True,
                "rateLimits": {
                    "limitId": "codex",
                    "planType": "pro",
                    "primary": {"usedPercent": used_pct, "windowDurationMins": 10080, "resetsAt": resets_at},
                },
            }
            if sibling is not None:
                rl["rateLimits"]["secondary"] = sibling
            w = mod.extract_weekly_window(rl)
            return mod.evaluate_weekly_activity(w, now_utc)

        # Absent / zero / stale-expired (> 5m) trigger wakeup; brief rollover (<= 5m) waits
        self.assertEqual(_eval_win(None)[:2], (False, "unactivated_missing_reset"))
        self.assertEqual(_eval_win(0)[:2], (False, "unactivated_zero_reset"))
        self.assertEqual(_eval_win(now_ep - 120)[:2], (True, "reset_window_rollover_pending"))
        self.assertEqual(_eval_win(now_ep - 301)[:2], (False, "unactivated_expired_reset"))

        # 1h clock-skew grace window & future >7d tolerance route into drift check instead of erroring
        self.assertEqual(_eval_win(now_ep + mod.WEEK_SECONDS - 1200)[:2], (False, "unactivated_100pct"))
        self.assertEqual(_eval_win(now_ep + mod.WEEK_SECONDS - 7200)[:2], (True, "reset_timer_counting_down"))
        self.assertEqual(_eval_win(now_ep + mod.WEEK_SECONDS + 7200)[:2], (False, "unactivated_100pct"))

        # Small server top-up / overage slack on `usedPercent` ([-10, 110]) is tolerated cleanly
        for neg_used in (-0.0733, mod.MIN_USED_PERCENT):
            act_c, rsn_c, meta_c = _eval_win(now_ep + mod.WEEK_SECONDS - 7200, used_pct=neg_used)
            self.assertEqual((act_c, rsn_c), (True, "reset_timer_counting_down"))
            self.assertEqual(meta_c["remaining_pct"], round(100.0 - neg_used, 4))
            act_u, rsn_u, meta_u = _eval_win(None, used_pct=neg_used)
            self.assertEqual((act_u, rsn_u), (False, "unactivated_missing_reset"))
            self.assertEqual(meta_u["remaining_pct"], round(100.0 - neg_used, 4))
        for over_used in (100.0733, mod.MAX_USED_PERCENT):
            act_x, rsn_x, meta_x = _eval_win(now_ep + mod.WEEK_SECONDS, used_pct=over_used)
            self.assertEqual((act_x, rsn_x), (True, "quota_exhausted_or_blocked"))
            self.assertEqual(meta_x["remaining_pct"], 0.0)
            self.assertEqual(
                _eval_win(
                    now_ep + mod.WEEK_SECONDS,
                    sibling={"usedPercent": over_used, "windowDurationMins": 300, "resetsAt": now_ep + 300},
                )[:2],
                (True, "quota_exhausted_or_blocked"),
            )
        # `_check_force_safety_block` uses the same [-10, 110] tolerance
        self.assertIsNone(
            mod._check_force_safety_block(
                mod.extract_weekly_window(
                    {
                        "rateLimits": {
                            "limitId": "codex",
                            "planType": "prolite",
                            "primary": {"usedPercent": -0.0733, "windowDurationMins": 10080, "resetsAt": None},
                        }
                    }
                ),
                now_utc,
                None,
            )
        )
        self.assertEqual(
            mod._check_force_safety_block(
                mod.extract_weekly_window(
                    {
                        "rateLimits": {
                            "limitId": "codex",
                            "planType": "prolite",
                            "primary": {"usedPercent": 100.5, "windowDurationMins": 10080, "resetsAt": now_ep + 3600},
                        }
                    }
                ),
                now_utc,
                None,
            ),
            "quota_exhausted_or_blocked",
        )

        # Malformed primary weekly fields fail loud; malformed sibling 5h fields degrade gracefully
        for bad_used in (-10.1, 110.1, -50, 150, float("nan"), True, "0", None):
            with self.assertRaises(ValueError):
                _eval_win(now_ep + mod.WEEK_SECONDS, used_pct=bad_used)
        with self.assertRaises(ValueError):
            _eval_win("not-an-epoch")
        for bad_sib in (
            "bad-sibling",
            {"usedPercent": -5, "windowDurationMins": 300, "resetsAt": now_ep + 300},
            {"usedPercent": 150, "windowDurationMins": 300, "resetsAt": now_ep + 300},
            {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": "bad-ts"},
            {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": now_ep + 300 * 60 + 100000},
        ):
            self.assertEqual(_eval_win(now_ep + mod.WEEK_SECONDS, sibling=bad_sib)[:2], (False, "unactivated_100pct"))

    def test_no_reset_direct_wakeup_and_delayed_3round_post_wake_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.172.3'\n", encoding="utf-8")
            fake_codex.chmod(0o755)
            self.assertEqual(mod.ensure_min_codex_version(str(fake_codex), mod.build_clean_env()), "0.172.3")

            base_ep = 1835000000
            cur_dt = dt.datetime.fromtimestamp(base_ep, tz=dt.timezone.utc)
            b_absent = _make_drifting_bundle(None)
            locked_ts = base_ep + mod.WEEK_SECONDS + 5
            b_locked_1 = _make_drifting_bundle(locked_ts)
            b_locked_2 = _make_drifting_bundle(locked_ts + 1)

            sent = [0]

            def ok_send(*args, **kwargs):
                sent[0] += 1
                return (
                    {"thread_id": "t-delayed", "response": "OK", "duration_seconds": 1.2, "total_tokens": 95},
                    "ephemeral_exec",
                )

            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        # 1) Absent -> direct wakeup (no redundant pre-check) -> post-wake R1 absent -> R2 new ts -> R3 stable ts!
                        out1 = io.StringIO()
                        with mock.patch.object(
                            mod,
                            "fetch_quota_with_retries",
                            side_effect=[(b_absent, 1), (b_absent, 1), (b_locked_1, 1), (b_locked_2, 1)],
                        ) as mock_f1:
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=ok_send):
                                with redirect_stdout(out1):
                                    rc1 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc1, 0)
                        self.assertEqual(sent[0], 1)
                        self.assertEqual(mock_f1.call_count, 4)
                        rec1 = json.loads(out1.getvalue())
                        self.assertEqual(rec1["status"], "activated")
                        self.assertEqual(rec1["codex_version"], "0.172.3")
                        self.assertEqual(rec1["pools"]["codex"]["reason_after"], "reset_time_locked")
                        self.assertTrue(rec1["pools"]["codex"]["verified_active_after"])

                        # 2) Post-wake R1 & R2 still absent -> R3 runs and verifies late activation!
                        out2 = io.StringIO()
                        b_other_absent = _make_drifting_bundle(None, account_id="acct-B")
                        b_other_used = _make_drifting_bundle(locked_ts, used_pct=1, account_id="acct-B")
                        with mock.patch.object(
                            mod,
                            "fetch_quota_with_retries",
                            side_effect=[(b_other_absent, 1), (b_other_absent, 1), (b_other_absent, 1), (b_other_used, 1)],
                        ) as mock_f2:
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=ok_send):
                                with redirect_stdout(out2):
                                    rc2 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc2, 0)
                        self.assertEqual(mock_f2.call_count, 4)
                        self.assertTrue(json.loads(out2.getvalue())["pools"]["codex"]["verified_active_after"])

                        # 3) Near-7d pre-check with <= 1s jitter skips as already_locked; backward jump skips as mode_changed
                        b_drift_1 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="acct-C")
                        b_jitter_1 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS + 1, account_id="acct-C")
                        out3 = io.StringIO()
                        with mock.patch.object(
                            mod, "fetch_quota_with_retries", side_effect=[(b_drift_1, 1), (b_jitter_1, 1)]
                        ):
                            with redirect_stdout(out3):
                                rc3 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc3, 0)
                        self.assertEqual(json.loads(out3.getvalue())["pools"]["codex"]["reason"], "reset_time_already_locked")

                        b_back_jump = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS - 10, account_id="acct-C")
                        out4 = io.StringIO()
                        with mock.patch.object(
                            mod, "fetch_quota_with_retries", side_effect=[(b_drift_1, 1), (b_back_jump, 1)]
                        ):
                            with redirect_stdout(out4):
                                rc4 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc4, 0)
                        self.assertEqual(json.loads(out4.getvalue())["pools"]["codex"]["reason"], "reset_time_mode_changed")

                        # 4) Post-wake usedPercent > 0 WITHOUT valid future resetsAt is NOT verified (`usage_without_reset_time`)
                        b_used_no_ts = _make_drifting_bundle(None, used_pct=2, account_id="acct-D")
                        b_d_absent = _make_drifting_bundle(None, used_pct=0, account_id="acct-D")
                        err5 = io.StringIO()
                        with mock.patch.object(
                            mod,
                            "fetch_quota_with_retries",
                            side_effect=[(b_d_absent, 1), (b_used_no_ts, 1), (b_used_no_ts, 1), (b_used_no_ts, 1)],
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=ok_send):
                                with redirect_stderr(err5):
                                    rc5 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc5, 1)
                        rec5 = json.loads(err5.getvalue())
                        self.assertEqual(rec5["status"], "partial_error")
                        self.assertFalse(rec5["pools"]["codex"]["verified_active_after"])
                        self.assertEqual(rec5["pools"]["codex"]["reason_after"], "usage_without_reset_time")

    def test_state_recovery_single_fault_backup_legacy_sleep_and_pre_send_persist_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            st_dir.mkdir(parents=True, exist_ok=True)
            st_path = st_dir / "state.json"
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            # 1) Non-object root or non-object pools/accounts fail strict read-only load_state_file
            bad_containers = [
                "{broken json",
                "[]",
                json.dumps({"pools": None}),
                json.dumps({"accounts": None}),
                json.dumps({"pools": "bad"}),
                json.dumps({"accounts": []}),
            ]
            for raw in bad_containers:
                st_path.write_text(raw, encoding="utf-8")
                with self.assertRaises(RuntimeError, msg=f"expected RuntimeError for {raw!r}"):
                    mod.load_state_file(st_path)

            # 2) Legacy pre-upgrade state written after >2h laptop sleep (last_probe_epoch - probe_epochs[-1] > 3600)
            #    and unrelated historical entries MUST load cleanly without self-locking!
            base_ep = 1840000000.0
            legacy_sleep_state = {
                "pools": {
                    "codex": {
                        "account_key": "id:legacy",
                        "last_probe_epoch": base_ep + 7200.0,
                        "probe_epochs": [base_ep],
                        "verified_active": True,
                        "unverified_streak": 0,
                    }
                },
                "accounts": {
                    "id:legacy": {
                        "account_key": "id:legacy",
                        "last_probe_epoch": base_ep + 7200.0,
                        "probe_epochs": [base_ep],
                        "verified_active": True,
                        "unverified_streak": 0,
                    },
                    "id:old-partial": {},
                },
            }
            mod.atomic_write_json(st_path, legacy_sleep_state)
            loaded_sleep = mod.load_state_file(st_path)
            self.assertEqual(loaded_sleep["pools"]["codex"]["last_probe_epoch"], base_ep + 7200.0)

            # 3) Single-fault corrupt backup recovery: status warns read-only; 1st run backs up & continues with warning;
            #    2nd corruption within 24h halts loudly (exit 1) without probing.
            st_path.write_text("{broken json", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                out_st = io.StringIO()
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod.shutil, "which", return_value=None):
                        with redirect_stdout(out_st):
                            rc_st = mod.main(["status"])
                self.assertEqual(rc_st, 0)
                self.assertIn("State warning:", out_st.getvalue())
                self.assertTrue(st_path.exists())

                b_healthy = _make_drifting_bundle(int(base_ep) + mod.WEEK_SECONDS - 7200, used_pct=5)
                out_rec1 = io.StringIO()
                with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_healthy, 1)):
                    with redirect_stdout(out_rec1):
                        rc_rec1 = mod.main(["run", "--codex-bin", str(fake_codex)])
                self.assertEqual(rc_rec1, 0)
                rec1 = json.loads(out_rec1.getvalue())
                self.assertIn("backed up to state.json.corrupt", rec1.get("warning", ""))
                self.assertTrue((st_dir / "state.json.corrupt").exists())

                st_path.write_text("{broken again", encoding="utf-8")
                err_rec2 = io.StringIO()
                with mock.patch.object(mod, "fetch_quota_with_retries") as mock_f_bad:
                    with redirect_stderr(err_rec2):
                        rc_rec2 = mod.main(["run", "--codex-bin", str(fake_codex)])
                self.assertEqual(rc_rec2, 1)
                mock_f_bad.assert_not_called()
                rec2 = json.loads(err_rec2.getvalue())
                self.assertEqual(rec2["stage"], "load_state")
                self.assertIn("corrupted repeatedly", rec2["error"])

            # 4) Pre-send state persistence failure refuses to send and emits structured JSON error (exit 1)
            st_disk = d / "st_disk"
            b_abs = _make_drifting_bundle(None)
            err_disk = io.StringIO()
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_disk)}):
                with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_abs, 1)):
                    with mock.patch.object(mod, "atomic_write_json", side_effect=OSError("disk full")):
                        with mock.patch.object(mod, "send_wakeup_request", side_effect=AssertionError("must not send")):
                            with redirect_stderr(err_disk):
                                rc_disk = mod.main(["run", "--codex-bin", str(fake_codex)])
            self.assertEqual(rc_disk, 1)
            rec_disk = json.loads(err_disk.getvalue())
            self.assertEqual(rec_disk["status"], "error")
            self.assertIn("disk full", rec_disk["error"])

            # 5) Legacy state without probe_epochs still counts last_probe_epoch, and up to 20 epochs are retained
            legacy_entry = {
                "account_key": "id:legacy",
                "last_probe_epoch": base_ep - 600.0,
                "verified_active": True,
                "unverified_streak": 0,
            }
            mod.atomic_write_json(st_path, {"pools": {"codex": legacy_entry}, "accounts": {"id:legacy": legacy_entry}})
            loaded = mod.load_state_file(st_path)
            self.assertEqual(len(mod._recent_probe_epochs(loaded["pools"]["codex"], base_ep)), 1)

            many_epochs = {"probe_epochs": [base_ep - (i + 1) * 100.0 for i in range(15)]}
            self.assertEqual(len(mod._recent_probe_epochs(many_epochs, base_ep)), 15)
            self.assertEqual(mod._check_probe_budget_block(many_epochs, base_ep), "weekly_wakeup_cap_reached")

    def test_natural_recovery_dry_run_force_parity_and_status_observability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            base_ep = 1845000000
            cur_dt = dt.datetime.fromtimestamp(base_ep, tz=dt.timezone.utc)
            b_active = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS - 3600, used_pct=8)
            acct_k = mod.extract_account_identity_key(b_active)
            assert acct_k is not None
            cooldown_entry = {
                "account_key": acct_k,
                "last_probe_epoch": float(base_ep - 600),
                "probe_epochs": [float(base_ep - 600)],
                "model": "(codex-default)",
                "model_source": "cli_default",
                "verified_active": False,
                "unverified_streak": 1,
            }
            mod.atomic_write_json(
                st_dir / "state.json",
                {"pools": {"codex": cooldown_entry}, "accounts": {acct_k: cooldown_entry}},
            )

            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        # 1) status surfaces Pool guards when in cooldown
                        out_st = io.StringIO()
                        with mock.patch.object(mod.platform, "system", return_value="Linux"):
                            with mock.patch.object(mod.shutil, "which", return_value=None):
                                with redirect_stdout(out_st):
                                    mod.main(["status"])
                        self.assertIn("Pool guards: codex:unverified_probe_cooldown", out_st.getvalue())

                        # 2) Natural recovery clears cooldown on real run; --dry-run never mutates state.json
                        out_df = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_active, 1)):
                            with redirect_stdout(out_df):
                                rc_df = mod.main(["run", "--dry-run", "--force", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_df, 0)
                        self.assertEqual(json.loads(out_df.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake")
                        self.assertFalse(mod.load_state_file(st_dir / "state.json")["pools"]["codex"]["verified_active"])

                        # 3) usedPercent > 0 WITHOUT valid future resetsAt does NOT trigger natural recovery on disk,
                        #    while manual `--force` CAN override 2h cooldown and 24h backoff!
                        b_used_no_ts = _make_drifting_bundle(None, used_pct=8)
                        out_no_rec = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_used_no_ts, 1)):
                            with redirect_stdout(out_no_rec):
                                rc_nr = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_nr, 0)
                        self.assertFalse(mod.load_state_file(st_dir / "state.json")["pools"]["codex"]["verified_active"])

                        backoff_entry = dict(
                            cooldown_entry,
                            unverified_streak=mod.MAX_UNVERIFIED_STREAK,
                            probe_epochs=[float(base_ep - 1800), float(base_ep - 1200), float(base_ep - 600)],
                        )
                        mod.atomic_write_json(
                            st_dir / "state.json",
                            {"pools": {"codex": backoff_entry}, "accounts": {acct_k: backoff_entry}},
                        )
                        b_absent = _make_drifting_bundle(None)
                        out_fb = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_absent, 1)):
                            with redirect_stdout(out_fb):
                                rc_fb = mod.main(["run", "--dry-run", "--force", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_fb, 0)
                        self.assertEqual(json.loads(out_fb.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake")

            # 4) format_record_line anti-silent rendering
            line_absent = mod.format_record_line(
                {
                    "ts": "2026-12-16T10:00:00+08:00",
                    "status": "dry_run",
                    "duration_ms": 50,
                    "pools": {
                        "codex": {
                            "remaining_pct": 100.0,
                            "reset_time": "",
                            "reset_time_kind": "absent",
                            "reason": "unactivated_missing_reset",
                            "action": "dry_run_would_wake",
                        }
                    },
                }
            )
            self.assertIn("100.0%@unactivated(absent)", line_absent)
            line_cool = mod.format_record_line(
                {
                    "ts": "2026-12-16T10:30:00+08:00",
                    "status": "ok",
                    "duration_ms": 40,
                    "pools": {
                        "codex": {
                            "remaining_pct": 100.0,
                            "reset_time": "",
                            "reset_time_kind": "zero",
                            "reason": "unverified_probe_cooldown",
                            "action": "none",
                        }
                    },
                }
            )
            self.assertIn("100.0%@-[unverified_probe_cooldown]", line_cool)
            line_used_no_ts = mod.format_record_line(
                {
                    "ts": "2026-12-16T10:45:00+08:00",
                    "status": "ok",
                    "duration_ms": 40,
                    "pools": {
                        "codex": {
                            "remaining_pct": 78.0,
                            "reset_time": "",
                            "reset_time_kind": "absent",
                            "reason": "used_above_0pct",
                            "action": "none",
                        }
                    },
                }
            )
            self.assertIn("codex:78.0%@-", line_used_no_ts)
            self.assertNotIn("unactivated", line_used_no_ts)
            line_active = mod.format_record_line(
                {
                    "ts": "2026-12-16T11:00:00+08:00",
                    "status": "ok",
                    "duration_ms": 40,
                    "pools": {
                        "codex": {
                            "remaining_pct": 85.0,
                            "reset_time": "2026-12-22T05:18:32+08:00",
                            "reason": "used_above_0pct",
                            "action": "none",
                        }
                    },
                }
            )
            self.assertNotIn("[used_above_0pct]", line_active)

    def test_post_wake_blocked_not_locked_malformed_flags_and_ascii_stdio_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            base_ep = 1850000000
            cur_dt = dt.datetime.fromtimestamp(base_ep, tz=dt.timezone.utc)
            locked_ts = base_ep + mod.WEEK_SECONDS + 5

            def ok_send(*args, **kwargs):
                return (
                    {"thread_id": "t-blk", "response": "OK", "duration_seconds": 1.0, "total_tokens": 90},
                    "ephemeral_exec",
                )

            # 1) Post-wake R2 with `ordinaryUsageAllowed=False` and R3 with `usedPercent=100` MUST NOT mark locked!
            b1 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="acct-R2")
            b2 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS + 3, account_id="acct-R2")
            b_after1 = _make_drifting_bundle(locked_ts, account_id="acct-R2")
            b_after2_blocked = _make_drifting_bundle(locked_ts, account_id="acct-R2")
            b_after2_blocked["rate_limits"]["ordinaryUsageAllowed"] = False

            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        err_r2 = io.StringIO()
                        with mock.patch.object(
                            mod,
                            "fetch_quota_with_retries",
                            side_effect=[(b1, 1), (b2, 1), (b_after1, 1), (b_after2_blocked, 1)],
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=ok_send):
                                with redirect_stderr(err_r2):
                                    rc_r2 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_r2, 1)
                        rec_r2 = json.loads(err_r2.getvalue())
                        self.assertEqual(rec_r2["status"], "partial_error")
                        self.assertFalse(rec_r2["pools"]["codex"]["verified_active_after"])
                        self.assertEqual(rec_r2["pools"]["codex"]["reason_after"], "quota_exhausted_or_blocked")

                        # 3-round post-wake where R3 hits usedPercent=100 must also remain unverified
                        b_abs = _make_drifting_bundle(None, account_id="acct-R3")
                        b_r2_ts = _make_drifting_bundle(locked_ts, account_id="acct-R3")
                        b_r3_ex = _make_drifting_bundle(locked_ts, used_pct=100, account_id="acct-R3")
                        err_r3 = io.StringIO()
                        with mock.patch.object(
                            mod,
                            "fetch_quota_with_retries",
                            side_effect=[(b_abs, 1), (b_abs, 1), (b_r2_ts, 1), (b_r3_ex, 1)],
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=ok_send):
                                with redirect_stderr(err_r3):
                                    rc_r3 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_r3, 1)
                        rec_r3 = json.loads(err_r3.getvalue())
                        self.assertFalse(rec_r3["pools"]["codex"]["verified_active_after"])
                        self.assertEqual(rec_r3["pools"]["codex"]["reason_after"], "quota_exhausted_or_blocked")

                        # 2) Malformed boolean flags reject both normal and --force runs
                        bad_bundles = []
                        b_bad_ord = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="acct-M1")
                        b_bad_ord["rate_limits"]["ordinaryUsageAllowed"] = "false"
                        bad_bundles.append(b_bad_ord)

                        b_bad_spend = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="acct-M2")
                        b_bad_spend["rate_limits"]["rateLimits"]["spendControlReached"] = 1
                        bad_bundles.append(b_bad_spend)

                        for bb in bad_bundles:
                            for argv in (["run", "--codex-bin", str(fake_codex)], ["run", "--force", "--codex-bin", str(fake_codex)]):
                                err_b = io.StringIO()
                                with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(bb, 1)):
                                    with mock.patch.object(mod, "send_wakeup_request", side_effect=AssertionError("must not send")):
                                        with redirect_stderr(err_b):
                                            rc_b = mod.main(argv)
                                self.assertEqual(rc_b, 1)

                        # 3) Backoff guard note in `status` (unified 3-streak threshold)
                        exp_entry = {
                            "account_key": "id:exp",
                            "last_probe_epoch": float(base_ep - 100),
                            "probe_epochs": [float(base_ep - 300), float(base_ep - 200), float(base_ep - 100)],
                            "model": "codex-spark",
                            "model_source": "explicit",
                            "verified_active": False,
                            "unverified_streak": 3,
                        }
                        mod.atomic_write_json(st_dir / "state.json", {"pools": {"codex": exp_entry}, "accounts": {"id:exp": exp_entry}})
                        out_exp = io.StringIO()
                        with mock.patch.object(mod.platform, "system", return_value="Linux"):
                            with mock.patch.object(mod.shutil, "which", return_value=None):
                                with redirect_stdout(out_exp):
                                    mod.main(["status"])
                        self.assertIn("Pool guards: codex:unverified_wakeup_backoff", out_exp.getvalue())

                        # 5) Laptop sleep (>2h) between send and post-wakeup recheck keeps consistent send-time epoch
                        st_sleep = d / "state_sleep"
                        sleep_clock = [float(base_ep)]

                        def fake_sleep_time() -> float:
                            return sleep_clock[0]

                        def send_with_2h_sleep(*args, **kwargs):
                            sleep_clock[0] += 7200.0
                            return ok_send(*args, **kwargs)

                        b_s1 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="acct-SLP")
                        b_s2 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS + 3, account_id="acct-SLP")
                        b_s_after = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS + 6, used_pct=2, account_id="acct-SLP")
                        with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_sleep)}):
                            with mock.patch.object(mod.time, "time", side_effect=fake_sleep_time):
                                with mock.patch.object(
                                    mod,
                                    "fetch_quota_with_retries",
                                    side_effect=[(b_s1, 1), (b_s2, 1), (b_s_after, 1)],
                                ):
                                    with mock.patch.object(mod, "send_wakeup_request", side_effect=send_with_2h_sleep):
                                        out_slp = io.StringIO()
                                        with redirect_stdout(out_slp):
                                            rc_slp = mod.main(["run", "--codex-bin", str(fake_codex)])
                            self.assertEqual(rc_slp, 0)
                            loaded_slp = mod.load_state_file(st_sleep / "state.json")
                            self.assertEqual(loaded_slp["pools"]["codex"]["last_probe_epoch"], float(base_ep))
                            self.assertEqual(loaded_slp["pools"]["codex"]["probe_epochs"], [float(base_ep)])

                        # 4) Strict ASCII stdout/stderr streams (with real _configure_safe_stdio) preserve valid JSON
                        #    round-trip for accented Latin (`café`), CJK, and non-BMP emoji (`🚫`) characters.
                        st_ascii = d / "state_ascii"
                        b_unicode = _make_drifting_bundle("无效-café-🚫", account_id="acct-UNI")
                        with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_ascii)}):
                            raw_err = io.BytesIO()
                            ascii_err = io.TextIOWrapper(raw_err, encoding="ascii", errors="strict")
                            with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_unicode, 1)):
                                with redirect_stderr(ascii_err):
                                    rc_uni = mod.main(["run", "--codex-bin", str(fake_codex)])
                            ascii_err.flush()
                            self.assertEqual(rc_uni, 1)
                            parsed_uni = json.loads(raw_err.getvalue().decode("ascii"))
                            self.assertEqual(parsed_uni["status"], "error")
                            self.assertIn("无效-café-🚫", parsed_uni["error"])

                            raw_logs = io.BytesIO()
                            ascii_logs = io.TextIOWrapper(raw_logs, encoding="ascii", errors="strict")
                            with redirect_stdout(ascii_logs):
                                rc_logs = mod.main(["logs", "--json", "-n", "1"])
                            ascii_logs.flush()
                            self.assertEqual(rc_logs, 0)
                            parsed_log = json.loads(raw_logs.getvalue().decode("ascii"))
                            self.assertIn("无效-café-🚫", parsed_log["error"])

                            (st_ascii / "state.json").write_text(json.dumps({"pools": "中文-café-🚫"}), encoding="utf-8")
                            raw_out = io.BytesIO()
                            ascii_out = io.TextIOWrapper(raw_out, encoding="ascii", errors="strict")
                            with mock.patch.object(mod.platform, "system", return_value="Linux"):
                                with mock.patch.object(mod.shutil, "which", return_value=None):
                                    with redirect_stdout(ascii_out):
                                        rc_st_ascii = mod.main(["status"])
                            ascii_out.flush()
                            self.assertEqual(rc_st_ascii, 0)
                            self.assertIn("State warning:", raw_out.getvalue().decode("ascii"))

    def test_cold_review_p1_p2_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)
            base_ep = 1860000000
            cur_dt = dt.datetime.fromtimestamp(base_ep, tz=dt.timezone.utc)

            # P1-1a: Account hits 12/week cap under `id:` -> next tick loses `accountId` (`email:` fallback)
            # MUST still inherit the 12/week cap (both normal and --force), while a DIFFERENT workspace (`acct-B`)
            # with the same email remains independent!
            st_id = d / "st_id"
            b_ws_a = _make_drifting_bundle(None, account_id="acct-A", email="alice@example.com")
            b_email_only = _make_drifting_bundle(None, account_id="", email="alice@example.com")
            b_ws_b = _make_drifting_bundle(None, account_id="acct-B", email="alice@example.com")
            id_key_a = mod.extract_account_identity_key(b_ws_a)
            em_key = mod._extract_email_identity_key(b_ws_a)
            assert id_key_a is not None and em_key is not None
            capped_a = {
                "account_key": id_key_a,
                "email_key": em_key,
                "last_probe_epoch": float(base_ep - 600),
                "probe_epochs": [float(base_ep - (i + 1) * 600) for i in range(mod.MAX_PROBES_PER_WEEK)],
                "verified_active": True,
                "unverified_streak": 0,
            }
            mod.atomic_write_json(st_id / "state.json", {"pools": {"codex": capped_a}, "accounts": {id_key_a: capped_a}})
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_id)}):
                with mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        for argv in (["run", "--codex-bin", str(fake_codex)], ["run", "--force", "--codex-bin", str(fake_codex)]):
                            err_fb = io.StringIO()
                            with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_email_only, 1)):
                                with mock.patch.object(mod, "send_wakeup_request", side_effect=AssertionError("must not send")):
                                    with redirect_stderr(err_fb):
                                        rc_fb = mod.main(argv)
                            self.assertEqual(rc_fb, 1)
                            self.assertEqual(json.loads(err_fb.getvalue())["pools"]["codex"]["reason"], "weekly_wakeup_cap_reached")

                        # Different workspace `acct-B` under same email is NOT blocked by `acct-A`'s cap
                        out_b = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_b, 1)):
                            with redirect_stdout(out_b):
                                rc_b = mod.main(["run", "--dry-run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_b, 0)
                        self.assertEqual(json.loads(out_b.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake")

                        # P1-1b: Diverged pools.codex (capped) + empty accounts[id_key_a] = {} still blocks cleanly!
                        mod.atomic_write_json(st_id / "state.json", {"pools": {"codex": capped_a}, "accounts": {id_key_a: {}}})
                        err_div = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a, 1)):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=AssertionError("must not send")):
                                with redirect_stderr(err_div):
                                    rc_div = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_div, 1)
                        self.assertEqual(json.loads(err_div.getvalue())["pools"]["codex"]["reason"], "weekly_wakeup_cap_reached")

                        # P2-8: Missing BOTH accountId and email fails loud (exit 1) even when usedPercent > 0
                        b_used_no_id = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS - 7200, used_pct=7, account_id="", email="")
                        err_nid = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_used_no_id, 1)):
                            with redirect_stderr(err_nid):
                                rc_nid = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_nid, 1)
                        self.assertEqual(json.loads(err_nid.getvalue())["pools"]["codex"]["reason"], "missing_account_identity")

            # P1-2 & P1-3: 48h-old invalid UTF-8 state.json recovers once AND stamps mtime so immediate 2nd corruption halts
            st_utf = d / "st_utf"
            st_utf.mkdir()
            st_file = st_utf / "state.json"
            st_file.write_bytes(b"\xff\xfe\xfd")
            old_ts = float(base_ep - 48 * 3600)
            os.utime(st_file, (old_ts, old_ts))
            b_ok = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS - 7200, used_pct=5)
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_utf)}):
                out_u1 = io.StringIO()
                with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ok, 1)):
                    with redirect_stdout(out_u1):
                        rc_u1 = mod.main(["run", "--codex-bin", str(fake_codex)])
                self.assertEqual(rc_u1, 0)
                self.assertIn("corrupted UTF-8", json.loads(out_u1.getvalue())["warning"])

                st_file.write_text("{corrupt again", encoding="utf-8")
                err_u2 = io.StringIO()
                with mock.patch.object(mod, "fetch_quota_with_retries") as mock_u2:
                    with redirect_stderr(err_u2):
                        rc_u2 = mod.main(["run", "--codex-bin", str(fake_codex)])
                self.assertEqual(rc_u2, 1)
                mock_u2.assert_not_called()
                self.assertIn("corrupted repeatedly", json.loads(err_u2.getvalue())["error"])

            # P2-6: dirty string `unverified_streak: "bad"` in state.json heals cleanly on confirmed active quota
            st_dirty = d / "st_dirty"
            ak_ok = mod.extract_account_identity_key(b_ok)
            assert ak_ok is not None
            dirty_entry = {
                "account_key": ak_ok,
                "last_probe_epoch": float(base_ep - 600),
                "verified_active": True,
                "unverified_streak": "bad",
            }
            mod.atomic_write_json(st_dirty / "state.json", {"pools": {"codex": dirty_entry}, "accounts": {ak_ok: dirty_entry}})
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dirty)}):
                with mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        out_d = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ok, 1)):
                            with redirect_stdout(out_d):
                                rc_d = mod.main(["run", "--codex-bin", str(fake_codex)])
            self.assertEqual(rc_d, 0)
            self.assertEqual(mod.load_state_file(st_dirty / "state.json")["pools"]["codex"]["unverified_streak"], 0)

            # 1) Full `id:` entry (with workspace_key + email_key) at 12 probes blocks BOTH email-only
            #    fallback (shared email_key) AND workspace-only fallback (shared workspace_key)!
            st_r2 = d / "st_r2"
            ws_key_a = mod._extract_workspace_identity_key(b_ws_a)
            assert ws_key_a is not None
            b_ws_a_no_email = _make_drifting_bundle(None, account_id="acct-A", email="")
            new_with_wk = dict(capped_a, workspace_key=ws_key_a, email_key=em_key)
            mod.atomic_write_json(st_r2 / "state.json", {"pools": {"codex": new_with_wk}, "accounts": {id_key_a: new_with_wk}})
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_r2)}):
                with mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        for bundle_case in (b_email_only, b_ws_a_no_email):
                            err_lg = io.StringIO()
                            with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(bundle_case, 1)):
                                with mock.patch.object(mod, "send_wakeup_request", side_effect=AssertionError("must not send")):
                                    with redirect_stderr(err_lg):
                                        rc_lg = mod.main(["run", "--codex-bin", str(fake_codex)])
                            self.assertEqual(rc_lg, 1)
                            self.assertEqual(json.loads(err_lg.getvalue())["pools"]["codex"]["reason"], "weekly_wakeup_cap_reached")

            # 2) Workspace A (11 probes) -> email-only fallback sends 1 -> Workspace A hits 12 cap,
            #    while Workspace B (same email, 0 probes) is NOT polluted!
            st_iso = d / "st_iso"
            ws_a_11 = {
                "account_key": id_key_a,
                "workspace_key": ws_key_a,
                "email_key": em_key,
                "last_probe_epoch": float(base_ep - 600),
                "probe_epochs": [float(base_ep - (i + 1) * 600) for i in range(11)],
                "verified_active": True,
                "unverified_streak": 0,
            }
            mod.atomic_write_json(st_iso / "state.json", {"pools": {"codex": ws_a_11}, "accounts": {id_key_a: ws_a_11}})
            ok_probe = ({"thread_id": "t-iso", "response": "OK", "duration_seconds": 1.0, "total_tokens": 80}, "ephemeral_exec")
            b_email_used = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS - 10, used_pct=2, account_id="", email="alice@example.com")
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_iso)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        with mock.patch.object(mod, "fetch_quota_with_retries", side_effect=[(b_email_only, 1), (b_email_used, 1)]):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stdout(io.StringIO()):
                                    rc_e1 = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_e1, 0)
                        # email fallback saved ONLY its own 1 probe epoch (not workspace A's 11!)
                        saved_iso = mod.load_state_file(st_iso / "state.json")
                        self.assertEqual(len(saved_iso["accounts"][em_key]["probe_epochs"]), 1)

                        # Workspace B (same email) is NOT blocked by workspace A's 11 probes
                        out_wb = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_b, 1)):
                            with redirect_stdout(out_wb):
                                rc_wb = mod.main(["run", "--dry-run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_wb, 0)
                        self.assertEqual(json.loads(out_wb.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake")

                        # Workspace A IS now at 11 + 1 = 12 -> blocked!
                        # Alternating missing email on Workspace A (`acct-A`, email="") MUST ALSO see 11 + 1 = 12!
                        # And `status` MUST report `Pool guards: codex:weekly_wakeup_cap_reached` consistently!
                        for bundle_chk, argv_chk in (
                            (b_ws_a, ["run", "--codex-bin", str(fake_codex)]),
                            (b_ws_a_no_email, ["run", "--codex-bin", str(fake_codex)]),
                            (b_ws_a_no_email, ["run", "--force", "--codex-bin", str(fake_codex)]),
                        ):
                            err_wa = io.StringIO()
                            with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(bundle_chk, 1)):
                                with mock.patch.object(mod, "send_wakeup_request", side_effect=AssertionError("must not send")):
                                    with redirect_stderr(err_wa):
                                        rc_wa = mod.main(argv_chk)
                            self.assertEqual(rc_wa, 1)
                            self.assertEqual(json.loads(err_wa.getvalue())["pools"]["codex"]["reason"], "weekly_wakeup_cap_reached")

                        out_st_iso = io.StringIO()
                        with mock.patch.object(mod.platform, "system", return_value="Linux"):
                            with mock.patch.object(mod.shutil, "which", return_value=None):
                                with redirect_stdout(out_st_iso):
                                    mod.main(["status"])
                        self.assertIn("Pool guards: codex:weekly_wakeup_cap_reached", out_st_iso.getvalue())

            # 3) Confirmed recovery under email fallback (both read-only natural recovery AND probed recovery)
            #    permanently clears older workspace streak=3 so neither next tick NOR a subsequent single failure
            #    resurrects 24h backoff!
            st_ghost = d / "st_ghost"
            old_streak3 = {
                "account_key": id_key_a,
                "workspace_key": ws_key_a,
                "email_key": em_key,
                "last_probe_epoch": float(base_ep - 90000),
                "probe_epochs": [float(base_ep - 97200), float(base_ep - 93600), float(base_ep - 90000)],
                "verified_active": False,
                "unverified_streak": 3,
            }
            # 3a) Read-only natural recovery under email fallback clears old workspace streak=3
            mod.atomic_write_json(st_ghost / "state.json", {"pools": {"codex": old_streak3}, "accounts": {id_key_a: old_streak3}})
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_ghost)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_email_used, 1)):
                            with redirect_stdout(io.StringIO()):
                                self.assertEqual(mod.main(["run", "--codex-bin", str(fake_codex)]), 0)
                        out_nr2 = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a, 1)):
                            with redirect_stdout(out_nr2):
                                self.assertEqual(mod.main(["run", "--dry-run", "--codex-bin", str(fake_codex)]), 0)
                        self.assertEqual(json.loads(out_nr2.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake")

            # 3b) Probed recovery under email fallback, followed later by 1 failed probe -> 2h cooldown (NOT 24h backoff!)
            mod.atomic_write_json(st_ghost / "state.json", {"pools": {"codex": old_streak3}, "accounts": {id_key_a: old_streak3}})
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_ghost)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        with mock.patch.object(mod, "fetch_quota_with_retries", side_effect=[(b_email_only, 1), (b_email_used, 1)]):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stdout(io.StringIO()):
                                    self.assertEqual(mod.main(["run", "--codex-bin", str(fake_codex)]), 0)
                        # Later 1 failed probe under email fallback -> streak becomes 1 (2h cooldown, NOT 24h backoff)
                        with mock.patch.object(
                            mod,
                            "fetch_quota_with_retries",
                            side_effect=[(b_email_only, 1), (b_email_only, 1), (b_email_only, 1), (b_email_only, 1)],
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stderr(io.StringIO()):
                                    self.assertEqual(mod.main(["run", "--codex-bin", str(fake_codex)]), 1)
                        out_cool = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a, 1)):
                            with redirect_stdout(out_cool):
                                self.assertEqual(mod.main(["run", "--codex-bin", str(fake_codex)]), 0)
                        self.assertEqual(json.loads(out_cool.getvalue())["pools"]["codex"]["reason"], "unverified_probe_cooldown")

            # 4) Missing BOTH accountId and email during 2nd drift sample fails loud (exit 1), NOT silent ok
            st_dr = d / "st_dr"
            b_d1 = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS, account_id="acct-A", email="alice@example.com")
            b_d2_noid = _make_drifting_bundle(base_ep + mod.WEEK_SECONDS + 3, account_id="", email="")
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dr)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        err_dr = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", side_effect=[(b_d1, 1), (b_d2_noid, 1)]):
                            with redirect_stderr(err_dr):
                                rc_dr = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_dr, 1)
                        self.assertEqual(json.loads(err_dr.getvalue())["pools"]["codex"]["reason"], "missing_account_identity")

            # Explicit-link cross-bucket regressions:
            # 1) Linked `id:` (11 probes, with workspace_key + email_key) + `email:` fallback (1 probe)
            #    -> workspace-only (`acct-A`, email="") infers email_key, sees 11 + 1 = 12, and blocks normal & --force!
            st_r4 = d / "st_r4"
            leg_11 = {
                "account_key": id_key_a,
                "workspace_key": ws_key_a,
                "email_key": em_key,
                "last_probe_epoch": float(base_ep - 1200),
                "probe_epochs": [float(base_ep - (i + 2) * 600) for i in range(11)],
                "verified_active": True,
                "unverified_streak": 0,
            }
            fb_1 = {
                "account_key": em_key,
                "email_key": em_key,
                "last_probe_epoch": float(base_ep - 600),
                "probe_epochs": [float(base_ep - 600)],
                "verified_active": True,
                "unverified_streak": 0,
            }
            mod.atomic_write_json(
                st_r4 / "state.json",
                {"pools": {"codex": fb_1}, "accounts": {id_key_a: leg_11, em_key: fb_1}},
            )
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_r4)}):
                with mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        for argv_r4 in (["run", "--codex-bin", str(fake_codex)], ["run", "--force", "--codex-bin", str(fake_codex)]):
                            err_r4 = io.StringIO()
                            with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a_no_email, 1)):
                                with mock.patch.object(mod, "send_wakeup_request", side_effect=AssertionError("must not send")):
                                    with redirect_stderr(err_r4):
                                        rc_r4 = mod.main(argv_r4)
                            self.assertEqual(rc_r4, 1)
                            self.assertEqual(json.loads(err_r4.getvalue())["pools"]["codex"]["reason"], "weekly_wakeup_cap_reached")

            # 2) Workspace-only recovery (`acct-A`, email="") clears inferred `email:` streak=3 via shared helper;
            #    while `--force` CodexPreSendError rollback does NOT clear `email:` streak=3!
            st_rb = d / "st_rb"
            ws_a_clean = {
                "account_key": id_key_a,
                "workspace_key": ws_key_a,
                "email_key": em_key,
                "last_probe_epoch": float(base_ep - 100000),
                "probe_epochs": [float(base_ep - 100000)],
                "verified_active": True,
                "unverified_streak": 0,
            }
            fb_streak3 = {
                "account_key": em_key,
                "email_key": em_key,
                "last_probe_epoch": float(base_ep - 600),
                "probe_epochs": [float(base_ep - 1800), float(base_ep - 1200), float(base_ep - 600)],
                "verified_active": False,
                "unverified_streak": 3,
            }
            mod.atomic_write_json(
                st_rb / "state.json",
                {"pools": {"codex": fb_streak3}, "accounts": {id_key_a: ws_a_clean, em_key: fb_streak3}},
            )
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_rb)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        # 2a) --force hits CodexPreSendError -> rollback MUST preserve fb_streak3 == 3!
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a, 1)):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=mod.CodexPreSendError("bad arg")):
                                with redirect_stderr(io.StringIO()):
                                    self.assertEqual(mod.main(["run", "--force", "--codex-bin", str(fake_codex)]), 1)
                        self.assertEqual(
                            mod.load_state_file(st_rb / "state.json")["accounts"][em_key]["unverified_streak"], 3
                        )
                        err_still_bo = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a, 1)):
                            with redirect_stderr(err_still_bo):
                                self.assertEqual(mod.main(["run", "--codex-bin", str(fake_codex)]), 1)
                        self.assertEqual(json.loads(err_still_bo.getvalue())["pools"]["codex"]["reason"], "unverified_wakeup_backoff")

                        # 2b) Workspace-only read-only confirmed recovery (`acct-A`, email="") clears inferred fb_streak3!
                        b_ws_a_no_email_used = _make_drifting_bundle(
                            base_ep + mod.WEEK_SECONDS - 7200, used_pct=4, account_id="acct-A", email=""
                        )
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a_no_email_used, 1)):
                            with redirect_stdout(io.StringIO()):
                                self.assertEqual(mod.main(["run", "--codex-bin", str(fake_codex)]), 0)
                        self.assertEqual(
                            mod.load_state_file(st_rb / "state.json")["accounts"][em_key]["unverified_streak"], 0
                        )
                        out_after_clr = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a_no_email, 1)):
                            with redirect_stdout(out_after_clr):
                                self.assertEqual(mod.main(["run", "--dry-run", "--codex-bin", str(fake_codex)]), 0)
                        self.assertEqual(json.loads(out_after_clr.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake")

            # Explicit-link isolation regressions (no fuzzy cross-user guessing):
            # 1) Unlinked `email:` record (no prior workspace link) stays isolated from a brand-new
            #    workspace-only (`acct-A`, email="") bucket — does not cross-contaminate unrelated users.
            st_r5_iso = d / "st_r5_iso"
            b_bob_email = _make_drifting_bundle(None, account_id="", email="bob@example.com")
            bob_em_key = mod._extract_email_identity_key(b_bob_email)
            assert bob_em_key is not None
            bob_streak3 = {
                "account_key": bob_em_key,
                "email_key": bob_em_key,
                "last_probe_epoch": float(base_ep - 600),
                "probe_epochs": [float(base_ep - 1800), float(base_ep - 1200), float(base_ep - 600)],
                "verified_active": False,
                "unverified_streak": 3,
            }
            mod.atomic_write_json(st_r5_iso / "state.json", {"pools": {"codex": bob_streak3}, "accounts": {bob_em_key: bob_streak3}})
            b_ws_a_no_email_used = _make_drifting_bundle(
                base_ep + mod.WEEK_SECONDS - 7200, used_pct=4, account_id="acct-A", email=""
            )
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_r5_iso)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a_no_email_used, 1)):
                            with redirect_stdout(io.StringIO()):
                                self.assertEqual(mod.main(["run", "--codex-bin", str(fake_codex)]), 0)
            self.assertEqual(mod.load_state_file(st_r5_iso / "state.json")["accounts"][bob_em_key]["unverified_streak"], 3)

            # 2) Alice (11 probes) + Bob (`email:bob`, 1 failure): Alice's workspace-only recovery does not
            #    inherit Bob's epoch or inflate Alice's probe count to 12.
            st_r6_p21 = d / "st_r6_p21"
            alice_11 = {
                "account_key": id_key_a,
                "workspace_key": ws_key_a,
                "email_key": em_key,
                "last_probe_epoch": float(base_ep - 1200),
                "probe_epochs": [float(base_ep - (i + 2) * 600) for i in range(mod.MAX_PROBES_PER_WEEK - 1)],
                "verified_active": True,
                "unverified_streak": 0,
            }
            bob_fail_1 = {
                "account_key": bob_em_key,
                "email_key": bob_em_key,
                "last_probe_epoch": float(base_ep - 300),
                "probe_epochs": [float(base_ep - 300)],
                "verified_active": False,
                "unverified_streak": 1,
            }
            mod.atomic_write_json(
                st_r6_p21 / "state.json",
                {"pools": {"codex": bob_fail_1}, "accounts": {id_key_a: alice_11, bob_em_key: bob_fail_1}},
            )
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_r6_p21)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a_no_email_used, 1)):
                            with redirect_stdout(io.StringIO()):
                                self.assertEqual(mod.main(["run", "--codex-bin", str(fake_codex)]), 0)
                        out_alice_12 = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_ws_a, 1)):
                            with redirect_stdout(out_alice_12):
                                self.assertEqual(mod.main(["run", "--dry-run", "--codex-bin", str(fake_codex)]), 0)
                        self.assertEqual(
                            json.loads(out_alice_12.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake"
                        )

            # 3) Bob `email:bob` has streak=3; unrelated workspace-only `(acct-A, email="")` succeeds
            #    via `--force` at a newer timestamp; 30 minutes later Bob's normal auto-run stays blocked!
            st_r6_p22 = d / "st_r6_p22"
            mod.atomic_write_json(
                st_r6_p22 / "state.json",
                {"pools": {"codex": bob_streak3}, "accounts": {bob_em_key: bob_streak3}},
            )
            b_ws_a_no_email_locked = _make_drifting_bundle(
                base_ep + mod.WEEK_SECONDS - 10, used_pct=1, account_id="acct-A", email=""
            )
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_r6_p22)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        with mock.patch.object(
                            mod,
                            "fetch_quota_with_retries",
                            side_effect=[(b_ws_a_no_email, 1), (b_ws_a_no_email_locked, 1)],
                        ):
                            with mock.patch.object(
                                mod,
                                "send_wakeup_request",
                                return_value=({"thread_id": "t-force", "response": "OK", "duration_seconds": 0.5}, "ephemeral_exec"),
                            ):
                                with redirect_stdout(io.StringIO()):
                                    self.assertEqual(mod.main(["run", "--force", "--codex-bin", str(fake_codex)]), 0)
                t_bob_later = base_ep + 1800
                cur_dt_later = dt.datetime.fromtimestamp(t_bob_later, tz=dt.timezone.utc)
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(t_bob_later)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt_later
                        err_bob_bo = io.StringIO()
                        with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_bob_email, 1)):
                            with mock.patch.object(mod, "send_wakeup_request", side_effect=AssertionError("Bob must stay in backoff")):
                                with redirect_stderr(err_bob_bo):
                                    rc_bob_bo = mod.main(["run", "--codex-bin", str(fake_codex)])
                        self.assertEqual(rc_bob_bo, 1)
                        self.assertEqual(json.loads(err_bob_bo.getvalue())["pools"]["codex"]["reason"], "unverified_wakeup_backoff")

            # 4) Bob's expired streak=3 (>24h ago) does not fuse with an unrelated workspace's 3h-old
            #    single failure into a 24h backoff!
            st_r7_exp = d / "st_r7_exp"
            bob_expired_3 = {
                "account_key": bob_em_key,
                "email_key": bob_em_key,
                "last_probe_epoch": float(base_ep - 55 * 3600),
                "probe_epochs": [float(base_ep - 56 * 3600), float(base_ep - 55.5 * 3600), float(base_ep - 55 * 3600)],
                "verified_active": False,
                "unverified_streak": 3,
            }
            ws_a_fail_3h = {
                "account_key": mod.extract_account_identity_key(b_ws_a_no_email),
                "workspace_key": ws_key_a,
                "last_probe_epoch": float(base_ep - 3 * 3600),
                "probe_epochs": [float(base_ep - 3 * 3600)],
                "verified_active": False,
                "unverified_streak": 1,
            }
            mod.atomic_write_json(
                st_r7_exp / "state.json",
                {"pools": {"codex": ws_a_fail_3h}, "accounts": {bob_em_key: bob_expired_3, ws_a_fail_3h["account_key"]: ws_a_fail_3h}},
            )
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_r7_exp)}):
                with mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        for bundle_probe in (b_bob_email, b_ws_a_no_email):
                            out_ok = io.StringIO()
                            with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(bundle_probe, 1)):
                                with redirect_stdout(out_ok):
                                    self.assertEqual(mod.main(["run", "--dry-run", "--codex-bin", str(fake_codex)]), 0)
                            self.assertEqual(
                                json.loads(out_ok.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake"
                            )

    def test_pre_launch_tempdir_failure_rolls_back_budget_without_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            fake_codex = d / "codex"
            fake_codex.write_text("#!/bin/sh\necho 'codex-cli 0.170.0'\n", encoding="utf-8")
            fake_codex.chmod(0o755)

            base_ep = 1850000000
            cur_dt = dt.datetime.fromtimestamp(base_ep, tz=dt.timezone.utc)
            b_unact = _make_drifting_bundle(None, account_id="acct-T", email="t@example.com")
            with mock.patch.dict(os.environ, {"CODEX_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        with mock.patch.object(mod, "ensure_min_codex_version", return_value="0.170.0"):
                            with mock.patch.object(mod, "fetch_quota_with_retries", return_value=(b_unact, 1)):
                                with mock.patch.object(
                                    mod.tempfile, "TemporaryDirectory", side_effect=OSError("no tmp space")
                                ):
                                    with mock.patch.object(
                                        mod.subprocess, "Popen", side_effect=AssertionError("must not spawn codex")
                                    ):
                                        err1 = io.StringIO()
                                        with redirect_stderr(err1):
                                            rc1 = mod.main(["run", "--codex-bin", str(fake_codex)])
                                self.assertEqual(rc1, 1)
                                rec1 = json.loads(err1.getvalue())
                                self.assertIs(rec1["pools"]["codex"]["probe"]["ok"], False)
                                self.assertIn("temp dir", rec1["pools"]["codex"]["probe"]["error"])
                                out2 = io.StringIO()
                                with redirect_stdout(out2):
                                    rc2 = mod.main(["run", "--dry-run", "--codex-bin", str(fake_codex)])
                                self.assertEqual(rc2, 0)
                                self.assertEqual(json.loads(out2.getvalue())["pools"]["codex"]["action"], "dry_run_would_wake")


if __name__ == "__main__":
    unittest.main()
