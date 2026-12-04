# codex-skill-recovery 架构与协议设计

> 本文面向维护与扩展 `codex-skill-recovery` 的开发者与 Agent，完整说明 AI Native 恢复理念、单钩子生命周期（`SessionStart`）、基于物理历史基底（`history_base`）的无状态 Rollout 扫描、多轮压缩状态机、`v1` 永久协议契约与已知边界。目标运行环境为 **Codex CLI**（基于 `codex-cli 0.172.0` 源码与真机实测验证），单文件 Python 3.9+ 纯标准库实现，无外部依赖、无外置状态文件、无旁路 LLM 调用。

---

## 1. 设计理念：AI Native 的压缩后 Skill 去留决策

上下文压缩（手动 `/compact`，以及 `PreTurn` / `MidTurn` / `PostTurn` 自动压缩）会重建上下文窗口，并将此前加载的完整 skill 正文移出历史（后台前缀压缩保留在 live suffix 中的条目除外）。在 Codex 中：

- 显式调用 `$skill` / `[$skill](path)` 注入的 `<skill>...</skill>` 片段属于隐藏上下文消息（`CONTEXTUAL_USER_FRAGMENT_MATCHERS`），Remote Compaction V2、Local Compaction 与 TokenBudget 重置都会将其从压缩前缀中丢弃；
- 模型通过 shell/命令工具隐式读取的 `SKILL.md` 属于工具输出，压缩后同样全部丢弃；
- 压缩后重新渲染的 `<skills_instructions>`（`Available skills`）清单**仅包含未禁用隐式触发的 skill**；在 `agents/openai.yaml` 中声明了 `policy.allow_implicit_invocation: false` 的仅手动触发 skill（`manual-only`）既丢失正文又不在清单内，模型极易静默违背既有约束。

另一端的全留策略（无条件将所有历史 skill 正文塞回上下文）不仅会让已完成的一次性流程 skill 在后续无关任务中持续干扰行为，还会迅速撞上 Codex 单条 hook `additionalContext` 默认 `2,500` tokens 的截断溢出上限（`DEFAULT_HOOK_OUTPUT_TOKEN_LIMIT`）。

**本设计取 AI Native 中间路线**：由 hook 提供低冗余的结构化候选摘要，把每个 skill 的**保留或卸载权交给当前会话的执行模型自主裁决**：

1. **按整体任务判断**：对照压缩后的会话上下文与持续任务（而不仅是最新一条用户消息）决定每个 skill 是否仍然适用。
2. **可选上下文水位参考**：若最新压缩检查点之后 rollout 已权威落盘 `event_msg.token_count`（压缩后估算占用与有效上下文窗口），一并呈报，配合每个候选 skill 的体积与约略 token 占用供模型权衡；缺失时直接省略，不读取或猜测外部配置文件。
3. **非对称风险提醒**：显式标出 `manual-only: yes`（`allow_implicit_invocation: false`）的风险——它不在 `Available skills` 目录中，一旦卸载无法自动再发现，只能由用户再次手动 `$skill` 调用；同时提醒 `origin: auto`（即便标 `manual-only: yes`）仅代表此前通过命令读取过该 `SKILL.md`，可能只是查看或编辑文件，非当前生效规范应直接卸载。
4. **工具解耦的统一重载方式**：无论原本是手动 `$skill` 还是自动读取，模型决定保留的 skill 统一由模型调用自身当前可用的文件/命令读取工具从磁盘完整读回 `SKILL.md`（若本轮用户输入已显式附带该 skill 完整正文则无需重复读盘），不在提示词中硬编码具体底层工具名（兼容 Code Mode `exec`、传统 `exec_command` 及未来可能新增的原生读取工具）。
5. **用户可见简短汇报**：要求模型完成决策后，在回复中用简短一句话（跟随当前对话语言）向用户说明保留/重载了哪些 skill、卸载了哪些 skill，服从当前会话更严格的输出格式要求。

---

## 2. 运行时架构与单钩子生命周期（`SessionStart`）

### 2.1 为何仅需单个 `SessionStart` 钩子（零 `PreToolUse`、零盲跑）

核查 Codex `0.172.0` 源码与真机实测得到三项关键契约：

