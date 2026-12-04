[English](README.md) | **简体中文**

# codex-skill-recovery

面向 **Codex CLI** 的 AI Native 压缩后 Skill 恢复钩子。当手动 `/compact` 或自动压缩将已加载的 skill 正文移出上下文后，本脚本通过单个 fail-open 的 `SessionStart` 钩子向当前执行模型呈报精简候选清单、可选的压后上下文水位与各 skill 体积，由模型自主权衡保留重载还是直接卸载。

单文件脚本，兼容 Python 3.9+ 纯标准库，零第三方依赖、零外置状态文件、零旁路 LLM 调用。

## 为什么需要它

- **压缩会清掉已加载的 skill 正文**：无论是手动 `/compact` 还是 `PreTurn` / `MidTurn` / `PostTurn` 自动压缩，此前通过显式 `$skill` 或 shell/文件工具读取进上下文的 skill 正文都会从压缩前缀中移除。
- **`manual-only` skill 既丢正文又不在目录中**：在 `agents/openai.yaml` 中声明了 `policy.allow_implicit_invocation: false` 的仅手动触发 skill，不会出现在压缩后重新渲染的 `Available skills` 清单里。正文被清空后，模型既没有细则也无法自动再发现，极易静默违背既有规范，除非用户记得手动重敲一遍 `$skill`。
- **AI Native 中间路线**：粗暴全清会破坏在途工作流，而无条件把历史 skill 正文全部回灌不仅会污染后续无关任务，还会迅速撞上 Codex 单条 `additionalContext` 默认 2,500 tokens 的溢出截断上限。本钩子把去留决策权交给当前工作模型：结合在途任务与上下文成本自主决定保留或卸载，并在回复中用简短一句话向用户汇报结果。

