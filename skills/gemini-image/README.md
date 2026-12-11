**English** | [简体中文](README.zh-CN.md)

# gemini-image

A self-contained, zero-dependency skill and Python CLI for generating, editing, layering SVGs, and upscaling images up to 8K via the Gemini Developer API (defaulting to **Nano Banana 3**, `gemini-nano-banana-3`).

## Why This Exists

Built-in subscription image tools in Antigravity (`image-generator`) and Codex (`image_gen__imagegen`) are convenient for free iteration, but cap output around 1K–1.2K and do not expose upscaling, hard masks, or layered SVG controls. This skill unlocks the full Nano Banana 3 API for **Claude Code**, **Codex**, and **Antigravity (`agy`)** with a single stdlib-only script:

- **Cost-efficient workflow**: iterate on 1K–1.2K drafts using your subscription's built-in tool for free, then run `upscale` once approved to jump straight to 2K, 4K, or 8K.
- **Full Nano Banana 3 API coverage**: 1K/2K/4K/8K generation, multi-reference fusion (up to 14 `-i` inputs), native RGBA transparency (`--background transparent`), hard binary-mask editing (`--mask`), editable layered SVG output (`--svg`), visual thinking depth (`--thinking`), Google Search grounding (`--search`), and image-only upscaling (`upscale`).

## Billing & Free Credits Note

> **Pay-as-you-go API (`GEMINI_API_KEY`)**: This skill calls the Gemini Developer API directly and bills against your `GEMINI_API_KEY` (higher resolutions such as 4K and 8K cost more; nothing is billed if `GEMINI_API_KEY` is unset).
>
> **Have Google AI Pro or Ultra?** Your subscription already includes monthly Google Cloud / Gemini API credits (`$10 / $40 / $100` per month), which must be claimed and configured once before taking effect. Point your agent to [`guides/google-ai-perks`](../../guides/google-ai-perks/README.md) to claim those credits, cap spending safely, and verify your `GEMINI_API_KEY` automatically.

## Requirements

- **Python**: 3.9+ standard library only (zero third-party packages; tested on Python 3.9, 3.12, and 3.13, including `LC_ALL=C`).
- **Auth**: `GEMINI_API_KEY` environment variable.

## Installation

Copy or symlink `skills/gemini-image` into your agent's skill directory:

| Agent | Skill Directory |
| --- | --- |
| Claude Code | `~/.claude/skills/gemini-image` |
| Codex | `~/.agents/skills/gemini-image` |
| Antigravity (`agy`) | `~/.gemini/config/skills/gemini-image` |

```bash
# Example: install for Claude Code (adjust target for Codex or agy)
mkdir -p ~/.claude/skills
cp -R skills/gemini-image ~/.claude/skills/gemini-image
```

The skill's `description` is kept ultra-short (~30 words) and scoped to high-res output, transparent/masked edits, layered SVG, or upscaling so it does not trigger on routine free 1K drafts.

## Quick Commands

```bash
# 1. Upscale an existing draft (from any source) to 4K (2K / 4K / 8K, default 4K; image-only)
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py upscale draft.png --size 4K -o final.png

# 2. Generate 2K 16:9 with native alpha transparency
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  --size 2K --aspect-ratio 16:9 --background transparent \
  -o icon.png "Minimalist glass prism icon"

# 3. Hard-masked local edit (white=edit, black=preserve; tags first -i as BASE_IMAGE)
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  -i photo.png --mask mask.png --size 2K \
  -o edited.png "Replace the masked area with a clean logo"

# 4. Multi-reference fusion + Google Search grounding + thinking level
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  -i ref1.png -i ref2.png --search --thinking high --size 2K \
  -o scene.png "Combine the style of image 1 and character of image 2 in front of Tokyo Tower"

# 5. Editable layered SVG (writes diagram.svg plus diagram.png preview when returned)
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  --svg --thinking high --size 2K \
  -o diagram.svg "Clean layered architecture badge with editable text 'NB3'"
```

Run `python3 skills/gemini-image/scripts/gemini_image.py --help` (or `generate --help` / `upscale --help`) for all flags (`--prompt-file`, `--json`, `--model`, `--timeout`, `GEMINI_IMAGE_MODEL`, `GOOGLE_GEMINI_BASE_URL`).

## Safety & Contract Highlights

- **Credential protection**: refuses HTTP redirects so `x-goog-api-key` is never forwarded cross-origin, enforces `https://` for non-localhost `GOOGLE_GEMINI_BASE_URL`, and redacts the active API key before printing error details.
- **Strict format & SVG validation**: inspects actual PNG/JPEG/WebP magic bytes on both input and output (ignoring mislabeled MIME types), validates Base64 strictly, parses the XML root element for `--svg` (failing if the SVG artifact is missing), and skips `thought: true` intermediate parts.
- **Non-destructive output**: writes atomically via same-directory temp files, preserves `.jpeg`, numbers only same-extension multi-image outputs (`_1`, `_2`, ...), refuses to overwrite inputs/masks (including case-insensitive or hardlink aliases via `samefile`), and refuses to clobber existing files hit by derived output names.

## Running Tests

```bash
python3 skills/gemini-image/tests/test_gemini_image.py -v
# or
python3 -m unittest discover -s skills/gemini-image/tests -p "test_*.py" -v
```

For other modules in this kit, see [harness-kit](https://github.com/xiaohuaxi/harness-kit).
