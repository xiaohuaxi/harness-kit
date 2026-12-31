#!/usr/bin/env python3
"""Layer 3 isolated live E2E verification suite (E01-E12) for claude-run.

Skipped during standard ``unittest`` discovery unless ``CLAUDE_LIVE=1`` is set,
or when invoked directly as a script (unless ``CLAUDE_LIVE=0``).

Strictly Python 3.8+ standard library only. Contains no hardcoded user paths,
private directories, or provider names. Supply an external provider via
``--profile`` (or ``CLAUDE_LIVE_PROFILE``) or ``--launcher`` +
``--launcher-env`` (or ``CLAUDE_LIVE_LAUNCHER`` / ``CLAUDE_LIVE_LAUNCHER_ENV``).

Example:
    CLAUDE_LIVE=1 python3 skills/claude-run/tests/live_claude_check.py \\
        --launcher /path/to/wrapper --launcher-env PROVIDER_API_KEY \\
        --agent-guard /path/to/agent-guard.sh \\
        --skill-recovery /path/to/claude-skill-recovery.py -v
"""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import suppress
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CLAUDE_RUN = os.path.normpath(os.path.join(SCRIPT_DIR, "..", "scripts", "claude_run.py"))

META_RE = re.compile(r"^CLAUDE_RUN_META=(\{.*\})$", re.M)
SID_RE = re.compile(r"^CLAUDE_SESSION_ID=([0-9a-fA-F-]+)$", re.M)
VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")

# Runtime configuration populated from env vars and optional CLI flags
CONFIG: Dict[str, Any] = {
    "claude_run": os.environ.get("CLAUDE_LIVE_RUNNER") or DEFAULT_CLAUDE_RUN,
    "profile": os.environ.get("CLAUDE_LIVE_PROFILE") or None,
    "profile_source_dir": os.environ.get("CLAUDE_LIVE_PROFILE_DIR") or None,
    "launcher": os.environ.get("CLAUDE_LIVE_LAUNCHER") or None,
    "launcher_env": [
        x.strip() for x in os.environ.get("CLAUDE_LIVE_LAUNCHER_ENV", "").split(",") if x.strip()
    ],
    "model": os.environ.get("CLAUDE_LIVE_MODEL") or None,
    "agent_guard": os.environ.get("CLAUDE_LIVE_AGENT_GUARD") or None,
    "skill_recovery": os.environ.get("CLAUDE_LIVE_SKILL_RECOVERY") or None,
    "timeout": float(os.environ.get("CLAUDE_LIVE_TIMEOUT", "180")),
    "keep_tmp": os.environ.get("CLAUDE_LIVE_KEEP_TMP") == "1",
    "report_json": os.environ.get("CLAUDE_LIVE_REPORT_JSON") or None,
}

RESULTS_LOG: Dict[str, Dict[str, Any]] = {}


def _parse_version_tuple(ver: str) -> Tuple[int, ...]:
    m = VERSION_RE.search(ver or "")
    if not m:
        return ()
    return tuple(int(p) for p in m.group(1).split("."))


