# agy-skill-recovery 架构与协议设计

> 本文面向维护与扩展 `agy-skill-recovery` 的开发者与 Agent，完整说明 AI Native 恢复理念、双钩子生命周期、`/rewind` 活跃分支重建、多轮压缩状态机、`v1` 永久协议契约与已知边界。目标运行环境为 **Antigravity CLI（`agy`）**（基于 `agy 1.5.20` / `1.5.25` 实测验证），单文件 Python 3.9+ 纯标准库实现，无外部依赖、无外置状态文件、无旁路 LLM 调用。

---

## 1. 设计理念：AI Native 的压缩后 Skill 去留决策

上下文压缩（手动 `/compact` 或自动压缩生成 `CHECKPOINT`）会把此前加载进上下文的完整 skill 正文移出模型窗口。现有 Agent 生态通常落在两个硬规则极端：

- **全清极端（`agy` / Codex 默认行为）**：压缩后所有已加载的 skill 正文一并清空。常规 skill 虽仍列在系统 `<skills>` 目录中可重新发现，但声明了 `disable-model-invocation: true` 的仅手动触发 skill（`manual-only`）不在 `<skills>` 目录内——压缩后模型既丢失细则又丢失路径，极易静默违背既有约束，或在试图自救时耗费大量轮次翻找日志（实测在压缩摘要未提及该 skill 细则的场景下，轻量模型 3 次测试全部违背原有约束，强模型虽能翻查历史日志找回规则，却付出了约 252.6s 与 98.4K tokens 的额外开销）。
- **全留极端（Claude Code 行为）**：压缩后无条件把历史加载过的 skill 正文全部回灌上下文。这会让已经完结的一次性流程型 skill（如收尾检查、单次排障工作流）在后续无关任务中反复“诈尸”劫持行为，同时挤占压缩后宝贵的上下文预算。

**本设计取 AI Native 中间路线**：不靠硬规则替会话一刀切，而是由 hook 提供一份低冗余的结构化候选摘要，把每个 skill 的**保留或卸载权交给当前会话的执行模型自主裁决**：

1. **按整体任务判断**：对照 `CHECKPOINT` 摘要中的持续进行任务（而不仅是最新一条用户消息）决定每个 skill 是否仍然适用。
2. **显式权衡上下文空间**：同时呈报压缩后已用上下文总量（配置覆盖阈值时一并呈报）与每个候选 skill 的体积/约略 token 占用，让模型在收益与空间成本间做真实权衡。
3. **非对称风险提醒**：显式标出 `manual-only: yes`（`disable-model-invocation: true`）的风险——它不在 `<skills>` 中，一旦卸载便无法从 `<skills>` 自动恢复，只能由用户再次手动调用；同时提醒 `origin: auto`（即便标 `manual-only: yes`）可能仅为查看或编辑文件，非当前生效规范应直接卸载。
4. **用户可见简短汇报**：要求模型完成去留决策后，在回复中用简短一句话（跟随当前对话语言）告知用户本次保留/重载与卸载了哪些 skill，仅在回复受严格机器格式（如纯 JSON）约束时跳过。

---

## 2. 运行时架构与双钩子生命周期（`PreInvocation` + `PreToolUse`）

单脚本同时注册为 `PreInvocation` 与 `PreToolUse`（`"matcher": "*"`），按 `stdin` 载荷中的 `hookEventName` 分发（兼容旧版缺省 `hookEventName` 时，以 `isinstance(payload.get("toolCall"), dict)` 判为 `PreToolUse`）。

### 2.1 双模式对称汇流

实测 `agy 1.5.20` 存在两类截然不同的压缩时序：

- **裸 `/compact`**：`PreInvocation(invocationNum == 0)` 触发于压缩之前 → 内部写入 `CHECKPOINT`（6 类 hook 对摘要 LLM 调用均静默）并经 `Stop(TERMINAL_CUSTOM_HOOK)` 结束 → 下一轮用户发消息进入 `PreInvocation` 时，`CHECKPOINT` 已同步落盘。
- **自动压缩（回合中途或新轮触发）与 `/compact <msg>`**：`PreInvocation` 同样先于 `CHECKPOINT` 执行；随后在**同一次 invocation 内部**，`agy` 就地完成压缩写盘并直接发起压缩后的首次 `PLANNER_RESPONSE`，**不再补发第二次 `PreInvocation`**。但若该盲步 `PLANNER_RESPONSE` 发起任何工具调用，`PreToolUse` 触发时新的 `CHECKPOINT` 与该条 `PLANNER_RESPONSE` 均已完整落盘。

双钩子借此把两类路径对称汇流到同一条 `PreInvocation` 注入逻辑：

```mermaid
flowchart TD
    M1["裸 /compact"] --> M2["PreInvocation (inv=0, /compact) 跳过"]
    M2 --> M3["agy 写 CHECKPOINT 并 Stop"]
    M3 --> M4["下一轮用户消息进入 PreInvocation"]

    A1["自动压缩 或 /compact 附言"] --> A2["PreInvocation 先行 (尚无 CHECKPOINT 或 inv=0 跳过)"]
    A2 --> A3["同 invocation 内写 CHECKPOINT + 首次盲步 PLANNER_RESPONSE"]
    A3 -->|"发起工具调用 (单工具或并发批)"| A4["PreToolUse 命中门禁: 整批返回 deny"]
    A4 --> A5["ToolResult 返回通用恢复提示 → 自动弹入下一轮 PreInvocation (inv ≥ 1)"]
    A3 -->|"纯文本直接答复 (无工具调用)"| A6["不挂 Stop 强续, 留待下一轮用户消息进入 PreInvocation"]

    M4 --> P1["PreInvocation 统一注入恢复清单 (systemMessage + v1 标记)"]
    A5 --> P1
    A6 --> P1
    P1 --> P2["模型自主决策: 首批仅 read_file 重载保留项 / 跳过重载即卸载，回复中一句话汇报去留"]
```

### 2.2 `PreToolUse` 防死锁铁闸

`PreToolUse` **仅在以下全部条件同时满足时**返回 `{"decision": "deny", "reason": ...}`，其余情况一律放行：

