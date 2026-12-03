#!/usr/bin/env python3
"""PreInvocation + PreToolUse hook for Antigravity CLI (agy) to recover active skills after compaction."""

from __future__ import annotations

import json
import mmap
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union


MARKER_PREFIX = "<!-- agy-skill-recovery:v1 "
MARKER_SUFFIX = " -->"
MARKER_NEEDLE = b"agy-skill-recovery:v1"
SDK_HOOK_PREFIX_RE = re.compile(
    r"^The following is a <SYSTEM_MESSAGE> not actually sent by the user\. "
    r"It is provided by the system as important information to pay attention to\.\r?\n\r?\n"
    r"<SYSTEM_MESSAGE>\r?\n"
    r"The following system message was injected by a PreInvocation hook:\r?\n"
)

CHECKPOINT_NEEDLES = (b'"type":"CHECKPOINT"', b'"type": "CHECKPOINT"')
PLANNER_RESPONSE_NEEDLES = (b'"type":"PLANNER_RESPONSE"', b'"type": "PLANNER_RESPONSE"')
SKILL_PRESCREEN_NEEDLES = (b"[Slash Command]", b"<SKILL>", b'SKILL.md"', b'SKILL.md\\"')
LINE_START_STEP_INDEX_RE = re.compile(rb'^\s*\{\s*"step_index"\s*:\s*(-?\d+)\b')

PRETOOL_DENY_REASON = (
    "Context compaction just occurred and previously active skill instructions have not been recovered yet. "
    "Stop this tool batch so skill recovery can run on the next step before you re-evaluate what actions are permitted."
)

MAX_DESCRIPTION_CHARS = 120
MAX_MESSAGE_UTF16_UNITS = 8_500
CUSTOMIZATION_DIRS = (".agents", ".agent", "_agents", "_agent")
TARGET_FM_KEYS = frozenset(("name", "description", "disable-model-invocation"))
CONTROL_AND_LINE_SEP_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
EXTRA_JSON_ESCAPE_RE = re.compile(r"[\x7f-\x9f\u2028\u2029]")