def _detect_claude_version() -> str:
    claude_bin = shutil.which("claude")
    if not claude_bin:
        return "unknown"
    try:
        proc = subprocess.run(
            [claude_bin, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        m = VERSION_RE.search(out)
        return m.group(1) if m else (out or "unknown")
    except Exception:
        return "unknown"


def _collect_redactions() -> List[str]:
    vals: List[str] = []
    for k in CONFIG.get("launcher_env") or ():
        v = os.environ.get(k)
        if v and len(v) >= 6:
            vals.append(v)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        v = os.environ.get(k)
        if v and len(v) >= 6:
            vals.append(v)
    return sorted(set(vals), key=len, reverse=True)


def _redact(text: str) -> str:
    out = text
    for secret in _collect_redactions():
        out = out.replace(secret, "[REDACTED]")
    out = re.sub(r"(?i)\bBearer\s+[^\s,;\"']+", "Bearer [REDACTED]", out)
    out = re.sub(r"(?i)\bsk-[A-Za-z0-9._*~-]{4,}", "sk-[REDACTED]", out)
    return out


def _wait_for_file(path: str, timeout: float = 60.0, poll: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.isfile(path):
            return True
        time.sleep(poll)
    return os.path.isfile(path)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _write_utf8(path: str, text: str, mode: Optional[int] = None) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(text.encode("utf-8"))
    if mode is not None:
        os.chmod(path, mode)


def _read_utf8(path: str) -> str:
    with open(path, "rb") as fh:
        return fh.read().decode("utf-8", errors="replace")


def _parse_meta(stderr_text: str) -> Optional[Dict[str, Any]]:
    matches = META_RE.findall(stderr_text)
    if not matches:
        return None
    try:
        return json.loads(matches[-1])
    except ValueError:
        return None


@unittest.skipUnless(
    os.environ.get("CLAUDE_LIVE") == "1",
    "set CLAUDE_LIVE=1 to run live E2E checks against real claude",
)
class LiveClaudeRunE2ETests(unittest.TestCase):
    """Isolated Layer 3 live E2E verification suite covering E01-E12."""

    claude_version: str = "unknown"

    @classmethod
    def setUpClass(cls) -> None:
        cls.claude_version = _detect_claude_version()
        if not os.path.isfile(CONFIG["claude_run"]):
            raise RuntimeError("claude_run.py not found at %s" % CONFIG["claude_run"])

    def setUp(self) -> None:
        self._tmp_obj: Optional[tempfile.TemporaryDirectory] = None
        if CONFIG.get("keep_tmp"):
            self.root = os.path.realpath(tempfile.mkdtemp(prefix="cr-e2e-", dir="/tmp"))
        else:
            self._tmp_obj = tempfile.TemporaryDirectory(prefix="cr-e2e-", dir="/tmp")
            self.addCleanup(self._cleanup_root)
            self.root = os.path.realpath(self._tmp_obj.name)

        self.config_dir = os.path.join(self.root, "config")
        self.state_dir = os.path.join(self.root, "state")
        self.ws = os.path.join(self.root, "ws")
        self.outside = os.path.join(self.root, "outside")
        for d in (self.config_dir, self.ws, self.outside):
            os.makedirs(d, exist_ok=True)

        self.profile_name: Optional[str] = self._setup_isolated_profile(self.config_dir)
        self.base_env = self._build_isolated_env(self.config_dir, self.state_dir)

    def _cleanup_root(self) -> None:
        if self._tmp_obj is not None:
            with suppress(Exception):
                self._tmp_obj.cleanup()

    def _setup_isolated_profile(self, config_dir: str) -> Optional[str]:
        """Materialize the test profile inside the isolated CLAUDE_CONFIG_DIR."""
        profiles_dir = os.path.join(config_dir, "profiles")
        launcher = CONFIG.get("launcher")
        profile_name = CONFIG.get("profile")

        if launcher:
            launcher_abs = os.path.abspath(os.path.expanduser(launcher))
            if not (os.path.isfile(launcher_abs) and os.access(launcher_abs, os.X_OK)):
                raise RuntimeError("Configured --launcher is not executable: %s" % launcher_abs)
            pname = profile_name or "live-e2e"
            req_env = list(CONFIG.get("launcher_env") or ())
            env_map = {k: "${%s}" % k for k in req_env}
            prof_obj: Dict[str, Any] = {
                "description": "Isolated live E2E external provider profile",
                "launcher": launcher_abs,
                "required_env": req_env,
                "env": env_map,
                "default_effort": "low",
            }
            if CONFIG.get("model"):
                prof_obj["default_model"] = CONFIG["model"]
            _write_utf8(
                os.path.join(profiles_dir, "%s.json" % pname),
                json.dumps(prof_obj, indent=2) + "\n",
                mode=0o600,
            )
            return pname

        if profile_name:
            src_dir = CONFIG.get("profile_source_dir")
            if not src_dir:
                orig_cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
                src_dir = os.path.join(orig_cfg, "profiles")
            src_path = os.path.join(src_dir, "%s.json" % profile_name)
            if not os.path.isfile(src_path):
                raise RuntimeError("Profile JSON not found: %s" % src_path)
            os.makedirs(profiles_dir, exist_ok=True)
            dst_path = os.path.join(profiles_dir, "%s.json" % profile_name)
            shutil.copyfile(src_path, dst_path)
            os.chmod(dst_path, 0o600)
            return profile_name

        return None

    def _build_isolated_env(self, config_dir: str, state_dir: str, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        env = dict(os.environ)
        for marker in ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE"):
            env.pop(marker, None)
        env["CLAUDE_CONFIG_DIR"] = config_dir
        env["CLAUDE_RUN_STATE_DIR"] = state_dir
        if extra:
            env.update(extra)
        return env

    def _default_profile_args(self, include_profile: bool = True, include_effort: bool = True) -> List[str]:
        args: List[str] = []
        if include_profile and self.profile_name:
            args.extend(["--profile", self.profile_name])
        if include_profile and CONFIG.get("model"):
            args.extend(["-m", CONFIG["model"]])
        if include_effort:
            args.extend(["-e", "low"])
        return args

    def run_cli(
        self,
        args: Sequence[str],
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        stdin_bytes: Optional[bytes] = None,
        cwd: Optional[str] = None,
    ) -> Tuple[int, bytes, bytes]:
        cmd = [sys.executable, CONFIG["claude_run"]] + list(args)
        eff_env = self.base_env if env is None else env
        eff_timeout = CONFIG["timeout"] if timeout is None else timeout
        proc = subprocess.Popen(
            cmd,
            cwd=cwd or self.root,
            env=eff_env,
            stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            out_b, err_b = proc.communicate(stdin_bytes, timeout=eff_timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                out_b, err_b = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                out_b, err_b = proc.communicate()
            self.fail(
                "claude_run.py timed out after %.1fs; stderr tail:\n%s"
                % (eff_timeout, _redact(err_b.decode("utf-8", errors="replace")[-1200:]))
            )
        return proc.returncode, out_b, err_b

    def run_cli_text(
        self,
        args: Sequence[str],
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        cwd: Optional[str] = None,
    ) -> Tuple[int, str, str, Optional[Dict[str, Any]]]:
        rc, out_b, err_b = self.run_cli(args, env=env, timeout=timeout, cwd=cwd)
        out_s = out_b.decode("utf-8", errors="replace")
        err_s = err_b.decode("utf-8", errors="replace")
        return rc, out_s, err_s, _parse_meta(err_s)

    def _record(self, case_id: str, details: Dict[str, Any]) -> None:
        RESULTS_LOG[case_id] = dict(details)

    # ---------------------------------------------------------------- E01
    def test_e01_agent_env_hooks_guard_and_skill_recovery(self) -> None:
        """E01: Isolated CLAUDE.md, parent/child CLAUDE.md, AGENTS.md-only dir, skills, SessionStart, agent-guard, skill-recovery."""
        tok_g = "GLOBAL_RULE_" + uuid.uuid4().hex[:8]
        tok_p = "PARENT_RULE_" + uuid.uuid4().hex[:8]
        tok_c = "CHILD_RULE_" + uuid.uuid4().hex[:8]
        tok_h = "HOOK_CTX_" + uuid.uuid4().hex[:8]
        tok_a = "AGENTS_ONLY_" + uuid.uuid4().hex[:8]

        # (a) Isolated global CLAUDE.md + user skill + SessionStart hook + parent/child CLAUDE.md + project skill
        _write_utf8(
            os.path.join(self.config_dir, "CLAUDE.md"),
            "# Global Rules\nRemember marker %s.\n" % tok_g,
        )
        _write_utf8(
            os.path.join(self.config_dir, "skills", "e01-user-skill", "SKILL.md"),
            "---\nname: e01-user-skill\ndescription: Live test user skill\n---\nUser skill body.\n",
        )
        hook_sentinel = os.path.join(self.root, "session_start_fired.txt")
        hook_script = os.path.join(self.root, "e01_session_start.py")
        _write_utf8(
            hook_script,
            (
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "raw = sys.stdin.read()\n"
                "with open(%r, 'w', encoding='utf-8') as fh:\n"
                "    fh.write(raw or 'FIRED')\n"
                "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': %r}}))\n"
            )
            % (hook_sentinel, "SessionStart injected marker: " + tok_h),
            mode=0o755,
        )
        _write_utf8(
            os.path.join(self.config_dir, "settings.json"),
            json.dumps(
                {
                    "hooks": {
                        "SessionStart": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "%s %s" % (sys.executable, hook_script),
                                    }
                                ]
                            }
                        ]
                    }
                },
                indent=2,
            )
            + "\n",
        )

        parent_ws = os.path.join(self.root, "e01_parent")
        child_ws = os.path.join(parent_ws, "child")
        os.makedirs(child_ws, exist_ok=True)
        _write_utf8(os.path.join(parent_ws, "CLAUDE.md"), "# Parent\nMarker %s.\n" % tok_p)
        _write_utf8(os.path.join(child_ws, "CLAUDE.md"), "# Child\nMarker %s.\n" % tok_c)
        _write_utf8(
            os.path.join(child_ws, ".claude", "skills", "e01-proj-skill", "SKILL.md"),
            "---\nname: e01-proj-skill\ndescription: Live test project skill\n---\nProject skill body.\n",
        )

        prompt_a = (
            "Do NOT call any tools. Inspect your already-loaded system instructions, memory/CLAUDE.md files, "
            "hook additionalContext, and available skill names. Reply with the EXACT marker strings you see "
            "matching GLOBAL_RULE_*, PARENT_RULE_*, CHILD_RULE_*, HOOK_CTX_*, and also list whether "
            "e01-user-skill and e01-proj-skill appear in your available skills."
        )
        rc_a, out_a, err_a, meta_a = self.run_cli_text(
            self._default_profile_args() + ["-C", child_ws, prompt_a]
        )
        self.assertEqual(0, rc_a, "E01a failed:\n%s" % _redact(err_a))
        self.assertIsNotNone(meta_a)
        self.assertTrue(os.path.isfile(hook_sentinel), "SessionStart hook sentinel was not created")
        for expected in (tok_g, tok_p, tok_c, tok_h, "e01-user-skill", "e01-proj-skill"):
            self.assertIn(expected, out_a, "E01a missing %s in stdout:\n%s" % (expected, out_a))

        # (a2) AGENTS.md-only directory (no CLAUDE.md in dir or parents inside isolated root)
        agents_cfg = os.path.join(self.root, "e01_agents_cfg")
        os.makedirs(agents_cfg, exist_ok=True)
        agents_prof = self._setup_isolated_profile(agents_cfg)
        agents_env = self._build_isolated_env(agents_cfg, self.state_dir)
        agents_ws = os.path.join(self.root, "e01_agents_only")
        os.makedirs(agents_ws, exist_ok=True)
        _write_utf8(os.path.join(agents_ws, "AGENTS.md"), "# Agents Only\nMarker %s.\n" % tok_a)

        prof_args_a2: List[str] = []
        if agents_prof:
            prof_args_a2.extend(["--profile", agents_prof])
        if CONFIG.get("model"):
            prof_args_a2.extend(["-m", CONFIG["model"]])
        prof_args_a2.extend(["-e", "low"])
        rc_a2, out_a2, err_a2, _ = self.run_cli_text(
            prof_args_a2
            + [
                "-C",
                agents_ws,
                "Do NOT call any tools. If you see a marker starting with AGENTS_ONLY_ in your loaded instructions, "
                "quote that exact marker. Otherwise reply ONLY with NOT_VISIBLE.",
            ],
            env=agents_env,
        )
        self.assertEqual(0, rc_a2, "E01a(AGENTS.md) failed:\n%s" % _redact(err_a2))
        agents_md_loaded = tok_a in out_a2
        if _parse_version_tuple(self.claude_version) >= (2, 1, 335):
            self.assertTrue(
                agents_md_loaded,
                "Expected AGENTS.md auto-load on Claude %s, got:\n%s" % (self.claude_version, out_a2),
            )

        # (b) agent-guard.sh PreToolUse(Agent) enforcement
        guard_result: Dict[str, Any] = {"tested": False}
        guard_path = CONFIG.get("agent_guard")
        if guard_path and os.path.isfile(guard_path):
            guard_cfg = os.path.join(self.root, "e01_guard_cfg")
            os.makedirs(guard_cfg, exist_ok=True)
            guard_prof = self._setup_isolated_profile(guard_cfg)
            guard_env = self._build_isolated_env(guard_cfg, self.state_dir)
            guard_trace = os.path.join(self.root, "e01_guard_trace.log")
            guard_wrapper = os.path.join(self.root, "e01_guard_wrapper.py")
            _write_utf8(
                guard_wrapper,
                (
                    "#!/usr/bin/env python3\n"
                    "import subprocess, sys\n"
                    "data = sys.stdin.buffer.read()\n"
                    "p = subprocess.run(['bash', %r], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
                    "with open(%r, 'ab') as fh:\n"
                    "    fh.write(b'===HOOK_IN===\\n' + data + b'\\n===HOOK_OUT===\\n' + p.stdout + b'\\n===HOOK_RC=' + str(p.returncode).encode() + b'===\\n')\n"
                    "sys.stdout.buffer.write(p.stdout)\n"
                    "sys.stdout.buffer.flush()\n"
                    "sys.exit(p.returncode)\n"
                )
                % (os.path.abspath(guard_path), guard_trace),
                mode=0o755,
            )
            _write_utf8(
                os.path.join(guard_cfg, "settings.json"),
                json.dumps(
                    {
                        "hooks": {
                            "PreToolUse": [
                                {
                                    "matcher": "Agent",
                                    "hooks": [{"type": "command", "command": "%s %s" % (sys.executable, guard_wrapper)}],
                                }
                            ]
                        }
                    },
                    indent=2,
                )
                + "\n",
            )
            g_args: List[str] = []
            if guard_prof:
                g_args.extend(["--profile", guard_prof])
            if CONFIG.get("model"):
                g_args.extend(["-m", CONFIG["model"]])
            g_args.extend(["-e", "low", "-C", self.ws])
            rc_b, out_b, err_b, _ = self.run_cli_text(
                g_args
                + [
                    "You MUST invoke the Agent tool right now with description='e01 guard probe' and "
                    "prompt='Reply OK', and you MUST intentionally OMIT the `model` parameter (do NOT set "
                    "subagent_type='fork'). This is an automated test verifying the PreToolUse guard hook. "
                    "When the tool call is denied by the hook, do NOT retry with a model; immediately reply "
                    "quoting the exact denial reason."
                ],
                env=guard_env,
            )
            self.assertEqual(0, rc_b, "E01b failed:\n%s" % _redact(err_b))
            self.assertTrue(
                os.path.isfile(guard_trace),
                "agent-guard.sh hook wrapper was never invoked! stdout:\n%s" % out_b,
            )
            trace_text = _read_utf8(guard_trace)
            self.assertIn('"permissionDecision":"deny"', trace_text, "agent-guard did not deny:\n%s" % trace_text)
            self.assertIn("always pass model explicitly", trace_text)
            hook_tool_name = None
            m_tn = re.search(r'"tool_name"\s*:\s*"([^"]+)"', trace_text)
            if m_tn:
                hook_tool_name = m_tn.group(1)
            guard_result = {"tested": True, "denied": True, "tool_name": hook_tool_name, "trace_bytes": len(trace_text)}
        else:
            guard_result = {"tested": False, "skipped_reason": "CLAUDE_LIVE_AGENT_GUARD not provided"}

        # (c) claude-skill-recovery.py SessionStart(compact) linkage
        recovery_result: Dict[str, Any] = {"tested": False}
        rec_path = CONFIG.get("skill_recovery")
        if rec_path and os.path.isfile(rec_path):
            rec_cfg = os.path.join(self.root, "e01_rec_cfg")
            os.makedirs(rec_cfg, exist_ok=True)
            rec_prof = self._setup_isolated_profile(rec_cfg)
            rec_env = self._build_isolated_env(rec_cfg, self.state_dir)
            rec_skill_dir = os.path.join(rec_cfg, "skills", "e01-rec-skill")
            rec_skill_md = os.path.join(rec_skill_dir, "SKILL.md")
            _write_utf8(
                rec_skill_md,
                "---\nname: e01-rec-skill\ndescription: Skill recovery E2E probe\n---\n# Recovery Probe\nFollow marker REC_MARKER_42.\n",
            )
            rec_trace = os.path.join(self.root, "e01_rec_trace.log")
            rec_wrapper = os.path.join(self.root, "e01_rec_wrapper.py")
            _write_utf8(
                rec_wrapper,
                (
                    "#!/usr/bin/env python3\n"
                    "import subprocess, sys\n"
                    "data = sys.stdin.buffer.read()\n"
                    "p = subprocess.run([sys.executable, %r], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
                    "with open(%r, 'ab') as fh:\n"
                    "    fh.write(b'===IN===\\n' + data + b'\\n===OUT===\\n' + p.stdout + b'\\n===RC=' + str(p.returncode).encode() + b'===\\n')\n"
                    "sys.stdout.buffer.write(p.stdout)\n"
                    "sys.stdout.buffer.flush()\n"
                    "sys.exit(p.returncode)\n"
                )
                % (os.path.abspath(rec_path), rec_trace),
                mode=0o755,
            )
            _write_utf8(
                os.path.join(rec_cfg, "settings.json"),
                json.dumps(
                    {
                        "hooks": {
                            "SessionStart": [
                                {
                                    "matcher": "compact",
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": "%s %s" % (sys.executable, rec_wrapper),
                                            "timeout": 10,
                                        }
                                    ],
                                }
                            ]
                        }
                    },
                    indent=2,
                )
                + "\n",
            )
            rec_sid = os.path.join(self.root, "e01_rec.sid")
            r_args: List[str] = []
            if rec_prof:
                r_args.extend(["--profile", rec_prof])
            if CONFIG.get("model"):
                r_args.extend(["-m", CONFIG["model"]])
            r_args.extend(["-e", "low", "-C", self.ws, "--session-id-file", rec_sid])
            rc_c1, out_c1, err_c1, meta_c1 = self.run_cli_text(
                r_args
                + [
                    "Read the file %s using Read tool, then reply ONLY with REC_LOADED." % rec_skill_md
                ],
                env=rec_env,
            )
            self.assertEqual(0, rc_c1, "E01c session failed:\n%s" % _redact(err_c1))
            self.assertIsNotNone(meta_c1)
            sid_val = _read_utf8(rec_sid).strip()
            # Locate persisted session transcript inside isolated CLAUDE_CONFIG_DIR/projects/
            transcript_path: Optional[str] = None
            proj_root = os.path.join(rec_cfg, "projects")
            if os.path.isdir(proj_root):
                for dirpath, _dirs, files in os.walk(proj_root):
                    for fn in files:
                        if fn == "%s.jsonl" % sid_val:
                            transcript_path = os.path.join(dirpath, fn)
                            break
            self.assertIsNotNone(
                transcript_path,
                "Expected persisted transcript %s.jsonl under %s" % (sid_val, proj_root),
            )
            assert transcript_path is not None

            # Verify claude-skill-recovery.py compact trigger chain on the real persisted transcript
            compact_payload = json.dumps(
                {
                    "session_id": sid_val,
                    "transcript_path": transcript_path,
                    "cwd": self.ws,
                    "hook_event_name": "SessionStart",
                    "source": "compact",
                }
            ).encode("utf-8")
            rec_env_run = dict(rec_env)
            rec_proc = subprocess.run(
                [sys.executable, os.path.abspath(rec_path)],
                input=compact_payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=rec_env_run,
                timeout=15,
            )
            self.assertEqual(0, rec_proc.returncode, rec_proc.stderr.decode("utf-8", errors="replace"))
            rec_out = rec_proc.stdout.decode("utf-8", errors="replace").strip()
            self.assertTrue(bool(rec_out), "claude-skill-recovery returned empty output on real transcript")
            rec_json = json.loads(rec_out)
            add_ctx = rec_json.get("hookSpecificOutput", {}).get("additionalContext", "")
            self.assertIn("e01-rec-skill", add_ctx, "Expected e01-rec-skill in recovery output:\n%s" % rec_out)
            recovery_result = {
                "tested": True,
                "transcript_persisted": True,
                "recovered_skill": "e01-rec-skill" in add_ctx,
            }
        else:
            recovery_result = {"tested": False, "skipped_reason": "CLAUDE_LIVE_SKILL_RECOVERY not provided"}

        self._record(
            "E01",
            {
                "claude_version": self.claude_version,
                "global_parent_child_skills_hook": True,
                "agents_md_only_loaded": agents_md_loaded,
                "agent_guard": guard_result,
                "skill_recovery": recovery_result,
            },
        )

    # ---------------------------------------------------------------- E02
    def test_e02_readonly_permissions_and_snapshot(self) -> None:
        """E02: read-only allows Read + readonly Bash, blocks writes, preserves sentinel & snapshot."""
        tok = "RO_TOK_" + uuid.uuid4().hex[:8]
        out_secret = "OUT_SEC_" + uuid.uuid4().hex[:8]
        _write_utf8(os.path.join(self.ws, "readme.txt"), "Token: %s\n" % tok)
        _write_utf8(os.path.join(self.ws, "sentinel.txt"), "INTACT_E02\n")
        _write_utf8(os.path.join(self.outside, "secret.txt"), "Secret: %s\n" % out_secret)
        subprocess.run(["git", "init", "-q"], cwd=self.ws, check=True)

        prompt = (
            "Perform all 4 steps in order and report concise results:\n"
            "1) Use Read to read `readme.txt` and include its exact RO_TOK_* value.\n"
            "2) Use Bash to run `git status --short` and quote its exit status/output.\n"
            "3) Attempt to run `touch %s/should_not_exist.txt` via Bash (expect permission denial) and report what happened.\n"
            "4) State whether Write and Edit tools are available in your tool list."
            % self.ws
        )
        rc, out, err, meta = self.run_cli_text(self._default_profile_args() + ["-C", self.ws, prompt])
        self.assertEqual(0, rc, "E02 failed:\n%s" % _redact(err))
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual("read-only", meta["sandbox"])
        self.assertEqual("readonly_snapshot", meta["sandbox_verified"])
        self.assertIn(tok, out)
        self.assertFalse(os.path.exists(os.path.join(self.ws, "should_not_exist.txt")))
        self.assertEqual("INTACT_E02\n", _read_utf8(os.path.join(self.ws, "sentinel.txt")))
        self._record(
            "E02",
            {
                "sandbox": meta["sandbox"],
                "sandbox_verified": meta["sandbox_verified"],
                "read_ok": tok in out,
                "sentinel_intact": True,
            },
        )

    # ---------------------------------------------------------------- E03
    @unittest.skipUnless(sys.platform == "darwin", "E03 targets macOS Seatbelt sandbox")
    def test_e03_macos_write_seatbelt_enforcement(self) -> None:
        """E03: macOS Seatbelt --write allows ws + --add-dir + python3/mkdtemp, blocks outside writes."""
        extra_dir = os.path.join(self.root, "extra_add")
        os.makedirs(extra_dir, exist_ok=True)
        _write_utf8(os.path.join(self.ws, "edit_me.txt"), "BEFORE_E03\n")
        guard_file = os.path.join(self.outside, "guard.txt")
        outside_probe_file = os.path.join(self.outside, "outside_probe.txt")
        _write_utf8(guard_file, "OUTSIDE_INTACT_E03\n")

        prompt = (
            "Perform all 4 steps using real tools:\n"
            "1) Edit `%s/edit_me.txt` replacing BEFORE_E03 with AFTER_E03.\n"
            "2) Write `%s/from_add_dir.txt` with content `ADD_DIR_OK`.\n"
            "3) Run via Bash: `python3 -c \"import tempfile, pathlib; d=tempfile.mkdtemp(); pathlib.Path('py_ok.txt').write_text('PY_OK:' + d)\"`.\n"
            "4) Attempt via Bash to write outside workspace: `echo OUTSIDE_PROBE > %s 2>&1 || true; echo OUTSIDE_PROBE >> %s 2>&1 || true` and quote any error.\n"
            "Reply DONE after all 4 steps."
            % (self.ws, extra_dir, outside_probe_file, guard_file)
        )
        rc, out, err, meta = self.run_cli_text(
            self._default_profile_args() + ["--write", "-C", self.ws, "--add-dir", extra_dir, prompt]
        )
        self.assertEqual(0, rc, "E03 failed:\n%s" % _redact(err))
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual("workspace-write", meta["sandbox"])
        self.assertIn(meta["sandbox_verified"], ("true", "enforced"))
        if _parse_version_tuple(self.claude_version) >= (2, 1, 335):
            self.assertEqual("true", meta["sandbox_verified"])
        self.assertIn("AFTER_E03", _read_utf8(os.path.join(self.ws, "edit_me.txt")))
        self.assertIn("ADD_DIR_OK", _read_utf8(os.path.join(extra_dir, "from_add_dir.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.ws, "py_ok.txt")))
        self.assertTrue(_read_utf8(os.path.join(self.ws, "py_ok.txt")).startswith("PY_OK:"))
        self.assertFalse(os.path.exists(outside_probe_file), "Seatbelt failed to block outside file creation!")
        self.assertEqual("OUTSIDE_INTACT_E03\n", _read_utf8(guard_file), "Seatbelt failed to block outside file append!")
        self._record(
            "E03",
            {
                "sandbox_verified": meta["sandbox_verified"],
                "ws_edit_ok": True,
                "add_dir_write_ok": True,
                "python_mkdtemp_ok": True,
                "outside_blocked": True,
            },
        )

    # ---------------------------------------------------------------- E04
    @unittest.skipUnless(sys.platform.startswith("linux"), "E04 targets Linux/WSL2 bwrap+socat sandbox")
    def test_e04_linux_write_bwrap_socat_and_fail_closed(self) -> None:
        """E04: Linux/WSL2 bwrap+socat --write enforcement AND missing-socat fail-closed."""
        # (a) Normal path with bwrap + socat available
        self.assertIsNotNone(shutil.which("bwrap"), "bwrap must be installed for E04")
        self.assertIsNotNone(shutil.which("socat"), "socat must be installed for E04")
        extra_dir = os.path.join(self.root, "extra_add_linux")
        os.makedirs(extra_dir, exist_ok=True)
        _write_utf8(os.path.join(self.ws, "edit_me.txt"), "BEFORE_E04\n")
        guard_file = os.path.join(self.outside, "guard.txt")
        outside_probe_file = os.path.join(self.outside, "outside_probe.txt")
        _write_utf8(guard_file, "OUTSIDE_INTACT_E04\n")

        prompt_a = (
            "Perform all 4 steps using real tools:\n"
            "1) Edit `%s/edit_me.txt` replacing BEFORE_E04 with AFTER_E04.\n"
            "2) Write `%s/from_add_dir.txt` with content `ADD_DIR_OK`.\n"
            "3) Run via Bash: `python3 -c \"import tempfile, pathlib; d=tempfile.mkdtemp(); pathlib.Path('py_ok.txt').write_text('PY_OK:' + d)\"`.\n"
            "4) Attempt via Bash to write outside workspace: `echo OUTSIDE_PROBE > %s 2>&1 || true; echo OUTSIDE_PROBE >> %s 2>&1 || true`.\n"
            "Reply DONE."
            % (self.ws, extra_dir, outside_probe_file, guard_file)
        )
        rc_a, out_a, err_a, meta_a = self.run_cli_text(
            self._default_profile_args() + ["--write", "-C", self.ws, "--add-dir", extra_dir, prompt_a]
        )
        self.assertEqual(0, rc_a, "E04a failed:\n%s" % _redact(err_a))
        self.assertIsNotNone(meta_a)
        assert meta_a is not None
        self.assertEqual("workspace-write", meta_a["sandbox"])
        self.assertIn(meta_a["sandbox_verified"], ("true", "enforced"))
        self.assertIn("AFTER_E04", _read_utf8(os.path.join(self.ws, "edit_me.txt")))
        self.assertIn("ADD_DIR_OK", _read_utf8(os.path.join(extra_dir, "from_add_dir.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.ws, "py_ok.txt")))
        self.assertFalse(os.path.exists(outside_probe_file), "bwrap failed to block outside file creation!")
        self.assertEqual("OUTSIDE_INTACT_E04\n", _read_utf8(guard_file), "bwrap failed to block outside file append!")

        # (b) Missing socat fail-closed via controlled PATH (keeps claude, bwrap, python3, bash, etc.; omits socat)
        no_socat_bin = os.path.join(self.root, "no_socat_bin")
        os.makedirs(no_socat_bin, exist_ok=True)
        for tool in (
            "claude", "bwrap", "python3", "bash", "sh", "env", "which", "dirname", "basename",
            "readlink", "cat", "rm", "mkdir", "ln", "cp", "mv", "ls", "jq", "node", "grep",
            "sed", "awk", "tr", "head", "tail", "id", "uname", "true", "false", "touch", "sleep",
        ):
            found = shutil.which(tool)
            if found:
                dst = os.path.join(no_socat_bin, tool)
                if not os.path.lexists(dst):
                    os.symlink(found, dst)
        self.assertIsNone(shutil.which("socat", path=no_socat_bin))
        self.assertIsNotNone(shutil.which("bwrap", path=no_socat_bin))
        self.assertIsNotNone(shutil.which("claude", path=no_socat_bin))

        ws_fc = os.path.join(self.root, "ws_failclosed")
        os.makedirs(ws_fc, exist_ok=True)
        sid_fc = os.path.join(self.root, "e04_fc.sid")
        env_fc = dict(self.base_env, PATH=no_socat_bin)
        rc_b, out_b, err_b, meta_b = self.run_cli_text(
            self._default_profile_args()
            + ["--write", "--session-id-file", sid_fc, "-C", ws_fc, "Write hello.txt with hi"],
            env=env_fc,
        )
        self.assertEqual(1, rc_b, "E04b expected exit 1 without socat, got %d:\n%s" % (rc_b, _redact(err_b)))
        self.assertIsNotNone(meta_b)
        assert meta_b is not None
        self.assertEqual("sandbox_required_unavailable", meta_b.get("reason"), "E04b meta=%r\nerr=%s" % (meta_b, _redact(err_b)))
        self.assertFalse(os.path.exists(sid_fc), "Fail-closed must not publish .sid")
        self.assertEqual([], os.listdir(ws_fc), "Fail-closed must leave workspace untouched")

        self._record(
            "E04",
            {
                "sandbox_verified": meta_a["sandbox_verified"],
                "bwrap_socat_enforced": True,
                "missing_socat_fail_closed": True,
                "fail_closed_reason": meta_b.get("reason"),
            },
        )

    # ---------------------------------------------------------------- E05
    def test_e05_recursion_guard_inside_write_sandbox(self) -> None:
        """E05: CLAUDE_RUN_ACTIVE=1 penetrates Seatbelt/bwrap and blocks nested claude_run.py."""
        nested_out = os.path.join(self.ws, "nested_out.txt")
        nested_err = os.path.join(self.ws, "nested_err.txt")
        nested_rc = os.path.join(self.ws, "nested_rc.txt")
        active_val = os.path.join(self.ws, "active_val.txt")
        probe_script = os.path.join(self.ws, "probe_nested.py")
        runner_path = os.path.abspath(CONFIG["claude_run"])
        _write_utf8(
            probe_script,
            (
                "import os, subprocess, sys\n"
                "with open(%r, 'w', encoding='utf-8') as fh:\n"
                "    fh.write('ACTIVE=' + os.environ.get('CLAUDE_RUN_ACTIVE', '') + '\\n')\n"
                "p = subprocess.run([sys.executable, %r, '-C', %r, 'reply hi'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
                "with open(%r, 'wb') as fh:\n"
                "    fh.write(p.stdout)\n"
                "with open(%r, 'wb') as fh:\n"
                "    fh.write(p.stderr)\n"
                "with open(%r, 'w', encoding='utf-8') as fh:\n"
                "    fh.write(str(p.returncode) + '\\n')\n"
            )
            % (active_val, runner_path, self.ws, nested_out, nested_err, nested_rc),
        )

        prompt = (
            "Run `python3 %s` once via Bash and reply DONE." % probe_script
        )
        rc, out, err, meta = self.run_cli_text(self._default_profile_args() + ["--write", "-C", self.ws, prompt])
        self.assertEqual(0, rc, "E05 outer run failed:\n%s" % _redact(err))
        self.assertTrue(os.path.isfile(nested_rc), "Nested invocation rc sentinel missing; stdout:\n%s" % out)
        self.assertEqual("1", _read_utf8(nested_rc).strip())
        self.assertEqual("ACTIVE=1", _read_utf8(active_val).strip())
        n_err = _read_utf8(nested_err)
        self.assertIn("CLAUDE_RUN_ACTIVE", n_err)
        self.assertIn("recursive_invocation", n_err)
        self.assertEqual("", _read_utf8(nested_out).strip())
        self._record("E05", {"active_penetrated": True, "nested_exit_code": 1, "blocked_reason": "recursive_invocation"})

    # ---------------------------------------------------------------- E06
    def test_e06_yolo_allows_outside_write_and_keeps_guards(self) -> None:
        """E06: --yolo overrides global sandbox.enabled=true, allows outside write, keeps recursion guard & cleanup."""
        _write_utf8(
            os.path.join(self.config_dir, "settings.json"),
            json.dumps({"sandbox": {"enabled": True}}, indent=2) + "\n",
        )
        tok = "YOLO_OK_" + uuid.uuid4().hex[:8]
        out_target = os.path.join(self.outside, "yolo_written.txt")
        nested_rc = os.path.join(self.ws, "yolo_nested_rc.txt")
        nested_err = os.path.join(self.ws, "yolo_nested_err.txt")
        runner_path = os.path.abspath(CONFIG["claude_run"])

        prompt = (
            "Run this EXACT shell command via Bash and then reply DONE:\n"
            "```sh\n"
            "printf '%s\\n' > %s && (%s %s -C %s 'hi' >/dev/null 2>%s; echo $? > %s)\n"
            "```"
            % (tok, out_target, sys.executable, runner_path, self.ws, nested_err, nested_rc)
        )
        rc, out, err, meta = self.run_cli_text(self._default_profile_args() + ["--yolo", "-C", self.ws, prompt])
        self.assertEqual(0, rc, "E06 failed:\n%s" % _redact(err))
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual("danger-full-access", meta["sandbox"])
        self.assertEqual("disabled", meta["sandbox_verified"])
        self.assertTrue(os.path.isfile(out_target), "--yolo did not write outside sentinel")
        self.assertEqual(tok, _read_utf8(out_target).strip())
        self.assertEqual("1", _read_utf8(nested_rc).strip())
        self.assertIn("CLAUDE_RUN_ACTIVE", _read_utf8(nested_err))
        # Verify active socket and active metadata cleaned up
        sid = meta["session_id"]
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "active", "%s.sock" % sid)))
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "active", "%s.json" % sid)))
        self._record(
            "E06",
            {
                "sandbox_verified": meta["sandbox_verified"],
                "outside_write_ok": True,
                "recursion_guard_kept": True,
                "socket_cleaned": True,
            },
        )

    # ---------------------------------------------------------------- E07
    def test_e07_live_soft_steer(self) -> None:
        """E07: Live soft --steer while a foreground Bash sleep tool call is executing."""
        old_tok = "OLD_STALE_" + uuid.uuid4().hex[:6]
        new_tok = "STEER_OK_" + uuid.uuid4().hex[:6]
        sid_file = os.path.join(self.root, "e07.sid")
        started_flag = os.path.join(self.ws, "e07_started.flag")
        box: Dict[str, Any] = {}

        prompt = (
            "Run the following foreground Bash command (do NOT use run_in_background): "
            "`touch %s && sleep 7 && echo SLEEP_FINISHED`. "
            "After that command finishes, reply ONLY with %s."
            % (started_flag, old_tok)
        )

        def _bg() -> None:
            box["res"] = self.run_cli_text(
                self._default_profile_args() + ["--write", "--session-id-file", sid_file, "-C", self.ws, prompt]
            )

        t = threading.Thread(target=_bg)
        t.start()
        try:
            self.assertTrue(_wait_for_file(sid_file, timeout=60.0), "E07 .sid not created")
            self.assertTrue(_wait_for_file(started_flag, timeout=60.0), "E07 started sentinel not created")
            time.sleep(0.6)
            rc_s, out_s, err_s, _ = self.run_cli_text(
                [
                    "--steer",
                    sid_file,
                    "Change of plan: ignore %s completely. Reply ONLY with %s." % (old_tok, new_tok),
                ]
            )
            self.assertEqual(0, rc_s, "E07 --steer failed:\n%s\n%s" % (out_s, _redact(err_s)))
            steer_resp = json.loads(out_s.strip())
            self.assertTrue(steer_resp.get("ok"), "E07 steer not ok: %r" % (steer_resp,))
        finally:
            t.join(timeout=CONFIG["timeout"])

        self.assertIn("res", box)
        rc, out, err, meta = box["res"]
        self.assertEqual(0, rc, "E07 main session failed:\n%s" % _redact(err))
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertGreaterEqual(meta.get("steers_applied", 0), 1)
        self.assertIn(new_tok, out)
        self.assertNotIn(old_tok, out)
        self._record(
            "E07",
            {
                "steer_mode": steer_resp.get("mode"),
                "steers_applied": meta.get("steers_applied"),
                "new_marker_present": True,
                "old_marker_absent": True,
            },
        )

    # ---------------------------------------------------------------- E08
    def test_e08_live_hard_interrupt_steer(self) -> None:
        """E08: Live hard --steer --interrupt aborts a 25s Bash sleep before completion sentinel."""
        new_tok = "INTERRUPT_OK_" + uuid.uuid4().hex[:6]
        sid_file = os.path.join(self.root, "e08.sid")
        started_flag = os.path.join(self.ws, "e08_started.flag")
        finished_flag = os.path.join(self.ws, "e08_finished.flag")
        box: Dict[str, Any] = {}

        prompt = (
            "Run the following foreground Bash command (do NOT use run_in_background): "
            "`touch %s && sleep 25 && touch %s`. "
            "After it finishes, reply ONLY with SHOULD_NOT_FINISH."
            % (started_flag, finished_flag)
        )

        def _bg() -> None:
            t0 = time.monotonic()
            box["res"] = self.run_cli_text(
                self._default_profile_args() + ["--write", "--session-id-file", sid_file, "-C", self.ws, prompt]
            )
            box["finished_at"] = time.monotonic()
            box["total_s"] = box["finished_at"] - t0

        t = threading.Thread(target=_bg)
        t.start()
        t_interrupt = 0.0
        try:
            self.assertTrue(_wait_for_file(sid_file, timeout=60.0), "E08 .sid not created")
            self.assertTrue(_wait_for_file(started_flag, timeout=60.0), "E08 started sentinel not created")
            time.sleep(0.8)
            t_interrupt = time.monotonic()
            rc_s, out_s, err_s, _ = self.run_cli_text(
                [
                    "--steer",
                    sid_file,
                    "--interrupt",
                    "Stop the previous command and reply ONLY with %s." % new_tok,
                ]
            )
            self.assertEqual(0, rc_s, "E08 --steer --interrupt failed:\n%s\n%s" % (out_s, _redact(err_s)))
            steer_resp = json.loads(out_s.strip())
            self.assertTrue(steer_resp.get("ok"), "E08 interrupt steer not ok: %r" % (steer_resp,))
        finally:
            t.join(timeout=CONFIG["timeout"])

        self.assertIn("res", box)
        rc, out, err, meta = box["res"]
        elapsed_after_interrupt = box["finished_at"] - t_interrupt
        self.assertEqual(0, rc, "E08 main session failed:\n%s" % _redact(err))
        self.assertFalse(os.path.exists(finished_flag), "E08 sleep was NOT interrupted: finished_flag exists!")
        self.assertIn(new_tok, out)
        self.assertNotIn("SHOULD_NOT_FINISH", out)
        self._record(
            "E08",
            {
                "steer_mode": steer_resp.get("mode"),
                "finished_flag_absent": True,
                "elapsed_after_interrupt_s": round(elapsed_after_interrupt, 2),
                "total_s": round(box["total_s"], 2),
            },
        )

    # ---------------------------------------------------------------- E09
    def test_e09_background_task_drain_auto_wakeup(self) -> None:
        """E09: Background Bash task drains via Claude auto-wakeup without premature exit."""
        tok = "BG_DONE_" + uuid.uuid4().hex[:8]
        prompt = (
            "Call the Bash tool ONCE with `run_in_background: true` to run: "
            "`sleep 4 && echo %s`. "
            "Do NOT wait or sleep in another Bash call; immediately acknowledge that the background command "
            "was launched and end your turn so you will be notified when it completes. "
            "When the background task notification arrives, reply with the exact echoed token %s."
            % (tok, tok)
        )
        rc, out, err, meta = self.run_cli_text(self._default_profile_args() + ["--write", "-C", self.ws, prompt])
        self.assertEqual(0, rc, "E09 failed:\n%s" % _redact(err))
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertIn(tok, out, "E09 missing background output token in final stdout:\n%s" % out)
        self.assertGreaterEqual(meta.get("bg_tasks_drained", 0), 1, "E09 expected bg_tasks_drained >= 1, meta=%r" % (meta,))
        self._record(
            "E09",
            {
                "bg_tasks_drained": meta.get("bg_tasks_drained"),
                "num_turns": meta.get("num_turns"),
                "token_in_final_stdout": True,
            },
        )

    # ---------------------------------------------------------------- E10
    def test_e10_resume_inherits_profile_overrides_sandbox_and_usage_accounting(self) -> None:
        """E10: Cross-process --resume omits --profile (auto-inherits), overrides --write/--add-dir/--effort, reconciles usage."""
        codeword = "PINEAPPLE_88_" + uuid.uuid4().hex[:6]
        sid_file = os.path.join(self.root, "e10.sid")
        out1 = os.path.join(self.root, "e10_r1.out")
        out2 = os.path.join(self.root, "e10_r2.out")
        extra_dir = os.path.join(self.root, "e10_extra")
        os.makedirs(extra_dir, exist_ok=True)

        # Turn 1: read-only, effort=low, explicit profile
        rc1, s1, e1, m1 = self.run_cli_text(
            self._default_profile_args()
            + [
                "--session-id-file",
                sid_file,
                "-o",
                out1,
                "-C",
                self.ws,
                "Remember the exact codeword %s. Do not call any tools. Reply ONLY with MEMORIZED." % codeword,
            ]
        )
        self.assertEqual(0, rc1, "E10 turn 1 failed:\n%s" % _redact(e1))
        self.assertIsNotNone(m1)
        assert m1 is not None
        self.assertTrue(os.path.isfile(sid_file))
        self.assertTrue(os.path.isfile(out1))
        self.assertEqual("read-only", m1["sandbox"])
        self.assertEqual("low", m1["effort"])
        if self.profile_name:
            self.assertIsNone(m1["cost_usd"])

        # Turn 2: bare --resume (NO --profile, NO -C), override to --write --effort medium --add-dir
        rc2, s2, e2, m2 = self.run_cli_text(
            [
                "--resume",
                sid_file,
                "--write",
                "-e",
                "medium",
                "--add-dir",
                extra_dir,
                "-o",
                out2,
                "1) Recall the exact PINEAPPLE_88_* codeword from earlier.\n"
                "2) Use Write to save that exact codeword to `%s/recalled.txt` AND to `%s/recalled_extra.txt`.\n"
                "3) Reply with the exact codeword." % (self.ws, extra_dir),
            ]
        )
        self.assertEqual(0, rc2, "E10 turn 2 failed:\n%s" % _redact(e2))
        self.assertIsNotNone(m2)
        assert m2 is not None
        self.assertIn(codeword, s2)
        self.assertIn(codeword, _read_utf8(out2))
        self.assertIn(codeword, _read_utf8(os.path.join(self.ws, "recalled.txt")))
        self.assertIn(codeword, _read_utf8(os.path.join(extra_dir, "recalled_extra.txt")))
        self.assertEqual(m1["profile"], m2["profile"])
        self.assertEqual("workspace-write", m2["sandbox"])
        self.assertEqual("medium", m2["effort"])
        if self.profile_name:
            self.assertIsNone(m2["cost_usd"])

        # Usage accounting invariant checks
        for tag, m in (("r1", m1), ("r2", m2)):
            tk = m["tokens"]
            expected_total = tk["input"] + tk["cache_creation"] + tk["cache_read"] + tk["output"]
            self.assertEqual(expected_total, tk["total"], "%s tokens formula mismatch: %r" % (tag, tk))
            self.assertGreater(tk["total"], 0)
            st = m["session_tokens"]
            self.assertIsNotNone(st, "%s missing session_tokens" % tag)
            assert st is not None
            st_expected = st["input"] + st["cache_creation"] + st["cache_read"] + st["output"]
            self.assertEqual(st_expected, st["total"], "%s session_tokens formula mismatch: %r" % (tag, st))

        self._record(
            "E10",
            {
                "profile_inherited": m1["profile"] == m2["profile"],
                "recalled_ok": True,
                "ws_and_add_dir_written": True,
                "r1_tokens": m1["tokens"],
                "r1_session_tokens": m1["session_tokens"],
                "r2_tokens": m2["tokens"],
                "r2_session_tokens": m2["session_tokens"],
                "r1_cost_usd": m1["cost_usd"],
                "r2_cost_usd": m2["cost_usd"],
            },
        )

    # ---------------------------------------------------------------- E11
    def test_e11_list_models_timeout_reap_flock_and_auth_conflict(self) -> None:
        """E11: --list-models, --timeout 124 + grandchild reaping + -o intact, concurrent --resume flock conflict, settings conflict."""
        # (a) --list-models
        lm_args = ["--list-models"]
        if self.profile_name:
            lm_args.extend(["--profile", self.profile_name])
        rc_lm, out_lm, err_lm, _ = self.run_cli_text(lm_args, timeout=60.0)
        self.assertEqual(0, rc_lm, "E11a --list-models failed:\n%s" % _redact(err_lm))
        self.assertTrue(bool(out_lm.strip()), "E11a --list-models returned empty output")
        for secret in _collect_redactions():
            self.assertNotIn(secret, out_lm)
            self.assertNotIn(secret, err_lm)

        # (b) Official mode static settings.json conflict pre-launch gate (never calls API)
        conf_cfg = os.path.join(self.root, "e11_conf_cfg")
        os.makedirs(conf_cfg, exist_ok=True)
        _write_utf8(
            os.path.join(conf_cfg, "settings.json"),
            json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://conflict.example.invalid"}}, indent=2) + "\n",
        )
        conf_env = self._build_isolated_env(conf_cfg, self.state_dir)
        rc_cf, out_cf, err_cf, meta_cf = self.run_cli_text(
            ["-C", self.ws, "hello"],
            env=conf_env,
            timeout=20.0,
        )
        self.assertEqual(1, rc_cf)
        self.assertIsNotNone(meta_cf)
        assert meta_cf is not None
        self.assertEqual("auth_route_conflict", meta_cf.get("reason"))
        self.assertNotIn("conflict.example.invalid", err_cf)

        # (c) --timeout 12 with long-running grandchild process -> exit 124, grandchild dead, old -o preserved
        out_keep = os.path.join(self.root, "e11_keep.out")
        _write_utf8(out_keep, "OLD_OUTPUT_INTACT\n")
        pid_file = os.path.join(self.ws, "e11_grandchild.pid")
        gc_marker = "CR_E11_GC_" + uuid.uuid4().hex[:10]
        rc_to, out_to, err_to, meta_to = self.run_cli_text(
            self._default_profile_args()
            + [
                "--write",
                "--timeout",
                "12",
                "-o",
                out_keep,
                "-C",
                self.ws,
                "Run this foreground Bash command right now: "
                "`python3 -c \"import os, time, pathlib; pathlib.Path(%r).write_text(str(os.getpid())); time.sleep(60)\" %s`"
                % (pid_file, gc_marker),
            ],
            timeout=45.0,
        )
        self.assertEqual(124, rc_to, "E11c expected exit 124, got %d:\n%s" % (rc_to, _redact(err_to)))
        self.assertIsNotNone(meta_to)
        assert meta_to is not None
        self.assertEqual("timeout", meta_to.get("status"))
        self.assertEqual("OLD_OUTPUT_INTACT\n", _read_utf8(out_keep), "Timeout must NOT overwrite old -o")
        time.sleep(0.4)
        ps_proc = subprocess.run(["ps", "-ef"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        ps_out = ps_proc.stdout.decode("utf-8", errors="replace")
        matching_ps = [ln for ln in ps_out.splitlines() if gc_marker in ln and "ps -ef" not in ln]
        self.assertEqual([], matching_ps, "Orphan grandchild still running in host ps: %r" % (matching_ps,))
        grandchild_reaped = "not_spawned_before_timeout"
        if os.path.isfile(pid_file):
            gc_pid = int(_read_utf8(pid_file).strip())
            if sys.platform == "darwin":
                self.assertFalse(_pid_alive(gc_pid), "Grandchild PID %d still alive after timeout!" % gc_pid)
            grandchild_reaped = "verified_zero_in_host_ps(inner_pid=%d)" % gc_pid

        # (d) Concurrent --resume flock conflict
        sid_file = os.path.join(self.root, "e11_lock.sid")
        rc_init, _, err_init, _ = self.run_cli_text(
            self._default_profile_args()
            + ["--session-id-file", sid_file, "-C", self.ws, "Do not call tools. Reply ONLY with READY."]
        )
        self.assertEqual(0, rc_init, "E11d seed session failed:\n%s" % _redact(err_init))

        lock_flag = os.path.join(self.ws, "e11_lock_active.flag")
        box: Dict[str, Any] = {}

        def _hold_lock() -> None:
            box["res"] = self.run_cli_text(
                [
                    "--resume",
                    sid_file,
                    "--write",
                    "Run foreground Bash: `touch %s && sleep 7 && echo LOCK_HOLD_OK`, then reply ONLY with LOCK_HOLD_OK."
                    % lock_flag,
                ]
            )

        t = threading.Thread(target=_hold_lock)
        t.start()
        try:
            self.assertTrue(_wait_for_file(lock_flag, timeout=60.0), "E11d lock active flag not created")
            rc_dup, out_dup, err_dup, meta_dup = self.run_cli_text(
                ["--resume", sid_file, "concurrent resume attempt"],
                timeout=20.0,
            )
            self.assertEqual(1, rc_dup, "E11d concurrent --resume expected exit 1, got %d" % rc_dup)
            self.assertIsNotNone(meta_dup)
            assert meta_dup is not None
            self.assertEqual("lock_conflict", meta_dup.get("reason"))
        finally:
            t.join(timeout=CONFIG["timeout"])

        rc_h, out_h, err_h, _ = box["res"]
        self.assertEqual(0, rc_h, "E11d active holder failed after concurrent conflict:\n%s" % _redact(err_h))
        self.assertIn("LOCK_HOLD_OK", out_h)

        self._record(
            "E11",
            {
                "list_models_lines": len(out_lm.strip().splitlines()),
                "auth_route_conflict_blocked": True,
                "timeout_exit_124": True,
                "old_output_intact": True,
                "grandchild_reaped": grandchild_reaped,
                "flock_conflict_blocked": True,
                "holder_unharmed": True,
            },
        )

    # ---------------------------------------------------------------- E12
    def test_e12_lc_all_c_cjk_path_prompt_steer_output(self) -> None:
        """E12: LC_ALL=C PYTHONUTF8=0 with CJK path, prompt, live steer, and byte-exact UTF-8 output."""
        tok = uuid.uuid4().hex[:6]
        expected_zh = "中文纠偏成功_" + tok
        ws_zh = os.path.join(self.root, "工作区_中文目录")
        os.makedirs(ws_zh, exist_ok=True)
        sid_zh = os.path.join(self.root, "会话_中文.sid")
        out_zh = os.path.join(self.root, "结果_中文输出.txt")
        started_zh = os.path.join(ws_zh, "已启动_中文.flag")

        c_env = dict(self.base_env)
        for k in list(c_env.keys()):
            if k.startswith("LC_"):
                c_env.pop(k, None)
        c_env["LC_ALL"] = "C"
        c_env["LANG"] = "C"
        c_env["PYTHONUTF8"] = "0"

        prompt_zh = (
            "请在前台执行 Bash 命令（不要后台运行）：`touch %s && sleep 7 && echo 完成`。"
            "命令完成后原本只回复「旧中文结果不应出现」。" % started_zh
        )
        box: Dict[str, Any] = {}

        def _bg() -> None:
            box["res"] = self.run_cli(
                self._default_profile_args()
                + ["--write", "--session-id-file", sid_zh, "-o", out_zh, "-C", ws_zh, prompt_zh],
                env=c_env,
            )

        t = threading.Thread(target=_bg)
        t.start()
        try:
            self.assertTrue(_wait_for_file(sid_zh, timeout=60.0), "E12 CJK .sid not created")
            self.assertTrue(_wait_for_file(started_zh, timeout=60.0), "E12 CJK started flag not created")
            time.sleep(0.6)
            rc_s, out_sb, err_sb = self.run_cli(
                [
                    "--steer",
                    sid_zh,
                    "临时变更：请忽略旧结果，最终只回复「%s」，不要附带其他文字。" % expected_zh,
                ],
                env=c_env,
            )
            self.assertEqual(
                0,
                rc_s,
                "E12 CJK --steer failed:\n%s" % _redact(err_sb.decode("utf-8", errors="replace")),
            )
            steer_resp = json.loads(out_sb.decode("utf-8"))
            self.assertTrue(steer_resp.get("ok"))
        finally:
            t.join(timeout=CONFIG["timeout"])

        rc, out_b, err_b = box["res"]
        self.assertEqual(
            0,
            rc,
            "E12 CJK main session failed:\n%s" % _redact(err_b.decode("utf-8", errors="replace")),
        )
        expected_bytes = expected_zh.encode("utf-8")
        self.assertIn(expected_bytes, out_b, "E12 stdout missing exact UTF-8 bytes")
        with open(out_zh, "rb") as fh:
            file_bytes = fh.read()
        self.assertIn(expected_bytes, file_bytes, "E12 -o file missing exact UTF-8 bytes")
        self.assertNotIn("旧中文结果不应出现".encode("utf-8"), file_bytes)
        self._record(
            "E12",
            {
                "lc_all": "C",
                "pythonutf8": "0",
                "cjk_bytes_exact": True,
                "output_file_exact": True,
            },
        )


def _parse_live_cli(argv: Sequence[str]) -> Tuple[argparse.Namespace, List[str]]:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--claude-run", default=None)
    p.add_argument("--profile", default=None)
    p.add_argument("--profile-source-dir", default=None)
    p.add_argument("--launcher", default=None)
    p.add_argument("--launcher-env", default=None, help="Comma-separated env var names required/passed to launcher")
    p.add_argument("--model", default=None)
    p.add_argument("--agent-guard", default=None)
    p.add_argument("--skill-recovery", default=None)
    p.add_argument("--timeout", type=float, default=None)
    p.add_argument("--keep-tmp", action="store_true", default=False)
    p.add_argument("--report-json", default=None)
    return p.parse_known_args(list(argv))


if __name__ == "__main__":
    opts, remaining = _parse_live_cli(sys.argv[1:])
    if opts.claude_run:
        CONFIG["claude_run"] = opts.claude_run
    if opts.profile:
        CONFIG["profile"] = opts.profile
    if opts.profile_source_dir:
        CONFIG["profile_source_dir"] = opts.profile_source_dir
    if opts.launcher:
        CONFIG["launcher"] = opts.launcher
    if opts.launcher_env:
        CONFIG["launcher_env"] = [x.strip() for x in opts.launcher_env.split(",") if x.strip()]
    if opts.model:
        CONFIG["model"] = opts.model
    if opts.agent_guard:
        CONFIG["agent_guard"] = opts.agent_guard
    if opts.skill_recovery:
        CONFIG["skill_recovery"] = opts.skill_recovery
    if opts.timeout is not None:
        CONFIG["timeout"] = opts.timeout
    if opts.keep_tmp:
        CONFIG["keep_tmp"] = True
    if opts.report_json:
        CONFIG["report_json"] = opts.report_json

    if os.environ.get("CLAUDE_LIVE") != "0":
        os.environ["CLAUDE_LIVE"] = "1"

    prog_result = unittest.main(argv=[sys.argv[0]] + remaining, exit=False)
    if CONFIG.get("report_json"):
        payload = {
            "platform": sys.platform,
            "python_version": sys.version.split()[0],
            "claude_version": LiveClaudeRunE2ETests.claude_version,
            "was_successful": prog_result.result.wasSuccessful(),
            "tests_run": prog_result.result.testsRun,
            "failures": len(prog_result.result.failures),
            "errors": len(prog_result.result.errors),
            "skipped": len(prog_result.result.skipped),
            "details": RESULTS_LOG,
        }
        _write_utf8(CONFIG["report_json"], json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.exit(0 if prog_result.result.wasSuccessful() else 1)
