[English](README.md) | **简体中文**

# harness-kit

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

面向 **Claude Code**、**Codex** 与 **Antigravity（`agy`）** 的独立 CLI 工具、跨端 Skill、安全钩子、自定义 Agent 角色、Agent 可执行操作指南与可复用组件套件。

> 本仓库只收录独立自包含、零第三方依赖（仅 Python 标准库 / 系统原生 Bash）的实用模块，可直接按需接入你现有的 Coding Agent 环境，无需照搬整套个人配置文件。

---

## 收录内容

| 分类 | 模块 | 功能简介 | 入口文档 |
| --- | --- | --- | --- |
| **Tools** | `agy-quota-wakeup` | Antigravity 周额度（`gemini-weekly` 与 `3p-weekly`）零消耗定时探测与最小 Chat-only 自动唤醒守护工具（支持 macOS `launchd` 与 Linux/WSL2 `systemd --user`）。 | [`tools/agy-quota-wakeup/README.zh-CN.md`](tools/agy-quota-wakeup/README.zh-CN.md) |
| **Tools** | `agy-statusline` | Antigravity CLI（`agy`）的柔和 256 色 6 段 `statusLine` 状态栏脚本，支持 5h 启发式预警、transcript `CHECKPOINT` 兜底统计与配额缓存原子持久化。 | [`tools/agy-statusline/README.zh-CN.md`](tools/agy-statusline/README.zh-CN.md) |
| **Tools** | `claude-statusline` | Claude Code 的柔和 256 色 6 段 `statusLine` 状态栏脚本，兼容订阅配额与 API Key / 第三方后端优雅降级，并支持可选配额变更日志。 | [`tools/claude-statusline/README.zh-CN.md`](tools/claude-statusline/README.zh-CN.md) |
| **Tools** | `codex-quota-wakeup` | Codex CLI（ChatGPT 订阅）周额度零消耗定时探测与隔离只读最小唤醒守护工具（支持 macOS `launchd` 与 Linux/WSL2 `systemd --user`）。 | [`tools/codex-quota-wakeup/README.zh-CN.md`](tools/codex-quota-wakeup/README.zh-CN.md) |
| **Hooks** | `agy-agent-depth-guard` | Antigravity CLI（`agy`）子代理委派的严格 fail-closed `PreToolUse` 深度守卫钩子，基于父链溯源拦截超限 `invoke_subagent` 递归委派。 | [`hooks/agy-agent-depth-guard/README.zh-CN.md`](hooks/agy-agent-depth-guard/README.zh-CN.md) |
| **Hooks** | `agy-goal-guard` | Antigravity CLI（`agy`）内置 `/goal` 续跑的 fail-open `PreInvocation` 伴生保护钩子，提供可配置单回合软收口（默认第 `8` 次）、硬熔断（第 `9` 次）与残留目标识别提醒。 | [`hooks/agy-goal-guard/README.zh-CN.md`](hooks/agy-goal-guard/README.zh-CN.md) |
| **Hooks** | `agy-skill-recovery` | Antigravity CLI（`agy`）的 fail-open `PreInvocation` + `PreToolUse` 压缩后 Skill 恢复钩子，向模型呈报候选清单与上下文占用，由模型自主决定保留重载或卸载。 | [`hooks/agy-skill-recovery/README.zh-CN.md`](hooks/agy-skill-recovery/README.zh-CN.md) |
| **Hooks** | `claude-skill-recovery` | Claude Code 的 fail-open `SessionStart`（`matcher: "compact"`）压缩后 Skill 治理与恢复钩子，补齐原生 `invoked_skills` 缺口并附超 20K 截断预警与双分支状态机，由模型自主决定沿用、`Read` 救回或忽略。 | [`hooks/claude-skill-recovery/README.zh-CN.md`](hooks/claude-skill-recovery/README.zh-CN.md) |
| **Hooks** | `codex-agent-depth-guard` | Codex CLI 多智能体（`multi_agent_v2`）的严格 fail-closed `PreToolUse` 深度守卫钩子，基于 transcript 权威深度拦截超限 `spawn_agent` 递归委派。 | [`hooks/codex-agent-depth-guard/README.zh-CN.md`](hooks/codex-agent-depth-guard/README.zh-CN.md) |
| **Hooks** | `codex-skill-recovery` | Codex CLI 的 fail-open `SessionStart`（`compact|resume`）压缩后 Skill 恢复钩子，在硬 token 预算内呈报候选清单与上下文占用，由模型自主决定保留重载或卸载。 | [`hooks/codex-skill-recovery/README.zh-CN.md`](hooks/codex-skill-recovery/README.zh-CN.md) |
| **Skills** | `agy-run` | 通过 `agy acp` 执行有界 Antigravity（Gemini）任务的跨端 Skill 与纯标准库 runner，支持 `--resume`、运行中 `--steer`、`--cancel`、三档沙箱核验与 `--list-models`。 | [`skills/agy-run/README.zh-CN.md`](skills/agy-run/README.zh-CN.md) |
| **Skills** | `claude-repo-memory-setup` | 零第三方依赖的跨端 Skill 与 Bash 工具，将 Claude Code 默认项目记忆安全迁入 `<repo>/.agents/memory/` 并原位建链回指，附严格 fail-closed Git/SVN 边界防护。 | [`skills/claude-repo-memory-setup/README.zh-CN.md`](skills/claude-repo-memory-setup/README.zh-CN.md) |
| **Skills** | `claude-run` | 通过双向 `stream-json` 执行有界 Claude Code（`claude -p`）任务的跨端 Skill 与纯标准库 runner，支持 `--resume`、运行中 `--steer`、`--cancel`、后台任务排空、三档沙箱、外置 profile 与 `--list-models`。 | [`skills/claude-run/README.zh-CN.md`](skills/claude-run/README.zh-CN.md) |
| **Skills** | `codex-run` | 通过 `codex app-server` 执行有界 Codex 任务的跨端 Skill 与纯标准库 runner，支持 `--resume`、运行中 `--steer`、`--cancel`、防早退子 Agent 排空、外置 profile 与 `--list-models`。 | [`skills/codex-run/README.zh-CN.md`](skills/codex-run/README.zh-CN.md) |
| **Skills** | `gemini-image` | 通过 `GEMINI_API_KEY` 调用 Gemini 图像 API（Nano Banana 3）的跨端 Skill 与纯标准库 CLI，支持最高 8K 生图、多图/硬蒙版编辑、可编辑分层矢量 SVG 与纯图放大。 | [`skills/gemini-image/README.zh-CN.md`](skills/gemini-image/README.zh-CN.md) |
| **Agents** | `codex-runner` | 与模型版本解耦的轻量 Codex CLI（`multi_agent_v2`）自定义子代理角色（`runner`），用于前台执行长耗时命令（如 `agy-run`、`claude-run`、`codex-run`）直至退出并通过 `wait_agent` 唤醒父会话。 | [`agents/codex-runner/README.zh-CN.md`](agents/codex-runner/README.zh-CN.md) |
| **Guides** | `google-ai-perks` | 给 AI Agent 直接读取执行的 Google AI Pro / Ultra 订阅福利全量核查、领取、配置与验收指南（Cloud 赠金、Colab GPU 算力、Flow、云盘、YouTube 等）。 | [`guides/google-ai-perks/README.zh-CN.md`](guides/google-ai-perks/README.zh-CN.md) |

