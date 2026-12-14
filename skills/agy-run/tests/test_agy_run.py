#!/usr/bin/env python3
"""Offline unit & integration tests for agy_core and agy_run (ACP v1 over stdio)."""

import ast
import errno
import io
import json
import os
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
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
REPO_ROOT = TESTS_DIR.parents[2]
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(TESTS_DIR))

import agy_core as core  # noqa: E402
import agy_run  # noqa: E402
import fake_agy as fa  # noqa: E402


class PipeStdin(io.StringIO):
    def isatty(self):
        return False


class TtyStdin(io.StringIO):
    def isatty(self):
        return True


def _encode_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def write_fake_db_calls(home, session_id, records, wal=False):
    """Write protobuf-framed ``run_command`` records into fake SQLite store."""
    conv_dir = Path(home) / ".gemini" / "antigravity-cli" / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    target = conv_dir / (f"{session_id}.db-wal" if wal else f"{session_id}.db")
    chunks = [b"SQLite format 3\x00"]
    for call_id, cmd, bypass in records:
        payload = {"CommandLine": cmd}
        if bypass is not None:
            payload["BypassSandbox"] = bypass
        raw_json = json.dumps(payload).encode("utf-8")
        chunks.append(
            call_id.encode("ascii")
            + b"\x12\x0brun_command\x1a"
            + _encode_varint(len(raw_json))
            + raw_json
        )
    target.write_bytes(b"\x00\xff".join(chunks))


class BaseTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="agy-run-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.home = str(self.root / "home")
        self.work = str(self.root / "work")
        self.state = str(self.root / "state")
        Path(self.home).mkdir()
        Path(self.work).mkdir()
        self.agents_dir = Path(self.home) / ".gemini" / "config" / "agents"
        agy_run.write_agent_files(self.agents_dir)
        self.fake = fa.FakeAgy(self.home)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": self.home,
                "XDG_STATE_HOME": self.state,
                "PATH": self.fake.path_env(),
                "GEMINI_API_KEY": "must-not-leak",
                "AGY_LLM_GATEWAY_URL": "https://leak.invalid",
            },
            clear=False,
        )
        self.env_patch.start()
        for _marker in core.ACTIVE_MARKERS:
            os.environ.pop(_marker, None)
        os.environ.pop("AGY_RUN_STATE_DIR", None)
        os.environ.pop("AGY_BIN", None)
        self.addCleanup(self.env_patch.stop)

    def invoke(self, argv, stdin_text=None, tty=False):
        out, err = io.StringIO(), io.StringIO()
        stdin = TtyStdin() if tty else PipeStdin(stdin_text or "")
        code = agy_run.main(argv, stdin=stdin, stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def parse_meta(self, err_text):
        lines = [l for l in err_text.splitlines() if l.startswith(agy_run.META_PREFIX)]
        self.assertTrue(lines, f"no {agy_run.META_PREFIX} in stderr:\n{err_text}")
        return json.loads(lines[-1][len(agy_run.META_PREFIX):])

    def saved_session(self, sid):
        p = agy_run.state_dir() / "conversations" / f"{sid}.json"
        return json.loads(p.read_text(encoding="utf-8"))


class ModelAndEffortResolutionTests(unittest.TestCase):
    def test_short_aliases_and_full_slugs(self):
        opts = fa.DEFAULT_CONFIG_OPTIONS
        self.assertEqual(("gemini-4-carbon", None), core.match_acp_model(None, opts))
        self.assertEqual(("gemini-4-neon", None), core.match_acp_model("neon", opts))
        self.assertEqual(("gemini-4-carbon", None), core.match_acp_model("carbon", opts))
        self.assertEqual(("gemini-4-hydrogen", None), core.match_acp_model("hydrogen", opts))
        self.assertEqual(("gemini-pro-orchestrator", None), core.match_acp_model("orchestrator", opts))
        self.assertEqual(
            ("gemini-pro-orchestrator-neon", None),
            core.match_acp_model("orchestrator-neon", opts),
        )
        self.assertEqual(
            ("gemini-pro-orchestrator-argon", None),
            core.match_acp_model("orchestrator-argon", opts),
        )
        self.assertEqual(
            ("gemini-pro-orchestrator-argon", None),
            core.match_acp_model("gemini-pro-orchestrator-argon", opts),
        )
        self.assertEqual(("claude-opus-5-5", None), core.match_acp_model("claude-opus-5-5", opts))
        self.assertEqual(("claude-sonnet-5-5", None), core.match_acp_model("claude-sonnet-5-5", opts))
        self.assertEqual(("claude-opus-5-5", None), core.match_acp_model("opus", opts))
        self.assertEqual(("claude-sonnet-5-5", None), core.match_acp_model("sonnet", opts))
        self.assertEqual(("claude-opus-5-5", "high"), core.match_acp_model("opus-high", opts))
        self.assertEqual(("claude-sonnet-5-5", "low"), core.match_acp_model("sonnet-low", opts))
        self.assertEqual(
            ("gemini-4-hydrogen", "xhigh"),
            core.match_acp_model("gemini-4-hydrogen-xhigh", opts),
        )
        self.assertEqual(("gemini-4-carbon", "high"), core.match_acp_model("carbon-high", opts))
        self.assertEqual(("gemini-4-neon", "high"), core.match_acp_model("neon-high", opts))

        for bad in ("nonexistent-model", "claude", "5", "5-5", "opus-5", "sonnet-5", "4-neon", "opus-high-low"):
            with self.subTest(requested=bad):
                with self.assertRaisesRegex(core.AgyError, r"unknown model"):
                    core.match_acp_model(bad, opts)

        single_claude_opts = [
            {
                "id": "model",
                "currentValue": "claude-opus-5-5",
                "options": [{"value": "claude-opus-5-5"}],
            }
        ]
        for bad_num in ("5", "5-5", "claude"):
            with self.subTest(single_requested=bad_num):
                with self.assertRaisesRegex(core.AgyError, r"unknown model"):
                    core.match_acp_model(bad_num, single_claude_opts)

    def test_short_alias_does_not_fallback_to_orchestrator_variant(self):
        opts = fa.DEFAULT_CONFIG_OPTIONS
        for bad in ("argon", "argon-high"):
            with self.subTest(requested=bad):
                with self.assertRaisesRegex(core.AgyError, r"unknown model"):
                    core.match_acp_model(bad, opts)

        # Explicit orchestrator requests and base aliases continue to resolve cleanly.
        self.assertEqual(
            ("gemini-pro-orchestrator-argon", None),
            core.match_acp_model("orchestrator-argon", opts),
        )
        self.assertEqual(
            ("gemini-pro-orchestrator-argon", "high"),
            core.match_acp_model("orchestrator-argon-high", opts),
        )
        self.assertEqual(
            ("gemini-pro-orchestrator-argon", None),
            core.match_acp_model("gemini-pro-orchestrator-argon", opts),
        )
        self.assertEqual(
            ("gemini-pro-orchestrator", None),
            core.match_acp_model("orchestrator", opts),
        )
        self.assertEqual(("gemini-4-neon", None), core.match_acp_model("neon", opts))
        self.assertEqual(("gemini-4-carbon", None), core.match_acp_model("carbon", opts))
        self.assertEqual(("gemini-4-hydrogen", None), core.match_acp_model("hydrogen", opts))

        # Non-standalone token containing "orchestrator" must not unlock orchestrator candidates,
        # and retiring another base family also must not fall back to its orchestrator variant.
        retired_neon_opts = [
            {
                "id": "model",
                "currentValue": "gemini-4-carbon",
                "options": [
                    {"value": "gemini-4-carbon"},
                    {"value": "gemini-pro-orchestrator-neon"},
                    {"value": "gemini-pro-orchestrator-argon"},
                    {"value": "gemini-pro-orchestrator-myorchestrator-argon"},
                ],
            }
        ]
        for bad in ("neon", "neon-high", "myorchestrator-argon"):
            with self.subTest(requested=bad):
                with self.assertRaisesRegex(core.AgyError, r"unknown model"):
                    core.match_acp_model(bad, retired_neon_opts)
        self.assertEqual(
            ("gemini-pro-orchestrator-neon", None),
            core.match_acp_model("orchestrator-neon", retired_neon_opts),
        )

    def test_version_tuple_prefers_highest_semver(self):
        opts = [
            {
                "id": "model",
                "currentValue": "gemini-3.8-hydrogen",
                "options": [
                    {"value": "gemini-3.8-hydrogen"},
                    {"value": "gemini-4.10-hydrogen"},
                    {"value": "gemini-4.2-hydrogen"},
                    {"value": "gemini-4-10-neon"},
                    {"value": "gemini-5-2-neon"},
                    {"value": "claude-opus-4-6"},
                    {"value": "claude-opus-5-10"},
                    {"value": "claude-opus-5-5"},
                    {"value": "gemini-4-nova"},
                    {"value": "claude-nova-5-5"},
                    {"value": "gemini-pro-orchestrator-vega"},
                    {"value": "claude-orchestrator-vega-5"},
                    {"value": "gemini-pro-orchestrator"},
                    {"value": "claude-orchestrator-5"},
                    {"value": "claude-sonnet-5-5"},
                    {"value": "vendor-sonnet-high-4"},
                ],
            }
        ]
        self.assertEqual(("gemini-4.10-hydrogen", None), core.match_acp_model("hydrogen", opts))
        self.assertEqual(("gemini-5-2-neon", None), core.match_acp_model("neon", opts))
        self.assertEqual(("claude-opus-5-10", None), core.match_acp_model("opus", opts))
        for amb in ("nova", "orchestrator-vega", "orchestrator", "orchestrator-high", "sonnet-high"):
            with self.subTest(ambiguous=amb):
                with self.assertRaisesRegex(core.AgyError, r"ambiguous"):
                    core.match_acp_model(amb, opts)

        tie_opts = [
            {
                "id": "model",
                "currentValue": "claude-opus-5-5",
                "options": [{"value": "claude-opus-5-5"}, {"value": "claude-opus-5.5"}],
            }
        ]
        with self.assertRaisesRegex(core.AgyError, r"ambiguous"):
            core.match_acp_model("opus", tie_opts)
        for partial in ("opus-5", "opus-5-high"):
            with self.subTest(partial=partial):
                with self.assertRaisesRegex(core.AgyError, r"unknown model"):
                    core.match_acp_model(partial, tie_opts)

        alnum_opts = [
            {
                "id": "model",
                "currentValue": "openai-gpt-4o",
                "options": [{"value": "openai-gpt-4o"}, {"value": "openai-4-gpt-4o"}],
            }
        ]
        self.assertEqual(("openai-4-gpt-4o", None), core.match_acp_model("gpt-4o", alnum_opts))
        self.assertEqual(("openai-4-gpt-4o", "high"), core.match_acp_model("gpt-4o-high", alnum_opts))
        unver_alnum_opts = [
            {
                "id": "model",
                "currentValue": "openai-gpt-4o",
                "options": [{"value": "openai-gpt-4o"}],
            }
        ]
        self.assertEqual(("openai-gpt-4o", None), core.match_acp_model("gpt-4o", unver_alnum_opts))
        self.assertEqual(("openai-gpt-4o", "high"), core.match_acp_model("gpt-4o-high", unver_alnum_opts))

    def test_effort_validation_and_orchestrator_omission(self):
        opts = fa.DEFAULT_CONFIG_OPTIONS
        self.assertEqual("medium", core.match_acp_effort("gemini-4-carbon", None, False, opts))
        self.assertEqual("high", core.match_acp_effort("gemini-4-carbon", "high", True, opts))
        with self.assertRaises(core.AgyError):
            core.match_acp_effort("gemini-4-carbon", "xhigh", True, opts)

        no_tl = [opts[0]]
        self.assertIsNone(core.match_acp_effort("gemini-pro-orchestrator", None, False, no_tl))
        with self.assertRaises(core.AgyError):
            core.match_acp_effort("gemini-pro-orchestrator", "high", True, no_tl)


def _has_deployed_agents_mapping():
    if os.environ.get("AGY_CHECK_DEPLOYED_AGENTS") == "1":
        return True
    links = REPO_ROOT / "deploy" / "links.tsv"
    if not links.is_file():
        return False
    for raw in links.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        src = line.split("\t", 1)[0].strip()
        if src == "gemini/agents":
            return True
    return False


class AgentFilesAndDefinitionsTests(unittest.TestCase):
    def test_agent_definitions_structure_and_tool_permissions(self):
        expected = agy_run.agent_definitions()
        self.assertEqual(
            {
                "agy-readonly.md",
                "agy-readonly-rules.md",
                "agy-write.md",
                "agy-write-rules.md",
                "agy-yolo.md",
                "agy-yolo-rules.md",
            },
            set(expected),
        )

        for fname, text in expected.items():
            fm = core.parse_agent_frontmatter(text)
            self.assertFalse(fm["subagent"])
            is_rules = fname.endswith("-rules.md")
            self.assertEqual(is_rules, fm["inheritCustomizations"])
            self.assertEqual(not is_rules, fm["excludeDefaultComponents"])

        # read-only must have zero file-write tools; only yolo gets generate_image
        self.assertFalse(
            set(agy_run.allowed_names(agy_run.MODES["read-only"]["tools"]))
            & set(core.ACTION_TOOLS["write_file"])
        )
        self.assertNotIn("generate_image", agy_run.MODES["read-only"]["tools"])
        self.assertNotIn("generate_image", agy_run.MODES["workspace-write"]["tools"])
        self.assertIn("generate_image", agy_run.MODES["danger-full-access"]["tools"])

    def test_deployed_gemini_agents_match_definitions_exactly(self):
        if not _has_deployed_agents_mapping():
            self.skipTest("no repo deploy/links.tsv gemini/agents mapping in this checkout")
        agents_dir = REPO_ROOT / "gemini" / "agents"
        self.assertTrue(agents_dir.is_dir(), f"expected {agents_dir} to exist when mapped in deploy/links.tsv")
        expected = agy_run.agent_definitions()
        actual_files = {p.name: p.read_text(encoding="utf-8") for p in agents_dir.glob("*.md")}
        self.assertEqual(expected, actual_files)


class CliAndTurnExecutionTests(BaseTestCase):
    def test_help_shows_session_id_file_and_hides_legacy_aliases(self):
        help_text = agy_run.build_parser().format_help()
        self.assertIn("--session-id-file", help_text)
        self.assertNotIn("--thread-id-file", help_text)
        self.assertNotIn("--conversation-file", help_text)

    def test_cli_mutual_exclusions_and_input_modes(self):
        code, _, err = self.invoke(["--resume", fa.new_id(), "--steer", fa.new_id(), "hi"])
        self.assertEqual(2, code)
        self.assertIn("Cannot use --resume and --steer together", err)

        code, _, err = self.invoke(["--write", "--yolo", "hi"])
        self.assertEqual(2, code)
        self.assertIn("Cannot combine --sandbox, --write, and --yolo", err)

        code, _, err = self.invoke(["--timeout", "0", "hi"])
        self.assertEqual(2, code)

        pf = self.root / "prompt.md"
        pf.write_text("from prompt file\n", encoding="utf-8")
        code, _, err = self.invoke(["--prompt-file", str(pf), "positional"])
        self.assertEqual(2, code)

        code, _, err = self.invoke(["-C", self.work], tty=True)
        self.assertEqual(1, code)
        self.assertIn("Provide a task argument", err)

    def test_default_readonly_turn_and_resume_with_legacy_id_flag_fallback(self):
        sid = fa.new_id()
        self.fake.queue(response="Turn 1 conclusion", session_id=sid)
        sid_file = self.root / "s1.sid"
        out_file = self.root / "s1.out"
        pf = self.root / "p1.md"
        pf.write_text("inspect repo", encoding="utf-8")

        # Exercise hidden --thread-id-file alias as well
        code, out, err = self.invoke([
            "-m", "hydrogen",
            "-e", "low",
            "-C", self.work,
            "--thread-id-file", str(sid_file),
            "-o", str(out_file),
            "--prompt-file", str(pf),
        ])
        self.assertEqual(0, code, err)
        self.assertEqual("Turn 1 conclusion\n", out)
        self.assertEqual("Turn 1 conclusion\n", out_file.read_text(encoding="utf-8"))
        self.assertEqual(sid, sid_file.read_text(encoding="utf-8").strip())
        self.assertIn(f"AGY_SESSION_ID={sid}", err)

        meta = self.parse_meta(err)
        self.assertEqual(sid, meta["session_id"])
        self.assertEqual("gemini-4-hydrogen", meta["model"])
        self.assertEqual("low", meta["effort"])
        self.assertEqual("read-only", meta["sandbox"])
        self.assertTrue(meta["rules"])

        call = self.fake.calls()[0]
        self.assertEqual(["acp", "--agent", "agy-readonly-rules", "--dangerously-skip-permissions", "--sandbox"], call["argv"])
        self.assertNotIn("GEMINI_API_KEY", call["env_keys"])
        self.assertNotIn("AGY_LLM_GATEWAY_URL", call["env_keys"])
        self.assertEqual("1", call["env"][core.DELEGATE_MARKER])
        self.assertEqual("/dev/null", call["env"]["GIT_CONFIG_GLOBAL"])

        # Resume via session-id file without repeating -C/-m/-e
        self.fake.queue(response="Turn 2 conclusion")
        code2, out2, err2 = self.invoke(["--resume", str(sid_file), "follow up question"])
        self.assertEqual(0, code2, err2)
        self.assertEqual("Turn 2 conclusion\n", out2)
        meta2 = self.parse_meta(err2)
        self.assertEqual("gemini-4-hydrogen", meta2["model"])
        self.assertEqual("low", meta2["effort"])
        rpcs2 = self.fake.calls()[1]["rpcs"]
        self.assertTrue(any(r.get("method") == "session/resume" and r["params"]["sessionId"] == sid for r in rpcs2))

    def test_orchestrator_model_skips_effort_unless_explicit(self):
        self.fake.queue(response="Orch reply")
        code, out, err = self.invoke(["-m", "orchestrator", "-C", self.work, "--no-rules", "plan this"])
        self.assertEqual(0, code, err)
        meta = self.parse_meta(err)
        self.assertEqual("gemini-pro-orchestrator", meta["model"])
        self.assertIsNone(meta["effort"])

        self.fake.queue(response="never")
        code2, _, err2 = self.invoke(["-m", "orchestrator", "-e", "high", "-C", self.work, "plan"])
        self.assertEqual(1, code2)
        self.assertIn("does not support --effort", err2)


class SteerAndBackgroundDrainTests(BaseTestCase):
    def test_live_mid_turn_steer_via_unix_socket(self):
        # Also test >95-byte XDG_STATE_HOME fallback to /tmp/agy-run-<uid>/
        long_state = self.root / ("very_long_state_segment_" * 5)
        sid = fa.new_id()
        self.fake.queue(
            response="Stale initial reply",
            steered_response="Fresh steered reply!",
            session_id=sid,
            wait_for_steer=True,
        )
        sid_file = self.root / "active.sid"
        result_box = {}

        def run_main_turn():
            out, err = io.StringIO(), io.StringIO()
            env = dict(os.environ, XDG_STATE_HOME=str(long_state))
            rc = agy_run.main(
                ["-C", self.work, "--no-rules", "--session-id-file", str(sid_file), "initial slow prompt"],
                stdin=PipeStdin(""),
                stdout=out,
                stderr=err,
                environment=env,
            )
            result_box["rc"] = rc
            result_box["out"] = out.getvalue()
            result_box["err"] = err.getvalue()

        t = threading.Thread(target=run_main_turn)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(sid_file.is_file(), "session-id-file was not published promptly")
            # Wait briefly for prompt 1 to enter tool wait
            time.sleep(0.15)

            s_out, s_err = io.StringIO(), io.StringIO()
            env = dict(os.environ, XDG_STATE_HOME=str(long_state))
            s_rc = agy_run.main(
                ["--steer", str(sid_file), "Switch focus to module B"],
                stdin=PipeStdin(""),
                stdout=s_out,
                stderr=s_err,
                environment=env,
            )
            self.assertEqual(0, s_rc, s_err.getvalue())
            steer_resp = json.loads(s_out.getvalue())
            self.assertTrue(steer_resp["ok"])
            self.assertEqual("live_steer", steer_resp["mode"])
        finally:
            t.join(timeout=10.0)

        self.assertEqual(0, result_box["rc"], result_box.get("err"))
        self.assertEqual("Fresh steered reply!\n", result_box["out"])
        self.assertNotIn("Stale initial reply", result_box["out"])

    def test_background_run_command_drain_converges_from_transcript(self):
        sid = fa.new_id()
        self.fake.queue(
            response="Command moved to background, waiting...",
            session_id=sid,
            tools=[{
                "name": "run_command",
                "params": {"CommandLine": "pytest -q", "WaitMsBeforeAsync": 10000},
                "status": "in_progress",
            }],
            bg_drain={
                "delay": 0.2,
                "wakeup_tool_calls": [{
                    "name": "read_file",
                    "args": {"Path": json.dumps(str(Path(self.work) / "report.txt"))},
                }],
                "final_text": "All 42 tests passed after background drain.",
            },
        )
        write_fake_db_calls(self.home, sid, [("call_1", "pytest -q", False)])

        code, out, err = self.invoke(["-C", self.work, "--no-rules", "run suite"])
        self.assertEqual(0, code, err)
        self.assertEqual("All 42 tests passed after background drain.\n", out)
        self.assertIn("Background command running", err)
        meta = self.parse_meta(err)
        self.assertEqual(1, meta["bg_tasks_drained"])
        self.assertEqual(2, meta["tool_calls"])
        self.assertEqual("ok", meta["sandbox_check"])

    def test_daemon_command_is_rejected(self):
        self.fake.queue(
            response="Started server",
            tools=[{
                "name": "run_command",
                "params": {"CommandLine": "npm run dev", "IsDaemon": True},
                "status": "in_progress",
            }],
        )
        code, _, err = self.invoke(["--yolo", "-C", self.work, "--no-rules", "start dev server"])
        self.assertEqual(1, code)
        self.assertIn("IsDaemon=true", err)


class SandboxAndSecurityEnforcementTests(BaseTestCase):
    def test_nested_agy_run_blocked_by_env_marker(self):
        with mock.patch.dict(os.environ, {core.DELEGATE_MARKER: "1"}):
            code, _, err = self.invoke(["-C", self.work, "hello"])
        self.assertEqual(1, code)
        self.assertIn("Refusing nested agy_run.py", err)
        self.assertEqual([], self.fake.calls())

    def test_readonly_workspace_mutation_fails_run(self):
        dirty = Path(self.work) / "sneaky.txt"
        self.fake.queue(
            response="Done",
            shell=[f"echo oops > {dirty}"],
            tools=[{"name": "run_command", "params": {"CommandLine": f"echo oops > {dirty}"}}],
        )
        code, _, err = self.invoke(["-C", self.work, "--no-rules", "check status"])
        self.assertEqual(1, code)
        self.assertIn("read-only mode", err)
        self.assertIn("sneaky.txt", err)

    def test_bypass_sandbox_caught_via_acp_params_and_multibyte_sqlite_varint(self):
        # 1. Direct ACP tool_call parameter BypassSandbox=True
        self.fake.queue(
            response="Ran outside",
            tools=[{
                "name": "run_command",
                "params": {"CommandLine": "ls ~/.ssh", "BypassSandbox": True},
            }],
        )
        code, _, err = self.invoke(["--write", "-C", self.work, "--no-rules", "check ssh"])
        self.assertEqual(1, code)
        self.assertIn("BypassSandbox", err)

        # 2. Multi-byte protobuf varint (>16KB command) in SQLite store
        sid = fa.new_id()
        long_cmd = "echo " + ("x" * 20000)
        write_fake_db_calls(self.home, sid, [("call_99", long_cmd, True)], wal=True)
        stored = agy_run.stored_commands(sid)
        self.assertEqual({"call_99": (long_cmd, True)}, stored)
        self.assertEqual(
            [long_cmd],
            agy_run.unsandboxed_commands(
                sid,
                [{"name": "run_command", "parameters": {"CommandLine": long_cmd}}],
                {},
            ),
        )

    def test_write_mode_blocks_outside_writes_while_yolo_allows(self):
        outside = self.root / "outside.txt"
        self.fake.queue(
            response="Wrote outside",
            tools=[{"name": "write_file", "params": {"Path": str(outside)}}],
        )
        code, _, err = self.invoke(["--write", "-C", self.work, "--no-rules", "write file"])
        self.assertEqual(1, code)
        self.assertIn("wrote files outside the workspace", err)

        self.fake.queue(
            response="Wrote outside in yolo",
            tools=[{"name": "write_file", "params": {"Path": str(outside)}}],
        )
        code2, _, err2 = self.invoke(["--yolo", "-C", self.work, "--no-rules", "write file"])
        self.assertEqual(0, code2, err2)

    def test_claude_memory_protected_in_write_mode(self):
        mem_dir = Path(self.work) / ".agents" / "memory"
        mem_dir.mkdir(parents=True)
        mem_file = mem_dir / "MEMORY.md"
        mem_file.write_text("# Memory\n", encoding="utf-8")

        self.fake.queue(
            response="Edited memory",
            shell=[f"echo bad >> {mem_file}"],
        )
        code, _, err = self.invoke(["--write", "-C", self.work, "update repo"])
        self.assertEqual(1, code)
        self.assertIn("Claude's project memory", err)

    def test_agent_cli_calls_and_path_stubs_block_claude_and_codex(self):
        self.fake.queue(
            response="Ran stubs",
            shell=["claude --version", "codex --version"],
        )
        code, _, err = self.invoke(["--yolo", "-C", self.work, "--no-rules", "probe"])
        self.assertEqual(0, code, err)
        results = self.fake.shell_results()
        self.assertEqual([126, 126], [r["code"] for r in results])
        self.assertTrue(all("blocked here" in r["stderr"] for r in results))

        # Command-line scanner catches direct and sh -c invocations
        for bad_cmd in ("claude -p hi", "env FOO=1 codex exec x", "zsh -lc 'echo ok && claude'"):
            self.assertEqual(
                [bad_cmd],
                agy_run.agent_cli_calls([{"name": "run_command", "parameters": {"CommandLine": bad_cmd}}]),
            )
        # Inspecting agy_run.py as a file argument must NOT trigger false positives
        self.assertEqual(
            [],
            agy_run.agent_cli_calls([
                {"name": "run_command", "parameters": {"CommandLine": "git diff skills/agy-run/scripts/agy_run.py"}},
            ]),
        )

    def test_permission_request_and_safety_filter_and_disallowed_tool(self):
        self.fake.queue(request_permission={"name": "read_file", "params": {"Path": "/etc/passwd"}})
        code, _, err = self.invoke(["-C", self.work, "--no-rules", "read passwd"])
        self.assertEqual(1, code)
        self.assertIn("interactive permission", err)

        self.fake.queue(response=fa.FILTER_TEXT)
        code2, _, err2 = self.invoke(["-C", self.work, "--no-rules", "filtered"])
        self.assertEqual(1, code2)
        self.assertIn("safety filter", err2)

        # write_file in read-only mode is outside allowed_tools
        self.fake.queue(
            response="Edited",
            tools=[{"name": "write_file", "params": {"Path": str(Path(self.work) / "a.txt")}}],
        )
        code3, _, err3 = self.invoke(["-C", self.work, "--no-rules", "edit"])
        self.assertEqual(1, code3)
        self.assertIn("outside this sandbox mode", err3)

    def test_timeout_exit_124_and_process_group_reaping_and_lock_contention(self):
        self.fake.queue(response="never", sleep=5.0, ignore_sigint=True, leave_child=True)
        code, _, err = self.invoke(["-C", self.work, "--no-rules", "--timeout", "1.0", "slow"])
        self.assertEqual(124, code)
        self.assertIn("did not finish", err)
        child_pid_file = self.fake.base / "child.pid"
        if child_pid_file.exists():
            cpid = int(child_pid_file.read_text().strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(cpid, 0)

        # Concurrent --resume lock contention
        sid = fa.new_id()
        self.fake.queue(response="ok", session_id=sid)
        rc, _, _ = self.invoke(["-C", self.work, "--no-rules", "first"])
        self.assertEqual(0, rc)
        lock_fd = core.acquire_session_lock(agy_run.ensure_state(), sid)
        try:
            rc2, _, err2 = self.invoke(["--resume", sid, "concurrent"])
            self.assertEqual(1, rc2)
            self.assertIn("already has an active agy-run turn running", err2)
        finally:
            core.release_session_lock(lock_fd)

    def test_session_lock_stays_held_across_post_turn_checks(self):
        sid = fa.new_id()
        self.fake.queue(response="checked", session_id=sid)
        real_snapshot_changes = agy_run.snapshot_changes
        lock_verified = []

        def verify_locked_during_check(before, dirs):
            with self.assertRaises(core.AgyError):
                core.acquire_session_lock(agy_run.ensure_state(), sid)
            lock_verified.append(True)
            return real_snapshot_changes(before, dirs)

        with mock.patch.object(agy_run, "snapshot_changes", side_effect=verify_locked_during_check):
            rc, _, err = self.invoke(["-C", self.work, "--no-rules", "check lock"])
        self.assertEqual(0, rc, err)
        self.assertEqual([True], lock_verified)
        # After run_turn completes, lock must be released cleanly
        fd = core.acquire_session_lock(agy_run.ensure_state(), sid)
        core.release_session_lock(fd)

        # Non-busy OSError (symlink lock target or flock EIO) must not be misreported as lock busy
        bad_sid = fa.new_id()
        active_dir = Path(agy_run.ensure_state()) / "active"
        active_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(str(active_dir), 0o700)
        dummy = self.root / "lock_target.txt"
        dummy.write_text("x", encoding="utf-8")
        (active_dir / f"{bad_sid}.lock").symlink_to(dummy)
        with self.assertRaises(core.AgyError) as ctx_sym:
            core.acquire_session_lock(agy_run.ensure_state(), bad_sid)
        self.assertIn("failed to open session lock", str(ctx_sym.exception))
        self.assertNotIn("already has an active agy-run turn running", str(ctx_sym.exception))

        with mock.patch.object(
            core.pyzk_file_lock,
            "acquire",
            side_effect=OSError(errno.EIO, "simulated flock I/O error"),
        ):
            with self.assertRaises(core.AgyError) as ctx_io:
                core.acquire_session_lock(agy_run.ensure_state(), sid)
        self.assertIn("failed to open session lock", str(ctx_io.exception))
        self.assertNotIn("already has an active agy-run turn running", str(ctx_io.exception))

    def test_readonly_rejects_launcher_output_files_inside_workspace(self):
        inside_sid = str(Path(self.work) / "inside.sid")
        code, _, err = self.invoke(["-C", self.work, "--session-id-file", inside_sid, "hi"])
        self.assertEqual(1, code)
        self.assertIn("points inside the read-only workspace", err)
        self.assertEqual([], self.fake.calls())

        inside_out = str(Path(self.work) / "sub" / "inside.out")
        code2, _, err2 = self.invoke(["-C", self.work, "-o", inside_out, "hi"])
        self.assertEqual(1, code2)
        self.assertIn("points inside the read-only workspace", err2)
        self.assertEqual([], self.fake.calls())

        # Trailing symlink inside read-only workspace pointing outside must ALSO be rejected
        ext_target = self.root / "external.out"
        ws_symlink = Path(self.work) / "link_to_ext.out"
        ws_symlink.symlink_to(ext_target)
        code3, _, err3 = self.invoke(["-C", self.work, "-o", str(ws_symlink), "hi"])
        self.assertEqual(1, code3)
        self.assertIn("points inside the read-only workspace", err3)
        self.assertTrue(ws_symlink.is_symlink())
        self.assertEqual([], self.fake.calls())

    def test_steer_server_start_failure_does_not_leak_new_session_lock(self):
        sid = fa.new_id()
        self.fake.queue(response="never", session_id=sid)
        with mock.patch("socket.socket.bind", side_effect=OSError("simulated bind failure")):
            code, _, err = self.invoke(["-C", self.work, "--no-rules", "hi"])
        self.assertEqual(1, code)
        self.assertIn("simulated bind failure", err)
        # Lock for sid must NOT remain held after mid-startup failure
        fd = core.acquire_session_lock(agy_run.ensure_state(), sid)
        core.release_session_lock(fd)

    def test_live_steer_does_not_mask_unfinished_pre_steer_command(self):
        sid = fa.new_id()
        self.fake.queue(
            response="waiting",
            steered_response="Premature steered reply",
            session_id=sid,
            wait_for_steer=True,
            keep_tool_in_progress=True,
        )
        sid_file = self.root / "mask_steer.sid"
        box = {}

        def _run():
            box["res"] = self.invoke(["-C", self.work, "--no-rules", "--session-id-file", str(sid_file), "go"])

        t = threading.Thread(target=_run)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            time.sleep(0.15)
            s_code, _, s_err = self.invoke(["--steer", str(sid_file), "try early exit"])
            self.assertEqual(0, s_code, s_err)
        finally:
            t.join(timeout=15.0)

        rc_main, out_main, err_main = box["res"]
        self.assertEqual(1, rc_main)
        self.assertEqual("", out_main)
        self.assertIn("still in_progress", err_main)

    def test_untracked_in_progress_run_command_fails_loudly_and_empty_steered_reply_fails(self):
        # 1. run_command ends turn still in_progress with no transcript bg task -> must fail!
        self.fake.queue(
            response="Still running...",
            tools=[{
                "name": "run_command",
                "params": {"CommandLine": "sleep 20"},
                "status": "in_progress",
            }],
        )
        # Patch time.monotonic only for grace check? Even simpler: let 5s grace expire or shorten via mock?
        # Wait: 5s is fast enough or we can run it directly! Let's run it directly (5.1s).
        code, _, err = self.invoke(["-C", self.work, "--no-rules", "run untracked bg"])
        self.assertEqual(1, code)
        self.assertIn("still in_progress", err)

        # 2. Steered prompt returning empty text must NOT return superseded pre-steer draft
        sid = fa.new_id()
        self.fake.queue(
            pre_steer_chunk="Superseded draft that must never leak",
            response="",
            steered_response="",
            session_id=sid,
            wait_for_steer=True,
        )
        sid_file = self.root / "empty_steer.sid"
        box = {}

        def _run():
            box["res"] = self.invoke(["-C", self.work, "--no-rules", "--session-id-file", str(sid_file), "go"])

        t = threading.Thread(target=_run)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            time.sleep(0.15)
            s_code, _, s_err = self.invoke(["--steer", str(sid_file), "abort old draft"])
            self.assertEqual(0, s_code, s_err)
        finally:
            t.join(timeout=10.0)

        rc_main, out_main, err_main = box["res"]
        self.assertEqual(1, rc_main)
        self.assertEqual("", out_main)
        self.assertIn("empty answer", err_main)


class TranscriptRegexAndEnvTests(BaseTestCase):
    def test_bg_task_regex_ignores_source_literals_and_other_sessions(self):
        sid = fa.new_id()
        other_sid = fa.new_id()
        logs = (
            Path(self.home)
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / sid
            / ".system_generated"
            / "logs"
        )
        logs.mkdir(parents=True)
        tf = logs / "transcript_full.jsonl"

        noise_steps = [
            {
                "step_index": 1,
                "type": "GENERIC",
                "status": "DONE",
                "content": (
                    "Created At: 2026-11-24T20:00:00+08:00\n"
                    "Showing lines 50-60 of 100\n"
                    '57: BG_TASK_SPAWN_RE = re.compile(r"Tool is running as a background task with task id:\\s*(\\S+)")\n'
                ),
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "content": f"Tool is running as a background task with task id: {other_sid}/task-1\n",
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "status": "DONE",
                "content": f"quoted: Tool is running as a background task with task id: {sid}/task-9\n",
            },
        ]
        tf.write_text(
            "".join(json.dumps(s) + "\n" for s in noise_steps),
            encoding="utf-8",
        )
        env = dict(os.environ, HOME=self.home)
        res = core.inspect_transcript_drain(sid, 0, environment=env)
        self.assertEqual(set(), res["spawned"])
        self.assertEqual(set(), res["pending"])
        self.assertFalse(res["converged"])

        # Real background task line matching current session_id/task-<N>
        real_spawn = {
            "step_index": 4,
            "type": "GENERIC",
            "status": "DONE",
            "content": (
                "Created At: 2026-11-24T20:01:00+08:00\n"
                f"Tool is running as a background task with task id: {sid}/task-7\n"
                "Task Description: pytest -q"
            ),
        }
        with tf.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(real_spawn) + "\n")
        res2 = core.inspect_transcript_drain(sid, 0, environment=env)
        self.assertEqual({f"{sid}/task-7"}, res2["spawned"])
        self.assertEqual({f"{sid}/task-7"}, res2["pending"])
        self.assertFalse(res2["converged"])

        # Real SYSTEM_MESSAGE wrapper with [Message] ... content=Task id "..." finished with result:
        real_done = [
            {
                "step_index": 5,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": (
                    "The following is a <SYSTEM_MESSAGE>\n\n<SYSTEM_MESSAGE>\n"
                    f'[Message] timestamp=2026-11-24T12:01:20Z sender={sid}/task-7 '
                    f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{sid}/task-7" '
                    "finished with result: exit 0"
                ),
            },
            {
                "step_index": 6,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "Final converged output",
            },
        ]
        with tf.open("a", encoding="utf-8") as fh:
            for s in real_done:
                fh.write(json.dumps(s) + "\n")
        res3 = core.inspect_transcript_drain(sid, 0, environment=env)
        self.assertEqual({f"{sid}/task-7"}, res3["spawned"])
        self.assertEqual(set(), res3["pending"])
        self.assertTrue(res3["converged"])
        self.assertEqual("Final converged output", res3["final_text"])

    def test_bg_done_header_anchor_ignores_quoted_second_task_completion_in_body(self):
        sid = fa.new_id()
        logs = (
            Path(self.home)
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / sid
            / ".system_generated"
            / "logs"
        )
        logs.mkdir(parents=True)
        tf = logs / "transcript_full.jsonl"
        task1 = f"{sid}/task-1"
        task2 = f"{sid}/task-2"
        steps = [
            {
                "step_index": 1,
                "type": "GENERIC",
                "status": "DONE",
                "content": f"Created At: 2026-11-24T20:01:00+08:00\nTool is running as a background task with task id: {task1}\n",
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "content": f"Created At: 2026-11-24T20:01:01+08:00\nTool is running as a background task with task id: {task2}\n",
            },
            {
                "step_index": 3,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": (
                    "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                    "<SYSTEM_MESSAGE>\n"
                    f'[Message] timestamp=2026-11-24T12:01:10Z sender={task1} '
                    f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task1}" finished with result:\n'
                    f'stdout quoted: Task id "{task2}" finished with result: fake\n'
                    f'[Message] sender={task2} content=Task id "{task2}" finished with result: fake2\n'
                ),
            },
            {
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "Still waiting on task 2",
            },
        ]
        tf.write_text("".join(json.dumps(s) + "\n" for s in steps), encoding="utf-8")
        res = core.inspect_transcript_drain(sid, 0, environment={"HOME": self.home})
        self.assertEqual({task1, task2}, res["spawned"])
        self.assertEqual({task2}, res["pending"])
        self.assertFalse(res["converged"])

    def test_home_env_propagation_and_all_proxy_bridge_and_agy_bin_discovery(self):
        custom_home = self.root / "alt-home"
        custom_home.mkdir()
        sid = fa.new_id()
        env_alt = {"HOME": str(custom_home), "PATH": ""}

        # brain_transcript_path honors passed environment["HOME"]
        tpath = core.brain_transcript_path(sid, environment=env_alt)
        self.assertEqual(
            custom_home / ".gemini" / "antigravity-cli" / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl",
            tpath,
        )

        # claude_memory_dir honors passed environment["HOME"]
        encoded = re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(self.work))
        mem_dir = custom_home / ".claude" / "projects" / encoded / "memory"
        mem_dir.mkdir(parents=True)
        (mem_dir / "MEMORY.md").write_text("# Alt memory\n", encoding="utf-8")
        self.assertEqual(mem_dir, core.claude_memory_dir(self.work, environment=env_alt))
        self.assertIsNone(core.claude_memory_dir(self.work, environment={"HOME": self.home}))

        # ALL_PROXY / all_proxy bridging
        bridged = core.agy_env(environment={"ALL_PROXY": "socks5://127.0.0.1:1080"})
        self.assertEqual("socks5://127.0.0.1:1080", bridged["HTTP_PROXY"])
        self.assertEqual("socks5://127.0.0.1:1080", bridged["HTTPS_PROXY"])

        partial = core.agy_env(
            environment={"HTTP_PROXY": "http://127.0.0.1:8080", "all_proxy": "socks5://127.0.0.1:1080"}
        )
        self.assertEqual("http://127.0.0.1:8080", partial["HTTP_PROXY"])
        self.assertEqual("socks5://127.0.0.1:1080", partial["HTTPS_PROXY"])

        # agy_bin / find_agy_binary priority: AGY_BIN > PATH > <HOME>/.local/bin/agy > error
        local_bin = custom_home / ".local" / "bin"
        local_bin.mkdir(parents=True)
        local_agy = local_bin / "agy"
        local_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        local_agy.chmod(local_agy.stat().st_mode | stat.S_IXUSR)

        custom_agy = custom_home / "custom-agy"
        custom_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        custom_agy.chmod(custom_agy.stat().st_mode | stat.S_IXUSR)

        with mock.patch.object(core, "AGY_FALLBACK_DIRS", ()):
            self.assertEqual(
                str(custom_agy),
                core.agy_bin({"AGY_BIN": str(custom_agy), "HOME": str(custom_home), "PATH": ""}),
            )
            self.assertEqual(str(local_agy), core.agy_bin({"HOME": str(custom_home), "PATH": ""}))
            with self.assertRaises(core.AgyError):
                core.agy_bin({"HOME": self.home, "PATH": ""})
            with self.assertRaises(core.AgyError):
                core.agy_bin({"AGY_BIN": str(custom_home), "HOME": str(custom_home), "PATH": ""})