USER_META_BOUNDARY_RE = re.compile(r"\r?\n</USER_REQUEST>\r?\n<ADDITIONAL_METADATA>(?:\r?\n|$)")
SLASH_SKILL_RE = re.compile(
    r"(?:^|\r?\n)/[^\s]+ is a \[Slash Command\]:\r?\n"
    r"<SKILL>The user has explicitly invoked the \(([^)]+)\) skill\. "
    r"You must strictly follow the instructions in this skill to process their request\. "
    r"Here are its contents:\r?\n(.*?)</SKILL>",
    re.DOTALL,
)
FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*(?:\s+#.*)?$")

RECOVERY_TITLE = "[Post-Compaction Skill Recovery]"
RECOVERY_RULES = (
    "Context compaction removed the full body of previously loaded skills. "
    "Review the candidates below and decide autonomously which ones to keep or drop:\n\n"
    "1. Judge each skill against the overall ongoing task in the compaction summary "
    "(not only the latest user message), weighing its value against the current context "
    "footprint and each skill's token size below.\n"
    "2. Evaluate `manual-only: yes` (`disable-model-invocation: true`) skills with extra care"
    "—especially those with `origin: manual`: they are absent from `<skills>`, so once dropped "
    "they cannot be auto-recovered from `<skills>` unless the user manually invokes them again. "
    "Keep them if their workflow or constraints still govern the ongoing task; drop them if "
    "that task or mode is clearly finished or unrelated. Skills with `manual-only: no` remain "
    "listed in `<skills>` and can be safely dropped now and reloaded later if needed.\n"
    "3. Check `origin: auto` critically (even when marked `manual-only: yes`): it only means "
    "`SKILL.md` was opened with `read_file` earlier, which may have been merely for inspecting, "
    "reviewing, or editing the file rather than following it as an active workflow rule—drop it "
    "directly if it is not governing the ongoing task.\n"
    "4. Decide solely from the compaction summary, the metadata below, and `<skills>`—do NOT "
    "call `read_file` on a `SKILL.md` just to peek or check whether you need it (reading it "
    "counts as keeping it).\n"
    "5. Strict first-batch order: if you decide to keep ANY skill(s), your FIRST tool call batch "
    "MUST ONLY invoke `read_file` on the chosen `SKILL.md` path(s) (parallel `read_file` calls "
    "are allowed; use the exact `path` shown on the candidate line when present, or the path "
    "listed in `<skills>` otherwise). Do NOT mix edit, write, command, or delegation tools, and "
    "do NOT emit a final answer in that batch; read the full skill instructions first (and any "
    "remaining segments or referenced companion docs in follow-up calls as needed), then continue.\n"
    "6. If you decide to drop all listed skills, skip reloading and proceed directly with the "
    "ongoing task.\n"
    "7. Briefly report your decision to the user in one concise line (in the conversation's "
    "language) stating which skills were kept/reloaded and which were dropped—skip this note "
    "only if the reply must follow a strict machine-readable format (e.g., raw JSON).\n\n"
    "Candidate skills active before compaction:"
)
RECOVERY_RULES_COMPACT = (
    "Context compaction removed loaded skill bodies. Decide autonomously which candidates to keep or drop "
    "against the ongoing task and context budget: evaluate `manual-only: yes` carefully (absent from `<skills>`), "
    "check `origin: auto` critically (may only be inspected/edited), and do NOT `read_file` just to peek. "
    "If keeping any, your FIRST tool call batch MUST ONLY `read_file` the chosen `SKILL.md` path(s) "
    "(use shown `path` or `<skills>`); otherwise proceed directly. Report kept/dropped skills in one concise "
    "line in the conversation's language (skip only for strict machine-readable output).\n\n"
    "Candidate skills active before compaction:"
)

BufferLike = Union[bytes, mmap.mmap]
StackEntry = Tuple[Optional[int], str, Any, int]
TranscriptEvent = Tuple[str, Any, int]


def emit(response: Dict[str, Any]) -> None:
    text = json.dumps(response, ensure_ascii=True) + "\n"
    sys.stdout.write(text)
    sys.stdout.flush()


def _nonneg_int(val: Any) -> int:
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else 0


def estimate_tokens(text: Any) -> int:
    if not isinstance(text, str) or not text:
        return 0
    return max(1, round(len(text.encode("utf-8", errors="replace")) / 3))


def format_token_count(tokens: int) -> str:
    if tokens >= 1000:
        return f"{tokens / 1000.0:.1f}k"
    return str(tokens)


def parse_auto_compact_override() -> Optional[int]:
    raw = os.environ.get("AGY_CLI_AUTO_COMPACT_OVERRIDE")
    if not raw:
        return None
    s = raw.strip()
    if not s or not s.isascii() or not s.isdigit():
        return None
    val = int(s)
    return val if val > 0 else None


def is_valid_checkpoint(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and obj.get("type") == "CHECKPOINT"
        and obj.get("source") == "SYSTEM"
        and obj.get("status", "DONE") == "DONE"
    )


def parse_recovery_marker(obj: Any) -> Optional[Dict[str, Any]]:
    if (
        not isinstance(obj, dict)
        or obj.get("type") != "SYSTEM_MESSAGE"
        or obj.get("source") != "SYSTEM_SDK"
    ):
        return None
    content = obj.get("content")
    if not isinstance(content, str):
        return None
    prefix_match = SDK_HOOK_PREFIX_RE.match(content)
    if prefix_match is None:
        return None
    first_line = content[prefix_match.end() :].split("\n", 1)[0].rstrip("\r")
    if not (first_line.startswith(MARKER_PREFIX) and first_line.endswith(MARKER_SUFFIX)):
        return None
    try:
        data = json.loads(first_line[len(MARKER_PREFIX) : -len(MARKER_SUFFIX)].strip())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    offered = data.get("offered")
    if not isinstance(offered, list) or not offered:
        return None

    valid_offered: List[Dict[str, str]] = []
    for item in offered:
        if not isinstance(item, dict):
            return None
        name = item.get("name")
        path = item.get("path")
        origin = item.get("origin")
        if not isinstance(name, str) or not name.strip():
            return None
        if not isinstance(path, str) or not path.strip() or "\x00" in path or not os.path.isabs(path):
            return None
        if origin not in ("manual", "auto"):
            return None
        valid_offered.append({"name": name, "path": path, "origin": origin})
    return {"offered": valid_offered}


def _extract_cli_additional_metadata(content: str) -> Optional[str]:
    s = content.rstrip()
    while s.endswith("</USER_SETTINGS_CHANGE>"):
        start = s.rfind("<USER_SETTINGS_CHANGE>")
        if start < 0 or not (s[:start].endswith("\n") or s[:start].endswith("\r\n")):
            break
        s = s[:start].rstrip()
    if not (s.startswith("<USER_REQUEST>\n") or s.startswith("<USER_REQUEST>\r\n")):
        return None
    if not s.endswith("</ADDITIONAL_METADATA>"):
        return None
    skill_spans = (
        [m.span() for m in SLASH_SKILL_RE.finditer(s)]
        if "[Slash Command]" in s and "<SKILL>" in s
        else []
    )
    matches = [
        m
        for m in USER_META_BOUNDARY_RE.finditer(s)
        if not any(start <= m.start() and m.end() <= end for start, end in skill_spans)
    ]
    if not matches:
        return None
    meta_block = s[matches[-1].end() : -len("</ADDITIONAL_METADATA>")]
    outer = SLASH_SKILL_RE.sub("", meta_block)
    if any(
        line.rstrip("\r") in ("<ADDITIONAL_METADATA>", "</ADDITIONAL_METADATA>")
        for line in outer.splitlines()
    ):
        return None
    return meta_block


def extract_slash_skills(obj: Any) -> List[Tuple[str, str]]:
    if (
        not isinstance(obj, dict)
        or obj.get("type") != "USER_INPUT"
        or obj.get("source") != "USER_EXPLICIT"
    ):
        return []
    content = obj.get("content")
    if not isinstance(content, str) or "<ADDITIONAL_METADATA>" not in content:
        return []
    meta_block = _extract_cli_additional_metadata(content)
    if not meta_block or "[Slash Command]" not in meta_block or "<SKILL>" not in meta_block:
        return []
    return [
        (m.group(1).strip(), m.group(2))
        for m in SLASH_SKILL_RE.finditer(meta_block)
        if m.group(1).strip()
    ]


def normalize_realpath(path_str: str, base_cwd: Optional[str] = None) -> Optional[str]:
    if not isinstance(path_str, str) or not path_str or "\x00" in path_str:
        return None
    try:
        expanded = os.path.expanduser(path_str)
        if "\x00" in expanded:
            return None
        if not os.path.isabs(expanded) and base_cwd is not None:
            if not isinstance(base_cwd, str) or "\x00" in base_cwd:
                return None
            if base_cwd:
                expanded = os.path.join(base_cwd, expanded)
        if "\x00" in expanded:
            return None
        rp = os.path.realpath(expanded)
        if "\x00" in rp:
            return None
        return rp
    except (OSError, UnicodeError, ValueError):
        return None


def _extract_single_read_file_path(tc: Any, base_cwd: Optional[str] = None) -> Optional[str]:
    if not isinstance(tc, dict) or tc.get("name") != "read_file":
        return None
    args = tc.get("args")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return None
    if not isinstance(args, dict):
        return None
    raw_path = args.get("Path") or args.get("path")
    if not isinstance(raw_path, str):
        return None
    s = raw_path.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            s = decoded.strip() if isinstance(decoded, str) else s[1:-1].strip()
        except Exception:
            s = s[1:-1].strip()
    elif len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        s = s[1:-1].strip()
    return normalize_realpath(s, base_cwd=base_cwd) if s else None


def extract_planner_info(obj: Dict[str, Any], base_cwd: Optional[str] = None) -> Dict[str, Any]:
    tool_calls = obj.get("tool_calls")
    read_slots: List[Optional[str]] = []
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            read_slots.append(_extract_single_read_file_path(tc, base_cwd=base_cwd))
    return {
        "read_slots": read_slots,
        "completed_reads": [],
        "input_tokens": _nonneg_int(obj.get("input_tokens")),
        "cache_read_tokens": _nonneg_int(obj.get("cache_read_tokens")),
        "output_tokens": _nonneg_int(obj.get("output_tokens")),
    }


def resolve_transcript_file(payload: Dict[str, Any]) -> Optional[Path]:
    raw = payload.get("transcriptPath")
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    try:
        expanded = os.path.expanduser(raw.strip())
        if "\x00" in expanded:
            return None
        path = Path(expanded)
        candidates = (
            [path.with_name("transcript_full.jsonl"), path]
            if path.name == "transcript.jsonl"
            else [path]
        )
    except (OSError, UnicodeError, ValueError):
        return None
    for cand in candidates:
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except (OSError, UnicodeError, ValueError):
            continue
    return None


def should_skip_compact_invocation(payload: Dict[str, Any]) -> bool:
    last_input = payload.get("lastUserInput")
    if not isinstance(last_input, str):
        return False
    tokens = last_input.strip().split()
    if not tokens or tokens[0] != "/compact":
        return False
    inv_num = payload.get("invocationNum", 0)
    # In protojson, integer 0 may be omitted or sent as 0; only skip the initial
    # pre-compaction invocation so invocationNum >= 1 in the same turn can recover.
    return inv_num is None or (
        isinstance(inv_num, int) and not isinstance(inv_num, bool) and inv_num == 0
    )


def _line_bounds(buf: BufferLike, pos: int) -> Tuple[int, int]:
    prev_nl = buf.rfind(b"\n", 0, pos)
    next_nl = buf.find(b"\n", pos)
    return (0 if prev_nl < 0 else prev_nl + 1), (len(buf) if next_nl < 0 else next_nl + 1)


def _decode_json_line(raw_line: bytes) -> Any:
    try:
        return json.loads(raw_line.decode("utf-8", errors="replace"))
    except Exception:
        return None


def _extract_step_index(obj: Any) -> Optional[int]:
    if not isinstance(obj, dict):
        return None
    val = obj.get("step_index")
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    return None


def _extract_line_step_index(buf: BufferLike, ls: int, le: int) -> Optional[int]:
    match = LINE_START_STEP_INDEX_RE.match(buf[ls : min(le, ls + 64)])
    if match is not None:
        try:
            val = int(match.group(1))
            return val if val >= 0 else None
        except ValueError:
            return None
    if buf.find(b'"step_index"', ls, le) < 0:
        return None
    return _extract_step_index(_decode_json_line(buf[ls:le]))


def _tail_has_step_rewind(buf: BufferLike, start_pos: int) -> bool:
    prev_step: Optional[int] = None
    pos = start_pos
    n = len(buf)
    while pos < n:
        next_nl = buf.find(b"\n", pos)
        le = n if next_nl < 0 else next_nl + 1
        step_idx = _extract_line_step_index(buf, pos, le)
        if step_idx is not None:
            if prev_step is not None and step_idx <= prev_step:
                return True
            prev_step = step_idx
        pos = le
    return False


def _count_tail_planner_responses(buf: BufferLike, start_pos: int, limit: int = 2) -> int:
    count = 0
    cursor = start_pos
    n = len(buf)
    while cursor < n and count < limit:
        valid_hits = [pos for needle in PLANNER_RESPONSE_NEEDLES for pos in (buf.find(needle, cursor),) if pos >= 0]
        if not valid_hits:
            break
        pos = min(valid_hits)
        ls, le = _line_bounds(buf, pos)
        obj = _decode_json_line(buf[ls:le])
        if isinstance(obj, dict) and obj.get("type") == "PLANNER_RESPONSE":
            count += 1
        cursor = le
    return count


def fast_path_should_scan(transcript_path: Path, *, is_pre_tool_use: bool) -> bool:
    with open(transcript_path, "rb") as fh:
        mm: Optional[mmap.mmap] = None
        try:
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            buf: BufferLike = mm
        except (OSError, ValueError):
            fh.seek(0)
            buf = fh.read()
        try:
            if not buf:
                return False
            # 1. Reverse-find last valid CHECKPOINT
            cp_bounds: Optional[Tuple[int, int]] = None
            search_end = len(buf)
            while search_end > 0:
                pos = max(buf.rfind(n, 0, search_end) for n in CHECKPOINT_NEEDLES)
                if pos < 0:
                    break
                ls, le = _line_bounds(buf, pos)
                if is_valid_checkpoint(_decode_json_line(buf[ls:le])):
                    cp_bounds = (ls, le)
                    break
                if ls == 0:
                    break
                search_end = ls
            if cp_bounds is None:
                return False

            last_cp_start, last_cp_end = cp_bounds
            # 2. Only trust tail shortcuts when step_index is strictly monotonic from last_cp_start..EOF;
            #    otherwise fall back to full stack reconstruction for /rewind safety.
            if not _tail_has_step_rewind(buf, last_cp_start):
                cursor = last_cp_end
                while cursor < len(buf):
                    pos = buf.find(MARKER_NEEDLE, cursor)
                    if pos < 0:
                        break
                    ls, le = _line_bounds(buf, pos)
                    if parse_recovery_marker(_decode_json_line(buf[ls:le])) is not None:
                        return False
                    cursor = le

                # Prevent repeated full scans on zero-candidate post-compaction sessions
                planner_count = _count_tail_planner_responses(buf, last_cp_end, limit=2)
                if is_pre_tool_use:
                    if planner_count != 1:
                        return False
                elif planner_count >= 2:
                    return False

            # 3. Pre-screen bytes before last CHECKPOINT for manual expansion or read_file(...SKILL.md" / SKILL.md\")
            return any(buf.find(n, 0, last_cp_start) >= 0 for n in SKILL_PRESCREEN_NEEDLES)
        finally:
            if mm is not None:
                mm.close()


def _compute_context_usage(
    active_stack: Sequence[StackEntry],
    last_cp_idx: int,
) -> Optional[Tuple[int, bool]]:
    post_cp_slice = active_stack[last_cp_idx + 1 :]
    last_valid_post_idx = -1
    for i, (_, kind, data, _) in enumerate(post_cp_slice):
        if kind == "planner" and (data["input_tokens"] + data["cache_read_tokens"] > 0):
            last_valid_post_idx = i

    if last_valid_post_idx >= 0:
        p_data = post_cp_slice[last_valid_post_idx][2]
        base_in = p_data["input_tokens"] + p_data["cache_read_tokens"]
        out_tok = p_data["output_tokens"]
        trailing = post_cp_slice[last_valid_post_idx + 1 :]
        trailing_est = sum(item[3] for item in trailing)
        is_approx = (out_tok > 0) or (len(trailing) > 0)
        return (base_in + out_tok + trailing_est, is_approx)

    # Bare /compact path (no valid post-checkpoint PLANNER_RESPONSE)
    first_valid_idx = -1
    for i, (_, kind, data, _) in enumerate(active_stack):
        if kind == "planner" and (data["input_tokens"] + data["cache_read_tokens"] > 0):
            first_valid_idx = i
            break
    if first_valid_idx < 0:
        return None

    slice_start = 0
    for i in range(first_valid_idx - 1, -1, -1):
        if active_stack[i][1] == "checkpoint":
            slice_start = i
            break
    p_data = active_stack[first_valid_idx][2]
    first_in = p_data["input_tokens"] + p_data["cache_read_tokens"]
    pre_first_est = sum(item[3] for item in active_stack[slice_start:first_valid_idx])
    baseline = max(0, first_in - pre_first_est)
    latest_cp_est = active_stack[last_cp_idx][3]
    post_cp_est = sum(item[3] for item in post_cp_slice)
    return (baseline + latest_cp_est + post_cp_est, True)


def scan_transcript_events(
    transcript_path: Path,
    base_cwd: Optional[str] = None,
) -> Tuple[List[List[TranscriptEvent]], List[TranscriptEvent], bool, Optional[Tuple[int, bool]]]:
    """Scan active transcript branch (every valid step_index record participates in monotonic stack
    popping for /rewind safety), pair PLANNER_RESPONSE tool_calls with consecutive GENERIC statuses,
    split into epochs by valid CHECKPOINTs, and compute post-compaction context usage.
    """
    active_stack: List[StackEntry] = []

    with open(transcript_path, "rb") as fh:
        for raw_line in fh:
            obj = _decode_json_line(raw_line)
            if not isinstance(obj, dict):
                continue

            step_idx = _extract_step_index(obj)
            if step_idx is not None:
                cut_idx: Optional[int] = None
                for i in range(len(active_stack) - 1, -1, -1):
                    prev_step = active_stack[i][0]
                    if prev_step is None:
                        continue
                    if prev_step >= step_idx:
                        cut_idx = i
                    else:
                        break
                if cut_idx is not None:
                    del active_stack[cut_idx:]

            est_tok = estimate_tokens(obj.get("content"))

            if is_valid_checkpoint(obj):
                active_stack.append((step_idx, "checkpoint", None, est_tok))
                continue

            rec_type = obj.get("type")
            if rec_type == "USER_INPUT":
                active_stack.append((step_idx, "user", extract_slash_skills(obj), est_tok))
            elif rec_type == "PLANNER_RESPONSE":
                active_stack.append(
                    (step_idx, "planner", extract_planner_info(obj, base_cwd=base_cwd), est_tok)
                )
            elif rec_type == "GENERIC":
                status = obj.get("status") if isinstance(obj.get("status"), str) else None
                active_stack.append((step_idx, "generic", status, est_tok))
            elif rec_type == "SYSTEM_MESSAGE" and obj.get("source") == "SYSTEM_SDK":
                parsed = parse_recovery_marker(obj)
                if parsed is not None:
                    active_stack.append((step_idx, "marker", parsed["offered"], est_tok))
                else:
                    active_stack.append((step_idx, "other", None, est_tok))
            else:
                active_stack.append((step_idx, "other", None, est_tok))

    # Pair each PLANNER_RESPONSE.tool_calls[k] strictly 1-to-1 with the k-th consecutive GENERIC.
    stack_len = len(active_stack)
    for idx, (_, kind, data, _) in enumerate(active_stack):
        if kind != "planner":
            continue
        slots: List[Optional[str]] = data["read_slots"]
        completed: List[str] = []
        for k, read_rp in enumerate(slots):
            gen_idx = idx + 1 + k
            if gen_idx >= stack_len or active_stack[gen_idx][1] != "generic":
                break
            if active_stack[gen_idx][2] == "DONE" and read_rp is not None:
                completed.append(read_rp)
        data["completed_reads"] = completed

    epochs: List[List[TranscriptEvent]] = []
    current_events: List[TranscriptEvent] = []
    last_cp_idx = -1

    for idx, (_, kind, data, est_tok) in enumerate(active_stack):
        if kind == "checkpoint":
            epochs.append(current_events)
            current_events = []
            last_cp_idx = idx
        else:
            current_events.append((kind, data, est_tok))

    if last_cp_idx < 0:
        return [], current_events, False, None

    context_usage = _compute_context_usage(active_stack, last_cp_idx)
    return epochs, current_events, True, context_usage


def _unquote_yaml_scalar(value: str) -> str:
    s = value.strip()
    if not s:
        return ""
    if s[0] in ("'", '"'):
        q, i = s[0], 1
        while i < len(s):
            if q == '"' and s[i] == "\\":
                i += 2
                continue
            if s[i] == q:
                if q == "'" and i + 1 < len(s) and s[i + 1] == "'":
                    i += 2
                    continue
                inner = s[1:i]
                if q == "'":
                    return inner.replace("''", "'")
                try:
                    parsed = json.loads(s[: i + 1])
                    return parsed if isinstance(parsed, str) else inner
                except Exception:
                    return inner
            i += 1
        return s[1:]
    return re.split(r"(?:^|\s)#", s, maxsplit=1)[0].rstrip()


def _parse_yaml_bool(value: Optional[str]) -> Optional[bool]:
    if value is None:
        return None
    norm = value.strip().lower()
    if norm in ("true", "yes", "on"):
        return True
    if norm in ("false", "no", "off"):
        return False
    return None


def parse_skill_markdown(text: str) -> Tuple[Dict[str, str], str]:
    """Parse target YAML frontmatter fields (name, description, disable-model-invocation) and body."""
    if text.startswith("\ufeff"):
        text = text[1:]
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].rstrip(" \t") != "---":
        return {}, normalized

    end_idx = next(
        (idx for idx in range(1, len(lines)) if lines[idx].rstrip(" \t") in ("---", "...")),
        -1,
    )
    if end_idx < 0:
        return {}, normalized

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :])
    fields: Dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        if not line.strip() or line[0].isspace() or line.startswith("#"):
            i += 1
            continue
        match = FRONTMATTER_KEY_RE.match(line)
        if not match:
            i += 1
            continue
        key, rest = match.group(1).lower(), match.group(2).strip()
        i += 1
        if key not in TARGET_FM_KEYS:
            continue

        if BLOCK_SCALAR_RE.match(rest):
            parts: List[str] = []
            while i < len(fm_lines):
                sub = fm_lines[i]
                if not sub.strip():
                    i += 1
                    continue
                if not sub[0].isspace():
                    break
                parts.append(sub.strip())
                i += 1
            fields[key] = " ".join(parts)
            continue

        value_parts = [rest] if rest else []
        while i < len(fm_lines):
            nxt = fm_lines[i]
            if not nxt.strip():
                i += 1
                continue
            if nxt[0].isspace() and not nxt.lstrip().startswith("#"):
                value_parts.append(nxt.strip())
                i += 1
            else:
                break
        fields[key] = _unquote_yaml_scalar(" ".join(value_parts))

    return fields, body