---

## 快速开始

先将仓库克隆到本地任意目录：

```bash
git clone https://github.com/xiaohuaxi/harness-kit.git
cd harness-kit
```

### 1. 安装周额度自动唤醒工具（`tools/agy-quota-wakeup`、`tools/codex-quota-wakeup`）

Antigravity 与 Codex 的周额度窗口在到期或官方重置后，需要发出新一轮首条请求才开始 7 天倒计时。这两个单文件工具平时零 Token 探测，仅在检测到未激活的漂移窗口时发起一次隔离最小唤醒请求：

```bash
mkdir -p ~/.local/bin

# Antigravity（要求 Python 3.9+ 与已登录的 agy >= 1.5.8）
cp tools/agy-quota-wakeup/agy-quota-wakeup ~/.local/bin/
chmod +x ~/.local/bin/agy-quota-wakeup
~/.local/bin/agy-quota-wakeup install
~/.local/bin/agy-quota-wakeup status

# Codex CLI（要求 Python 3.9+ 与已登录的 codex >= 0.158.0）
cp tools/codex-quota-wakeup/codex-quota-wakeup ~/.local/bin/
chmod +x ~/.local/bin/codex-quota-wakeup
~/.local/bin/codex-quota-wakeup install
~/.local/bin/codex-quota-wakeup status
```

