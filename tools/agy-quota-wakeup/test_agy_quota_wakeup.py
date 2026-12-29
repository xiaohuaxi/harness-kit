#!/usr/bin/env python3
"""Unit tests for agy-quota-wakeup."""

from __future__ import annotations

import datetime as dt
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

SCRIPT_PATH = Path(__file__).resolve().parent / "agy-quota-wakeup"
loader = importlib.machinery.SourceFileLoader("agy_quota_wakeup", str(SCRIPT_PATH))
spec = importlib.util.spec_from_loader("agy_quota_wakeup", loader)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


SAMPLE_USAGE = {
    "conversation_id": "",
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "description": "You have used some of your weekly limit, it will fully refresh in 6 days, 22 hours.",
                            "window": "weekly",
                            "remaining_fraction": 0.9855,
                            "reset_time": "2026-11-25T02:02:41Z",
                        },
                        {
                            "id": "gemini-5h",
                            "window": "5h",
                            "remaining_fraction": 0.95,
                            "reset_time": "2026-11-18T07:02:41Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 1,
                            "reset_time": "2026-11-25T03:31:51Z",
                        },
                        {
                            "id": "3p-5h",
                            "window": "5h",
                            "remaining_fraction": 1,
                            "reset_time": "2026-11-18T08:31:51Z",
                        },
                    ],
                },
            ]
        },
    },
}

SAMPLE_MODELS_STDOUT = """\
gemini-4-neon-high\tGemini 4 Neon (High)
gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)
gemini-4-neon-medium\tGemini 4 Neon (Medium)
gemini-4-neon-low\tGemini 4 Neon (Low)
gemini-4-carbon-medium\tGemini 4 Carbon (Medium)
gemini-4-carbon-high\tGemini 4 Carbon (High)
gemini-4-carbon-low\tGemini 4 Carbon (Low)
gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)
gemini-4-hydrogen-xhigh\tGemini 4 Hydrogen (XHigh)
gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)
gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)
gemini-pro-orchestrator-neon\tOrchestrator (Neon)
gemini-pro-orchestrator\tOrchestrator (Carbon)
gemini-pro-orchestrator-argon\tOrchestrator (Argon)
claude-opus-5-5-low\tClaude Opus 5.5 (Low)
claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)
claude-opus-5-5-high\tClaude Opus 5.5 (High)
claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)
claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)
claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)
"""