1. **`PreCompact` / `PostCompact` / `PreModelRequest` 均不支持注入模型上下文**：前两者的返回 schema 严格拒收未知字段（`deny_unknown_fields`），`systemMessage` 仅作 UI 警告展示，纯文本 stdout 被忽略，`continue: false` 只能中止本轮；后者为纯观测器。
2. **Root 会话全压缩路径统一汇流到 `SessionStart(source="compact")`**（`replace_compacted_history`）：
   - 无论手动 `/compact`、`PreTurn`、**`MidTurn`（轮次中途自动压缩）**还是 `PostTurn` 自动压缩，Codex 写盘 `RolloutItem::Compacted` 后都会入队 `SessionStartSource::Compact`；
   - 在 `MidTurn` 自动压缩后，Codex 在进入压缩后第一次模型采样**之前**就会同步执行 `SessionStart(source="compact")`；手动 `/compact` 与 `PostTurn` 压缩则在下一轮开始、首次模型采样之前同步执行；
   - 触发前已通过 FIFO `Persist` 屏障确保最新 `type: "compacted"` 完整落盘至 `transcript_path`；
   - `SessionStart` 返回的 `hookSpecificOutput.additionalContext` 以 `role: "developer"`（`content_item_kinds: ["hooks.additional_context"]`）实时写入新历史并进入压缩后**第一帧**模型上下文，且在下次再压缩时自然折叠，不会雪球堆叠。
3. **无盲步、无工具调用开销**：Root 会话压缩后第一帧即已看到恢复清单，因此完全不需要挂载 `PreToolUse` 去拦截盲跑工具，日常工具调用零额外进程开销。

```mermaid
flowchart TD
    M1["手动 /compact 或 PostTurn 压缩"] --> C1["Codex 写入 compacted (+ replacement_history), 入队 compact"]
    A1["PreTurn 或 MidTurn 自动压缩"] --> C1

    C1 -->|"同进程继续推理或新轮开始"| S1["SessionStart (source=compact)"]
    C1 -->|"未进入新轮即退出, 之后执行 /resume"| S2["SessionStart (source=resume)"]

    S1 --> G1{"存在有效压缩边界 且 其后无 v1 标记?"}
    G1 -->|"否"| SKIP["返回 {} (幂等跳过)"]
    G1 -->|"是"| RUN["按 history_base 重建历史 → 重放状态机 → 剔除 replacement_history 已存活项"]

    S2 --> G2{"存在有效压缩边界, 其后无 v1 标记 且 无任何压后对话/工具推进?"}
    G2 -->|"否 (普通旧会话 resume)"| SKIP
    G2 -->|"是 (压后即退再续)"| RUN

    RUN -->|"无磁盘可恢复候选"| SKIP
    RUN -->|"有候选"| BUD["硬预算封顶 (<= 2,200 tokens), 保持 offered 与正文一致"]
    BUD --> INJ["返回 hookSpecificOutput.additionalContext (developer + v1 标记)"]
    INJ --> P1["模型在压缩后第一帧自主决策: 先完整读回保留项 / 跳过即卸载, 回复附一行汇报"]
```

### 2.2 `source == "resume"` 精准防漏与防误触

由于 `SessionStartSource::Compact` 的待执行队列仅存于内存、不跨进程持久化，若用户在手动 `/compact` 或 `PostTurn` 压缩结束后直接退出 Codex、随后通过 `/resume` 续接，新进程触发的是 `SessionStart(source="resume")` 而非 `compact`。

推荐将钩子注册为 `SessionStart` 且 `matcher = "compact|resume"`，两者均以**存在有效压缩边界**为前提：

- **`source == "compact"`**：最新压缩边界之后不存在独立的合法 `codex-skill-recovery:v1` 恢复标记即可触发（存在则幂等跳过）。
- **`source == "resume"`**：仅当最新压缩边界之后**同时满足**：
  1. 不存在独立的合法 `codex-skill-recovery:v1` 恢复标记；
  2. 不存在任何实质性压后推进——即没有新的真实用户消息（排除 `<skill>` 片段与系统注入）、没有 `assistant` / `agent_message` 输出、也没有任何工具调用或非 `ContextCompaction` 的项完成事件（`function_call` / `custom_tool_call` / `local_shell_call` / `web_search_call` / `image_generation_call` / `item_completed`）。

由此精准兜底「刚压缩完未继续对话即退出再 `/resume`」的空档，同时避免对已推进多轮的历史会话 `/resume` 产生误触发。

### 2.3 输入/输出契约、防溢出硬预算与 Fail-Open 准则