更多参数、代理自动继承、多机错峰 `--minute-offset` 以及 Linux/WSL2 `systemd --user` 说明见各自 README：
- [`tools/agy-quota-wakeup/README.zh-CN.md`](tools/agy-quota-wakeup/README.zh-CN.md)
- [`tools/codex-quota-wakeup/README.zh-CN.md`](tools/codex-quota-wakeup/README.zh-CN.md)

### 2. 安装 Antigravity 状态栏（`tools/agy-statusline`）

复制脚本（要求 Bash 3.2+ 与 Python 3.9+，`git` 可选），并在 `~/.gemini/antigravity-cli/settings.json` 中启用 `statusLine`：

```bash
mkdir -p ~/.gemini/antigravity-cli
cp tools/agy-statusline/agy-statusline ~/.gemini/antigravity-cli/agy-statusline
chmod +x ~/.gemini/antigravity-cli/agy-statusline
```

```json
{
  "statusLine": {
    "enabled": true,
    "type": "command",
    "command": "~/.gemini/antigravity-cli/agy-statusline"
  }
}
```

路径缩写别名（`AGY_STATUSLINE_PATH_ALIASES`）、可选配额变更日志（`AGY_STATUSLINE_QUOTA_LOG`）与本地状态文件说明见 [`tools/agy-statusline/README.zh-CN.md`](tools/agy-statusline/README.zh-CN.md)。

### 3. 安装 Claude Code 状态栏（`tools/claude-statusline`）

复制脚本（要求 Bash 3.2+ 与 Python 3.9+，`git` 可选）到 `${CLAUDE_CONFIG_DIR:-$HOME/.claude}`，并在 `~/.claude/settings.json`（或 `${CLAUDE_CONFIG_DIR}/settings.json`）中启用 `statusLine`：

```bash
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
mkdir -p "$CLAUDE_DIR"
cp tools/claude-statusline/claude-statusline "$CLAUDE_DIR/claude-statusline"
chmod +x "$CLAUDE_DIR/claude-statusline"
```

```json
{
  "statusLine": {
    "type": "command",
    "command": "bash \"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/claude-statusline\""
  }
}
```

路径缩写别名（`CLAUDE_STATUSLINE_PATH_ALIASES`）、可选配额变更日志（`CLAUDE_STATUSLINE_QUOTA_LOG`）与状态目录说明（`CLAUDE_STATUSLINE_STATE_DIR`）见 [`tools/claude-statusline/README.zh-CN.md`](tools/claude-statusline/README.zh-CN.md)。

### 4. 安装 Antigravity 子代理深度守卫钩子（`hooks/agy-agent-depth-guard`）

复制钩子脚本（要求 Python 3.9+ 与支持 `PreToolUse` hooks 的 Antigravity CLI `agy`），并在 `~/.gemini/config/hooks.json` 中注册：

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-agent-depth-guard/agy-agent-depth-guard.py ~/.gemini/config/hooks/agy-agent-depth-guard.py
chmod +x ~/.gemini/config/hooks/agy-agent-depth-guard.py
```

```json
{
  "agy-agent-depth-guard": {
    "PreToolUse": [
      {
        "matcher": "invoke_subagent",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.gemini/config/hooks/agy-agent-depth-guard.py"
          }
        ]
      }
    ]
  }
}
```

深度层级规则（`AGY_MAX_AGENT_DEPTH` 默认 `2`，即 3 层封顶）与 fail-closed 拦截边界见 [`hooks/agy-agent-depth-guard/README.zh-CN.md`](hooks/agy-agent-depth-guard/README.zh-CN.md)。

### 5. 安装 Antigravity `/goal` 续跑上限保护钩子（`hooks/agy-goal-guard`）

复制钩子脚本（要求 Python 3.9+ 与支持 `PreInvocation` hooks 的 Antigravity CLI `agy`），并在 `~/.gemini/config/hooks.json` 中注册：

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-goal-guard/agy-goal-guard.py ~/.gemini/config/hooks/agy-goal-guard.py
chmod +x ~/.gemini/config/hooks/agy-goal-guard.py
```

```json
{
  "agy-goal-guard": {
    "PreInvocation": [
      {
        "type": "command",
        "command": "python3 ~/.gemini/config/hooks/agy-goal-guard.py",
        "timeout": 5
      }
    ]
  }
}
```

可配置续跑上限（`AGY_GOAL_GUARD_MAX_CONTINUATIONS` 默认 `8`，第 `8` 次软收口、第 `9` 次硬熔断，卡在 `agy 1.5.30` 原生 10 次封顶前）、`/rewind` 与压缩处理以及残留目标识别见 [`hooks/agy-goal-guard/README.zh-CN.md`](hooks/agy-goal-guard/README.zh-CN.md)。