class AgyQuotaWakeupTests(unittest.TestCase):
    def test_parse_iso_utc_python310_fractional_compat(self) -> None:
        t_nano = mod.parse_iso_utc("2026-11-25T02:02:41.123456789Z")
        self.assertIsNotNone(t_nano)
        assert t_nano is not None
        self.assertEqual(t_nano.microsecond, 123456)

        t_short = mod.parse_iso_utc("2026-11-25T10:02:41.5+0800")
        self.assertIsNotNone(t_short)
        assert t_short is not None
        self.assertEqual(t_short.hour, 2)
        self.assertEqual(t_short.microsecond, 500000)

    def test_extract_weekly_buckets_and_activity(self) -> None:
        now_utc = dt.datetime(2026, 11, 18, 3, 31, 51, tzinfo=dt.timezone.utc)
        weekly = mod.extract_weekly_buckets(SAMPLE_USAGE)
        self.assertEqual([w["pool"] for w in weekly], ["gemini", "3p"])

        g_active, g_reason, _ = mod.evaluate_bucket_activity(weekly[0]["raw"], now_utc)
        self.assertTrue(g_active)
        self.assertEqual(g_reason, "remaining_below_100pct")

        c_active, c_reason, _ = mod.evaluate_bucket_activity(weekly[1]["raw"], now_utc)
        self.assertFalse(c_active)
        self.assertEqual(c_reason, "unactivated_100pct")

    def test_reset_timer_already_counting_down_even_if_fraction_rounds_to_1(self) -> None:
        now_utc = dt.datetime(2026, 11, 18, 5, 0, 0, tzinfo=dt.timezone.utc)
        # 7d - 2h (< 7d - 1h grace) => clearly counting down
        bucket = {
            "id": "gemini-weekly",
            "window": "weekly",
            "remaining_fraction": 1,
            "reset_time": "2026-11-25T03:00:00Z",
        }
        active, reason, _ = mod.evaluate_bucket_activity(bucket, now_utc)
        self.assertTrue(active)
        self.assertEqual(reason, "reset_timer_counting_down")

        # 7d - 20m (within 1h grace window for local clock skew) => enters drift check
        skew_bucket = {
            "id": "gemini-weekly",
            "window": "weekly",
            "remaining_fraction": 1,
            "reset_time": "2026-11-25T04:40:00Z",
        }
        active_s, reason_s, _ = mod.evaluate_bucket_activity(skew_bucket, now_utc)
        self.assertFalse(active_s)
        self.assertEqual(reason_s, "unactivated_100pct")

    def test_pinned_reset_time_within_5m_vs_fresh_bonus_reset(self) -> None:
        activated_utc = dt.datetime(2026, 11, 18, 4, 0, 0, tzinfo=dt.timezone.utc)
        last_state = {
            "last_probe_epoch": activated_utc.timestamp(),
            "locked_reset_time": "2026-11-25T04:00:00Z",
            "verified_active": True,
        }
        two_min_later = activated_utc + dt.timedelta(minutes=2)
        pinned_bucket = {
            "id": "gemini-weekly",
            "window": "weekly",
            "remaining_fraction": 1,
            "reset_time": "2026-11-25T04:00:00Z",
        }
        active, reason, _ = mod.evaluate_bucket_activity(pinned_bucket, two_min_later, last_state)
        self.assertTrue(active)
        self.assertEqual(reason, "pinned_reset_time_just_activated")

        three_min_later = activated_utc + dt.timedelta(minutes=3)
        bonus_reset_bucket = {
            "id": "gemini-weekly",
            "window": "weekly",
            "remaining_fraction": 1,
            "reset_time": "2026-11-25T04:03:00Z",
        }
        active2, reason2, _ = mod.evaluate_bucket_activity(bonus_reset_bucket, three_min_later, last_state)
        self.assertFalse(active2)
        self.assertEqual(reason2, "unactivated_100pct")

    def test_unverified_cooldown_prevents_hourly_spin(self) -> None:
        t0 = dt.datetime(2026, 11, 18, 4, 0, 0, tzinfo=dt.timezone.utc)
        last_state = {
            "last_probe_epoch": t0.timestamp(),
            "locked_reset_time": "2026-11-25T04:00:00Z",
            "verified_active": False,
        }
        one_hour_later = t0 + dt.timedelta(hours=1)
        drifting_bucket = {
            "id": "3p-weekly",
            "window": "weekly",
            "remaining_fraction": 1,
            "reset_time": "2026-11-25T05:00:00Z",
        }
        active, reason, _ = mod.evaluate_bucket_activity(drifting_bucket, one_hour_later, last_state)
        self.assertTrue(active)
        self.assertEqual(reason, "unverified_probe_cooldown")

    def test_chat_only_wakeup_agent_and_flags(self) -> None:
        models = mod.parse_models_output(SAMPLE_MODELS_STDOUT)
        self.assertEqual(mod.pick_wakeup_model("gemini", models), "gemini-4-hydrogen-low")
        self.assertEqual(mod.pick_wakeup_model("3p", models), "claude-sonnet-5-5-low")

        future_models = mod.parse_models_output(
            SAMPLE_MODELS_STDOUT
            + "gemini-4.1-hydrogen-low\tGemini 4.1 Hydrogen (Low)\n"
            + "gemini-4.2-hydrogen-low\tGemini 4.2 Hydrogen (Low)\n"
            + "claude-sonnet-6-low\tClaude Sonnet 6 (Low)\n"
            + "claude-sonnet-6-1-low\tClaude Sonnet 6.1 (Low)\n"
        )
        self.assertEqual(mod.pick_wakeup_model("gemini", future_models), "gemini-4.2-hydrogen-low")
        self.assertEqual(mod.pick_wakeup_model("3p", future_models), "claude-sonnet-6-1-low")

        cmd = mod.build_wakeup_command("/usr/local/bin/agy", "claude-sonnet-5-5-low")
        self.assertIn("--agent", cmd)
        self.assertIn("quota-wakeup", cmd)
        self.assertIn("--effort", cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertNotIn("--sandbox", cmd)

        cmd_med = mod.build_wakeup_command("/usr/local/bin/agy", "claude-sonnet-5-5-medium")
        self.assertNotIn("--effort", cmd_med)
        cmd_high = mod.build_wakeup_command("/usr/local/bin/agy", "gemini-4-neon-high")
        self.assertNotIn("--effort", cmd_high)
        cmd_no_suffix = mod.build_wakeup_command("/usr/local/bin/agy", "gemini-5-nova")
        self.assertNotIn("--effort", cmd_no_suffix)
        cmd_3p_no_suffix = mod.build_wakeup_command("/usr/local/bin/agy", "deepseek-r2")
        self.assertNotIn("--effort", cmd_3p_no_suffix)

        with tempfile.TemporaryDirectory() as td:
            agent_file = mod.write_chat_only_agent(Path(td))
            text = agent_file.read_text(encoding="utf-8")
            self.assertIn("tools: []", text)
            self.assertIn("inheritCustomizations: false", text)
            self.assertIn("excludeDefaultComponents: true", text)

        fb_cmd = mod.build_fallback_wakeup_command("/usr/local/bin/agy", "claude-sonnet-5-5-low")
        self.assertNotIn("--agent", fb_cmd)
        self.assertNotIn("--dangerously-skip-permissions", fb_cmd)
        self.assertNotIn("--sandbox", fb_cmd)

    def test_pick_wakeup_model_gemini_priority_fallback_and_override(self) -> None:
        # 1) Explicit fallback order when hydrogen is absent: neon > carbon > unknown (even if unknown sorts alphabetically earlier)
        no_hydrogen = [
            ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
            ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
            ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
            ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
            ("gemini-pro-orchestrator-hydrogen", "Orchestrator (Hydrogen)"),
        ]
        self.assertEqual(mod.pick_wakeup_model("gemini", no_hydrogen), "gemini-4-neon-low")

        # 1b) Only neon left (including without -low suffix)
        only_neon_no_low = [
            ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
            ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
            ("gemini-pro-orchestrator-hydrogen", "Orchestrator (Hydrogen)"),
        ]
        self.assertEqual(mod.pick_wakeup_model("gemini", only_neon_no_low), "gemini-4-neon-medium")

        # 2) When hydrogen and neon are absent: carbon > unknown
        no_hydrogen_no_neon = [
            ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
            ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
            ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
            ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
        ]
        self.assertEqual(mod.pick_wakeup_model("gemini", no_hydrogen_no_neon), "gemini-4-carbon-low")

        # 2b) Only carbon left without -low suffix
        only_carbon_high = [
            ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
            ("gemini-4-carbon-xhigh", "Gemini 4 Carbon (XHigh)"),
        ]
        self.assertEqual(mod.pick_wakeup_model("gemini", only_carbon_high), "gemini-4-carbon-high")

        # 3) Unknown Gemini families fallback: lowest effort, then newest version (works with or without -low / effort suffix)
        unknown_only = [
            ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
            ("gemini-5-argon-medium", "Gemini 5 Argon (Medium)"),
            ("gemini-5-argon-low", "Gemini 5 Argon (Low)"),
            ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)"),
        ]
        self.assertEqual(mod.pick_wakeup_model("gemini", unknown_only), "gemini-5-argon-low")

        unknown_no_low = [
            ("gemini-5-nova-high", "Gemini 5 Nova (High)"),
            ("gemini-5-nova-medium", "Gemini 5 Nova (Medium)"),
        ]
        self.assertEqual(mod.pick_wakeup_model("gemini", unknown_no_low), "gemini-5-nova-medium")

        unknown_suffixless = [
            ("gemini-5-nova", "Gemini 5 Nova"),
        ]
        self.assertEqual(mod.pick_wakeup_model("gemini", unknown_suffixless), "gemini-5-nova")
        self.assertEqual(
            mod.pick_wakeup_model(
                "gemini",
                [
                    ("gemini-5-nova-medium", "Gemini 5 Nova (Medium)"),
                    ("gemini-5-nova", "Gemini 5 Nova"),
                ],
            ),
            "gemini-5-nova",
        )

        # 4) Token-boundary matching avoids substring false positives
        substring_trap = [
            ("gemini-4-dehydrogen-low", "Gemini 4 Dehydrogen (Low)"),
            ("gemini-4-hydrogenx-low", "Gemini 4 HydrogenX (Low)"),
            ("gemini-4-neonx-low", "Gemini 4 NeonX (Low)"),
            ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
        ]
        self.assertEqual(mod.pick_wakeup_model("gemini", substring_trap), "gemini-4-carbon-low")

        # 5) Orchestrator models are always excluded even if they carry a preferred family token
        orchestrator_trap = [
            ("gemini-pro-orchestrator-hydrogen", "Orchestrator (Hydrogen)"),
            ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
            ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
        ]
        self.assertEqual(mod.pick_wakeup_model("gemini", orchestrator_trap), "gemini-4-neon-high")
        with self.assertRaises(RuntimeError):
            mod.pick_wakeup_model("gemini", [("gemini-pro-orchestrator-hydrogen", "Orchestrator (Hydrogen)")])

        # 6) 3p pool fallback order (sonnet > haiku > gpt > opus > other non-gemini), resilient to missing -low / effort suffix
        self.assertEqual(
            mod.pick_wakeup_model(
                "3p",
                [
                    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
                    ("claude-haiku-5-low", "Claude Haiku 5 (Low)"),
                ],
            ),
            "claude-haiku-5-low",
        )
        self.assertEqual(
            mod.pick_wakeup_model(
                "3p",
                [
                    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
                    ("gpt-5-mini-low", "GPT 5 Mini (Low)"),
                ],
            ),
            "gpt-5-mini-low",
        )
        # Only opus left (and no -low variant)
        self.assertEqual(
            mod.pick_wakeup_model(
                "3p",
                [
                    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
                    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
                    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
                ],
            ),
            "claude-opus-5-5-medium",
        )
        # All known 3p families absent -> falls back to arbitrary unknown 3p model (with or without effort suffix)
        self.assertEqual(
            mod.pick_wakeup_model(
                "3p",
                [
                    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
                    ("deepseek-r2-high", "DeepSeek R2 (High)"),
                ],
            ),
            "deepseek-r2-high",
        )
        self.assertEqual(
            mod.pick_wakeup_model(
                "3p",
                [
                    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
                    ("kimi-k3", "Kimi K3"),
                ],
            ),
            "kimi-k3",
        )

        # 7) --gemini-model manual override bypasses automatic model selection
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            st_dir = d / "state"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.22'\n", encoding="utf-8")
            fake_agy.chmod(0o755)
            active_usage = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 0.9,
                                        "reset_time": "2026-12-01T00:00:00Z",
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            out_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(active_usage, 1)):
                    with mock.patch.object(mod, "fetch_available_models") as mock_models:
                        with redirect_stdout(out_buf):
                            rc = mod.main(
                                [
                                    "run",
                                    "--dry-run",
                                    "--force",
                                    "--pools",
                                    "gemini",
                                    "--gemini-model",
                                    "gemini-4-neon-low",
                                    "--agy-bin",
                                    str(fake_agy),
                                ]
                            )
            self.assertEqual(rc, 0)
            mock_models.assert_not_called()
            rec = json.loads(out_buf.getvalue().strip())
            self.assertEqual(rec["pools"]["gemini"]["action"], "dry_run_would_wake")
            self.assertEqual(rec["pools"]["gemini"]["selected_model"], "gemini-4-neon-low")

    def test_send_wakeup_request_primary_and_fallback(self) -> None:
        calls = []

        def fake_runner_ok(cmd, env, timeout_s=75, with_chat_only_agent=False):
            calls.append((list(cmd), with_chat_only_agent))
            return {"status": "SUCCESS", "response": "OK"}

        res, mode, perr = mod.send_wakeup_request("agy", "gemini-4-hydrogen-low", {}, runner=fake_runner_ok)
        self.assertEqual(mode, "chat_only")
        self.assertIsNone(perr)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][1])

        calls.clear()

        def fake_runner_fallback(cmd, env, timeout_s=75, with_chat_only_agent=False):
            calls.append((list(cmd), with_chat_only_agent))
            if with_chat_only_agent:
                raise RuntimeError("unknown frontmatter key excludeDefaultComponents")
            return {"status": "SUCCESS", "response": "OK"}

        res2, mode2, perr2 = mod.send_wakeup_request("agy", "gemini-4-hydrogen-low", {}, runner=fake_runner_fallback)
        self.assertEqual(mode2, "standard_fallback")
        self.assertIn("excludeDefaultComponents", perr2 or "")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0][1])
        self.assertFalse(calls[1][1])
        self.assertNotIn("--dangerously-skip-permissions", calls[1][0])

        calls.clear()

        def fake_runner_agent_missing(cmd, env, timeout_s=75, with_chat_only_agent=False):
            calls.append((list(cmd), with_chat_only_agent))
            if with_chat_only_agent:
                raise RuntimeError('agy exited with 1: unknown agent "quota-wakeup" in /tmp/agy-quota-wakeup-x')
            return {"status": "SUCCESS", "response": "OK"}

        res3, mode3, _ = mod.send_wakeup_request("agy", "gemini-4-hydrogen-low", {}, runner=fake_runner_agent_missing)
        self.assertEqual(mode3, "standard_fallback")
        self.assertEqual(len(calls), 2)

        calls.clear()
        huge_usage_tail = "\nUsage of agy:\n" + ("  --some-flag  help text\n" * 160)
        compact = mod._compact_cli_error("flags provided but not defined: -disable-slash-commands" + huge_usage_tail)
        self.assertIn("flags provided but not defined", compact)
        self.assertNotIn("Usage of agy:", compact)

        def fake_runner_unknown_flag_plural(cmd, env, timeout_s=75, with_chat_only_agent=False):
            calls.append((list(cmd), with_chat_only_agent))
            if with_chat_only_agent:
                raise RuntimeError(f"agy exited with 2: {compact}")
            return {"status": "SUCCESS", "response": "OK"}

        _, mode4, _ = mod.send_wakeup_request("agy", "gemini-4-hydrogen-low", {}, runner=fake_runner_unknown_flag_plural)
        self.assertEqual(mode4, "standard_fallback")
        self.assertEqual(len(calls), 2)

        # Timeouts, network errors, or RPC Unknown/InvalidArgument server errors must NOT send a duplicate fallback request.
        for bad_err in (
            subprocess.TimeoutExpired(cmd=["agy"], timeout=75),
            RuntimeError("agy exited with 1: connection reset by peer"),
            RuntimeError("agy exited with 1: rpc error: code = Unknown desc = internal server error"),
            RuntimeError("agy exited with 1: rpc error: code = InvalidArgument desc = invalid argument"),
            RuntimeError("agy exited with 3: AGY_ERROR: invalid value in model response"),
        ):
            calls.clear()

            def fake_runner_bad(cmd, env, timeout_s=75, with_chat_only_agent=False, _exc=bad_err):
                calls.append((list(cmd), with_chat_only_agent))
                raise _exc

            with self.assertRaises(type(bad_err)):
                mod.send_wakeup_request("agy", "gemini-4-hydrogen-low", {}, runner=fake_runner_bad)
            self.assertEqual(len(calls), 1)

    def test_clean_env_and_systemd_unit_escaping(self) -> None:
        old = os.environ.get("GEMINI_API_KEY")
        old_gw = os.environ.get("AGY_LLM_GATEWAY_URL")
        old_path = os.environ.get("PATH")
        try:
            os.environ["GEMINI_API_KEY"] = "secret"
            os.environ["AGY_LLM_GATEWAY_URL"] = "https://example.invalid"
            os.environ["PATH"] = "/usr/bin:.:relative/dir:/custom/abs/bin"
            clean = mod.build_clean_env()
            self.assertNotIn("GEMINI_API_KEY", clean)
            self.assertNotIn("AGY_LLM_GATEWAY_URL", clean)
            path_entries = clean["PATH"].split(":")
            self.assertIn("/custom/abs/bin", path_entries)
            self.assertNotIn(".", path_entries)
            self.assertNotIn("relative/dir", path_entries)
            self.assertTrue(any(p.endswith("/.local/bin") for p in path_entries))
        finally:
            if old is None:
                os.environ.pop("GEMINI_API_KEY", None)
            else:
                os.environ["GEMINI_API_KEY"] = old
            if old_gw is None:
                os.environ.pop("AGY_LLM_GATEWAY_URL", None)
            else:
                os.environ["AGY_LLM_GATEWAY_URL"] = old_gw
            if old_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = old_path

        self.assertEqual(mod.DEFAULT_INTERVAL_SECONDS, 1800)
        self.assertEqual(mod.calendar_minutes_for_interval(1800), [3, 33])
        self.assertEqual(mod.calendar_minutes_for_interval(1800, offset_minute=18), [18, 48])
        self.assertEqual(mod.calendar_minutes_for_interval(3600), [3])
        self.assertIsNone(mod.calendar_minutes_for_interval(2700))

        _, timer_offset = mod.build_systemd_units(1800, "all", offset_minute=18)
        self.assertIn("OnCalendar=*-*-* *:18,48:00", timer_offset)
        plist_offset = mod.build_launchd_plist(1800, "all", Path("/var/tmp/custom-agy-state"), offset_minute=18)
        self.assertEqual(plist_offset["StartCalendarInterval"], [{"Minute": 18}, {"Minute": 48}])
        with redirect_stderr(io.StringIO()):
            self.assertEqual(mod.main(["install", "--minute-offset", "60"]), 2)

        service_txt, timer_txt = mod.build_systemd_units(
            1800,
            "all",
            agy_bin="/opt/agy/bin/agy",
            custom_state_dir=Path("/var/tmp/custom-agy-state"),
        )
        self.assertIn("Type=oneshot", service_txt)
        self.assertIn("TimeoutStartSec=1500", service_txt)
        self.assertIn("--min-uptime 300", service_txt)
        self.assertIn("--agy-bin /opt/agy/bin/agy", service_txt)
        self.assertIn('Environment="AGY_QUOTA_WAKEUP_STATE_DIR=/var/tmp/custom-agy-state"', service_txt)
        self.assertIn("OnCalendar=*-*-* *:03,33:00", timer_txt)
        self.assertNotIn("OnActiveSec=", timer_txt)
        self.assertNotIn("OnStartupSec=", timer_txt)
        self.assertNotIn("Persistent=true", timer_txt)
        self.assertEqual(mod._systemd_env_assignment("PATH", "/a b/%u"), 'Environment="PATH=/a b/%%u"')
        self.assertEqual(mod._systemd_exec_arg("/opt/agy%u/bin/agy"), '"/opt/agy%%u/bin/agy"')

        with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": ""}):
            svc_default, timer_odd = mod.build_systemd_units(2700, "all")
            self.assertNotIn("AGY_QUOTA_WAKEUP_STATE_DIR=", svc_default)
            self.assertIn("--min-uptime 300", svc_default)
            self.assertIn("OnActiveSec=2700s", timer_odd)
            self.assertIn("OnUnitActiveSec=2700s", timer_odd)
            self.assertNotIn("OnStartupSec=", timer_odd)
            self.assertNotIn("Persistent=true", timer_odd)

            plist = mod.build_launchd_plist(
                1800,
                "gemini",
                Path("/tmp/st"),
                agy_bin="/opt/agy/bin/agy",
                custom_state_dir=Path("/tmp/st"),
            )
            self.assertIs(plist["RunAtLoad"], False)
            self.assertIn("--min-uptime", plist["ProgramArguments"])
            self.assertEqual(
                plist["ProgramArguments"][plist["ProgramArguments"].index("--min-uptime") + 1],
                "300",
            )
            self.assertEqual(plist["ProgramArguments"][-2:], ["--agy-bin", "/opt/agy/bin/agy"])
            self.assertEqual(plist["EnvironmentVariables"].get("AGY_QUOTA_WAKEUP_STATE_DIR"), "/tmp/st")
            self.assertEqual(plist["StartCalendarInterval"], [{"Minute": 3}, {"Minute": 33}])
            self.assertNotIn("StartInterval", plist)

            plist_odd = mod.build_launchd_plist(2700, "gemini", Path("/tmp/st"))
            self.assertNotIn("AGY_QUOTA_WAKEUP_STATE_DIR", plist_odd["EnvironmentVariables"])
            self.assertEqual(plist_odd["StartInterval"], 2700)
            self.assertNotIn("StartCalendarInterval", plist_odd)

    def test_resolve_agy_bin_validates_explicit_and_preserves_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            real_bin = d / "real-agy"
            real_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            real_bin.chmod(0o755)
            link_bin = d / "agy-link"
            link_bin.symlink_to(real_bin)
            non_exec = d / "not-exec"
            non_exec.write_text("plain", encoding="utf-8")
            non_exec.chmod(0o644)

            old_cwd = os.getcwd()
            try:
                os.chdir(d)
                resolved = mod.resolve_agy_bin("./agy-link", {"PATH": "/usr/bin", "HOME": str(d)})
                # Must return an absolute path while keeping the symlink entrypoint intact.
                self.assertEqual(resolved, str(link_bin))
            finally:
                os.chdir(old_cwd)

            with self.assertRaises(FileNotFoundError):
                mod.resolve_agy_bin(str(d / "missing-agy"), {"PATH": "/usr/bin", "HOME": str(d)})
            with self.assertRaises(FileNotFoundError):
                mod.resolve_agy_bin(str(non_exec), {"PATH": "/usr/bin", "HOME": str(d)})

    def test_dry_run_skips_log_file_and_surfaces_model_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st_dir = Path(td)
            fake_agy = st_dir / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            all_active_usage = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 0.9,
                                        "reset_time": "2026-11-25T02:02:41Z",
                                    }
                                ],
                            }
                        ]
                    },
                },
            }

            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                # 1) All active + --dry-run => status=="dry_run", exit 0, no wakeup.jsonl created.
                out_buf = io.StringIO()
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(all_active_usage, 1)), redirect_stdout(out_buf):
                    rc = mod.main(["run", "--dry-run", "--pools", "gemini", "--agy-bin", str(fake_agy)])
                self.assertEqual(rc, 0)
                rec = json.loads(out_buf.getvalue().strip())
                self.assertEqual(rec["status"], "dry_run")
                self.assertFalse((st_dir / "wakeup.jsonl").exists())

                # 2) --dry-run + --force with failing `agy models` => exit 1, status=="error", still no wakeup.jsonl.
                err_buf = io.StringIO()
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(all_active_usage, 1)):
                    with mock.patch.object(mod, "fetch_available_models", side_effect=RuntimeError("models boom")):
                        with redirect_stderr(err_buf):
                            rc_err = mod.main(["run", "--dry-run", "--force", "--pools", "gemini", "--agy-bin", str(fake_agy)])
                self.assertEqual(rc_err, 1)
                rec_err = json.loads(err_buf.getvalue().strip())
                self.assertEqual(rec_err["status"], "error")
                self.assertFalse((st_dir / "wakeup.jsonl").exists())

    def test_proxy_persistence_all_proxy_bridge_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            st_dir = d / "state"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            # 1) Install with lowercase all_proxy + credentialed URL -> bridges to https_proxy/http_proxy,
            # writes 0600 proxy.json, and redacts credentials in stdout.
            out_buf = io.StringIO()
            env_install = {
                "AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir),
                "all_proxy": "socks5://alice:supersecret@127.0.0.1:1080",
            }
            with mock.patch.dict(os.environ, env_install, clear=False):
                for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
                    os.environ.pop(k, None)
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(
                        mod,
                        "_install_linux",
                        side_effect=lambda *a, **kw: (0, *mod.persist_install_proxy_env(st_dir, bool(kw.get("disable_proxy")))),
                    ):
                        with redirect_stdout(out_buf):
                            rc = mod.main(["install", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc, 0)
            printed = out_buf.getvalue()
            self.assertIn("socks5://***@127.0.0.1:1080", printed)
            self.assertNotIn("supersecret", printed)

            pfile = st_dir / "proxy.json"
            self.assertTrue(pfile.is_file())
            self.assertEqual(pfile.stat().st_mode & 0o777, 0o600)

            # 2) Background run (even when ambient NO_PROXY is set by OS) still loads saved proxy.json.
            clean_bg = {k: v for k, v in os.environ.items() if k not in mod.PROXY_ENV_KEYS}
            clean_bg["NO_PROXY"] = "localhost,127.0.0.1"
            with mock.patch.dict(os.environ, clean_bg, clear=True):
                built = mod.build_clean_env(state_dir=st_dir)
            self.assertEqual(built.get("https_proxy"), "socks5://alice:supersecret@127.0.0.1:1080")
            self.assertEqual(built.get("http_proxy"), "socks5://alice:supersecret@127.0.0.1:1080")
            self.assertEqual(built.get("NO_PROXY"), "localhost,127.0.0.1")

            # 3) Re-install with --no-proxy removes proxy.json.
            with mock.patch.dict(os.environ, env_install, clear=False):
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(
                        mod,
                        "_install_linux",
                        side_effect=lambda *a, **kw: (0, *mod.persist_install_proxy_env(st_dir, bool(kw.get("disable_proxy")))),
                    ):
                        with redirect_stdout(io.StringIO()):
                            rc2 = mod.main(["install", "--no-proxy", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc2, 0)
            self.assertFalse(pfile.exists())

    def test_state_persisted_immediately_before_recheck_failure_and_uninstall_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            st_dir = d / "state"
            xdg_dir = d / "xdg"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            real_now = dt.datetime.now(dt.timezone.utc)
            drift_t1 = (real_now + dt.timedelta(days=7, seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            drift_t2 = (real_now + dt.timedelta(days=7, seconds=13)).strftime("%Y-%m-%dT%H:%M:%SZ")
            unactivated_t1 = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 1.0,
                                        "reset_time": drift_t1,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            unactivated_t2 = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 1.0,
                                        "reset_time": drift_t2,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }

            with mock.patch.dict(
                os.environ,
                {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir), "XDG_CONFIG_HOME": str(xdg_dir)},
            ):
                # 1) Pre-wakeup drift confirmed (t2 > t1), wakeup succeeds, post-wakeup recheck raises!
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(unactivated_t1, 1), (unactivated_t2, 1), RuntimeError("recheck network blip")],
                    ):
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("gemini-4-hydrogen-low", "Hydrogen Low")]
                        ):
                            with mock.patch.object(
                                mod,
                                "send_wakeup_request",
                                return_value=({"status": "SUCCESS", "response": "OK", "usage": {"total_tokens": 370}}, "chat_only", None),
                            ):
                                with redirect_stderr(io.StringIO()):
                                    rc = mod.main(["run", "--pools", "gemini", "--agy-bin", str(fake_agy)])
                self.assertEqual(rc, 1)
                saved_state = mod.load_json_dict(st_dir / "state.json")
                self.assertIn("gemini", saved_state.get("pools", {}))
                self.assertIs(saved_state["pools"]["gemini"]["verified_active"], False)

                # 2) Uninstall refuses to delete units/proxy.json if systemd --user bus is unreachable while units exist.
                unit_dir = xdg_dir / "systemd" / "user"
                unit_dir.mkdir(parents=True, exist_ok=True)
                (unit_dir / "agy-quota-wakeup.timer").write_text("[Timer]\n", encoding="utf-8")
                mod.atomic_write_json(st_dir / "proxy.json", {"env": {"HTTPS_PROXY": "http://127.0.0.1:8080"}})

                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/systemctl"):
                        with mock.patch.object(mod, "systemd_user_available", return_value=(False, "bus down")):
                            with redirect_stderr(io.StringIO()):
                                rc_un = mod.main(["uninstall"])
                self.assertEqual(rc_un, 1)
                self.assertTrue((unit_dir / "agy-quota-wakeup.timer").exists())
                self.assertTrue((st_dir / "proxy.json").exists())

    def test_ensure_linux_linger_auto_enable_and_fallback_hint(self) -> None:
        class DummyCompleted:
            def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        # Case 1: Linger=no -> loginctl enable-linger succeeds
        with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/loginctl"):
            with mock.patch.object(
                mod.subprocess,
                "run",
                side_effect=[
                    DummyCompleted(0, stdout="Linger=no\n"),
                    DummyCompleted(0, stdout=""),
                ],
            ) as mock_run:
                note = mod.ensure_linux_linger()
        self.assertIn("enabled via loginctl", note)
        self.assertEqual(mock_run.call_args_list[1][0][0], ["loginctl", "--no-ask-password", "enable-linger"])

        # Case 2: Linger=no and polkit denies -> graceful sudo hint without raising
        with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/loginctl"):
            with mock.patch.object(
                mod.subprocess,
                "run",
                side_effect=[
                    DummyCompleted(0, stdout="Linger=no\n"),
                    DummyCompleted(1, stderr="Access denied"),
                    DummyCompleted(0, stdout="Linger=no\n"),
                ],
            ):
                note_denied = mod.ensure_linux_linger()
        self.assertIn("NOT enabled", note_denied)
        self.assertIn("sudo loginctl enable-linger", note_denied)

    def test_exhausted_omitempty_bucket_and_pre_wakeup_drift_guard(self) -> None:
        now_utc = dt.datetime(2026, 11, 19, 8, 0, 0, tzinfo=dt.timezone.utc)
        # Proto3 omits `remaining_fraction` when 0.0; must be treated as 0% active rather than crashing.
        exhausted = {
            "id": "gemini-weekly",
            "window": "weekly",
            "description": "You have exhausted your weekly limit.",
            "reset_time": "2026-11-22T08:00:00Z",
        }
        active0, reason0, meta0 = mod.evaluate_bucket_activity(exhausted, now_utc)
        self.assertTrue(active0)
        self.assertEqual(reason0, "exhausted_0pct")
        self.assertEqual(meta0["remaining_pct"], 0.0)

        # Missing/empty reset_time at 100% is a valid unactivated state (Mode C: omitted reset_time).
        for no_reset in (
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0},
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": None},
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": ""},
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": "   "},
        ):
            active_nr, reason_nr, meta_nr = mod.evaluate_bucket_activity(no_reset, now_utc)
            self.assertFalse(active_nr)
            self.assertEqual(reason_nr, "unactivated_missing_reset")
            self.assertIsNone(meta_nr["reset_time"])
            self.assertEqual(meta_nr["reset_time_kind"], "absent")

        # Malformed or wrong-type reset_time must raise ValueError (fail-loud, never silently ok).
        for bad_rt in ("broken", 0, False, [], {}):
            with self.assertRaises(ValueError, msg=f"bad_rt={bad_rt!r}"):
                mod.evaluate_bucket_activity(
                    {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": bad_rt},
                    now_utc,
                )

        # User manually sent a tiny request 2m ago: fraction still 1.0, reset_time = now + 7d - 2m (fixed, not drifting).
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            st_dir = d / "state"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            real_now = dt.datetime.now(dt.timezone.utc)
            fixed_reset = (real_now + dt.timedelta(days=7) - dt.timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
            pinned_payload = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 1.0,
                                        "reset_time": fixed_reset,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            out_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod, "fetch_usage_with_retries", side_effect=[(pinned_payload, 1), (pinned_payload, 1)]
                    ):
                        with mock.patch.object(mod, "send_wakeup_request") as mock_send:
                            with redirect_stdout(out_buf):
                                rc = mod.main(["run", "--pools", "gemini", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc, 0)
            mock_send.assert_not_called()
            rec = json.loads(out_buf.getvalue().strip())
            self.assertEqual(rec["status"], "ok")
            self.assertEqual(rec["pools"]["gemini"]["reason"], "reset_time_already_locked")

            # If the second pre-wakeup `/usage` fails due to a transient error, do NOT blindly send a probe.
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(pinned_payload, 1), RuntimeError("second check blip")],
                    ):
                        with mock.patch.object(mod, "send_wakeup_request") as mock_send2:
                            with redirect_stderr(err_buf):
                                rc_blip = mod.main(["run", "--pools", "gemini", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_blip, 1)
            mock_send2.assert_not_called()

            # Old agy < 1.3.4 must be rejected cleanly before sending `/usage`.
            old_agy = d / "old-agy"
            old_agy.write_text("#!/bin/sh\necho '1.3.0'\n", encoding="utf-8")
            old_agy.chmod(0o755)
            with self.assertRaises(RuntimeError):
                mod.ensure_min_agy_version(str(old_agy), {"PATH": "/usr/bin", "HOME": str(d)})

    def test_log_rotation_and_atomic_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            log_p = d / "wakeup.jsonl"
            for i in range(10):
                mod.append_jsonl_with_rotation(log_p, {"idx": i, "msg": "x" * 60}, max_bytes=250)
            self.assertTrue(log_p.exists())
            self.assertTrue((d / "wakeup.jsonl.1").exists())

            st_p = d / "state.json"
            mod.atomic_write_json(st_p, {"ok": True})
            self.assertEqual(mod.load_json_dict(st_p), {"ok": True})

    def test_linux_status_schedule_and_logs_flag_exclusivity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            st_dir = d / "state"
            xdg_dir = d / "xdg"
            svc_text, tmr_text = mod.build_systemd_units(1800, "all", offset_minute=18)
            unit_dir = xdg_dir / "systemd" / "user"
            unit_dir.mkdir(parents=True, exist_ok=True)
            (unit_dir / f"{mod.SYSTEMD_UNIT_BASE}.service").write_text(svc_text, encoding="utf-8")
            (unit_dir / f"{mod.SYSTEMD_UNIT_BASE}.timer").write_text(tmr_text, encoding="utf-8")

            class DummyProc:
                def __init__(self, out: str = "") -> None:
                    self.returncode = 0
                    self.stdout = out
                    self.stderr = ""

            out_st = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir), "XDG_CONFIG_HOME": str(xdg_dir)},
            ):
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/systemctl"):
                        with mock.patch.object(
                            mod.subprocess,
                            "run",
                            side_effect=lambda cmd, **kw: DummyProc("active\n" if "is-active" in cmd else "Linger=yes\n"),
                        ):
                            with redirect_stdout(out_st):
                                rc = mod.main(["status"])
            self.assertEqual(rc, 0)
            self.assertIn("schedule=hourly at :18,:48", out_st.getvalue())

            # Non-hour-dividing timer (`OnActiveSec=2700s` + `OnUnitActiveSec=2700s`) still parses cleanly in `status`
            _, tmr_odd = mod.build_systemd_units(2700, "all")
            (unit_dir / f"{mod.SYSTEMD_UNIT_BASE}.timer").write_text(tmr_odd, encoding="utf-8")
            out_st_odd = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir), "XDG_CONFIG_HOME": str(xdg_dir)},
            ):
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod.shutil, "which", return_value="/usr/bin/systemctl"):
                        with mock.patch.object(
                            mod.subprocess,
                            "run",
                            side_effect=lambda cmd, **kw: DummyProc("active\n" if "is-active" in cmd else "Linger=yes\n"),
                        ):
                            with redirect_stdout(out_st_odd):
                                rc_odd = mod.main(["status"])
            self.assertEqual(rc_odd, 0)
            self.assertIn("schedule=every 2700s", out_st_odd.getvalue())

        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                mod.main(["logs", "--activations", "--errors"])
        self.assertEqual(ctx.exception.code, 2)

    def test_macos_install_kickstart_and_linux_install_output(self) -> None:
        class DummyProc:
            def __init__(self, rc: int = 0, out: str = "", err: str = "") -> None:
                self.returncode = rc
                self.stdout = out
                self.stderr = err

        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            st_dir.mkdir(parents=True, exist_ok=True)
            xdg_dir = d / "xdg"
            plist_file = d / "LaunchAgents" / f"{mod.LAUNCHD_LABEL}.plist"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            # macOS install triggers kickstart and prints min-uptime=300s
            mac_calls = []
            mac_out = io.StringIO()

            def fake_mac_ok(cmd, **kwargs):
                mac_calls.append(list(cmd))
                return DummyProc(0)

            with mock.patch.object(mod, "launchd_plist_path", return_value=plist_file):
                with mock.patch.object(mod.subprocess, "run", side_effect=fake_mac_ok):
                    with redirect_stdout(mac_out):
                        rc_mac, _, _ = mod._install_macos(1800, "all", st_dir, agy_bin=None)
            self.assertEqual(rc_mac, 0)
            domain_target = f"gui/{os.getuid()}/{mod.LAUNCHD_LABEL}"
            self.assertIn(["launchctl", "kickstart", domain_target], mac_calls)
            self.assertIn("min-uptime=300s", mac_out.getvalue())
            self.assertNotIn("RunAtLoad=true", mac_out.getvalue())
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
                with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                    with mock.patch.object(mod.platform, "system", return_value="Darwin"):
                        with mock.patch.object(mod, "launchd_plist_path", return_value=plist_file):
                            with mock.patch.object(mod.subprocess, "run", return_value=DummyProc(0)):
                                with redirect_stdout(st_out):
                                    rc_st_mac = mod.main(["status"])
                self.assertEqual(rc_st_mac, 0)
                self.assertIn(expected_flag, st_out.getvalue())

            # Kickstart failure reports clearly and returns 1
            err_kick = io.StringIO()

            def fake_mac_kick_fail(cmd, **kwargs):
                if cmd[:2] == ["launchctl", "kickstart"]:
                    return DummyProc(3, err="No such process")
                return DummyProc(0)

            with mock.patch.object(mod, "launchd_plist_path", return_value=plist_file):
                with mock.patch.object(mod.subprocess, "run", side_effect=fake_mac_kick_fail):
                    with redirect_stderr(err_kick):
                        rc_kf, _, _ = mod._install_macos(1800, "all", st_dir, agy_bin=None)
            self.assertEqual(rc_kf, 1)
            self.assertIn("launchctl kickstart failed", err_kick.getvalue())

            # Linux cron fallback includes --min-uptime 300; systemd install prints min-uptime=300s
            with mock.patch.dict(
                os.environ,
                {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir), "XDG_CONFIG_HOME": str(xdg_dir)},
            ):
                err_cron = io.StringIO()
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod, "systemd_user_available", return_value=(False, "no bus")):
                        with redirect_stdout(io.StringIO()), redirect_stderr(err_cron):
                            rc_cron = mod.main(["install", "--agy-bin", str(fake_agy)])
                self.assertEqual(rc_cron, 1)
                self.assertIn("crontab -e", err_cron.getvalue())
                self.assertIn("--min-uptime 300", err_cron.getvalue())

                out_linux = io.StringIO()
                with mock.patch.object(mod.platform, "system", return_value="Linux"):
                    with mock.patch.object(mod, "systemd_user_available", return_value=(True, "")):
                        with mock.patch.object(mod, "ensure_linux_linger", return_value="enabled"):
                            with mock.patch.object(
                                mod.subprocess,
                                "run",
                                side_effect=lambda cmd, **kw: DummyProc(
                                    0, out=("1.5.11\n" if len(cmd) >= 2 and cmd[1] == "--version" else "")
                                ),
                            ):
                                with redirect_stdout(out_linux):
                                    rc_lin = mod.main(["install", "--agy-bin", str(fake_agy)])
                self.assertEqual(rc_lin, 0)
                self.assertIn("min-uptime=300s", out_linux.getvalue())
                self.assertNotIn("Persistent=true", out_linux.getvalue())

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

        # 5) ensure_min_agy_version uses VERSION_CHECK_TIMEOUT_SECONDS (45s)
        self.assertEqual(mod.VERSION_CHECK_TIMEOUT_SECONDS, 45)
        captured_timeout = []

        def fake_ver_run(cmd, **kwargs):
            captured_timeout.append(kwargs.get("timeout"))
            return subprocess.CompletedProcess(cmd, 0, "1.5.11\n", "")

        with mock.patch.object(mod.subprocess, "run", side_effect=fake_ver_run):
            mod.ensure_min_agy_version("/usr/bin/agy", {"PATH": "/usr/bin"})
        self.assertEqual(captured_timeout, [45])

        # 6) execute_run invokes wait_for_min_uptime BEFORE flock, version check, and duration_ms timer
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            events = []
            mono_clock = [1000.0]

            def fake_monotonic():
                return mono_clock[0]

            def fake_wait(min_s, quiet=False):
                events.append(("wait", min_s, quiet))
                mono_clock[0] += 120.0
                return 120.0

            orig_flock = mod.fcntl.flock

            def spy_flock(fd, op):
                events.append(("flock",))
                return orig_flock(fd, op)

            def spy_version(abin, env):
                events.append(("version",))
                mono_clock[0] += 0.25

            active_usage = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 0.9,
                                        "reset_time": "2026-11-25T02:02:41Z",
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            out_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "monotonic", side_effect=fake_monotonic):
                    with mock.patch.object(mod, "wait_for_min_uptime", side_effect=fake_wait):
                        with mock.patch.object(mod.fcntl, "flock", side_effect=spy_flock):
                            with mock.patch.object(mod, "ensure_min_agy_version", side_effect=spy_version):
                                with mock.patch.object(
                                    mod, "fetch_usage_with_retries", return_value=(active_usage, 1)
                                ):
                                    with redirect_stdout(out_buf):
                                        rc = mod.main(
                                            [
                                                "run",
                                                "--pools",
                                                "gemini",
                                                "--min-uptime",
                                                "300",
                                                "--agy-bin",
                                                str(fake_agy),
                                            ]
                                        )
            self.assertEqual(rc, 0)
            self.assertEqual([e[0] for e in events], ["wait", "flock", "version"])
            self.assertEqual(events[0], ("wait", 300, False))
            rec = json.loads(out_buf.getvalue().strip())
            self.assertEqual(rec["status"], "ok")
            self.assertEqual(rec["duration_ms"], 250)

    def test_parse_iso_utc_and_zero_sentinel_full_branch_coverage(self) -> None:
        # 1) Valid RFC 3339 variants: separators, fractional lengths, timezone forms
        valid_cases = [
            ("2026-11-25T02:02:41Z", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-25t02:02:41z", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-25 02:02:41", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("  2026-11-25T02:02:41Z  ", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-25T02:02:41.5Z", dt.datetime(2026, 11, 25, 2, 2, 41, 500000, tzinfo=dt.timezone.utc)),
            ("2026-11-25T02:02:41.12Z", dt.datetime(2026, 11, 25, 2, 2, 41, 120000, tzinfo=dt.timezone.utc)),
            ("2026-11-25T02:02:41.123Z", dt.datetime(2026, 11, 25, 2, 2, 41, 123000, tzinfo=dt.timezone.utc)),
            ("2026-11-25T02:02:41.123456Z", dt.datetime(2026, 11, 25, 2, 2, 41, 123456, tzinfo=dt.timezone.utc)),
            ("2026-11-25T02:02:41.123456789Z", dt.datetime(2026, 11, 25, 2, 2, 41, 123456, tzinfo=dt.timezone.utc)),
            ("2026-11-25T10:02:41+08:00", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-25T10:02:41+0800", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-24T18:32:41-07:30", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-24T18:32:41.7-0730", dt.datetime(2026, 11, 25, 2, 2, 41, 700000, tzinfo=dt.timezone.utc)),
            ("2024-02-29T12:00:00-00:00", dt.datetime(2024, 2, 29, 12, 0, 0, tzinfo=dt.timezone.utc)),
            ("2026-11-25T00:00:00+23:59", dt.datetime(2026, 11, 24, 0, 1, 0, tzinfo=dt.timezone.utc)),
            ("2026-11-25T00:00:00-23:59", dt.datetime(2026, 11, 25, 23, 59, 0, tzinfo=dt.timezone.utc)),
        ]
        for raw, expected in valid_cases:
            parsed = mod.parse_iso_utc(raw)
            self.assertEqual(parsed, expected, f"raw={raw!r}")
            self.assertFalse(mod.is_zero_reset_sentinel(parsed), f"raw={raw!r}")

        # 2) Zero / epoch sentinels & year <= 2 underflow protection
        sentinel_cases = [
            "1970-01-01T00:00:00Z",
            "1970-01-01T08:00:00+08:00",
            "1969-12-31T19:00:00-05:00",
            "1970-01-02T00:00:00Z",  # inclusive upper bound
            "1960-05-01T00:00:00Z",
            "0001-01-01T00:00:00Z",
            "0001-01-01T00:00:00+08:00",  # would underflow without year <= 2 guard
            "0002-01-01T00:00:00+08:00",
        ]
        for raw in sentinel_cases:
            parsed = mod.parse_iso_utc(raw)
            self.assertIsNotNone(parsed, f"raw={raw!r}")
            self.assertTrue(mod.is_zero_reset_sentinel(parsed), f"raw={raw!r}")

        self.assertEqual(
            mod.parse_iso_utc("0001-01-01T00:00:00+08:00"),
            dt.datetime(1, 1, 1, tzinfo=dt.timezone.utc),
        )
        just_after_sentinel = mod.parse_iso_utc("1970-01-02T00:00:01Z")
        self.assertIsNotNone(just_after_sentinel)
        self.assertFalse(mod.is_zero_reset_sentinel(just_after_sentinel))
        self.assertFalse(mod.is_zero_reset_sentinel(None))

        # 3) Overflow on year 9999 + invalid/malformed inputs return None
        invalid_cases = [
            None,
            123,
            True,
            [],
            {},
            "",
            "   ",
            "2026-11-25",
            "2026-11-25T02:02Z",
            "2026-11-25  02:02:41Z",
            "2026-11-25\t02:02:41Z",
            "2026-11-25T02:02:41 Z",
            "2026-11-25T02:02:41.Z",
            "2026-11-25T02:02:41Z garbage",
            "2026-11-25T02:02:41Z\nmore",
            "２０２６-11-25T02:02:41Z",
            "2026-02-30T00:00:00Z",
            "2026-13-01T00:00:00Z",
            "2026-11-25T24:00:00Z",
            "2026-11-25T02:60:00Z",
            "0000-01-01T00:00:00Z",
            "2026-11-25T02:02:41+24:00",
            "2026-11-25T02:02:41-24:00",
            "2026-11-25T02:02:41+25:00",
            "2026-11-25T02:02:41+08:60",
            "2026-11-25T02:02:41-01:99",
            "2026-11-25T02:02:41+08",
            "9999-12-31T23:59:59-08:00",  # UTC conversion overflow
        ]
        for raw in invalid_cases:
            self.assertIsNone(mod.parse_iso_utc(raw), f"expected None for {raw!r}")

    def test_evaluate_bucket_activity_segments_and_validation(self) -> None:
        now_utc = dt.datetime(2026, 11, 25, 12, 0, 0, tzinfo=dt.timezone.utc)

        # Segment 1: zero/epoch sentinels -> unactivated_zero_reset with clean None metadata
        for zero_rt in (
            "1970-01-01T00:00:00Z",
            "1970-01-01T08:00:00+08:00",
            "1969-12-31T19:00:00-05:00",
            "0001-01-01T00:00:00Z",
            "0001-01-01T00:00:00+08:00",
        ):
            active, reason, meta = mod.evaluate_bucket_activity(
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": zero_rt},
                now_utc,
            )
            self.assertFalse(active, f"zero_rt={zero_rt!r}")
            self.assertEqual(reason, "unactivated_zero_reset", f"zero_rt={zero_rt!r}")
            self.assertIsNone(meta["reset_time"], f"zero_rt={zero_rt!r}")
            self.assertIsNone(meta["seconds_until_reset"], f"zero_rt={zero_rt!r}")

        # Segment 2a: within 5m rollover grace (now_utc - 300s <= reset_time <= now_utc) -> reset_time_expired_pending
        for expired_rt in (
            "2026-11-25T11:55:00Z",  # exact 300s boundary
            "2026-11-25T11:59:59Z",
            "2026-11-25T12:00:00Z",  # inclusive boundary == now_utc
        ):
            active, reason, _ = mod.evaluate_bucket_activity(
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": expired_rt},
                now_utc,
            )
            self.assertTrue(active, f"expired_rt={expired_rt!r}")
            self.assertEqual(reason, "reset_time_expired_pending", f"expired_rt={expired_rt!r}")

        # Segment 2b: stale expired (> 5m past reset_time) at 100% -> unactivated_expired_reset (prefer waking over missing)
        for stale_rt in (
            "1970-01-02T00:00:01Z",
            "2026-11-25T11:54:59Z",
        ):
            active_st, reason_st, _ = mod.evaluate_bucket_activity(
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": stale_rt},
                now_utc,
            )
            self.assertFalse(active_st, f"stale_rt={stale_rt!r}")
            self.assertEqual(reason_st, "unactivated_expired_reset", f"stale_rt={stale_rt!r}")

        # Segment 3: now_utc < reset_time < now_utc + 7d - grace -> reset_timer_counting_down
        for active_rt in (
            "2026-11-25T12:00:01Z",
            (now_utc + dt.timedelta(seconds=mod.WEEK_SECONDS - mod.COUNTDOWN_GRACE_SECONDS - 1)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        ):
            active, reason, _ = mod.evaluate_bucket_activity(
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": active_rt},
                now_utc,
            )
            self.assertTrue(active, f"active_rt={active_rt!r}")
            self.assertEqual(reason, "reset_timer_counting_down", f"active_rt={active_rt!r}")

        # Segment 4: >= now_utc + 7d - grace -> unactivated_100pct
        boundary_rt = (now_utc + dt.timedelta(seconds=mod.WEEK_SECONDS - mod.COUNTDOWN_GRACE_SECONDS)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        active4, reason4, _ = mod.evaluate_bucket_activity(
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": boundary_rt},
            now_utc,
        )
        self.assertFalse(active4)
        self.assertEqual(reason4, "unactivated_100pct")

        # Exhausted omitted remaining_fraction WITH zero sentinel must still be exhausted_0pct (never wake)
        active_ex, reason_ex, meta_ex = mod.evaluate_bucket_activity(
            {"id": "3p-weekly", "window": "weekly", "reset_time": "1970-01-01T00:00:00Z"},
            now_utc,
        )
        self.assertTrue(active_ex)
        self.assertEqual(reason_ex, "exhausted_0pct")
        self.assertIsNone(meta_ex["reset_time"])
        self.assertEqual(meta_ex["remaining_pct"], 0.0)

        # Explicit 0.0 remaining_fraction WITH zero sentinel -> remaining_below_100pct
        active_0, reason_0, _ = mod.evaluate_bucket_activity(
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.0, "reset_time": "1970-01-01T00:00:00Z"},
            now_utc,
        )
        self.assertTrue(active_0)
        self.assertEqual(reason_0, "remaining_below_100pct")

        # Missing remaining_fraction with neither reset_time nor description raises ValueError
        with self.assertRaises(ValueError):
            mod.evaluate_bucket_activity({"id": "3p-weekly", "window": "weekly"}, now_utc)

        # Invalid remaining_fraction values (bool, NaN, inf, out-of-range) raise ValueError
        for bad_rem in (True, False, float("nan"), float("inf"), float("-inf"), 1.1001, 1.5, 100.0, -0.1, "not-a-num"):
            with self.assertRaises(ValueError, msg=f"bad_rem={bad_rem!r}"):
                mod.evaluate_bucket_activity(
                    {
                        "id": "3p-weekly",
                        "window": "weekly",
                        "remaining_fraction": bad_rem,
                        "reset_time": "1970-01-01T00:00:00Z",
                    },
                    now_utc,
                )

    def test_remaining_fraction_small_overfill_tolerance(self) -> None:
        now_utc = dt.datetime(2026, 12, 25, 0, 0, 0, tzinfo=dt.timezone.utc)
        counting_rt = (now_utc + dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Live AGY top-ups can return slightly above 1.0 (e.g. 1.000733 / 1.000057) while an active
        # fixed reset_time is already counting down -> safe-skip without error and preserve raw reading.
        for over_rem in (1.0000571012496948, 1.000733494758606, mod.MAX_REMAINING_FRACTION):
            active, reason, meta = mod.evaluate_bucket_activity(
                {
                    "id": "gemini-weekly",
                    "window": "weekly",
                    "remaining_fraction": over_rem,
                    "reset_time": counting_rt,
                },
                now_utc,
            )
            self.assertTrue(active, msg=f"over_rem={over_rem!r}")
            self.assertEqual(reason, "reset_timer_counting_down")
            self.assertAlmostEqual(meta["remaining_fraction"], over_rem)
            self.assertEqual(meta["remaining_pct"], round(over_rem * 100.0, 4))

        # When unactivated (missing reset_time) with slight overfill, still triggers wakeup instead of failing.
        active_u, reason_u, meta_u = mod.evaluate_bucket_activity(
            {
                "id": "3p-weekly",
                "window": "weekly",
                "remaining_fraction": 1.000733494758606,
            },
            now_utc,
        )
        self.assertFalse(active_u)
        self.assertEqual(reason_u, "unactivated_missing_reset")
        self.assertEqual(meta_u["remaining_pct"], 100.0733)

        # End-to-end: wakeup probe succeeds and post-wake recheck verifies via 2-sample reset_time_locked
        # even when remaining_fraction stays slightly above 1.0 after a tiny probe.
        live_now = dt.datetime.now(dt.timezone.utc)
        locked_rt = (live_now + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def make_usage(rem: float, reset_time: str | None) -> dict:
            bucket: dict = {"id": "3p-weekly", "window": "weekly", "remaining_fraction": rem}
            if reset_time is not None:
                bucket["reset_time"] = reset_time
            return {
                "command": {
                    "name": "usage",
                    "data": {"groups": [{"name": "Claude and GPT models", "buckets": [bucket]}]},
                }
            }

        u_before = make_usage(1.000733494758606, None)
        u_after = make_usage(1.0006, locked_rt)
        ok_probe = ({"status": "SUCCESS", "response": "OK", "usage": {"total_tokens": 300}}, "chat_only", None)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            st_dir = d / "state"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)
            out_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(u_before, 1), (u_after, 1), (u_after, 1)],
                    ):
                        with mock.patch.object(
                            mod,
                            "fetch_available_models",
                            return_value=[("claude-sonnet-5-5-low", "Sonnet Low")],
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe) as mock_send:
                                with redirect_stdout(out_buf):
                                    rc = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc, 0)
            self.assertEqual(mock_send.call_count, 1)
            rec = json.loads(out_buf.getvalue().strip())
            self.assertEqual(rec["status"], "activated")
            self.assertTrue(rec["pools"]["3p"]["verified_active_after"])
            self.assertEqual(rec["pools"]["3p"]["reason_after"], "reset_time_locked")
            self.assertEqual(rec["pools"]["3p"]["remaining_pct_after"], 100.06)

    def test_state_cooldown_and_pinned_guards_for_zero_and_legacy_dirty_state(self) -> None:
        t0 = dt.datetime(2026, 11, 25, 10, 0, 0, tzinfo=dt.timezone.utc)
        zero_bucket = {
            "id": "3p-weekly",
            "window": "weekly",
            "remaining_fraction": 1.0,
            "reset_time": "1970-01-01T00:00:00Z",
        }
        drift_rt = (t0 + dt.timedelta(days=7, minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        drift_bucket = {
            "id": "3p-weekly",
            "window": "weekly",
            "remaining_fraction": 1.0,
            "reset_time": drift_rt,
        }

        # 1) Unverified cooldown applies to zero-sentinel buckets (<2h skip, >=2h retry)
        unverified_state = {
            "last_probe_epoch": t0.timestamp(),
            "locked_reset_time": None,
            "verified_active": False,
        }
        act1, rsn1, _ = mod.evaluate_bucket_activity(zero_bucket, t0 + dt.timedelta(hours=1), unverified_state)
        self.assertTrue(act1)
        self.assertEqual(rsn1, "unverified_probe_cooldown")

        act2, rsn2, _ = mod.evaluate_bucket_activity(zero_bucket, t0 + dt.timedelta(hours=2, seconds=1), unverified_state)
        self.assertFalse(act2)
        self.assertEqual(rsn2, "unactivated_zero_reset")

        # 2) Legacy dirty state.json (verified_active=True + zero locked_reset_time) triggers 2h cooldown
        dirty_legacy_state = {
            "last_probe_epoch": t0.timestamp(),
            "locked_reset_time": "1970-01-01T00:00:00Z",
            "verified_active": True,
        }
        act_d1, rsn_d1, _ = mod.evaluate_bucket_activity(zero_bucket, t0 + dt.timedelta(minutes=3), dirty_legacy_state)
        self.assertTrue(act_d1)
        self.assertEqual(rsn_d1, "unverified_probe_cooldown")

        act_d2, rsn_d2, _ = mod.evaluate_bucket_activity(drift_bucket, t0 + dt.timedelta(minutes=3), dirty_legacy_state)
        self.assertTrue(act_d2)
        self.assertEqual(rsn_d2, "unverified_probe_cooldown")

        # 3) pinned_reset_time_just_activated rejects verified_active=False even if locked_reset_time matches
        unverified_matching_state = {
            "last_probe_epoch": t0.timestamp(),
            "locked_reset_time": drift_rt,
            "verified_active": False,
        }
        act_p, rsn_p, _ = mod.evaluate_bucket_activity(drift_bucket, t0 + dt.timedelta(minutes=2), unverified_matching_state)
        self.assertTrue(act_p)
        self.assertEqual(rsn_p, "unverified_probe_cooldown")

    def test_execute_run_zero_sentinel_pre_persist_recheck_and_cross_mode(self) -> None:
        def make_usage(reset_time: str, rem: float = 1.0, pool: str = "3p") -> dict:
            gid = "3p-weekly" if pool == "3p" else "gemini-weekly"
            gname = "Claude and GPT models" if pool == "3p" else "Gemini Models"
            return {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": gname,
                                "buckets": [
                                    {
                                        "id": gid,
                                        "window": "weekly",
                                        "remaining_fraction": rem,
                                        "reset_time": reset_time,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }

        ok_probe = ({"status": "SUCCESS", "response": "OK", "usage": {"total_tokens": 500}}, "chat_only", None)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            zero_u = make_usage("1970-01-01T00:00:00Z")

            # Case 1: Pre-send state persistence: even if send_wakeup_request raises/times out, state.json has verified_active=False
            st1 = d / "st1"
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st1)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod, "fetch_usage_with_retries", side_effect=[(zero_u, 1), (zero_u, 1), (zero_u, 1), (zero_u, 1)]
                    ):
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(
                                mod, "send_wakeup_request", side_effect=subprocess.TimeoutExpired(["agy"], 90)
                            ):
                                with redirect_stderr(io.StringIO()):
                                    rc1 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc1, 1)
            saved1 = mod.load_json_dict(st1 / "state.json")
            self.assertIn("3p", saved1.get("pools", {}))
            self.assertIs(saved1["pools"]["3p"]["verified_active"], False)
            self.assertIsNone(saved1["pools"]["3p"]["locked_reset_time"])

            # Case 2: zero -> direct wakeup (no redundant pre-check) -> +1s jumped to future & +3.5s locked (no 3rd recheck needed)
            st2 = d / "st2"
            now_utc = dt.datetime.now(dt.timezone.utc)
            locked_rt = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
            locked_u = make_usage(locked_rt)
            out2 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st2)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(zero_u, 1), (locked_u, 1), (locked_u, 1)],
                    ) as mock_fetch2:
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stdout(out2):
                                    rc2 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc2, 0)
            self.assertEqual(mock_fetch2.call_count, 3)
            rec2 = json.loads(out2.getvalue().strip())
            self.assertEqual(rec2["status"], "activated")
            self.assertTrue(rec2["pools"]["3p"]["verified_active_after"])
            self.assertEqual(rec2["pools"]["3p"]["reason_after"], "reset_time_locked")
            saved2 = mod.load_json_dict(st2 / "state.json")
            self.assertIs(saved2["pools"]["3p"]["verified_active"], True)
            self.assertEqual(saved2["pools"]["3p"]["locked_reset_time"], locked_rt)

            # Case 3a: +1s still zero -> +3.5s jumps to future window -> 3rd conditional recheck locks -> verified_active=True
            st3a = d / "st3a"
            out3a = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st3a)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(zero_u, 1), (zero_u, 1), (locked_u, 1), (locked_u, 1)],
                    ) as mock_fetch3a:
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stdout(out3a):
                                    rc3a = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc3a, 0)
            self.assertEqual(mock_fetch3a.call_count, 4)
            rec3a = json.loads(out3a.getvalue().strip())
            self.assertEqual(rec3a["status"], "activated")
            self.assertEqual(rec3a["pools"]["3p"]["reason_after"], "reset_time_locked")
            saved3a = mod.load_json_dict(st3a / "state.json")
            self.assertIs(saved3a["pools"]["3p"]["verified_active"], True)
            self.assertEqual(saved3a["pools"]["3p"]["locked_reset_time"], locked_rt)

            # Case 3b: +1s still zero -> +3.5s jumps to future window -> 3rd recheck keeps drifting -> verified_active=False
            st3b = d / "st3b"
            drifted_rt = (now_utc + dt.timedelta(days=7, seconds=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            drifted_u = make_usage(drifted_rt)
            err3b = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st3b)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(zero_u, 1), (zero_u, 1), (locked_u, 1), (drifted_u, 1)],
                    ):
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stderr(err3b):
                                    rc3b = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc3b, 1)
            rec3b = json.loads(err3b.getvalue().strip())
            self.assertEqual(rec3b["status"], "partial_error")
            self.assertFalse(rec3b["pools"]["3p"]["verified_active_after"])
            saved3b = mod.load_json_dict(st3b / "state.json")
            self.assertIs(saved3b["pools"]["3p"]["verified_active"], False)
            self.assertIsNone(saved3b["pools"]["3p"]["locked_reset_time"])

            # Case 4: +1s returns reset_time_expired_pending -> MUST NOT short-circuit -> runs R2 & R3 rechecks -> still unverified
            st4 = d / "st4"
            expired_rt = (now_utc - dt.timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            expired_u = make_usage(expired_rt)
            err4 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st4)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(zero_u, 1), (expired_u, 1), (zero_u, 1), (zero_u, 1)],
                    ) as mock_fetch4:
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stderr(err4):
                                    rc4 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc4, 1)
            self.assertEqual(mock_fetch4.call_count, 4)
            saved4 = mod.load_json_dict(st4 / "state.json")
            self.assertIs(saved4["pools"]["3p"]["verified_active"], False)
            self.assertIsNone(saved4["pools"]["3p"]["locked_reset_time"])

            # Case 5: Drift -> zero cross-mode switch during 2.5s drift check skips conservatively
            st5 = d / "st5"
            out5 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st5)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod, "fetch_usage_with_retries", side_effect=[(locked_u, 1), (zero_u, 1)]
                    ):
                        with mock.patch.object(mod, "send_wakeup_request") as mock_send5:
                            with redirect_stdout(out5):
                                rc5 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc5, 0)
            mock_send5.assert_not_called()
            rec5 = json.loads(out5.getvalue().strip())
            self.assertEqual(rec5["pools"]["3p"]["reason"], "reset_time_mode_changed")

            # Case 6: Future timestamp beyond now+7d (e.g. local clock behind UTC) enters drift check instead of erroring:
            # fixed far-future skips safely as reset_time_already_locked; genuinely drifting >7d wakes cleanly.
            st6 = d / "st6"
            skew_rt1 = (now_utc + dt.timedelta(days=7, hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            skew_rt2 = (now_utc + dt.timedelta(days=7, hours=2, seconds=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
            skew_u1 = make_usage(skew_rt1)
            skew_u2 = make_usage(skew_rt2)
            out6a = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st6)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(mod, "fetch_usage_with_retries", side_effect=[(skew_u1, 1), (skew_u1, 1)]):
                        with mock.patch.object(mod, "send_wakeup_request") as mock_send6a:
                            with redirect_stdout(out6a):
                                rc6a = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc6a, 0)
            mock_send6a.assert_not_called()
            self.assertEqual(json.loads(out6a.getvalue().strip())["pools"]["3p"]["reason"], "reset_time_already_locked")

            out6b = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st6)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(skew_u1, 1), (skew_u2, 1), (skew_u2, 1), (skew_u2, 1)],
                    ):
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe) as mock_send6b:
                                with redirect_stdout(out6b):
                                    rc6b = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc6b, 0)
            self.assertEqual(mock_send6b.call_count, 1)
            self.assertEqual(json.loads(out6b.getvalue().strip())["status"], "activated")

    def test_format_record_line_and_status_probe_labels(self) -> None:
        # 1) unactivated_zero_reset displays `unactivated` (both None and legacy 1970 string)
        rec_new_zero = {
            "ts": "2026-11-25T12:00:00+08:00",
            "status": "dry_run",
            "duration_ms": 50,
            "pools": {
                "3p": {
                    "remaining_pct": 100.0,
                    "reset_time": None,
                    "reason": "unactivated_zero_reset",
                    "action": "dry_run_would_wake",
                }
            },
        }
        self.assertIn("3p:dry_run_would_wake(100.0%@unactivated)", mod.format_record_line(rec_new_zero))

        rec_legacy_zero = {
            "ts": "2026-11-25T12:00:00+08:00",
            "status": "ok",
            "duration_ms": 50,
            "pools": {
                "3p": {
                    "remaining_pct": 100.0,
                    "reset_time": "1970-01-01T08:00:00+08:00",
                    "reason": "unactivated_zero_reset",
                    "action": "none",
                }
            },
        }
        self.assertIn("3p:100.0%@unactivated", mod.format_record_line(rec_legacy_zero))

        # 2) exhausted_0pct / missing_reset_time / legacy non-zero reason with sentinel displays `-`
        rec_exhausted_and_missing = {
            "ts": "2026-11-25T12:00:00+08:00",
            "status": "ok",
            "duration_ms": 50,
            "pools": {
                "gemini": {
                    "remaining_pct": 0.0,
                    "reset_time": "1970-01-01T08:00:00+08:00",
                    "reason": "exhausted_0pct",
                    "action": "none",
                },
                "3p": {
                    "remaining_pct": 100.0,
                    "reset_time": "",
                    "reason": "missing_reset_time",
                    "action": "none",
                },
            },
        }
        line_em = mod.format_record_line(rec_exhausted_and_missing)
        self.assertIn("gemini:0.0%@-", line_em)
        self.assertIn("3p:100.0%@-", line_em)

        # 3) Paired reset_time_after + reason_after reading on probed records
        rec_probed_missing_after = {
            "ts": "2026-11-25T12:00:00+08:00",
            "status": "partial_error",
            "duration_ms": 1200,
            "pools": {
                "3p": {
                    "remaining_pct": 100.0,
                    "reset_time": None,
                    "reason": "unactivated_zero_reset",
                    "action": "probed",
                    "probe": {"model": "claude-sonnet-5-5-low", "mode": "chat_only"},
                    "verified_active_after": False,
                    "remaining_pct_after": 100.0,
                    "reset_time_after": None,
                    "reason_after": "missing_reset_time",
                }
            },
        }
        self.assertIn(
            "3p:WAKE_SENT(claude-sonnet-5-5-low,verified=False)->100.0%@-",
            mod.format_record_line(rec_probed_missing_after),
        )

        # 4) execute_status prints `Wakeup probes:` and `Last probe:`
        with tempfile.TemporaryDirectory() as td:
            st_dir = Path(td)
            mod.append_jsonl_with_rotation(st_dir / "wakeup.jsonl", rec_probed_missing_after)
            out_st = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.platform, "system", return_value="OtherOS"):
                    with redirect_stdout(out_st):
                        rc_st = mod.main(["status"])
            self.assertEqual(rc_st, 0)
            st_text = out_st.getvalue()
            self.assertIn("Wakeup probes: 1", st_text)
            self.assertIn("Last probe:", st_text)
            self.assertNotIn("Last activation:", st_text)

    def test_verified_true_with_none_locked_reset_triggers_unverified_cooldown(self) -> None:
        t0 = dt.datetime(2026, 11, 25, 10, 0, 0, tzinfo=dt.timezone.utc)
        dirty_none_state = {
            "last_probe_epoch": t0.timestamp(),
            "locked_reset_time": None,
            "verified_active": True,
        }
        zero_bucket = {
            "id": "3p-weekly",
            "window": "weekly",
            "remaining_fraction": 1.0,
            "reset_time": "1970-01-01T00:00:00Z",
        }
        check_in = t0 + dt.timedelta(minutes=30)
        drift_bucket = {
            "id": "3p-weekly",
            "window": "weekly",
            "remaining_fraction": 1.0,
            "reset_time": (check_in + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

        for bucket in (zero_bucket, drift_bucket):
            act_in, rsn_in, _ = mod.evaluate_bucket_activity(bucket, check_in, dirty_none_state)
            self.assertTrue(act_in)
            self.assertEqual(rsn_in, "unverified_probe_cooldown")

        act_after, rsn_after, _ = mod.evaluate_bucket_activity(
            zero_bucket, t0 + dt.timedelta(hours=2, seconds=1), dirty_none_state
        )
        self.assertFalse(act_after)
        self.assertEqual(rsn_after, "unactivated_zero_reset")

    def test_duplicate_weekly_buckets_for_same_pool_marked_error_and_skipped(self) -> None:
        dup_usage = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 0.9,
                                    "reset_time": "2026-12-01T00:00:00Z",
                                }
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {
                                    "id": "3p-weekly",
                                    "window": "weekly",
                                    "remaining_fraction": 1.0,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                                {
                                    "id": "3p-weekly-alt",
                                    "window": "weekly",
                                    "remaining_fraction": 1.0,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                            ],
                        },
                    ]
                },
            },
        }
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            st_dir = d / "state"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(dup_usage, 1)):
                    with mock.patch.object(mod, "send_wakeup_request") as mock_send:
                        with redirect_stderr(err_buf):
                            rc = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc, 1)
            mock_send.assert_not_called()
            rec = json.loads(err_buf.getvalue().strip())
            self.assertEqual(rec["status"], "error")
            self.assertEqual(rec["pools"]["gemini"]["action"], "none")
            self.assertEqual(rec["pools"]["3p"]["action"], "error")
            self.assertIn("duplicate weekly buckets", rec["pools"]["3p"]["error"])

    def test_pre_wakeup_bad_fraction_on_one_pool_does_not_block_healthy_pool(self) -> None:
        now_utc = dt.datetime.now(dt.timezone.utc)
        locked_rt = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def make_both_usage(g_rem: object, g_rt: str, p3_rem: object, p3_rt: str) -> dict:
            return {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": g_rem,
                                        "reset_time": g_rt,
                                    }
                                ],
                            },
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {
                                        "id": "3p-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": p3_rem,
                                        "reset_time": p3_rt,
                                    }
                                ],
                            },
                        ]
                    },
                },
            }

        first_u = make_both_usage(1.0, locked_rt, 1.0, "1970-01-01T00:00:00Z")
        second_u = make_both_usage(1.5, locked_rt, 1.0, "1970-01-01T00:00:00Z")
        after_u = make_both_usage(1.0, locked_rt, 1.0, locked_rt)
        ok_probe = ({"status": "SUCCESS", "response": "OK", "usage": {"total_tokens": 500}}, "chat_only", None)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            st_dir = d / "state"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.11'\n", encoding="utf-8")
            fake_agy.chmod(0o755)
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(first_u, 1), (second_u, 1), (after_u, 1), (after_u, 1)],
                    ):
                        with mock.patch.object(
                            mod,
                            "fetch_available_models",
                            return_value=[
                                ("gemini-4-hydrogen-low", "Hydrogen Low"),
                                ("claude-sonnet-5-5-low", "Sonnet Low"),
                            ],
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe) as mock_send:
                                with redirect_stderr(err_buf):
                                    rc = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc, 1)
            self.assertEqual(mock_send.call_count, 1)
            self.assertEqual(mock_send.call_args[0][1], "claude-sonnet-5-5-low")
            rec = json.loads(err_buf.getvalue().strip())
            self.assertEqual(rec["status"], "partial_error")
            self.assertEqual(rec["pools"]["gemini"]["action"], "error")
            self.assertIn("out-of-range", rec["pools"]["gemini"]["error"])
            self.assertEqual(rec["pools"]["3p"]["action"], "probed")
            self.assertTrue(rec["pools"]["3p"]["verified_active_after"])

    def test_missing_reset_time_end_to_end_delayed_lock_and_usage_without_reset(self) -> None:
        now_utc = dt.datetime.now(dt.timezone.utc)
        locked_rt = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def make_3p_usage(bucket: dict) -> dict:
            return {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [bucket],
                            }
                        ]
                    },
                },
            }

        absent_u = make_3p_usage({"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1})
        locked_u = make_3p_usage(
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": locked_rt}
        )
        used_no_rt_u = make_3p_usage({"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.9999})
        ok_probe = (
            {"status": "SUCCESS", "response": "OK", "duration_seconds": "invalid-str", "usage": {"total_tokens": 820}},
            "chat_only",
            None,
        )

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.32'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            # 1) Absent -> direct wakeup -> +1s still absent -> +3.5s future -> +6s locked (3rd recheck!)
            st1 = d / "st1"
            out1 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st1)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(absent_u, 1), (absent_u, 1), (locked_u, 1), (locked_u, 1)],
                    ) as mock_f1:
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stdout(out1):
                                    rc1 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc1, 0)
            self.assertEqual(mock_f1.call_count, 4)
            rec1 = json.loads(out1.getvalue().strip())
            self.assertEqual(rec1["status"], "activated")
            self.assertEqual(rec1["agy_version"], "1.5.32")
            self.assertIsNone(rec1["pools"]["3p"]["probe"]["duration_s"])
            self.assertTrue(rec1["pools"]["3p"]["verified_active_after"])
            self.assertEqual(rec1["pools"]["3p"]["reason_after"], "reset_time_locked")

            # 2) Usage dropped (<1.0) without reset_time must NOT falsely report verified_active_after=True
            st2 = d / "st2"
            err2 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st2)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(absent_u, 1), (used_no_rt_u, 1), (used_no_rt_u, 1), (used_no_rt_u, 1)],
                    ):
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stderr(err2):
                                    rc2 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc2, 1)
            rec2 = json.loads(err2.getvalue().strip())
            self.assertEqual(rec2["status"], "partial_error")
            self.assertFalse(rec2["pools"]["3p"]["verified_active_after"])
            self.assertEqual(rec2["pools"]["3p"]["reason_after"], "usage_without_reset_time")

            # 3) R2 still absent -> R3 runs and verifies late activation!
            st3 = d / "st3"
            used_with_rt_u = make_3p_usage(
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.9999, "reset_time": locked_rt}
            )
            out3 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st3)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(absent_u, 1), (absent_u, 1), (absent_u, 1), (used_with_rt_u, 1)],
                    ) as mock_f3:
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stdout(out3):
                                    rc3 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc3, 0)
            self.assertEqual(mock_f3.call_count, 4)
            rec3 = json.loads(out3.getvalue().strip())
            self.assertEqual(rec3["status"], "activated")
            self.assertTrue(rec3["pools"]["3p"]["verified_active_after"])

    def test_guardrails_caps_corrupted_state_pending_escalation_and_force_limits(self) -> None:
        now_utc = dt.datetime.now(dt.timezone.utc)
        now_ep = now_utc.timestamp()
        absent_b = {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0}

        # 1) Rolling 7-day cap (12) & consecutive unverified cap (3)
        weekly_cap_state = {
            "last_probe_epoch": now_ep - 10000,
            "verified_active": True,
            "locked_reset_time": (now_utc + dt.timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "probe_epochs": [now_ep - (i + 1) * 3600 for i in range(mod.MAX_PROBES_PER_WEEK)],
            "unverified_streak": 0,
        }
        act_wc, rsn_wc, _ = mod.evaluate_bucket_activity(absent_b, now_utc, weekly_cap_state)
        self.assertTrue(act_wc)
        self.assertEqual(rsn_wc, "weekly_wakeup_cap_reached")

        unver_cap_state = {
            "last_probe_epoch": now_ep - 10000,
            "verified_active": False,
            "locked_reset_time": None,
            "probe_epochs": [now_ep - 30000, now_ep - 20000, now_ep - 10000],
            "unverified_streak": mod.MAX_UNVERIFIED_STREAK,
        }
        act_uc, rsn_uc, _ = mod.evaluate_bucket_activity(absent_b, now_utc, unver_cap_state)
        self.assertTrue(act_uc)
        self.assertEqual(rsn_uc, "unverified_wakeup_backoff")

        # After 24h, unverified_wakeup_backoff auto-recovers for a daily retry (until rolling 12/week cap)
        act_rec, rsn_rec, _ = mod.evaluate_bucket_activity(
            absent_b, now_utc + dt.timedelta(hours=25), unver_cap_state
        )
        self.assertFalse(act_rec)
        self.assertEqual(rsn_rec, "unactivated_missing_reset")

        # 2) Single-fault corrupt state.json: backs up once with visible warning; 2nd corruption within 24h halts (exit 1)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.32'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            healthy_3p_u = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {
                                        "id": "3p-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 0.8,
                                        "reset_time": (now_utc + dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    }
                                ],
                            }
                        ]
                    },
                },
            }

            st_bad = d / "st_bad"
            st_bad.mkdir()
            (st_bad / "state.json").write_text("{corrupted json", encoding="utf-8")
            # `status` (read-only) surfaces corrupted state warning without touching the file
            st_out = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_bad)}):
                with mock.patch.object(mod.platform, "system", return_value="OtherOS"):
                    with redirect_stdout(st_out):
                        self.assertEqual(mod.main(["status"]), 0)
            self.assertIn("State warning:", st_out.getvalue())
            self.assertTrue((st_bad / "state.json").exists())

            # First real run recovers by moving state.json -> state.json.corrupt with visible warning
            out_bad1 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_bad)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(healthy_3p_u, 1)):
                    with redirect_stdout(out_bad1):
                        rc_bad1 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_bad1, 0)
            rec_bad1 = json.loads(out_bad1.getvalue().strip())
            self.assertIn("backed up to state.json.corrupt", rec_bad1.get("warning", ""))
            self.assertTrue((st_bad / "state.json.corrupt").exists())

            # Second corruption within 24h must halt loudly (exit 1) and never probe
            (st_bad / "state.json").write_text("{corrupted again", encoding="utf-8")
            err_bad2 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_bad)}):
                with mock.patch.object(mod, "fetch_usage_with_retries") as mock_f_bad2:
                    with redirect_stderr(err_bad2):
                        rc_bad2 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_bad2, 1)
            mock_f_bad2.assert_not_called()
            self.assertIn("corrupted repeatedly", json.loads(err_bad2.getvalue().strip())["error"])

            # 3) Missing one target pool under `--pools all` fails loud (exit 1)
            only_gemini_u = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 0.8,
                                        "reset_time": (now_utc + dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            st_miss = d / "st_miss"
            err_miss = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_miss)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(only_gemini_u, 1)):
                    with redirect_stderr(err_miss):
                        rc_miss = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_miss, 1)
            rec_miss = json.loads(err_miss.getvalue().strip())
            self.assertEqual(rec_miss["status"], "error")
            self.assertEqual(rec_miss["pools"]["3p"]["action"], "error")

            # 4) Recently expired (<=5m) defers with explicit reason tag; stale expired (>5m) wakes proactively
            recent_expired_rt = (now_utc - dt.timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
            stale_expired_rt = (now_utc - dt.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            locked_new_rt = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
            recent_expired_u = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {
                                        "id": "3p-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 1.0,
                                        "reset_time": recent_expired_rt,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            stale_expired_u = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {
                                        "id": "3p-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 1.0,
                                        "reset_time": stale_expired_rt,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            activated_after_stale_u = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {
                                        "id": "3p-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 0.9999,
                                        "reset_time": locked_new_rt,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            st_pend = d / "st_pend"
            out_p1 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_pend)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(recent_expired_u, 1)):
                    with redirect_stdout(out_p1):
                        rc_p1 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_p1, 0)
            self.assertIn("[reset_time_expired_pending]", mod.format_record_line(json.loads(out_p1.getvalue().strip())))

            out_p2 = io.StringIO()
            ok_probe_st = ({"status": "SUCCESS", "response": "OK", "usage": {"total_tokens": 300}}, "chat_only", None)
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_pend)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(stale_expired_u, 1), (activated_after_stale_u, 1)],
                    ):
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe_st) as mock_s_st:
                                with redirect_stdout(out_p2):
                                    rc_p2 = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_p2, 0)
            self.assertEqual(mock_s_st.call_count, 1)
            rec_p2 = json.loads(out_p2.getvalue().strip())
            self.assertEqual(rec_p2["status"], "activated")
            self.assertEqual(rec_p2["pools"]["3p"]["reason"], "unactivated_expired_reset")

            # 5) --force overrides 24h unverified_wakeup_backoff, while still blocked by rolling 12/week cap
            st_cap = d / "st_cap"
            mod.atomic_write_json(st_cap / "state.json", {"pools": {"3p": unver_cap_state}})
            absent_u = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [absent_b],
                            }
                        ]
                    },
                },
            }
            out_fc = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_cap)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(absent_u, 1), (activated_after_stale_u, 1)],
                    ):
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe_st) as mock_s_fc:
                                with redirect_stdout(out_fc):
                                    rc_fc = mod.main(["run", "--force", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_fc, 0)
            self.assertEqual(mock_s_fc.call_count, 1)

            st_wcap = d / "st_wcap"
            mod.atomic_write_json(st_wcap / "state.json", {"pools": {"3p": weekly_cap_state}})
            err_wc = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_wcap)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(absent_u, 1)):
                    with mock.patch.object(mod, "send_wakeup_request") as mock_s_wc:
                        with redirect_stderr(err_wc):
                            rc_wc = mod.main(["run", "--force", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_wc, 1)
            mock_s_wc.assert_not_called()

    def test_models_header_spinner_runtime_fallback_and_maybe_sent_recheck(self) -> None:
        # 1) parse_models_output strips spinner carriage-returns, ANSI escapes, and table headers
        noisy_stdout = (
            "\r⠋ Fetching available models...\r\x1b[2Kgemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
            "ID  NAME\n"
            "MODEL  DESCRIPTION\n"
            "----  ----\n"
            "claude-sonnet-5-5-low  Claude Sonnet 5.5 (Low)\n"
            "random-unknown-junk  Some Warning\n"
        )
        parsed = mod.parse_models_output(noisy_stdout)
        ids = [m[0] for m in parsed]
        self.assertIn("gemini-4-hydrogen-low", ids)
        self.assertIn("claude-sonnet-5-5-low", ids)
        self.assertNotIn("ID", ids)
        self.assertNotIn("MODEL", ids)
        # pick_wakeup_model("3p", ...) rejects unknown non-family entries when known 3p families are absent
        with self.assertRaises(RuntimeError):
            mod.pick_wakeup_model("3p", [("random-unknown-junk", "Some Warning"), ("gemini-4-hydrogen-low", "H")])

        # 2) Runtime AGY_ERROR containing "cannot unmarshal" must NOT trigger standard fallback
        self.assertFalse(
            mod._should_fallback_to_standard(
                RuntimeError("agy exited with 1: AGY_ERROR: cannot unmarshal model response")
            )
        )

        # 3) Sibling 5h bucket exhaustion blocks weekly wakeup
        now_utc = dt.datetime.now(dt.timezone.utc)
        sib_buckets = [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0},
            {
                "id": "3p-5h",
                "window": "5h",
                "remaining_fraction": 0.0,
                "reset_time": (now_utc + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        ]
        self.assertTrue(mod._is_sibling_5h_exhausted(sib_buckets, now_utc))
        act_5h, rsn_5h, _ = mod.evaluate_bucket_activity(sib_buckets[0], now_utc, sibling_5h_exhausted=True)
        self.assertTrue(act_5h)
        self.assertEqual(rsn_5h, "five_hour_exhausted")

        # 4) Drift sub-second jitter (+0.1s) is treated as locked (<= 1.0s), NOT drifting
        t1 = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        t2_jitter = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.100Z")

        def make_u(rt: str) -> dict:
            return {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": rt}],
                            }
                        ]
                    },
                },
            }

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.32'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            st_jit = d / "st_jit"
            out_jit = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_jit)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod, "fetch_usage_with_retries", side_effect=[(make_u(t1), 1), (make_u(t2_jitter), 1)]
                    ):
                        with mock.patch.object(mod, "send_wakeup_request") as mock_s_jit:
                            with redirect_stdout(out_jit):
                                rc_jit = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_jit, 0)
            mock_s_jit.assert_not_called()
            self.assertEqual(json.loads(out_jit.getvalue().strip())["pools"]["3p"]["reason"], "reset_time_already_locked")

            # 5) Timeout (maybe_sent=True) still runs read-only post-wake recheck and self-heals state.json if locked
            st_to = d / "st_to"
            absent_u = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0}],
                            }
                        ]
                    },
                },
            }
            activated_u = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {
                                        "id": "3p-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 0.9999,
                                        "reset_time": (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            err_to = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_to)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(absent_u, 1), (activated_u, 1)],
                    ):
                        with mock.patch.object(
                            mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                        ):
                            with mock.patch.object(
                                mod, "send_wakeup_request", side_effect=subprocess.TimeoutExpired(["agy"], 90)
                            ):
                                with redirect_stderr(err_to):
                                    rc_to = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_to, 1)
            saved_to = mod.load_state_file(st_to / "state.json")
            self.assertIs(saved_to["pools"]["3p"]["verified_active"], True)
            self.assertEqual(saved_to["pools"]["3p"]["unverified_streak"], 0)
            self.assertIsNotNone(saved_to["pools"]["3p"]["locked_reset_time"])

    def test_cold_review_regressions_dual_pool_force_state_schema_and_fallback(self) -> None:
        now_utc = dt.datetime.now(dt.timezone.utc)
        now_ep = now_utc.timestamp()
        locked_rt = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        active_rt = (now_utc + dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        expired_rt = (now_utc - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # B1: generic "cannot unmarshal" must NOT trigger fallback; fallback runtime error preserves maybe_sent=True
        self.assertFalse(
            mod._should_fallback_to_standard(
                RuntimeError("agy exited with 1: cannot unmarshal model response\nAGY_ERROR: rpc error: deadline exceeded")
            )
        )
        self.assertFalse(
            mod._should_fallback_to_standard(RuntimeError("agy exited with 1: cannot unmarshal model response"))
        )

        def runner_flag_then_runtime(cmd, env, timeout_s=75, with_chat_only_agent=False):
            if with_chat_only_agent:
                raise RuntimeError("agy exited with 2: flag provided but not defined: -disable-slash-commands")
            raise RuntimeError("agy returned non-SUCCESS status: 'ERROR'")

        with self.assertRaises(mod.WakeupSendError) as ctx_ws:
            mod.send_wakeup_request("agy", "claude-sonnet-5-5-low", {}, runner=runner_flag_then_runtime)
        self.assertTrue(ctx_ws.exception.maybe_sent)

        # M3: parse_models_output splits on '\n' so '\r'-overwritten old model names are discarded
        cr_overwritten = "claude-opus-5-5-low\tOld\rclaude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)\n"
        self.assertEqual(
            mod.parse_models_output(cr_overwritten),
            [("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)")],
        )

        # M1: empty weekly bucket id raises ValueError; window="5h" is never treated as weekly even if id contains "weekly"
        with self.assertRaises(ValueError):
            mod.extract_weekly_buckets(
                {
                    "status": "SUCCESS",
                    "command": {
                        "name": "usage",
                        "data": {"groups": [{"name": "3p", "buckets": [{"id": "", "window": "weekly", "remaining_fraction": 1}]}]},
                    },
                }
            )
        with self.assertRaises(ValueError):
            mod.extract_weekly_buckets(
                {
                    "status": "SUCCESS",
                    "command": {
                        "name": "usage",
                        "data": {
                            "groups": [
                                {
                                    "name": "Claude",
                                    "buckets": [{"id": "3p-weekly", "window": "5h", "remaining_fraction": 1}],
                                }
                            ]
                        },
                    },
                }
            )

        # I4: legacy state.json with only last_probe_epoch counts toward rolling 7d budget
        legacy_state = {"last_probe_epoch": now_ep - 3600, "verified_active": True, "locked_reset_time": locked_rt}
        self.assertEqual(len(mod._recent_probe_epochs(legacy_state, now_ep)), 1)

        # I5: malformed or negative sibling 5h bucket degrades gracefully (False) instead of blocking weekly wakeup
        self.assertFalse(
            mod._is_sibling_5h_exhausted(
                [{"id": "3p-5h", "window": "5h", "remaining_fraction": -0.5, "reset_time": active_rt}], now_utc
            )
        )
        # Clear 0% exhaustion with unparseable reset_time still conservatively blocks as exhausted
        self.assertTrue(
            mod._is_sibling_5h_exhausted(
                [{"id": "3p-5h", "window": "5h", "remaining_fraction": 0.0, "reset_time": "bad-ts"}], now_utc
            )
        )

        def make_both(g_b: dict, p3_b: dict, p3_5h: dict = None) -> dict:
            p3_buckets = [p3_b] + ([p3_5h] if p3_5h is not None else [])
            return {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {"name": "Gemini Models", "buckets": [g_b]},
                            {"name": "Claude and GPT models", "buckets": p3_buckets},
                        ]
                    },
                },
            }

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.32'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            # I2: non-object root or non-object `pools` container still fails strict load_state_file,
            # while extra/unknown per-pool fields never self-lock healthy pools
            for bad_obj in (
                ["not-a-dict"],
                {"pools": "not-a-dict"},
            ):
                st_schema = d / f"st_schema_{abs(hash(json.dumps(bad_obj, sort_keys=True)))}"
                st_schema.mkdir(exist_ok=True)
                (st_schema / "state.json").write_text(json.dumps(bad_obj), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    mod.load_state_file(st_schema / "state.json")

            # I1: --force at remaining < 1.0 (0.8) STILL blocked by weekly cap, 5h exhaustion, and explicit 0.0
            st_fcap = d / "st_fcap"
            mod.atomic_write_json(
                st_fcap / "state.json",
                {
                    "pools": {
                        "3p": {
                            "last_probe_epoch": now_ep - 3600,
                            "verified_active": True,
                            "locked_reset_time": active_rt,
                            "probe_epochs": [now_ep - (i + 1) * 3600 for i in range(mod.MAX_PROBES_PER_WEEK)],
                            "unverified_streak": 0,
                        }
                    }
                },
            )
            u_active_3p = make_both(
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": active_rt},
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": active_rt},
            )
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_fcap)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(u_active_3p, 1)):
                    with mock.patch.object(mod, "send_wakeup_request") as mock_s_fcap:
                        with redirect_stderr(io.StringIO()):
                            rc_fcap = mod.main(["run", "--force", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_fcap, 1)
            mock_s_fcap.assert_not_called()

            # --force at remaining=0.8 with 5h exhausted OR explicit remaining=0.0 is blocked
            five_h_rt = (now_utc + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            u_5h_ex = make_both(
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": active_rt},
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": active_rt},
                p3_5h={"id": "3p-5h", "window": "5h", "remaining_fraction": 0.0, "reset_time": five_h_rt},
            )
            st_f5h = d / "st_f5h"
            err_f5h = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_f5h)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(u_5h_ex, 1)):
                    with mock.patch.object(mod, "send_wakeup_request") as mock_s_f5h:
                        with redirect_stderr(err_f5h):
                            rc_f5h = mod.main(["run", "--force", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_f5h, 1)
            self.assertIn("five_hour_exhausted", err_f5h.getvalue())
            mock_s_f5h.assert_not_called()

            u_zero_rem = make_both(
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": active_rt},
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.0, "reset_time": active_rt},
            )
            st_f0 = d / "st_f0"
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_f0)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(u_zero_rem, 1)):
                    with mock.patch.object(mod, "send_wakeup_request") as mock_s_f0:
                        with redirect_stderr(io.StringIO()):
                            rc_f0 = mod.main(["run", "--force", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_f0, 1)
            mock_s_f0.assert_not_called()

            # I3: unverified streak=2 must NOT reset when remaining<1.0 has expired or missing reset_time
            st_rec = d / "st_rec"
            mod.atomic_write_json(
                st_rec / "state.json",
                {
                    "pools": {
                        "3p": {
                            "last_probe_epoch": now_ep - 10000,
                            "verified_active": False,
                            "locked_reset_time": None,
                            "probe_epochs": [now_ep - 20000, now_ep - 10000],
                            "unverified_streak": 2,
                        }
                    }
                },
            )
            u_expired_used = make_both(
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": active_rt},
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.9, "reset_time": expired_rt},
            )
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_rec)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(u_expired_used, 1)):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)]), 0)
            after_rec = mod.load_state_file(st_rec / "state.json")
            self.assertEqual(after_rec["pools"]["3p"]["unverified_streak"], 2)
            self.assertIs(after_rec["pools"]["3p"]["verified_active"], False)

            # B2: dual-pool sequential: first pool times out, second pool refreshes and skips when absent -> locked_rt
            g_absent = {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1.0}
            p3_absent = {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0}
            p3_newly_locked = {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": locked_rt}
            g_activated = {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9999, "reset_time": locked_rt}

            u_both_absent = make_both(g_absent, p3_absent)
            u_3p_now_locked = make_both(g_absent, p3_newly_locked)
            u_g_activated = make_both(g_activated, p3_newly_locked)

            st_b2 = d / "st_b2"
            err_b2 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_b2)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[
                            (u_both_absent, 1),  # initial
                            (u_3p_now_locked, 1),  # pre-send refresh for 3p after gemini timeout!
                            (u_g_activated, 1),  # post-wake recheck for gemini (maybe_sent)
                        ],
                    ):
                        with mock.patch.object(
                            mod,
                            "fetch_available_models",
                            return_value=[
                                ("gemini-4-hydrogen-low", "Hydrogen Low"),
                                ("claude-sonnet-5-5-low", "Sonnet Low"),
                            ],
                        ):
                            with mock.patch.object(
                                mod, "send_wakeup_request", side_effect=subprocess.TimeoutExpired(["agy"], 90)
                            ) as mock_s_b2:
                                with redirect_stderr(err_b2):
                                    rc_b2 = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_b2, 1)
            # Only gemini attempted send; 3p skipped via shared transition verifier (absent -> now+7d)
            self.assertEqual(mock_s_b2.call_count, 1)
            rec_b2 = json.loads(err_b2.getvalue().strip())
            self.assertEqual(rec_b2["pools"]["3p"]["action"], "none")
            self.assertEqual(rec_b2["pools"]["3p"]["reason"], "reset_time_already_locked")
            saved_b2 = mod.load_state_file(st_b2 / "state.json")
            self.assertIs(saved_b2["pools"]["gemini"]["verified_active"], True)
            self.assertNotIn("3p", saved_b2["pools"])

            # I6: dual-pool post-wake recheck: gemini verified on round 1, 3p fails round 2 -> gemini stays persisted as verified
            ok_probe = ({"status": "SUCCESS", "response": "OK", "usage": {"total_tokens": 500}}, "chat_only", None)
            u_r1_partial = make_both(g_activated, p3_absent)
            st_i6 = d / "st_i6"
            err_i6 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_i6)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[
                            (u_both_absent, 1),  # initial
                            (u_both_absent, 1),  # pre-send refresh for 3p
                            (u_r1_partial, 1),   # post-wake round 1: gemini verified, 3p still absent
                            RuntimeError("round 2 blip"),  # post-wake round 2 fails
                        ],
                    ):
                        with mock.patch.object(
                            mod,
                            "fetch_available_models",
                            return_value=[
                                ("gemini-4-hydrogen-low", "Hydrogen Low"),
                                ("claude-sonnet-5-5-low", "Sonnet Low"),
                            ],
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe):
                                with redirect_stderr(err_i6):
                                    rc_i6 = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_i6, 1)
            saved_i6 = mod.load_state_file(st_i6 / "state.json")
            self.assertIs(saved_i6["pools"]["gemini"]["verified_active"], True)
            self.assertEqual(saved_i6["pools"]["gemini"]["unverified_streak"], 0)
            self.assertIs(saved_i6["pools"]["3p"]["verified_active"], False)

            # Round-2 cold-review regressions:
            # 1) B1: non-zero exit with SUCCESS JSON stdout + frontmatter warning on stderr must NOT trigger fallback
            fake_json_exit = d / "agy-json-nonzero"
            fake_json_exit.write_text(
                '#!/bin/sh\n'
                'echo \'{"status":"SUCCESS","usage":{"total_tokens":42},"response":"OK"}\'\n'
                'echo "warning: ignoring frontmatter field" >&2\n'
                'exit 1\n',
                encoding="utf-8",
            )
            fake_json_exit.chmod(0o755)
            with self.assertRaises(RuntimeError) as ctx_je:
                mod.run_agy_json([str(fake_json_exit)], env=mod.build_clean_env())
            self.assertFalse(mod._should_fallback_to_standard(ctx_je.exception))
            self.assertFalse(
                mod._should_fallback_to_standard(RuntimeError("failed to parse model response for agent quota-wakeup"))
            )
            self.assertFalse(
                mod._should_fallback_to_standard(RuntimeError("response decode error: yaml: invalid syntax"))
            )

            # 2) Partial/legacy per-pool nulls load cleanly instead of self-locking state.json
            for benign_partial in (
                {"pools": {"3p": {"last_probe_epoch": None, "unverified_streak": 2, "verified_active": False}}},
                {"pools": {"3p": {"last_probe_epoch": now_ep - 100, "probe_epochs": None}}},
                {"pools": {"3p": {"last_probe_epoch": now_ep - 100, "unverified_streak": None}}},
            ):
                p_null = d / f"null_state_{abs(hash(json.dumps(benign_partial, sort_keys=True)))}.json"
                p_null.write_text(json.dumps(benign_partial), encoding="utf-8")
                self.assertIsInstance(mod.load_state_file(p_null), dict)

            # 3) I2: --dry-run --force and real --force behave identically on natural recovery (0.8 + valid future reset)
            st_dry_force = d / "st_dry_force"
            mod.atomic_write_json(
                st_dry_force / "state.json",
                {
                    "pools": {
                        "3p": {
                            "last_probe_epoch": now_ep - 10000,
                            "verified_active": False,
                            "locked_reset_time": None,
                            "probe_epochs": [now_ep - 30000, now_ep - 20000, now_ep - 10000],
                            "unverified_streak": mod.MAX_UNVERIFIED_STREAK,
                        }
                    }
                },
            )
            out_df = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dry_force)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(u_active_3p, 1)):
                    with mock.patch.object(
                        mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                    ):
                        with redirect_stdout(out_df):
                            rc_df = mod.main(["run", "--dry-run", "--force", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_df, 0)
            self.assertEqual(json.loads(out_df.getvalue().strip())["pools"]["3p"]["action"], "dry_run_would_wake")
            # Ensure --dry-run did not mutate state.json on disk
            self.assertEqual(
                mod.load_state_file(st_dry_force / "state.json")["pools"]["3p"]["unverified_streak"],
                mod.MAX_UNVERIFIED_STREAK,
            )

            # 4) I3: non-string weekly id, conflicting 5h id in weekly window, far-future 5h reset, and "5h " padding
            for bad_weekly_b in (
                {"id": 123, "window": "weekly", "remaining_fraction": 1.0},
                {"id": ["3p-weekly"], "window": "weekly", "remaining_fraction": 1.0},
                {"id": "3p-5h", "window": "weekly", "remaining_fraction": 1.0},
            ):
                with self.assertRaises(ValueError):
                    mod.extract_weekly_buckets(
                        {
                            "status": "SUCCESS",
                            "command": {"name": "usage", "data": {"groups": [{"name": "3p", "buckets": [bad_weekly_b]}]}},
                        }
                    )
            far_5h_rt = (now_utc + dt.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.assertFalse(
                mod._is_sibling_5h_exhausted(
                    [{"id": "3p-5h", "window": "5h", "remaining_fraction": 0.5, "reset_time": far_5h_rt}], now_utc
                )
            )
            self.assertTrue(
                mod._is_sibling_5h_exhausted(
                    [{"id": "3p-5h", "window": "5h ", "remaining_fraction": 0.0, "reset_time": (now_utc + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")}],
                    now_utc,
                )
            )

            # 5) M1: real subprocess fetch_available_models preserves raw '\r' overwrites AND handles CRLF '\r\n'
            fake_models_agy = d / "agy-models-cr"
            fake_models_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "sys.stdout.buffer.write(\n"
                "    b'claude-sonnet-99-low\\tOld\\rclaude-sonnet-5-5-low\\tClaude Sonnet 5.5 (Low)\\r\\n'\n"
                "    b'gemini-4-hydrogen-low\\tGemini 4 Hydrogen (Low)\\r\\n'\n"
                ")\n",
                encoding="utf-8",
            )
            fake_models_agy.chmod(0o755)
            fetched_models = mod.fetch_available_models(str(fake_models_agy), mod.build_clean_env())
            self.assertEqual(
                fetched_models,
                [
                    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
                    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
                ],
            )

            # 6) Round-3 B1: multi-line JSON non-zero exit, frontmatter warning + HTTP 503, and signal exit never fallback
            fake_multiline_json = d / "agy-multiline-nonzero"
            fake_multiline_json.write_text(
                "#!/bin/sh\n"
                "cat <<'EOF'\n"
                "{\n"
                '  "status": "SUCCESS",\n'
                '  "usage": {"total_tokens": 42},\n'
                '  "response": "OK"\n'
                "}\n"
                "EOF\n"
                'echo "warning: ignoring frontmatter field" >&2\n'
                "exit 1\n",
                encoding="utf-8",
            )
            fake_multiline_json.chmod(0o755)
            with self.assertRaises(RuntimeError) as ctx_ml:
                mod.run_agy_json([str(fake_multiline_json)], env=mod.build_clean_env())
            self.assertFalse(mod._should_fallback_to_standard(ctx_ml.exception))

            fake_sig = d / "agy-sig"
            fake_sig.write_text('#!/bin/sh\necho "unknown frontmatter key" >&2\nexit 137\n', encoding="utf-8")
            fake_sig.chmod(0o755)
            with self.assertRaises(RuntimeError) as ctx_sig:
                mod.run_agy_json([str(fake_sig)], env=mod.build_clean_env())
            self.assertFalse(mod._should_fallback_to_standard(ctx_sig.exception))
            # Warning prefix alone does NOT veto CLI flag fallback (runtime error tokens still veto it)
            self.assertTrue(
                mod._should_fallback_to_standard(
                    RuntimeError("agy exited with 2: warning: unknown flag --disable-slash-commands")
                )
            )
            self.assertFalse(
                mod._should_fallback_to_standard(
                    RuntimeError("agy exited with 1: warning: ignoring frontmatter field\nHTTP 503 Service Unavailable")
                )
            )
            fake_mixed = d / "agy-mixed-warn-503"
            fake_mixed.write_text(
                '#!/bin/sh\necho "HTTP 503 Service Unavailable"\necho "warning: ignoring unknown flag --disable-slash-commands" >&2\nexit 1\n',
                encoding="utf-8",
            )
            fake_mixed.chmod(0o755)
            with self.assertRaises(RuntimeError) as ctx_mx:
                mod.run_agy_json([str(fake_mixed)], env=mod.build_clean_env())
            self.assertFalse(mod._should_fallback_to_standard(ctx_mx.exception))

    def test_simplification_invariants_weak_lock_rollback_description_isolation_and_ascii_stdio(self) -> None:
        now_utc = dt.datetime.now(dt.timezone.utc)
        now_ep = now_utc.timestamp()
        locked_rt = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 1) English description ("You have used 0%") must NOT veto wakeup
        desc_bucket = {
            "id": "3p-weekly",
            "window": "weekly",
            "remaining_fraction": 1.0,
            "description": "You have used 0% of your weekly quota",
        }
        act_desc, rsn_desc, _ = mod.evaluate_bucket_activity(desc_bucket, now_utc)
        self.assertFalse(act_desc)
        self.assertEqual(rsn_desc, "unactivated_missing_reset")

        # 2) Unrelated malformed weekly bucket does not crash healthy weekly pools
        mixed_payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {"name": "Broken", "buckets": [{"id": "", "window": "weekly", "remaining_fraction": 1.0}]},
                        {"name": "Conflict", "buckets": [{"id": "misc-5h", "window": "weekly", "remaining_fraction": 1.0}]},
                        {
                            "name": "Claude and GPT models",
                            "buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0}],
                        },
                    ]
                },
            },
        }
        extracted = mod.extract_weekly_buckets(mixed_payload)
        self.assertEqual([x["pool"] for x in extracted], ["3p"])

        # 3) Weak lock (verified_active=True with valid locked_reset_time & streak=1) shows zero false 2h cooldown,
        # while 3 fluke weak locks hit unverified_wakeup_backoff (24h).
        weak_lock_1 = {
            "last_probe_epoch": now_ep - 600,
            "verified_active": True,
            "locked_reset_time": locked_rt,
            "probe_epochs": [now_ep - 600],
            "unverified_streak": 1,
        }
        self.assertIsNone(mod._check_probe_budget_block(weak_lock_1, now_ep))
        weak_lock_3 = {
            **weak_lock_1,
            "probe_epochs": [now_ep - 1800, now_ep - 1200, now_ep - 600],
            "unverified_streak": 3,
        }
        self.assertEqual(mod._check_probe_budget_block(weak_lock_3, now_ep), "unverified_wakeup_backoff")

        # 4) maybe_sent=False rolls back pre-persisted pool state cleanly
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.32'\n", encoding="utf-8")
            fake_agy.chmod(0o755)
            st_rb = d / "st_rb"
            absent_u = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Claude and GPT models",
                                "buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0}],
                            }
                        ]
                    },
                },
            }
            err_rb = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_rb)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(absent_u, 1)):
                    with mock.patch.object(
                        mod, "fetch_available_models", return_value=[("claude-sonnet-5-5-low", "Sonnet Low")]
                    ):
                        with mock.patch.object(
                            mod,
                            "send_wakeup_request",
                            side_effect=mod.WakeupSendError("flag rejected locally", maybe_sent=False),
                        ):
                            with redirect_stderr(err_rb):
                                rc_rb = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_rb, 1)
            saved_rb = mod.load_state_file(st_rb / "state.json")
            self.assertNotIn("3p", saved_rb.get("pools", {}))

        # 5) Strict ASCII stdio handles Unicode text & JSON cleanly without UnicodeEncodeError
        raw_buf = io.BytesIO()
        ascii_stream = io.TextIOWrapper(raw_buf, encoding="ascii", errors="strict")
        mod._safe_print("告警：中文路径 /tmp/测试", stream=ascii_stream)
        mod._safe_print_json({"warning": "告警：中文"}, stream=ascii_stream)
        ascii_stream.flush()
        lines = raw_buf.getvalue().decode("ascii").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[1])["warning"], "告警：中文")

    def test_cold_review_p1_p2_regressions(self) -> None:
        now_utc = dt.datetime.now(dt.timezone.utc)
        locked_rt = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        active_rt = (now_utc + dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        five_h_rt = (now_utc + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # P1-4: non-fatal frontmatter warning + runtime error must NOT fallback, and fallback frontmatter warning keeps maybe_sent=True
        self.assertFalse(
            mod._should_fallback_to_standard(
                RuntimeError("agy exited with 1: warning: ignoring unknown frontmatter field\nerror: failed to save conversation")
            )
        )
        self.assertFalse(
            mod._should_fallback_to_standard(
                RuntimeError("agy exited with 1: warning: unknown frontmatter field\nerror: failed to save conversation")
            )
        )

        def runner_flag_then_fm_warn(cmd, env, timeout_s=75, with_chat_only_agent=False):
            if with_chat_only_agent:
                raise RuntimeError("agy exited with 2: flag provided but not defined: -disable-slash-commands")
            raise RuntimeError("agy exited with 1: unknown frontmatter key excludeDefaultComponents")

        with self.assertRaises(mod.WakeupSendError) as ctx_fb:
            mod.send_wakeup_request("agy", "claude-sonnet-5-5-low", {}, runner=runner_flag_then_fm_warn)
        self.assertTrue(ctx_fb.exception.maybe_sent)

        def make_usage(g_buckets, p3_buckets):
            return {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {"name": "Gemini Models", "buckets": g_buckets},
                            {"name": "Claude and GPT models", "buckets": p3_buckets},
                        ]
                    },
                },
            }

        healthy_u = make_usage(
            [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": active_rt}],
            [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.9, "reset_time": active_rt}],
        )

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho '1.5.32'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            # P1-2 & P1-3: 48h-old invalid UTF-8 state.json recovers once AND stamps backup mtime so immediate 2nd corruption halts
            st_utf = d / "st_utf"
            st_utf.mkdir()
            st_file = st_utf / "state.json"
            st_file.write_bytes(b"\xff\xfe\xfd")
            old_ts = now_utc.timestamp() - 48 * 3600
            os.utime(st_file, (old_ts, old_ts))
            out_u1 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_utf)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(healthy_u, 1)):
                    with redirect_stdout(out_u1):
                        rc_u1 = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_u1, 0)
            self.assertIn("corrupted UTF-8", json.loads(out_u1.getvalue())["warning"])

            st_file.write_text("{corrupt again", encoding="utf-8")
            err_u2 = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_utf)}):
                with mock.patch.object(mod, "fetch_usage_with_retries") as mock_u2:
                    with redirect_stderr(err_u2):
                        rc_u2 = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_u2, 1)
            mock_u2.assert_not_called()
            self.assertIn("corrupted repeatedly", json.loads(err_u2.getvalue())["error"])

            # P2-6: dirty string `unverified_streak: "bad"` in state.json heals cleanly on confirmed active quota
            st_dirty = d / "st_dirty"
            mod.atomic_write_json(
                st_dirty / "state.json",
                {"pools": {"3p": {"last_probe_epoch": now_utc.timestamp() - 600, "verified_active": True, "unverified_streak": "bad"}}},
            )
            out_d = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dirty)}):
                with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(healthy_u, 1)):
                    with redirect_stdout(out_d):
                        rc_d = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_d, 0)
            self.assertEqual(mod.load_state_file(st_dirty / "state.json")["pools"]["3p"]["unverified_streak"], 0)

            # P1-5: Mixed dual-pool (gemini absent direct + 3p near-7d drift): 2nd /usage shows gemini 5h exhausted -> skips gemini!
            rt_t1 = (now_utc + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rt_t2 = (now_utc + dt.timedelta(days=7, seconds=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
            u_mix1 = make_usage(
                [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1.0}],
                [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": rt_t1}],
            )
            u_mix2 = make_usage(
                [
                    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1.0},
                    {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.0, "reset_time": five_h_rt},
                ],
                [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": rt_t2}],
            )
            u_mix_after = make_usage(
                [
                    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1.0},
                    {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.0, "reset_time": five_h_rt},
                ],
                [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.9999, "reset_time": rt_t2}],
            )
            ok_probe = ({"status": "SUCCESS", "response": "OK", "usage": {"total_tokens": 500}}, "chat_only", None)
            st_mix = d / "st_mix"
            out_mix = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_mix)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod, "fetch_usage_with_retries", side_effect=[(u_mix1, 1), (u_mix2, 1), (u_mix_after, 1)]
                    ):
                        with mock.patch.object(
                            mod,
                            "fetch_available_models",
                            return_value=[("gemini-4-hydrogen-low", "H"), ("claude-sonnet-5-5-low", "S")],
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe) as mock_s_mix:
                                with redirect_stdout(out_mix):
                                    rc_mix = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_mix, 0)
            self.assertEqual(mock_s_mix.call_count, 1)
            self.assertEqual(mock_s_mix.call_args[0][1], "claude-sonnet-5-5-low")
            rec_mix = json.loads(out_mix.getvalue())
            self.assertEqual(rec_mix["pools"]["gemini"]["reason"], "five_hour_exhausted")

            # P2-7: Drift pre-check rejects changed bucket_id; 2nd pool pre-send refresh skips when previously drifting pool stops advancing
            u_id1 = make_usage(
                [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": active_rt}],
                [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": rt_t1}],
            )
            u_id2 = make_usage(
                [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8, "reset_time": active_rt}],
                [{"id": "3p-weekly-v2", "window": "weekly", "remaining_fraction": 1.0, "reset_time": rt_t2}],
            )
            st_bid = d / "st_bid"
            err_bid = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_bid)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(mod, "fetch_usage_with_retries", side_effect=[(u_id1, 1), (u_id2, 1)]):
                        with mock.patch.object(mod, "send_wakeup_request") as mock_s_bid:
                            with redirect_stderr(err_bid):
                                rc_bid = mod.main(["run", "--pools", "3p", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_bid, 1)
            mock_s_bid.assert_not_called()
            self.assertIn("bucket id changed", json.loads(err_bid.getvalue())["pools"]["3p"]["error"])

            u_seq1 = make_usage(
                [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1.0}],
                [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": rt_t1}],
            )
            u_seq2 = make_usage(
                [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1.0}],
                [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": rt_t2}],
            )
            # After gemini sends, 3p's reset_time stays fixed at rt_t2 (already locked!) -> must skip 3p
            u_seq_refresh = make_usage(
                [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9999, "reset_time": locked_rt}],
                [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": rt_t2}],
            )
            st_seq = d / "st_seq"
            out_seq = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_seq)}):
                with mock.patch.object(mod.time, "sleep"):
                    with mock.patch.object(
                        mod,
                        "fetch_usage_with_retries",
                        side_effect=[(u_seq1, 1), (u_seq2, 1), (u_seq_refresh, 1), (u_seq_refresh, 1)],
                    ):
                        with mock.patch.object(
                            mod,
                            "fetch_available_models",
                            return_value=[("gemini-4-hydrogen-low", "H"), ("claude-sonnet-5-5-low", "S")],
                        ):
                            with mock.patch.object(mod, "send_wakeup_request", return_value=ok_probe) as mock_s_seq:
                                with redirect_stdout(out_seq):
                                    rc_seq = mod.main(["run", "--pools", "all", "--agy-bin", str(fake_agy)])
            self.assertEqual(rc_seq, 0)
            self.assertEqual(mock_s_seq.call_count, 1)
            self.assertEqual(mock_s_seq.call_args[0][1], "gemini-4-hydrogen-low")
            self.assertEqual(json.loads(out_seq.getvalue())["pools"]["3p"]["reason"], "reset_time_already_locked")

    def test_pre_launch_setup_failure_rolls_back_budget_without_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            st_dir = d / "state"
            fake_agy = d / "agy"
            fake_agy.write_text("#!/bin/sh\necho 'agy 1.5.8'\n", encoding="utf-8")
            fake_agy.chmod(0o755)

            base_ep = 1850000000
            cur_dt = dt.datetime.fromtimestamp(base_ep, tz=dt.timezone.utc)
            usage_unact = {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 1.0,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
            with mock.patch.dict(os.environ, {"AGY_QUOTA_WAKEUP_STATE_DIR": str(st_dir)}):
                with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=float(base_ep)):
                    with mock.patch.object(mod.dt, "datetime", wraps=dt.datetime) as mock_dt:
                        mock_dt.now.return_value = cur_dt
                        with mock.patch.object(mod, "ensure_min_agy_version", return_value="1.5.8"):
                            with mock.patch.object(mod, "fetch_usage_with_retries", return_value=(usage_unact, 1)):
                                with mock.patch.object(
                                    mod, "fetch_available_models", return_value=[("gemini-4-hydrogen-low", "H")]
                                ):
                                    with mock.patch.object(
                                        mod, "write_chat_only_agent", side_effect=OSError("disk full")
                                    ):
                                        with mock.patch.object(
                                            mod.subprocess, "run", side_effect=AssertionError("must not spawn agy")
                                        ):
                                            err1 = io.StringIO()
                                            with redirect_stderr(err1):
                                                rc1 = mod.main(["run", "--pools", "gemini", "--agy-bin", str(fake_agy)])
                                    self.assertEqual(rc1, 1)
                                    rec1 = json.loads(err1.getvalue())
                                    self.assertIs(rec1["pools"]["gemini"]["probe"]["maybe_sent"], False)
                                    # Budget/cooldown rolled back: immediate next tick is still eligible to wake!
                                    out2 = io.StringIO()
                                    with redirect_stdout(out2):
                                        rc2 = mod.main(["run", "--dry-run", "--pools", "gemini", "--agy-bin", str(fake_agy)])
                                    self.assertEqual(rc2, 0)
                                    self.assertEqual(json.loads(out2.getvalue())["pools"]["gemini"]["action"], "dry_run_would_wake")


if __name__ == "__main__":
    unittest.main()
