#!/usr/bin/env python3
"""Comprehensive offline unit tests for claude-skill-recovery.py (U1-U54 + E2E + Py3.8 AST)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from unittest import mock


HOOK_DIR = Path(__file__).resolve().parent
SCRIPT_PATH = HOOK_DIR / "claude-skill-recovery.py"
TEST_PATH = Path(__file__).resolve()


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("claude_skill_recovery", str(SCRIPT_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CSR = _load_hook_module()
_OMIT = object()


class TranscriptBuilder:
    """Helper to synthesize Claude Code JSONL tree transcripts."""

    def __init__(self) -> None:
        self.records: List[Dict[str, Any]] = []
        self._id_counter = 0
        self.last_uuid: Optional[str] = None

    def next_uuid(self, prefix: str = "u") -> str:
        self._id_counter += 1
        return f"{prefix}-{self._id_counter}"

    def add(
        self,
        rec: Dict[str, Any],
        *,
        uuid: Optional[str] = None,
        parent: Optional[str] = None,
        use_prev_parent: bool = True,
        update_last: bool = True,
    ) -> str:
        uid = uuid or self.next_uuid()
        obj = dict(rec)
        obj["uuid"] = uid
        if "parentUuid" not in obj:
            if parent is not None:
                obj["parentUuid"] = parent
            elif use_prev_parent:
                obj["parentUuid"] = self.last_uuid
            else:
                obj["parentUuid"] = None
        self.records.append(obj)
        if update_last:
            self.last_uuid = uid
        return uid

    def add_raw(self, obj: Dict[str, Any]) -> None:
        self.records.append(obj)

    def add_last_prompt(self, leaf_uuid: str, **extra: Any) -> None:
        rec = {"type": "last-prompt", "leafUuid": leaf_uuid}
        rec.update(extra)
        self.records.append(rec)

    def add_user_text(self, text: str, **extra: Any) -> str:
        rec: Dict[str, Any] = {
            "type": "user",
            "message": {"role": "user", "content": text},
        }
        rec.update(extra)
        return self.add(rec)

    def add_assistant_text(
        self,
        text: str,
        *,
        stop_reason: Any = "end_turn",
        **extra: Any,
    ) -> str:
        msg: Dict[str, Any] = {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
        }
        if stop_reason is not _OMIT:
            msg["stop_reason"] = stop_reason
        rec: Dict[str, Any] = {"type": "assistant", "message": msg}
        rec.update(extra)
        return self.add(rec)

    def add_manual_skill(
        self,
        skill_dir: str,
        *,
        cmd_name: Optional[str] = None,
        as_blocks: bool = False,
        body: str = "Follow these instructions.",
        extra_record: Optional[Dict[str, Any]] = None,
    ) -> str:
        if cmd_name is not None:
            self.add(
                {
                    "type": "user",
                    "rowSource": "local",
                    "message": {
                        "role": "user",
                        "content": f"<command-name>/{cmd_name}</command-name>",
                    },
                }
            )
        text = f"Base directory for this skill: {skill_dir}\n\n{body}"
        content: Any = [{"type": "text", "text": text}] if as_blocks else text
        rec: Dict[str, Any] = {
            "type": "user",
            "isMeta": True,
            "turnCompanion": True,
            "rowSource": "local",
            "message": {"role": "user", "content": content},
        }
        if extra_record:
            rec.update(extra_record)
        return self.add(rec)

    def add_skill_tool(
        self,
        tu_id: str,
        skill_name: str,
        skill_dir: str,
        *,
        success: bool = True,
        is_error: bool = False,
        include_companion: bool = True,
        extra_record: Optional[Dict[str, Any]] = None,
    ) -> str:
        a_rec: Dict[str, Any] = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": tu_id,
                        "name": "Skill",
                        "input": {"skill": skill_name},
                    }
                ],
            },
        }
        if extra_record:
            a_rec.update(extra_record)
        self.add(a_rec)

        tr_block: Dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": tu_id,
            "content": f"Launching skill: {skill_name}" if success and not is_error else "Skill error",
        }
        if is_error:
            tr_block["is_error"] = True
        u_rec: Dict[str, Any] = {
            "type": "user",
            "message": {"role": "user", "content": [tr_block]},
            "toolUseResult": {"success": success, "commandName": skill_name},
        }
        if extra_record:
            u_rec.update(extra_record)
        uid = self.add(u_rec)

        if include_companion and success and not is_error:
            c_rec: Dict[str, Any] = {
                "type": "user",
                "isMeta": True,
                "turnCompanion": True,
                "sourceToolUseID": tu_id,
                "message": {
                    "role": "user",
                    "content": f"Base directory for this skill: {skill_dir}\n\nLoaded skill body.",
                },
            }
            if extra_record:
                c_rec.update(extra_record)
            uid = self.add(c_rec)
        return uid

    def add_read_tool(
        self,
        tu_id: str,
        file_path: str,
        *,
        result_path: Optional[str] = None,
        num_lines: int = 40,
        offset: Optional[int] = None,
        limit: Optional[int] = None,
        result_type: str = "text",
        is_error: bool = False,
        cwd: Optional[str] = None,
        extra_record: Optional[Dict[str, Any]] = None,
    ) -> str:
        inp: Dict[str, Any] = {"file_path": file_path}
        if offset is not None:
            inp["offset"] = offset
        if limit is not None:
            inp["limit"] = limit

        a_rec: Dict[str, Any] = {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": tu_id,
                        "name": "Read",
                        "input": inp,
                    }
                ],
            },
        }
        if cwd is not None:
            a_rec["cwd"] = cwd
        if extra_record:
            a_rec.update(extra_record)
        self.add(a_rec)

        tr_block: Dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": tu_id,
            "content": "error reading file" if is_error else "file content",
        }
        if is_error:
            tr_block["is_error"] = True

        u_rec: Dict[str, Any] = {
            "type": "user",
            "message": {"role": "user", "content": [tr_block]},
        }
        if not is_error:
            if result_type == "text":
                u_rec["toolUseResult"] = {
                    "type": "text",
                    "file": {
                        "filePath": result_path if result_path is not None else file_path,
                        "numLines": num_lines,
                        "content": "skill body",
                    },
                }
            elif result_type == "file_unchanged":
                u_rec["toolUseResult"] = {"type": "file_unchanged"}
        if cwd is not None:
            u_rec["cwd"] = cwd
        if extra_record:
            u_rec.update(extra_record)
        return self.add(u_rec)

    def add_compact_boundary(self) -> str:
        prev = self.last_uuid
        return self.add(
            {
                "type": "system",
                "subtype": "compact_boundary",
                "parentUuid": None,
                "logicalParentUuid": prev,
                "content": "Conversation compacted",
            },
            use_prev_parent=False,
        )

    def add_invoked_skills_attachment(
        self,
        skill_dirs: Sequence[Optional[str]],
        *,
        rendered_role: Optional[str] = "system",
    ) -> str:
        skills_list: List[Dict[str, Any]] = []
        for idx, sdir in enumerate(skill_dirs):
            if sdir is None:
                skills_list.append(
                    {
                        "name": f"mystery-{idx}",
                        "path": f"projectSettings:mystery-{idx}",
                        "content": "Missing base dir header line\nSome instructions.",
                    }
                )
            else:
                skills_list.append(
                    {
                        "name": os.path.basename(sdir),
                        "path": f"projectSettings:{os.path.basename(sdir)}",
                        "content": f"Base directory for this skill: {sdir}\n\nRe-injected body.",
                    }
                )
        rec: Dict[str, Any] = {
            "type": "attachment",
            "attachment": {
                "type": "invoked_skills",
                "skills": skills_list,
            },
        }
        if rendered_role is not None:
            rec["renderedRole"] = rendered_role
        return self.add(rec)

    def add_file_attachment(
        self,
        file_path: str,
        *,
        body: str = "# Skill Body\nRules here.",
        att_type: str = "file",
        nested: bool = True,
    ) -> str:
        if att_type == "file":
            if nested:
                att: Dict[str, Any] = {
                    "type": "file",
                    "filename": file_path,
                    "content": {
                        "type": "text",
                        "file": {
                            "filePath": file_path,
                            "content": body,
                            "numLines": 2,
                        },
                    },
                }
            else:
                att = {
                    "type": "file",
                    "filename": file_path,
                    "content": body,
                }
        else:
            att = {
                "type": att_type,
                "filename": file_path,
            }
        return self.add(
            {
                "type": "attachment",
                "renderedRole": "system",
                "attachment": att,
            }
        )

    def add_recovery_marker(
        self,
        offered: Sequence[Dict[str, Any]],
        *,
        extra_top: Optional[Dict[str, Any]] = None,
        content_mode: str = "str",
        prefix_hook_output: Optional[str] = None,
        rendered_role: Optional[str] = "system",
    ) -> str:
        payload_obj: Dict[str, Any] = {"offered": list(offered)}
        if extra_top:
            payload_obj.update(extra_top)
        marker_line = (
            f"{CSR.MARKER_PREFIX}"
            f"{json.dumps(payload_obj, ensure_ascii=False, separators=(',', ':'))}"
            f"{CSR.MARKER_SUFFIX}"
        )
        full_text = f"{marker_line}\n[Post-Compaction Skill Recovery]\nBody text."
        if content_mode == "str":
            content: Any = full_text
        elif content_mode == "list_str":
            content = ([prefix_hook_output] if prefix_hook_output is not None else []) + [full_text]
        elif content_mode == "list_dict":
            items = []
            if prefix_hook_output is not None:
                items.append({"type": "text", "text": prefix_hook_output})
            items.append({"type": "text", "text": full_text})
            content = items
        else:
            raise ValueError(f"Unknown content_mode: {content_mode}")

        rec: Dict[str, Any] = {
            "type": "attachment",
            "attachment": {
                "type": "hook_additional_context",
                "hookEvent": "SessionStart",
                "content": content,
            },
        }
        if rendered_role is not None:
            rec["renderedRole"] = rendered_role
        return self.add(rec)

    def write(self, path: Path, *, trailing_garbage: Optional[bytes] = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as fh:
            for rec in self.records:
                fh.write((json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
            if trailing_garbage:
                fh.write(trailing_garbage)


class ClaudeSkillRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.skills_root = self.root / "skills"
        self.skills_root.mkdir()
        self.proj_dir = self.root / "projects" / "demo"
        self.proj_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def create_skill(
        self,
        rel_dir: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        disable_model: Optional[Any] = None,
        raw_content: Optional[str] = None,
        body: str = "Follow these instructions carefully.",
        filename: str = "SKILL.md",
    ) -> Path:
        sdir = self.skills_root / rel_dir
        sdir.mkdir(parents=True, exist_ok=True)
        skill_file = sdir / filename
        if raw_content is not None:
            skill_file.write_text(raw_content, encoding="utf-8")
            return skill_file

        fm_lines: List[str] = []
        if name is not None:
            fm_lines.append(f"name: {name}")
        if description is not None:
            fm_lines.append(f"description: {description}")
        if disable_model is not None:
            if isinstance(disable_model, bool):
                fm_lines.append(f"disable-model-invocation: {'true' if disable_model else 'false'}")
            else:
                fm_lines.append(f"disable-model-invocation: {disable_model}")
        if fm_lines:
            content = "---\n" + "\n".join(fm_lines) + "\n---\n\n" + body + "\n"
        else:
            content = body + "\n"
        skill_file.write_text(content, encoding="utf-8")
        return skill_file

    def make_payload(self, transcript: Path, **overrides: Any) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "hook_event_name": "SessionStart",
            "source": "compact",
            "session_id": "sess-001",
            "transcript_path": str(transcript),
        }
        payload.update(overrides)
        return payload

    def run_hook(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return CSR.run(json.dumps(payload).encode("utf-8"))

    def extract_context_and_offered(self, res: Dict[str, Any]) -> tuple:
        self.assertIn("hookSpecificOutput", res)
        hso = res["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "SessionStart")
        ctx = hso["additionalContext"]
        first_line = ctx.split("\n", 1)[0].rstrip("\r")
        self.assertTrue(first_line.startswith(CSR.MARKER_PREFIX))
        self.assertTrue(first_line.endswith(CSR.MARKER_SUFFIX))
        raw_json = first_line[len(CSR.MARKER_PREFIX) : len(first_line) - len(CSR.MARKER_SUFFIX)]
        parsed = json.loads(raw_json)
        return ctx, parsed["offered"]

    def run_subprocess(
        self,
        stdin_bytes: bytes,
        *,
        env_overrides: Optional[Dict[str, str]] = None,
        direct_exec: bool = False,
    ) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        if env_overrides:
            env.update(env_overrides)
        cmd = [str(SCRIPT_PATH)] if direct_exec else [sys.executable, str(SCRIPT_PATH)]
        return subprocess.run(
            cmd,
            input=stdin_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )

    # ------------------------------------------------------------------
    # Meta: Python 3.8 AST compatibility & Executable permission
    # ------------------------------------------------------------------

    def test_python38_ast_compatibility_and_executable_bit(self) -> None:
        for path in (SCRIPT_PATH, TEST_PATH):
            src = path.read_text(encoding="utf-8")
            ast.parse(src, filename=str(path), feature_version=(3, 8))
        mode = os.stat(SCRIPT_PATH).st_mode
        self.assertTrue(bool(mode & stat.S_IXUSR), "Hook script must be user-executable (+x)")

    # ------------------------------------------------------------------
    # Entry & Encoding Safety (U1-U4)
    # ------------------------------------------------------------------

    def test_u01_non_matching_events_and_sources_fail_open(self) -> None:
        skill = self.create_skill("alpha", name="alpha")
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(skill.parent), cmd_name="alpha")
        tpath = self.proj_dir / "sess-001.jsonl"
        tb.write(tpath)

        bad_payloads = [
            self.make_payload(tpath, hook_event_name="PreCompact"),
            self.make_payload(tpath, hook_event_name="PostCompact"),
            self.make_payload(tpath, hook_event_name="UserPromptSubmit"),
            self.make_payload(tpath, source="startup"),
            self.make_payload(tpath, source="resume"),
            self.make_payload(tpath, source="clear"),
            self.make_payload(tpath, source="fork"),
            {"hook_event_name": "SessionStart", "transcript_path": str(tpath)},
        ]
        for pl in bad_payloads:
            proc = self.run_subprocess(json.dumps(pl).encode("utf-8"), direct_exec=True)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout.decode("ascii")), {})

    def test_u02_empty_invalid_json_missing_or_absent_transcript_fail_open(self) -> None:
        cases = [
            b"",
            b"   \n",
            b"{not valid json",
            b"[]",
            json.dumps({"hook_event_name": "SessionStart", "source": "compact"}).encode("utf-8"),
            json.dumps(
                {
                    "hook_event_name": "SessionStart",
                    "source": "compact",
                    "transcript_path": str(self.proj_dir / "does-not-exist.jsonl"),
                }
            ).encode("utf-8"),
        ]
        for raw in cases:
            proc = self.run_subprocess(raw)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout.decode("ascii")), {})

    def test_u03_locale_c_ascii_chinese_path_and_dirty_non_utf8_bytes(self) -> None:
        skill = self.create_skill(
            "中文技能目录",
            name="中文规范",
            description="处理中文与非ASCII路径测试。",
            disable_model=True,
        )
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(skill.parent), cmd_name="中文规范")
        tpath = self.proj_dir / "中文会话.jsonl"
        # Include invalid UTF-8 bytes in a corrupted extra line inside transcript.
        tb.write(tpath, trailing_garbage=b'{"bad": "\xff\xfe' + b"\n")

        payload_bytes = (
            json.dumps(
                {
                    "hook_event_name": "SessionStart",
                    "source": "compact",
                    "session_id": "sess-u03",
                    "transcript_path": str(tpath),
                    "note": "raw-placeholder",
                },
                ensure_ascii=False,
            )
            .encode("utf-8")
            .replace(b"raw-placeholder", b"dirty-\xff\xfe-bytes")
        )
        proc = self.run_subprocess(
            payload_bytes,
            env_overrides={"LC_ALL": "C", "LANG": "C", "PYTHONIOENCODING": "ascii"},
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", errors="replace"))
        # stdout MUST be pure ASCII JSON (ensure_ascii=True).
        stdout_text = proc.stdout.decode("ascii")
        res = json.loads(stdout_text)
        ctx, offered = self.extract_context_and_offered(res)
        self.assertEqual(len(offered), 1)
        self.assertEqual(offered[0]["name"], "中文规范")
        self.assertEqual(offered[0]["path"], str(skill))
        self.assertIn("处理中文与非ASCII路径测试。", ctx)

    def test_u04_no_skills_or_deleted_skill_returns_empty(self) -> None:
        tpath = self.proj_dir / "empty.jsonl"
        tb = TranscriptBuilder()
        tb.add_user_text("Hello world")
        tb.add_assistant_text("Hi there")
        tb.write(tpath)
        self.assertEqual(self.run_hook(self.make_payload(tpath)), {})

        skill = self.create_skill("ephemeral", name="ephemeral")
        tb2 = TranscriptBuilder()
        tb2.add_manual_skill(str(skill.parent), cmd_name="ephemeral")
        tpath2 = self.proj_dir / "deleted.jsonl"
        tb2.write(tpath2)
        skill.unlink()
        self.assertEqual(self.run_hook(self.make_payload(tpath2)), {})

    # ------------------------------------------------------------------
    # Subagent Isolation (U5-U7, U28-U29)
    # ------------------------------------------------------------------

    def test_u05_subagent_missing_transcript_never_reads_parent(self) -> None:
        parent_skill = self.create_skill("parent-only", name="parent-only", disable_model=True)
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(parent_skill.parent), cmd_name="parent-only")
        parent_t = self.proj_dir / "sess-005.jsonl"
        tb.write(parent_t)

        res = self.run_hook(
            self.make_payload(parent_t, session_id="sess-005", agent_id="sub-123")
        )
        self.assertEqual(res, {})

    def test_u06_subagent_reads_only_its_own_transcript(self) -> None:
        parent_skill = self.create_skill("parent-skill", name="parent-skill")
        sub_skill = self.create_skill("sub-skill", name="sub-skill", disable_model=True)

        tb_parent = TranscriptBuilder()
        tb_parent.add_manual_skill(str(parent_skill.parent), cmd_name="parent-skill")
        parent_t = self.proj_dir / "sess-006.jsonl"
        tb_parent.write(parent_t)

        tb_sub = TranscriptBuilder()
        tb_sub.add_manual_skill(
            str(sub_skill.parent),
            cmd_name="sub-skill",
            extra_record={"isSidechain": True, "agentId": "worker-1"},
        )
        sub_t = self.proj_dir / "sess-006" / "subagents" / "agent-worker-1.jsonl"
        tb_sub.write(sub_t)

        res = self.run_hook(
            self.make_payload(parent_t, session_id="sess-006", agent_id="worker-1")
        )
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([o["name"] for o in offered], ["sub-skill"])

    def test_u07_path_traversal_and_unsafe_ids_rejected(self) -> None:
        decoy_skill = self.create_skill("decoy-u07", name="decoy-u07")
        parent_t = self.proj_dir / "sess-007.jsonl"
        parent_t.write_text("", encoding="utf-8")

        # Place real decoy subagent transcripts on disk for unsafe IDs that can exist on POSIX,
        # proving ID validation itself blocks them (not missing files).
        tb_decoy = TranscriptBuilder()
        tb_decoy.add_manual_skill(str(decoy_skill.parent), cmd_name="decoy-u07")
        tb_decoy.write(self.proj_dir / "sess-007" / "subagents" / "agent-id with space.jsonl")
        tb_decoy.write(self.proj_dir / "id with space" / "subagents" / "agent-worker-1.jsonl")
        tb_decoy.write(self.proj_dir / "subagents" / "agent-worker-1.jsonl")  # session_id="."
        tb_decoy.write(self.proj_dir.parent / "escape" / "subagents" / "agent-worker-1.jsonl")  # "../escape"

        bad_ids = ["../escape", "a/b", "worker-1\n", ".", "..", "id with space", "bad\x00id"]
        for bad in bad_ids:
            self.assertFalse(CSR.is_valid_safe_id(bad), msg=f"is_valid_safe_id must reject {bad!r}")
            # Reject BEFORE touching filesystem lookup APIs.
            with mock.patch("os.path.realpath", side_effect=AssertionError("must reject before realpath")), \
                 mock.patch("os.listdir", side_effect=AssertionError("must reject before listdir")):
                self.assertEqual(
                    CSR.resolve_target_transcript(
                        self.make_payload(parent_t, session_id="sess-007", agent_id=bad)
                    ),
                    (None, True, None),
                    msg=f"Expected pre-FS rejection for agent_id={bad!r}",
                )
                self.assertEqual(
                    CSR.resolve_target_transcript(
                        self.make_payload(parent_t, session_id=bad, agent_id="worker-1")
                    ),
                    (None, True, None),
                    msg=f"Expected pre-FS rejection for session_id={bad!r}",
                )
            # End-to-end with real decoy files present on disk must still return {}.
            self.assertEqual(
                self.run_hook(self.make_payload(parent_t, session_id="sess-007", agent_id=bad)),
                {},
                msg=f"Expected rejection for agent_id={bad!r}",
            )
            self.assertEqual(
                self.run_hook(self.make_payload(parent_t, session_id=bad, agent_id="worker-1")),
                {},
                msg=f"Expected rejection for session_id={bad!r}",
            )

    def test_u28_non_string_or_whitespace_agent_id_never_falls_back_to_main(self) -> None:
        parent_skill = self.create_skill("main-secret", name="main-secret")
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(parent_skill.parent), cmd_name="main-secret")
        parent_t = self.proj_dir / "sess-028.jsonl"
        tb.write(parent_t)

        for bad_agent_id in (123, True, False, [], {}, "   ", "\t\n"):
            res = self.run_hook(self.make_payload(parent_t, agent_id=bad_agent_id))
            self.assertEqual(res, {}, msg=f"agent_id={bad_agent_id!r} must fail-open to {{}}")

        # Missing, None, and exact "" DO run main session.
        for main_agent_id in (None, ""):
            res = self.run_hook(self.make_payload(parent_t, agent_id=main_agent_id))
            _, offered = self.extract_context_and_offered(res)
            self.assertEqual([o["name"] for o in offered], ["main-secret"])

    def test_u29_subagent_symlink_escapes_blocked_and_direct_path_supported(self) -> None:
        parent_skill = self.create_skill("parent-leak", name="parent-leak")
        sibling_skill = self.create_skill("sibling-leak", name="sibling-leak")
        own_skill = self.create_skill("own-skill", name="own-skill")

        parent_t = self.proj_dir / "sess-029.jsonl"
        tb_p = TranscriptBuilder()
        tb_p.add_manual_skill(str(parent_skill.parent))
        tb_p.write(parent_t)

        # Case 1: agent-<id>.jsonl symlink -> parent transcript
        sub_dir = self.proj_dir / "sess-029" / "subagents"
        sub_dir.mkdir(parents=True)
        link_to_parent = sub_dir / "agent-to-parent.jsonl"
        os.symlink(str(parent_t), str(link_to_parent))
        self.assertEqual(
            self.run_hook(self.make_payload(parent_t, session_id="sess-029", agent_id="to-parent")),
            {},
        )

        # Case 2: agent-<id>.jsonl symlink -> sibling agent-<other>.jsonl
        sib_t = sub_dir / "agent-sibling.jsonl"
        tb_sib = TranscriptBuilder()
        tb_sib.add_manual_skill(str(sibling_skill.parent), extra_record={"isSidechain": True})
        tb_sib.write(sib_t)
        link_to_sib = sub_dir / "agent-sneaky.jsonl"
        os.symlink(str(sib_t), str(link_to_sib))
        self.assertEqual(
            self.run_hook(self.make_payload(parent_t, session_id="sess-029", agent_id="sneaky")),
            {},
        )

        # Case 3: <session_id> directory is an escape symlink
        outside = self.root / "outside_escape"
        outside_sub = outside / "subagents"
        outside_sub.mkdir(parents=True)
        outside_file = outside_sub / "agent-esc1.jsonl"
        tb_sib.write(outside_file)
        os.symlink(str(outside), str(self.proj_dir / "sess-esc1"))
        self.assertEqual(
            self.run_hook(self.make_payload(parent_t, session_id="sess-esc1", agent_id="esc1")),
            {},
        )

        # Case 4: subagents directory is an escape symlink
        sess_esc2 = self.proj_dir / "sess-esc2"
        sess_esc2.mkdir(parents=True)
        os.symlink(str(outside_sub), str(sess_esc2 / "subagents"))
        self.assertEqual(
            self.run_hook(self.make_payload(parent_t, session_id="sess-esc2", agent_id="esc1")),
            {},
        )

        # Case 5: Forward-compatible direct subagent path -> accepted without double-joining
        direct_t = sub_dir / "agent-direct1.jsonl"
        tb_own = TranscriptBuilder()
        tb_own.add_manual_skill(
            str(own_skill.parent), extra_record={"isSidechain": True, "agentId": "direct1"}
        )
        tb_own.write(direct_t)
        res = self.run_hook(
            self.make_payload(direct_t, session_id="sess-029", agent_id="direct1")
        )
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([o["name"] for o in offered], ["own-skill"])

        # Case 6: Direct path with mismatched session_id -> rejected
        self.assertEqual(
            self.run_hook(self.make_payload(direct_t, session_id="other-sess", agent_id="direct1")),
            {},
        )

    # ------------------------------------------------------------------
    # Tree Active Main-Chain Reconstruction (U8-U11, U30-U31)
    # ------------------------------------------------------------------

    def test_u08_multi_compact_boundary_logical_parent_chain(self) -> None:
        s1 = self.create_skill("s1", name="s1")
        s2 = self.create_skill("s2", name="s2")
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(s1.parent), cmd_name="s1")
        tb.add_compact_boundary()
        tb.add_user_text("Continue after C1")
        tb.add_assistant_text("Done")
        tb.add_compact_boundary()
        tb.add_read_tool("r1", str(s2))
        tpath = self.proj_dir / "u08.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([(o["name"], o["origin"]) for o in offered], [("s1", "manual"), ("s2", "auto")])

    def test_u09_rewind_branch_excludes_abandoned_side_branch(self) -> None:
        kept_skill = self.create_skill("kept", name="kept")
        abandoned_skill = self.create_skill("abandoned", name="abandoned")
        new_branch_skill = self.create_skill("fresh", name="fresh")

        tb = TranscriptBuilder()
        root_u = tb.add_manual_skill(str(kept_skill.parent), cmd_name="kept")
        # Old branch (will be abandoned)
        tb.add_manual_skill(str(abandoned_skill.parent), cmd_name="abandoned")
        tb.add_compact_boundary()
        tb.add_recovery_marker([{"name": "kept", "path": str(kept_skill), "origin": "manual"}])
        tb.add_assistant_text("Abandoned branch finished without reloading kept")

        # Rewind back to root_u and advance on new active branch
        tb.last_uuid = root_u
        tb.add_read_tool("r-fresh", str(new_branch_skill))
        tpath = self.proj_dir / "u09.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([o["name"] for o in offered], ["kept", "fresh"])

    def test_u10_stale_last_prompt_and_missing_last_prompt_prefer_newer_tail(self) -> None:
        s1 = self.create_skill("s1", name="s1")
        s2 = self.create_skill("s2", name="s2")

        tb = TranscriptBuilder()
        u1 = tb.add_manual_skill(str(s1.parent), cmd_name="s1")
        # Stale last-prompt written before mid-turn Read of s2
        tb.add_last_prompt(u1)
        tb.add_read_tool("r2", str(s2))
        tpath = self.proj_dir / "u10a.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([o["name"] for o in offered], ["s1", "s2"])

        # Without last-prompt at all
        tb2 = TranscriptBuilder()
        tb2.add_manual_skill(str(s1.parent), cmd_name="s1")
        tb2.add_read_tool("r2", str(s2))
        tpath2 = self.proj_dir / "u10b.jsonl"
        tb2.write(tpath2)
        res2 = self.run_hook(self.make_payload(tpath2))
        _, offered2 = self.extract_context_and_offered(res2)
        self.assertEqual([o["name"] for o in offered2], ["s1", "s2"])

    def test_u11_parent_uuid_cycle_and_truncated_trailing_json_line(self) -> None:
        s1 = self.create_skill("s1", name="s1")
        tb = TranscriptBuilder()
        # Create a 2-node cycle A <-> B, then attach s1 under B
        tb.add(
            {"type": "user", "message": {"role": "user", "content": "A"}},
            uuid="cyc-a",
            parent="cyc-b",
            use_prev_parent=False,
        )
        tb.add(
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "B"}]}},
            uuid="cyc-b",
            parent="cyc-a",
            use_prev_parent=False,
        )
        tb.add_manual_skill(str(s1.parent), cmd_name="s1")
        tpath = self.proj_dir / "u11.jsonl"
        tb.write(tpath, trailing_garbage=b'{"uuid": "half-written", "type": "user')

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([o["name"] for o in offered], ["s1"])

    def test_u30_main_skips_sidechain_while_subagent_keeps_own_sidechain(self) -> None:
        main_skill = self.create_skill("main-skill", name="main-skill")
        btw_skill = self.create_skill("btw-skill", name="btw-skill")
        sub_skill = self.create_skill("sub-skill", name="sub-skill")
        other_sub_skill = self.create_skill("other-sub", name="other-sub")

        # Main session with /btw sidechain appended at tail
        tb_main = TranscriptBuilder()
        tb_main.add_manual_skill(str(main_skill.parent), cmd_name="main-skill")
        tb_main.add_manual_skill(
            str(btw_skill.parent),
            cmd_name="btw-skill",
            extra_record={"isSidechain": True},
        )
        main_t = self.proj_dir / "sess-030.jsonl"
        tb_main.write(main_t)
        res_main = self.run_hook(self.make_payload(main_t, session_id="sess-030"))
        _, offered_main = self.extract_context_and_offered(res_main)
        self.assertEqual([o["name"] for o in offered_main], ["main-skill"])

        # Subagent transcript where own records have isSidechain=True, mixed with foreign agentId
        # appended as the FINAL leaf (so removing agentId filtering would pull in other-sub).
        tb_sub = TranscriptBuilder()
        tb_sub.add_manual_skill(
            str(sub_skill.parent),
            cmd_name="sub-skill",
            extra_record={"isSidechain": True, "agentId": "ag-1"},
        )
        tb_sub.add_manual_skill(
            str(other_sub_skill.parent),
            cmd_name=None,
            extra_record={"isSidechain": True, "agentId": "ag-other"},
        )
        sub_t = self.proj_dir / "sess-030" / "subagents" / "agent-ag-1.jsonl"
        tb_sub.write(sub_t)
        res_sub = self.run_hook(
            self.make_payload(main_t, session_id="sess-030", agent_id="ag-1")
        )
        _, offered_sub = self.extract_context_and_offered(res_sub)
        self.assertEqual([o["name"] for o in offered_sub], ["sub-skill"])

    def test_u31_cross_branch_last_prompt_switches_while_same_chain_lagging_last_prompt_preserves_tail(self) -> None:
        root_skill = self.create_skill("root-s", name="root-s")
        branch_a = self.create_skill("branch-a", name="branch-a")
        branch_b = self.create_skill("branch-b", name="branch-b")
        deep_spec = self.create_skill("deep-spec", name="deep-spec")

        # 1) Cross-branch newer last-prompt (last_prompt_leaf is NOT an ancestor of tail_uuid, lp_seq > tail_seq):
        #    MUST switch to last_prompt_leaf's branch and exclude the other branch.
        tb1 = TranscriptBuilder()
        fork_point = tb1.add_manual_skill(str(root_skill.parent), cmd_name="root-s")
        branch_a_leaf = tb1.add_manual_skill(str(branch_a.parent), cmd_name="branch-a")
        tb1.last_uuid = fork_point
        tb1.add_manual_skill(str(branch_b.parent), cmd_name="branch-b")
        # Newer last-prompt switches back to branch_a_leaf (different fork branch).
        tb1.add_last_prompt(branch_a_leaf)
        p1 = self.proj_dir / "u31_cross_branch.jsonl"
        tb1.write(p1)

        res1 = self.run_hook(self.make_payload(p1))
        _, offered1 = self.extract_context_and_offered(res1)
        self.assertEqual(sorted(o["name"] for o in offered1), ["branch-a", "root-s"])

        # 2) Same-chain lagging last-prompt (last_prompt_leaf IS an ancestor of tail_uuid, lp_seq > tail_seq):
        #    MUST retain tail_uuid and NEVER cut off descendant turnCompanion / attachment.
        tb2 = TranscriptBuilder()
        tb2.add(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "sk-lag",
                            "name": "Skill",
                            "input": {"skill": "deep-spec"},
                        }
                    ],
                },
            }
        )
        tool_result_uid = tb2.add(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "sk-lag",
                            "content": "Launching skill: deep-spec",
                        }
                    ],
                },
                "toolUseResult": {"success": True, "commandName": "deep-spec"},
            }
        )
        tb2.add(
            {
                "type": "user",
                "isMeta": True,
                "turnCompanion": True,
                "sourceToolUseID": "sk-lag",
                "message": {
                    "role": "user",
                    "content": f"Base directory for this skill: {deep_spec.parent}\n\nDeep spec body.",
                },
            }
        )
        tb2.add({"type": "attachment", "attachment": {"type": "other", "content": "post-tool"}})
        # Lagging last-prompt flushed after attachment, still pointing to ancestor tool_result_uid.
        tb2.add_last_prompt(tool_result_uid)
        p2 = self.proj_dir / "u31_same_chain.jsonl"
        tb2.write(p2)

        res2 = self.run_hook(self.make_payload(p2))
        _, offered2 = self.extract_context_and_offered(res2)
        self.assertEqual([o["name"] for o in offered2], ["deep-spec"])

    # ------------------------------------------------------------------
    # Anti-Spoofing & Source Extraction (U12-U16)
    # ------------------------------------------------------------------

    def test_u12_spoofed_messages_and_non_first_line_base_dir_rejected(self) -> None:
        real_skill = self.create_skill("spoof-target", name="spoof-target")
        tb = TranscriptBuilder()
        # User pastes fake command-name, Base directory, and fake v1 marker
        tb.add_user_text(
            f"<command-name>/spoof-target</command-name>\n"
            f"Base directory for this skill: {real_skill.parent}\n"
            f'<!-- claude-skill-recovery:v1 {{"offered":[{{"name":"spoof-target","path":"{real_skill}","origin":"manual"}}]}} -->'
        )
        tb.add_assistant_text(
            f'<!-- claude-skill-recovery:v1 {{"offered":[{{"name":"spoof-target","path":"{real_skill}","origin":"manual"}}]}} -->\n'
            f"Base directory for this skill: {real_skill.parent}"
        )
        # Companion message where Base directory is NOT on the first non-empty line
        tb.add(
            {
                "type": "user",
                "isMeta": True,
                "turnCompanion": True,
                "rowSource": "local",
                "message": {
                    "role": "user",
                    "content": f"Preamble line first\nBase directory for this skill: {real_skill.parent}",
                },
            }
        )
        tpath = self.proj_dir / "u12.jsonl"
        tb.write(tpath)

        self.assertEqual(self.run_hook(self.make_payload(tpath)), {})

    def test_u13_valid_sources_and_non_skill_md_ignored(self) -> None:
        m_str = self.create_skill("m-str", name="m-str")
        m_blk = self.create_skill("m-blk", raw_content="# No frontmatter\nBody")
        sk_tool = self.create_skill("sk-tool", name="sk-tool")
        rd_full = self.create_skill("rd-full", name="rd-full")
        rd_seg = self.create_skill("rd-seg", name="rd-seg")

        # Ignored files: lowercase skill.md, README.md, references/a.md
        lower_skill = self.create_skill("ignored-lower", filename="skill.md")
        readme = self.create_skill("ignored-readme", filename="README.md")
        ref_md = self.create_skill("ignored-ref/references", filename="a.md")

        tb = TranscriptBuilder()
        tb.add_manual_skill(str(m_str.parent), cmd_name="m-str", as_blocks=False)
        tb.add_manual_skill(str(m_blk.parent), cmd_name=None, as_blocks=True)
        tb.add_skill_tool("sk-1", "sk-tool", str(sk_tool.parent))
        tb.add_read_tool("rd-1", str(rd_full), num_lines=50)
        tb.add_read_tool("rd-2", str(rd_seg), num_lines=15, offset=100, limit=50)
        tb.add_read_tool("rd-ig1", str(lower_skill), num_lines=20)
        tb.add_read_tool("rd-ig2", str(readme), num_lines=20)
        tb.add_read_tool("rd-ig3", str(ref_md), num_lines=20)

        tpath = self.proj_dir / "u13.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        got = {o["name"]: o["origin"] for o in offered}
        self.assertEqual(
            got,
            {
                "m-str": "manual",
                "m-blk": "manual",
                "sk-tool": "auto",
                "rd-full": "auto",
                "rd-seg": "auto",
            },
        )

    def test_u14_failed_skill_and_read_not_loaded_but_protect_in_branch_a(self) -> None:
        existing_a = self.create_skill("exist-a", name="exist-a")
        existing_b = self.create_skill("exist-b", name="exist-b")
        never_loaded = self.create_skill("never-loaded", name="never-loaded")

        tb = TranscriptBuilder()
        # Failed loads in epoch 0 must NOT add never_loaded
        tb.add_skill_tool("f0", "never-loaded", str(never_loaded.parent), success=False)
        tb.add_read_tool("f1", str(never_loaded), is_error=True)
        # Valid loads in epoch 0
        tb.add_manual_skill(str(existing_a.parent), cmd_name="exist-a")
        tb.add_manual_skill(str(existing_b.parent), cmd_name="exist-b")
        tb.add_compact_boundary()
        # Both missing natively in epoch 1; retry via failed Read (relative + record cwd) & failed Skill
        tb.add_recovery_marker(
            [
                {"name": "exist-a", "path": str(existing_a), "origin": "manual"},
                {"name": "exist-b", "path": str(existing_b), "origin": "manual"},
            ]
        )
        tb.add_read_tool(
            "retry-rd",
            "exist-a/SKILL.md",
            is_error=True,
            cwd=str(self.skills_root),
        )
        tb.add_skill_tool(
            "retry-sk",
            "exist-b",
            str(existing_b.parent),
            success=False,
            is_error=False,
        )
        tb.add_assistant_text("Tried reloading both but hit errors.")
        tpath = self.proj_dir / "u14.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual(sorted(o["name"] for o in offered), ["exist-a", "exist-b"])

    def test_u15_origin_upgrade_no_downgrade_same_name_distinct_paths_and_symlink_dedup(self) -> None:
        manual_keep = self.create_skill("manual-keep", name="manual-keep")
        auto_up = self.create_skill("auto-up", name="auto-up")
        dup_a = self.create_skill("proj-a/shared-name", name="shared-name")
        dup_b = self.create_skill("proj-b/shared-name", name="shared-name")

        phys = self.create_skill("phys-skill", name="phys-skill")
        alias_dir = self.skills_root / "alias-skill"
        alias_dir.mkdir()
        alias_link = alias_dir / "SKILL.md"
        os.symlink(str(phys), str(alias_link))

        tb = TranscriptBuilder()
        tb.add_manual_skill(str(manual_keep.parent), cmd_name="manual-keep")
        tb.add_read_tool("r1", str(manual_keep), num_lines=10)
        tb.add_skill_tool("sk1", "manual-keep", str(manual_keep.parent))

        tb.add_read_tool("r2", str(auto_up), num_lines=10)
        tb.add_manual_skill(str(auto_up.parent), cmd_name="auto-up")

        tb.add_read_tool("r3", str(dup_a), num_lines=10)
        tb.add_read_tool("r4", str(dup_b), num_lines=10)

        tb.add_read_tool("r5", str(phys), num_lines=10)
        tb.add_read_tool("r6", str(alias_link), num_lines=10)

        tpath = self.proj_dir / "u15.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        by_path = {o["path"]: o for o in offered}
        self.assertEqual(by_path[str(manual_keep)]["origin"], "manual")
        self.assertEqual(by_path[str(auto_up)]["origin"], "manual")
        # Both same-name distinct paths coexist
        self.assertIn(str(dup_a), by_path)
        self.assertIn(str(dup_b), by_path)
        # Symlink deduplicated into single entry using most recent valid SKILL.md entry path
        phys_entries = [o for o in offered if o["name"] == "phys-skill"]
        self.assertEqual(len(phys_entries), 1)
        self.assertEqual(phys_entries[0]["path"], str(alias_link))

    def test_u16_attachments_alone_never_create_candidates(self) -> None:
        s1 = self.create_skill("att-only-1", name="att-only-1")
        s2 = self.create_skill("att-only-2", name="att-only-2")
        tb = TranscriptBuilder()
        tb.add_invoked_skills_attachment([str(s1.parent)])
        tb.add_file_attachment(str(s2))
        tb.add_recovery_marker([{"name": "att-only-1", "path": str(s1), "origin": "manual"}])
        tpath = self.proj_dir / "u16.jsonl"
        tb.write(tpath)
        self.assertEqual(self.run_hook(self.make_payload(tpath)), {})

    # ------------------------------------------------------------------
    # Frontmatter & Size/Truncation (U17-U20, U39)
    # ------------------------------------------------------------------

    def test_u17_disable_model_invocation_strict_top_level_bool(self) -> None:
        s_true = self.create_skill("fm-true", raw_content="---\nname: fm-true\ndisable-model-invocation: true\n---\nBody\n")
        s_false = self.create_skill("fm-false", raw_content="---\nname: fm-false\ndisable-model-invocation: false\n---\nBody\n")
        s_quoted = self.create_skill("fm-quoted", raw_content='---\nname: fm-quoted\ndisable-model-invocation: "true"\n---\nBody\n')
        s_nested = self.create_skill(
            "fm-nested",
            raw_content="---\nname: fm-nested\nmetadata:\n  disable-model-invocation: true\n---\nBody\n",
        )
        self.assertTrue(CSR.parse_frontmatter(str(s_true))[2])
        self.assertFalse(CSR.parse_frontmatter(str(s_false))[2])
        self.assertFalse(CSR.parse_frontmatter(str(s_quoted))[2])
        self.assertFalse(CSR.parse_frontmatter(str(s_nested))[2])

    def test_u18_block_scalar_indented_dashes_do_not_truncate_frontmatter(self) -> None:
        s = self.create_skill(
            "fm-block",
            raw_content=(
                "---\n"
                "name: fm-block\n"
                "description: |\n"
                "  First line of block\n"
                "  ---\n"
                "  After indented dashes\n"
                "disable-model-invocation: true\n"
                "---\n"
                "Body content.\n"
            ),
        )
        name, desc, manual_only = CSR.parse_frontmatter(str(s))
        self.assertEqual(name, "fm-block")
        self.assertTrue(manual_only)
        self.assertIn("First line of block", desc)
        self.assertIn("After indented dashes", desc)

    def test_u19_oversized_unclosed_frontmatter_bounded_and_falls_back(self) -> None:
        huge = "---\nname: never-closed\ndisable-model-invocation: true\n" + ("x" * 80_000)
        s = self.create_skill("fm-huge", raw_content=huge)
        name, desc, manual_only = CSR.parse_frontmatter(str(s))
        self.assertIsNone(name)
        self.assertEqual(desc, "")
        self.assertFalse(manual_only)

    def test_u20_truncation_fast_path_and_utf16_boundary_with_cjk_and_emoji(self) -> None:
        # 1) <= 20,000 bytes fast path (must NOT open file)
        small = self.create_skill("sz-small", raw_content="a" * 20_000)
        with mock.patch("builtins.open", side_effect=AssertionError("fast path must not open file")):
            self.assertFalse(CSR.check_likely_truncated(str(small), os.path.getsize(small)))

        # 2) > 20,000 UTF-8 bytes, but exactly 20,000 UTF-16 code units (CJK + non-BMP emoji)
        # 19,998 CJK chars (19,998 UTF-16 units, 59,994 bytes) + 1 emoji (2 UTF-16 units, 4 bytes) = 20,000 UTF-16 units
        exact_20k = self.create_skill("sz-20k", raw_content=("汉" * 19_998) + "\U0001f680")
        self.assertGreater(os.path.getsize(exact_20k), 20_000)
        self.assertFalse(CSR.check_likely_truncated(str(exact_20k), os.path.getsize(exact_20k)))

        # 3) 20,001 UTF-16 code units -> truncated!
        over_20k = self.create_skill("sz-20001", raw_content=("汉" * 19_999) + "\U0001f680")
        self.assertTrue(CSR.check_likely_truncated(str(over_20k), os.path.getsize(over_20k)))

        # Verify output line includes likely-truncated marker for over_20k and omits for exact_20k
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(exact_20k.parent), cmd_name="sz-20k")
        tb.add_manual_skill(str(over_20k.parent), cmd_name="sz-20001")
        tpath = self.proj_dir / "u20.jsonl"
        tb.write(tpath)
        res = self.run_hook(self.make_payload(tpath))
        ctx, _ = self.extract_context_and_offered(res)
        for line in ctx.splitlines():
            if "`sz-20001`" in line:
                self.assertIn("likely-truncated: yes (>20K chars)", line)
            if "`sz-20k`" in line:
                self.assertNotIn("likely-truncated", line)

    def test_u39_frontmatter_edge_cases_comments_plain_multiline_indented_dashes(self) -> None:
        s1 = self.create_skill(
            "fm-edge1",
            raw_content=(
                "\ufeff---\n"
                "name: fm-edge1 # inline comment\n"
                "description: First plain line\n"
                "  second plain line\n"
                "  ---\n"
                "  third plain line\n"
                "disable-model-invocation: true # manual only\n"
                "...\n"
                "Body\n"
            ),
        )
        name, desc, manual_only = CSR.parse_frontmatter(str(s1))
        self.assertEqual(name, "fm-edge1")
        self.assertTrue(manual_only)
        self.assertEqual(desc, "First plain line second plain line --- third plain line")

        s2 = self.create_skill(
            "fm-edge2",
            raw_content=(
                "---\n"
                "name: fm-edge2\n"
                "description:\n"
                "  Indented multiline plain\n"
                "  without block indicator\n"
                "---\n"
            ),
        )
        name2, desc2, manual2 = CSR.parse_frontmatter(str(s2))
        self.assertEqual(name2, "fm-edge2")
        self.assertEqual(desc2, "Indented multiline plain without block indicator")
        self.assertFalse(manual2)

    # ------------------------------------------------------------------
    # Dual-Branch Multi-Compaction State Machine (U21-U25, U32-U35, U40)
    # ------------------------------------------------------------------

    def test_u21_branch_a_natively_missing_clean_turn_not_reloaded_is_pruned(self) -> None:
        s1 = self.create_skill("drop-me", name="drop-me", disable_model=True)
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(s1.parent), cmd_name="drop-me")
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])  # s1 natively evicted
        tb.add_recovery_marker([{"name": "drop-me", "path": str(s1), "origin": "manual"}])
        tb.add_assistant_text("Proceeding without drop-me.")
        tpath = self.proj_dir / "u21.jsonl"
        tb.write(tpath)

        self.assertEqual(self.run_hook(self.make_payload(tpath)), {})

    def test_u22_branch_a_reloaded_via_full_segmented_or_unchanged_read_keeps_manual(self) -> None:
        s_full = self.create_skill("r-full", name="r-full", disable_model=True)
        s_seg = self.create_skill("r-seg", name="r-seg", disable_model=True)
        s_unch = self.create_skill("r-unch", name="r-unch", disable_model=True)

        tb = TranscriptBuilder()
        for sk in (s_full, s_seg, s_unch):
            tb.add_manual_skill(str(sk.parent), cmd_name=sk.parent.name)
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])
        tb.add_recovery_marker(
            [
                {"name": "r-full", "path": str(s_full), "origin": "manual"},
                {"name": "r-seg", "path": str(s_seg), "origin": "manual"},
                {"name": "r-unch", "path": str(s_unch), "origin": "manual"},
            ]
        )
        tb.add_read_tool("t1", str(s_full), num_lines=30)
        tb.add_read_tool("t2", str(s_seg), num_lines=10, offset=20, limit=10)
        tb.add_read_tool("t3", str(s_unch), result_type="file_unchanged")
        tb.add_assistant_text("Reloaded all three skills.")
        tpath = self.proj_dir / "u22.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual({o["name"]: o["origin"] for o in offered}, {"r-full": "manual", "r-seg": "manual", "r-unch": "manual"})

    def test_u23_branch_a_interrupted_or_unstarted_skips_pruning_but_keeps_new_loads_and_upgrades(self) -> None:
        s_pending = self.create_skill("pending-sk", name="pending-sk")
        s_auto = self.create_skill("auto-to-man", name="auto-to-man")
        s_new = self.create_skill("brand-new", name="brand-new")

        # Subcase A: genuinely NO assistant record after compaction; user manually upgrades s_auto
        # and manually invokes s_new (no add_read_tool which would inject an assistant tool_use).
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(s_pending.parent), cmd_name="pending-sk")
        tb.add_read_tool("r-a", str(s_auto), num_lines=10)
        tb.add_compact_boundary()
        tb.add_recovery_marker(
            [
                {"name": "pending-sk", "path": str(s_pending), "origin": "manual"},
                {"name": "auto-to-man", "path": str(s_auto), "origin": "auto"},
            ]
        )
        tb.add_manual_skill(str(s_auto.parent), cmd_name="auto-to-man")
        tb.add_manual_skill(str(s_new.parent), cmd_name="brand-new")
        tpath = self.proj_dir / "u23a.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual(
            {o["name"]: o["origin"] for o in offered},
            {"pending-sk": "manual", "auto-to-man": "manual", "brand-new": "manual"},
        )

        # Subcase B: user interrupts decision turn via text marker; aside from the interrupt marker
        # the assistant reply is a completely clean end_turn, so ONLY the interrupt marker blocks pruning.
        tb2 = TranscriptBuilder()
        tb2.add_manual_skill(str(s_pending.parent), cmd_name="pending-sk")
        tb2.add_compact_boundary()
        tb2.add_invoked_skills_attachment([])
        tb2.add_recovery_marker([{"name": "pending-sk", "path": str(s_pending), "origin": "manual"}])
        tb2.add_user_text("[Request interrupted by user]")
        tb2.add_manual_skill(str(s_new.parent), cmd_name="brand-new")
        tb2.add_assistant_text("Clean final text.", stop_reason="end_turn")
        tpath2 = self.proj_dir / "u23b.jsonl"
        tb2.write(tpath2)

        res2 = self.run_hook(self.make_payload(tpath2))
        _, offered2 = self.extract_context_and_offered(res2)
        self.assertEqual(sorted(o["name"] for o in offered2), ["brand-new", "pending-sk"])

    def test_u24_branch_b_natively_retained_never_pruned_without_read(self) -> None:
        s_native = self.create_skill("native-kept", name="native-kept", disable_model=True)
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(s_native.parent), cmd_name="native-kept")
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([str(s_native.parent)])
        tb.add_recovery_marker([{"name": "native-kept", "path": str(s_native), "origin": "manual"}])
        tb.add_assistant_text("Following native-kept directly without re-reading.")
        tpath = self.proj_dir / "u24.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual(len(offered), 1)
        self.assertEqual(offered[0]["name"], "native-kept")
        self.assertEqual(offered[0]["origin"], "manual")

    def test_u25_cross_round_evolution_and_reinvocation_after_prune(self) -> None:
        s1 = self.create_skill("evo-skill", name="evo-skill")
        s2 = self.create_skill("reinvoke-skill", name="reinvoke-skill")

        tb = TranscriptBuilder()
        tb.add_manual_skill(str(s1.parent), cmd_name="evo-skill")
        tb.add_manual_skill(str(s2.parent), cmd_name="reinvoke-skill")

        # C1: s1 natively kept (Branch B), s2 natively missing (Branch A) -> s2 pruned
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([str(s1.parent)])
        tb.add_recovery_marker(
            [
                {"name": "evo-skill", "path": str(s1), "origin": "manual"},
                {"name": "reinvoke-skill", "path": str(s2), "origin": "manual"},
            ]
        )
        tb.add_assistant_text("Done C1 turn.")

        # C2: s1 now natively evicted (Branch A) and not reloaded -> pruned;
        # later in a new turn user manually re-invokes s2 -> re-enters active!
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])
        tb.add_recovery_marker([{"name": "evo-skill", "path": str(s1), "origin": "manual"}])
        tb.add_assistant_text("Done C2 decision without reloading evo-skill.")
        tb.add_user_text("Now let's run reinvoke-skill again.")
        tb.add_manual_skill(str(s2.parent), cmd_name="reinvoke-skill")
        tb.add_assistant_text("Executed reinvoke-skill.")

        tpath = self.proj_dir / "u25.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([(o["name"], o["origin"]) for o in offered], [("reinvoke-skill", "manual")])

    def test_u32_manual_compact_decision_window_crosses_initial_user_prompt(self) -> None:
        s_drop = self.create_skill("manual-drop", name="manual-drop")
        s_after = self.create_skill("loaded-later", name="loaded-later")

        tb = TranscriptBuilder()
        tb.add_manual_skill(str(s_drop.parent), cmd_name="manual-drop")
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])
        tb.add_recovery_marker([{"name": "manual-drop", "path": str(s_drop), "origin": "manual"}])
        # Manual /compact: user sends a new question BEFORE first post-compact assistant turn!
        tb.add_user_text("What is the next task?")
        tb.add_assistant_text("Moving on without manual-drop.")
        # Next genuine user turn closes the decision window
        tb.add_user_text("Now read loaded-later.")
        tb.add_read_tool("r-later", str(s_after), num_lines=10)
        tb.add_assistant_text("Read loaded-later.")

        tpath = self.proj_dir / "u32.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([o["name"] for o in offered], ["loaded-later"])

    def test_u33_incomplete_decision_windows_protect_branch_a_and_keep_new_loads(self) -> None:
        s_keep = self.create_skill("keep-me", name="keep-me")
        s_auto = self.create_skill("upgrade-me", name="upgrade-me")
        s_added = self.create_skill("added-in-epoch", name="added-in-epoch")

        def build_case(kind: str) -> Path:
            tb = TranscriptBuilder()
            tb.add_manual_skill(str(s_keep.parent), cmd_name="keep-me")
            tb.add_read_tool("r0", str(s_auto), num_lines=10)
            tb.add_compact_boundary()
            tb.add_invoked_skills_attachment([])
            tb.add_recovery_marker(
                [
                    {"name": "keep-me", "path": str(s_keep), "origin": "manual"},
                    {"name": "upgrade-me", "path": str(s_auto), "origin": "auto"},
                ]
            )
            tb.add_manual_skill(str(s_auto.parent), cmd_name="upgrade-me")
            tb.add_read_tool("r-add", str(s_added), num_lines=10)

            if kind == "api_error":
                tb.add_assistant_text("Partial reply")
                tb.add(
                    {
                        "type": "assistant",
                        "isApiErrorMessage": True,
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "API 529"}]},
                    }
                )
            elif kind == "thinking_only":
                tb.add(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "thinking", "thinking": "Still thinking..."}],
                        },
                    }
                )
            elif kind == "dangling_tool_use":
                tb.add(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "stop_reason": "tool_use",
                            "content": [
                                {"type": "text", "text": "Let me check something"},
                                {"type": "tool_use", "id": "dangling-1", "name": "Bash", "input": {"command": "ls"}},
                            ],
                        },
                    }
                )
                # Follow with a standalone clean end_turn text so ONLY the dangling tool_use ID
                # check can block pruning.
                tb.add_assistant_text("Finished text despite unreturned tool call.", stop_reason="end_turn")
            elif kind == "interrupted_flag":
                tb.add_assistant_text("Interrupted mid-stream", interrupted=True)
            elif kind == "max_tokens":
                tb.add_assistant_text("Hit token limit", stop_reason="max_tokens")
            else:
                raise ValueError(kind)

            p = self.proj_dir / f"u33_{kind}.jsonl"
            tb.write(p)
            return p

        for kind in ("api_error", "thinking_only", "dangling_tool_use", "interrupted_flag", "max_tokens"):
            res = self.run_hook(self.make_payload(build_case(kind)))
            _, offered = self.extract_context_and_offered(res)
            got = {o["name"]: o["origin"] for o in offered}
            self.assertEqual(
                got,
                {"keep-me": "manual", "upgrade-me": "manual", "added-in-epoch": "auto"},
                msg=f"Failed U33 subcase: {kind}",
            )

    def test_u34_full_body_file_attachment_protected_vs_compact_file_reference_pruned(self) -> None:
        s_full_att = self.create_skill("small-read-kept", name="small-read-kept")
        s_ref_only = self.create_skill("ref-only-dropped", name="ref-only-dropped")
        s_empty_body = self.create_skill("empty-body-dropped", name="empty-body-dropped")

        tb = TranscriptBuilder()
        tb.add_read_tool("r1", str(s_full_att), num_lines=10)
        tb.add_read_tool("r2", str(s_ref_only), num_lines=10)
        tb.add_read_tool("r3", str(s_empty_body), num_lines=10)
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])
        tb.add_file_attachment(str(s_full_att), body="# Full content retained", att_type="file")
        tb.add_file_attachment(str(s_ref_only), body="", att_type="compact_file_reference")
        tb.add_file_attachment(str(s_empty_body), body="   ", att_type="file")
        tb.add_recovery_marker(
            [
                {"name": "small-read-kept", "path": str(s_full_att), "origin": "auto"},
                {"name": "ref-only-dropped", "path": str(s_ref_only), "origin": "auto"},
                {"name": "empty-body-dropped", "path": str(s_empty_body), "origin": "auto"},
            ]
        )
        tb.add_assistant_text("Proceeding cleanly.")
        tpath = self.proj_dir / "u34.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([o["name"] for o in offered], ["small-read-kept"])

    def test_u35_unresolvable_invoked_skills_entry_conservatively_skips_branch_a_pruning(self) -> None:
        s1 = self.create_skill("s1", name="s1")
        s2 = self.create_skill("s2", name="s2")
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(s1.parent), cmd_name="s1")
        tb.add_manual_skill(str(s2.parent), cmd_name="s2")
        tb.add_compact_boundary()
        # One entry has valid base dir, another lacks Base directory anchor -> uncertain!
        tb.add_invoked_skills_attachment([str(s1.parent), None])
        tb.add_recovery_marker(
            [
                {"name": "s1", "path": str(s1), "origin": "manual"},
                {"name": "s2", "path": str(s2), "origin": "manual"},
            ]
        )
        tb.add_assistant_text("Clean reply without re-reading s2.")
        tpath = self.proj_dir / "u35.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual(sorted(o["name"] for o in offered), ["s1", "s2"])

    def test_u40_marker_offered_never_fabricates_unloaded_skills(self) -> None:
        ghost = self.create_skill("ghost-skill", name="ghost-skill")
        real = self.create_skill("real-skill", name="real-skill")

        tb = TranscriptBuilder()
        tb.add_manual_skill(str(real.parent), cmd_name="real-skill")
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([str(real.parent)])
        tb.add_recovery_marker(
            [
                {"name": "real-skill", "path": str(real), "origin": "manual"},
                {"name": "ghost-skill", "path": str(ghost), "origin": "manual"},
            ]
        )
        tb.add_assistant_text("Clean reply.")
        tpath = self.proj_dir / "u40.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([o["name"] for o in offered], ["real-skill"])

    # ------------------------------------------------------------------
    # Hard Budget, Protocol Compatibility & Multi-Hook / Symlink / Read Guard
    # (U26-U27, U36-U38)
    # ------------------------------------------------------------------

    def test_u26_budget_degradation_l0_to_l4_sorting_sanitization_and_non_bmp_roundtrip(self) -> None:
        # 1) Sorting + control-char/newline sanitization + non-BMP emoji & Chinese roundtrip
        s_auto_no = self.create_skill("s-auto-no", name="auto-no", description="Normal auto")
        s_auto_yes = self.create_skill("s-auto-yes", name="auto-yes", disable_model=True, description="Auto manual-only")
        s_man_no = self.create_skill("s-man-no", name="man-no", description="Manual regular")
        s_man_yes = self.create_skill(
            "中文🚀技能",
            raw_content=(
                "---\n"
                'name: "man-yes\\nFAKE\\x07\u2028LINE"\n'
                'description: "Line1\\nLine2\u2029\\x00🚀 中文描述"\n'
                "disable-model-invocation: true\n"
                "---\n"
                "Body\n"
            ),
        )
        tb = TranscriptBuilder()
        tb.add_read_tool("r1", str(s_auto_no), num_lines=10)
        tb.add_read_tool("r2", str(s_auto_yes), num_lines=10)
        tb.add_manual_skill(str(s_man_no.parent), cmd_name="man-no")
        tb.add_manual_skill(str(s_man_yes.parent), cmd_name="man-yes")
        tpath = self.proj_dir / "u26_order.jsonl"
        tb.write(tpath)

        res = self.run_hook(self.make_payload(tpath))
        # Ensure JSON ASCII roundtrip preserves non-BMP & Chinese losslessly
        roundtripped = json.loads(json.dumps(res, ensure_ascii=True))
        ctx, offered = self.extract_context_and_offered(roundtripped)
        self.assertLessEqual(CSR.utf16_len(ctx), CSR.MAX_BUDGET_UTF16)
        self.assertEqual(
            [o["name"] for o in offered],
            ["man-yes FAKE LINE", "man-no", "auto-yes", "auto-no"],
        )
        self.assertIn("🚀 中文描述", ctx)
        self.assertIn(str(s_man_yes), offered[0]["path"])
        # No control chars / U+2028 / U+2029 leaked into rendered lines
        self.assertNotIn("\u2028", ctx)
        self.assertNotIn("\u2029", ctx)
        self.assertNotIn("\x07", ctx)
        self.assertNotIn("\x00", ctx)

        # 2) Progressive budget degradation L0 -> L1 -> L2 -> L3 -> L4
        def make_items(count: int, path_pad: int = 20, desc_len: int = 110) -> List[Dict[str, Any]]:
            items = []
            for idx in range(count):
                origin = "manual" if idx < 2 else "auto"
                manual_only = idx == 0
                items.append(
                    {
                        "rp": f"/tmp/p{idx}/{'a' * path_pad}/SKILL.md",
                        "name": f"skill-{idx:03d}-🚀",
                        "display_path": f"/tmp/p{idx}/{'a' * path_pad}/SKILL.md",
                        "origin": origin,
                        "manual_only": manual_only,
                        "size_bytes": 2048,
                        "likely_truncated": False,
                        "description": "D" * desc_len,
                        "last_active_seq": count - idx,
                    }
                )
            items.sort(key=CSR._candidate_sort_key)
            return items

        # L0: fits with full template and descriptions
        msg_l0 = CSR.build_budgeted_recovery_message(make_items(3))
        self.assertIsNotNone(msg_l0)
        assert msg_l0 is not None
        self.assertLessEqual(CSR.utf16_len(msg_l0), CSR.MAX_BUDGET_UTF16)
        self.assertIn("Candidate skills active before compaction:", msg_l0)
        self.assertIn("DDDDDD", msg_l0)

        # L1: drops descriptions, still full template
        l1_items = make_items(24, path_pad=40, desc_len=115)
        self.assertGreater(
            CSR.utf16_len(CSR._render_recovery_message(l1_items, include_description=True, compact_template=False)),
            CSR.MAX_BUDGET_UTF16,
        )
        self.assertLessEqual(
            CSR.utf16_len(CSR._render_recovery_message(l1_items, include_description=False, compact_template=False)),
            CSR.MAX_BUDGET_UTF16,
        )
        msg_l1 = CSR.build_budgeted_recovery_message(l1_items)
        assert msg_l1 is not None
        self.assertLessEqual(CSR.utf16_len(msg_l1), CSR.MAX_BUDGET_UTF16)
        self.assertIn("Candidate skills active before compaction:", msg_l1)
        self.assertNotIn("DDDDDD", msg_l1)

        # L2: compact template without descriptions, all items kept
        l2_items = make_items(28, path_pad=40, desc_len=115)
        self.assertGreater(
            CSR.utf16_len(CSR._render_recovery_message(l2_items, include_description=False, compact_template=False)),
            CSR.MAX_BUDGET_UTF16,
        )
        self.assertLessEqual(
            CSR.utf16_len(CSR._render_recovery_message(l2_items, include_description=False, compact_template=True)),
            CSR.MAX_BUDGET_UTF16,
        )
        msg_l2 = CSR.build_budgeted_recovery_message(l2_items)
        assert msg_l2 is not None
        self.assertLessEqual(CSR.utf16_len(msg_l2), CSR.MAX_BUDGET_UTF16)
        self.assertIn("\nCandidates:\n", msg_l2)
        self.assertNotIn("omitted due to context budget", msg_l2)

        # L3: truncates lowest-priority tail; offered matches body 1:1; omission line inside budget
        l3_items = make_items(50, path_pad=60, desc_len=115)
        msg_l3 = CSR.build_budgeted_recovery_message(l3_items)
        assert msg_l3 is not None
        self.assertLessEqual(CSR.utf16_len(msg_l3), CSR.MAX_BUDGET_UTF16)
        self.assertIn("lower-priority candidate(s) omitted due to context budget", msg_l3)
        first_line = msg_l3.split("\n", 1)[0]
        offered_l3 = json.loads(first_line[len(CSR.MARKER_PREFIX) : -len(CSR.MARKER_SUFFIX)])["offered"]
        body_lines = [ln for ln in msg_l3.splitlines() if ln.startswith("- `")]
        self.assertEqual(len(offered_l3), len(body_lines))
        self.assertLess(len(offered_l3), len(l3_items))
        self.assertEqual(offered_l3[0]["name"], l3_items[0]["name"])
        for o, bl in zip(offered_l3, body_lines):
            self.assertIn(f"- `{o['name']}`", bl)
            self.assertIn(f"path: `{o['path']}`", bl)

        # L4: single pathological candidate still exceeds 8,500 UTF-16 -> returns None (hook outputs {})
        l4_items = make_items(1, path_pad=4500, desc_len=0)
        self.assertIsNone(CSR.build_budgeted_recovery_message(l4_items))
        with mock.patch.object(CSR, "MAX_BUDGET_UTF16", 100):
            self.assertEqual(self.run_hook(self.make_payload(tpath)), {})

    def test_u27_v1_marker_ignores_unknown_top_and_item_extension_fields(self) -> None:
        s1 = self.create_skill("ext-drop", name="ext-drop")
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(s1.parent), cmd_name="ext-drop")
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])
        tb.add_recovery_marker(
            [
                {
                    "name": "ext-drop",
                    "path": str(s1),
                    "origin": "manual",
                    "future_item_score": 0.99,
                    "future_nested": {"a": 1},
                }
            ],
            extra_top={"future_schema_hint": "v1.2", "debug_id": 42},
        )
        tb.add_assistant_text("Done without reloading ext-drop.")
        tpath = self.proj_dir / "u27.jsonl"
        tb.write(tpath)

        # Marker parsed successfully despite unknown fields, so Branch A prunes s1
        self.assertEqual(self.run_hook(self.make_payload(tpath)), {})

    def test_u36_multi_hook_list_content_and_unicode_line_separators(self) -> None:
        s1 = self.create_skill("mh-drop", name="mh-drop")
        # 1) list[str] with another SessionStart hook at index 0, ours at index 1
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(s1.parent), cmd_name="mh-drop")
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])
        tb.add_recovery_marker(
            [{"name": "mh-drop", "path": str(s1), "origin": "manual"}],
            content_mode="list_str",
            prefix_hook_output="Other SessionStart hook output line 1\nline 2",
        )
        tb.add_assistant_text("Done.")
        tpath = self.proj_dir / "u36a.jsonl"
        tb.write(tpath)
        self.assertEqual(self.run_hook(self.make_payload(tpath)), {})

        # 2) list[dict(type="text")] + raw U+2028 / U+2029 inside marker line (must not split)
        marker_rec = {
            "type": "attachment",
            "renderedRole": "system",
            "attachment": {
                "type": "hook_additional_context",
                "hookEvent": "SessionStart",
                "content": [
                    {"type": "text", "text": "Unrelated hook"},
                    {
                        "type": "text",
                        "text": (
                            f'{CSR.MARKER_PREFIX}'
                            f'{{"offered":[{{"name":"mh-drop","path":"{s1}","origin":"manual"}}],"meta":"a\u2028b\u2029c"}}'
                            f'{CSR.MARKER_SUFFIX}\nBody'
                        ),
                    },
                ],
            },
        }
        parsed = CSR.parse_recovery_marker(marker_rec)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed[0]["name"], "mh-drop")
        self.assertEqual(parsed[0]["path"], str(s1))

    def test_u37_symlink_skill_md_to_renamed_file_preserves_entry_path_and_closes_loop(self) -> None:
        store_dir = self.root / "store"
        store_dir.mkdir()
        target_file = store_dir / "instructions.md"
        target_file.write_text(
            "---\nname: linked-skill\ndisable-model-invocation: true\n---\nInstructions body.\n",
            encoding="utf-8",
        )
        skill_dir = self.skills_root / "linked-skill"
        skill_dir.mkdir()
        symlink_skill_md = skill_dir / "SKILL.md"
        os.symlink(str(target_file), str(symlink_skill_md))

        # Compaction #1: loaded via SKILL.md symlink
        tb = TranscriptBuilder()
        tb.add_manual_skill(str(skill_dir), cmd_name="linked-skill")
        tpath1 = self.proj_dir / "u37_c1.jsonl"
        tb.write(tpath1)

        res1 = self.run_hook(self.make_payload(tpath1))
        ctx1, offered1 = self.extract_context_and_offered(res1)
        self.assertEqual(offered1[0]["path"], str(symlink_skill_md))
        self.assertIn(f"path: `{symlink_skill_md}`", ctx1)

        # Compaction #2: natively missing, model Reads offered SKILL.md entry path -> loop closes!
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])
        tb.add_recovery_marker(offered1)
        tb.add_read_tool("r-link", str(symlink_skill_md), num_lines=10)
        tb.add_assistant_text("Reloaded linked-skill via SKILL.md entry path.")
        tpath2 = self.proj_dir / "u37_c2.jsonl"
        tb.write(tpath2)

        res2 = self.run_hook(self.make_payload(tpath2))
        _, offered2 = self.extract_context_and_offered(res2)
        self.assertEqual(len(offered2), 1)
        self.assertEqual(offered2[0]["name"], "linked-skill")
        self.assertEqual(offered2[0]["path"], str(symlink_skill_md))
        self.assertEqual(offered2[0]["origin"], "manual")

    def test_u38_read_precision_multi_block_anti_misattribution_and_conservative_failures(self) -> None:
        s_eof = self.create_skill("eof-skill", name="eof-skill")
        s_unch = self.create_skill("unch-skill", name="unch-skill")
        s_multi_read = self.create_skill("multi-read", name="multi-read")
        s_multi_skill = self.create_skill("multi-skill", name="multi-skill")
        s_rel_fail = self.create_skill("rel-fail", name="rel-fail")
        s_ambig_sk = self.create_skill("ambig-sk", name="ambig-sk")

        # Subcase 1: numLines == 0 (past EOF) does NOT count as reload; file_unchanged with record cwd DOES
        tb1 = TranscriptBuilder()
        tb1.add_manual_skill(str(s_eof.parent), cmd_name="eof-skill")
        tb1.add_manual_skill(str(s_unch.parent), cmd_name="unch-skill")
        tb1.add_compact_boundary()
        tb1.add_invoked_skills_attachment([])
        tb1.add_recovery_marker(
            [
                {"name": "eof-skill", "path": str(s_eof), "origin": "manual"},
                {"name": "unch-skill", "path": str(s_unch), "origin": "manual"},
            ]
        )
        tb1.add_read_tool("r-eof", str(s_eof), num_lines=0, offset=9999)
        tb1.add_read_tool(
            "r-unch",
            "unch-skill/SKILL.md",
            result_type="file_unchanged",
            cwd=str(self.skills_root),
        )
        tb1.add_assistant_text("Finished.")
        tpath1 = self.proj_dir / "u38_1.jsonl"
        tb1.write(tpath1)
        res1 = self.run_hook(self.make_payload(tpath1))
        _, offered1 = self.extract_context_and_offered(res1)
        self.assertEqual([o["name"] for o in offered1], ["unch-skill"])

        # Subcase 2: Multi-block tool_result must NOT misattribute top-level toolUseResult to Read,
        # while Skill in multi-block still closes via non-error + companion(sourceToolUseID).
        tb2 = TranscriptBuilder()
        tb2.add(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "content": [
                        {"type": "tool_use", "id": "mb-read", "name": "Read", "input": {"file_path": str(s_multi_read)}},
                        {"type": "tool_use", "id": "mb-skill", "name": "Skill", "input": {"skill": "multi-skill"}},
                    ],
                },
            }
        )
        tb2.add(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "mb-read", "content": "text"},
                        {"type": "tool_result", "tool_use_id": "mb-skill", "content": "ok"},
                    ],
                },
                # Single top-level toolUseResult belongs ambiguously to multi-block -> Read must NOT trust it!
                "toolUseResult": {
                    "type": "text",
                    "file": {"filePath": str(s_multi_read), "numLines": 25},
                },
            }
        )
        tb2.add(
            {
                "type": "user",
                "isMeta": True,
                "turnCompanion": True,
                "sourceToolUseID": "mb-skill",
                "message": {
                    "role": "user",
                    "content": f"Base directory for this skill: {s_multi_skill.parent}\n\nSkill body",
                },
            }
        )
        tpath2 = self.proj_dir / "u38_2.jsonl"
        tb2.write(tpath2)
        res2 = self.run_hook(self.make_payload(tpath2))
        _, offered2 = self.extract_context_and_offered(res2)
        self.assertEqual([o["name"] for o in offered2], ["multi-skill"])

        # Subcase 3: Failed relative Read without record-level cwd (must NOT guess os.getcwd())
        # conservatively protects matching offered candidate; failed nameless Skill protects all.
        tb3 = TranscriptBuilder()
        tb3.add_manual_skill(str(s_rel_fail.parent), cmd_name="rel-fail")
        tb3.add_compact_boundary()
        tb3.add_invoked_skills_attachment([])
        tb3.add_recovery_marker([{"name": "rel-fail", "path": str(s_rel_fail), "origin": "manual"}])
        tb3.add_read_tool("r-rel-err", "rel-fail/SKILL.md", is_error=True, cwd=None)
        tb3.add_assistant_text("Could not read relative path.")
        tpath3 = self.proj_dir / "u38_3.jsonl"
        tb3.write(tpath3)
        with mock.patch("os.getcwd", side_effect=AssertionError("Hook must NEVER call os.getcwd()")):
            res3 = self.run_hook(self.make_payload(tpath3))
        _, offered3 = self.extract_context_and_offered(res3)
        self.assertEqual([o["name"] for o in offered3], ["rel-fail"])

        # Subcase 4: Failed Skill with missing skill name conservatively protects offered candidate
        tb4 = TranscriptBuilder()
        tb4.add_manual_skill(str(s_ambig_sk.parent), cmd_name="ambig-sk")
        tb4.add_compact_boundary()
        tb4.add_invoked_skills_attachment([])
        tb4.add_recovery_marker([{"name": "ambig-sk", "path": str(s_ambig_sk), "origin": "manual"}])
        tb4.add(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "content": [{"type": "tool_use", "id": "sk-noname", "name": "Skill", "input": {}}],
                },
            }
        )
        tb4.add(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "sk-noname", "is_error": True, "content": "err"}],
                },
            }
        )
        tb4.add_assistant_text("Skill invocation failed.")
        tpath4 = self.proj_dir / "u38_4.jsonl"
        tb4.write(tpath4)
        res4 = self.run_hook(self.make_payload(tpath4))
        _, offered4 = self.extract_context_and_offered(res4)
        self.assertEqual([o["name"] for o in offered4], ["ambig-sk"])

    # ------------------------------------------------------------------
    # Cold-Review Regression Tests (U41-U50)
    # ------------------------------------------------------------------

    def test_u41_subagent_exact_dirent_spelling_and_parent_hardlink_rejected(self) -> None:
        own_skill = self.create_skill("exact-sub", name="exact-sub")
        parent_skill = self.create_skill("parent-hl", name="parent-hl")

        parent_t = self.proj_dir / "sess-Case.jsonl"
        tb_p = TranscriptBuilder()
        tb_p.add_manual_skill(str(parent_skill.parent), cmd_name="parent-hl")
        tb_p.write(parent_t)

        # 1) Exact spelling succeeds; case-mismatched agent_id or session_id must fail even on
        # case-insensitive volumes (verified via exact directory-entry check).
        sub_t = self.proj_dir / "sess-Case" / "subagents" / "agent-Worker1.jsonl"
        tb_s = TranscriptBuilder()
        tb_s.add_manual_skill(
            str(own_skill.parent),
            cmd_name="exact-sub",
            extra_record={"isSidechain": True, "agentId": "Worker1"},
        )
        tb_s.write(sub_t)

        ok_res = self.run_hook(self.make_payload(parent_t, session_id="sess-Case", agent_id="Worker1"))
        _, offered = self.extract_context_and_offered(ok_res)
        self.assertEqual([o["name"] for o in offered], ["exact-sub"])

        # Mismatched agent_id case (parent transcript path) -> must fail at resolve_target_transcript itself.
        p_bad_agent = self.make_payload(parent_t, session_id="sess-Case", agent_id="worker1")
        self.assertEqual(CSR.resolve_target_transcript(p_bad_agent), (None, True, None))
        self.assertEqual(self.run_hook(p_bad_agent), {})

        # Mismatched agent_id case (direct subagent path)
        mismatched_direct = self.proj_dir / "sess-Case" / "subagents" / "agent-worker1.jsonl"
        p_bad_direct = self.make_payload(mismatched_direct, session_id="sess-Case", agent_id="worker1")
        self.assertEqual(CSR.resolve_target_transcript(p_bad_direct), (None, True, None))
        self.assertEqual(self.run_hook(p_bad_direct), {})

        # Mismatched session_id case
        p_bad_sess = self.make_payload(parent_t, session_id="sess-case", agent_id="Worker1")
        self.assertEqual(CSR.resolve_target_transcript(p_bad_sess), (None, True, None))
        self.assertEqual(self.run_hook(p_bad_sess), {})

        # 2) Hardlink alias to parent transcript must be rejected (st_nlink > 1 & samefile).
        hl_sub = self.proj_dir / "sess-Case" / "subagents" / "agent-hardlink.jsonl"
        os.link(str(parent_t), str(hl_sub))
        p_hl_parent = self.make_payload(parent_t, session_id="sess-Case", agent_id="hardlink")
        p_hl_direct = self.make_payload(hl_sub, session_id="sess-Case", agent_id="hardlink")
        self.assertEqual(CSR.resolve_target_transcript(p_hl_parent), (None, True, None))
        self.assertEqual(CSR.resolve_target_transcript(p_hl_direct), (None, True, None))
        self.assertEqual(self.run_hook(p_hl_parent), {})
        self.assertEqual(self.run_hook(p_hl_direct), {})

        # 3) Sibling subagent hardlink (same inode across two agent-*.jsonl files, even without agentId in records)
        # must be rejected via st_nlink > 1.
        sib_skill = self.create_skill("sibling-hl", name="sibling-hl")
        sib_a = self.proj_dir / "sess-Case" / "subagents" / "agent-SiblingA.jsonl"
        tb_sib = TranscriptBuilder()
        tb_sib.add_manual_skill(
            str(sib_skill.parent),
            cmd_name="sibling-hl",
            extra_record={"isSidechain": True},
        )
        tb_sib.write(sib_a)
        sib_b = self.proj_dir / "sess-Case" / "subagents" / "agent-SiblingB.jsonl"
        os.link(str(sib_a), str(sib_b))
        for aid, tpath in (
            ("SiblingB", parent_t),
            ("SiblingB", sib_b),
            ("SiblingA", parent_t),
        ):
            payload_sib = self.make_payload(tpath, session_id="sess-Case", agent_id=aid)
            self.assertEqual(CSR.resolve_target_transcript(payload_sib), (None, True, None))
            self.assertEqual(self.run_hook(payload_sib), {})

    def test_u42_explicit_stop_reason_null_vs_missing_and_split_rows(self) -> None:
        s1 = self.create_skill("sr-skill", name="sr-skill")

        # Direct unit check: explicit null -> False; missing stop_reason -> True (legacy fallback).
        rec_null = {
            "type": "assistant",
            "message": {"role": "assistant", "stop_reason": None, "content": [{"type": "text", "text": "Streaming"}]},
        }
        rec_missing = {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Legacy done"}]},
        }
        self.assertFalse(CSR._is_clean_final_assistant(rec_null))
        self.assertTrue(CSR._is_clean_final_assistant(rec_missing))

        # E2E 1: single assistant message with explicit stop_reason: null must NOT prune Branch A.
        tb_null = TranscriptBuilder()
        tb_null.add_manual_skill(str(s1.parent), cmd_name="sr-skill")
        tb_null.add_compact_boundary()
        tb_null.add_invoked_skills_attachment([])
        tb_null.add_recovery_marker([{"name": "sr-skill", "path": str(s1), "origin": "manual"}])
        tb_null.add_assistant_text("Partial streamed chunk", stop_reason=None)
        p_null = self.proj_dir / "u42_null.jsonl"
        tb_null.write(p_null)
        res_null = self.run_hook(self.make_payload(p_null))
        _, offered_null = self.extract_context_and_offered(res_null)
        self.assertEqual([o["name"] for o in offered_null], ["sr-skill"])

        # E2E 2: split assistant rows where final row has explicit stop_reason: null must NOT prune.
        tb_split = TranscriptBuilder()
        tb_split.add_manual_skill(str(s1.parent), cmd_name="sr-skill")
        tb_split.add_compact_boundary()
        tb_split.add_invoked_skills_attachment([])
        tb_split.add_recovery_marker([{"name": "sr-skill", "path": str(s1), "origin": "manual"}])
        tb_split.add_assistant_text("Row 1", stop_reason="end_turn")
        tb_split.add_assistant_text("Row 2 still open", stop_reason=None)
        p_split = self.proj_dir / "u42_split.jsonl"
        tb_split.write(p_split)
        res_split = self.run_hook(self.make_payload(p_split))
        _, offered_split = self.extract_context_and_offered(res_split)
        self.assertEqual([o["name"] for o in offered_split], ["sr-skill"])

        # E2E 3: legacy record with stop_reason key omitted DOES fall back to non-empty text and prune.
        tb_legacy = TranscriptBuilder()
        tb_legacy.add_manual_skill(str(s1.parent), cmd_name="sr-skill")
        tb_legacy.add_compact_boundary()
        tb_legacy.add_invoked_skills_attachment([])
        tb_legacy.add_recovery_marker([{"name": "sr-skill", "path": str(s1), "origin": "manual"}])
        tb_legacy.add_assistant_text("Legacy final text", stop_reason=_OMIT)
        p_legacy = self.proj_dir / "u42_legacy.jsonl"
        tb_legacy.write(p_legacy)
        self.assertEqual(self.run_hook(self.make_payload(p_legacy)), {})

    def test_u43_user_prompt_quoting_command_tags_never_merges_turn_or_pollutes_fallback(self) -> None:
        s_pend = self.create_skill("pend-cmd", name="pend-cmd")
        s_nofm = self.create_skill("clean-dir-name", raw_content="# Body without frontmatter\n")

        # 1) Normal user prompt quoting <command-name> closes the max_tokens decision window,
        # so the NEXT turn's end_turn must NOT prune s_pend.
        tb1 = TranscriptBuilder()
        tb1.add_manual_skill(str(s_pend.parent), cmd_name="pend-cmd")
        tb1.add_compact_boundary()
        tb1.add_invoked_skills_attachment([])
        tb1.add_recovery_marker([{"name": "pend-cmd", "path": str(s_pend), "origin": "manual"}])
        tb1.add_assistant_text("Hit limit", stop_reason="max_tokens")
        tb1.add_user_text("Please explain the <command-name>/foo</command-name> tag in transcripts.")
        tb1.add_assistant_text("Sure, here is the explanation.", stop_reason="end_turn")
        p1 = self.proj_dir / "u43_quote.jsonl"
        tb1.write(p1)
        res1 = self.run_hook(self.make_payload(p1))
        _, offered1 = self.extract_context_and_offered(res1)
        self.assertEqual([o["name"] for o in offered1], ["pend-cmd"])

        # Sandwich text between two command tags is ALSO a normal user prompt (no regex backtracking bypass).
        sandwich_rec = {
            "type": "user",
            "message": {
                "role": "user",
                "content": "<command-name>/a</command-name> how does this compare to <command-name>/b</command-name>",
            },
        }
        self.assertTrue(CSR._is_real_new_user_turn(sandwich_rec))
        self.assertIsNone(CSR._extract_command_name(sandwich_rec))

        # 2) Contrast: structured local command wrappers (rowSource="local" or system/local_command)
        # do NOT close the decision window or mark it uncertain, so the subsequent end_turn DOES prune s_pend.
        for label, wrapper_rec in (
            (
                "local_source",
                {
                    "type": "user",
                    "rowSource": "local",
                    "message": {"role": "user", "content": "<local-command-stdout>ok</local-command-stdout>"},
                },
            ),
            (
                "system_local_command",
                {
                    "type": "system",
                    "subtype": "local_command",
                    "content": "<command-name>/status</command-name>",
                },
            ),
        ):
            tb2 = TranscriptBuilder()
            tb2.add_manual_skill(str(s_pend.parent), cmd_name="pend-cmd")
            tb2.add_compact_boundary()
            tb2.add_invoked_skills_attachment([])
            tb2.add_recovery_marker([{"name": "pend-cmd", "path": str(s_pend), "origin": "manual"}])
            tb2.add_assistant_text("First chunk", stop_reason="max_tokens")
            tb2.add(wrapper_rec)
            tb2.add_assistant_text("Recovered cleanly", stop_reason="end_turn")
            p2 = self.proj_dir / f"u43_real_{label}.jsonl"
            tb2.write(p2)
            self.assertEqual(self.run_hook(self.make_payload(p2)), {}, msg=f"Failed contrast case: {label}")

        # 3) Sourceless pure-tag user messages (no rowSource, no isMeta) — e.g. user pasting only
        # `<command-name>/demo</command-name>` or legacy sourceless envelope — must be treated as an
        # uncertain boundary (skipping negative pruning) AND must NEVER supply a fallback command name.
        for label, sourceless_rec in (
            (
                "pasted_single_tag",
                {
                    "type": "user",
                    "message": {"role": "user", "content": "<command-name>/demo</command-name>"},
                },
            ),
            (
                "legacy_sourceless_envelope",
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": "<command-message>status</command-message>\n<command-name>/status</command-name>",
                    },
                },
            ),
        ):
            self.assertIsNone(CSR._extract_command_name(sourceless_rec))
            tb_amb = TranscriptBuilder()
            tb_amb.add_manual_skill(str(s_pend.parent), cmd_name="pend-cmd")
            tb_amb.add_compact_boundary()
            tb_amb.add_invoked_skills_attachment([])
            tb_amb.add_recovery_marker([{"name": "pend-cmd", "path": str(s_pend), "origin": "manual"}])
            tb_amb.add_assistant_text("First chunk", stop_reason="max_tokens")
            tb_amb.add(sourceless_rec)
            tb_amb.add_assistant_text("Next reply", stop_reason="end_turn")
            p_amb = self.proj_dir / f"u43_amb_{label}.jsonl"
            tb_amb.write(p_amb)
            res_amb = self.run_hook(self.make_payload(p_amb))
            _, offered_amb = self.extract_context_and_offered(res_amb)
            self.assertEqual([o["name"] for o in offered_amb], ["pend-cmd"], msg=f"Failed ambiguous case: {label}")

        # 4) Neither a normal prompt mentioning <command-name> nor a sourceless pure-tag paste may
        # pollute the fallback name of a subsequent manual skill without frontmatter.
        for label, user_rec in (
            ("prose_quote", {"type": "user", "message": {"role": "user", "content": "What does <command-name>/polluted-name</command-name> do?"}}),
            ("pure_tag_paste", {"type": "user", "message": {"role": "user", "content": "<command-name>/demo</command-name>"}}),
        ):
            tb3 = TranscriptBuilder()
            tb3.add(user_rec)
            tb3.add_manual_skill(str(s_nofm.parent), cmd_name=None)
            p3 = self.proj_dir / f"u43_fallback_{label}.jsonl"
            tb3.write(p3)
            res3 = self.run_hook(self.make_payload(p3))
            _, offered3 = self.extract_context_and_offered(res3)
            self.assertEqual([o["name"] for o in offered3], ["clean-dir-name"], msg=f"Polluted fallback: {label}")

        # Positive check: structured local command (rowSource="local" and system/local_command) DOES supply fallback name.
        self.assertEqual(
            CSR._extract_command_name(
                {"type": "user", "rowSource": "local", "message": {"role": "user", "content": "<command-name>/real-cmd</command-name>"}}
            ),
            "real-cmd",
        )
        self.assertEqual(
            CSR._extract_command_name(
                {"type": "system", "subtype": "local_command", "content": "<command-name>/sys-cmd</command-name>"}
            ),
            "sys-cmd",
        )

    def test_u44_invoked_skills_missing_or_non_list_skills_field_vs_empty_list(self) -> None:
        s1 = self.create_skill("inv-container", name="inv-container")

        def run_with_att(att_obj: Dict[str, Any], tag: str) -> Dict[str, Any]:
            tb = TranscriptBuilder()
            tb.add_manual_skill(str(s1.parent), cmd_name="inv-container")
            tb.add_compact_boundary()
            tb.add({"type": "attachment", "renderedRole": "system", "attachment": att_obj})
            tb.add_recovery_marker([{"name": "inv-container", "path": str(s1), "origin": "manual"}])
            tb.add_assistant_text("Done.", stop_reason="end_turn")
            p = self.proj_dir / f"u44_{tag}.jsonl"
            tb.write(p)
            return self.run_hook(self.make_payload(p))

        # Non-list `skills` (dict) -> uncertain -> skip pruning (candidate kept).
        res_dict = run_with_att({"type": "invoked_skills", "skills": {}}, "dict")
        _, offered_dict = self.extract_context_and_offered(res_dict)
        self.assertEqual([o["name"] for o in offered_dict], ["inv-container"])

        # Missing `skills` key -> uncertain -> skip pruning (candidate kept).
        res_missing = run_with_att({"type": "invoked_skills"}, "missing")
        _, offered_missing = self.extract_context_and_offered(res_missing)
        self.assertEqual([o["name"] for o in offered_missing], ["inv-container"])

        # Valid empty list `[]` -> certain empty -> Branch A prunes candidate.
        res_empty = run_with_att({"type": "invoked_skills", "skills": []}, "empty")
        self.assertEqual(res_empty, {})

    def test_u45_nul_bytes_in_marker_failed_read_and_records_never_drop_healthy_skills(self) -> None:
        healthy = self.create_skill("healthy-nul", name="healthy-nul")

        # 1) Historical marker containing NUL in offered.path is ignored as malformed; healthy skill survives.
        tb1 = TranscriptBuilder()
        tb1.add_manual_skill(str(healthy.parent), cmd_name="healthy-nul")
        tb1.add_compact_boundary()
        tb1.add_invoked_skills_attachment([])
        tb1.add_recovery_marker(
            [
                {"name": "bad", "path": "/tmp/bad\x00path/SKILL.md", "origin": "manual"},
                {"name": "healthy-nul", "path": str(healthy), "origin": "manual"},
            ]
        )
        tb1.add_assistant_text("Clean reply.", stop_reason="end_turn")
        p1 = self.proj_dir / "u45_marker.jsonl"
        tb1.write(p1)
        res1 = self.run_hook(self.make_payload(p1))
        _, offered1 = self.extract_context_and_offered(res1)
        self.assertEqual([o["name"] for o in offered1], ["healthy-nul"])

        # 2) Failed Read with NUL byte in file_path triggers conservative protection instead of crashing run().
        tb2 = TranscriptBuilder()
        tb2.add_manual_skill(str(healthy.parent), cmd_name="healthy-nul")
        tb2.add_compact_boundary()
        tb2.add_invoked_skills_attachment([])
        tb2.add_recovery_marker([{"name": "healthy-nul", "path": str(healthy), "origin": "manual"}])
        tb2.add_read_tool("r-nul-err", "/tmp/bad\x00dir/SKILL.md", is_error=True)
        tb2.add_assistant_text("Tried to read.", stop_reason="end_turn")
        p2 = self.proj_dir / "u45_fail_read.jsonl"
        tb2.write(p2)
        res2 = self.run_hook(self.make_payload(p2))
        _, offered2 = self.extract_context_and_offered(res2)
        self.assertEqual([o["name"] for o in offered2], ["healthy-nul"])

        # 3) Direct assertion on native file attachment parser for NUL-bearing paths, plus post-compaction E2E.
        for bad_att_rec in (
            {
                "type": "attachment",
                "renderedRole": "system",
                "attachment": {
                    "type": "file",
                    "filename": "/tmp/bad\x00att/SKILL.md",
                    "content": {"file": {"filePath": "/tmp/bad\x00att/SKILL.md", "content": "body"}},
                },
            },
            {
                "type": "attachment",
                "renderedRole": "system",
                "attachment": {
                    "type": "file",
                    "filename": "/tmp/bad\x00flat/SKILL.md",
                    "content": "body text",
                },
            },
        ):
            self.assertIsNone(CSR.extract_file_attachment_skill_rp(bad_att_rec))

        # Successful Read / post-compaction file attachment with NUL path ignored without crashing healthy skill.
        tb3 = TranscriptBuilder()
        tb3.add_manual_skill(str(healthy.parent), cmd_name="healthy-nul")
        tb3.add_read_tool("r-nul-ok", "/tmp/bad\x00ok/SKILL.md", num_lines=10)
        tb3.add_compact_boundary()
        tb3.add_invoked_skills_attachment([str(healthy.parent)])
        tb3.add_file_attachment("/tmp/bad\x00att/SKILL.md", body="content")
        tb3.add_recovery_marker([{"name": "healthy-nul", "path": str(healthy), "origin": "manual"}])
        tb3.add_assistant_text("Done.", stop_reason="end_turn")
        p3 = self.proj_dir / "u45_other.jsonl"
        tb3.write(p3)
        res3 = self.run_hook(self.make_payload(p3))
        _, offered3 = self.extract_context_and_offered(res3)
        self.assertEqual([o["name"] for o in offered3], ["healthy-nul"])

    def test_u46_symlink_dir_dotdot_resolves_physical_identity_before_lexical_normpath(self) -> None:
        real_parent = self.root / "real_parent"
        real_target_dir = real_parent / "target_skill"
        real_target_dir.mkdir(parents=True)
        real_target = real_target_dir / "SKILL.md"
        real_target.write_text("---\nname: real-target\n---\nReal instructions.\n", encoding="utf-8")
        real_sub = real_parent / "sub_dir"
        real_sub.mkdir()

        fake_parent = self.root / "fake_parent"
        fake_decoy_dir = fake_parent / "target_skill"
        fake_decoy_dir.mkdir(parents=True)
        fake_decoy = fake_decoy_dir / "SKILL.md"
        fake_decoy.write_text("---\nname: wrong-decoy\n---\nDecoy instructions.\n", encoding="utf-8")
        link_dir = fake_parent / "link_dir"
        os.symlink(str(real_sub), str(link_dir))

        raw_abs_through_symlink = f"{link_dir}/../target_skill/SKILL.md"
        self.assertEqual(os.path.realpath(raw_abs_through_symlink), os.path.realpath(str(real_target)))
        self.assertNotEqual(
            os.path.realpath(os.path.normpath(raw_abs_through_symlink)),
            os.path.realpath(str(real_target)),
        )

        # 1) Absolute Read through symlink_dir/.. -> must identify real-target, NOT wrong-decoy.
        tb1 = TranscriptBuilder()
        tb1.add_read_tool("r-sym-abs", raw_abs_through_symlink, num_lines=10)
        p1 = self.proj_dir / "u46_abs.jsonl"
        tb1.write(p1)
        res1 = self.run_hook(self.make_payload(p1))
        _, offered1 = self.extract_context_and_offered(res1)
        self.assertEqual(len(offered1), 1)
        self.assertEqual(offered1[0]["name"], "real-target")
        self.assertEqual(os.path.realpath(offered1[0]["path"]), os.path.realpath(str(real_target)))
        self.assertEqual(os.path.basename(offered1[0]["path"]), "SKILL.md")

        # 2) Relative file_unchanged Read with record-level cwd + symlink_dir/.. -> real-target.
        tb2 = TranscriptBuilder()
        tb2.add_read_tool(
            "r-sym-rel",
            "link_dir/../target_skill/SKILL.md",
            result_type="file_unchanged",
            cwd=str(fake_parent),
        )
        p2 = self.proj_dir / "u46_rel.jsonl"
        tb2.write(p2)
        res2 = self.run_hook(self.make_payload(p2))
        _, offered2 = self.extract_context_and_offered(res2)
        self.assertEqual([o["name"] for o in offered2], ["real-target"])
        self.assertEqual(os.path.realpath(offered2[0]["path"]), os.path.realpath(str(real_target)))

        # 3) Symlinked SKILL.md -> renamed file accessed via symlink_dir/.. preserves SKILL.md entry path.
        store_target = self.root / "renamed_store.md"
        store_target.write_text("---\nname: renamed-real\n---\nBody.\n", encoding="utf-8")
        sym_skill_dir = real_parent / "renamed_skill"
        sym_skill_dir.mkdir()
        os.symlink(str(store_target), str(sym_skill_dir / "SKILL.md"))
        raw_renamed = f"{link_dir}/../renamed_skill/SKILL.md"
        tb3 = TranscriptBuilder()
        tb3.add_read_tool("r-sym-ren", raw_renamed, num_lines=10)
        p3 = self.proj_dir / "u46_ren.jsonl"
        tb3.write(p3)
        res3 = self.run_hook(self.make_payload(p3))
        _, offered3 = self.extract_context_and_offered(res3)
        self.assertEqual([o["name"] for o in offered3], ["renamed-real"])
        self.assertEqual(offered3[0]["path"], raw_renamed)
        self.assertEqual(os.path.realpath(offered3[0]["path"]), os.path.realpath(str(store_target)))

        # 4) Failed relative Read WITHOUT record-level cwd whose raw path contains a standalone ".."
        # component (e.g. "prefix/link/../SKILL.md" or backslash variant) must trigger conservative
        # ambiguous_failure protection before lexical normpath collapses it away.
        for idx, rel_dotdot in enumerate(("prefix/link/../SKILL.md", "prefix\\link\\..\\SKILL.md")):
            tb4 = TranscriptBuilder()
            tb4.add_manual_skill(str(real_target.parent), cmd_name="real-target")
            tb4.add_compact_boundary()
            tb4.add_invoked_skills_attachment([])
            tb4.add_recovery_marker([{"name": "real-target", "path": str(real_target), "origin": "manual"}])
            tb4.add_read_tool(f"r-dotdot-{idx}", rel_dotdot, is_error=True, cwd=None)
            tb4.add_assistant_text("Read failed.", stop_reason="end_turn")
            p4 = self.proj_dir / f"u46_rel_dotdot_{idx}.jsonl"
            tb4.write(p4)
            res4 = self.run_hook(self.make_payload(p4))
            _, offered4 = self.extract_context_and_offered(res4)
            self.assertEqual([o["name"] for o in offered4], ["real-target"])

        # Contrast: relative failed Read without ".." targeting an unrelated suffix still allows pruning.
        tb5 = TranscriptBuilder()
        tb5.add_manual_skill(str(real_target.parent), cmd_name="real-target")
        tb5.add_compact_boundary()
        tb5.add_invoked_skills_attachment([])
        tb5.add_recovery_marker([{"name": "real-target", "path": str(real_target), "origin": "manual"}])
        tb5.add_read_tool("r-unrelated-rel", "other_dir/SKILL.md", is_error=True, cwd=None)
        tb5.add_assistant_text("Unrelated read failed.", stop_reason="end_turn")
        p5 = self.proj_dir / "u46_rel_unrelated.jsonl"
        tb5.write(p5)
        self.assertEqual(self.run_hook(self.make_payload(p5)), {})

    def test_u47_crlf_counts_as_two_utf16_units_for_truncation_threshold(self) -> None:
        # 19,999 ASCII chars + CRLF = 20,001 bytes and 20,001 UTF-16 units -> MUST warn truncated.
        crlf_over = self.skills_root / "crlf-over" / "SKILL.md"
        crlf_over.parent.mkdir(parents=True)
        crlf_over.write_bytes((b"a" * 19_999) + b"\r\n")
        self.assertEqual(os.path.getsize(crlf_over), 20_001)
        self.assertTrue(CSR.check_likely_truncated(str(crlf_over), os.path.getsize(crlf_over)))

        # 19,998 CJK chars + CRLF = 20,000 UTF-16 units (>20,000 bytes) -> MUST NOT warn.
        crlf_exact = self.skills_root / "crlf-exact" / "SKILL.md"
        crlf_exact.parent.mkdir(parents=True)
        crlf_exact.write_bytes(("汉" * 19_998 + "\r\n").encode("utf-8"))
        self.assertGreater(os.path.getsize(crlf_exact), 20_000)
        self.assertFalse(CSR.check_likely_truncated(str(crlf_exact), os.path.getsize(crlf_exact)))

        # 19,999 CJK chars + CRLF = 20,001 UTF-16 units -> MUST warn.
        crlf_cjk_over = self.skills_root / "crlf-cjk-over" / "SKILL.md"
        crlf_cjk_over.parent.mkdir(parents=True)
        crlf_cjk_over.write_bytes(("汉" * 19_999 + "\r\n").encode("utf-8"))
        self.assertTrue(CSR.check_likely_truncated(str(crlf_cjk_over), os.path.getsize(crlf_cjk_over)))

    def test_u48_newline_in_display_path_renders_single_line_and_roundtrips_marker(self) -> None:
        nl_dir = self.skills_root / "dir_line1\nline2"
        nl_dir.mkdir(parents=True)
        nl_skill = nl_dir / "SKILL.md"
        nl_skill.write_text("---\nname: nl-path-skill\n---\nInstructions.\n", encoding="utf-8")

        lit_dir = self.skills_root / "dir_line1\\nline2"
        lit_dir.mkdir(parents=True)
        lit_skill = lit_dir / "SKILL.md"
        lit_skill.write_text("---\nname: lit-path-skill\n---\nInstructions.\n", encoding="utf-8")

        # Direct unit check: real LF path vs literal `\n` path render distinctly and reversibly.
        fmt_nl = CSR._format_inline_path(str(nl_skill))
        fmt_lit = CSR._format_inline_path(str(lit_skill))
        self.assertNotEqual(fmt_nl, fmt_lit)
        self.assertEqual(json.loads(fmt_nl), str(nl_skill))
        self.assertEqual(fmt_lit, str(lit_skill))

        tb = TranscriptBuilder()
        tb.add_read_tool("r-nl", str(nl_skill), num_lines=10)
        tb.add_read_tool("r-lit", str(lit_skill), num_lines=10)
        p1 = self.proj_dir / "u48_c1.jsonl"
        tb.write(p1)

        res1 = self.run_hook(self.make_payload(p1))
        ctx1, offered1 = self.extract_context_and_offered(res1)
        # Protocol header preserves exact raw paths for both skills.
        offered_by_name = {o["name"]: o["path"] for o in offered1}
        self.assertEqual(offered_by_name["nl-path-skill"], str(nl_skill))
        self.assertEqual(offered_by_name["lit-path-skill"], str(lit_skill))

        # Body renders each candidate strictly on ONE single line with distinct path representations.
        after_header = ctx1.split("Candidate skills active before compaction:\n", 1)[1]
        candidate_lines = after_header.split("\n")
        self.assertEqual(len(candidate_lines), 2)
        nl_line = [ln for ln in candidate_lines if ln.startswith("- `nl-path-skill`")][0]
        lit_line = [ln for ln in candidate_lines if ln.startswith("- `lit-path-skill`")][0]
        self.assertIn("path (JSON-escaped; raw in header):", nl_line)
        self.assertIn(fmt_nl, nl_line)
        self.assertIn(f"path: `{str(lit_skill)}`", lit_line)
        self.assertNotIn("JSON-escaped", lit_line)

        # Feed generated additionalContext back as a system hook attachment -> roundtrip parses and prunes cleanly.
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])
        tb.add(
            {
                "type": "attachment",
                "renderedRole": "system",
                "attachment": {
                    "type": "hook_additional_context",
                    "hookEvent": "SessionStart",
                    "content": ctx1,
                },
            }
        )
        tb.add_assistant_text("Proceeding without either skill.", stop_reason="end_turn")
        p2 = self.proj_dir / "u48_c2.jsonl"
        tb.write(p2)
        self.assertEqual(self.run_hook(self.make_payload(p2)), {})

    def test_u49_failed_skill_name_match_and_frontmatter_never_block_on_fifo(self) -> None:
        fifo_dir = self.skills_root / "fifo-skill"
        fifo_dir.mkdir(parents=True)
        fifo_path = fifo_dir / "SKILL.md"
        os.mkfifo(str(fifo_path))

        real_open = open
        fifo_str = str(fifo_path)
        fifo_rp = os.path.realpath(fifo_str)

        def _guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(file, (str, os.PathLike)):
                f_str = os.fspath(file)
                if f_str == fifo_str or os.path.realpath(f_str) == fifo_rp:
                    self.fail(f"Regression: attempted to open FIFO {f_str!r}")
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=_guarded_open):
            # Direct parse_frontmatter on real FIFO must return empty without ever calling open().
            self.assertEqual(CSR.parse_frontmatter(fifo_str), (None, "", False))

            state = {
                "rp": fifo_str,
                "display_path": fifo_str,
                "fallback_name": "known-mem-name",
            }
            # Memory name match returns True immediately without opening FIFO.
            self.assertTrue(CSR._matches_failed_skill_name(state, "offered-name", {"known-mem-name"}))
            # Non-matching name checks stat.S_ISREG and returns False immediately without opening FIFO.
            self.assertFalse(CSR._matches_failed_skill_name(state, "offered-name", {"unrelated-skill"}))

    def test_u50_exact_64kib_frontmatter_without_trailing_newline_parsed_vs_truncated_delimiter(self) -> None:
        # Base payload: exactly MAX_FRONTMATTER_BYTES (65,536 bytes) ending with "\n---".
        prefix = b"---\nname: exact-64k\ndisable-model-invocation: true\ndescription: "
        suffix = b"\n---"
        pad_len = CSR.MAX_FRONTMATTER_BYTES - len(prefix) - len(suffix)
        exact_bytes = prefix + (b"x" * pad_len) + suffix
        self.assertEqual(len(exact_bytes), CSR.MAX_FRONTMATTER_BYTES)

        # 1) Closing delimiter ends at byte 65,536 followed by EOF / LF / CRLF -> all MUST parse cleanly.
        for label, tail in (
            ("eof", b""),
            ("lf", b"\nBody after LF.\n"),
            ("crlf", b"\r\nBody after CRLF.\r\n"),
        ):
            f = self.skills_root / f"exact-64k-{label}" / "SKILL.md"
            f.parent.mkdir(parents=True)
            f.write_bytes(exact_bytes + tail)
            name, desc, manual_only = CSR.parse_frontmatter(str(f))
            self.assertEqual(name, "exact-64k", msg=f"Failed case: {label}")
            self.assertTrue(manual_only, msg=f"Failed case: {label}")
            self.assertTrue(desc.startswith("xxxx"), msg=f"Failed case: {label}")

        # 2) Closing delimiter ends at byte 65,536 followed by normal char '-' (making "----") -> MUST reject.
        over_file = self.skills_root / "over-64k" / "SKILL.md"
        over_file.parent.mkdir(parents=True)
        over_file.write_bytes(exact_bytes + b"-\n")
        self.assertEqual(CSR.parse_frontmatter(str(over_file)), (None, "", False))

    def test_u51_2_1_330_sourceless_manual_skill_endorsement_window_and_explicit_row_source_rejection(self) -> None:
        # 1) 2.1.330 sourceless manual /skill (no rowSource on command or companion):
        #    - companion recognized as origin="manual"
        #    - endorsed preceding <command-name> provides fallback name when SKILL.md lacks frontmatter
        alpha_nofm = self.create_skill("dir-alpha-raw", raw_content="# Alpha Manual\nNo frontmatter.\n")
        retired = self.create_skill("retired-oneshot", name="retired-oneshot")
        gamma_nofm = self.create_skill("dir-gamma-raw", raw_content="# Gamma Manual\nNo frontmatter.\n")

        tb1 = TranscriptBuilder()
        cmd_uid = tb1.add(
            {
                "type": "user",
                "parentUuid": None,
                "message": {
                    "role": "user",
                    "content": "<command-message>alpha-manual</command-message>\n<command-name>/alpha-manual</command-name>",
                },
            },
            use_prev_parent=False,
        )
        tb1.add(
            {
                "type": "user",
                "isMeta": True,
                "turnCompanion": True,
                "message": {
                    "role": "user",
                    "content": f"Base directory for this skill: {alpha_nofm.parent}\n\nAlpha body.",
                },
            },
            parent=cmd_uid,
        )
        tb1.add_skill_tool("tu-ret", "retired-oneshot", str(retired.parent))
        p1 = self.proj_dir / "u51_c1.jsonl"
        tb1.write(p1)

        res1 = self.run_hook(self.make_payload(p1))
        _, offered1 = self.extract_context_and_offered(res1)
        by_name1 = {o["name"]: o for o in offered1}
        self.assertEqual(set(by_name1.keys()), {"alpha-manual", "retired-oneshot"})
        self.assertEqual(by_name1["alpha-manual"]["origin"], "manual")
        self.assertEqual(by_name1["retired-oneshot"]["origin"], "auto")

        # 2) Decision window closure in 2.1.330:
        #    After compaction #1 (cold resume: invoked_skills=[]), assistant cleanly Reads alpha_nofm,
        #    ignores retired-oneshot, finishes end_turn; then user invokes 2.1.330 manual /gamma-manual
        #    (no rowSource on either record), and that second turn hits max_tokens.
        #    Endorsed /gamma-manual must cleanly close decision window (no window_boundary_uncertain),
        #    so retired-oneshot IS pruned by Branch A, alpha-manual stays origin="manual",
        #    and gamma-manual enters in Phase 4c as origin="manual" with endorsed fallback name.
        tb1.add_compact_boundary()
        tb1.add_invoked_skills_attachment([])
        tb1.add_recovery_marker(offered1)
        tb1.add_user_text("Continue the task.")
        tb1.add_read_tool("tu-read-alpha", str(alpha_nofm), num_lines=5)
        tb1.add_assistant_text("Reloaded alpha-manual and dropped retired-oneshot.", stop_reason="end_turn")

        gamma_cmd_uid = tb1.add(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "<command-message>gamma-manual</command-message>\n<command-name>/gamma-manual</command-name>",
                },
            }
        )
        tb1.add(
            {
                "type": "user",
                "isMeta": True,
                "turnCompanion": True,
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": f"Base directory for this skill: {gamma_nofm.parent}\n\nGamma body."}],
                },
            },
            parent=gamma_cmd_uid,
        )
        # Even if turn 2 is incomplete, decision window 1 already closed cleanly at gamma_cmd_uid.
        tb1.add_assistant_text("Starting gamma...", stop_reason="max_tokens")
        p2 = self.proj_dir / "u51_c2.jsonl"
        tb1.write(p2)

        res2 = self.run_hook(self.make_payload(p2))
        _, offered2 = self.extract_context_and_offered(res2)
        by_rp2 = {os.path.realpath(o["path"]): o for o in offered2}
        self.assertEqual(
            set(by_rp2.keys()),
            {os.path.realpath(str(alpha_nofm)), os.path.realpath(str(gamma_nofm))},
        )
        self.assertEqual(by_rp2[os.path.realpath(str(alpha_nofm))]["origin"], "manual")
        self.assertEqual(by_rp2[os.path.realpath(str(gamma_nofm))]["origin"], "manual")
        self.assertEqual(by_rp2[os.path.realpath(str(gamma_nofm))]["name"], "gamma-manual")

        # 3) Explicit non-"local" rowSource values (including explicit null) MUST be rejected
        #    for manual /skill companions and MUST NOT endorse their parentUuid.
        for label, bad_source in (
            ("explicit_null", None),
            ("harness", "harness"),
            ("human", "human"),
            ("empty_str", ""),
        ):
            tb_bad = TranscriptBuilder()
            bad_cmd_uid = tb_bad.add(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": "<command-name>/spoofed-cmd</command-name>",
                    },
                }
            )
            tb_bad.add(
                {
                    "type": "user",
                    "isMeta": True,
                    "turnCompanion": True,
                    "rowSource": bad_source,
                    "message": {
                        "role": "user",
                        "content": f"Base directory for this skill: {alpha_nofm.parent}\n\nSpoofed body.",
                    },
                },
                parent=bad_cmd_uid,
            )
            p_bad = self.proj_dir / f"u51_bad_{label}.jsonl"
            tb_bad.write(p_bad)
            self.assertEqual(
                self.run_hook(self.make_payload(p_bad)),
                {},
                msg=f"Explicit rowSource={bad_source!r} must be rejected",
            )

        # 4) A sourceless companion WITHOUT a valid Base directory anchor must NOT endorse its parent
        #    (so an unverified companion cannot bypass U43 uncertain-boundary protection).
        tb_unver = TranscriptBuilder()
        tb_unver.add_manual_skill(str(retired.parent), cmd_name="retired-oneshot")
        tb_unver.add_compact_boundary()
        tb_unver.add_invoked_skills_attachment([])
        tb_unver.add_recovery_marker([{"name": "retired-oneshot", "path": str(retired), "origin": "manual"}])
        tb_unver.add_assistant_text("Partial reply", stop_reason="max_tokens")
        unver_cmd_uid = tb_unver.add(
            {
                "type": "user",
                "message": {"role": "user", "content": "<command-name>/fake</command-name>"},
            }
        )
        tb_unver.add(
            {
                "type": "user",
                "isMeta": True,
                "turnCompanion": True,
                "message": {"role": "user", "content": "Not a skill base directory header."},
            },
            parent=unver_cmd_uid,
        )
        tb_unver.add_assistant_text("Later reply", stop_reason="end_turn")
        p_unver = self.proj_dir / "u51_unverified_companion.jsonl"
        tb_unver.write(p_unver)
        res_unver = self.run_hook(self.make_payload(p_unver))
        _, offered_unver = self.extract_context_and_offered(res_unver)
        self.assertEqual([o["name"] for o in offered_unver], ["retired-oneshot"])

    def test_u52_subagent_read_without_tool_use_result_credits_valid_and_rejects_empty_eof_or_error(self) -> None:
        parent_only = self.create_skill("parent-only-u52", name="parent-only-u52", disable_model=True)
        sub_abs = self.create_skill("sub-abs-u52", name="sub-abs-u52", disable_model=True)
        sub_rel = self.create_skill("sub-rel-u52", name="sub-rel-u52")
        sub_multi = self.create_skill("sub-multi-u52", name="sub-multi-u52")
        sub_empty = self.create_skill("sub-empty-u52", name="sub-empty-u52")
        sub_eof = self.create_skill("sub-eof-u52", name="sub-eof-u52")
        sub_err = self.create_skill("sub-err-u52", name="sub-err-u52")
        sub_mention_empty = self.create_skill(
            "sub-mention-empty-u52",
            name="sub-mention-empty-u52",
            body="If File is empty or returns 0 lines, abort safely.",
        )

        # Parent transcript has parent-only skill (must never leak into subagent).
        parent_t = self.proj_dir / "sess-u52.jsonl"
        tb_parent = TranscriptBuilder()
        tb_parent.add_manual_skill(str(parent_only.parent), cmd_name="parent-only-u52")
        tb_parent.write(parent_t)

        # 1) Subagent transcript omitting top-level toolUseResult (Claude Code 2.1.335 format):
        #    - abs Read with line-numbered content (omitted toolUseResult) -> credited
        #    - rel Read with record-level cwd and explicit toolUseResult=None -> credited
        #    - multi-block tool_result without toolUseResult -> valid block credited
        #    - numbered body mentioning "File is empty" / "0 lines" -> NOT falsely rejected
        #    - empty / whitespace / system-reminder-only / "File is empty" / "0 lines" / past-EOF / is_error -> rejected
        tb_sub = TranscriptBuilder()
        sub_meta = {"isSidechain": True, "agentId": "ag-u52"}

        # First mark sub_abs as manual via manual /skill so we also prove subsequent Read without
        # toolUseResult preserves origin="manual" without downgrading.
        tb_sub.add_manual_skill(str(sub_abs.parent), cmd_name="sub-abs-u52", extra_record=sub_meta)

        def add_sub_read_no_tur(
            tu_id: str,
            file_path: str,
            tr_content: Any,
            *,
            is_error: bool = False,
            cwd: Optional[str] = None,
            explicit_none_tur: bool = False,
        ) -> None:
            a_rec: Dict[str, Any] = {
                "type": "assistant",
                **sub_meta,
                "message": {
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "content": [
                        {"type": "tool_use", "id": tu_id, "name": "Read", "input": {"file_path": file_path}}
                    ],
                },
            }
            if cwd is not None:
                a_rec["cwd"] = cwd
            tb_sub.add(a_rec)
            tr_block: Dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": tu_id,
                "content": tr_content,
            }
            if is_error:
                tr_block["is_error"] = True
            u_rec: Dict[str, Any] = {
                "type": "user",
                **sub_meta,
                "message": {"role": "user", "content": [tr_block]},
            }
            if explicit_none_tur:
                u_rec["toolUseResult"] = None
            if cwd is not None:
                u_rec["cwd"] = cwd
            tb_sub.add(u_rec)

        add_sub_read_no_tur(
            "sr-abs",
            str(sub_abs),
            "     1→---\n     2→name: sub-abs-u52\n     3→---\n     4→Follow rules.",
        )
        add_sub_read_no_tur(
            "sr-rel",
            "sub-rel-u52/SKILL.md",
            "1\t---\n2\tname: sub-rel-u52\n3\t---\n4\tBody.",
            cwd=str(self.skills_root),
            explicit_none_tur=True,
        )
        add_sub_read_no_tur(
            "sr-mention",
            str(sub_mention_empty),
            "1\t---\n2\tname: sub-mention-empty-u52\n3\t---\n4\tIf File is empty or returns 0 lines, abort.",
        )
        # Invalid/empty/EOF/error cases must NOT be credited:
        add_sub_read_no_tur("sr-empty-1", str(sub_empty), "")
        add_sub_read_no_tur("sr-empty-2", str(sub_empty), "   \n\t  ")
        add_sub_read_no_tur(
            "sr-empty-3",
            str(sub_empty),
            "<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>",
        )
        add_sub_read_no_tur("sr-empty-4", str(sub_empty), "File is empty.")
        add_sub_read_no_tur("sr-eof-1", str(sub_eof), "0 lines read")
        add_sub_read_no_tur("sr-eof-2", str(sub_eof), "Offset 500 exceeds total number of lines (EOF)")
        add_sub_read_no_tur("sr-err-1", str(sub_err), "Permission denied", is_error=True)

        # Multi-block tool_result record WITHOUT top-level toolUseResult: valid Read credited, empty rejected.
        tb_sub.add(
            {
                "type": "assistant",
                **sub_meta,
                "message": {
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "content": [
                        {"type": "tool_use", "id": "sr-mb-ok", "name": "Read", "input": {"file_path": str(sub_multi)}},
                        {"type": "tool_use", "id": "sr-mb-empty", "name": "Read", "input": {"file_path": str(sub_empty)}},
                    ],
                },
            }
        )
        tb_sub.add(
            {
                "type": "user",
                **sub_meta,
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "sr-mb-ok", "content": "1\t---\n2\tname: sub-multi-u52"},
                        {"type": "tool_result", "tool_use_id": "sr-mb-empty", "content": "File is empty"},
                    ],
                },
            }
        )

        sub_t = self.proj_dir / "sess-u52" / "subagents" / "agent-ag-u52.jsonl"
        tb_sub.write(sub_t)

        res1 = self.run_hook(self.make_payload(parent_t, session_id="sess-u52", agent_id="ag-u52"))
        _, offered1 = self.extract_context_and_offered(res1)
        by_name1 = {o["name"]: o for o in offered1}
        self.assertEqual(
            set(by_name1.keys()),
            {"sub-abs-u52", "sub-rel-u52", "sub-multi-u52", "sub-mention-empty-u52"},
        )
        self.assertNotIn("parent-only-u52", by_name1)
        self.assertNotIn("sub-empty-u52", by_name1)
        self.assertNotIn("sub-eof-u52", by_name1)
        self.assertNotIn("sub-err-u52", by_name1)
        self.assertEqual(by_name1["sub-abs-u52"]["origin"], "manual")
        self.assertEqual(by_name1["sub-rel-u52"]["origin"], "auto")

        # 2) Post-compaction Branch A reload without toolUseResult preserves origin="manual" for valid Read,
        #    while EOF Read does NOT count as reload and is_error Read conservatively protects.
        tb_sub.add_compact_boundary()
        tb_sub.add_invoked_skills_attachment([])
        tb_sub.add_recovery_marker(
            [
                {"name": "sub-abs-u52", "path": str(sub_abs), "origin": "manual"},
                {"name": "sub-rel-u52", "path": str(sub_rel), "origin": "auto"},
                {"name": "sub-multi-u52", "path": str(sub_multi), "origin": "auto"},
            ]
        )
        # sub-abs-u52 reloaded via Read without toolUseResult -> stays manual!
        add_sub_read_no_tur("sr-reload-abs", str(sub_abs), "1\t---\n2\tname: sub-abs-u52\n3\t---")
        # sub-rel-u52 hit EOF (0 lines) without toolUseResult -> NOT reloaded -> pruned!
        add_sub_read_no_tur("sr-reload-rel-eof", str(sub_rel), "0 lines")
        # sub-multi-u52 errored on Read -> conservatively protected!
        add_sub_read_no_tur("sr-reload-multi-err", str(sub_multi), "EACCES", is_error=True)
        tb_sub.add_assistant_text("Reloaded sub-abs-u52.", stop_reason="end_turn", **sub_meta)
        tb_sub.write(sub_t)

        res2 = self.run_hook(self.make_payload(parent_t, session_id="sess-u52", agent_id="ag-u52"))
        _, offered2 = self.extract_context_and_offered(res2)
        by_name2 = {o["name"]: o for o in offered2}
        self.assertEqual(set(by_name2.keys()), {"sub-abs-u52", "sub-multi-u52", "sub-mention-empty-u52"})
        self.assertEqual(by_name2["sub-abs-u52"]["origin"], "manual")
        self.assertNotIn("sub-rel-u52", by_name2)

    def test_u53_lagging_last_prompt_ancestor_across_mid_turn_and_compact_vs_cross_branch_switch(self) -> None:
        s_init = self.create_skill("init-u53", name="init-u53", disable_model=True)
        s_deep = self.create_skill("deep-spec-u53", name="deep-spec-u53")
        s_alt = self.create_skill("alt-branch-u53", name="alt-branch-u53")

        # 1) Exact S2 mid-turn auto-compact trace:
        #    Skill("deep-spec-u53") tool_use -> tool_result (L41) -> turnCompanion (L42)
        #    -> attachment (L43 = tail_uuid) -> last-prompt(leafUuid=L41, lp_seq > tail_seq).
        tb1 = TranscriptBuilder()
        u_init = tb1.add_manual_skill(str(s_init.parent), cmd_name="init-u53")
        tb1.add(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "stop_reason": "tool_use",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu-deep-u53",
                            "name": "Skill",
                            "input": {"skill": "deep-spec-u53"},
                        }
                    ],
                },
            }
        )
        u_tr = tb1.add(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu-deep-u53",
                            "content": "Launching skill: deep-spec-u53",
                        }
                    ],
                },
                "toolUseResult": {"success": True, "commandName": "deep-spec-u53"},
            }
        )
        tb1.add(
            {
                "type": "user",
                "isMeta": True,
                "turnCompanion": True,
                "sourceToolUseID": "tu-deep-u53",
                "message": {
                    "role": "user",
                    "content": f"Base directory for this skill: {s_deep.parent}\n\nFull spec.",
                },
            }
        )
        tb1.add({"type": "attachment", "attachment": {"type": "hook_success", "content": "ok"}})
        tb1.add_last_prompt(u_tr)
        p1 = self.proj_dir / "u53_s2_midturn.jsonl"
        tb1.write(p1)

        res1 = self.run_hook(self.make_payload(p1))
        _, offered1 = self.extract_context_and_offered(res1)
        self.assertEqual([o["name"] for o in offered1], ["init-u53", "deep-spec-u53"])

        # 2) Lagging last-prompt pointing to an ancestor BEFORE compact_boundary (via logicalParentUuid):
        #    MUST still preserve tail_uuid after compact_boundary.
        tb1.add_compact_boundary()
        tb1.add_invoked_skills_attachment([str(s_init.parent), str(s_deep.parent)])
        tb1.add_recovery_marker(offered1)
        tb1.add_skill_tool("tu-alt-u53", "alt-branch-u53", str(s_alt.parent))
        tb1.add_last_prompt(u_init)
        p2 = self.proj_dir / "u53_across_compact.jsonl"
        tb1.write(p2)

        res2 = self.run_hook(self.make_payload(p2))
        _, offered2 = self.extract_context_and_offered(res2)
        self.assertEqual(
            set(o["name"] for o in offered2),
            {"init-u53", "deep-spec-u53", "alt-branch-u53"},
        )

        # 3) Contrast: cross-branch last-prompt (lp_seq > tail_seq, leaf on a different fork branch)
        #    MUST switch to the last-prompt branch and exclude the tail's sibling branch.
        tb3 = TranscriptBuilder()
        fork_root = tb3.add_manual_skill(str(s_init.parent), cmd_name="init-u53")
        alt_leaf = tb3.add_skill_tool("tu-alt-only", "alt-branch-u53", str(s_alt.parent))
        tb3.last_uuid = fork_root
        tb3.add_skill_tool("tu-deep-only", "deep-spec-u53", str(s_deep.parent))
        tb3.add_last_prompt(alt_leaf)
        p3 = self.proj_dir / "u53_cross_branch.jsonl"
        tb3.write(p3)

        res3 = self.run_hook(self.make_payload(p3))
        _, offered3 = self.extract_context_and_offered(res3)
        self.assertEqual([o["name"] for o in offered3], ["init-u53", "alt-branch-u53"])

    def test_u54_sdk_cli_worker_multi_resume_and_plugin_cache_symlink_dedup(self) -> None:
        # 1) Worker (`entrypoint: "sdk-cli"`, `turnOrigin: "sdk"`, `rowSource: "local"`):
        #    matches real `claude -p "/<skill>"` 2.1.335 format across multi-turn --resume + compactions.
        worker_guard = self.create_skill("worker-guard", name="worker-guard", disable_model=True)
        oneshot = self.create_skill("oneshot-worker", name="oneshot-worker")

        tb = TranscriptBuilder()
        cmd_uid = tb.add(
            {
                "type": "user",
                "rowSource": "local",
                "turnOrigin": "sdk",
                "entrypoint": "sdk-cli",
                "message": {
                    "role": "user",
                    "content": (
                        "<command-message>worker-guard</command-message>\n"
                        "<command-name>/worker-guard</command-name>\n"
                        "<command-args>confirm</command-args>"
                    ),
                },
            }
        )
        tb.add(
            {
                "type": "user",
                "isMeta": True,
                "turnCompanion": True,
                "rowSource": "local",
                "entrypoint": "sdk-cli",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"Base directory for this skill: {worker_guard.parent}\n\nAlways enforce guard.",
                        }
                    ],
                },
            },
            parent=cmd_uid,
        )
        tb.add_assistant_text("MANUAL_SKILL_OK", entrypoint="sdk-cli")
        # Turn 2 (--resume): model invokes oneshot skill, then session exits cold and resumes for C1.
        tb.add_user_text("Run one-shot task.", turnOrigin="sdk", entrypoint="sdk-cli")
        tb.add_skill_tool(
            "tu-sdk-oneshot",
            "oneshot-worker",
            str(oneshot.parent),
            extra_record={"entrypoint": "sdk-cli"},
        )
        tb.add_assistant_text("One-shot done.", entrypoint="sdk-cli")

        p1 = self.proj_dir / "u54_worker_c1.jsonl"
        tb.write(p1)
        res1 = self.run_hook(self.make_payload(p1))
        _, offered1 = self.extract_context_and_offered(res1)
        self.assertEqual(
            [(o["name"], o["origin"]) for o in offered1],
            [("worker-guard", "manual"), ("oneshot-worker", "auto")],
        )

        # C1 cold-resume compaction (invoked_skills=[]): worker reloads worker-guard via Read,
        # ignores oneshot-worker, finishes cleanly -> C2 prunes oneshot-worker and keeps worker-guard manual.
        tb.add_compact_boundary()
        tb.add_invoked_skills_attachment([])
        tb.add_recovery_marker(offered1)
        tb.add_user_text("Next resumed turn.", turnOrigin="sdk", entrypoint="sdk-cli")
        tb.add_read_tool("r-sdk-guard", str(worker_guard), num_lines=10, extra_record={"entrypoint": "sdk-cli"})
        tb.add_assistant_text("Kept worker-guard, dropped oneshot-worker.", entrypoint="sdk-cli")
        p2 = self.proj_dir / "u54_worker_c2.jsonl"
        tb.write(p2)

        res2 = self.run_hook(self.make_payload(p2))
        _, offered2 = self.extract_context_and_offered(res2)
        self.assertEqual(
            [(o["name"], o["origin"]) for o in offered2],
            [("worker-guard", "manual")],
        )

        # 2) Plugin cache + symlinked skill directory deduplication + distinct same-name coexistence:
        plugin_cache_dir = self.root / "plugins" / "cache" / "acme" / "pack" / "1.2.3" / "skills" / "shared-plug"
        plugin_cache_dir.mkdir(parents=True)
        plugin_skill = plugin_cache_dir / "SKILL.md"
        plugin_skill.write_text(
            "---\nname: shared-plug\ndescription: Plugin cached skill\n---\nPlugin body.\n",
            encoding="utf-8",
        )
        # Symlinked project skill directory pointing to the same physical plugin cache directory.
        symlinked_proj_dir = self.skills_root / "linked-shared-plug"
        os.symlink(str(plugin_cache_dir), str(symlinked_proj_dir))
        symlinked_skill = symlinked_proj_dir / "SKILL.md"

        # Separate physical skill with the same frontmatter name in a different project path.
        local_override = self.create_skill("local-override-plug", name="shared-plug", description="Local copy")

        tb_mix = TranscriptBuilder()
        tb_mix.add_manual_skill(str(plugin_cache_dir), cmd_name="acme:shared-plug")
        tb_mix.add_read_tool("r-link-dup", str(symlinked_skill), num_lines=8)
        tb_mix.add_skill_tool("sk-local-dup", "shared-plug", str(local_override.parent))
        p_mix = self.proj_dir / "u54_mix.jsonl"
        tb_mix.write(p_mix)

        res_mix = self.run_hook(self.make_payload(p_mix))
        _, offered_mix = self.extract_context_and_offered(res_mix)
        # Plugin cache + symlink to same physical dir collapse to ONE entry (still origin="manual",
        # using latest valid SKILL.md entry path), while distinct physical local_override coexists.
        self.assertEqual(len(offered_mix), 2)
        by_rp = {os.path.realpath(o["path"]): o for o in offered_mix}
        self.assertEqual(
            set(by_rp.keys()),
            {os.path.realpath(str(plugin_skill)), os.path.realpath(str(local_override))},
        )
        plugin_entry = by_rp[os.path.realpath(str(plugin_skill))]
        self.assertEqual(plugin_entry["origin"], "manual")
        self.assertEqual(plugin_entry["path"], str(symlinked_skill))
        self.assertEqual(by_rp[os.path.realpath(str(local_override))]["origin"], "auto")

    def test_u55_read_without_tool_use_result_prose_not_false_empty_and_utf16_surrogate(self) -> None:
        # 1) Direct unit assertions on _has_valid_read_result_content:
        #    Normal unnumbered skill prose mentioning empty/zero-line conditions MUST be accepted.
        valid_prose_samples = [
            "If the query returned 0 lines, retry once.",
            "When no lines returned, fall back to the cached summary.",
            "Always check whether the file is empty before writing.",
            "Returned 0 lines means the table is fresh; continue to step 2.",
            "If offset 10 exceeds EOF, wrap around to line 1.",
            "File is empty handling:\nVerify size before reading.",
            "File is empty-safe and handles zero-byte files.",
        ]
        for sample in valid_prose_samples:
            with self.subTest(valid_prose=sample):
                self.assertTrue(CSR._has_valid_read_result_content(sample))

        #    Strict Read empty/EOF diagnostic lines MUST still be rejected.
        empty_diag_samples = [
            "File is empty",
            "File is empty.",
            "Warning: file is empty.",
            "The file /tmp/a/SKILL.md is empty.",
            "The file exists but the contents are empty.",
            "(empty)",
            "(empty file)",
            "Empty file.",
            "0 lines",
            "0 lines read",
            "Returned 0 lines",
            "Returned 0 lines.",
            "No lines found",
            "No lines to read",
            "No lines returned",
            "Offset 500 exceeds total number of lines (EOF)",
            "Line offset 120 exceeds file length",
            "File is shorter than the provided offset 500.",
            "File has 0 lines.",
            "Reached EOF.",
            "End of file.",
        ]
        for sample in empty_diag_samples:
            with self.subTest(empty_diag=sample):
                self.assertFalse(CSR._has_valid_read_result_content(sample))

        # 2) End-to-end S1 (no top-level toolUseResult): unnumbered prose skill credited & reloads cleanly,
        #    while strict empty/EOF diagnostic reads are still rejected.
        prose_skill = self.create_skill(
            "prose-zero-u55",
            name="prose-zero-u55",
            body="If the query returned 0 lines, retry once.",
        )
        empty_skill = self.create_skill("empty-diag-u55", name="empty-diag-u55")
        parent_t = self.proj_dir / "sess-u55.jsonl"
        TranscriptBuilder().write(parent_t)

        tb_sub = TranscriptBuilder()
        sub_meta = {"isSidechain": True, "agentId": "ag-u55"}
        for tu_id, fp, content in (
            ("r-prose", str(prose_skill), "If the query returned 0 lines, retry once."),
            ("r-empty-paren", str(empty_skill), "(empty file)"),
            ("r-empty-ret0", str(empty_skill), "Returned 0 lines"),
            ("r-empty-off", str(empty_skill), "Line offset 50 exceeds file length"),
        ):
            tb_sub.add(
                {
                    "type": "assistant",
                    **sub_meta,
                    "message": {
                        "role": "assistant",
                        "stop_reason": "tool_use",
                        "content": [{"type": "tool_use", "id": tu_id, "name": "Read", "input": {"file_path": fp}}],
                    },
                }
            )
            tb_sub.add(
                {
                    "type": "user",
                    **sub_meta,
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": tu_id, "content": content}],
                    },
                }
            )
        sub_t = self.proj_dir / "sess-u55" / "subagents" / "agent-ag-u55.jsonl"
        tb_sub.write(sub_t)

        res = self.run_hook(self.make_payload(parent_t, session_id="sess-u55", agent_id="ag-u55"))
        _, offered = self.extract_context_and_offered(res)
        self.assertEqual([o["name"] for o in offered], ["prose-zero-u55"])

        # 3) utf16_len handles lone surrogate code points (POSIX non-UTF-8 bytes) without UnicodeEncodeError
        self.assertEqual(CSR.utf16_len("abc\udcffxyz"), 7)


if __name__ == "__main__":
    unittest.main()
