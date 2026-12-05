[English](README.md) | **简体中文**

# agy-skill-recovery

面向 **Antigravity CLI（`agy`）** 的 AI Native 压缩后 Skill 恢复钩子。当 `/compact` 或回合中途的自动压缩将已加载的 skill 正文移出上下文后，本脚本通过 fail-open 的 `PreInvocation` + `PreToolUse` 双钩子向当前执行模型呈报精简候选清单、压缩后上下文占用与各 skill 体积，由模型自主决定保留重载还是直接卸载。

单文件脚本，兼容 Python 3.9+ 纯标准库，零第三方依赖、零外置状态文件。

## 为什么需要它

- **压缩会清掉已加载的 skill 正文**：无论是手动 `/compact` 还是自动压缩（`CHECKPOINT`），此前加载进上下文的 skill 规则正文都会被移出模型窗口——无论来源是手动 `/skill` 还是模型 `read_file` 自动加载。
- **`manual-only` skill 无法自动恢复**：声明了 `disable-model-invocation: true` 的 skill 不在 `<skills>` 目录中。正文被清除后，模型既没有细则也没有路径，除非你记得手动重新敲一遍 `/skill`。
- **回合中途自动压缩存在首步盲区**：在自动压缩（以及 `/compact <附言>`）时，`agy` 在 `PreInvocation` 返回之后才写入 `CHECKPOINT` 并直接发起压缩后的首次模型调用（不再补发第二次 `PreInvocation`）。配合一次性的 `PreToolUse` 门禁，可在未恢复的首个工具批次执行前及时拦停。
- **用选择性恢复替代“全清 / 全留”两极端**：既不粗暴清空，也不无条件把历史 skill 正文全部回灌上下文，而是同步呈报压缩后上下文总量与候选 skill 的元数据和 token 体积。当前执行模型结合在途任务自主决定保留或卸载，并在回复中用简短一句话向用户汇报结果。

