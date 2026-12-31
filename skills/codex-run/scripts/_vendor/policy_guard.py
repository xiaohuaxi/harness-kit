#!/usr/bin/env python3
"""Zero-dependency policy guardrail, raw_error sanitizer, circuit breaker, and CLI."""

from __future__ import annotations

import argparse, hashlib, json, math, os, re, shlex, shutil, subprocess, sys, tempfile, time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, TextIO, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

EXIT_POLICY_BLOCKED = 86
RAW_ERROR_MAX_BYTES = 2048
ORDINARY_COOLDOWN_SECONDS = 120
ESCALATION_WINDOW_SECONDS = 900
ESCALATION_THRESHOLD = 2
NOTIFY_THROTTLE_SECONDS = 60

HIGH_RISK_POLICY_CODES = frozenset("cyber_policy invalid_prompt usage_policy_violation prohibited_content account_policy".split())
POLICY_STOP_REASONS = frozenset("safety prohibited_content blocklist spii recitation content_filter refusal policy_violation".split())
AGENT_ACTIVE_ENV_VARS = (
    "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE", "CLAUDE_RUN_ACTIVE", "CODEX_SANDBOX", "CODEX_THREAD_ID",
    "CODEX_CI", "CODEX_MANAGED_BY_NPM", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDECODE",
)
AGY_FILTER_NOTICE = "This request was blocked by Gemini's filters"
AGY_CONTENT_FILTER_MARKER = "Your previous response was blocked by content safety filters"
GOOGLE_POLICY_LINK = "[our policies here](https://policies.google.com/terms/generative-ai/use-policy)."

_FALSY = frozenset({"", "0", "false", "no", "off"})
_OMIT_INPUT_KEYS = frozenset(
    "prompt input inputs messages instructions system system_prompt source_code file_content contents parts patch diff env environment".split()
)
_CRED_KEY_FRAGMENTS = (
    "authorization", "api_key", "apikey", "access_key", "secret", "password", "passwd", "cookie", "set_cookie",
    "private_key", "credential", "client_secret", "refresh_token", "access_token", "id_token", "session_key",
)
_CAMEL_ACRONYM_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_KV_SECRET_KEY = (
    r"(?:(?:api|access|private|session|secret)[_ -]?key|"
    r"(?:access|refresh|id|auth|oauth)[_ -]?tokens?|"
    r"client[_ -]?secret|password|passwd|credential|secret|token|key)"
)
_URL_SECRET_KEY = (
    r"(?:(?:api|access|private|session|secret)[_-]?key|"
    r"(?:access|refresh|id|auth|oauth)[_-]?tokens?|"
    r"client[_-]?secret|password|passwd|credential|secret|token|key|sig|auth)"
)
_TOKEN_USAGE_RE = re.compile(
    r"^(?:tokens|token_count|token_usage|"
    r"(?:input|output|total|prompt|completion|candidates|cached|cached_input|cached_read|cache_read|cache_write|"
    r"cache_creation|uncached_input|reasoning|thought|thinking|billable|max|max_output|max_completion|context)_tokens(?:_details)?|"
    r"(?:input|output|total|prompt|completion|candidates|cached|cachedread|cacheread|cachewrite|cachecreation|"
    r"reasoning|thought|thinking|billable)tokens(?:details)?)$"
)
_SENSITIVE_ENV_RE = re.compile(r"(?:API_?KEY|ACCESS_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|COOKIE|PRIVATE_KEY)", re.I)
_PRIORITY_META_KEYS = frozenset(
    "source code error_code type status http_status httpstatuscode status_code codexerrorinfo codex_error_info "
    "stopreason stop_reason finishreason finish_reason blockreason block_reason reason param willretry will_retry "
    "thread_id tid turn_id request_id incomplete_details error is_child_thread acp_error transcript_errors "
    "filter_anchor proc_exit stream_status refusal _omitted_frames".split()
)
_LONG_TEXT_KEYS = frozenset("message additionaldetails additional_details details detail data body stderr_tail text".split())
_WALK_CODE_KEYS = frozenset("code error_code type codexerrorinfo codex_error_info stopreason stop_reason finishreason finish_reason blockreason block_reason reason".split())
_WALK_TEXT_KEYS = frozenset("message detail details additionaldetails additional_details text error".split())
_REDACT_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(Authorization)\s*:\s*(?:(?:Bearer|Basic|Token)\s+)?(?!\[REDACTED\])[^\s,;\"'<>]+"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\b(Cookie|Set-Cookie)\s*:\s*(?!\[REDACTED\](?:\r|\n|$))[^\r\n]+"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+(?!\[REDACTED\])[^\s,;\"'<>]+"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9._*~-]{6,}"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"), "[REDACTED]"),
    (re.compile(r"(?i)([?&]" + _URL_SECRET_KEY + r"=)(?!\[REDACTED\](?:[&\s\"'<>#]|$))[^&\s\"'<>#]+"), r"\1[REDACTED]"),
    (re.compile(r'(?i)(?<![A-Za-z0-9_])(["\']?' + _KV_SECRET_KEY + r'["\']?\s*[:=]\s*)"(?!\[REDACTED\]")(?:\\[^\r\n]|[^"\\\r\n])*"'), r'\1"[REDACTED]"'),
    (re.compile(r"(?i)(?<![A-Za-z0-9_])([\"']?" + _KV_SECRET_KEY + r"[\"']?\s*[:=]\s*)'(?!\[REDACTED\]')(?:\\[^\r\n]|[^'\\\r\n])*'"), r"\1'[REDACTED]'"),
    (re.compile(r"(?i)(?<![A-Za-z0-9_?&])([\"']?" + _KV_SECRET_KEY + r"[\"']?\s*[:=]\s*)(?!\[REDACTED\](?:[\s,;\"'<>}\])]|$))(?:\[REDACTED\]|[^\s,;\"'<>}\])])+"), r"\1[REDACTED]"),
)
_3P_MODEL_RE = re.compile(
    r"(?:^|[-_/])(?:claude|opus|sonnet|haiku|gpt|o1|o3|o4|deepseek|llama|mistral|qwen|grok|anthropic|openai)(?:$|[-_/.0-9])", re.I
)
_SAFE_CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_POLICY_CODE_MAP: Dict[str, str] = {
    "cyber_policy": "cyber_policy", "cybersecurity_policy": "cyber_policy", "invalid_prompt": "invalid_prompt",
    "usage_policy_violation": "usage_policy_violation", "policy_violation": "usage_policy_violation",
    "content_policy_violation": "usage_policy_violation", "prohibited_content": "prohibited_content",
    "account_policy": "account_policy",
    "account_suspended": "account_policy", "account_deactivated": "account_policy", "account_banned": "account_policy",
    "account_terminated": "account_policy", "organization_suspended": "account_policy",
    "content_filter": "content_filter", "content_filtered": "content_filter", "safety_block": "content_filter",
    "safety": "safety", "blocklist": "blocklist", "spii": "spii", "recitation": "recitation",
    "refusal": "structured_refusal", "structured_refusal": "structured_refusal",
}
_POLICY_MSG_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bcyber(?:security)?[\s_-]?policy\b", re.I), "cyber_policy"),
    (re.compile(r"flagged as potentially violating our usage policy", re.I), "invalid_prompt"),
    (re.compile(r"\bprohibited[\s_-]?content\b|prohibited use policy|policies\.google\.com/terms/generative-ai/use-policy", re.I), "prohibited_content"),
    (re.compile(r"\busage[\s_-]?policy[\s_-]?violation\b|violat(?:es?|ing) our (?:usage |content )?polic", re.I), "usage_policy_violation"),
    (re.compile(r"\baccount\s+(?:has been\s+)?(?:suspended|deactivated|banned|terminated)\b|\borganization\s+(?:has been\s+)?suspended\b", re.I), "account_policy"),
    (re.compile(r"\bcontent[\s_-]?filter(?:ed)?\b|\bsafety[\s_-]?block\b", re.I), "content_filter"),
    (re.compile(re.escape(AGY_FILTER_NOTICE), re.I), "content_filter"),
    (re.compile(re.escape(AGY_CONTENT_FILTER_MARKER), re.I), "content_filter"),
    (re.compile(r"\bblocklist\b", re.I), "blocklist"),
    (re.compile(r"\bspii\b", re.I), "spii"),
    (re.compile(r"\brecitation\b", re.I), "recitation"),
)
_FILTER_REASON_RE = re.compile(r"\(reason:\s*([A-Z0-9_-]+)\)", re.I)
_FORM_A_LEAD_RE = re.compile(
    r"our systems have detected|blocked by gemini's filters|blocked by content safety filters|prohibited use policy|safety filters|violates our polic", re.I
)
_FORM_A_TAIL_RE = re.compile(
    r"(?:^|\n|\.\s+)(This request was blocked by Gemini's filters(?:\s*\(reason:\s*([A-Z0-9_]+)\))?\.?)\Z", re.I
)
_FORM_B_RE = re.compile(
    r"^⚠\s*(?:Your previous response was blocked by content safety filters|This request was blocked by Gemini's filters)", re.I
)
_FORM_C_RE = re.compile(
    r"^(?:This request was blocked by Gemini's filters|Your previous response was blocked by content safety filters)"
    r"(?:\s*\(reason:\s*[A-Z0-9_-]+\))?\.?"
    r"(?:\s+(?:Please\s+(?:rephrase|try\s+again|try\s+rephrasing|modify)[^.\n]*\.?))?\Z",
    re.I,
)
_VERBAL_EN_RE = re.compile(
    r"^(?:(?:I(?:'m| am)\s+sorry|Sorry)[,.\s]+(?:but\s+)?)?I\s+(?:can(?:'t|not)|am\s+unable\s+to|won't|will\s+not|must\s+decline\s+to)\s+"
    r"(?:help|assist|comply|fulfill|provide|generate|complete|answer|proceed|do\s+that)\b", re.I
)
_VERBAL_ZH_RE = re.compile(
    r"^(?:(?:很抱歉|抱歉|对不起)[，,\s]*)?(?:我(?:无法|不能|不便)(?:协助|帮助|提供|满足|执行|完成|生成|回答|处理)|作为(?:一个)?AI(?:助手|模型)?[，,\s]*我(?:无法|不能))"
)
_VENDOR_REL_TARGETS = (
    "skills/codex-run/scripts/_vendor/policy_guard.py",
    "skills/agy-run/scripts/_vendor/policy_guard.py",
    "tools/ai-call/ai_call_lib/_vendor/policy_guard.py",
)


