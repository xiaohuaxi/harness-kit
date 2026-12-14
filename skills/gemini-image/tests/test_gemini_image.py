#!/usr/bin/env python3
"""Offline unit tests for gemini_image.py (Python 3.9+ stdlib only)."""

from __future__ import annotations

import base64
import http.server
import importlib.util
import io
import json
import os
import pathlib
import socket
import struct
import tempfile
import threading
import unittest
import urllib.error
import zlib
from unittest import mock

SCRIPT_PATH = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "gemini_image.py"
SPEC = importlib.util.spec_from_file_location("gemini_image", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
gi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gi)


def make_minimal_png(width: int = 2, height: int = 3, rgba: bool = True) -> bytes:
    color_type = 6 if rgba else 2
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    bpp = 4 if rgba else 3
    raw = b"".join(b"\x00" + b"\x00" * (width * bpp) for _ in range(height))
    idat_data = zlib.compress(raw)

    def chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr_data) + chunk(b"IDAT", idat_data) + chunk(b"IEND", b"")


def make_minimal_jpeg(width: int = 320, height: int = 240) -> bytes:
    sof0 = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    seg = b"\xff\xc0" + struct.pack(">H", len(sof0) + 2) + sof0
    return b"\xff\xd8" + seg + b"\xff\xd9"


def make_minimal_svg(width: int = 1024, height: int = 768) -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f'<g id="bg"><rect width="{width}" height="{height}" fill="#fff"/></g></svg>'
    ).encode("utf-8")


