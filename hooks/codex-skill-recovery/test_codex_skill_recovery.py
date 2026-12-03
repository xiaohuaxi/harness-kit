#!/usr/bin/env python3
"""Unit and end-to-end tests for hooks/codex-skill-recovery/codex-skill-recovery.py."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

sys.dont_write_bytecode = True

SCRIPT_PATH = Path(__file__).resolve().parent / "codex-skill-recovery.py"
MARKER_PREFIX = "<!-- codex-skill-recovery:v1 "
MARKER_SUFFIX = " -->"


def _load_hook_module() -> Any:
    spec = importlib.util.spec_from_file_location("codex_skill_recovery_mod", str(SCRIPT_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HOOK_MOD = _load_hook_module()


def path_to_file_uri(p: Union[Path, str]) -> str:
    return "file://" + urllib.parse.quote(str(p), safe="/")


def make_session_meta(
    *,
    thread_id: str = "tid-main",
    cwd: Union[Path, str] = "/tmp/repo",
    source: Any = "cli",
    history_base: Optional[Dict[str, Any]] = None,
    ordinal: Optional[int] = 0,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "id": thread_id,
        "cwd": str(cwd),
    }
    if source is not ...:
        payload["source"] = source
    if history_base is not None:
        payload["history_base"] = history_base
    rec: Dict[str, Any] = {"type": "session_meta", "payload": payload}
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def make_user_text(
    text: str,
    *,
    with_passthrough: bool = True,
    kinds: Optional[List[str]] = None,
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
    }
    if with_passthrough:
        payload["internal_chat_message_metadata_passthrough"] = {
            "content_item_kinds": kinds if kinds is not None else ["user.text"],
        }
    rec: Dict[str, Any] = {"type": "response_item", "payload": payload}
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def make_skill_msg(
    name: str,
    skill_path: Union[Path, str],
    *,
    body: str = "# Skill Body\nFollow these instructions.",
    with_passthrough: bool = True,
    kinds: Optional[List[str]] = None,
    resource_access: Optional[str] = None,
    extra_prefix: str = "",
    extra_suffix: str = "",
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    lines = ["<skill>", f"<name>{name}</name>", f"<path>{skill_path}</path>"]
    if resource_access is not None:
        lines.append(f"<resource_access>{resource_access}</resource_access>")
    if body:
        lines.append(body)
    lines.append("</skill>")
    text = extra_prefix + "\n".join(lines) + extra_suffix
    payload: Dict[str, Any] = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
    }
    if with_passthrough:
        payload["internal_chat_message_metadata_passthrough"] = {
            "content_item_kinds": kinds if kinds is not None else ["skills.selected_skill_instructions"],
        }
    rec: Dict[str, Any] = {"type": "response_item", "payload": payload}
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def make_assistant_msg(
    text: str = "Done.",
    *,
    phase: Optional[str] = "final_answer",
    status: str = "completed",
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "type": "message",
        "role": "assistant",
        "status": status,
        "content": [{"type": "output_text", "text": text}],
    }
    if phase is not None:
        payload["phase"] = phase
    rec: Dict[str, Any] = {"type": "response_item", "payload": payload}
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def make_v1_marker_line(
    offered: Sequence[Dict[str, Any]],
    extra_top: Optional[Dict[str, Any]] = None,
) -> str:
    payload: Dict[str, Any] = {"offered": list(offered)}
    if extra_top:
        payload.update(extra_top)
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"{MARKER_PREFIX}{compact}{MARKER_SUFFIX}"


def make_developer_marker(
    text: str,
    *,
    role: str = "developer",
    with_passthrough: bool = True,
    kinds: Optional[List[str]] = None,
    content_item_metadata: Any = ...,
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "type": "message",
        "role": role,
        "content": [{"type": "input_text", "text": text}],
    }
    if with_passthrough:
        pt: Dict[str, Any] = {
            "content_item_kinds": kinds if kinds is not None else ["hooks.additional_context"],
        }
        if content_item_metadata is ...:
            pt["content_item_metadata"] = [{"provenance": {"hook": True}}]
        elif content_item_metadata is not None:
            pt["content_item_metadata"] = content_item_metadata
        payload["internal_chat_message_metadata_passthrough"] = pt
    rec: Dict[str, Any] = {"type": "response_item", "payload": payload}
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def make_compacted(
    *,
    replacement_history: Optional[List[Dict[str, Any]]] = None,
    message: str = "Compacted summary.",
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"message": message}
    if replacement_history is not None:
        payload["replacement_history"] = replacement_history
    rec: Dict[str, Any] = {"type": "compacted", "payload": payload}
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def make_event_msg(
    etype: str,
    extra: Optional[Dict[str, Any]] = None,
    *,
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"type": etype}
    if extra:
        payload.update(extra)
    rec: Dict[str, Any] = {"type": "event_msg", "payload": payload}
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def make_command_execution(
    command: Any,
    *,
    cwd: Union[Path, str],
    cwd_as_uri: bool = True,
    parsed_cmd: Optional[List[Dict[str, Any]]] = None,
    status: str = "completed",
    exit_code: Optional[int] = 0,
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "type": "CommandExecution",
        "command": command,
        "cwd": path_to_file_uri(cwd) if cwd_as_uri else str(cwd),
        "status": status,
        "exit_code": exit_code,
    }
    if parsed_cmd is not None:
        item["parsed_cmd"] = parsed_cmd
    return make_event_msg("item_completed", {"item": item}, ordinal=ordinal)


def make_token_count(
    total_tokens: int,
    model_context_window: Optional[int] = 475000,
    *,
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "last_token_usage": {"total_tokens": total_tokens},
    }
    if model_context_window is not None:
        info["model_context_window"] = model_context_window
    return make_event_msg("token_count", {"info": info}, ordinal=ordinal)


def make_world_state(
    roots: Dict[str, Union[Path, str]],
    available_entries: Sequence[Tuple[str, str]],
    *,
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    lines = ["### Skill roots"]
    for alias, rpath in roots.items():
        lines.append(f"- `{alias}` = `{rpath}`")
    lines.append("### Available skills")
    for sname, file_ref in available_entries:
        lines.append(f"- {sname}: Description for {sname}. (file: {file_ref})")
    rec: Dict[str, Any] = {
        "type": "world_state",
        "payload": {
            "full": True,
            "state": {
                "host_skills": {
                    "body": "\n".join(lines),
                    "includeInstructions": True,
                }
            },
        },
    }
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def make_function_call(
    call_id: str,
    name: str,
    arguments: Union[Dict[str, Any], str],
    *,
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    args_str = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    rec: Dict[str, Any] = {
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": args_str,
        },
    }
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def make_function_call_output(
    call_id: str,
    output: Any,
    *,
    is_error: Optional[bool] = None,
    ordinal: Optional[int] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "type": "function_call_output",
        "call_id": call_id,
        "output": output,
    }
    if is_error is not None:
        payload["is_error"] = is_error
    rec: Dict[str, Any] = {"type": "response_item", "payload": payload}
    if ordinal is not None:
        rec["ordinal"] = ordinal
    return rec


def extract_additional_context(resp: Dict[str, Any]) -> str:
    if set(resp.keys()) != {"hookSpecificOutput"}:
        raise AssertionError(f"unexpected top-level keys: {resp!r}")
    hso = resp["hookSpecificOutput"]
    if not isinstance(hso, dict) or set(hso.keys()) != {"hookEventName", "additionalContext"}:
        raise AssertionError(f"unexpected hookSpecificOutput schema: {hso!r}")
    if hso["hookEventName"] != "SessionStart":
        raise AssertionError(f"expected hookEventName=SessionStart, got {hso!r}")
    ctx = hso["additionalContext"]
    if not isinstance(ctx, str) or not ctx:
        raise AssertionError(f"expected non-empty additionalContext, got {ctx!r}")
    return ctx


def parse_marker_from_message(message: str) -> Dict[str, Any]:
    first_line = message.splitlines()[0]
    if not (first_line.startswith(MARKER_PREFIX) and first_line.endswith(MARKER_SUFFIX)):
        raise AssertionError(f"invalid marker first line: {first_line!r}")
    raw = first_line[len(MARKER_PREFIX) : len(first_line) - len(MARKER_SUFFIX)]
    return json.loads(raw)


class CodexSkillRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmpdir.name)
        self.fake_home = self.tmpdir / "home"
        self.fake_home.mkdir()
        self.codex_home = self.fake_home / ".codex"
        self.codex_home.mkdir()
        self.sessions_dir = self.codex_home / "sessions"
        self.sessions_dir.mkdir()
        self.archived_dir = self.codex_home / "archived_sessions"
        self.archived_dir.mkdir()
        self.workspace = self.tmpdir / "repo"
        self.workspace.mkdir()
        (self.workspace / ".git").mkdir()

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def write_skill(
        self,
        base_dir: Path,
        rel_dir: str,
        *,
        name: Optional[str] = None,
        description: str = "Test skill description.",
        body: str = "# Skill Body\nFollow these rules.",
        openai_yaml: Optional[str] = None,
        frontmatter_disable_model_invocation: Optional[bool] = None,
    ) -> Path:
        skill_dir = base_dir / rel_dir
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_md = skill_dir / "SKILL.md"
        fm_lines = ["---", f"name: {name if name is not None else skill_dir.name}"]
        if description:
            fm_lines.append(f"description: {description}")
        if frontmatter_disable_model_invocation is True:
            fm_lines.append("disable-model-invocation: true")
        fm_lines.append("---")
        skill_md.write_text("\n".join(fm_lines) + "\n" + body + "\n", encoding="utf-8")
        if openai_yaml is not None:
            agents_dir = skill_dir / "agents"
            agents_dir.mkdir(parents=True, exist_ok=True)
            (agents_dir / "openai.yaml").write_text(openai_yaml, encoding="utf-8")
        return skill_md

    def write_rollout(
        self,
        records: Sequence[Any],
        *,
        path: Optional[Path] = None,
        filename: str = "rollout-2026-11-30-tid-main.jsonl",
    ) -> Path:
        target = path if path is not None else (self.sessions_dir / filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        lines: List[str] = []
        next_ord = 0
        for rec in records:
            if isinstance(rec, str):
                lines.append(rec)
                continue
            item = dict(rec)
            if "ordinal" not in item:
                item["ordinal"] = next_ord
                next_ord += 1
            elif isinstance(item["ordinal"], int) and not isinstance(item["ordinal"], bool):
                next_ord = item["ordinal"] + 1
            lines.append(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return target

    def make_hook_payload(
        self,
        transcript_path: Optional[Path],
        *,
        hook_event_name: Any = "SessionStart",
        source: Any = "compact",
        cwd: Optional[Union[Path, str]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "hook_event_name": hook_event_name,
            "source": source,
            "cwd": str(cwd if cwd is not None else self.workspace),
        }
        if transcript_path is not None:
            payload["transcript_path"] = str(transcript_path)
        return payload

    def run_hook(
        self,
        stdin_payload: Union[bytes, str, Dict[str, Any]],
        *,
        direct_exec: bool = False,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Tuple[subprocess.CompletedProcess, Dict[str, Any]]:
        env = os.environ.copy()
        env["HOME"] = str(self.fake_home)
        env["CODEX_HOME"] = str(self.codex_home)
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
        stdout_text = proc.stdout.decode("ascii")
        stderr_text = proc.stderr.decode("utf-8", errors="replace")
        self.assertEqual(
            proc.returncode,
            0,
            f"hook must exit 0, got {proc.returncode}; stderr={stderr_text!r}",
        )
        self.assertEqual(len(stdout_text.splitlines()), 1, f"expected single-line JSON: {stdout_text!r}")
        parsed = json.loads(stdout_text)
        self.assertIsInstance(parsed, dict)
        return proc, parsed

    # ------------------------------------------------------------------
    # 1. Executable, Python 3.8 AST, Locale & Fail-Open Guards
    # ------------------------------------------------------------------

    def test_executable_python38_ast_and_ascii_locale_subprocess(self) -> None:
        self.assertTrue(os.access(SCRIPT_PATH, os.X_OK), "script must have +x permission")
        source_text = SCRIPT_PATH.read_text(encoding="utf-8")
        ast.parse(source_text, feature_version=(3, 8))

        # CJK directory & description under LC_ALL=C PYTHONIOENCODING=ascii
        cjk_workspace = self.tmpdir / "中文项目"
        cjk_workspace.mkdir()
        (cjk_workspace / ".git").mkdir()
        skill_path = self.write_skill(
            cjk_workspace / ".codex/skills",
            "发布守卫",
            name="发布守卫",
            description="严格检查发布流程与中文说明。",
            openai_yaml="policy:\n  allow_implicit_invocation: false\n",
        )
        rollout = self.write_rollout(
            [
                make_session_meta(cwd=cjk_workspace),
                make_user_text("开始发布"),
                make_skill_msg("发布守卫", skill_path),
                make_compacted(),
            ]
        )
        _, resp = self.run_hook(
            self.make_hook_payload(rollout, cwd=cjk_workspace),
            direct_exec=True,
            extra_env={"LC_ALL": "C", "LANG": "C", "PYTHONIOENCODING": "ascii"},
        )
        msg = extract_additional_context(resp)
        marker = parse_marker_from_message(msg)
        self.assertEqual(marker["offered"][0]["name"], "发布守卫")
        self.assertIn("严格检查发布流程与中文说明。", msg)

    def test_event_source_guards_and_fail_open(self) -> None:
        skill_path = self.write_skill(self.workspace / ".codex/skills", "alpha")
        rollout = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("go"),
                make_skill_msg("alpha", skill_path),
                make_compacted(),
            ]
        )

        # Malformed / non-UTF8 / empty / wrong event / wrong source / missing transcript
        bad_inputs: List[Union[bytes, str, Dict[str, Any]]] = [
            b"",
            b"   \n",
            b"{not json",
            b"\xff\xfe\xfd",
            b"[]",
            self.make_hook_payload(rollout, hook_event_name="PreToolUse"),
            self.make_hook_payload(rollout, hook_event_name="PostCompact"),
            self.make_hook_payload(rollout, source="startup"),
            self.make_hook_payload(rollout, source="clear"),
            self.make_hook_payload(None),
            self.make_hook_payload(self.tmpdir / "does-not-exist.jsonl"),
        ]
        for idx, inp in enumerate(bad_inputs):
            with self.subTest(bad_input_idx=idx):
                _, resp = self.run_hook(inp)
                self.assertEqual(resp, {})

    def test_session_meta_source_filtering(self) -> None:
        skill_path = self.write_skill(self.workspace / ".codex/skills", "alpha")

        # Blocked dict sources
        for blocked in (
            {"subagent": {"thread_spawn": {"parent_thread_id": "p1"}}},
            {"internal": "memory_consolidator"},
        ):
            rollout = self.write_rollout(
                [
                    make_session_meta(cwd=self.workspace, source=blocked),
                    make_user_text("go"),
                    make_skill_msg("alpha", skill_path),
                    make_compacted(),
                ]
            )
            _, resp = self.run_hook(self.make_hook_payload(rollout))
            self.assertEqual(resp, {}, f"source={blocked!r} must be blocked")

        # Allowed string sources & {"custom": ...} & omitted source
        for allowed in ("cli", "vscode", "exec", {"custom": "partner-ide"}, ...):
            rollout = self.write_rollout(
                [
                    make_session_meta(cwd=self.workspace, source=allowed),
                    make_user_text("go"),
                    make_skill_msg("alpha", skill_path),
                    make_compacted(),
                ]
            )
            _, resp = self.run_hook(self.make_hook_payload(rollout))
            ctx = extract_additional_context(resp)
            self.assertIn("`alpha`", ctx, f"source={allowed!r} must be allowed")

    # ------------------------------------------------------------------
    # 2. history_base Physical Prefix Reconstruction
    # ------------------------------------------------------------------

    def test_history_base_byte_offset_ordinal_location_depth_cycle_and_zst(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")
        s_c = self.write_skill(self.workspace / ".codex/skills", "skill-c")

        # Base file in archived_sessions with 3 skills; child truncates via end_ordinal_exclusive and end_byte_offset
        base_path = self.archived_dir / "rollout_2026_base-001.jsonl"
        base_recs = [
            make_session_meta(thread_id="base-001", cwd=self.workspace, ordinal=0),
            make_user_text("turn 1", ordinal=1),
            make_skill_msg("skill-a", s_a, ordinal=2),
            make_user_text("turn 2", ordinal=3),
            make_skill_msg("skill-b", s_b, ordinal=4),
            make_user_text("turn 3", ordinal=5),
            make_skill_msg("skill-c", s_c, ordinal=6),
        ]
        self.write_rollout(base_recs, path=base_path)
        raw_lines = base_path.read_bytes().splitlines(keepends=True)
        # Byte offset includes ordinals 0..4 (skill-a and skill-b), excludes 5..6 (skill-c)
        byte_cut_after_b = sum(len(x) for x in raw_lines[:5])

        # Case 1: end_ordinal_exclusive=3 (includes only 0,1,2 -> skill-a only) even though byte offset allows up to 4
        child_ord = self.write_rollout(
            [
                make_session_meta(
                    thread_id="child-ord",
                    cwd=self.workspace,
                    history_base={
                        "thread_id": "base-001",
                        "end_ordinal_exclusive": 3,
                        "end_byte_offset": byte_cut_after_b,
                    },
                    ordinal=3,
                ),
                make_compacted(ordinal=4),
            ],
            filename="rollout-child-ord.jsonl",
        )
        _, resp_ord = self.run_hook(self.make_hook_payload(child_ord))
        marker_ord = parse_marker_from_message(extract_additional_context(resp_ord))
        self.assertEqual([x["name"] for x in marker_ord["offered"]], ["skill-a"])

        # Case 2: end_byte_offset cuts after skill-b while ordinal is huge -> includes skill-a & skill-b, excludes skill-c
        child_byte = self.write_rollout(
            [
                make_session_meta(
                    thread_id="child-byte",
                    cwd=self.workspace,
                    history_base={
                        "thread_id": "base-001",
                        "end_ordinal_exclusive": 999,
                        "end_byte_offset": byte_cut_after_b,
                    },
                    ordinal=5,
                ),
                make_compacted(ordinal=6),
            ],
            filename="rollout-child-byte.jsonl",
        )
        _, resp_byte = self.run_hook(self.make_hook_payload(child_byte))
        marker_byte = parse_marker_from_message(extract_additional_context(resp_byte))
        self.assertEqual([x["name"] for x in marker_byte["offered"]], ["skill-a", "skill-b"])

        # Case 3: Multi-level chain inside nested sessions/YYYY/MM/DD (depth > 8 gracefully stops)
        nested_dir = self.sessions_dir / "2026" / "11" / "30"
        prev_tid = "chain-0"
        self.write_rollout(
            [
                make_session_meta(thread_id=prev_tid, cwd=self.workspace, ordinal=0),
                make_skill_msg("skill-a", s_a, ordinal=1),
            ],
            path=nested_dir / f"rollout-{prev_tid}.jsonl",
        )
        for d in range(1, 10):
            tid = f"chain-{d}"
            recs = [
                make_session_meta(
                    thread_id=tid,
                    cwd=self.workspace,
                    history_base={"thread_id": prev_tid, "end_ordinal_exclusive": 100},
                    ordinal=0,
                ),
            ]
            if d == 2:
                recs.append(make_skill_msg("skill-b", s_b, ordinal=1))
            if d == 9:
                recs.append(make_compacted(ordinal=2))
            leaf = self.write_rollout(recs, path=nested_dir / f"rollout-{tid}.jsonl")
            prev_tid = tid
        _, resp_chain = self.run_hook(self.make_hook_payload(leaf))
        marker_chain = parse_marker_from_message(extract_additional_context(resp_chain))
        # chain-9 -> depth 8 reaches chain-1 (stops before chain-0), so skill-b is present and skill-a is beyond max depth 8
        self.assertEqual([x["name"] for x in marker_chain["offered"]], ["skill-b"])

        # Case 4: Cycle protection (cyc-a -> cyc-b -> cyc-a)
        cyc_a = self.sessions_dir / "rollout-cyc-a.jsonl"
        cyc_b = self.sessions_dir / "rollout-cyc-b.jsonl"
        self.write_rollout(
            [
                make_session_meta(
                    thread_id="cyc-a",
                    cwd=self.workspace,
                    history_base={"thread_id": "cyc-b", "end_ordinal_exclusive": 100},
                ),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
            ],
            path=cyc_a,
        )
        self.write_rollout(
            [
                make_session_meta(
                    thread_id="cyc-b",
                    cwd=self.workspace,
                    history_base={"thread_id": "cyc-a", "end_ordinal_exclusive": 100},
                ),
                make_skill_msg("skill-b", s_b),
            ],
            path=cyc_b,
        )
        _, resp_cyc = self.run_hook(self.make_hook_payload(cyc_a))
        marker_cyc = parse_marker_from_message(extract_additional_context(resp_cyc))
        self.assertEqual({x["name"] for x in marker_cyc["offered"]}, {"skill-a", "skill-b"})

        # Case 5: Cold .jsonl.zst parent base -> gracefully stops upward lookup without error
        (self.archived_dir / "rollout-cold-zst.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfdFAKEZST")
        zst_child = self.write_rollout(
            [
                make_session_meta(
                    thread_id="zst-child",
                    cwd=self.workspace,
                    history_base={"thread_id": "cold-zst", "end_ordinal_exclusive": 50},
                ),
                make_skill_msg("skill-c", s_c),
                make_compacted(),
            ],
            filename="rollout-zst-child.jsonl",
        )
        _, resp_zst = self.run_hook(self.make_hook_payload(zst_child))
        marker_zst = parse_marker_from_message(extract_additional_context(resp_zst))
        self.assertEqual([x["name"] for x in marker_zst["offered"]], ["skill-c"])

    # ------------------------------------------------------------------
    # 3. Compaction Boundaries & Legacy thread_rolled_back
    # ------------------------------------------------------------------

    def test_compaction_boundary_priority_and_legacy_rollback(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")

        # 1. Primary `compacted` exists -> `event_msg.context_compacted` does NOT create a second boundary
        marker_a = make_v1_marker_line([{"name": "skill-a", "path": str(s_a), "origin": "manual"}])
        rollout_primary = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("go"),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
                make_developer_marker(marker_a + "\nRecovery"),
                # A stray event_msg.context_compacted after marker must NOT look like a new compaction!
                make_event_msg("context_compacted"),
            ]
        )
        _, resp_prim = self.run_hook(self.make_hook_payload(rollout_primary))
        self.assertEqual(resp_prim, {})

        # 2. Pure legacy rollout without any `compacted` -> falls back to `event_msg.context_compacted`
        rollout_legacy = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("go"),
                make_skill_msg("skill-a", s_a),
                make_event_msg("context_compacted"),
            ]
        )
        _, resp_leg = self.run_hook(self.make_hook_payload(rollout_legacy))
        marker_leg = parse_marker_from_message(extract_additional_context(resp_leg))
        self.assertEqual([x["name"] for x in marker_leg["offered"]], ["skill-a"])

        # 3. Legacy `thread_rolled_back`: counts ONLY real user turns (not <skill>, not <environment_context>, not task_started)
        rollout_rb = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text(
                    "<environment_context>\n<cwd>/tmp</cwd>\n</environment_context>",
                    kinds=["environments.environment_context"],
                ),
                make_event_msg("task_started"),
                make_user_text("turn 1"),
                make_skill_msg("skill-a", s_a),
                make_assistant_msg("ok 1"),
                make_event_msg("task_started"),
                make_user_text("turn 2"),
                make_skill_msg("skill-b", s_b),
                make_assistant_msg("ok 2"),
                make_event_msg("task_started"),  # empty started turn, no real user message!
                make_event_msg("thread_rolled_back", {"num_turns": 1}),
                make_compacted(),
            ]
        )
        _, resp_rb = self.run_hook(self.make_hook_payload(rollout_rb))
        marker_rb = parse_marker_from_message(extract_additional_context(resp_rb))
        self.assertEqual([x["name"] for x in marker_rb["offered"]], ["skill-a"])

    # ------------------------------------------------------------------
    # 4. source == "resume" Precision Guard
    # ------------------------------------------------------------------

    def test_resume_trigger_and_progress_suppression(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")

        # Triggers on resume right after compaction (even with ContextCompaction, token_count, world_state, task_complete)
        rollout_fresh = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("start"),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
                make_event_msg("item_completed", {"item": {"type": "ContextCompaction"}}),
                make_token_count(12000, 200000),
                make_world_state({"r0": self.workspace / ".codex/skills"}, [("skill-a", "r0/skill-a/SKILL.md")]),
                make_event_msg("task_complete"),
            ]
        )
        _, resp_fresh = self.run_hook(self.make_hook_payload(rollout_fresh, source="resume"))
        marker_fresh = parse_marker_from_message(extract_additional_context(resp_fresh))
        self.assertEqual([x["name"] for x in marker_fresh["offered"]], ["skill-a"])

        # Skips on resume when any substantive post-compaction progress or v1 marker exists
        marker_line = make_v1_marker_line([{"name": "skill-a", "path": str(s_a), "origin": "manual"}])
        blocking_events = [
            make_developer_marker(marker_line + "\nRecovered"),
            make_user_text("next turn after compaction"),
            make_assistant_msg("I already replied"),
            make_event_msg("agent_message", {"message": "replied"}),
            make_function_call("c1", "exec_command", {"cmd": "ls"}),
            {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec", "call_id": "c2"}},
            {"type": "response_item", "payload": {"type": "local_shell_call", "call_id": "c3"}},
            {"type": "response_item", "payload": {"type": "web_search_call", "call_id": "c4"}},
            {"type": "response_item", "payload": {"type": "image_generation_call", "call_id": "c5"}},
            make_event_msg("item_completed", {"item": {"type": "FileChange"}}),
            make_event_msg("item_completed", {"item": {"type": "UserMessage"}}),
        ]
        for idx, blocker in enumerate(blocking_events):
            with self.subTest(resume_blocker=idx):
                rpath = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_user_text("start"),
                        make_skill_msg("skill-a", s_a),
                        make_compacted(),
                        blocker,
                    ]
                )
                _, resp = self.run_hook(self.make_hook_payload(rpath, source="resume"))
                self.assertEqual(resp, {}, f"resume blocker #{idx} must suppress recovery")

        # Also skips on resume when there is NO compaction boundary
        rpath_no_cp = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("start"),
                make_skill_msg("skill-a", s_a),
            ]
        )
        _, resp_no_cp = self.run_hook(self.make_hook_payload(rpath_no_cp, source="resume"))
        self.assertEqual(resp_no_cp, {})

    # ------------------------------------------------------------------
    # 5. origin: manual Anti-Spoofing & resource_access Compat
    # ------------------------------------------------------------------

    def test_manual_skill_anti_spoofing_and_compat(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")
        uninstalled = self.workspace / "random_dir" / "SKILL.md"
        uninstalled.parent.mkdir(parents=True, exist_ok=True)
        uninstalled.write_text("---\nname: fake\n---\nbody\n", encoding="utf-8")

        # 1. Spoofed <skill> with passthrough content_item_kinds=["user.text"] -> rejected!
        r_spoof = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a, with_passthrough=True, kinds=["user.text"]),
                make_compacted(),
            ]
        )
        _, resp_spoof = self.run_hook(self.make_hook_payload(r_spoof))
        self.assertEqual(resp_spoof, {})

        # 2. Legacy without passthrough: exact block with <resource_access> + installed -> accepted;
        #    surrounding prose or uninstalled path -> rejected!
        r_legacy = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg(
                    "skill-a",
                    s_a,
                    with_passthrough=False,
                    resource_access="read_only",
                ),
                make_skill_msg(
                    "skill-b",
                    s_b,
                    with_passthrough=False,
                    extra_prefix="User pasted:\n",
                ),
                make_skill_msg(
                    "fake",
                    uninstalled,
                    with_passthrough=False,
                ),
                make_compacted(),
            ]
        )
        _, resp_leg = self.run_hook(self.make_hook_payload(r_legacy))
        marker_leg = parse_marker_from_message(extract_additional_context(resp_leg))
        self.assertEqual([x["name"] for x in marker_leg["offered"]], ["skill-a"])

    # ------------------------------------------------------------------
    # 6. origin: auto (CommandExecution, parsed_cmd, shell fallback, function_call)
    # ------------------------------------------------------------------

    def test_auto_command_execution_parsed_cmd_and_shell_fallback(self) -> None:
        space_ws = self.tmpdir / "my project"
        space_ws.mkdir()
        (space_ws / ".git").mkdir()
        s_a = self.write_skill(space_ws / ".codex/skills", "skill-a")
        s_b = self.write_skill(space_ws / ".codex/skills", "skill-b")
        s_c = self.write_skill(space_ws / ".codex/skills", "skill-c")
        s_d = self.write_skill(space_ws / ".codex/skills", "skill-d")
        s_e = self.write_skill(space_ws / ".codex/skills", "skill-e")
        s_home = self.write_skill(self.codex_home / "skills", "home-skill")
        uninstalled = space_ws / "uninstalled" / "SKILL.md"
        uninstalled.parent.mkdir(parents=True, exist_ok=True)
        uninstalled.write_text("---\nname: u\n---\nbody\n", encoding="utf-8")

        # 1. parsed_cmd read (already folds `cd` into path -> must NOT double-apply cd!)
        # 2. Shell fallback with `cd` + allowed read-only cmds (sed -n, awk, nl, bat, cat 2>/dev/null)
        # 3. Single-quote vs double-quote $HOME expansion
        # 4. Excluded commands: sed -i, sed -ni, sed --in-place, > /dev/null, > SKILL.md, ls/wc/grep/python3, non-zero exit
        rollout = self.write_rollout(
            [
                make_session_meta(cwd=space_ws),
                make_user_text("inspect skills"),
                # parsed_cmd with cd already folded
                make_command_execution(
                    ["/bin/zsh", "-lc", "cd .codex/skills/skill-a && cat SKILL.md"],
                    cwd=space_ws,
                    parsed_cmd=[
                        {
                            "type": "read",
                            "cmd": "cat SKILL.md",
                            "name": "SKILL.md",
                            "path": ".codex/skills/skill-a/SKILL.md",
                        }
                    ],
                ),
                # fallback: cd + sed -n with semicolon inside quotes + 2>/dev/null
                make_command_execution(
                    ["/usr/bin/env", "bash", "-lc", "cd .codex/skills && sed -n '1,120p;121q' skill-b/SKILL.md 2>/dev/null"],
                    cwd=space_ws,
                    parsed_cmd=[{"type": "unknown", "cmd": "..."}],
                ),
                # fallback: awk + double-quoted $CODEX_HOME
                make_command_execution(
                    ["/bin/bash", "-c", 'awk "{print}" "$CODEX_HOME/skills/home-skill/SKILL.md"'],
                    cwd=space_ws,
                    parsed_cmd=[{"type": "unknown", "cmd": "..."}],
                ),
                # fallback: direct argv without shell wrapper
                make_command_execution(
                    ["nl", "-ba", str(s_c)],
                    cwd=space_ws,
                    parsed_cmd=[],
                ),
                # Single-quoted $CODEX_HOME must NOT expand (skill-d not read here)
                make_command_execution(
                    ["/bin/zsh", "-lc", "cat '$CODEX_HOME/skills/skill-d/SKILL.md'"],
                    cwd=space_ws,
                    parsed_cmd=[{"type": "unknown", "cmd": "..."}],
                ),
                # Rejected: sed -i, sed -ni, sed --in-place, stdout redirect to /dev/null & SKILL.md, non-read cmds, exit_code=1
                make_command_execution(
                    ["/bin/zsh", "-lc", f"sed -i '' 's/a/b/' '{s_d}'"],
                    cwd=space_ws,
                    parsed_cmd=[{"type": "unknown", "cmd": "..."}],
                ),
                make_command_execution(
                    ["/bin/zsh", "-lc", f"sed -ni '1,5p' '{s_d}'"],
                    cwd=space_ws,
                    parsed_cmd=[{"type": "unknown", "cmd": "..."}],
                ),
                make_command_execution(
                    ["/bin/zsh", "-lc", f"sed --in-place 's/a/b/' '{s_d}'"],
                    cwd=space_ws,
                    parsed_cmd=[{"type": "unknown", "cmd": "..."}],
                ),
                make_command_execution(
                    ["/bin/zsh", "-lc", f"cat '{s_d}' > /dev/null"],
                    cwd=space_ws,
                    parsed_cmd=[{"type": "unknown", "cmd": "..."}],
                ),
                make_command_execution(
                    ["/bin/zsh", "-lc", f"wc -l '{s_d}' && rg foo '{s_d}' && ls '{s_d}' && python3 -c \"open('{s_d}')\""],
                    cwd=space_ws,
                    parsed_cmd=[{"type": "unknown", "cmd": "..."}],
                ),
                # exit_code != 0 -> must NOT discover skill-d
                make_command_execution(
                    ["/bin/zsh", "-lc", f"cat '{s_d}'"],
                    cwd=space_ws,
                    exit_code=1,
                ),
                # Uninstalled SKILL.md -> must NOT discover
                make_command_execution(
                    ["/bin/zsh", "-lc", f"cat '{uninstalled}'"],
                    cwd=space_ws,
                ),
                # head -n 10 -> DOES discover skill-e as auto candidate
                make_command_execution(
                    ["/bin/zsh", "-lc", f"head -n 10 '{s_e}'"],
                    cwd=space_ws,
                    parsed_cmd=[{"type": "read", "cmd": f"head -n 10 '{s_e}'", "path": str(s_e)}],
                ),
                make_compacted(),
            ]
        )
        _, resp = self.run_hook(self.make_hook_payload(rollout, cwd=space_ws))
        marker = parse_marker_from_message(extract_additional_context(resp))
        names = [x["name"] for x in marker["offered"]]
        self.assertEqual(set(names), {"skill-a", "skill-b", "skill-c", "home-skill", "skill-e"})
        self.assertNotIn("skill-d", names)
        for item in marker["offered"]:
            self.assertEqual(item["origin"], "auto")

    def test_auto_compat_function_call_and_origin_upgrade(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")
        s_c = self.write_skill(self.workspace / ".codex/skills", "skill-c")

        rollout = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("go"),
                # exec_command success via text exit code 0 -> auto, then upgraded by manual <skill>
                make_function_call("fc1", "exec_command", {"cmd": f"cat '{s_a}'", "workdir": str(self.workspace)}),
                make_function_call_output("fc1", "Process exited with code 0\n# Body"),
                make_skill_msg("skill-a", s_a),
                # read_file success -> auto
                make_function_call("fc2", "read_file", {"file_path": str(s_b)}),
                make_function_call_output("fc2", "# Skill B body"),
                # shell_command failure via JSON metadata exit_code=1 -> ignored
                make_function_call("fc3", "shell_command", {"command": f"cat '{s_c}'"}),
                make_function_call_output("fc3", json.dumps({"output": "err", "metadata": {"exit_code": 1}})),
                # manual skill followed by cat -> stays manual (no downgrade!)
                make_function_call("fc4", "exec_command", {"cmd": f"cat '{s_a}'"}),
                make_function_call_output("fc4", "Process exited with code 0\n# Body"),
                make_compacted(),
            ]
        )
        _, resp = self.run_hook(self.make_hook_payload(rollout))
        marker = parse_marker_from_message(extract_additional_context(resp))
        by_name = {x["name"]: x["origin"] for x in marker["offered"]}
        self.assertEqual(by_name, {"skill-a": "manual", "skill-b": "auto"})

    # ------------------------------------------------------------------
    # 7. Discovery, agents/openai.yaml, world_state & Visibility Rules
    # ------------------------------------------------------------------

    def test_openai_yaml_parser_block_flow_and_decoys(self) -> None:
        self.assertIs(
            HOOK_MOD.parse_openai_yaml_allow_implicit(
                "interface:\n  display_name: X\npolicy:\n  allow_implicit_invocation: false # comment\n"
            ),
            False,
        )
        self.assertIs(
            HOOK_MOD.parse_openai_yaml_allow_implicit(
                "policy: { allow_implicit_invocation: false }\n"
            ),
            False,
        )
        self.assertIs(
            HOOK_MOD.parse_openai_yaml_allow_implicit(
                "policy: { foo: 'a, b', allow_implicit_invocation: false } # trailing\n"
            ),
            False,
        )
        # Nested decoy inside flow mapping must NOT trigger false
        self.assertIs(
            HOOK_MOD.parse_openai_yaml_allow_implicit(
                "policy: { nested: { allow_implicit_invocation: false }, allow_implicit_invocation: true }\n"
            ),
            True,
        )
        # Indented decoy under another top-level key must NOT trigger false
        self.assertIsNone(
            HOOK_MOD.parse_openai_yaml_allow_implicit(
                "interface:\n  policy:\n    allow_implicit_invocation: false\n"
            )
        )
        # Nested child inside policy block must NOT trigger false
        self.assertIsNone(
            HOOK_MOD.parse_openai_yaml_allow_implicit(
                "policy:\n  nested:\n    allow_implicit_invocation: false\n"
            )
        )

    def test_discovery_world_state_duplicate_realpath_and_visibility(self) -> None:
        # Subdirectory inside git repo -> discovers both sub and repo root .codex/skills & .agents/skills
        sub_dir = self.workspace / "packages" / "app"
        sub_dir.mkdir(parents=True)
        s_regular = self.write_skill(
            self.workspace / ".agents/skills",
            "regular-ui",
            description="Regular UI description omitted when visible.",
            # Codex ignores SKILL.md disable-model-invocation!
            frontmatter_disable_model_invocation=True,
        )
        s_manual_only = self.write_skill(
            sub_dir / ".codex/skills",
            "locked-flow",
            description="Locked manual-only description shown.",
            openai_yaml="policy: { allow_implicit_invocation: false }\n",
        )
        s_system = self.write_skill(
            self.codex_home / "skills" / ".system",
            "skill-creator",
            description="System builtin description shown.",
        )
        # Plugin cache skill discovered ONLY via world_state
        plugin_root = self.tmpdir / "plugin_cache" / "my-plug" / "skills"
        s_plugin = self.write_skill(
            plugin_root,
            "plug-skill",
            description="Plugin skill desc.",
        )
        # Two different paths sharing the SAME skill name -> both preserved by realpath!
        s_dup_proj = self.write_skill(
            self.workspace / ".codex/skills",
            "dup-name",
            name="dup-name",
            description="Project dup desc.",
        )
        s_dup_user = self.write_skill(
            self.fake_home / ".agents/skills",
            "dup-name",
            name="dup-name",
            description="User dup desc.",
        )

        ws_rec = make_world_state(
            {
                "r0": self.workspace / ".agents/skills",
                "r1": self.codex_home / "skills" / ".system",
                "r2": plugin_root,
                "r3": self.workspace / ".codex/skills",
                "r4": self.fake_home / ".agents/skills",
            },
            [
                ("regular-ui", "r0/regular-ui/SKILL.md"),
                ("skill-creator", "r1/skill-creator/SKILL.md"),
                ("plug-skill", "r2/plug-skill/SKILL.md"),
                ("dup-name", "r3/dup-name/SKILL.md"),
                ("dup-name", "r4/dup-name/SKILL.md"),
            ],
        )

        rollout = self.write_rollout(
            [
                make_session_meta(cwd=sub_dir),
                ws_rec,
                make_user_text("go"),
                make_skill_msg("locked-flow", s_manual_only),
                make_skill_msg("dup-name", s_dup_proj),
                make_skill_msg("dup-name", s_dup_user),
                make_command_execution(["cat", str(s_regular)], cwd=sub_dir),
                make_command_execution(["cat", str(s_system)], cwd=sub_dir),
                make_command_execution(["cat", str(s_plugin)], cwd=sub_dir),
                make_compacted(),
                ws_rec,  # post-compaction world_state confirms visibility
            ]
        )
        _, resp = self.run_hook(self.make_hook_payload(rollout, cwd=sub_dir))
        msg = extract_additional_context(resp)
        marker = parse_marker_from_message(msg)

        # Both duplicate-name skills preserved independently by realpath
        offered_paths = [os.path.realpath(x["path"]) for x in marker["offered"]]
        self.assertIn(os.path.realpath(str(s_dup_proj)), offered_paths)
        self.assertIn(os.path.realpath(str(s_dup_user)), offered_paths)
        self.assertIn(os.path.realpath(str(s_plugin)), offered_paths)

        cand_lines = [ln for ln in msg.splitlines() if ln.startswith("- `")]
        # Verify NO `status:` field anywhere in candidate lines
        for ln in cand_lines:
            self.assertNotIn("status:", ln)

        reg_line = next(ln for ln in cand_lines if ln.startswith("- `regular-ui`"))
        self.assertIn("manual-only: no", reg_line)
        self.assertNotIn("path:", reg_line)
        self.assertNotIn("Regular UI description", reg_line)

        locked_line = next(ln for ln in cand_lines if ln.startswith("- `locked-flow`"))
        self.assertIn("manual-only: yes", locked_line)
        self.assertIn(f"path: `{s_manual_only}`", locked_line)
        self.assertIn("Locked manual-only description shown.", locked_line)

        sys_line = next(ln for ln in cand_lines if ln.startswith("- `skill-creator`"))
        self.assertIn(f"path: `{s_system}`", sys_line)
        self.assertIn("System builtin description shown.", sys_line)

        dup_lines = [ln for ln in cand_lines if ln.startswith("- `dup-name`")]
        self.assertEqual(len(dup_lines), 2)
        for dln in dup_lines:
            self.assertIn("path:", dln)
            self.assertNotIn("dup desc", dln)

        # Without post-compaction world_state -> visibility unknown -> regular-ui conservatively shows path & desc!
        rollout_no_ws = self.write_rollout(
            [
                make_session_meta(cwd=sub_dir),
                make_user_text("go"),
                make_command_execution(["cat", str(s_regular)], cwd=sub_dir),
                make_compacted(),
            ]
        )
        _, resp_no_ws = self.run_hook(self.make_hook_payload(rollout_no_ws, cwd=sub_dir))
        msg_no_ws = extract_additional_context(resp_no_ws)
        reg_line2 = next(ln for ln in msg_no_ws.splitlines() if ln.startswith("- `regular-ui`"))
        self.assertIn(f"path: `{s_regular}`", reg_line2)
        self.assertIn("Regular UI description omitted when visible.", reg_line2)

    # ------------------------------------------------------------------
    # 8. Multi-Round State Machine, Interrupts, PreTurn $skill, & replacement_history
    # ------------------------------------------------------------------

    def test_state_machine_three_window_states_failed_read_partial_read_and_preturn(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")
        s_c = self.write_skill(self.workspace / ".codex/skills", "skill-c")
        s_d = self.write_skill(self.workspace / ".codex/skills", "skill-d")
        s_e = self.write_skill(self.workspace / ".codex/skills", "skill-e")

        m1 = make_v1_marker_line(
            [
                {"name": "skill-a", "path": str(s_a), "origin": "manual"},
                {"name": "skill-b", "path": str(s_b), "origin": "manual"},
                {"name": "skill-c", "path": str(s_c), "origin": "auto"},
                {"name": "skill-d", "path": str(s_d), "origin": "manual"},
                {"name": "skill-e", "path": str(s_e), "origin": "manual"},
            ]
        )

        # State 1: Not started (no model activity after M, even with UserMessage item_completed) -> passthrough all!
        m_ab = make_v1_marker_line(
            [
                {"name": "skill-a", "path": str(s_a), "origin": "manual"},
                {"name": "skill-b", "path": str(s_b), "origin": "manual"},
            ]
        )
        r_not_started = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_skill_msg("skill-b", s_b),
                make_compacted(),
                make_developer_marker(m_ab + "\nNotice"),
                make_user_text("next msg"),
                make_event_msg("item_completed", {"item": {"type": "UserMessage"}}),
                make_compacted(),
            ]
        )
        _, resp_ns = self.run_hook(self.make_hook_payload(r_not_started))
        marker_ns = parse_marker_from_message(extract_additional_context(resp_ns))
        self.assertEqual({x["name"] for x in marker_ns["offered"]}, {"skill-a", "skill-b"})

        # State 2: Interrupted (turn_aborted after reading skill-a) -> skill-a retained, unread skill-b stays PENDING (not dropped)!
        r_aborted = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_skill_msg("skill-b", s_b),
                make_compacted(),
                make_developer_marker(
                    make_v1_marker_line(
                        [
                            {"name": "skill-a", "path": str(s_a), "origin": "manual"},
                            {"name": "skill-b", "path": str(s_b), "origin": "manual"},
                        ]
                    )
                    + "\nNotice"
                ),
                make_command_execution(["cat", str(s_a)], cwd=self.workspace),
                make_event_msg("turn_aborted"),
                make_compacted(),
            ]
        )
        _, resp_ab = self.run_hook(self.make_hook_payload(r_aborted))
        marker_ab = parse_marker_from_message(extract_additional_context(resp_ab))
        self.assertEqual({x["name"] for x in marker_ab["offered"]}, {"skill-a", "skill-b"})

        # State 2b: Commentary-only / unfinished tool call without task_complete or next user -> pending!
        r_unfinished = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_skill_msg("skill-b", s_b),
                make_compacted(),
                make_developer_marker(
                    make_v1_marker_line(
                        [
                            {"name": "skill-a", "path": str(s_a), "origin": "manual"},
                            {"name": "skill-b", "path": str(s_b), "origin": "manual"},
                        ]
                    )
                    + "\nNotice"
                ),
                make_assistant_msg("Let me reload skill-a first...", phase="commentary"),
                make_command_execution(["cat", str(s_a)], cwd=self.workspace),
                make_compacted(),
            ]
        )
        _, resp_unf = self.run_hook(self.make_hook_payload(r_unfinished))
        marker_unf = parse_marker_from_message(extract_additional_context(resp_unf))
        self.assertEqual({x["name"] for x in marker_unf["offered"]}, {"skill-a", "skill-b"})

        # State 3: Completed decision window:
        # - skill-a: complete read -> retained (keeps origin: manual)
        # - skill-b: failed read (exit_code=1) -> kept pending (NOT dropped!)
        # - skill-c: same-turn explicit <skill> after M (PreTurn $skill) -> retained & upgraded to manual!
        # - skill-d: partial read (head -n 10) ONLY -> NOT retained -> DROPPED!
        # - skill-e: unread -> DROPPED!
        r_completed = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_skill_msg("skill-b", s_b),
                make_command_execution(["cat", str(s_c)], cwd=self.workspace),
                make_skill_msg("skill-d", s_d),
                make_skill_msg("skill-e", s_e),
                make_compacted(),
                # Simulate resume/PreTurn where M precedes turn's user_text & <skill>
                make_developer_marker(m1 + "\nNotice"),
                make_user_text("$skill-c continue"),
                make_skill_msg("skill-c", s_c),
                make_command_execution(["cat", str(s_a)], cwd=self.workspace, exit_code=0),
                make_command_execution(["cat", str(s_b)], cwd=self.workspace, exit_code=1),
                make_command_execution(
                    ["/bin/zsh", "-lc", f"head -n 10 '{s_d}'"],
                    cwd=self.workspace,
                    parsed_cmd=[{"type": "read", "cmd": f"head -n 10 '{s_d}'", "path": str(s_d)}],
                ),
                make_assistant_msg("Kept a/c, dropped d/e.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp_comp = self.run_hook(self.make_hook_payload(r_completed))
        marker_comp = parse_marker_from_message(extract_additional_context(resp_comp))
        by_name = {x["name"]: x["origin"] for x in marker_comp["offered"]}
        self.assertEqual(by_name, {"skill-a": "manual", "skill-b": "manual", "skill-c": "manual"})

    def test_replacement_history_live_suffix_and_embedded_marker_ignored(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")

        old_embedded_marker = make_developer_marker(
            make_v1_marker_line([{"name": "skill-a", "path": str(s_a), "origin": "manual"}]) + "\nOld"
        )["payload"]
        surviving_b_item = make_skill_msg("skill-b", s_b)["payload"]

        # Compaction 1: replacement_history contains surviving skill-b AND an old embedded v1 marker!
        # Expected: old embedded marker does NOT suppress recovery; skill-b is excluded now (still live), only skill-a offered!
        r_cp1 = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_skill_msg("skill-b", s_b),
                make_compacted(replacement_history=[old_embedded_marker, surviving_b_item]),
            ]
        )
        _, resp1 = self.run_hook(self.make_hook_payload(r_cp1))
        msg1 = extract_additional_context(resp1)
        marker1 = parse_marker_from_message(msg1)
        self.assertEqual([x["name"] for x in marker1["offered"]], ["skill-a"])

        # Compaction 2: model dropped skill-a; skill-b was NOT in M1.offered so NOT dropped;
        # now cp2's replacement_history no longer contains skill-b -> skill-b MUST be offered now!
        r_cp2 = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_skill_msg("skill-b", s_b),
                make_compacted(replacement_history=[old_embedded_marker, surviving_b_item]),
                make_developer_marker(msg1),
                make_assistant_msg("Dropped skill-a.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(replacement_history=[]),
            ]
        )
        _, resp2 = self.run_hook(self.make_hook_payload(r_cp2))
        marker2 = parse_marker_from_message(extract_additional_context(resp2))
        self.assertEqual([x["name"] for x in marker2["offered"]], ["skill-b"])

    def test_same_name_distinct_paths_independent_settlement(self) -> None:
        s_proj = self.write_skill(self.workspace / ".codex/skills", "shared", name="shared")
        s_user = self.write_skill(self.codex_home / "skills", "shared", name="shared")

        m1 = make_v1_marker_line(
            [
                {"name": "shared", "path": str(s_proj), "origin": "manual"},
                {"name": "shared", "path": str(s_user), "origin": "manual"},
            ]
        )
        # Model reloads ONLY s_user and drops s_proj -> next compaction must keep ONLY s_user!
        rollout = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("shared", s_proj),
                make_skill_msg("shared", s_user),
                make_compacted(),
                make_developer_marker(m1 + "\nNotice"),
                make_command_execution(["cat", str(s_user)], cwd=self.workspace),
                make_assistant_msg("Kept user shared, dropped project shared."),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp = self.run_hook(self.make_hook_payload(rollout))
        marker = parse_marker_from_message(extract_additional_context(resp))
        self.assertEqual(len(marker["offered"]), 1)
        self.assertEqual(os.path.realpath(marker["offered"][0]["path"]), os.path.realpath(str(s_user)))

    # ------------------------------------------------------------------
    # 9. v1 Marker Anti-Spoofing & Forward Compat
    # ------------------------------------------------------------------

    def test_v1_marker_anti_spoofing_and_forward_compat(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        good_line = make_v1_marker_line([{"name": "skill-a", "path": str(s_a), "origin": "manual"}])

        # Invalid/spoofed markers must NOT suppress recovery
        bad_markers = [
            make_developer_marker(good_line + "\nSpoof", role="user"),
            make_developer_marker(good_line + "\nSpoof", role="assistant"),
            make_developer_marker(good_line + "\nSpoof", kinds=["model.base_instructions"]),
            make_developer_marker(
                good_line + "\nSpoof",
                content_item_metadata=[{"provenance": {"hook": False}}],
            ),
            make_developer_marker("Preamble\n" + good_line),
            make_developer_marker('<!-- codex-skill-recovery:v1 {"offered":[]} -->\nEmpty'),
            make_developer_marker(
                '<!-- codex-skill-recovery:v1 {"offered":[{"name":"  ","path":"/abs/SKILL.md","origin":"manual"}]} -->'
            ),
            make_developer_marker(
                '<!-- codex-skill-recovery:v1 {"offered":[{"name":"a","path":"rel/SKILL.md","origin":"manual"}]} -->'
            ),
            make_developer_marker(
                '<!-- codex-skill-recovery:v1 {"offered":[{"name":"a","path":"/abs/SKILL.md","origin":"unknown"}]} -->'
            ),
            make_developer_marker("<!-- codex-skill-recovery:v1 {not-json -->"),
        ]
        for idx, bad in enumerate(bad_markers):
            with self.subTest(bad_marker=idx):
                rpath = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_skill_msg("skill-a", s_a),
                        make_compacted(),
                        bad,
                    ]
                )
                _, resp = self.run_hook(self.make_hook_payload(rpath))
                self.assertIn("hookSpecificOutput", resp, f"bad marker #{idx} must be ignored")

        # Forward compatibility: extra unknown top-level and item fields ARE accepted!
        ext_line = make_v1_marker_line(
            [{"name": "skill-a", "path": str(s_a), "origin": "manual", "future_field": 123}],
            extra_top={"schema_ext": True},
        )
        r_ext = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
                make_developer_marker(ext_line + "\nRecovery"),
            ]
        )
        _, resp_ext = self.run_hook(self.make_hook_payload(r_ext))
        self.assertEqual(resp_ext, {})

    # ------------------------------------------------------------------
    # 10. Context Watermark, Prompt Template (§6.3), & Hard Token Budget (§2.3)
    # ------------------------------------------------------------------

    def test_watermark_and_prompt_template_contract(self) -> None:
        s_a = self.write_skill(
            self.workspace / ".codex/skills",
            "release-guard",
            description="Enforce release checklist.",
            openai_yaml="policy:\n  allow_implicit_invocation: false\n",
        )
        # 1. Both total_tokens and model_context_window after compaction (pre-compaction token_count ignored)
        r_both = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("release-guard", s_a),
                make_token_count(999999, 999999),
                make_compacted(),
                make_token_count(38100, 475000),
            ]
        )
        _, resp_both = self.run_hook(self.make_hook_payload(r_both))
        msg_both = extract_additional_context(resp_both)
        self.assertIn("Context after compaction: ~38.1k / 475.0k tokens (context window)", msg_both)
        self.assertIn("whose full body is not already attached in the current user turn", msg_both)
        self.assertIn("using your available file-reading or shell tool", msg_both)
        self.assertIn("briefly report your decision to the user in one concise line", msg_both)
        self.assertNotIn("read_file", msg_both)
        self.assertNotIn("exec_command", msg_both)
        self.assertNotIn("status:", msg_both)

        # 2. Only total_tokens after compaction
        r_only = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("release-guard", s_a),
                make_compacted(),
                make_token_count(38100, None),
            ]
        )
        _, resp_only = self.run_hook(self.make_hook_payload(r_only))
        msg_only = extract_additional_context(resp_only)
        self.assertIn("Context after compaction: ~38.1k tokens\n", msg_only)

        # 3. No token_count after compaction -> line omitted (even though pre-compaction had one)
        r_none = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("release-guard", s_a),
                make_token_count(120000, 475000),
                make_compacted(),
            ]
        )
        _, resp_none = self.run_hook(self.make_hook_payload(r_none))
        msg_none = extract_additional_context(resp_none)
        self.assertNotIn("Context after compaction:", msg_none)

    def test_hard_token_budget_three_tier_degradation_and_single_overflow_noop(self) -> None:
        # Build many skills with long paths & descriptions to trigger Tier 3 priority truncation
        recs: List[Dict[str, Any]] = [make_session_meta(cwd=self.workspace)]
        long_desc = "Detailed operational workflow description " * 5
        auto_skills: List[Path] = []
        for idx in range(45):
            sp = self.write_skill(
                self.workspace / ".codex/skills",
                f"auto-skill-{idx:02d}-with-a-reasonably-long-directory-name-for-budget-testing",
                name=f"auto-skill-{idx:02d}",
                description=long_desc,
            )
            auto_skills.append(sp)
            recs.append(make_command_execution(["cat", str(sp)], cwd=self.workspace))

        # High-priority manual + manual-only skills activated at the end
        s_top1 = self.write_skill(
            self.workspace / ".codex/skills",
            "top-manual-locked-1",
            description=long_desc,
            openai_yaml="policy:\n  allow_implicit_invocation: false\n",
        )
        s_top2 = self.write_skill(
            self.workspace / ".codex/skills",
            "top-manual-regular-2",
            description=long_desc,
        )
        recs.append(make_skill_msg("top-manual-regular-2", s_top2))
        recs.append(make_skill_msg("top-manual-locked-1", s_top1))
        recs.append(make_compacted())

        rollout = self.write_rollout(recs)
        _, resp = self.run_hook(self.make_hook_payload(rollout))
        msg = extract_additional_context(resp)

        # Hard budget invariant: ceil(utf8_bytes / 4) <= 2200
        est_tokens = (len(msg.encode("utf-8")) + 3) // 4
        self.assertLessEqual(est_tokens, 2200)

        # Marker offered MUST strictly match body candidate lines 1:1
        marker = parse_marker_from_message(msg)
        offered_names = [x["name"] for x in marker["offered"]]
        body_names = [
            ln.split("`")[1] for ln in msg.splitlines() if ln.startswith("- `")
        ]
        self.assertEqual(offered_names, body_names)
        self.assertLess(len(offered_names), 47, "should have truncated candidate list to fit budget")

        # Priority order: manual+manual-only first, then manual, then auto most-recent first
        self.assertEqual(offered_names[0], "top-manual-locked-1")
        self.assertEqual(offered_names[1], "top-manual-regular-2")
        self.assertEqual(offered_names[2], "auto-skill-44")

        # Single item that cannot fit even in compact mode -> returns None (silent {})
        huge_item = [
            {
                "realpath": "/" + "x" * 10000 + "/SKILL.md",
                "name": "huge",
                "path": "/" + "x" * 10000 + "/SKILL.md",
                "origin": "manual",
                "manual_only": "yes",
                "size_bytes": 100,
                "description": "d",
                "is_system": False,
                "is_ambiguous": False,
                "in_visible_catalog": False,
                "last_active_seq": 1,
            }
        ]
        self.assertIsNone(HOOK_MOD.build_budgeted_recovery_message(huge_item))

        # Tier 1 & Tier 2 degradation using custom max_tokens boundary
        sample_items = [
            {
                "realpath": str(s_top1),
                "name": "top-manual-locked-1",
                "path": str(s_top1),
                "origin": "manual",
                "manual_only": "yes",
                "size_bytes": 500,
                "description": long_desc,
                "is_system": False,
                "is_ambiguous": False,
                "in_visible_catalog": False,
                "last_active_seq": 2,
            },
            {
                "realpath": str(s_top2),
                "name": "top-manual-regular-2",
                "path": str(s_top2),
                "origin": "manual",
                "manual_only": "no",
                "size_bytes": 500,
                "description": long_desc,
                "is_system": False,
                "is_ambiguous": False,
                "in_visible_catalog": False,
                "last_active_seq": 1,
            },
        ]
        # Tier 0 / Tier 1 / Tier 2 behavioral & UTF-8 budget assertions (no private renderer comparison)
        res_t0 = HOOK_MOD.build_budgeted_recovery_message(sample_items, max_tokens=2200)
        assert res_t0 is not None
        t0_tok = (len(res_t0.encode("utf-8")) + 3) // 4
        self.assertIn("Detailed operational workflow description", res_t0)
        self.assertIn("1. Judge each skill", res_t0)
        self.assertEqual([x["name"] for x in parse_marker_from_message(res_t0)["offered"]], ["top-manual-locked-1", "top-manual-regular-2"])

        # Shrink budget below Tier 0 to force Tier 1 (full rules, descriptions stripped, all candidates kept)
        res_t1 = HOOK_MOD.build_budgeted_recovery_message(sample_items, max_tokens=t0_tok - 1)
        assert res_t1 is not None
        t1_tok = (len(res_t1.encode("utf-8")) + 3) // 4
        self.assertLessEqual(t1_tok, t0_tok - 1)
        self.assertNotIn("Detailed operational workflow description", res_t1)
        self.assertIn("1. Judge each skill", res_t1)
        t1_offered = [x["name"] for x in parse_marker_from_message(res_t1)["offered"]]
        t1_body = [ln.split("`")[1] for ln in res_t1.splitlines() if ln.startswith("- `")]
        self.assertEqual(t1_offered, ["top-manual-locked-1", "top-manual-regular-2"])
        self.assertEqual(t1_offered, t1_body)

        # Shrink budget below Tier 1 to force Tier 2 (compact rules, no descriptions, all candidates kept)
        res_t2 = HOOK_MOD.build_budgeted_recovery_message(sample_items, max_tokens=t1_tok - 1)
        assert res_t2 is not None
        t2_tok = (len(res_t2.encode("utf-8")) + 3) // 4
        self.assertLessEqual(t2_tok, t1_tok - 1)
        self.assertNotIn("Detailed operational workflow description", res_t2)
        self.assertNotIn("1. Judge each skill", res_t2)
        self.assertIn("Compaction removed previously loaded skill bodies.", res_t2)
        t2_offered = [x["name"] for x in parse_marker_from_message(res_t2)["offered"]]
        t2_body = [ln.split("`")[1] for ln in res_t2.splitlines() if ln.startswith("- `")]
        self.assertEqual(t2_offered, ["top-manual-locked-1", "top-manual-regular-2"])
        self.assertEqual(t2_offered, t2_body)

        # Truncated items NOT placed in M.offered remain pending (not dropped) on next compaction!
        offered_set = set(offered_names)
        unoffered_newest = next(
            f"auto-skill-{i:02d}" for i in range(44, -1, -1) if f"auto-skill-{i:02d}" not in offered_set
        )
        recs_next = list(recs) + [
            make_developer_marker(msg),
            make_assistant_msg("Dropping all offered skills.", phase="final_answer"),
            make_event_msg("task_complete"),
            make_compacted(),
        ]
        rollout_next = self.write_rollout(recs_next, filename="rollout-budget-round2.jsonl")
        _, resp_next = self.run_hook(self.make_hook_payload(rollout_next))
        marker_next = parse_marker_from_message(extract_additional_context(resp_next))
        next_names = {x["name"] for x in marker_next["offered"]}
        self.assertIn(unoffered_newest, next_names)
        self.assertNotIn("top-manual-locked-1", next_names)

    def test_symlink_realpath_cold_zst_reconstruction_post_cp_dedup_and_shell_edges(self) -> None:
        # 1. Symlinked skill directory: invoked via symlink path, reloaded via real target path -> retained!
        real_root = self.tmpdir / "real_skills"
        real_skill = self.write_skill(real_root, "sym-skill", name="sym-skill")
        link_dir = self.codex_home / "skills" / "sym-skill"
        link_dir.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(str(real_skill.parent), str(link_dir))
        sym_skill_path = link_dir / "SKILL.md"

        m_sym = make_v1_marker_line([{"name": "sym-skill", "path": str(sym_skill_path), "origin": "manual"}])
        r_sym = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("sym-skill", sym_skill_path),
                make_compacted(),
                make_developer_marker(m_sym + "\nNotice"),
                make_command_execution(["cat", str(real_skill)], cwd=self.workspace),
                make_assistant_msg("Reloaded sym-skill."),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp_sym = self.run_hook(self.make_hook_payload(r_sym))
        marker_sym = parse_marker_from_message(extract_additional_context(resp_sym))
        self.assertEqual([x["name"] for x in marker_sym["offered"]], ["sym-skill"])
        self.assertEqual(marker_sym["offered"][0]["origin"], "manual")

        # 2. Cold .zst parent history: skill-a reconstructed from M.offered when reloaded, skill-b dropped
        s_a = self.write_skill(self.workspace / ".codex/skills", "cold-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "cold-b")
        s_c = self.write_skill(self.workspace / ".codex/skills", "cold-c")
        (self.archived_dir / "rollout-missing-parent.jsonl.zst").write_bytes(b"ZST")
        m_cold = make_v1_marker_line(
            [
                {"name": "cold-a", "path": str(s_a), "origin": "manual"},
                {"name": "cold-b", "path": str(s_b), "origin": "auto"},
            ]
        )
        r_cold = self.write_rollout(
            [
                make_session_meta(
                    thread_id="cold-child",
                    cwd=self.workspace,
                    history_base={"thread_id": "missing-parent", "end_ordinal_exclusive": 100},
                ),
                make_compacted(),
                make_developer_marker(m_cold + "\nNotice"),
                make_command_execution(["cat", str(s_a)], cwd=self.workspace),
                make_assistant_msg("Kept cold-a."),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp_cold = self.run_hook(self.make_hook_payload(r_cold))
        marker_cold = parse_marker_from_message(extract_additional_context(resp_cold))
        self.assertEqual(
            [(x["name"], x["origin"]) for x in marker_cold["offered"]],
            [("cold-a", "manual")],
        )

        # 3. post_cp deduplication: explicit <skill> and complete read in post_cp excluded; partial head -n 10 kept!
        r_dedup = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("cold-a", s_a),
                make_skill_msg("cold-b", s_b),
                make_skill_msg("cold-c", s_c),
                make_compacted(),
                make_skill_msg("cold-a", s_a),
                make_command_execution(["cat", str(s_b)], cwd=self.workspace),
                make_command_execution(
                    ["/bin/zsh", "-lc", f"head -n 10 '{s_c}'"],
                    cwd=self.workspace,
                    parsed_cmd=[{"type": "read", "cmd": f"head -n 10 '{s_c}'", "path": str(s_c)}],
                ),
            ]
        )
        _, resp_dedup = self.run_hook(self.make_hook_payload(r_dedup))
        marker_dedup = parse_marker_from_message(extract_additional_context(resp_dedup))
        self.assertEqual([x["name"] for x in marker_dedup["offered"]], ["cold-c"])

        # 4. Shell parser edge cases: pipelines, < stdin redir, tilde quoting, cd with ||/|, tail +1, sed -ne/-e regex i
        s_home = self.write_skill(self.fake_home / ".agents/skills", "tilde-skill")
        rp_a = os.path.realpath(str(s_a))
        rp_home = os.path.realpath(str(s_home))
        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.fake_home), "CODEX_HOME": str(self.codex_home)}):
            # Pipe to head -n 15 -> partial
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"cat '{s_a}' | head -n 15", str(self.workspace)),
                [(rp_a, False)],
            )
            # Pipe to > /dev/null -> discarded
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"cat '{s_a}' | cat > /dev/null", str(self.workspace)),
                [],
            )
            # Upstream non-read piped to cat SKILL.md -> complete
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"echo hi | cat '{s_a}'", str(self.workspace)),
                [(rp_a, True)],
            )
            # tail -n +1 -> complete; tail -n 20 -> partial; head -n 21 -> complete
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"tail -n +1 '{s_a}'", str(self.workspace)),
                [(rp_a, True)],
            )
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"tail -n 20 '{s_a}'", str(self.workspace)),
                [(rp_a, False)],
            )
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"head -n 21 '{s_a}'", str(self.workspace)),
                [(rp_a, True)],
            )
            # sed -ne and sed -e with regex 'i' flag (NOT -i in-place!)
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"sed -ne '1,120p' '{s_a}'", str(self.workspace)),
                [(rp_a, True)],
            )
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"sed -e 's/foo/bar/gi' '{s_a}'", str(self.workspace)),
                [(rp_a, True)],
            )
            # awk -i inplace rejected; bat/less/more and stdin `<` accepted
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"awk -i inplace '{{print}}' '{s_a}'", str(self.workspace)),
                [],
            )
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"bat --style plain '{s_a}'", str(self.workspace)),
                [(rp_a, True)],
            )
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(f"cat < '{s_a}'", str(self.workspace)),
                [(rp_a, True)],
            )
            # Unquoted ~ expands; single-quoted '~' does NOT expand
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command("cat ~/.agents/skills/tilde-skill/SKILL.md", str(self.workspace)),
                [(rp_home, True)],
            )
            self.assertNotEqual(
                HOOK_MOD.extract_reads_from_shell_command("cat '~/.agents/skills/tilde-skill/SKILL.md'", str(self.workspace)),
                [(rp_home, True)],
            )
            # cd across `|` or `||` must NOT mutate cwd for subsequent statements
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(
                    "cd .codex/skills/cold-a | cat .codex/skills/cold-a/SKILL.md", str(self.workspace)
                ),
                [(rp_a, True)],
            )
            self.assertEqual(
                HOOK_MOD.extract_reads_from_shell_command(
                    "cd .codex/skills/cold-a || true; cat .codex/skills/cold-a/SKILL.md", str(self.workspace)
                ),
                [(rp_a, True)],
            )

        # 5. cwd fallback from turn_context when hook stdin omits cwd
        r_cwd = self.write_rollout(
            [
                make_session_meta(cwd="/nonexistent/old"),
                {"type": "turn_context", "payload": {"cwd": str(self.workspace)}},
                make_command_execution(["cat", ".codex/skills/cold-a/SKILL.md"], cwd=self.workspace),
                make_compacted(),
            ]
        )
        payload_no_cwd = {"hook_event_name": "SessionStart", "source": "compact", "transcript_path": str(r_cwd)}
        _, resp_cwd = self.run_hook(payload_no_cwd)
        marker_cwd = parse_marker_from_message(extract_additional_context(resp_cwd))
        self.assertEqual([x["name"] for x in marker_cwd["offered"]], ["cold-a"])

    # ------------------------------------------------------------------
    # 11. Code-Review Regressions: Blocking, Important, & E2E Coverage
    # ------------------------------------------------------------------

    def test_blocking_turn_aborted_before_first_model_output(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        m_a = make_v1_marker_line([{"name": "skill-a", "path": str(s_a), "origin": "manual"}])

        # Case 1: M -> immediate turn_aborted (before any model output) -> next user msg -> normal answer -> compact
        r_immediate = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("start"),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
                make_developer_marker(m_a + "\nNotice"),
                make_event_msg("turn_aborted"),
                make_user_text("next question"),
                make_assistant_msg("Normal answer without reloading.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp1 = self.run_hook(self.make_hook_payload(r_immediate))
        marker1 = parse_marker_from_message(extract_additional_context(resp1))
        self.assertEqual([(x["name"], x["origin"]) for x in marker1["offered"]], [("skill-a", "manual")])

        # Case 2: M -> user msg -> turn_aborted before model output -> next user msg -> normal answer -> compact
        r_after_user = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
                make_developer_marker(m_a + "\nNotice"),
                make_user_text("aborted prompt"),
                make_event_msg("turn_aborted"),
                make_user_text("follow-up"),
                make_assistant_msg("Answered.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp2 = self.run_hook(self.make_hook_payload(r_after_user))
        marker2 = parse_marker_from_message(extract_additional_context(resp2))
        self.assertEqual([(x["name"], x["origin"]) for x in marker2["offered"]], [("skill-a", "manual")])

    def test_blocking_parsed_cmd_read_with_raw_pipe_truncation_and_redirect(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")

        # 1. post_cp dedup: `cat a/SKILL.md | head -n 5` with Codex parsed_cmd stripping `| head -n 5` -> NOT deduped!
        r_post_head = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
                make_command_execution(
                    ["/bin/zsh", "-lc", "cat .codex/skills/skill-a/SKILL.md | head -n 5"],
                    cwd=self.workspace,
                    parsed_cmd=[
                        {
                            "type": "read",
                            "cmd": "cat .codex/skills/skill-a/SKILL.md",
                            "name": "SKILL.md",
                            "path": ".codex/skills/skill-a/SKILL.md",
                        }
                    ],
                ),
            ]
        )
        _, resp_ph = self.run_hook(self.make_hook_payload(r_post_head))
        marker_ph = parse_marker_from_message(extract_additional_context(resp_ph))
        self.assertEqual([x["name"] for x in marker_ph["offered"]], ["skill-a"])

        # 2. Leading `cd` + `| head -n 5` in decision window -> NOT settled as retained (dropped on complete window)!
        m_ab = make_v1_marker_line(
            [
                {"name": "skill-a", "path": str(s_a), "origin": "manual"},
                {"name": "skill-b", "path": str(s_b), "origin": "manual"},
            ]
        )
        r_win_head = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_skill_msg("skill-b", s_b),
                make_compacted(),
                make_developer_marker(m_ab + "\nNotice"),
                make_command_execution(
                    ["/bin/zsh", "-lc", "cd .codex/skills/skill-a && cat SKILL.md | head -n 5"],
                    cwd=self.workspace,
                    parsed_cmd=[
                        {
                            "type": "read",
                            "cmd": "cat SKILL.md",
                            "name": "SKILL.md",
                            "path": ".codex/skills/skill-a/SKILL.md",
                        }
                    ],
                ),
                make_command_execution(
                    ["/bin/zsh", "-lc", "cd .codex/skills/skill-b && cat SKILL.md"],
                    cwd=self.workspace,
                    parsed_cmd=[
                        {
                            "type": "read",
                            "cmd": "cat SKILL.md",
                            "name": "SKILL.md",
                            "path": ".codex/skills/skill-b/SKILL.md",
                        }
                    ],
                ),
                make_assistant_msg("Done.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp_wh = self.run_hook(self.make_hook_payload(r_win_head))
        marker_wh = parse_marker_from_message(extract_additional_context(resp_wh))
        self.assertEqual([x["name"] for x in marker_wh["offered"]], ["skill-b"])

        # 3. `cat ... | wc -l` and `cat ... > /dev/null` even with parsed_cmd.read -> discarded (no auto discovery!)
        for cmd_str in (
            "cat .codex/skills/skill-a/SKILL.md | wc -l",
            "cat .codex/skills/skill-a/SKILL.md > /dev/null",
        ):
            with self.subTest(discarded_parsed_cmd=cmd_str):
                r_disc = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_command_execution(
                            ["/bin/zsh", "-lc", cmd_str],
                            cwd=self.workspace,
                            parsed_cmd=[
                                {
                                    "type": "read",
                                    "cmd": "cat .codex/skills/skill-a/SKILL.md",
                                    "name": "SKILL.md",
                                    "path": ".codex/skills/skill-a/SKILL.md",
                                }
                            ],
                        ),
                        make_compacted(),
                    ]
                )
                _, resp_disc = self.run_hook(self.make_hook_payload(r_disc))
                self.assertEqual(resp_disc, {})

    def test_blocking_strict_passthrough_metadata_alignment_and_provenance(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        uninstalled = self.workspace / "uninstalled_dir" / "SKILL.md"
        uninstalled.parent.mkdir(parents=True, exist_ok=True)
        uninstalled.write_text("---\nname: spoofed\n---\nbody\n", encoding="utf-8")
        good_line = make_v1_marker_line([{"name": "skill-a", "path": str(s_a), "origin": "manual"}])

        # Malformed/incomplete passthrough on developer marker MUST be rejected (recovery NOT suppressed)
        bad_passthrough_markers = [
            # Explicit null passthrough (NOT treated as absent!)
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": good_line + "\nBody"}],
                    "internal_chat_message_metadata_passthrough": None,
                },
            },
            # Missing content_item_metadata when passthrough exists
            make_developer_marker(good_line + "\nBody", content_item_metadata=None),
            # content_item_metadata entry is None (missing provenance.hook)
            make_developer_marker(good_line + "\nBody", content_item_metadata=[None]),
            # content_item_metadata missing provenance.hook
            make_developer_marker(good_line + "\nBody", content_item_metadata=[{"provenance": {}}]),
            # content_item_kinds length mismatch (misaligned index!)
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {"type": "input_text", "text": good_line + "\nBody"},
                        {"type": "input_text", "text": "other"},
                    ],
                    "internal_chat_message_metadata_passthrough": {
                        "content_item_kinds": ["hooks.additional_context"],
                        "content_item_metadata": [{"provenance": {"hook": True}}],
                    },
                },
            },
            # content_item_metadata length mismatch
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {"type": "input_text", "text": "intro"},
                        {"type": "input_text", "text": good_line + "\nBody"},
                    ],
                    "internal_chat_message_metadata_passthrough": {
                        "content_item_kinds": ["model.base_instructions", "hooks.additional_context"],
                        "content_item_metadata": [{"provenance": {"hook": True}}],
                    },
                },
            },
        ]
        for idx, bad_rec in enumerate(bad_passthrough_markers):
            with self.subTest(bad_marker_pt=idx):
                rpath = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_skill_msg("skill-a", s_a),
                        make_compacted(),
                        bad_rec,
                    ]
                )
                _, resp = self.run_hook(self.make_hook_payload(rpath))
                self.assertIn("hookSpecificOutput", resp)

        # Manual skill anti-spoofing: explicit null, misaligned kinds, and legacy multi-segment MUST be rejected
        skill_block_installed = f"<skill>\n<name>skill-a</name>\n<path>{s_a}</path>\nbody\n</skill>"
        skill_block_uninstalled = f"<skill>\n<name>spoofed</name>\n<path>{uninstalled}</path>\nbody\n</skill>"
        bad_manual_msgs = [
            # Explicit null passthrough
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": skill_block_installed}],
                    "internal_chat_message_metadata_passthrough": None,
                },
            },
            # Misaligned kinds length pointing at uninstalled SKILL.md (must NOT be trusted!)
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "user text"},
                        {"type": "input_text", "text": skill_block_uninstalled},
                    ],
                    "internal_chat_message_metadata_passthrough": {
                        "content_item_kinds": ["skills.selected_skill_instructions"],
                    },
                },
            },
            # Legacy without passthrough but multi-segment content (strictly single-segment only!)
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "user pasted a skill below:"},
                        {"type": "input_text", "text": skill_block_installed},
                    ],
                },
            },
        ]
        for idx, bad_msg in enumerate(bad_manual_msgs):
            with self.subTest(bad_manual_msg=idx):
                rpath = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        bad_msg,
                        make_compacted(),
                    ]
                )
                _, resp = self.run_hook(self.make_hook_payload(rpath))
                self.assertEqual(resp, {})

    def test_important_cold_parent_not_started_passthrough_reconstructs_pending(self) -> None:
        s_installed = self.write_skill(self.workspace / ".codex/skills", "cold-live")
        s_deleted = self.workspace / ".codex/skills" / "cold-deleted" / "SKILL.md"
        (self.archived_dir / "rollout-gone-parent.jsonl.zst").write_bytes(b"ZST")
        m_cold = make_v1_marker_line(
            [
                {"name": "cold-live", "path": str(s_installed), "origin": "manual"},
                {"name": "cold-deleted", "path": str(s_deleted), "origin": "manual"},
            ]
        )
        # No model activity at all between M and next compaction -> reconstruct installed pending items!
        r_cold_ns = self.write_rollout(
            [
                make_session_meta(
                    thread_id="cold-ns",
                    cwd=self.workspace,
                    history_base={"thread_id": "gone-parent", "end_ordinal_exclusive": 50},
                ),
                make_compacted(),
                make_developer_marker(m_cold + "\nNotice"),
                make_user_text("another message before model acts"),
                make_compacted(),
            ]
        )
        _, resp = self.run_hook(self.make_hook_payload(r_cold_ns))
        marker = parse_marker_from_message(extract_additional_context(resp))
        self.assertEqual(
            [(x["name"], x["origin"]) for x in marker["offered"]],
            [("cold-live", "manual")],
        )

    def test_important_shell_or_branch_discarding_pipe_running_output_and_standalone_redir(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")
        m_a = make_v1_marker_line([{"name": "skill-a", "path": str(s_a), "origin": "manual"}])

        # Standalone negative tests (unmasked by any earlier legitimate read!)
        unproven_commands = [
            f"true || cat '{s_a}'",
            f"cat '{s_a}' || true",
            f"cat '{s_a}' | wc -l",
            f"cat '{s_a}' > '{s_b}'",
        ]
        for cmd_str in unproven_commands:
            with self.subTest(unproven_cmd=cmd_str):
                # 1. Must NOT discover skill-a or skill-b in Epoch 0
                r_disc = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_command_execution(["/bin/zsh", "-lc", cmd_str], cwd=self.workspace),
                        make_compacted(),
                    ]
                )
                _, resp_disc = self.run_hook(self.make_hook_payload(r_disc))
                self.assertEqual(resp_disc, {})

                # 2. Must NOT settle complete reload in decision window (skill-a gets dropped on complete window)
                r_win = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_skill_msg("skill-a", s_a),
                        make_compacted(),
                        make_developer_marker(m_a + "\nNotice"),
                        make_command_execution(["/bin/zsh", "-lc", cmd_str], cwd=self.workspace),
                        make_assistant_msg("Done.", phase="final_answer"),
                        make_event_msg("task_complete"),
                        make_compacted(),
                    ]
                )
                _, resp_win = self.run_hook(self.make_hook_payload(r_win))
                self.assertEqual(resp_win, {})

        # 3. Indeterminate `Process running with session ID ...` function_call_output:
        #    Must NOT discover skill-a as auto AND must NOT settle complete reload in decision window!
        r_running_disc = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_function_call("fc-run", "exec_command", {"cmd": f"cat '{s_a}'"}),
                make_function_call_output("fc-run", "Process running with session ID 42\n"),
                make_compacted(),
            ]
        )
        _, resp_rd = self.run_hook(self.make_hook_payload(r_running_disc))
        self.assertEqual(resp_rd, {})

        r_running_win = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
                make_developer_marker(m_a + "\nNotice"),
                make_function_call("fc-run2", "exec_command", {"cmd": f"cat '{s_a}'"}),
                make_function_call_output("fc-run2", "Process running with session ID 42\n"),
                make_assistant_msg("Done.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp_rw = self.run_hook(self.make_hook_payload(r_running_win))
        self.assertEqual(resp_rw, {})

    def test_important_history_base_bounds_checked_before_recursion(self) -> None:
        s_gp = self.write_skill(self.workspace / ".codex/skills", "gp-skill")
        s_leaf = self.write_skill(self.workspace / ".codex/skills", "leaf-skill")

        gp_path = self.sessions_dir / "rollout-gp.jsonl"
        mid_path = self.sessions_dir / "rollout-mid.jsonl"
        self.write_rollout(
            [
                make_session_meta(thread_id="gp", cwd=self.workspace, ordinal=0),
                make_skill_msg("gp-skill", s_gp, ordinal=1),
            ],
            path=gp_path,
        )
        self.write_rollout(
            [
                make_session_meta(
                    thread_id="mid",
                    cwd=self.workspace,
                    history_base={"thread_id": "gp", "end_ordinal_exclusive": 10},
                    ordinal=0,
                ),
            ],
            path=mid_path,
        )

        # Case 1: end_byte_offset=1 on mid excludes mid's session_meta -> must NOT recurse into gp!
        leaf_byte = self.write_rollout(
            [
                make_session_meta(
                    thread_id="leaf-b",
                    cwd=self.workspace,
                    history_base={"thread_id": "mid", "end_byte_offset": 1, "end_ordinal_exclusive": 10},
                    ordinal=0,
                ),
                make_skill_msg("leaf-skill", s_leaf, ordinal=1),
                make_compacted(ordinal=2),
            ],
            filename="rollout-leaf-b.jsonl",
        )
        _, resp_b = self.run_hook(self.make_hook_payload(leaf_byte))
        marker_b = parse_marker_from_message(extract_additional_context(resp_b))
        self.assertEqual([x["name"] for x in marker_b["offered"]], ["leaf-skill"])

        # Case 2: end_ordinal_exclusive=0 on mid excludes mid's session_meta -> must NOT recurse into gp!
        leaf_ord = self.write_rollout(
            [
                make_session_meta(
                    thread_id="leaf-o",
                    cwd=self.workspace,
                    history_base={"thread_id": "mid", "end_ordinal_exclusive": 0},
                    ordinal=0,
                ),
                make_skill_msg("leaf-skill", s_leaf, ordinal=1),
                make_compacted(ordinal=2),
            ],
            filename="rollout-leaf-o.jsonl",
        )
        _, resp_o = self.run_hook(self.make_hook_payload(leaf_ord))
        marker_o = parse_marker_from_message(extract_additional_context(resp_o))
        self.assertEqual([x["name"] for x in marker_o["offered"]], ["leaf-skill"])

    def test_important_rollback_clears_primary_compacted_and_restores_legacy_boundary(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")

        # Valid legacy context_compacted -> new user turn with primary `compacted` -> rolled back!
        rollout = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("turn 1"),
                make_skill_msg("skill-a", s_a),
                make_event_msg("context_compacted"),
                make_user_text("turn 2 to be rolled back"),
                make_skill_msg("skill-b", s_b),
                make_compacted(),
                make_event_msg("thread_rolled_back", {"num_turns": 1}),
            ]
        )
        _, resp = self.run_hook(self.make_hook_payload(rollout))
        marker = parse_marker_from_message(extract_additional_context(resp))
        self.assertEqual([x["name"] for x in marker["offered"]], ["skill-a"])

    def test_important_window_settlement_preserves_true_recency_order(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a", description="Desc A")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b", description="Desc B")
        m_ab = make_v1_marker_line(
            [
                {"name": "skill-a", "path": str(s_a), "origin": "manual"},
                {"name": "skill-b", "path": str(s_b), "origin": "manual"},
            ]
        )

        # Offered order is [A, B], but window reads B FIRST and A SECOND -> A MUST have higher recency!
        rollout = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_skill_msg("skill-b", s_b),
                make_compacted(),
                make_developer_marker(m_ab + "\nNotice"),
                make_command_execution(["cat", str(s_b)], cwd=self.workspace),
                make_command_execution(["cat", str(s_a)], cwd=self.workspace),
                make_assistant_msg("Reloaded both.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.fake_home), "CODEX_HOME": str(self.codex_home)}):
            scan = HOOK_MOD.scan_rollout_events(rollout, self.codex_home, str(self.workspace))
            skill_files = HOOK_MOD.discover_skill_files(str(self.workspace), self.codex_home, [], [])
            by_rp, by_name = HOOK_MOD.load_skill_index(skill_files)
            resolved = HOOK_MOD.replay_active_skills(
                scan["epochs"],
                scan["post_cp"],
                by_rp,
                by_name,
                None,
                prefix_truncated=scan["prefix_truncated"],
            )
        by_n = {it["name"]: it for it in resolved}
        self.assertGreater(by_n["skill-a"]["last_active_seq"], by_n["skill-b"]["last_active_seq"])

        # Under a tight budget just below Tier 2 for 2 items, Tier 3 MUST choose only the more recently read skill-a!
        msg_t0 = HOOK_MOD.build_budgeted_recovery_message(resolved, max_tokens=2200)
        assert msg_t0 is not None
        msg_t1 = HOOK_MOD.build_budgeted_recovery_message(
            resolved, max_tokens=HOOK_MOD.codex_token_estimate(msg_t0) - 1
        )
        assert msg_t1 is not None
        msg_t2 = HOOK_MOD.build_budgeted_recovery_message(
            resolved, max_tokens=HOOK_MOD.codex_token_estimate(msg_t1) - 1
        )
        assert msg_t2 is not None
        two_item_tight = HOOK_MOD.build_budgeted_recovery_message(
            resolved, max_tokens=HOOK_MOD.codex_token_estimate(msg_t2) - 1
        )
        assert two_item_tight is not None
        picked = [x["name"] for x in parse_marker_from_message(two_item_tight)["offered"]]
        self.assertEqual(picked, ["skill-a"])

    def test_important_world_state_skill_md_boundary_and_root_dedup(self) -> None:
        plug_root = self.tmpdir / "plug_skills"
        s_ok = self.write_skill(plug_root, "alpha")
        note_txt = plug_root / "notes.txt"
        note_txt.write_text("just a note", encoding="utf-8")
        sym_root = self.tmpdir / "plug_skills_link"
        os.symlink(str(plug_root), str(sym_root))

        body = (
            "### Skill roots\n"
            f"- `r0` = `{plug_root}`\n"
            "### Available skills\n"
            "- alpha: ok (file: r0/alpha/SKILL.md)\n"
            "- notes: bad (file: r0/notes.txt)\n"
            f"- readme: bad (file: {self.tmpdir / 'README.md'})\n"
        )
        roots, files = HOOK_MOD.parse_world_state_host_skills(body)
        self.assertEqual(roots, [plug_root])
        self.assertEqual(files, [s_ok])

        # Repeated roots (including symlink alias) MUST be deduplicated before walking disk
        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.fake_home), "CODEX_HOME": str(self.codex_home)}):
            with unittest.mock.patch.object(HOOK_MOD, "_scan_skills_tree", wraps=HOOK_MOD._scan_skills_tree) as spy:
                HOOK_MOD.discover_skill_files(
                    str(self.workspace),
                    self.codex_home,
                    [plug_root, plug_root, sym_root],
                    [s_ok, note_txt],
                )
                scanned_real = [os.path.realpath(str(call.args[0])) for call in spy.call_args_list]
                self.assertEqual(scanned_real.count(os.path.realpath(str(plug_root))), 1)

    def test_important_openai_yaml_quoted_keys_block_and_flow(self) -> None:
        for sample in (
            '"policy":\n  "allow_implicit_invocation": false\n',
            "'policy':\n  'allow_implicit_invocation': false\n",
            'policy:\n  "allow_implicit_invocation": false # inline\n',
            '"policy": { "allow_implicit_invocation": false }\n',
            "'policy': { 'allow_implicit_invocation': false }\n",
        ):
            with self.subTest(yaml_sample=sample):
                self.assertIs(HOOK_MOD.parse_openai_yaml_allow_implicit(sample), False)

        # End-to-end check: quoted keys in agents/openai.yaml yield `manual-only: yes`
        s_q = self.write_skill(
            self.workspace / ".codex/skills",
            "quoted-policy",
            openai_yaml='"policy":\n  "allow_implicit_invocation": false\n',
        )
        rollout = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("quoted-policy", s_q),
                make_compacted(),
            ]
        )
        _, resp = self.run_hook(self.make_hook_payload(rollout))
        msg = extract_additional_context(resp)
        self.assertIn("`quoted-policy` | origin: manual | manual-only: yes", msg)

    def test_e2e_cjk_space_file_uri_multi_file_cat_unknown_two_rounds(self) -> None:
        cjk_space_ws = self.tmpdir / "中文 项目 目录"
        cjk_space_ws.mkdir()
        (cjk_space_ws / ".git").mkdir()
        s_one = self.write_skill(cjk_space_ws / ".agents/skills", "skill-one")
        s_two = self.write_skill(cjk_space_ws / ".agents/skills", "skill-two")

        multi_cat_cmd = [
            "/bin/zsh",
            "-lc",
            "cat .agents/skills/skill-one/SKILL.md .agents/skills/skill-two/SKILL.md",
        ]
        # Round 1: percent-encoded file:// cwd with CJK + spaces; skill-one manual + multi-file cat (`unknown`)
        r1_recs = [
            make_session_meta(cwd=path_to_file_uri(cjk_space_ws)),
            make_user_text("读取两个技能"),
            make_skill_msg("skill-one", s_one),
            make_command_execution(
                multi_cat_cmd,
                cwd=cjk_space_ws,
                cwd_as_uri=True,
                parsed_cmd=[{"type": "unknown", "cmd": multi_cat_cmd[2]}],
            ),
            make_compacted(),
        ]
        r1 = self.write_rollout(r1_recs, filename="rollout-cjk-r1.jsonl")
        _, resp1 = self.run_hook(self.make_hook_payload(r1, cwd=path_to_file_uri(cjk_space_ws)))
        msg1 = extract_additional_context(resp1)
        m1 = parse_marker_from_message(msg1)
        self.assertEqual(
            {(os.path.realpath(x["path"]), x["origin"]) for x in m1["offered"]},
            {(os.path.realpath(str(s_one)), "manual"), (os.path.realpath(str(s_two)), "auto")},
        )

        # Round 2: model reloads BOTH skills via one multi-file cat (`unknown`) -> both paths & original origins preserved!
        r2_recs = r1_recs + [
            make_developer_marker(msg1),
            make_command_execution(
                multi_cat_cmd,
                cwd=cjk_space_ws,
                cwd_as_uri=True,
                parsed_cmd=[{"type": "unknown", "cmd": multi_cat_cmd[2]}],
            ),
            make_assistant_msg("已重载 skill-one 与 skill-two。", phase="final_answer"),
            make_event_msg("task_complete"),
            make_compacted(),
        ]
        r2 = self.write_rollout(r2_recs, filename="rollout-cjk-r2.jsonl")
        _, resp2 = self.run_hook(self.make_hook_payload(r2, cwd=path_to_file_uri(cjk_space_ws)))
        m2 = parse_marker_from_message(extract_additional_context(resp2))
        self.assertEqual(
            {(os.path.realpath(x["path"]), x["origin"]) for x in m2["offered"]},
            {(os.path.realpath(str(s_one)), "manual"), (os.path.realpath(str(s_two)), "auto")},
        )

    # ------------------------------------------------------------------
    # 12. R2 Code-Review Regressions
    # ------------------------------------------------------------------

    def test_r2_blocking_pipe_ignoring_stdin_and_short_circuit_semicolon_and(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        s_b = self.write_skill(self.workspace / ".codex/skills", "skill-b")
        rp_a = os.path.realpath(str(s_a))
        rp_b = os.path.realpath(str(s_b))
        m_a = make_v1_marker_line([{"name": "skill-a", "path": str(s_a), "origin": "manual"}])

        non_delivering_cmds = [
            f"cat '{s_a}' | cat /dev/null",
            f"cat '{s_a}' | head -n 50 /dev/null",
            f"cat '{s_a}' | sed -n '1,100p' /dev/null",
            f"cat '{s_a}' | awk '{{print}}' /dev/null",
            f"cat '{s_a}' | nl /dev/null",
            f"cat '{s_a}' | bat /dev/null",
            f"cat '{s_a}' | cat < /dev/null",
            f"false && cat '{s_a}'; true",
            f"false && cat '{s_a}'\ntrue",
        ]
        for cmd_str in non_delivering_cmds:
            with self.subTest(cmd=cmd_str):
                # 1. Must NOT deduplicate post_cp (hook MUST still offer skill-a even with parsed_cmd.read)
                r_post = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_skill_msg("skill-a", s_a),
                        make_compacted(),
                        make_command_execution(
                            ["/bin/zsh", "-lc", cmd_str],
                            cwd=self.workspace,
                            parsed_cmd=[{"type": "read", "path": str(s_a), "cmd": f"cat '{s_a}'"}],
                        ),
                    ]
                )
                _, resp_post = self.run_hook(self.make_hook_payload(r_post))
                m_post = parse_marker_from_message(extract_additional_context(resp_post))
                self.assertEqual([x["name"] for x in m_post["offered"]], ["skill-a"])

                # 2. Must NOT settle complete reload in decision window
                r_win = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_skill_msg("skill-a", s_a),
                        make_compacted(),
                        make_developer_marker(m_a + "\nNotice"),
                        make_command_execution(["/bin/zsh", "-lc", cmd_str], cwd=self.workspace),
                        make_assistant_msg("Done.", phase="final_answer"),
                        make_event_msg("task_complete"),
                        make_compacted(),
                    ]
                )
                _, resp_win = self.run_hook(self.make_hook_payload(r_win))
                self.assertEqual(resp_win, {})

                # 3. Must NOT falsely discover skill-a in Epoch 0
                r_disc = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_command_execution(["/bin/zsh", "-lc", cmd_str], cwd=self.workspace),
                        make_compacted(),
                    ]
                )
                _, resp_disc = self.run_hook(self.make_hook_payload(r_disc))
                self.assertEqual(resp_disc, {})

        # Positive controls: explicit `-` consumes stdin; unconditional `;` statements and final `&&` remain complete
        self.assertEqual(
            HOOK_MOD.extract_reads_from_shell_command(f"cat '{s_a}' | cat -", str(self.workspace)),
            [(rp_a, True)],
        )
        self.assertEqual(
            set(HOOK_MOD.extract_reads_from_shell_command(f"cat '{s_a}'; cat '{s_b}'", str(self.workspace))),
            {(rp_a, True), (rp_b, True)},
        )
        self.assertEqual(
            HOOK_MOD.extract_reads_from_shell_command(f"true && cat '{s_a}'", str(self.workspace)),
            [(rp_a, True)],
        )

    def test_r2_structured_running_and_empty_function_call_outputs(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        running_dict = {"session_id": 17, "exit_code": None, "output": "partial"}
        empty_dict: Dict[str, Any] = {}

        # Direct classification checks
        self.assertIsNone(HOOK_MOD._classify_function_call_output({"output": running_dict}, tool_name="exec_command"))
        self.assertIsNone(
            HOOK_MOD._classify_function_call_output({"output": json.dumps(running_dict)}, tool_name="exec_command")
        )
        self.assertIsNone(HOOK_MOD._classify_function_call_output({"output": empty_dict}, tool_name="exec_command"))
        self.assertIsNone(HOOK_MOD._classify_function_call_output({"output": "{}"}, tool_name="shell_command"))
        self.assertIsNone(HOOK_MOD._classify_function_call_output({"output": empty_dict}, tool_name="read_file"))
        self.assertIsNone(HOOK_MOD._classify_function_call_output({"output": "{}"}, tool_name="read_file"))
        self.assertIs(
            HOOK_MOD._classify_function_call_output({"output": {"content": "# Skill A body"}}, tool_name="read_file"),
            True,
        )
        self.assertIs(
            HOOK_MOD._classify_function_call_output({"output": "# Skill A body"}, tool_name="read_file"),
            True,
        )

        # End-to-end: running dict and empty dict must NOT discover or deduplicate post_cp
        for bad_out in (running_dict, json.dumps(running_dict), empty_dict, "{}"):
            with self.subTest(shell_output=bad_out):
                r_post = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_skill_msg("skill-a", s_a),
                        make_compacted(),
                        make_function_call("fc1", "exec_command", {"cmd": f"cat '{s_a}'"}),
                        make_function_call_output("fc1", bad_out),
                    ]
                )
                _, resp = self.run_hook(self.make_hook_payload(r_post))
                marker = parse_marker_from_message(extract_additional_context(resp))
                self.assertEqual([x["name"] for x in marker["offered"]], ["skill-a"])

        # Empty dict on read_file must NOT discover skill-a, while body dict on read_file DOES
        r_rf_empty = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_function_call("rf0", "read_file", {"file_path": str(s_a)}),
                make_function_call_output("rf0", {}),
                make_compacted(),
            ]
        )
        _, resp_rfe = self.run_hook(self.make_hook_payload(r_rf_empty))
        self.assertEqual(resp_rfe, {})

        r_rf_ok = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_function_call("rf1", "read_file", {"file_path": str(s_a)}),
                make_function_call_output("rf1", {"content": "# Skill A body"}),
                make_compacted(),
            ]
        )
        _, resp_rfok = self.run_hook(self.make_hook_payload(r_rf_ok))
        m_rfok = parse_marker_from_message(extract_additional_context(resp_rfok))
        self.assertEqual([(x["name"], x["origin"]) for x in m_rfok["offered"]], [("skill-a", "auto")])

    def test_r2_cold_parent_missing_epoch0_marker_recovery_and_settlement(self) -> None:
        s_live = self.write_skill(self.workspace / ".codex/skills", "cold-live")
        s_drop = self.write_skill(self.workspace / ".codex/skills", "cold-drop")
        s_deleted = self.workspace / ".codex/skills" / "cold-deleted" / "SKILL.md"
        (self.archived_dir / "rollout-missing-cp-parent.jsonl.zst").write_bytes(b"ZST")
        m_cold = make_v1_marker_line(
            [
                {"name": "cold-live", "path": str(s_live), "origin": "manual"},
                {"name": "cold-drop", "path": str(s_drop), "origin": "auto"},
                {"name": "cold-deleted", "path": str(s_deleted), "origin": "manual"},
            ]
        )

        # Case 1: NO local preceding `compacted` — only epoch_idx == 0 marker, no model output -> recover installed items
        r_ep0_ns = self.write_rollout(
            [
                make_session_meta(
                    thread_id="cold-ep0-ns",
                    cwd=self.workspace,
                    history_base={"thread_id": "missing-cp-parent", "end_ordinal_exclusive": 40},
                ),
                make_developer_marker(m_cold + "\nNotice"),
                make_user_text("user follow-up before model acts"),
                make_compacted(),
            ]
        )
        _, resp_ns = self.run_hook(self.make_hook_payload(r_ep0_ns))
        m_ns = parse_marker_from_message(extract_additional_context(resp_ns))
        self.assertEqual(
            {(x["name"], x["origin"]) for x in m_ns["offered"]},
            {("cold-live", "manual"), ("cold-drop", "auto")},
        )

        # Case 2: NO local preceding `compacted` — model reloads cold-live and drops cold-drop -> only cold-live kept
        r_ep0_settle = self.write_rollout(
            [
                make_session_meta(
                    thread_id="cold-ep0-settle",
                    cwd=self.workspace,
                    history_base={"thread_id": "missing-cp-parent", "end_ordinal_exclusive": 40},
                ),
                make_developer_marker(m_cold + "\nNotice"),
                make_command_execution(["cat", str(s_live)], cwd=self.workspace),
                make_assistant_msg("Kept cold-live, dropped cold-drop.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp_st = self.run_hook(self.make_hook_payload(r_ep0_settle))
        m_st = parse_marker_from_message(extract_additional_context(resp_st))
        self.assertEqual(
            [(x["name"], x["origin"]) for x in m_st["offered"]],
            [("cold-live", "manual")],
        )

        # Case 3: Normal non-truncated session (no history_base) ignores stray epoch_idx == 0 marker
        r_normal_ep0 = self.write_rollout(
            [
                make_session_meta(thread_id="normal-ep0", cwd=self.workspace),
                make_developer_marker(m_cold + "\nNotice"),
                make_compacted(),
            ]
        )
        _, resp_norm = self.run_hook(self.make_hook_payload(r_normal_ep0))
        self.assertEqual(resp_norm, {})

    def test_r2_recovery_marker_rejected_in_second_segment(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        good_line = make_v1_marker_line([{"name": "skill-a", "path": str(s_a), "origin": "manual"}])

        second_seg_markers = [
            # Both segments have valid hooks.additional_context + provenance.hook=True, marker only in segment 2
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {"type": "input_text", "text": "Other hook context"},
                        {"type": "input_text", "text": good_line + "\nBody"},
                    ],
                    "internal_chat_message_metadata_passthrough": {
                        "content_item_kinds": ["hooks.additional_context", "hooks.additional_context"],
                        "content_item_metadata": [
                            {"provenance": {"hook": True}},
                            {"provenance": {"hook": True}},
                        ],
                    },
                },
            },
            # Segment 0 is non-hook developer text, segment 1 is valid hook context with marker
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {"type": "input_text", "text": "Base instructions"},
                        {"type": "input_text", "text": good_line + "\nBody"},
                    ],
                    "internal_chat_message_metadata_passthrough": {
                        "content_item_kinds": ["model.base_instructions", "hooks.additional_context"],
                        "content_item_metadata": [None, {"provenance": {"hook": True}}],
                    },
                },
            },
        ]
        for idx, rec in enumerate(second_seg_markers):
            with self.subTest(second_seg=idx):
                self.assertIsNone(HOOK_MOD.parse_recovery_marker(rec))
                rpath = self.write_rollout(
                    [
                        make_session_meta(cwd=self.workspace),
                        make_skill_msg("skill-a", s_a),
                        make_compacted(),
                        rec,
                    ]
                )
                _, resp = self.run_hook(self.make_hook_payload(rpath))
                marker = parse_marker_from_message(extract_additional_context(resp))
                self.assertEqual([x["name"] for x in marker["offered"]], ["skill-a"])

    def test_r2_replacement_history_preserves_auto_origin(self) -> None:
        s_auto = self.write_skill(self.workspace / ".codex/skills", "auto-survive")
        s_new = self.write_skill(self.workspace / ".codex/skills", "only-in-rh")

        surviving_auto = make_skill_msg("auto-survive", s_auto)["payload"]
        surviving_new = make_skill_msg("only-in-rh", s_new)["payload"]

        # auto-survive enters active as `auto` in Epoch 0, survives cp1 via replacement_history,
        # then drops out of cp2 replacement_history -> MUST stay `auto` (not upgraded to `manual`)!
        # only-in-rh was never in active before cp1 -> initialized as `manual` per §4.3.
        rpath = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_command_execution(["cat", str(s_auto)], cwd=self.workspace),
                make_compacted(replacement_history=[surviving_auto, surviving_new]),
                make_user_text("continue"),
                make_compacted(replacement_history=[]),
            ]
        )
        _, resp = self.run_hook(self.make_hook_payload(rpath))
        marker = parse_marker_from_message(extract_additional_context(resp))
        by_name = {x["name"]: x["origin"] for x in marker["offered"]}
        self.assertEqual(by_name, {"auto-survive": "auto", "only-in-rh": "manual"})

    def test_r2_world_state_exact_case_skill_md_boundary(self) -> None:
        audit_root = self.tmpdir / "audit_root"
        s_valid = self.write_skill(audit_root, "real-skill")
        lower_dir = audit_root / "audit"
        lower_dir.mkdir(parents=True)
        s_lower = lower_dir / "skill.md"
        s_lower.write_text("---\nname: fake-lower\ndescription: lowercase\n---\n# Not a skill\n", encoding="utf-8")

        body = (
            "### Skill roots\n"
            f"- `r0` = `{audit_root}`\n"
            "### Available skills\n"
            "- real-skill: ok (file: r0/real-skill/SKILL.md)\n"
            "- fake-lower: bad (file: r0/audit/skill.md)\n"
            f"- abs-lower: bad (file: {s_lower})\n"
        )
        roots, files = HOOK_MOD.parse_world_state_host_skills(body)
        self.assertEqual(roots, [audit_root])
        self.assertEqual(files, [s_valid])

        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.fake_home), "CODEX_HOME": str(self.codex_home)}):
            discovered = HOOK_MOD.discover_skill_files(
                str(self.workspace),
                self.codex_home,
                [audit_root],
                [s_valid, s_lower],
            )
            discovered_paths = [os.path.realpath(str(p)) for p, _ in discovered]
            self.assertIn(os.path.realpath(str(s_valid)), discovered_paths)
            self.assertNotIn(os.path.realpath(str(s_lower)), discovered_paths)

    # ------------------------------------------------------------------
    # 13. R3 Code-Review Regressions
    # ------------------------------------------------------------------

    def test_r3_pipe_stdin_sed_quiet_and_structured_output_terminal_state(self) -> None:
        s_a = self.write_skill(self.workspace / ".codex/skills", "skill-a")
        rp_a = os.path.realpath(str(s_a))

        # 1. Explicit non-'-' file arg ignores `< file`: `cat /dev/null < a/SKILL.md` must NOT record reading A
        reads_ignored = HOOK_MOD.extract_reads_from_shell_command(f"cat /dev/null < '{s_a}'", str(self.workspace))
        self.assertNotIn(rp_a, [rp for rp, _ in reads_ignored])
        r_redir_ignored = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_command_execution(["/bin/zsh", "-lc", f"cat /dev/null < '{s_a}'"], cwd=self.workspace),
                make_compacted(),
            ]
        )
        _, resp_redir = self.run_hook(self.make_hook_payload(r_redir_ignored))
        self.assertEqual(resp_redir, {})

        # 2. Explicit '-' alongside another file consumes piped stdin: `cat a/SKILL.md | cat - /dev/null` -> complete read of A
        reads_dash = HOOK_MOD.extract_reads_from_shell_command(
            f"cat '{s_a}' | cat - /dev/null", str(self.workspace)
        )
        self.assertIn((rp_a, True), reads_dash)

        # 3. Downstream `sed -n` / `--quiet` / `--silent` marks pipe role as partial (NOT complete reload; post_cp dedup keeps offer!)
        for sed_cmd in (
            f"cat '{s_a}' | sed -n '1,5p'",
            f"cat '{s_a}' | sed --quiet '1,5p'",
            f"cat '{s_a}' | sed --silent '1,5p'",
        ):
            with self.subTest(sed_pipe=sed_cmd):
                self.assertEqual(
                    HOOK_MOD.extract_reads_from_shell_command(sed_cmd, str(self.workspace)),
                    [(rp_a, False)],
                )
        r_sed_post = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
                make_command_execution(
                    ["/bin/zsh", "-lc", f"cat '{s_a}' | sed -n '1,5p'"],
                    cwd=self.workspace,
                    parsed_cmd=[{"type": "read", "path": str(s_a), "cmd": f"cat '{s_a}'"}],
                ),
            ]
        )
        _, resp_sed = self.run_hook(self.make_hook_payload(r_sed_post))
        m_sed = parse_marker_from_message(extract_additional_context(resp_sed))
        self.assertEqual([x["name"] for x in m_sed["offered"]], ["skill-a"])

        # 4. `read_file` dict without non-empty body (e.g. {"bytes_read": 0}) -> indeterminate (None)
        self.assertIsNone(
            HOOK_MOD._classify_function_call_output({"output": {"bytes_read": 0}}, tool_name="read_file")
        )
        self.assertIsNone(
            HOOK_MOD._classify_function_call_output({"output": json.dumps({"bytes_read": 0})}, tool_name="read_file")
        )
        self.assertIs(
            HOOK_MOD._classify_function_call_output({"output": {"lines": ["# Skill A"]}}, tool_name="read_file"),
            True,
        )
        self.assertIsNone(
            HOOK_MOD._classify_function_call_output({"output": {"lines": []}}, tool_name="read_file")
        )

        # 5. Shell tool dict lacking terminal success evidence (e.g. {"output": "partial"}) -> indeterminate (None)
        self.assertIsNone(
            HOOK_MOD._classify_function_call_output({"output": {"output": "partial"}}, tool_name="exec_command")
        )
        self.assertIsNone(
            HOOK_MOD._classify_function_call_output(
                {"output": json.dumps({"output": "partial"})}, tool_name="exec_command"
            )
        )
        self.assertIs(
            HOOK_MOD._classify_function_call_output(
                {"output": {"returncode": 0, "output": "# Skill A"}}, tool_name="exec_command"
            ),
            True,
        )
        self.assertIs(
            HOOK_MOD._classify_function_call_output(
                {"output": {"status": "completed", "output": "# Skill A"}}, tool_name="exec_command"
            ),
            True,
        )
        self.assertIs(
            HOOK_MOD._classify_function_call_output(
                {"output": {"ok": True, "output": "# Skill A"}}, tool_name="exec_command"
            ),
            True,
        )
        self.assertIs(
            HOOK_MOD._classify_function_call_output(
                {"output": {"status": "completed", "exit_code": 1}}, tool_name="exec_command"
            ),
            False,
        )

        # End-to-end verification: neither indeterminate output discovers skill-a or suppresses post_cp recovery
        r_indet = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_skill_msg("skill-a", s_a),
                make_compacted(),
                make_function_call("rf-empty-bytes", "read_file", {"file_path": str(s_a)}),
                make_function_call_output("rf-empty-bytes", {"bytes_read": 0}),
                make_function_call("sh-partial", "exec_command", {"cmd": f"cat '{s_a}'"}),
                make_function_call_output("sh-partial", {"output": "partial"}),
            ]
        )
        _, resp_indet = self.run_hook(self.make_hook_payload(r_indet))
        m_indet = parse_marker_from_message(extract_additional_context(resp_indet))
        self.assertEqual([x["name"] for x in m_indet["offered"]], ["skill-a"])

    # ------------------------------------------------------------------
    # 14. Hardening: NUL-Byte Paths, Single-Line Hygiene, Direct .zst & Symlink
    # ------------------------------------------------------------------

    def test_nul_byte_paths_in_shell_world_state_and_marker_do_not_break_recovery(self) -> None:
        s_manual = self.write_skill(self.workspace / ".codex/skills", "healthy-manual")
        s_auto = self.write_skill(self.workspace / ".codex/skills", "healthy-auto")
        rp_auto = os.path.realpath(str(s_auto))

        # Direct API checks: NUL byte returns None / skips single bad entry without ValueError
        self.assertIsNone(HOOK_MOD.normalize_realpath("/tmp/bad\x00/SKILL.md"))
        self.assertIsNone(HOOK_MOD.normalize_realpath("file:///tmp/bad%00/SKILL.md"))
        self.assertIsNone(HOOK_MOD.normalize_realpath("rel/SKILL.md", base_cwd="/tmp/bad\x00cwd"))
        self.assertEqual(
            HOOK_MOD.extract_reads_from_shell_command(
                "cat '/tmp/bad\x00a'; sed -n '1,5p' '/tmp/bad\x00b'; "
                "awk '{print}' '/tmp/bad\x00c'; head -n 30 '/tmp/bad\x00d'; tail -n 30 '/tmp/bad\x00e'",
                str(self.workspace),
            ),
            [],
        )
        self.assertEqual(
            HOOK_MOD.extract_reads_from_shell_command(f"cat '/tmp/bad\x00a' '{s_auto}'", str(self.workspace)),
            [(rp_auto, True)],
        )
        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.fake_home), "CODEX_HOME": str(self.codex_home)}):
            discovered = HOOK_MOD.discover_skill_files(
                str(self.workspace),
                self.codex_home,
                [Path("/tmp/bad\x00root")],
                [Path("/tmp/bad\x00dir/SKILL.md"), s_auto],
            )
            self.assertIn(rp_auto, [os.path.realpath(str(p)) for p, _ in discovered])

        bad_nul_marker = make_developer_marker(
            make_v1_marker_line(
                [{"name": "bad-nul", "path": "/tmp/bad\x00dir/SKILL.md", "origin": "manual"}]
            )
            + "\nCorrupt marker"
        )
        self.assertIsNone(HOOK_MOD.parse_recovery_marker(bad_nul_marker))

        # End-to-end: NUL bytes in shell commands, parsed_cmd, read_file, world_state, and markers
        # must NOT raise ValueError or drop healthy skills.
        ws_with_nul = make_world_state(
            {
                "r0": self.workspace / ".codex/skills",
                "rbad": "/tmp/bad\x00root",
                "ruri": "file:///tmp/bad%00root",
            },
            [
                ("healthy-manual", "r0/healthy-manual/SKILL.md"),
                ("bad-rel", "r0/bad\x00skill/SKILL.md"),
                ("bad-abs", "/tmp/bad\x00abs/SKILL.md"),
                ("bad-uri", "file:///tmp/bad%00uri/SKILL.md"),
            ],
        )
        rollout = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                ws_with_nul,
                make_user_text("start"),
                make_skill_msg("healthy-manual", s_manual),
                make_command_execution(["cat", "/tmp/bad\x00file"], cwd=self.workspace),
                make_command_execution(
                    ["/bin/zsh", "-lc", "sed -n '1,5p' '/tmp/bad\x00sed'; awk '{print}' '/tmp/bad\x00awk'"],
                    cwd=self.workspace,
                ),
                make_command_execution(
                    ["/bin/zsh", "-lc", f"cat '/tmp/bad\x00x' '{s_auto}'"],
                    cwd=self.workspace,
                    parsed_cmd=[
                        {"type": "read", "path": "/tmp/bad\x00x/SKILL.md", "cmd": "cat '/tmp/bad\x00x/SKILL.md'"},
                        {"type": "read", "path": str(s_auto), "cmd": f"cat '{s_auto}'"},
                    ],
                ),
                make_function_call("rf-nul", "read_file", {"file_path": "/tmp/bad\x00rf/SKILL.md"}),
                make_function_call_output("rf-nul", {"content": "ok"}),
                make_compacted(),
                bad_nul_marker,
                make_user_text("next"),
                make_compacted(),
                bad_nul_marker,
                ws_with_nul,
            ]
        )
        _, resp = self.run_hook(self.make_hook_payload(rollout))
        marker = parse_marker_from_message(extract_additional_context(resp))
        self.assertEqual(
            {(x["name"], x["origin"]) for x in marker["offered"]},
            {("healthy-manual", "manual"), ("healthy-auto", "auto")},
        )

    def test_single_line_sanitization_and_marker_roundtrip_with_special_chars(self) -> None:
        raw_name = 'quoted"name\nline2\u2028ls\u2029ps\x1b[31m'
        raw_desc = "Desc line1\nline2\u2028ls\u2029ps\x1b[31mend"
        odd_rel_dir = "odd\ndir\u2028ls\u2029ps"

        s_odd = self.write_skill(
            self.workspace / ".codex/skills",
            odd_rel_dir,
            name=json.dumps(raw_name, ensure_ascii=False),
            description=json.dumps(raw_desc, ensure_ascii=False),
            openai_yaml="policy:\n  allow_implicit_invocation: false\n",
        )
        s_normal = self.write_skill(
            self.workspace / ".codex/skills",
            "normal-skill",
            name="normal-skill",
            description="Plain description.",
            openai_yaml="policy:\n  allow_implicit_invocation: false\n",
        )

        # Round 1: both skills active
        r1 = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_command_execution(["cat", str(s_odd)], cwd=self.workspace),
                make_command_execution(["cat", str(s_normal)], cwd=self.workspace),
                make_compacted(),
            ]
        )
        _, resp1 = self.run_hook(self.make_hook_payload(r1))
        msg1 = extract_additional_context(resp1)

        # Protocol header must escape U+2028/U+2029 so split("\n") and splitlines() agree on line 0
        first_line = msg1.split("\n", 1)[0].rstrip("\r")
        self.assertEqual(msg1.splitlines()[0], first_line)
        self.assertNotIn("\u2028", first_line)
        self.assertNotIn("\u2029", first_line)
        self.assertIn("\\u2028", first_line)
        self.assertIn("\\u2029", first_line)

        marker1 = parse_marker_from_message(msg1)
        by_path1 = {x["path"]: x for x in marker1["offered"]}
        self.assertIn(str(s_odd), by_path1)
        self.assertEqual(by_path1[str(s_odd)]["name"], raw_name)
        self.assertIn(str(s_normal), by_path1)

        # Every rendered candidate line must be strictly single-line with no control chars or U+2028/U+2029
        self.assertEqual(msg1.split("\n"), msg1.splitlines())
        cand_lines = [ln for ln in msg1.split("\n") if ln.startswith("- `")]
        self.assertEqual(len(cand_lines), 2)
        for ln in cand_lines:
            self.assertIsNone(HOOK_MOD._CONTROL_OR_LINEBREAK_RE.search(ln), f"dirty candidate line: {ln!r}")

        odd_line = next(ln for ln in cand_lines if 'quoted"name' in ln)
        self.assertIn('`quoted"name line2 ls ps [31m`', odd_line)
        self.assertIn("Desc line1 line2 ls ps [31mend", odd_line)
        expected_escaped_path = (
            json.dumps(str(s_odd), ensure_ascii=False)
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
        self.assertIn(f"path: `{expected_escaped_path}`", odd_line)
        # Displayed escaped path is reversible via json.loads back to the exact original path
        self.assertEqual(json.loads(expected_escaped_path), str(s_odd))

        normal_line = next(ln for ln in cand_lines if ln.startswith("- `normal-skill`"))
        self.assertIn(f"path: `{s_normal}`", normal_line)

        # parse_recovery_marker also parses unescaped U+2028/U+2029 on first line via split("\n", 1)[0]
        raw_u2028_marker = make_developer_marker(
            f'{MARKER_PREFIX}{{"offered":[{{"name":"{raw_name.replace(chr(34), chr(92) + chr(34)).replace(chr(10), chr(92) + "n").replace(chr(27), chr(92) + "u001b")}","path":{json.dumps(str(s_odd), ensure_ascii=False)},"origin":"auto"}}]}}{MARKER_SUFFIX}\nBody'
        )
        parsed_raw = HOOK_MOD.parse_recovery_marker(raw_u2028_marker)
        self.assertIsNotNone(parsed_raw)
        assert parsed_raw is not None
        self.assertEqual(parsed_raw["offered"][0]["path"], str(s_odd))

        # Round 2: feed emitted msg1 back as developer marker; reload s_odd, drop normal-skill
        r2 = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_command_execution(["cat", str(s_odd)], cwd=self.workspace),
                make_command_execution(["cat", str(s_normal)], cwd=self.workspace),
                make_compacted(),
                make_developer_marker(msg1),
                make_command_execution(["cat", str(s_odd)], cwd=self.workspace),
                make_assistant_msg("Reloaded odd skill, dropped normal-skill.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp2 = self.run_hook(self.make_hook_payload(r2))
        marker2 = parse_marker_from_message(extract_additional_context(resp2))
        self.assertEqual(
            [(x["name"], x["path"], x["origin"]) for x in marker2["offered"]],
            [(raw_name, str(s_odd), "auto")],
        )

    def test_direct_zst_transcript_fail_open_and_renamed_symlink_two_rounds(self) -> None:
        # 1. transcript_path pointing directly to .jsonl.zst fails open cleanly with {}
        zst_path = self.archived_dir / "rollout-direct-cold.jsonl.zst"
        zst_path.write_bytes(b"\x28\xb5\x2f\xfd\x00\x58\x00\x00compressed-rollout-bytes")
        for src in ("compact", "resume"):
            with self.subTest(direct_zst_source=src):
                _, resp_zst = self.run_hook(self.make_hook_payload(zst_path, source=src))
                self.assertEqual(resp_zst, {})

        # 2. Renamed file symlink: SKILL.md -> instructions.md across two compaction rounds
        shared_dir = self.tmpdir / "shared_docs"
        shared_dir.mkdir(parents=True)
        keep_target = shared_dir / "instructions.md"
        keep_target.write_text(
            "---\nname: linked-keep\ndescription: Symlinked instructions skill.\n---\n# Linked Keep\nFollow rules.\n",
            encoding="utf-8",
        )
        drop_target = shared_dir / "other_guide.md"
        drop_target.write_text(
            "---\nname: linked-drop\ndescription: Symlinked droppable skill.\n---\n# Linked Drop\nOptional rules.\n",
            encoding="utf-8",
        )

        keep_dir = self.workspace / ".codex/skills/linked-keep"
        (keep_dir / "agents").mkdir(parents=True)
        (keep_dir / "agents/openai.yaml").write_text("policy:\n  allow_implicit_invocation: false\n", encoding="utf-8")
        keep_link = keep_dir / "SKILL.md"
        keep_link.symlink_to(keep_target)

        drop_dir = self.workspace / ".codex/skills/linked-drop"
        drop_dir.mkdir(parents=True)
        drop_link = drop_dir / "SKILL.md"
        drop_link.symlink_to(drop_target)

        # Round 1: activate both renamed-symlink skills (manual + auto)
        r1 = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("run linked workflows"),
                make_skill_msg("linked-keep", keep_link),
                make_command_execution(["cat", str(drop_link)], cwd=self.workspace),
                make_compacted(),
            ]
        )
        _, resp1 = self.run_hook(self.make_hook_payload(r1))
        msg1 = extract_additional_context(resp1)
        m1 = parse_marker_from_message(msg1)
        self.assertEqual(
            {(x["name"], x["path"], x["origin"]) for x in m1["offered"]},
            {
                ("linked-keep", str(keep_link), "manual"),
                ("linked-drop", str(drop_link), "auto"),
            },
        )

        # Round 2a: reload via symlink path `SKILL.md`, drop `linked-drop` -> only `linked-keep` survives cp2
        r2_via_link = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("run linked workflows"),
                make_skill_msg("linked-keep", keep_link),
                make_command_execution(["cat", str(drop_link)], cwd=self.workspace),
                make_compacted(),
                make_developer_marker(msg1),
                make_command_execution(["cat", str(keep_link)], cwd=self.workspace),
                make_assistant_msg("Kept linked-keep, dropped linked-drop.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp2a = self.run_hook(self.make_hook_payload(r2_via_link))
        m2a = parse_marker_from_message(extract_additional_context(resp2a))
        self.assertEqual(
            [(x["name"], x["path"], x["origin"]) for x in m2a["offered"]],
            [("linked-keep", str(keep_link), "manual")],
        )

        # Round 2b: reload via real target `instructions.md` matches by realpath -> `linked-keep` still survives cp2
        r2_via_target = self.write_rollout(
            [
                make_session_meta(cwd=self.workspace),
                make_user_text("run linked workflows"),
                make_skill_msg("linked-keep", keep_link),
                make_command_execution(["cat", str(drop_link)], cwd=self.workspace),
                make_compacted(),
                make_developer_marker(msg1),
                make_command_execution(["cat", str(keep_target)], cwd=self.workspace),
                make_assistant_msg("Reloaded target instructions.md directly.", phase="final_answer"),
                make_event_msg("task_complete"),
                make_compacted(),
            ]
        )
        _, resp2b = self.run_hook(self.make_hook_payload(r2_via_target))
        m2b = parse_marker_from_message(extract_additional_context(resp2b))
        self.assertEqual(
            [(x["name"], x["path"], x["origin"]) for x in m2b["offered"]],
            [("linked-keep", str(keep_link), "manual")],
        )

    def test_corrupt_nul_cwd_or_workdir_never_falls_back_to_process_cwd(self) -> None:
        s_trap = self.write_skill(self.workspace / ".codex/skills", "cwd-trap")
        s_abs = self.write_skill(self.workspace / ".codex/skills", "abs-healthy")
        rp_abs = os.path.realpath(str(s_abs))
        rel_trap = ".codex/skills/cwd-trap/SKILL.md"
        self.assertTrue((self.workspace / rel_trap).is_file())

        old_cwd = os.getcwd()
        try:
            os.chdir(str(self.workspace))
            # 1. Direct normalize_realpath check
            self.assertIsNone(HOOK_MOD.normalize_realpath(rel_trap, base_cwd="/bad\x00/dir"))
            self.assertEqual(HOOK_MOD.normalize_realpath(str(s_abs), base_cwd="/bad\x00/dir"), rp_abs)

            # 2. CommandExecution with corrupt cwd (raw NUL & %00 file:// URI):
            #    relative path MUST be skipped; valid absolute path in same command still resolves.
            for bad_cwd in ("/bad\x00/dir", "file:///bad%00/dir"):
                with self.subTest(cmd_exec_bad_cwd=bad_cwd):
                    item = {
                        "type": "CommandExecution",
                        "status": "completed",
                        "exit_code": 0,
                        "cwd": bad_cwd,
                        "command": ["/bin/zsh", "-lc", f"cat '{rel_trap}' '{s_abs}'"],
                        "parsed_cmd": [
                            {"type": "read", "cmd": f"cat '{rel_trap}'", "path": rel_trap},
                            {"type": "read", "cmd": f"cat '{s_abs}'", "path": str(s_abs)},
                        ],
                    }
                    reads, ok = HOOK_MOD.extract_reads_from_command_execution(item, fallback_cwd=str(self.workspace))
                    self.assertIs(ok, True)
                    self.assertEqual(reads, [(rp_abs, True)])

            # 3. function_call (exec_command & read_file) with corrupt workdir
            fc_shell = {
                "name": "exec_command",
                "arguments": json.dumps({"cmd": f"cat '{rel_trap}' '{s_abs}'", "workdir": "/bad\x00/wd"}),
            }
            self.assertEqual(
                HOOK_MOD._extract_reads_from_function_call(fc_shell, fallback_cwd=str(self.workspace)),
                [(rp_abs, True)],
            )
            fc_rf_rel = {
                "name": "read_file",
                "arguments": json.dumps({"file_path": rel_trap, "workdir": "/bad\x00/wd"}),
            }
            self.assertEqual(
                HOOK_MOD._extract_reads_from_function_call(fc_rf_rel, fallback_cwd=str(self.workspace)),
                [],
            )
            fc_rf_abs = {
                "name": "read_file",
                "arguments": json.dumps({"file_path": str(s_abs), "workdir": "/bad\x00/wd"}),
            }
            self.assertEqual(
                HOOK_MOD._extract_reads_from_function_call(fc_rf_abs, fallback_cwd=str(self.workspace)),
                [(rp_abs, True)],
            )

            # 4. End-to-end run() while hook process cwd == self.workspace:
            #    corrupt turn_context/workdir/cwd relative reads must NEVER hit cwd-trap; abs-healthy still recovers.
            rollout = self.write_rollout(
                [
                    make_session_meta(cwd=self.workspace),
                    make_command_execution(
                        ["/bin/zsh", "-lc", f"cat '{rel_trap}'"],
                        cwd="/bad\x00/cmd",
                        parsed_cmd=[{"type": "read", "cmd": f"cat '{rel_trap}'", "path": rel_trap}],
                    ),
                    make_function_call("fc-bad-rel", "read_file", {"file_path": rel_trap, "workdir": "/bad\x00/wd"}),
                    make_function_call_output("fc-bad-rel", {"content": "ok"}),
                    {"type": "turn_context", "payload": {"cwd": "/bad\x00/turn"}},
                    make_function_call("fc-turn-rel", "exec_command", {"cmd": f"cat '{rel_trap}'"}),
                    make_function_call_output("fc-turn-rel", "Exit code: 0\nbody"),
                    make_function_call("fc-turn-abs", "exec_command", {"cmd": f"cat '{s_abs}'"}),
                    make_function_call_output("fc-turn-abs", "Exit code: 0\nbody"),
                    make_compacted(),
                ],
                filename="rollout-corrupt-cwd.jsonl",
            )
            with unittest.mock.patch.dict(os.environ, {"HOME": str(self.fake_home), "CODEX_HOME": str(self.codex_home)}):
                resp = HOOK_MOD.run(json.dumps(self.make_hook_payload(rollout, cwd="/bad\x00/payload")))
            marker = parse_marker_from_message(extract_additional_context(resp))
            self.assertEqual([x["name"] for x in marker["offered"]], ["abs-healthy"])
            self.assertNotIn("cwd-trap", [x["name"] for x in marker["offered"]])
            self.assertTrue(s_trap.is_file())
        finally:
            os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