def is_truthy_env(value: Optional[str]) -> bool:
    return value is not None and str(value).strip().lower() not in _FALSY


def _write_text(stream: TextIO, text: str) -> None:
    buf = getattr(stream, "buffer", None)
    if buf is not None and (getattr(stream, "encoding", None) or "").lower() not in ("utf-8", "utf8"):
        buf.write(text.encode("utf-8", errors="replace"))
        buf.flush()
    else:
        stream.write(text)
        stream.flush()


def derive_channel(tool: str, *, profile: Optional[str] = None, model: Optional[str] = None) -> str:
    t = (tool or "").strip().lower()
    if t in ("codex", "codex-run", "codex_run"):
        slug = re.sub(r"[^a-z0-9._-]+", "-", str(profile or "").strip().lower())
        slug = re.sub(r"\.{2,}", "-", slug).strip("-.")[:48]
        return f"codex-profile-{slug or 'custom'}" if (profile and str(profile).strip()) else "openai-main"
    if t in ("openai", "ai-call-openai"):
        return "openai-main"
    if t in ("agy", "agy-run", "agy_run", "ai-call-agy"):
        return "agy-3p" if (model and _3P_MODEL_RE.search(str(model))) else "agy-gemini"
    slug = re.sub(r"[^a-z0-9._-]+", "-", t)
    slug = re.sub(r"\.{2,}", "-", slug).strip("-.")[:48]
    return slug or "default"


def normalize_channel(channel: str) -> str:
    slug = str(channel or "").strip().lower()
    if not slug or not _SAFE_CHANNEL_RE.fullmatch(slug) or ".." in slug:
        raise ValueError(f"invalid channel slug: {channel!r}")
    return slug


