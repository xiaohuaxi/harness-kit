[English](README.md) | **简体中文**

# gemini-image

零第三方依赖的跨端 Skill 与 Python CLI 工具，通过 Gemini Developer API（默认 **Nano Banana 3**，`gemini-nano-banana-3`）完成最高 8K 的高清生图、多图编辑、硬蒙版局部重绘、可编辑分层矢量 SVG 生成与纯图放大。

## 为什么做这个 Skill

Antigravity（`image-generator`）和 Codex（`image_gen__imagegen`）订阅内置的免费生图工具很适合低成本试错，但实际输出都被锁在 1K～1.2K 档位，也没有暴露放大、硬蒙版或分层 SVG 参数。本 Skill 用单个纯标准库脚本，为 **Claude Code**、**Codex** 和 **Antigravity（`agy`）** 统一开放 Nano Banana 3 全套 API 能力：

- **省钱工作流**：日常先用订阅内置工具免费出 1K～1.2K 草稿反复定稿，确认满意后再用本脚本 `upscale` 一步升到 2K、4K 或 8K。
- **全量能力覆盖**：支持 1K/2K/4K/8K 生图、多参考图融合（`-i` 可重复，最多 14 张）、原生透明背景 RGBA PNG（`--background transparent`）、二值 PNG 硬蒙版局部重绘（`--mask`）、可编辑分层矢量 SVG（`--svg`）、思考深度控制（`--thinking`）、Google 网页/图片搜索增强（`--search`）与纯图放大（`upscale`）。

## 计费与免费赠金说明

> **按量计费 API（`GEMINI_API_KEY`）**：本 Skill 直接调用 Gemini Developer API，费用计入你的 `GEMINI_API_KEY`（4K、8K 等高分辨率单张费用更高；未设置 `GEMINI_API_KEY` 时不会发起请求也不会扣费）。
>
> **如果你有 Google AI Pro / Ultra 订阅**：订阅本身附带每月 `$10 / $40 / $100` 的 Google Cloud / Gemini API 赠金，需要先领取并完成一次配置才会生效。你可以直接把 [`guides/google-ai-perks`](../../guides/google-ai-perks/README.zh-CN.md) 交给你的 Agent，让它自动帮你核查、领取赠金、设置消费上限并验证 `GEMINI_API_KEY`。

## 运行环境

- **Python**：仅需 Python 3.9+ 标准库（零第三方依赖；已覆盖 Python 3.9、3.12、3.13 及 `LC_ALL=C` 环境测试）。
- **认证**：环境变量 `GEMINI_API_KEY`。

## 安装方式

将 `skills/gemini-image` 目录复制或软链到目标 Agent 的 skill 目录即可：

| 宿主 | Skill 目录 |
| --- | --- |
| Claude Code | `~/.claude/skills/gemini-image` |
| Codex | `~/.agents/skills/gemini-image` |
| Antigravity（`agy`） | `~/.gemini/config/skills/gemini-image` |

```bash
# 示例：安装到 Claude Code 的 skill 目录（Codex 或 agy 请替换为对应路径）
mkdir -p ~/.claude/skills
cp -R skills/gemini-image ~/.claude/skills/gemini-image
```

本 Skill 的 `description` 压缩在约 30 个英文词以内，触发边界限定在高清出图、透明/蒙版编辑、分层 SVG 与图片放大，日常 1K 免费草稿迭代不会触发加载。

## 常用命令

```bash
# 1. 将已有图片（不限来源）纯图放大到 4K（支持 2K / 4K / 8K，默认 4K）
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py upscale draft.png --size 4K -o final.png

# 2. 生成 2K 16:9 原生透明背景 PNG
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  --size 2K --aspect-ratio 16:9 --background transparent \
  -o icon.png "Minimalist glass prism icon"

# 3. 硬蒙版局部重绘（白色=重绘，黑色=保持不变；自动将第一张 -i 标为 BASE_IMAGE）
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  -i photo.png --mask mask.png --size 2K \
  -o edited.png "Replace the masked area with a clean logo"

# 4. 多参考图融合 + Google 搜索增强 + 高思考深度
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  -i ref1.png -i ref2.png --search --thinking high --size 2K \
  -o scene.png "Combine the style of image 1 and character of image 2 in front of Tokyo Tower"

# 5. 生成可编辑分层矢量 SVG（落盘 diagram.svg，返回预览时同步保存 diagram.png）
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  --svg --thinking high --size 2K \
  -o diagram.svg "Clean layered architecture badge with editable text 'NB3'"
```

运行 `python3 skills/gemini-image/scripts/gemini_image.py --help`（或 `generate --help` / `upscale --help`）查看全部参数（含 `--prompt-file`、`--json`、`--model`、`--timeout`、`GEMINI_IMAGE_MODEL`、`GOOGLE_GEMINI_BASE_URL`）。

## 安全与契约要点

- **密钥保护**：拒绝 HTTP 重定向以防 `x-goog-api-key` 跨源转发；非本机回环的 `GOOGLE_GEMINI_BASE_URL` 强制 HTTPS；错误输出截断前先遮盖当前密钥。
- **严格格式与 SVG 校验**：输入与输出均按真实 PNG/JPEG/WebP 文件头识别（忽略服务端错标 MIME），严格校验 Base64，`--svg` 用 XML 解析器校验根元素为 `<svg>` 且缺主文件时明确报错，自动跳过 `thought: true` 思考中间产物。
- **防误覆盖与原子写盘**：经同目录临时文件原子写入，保留 `.jpeg` 后缀，多输出仅对同扩展名文件编号（`_1`、`_2`…）；拒绝覆盖输入图/蒙版图（含大小写别名与硬链接），也拒绝用自动改名后的派生路径覆盖既有文件。

## 运行测试

```bash
python3 skills/gemini-image/tests/test_gemini_image.py -v
# 或
python3 -m unittest discover -s skills/gemini-image/tests -p "test_*.py" -v
```

更多独立模块见 [harness-kit](https://github.com/xiaohuaxi/harness-kit)。
