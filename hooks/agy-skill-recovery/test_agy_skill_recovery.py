#!/usr/bin/env python3
"""Unit tests for hooks/agy-skill-recovery/agy-skill-recovery.py."""

from __future__ import annotations

import importlib.util
import json
import mmap
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

sys.dont_write_bytecode = True

SCRIPT_PATH = Path(__file__).resolve().parent / "agy-skill-recovery.py"
MARKER_PREFIX = "<!-- agy-skill-recovery:v1 "
MARKER_SUFFIX = " -->"
SDK_OUTER_PREFIX = (
    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
    "It is provided by the system as important information to pay attention to.\n\n"
    "<SYSTEM_MESSAGE>\n"
    "The following system message was injected by a PreInvocation hook:\n"
)


def _load_hook_module() -> Any:
    spec = importlib.util.spec_from_file_location("agy_skill_recovery_mod", str(SCRIPT_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HOOK_MOD = _load_hook_module()


def make_skill_expansion(name: str, body: str) -> str:
    return (
        f"/{name} is a [Slash Command]:\n"
        f"<SKILL>The user has explicitly invoked the ({name}) skill. "
        "You must strictly follow the instructions in this skill to process their request. "
        f"Here are its contents:\n{body}</SKILL>"
    )


def make_user_input(
    text: str,
    *,
    skills: Optional[Sequence[Tuple[str, str]]] = None,
    source: str = "USER_EXPLICIT",
    step_index: Optional[int] = None,
    settings_change: bool = False,
    raw_content: Optional[str] = None,
) -> Dict[str, Any]:
    if raw_content is not None:
        content = raw_content
    else:
        meta_parts: List[str] = ["The current local time is: 2026-11-30T00:00:00+08:00."]
        if skills:
            blocks: List[str] = [
                "The user has mentioned some items in the form @[ITEM]. "
                "Here is extra information about the items that were mentioned by the user:"
            ]
            for name, body in skills:
                blocks.append(make_skill_expansion(name, body))
            meta_parts.append("\n\n".join(blocks))
        meta = "\n\n".join(meta_parts)
        content = f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n{meta}\n</ADDITIONAL_METADATA>"
        if settings_change:
            content += (
                "\n<USER_SETTINGS_CHANGE>\n"
                "The user changed setting `Model Selection`.\n"
                "</USER_SETTINGS_CHANGE>"
            )
    return {
        "step_index": step_index,
        "source": source,
        "type": "USER_INPUT",
        "status": "DONE",
        "content": content,
    }


def make_checkpoint(
    *,
    source: str = "SYSTEM",
    status: Any = "DONE",
    include_status: bool = True,
    step_index: Optional[int] = None,
    summary: str = "# Resuming from a compaction\nSummary of ongoing work.",
) -> Dict[str, Any]:
    obj: Dict[str, Any] = {
        "step_index": step_index,
        "source": source,
        "type": "CHECKPOINT",
        "content": summary,
    }
    if include_status:
        obj["status"] = status
    return obj


def make_planner_response(
    tool_calls: Optional[List[Dict[str, Any]]] = None,
    *,
    step_index: Optional[int] = None,
    input_tokens: Optional[int] = None,
    cache_read_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    obj: Dict[str, Any] = {
        "step_index": step_index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
    }
    if tool_calls is not None:
        obj["tool_calls"] = tool_calls
    if input_tokens is not None:
        obj["input_tokens"] = input_tokens
    if cache_read_tokens is not None:
        obj["cache_read_tokens"] = cache_read_tokens
    if output_tokens is not None:
        obj["output_tokens"] = output_tokens
    return obj


def make_hook_system_message(
    injected_text: str,
    *,
    source: str = "SYSTEM_SDK",
    step_index: Optional[int] = None,
    raw_content: Optional[str] = None,
) -> Dict[str, Any]:
    content = (
        raw_content
        if raw_content is not None
        else f"{SDK_OUTER_PREFIX}{injected_text}\n</SYSTEM_MESSAGE>"
    )
    return {
        "step_index": step_index,
        "source": source,
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "content": content,
    }


def make_generic_tool_output(
    content: str = "ok",
    *,
    status: Any = "DONE",
    step_index: Optional[int] = None,
) -> Dict[str, Any]:
    return {
        "step_index": step_index,
        "source": "MODEL",
        "type": "GENERIC",
        "status": status,
        "content": content,
    }


def make_v1_marker_line(offered: Sequence[Dict[str, Any]], extra_top: Optional[Dict[str, Any]] = None) -> str:
    payload: Dict[str, Any] = {"offered": list(offered)}
    if extra_top:
        payload.update(extra_top)
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"{MARKER_PREFIX}{compact}{MARKER_SUFFIX}"


def extract_injected_message(resp: Dict[str, Any]) -> str:
    steps = resp.get("injectSteps")
    if not isinstance(steps, list) or len(steps) != 1:
        raise AssertionError(f"expected single injectStep, got {resp!r}")
    step = steps[0]
    if not isinstance(step, dict) or "systemMessage" not in step:
        raise AssertionError(f"expected systemMessage step, got {step!r}")
    sm = step["systemMessage"]
    if not isinstance(sm, dict) or "systemMessage" not in sm:
        raise AssertionError(f"expected nested systemMessage dict, got {sm!r}")
    if "metadata" in sm:
        raise AssertionError(f"metadata must be omitted for agy 1.5.20 compatibility: {sm!r}")
    return str(sm["systemMessage"])


def parse_marker_from_message(message: str) -> Dict[str, Any]:
    first_line = message.splitlines()[0].strip()
    if not (first_line.startswith(MARKER_PREFIX) and first_line.endswith(MARKER_SUFFIX)):
        raise AssertionError(f"invalid marker first line: {first_line!r}")
    raw = first_line[len(MARKER_PREFIX) : len(first_line) - len(MARKER_SUFFIX)]
    return json.loads(raw)


class AgySkillRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmpdir.name)
        self.fake_home = self.tmpdir / "home"
        self.fake_home.mkdir()
        self.workspace = self.tmpdir / "repo"
        self.workspace.mkdir()
        (self.workspace / ".git").mkdir()
        self.logs_dir = self.tmpdir / "logs"
        self.logs_dir.mkdir()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def write_skill(
        self,
        base_dir: Path,
        dir_name: str,
        *,
        name: Optional[str] = None,
        description: str = "Test skill description.",
        disable_model_invocation: Optional[bool] = None,
        body: str = "# Skill Body\nFollow these rules.",
        raw_content: Optional[str] = None,
    ) -> Path:
        skill_dir = base_dir / dir_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_md = skill_dir / "SKILL.md"
        if raw_content is not None:
            skill_md.write_text(raw_content, encoding="utf-8")
            return skill_md

        fm_lines = ["---"]
        fm_lines.append(f"name: {name if name is not None else dir_name}")
        if description:
            fm_lines.append(f"description: {description}")
        if disable_model_invocation is True:
            fm_lines.append("disable-model-invocation: true")
        elif disable_model_invocation is False:
            fm_lines.append("disable-model-invocation: false")
        fm_lines.append("---")
        skill_md.write_text("\n".join(fm_lines) + "\n" + body, encoding="utf-8")
        return skill_md

    def write_transcript(
        self,
        records: Sequence[Any],
        *,
        filename: str = "transcript_full.jsonl",
        spaced_json: bool = False,
    ) -> Path:
        path = self.logs_dir / filename
        lines: List[str] = []
        next_step = 0
        for rec in records:
            if isinstance(rec, str):
                lines.append(rec)
                continue
            item = dict(rec)
            if "step_index" in item:
                if item["step_index"] is None:
                    item["step_index"] = next_step
                    next_step += 1
                elif isinstance(item["step_index"], int) and not isinstance(item["step_index"], bool):
                    next_step = item["step_index"] + 1
            if spaced_json:
                lines.append(json.dumps(item, ensure_ascii=False, separators=(", ", ": ")))
            else:
                lines.append(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def make_pretool_payload(
        self,
        transcript_path: Optional[Path] = None,
        *,
        tool_name: str = "edit_file",
        tool_args: Optional[Dict[str, Any]] = None,
        step_idx: int = 7,
        last_user_input: str = "continue working",
        cwd: Optional[Path] = None,
        workspace_paths: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "hookEventName": "PreToolUse",
            "lastUserInput": last_user_input,
            "stepIdx": step_idx,
            "toolCall": {
                "id": "call_test_1",
                "name": tool_name,
                "args": tool_args if tool_args is not None else {},
            },
            "cwd": str(cwd if cwd is not None else self.workspace),
            "workspacePaths": (
                workspace_paths if workspace_paths is not None else [str(self.workspace)]
            ),
        }
        if transcript_path is not None:
            payload["transcriptPath"] = str(transcript_path)
        return payload

    def make_payload(
        self,
        transcript_path: Optional[Path] = None,
        *,
        hook_event_name: Any = "PreInvocation",
        last_user_input: str = "continue working",
        invocation_num: Any = 0,
        cwd: Optional[Path] = None,
        workspace_paths: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "hookEventName": hook_event_name,
            "lastUserInput": last_user_input,
            "cwd": str(cwd if cwd is not None else self.workspace),
            "workspacePaths": (
                workspace_paths if workspace_paths is not None else [str(self.workspace)]
            ),
        }
        if invocation_num is not ...:
            payload["invocationNum"] = invocation_num
        if transcript_path is not None:
            payload["transcriptPath"] = str(transcript_path)
        return payload

    def run_hook(
        self,
        stdin_payload: Union[bytes, str, Dict[str, Any]],
        *,
        direct_exec: bool = False,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Tuple[subprocess.CompletedProcess[str], Dict[str, Any]]:
        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        env.pop("AGY_CLI_AUTO_COMPACT_OVERRIDE", None)
        if extra_env:
            env.update(extra_env)
        if isinstance(stdin_payload, bytes):
            stdin_bytes = stdin_payload
        elif isinstance(stdin_payload, str):
            stdin_bytes = stdin_payload.encode("utf-8")
        else:
            stdin_bytes = json.dumps(stdin_payload, ensure_ascii=False).encode("utf-8")
        cmd = [str(SCRIPT_PATH)] if direct_exec else [sys.executable, str(SCRIPT_PATH)]
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            env=env,
            check=False,
        )
        stdout_text = proc.stdout.decode("utf-8")
        stderr_text = proc.stderr.decode("utf-8", errors="replace")
        self.assertEqual(
            proc.returncode,
            0,
            f"hook must exit 0, got {proc.returncode}; stderr={stderr_text!r}",
        )
        parsed = json.loads(stdout_text)
        self.assertIsInstance(parsed, dict)
        completed: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            proc.args, proc.returncode, stdout_text, stderr_text
        )
        return completed, parsed

    def test_script_executable_and_fast_path_no_compaction(self) -> None:
        self.assertTrue(os.access(SCRIPT_PATH, os.X_OK), "hook script must be executable (+x)")
        self.write_skill(self.workspace / ".agents/skills", "alpha")
        tpath = self.write_transcript(
            [
                make_user_input("/alpha do task", skills=[("alpha", "# Skill Body\nFollow these rules.")]),
                make_planner_response(),
            ]
        )
        _, resp = self.run_hook(self.make_payload(tpath), direct_exec=True)
        self.assertEqual(resp, {})

    def test_minimal_v1_protocol_and_forward_compat(self) -> None:
        skill_path = self.write_skill(
            self.workspace / ".agents/skills",
            "release-guard",
            disable_model_invocation=True,
            description="Coordinate multi-step work.",
            body="# Guard Rules\nDelegate everything.",
        )
        compact = self.write_transcript(
            [make_user_input("truncated"), make_checkpoint()],
            filename="transcript.jsonl",
        )
        self.write_transcript(
            [
                make_user_input(
                    "/release-guard start",
                    skills=[("release-guard", "# Guard Rules\nDelegate everything.")],
                    settings_change=True,
                ),
                make_checkpoint(),
                make_user_input("edit main.py"),
            ],
            filename="transcript_full.jsonl",
        )
        _, resp = self.run_hook(self.make_payload(compact))
        msg = extract_injected_message(resp)
        marker = parse_marker_from_message(msg)
        # Strictly minimal v1 keys: only "offered" with name/path/origin (no cp_line/cp_step/mode/inline)
        self.assertEqual(set(marker.keys()), {"offered"})
        self.assertEqual(
            marker["offered"],
            [{"name": "release-guard", "path": str(skill_path), "origin": "manual"}],
        )
        self.assertIn("origin: manual | manual-only: yes | status: active", msg)
        self.assertIn(f"path: `{skill_path}`", msg)
        self.assertIn("Coordinate multi-step work.", msg)
        # Verify refined AI Native prompt wording
        self.assertNotIn("default to keeping", msg.lower())
        self.assertIn("Check `origin: auto` critically (even when marked `manual-only: yes`)", msg)
        self.assertIn("do NOT call `read_file` on a `SKILL.md` just to peek", msg)
        self.assertIn("skip reloading and proceed directly with the ongoing task", msg)
        self.assertIn(
            "Briefly report your decision to the user in one concise line (in the conversation's language) "
            "stating which skills were kept/reloaded and which were dropped—skip this note only if the "
            "reply must follow a strict machine-readable format (e.g., raw JSON).",
            msg,
        )

        # Forward compatibility: parser accepts unknown extra top-level & item fields
        ext_marker = make_v1_marker_line(
            [{"name": "release-guard", "path": str(skill_path), "origin": "manual", "future_flag": True}],
            extra_top={"future_meta": "ignored"},
        )
        tpath_ext = self.write_transcript(
            [
                make_user_input("/release-guard start", skills=[("release-guard", "# Guard Rules\nDelegate everything.")]),
                make_checkpoint(),
                make_user_input("continue"),
                make_hook_system_message(ext_marker + "\nNotice"),
            ]
        )
        _, resp_ext = self.run_hook(self.make_payload(tpath_ext))
        self.assertEqual(resp_ext, {})

    def test_idempotency_and_malformed_recovery_markers_rejected(self) -> None:
        skill_path = self.write_skill(self.workspace / ".agents/skills", "alpha", body="Alpha body")

        fake_readme_read = (
            "1: " + make_v1_marker_line([{"name": "alpha", "path": str(skill_path), "origin": "manual"}]) + "\n"
            "2: The following system message was injected by a PreInvocation hook:\n"
        )
        tpath = self.write_transcript(
            [
                make_user_input("/alpha go", skills=[("alpha", "Alpha body")]),
                make_checkpoint(),
                make_user_input("read README"),
                make_generic_tool_output(fake_readme_read),
            ]
        )
        _, resp = self.run_hook(self.make_payload(tpath))
        msg = extract_injected_message(resp)
        self.assertIn("`alpha`", msg)

        malformed_cases = [
            # Marker missing required origin field
            make_hook_system_message(
                f'<!-- agy-skill-recovery:v1 {{"cp_line":1,"offered":[{{"name":"alpha","path":{json.dumps(str(skill_path))},"mode":"file"}}]}} -->\nNotice'
            ),
            # Empty offered list
            make_hook_system_message('<!-- agy-skill-recovery:v1 {"offered":[]} -->\nNotice'),
            # Blank name
            make_hook_system_message(
                f'<!-- agy-skill-recovery:v1 {{"offered":[{{"name":"  ","path":{json.dumps(str(skill_path))},"origin":"manual"}}]}} -->\nNotice'
            ),
            # Empty or relative path
            make_hook_system_message(
                '<!-- agy-skill-recovery:v1 {"offered":[{"name":"alpha","path":"","origin":"manual"}]} -->\nNotice'
            ),
            make_hook_system_message(
                '<!-- agy-skill-recovery:v1 {"offered":[{"name":"alpha","path":"relative/SKILL.md","origin":"auto"}]} -->\nNotice'
            ),
            # Invalid origin enum
            make_hook_system_message(
                f'<!-- agy-skill-recovery:v1 {{"offered":[{{"name":"alpha","path":{json.dumps(str(skill_path))},"origin":"retained"}}]}} -->\nNotice'
            ),
            # Missing SDK wrapper
            make_hook_system_message(
                "",
                raw_content=(
                    "The following system message was injected by a PreInvocation hook:\n"
                    + make_v1_marker_line([{"name": "alpha", "path": str(skill_path), "origin": "manual"}])
                    + "\nNotice"
                ),
            ),
            # Marker not on first line
            make_hook_system_message(
                "Some preamble line\n"
                + make_v1_marker_line([{"name": "alpha", "path": str(skill_path), "origin": "manual"}])
            ),
            # Wrong source (SYSTEM instead of SYSTEM_SDK)
            make_hook_system_message(
                make_v1_marker_line([{"name": "alpha", "path": str(skill_path), "origin": "manual"}]) + "\nNotice",
                source="SYSTEM",
            ),
        ]
        for idx, bad_marker in enumerate(malformed_cases):
            with self.subTest(malformed_case=idx):
                tpath_bad = self.write_transcript(
                    [
                        make_user_input("/alpha go", skills=[("alpha", "Alpha body")]),
                        make_checkpoint(),
                        make_user_input("continue"),
                        bad_marker,
                    ]
                )
                _, resp_bad = self.run_hook(self.make_payload(tpath_bad))
                self.assertIn("injectSteps", resp_bad, f"malformed marker #{idx} must not suppress recovery")

        # Genuine marker after CHECKPOINT -> noop
        tpath_done = self.write_transcript(
            [
                make_user_input("/alpha go", skills=[("alpha", "Alpha body")]),
                make_checkpoint(),
                make_user_input("read README"),
                make_hook_system_message(msg),
            ]
        )
        _, resp_done = self.run_hook(self.make_payload(tpath_done))
        self.assertEqual(resp_done, {})

    def test_auto_discovery_upgrade_no_downgrade_and_deleted_skill_skip(self) -> None:
        auto_path = self.write_skill(
            self.workspace / ".agents/skills",
            "ui-taste",
            description="UI taste rules.",
            disable_model_invocation=False,
            body="# UI Taste",
        )
        ref_doc = auto_path.parent / "references" / "notes.md"
        ref_doc.parent.mkdir(parents=True, exist_ok=True)
        ref_doc.write_text("# Reference doc", encoding="utf-8")

        uninstalled_skill = self.workspace / "random_dir" / "SKILL.md"
        uninstalled_skill.parent.mkdir(parents=True, exist_ok=True)
        uninstalled_skill.write_text("---\nname: fake\n---\nNot installed.", encoding="utf-8")

        # 1. Auto discovery via completed read_file (ignores references/*.md and uninstalled SKILL.md)
        tpath_auto = self.write_transcript(
            [
                make_user_input("design the page"),
                make_planner_response(
                    [
                        {"name": "read_file", "args": {"Path": str(auto_path)}},
                        {"name": "read_file", "args": {"Path": str(ref_doc)}},
                        {"name": "read_file", "args": {"Path": str(uninstalled_skill)}},
                    ]
                ),
                make_generic_tool_output("ui body", status="DONE"),
                make_generic_tool_output("ref body", status="DONE"),
                make_generic_tool_output("uninstalled body", status="DONE"),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp_auto = self.run_hook(self.make_payload(tpath_auto))
        msg_auto = extract_injected_message(resp_auto)
        marker_auto = parse_marker_from_message(msg_auto)
        self.assertEqual(
            marker_auto["offered"],
            [{"name": "ui-taste", "path": str(auto_path), "origin": "auto"}],
        )
        # Regular non-builtin non-ambiguous manual-only: no omits path & description in natural language line
        cand_line = next(line for line in msg_auto.splitlines() if line.startswith("- `ui-taste`"))
        self.assertIn("origin: auto | manual-only: no | status: active", cand_line)
        self.assertNotIn("path:", cand_line)
        self.assertNotIn("UI taste rules.", cand_line)

        # PreToolUse also gates auto-only candidates on blind step
        tpath_auto_blind = self.write_transcript(
            [
                make_user_input("design the page"),
                make_planner_response([{"name": "read_file", "args": {"Path": str(auto_path)}}]),
                make_generic_tool_output("ui body", status="DONE"),
                make_checkpoint(),
                make_planner_response([{"name": "edit_file", "args": {"Path": "app.vue"}}]),
            ]
        )
        _, resp_pt_auto = self.run_hook(self.make_pretool_payload(tpath_auto_blind, tool_name="edit_file"))
        self.assertEqual(resp_pt_auto.get("decision"), "deny")

        # 2. Same-epoch manual + read_file does NOT downgrade manual -> auto;
        #    auto followed by manual /skill upgrades auto -> manual.
        manual_path = self.write_skill(self.workspace / ".agents/skills", "strict", body="# Strict")
        tpath_origins = self.write_transcript(
            [
                make_user_input("/strict start", skills=[("strict", "# Strict")]),
                make_planner_response(
                    [
                        {"name": "read_file", "args": {"Path": str(manual_path)}},
                        {"name": "read_file", "args": {"Path": str(auto_path)}},
                    ]
                ),
                make_generic_tool_output("strict", status="DONE"),
                make_generic_tool_output("ui", status="DONE"),
                make_user_input("/ui-taste enforce", skills=[("ui-taste", "# UI Taste")]),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp_origins = self.run_hook(self.make_payload(tpath_origins))
        marker_origins = parse_marker_from_message(extract_injected_message(resp_origins))
        by_name = {item["name"]: item for item in marker_origins["offered"]}
        self.assertEqual(by_name["strict"]["origin"], "manual")
        self.assertEqual(by_name["ui-taste"]["origin"], "manual")

        # 3. Deleted/uninstalled skill on disk -> silently skipped (no inline fallback; PreToolUse allows)
        tpath_deleted = self.write_transcript(
            [
                make_user_input("/vanished go", skills=[("vanished", "# Gone body")]),
                make_checkpoint(),
                make_planner_response([{"name": "edit_file", "args": {"Path": "a.py"}}]),
            ]
        )
        _, resp_del_inv = self.run_hook(self.make_payload(tpath_deleted))
        self.assertEqual(resp_del_inv, {})
        _, resp_del_pt = self.run_hook(self.make_pretool_payload(tpath_deleted, tool_name="edit_file"))
        self.assertEqual(resp_del_pt, {"decision": "allow"})

    def test_path_and_description_visibility_for_manual_only_builtin_and_duplicate_names(self) -> None:
        regular_path = self.write_skill(
            self.workspace / ".agents/skills",
            "regular-auto",
            description="Regular desc omitted",
            disable_model_invocation=False,
            body="Regular body",
        )
        manual_only_path = self.write_skill(
            self.workspace / ".agents/skills",
            "locked-mode",
            description="Manual-only desc shown",
            disable_model_invocation=True,
            body="Locked body",
        )
        builtin_path = self.write_skill(
            self.fake_home / ".gemini/antigravity-cli/builtin/skills",
            "agy-guide",
            description="Builtin desc shown",
            disable_model_invocation=False,
            body="Builtin body",
        )
        # Duplicate name across workspace + global (both manual-only: no) -> needs path disambiguation
        ws_dup = self.write_skill(
            self.workspace / ".agents/skills",
            "shared-tool",
            description="WS dup desc",
            disable_model_invocation=False,
            body="# WS Body",
        )
        global_dup = self.write_skill(
            self.fake_home / ".gemini/config/skills",
            "shared-tool",
            description="Global dup desc",
            disable_model_invocation=False,
            body="# Global Body",
        )

        tpath = self.write_transcript(
            [
                make_user_input(
                    "/locked-mode /shared-tool start",
                    skills=[
                        ("locked-mode", "Locked body"),
                        ("shared-tool", "# Global Body\n"),  # matches global_dup by body!
                    ],
                ),
                make_planner_response(
                    [
                        {"name": "read_file", "args": {"Path": str(regular_path)}},
                        {"name": "read_file", "args": {"Path": str(builtin_path)}},
                    ]
                ),
                make_generic_tool_output("reg", status="DONE"),
                make_generic_tool_output("builtin", status="DONE"),
                make_checkpoint(),
                make_user_input("go"),
            ]
        )
        _, resp = self.run_hook(self.make_payload(tpath))
        msg = extract_injected_message(resp)
        marker = parse_marker_from_message(msg)
        offered_by_name = {item["name"]: item for item in marker["offered"]}
        self.assertEqual(offered_by_name["shared-tool"]["path"], str(global_dup))
        self.assertNotEqual(offered_by_name["shared-tool"]["path"], str(ws_dup))

        lines_by_name = {
            line.split("`")[1]: line
            for line in msg.splitlines()
            if line.startswith("- `")
        }
        # Regular non-builtin non-ambiguous manual-only: no -> omits path & desc
        self.assertNotIn("path:", lines_by_name["regular-auto"])
        self.assertNotIn("Regular desc omitted", lines_by_name["regular-auto"])
        # manual-only: yes -> shows path & desc
        self.assertIn(f"path: `{manual_only_path}`", lines_by_name["locked-mode"])
        self.assertIn("Manual-only desc shown", lines_by_name["locked-mode"])
        # Built-in manual-only: no -> shows path & desc
        self.assertIn(f"path: `{builtin_path}`", lines_by_name["agy-guide"])
        self.assertIn("Builtin desc shown", lines_by_name["agy-guide"])
        # Ambiguous duplicate name manual-only: no -> shows path for disambiguation, omits desc
        self.assertIn(f"path: `{global_dup}`", lines_by_name["shared-tool"])
        self.assertNotIn("Global dup desc", lines_by_name["shared-tool"])

        # Fallback to discovery priority (workspace first) when duplicate body was edited
        tpath_edited = self.write_transcript(
            [
                make_user_input("/shared-tool", skills=[("shared-tool", "# Drifted Old Body")]),
                make_checkpoint(),
                make_user_input("go"),
            ]
        )
        _, resp_edited = self.run_hook(self.make_payload(tpath_edited))
        marker_edited = parse_marker_from_message(extract_injected_message(resp_edited))
        self.assertEqual(marker_edited["offered"][0]["path"], str(ws_dup))

    def test_generic_strict_index_pairing_mixed_status_truncation_and_rewind(self) -> None:
        s_a = self.write_skill(self.workspace / ".agents/skills", "skill-a", body="A")
        s_b = self.write_skill(self.workspace / ".agents/skills", "skill-b", body="B")
        s_c = self.write_skill(self.workspace / ".agents/skills", "skill-c", body="C")
        s_d = self.write_skill(self.workspace / ".agents/skills", "skill-d", body="D")

        # 1. Mixed concurrent batch: [edit_file, read(A), read(B), read(C)] paired 1-to-1 with
        #    [DONE, DONE, ERROR, RUNNING] -> ONLY skill-a is discovered as auto!
        tpath_mixed = self.write_transcript(
            [
                make_user_input("inspect"),
                make_planner_response(
                    [
                        {"name": "edit_file", "args": {"Path": "main.py"}},
                        {"name": "read_file", "args": {"Path": str(s_a)}},
                        {"name": "read_file", "args": {"Path": str(s_b)}},
                        {"name": "read_file", "args": {"Path": str(s_c)}},
                    ]
                ),
                make_generic_tool_output("edited", status="DONE"),
                make_generic_tool_output("body a", status="DONE"),
                make_generic_tool_output("file error", status="ERROR"),
                make_generic_tool_output("still running", status="RUNNING"),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp_mixed = self.run_hook(self.make_payload(tpath_mixed))
        marker_mixed = parse_marker_from_message(extract_injected_message(resp_mixed))
        self.assertEqual([x["name"] for x in marker_mixed["offered"]], ["skill-a"])

        # 2. Truncated GENERIC sequence: non-GENERIC record stops remaining slot pairing immediately!
        tpath_trunc = self.write_transcript(
            [
                make_user_input("inspect"),
                make_planner_response(
                    [
                        {"name": "read_file", "args": {"Path": str(s_a)}},
                        {"name": "read_file", "args": {"Path": str(s_b)}},
                        {"name": "read_file", "args": {"Path": str(s_c)}},
                    ]
                ),
                make_generic_tool_output("body a", status="DONE"),
                make_user_input("cancelled mid-batch"),
                make_generic_tool_output("stray generic", status="DONE"),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp_trunc = self.run_hook(self.make_payload(tpath_trunc))
        marker_trunc = parse_marker_from_message(extract_injected_message(resp_trunc))
        self.assertEqual([x["name"] for x in marker_trunc["offered"]], ["skill-a"])

        # 3. Decision window requires GENERIC status == "DONE" for both retention and new auto addition
        marker1 = make_v1_marker_line(
            [
                {"name": "skill-a", "path": str(s_a), "origin": "manual"},
                {"name": "skill-b", "path": str(s_b), "origin": "manual"},
            ]
        )
        tpath_win_err = self.write_transcript(
            [
                make_user_input("/skill-a /skill-b", skills=[("skill-a", "A"), ("skill-b", "B")]),
                make_checkpoint(),
                make_user_input("turn 1"),
                make_hook_system_message(marker1 + "\nNotice"),
                make_planner_response(
                    [
                        {"name": "read_file", "args": {"Path": str(s_a)}},
                        {"name": "read_file", "args": {"Path": str(s_b)}},
                        {"name": "read_file", "args": {"Path": str(s_c)}},
                        {"name": "read_file", "args": {"Path": str(s_d)}},
                    ]
                ),
                make_generic_tool_output("a ok", status="DONE"),
                make_generic_tool_output("b denied", status="ERROR"),
                make_generic_tool_output("c ok", status="DONE"),
                make_generic_tool_output("d error", status="ERROR"),
                make_checkpoint(),
                make_user_input("turn 2"),
            ]
        )
        _, resp_win = self.run_hook(self.make_payload(tpath_win_err))
        marker_win = parse_marker_from_message(extract_injected_message(resp_win))
        self.assertEqual(
            marker_win["offered"],
            [
                {"name": "skill-a", "path": str(s_a), "origin": "manual"},
                {"name": "skill-c", "path": str(s_c), "origin": "auto"},
            ],
        )

        # 4. post_cp deduplication: unpaired or ERROR read_file must NOT count as loaded; DONE must deduplicate
        tpath_post_unpaired = self.write_transcript(
            [
                make_user_input("/skill-a", skills=[("skill-a", "A")]),
                make_checkpoint(),
                make_planner_response([{"name": "read_file", "args": {"Path": str(s_a)}}]),
            ]
        )
        # During PreToolUse (no GENERIC yet), must still DENY
        _, resp_pt_unpaired = self.run_hook(
            self.make_pretool_payload(tpath_post_unpaired, tool_name="read_file", tool_args={"Path": str(s_a)})
        )
        self.assertEqual(resp_pt_unpaired.get("decision"), "deny")

        # After PreToolUse denied -> GENERIC(ERROR) -> PreInvocation MUST still inject!
        tpath_post_err = self.write_transcript(
            [
                make_user_input("/skill-a", skills=[("skill-a", "A")]),
                make_checkpoint(),
                make_planner_response([{"name": "read_file", "args": {"Path": str(s_a)}}]),
                make_generic_tool_output("tool call denied by pre-tool hook", status="ERROR"),
            ]
        )
        _, resp_inv_err = self.run_hook(self.make_payload(tpath_post_err))
        self.assertIn("injectSteps", resp_inv_err)

        # When post_cp read_file actually completed (GENERIC DONE) -> deduplicated!
        tpath_post_done = self.write_transcript(
            [
                make_user_input("/skill-a", skills=[("skill-a", "A")]),
                make_checkpoint(),
                make_planner_response([{"name": "read_file", "args": {"Path": str(s_a)}}]),
                make_generic_tool_output("A", status="DONE"),
            ]
        )
        _, resp_inv_done = self.run_hook(self.make_payload(tpath_post_done))
        self.assertEqual(resp_inv_done, {})

        # 5. Rewind exposed ONLY by a GENERIC record's step_index pops abandoned CHECKPOINT
        tpath_gen_rewind = self.write_transcript(
            [
                make_user_input("/skill-a", skills=[("skill-a", "A")], step_index=0),
                make_planner_response([{"name": "read_file", "args": {"Path": "f.txt"}}], step_index=1),
                make_generic_tool_output("old result", status="DONE", step_index=2),
                make_checkpoint(step_index=3),
                make_user_input("after abandoned cp", step_index=4),
                # Rewind to step 2 exposed only by a GENERIC record
                make_generic_tool_output("rewound result", status="DONE", step_index=2),
            ]
        )
        _, resp_gen_rw = self.run_hook(self.make_payload(tpath_gen_rewind))
        self.assertEqual(resp_gen_rw, {})

    def test_interrupt_resilient_decision_window_and_multi_compaction(self) -> None:
        keep_path = self.write_skill(
            self.workspace / ".agents/skills",
            "skill-a",
            disable_model_invocation=True,
            body="Body A",
        )
        drop_path = self.write_skill(
            self.workspace / ".agents/skills",
            "skill-b",
            disable_model_invocation=False,
            body="Body B",
        )

        records_cp1 = [
            make_user_input(
                "/skill-a /skill-b start",
                skills=[("skill-a", "Body A"), ("skill-b", "Body B")],
            ),
            make_checkpoint(step_index=2),
            make_user_input("continue"),
        ]
        tpath = self.write_transcript(records_cp1)
        _, resp1 = self.run_hook(self.make_payload(tpath))
        msg1 = extract_injected_message(resp1)
        marker1 = parse_marker_from_message(msg1)
        self.assertEqual([x["name"] for x in marker1["offered"]], ["skill-a", "skill-b"])

        # Case A: Marker injected, NO PLANNER_RESPONSE before 2nd checkpoint -> passthrough
        tpath_pt = self.write_transcript(
            list(records_cp1)
            + [
                make_hook_system_message(msg1),
                make_checkpoint(step_index=6),
                make_user_input("continue again"),
            ]
        )
        _, resp_pt = self.run_hook(self.make_payload(tpath_pt))
        self.assertEqual(
            [x["name"] for x in parse_marker_from_message(extract_injected_message(resp_pt))["offered"]],
            ["skill-a", "skill-b"],
        )

        # Case B: Interrupt `M -> USER_INPUT_2 -> PLANNER_RESPONSE_2(read_file skill-a + DONE) -> CP2`:
        # Window extends across USER_INPUT_2 until PLANNER_RESPONSE_2's turn finishes ->
        # skill-a is retained with origin: "manual" (NOT dropped and NOT downgraded to "auto"),
        # while unread skill-b is dropped!
        tpath_interrupt = self.write_transcript(
            list(records_cp1)
            + [
                make_hook_system_message(msg1),
                make_user_input("interrupt while model was thinking"),
                make_planner_response([{"name": "read_file", "args": {"Path": str(keep_path)}}]),
                make_generic_tool_output("Body A", status="DONE"),
                make_checkpoint(step_index=14),
                make_user_input("after second compaction"),
            ]
        )
        _, resp_int = self.run_hook(self.make_payload(tpath_interrupt))
        msg_int = extract_injected_message(resp_int)
        marker_int = parse_marker_from_message(msg_int)
        self.assertEqual(
            marker_int["offered"],
            [{"name": "skill-a", "path": str(keep_path), "origin": "manual"}],
        )
        self.assertIn("origin: manual | manual-only: yes | status: retained", msg_int)
        self.assertNotIn("skill-b", msg_int)

        # Case C: `M -> USER_INPUT_2 -> CHECKPOINT` with NO PLANNER_RESPONSE -> passthrough
        tpath_int_nr = self.write_transcript(
            list(records_cp1)
            + [
                make_hook_system_message(msg1),
                make_user_input("interrupt then immediate compact"),
                make_checkpoint(step_index=14),
                make_user_input("after second compaction"),
            ]
        )
        _, resp_int_nr = self.run_hook(self.make_payload(tpath_int_nr))
        self.assertEqual(
            [x["name"] for x in parse_marker_from_message(extract_injected_message(resp_int_nr))["offered"]],
            ["skill-a", "skill-b"],
        )

        # Case D: Dropped skill-b read in a LATER turn (after window closed by USER_INPUT)
        # re-enters as origin: "auto" (status: active), NOT manual!
        tpath_later_read = self.write_transcript(
            list(records_cp1)
            + [
                make_hook_system_message(msg1),
                make_planner_response([{"name": "read_file", "args": {"Path": str(keep_path)}}]),
                make_generic_tool_output("Body A", status="DONE"),
                make_user_input("now inspect skill-b to edit it"),
                make_planner_response([{"name": "read_file", "args": {"Path": str(drop_path)}}]),
                make_generic_tool_output("Body B", status="DONE"),
                make_checkpoint(step_index=20),
                make_user_input("after cp2"),
            ]
        )
        _, resp_later = self.run_hook(self.make_payload(tpath_later_read))
        msg_later = extract_injected_message(resp_later)
        marker_later = parse_marker_from_message(msg_later)
        self.assertEqual(
            marker_later["offered"],
            [
                {"name": "skill-a", "path": str(keep_path), "origin": "manual"},
                {"name": "skill-b", "path": str(drop_path), "origin": "auto"},
            ],
        )
        self.assertIn("`skill-a` | origin: manual | manual-only: yes | status: retained", msg_later)
        self.assertIn("`skill-b` | origin: auto | manual-only: no | status: active", msg_later)

    def test_ascii_locale_chinese_stdin_and_corrupt_pretool_fail_open(self) -> None:
        self.write_skill(
            self.workspace / ".agents/skills",
            "cn-skill",
            description="中文规范描述 — 严格遵循约束",
            disable_model_invocation=True,
            body="# 中文规则\n务必保持整洁。",
        )
        tpath = self.write_transcript(
            [
                make_user_input("/cn-skill 启动", skills=[("cn-skill", "# 中文规则\n务必保持整洁。")]),
                make_checkpoint(),
                make_user_input("继续处理中文任务"),
            ]
        )
        ascii_env = {"LC_ALL": "C", "LANG": "C", "PYTHONIOENCODING": "ascii"}

        # 1. PreInvocation with Chinese stdin + Chinese skill metadata -> ASCII JSON stdout
        proc, resp = self.run_hook(
            self.make_payload(tpath, last_user_input="请继续完成中文任务"),
            extra_env=ascii_env,
        )
        proc.stdout.encode("ascii")
        self.assertEqual(len(proc.stdout.strip().splitlines()), 1)
        msg = extract_injected_message(resp)
        self.assertIn("中文规范描述 — 严格遵循约束", msg)

        # 2. PreToolUse with Chinese lastUserInput & Chinese toolCall.args under LC_ALL=C PYTHONIOENCODING=ascii
        #    Must NOT fail with UnicodeDecodeError -> {} (which hard-denies all tools)!
        tpath_no_cp = self.write_transcript([make_user_input("普通中文对话")])
        proc_pt, resp_pt = self.run_hook(
            self.make_pretool_payload(
                tpath_no_cp,
                tool_name="edit_file",
                tool_args={"Path": "中文文件.md", "Replacement": "你好世界"},
                last_user_input="修改中文文件",
            ),
            extra_env=ascii_env,
        )
        proc_pt.stdout.encode("ascii")
        self.assertEqual(resp_pt, {"decision": "allow"})

        # 3. Malformed / truncated / invalid-UTF-8 bytes containing "PreToolUse" or "toolCall"
        #    MUST still fail-open with {"decision": "allow"}!
        for raw_bad in (
            b'{"hookEventName":"PreToolUse","lastUserInput":"\xff\xfe\xe4\xb8\xad',
            b'{"toolCall":{"name":"read_file"},"broken": \x80\x81',
        ):
            with self.subTest(raw_bad=raw_bad):
                _, resp_bad = self.run_hook(raw_bad, extra_env=ascii_env)
                self.assertEqual(resp_bad, {"decision": "allow"})

        # 4. Malformed non-PreToolUse bytes return {}
        _, resp_bad_inv = self.run_hook(b'{"hookEventName":"PreInvocation","broken":\xff', extra_env=ascii_env)
        self.assertEqual(resp_bad_inv, {})

    def test_fast_path_planner_count_short_circuit_and_prescreen_needles(self) -> None:
        # 1. Prose mention of SKILL.md without trailing quote -> prescreen returns False
        tpath_prose = self.write_transcript(
            [
                make_user_input("Please check the SKILL.md format in docs."),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        self.assertFalse(HOOK_MOD.fast_path_should_scan(tpath_prose, is_pre_tool_use=False))

        # 2. JSON path ending with SKILL.md" -> prescreen returns True when planner_count allows
        skill_path = self.write_skill(self.workspace / ".agents/skills", "auto-one", body="Auto body")
        tpath_hit = self.write_transcript(
            [
                make_user_input("work"),
                make_planner_response([{"name": "read_file", "args": {"Path": str(skill_path)}}]),
                make_generic_tool_output("Auto body", status="DONE"),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        # planner_count == 0: PreInvocation -> True; PreToolUse -> False (short-circuited!)
        self.assertTrue(HOOK_MOD.fast_path_should_scan(tpath_hit, is_pre_tool_use=False))
        self.assertFalse(HOOK_MOD.fast_path_should_scan(tpath_hit, is_pre_tool_use=True))

        # 3. Zero-candidate post-compaction session after 2+ PLANNER_RESPONSEs (no marker written):
        #    BOTH PreToolUse and PreInvocation short-circuit in Fast-Path without full scan!
        tpath_multi_planner = self.write_transcript(
            [
                make_user_input("work"),
                make_planner_response([{"name": "read_file", "args": {"Path": "/nonexistent/SKILL.md"}}]),
                make_generic_tool_output("err", status="ERROR"),
                make_checkpoint(),
                make_planner_response([{"name": "edit_file", "args": {"Path": "a.py"}}]),
                make_generic_tool_output("ok", status="DONE"),
                make_planner_response([{"name": "edit_file", "args": {"Path": "b.py"}}]),
                make_generic_tool_output("ok", status="DONE"),
            ]
        )
        self.assertFalse(HOOK_MOD.fast_path_should_scan(tpath_multi_planner, is_pre_tool_use=True))
        self.assertFalse(HOOK_MOD.fast_path_should_scan(tpath_multi_planner, is_pre_tool_use=False))

        # 4. Rewind in tail bypasses planner_count shortcut so full scan recovers active branch!
        tpath_rw_tail = self.write_transcript(
            [
                make_user_input("/auto-one", skills=[("auto-one", "Auto body")], step_index=0),
                make_checkpoint(step_index=1),
                make_planner_response([], step_index=2),
                make_planner_response([], step_index=3),
                make_user_input("rewound back before planners", step_index=2),
            ]
        )
        self.assertTrue(HOOK_MOD.fast_path_should_scan(tpath_rw_tail, is_pre_tool_use=False))
        _, resp_rw = self.run_hook(self.make_payload(tpath_rw_tail))
        self.assertIn("injectSteps", resp_rw)

    def test_context_usage_reporting_and_auto_compact_override(self) -> None:
        self.write_skill(self.workspace / ".agents/skills", "alpha", body="Alpha body")

        # 1. Auto-compact blind step with output_tokens + trailing GENERIC -> approximate (~)
        trailing_text = "tool call denied by pre-tool hook: retry"
        tpath_auto_approx = self.write_transcript(
            [
                make_user_input("/alpha go", skills=[("alpha", "Alpha body")]),
                make_checkpoint(),
                make_planner_response(
                    [{"name": "edit_file", "args": {"Path": "a.py"}}],
                    input_tokens=15000,
                    cache_read_tokens=500,
                    output_tokens=200,
                ),
                make_generic_tool_output(trailing_text, status="ERROR"),
            ]
        )
        expected_approx = 15000 + 500 + 200 + HOOK_MOD.estimate_tokens(trailing_text)
        _, resp_a = self.run_hook(
            self.make_payload(tpath_auto_approx),
            extra_env={"AGY_CLI_AUTO_COMPACT_OVERRIDE": "35000"},
        )
        msg_a = extract_injected_message(resp_a)
        self.assertIn(
            f"Context after compaction: ~{expected_approx / 1000.0:.1f}k / 35.0k tokens (auto-compact threshold)",
            msg_a,
        )

        # 2. Blind step with output_tokens == 0 and no trailing steps -> exact (no ~)
        tpath_exact = self.write_transcript(
            [
                make_user_input("/alpha go", skills=[("alpha", "Alpha body")]),
                make_checkpoint(),
                make_planner_response(input_tokens=12000, cache_read_tokens=3500, output_tokens=0),
            ],
            filename="exact.jsonl",
        )
        _, resp_ex = self.run_hook(self.make_payload(tpath_exact))
        msg_ex = extract_injected_message(resp_ex)
        self.assertIn("Context after compaction: 15.5k tokens", msg_ex)
        self.assertNotIn("~15.5k", msg_ex)
        self.assertNotIn("auto-compact threshold", msg_ex)

        # 3. Text-only blind step followed by long USER_INPUT -> adds output_tokens + USER_INPUT est_tokens
        u_long = make_user_input("x" * 30000)  # ~10,000+ est tokens
        tpath_text_blind = self.write_transcript(
            [
                make_user_input("/alpha go", skills=[("alpha", "Alpha body")]),
                make_checkpoint(),
                make_planner_response(input_tokens=15500, cache_read_tokens=0, output_tokens=2500),
                u_long,
            ]
        )
        expected_tb = 15500 + 2500 + HOOK_MOD.estimate_tokens(u_long["content"])
        _, resp_tb = self.run_hook(self.make_payload(tpath_text_blind))
        msg_tb = extract_injected_message(resp_tb)
        self.assertIn(f"Context after compaction: ~{expected_tb / 1000.0:.1f}k tokens", msg_tb)

        # 4. Bare /compact path (no post_cp PLANNER_RESPONSE):
        #    baseline = first_planner(in+cache) - sum(est before first_planner)
        #    estimated_used = baseline + est(latest_cp) + sum(est in post_cp)
        u1 = make_user_input("/alpha go", skills=[("alpha", "Alpha body")])
        cp = make_checkpoint(summary="S" * 3000)  # ~1000 est tokens
        u2 = make_user_input("U" * 1500)  # ~500+ est tokens
        tpath_bare = self.write_transcript(
            [
                u1,
                make_planner_response(input_tokens=15000, cache_read_tokens=0, output_tokens=100),
                cp,
                u2,
            ]
        )
        baseline = max(0, 15000 - HOOK_MOD.estimate_tokens(u1["content"]))
        expected_bare = baseline + HOOK_MOD.estimate_tokens(cp["content"]) + HOOK_MOD.estimate_tokens(u2["content"])
        _, resp_bare = self.run_hook(self.make_payload(tpath_bare))
        msg_bare = extract_injected_message(resp_bare)
        self.assertIn(f"Context after compaction: ~{expected_bare / 1000.0:.1f}k tokens", msg_bare)

        # 5. Invalid AGY_CLI_AUTO_COMPACT_OVERRIDE values are ignored (never guess default)
        for bad_override in ("", "0", "-35000", "35k", "35000.5", "٣٥٠٠٠"):
            with self.subTest(bad_override=bad_override):
                _, resp_ov = self.run_hook(
                    self.make_payload(tpath_exact),
                    extra_env={"AGY_CLI_AUTO_COMPACT_OVERRIDE": bad_override},
                )
                msg_ov = extract_injected_message(resp_ov)
                self.assertIn("Context after compaction: 15.5k tokens", msg_ov)
                self.assertNotIn("auto-compact threshold", msg_ov)

        # 6. No valid PLANNER_RESPONSE usage on active branch -> omit Context line completely
        tpath_no_usage = self.write_transcript(
            [
                make_user_input("/alpha go", skills=[("alpha", "Alpha body")]),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp_nu = self.run_hook(
            self.make_payload(tpath_no_usage),
            extra_env={"AGY_CLI_AUTO_COMPACT_OVERRIDE": "35000"},
        )
        msg_nu = extract_injected_message(resp_nu)
        self.assertNotIn("Context after compaction:", msg_nu)

    def test_plugin_config_json_override_and_post_cp_same_name_dedup(self) -> None:
        # Plugin A ships disabled in plugin.json, but enabled via config.json -> MUST be discovered
        plug_a = self.workspace / ".agents/plugins/plug-a"
        skill_a = self.write_skill(plug_a / "skills", "from-plug-a", body="Plug A body")
        (plug_a / "plugin.json").write_text(json.dumps({"disabled": True}), encoding="utf-8")

        # Plugin B ships enabled in plugin.json, but disabled via config.json -> MUST be skipped
        plug_b = self.workspace / ".agents/plugins/plug-b"
        self.write_skill(plug_b / "skills", "from-plug-b", body="Plug B body")
        (plug_b / "plugin.json").write_text(json.dumps({"disabled": False}), encoding="utf-8")

        # Plugin C has no config.json entry, disabled in plugin.json -> skipped by fallback
        plug_c = self.fake_home / ".gemini/config/plugins/plug-c"
        self.write_skill(plug_c / "skills", "from-plug-c", body="Plug C body")
        (plug_c / "plugin.json").write_text(json.dumps({"disabled": True}), encoding="utf-8")

        cfg_path = self.fake_home / ".gemini/config/config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps(
                {
                    "plugins": {
                        "plug-a": {"enabled": True},
                        "plug-b": {"enabled": False},
                    }
                }
            ),
            encoding="utf-8",
        )

        tpath_plug = self.write_transcript(
            [
                make_user_input(
                    "load plugins",
                    skills=[
                        ("from-plug-a", "Plug A body"),
                        ("from-plug-b", "Plug B body"),
                        ("from-plug-c", "Plug C body"),
                    ],
                ),
                make_checkpoint(),
                make_user_input("go"),
            ]
        )
        _, resp_plug = self.run_hook(self.make_payload(tpath_plug))
        marker_plug = parse_marker_from_message(extract_injected_message(resp_plug))
        self.assertEqual(
            marker_plug["offered"],
            [{"name": "from-plug-a", "path": str(skill_a), "origin": "manual"}],
        )

        # post_cp same-name /skill deduplication across different realpaths (global -> project override)
        global_same = self.write_skill(
            self.fake_home / ".gemini/config/skills",
            "shared-rule",
            body="# Old Global Body",
        )
        project_same = self.write_skill(
            self.workspace / ".agents/skills",
            "shared-rule",
            body="# New Project Body",
        )
        same_records_cp1 = [
            make_user_input("/shared-rule", skills=[("shared-rule", "# Old Global Body")]),
            make_planner_response([{"name": "read_file", "args": {"Path": str(global_same)}}]),
            make_generic_tool_output("# Old Global Body", status="DONE"),
            make_checkpoint(),
            make_user_input("/shared-rule continue", skills=[("shared-rule", "# New Project Body")]),
        ]
        tpath_same = self.write_transcript(same_records_cp1)
        _, resp_same = self.run_hook(self.make_payload(tpath_same))
        self.assertEqual(resp_same, {})

        # Extend to a second compaction: old global version MUST NOT resurrect alongside project override
        tpath_same_cp2 = self.write_transcript(
            same_records_cp1
            + [
                make_checkpoint(),
                make_user_input("after second compaction"),
            ],
            filename="same_name_cp2.jsonl",
        )
        _, resp_same_cp2 = self.run_hook(self.make_payload(tpath_same_cp2))
        msg_same_cp2 = extract_injected_message(resp_same_cp2)
        marker_same_cp2 = parse_marker_from_message(msg_same_cp2)
        self.assertEqual(
            marker_same_cp2["offered"],
            [{"name": "shared-rule", "path": str(project_same), "origin": "manual"}],
        )
        self.assertNotIn(str(global_same), msg_same_cp2)

    def test_quoted_transcript_metadata_in_user_body_is_isolated(self) -> None:
        real_path = self.write_skill(self.workspace / ".agents/skills", "real-skill", body="Real rules.")
        self.write_skill(self.workspace / ".agents/skills", "pasted-skill", body="Pasted rules.")

        pasted_full_user_input = (
            "Please inspect this old transcript snippet:\n"
            "<USER_REQUEST>\n"
            "/pasted-skill run\n"
            "</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\n"
            f"{make_skill_expansion('pasted-skill', 'Pasted rules.')}\n"
            "</ADDITIONAL_METADATA>"
        )
        pasted_bare_meta = (
            "Also look at this block:\n"
            "<ADDITIONAL_METADATA>\n"
            f"{make_skill_expansion('ghost-skill', 'Ghost rules.')}\n"
            "</ADDITIONAL_METADATA>"
        )

        tpath_quote_only = self.write_transcript(
            [
                make_user_input(pasted_full_user_input),
                make_user_input(pasted_bare_meta),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp_none = self.run_hook(self.make_payload(tpath_quote_only))
        self.assertEqual(resp_none, {})

        tpath_mixed = self.write_transcript(
            [
                make_user_input(
                    f"/real-skill\n{pasted_full_user_input}\n{pasted_bare_meta}",
                    skills=[("real-skill", "Real rules.")],
                    settings_change=True,
                ),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp_mixed = self.run_hook(self.make_payload(tpath_mixed))
        msg_mixed = extract_injected_message(resp_mixed)
        marker_mixed = parse_marker_from_message(msg_mixed)
        self.assertEqual(
            marker_mixed["offered"],
            [{"name": "real-skill", "path": str(real_path), "origin": "manual"}],
        )
        self.assertNotIn("pasted-skill", msg_mixed)
        self.assertNotIn("ghost-skill", msg_mixed)

        # Two-skill turn where first skill body mentions literal </USER_REQUEST>\n<ADDITIONAL_METADATA>
        meta_doc_body = (
            "# Transcript Parser Skill\n"
            "Inspect <ADDITIONAL_METADATA> and </ADDITIONAL_METADATA> tags.\n"
            "<USER_REQUEST>\n"
            "example request\n"
            "</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\n"
            "example metadata snippet\n"
            "</ADDITIONAL_METADATA>\n"
        )
        second_body = "# Second Skill\nNormal instructions."
        first_path = self.write_skill(self.workspace / ".agents/skills", "meta-doc-skill", body=meta_doc_body)
        second_path = self.write_skill(self.workspace / ".agents/skills", "second-skill", body=second_body)
        tpath_dual = self.write_transcript(
            [
                make_user_input(
                    "/meta-doc-skill /second-skill run both",
                    skills=[("meta-doc-skill", meta_doc_body), ("second-skill", second_body)],
                    settings_change=True,
                ),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp_dual = self.run_hook(self.make_payload(tpath_dual))
        marker_dual = parse_marker_from_message(extract_injected_message(resp_dual))
        self.assertEqual(
            marker_dual["offered"],
            [
                {"name": "meta-doc-skill", "path": str(first_path), "origin": "manual"},
                {"name": "second-skill", "path": str(second_path), "origin": "manual"},
            ],
        )

    def test_bare_compact_and_compact_with_message_invocation_behavior(self) -> None:
        self.write_skill(self.workspace / ".agents/skills", "alpha", body="Alpha rules.")
        tpath = self.write_transcript(
            [
                make_user_input("/alpha run", skills=[("alpha", "Alpha rules.")]),
                make_checkpoint(),
            ]
        )
        for user_in, inv in (
            ("/compact", 0),
            ("  /compact focus on tests  ", 0),
            ("/compact focus", ...),
        ):
            _, resp = self.run_hook(self.make_payload(tpath, last_user_input=user_in, invocation_num=inv))
            self.assertEqual(resp, {})

        _, resp2 = self.run_hook(
            self.make_payload(tpath, last_user_input="/compact focus on tests", invocation_num=1)
        )
        self.assertEqual(
            [x["name"] for x in parse_marker_from_message(extract_injected_message(resp2))["offered"]],
            ["alpha"],
        )

        _, resp3 = self.run_hook(
            self.make_payload(tpath, last_user_input="/compact-helper check", invocation_num=0)
        )
        self.assertIn("injectSteps", resp3)

    def test_symlink_realpath_quoted_path_and_partial_read_are_recognized(self) -> None:
        real_store = self.tmpdir / "real-skills"
        real_skill = self.write_skill(real_store, "sym-skill", body="Sym body")
        skills_parent = self.workspace / ".agents/skills"
        skills_parent.mkdir(parents=True, exist_ok=True)
        symlink_dir = skills_parent / "sym-skill"
        symlink_dir.symlink_to(real_skill.parent)
        discovered_path = symlink_dir / "SKILL.md"

        records_cp1 = [
            make_user_input("/sym-skill go", skills=[("sym-skill", "Sym body")]),
            make_checkpoint(step_index=2),
            make_user_input("continue"),
        ]
        tpath = self.write_transcript(records_cp1)
        _, resp1 = self.run_hook(self.make_payload(tpath))
        msg1 = extract_injected_message(resp1)
        marker1 = parse_marker_from_message(msg1)
        self.assertEqual(marker1["offered"][0]["path"], str(discovered_path))

        quoted_real_path = json.dumps(str(real_skill.resolve()))
        records_cp2 = list(records_cp1) + [
            make_hook_system_message(msg1),
            make_planner_response(
                [
                    {
                        "name": "read_file",
                        "args": {"Path": quoted_real_path, "StartLine": 1, "EndLine": 5},
                    }
                ]
            ),
            make_generic_tool_output("partial body", status="DONE"),
            make_checkpoint(step_index=10),
            make_user_input("next"),
        ]
        tpath = self.write_transcript(records_cp2)
        _, resp2 = self.run_hook(self.make_payload(tpath))
        msg2 = extract_injected_message(resp2)
        marker2 = parse_marker_from_message(msg2)
        self.assertEqual(
            marker2["offered"],
            [{"name": "sym-skill", "path": str(discovered_path), "origin": "manual"}],
        )
        self.assertIn("status: retained", msg2)

    def test_discovery_skills_json_filters_and_indented_dashes_in_frontmatter(self) -> None:
        ext_skills = self.workspace / "custom_skills"
        json_skill = self.write_skill(
            ext_skills,
            "json-skill",
            raw_content=(
                "---\n"
                'name: "json-skill"\n'
                "description: >-\n"
                "  Multi-line folded description\n"
                "  for json-skill with details.\n"
                "disable-model-invocation: true # inline comment\n"
                "---\n"
                "JSON skill body.\n"
            ),
        )
        dashed_skill = self.write_skill(
            self.workspace / ".agents/skills",
            "dashed-desc",
            raw_content=(
                "---\n"
                "name: dashed-desc\n"
                "description: |\n"
                "  Line before divider\n"
                "  ---\n"
                "  Line after divider\n"
                "disable-model-invocation: true\n"
                "---\n"
                "# Dashed Body\n"
            ),
        )

        dir_excl = self.workspace / "ext_exclude"
        kept_excl = self.write_skill(dir_excl, "stable-tool", body="Stable")
        self.write_skill(dir_excl, "experimental-v1", body="Exp")

        dir_incl = self.workspace / "ext_include"
        kept_incl = self.write_skill(dir_incl, "team-alpha", body="Alpha")
        self.write_skill(dir_incl, "team-beta", body="Beta")

        dir_empty = self.workspace / "ext_empty"
        self.write_skill(dir_empty, "blocked-skill", body="Blocked")

        (self.workspace / ".agents").mkdir(parents=True, exist_ok=True)
        (self.workspace / ".agents/skills.json").write_text(
            json.dumps(
                {
                    "entries": [
                        {"path": "custom_skills"},
                        {"path": "ext_exclude", "exclude": ["experimental-.*"]},
                        {"path": "ext_include", "include_only": ["team-.*"], "exclude": ["team-beta"]},
                        {"path": "ext_empty", "include_only": []},
                    ]
                }
            ),
            encoding="utf-8",
        )

        tpath = self.write_transcript(
            [
                make_user_input(
                    "load all",
                    skills=[
                        ("json-skill", "JSON skill body.\n"),
                        ("dashed-desc", "# Dashed Body\n"),
                        ("stable-tool", "Stable"),
                        ("experimental-v1", "Exp"),
                        ("team-alpha", "Alpha"),
                        ("team-beta", "Beta"),
                        ("blocked-skill", "Blocked"),
                    ],
                ),
                make_checkpoint(),
                make_user_input("go"),
            ]
        )
        _, resp = self.run_hook(self.make_payload(tpath))
        msg = extract_injected_message(resp)
        marker = parse_marker_from_message(msg)
        by_name = {item["name"]: item for item in marker["offered"]}
        self.assertEqual(set(by_name.keys()), {"json-skill", "dashed-desc", "stable-tool", "team-alpha"})
        self.assertEqual(by_name["json-skill"]["path"], str(json_skill))
        self.assertEqual(by_name["dashed-desc"]["path"], str(dashed_skill))
        self.assertEqual(by_name["stable-tool"]["path"], str(kept_excl))
        self.assertEqual(by_name["team-alpha"]["path"], str(kept_incl))
        self.assertIn("Multi-line folded description for json-skill with details.", msg)
        self.assertIn("Line before divider --- Line after divider", msg)

    def test_checkpoint_status_variants_and_fail_open(self) -> None:
        skill_path = self.write_skill(self.workspace / ".agents/skills", "resilient", body="Body R")

        for invalid_status in (None, "RUNNING"):
            with self.subTest(invalid_status=invalid_status):
                tpath_inv = self.write_transcript(
                    [
                        make_user_input("/resilient start", skills=[("resilient", "Body R")]),
                        make_checkpoint(step_index=2, status=invalid_status, include_status=True),
                        make_user_input("next"),
                    ]
                )
                _, r_inv = self.run_hook(self.make_payload(tpath_inv))
                self.assertEqual(r_inv, {})

        tpath_omitted = self.write_transcript(
            [
                make_user_input("/resilient start", skills=[("resilient", "Body R")]),
                make_checkpoint(step_index=2, include_status=False),
                make_user_input("next"),
            ]
        )
        _, r_omitted = self.run_hook(self.make_payload(tpath_omitted))
        self.assertIn("injectSteps", r_omitted)

        tpath = self.write_transcript(
            [
                "{broken json line",
                make_user_input("/resilient start", skills=[("resilient", "Body R")]),
                make_checkpoint(step_index=3, status="DONE"),
                make_checkpoint(step_index=4, source="MODEL", status="DONE"),
                make_checkpoint(step_index=5, source="SYSTEM", status=None, include_status=True),
                make_checkpoint(step_index=6, source="SYSTEM", status="RUNNING"),
                make_generic_tool_output('literal "type": "CHECKPOINT" in tool output'),
                '{"step_index": 99, "type": "USER_INPUT", "content": "unterminated',
            ],
            spaced_json=True,
        )
        _, resp = self.run_hook(self.make_payload(tpath))
        marker = parse_marker_from_message(extract_injected_message(resp))
        self.assertEqual(
            marker["offered"],
            [{"name": "resilient", "path": str(skill_path), "origin": "manual"}],
        )

        for bad_input in ("", "   ", "{not json", "[]", "42", '"str"'):
            with self.subTest(bad_input=bad_input):
                _, r = self.run_hook(bad_input)
                self.assertEqual(r, {})

        for wrong_event in ("PostInvocation", "Stop", ""):
            with self.subTest(wrong_event=wrong_event):
                _, r = self.run_hook(self.make_payload(tpath, hook_event_name=wrong_event))
                self.assertEqual(r, {})

        _, r_missing = self.run_hook(self.make_payload(self.logs_dir / "does-not-exist.jsonl"))
        self.assertEqual(r_missing, {})

        _, r_pretool_missing = self.run_hook(
            self.make_pretool_payload(self.logs_dir / "does-not-exist.jsonl")
        )
        self.assertEqual(r_pretool_missing, {"decision": "allow"})

    def test_pretool_blind_step_gate_concurrent_batch_and_anti_deadlock(self) -> None:
        self.write_skill(
            self.workspace / ".agents/skills",
            "strict-workflow",
            disable_model_invocation=True,
            body="# Strict Workflow\nNever edit files directly.",
        )

        # 1. No compaction yet -> allow
        tpath_no_cp = self.write_transcript(
            [
                make_user_input(
                    "/strict-workflow start",
                    skills=[("strict-workflow", "# Strict Workflow\nNever edit files directly.")],
                ),
                make_planner_response([{"name": "edit_file", "args": {"Path": "app.py"}}]),
            ]
        )
        _, resp_no_cp = self.run_hook(self.make_pretool_payload(tpath_no_cp, tool_name="edit_file"))
        self.assertEqual(resp_no_cp, {"decision": "allow"})

        # 2. Blind step concurrent batch -> ALL sibling tools denied
        blind_records = [
            make_user_input(
                "/strict-workflow start",
                skills=[("strict-workflow", "# Strict Workflow\nNever edit files directly.")],
            ),
            make_planner_response([{"name": "read_file", "args": {"Path": "big.txt"}}]),
            make_generic_tool_output("big content"),
            make_checkpoint(),
            make_planner_response(
                [
                    {"name": "read_file", "args": {"Path": "app.py"}},
                    {"name": "edit_file", "args": {"Path": "app.py"}},
                ]
            ),
        ]
        tpath_blind = self.write_transcript(blind_records, filename="blind.jsonl")
        for tool_name in ("read_file", "edit_file"):
            with self.subTest(sibling_tool=tool_name):
                _, resp_deny = self.run_hook(self.make_pretool_payload(tpath_blind, tool_name=tool_name))
                self.assertEqual(resp_deny.get("decision"), "deny")
                self.assertIn("previously active skill instructions", resp_deny.get("reason", ""))

        # 3. Anti-deadlock: PLANNER_RESPONSE count >= 2 -> allow
        tpath_second = self.write_transcript(
            list(blind_records)
            + [
                make_generic_tool_output("tool call denied", status="ERROR"),
                make_planner_response([{"name": "edit_file", "args": {"Path": "app.py"}}]),
            ],
            filename="second.jsonl",
        )
        _, resp_ad = self.run_hook(self.make_pretool_payload(tpath_second, tool_name="edit_file"))
        self.assertEqual(resp_ad, {"decision": "allow"})

        # 4. Already recovered -> allow
        _, pre_inv_resp = self.run_hook(self.make_payload(tpath_blind))
        msg = extract_injected_message(pre_inv_resp)
        tpath_recovered = self.write_transcript(
            [
                make_user_input(
                    "/strict-workflow start",
                    skills=[("strict-workflow", "# Strict Workflow\nNever edit files directly.")],
                ),
                make_checkpoint(),
                make_hook_system_message(msg),
                make_planner_response([{"name": "read_file", "args": {"Path": "SKILL.md"}}]),
            ]
        )
        _, resp_rec = self.run_hook(self.make_pretool_payload(tpath_recovered, tool_name="read_file"))
        self.assertEqual(resp_rec, {"decision": "allow"})

    def test_rewind_step_index_monotonic_stack_and_parallel_tools(self) -> None:
        skill_path = self.write_skill(
            self.workspace / ".agents/skills",
            "release-guard",
            disable_model_invocation=True,
            body="# Guard Rules\nDelegate.",
        )

        # Case 1: Rewind across CHECKPOINT
        tpath_rewind_cp = self.write_transcript(
            [
                make_user_input("/release-guard start", skills=[("release-guard", "# Guard Rules\nDelegate.")], step_index=0),
                make_planner_response([], step_index=1),
                make_user_input("/compact", step_index=2),
                make_checkpoint(step_index=3),
                make_user_input("after cp", step_index=4),
                make_planner_response([], step_index=5),
                make_user_input("fresh turn before compaction", step_index=2),
                make_planner_response([{"name": "edit_file", "args": {"Path": "a.py"}}], step_index=3),
            ]
        )
        _, r_inv_cp = self.run_hook(self.make_payload(tpath_rewind_cp))
        self.assertEqual(r_inv_cp, {})
        _, r_pt_cp = self.run_hook(self.make_pretool_payload(tpath_rewind_cp, tool_name="edit_file"))
        self.assertEqual(r_pt_cp, {"decision": "allow"})

        # Case 2: Rewind across recovery marker (non-leading step_index key too)
        _, first_resp = self.run_hook(
            self.make_payload(
                self.write_transcript(
                    [
                        make_user_input("/release-guard start", skills=[("release-guard", "# Guard Rules\nDelegate.")], step_index=0),
                        make_checkpoint(step_index=1),
                        make_user_input("turn A", step_index=2),
                    ]
                )
            )
        )
        marker_msg = extract_injected_message(first_resp)
        rewound_user = {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": "<USER_REQUEST>\nturn B after rewind\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nTime\n</ADDITIONAL_METADATA>",
            "step_index": 2,
        }
        tpath_rewind_marker = self.write_transcript(
            [
                make_user_input("/release-guard start", skills=[("release-guard", "# Guard Rules\nDelegate.")], step_index=0),
                make_checkpoint(step_index=1),
                make_user_input("turn A", step_index=2),
                make_hook_system_message(marker_msg, step_index=3),
                make_planner_response([{"name": "read_file", "args": {"Path": str(skill_path)}}], step_index=4),
                make_generic_tool_output("Delegate.", status="DONE", step_index=5),
                rewound_user,
            ]
        )
        _, r_inv_ghost = self.run_hook(self.make_payload(tpath_rewind_marker))
        self.assertEqual(
            [x["name"] for x in parse_marker_from_message(extract_injected_message(r_inv_ghost))["offered"]],
            ["release-guard"],
        )

        # Case 3: Rewind AFTER an active recovery marker -> no double-inject
        tpath_after_marker = self.write_transcript(
            [
                make_user_input("/release-guard start", skills=[("release-guard", "# Guard Rules\nDelegate.")], step_index=0),
                make_checkpoint(step_index=1),
                make_user_input("turn 1", step_index=2),
                make_hook_system_message(marker_msg, step_index=3),
                make_planner_response([{"name": "read_file", "args": {"Path": str(skill_path)}}], step_index=4),
                make_generic_tool_output("Delegate.", status="DONE", step_index=5),
                make_user_input("turn 2 old", step_index=6),
                make_planner_response([], step_index=7),
                make_user_input("turn 2 revised", step_index=6),
            ]
        )
        _, r_after = self.run_hook(self.make_payload(tpath_after_marker))
        self.assertEqual(r_after, {})

        # Case 4: Rewind across 2nd CHECKPOINT back to unrecovered 1st CHECKPOINT
        tpath_rewind_cp2 = self.write_transcript(
            [
                make_user_input("/release-guard start", skills=[("release-guard", "# Guard Rules\nDelegate.")], step_index=0),
                make_checkpoint(step_index=1),
                make_user_input("turn 1", step_index=2),
                make_checkpoint(step_index=3),
                make_hook_system_message(marker_msg, step_index=4),
                make_planner_response([], step_index=5),
                make_user_input("turn 1 retry", step_index=2),
            ]
        )
        _, r_cp2 = self.run_hook(self.make_payload(tpath_rewind_cp2))
        self.assertEqual(
            [x["name"] for x in parse_marker_from_message(extract_injected_message(r_cp2))["offered"]],
            ["release-guard"],
        )

        # Case 5: Normal parallel tool calls never falsely pop stack
        tpath_parallel = self.write_transcript(
            [
                make_user_input("/release-guard start", skills=[("release-guard", "# Guard Rules\nDelegate.")], step_index=0),
                make_planner_response(
                    [
                        {"name": "read_file", "args": {"Path": "f1.txt"}},
                        {"name": "read_file", "args": {"Path": "f2.txt"}},
                        {"name": "read_file", "args": {"Path": "f3.txt"}},
                    ],
                    step_index=1,
                ),
                make_generic_tool_output("c1", status="DONE", step_index=2),
                make_generic_tool_output("c2", status="DONE", step_index=3),
                make_generic_tool_output("c3", status="DONE", step_index=4),
                make_checkpoint(step_index=5),
                make_user_input("after parallel", step_index=6),
            ]
        )
        _, r_parallel = self.run_hook(self.make_payload(tpath_parallel))
        self.assertEqual(
            [x["name"] for x in parse_marker_from_message(extract_injected_message(r_parallel))["offered"]],
            ["release-guard"],
        )

    def test_fast_path_prescreen_escaped_quotes_auto_only(self) -> None:
        auto_skill = self.write_skill(
            self.workspace / ".agents/skills",
            "auto-escaped",
            disable_model_invocation=True,
            body="# Auto Escaped Skill\nRules.",
        )

        # 1. Pure auto-load with stringified JSON args (no manual /skill anywhere in transcript)
        tpath_str_args = self.write_transcript(
            [
                make_user_input("read the skill directly", step_index=0),
                make_planner_response(
                    [{"name": "read_file", "args": json.dumps({"Path": str(auto_skill)})}],
                    step_index=1,
                ),
                make_generic_tool_output("# Auto Escaped Skill\nRules.", status="DONE", step_index=2),
                make_checkpoint(step_index=3),
                make_user_input("continue", step_index=4),
            ],
            filename="auto_str_args.jsonl",
        )
        self.assertTrue(HOOK_MOD.fast_path_should_scan(tpath_str_args, is_pre_tool_use=False))
        _, resp_str = self.run_hook(self.make_payload(tpath_str_args))
        marker_str = parse_marker_from_message(extract_injected_message(resp_str))
        self.assertEqual(
            marker_str["offered"],
            [{"name": "auto-escaped", "path": str(auto_skill), "origin": "auto"}],
        )

        # 2. Pure auto-load with compact-log extra-quoted Path (no manual /skill anywhere)
        tpath_quoted_path = self.write_transcript(
            [
                make_user_input("inspect rules", step_index=0),
                make_planner_response(
                    [{"name": "read_file", "args": {"Path": json.dumps(str(auto_skill))}}],
                    step_index=1,
                ),
                make_generic_tool_output("# Auto Escaped Skill\nRules.", status="DONE", step_index=2),
                make_checkpoint(step_index=3),
                make_user_input("continue", step_index=4),
            ],
            filename="auto_quoted_path.jsonl",
        )
        self.assertTrue(HOOK_MOD.fast_path_should_scan(tpath_quoted_path, is_pre_tool_use=False))
        _, resp_qp = self.run_hook(self.make_payload(tpath_quoted_path))
        marker_qp = parse_marker_from_message(extract_injected_message(resp_qp))
        self.assertEqual(
            marker_qp["offered"],
            [{"name": "auto-escaped", "path": str(auto_skill), "origin": "auto"}],
        )

        # 3. Plain prose mentioning SKILL.md without trailing quote still short-circuits Fast-Path
        tpath_prose = self.write_transcript(
            [
                make_user_input("Please check how SKILL.md works in prose.", step_index=0),
                make_checkpoint(step_index=1),
                make_user_input("continue", step_index=2),
            ],
            filename="prose_only.jsonl",
        )
        self.assertFalse(HOOK_MOD.fast_path_should_scan(tpath_prose, is_pre_tool_use=False))
        _, resp_prose = self.run_hook(self.make_payload(tpath_prose))
        self.assertEqual(resp_prose, {})

    def test_rewind_pop_not_blocked_by_missing_step_index_record(self) -> None:
        self.write_skill(
            self.workspace / ".agents/skills",
            "release-guard",
            disable_model_invocation=True,
            body="# Guard Rules\nDelegate.",
        )

        # CHECKPOINT(5) -> OTHER(no step_index) -> GENERIC(4):
        # The indexless record MUST NOT shield CHECKPOINT(5) from being popped on rewind to step 4.
        other_no_index = {"type": "OTHER", "source": "SYSTEM", "content": "status ping"}
        tpath_rewind = self.write_transcript(
            [
                make_user_input("/release-guard start", skills=[("release-guard", "# Guard Rules\nDelegate.")], step_index=0),
                make_planner_response([], step_index=1),
                make_checkpoint(step_index=5),
                other_no_index,
                make_generic_tool_output("rewound tool output", status="DONE", step_index=4),
            ],
            filename="rewind_indexless_barrier.jsonl",
        )
        _, _, has_cp, _ = HOOK_MOD.scan_transcript_events(tpath_rewind)
        self.assertFalse(has_cp)
        _, resp_inv = self.run_hook(self.make_payload(tpath_rewind))
        self.assertEqual(resp_inv, {})
        _, resp_pt = self.run_hook(self.make_pretool_payload(tpath_rewind, tool_name="edit_file"))
        self.assertEqual(resp_pt, {"decision": "allow"})

        # Also verify when a subsequent tool-calling PLANNER_RESPONSE(5) arrives after GENERIC(4):
        # PreToolUse must allow because CHECKPOINT(5) was already excised.
        tpath_rewind_with_planner = self.write_transcript(
            [
                make_user_input("/release-guard start", skills=[("release-guard", "# Guard Rules\nDelegate.")], step_index=0),
                make_planner_response([], step_index=1),
                make_checkpoint(step_index=5),
                other_no_index,
                make_generic_tool_output("rewound tool output", status="DONE", step_index=4),
                make_planner_response([{"name": "edit_file", "args": {"Path": "app.py"}}], step_index=5),
            ],
            filename="rewind_indexless_barrier_planner.jsonl",
        )
        _, resp_pt2 = self.run_hook(self.make_pretool_payload(tpath_rewind_with_planner, tool_name="edit_file"))
        self.assertEqual(resp_pt2, {"decision": "allow"})
        _, resp_inv2 = self.run_hook(self.make_payload(tpath_rewind_with_planner))
        self.assertEqual(resp_inv2, {})

    def test_tail_has_step_rewind_no_json_loads_on_multiline_generic(self) -> None:
        large_a = "A" * 100_000
        large_b = "B" * 100_000
        records_ok = [
            make_user_input("turn 0", step_index=0),
            make_checkpoint(step_index=1),
            make_planner_response([{"name": "read_file", "args": {"Path": "a.txt"}}], step_index=2),
            make_generic_tool_output(large_a, status="DONE", step_index=3),
            make_generic_tool_output(large_b, status="DONE", step_index=4),
            make_user_input("turn 5", step_index=5),
        ]
        records_rewind = list(records_ok) + [
            make_generic_tool_output(large_a, status="DONE", step_index=3),
        ]

        for spaced in (False, True):
            with self.subTest(spaced_json=spaced):
                tpath_ok = self.write_transcript(
                    records_ok,
                    filename=f"tail_ok_{spaced}.jsonl",
                    spaced_json=spaced,
                )
                raw_ok = tpath_ok.read_bytes()
                cp_start = raw_ok.find(b"\n") + 1
                self.assertGreater(cp_start, 0)

                with unittest.mock.patch.object(HOOK_MOD.json, "loads", wraps=json.loads) as mock_loads:
                    self.assertFalse(HOOK_MOD._tail_has_step_rewind(raw_ok, cp_start))
                    with open(tpath_ok, "rb") as fh:
                        with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                            self.assertFalse(HOOK_MOD._tail_has_step_rewind(mm, cp_start))
                    self.assertEqual(mock_loads.call_count, 0)

                tpath_rw = self.write_transcript(
                    records_rewind,
                    filename=f"tail_rw_{spaced}.jsonl",
                    spaced_json=spaced,
                )
                raw_rw = tpath_rw.read_bytes()
                cp_start_rw = raw_rw.find(b"\n") + 1
                self.assertGreater(cp_start_rw, 0)

                with unittest.mock.patch.object(HOOK_MOD.json, "loads", wraps=json.loads) as mock_loads:
                    self.assertTrue(HOOK_MOD._tail_has_step_rewind(raw_rw, cp_start_rw))
                    self.assertEqual(mock_loads.call_count, 0)

    def test_nul_byte_bad_paths_isolated_and_pretool_allow(self) -> None:
        good_skill = self.write_skill(
            self.workspace / ".agents/skills",
            "healthy-skill",
            disable_model_invocation=True,
            description="Healthy skill survives bad NUL paths.",
            body="# Healthy Body\nKeep going.",
        )

        # Direct unit checks on NUL-byte rejection
        self.assertIsNone(HOOK_MOD.normalize_realpath("/tmp/bad\x00/SKILL.md"))
        self.assertIsNone(
            HOOK_MOD.parse_recovery_marker(
                make_hook_system_message(
                    make_v1_marker_line(
                        [{"name": "healthy-skill", "path": f"{good_skill}\x00poison", "origin": "auto"}]
                    )
                    + "\nNotice"
                )
            )
        )

        # skills.json containing a bad NUL entry alongside a valid entry must not break discovery
        extra_dir = self.workspace / "extra_skills"
        extra_skill = self.write_skill(extra_dir, "extra-healthy", body="# Extra Body")
        (self.workspace / ".agents/skills.json").write_text(
            json.dumps({"entries": [{"path": "bad\x00dir"}, {"path": "extra_skills"}]}),
            encoding="utf-8",
        )

        bad_marker = make_hook_system_message(
            make_v1_marker_line(
                [{"name": "healthy-skill", "path": f"{good_skill}\x00bad", "origin": "auto"}]
            )
            + "\nNotice"
        )
        tpath = self.write_transcript(
            [
                make_user_input("load skills"),
                make_planner_response(
                    [
                        {"name": "read_file", "args": {"Path": "/bad\x00/SKILL.md"}},
                        {"name": "read_file", "args": {"Path": str(good_skill)}},
                        {"name": "read_file", "args": {"Path": str(extra_skill)}},
                    ]
                ),
                make_generic_tool_output("bad path", status="DONE"),
                make_generic_tool_output("# Healthy Body\nKeep going.", status="DONE"),
                make_generic_tool_output("# Extra Body", status="DONE"),
                make_checkpoint(),
                make_user_input("continue"),
                bad_marker,
            ]
        )

        payload = self.make_payload(
            tpath,
            cwd=Path("/bad\x00/cwd"),
            workspace_paths=["/bad\x00/workspace", str(self.workspace)],
        )
        _, resp = self.run_hook(payload)
        msg = extract_injected_message(resp)
        marker = parse_marker_from_message(msg)
        self.assertEqual(
            [item["name"] for item in marker["offered"]],
            ["healthy-skill", "extra-healthy"],
        )

        # PreToolUse with NUL transcriptPath -> allow
        pt_bad_tp = self.make_pretool_payload(Path("/bad\x00/transcript_full.jsonl"))
        _, resp_pt_tp = self.run_hook(pt_bad_tp)
        self.assertEqual(resp_pt_tp, {"decision": "allow"})

        # PreToolUse with NUL read_file arg, NUL workspacePaths, and no healthy unrecovered skills -> allow
        tpath_only_bad = self.write_transcript(
            [
                make_user_input("read bad path"),
                make_planner_response([{"name": "read_file", "args": {"Path": "/bad\x00/SKILL.md"}}]),
                make_generic_tool_output("err", status="DONE"),
                make_checkpoint(),
                make_planner_response([{"name": "read_file", "args": {"Path": "/other\x00/file.txt"}}]),
            ],
            filename="only_bad_nul.jsonl",
        )
        pt_payload = self.make_pretool_payload(
            tpath_only_bad,
            tool_name="read_file",
            tool_args={"Path": "/other\x00/file.txt"},
            cwd=Path("/bad\x00/cwd"),
            workspace_paths=["/bad\x00/ws", str(self.workspace)],
        )
        _, resp_pt = self.run_hook(pt_payload)
        self.assertEqual(resp_pt, {"decision": "allow"})

    def test_budget_degradation_priority_last_active_seq_and_marker_alignment(self) -> None:
        skills_root = self.workspace / ".agents/skills"
        long_desc = "Detailed governance workflow description " * 3  # ~120 chars
        records: List[Dict[str, Any]] = []

        # Create 28 skills across all 4 priority tiers, activated in separate turns so last_active_seq varies.
        # Tier 3: auto + manual_only=no (7 skills)
        tier3_names: List[str] = []
        for i in range(7):
            sname = f"t3-auto-regular-skill-{i:02d}-long-identifier"
            p = self.write_skill(
                skills_root, sname, disable_model_invocation=False, description=long_desc, body=f"Body {sname}"
            )
            tier3_names.append(sname)
            records.append(make_user_input(f"turn t3 {i}"))
            records.append(make_planner_response([{"name": "read_file", "args": {"Path": str(p)}}]))
            records.append(make_generic_tool_output(f"Body {sname}", status="DONE"))

        # Tier 2: auto + manual_only=yes (7 skills)
        tier2_names: List[str] = []
        for i in range(7):
            sname = f"t2-auto-manualonly-skill-{i:02d}-long-identifier"
            p = self.write_skill(
                skills_root, sname, disable_model_invocation=True, description=long_desc, body=f"Body {sname}"
            )
            tier2_names.append(sname)
            records.append(make_user_input(f"turn t2 {i}"))
            records.append(make_planner_response([{"name": "read_file", "args": {"Path": str(p)}}]))
            records.append(make_generic_tool_output(f"Body {sname}", status="DONE"))

        # Tier 1: manual + manual_only=no (7 skills)
        tier1_names: List[str] = []
        for i in range(7):
            sname = f"t1-manual-regular-skill-{i:02d}-long-identifier"
            self.write_skill(
                skills_root, sname, disable_model_invocation=False, description=long_desc, body=f"Body {sname}"
            )
            tier1_names.append(sname)
            records.append(make_user_input(f"/{sname}", skills=[(sname, f"Body {sname}")]))

        # Tier 0: manual + manual_only=yes (7 skills)
        tier0_names: List[str] = []
        for i in range(7):
            sname = f"t0-manual-manualonly-skill-{i:02d}-long-identifier"
            self.write_skill(
                skills_root, sname, disable_model_invocation=True, description=long_desc, body=f"Body {sname}"
            )
            tier0_names.append(sname)
            records.append(make_user_input(f"/{sname}", skills=[(sname, f"Body {sname}")]))

        # Re-invoke the oldest tier-0 skill (00) last so its last_active_seq becomes the highest in tier 0
        records.append(make_user_input(f"/{tier0_names[0]}", skills=[(tier0_names[0], f"Body {tier0_names[0]}")]))
        records.append(make_checkpoint())
        records.append(make_user_input("continue after compaction"))

        tpath = self.write_transcript(records, filename="budget_28.jsonl")
        _, resp = self.run_hook(self.make_payload(tpath))
        msg = extract_injected_message(resp)
        marker = parse_marker_from_message(msg)

        # Must stay within MAX_MESSAGE_UTF16_UNITS and trigger L3 truncation
        self.assertLessEqual(HOOK_MOD._utf16_len(msg), HOOK_MOD.MAX_MESSAGE_UTF16_UNITS)
        self.assertIn(HOOK_MOD.RECOVERY_RULES_COMPACT, msg)
        self.assertNotIn("Detailed governance workflow description", msg)

        offered = marker["offered"]
        self.assertGreater(len(offered), 0)
        self.assertLess(len(offered), 28)

        # Exact 1:1 alignment between marker `offered` and body candidate lines
        body_lines = [line for line in msg.splitlines() if line.startswith("- `")]
        body_names = [line.split("`")[1] for line in body_lines]
        offered_names = [item["name"] for item in offered]
        self.assertEqual(body_names, offered_names)

        # Omitted count notice must match exact omitted count
        omitted = 28 - len(offered)
        self.assertIn(f"Note: {omitted} additional lower-priority candidate skill(s) omitted", msg)

        # Expected full priority order: tier0 (00 refreshed first, then 06..01), tier1 (06..00), tier2 (06..00), tier3 (06..00)
        expected_full_order = (
            [tier0_names[0]]
            + list(reversed(tier0_names[1:]))
            + list(reversed(tier1_names))
            + list(reversed(tier2_names))
            + list(reversed(tier3_names))
        )
        self.assertEqual(offered_names, expected_full_order[: len(offered)])

        # Directly verify all degradation levels L0 -> L1 -> L2 -> L3 -> L4
        sample_items = [
            {
                "name": f"skill-{i}",
                "path": f"/abs/path/to/skill-{i}/SKILL.md",
                "origin": "manual" if i < 2 else "auto",
                "status": "active",
                "manual_only": "yes",
                "size_bytes": 1024,
                "description": "Long description text " * 5,
                "is_builtin": False,
                "is_ambiguous": False,
                "last_active_seq": i + 1,
            }
            for i in range(4)
        ]
        msg_l0 = HOOK_MOD.build_recovery_message(sample_items, max_utf16_units=10_000)
        self.assertIn(HOOK_MOD.RECOVERY_RULES, msg_l0)
        self.assertIn("Long description text", msg_l0)

        # Budget just below L0 triggers L1 (full rules, descriptions omitted)
        msg_l1 = HOOK_MOD.build_recovery_message(
            sample_items, max_utf16_units=HOOK_MOD._utf16_len(msg_l0) - 1
        )
        self.assertIn(HOOK_MOD.RECOVERY_RULES, msg_l1)
        self.assertNotIn("Long description text", msg_l1)
        self.assertEqual(len(parse_marker_from_message(msg_l1)["offered"]), 4)

        # Budget just below L1 triggers L2 (compact rules, descriptions omitted, all 4 kept)
        msg_l2 = HOOK_MOD.build_recovery_message(
            sample_items, max_utf16_units=HOOK_MOD._utf16_len(msg_l1) - 1
        )
        self.assertIn(HOOK_MOD.RECOVERY_RULES_COMPACT, msg_l2)
        self.assertNotIn("Long description text", msg_l2)
        self.assertEqual(len(parse_marker_from_message(msg_l2)["offered"]), 4)

        # Budget just below L2 triggers L3 (truncated with omitted note and 1:1 alignment)
        msg_l3 = HOOK_MOD.build_recovery_message(
            sample_items, max_utf16_units=HOOK_MOD._utf16_len(msg_l2) - 1
        )
        self.assertTrue(msg_l3)
        self.assertLessEqual(HOOK_MOD._utf16_len(msg_l3), HOOK_MOD._utf16_len(msg_l2) - 1)
        l3_offered = parse_marker_from_message(msg_l3)["offered"]
        l3_body_names = [line.split("`")[1] for line in msg_l3.splitlines() if line.startswith("- `")]
        self.assertEqual([x["name"] for x in l3_offered], l3_body_names)
        self.assertLess(len(l3_offered), 4)
        self.assertIn(f"Note: {4 - len(l3_offered)} additional lower-priority candidate skill(s) omitted", msg_l3)

        # L4: single candidate still exceeds budget -> returns empty string (fail-open)
        msg_l4 = HOOK_MOD.build_recovery_message(sample_items, max_utf16_units=100)
        self.assertEqual(msg_l4, "")

    def test_scan_skills_dir_exact_case_skill_md_only(self) -> None:
        skills_dir = self.workspace / ".agents/skills"
        lower_dir = skills_dir / "lower-only"
        lower_dir.mkdir(parents=True, exist_ok=True)
        lower_file = lower_dir / "skill.md"
        lower_file.write_text("---\nname: lower-only\n---\nLowercase body.\n", encoding="utf-8")

        mixed_dir = skills_dir / "mixed-only"
        mixed_dir.mkdir(parents=True, exist_ok=True)
        mixed_file = mixed_dir / "Skill.md"
        mixed_file.write_text("---\nname: mixed-only\n---\nMixed body.\n", encoding="utf-8")

        exact_file = self.write_skill(skills_dir, "exact-ok", body="Exact body.")

        scanned = HOOK_MOD._scan_skills_dir(skills_dir)
        self.assertEqual(scanned, [exact_file])

        # End-to-end: lowercase skill.md must not be discovered or recovered
        tpath = self.write_transcript(
            [
                make_user_input(
                    "/lower-only /exact-ok go",
                    skills=[("lower-only", "Lowercase body.\n"), ("exact-ok", "Exact body.")],
                ),
                make_planner_response([{"name": "read_file", "args": {"Path": str(lower_file)}}]),
                make_generic_tool_output("Lowercase body.", status="DONE"),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp = self.run_hook(self.make_payload(tpath))
        marker = parse_marker_from_message(extract_injected_message(resp))
        self.assertEqual(
            marker["offered"],
            [{"name": "exact-ok", "path": str(exact_file), "origin": "manual"}],
        )

    def test_single_line_sanitization_and_u2028_u2029_marker_roundtrip(self) -> None:
        skills_dir = self.workspace / ".agents/skills"
        normal_path = self.write_skill(
            skills_dir,
            "normal-skill",
            disable_model_invocation=True,
            description="Normal clean description.",
            body="Normal body.",
        )

        # Directory with newline + U+2028 + U+2029, frontmatter name with newline, description with controls & line seps
        weird_dir_name = "weird\ndir\u2028sep\u2029end"
        weird_skill_path = self.write_skill(
            skills_dir,
            weird_dir_name,
            raw_content=(
                "---\n"
                'name: "foo\\nbar"\n'
                'description: "Line1\\nLine2\\u2028Line3\\u2029Ctrl\\u001b[31mEnd"\n'
                "disable-model-invocation: true\n"
                "---\n"
                "# Weird Skill Body\n"
            ),
        )

        tpath = self.write_transcript(
            [
                make_user_input("/normal-skill go", skills=[("normal-skill", "Normal body.")]),
                make_planner_response([{"name": "read_file", "args": {"Path": str(weird_skill_path)}}]),
                make_generic_tool_output("# Weird Skill Body\n", status="DONE"),
                make_checkpoint(),
                make_user_input("continue"),
            ]
        )
        _, resp = self.run_hook(self.make_payload(tpath))
        msg = extract_injected_message(resp)

        # 1. Marker line has no literal U+2028/U+2029 and is identical under split("\n", 1)[0] and splitlines()[0]
        first_by_nl = msg.split("\n", 1)[0].rstrip("\r")
        first_by_splitlines = msg.splitlines()[0]
        self.assertEqual(first_by_nl, first_by_splitlines)
        self.assertNotIn("\u2028", first_by_nl)
        self.assertNotIn("\u2029", first_by_nl)
        self.assertIn("\\u2028", first_by_nl)
        self.assertIn("\\u2029", first_by_nl)

        # 2. Marker roundtrip preserves exact raw name ("foo\nbar") and raw path (with \n, \u2028, \u2029)
        parsed = HOOK_MOD.parse_recovery_marker(make_hook_system_message(msg))
        self.assertIsNotNone(parsed)
        assert parsed is not None
        by_name = {item["name"]: item for item in parsed["offered"]}
        self.assertIn("foo\nbar", by_name)
        self.assertEqual(by_name["foo\nbar"]["path"], str(weird_skill_path))
        self.assertEqual(by_name["normal-skill"]["path"], str(normal_path))

        # 3. Body candidate lines are strictly single-line with sanitized name/description and reversible path escaping
        cand_lines = [line for line in msg.split("\n") if line.startswith("- `")]
        self.assertEqual(len(cand_lines), 2)
        weird_line = next(line for line in cand_lines if line.startswith("- `foo bar`"))
        normal_line = next(line for line in cand_lines if line.startswith("- `normal-skill`"))

        self.assertNotIn("\u2028", weird_line)
        self.assertNotIn("\u2029", weird_line)
        self.assertNotIn("\x1b", weird_line)
        self.assertIn("Line1 Line2 Line3 Ctrl [31mEnd", weird_line)

        # Weird path rendered with reversible single-line JSON escaping; normal path rendered unchanged
        expected_escaped_path = (
            json.dumps(str(weird_skill_path), ensure_ascii=False)
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
        self.assertIn(f"path: `{expected_escaped_path}`", weird_line)
        self.assertEqual(json.loads(expected_escaped_path), str(weird_skill_path))
        self.assertIn(f"path: `{normal_path}`", normal_line)

        # 4. Parser also tolerates raw unescaped U+2028/U+2029 in incoming marker line (uses split("\n", 1)[0])
        raw_unescaped_marker = (
            f"{MARKER_PREFIX}"
            + json.dumps(
                {"offered": [{"name": "foo\nbar", "path": str(weird_skill_path), "origin": "auto"}]},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + f"{MARKER_SUFFIX}\nBody"
        )
        self.assertIn("\u2028", raw_unescaped_marker)
        parsed_unescaped = HOOK_MOD.parse_recovery_marker(make_hook_system_message(raw_unescaped_marker))
        self.assertIsNotNone(parsed_unescaped)
        assert parsed_unescaped is not None
        self.assertEqual(parsed_unescaped["offered"][0]["path"], str(weird_skill_path))

    def test_aliased_file_symlink_skill_md_to_instructions_md_across_two_compactions(self) -> None:
        target_dir = self.tmpdir / "shared_instructions"
        target_dir.mkdir(parents=True, exist_ok=True)
        real_target = target_dir / "instructions.md"
        real_target.write_text(
            "---\n"
            "name: aliased-skill\n"
            "description: Symlinked to differently named instructions.md.\n"
            "disable-model-invocation: true\n"
            "---\n"
            "# Aliased Skill Rules\nAlways preserve SKILL.md entry path.\n",
            encoding="utf-8",
        )

        skill_dir = self.workspace / ".agents/skills/aliased-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        symlink_skill_md = skill_dir / "SKILL.md"
        symlink_skill_md.symlink_to(real_target)

        # Round 1: auto-loaded via read_file on SKILL.md symlink -> CP1
        records_cp1 = [
            make_user_input("read aliased skill"),
            make_planner_response([{"name": "read_file", "args": {"Path": str(symlink_skill_md)}}]),
            make_generic_tool_output("# Aliased Skill Rules\n", status="DONE"),
            make_checkpoint(step_index=3),
            make_user_input("continue after cp1"),
        ]
        tpath1 = self.write_transcript(records_cp1, filename="aliased_cp1.jsonl")
        _, resp1 = self.run_hook(self.make_payload(tpath1))
        msg1 = extract_injected_message(resp1)
        marker1 = parse_marker_from_message(msg1)
        self.assertEqual(
            marker1["offered"],
            [{"name": "aliased-skill", "path": str(symlink_skill_md), "origin": "auto"}],
        )
        self.assertTrue(marker1["offered"][0]["path"].endswith("SKILL.md"))
        self.assertIn(f"path: `{symlink_skill_md}`", msg1)

        # Round 2: retained via read_file(SKILL.md) -> CP2 -> still preserves SKILL.md entry path
        records_cp2 = list(records_cp1) + [
            make_hook_system_message(msg1),
            make_planner_response([{"name": "read_file", "args": {"Path": str(symlink_skill_md)}}]),
            make_generic_tool_output("# Aliased Skill Rules\n", status="DONE"),
            make_checkpoint(step_index=8),
            make_user_input("continue after cp2"),
        ]
        tpath2 = self.write_transcript(records_cp2, filename="aliased_cp2.jsonl")
        _, resp2 = self.run_hook(self.make_payload(tpath2))
        msg2 = extract_injected_message(resp2)
        marker2 = parse_marker_from_message(msg2)
        self.assertEqual(
            marker2["offered"],
            [{"name": "aliased-skill", "path": str(symlink_skill_md), "origin": "auto"}],
        )
        self.assertIn("origin: auto | manual-only: yes | status: retained", msg2)
        self.assertIn(f"path: `{symlink_skill_md}`", msg2)

        # Also verify retaining via read_file on the resolved target instructions.md still matches & preserves SKILL.md
        records_cp2_target = list(records_cp1) + [
            make_hook_system_message(msg1),
            make_planner_response([{"name": "read_file", "args": {"Path": str(real_target)}}]),
            make_generic_tool_output("# Aliased Skill Rules\n", status="DONE"),
            make_checkpoint(step_index=8),
            make_user_input("continue after cp2 via target"),
        ]
        tpath2_target = self.write_transcript(records_cp2_target, filename="aliased_cp2_target.jsonl")
        _, resp2_target = self.run_hook(self.make_payload(tpath2_target))
        msg2_target = extract_injected_message(resp2_target)
        marker2_target = parse_marker_from_message(msg2_target)
        self.assertEqual(
            marker2_target["offered"],
            [{"name": "aliased-skill", "path": str(symlink_skill_md), "origin": "auto"}],
        )
        self.assertIn("status: retained", msg2_target)

    def test_pretool_allows_when_l4_budget_exceeded(self) -> None:
        huge_name = "oversized-skill-" + ("x" * 9000)
        huge_skill = self.write_skill(
            self.workspace / ".agents/skills",
            "oversized-skill",
            name=huge_name,
            disable_model_invocation=True,
            body="# Oversized Skill\nExceeds L4 single-candidate budget.",
        )
        tpath_huge = self.write_transcript(
            [
                make_user_input("read huge skill"),
                make_planner_response([{"name": "read_file", "args": {"Path": str(huge_skill)}}]),
                make_generic_tool_output("# Oversized Skill", status="DONE"),
                make_checkpoint(step_index=3),
                make_planner_response([{"name": "run_command", "args": {"CommandLine": "echo hi"}}]),
            ],
            filename="l4_huge.jsonl",
        )
        # PreInvocation hits L4 fail-open -> {}
        _, resp_inv = self.run_hook(self.make_payload(tpath_huge))
        self.assertEqual(resp_inv, {})
        # PreToolUse must align with PreInvocation fail-open -> {"decision": "allow"} (not deny!)
        _, resp_pt = self.run_hook(
            self.make_pretool_payload(tpath_huge, tool_name="run_command", tool_args={"CommandLine": "echo hi"})
        )
        self.assertEqual(resp_pt, {"decision": "allow"})

        # Contrast: normal-sized skill that fits budget still triggers PreToolUse deny
        normal_skill = self.write_skill(
            self.workspace / ".agents/skills",
            "normal-budget-skill",
            disable_model_invocation=True,
            body="# Normal Skill",
        )
        tpath_norm = self.write_transcript(
            [
                make_user_input("read normal skill"),
                make_planner_response([{"name": "read_file", "args": {"Path": str(normal_skill)}}]),
                make_generic_tool_output("# Normal Skill", status="DONE"),
                make_checkpoint(step_index=3),
                make_planner_response([{"name": "run_command", "args": {"CommandLine": "echo hi"}}]),
            ],
            filename="l4_normal.jsonl",
        )
        _, resp_pt_norm = self.run_hook(
            self.make_pretool_payload(tpath_norm, tool_name="run_command", tool_args={"CommandLine": "echo hi"})
        )
        self.assertEqual(resp_pt_norm.get("decision"), "deny")

    def test_corrupt_nul_base_cwd_skips_relative_path_and_preserves_absolute(self) -> None:
        trap_skill = self.write_skill(
            self.workspace / ".agents/skills",
            "cwd-trap",
            body="# Trap Skill in Hook Process CWD",
        )
        abs_skill = self.write_skill(
            self.workspace / ".agents/skills",
            "abs-healthy",
            body="# Absolute Healthy Skill",
        )
        rel_trap = ".agents/skills/cwd-trap/SKILL.md"
        self.assertTrue((self.workspace / rel_trap).is_file())

        old_cwd = os.getcwd()
        try:
            os.chdir(str(self.workspace))
            # Direct unit check: corrupt base_cwd + relative path MUST return None (never os.getcwd())
            self.assertIsNone(HOOK_MOD.normalize_realpath(rel_trap, base_cwd="/bad\x00/cwd"))
            # Direct unit check: corrupt base_cwd + valid absolute path resolves normally
            self.assertEqual(
                HOOK_MOD.normalize_realpath(str(abs_skill), base_cwd="/bad\x00/cwd"),
                os.path.realpath(str(abs_skill)),
            )

            # End-to-end: payload cwd contains NUL while hook process cwd == self.workspace
            tpath = self.write_transcript(
                [
                    make_user_input("read both"),
                    make_planner_response(
                        [
                            {"name": "read_file", "args": {"Path": rel_trap}},
                            {"name": "read_file", "args": {"Path": str(abs_skill)}},
                        ]
                    ),
                    make_generic_tool_output("# Trap Skill", status="DONE"),
                    make_generic_tool_output("# Absolute Healthy Skill", status="DONE"),
                    make_checkpoint(step_index=4),
                    make_user_input("continue"),
                ],
                filename="corrupt_base_cwd.jsonl",
            )
            payload = self.make_payload(
                tpath,
                cwd=Path("/bad\x00/cwd"),
                workspace_paths=[str(self.workspace)],
            )
            resp = HOOK_MOD.run(json.dumps(payload))
            marker = parse_marker_from_message(extract_injected_message(resp))
            self.assertEqual([item["name"] for item in marker["offered"]], ["abs-healthy"])
            self.assertNotIn("cwd-trap", [item["name"] for item in marker["offered"]])
            self.assertTrue(trap_skill.is_file())
        finally:
            os.chdir(old_cwd)

    def test_utf16_len_handles_surrogate_codepoints_without_dropping_healthy_candidates(self) -> None:
        # Simulate POSIX non-UTF-8 filename byte 0xff decoded as lone surrogate U+DCFF
        surrogate_text = "prefix-\udcff-suffix"
        self.assertEqual(HOOK_MOD._utf16_len(surrogate_text), len(surrogate_text))
        self.assertGreaterEqual(HOOK_MOD.estimate_tokens(surrogate_text), 1)

        items = [
            {
                "name": "bad-byte-skill",
                "path": "/tmp/nonutf8-\udcff/SKILL.md",
                "origin": "auto",
                "status": "active",
                "manual_only": "yes",
                "size_bytes": 512,
                "description": "Surrogate path skill",
                "is_builtin": False,
                "is_ambiguous": False,
                "last_active_seq": 2,
                "last_item_idx": 0,
            },
            {
                "name": "healthy-peer",
                "path": "/tmp/healthy-peer/SKILL.md",
                "origin": "manual",
                "status": "active",
                "manual_only": "yes",
                "size_bytes": 512,
                "description": "Healthy peer skill",
                "is_builtin": False,
                "is_ambiguous": False,
                "last_active_seq": 1,
                "last_item_idx": 0,
            },
        ]
        msg = HOOK_MOD.build_recovery_message(items)
        self.assertTrue(msg)
        self.assertLessEqual(HOOK_MOD._utf16_len(msg), HOOK_MOD.MAX_MESSAGE_UTF16_UNITS)
        # Ensure wire JSON serialization via emit (ensure_ascii=True) also succeeds cleanly
        wire = json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}, ensure_ascii=True)
        self.assertIn("healthy-peer", wire)
        marker = parse_marker_from_message(msg)
        self.assertEqual([item["name"] for item in marker["offered"]], ["healthy-peer", "bad-byte-skill"])

    def test_same_event_multi_candidate_preserves_in_event_order(self) -> None:
        skills_dir = self.workspace / ".agents/skills"
        s_a = self.write_skill(skills_dir, "skill-a", disable_model_invocation=True, body="# Skill A")
        s_b = self.write_skill(skills_dir, "skill-b", disable_model_invocation=True, body="# Skill B")

        # Event 1 reads A; Event 2 reads [B, A] in the same PLANNER_RESPONSE -> output order must be [B, A]
        tpath = self.write_transcript(
            [
                make_user_input("read A first"),
                make_planner_response([{"name": "read_file", "args": {"Path": str(s_a)}}]),
                make_generic_tool_output("# Skill A", status="DONE"),
                make_user_input("read B then A together"),
                make_planner_response(
                    [
                        {"name": "read_file", "args": {"Path": str(s_b)}},
                        {"name": "read_file", "args": {"Path": str(s_a)}},
                    ]
                ),
                make_generic_tool_output("# Skill B", status="DONE"),
                make_generic_tool_output("# Skill A", status="DONE"),
                make_checkpoint(step_index=7),
                make_user_input("continue"),
            ],
            filename="same_event_order.jsonl",
        )
        _, resp = self.run_hook(self.make_payload(tpath))
        msg = extract_injected_message(resp)
        marker = parse_marker_from_message(msg)
        self.assertEqual([item["name"] for item in marker["offered"]], ["skill-b", "skill-a"])

        # Under L3 budget that fits only 1 candidate, B must be retained (not A!)
        epochs, post_cp, _, _ = HOOK_MOD.scan_transcript_events(tpath, base_cwd=str(self.workspace))
        by_rp, by_name = HOOK_MOD.load_skill_index(HOOK_MOD.discover_skill_files(self.make_payload(tpath)))
        resolved = HOOK_MOD.replay_active_skills(epochs, post_cp, by_rp, by_name, base_cwd=str(self.workspace))
        msg_l2 = HOOK_MOD._render_recovery_message(
            sorted(resolved, key=HOOK_MOD._candidate_sort_key),
            context_line=None,
            compact_rules=True,
            include_desc=False,
            omitted_count=0,
        )
        msg_l3_one = HOOK_MOD.build_recovery_message(resolved, max_utf16_units=HOOK_MOD._utf16_len(msg_l2) - 1)
        self.assertTrue(msg_l3_one)
        l3_offered = parse_marker_from_message(msg_l3_one)["offered"]
        self.assertEqual([item["name"] for item in l3_offered], ["skill-b"])

    def test_c1_control_chars_escaped_in_marker_and_display_path(self) -> None:
        skills_dir = self.workspace / ".agents/skills"
        c1_dir_name = "c1\x7fdel\u009bcsi\u0085nel"
        c1_skill = self.write_skill(
            skills_dir,
            c1_dir_name,
            raw_content=(
                "---\n"
                'name: "c1\\u009bname"\n'
                'description: "Desc\\u009bclean\\u007fend"\n'
                "disable-model-invocation: true\n"
                "---\n"
                "# C1 Skill\n"
            ),
        )
        tpath = self.write_transcript(
            [
                make_user_input("read c1"),
                make_planner_response([{"name": "read_file", "args": {"Path": str(c1_skill)}}]),
                make_generic_tool_output("# C1 Skill", status="DONE"),
                make_checkpoint(step_index=3),
                make_user_input("continue"),
            ],
            filename="c1_escape.jsonl",
        )
        _, resp = self.run_hook(self.make_payload(tpath))
        msg = extract_injected_message(resp)

        # Protocol header line: no literal U+007F/U+0085/U+009B, escaped as \u007f/\u0085/\u009b
        marker_line = msg.split("\n", 1)[0]
        for ch in ("\x7f", "\u0085", "\u009b"):
            self.assertNotIn(ch, marker_line)
            self.assertNotIn(ch, msg)
        self.assertIn("\\u007f", marker_line)
        self.assertIn("\\u0085", marker_line)
        self.assertIn("\\u009b", marker_line)

        # Marker roundtrips cleanly back to exact raw path and name
        parsed = HOOK_MOD.parse_recovery_marker(make_hook_system_message(msg))
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["offered"][0]["path"], str(c1_skill))
        self.assertEqual(parsed["offered"][0]["name"], "c1\u009bname")

        # Body display path escapes C1 controls reversibly
        cand_line = next(line for line in msg.split("\n") if line.startswith("- `"))
        self.assertIn("\\u009b", cand_line)
        self.assertIn("\\u007f", cand_line)
        expected_escaped = HOOK_MOD._escape_json_single_line(json.dumps(str(c1_skill), ensure_ascii=False))
        self.assertIn(f"path: `{expected_escaped}`", cand_line)
        self.assertEqual(json.loads(expected_escaped), str(c1_skill))


if __name__ == "__main__":
    unittest.main()
