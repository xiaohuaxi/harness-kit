#!/usr/bin/env python3
"""Unit tests for agy-statusline."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent / "agy-statusline"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def run_statusline(
    payload: str | dict | None,
    *,
    home_dir: Path,
    state_dir: Path | None = None,
    extra_env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home_dir),
    }
    if state_dir is not None:
        env["AGY_STATUSLINE_STATE_DIR"] = str(state_dir)
    if extra_env:
        env.update(extra_env)

    if payload is None:
        stdin_text = ""
    elif isinstance(payload, dict):
        stdin_text = json.dumps(payload)
    else:
        stdin_text = payload

    return subprocess.run(
        ["bash", str(SCRIPT_PATH)],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=env,
        cwd=str(cwd or home_dir),
        check=False,
    )


class AgyStatuslineTests(unittest.TestCase):
    def test_full_seven_segments_rendering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            repo_dir = home_dir / "work" / "demo"
            repo_dir.mkdir(parents=True)

            has_git = shutil.which("git") is not None
            if has_git:
                subprocess.run(
                    ["git", "init", "-b", "feat/statusline"],
                    cwd=str(repo_dir),
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "config", "user.name", "Test User"],
                    cwd=str(repo_dir),
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "config", "user.email", "test@example.invalid"],
                    cwd=str(repo_dir),
                    check=True,
                    capture_output=True,
                )
                (repo_dir / "README").write_text("hi\n", encoding="utf-8")
                subprocess.run(["git", "add", "README"], cwd=str(repo_dir), check=True, capture_output=True)
                subprocess.run(
                    ["git", "commit", "-m", "init"],
                    cwd=str(repo_dir),
                    check=True,
                    capture_output=True,
                )

            transcript = root / "transcript.jsonl"
            transcript.write_text(
                '{"source":"USER","type":"MESSAGE"}\n'
                '{"source":"SYSTEM","type":"CHECKPOINT"}\n'
                '{"source":"SYSTEM","type":"CHECKPOINT"}\n',
                encoding="utf-8",
            )

            now_utc = dt.datetime.now(dt.timezone.utc)
            g_5h_dt = now_utc + dt.timedelta(hours=2)
            g_5h_reset = g_5h_dt.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
            expected_g5h_hhmm = g_5h_dt.astimezone().strftime("%H:%M")
            payload = {
                "cwd": str(repo_dir),
                "model": {"display_name": "Claude Sonnet 4.5 (High)"},
                "context_window": {
                    "current_usage": {
                        "input_tokens": 12000,
                        "cache_creation_input_tokens": 8000,
                        "cache_read_input_tokens": 22000,
                    },
                    "context_window_size": 200000,
                    "used_percentage": 21.2,
                },
                "transcript_path": str(transcript),
                "quota": {
                    "gemini-weekly": {"used_percentage": 12.4, "reset_in_seconds": 86400 * 5.5},
                    # 2h remaining -> threshold 68%; remaining_fraction 0.28 -> 72% triggers 5h display.
                    "gemini-5h": {"remaining_fraction": 0.28, "reset_time": g_5h_reset},
                    "3p-weekly": {"remaining_fraction": 0.75, "reset_in_seconds": 86400 * 3.0},
                    "3p-5h": {"remaining_fraction": 0.5, "reset_in_seconds": 3600},
                },
                "cost": {"total_cost_usd": 0.425},
            }

            proc = run_statusline(payload, home_dir=home_dir, state_dir=state_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            # Ensure 256-color ANSI codes are emitted and model/effort keep distinct colors with a single space.
            self.assertIn("\x1b[38;5;73mSonnet 4.5\x1b[0m \x1b[38;5;108mhigh\x1b[0m", proc.stdout)
            self.assertIn("\x1b[38;5;137m", proc.stdout)

            plain = strip_ansi(proc.stdout)
            parts = plain.split(" · ")
            # Segments: cwd, model+effort, ctx, G:, C:, [git branch], cost
            self.assertEqual(parts[0], "~/work/demo")
            self.assertEqual(parts[1], "Sonnet 4.5 high")
            self.assertEqual(parts[2], "42k/200k 21% ⛁ 2")
            self.assertEqual(parts[3], f"G: 7d 12% ↻ 5.5d 5h 72% ↻ {expected_g5h_hhmm}")
            # 3P segment renders 7d only by design (no 5h item in C: segment).
            self.assertEqual(parts[4], "C: 7d 25% ↻ 3.0d")
            if has_git:
                self.assertEqual(parts[5], "feat/statusline")
                self.assertEqual(parts[6], "$0.42")
            else:
                self.assertEqual(parts[5], "$0.42")

            # Quota cache written, opt-in log NOT created by default.
            self.assertTrue((state_dir / "quota-cache.json").is_file())
            self.assertFalse((state_dir / "quota-log.jsonl").exists())

    def test_quota_cache_fallback_and_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            fixed_5h_rt = "2099-01-02T12:30:00Z"
            payload_with_quota = {
                "cwd": str(home_dir),
                "model": {"display_name": "Gemini 3.8 Flash (Medium)"},
                "quota": {
                    "gemini-weekly": {"used_percentage": 30, "reset_in_seconds": 86400 * 2},
                    "gemini-5h": {"used_percentage": 5, "reset_time": fixed_5h_rt},
                    "3p-weekly": {"used_percentage": 45, "reset_in_seconds": 86400 * 4},
                },
            }
            p1 = run_statusline(payload_with_quota, home_dir=home_dir, state_dir=state_dir)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            cache_file = state_dir / "quota-cache.json"
            self.assertTrue(cache_file.is_file())
            # Atomic write must not leave stray temp files behind.
            leftovers = [p.name for p in state_dir.iterdir() if ".tmp" in p.name]
            self.assertEqual(leftovers, [])

            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            # Relative reset_in_seconds must be persisted as absolute UTC reset_time (with optional fractional seconds).
            self.assertNotIn("reset_in_seconds", cached["gemini-weekly"])
            self.assertRegex(
                cached["gemini-weekly"]["reset_time"],
                r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?Z$",
            )
            self.assertNotIn("reset_in_seconds", cached["3p-weekly"])
            self.assertRegex(
                cached["3p-weekly"]["reset_time"],
                r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?Z$",
            )
            # Existing absolute reset_time must stay untouched.
            self.assertEqual(cached["gemini-5h"]["reset_time"], fixed_5h_rt)

            # Subsequent tick without quota falls back to quota-cache.json (low 5h stays hidden).
            payload_no_quota = {
                "cwd": str(home_dir),
                "model": {"display_name": "Gemini 3.8 Flash (Medium)"},
            }
            p2 = run_statusline(payload_no_quota, home_dir=home_dir, state_dir=state_dir)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            plain2 = strip_ansi(p2.stdout)
            self.assertEqual(plain2, "~ · 3.8 Flash medium · G: 7d 30% ↻ 2.0d · C: 7d 45% ↻ 4.0d")

            # Simulate 24h elapsed by moving cached absolute reset_time 1 day earlier: countdown must decrement.
            g_rt_str = cached["gemini-weekly"]["reset_time"]
            g_dt = dt.datetime.fromisoformat(g_rt_str.replace("Z", "+00:00"))
            cached["gemini-weekly"]["reset_time"] = (g_dt - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            cache_file.write_text(json.dumps(cached), encoding="utf-8")
            p2b = run_statusline(payload_no_quota, home_dir=home_dir, state_dir=state_dir)
            self.assertEqual(p2b.returncode, 0, p2b.stderr)
            plain2b = strip_ansi(p2b.stdout)
            self.assertIn("G: 7d 30% ↻ 1.0d", plain2b)
            self.assertIn("C: 7d 45% ↻ 4.0d", plain2b)

            # Corrupt cache file + missing quota degrades gracefully without error.
            cache_file.write_text("{corrupt", encoding="utf-8")
            p3 = run_statusline(payload_no_quota, home_dir=home_dir, state_dir=state_dir)
            self.assertEqual(p3.returncode, 0, p3.stderr)
            self.assertEqual(p3.stderr, "")
            self.assertNotIn("G:", strip_ansi(p3.stdout))

    def test_quota_log_opt_in_modes_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            payload_a = {
                "cwd": str(home_dir),
                "quota": {
                    "gemini-weekly": {"used_percentage": 10},
                    "gemini-5h": {"used_percentage": 5, "reset_time": "2099-01-02T12:30:00Z"},
                    "3p-weekly": {"used_percentage": 20},
                    "3p-5h": {"used_percentage": 15, "reset_time": "2099-01-02T13:00:00Z"},
                },
            }
            payload_b = {
                "cwd": str(home_dir),
                "quota": {
                    "gemini-weekly": {"used_percentage": 11},
                    "gemini-5h": {"used_percentage": 5, "reset_time": "2099-01-02T12:30:00Z"},
                    "3p-weekly": {"used_percentage": 20},
                    "3p-5h": {"used_percentage": 15, "reset_time": "2099-01-02T13:00:00Z"},
                },
            }

            default_log = state_dir / "quota-log.jsonl"
            for disabled_val in (None, "", "0", "false", "FALSE"):
                env = {} if disabled_val is None else {"AGY_STATUSLINE_QUOTA_LOG": disabled_val}
                proc = run_statusline(payload_a, home_dir=home_dir, state_dir=state_dir, extra_env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertFalse(default_log.exists(), f"Log should stay disabled for {disabled_val!r}")

            # Enable via "1": writes first line, deduplicates identical second call, appends on change.
            p1 = run_statusline(payload_a, home_dir=home_dir, state_dir=state_dir, extra_env={"AGY_STATUSLINE_QUOTA_LOG": "1"})
            p2 = run_statusline(payload_a, home_dir=home_dir, state_dir=state_dir, extra_env={"AGY_STATUSLINE_QUOTA_LOG": "TRUE"})
            p3 = run_statusline(payload_b, home_dir=home_dir, state_dir=state_dir, extra_env={"AGY_STATUSLINE_QUOTA_LOG": "true"})
            self.assertEqual((p1.returncode, p2.returncode, p3.returncode), (0, 0, 0))

            lines = default_log.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)
            rec1, rec2 = json.loads(lines[0]), json.loads(lines[1])
            self.assertEqual(rec1["g_7d"], 10)
            self.assertEqual(rec1["c_5h"], 15)
            self.assertIn("ts", rec1)
            self.assertEqual(rec2["g_7d"], 11)

            # Custom path with leading ~/ creates parent dirs automatically.
            custom_rel = "~/logs/nested/custom-quota.jsonl"
            p4 = run_statusline(
                payload_b,
                home_dir=home_dir,
                state_dir=state_dir,
                extra_env={"AGY_STATUSLINE_QUOTA_LOG": custom_rel},
            )
            self.assertEqual(p4.returncode, 0, p4.stderr)
            custom_file = home_dir / "logs" / "nested" / "custom-quota.jsonl"
            self.assertTrue(custom_file.is_file())
            self.assertEqual(len(custom_file.read_text(encoding="utf-8").strip().splitlines()), 1)

    def test_path_aliases_longest_prefix_and_directory_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            aliases = f"~/work/app=~/APP:~/work/app/sub=~/SUB:{root}/external/data=DATA"
            cases = [
                (str(home_dir / "work" / "app"), "~/APP"),
                (str(home_dir / "work" / "app" / "src" / "pkg"), "~/APP/src/pkg"),
                (str(home_dir / "work" / "app" / "sub"), "~/SUB"),
                (str(home_dir / "work" / "app" / "sub" / "deep"), "~/SUB/deep"),
                # Boundary guard: must NOT match ~/work/app or $HOME
                (str(home_dir / "work" / "app2"), "~/work/app2"),
                (str(home_dir / "work" / "app-other" / "x"), "~/work/app-other/x"),
                (str(root / "external" / "data" / "v1"), "DATA/v1"),
                (str(root / "external" / "data2"), str(root / "external" / "data2")),
                (str(root / "home2" / "work"), str(root / "home2" / "work")),
                (str(home_dir), "~"),
                (str(home_dir / "misc"), "~/misc"),
            ]
            for target_cwd, expected_disp in cases:
                proc = run_statusline(
                    {"cwd": target_cwd},
                    home_dir=home_dir,
                    state_dir=state_dir,
                    extra_env={"AGY_STATUSLINE_PATH_ALIASES": aliases},
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(strip_ansi(proc.stdout), expected_disp, f"cwd={target_cwd}")

    def test_transcript_checkpoint_fallback_via_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "custom-state"
            home_dir.mkdir()

            cid = "conv-12345"
            fallback_tp = state_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            fallback_tp.parent.mkdir(parents=True)
            fallback_tp.write_text(
                '{"source":"SYSTEM","type":"CHECKPOINT"}\n'
                '{"source":"USER","type":"TEXT"}\n'
                '{"source":"SYSTEM","type":"CHECKPOINT"}\n'
                '{"source":"SYSTEM","type":"CHECKPOINT"}\n',
                encoding="utf-8",
            )

            payload = {
                "cwd": str(home_dir),
                "conversation_id": cid,
                # Non-existent path simulating missing -cli segment in agy payload.
                "transcript_path": str(root / "nonexistent" / "transcript.jsonl"),
                "context_window": {
                    "total_input_tokens": 1_500_000,
                    "context_window_size": 2_000_000,
                },
            }
            proc = run_statusline(payload, home_dir=home_dir, state_dir=state_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            plain = strip_ansi(proc.stdout)
            self.assertEqual(plain, "~ · 1M/2M ⛁ 3")

    def test_empty_and_invalid_json_graceful_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            for bad_input in (None, "", "{not-valid-json", "null", "[1, 2, 3]"):
                proc = run_statusline(bad_input, home_dir=home_dir, state_dir=state_dir, cwd=home_dir)
                self.assertEqual(proc.returncode, 0, f"input={bad_input!r}, stderr={proc.stderr!r}")
                self.assertEqual(proc.stderr, "")
                self.assertEqual(strip_ansi(proc.stdout), "~")

    def test_unexpected_field_types_graceful_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            weird_payload = {
                "cwd": 123,
                "workspace": {"current_dir": ["not", "a", "str"]},
                "model": {"display_name": 456, "id": {"nested": True}, "effort": 789},
                "effort": {"level": 999},
                "transcript_path": 321,
                "conversation_id": 654,
                "context_window": {
                    "current_usage": {
                        "input_tokens": "bad",
                        "cache_creation_input_tokens": {"x": 1},
                        "cache_read_input_tokens": True,
                    },
                    "total_input_tokens": "nope",
                    "context_window_size": "200k",
                    "used_percentage": "NaN%",
                },
                "cost": {"total_cost_usd": "free"},
            }
            proc = run_statusline(weird_payload, home_dir=home_dir, state_dir=state_dir, cwd=home_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            self.assertEqual(strip_ansi(proc.stdout), "~")

    def test_effort_variants_and_model_prefix_stripping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            p1 = run_statusline(
                {"cwd": str(home_dir), "model": {"id": "GPT 5.4"}, "effort": {"level": "xhigh"}},
                home_dir=home_dir,
                state_dir=state_dir,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertEqual(strip_ansi(p1.stdout), "~ · 5.4 xhigh")
            self.assertIn("\x1b[38;5;73m5.4\x1b[0m \x1b[38;5;108mxhigh\x1b[0m", p1.stdout)

            p2 = run_statusline(
                {"cwd": str(home_dir), "model": {"display_name": "Gemini 4 Carbon", "effort": "low"}},
                home_dir=home_dir,
                state_dir=state_dir,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertEqual(strip_ansi(p2.stdout), "~ · 4 Carbon low")

            # Model-only and effort-only must not emit stray spaces or separators.
            p3 = run_statusline(
                {"cwd": str(home_dir), "model": {"display_name": "Gemini 4 Neon"}},
                home_dir=home_dir,
                state_dir=state_dir,
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            self.assertEqual(strip_ansi(p3.stdout), "~ · 4 Neon")
            self.assertIn("\x1b[38;5;73m4 Neon\x1b[0m", p3.stdout)

            p4 = run_statusline(
                {"cwd": str(home_dir), "effort": {"level": "high"}},
                home_dir=home_dir,
                state_dir=state_dir,
            )
            self.assertEqual(p4.returncode, 0, p4.stderr)
            self.assertEqual(strip_ansi(p4.stdout), "~ · high")
            self.assertIn("\x1b[38;5;108mhigh\x1b[0m", p4.stdout)

            # Surrounding whitespace in effort is trimmed; blank model.effort falls back to next source.
            p5 = run_statusline(
                {"cwd": str(home_dir), "model": {"display_name": "Gemini 4 Neon", "effort": "  high  "}},
                home_dir=home_dir,
                state_dir=state_dir,
            )
            self.assertEqual(strip_ansi(p5.stdout), "~ · 4 Neon high")

            p6 = run_statusline(
                {"cwd": str(home_dir), "model": {"display_name": "Gemini 4 Neon (Medium)", "effort": "   "}},
                home_dir=home_dir,
                state_dir=state_dir,
            )
            self.assertEqual(strip_ansi(p6.stdout), "~ · 4 Neon medium")

    def test_auto_compact_override_formats_and_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            base_payload = {
                "cwd": str(home_dir),
                "context_window": {
                    "current_usage": {
                        "input_tokens": 24_611,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 200_000,
                    },
                    "context_window_size": 1_048_576,
                    "used_percentage": 21.42,
                },
            }

            cases = [
                # Exact integer token count
                ("350000", "~ · 224k/350k 64%"),
                # K / M shorthands (case-insensitive, surrounding whitespace)
                (" 350k ", "~ · 224k/350k 64%"),
                ("800K", "~ · 224k/800k 28%"),
                ("0.5M", "~ · 224k/500k 45%"),
                ("0.5m", "~ · 224k/500k 45%"),
                # Percentage (floor(1048576 * 50 / 100) = 524288 -> 524k, 224611/524288 = 42.84% -> 43%)
                ("50%", "~ · 224k/524k 43%"),
                # Equal to model window keeps payload percentage without alteration
                ("1048576", "~ · 224k/1M 21%"),
                ("100%", "~ · 224k/1M 21%"),
            ]
            for override_val, expected in cases:
                proc = run_statusline(
                    base_payload,
                    home_dir=home_dir,
                    state_dir=state_dir,
                    extra_env={"AGY_CLI_AUTO_COMPACT_OVERRIDE": override_val},
                )
                self.assertEqual(proc.returncode, 0, f"override={override_val!r}: {proc.stderr}")
                self.assertEqual(strip_ansi(proc.stdout), expected, f"override={override_val!r}")

            # Exceeding model's context_window_size (e.g. 128K GPT-OSS with 350000) falls back to model window.
            small_window_payload = {
                "cwd": str(home_dir),
                "context_window": {
                    "current_usage": {"input_tokens": 65_536},
                    "context_window_size": 131_072,
                    "used_percentage": 50.0,
                },
            }
            p_small = run_statusline(
                small_window_payload,
                home_dir=home_dir,
                state_dir=state_dir,
                extra_env={"AGY_CLI_AUTO_COMPACT_OVERRIDE": "350000"},
            )
            self.assertEqual(p_small.returncode, 0, p_small.stderr)
            self.assertEqual(strip_ansi(p_small.stdout), "~ · 65k/131k 50%")

            # Used exceeding override right before compaction still renders cleanly (e.g. 100%).
            near_compact_payload = {
                "cwd": str(home_dir),
                "context_window": {
                    "current_usage": {"input_tokens": 351_268},
                    "context_window_size": 1_048_576,
                    "used_percentage": 33.5,
                },
            }
            p_near = run_statusline(
                near_compact_payload,
                home_dir=home_dir,
                state_dir=state_dir,
                extra_env={"AGY_CLI_AUTO_COMPACT_OVERRIDE": "350000"},
            )
            self.assertEqual(p_near.returncode, 0, p_near.stderr)
            self.assertEqual(strip_ansi(p_near.stdout), "~ · 351k/350k 100%")

            # Invalid / out-of-range values gracefully fall back to payload context_window_size & used_percentage.
            for bad_override in (
                "",
                "   ",
                "0",
                "-350000",
                "+350000",
                "0%",
                "101%",
                "350.5",
                "1e5",
                "abc",
                "9999999999",
                "50\n%",
                "５０%",
                "５００k",
                "9" * 5000,
                ("9" * 5000) + "k",
            ):
                proc = run_statusline(
                    base_payload,
                    home_dir=home_dir,
                    state_dir=state_dir,
                    extra_env={"AGY_CLI_AUTO_COMPACT_OVERRIDE": bad_override},
                )
                self.assertEqual(proc.returncode, 0, f"bad_override={bad_override!r}: {proc.stderr}")
                self.assertEqual(strip_ansi(proc.stdout), "~ · 224k/1M 21%", f"bad_override={bad_override!r}")

            # Unknown context_window_size (0) must NOT fabricate a denominator from override.
            unknown_window_payload = {
                "cwd": str(home_dir),
                "context_window": {
                    "current_usage": {"input_tokens": 10_000},
                    "context_window_size": 0,
                },
            }
            p_unknown = run_statusline(
                unknown_window_payload,
                home_dir=home_dir,
                state_dir=state_dir,
                extra_env={"AGY_CLI_AUTO_COMPACT_OVERRIDE": "350000"},
            )
            self.assertEqual(p_unknown.returncode, 0, p_unknown.stderr)
            self.assertEqual(strip_ansi(p_unknown.stdout), "~")

    def test_parse_iso_dt_full_branch_coverage(self) -> None:
        # Extract the inline Python `parse_iso_dt` implementation from agy-statusline so we can
        # test every RFC 3339 / sentinel / overflow branch directly across Python 3.9+ and 3.15+.
        script_src = SCRIPT_PATH.read_text(encoding="utf-8")
        m = re.search(r"python3(?: -I)? -c '\n(.*?)\n' <<< \"\$input\"\)", script_src, re.DOTALL)
        self.assertIsNotNone(m)
        assert m is not None
        py_src = m.group(1)
        cutoff = py_src.index("\ndef as_str(")
        ns: dict = {}
        exec(py_src[:cutoff], ns)
        parse_iso_dt = ns["parse_iso_dt"]

        # Valid RFC 3339 variants: nanos, 1/2/3/6-digit fractional seconds, compact/colon tz, t/space/naive
        valid_cases = [
            ("2026-11-25T02:02:41Z", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-25t02:02:41z", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-25 02:02:41", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-25T02:02:41.5Z", dt.datetime(2026, 11, 25, 2, 2, 41, 500000, tzinfo=dt.timezone.utc)),
            ("2026-11-25T02:02:41.12Z", dt.datetime(2026, 11, 25, 2, 2, 41, 120000, tzinfo=dt.timezone.utc)),
            ("2026-11-25T02:02:41.123456789Z", dt.datetime(2026, 11, 25, 2, 2, 41, 123456, tzinfo=dt.timezone.utc)),
            ("2026-11-25T10:02:41+0800", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-24T18:32:41-0730", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("2026-11-25T10:02:41+08:00", dt.datetime(2026, 11, 25, 2, 2, 41, tzinfo=dt.timezone.utc)),
            ("1970-01-02T00:00:01Z", dt.datetime(1970, 1, 2, 0, 0, 1, tzinfo=dt.timezone.utc)),
        ]
        for raw, expected_utc in valid_cases:
            res = parse_iso_dt(raw)
            self.assertIsNotNone(res, f"raw={raw!r}")
            assert res is not None
            self.assertEqual(res.astimezone(dt.timezone.utc), expected_utc, f"raw={raw!r}")

        # Zero sentinels, underflow/overflow boundaries, and malformed inputs all return None
        none_cases = [
            None,
            123,
            "",
            "   ",
            "1970-01-01T00:00:00Z",
            "1970-01-01T08:00:00+08:00",
            "1969-12-31T19:00:00-05:00",
            "1970-01-02T00:00:00Z",
            "0001-01-01T00:00:00Z",
            "0001-01-01T00:00:00+08:00",
            "0002-01-01T00:00:00+08:00",
            "9999-12-31T23:59:59-08:00",
            "2026-02-30T00:00:00Z",
            "2026-11-25T24:00:00Z",
            "2026-11-25T02:02:41+25:00",
            "2026-11-25T02:02:41+08:60",
            "2026-11-25  02:02:41Z",
            "2026-11-25T02:02:41Z garbage",
            "２０２６-11-25T02:02:41Z",
        ]
        for raw in none_cases:
            self.assertIsNone(parse_iso_dt(raw), f"expected None for {raw!r}")

    def test_zero_reset_sentinel_and_unified_fallback_live_cache_and_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            # 1) Sentinel timestamps across 7d and 5h buckets (with reset_in_seconds=0 or positive) hide ↻,
            #    apply unknown-reset 5h heuristic (64% hidden, 65% shown without ↻),
            #    and write empty g_reset / c_reset to quota-log.jsonl.
            for sentinel_rt in (
                "1970-01-01T00:00:00Z",
                "1970-01-01T08:00:00+08:00",
                "0001-01-01T00:00:00Z",
                "0001-01-01T00:00:00+08:00",
            ):
                cur_state = state_dir / re.sub(r"[^A-Za-z0-9]+", "_", sentinel_rt)
                payload = {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"remaining_fraction": 1.0, "reset_time": sentinel_rt, "reset_in_seconds": 0},
                        # 64% < 65% unknown-reset threshold -> hidden on screen despite positive reset_in_seconds,
                        # while still recorded in quota-log.jsonl with empty g_reset.
                        "gemini-5h": {"remaining_fraction": 0.36, "reset_time": sentinel_rt, "reset_in_seconds": 3600},
                        "3p-weekly": {"remaining_fraction": 1.0, "reset_time": sentinel_rt, "reset_in_seconds": 0},
                        "3p-5h": {"remaining_fraction": 0.8, "reset_time": sentinel_rt, "reset_in_seconds": 0},
                    },
                }
                p_live = run_statusline(
                    payload,
                    home_dir=home_dir,
                    state_dir=cur_state,
                    extra_env={"AGY_STATUSLINE_QUOTA_LOG": "1"},
                )
                self.assertEqual(p_live.returncode, 0, p_live.stderr)
                plain_live = strip_ansi(p_live.stdout)
                self.assertEqual(plain_live, "~ · G: 7d 0% · C: 7d 0%", f"sentinel={sentinel_rt!r}")
                self.assertNotIn("↻", plain_live)

                # Cache reload on subsequent quota-less tick matches live rendering exactly.
                p_cached = run_statusline({"cwd": str(home_dir)}, home_dir=home_dir, state_dir=cur_state)
                self.assertEqual(p_cached.returncode, 0, p_cached.stderr)
                self.assertEqual(strip_ansi(p_cached.stdout), plain_live, f"cached sentinel={sentinel_rt!r}")

                # Verify quota-log.jsonl recorded the hidden 5h buckets with empty reset strings.
                log_file = cur_state / "quota-log.jsonl"
                self.assertTrue(log_file.is_file(), f"log missing for {sentinel_rt!r}")
                lines = log_file.read_text(encoding="utf-8").strip().splitlines()
                self.assertEqual(len(lines), 1)
                rec = json.loads(lines[0])
                self.assertEqual(rec["g_7d"], 0)
                self.assertEqual(rec["g_5h"], 64)
                self.assertEqual(rec["g_reset"], "")
                self.assertEqual(rec["c_7d"], 0)
                self.assertEqual(rec["c_5h"], 20)
                self.assertEqual(rec["c_reset"], "")

                # At 65% with sentinel reset_time (+ positive reset_in_seconds), shows 5h 65% without ↻.
                payload_65 = {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"remaining_fraction": 1.0, "reset_time": sentinel_rt, "reset_in_seconds": 0},
                        "gemini-5h": {"remaining_fraction": 0.35, "reset_time": sentinel_rt, "reset_in_seconds": 3600},
                        "3p-weekly": {"remaining_fraction": 1.0, "reset_time": sentinel_rt, "reset_in_seconds": 0},
                    },
                }
                p_65 = run_statusline(payload_65, home_dir=home_dir, state_dir=cur_state)
                self.assertEqual(p_65.returncode, 0, p_65.stderr)
                self.assertEqual(strip_ansi(p_65.stdout), "~ · G: 7d 0% 5h 65% · C: 7d 0%", f"sentinel65={sentinel_rt!r}")
                p_65_cached = run_statusline({"cwd": str(home_dir)}, home_dir=home_dir, state_dir=cur_state)
                self.assertEqual(strip_ansi(p_65_cached.stdout), "~ · G: 7d 0% 5h 65% · C: 7d 0%")

            # 2) Non-empty invalid reset_time + positive reset_in_seconds: live & cache BOTH treat reset as unknown
            st_invalid_rt = state_dir / "invalid_rt"
            payload_invalid_rt = {
                "cwd": str(home_dir),
                "quota": {
                    "gemini-weekly": {"used_percentage": 15, "reset_time": "not-a-timestamp", "reset_in_seconds": 86400 * 3},
                    "gemini-5h": {"used_percentage": 65, "reset_time": "not-a-timestamp", "reset_in_seconds": 3600},
                    "3p-weekly": {"used_percentage": 25, "reset_time": "2026-02-30T00:00:00Z", "reset_in_seconds": 86400 * 2},
                },
            }
            p_inv_live = run_statusline(payload_invalid_rt, home_dir=home_dir, state_dir=st_invalid_rt)
            self.assertEqual(p_inv_live.returncode, 0, p_inv_live.stderr)
            self.assertEqual(strip_ansi(p_inv_live.stdout), "~ · G: 7d 15% 5h 65% · C: 7d 25%")

            p_inv_cached = run_statusline({"cwd": str(home_dir)}, home_dir=home_dir, state_dir=st_invalid_rt)
            self.assertEqual(p_inv_cached.returncode, 0, p_inv_cached.stderr)
            self.assertEqual(strip_ansi(p_inv_cached.stdout), "~ · G: 7d 15% 5h 65% · C: 7d 25%")

            # 3) Missing reset_time with non-positive / boolean / non-finite reset_in_seconds treats reset as unknown
            for idx, bad_secs in enumerate((0, -10, True, False, "NaN", "inf")):
                st_bad = state_dir / f"bad_secs_{idx}"
                payload_bad_low = {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"used_percentage": 5, "reset_in_seconds": bad_secs},
                        "gemini-5h": {"used_percentage": 64, "reset_in_seconds": bad_secs},
                    },
                }
                p_bad_low = run_statusline(payload_bad_low, home_dir=home_dir, state_dir=st_bad)
                self.assertEqual(p_bad_low.returncode, 0, p_bad_low.stderr)
                self.assertEqual(strip_ansi(p_bad_low.stdout), "~ · G: 7d 5%", f"bad_secs_low={bad_secs!r}")
                p_bad_low_cached = run_statusline({"cwd": str(home_dir)}, home_dir=home_dir, state_dir=st_bad)
                self.assertEqual(strip_ansi(p_bad_low_cached.stdout), "~ · G: 7d 5%", f"cached bad_secs_low={bad_secs!r}")

                payload_bad_high = {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"used_percentage": 5, "reset_in_seconds": bad_secs},
                        "gemini-5h": {"used_percentage": 65, "reset_in_seconds": bad_secs},
                    },
                }
                p_bad_high = run_statusline(payload_bad_high, home_dir=home_dir, state_dir=st_bad)
                self.assertEqual(p_bad_high.returncode, 0, p_bad_high.stderr)
                self.assertEqual(strip_ansi(p_bad_high.stdout), "~ · G: 7d 5% 5h 65%", f"bad_secs_high={bad_secs!r}")
                p_bad_high_cached = run_statusline({"cwd": str(home_dir)}, home_dir=home_dir, state_dir=st_bad)
                self.assertEqual(strip_ansi(p_bad_high_cached.stdout), "~ · G: 7d 5% 5h 65%", f"cached bad_secs_high={bad_secs!r}")

    def _load_inline_helpers(self) -> dict:
        script_src = SCRIPT_PATH.read_text(encoding="utf-8")
        m = re.search(r"python3(?: -I)? -c '\n(.*?)\n' <<< \"\$input\"\)", script_src, re.DOTALL)
        self.assertIsNotNone(m)
        assert m is not None
        py_src = m.group(1)
        cutoff = py_src.index("\n# ── Main execution")
        ns: dict = {}
        exec(py_src[:cutoff], ns)
        return ns

    def test_5h_heuristic_exact_thresholds_rounding_and_expiry(self) -> None:
        ns = self._load_inline_helpers()
        evaluate_5h_display = ns["evaluate_5h_display"]
        parse_bucket = ns["parse_bucket"]
        normalize_quota_for_cache = ns["normalize_quota_for_cache"]

        tz = dt.timezone(dt.timedelta(hours=8))
        now_dt = dt.datetime(2026, 12, 7, 23, 30, 0, tzinfo=tz)

        # Exact threshold table: (remaining_seconds, min_pct_to_show)
        # Note: 23:30 + >=30m crosses midnight; display must always be pure HH:MM without MM-DD.
        table = [
            (21600, 50),  # 6h (>5h): clamped to 50%, target 05:30 next day
            (18000, 50),  # 5h
            (14400, 56),  # 4h
            (10800, 62),  # 3h
            (9000, 65),   # 2.5h
            (7200, 68),   # 2h
            (3600, 74),   # 1h
            (1800, 77),   # 30m
            (1, 80),      # 1s before expiry
        ]
        for rem_secs, min_pct in table:
            reset_dt = now_dt + dt.timedelta(seconds=rem_secs)
            expected_hhmm = reset_dt.strftime("%H:%M")
            show_low, disp_low = evaluate_5h_display(min_pct - 1, reset_dt, now_dt, has_7d=True)
            self.assertEqual((show_low, disp_low), (False, ""), f"rem={rem_secs}s pct={min_pct - 1}")
            show_eq, disp_eq = evaluate_5h_display(min_pct, reset_dt, now_dt, has_7d=True)
            self.assertEqual((show_eq, disp_eq), (True, expected_hhmm), f"rem={rem_secs}s pct={min_pct}")

        # 3h ± 1s unrounded threshold check: 3h-1s -> 62% hidden, 63% shown; 3h+1s -> 62% shown, 61% hidden.
        rt_3h_minus = now_dt + dt.timedelta(seconds=10799)
        self.assertEqual(evaluate_5h_display(62, rt_3h_minus, now_dt, has_7d=True), (False, ""))
        self.assertEqual(evaluate_5h_display(63, rt_3h_minus, now_dt, has_7d=True), (True, rt_3h_minus.strftime("%H:%M")))
        rt_3h_plus = now_dt + dt.timedelta(seconds=10801)
        self.assertEqual(evaluate_5h_display(61, rt_3h_plus, now_dt, has_7d=True), (False, ""))
        self.assertEqual(evaluate_5h_display(62, rt_3h_plus, now_dt, has_7d=True), (True, rt_3h_plus.strftime("%H:%M")))

        # 30min remaining at 70% stays quiet.
        self.assertEqual(evaluate_5h_display(70, now_dt + dt.timedelta(minutes=30), now_dt, has_7d=True), (False, ""))

        # Expiry priority: 1s before (shown), exact 0s (hidden), 1s after (hidden), overnight (hidden).
        # Even when has_7d=False, confirmed expired 5h stays hidden.
        for has_7d in (True, False):
            rt_before = now_dt + dt.timedelta(seconds=1)
            self.assertEqual(
                evaluate_5h_display(85, rt_before, now_dt, has_7d=has_7d),
                (True, rt_before.strftime("%H:%M")),
                f"1s before has_7d={has_7d}",
            )
            self.assertEqual(evaluate_5h_display(100, now_dt, now_dt, has_7d=has_7d), (False, ""))
            self.assertEqual(
                evaluate_5h_display(100, now_dt - dt.timedelta(seconds=1), now_dt, has_7d=has_7d),
                (False, ""),
            )
            self.assertEqual(
                evaluate_5h_display(85, now_dt - dt.timedelta(hours=12), now_dt, has_7d=has_7d),
                (False, ""),
            )

        # Unknown reset time: has_7d=True -> 64 hidden, 65 shown without clock; has_7d=False -> 0% shown without clock.
        self.assertEqual(evaluate_5h_display(64, None, now_dt, has_7d=True), (False, ""))
        self.assertEqual(evaluate_5h_display(65, None, now_dt, has_7d=True), (True, ""))
        self.assertEqual(evaluate_5h_display(0, None, now_dt, has_7d=False), (True, ""))
        self.assertEqual(evaluate_5h_display(None, now_dt + dt.timedelta(hours=2), now_dt, has_7d=False), (False, ""))

        # Python round (.5 half-to-even) on used_percentage and remaining_fraction drives threshold decision.
        rt_3h = (now_dt + dt.timedelta(hours=3)).isoformat()
        for bucket, expected_pct, expected_show in (
            ({"used_percentage": 61.5, "reset_time": rt_3h}, 62, True),   # round(61.5) == 62 >= 62
            ({"used_percentage": 61.4, "reset_time": rt_3h}, 61, False),  # round(61.4) == 61 < 62
            ({"used_percentage": 62.5, "reset_time": rt_3h}, 62, True),   # round(62.5) == 62 >= 62
            ({"remaining_fraction": 0.384, "reset_time": rt_3h}, 62, True),   # 61.6 -> 62
            ({"remaining_fraction": 0.386, "reset_time": rt_3h}, 61, False),  # 61.4 -> 61
            ({"used_percentage": True, "reset_time": rt_3h}, None, False),
        ):
            pct, rdt = parse_bucket(bucket)
            self.assertEqual(pct, expected_pct, f"bucket={bucket!r}")
            show, _ = evaluate_5h_display(pct, rdt, now_dt, has_7d=True)
            self.assertEqual(show, expected_show, f"bucket={bucket!r}")

        # Relative reset_in_seconds normalization preserves sub-second precision, midnight crossing,
        # and does not drift when clock advances; legacy unanchored cache returns reset_dt=None.
        now_ts = now_dt.timestamp()
        for secs in (0.5, 65.0, 3600.0):
            norm = normalize_quota_for_cache(
                {"gemini-5h": {"used_percentage": 85, "reset_in_seconds": secs}},
                now_ts,
            )
            self.assertNotIn("reset_in_seconds", norm["gemini-5h"])
            pct, rdt = parse_bucket(norm["gemini-5h"])
            self.assertEqual(pct, 85)
            self.assertIsNotNone(rdt)
            assert rdt is not None
            # At same now_dt -> shown with pure HH:MM.
            show_now, hhmm_now = evaluate_5h_display(pct, rdt, now_dt, has_7d=True)
            self.assertEqual((show_now, hhmm_now), (True, rdt.strftime("%H:%M")))
            self.assertRegex(hhmm_now, r"^\d{2}:\d{2}$")
            # Advance clock past secs -> hidden immediately (no drift).
            later_dt = now_dt + dt.timedelta(seconds=secs + 0.1)
            self.assertEqual(evaluate_5h_display(pct, rdt, later_dt, has_7d=True), (False, ""))

        # Legacy unanchored cache entry (only reset_in_seconds) does not revive countdown.
        legacy_pct, legacy_rdt = parse_bucket({"used_percentage": 64, "reset_in_seconds": 14400})
        self.assertEqual((legacy_pct, legacy_rdt), (64, None))
        self.assertEqual(evaluate_5h_display(legacy_pct, legacy_rdt, now_dt, has_7d=True), (False, ""))

        # Fail-open fallback: unexpected runtime errors in heuristic surface 5h (and HH:MM if formattable)
        # so anomalies are immediately visible instead of silently hidden.
        naive_reset = dt.datetime(2026, 12, 8, 0, 35, 0)  # naive vs aware now_dt raises TypeError on subtraction
        self.assertEqual(evaluate_5h_display(5, naive_reset, now_dt, has_7d=True), (True, "00:35"))

        class _BrokenReset:
            def __sub__(self, _other):
                raise RuntimeError("boom")

            def strftime(self, _fmt):
                raise RuntimeError("fmt boom")

        self.assertEqual(evaluate_5h_display(5, _BrokenReset(), now_dt, has_7d=True), (True, ""))

        class _NanDelta:
            def total_seconds(self):
                return float("nan")

        class _NanReset:
            def __sub__(self, _other):
                return _NanDelta()

            def strftime(self, _fmt):
                return "23:45"

        self.assertEqual(evaluate_5h_display(5, _NanReset(), now_dt, has_7d=True), (True, "23:45"))

        # Invalid/non-numeric pct values must never surface bogus output.
        for bad_pct in (None, True, False, "50", float("nan"), float("inf")):
            self.assertEqual(evaluate_5h_display(bad_pct, now_dt + dt.timedelta(hours=2), now_dt, has_7d=True), (False, ""))

        # Explicit reset_error=True forces fail-open even for low usage when pct is valid.
        self.assertEqual(evaluate_5h_display(5, None, now_dt, has_7d=True, reset_error=True), (True, ""))
        self.assertEqual(evaluate_5h_display(None, None, now_dt, has_7d=True, reset_error=True), (False, ""))

        # Exhaustive parse_bucket, format_7d_reset, and format_log_reset branches.
        format_7d_reset = ns["format_7d_reset"]
        format_log_reset = ns["format_log_reset"]
        self.assertEqual(parse_bucket("not-a-dict"), (None, None))
        for bad_val in (True, False, "nan", "inf", "abc"):
            self.assertEqual(parse_bucket({"used_percentage": bad_val}), (None, None))
            self.assertEqual(parse_bucket({"remaining_fraction": bad_val}), (None, None))
        # Broken datetime objects in format_7d_reset / format_log_reset degrade cleanly without raising.
        self.assertEqual(format_7d_reset(_BrokenReset(), now_dt), "")
        self.assertEqual(format_7d_reset(_NanReset(), now_dt), "")
        self.assertEqual(format_log_reset(_BrokenReset(), now_dt), "")
        self.assertEqual(format_log_reset(None, now_dt), "")

        # normalize_quota_for_cache preserves non-dict entries and handles overflow gracefully.
        norm_misc = normalize_quota_for_cache(
            {"meta": "v1", "huge": {"used_percentage": 10, "reset_in_seconds": 1e30}},
            now_ts,
        )
        self.assertEqual(norm_misc["meta"], "v1")
        self.assertNotIn("reset_time", norm_misc["huge"])

    def test_end_to_end_fail_open_on_live_overflow_and_broken_reset_dt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            # 1) Plain JSON live payload with overflow reset_in_seconds (1e30) + low 5% usage:
            #    must fail-open and surface "5h 5%" so the conversion anomaly is visible.
            p_overflow = run_statusline(
                {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"used_percentage": 20, "reset_in_seconds": 86400 * 3},
                        "gemini-5h": {"used_percentage": 5, "reset_in_seconds": 1e30},
                    },
                },
                home_dir=home_dir,
                state_dir=state_dir / "overflow",
            )
            self.assertEqual(p_overflow.returncode, 0, p_overflow.stderr)
            self.assertEqual(p_overflow.stderr, "")
            self.assertEqual(strip_ansi(p_overflow.stdout), "~ · G: 7d 20% ↻ 3.0d 5h 5%")

            # 2) Fault-injection through full script pipeline: even if a broken reset_dt raises
            #    on subtraction / .date(), final statusline output MUST still render 5h 5% (with
            #    ↻ 00:35 when strftime works, or without ↻ when strftime also fails), and broken
            #    7d reset_dt must not block 5h rendering — both with logging OFF and ON.
            script_src = SCRIPT_PATH.read_text(encoding="utf-8")
            for mode, expected_tail in (
                ("sub_fails_fmt_ok", "G: 7d 20% 5h 5% ↻ 00:35"),
                ("sub_and_fmt_fail", "G: 7d 20% 5h 5%"),
            ):
                strftime_body = (
                    'return "00:35"'
                    if mode == "sub_fails_fmt_ok"
                    else 'raise RuntimeError("fault fmt")'
                )
                inject = (
                    "class _FaultDt:\n"
                    '    def __sub__(self, _o): raise TypeError("fault sub")\n'
                    '    def date(self): raise AttributeError("fault date")\n'
                    f"    def strftime(self, _f): {strftime_body}\n"
                    "def parse_iso_dt(_rt): return _FaultDt()\n"
                )
                patched = script_src.replace(
                    "# ── Main execution ───────────────────────────────────────────────────────────",
                    inject + "# ── Main execution ───────────────────────────────────────────────────────────",
                )
                patched_script = root / f"patched_{mode}.sh"
                patched_script.write_text(patched, encoding="utf-8")
                for log_flag in ("0", "1"):
                    st_dir = state_dir / f"fault_{mode}_log{log_flag}"
                    proc = subprocess.run(
                        ["bash", str(patched_script)],
                        input=json.dumps(
                            {
                                "cwd": str(home_dir),
                                "quota": {
                                    "gemini-weekly": {"used_percentage": 20, "reset_time": "2099-01-01T00:00:00Z"},
                                    "gemini-5h": {"used_percentage": 5, "reset_time": "2099-01-01T00:00:00Z"},
                                },
                            }
                        ),
                        text=True,
                        capture_output=True,
                        env={
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "HOME": str(home_dir),
                            "AGY_STATUSLINE_STATE_DIR": str(st_dir),
                            "AGY_STATUSLINE_QUOTA_LOG": log_flag,
                        },
                        cwd=str(home_dir),
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, f"mode={mode} log={log_flag} stderr={proc.stderr}")
                    self.assertEqual(proc.stderr, "")
                    self.assertEqual(
                        strip_ansi(proc.stdout),
                        f"~ · {expected_tail}",
                        f"mode={mode} log={log_flag}",
                    )

    def test_isolated_python_ignores_cwd_shadow_modules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            work_dir = home_dir / "shadow-test"
            work_dir.mkdir(parents=True)
            (work_dir / "json.py").write_text('raise RuntimeError("shadowed stdlib json")\n', encoding="utf-8")

            proc = run_statusline(
                {"cwd": str(work_dir), "model": {"display_name": "Gemini 4 Neon (High)"}},
                home_dir=home_dir,
                state_dir=state_dir,
                cwd=work_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            self.assertEqual(strip_ansi(proc.stdout), "~/shadow-test · 4 Neon high")

    def test_5h_heuristic_end_to_end_buckets_expiry_and_legacy_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            now_utc = dt.datetime.now(dt.timezone.utc)
            rt_2h = (now_utc + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            hhmm_2h = (now_utc + dt.timedelta(hours=2)).astimezone().strftime("%H:%M")
            rt_expired = (now_utc - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rt_tomorrow = (now_utc + dt.timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%SZ")
            hhmm_tomorrow = (now_utc + dt.timedelta(hours=26)).astimezone().strftime("%H:%M")

            # 1) 7d=0 + low 5h -> 5h hidden, G: still shows 7d 0%.
            p1 = run_statusline(
                {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"used_percentage": 0, "reset_in_seconds": 86400 * 5},
                        "gemini-5h": {"used_percentage": 10, "reset_time": rt_2h},
                    },
                },
                home_dir=home_dir,
                state_dir=state_dir / "s1",
            )
            self.assertEqual(strip_ansi(p1.stdout), "~ · G: 7d 0% ↻ 5.0d")

            # 2) Valid expired absolute reset_time + positive reset_in_seconds -> expired wins, hides 5h even at 95%.
            p2 = run_statusline(
                {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"used_percentage": 40, "reset_in_seconds": 86400 * 3},
                        "gemini-5h": {"used_percentage": 95, "reset_time": rt_expired, "reset_in_seconds": 14400},
                    },
                },
                home_dir=home_dir,
                state_dir=state_dir / "s2",
            )
            self.assertEqual(strip_ansi(p2.stdout), "~ · G: 7d 40% ↻ 3.0d")

            # 3) Missing g_7d: valid non-expired g_5h=0 shows G: 5h 0% ↻ HH:MM; unknown reset omits ↻; expired hides G: completely.
            p3a = run_statusline(
                {"cwd": str(home_dir), "quota": {"gemini-5h": {"used_percentage": 0, "reset_time": rt_2h}}},
                home_dir=home_dir,
                state_dir=state_dir / "s3a",
            )
            self.assertEqual(strip_ansi(p3a.stdout), f"~ · G: 5h 0% ↻ {hhmm_2h}")

            p3b = run_statusline(
                {"cwd": str(home_dir), "quota": {"gemini-5h": {"used_percentage": 0}}},
                home_dir=home_dir,
                state_dir=state_dir / "s3b",
            )
            self.assertEqual(strip_ansi(p3b.stdout), "~ · G: 5h 0%")

            p3c = run_statusline(
                {"cwd": str(home_dir), "quota": {"gemini-5h": {"used_percentage": 95, "reset_time": rt_expired}}},
                home_dir=home_dir,
                state_dir=state_dir / "s3c",
            )
            self.assertEqual(strip_ansi(p3c.stdout), "~")

            # 4) Only 3P 5h present (no 3P 7d, no Gemini) -> no G:, no C:, no stray separator.
            p4 = run_statusline(
                {"cwd": str(home_dir), "quota": {"3p-5h": {"used_percentage": 90, "reset_time": rt_2h}}},
                home_dir=home_dir,
                state_dir=state_dir / "s4",
            )
            self.assertEqual(strip_ansi(p4.stdout), "~")

            # 5) Reset > 5h away (cross-day): threshold caps at 50%, UI displays pure HH:MM without MM-DD.
            p5_low = run_statusline(
                {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"used_percentage": 20},
                        "gemini-5h": {"used_percentage": 49, "reset_time": rt_tomorrow},
                    },
                },
                home_dir=home_dir,
                state_dir=state_dir / "s5a",
            )
            self.assertEqual(strip_ansi(p5_low.stdout), "~ · G: 7d 20%")

            p5_hit = run_statusline(
                {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"used_percentage": 20},
                        "gemini-5h": {"used_percentage": 50, "reset_time": rt_tomorrow},
                    },
                },
                home_dir=home_dir,
                state_dir=state_dir / "s5b",
            )
            self.assertEqual(strip_ansi(p5_hit.stdout), f"~ · G: 7d 20% 5h 50% ↻ {hhmm_tomorrow}")

            # 6) Legacy unanchored quota-cache.json (only reset_in_seconds) must NOT revive countdown.
            st_legacy = state_dir / "legacy"
            st_legacy.mkdir(parents=True)
            (st_legacy / "quota-cache.json").write_text(
                json.dumps(
                    {
                        "gemini-weekly": {"used_percentage": 15},
                        "gemini-5h": {"used_percentage": 64, "reset_in_seconds": 18000},
                    }
                ),
                encoding="utf-8",
            )
            p_leg_64 = run_statusline({"cwd": str(home_dir)}, home_dir=home_dir, state_dir=st_legacy)
            self.assertEqual(strip_ansi(p_leg_64.stdout), "~ · G: 7d 15%")

            (st_legacy / "quota-cache.json").write_text(
                json.dumps(
                    {
                        "gemini-weekly": {"used_percentage": 15},
                        "gemini-5h": {"used_percentage": 65, "reset_in_seconds": 18000},
                    }
                ),
                encoding="utf-8",
            )
            p_leg_65 = run_statusline({"cwd": str(home_dir)}, home_dir=home_dir, state_dir=st_legacy)
            self.assertEqual(strip_ansi(p_leg_65.stdout), "~ · G: 7d 15% 5h 65%")

            # 7) Blank reset_time (with no reset_in_seconds) applies unknown-reset 64%/65% boundary cleanly.
            for pct_val, expected_out in ((64, "~ · G: 7d 15%"), (65, "~ · G: 7d 15% 5h 65%")):
                p_blank = run_statusline(
                    {
                        "cwd": str(home_dir),
                        "quota": {
                            "gemini-weekly": {"used_percentage": 15},
                            "gemini-5h": {"used_percentage": pct_val, "reset_time": "   "},
                        },
                    },
                    home_dir=home_dir,
                    state_dir=state_dir / f"blank_{pct_val}",
                )
                self.assertEqual(strip_ansi(p_blank.stdout), expected_out)

            # 8) Live relative reset_in_seconds and immediate cache reload render identically.
            st_rel = state_dir / "rel_live_cache"
            p_rel_live = run_statusline(
                {
                    "cwd": str(home_dir),
                    "quota": {
                        "gemini-weekly": {"used_percentage": 20, "reset_in_seconds": 86400 * 3},
                        "gemini-5h": {"used_percentage": 60, "reset_in_seconds": 14400},
                    },
                },
                home_dir=home_dir,
                state_dir=st_rel,
            )
            p_rel_cache = run_statusline({"cwd": str(home_dir)}, home_dir=home_dir, state_dir=st_rel)
            plain_rel_live = strip_ansi(p_rel_live.stdout)
            plain_rel_cache = strip_ansi(p_rel_cache.stdout)
            self.assertEqual(plain_rel_live, plain_rel_cache)
            self.assertRegex(plain_rel_live, r"^~ · G: 7d 20% ↻ 3\.0d 5h 60% ↻ \d{2}:\d{2}$")

    def test_quota_log_midnight_dedup_and_expiry_stability(self) -> None:
        ns = self._load_inline_helpers()
        format_log_reset = ns["format_log_reset"]
        quota_log_changed = ns["quota_log_changed"]

        tz = dt.timezone(dt.timedelta(hours=8))
        target_reset = dt.datetime(2026, 12, 8, 0, 35, 0, tzinfo=tz)

        # Same snapshot across live (23:55) -> midnight (00:05) -> expired (01:00) -> next-day stale cache (12-09 09:00)
        t1 = dt.datetime(2026, 12, 7, 23, 55, 0, tzinfo=tz)
        t2 = dt.datetime(2026, 12, 8, 0, 5, 0, tzinfo=tz)
        t3 = dt.datetime(2026, 12, 8, 1, 0, 0, tzinfo=tz)
        t4 = dt.datetime(2026, 12, 9, 9, 0, 0, tzinfo=tz)

        rec1 = {
            "g_7d": 30,
            "g_5h": 62,
            "g_reset": format_log_reset(target_reset, t1),  # "12-08 00:35"
            "c_7d": 50,
            "c_5h": 10,
            "c_reset": "",
        }
        self.assertEqual(rec1["g_reset"], "12-08 00:35")
        prev = {"ts": t1.strftime("%Y-%m-%dT%H:%M:%S%z"), **rec1}

        for cur_dt, expected_fmt in (
            (t2, "00:35"),
            (t3, "00:35"),
            (t4, "12-08 00:35"),
        ):
            rec = {**rec1, "g_reset": format_log_reset(target_reset, cur_dt)}
            self.assertEqual(rec["g_reset"], expected_fmt)
            self.assertFalse(
                quota_log_changed(prev, rec, cur_dt.strftime("%Y-%m-%dT%H:%M:%S%z")),
                f"Spurious log line at {cur_dt.isoformat()}",
            )

        # Different day with the SAME HH:MM (2026-12-08 00:15 vs 2026-12-09 00:15) MUST append a new line.
        day1_ts = dt.datetime(2026, 12, 8, 0, 1, 0, tzinfo=tz)
        day2_ts = dt.datetime(2026, 12, 9, 0, 1, 0, tzinfo=tz)
        prev_day1 = {
            "ts": day1_ts.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "g_7d": 30,
            "g_5h": 10,
            "g_reset": "00:15",
            "c_7d": 50,
            "c_5h": 0,
            "c_reset": "",
        }
        rec_day2 = {
            "g_7d": 30,
            "g_5h": 10,
            "g_reset": "00:15",
            "c_7d": 50,
            "c_5h": 0,
            "c_reset": "",
        }
        self.assertTrue(quota_log_changed(prev_day1, rec_day2, day2_ts.strftime("%Y-%m-%dT%H:%M:%S%z")))

        # Year boundary crossing (Dec 31 23:55 "01-01 00:35" -> Jan 1 00:05 "00:35") deduplicates cleanly.
        nye_prev = {
            "ts": "2026-12-31T23:55:00+0800",
            "g_7d": 10,
            "g_5h": 20,
            "g_reset": "01-01 00:35",
            "c_7d": 0,
            "c_5h": 0,
            "c_reset": "",
        }
        nyd_rec = {
            "g_7d": 10,
            "g_5h": 20,
            "g_reset": "00:35",
            "c_7d": 0,
            "c_5h": 0,
            "c_reset": "",
        }
        self.assertFalse(quota_log_changed(nye_prev, nyd_rec, "2027-01-01T00:05:00+0800"))

        # canonical_log_reset fallback branches: invalid ts date (ValueError), empty/non-string, malformed reset.
        canonical_log_reset = ns["canonical_log_reset"]
        self.assertEqual(canonical_log_reset("00:35", "2026-02-30T00:05:00+0800"), "00:35")
        self.assertEqual(canonical_log_reset("00:35", "bad"), "00:35")
        self.assertEqual(canonical_log_reset(None, "2026-12-08T00:05:00+0800"), "")
        self.assertEqual(canonical_log_reset("weird", "2026-12-08T00:05:00+0800"), "weird")
        self.assertTrue(quota_log_changed({}, nyd_rec, "2027-01-01T00:05:00+0800"))

        # Concurrent invocations with identical snapshot deduplicate cleanly under file locking.
        with tempfile.TemporaryDirectory() as td_conc:
            root_c = Path(td_conc).resolve()
            home_c = root_c / "home"
            state_c = root_c / "state"
            home_c.mkdir()
            conc_payload = json.dumps(
                {
                    "cwd": str(home_c),
                    "quota": {
                        "gemini-weekly": {"used_percentage": 18},
                        "gemini-5h": {"used_percentage": 9, "reset_time": "2099-01-02T12:30:00Z"},
                    },
                }
            )
            env_c = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home_c),
                "AGY_STATUSLINE_STATE_DIR": str(state_c),
                "AGY_STATUSLINE_QUOTA_LOG": "1",
            }
            procs = [
                subprocess.Popen(
                    ["bash", str(SCRIPT_PATH)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env_c,
                    cwd=str(home_c),
                )
                for _ in range(8)
            ]
            for p in procs:
                _out, err = p.communicate(conc_payload)
                self.assertEqual(p.returncode, 0, err)
            conc_lines = (state_c / "quota-log.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(conc_lines), 1)

        # End-to-end: low 5h hidden on screen still logs full g_5h/g_reset/c_5h/c_reset and deduplicates on cache hit.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home_dir = root / "home"
            state_dir = root / "state"
            home_dir.mkdir()

            future_dt = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)
            payload = {
                "cwd": str(home_dir),
                "quota": {
                    "gemini-weekly": {"used_percentage": 12},
                    "gemini-5h": {"used_percentage": 5, "reset_time": future_dt.strftime("%Y-%m-%dT%H:%M:%SZ")},
                    "3p-weekly": {"used_percentage": 22},
                    "3p-5h": {"used_percentage": 15, "reset_time": future_dt.strftime("%Y-%m-%dT%H:%M:%SZ")},
                },
            }
            p_live = run_statusline(
                payload, home_dir=home_dir, state_dir=state_dir, extra_env={"AGY_STATUSLINE_QUOTA_LOG": "1"}
            )
            self.assertEqual(strip_ansi(p_live.stdout), "~ · G: 7d 12% · C: 7d 22%")
            # Cache reload (empty quota) keeps log at 1 line.
            p_cache = run_statusline(
                {"cwd": str(home_dir)},
                home_dir=home_dir,
                state_dir=state_dir,
                extra_env={"AGY_STATUSLINE_QUOTA_LOG": "1"},
            )
            self.assertEqual(strip_ansi(p_cache.stdout), "~ · G: 7d 12% · C: 7d 22%")
            log_lines = (state_dir / "quota-log.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(log_lines), 1)
            logged = json.loads(log_lines[0])
            self.assertEqual(logged["g_5h"], 5)
            self.assertEqual(logged["c_5h"], 15)
            self.assertNotEqual(logged["g_reset"], "")
            self.assertNotEqual(logged["c_reset"], "")


if __name__ == "__main__":
    unittest.main()