def _scan_skills_dir(skills_dir: Path) -> List[Path]:
    results: List[Path] = []
    if "\x00" in str(skills_dir):
        return results
    try:
        with os.scandir(skills_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except (OSError, UnicodeError, ValueError):
        return results
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=True):
                continue
            with os.scandir(entry.path) as sub_it:
                for sub_entry in sub_it:
                    if sub_entry.name == "SKILL.md":
                        if sub_entry.is_file(follow_symlinks=True):
                            results.append(Path(entry.path) / "SKILL.md")
                        break
        except (OSError, UnicodeError, ValueError):
            continue
    return results


def _matches_any_pattern(name: str, patterns: Sequence[Any]) -> bool:
    for pat in patterns:
        if not isinstance(pat, str) or not pat:
            continue
        try:
            if re.fullmatch(pat, name) is not None:
                return True
        except re.error:
            if pat == name:
                return True
    return False


def _scan_skills_json(json_path: Path, base_dir: Path, repo_root: Optional[Path]) -> List[Path]:
    try:
        with open(json_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []

    found: List[Path] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        raw_path = item.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            continue
        raw_include = item.get("include_only")
        raw_exclude = item.get("exclude")
        include_only = raw_include if isinstance(raw_include, list) else None
        exclude = raw_exclude if isinstance(raw_exclude, list) else None
        if include_only is not None and not include_only:
            continue
        try:
            expanded = os.path.expanduser(raw_path.strip())
            if "\x00" in expanded:
                continue
            p = Path(expanded)
            if not p.is_absolute():
                candidate = base_dir / p
                if candidate.exists() or repo_root is None or not (repo_root / p).exists():
                    p = candidate
                else:
                    p = repo_root / p
        except (OSError, UnicodeError, ValueError):
            continue
        for skill_file in _scan_skills_dir(p):
            dir_name = skill_file.parent.name
            if include_only is not None and not _matches_any_pattern(dir_name, include_only):
                continue
            if exclude is not None and _matches_any_pattern(dir_name, exclude):
                continue
            found.append(skill_file)
    return found


def _load_plugin_enabled_overrides(home: Path) -> Dict[str, bool]:
    config_path = home / ".gemini" / "config" / "config.json"
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    plugins_cfg = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins_cfg, dict):
        return {}
    overrides: Dict[str, bool] = {}
    for dir_name, entry in plugins_cfg.items():
        if isinstance(dir_name, str) and isinstance(entry, dict):
            enabled = entry.get("enabled")
            if isinstance(enabled, bool):
                overrides[dir_name] = enabled
    return overrides


