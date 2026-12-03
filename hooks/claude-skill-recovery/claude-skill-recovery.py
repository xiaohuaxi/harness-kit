#!/usr/bin/env python3
"""SessionStart(compact) hook for Claude Code to recover active skills after compaction.

Single-file Python 3.8+ standard-library-only implementation (zero external
dependencies, no external state files, fail-open on all errors).
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union


MARKER_PREFIX = "<!-- claude-skill-recovery:v1 "
MARKER_SUFFIX = " -->"
BASE_DIR_PREFIX = "Base directory for this skill: "

MAX_BUDGET_UTF16 = 8_500
TRUNCATION_CHAR_THRESHOLD = 20_000
MAX_FRONTMATTER_BYTES = 65_536
MAX_DESCRIPTION_CHARS = 120

SAFE_ID_RE = re.compile(r"[A-Za-z0-9._-]+")
TOP_YAML_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+):(?:[ \t]+(.*)|[ \t]*)$")
BLOCK_SCALAR_HEADER_RE = re.compile(r"^[|>](?:[+-]\d*|\d+[+-]?)?(?:[ \t]+(?:#.*)?|[ \t]*)$")

LOCAL_COMMAND_TAG_RE = re.compile(
    r"<(command-message|command-name|command-args|local-command-stdout|local-command-caveat)>"
    r"((?:(?!</\1>)[\s\S])*?)"
    r"</\1>"
)
INTERRUPT_TEXT_MARKER = "[Request interrupted by user"
SYSTEM_REMINDER_BLOCK_RE = re.compile(r"<system-reminder>[\s\S]*?</system-reminder>", re.IGNORECASE)
NUMBERED_READ_LINE_RE = re.compile(r"^\s*\d+(?:\t|→)", re.MULTILINE)
EMPTY_OR_EOF_READ_RE = re.compile(
    r"^(?:warning:\s*)?(?:"
    r"(?:the\s+)?file(?:\s+[^\r\n]{1,200})?\s+(?:exists\s+but\s+(?:the\s+contents\s+are|is)\s+empty|is\s+empty)(?:\s*\([^)]*\))?[.!]?"
    r"|empty\s+file\.?"
    r"|\(empty(?:\s+file)?\)"
    r"|(?:there\s+are\s+|read\s+|returned\s+|found\s+)?0\s+lines?(?:\s+(?:read|returned|remaining|found|to\s+read|in\s+(?:the\s+)?file))?(?:\s*\([^)]*\))?\.?"
    r"|no\s+lines?\s+(?:read|returned|remaining|found|to\s+read)(?:\s+(?:at\s+offset\s+\d+|in\s+(?:the\s+)?file))?(?:\s*\([^)]*\))?\.?"
    r"|(?:(?:line|start)\s+)?offset\s+\d+\s+(?:exceeds?|is\s+(?:past|beyond|greater\s+than))\b[^\r\n]*"
    r"|(?:line\s+number|start\s*line)\s+\d+\s+(?:exceeds?|is\s+(?:past|beyond|greater\s+than))\b[^\r\n]*"
    r"|(?:the\s+)?file(?:\s+[^\r\n]{1,200})?\s+is\s+shorter\s+than\s+(?:the\s+)?(?:provided\s+|requested\s+)?offset\b[^\r\n]*"
    r"|(?:the\s+)?file(?:\s+[^\r\n]{1,200})?\s+has\s+0\s+lines?(?:\s*\([^)]*\))?[.!]?"
    r"|(?:reached\s+(?:eof|end\s+of\s+file)|end\s+of\s+file)(?:\s*\([^)]*\))?[.!]?"
    r")$",
    re.IGNORECASE,
)

RECOVERY_BODY_FULL = (
    "[Post-Compaction Skill Recovery]\n"
    "Context compaction just completed. Claude Code natively re-injects up to 20,000 chars "
    "per skill (100,000 chars total, MRU), so earlier active skills, tails beyond 20,000 chars, "
    "`Read`-only skills, or skills from a cold `--resume` may be missing or truncated above, "
    "while already-finished skills may still appear natively.\n\n"
    "Review the candidate skills below against the ongoing task in the compacted context "
    "(not only the latest user message) and apply these rules:\n\n"
    "1. Still needed and fully visible above: follow the natively re-injected instructions "
    "directly\u2014do NOT call `Read` again redundantly.\n"
    "2. Still needed but missing or truncated above (including any skill showing the native "
    "truncation footnote `[... skill content truncated for compaction...]` or marked "
    "`likely-truncated: yes (>20K chars)`): BEFORE making edits, delegating, running unrelated "
    "task actions, or giving a final answer, call `Read` on the exact `path` listed below "
    "(parallel `Read` calls are fine). Note: `Read`'s `offset` is a **1-based line number**"
    "\u2014do NOT pass the character threshold `20000` as `offset` (read from line 1 or use an "
    "appropriate line-number `offset`/`limit` for the missing tail).\n"
    "   - For `manual-only: yes` (`disable-model-invocation: true`), do NOT call the `Skill` "
    "tool (it is blocked)\u2014always use `Read` on `path`.\n"
    "   - Do NOT re-run one-time setup actions or replay stale `ARGUMENTS` from earlier turns.\n"
    "3. Finished or unrelated (including `origin: auto` skills that were only opened via `Read` "
    "to inspect or edit the file): explicitly ignore and drop them, even if Claude Code natively "
    "re-injected them above.\n"
    "4. Decide solely from the compacted context, what is already visible above, and the "
    "metadata below\u2014do NOT call `Read` on a `SKILL.md` just to peek or check whether you "
    "need it (reading it counts as keeping it).\n"
    "5. Unless the conversation requires a strict machine-readable output format (e.g., raw "
    "JSON), add one concise line in the conversation's language stating which skills were "
    "kept/reloaded and which were ignored/dropped.\n\n"
    "Candidate skills active before compaction:"
)

RECOVERY_BODY_COMPACT = (
    "[Post-Compaction Skill Recovery]\n"
    "Native re-injection caps skills at 20K chars each / 100K total (MRU) and omits cold-resume "
    "or Read-only skills. Judge each candidate against the ongoing task:\n"
    "1. Needed & intact above: follow directly; do NOT re-Read.\n"
    "2. Needed & missing/truncated (including native `[... skill content truncated for "
    "compaction...]` footnote): call `Read` on exact `path` BEFORE acting (`Read` `offset` is a "
    "1-based line number, NOT 20000 chars; for `manual-only: yes`, NEVER call `Skill`, always "
    "use `Read`; do not replay one-time setup/old `ARGUMENTS`).\n"
    "3. Finished/unrelated (or `origin: auto` only read for inspection/editing): ignore/drop "
    "even if re-injected above.\n"
    "4. Do NOT `Read` just to peek. Report kept/reloaded vs ignored/dropped in one concise line "
    "in the conversation's language (unless strict machine-readable output is required).\n\n"
    "Candidates:"
)


# ---------------------------------------------------------------------------
# Basic Helpers: Encoding, Sanitization & Path Normalization
# ---------------------------------------------------------------------------


def emit(response: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le", errors="replace")) // 2


def sanitize_inline_text(text: str) -> str:
    """Strip line breaks and control characters, then collapse whitespace to single spaces."""
    if not text:
        return ""
    out: List[str] = []
    for ch in text:
        if ch in ("\r", "\n", "\u2028", "\u2029", "\u0085") or unicodedata.category(ch) == "Cc":
            out.append(" ")
        else:
            out.append(ch)
    return " ".join("".join(out).split())


def truncate_description(text: str, max_chars: int = MAX_DESCRIPTION_CHARS) -> str:
    cleaned = sanitize_inline_text(text)
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    return cleaned[: max_chars - 3].rstrip() + "..."


def _has_nul(value: Any) -> bool:
    return isinstance(value, str) and "\x00" in value


def _safe_realpath(path: str) -> Optional[str]:
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    try:
        return os.path.realpath(path)
    except (OSError, UnicodeError, ValueError):
        return None


def resolve_skill_identity(raw_abs_path: str) -> Optional[Tuple[str, str]]:
    """Compute physical realpath first, then pick a SKILL.md display path resolving to it."""
    if not isinstance(raw_abs_path, str) or not raw_abs_path or "\x00" in raw_abs_path:
        return None
    if not os.path.isabs(raw_abs_path):
        return None
    real_id = _safe_realpath(raw_abs_path)
    if real_id is None:
        return None

    norm = os.path.normpath(raw_abs_path)
    if (
        os.path.isabs(norm)
        and os.path.basename(norm) == "SKILL.md"
        and _safe_realpath(norm) == real_id
    ):
        return real_id, norm

    if os.path.basename(raw_abs_path) == "SKILL.md":
        return real_id, raw_abs_path

    return real_id, real_id


def _fallback_name_from_paths(display_path: str, rp: str) -> str:
    parent = os.path.basename(os.path.dirname(display_path))
    if parent and parent not in (".", ".."):
        return parent
    rp_parent = os.path.basename(os.path.dirname(rp))
    if rp_parent and rp_parent not in (".", ".."):
        return rp_parent
    return ""


def _needs_inline_path_escape(path: str) -> bool:
    return path.startswith('"') or any(
        ch in ("\r", "\n", "\u2028", "\u2029", "\u0085") or unicodedata.category(ch) == "Cc"
        for ch in path
    )


def _format_inline_path(path: str) -> str:
    """Render display_path reversibly on a single line while preserving normal paths verbatim."""
    if not _needs_inline_path_escape(path):
        return path
    encoded = json.dumps(path, ensure_ascii=False)
    out: List[str] = []
    for ch in encoded:
        if ch in ("\u2028", "\u2029", "\u0085") or unicodedata.category(ch) == "Cc":
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


def is_valid_safe_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value not in (".", "..")
        and SAFE_ID_RE.fullmatch(value) is not None
    )


def extract_text_from_content(content: Any) -> Optional[str]:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts) if parts else None
    return None


def extract_base_dir_from_content(content: Any) -> Optional[str]:
    """Extract `<abs_dir>` strictly from the first non-empty line anchored with BASE_DIR_PREFIX."""
    text = extract_text_from_content(content)
    if not isinstance(text, str) or not text:
        return None
    for raw_line in text.split("\n"):
        line = raw_line.rstrip("\r")
        if not line.strip():
            continue
        if not line.startswith(BASE_DIR_PREFIX):
            return None
        abs_dir = line[len(BASE_DIR_PREFIX) :].strip()
        if not abs_dir or "\x00" in abs_dir or not os.path.isabs(abs_dir):
            return None
        return abs_dir
    return None


# ---------------------------------------------------------------------------
# Subagent Isolation & Active Main-Chain Tree Reconstruction
# ---------------------------------------------------------------------------


def resolve_target_transcript(payload: Dict[str, Any]) -> Tuple[Optional[str], bool, Optional[str]]:
    """Return (transcript_path, is_subagent, agent_id) enforcing strict subagent isolation."""
    raw_transcript = payload.get("transcript_path")
    if not isinstance(raw_transcript, str) or not raw_transcript.strip() or "\x00" in raw_transcript:
        return None, False, None

    agent_id = payload.get("agent_id")
    # Main session ONLY when agent_id is missing, None, or exact empty string "".
    if agent_id is None or (isinstance(agent_id, str) and agent_id == ""):
        try:
            if os.path.isfile(raw_transcript):
                return raw_transcript, False, None
        except (OSError, UnicodeError):
            pass
        return None, False, None

    # Non-string or whitespace-only agent_id -> reject without falling back to main session.
    if not isinstance(agent_id, str) or not agent_id.strip():
        return None, True, None

    session_id = payload.get("session_id")
    if not is_valid_safe_id(session_id) or not is_valid_safe_id(agent_id):
        return None, True, None

    expected_filename = f"agent-{agent_id}.jsonl"
    raw_base = os.path.basename(raw_transcript)
    raw_parent_dir = os.path.dirname(raw_transcript)

    if raw_base == expected_filename and os.path.basename(raw_parent_dir) == "subagents":
        # Forward-compatible direct subagent transcript path.
        session_dir_raw = os.path.dirname(raw_parent_dir)
        if os.path.basename(session_dir_raw) != session_id:
            return None, True, None
        project_dir = os.path.dirname(session_dir_raw)
        if not project_dir:
            return None, True, None
        parent_transcript_ref = os.path.join(project_dir, f"{session_id}.jsonl")
        subagent_path = raw_transcript
    else:
        project_dir = os.path.dirname(raw_transcript)
        if not project_dir:
            return None, True, None
        parent_transcript_ref = raw_transcript
        subagent_path = os.path.join(project_dir, session_id, "subagents", expected_filename)

    try:
        real_project_dir = os.path.realpath(project_dir)
        if not os.path.isdir(real_project_dir):
            return None, True, None
        real_parent = os.path.realpath(parent_transcript_ref)

        # Verify exact on-disk directory entry spelling at every segment to defeat
        # case-insensitive volume mismatches, while retaining per-segment symlink checks.
        if session_id not in os.listdir(real_project_dir):
            return None, True, None
        expected_session_dir = os.path.join(real_project_dir, session_id)
        if (
            os.path.islink(expected_session_dir)
            or os.path.realpath(expected_session_dir) != expected_session_dir
            or not os.path.isdir(expected_session_dir)
        ):
            return None, True, None

        if "subagents" not in os.listdir(expected_session_dir):
            return None, True, None
        expected_subagents_dir = os.path.join(expected_session_dir, "subagents")
        if (
            os.path.islink(expected_subagents_dir)
            or os.path.realpath(expected_subagents_dir) != expected_subagents_dir
            or not os.path.isdir(expected_subagents_dir)
        ):
            return None, True, None

        if expected_filename not in os.listdir(expected_subagents_dir):
            return None, True, None
        expected_sub_file = os.path.join(expected_subagents_dir, expected_filename)
        if os.path.islink(expected_sub_file) or not os.path.isfile(expected_sub_file):
            return None, True, None

        if os.path.realpath(os.path.dirname(subagent_path)) != expected_subagents_dir:
            return None, True, None
        if os.path.islink(subagent_path):
            return None, True, None

        real_sub = os.path.realpath(subagent_path)
        if not os.path.isfile(real_sub):
            return None, True, None
        if os.path.dirname(real_sub) != expected_subagents_dir:
            return None, True, None
        if os.path.basename(real_sub) != expected_filename:
            return None, True, None
        if not os.path.samefile(real_sub, expected_sub_file):
            return None, True, None
        sub_st = os.lstat(real_sub)
        if not stat.S_ISREG(sub_st.st_mode) or sub_st.st_nlink > 1:
            return None, True, None
        if real_sub == real_parent:
            return None, True, None
        if os.path.exists(parent_transcript_ref) and os.path.samefile(real_sub, parent_transcript_ref):
            return None, True, None
        return expected_sub_file, True, agent_id
    except (OSError, UnicodeError, ValueError):
        return None, True, None


def _trace_chain_from_leaf(
    nodes: Dict[str, Dict[str, Any]],
    leaf_uuid: str,
) -> Tuple[List[Dict[str, Any]], Set[str]]:
    chain: List[Dict[str, Any]] = []
    visited: Set[str] = set()
    cur: Any = leaf_uuid
    while isinstance(cur, str) and cur and cur not in visited:
        visited.add(cur)
        node = nodes.get(cur)
        if node is None:
            break
        chain.append(node)
        parent = node.get("parentUuid")
        if isinstance(parent, str) and parent:
            cur = parent
        else:
            logical_parent = node.get("logicalParentUuid")
            cur = logical_parent if isinstance(logical_parent, str) and logical_parent else None
    chain.reverse()
    return chain, visited


def load_active_chain(
    transcript_path: str,
    *,
    is_subagent: bool,
    agent_id: Optional[str],
) -> List[Dict[str, Any]]:
    """Read transcript JSONL, filter sidechains by role, and trace the active main chain."""
    nodes: Dict[str, Dict[str, Any]] = {}
    tail_uuid: Optional[str] = None
    tail_seq = -1
    last_prompt_leaf: Optional[str] = None
    lp_seq = -1

    seq = 0
    try:
        with open(transcript_path, "rb") as fh:
            for raw_line in fh:
                if not raw_line.strip():
                    continue
                try:
                    record = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if not isinstance(record, dict):
                    continue
                seq += 1

                if not is_subagent:
                    if record.get("isSidechain") is True:
                        continue
                else:
                    rec_agent_id = record.get("agentId")
                    if rec_agent_id is not None and rec_agent_id != "" and rec_agent_id != agent_id:
                        continue

                if record.get("type") == "last-prompt":
                    leaf = record.get("leafUuid")
                    if isinstance(leaf, str) and leaf:
                        last_prompt_leaf = leaf
                        lp_seq = seq
                    continue

                uid = record.get("uuid")
                if isinstance(uid, str) and uid:
                    nodes[uid] = record
                    tail_uuid = uid
                    tail_seq = seq
    except (OSError, UnicodeError):
        return []

    if tail_uuid is None:
        return []

    tail_chain, tail_ancestors = _trace_chain_from_leaf(nodes, tail_uuid)
    # Never roll back to a lagging last-prompt pointing at an ancestor on the same linear chain
    # (e.g. mid-turn auto-compact where last-prompt points at tool_result while turnCompanion/attachment
    # already flushed as descendants). Switch only when last-prompt points to a different fork branch.
    if (
        last_prompt_leaf is not None
        and last_prompt_leaf in nodes
        and lp_seq > tail_seq
        and last_prompt_leaf not in tail_ancestors
    ):
        alt_chain, _ = _trace_chain_from_leaf(nodes, last_prompt_leaf)
        return alt_chain
    return tail_chain


# ---------------------------------------------------------------------------
# Protocol v1 Marker & Native Retention Attachment Parsers
# ---------------------------------------------------------------------------


def parse_recovery_marker(record: Dict[str, Any]) -> Optional[List[Dict[str, str]]]:
    """Strictly parse a `claude-skill-recovery:v1` marker from a system hook attachment."""
    if record.get("type") != "attachment":
        return None
    if "renderedRole" in record and record.get("renderedRole") != "system":
        return None
    att = record.get("attachment")
    if not isinstance(att, dict):
        return None
    if att.get("type") != "hook_additional_context" or att.get("hookEvent") != "SessionStart":
        return None

    raw_content = att.get("content")
    if raw_content is None:
        raw_content = att.get("additionalContext")

    items: List[str] = []
    if isinstance(raw_content, str):
        items.append(raw_content)
    elif isinstance(raw_content, list):
        for elem in raw_content:
            if isinstance(elem, str):
                items.append(elem)
            elif isinstance(elem, dict) and elem.get("type") == "text" and isinstance(elem.get("text"), str):
                items.append(elem["text"])
    else:
        return None

    last_valid: Optional[List[Dict[str, str]]] = None
    for item in items:
        # Must NOT use splitlines(), so U+2028/U+2029 cannot split the marker line.
        first_line = item.split("\n", 1)[0].rstrip("\r")
        if not (first_line.startswith(MARKER_PREFIX) and first_line.endswith(MARKER_SUFFIX)):
            continue
        raw_json = first_line[len(MARKER_PREFIX) : len(first_line) - len(MARKER_SUFFIX)].strip()
        try:
            data = json.loads(raw_json)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        offered = data.get("offered")
        if not isinstance(offered, list) or not offered:
            continue
        parsed: List[Dict[str, str]] = []
        ok = True
        for entry in offered:
            if not isinstance(entry, dict):
                ok = False
                break
            name = entry.get("name")
            path = entry.get("path")
            origin = entry.get("origin")
            if (
                not isinstance(name, str)
                or not name.strip()
                or not isinstance(path, str)
                or not path.strip()
                or "\x00" in path
                or not os.path.isabs(path)
                or origin not in ("manual", "auto")
            ):
                ok = False
                break
            parsed.append({"name": name, "path": path, "origin": origin})
        if ok and parsed:
            last_valid = parsed
    return last_valid


def extract_invoked_skills_attachment(record: Dict[str, Any]) -> Tuple[Set[str], bool]:
    """Return (realpaths, uncertain) from a native `invoked_skills` attachment."""
    if record.get("type") != "attachment":
        return set(), False
    if "renderedRole" in record and record.get("renderedRole") != "system":
        return set(), False
    att = record.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "invoked_skills":
        return set(), False
    if "skills" not in att or not isinstance(att.get("skills"), list):
        return set(), True
    skills = att["skills"]

    rps: Set[str] = set()
    uncertain = False
    for entry in skills:
        if not isinstance(entry, dict):
            uncertain = True
            continue
        base_dir = extract_base_dir_from_content(entry.get("content"))
        if base_dir is None:
            uncertain = True
            continue
        rp = _safe_realpath(os.path.join(base_dir, "SKILL.md"))
        if rp is None:
            uncertain = True
            continue
        rps.add(rp)
    return rps, uncertain


def extract_file_attachment_skill_rp(record: Dict[str, Any]) -> Optional[str]:
    """Return realpath if record is a full-body native `attachment(type='file')` for SKILL.md."""
    if record.get("type") != "attachment":
        return None
    if "renderedRole" in record and record.get("renderedRole") != "system":
        return None
    att = record.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "file":
        return None

    content = att.get("content")
    has_body = False
    file_path: Optional[str] = None

    if isinstance(content, dict):
        file_obj = content.get("file")
        if isinstance(file_obj, dict):
            for key in ("filePath", "path", "filename"):
                val = file_obj.get(key)
                if isinstance(val, str) and val:
                    file_path = val
                    break
            body = file_obj.get("content")
            if isinstance(body, str) and body.strip():
                has_body = True
        else:
            body = content.get("text") if isinstance(content.get("text"), str) else content.get("content")
            if isinstance(body, str) and body.strip():
                has_body = True
    elif isinstance(content, str):
        if content.strip():
            has_body = True
    elif isinstance(content, list):
        txt = extract_text_from_content(content)
        if isinstance(txt, str) and txt.strip():
            has_body = True
    elif isinstance(att.get("text"), str) and att["text"].strip():
        has_body = True

    if not has_body:
        return None

    if not file_path:
        for key in ("filename", "filePath", "path"):
            val = att.get(key)
            if isinstance(val, str) and val:
                file_path = val
                break

    if not isinstance(file_path, str) or "\x00" in file_path or not os.path.isabs(file_path):
        return None
    if os.path.basename(file_path) != "SKILL.md":
        return None
    return _safe_realpath(file_path)


# ---------------------------------------------------------------------------
# Disk Metadata: Bounded Safe YAML Frontmatter & Streaming UTF-16 Size Check
# ---------------------------------------------------------------------------


def _strip_unquoted_yaml_comment(s: str) -> str:
    if s.startswith("#"):
        return ""
    for idx, ch in enumerate(s):
        if ch == "#" and idx > 0 and s[idx - 1] in (" ", "\t"):
            return s[:idx].rstrip(" \t")
    return s.rstrip(" \t")


def _parse_yaml_scalar(raw_val: str) -> str:
    if not raw_val:
        return ""
    if raw_val.startswith('"'):
        out: List[str] = []
        i = 1
        n = len(raw_val)
        escapes = {
            "n": "\n",
            "r": "\r",
            "t": "\t",
            "0": "\x00",
            "a": "\x07",
            "b": "\x08",
            "v": "\x0b",
            "f": "\x0c",
            '"': '"',
            "\\": "\\",
            "/": "/",
        }
        while i < n:
            ch = raw_val[i]
            if ch == "\\" and i + 1 < n:
                nxt = raw_val[i + 1]
                if nxt == "x" and i + 3 < n:
                    try:
                        out.append(chr(int(raw_val[i + 2 : i + 4], 16)))
                        i += 4
                        continue
                    except ValueError:
                        pass
                elif nxt == "u" and i + 5 < n:
                    try:
                        out.append(chr(int(raw_val[i + 2 : i + 6], 16)))
                        i += 6
                        continue
                    except ValueError:
                        pass
                out.append(escapes.get(nxt, nxt))
                i += 2
            elif ch == '"':
                return "".join(out)
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    if raw_val.startswith("'"):
        out = []
        i = 1
        n = len(raw_val)
        while i < n:
            ch = raw_val[i]
            if ch == "'" and i + 1 < n and raw_val[i + 1] == "'":
                out.append("'")
                i += 2
            elif ch == "'":
                return "".join(out)
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    return _strip_unquoted_yaml_comment(raw_val).strip()


def parse_frontmatter(path: str) -> Tuple[Optional[str], str, bool]:
    """Return (name_or_none, description, manual_only) with 64 KiB bounded read."""
    if not isinstance(path, str) or not path or "\x00" in path:
        return None, "", False
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return None, "", False
        with open(path, "rb") as fh:
            raw_plus = fh.read(MAX_FRONTMATTER_BYTES + 2)
    except (OSError, UnicodeError, ValueError):
        return None, "", False

    if not raw_plus:
        return None, "", False

    exceeded_limit = len(raw_plus) > MAX_FRONTMATTER_BYTES
    raw = raw_plus[:MAX_FRONTMATTER_BYTES]
    lookahead = raw_plus[MAX_FRONTMATTER_BYTES:]
    truncated_tail = (
        exceeded_limit
        and not raw.endswith(b"\n")
        and not lookahead.startswith(b"\n")
        and lookahead != b"\r\n"
    )
    text = raw.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]

    lines = text.split("\n")
    if truncated_tail and lines:
        lines = lines[:-1]
    if not lines or lines[0].rstrip("\r") != "---":
        return None, "", False

    fm_lines: List[str] = []
    closed = False
    for raw_line in lines[1:]:
        line = raw_line.rstrip("\r")
        # Frontmatter delimiter must start at column 0 (no leading whitespace).
        if line and line[0] not in (" ", "\t") and line.rstrip(" \t") in ("---", "..."):
            closed = True
            break
        fm_lines.append(line)

    if not closed:
        return None, "", False

    fm_name: Optional[str] = None
    fm_desc = ""
    fm_manual_only = False

    block_key: Optional[str] = None
    block_lines: List[str] = []
    plain_key: Optional[str] = None
    plain_lines: List[str] = []

    def flush_multiline() -> None:
        nonlocal fm_desc, block_key, block_lines, plain_key, plain_lines
        if block_key == "description":
            fm_desc = sanitize_inline_text(" ".join(ln.strip() for ln in block_lines if ln.strip()))
        elif plain_key == "description":
            fm_desc = sanitize_inline_text(" ".join(ln.strip() for ln in plain_lines if ln.strip()))
        block_key = None
        block_lines = []
        plain_key = None
        plain_lines = []

    for line in fm_lines:
        if block_key is not None:
            if line == "" or line[0] in (" ", "\t"):
                if block_key == "description":
                    block_lines.append(line)
                continue
            flush_multiline()

        if plain_key is not None:
            if line == "" or line[0] in (" ", "\t"):
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    cleaned_part = _strip_unquoted_yaml_comment(stripped).strip()
                    if cleaned_part:
                        plain_lines.append(cleaned_part)
                continue
            flush_multiline()

        if not line or line[0] in (" ", "\t") or line.startswith("#"):
            continue

        m = TOP_YAML_KEY_RE.match(line)
        if m is None:
            continue

        key = m.group(1)
        raw_val = (m.group(2) or "").strip()

        if BLOCK_SCALAR_HEADER_RE.match(raw_val) is not None:
            block_key = key
            block_lines = []
            continue

        if key == "disable-model-invocation":
            if raw_val.startswith(('"', "'")):
                fm_manual_only = False
            else:
                val = _strip_unquoted_yaml_comment(raw_val).strip()
                fm_manual_only = val.lower() == "true"
        elif key == "name":
            parsed = _parse_yaml_scalar(raw_val)
            if parsed:
                fm_name = parsed
        elif key == "description":
            if not raw_val or raw_val.startswith("#"):
                plain_key = "description"
                plain_lines = []
            elif raw_val.startswith(('"', "'")):
                fm_desc = sanitize_inline_text(_parse_yaml_scalar(raw_val))
            else:
                first_part = _strip_unquoted_yaml_comment(raw_val).strip()
                plain_key = "description"
                plain_lines = [first_part] if first_part else []

    flush_multiline()
    return fm_name, fm_desc, fm_manual_only


def check_likely_truncated(path: str, size_bytes: int) -> bool:
    """Fast-path <= 20K bytes; otherwise stream UTF-8 and break as soon as UTF-16 length > 20K."""
    if size_bytes <= TRUNCATION_CHAR_THRESHOLD:
        return False
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    total_u16 = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
            while True:
                chunk = fh.read(8192)
                if not chunk:
                    break
                total_u16 += utf16_len(chunk)
                if total_u16 > TRUNCATION_CHAR_THRESHOLD:
                    return True
    except (OSError, UnicodeError, ValueError):
        return False
    return False


# ---------------------------------------------------------------------------
# Dual-Branch Multi-Compaction State Machine
# ---------------------------------------------------------------------------


def _record_abs_cwd(record: Dict[str, Any]) -> Optional[str]:
    cwd = record.get("cwd")
    if isinstance(cwd, str) and cwd and "\x00" not in cwd and os.path.isabs(cwd):
        return cwd
    return None


def _parse_local_command_tags(text: str) -> Optional[List[Tuple[str, str]]]:
    """Return top-level (tag, inner) list iff stripped text is exclusively local-command tags."""
    stripped = text.strip()
    if not stripped:
        return None
    tags: List[Tuple[str, str]] = []
    pos = 0
    n = len(stripped)
    while pos < n:
        while pos < n and stripped[pos].isspace():
            pos += 1
        if pos >= n:
            break
        m = LOCAL_COMMAND_TAG_RE.match(stripped, pos)
        if m is None:
            return None
        tags.append((m.group(1), m.group(2)))
        pos = m.end()
    return tags if tags else None


def _has_allowed_manual_row_source(record: Dict[str, Any]) -> bool:
    """Allow rowSource == 'local' or omitted rowSource (2.1.330); reject explicit null/other values."""
    return "rowSource" not in record or record.get("rowSource") == "local"


def _is_manual_skill_companion_record(record: Dict[str, Any]) -> bool:
    """Return True iff record is a verified manual /skill companion with a valid Base directory anchor."""
    if record.get("type") != "user":
        return False
    if record.get("isMeta") is not True or record.get("turnCompanion") is not True:
        return False
    src_tu_id = record.get("sourceToolUseID")
    if isinstance(src_tu_id, str) and src_tu_id:
        return False
    if not _has_allowed_manual_row_source(record):
        return False
    msg = record.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    return extract_base_dir_from_content(content) is not None


def _collect_manual_companion_parent_uuids(chain: Sequence[Dict[str, Any]]) -> Set[str]:
    """Collect parentUuid values endorsed by verified sourceless (2.1.330) manual /skill companions."""
    parents: Set[str] = set()
    for rec in chain:
        if "rowSource" in rec:
            continue
        if not _is_manual_skill_companion_record(rec):
            continue
        parent_uid = rec.get("parentUuid")
        if isinstance(parent_uid, str) and parent_uid:
            parents.add(parent_uid)
    return parents


def _is_endorsed_manual_command_record(
    record: Dict[str, Any],
    manual_companion_parent_uuids: Optional[Set[str]] = None,
) -> bool:
    """Return True if a sourceless, non-meta user record is endorsed by a verified manual /skill companion."""
    if not manual_companion_parent_uuids:
        return False
    if record.get("type") != "user":
        return False
    if record.get("isMeta") is True or record.get("turnCompanion") is True:
        return False
    if "rowSource" in record:
        return False
    uid = record.get("uuid")
    return isinstance(uid, str) and bool(uid) and uid in manual_companion_parent_uuids


def _is_ambiguous_legacy_local_command(
    record: Dict[str, Any],
    manual_companion_parent_uuids: Optional[Set[str]] = None,
) -> bool:
    """Return True for an unendorsed user record without rowSource/isMeta whose text is purely local-command tags."""
    if _is_endorsed_manual_command_record(record, manual_companion_parent_uuids):
        return False
    if record.get("type") != "user":
        return False
    if record.get("turnCompanion") is True or record.get("isMeta") is True:
        return False
    if record.get("rowSource") is not None:
        return False
    msg = record.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                return False
    text = extract_text_from_content(content)
    return isinstance(text, str) and _parse_local_command_tags(text) is not None


def _is_local_command_record(record: Dict[str, Any]) -> bool:
    """Return True if record is a structured local command wrapper rather than a real user prompt."""
    rec_type = record.get("type")
    if rec_type == "system" and record.get("subtype") == "local_command":
        return True
    if rec_type != "user":
        return False
    if record.get("turnCompanion") is True:
        return False
    if record.get("rowSource") == "local":
        return True
    if record.get("isMeta") is True:
        msg = record.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "text":
                    return False
        text = extract_text_from_content(content)
        return isinstance(text, str) and _parse_local_command_tags(text) is not None
    return False


def _extract_command_name(
    record: Dict[str, Any],
    manual_companion_parent_uuids: Optional[Set[str]] = None,
) -> Optional[str]:
    rec_type = record.get("type")
    is_structured_local = (
        (rec_type == "system" and record.get("subtype") == "local_command")
        or (
            rec_type == "user"
            and record.get("turnCompanion") is not True
            and record.get("rowSource") == "local"
        )
        or _is_endorsed_manual_command_record(record, manual_companion_parent_uuids)
    )
    if not is_structured_local:
        return None
    msg = record.get("message")
    content = msg.get("content") if isinstance(msg, dict) else record.get("content")
    text = extract_text_from_content(content)
    if not isinstance(text, str):
        return None
    tags = _parse_local_command_tags(text)
    if tags is None:
        return None
    for tag, inner in tags:
        if tag != "command-name":
            continue
        cleaned = inner.strip()
        if not cleaned or any(ch in cleaned for ch in ("<", "\r", "\n")):
            continue
        name = cleaned.lstrip("/")
        if name:
            return name
    return None


def _is_interrupted_record(record: Dict[str, Any]) -> bool:
    if record.get("interrupted") is True:
        return True
    rec_type = record.get("type")
    if rec_type == "system" and record.get("subtype") in (
        "turn_aborted",
        "interrupted",
        "request_interrupted",
    ):
        return True
    if rec_type == "user":
        msg = record.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            return INTERRUPT_TEXT_MARKER in content
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and isinstance(block.get("text"), str):
                    if INTERRUPT_TEXT_MARKER in block["text"]:
                        return True
                elif btype == "tool_result":
                    tr_content = block.get("content")
                    tr_text = extract_text_from_content(tr_content)
                    if isinstance(tr_text, str) and INTERRUPT_TEXT_MARKER in tr_text:
                        return True
    return False


def _is_real_new_user_turn(
    record: Dict[str, Any],
    manual_companion_parent_uuids: Optional[Set[str]] = None,
) -> bool:
    """Return True if record is a genuine new user turn that closes a started decision window."""
    if record.get("type") != "user":
        return False
    if record.get("isMeta") is True or record.get("turnCompanion") is True:
        return False
    if record.get("isCompactSummary") is True:
        return False
    if _is_interrupted_record(record):
        return False
    if _is_local_command_record(record) or _is_ambiguous_legacy_local_command(
        record, manual_companion_parent_uuids
    ):
        return False

    msg = record.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return bool(content.strip())

    if isinstance(content, list):
        has_real_content = False
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_result":
                continue
            if btype == "text":
                txt = block.get("text")
                if isinstance(txt, str):
                    stripped = txt.strip()
                    if stripped and INTERRUPT_TEXT_MARKER not in stripped:
                        has_real_content = True
            elif btype in ("image", "document", "input_image", "input_file"):
                has_real_content = True
        return has_real_content
    return False


def _is_clean_final_assistant(record: Optional[Dict[str, Any]]) -> bool:
    if record is None:
        return False
    msg = record.get("message")
    if not isinstance(msg, dict):
        return False
    if "stop_reason" in msg:
        if msg["stop_reason"] != "end_turn":
            return False
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list) or not content:
        return False
    has_non_empty_text = False
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "tool_use":
            return False
        if btype == "text" and isinstance(block.get("text"), str) and block["text"].strip():
            has_non_empty_text = True
    return has_non_empty_text


def _record_active_skill(
    active: Dict[str, Dict[str, Any]],
    *,
    rp: str,
    display_path: str,
    fallback_name: str,
    origin: str,
    seq: int,
) -> None:
    existing = active.get(rp)
    if existing is None:
        active[rp] = {
            "rp": rp,
            "display_path": display_path,
            "display_paths": [display_path],
            "fallback_name": fallback_name,
            "origin": origin,
            "last_active_seq": seq,
        }
        return

    # Upgrade auto -> manual; NEVER downgrade manual -> auto.
    if origin == "manual":
        existing["origin"] = "manual"
    existing["last_active_seq"] = seq
    if fallback_name:
        existing["fallback_name"] = fallback_name
    if os.path.basename(display_path) == "SKILL.md":
        existing["display_path"] = display_path
        paths: List[str] = existing["display_paths"]
        if display_path in paths:
            paths.remove(display_path)
        paths.insert(0, display_path)


def _matches_failed_rel_read(
    display_path: str,
    rp: str,
    offered_path: str,
    rel_suffixes: Set[str],
) -> bool:
    if not rel_suffixes:
        return False
    for suffix in rel_suffixes:
        if suffix == "SKILL.md":
            return True
        needle = os.sep + suffix
        if display_path.endswith(needle) or rp.endswith(needle) or offered_path.endswith(needle):
            return True
    return False


def _matches_failed_skill_name(
    state: Dict[str, Any],
    offered_name: str,
    failed_names: Set[str],
) -> bool:
    if not failed_names:
        return False

    def _matches_any(candidates: Set[str]) -> bool:
        for fn in failed_names:
            clean_fn = fn.strip().lstrip("/")
            if clean_fn in candidates:
                return True
            if ":" in clean_fn and clean_fn.rsplit(":", 1)[-1] in candidates:
                return True
        return False

    mem_candidates: Set[str] = set()
    for raw in (
        state.get("fallback_name"),
        offered_name,
        _fallback_name_from_paths(state["display_path"], state["rp"]),
    ):
        if isinstance(raw, str) and raw.strip():
            s = raw.strip().lstrip("/")
            mem_candidates.add(s)
            if ":" in s:
                mem_candidates.add(s.rsplit(":", 1)[-1])

    if _matches_any(mem_candidates):
        return True

    # Only read disk frontmatter if memory names did not match AND target is a regular file
    # (prevents blocking on FIFOs / special files).
    rp = state["rp"]
    if not isinstance(rp, str) or not rp or "\x00" in rp:
        return False
    try:
        if not stat.S_ISREG(os.stat(rp).st_mode):
            return False
    except (OSError, UnicodeError, ValueError):
        return False

    fm_name, _, _ = parse_frontmatter(rp)
    if fm_name and fm_name.strip():
        disk_candidates: Set[str] = set()
        s = fm_name.strip().lstrip("/")
        disk_candidates.add(s)
        if ":" in s:
            disk_candidates.add(s.rsplit(":", 1)[-1])
        return _matches_any(disk_candidates)
    return False


def _has_valid_read_result_content(tr_content: Any) -> bool:
    """Return True if a Read tool_result block without top-level toolUseResult carries non-empty file content."""
    text = extract_text_from_content(tr_content)
    if not isinstance(text, str) or not text.strip():
        return False

    body = SYSTEM_REMINDER_BLOCK_RE.sub("", text).strip()
    if not body:
        lower_text = text.lower()
        return "file has not changed" in lower_text or "file unchanged" in lower_text

    if NUMBERED_READ_LINE_RE.search(body):
        return True

    if "\n" not in body and "\r" not in body and len(body) <= 300 and EMPTY_OR_EOF_READ_RE.fullmatch(body):
        return False

    return True


def _resolve_read_candidate_path(cand_fp: Any, effective_cwd: Optional[str]) -> Optional[str]:
    if not isinstance(cand_fp, str) or not cand_fp.strip() or "\x00" in cand_fp:
        return None
    fp_s = cand_fp.strip()
    if os.path.isabs(fp_s):
        return fp_s if os.path.basename(fp_s) == "SKILL.md" else None
    if effective_cwd is not None:
        raw_joined = os.path.join(effective_cwd, fp_s)
        return raw_joined if os.path.basename(raw_joined) == "SKILL.md" else None
    return None


def _process_record_events(
    record: Dict[str, Any],
    seq: int,
    active: Dict[str, Dict[str, Any]],
    tracker: Dict[str, Any],
    *,
    capture_window: Optional[Dict[str, Any]] = None,
    manual_companion_parent_uuids: Optional[Set[str]] = None,
) -> None:
    """Process structured skill invocation / Read / failure events for one chain record."""
    rec_type = record.get("type")

    if rec_type == "assistant":
        tracker["pending_local_cmd_name"] = None
        if record.get("isApiErrorMessage") is True:
            return
        msg = record.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            rec_cwd = _record_abs_cwd(record)
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tu_id = block.get("id")
                tu_name = block.get("name")
                tu_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                if isinstance(tu_id, str) and tu_id and isinstance(tu_name, str):
                    tracker["tool_uses"][tu_id] = {
                        "name": tu_name,
                        "input": tu_input,
                        "cwd": rec_cwd,
                        "seq": seq,
                    }
        return

    if rec_type == "system" and record.get("subtype") == "local_command":
        cmd_name = _extract_command_name(record)
        if cmd_name is not None:
            tracker["pending_local_cmd_name"] = cmd_name
        return

    if rec_type != "user":
        return

    msg = record.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    is_meta = record.get("isMeta") is True
    is_companion = record.get("turnCompanion") is True
    src_tu_id = record.get("sourceToolUseID")
    has_src_tu_id = isinstance(src_tu_id, str) and bool(src_tu_id)

    # 1. Manual /skill companion message (rowSource == "local" or omitted in 2.1.330).
    if is_meta and is_companion and _has_allowed_manual_row_source(record) and not has_src_tu_id:
        base_dir = extract_base_dir_from_content(content)
        cmd_fallback = tracker.get("pending_local_cmd_name")
        tracker["pending_local_cmd_name"] = None
        if base_dir is not None:
            ident = resolve_skill_identity(os.path.join(base_dir, "SKILL.md"))
            if ident is not None:
                rp, display_path = ident
                fallback_name = cmd_fallback or _fallback_name_from_paths(display_path, rp)
                _record_active_skill(
                    active,
                    rp=rp,
                    display_path=display_path,
                    fallback_name=fallback_name,
                    origin="manual",
                    seq=seq,
                )
                if capture_window is not None:
                    capture_window["reloaded_rps"].add(rp)
        return

    # 2. Model `Skill` tool companion message.
    if is_meta and is_companion and has_src_tu_id:
        tracker["pending_local_cmd_name"] = None
        base_dir = extract_base_dir_from_content(content)
        if base_dir is not None:
            verified = tracker["verified_skill_results"].pop(src_tu_id, None)
            if verified is not None:
                ident = resolve_skill_identity(os.path.join(base_dir, "SKILL.md"))
                if ident is not None:
                    rp, display_path = ident
                    fallback_name = verified["fallback_name"] or _fallback_name_from_paths(display_path, rp)
                    _record_active_skill(
                        active,
                        rp=rp,
                        display_path=display_path,
                        fallback_name=fallback_name,
                        origin="auto",
                        seq=seq,
                    )
                    if capture_window is not None:
                        capture_window["reloaded_rps"].add(rp)
            else:
                tracker["pending_companions"][src_tu_id] = {
                    "base_dir": base_dir,
                    "seq": seq,
                }
        return

    # 3. Optional preceding local <command-name> fallback for manual /skill.
    cmd_name = _extract_command_name(record, manual_companion_parent_uuids)
    if cmd_name is not None:
        tracker["pending_local_cmd_name"] = cmd_name
        return

    # Any non-local-command user record resets pending local command name.
    if not _is_local_command_record(record):
        tracker["pending_local_cmd_name"] = None

    # 4. Tool results (Read & Skill) with multi-block anti-misattribution guard.
    if not isinstance(content, list):
        return
    tr_blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
    if not tr_blocks:
        return

    single_block = len(tr_blocks) == 1
    raw_top_tur = record.get("toolUseResult")
    top_tur_absent = raw_top_tur is None
    top_tur = raw_top_tur if single_block else None
    result_cwd = _record_abs_cwd(record)

    for tr in tr_blocks:
        tu_id = tr.get("tool_use_id")
        if not isinstance(tu_id, str) or not tu_id:
            continue
        tu = tracker["tool_uses"].get(tu_id)
        if tu is None:
            continue

        tu_name = tu["name"]
        tu_input = tu["input"]
        effective_cwd = result_cwd or tu["cwd"]
        is_err = tr.get("is_error") is True

        if tu_name == "Skill":
            tur_dict = top_tur if isinstance(top_tur, dict) else None
            skill_failed = is_err or (
                single_block
                and (
                    (tur_dict is not None and tur_dict.get("success") is not True)
                    or (tur_dict is None and top_tur is not None)
                )
            )
            if skill_failed:
                raw_skill = tu_input.get("skill")
                failed_name: Optional[str] = None
                if isinstance(raw_skill, str) and raw_skill.strip():
                    failed_name = raw_skill.strip().lstrip("/")
                elif tur_dict is not None:
                    cn = tur_dict.get("commandName")
                    if isinstance(cn, str) and cn.strip():
                        failed_name = cn.strip().lstrip("/")
                if capture_window is not None:
                    if failed_name:
                        capture_window["failed_skill_names"].add(failed_name)
                    else:
                        capture_window["ambiguous_failure"] = True
                continue

            # Single-block Skill requires toolUseResult.success is True; multi-block relies on
            # non-error + strict companion(sourceToolUseID == tu_id).
            if single_block and not (tur_dict is not None and tur_dict.get("success") is True):
                continue

            fallback_name = ""
            if tur_dict is not None and isinstance(tur_dict.get("commandName"), str) and tur_dict["commandName"].strip():
                fallback_name = tur_dict["commandName"].strip().lstrip("/")
            elif isinstance(tu_input.get("skill"), str) and tu_input["skill"].strip():
                fallback_name = tu_input["skill"].strip().lstrip("/")

            pending_comp = tracker["pending_companions"].pop(tu_id, None)
            if pending_comp is not None:
                base_dir = pending_comp["base_dir"]
                ident = resolve_skill_identity(os.path.join(base_dir, "SKILL.md"))
                if ident is not None:
                    rp, display_path = ident
                    final_fb = fallback_name or _fallback_name_from_paths(display_path, rp)
                    _record_active_skill(
                        active,
                        rp=rp,
                        display_path=display_path,
                        fallback_name=final_fb,
                        origin="auto",
                        seq=seq,
                    )
                    if capture_window is not None:
                        capture_window["reloaded_rps"].add(rp)
            else:
                tracker["verified_skill_results"][tu_id] = {
                    "fallback_name": fallback_name,
                    "seq": seq,
                }

        elif tu_name == "Read":
            tur_dict = top_tur if isinstance(top_tur, dict) else None
            read_failed = is_err or (
                single_block
                and tur_dict is not None
                and (tur_dict.get("type") == "error" or tur_dict.get("is_error") is True)
            )
            if read_failed:
                if capture_window is not None:
                    raw_fp = tu_input.get("file_path")
                    if isinstance(raw_fp, str) and raw_fp.strip():
                        fp_s = raw_fp.strip()
                        if "\x00" in fp_s:
                            capture_window["ambiguous_failure"] = True
                        elif os.path.isabs(fp_s):
                            if os.path.basename(fp_s) == "SKILL.md":
                                rp_failed = _safe_realpath(fp_s)
                                if rp_failed is not None:
                                    capture_window["failed_read_rps"].add(rp_failed)
                                else:
                                    capture_window["ambiguous_failure"] = True
                        elif effective_cwd is not None:
                            raw_joined = os.path.join(effective_cwd, fp_s)
                            if os.path.basename(raw_joined) == "SKILL.md":
                                rp_failed = _safe_realpath(raw_joined)
                                if rp_failed is not None:
                                    capture_window["failed_read_rps"].add(rp_failed)
                                else:
                                    capture_window["ambiguous_failure"] = True
                        else:
                            # Relative path without record-level abs cwd: NEVER guess os.getcwd().
                            raw_parts = [p for p in re.split(r"[/\\]", fp_s) if p]
                            has_dotdot = ".." in raw_parts
                            norm_rel = os.path.normpath(fp_s)
                            if (raw_parts and raw_parts[-1] == "SKILL.md") or os.path.basename(norm_rel) == "SKILL.md":
                                if (
                                    has_dotdot
                                    or norm_rel == "SKILL.md"
                                    or norm_rel.startswith(".." + os.sep)
                                    or norm_rel == ".."
                                ):
                                    capture_window["ambiguous_failure"] = True
                                else:
                                    capture_window["failed_read_rel_suffixes"].add(norm_rel)
                continue

            resolved_fp: Optional[str] = None

            if top_tur_absent:
                # Subagent transcripts (e.g. Claude Code 2.1.335 agent-<id>.jsonl) omit top-level
                # toolUseResult on Read tool_result records (single- or multi-block). Validate the
                # block's own non-empty content and resolve SKILL.md from the matched tool_use input.
                if _has_valid_read_result_content(tr.get("content")):
                    resolved_fp = _resolve_read_candidate_path(
                        tu_input.get("file_path"), effective_cwd
                    )
            else:
                # Multi-block user record must NOT attribute top-level single toolUseResult to Read.
                if not single_block or tur_dict is None:
                    continue

                tur_type = tur_dict.get("type")

                if tur_type == "text":
                    file_obj = tur_dict.get("file")
                    if isinstance(file_obj, dict):
                        fp = file_obj.get("filePath")
                        num_lines = file_obj.get("numLines")
                        if (
                            isinstance(fp, str)
                            and "\x00" not in fp
                            and os.path.isabs(fp)
                            and os.path.basename(fp) == "SKILL.md"
                            and isinstance(num_lines, int)
                            and not isinstance(num_lines, bool)
                            and num_lines > 0
                        ):
                            resolved_fp = fp
                elif tur_type == "file_unchanged":
                    cand_fp: Optional[str] = None
                    file_obj = tur_dict.get("file")
                    if isinstance(file_obj, dict) and isinstance(file_obj.get("filePath"), str):
                        cand_fp = file_obj["filePath"]
                    elif isinstance(tur_dict.get("filePath"), str):
                        cand_fp = tur_dict["filePath"]
                    elif isinstance(tu_input.get("file_path"), str):
                        cand_fp = tu_input["file_path"]
                    resolved_fp = _resolve_read_candidate_path(cand_fp, effective_cwd)

            if resolved_fp is not None:
                ident = resolve_skill_identity(resolved_fp)
                if ident is not None:
                    rp, display_path = ident
                    fallback_name = _fallback_name_from_paths(display_path, rp)
                    _record_active_skill(
                        active,
                        rp=rp,
                        display_path=display_path,
                        fallback_name=fallback_name,
                        origin="auto",
                        seq=seq,
                    )
                    if capture_window is not None:
                        capture_window["reloaded_rps"].add(rp)


def replay_active_skills(chain: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Split chain by compact_boundary and replay epochs with the dual-branch state machine."""
    epochs: List[List[Tuple[int, Dict[str, Any]]]] = [[]]
    for seq, rec in enumerate(chain):
        if rec.get("type") == "system" and rec.get("subtype") == "compact_boundary":
            epochs.append([])
        else:
            epochs[-1].append((seq, rec))

    manual_companion_parent_uuids = _collect_manual_companion_parent_uuids(chain)

    active: Dict[str, Dict[str, Any]] = {}
    tracker: Dict[str, Any] = {
        "tool_uses": {},
        "verified_skill_results": {},
        "pending_companions": {},
        "pending_local_cmd_name": None,
    }

    for epoch_idx, epoch in enumerate(epochs):
        # Step 1: epoch_0 always replays directly without negative pruning.
        if epoch_idx == 0:
            for seq, rec in epoch:
                _process_record_events(
                    rec,
                    seq,
                    active,
                    tracker,
                    manual_companion_parent_uuids=manual_companion_parent_uuids,
                )
            continue

        # Step 2: epoch_i (i >= 1) — locate last valid v1 marker and native kept set.
        marker_pos: Optional[int] = None
        marker_offered: Optional[List[Dict[str, str]]] = None
        native_kept_rps: Set[str] = set()
        native_resolution_uncertain = False

        for pos, (_, rec) in enumerate(epoch):
            parsed_marker = parse_recovery_marker(rec)
            if parsed_marker is not None:
                marker_pos = pos
                marker_offered = parsed_marker

            invoked_rps, uncertain = extract_invoked_skills_attachment(rec)
            if invoked_rps:
                native_kept_rps.update(invoked_rps)
            if uncertain:
                native_resolution_uncertain = True

        # No marker in this epoch -> replay directly without pruning.
        if marker_pos is None or marker_offered is None:
            for seq, rec in epoch:
                _process_record_events(
                    rec,
                    seq,
                    active,
                    tracker,
                    manual_companion_parent_uuids=manual_companion_parent_uuids,
                )
            continue

        # Determine decision window using `seen_assistant` and evaluate clean completion.
        seen_assistant = False
        window_end_pos = len(epoch)
        window_interrupted = False
        window_boundary_uncertain = False
        last_assistant_is_api_error = False
        last_valid_assistant_rec: Optional[Dict[str, Any]] = None
        window_tool_use_ids: Set[str] = set()
        window_tool_result_ids: Set[str] = set()

        for pos in range(marker_pos + 1, len(epoch)):
            _, rec = epoch[pos]
            if seen_assistant and _is_real_new_user_turn(rec, manual_companion_parent_uuids):
                window_end_pos = pos
                break
            if seen_assistant and _is_ambiguous_legacy_local_command(
                rec, manual_companion_parent_uuids
            ):
                window_boundary_uncertain = True

            if _is_interrupted_record(rec):
                window_interrupted = True

            rec_type = rec.get("type")
            if rec_type == "assistant":
                if rec.get("isApiErrorMessage") is True:
                    last_assistant_is_api_error = True
                else:
                    seen_assistant = True
                    last_assistant_is_api_error = False
                    last_valid_assistant_rec = rec
                    msg = rec.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "tool_use":
                                tid = block.get("id")
                                if isinstance(tid, str) and tid:
                                    window_tool_use_ids.add(tid)
            elif rec_type == "user":
                msg = rec.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            tid = block.get("tool_use_id")
                            if isinstance(tid, str) and tid:
                                window_tool_result_ids.add(tid)

        # Collect full-body native file attachments up to decision window closure.
        for pos in range(0, window_end_pos):
            _, rec = epoch[pos]
            file_rp = extract_file_attachment_skill_rp(rec)
            if file_rp is not None:
                native_kept_rps.add(file_rp)

        dangling_tools = window_tool_use_ids - window_tool_result_ids
        decision_clean = (
            seen_assistant
            and not native_resolution_uncertain
            and not window_interrupted
            and not window_boundary_uncertain
            and not last_assistant_is_api_error
            and not dangling_tools
            and _is_clean_final_assistant(last_valid_assistant_rec)
        )

        # Phase 4a: replay events before & inside decision window (preserving new loads / upgrades).
        window_capture: Dict[str, Any] = {
            "reloaded_rps": set(),
            "failed_read_rps": set(),
            "failed_read_rel_suffixes": set(),
            "failed_skill_names": set(),
            "ambiguous_failure": False,
        }
        for pos in range(0, window_end_pos):
            seq, rec = epoch[pos]
            _process_record_events(
                rec,
                seq,
                active,
                tracker,
                capture_window=window_capture if pos > marker_pos else None,
                manual_companion_parent_uuids=manual_companion_parent_uuids,
            )

        # Phase 4b: dual-branch subtraction ONLY when decision window completed cleanly.
        if decision_clean:
            for item in marker_offered:
                item_rp = _safe_realpath(item["path"])
                if item_rp is None:
                    continue
                # M.offered NEVER fabricates entries that were never loaded in the active chain.
                if item_rp not in active:
                    continue
                # Preserve origin=manual if recorded in M.offered (no downgrade).
                if item["origin"] == "manual":
                    active[item_rp]["origin"] = "manual"

                # Branch B: natively retained (invoked_skills or full-body file attachment).
                if item_rp in native_kept_rps:
                    continue

                # Branch A: natively missing.
                if item_rp in window_capture["reloaded_rps"]:
                    continue

                protected = (
                    window_capture["ambiguous_failure"]
                    or item_rp in window_capture["failed_read_rps"]
                    or _matches_failed_rel_read(
                        active[item_rp]["display_path"],
                        item_rp,
                        item["path"],
                        window_capture["failed_read_rel_suffixes"],
                    )
                    or _matches_failed_skill_name(
                        active[item_rp],
                        item["name"],
                        window_capture["failed_skill_names"],
                    )
                )
                if protected:
                    continue

                del active[item_rp]

        # Phase 4c: replay events after decision window closure through end of epoch.
        for pos in range(window_end_pos, len(epoch)):
            seq, rec = epoch[pos]
            _process_record_events(
                rec,
                seq,
                active,
                tracker,
                manual_companion_parent_uuids=manual_companion_parent_uuids,
            )

    return active


