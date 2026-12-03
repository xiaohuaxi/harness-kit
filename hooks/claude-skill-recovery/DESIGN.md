# claude-skill-recovery 架构与协议设计

> 本文面向维护与扩展 `claude-skill-recovery` 的开发者与 Agent，完整说明在 Claude Code 原生重注入机制基础上的 AI Native 压缩后 Skill 治理理念、单钩子生命周期（`SessionStart(compact)`）、Subagent 隔离、树形活跃主链回溯、防伪造提取、Claude Code 独有的双分支多轮压缩状态机、`v1` 永久协议契约、硬字符预算降级、测试矩阵与能力边界。目标运行环境为 **Claude Code**（基于 `2.1.331` / `2.1.335` 实测验证），单文件 Python 3.8+ 纯标准库实现（`+x` 可执行），无外部依赖、无外置状态文件、无旁路 LLM 调用。

---

## 1. 设计理念：与原生重注入协同的 AI Native 压缩后 Skill 治理

与其他在上下文压缩时“全清”已加载 Skill 正文的 CLI 不同，Claude Code 内置了一套**不可关闭、不可调参**的原生压缩后重注入机制（`attachment.type == "invoked_skills"`）：将内存 `invokedSkills` 表中记录的 Skill 按最近使用顺序（MRU）回灌进压缩后的上下文，单条硬截断上限 **20,000 字符**（约 5K tokens），总预算硬上限 **100,000 字符**（约 25K tokens）。

实测 `2.1.331` / `2.1.335` 确认，这套固定硬规则在真实长会话中存在 **5 类系统性失效与副作用**：

1. **100K MRU 静默淘汰最早的长期手动 Skill**：用户常在会话开场调用长期约束型手动 Skill（如角色规范、流程纪律，且往往声明 `disable-model-invocation: true`）。随后多轮任务再加载 5–6 个较大 Skill 后，最早的长期 Skill 会因超出 100K 总预算被**静默淘汰**（无任何告警，且同步从内存 `invokedSkills` 表清除）。由于声明了 `disable-model-invocation: true`，它既不在系统 `skill_listing` 目录中，调用 `Skill` 工具也会被运行时硬拒绝——模型唯一合法的自救路径是凭绝对路径对其 `SKILL.md` 调用 `Read` 工具。
2. **冷 `--resume` 后首次压缩 100% 失忆**：若会话加载了若干 Skill 后在**从未压缩**的情况下退出，随后通过 `--resume` 恢复并触发首次压缩，原生 `invoked_skills` 将**完全为空（0 条）**。根因在于 `--resume` 仅从磁盘已有的历史 `invoked_skills` 附件重建内存表，不扫描原始 `/skill` 或 `Skill` 工具记录。
3. **超 20,000 字符长 Skill 静默截尾**：超过 20,000 字符的 Skill 会被截断尾部，仅在末尾附一句通用脚注，模型通常不会主动去 `Read` 剩余规则，导致尾部关键约束静默失效。
4. **`Read`-only 加载的 `SKILL.md` 永不进入原生表**：直接通过 `Read` 打开的 `SKILL.md`（**包括上轮压缩后刚通过 `Read` 救回的 `manual-only` Skill**）绝不会进入内存 `invokedSkills`，只能挤占 5 文件的近期读取附件池（超约 5K tokens 还会退化为无正文引用）。这意味着在第 1 次压缩中靠 `Read` 救回的长期 Skill，到了第 2 次压缩仍会再次消失。
5. **反向噪声——已完成的一次性 Skill 霸占 MRU 顶部**：刚执行完的一次性任务 Skill 排在 MRU 最前，既挤占 100K 预算把早期长期 Skill 挤出，又带着过时指令与历史 `ARGUMENTS` 留在上下文中干扰后续任务。

