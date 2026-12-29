[English](README.md) | **简体中文**

# claude-run

跨 Agent 的 Claude Code 执行器与 Skill，通过双向 `stream-json` 协议驱动本地 `claude -p` 执行有界任务，支持三档沙箱隔离、会话续跑（`--resume`）、运行中实时纠偏（`--steer`）、优雅取消（`--cancel`）、后台任务排空、声明式外置 profile 以及 `--list-models` 模型查询。纯 Python 3.9+ 标准库实现，零第三方依赖。

## 核心特性

- **单进程前台收敛与后台排空**：以独立进程组运行 `claude -p`，会话就绪即输出 `CLAUDE_SESSION_ID=<uuid>`，自动等待后台 Bash 或后台子代理的自动唤醒收尾轮完全收敛后退出，并在启动/`--resume` 退出时于 `stderr` 末行输出结构化 `CLAUDE_RUN_META={...}`（启动/`--resume` 默认 `--timeout` 为 `3600`s，`--list-models` 默认 `45`s，`--steer` 与 `--cancel` 客户端默认等待 `15`s，后三者不输出会话 META）。
- **完整保留 Agent 环境**：绝不传入 `--bare` 或 `--restricted`，沿用 Claude Code 原生的规则、Skill、Hook 与会话加载行为。
- **三档沙箱与目录边界**：
  - `read-only`（默认）：`dontAsk` + 摘除 8 个写/工作树/调度工具 + 无写入路径隔离预检 + 覆盖 `-C` 与全部 `--add-dir` 的跑前/跑后零改动快照核查。
  - `--write`（`workspace-write`）：`acceptEdits`（管控 `-C` 与 `--add-dir` 内的内置文件编辑）+ 强制 fail-closed 系统沙箱（`failIfUnavailable: true`，默认不额外放开出站网络），主要约束 Bash 及其子进程。可按次叠加可重复的 `--allow-domain HOST`（精确域名或 `*.example.com` 多段子域通配，可选 `:port`；拒绝裸 `*` 与 `*.com`）在本次运行的 Bash 沙箱内放行指定域名（不持久化继承至 `--resume`）；可用 `--max-sandbox <tier>` 对最终生效权限（含 `--resume` 继承值）施加硬上限。Hooks、MCP 与内置 `WebFetch` 位于 Bash 系统沙箱之外，且默认信任已加载的宿主/项目配置未放宽沙箱或权限边界。
  - `--yolo`（`danger-full-access`）：`bypassPermissions` + 显式关闭沙箱（`sandbox.enabled: false`），同时保留非交互模式、互斥锁、防递归、超时进程组回收与密钥脱敏。
- **会话续跑、实时纠偏与优雅取消**：每个会话通过独占 `flock` 保护并发安全，支持 `--resume`（省略 `--profile` 自动继承原 profile，显式切换不同 profile 报 `resume_profile_mismatch`，并锁定 `cwd` 与 `profile_fingerprint`）与基于并发 Unix Domain Socket 的运行中 `--steer` 和 `--cancel`。默认普通 `--steer` 会立即向运行中的会话队列投递纠偏消息而不中断当前工具调用（客户端收到接收确认不代表 Claude 已完成处理）；仅在极少数长耗时工具卡死或明显跑偏确需立刻中止的场景下才使用 `--steer --interrupt`（已落盘的副作用无法回滚）。`--cancel` 用于带外优雅中止活跃运行（客户端受理退出 `0`、无活跃运行退出 `3`；被取消主进程确认进程组清理后退出 `143`，保留 `-o` 与初始会话元数据供后续 `--resume`，且 `read-only` 模式下仍执行跑后只读快照核查）。
- **OAuth 隔离、外置 Profile 与核心护栏**：官方模式下剥离冲突的 `ANTHROPIC_*` / `CLAUDE_CODE_USE_*` / `CLAUDE_CODE_OAUTH_*` 环境变量并预检 `settings.json`，绝不开启 Fast 模式，当 `CLAUDE_RUN_ACTIVE`、`CODEX_RUN_ACTIVE` 或 `AGY_RUN_ACTIVE` 任一标记生效时拒绝嵌套调用（仅合法独立 `--list-models` 豁免）并向子进程注入 `CLAUDE_RUN_ACTIVE=1`，并对输出与元数据中的敏感凭据做脱敏处理。Effort 优先级依次为：显式 `-e` > `--resume` 保存值 > profile `default_effort` > `medium`（始终显式传参以覆盖本机设置）。

## 环境要求与平台支持

- **操作系统**：仅支持 POSIX 平台（**macOS**、**Linux**、**WSL2**）。不支持原生 Windows（依赖 `AF_UNIX`、`fcntl.flock` 与 POSIX 进程组信号）。
- **Python**：Python 3.9+（仅依赖标准库，零第三方包）。
- **Claude Code CLI**：本地可用的 `claude` 可执行文件，已完成 OAuth 登录或配置好外置 profile。
  - 可执行文件查找顺序：`CLAUDE_BIN` → `PATH` → `~/.local/bin/claude` → `/usr/local/bin/claude` → `/opt/homebrew/bin/claude`。
  - 代理桥接：若未设置 `HTTP_PROXY` / `HTTPS_PROXY` 而设置了 `ALL_PROXY` / `all_proxy`，脚本会自动桥接。