- **二进制读取 `stdin`**：统一用 `sys.stdin.buffer.read().decode("utf-8", errors="replace")` 解码，免疫 `LC_ALL=C` 等非 UTF-8 locale 下含非 ASCII 路径或文本引发的 `UnicodeDecodeError`。
- **事件与会话守卫**：
  - 仅在 `hook_event_name == "SessionStart"` 且 `source in ("compact", "resume")` 时运行；
  - 校验 `transcript_path` 为非空字符串且文件存在；
  - 读取当前文件首行 `session_meta`：仅当 `payload.source` 为字典且包含 `"subagent"` 或 `"internal"` 键（如 `{"subagent": ...}`）时直接返回 `{}`（精确放行字符串来源如 `"cli"`/`"vscode"`/`"exec"` 及 `{"custom": "..."}` Root 会话，同时杜绝把 `fork_turns="all"` 继承的父级编排 skill 注入子代理）。
- **严格输出格式**：
  - Codex `SessionStartCommandOutputWire` 启用了 `#[serde(deny_unknown_fields)]` 与 `camelCase` 字段命名，注入时仅输出：
    ```json
    {"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"..."}}
    ```
  - 无需注入、不满足条件或捕获任意异常时，一律 fail-open 输出 `{}` 并以退出码 `0` 退出（`json.dumps(..., ensure_ascii=True)` 保证任意 locale 下单行合法 ASCII JSON），绝不阻断会话启动或压缩流程。
- **防 `output_spill` 截断的硬预算保护（核心不变量）**：
  - 源码确认 Codex 在 `additionalContext` 超过 `DEFAULT_HOOK_OUTPUT_TOKEN_LIMIT = 2_500` tokens（按 `ceil(len(utf8_bytes) / 4)` 估算）时，会在文本最前面强插 `Warning: truncated output ...` 并做首尾截取，这会直接破坏第 1 行 `<!-- codex-skill-recovery:v1 ... -->` 协议头，导致幂等去重和状态机全部失效。
  - 因此生成端必须对**最终完整输出文本**执行硬预算封顶：`ceil(len(message.encode("utf-8")) / 4) <= 2200`（预留 300 tokens 安全余量），分级降级：
    1. 正常体量（常见 200–600 tokens）：完整输出；
    2. 超预算时第 1 级：移除候选行中的 `description` 文本；
    3. 仍超预算时第 2 级：将非协议指令段切换为紧凑版说明；
    4. 仍超预算时第 3 级（极端几十个 skill 或超长路径）：按优先级（`manual` + `manual-only` > `manual` > `auto` + `manual-only` > `auto`，同级按最近活跃倒序）截断候选列表，**使第 1 行协议头 `offered` 与正文实际展示的候选严格 1:1 一致**（未放进 `offered` 的其余项不会在下次压缩被结算卸载，而是自然保持待决）；若连单项候选都无法装入预算，静默返回 `{}`（绝不发出会被 Codex 截断破坏协议头的半残消息）。

---

## 3. 无状态 Rollout 扫描与物理历史重建

脚本不维护任何外置状态文件，以 `transcript_path` 及其物理历史基底链为唯一事实源：

### 3.1 基于 `history_base` 的物理前缀重建（统一覆盖 `thread/revert` 与 `Referenced` Fork）

Codex `0.172.0` 的 `thread/revert` 与 `ForkPersistence::Referenced` 均**不复制**截断后的父历史到新文件，而是在新文件的 `session_meta.payload.history_base` 中声明物理不可变历史前缀：

```json
{
  "thread_id": "<base_rollout_id>",
  "end_ordinal_exclusive": 42,
  "end_byte_offset": 128450
}
```

其中 `history_base.thread_id` 实际标识**物理基底 rollout ID**（可能不同于逻辑 `forked_from_id`——revert 会更换物理基底而保留旧的 `forked_from_ordinal_exclusive`）。

重建规则：
1. 若 `session_meta.payload.history_base` 为有效字典，以 `history_base.thread_id` 为目标 rollout ID，在当前 rollout 所在目录、`$CODEX_HOME/sessions` 与 `$CODEX_HOME/archived_sessions` 中定位对应明文 `.jsonl` 文件（文件名以 `-<rollout_id>.jsonl` 或 `_<rollout_id>.jsonl` 结尾）；
2. 读取前缀记录时严格受 `end_byte_offset`（若为非负整数且未越界）与 `ordinal < end_ordinal_exclusive`（若为非负整数）双约束截断，并支持递归追溯多层 `history_base`（最大深度 8，使用已访问规范路径集合防环）；
3. 若物理基底文件不存在或已被后台压缩为 `.jsonl.zst`，在零外部依赖前提下优雅停止继续向上追溯、仅基于可确认的本地记录重建，绝不报错；
4. 常规 `ForkPersistence::Copied`（无 `history_base`）已完整包含历史，直接扫描当前文件即可。