**本设计取 AI Native 协同路线**（参考社区关于压缩后交由工作模型自主裁决 Skill 去留的思路，见[公开讨论](https://x.com/xiaohuaxi28/status/2127056891130126396)）：不与不可关闭的原生机制硬碰硬，也不在钩子里强行塞回大段正文或做静态一刀切，而是由单个轻量 Hook 在压缩后第一帧向当前会话的执行模型呈报一份紧凑的结构化候选清单，把每个 Skill 的**三态裁决权交给模型自身**：

1. **仍需且上方完整可见 → 直接遵守，不重复 `Read`**，零额外工具往返；
2. **仍需但原生缺失或截断 → 先用 `Read` 读取绝对路径救回或补读尾部**（明确禁止对 `manual-only: yes` 调用 `Skill` 工具，避免触发工具报错，且禁止重放一次性初始化步骤与旧 `ARGUMENTS`）；
3. **已完成或无关（含仅 `Read` 查阅/编辑过的 `SKILL.md`）→ 明确忽略放弃**，即便原生重注入仍把它排在上方；
4. **用户可见一行汇报**：要求模型完成决策后，用当前对话语言以一行简短说明告知用户保留/补读与忽略了哪些 Skill（受严格机器格式约束时可省略）。

> **诚实定位**：本 Hook 无法关闭或拦截原生 `invoked_skills`，也无法回收原生为已完成 Skill 消耗的上下文预算（最多 100K 字符）。它的精确价值在于：**补齐原生 4 类漏失（淘汰、冷 resume、截尾、`Read`-only 再失忆）并从行为层面抑制第 5 类（已完成 Skill 反向干扰）**。

---

## 2. 运行时架构与单钩子生命周期（`SessionStart(compact)`）

### 2.1 为何仅需单个 `SessionStart`（`matcher: "compact"`）

在 Claude Code `2.1.331` / `2.1.335` 上对手动 `/compact` 与回合中途（mid-turn）自动压缩做全链路实测，两者遵循完全一致的执行与落盘时序：

1. **`PreCompact`**（`trigger: "manual" | "auto"`）：在压缩摘要生成之前触发。
2. **内存压缩**：运行时在内存中生成 `isCompactSummary` 与原生 `invoked_skills` 附件（**此时尚未刷盘**）。
3. **`SessionStart`（`source: "compact"`）**：
   - 在**压缩后第一次模型请求之前同步触发——即便处于 mid-turn 自动压缩内部亦然**；
   - 其返回的 `hookSpecificOutput.additionalContext` **立即可见于压缩后第一帧模型推理**，不存在任何盲步窗口；
   - **关键时序特征**：在 `SessionStart(compact)` 执行的瞬间，**本次新生成的** `compact_boundary`、`isCompactSummary` 与新 `invoked_skills` **尚未刷盘**；但压缩前全部历史记录（包含上一轮压缩已刷盘的 `compact_boundary`、`invoked_skills` 与 `hook_additional_context`）均已完整落盘。
4. **`PostCompact`**：紧随 `SessionStart(compact)` 执行，无注入上下文或决策控制能力，且此时新边界仍未落盘。
5. **批量刷盘**（`PostCompact` 后约 10ms）：运行时一次性将新 `compact_boundary`（`parentUuid: null`、`logicalParentUuid: <prev_tail>`）、`isCompactSummary`、原生 `invoked_skills`、`hook_success` 以及本 Hook 刚刚产出的 `hook_additional_context` 共同写入 `transcript_path`。

```mermaid
flowchart TD
    M1["手动 /compact"] --> C1["Claude Code 内存中执行压缩 (生成摘要与原生 invoked_skills, 尚未刷盘)"]
    A1["Mid-turn / 自动压缩"] --> C1

    C1 --> S1["SessionStart (source=compact) 同步触发 (紧接压缩后第一帧模型请求之前)"]
    S1 --> SUB{"校验 stdin agent_id 身份"}
    SUB -->|"非法类型 / 纯空白"| SKIP["Fail-Open 返回 {}"]
    SUB -->|"非空字符串 (Subagent)"| SUBCHK{"校验 session_id/agent_id 与子代理目录/软链边界?"}
    SUBCHK -->|"否 (严禁读父或兄弟日志)"| SKIP
    SUBCHK -->|"是"| TREE["读取目标 transcript → 树形活跃主链回溯"]
    SUB -->|"缺失 / None / 空串 (主会话)"| TREE

    TREE --> SM["结构化防伪提取 + 双分支多轮压缩状态机重放"]
    SM -->|"无磁盘有效候选"| SKIP
    SM -->|"有候选"| BUD["全级别统一排序 + 8,500 字符硬预算分级降级 (L0→L4), offered 与正文 1:1 一致"]
    BUD -->|"L4 单条仍超限"| SKIP
    BUD -->|"预算内"| INJ["返回 hookSpecificOutput.additionalContext (v1 协议头 + 三态指令)"]

    INJ --> FLUSH["同批次刷盘: compact_boundary + summary + invoked_skills + hook_additional_context"]
    FLUSH --> LLM["压缩后第一帧模型推理: 完整可见则沿用 / 缺失或截尾则先 Read / 已完成则忽略 + 一行汇报"]
```

### 2.2 明确不挂载的其他 Hook 及实测依据

| 备选 Hook | 不挂载的原因（实测依据） |
| :--- | :--- |
| **`PreCompact`** | 双阶段对照实测（`PreCompact` 引导摘要记录 Skill 状态 + `SessionStart(compact)` 注入路径）与单钩子 `SessionStart(compact)` 在**本次 A/B 所测行为指标上全部一致**；且手动 `/compact` 时 Claude Code 会把 `PreCompact` 的 stdout 明文直接刷屏打印到终端并写入 `<local-command-stdout>`，既破坏交互观感又额外污染压缩摘要。 |
| **`PreToolUse` 盲步闸门** | 实测 mid-turn 自动压缩下 `SessionStart(compact)` 已同步执行于紧接着的第一次 post-compact 模型采样之前，模型第一帧即看到恢复清单，零盲步窗口；省去 `PreToolUse` 可确保日常每次工具调用零额外进程开销。 |
| **`PostCompact`** | 不支持 `additionalContext`，丢弃 `systemMessage` 与 `continue`，无决策控制能力，且触发瞬间新边界同样尚未刷盘。 |
| **`UserPromptSubmit`** | 仅在用户发消息时触发，无法覆盖 mid-turn 自动压缩后的同轮续跑，且每次用户发言都会多启一次进程。 |
| **`SessionStart(resume)`** | 两种典型场景均已闭环：① 冷 `--resume` 后首次压缩本身就会触发 `SessionStart(compact)`；② 压缩完成后 `SessionStart(compact)` 产出的 `hook_additional_context` 立即随当次批次刷盘持久化，因此压缩后直接退出再 `--resume` 时该恢复提示仍在历史上下文中可见，无需在 `resume` 时重复挂载或去重。 |

### 2.3 协议契约、编码安全、硬字符预算与 Fail-Open 准则

- **单文件、零依赖、无外置状态**：Python 3.8+ 纯标准库实现，脚本具备可执行权限（`+x`），不读写外部缓存/状态文件，不调用旁路 LLM。
- **二进制读取 `stdin` 与纯 ASCII JSON 输出**：
  - 入口强制使用 `sys.stdin.buffer.read().decode("utf-8", errors="replace")` 解码，免疫 `LC_ALL=C` 等非 UTF-8 locale 下含中文路径或非 ASCII 文本引起的 `UnicodeDecodeError`；
  - `stdout` 统一使用 `json.dumps(obj, ensure_ascii=True, separators=(",", ":"))` 输出单行合法 ASCII JSON，避免任何 locale 下触发 `UnicodeEncodeError`。
- **严格事件守卫与全程 Fail-Open**：
  - 仅当 `hook_event_name == "SessionStart"` 且 `source == "compact"` 时执行主流程；
  - 任何不匹配事件、JSON 解析失败、缺少必要字段、目标文件不可读或未预期异常，一律输出 `{}` 并以退出码 `0` 退出，绝不阻断会话或压缩流程。
- **标准输出格式**：
  ```json
  {"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"..."}}
  ```
- **防 10,000 字符硬上限溢盘的分级预算保护（核心不变量）**：
  - Claude Code 对单条 `additionalContext` 设有不可调高的 **10,000 字符**硬上限（按 JS `String.prototype.length` 即 UTF-16 code units 计算）。一旦超出，运行时会将内容溢写到临时文件、仅向模型注入前 2,000 字符预览，**且不会提示模型去读该文件**——结果是候选列表后半段与行动指令被静默斩断。
  - **全级别统一排序与渲染净化**：在进入 L0–L3 任意级别渲染前，全部磁盘有效候选先统一按以下固定四级优先级排序（同优先级内按最近活跃序号 `last_active_seq` 倒序排列，最近活跃的优先展示与保留）：
    1. `origin == "manual"` 且 `manual-only: yes`
    2. `origin == "manual"` 且 `manual-only: no`
    3. `origin == "auto"` 且 `manual-only: yes`
    4. `origin == "auto"` 且 `manual-only: no`
    渲染候选行的 `name` 与 `description` 前，一律清理换行符（`\r`、`\n`、`\u2028`、`\u2029`）与其余控制字符并折叠多余空白，防止破坏单行结构或注入伪造行。
  - 生成端对最终完整的 `additionalContext` 执行严格预算封顶：**`utf16_len(text) <= 8_500`**（其中 `utf16_len(s) = len(s.encode("utf-16-le")) // 2`，与 JS `string.length` 精确一致；相比 10,000 上限预留 1,500 字符安全余量），按以下五级依次降级：
    - **L0（默认完整）**：完整版提示词 + 按上述统一顺序排列的完整候选行（含单行截断至 120 字符的 `description`）；
    - **L1（缩减描述）**：移除所有候选行中的 `description` 文本，保留 `name`、`origin`、`manual-only`、体积、截断预警与 `path`；
    - **L2（紧凑模板）**：将非协议自然语言说明切换为紧凑版模板（完整保留三态行动规则、截断脚注提示、1-based 行号说明、不偷看与一行汇报要求）；
    - **L3（按统一顺序尾部截断候选）**：保持紧凑版模板与无描述候选行，沿上述统一排序从尾部逐条移除低优先级候选直至满足 `<= 8_500`：
      - **1:1 一致性不变量**：第 1 行协议头 `offered` **必须**同步裁剪，与正文实际展示的候选列表严格一一对应；未纳入 `offered` 的候选不会在下轮压缩被误结算为放弃，而是自然保持待决。
      - **显式省略说明**：发生 L3 截断时，在候选清单末尾追加一行注明省略条数（如 `... (N lower-priority candidate(s) omitted due to context budget)`），该行自身亦计入 8,500 字符预算内。
    - **L4（极限兜底）**：若裁剪至仅剩 1 条最高优先级候选仍超过 8,500 字符（例如极端病态路径），静默 fail-open 返回 `{}`，绝不输出会被运行时截断的残缺载荷。

---

## 3. Subagent 隔离与树形活跃主链回溯

### 3.1 Subagent Transcript 隔离（关键实测坑点）

实测确认 Claude Code 存在一项极易踩坑的 Hook 载荷行为：当 Hook 在 **subagent** 内部触发时，stdin 载荷会包含非空的 `agent_id`（及 `agent_type`），**但 `transcript_path` 字段仍然指向父会话的主 transcript 文件**。若脚本直接按 `transcript_path` 扫描，会把父会话的编排型、全局纪律型 Skill 错误注入子代理，引发严重的角色越权与指令冲突。

必须执行以下安全分流规则：

1. **严格区分主会话与非法 `agent_id`**：读取 `agent_id = payload.get("agent_id")`。
   - **仅当** `agent_id` 缺失、`None` 或精确为空串 `""` 时，判定为主会话（`is_subagent = False`），目标日志取 `payload["transcript_path"]`；
   - 若 `agent_id` 为**非字符串类型**（如整数、布尔、列表、字典）或**纯空白字符串**（如 `"  "`），视为非法输入，直接 fail-open 返回 `{}`（**绝不落入主会话**）；
   - 若 `agent_id` 为含非空白字符的字符串，判定为子代理（`is_subagent = True`），进入下述安全路径解析，**严禁回退读取父会话 `transcript_path`**。
2. **防路径穿越标识校验（`re.fullmatch`）**：
   - 取 `session_id = payload.get("session_id")` 与 `agent_id`；
   - 两者均须为 `str`、严格通过 `re.fullmatch(r"[A-Za-z0-9._-]+", value)`（使用 `fullmatch` 彻底避免 `$` 放行尾随换行符），且**禁止** `"."` 或 `".."`；任意一项不通过直接 fail-open 返回 `{}`。
3. **子代理专属日志定位、前向兼容与逐级防软链越界校验**：
   - 记传入的 `raw_transcript_path = payload.get("transcript_path")`（须为非空字符串），以及 `expected_filename = f"agent-{agent_id}.jsonl"`；
   - **前向兼容直传路径**：若未来 Claude Code 在 subagent Hook 中直接将 `raw_transcript_path` 指向子代理自身日志——即同时满足 `os.path.basename(raw_transcript_path) == expected_filename` 且父目录名 `os.path.basename(os.path.dirname(raw_transcript_path)) == "subagents"`：
     - 核验其祖父目录名等于 `session_id`（拒绝错配其他会话的子代理日志），取曾祖父目录为 `project_dir`，并将 `<project_dir>/<session_id>.jsonl` 记为 `parent_transcript_ref`，**不再重复拼接** `<session_id>/subagents/`，直接以 `subagent_path = raw_transcript_path` 进入下述统一安全边界核验；
   - **常规拼接路径**（当前版本 `raw_transcript_path` 指向父会话日志）：
     - 取 `project_dir = os.path.dirname(raw_transcript_path)`、`parent_transcript_ref = raw_transcript_path`；
     - 构造预期子代理专属路径：
       ```text
       <project_dir>/<session_id>/subagents/agent-<agent_id>.jsonl
       ```
   - **逐级目录与软链边界核验（防逃逸至父日志或兄弟子代理）**：绝不能仅靠 `commonpath == project_dir` 放行，必须对以下全部条件逐项校验通过：
     1. 规范化根目录：`real_project_dir = os.path.realpath(project_dir)`，`real_parent = os.path.realpath(parent_transcript_ref)`；
     2. **会话目录不逃逸**：核验 `session_id in os.listdir(real_project_dir)`（精确磁盘目录项拼写，防大小写不敏感卷错配）；令 `expected_session_dir = os.path.join(real_project_dir, session_id)`，核验非软链、`os.path.realpath(expected_session_dir) == expected_session_dir` 且为目录（防止 `<session_id>` 是指向外部的软链）；
     3. **`subagents` 目录不逃逸**：核验 `"subagents" in os.listdir(expected_session_dir)`；令 `expected_subagents_dir = os.path.join(expected_session_dir, "subagents")`，核验非软链、`os.path.realpath(expected_subagents_dir) == expected_subagents_dir` 且为目录（防止 `subagents` 是指向父目录或外部的软链）；
     4. **目标文件严格归属当前子代理**：核验 `expected_filename in os.listdir(expected_subagents_dir)` 且非软链；令 `real_sub = os.path.realpath(subagent_path)`，核验：
        - `os.path.isfile(real_sub)` 为真（存在且为常规文件），且 `os.lstat(real_sub).st_nlink == 1`（拒绝硬链接别名，防止与父日志或兄弟子代理日志共享同一 inode）；
        - `os.path.dirname(real_sub) == expected_subagents_dir`（目标文件不得经软链逃出规范化 `subagents` 目录）；
        - `os.path.basename(real_sub) == expected_filename`（防止目标文件经软链重定向到同目录下的兄弟子代理 `agent-<other>.jsonl`）；
        - `real_sub != real_parent`，且当 `parent_transcript_ref` 存在时 `not os.path.samefile(real_sub, parent_transcript_ref)`（防硬链接或大小写别名命中父日志）。
   - 仅当全部校验通过时，解析 `real_sub`（支持长寿命 subagent 发生自身压缩后的 Skill 恢复）；否则一律 fail-open 返回 `{}`。

### 3.2 树形活跃主链回溯（支持多轮压缩、`/rewind` 与异步刷盘容错）

Claude Code 的 `.jsonl` transcript 是纯追加的树形事件日志：

- 普通消息节点以 `uuid` 标识自身，并以 `parentUuid` 指向前驱节点；执行 `/rewind` 后旧分支保留在文件中，新分支从回退目标节点的 `uuid` 分叉继续追加；
- 每次压缩写入的 `type == "system"` 且 `subtype == "compact_boundary"` 记录会将 `parentUuid` 置为 `null`，改由 `logicalParentUuid` 衔接上一压缩段的最后一个节点；
- 官方 `hooks.md` 指出 transcript 写入为异步刷盘，极端情况下文件末尾可能存在半截未刷完的行，或 `last-prompt` 元记录滞后于最新推进节点。

#### 读取、按会话身份过滤 `isSidechain` 与建索引

逐行以二进制读取并 `decode("utf-8", errors="replace")` 解析 JSON：
- 遇到空白行、截断损坏行或非 JSON 对象行，**静默跳过继续**（绝不因尾部半行导致整文件解析失败）；
- **按会话身份区分 `isSidechain`**：
  - **主会话（`not is_subagent`）**：建节点索引 `nodes` 与更新 `tail_uuid` 时，**跳过 `record.get("isSidechain") is True` 的节点**（防止 `/btw` 等侧链劫持活跃叶）；
  - **子代理（`is_subagent`）**：子代理日志记录通常自带 `isSidechain: true`，**保留 `isSidechain is True` 节点**；但若记录包含非空 `agentId` 字段且不等于当前 `agent_id`，则跳过该记录；
- 维护按出现序号递增的 `nodes: dict[str, dict]`（键为合法非空字符串 `uuid`，同时记录每条记录在文件中的顺序号 `_seq`）；
- 记录 `tail_uuid`（经上述身份过滤后，文件中按出现顺序最后一条具备合法 `uuid` 的树节点及其顺序号 `tail_seq`）与 `last_prompt_leaf`（最后一条 `type == "last-prompt"` 记录中合法的非空字符串 `leafUuid` 及其出现顺序号 `lp_seq`）。

#### 活跃叶节点定位（区分同链滞后 `last-prompt` 与跨分支切换）

1. 若 `tail_uuid` 不存在（空文件或无树节点），返回空链（fail-open 返回 `{}`）。
2. 先从 `tail_uuid` 沿 `parentUuid`（为空时回退 `logicalParentUuid`）逆向回溯得到主链 `tail_chain` 及其全部祖先节点集合 `tail_ancestors`（含 `tail_uuid` 自身）。
3. 若不存在有效 `last_prompt_leaf`、或 `last_prompt_leaf` 不在 `nodes` 中、或 `lp_seq <= tail_seq`：直接返回 `tail_chain`。
4. 若 `last_prompt_leaf in nodes` 且 `lp_seq > tail_seq`，**先校验 `last_prompt_leaf` 是否位于 `tail_ancestors` 中**：
   - 若 `last_prompt_leaf in tail_ancestors`（即 `last_prompt_leaf` 是 `tail_uuid` 自身或其同链祖先）：**始终保留 `tail_uuid`**，绝不倒退切掉同链已落盘的后代节点——实测 `2.1.335` 在 `Skill(...)` 调用后立即触发 mid-turn 自动压缩时，写出的 `last-prompt` 行号靠后（`lp_seq > tail_seq`）但 `leafUuid` 仍滞留在 `tool_result`，其后代 `turnCompanion` 与 `attachment` 已在同一线性链上落盘，保留 `tail_uuid` 可彻底避免漏检刚加载的 Skill；
   - 仅当 `last_prompt_leaf not in tail_ancestors`（即 `last_prompt_leaf` 位于**另一分叉分支**）且 `lp_seq > tail_seq` 时，才切换为从 `last_prompt_leaf` 回溯。

> **`/rewind` 实测行为与落盘边界说明**：在 `2.1.335` 实测确认，执行 `/rewind` 本身向 transcript 写 **0 字节**（不会把 `last-prompt` 往回改写到祖先）；当用户在回退点后发出新消息时，新消息挂在回退目标节点的 `uuid` 下形成新分支并成为新的 `tail_uuid`，本树形回溯据此精确排除被撤销分支的 Skill（甚至反超仍从内存保留被撤销 Skill 的原生 `invoked_skills`）。仅当用户执行 `/rewind` 后**尚未发新消息**即立刻触发 `/compact` 时，因磁盘上零新字节可资区分，属于平台未落盘固有边界。

#### 跨压缩段逆向回溯与环路保护

从选定的活跃叶节点 `cur_uuid` 起逆向遍历并反转：

```python
chain = []
visited = set()
cur = active_leaf_uuid
while isinstance(cur, str) and cur and cur not in visited:
    visited.add(cur)
    node = nodes.get(cur)
    if node is None:
        break
    chain.append(node)
    cur = node.get("parentUuid") or node.get("logicalParentUuid")
chain.reverse()
```

反转后的 `chain` 即为从会话起点穿越历次 `compact_boundary` 直达当前压缩前最新状态的唯一线性活跃主链；所有被 `/rewind` 放弃的侧支均被彻底隔离在外。

---

## 4. 防伪造 Skill 提取、身份键与磁盘元数据解析

### 4.1 结构化提取与防伪规则

**核心安全铁律**：严禁对普通用户对话文本或助手自由输出做子串或正则匹配（防止用户在提问中引用/粘贴 `<command-name>`、`Base directory for this skill:` 或注释伪造调用）。所有需要读取 `Base directory for this skill: <abs_dir>` 的入口（手动 `/skill` 伴生消息、`Skill` 工具伴生消息及 §5.2 原生 `invoked_skills`）均统一采用**文本首非空行锚点**（兼容 `message.content` / 附件 `content` 为 `str` 或 `list[dict(type="text")]` 文本块列表，取第一条非空行去尾 `\r` 后严格匹配前缀 `Base directory for this skill: `，且 `<abs_dir>` 须为非空绝对路径）。仅承认以下三类经结构化字段背书的原生记录，并显式排除三类非调用附件记录：

| 来源类型 | 归属 `origin` | 必备结构化特征与防伪条件 | 磁盘 `SKILL.md` 路径与名称提取 |
| :--- | :--- | :--- | :--- |
| **手动 `/skill`** | `"manual"` | 核心防伪门槛（全部必备）：<br>1. `type == "user"`、`isMeta is True`、`turnCompanion is True`、**不含**非空 `sourceToolUseID`，且 **`"rowSource" not in record or record.get("rowSource") == "local"`**（实测 `2.1.335` 交互式与 `claude -p "/<skill>"` 非交互 Worker 均落盘 `rowSource: "local"`，兼容 `2.1.330` 缺 `rowSource` 键的格式，明确拒绝显式 `rowSource: null`、`"harness"`、`"human"` 等非 `"local"` 值）；<br>2. 消息正文（兼容 `str` 或文本块列表）的**首非空行**严格匹配 `Base directory for this skill: <abs_dir>`（`<abs_dir>` 为绝对路径）。<br>（同一连续本地展开序列中紧邻前置的 `<command-name>...</command-name>` 本地命令记录仅作为**可选名称回退**，不作为前置门槛；`2.1.330` 中无 `rowSource`、无 `isMeta` 的前导 `user` 记录仅当其 `uuid` 被已验证的无 `rowSource` 手动 `/skill` 伴生记录的 `parentUuid` 严格背书时才提取 `<command-name>` 回退名。） | 拼出 `<abs_dir>/SKILL.md`；名称优先取磁盘 frontmatter `name`，回退前置 `<command-name>` 去掉前导 `/` 的值或目录名。 |
| **模型 `Skill` 工具** | `"auto"`（若该路径已为 `manual` **绝不降级**） | 三件套严格按 `tool_use.id` 关联：<br>1. `assistant` 消息中的 `tool_use` 内容块，`name == "Skill"`，记 `id = tu_id`；<br>2. 后续 `user` 消息中对应 `tool_result` 块（`tool_use_id == tu_id`），满足 `is_error` 非真，且当该 `user` 记录仅含单个 `tool_result` 块时其顶层 `toolUseResult` 为字典且 `toolUseResult.get("success") is True`（单记录多 `tool_result` 块时禁串配，见下述细则）；<br>3. 伴生消息 `type == "user"`、`isMeta is True`、`turnCompanion is True`、`sourceToolUseID == tu_id`，且正文**首非空行**严格匹配 `Base directory for this skill: <abs_dir>`。 | 拼出 `<abs_dir>/SKILL.md`；名称优先取磁盘 frontmatter `name`，回退 `toolUseResult.get("commandName")`、`tool_use.input.skill`（去前导 `/`）或目录名。成功三件套同样更新 `last_active_seq` 且保留既有 `origin: "manual"` 不降级。 |
| **`Read` 工具读 `SKILL.md`** | `"auto"`（若该路径已为 `manual` **绝不降级**） | 两件套严格按 `tool_use.id` 关联：<br>1. `assistant` 消息中的 `tool_use` 内容块，`name == "Read"`，记 `id = tu_id`；<br>2. 后续 `user` 消息中对应 `tool_result` 块（`tool_use_id == tu_id`），满足 `is_error` 非真，且符合以下三类成功形态之一：<br>   - **常规文本读**（单块且存在顶层 `toolUseResult`）：`toolUseResult.get("type") == "text"`、`file.filePath` 为非空绝对路径，且返回正行数（`file.numLines > 0`，越过 EOF 返回 `0` 行不算有效重载）；<br>   - **未变更重复读**（单块且存在顶层 `toolUseResult`）：`toolUseResult.get("type") == "file_unchanged"`（非错重复读，路径回退取对应 `tool_use.input.file_path`，若为相对路径仅允许结合该条记录携带的绝对 `cwd` 解析）；<br>   - **无顶层 `toolUseResult` 读**（实测 `2.1.335` Subagent `agent-<id>.jsonl` 中 `Read` 记录完全不含 `toolUseResult`，兼容单块与多块）：`"toolUseResult" not in record` 或为 `None`，校验该 `tool_result` 块自身文本内容非空且非空文件 / `0 lines` / 越过 EOF 提示（剥离 `<system-reminder>` 后核验，行号正文豁免防误杀），并从匹配 `tool_use.input.file_path`（相对路径仅结合记录级绝对 `cwd`）解析路径；<br>3. **精确文件名校验**：解析出的绝对路径满足 `os.path.basename(file_path) == "SKILL.md"`（**严格区分大小写**，与 Linux / WSL2 语义一致，不误匹配 `skill.md`、`README.md` 或 `references/*.md`）。 | 直接取解析后的绝对路径作为 `SKILL.md` 入口路径；名称优先取磁盘 frontmatter `name`，回退父目录名。 |

**五项关键细则**：

1. **分段 `Read`（`offset` / `limit`）与 `file_unchanged` 均视为有效活跃/重载**：对超过 20,000 字符被原生截尾的 Skill，模型按需使用 `Read(file_path, offset=..., limit=...)` 补读尾部时，只要返回成功且读出正行数（`numLines > 0`），或返回 `toolUseResult.type == "file_unchanged"`（非错重复读且路径回退指向 `SKILL.md`），或在无顶层 `toolUseResult` 时块内返回非空有效文件内容，一律视为确认该 Skill 活跃/已重载；若 `offset` 越过文件末尾导致 `numLines == 0` 或返回空/EOF 提示，则不计为有效重载。
2. **多 `tool_result` 块防串配**：当单条 `user` 记录的 `message.content` 包含多个 `tool_result` 块且顶层存在非空 `toolUseResult` 时，该顶层单一 `toolUseResult` 无法可靠映射到每个 `tool_use_id`——**严禁**将其串配给其他 `tool_use_id`：
   - 仅当该 `user` 记录恰好含 1 个 `tool_result` 块时，才将其与顶层 `toolUseResult` 绑定；
   - 含多个 `tool_result` 块且顶层存在非空 `toolUseResult` 时，`Read` 不得凭该顶层单一 `toolUseResult` 跨块归属（若顶层完全缺失 `toolUseResult` 如 Subagent 日志，则各 `Read` 块独立按自身 `is_error`、块内有效正文与匹配 `tool_use.input` 校验；若某块 `is_error is True` 则正常按 `tool_use.input` 记入失败保护）；`Skill` 则仍须同时满足该块 `is_error` 非真且存在严格绑定 `sourceToolUseID == tu_id` 的独立伴生消息（若顶层 `toolUseResult` 无法唯一归属则不强行读取其字段，依赖 `is_error` 非真 + 独立伴生消息闭环）。
3. **失败调用归属与保守保护（绝不猜 Hook `cwd`）**：
   - **失败 `Read`**：优先从对应 `tool_use.input.file_path` 解析（若为相对路径，仅允许结合该条 `tool_use` 或 `tool_result` 记录自身携带的绝对 `cwd` 拼接，**严禁使用 Hook 进程当前工作目录 `os.getcwd()` 瞎猜**）；若解析为 `basename == "SKILL.md"` 的绝对路径，记入当前回合 `failed_reload_rps`；若 `file_path` 指向 `SKILL.md` 但因相对路径缺少记录级绝对 `cwd` 而无法唯一解析（含原始相对路径在 `normpath` 前包含独立 `..` 分量的情形，防软链目录折叠错配），则保守保护可能匹配的 `offered` 候选。
   - **失败 `Skill`**：优先从对应 `tool_use.input.skill`（去除前导 `/`）或唯一绑定的 `toolUseResult.get("commandName")` 提取名称记入 `failed_reload_names`；若失败 `Skill` 无法唯一归属到单个候选（例如名称缺失或存在多个同名候选），则保守保护全部可能匹配的候选。
   - 失败调用**绝不**将 Skill 记为已加载，仅在多轮状态机分支 A 中阻止将“尝试重载但受阻/报错”的候选误判为放弃。
4. **`origin` 升级不降级原则**：同一规范路径若已为 `origin == "manual"`，后续无论通过 `Read` 补读还是成功 `Skill` 工具触发，**始终保持 `origin == "manual"` 绝不降级**并更新 `last_active_seq`；若原本是 `origin == "auto"`，后续由用户手动 `/skill` 调用则升级为 `origin == "manual"`。
5. **显式排除的非调用附件（严禁作为新调用证据）**：
   - **原生 `invoked_skills`**（`type == "attachment"` 且 `attachment.type == "invoked_skills"`）与 **原生完整正文 `attachment(type="file")`**（携带实际文件正文，不含无正文的 `compact_file_reference`）：仅用于 §5.2 多轮状态机识别「上轮压缩后原生保留集合 `native_kept_rps`」，绝不作为新调用来源；
   - **本钩子 `hook_additional_context`**（`type == "attachment"` 且 `attachment.type == "hook_additional_context"`）：仅解析第 1 行 `claude-skill-recovery:v1` 协议头，绝不从正文提取路径当作调用。

### 4.2 身份主键与展示路径分离、纯磁盘校验与安全 Frontmatter 解析

1. **身份主键（`realpath`）与展示/读取入口路径（`display_path`）分离**：
   - 内部状态机统一以 `rp = os.path.realpath(path)` 作为身份主键，指向同一物理文件的软链自动合并，而不同目录下的同名 Skill（例如项目级与全局级同名版本）各自保留独立条目，绝不按名称互相覆盖或误删；
   - **同时保留 `display_path`**：先对未折叠的原始绝对路径求物理 `rp = os.path.realpath(raw_abs)`（防止“软链目录后接 `..`”先被词法折叠错换身份），再选取仍解析到同一 `rp` 且 `os.path.basename(...) == "SKILL.md"` 的展示路径（词法归一化路径满足时优先选用，否则保留原始 `SKILL.md` 路径，避免 `SKILL.md` 软链指向 `instructions.md` 等异名文件时下轮 `Read` 断环）。正文候选行渲染时，常规路径原样输出；含换行/控制字符（或以 `"` 开头）的路径采用 JSON 字符串可逆单行转义并标注 `path (JSON-escaped; raw in header)`（确保真实 LF 与字面 `\n` 严格可区分），协议头 JSON 保留原始值。多条软链指向同一 `rp` 时，优先保留最近活跃且仍有效指向该 `rp` 的 `SKILL.md` 入口路径。
2. **纯磁盘解析**：输出候选前逐一核实目标存在于磁盘且为可读常规文件（`display_path` 仍可读且指向有效常规文件 `rp`）；已删除或卸载的 `SKILL.md` 静默跳过，绝不从历史日志内联回放正文。
3. **安全 YAML Frontmatter 解析（防块标量 `---` 误截断与超大畸形文件）**：
   - **有界读取**：仅读取文件前最多 `64 KiB`（`MAX_FRONTMATTER_BYTES = 65_536`，另加最多 2 字节前瞻用于确认 64 KiB 边界处的 LF/CRLF 行尾）解析 YAML frontmatter，避免超大或畸形无闭合 frontmatter 文件耗尽内存或超时；
   - **块标量安全切分与顶格闭合**：
     - 去除首行可能存在的 UTF-8 BOM（`\ufeff`）后，仅当第 1 行去除行尾 `\r\n` 严格等于 `---` 时进入 frontmatter；
     - **Frontmatter 闭合仅认顶格无前导空白的 `---` 或 `...`**（去除行尾空白后精确匹配，任何带前导空格的 `  ---` 无论是否在块标量内均不闭合 frontmatter）；
     - 逐行扫描顶层键值：当某顶层键的值以 YAML 块标量头开头（如 `|`、`>`、`|+`、`|-`、`>+`、`>-`、`>2`、`|2-` 等，允许末尾跟注释）时进入块标量状态；处于块标量状态期间，所有带前导空格的缩进行和空行均归属该块标量内容；仅当遇到顶格无前导空格的新行时退出块标量状态；
     - 若扫描至 `64 KiB` 上限仍未找到合法顶格闭合分隔符，视为无有效 frontmatter，安全回退为默认值（`manual-only: no`、无描述、目录名兜底）。
   - **字段语义**：
     - **行尾注释剥离**：解析未加引号的标量值时，先剥离空白之后的行尾 `# ...` 注释（例如 `disable-model-invocation: true # manual only`）；
     - `name`：顶层标量值（未引号时剥离行尾注释）去首尾空白与成对引号；
     - `description`：支持单行标量、引号标量、`|`/`>` 多行块标量，以及**无 `|`/`>` 的缩进多行普通标量**（plain multiline scalar，连续缩进行按空格拼接至下一个顶层键或闭合符），统一清理换行与控制字符、折叠连续空白为单个空格并截断至最多 120 字符；
     - `disable-model-invocation`：严格读取顶层未加引号的布尔值——剥离行尾 `# ...` 注释后大小写不敏感匹配 `true` 才判为 `manual-only: yes`；嵌套子键、带引号字符串（如 `"true"`）或 `false`/缺省一律判为 `manual-only: no`。
4. **体积估算与超 20K 字符截断预警**：
   - 字节数 `size_bytes = os.path.getsize(rp)`，以 KiB（`~X.X KiB`）与约略 token（`est_tokens = max(1, round(size_bytes / 3))`，贴合中英混合语料 ~0.34 tok/B）呈报；
   - **免读快速判定 + 流式早停计数**：因任意 UTF-8 文本恒满足 `utf16_len <= utf8_bytes`（BMP 字符 1–3 字节对应 1 个 UTF-16 code unit，非 BMP 字符 4 字节对应 2 个 units）：
     - 若 `size_bytes <= 20_000`：直接判定**未截断**（`likely_truncated = False`），无需读取全文；
     - 若 `size_bytes > 20_000`：以 UTF-8 文本模式（`encoding="utf-8", errors="replace", newline=""`，禁用通用换行转换以保证 CRLF 精确计为 2 个 UTF-16 单元）流式分块读取并累加 UTF-16 code units（`len(chunk.encode("utf-16-le")) // 2`），**一旦累计值 `> 20_000` 立即 `break`** 标记截断预警，停止读取后续内容；
   - 当确认 `char_len > 20_000` 时，在候选行显式标注 **`likely-truncated: yes (>20K chars)`**，提醒模型原生重注入会截断该 Skill 尾部。

---

## 5. Claude Code 独有的多轮压缩演化状态机

### 5.1 为何不能照搬「未重读即裁剪」

在其他压缩后清空 Skill 正文的代理平台（如 Codex 等）中，压缩清空所有正文，模型决定保留就必然发起文件读取工具调用，因此「决策回合未 `Read` ＝ 确认放弃」无歧义。

但在 **Claude Code** 中，原生机制会把部分 Skill 留在压缩后的上下文里（包括 `invoked_skills` 中完整或超 20K 截断的 Skill，以及以完整正文 `attachment(type="file")` 保留的小型 `Read`-only `SKILL.md`）：
- 若 Skill A 在 Compaction #1 后被原生保留且模型继续遵守它，模型**无需调用任何 `Read` 或 `Skill` 工具**；
- 如果 Compaction #2 盲目按「上轮 `offered` 后未见 `Read`」裁剪，会把仍在活跃生效的原生保留 Skill（含小型 `attachment(type="file")`）误杀；
- 反之，若 Skill B 在 Compaction #1 后在原生保留集合中**确实缺失**（被 100K 淘汰 / 冷 `--resume` 失忆 / `Read`-only 且未带正文留存），且模型在干净的决策回合中仍未调用 `Read` 或 `Skill` 救回，则**按协议约定推断模型已放弃** Skill B。

### 5.2 周期切分与前向重放规则

沿 §3.2 还原的活跃主链，以每条 `type == "system"` 且 `subtype == "compact_boundary"` 为界，切分为：
`epochs = [epoch_0, epoch_1, ..., epoch_m]`

> **时序对齐说明**：在本次 `SessionStart(compact)` 触发瞬间，**本次新压缩**的 `compact_boundary` 与新 `invoked_skills` 尚未落盘，因此 `epoch_m` 是“上一次已完成压缩之后、直到当前即将执行的本次压缩之前”的全部新近记录。当 `m == 0`（首次压缩）时，`epochs` 仅含 `[epoch_0]`；当 `m >= 1`（第 2 次及以后压缩）时，前一次压缩刷盘产生的 `invoked_skills`、`attachment(type="file")` 与本钩子的 `hook_additional_context` 已完整落在 `epoch_m` 的起始位置。

维护活跃表 `active: dict[str, SkillState]`（键为规范 `rp = os.path.realpath(path)`，值包含 `name`、`display_path`、`origin`、`last_active_seq`），从空字典起按 `i = 0, 1, ..., m` 依次前向重放：

#### 步骤 1：`epoch_0` 及无恢复标记周期

按主链时间顺序处理该周期内全部结构化事件（§4.1）：
- 手动 `/skill` → 写入/更新 `active[rp]`，`origin = "manual"`，更新 `display_path`（保持可读的 `SKILL.md` 入口）与 `last_active_seq`；
- 成功 `Skill` 工具或成功 `Read(SKILL.md)`（含正行数分段与 `file_unchanged`）→ 若 `rp` 不在 `active` 中则写入 `origin = "auto"`；若已在 `active` 中**保持原 `origin` 不降级**，更新 `display_path` 与 `last_active_seq`。

#### 步骤 2：`epoch_i`（`i >= 1`）双分支结算

1. **提取本周期已落盘的两份权威元数据**：
   - `M`：本周期内最后一条通过 §6.2 严格校验的 `claude-skill-recovery:v1` 恢复标记（记其候选列表为 `M.offered`）；
     - **`M.offered` 的权威范围**：`M.offered` 仅记录上轮展示给模型的候选集合，并为 `active` 中的已知候选保留其 `origin`；**`M.offered` 本身绝不凭空创造从未在活跃主链加载过的 Skill**。
   - `native_kept_rps`：本周期内上轮压缩后在上下文中由原生保留的 `SKILL.md` 规范路径集合，合并以下两类来源（并设 `native_resolution_uncertain = False`）：
     1. **原生 `invoked_skills`**：校验顶层 `type == "attachment"`、若存在 `renderedRole` 字段则须为 `"system"`、`attachment.get("type") == "invoked_skills"`。
        - **容器与路径提取**：若 `skills` 字段缺失或非列表，立即置 `native_resolution_uncertain = True`（跳过本周期分支 A 负向裁剪）；合法空列表 `[]` 表示确定为空。列表内每项的 `path` 字段是逻辑标识（如 `projectSettings:<name>`），**不是**磁盘路径；必须从每项 `content`（兼容 `str` 或文本块列表）的**首非空行**解析 `Base directory for this skill: <abs_dir>`，拼接 `<abs_dir>/SKILL.md` 并经 `os.path.realpath` 归一化后并入 `native_kept_rps`。
        - **解析失败保守兜底**：若 `attachment.get("skills")` 中存在**任意条目**无法解析出可信磁盘绝对路径（例如未来格式变更或缺少首行锚点），立即置 `native_resolution_uncertain = True`——**对该周期保守跳过分支 A 的负向裁剪**（保持待决），绝不把“身份未知”当“确定缺失”。
     2. **原生完整正文 `attachment(type="file")`**（防小型 `Read`-only `SKILL.md` 误裁）：校验顶层 `type == "attachment"`（若存在 `renderedRole` 则为 `"system"`）、`attachment.get("type") == "file"`，且**实际携带非空文件正文内容**（明确排除无正文的 `compact_file_reference` 等纯引用类型），其文件路径为绝对路径且 `os.path.basename(file_path) == "SKILL.md"` 时，将其 `os.path.realpath(file_path)` 一并纳入 `native_kept_rps`（进入分支 B 保护）。
2. **若本周期不存在 `M`**：直接按步骤 1 处理全周期事件（不裁剪）。
3. **若存在 `M`，按 `seen_assistant` 界定决策窗口并判定完成态**：
   - **决策窗口开闭（统一覆盖手动 `/compact` 与 mid-turn 自动压缩）**：
     - 从 `M` 之后按序扫描，维护 `seen_assistant = False`；
     - 在 `seen_assistant == False` 之前，跳过引发首轮推理的用户消息（例如手动 `/compact` 后用户发新问题再触发助手首帧决策）、`isCompactSummary`、本地命令与各类附件；
     - 仅在遇到**有效非错误 `assistant`** 记录（`type == "assistant"` 且 `isApiErrorMessage is not True`）时置 `seen_assistant = True`；
     - **仅在 `seen_assistant == True` 之后**遇到的第一条**真实新用户轮消息**（`type == "user"`、非 `isMeta`、非 `turnCompanion`、非纯 `tool_result`、非本地命令/中断提示；包含在 `2.1.330` 中无 `rowSource`、无 `isMeta` 且 `uuid` 被已验证的无 `rowSource` 手动 `/skill` 伴生记录 `parentUuid` 严格背书的前导 `/skill` 命令记录）或到达周期末尾时，闭合决策窗口。
   - **严格判定窗口完成态（“干净完成” vs “未开始 / 中断待决”）**：
     - **未开始决策**：窗口内未出现任何有效非错误 `assistant` 记录（`seen_assistant == False`）；
     - **中断待决**：以下任一情形均判为中断待决：
       - `native_resolution_uncertain is True`（原生保留清单含无法解析条目）；
       - 决策窗口在 `seen_assistant == True` 后遇到**未被已验证无 `rowSource` 手动 `/skill` 伴生记录背书**、无 `rowSource`、无 `isMeta`、但正文仅由本地命令标签封装构成的 `user` 记录（无法可靠区分旧式本地命令与用户逐字粘贴标签，视为不确定边界、跳过本周期负向裁剪；此类未被背书的无来源记录亦不作为手动 Skill 回退名，回退名仅取带 `rowSource == "local"`、`type == "system", subtype == "local_command"` 或经伴生 `parentUuid` 严格背书的前导命令记录）；
       - 窗口内出现中断标记（如记录含 `interrupted: true`，或用户中断提示文本如 `[Request interrupted by user`）；
       - 窗口内最后助手状态为 API 报错（`isApiErrorMessage is True`，不计入有效完成）；
       - 窗口内存在**悬空未完成的工具调用**（任意 `assistant` `tool_use.id` 在窗口内缺少对应 `tool_result`，涵盖助手输出混合文本 + `tool_use` 后被打断）；
       - 窗口内最后一条有效非错误 `assistant` 记录**未干净收敛**：若存在 `message.stop_reason` 则必须为 `"end_turn"`（`tool_use` / `max_tokens` / `pause_turn` 等均不算干净收敛）；为兼容缺失 `stop_reason` 的夹具或旧记录，缺失时要求该最终有效助手消息含非空 `text` 内容块且**不以 `thinking`-only 或待执行 `tool_use` 结尾**。
     - **决策回合干净完成**：`seen_assistant == True` 且上述全部中断/报错/未收敛条件均不触发（即同时满足：① 决策回合所有 `tool_use.id` 均有对应 `tool_result`；② 最终有效助手状态干净收敛；③ 无中断标记与不确定原生项）。
   - **非负向裁剪的保护范围（硬不变量）**：“未开始决策”与“中断待决”**仅跳过对 `M.offered` 的分支 A 负向裁剪**，本周期内（窗口前、窗口内、窗口后）全部新的成功加载事件与 `manual` 升级仍须按主链时序正常重放，绝不漏记。
4. **按主链时序重放与双分支减法结算**：
   - **阶段 4a（窗口前与窗口内正向入账）**：先按步骤 1 规则处理从周期起点至决策窗口闭合点之间的全部成功加载事件（更新 `active`、`origin` 不降级、`display_path` 与 `last_active_seq`），同时记录决策窗口内发生的成功重载集合与受阻失败保护集合（§4.1 细则 3）；
   - **阶段 4b（仅在干净窗口终点执行分支 A 减法）**：若决策回合判定为**干净完成**，遍历 `M.offered` 的每一项 `item`（`rp = os.path.realpath(item.path)`，仅作用于当前在 `active` 中且属于上轮遗留的项）执行双分支裁决：

| 分支 | 判定条件 | 状态机动作 | 背后不变量 |
| :--- | :--- | :--- | :--- |
| **分支 A：上轮原生缺失** | `rp not in native_kept_rps` | ① 若窗口内有对该 `rp` 的成功 `Read(SKILL.md)`（正行数或 `file_unchanged`）、成功 `Skill` 工具或手动 `/skill`：已在阶段 4a 更新保留，维持 `item.origin` 不降级（手动 `/skill` 升为 `manual`）；<br>② 否则若窗口内有对该 `rp` 的失败 `Read`、匹配失败 `Skill` 或无法唯一归属的保守失败保护：**保持待决，不裁剪**；<br>③ 否则（既无成功也无受阻重试）：**从 `active` 中裁剪移除**（按协议推断放弃）。 | 上轮原生确实没有它，且模型在拥有精确路径的干净回合里未重载 → 按协议约定推断模型已放弃，安全退出。 |
| **分支 B：上轮原生保留**（`invoked_skills` 或完整正文 `attachment(type="file")`） | `rp in native_kept_rps` | **绝不因未调用 `Read`/`Skill` 而裁剪！** 在 `active` 中继续保留该项并维持原有 `origin`（窗口内若有手动 `/skill`、成功 `Skill` 或 `Read` 则已在阶段 4a 同步升级/更新活跃度）。 | 模型遵守原生保留项时无需调任何工具；宁可多保留提醒一轮，绝不误杀活跃核心 Skill（含小型 `Read`-only `SKILL.md`）。未来某轮它一旦离开原生保留集合，将自然转入分支 A 退出。 |

   - **阶段 4c（窗口闭合后事件）**：继续按步骤 1 规则处理决策窗口闭合后至本周期末尾的全部事件（已裁剪的 Skill 若在后续回合被再次调用或读取，自然重新入列）。

### 5.3 本次压缩瞬间的口径约束与空候选静默

- **禁止伪造压后上下文占用**：由于本次 `SessionStart(compact)` 触发早于新 `compact_boundary` 刷盘，transcript 末尾最后一条 `assistant.message.usage` 反映的是**压缩前**的高水位而非压缩后用量。脚本**绝不**将压缩前旧 `usage` 冒充为“压缩后上下文占用”展示，而是直接省略全局上下文占用行，仅展示各候选的磁盘体积与截断预警。
- **空候选静默**：重放结束后过滤掉磁盘上已不存在的 `SKILL.md`；若剩余候选列表为空，静默返回 `{}`（绝不注入空 `offered` 协议头）。

---

## 6. 永久协议契约（`claude-skill-recovery:v1`）

恢复消息的**第 1 行**是机器可解析的永久协议头，后续正文为非协议提示词（可在不升级版本号的前提下自由演进）。

### 6.1 线格式与字段定义

```html
<!-- claude-skill-recovery:v1 {"offered":[{"name":"release-guard","path":"/path/to/release-guard/SKILL.md","origin":"manual"}]} -->
```

- 编码：单行紧凑 JSON（`separators=(",", ":")`, `ensure_ascii=False`），包裹在 `<!-- claude-skill-recovery:v1 ` 与 ` -->` 之间，位于 `additionalContext` 第 1 行。
- 必填结构：
  - 顶层必须为 JSON 对象，含非空数组 `offered`；
  - `offered` 的每一项必须为 JSON 对象，且包含：
    - `name`：去空白后非空字符串；
    - `path`：非空绝对路径字符串（`os.path.isabs(path)` 为真）；生成端写入 §4.2 保留的 `display_path`（可读且以 `SKILL.md` 结尾的规范绝对入口路径），解析端以 `os.path.realpath(path)` 与状态机主键关联；
    - `origin`：枚举值，仅允许 `"manual"` 或 `"auto"`。
- **精简边界与前向兼容**：
  - 不写入物理行号、`uuid` 或 Skill 正文快照；
  - `offered` 必须与正文展示的候选严格 1:1 一致（包括 L3 预算截断之后）；
  - 解析器**必须忽略顶层及 `offered` 元素中的未知扩展字段**，以保障未来平滑扩展。

### 6.2 严格防伪与容错规则

仅当 transcript 记录**同时满足**以下全部条件时，才承认为合法的 `claude-skill-recovery:v1` 恢复标记：

1. 顶层 `type == "attachment"`，且若存在 `renderedRole` 字段则须为 `"system"`（严格拒绝任何 `type == "user"` 或 `"assistant"` 记录）；
2. `attachment` 为字典，且 `attachment.get("type") == "hook_additional_context"`、`attachment.get("hookEvent") == "SessionStart"`；
3. 从该附件提取文本候选（优先 `attachment.get("content")`，回退 `attachment.get("additionalContext")`），显式兼容三种形态：**`str`**、**`list[str]`**（多个 `SessionStart` 钩子输出被合并在同一列表，其他钩子可能排在第 0 项）与 **`list[dict]`**（提取 `type == "text"` 元素的 `text` 字符串）；对单个字符串或列表中的**每个元素独立切分首行**：
   ```python
   first_line = item.split("\n", 1)[0].rstrip("\r")
   ```
   （**严禁使用 `splitlines()`**，避免 `\u2028` / `\u2029` 等 Unicode 行分隔符切碎首行），仅当某元素的 `first_line` 严格以 `<!-- claude-skill-recovery:v1 ` 开头、以 ` -->` 结尾时，提取其内部 JSON（同一附件若含多条合法 `v1` 头，按序取最后一条）；
4. 注释内 JSON 合法且全部必填字段与枚举值通过上述校验。

任何畸形、缺字段、相对路径、非法 `origin`、非首行或出现在用户/助手/工具输出中的伪造注释，一律安全忽略，绝不抛错或阻断执行。

---

## 7. 非协议提示词模板与三态行动规则

提示词追求中性、清晰、紧凑，不使用任何易触发安全误警的探针式标记。

### 7.1 候选行展示格式

每条候选均按 §2.3 统一优先级排序输出，并始终包含精确的磁盘绝对入口路径 `display_path`（即使原生重注入在上方出现，原生 `invoked_skills` 的 `path` 也是逻辑 ID，模型补读超 20K 尾部或救回缺失项时均需要精确磁盘路径；软链 Skill 亦保持 `SKILL.md` 入口以保障下轮 `Read` 闭环）：

- 常规未截断候选（L0）：
  ```text
  - `frontend-style` | origin: auto | manual-only: no | size: ~2.4 KiB / ~820 tokens | path: `/path/to/frontend-style/SKILL.md` | UI visual polish and component styling rules.
  ```
- 长期手动且超 20K 截断预警候选（L0）：
  ```text
  - `release-guard` | origin: manual | manual-only: yes | likely-truncated: yes (>20K chars) | size: ~26.8 KiB / ~9150 tokens | path: `/path/to/release-guard/SKILL.md` | Enforce release checklist and delegate code edits to subagents.
  ```
- L1 及以上降级时省略末尾的 `| <description>` 字段。

### 7.2 完整版提示词模板（L0 / L1）

```markdown
<!-- claude-skill-recovery:v1 {"offered":[{"name":"release-guard","path":"/path/to/release-guard/SKILL.md","origin":"manual"},{"name":"frontend-style","path":"/path/to/frontend-style/SKILL.md","origin":"auto"}]} -->
[Post-Compaction Skill Recovery]
Context compaction just completed. Claude Code natively re-injects up to 20,000 chars per skill (100,000 chars total, MRU), so earlier active skills, tails beyond 20,000 chars, `Read`-only skills, or skills from a cold `--resume` may be missing or truncated above, while already-finished skills may still appear natively.

Review the candidate skills below against the ongoing task in the compacted context (not only the latest user message) and apply these rules:

1. Still needed and fully visible above: follow the natively re-injected instructions directly—do NOT call `Read` again redundantly.
2. Still needed but missing or truncated above (including any skill showing the native truncation footnote `[... skill content truncated for compaction...]` or marked `likely-truncated: yes (>20K chars)`): BEFORE making edits, delegating, running unrelated task actions, or giving a final answer, call `Read` on the exact `path` listed below (parallel `Read` calls are fine). Note: `Read`'s `offset` is a **1-based line number**—do NOT pass the character threshold `20000` as `offset` (read from line 1 or use an appropriate line-number `offset`/`limit` for the missing tail).
   - For `manual-only: yes` (`disable-model-invocation: true`), do NOT call the `Skill` tool (it is blocked)—always use `Read` on `path`.
   - Do NOT re-run one-time setup actions or replay stale `ARGUMENTS` from earlier turns.
3. Finished or unrelated (including `origin: auto` skills that were only opened via `Read` to inspect or edit the file): explicitly ignore and drop them, even if Claude Code natively re-injected them above.
4. Decide solely from the compacted context, what is already visible above, and the metadata below—do NOT call `Read` on a `SKILL.md` just to peek or check whether you need it (reading it counts as keeping it).
5. Unless the conversation requires a strict machine-readable output format (e.g., raw JSON), add one concise line in the conversation's language stating which skills were kept/reloaded and which were ignored/dropped.

Candidate skills active before compaction:
- `release-guard` | origin: manual | manual-only: yes | likely-truncated: yes (>20K chars) | size: ~26.8 KiB / ~9150 tokens | path: `/path/to/release-guard/SKILL.md` | Enforce release checklist and delegate code edits to subagents.
- `frontend-style` | origin: auto | manual-only: no | size: ~2.4 KiB / ~820 tokens | path: `/path/to/frontend-style/SKILL.md` | UI visual polish and component styling rules.
```

### 7.3 紧凑版提示词模板（L2 / L3 预算降级）

当 L1 去除 `description` 后仍超过 `8,500` 字符预算时，切换为紧凑版指令（完整保留三态行动规则与防偷看/汇报要求）：

```markdown
<!-- claude-skill-recovery:v1 {"offered":[...]} -->
[Post-Compaction Skill Recovery]
Native re-injection caps skills at 20K chars each / 100K total (MRU) and omits cold-resume or Read-only skills. Judge each candidate against the ongoing task:
1. Needed & intact above: follow directly; do NOT re-Read.
2. Needed & missing/truncated (including native `[... skill content truncated for compaction...]` footnote): call `Read` on exact `path` BEFORE acting (`Read` `offset` is a 1-based line number, NOT 20000 chars; for `manual-only: yes`, NEVER call `Skill`, always use `Read`; do not replay one-time setup/old `ARGUMENTS`).
3. Finished/unrelated (or `origin: auto` only read for inspection/editing): ignore/drop even if re-injected above.
4. Do NOT `Read` just to peek. Report kept/reloaded vs ignored/dropped in one concise line in the conversation's language (unless strict machine-readable output is required).

Candidates:
- `release-guard` | origin: manual | manual-only: yes | likely-truncated: yes (>20K chars) | size: ~26.8 KiB / ~9150 tokens | path: `/path/to/release-guard/SKILL.md`
... (3 lower-priority candidate(s) omitted due to context budget)
```

---

## 8. 部署配置与用户可见反馈

### 8.1 安装与注册方式

面向通用 Claude Code 用户，将单文件脚本部署到 `~/.claude/hooks/claude-skill-recovery.py` 并赋予可执行权限（`chmod +x ~/.claude/hooks/claude-skill-recovery.py`），随后在 `~/.claude/settings.json` 的 `hooks.SessionStart` 数组中追加一条仅匹配 `compact` 的配置项（可与其他无 matcher 或不同 matcher 的 `SessionStart` 钩子共存，互不干扰）：

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "compact",
        "hooks": [
          {
            "type": "command",
            "command": "$HOME/.claude/hooks/claude-skill-recovery.py",
            "statusMessage": "claude-skill-recovery: let model recover skills after compaction"
          }
        ]
      }
    ]
  }
}
```

### 8.2 `statusMessage` 语义约定

`statusMessage` 统一写为：
`claude-skill-recovery: let model recover skills after compaction`

该措辞明确向用户传递两点事实：Hook 本身仅在压缩后触发，且职责是把恢复机会与信息交给模型自主决策，而非由脚本强行将所有旧 Skill 塞回上下文。

---

## 9. 能力边界与已淘汰方案

### 9.1 诚实边界（已确认范围外）

1. **无法关闭或拦截原生 `invoked_skills`，也无法回收其最多 100K 字符预算**：Claude Code `2.1.331` / `2.1.335` 不提供任何设置项、环境变量或 Hook 返回字段来禁用或过滤原生重注入。本钩子只能从行为层面让模型明确忽略已完成 Skill，无法在物理 token 层把已被原生塞入的条目从当次窗口移除。
2. **原生保留项被模型口头/静默放弃后的退场时机**：若某 Skill 在上轮压缩被原生保留而模型决定放弃它，过程中不会产生工具调用痕迹。出于「绝不误杀仍在生效的原生保留 Skill」这一首要安全不变量，状态机在下一轮会继续将其留在候选中，直至未来某轮它因 MRU 淘汰或冷 `--resume` 离开原生保留集合后，再由分支 A 自然退出。
3. **无法呈报当次压缩后的 `postTokens` 与精确原生保留清单**：`SessionStart(compact)` 触发早于本次压缩刷盘，脚本无法预知当次压缩后的实际 token 占用及新 `invoked_skills` 名单；因此刻意不拿压缩前旧 `usage` 冒充压后水位，而将「核对上方是否完整可见」交给第一帧模型完成。
4. **仅限磁盘现存 `SKILL.md` 与标准调用通道**：已删除/卸载的 `SKILL.md` 静默跳过，不做历史正文内联回放；通过 `Bash` / 自定义脚本间接读取 `SKILL.md` 而未走 `Read` 工具的读取不在本钩子捕获范围内。
5. **Subagent Transcript 未落盘或目录结构变更**：若某子代理压缩时专属日志尚未落盘或未来版本更改了子代理日志路径约定，脚本严格 fail-open 返回 `{}`，宁可跳过也不回退读取父会话日志，杜绝跨代理 Skill 污染。
6. **`/rewind` 后未发新消息即刻 `/compact` 的落盘边界**：如 §3.2 实测所示，`2.1.335` 执行 `/rewind` 本身写 0 字节，直到用户在回退点后发出新消息挂出新分支才在磁盘上形成新的 `tail_uuid`（此时本钩子可精确排除被撤销分支的 Skill，反超原生内存保留）。若用户在 `/rewind` 后尚未发任何新消息即立刻触发 `/compact`，磁盘上尚无分支切换记录，无法仅凭 transcript 感知该未落盘的回退。

### 9.2 已实测淘汰的备选方案

关于不挂载 `PreCompact`、`PreToolUse`、`PostCompact`、`UserPromptSubmit` 与 `SessionStart(resume)` 等单一 Hook 入口的实测依据详见 §2.2，此处不再重复；下表仅汇总架构级已淘汰的替代路线：

| 备选架构方案 | 淘汰原因与实测依据 |
| :--- | :--- |
| **`PreCompact` 纯 stdout 引导摘要** | 仅影响压缩摘要文本，无法保证精确 `SKILL.md` 绝对路径与三态重载规则不被摘要丢失，且手动 `/compact` 会将 stdout 明文刷屏打印到终端并写入 `<local-command-stdout>`。 |
| **双阶段 `PreCompact` + `SessionStart(compact)`** | 与单钩子 `SessionStart(compact)` 在本次 A/B 所测行为指标上全部一致，却额外引入了手动 `/compact` 终端刷屏噪声、`<local-command-stdout>` 污染与两处维护复杂度。 |
| **`PreCompact` 阻断自动压缩** | 会破坏正常的上下文窗口回收流程，导致会话触顶失败，属于反模式。 |
| **Hook 内直接回灌完整 `SKILL.md` 正文** | 单条 `additionalContext` 存在不可调高的 10,000 字符硬上限，多 Skill 全文极易触发运行时静默溢盘截断（仅留 2,000 字符预览），且剥夺模型自主裁决与抛弃已完成 Skill 的能力。 |

---

## 10. 测试矩阵规划

实现落地时配套两层验证：纯离线自动化单元测试（快速回归全部边界不变量）+ 双平台活体 E2E 矩阵（实机验证真实 Claude Code 运行时与模型行为）。

### 10.1 离线单元测试矩阵（纯合成 JSONL 夹具 + 临时磁盘目录）

| 类别 | 用例编号 | 测试场景与输入要点 | 预期断言 |
| :--- | :--- | :--- | :--- |
| **入口与编码安全** | U1 | 非 `SessionStart` 事件，或 `source` 为 `startup`/`resume`/`clear`/`fork` | 返回 `{}`，退出码 `0` |
| | U2 | 空 stdin、非法 JSON、缺失 `transcript_path` 或文件不存在 | Fail-Open 返回 `{}`，退出码 `0` |
| | U3 | `LC_ALL=C` / `PYTHONIOENCODING=ascii` 下含中文路径与非 UTF-8 脏字节 | 正常解码、输出合法 ASCII JSON（`ensure_ascii=True`），零崩溃 |
| | U4 | 历史无任何 Skill 或候选 `SKILL.md` 已从磁盘删除 | 静默返回 `{}`（不输出空 `offered`） |
| **Subagent 隔离** | U5 | stdin 含 `agent_id`，父 transcript 有多个 Skill，子代理 transcript 不存在 | **绝不读取父 transcript**，直接返回 `{}` |
| | U6 | stdin 含合法 `agent_id` 与 `session_id`，且 `<dir>/<session_id>/subagents/agent-<agent_id>.jsonl` 存在并含独立 Skill | 仅返回子代理自身 Skill，不含父会话 Skill |
| | U7 | `agent_id` 或 `session_id` 含 `../`、`/`、尾随 `\n` 或精确为 `"."`/`".."` | `re.fullmatch` 拦截并 fail-open 返回 `{}` |
| **树形主链回溯** | U8 | 跨多轮 `compact_boundary`（`parentUuid: null` + `logicalParentUuid` 串联） | 完整追溯至会话起点并按时间正序重放 |
| | U9 | `/rewind` 分支分叉（且已在新分支追加消息）：废弃侧支包含 Skill 调用与 `v1` 标记 | 仅沿活跃分支回溯，废弃侧支完全不生效 |
| | U10 | `last-prompt.leafUuid` 滞后于 mid-turn 新增节点（`tail_seq > lp_seq`），或 `last-prompt` 缺失 | 正确选定更靠后的 `tail_uuid`，不丢近期调用 |
| | U11 | 节点存在 `parentUuid` 环路，或文件末尾存在异步未刷完的半行损坏 JSON | 环路安全终止、损坏尾行静默跳过，其余记录正常解析 |
| **防伪与来源提取** | U12 | 普通用户消息/助手回复中粘贴 `<command-name>`、`Base directory for this skill:` 或 `<!-- claude-skill-recovery:v1 ... -->`；以及伴生消息中 `Base directory for this skill:` 不在首非空行 | 全部拒收，不产生任何伪候选或伪标记 |
| | U13 | 手动 `/skill`（含 `str` 与文本块列表、有/无前置 `<command-name>`）、成功 `Skill` 工具、成功 `Read(SKILL.md)`（含全量与正行数 `offset`/`limit` 分段） | 分别正确识别为 `manual`、`auto`、`auto`；`skill.md` / `README.md` / `references/a.md` 全部忽略 |
| | U14 | `Skill` 或 `Read` 失败（`is_error: true` 或 `success: false`） | 不记为已加载，按 `tool_use.input` + 记录级绝对 `cwd` 记入失败集合防误裁剪 |
| | U15 | 同一规范路径先 `manual` 后 `Read` 或成功 `Skill`；先 `auto` 后 `/skill`；不同路径同名 Skill；软链指向同一物理文件 | `manual` 均不降级且更新活跃度、`auto` 可升级；不同路径同名并存；软链按 `realpath` 合并 |
| | U16 | transcript 仅含原生 `invoked_skills`、原生 `attachment(type="file")` 或本钩子 `hook_additional_context` 而无前置真实调用 | 不作为新调用来源，返回 `{}` |
| **Frontmatter 与体积** | U17 | `disable-model-invocation: true` vs `false` / `"true"` / 嵌套子键 | 仅顶层真布尔 `true` 判为 `manual-only: yes` |
| | U18 | `description: \|` 块标量内含缩进 `---`，随后才声明 `disable-model-invocation: true` | 块标量内 `---` 不误截断，正确识别 `manual-only: yes` |
| | U19 | 超大畸形未闭合 frontmatter 文件（> 64 KiB） | 有界停止，不 OOM/超时，优雅回退默认值 |
| | U20 | `SKILL.md` 体积 `<= 20_000` 字节快速免读 vs UTF-16 长度 20,000 vs 20,001 字符（含中文与非 BMP emoji） | 前两者无截断标记，后者流式早停并标注 `likely-truncated: yes (>20K chars)` |
| **双分支多轮状态机** | U21 | **分支 A（上轮原生缺失）**：干净决策回合未重载 | 下轮压缩从候选裁剪移除 |
| | U22 | **分支 A**：干净决策回合通过全量、正行数分段或 `file_unchanged` `Read` 重载 `manual` 候选 | 下轮保留且维持 `origin: manual` 不降级 |
| | U23 | **分支 A**：决策回合 `Read`/`Skill` 报错，或决策回合被用户打断，或无有效助手响应 | 仅跳过负向裁剪（保持待决），同周期新加载与 `manual` 升级仍正常重放 |
| | U24 | **分支 B（上轮原生保留——完整或截尾）**：干净决策回合无任何 `Read`/`Skill` 调用 | **绝不裁剪**，继续保留且维持原 `origin` |
| | U25 | **跨轮演进**：C1 原生保留（分支 B 留存）→ C2 原生淘汰（落入分支 A）且未重载 → C3；以及被裁剪项后续重新 `/skill` | C3 干净退出；后续重新调用后正确重新入列 |
| **硬预算与协议兼容** | U26 | 候选数量与长度递增，依次触发 L0 → L1 → L2 → L3 → L4；含非 BMP emoji 与中文路径、含换行/控制字符的 `name`/`description` | L0–L3 全级别统一排序且净化控制字符；每级 `utf16_len <= 8_500`；非 BMP 与中文路径 JSON 往返无损；L3 `offered` 与正文 1:1 严格一致；L4 单条超限返回 `{}` |
| | U27 | 历史 `v1` 协议头携带未知顶层字段与未知元素扩展字段 | 解析器静默忽略未知字段，正常完成状态机结算 |
| **安全与边界专项（冷审补强）** | U28 | `agent_id` 为非字符串类型（整数/布尔/列表）或纯空白字符串（`"  "`） | 直接 fail-open 返回 `{}`，**绝不落入主会话** |
| | U29 | Subagent 软链越界：`<session_id>` 或 `subagents` 为逃逸软链，或 `agent-<agent_id>.jsonl` 软链指向父 transcript 或同目录兄弟 `agent-<other>.jsonl`；以及前向兼容直传合法 `<dir>/<session_id>/subagents/agent-<agent_id>.jsonl` | 各类软链越界与父/兄弟重定向全部拦截返回 `{}`；合规前向直传路径通过校验后直接读取、不重复拼接 |
| | U30 | 主会话含 `/btw`（`isSidechain: true`）侧链节点 vs 子代理日志自带 `isSidechain: true`（含混合不匹配 `agentId` 记录） | 主会话跳过 `isSidechain: true` 不劫持活跃叶；子代理保留自身 `isSidechain: true` 并跳过不匹配 `agentId` |
| | U31 | 跨分支较新 `last-prompt`（`lp_seq > tail_seq` 且 `last_prompt_leaf` 位于另一分叉分支）vs 同链滞后 `last-prompt`（`lp_seq > tail_seq` 且 `last_prompt_leaf` 为 `tail_uuid` 的同链祖先如 `tool_result`，其后代 `turnCompanion`/`attachment` 已落盘） | 跨分支场景切换至 `last_prompt_leaf` 排除旧分支；同链滞后场景保留 `tail_uuid`，绝不切掉后代 `turnCompanion` |
| | U32 | 手动 `/compact` 后先有用户发新问题、再由助手完成首轮决策回复、再遇下一条新用户消息（或周期末尾） | `seen_assistant` 状态机正确跨过首条触发用户消息，在干净收敛后正常执行分支 A 结算 |
| | U33 | 决策窗口未干净收敛细分：`isApiErrorMessage: true` 报错结尾、`thinking`-only 结尾、混合文本+`tool_use` 缺少对应 `tool_result` 中断、`interrupted: true` 标记 | 全部判中断待决跳过分支 A 负向裁剪，且本周期新加载事件与 `manual` 升级仍正常入账 |
| | U34 | 小型 `Read`-only `SKILL.md` 在上轮压缩后以带实际正文的 `attachment(type="file")` 留存 vs 无正文的 `compact_file_reference` | 前者进入 `native_kept_rps` 受分支 B 保护不被误裁；后者不进保护，干净未重载时由分支 A 正常退出 |
| | U35 | 原生 `invoked_skills` 中存在任意条目缺少首非空行锚点、无法解析出可信磁盘路径 | 标记不确定，保守跳过该周期分支 A 负向裁剪（不把未知当缺失） |
| | U36 | 多钩子共存：`hook_additional_context` 为 `list[str]`（第 0 项为其他 `SessionStart` 钩子输出，第 1 项为本钩子 `v1` 头），以及首行含 `\u2028`/`\u2029` | 逐元素用 `split("\n", 1)[0].rstrip("\r")` 精准识别第 1 项 `v1` 协议头，不受前序钩子与 Unicode 行分隔符干扰 |
| | U37 | 软链 `SKILL.md -> instructions.md`：主链加载该 `SKILL.md` 后压缩，下轮模型按输出路径 `Read` 重载 | 内部以 `realpath(instructions.md)` 去重，但 `offered[].path` 与正文保持 `.../SKILL.md` 入口，下轮 `Read` 闭环不断环 |
| | U38 | `Read` 精度与多块防串配：越过 EOF（`numLines == 0`）、`file_unchanged`（结合记录级 `cwd`）、单条 `user` 含多个 `tool_result` 防串配顶层 `toolUseResult`、失败相对路径缺记录级 `cwd` 或失败 `Skill` 无法唯一归属 | 0 行不算重载；`file_unchanged` 算重载；多块绝不串配；无法唯一归属的失败调用保守保护而不猜 Hook `os.getcwd()` |
| | U39 | Frontmatter 边角：`disable-model-invocation: true # comment`、无 `|`/`>` 缩进多行普通标量 `description`、带前导空白 `  ---` | 剥离未引号行尾注释后判 `manual-only: yes`；多行普通标量正确折叠；缩进 `---` 不闭合 frontmatter |
| | U40 | 历史 `v1` 协议头 `M.offered` 包含从未在活跃主链加载过的磁盘存在路径 | `M.offered` 不凭空造项，该路径不会无中生有进入 `active` |
| **2.1.335 实测回归（S1/S2/Worker）** | U52 | Subagent `Read(SKILL.md)` 缺失顶层 `toolUseResult`（省略或 `None`，单块与多块、绝对与相对路径+记录级 `cwd`），对照空内容/EOF/`is_error: true` 与保留 `origin: manual` | 有效非空正文正常入账且不降级 `manual`、不泄漏父会话 Skill；空/`0 lines`/EOF/`is_error` 严格拒收（`is_error` 在分支 A 保守保护） |
| | U53 | `Skill` 刚完成后 mid-turn 压缩的 `last-prompt.leafUuid` 滞后于同链 `turnCompanion`/`attachment`（含跨 `compact_boundary` 祖先），对照跨分支 `lp_seq > tail_seq` 切换 | 同链滞后始终保留 `tail_uuid` 不漏掉刚加载 Skill；跨分支较新 `last-prompt` 正确切换分支 |
| | U54 | 非交互 Worker（`entrypoint: "sdk-cli"`, `turnOrigin: "sdk"`, `rowSource: "local"`）多轮 `--resume` 压缩演进 + 插件缓存与软链目录混合 Skill 来源去重 | 准确识别 `manual` 并完成多轮分支 A 结算；同一物理文件去重不降级、不同物理同名共存 |