def _scan_plugins_dir(
    plugins_dir: Path,
    plugin_overrides: Optional[Dict[str, bool]] = None,
) -> List[Path]:
    found: List[Path] = []
    if "\x00" in str(plugins_dir):
        return found
    try:
        with os.scandir(plugins_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except (OSError, UnicodeError, ValueError):
        return found
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=True):
                continue
        except (OSError, UnicodeError, ValueError):
            continue
        dir_name = entry.name
        plugin_dir = Path(entry.path)
        if plugin_overrides is not None and dir_name in plugin_overrides:
            if not plugin_overrides[dir_name]:
                continue
        else:
            plugin_json = plugin_dir / "plugin.json"
            try:
                has_plugin_json = plugin_json.is_file()
            except (OSError, UnicodeError, ValueError):
                has_plugin_json = False
            if has_plugin_json:
                try:
                    with open(plugin_json, "r", encoding="utf-8") as fh:
                        meta = json.load(fh)
                    if isinstance(meta, dict) and meta.get("disabled") is True:
                        continue
                except Exception:
                    pass
        try:
            has_skills = (plugin_dir / "skills").is_dir()
        except (OSError, UnicodeError, ValueError):
            has_skills = False
        if has_skills:
            found.extend(_scan_skills_dir(plugin_dir / "skills"))
    return found