- **`--write` 系统沙箱依赖**：
  - **macOS**：使用系统内置 Seatbelt，无需额外依赖。
  - **Linux / WSL2**：依赖系统安装 `bubblewrap`（`bwrap`）与 `socat`。若缺失依赖，`--write` 会以 `sandbox_required_unavailable`（退出码 `1`）严格 fail-closed 退出，不会静默降级为无沙箱运行。

## 安装方式

将 `claude-run` 目录复制或软链到对应宿主的 skills 目录：

| 宿主 | Skill 目录 |
| --- | --- |
| Claude Code | `~/.claude/skills/claude-run` |
| Codex | `~/.agents/skills/claude-run` |
| Antigravity（`agy`） | `~/.gemini/config/skills/claude-run` |

示例：

```bash
mkdir -p ~/.agents/skills
cp -R skills/claude-run ~/.agents/skills/claude-run
```

## 快速示例

```bash
# 查看可用模型与 effort（官方 OAuth 通过 initialize 查询，或查询外置 profile）
python3 skills/claude-run/scripts/claude_run.py --list-models
python3 skills/claude-run/scripts/claude_run.py --list-models --profile my-provider

# 启动只读排查（需要读取 -C 之外的参考文档时加 --add-dir）
python3 skills/claude-run/scripts/claude_run.py \
  -m sonnet -e medium \
  -C /path/to/repo --add-dir /path/to/reference-docs \
  --session-id-file /tmp/claude-demo.sid \
  -o /tmp/claude-demo.out \
  "审查鉴权中间件并列出具体风险点。"

# 在系统沙箱内修改代码（--write），可按需配合 --max-turns 限制轮次
python3 skills/claude-run/scripts/claude_run.py \
  -m opus -e high -C /path/to/repo --write --max-turns 20 \
  "修复解析器边界问题并跑通单元测试。"

# 使用兼容 Anthropic 协议的外置 profile 执行任务
python3 skills/claude-run/scripts/claude_run.py \
  --profile my-provider -C /path/to/repo "梳理模块边界与核心依赖。"

# 续跑已完成会话（自动继承保存的 cwd/profile/sandbox/model/effort/add-dirs；
# 省略 --profile 自动继承原 profile，显式切换不同 profile 报 resume_profile_mismatch）
python3 skills/claude-run/scripts/claude_run.py \
  --resume /tmp/claude-demo.sid "列出覆盖方案 B 应补充的回归测试。"

# 向运行中的 turn 实时纠偏（立即向运行中会话队列投递，不中断当前工具调用）
python3 skills/claude-run/scripts/claude_run.py \
  --steer /tmp/claude-demo.sid "跳过迁移脚本，只聚焦单元测试。"

# 硬打断转向（仅在长耗时工具卡死或明显跑偏确需立刻中止时使用）
python3 skills/claude-run/scripts/claude_run.py \
  --steer /tmp/claude-demo.sid --interrupt "中止全量构建，改为只跑 test_auth.py。"

# 优雅取消活跃运行（受理退出 0，无活跃运行退出 3）
python3 skills/claude-run/scripts/claude_run.py --cancel /tmp/claude-demo.sid
```

## 外置 Profile 配置（`--profile`）

外置 profile 仅从 `<CLAUDE_CONFIG_DIR>/profiles/<name>.json` 加载（默认 `~/.claude/profiles/<name>.json`；绝不从 `-C` 任务仓库自动发现）。Profile 名称须匹配 `[A-Za-z0-9_-]+`。

示例 `~/.claude/profiles/my-provider.json`：

```json
{
  "description": "External Anthropic-compatible provider profile",
  "required_env": ["PROVIDER_API_KEY"],
  "unset_env": ["ANTHROPIC_API_KEY"],
  "env": {
    "ANTHROPIC_BASE_URL": "https://api.example.com/anthropic",
    "ANTHROPIC_AUTH_TOKEN": "${PROVIDER_API_KEY}",
    "ANTHROPIC_MODEL": "provider-model-default"
  },
  "default_model": "provider-model-default",
  "default_effort": "medium",
  "disable_subagents": true,
  "models": [
    {"slug": "provider-model-default", "efforts": ["low", "medium", "high", "xhigh", "max"], "default": true},
    {"slug": "provider-model-fast", "efforts": ["low", "medium", "high", "xhigh", "max"]}
  ]
}
```

- `launcher`（可选）：可信包装器二进制的绝对路径字符串或 `argv` 数组（拒绝相对路径及与 runner 冲突的保留参数）。
- `env` 中的 `${VAR}` 仅对父环境执行单层变量替换（无 shell 求值）；输出、元数据与报错中的密钥会被自动脱敏，且外置 profile 下 `cost_usd` 恒为 `null`。
- 会话元数据会保存不含凭据的 `profile_fingerprint`（覆盖已声明端点、规范 launcher 路径/参数与子进程生效配置根 `CLAUDE_CONFIG_DIR`）：允许对同一端点轮换密钥后继续 `--resume`，同时拒绝端点、配置根或 launcher 变更。注意：同路径下的 wrapper 若在自身脚本内部静默改换上游，指纹无法察觉。

## 运行测试

运行离线单元测试与 Fake CLI 协议集成测试（不消耗真实配额）：

```bash
python3 skills/claude-run/tests/test_claude_run.py -v
```

架构设计、双向 `stream-json` 状态机、互斥锁不变量与安全边界详见 [DESIGN.md](DESIGN.md)。