1. 重建后的当前活跃分支上存在有效的最新 `CHECKPOINT`，且其后尚无合法的 `agy-skill-recovery:v1` 恢复标记；
2. 压缩前状态机重放并经 `post_cp` 去重与磁盘解析后，至少存在 **1 个**可恢复的磁盘候选 skill（与 `PreInvocation` 口径严格一致，避免唯一候选已被删除时白拦一轮）；
3. 最新 `CHECKPOINT` 之后的 `PLANNER_RESPONSE` 计数**恰好等于 `1`**（`planner_count == 1`）。

**为何 `planner_count == 1` 同时保证“零漏放”与“零死锁”**：
- 盲步单次提出多个并发工具时，所有兄弟工具共享这第 1 条 `PLANNER_RESPONSE` 记录，因此逐个进入 `PreToolUse` 时计数均为 `1`，整批全部拦停、零兄弟工具漏执行；
- 拦停后循环进入下一轮 `PreInvocation` 注入清单，模型随即生成第 2 条 `PLANNER_RESPONSE`（`planner_count >= 2`）。即便 `PreInvocation` 未配置、触发异常 fail-open 或因故未写入标记，同一 `CHECKPOINT` 下 `PreToolUse` 绝不会二次拦截。

### 2.3 Fail-Open 契约、二进制 `stdin` 读取与 `agy 1.5.20` 运行时约束

- **二进制读取 `stdin` 与原始字节流 `PreToolUse` 兜底**：
  - 入口统一使用 `raw_bytes = sys.stdin.buffer.read()` 后以 `raw_bytes.decode("utf-8", errors="replace")` 解码，彻底避免在 `LC_ALL=C PYTHONIOENCODING=ascii` 等非 UTF-8 环境下遇到中文 `lastUserInput` 或 `toolCall.args` 抛出 `UnicodeDecodeError` 导致 `PreToolUse` 退化输出 `{}`。
  - 若 JSON 解析失败或顶层异常发生时尚未判定事件类型，检查 `b'"PreToolUse"' in raw_bytes or b'"toolCall"' in raw_bytes`：命中则返回 `{"decision": "allow"}`，否则返回 `{}`。
- **`PreToolUse` 放行与异常兜底必须返回 `{"decision": "allow"}`**（退出码 `0`）：
  - 实测 `agy 1.5.20` 中，`PreToolUse` 返回 `{}` 或 `{"decision": ""}` 会触发**硬拒绝一切工具**（包括只读 `read_file`，报错 `tool call denied by pre-tool hook:`）；返回未知枚举报 `unsupported hook decision`。
  - 实测在 `--mode accept-edits` 与显式 `permissions.ask` 策略下，`{"decision": "allow"}` **不会绕过** `agy` 原生 `tool_confirmation_manager` 权限确认流程，与无 hook 基线 100% 一致。
  - 一旦判定为 `PreToolUse`，后续任意路径与顶层异常捕获均返回 `{"decision": "allow"}`。
- **`PreInvocation` 放行与异常兜底返回 `{}`**（退出码 `0`）；`stdout` 输出统一采用 `json.dumps(..., ensure_ascii=True)` 保证任意 locale 下单行合法 ASCII JSON。
- **`PreInvocation` 跳过 `/compact` 压缩前首调**：当 `lastUserInput` 按空白拆分的首词为 `"/compact"` 且 `invocationNum == 0`（protojson 中缺省或 `null` 视为 `0`）时直接返回 `{}`，防止注入内容落在 `CHECKPOINT` 之前被紧随其后的压缩抹掉；`invocationNum >= 1` 不跳过，以确保 `/compact <msg>` 盲步被 `PreToolUse` 拦回后能在同 Turn 内立刻完成恢复。
- **刻意省略 `systemMessage.metadata`**：`PreInvocation` 返回 `{"injectSteps": [{"systemMessage": {"systemMessage": message}}]}`，绝不附加非空 `metadata`。实测 `agy 1.5.20` 的 `hookcaller.go:56` 在 `systemMessage.metadata` 非空时会发生内部 panic（`type mismatch: cannot convert string to message`）并静默丢弃整次 hook 响应。
- **纯文本自动压缩不挂 `Stop` 强续**：自动压缩后首次响应若无工具调用而直接输出纯文本，不通过 `Stop` 钩子强行续跑第二段回复（避免终端突兀出现两段前后矛盾的答复），留待下一轮用户输入进入 `PreInvocation` 自然恢复。

---

## 3. 活跃分支重建（抗 `/rewind`）与性能 Fast-Path

### 3.1 `transcript_full.jsonl` 优先

读取 `payload["transcriptPath"]`；当其文件名为 `transcript.jsonl` 且同目录存在非空 `transcript_full.jsonl` 时，自动切换为 `transcript_full.jsonl`。原因：紧凑版 `transcript.jsonl` 会将超过 ~4 KiB 的长 `content` 中间截断（标 `truncated_fields: ["content"]`）且对 `args.Path` 多套一层 JSON 引号，而 `transcript_full.jsonl` 保留完整原文与原生参数结构（`agy 1.5.20` 已默认在 `transcriptPath` 中直接传入 `transcript_full.jsonl`，此逻辑兼顾向后与替代调用方兼容）。

### 3.2 `step_index` 单调递增栈（`/rewind` 免疫）与 `GENERIC` 配对

实测 `agy 1.5.20` 的三项底层不变量：
- 正常执行（包括单步并发发起多个工具调用）写入 `transcript_full.jsonl` 的顶层整数 `step_index` **严格单调递增**（如 `0 → 1 → 2 → 3 → 4 → 5`）；
- TUI 执行 `/rewind`（含跨 `CHECKPOINT` 回退）时，`transcript_full.jsonl` 为**纯追加（append-only）、不截断旧行**，新分支首条追加记录的 `step_index` 严格回落到回退点编号（如 `0..10 → 2, 3, 4, 5, 6`）；
- `PLANNER_RESPONSE.tool_calls` 与后续工具结果 `GENERIC` 均无 `tool_call_id`（`GENERIC` 亦无工具名与参数），但 `agy` 严格按 `tool_calls[0..N-1]` 顺序紧邻写入最多 `N` 条连续 `GENERIC` 记录（`step_index` 依次 `+1`）。