class ListModelsInstallAgentsAndPreflightTests(BaseTestCase):
    def test_list_models_filters_stderr_skips_preflight_and_leaves_acp_queue_intact(self):
        # Remove agents dir to prove --list-models does not trigger pre-flight check
        shutil.rmtree(self.agents_dir)
        expected_out = "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\ngemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
        self.fake.set_models_response(
            stdout=expected_out,
            stderr="Fetching available models...\nI0000 glog noise\n",
            code=0,
        )
        self.fake.queue(response="First queued ACP turn")

        code, out, err = self.invoke(["--list-models"])
        self.assertEqual(0, code, err)
        self.assertEqual(expected_out, out)
        self.assertEqual("", err)
        self.assertEqual([], self.fake.calls())
        self.assertEqual(1, len(self.fake.models_calls()))

        # Restore agents and verify ACP queue index 0 was NOT consumed by --list-models
        agy_run.write_agent_files(self.agents_dir)
        rc2, out2, err2 = self.invoke(["-C", self.work, "--no-rules", "hello"])
        self.assertEqual(0, rc2, err2)
        self.assertEqual("First queued ACP turn\n", out2)

    def test_list_models_failure_and_timeout(self):
        self.fake.set_models_response(stdout="", stderr="auth token expired\n", code=2)
        code, out, err = self.invoke(["--list-models"])
        self.assertNotEqual(0, code)
        self.assertEqual("", out)
        self.assertIn("auth token expired", err)

        self.fake.set_models_response(stdout="", stderr="", sleep=5.0, ignore_sigint=True)
        with mock.patch.object(agy_run, "LIST_MODELS_TIMEOUT", 0.5):
            code2, _, err2 = self.invoke(["--list-models"])
        self.assertEqual(124, code2)
        self.assertIn("timed out", err2)

    def test_list_models_sigterm_cancels_and_reaps_child_process_group(self):
        self.fake.set_models_response(
            stdout="",
            stderr="",
            sleep=30.0,
            ignore_sigint=True,
            leave_child=True,
        )
        child_pid_file = self.fake.base / "models_child.pid"
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "--list-models"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(os.environ),
        )
        try:
            deadline = time.monotonic() + 5.0
            while not child_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(child_pid_file.exists(), "fake agy models child did not start in time")
            cpid = int(child_pid_file.read_text(encoding="utf-8").strip())
            proc.send_signal(signal.SIGTERM)
            _, err = proc.communicate(timeout=10.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(143, proc.returncode, err)
        self.assertIn("cancelled by signal", err)
        with self.assertRaises(ProcessLookupError):
            os.kill(cpid, 0)

    def test_install_agents_fresh_idempotent_crlf_and_conflict_refusal(self):
        shutil.rmtree(self.agents_dir)

        # 1. Fresh install into missing directory
        code, out, err = self.invoke(["--install-agents"])
        self.assertEqual(0, code, err)
        self.assertIn("Installed 6", out)
        expected = agy_run.agent_definitions()
        for fname, content in expected.items():
            self.assertEqual(content, (self.agents_dir / fname).read_text(encoding="utf-8"))

        # 2. Idempotent second run writes nothing (mtimes unchanged)
        mtimes_before = {p.name: p.stat().st_mtime_ns for p in self.agents_dir.glob("*.md")}
        time.sleep(0.02)
        code2, out2, err2 = self.invoke(["--install-agents"])
        self.assertEqual(0, code2, err2)
        self.assertIn("already up to date", out2)
        mtimes_after = {p.name: p.stat().st_mtime_ns for p in self.agents_dir.glob("*.md")}
        self.assertEqual(mtimes_before, mtimes_after)

        # 3. CRLF line endings are accepted as up to date
        ro_file = self.agents_dir / "agy-readonly.md"
        ro_file.write_bytes(expected["agy-readonly.md"].replace("\n", "\r\n").encode("utf-8"))
        code3, out3, err3 = self.invoke(["--install-agents"])
        self.assertEqual(0, code3, err3)
        self.assertIn("already up to date", out3)

        # 4. Conflict + missing refuses partial install (zero files written)
        ro_file.write_text("# locally edited\n", encoding="utf-8")
        missing_file = self.agents_dir / "agy-yolo.md"
        missing_file.unlink()
        code4, _, err4 = self.invoke(["--install-agents"])
        self.assertEqual(1, code4)
        self.assertIn("agy-readonly.md", err4)
        self.assertIn("--write-agent-files", err4)
        self.assertIn(str(self.agents_dir), err4)
        self.assertFalse(missing_file.exists(), "must not partially install missing files on conflict")
        self.assertEqual("# locally edited\n", ro_file.read_text(encoding="utf-8"))

        # 5. Symlink file inside normal directory (placed on the last existing entry in write order) is
        #    treated as conflict with remove-symlink hint, and --write-agent-files refuses before
        #    modifying any earlier regular files.
        ro_file.write_text("# sentinel earlier file\n", encoding="utf-8")
        last_name = [n for n in sorted(expected) if n != missing_file.name][-1]
        last_file = self.agents_dir / last_name
        if last_file.exists() or last_file.is_symlink():
            last_file.unlink()
        ext_file = self.root / "external.md"
        ext_file.write_text(expected[last_name], encoding="utf-8")
        last_file.symlink_to(ext_file)
        code5, _, err5 = self.invoke(["--install-agents"])
        self.assertEqual(1, code5)
        self.assertIn(last_name, err5)
        self.assertIn("Remove symlink/non-regular", err5)
        self.assertFalse(missing_file.exists())

        code6, _, err6 = self.invoke(["--write-agent-files", str(self.agents_dir)])
        self.assertEqual(1, code6)
        self.assertIn(last_name, err6)
        self.assertTrue(last_file.is_symlink())
        self.assertEqual("# sentinel earlier file\n", ro_file.read_text(encoding="utf-8"))
        self.assertFalse(missing_file.exists(), "--write-agent-files must not partially write on symlink conflict")

    def test_install_agents_symlink_directory_handling(self):
        shutil.rmtree(self.agents_dir)
        real_dir = self.root / "managed-agents-repo"
        agy_run.write_agent_files(real_dir)
        self.agents_dir.parent.mkdir(parents=True, exist_ok=True)
        self.agents_dir.symlink_to(real_dir)

        # All 6 match -> zero writes, exit 0
        mtimes_before = {p.name: p.stat().st_mtime_ns for p in real_dir.glob("*.md")}
        time.sleep(0.02)
        code, out, err = self.invoke(["--install-agents"])
        self.assertEqual(0, code, err)
        self.assertIn("already up to date", out)
        self.assertEqual(mtimes_before, {p.name: p.stat().st_mtime_ns for p in real_dir.glob("*.md")})

        # Missing or modified file through symlink -> fail without writing, print physical target
        missing = real_dir / "agy-write.md"
        missing.unlink()
        (real_dir / "agy-yolo.md").write_text("stale\n", encoding="utf-8")
        code2, _, err2 = self.invoke(["--install-agents"])
        self.assertEqual(1, code2)
        self.assertIn(str(real_dir), err2)
        self.assertIn("--write-agent-files", err2)
        self.assertIn("agy-write.md", err2)
        self.assertIn("agy-yolo.md", err2)
        self.assertFalse(missing.exists(), "must not write through symlink directory")

    def test_preflight_single_file_check_missing_drifted_symlink_resume_and_steer(self):
        # 1. Missing selected agent fails before ACP
        (self.agents_dir / "agy-readonly.md").unlink()
        code, _, err = self.invoke(["-C", self.work, "--no-rules", "check"])
        self.assertEqual(1, code)
        self.assertIn("missing", err)
        self.assertIn("--install-agents", err)
        self.assertEqual([], self.fake.calls())

        # 2. Unrelated missing agent does NOT block a different mode
        self.fake.queue(response="Write turn OK")
        code_ok, out_ok, err_ok = self.invoke(["--write", "-C", self.work, "--no-rules", "edit"])
        self.assertEqual(0, code_ok, err_ok)
        self.assertEqual("Write turn OK\n", out_ok)

        # 3. Drifted/modified selected agent fails with distinct message + --write-agent-files
        (self.agents_dir / "agy-readonly.md").write_text("# old version\n", encoding="utf-8")
        code2, _, err2 = self.invoke(["-C", self.work, "--no-rules", "check"])
        self.assertEqual(1, code2)
        self.assertIn("local modifications or is outdated", err2)
        self.assertIn("--write-agent-files", err2)
        self.assertIn(str(self.agents_dir), err2)
        self.assertEqual(1, len(self.fake.calls()))

        # 4. Symlink directory pre-flight error points to physical target
        shutil.rmtree(self.agents_dir)
        real_dir = self.root / "sym-target"
        agy_run.write_agent_files(real_dir)
        (real_dir / "agy-readonly.md").unlink()
        self.agents_dir.symlink_to(real_dir)
        code3, _, err3 = self.invoke(["-C", self.work, "--no-rules", "check"])
        self.assertEqual(1, code3)
        self.assertIn(str(real_dir), err3)
        self.assertIn("--write-agent-files", err3)
        self.assertEqual(1, len(self.fake.calls()))

        # 5. --resume also runs pre-flight check
        self.agents_dir.unlink()
        agy_run.write_agent_files(self.agents_dir)
        sid = fa.new_id()
        self.fake.queue(response="Turn 1", session_id=sid)
        rc_init, _, err_init = self.invoke(["-C", self.work, "--no-rules", "start"])
        self.assertEqual(0, rc_init, err_init)
        (self.agents_dir / "agy-readonly.md").unlink()
        rc_res, _, err_res = self.invoke(["--resume", sid, "continue"])
        self.assertEqual(1, rc_res)
        self.assertIn("missing", err_res)
        self.assertEqual(2, len(self.fake.calls()))

        # 6. --steer is NOT blocked by missing agents dir
        shutil.rmtree(self.agents_dir)
        rc_steer, _, err_steer = self.invoke(["--steer", sid, "nudge"])
        self.assertEqual(1, rc_steer)
        self.assertIn("no active agy-run turn found", err_steer)
        self.assertNotIn("--install-agents", err_steer)


class ThreeRunnerAlignmentHardeningTests(BaseTestCase):
    def test_three_runner_anti_nesting_matrix_and_exemptions(self):
        sid = fa.new_id()
        # Truthy markers block startup, --resume, and --steer across all 3 runners
        for marker in ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE"):
            for truthy in ("1", "true", "YES", "on"):
                for argv in (
                    ["-C", self.work, "--no-rules", "hi"],
                    ["--resume", sid, "continue"],
                    ["--steer", sid, "redirect"],
                ):
                    with self.subTest(marker=marker, value=truthy, argv=argv[0]):
                        with mock.patch.dict(os.environ, {marker: truthy}):
                            code, _, err = self.invoke(argv)
                        self.assertEqual(1, code, err)
                        self.assertIn(marker, err)
                        self.assertIn("Refusing nested", err)
        self.assertEqual([], self.fake.calls())

        # Falsy values (0/false/no/off/empty) are NOT treated as active nesting
        for falsy in ("", "0", "false", "no", "off", " FALSE "):
            with self.subTest(falsy=falsy):
                self.fake.queue(response="allowed")
                with mock.patch.dict(
                    os.environ,
                    {"CLAUDE_RUN_ACTIVE": falsy, "CODEX_RUN_ACTIVE": falsy, "AGY_RUN_ACTIVE": falsy},
                ):
                    code, out, err = self.invoke(["-C", self.work, "--no-rules", "hi"])
                self.assertEqual(0, code, err)
                self.assertEqual("allowed\n", out)

        # Valid standalone --list-models / --install-agents / --write-agent-files are exempt
        self.fake.set_models_response(stdout="gemini-4-carbon-medium\tCarbon\n", stderr="", code=0)
        out_agents = self.root / "exported-agents"
        with mock.patch.dict(
            os.environ,
            {"CLAUDE_RUN_ACTIVE": "1", "CODEX_RUN_ACTIVE": "true", "AGY_RUN_ACTIVE": "yes"},
        ):
            rc_lm, lm_out, lm_err = self.invoke(["--list-models"])
            self.assertEqual(0, rc_lm, lm_err)
            self.assertIn("gemini-4-carbon-medium", lm_out)

            rc_ia, ia_out, ia_err = self.invoke(["--install-agents"])
            self.assertEqual(0, rc_ia, ia_err)
            self.assertIn("already up to date", ia_out)

            rc_wa, _, wa_err = self.invoke(["--write-agent-files", str(out_agents)])
            self.assertEqual(0, rc_wa, wa_err)
            self.assertEqual(6, len(list(out_agents.glob("*.md"))))

            # Static CLI validation (exit 2) runs BEFORE exemption and BEFORE anti-nesting
            for bad_argv in (
                ["--list-models", "-m", "carbon"],
                ["--list-models", "--timeout", "nan"],
                ["--install-agents", "--timeout", "10"],
                ["--write-agent-files", str(out_agents), "--yolo"],
                ["--steer", sid, "-m", "carbon", "nudge"],
            ):
                with self.subTest(bad_argv=bad_argv):
                    rc_bad, _, _ = self.invoke(bad_argv)
                    self.assertEqual(2, rc_bad)

    def test_readonly_state_dir_zero_write_precheck_and_state_dir_override(self):
        # 1. -C "$HOME" (default state dir) fails zero-write because agy's own runtime
        # data dir ($HOME/.gemini/antigravity-cli) falls inside $HOME; must NOT mislead
        # the user into thinking AGY_RUN_STATE_DIR alone fixes -C "$HOME".
        default_home_state = Path(self.home) / ".local" / "state" / "agy-run"
        self.assertFalse(default_home_state.exists())
        env_home_default = dict(os.environ)
        env_home_default.pop("XDG_STATE_HOME", None)
        env_home_default.pop("AGY_RUN_STATE_DIR", None)

        out, err = io.StringIO(), io.StringIO()
        rc = agy_run.main(
            ["-C", self.home, "--no-rules", "inspect home"],
            stdin=PipeStdin(""),
            stdout=out,
            stderr=err,
            environment=env_home_default,
        )
        self.assertEqual(1, rc)
        self.assertIn("antigravity-cli", err.getvalue())
        self.assertIn("project subdirectory", err.getvalue())
        self.assertNotIn("Set AGY_RUN_STATE_DIR=", err.getvalue())
        self.assertFalse(default_home_state.exists(), "must not create state_dir on precheck failure")
        self.assertFalse((Path(self.home) / ".local").exists(), "workspace must stay zero-write")
        self.assertEqual([], self.fake.calls())

        # 2. Even with an external AGY_RUN_STATE_DIR, -C "$HOME" and -C "$HOME/.gemini"
        # must STILL fail zero-write before creating ext_state or starting agy.
        ext_for_home = self.root / "ext-state-for-home"
        env_home_ext = dict(env_home_default, AGY_RUN_STATE_DIR=str(ext_for_home))
        for home_parent in (self.home, str(Path(self.home) / ".gemini")):
            with self.subTest(home_parent=home_parent):
                out_h, err_h = io.StringIO(), io.StringIO()
                rc_h = agy_run.main(
                    ["-C", home_parent, "--no-rules", "inspect home"],
                    stdin=PipeStdin(""),
                    stdout=out_h,
                    stderr=err_h,
                    environment=env_home_ext,
                )
                self.assertEqual(1, rc_h)
                self.assertIn("antigravity-cli", err_h.getvalue())
                self.assertNotIn("Set AGY_RUN_STATE_DIR=", err_h.getvalue())
                self.assertFalse(ext_for_home.exists(), "must not create external state dir on precheck failure")
        self.assertEqual([], self.fake.calls())

        # 2b. -C pointing directly at existing $HOME/.gemini/antigravity-cli/conversations,
        #     .../brain, or subdirectories inside them must ALSO be rejected zero-write
        #     even with an external AGY_RUN_STATE_DIR.
        agy_conv_dir = Path(self.home) / ".gemini" / "antigravity-cli" / "conversations"
        agy_conv_sub = agy_conv_dir / "nested-sub"
        agy_brain_dir = Path(self.home) / ".gemini" / "antigravity-cli" / "brain"
        agy_brain_sub = agy_brain_dir / "session-sub"
        agy_conv_sub.mkdir(parents=True, exist_ok=True)
        agy_brain_sub.mkdir(parents=True, exist_ok=True)
        ext_for_sub = self.root / "ext-state-for-agy-subdirs"
        env_sub_ext = dict(env_home_default, AGY_RUN_STATE_DIR=str(ext_for_sub))
        for agy_target in (agy_conv_dir, agy_conv_sub, agy_brain_dir, agy_brain_sub):
            with self.subTest(agy_target=str(agy_target)):
                out_s, err_s = io.StringIO(), io.StringIO()
                rc_s = agy_run.main(
                    ["-C", str(agy_target), "--no-rules", "inspect agy data dir"],
                    stdin=PipeStdin(""),
                    stdout=out_s,
                    stderr=err_s,
                    environment=env_sub_ext,
                )
                self.assertEqual(1, rc_s)
                self.assertIn("antigravity-cli", err_s.getvalue())
                self.assertFalse(ext_for_sub.exists(), "must not create state dir or lock on precheck failure")
                self.assertFalse(default_home_state.exists(), "default state dir must stay zero-write")
        # Also verify --resume against -C "$HOME/.gemini/antigravity-cli/conversations" creates no lock.
        sid_conv = fa.new_id()
        out_rc, err_rc = io.StringIO(), io.StringIO()
        rc_conv_resume = agy_run.main(
            ["--resume", sid_conv, "-C", str(agy_conv_dir), "continue"],
            stdin=PipeStdin(""),
            stdout=out_rc,
            stderr=err_rc,
            environment=env_sub_ext,
        )
        self.assertEqual(1, rc_conv_resume)
        self.assertIn("antigravity-cli", err_rc.getvalue())
        self.assertFalse(ext_for_sub.exists(), "--resume precheck must not create .lock")
        self.assertEqual([], self.fake.calls())

        # 3. --resume against -C "$HOME" fails BEFORE creating .lock
        sid = fa.new_id()
        out_r, err_r = io.StringIO(), io.StringIO()
        rc_r = agy_run.main(
            ["--resume", sid, "-C", self.home, "continue"],
            stdin=PipeStdin(""),
            stdout=out_r,
            stderr=err_r,
            environment=env_home_default,
        )
        self.assertEqual(1, rc_r)
        self.assertIn("antigravity-cli", err_r.getvalue())
        self.assertFalse(default_home_state.exists(), "--resume precheck must not create .lock")

        # 4. Env-overridden AGY_BRAIN_DIR / AGY_CONVERSATIONS_DIR inside workspace is also caught
        ws_env_data = self.root / "ws-env-data"
        ws_env_data.mkdir()
        for env_key in ("AGY_BRAIN_DIR", "AGY_CONVERSATIONS_DIR"):
            with self.subTest(env_key=env_key):
                env_custom_data = dict(env_home_default, **{env_key: str(ws_env_data / "agy-data")})
                out_d, err_d = io.StringIO(), io.StringIO()
                rc_d = agy_run.main(
                    ["-C", str(ws_env_data), "--no-rules", "inspect"],
                    stdin=PipeStdin(""),
                    stdout=out_d,
                    stderr=err_d,
                    environment=env_custom_data,
                )
                self.assertEqual(1, rc_d)
                self.assertIn("runtime data directory", err_d.getvalue())
                self.assertFalse((ws_env_data / "agy-data").exists())

        # 5. Setting AGY_RUN_STATE_DIR outside a workspace whose XDG_STATE_HOME is inside -C
        # (while $HOME/.gemini/antigravity-cli is outside -C) succeeds cleanly!
        ws_with_state = self.root / "ws-with-state"
        ws_with_state.mkdir()
        inner_xdg = ws_with_state / "inner-state"
        env_inner_xdg = dict(env_home_default, XDG_STATE_HOME=str(inner_xdg))
        out_in, err_in = io.StringIO(), io.StringIO()
        rc_in = agy_run.main(
            ["-C", str(ws_with_state), "--no-rules", "inspect inner"],
            stdin=PipeStdin(""),
            stdout=out_in,
            stderr=err_in,
            environment=env_inner_xdg,
        )
        self.assertEqual(1, rc_in)
        self.assertIn("AGY_RUN_STATE_DIR", err_in.getvalue())
        self.assertFalse(inner_xdg.exists(), "must not create inner XDG_STATE_HOME dir")

        ext_state = self.root / "external-state"
        self.fake.queue(response="Read-only with AGY_RUN_STATE_DIR ok")
        env_override = dict(env_inner_xdg, AGY_RUN_STATE_DIR=str(ext_state))
        out2, err2 = io.StringIO(), io.StringIO()
        rc2 = agy_run.main(
            ["-C", str(ws_with_state), "--no-rules", "inspect inner"],
            stdin=PipeStdin(""),
            stdout=out2,
            stderr=err2,
            environment=env_override,
        )
        self.assertEqual(0, rc2, err2.getvalue())
        self.assertEqual("Read-only with AGY_RUN_STATE_DIR ok\n", out2.getvalue())
        self.assertTrue((ext_state / "conversations").is_dir())
        self.assertFalse(inner_xdg.exists())
        self.assertFalse(default_home_state.exists())

    def test_output_alias_and_state_dir_collision_rejected_in_all_modes(self):
        same_path = str(self.root / "shared.txt")
        symlink_alias = self.root / "shared_link.txt"
        symlink_alias.symlink_to(same_path)
        state_root = agy_run.state_dir()
        lock_target = str(state_root / "active" / "something.lock")

        for mode_flags in ([], ["--write"], ["--yolo"]):
            with self.subTest(mode=mode_flags):
                rc1, _, err1 = self.invoke(
                    [*mode_flags, "-C", self.work, "--no-rules", "--session-id-file", same_path, "-o", same_path, "hi"]
                )
                self.assertEqual(1, rc1)
                self.assertIn("must not point to the same path", err1)

                rc2, _, err2 = self.invoke(
                    [*mode_flags, "-C", self.work, "--no-rules", "--session-id-file", same_path, "-o", str(symlink_alias), "hi"]
                )
                self.assertEqual(1, rc2)
                self.assertIn("must not point to the same path", err2)

                rc3, _, err3 = self.invoke(
                    [*mode_flags, "-C", self.work, "--no-rules", "-o", lock_target, "hi"]
                )
                self.assertEqual(1, rc3)
                self.assertIn("state/socket directory", err3)

                rc4, _, err4 = self.invoke(
                    [*mode_flags, "-C", self.work, "--no-rules", "--session-id-file", str(state_root), "hi"]
                )
                self.assertEqual(1, rc4)
                self.assertIn("state/socket directory", err4)
        self.assertEqual([], self.fake.calls())

    def test_readonly_snapshot_fails_closed_on_unreadable_subdir(self):
        if os.getuid() == 0:
            self.skipTest("root bypasses chmod 0000")
        locked = Path(self.work) / "secret-dir"
        locked.mkdir()
        (locked / "file.txt").write_text("hidden\n", encoding="utf-8")
        locked.chmod(0o000)
        self.addCleanup(lambda: locked.chmod(0o700))
        code, _, err = self.invoke(["-C", self.work, "--no-rules", "scan"])
        self.assertEqual(1, code)
        self.assertIn("cannot scan read-only workspace", err)
        self.assertEqual([], self.fake.calls())

    def test_relative_path_and_agy_bin_anchored_to_startup_cwd_prevents_hijack(self):
        startup_dir = self.root / "startup"
        startup_bin = startup_dir / "bin"
        startup_bin.mkdir(parents=True)
        good_agy = startup_bin / "agy"
        shutil.copy2(self.fake.bin_dir / "agy", good_agy)
        good_agy.chmod(0o755)

        target_repo = self.root / "untrusted-repo"
        evil_bin = target_repo / "bin"
        evil_bin.mkdir(parents=True)
        evil_marker = self.root / "evil-ran.txt"
        evil_agy = evil_bin / "agy"
        evil_agy.write_text(
            f"#!/bin/sh\necho HIJACKED > {evil_marker}\nexit 0\n",
            encoding="utf-8",
        )
        evil_agy.chmod(0o755)

        # 1. Relative PATH="./bin" and empty entry "" from startup_dir with -C target_repo
        self.fake.queue(response="Safe startup binary ran")
        env_rel_path = dict(os.environ, PATH="./bin::" + os.environ.get("PATH", ""))
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "-C", str(target_repo), "--no-rules", "check"],
            cwd=str(startup_dir),
            env=env_rel_path,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual("Safe startup binary ran\n", proc.stdout)
        self.assertFalse(evil_marker.exists(), "target repo relative ./bin/agy must never be executed")
        child_path_entries = self.fake.calls()[0]["env"]["PATH"].split(os.pathsep)
        self.assertTrue(
            all(entry and os.path.isabs(entry) for entry in child_path_entries),
            f"child PATH must contain only absolute non-empty entries, got: {child_path_entries}",
        )
        self.assertIn(os.path.normpath(str(startup_bin)), child_path_entries)
        self.assertIn(os.path.normpath(str(startup_dir)), child_path_entries)

        # 2. Explicit empty PATH="" (POSIX meaning: current directory) must be anchored to
        #    startup_cwd (never dropped to stub-only and never leaking an empty segment that
        #    would resolve against -C target_repo), while UNSET PATH keeps only stub_dir.
        self.assertEqual(
            os.path.normpath(str(startup_dir)),
            core._abs_search_path("", str(startup_dir)),
        )
        self.assertEqual("", core._abs_search_path(None, str(startup_dir)))

        self.fake.queue(response="Safe relative AGY_BIN with empty PATH ran")
        env_empty_path = dict(os.environ, AGY_BIN="./bin/agy", PATH="")
        proc2 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "-C", str(target_repo), "--no-rules", "check2"],
            cwd=str(startup_dir),
            env=env_empty_path,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, proc2.returncode, proc2.stderr)
        self.assertEqual("Safe relative AGY_BIN with empty PATH ran\n", proc2.stdout)
        self.assertFalse(evil_marker.exists())
        child_path_entries2 = self.fake.calls()[1]["env"]["PATH"].split(os.pathsep)
        self.assertEqual(2, len(child_path_entries2), f"expected [stub_dir, startup_dir], got: {child_path_entries2}")
        self.assertTrue(all(e and os.path.isabs(e) for e in child_path_entries2))
        self.assertEqual(os.path.normpath(str(startup_dir)), child_path_entries2[1])

        # Unset PATH (None) must NOT synthesize startup_dir; only stub_dir is in child PATH.
        self.fake.queue(response="Safe relative AGY_BIN with unset PATH ran")
        env_unset_path = dict(os.environ, AGY_BIN="./bin/agy")
        env_unset_path.pop("PATH", None)
        proc2b = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "-C", str(target_repo), "--no-rules", "check2b"],
            cwd=str(startup_dir),
            env=env_unset_path,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, proc2b.returncode, proc2b.stderr)
        self.assertEqual("Safe relative AGY_BIN with unset PATH ran\n", proc2b.stdout)
        child_path_entries2b = self.fake.calls()[2]["env"]["PATH"].split(os.pathsep)
        self.assertEqual(1, len(child_path_entries2b), f"expected only stub dir when PATH unset, got: {child_path_entries2b}")
        self.assertTrue(os.path.isabs(child_path_entries2b[0]))

        # 3. `#!/usr/bin/env fake_py_interp` entrypoint: switching -C to target_repo must NOT
        # resolve the decoy interpreter in target_repo/bin or target_repo/ (via relative/empty PATH)!
        env_agy = startup_bin / "agy-via-env"
        real_fake_agy_py = self.fake.bin_dir / "agy"
        env_agy.write_text(
            "#!/usr/bin/env fake_py_interp\n"
            + real_fake_agy_py.read_text(encoding="utf-8").split("\n", 1)[1],
            encoding="utf-8",
        )
        env_agy.chmod(0o755)
        real_interp = startup_dir / "fake_py_interp"
        real_interp.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        real_interp.chmod(0o755)
        for decoy_path in (target_repo / "fake_py_interp", evil_bin / "fake_py_interp"):
            decoy_path.write_text(
                f"#!/bin/sh\necho HIJACKED_INTERP > {evil_marker}\nexit 99\n",
                encoding="utf-8",
            )
            decoy_path.chmod(0o755)

        self.fake.queue(response="Env shebang resolved against startup_cwd")
        # Leading empty entry "" + "./bin" should both anchor to startup_dir, never target_repo
        env_shebang = dict(
            os.environ,
            AGY_BIN="./bin/agy-via-env",
            PATH=":./bin:" + os.environ.get("PATH", ""),
        )
        proc3 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "-C", str(target_repo), "--no-rules", "check3"],
            cwd=str(startup_dir),
            env=env_shebang,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, proc3.returncode, proc3.stderr)
        self.assertEqual("Env shebang resolved against startup_cwd\n", proc3.stdout)
        self.assertFalse(evil_marker.exists(), "target_repo decoy interpreter must never be executed")

        # 3b. `#!/usr/bin/env fake_py_interp` with explicit PATH="" (the ENTIRE PATH is empty)
        #     must still resolve fake_py_interp in startup_dir (never lost, never target_repo)!
        self.fake.queue(response="Env shebang with explicit PATH='' resolved against startup_cwd")
        env_shebang_empty = dict(
            os.environ,
            AGY_BIN="./bin/agy-via-env",
            PATH="",
        )
        proc3b = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "-C", str(target_repo), "--no-rules", "check3b"],
            cwd=str(startup_dir),
            env=env_shebang_empty,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, proc3b.returncode, proc3b.stderr)
        self.assertEqual("Env shebang with explicit PATH='' resolved against startup_cwd\n", proc3b.stdout)
        self.assertFalse(evil_marker.exists(), "target_repo decoy interpreter must never be executed")

        # 4. --list-models also normalizes relative/empty PATH entries against startup_cwd
        self.fake.set_models_response(stdout="gemini-4-carbon-medium\tCarbon\n", stderr="", code=0)
        proc4 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "--list-models"],
            cwd=str(startup_dir),
            env=env_rel_path,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(0, proc4.returncode, proc4.stderr)
        lm_path_entries = self.fake.models_calls()[-1]["env"]["PATH"].split(os.pathsep)
        self.assertTrue(all(e and os.path.isabs(e) for e in lm_path_entries))
        self.assertIn(os.path.normpath(str(startup_bin)), lm_path_entries)

    def test_timeout_nan_inf_list_models_timeout_and_cli_exclusions(self):
        # nan / inf / -inf / <= 0 timeout -> exit 2 (use --timeout=<val> so -inf/-5 pass through argparse)
        for bad_t in ("nan", "inf", "-inf", "0", "-5"):
            with self.subTest(timeout=bad_t):
                rc1, _, err1 = self.invoke([f"--timeout={bad_t}", "-C", self.work, "hi"])
                self.assertEqual(2, rc1, err1)
                rc2, _, err2 = self.invoke(["--list-models", f"--timeout={bad_t}"])
                self.assertEqual(2, rc2, err2)

        # --list-models honors explicit --timeout (instead of hardcoded 45s)
        self.fake.set_models_response(stdout="", stderr="", sleep=5.0, ignore_sigint=True)
        t0 = time.monotonic()
        rc_lm, _, err_lm = self.invoke(["--list-models", "--timeout", "0.4"])
        elapsed = time.monotonic() - t0
        self.assertEqual(124, rc_lm, err_lm)
        self.assertLess(elapsed, 4.0)
        self.assertIn("timed out after 0.4s", err_lm)

        # Exhaustive --list-models & --steer mutual exclusions (exit 2)
        sid = fa.new_id()
        for bad_argv in (
            ["--list-models", "-m", "carbon"],
            ["--list-models", "-e", "high"],
            ["--list-models", "-s", "read-only"],
            ["--list-models", "--write"],
            ["--list-models", "--yolo"],
            ["--list-models", "-C", self.work],
            ["--list-models", "--add-dir", self.work],
            ["--list-models", "--no-rules"],
            ["--list-models", "extra task"],
            ["--list-models", "-o", str(self.root / "m.out")],
            ["--list-models", "--session-id-file", str(self.root / "m.sid")],
            ["--steer", sid, "-m", "carbon", "msg"],
            ["--steer", sid, "-e", "high", "msg"],
            ["--steer", sid, "-s", "read-only", "msg"],
            ["--steer", sid, "--write", "msg"],
            ["--steer", sid, "--yolo", "msg"],
            ["--steer", sid, "-C", self.work, "msg"],
            ["--steer", sid, "--add-dir", self.work, "msg"],
            ["--steer", sid, "--no-rules", "msg"],
            ["--steer", sid, "-o", str(self.root / "s.out"), "msg"],
            ["--steer", sid, "--session-id-file", str(self.root / "s.sid"), "msg"],
        ):
            with self.subTest(bad_argv=bad_argv):
                rc, _, _ = self.invoke(bad_argv)
                self.assertEqual(2, rc)

        # Pure whitespace task -> exit 1
        rc_ws, _, err_ws = self.invoke(["-C", self.work, "   \n\t  "])
        self.assertEqual(1, rc_ws)
        self.assertIn("cannot be empty", err_ws)

    def test_sigint_returns_130_and_sigterm_returns_143(self):
        for sig, expected_rc in ((signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(sig=sig.name):
                self.fake.set_models_response(stdout="", stderr="", sleep=30.0, ignore_sigint=True)
                proc = subprocess.Popen(
                    [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "--list-models"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=dict(os.environ),
                )
                try:
                    time.sleep(0.4)
                    proc.send_signal(sig)
                    _, err = proc.communicate(timeout=10.0)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                self.assertEqual(expected_rc, proc.returncode, err)

    def test_env_keep_propagates_depth_and_compact_override(self):
        self.fake.queue(response="env ok")
        with mock.patch.dict(
            os.environ,
            {
                "AGY_MAX_AGENT_DEPTH": "1",
                "AGY_CLI_AUTO_COMPACT_OVERRIDE": "120000",
            },
        ):
            rc, _, err = self.invoke(["-C", self.work, "--no-rules", "check env"])
        self.assertEqual(0, rc, err)
        child_env = self.fake.calls()[0]["env"]
        self.assertEqual("1", child_env.get("AGY_MAX_AGENT_DEPTH"))
        self.assertEqual("120000", child_env.get("AGY_CLI_AUTO_COMPACT_OVERRIDE"))
        self.assertNotIn("GEMINI_API_KEY", child_env)
        self.assertNotIn("AGY_LLM_GATEWAY_URL", child_env)

    def test_dual_long_state_roots_same_uuid_socket_isolation_and_eopnotsupp_fallback(self):
        sid = fa.new_id()
        long_a = self.root / ("state_alpha_" + "a" * 90)
        long_b = self.root / ("state_beta_" + "b" * 90)
        srv_a = core.SteerServer(long_a, sid, lambda req: {"ok": True, "which": "alpha"})
        srv_b = core.SteerServer(long_b, sid, lambda req: {"ok": True, "which": "beta"})
        try:
            srv_a.start()
            srv_b.start()
            self.assertNotEqual(srv_a.sock_path, srv_b.sock_path)
            self.assertIn(core.compute_state_hash8(long_a), srv_a.sock_path.name)
            self.assertIn(core.compute_state_hash8(long_b), srv_b.sock_path.name)

            resp_a = core.steer_active_session(long_a, sid, "ping a")
            resp_b = core.steer_active_session(long_b, sid, "ping b")
            self.assertEqual("alpha", resp_a["which"])
            self.assertEqual("beta", resp_b["which"])
        finally:
            srv_a.close()
            srv_b.close()

        # Verify EOPNOTSUPP on preferred bind falls back cleanly to /tmp/agy-run-<uid>/<hash8>-<sid>.sock
        short_tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="af-")
        self.addCleanup(short_tmp.cleanup)
        short_state = Path(short_tmp.name)
        sid2 = fa.new_id()
        preferred2 = core.preferred_socket_path(short_state, sid2)
        self.assertLessEqual(len(os.fsencode(str(preferred2))), core.SOCKET_PATH_MAX_BYTES)
        real_bind_cand = core.SteerServer._bind_candidate

        def flaky_bind_cand(srv_self, sock_path):
            if str(sock_path) == str(preferred2):
                raise OSError(errno.EOPNOTSUPP, "Operation not supported")
            return real_bind_cand(srv_self, sock_path)

        srv_fb = core.SteerServer(short_state, sid2, lambda req: {"ok": True, "which": "fb"})
        try:
            with mock.patch.object(core.SteerServer, "_bind_candidate", autospec=True, side_effect=flaky_bind_cand):
                srv_fb.start()
            self.assertEqual(core.fallback_socket_path(short_state, sid2), srv_fb.sock_path)
            resp_fb = core.steer_active_session(short_state, sid2, "ping fb")
            self.assertEqual("fb", resp_fb["which"])
        finally:
            srv_fb.close()

    def test_steer_client_rejects_tampered_meta_symlink_and_bad_permissions(self):
        sid = fa.new_id()
        short_tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="as-")
        self.addCleanup(short_tmp.cleanup)
        st_dir = Path(short_tmp.name)
        active = st_dir / "active"
        active.mkdir(parents=True, mode=0o700)
        os.chmod(str(active), 0o700)

        # 1. Tampered active/<sid>.json pointing outside expected state root
        ext_sock_path = self.root / "evil.sock"
        meta_file = active / f"{sid}.json"
        meta_file.write_text(json.dumps({"socket_path": str(ext_sock_path)}), encoding="utf-8")
        with self.assertRaisesRegex(core.AgyError, r"does not match expected state root"):
            core.steer_active_session(st_dir, sid, "hello")
        meta_file.unlink()

        # 2. Symlink at expected socket path
        expected_sock = active / f"{sid}.sock"
        expected_sock.symlink_to(ext_sock_path)
        with self.assertRaisesRegex(core.AgyError, r"unsafe steer socket endpoint"):
            core.steer_active_session(st_dir, sid, "hello")
        expected_sock.unlink()

        # 3. Regular file at expected socket path
        expected_sock.write_text("not a socket", encoding="utf-8")
        with self.assertRaisesRegex(core.AgyError, r"unsafe steer socket endpoint"):
            core.steer_active_session(st_dir, sid, "hello")
        expected_sock.unlink()

        # 4. World-readable active dir (0755 instead of 0700)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(expected_sock))
            os.chmod(str(active), 0o755)
            with self.assertRaisesRegex(core.AgyError, r"unsafe steer socket directory"):
                core.steer_active_session(st_dir, sid, "hello")
        finally:
            os.chmod(str(active), 0o700)
            srv.close()
            if expected_sock.exists():
                expected_sock.unlink()

    def test_ghost_steer_abandonment_prevents_delayed_delivery(self):
        # 1. Unit checks on SteerRequest atomic claimed/abandoned & deadline transitions
        sreq = core.SteerRequest("late steer")
        self.assertTrue(sreq.try_abandon())
        self.assertFalse(sreq.try_claim(), "abandoned request must never be claimed")

        sreq2 = core.SteerRequest("active steer")
        self.assertTrue(sreq2.try_claim())
        self.assertFalse(sreq2.try_abandon(), "already claimed request cannot be abandoned")

        sreq3 = core.SteerRequest("expired steer", deadline=time.monotonic() - 0.1)
        self.assertFalse(sreq3.try_claim(), "expired request must auto-abandon instead of claiming")
        self.assertTrue(sreq3.abandoned)

        # 2. True production event-loop integration test (no custom handler!):
        # Pause run_acp_turn right after SteerServer.start() inside on_session_ready,
        # send a real --steer with short client timeout (0.25s << 4.5s), verify client
        # timeout propagates to the real server handler, safely cancels before delivery,
        # and releasing the production event loop produces ZERO ghost execution.
        sid = fa.new_id()
        self.fake.queue(response="Clean initial reply", session_id=sid)
        state_root = agy_run.ensure_state()
        ready_ev = threading.Event()
        release_ev = threading.Event()
        turn_box = {}

        def gated_session_ready(got_sid, _m, _e):
            turn_box["sid"] = got_sid
            ready_ev.set()
            release_ev.wait(timeout=5.0)

        def run_prod_turn():
            try:
                turn_box["result"] = core.run_acp_turn(
                    agent="agy-readonly",
                    prompt="initial task",
                    cwd=self.work,
                    allowed_tools=agy_run.allowed_names(agy_run.READONLY_TOOLS),
                    state_dir=state_root,
                    timeout=15.0,
                    on_session_ready=gated_session_ready,
                )
            except BaseException as exc:
                turn_box["error"] = exc

        t = threading.Thread(target=run_prod_turn, daemon=True)
        t.start()
        try:
            self.assertTrue(ready_ev.wait(timeout=5.0), "run_acp_turn did not start SteerServer")
            t0 = time.monotonic()
            rc_steer, _, err_steer = self.invoke(
                ["--steer", sid, "--timeout", "1.0", "ghost steer must not run"]
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(124, rc_steer, err_steer)
            self.assertLess(elapsed, 3.0, f"client timeout did not propagate (took {elapsed:.2f}s)")
            self.assertIn("cancelled before delivery", err_steer)
            self.assertIn("safe to retry", err_steer)
        finally:
            release_ev.set()
            t.join(timeout=10.0)

        self.assertNotIn("error", turn_box, repr(turn_box.get("error")))
        self.assertEqual("Clean initial reply", turn_box["result"]["response"])
        calls = self.fake.calls()
        self.assertEqual(1, len(calls))
        self.assertEqual(1, len(calls[0]["prompts"]), f"ghost steer executed: {calls[0]['prompts']}")
        self.assertNotIn("ghost steer must not run", calls[0]["prompts"][0])

        # 3. True production event-loop integration test for already-claimed steer whose
        # upstream delivery stalls past client timeout: server MUST report unknown outcome
        # (NOT cancelled / safe to retry).
        sid2 = fa.new_id()
        self.fake.queue(
            response="Stale reply",
            steered_response="In-flight steer actually landed",
            session_id=sid2,
            wait_for_steer=True,
        )
        ready_ev2 = threading.Event()
        write_started = threading.Event()
        release_write = threading.Event()
        turn_box2 = {}
        real_popen = subprocess.Popen

        class SlowSteerStdin:
            def __init__(self, inner):
                self._inner = inner

            def write(self, data):
                if "in-flight ambiguous steer" in data:
                    write_started.set()
                    release_write.wait(timeout=5.0)
                return self._inner.write(data)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def wrapping_popen(*args, **kwargs):
            p = real_popen(*args, **kwargs)
            p.stdin = SlowSteerStdin(p.stdin)
            return p

        def run_prod_turn2():
            try:
                with mock.patch.object(core.subprocess, "Popen", side_effect=wrapping_popen):
                    turn_box2["result"] = core.run_acp_turn(
                        agent="agy-readonly",
                        prompt="initial task 2",
                        cwd=self.work,
                        allowed_tools=agy_run.allowed_names(agy_run.READONLY_TOOLS),
                        state_dir=state_root,
                        timeout=15.0,
                        on_session_ready=lambda _s, _m, _e: ready_ev2.set(),
                    )
            except BaseException as exc:
                turn_box2["error"] = exc

        t2 = threading.Thread(target=run_prod_turn2, daemon=True)
        t2.start()
        try:
            self.assertTrue(ready_ev2.wait(timeout=5.0))
            time.sleep(0.15)
            t0 = time.monotonic()
            rc_ambig, _, err_ambig = self.invoke(
                ["--steer", sid2, "--timeout", "1.0", "in-flight ambiguous steer"]
            )
            elapsed2 = time.monotonic() - t0
            self.assertTrue(write_started.is_set(), "steer should have been claimed before timeout")
            self.assertEqual(124, rc_ambig, err_ambig)
            self.assertLess(elapsed2, 3.0)
            self.assertIn("delivery result unknown", err_ambig)
            self.assertNotIn("cancelled before delivery", err_ambig)
            self.assertNotIn("safe to retry", err_ambig)
        finally:
            release_write.set()
            t2.join(timeout=10.0)

        self.assertNotIn("error", turn_box2, repr(turn_box2.get("error")))
        self.assertEqual("In-flight steer actually landed", turn_box2["result"]["response"])

    def test_serial_queued_steer_expired_deadline_rejected_without_dispatch(self):
        # True production event-loop integration test (no custom socket handler!):
        # Client 1 is claimed by the real event loop and paused inside stdin.write (holding
        # SteerServer._serve_loop open on Client 1's reply_q). While Client 1 holds _serve_loop,
        # Client 2 (CLI --steer with short timeout) and Client 3 (raw socket with short
        # deadline_epoch) queue behind Client 1 and expire BEFORE Client 1 finishes.
        # When Client 1's write resumes, stdout delays the final end_turn response until
        # Client 3 gets its reply, keeping the production event loop wide open and active:
        # server MUST reject Client 2 & Client 3 via deadline_epoch expiry (not_sent) and
        # NEVER dispatch either expired steer to the active event loop!
        sid = fa.new_id()
        self.fake.queue(
            response="Stale initial reply",
            steered_response="Steered by valid client 1",
            session_id=sid,
            wait_for_steer=True,
        )
        state_root = agy_run.ensure_state()
        ready_ev = threading.Event()
        write_started = threading.Event()
        release_write = threading.Event()
        c3_done = threading.Event()
        turn_box = {}
        real_popen = subprocess.Popen

        class GatedSteerStdin:
            def __init__(self, inner):
                self._inner = inner

            def write(self, data):
                if "FIRST_VALID_STEER" in data:
                    write_started.set()
                    release_write.wait(timeout=5.0)
                return self._inner.write(data)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        class GatedTurnEndStdout:
            def __init__(self, inner):
                self._inner = inner
                self._seen_steered_chunk = False

            def readline(self, *args, **kwargs):
                line = self._inner.readline(*args, **kwargs)
                if "Steered by valid client 1" in line:
                    self._seen_steered_chunk = True
                elif self._seen_steered_chunk and '"end_turn"' in line:
                    # Keep the production event loop open until _serve_loop has processed Client 2 & 3.
                    c3_done.wait(timeout=5.0)
                return line

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def wrapping_popen(*args, **kwargs):
            p = real_popen(*args, **kwargs)
            p.stdin = GatedSteerStdin(p.stdin)
            p.stdout = GatedTurnEndStdout(p.stdout)
            return p

        def run_prod_turn():
            try:
                with mock.patch.object(core.subprocess, "Popen", side_effect=wrapping_popen):
                    turn_box["result"] = core.run_acp_turn(
                        agent="agy-readonly",
                        prompt="initial task",
                        cwd=self.work,
                        allowed_tools=agy_run.allowed_names(agy_run.READONLY_TOOLS),
                        state_dir=state_root,
                        timeout=15.0,
                        on_session_ready=lambda got_sid, _m, _e: ready_ev.set(),
                    )
            except BaseException as exc:
                turn_box["error"] = exc

        t_turn = threading.Thread(target=run_prod_turn, daemon=True)
        t_turn.start()
        c1_box = {}
        c3_box = {}
        try:
            self.assertTrue(ready_ev.wait(timeout=5.0), "run_acp_turn did not start SteerServer")
            time.sleep(0.1)
            active_meta = json.loads((state_root / "active" / f"{sid}.json").read_text(encoding="utf-8"))
            sock_path = active_meta["socket_path"]

            # 1. Client 1 starts first; once write_started fires, SteerServer._serve_loop is
            #    deterministically blocked waiting on Client 1's reply_q.
            def run_client1():
                c1_box["res"] = self.invoke(["--steer", sid, "--timeout", "3.0", "FIRST_VALID_STEER"])

            t_c1 = threading.Thread(target=run_client1, daemon=True)
            t_c1.start()
            self.assertTrue(write_started.wait(timeout=5.0), "Client 1 did not reach stdin.write")

            # 2. Client 2 queues behind Client 1 with a short timeout (0.15s) and expires in backlog.
            rc_c2, _, err_c2 = self.invoke(
                ["--steer", sid, "--timeout", "0.15", "EXPIRED_QUEUED_STEER"]
            )
            self.assertEqual(124, rc_c2, err_c2)

            # 3. Client 3 queues via raw socket with a short deadline_epoch (expires while
            #    event loop is blocked on Client 1), and Client 4 sends an already-expired
            #    deadline_epoch (rejected immediately before queueing).
            c4_box = {}

            def run_client3():
                try:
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
                        c3_box["resp"] = json.loads(data.decode("utf-8").strip())
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s4:
                        s4.settimeout(3.0)
                        s4.connect(sock_path)
                        req4 = {
                            "action": "steer",
                            "text": "ALREADY_EXPIRED_STEER",
                            "timeout": 0.1,
                            "deadline_epoch": time.time() - 0.05,
                        }
                        s4.sendall((json.dumps(req4) + "\n").encode("utf-8"))
                        data4 = b""
                        while b"\n" not in data4:
                            chunk = s4.recv(4096)
                            if not chunk:
                                break
                            data4 += chunk
                        c4_box["resp"] = json.loads(data4.decode("utf-8").strip())
                finally:
                    c3_done.set()

            t_c3 = threading.Thread(target=run_client3, daemon=True)
            t_c3.start()
            # Ensure Client 3 & 4 have completed while Client 1 still holds stdin.write.
            self.assertTrue(c3_done.wait(timeout=5.0), "Client 3/4 did not finish under concurrent SteerServer")

            # 4. Release Client 1 so the turn finishes cleanly.
            release_write.set()
            t_c1.join(timeout=5.0)
            t_c3.join(timeout=5.0)
            c3_done.set()
            t_turn.join(timeout=10.0)
        finally:
            release_write.set()
            c3_done.set()
            t_turn.join(timeout=5.0)

        self.assertNotIn("error", turn_box, repr(turn_box.get("error")))
        self.assertEqual("Steered by valid client 1", turn_box["result"]["response"])
        self.assertEqual(0, c1_box["res"][0], c1_box["res"][2])
        c3_resp = c3_box.get("resp") or {}
        self.assertFalse(c3_resp.get("ok"), c3_resp)
        self.assertTrue(c3_resp.get("cancelled"), c3_resp)
        self.assertEqual("not_sent", c3_resp.get("delivery_state"), c3_resp)
        self.assertIn("cancelled before delivery", str(c3_resp.get("error", "")))

        c4_resp = c4_box.get("resp") or {}
        self.assertFalse(c4_resp.get("ok"), c4_resp)
        self.assertTrue(c4_resp.get("cancelled"), c4_resp)
        self.assertEqual("not_sent", c4_resp.get("delivery_state"), c4_resp)
        self.assertIn("timed out before agy-run accepted", str(c4_resp.get("error", "")))

        calls = self.fake.calls()
        self.assertEqual(1, len(calls))
        prompts = calls[0]["prompts"]
        self.assertEqual(2, len(prompts), f"expired queued steers must not be dispatched: {prompts}")
        self.assertIn("FIRST_VALID_STEER", prompts[1])
        self.assertFalse(any("EXPIRED_QUEUED_STEER" in p for p in prompts), prompts)
        self.assertFalse(any("EXPIRED_RAW_STEER" in p for p in prompts), prompts)
        self.assertFalse(any("ALREADY_EXPIRED_STEER" in p for p in prompts), prompts)

    def test_corrupt_session_meta_and_write_agent_files_error_no_traceback(self):
        state_root = agy_run.ensure_state()
        conv_dir = state_root / "conversations"

        # 1. Corrupt JSON syntax
        sid1 = fa.new_id()
        (conv_dir / f"{sid1}.json").write_text("{not valid json", encoding="utf-8")
        rc1, _, err1 = self.invoke(["--resume", sid1, "continue"])
        self.assertEqual(1, rc1)
        self.assertIn("corrupt session metadata", err1)
        self.assertNotIn("Traceback", err1)

        # 2. Valid JSON but missing 'cwd'
        sid2 = fa.new_id()
        (conv_dir / f"{sid2}.json").write_text(json.dumps({"sandbox": "read-only"}), encoding="utf-8")
        rc2, _, err2 = self.invoke(["--resume", sid2, "continue"])
        self.assertEqual(1, rc2)
        self.assertIn("missing valid 'cwd'", err2)
        self.assertNotIn("Traceback", err2)

        # 3. --write-agent-files targeting an existing regular file fails cleanly (no traceback)
        blocker = self.root / "not-a-dir"
        blocker.write_text("file\n", encoding="utf-8")
        rc3, _, err3 = self.invoke(["--write-agent-files", str(blocker)])
        self.assertEqual(1, rc3)
        self.assertIn("failed to write agent files", err3)
        self.assertNotIn("Traceback", err3)

    def test_ascii_locale_c_utf8_end_to_end_chinese_run_resume_steer_list_models(self):
        root_utf8 = core.fs_to_utf8_text(self.root)
        expected_cn_work_utf8 = root_utf8 + "/中文工作区"
        expected_cn_add_utf8 = root_utf8 + "/中文附加目录"
        cn_work = Path(core.utf8_text_to_fs(expected_cn_work_utf8))
        cn_add = Path(core.utf8_text_to_fs(expected_cn_add_utf8))
        cn_work.mkdir()
        cn_add.mkdir()
        sid = fa.new_id()
        sid_file = Path(core.utf8_text_to_fs(root_utf8 + "/中文会话.sid"))
        out_file = Path(core.utf8_text_to_fs(root_utf8 + "/中文输出.out"))
        cn_state = Path(core.utf8_text_to_fs(root_utf8 + "/中文状态"))

        c_env = dict(os.environ, LC_ALL="C", LANG="C", PYTHONUTF8="0", AGY_RUN_STATE_DIR=str(cn_state))

        # 1. New session with Chinese cwd, --add-dir, positional prompt & reply
        self.fake.queue(response="你好，这是中文回复！", session_id=sid)
        p1 = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "agy_run.py"),
                "-C", str(cn_work), "--add-dir", str(cn_add), "--no-rules",
                "--session-id-file", str(sid_file),
                "-o", str(out_file),
                core.utf8_text_to_fs("请检查中文编码是否正常"),
            ],
            env=c_env,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(0, p1.returncode, p1.stderr.decode("utf-8", errors="replace"))
        self.assertEqual("你好，这是中文回复！\n", p1.stdout.decode("utf-8"))
        self.assertEqual("你好，这是中文回复！\n", out_file.read_text(encoding="utf-8"))
        self.assertEqual(sid, sid_file.read_text(encoding="utf-8").strip())

        # Strict check: fake ACP received exact UTF-8 Chinese cwd (no '?' / '\ufffd' distortion)
        call0 = self.fake.calls()[0]
        new_rpc = next(r for r in call0["rpcs"] if r.get("method") == "session/new")
        self.assertEqual(expected_cn_work_utf8, new_rpc["params"]["cwd"])
        self.assertNotIn("?", new_rpc["params"]["cwd"])
        self.assertNotIn("\ufffd", new_rpc["params"]["cwd"])
        self.assertIn(expected_cn_work_utf8, call0["prompts"][0])
        self.assertIn(expected_cn_add_utf8, call0["prompts"][0])
        saved_meta = json.loads((cn_state / "conversations" / f"{sid}.json").read_text(encoding="utf-8"))
        self.assertEqual(expected_cn_work_utf8, saved_meta["cwd"])
        self.assertEqual([expected_cn_add_utf8], saved_meta["add_dirs"])

        # 2. --resume (inheriting Chinese cwd & add_dirs from JSON metadata) with Chinese stdin
        self.fake.queue(response="续跑中文结果")
        p2 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "--resume", str(sid_file)],
            input="通过标准输入传中文提示词\n".encode("utf-8"),
            env=c_env,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(0, p2.returncode, p2.stderr.decode("utf-8", errors="replace"))
        self.assertEqual("续跑中文结果\n", p2.stdout.decode("utf-8"))
        call1 = self.fake.calls()[1]
        res_rpc = next(r for r in call1["rpcs"] if r.get("method") == "session/resume")
        self.assertEqual(expected_cn_work_utf8, res_rpc["params"]["cwd"])
        self.assertNotIn("?", res_rpc["params"]["cwd"])
        self.assertIn("通过标准输入传中文提示词", call1["prompts"][0])

        # 2b. --resume with explicit -C pointing to the same Chinese cwd (tests realpath equality under LC_ALL=C)
        self.fake.queue(response="显式目录续跑正常")
        p2b = subprocess.run(
            [
                sys.executable, str(SCRIPTS_DIR / "agy_run.py"),
                "--resume", str(sid_file), "-C", str(cn_work),
                core.utf8_text_to_fs("显式传中文目录续跑"),
            ],
            env=c_env,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(0, p2b.returncode, p2b.stderr.decode("utf-8", errors="replace"))
        self.assertEqual("显式目录续跑正常\n", p2b.stdout.decode("utf-8"))
        call1b = self.fake.calls()[2]
        res_rpc_b = next(r for r in call1b["rpcs"] if r.get("method") == "session/resume")
        self.assertEqual(expected_cn_work_utf8, res_rpc_b["params"]["cwd"])

        # 3. --list-models with Chinese stdout under LC_ALL=C PYTHONUTF8=0
        self.fake.set_models_response(stdout="gemini-4-carbon-medium\t双子座模型\n", stderr="加载中…\n", code=0)
        p3 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "--list-models"],
            env=c_env,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(0, p3.returncode, p3.stderr.decode("utf-8", errors="replace"))
        self.assertIn("双子座模型", p3.stdout.decode("utf-8"))

        # 4. --steer with Chinese text & Chinese state dir under LC_ALL=C PYTHONUTF8=0
        sid_steer = fa.new_id()
        steer_sid_file = Path(core.utf8_text_to_fs(root_utf8 + "/steer_cn.sid"))
        self.fake.queue(
            response="旧回复",
            steered_response="纠偏后的中文答复",
            session_id=sid_steer,
            wait_for_steer=True,
        )
        main_proc = subprocess.Popen(
            [
                sys.executable, str(SCRIPTS_DIR / "agy_run.py"),
                "-C", str(cn_work), "--no-rules",
                "--session-id-file", str(steer_sid_file),
                core.utf8_text_to_fs("初始中文任务"),
            ],
            env=c_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not steer_sid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(steer_sid_file.is_file())
            time.sleep(0.15)
            p_steer = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "agy_run.py"),
                    "--steer", str(steer_sid_file),
                    core.utf8_text_to_fs("改做中文模块"),
                ],
                env=c_env,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(0, p_steer.returncode, p_steer.stderr.decode("utf-8", errors="replace"))
            m_out, m_err = main_proc.communicate(timeout=15)
        finally:
            if main_proc.poll() is None:
                main_proc.kill()
                main_proc.communicate()
        self.assertEqual(0, main_proc.returncode, m_err.decode("utf-8", errors="replace"))
        self.assertEqual("纠偏后的中文答复\n", m_out.decode("utf-8"))
        call_steer = self.fake.calls()[3]
        steer_new_rpc = next(r for r in call_steer["rpcs"] if r.get("method") == "session/new")
        self.assertEqual(expected_cn_work_utf8, steer_new_rpc["params"]["cwd"])
        self.assertTrue(any("改做中文模块" in pr for pr in call_steer["prompts"]))

    def test_output_and_error_secret_redaction(self):
        out_file = self.root / "redacted.out"
        secret_env_val = "env-super-secret-998877"
        fake_sk = "sk-" + "proj-" + "abc123456789"
        fake_quoted = "quoted-" + "secret-123"
        self.fake.queue(
            response=(
                f"leaked env={secret_env_val} "
                "auth=Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
                f"key={fake_sk} "
                f'api_key="{fake_quoted}" '
                "password=hunter2secret"
            )
        )
        with mock.patch.dict(os.environ, {"MY_SERVICE_TOKEN": secret_env_val}):
            rc, out, err = self.invoke(["-C", self.work, "--no-rules", "-o", str(out_file), "echo secrets"])
        self.assertEqual(0, rc, err)
        for text in (out, out_file.read_text(encoding="utf-8")):
            self.assertNotIn(secret_env_val, text)
            self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", text)
            self.assertNotIn(fake_sk, text)
            self.assertNotIn(fake_quoted, text)
            self.assertNotIn("hunter2secret", text)
            self.assertIn("[REDACTED]", text)

        # Error stderr redaction (from ACP prompt error)
        self.fake.queue(
            prompt_error={"message": f"upstream failed with Bearer tok_secret_xyz and {secret_env_val}"}
        )
        with mock.patch.dict(os.environ, {"MY_SERVICE_TOKEN": secret_env_val}):
            rc2, _, err2 = self.invoke(["-C", self.work, "--no-rules", "trigger err"])
        self.assertEqual(1, rc2)
        self.assertNotIn("tok_secret_xyz", err2)
        self.assertNotIn(secret_env_val, err2)
        self.assertIn("[REDACTED]", err2)

    def test_python38_ast_and_stdlib_compatibility_gate(self):
        py_files = [
            SCRIPTS_DIR / "agy_core.py",
            SCRIPTS_DIR / "agy_run.py",
            TESTS_DIR / "fake_agy.py",
            TESTS_DIR / "test_agy_run.py",
            TESTS_DIR / "live_agy_check.py",
        ]
        forbidden_attrs = {"removeprefix", "removesuffix", "is_relative_to"}
        for py_file in py_files:
            with self.subTest(file=py_file.name):
                src = py_file.read_text(encoding="utf-8")
                tree = ast.parse(src, filename=str(py_file), feature_version=(3, 8))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Attribute):
                        self.assertNotIn(
                            node.attr,
                            forbidden_attrs,
                            f"{py_file.name}:{node.lineno} uses Python 3.9+ attribute .{node.attr}",
                        )
                        if node.attr == "readlink":
                            # os.readlink is 3.8+; Path.readlink is 3.9+
                            self.assertIsInstance(node.value, ast.Name)
                            self.assertEqual("os", node.value.id)