### 3.2 压缩边界识别与旧版 `thread_rolled_back` 兼容

- **主压缩边界**：所有顶层 `type == "compacted"` 记录均视为独立压缩检查点（`paginated` 与 `legacy` 在 `0.172.0` 下均持久化 `type == "compacted"`）。
- **极老 rollout 兼容回退**：仅当整条重建后的历史中**完全不存在**任何 `type == "compacted"` 时，才回退识别 `type == "event_msg"` 且 `payload.type == "context_compacted"` 作为压缩边界。
- **旧版 `thread_rolled_back` 兼容**：仅按真实用户轮次（非 `<skill>` 片段、非系统隐藏片段的 `role == "user"` 消息，不把可能空转的 `turn_started`/`task_started` 计为用户轮）向前撤回 `num_turns` 轮事件。

### 3.3 流式扫描与快路径

流式逐行解析 rollout，仅保留状态机与水位所需的精简结构（不缓存巨型命令输出与推理文本）；在确认最新压缩边界后，对不满足 §2.2 条件的 `compact`/`resume` 请求立即返回 `{}`。

---

## 4. 候选发现与多轮压缩状态机（手动 + 自动双来源）

### 4.1 两种候选来源（`origin`）

| `origin` | Rollout 识别来源 | 匹配与防伪规则 |
| :--- | :--- | :--- |
| **`manual`** | `type == "response_item"`, `payload.type == "message"`, `payload.role == "user"` | 1. 若记录存在 `payload.internal_chat_message_metadata_passthrough` 字典（`0.172.0` 现行格式），则**必须**命中 `content_item_kinds` 含 `"skills.selected_skill_instructions"`（防止用户在普通对话中粘贴 `<skill>` 文本伪造 `manual`）；<br>2. 仅当记录缺少该 passthrough 字段（旧版/精简历史）时，兼容单段 `input_text` 严格以 `<skill>\n<name>...</name>\n<path>...</path>\n` 开头（允许 `<path>` 后存在可选 `<resource_access>...</resource_access>` 行）并以 `\n</skill>` 结尾，且 `<path>` 归一化后命中磁盘已安装 `SKILL.md`；<br>3. 直接提取 `<name>` 与 `<path>`，按规范 `realpath` 指向本地磁盘文件。 |
| **`auto`** | **主路径**：`type == "event_msg"`, `payload.type == "item_completed"`, `payload.item.type == "CommandExecution"`<br>**兼容路径**：`response_item.function_call`（`exec_command` / `shell_command` / `shell` / `read_file`）配对成功的 `function_call_output` | 1. **路径基准归一化**：`item.cwd` 在 `0.172.0` 中序列化为 `file://` URI（含 percent-encoding），须经 `decode_path_uri()` 还原为本地绝对路径（同时兼容裸路径）；`item.command` 为 `list[str]`（如 `["/bin/zsh", "-lc", "..."]`），先解包 shell `-c`/`-lc` wrapper；<br>2. **结构化优先**：优先读取 `item.parsed_cmd` 中 `type == "read"` 的 `path`（Codex 已将前置 `cd` 折算进 `parsed_cmd.read.path`，只需对相对路径拼接 `decode_path_uri(item.cwd)`，不重复叠加 `cd`）；<br>3. **保守命令回退**：对 `parsed_cmd` 退化为 `unknown` 的命令，按 `&&`/`\|\|` /`;`/`\|` 分段并使用 `shlex` 拆词（保留单引号不展开变量的差异），跟踪段内字面量 `cd <dir>` 更新基准目录；**仅认明确只读文件命令**（`cat`/`sed`/`head`/`tail`/`bat`/`nl`/`awk`/`less`/`more`），严格排除 `sed -i`/`-ni`/`--in-place` 就地修改、排除写向文件或丢弃输出的重定向（`> /dev/null`、`> .../SKILL.md`）及非全文读取/变更命令（`ls`/`wc`/`stat`/`file`/`find`/`rg`/`grep`/`git`/`rm`/`mv`/`cp`/`chmod`/`touch`/`mkdir`/`echo`/`printf` 等）；不做不可靠的 `python` 源码静态猜测；<br>4. **成功性与完整度区分**：`status == "completed"` 且 `exit_code == 0` 才记为读取成功；`exit_code != 0` 记为读取失败（仅用于防止将失败重试误判为卸载）；`head -n <k>` / `tail -n <k>` 当显式行数 `k <= 20` 时仅作候选发现、不单独结算 `retained`；<br>5. 归一化 `os.path.realpath` 后**必须精确命中已安装 `SKILL.md` 集合**才入选。 |