def _workspace_ancestor_chain(start_dir: Path) -> List[Path]:
    raw_str = str(start_dir)
    if "\x00" in raw_str:
        return []
    try:
        current = Path(os.path.abspath(raw_str))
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
            pass
        if current.parent == current:
            return [chain[0]]
        current = current.parent


def discover_skill_files(payload: Dict[str, Any]) -> List[Tuple[Path, bool]]:
    ordered: List[Tuple[Path, bool]] = []
    seen_real: Set[str] = set()
    home = Path.home()
    plugin_overrides = _load_plugin_enabled_overrides(home)

    def add_paths(paths: Sequence[Path], *, is_builtin: bool = False) -> None:
        for p in paths:
            rp = normalize_realpath(str(p))
            if rp is None:
                continue
            if rp not in seen_real:
                seen_real.add(rp)
                ordered.append((p, is_builtin))

    # 1. Workspace hierarchy: cwd and workspacePaths
    raw_starts: List[Any] = [payload.get("cwd")]
    if isinstance(payload.get("workspacePaths"), list):
        raw_starts.extend(payload["workspacePaths"])
    seen_starts: Set[str] = set()
    for raw in raw_starts:
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            continue
        stripped = raw.strip()
        key = normalize_realpath(stripped)
        if key is None or key in seen_starts:
            continue
        seen_starts.add(key)
        try:
            expanded = os.path.expanduser(stripped)
            if "\x00" in expanded:
                continue
            p = Path(expanded)
        except (OSError, UnicodeError, ValueError):
            continue
        chain = _workspace_ancestor_chain(p)
        if not chain:
            continue
        repo_root = chain[-1]
        for ancestor in chain:
            for dot_name in CUSTOMIZATION_DIRS:
                dot_dir = ancestor / dot_name
                try:
                    if not dot_dir.is_dir():
                        continue
                    has_skills_json = (dot_dir / "skills.json").is_file()
                except (OSError, UnicodeError, ValueError):
                    continue
                add_paths(_scan_skills_dir(dot_dir / "skills"))
                if has_skills_json:
                    add_paths(_scan_skills_json(dot_dir / "skills.json", ancestor, repo_root))
                add_paths(_scan_plugins_dir(dot_dir / "plugins", plugin_overrides))

    # 2. User global locations
    global_config = home / ".gemini" / "config"
    add_paths(_scan_skills_dir(global_config / "skills"))
    try:
        has_global_skills_json = (global_config / "skills.json").is_file()
    except (OSError, UnicodeError, ValueError):
        has_global_skills_json = False
    if has_global_skills_json:
        add_paths(_scan_skills_json(global_config / "skills.json", global_config, home))
    add_paths(_scan_plugins_dir(global_config / "plugins", plugin_overrides))
    add_paths(_scan_skills_dir(home / ".gemini" / "antigravity-cli" / "skills"))
    add_paths(_scan_skills_dir(home / ".agents" / "skills"))

    # 3. Built-in locations
    add_paths(
        _scan_skills_dir(home / ".gemini" / "antigravity-cli" / "builtin" / "skills"),
        is_builtin=True,
    )
    return ordered


