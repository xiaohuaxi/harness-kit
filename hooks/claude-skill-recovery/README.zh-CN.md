[English](README.md) | **简体中文**

# claude-skill-recovery

面向 **Claude Code** 的 AI Native 压缩后 Skill 治理与恢复钩子。与压缩时直接清空已加载 skill 正文的 CLI 不同，Claude Code 自带一套不可关闭的原生压缩后重注入机制（`invoked_skills`），但其固定 MRU 预算与冷恢复逻辑仍会导致关键 skill 被静默淘汰、冷失忆、截尾或误留。本脚本通过单个 fail-open 的 `SessionStart`（`matcher: "compact"`）钩子，在压缩后第一帧模型推理前向当前工作模型呈报精简且按优先级排序的候选清单、体积与截断预警，由模型自主裁决直接沿用、按路径 `Read` 救回/补尾，还是明确忽略。

单文件脚本，兼容 Python 3.8+ 纯标准库，零第三方依赖、零外置状态文件、零旁路 LLM 调用。

## 为什么需要它

Claude Code 会在压缩后原生重注入此前调用过的 skill（`invoked_skills`），按最近调用优先（MRU）排序，单条硬上限 **20,000 字符（约 5K tokens）**、总预算硬上限 **100,000 字符（约 25K tokens）**，且无法关闭或调参。在真实长会话中，这套固定规则存在 **4 类真实缺口** 与 **1 类反向噪声**：

1. **100K（约 25K tokens）MRU 预算静默淘汰最早的常驻手动 skill**：会话开场调用的长期约束或模式类手动 skill（尤其是声明了 `disable-model-invocation: true` 的 `manual-only` skill），在后续多轮加载其他较大 skill 后会被 MRU 预算静默挤出且无任何告警。淘汰后它既不在系统目录中，调用 `Skill` 工具也会被运行时拦截，模型唯一合法的自救路径是凭绝对路径对其 `SKILL.md` 调用 `Read`。
2. **未压缩即退出 + `--resume` 后首次压缩 100% 冷失忆**：会话加载若干 skill 后在未触发过压缩的情况下退出，之后经 `--resume` 恢复并触发首次压缩时，原生 `invoked_skills` 会完全为空（0 条）——因为重启后仅从历史 `invoked_skills` 附件重建内存表，不重扫原始 `/skill` 或 `Skill` 工具记录。
3. **超 20,000 字符长 skill 尾部规则被静默截断**：超过 20,000 字符的 skill 会被截断尾部、仅末尾附一句通用脚注，尾部关键规则极易静默失效。
4. **仅 `Read` 读过的 `SKILL.md` 永不进入原生 `invokedSkills` 表**：直接用 `Read` 打开的 `SKILL.md`（包括上轮压缩后刚通过 `Read` 救回的 `manual-only` skill）不会进入原生表，到了下一轮压缩仍会再次消失。
5. **反向噪声——已完成的一次性 skill 霸占 MRU 顶部**：刚完成的一次性任务 skill 仅凭“最新”排在 MRU 最前，既挤占 100K 预算把早期常驻 skill 挤出，又带着过时指令与历史 `ARGUMENTS` 留在上下文中干扰后续任务。

**AI Native 协同路线**：不与不可关闭的原生机制硬碰硬，也不在钩子里强塞大段正文，而是通过单个轻量钩子在压缩后第一帧把三态裁决权交给当前工作模型——仍需且上方完整可见的直接遵守不重读；仍需但原生缺失或截尾的先按精确磁盘路径 `Read` 救回/补尾（严禁对 `manual-only: yes` 调 `Skill`）；已完成或无关的即便被原生重注入也明确忽略，并用简短一句话向用户汇报去留结果。