**两项刻意设计约定**：
- **对 `origin: "auto"` 不做编辑命令硬排除**：同一会话里用户可能一边遵循某 skill 一边微调它，也可能只是读取检查或修改；改为在恢复提示词中明确提醒模型 `origin: auto` 仅代表曾读取过该 `SKILL.md`，非当前生效规范应直接卸载。
- **按规范 `realpath` 标识身份，同路径不降级**：Codex 允许按路径显式选择多个不同路径的同名 skill；活跃集合严格以 `os.path.realpath` 为键，**只有指向同一物理文件才合并**（绝不按 `name` 误删另一路径的合法 skill）。同一路径既被手动调用又被读取时保持 `origin: "manual"` 不降级；先 `auto` 后被显式 `$skill` 调用则升级为 `origin: "manual"`。

### 4.2 磁盘发现优先级、`manual-only` 判定与 `world_state` 可见性印证

1. **已安装本地 `SKILL.md` 发现范围**（按 `os.path.realpath` 去重保序）：
   - **项目级**：以当前会话 `cwd`（优先 hook stdin `cwd`，回退最新 `turn_context.cwd` / `session_meta.cwd`）向上遍历至含 `.git` 的仓库根（无 `.git` 时仅查 `cwd` 本身），每层依次扫描 `.codex/skills` 与 `.agents/skills` 下的 `SKILL.md`（有限深度递归，跳过 `.git`/`node_modules`）。
   - **用户级**：`$CODEX_HOME/skills`（默认 `~/.codex/skills`，排除 `.system`）与 `~/.agents/skills`。
   - **系统内置级**（标记 `is_system = True`）：`$CODEX_HOME/skills/.system`。
   - **管理员级**：`/etc/codex/skills`（若存在）。
   - **`world_state` 扩展发现（覆盖本地插件缓存与 `extra_skill_roots`）**：解析 rollout 中 `world_state.state.host_skills.body` 的 `### Skill roots` 映射表（`- \`r0\` = \`/abs/path\``）与各条目 `(file: rN/.../SKILL.md)`，将其解析出的现有本地 `SKILL.md` 一并纳入已安装集合。
2. **Codex 专属 `manual-only` 判定**：
   - 不使用 `SKILL.md` frontmatter 的 `disable-model-invocation`（Codex 不认该字段）；
   - 读取同目录 `<skill_dir>/agents/openai.yaml`，以零依赖解析器同时支持标准缩进块（`policy:\n  allow_implicit_invocation: false`）与合法单行流式映射（`policy: { allow_implicit_invocation: false }`），忽略注释并正确处理嵌套块；仅显式为 `false` 时判为 `manual-only: yes`。
3. **基于最新压后 `world_state` 的可见性与路径展示规则**：
   - 从最新压缩边界后的 `world_state.state.host_skills.body` 提取当前实际可见的 `SKILL.md` 规范路径集合 `visible_catalog_rps`；
   - **仅当**该 skill 同时满足 `manual-only: no`、非系统内置、磁盘无同名多候选，**且**确认其 `realpath` 位于 `visible_catalog_rps` 中时，自然语言候选行才省略 `path` 与 `description` 去冗余；
   - 其他所有情况（`manual-only: yes`、系统内置、同名多候选、不在常驻目录或压后 `world_state` 不可用导致可见性未知）一律在候选行**保留绝对 `path`**（对 `manual-only: yes`、系统内置或未在常驻目录确认的项同时附单行截断至 120 字符的 `description`）。
4. **纯磁盘解析**：已从磁盘删除或卸载的 `SKILL.md` 静默跳过，不从历史日志内联回放正文。

### 4.3 多轮压缩前向重放状态机（含后台压缩存活项与中断待决保护）

将重建后的活跃事件按有效压缩边界切分为 `epochs = [epoch_0, epoch_1, ..., epoch_{k-1}]`（对应边界 `cp_0, ..., cp_{k-1}`）以及最新压缩边界 `cp_{k-1}` 之后的 `post_cp`。从空集合 `active = {}`（键为规范 `realpath`）起逐周期前向重放：