### 6. 安装 Antigravity 压缩后 Skill 恢复钩子（`hooks/agy-skill-recovery`）

复制钩子脚本（要求 Python 3.9+ 与支持 `PreInvocation`、`PreToolUse` hooks 的 Antigravity CLI `agy`），并在 `~/.gemini/config/hooks.json` 中同时注册两个钩子：

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-skill-recovery/agy-skill-recovery.py ~/.gemini/config/hooks/agy-skill-recovery.py
chmod +x ~/.gemini/config/hooks/agy-skill-recovery.py
```

```json
{
  "agy-skill-recovery": {
    "PreInvocation": [
      {
        "type": "command",
        "command": "python3 ~/.gemini/config/hooks/agy-skill-recovery.py"
      }
    ],
    "PreToolUse": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.gemini/config/hooks/agy-skill-recovery.py"
          }
        ]
      }
    ]
  }
}
```

可选自动压缩阈值显示（`AGY_CLI_AUTO_COMPACT_OVERRIDE`）、双钩子协作流程与已知边界见 [`hooks/agy-skill-recovery/README.zh-CN.md`](hooks/agy-skill-recovery/README.zh-CN.md)。

### 7. 安装 Claude Code 压缩后 Skill 恢复钩子（`hooks/claude-skill-recovery`）

复制钩子脚本（要求 Python 3.9+ 与支持 `SessionStart` hooks 的 Claude Code），并在 `~/.claude/settings.json` 的 `hooks.SessionStart` 数组中追加注册：

```bash
mkdir -p ~/.claude/hooks
cp hooks/claude-skill-recovery/claude-skill-recovery.py ~/.claude/hooks/claude-skill-recovery.py
chmod +x ~/.claude/hooks/claude-skill-recovery.py
```

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "compact",
        "hooks": [
          {
            "type": "command",
            "command": "\"$HOME/.claude/hooks/claude-skill-recovery.py\"",
            "timeout": 10,
            "statusMessage": "claude-skill-recovery: let model recover skills after compaction"
          }
        ]
      }
    ]
  }
}
```

围绕原生 `invoked_skills` 的双分支状态机、Subagent 严格隔离、超 20K 截断预警与已知边界见 [`hooks/claude-skill-recovery/README.zh-CN.md`](hooks/claude-skill-recovery/README.zh-CN.md)。

### 8. 安装 Codex 多智能体深度守卫钩子（`hooks/codex-agent-depth-guard`）

复制钩子脚本（要求 Python 3.9+ 与支持 `PreToolUse` hooks 的 Codex CLI），并在 `${CODEX_HOME:-$HOME/.codex}/config.toml`（默认 `~/.codex/config.toml`）中挂载：

```bash
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
mkdir -p "$CODEX_DIR/hooks"
cp hooks/codex-agent-depth-guard/codex-agent-depth-guard.py "$CODEX_DIR/hooks/codex-agent-depth-guard.py"
chmod +x "$CODEX_DIR/hooks/codex-agent-depth-guard.py"
```

```toml
[features]
hooks = true
enable_fanout = false

[[hooks.PreToolUse]]
matcher = "spawn_agent$"

[[hooks.PreToolUse.hooks]]
type = "command"
command = '"${CODEX_HOME:-$HOME/.codex}/hooks/codex-agent-depth-guard.py"'
statusMessage = "codex-agent-depth-guard: enforce subagent depth limit"
timeout = 10
```

深度层级规则（`CODEX_MAX_AGENT_DEPTH` 默认 `2`，即 3 层封顶）与 fail-closed 拦截边界见 [`hooks/codex-agent-depth-guard/README.zh-CN.md`](hooks/codex-agent-depth-guard/README.zh-CN.md)。

### 9. 安装 Codex 压缩后 Skill 恢复钩子（`hooks/codex-skill-recovery`）

复制钩子脚本（要求 Python 3.9+ 与支持 `SessionStart` hooks 的 Codex CLI），并在 `${CODEX_HOME:-$HOME/.codex}/config.toml`（默认 `~/.codex/config.toml`；或改用 `hooks.json`，同一配置层二选一）中挂载：

```bash
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
mkdir -p "$CODEX_DIR/hooks"
cp hooks/codex-skill-recovery/codex-skill-recovery.py "$CODEX_DIR/hooks/codex-skill-recovery.py"
chmod +x "$CODEX_DIR/hooks/codex-skill-recovery.py"
```

