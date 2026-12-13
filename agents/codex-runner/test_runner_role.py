#!/usr/bin/env python3
"""Static validation tests for agents/codex-runner/runner.toml."""

import json
import sys
import unittest
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

ROLE_DIR = Path(__file__).resolve().parent
ROLE_FILE = ROLE_DIR / "runner.toml"


def _parse_toml_fallback(raw: str) -> dict:
    """Minimal stdlib TOML parser for Python 3.9/3.10 CI (covers tables, strings, multiline strings, bools)."""
    root = {}
    current = root
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            target = root
            for part in section.split("."):
                part = part.strip()
                target = target.setdefault(part, {})
            current = target
            continue
        if "=" not in line:
            raise ValueError(f"Unsupported TOML line: {line!r}")
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if val.startswith('"""'):
            rest = val[3:]
            if '"""' in rest:
                body = rest.split('"""', 1)[0]
            else:
                chunks = [rest] if rest else []
                while i < len(lines):
                    nxt = lines[i]
                    i += 1
                    if '"""' in nxt:
                        before = nxt.split('"""', 1)[0]
                        chunks.append(before)
                        break
                    chunks.append(nxt)
                body = "\n".join(chunks)
            current[key] = body
        elif val.startswith('"') and val.endswith('"'):
            current[key] = json.loads(val)
        elif val in ("true", "false"):
            current[key] = val == "true"
        else:
            raise ValueError(f"Unsupported TOML value for {key!r}: {val!r}")
    return root


def _parse_toml(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    if tomllib is not None:
        return tomllib.loads(raw)
    return _parse_toml_fallback(raw)


class TestCodexRunnerRole(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(ROLE_FILE.is_file(), f"missing {ROLE_FILE}")
        self.data = _parse_toml(ROLE_FILE)

    def test_identity_and_non_empty_metadata(self) -> None:
        self.assertEqual(self.data.get("name"), "runner")
        desc = self.data.get("description")
        self.assertIsInstance(desc, str)
        self.assertTrue(desc.strip())
        instr = self.data.get("developer_instructions")
        self.assertIsInstance(instr, str)
        self.assertTrue(instr.strip())

    def test_model_not_hardcoded_and_effort_locked_low(self) -> None:
        self.assertNotIn("model", self.data, "runner.toml must stay model-agnostic")
        self.assertEqual(self.data.get("model_reasoning_effort"), "low")

    def test_trimmed_capabilities_preserve_shell(self) -> None:
        features = self.data.get("features")
        self.assertIsInstance(features, dict)
        for disabled_key in ("apps", "plugins", "memory_tool", "request_permissions_tool"):
            self.assertIs(features.get(disabled_key), False, f"expected {disabled_key}=false")
        self.assertNotEqual(features.get("shell_tool"), False, "shell_tool must remain enabled")

        skills = self.data.get("skills")
        self.assertIsInstance(skills, dict)
        self.assertIs(skills.get("include_instructions"), False)

    def test_instructions_cover_core_invariants(self) -> None:
        instr = self.data["developer_instructions"]
        self.assertIn("exit_code", instr)
        self.assertIn("spawn_agent", instr)
        self.assertIn("write_stdin", instr)
        self.assertIn("-o", instr)

    def test_docs_exist_and_have_no_private_path_leaks(self) -> None:
        for name in ("README.md", "README.zh-CN.md", "runner.toml"):
            p = ROLE_DIR / name
            self.assertTrue(p.is_file(), f"missing {p}")
            text = p.read_text(encoding="utf-8")
            # Construct marker tokens dynamically so public-sync privacy scans
            # do not false-positive on this test file itself.
            for forbidden in ("/" + "Users/", "/" + "home/", ".har" + "ness", "pri" + "vate/"):
                self.assertNotIn(forbidden, text, f"unexpected private reference {forbidden!r} in {name}")

    def test_fallback_parser_matches_tomllib(self) -> None:
        raw = ROLE_FILE.read_text(encoding="utf-8")
        parsed_fallback = _parse_toml_fallback(raw)
        if tomllib is not None:
            self.assertEqual(parsed_fallback, tomllib.loads(raw))
        else:
            self.assertEqual(parsed_fallback.get("name"), "runner")


if __name__ == "__main__":
    unittest.main()