1. **周期内标记前事件**（或 `epoch_0` / 无标记周期）：
   - 遇显式 `<skill>` 且磁盘解析到 `realpath`：写入/更新 `active[rp]` 为 `origin = "manual"`。
   - 遇成功读取已安装 `SKILL.md`：若 `rp` 不在 `active` 中，写入 `origin = "auto"`；若已在 `active` 中，保持原 `origin` 不降级。
2. **周期内恢复结算（仅 `epoch_i` 且 `i > 0`）**：
   - 定位 `epoch_i` 中最后一条独立的合法 `codex-skill-recovery:v1` 恢复标记 `M`（不把封装在 `compacted.payload.replacement_history` 内部继承来的旧标记误认为本次压缩已运行过 hook）。
   - **确定决策窗口与完成态**：从 `M` 之后扫描至本周期内第一条**非 `<skill>` 的真实用户消息**之前（若无后续真实用户消息则至周期末尾），区分以下三种状态：
     - **未开始决策**：窗口内无任何模型输出（无 `assistant`/`agent_message` 且无工具调用）→ **全部原样穿透**，不卸载任何项。
     - **决策被中断（待决）**：窗口内出现 `event_msg.turn_aborted`，或存在工具调用/中间消息但既未出现 `event_msg.task_complete`/`turn_complete` 也没有后续正常用户消息自然闭合且无最终 `assistant` 回复 → 对窗口内已完整重读的 `M.offered` 项保留（并重建/保持其 `item.origin`）；对**尚未读到的其余 `M.offered` 项保持待决（不卸载）**，彻底避免部分重载后被用户中断补发导致手动 skill 误卸载。
     - **完整结束决策**：窗口正常闭合且未发生 `turn_aborted` → 对 `M.offered` 中每一项：
       - 若 `realpath(item.path)` 命中窗口内完整读取集合 `reloaded_rps`：在 `active` 中保留/重建（兼容冷 `.zst` 父历史缺失场景），保持 `item.origin` 不降级；
       - 若 `realpath(item.path)` 在窗口内曾尝试读取但失败（`exit_code != 0`）：保持待决，不卸载；
       - 若窗口内有同路径的显式 `<skill>`（例如 `PreTurn` / 手动 `/compact` 下本轮用户新敲 `$skill` 落在 `M` 之后）：视为有效保留并置为 `origin = "manual"`；
       - 其余未命中项从 `active` 中**移除（确认卸载）**。
   - 结算完成后，应用窗口内新出现的显式 `<skill>`（升级/记为 `origin = "manual"`）与其他不在 `M.offered` 中的已安装 `SKILL.md` 成功读取（记为 `origin = "auto"`）。
3. **决策窗口之后事件**：按步骤 1 同规则处理本周期剩余事件。
4. **压缩检查点 `cp_i` 的 `replacement_history` 存活核对（处理后台前缀压缩 live suffix）**：
   - 在离开 `epoch_i`、跨过 `cp_i` 时，若 `cp_i` 为 `type == "compacted"` 且包含 `payload.replacement_history` 列表，扫描其中仍存活在压缩后新窗口内的显式 `<skill>` 消息，提取其规范 `realpath` 集合 `survived_in_window_rps`：
     - 这些条目仍完整留在当前窗口，保持其在 `active` 中的状态（若原本未入列则记为 `origin = "manual"`）；
     - 跨过最新压缩检查点 `cp_{k-1}` 后，`survived_in_window_rps` 中的项直接从**本次**恢复候选清单中排除（免于要求模型重读窗口里已有的正文，且因为未放进 `offered`，下次再压缩时也不会被误结算为卸载）。
5. **`post_cp` 压后去重与空候选静默**：
   - 剔除在 `post_cp` 中已再次显式 `<skill>` 注入或成功完整读取的同 `realpath` 项；
   - 过滤磁盘已不存在的 `SKILL.md` 后，若候选为空，静默返回 `{}`（不写空 `offered` 标记）。

---

## 5. 永久协议契约（`codex-skill-recovery:v1`）

恢复消息的**第 1 行**是机器可解析的永久协议头，后续正文为非协议提示词（可在不升级版本号的前提下自由演进）。

### 5.1 线格式与字段定义

```html
<!-- codex-skill-recovery:v1 {"offered":[{"name":"release-guard","path":"/abs/path/to/release-guard/SKILL.md","origin":"manual"}]} -->
```

