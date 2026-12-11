#!/usr/bin/env python3
"""Generate, edit, layer-SVG, or upscale images via the Gemini Developer API (Nano Banana 3)."""

from __future__ import annotations

import argparse
import base64
import binascii
import io
import json
import math
import os
import pathlib
import re
import socket
import struct
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

DEFAULT_MODEL = "gemini-nano-banana-3"
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_TIMEOUT = 300.0

MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}

MIME_ALLOWED_EXTS = {
    "image/png": (".png",),
    "image/jpeg": (".jpg", ".jpeg"),
    "image/webp": (".webp",),
    "image/svg+xml": (".svg",),
}

ASPECT_RATIO_RE = re.compile(r"^[1-9]\d*:[1-9]\d*$")
SVG_NUM_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)(?:px)?\s*$", re.IGNORECASE)
SVG_VIEWBOX_RE = re.compile(r"^\s*[-0-9.]+\s+[-0-9.]+\s+([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)\s*$")


class CliError(Exception):
    """User-facing CLI error with exit code."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP redirects so x-goog-api-key is never forwarded to another host."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect refused ({code})", headers, fp)


def redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def validate_base_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return base_url.rstrip("/")
    if parsed.scheme == "http" and host in ("localhost", "127.0.0.1", "::1"):
        return base_url.rstrip("/")
    raise CliError(
        "GOOGLE_GEMINI_BASE_URL must use https:// (or http://localhost for local testing).",
        exit_code=2,
    )


def _parse_svg_root(data: bytes) -> ET.Element | None:
    stripped = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not (stripped.startswith(b"<svg") or stripped.startswith(b"<?xml")):
        return None
    if b"<!ENTITY" in data[:8192].upper():
        return None
    try:
        for _event, elem in ET.iterparse(io.BytesIO(stripped), events=("start",)):
            tag = elem.tag.rsplit("}", 1)[-1].lower()
            return elem if tag == "svg" else None
    except ET.ParseError:
        return None
    return None


def _looks_like_svg(data: bytes) -> bool:
    return _parse_svg_root(data) is not None


def detect_mime_from_bytes(data: bytes, label: str | None = None, *, allow_svg: bool = False) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if allow_svg and _looks_like_svg(data):
        return "image/svg+xml"
    where = f" for {label}" if label else ""
    expected = "PNG, JPEG, WebP, or SVG" if allow_svg else "PNG, JPEG, or WebP"
    raise CliError(
        f"Unsupported or corrupt image data{where}; expected {expected}.",
        exit_code=2,
    )


def probe_image_info(data: bytes) -> tuple[int | None, int | None, bool | None]:
    """Return (width, height, has_alpha) for PNG, JPEG, WebP, or SVG using stdlib only."""
    # PNG
    if len(data) >= 26 and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        color_type = data[25]
        has_alpha = color_type in (4, 6) or (color_type == 3 and b"tRNS" in data[:1024])
        return width, height, has_alpha

    # JPEG
    if data.startswith(b"\xff\xd8"):
        i = 2
        n = len(data)
        while i + 4 <= n:
            if data[i] != 0xFF:
                break
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if seg_len >= 7:
                    height, width = struct.unpack(">HH", data[i + 3 : i + 7])
                    return width, height, False
                break
            i += seg_len

    # WebP
    if len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X":
            flags = data[20]
            has_alpha = bool(flags & 0x10)
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
            return width, height, has_alpha
        if chunk == b"VP8 " and len(data) >= 30:
            width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
            return width, height, False
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            width = (bits & 0x3FFF) + 1
            height = ((bits >> 14) & 0x3FFF) + 1
            has_alpha = bool((bits >> 28) & 1)
            return width, height, has_alpha

    # SVG
    svg_root = _parse_svg_root(data)
    if svg_root is not None:
        wm = SVG_NUM_RE.match(svg_root.attrib.get("width", ""))
        hm = SVG_NUM_RE.match(svg_root.attrib.get("height", ""))
        if wm and hm:
            return int(round(float(wm.group(1)))), int(round(float(hm.group(1)))), None
        vb = SVG_VIEWBOX_RE.match(svg_root.attrib.get("viewBox", ""))
        if vb:
            return int(round(float(vb.group(1)))), int(round(float(vb.group(2)))), None

    return None, None, None


def load_image_part(
    path_str: str,
    *,
    reference_type: str | None = None,
    require_png: bool = False,
) -> dict[str, Any]:
    path = pathlib.Path(path_str).expanduser()
    if not path.is_file():
        raise CliError(f"Input image not found: {path}", exit_code=2)
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise CliError(f"Failed to read input image {path}: {e}") from None
    mime = detect_mime_from_bytes(raw, label=str(path))
    if require_png and mime != "image/png":
        raise CliError(f"Mask image must be a binary PNG (got {mime}): {path}", exit_code=2)
    part: dict[str, Any] = {
        "inlineData": {
            "mimeType": mime,
            "data": base64.b64encode(raw).decode("ascii"),
        }
    }
    if reference_type:
        part["imageMetadata"] = {"referenceType": reference_type}
    return part


def resolve_prompt(args: argparse.Namespace) -> str:
    if args.prompt is not None and args.prompt_file is not None:
        raise CliError("Pass either positional prompt or --prompt-file, not both.", exit_code=2)
    if args.prompt_file is not None:
        p = pathlib.Path(args.prompt_file).expanduser()
        if not p.is_file():
            raise CliError(f"Prompt file not found: {p}", exit_code=2)
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise CliError(f"Failed to read UTF-8 prompt file {p}: {e}", exit_code=2) from None
    elif args.prompt is not None:
        text = args.prompt
    elif not sys.stdin.isatty():
        try:
            if hasattr(sys.stdin, "buffer"):
                text = sys.stdin.buffer.read().decode("utf-8")
            else:
                text = sys.stdin.read()
        except (OSError, UnicodeDecodeError) as e:
            raise CliError(f"Failed to read UTF-8 prompt from stdin: {e}", exit_code=2) from None
    else:
        raise CliError("Missing prompt (pass positional prompt, --prompt-file, or stdin).", exit_code=2)

    text = text.strip()
    if not text:
        raise CliError("Prompt must not be empty.", exit_code=2)
    return text


def build_generate_payload(
    prompt: str,
    *,
    size: str,
    aspect_ratio: str | None = None,
    background: str | None = None,
    input_paths: list[str] | None = None,
    mask_path: str | None = None,
    thinking: str | None = None,
    search: bool = False,
    svg: bool = False,
) -> dict[str, Any]:
    inputs = list(input_paths or [])
    if mask_path and not inputs:
        raise CliError("--mask requires at least one -i/--input base image.", exit_code=2)

    parts: list[dict[str, Any]] = []
    for idx, p in enumerate(inputs):
        ref_type = "BASE_IMAGE" if (mask_path and idx == 0) else None
        parts.append(load_image_part(p, reference_type=ref_type))
    if mask_path:
        parts.append(load_image_part(mask_path, reference_type="MASK", require_png=True))
    parts.append({"text": prompt})

    image_config: dict[str, Any] = {"imageSize": size}
    if aspect_ratio:
        if not ASPECT_RATIO_RE.match(aspect_ratio):
            raise CliError(f"Invalid --aspect-ratio {aspect_ratio!r}; expected format like 16:9 or 1:1.", exit_code=2)
        image_config["aspectRatio"] = aspect_ratio
    if background:
        image_config["background"] = background
    if svg:
        image_config["task"] = "SVG_LAYERING"

    gen_config: dict[str, Any] = {
        "responseModalities": ["TEXT", "IMAGE"] if svg else ["IMAGE"],
        "imageConfig": image_config,
    }
    if thinking:
        gen_config["thinkingConfig"] = {"thinkingLevel": thinking.upper()}

    payload: dict[str, Any] = {
        "contents": [{"parts": parts}],
        "generationConfig": gen_config,
    }
    if search:
        payload["tools"] = [{"googleSearch": {}}]
    return payload


def build_upscale_payload(input_path: str, *, size: str) -> dict[str, Any]:
    # Gemini API rejects any text part when imageConfig.task == "UPSCALE".
    return {
        "contents": [{"parts": [load_image_part(input_path)]}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {
                "task": "UPSCALE",
                "imageSize": size,
            },
        },
    }


def _ext_for_mime(requested: pathlib.Path, mime_type: str) -> str:
    allowed = MIME_ALLOWED_EXTS.get(mime_type, ())
    if requested.suffix.lower() in allowed:
        return requested.suffix
    return MIME_TO_EXT.get(mime_type, requested.suffix or ".bin")


def resolve_output_path(requested: pathlib.Path, mime_type: str, index: int, total: int) -> pathlib.Path:
    ext = _ext_for_mime(requested, mime_type)
    stem = requested.stem if requested.suffix else requested.name
    if total > 1:
        stem = f"{stem}_{index + 1}"
    return requested.with_name(f"{stem}{ext}")


def _is_same_existing_file(a: pathlib.Path, b: pathlib.Path) -> bool:
    try:
        return a.exists() and b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def plan_output_paths(
    requested: pathlib.Path,
    images: list[tuple[str, bytes]],
    input_paths: list[str],
) -> list[tuple[pathlib.Path, bool]]:
    requested_resolved = requested.resolve()
    inputs = [pathlib.Path(p).expanduser() for p in input_paths]
    input_resolved = {p.resolve() for p in inputs}

    # Only number files that share the same output extension (so e.g. SVG + PNG preview become out.svg and out.png).
    exts = [_ext_for_mime(requested, mime) for mime, _raw in images]
    ext_totals: dict[str, int] = {}
    for ext in exts:
        key = ext.lower()
        ext_totals[key] = ext_totals.get(key, 0) + 1

    ext_seen: dict[str, int] = {}
    targets: list[tuple[pathlib.Path, bool]] = []
    seen: list[pathlib.Path] = []

    for (mime, _raw), ext in zip(images, exts):
        key = ext.lower()
        idx_in_ext = ext_seen.get(key, 0)
        ext_seen[key] = idx_in_ext + 1
        target = resolve_output_path(requested, mime, idx_in_ext, ext_totals[key])
        target_resolved = target.resolve()

        if target_resolved in input_resolved or any(_is_same_existing_file(target, inp) for inp in inputs):
            raise CliError(f"Refusing to overwrite input image: {target}")
        if any(target_resolved == prev.resolve() or _is_same_existing_file(target, prev) for prev in seen):
            raise CliError(f"Duplicate output path computed: {target}")
        allow_overwrite = target_resolved == requested_resolved
        if not allow_overwrite and target.exists():
            raise CliError(
                f"Derived output path {target} already exists; pass an explicit non-colliding path or remove it first."
            )
        seen.append(target)
        targets.append((target, allow_overwrite))

    return targets


def atomic_write_bytes(target: pathlib.Path, data: bytes, *, allow_overwrite: bool = True) -> None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    except OSError as e:
        raise CliError(f"Failed to prepare output file {target}: {e}") from None

    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if allow_overwrite:
            os.replace(tmp_path, target)
        else:
            try:
                os.link(tmp_path, target)
            except FileExistsError:
                raise CliError(
                    f"Derived output path {target} already exists; refusing to overwrite."
                ) from None
            tmp_path.unlink(missing_ok=True)
    except CliError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except OSError as e:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise CliError(f"Failed to write output file {target}: {e}") from None
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def post_generate_content(
    payload: dict[str, Any],
    *,
    api_key: str,
    model: str,
    base_url: str,
    timeout: float,
) -> tuple[dict[str, Any], float]:
    base = validate_base_url(base_url)
    model_path = model if model.startswith("models/") else f"models/{model}"
    url = f"{base}/{model_path}:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    t0 = time.monotonic()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            elapsed = time.monotonic() - t0
    except urllib.error.HTTPError as e:
        elapsed = time.monotonic() - t0
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        finally:
            try:
                e.close()
            except Exception:
                pass
        detail = body.strip() or (e.reason if isinstance(e.reason, str) else "")
        try:
            parsed = json.loads(body)
            err = parsed.get("error", {})
            if isinstance(err, dict) and err.get("message"):
                detail = f"{err.get('status', '')}: {err['message']}".strip(": ")
        except json.JSONDecodeError:
            pass
        safe_detail = redact_secret(detail, api_key)[:600]
        raise CliError(f"Gemini API HTTP {e.code} after {elapsed:.1f}s: {safe_detail}") from None
    except urllib.error.URLError as e:
        elapsed = time.monotonic() - t0
        if isinstance(e.reason, (TimeoutError, socket.timeout)):
            raise CliError(
                f"Request timed out after {elapsed:.1f}s (adjust with --timeout).",
                exit_code=124,
            ) from None
        safe_reason = redact_secret(str(e.reason), api_key)[:600]
        raise CliError(f"Network error after {elapsed:.1f}s: {safe_reason}") from None
    except (TimeoutError, socket.timeout):
        elapsed = time.monotonic() - t0
        raise CliError(
            f"Request timed out after {elapsed:.1f}s (adjust with --timeout).",
            exit_code=124,
        ) from None

    try:
        return json.loads(raw), elapsed
    except json.JSONDecodeError as e:
        raise CliError(f"Invalid JSON response from Gemini API: {e}") from None


def decode_image_base64(b64_text: Any) -> bytes:
    if not isinstance(b64_text, str):
        raise CliError("Gemini API returned non-string inline image data.")
    compact = re.sub(r"\s+", "", b64_text)
    if not compact:
        raise CliError("Gemini API returned empty inline image data.")
    try:
        raw = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as e:
        raise CliError(f"Gemini API returned invalid base64 image data: {e}") from None
    if not raw:
        raise CliError("Gemini API returned empty decoded image data.")
    return raw


def extract_images(response: dict[str, Any], *, allow_svg: bool = False) -> tuple[list[tuple[str, bytes]], list[str]]:
    images: list[tuple[str, bytes]] = []
    texts: list[str] = []
    finish_reasons: list[str] = []

    for cand in response.get("candidates", []):
        if cand.get("finishReason"):
            finish_reasons.append(str(cand["finishReason"]))
        content = cand.get("content") or {}
        for part in content.get("parts", []):
            if part.get("thought") is True:
                continue
            if "text" in part and part["text"]:
                texts.append(str(part["text"]))
            inline = part.get("inlineData")
            if isinstance(inline, dict) and "data" in inline:
                raw = decode_image_base64(inline["data"])
                try:
                    mime = detect_mime_from_bytes(raw, label="API response", allow_svg=allow_svg)
                except CliError as e:
                    raise CliError(str(e), exit_code=1) from None
                images.append((mime, raw))

    if not images:
        block = response.get("promptFeedback", {})
        hint_parts = []
        if finish_reasons:
            hint_parts.append(f"finishReason={','.join(finish_reasons)}")
        if block:
            hint_parts.append(f"promptFeedback={json.dumps(block, ensure_ascii=False)}")
        if texts:
            hint_parts.append(f"text={texts[0][:300]!r}")
        suffix = f" ({'; '.join(hint_parts)})" if hint_parts else ""
        raise CliError(f"Gemini API returned no image data{suffix}.")

    if allow_svg and not any(mime == "image/svg+xml" for mime, _raw in images):
        raise CliError("Gemini API returned no SVG output for --svg request.")

    return images, texts


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-o",
        "--output",
        required=True,
        help="Target output file path (extension is aligned to actual returned format).",
    )
    common.add_argument(
        "--model",
        default=os.environ.get("GEMINI_IMAGE_MODEL") or DEFAULT_MODEL,
        help=f"Gemini image model ID (default: $GEMINI_IMAGE_MODEL or {DEFAULT_MODEL}).",
    )
    common.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"HTTP timeout in seconds (default: {int(DEFAULT_TIMEOUT)}).",
    )
    common.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON summary to stdout.",
    )

    parser = argparse.ArgumentParser(
        prog="gemini_image.py",
        description="Generate, edit, layer-SVG, or upscale images via Gemini Developer API using GEMINI_API_KEY.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", parents=[common], help="Generate, edit, or produce layered SVG.")
    p_gen.add_argument("prompt", nargs="?", help="Text prompt (mutually exclusive with --prompt-file).")
    p_gen.add_argument("--prompt-file", help="Read prompt text from a UTF-8 file.")
    p_gen.add_argument(
        "-i",
        "--input",
        action="append",
        default=[],
        help="Reference or base image (repeatable; up to 14 references supported by Nano Banana 3).",
    )
    p_gen.add_argument(
        "--mask",
        help="Binary PNG mask for hard-masked editing (white=edit, black=preserve; tags first -i as BASE_IMAGE).",
    )
    p_gen.add_argument(
        "--size",
        choices=("1K", "2K", "4K", "8K"),
        default="2K",
        help="Output resolution tier (default: 2K).",
    )
    p_gen.add_argument(
        "--aspect-ratio",
        help="Output aspect ratio such as 1:1, 16:9, 9:16, 4:3, 3:2.",
    )
    p_gen.add_argument(
        "--background",
        choices=("auto", "opaque", "transparent"),
        help="Background mode (transparent produces RGBA PNG).",
    )
    p_gen.add_argument(
        "--thinking",
        choices=("minimal", "medium", "high"),
        help="Visual reasoning depth (minimal, medium, or high).",
    )
    p_gen.add_argument(
        "--search",
        action="store_true",
        help="Enable Grounding with Google Web and Image Search.",
    )
    p_gen.add_argument(
        "--svg",
        action="store_true",
        help="Enable SVG_LAYERING task to output an editable layered SVG alongside a PNG preview.",
    )

    p_up = sub.add_parser("upscale", parents=[common], help="Upscale an existing image (image-only request).")
    p_up.add_argument("input", help="Source image path to upscale.")
    p_up.add_argument(
        "--size",
        choices=("2K", "4K", "8K"),
        default="4K",
        help="Target upscale resolution tier (default: 4K).",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise CliError("--timeout must be a finite positive number.", exit_code=2)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise CliError("GEMINI_API_KEY environment variable is not set.", exit_code=2)

    base_url = validate_base_url(os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip() or DEFAULT_BASE_URL)

    allow_svg = False
    if args.command == "generate":
        prompt = resolve_prompt(args)
        input_paths = list(args.input)
        if args.mask:
            input_paths.append(args.mask)
        allow_svg = bool(args.svg)
        payload = build_generate_payload(
            prompt,
            size=args.size,
            aspect_ratio=args.aspect_ratio,
            background=args.background,
            input_paths=list(args.input),
            mask_path=args.mask,
            thinking=args.thinking,
            search=bool(args.search),
            svg=allow_svg,
        )
    elif args.command == "upscale":
        input_paths = [args.input]
        payload = build_upscale_payload(args.input, size=args.size)
    else:
        raise CliError(f"Unknown command: {args.command}", exit_code=2)

    response, elapsed = post_generate_content(
        payload,
        api_key=api_key,
        model=args.model,
        base_url=base_url,
        timeout=args.timeout,
    )
    images, texts = extract_images(response, allow_svg=allow_svg)

    requested_out = pathlib.Path(args.output).expanduser()
    targets = plan_output_paths(requested_out, images, input_paths)

    saved_files: list[dict[str, Any]] = []
    for (target, allow_overwrite), (mime, raw) in zip(targets, images):
        atomic_write_bytes(target, raw, allow_overwrite=allow_overwrite)
        width, height, has_alpha = probe_image_info(raw)
        saved_files.append(
            {
                "path": str(target.resolve()),
                "mimeType": mime,
                "width": width,
                "height": height,
                "hasAlpha": has_alpha,
                "bytes": len(raw),
            }
        )

    result = {
        "command": args.command,
        "model": args.model,
        "size": args.size,
        "elapsedSeconds": round(elapsed, 2),
        "files": saved_files,
        "usageMetadata": response.get("usageMetadata"),
    }
    if texts:
        result["texts"] = texts

    if args.json:
        stdout_enc = (getattr(sys.stdout, "encoding", None) or "utf-8").lower()
        ensure_ascii = "utf" not in stdout_enc
        print(json.dumps(result, ensure_ascii=ensure_ascii, indent=2))
    else:
        for item in saved_files:
            dims = f"{item['width']}x{item['height']}" if item["width"] and item["height"] else "unknown"
            alpha_str = f" alpha={item['hasAlpha']}" if item["hasAlpha"] is not None else ""
            size_str = f"{item['bytes'] / 1024:.1f} KB" if item["bytes"] < 1024 * 1024 else f"{item['bytes'] / 1024 / 1024:.2f} MB"
            print(f"saved: {item['path']} ({item['mimeType']}, {dims},{alpha_str} {size_str})")
        print(f"model: {result['model']} | size: {result['size']} | elapsed: {result['elapsedSeconds']}s")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(exc.exit_code)