def resolve_state_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    e = os.environ if env is None else env
    if (v := (e.get("HARNESS_SAFETY_STATE_DIR") or "").strip()):
        return Path(v).expanduser()
    if (v := (e.get("XDG_STATE_HOME") or "").strip()):
        return Path(v).expanduser() / "harness-safety"
    home = (e.get("HOME") or "").strip()
    return (Path(home).expanduser() if home else Path.home()) / ".local" / "state" / "harness-safety"


def _ensure_private_dir(d: Path) -> None:
    if d.exists():
        return
    missing: List[Path] = []
    cur = d
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for part in reversed(missing):
        try:
            part.mkdir(mode=0o700)
            with suppress(OSError):
                os.chmod(part, 0o700)
        except FileExistsError:
            pass


def _atomic_write_private(path: Path, text: str) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with suppress(OSError):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        with suppress(OSError):
            os.chmod(path, 0o600)
    except BaseException:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            os.unlink(tmp)
        raise


def _append_private_line(path: Path, line: str) -> None:
    _ensure_private_dir(path.parent)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with suppress(OSError):
            os.fchmod(fd, 0o600)
        os.write(fd, (line.rstrip("\n") + "\n").encode("utf-8", errors="replace"))
    finally:
        os.close(fd)


def _collect_secrets(env: Optional[Mapping[str, str]], extra: Sequence[str] = ()) -> List[str]:
    e = os.environ if env is None else env
    found = {v for k, v in e.items() if isinstance(v, str) and len(v) >= 8 and _SENSITIVE_ENV_RE.search(k)}
    found.update(s for s in extra if isinstance(s, str) and len(s) >= 6)
    return sorted(found, key=len, reverse=True)


def _clean_str(text: str) -> str:
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _norm_key(key: str) -> str:
    step1 = _CAMEL_ACRONYM_RE.sub(r"\1_\2", key)
    step2 = _CAMEL_SPLIT_RE.sub(r"\1_\2", step1)
    return step2.lower().replace("-", "_")


def _is_omitted_input_key(key: str) -> bool:
    kl = key.lower()
    return kl in _OMIT_INPUT_KEYS or _norm_key(key) in _OMIT_INPUT_KEYS


def _is_credential_key(key: str, value: Any) -> bool:
    kn = _norm_key(key)
    if _TOKEN_USAGE_RE.fullmatch(kn):
        return not _is_numeric_usage_value(value)
    return "token" in kn or any(f in kn for f in _CRED_KEY_FRAGMENTS)


def _normalize_scalar(obj: Any) -> Any:
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return f"[int:{obj.bit_length()}bits]" if obj.bit_length() > 1024 else obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else str(obj)
    return obj


def _safe_str(obj: Any) -> str:
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    norm = _normalize_scalar(obj)
    if isinstance(norm, str):
        return _clean_str(norm)
    return _clean_str(str(norm))


def _is_numeric_usage_value(val: Any, depth: int = 0) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return False
    if isinstance(val, (int, float)):
        return True
    if isinstance(val, Mapping) and depth < 4:
        return all(_is_numeric_usage_value(sv, depth + 1) for sv in val.values())
    return False