- 编码：单行紧凑 JSON（`separators=(",", ":")`, `ensure_ascii=False`），包裹在 `<!-- codex-skill-recovery:v1 ` 与 ` -->` 之间，位于 `additionalContext` 首行。
- 必填结构：
  - 顶层为 JSON 对象，含非空数组 `offered`；
  - `offered` 每项为 JSON 对象，包含：
    - `name`：去空白后非空字符串；
    - `path`：非空绝对路径字符串（`os.path.isabs(path)` 为真）；
    - `origin`：枚举值，仅允许 `"manual"` 或 `"auto"`。
- **一致性与向前兼容**：`offered` 必须与正文展示的候选严格一一对应；不写物理行号/ordinal，不内联正文快照；解析器忽略顶层及 `offered` 元素中的未知扩展字段。

### 5.2 严格防伪与容错规则

仅当独立 rollout 记录**同时满足**以下条件时承认为有效恢复标记：

1. 顶层 `type == "response_item"`、`payload.type == "message"` 且 `payload.role == "developer"`（封装在 `compacted.payload.replacement_history` 内的历史拷贝不算作本次压缩后的独立标记）；
2. 仅当 `payload` **真正缺失** `internal_chat_message_metadata_passthrough` 键（旧版/精简夹具，不含显式 `null`）时放宽为 `role == "developer"` 校验（`role == "user"` 或 `"assistant"` 一律拒绝）；只要存在该键（`0.172.0` 现行格式），它必须是字典，其 `content_item_kinds` 与 `content_item_metadata` 均须与 `content` 等长且按索引对齐，对应位置的 `content_item_kinds[i]` 须为 `"hooks.additional_context"` 且 `content_item_metadata[i].provenance.hook` 严格为 `true`；
3. 首个 `input_text` 段的第 1 行严格以 `<!-- codex-skill-recovery:v1 ` 开头、以 ` -->` 结尾，且内部 JSON 通过 schema 校验。

任何畸形、缺字段、非法 `origin`/相对路径、被截断破坏首行的文本或出现在用户/助手消息中的伪造注释，一律安全忽略。

---

## 6. 非协议提示词与可选上下文水位呈报

### 6.1 可选上下文水位（纯 Rollout 权威源，不猜配置文件）

上下文占用属于**可选参考信息**，仅直接取最新压缩边界之后 rollout 已落盘的权威 `event_msg.token_count` 记录，绝不读取或猜测外部 `config.toml`（避免 profile、CLI `-c` 覆写、项目配置及 90% 截断规则带来的口径偏差）：

- 读取最新压缩边界后最新一条含正整数 `info.last_token_usage.total_tokens` 的 `event_msg.token_count`：
  - 同时存在正整数 `info.model_context_window` 时展示：
    `Context after compaction: ~38.1k / 475.0k tokens (context window)`
  - 仅存在 `total_tokens` 时展示：
    `Context after compaction: ~38.1k tokens`
  - 两者均未落盘时直接省略该行。

### 6.2 候选 Skill 体积估算

对每个候选磁盘 `SKILL.md` 文件：
- 字节大小 `size_bytes` 以 KiB 展示（如 `~5.9 KiB`）；
- 约略 token 占用沿用统一口径：`est_tokens = max(1, round(size_bytes / 3))`（贴合中英混合语料 ~0.34 tok/B）。

### 6.3 完整恢复提示词模板

```markdown
<!-- codex-skill-recovery:v1 {"offered":[{"name":"release-guard","path":"/abs/path/to/release-guard/SKILL.md","origin":"manual"},{"name":"frontend-style","path":"/abs/path/to/frontend-style/SKILL.md","origin":"auto"}]} -->
[Post-Compaction Skill Recovery]
Context after compaction: ~38.1k / 475.0k tokens (context window)
Context compaction removed the full body of previously loaded skills. Review the candidates below and decide autonomously which ones to keep or drop:

1. Judge each skill against the overall ongoing task in the compacted conversation context (not only the latest user message), weighing its value against the current context footprint and each skill's token size below.
2. Evaluate `manual-only: yes` (`allow_implicit_invocation: false`) skills with extra care—especially those with `origin: manual`: they are absent from the Available skills catalog, so once dropped they cannot be auto-discovered unless the user manually invokes them again. Keep them if their workflow or constraints still govern the ongoing task; drop them if that task or mode is clearly finished or unrelated. Skills with `manual-only: no` that remain in Available skills can be safely dropped now and reloaded later if needed.
3. Check `origin: auto` critically (even when marked `manual-only: yes`): it only means `SKILL.md` was read via a command or tool earlier, which may have been merely for inspecting, reviewing, or editing the file rather than following it as an active workflow rule—drop it directly if it is not governing the ongoing task.
4. Decide solely from the compacted context, the metadata below, and Available skills—do NOT open or read a `SKILL.md` just to peek or check whether you need it (reading it counts as keeping it).
5. Reload before acting: if you decide to keep ANY skill(s) whose full body is not already attached in the current user turn, open and read the full chosen `SKILL.md` file(s) from disk using your available file-reading or shell tool before making edits, delegating, running unrelated task actions, or emitting a final answer (use the exact `path` shown on the candidate line when present, or the path listed in Available skills otherwise; parallel reads are fine).
6. If you decide to drop all listed skills, skip reloading and proceed directly with the ongoing task.
7. Unless the current session requires a stricter output format, briefly report your decision to the user in one concise line (in the conversation's language) stating which skills were kept/reloaded and which were dropped.

Candidate skills active before compaction:
- `release-guard` | origin: manual | manual-only: yes | size: ~3.2 KiB / ~1090 tokens | path: `/abs/path/to/release-guard/SKILL.md` | Enforce release checklist and delegate code edits to subagents.
- `frontend-style` | origin: auto | manual-only: no | size: ~2.4 KiB / ~820 tokens
```

