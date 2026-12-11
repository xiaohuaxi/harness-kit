---
name: gemini-image
description: Generate, edit, layer-SVG, or upscale images via Gemini API (GEMINI_API_KEY) up to 8K. Load for 2K/4K/8K output, transparent/masked edits, layered SVG, or upscaling; skip for routine free 1K drafts.
---

# gemini-image

Run `<skill-dir>/scripts/gemini_image.py` to call the Gemini Developer API (default `gemini-nano-banana-3`, auth via `GEMINI_API_KEY`) for high-resolution image generation, multi-reference or masked editing, layered SVG generation, and image-only upscaling.

## Recommended workflow

- Draft free, then upscale: iterate on 1K drafts with your free subscription tool (e.g. `image-generator` in agy), then run `upscale` to 2K / 4K / 8K once approved.
- Direct high-res or specialized output: use `generate` when you need dense text/fine detail at 2K–8K, explicit `--background transparent`, hard `--mask` edits, `--svg` layered vectors, Google Search grounding (`--search`), or multi-image fusion (repeatable `-i`, up to 14 references).
- `upscale` works on any local PNG, JPEG, or WebP regardless of source; inspect transparent outputs visually to confirm transparency.

## Quick commands

```bash
# 1. Upscale an existing image (2K / 4K / 8K, default 4K; image-only request)
python3 <skill-dir>/scripts/gemini_image.py upscale /path/to/draft.png --size 4K -o /path/to/final.png

# 2. Generate high-res or transparent PNG (default 2K; optional --thinking minimal|medium|high, --search)
python3 <skill-dir>/scripts/gemini_image.py generate \
  --size 2K --aspect-ratio 16:9 --background transparent \
  -o /path/to/out.png "Your prompt"

# 3. Edit with reference images (-i repeatable) and optional binary PNG --mask (white=edit, black=keep)
python3 <skill-dir>/scripts/gemini_image.py generate \
  -i /path/to/base.png --mask /path/to/mask.png --size 2K \
  -o /path/to/edited.png "Replace the masked area with ..."

# 4. Generate an editable layered SVG (saves out.svg plus out.png preview when returned)
python3 <skill-dir>/scripts/gemini_image.py generate --svg --thinking high --size 2K \
  -o /path/to/diagram.svg "Clean layered diagram of ..."
```

## Key contracts

- Billing: uses `GEMINI_API_KEY` pay-as-you-go; higher resolutions cost more—only use `8K` when explicitly requested.
- Image-only upscaling: `upscale` sends no text part (rejected by upstream API).
- Output safety: files are written atomically with extensions aligned to actual returned bytes (`.jpeg` preserved; multiple same-extension outputs numbered `_1`, `_2`, ...). Refuses to overwrite inputs/masks or pre-existing files hit by derived names. Use `--json` for structured paths and dimensions.
- Overrides: `--model` or `GEMINI_IMAGE_MODEL`; `GOOGLE_GEMINI_BASE_URL` (HTTPS required off-localhost); `--prompt-file` or stdin for long prompts. Run `--help` for all flags.