全量扫描维护 `active_stack` 时遵守两项规则：
1. **全记录参与单调弹栈**：每一条合法 JSON 记录只要带有合法非负整数 `step_index`，**无论其 `type` 为何**（含 `CHECKPOINT`、`USER_INPUT`、`PLANNER_RESPONSE`、`SYSTEM_MESSAGE`、`GENERIC` 及其他类型），均先执行单调弹栈——只要栈中存在任意更早的有索引记录满足 `step_index >= 当前 step_index`（即便栈顶夹杂若干缺少有效 `step_index` 的记录），即一直弹出至把所有 `step_index >= 当前 step_index`（含其后夹杂的无索引记录）全部弹净，再将轻量事件入栈。由此避免漏弹仅由 `GENERIC` 等记录暴露或被无索引记录遮挡的 `/rewind` 回退，并保持低内存占用——`GENERIC` 仅保留 `status` 字符串与整型 `est_tokens`，不缓存巨型 `content` 正文。
2. **严格顺序下标一对一配对**：在活跃分支重建完成后，对每条 `PLANNER_RESPONSE` 按 `tool_calls[0..N-1]` 槽位依次与紧随其后的第 `0..N-1` 条连续 `GENERIC` 一对一配对；若不足 `N` 条即遇到任意非 `GENERIC` 记录（例如用户中途取消后紧跟 `USER_INPUT` 或 `CHECKPOINT`），**立即停止剩余槽位配对**并按未完成处理。仅当槽位 `k` 为 `read_file` 且对应第 `k` 条 `GENERIC` 的 `status == "DONE"` 时，该路径才记入该 `PLANNER_RESPONSE` 的已完成读取集合 `completed_read_paths`。

### 3.3 毫秒级 Fast-Path（`mmap` + 尾步单调性 + `PLANNER_RESPONSE` 计数短路 + 字节预筛）

由于 `PreToolUse` 注册在 `"matcher": "*"` 上，正常未压缩、已恢复或压缩后无候选的会话必须避免反复全量扫描（实测未命中时单次调用含 Python 启动总耗时 24–52ms）：

1. **反向定位最后 `CHECKPOINT`**：以只读 `mmap`（不可映射时回退整读）从文件尾 `rfind` `CHECKPOINT_NEEDLES = (b'"type":"CHECKPOINT"', b'"type": "CHECKPOINT"')`，仅对命中的单行做 JSON 解码并验证 `type == "CHECKPOINT"`、`source == "SYSTEM"` 且 `status` 缺省或为 `"DONE"`。无有效 `CHECKPOINT` 直接放行。
2. **尾步单调性检查与双重快速短路**：先检查从 `last_cp_start` 到 EOF 的各行 `step_index` 是否严格递增（先对每行前最多 64 字节的有界切片用行首正则 `^\s*\{\s*"step_index"\s*:\s*(-?\d+)\b` 快速提取，未命中再回退行内 JSON 解码）。仅当尾部**无回退**（`not _tail_has_step_rewind`）时启用以下两项短路（一旦尾部出现 `step_index` 回退或重复，立即跳过短路落回全量单调栈扫描，防止废弃分支上的幽灵标记或旧响应致盲真实恢复）：
   - **恢复标记幂等短路**：在 `last_cp_end..EOF` 查找 `b"agy-skill-recovery:v1"` 并经 `parse_recovery_marker()` 严格校验；命中合法标记直接放行。
   - **空候选防退化 `PLANNER_RESPONSE` 计数短路**：在 `last_cp_end..EOF` 统计真实 `type == "PLANNER_RESPONSE"` 行数（按 `PLANNER_RESPONSE_NEEDLES` 定位行后 JSON 校验，计数达 2 即可提前停止）：
     - `PreToolUse`：只要 `planner_count != 1` 立即放行（返回 `{"decision": "allow"}`）；
     - `PreInvocation`：只要 `planner_count >= 2` 立即放行（返回 `{}`；三类压缩流中压后首次合法 `PreInvocation` 的该计数只可能是 `0` 或 `1`）。
     此短路彻底消除“空候选不写标记导致后续每次工具调用都击穿 Fast-Path 反复全量扫描”的退化风险。
3. **压缩前字节预筛**：在 `0..last_cp_start` 的字节区间检查是否命中任一特征针：
   ```python
   SKILL_PRESCREEN_NEEDLES = (b"[Slash Command]", b"<SKILL>", b'SKILL.md"', b'SKILL.md\\"')
   ```
   其中 `b"[Slash Command]"` 与 `b"<SKILL>"` 覆盖手动展开，`b'SKILL.md"'` 与 `b'SKILL.md\\"'`（带未转义或转义右引号，贴合 `"Path":".../SKILL.md"`、`args` 字符串化 JSON 及紧凑日志多包一层引号的编码形态，同时过滤普通散文提及）覆盖仅通过 `read_file` 加载的自动来源 skill；四者均未出现则直接放行。

---

## 4. 候选发现与多轮压缩状态机（手动 + 自动双来源，基于磁盘文件解析）

### 4.1 两种候选来源（`origin`）