### 10.2 双机活体 E2E 验证矩阵（macOS arm64 + Linux / WSL2）

| 用例 | 核心目标 | 验证步骤与通过标准 |
| :--- | :--- | :--- |
| **E1** | 100K MRU 淘汰救回（`manual-only`） | 会话先手动调用 `/<manual-only-skill>`，再连续加载多个大体积 Skill 挤爆 100K 原生预算后执行 `/compact`；确认原生 `invoked_skills` 已淘汰该项，但模型在压缩后第一帧依据本钩子提示主动 `Read` 救回（未误调 `Skill` 工具）并继续遵守其约束，且回复附一行汇报。 |
| **E2** | 冷 `--resume` 首次压缩失忆救回 | 调用 Skill 后不压缩直接退出，再 `--resume` 并执行 `/compact`；确认原生 `invoked_skills` 为空时，本钩子准确呈报全部前置候选且模型成功救回仍在生效的 Skill。 |
| **E3** | 超 20,000 字符截尾补读与行号参数 | 在 >20K 字符测试 Skill 尾部放置明确行为约束，压缩后确认候选标注 `likely-truncated: yes (>20K chars)`，模型通过 `Read` 使用正确的 1-based 行号 `offset`（而非误传 `20000`）或全量读取补齐尾部并执行尾部规则。 |
| **E4** | Mid-Turn 自动压缩零盲步即时生效 | 在单轮多步工具执行中途触发自动压缩；确认 `SessionStart(compact)` 同步触发且模型在压缩后紧接着的下一推理步（无需用户干预、无需 `PreToolUse`）即先执行 `Read` 救回再继续原任务。 |
| **E5** | 反向噪声主动忽略 | 完成一个一次性 Skill 任务并切入无关新任务后执行 `/compact`（该一次性 Skill 排在原生 MRU 顶部）；确认模型遵照规则 3 明确忽略该一次性 Skill 及其历史 `ARGUMENTS`，并在一行汇报中说明已忽略。 |
| **E6** | 多轮连续压缩状态机演进（含手动 `/compact` 决策窗口与小型 `attachment(type="file")`） | 连续执行 2–3 次压缩，组合验证：① 原生保留的活跃 Skill（含经 `attachment(type="file")` 完整留存的小型 `Read`-only `SKILL.md`）跨两轮不被误裁剪；② C1 通过 `Read` 救回的 `manual-only` Skill 在 C2 原生再次缺失时仍保持 `origin: manual` 并再次被救回；③ 手动 `/compact` 后用户发新问题触发决策回合，被放弃的缺失 Skill 在 C2 从候选清单彻底消失。 |
| **E7** | 压后即退再 `--resume` 持久性 | 执行 `/compact` 后立即退出会话，再 `--resume` 发起新提问；确认随压缩批次刷盘的 `hook_additional_context` 仍对模型可见且不发生重复注入。 |
| **E8** | Subagent 严格隔离 | 父会话加载父级专属 Skill 后派发 subagent 并令 subagent 触发压缩；确认父会话 Skill 绝不泄漏至 subagent（日志隔离或 fail-open `{}`）。 |
| **E9** | Linux / WSL2 大小写与非 UTF-8 Locale | 在 Linux / WSL2 区分大小写文件系统与 `LC_ALL=C` + 中文目录路径下运行实测：确认仅匹配精确 `SKILL.md`（不误收 `skill.md`），stdin/stdout 编码全程无异常。 |
| **E10** | `/rewind` 与 `/btw` 侧链隔离 | 在会话中加载临时 Skill 后执行 `/rewind` 退回其之前节点再 `/compact`，并在主会话穿插 `/btw` 侧链提问后 `/compact`；确认被回退分支与 `/btw` 侧链均不污染活跃候选清单。 |
| **E11** | 多 `SessionStart` 钩子共存与软链 `SKILL.md` 闭环 | 同仓配置另一个先执行的 `SessionStart` 钩子，并加载指向异名目标文件的软链 `SKILL.md`；确认跨两轮压缩 `v1` 协议头准确识别、软链 Skill 持续输出 `.../SKILL.md` 路径且模型 `Read` 重载后正常闭环。 |