> **背景延伸**：关于主流编码 Agent 压缩行为的实测观察，以及由工作模型自主决策 skill 去留的设计背景，可参考[这篇 X 帖子](https://x.com/xiaohuaxi28/status/2127056891130126396)。

## 核心特性

- **单 `SessionStart` 钩子（`matcher = "compact|resume"`），零 `PreToolUse`**：Codex 将 Root 会话的所有压缩路径统一汇流到 `SessionStart(source="compact")` 并在压缩后第一帧模型推理前同步注入，日常工具调用零额外进程开销、Root 会话零盲跑。
- **全压缩路径覆盖 + 压后即退 `/resume` 精准兜底**：覆盖手动 `/compact` 与 `PreTurn` / `MidTurn` / `PostTurn` 自动压缩；针对“刚压缩完直接退出、稍后 `/resume` 续接”的场景（内存中的 `compact` 触发队列不跨进程保存）提供精准兜底，并通过 `v1` 标记实现幂等去重，普通旧会话 `/resume` 绝不误触。
- **双来源追踪与高保真历史重放**：
  - 同时追踪显式 `$skill`（`origin: manual`）与 `CommandExecution` / 兼容工具隐式读取（`origin: auto`），严格按规范 `realpath` 标识身份，避免同名不同路径的 skill 相互覆盖。
  - 基于 `history_base` 链重建物理历史前缀，原生兼容 `thread/revert` 与引用式 fork。
  - 核对 `compacted.payload.replacement_history` 存活项，自动跳过后台前缀压缩中仍留在 live suffix 里的 skill，避免重复重载。
  - 内置 **2,200 tokens 硬预算防护**与分级降级，预留安全余量防止触发 Codex 2,500 tokens `output_spill` 截断而破坏首行协议头。
- **零依赖、无状态、全链路 Fail-Open**：Python 3.9+ 纯标准库单文件实现，不写外置状态文件、不发旁路 LLM 请求；按原始 UTF-8 字节读 `stdin`、输出单行纯 ASCII JSON，任何异常或非目标事件一律返回 `{}` 并以退出码 `0` 放行。

## 快速安装与配置

依赖：支持 `SessionStart` hooks 的 **Codex CLI**（已在 `codex-cli 0.172.0` 实测验证，hooks 默认开启）与 **Python 3.9+**（纯标准库）。

### 1. 安装脚本

将 `codex-skill-recovery.py` 复制到 Codex hooks 目录并赋予可执行权限：

```bash
mkdir -p "${CODEX_HOME:-$HOME/.codex}/hooks"
cp hooks/codex-skill-recovery/codex-skill-recovery.py "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"
chmod +x "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"
```

### 2. 注册 `SessionStart` 钩子

在 `~/.codex/` 这一配置层中，从以下两种写法里**二选一**：

#### 方式 A：`~/.codex/config.toml`

```toml
[[hooks.SessionStart]]
matcher = "compact|resume"

[[hooks.SessionStart.hooks]]
type = "command"
command = 'python3 "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"'
statusMessage = "codex-skill-recovery: let model recover skills after compaction"
```

#### 方式 B：`~/.codex/hooks.json`

若 `~/.codex/hooks.json` 已存在，将 `SessionStart` 条目合并进 `"hooks"` 即可：

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "compact|resume",
        "hooks": [
          {
            "type": "command",
            "command": "python3 \"${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py\"",
            "statusMessage": "codex-skill-recovery: let model recover skills after compaction"
          }
        ]
      }
    ]
  }
}
```

### 重要配置提醒（避坑必读）

1. **同一配置层二选一（`config.toml` 与 `hooks.json` 不可混用）**：如果同一配置层（例如用户级 `~/.codex/`）同时在 `config.toml` 和 `hooks.json` 中定义了非空 hooks，Codex 每次启动都会输出 `error` 级告警（`loading hooks from both ... prefer a single representation for this layer`）。请统一只保留一种配置载体。
2. **首次启用须确认 Hook Trust**：从 **Codex `0.172.0+`** 起，所有非托管的用户级/项目级 hook 默认为 `Untrusted`，未确认信任前不会执行。完成配置（或修改 hook 配置）后，请打开交互式 Codex TUI，在启动审阅提示或 `/hooks` 面板中点选信任（信任记录会自动写入 `~/.codex/config.toml` 的 `[hooks.state]`）；非交互自动化或 CI 场景可传入 `--dangerously-bypass-hook-trust`。
3. **关于 `additionalContextLimit`（可选）**：Codex 对单条 `additionalContext` 默认在超过 `2,500` tokens 时触发溢出截断。本脚本默认已内置 `2,200` tokens 硬预算与分级降级，开箱即用无需额外配置；如在超多并发 skill 或组合钩子场景下希望放宽/关闭 Codex 侧溢出阈值，可在该命令 hook 条目中按需设置 `additionalContextLimit = 4096`（设为 `0` 表示对该 hook 禁用溢出）。
4. **关于 `statusMessage`（可选）**：`statusMessage` 既是钩子运行时的状态提示，也会同时作为 Codex `/hooks` 面板中的显示名称。

## 工作原理简述

1. **单钩子触发与 `/resume` 精准守卫**：
   - 手动 `/compact` 与 `PreTurn` / `MidTurn` / `PostTurn` 自动压缩都会在落盘 `type: "compacted"` 后、压后第一帧模型推理前同步调用 `SessionStart(source="compact")`。
   - 若压缩后未继续对话即退出再 `/resume`，`SessionStart(source="resume")` 仅在最新压缩边界之后**既无 `v1` 恢复标记、也无任何压后对话或工具推进**时执行补救，避免对普通历史会话误触发。
2. **由模型主导的选择性恢复**：
   - 追踪显式 `$skill`（`origin: manual`）与成功读取已安装 `SKILL.md` 的命令（`origin: auto`），并解析同目录 `agents/openai.yaml` 的 `policy.allow_implicit_invocation: false` 标注 `manual-only: yes`。
   - 对照最新压后 `world_state` 目录：仅对确认为目录可见、非内置、无同名冲突的 `manual-only: no` 项省略 `path` 与 `description` 节省 token；其余所有项均保留绝对路径。
   - 若 rollout 在压后已落盘权威 `event_msg.token_count` 则一并呈报上下文水位（绝不猜测外部配置），引导模型在行动前用当前可用的文件/命令工具从磁盘完整读回保留项、跳过即卸载，并用简短一句话向用户汇报去留。
3. **无状态重放与硬预算协议**：
   - 直接从 `transcript_path` 与 `history_base` 链流式重建历史，逐压缩周期重放状态机（支持中断回合待决保护），剔除 `replacement_history` 中仍存活的 skill，并在 2,200 tokens 硬预算内输出带防伪校验的 `<!-- codex-skill-recovery:v1 ... -->` 协议头（保证 `offered` 与正文严格一一对应）。
4. **全链路 Fail-Open**：
   - 按原始 UTF-8 字节读 `stdin` 并输出单行 ASCII JSON，免疫 `LC_ALL=C` 等非 UTF-8 locale；遇到无法解析的单行 rollout 记录会自动跳过并继续基于其余有效历史运行；遇到非目标事件、Subagent 会话、缺失/不可读文件或任何未预期异常时，整脚本 fail-open 输出 `{}` 并以退出码 `0` 退出。

> **架构与协议设计**：完整的多轮压缩状态机、冻结版 `codex-skill-recovery:v1` 协议契约、`history_base` 物理历史重建、防伪规则与实测细节，请参阅同目录 [DESIGN.md](DESIGN.md)。

## 验收自测与排障

在 `codex-skill-recovery` 目录下直接运行单元测试套件（纯标准库 `unittest`，无网络与外部依赖）：

```bash
python3 test_codex_skill_recovery.py -v
```

快速核验已安装脚本的 fail-open 执行：

```bash
printf '{}' | python3 "${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"
# 预期输出：{}（退出码 0）
```

常见问题排查：

- **压缩后钩子未触发**：
  - 确认已在 Codex TUI 启动审阅提示或 `/hooks` 面板中确认信任（非交互场景需传 `--dangerously-bypass-hook-trust`）。
  - 检查 `"${CODEX_HOME:-$HOME/.codex}/hooks/codex-skill-recovery.py"` 存在且有可执行权限（`chmod +x`），确认 `python3 --version` 为 3.9+。
  - 核对 `SessionStart` 下的 `matcher` 为 `"compact|resume"`。
- **启动报错提示同时从 `config.toml` 和 `hooks.json` 加载了 hooks**：请将用户级 hooks 统一收口到 `~/.codex/config.toml` 或 `~/.codex/hooks.json` 其中之一，移除另一处定义。
- **曾用过的 skill 未出现在候选清单中**：确认该 `SKILL.md` 仍存在于磁盘、未被后台压缩保留在 `replacement_history` 中、在最新压缩后尚未被重新加载，且（针对 `origin: auto`）此前的只读命令退出码为 `0`。

## 已知边界

- **首版仅覆盖 Root 主会话，不含 Subagent 压缩**：Codex `0.172.0` 中 Subagent 压缩会跳过 `SessionStart(compact)` 与 `SubagentStart`，而 `PostCompact` 不支持注入 `additionalContext`。若强行兜底 Subagent，需引入拦截所有 Root 工具调用的全局 `PreToolUse` 并额外过滤父级继承 skill，开销与收益失衡，因此首版明确限定覆盖 Root 主会话。
- **`history_base` 指向已压缩的冷父文件 `.jsonl.zst`**：为保持 Python 3.9+ 零外部依赖，`history_base` 仅追溯明文 `.jsonl` 基底；若引用的冷父文件已被压缩为 `.jsonl.zst`，脚本会优雅停止继续向上追溯、仅基于当前可读记录运行而不报错。
- **动态拼接或混淆的 shell 读取命令**：结构化 `parsed_cmd` 读取与常见直接只读命令（`cat`/`sed`/`head`/`tail`/`bat`/`nl`/`awk`/`less`/`more`）均可准确识别，但经包装脚本间接读取或动态拼出路径的命令无法静态还原。
- **已删除、卸载或云端远端 skill**：候选严格按本地磁盘已安装 `SKILL.md`（标准项目/用户/系统/管理员目录 + `world_state` 声明的本地根目录）解析；本地已删除的 skill 会被静默跳过，仅存在于云端环境的远端 skill 不在本地发现范围内。
- **在 `config.toml` 中禁用但仍留在磁盘上的 skill**：脚本不解析 `config.toml` 的 `[[skills.config]]` 禁用表；若已禁用 skill 仅因用户通过命令查看过其 `SKILL.md` 而作为 `origin: auto` 出现，恢复提示词会引导模型结合在途任务将其直接卸载。