| `origin` | 识别来源 | 匹配与防伪规则 |
| :--- | :--- | :--- |
| **`manual`** | `USER_INPUT`（`source == "USER_EXPLICIT"`）末尾 CLI 追加的 `<ADDITIONAL_METADATA>` 块 | 1. 剥离末尾合法成对的 `<USER_SETTINGS_CHANGE>...</USER_SETTINGS_CHANGE>`，验证正文以 `<USER_REQUEST>\r?\n` 开头、以 `</ADDITIONAL_METADATA>` 结尾；<br>2. 线性预扫 + 两遍严格 O(n) 同名隔离预配对与主栈线性配对（同轮独立调用隔离）：预扫全部 `/<cmd> is a [Slash Command]:[ \t]*\r?\n<TAG>` 开标签与已出现标签的 `</TAG>` 闭标签，区分后接下一条同级命令或元数据结尾的 `is_outer` 闭标签与仅隔空白紧接后续闭标签的 `next_close_tag`；经双指针线性归并有序事件流（全程无排序）后，分两遍严格 O(n) 预计算每个开标签的专属同名闭标签偏移 `same_tag_close[open_idx]`——**第一遍**对全部标签统一仅认 `is_outer` 顶层闭标签做按标签 LIFO 配对，再直接沿按起点有序的 `opens` 线性合并已闭合区间 `[start, close_pos]`；**第二遍**跳过所有落入第一遍已归属区间内的事件（包括完整闭合块自身、其嵌套开标签及正文内任意形态的字面 `</TAG>`），仅用已归属区间外的非 `is_outer` 闭标签配对剩余未匹配开标签（其中 `<SKILL>` 仍要求紧邻异名闭标签 `next_close_tag != "SKILL"` 以忽略正文普通文字前的字面 `</SKILL>`，遍历结束仍未配对记为 `None`），由此确保同轮后方完整闭合的独立调用（无论正文含散文前、末行紧邻或后接其他闭标签的字面 `</LEARN>`，只要正文内字面闭标签未直接紧邻完整的 `/<cmd> is a [Slash Command]:\r?\n<TAG>` 展开以伪造 `is_outer`）其内部字面量与最终闭标签均只归属自身，不“续命”或篡改前方残缺/已闭合内层标签（在无转义/长度前缀的纯文本格式下，若后方非 `<SKILL>` 命令正文同时包含字面 `</TAG>` 紧邻完整同级命令展开，则属已知语法边界）；再走主多标签 LIFO 栈线性配对——仅匹配栈顶同名标签（跨标签嵌套如 `<SUBAGENT>` 内嵌 `<LEARN>` 时，内层正文中的字面 `</SUBAGENT>` 因 `same_tag_close[top] > pos` 而不弹栈、被忽略），但遇结构性闭标签（`is_outer` 或 `next_close_tag`）且外层同标签仍在栈深处时，若栈顶异名标签的专属闭标签不存在或早已越过（`same_tag_close[top] is None` 或 `< pos`），则逐个弹出这类已证死或已越过专属闭合点的内层标签（每项至多入出栈一次，严格 O(n)），防止单个残缺示例或带尾随说明文字的内层示例阻断外层闭合；内层标签在同边界段内、直接闭合进父级标签（跨段仅允许闭合进异名父标签，以防跨假边界同名借闭），或为非 `<SKILL>` 标签命中自身专属闭合点且父级外层容器此后尚有闭合点（`same_tag_close[parent] > pos`）时正常弹出，顶层块收集仍严格要求 `is_outer_close`（经单调指针一次线性收集，忽略正文内孤立或行内 `</SKILL>`）；非 `<SKILL>` 顶层包装（如 `/browser`、`/learn`）按配对区间整体跳过，单个 `<SKILL>` 块内出现嵌套 `is_outer` `</SKILL>` 歧义时仅 fail-closed 跳过该争议块，不影响同轮其余块；<br>3. 边界选择、残缺粘贴隔离与多边界持续向左核实：自右向左校验 `</USER_REQUEST>\r?\n<ADDITIONAL_METADATA>`（跳过外层残留 `<ADDITIONAL_METADATA>` / `</ADDITIONAL_METADATA>` 的伪边界）；严禁无证借用后续块的闭标签来凑成早先未闭合残块，因此用户原文粘贴含伪边界与未闭合 `/fake <SKILL>` 的残缺片段（Case A）时，右侧真实边界无冲突胜出；存在多个候选边界时，无论右侧候选尾部是否带有无关未闭合包装，均沿记忆化前缀链从当前活动边界循环向左逐一检查更早边界——纯语法上已平衡闭合的包裹块直接向左推进活动边界；若为未闭合 `<SKILL>` 开头且已传入磁盘安装索引，则经长度预筛与有界预算（单条消息总计最多 8 次）的 `body_norm` 精确比对（有显式路径时仅查 `by_realpath`）核实该实装 skill 正文是否确实嵌入了伪边界与示例，一旦确证即将该覆盖区间写入 `verified_overrides` 并把活动边界继续向左推进，从而在同轮多份文档各含伪边界时逐份确证并最终从最左真实边界一次线性收集全部真实调用，绝不泄出正文示例。已知同构边界：① 当实装 `<SKILL>` 磁盘正文在调用后已漂移（或核实预算耗尽）且正文末尾恰含伪边界与未闭合的已安装同名示例时，其在磁盘与日志层面与用户残缺粘贴（Case A）逐字节同构不可区分；② 当非 `<SKILL>` 命令（无磁盘 `SKILL.md` 索引）跨伪边界嵌套同名 `<TAG>` 示例（无论内外闭标签紧邻或夹杂散文）时，其语法与用户粘贴含伪边界的残缺 `<TAG>` 后再真实调用带字面 `</TAG>` 的同标签独立命令（Case A）逐 token 同构不可区分；两类情形本实现均优先保障真实调用 Case A，不引入误伤正常用户的启发式，按右侧边界处理；<br>4. 单遍线性内层头部解析（严格不扫描正文，名称正则对括号/反引号/双引号均排除嵌套并限长 128 防回溯）：在最多 12 行的连续头部前缀内同步识别名称（`the (<name>) skill` 等，缺失兜底用外层 `cmd`）、`agy 1.5.25+` 的 `The path to the skill file is:` 显式路径（兼容同行与次行写法、CRLF/LF）及 `Here are its contents:` 分隔行（兼容第 0 行尾与独占行）；找到分隔行时其前为确定头部、其后为 `body`，路径声明为空、含 `\x00` 或同块出现多条冲突路径时标为畸形直接跳过，绝不降级为无路径旧模板；未见标准分隔行时统一置 `body = None`：只要扫满 12 行上限仍有后续行且尚未确认头部结束，无论第 0 行是否已有路径声明一律按超限歧义跳过整条调用；在 12 行上限内确认头部结束（如遇到改写分隔句）时，若后续扫描行出现路径声明则跳过，仅第 0 行附带路径时保留该显式路径，无路径时仅在第 0 行匹配受支持的调用导语（命中 `SKILL_HEADER_NAME_RE` 或去除前导水平空白后以 `The user has explicitly invoked ` 开头；拒绝仅含 `"skill"` 子串的普通语句）时保留（后续仅在 `by_name` 精确唯一时恢复，同名多份跳过）。 |
| **`auto`** | `PLANNER_RESPONSE.tool_calls` 中配对到 `GENERIC status == "DONE"` 的 `read_file` 调用 | 1. 提取 `args.Path` / `args.path`（兼容字符串化 JSON 参数及紧凑日志的双引号包裹），经 `expanduser` + 相对 `cwd` 拼接 + `os.path.realpath` 归一化；<br>2. 必须与紧随其后的同下标 `GENERIC` 配对且 `status == "DONE"`；<br>3. **精确命中 `agy` 已发现的已安装 `SKILL.md` 规范路径集合**（`realpath` 精确相等）才视为候选；读取普通文件、`references/*.md` 或未安装目录内的任意 `SKILL.md` 一律不入选。 |