---

## 7. 配置载体、Hook Trust 与已知边界

### 7.1 配置载体与 Hook Trust 约束

- **同配置层二选一**：Codex 支持在 `config.toml`（`[[hooks.SessionStart]]`）或 `hooks.json` 中配置钩子，但同一配置层（如用户级 `~/.codex/`）若同时在两处定义了非空 hooks，每次启动都会触发 `error` 级告警（`loading hooks from both ... prefer a single representation for this layer`）。用户应统一选择一种载体。
- **Hook Trust 门禁**：Codex `0.172.0` 对所有非托管的用户级/项目级 hook 默认标记为 `Untrusted`，未信任前不会执行。首次安装或修改 hook 配置后，需在交互式 TUI 启动审阅提示或 `/hooks` 面板中确认信任（Codex 会将规范化哈希写入 `~/.codex/config.toml` 的 `[hooks.state]`）；自动化/非交互场景可使用 `--dangerously-bypass-hook-trust`。

### 7.2 诚实边界（已确认范围外）

1. **首版仅覆盖 Root 主会话，不覆盖 Subagent 压缩**：Codex `0.172.0` 源码在 `hook_runtime.rs` 中仅于 `Startup | Fork` 触发 `SubagentStart`，压缩时跳过 `SessionStart(compact)` 与 `SubagentStart`；而 `PostCompact` 不支持 `additionalContext`。若兜底 Subagent，必须引入全局 `PreToolUse`（因 matcher 无法按 subagent 过滤，所有 Root 工具调用均需启动一次 hook 进程再按 `agent_id` 早退）并对同帧并发工具做整批 `deny`，同时还须剔除 `fork_turns="all"` 继承的父级编排 skill 防止角色污染，复杂度与收益失衡，故首版明确限定覆盖 Root 主会话。
2. **`history_base` 指向已压缩的冷父文件 `.jsonl.zst`**：为保持 Python 3.9+ 零外部依赖，仅追溯明文 `.jsonl` 物理基底；若引用的冷基底已被后台压缩为 `.jsonl.zst`，将优雅停止向上追溯、仅基于可确认的本地记录运行（普通未归档/未压缩的历史及 `Copied` fork 不受影响）。
3. **动态/混淆 shell 命令读取 `SKILL.md`**：Codex 本地 CLI 隐式读取 `SKILL.md` 不在 rollout 中写专用标志，需从 `CommandExecution` / `function_call` 识别；标准直读命令（`cat`/`sed`/`head`/`tail`/`bat`/`nl`/`awk` 等直接带 `SKILL.md` 路径）均可准确识别，但经脚本间接封装或动态拼接路径的读取无法静态还原。
4. **磁盘文件已删除、云端 skill 或自定义非标准 skill 根**：所有候选严格按本地磁盘已安装 `SKILL.md`（标准目录 + `world_state` 声明的本地根目录）解析，已卸载/删除的 skill 静默跳过；仅存在于云端执行环境的远端 `skills.read` skill 不在本地磁盘发现范围内。
5. **在配置中禁用但仍存在于磁盘的 skill**：脚本不解析用户 `config.toml` 的 `[[skills.config]]` 禁用表；若某已禁用 skill 仅因用户手动查看其 `SKILL.md` 而作为 `origin: auto` 候选出现，由提示词规则 3 交模型结合上下文直接卸载。