> **背景延伸**：关于 Claude Code、Codex 与 Antigravity CLI 的实测压缩对比（10,800+ 会话、1,300+ 次压缩）及交由模型自主决策的设计背景，可参考[这篇 X 帖子](https://x.com/xiaohuaxi28/status/2127056891130126396)。

## 快速安装

依赖：支持 `PreInvocation` 与 `PreToolUse` hooks 的 **Antigravity CLI（`agy`）**（已在 `agy 1.5.20` 与 `1.5.25` 实测验证）与 **Python 3.9+**（纯标准库）。

1. 复制脚本到 `agy` hooks 目录并赋予可执行权限：

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-skill-recovery/agy-skill-recovery.py ~/.gemini/config/hooks/agy-skill-recovery.py
chmod +x ~/.gemini/config/hooks/agy-skill-recovery.py
```

2. 在 `~/.gemini/config/hooks.json` 中同时注册 `PreInvocation` 与 `PreToolUse`（若该文件已存在，将 `"agy-skill-recovery"` 合并到顶层 JSON 对象即可；省略 `timeout` 以沿用 `agy` 默认 30 秒超时）：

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

> **为何同时注册两个钩子？** `PreInvocation` 负责裸 `/compact` 后的恢复与清单注入；`PreToolUse`（`"matcher": "*"`）是一次性门禁，仅在回合中途自动压缩（或 `/compact <附言>`）后拦住首个未恢复工具批次，让恢复先于工具执行生效。若省略 `PreToolUse`，裸 `/compact` 仍可正常工作，但自动压缩后的首次工具调用不会提前拦截，需等到下一轮用户输入才注入恢复。

## 可选环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `AGY_CLI_AUTO_COMPACT_OVERRIDE` | *（未设置）* | 可选的纯 ASCII 正整数，与 `agy` 自身的自动压缩阈值覆盖变量一致（如 `35000` 或 `200000`）。当运行 `agy` 的环境中设置了该变量（或在 `PreInvocation` 的 `command` 前缀传入）时，恢复提示会同时展示压缩后已用总量与阈值（如 `Context after compaction: ~15.5k / 35.0k tokens (auto-compact threshold)`）。未设置或值非法时，钩子绝不猜测默认值，仅呈报已用上下文总量。 |

## 工作原理

1. **双钩子协作且绝不死锁**：
   - 裸 `/compact` 写入 `CHECKPOINT` 后，下一轮用户消息进入 `PreInvocation` 一次性注入恢复清单（通过 `v1` HTML 注释标记保证幂等）。
   - 回合中途自动压缩或 `/compact <附言>` 后，若压后首个模型响应发起了工具调用，`PreToolUse` 会整批拦停同一步内的所有并发工具，随后自动弹入 `PreInvocation` 完成注入；进入下一轮模型响应后 `PreToolUse` 自动放行，即使未配置 `PreInvocation` 或其异常 fail-open 也绝不会死锁。
2. **由模型主导的选择性恢复**：
   - 同时追踪手动调用的 `/skill`（`origin: manual`）与模型成功 `read_file` 加载的已安装 `SKILL.md`（`origin: auto`，严格核验读取已完成）。
   - 同时呈报压缩后上下文总量与各候选的 `origin`、`manual-only` 标记、留存状态（`active` / `retained`）及体积/约略 token。为节省上下文，已在 `<skills>` 中列出且无同名冲突的常规非内置 `manual-only: no` 项省略 `path` 与 `description`；`manual-only: yes`、内置 skill 及同名消歧项始终展示必要路径与说明。
   - 引导模型若决定保留，在首批工具调用中仅执行 `read_file` 重载所选 skill；决定卸载则直接跳过重载，并在回复中用简短一句话告知用户去留结果（仅当回复受严格机器格式如纯 JSON 约束时跳过）。
3. **无状态日志重放与高速短路**：
   - 零外置状态文件。直接读取 `agy` 会话日志（优先 `transcript_full.jsonl`）重建当前活跃分支，天然兼容 `/rewind` 回退、多轮连续压缩、用户中途打断以及压后手动/自动重载去重。
   - 按 `agy` 优先级发现已安装 skill：工作区向上遍历至 `.git`（`.agents/`、`.agent/`、`_agents/`、`_agent/` 下的 `skills/`、`skills.json` 与 `plugins/`）、用户全局目录（`~/.gemini/config/`、`~/.gemini/antigravity-cli/skills`、`~/.agents/skills`）及内置目录（`~/.gemini/antigravity-cli/builtin/skills`），并尊重 `~/.gemini/config/config.json` 中的插件启停覆盖。
   - 内置反向查找高速路径，未压缩或已恢复的常规轮次在数十毫秒内直接放行，避免反复全量扫描日志。
4. **全路径 Fail-Open 安全保障**：
   - 以原始字节读取 `stdin` 并输出纯 ASCII JSON，在 `LC_ALL=C`、`PYTHONIOENCODING=ascii` 等非 UTF-8 环境下遇到中文等非 ASCII 输入也不会崩溃。
   - 遇到不支持的事件、畸形输入、缺失日志或任意未预期运行时异常，一律以退出码 `0` fail-open：`PreToolUse` 返回 `{"decision": "allow"}`（完全保留 `agy` 原生工具权限确认，不绕过审批），`PreInvocation` 返回 `{}`。

> **架构与协议设计**：完整的多轮压缩状态机、冻结版 `agy-skill-recovery:v1` 协议契约、`/rewind` 单调栈重建、`mmap` 高速路径与 `agy 1.5.20`–`1.5.25` 实测记录见 [DESIGN.md](DESIGN.md)。

## 已知边界

- **自动压缩或 `/compact <附言>` 后的纯文本盲步**：若压缩后首个模型响应未调用任何工具而是直接以纯文本答复，`PreToolUse` 不会触发；恢复会在下一轮用户输入进入 `PreInvocation` 时自动执行。
- **`/fork` 分叉会话**：在 `agy 1.5.20` 中，`/fork` 生成的新会话日志仅记录分叉后的新步骤，不包含分叉前历史，因此分叉前加载的 skill 无法从新日志反推。分叉后如需继续使用，重新调用一次即可。
- **磁盘已删除的 skill**：所有候选严格解析自磁盘上实际存在的已安装 `SKILL.md`，不从历史日志内联回放正文。压缩前已从磁盘删除、卸载或被排除的 skill 会被静默跳过；含显式文件路径的手动 `/skill` 记录（`agy 1.5.25+`）严格按已发现索引精确匹配，未命中时直接跳过而不回退认领同名替身；仅无路径的旧版日志记录在原文件已删除时仍可能按名称回退匹配到另一份同名 `SKILL.md`。
- **非 `SKILL.md` 结尾的软链别名**：高速路径预筛通过带引号的 `SKILL.md` 路径过滤普通散文提及，因此仅通过文件名不以 `SKILL.md` 结尾的自定义软链别名读取的 skill 不在自动发现覆盖范围内。

## 验证与排障

运行单元测试套件（纯标准库 `unittest`，无网络或外部依赖）：

```bash
python3 hooks/agy-skill-recovery/test_agy_skill_recovery.py -v
```

常见问题排查：

- **快速验证脚本与 fail-open 行为**：确认本机 Python 环境可正常执行已安装脚本：

```bash
printf '{}' | python3 ~/.gemini/config/hooks/agy-skill-recovery.py
# 预期输出：{}（退出码 0）

printf '{"hookEventName":"PreToolUse"}' | python3 ~/.gemini/config/hooks/agy-skill-recovery.py
# 预期输出：{"decision": "allow"}（退出码 0）
```

- **压缩后钩子未触发**：检查 `~/.gemini/config/hooks/agy-skill-recovery.py` 是否存在且已赋予可执行权限（`chmod +x`），确认 `python3 --version` 为 3.9+，并核对 `~/.gemini/config/hooks.json` 为合法 JSON（注意 `PreInvocation` 是扁平数组，而 `PreToolUse` 外层需包一层 `{"matcher": "*", "hooks": [...]}`）。
- **曾用过的 skill 未出现在候选清单中**：确认该 skill 仍存在于已发现的 skill 目录（或已启用的插件目录）下、在最新 `CHECKPOINT` 之后尚未被手动重敲或 `read_file` 重新加载，且（针对 `origin: auto`）此前的 `read_file` 调用确实成功完成而非报错或被拒。
- **自动压缩后首个工具批次被拒了一次**：这是 `PreToolUse` 一次性门禁的正常行为，用于让 `PreInvocation` 在工具落盘前先注入恢复清单；模型在紧接着的下一步就会收到候选清单，后续工具调用会正常放行。