**两项刻意设计约定**：
- **对 `origin: "auto"` 不做 `edit_file`/`write_file` 硬排除**：同一会话里用户可能既在遵循某 skill 又顺手修订它，也可能单纯读来检视或编辑；硬排除会误伤前者。改为在恢复提示词中明确提醒模型 `origin: auto`（即便标 `manual-only: yes`）仅代表曾 `read_file` 过该 `SKILL.md`，非当前生效规范应直接卸载，由模型结合上下文自主裁决。
- **同周期不降级，跨来源可升级**：同一周期内若某 skill 既被用户手动 `/skill` 调用又被模型 `read_file`，始终保持 `origin: "manual"` 不降级；若先 `origin: "auto"` 后在同一或后续周期被用户显式 `/skill` 调用，则升级为 `origin: "manual"`。

### 4.2 磁盘发现优先级、插件启停覆盖与纯磁盘解析

按与 `agy` 一致的发现优先级收集已安装的 `SKILL.md` 并按 `os.path.realpath` 去重保序（同时记录来源是否属于内置 `builtin/skills`）：

1. **项目层级**：以 `payload["cwd"]` 及 `payload["workspacePaths"]` 各路径为起点，逐级向上遍历至含 `.git` 的仓库根（无 `.git` 时仅查起点目录本身）；每层依次检查 `.agents`、`.agent`、`_agents`、`_agent` 下的：
   - `skills/*/SKILL.md`
   - `skills.json` 的直接 `entries`（处理 `path`、`include_only` 与 `exclude` 匹配规则，相对路径优先相对当前祖先目录、否则相对仓根解析）
   - `plugins/*/skills/*/SKILL.md`
2. **用户全局层级**：
   - `~/.gemini/config/skills/*/SKILL.md`、`~/.gemini/config/skills.json` 直接 `entries`（含 `include_only`/`exclude`）、`~/.gemini/config/plugins/*/skills/*/SKILL.md`
   - `~/.gemini/antigravity-cli/skills/*/SKILL.md`
   - `~/.agents/skills/*/SKILL.md`
3. **内置层级**（标记 `is_builtin = True`）：
   - `~/.gemini/antigravity-cli/builtin/skills/*/SKILL.md`

**插件启停优先级**：扫描任意层级的 `plugins/<dir_name>` 时，优先读取 `~/.gemini/config/config.json` 中 `plugins.<dir_name>.enabled` 的布尔覆盖值（`true` 强制启用、`false` 强制禁用）；仅当 `config.json` 未为该 `<dir_name>` 配置布尔 `enabled` 时，才回退检查 `plugin.json` 中的 `"disabled": true`。

**纯磁盘解析（不内联转储日志快照）**：所有候选均须解析到上述发现列表中实际存在的磁盘 `SKILL.md`（目录扫描核对精确文件名 `"SKILL.md"`，避免大小写不敏感文件系统误收小写 `skill.md`；路径入口均拒收含 `\x00` 的异常路径并隔离跳过），不从历史日志提取正文做内联回放：
- `origin: "auto"` 天生以规范 `realpath` 精确对应磁盘文件；
- `origin: "manual"` 采用统一身份解析规则（压前各周期、决策窗口与 `post_cp` 共用）：
  - **含有效显式路径（`agy 1.5.25+` 模板）**：经 `normalize_realpath` 归一后直接精确查已安装索引 `by_realpath`（支持跨目录软链与 `SKILL.md → instructions.md` 等文件级软链，命中后保留索引条目的展示路径与元数据，同时按已确认调用名与索引名淘汰旧同名项）；若未命中索引（文件已删、插件禁用、`skills.json` 排除或索引外路径）或路径声明畸形，**直接跳过**——不做索引外按需加载，也不按名称回退认领同名替身；
  - **无路径旧模板（`agy 1.5.20` 等历史记录）**：`body` 可用时按名称匹配索引，同名多候选时以去 frontmatter 后的归一化正文（统一 `\n` 并 `strip`）消歧（均漂移时按发现优先级取首个）；若分隔句改写导致 `body` 不可用（`body is None`），仅在 `by_name` 精确唯一时恢复，同名歧义时安全跳过；
- 若该 skill 已被删除或卸载导致磁盘上解析不到 `SKILL.md`，**直接静默跳过**，不生成内联快照。

统一后的活跃集合以规范 `realpath` 为键（存储 `name`、`path`、`origin`、`status`），天然消除手动与自动来源之间的重复条目。

### 4.3 多轮压缩前向重放状态机

将重建后的活跃分支按每个有效 `CHECKPOINT` 切分为 `epochs = [epoch_0, epoch_1, ..., epoch_{k-1}]` 以及最新 `CHECKPOINT` 之后的 `post_cp`。所有 `PLANNER_RESPONSE` 的 `read_file` 集合均统一取 §3.2 经下标配对到 `GENERIC status == "DONE"` 的 `completed_read_paths`。从空集合 `active = {}` 起依次重放每个 `epoch_i`：

1. **周期内标记前事件**（或 `epoch_0` / 无标记时的整周期事件）：
   - 遇 `USER_INPUT` 手动展开且能在磁盘索引解析到 `realpath`：先移除 `active` 中同名（`name` 相同）的旧 `realpath` 条目（避免跨压缩周期让已被项目同名版覆盖的全局旧版复活），再写入/更新 `active[rp]` 为 `origin = "manual"`, `status = "active"`。
   - 遇 `PLANNER_RESPONSE` 的 `completed_read_paths` 且 `rp` 命中已安装 `SKILL.md`：若 `rp` 不在 `active` 中，写入 `origin = "auto"`, `status = "active"`；若已在 `active` 中，**保持原有 `origin` 不降级**。