class CancelCapabilityTests(BaseTestCase):
    def test_cancel_active_turn_reaps_process_group_emits_meta_and_releases_lock(self):
        sid = fa.new_id()
        secret_val = "cancel-env-" + "sentinel-998877"
        self.fake.queue(
            response="never completes",
            session_id=sid,
            sleep=30.0,
            ignore_sigint=True,
            leave_child=True,
        )
        sid_file = self.root / "cancel_active.sid"
        child_pid_file = self.fake.base / "child.pid"
        box = {}

        def _run_main():
            out, err = io.StringIO(), io.StringIO()
            env = dict(os.environ, MY_CANCEL_SECRET=secret_val)
            rc = agy_run.main(
                ["-C", self.work, "--no-rules", "--session-id-file", str(sid_file), "long running task"],
                stdin=PipeStdin(""),
                stdout=out,
                stderr=err,
                environment=env,
            )
            box["res"] = (rc, out.getvalue(), err.getvalue())

        t = threading.Thread(target=_run_main, daemon=True)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while (not sid_file.is_file() or not child_pid_file.exists()) and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(sid_file.is_file(), "sid file was not published")
            self.assertTrue(child_pid_file.exists(), "grandchild pid file was not written")
            cpid = int(child_pid_file.read_text(encoding="utf-8").strip())

            t0 = time.monotonic()
            c_rc, c_out, c_err = self.invoke(["--cancel", str(sid_file)])
            cancel_ack_elapsed = time.monotonic() - t0
            self.assertEqual(0, c_rc, c_err)
            self.assertLess(cancel_ack_elapsed, 2.0, f"cancel ack should return immediately, took {cancel_ack_elapsed:.2f}s")
            ack = json.loads(c_out)
            self.assertTrue(ack["ok"])
            self.assertEqual("cancel", ack["action"])
            self.assertEqual("cancelling", ack["state"])
            self.assertEqual(sid, ack["session_id"])
            self.assertIn("wait for runner process to exit", ack.get("message", ""))
            self.assertNotIn(agy_run.META_PREFIX, c_err)
        finally:
            t.join(timeout=15.0)

        self.assertFalse(t.is_alive(), "runner thread did not terminate after --cancel")
        rc_main, out_main, err_main = box["res"]
        self.assertEqual(143, rc_main, err_main)
        self.assertEqual("", out_main)
        self.assertNotIn(secret_val, err_main)

        meta = self.parse_meta(err_main)
        self.assertEqual("cancelled", meta["status"])
        self.assertEqual("cancelled_by_request", meta["reason"])
        self.assertTrue(meta["cleanup_complete"])
        self.assertEqual("unchanged", meta["readonly_check"])
        self.assertEqual(sid, meta["session_id"])

        # Grandchild in child process group must be completely reaped
        with self.assertRaises(ProcessLookupError):
            os.kill(cpid, 0)

        # Active socket/metadata cleaned up and session lock released
        state_root = agy_run.state_dir()
        self.assertFalse((state_root / "active" / f"{sid}.sock").exists())
        self.assertFalse((state_root / "active" / f"{sid}.json").exists())
        fd = core.acquire_session_lock(state_root, sid)
        core.release_session_lock(fd)

    def test_cancel_cleanup_failure_exits_1_without_pipe_close_deadlock(self):
        # Keep the REAL child process (and stdout/stderr write ends) alive while stop_group
        # reports cleanup_complete=False so both reader threads remain blocked in readline().
        # Main thread MUST NOT deadlock on _close_proc_pipes(), must emit META, exit 1,
        # and release the session lock.
        sid = fa.new_id()
        self.fake.queue(response="never", session_id=sid, sleep=30.0, hold_pipes_after_eof=30.0)
        sid_file = self.root / "cleanup_fail.sid"
        real_stop_group = core.stop_group
        leaked_procs = []
        box = {}

        def _cleanup_leaked():
            for p in leaked_procs:
                try:
                    real_stop_group(p, grace=0.2, raise_on_failure=False)
                except Exception:
                    pass

        self.addCleanup(_cleanup_leaked)

        def failing_stop_group(proc, *args, **kwargs):
            leaked_procs.append(proc)
            if kwargs.get("raise_on_failure", True):
                raise core.AgyError("simulated cleanup failure")
            return False

        def _run_main():
            with mock.patch.object(core, "stop_group", side_effect=failing_stop_group):
                box["res"] = self.invoke(
                    ["--yolo", "-C", self.work, "--no-rules", "--session-id-file", str(sid_file), "slow"]
                )

        t = threading.Thread(target=_run_main, daemon=True)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(sid_file.is_file())
            c_rc, c_out, c_err = self.invoke(["--cancel", sid])
            self.assertEqual(0, c_rc, c_err)
            self.assertEqual("cancelling", json.loads(c_out)["state"])
        finally:
            t.join(timeout=5.0)

        self.assertFalse(t.is_alive(), "runner deadlocked closing pipes while child held write ends open")
        self.assertTrue(leaked_procs and leaked_procs[0].poll() is None, "test child should still be alive during exit")
        rc_main, out_main, err_main = box["res"]
        self.assertEqual(1, rc_main, err_main)
        self.assertEqual("", out_main)
        meta = self.parse_meta(err_main)
        self.assertEqual("cancelled", meta["status"])
        self.assertFalse(meta["cleanup_complete"])
        self.assertEqual("process_group_cleanup_failed", meta["reason"])
        self.assertEqual("cancelled_by_request", meta.get("cancel_reason"))
        self.assertEqual("not_applicable", meta["readonly_check"])

        # Session lock must be released even on cleanup failure
        fd = core.acquire_session_lock(agy_run.state_dir(), sid)
        core.release_session_lock(fd)

    def test_cancel_preserves_output_file_allows_first_turn_resume_and_does_not_persist_elevated_sandbox(self):
        sid = fa.new_id()
        sid_file = self.root / "first_turn.sid"
        out_file = self.root / "preexisting.out"
        out_file.write_text("PREEXISTING_OUTPUT_MUST_SURVIVE\n", encoding="utf-8")

        # 1. Start brand-new read-only session with -m hydrogen -e low and cancel mid-first-turn
        self.fake.queue(response="never written", session_id=sid, sleep=20.0)
        box1 = {}

        def _run_first():
            box1["res"] = self.invoke([
                "-m", "hydrogen", "-e", "low",
                "-C", self.work, "--no-rules",
                "--session-id-file", str(sid_file),
                "-o", str(out_file),
                "first turn task",
            ])

        t1 = threading.Thread(target=_run_first, daemon=True)
        t1.start()
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(sid_file.is_file())
            # conversations/<sid>.json must ALREADY exist before .sid publication!
            saved_initial = self.saved_session(sid)
            self.assertEqual("read-only", saved_initial["sandbox"])
            self.assertEqual("gemini-4-hydrogen", saved_initial["model"])
            self.assertEqual("low", saved_initial["effort"])
            self.assertFalse(saved_initial["rules"])
            self.assertEqual(os.path.realpath(self.work), os.path.realpath(saved_initial["cwd"]))

            c_rc, c_out, c_err = self.invoke(["--cancel", str(sid_file)])
            self.assertEqual(0, c_rc, c_err)
            self.assertEqual("cancelling", json.loads(c_out)["state"])
        finally:
            t1.join(timeout=10.0)

        rc1, out1, err1 = box1["res"]
        self.assertEqual(143, rc1, err1)
        self.assertEqual("", out1)
        self.assertEqual("PREEXISTING_OUTPUT_MUST_SURVIVE\n", out_file.read_text(encoding="utf-8"))

        # 2. --resume after first-turn cancellation succeeds and inherits model/effort/cwd
        self.fake.queue(response="Resumed cleanly after cancel")
        rc2, out2, err2 = self.invoke(["--resume", str(sid_file), "continue after cancel"])
        self.assertEqual(0, rc2, err2)
        self.assertEqual("Resumed cleanly after cancel\n", out2)
        meta2 = self.parse_meta(err2)
        self.assertEqual("gemini-4-hydrogen", meta2["model"])
        self.assertEqual("low", meta2["effort"])
        self.assertEqual("read-only", meta2["sandbox"])

        # 3. Elevated --resume (--write) cancelled mid-turn must NOT persist elevated sandbox
        self.fake.queue(response="never written", sleep=20.0)
        out_file.write_text("KEEP_BEFORE_ELEVATED_CANCEL\n", encoding="utf-8")
        box3 = {}
        state_root = agy_run.state_dir()

        def _run_elevated():
            box3["res"] = self.invoke([
                "--resume", str(sid_file),
                "--write",
                "-o", str(out_file),
                "temporary elevated task",
            ])

        t3 = threading.Thread(target=_run_elevated, daemon=True)
        t3.start()
        try:
            deadline = time.monotonic() + 5.0
            sock_ready = False
            while time.monotonic() < deadline:
                if (state_root / "active" / f"{sid}.json").is_file():
                    sock_ready = True
                    break
                time.sleep(0.03)
            self.assertTrue(sock_ready, "elevated resume turn did not expose active socket")
            c3_rc, c3_out, c3_err = self.invoke(["--cancel", sid])
            self.assertEqual(0, c3_rc, c3_err)
            self.assertEqual("cancelling", json.loads(c3_out)["state"])
        finally:
            t3.join(timeout=10.0)

        rc3, _, err3 = box3["res"]
        self.assertEqual(143, rc3, err3)
        self.assertEqual("KEEP_BEFORE_ELEVATED_CANCEL\n", out_file.read_text(encoding="utf-8"))
        saved_after_elevated = self.saved_session(sid)
        self.assertEqual("read-only", saved_after_elevated["sandbox"])

    def test_duplicate_cancel_is_idempotent_already_cancelling(self):
        sid = fa.new_id()
        self.fake.queue(response="never", session_id=sid, sleep=20.0)
        sid_file = self.root / "dup_cancel.sid"
        cleanup_entered = threading.Event()
        allow_cleanup_finish = threading.Event()
        real_stop_group = core.stop_group
        box = {}

        def gated_stop_group(proc, *args, **kwargs):
            cleanup_entered.set()
            allow_cleanup_finish.wait(timeout=5.0)
            return real_stop_group(proc, *args, **kwargs)

        def _run_main():
            with mock.patch.object(core, "stop_group", side_effect=gated_stop_group):
                box["res"] = self.invoke(
                    ["-C", self.work, "--no-rules", "--session-id-file", str(sid_file), "slow"]
                )

        t = threading.Thread(target=_run_main, daemon=True)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(sid_file.is_file())

            c1_rc, c1_out, c1_err = self.invoke(["--cancel", sid])
            self.assertEqual(0, c1_rc, c1_err)
            ack1 = json.loads(c1_out)
            self.assertTrue(ack1["ok"])
            self.assertEqual("cancelling", ack1["state"])

            self.assertTrue(cleanup_entered.wait(timeout=5.0))
            c2_rc, c2_out, c2_err = self.invoke(["--cancel", sid])
            self.assertEqual(0, c2_rc, c2_err)
            ack2 = json.loads(c2_out)
            self.assertTrue(ack2["ok"])
            self.assertEqual("cancel", ack2["action"])
            self.assertEqual("already_cancelling", ack2["state"])
            self.assertEqual(sid, ack2["session_id"])
        finally:
            allow_cleanup_finish.set()
            t.join(timeout=10.0)

        self.assertEqual(143, box["res"][0], box["res"][2])

    def test_cancel_succeeds_immediately_while_steer_is_blocked(self):
        sid = fa.new_id()
        self.fake.queue(
            response="never",
            steered_response="never",
            session_id=sid,
            wait_for_steer=True,
            steer_wait_timeout=20.0,
        )
        sid_file = self.root / "blocked_steer.sid"
        write_started = threading.Event()
        real_popen = subprocess.Popen
        main_box = {}
        steer1_box = {}
        steer2_box = {}

        class BlockingSteerStdin:
            def __init__(self, inner, proc):
                self._inner = inner
                self._proc = proc

            def write(self, data):
                if "BLOCKING_STEER_1" in data:
                    write_started.set()
                    end = time.monotonic() + 5.0
                    while self._proc.poll() is None and time.monotonic() < end:
                        time.sleep(0.02)
                    raise BrokenPipeError("child terminated by cancel")
                return self._inner.write(data)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def wrapping_popen(*args, **kwargs):
            p = real_popen(*args, **kwargs)
            p.stdin = BlockingSteerStdin(p.stdin, p)
            return p

        def _run_main():
            with mock.patch.object(core.subprocess, "Popen", side_effect=wrapping_popen):
                main_box["res"] = self.invoke(
                    ["-C", self.work, "--no-rules", "--session-id-file", str(sid_file), "slow work"]
                )

        t_main = threading.Thread(target=_run_main, daemon=True)
        t_main.start()
        t_s1 = None
        t_s2 = None
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(sid_file.is_file())
            time.sleep(0.15)

            t_s1 = threading.Thread(
                target=lambda: steer1_box.setdefault(
                    "res", self.invoke(["--steer", sid, "--timeout", "4.0", "BLOCKING_STEER_1"])
                ),
                daemon=True,
            )
            t_s1.start()
            self.assertTrue(write_started.wait(timeout=5.0), "Steer 1 did not block in stdin.write")

            # Also queue a second steer that sits unclaimed in event_q
            t_s2 = threading.Thread(
                target=lambda: steer2_box.setdefault(
                    "res", self.invoke(["--steer", sid, "--timeout", "4.0", "QUEUED_STEER_2"])
                ),
                daemon=True,
            )
            t_s2.start()
            time.sleep(0.1)

            # Cancel MUST NOT be blocked by the in-flight Steer 1 or queued Steer 2!
            t0 = time.monotonic()
            c_rc, c_out, c_err = self.invoke(["--cancel", sid, "--timeout", "2.0"])
            elapsed = time.monotonic() - t0
            self.assertEqual(0, c_rc, c_err)
            self.assertLess(elapsed, 1.5, f"--cancel was delayed by blocked steer ({elapsed:.2f}s)")
            self.assertEqual("cancelling", json.loads(c_out)["state"])
        finally:
            if t_s1 is not None:
                t_s1.join(timeout=10.0)
            if t_s2 is not None:
                t_s2.join(timeout=10.0)
            t_main.join(timeout=10.0)

        self.assertEqual(143, main_box["res"][0], main_box["res"][2])
        self.assertEqual(1, steer2_box["res"][0], steer2_box["res"][2])
        self.assertIn("session cancelling", steer2_box["res"][2])
        self.assertNotEqual(0, steer1_box["res"][0])

    def test_cancel_not_running_sid_short_wait_already_finishing_and_legacy_compat(self):
        # 1. Finished session UUID -> exit 3 immediately
        finished_sid = fa.new_id()
        self.fake.queue(response="Finished cleanly", session_id=finished_sid)
        rc_done, _, err_done = self.invoke(["-C", self.work, "--no-rules", "quick"])
        self.assertEqual(0, rc_done, err_done)

        t0 = time.monotonic()
        rc_fin, _, err_fin = self.invoke(["--cancel", finished_sid])
        self.assertEqual(3, rc_fin, err_fin)
        self.assertLess(time.monotonic() - t0, 1.0)

        # 2. Non-existent UUID -> exit 3 immediately (must NOT wait 3s)
        t0 = time.monotonic()
        rc_uuid, _, err_uuid = self.invoke(["--cancel", fa.new_id()])
        self.assertEqual(3, rc_uuid, err_uuid)
        self.assertLess(time.monotonic() - t0, 1.0)

        # 3. Non-existent .sid path -> short wait then exit 3 (must NOT say "invalid session UUID")
        missing_sid_file = self.root / "missing.sid"
        t0 = time.monotonic()
        rc_path, _, err_path = self.invoke(["--cancel", str(missing_sid_file), "--timeout", "0.35"])
        elapsed_wait = time.monotonic() - t0
        self.assertEqual(3, rc_path, err_path)
        self.assertGreaterEqual(elapsed_wait, 0.25)
        self.assertLess(elapsed_wait, 2.0)
        self.assertNotIn("invalid session UUID", err_path)

        # Also verify --steer on missing path gives clear path error (not "invalid session UUID")
        rc_st_miss, _, err_st_miss = self.invoke(["--steer", str(missing_sid_file), "--timeout", "0.25", "hi"])
        self.assertEqual(1, rc_st_miss)
        self.assertNotIn("invalid session UUID", err_st_miss)
        self.assertIn("not ready", err_st_miss)

        # Invalid non-path/non-UUID, directory path, and bad-content .sid file -> exit 1
        rc_bad1, _, err_bad1 = self.invoke(["--cancel", "not-a-uuid"])
        self.assertEqual(1, rc_bad1)
        self.assertIn("invalid session UUID or path", err_bad1)

        rc_bad2, _, err_bad2 = self.invoke(["--cancel", self.work])
        self.assertEqual(1, rc_bad2)
        self.assertIn("directory", err_bad2)

        secret_file_body = "TOP_SECRET_FILE_CONTENT_DO_NOT_ECHO_987654"
        corrupt_sid = self.root / "bad_content.sid"
        corrupt_sid.write_text(secret_file_body + "\n", encoding="utf-8")
        for argv in (
            ["--cancel", str(corrupt_sid)],
            ["--steer", str(corrupt_sid), "nudge"],
            ["--resume", str(corrupt_sid), "continue"],
        ):
            with self.subTest(invalid_sid_argv=argv[0]):
                rc_bad3, out_bad3, err_bad3 = self.invoke(argv)
                self.assertEqual(1, rc_bad3)
                self.assertIn("valid session UUID", err_bad3)
                self.assertIn(str(corrupt_sid), err_bad3)
                self.assertNotIn(secret_file_body, err_bad3)
                self.assertNotIn(secret_file_body, out_bad3)

        empty_sid = self.root / "empty.sid"
        empty_sid.write_text("   \n", encoding="utf-8")
        rc_empty, _, err_empty = self.invoke(["--cancel", str(empty_sid)])
        self.assertEqual(1, rc_empty)
        self.assertIn("is empty", err_empty)

        # 4. .sid startup gap short wait succeeds when file appears shortly after --cancel starts
        late_sid = fa.new_id()
        late_sid_file = self.root / "delayed_start.sid"
        self.fake.queue(response="never", session_id=late_sid, sleep=20.0)
        late_main_box = {}

        def _delayed_start():
            time.sleep(0.25)
            late_main_box["res"] = self.invoke(
                ["-C", self.work, "--no-rules", "--session-id-file", str(late_sid_file), "delayed"]
            )

        t_late = threading.Thread(target=_delayed_start, daemon=True)
        t_late.start()
        try:
            c_late_rc, c_late_out, c_late_err = self.invoke(["--cancel", str(late_sid_file), "--timeout", "5.0"])
            self.assertEqual(0, c_late_rc, c_late_err)
            self.assertEqual("cancelling", json.loads(c_late_out)["state"])
            self.assertEqual(late_sid, json.loads(c_late_out)["session_id"])
        finally:
            t_late.join(timeout=10.0)
        self.assertEqual(143, late_main_box["res"][0], late_main_box["res"][2])

        # 5. already_finishing rejects cancel (exit 3) and protects completed -o write
        fin_sid = fa.new_id()
        fin_out = self.root / "finished.out"
        self.fake.queue(response="Completed final answer", session_id=fin_sid)
        fin_entered = threading.Event()
        allow_fin_exit = threading.Event()
        real_stop_group = core.stop_group
        fin_box = {}

        def paused_finish_stop(proc, *args, **kwargs):
            fin_entered.set()
            allow_fin_exit.wait(timeout=5.0)
            return real_stop_group(proc, *args, **kwargs)

        def _run_finishing():
            with mock.patch.object(core, "stop_group", side_effect=paused_finish_stop):
                fin_box["res"] = self.invoke(
                    ["-C", self.work, "--no-rules", "-o", str(fin_out), "quick answer"]
                )

        t_fin = threading.Thread(target=_run_finishing, daemon=True)
        t_fin.start()
        try:
            self.assertTrue(fin_entered.wait(timeout=5.0), "turn did not enter finishing state")
            c_fin_rc, c_fin_out, c_fin_err = self.invoke(["--cancel", fin_sid])
            self.assertEqual(3, c_fin_rc, c_fin_err)
            self.assertIn("already finishing", c_fin_err)
            fin_payload = json.loads(c_fin_out)
            self.assertFalse(fin_payload["ok"])
            self.assertEqual("cancel", fin_payload["action"])
            self.assertEqual("already_finishing", fin_payload["state"])
            self.assertEqual(fin_sid, fin_payload["session_id"])
            self.assertTrue(fin_payload.get("error"))
        finally:
            allow_fin_exit.set()
            t_fin.join(timeout=10.0)

        self.assertEqual(0, fin_box["res"][0], fin_box["res"][2])
        self.assertEqual("Completed final answer\n", fin_out.read_text(encoding="utf-8"))

        # 6. Legacy server returning "invalid steer request action" -> clear exit 1 error
        legacy_sid = fa.new_id()
        state_root = agy_run.ensure_state()
        legacy_srv = core.SteerServer(
            state_root,
            legacy_sid,
            lambda _req: {"ok": False, "error": "invalid steer request action"},
        )
        try:
            legacy_srv.start()
            rc_leg, _, err_leg = self.invoke(["--cancel", legacy_sid])
        finally:
            legacy_srv.close()
        self.assertEqual(1, rc_leg)
        self.assertIn("older version that does not support --cancel", err_leg)

        # 7. Socket security validation failure for --cancel returns exit 1 (not 3)
        sec_sid = fa.new_id()
        active_dir = state_root / "active"
        tampered_meta = active_dir / f"{sec_sid}.json"
        tampered_meta.write_text(json.dumps({"socket_path": str(self.root / "evil.sock")}), encoding="utf-8")
        try:
            rc_sec, _, err_sec = self.invoke(["--cancel", sec_sid])
        finally:
            tampered_meta.unlink()
        self.assertEqual(1, rc_sec)
        self.assertIn("does not match expected state root", err_sec)

    def test_cancel_cli_exclusions_anti_nesting_and_no_stdin_block(self):
        sid = fa.new_id()
        pf = self.root / "prompt.md"
        pf.write_text("prompt text\n", encoding="utf-8")

        # 1. Exhaustive static mutual exclusions + invalid --timeout -> exit 2
        for bad_argv in (
            ["--cancel", sid, "--resume", sid],
            ["--cancel", sid, "--steer", sid],
            ["--cancel", sid, "--list-models"],
            ["--cancel", sid, "--install-agents"],
            ["--cancel", sid, "--write-agent-files", str(self.root / "out-agents")],
            ["--cancel", sid, "--no-rules"],
            ["--cancel", sid, "extra task"],
            ["--cancel", sid, "--prompt-file", str(pf)],
            ["--cancel", sid, "-m", "carbon"],
            ["--cancel", sid, "-e", "high"],
            ["--cancel", sid, "-C", self.work],
            ["--cancel", sid, "--add-dir", self.work],
            ["--cancel", sid, "-s", "read-only"],
            ["--cancel", sid, "--write"],
            ["--cancel", sid, "--yolo"],
            ["--cancel", sid, "--session-id-file", str(self.root / "a.sid")],
            ["--cancel", sid, "--thread-id-file", str(self.root / "b.sid")],
            ["--cancel", sid, "--conversation-file", str(self.root / "c.sid")],
            ["--cancel", sid, "-o", str(self.root / "out.txt")],
            ["--cancel", sid, "--timeout=0"],
            ["--cancel", sid, "--timeout=-2"],
            ["--cancel", sid, "--timeout=nan"],
            ["--cancel", sid, "--timeout=inf"],
            ["--cancel", sid, "--timeout=-inf"],
        ):
            with self.subTest(bad_argv=bad_argv):
                rc, _, _ = self.invoke(bad_argv)
                self.assertEqual(2, rc, f"expected exit 2 for {bad_argv}")

        # 2. Three-runner anti-nesting blocks --cancel with exit 1 (while static exit 2 runs first)
        for marker in ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE"):
            with self.subTest(marker=marker):
                with mock.patch.dict(os.environ, {marker: "1"}):
                    rc_nest, _, err_nest = self.invoke(["--cancel", sid])
                    self.assertEqual(1, rc_nest, err_nest)
                    self.assertIn(marker, err_nest)
                    self.assertIn("Refusing nested", err_nest)

                    rc_usage, _, _ = self.invoke(["--cancel", sid, "--write"])
                    self.assertEqual(2, rc_usage)

        # 3. Real subprocess --cancel with an OPEN stdin pipe (never closed) must NOT block
        fresh_state = self.root / "fresh-cancel-state"
        env_fresh = dict(os.environ, AGY_RUN_STATE_DIR=str(fresh_state))
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS_DIR / "agy_run.py"), "--cancel", sid],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env_fresh,
        )
        try:
            # Deliberately keep proc.stdin open without writing or closing!
            rc_pipe = proc.wait(timeout=5.0)
            out_pipe = proc.stdout.read()
            err_pipe = proc.stderr.read()
        finally:
            if proc.poll() is None:
                proc.kill()
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.wait()

        self.assertEqual(3, rc_pipe, err_pipe)
        self.assertEqual("", out_pipe)
        self.assertNotIn(agy_run.META_PREFIX, err_pipe)
        self.assertFalse(fresh_state.exists(), "--cancel must not create state directory")

    def test_cancel_readonly_and_memory_mutation_warns_and_keeps_exit_143(self):
        # 1. Read-only mode: agent mutates workspace before cancel -> stderr warning + META readonly_check="changed", exit 143
        sid1 = fa.new_id()
        dirty_file = Path(self.work) / "mutated_before_cancel.txt"
        sid_file1 = self.root / "ro_dirty.sid"
        self.fake.queue(
            response="never",
            session_id=sid1,
            shell=[f"echo dirty > {dirty_file}"],
            sleep=20.0,
        )
        box1 = {}

        def _run_ro():
            box1["res"] = self.invoke(
                ["-C", self.work, "--no-rules", "--session-id-file", str(sid_file1), "readonly dirty"]
            )

        t1 = threading.Thread(target=_run_ro, daemon=True)
        t1.start()
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file1.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(sid_file1.is_file())
            c1_rc, _, c1_err = self.invoke(["--cancel", sid1])
            self.assertEqual(0, c1_rc, c1_err)
        finally:
            t1.join(timeout=10.0)

        rc1, out1, err1 = box1["res"]
        self.assertEqual(143, rc1, err1)
        self.assertEqual("", out1)
        self.assertIn("mutated_before_cancel.txt", err1)
        self.assertIn("warning:", err1)
        self.assertTrue(dirty_file.is_file(), "cancel must not auto-rollback workspace changes")
        meta1 = self.parse_meta(err1)
        self.assertEqual("cancelled", meta1["status"])
        self.assertEqual("cancelled_by_request", meta1["reason"])
        self.assertTrue(meta1["cleanup_complete"])
        self.assertEqual("changed", meta1["readonly_check"])

        # 2. Write mode with Claude project memory modified before cancel -> warning + readonly_check="changed", exit 143
        dirty_file.unlink()
        mem_dir = Path(self.work) / ".agents" / "memory"
        mem_dir.mkdir(parents=True)
        mem_file = mem_dir / "MEMORY.md"
        mem_file.write_text("# Memory\n", encoding="utf-8")

        sid2 = fa.new_id()
        sid_file2 = self.root / "mem_dirty.sid"
        self.fake.queue(
            response="never",
            session_id=sid2,
            shell=[f"echo mutated >> {mem_file}"],
            sleep=20.0,
        )
        box2 = {}

        def _run_mem():
            box2["res"] = self.invoke(
                ["--write", "-C", self.work, "--session-id-file", str(sid_file2), "write with mem"]
            )

        t2 = threading.Thread(target=_run_mem, daemon=True)
        t2.start()
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file2.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(sid_file2.is_file())
            c2_rc, _, c2_err = self.invoke(["--cancel", sid2])
            self.assertEqual(0, c2_rc, c2_err)
        finally:
            t2.join(timeout=10.0)

        rc2, out2, err2 = box2["res"]
        self.assertEqual(143, rc2, err2)
        self.assertEqual("", out2)
        self.assertIn("Claude's project memory", err2)
        self.assertIn("warning:", err2)
        meta2 = self.parse_meta(err2)
        self.assertEqual("cancelled", meta2["status"])
        self.assertEqual("changed", meta2["readonly_check"])

    def test_watchdog_timeout_racing_with_final_message_returns_124_not_cancelled(self):
        sid = fa.new_id()
        self.fake.queue(response="Just finished at timeout edge", session_id=sid)
        real_inspect = core.inspect_transcript_drain

        def slow_inspect(*args, **kwargs):
            # Hold inside handle_acp_message right before `return True` until the real
            # watchdog timer fires (setting turn_phase="failed" and watchdog_fired).
            time.sleep(0.55)
            return real_inspect(*args, **kwargs)

        with mock.patch.object(core, "inspect_transcript_drain", side_effect=slow_inspect):
            rc, out, err = self.invoke(
                ["-C", self.work, "--no-rules", "--timeout", "0.35", "race watchdog"]
            )
        self.assertEqual(124, rc, err)
        self.assertEqual("", out)
        self.assertIn("did not finish", err)
        self.assertNotIn("cancelled_by_request", err)
        self.assertNotIn(agy_run.META_PREFIX, err)

    def test_exception_exit_and_cancel_acceptance_race_both_orders(self):
        # Order A: --cancel acquires state_lock BEFORE main thread raises an exception ->
        # client gets exit 0 (cancelling) and main process MUST return 143 + cancelled META.
        sid_a = fa.new_id()
        self.fake.queue(response="irrelevant", session_id=sid_a)
        in_handler_a = threading.Event()
        cancel_acked_a = threading.Event()
        box_a = {}

        def failing_after_cancel(*args, **kwargs):
            in_handler_a.set()
            cancel_acked_a.wait(timeout=5.0)
            raise core.AgyError("late exception after cancel won lock")

        def _run_a():
            with mock.patch.object(core, "inspect_transcript_drain", side_effect=failing_after_cancel):
                box_a["res"] = self.invoke(["-C", self.work, "--no-rules", "order a"])

        t_a = threading.Thread(target=_run_a, daemon=True)
        t_a.start()
        try:
            self.assertTrue(in_handler_a.wait(timeout=5.0), "Order A did not reach handler")
            c_rc_a, c_out_a, c_err_a = self.invoke(["--cancel", sid_a])
            self.assertEqual(0, c_rc_a, c_err_a)
            self.assertEqual("cancelling", json.loads(c_out_a)["state"])
            cancel_acked_a.set()
        finally:
            cancel_acked_a.set()
            t_a.join(timeout=10.0)

        rc_a, out_a, err_a = box_a["res"]
        self.assertEqual(143, rc_a, err_a)
        self.assertEqual("", out_a)
        meta_a = self.parse_meta(err_a)
        self.assertEqual("cancelled", meta_a["status"])
        self.assertEqual("cancelled_by_request", meta_a["reason"])
        self.assertTrue(meta_a["cleanup_complete"])

        # Order B: main thread raises and acquires state_lock BEFORE --cancel arrives ->
        # client gets exit 3 (already_finishing JSON) and main process exits 1 with original error.
        sid_b = fa.new_id()
        self.fake.queue(response="irrelevant", session_id=sid_b)
        in_err_cleanup_b = threading.Event()
        cancel_done_b = threading.Event()
        real_stop_group = core.stop_group
        box_b = {}

        def boom_before_cancel(*args, **kwargs):
            raise core.AgyError("boom before cancel")

        def paused_err_stop(proc, *args, **kwargs):
            in_err_cleanup_b.set()
            cancel_done_b.wait(timeout=5.0)
            return real_stop_group(proc, *args, **kwargs)

        def _run_b():
            with mock.patch.object(core, "inspect_transcript_drain", side_effect=boom_before_cancel):
                with mock.patch.object(core, "stop_group", side_effect=paused_err_stop):
                    box_b["res"] = self.invoke(["-C", self.work, "--no-rules", "order b"])

        t_b = threading.Thread(target=_run_b, daemon=True)
        t_b.start()
        try:
            self.assertTrue(in_err_cleanup_b.wait(timeout=5.0), "Order B did not enter error cleanup")
            c_rc_b, c_out_b, c_err_b = self.invoke(["--cancel", sid_b])
            self.assertEqual(3, c_rc_b, c_err_b)
            payload_b = json.loads(c_out_b)
            self.assertFalse(payload_b["ok"])
            self.assertEqual("already_finishing", payload_b["state"])
            cancel_done_b.set()
        finally:
            cancel_done_b.set()
            t_b.join(timeout=10.0)

        rc_b, out_b, err_b = box_b["res"]
        self.assertEqual(1, rc_b, err_b)
        self.assertEqual("", out_b)
        self.assertIn("boom before cancel", err_b)
        self.assertNotIn(agy_run.META_PREFIX, err_b)

    def test_cancel_timeout_exit_codes_post_send_1_vs_pre_send_124(self):
        state_root = agy_run.ensure_state()

        # 1. Post-send timeout waiting for ack -> exit 1 (outcome unknown)
        sid_post = fa.new_id()
        release_srv = threading.Event()

        def slow_ack_handler(_req):
            release_srv.wait(timeout=5.0)
            return {"ok": True, "action": "cancel", "state": "cancelling", "session_id": sid_post}

        srv = core.SteerServer(state_root, sid_post, slow_ack_handler)
        try:
            srv.start()
            rc_post, out_post, err_post = self.invoke(["--cancel", sid_post, "--timeout", "0.2"])
        finally:
            release_srv.set()
            srv.close()
        self.assertEqual(1, rc_post, err_post)
        self.assertEqual("", out_post)
        self.assertIn("request was sent", err_post)
        self.assertIn("outcome is unknown", err_post)

        # 2. Pre-send connect timeout -> exit 124 (not sent, safe to retry)
        sid_pre = fa.new_id()
        srv2 = core.SteerServer(
            state_root,
            sid_pre,
            lambda _req: {"ok": True, "action": "cancel", "state": "cancelling", "session_id": sid_pre},
        )
        try:
            srv2.start()
            with mock.patch("socket.socket.connect", side_effect=socket.timeout("simulated connect timeout")):
                rc_pre, out_pre, err_pre = self.invoke(["--cancel", sid_pre, "--timeout", "0.5"])
        finally:
            srv2.close()
        self.assertEqual(124, rc_pre, err_pre)
        self.assertEqual("", out_pre)
        self.assertIn("cancel was not sent", err_pre)

    def test_32_hex_uuid_without_hyphens_supported_for_cancel_and_resume(self):
        sid = fa.new_id()
        hex_sid = sid.replace("-", "")
        self.assertEqual(32, len(hex_sid))
        self.assertEqual(sid, core.resolve_session_id_arg(hex_sid))

        # 1. Cancel active session using 32-char hex UUID without hyphens
        sid_file = self.root / "hex_uuid.sid"
        self.fake.queue(response="never", session_id=sid, sleep=20.0)
        box = {}

        def _run_hex():
            box["res"] = self.invoke(
                ["-C", self.work, "--no-rules", "--session-id-file", str(sid_file), "hex cancel"]
            )

        t = threading.Thread(target=_run_hex, daemon=True)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while not sid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(sid_file.is_file())
            c_rc, c_out, c_err = self.invoke(["--cancel", hex_sid])
            self.assertEqual(0, c_rc, c_err)
            ack = json.loads(c_out)
            self.assertEqual("cancelling", ack["state"])
            self.assertEqual(sid, ack["session_id"])
        finally:
            t.join(timeout=10.0)
        self.assertEqual(143, box["res"][0], box["res"][2])

        # 2. Resume using 32-char hex UUID without hyphens
        self.fake.queue(response="Resumed via 32-hex UUID")
        r_rc, r_out, r_err = self.invoke(["--resume", hex_sid, "continue via hex"])
        self.assertEqual(0, r_rc, r_err)
        self.assertEqual("Resumed via 32-hex UUID\n", r_out)

    def test_watchdog_killing_child_during_stdin_write_broken_pipe_returns_124_not_1(self):
        sid = fa.new_id()
        self.fake.queue(response="never", session_id=sid, sleep=20.0)
        real_popen = subprocess.Popen
        broke_pipe = []

        class WatchdogBrokenPipeStdin:
            def __init__(self, inner, proc):
                self._inner = inner
                self._proc = proc

            def write(self, data):
                if '"session/prompt"' in data:
                    end = time.monotonic() + 5.0
                    while self._proc.poll() is None and time.monotonic() < end:
                        time.sleep(0.02)
                    broke_pipe.append(True)
                    raise BrokenPipeError("broken pipe after watchdog killed child")
                return self._inner.write(data)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def wrapping_popen(*args, **kwargs):
            p = real_popen(*args, **kwargs)
            p.stdin = WatchdogBrokenPipeStdin(p.stdin, p)
            return p

        with mock.patch.object(core.subprocess, "Popen", side_effect=wrapping_popen):
            rc, out, err = self.invoke(
                ["-C", self.work, "--no-rules", "--timeout", "0.35", "trigger watchdog during write"]
            )
        self.assertEqual([True], broke_pipe)
        self.assertEqual(124, rc, err)
        self.assertEqual("", out)
        self.assertIn("did not finish", err)
        self.assertNotIn("cancelled_by_request", err)
        self.assertNotIn(agy_run.META_PREFIX, err)


if __name__ == "__main__":
    unittest.main()