```toml
[[hooks.SessionStart]]
matcher = "compact|resume"

[[hooks.SessionStart.hooks]]
type = "command"
command = 'python3 "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"'
statusMessage = "codex-skill-recovery: let model recover skills after compaction"
```

首次启用需在 Codex TUI 中确认 Hook Trust（`0.172.0+`，非交互场景传 `--dangerously-bypass-hook-trust`）。`hooks.json` 备选写法、可选 `additionalContextLimit` 与已知边界见 [`hooks/codex-skill-recovery/README.zh-CN.md`](hooks/codex-skill-recovery/README.zh-CN.md)。

### 10. 安装跨端执行 Skill（`skills/agy-run`、`skills/claude-run`、`skills/codex-run`）

三个 Skill 均要求 POSIX 平台（macOS、Linux 或 WSL2）、Python 3.9+ 及对应的本地 CLI（`agy` / `claude` / `codex`）。将各自目录复制或软链到目标宿主的 skill 目录：

| 宿主 | Skill 目录 |
| --- | --- |
| Claude Code | `~/.claude/skills/<skill>` |
| Codex | `~/.agents/skills/<skill>` |
| Antigravity（`agy`） | `~/.gemini/config/skills/<skill>` |

```bash
# 示例：安装到 Claude Code 的 skill 目录（Codex 或 agy 请替换为对应目录）
mkdir -p ~/.claude/skills
cp -R skills/agy-run ~/.claude/skills/agy-run
cp -R skills/claude-run ~/.claude/skills/claude-run
cp -R skills/codex-run ~/.claude/skills/codex-run

# agy-run（首次运行前必做：在 ~/.gemini/config/agents 初始化 6 份托管 agent 定义）
python3 ~/.claude/skills/agy-run/scripts/agy_run.py --install-agents
python3 ~/.claude/skills/agy-run/scripts/agy_run.py --list-models

# claude-run（通过官方 OAuth 或 --profile <name> 查询可用模型；Linux/WSL2 下 --write 需安装 bubblewrap 与 socat）
python3 ~/.claude/skills/claude-run/scripts/claude_run.py --list-models

# codex-run（查看本地 models_cache.json 可用模型，外置配置可加 --profile <name>）
python3 ~/.claude/skills/codex-run/scripts/codex_run.py --list-models
```

完整参数（`--write`、`--yolo`、`--resume`、`--steer`、`--cancel`、`--profile`）、沙箱实证范围与架构说明见各自 README：
- [`skills/agy-run/README.zh-CN.md`](skills/agy-run/README.zh-CN.md)
- [`skills/claude-run/README.zh-CN.md`](skills/claude-run/README.zh-CN.md)
- [`skills/codex-run/README.zh-CN.md`](skills/codex-run/README.zh-CN.md)

### 11. 安装 Claude Code 仓库记忆迁移工具（`skills/claude-repo-memory-setup`）

要求 POSIX 平台（macOS、Linux 或 WSL2）与 Bash 3.2+（`git`/`svn` 按需使用）。将目录复制或软链到目标宿主的 skill 目录（路径同上），并按需把脚本软链进 `PATH`：

```bash
mkdir -p ~/.claude/skills ~/.local/bin
cp -R skills/claude-repo-memory-setup ~/.claude/skills/claude-repo-memory-setup
ln -s "$HOME/.claude/skills/claude-repo-memory-setup/claude-repo-memory-setup.sh" ~/.local/bin/claude-repo-memory-setup

# 只读预检，再将项目默认的 Claude 自动记忆安全迁入 <repo>/.agents/memory/ 并原位建链
claude-repo-memory-setup --check-only /path/to/repo
claude-repo-memory-setup /path/to/repo
```

与原生 `autoMemoryDirectory` 的对比、fail-closed Git/SVN 边界防护、Skill 显式调用（`/claude-repo-memory-setup` / `$claude-repo-memory-setup`）以及给 Codex / `agy` 的按需查阅片段见 [`skills/claude-repo-memory-setup/README.zh-CN.md`](skills/claude-repo-memory-setup/README.zh-CN.md)。

### 12. 安装 Gemini 高清生图与放大工具（`skills/gemini-image`）

要求 Python 3.9+（仅标准库）与 `GEMINI_API_KEY` 环境变量。将 `skills/gemini-image` 复制或软链到目标宿主的 skill 目录（路径同上）：