2. **统一且抗中断的恢复结算（仅 `epoch_i` 且 `i > 0`）**：
   - 定位 `epoch_i` 中**最后一条**合法 `agy-skill-recovery:v1` 恢复标记 `M`。
   - 若不存在 `M`，或 `M` 之后到本周期结束**没有任何 `PLANNER_RESPONSE`**（例如连续两次压缩之间模型尚未获得决策机会）：**原样穿透**，不移除任何项（期间若有新的 `USER_INPUT` 手动调用 `/skill` 仍按步骤 1 记入）。
   - 若存在 `M` 且之后出现过 `PLANNER_RESPONSE`：定义**决策窗口**为从 `M` 起至**“在 `M` 之后出现至少 1 条 `PLANNER_RESPONSE` 后的第一条 `USER_INPUT`”**之前（若无后续 `USER_INPUT` 则至周期末尾）。该定义同时保证：
     - 正常回复时窗口闭合于紧随回复后的下一条 `USER_INPUT`；
     - 若模型思考中被用户中断补发 `USER_INPUT_2` 再由 `PLANNER_RESPONSE_2` 响应，窗口自动延展至 `PLANNER_RESPONSE_2` 所在轮次结束，不会将 `M.offered` 误卸载，也不会把 `origin: "manual"` 降级为 `"auto"`。
   - 收集决策窗口内所有 `PLANNER_RESPONSE` 的 `completed_read_paths`（已统一要求配对到 `GENERIC status == "DONE"`，兼容带 `StartLine`/`EndLine` 的分段读取）：
     - 对 `M.offered` 中的每一项：若 `realpath(item.path)` 命中窗口内 `completed_read_paths`，则在 `active` 中保留该项，置 `status = "retained"` 且**保留其原有 `origin`**（`manual` 仍为 `manual`，`auto` 仍为 `auto`）；未命中则从 `active` 中**移除（卸载）**。
     - 若窗口内有 `USER_INPUT` 手动调用了 `/skill`（如中断补发时重敲），按步骤 1 记为 `origin = "manual"`, `status = "active"`。
     - 若窗口内 `completed_read_paths` 包含不在 `M.offered` 中的其他已安装 `SKILL.md`，若尚未在 `active` 中则按 `origin = "auto"`, `status = "active"` 加入。
3. **决策窗口之后事件**（从闭合窗口的那条 `USER_INPUT` 至周期末尾）：
   - 按步骤 1 同样规则处理新的 `/skill`（`origin = "manual"`）与新的已完成 `read_file`（若已卸载的 skill 后续再被模型成功 `read_file`，以 `origin = "auto"` 重新入列，再次压缩时仍交由模型判断）。

### 4.4 `post_cp` 压后去重与空候选静默

重放完所有压缩前周期后，扫描 `post_cp`（最新 `CHECKPOINT` 之后的事件）做本轮去重：
- **手动重敲去重**：复用 §4.2 同一套手动身份解析规则——解析命中的调用同时按规范 `realpath` 与已确认调用名/索引名剔除旧候选（确保压前加载全局版、压后手动重敲项目同名版时当轮去重且再压缩后不复活旧版）；显式路径未命中索引、路径声明畸形或无正文且同名歧义的调用直接跳过，不误删既有候选；
- **成功读取去重**：剔除已在 `post_cp` 中经 `PLANNER_RESPONSE` 配对到 `GENERIC status == "DONE"` 成功读取的 `SKILL.md`（按 `realpath` 匹配）。`PreToolUse` 正在拦截中的未执行调用（尚无 `GENERIC`）或已被 `PreToolUse` 拒绝（`GENERIC status == "ERROR"`）的 `read_file` **绝不得计入已加载**，否则盲步提出 `read_file(SKILL.md)` 会导致误放行或 `PreInvocation` 误跳过恢复。

过滤并经磁盘解析后，若候选列表为空：
- `PreInvocation` 直接静默返回 `{}`（**不写入**空 `offered` 标记）；
- `PreToolUse` 直接返回 `{"decision": "allow"}`。

---

## 5. 永久协议契约（`agy-skill-recovery:v1`）

恢复消息的**第 1 行**是机器可解析的永久协议头，后续正文为非协议提示词（可在不升级版本号的前提下自由演进）。

> **协议稳定性**：`agy-skill-recovery:v1` 线格式已冻结为长期稳定契约。任何缺少必填字段或字段非法的不规范注释都会被解析器安全忽略，不抛错也不阻断执行。

### 5.1 线格式与字段定义

```html
<!-- agy-skill-recovery:v1 {"offered":[{"name":"release-guard","path":"/abs/path/to/release-guard/SKILL.md","origin":"manual"}]} -->
```

- 编码：单行紧凑 JSON（`separators=(",", ":")`, `ensure_ascii=False`，序列化后再将 `U+2028`/`U+2029`/`U+0085` 显式转义为 `\uXXXX` 以防 `splitlines()` 切碎首行），包裹在 `<!-- agy-skill-recovery:v1 ` 与 ` -->` 之间，位于 `PreInvocation` 注入 `systemMessage` 的首行（解析首行统一采用 `split("\n", 1)[0].rstrip("\r")`）。
- 必填结构：
  - 顶层必须为 JSON 对象，包含非空数组 `offered`；
  - `offered` 的每一项必须为 JSON 对象，且包含：
    - `name`：非空（去空白后非空）字符串；
    - `path`：非空、不含 `\x00` 的绝对路径字符串（`os.path.isabs(path)` 为真）；
    - `origin`：枚举值，仅允许 `"manual"` 或 `"auto"`。
- **刻意保持精简的字段边界**：
  - 不写 `cp_line` / `cp_step`：该消息本身在 `.jsonl` 中已有 `step_index` 与相对 `CHECKPOINT` 的位置，避免协议与物理行号耦合；
  - 不写 `mode` / `inline`：所有项均指向磁盘 `SKILL.md` 绝对路径，不包含内联快照字段。
- **向前兼容**：解析器**必须忽略顶层及 `offered` 元素中的未知扩展字段**，以便未来增量扩展不破坏既有 `v1` 解析器。

### 5.2 严格防伪造与容错规则

仅当 transcript 记录**同时满足**以下全部条件时才承认为有效恢复标记：

1. `type == "SYSTEM_MESSAGE"` 且 `source == "SYSTEM_SDK"`；
2. `content` 以 `agy` 固定的 `PreInvocation` 外层包装前缀开头：
   ```text
   The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the system as important information to pay attention to.

   <SYSTEM_MESSAGE>
   The following system message was injected by a PreInvocation hook:
   ```
3. 该前缀之后紧接的第 1 行严格以 `<!-- agy-skill-recovery:v1 ` 开头、以 ` -->` 结尾；
4. 注释内 JSON 合法且全部必填字段通过上述 schema 校验。

任何畸形、缺字段、非法 `origin`/相对路径，或出现在 `USER_INPUT` / `PLANNER_RESPONSE` / 非首行的伪造注释，一律**安全忽略**——不抛错、不阻断执行、不误抑制恢复。

---

## 6. 非协议提示词与上下文占用呈报

### 6.1 压缩后已用上下文总量呈报