def normalize_body(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def load_skill_index(
    skill_files: Sequence[Tuple[Path, bool]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    by_realpath: Dict[str, Dict[str, Any]] = {}
    by_name: Dict[str, List[Dict[str, Any]]] = {}
    for path, is_builtin in skill_files:
        rp = normalize_realpath(str(path))
        if rp is None:
            continue
        try:
            raw_bytes = path.read_bytes()
        except (OSError, UnicodeError, ValueError):
            continue
        fields, body = parse_skill_markdown(raw_bytes.decode("utf-8", errors="replace"))
        name = fields.get("name", "").strip() or path.parent.name
        if not name:
            continue
        info: Dict[str, Any] = {
            "realpath": rp,
            "name": name,
            "path": str(path),
            "body_norm": normalize_body(body),
            "description": fields.get("description", ""),
            "manual_only": "yes" if _parse_yaml_bool(fields.get("disable-model-invocation")) is True else "no",
            "size_bytes": len(raw_bytes),
            "is_builtin": is_builtin,
        }
        by_realpath[rp] = info
        by_name.setdefault(name, []).append(info)
    return by_realpath, by_name


def resolve_manual_skill(
    name: str,
    transcript_body: str,
    by_name: Dict[str, List[Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    matches = by_name.get(name, [])
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    target_norm = normalize_body(transcript_body)
    return next((m for m in matches if m["body_norm"] == target_norm), matches[0])


def _update_activity(entry: Dict[str, Any], event_seq: int, item_idx: int) -> None:
    prev_seq = entry.get("last_active_seq", 0)
    if event_seq > prev_seq:
        entry["last_active_seq"] = event_seq
        entry["last_item_idx"] = item_idx
    elif event_seq == prev_seq:
        entry["last_item_idx"] = min(entry.get("last_item_idx", item_idx), item_idx)


def _apply_normal_event(
    kind: str,
    data: Any,
    active: Dict[str, Dict[str, Any]],
    by_realpath: Dict[str, Dict[str, Any]],
    by_name: Dict[str, List[Dict[str, Any]]],
    event_seq: int,
) -> None:
    if kind == "user":
        for item_idx, (name, body) in enumerate(data):
            info = resolve_manual_skill(name, body, by_name)
            if info is not None:
                rp = info["realpath"]
                evict_names = {name, info["name"]}
                for old_rp in [
                    k for k, v in active.items() if k != rp and v["name"] in evict_names
                ]:
                    del active[old_rp]
                prev_entry = active.get(rp)
                new_entry: Dict[str, Any] = {
                    "realpath": rp,
                    "name": info["name"],
                    "path": info["path"],
                    "origin": "manual",
                    "status": "active",
                    "last_active_seq": prev_entry["last_active_seq"] if prev_entry is not None else 0,
                    "last_item_idx": prev_entry.get("last_item_idx", 0) if prev_entry is not None else 0,
                }
                _update_activity(new_entry, event_seq, item_idx)
                active[rp] = new_entry
    elif kind == "planner":
        for item_idx, rp in enumerate(data["completed_reads"]):
            info = by_realpath.get(rp)
            if info is None:
                continue
            if rp not in active:
                active[rp] = {
                    "realpath": rp,
                    "name": info["name"],
                    "path": info["path"],
                    "origin": "auto",
                    "status": "active",
                    "last_active_seq": event_seq,
                    "last_item_idx": item_idx,
                }
            else:
                _update_activity(active[rp], event_seq, item_idx)


def replay_active_skills(
    epochs: Sequence[Sequence[TranscriptEvent]],
    post_cp: Sequence[TranscriptEvent],
    by_realpath: Dict[str, Dict[str, Any]],
    by_name: Dict[str, List[Dict[str, Any]]],
    base_cwd: Optional[str] = None,
) -> List[Dict[str, Any]]:
    active: Dict[str, Dict[str, Any]] = {}
    seq = 0

    for epoch_idx, events in enumerate(epochs):
        if epoch_idx == 0:
            for kind, data, _ in events:
                seq += 1
                _apply_normal_event(kind, data, active, by_realpath, by_name, seq)
            continue

        last_marker_pos = -1
        last_marker_offered: Optional[List[Dict[str, str]]] = None
        for idx, (kind, data, _) in enumerate(events):
            if kind == "marker":
                last_marker_pos, last_marker_offered = idx, data

        if last_marker_pos < 0 or last_marker_offered is None:
            for kind, data, _ in events:
                seq += 1
                _apply_normal_event(kind, data, active, by_realpath, by_name, seq)
            continue

        # 1. Events before the recovery marker M
        for kind, data, _ in events[:last_marker_pos]:
            seq += 1
            _apply_normal_event(kind, data, active, by_realpath, by_name, seq)

        seq += 1  # marker M

        # 2. Unified interrupt-resilient decision window:
        #    from M until the first USER_INPUT that occurs AFTER at least one PLANNER_RESPONSE.
        tail = events[last_marker_pos + 1 :]
        seen_planner = False
        window_end = len(tail)
        for rel_idx, (kind, _, _) in enumerate(tail):
            if kind == "planner":
                seen_planner = True
            elif kind == "user" and seen_planner:
                window_end = rel_idx
                break

        if not seen_planner:
            # No PLANNER_RESPONSE after M -> passthrough existing active skills unchanged
            for kind, data, _ in tail:
                seq += 1
                if kind == "user":
                    _apply_normal_event(kind, data, active, by_realpath, by_name, seq)
            continue

        window_events_with_seq: List[Tuple[int, str, Any]] = []
        for kind, data, _ in tail[:window_end]:
            seq += 1
            window_events_with_seq.append((seq, kind, data))

        window_read_last_pos: Dict[str, Tuple[int, int]] = {}
        for ev_seq, kind, data in window_events_with_seq:
            if kind == "planner":
                for item_idx, rp in enumerate(data["completed_reads"]):
                    prev_pos = window_read_last_pos.get(rp)
                    if prev_pos is None or ev_seq > prev_pos[0]:
                        window_read_last_pos[rp] = (ev_seq, item_idx)

        offered_rps: Set[str] = set()
        for item in last_marker_offered:
            rp = normalize_realpath(item["path"], base_cwd=base_cwd)
            if rp is None:
                continue
            offered_rps.add(rp)
            if rp not in active:
                continue
            if rp in window_read_last_pos:
                active[rp]["status"] = "retained"
                read_seq, read_idx = window_read_last_pos[rp]
                _update_activity(active[rp], read_seq, read_idx)
                if item["origin"] == "manual":
                    active[rp]["origin"] = "manual"
            else:
                active.pop(rp, None)

        # Apply any manual /skill invocations inside the decision window (e.g., user interrupt re-invoke)
        for ev_seq, kind, data in window_events_with_seq:
            if kind == "user":
                _apply_normal_event(kind, data, active, by_realpath, by_name, ev_seq)

        # Add any other installed SKILL.md successfully read inside the window
        for ev_seq, kind, data in window_events_with_seq:
            if kind == "planner":
                for item_idx, rp in enumerate(data["completed_reads"]):
                    if rp in offered_rps:
                        continue
                    info = by_realpath.get(rp)
                    if info is None:
                        continue
                    if rp not in active:
                        active[rp] = {
                            "realpath": rp,
                            "name": info["name"],
                            "path": info["path"],
                            "origin": "auto",
                            "status": "active",
                            "last_active_seq": ev_seq,
                            "last_item_idx": item_idx,
                        }
                    else:
                        _update_activity(active[rp], ev_seq, item_idx)

        # 3. Events after the decision window closes
        for kind, data, _ in tail[window_end:]:
            seq += 1
            _apply_normal_event(kind, data, active, by_realpath, by_name, seq)

    # Post-checkpoint deduplication:
    # - Manual /name re-invocation evicts by realpath OR matching name
    # - Successful read_file (paired to GENERIC status == "DONE") evicts by realpath
    post_cp_manual_names: Set[str] = set()
    post_cp_manual_rps: Set[str] = set()
    post_cp_read_rps: Set[str] = set()
    for kind, data, _ in post_cp:
        if kind == "user":
            for name, body in data:
                post_cp_manual_names.add(name)
                info = resolve_manual_skill(name, body, by_name)
                if info is not None:
                    post_cp_manual_rps.add(info["realpath"])
                    post_cp_manual_names.add(info["name"])
        elif kind == "planner":
            post_cp_read_rps.update(data["completed_reads"])

    resolved: List[Dict[str, Any]] = []
    for rp, entry in active.items():
        if rp in post_cp_manual_rps or entry["name"] in post_cp_manual_names or rp in post_cp_read_rps:
            continue
        info = by_realpath.get(rp)
        if info is None:
            continue
        resolved.append(
            {
                "name": info["name"],
                "path": info["path"],
                "origin": entry["origin"],
                "status": entry["status"],
                "manual_only": info["manual_only"],
                "size_bytes": info["size_bytes"],
                "description": info["description"],
                "is_builtin": info["is_builtin"],
                "is_ambiguous": len(by_name.get(info["name"], [])) > 1,
                "last_active_seq": entry["last_active_seq"],
                "last_item_idx": entry.get("last_item_idx", 0),
            }
        )
    return resolved


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le", errors="replace")) // 2


def _escape_json_single_line(json_text: str) -> str:
    return EXTRA_JSON_ESCAPE_RE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", json_text)


def _sanitize_single_line(text: str) -> str:
    cleaned = CONTROL_AND_LINE_SEP_RE.sub(" ", text)
    return " ".join(cleaned.split())


def _format_display_path(path_str: str) -> str:
    if CONTROL_AND_LINE_SEP_RE.search(path_str):
        return _escape_json_single_line(json.dumps(path_str, ensure_ascii=False))
    return path_str


def _encode_marker_line(items: Sequence[Dict[str, Any]]) -> str:
    marker_payload = {
        "offered": [
            {"name": item["name"], "path": item["path"], "origin": item["origin"]}
            for item in items
        ]
    }
    compact_json = _escape_json_single_line(
        json.dumps(marker_payload, ensure_ascii=False, separators=(",", ":"))
    )
    return f"{MARKER_PREFIX}{compact_json}{MARKER_SUFFIX}"


def _candidate_sort_key(item: Dict[str, Any]) -> Tuple[int, int, int]:
    is_manual = item.get("origin") == "manual"
    is_manual_only = item.get("manual_only") == "yes"
    if is_manual and is_manual_only:
        tier = 0
    elif is_manual:
        tier = 1
    elif is_manual_only:
        tier = 2
    else:
        tier = 3
    last_seq = item.get("last_active_seq", 0)
    if not isinstance(last_seq, int) or isinstance(last_seq, bool):
        last_seq = 0
    last_item_idx = item.get("last_item_idx", 0)
    if not isinstance(last_item_idx, int) or isinstance(last_item_idx, bool):
        last_item_idx = 0
    return (tier, -last_seq, last_item_idx)


def format_description(desc: str, max_chars: int = MAX_DESCRIPTION_CHARS) -> str:
    collapsed = _sanitize_single_line(desc)
    return collapsed if len(collapsed) <= max_chars else collapsed[: max_chars - 3].rstrip() + "..."


def format_context_line(
    context_usage: Optional[Tuple[int, bool]],
    threshold: Optional[int],
) -> Optional[str]:
    if context_usage is None:
        return None
    used_tokens, is_approx = context_usage
    prefix = "~" if is_approx else ""
    used_str = f"{prefix}{format_token_count(used_tokens)}"
    if threshold is not None:
        return f"Context after compaction: {used_str} / {format_token_count(threshold)} tokens (auto-compact threshold)"
    return f"Context after compaction: {used_str} tokens"


def _render_recovery_message(
    items: Sequence[Dict[str, Any]],
    *,
    context_line: Optional[str],
    compact_rules: bool,
    include_desc: bool,
    omitted_count: int,
) -> str:
    lines: List[str] = [_encode_marker_line(items), RECOVERY_TITLE]
    if context_line is not None:
        lines.append(context_line)
    lines.append(RECOVERY_RULES_COMPACT if compact_rules else RECOVERY_RULES)

    for item in items:
        kib = item["size_bytes"] / 1024.0
        tokens = max(1, round(item["size_bytes"] / 3))
        display_name = _sanitize_single_line(item["name"]) or _format_display_path(item["name"])
        parts = [
            f"- `{display_name}`",
            f"origin: {item['origin']}",
            f"manual-only: {item['manual_only']}",
            f"status: {item['status']}",
            f"size: ~{kib:.1f} KiB / ~{tokens} tokens",
        ]
        show_path = (item["manual_only"] == "yes") or item["is_builtin"] or item["is_ambiguous"]
        show_desc = include_desc and ((item["manual_only"] == "yes") or item["is_builtin"])
        if show_path:
            parts.append(f"path: `{_format_display_path(item['path'])}`")
        if show_desc:
            desc_short = format_description(item["description"])
            if desc_short:
                parts.append(desc_short)
        lines.append(" | ".join(parts))

    if omitted_count > 0:
        lines.append(
            f"Note: {omitted_count} additional lower-priority candidate skill(s) omitted "
            "to stay within the recovery message budget."
        )
    return "\n".join(lines)


def build_recovery_message(
    resolved_items: Sequence[Dict[str, Any]],
    context_usage: Optional[Tuple[int, bool]] = None,
    auto_compact_threshold: Optional[int] = None,
    *,
    max_utf16_units: int = MAX_MESSAGE_UTF16_UNITS,
) -> str:
    if not resolved_items:
        return ""
    sorted_items = sorted(resolved_items, key=_candidate_sort_key)
    context_line = format_context_line(context_usage, auto_compact_threshold)

    # L0: full rules + descriptions
    msg = _render_recovery_message(
        sorted_items,
        context_line=context_line,
        compact_rules=False,
        include_desc=True,
        omitted_count=0,
    )
    if _utf16_len(msg) <= max_utf16_units:
        return msg

    # L1: full rules, omit descriptions
    msg = _render_recovery_message(
        sorted_items,
        context_line=context_line,
        compact_rules=False,
        include_desc=False,
        omitted_count=0,
    )
    if _utf16_len(msg) <= max_utf16_units:
        return msg

    # L2: compact rules header, omit descriptions
    msg = _render_recovery_message(
        sorted_items,
        context_line=context_line,
        compact_rules=True,
        include_desc=False,
        omitted_count=0,
    )
    if _utf16_len(msg) <= max_utf16_units:
        return msg

    # L3: truncate tail candidates while keeping 1:1 alignment between marker `offered` and body list
    total = len(sorted_items)
    if total > 1:
        lo, hi = 1, total - 1
        best_msg = ""
        while lo <= hi:
            mid = (lo + hi) // 2
            cand_msg = _render_recovery_message(
                sorted_items[:mid],
                context_line=context_line,
                compact_rules=True,
                include_desc=False,
                omitted_count=total - mid,
            )
            if _utf16_len(cand_msg) <= max_utf16_units:
                best_msg = cand_msg
                lo = mid + 1
            else:
                hi = mid - 1
        if best_msg:
            return best_msg

    # L4: even a single candidate exceeds budget -> fail-open empty
    return ""


def _raw_bytes_looks_like_pretool(raw_bytes: bytes) -> bool:
    return b'"PreToolUse"' in raw_bytes or b'"toolCall"' in raw_bytes


def _default_pass_response(is_pre_tool_use: bool) -> Dict[str, Any]:
    # In agy 1.5.20, PreToolUse requires explicit `decision` ("{}" hard-denies all tools),
    # while {"decision": "allow"} passes through without bypassing native permission prompts.
    return {"decision": "allow"} if is_pre_tool_use else {}


def run(raw_stdin: Union[bytes, str]) -> Dict[str, Any]:
    if isinstance(raw_stdin, bytes):
        raw_bytes = raw_stdin
        raw_text = raw_bytes.decode("utf-8", errors="replace")
    else:
        raw_text = raw_stdin
        raw_bytes = raw_text.encode("utf-8", errors="replace")

    raw_fallback = _default_pass_response(_raw_bytes_looks_like_pretool(raw_bytes))
    if not raw_text.strip():
        return raw_fallback
    try:
        payload = json.loads(raw_text)
    except Exception:
        return raw_fallback
    if not isinstance(payload, dict):
        return raw_fallback

    hook_event = payload.get("hookEventName")
    is_pre_tool_use = hook_event == "PreToolUse" or (
        hook_event is None and isinstance(payload.get("toolCall"), dict)
    )
    pass_resp = _default_pass_response(is_pre_tool_use)

    try:
        if not is_pre_tool_use and hook_event is not None and hook_event != "PreInvocation":
            return {}
        if not is_pre_tool_use and should_skip_compact_invocation(payload):
            return {}

        transcript_path = resolve_transcript_file(payload)
        if transcript_path is None or not fast_path_should_scan(
            transcript_path, is_pre_tool_use=is_pre_tool_use
        ):
            return pass_resp

        raw_cwd = payload.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            base_cwd: Optional[str] = raw_cwd
        elif raw_cwd is not None and not isinstance(raw_cwd, str):
            base_cwd = "\x00"
        else:
            base_cwd = None
        epochs, post_cp, has_checkpoint, context_usage = scan_transcript_events(
            transcript_path, base_cwd=base_cwd
        )
        if not has_checkpoint or not epochs:
            return pass_resp
        if any(kind == "marker" for kind, _, _ in post_cp):
            return pass_resp

        planner_count = sum(1 for kind, _, _ in post_cp if kind == "planner")
        if is_pre_tool_use:
            if planner_count != 1:
                return pass_resp
        elif planner_count >= 2:
            return pass_resp

        skill_files = discover_skill_files(payload)
        by_realpath, by_name = load_skill_index(skill_files)
        resolved_items = replay_active_skills(
            epochs, post_cp, by_realpath, by_name, base_cwd=base_cwd
        )
        if not resolved_items:
            return pass_resp

        message = build_recovery_message(
            resolved_items,
            context_usage=context_usage,
            auto_compact_threshold=parse_auto_compact_override(),
        )
        if not message:
            return pass_resp

        if is_pre_tool_use:
            return {"decision": "deny", "reason": PRETOOL_DENY_REASON}

        # Deliberate omission of "metadata": agy 1.5.20 panics in hookcaller.go:56
        # when systemMessage.metadata is non-empty and silently drops the hook response.
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    except Exception:
        return pass_resp


if __name__ == "__main__":
    raw_bytes = b""
    try:
        raw_bytes = sys.stdin.buffer.read()
        emit(run(raw_bytes))
    except Exception:
        # Best-effort fail-open fallback: always exit 0 and never hard-deny PreToolUse.
        try:
            emit(_default_pass_response(_raw_bytes_looks_like_pretool(raw_bytes)))
        except Exception:
            pass
