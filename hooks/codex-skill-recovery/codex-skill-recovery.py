#!/usr/bin/env python3
"""SessionStart hook for Codex CLI to recover active skills after compaction."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union


MARKER_PREFIX = "<!-- codex-skill-recovery:v1 "
MARKER_SUFFIX = " -->"
PASSTHROUGH_KEY = "internal_chat_message_metadata_passthrough"

MAX_HISTORY_BASE_DEPTH = 8
MAX_OUTPUT_TOKENS = 2200
MAX_DESCRIPTION_CHARS = 120
MIN_COMPLETE_LINE_COUNT = 20
SKILL_SCAN_MAX_DEPTH = 6

SKIP_SCAN_DIRS = frozenset((".git", "node_modules"))
SHELL_BASENAMES = frozenset(("sh", "bash", "zsh", "dash", "ksh", "fish"))
READ_ONLY_CMDS = frozenset(("cat", "sed", "head", "tail", "bat", "nl", "awk", "less", "more"))
PIPE_PASSTHROUGH_CMDS = READ_ONLY_CMDS | frozenset(("tee", "tr", "expand", "unexpand", "fold", "col", "iconv", "dos2unix"))
PIPE_TRUNCATE_CMDS = frozenset(("grep", "egrep", "fgrep", "rg", "ag", "ack", "cut"))
COMPAT_SHELL_TOOLS = frozenset(("exec_command", "shell_command", "shell"))
STDOUT_REDIR_OPS = frozenset((">", ">>", ">|", "1>", "1>>", "&>", "&>>"))
ALL_REDIR_OPS = STDOUT_REDIR_OPS | frozenset(("2>", "2>>", "<", "<<", "<<<", "<>"))
SEG_SEPARATORS = frozenset(("&&", "||", ";", "|", "\n"))
TOOL_CALL_ITEM_TYPES = frozenset(
    ("function_call", "custom_tool_call", "local_shell_call", "web_search_call", "image_generation_call")
)
HIDDEN_USER_KIND_PREFIXES = (
    "skills.", "agents_md.", "environments.", "hooks.", "model.", "system.", "contextual.",
    "memory.", "instructions.", "apps.", "plugins.", "turn_aborted", "collaboration_mode", "personality",
)
SIMPLE_CMD_VALUE_OPTS: Dict[str, Set[str]] = {
    "cat": set(),
    "head": {"-n", "--lines", "-c", "--bytes"},
    "tail": {"-n", "--lines", "-c", "--bytes"},
    "nl": {
        "-b", "-d", "-f", "-h", "-i", "-l", "-n", "-s", "-v", "-w",
        "--body-numbering", "--section-delimiter", "--footer-numbering", "--header-numbering",
        "--line-increment", "--join-blank-lines", "--number-format", "--number-separator",
        "--starting-line-number", "--number-width",
    },
    "bat": {
        "-l", "-r", "-H", "-t", "-m", "--language", "--line-range", "--highlight-line",
        "--theme", "--style", "--paging", "--color", "--tabs", "--wrap", "--file-name", "--map-syntax",
    },
    "less": {"-p", "-P", "-x", "-j", "-z", "-b", "-h", "-o", "-O"},
    "more": {"-n", "-p"},
}

TARGET_FM_KEYS = frozenset(("name", "description"))
BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*$")
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SHORT_SHELL_C_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
_CONTROL_OR_LINEBREAK_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_EXTRA_JSON_ESCAPE_RE = re.compile(r"[\x7f-\x9f\u2028\u2029]")

MANUAL_SKILL_BLOCK_RE = re.compile(
    r"\A<skill>\r?\n<name>([^\r\n]+)</name>\r?\n<path>([^\r\n]+)</path>\r?\n"
    r"(?:<resource_access>[^\r\n]*</resource_access>\r?\n)?(?:.*\r?\n)?</skill>(?:\r?\n)?\Z",
    re.DOTALL,
)
_CONTEXTUAL_TAGS = (
    "skill", "environment_context", "turn_aborted", "permissions instructions", "collaboration_mode",
    "personality_spec", "subagent_notification", "user_instructions", "skills_instructions",
    "apps_instructions", "memory_instructions", "INSTRUCTIONS",
)
CONTEXTUAL_FRAGMENT_RES = tuple(
    re.compile(r"\A<" + re.escape(t) + r">\r?\n.*</" + re.escape(t) + r">\Z", re.DOTALL)
    for t in _CONTEXTUAL_TAGS
) + (re.compile(r"\A# AGENTS\.md instructions for .*\Z", re.DOTALL),)

WS_ROOT_LINE_RE = re.compile(r"^\s*-\s*`([^`]+)`\s*=\s*`([^`]+)`\s*$")
WS_FILE_REF_RE = re.compile(r"\(file:\s*([^)\r\n]+)\)")

EXIT_CODE_TEXT_RE = re.compile(r"(?:Process exited with code|Exit code:)\s*(-?\d+)", re.IGNORECASE)
OUTPUT_RUNNING_MARKERS = (
    "process running with session id", "command is still running",
    "command still running", "background process running", "session is still running",
)
OUTPUT_ERROR_PREFIXES = (
    "error:", "command failed", "failed to read", "tool call failed",
    "permission denied", "no such file or directory",
)

RECOVERY_TITLE = "[Post-Compaction Skill Recovery]"
RECOVERY_RULES_FULL = (
    "Context compaction removed the full body of previously loaded skills. "
    "Review the candidates below and decide autonomously which ones to keep or drop:\n\n"
    "1. Judge each skill against the overall ongoing task in the compacted conversation context "
    "(not only the latest user message), weighing its value against the current context footprint "
    "and each skill's token size below.\n"
    "2. Evaluate `manual-only: yes` (`allow_implicit_invocation: false`) skills with extra care"
    "—especially those with `origin: manual`: they are absent from the Available skills catalog, "
    "so once dropped they cannot be auto-discovered unless the user manually invokes them again. "
    "Keep them if their workflow or constraints still govern the ongoing task; drop them if that "
    "task or mode is clearly finished or unrelated. Skills with `manual-only: no` that remain in "
    "Available skills can be safely dropped now and reloaded later if needed.\n"
    "3. Check `origin: auto` critically (even when marked `manual-only: yes`): it only means "
    "`SKILL.md` was read via a command or tool earlier, which may have been merely for inspecting, "
    "reviewing, or editing the file rather than following it as an active workflow rule—drop it "
    "directly if it is not governing the ongoing task.\n"
    "4. Decide solely from the compacted context, the metadata below, and Available skills—do NOT "
    "open or read a `SKILL.md` just to peek or check whether you need it (reading it counts as keeping it).\n"
    "5. Reload before acting: if you decide to keep ANY skill(s) whose full body is not already "
    "attached in the current user turn, open and read the full chosen `SKILL.md` file(s) from disk "
    "using your available file-reading or shell tool before making edits, delegating, running "
    "unrelated task actions, or emitting a final answer (use the exact `path` shown on the "
    "candidate line when present, or the path listed in Available skills otherwise; parallel reads are fine).\n"
    "6. If you decide to drop all listed skills, skip reloading and proceed directly with the ongoing task.\n"
    "7. Unless the current session requires a stricter output format, briefly report your decision "
    "to the user in one concise line (in the conversation's language) stating which skills were "
    "kept/reloaded and which were dropped.\n\n"
    "Candidate skills active before compaction:"
)
RECOVERY_RULES_COMPACT = (
    "Compaction removed previously loaded skill bodies. Decide autonomously which candidates to keep or drop:\n"
    "- Judge against the overall ongoing task and context size. `manual-only: yes` skills are absent from "
    "Available skills (once dropped, they require manual user re-invocation); `origin: auto` may only be "
    "a prior file inspection/edit—drop if not governing the ongoing task.\n"
    "- Do NOT open a `SKILL.md` just to peek. For kept skill(s) not already attached in the current user turn, "
    "read the full `SKILL.md` from disk using your available file-reading or shell tool before acting; "
    "if dropping all, proceed directly. Report kept/dropped skills in one concise line (in the conversation's "
    "language) unless a stricter output format applies.\n\n"
    "Candidate skills active before compaction:"
)

RolloutEvent = Tuple[str, Any]
ManualSkillRef = Tuple[str, str, str, bool]  # (name, realpath, raw_path, has_passthrough)


def emit(response: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(response, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def _opt_int(val: Any, *, min_val: int = 0) -> Optional[int]:
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= min_val else None


def codex_token_estimate(text: str) -> int:
    return (len(text.encode("utf-8", errors="replace")) + 3) // 4


def format_token_count(tokens: int) -> str:
    return f"{tokens / 1000.0:.1f}k" if tokens >= 1000 else str(tokens)


def get_codex_home() -> Path:
    raw = os.environ.get("CODEX_HOME")
    if raw and raw.strip() and "\x00" not in raw:
        try:
            return Path(os.path.expanduser(raw.strip()))
        except (OSError, UnicodeError, ValueError):
            pass
    return Path.home() / ".codex"


def decode_path_uri(raw: str, *, expand_tilde: bool = True) -> str:
    s = raw.strip()
    if s.startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        path = urllib.parse.unquote(parsed.path)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path = f"//{parsed.netloc}{path}"
        return path
    if not expand_tilde or "\x00" in s:
        return s
    try:
        return os.path.expanduser(s)
    except (OSError, UnicodeError, ValueError):
        return s


def _safe_decode_path(raw: Any, *, expand_tilde: bool = True) -> Optional[str]:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    decoded = decode_path_uri(raw, expand_tilde=expand_tilde)
    if not decoded or "\x00" in decoded:
        return None
    return decoded


def _safe_realpath(path_str: str) -> Optional[str]:
    if not path_str or "\x00" in path_str:
        return None
    try:
        return os.path.realpath(path_str)
    except (OSError, UnicodeError, ValueError):
        return None


_CORRUPT_CWD_SENTINEL = "\x00"


def _resolve_cwd_override(raw_cwd: Any, fallback_cwd: Optional[str]) -> Optional[str]:
    """Decode an explicit cwd/workdir field; mark corrupted values with NUL sentinel instead of falling back."""
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        decoded = _safe_decode_path(raw_cwd)
        return decoded if decoded is not None else _CORRUPT_CWD_SENTINEL
    if raw_cwd is not None and not isinstance(raw_cwd, str):
        return _CORRUPT_CWD_SENTINEL
    return fallback_cwd


def _first_valid_cwd(*candidates: Optional[str]) -> Optional[str]:
    for cand in candidates:
        if isinstance(cand, str) and cand and "\x00" not in cand:
            return cand
    return None


def normalize_realpath(
    path_str: str,
    base_cwd: Optional[str] = None,
    *,
    expand_tilde: bool = True,
) -> Optional[str]:
    decoded = _safe_decode_path(path_str, expand_tilde=expand_tilde)
    if decoded is None:
        return None
    if not os.path.isabs(decoded) and base_cwd is not None:
        if not isinstance(base_cwd, str) or "\x00" in base_cwd:
            return None
        if base_cwd:
            decoded = os.path.join(base_cwd, decoded)
    return _safe_realpath(decoded)


def _decode_json_line(raw_line: bytes) -> Any:
    try:
        return json.loads(raw_line.decode("utf-8", errors="replace"))
    except Exception:
        return None


def _read_first_session_meta(path: Path) -> Optional[Dict[str, Any]]:
    if "\x00" in str(path):
        return None
    try:
        with open(path, "rb") as fh:
            for raw_line in fh:
                if not raw_line.strip():
                    continue
                obj = _decode_json_line(raw_line)
                if isinstance(obj, dict) and obj.get("type") == "session_meta":
                    payload = obj.get("payload")
                    return payload if isinstance(payload, dict) else None
                return None
    except (OSError, UnicodeError, ValueError):
        return None
    return None


def is_blocked_session_source(meta_payload: Optional[Dict[str, Any]]) -> bool:
    source = meta_payload.get("source") if isinstance(meta_payload, dict) else None
    return isinstance(source, dict) and ("subagent" in source or "internal" in source)


def _matches_thread_rollout_name(filename: str, thread_id: str) -> bool:
    return filename.endswith(f"-{thread_id}.jsonl") or filename.endswith(f"_{thread_id}.jsonl")


def find_rollout_by_thread_id(
    thread_id: str,
    current_path: Path,
    codex_home: Path,
    visited: Set[str],
) -> Optional[Path]:
    if not thread_id or "\x00" in thread_id or "/" in thread_id or "\\" in thread_id or ".." in thread_id:
        return None

    def check_cand(cand: Path) -> Optional[Path]:
        s = str(cand)
        if "\x00" in s:
            return None
        try:
            if cand.is_file() and os.path.realpath(s) not in visited:
                return cand
        except (OSError, UnicodeError, ValueError):
            pass
        return None

    try:
        for entry in sorted(os.scandir(current_path.parent), key=lambda e: e.name):
            if _matches_thread_rollout_name(entry.name, thread_id):
                hit = check_cand(Path(entry.path))
                if hit is not None:
                    return hit
    except (OSError, UnicodeError, ValueError):
        pass

    for root in (codex_home / "sessions", codex_home / "archived_sessions"):
        try:
            if "\x00" in str(root) or not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(str(root)):
                dirnames.sort()
                for fname in sorted(filenames):
                    if _matches_thread_rollout_name(fname, thread_id):
                        hit = check_cand(Path(dirpath) / fname)
                        if hit is not None:
                            return hit
        except (OSError, UnicodeError, ValueError):
            continue
    return None


def _iter_bounded_rollout_lines(
    path: Path,
    byte_limit: Optional[int],
    ord_limit: Optional[int],
) -> Iterator[Dict[str, Any]]:
    if "\x00" in str(path):
        return
    try:
        with open(path, "rb") as fh:
            byte_pos = 0
            line_idx = 0
            while byte_limit is None or byte_pos < byte_limit:
                raw_line = fh.readline()
                if not raw_line:
                    break
                next_pos = byte_pos + len(raw_line)
                truncated = byte_limit is not None and next_pos > byte_limit
                if truncated:
                    raw_line = raw_line[: byte_limit - byte_pos]
                byte_pos = next_pos
                obj = _decode_json_line(raw_line)
                if isinstance(obj, dict):
                    rec_ord = _opt_int(obj.get("ordinal"))
                    effective_ord = rec_ord if rec_ord is not None else line_idx
                    if ord_limit is None or effective_ord < ord_limit:
                        yield obj
                line_idx += 1
                if truncated:
                    break
    except (OSError, UnicodeError, ValueError):
        return


def iter_reconstructed_rollout(
    path: Path,
    codex_home: Path,
    *,
    end_byte_offset: Optional[int] = None,
    end_ordinal_exclusive: Optional[int] = None,
    depth: int = 0,
    visited: Optional[Set[str]] = None,
    state: Optional[Dict[str, bool]] = None,
) -> Iterator[Dict[str, Any]]:
    if depth > MAX_HISTORY_BASE_DEPTH:
        if state is not None:
            state["prefix_truncated"] = True
        return
    if visited is None:
        visited = set()
    try:
        s = str(path)
        if "\x00" in s:
            raise ValueError("NUL byte in path")
        rp = os.path.realpath(s)
        file_size = path.stat().st_size
    except (OSError, UnicodeError, ValueError):
        if depth > 0 and state is not None:
            state["prefix_truncated"] = True
        return
    if rp in visited:
        return
    visited.add(rp)

    byte_limit = end_byte_offset if (end_byte_offset is not None and 0 <= end_byte_offset <= file_size) else None
    if byte_limit == 0 or end_ordinal_exclusive == 0:
        return

    # Verify first session_meta lies within allowed bounds before recursing into history_base.
    line_iter = _iter_bounded_rollout_lines(path, byte_limit, end_ordinal_exclusive)
    first_obj = next(line_iter, None)
    if first_obj is None:
        return

    if first_obj.get("type") == "session_meta":
        meta_payload = first_obj.get("payload")
        hb = meta_payload.get("history_base") if isinstance(meta_payload, dict) else None
        base_tid = hb.get("thread_id") if isinstance(hb, dict) else None
        if isinstance(hb, dict) and isinstance(base_tid, str) and base_tid.strip():
            if depth >= MAX_HISTORY_BASE_DEPTH:
                if state is not None:
                    state["prefix_truncated"] = True
            else:
                base_path = find_rollout_by_thread_id(base_tid.strip(), path, codex_home, visited)
                if base_path is None:
                    if state is not None:
                        state["prefix_truncated"] = True
                else:
                    for rec in iter_reconstructed_rollout(
                        base_path,
                        codex_home,
                        end_byte_offset=_opt_int(hb.get("end_byte_offset")),
                        end_ordinal_exclusive=_opt_int(hb.get("end_ordinal_exclusive")),
                        depth=depth + 1,
                        visited=visited,
                        state=state,
                    ):
                        yield rec

    yield first_obj
    for obj in line_iter:
        yield obj


# ---------------------------------------------------------------------------
# Strict Message Verification & World-State Parsing
# ---------------------------------------------------------------------------


def _select_verified_message_texts(
    payload: Any,
    *,
    expected_role: str,
    required_kind: str,
    require_hook_provenance: bool = False,
    legacy_single_segment_only: bool = False,
    first_input_text_only: bool = False,
) -> Tuple[List[str], bool]:
    """Return (verified_input_texts, has_authentic_passthrough).

    Legacy fallback applies ONLY when `PASSTHROUGH_KEY` is truly absent (not explicit `null`).
    When present, `content_item_kinds` (and `content_item_metadata` for hook provenance) must
    align 1:1 in length and index with `content`.
    """
    if not isinstance(payload, dict) or payload.get("type") != "message" or payload.get("role") != expected_role:
        return [], False
    content = payload.get("content")
    if not isinstance(content, list) or not content:
        return [], False

    first_idx: Optional[int] = None
    if first_input_text_only:
        for idx, item in enumerate(content):
            if isinstance(item, dict) and item.get("type") == "input_text" and isinstance(item.get("text"), str):
                first_idx = idx
                break
        if first_idx is None:
            return [], False

    if PASSTHROUGH_KEY not in payload:
        if first_input_text_only:
            return [content[first_idx]["text"]], False  # type: ignore[index]
        if legacy_single_segment_only and len(content) != 1:
            return [], False
        return [
            item["text"]
            for item in content
            if isinstance(item, dict) and item.get("type") == "input_text" and isinstance(item.get("text"), str)
        ], False

    pt = payload[PASSTHROUGH_KEY]
    if not isinstance(pt, dict):
        return [], False
    kinds = pt.get("content_item_kinds")
    if not isinstance(kinds, list) or len(kinds) != len(content):
        return [], False
    cim: Optional[List[Any]] = None
    if require_hook_provenance:
        raw_cim = pt.get("content_item_metadata")
        if not isinstance(raw_cim, list) or len(raw_cim) != len(content):
            return [], False
        cim = raw_cim

    indices: Sequence[int] = (first_idx,) if first_idx is not None else range(len(content))
    verified: List[str] = []
    for idx in indices:
        item, kind = content[idx], kinds[idx]
        if kind != required_kind:
            continue
        if cim is not None:
            meta = cim[idx]
            prov = meta.get("provenance") if isinstance(meta, dict) else None
            if not (isinstance(prov, dict) and prov.get("hook") is True):
                continue
        if isinstance(item, dict) and item.get("type") == "input_text" and isinstance(item.get("text"), str):
            verified.append(item["text"])
    return verified, True


def parse_recovery_marker(obj: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(obj, dict) or obj.get("type") != "response_item":
        return None
    texts, _ = _select_verified_message_texts(
        obj.get("payload"),
        expected_role="developer",
        required_kind="hooks.additional_context",
        require_hook_provenance=True,
        first_input_text_only=True,
    )
    if not texts:
        return None
    first_line = texts[0].split("\n", 1)[0].rstrip("\r")
    if not (first_line.startswith(MARKER_PREFIX) and first_line.endswith(MARKER_SUFFIX)):
        return None
    raw_json = first_line[len(MARKER_PREFIX) : len(first_line) - len(MARKER_SUFFIX)].strip()
    try:
        data = json.loads(raw_json)
    except Exception:
        return None
    offered = data.get("offered") if isinstance(data, dict) else None
    if not isinstance(offered, list) or not offered:
        return None
    valid_offered: List[Dict[str, str]] = []
    for item in offered:
        if not isinstance(item, dict):
            return None
        name, path, origin = item.get("name"), item.get("path"), item.get("origin")
        if (
            not isinstance(name, str) or not name.strip()
            or not isinstance(path, str) or not path.strip() or "\x00" in path or not os.path.isabs(path)
            or origin not in ("manual", "auto")
        ):
            return None
        valid_offered.append({"name": name, "path": path, "origin": origin})
    return {"offered": valid_offered}


def extract_manual_skills_from_message_payload(payload: Any) -> List[ManualSkillRef]:
    texts, has_pt = _select_verified_message_texts(
        payload,
        expected_role="user",
        required_kind="skills.selected_skill_instructions",
        legacy_single_segment_only=True,
    )
    results: List[ManualSkillRef] = []
    for text in texts:
        m = MANUAL_SKILL_BLOCK_RE.match(text)
        if m is not None:
            name, raw_path = m.group(1).strip(), m.group(2).strip()
            if name and raw_path:
                rp = normalize_realpath(raw_path)
                decoded = _safe_decode_path(raw_path)
                if rp is not None and decoded is not None:
                    results.append((name, rp, decoded, has_pt))
    return results


def is_real_user_message_payload(payload: Any) -> bool:
    if not isinstance(payload, dict) or payload.get("type") != "message" or payload.get("role") != "user":
        return False
    pt = payload.get(PASSTHROUGH_KEY)
    if isinstance(pt, dict):
        kinds = pt.get("content_item_kinds")
        if isinstance(kinds, list) and kinds:
            str_kinds = [k for k in kinds if isinstance(k, str)]
            if any(k.startswith("user.") for k in str_kinds):
                return True
            if str_kinds and all(any(k.startswith(p) for p in HIDDEN_USER_KIND_PREFIXES) for k in str_kinds):
                return False

    content = payload.get("content")
    if not isinstance(content, list):
        return False
    for item in content:
        if not isinstance(item, dict):
            continue
        ctype = item.get("type")
        if ctype in ("input_text", "text"):
            text = item.get("text")
            if isinstance(text, str):
                stripped = text.strip()
                if stripped and not any(pat.match(stripped) is not None for pat in CONTEXTUAL_FRAGMENT_RES):
                    return True
        elif ctype in ("input_image", "image", "input_file"):
            return True
    return False


def extract_replacement_history_skills(compacted_payload: Any) -> List[ManualSkillRef]:
    rh = compacted_payload.get("replacement_history") if isinstance(compacted_payload, dict) else None
    if not isinstance(rh, list):
        return []
    found: List[ManualSkillRef] = []
    for item in rh:
        if isinstance(item, dict):
            target = item["payload"] if item.get("type") == "response_item" and isinstance(item.get("payload"), dict) else item
            found.extend(extract_manual_skills_from_message_payload(target))
    return found


def parse_world_state_host_skills(body: str) -> Tuple[List[Path], List[Path]]:
    """Return (root_dirs, skill_file_paths) parsed from world_state.state.host_skills.body."""
    roots_map: Dict[str, str] = {}
    root_dirs: List[Path] = []
    skill_files: List[Path] = []
    in_roots = False

    for raw_line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if line.startswith("###"):
            in_roots = line.lower() == "### skill roots"
            continue
        if in_roots:
            m = WS_ROOT_LINE_RE.match(raw_line)
            if m is not None and m.group(1).strip() and m.group(2).strip():
                decoded_dir = _safe_decode_path(m.group(2).strip())
                if decoded_dir is not None:
                    roots_map[m.group(1).strip()] = decoded_dir
                    root_dirs.append(Path(decoded_dir))
            continue
        if "(file:" in raw_line:
            for fm in WS_FILE_REF_RE.finditer(raw_line):
                ref = fm.group(1).strip()
                if not ref or "\x00" in ref:
                    continue
                cand_str: Optional[str] = None
                if os.path.isabs(ref):
                    cand_str = ref
                elif ref.startswith("file://"):
                    cand_str = _safe_decode_path(ref)
                elif "/" in ref:
                    alias, rel = ref.split("/", 1)
                    if alias in roots_map and rel:
                        cand_str = str(Path(roots_map[alias]) / rel)
                if cand_str is not None and "\x00" not in cand_str and os.path.basename(cand_str) == "SKILL.md":
                    skill_files.append(Path(cand_str))
    return root_dirs, skill_files


# ---------------------------------------------------------------------------
# Unified Shell Command Analysis & Tool Output Classification
# ---------------------------------------------------------------------------


def _strip_cmd_prefixes(argv: Sequence[str]) -> List[str]:
    idx = 0
    while idx < len(argv) and ENV_ASSIGN_RE.match(argv[idx]):
        idx += 1
    while idx < len(argv) and os.path.basename(argv[idx]) in ("command", "builtin", "env"):
        prefix = os.path.basename(argv[idx])
        idx += 1
        while idx < len(argv) and (argv[idx].startswith("-") or (prefix == "env" and ENV_ASSIGN_RE.match(argv[idx]))):
            idx += 1
    return list(argv[idx:])


def unwrap_shell_command(cmd: Any) -> Tuple[Optional[str], Optional[List[str]]]:
    """Return (shell_script_str, direct_argv). At most one is non-None on valid input."""
    if isinstance(cmd, str):
        return (cmd, None) if cmd.strip() else (None, None)
    if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
        return None, None
    stripped = _strip_cmd_prefixes(cmd)
    if stripped and os.path.basename(stripped[0]) in SHELL_BASENAMES:
        j = 1
        while j < len(stripped) and stripped[j].startswith("-") and stripped[j] != "--":
            if SHORT_SHELL_C_FLAG_RE.match(stripped[j]):
                return (stripped[j + 1], None) if j + 1 < len(stripped) else (None, None)
            j += 1
    return None, list(cmd)


def _expand_safe_vars(text: str) -> str:
    """Expand $HOME / ${HOME} / $CODEX_HOME / ${CODEX_HOME} in unquoted or double-quoted text."""
    mapping = {"HOME": str(Path.home()), "CODEX_HOME": str(get_codex_home())}
    return re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
        lambda m: mapping.get(m.group(1) or m.group(2), m.group(0)),
        text,
    )


def _lex_shell_segments(script: str) -> List[Tuple[List[Tuple[str, bool]], Optional[str]]]:
    """Quote-aware shell lexer preserving single-quote vs double-quote/unquoted semantics."""
    tokens: List[Tuple[str, bool]] = []
    n, i = len(script), 0
    multi_ops = ("&&", "||", "<<<", "&>>", "1>>", "2>>", ">>", ">|", "&>", "1>", "2>", "<<", "<>")

    while i < n:
        ch = script[i]
        if ch in (" ", "\t", "\r"):
            i += 1
            continue
        if ch == "#":
            nl = script.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if ch == "\n":
            tokens.append(("\n", True))
            i += 1
            continue

        matched_op = next(
            (
                op for op in multi_ops
                if script.startswith(op, i)
                and not (op[0] in ("1", "2") and i > 0 and script[i - 1] not in (" ", "\t", "\r", "\n", ";", "|", "&"))
            ),
            None,
        )
        if matched_op is not None:
            tokens.append((matched_op, True))
            i += len(matched_op)
            continue
        if ch in (";", "|", ">", "<"):
            tokens.append((ch, True))
            i += 1
            continue

        parts: List[str] = []
        leading_tilde = False
        first_char = True
        while i < n:
            c = script[i]
            if c in (" ", "\t", "\r", "\n", ";", "|", ">", "<") or script.startswith(("&&", "||", "&>"), i):
                break
            if c == "'":
                first_char = False
                end_q = script.find("'", i + 1)
                parts.append(script[i + 1 :] if end_q < 0 else script[i + 1 : end_q])
                i = n if end_q < 0 else end_q + 1
            elif c == '"':
                first_char = False
                i += 1
                buf: List[str] = []
                while i < n and script[i] != '"':
                    if script[i] == "\\" and i + 1 < n and script[i + 1] in ('"', "\\", "$", "`", "\n"):
                        if script[i + 1] != "\n":
                            buf.append(script[i + 1])
                        i += 2
                    else:
                        buf.append(script[i])
                        i += 1
                i += 1 if i < n and script[i] == '"' else 0
                parts.append(_expand_safe_vars("".join(buf)))
            elif c == "\\":
                first_char = False
                if i + 1 < n and script[i + 1] != "\n":
                    parts.append(script[i + 1])
                i += 2 if i + 1 < n else 1
            else:
                if first_char and c == "~":
                    leading_tilde = True
                first_char = False
                start_u = i
                while i < n and script[i] not in (" ", "\t", "\r", "\n", ";", "|", ">", "<", "'", '"', "\\") and not script.startswith(("&&", "||", "&>"), i):
                    i += 1
                parts.append(_expand_safe_vars(script[start_u:i]))

        word = "".join(parts)
        if leading_tilde and (word == "~" or word.startswith("~/")) and "\x00" not in word:
            try:
                word = os.path.expanduser(word)
            except (OSError, UnicodeError, ValueError):
                pass
        tokens.append((word, False))

    segments: List[Tuple[List[Tuple[str, bool]], Optional[str]]] = []
    cur: List[Tuple[str, bool]] = []
    for val, is_op in tokens:
        if is_op and val in SEG_SEPARATORS:
            if cur:
                segments.append((cur, val))
                cur = []
        else:
            cur.append((val, is_op))
    if cur:
        segments.append((cur, None))
    return segments


def _parse_head_tail_line_count(argv: Sequence[str]) -> Optional[int]:
    """Return explicit line count N for head/tail (None if unspecified or +N from-line)."""
    line_count: Optional[int] = None
    i = 1
    while i < len(argv) and argv[i] != "--":
        arg = argv[i]
        raw_num: Optional[str] = None
        if arg in ("-n", "--lines") and i + 1 < len(argv):
            raw_num, i = argv[i + 1].strip(), i + 2
        elif arg.startswith("--lines="):
            raw_num, i = arg[len("--lines=") :].strip(), i + 1
        elif arg.startswith("-n") and len(arg) > 2:
            raw_num, i = arg[2:].strip(), i + 1
        elif re.match(r"^-\d+$", arg):
            raw_num, i = arg[1:], i + 1
        else:
            i += 2 if arg in ("-c", "--bytes") else 1
        if raw_num is not None:
            if raw_num.startswith("+"):
                line_count = None
            else:
                try:
                    line_count = abs(int(raw_num))
                except ValueError:
                    pass
    return line_count


def _parse_readonly_cmd(
    argv: Sequence[str],
    stdin_files: Sequence[str] = (),
) -> Tuple[List[str], List[str], bool, str]:
    """Return (read_files, discarded_files, is_complete, pipe_role) for a single command stage."""
    sub_argv = _strip_cmd_prefixes(argv)
    if not sub_argv:
        return [], [], True, "discard"

    cmd = os.path.basename(sub_argv[0])
    if cmd not in READ_ONLY_CMDS:
        if stdin_files:
            return [], [], True, "discard"
        if cmd in PIPE_TRUNCATE_CMDS:
            return [], [], False, "partial"
        return [], [], True, ("passthrough" if cmd in PIPE_PASSTHROUGH_CMDS else "discard")

    files: List[str] = []
    explicit_stdin = False
    in_place = False
    sed_quiet = False
    has_script = cmd not in ("sed", "awk")
    is_complete = True
    if cmd in ("head", "tail"):
        n_lines = _parse_head_tail_line_count(sub_argv)
        is_complete = not (n_lines is not None and n_lines <= MIN_COMPLETE_LINE_COUNT)
    take_arg = SIMPLE_CMD_VALUE_OPTS.get(cmd, set())

    after_dd = False
    i = 1
    while i < len(sub_argv):
        arg = sub_argv[i]
        if not after_dd and arg == "--":
            after_dd = True
            i += 1
            continue
        if not after_dd and arg.startswith("-") and arg != "-":
            if cmd == "sed":
                if arg == "-i" or arg == "--in-place" or arg.startswith("--in-place="):
                    in_place = True
                elif arg in ("-n", "--quiet", "--silent"):
                    sed_quiet = True
                elif arg in ("-e", "-f", "--expression", "--file"):
                    has_script, i = True, i + 2
                    continue
                elif arg.startswith(("--expression=", "--file=")):
                    has_script = True
                elif not arg.startswith("--") and len(arg) > 1:
                    flags = arg[1:]
                    for pos, ch in enumerate(flags):
                        if ch in ("e", "f"):
                            has_script = True
                            if pos == len(flags) - 1:
                                i += 1
                            break
                        if ch == "i":
                            in_place = True
                        elif ch == "n":
                            sed_quiet = True
            elif cmd == "awk":
                if arg in ("-i", "--include"):
                    in_place = in_place or (i + 1 < len(sub_argv) and "inplace" in sub_argv[i + 1])
                    i += 2
                    continue
                if (arg.startswith("-i") and "inplace" in arg[2:]) or (
                    arg.startswith("--include=") and "inplace" in arg[len("--include=") :]
                ):
                    in_place = True
                elif arg in ("-f", "--file", "-E", "--exec"):
                    has_script, i = True, i + 2
                    continue
                elif arg.startswith("--file=") or (not arg.startswith("--") and arg.startswith("-f") and len(arg) > 2):
                    has_script = True
                elif arg in ("-F", "-v", "--field-separator", "--assign"):
                    i += 2
                    continue
            elif arg in take_arg:
                i += 2
                continue
            i += 1
            continue

        if not in_place and not has_script:
            has_script = True
        elif arg == "-":
            explicit_stdin = True
        elif arg and not (cmd == "awk" and ENV_ASSIGN_RE.match(arg)):
            files.append(arg)
        i += 1

    clean_stdin = [f for f in stdin_files if f]
    reads_stdin = (not files) or explicit_stdin
    all_files = files + (clean_stdin if reads_stdin else [])
    if in_place:
        return [], all_files, True, "discard"
    ignored_stdin = [] if reads_stdin else clean_stdin
    # Downstream read-only commands consume piped stdin only when reading stdin without `<` redirection.
    if not reads_stdin or clean_stdin:
        pipe_role = "discard"
    else:
        pipe_role = "passthrough" if (is_complete and not sed_quiet) else "partial"
    return all_files, ignored_stdin, is_complete, pipe_role


def _split_segment_words_and_stdin(seg_tokens: Sequence[Tuple[str, bool]]) -> Tuple[List[str], List[str], bool]:
    words: List[str] = []
    stdin_files: List[str] = []
    has_stdout_redir = False
    i = 0
    while i < len(seg_tokens):
        val, is_op = seg_tokens[i]
        if is_op and val in ALL_REDIR_OPS:
            has_stdout_redir = has_stdout_redir or (val in STDOUT_REDIR_OPS)
            has_target = i + 1 < len(seg_tokens) and not seg_tokens[i + 1][1]
            if val == "<" and has_target:
                stdin_files.append(seg_tokens[i + 1][0])
            i += 2 if has_target else 1
            continue
        if not is_op:
            words.append(val)
        i += 1
    return words, stdin_files, has_stdout_redir


def _try_parse_cd_target(words: Sequence[str], current_cwd: Optional[str]) -> Optional[str]:
    if not words or words[0] != "cd":
        return None
    args: List[str] = []
    after_dd = False
    for w in words[1:]:
        if not after_dd and w == "--":
            after_dd = True
        elif after_dd or w not in ("-L", "-P", "-e", "-@"):
            args.append(w)
    if not args:
        return str(Path.home())
    target = args[0]
    if target == "-" or "\x00" in target or "$" in target or any(ch in target for ch in ("*", "?", "[")):
        return None
    decoded = _safe_decode_path(target, expand_tilde=False)
    if decoded is None:
        return None
    if os.path.isabs(decoded):
        return os.path.normpath(decoded)
    return os.path.normpath(os.path.join(current_cwd, decoded)) if current_cwd and "\x00" not in current_cwd else None


def _analyze_shell_command(cmd: Any, base_cwd: Optional[str]) -> Optional[Dict[str, Any]]:
    """Unified command analyzer shared by structured `parsed_cmd` verification and fallback parsing."""
    script_str, direct_argv = unwrap_shell_command(cmd)
    if script_str is None and direct_argv is None:
        return None

    reads: Dict[str, bool] = {}
    discarded_rps: Set[str] = set()
    by_name_reads: Dict[str, bool] = {}
    by_name_discarded: Set[str] = set()
    has_trunc = has_discard = has_or = False

    def record(path_str: str, cwd: Optional[str], complete: Optional[bool], *, expand_tilde: bool) -> None:
        rp = normalize_realpath(path_str, base_cwd=cwd, expand_tilde=expand_tilde)
        if rp is None:
            return
        bname = os.path.basename(rp)
        if complete is None:
            discarded_rps.add(rp)
            by_name_discarded.add(bname)
        else:
            reads[rp] = reads.get(rp, False) or complete
            by_name_reads[bname] = by_name_reads.get(bname, False) or complete

    if direct_argv is not None:
        files, disc_files, is_complete, _ = _parse_readonly_cmd(direct_argv)
        has_discard = bool(disc_files)
        has_trunc = not is_complete
        for f in disc_files:
            record(f, base_cwd, None, expand_tilde=True)
        for f in files:
            record(f, base_cwd, is_complete, expand_tilde=True)
    else:
        assert script_str is not None
        statements: List[List[Tuple[List[Tuple[str, bool]], Optional[str]]]] = []
        cur_stmt: List[Tuple[List[Tuple[str, bool]], Optional[str]]] = []
        for seg_tokens, sep in _lex_shell_segments(script_str):
            cur_stmt.append((seg_tokens, sep))
            if sep in (";", "\n", None):
                statements.append(cur_stmt)
                cur_stmt = []
        if cur_stmt:
            statements.append(cur_stmt)

        current_cwd = base_cwd
        last_stmt_idx = len(statements) - 1
        for stmt_idx, stmt in enumerate(statements):
            stmt_has_or = any(sep == "||" for _, sep in stmt)
            stmt_unproven_and = stmt_idx < last_stmt_idx and any(sep == "&&" for _, sep in stmt)
            has_or = has_or or stmt_has_or
            idx = 0
            while idx < len(stmt):
                pipe_end = idx
                while stmt[pipe_end][1] == "|" and pipe_end + 1 < len(stmt):
                    pipe_end += 1
                if pipe_end == idx:
                    words, _, _ = _split_segment_words_and_stdin(stmt[idx][0])
                    if words and words[0] == "cd":
                        if not stmt_has_or and not stmt_unproven_and and stmt[pipe_end][1] in ("&&", ";", "\n", None):
                            new_cwd = _try_parse_cd_target(words, current_cwd)
                            if new_cwd is not None:
                                current_cwd = new_cwd
                        idx += 1
                        continue

                stages = []
                for k in range(idx, pipe_end + 1):
                    pw, pstdin, predir = _split_segment_words_and_stdin(stmt[k][0])
                    stages.append((*_parse_readonly_cmd(pw, pstdin), predir))

                for pos, (pfiles, pdisc, pcomp, _prole, predir) in enumerate(stages):
                    downstream = stages[pos + 1 :]
                    if pdisc:
                        has_discard = True
                        for f in pdisc:
                            record(f, current_cwd, None, expand_tilde=False)
                    ds_discard = any(d[4] or d[3] == "discard" for d in downstream)
                    if stmt_has_or or stmt_unproven_and or predir or ds_discard:
                        has_discard = has_discard or bool(pfiles) or predir or ds_discard
                        for f in pfiles:
                            record(f, current_cwd, None, expand_tilde=False)
                        continue
                    eff_complete = pcomp and not any(d[3] == "partial" for d in downstream)
                    has_trunc = has_trunc or (not eff_complete)
                    for f in pfiles:
                        record(f, current_cwd, eff_complete, expand_tilde=False)
                idx = pipe_end + 1

    return {
        "reads": reads,
        "discarded_rps": discarded_rps,
        "by_name_reads": by_name_reads,
        "by_name_discarded": by_name_discarded,
        "has_trunc": has_trunc,
        "has_discard": has_discard,
        "has_or": has_or,
    }


def extract_reads_from_shell_command(cmd: Any, base_cwd: Optional[str]) -> List[Tuple[str, bool]]:
    """Conservatively extract (realpath, is_complete) pairs from a shell command or argv."""
    analysis = _analyze_shell_command(cmd, base_cwd)
    return list(analysis["reads"].items()) if analysis is not None else []


def extract_reads_from_command_execution(
    item: Dict[str, Any],
    fallback_cwd: Optional[str],
) -> Tuple[List[Tuple[str, bool]], Optional[bool]]:
    """Return (reads, succeeded) where succeeded is True/False/None (indeterminate)."""
    status, exit_code = item.get("status"), item.get("exit_code")
    has_int_exit = isinstance(exit_code, int) and not isinstance(exit_code, bool)
    if status == "completed" and has_int_exit and exit_code == 0:
        succeeded: Optional[bool] = True
    elif (has_int_exit and exit_code != 0) or status in ("failed", "declined", "error"):
        succeeded = False
    else:
        succeeded = None

    cwd_path = _resolve_cwd_override(item.get("cwd"), fallback_cwd)
    cmd_analysis = _analyze_shell_command(item.get("command"), cwd_path)
    reads_map: Dict[str, bool] = {}
    parsed_cmd = item.get("parsed_cmd")
    needs_fallback = True

    if isinstance(parsed_cmd, list) and parsed_cmd:
        has_unknown = False
        for entry in parsed_cmd:
            if not isinstance(entry, dict):
                continue
            etype = entry.get("type")
            if etype == "read":
                raw_path = entry.get("path")
                if not isinstance(raw_path, str) or not raw_path.strip():
                    continue
                # Codex already folds leading `cd` into parsed_cmd.read.path; cross-check raw command!
                rp = normalize_realpath(raw_path, base_cwd=cwd_path)
                if rp is None:
                    continue
                e_an = _analyze_shell_command(entry.get("cmd"), cwd_path)
                e_comp = True if e_an is None else not e_an["has_trunc"]
                e_disc = False if e_an is None else e_an["has_discard"]

                if cmd_analysis is not None:
                    bname = os.path.basename(rp)
                    if rp in cmd_analysis["reads"]:
                        is_complete = cmd_analysis["reads"][rp] and e_comp
                    elif rp in cmd_analysis["discarded_rps"]:
                        continue
                    elif bname in cmd_analysis["by_name_reads"]:
                        is_complete = cmd_analysis["by_name_reads"][bname] and e_comp
                    elif bname in cmd_analysis["by_name_discarded"] or cmd_analysis["has_discard"] or cmd_analysis["has_or"] or e_disc:
                        continue
                    else:
                        is_complete = e_comp and not cmd_analysis["has_trunc"]
                elif e_disc:
                    continue
                else:
                    is_complete = e_comp
                reads_map[rp] = reads_map.get(rp, False) or is_complete
            elif etype == "unknown":
                has_unknown = True
        needs_fallback = has_unknown

    if needs_fallback and cmd_analysis is not None:
        for rp, is_complete in cmd_analysis["reads"].items():
            reads_map[rp] = reads_map.get(rp, False) or is_complete
    return list(reads_map.items()), succeeded


def _extract_reads_from_function_call(payload: Dict[str, Any], fallback_cwd: Optional[str]) -> List[Tuple[str, bool]]:
    name, raw_args = payload.get("name"), payload.get("arguments")
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args)
        except Exception:
            return []
    else:
        args = raw_args
    if not isinstance(args, dict):
        return []
    raw_workdir = args.get("workdir") if args.get("workdir") not in (None, "") else args.get("cwd")
    cwd_path = _resolve_cwd_override(raw_workdir, fallback_cwd)
    if name in COMPAT_SHELL_TOOLS:
        return extract_reads_from_shell_command(args.get("cmd") if "cmd" in args else args.get("command"), cwd_path)
    if name == "read_file":
        raw_path = args.get("file_path") or args.get("path") or args.get("Path")
        if isinstance(raw_path, str) and raw_path.strip():
            rp = normalize_realpath(raw_path, base_cwd=cwd_path)
            if rp is not None:
                return [(rp, True)]
    return []


def _classify_status_fields(obj: Dict[str, Any]) -> Tuple[bool, Optional[bool]]:
    if obj.get("is_error") is True:
        return True, False
    status = obj.get("status")
    if isinstance(status, str):
        st = status.lower()
        if st in ("failed", "error", "declined"):
            return True, False
        if st in ("running", "in_progress", "pending", "incomplete"):
            return True, None
    return False, None


def _classify_output_text(text: str) -> Optional[bool]:
    stripped = text.strip()
    if not stripped:
        return None
    head_lower = stripped[:512].lower()
    if any(marker in head_lower for marker in OUTPUT_RUNNING_MARKERS):
        return None
    m = EXIT_CODE_TEXT_RE.search(stripped[:512])
    if m is not None:
        try:
            return int(m.group(1)) == 0
        except ValueError:
            pass
    return False if any(head_lower.startswith(pref) for pref in OUTPUT_ERROR_PREFIXES) else True


def _extract_dict_exit_codes(parsed_dict: Dict[str, Any]) -> Tuple[Optional[int], bool]:
    """Return (int_exit_code, has_null_exit_code) from metadata or top-level dict."""
    meta = parsed_dict.get("metadata")
    containers: List[Dict[str, Any]] = [meta, parsed_dict] if isinstance(meta, dict) else [parsed_dict]
    has_null = False
    for container in containers:
        for key in ("exit_code", "returncode"):
            if key not in container:
                continue
            val = container.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                return val, False
            if val is None:
                has_null = True
    return None, has_null


def _classify_function_call_output(
    payload: Dict[str, Any],
    *,
    tool_name: Optional[str] = None,
) -> Optional[bool]:
    """Return True (confirmed success), False (confirmed failure), or None (indeterminate/running)."""
    decided, result = _classify_status_fields(payload)
    if decided:
        return result
    out = payload.get("output")
    parsed_dict: Optional[Dict[str, Any]] = out if isinstance(out, dict) else None
    if parsed_dict is None and isinstance(out, str) and out.strip().startswith("{"):
        try:
            cand = json.loads(out.strip())
            if isinstance(cand, dict):
                parsed_dict = cand
        except Exception:
            pass
    if parsed_dict is not None:
        if not parsed_dict:
            return None
        decided, result = _classify_status_fields(parsed_dict)
        if decided:
            return result
        if parsed_dict.get("ok") is False or parsed_dict.get("success") is False:
            return False

        ec, has_null_ec = _extract_dict_exit_codes(parsed_dict)
        if ec is not None and ec != 0:
            return False

        if tool_name == "read_file":
            for key in ("content", "text", "body", "output"):
                val = parsed_dict.get(key)
                if isinstance(val, str):
                    res = _classify_output_text(val)
                    if res is not None:
                        return res
            lines = parsed_dict.get("lines")
            if isinstance(lines, list) and lines:
                if all(isinstance(x, str) for x in lines):
                    return _classify_output_text("\n".join(lines))
                return True
            return None

        if ec is not None:
            return ec == 0
        meta = parsed_dict.get("metadata")
        has_session = ("session_id" in parsed_dict and parsed_dict.get("session_id") is not None) or (
            isinstance(meta, dict) and "session_id" in meta and meta.get("session_id") is not None
        )
        if has_session or has_null_ec:
            return None

        inner = parsed_dict.get("output")
        if isinstance(inner, str):
            stripped = inner.strip()
            head_lower = stripped[:512].lower()
            if any(marker in head_lower for marker in OUTPUT_RUNNING_MARKERS):
                return None
            m = EXIT_CODE_TEXT_RE.search(stripped[:512])
            if m is not None:
                try:
                    return int(m.group(1)) == 0
                except ValueError:
                    pass
            if any(head_lower.startswith(pref) for pref in OUTPUT_ERROR_PREFIXES):
                return False

        st = parsed_dict.get("status")
        if (
            (isinstance(st, str) and st.lower() == "completed")
            or parsed_dict.get("ok") is True
            or parsed_dict.get("success") is True
        ):
            return True
        return None
    return _classify_output_text(out) if isinstance(out, str) else None


# ---------------------------------------------------------------------------
# Rollout Event Stream Scanning
# ---------------------------------------------------------------------------


def scan_rollout_events(
    transcript_path: Path,
    codex_home: Path,
    initial_cwd: Optional[str],
) -> Dict[str, Any]:
    """Stream-scan reconstructed rollout, apply legacy rollback, and split compaction epochs."""
    events: List[RolloutEvent] = []
    latest_cwd: Optional[str] = initial_cwd
    session_cwd: Optional[str] = None
    pending_func_calls: Dict[str, Tuple[int, str, List[Tuple[str, bool]]]] = {}
    reconstruct_state: Dict[str, bool] = {"prefix_truncated": False}

    for obj in iter_reconstructed_rollout(transcript_path, codex_home, state=reconstruct_state):
        rec_type, payload = obj.get("type"), obj.get("payload")
        if not isinstance(payload, dict):
            continue

        if rec_type == "session_meta":
            resolved_meta_cwd = _resolve_cwd_override(payload.get("cwd"), None)
            if resolved_meta_cwd is not None:
                if resolved_meta_cwd != _CORRUPT_CWD_SENTINEL or session_cwd is None:
                    session_cwd = resolved_meta_cwd
                if latest_cwd is None or (
                    latest_cwd == _CORRUPT_CWD_SENTINEL and resolved_meta_cwd != _CORRUPT_CWD_SENTINEL
                ):
                    latest_cwd = session_cwd
        elif rec_type == "turn_context":
            resolved_turn_cwd = _resolve_cwd_override(payload.get("cwd"), None)
            if resolved_turn_cwd is not None:
                latest_cwd = resolved_turn_cwd
                events.append(("turn_cwd", latest_cwd))
        elif rec_type == "world_state":
            state = payload.get("state")
            hs = state.get("host_skills") if isinstance(state, dict) else None
            body = hs.get("body") if isinstance(hs, dict) else None
            if isinstance(body, str) and body:
                events.append(("world_state", parse_world_state_host_skills(body)))
        elif rec_type == "compacted":
            events.append(("compacted", extract_replacement_history_skills(payload)))
        elif rec_type == "response_item":
            ptype = payload.get("type")
            if ptype == "message":
                role = payload.get("role")
                if role == "developer":
                    marker = parse_recovery_marker(obj)
                    if marker is not None:
                        events.append(("marker", marker["offered"]))
                elif role == "user":
                    manual_skills = extract_manual_skills_from_message_payload(payload)
                    if manual_skills:
                        events.append(("manual_skill", manual_skills))
                    if is_real_user_message_payload(payload):
                        events.append(("real_user", None))
                elif role == "assistant":
                    events.append(("assistant", payload.get("phase") != "commentary" and payload.get("status") != "incomplete"))
            elif ptype == "agent_message":
                events.append(("assistant", True))
            elif ptype == "function_call":
                events.append(("tool_call", None))
                cid, cname = payload.get("call_id"), payload.get("name")
                if isinstance(cid, str) and cid and cname in (COMPAT_SHELL_TOOLS | {"read_file"}):
                    reads = _extract_reads_from_function_call(payload, latest_cwd or session_cwd)
                    if reads:
                        pending_func_calls[cid] = (len(events) - 1, cname, reads)
            elif ptype == "function_call_output":
                cid = payload.get("call_id")
                if isinstance(cid, str) and cid in pending_func_calls:
                    _, cname, reads = pending_func_calls.pop(cid)
                    outcome = _classify_function_call_output(payload, tool_name=cname)
                    if outcome is True:
                        events.append(("read_ok", reads))
                    elif outcome is False:
                        events.append(("read_fail", [rp for rp, _ in reads]))
            elif ptype in TOOL_CALL_ITEM_TYPES:
                events.append(("tool_call", None))
        elif rec_type == "event_msg":
            etype = payload.get("type")
            if etype == "context_compacted":
                events.append(("legacy_compacted", []))
            elif etype == "thread_rolled_back":
                num_turns = _opt_int(payload.get("num_turns"), min_val=1)
                if num_turns is not None:
                    user_indices = [i for i, (k, _) in enumerate(events) if k == "real_user"]
                    if user_indices:
                        cut = user_indices[-num_turns] if len(user_indices) >= num_turns else user_indices[0]
                        del events[cut:]
                        pending_func_calls = {c: v for c, v in pending_func_calls.items() if v[0] < cut}
                        latest_cwd = next((d for k, d in reversed(events) if k == "turn_cwd"), initial_cwd or session_cwd)
            elif etype == "turn_aborted":
                events.append(("turn_aborted", None))
            elif etype in ("task_complete", "turn_complete"):
                events.append(("task_complete", None))
            elif etype == "agent_message":
                events.append(("assistant", payload.get("phase") != "commentary"))
            elif etype == "token_count":
                info = payload.get("info")
                ltu = info.get("last_token_usage") if isinstance(info, dict) else None
                total = _opt_int(ltu.get("total_tokens"), min_val=1) if isinstance(ltu, dict) else None
                if total is not None:
                    events.append(("token_count", (total, _opt_int(info.get("model_context_window"), min_val=1))))
            elif etype == "item_completed":
                item = payload.get("item")
                itype = item.get("type") if isinstance(item, dict) else None
                if not isinstance(item, dict) or itype == "ContextCompaction":
                    continue
                if itype == "CommandExecution":
                    reads, succeeded = extract_reads_from_command_execution(item, latest_cwd or session_cwd)
                    events.append(("item_completed_other", "CommandExecution"))
                    if reads and succeeded is True:
                        events.append(("read_ok", reads))
                    elif reads and succeeded is False:
                        events.append(("read_fail", [rp for rp, _ in reads]))
                elif itype == "AgentMessage":
                    events.append(("item_completed_other", "AgentMessage"))
                    events.append(("assistant", item.get("phase") != "commentary"))
                else:
                    events.append(("item_completed_other", itype))

    # Decide boundary type AFTER rollbacks so rolled-back primary compactions cannot pollute legacy ones.
    cp_kind = "compacted" if any(k == "compacted" for k, _ in events) else "legacy_compacted"
    world_state_roots: List[Path] = []
    world_state_files: List[Path] = []
    epochs: List[Tuple[List[RolloutEvent], List[ManualSkillRef]]] = []
    cur: List[RolloutEvent] = []
    for ev in events:
        if ev[0] == "world_state":
            world_state_roots.extend(ev[1][0])
            world_state_files.extend(ev[1][1])
        if ev[0] == cp_kind:
            epochs.append((cur, ev[1]))
            cur = []
        else:
            cur.append(ev)

    return {
        "has_compaction": bool(epochs),
        "epochs": epochs,
        "post_cp": cur,
        "effective_cwd": _first_valid_cwd(initial_cwd, latest_cwd, session_cwd),
        "world_state_roots": world_state_roots,
        "world_state_files": world_state_files,
        "prefix_truncated": reconstruct_state["prefix_truncated"],
    }


def has_substantive_post_compaction_progress(post_cp: Sequence[RolloutEvent]) -> bool:
    return any(k in ("real_user", "assistant", "tool_call", "item_completed_other") for k, _ in post_cp)


def extract_post_cp_watermark(post_cp: Sequence[RolloutEvent]) -> Optional[Tuple[int, Optional[int]]]:
    return next((d for k, d in reversed(post_cp) if k == "token_count" and isinstance(d, tuple) and len(d) == 2), None)


def extract_post_cp_visible_catalog(post_cp: Sequence[RolloutEvent]) -> Optional[Set[str]]:
    ws = next((d for k, d in reversed(post_cp) if k == "world_state" and isinstance(d, tuple) and len(d) == 2), None)
    if ws is None:
        return None
    visible: Set[str] = set()
    for p in ws[1]:
        rp = _safe_realpath(str(p))
        if rp is not None:
            visible.add(rp)
    return visible


# ---------------------------------------------------------------------------
# Skill Discovery & Unified YAML Parsing (SKILL.md + agents/openai.yaml)
# ---------------------------------------------------------------------------


def _iter_yaml_unquoted(text: str) -> Iterator[Tuple[int, str, int]]:
    """Yield (index, ch, nesting_depth) for characters outside YAML single/double quotes."""
    in_quote: Optional[str] = None
    depth, i, n = 0, 0, len(text)
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if (in_quote == '"' and ch == "\\") or (in_quote == "'" and ch == "'" and i + 1 < n and text[i + 1] == "'"):
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch in ("{", "["):
            yield i, ch, depth
            depth += 1
        elif ch in ("}", "]"):
            depth = max(0, depth - 1)
            yield i, ch, depth
        else:
            yield i, ch, depth
        i += 1


def _strip_yaml_inline_comment(text: str) -> str:
    for i, ch, _ in _iter_yaml_unquoted(text):
        if ch == "#" and (i == 0 or text[i - 1].isspace()):
            return text[:i].rstrip()
    return text.rstrip()


def _unquote_yaml_scalar(value: str) -> str:
    s = _strip_yaml_inline_comment(value).strip()
    if not s or s[0] not in ("'", '"'):
        return s
    q = s[0]
    close_idx = next((idx for idx, _, _ in _iter_yaml_unquoted(s)), len(s)) - 1
    if close_idx <= 0 or s[close_idx] != q:
        return s[1:]
    inner = s[1:close_idx]
    if q == "'":
        return inner.replace("''", "'")
    try:
        parsed = json.loads(s[: close_idx + 1])
        return parsed if isinstance(parsed, str) else inner
    except Exception:
        return inner


def _split_yaml_key_value(line: str) -> Optional[Tuple[str, str]]:
    """Split a YAML block line or flow entry into (unquoted_key, clean_value)."""
    for i, ch, depth in _iter_yaml_unquoted(line):
        if ch == ":" and depth == 0:
            raw_key = line[:i].strip()
            if not raw_key or (raw_key[0] not in ("'", '"') and i + 1 < len(line) and not line[i + 1].isspace()):
                continue
            key = _unquote_yaml_scalar(raw_key)
            return (key, _strip_yaml_inline_comment(line[i + 1 :]).strip()) if key else None
    return None


def _parse_yaml_flow_mapping_top_level(flow_text: str) -> Dict[str, str]:
    s = flow_text.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return {}
    inner = s[1:-1]
    cuts = [i for i, ch, depth in _iter_yaml_unquoted(inner) if ch == "," and depth == 0]
    result: Dict[str, str] = {}
    start = 0
    for end in cuts + [len(inner)]:
        kv = _split_yaml_key_value(inner[start:end].strip())
        if kv is not None:
            result[kv[0]] = kv[1]
        start = end + 1
    return result


def parse_skill_markdown(text: str) -> Dict[str, str]:
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or lines[0].rstrip(" \t") != "---":
        return {}
    end_idx = next((i for i in range(1, len(lines)) if lines[i].rstrip(" \t") in ("---", "...")), -1)
    if end_idx < 0:
        return {}

    fm_lines = lines[1:end_idx]
    fields: Dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        i += 1
        if not line.strip() or line[0].isspace() or line.startswith("#"):
            continue
        kv = _split_yaml_key_value(line)
        if kv is None or kv[0].lower() not in TARGET_FM_KEYS:
            continue
        key, rest = kv[0].lower(), kv[1]
        is_block = BLOCK_SCALAR_RE.match(rest) is not None
        parts: List[str] = [] if is_block else ([rest] if rest else [])
        while i < len(fm_lines):
            nxt = fm_lines[i]
            if not nxt.strip():
                i += 1
                continue
            if nxt[0].isspace() and (is_block or not nxt.lstrip().startswith("#")):
                parts.append(nxt.strip())
                i += 1
            else:
                break
        fields[key] = " ".join(parts) if is_block else _unquote_yaml_scalar(" ".join(parts))
    return fields


def parse_openai_yaml_allow_implicit(text: str) -> Optional[bool]:
    """Zero-dependency parser for `policy.allow_implicit_invocation` in agents/openai.yaml."""
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")

    def parse_bool(raw_val: str) -> Optional[bool]:
        v = raw_val.strip().lower()
        return False if v == "false" else (True if v == "true" else None)

    i, n = 0, len(lines)
    while i < n:
        raw = lines[i]
        stripped = _strip_yaml_inline_comment(raw).strip()
        if not stripped or stripped in ("---", "...") or len(raw) > len(raw.lstrip(" \t")):
            i += 1
            continue
        kv = _split_yaml_key_value(stripped)
        if kv is None or kv[0] != "policy":
            i += 1
            continue
        rest = kv[1]
        if rest.startswith("{"):
            flow_buf = [rest]
            while not _strip_yaml_inline_comment(" ".join(flow_buf)).rstrip().endswith("}") and i + 1 < n:
                i += 1
                flow_buf.append(_strip_yaml_inline_comment(lines[i]).strip())
            mapping = _parse_yaml_flow_mapping_top_level(" ".join(flow_buf))
            return parse_bool(mapping["allow_implicit_invocation"]) if "allow_implicit_invocation" in mapping else None
        if rest:
            return None

        i += 1
        child_indent: Optional[int] = None
        while i < n:
            sub_raw = lines[i]
            sub_clean = _strip_yaml_inline_comment(sub_raw).strip()
            if not sub_clean:
                i += 1
                continue
            expanded = sub_raw.replace("\t", "  ")
            sub_indent = len(expanded) - len(expanded.lstrip(" "))
            if sub_indent == 0:
                break
            child_indent = sub_indent if child_indent is None else child_indent
            if sub_indent == child_indent:
                sub_kv = _split_yaml_key_value(sub_clean)
                if sub_kv is not None and sub_kv[0] == "allow_implicit_invocation":
                    return parse_bool(sub_kv[1])
            i += 1
        return None
    return None


def is_skill_manual_only(skill_md_path: Path) -> bool:
    openai_yaml = skill_md_path.parent / "agents" / "openai.yaml"
    if "\x00" in str(openai_yaml):
        return False
    try:
        return openai_yaml.is_file() and parse_openai_yaml_allow_implicit(
            openai_yaml.read_bytes().decode("utf-8", errors="replace")
        ) is False
    except (OSError, UnicodeError, ValueError):
        return False


def _workspace_ancestor_chain(start_dir: Path) -> List[Path]:
    raw = str(start_dir)
    if not raw or "\x00" in raw:
        return []
    try:
        current = Path(os.path.abspath(raw))
        if not current.is_dir():
            return []
    except (OSError, UnicodeError, ValueError):
        return []
    chain: List[Path] = []
    while True:
        chain.append(current)
        try:
            if (current / ".git").exists():
                return chain
        except (OSError, UnicodeError, ValueError):
            return chain
        if current.parent == current:
            return [chain[0]]
        current = current.parent


def _scan_skills_tree(
    root: Path,
    *,
    exclude_names: Set[str] = frozenset(),
    max_depth: int = SKILL_SCAN_MAX_DEPTH,
) -> List[Path]:
    results: List[Path] = []
    if "\x00" in str(root):
        return results
    try:
        if not root.is_dir():
            return results
    except (OSError, UnicodeError, ValueError):
        return results
    seen_dirs: Set[str] = set()

    def _walk(cur: Path, depth: int) -> None:
        if depth > max_depth:
            return
        dir_rp = _safe_realpath(str(cur))
        if dir_rp is None or dir_rp in seen_dirs:
            return
        seen_dirs.add(dir_rp)

        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except (OSError, UnicodeError, ValueError):
            return
        for entry in entries:
            if entry.name == "SKILL.md":
                try:
                    if entry.is_file(follow_symlinks=True):
                        results.append(Path(entry.path))
                except (OSError, UnicodeError, ValueError):
                    pass
                continue
            if depth == max_depth or entry.name in SKIP_SCAN_DIRS or (depth == 0 and entry.name in exclude_names):
                continue
            try:
                if entry.is_dir(follow_symlinks=True):
                    _walk(Path(entry.path), depth + 1)
            except (OSError, UnicodeError, ValueError):
                continue

    _walk(root, 0)
    return results


def discover_skill_files(
    effective_cwd: Optional[str],
    codex_home: Path,
    world_state_roots: Sequence[Path],
    world_state_files: Sequence[Path],
) -> List[Tuple[Path, bool]]:
    ordered: List[Tuple[Path, bool]] = []
    seen_real: Set[str] = set()
    seen_roots: Set[Tuple[str, Tuple[str, ...]]] = set()

    def add_paths(paths: Sequence[Path], *, is_system: bool = False) -> None:
        for p in paths:
            s = str(p)
            if "\x00" in s or os.path.basename(s) != "SKILL.md":
                continue
            try:
                if not p.is_file():
                    continue
                rp = os.path.realpath(s)
            except (OSError, UnicodeError, ValueError):
                continue
            if rp not in seen_real:
                seen_real.add(rp)
                ordered.append((p, is_system))

    def scan_root(root: Path, *, exclude_names: Set[str] = frozenset(), is_system: bool = False) -> None:
        s = str(root)
        if "\x00" in s:
            return
        try:
            if not root.is_dir():
                return
            root_rp = os.path.realpath(s)
        except (OSError, UnicodeError, ValueError):
            return
        key = (root_rp, tuple(sorted(exclude_names)))
        if key in seen_roots or (exclude_names and (root_rp, ()) in seen_roots):
            return
        seen_roots.add(key)
        add_paths(_scan_skills_tree(root, exclude_names=exclude_names), is_system=is_system)

    if effective_cwd and "\x00" not in effective_cwd:
        for ancestor in _workspace_ancestor_chain(Path(effective_cwd)):
            scan_root(ancestor / ".codex" / "skills")
            scan_root(ancestor / ".agents" / "skills")

    user_skills_root = codex_home / "skills"
    scan_root(user_skills_root, exclude_names={".system"})
    scan_root(Path.home() / ".agents" / "skills")
    scan_root(user_skills_root / ".system", is_system=True)
    try:
        s_usr = str(user_skills_root)
        if "\x00" not in s_usr and user_skills_root.is_dir():
            seen_roots.add((os.path.realpath(s_usr), ()))
    except (OSError, UnicodeError, ValueError):
        pass
    scan_root(Path("/etc/codex/skills"))

    add_paths(world_state_files)
    for rdir in world_state_roots:
        scan_root(rdir)
    return ordered


def _load_single_skill_info(path: Path, *, is_system: bool = False) -> Optional[Dict[str, Any]]:
    s = str(path)
    if "\x00" in s:
        return None
    try:
        raw_bytes = path.read_bytes()
        rp = os.path.realpath(s)
    except (OSError, UnicodeError, ValueError):
        return None
    fields = parse_skill_markdown(raw_bytes.decode("utf-8", errors="replace"))
    name = fields.get("name", "").strip() or path.parent.name
    if not name:
        return None
    return {
        "realpath": rp,
        "name": name,
        "path": str(path),
        "description": fields.get("description", ""),
        "manual_only": "yes" if is_skill_manual_only(path) else "no",
        "size_bytes": len(raw_bytes),
        "is_system": is_system,
    }


def load_skill_index(
    skill_files: Sequence[Tuple[Path, bool]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    by_realpath: Dict[str, Dict[str, Any]] = {}
    by_name: Dict[str, List[Dict[str, Any]]] = {}
    for path, is_system in skill_files:
        info = _load_single_skill_info(path, is_system=is_system)
        if info is not None and info["realpath"] not in by_realpath:
            by_realpath[info["realpath"]] = info
            by_name.setdefault(info["name"], []).append(info)
    return by_realpath, by_name


# ---------------------------------------------------------------------------
# Multi-Round Compaction State Machine (§4.3)
# ---------------------------------------------------------------------------


def _resolve_manual_ref_info(
    ref: ManualSkillRef,
    by_realpath: Dict[str, Dict[str, Any]],
    by_name: Dict[str, List[Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    _, rp, raw_path, has_passthrough = ref
    info = by_realpath.get(rp)
    if info is not None or not has_passthrough:
        return info
    if "\x00" in raw_path:
        return None
    p = Path(raw_path)
    try:
        is_skill = os.path.basename(str(p)) == "SKILL.md" and p.is_file()
    except (OSError, UnicodeError, ValueError):
        is_skill = False
    if is_skill:
        loaded = _load_single_skill_info(p, is_system=False)
        if loaded is not None:
            by_realpath[loaded["realpath"]] = loaded
            by_name.setdefault(loaded["name"], []).append(loaded)
            return loaded
    return None


def _is_model_activity_event(kind: str, data: Any) -> bool:
    return kind in ("assistant", "tool_call", "read_ok", "read_fail") or (
        kind == "item_completed_other" and data != "UserMessage"
    )


def replay_active_skills(
    epochs: Sequence[Tuple[List[RolloutEvent], List[ManualSkillRef]]],
    post_cp: Sequence[RolloutEvent],
    by_realpath: Dict[str, Dict[str, Any]],
    by_name: Dict[str, List[Dict[str, Any]]],
    visible_catalog_rps: Optional[Set[str]],
    *,
    prefix_truncated: bool = False,
) -> List[Dict[str, Any]]:
    active: Dict[str, Tuple[str, int]] = {}  # realpath -> (origin, last_active_seq)
    seq = 0

    def next_seq() -> int:
        nonlocal seq
        seq += 1
        return seq

    def touch(rp: str, origin: str, act_seq: int) -> None:
        if rp not in by_realpath:
            return
        if rp in active:
            old_origin, old_seq = active[rp]
            active[rp] = ("manual" if (old_origin == "manual" or origin == "manual") else "auto", max(old_seq, act_seq))
        else:
            active[rp] = (origin, act_seq)

    def ensure_pending(rp: str, offered_origin: str) -> None:
        if rp not in by_realpath:
            return
        if rp in active:
            if offered_origin == "manual" and active[rp][0] != "manual":
                active[rp] = ("manual", active[rp][1])
        else:
            active[rp] = (offered_origin, 0)

    def apply_normal(ev: RolloutEvent) -> None:
        kind, data = ev
        if kind == "manual_skill":
            for ref in data:
                info = _resolve_manual_ref_info(ref, by_realpath, by_name)
                if info is not None:
                    touch(info["realpath"], "manual", next_seq())
        elif kind == "read_ok":
            for rp, _ in data:
                touch(rp, "auto", next_seq())

    last_survived_rps: Set[str] = set()
    for epoch_idx, (events, survived_refs) in enumerate(epochs):
        check_markers = epoch_idx > 0 or prefix_truncated
        marker_hits = [(i, d) for i, (k, d) in enumerate(events) if k == "marker"] if check_markers else []
        if not marker_hits:
            for ev in events:
                apply_normal(ev)
        else:
            last_marker_pos, last_marker_offered = marker_hits[-1]
            for ev in events[:last_marker_pos]:
                apply_normal(ev)

            # Single-pass decision window: ends immediately on `turn_aborted`, or on `real_user` after model activity.
            tail = events[last_marker_pos + 1 :]
            seen_model = has_aborted = closed_by_next_user = has_task_complete = has_final_assistant = False
            complete_read_seq: Dict[str, int] = {}
            window_reads: List[Tuple[str, bool, int]] = []
            window_failed_reads: Set[str] = set()
            window_manual_seq: Dict[str, int] = {}
            window_end = len(tail)

            for rel_idx, (kind, data) in enumerate(tail):
                if kind == "turn_aborted":
                    has_aborted, window_end = True, rel_idx + 1
                    break
                if kind == "real_user" and seen_model:
                    closed_by_next_user, window_end = True, rel_idx
                    break
                if _is_model_activity_event(kind, data):
                    seen_model = True
                if kind == "task_complete" and seen_model:
                    has_task_complete = True
                elif kind == "assistant" and data is True:
                    has_final_assistant = True
                elif kind in ("tool_call", "item_completed_other") and data not in ("AgentMessage", "UserMessage"):
                    has_final_assistant = False
                elif kind == "read_ok":
                    for rp, is_complete in data:
                        s = next_seq()
                        window_reads.append((rp, is_complete, s))
                        if is_complete:
                            complete_read_seq[rp] = s
                elif kind == "read_fail":
                    window_failed_reads.update(data)
                elif kind == "manual_skill":
                    for ref in data:
                        info = _resolve_manual_ref_info(ref, by_realpath, by_name)
                        if info is not None:
                            window_manual_seq[info["realpath"]] = next_seq()

            window_completed = seen_model and (not has_aborted) and (
                has_task_complete or closed_by_next_user or has_final_assistant
            )
            offered_rps: Set[str] = set()
            for item in last_marker_offered:
                rp = normalize_realpath(item["path"])
                if rp is None:
                    continue
                offered_rps.add(rp)
                if rp in complete_read_seq:
                    touch(rp, item["origin"], complete_read_seq[rp])
                elif rp in window_manual_seq:
                    touch(rp, "manual", window_manual_seq[rp])
                elif (not window_completed) or (rp in window_failed_reads):
                    ensure_pending(rp, item["origin"])
                else:
                    active.pop(rp, None)

            for rp, m_seq in window_manual_seq.items():
                touch(rp, "manual", m_seq)
            for rp, _, r_seq in window_reads:
                if rp not in offered_rps:
                    touch(rp, "auto", r_seq)
            for ev in tail[window_end:]:
                apply_normal(ev)

        survived_rps: Set[str] = set()
        for ref in survived_refs:
            info = _resolve_manual_ref_info(ref, by_realpath, by_name)
            if info is not None:
                rp = info["realpath"]
                survived_rps.add(rp)
                if rp not in active:
                    touch(rp, "manual", next_seq())
        last_survived_rps = survived_rps

    post_cp_skip_rps: Set[str] = set(last_survived_rps)
    for kind, data in post_cp:
        if kind == "manual_skill":
            for ref in data:
                info = _resolve_manual_ref_info(ref, by_realpath, by_name)
                if info is not None:
                    post_cp_skip_rps.add(info["realpath"])
        elif kind == "read_ok":
            post_cp_skip_rps.update(rp for rp, is_complete in data if is_complete)

    resolved: List[Dict[str, Any]] = []
    for rp, (origin, last_seq) in active.items():
        info = by_realpath.get(rp)
        if rp in post_cp_skip_rps or info is None:
            continue
        resolved.append({
            **info,
            "origin": origin,
            "is_ambiguous": len(by_name.get(info["name"], [])) > 1,
            "in_visible_catalog": visible_catalog_rps is not None and rp in visible_catalog_rps,
            "last_active_seq": last_seq,
        })
    return resolved


# ---------------------------------------------------------------------------
# Recovery Message Rendering & Hard Token Budget (§2.3, §6)
# ---------------------------------------------------------------------------


def _escape_json_single_line(json_text: str) -> str:
    return _EXTRA_JSON_ESCAPE_RE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", json_text)


def _sanitize_single_line_text(text: str) -> str:
    return " ".join(_CONTROL_OR_LINEBREAK_RE.sub(" ", text).split())


def _format_display_path(path_str: str) -> str:
    if _CONTROL_OR_LINEBREAK_RE.search(path_str) is None:
        return path_str
    return _escape_json_single_line(json.dumps(path_str, ensure_ascii=False))


def format_description(desc: str, max_chars: int = MAX_DESCRIPTION_CHARS) -> str:
    collapsed = _sanitize_single_line_text(desc)
    return collapsed if len(collapsed) <= max_chars else collapsed[: max_chars - 3].rstrip() + "..."


def format_context_line(watermark: Optional[Tuple[int, Optional[int]]]) -> Optional[str]:
    if watermark is None:
        return None
    total_tokens, window = watermark
    used = f"~{format_token_count(total_tokens)}"
    if window is not None:
        return f"Context after compaction: {used} / {format_token_count(window)} tokens (context window)"
    return f"Context after compaction: {used} tokens"


def _candidate_priority_key(item: Dict[str, Any]) -> Tuple[int, int]:
    is_manual, is_mo = item["origin"] == "manual", item["manual_only"] == "yes"
    tier = (0 if is_mo else 1) if is_manual else (2 if is_mo else 3)
    return (tier, -int(item.get("last_active_seq", 0)))


def _render_recovery_message(
    items: Sequence[Dict[str, Any]],
    watermark: Optional[Tuple[int, Optional[int]]],
    *,
    include_description: bool,
    compact_rules: bool,
) -> str:
    marker_json = _escape_json_single_line(
        json.dumps(
            {"offered": [{"name": it["name"], "path": it["path"], "origin": it["origin"]} for it in items]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )
    lines: List[str] = [f"{MARKER_PREFIX}{marker_json}{MARKER_SUFFIX}", RECOVERY_TITLE]
    ctx_line = format_context_line(watermark)
    if ctx_line is not None:
        lines.append(ctx_line)
    lines.append(RECOVERY_RULES_COMPACT if compact_rules else RECOVERY_RULES_FULL)

    for it in items:
        display_name = _sanitize_single_line_text(it["name"]) or _escape_json_single_line(
            json.dumps(it["name"], ensure_ascii=False)
        )
        parts = [
            f"- `{display_name}`",
            f"origin: {it['origin']}",
            f"manual-only: {it['manual_only']}",
            f"size: ~{it['size_bytes'] / 1024.0:.1f} KiB / ~{max(1, round(it['size_bytes'] / 3))} tokens",
        ]
        omit_redundant = it["manual_only"] == "no" and not it["is_system"] and not it["is_ambiguous"] and it["in_visible_catalog"]
        if not omit_redundant:
            parts.append(f"path: `{_format_display_path(it['path'])}`")
        if include_description and (it["manual_only"] == "yes" or it["is_system"] or not it["in_visible_catalog"]):
            desc_short = format_description(it["description"])
            if desc_short:
                parts.append(desc_short)
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def build_budgeted_recovery_message(
    resolved_items: Sequence[Dict[str, Any]],
    watermark: Optional[Tuple[int, Optional[int]]] = None,
    *,
    max_tokens: int = MAX_OUTPUT_TOKENS,
) -> Optional[str]:
    if not resolved_items:
        return None
    for include_desc, compact_rules in ((True, False), (False, False), (False, True)):
        msg = _render_recovery_message(
            resolved_items, watermark, include_description=include_desc, compact_rules=compact_rules
        )
        if codex_token_estimate(msg) <= max_tokens:
            return msg

    prioritized = sorted(resolved_items, key=_candidate_priority_key)
    lo, hi, best_msg = 1, len(prioritized), None
    while lo <= hi:
        mid = (lo + hi) // 2
        cand_msg = _render_recovery_message(
            prioritized[:mid], watermark, include_description=False, compact_rules=True
        )
        if codex_token_estimate(cand_msg) <= max_tokens:
            best_msg, lo = cand_msg, mid + 1
        else:
            hi = mid - 1
    return best_msg


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------


def run(raw_stdin: Union[bytes, str]) -> Dict[str, Any]:
    try:
        raw_text = raw_stdin.decode("utf-8", errors="replace") if isinstance(raw_stdin, bytes) else raw_stdin
        if not raw_text.strip():
            return {}
        payload = json.loads(raw_text)
        if not isinstance(payload, dict) or payload.get("hook_event_name") != "SessionStart":
            return {}
        source = payload.get("source")
        if source not in ("compact", "resume"):
            return {}
        decoded_transcript = _safe_decode_path(payload.get("transcript_path"))
        if decoded_transcript is None:
            return {}
        transcript_path = Path(decoded_transcript)
        if transcript_path.name.lower().endswith(".zst"):
            return {}
        try:
            if not transcript_path.is_file():
                return {}
        except (OSError, UnicodeError, ValueError):
            return {}
        if is_blocked_session_source(_read_first_session_meta(transcript_path)):
            return {}

        initial_cwd = _resolve_cwd_override(payload.get("cwd"), None)
        codex_home = get_codex_home()
        scan = scan_rollout_events(transcript_path, codex_home, initial_cwd)
        post_cp = scan["post_cp"]
        if not scan["has_compaction"] or not scan["epochs"] or any(k == "marker" for k, _ in post_cp):
            return {}
        if source == "resume" and has_substantive_post_compaction_progress(post_cp):
            return {}

        skill_files = discover_skill_files(
            scan["effective_cwd"], codex_home, scan["world_state_roots"], scan["world_state_files"]
        )
        by_realpath, by_name = load_skill_index(skill_files)
        resolved = replay_active_skills(
            scan["epochs"],
            post_cp,
            by_realpath,
            by_name,
            extract_post_cp_visible_catalog(post_cp),
            prefix_truncated=scan["prefix_truncated"],
        )
        message = build_budgeted_recovery_message(resolved, watermark=extract_post_cp_watermark(post_cp))
        if not message:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": message,
            }
        }
    except Exception:
        return {}


if __name__ == "__main__":
    try:
        emit(run(sys.stdin.buffer.read()))
    except Exception:
        try:
            emit({})
        except Exception:
            pass