仅直接呈报压缩后的**已用上下文总量**（不拆系统提示、工具定义、摘要等细项），token 估算函数统一为：非空文本 `est_tokens(text) = max(1, round(len(text.encode("utf-8")) / 3))`（空或缺失为 `0`，贴合中英混合语料实测 ~0.34 tok/B）。按两类路径分别取数：

1. **有有效盲步 `PLANNER_RESPONSE` 路径**（`post_cp` 中存在 `input_tokens + cache_read_tokens > 0` 的 `PLANNER_RESPONSE`，覆盖自动压缩与 `/compact <msg>`）：
   - 取 `post_cp` 中**最后一条**有效 `PLANNER_RESPONSE`，计算：
     ```text
     used_tokens = input_tokens + cache_read_tokens + output_tokens + sum(est_tokens(step) for step in trailing_post_cp_steps)
     ```
   - 必须将 `input_tokens` 与 `cache_read_tokens` 相加（实测 `agy 1.5.20` 中 `input_tokens` 仅为未命中缓存的新增输入，不含 `cache_read_tokens`）；
   - 当存在后续 `post_cp` 步骤（如被拒后的 `GENERIC` 或跨轮长消息 `USER_INPUT`）或叠加了非零 `output_tokens` 时标约等号 `~`（如 `~15.5k tokens`），仅当既无后续步骤且 `output_tokens == 0` 时展示精确值（如 `15.5k tokens`）。
2. **裸 `/compact` 路径**（`post_cp` 中无有效 `PLANNER_RESPONSE`）：
   - 取重建后活跃分支中**首条**有效 `PLANNER_RESPONSE`（`input_tokens + cache_read_tokens > 0`），扣除其之前所有步骤（若其前已有更早 `CHECKPOINT`，则自该 `CHECKPOINT` 起算）的 `est_tokens` 作为常驻 `baseline`，再加上本次最新 `CHECKPOINT` 正文与 `post_cp` 全部步骤的 `est_tokens`：
     ```text
     baseline = max(0, first_planner(input_tokens + cache_read_tokens) - sum(est_tokens(step) for step in steps_before_first_planner))
     estimated_used = baseline + est_tokens(latest_checkpoint_content) + sum(est_tokens(step) for step in post_cp)
     ```
   - 展示格式带约等号：`~15.5k tokens`；若活跃分支不存在有效首条 `PLANNER_RESPONSE`，则省略上下文占用行，不编造数字。

### 6.2 自动压缩阈值呈报

- 读取环境变量 `AGY_CLI_AUTO_COMPACT_OVERRIDE`；
- **仅当**其值为合法正十进制整数（全 ASCII 数字且 `> 0`）时，在有上下文占用行时一并展示阈值，例如：
  `Context after compaction: ~15.5k / 35.0k tokens (auto-compact threshold)`；
- 未设置或值非法时**不硬猜或写死默认值**，仅展示已用总量，例如：
  `Context after compaction: ~15.5k tokens`。

### 6.3 候选清单去冗余与消歧展示

为避免与系统提示 `<skills>` 重复浪费上下文，同时防止在内置 skill、自定义 agent 或同名覆盖场景下路径缺失或重载错版：

- **常规非内置、且磁盘上无同名多候选的 `manual-only: no` skill**：
  自然语言行**省略 `path` 与 `description`**，仅展示 `name`、`origin`、`manual-only: no`、`status`、`size`，例如：
  `- \`frontend-style\` | origin: auto | manual-only: no | status: active | size: ~2.4 KiB / ~820 tokens`
- **`manual-only: yes`**、**内置来源（`builtin/skills`）**、或**磁盘存在同名多候选需要消歧**的项：
  在自然语言行**展示 `path`**（确保模型读回精确版本）；其中 **`manual-only: yes` 或内置来源**同时展示折叠为单行并截断至最多 120 字符的 **`description`**。
- 第 1 行 `<!-- agy-skill-recovery:v1 ... -->` 协议头始终统一记录每个候选的绝对 `path`，供状态机跨压缩追踪 `read_file` 保留判定。
- **单行与字符卫生**：正文候选行的 `name` 与 `description` 清洗换行、控制符及 `U+2028`/`U+2029`；展示 `path` 仅在含换行或控制符时使用可逆单行 JSON 转义（正常路径保持原样），协议头 `offered` 保留原值以保证无损往返。
- **优先级排序与输出预算护栏**：所有候选按四级优先级 `(manual+manual_only > manual > auto+manual_only > auto, -last_active_seq)` 稳定排序（同事件多 skill 保持原序），并受输出预算上限约束（`MAX_MESSAGE_UTF16_UNITS = 8_500`，对标约 2,200 tokens），按 `L0 完整版 → L1 省略描述 → L2 精简提示词头 → L3 截断尾部候选（严格保持协议头 offered 与正文列表 1:1 一致，并附省略条数说明计入预算）→ L4 单条仍超限则 fail-open 返回空` 逐级降级；常规少量候选（如 1–8 个）均落在 L0 完整版。

### 6.4 完整提示词模板

#### `PreToolUse` 拒绝提示文本（`PRETOOL_DENY_REASON`）

```text
Context compaction just occurred and previously active skill instructions have not been recovered yet. Stop this tool batch so skill recovery can run on the next step before you re-evaluate what actions are permitted.
```

#### `PreInvocation` 恢复消息完整模板

