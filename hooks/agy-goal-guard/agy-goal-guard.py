#!/usr/bin/env python3
"""PreInvocation companion guard for Antigravity CLI (agy) /goal continuations.

Adds a configurable per-turn continuation cap on top of agy's built-in /goal
stop hook without replacing or modifying it:
  1. Soft wrap-up: once built-in /goal blocks reach the configured limit N,
     inject a concise systemMessage asking the model to summarize and close the
     goal cleanly using the completion or cancellation marker.
  2. Hard circuit breaker: if another built-in /goal block occurs in the same
     user turn after the soft wrap-up was already injected, terminate before
     calling the model again to prevent runaway token burn.
  3. Residual goal hint: if a hard stop left the previous /goal active and it
     re-triggers on the user's next non-/goal turn, prompt the model to either
     continue (if the user explicitly asked to) or cancel the leftover goal.

Fail-open by design: unexpected I/O, JSON, or format errors quietly emit {}
and exit 0.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, Optional


ENV_MAX_CONTINUATIONS = "AGY_GOAL_GUARD_MAX_CONTINUATIONS"
DEFAULT_MAX_CONTINUATIONS = 8

MARKER_PREFIX = "<!-- agy-goal-guard:v1 "
MARKER_SUFFIX = " -->"
HARD_ERROR_PREFIX = "[agy-goal-guard] "
VALID_STAGES = frozenset(("soft", "hard", "residual"))

CHUNK_SIZE = 65_536
MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_SCAN_BYTES = 16 * 1024 * 1024
RESIDUAL_PEEK_MAX_STEPS = 16

SYSTEM_WRAPPER_PREFIX_RE = re.compile(
    r"^[ \t]*The following is a <SYSTEM_MESSAGE> not actually sent by the user\.[ \t]+"
    r"It is provided by the system as important information to pay attention to\.[ \t]*\r?\n"
    r"[ \t]*\r?\n"
    r"[ \t]*<SYSTEM_MESSAGE>[ \t]*\r?\n"
)

SDK_INJECT_PREFIX_RE = re.compile(
    r"^[ \t]*The following system message was injected by a PreInvocation hook:[ \t]*\r?\n"
)

BUILTIN_GOAL_STOP_RE = re.compile(
    r"^Stop hook blocked termination: You are still working toward the user's goal\. "
    r"Do not stop until the task is fully complete\.\r?\n"
    r"\r?\n"
    r"Time spent so far: [^\r\n]+\r?\n"
    r"Continuation: #\d+\r?\n"
    r"\r?\n"
    r"Before concluding, verify your work:"
)

USER_META_BOUNDARY_RE = re.compile(r"\r?\n</USER_REQUEST>\r?\n<ADDITIONAL_METADATA>(?:\r?\n|$)")
USER_META_CLOSE_RE = re.compile(r"</ADDITIONAL_METADATA>[ \t]*(?:\r?\n|$)")
USER_GOAL_META_NEEDLE = "/goal is a [Slash Command]:"
USER_REQUEST_GOAL_HEAD_RE = re.compile(
    r"^<USER_REQUEST>\r?\n[ \t]*/goal(?=[ \t\r\n]|$)"
)
BARE_COMPACT_REQUEST_RE = re.compile(
    r"^<USER_REQUEST>\r?\n[ \t]*/compact[ \t]*\r?\n</USER_REQUEST>(?:\r?\n|$)"
)


def emit(response: Dict[str, Any]) -> None:
    payload = (json.dumps(response, ensure_ascii=True) + "\n").encode("utf-8")
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def warn(message: str) -> None:
    try:
        sys.stderr.buffer.write(f"[agy-goal-guard] {message}\n".encode("utf-8", errors="replace"))
        sys.stderr.buffer.flush()
    except Exception:
        pass


def resolve_max_continuations() -> int:
    raw = os.environ.get(ENV_MAX_CONTINUATIONS)
    if raw is None or raw == "":
        return DEFAULT_MAX_CONTINUATIONS
    preview = raw if len(raw) <= 64 else f"{raw[:64]}... ({len(raw)} chars)"
    if not (raw.isascii() and raw.isdigit()):
        warn(
            f"invalid {ENV_MAX_CONTINUATIONS}={preview!r}; "
            f"expected non-negative base-10 integer, falling back to {DEFAULT_MAX_CONTINUATIONS}"
        )
        return DEFAULT_MAX_CONTINUATIONS
    stripped = raw.lstrip("0") or "0"
    try:
        return int(stripped)
    except ValueError:
        warn(
            f"invalid {ENV_MAX_CONTINUATIONS}={preview!r}; "
            f"integer value exceeds conversion limit, falling back to {DEFAULT_MAX_CONTINUATIONS}"
        )
        return DEFAULT_MAX_CONTINUATIONS


def _strip_system_wrapper(content: str) -> Optional[str]:
    match = SYSTEM_WRAPPER_PREFIX_RE.match(content)
    if match is None:
        return None
    return content[match.end() :]


def is_builtin_goal_stop_step(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if obj.get("type") != "SYSTEM_MESSAGE" or obj.get("source") != "SYSTEM":
        return False
    if obj.get("status", "DONE") != "DONE":
        return False
    content = obj.get("content")
    if not isinstance(content, str):
        return False
    body = _strip_system_wrapper(content)
    if body is None:
        return False
    return BUILTIN_GOAL_STOP_RE.match(body) is not None


def _strip_preinvocation_sdk_body(obj: Any) -> Optional[str]:
    if not isinstance(obj, dict):
        return None
    if obj.get("type") != "SYSTEM_MESSAGE" or obj.get("source") != "SYSTEM_SDK":
        return None
    if obj.get("status", "DONE") != "DONE":
        return None
    content = obj.get("content")
    if not isinstance(content, str):
        return None
    body = _strip_system_wrapper(content)
    if body is None:
        return None
    sdk_match = SDK_INJECT_PREFIX_RE.match(body)
    if sdk_match is None:
        return None
    return body[sdk_match.end() :]


def is_preinvocation_sdk_step(obj: Any) -> bool:
    return _strip_preinvocation_sdk_body(obj) is not None


def is_guard_hard_error_step(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if obj.get("type") != "ERROR_MESSAGE" or obj.get("source") != "SYSTEM_SDK":
        return False
    err = obj.get("error")
    return isinstance(err, str) and err.startswith(HARD_ERROR_PREFIX)


def is_checkpoint_step(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and obj.get("type") == "CHECKPOINT"
        and obj.get("source") == "SYSTEM"
        and obj.get("status", "DONE") == "DONE"
    )


def parse_guard_marker(obj: Any) -> Optional[str]:
    sdk_body = _strip_preinvocation_sdk_body(obj)
    if sdk_body is None:
        return None
    first_line = sdk_body.split("\n", 1)[0].rstrip("\r")
    if not (first_line.startswith(MARKER_PREFIX) and first_line.endswith(MARKER_SUFFIX)):
        return None
    stage = first_line[len(MARKER_PREFIX) : -len(MARKER_SUFFIX)].strip()
    return stage if stage in VALID_STAGES else None


def is_explicit_user_input(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and obj.get("type") == "USER_INPUT"
        and obj.get("source") == "USER_EXPLICIT"
    )


def is_bare_compact_user_input(obj: Any) -> bool:
    if not is_explicit_user_input(obj):
        return False
    content = obj.get("content")
    if not isinstance(content, str):
        return False
    return BARE_COMPACT_REQUEST_RE.match(content) is not None


def user_input_starts_goal(obj: Dict[str, Any]) -> Optional[bool]:
    """Return True if user input activates /goal, False if clearly non-/goal, None if unclassifiable."""
    content = obj.get("content")
    if not isinstance(content, str) or not content:
        return None

    # Explicit leading /goal inside <USER_REQUEST> always classifies as a /goal turn,
    # even when trailing metadata is absent or truncated.
    if USER_REQUEST_GOAL_HEAD_RE.match(content):
        return True

    # Search only in the trailing <ADDITIONAL_METADATA> section after </USER_REQUEST>
    # so ordinary user text quoting "/goal is a [Slash Command]:" is not misclassified.
    matches = list(USER_META_BOUNDARY_RE.finditer(content))
    if matches:
        meta_section = content[matches[-1].end() :]
        if USER_GOAL_META_NEEDLE in meta_section:
            return True

    truncated = obj.get("truncated_fields")
    if isinstance(truncated, list) and "content" in truncated:
        return None

    if matches and USER_META_CLOSE_RE.search(content[matches[-1].end() :]):
        return False

    return None


def _step_index_int(obj: Dict[str, Any]) -> Optional[int]:
    val = obj.get("step_index")
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


class _TranscriptReadError(Exception):
    """Raised when a line cannot be safely read or decoded within bounds."""


def iter_reverse_jsonl_objects(path: Path) -> Iterator[Dict[str, Any]]:
    """Yield parsed JSON objects from a JSONL file from EOF backwards.

    Reads from a single opened file descriptor pinned to its initial fstat size,
    bounded by MAX_LINE_BYTES and MAX_SCAN_BYTES. Raises _TranscriptReadError on
    I/O, corrupt/oversized lines, or scan-budget exhaustion so callers fail safely.
    """
    try:
        handle = open(path, "rb")
    except OSError as exc:
        raise _TranscriptReadError(f"failed to open transcript: {exc}") from exc

    with handle:
        try:
            st = os.fstat(handle.fileno())
        except OSError as exc:
            raise _TranscriptReadError(f"failed to stat transcript: {exc}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise _TranscriptReadError("transcript is not a regular file")
        pos = st.st_size
        if pos <= 0:
            return

        scanned = 0
        carry = b""
        while pos > 0:
            if scanned >= MAX_SCAN_BYTES:
                raise _TranscriptReadError("reverse scan byte budget exceeded")
            read_size = min(CHUNK_SIZE, pos, MAX_SCAN_BYTES - scanned)
            pos -= read_size
            try:
                handle.seek(pos)
                chunk = handle.read(read_size)
            except OSError as exc:
                raise _TranscriptReadError(f"failed to read transcript: {exc}") from exc
            if len(chunk) != read_size:
                raise _TranscriptReadError("short read while scanning transcript")
            scanned += read_size

            buf = chunk + carry
            lines = buf.split(b"\n")
            carry = lines[0]
            if len(carry) > MAX_LINE_BYTES:
                raise _TranscriptReadError("line exceeds MAX_LINE_BYTES")

            for raw_line in reversed(lines[1:]):
                if len(raw_line) > MAX_LINE_BYTES:
                    raise _TranscriptReadError("line exceeds MAX_LINE_BYTES")
                stripped = raw_line.strip()
                if not stripped:
                    continue
                yield _parse_json_object(stripped)

        if carry:
            if len(carry) > MAX_LINE_BYTES:
                raise _TranscriptReadError("line exceeds MAX_LINE_BYTES")
            stripped = carry.strip()
            if stripped:
                yield _parse_json_object(stripped)


def _parse_json_object(raw_line: bytes) -> Dict[str, Any]:
    try:
        text = raw_line.decode("utf-8")
        obj = json.loads(text)
    except Exception as exc:
        raise _TranscriptReadError(f"malformed JSONL line: {exc}") from exc
    if not isinstance(obj, dict):
        raise _TranscriptReadError("JSONL line is not a JSON object")
    return obj


def build_soft_wrap_response(
    goal_blocks: int,
    max_cont: int,
    *,
    residual: bool = False,
) -> Dict[str, Any]:
    if residual:
        message = (
            f"{MARKER_PREFIX}soft{MARKER_SUFFIX}\n"
            f"[agy-goal-guard] Local /goal continuation limit reached ({goal_blocks}/{max_cont} in this turn), "
            "and the previous /goal was halted by the local limit and remained active. "
            "Stop starting new work: if the user's latest message was not asking to continue that goal, "
            "cancel the leftover goal immediately; otherwise briefly report completed results and any "
            "remaining blockers or next steps in the user's language. End your final line with ONLY the "
            "appropriate HTML comment marker instructed in the /goal system message above (use the completion "
            "marker if every requirement is verified complete, or the cancellation marker otherwise)."
        )
    else:
        message = (
            f"{MARKER_PREFIX}soft{MARKER_SUFFIX}\n"
            f"[agy-goal-guard] Local /goal continuation limit reached ({goal_blocks}/{max_cont} in this turn). "
            "This applies only to the active goal triggering this reminder: stop starting new work, "
            "briefly report completed results and any remaining blockers or next steps in the user's language, "
            "and end your final line with ONLY the appropriate HTML comment marker instructed in the /goal "
            "system message above (use the completion marker if every requirement is verified complete, "
            "or the cancellation marker if stopping due to this local budget or blocker)."
        )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": message,
                }
            }
        ]
    }


def build_hard_stop_response(goal_blocks: int, max_cont: int) -> Dict[str, Any]:
    marker_msg = (
        f"{MARKER_PREFIX}hard{MARKER_SUFFIX}\n"
        f"[agy-goal-guard] Hard stop triggered at continuation #{goal_blocks} "
        f"(limit {max_cont}) after soft wrap-up did not close the goal."
    )
    user_msg = (
        f"{HARD_ERROR_PREFIX}Stopped this turn after {goal_blocks} /goal continuations "
        f"(limit: {max_cont}; soft wrap-up did not close the goal). "
        "The active /goal may still remain open—tell the agent to cancel the current goal "
        "or start a new /goal if you are moving to another topic."
    )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": marker_msg,
                }
            },
            {
                "errorMessage": {
                    "userMessage": user_msg,
                }
            },
        ],
        "terminationBehavior": "terminate",
    }


def build_residual_hint_response() -> Dict[str, Any]:
    message = (
        f"{MARKER_PREFIX}residual{MARKER_SUFFIX}\n"
        "[agy-goal-guard] Note: the previous /goal was halted by the local continuation limit "
        "and remained active. If the user's latest message explicitly asks to continue that goal "
        "or starts a new /goal, ignore this note and proceed normally; otherwise cancel the leftover "
        "goal by ending your reply with the HTML comment cancellation marker instructed in the /goal "
        "system message above."
    )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": message,
                }
            }
        ]
    }


def evaluate_transcript(path: Path, max_cont: int) -> Dict[str, Any]:
    if max_cont <= 0:
        return {}

    with contextlib.closing(iter_reverse_jsonl_objects(path)) as iterator:
        tail_guard_stage: Optional[str] = None
        saw_tail_hard_error = False
        prev_step_index: Optional[int] = None
        trigger_step: Optional[Dict[str, Any]] = None

        # Phase 1: Inspect the exact tail. Only skip verified PreInvocation SDK
        # system messages (and our own hard-stop ERROR_MESSAGE so re-entry after
        # both hard steps are flushed stays terminated).
        try:
            for obj in iterator:
                si = _step_index_int(obj)
                if si is not None:
                    if prev_step_index is not None and si >= prev_step_index:
                        return {}
                    prev_step_index = si

                if is_guard_hard_error_step(obj) and not saw_tail_hard_error and tail_guard_stage is None:
                    saw_tail_hard_error = True
                    continue

                if is_preinvocation_sdk_step(obj):
                    stage = parse_guard_marker(obj)
                    if stage is not None and tail_guard_stage is None:
                        tail_guard_stage = stage
                    continue

                if is_builtin_goal_stop_step(obj):
                    trigger_step = obj
                    break
                return {}
        except _TranscriptReadError:
            return {}

        if trigger_step is None:
            return {}

        # If our own hard-stop ERROR_MESSAGE was at the tail, it is only a valid
        # hard-stop re-entry if our hard marker immediately preceded it on the
        # same stop-hook step; otherwise fail open.
        if saw_tail_hard_error:
            if tail_guard_stage == "hard":
                return {"terminationBehavior": "terminate"}
            return {}

        # Phase 2: Count built-in /goal stop-hook blocks in the current user turn
        # (back to the latest explicit USER_INPUT). CHECKPOINTs and background
        # wakeup messages do not reset the turn count. Rewound abandoned branches
        # (step_index >= min_active_step_index) are skipped while preserving valid
        # active-branch history prior to the rewind point. Any unreadable line or
        # scan-budget hit before the turn boundary fails open ({}).
        goal_blocks = 1
        prior_soft_in_turn = False
        turn_user_input: Optional[Dict[str, Any]] = None
        min_active_step_index = prev_step_index
        skipping_abandoned = False

        try:
            for obj in iterator:
                si = _step_index_int(obj)
                if si is not None:
                    if min_active_step_index is not None and si >= min_active_step_index:
                        skipping_abandoned = True
                        continue
                    min_active_step_index = si
                    skipping_abandoned = False
                elif skipping_abandoned:
                    continue

                if is_explicit_user_input(obj):
                    turn_user_input = obj
                    break

                if is_builtin_goal_stop_step(obj):
                    goal_blocks += 1
                    continue

                stage = parse_guard_marker(obj)
                if stage == "soft":
                    prior_soft_in_turn = True
                    continue
        except _TranscriptReadError:
            return {}

        # Stage 2 (hard circuit breaker): a built-in /goal block occurred AFTER our
        # soft wrap-up was already injected in this turn (or re-entered on an
        # already-marked hard step). Never downgrade a hard step to soft.
        if prior_soft_in_turn or tail_guard_stage == "hard":
            if tail_guard_stage == "hard":
                return {"terminationBehavior": "terminate"}
            return build_hard_stop_response(goal_blocks, max_cont)

        # Check Stage 0 residual condition (first continuation of a clearly
        # non-/goal user turn immediately after a prior turn that ended in our
        # hard stop, skipping any intervening bare /compact + CHECKPOINT and any
        # rewound abandoned branches). Evaluated before Stage 1 so N=1 can merge
        # the residual guidance into its soft wrap-up without sacrificing the
        # next-step hard breaker.
        residual_hard = False
        if (
            goal_blocks == 1
            and tail_guard_stage is None
            and turn_user_input is not None
            and user_input_starts_goal(turn_user_input) is False
        ):
            active_peeked = 0
            try:
                for obj in iterator:
                    si = _step_index_int(obj)
                    if si is not None:
                        if min_active_step_index is not None and si >= min_active_step_index:
                            skipping_abandoned = True
                            continue
                        min_active_step_index = si
                        skipping_abandoned = False
                    elif skipping_abandoned:
                        continue

                    active_peeked += 1
                    if active_peeked > RESIDUAL_PEEK_MAX_STEPS:
                        break

                    if parse_guard_marker(obj) == "hard":
                        residual_hard = True
                        break
                    if is_guard_hard_error_step(obj):
                        continue
                    if is_checkpoint_step(obj) or is_bare_compact_user_input(obj):
                        continue
                    if is_preinvocation_sdk_step(obj):
                        continue
                    break
            except _TranscriptReadError:
                residual_hard = False

        # Stage 1 (graceful soft wrap-up): reached or exceeded configured cap N.
        if goal_blocks >= max_cont:
            if tail_guard_stage == "soft":
                return {}
            return build_soft_wrap_response(goal_blocks, max_cont, residual=residual_hard)

        # Stage 0 (residual goal recovery): under cap N on a non-/goal follow-up.
        if residual_hard:
            return build_residual_hint_response()

        return {}


def _coerce_fs_path(raw: str) -> str:
    """Convert UTF-8 JSON path strings to surrogate-escaped str on ASCII POSIX locales."""
    if os.name == "nt":
        return raw
    try:
        os.fsencode(raw)
        return raw
    except UnicodeEncodeError:
        return os.fsdecode(raw.encode("utf-8", errors="surrogateescape"))


def resolve_transcript_path(payload: Dict[str, Any]) -> Optional[Path]:
    raw = payload.get("transcriptPath")
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    expanded = os.path.expanduser(raw.strip())
    path = Path(_coerce_fs_path(expanded))
    try:
        if not path.is_file():
            return None
    except OSError:
        return None
    return path


def main() -> None:
    max_cont = resolve_max_continuations()
    if max_cont <= 0:
        emit({})
        return

    raw_bytes = sys.stdin.buffer.read()
    if not raw_bytes or not raw_bytes.strip():
        emit({})
        return

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        emit({})
        return

    if not isinstance(payload, dict):
        emit({})
        return

    hook_event = payload.get("hookEventName")
    if hook_event is not None and hook_event != "PreInvocation":
        emit({})
        return

    transcript_path = resolve_transcript_path(payload)
    if transcript_path is None:
        emit({})
        return

    response = evaluate_transcript(transcript_path, max_cont)
    emit(response)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        try:
            emit({})
        except Exception:
            pass