```bash
mkdir -p ~/.claude/skills
cp -R skills/gemini-image ~/.claude/skills/gemini-image

# 推荐工作流：先用免费订阅出 1K 草稿定稿，再用 API 一步放大到 4K
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py upscale draft.png --size 4K -o final.png

# 直接生成 2K 原生透明背景 PNG 或可编辑分层矢量 SVG
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  --size 2K --aspect-ratio 16:9 --background transparent -o icon.png "Minimalist glass prism icon"
python3 ~/.claude/skills/gemini-image/scripts/gemini_image.py generate \
  --svg --thinking high --size 2K -o diagram.svg "Clean layered badge with text 'NB3'"
```

> **计费与 Google AI 订阅赠金提示**：本 Skill 通过 `GEMINI_API_KEY` 按量计费（未配置密钥时不会产生调用或费用）。如果你是 Google AI Pro / Ultra 订阅用户，可先将 [`guides/google-ai-perks/README.zh-CN.md`](guides/google-ai-perks/README.zh-CN.md) 交给你的 Agent，自动领取并配置每月 `$10 / $40 / $100` 的 Google Cloud / Gemini API 赠金后再使用。

更多能力（最多 14 张参考图融合、二值 PNG `--mask` 局部重绘、`--search` 搜索增强、`--thinking` 思考深度与安全防护）见 [`skills/gemini-image/README.zh-CN.md`](skills/gemini-image/README.zh-CN.md)。

### 13. 安装 Codex 自定义执行角色（`agents/codex-runner`）

安装与模型版本解耦的轻量 `runner` 子代理角色（锁定 `low` 思考深度并关闭多余能力），供 Codex `multi_agent_v2` 主会话将外部 CLI（`agy-run`、`claude-run`、`codex-run`）与原生子代理统一纳入 `wait_agent` 完成唤醒，并由父会话经 `.sid` 直连 `--steer` / `--cancel`。请将 `runner.toml` 复制为**普通实体文件**（**切勿建软链**——Codex 在 `spawn_agent` 运行时以 `O_NOFOLLOW` 打开角色文件）：

```bash
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
mkdir -p "$CODEX_DIR/agents"
cp agents/codex-runner/runner.toml "$CODEX_DIR/agents/runner.toml"
codex debug prompt-input | grep -F "runner"
```

完整配合方式、回退方案与验证说明见 [`agents/codex-runner/README.zh-CN.md`](agents/codex-runner/README.zh-CN.md)。

### 14. 使用 Agent 操作指南（`guides/google-ai-perks`）

直接把 [`guides/google-ai-perks/google-ai-perks-agent-guide.zh-CN.md`](guides/google-ai-perks/google-ai-perks-agent-guide.zh-CN.md) 交给你的 AI Agent（Antigravity / Claude Code / Codex），让它按指南帮你自动核查、领取并验收 Google AI 订阅福利。详情见 [`guides/google-ai-perks/README.zh-CN.md`](guides/google-ai-perks/README.zh-CN.md)。

---

## 运行测试

所有工具、钩子与 Skill 均自带基于 Python `unittest` 的独立测试：

```bash
python3 agents/codex-runner/test_runner_role.py -v
python3 tools/agy-quota-wakeup/test_agy_quota_wakeup.py -v
python3 tools/agy-statusline/test_agy_statusline.py -v
python3 tools/claude-statusline/test_claude_statusline.py -v
python3 tools/codex-quota-wakeup/test_codex_quota_wakeup.py -v
python3 hooks/agy-agent-depth-guard/test_agy_agent_depth_guard.py -v
python3 hooks/agy-goal-guard/test_agy_goal_guard.py -v
python3 hooks/agy-skill-recovery/test_agy_skill_recovery.py -v
python3 hooks/claude-skill-recovery/test_claude_skill_recovery.py -v
python3 hooks/codex-agent-depth-guard/test_codex_agent_depth_guard.py -v
python3 hooks/codex-skill-recovery/test_codex_skill_recovery.py -v
python3 skills/agy-run/tests/test_agy_run.py -v
python3 skills/claude-repo-memory-setup/tests/test_claude_repo_memory_setup.py -v
python3 skills/claude-run/tests/test_claude_run.py -v
python3 skills/codex-run/tests/test_codex_run.py -v
python3 skills/gemini-image/tests/test_gemini_image.py -v
```

---

## 开源协议

本项目基于 [Apache License 2.0](LICENSE) 开源。