> **背景延伸**：关于主流编码 Agent 压缩行为的实测观察，以及由工作模型自主决策 skill 去留的设计背景，可参考[这篇 X 帖子](https://x.com/xiaohuaxi28/status/2127056891130126396)。

## 核心特性

- **单 `SessionStart` 钩子（`matcher: "compact"`），不挂 `PreCompact` 与 `PreToolUse`**：同步覆盖手动 `/compact` 与回合中途（mid-turn）自动压缩，紧接压缩后第一帧模型推理前注入，零盲步且日常每次工具调用零额外进程开销；刻意不挂 `PreCompact`（避免手动 `/compact` 时 stdout 明文刷屏终端并污染压缩摘要），也不挂 `SessionStart(resume)`（压后即退时本钩子的 `additionalContext` 已随压缩批次刷盘持久化，再 `--resume` 仍直接可见）。
- **双分支多轮压缩状态机**：专为 Claude Code 原生重注入设计——上轮原生确实缺失的候选，若模型在干净决策回合未重载则安全裁剪；上轮原生保留的候选（含 `invoked_skills` 及携带完整正文的 `attachment(type="file")`）绝不因未调 `Read`/`Skill` 而误裁；遇到中断、报错、未收敛或原生清单解析不确定时保守保持待决。
- **原生 Subagent 隔离与树形活跃主链回溯**：规避 Claude Code 子代理 Hook 仍将 `transcript_path` 指向父会话日志的坑——严格校验 `agent_id`、`session_id` 及逐级目录/软链/硬链边界后才读取子代理专属日志，绝不回退读父会话或兄弟子代理日志；沿 `parentUuid` / `logicalParentUuid` 穿越多轮 `compact_boundary` 还原唯一线性活跃主链，原生兼容 `/rewind` 分叉与 `/btw` 侧链隔离。
- **防伪造结构化提取与五级硬预算防护**：仅采信经结构化字段背书的原生记录（手动 `/skill`、成功 `Skill` 工具、精确区分大小写的 `Read(SKILL.md)`），按规范 `realpath` 去重同时保留可闭环的 `SKILL.md` 展示路径，对超 20,000 字符的 skill 标注 `likely-truncated` 截断预警；内置 `<= 8,500` UTF-16 字符五级降级（L0→L4），严格守在 Claude Code 单条 `additionalContext` 10,000 字符硬上限之内，并保证 `v1` 协议头 `offered` 与正文严格 1:1 一致。
- **零依赖、无状态、全链路 Fail-Open**：Python 3.8+ 纯标准库单文件实现，零外置状态文件、零旁路 LLM 调用；二进制 UTF-8 读取 `stdin`、输出单行纯 ASCII JSON（免疫 `LC_ALL=C` 等非 UTF-8 locale），任何非目标事件、缺失文件或未预期异常一律返回 `{}` 并以退出码 `0` 放行。

## 快速安装与配置

依赖：支持 `SessionStart` hooks 的 **Claude Code**（基于 `2.1.331` / `2.1.335` 实测验证）与 **Python 3.8+**（纯标准库）。

### 1. 安装脚本

将 `claude-skill-recovery.py` 复制（或软链）到 `~/.claude/hooks/claude-skill-recovery.py` 并赋予可执行权限：

```bash
mkdir -p ~/.claude/hooks
cp hooks/claude-skill-recovery/claude-skill-recovery.py ~/.claude/hooks/claude-skill-recovery.py
chmod +x ~/.claude/hooks/claude-skill-recovery.py
```

*（也可以使用 `ln -sf /path/to/claude-skill-recovery.py ~/.claude/hooks/claude-skill-recovery.py` 软链部署，并确保目标脚本具备 `+x` 可执行权限。）*

### 2. 注册 `SessionStart` 钩子

在 `~/.claude/settings.json` 的 `hooks.SessionStart` 数组中添加以下配置项（若 `hooks.SessionStart` 已存在，直接将 `{ "matcher": "compact", ... }` 对象追加到数组末尾即可）：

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

### 重要配置提醒

1. **与其他 `SessionStart` 钩子安全共存**：`hooks.SessionStart` 是数组结构，追加这条 `"matcher": "compact"` 配置不会覆盖或影响你已有的用户级或项目级 `SessionStart` 钩子；多钩子输出合并写入日志时，脚本也能精准识别自身的 `v1` 协议头。
2. **未信任工作区需先接受 Workspace Trust**：在交互模式下首次进入未信任的工作区目录时，需先接受 Claude Code 的 workspace trust 提示，之后 `~/.claude/settings.json` 中的用户级 Hook 才会自动生效。
3. **关于 `timeout` 与 `statusMessage`**：`timeout: 10` 为纯本地标准库脚本留出充足的 10 秒上限（常规执行在数十毫秒级）；`statusMessage` 会在触发时向用户明确提示这是将压缩后 skill 去留交给模型自主决策的钩子，而非脚本强行全量回灌。

## 工作原理简述

1. **单钩子同步生命周期**：
   - 手动 `/compact` 与回合中途自动压缩均遵循 `PreCompact` → 内存压缩 → 压缩后第一帧模型推理前同步触发 `SessionStart(source="compact")` → 同批次刷盘写入 `compact_boundary`、`isCompactSummary`、原生 `invoked_skills` 与本钩子的 `hook_additional_context`。
   - 由于压后第一帧即已注入且随压缩批次持久化，无需挂载 `PreCompact`、`PreToolUse`、`PostCompact`、`UserPromptSubmit` 或 `SessionStart(resume)`。
2. **三态模型自主裁决与截断预警**：
   - 仅从结构化记录提取手动 `/skill`（`origin: manual`）、成功的 `Skill` 工具与精确 `SKILL.md` 的成功 `Read`（`origin: auto`，已为 `manual` 的路径永不降级）。
   - 有界安全解析 YAML frontmatter（最多读前 64 KiB、免疫块标量内 `---`）识别 `disable-model-invocation: true`（`manual-only: yes`），并流式检查 UTF-16 长度（`<= 20,000` 字节快速免读）标注 `likely-truncated: yes (>20K chars)`。
   - 引导模型对上方完整可见的保留项直接沿用不重读；对缺失或截尾项在行动前按精确路径调用 `Read` 救回/补尾（明确提醒 `Read` 的 `offset` 是 1-based 行号而非 `20000` 字符，且对 `manual-only: yes` 严禁调用 `Skill` 工具）；对已完成或无关项即便被原生重注入也明确忽略，并用简短一句话向用户汇报决策。
3. **树形回溯、Subagent 隔离、双分支状态机与硬预算协议**：
   - 无外置状态文件，直接从 transcript 树沿活跃主链跨压缩与 `/rewind` 重放，严格隔离 Subagent 专属日志，并以双分支状态机区分上轮原生缺失与原生保留项。
   - 首行输出防伪协议头 `<!-- claude-skill-recovery:v1 ... -->`，在 L0–L4 五级降级下始终保证整体 `utf16_len <= 8,500`（相比 10,000 字符硬上限预留 1,500 字符余量）且 `offered` 与正文严格 1:1 对应。
4. **全链路 Fail-Open 与编码安全**：
   - 按原始 UTF-8 字节读 `stdin`（`errors="replace"`）并输出单行纯 ASCII JSON（`ensure_ascii=True`），遇到尾部异步半行损坏记录自动跳过，遇到非法身份、无磁盘有效候选或任何未预期异常一律返回 `{}` 并以退出码 `0` 退出。

> **架构与协议设计**：完整的双分支多轮状态机、冻结版 `claude-skill-recovery:v1` 协议契约、Subagent 边界校验、防伪规则与测试矩阵，请参阅同目录 [DESIGN.md](DESIGN.md)。

## 验收自测与排障

在 `claude-skill-recovery` 目录下运行离线单元测试套件（纯标准库 `unittest`，无网络与外部依赖）：

```bash
python3 test_claude_skill_recovery.py -v
```

快速核验已安装脚本的 fail-open 执行：

```bash
printf '{}' | "$HOME/.claude/hooks/claude-skill-recovery.py"
# 预期输出：{}（退出码 0）
```

常见问题排查：

- **压缩后钩子未触发**：
  - 若在首次打开的新工作区中交互运行，确认已接受 Claude Code 的 workspace trust 提示。
  - 检查 `~/.claude/hooks/claude-skill-recovery.py` 存在且具备可执行权限（`chmod +x`），确认 `python3 --version` 为 3.8+。
  - 核对 `~/.claude/settings.json` 为合法 JSON，且 `hooks.SessionStart` 中该条目的 `matcher` 为 `"compact"`。
- **曾用过的 skill 未出现在候选清单中**：确认磁盘上 `SKILL.md` 仍存在（精确区分大小写的文件名 `SKILL.md`）、不是仅通过 `Bash` 或自定义脚本间接读取、未被 `/rewind` 回退到废弃分叉外，且未在上轮原生缺失的干净决策回合中被模型放弃。
- **Subagent 压缩时未收到父会话 skill**：这是预期的严格隔离行为——父会话 skill 绝不会泄漏到子代理；子代理仅在其自身专属日志通过全部边界校验且存在自身加载过的 skill 时才会恢复，否则 fail-open 返回 `{}`。

## 已知边界

- **无法关闭原生 `invoked_skills` 重注入，也无法回收其上下文预算**：Claude Code 不提供设置项、环境变量或 Hook 返回字段来禁用或过滤原生压缩后重注入（最多 100,000 字符）。本钩子只能补齐原生的 4 类缺失，并在行为层引导模型明确忽略已完成 skill，无法从物理上下文中移除已被原生塞入的条目或回收其 token 预算。
- **实际读取与遵守仍由当前工作模型自主判断**：本钩子仅在 `compact` 后提供结构化候选清单与三态决策引导，不强制拦截工具调用或硬塞正文；最终是否读取、忽略以及规则执行质量取决于当前会话的工作模型。
- **原生保留项被模型忽略后的退场时机**：若某 skill 上轮被原生保留而模型口头或静默放弃，过程中不留工具痕迹。为守住“绝不误杀活跃原生保留 skill”这一安全不变量，状态机在下一轮会继续保留该候选，直到未来某轮它因 MRU 淘汰或冷 `--resume` 离开原生保留集合后再经分支 A 自然退出。
- **无法呈报当次压缩后的实时上下文水位与新原生保留清单**：`SessionStart(compact)` 触发早于当次压缩刷盘，脚本刻意不拿压缩前旧 `usage` 冒充压后水位，仅呈报各候选的磁盘体积与超 20K 截断预警，把“核对上方是否完整可见”交给压后第一帧模型。
- **仅限磁盘现存 `SKILL.md` 与标准调用通道**：已删除或卸载的 `SKILL.md` 会被静默跳过（不从历史日志内联回放正文）；仅经 `Bash` 或自定义脚本间接读取而未走 `Read` 工具的 `SKILL.md` 不在捕获范围内。
- **Subagent 日志未落盘与 `/rewind` 零字节落盘边界**：若 Subagent 压缩时专属日志尚未落盘或未来版本调整了子代理日志目录约定，脚本严格 fail-open 返回 `{}`（绝不回退读父日志）；在 `2.1.335` 中 `/rewind` 本身写 0 字节，直到新消息挂在回退点下才会形成新分支，因此若 `/rewind` 后尚未发出新消息即立刻 `/compact`，仅凭磁盘日志无法感知该回退，但一旦在回退点后发出新消息，被撤销分支的 skill 即可被精确排除。