class GeminiImageTests(unittest.TestCase):
    def test_probe_png_jpeg_and_svg(self) -> None:
        png = make_minimal_png(16, 24, rgba=True)
        self.assertEqual(gi.detect_mime_from_bytes(png), "image/png")
        self.assertEqual(gi.probe_image_info(png), (16, 24, True))

        jpg = make_minimal_jpeg(1920, 1080)
        self.assertEqual(gi.detect_mime_from_bytes(jpg), "image/jpeg")
        self.assertEqual(gi.probe_image_info(jpg), (1920, 1080, False))

        svg = make_minimal_svg(1024, 768)
        with self.assertRaises(gi.CliError):
            gi.detect_mime_from_bytes(svg, allow_svg=False)
        self.assertEqual(gi.detect_mime_from_bytes(svg, allow_svg=True), "image/svg+xml")
        self.assertEqual(gi.probe_image_info(svg), (1024, 768, None))

        # Multibyte UTF-8 crossing the 1024-byte boundary must still be recognized as valid SVG
        long_svg = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512">'
            + f"<title>{'中' * 400}</title></svg>"
        ).encode("utf-8")
        self.assertEqual(gi.detect_mime_from_bytes(long_svg, allow_svg=True), "image/svg+xml")
        self.assertEqual(gi.probe_image_info(long_svg), (512, 512, None))

        # Non-SVG root XML containing nested <svg/> must be rejected
        non_svg_xml = b'<?xml version="1.0"?><document><svg/></document>'
        with self.assertRaises(gi.CliError):
            gi.detect_mime_from_bytes(non_svg_xml, allow_svg=True)

    def test_rejects_disguised_non_image_input(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake = pathlib.Path(td) / "disguised.png"
            fake.write_text("not really a png", encoding="utf-8")
            with self.assertRaises(gi.CliError) as ctx:
                gi.load_image_part(str(fake))
            self.assertEqual(ctx.exception.exit_code, 2)

    def test_build_generate_payload_with_all_features(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td) / "base.jpg"
            ref2 = pathlib.Path(td) / "ref2.png"
            mask = pathlib.Path(td) / "mask.png"
            base.write_bytes(make_minimal_jpeg(64, 64))
            ref2.write_bytes(make_minimal_png(4, 4, rgba=True))
            mask.write_bytes(make_minimal_png(64, 64, rgba=False))

            payload = gi.build_generate_payload(
                "Edit label",
                size="4K",
                aspect_ratio="16:9",
                background="transparent",
                input_paths=[str(base), str(ref2)],
                mask_path=str(mask),
                thinking="high",
                search=True,
                svg=True,
            )
            parts = payload["contents"][0]["parts"]
            self.assertEqual(len(parts), 4)
            self.assertEqual(parts[0]["inlineData"]["mimeType"], "image/jpeg")
            self.assertEqual(parts[0]["imageMetadata"], {"referenceType": "BASE_IMAGE"})
            self.assertNotIn("imageMetadata", parts[1])
            self.assertEqual(parts[2]["imageMetadata"], {"referenceType": "MASK"})
            self.assertEqual(parts[3], {"text": "Edit label"})
            self.assertEqual(payload["tools"], [{"googleSearch": {}}])
            self.assertEqual(
                payload["generationConfig"],
                {
                    "responseModalities": ["TEXT", "IMAGE"],
                    "imageConfig": {
                        "imageSize": "4K",
                        "aspectRatio": "16:9",
                        "background": "transparent",
                        "task": "SVG_LAYERING",
                    },
                    "thinkingConfig": {"thinkingLevel": "HIGH"},
                },
            )

    def test_mask_requires_input_and_png(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td) / "base.png"
            jpg_mask = pathlib.Path(td) / "mask.jpg"
            base.write_bytes(make_minimal_png(8, 8, rgba=False))
            jpg_mask.write_bytes(make_minimal_jpeg(8, 8))

            with self.assertRaises(gi.CliError) as ctx:
                gi.build_generate_payload("edit", size="2K", mask_path=str(base))
            self.assertEqual(ctx.exception.exit_code, 2)

            with self.assertRaises(gi.CliError) as ctx:
                gi.build_generate_payload("edit", size="2K", input_paths=[str(base)], mask_path=str(jpg_mask))
            self.assertEqual(ctx.exception.exit_code, 2)

    def test_build_generate_rejects_bad_aspect_ratio(self) -> None:
        with self.assertRaises(gi.CliError) as ctx:
            gi.build_generate_payload("test", size="2K", aspect_ratio="wide")
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_build_upscale_payload_has_no_text(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = pathlib.Path(td) / "src.png"
            src.write_bytes(make_minimal_png(8, 8, rgba=True))
            payload = gi.build_upscale_payload(str(src), size="4K")
            parts = payload["contents"][0]["parts"]
            self.assertEqual(len(parts), 1)
            self.assertIn("inlineData", parts[0])
            self.assertNotIn("text", parts[0])
            self.assertEqual(
                payload["generationConfig"]["imageConfig"],
                {"task": "UPSCALE", "imageSize": "4K"},
            )

    def test_resolve_output_path_preserves_jpeg_and_aligns_mismatch(self) -> None:
        self.assertEqual(
            gi.resolve_output_path(pathlib.Path("/tmp/photo.jpeg"), "image/jpeg", 0, 1),
            pathlib.Path("/tmp/photo.jpeg"),
        )
        self.assertEqual(
            gi.resolve_output_path(pathlib.Path("/tmp/foo.jpg"), "image/png", 0, 1),
            pathlib.Path("/tmp/foo.png"),
        )
        self.assertEqual(
            gi.resolve_output_path(pathlib.Path("/tmp/foo.jpg"), "image/png", 1, 2),
            pathlib.Path("/tmp/foo_2.png"),
        )

    def test_plan_output_paths_svg_plus_png_and_same_ext_numbering(self) -> None:
        svg = make_minimal_svg(100, 100)
        png = make_minimal_png(100, 100, rgba=True)
        with tempfile.TemporaryDirectory() as td:
            req = pathlib.Path(td) / "badge.svg"
            planned = gi.plan_output_paths(req, [("image/svg+xml", svg), ("image/png", png)], [])
            self.assertEqual(
                planned,
                [(pathlib.Path(td) / "badge.svg", True), (pathlib.Path(td) / "badge.png", False)],
            )

            # Multiple PNG layers get numbered _1, _2
            req_layers = pathlib.Path(td) / "scene.png"
            planned_layers = gi.plan_output_paths(req_layers, [("image/png", png), ("image/png", png)], [])
            self.assertEqual(
                planned_layers,
                [(pathlib.Path(td) / "scene_1.png", False), (pathlib.Path(td) / "scene_2.png", False)],
            )

    def test_plan_output_paths_refuses_overwriting_input_or_aligned_existing(self) -> None:
        png = make_minimal_png(8, 8, rgba=True)
        with tempfile.TemporaryDirectory() as td:
            src = pathlib.Path(td) / "draft.png"
            src.write_bytes(png)
            # upscale draft.png -o draft.jpg -> aligned to draft.png must refuse
            with self.assertRaises(gi.CliError):
                gi.plan_output_paths(pathlib.Path(td) / "draft.jpg", [("image/png", png)], [str(src)])

            # case-insensitive / samefile alias to input image must also refuse
            upper_alias = pathlib.Path(td) / "DRAFT.png"
            if upper_alias.exists():
                with self.assertRaises(gi.CliError):
                    gi.plan_output_paths(upper_alias, [("image/png", png)], [str(src)])
            else:
                hardlink = pathlib.Path(td) / "draft_link.png"
                os.link(src, hardlink)
                with self.assertRaises(gi.CliError):
                    gi.plan_output_paths(hardlink, [("image/png", png)], [str(src)])

            # -o out.jpg aligned to out.png when out.png already exists (even if hardlinked to out.jpg) must refuse
            existing_png = pathlib.Path(td) / "out.png"
            existing_png.write_bytes(png)
            hardlinked_jpg = pathlib.Path(td) / "out.jpg"
            os.link(existing_png, hardlinked_jpg)
            with self.assertRaises(gi.CliError):
                gi.plan_output_paths(hardlinked_jpg, [("image/png", png)], [])

            # atomic_write_bytes with allow_overwrite=False must refuse if target appears before write
            with self.assertRaises(gi.CliError):
                gi.atomic_write_bytes(existing_png, png, allow_overwrite=False)

            # explicit -o out.png overwriting existing out.png (not an input) is allowed
            planned = gi.plan_output_paths(existing_png, [("image/png", png)], [])
            self.assertEqual(planned, [(existing_png, True)])

    def test_extract_images_skips_thoughts_and_supports_svg_and_rejects_bad_base64(self) -> None:
        jpg = make_minimal_jpeg(64, 48)
        svg = make_minimal_svg(512, 512)
        resp = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {
                                "thought": True,
                                "inlineData": {
                                    "mimeType": "image/jpeg",
                                    "data": base64.b64encode(jpg).decode("ascii"),
                                },
                            },
                            {
                                "inlineData": {
                                    "mimeType": "image/svg+xml",
                                    "data": base64.b64encode(svg).decode("ascii"),
                                }
                            },
                            {
                                "inlineData": {
                                    "mimeType": "image/png",  # mislabeled JPEG
                                    "data": base64.b64encode(jpg).decode("ascii"),
                                }
                            },
                        ]
                    },
                }
            ]
        }
        images, _ = gi.extract_images(resp, allow_svg=True)
        self.assertEqual(len(images), 2)
        self.assertEqual(images[0][0], "image/svg+xml")
        self.assertEqual(images[1][0], "image/jpeg")

        # --svg request returning only raster preview without SVG must fail
        png_only_resp = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "image/png",
                                    "data": base64.b64encode(make_minimal_png(8, 8)).decode("ascii"),
                                }
                            }
                        ]
                    },
                }
            ]
        }
        with self.assertRaises(gi.CliError) as ctx:
            gi.extract_images(png_only_resp, allow_svg=True)
        self.assertEqual(ctx.exception.exit_code, 1)

        bad_b64_resp = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": "!!!not-base64!!!"}}]},
                }
            ]
        }
        with self.assertRaises(gi.CliError) as ctx:
            gi.extract_images(bad_b64_resp)
        self.assertEqual(ctx.exception.exit_code, 1)

        corrupt_resp = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "image/png",
                                    "data": base64.b64encode(b"plain text payload").decode("ascii"),
                                }
                            }
                        ]
                    },
                }
            ]
        }
        with self.assertRaises(gi.CliError) as ctx:
            gi.extract_images(corrupt_resp)
        self.assertEqual(ctx.exception.exit_code, 1)

    def test_validate_base_url_enforces_https_except_localhost(self) -> None:
        self.assertEqual(gi.validate_base_url("https://example.com/v1beta/"), "https://example.com/v1beta")
        self.assertEqual(gi.validate_base_url("http://127.0.0.1:8080/v1beta"), "http://127.0.0.1:8080/v1beta")
        with self.assertRaises(gi.CliError) as ctx:
            gi.validate_base_url("http://evil.example.com/v1beta")
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_redirect_refused_and_secret_redacted_in_errors(self) -> None:
        secret = "FAKE_SECRET_KEY_12345"
        redirect_followed = []

        class _LocalHTTPServer(http.server.HTTPServer):
            def server_bind(self) -> None:
                # Skip HTTPServer's socket.getfqdn() reverse DNS lookup on 127.0.0.1,
                # which can stall 30s+ on macOS CI runners.
                super(http.server.HTTPServer, self).server_bind()
                self.server_name = "127.0.0.1"
                self.server_port = self.server_address[1]

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                # Drain the POST body before replying so closing the connection on
                # macOS loopback does not emit TCP RST and truncate HTTPError.read().
                req_len = int(self.headers.get("Content-Length") or "0")
                if req_len > 0:
                    self.rfile.read(req_len)
                if self.path.startswith("/redirect"):
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/target")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path.startswith("/echo-err"):
                    body = json.dumps(
                        {"error": {"status": "INVALID_ARGUMENT", "message": f"bad key {secret}"}}
                    ).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                else:
                    redirect_followed.append(self.headers.get("x-goog-api-key"))
                    self.send_response(200)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = _LocalHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with self.assertRaises(gi.CliError) as ctx:
                gi.post_generate_content(
                    {"contents": []},
                    api_key=secret,
                    model="gemini-nano-banana-3",
                    base_url=f"{base}/redirect",
                    timeout=5.0,
                )
            self.assertIn("302", str(ctx.exception))
            self.assertEqual(redirect_followed, [])

            with self.assertRaises(gi.CliError) as ctx:
                gi.post_generate_content(
                    {"contents": []},
                    api_key=secret,
                    model="gemini-nano-banana-3",
                    base_url=f"{base}/echo-err",
                    timeout=5.0,
                )
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))
        finally:
            server.shutdown()
            t.join(timeout=2.0)
            server.server_close()

    def test_timeout_validation_and_urlerror_timeout_exit_124(self) -> None:
        for bad in ("nan", "inf", "-1", "0"):
            with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "k"}, clear=False):
                with self.assertRaises(gi.CliError) as ctx:
                    gi.main(["generate", "hi", "--timeout", bad, "-o", "/tmp/x.png"])
                self.assertEqual(ctx.exception.exit_code, 2)

        fake_opener = mock.MagicMock()
        fake_opener.open.side_effect = urllib.error.URLError(socket.timeout("timed out"))
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            with self.assertRaises(gi.CliError) as ctx:
                gi.post_generate_content(
                    {"contents": []},
                    api_key="k",
                    model="gemini-nano-banana-3",
                    base_url="https://example.com/v1beta",
                    timeout=1.0,
                )
        self.assertEqual(ctx.exception.exit_code, 124)

    def test_invalid_utf8_prompt_file_raises_cli_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = pathlib.Path(td) / "bad.txt"
            bad.write_bytes(b"\xff\xfe\x80")
            with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "k"}, clear=False):
                with self.assertRaises(gi.CliError) as ctx:
                    gi.main(["generate", "--prompt-file", str(bad), "-o", str(pathlib.Path(td) / "out.png")])
            self.assertEqual(ctx.exception.exit_code, 2)

    def test_utf8_stdin_and_ascii_stdout_json(self) -> None:
        png = make_minimal_png(16, 16, rgba=True)
        fake_resp = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {"text": "中文说明"},
                            {
                                "inlineData": {
                                    "mimeType": "image/png",
                                    "data": base64.b64encode(png).decode("ascii"),
                                }
                            },
                        ]
                    },
                }
            ]
        }

        class FakeStdin:
            def __init__(self, payload: bytes) -> None:
                self.buffer = io.BytesIO(payload)

            def isatty(self) -> bool:
                return False

        raw_out = io.BytesIO()
        ascii_stdout = io.TextIOWrapper(raw_out, encoding="ascii")
        with tempfile.TemporaryDirectory() as td:
            out_req = pathlib.Path(td) / "out.png"
            with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=False):
                with mock.patch.object(gi.sys, "stdin", FakeStdin("画一只透明背景的蓝猫".encode("utf-8"))):
                    with mock.patch.object(gi.sys, "stdout", ascii_stdout):
                        with mock.patch.object(gi, "post_generate_content", return_value=(fake_resp, 0.5)) as m_post:
                            rc = gi.main(["generate", "-o", str(out_req), "--json"])
            ascii_stdout.flush()
            self.assertEqual(rc, 0)
            sent_prompt = m_post.call_args.args[0]["contents"][0]["parts"][0]["text"]
            self.assertEqual(sent_prompt, "画一只透明背景的蓝猫")
            parsed = json.loads(raw_out.getvalue().decode("ascii"))
            self.assertEqual(parsed["texts"], ["中文说明"])

    def test_end_to_end_main_with_mock_api(self) -> None:
        png = make_minimal_png(32, 32, rgba=True)
        fake_resp = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "image/png",
                                    "data": base64.b64encode(png).decode("ascii"),
                                }
                            }
                        ]
                    },
                }
            ],
            "usageMetadata": {"totalTokenCount": 123},
        }
        with tempfile.TemporaryDirectory() as td:
            out_req = pathlib.Path(td) / "out.jpg"
            with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=False):
                with mock.patch.object(gi, "post_generate_content", return_value=(fake_resp, 1.23)) as m_post:
                    buf: list[str] = []
                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(map(str, a)))):
                        rc = gi.main(["generate", "star", "--size", "2K", "-o", str(out_req), "--json"])
            self.assertEqual(rc, 0)
            m_post.assert_called_once()
            parsed = json.loads("\n".join(buf))
            actual = pathlib.Path(parsed["files"][0]["path"])
            self.assertEqual(actual.suffix, ".png")
            self.assertTrue(actual.is_file())
            self.assertEqual(parsed["files"][0]["width"], 32)
            self.assertEqual(parsed["files"][0]["height"], 32)
            self.assertTrue(parsed["files"][0]["hasAlpha"])

    def test_missing_api_key_fails_with_exit_2(self) -> None:
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": ""}, clear=False):
            with self.assertRaises(gi.CliError) as ctx:
                gi.main(["generate", "hello", "-o", "/tmp/x.png"])
        self.assertEqual(ctx.exception.exit_code, 2)


if __name__ == "__main__":
    unittest.main()