```markdown
<!-- agy-skill-recovery:v1 {"offered":[{"name":"release-guard","path":"/abs/path/to/release-guard/SKILL.md","origin":"manual"},{"name":"frontend-style","path":"/abs/path/to/frontend-style/SKILL.md","origin":"auto"}]} -->
[Post-Compaction Skill Recovery]
Context after compaction: ~15.5k / 35.0k tokens (auto-compact threshold)
Context compaction removed the full body of previously loaded skills. Review the candidates below and decide autonomously which ones to keep or drop:

1. Judge each skill against the overall ongoing task in the compaction summary (not only the latest user message), weighing its value against the current context footprint and each skill's token size below.
2. Evaluate `manual-only: yes` (`disable-model-invocation: true`) skills with extra care—especially those with `origin: manual`: they are absent from `<skills>`, so once dropped they cannot be auto-recovered from `<skills>` unless the user manually invokes them again. Keep them if their workflow or constraints still govern the ongoing task; drop them if that task or mode is clearly finished or unrelated. Skills with `manual-only: no` remain listed in `<skills>` and can be safely dropped now and reloaded later if needed.
3. Check `origin: auto` critically (even when marked `manual-only: yes`): it only means `SKILL.md` was opened with `read_file` earlier, which may have been merely for inspecting, reviewing, or editing the file rather than following it as an active workflow rule—drop it directly if it is not governing the ongoing task.
4. Decide solely from the compaction summary, the metadata below, and `<skills>`—do NOT call `read_file` on a `SKILL.md` just to peek or check whether you need it (reading it counts as keeping it).
5. Strict first-batch order: if you decide to keep ANY skill(s), your FIRST tool call batch MUST ONLY invoke `read_file` on the chosen `SKILL.md` path(s) (parallel `read_file` calls are allowed; use the exact `path` shown on the candidate line when present, or the path listed in `<skills>` otherwise). Do NOT mix edit, write, command, or delegation tools, and do NOT emit a final answer in that batch; read the full skill instructions first (and any remaining segments or referenced companion docs in follow-up calls as needed), then continue.
6. If you decide to drop all listed skills, skip reloading and proceed directly with the ongoing task.
7. Briefly report your decision to the user in one concise line (in the conversation's language) stating which skills were kept/reloaded and which were dropped—skip this note only if the reply must follow a strict machine-readable format (e.g., raw JSON).

Candidate skills active before compaction:
- `release-guard` | origin: manual | manual-only: yes | status: active | size: ~3.2 KiB / ~1090 tokens | path: `/abs/path/to/release-guard/SKILL.md` | Enforce release checklist and delegate code edits to subagents.
- `frontend-style` | origin: auto | manual-only: no | status: active | size: ~2.4 KiB / ~820 tokens
```

*(当未配置合法 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 时，第 3 行仅显示 `Context after compaction: ~15.5k tokens` 或 `Context after compaction: 15.5k tokens`；当活跃分支无有效 `PLANNER_RESPONSE` 用量记录时省略该行。)*

---

## 7. 已知边界与已淘汰方案

### 7.1 已实测证伪或淘汰的备选方案（`agy 1.5.20`）

| 备选方案 | 淘汰原因与实测依据 |
| :--- | :--- |
| **旁路复用压缩前会话 Prompt Cache** | **实测证伪**。在同会话热缓存达 90.1%–94.5% 的情况下，多款不同档位模型跨 `/fork` 或跨新会话发送 100% 相同前缀的缓存命中率均精确为 **0%**（缓存严格绑定 `conversation_id`）；且无任何无头 CLI / ACP / HTTP `fork` API，而在 hook 内对运行中的同一 `conversation_id` 重入 `agy -r` 会导致无锁并发覆盖写损坏 `.db` 与乱序污染日志。 |
| **压缩后基于 `/fork` 发起旁路裁决** | 无无头 `fork` API（仅交互式 TUI 可用，易被信任弹窗与 banner 阻断），0% 缓存命中，额外背负 ~15K 默认系统提示开销（~20.8K uncached tokens）与 ~23s 延迟。 |
| **压缩后以极简 `agy -p` 调旁路轻量模型裁决** | 虽可将输入压至 ~2.8K tokens（注：`agy 1.5.20` 无 `--no-rules` 标志且 `tools: []` 与 `--json-schema` 冲突会死循环），但每次压缩在 `PreInvocation` 内制造 ~9s 无进度黑盒卡顿、遗留孤儿 `.db` 会话、强耦合自定义 agent 与具体模型名，且弱模型旁路一旦误卸载纪律 skill 无法自救。 |
| **经 `userMessage` 通道注入恢复提示** | 实测会落盘为 `USER_INPUT (source: SYSTEM_SDK)`，并在下次压缩时被原样整段复制进新 `CHECKPOINT` 的 `# User Requests`，导致历史污染与摘要雪球膨胀。 |
| **压缩后全量直注手动 skill 正文（全留思路）** | 虽在单手动 skill 场景可省 1 轮往返（实测快 26%–29%），但退回到“全留”极端：已完成的一次性手动 skill 无法跨压缩自动卸载，多 skill 叠加时持续挤占上下文窗口。 |

### 7.2 诚实边界

1. **自动压缩 / `/compact <msg>` 后的纯文本盲步首答**：若压缩后首个 `PLANNER_RESPONSE` 未调用任何工具而是直接以纯文本收尾，则不会触发 `PreToolUse`；本方案刻意不挂 `Stop` 强续，恢复延至下一轮用户消息进入 `PreInvocation` 时自动执行。
2. **TUI `/fork` 后的新分支会话**：`agy 1.5.20` 执行 `/fork` 时惰性创建空白 `transcript_full.jsonl`，仅记录分叉后的新步骤而不复制分叉前历史（完整历史仅在内部私有 SQLite `.db` 中）。本钩子刻意不读取未文档化的私有 `.db` 内部结构，分叉后如需延续之前加载的 skill 重新调用一次即可。
3. **磁盘文件已删除或同名替换的 skill**：由于所有候选均严格按磁盘已安装索引解析、不做历史日志内联转储，压缩前激活但压缩时已从磁盘移除、卸载或被排除的 skill 将被静默跳过。对于 `agy 1.5.25+` 写入显式路径的手动调用，未命中索引时会直接跳过而不再误认领同名替身；仅**无路径旧模板**（如 `agy 1.5.20` 历史记录）在原文件已删除且磁盘恰巧存在另一份同名 skill 时，按名称回退仍可能匹配到剩余同名文件。
4. **文件名不含 `SKILL.md` 的软链别名**：Fast-Path 预筛针使用 `b'SKILL.md"'` / `b'SKILL.md\\"'` 过滤普通散文提及；若模型通过文件名不以 `SKILL.md` 结尾的自定义软链别名去 `read_file` 某已安装 skill 且此前从未有过手动展开，预筛将不会命中该别名。
5. **盲步恰好先发 `read_file(SKILL.md)`**：在自动压缩后第 1 个盲步中，若模型自发提出 `read_file(SKILL.md)`（单独或与其他工具并发），`"matcher": "*"` 的 `PreToolUse` 仍会统一拦停一次再由 `PreInvocation` 注入清单——安全无害（保证整批并发工具零漏放），代价仅为多 1 次往返。
6. **裸 `/compact` 估算与中途换模型**：裸 `/compact` 估算依赖活跃分支首条有效 `PLANNER_RESPONSE` 推算常驻 `baseline`；若中途切换过分词器差异显著的模型，估算值存在一定偏差，仅作权衡参考（已显式加 `~` 标注）。