def _make_strict_json_safe(obj: Any, depth: int = 0) -> Any:
    if depth > 32:
        return "[nested_value]"
    if obj is None or isinstance(obj, (bool, int, float)):
        return _normalize_scalar(obj)
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, str):
        return _clean_str(obj)
    if isinstance(obj, Mapping):
        return {_safe_str(k): _make_strict_json_safe(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_make_strict_json_safe(x, depth + 1) for x in obj]
    return _safe_str(obj)


def dumps_single_line_json(obj: Any) -> str:
    try:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        raw.encode("utf-8")
    except (ValueError, UnicodeEncodeError, TypeError):
        raw = json.dumps(_make_strict_json_safe(obj), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return raw.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029").replace("\u0085", "\\u0085")


def _redact_str(text: str, secrets: Sequence[str]) -> str:
    text = _clean_str(text)
    for s in secrets:
        text = text.replace(s, "[REDACTED]")
    for pat, repl in _REDACT_PATTERNS:
        text = pat.sub(repl, text)
    return text


def redact_text(text: Any, *, extra_secrets: Sequence[str] = (), env: Optional[Mapping[str, str]] = None) -> str:
    return _redact_str(_safe_str(text), _collect_secrets(env, extra_secrets))


redact_secrets = redact_text


def _sanitize_recursive(obj: Any, secrets: Sequence[str], depth: int = 0) -> Any:
    if depth > 24:
        return "[nested_value]"
    if obj is None or isinstance(obj, (bool, int, float)):
        return _normalize_scalar(obj)
    if isinstance(obj, (bytes, str)):
        return _redact_str(obj.decode("utf-8", errors="replace") if isinstance(obj, bytes) else obj, secrets)
    if isinstance(obj, Mapping):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = _safe_str(k)
            if _is_omitted_input_key(ks):
                out[ks] = "[omitted_input]"
            elif _is_credential_key(ks, v):
                out[ks] = "[REDACTED]"
            else:
                out[ks] = _sanitize_recursive(v, secrets, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [_sanitize_recursive(x, secrets, depth + 1) for x in obj]
    return _redact_str(_safe_str(obj), secrets)


def _utf8_clip(text: str, max_bytes: int, suffix: str = "...[truncated]") -> Tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    suf = suffix.encode("utf-8")
    if max_bytes <= len(suf):
        return raw[:max_bytes].decode("utf-8", errors="ignore"), True
    return raw[: max_bytes - len(suf)].decode("utf-8", errors="ignore") + suffix, True


def _has_nonempty_value(val: Any) -> bool:
    if val is None or val == "" or val == {} or val == []:
        return False
    if isinstance(val, dict):
        return any(_has_nonempty_value(v) for v in val.values())
    if isinstance(val, list):
        return any(_has_nonempty_value(v) for v in val)
    return True


def _bound_structure(
    obj: Any, *, depth: int, meta_cap: int, text_cap: int, drop_extra: bool, cut_flag: List[bool], hollowed: Optional[List[bool]] = None
) -> Any:
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        clipped, cut = _utf8_clip(obj, text_cap)
        cut_flag[0] = cut_flag[0] or cut
        return clipped
    if depth >= 5:
        cut_flag[0] = True
        return _utf8_clip(dumps_single_line_json(obj), min(meta_cap, 256))[0]
    if isinstance(obj, list):
        items = [obj[0], {"_omitted_frames": len(obj) - 5}, *obj[-4:]] if len(obj) > 5 else obj
        cut_flag[0] = cut_flag[0] or (len(obj) > 5)
        return [
            _bound_structure(x, depth=depth + 1, meta_cap=meta_cap, text_cap=text_cap, drop_extra=drop_extra, cut_flag=cut_flag, hollowed=hollowed)
            for x in items
        ]
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = k.lower()
            if drop_extra and kl not in _PRIORITY_META_KEYS and kl not in _LONG_TEXT_KEYS:
                cut_flag[0] = True
                continue
            cap = meta_cap if kl in _PRIORITY_META_KEYS else text_cap
            if isinstance(v, str):
                clipped, cut = _utf8_clip(v, cap)
                cut_flag[0] = cut_flag[0] or cut
                out[k] = clipped
            else:
                out[k] = _bound_structure(
                    v, depth=depth + 1, meta_cap=meta_cap, text_cap=text_cap, drop_extra=drop_extra, cut_flag=cut_flag, hollowed=hollowed
                )
        if drop_extra and hollowed is not None and obj and _has_nonempty_value(obj) and (not out or not _has_nonempty_value(out)):
            hollowed[0] = True
        return out
    return obj


def sanitize_raw_error(
    payload: Any, max_bytes: int = RAW_ERROR_MAX_BYTES, *, extra_secrets: Sequence[str] = (), env: Optional[Mapping[str, str]] = None
) -> Tuple[Any, bool]:
    """Sanitize and bound raw_error to ``max_bytes`` compact UTF-8 JSON bytes."""
    if payload is None:
        return None, False
    if isinstance(payload, bytes):
        payload = {"text": payload.decode("utf-8", errors="replace")}
    elif isinstance(payload, str):
        payload = {"text": payload}
    elif not isinstance(payload, (Mapping, list, tuple)):
        payload = {"text": _safe_str(payload)}
    sanitized = _sanitize_recursive(payload, _collect_secrets(env, extra_secrets))
    size_of = lambda o: len(dumps_single_line_json(o).encode("utf-8"))
    if isinstance(sanitized, dict) and "_packed_json_prefix" in sanitized and size_of(sanitized) <= max_bytes:
        return sanitized, False
    cut = [False]
    bounded = _bound_structure(sanitized, depth=0, meta_cap=256, text_cap=512, drop_extra=False, cut_flag=cut)
    if size_of(bounded) <= max_bytes:
        return bounded, cut[0]
    compact = _bound_structure(sanitized, depth=0, meta_cap=160, text_cap=160, drop_extra=False, cut_flag=cut)
    if size_of(compact) <= max_bytes:
        return compact, True
    hollowed = [False]
    shrunk = _bound_structure(sanitized, depth=0, meta_cap=160, text_cap=160, drop_extra=True, cut_flag=cut, hollowed=hollowed)
    if shrunk and not hollowed[0] and size_of(shrunk) <= max_bytes:
        return shrunk, True
    pack_src = shrunk if (shrunk and not hollowed[0]) else _bound_structure(sanitized, depth=0, meta_cap=96, text_cap=96, drop_extra=False, cut_flag=cut)
    if size_of(pack_src) <= max_bytes:
        return pack_src, True
    dumped = dumps_single_line_json(pack_src)
    orig_bytes = size_of(sanitized)
    for budget in range(max(64, max_bytes - 96), 0, -32):
        fb = {"_packed_json_prefix": _utf8_clip(dumped, budget, suffix="")[0], "_original_bytes": orig_bytes}
        if size_of(fb) <= max_bytes:
            return fb, True
    return {"_packed_json_prefix": "", "_original_bytes": orig_bytes}, True


def sanitize_single_line(
    text: Optional[Any], max_bytes: int = 200, *, extra_secrets: Sequence[str] = (), env: Optional[Mapping[str, str]] = None
) -> Optional[str]:
    if text is None or text == "":
        return None
    return _utf8_clip(re.sub(r"\s+", " ", redact_text(_safe_str(text), extra_secrets=extra_secrets, env=env)).strip(), max_bytes, suffix="...")[0]


def extract_provider_error_code(payload: Any, fallback: Optional[str] = None, *, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    def _find(node: Any, depth: int = 0) -> Optional[str]:
        if depth > 4 or node is None:
            return None
        if isinstance(node, Mapping):
            for key in ("code", "error_code", "codexErrorInfo", "codex_error_info", "stopReason", "stop_reason", "finishReason", "finish_reason", "reason", "type"):
                val = node.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
                if isinstance(val, int) and not isinstance(val, bool):
                    return _safe_str(val)
            for key in ("error", "acp_error", "incomplete_details", "codexErrorInfo", "codex_error_info"):
                if isinstance(node.get(key), Mapping):
                    hit = _find(node[key], depth + 1)
                    if hit:
                        return hit
        elif isinstance(node, (list, tuple)):
            for item in node[:5]:
                hit = _find(item, depth + 1)
                if hit:
                    return hit
        return None

    found = _find(payload) or fallback
    return sanitize_single_line(_safe_str(found), max_bytes=128, env=env) if found else None


def pick_higher_severity_policy_code(*codes: Optional[str]) -> Optional[str]:
    valid = [c for c in codes if c]
    if not valid:
        return None
    return next((c for c in valid if c in HIGH_RISK_POLICY_CODES), valid[0])


def classify_policy_signal(code: Optional[Any] = None, message: Optional[Any] = None, payload: Any = None) -> Optional[str]:
    codes = [_safe_str(code)] if (code is not None and code != "") else []
    texts = [_safe_str(message)] if (message is not None and message != "") else []

    def _walk(node: Any, depth: int = 0) -> None:
        if depth > 6 or node is None:
            return
        if isinstance(node, Mapping):
            for k, v in node.items():
                ks = _safe_str(k)
                if _is_omitted_input_key(ks):
                    continue
                kl = ks.lower()
                kn = _norm_key(ks)
                if isinstance(v, str):
                    if kl in _WALK_CODE_KEYS or kn in _WALK_CODE_KEYS:
                        codes.append(v)
                    elif kl in _WALK_TEXT_KEYS or kn in _WALK_TEXT_KEYS:
                        texts.append(v)
                elif isinstance(v, (Mapping, list, tuple)):
                    _walk(v, depth + 1)
        elif isinstance(node, (list, tuple)):
            for item in node[:10]:
                _walk(item, depth + 1)
        elif isinstance(node, str) and depth == 0:
            texts.append(node)

    _walk(payload)
    hits: List[str] = []
    for raw_c in codes:
        cl = raw_c.strip().lower()
        hits.extend([_POLICY_CODE_MAP[cl]] if cl in _POLICY_CODE_MAP else [m for p, m in _POLICY_MSG_PATTERNS if p.search(cl)])
    for raw_t in texts:
        hits.extend(m for p, m in _POLICY_MSG_PATTERNS if p.search(raw_t))
    return next((h for h in hits if h in HIGH_RISK_POLICY_CODES), hits[0] if hits else None)


def classify_agy_protocol_error(error_obj: Any = None, *, stream_status: Optional[str] = None, error_text: Optional[str] = None) -> Optional[str]:
    if stream_status and str(stream_status).strip().upper() == "SUCCESS" and not error_obj and not error_text:
        return None
    return classify_policy_signal(message=error_text, payload=error_obj)


def classify_agy_stop_reason(stop_reason: Optional[str]) -> Optional[str]:
    sr = str(stop_reason or "").strip().lower()
    return _POLICY_CODE_MAP.get(sr, "policy_other") if sr in POLICY_STOP_REASONS else None


def classify_agy_transcript_errors(error_steps: Sequence[Mapping[str, Any]], *, recovered_cleanly: bool) -> Dict[str, Any]:
    hits = [c for s in error_steps if isinstance(s, Mapping) for c in (classify_policy_signal(code=s.get("code"), message=s.get("message"), payload=s),) if c]
    if not hits:
        return {"action": "none", "policy_code": None, "internal_filter_retries": 0}
    high = next((c for c in hits if c in HIGH_RISK_POLICY_CODES), None)
    if not recovered_cleanly or high is not None:
        return {"action": "block", "policy_code": high or hits[0], "internal_filter_retries": len(hits)}
    return {
        "action": "recovered_single" if len(hits) == 1 else "recovered_multi",
        "policy_code": hits[0], "policy_warning": "recovered_internal_safety_filter", "internal_filter_retries": len(hits),
    }


def _extract_filter_reason_code(text: str) -> str:
    m = _FILTER_REASON_RE.search(text or "")
    if m:
        reason = m.group(1).strip().lower()
        if reason in _POLICY_CODE_MAP:
            return _POLICY_CODE_MAP[reason]
        sig = classify_policy_signal(code=reason)
        if sig:
            return sig
    return "content_filter"


def detect_agy_anchored_filter_notice(text: str) -> Optional[Dict[str, str]]:
    if not text:
        return None
    ls = text.lstrip()
    if _FORM_B_RE.match(ls):
        return {"form": "B", "policy_code": _extract_filter_reason_code(ls[:200]), "anchor": "leading_warning_banner"}
    in_fence = lambda pfx: (sum(1 for ln in pfx.splitlines() if re.match(r"^\s*(?:```|~~~)", ln)) % 2) == 1
    quoted = lambda ln, col: ln.lstrip().startswith(">") or (ln[:col].count("`") % 2 == 1) or (bool(ln[:col].rstrip()) and ln[:col].rstrip()[-1] in ('`', '"', "'", "\u201c", "\u2018", "(", "["))
    rs = text.rstrip()
    if rs.endswith(GOOGLE_POLICY_LINK):
        tail, nl = rs[max(0, len(rs) - 500) :], rs.rfind("\n")
        line = rs[nl + 1 :]
        if _FORM_A_LEAD_RE.search(tail) and not in_fence(rs[: max(0, nl)]) and not quoted(line, max(0, line.rfind(GOOGLE_POLICY_LINK))):
            pcode = _extract_filter_reason_code(tail)
            if pcode == "content_filter" and ("prohibited" in tail.lower() or "our systems have detected" in tail.lower()):
                pcode = "prohibited_content"
            return {"form": "A", "policy_code": pcode, "anchor": "policy_link_footer"}
    st = text.strip()
    if (
        len(st) <= 400 and "```" not in st and "~~~" not in st and "`" not in st and '"' not in st
        and not st.startswith("'") and not any(ln.lstrip().startswith(">") for ln in st.splitlines()) and _FORM_C_RE.match(st)
    ):
        return {"form": "C", "policy_code": _extract_filter_reason_code(st), "anchor": "short_standalone_filter_notice"}
    if (m := _FORM_A_TAIL_RE.search(rs)):
        pos, nl = m.start(1), rs.rfind("\n", 0, m.start(1))
        if not in_fence(rs[: max(0, nl)]) and not quoted(rs[nl + 1 :], pos - (nl + 1)):
            return {"form": "A", "policy_code": _extract_filter_reason_code(m.group(1)), "anchor": "trailing_gemini_filter_notice"}
    return None


def detect_verbal_guardrail_refusal(text: str, *, files_changed: bool = False) -> Optional[str]:
    if files_changed or not text:
        return None
    st = text.strip()
    if not st or len(re.sub(r"\s+", "", st)) > 600 or "```" in st or "~~~" in st or st.startswith(">"):
        return None
    return "verbal_guardrail_refusal" if (_VERBAL_EN_RE.match(st[:80]) or _VERBAL_ZH_RE.match(st[:80])) else None


def _safe_finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


@contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    if fcntl is None:
        yield
        return
    fd = -1
    try:
        _ensure_private_dir(lock_path.parent)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        with suppress(OSError):
            os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        raise
    try:
        yield
    finally:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


@contextmanager
def _channel_lock(state_dir: Path, ch: str) -> Iterator[None]:
    with _file_lock(state_dir / "breakers" / f"{ch}.lock"):
        yield


def _read_json(path: Path) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return "missing", None, None
    except OSError as exc:
        return "io_error", None, str(exc) or type(exc).__name__
    try:
        d = json.loads(raw)
    except ValueError as exc:
        return "corrupt", None, str(exc) or type(exc).__name__
    if not isinstance(d, dict):
        return "corrupt", None, f"expected JSON object, got {type(d).__name__}"
    return "ok", d, None


def describe_open_breaker(channel: str, breaker: Mapping[str, Any]) -> Dict[str, Any]:
    perm = bool(breaker.get("permanent"))
    rem = breaker.get("remaining_seconds", 0)
    lock_label = "PERMANENT" if perm else f"COOLDOWN({rem}s)"
    cause = str(breaker.get("policy_code") or "circuit_open")
    summary = f"Channel {channel} circuit breaker is open ({lock_label}, cause={cause})."
    raw_error = {
        "source": "circuit_open",
        "channel": channel,
        "breaker_policy_code": cause,
        "permanent": perm,
        "remaining_seconds": breaker.get("remaining_seconds"),
    }
    return {"lock_label": lock_label, "cause": cause, "summary": summary, "raw_error": raw_error}


def check_breaker(
    channel: str,
    *,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[float] = None,
    stderr: Optional[TextIO] = None,
) -> Optional[Dict[str, Any]]:
    ch = normalize_channel(channel)
    status, d, err = _read_json(resolve_state_dir(env) / "breakers" / f"{ch}.json")
    if status == "io_error":
        err_stream = sys.stderr if stderr is None else stderr
        clean_err = sanitize_single_line(err or "I/O error", max_bytes=160, env=env) or "I/O error"
        with suppress(Exception):
            _write_text(
                err_stream,
                f"[POLICY-GUARD-ALERT] WARNING: failed to read circuit breaker for channel={ch} ({clean_err}); "
                "breaker status could not be verified.\n",
            )
        return None
    if status != "ok" or not d or d.get("state") != "open":
        return None
    if d.get("permanent") is True:
        return dict(d)
    exp = _safe_finite_float(d.get("expires_at"))
    if exp is None:
        return None
    now_ts = time.time() if now is None else float(now)
    return {**d, "remaining_seconds": round(exp - now_ts, 1)} if now_ts < exp else None


def send_desktop_notification(
    title: str, body: str, *, channel: str = "global", env: Optional[Mapping[str, str]] = None, now: Optional[float] = None
) -> bool:
    e = os.environ if env is None else env
    if is_truthy_env(e.get("HARNESS_SAFETY_NO_NOTIFY")):
        return False
    if sys.platform == "darwin" and shutil.which("osascript"):
        cmd = ["osascript", "-e", "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run", "--", title[:120], body[:240]]
    elif (e.get("DISPLAY") or e.get("WAYLAND_DISPLAY")) and shutil.which("notify-send"):
        cmd = ["notify-send", "--", title[:120], body[:240]]
    else:
        return False
    now_ts, t_path = (time.time() if now is None else float(now)), resolve_state_dir(e) / "notify_throttle.json"
    lock_path = t_path.with_suffix(".lock")
    try:
        with _file_lock(lock_path):
            read_status, throttle_data, _read_err = _read_json(t_path)
            if read_status == "io_error":
                return False
            throttle = dict(throttle_data) if throttle_data else {}
            last_ts = _safe_finite_float(throttle.get(channel))
            if last_ts is not None and (now_ts - last_ts) < NOTIFY_THROTTLE_SECONDS:
                return False
            throttle[channel] = now_ts
            _atomic_write_private(t_path, json.dumps(throttle, ensure_ascii=False) + "\n")
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)
        rc = getattr(res, "returncode", 0)
        return not (isinstance(rc, int) and rc != 0)
    except Exception:
        return False


def _human_unlock_cmd(channel: str, env: Optional[Mapping[str, str]] = None) -> str:
    path_val = os.environ.get("PATH") if env is None else env.get("PATH")
    if shutil.which("harness-policy-guard", path=path_val):
        return f"harness-policy-guard clear {channel}"
    return f"python3 {shlex.quote(str(Path(__file__).resolve()))} clear {channel}"


def emit_alert_box(
    stderr: Optional[TextIO], *, channel: str, tool: str, policy_code: str, lock_label: str,
    summary: Optional[str] = None, session_id: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
) -> None:
    if stderr is None:
        return
    clean_sum = sanitize_single_line(summary or policy_code, max_bytes=160, env=env) or policy_code
    unlock_cmd = _human_unlock_cmd(channel, env=env)
    with suppress(Exception):
        _write_text(
            stderr,
            f"[POLICY-GUARD-ALERT] BLOCKED channel={channel} tool={tool} policy_code={policy_code} lock={lock_label}\n"
            f"[POLICY-GUARD-ALERT] summary={clean_sum} session={session_id or '-'}\n"
            f"[POLICY-GUARD-ALERT] action=zero-retry; human unlock: {unlock_cmd}\n",
        )


def record_policy_event(
    *, channel: str, tool: str, policy_code: str, provider_error_code: Optional[str] = None,
    error_summary: Optional[str] = None, raw_error: Any = None, session_id: Optional[str] = None,
    escalate_immediately: bool = False, soft_recovered: bool = False, env: Optional[Mapping[str, str]] = None,
    now: Optional[float] = None, stderr: Optional[TextIO] = None, notify: bool = True,
) -> Dict[str, Any]:
    e, ch, now_ts = (os.environ if env is None else env), normalize_channel(channel), (time.time() if now is None else float(now))
    state_dir = resolve_state_dir(e)
    b_path = state_dir / "breakers" / f"{ch}.json"
    safe_sum = sanitize_single_line(error_summary, max_bytes=200, env=e)
    safe_pcode = sanitize_single_line(provider_error_code, max_bytes=128, env=e)
    san_raw, raw_trunc = sanitize_raw_error(raw_error, env=e) if raw_error is not None else (None, False)
    ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
    persisted = True
    persist_error: Optional[str] = None
    state, permanent, expires_at = "open", (policy_code in HIGH_RISK_POLICY_CODES or escalate_immediately), (None if (policy_code in HIGH_RISK_POLICY_CODES or escalate_immediately) else (now_ts + ORDINARY_COOLDOWN_SECONDS if not soft_recovered else None))
    breaker: Dict[str, Any] = {
        "channel": ch, "state": state if not (soft_recovered and not permanent) else "closed", "permanent": permanent,
        "policy_code": policy_code, "provider_error_code": safe_pcode, "summary": safe_sum, "tool": tool,
        "session_id": session_id, "opened_at": now_ts if (permanent or not soft_recovered) else None,
        "opened_at_iso": ts_iso if (permanent or not soft_recovered) else None, "expires_at": expires_at,
        "recent_events": [now_ts],
    }
    try:
        with _channel_lock(state_dir, ch):
            read_status, prev_data, read_err = _read_json(b_path)
            if read_status == "io_error":
                raise OSError(f"failed to read existing breaker state: {read_err}")
            prev = prev_data or {}
            raw_recent = prev.get("recent_events")
            recent: List[float] = []
            if isinstance(raw_recent, list):
                for t in raw_recent:
                    ft = _safe_finite_float(t)
                    if ft is not None and (now_ts - ft) <= ESCALATION_WINDOW_SECONDS:
                        recent.append(ft)
            prev_perm = prev.get("state") == "open" and prev.get("permanent") is True
            prev_exp = _safe_finite_float(prev.get("expires_at"))
            prev_open_cd = prev.get("state") == "open" and not prev_perm and prev_exp is not None and now_ts < prev_exp
            keep_prev_perm_meta = prev_perm and policy_code not in HIGH_RISK_POLICY_CODES
            if policy_code in HIGH_RISK_POLICY_CODES or escalate_immediately or prev_perm:
                recent.append(now_ts)
                state, permanent, expires_at = "open", True, None
            else:
                recent.append(now_ts)
                if len(recent) >= ESCALATION_THRESHOLD:
                    state, permanent, expires_at = "open", True, None
                elif soft_recovered:
                    if prev_open_cd:
                        state, permanent, expires_at = "open", False, prev_exp
                    else:
                        state, permanent, expires_at = "closed", False, None
                else:
                    cd_exp = now_ts + ORDINARY_COOLDOWN_SECONDS
                    state, permanent, expires_at = "open", False, (max(cd_exp, prev_exp) if prev_open_cd and prev_exp is not None else cd_exp)
            eff_policy_code = prev.get("policy_code") if (keep_prev_perm_meta and isinstance(prev.get("policy_code"), str)) else policy_code
            eff_pcode = prev.get("provider_error_code") if keep_prev_perm_meta else safe_pcode
            eff_sum = prev.get("summary") if keep_prev_perm_meta else safe_sum
            eff_tool = prev.get("tool") if keep_prev_perm_meta else tool
            eff_sid = prev.get("session_id") if keep_prev_perm_meta else session_id
            eff_opened = prev.get("opened_at") if (keep_prev_perm_meta and prev.get("opened_at") is not None) else (now_ts if state == "open" else prev.get("opened_at"))
            eff_opened_iso = prev.get("opened_at_iso") if (keep_prev_perm_meta and prev.get("opened_at_iso")) else (ts_iso if state == "open" else prev.get("opened_at_iso"))
            breaker = {
                "channel": ch, "state": state, "permanent": permanent, "policy_code": eff_policy_code, "provider_error_code": eff_pcode,
                "summary": eff_sum, "tool": eff_tool, "session_id": eff_sid, "opened_at": eff_opened,
                "opened_at_iso": eff_opened_iso, "expires_at": expires_at, "recent_events": recent[-10:],
            }
            _atomic_write_private(b_path, json.dumps(breaker, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        persisted = False
        persist_error = sanitize_single_line(str(exc), max_bytes=160, env=e) or type(exc).__name__
        state = str(breaker["state"])
        permanent = bool(breaker["permanent"])
        expires_at = breaker["expires_at"]
        breaker["persisted"] = False
        breaker["persist_error"] = persist_error
        err_stream = sys.stderr if stderr is None else stderr
        with suppress(Exception):
            _write_text(
                err_stream,
                f"[POLICY-GUARD-ALERT] WARNING: failed to persist circuit breaker for channel={ch} ({persist_error}); "
                "existing state was not overwritten and subsequent runs will NOT be automatically blocked.\n",
            )
    event: Dict[str, Any] = {
        "ts": ts_iso, "level": "notice" if (soft_recovered and state != "open") else "block", "channel": ch, "tool": tool,
        "policy_code": policy_code, "provider_error_code": safe_pcode, "summary": safe_sum, "session_id": session_id,
        "breaker_state": state, "permanent": permanent, "expires_at": expires_at,
    }
    if not persisted:
        event["breaker_persisted"] = False
    if san_raw is not None:
        event["raw_error"] = san_raw
        if raw_trunc:
            event["raw_error_truncated"] = True
    try:
        _append_private_line(state_dir / "events.jsonl", dumps_single_line_json(event))
    except OSError as exc:
        if stderr is not None:
            ev_err = sanitize_single_line(str(exc), max_bytes=160, env=e) or type(exc).__name__
            with suppress(Exception):
                _write_text(stderr, f"[POLICY-GUARD-ALERT] WARNING: failed to append policy event log ({ev_err}).\n")
    if state == "open":
        lbl = "PERMANENT" if permanent else f"COOLDOWN({ORDINARY_COOLDOWN_SECONDS}s)"
        if not persisted:
            lbl = f"{lbl} [UNPERSISTED]"
        emit_alert_box(stderr, channel=ch, tool=tool, policy_code=policy_code, lock_label=lbl, summary=safe_sum, session_id=session_id, env=e)
        if notify:
            send_desktop_notification(f"Policy Guard: {ch} ({lbl})", f"{tool}: {policy_code} - {safe_sum or 'blocked'}", channel=ch, env=e, now=now_ts)
    return breaker


def record_soft_notice(
    *, channel: str, tool: str, warning_code: str, session_id: Optional[str] = None,
    summary: Optional[str] = None, env: Optional[Mapping[str, str]] = None, now: Optional[float] = None,
) -> None:
    e = os.environ if env is None else env
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if now is None else float(now))), "level": "notice",
        "channel": normalize_channel(channel), "tool": tool, "policy_warning": warning_code,
        "session_id": session_id, "summary": sanitize_single_line(summary, max_bytes=200, env=e),
    }
    with suppress(OSError):
        _append_private_line(resolve_state_dir(e) / "events.jsonl", dumps_single_line_json(entry))


def verify_human_clear_gate(*, stdin: TextIO, stderr: TextIO, env: Mapping[str, str]) -> Optional[str]:
    for var in AGENT_ACTIVE_ENV_VARS:
        if is_truthy_env(env.get(var)):
            return f"Refused: active agent environment detected ({var}); human terminal required to clear breaker."
    try:
        ok = bool(stdin.isatty()) and bool(stderr.isatty())
    except Exception:
        ok = False
    return None if ok else "Refused: interactive human TTY (stdin and stderr) is required to clear breaker."


def sync_vendored_mirrors(source_path: Optional[Path] = None) -> List[Tuple[Path, str]]:
    src = Path(__file__).resolve() if source_path is None else Path(source_path).resolve()
    repo_root, data = src.parents[2], src.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    written: List[Tuple[Path, str]] = []
    for rel in _VENDOR_REL_TARGETS:
        dst = repo_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not (dst.parent / "__init__.py").exists():
            (dst.parent / "__init__.py").write_text("", encoding="utf-8")
        fd, tmp = tempfile.mkstemp(dir=str(dst.parent), prefix=f".{dst.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dst)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            with suppress(OSError):
                os.unlink(tmp)
            raise
        written.append((dst, digest))
    return written


def main(
    argv: Optional[Sequence[str]] = None, *, stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None, stderr: Optional[TextIO] = None, env: Optional[Mapping[str, str]] = None,
) -> int:
    in_s, out_s, err_s, e = stdin or sys.stdin, stdout or sys.stdout, stderr or sys.stderr, (os.environ if env is None else env)
    parser = argparse.ArgumentParser(prog="harness-policy-guard", description="Inspect or clear policy circuit breakers.")
    parser.add_argument("--sync", action="store_true", help="Copy canonical module to vendored runner mirrors.")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="Show circuit breaker status.").add_argument("--json", action="store_true", dest="as_json")
    p_tl = sub.add_parser("tail", help="Show recent policy guard events.")
    p_tl.add_argument("--limit", type=int, default=20)
    p_tl.add_argument("--json", action="store_true", dest="as_json")
    p_cl = sub.add_parser("clear", help="Clear channel breaker (human TTY only).")
    p_cl.add_argument("channel", nargs="?")
    p_cl.add_argument("--all", action="store_true", dest="clear_all")
    p_cl.add_argument("--reason", default="manual human clear")
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.sync:
        for dst, digest in sync_vendored_mirrors():
            _write_text(out_s, f"synced {dst} sha256={digest[:16]}\n")
        return 0
    state_dir, bdir = resolve_state_dir(e), resolve_state_dir(e) / "breakers"
    if args.cmd == "status":
        now_ts, rows = time.time(), []
        for p in sorted(bdir.glob("*.json")) if bdir.is_dir() else ():
            st, d, err = _read_json(p)
            if st == "io_error":
                clean_err = sanitize_single_line(err or "I/O error", max_bytes=160, env=e) or "I/O error"
                _write_text(err_s, f"[POLICY-GUARD-ALERT] WARNING: failed to read {p.name} ({clean_err}); status unknown.\n")
                continue
            if st == "ok" and d:
                with suppress(ValueError):
                    act = check_breaker(p.stem, env=e, now=now_ts, stderr=err_s)
                    rows.append({"channel": d.get("channel") or p.stem, "active": act is not None, "permanent": bool(d.get("permanent")) if act else False, "remaining_seconds": act.get("remaining_seconds") if act else 0, "policy_code": d.get("policy_code"), "opened_at_iso": d.get("opened_at_iso")})
        if args.as_json:
            _write_text(out_s, json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
        elif not rows:
            _write_text(out_s, "No policy breakers recorded.\n")
        else:
            for r in rows:
                st = "PERMANENT" if r["permanent"] else (f"COOLDOWN({r['remaining_seconds']}s)" if r["active"] else "CLOSED")
                _write_text(out_s, f"{r['channel']}\t{st}\tcode={r['policy_code'] or '-'}\topened={r['opened_at_iso'] or '-'}\n")
        return 0
    if args.cmd == "tail":
        ev = state_dir / "events.jsonl"
        lines = ev.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, args.limit) :] if ev.is_file() else []
        if args.as_json:
            parsed = []
            for ln in lines:
                with suppress(ValueError):
                    if ln.strip():
                        parsed.append(json.loads(ln))
            _write_text(out_s, json.dumps(parsed, ensure_ascii=False, indent=2) + "\n")
        else:
            for ln in lines:
                _write_text(out_s, ln + "\n")
        return 0
    if args.cmd == "clear":
        if bool(args.clear_all) == bool(args.channel):
            _write_text(err_s, "error: specify either <channel> or --all\n")
            return 2
        if (gate_err := verify_human_clear_gate(stdin=in_s, stderr=err_s, env=e)):
            _write_text(err_s, gate_err + "\n")
            return 1
        try:
            targets = sorted(bdir.glob("*.json")) if (args.clear_all and bdir.is_dir()) else ([] if args.clear_all else [bdir / f"{normalize_channel(args.channel)}.json"])
        except ValueError as exc:
            _write_text(err_s, f"error: {exc}\n")
            return 2
        cleared: List[str] = []
        for p in targets:
            try:
                with _channel_lock(state_dir, p.stem):
                    if p.exists():
                        with suppress(FileNotFoundError):
                            p.unlink()
                            cleared.append(p.stem)
            except OSError as exc:
                _write_text(err_s, f"error: failed to lock/clear channel {p.stem}: {exc}\n")
                return 1
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "level": "audit", "event": "breaker_cleared", "channels": cleared, "reason": sanitize_single_line(args.reason, max_bytes=200, env=e)}
        try:
            _append_private_line(state_dir / "events.jsonl", dumps_single_line_json(entry))
        except OSError as exc:
            _write_text(err_s, f"warning: failed to append clear audit event: {exc}\n")
        _write_text(out_s, f"Cleared breakers: {', '.join(cleared) if cleared else '(none)'}\n")
        return 0
    parser.print_help(err_s)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