# ---------------------------------------------------------------------------
# Disk Resolution, Unified Sorting & 8,500 UTF-16 Budget Degradation (L0-L4)
# ---------------------------------------------------------------------------


def _select_valid_display_path(state: Dict[str, Any]) -> Optional[str]:
    rp = state["rp"]
    try:
        if _has_nul(rp) or not os.path.isfile(rp):
            return None
    except (OSError, UnicodeError, ValueError):
        return None

    for cand in state.get("display_paths", [state["display_path"]]):
        try:
            if (
                isinstance(cand, str)
                and not _has_nul(cand)
                and os.path.isabs(cand)
                and os.path.basename(cand) == "SKILL.md"
                and os.path.isfile(cand)
                and os.path.realpath(cand) == rp
            ):
                return cand
        except (OSError, UnicodeError, ValueError):
            continue
    return None


def resolve_disk_candidates(active: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    resolved: List[Dict[str, Any]] = []
    for rp, state in active.items():
        display_path = _select_valid_display_path(state)
        if display_path is None:
            continue
        try:
            size_bytes = os.path.getsize(rp)
            # Verify readable before advertising candidate.
            with open(display_path, "rb") as fh:
                fh.read(1)
        except (OSError, UnicodeError, ValueError):
            continue

        fm_name, fm_desc, manual_only = parse_frontmatter(rp)
        likely_truncated = check_likely_truncated(rp, size_bytes)

        final_name = (
            sanitize_inline_text(fm_name)
            if fm_name
            else sanitize_inline_text(state.get("fallback_name") or "")
        )
        if not final_name:
            final_name = sanitize_inline_text(os.path.basename(os.path.dirname(display_path))) or "skill"

        resolved.append(
            {
                "rp": rp,
                "name": final_name,
                "display_path": display_path,
                "origin": state["origin"],
                "manual_only": manual_only,
                "size_bytes": size_bytes,
                "likely_truncated": likely_truncated,
                "description": truncate_description(fm_desc),
                "last_active_seq": state["last_active_seq"],
            }
        )

    resolved.sort(key=_candidate_sort_key)
    return resolved


def _candidate_sort_key(item: Dict[str, Any]) -> Tuple[int, int, str]:
    if item["origin"] == "manual" and item["manual_only"]:
        rank = 0
    elif item["origin"] == "manual":
        rank = 1
    elif item["manual_only"]:
        rank = 2
    else:
        rank = 3
    return (rank, -int(item["last_active_seq"]), item["display_path"])


def _format_candidate_line(item: Dict[str, Any], *, include_description: bool) -> str:
    size_bytes = item["size_bytes"]
    size_kib = size_bytes / 1024.0
    est_tokens = max(1, round(size_bytes / 3))
    parts = [
        f"- `{item['name']}`",
        f"origin: {item['origin']}",
        f"manual-only: {'yes' if item['manual_only'] else 'no'}",
    ]
    if item["likely_truncated"]:
        parts.append("likely-truncated: yes (>20K chars)")
    parts.append(f"size: ~{size_kib:.1f} KiB / ~{est_tokens} tokens")
    raw_path = item["display_path"]
    formatted_path = _format_inline_path(raw_path)
    if _needs_inline_path_escape(raw_path):
        parts.append(f"path (JSON-escaped; raw in header): `{formatted_path}`")
    else:
        parts.append(f"path: `{formatted_path}`")
    if include_description and item["description"]:
        parts.append(item["description"])
    return " | ".join(parts)


def _render_recovery_message(
    items: Sequence[Dict[str, Any]],
    *,
    include_description: bool,
    compact_template: bool,
    omitted_count: int = 0,
) -> str:
    offered = [
        {"name": it["name"], "path": it["display_path"], "origin": it["origin"]}
        for it in items
    ]
    marker_json = (
        json.dumps({"offered": offered}, ensure_ascii=False, separators=(",", ":"))
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    header = f"{MARKER_PREFIX}{marker_json}{MARKER_SUFFIX}"
    body = RECOVERY_BODY_COMPACT if compact_template else RECOVERY_BODY_FULL
    lines = [header, body]
    for it in items:
        lines.append(_format_candidate_line(it, include_description=include_description))
    if omitted_count > 0:
        lines.append(
            f"... ({omitted_count} lower-priority candidate(s) omitted due to context budget)"
        )
    return "\n".join(lines)


def build_budgeted_recovery_message(
    sorted_items: Sequence[Dict[str, Any]],
    *,
    max_budget_utf16: Optional[int] = None,
) -> Optional[str]:
    """Render recovery message with L0 -> L1 -> L2 -> L3 -> L4 budget degradation."""
    if not sorted_items:
        return None
    budget = MAX_BUDGET_UTF16 if max_budget_utf16 is None else max_budget_utf16

    # L0 (full + descriptions), L1 (full without descriptions), L2 (compact without descriptions).
    for include_desc, compact_tpl in ((True, False), (False, False), (False, True)):
        msg = _render_recovery_message(
            sorted_items,
            include_description=include_desc,
            compact_template=compact_tpl,
        )
        if utf16_len(msg) <= budget:
            return msg

    # L3: truncate lowest-priority tail while keeping offered and body strictly 1:1.
    total = len(sorted_items)
    if total > 1:
        lo, hi = 1, total - 1
        best_msg: Optional[str] = None
        while lo <= hi:
            mid = (lo + hi) // 2
            cand_msg = _render_recovery_message(
                sorted_items[:mid],
                include_description=False,
                compact_template=True,
                omitted_count=total - mid,
            )
            if utf16_len(cand_msg) <= budget:
                best_msg = cand_msg
                lo = mid + 1
            else:
                hi = mid - 1
        if best_msg is not None:
            return best_msg

    # L4: even a single highest-priority candidate exceeds budget -> fail-open silently.
    return None


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------


def run(raw_stdin: Union[bytes, str]) -> Dict[str, Any]:
    try:
        raw_text = (
            raw_stdin.decode("utf-8", errors="replace")
            if isinstance(raw_stdin, bytes)
            else raw_stdin
        )
        if not raw_text.strip():
            return {}
        payload = json.loads(raw_text)
        if not isinstance(payload, dict):
            return {}
        if payload.get("hook_event_name") != "SessionStart" or payload.get("source") != "compact":
            return {}

        transcript_path, is_subagent, agent_id = resolve_target_transcript(payload)
        if transcript_path is None:
            return {}

        chain = load_active_chain(
            transcript_path,
            is_subagent=is_subagent,
            agent_id=agent_id,
        )
        if not chain:
            return {}

        active = replay_active_skills(chain)
        if not active:
            return {}

        candidates = resolve_disk_candidates(active)
        if not candidates:
            return {}

        message = build_budgeted_recovery_message(candidates)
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


def main() -> None:
    try:
        emit(run(sys.stdin.buffer.read()))
    except Exception:
        try:
            emit({})
        except Exception:
            pass


if __name__ == "__main__":
    main()
