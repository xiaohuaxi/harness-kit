# claude-run 架构设计与实现规范

> 本文面向维护 `claude-run` 的开发者与 Agent，完整定义 CLI 契约、Agent 环境加载保障、三档权限与沙箱边界、双向 `stream-json` 状态机、后台排空、零竞态实时纠偏（`--steer`）、并发锁、Profile/OAuth 隔离、防递归信号回收及高覆盖率三层测试蓝图。日常调用只读 [`SKILL.md`](SKILL.md)，勿加载本文。

---

## 1. 总体架构与核心约束

### 1.1 为什么采用单进程前台阻塞 + 双向 `stream-json`

1. **直接驱动双向 `stream-json`**：固定以 `claude -p --input-format stream-json --output-format stream-json --verbose --replay-user-messages --permission-prompts none` 拉起子进程。相比单向 `-p` 文本模式，双向 `stream-json` 原生提供 `initialize` 能力握手、结构化 `result` 帧、后台任务快照、`--replay-user-messages` 消息回执、以及运行中 soft steer 与 `control_request(interrupt)` 硬打断能力。
2. **单进程前台阻塞，无常驻 Daemon**：与 `codex-run`、`agy-run` 保持一致，一次 `claude_run.py` 调用对应一个前台阻塞进程组，直至当前任务（含后台 Bash / 后台子代理自动唤醒的收尾轮）完整收敛后退出，零轮询、无孤儿守护进程。
3. **不传 `--bare`、不传 `--restricted`**：
   - `--bare` 会跳过 OAuth/Keychain 认证、用户/项目 `CLAUDE.md`、skills 与 hooks，直接破坏订阅登录与 Agent 运行环境；
   - `--restricted` 会移除 `Bash` 并忽略 user/project/local settings，导致默认 `read-only` 档丧失 `git status` / `git diff` / `rg` 等只读探查能力且丢失项目配置。

### 1.2 技术基线与开源红线

- **零第三方依赖与严格 Python 3.9+ 兼容**：纯 Python 3.9+ 标准库实现（内部静态门禁沿用更保守的 `ast.parse(..., feature_version=(3, 8))` 语法下限）。除通过 `ast.parse(..., feature_version=(3, 8))` 外，源码还必须通过静态检查，**禁止**未延迟求值的 PEP 585 内置泛型下标（如用内置容器类型直接下标注解）、PEP 604 联合类型（`X | Y`）及 Python 3.9+ 新增标准库 API（`Path.is_relative_to`、`str.removeprefix`/`removesuffix`、字典并集运算符等），统一使用 `typing` 模块（如 `Set[Tuple[str, str]]`、`Optional[str]`）与 3.8 兼容标准库；在具备真实 Python 3.8 环境时需通过导入、`--help` 与 Fake 往返冒烟。
- **全链路 UTF-8 编码边界（`LC_ALL=C PYTHONUTF8=0` 兼容）**：显式规定 `--prompt-file`、`-o`、状态/元数据 JSON、Unix Socket 消息、以及 `sys.stdin`/`sys.stdout`/`sys.stderr` 与子进程管道全部按显式 UTF-8 处理（CLI I/O 使用二进制 `.buffer` 或显式 UTF-8 编解码）；在 Linux `LC_ALL=C` 场景下正确处理 `argv` 与文件系统路径的 `surrogateescape` 字节往返（如 `os.fsencode()` 计算真实字节长度与打开原始路径）。
- **跨平台版本兼容**：覆盖 macOS（实测基线 Claude Code `2.1.335`，Seatbelt 沙箱）与 Linux / WSL2（实测基线 `2.1.330`，Bubblewrap + `socat` 沙箱），显式兼容两版协议差异：
  - `2.1.335` 在 `initialize` 响应中提供 `sandbox_enabled`（`bool`）、`current_permission_mode`（`str`）、`fast_mode_state`（`str`）、`account`（`tokenSource` / `apiProvider`）与 `capabilities.mcp_call_soft_error_result_v1`，在流帧中提供 `written_at` 与 `system/thinking_tokens`，`modelUsage.*.canonicalModel` 可能剥离 `[1m]` 后缀；
  - `2.1.330` 缺失 `initialize.sandbox_enabled` 与 `written_at`，解析层不得强依赖可选字段，也不能因缺失 `sandbox_enabled` 而误判 `2.1.330` 不支持沙箱。
- **公开仓纯净性**：源码、测试与文档严禁硬编码任何本机绝对路径、用户名、私有配置路径或特定外部模型厂商名称，默认可直接同步至公开仓。
- **严禁开启 Fast 模式**：即便 `initialize.models` 返回 `supportsFastMode: true`，runner 在任何参数、配置、环境变量与 `initialize` 检查中均**绝不开启** Fast 模式。

### 1.3 推荐目录布局

```text
skills/claude-run/
├── SKILL.md                  # 面向调用 Agent 的精简触发与使用说明
├── DESIGN.md                 # 本文（面向维护者与实现者的架构规范）
├── README.md                 # 英文公开文档
├── README.zh-CN.md           # 简体中文公开文档
├── agents/openai.yaml        # 跨平台隐式触发元数据
├── scripts/
│   ├── claude_run.py         # CLI 入口、参数解析与编排
│   └── claude_core.py        # 协议状态机、StdinWriter、SteerServer、锁、快照、Profile 与进程组回收
└── tests/
    ├── fake_claude.py        # 高保真双版本 Fake Claude 子进程（支持屏障与故障注入）
    ├── test_claude_run.py    # Layer 1 单元测试 + Layer 2 协议集成测试
    └── live_claude_check.py  # Layer 3 双机隔离 E2E（CLAUDE_LIVE=1 启用）
```

---

## 2. Agent 环境与规范加载保障

`claude-run` 的核心目标之一是在无头受控执行中**保留完整的 Agent 项目环境**（规范、Skills、Hooks 与会话持久化），不把 Claude 阉割成无上下文的裸模型调用。

### 2.1 隔离实证结论（Claude Code `2.1.335`）

在完全隔离的 `$CLAUDE_CONFIG_DIR` 与两级临时工作区（`parent/child` 与仅含 `AGENTS.md` 的独立目录）下，以双向 `stream-json` + `--permission-mode dontAsk` 实测（模型禁调任何工具，直接回显已加载上下文标记），得到以下 4 条确凿结论：

| 验证项 | 实测结果 | 精确细节与工程含义 |
| --- | --- | --- |
| 1. 全局规范 `$CLAUDE_CONFIG_DIR/CLAUDE.md` | **自动加载** | 无需额外参数，首轮上下文即包含全局规范。 |
| 2. 工作区层级规范（父目录 `CLAUDE.md`、当前 `-C` 目录 `CLAUDE.md` 与 `AGENTS.md`） | **父目录与当前目录 `CLAUDE.md` 自动加载；纯 `AGENTS.md` 目录亦自动加载；同目录并存时仅加载 `CLAUDE.md`** | ① 在 `parent/child` 同时存在 `parent/CLAUDE.md`、`child/CLAUDE.md`、`child/AGENTS.md` 时，模型看到了父、子两份 `CLAUDE.md`，**未**加载同目录的 `child/AGENTS.md`；<br>② 在**仅有 `AGENTS.md`、无 `CLAUDE.md`** 的目录中，`claude -p` (`2.1.335`) **自动加载了 `AGENTS.md`**。<br>注：`2.1.330` 对纯 `AGENTS.md` 回退加载的差异纳入 Layer 3 E01 分别断言。 |
| 3. Skills 自动发现 | **用户级与项目级均自动加载** | `$CLAUDE_CONFIG_DIR/skills/<name>/SKILL.md` 与 `<cwd>/.claude/skills/<name>/SKILL.md` 同时出现在 `system/init.skills` 与 `system/init.slash_commands` 中。 |
| 4. 全局 Hook（`$CLAUDE_CONFIG_DIR/settings.json` 的 `SessionStart`） | **正常触发** | 事件流依次发出 `system/hook_started` 与 `system/hook_response`（`exit_code: 0, outcome: "success"`），Hook 命令实际执行且 `hookSpecificOutput.additionalContext` 成功注入模型上下文。 |

### 2.2 保障规范与配置不失真的实现原则

1. **禁止上移 `-C` 目录**：`-C/--cwd` 必须锚定在目标项目/仓库根目录，不得为扩大访问面把 `-C` 上移至父目录（否则会丢失项目级 `CLAUDE.md`/`AGENTS.md`、`.claude/skills/` 并污染会话目录归属）；额外路径统一走 `--add-dir`。
2. **`--settings` 深度合并语义**：经双端实测，CLI `--settings` 与用户/项目 `settings.json` 按**深度合并**处理——对象标量键以 `--settings` 优先，数组类字段（`permissions.allow`、`permissions.deny`、`hooks.*`）按**并集追加共存**。因此 runner 仅通过 `--settings` 注入最小必要配置（如 `sandbox` 块），保持原生 `--setting-sources` 范围，不清空用户既有的 `permissions.deny` 或生命周期 Hooks。
3. **保留 `--system-prompt-snapshot` 原生默认**：Claude Code 默认在首轮录制 system prompt 快照并于 `--resume` 复用直至 compact。因此 `claude-run` 不依赖 `--append-system-prompt` 传递会跨轮变化的动态权限策略——所有权限与沙箱策略由每次启动的 CLI 标志与 `--settings` 强制实施，任务指令变更一律经 `user` 消息下发。

---

## 3. 三档权限与沙箱架构

对外暴露与 `codex-run` / `agy-run` 完全一致的三档枚举：`read-only`（默认）、`workspace-write`（`--write`）、`danger-full-access`（`--yolo`）。

### 3.1 三档映射总表

| 档位 | CLI 权限与工具参数 | `--settings` 注入 | 纵深护栏与失败策略 |
| --- | --- | --- | --- |
| **`read-only`**（默认） | `--permission-mode dontAsk --permission-prompts none --disallowedTools Edit,Write,NotebookEdit,EnterWorktree,ExitWorktree,CronCreate,CronDelete,ScheduleWakeup` | *(无)* | ① 环境变量注入 `GIT_OPTIONAL_LOCKS=0`、`PYTHONDONTWRITEBYTECODE=1`；<br>② **拿锁前**完成无写入路径隔离预检（禁止 `.sid`、`-o`、状态目录落在受保护工作区内）；<br>③ 跑前/跑后按独立根分表执行零改动快照核查（覆盖 `-C` 与全部 `--add-dir`）。 |
| **`workspace-write`**（`--write`） | `--permission-mode acceptEdits --permission-prompts none` | `{"sandbox":{"enabled":true,"autoAllowBashIfSandboxed":true,"allowUnsandboxedCommands":false,"failIfUnavailable":true}}` | ① **严禁添加 `permissions.allow: ["Bash"]`**；<br>② 握手校验 `current_permission_mode == "acceptEdits"`，在 `2.1.335` 等返回 `sandbox_enabled` 的版本上若显式为 `False` 拒绝发送首条任务；<br>③ OS 沙箱依赖缺失时**坚决 fail-closed**（退出码 `1`，保留 `sandbox_required_unavailable` 诊断与安装提示）；<br>④ `--add-dir` 自动纳入 OS 可写白名单；默认阻断出站网络。 |
| **`danger-full-access`**（`--yolo`） | `--permission-mode bypassPermissions --permission-prompts none` | `{"sandbox":{"enabled":false}}` | ① 显式关闭沙箱，防止用户全局 `settings.json` 静默反噬（并校验 `current_permission_mode == "bypassPermissions"`）；<br>② 保留非交互 `--permission-prompts none`、三家防递归、同会话锁、超时杀组与凭据隔离。 |

### 3.2 `read-only`（默认档）细节与边界声明

1. **实际能力与工具摘除**：允许在 `cwd + --add-dir` 内使用 `Read` 及 Claude 内置只读 `Bash` 白名单（`git status`、`git diff`、`ls`、`find`、`grep` 等），同时从工具 schema 中彻底移除文件编辑与工作区/持久化调度工具 `Edit,Write,NotebookEdit,EnterWorktree,ExitWorktree,CronCreate,CronDelete,ScheduleWakeup`；写命令（`touch`、重定向 `>`、`python3`、`pytest` 等）与越界 `Read` 由 `dontAsk` 自动拒绝（`WebSearch`/`WebFetch` 在 `dontAsk` 下默认亦被权限层拒绝）。
2. **前置无写入路径隔离预检（早于创建 `state_dir` 或 `.lock`）**：
   - 在创建状态目录和打开 `active/<uuid>.lock` 之前，先基于已知受保护根（`-C` 与所有 `--add-dir`；`--resume` 先只读预读 `sessions/<uuid>.json` 合并历史 `cwd`/`add_dirs`，持锁后再重读复核防 TOCTOU）核验 `--session-id-file`、`-o/--output` 以及 runner 状态目录的实际落盘路径（含父目录软链、原子替换临时文件所在目录、既有文件的尾部软链目标及大小写不敏感卷上的规范目录身份）。
   - 若任一路径落入或指向受保护工作区，立即拒绝并返回退出码 `1`，**确保被拒时工作区内连 `.lock` 都不会创建**。若冲突来自默认状态目录（如 `-C "$HOME"` 导致 `$HOME/.local/state/claude-run` 位于受保护工作区内），报错中明确提示通过设置 `CLAUDE_RUN_STATE_DIR=/tmp/...` 指定外部状态目录。
3. **受保护工作区零改动快照核查**：
   - **独立根分表防碰撞**：对 `-C` 及所有 `--add-dir` 取 `os.path.realpath()` 后合并去重（若某目录是另一受保护根目录的子目录，合并到父根不重复扫描）。快照采用**按独立受保护根分表的嵌套字典** `{root_realpath: {relpath: entry}}`，杜绝两个不相交根目录均含同名相对路径（如 `src/a.py`）时发生键覆盖。
   - **安全遍历与精确条目结构**：使用 `os.scandir` 递归遍历并经 `entry.stat(follow_symlinks=False)`（`lstat`）采样，**不跟随符号链接进入外部目录**；悬空符号链接仅记录其 `os.readlink()` 目标字符串不报错：
     - 普通文件：`("file", st_mode, st_size, st_mtime_ns, st_ino)`（捕获 `chmod` 权限位变更、替换 inode、大小与修改时间变化）；
     - 目录：`("dir", st_mode)`（**刻意不比对目录 `st_mtime_ns`**，消除子项临时创建后删除或工具访问引发的目录 mtime 抖动误报；目录本身的增删、权限变更与子项变化由对应条目完整覆盖）；
     - 符号链接：`("symlink", link_target)`；
     - 其他特殊条目：`("other", st_mode, st_ino)`。
   - **跨根合计上限与不完整扫描硬失败**：总条目上限 `MAX_SNAPSHOT_ENTRIES = 300_000` 按**所有受保护根合计**计算。跑前或跑后任一次扫描若超过总上限、遇到不可读目录（`PermissionError`）或因其他 I/O 错误无法完整遍历，一律直接报错失败（退出码 `1`），绝不跳过子树继续宣称只读通过。不整段忽略 `.git`，仅依赖 `GIT_OPTIONAL_LOCKS=0` 避免只读 `git` 产生索引锁文件。
   - **跑后比对与取消约束**：在进程组完全回收后、释放 `flock` 之前重拍快照（与任务共用统一单调 `deadline` 及用户态信号取消检查，避免长扫描丢取消或超时卡死）。只要检测到任意根内存在新增、删除或任一条目元组变更，判定失败（退出码 `1`，`reason: "readonly_workspace_mutated"`），不写 `stdout` 正常结果、不覆写 `-o`、且对 `--resume` 不提交 `sessions/<uuid>.json`。
4. **如实声明边界**：`read-only` **并非内核级只读沙箱**，而是依靠 `dontAsk` + 摘除写与调度工具 + 跑后零改动快照兜底。快照契约保证检测**跑前与跑后之间可观察的磁盘差异**：一方面，若宿主 `settings.json` 的 `permissions.allow` 放宽过写权限，快照能在事后可靠抓出违规并判败，但无法在内核层事前阻断写入副作用；另一方面，并发外部进程造成的修改无法归责于 Claude，运行期间瞬时写入后又精确还原所有元数据的副作用亦无法仅凭前后两张快照证明。需要跑 `pytest` / 构建命令时应显式使用 `--write`。
5. **明确排除的危险模式**：
   - 严禁使用 `--permission-mode plan`（双端实测运行时放行了 `Bash("touch ...")` 真实写盘且允许写入 `$CLAUDE_CONFIG_DIR/plans/`）；
   - 严禁使用 `--permission-mode auto`（在无服务端分类器的外置模型下会静默回退为计费本地分类器，且实测放行工作区外写入与出站请求）。

### 3.3 `workspace-write`（`--write`）细节与平台差异

1. **OS 沙箱机制**：
   - **macOS（Seatbelt）**：无需额外依赖；内核硬阻断工作区与 `--add-dir` 之外的所有写入（包括外部 `/tmp`、`/var/tmp`、`$HOME`），自动将沙箱内 `TMPDIR` 重定向至 `/tmp/claude-<uid>`（已实测 `tempfile.mkdtemp()` 可正常执行），默认阻断出站网络（`403 user denied`）。
   - **Linux / WSL2（Bubblewrap + `socat`）**：依赖系统安装 `bubblewrap`（`bwrap`）与 `socat`。
2. **严禁 Fail-Open 与强制 Fail-Closed**：
   - 若缺失 `socat`/`bwrap` 且未开启 `failIfUnavailable: true`，CLI 会静默退化为无沙箱执行——若同时配置了 `permissions.allow: ["Bash"]` 将导致越界写盘的严重 fail-open 漏洞。
   - 因此本档**严禁**配置 `permissions.allow: ["Bash"]`，并强制配置 `autoAllowBashIfSandboxed: true`、`allowUnsandboxedCommands: false`、`failIfUnavailable: true`。
   - **握手截止点核验**：在 `2.1.335` 等提供 `initialize.sandbox_enabled` 布尔字段的版本上，若显式返回 `sandbox_enabled is False`，runner 必须在**发送首条 `user` 之前**立即以 `sandbox_required_unavailable`（exit `1`）拒绝启动；在缺失该字段的 `2.1.330` 上，依赖 `failIfUnavailable: true` 保证依赖缺失时提前硬失败。
   - 当启动返回 `startup_failure_reason: "sandbox_required_unavailable"`（或等效 stderr 错误）时，runner 必须以退出码 `1` 硬失败，在 `CLAUDE_RUN_META.reason` 保留 `"sandbox_required_unavailable"`，向 stderr 输出明确安装指引（如安装 `bubblewrap` 与 `socat`，或在已授权无沙箱执行时显式改用 `--yolo`），且**绝不**发布 `.sid` 或残留锁/socket。
3. **沙箱作用域与配置深度合并信任边界**：OS 沙箱主要约束 `Bash` 及其子进程；内置文件读写工具受 `acceptEdits` 权限层约束（允许 `cwd + --add-dir`，拒绝越界）；用户配置的 Hooks、MCP 进程与 CLI 主进程发起的内置 `WebFetch` 运行在 Bash 沙箱之外。由于 `--settings` 与用户/项目 `settings.json` 按深度合并生效，若目标仓库 `.claude/settings.json` 或受管配置（managed settings）预置了 `sandbox.excludedCommands`、`sandbox.filesystem.allowWrite`、`sandbox.network.allowedDomains` 或自定义 Hooks，可能放宽默认隔离。因此 `claude-run` 默认假定目标工作区的 `.claude/` 配置处于用户信任域内；对不可信代码库审计前应先人工检查其 `.claude/` 目录。macOS 与 WSL2 对 `localhost` 网络隔离策略存在平台差异，首版不自动放开宿主机网络。

### 3.4 `danger-full-access`（`--yolo`）

传递 `--permission-mode bypassPermissions --permission-prompts none`（双端实测无需附带 `--allow-dangerously-skip-permissions`），并显式注入 `--settings '{"sandbox":{"enabled":false}}'` 防止用户全局配置反噬开启沙箱，同时在 `initialize` 校验 `current_permission_mode == "bypassPermissions"`（若被受管配置强压覆盖则拒绝启动）。仍完整保留三家防递归检查、同会话 `flock`、超时进程组回收、OAuth/Profile 凭据隔离及输出脱敏。

---

## 4. CLI 参数、输出与退出码契约

### 4.1 命令行参数矩阵

| 参数 | 类型 / 默认值 | 契约与校验规则 |
| --- | --- | --- |
| `task` | 可选位置参数 | 任务提示词；与 `--prompt-file` 互斥（同传返回 exit `2`）。 |
| `--prompt-file` | 文件路径（无 `-f` 短参） | 以显式 UTF-8 从文件读取任务提示词；与 `task` 均缺省时若 `stdin.isatty()` 立即报 exit `1`，否则以显式 UTF-8 读完整 `stdin`。空/纯空白提示词报 exit `1`。 |
| `-m, --model` | 字符串 / `None`（区分未传） | 透传原生别名（`default`/`opus`/`sonnet`/`haiku`/`fable`）或完整模型 slug（保留 `[1m]` 等后缀）。优先级：显式 `-m` > `--resume` 保存值 > profile `default_model` > profile `models` 中 `default: true` 项 > 省略 `--model`。 |
| `-e, --effort` | 枚举 `("low", "medium", "high", "xhigh", "max")` / `None`（区分未传） | 严格限定于该 5 值枚举（非法值报 exit `2`）；内部区分“未显式传参（`None`）”与计算后默认值。优先级：显式 `-e` > `--resume` 保存值 > profile `default_effort` > `"medium"`。确定后**必须显式传 `--effort <val>`** 覆盖本机 `settings.json` 的 `modelSettings.*.effortLevel`。 |
| `-C, --cwd` | 目录路径 / `None`（新会话默认 `os.getcwd()`） | 校验存在且为目录，按 `os.path.realpath` 规范化；`--resume` 省略时继承保存值。 |
| `--add-dir` | 可重复字符串 / `[]` | `action="append"`，每项校验存在且为目录并按 `realpath` 规范化去重排序。 |
| `-s, --sandbox` / `--write` / `--yolo` | 三档枚举 / `None`（新会话默认 `read-only`） | 三种写法任选 ≥2 个即互斥报错（exit `2`）；`--resume` 省略时继承保存值。 |
| `--max-sandbox` | 三档枚举 / `None` | 对最终生效的沙箱档位施加硬上限：显式沙箱超限在 CLI 参数阶段报 exit `2`，`--resume` 继承沙箱超限在持会话锁解析后报 `sandbox_exceeds_limit`、exit `1`；低于 `danger-full-access` 时沙箱不可用报错不再推荐 `--yolo`。与 `--list-models`/`--steer`/`--cancel` 互斥。 |
| `--allow-domain` | 可重复主机模式 / `[]` | 仅限 `--write`（含续跑已保存为 `workspace-write` 的会话）按次在 Bash 沙箱内附加放行指定域名（支持精确域名、`*.example.com` 多段子域通配、`localhost`、IPv4 与方括号 IPv6 及可选 `:port`；拒绝裸 `*` 与 `*.com`）。仅对当次运行生效，不持久化继承至 `--resume`；与只读、`--yolo`、`--list-models`/`--steer`/`--cancel` 互斥。 |
| `--resume` / `--steer` / `--cancel` | UUID 或 `.sid` 文件路径 | 三者互斥（exit `2`）；按 `uuid.UUID()` 解析并统一规范化为 `str(uuid.UUID(val))`（小写标准格式），失败且为已存在文件时以 UTF-8 读取去首尾空白再按 `uuid.UUID()` 校验规范化；对 `--steer`/`--cancel` 传入尚不存在的文件路径时，先在 `min(3s, 剩余超时)` 内短等 `.sid` 落盘再判无活跃运行。 |
| `--session-id-file` | 文件路径 | 隐藏兼容别名（`argparse.SUPPRESS`）：`--thread-id-file`、`--conversation-file`。新会话确认就绪后原子写 `<uuid>\n`（`0600`）。三档均禁止与 `-o` 重合或指向状态目录内部。 |
| `-o, --output` | 文件路径 | 仅在最终完整收敛且跑后校验全通过后原子写最终回复（UTF-8、末尾保证 `\n`、`0600`）；失败绝不覆写既有文件。三档均禁止与 `--session-id-file` 重合或指向状态目录内部。 |
| `--timeout` | `float` / 默认 `3600.0`（`--list-models` 默认 `45.0`，`--steer`/`--cancel` 默认 `15.0`） | 必须为有限正数（`math.isfinite(x) and x > 0`），否则 exit `2`；涵盖启动、握手、执行、后台收尾与跑后快照全程。 |
| `--list-models` | flag | 独立只读模式（仅允许配合 `--profile` 与 `--timeout`），不读 stdin、豁免三家防递归标记、不碰状态目录。 |
| `--profile` | `^[A-Za-z0-9_-]+\Z` | 指定用户级外置 profile 名称。 |
| **`--interrupt`** *(Claude 专属)* | flag | 仅允许与 `--steer` 联用（单独传或配 `--resume` 等均报 exit `2`），触发 `control_request(interrupt)` 硬打断并原地转向。**`SKILL.md` 与 `--help` 必须强提示：默认一律使用普通 `--steer`，仅在长耗时工具卡死或明显跑偏确需立刻中止时才使用 `--interrupt`。** |
| **`--max-turns`** *(Claude 专属)* | 正整数 (`>= 1`) | 对应双端实测生效的 Claude `--max-turns`（非正整数报 exit `2`）；超限时保留结构化 `error_max_turns` 并返 exit `1`。 |

**首版明确不收录的参数**：`--fork`（涉及父子锁/元数据分支）、`--max-budget-usd`（订阅与外置模型费用失真）、`--append-system-prompt`（跨 `--resume` 存在快照语义）、`--bare`、`--no-session-persistence`。

**参数互斥规则（统一返回 exit `2`，先于防递归检查之外的运行步骤执行；注意合法独立 `--list-models` 豁免防递归，但带非法互斥参数的 `--list-models` 仍报 exit `2`）**：
- `task` 与 `--prompt-file` 同传；
- `--resume`、`--steer`、`--cancel` 任选 ≥2 个；
- `-s/--sandbox`、`--write`、`--yolo` 任选 ≥2 个；
- `--interrupt` 未与 `--steer` 联用；
- `--steer` 或 `--cancel` 与会话运行配置覆盖参数（`-m`、`-e`、`-C`、`--add-dir`、`-s`/`--write`/`--yolo`、`--max-sandbox`、`--allow-domain`、`--profile`、`--max-turns`、`--session-id-file`、`-o`）联用；`--cancel` 亦禁止与 `task` 或 `--prompt-file` 联用；
- `--list-models` 与 `task`、`--prompt-file`、`-m`/`--model`、`-e`/`--effort`、`--resume`、`--steer`、`--cancel`、`--interrupt`、`--max-turns`、`-s`/`--write`/`--yolo`、`--max-sandbox`、`--allow-domain`、`-C`、`--add-dir`、`-o`、`--session-id-file` 联用（仅允许搭配 `--profile` 与 `--timeout`）；
- 显式沙箱高于 `--max-sandbox`，或 `--allow-domain` 与只读（含新建时未传 `--write`）、`--yolo` 联用，或 `--allow-domain` 格式非法（含非 UTF-8 字节）；
- `--timeout <= 0` 或非有限数、`--max-turns <= 0`、非法 `-e/--effort` 枚举值。

### 4.2 `--list-models` 实现路径

- **带 `--profile` 且配置了静态 `models` 列表**：纯离线解析并格式化输出 `<slug>\tefforts: ...[\t[default]]`（同时收集 profile 字面量与当前环境中已设置的 `${VAR}` 敏感值用于输出脱敏，不强制要求未设凭据存在、不启动 CLI）；若 `models` 字段损坏或为空，立即报错返回 exit `1`，**绝不回退默认 Claude 列表**。
- **无 `--profile` 或 profile 未配置静态 `models`**：按相同路由与隔离环境启动轻量 `claude -p --input-format stream-json --output-format stream-json --verbose --permission-prompts none`，发送 `control_request(initialize)`，匹配 `request_id` 提取 `models` 数组（仅输出别名/解析模型与 `supportedEffortLevels`，省略 `account` 等敏感或无关字段），关闭 stdin 并收割进程组，**确认 `(leader_reaped, group_clear)` 均为真后才发布列表**（任一为假且无更高优先级超时/取消错误时取消输出并返回 `process_group_cleanup_failed`、exit `1`）。超时采用 `--timeout` 传入值（未传默认 `45.0s`），超时返回 exit `124`；不消费模型推理轮次。

### 4.3 退出码表

| 退出码 | 语义 |
| :---: | --- |
| `0` | 任务完整收敛且跑后核查通过；或 `--list-models` / `--steer` / `--cancel`（受理 `cancelling` 或幂等 `already_cancelling`）成功完成 |
| `1` | 运行失败：防递归拦截、认证/路由冲突、锁冲突、路径隔离冲突、`sandbox_required_unavailable`、只读工作区被修改、快照扫描不完整/超限、协议归属异常或损坏帧、Hook 丢弃 steer、异常 EOF/崩溃、空回复、`error_max_turns`、`--steer` 目标未就绪/已结束/无活进程/投递未知、`--cancel` 控制/安全/发包后回执超时（结果未知）或进程组未确认清零（`cleanup_complete: false`）、TTY 缺输入 |
| `2` | CLI 参数解析、枚举/值域校验或互斥冲突错误 |
| `3` | `--cancel` 目标无活跃运行（`already_finishing` 并向 `stdout` 保留结构化 JSON、缺失 socket 或短等后仍缺 `.sid` 文件） |
| `124` | 宿主 `--timeout`、握手独立超时、`--list-models` 超时或 `--steer`/`--cancel` 发包前超时 |
| `130` | 宿主收到 `SIGINT`（`128 + 2`） |
| `143` | 宿主收到 `SIGTERM`（`128 + 15`）或经 `--cancel` 确认进程组清理后优雅取消 |

### 4.4 输出契约与 `CLAUDE_RUN_META` Schema

- **`stdout` 与 `-o/--output`**：
  - 正常任务：**仅在最终完整收敛且跑后核查全通过后**输出最终根回复纯文本（经 `sanitize()` 脱敏、显式 UTF-8、末尾保证单换行 `\n`），并原子写入 `-o`（`0600`）。任何失败路径均不向 `stdout` 吐半截草稿，且**绝不覆写既有 `-o` 文件**。
  - `--steer` / `--cancel`：向 `stdout` 输出单行 UTF-8 JSON 响应。
- **`stderr`**：
  - 会话就绪锚点（仅在首个 `system/init` 校验 `session_id` 通过后发一次，立即 flush）：`CLAUDE_SESSION_ID=<uuid>`。
  - 低频关键里程碑（如进入后台排空、硬打断转向）：`[claude-run] ...`。
  - 噪音过滤：提取错误诊断时仅静默忽略**精确匹配**已知无害诊断行（如 `^\[claude-code:unrecognized_model\]`）的 `stderr` 行，绝不将其误判为错误或污染报错信息。
  - 结束元数据（**触发边界**：参数解析与静态互斥校验通过后的所有正常启动与 `--resume` 调用，无论成功还是防递归/锁冲突/快照失败/超时/信号/优雅取消退出，退出前均单行输出并 flush；参数错 exit `2`、`--list-models`、`--steer` 与 `--cancel` 客户端不输出）：`CLAUDE_RUN_META={...}`：

```json
{
  "status": "ok",
  "reason": null,
  "session_id": "<uuid-or-null>",
  "model": "<effective-model-from-init>",
  "effort": "medium",
  "profile": null,
  "sandbox": "read-only",
  "allowed_domains": [],
  "cwd": "/abs/canonical/path",
  "add_dirs": [],
  "num_turns": 2,
  "bg_tasks_drained": 0,
  "steers_applied": 0,
  "tokens": {
    "input": 11773,
    "cache_creation": 0,
    "cache_read": 11648,
    "output": 551,
    "thinking": 531,
    "total": 23972
  },
  "session_tokens": {
    "input": 11773,
    "cache_creation": 0,
    "cache_read": 11648,
    "output": 551,
    "thinking": 531,
    "total": 23972
  },
  "cost_usd": null,
  "seconds": 4.2,
  "sandbox_verified": "readonly_snapshot",
  "error": null
}
```

**关键统计语义（避免跨进程 `--resume` 重复计费）**：
- **`tokens`（本次调用增量汇总）**：累加本次进程内所有有效根级 `result.usage`（及对应单轮 `thinking` 统计；跳过重复 `result` 与空/错误占位帧，既不重复累加也不重置）。总计公式恒为 `total = input + cache_creation + cache_read + output`（`thinking` 为 `output` 的子集，**绝不重复计入 `total`**）。调用方跨多次 `--resume` 汇总本次开销时应累加 `tokens`。
- **`session_tokens`（会话级累计）**：自 Claude Code `2.1.277+` 起，`--resume` 会延续历史会话累计，且同一进程多轮会话中 `result.modelUsage` 为**全会话累计**。因此 `session_tokens` 取本次进程内**最后一次有效根级 `result.modelUsage`**（对其中所有模型键按同公式求和；绝不把多帧 `modelUsage` 相加；若协议帧缺失 `modelUsage` 则置为 `null`）。
- **`model`**：取自 `system/init.model`，**绝不取 `modelUsage.*.canonicalModel`**（防止 `2.1.335` 剥离 `[1m]` 后缀导致版本间漂移或 `--resume` 丢失后缀）。
- **`num_turns`**：为单轮增量，跨本次进程多个有效 `result` 帧累加。
- **`cost_usd`**：外置 `--profile` 下**恒为 `null`**（避免按官方单价伪算误导调用方）；官方 OAuth 模式下取最终有效 `result.total_cost_usd`（缺失为 `null`），并在文档注明为会话级 CLI 估算累计值。
- **`sandbox_verified`**：`--write` 在 `2.1.335` 收到 `initialize.sandbox_enabled is True` 记 `"true"`，在缺失该字段的 `2.1.330`（靠 `failIfUnavailable: true` 通过启动）记 `"enforced"`；`read-only` 记 `"readonly_snapshot"`；`--yolo` 记 `"disabled"`。

---

## 5. 双向 `stream-json` 状态机、后台排空与零竞态 Live `--steer`

### 5.1 单一主循环并发架构、异步 `StdinWriter` 与帧边界

所有异步事件汇聚到唯一的线程安全队列 `event_q`，由**单一主事件循环独占**状态迁移、Steer 接纳与收敛判定：

- **独立 `StdinWriter` 线程（消除 `stdin` 写阻塞死锁）**：主循环绝不直接同步阻塞 `proc.stdin.write()`（单条大 prompt 或近 `1 MiB` steer 可写满 16–64 KiB OS 管道缓冲，若子进程停止读 `stdin` 会直接卡死主循环与 watchdog）。改为由主循环按严格 FIFO 顺序向 `StdinWriter` 有界队列投递写帧任务，每条写入项显式维护三态状态机：**未写（`queued`）→ 写入中（`writing`）→ 已写完（`written`）**。
  - `StdinWriter` 捕获 `BrokenPipeError`/`OSError` 并回投 `stdin_write_error` 事件，同时标明该写入项停留在 `queued` 还是 `writing`（部分写中断须向调用方报告**投递状态未知**，不假装未发也不假装成功）。
  - 关闭 `stdin` 时，主循环投递哨兵 `CLOSE_STDIN` 指令，待此前已排队的写项完成后在 writer 线程内关闭 `proc.stdin`；遇超时或取消信号时，直接终止子进程组使阻塞写立即可退出。
- **stdout 读取线程（严格协议流，零容忍损坏帧）**：按原始字节块读取并经 `codecs.getincrementaldecoder("utf-8")("strict")` 增量解码再按 `\n` 切帧（确保分片的多字节 UTF-8 / CJK 字符不断字、不乱码）。遇到 EOF 时必须调用 `decoder.decode(b"", final=True)` 检查末尾截断字节，并检查缓冲区是否存在未以 `\n` 结尾的残余尾帧。
  - **噪音 vs 损坏帧明确分界**：`stdout` 承载机器协议流，任何非 UTF-8 字节、`UnicodeDecodeError`、半行 JSON、非法 JSON 语法、顶层非 JSON object（`dict`）、尾帧截断或缺少必需协议结构的帧，一律封装为 `protocol_error` 事件投递 `event_q` 并判任务失败（exit `1`，保留旧 `-o`），**绝不当作“杂行”静默忽略**。
- **stderr 排空线程（容错排空）**：持续读尽子进程 `stderr`，强制使用增量 UTF-8 + `errors="replace"` 解码写入有界环形缓冲（防止子进程输出非法 UTF-8 字节崩掉排空线程引发管道死锁），提取错误摘要时仅精确过滤已知无害诊断（如 `^\[claude-code:unrecognized_model\]`）。
- **`SteerServer` 线程**：监听本地 Unix Socket，采用有界并发 worker 线程（`Semaphore(16)`）防止阻塞中的 `--steer` 堵住 `--cancel`，并由单一锁保护终态三态机（`active` / `cancelling` / `finishing`）保证正常收尾与 `--cancel` 严格互斥；单连接 I/O 超时 `5.0s`（`--interrupt` 等待回执上限对齐客户端，如 `10.0s`），单消息上限 `1 MiB`（超限立即拒收）。每个请求携带单调 `deadline` 与 `abandoned` 取消标记；若服务端等待 `reply_q` 超时退出，先原子置位 `abandoned` 再向客户端返回状态未知/超时，主循环消费 `event_q` 前先检查 `abandoned` 与 `deadline`，已放弃的请求绝不投递给 `StdinWriter`。收到 `{"action": "cancel"}` 时服务端立即原子抢占并回执 `{"ok": true, "action": "cancel", "state": "cancelling" | "already_cancelling", ...}`（已进入 `finishing` 则回 `{"ok": false, "action": "cancel", "state": "already_finishing", ...}`），主进程收到取消事件后立即回收子进程组、保留 `-o` 与初始 `sessions/<uuid>.json`、在 `read-only` 模式下仍执行跑后只读快照核查（将结果写入 `CLAUDE_RUN_META.readonly_check` 并在检测到改动或扫描不完整时向 `stderr` 输出告警），最后输出 `CLAUDE_RUN_META`（`status: "cancelled"`、`reason: "cancelled_by_request"`、`cleanup_complete`）并在确认清理后退出 `143`（未确认时以 `cleanup_complete: false`、`reason: "process_group_cleanup_failed"` 退出 `1`）。
- **Watchdog 定时器与 wakeup 机制**：单调时钟 `deadline` 同时驱动主循环等待超时与独立 Watchdog；Watchdog 到点除投递 `timeout` 事件外，若主循环因异常未在宽限内响应仍可直接触发取消回调回收已登记进程组，确保任何场景永不挂死。信号处理绝不在 handler 内操作 `queue.Queue` 或锁（详见 §8.2）。

**架构上严格分离三个时点**：
1. **接受输入（Admit Input）**：主循环在确认未放弃且处于允许状态后，先分配消息记录与 `wire_uuid`、登记未回执/未回答追踪表，再交给 `StdinWriter` 写入 Claude `stdin`。
2. **停止接收输入（Close Admission）**：在满足收敛条件时，于主循环内**原子地**将 `accepting_steers = False` 并投递 `CLOSE_STDIN` 关闭 Claude `stdin`；此后新来的 steer 一律立即拒绝（`"turn already finished; use --resume instead"`），但主循环**继续在剩余单调 `deadline` 内读完 `stdout` 至真实 EOF**（兼容 EOF 之后才迟到的后台自动唤醒收尾，不受 5 秒进程退出等待限制）。
3. **发布最终结果（Publish Output）**：仅在读到完整 `stdout` EOF、子进程退出码 `rc == 0`、所有已接受输入全部销账（排除已显式 `superseded_by_interrupt` 的旧轮消息）、`bg_drain_pending is False` 且 `active_bg_tasks` 为空、存在非空根回复、无未处理错误/损坏帧且跑后快照核查通过后，才提交更新 `sessions/<uuid>.json` 并写 `-o` 与 `stdout`。

### 5.2 状态定义与迁移图

```mermaid
stateDiagram-v2
    [*] --> HANDSHAKING : Popen + send initialize (30s deadline)
    HANDSHAKING --> STARTING : matched initialize ok + security gates pass -> send initial user
    HANDSHAKING --> FAILED : startup_failure_reason / auth_route_conflict / sandbox_enabled=false / handshake_timeout / EOF

    STARTING --> RUNNING : first system/init session_id match -> publish .sid (new session)
    STARTING --> FAILED : session_id mismatch / duplicate ID / fatal result / protocol_error / EOF

    RUNNING --> INTERRUPTING : steer --interrupt -> send control_request(interrupt)
    RUNNING --> DRAINING_BG : root result/success with bg_drain_pending or active_bg_tasks non-empty
    RUNNING --> CLOSING : root result/success, all inputs settled, bg_drain_pending=False, active_bg_tasks empty, no queue
    RUNNING --> FAILED : fatal result / hook_rejected_steer / protocol_error / EOF / timeout

    INTERRUPTING --> INTERRUPTING : concurrent steer arrives -> append to queued_steers
    INTERRUPTING --> RUNNING : matched control_response(success) AND old turn terminal settled -> supersede old UUIDs, send new user once
    INTERRUPTING --> FAILED : interrupt rejected / ack timeout / fatal non-abort error / protocol_error / EOF / timeout

    DRAINING_BG --> DRAINING_BG : new root bg task / empty placeholder result / active_bg_tasks still non-empty
    DRAINING_BG --> RUNNING : active_bg_tasks empty AND non-empty wakeup result/success AND queued_steers non-empty -> flush queued steers
    DRAINING_BG --> CLOSING : active_bg_tasks empty AND non-empty wakeup result/success AND queued_steers empty
    DRAINING_BG --> FAILED : fatal result / protocol_error / unexpected EOF before non-empty wakeup result / timeout

    CLOSING --> CLOSING : consume trailing frames / late bg wakeup before stdout EOF (within global deadline)
    CLOSING --> DONE : stdout EOF, proc.wait(5s) rc == 0, all invariants & post-checks pass -> commit & publish
    CLOSING --> FAILED : rc != 0 / truncated frame / missing bg wakeup / post-check fail / timeout
```

**`HANDSHAKING` 早期结构化错误提取**：若子进程尚未回复 `initialize` 即先输出含 `startup_failure_reason` 的结构化事件（如 WSL2 缺 `socat` 的 `sandbox_required_unavailable`）或纯文本 stderr（如重复 `--session-id` 的 `Error: Session ID <uuid> is already in use.`）后退出，优先提取该结构化 `reason` 与诊断，绝不降级为模糊的通用 EOF 错误。

### 5.3 消息 UUID 认领、逐条可追溯销账与 `command_lifecycle` 观测

双端微实测已证实客户端在 `user` 帧注入 `"uuid": "<uuid4>"` 后的精确行为：

1. **逐条独立账本与防超限**：每个被接纳的输入请求（首轮 prompt 与每条 steer）都保留独立记录（`req_id`、`wire_uuid`、`write_state`、`status`：`pending` / `replayed` / `answered` / `superseded_by_interrupt` / `rejected`）。鉴于官方协议对单帧 `user_message_uuids` 设有 **64 项上限**，runner 对单次会话在途未销账的 steer 数量施加硬上限 `MAX_INFLIGHT_STEERS = 32`（超限即返回可重试拒绝，避免触及 64 项协议截断边界）。
2. **写入前登记与清空旧草稿**：投递 `StdinWriter` 前即将 `wire_uuid` 登记至 `unreplayed_uuids` 与 `unanswered_uuids`；一旦有新 steer 被接纳或回显，立即清空此前暂存的旧轮 `candidate_reply = None`（杜绝后续空回复或报错时回吐被取代的旧草稿）。
3. **`isReplay: true` 精确回执**：仅当收到 `type == "user"`、`isReplay is True`、`parent_tool_use_id is None` 且 `session_id == expected_uuid` 时，按 `ev["uuid"]` 认领回执（重复回执幂等处理）；普通 `tool_result`、中断注入文本块与子代理消息**绝不**充当回执。
4. **`command_lifecycle` 仅作观测，不阻塞 Socket ACK**：实测显示长工具执行期间发出 soft steer 后，CLI 在 ~10–20ms 内发出 `command_lifecycle(command_uuid=u2, state="queued")`，而 `isReplay: true` 要等当前工具结束才发出。因此 soft steer 的 socket ACK **唯一触发点**为主循环校验未放弃、登记账本并成功交由 `StdinWriter` 完成入队写入（不等待 `command_lifecycle`，避免版本差异或长工具卡死 socket）；`command_lifecycle` 仅用于内部观测与日志。
5. **`result` 帧销账与 Hook 拒绝检测**：
   - 仅接受 `session_id == expected_uuid`、根级（`parent_tool_use_id is None`）且可明确归属的 `result` 帧结算；不同 `session_id` 的帧直接判 `protocol_error`；
   - **主路径（双端已实证）**：读取 `result.user_message_uuids`（数组），兼容单值 `result.user_message_uuid`；将覆盖到的 `wire_uuid` 及其关联 steer 记录从 `unanswered_uuids`（及 `unreplayed_uuids`）销账。一次合流 `result` 可同时销账 `[u1, u2]`；
   - **Hook 拒绝/丢弃检测**：若事件流出现 `UserPromptSubmit` Hook 拒绝/阻断回执（如 `hook_response` 指示阻断/失败或等价拒绝事件），导致已接纳的 steer 被 CLI 丢弃而永不出现在 `result.user_message_uuids` 中，状态机立即将该 steer 标为 `rejected` 并判任务失败（exit `1`，`reason: "steer_rejected_by_hook"`），绝不静默跳过或发布旧答案；
   - **降级兼容路径**：仅当某版本 `result` 同时缺失 `user_message_uuids` 与 `user_message_uuid`、不存在未消歧的交错消息且所有在途消息均已 `replayed` 时，才回退串行销账；一旦存在归属歧义，立即报 `protocol_error`（exit `1`），绝不发布旧答案。

### 5.4 后台任务排空与子代理噪音过滤

1. **权威活跃集合与 `bg_drain_pending` 标记**：维护 `active_bg_tasks`（类型 `Set[Tuple[str, str]]`，Python 3.8 `typing` 注解，元素为 `(task_id, run_id)` 区分同一 `task_id` 的多次运行）与布尔标志 `bg_drain_pending`。
   - 每当收到根级 `system/task_started`（`is_backgrounded is True` 且 `owned_by_subagent is not True`）**或**收到过滤掉 `owned_by_subagent: true` 后仍非空的 `system/background_tasks_changed` 快照时：
     - 更新 `active_bg_tasks`（`task_started` 加入元组；`background_tasks_changed` 全量替换）；
     - 立即置位 `bg_drain_pending = True`；
     - **立即清空此前保存的过渡 `candidate_reply = None`**（使主 turn 的早退草稿彻底失去最终发布资格）。
2. **过滤嵌套子代理噪音**：子代理内部执行同步命令时会发出带 `owned_by_subagent: true`（`is_backgrounded: false`）的 `task_started`/`task_notification`。此类事件**绝不**修改 `active_bg_tasks`、`bg_drain_pending` 或根排空计数；重复到达的 `task_notification` 亦不递减计数。
3. **等待 Claude 自动唤醒与过滤合并空占位 `result`（绝不抢发人工续推）**：
   - 收到 `background_tasks_changed(tasks: [])` 时清空 `active_bg_tasks`，但**保持 `bg_drain_pending = True`**，**不关闭 `stdin`、不发送任何人工续推 `user` 消息**（双端实测已确认 Claude Code 会自动唤醒并运行收尾 turn）。
   - 多项后台任务同时结束并合并通知时，CLI 可能先发出一个空占位 `result`（例如 `num_turns == 0` 或正文为空 `not (res_text or "").strip()`），随后才发出带正文的真正收尾 `result`。此类空占位 `result`、普通主轮旧结果或重复帧**绝不解除 `bg_drain_pending`、绝不关闭 `stdin`、绝不提前冲刷 `queued_steers`**。
   - **唯一解除条件**：仅当 `active_bg_tasks` 为空、收到非空有效正文（`bool((res_text or "").strip())`）且属于根级收尾的 `result/success`（非重复帧、非未销账旧 steer 撞车帧）后，才更新 `candidate_reply` 并解除 `bg_drain_pending = False`；随后若 `queued_steers` 非空则冲刷切回 `RUNNING`，否则进入 `CLOSING`。
   - 若在 `DRAINING_BG` 期间再次派生新后台任务，保持 `DRAINING_BG` 自环、重新置位 `bg_drain_pending = True` 并清空 `candidate_reply = None`；若收尾轮返回错误 `result` 或在收到非空收尾 `result` 前提前 EOF（包括空占位 `result` 后直接 EOF），一律判败（exit `1`），绝不回吐被清空的主轮早退答案。
   - 若进入 `CLOSING`（已关 `stdin`）后才收到迟到的后台快照或自动唤醒帧，主循环仍在整次任务的剩余单调 `deadline` 内继续消费至真实 EOF，并按同样规则置位 `bg_drain_pending`、等待非空收尾 `result` 更新 `candidate_reply`。
4. **子代理文本硬隔离**：默认**不传** `--forward-subagent-text`。解析层硬过滤所有 `parent_tool_use_id is not None` 的帧、`system/thinking_tokens` 与未知良性 `system/*` 子类型，最终回复只取根级有效 `result["result"]`。

### 5.5 Live `--steer` 协议：Soft Steer vs Hard `--interrupt` Steer

- **请求格式（`\n` 分隔，UTF-8，上限 `1 MiB`）**：`{"action": "steer", "text": "<msg>", "interrupt": false}`
- **客户端超时与未知状态语义**：client 超时取 `min(args.timeout, 15.0)`；若写入后连接异常断开或等回执超时导致无法确定 CLI 是否已接收（或服务端写管道中断于 `writing` 态），向调用方明确报告**投递状态未知**并返回 exit `1`，避免调用方盲目重发造成重复副作用。
- **未就绪与关闭态处理**：
  - `HANDSHAKING` / `STARTING`（尚未收到并校验首个 `system/init`）：一律立即拒绝 `{"ok": false, "error": "session is still starting; retry shortly", "retryable": true}`（不提前写 `stdin`、不丢帧；调用方以 `.sid` / `CLAUDE_SESSION_ID=` 作为就绪信号即可避免命中）。
  - `CLOSING` / 终态：立即拒绝 `{"ok": false, "error": "turn already finished; use --resume instead", "retryable": false}`。
- **Soft Steer（`interrupt: false`，默认）**：
  - `RUNNING`：检查未放弃与在途上限后，分配独立记录与 `wire_uuid`，登记账本、清空 `candidate_reply`，投递 `StdinWriter` 写入 `user` 帧；写完立即向 socket 回复 `{"ok": true, "session_id": "<sid>", "message_uuid": "<uuid>", "mode": "soft_steer"}`。
  - `DRAINING_BG` / `INTERRUPTING`：作为独立记录入 `queued_steers`（受 `MAX_INFLIGHT_STEERS` 约束），立即回复 `{"ok": true, "session_id": "<sid>", "message_uuid": "<uuid>", "mode": "queued_for_bg_drain" | "queued_after_interrupt", "status": "accepted_by_host"}`。待排空或中断收敛后，优先**按序逐条发送**每条保留各自 `wire_uuid` 的 `user` 帧（从而每条 steer 在 `user_message_uuids` 中逐条可追溯销账；若未来采用合帧也必须维护 `wire_uuid -> [req_id, ...]` 显式映射）。
- **Hard Steer（`--steer --interrupt`，低频慎用）**：
  - 经补充实测（在 `tool_use:Bash` 期间先发 soft steer `u2`、0.3s 后发 `control_request(interrupt)`）已精确确认协议格式：
    - `control_response`：`{"subtype": "success", "request_id": "<req_id>", "response": {"still_queued": ["<u2>"]}, "error": null}`——**`still_queued` 为纯 UUID 字符串数组（`List[str]`）**；
    - 中断终态 `result`：`{"subtype": "error_during_execution", "is_error": true, "terminal_reason": "aborted_tools", "stop_reason": "tool_use", "user_message_uuids": ["<u1>"], "num_turns": 3}`——**`user_message_uuids` 仅包含被中断的旧轮 `u1`，不包含仍在队中的 `u2`**。
  1. **串行化与前置条件**：同一时刻仅允许一个在途中断；若已在 `INTERRUPTING` 或 `DRAINING_BG`，后续 steer 入 `queued_steers` 排队等待；仅在 `RUNNING`（已有活跃轮次）发送 `interrupt`。
  2. **发送中断与 Socket ACK 时机**：生成唯一 `request_id`，投递 `{"type": "control_request", "request_id": "<req_id>", "request": {"subtype": "interrupt"}}`，进入 `INTERRUPTING` 并暂存 `pending_interrupt`（含 `req_id`、`text`、`msg_uuid`、`ack_received=False`、`turn_settled=False`、`reply_q`、`deadline`、`abandoned`）。
     - **Socket ACK 时机**：在主循环收到匹配 `request_id` 的 `control_response` 后立即回复 `reply_q`：`subtype == "success"` 回 `{"ok": true, "session_id": "<sid>", "message_uuid": "<msg_uuid>", "mode": "hard_interrupt"}`；若 `subtype != "success"` 或等待回执超时（如 `10.0s`），回 `{"ok": false, "error": "..."}`、**不发送新指令**并判本次中断失败（回执拒绝/超时不得吞错或盲发）。
  3. **取消 2 秒盲等——双条件均落定后才发新指令**：
     - **条件 A（控制回执落定）**：收到精确匹配 `request_id` 的 `control_response(subtype="success")`（不匹配的 `request_id` 忽略）。校验 `response.still_queued`：必须为列表且元素全为合法字符串 UUID（若出现不可识别非字符串元素保守报 `protocol_error`）；将 `still_queued` 集合记录为 `preserved_queued_uuids`，其中已排队的原消息（如 `u2`）**保留原追踪记录与原 UUID，绝不重复发送**。
     - **条件 B（当前活跃轮次终态落定）**：二选一——
       - **正向认领中止分支**：收到属于被中断轮次的 `result(subtype="error_during_execution", is_error=True)`，先验证归属——只要帧携带非空 `user_message_uuids`/`user_message_uuid`，**必须与被中断轮次存在交集**（零交集的别轮帧绝不认领）；再满足**正向中断证据**：`terminal_reason in ("aborted_tools", "aborted_streaming")`（对于不含 `terminal_reason` 字段的旧版，必须具备匹配的 `user_message_uuids` 且仅接受明确表示用户中断的结构化字段或精确完整短语如 `"interrupted by user"` / `"request was interrupted"` / `"the user doesn't want to proceed"`，显式排除网络断连/认证/启动/模型/超轮次等真实错误）。**仅消费这一次**预期中止结果；
       - **自然结束抢先分支**：发 `interrupt` 瞬间旧轮刚好自然吐出 `result/success`，标记 `turn_settled = True` 并丢弃旧轮完成草稿（绝不死等永远不会来的 `error_during_execution`，也绝不不等回执就提前发新指令）。
     - **双方落定后的原子动作**：仅当 `ack_received is True` **且** `turn_settled is True` 时：
       1. 将被本次中断截断且**不在 `preserved_queued_uuids` 中**的旧轮 UUID（如 `u1`）显式移出 `unreplayed_uuids` / `unanswered_uuids`，记入 `superseded_by_interrupt`（彻底杜绝旧轮 UUID 永不销账死锁）；
       2. 清空 `candidate_reply = None`；
       3. 若客户端未在发 `interrupt` 前撤单，**仅发送一次** `pending_interrupt.text`（连同队列中顺序待发项按序处理），切回 `RUNNING`。
  4. **后续 `system/init` 与真错误红线**：中断续发开启新轮时 CLI 会再次发出 `system/init`，状态机仅核对 `session_id` 一致，绝不重复打印 `CLAUDE_SESSION_ID=`；认证失败、启动失败、无效模型、`error_max_turns` 或缺少正向中断证据的任何 `error_during_execution` 均直接判败（exit `1`）。硬打断无法回滚此前工具已落盘的副作用。

---

## 6. 预生成 UUID、并发锁、Unix Socket 与 `--resume` 规则

### 6.1 状态目录与权限

状态根目录解析顺序：`$CLAUDE_RUN_STATE_DIR` → `$XDG_STATE_HOME/claude-run` → `$HOME/.local/state/claude-run`（若为相对路径，在解析阶段基于启动时 `os.getcwd()` 固定为规范绝对路径；目录权限 `0700`，所有状态文件 `0600` 并通过同目录临时文件 + `os.replace` 原子写）：

- `sessions/<uuid>.json`：持久化会话元数据（跨 `--resume` 保留，**仅成功提交后更新**）；
- `active/<uuid>.json`：运行期活跃记录（`session_id`、`socket_path`、`pid`、`started_at` 及本次运行覆盖参数），退出时删除；
- `active/<uuid>.lock`：独占 `flock(LOCK_EX | LOCK_NB)` 锁文件，**永不 `unlink`**（规避 POSIX `flock + unlink` 换 inode 导致双进程并发持锁竞态）；
- `active/<uuid>.sock`：Unix Domain Socket（`0600`），退出时由持锁者删除。

### 6.2 零竞态启动、发布与 `finally` 清理顺序

1. **确定并规范化 UUID**：新会话预生成 `str(uuid.uuid4())` 并给 Claude 传 `--session-id <uuid>`；`--resume` / `--steer` 校验并统一规范化为 `str(uuid.UUID(val))` 后，再用于所有锁文件、状态文件、socket 路径与协议字段比对。
2. **无写入预检（早于创建 `state_dir` 或拿 `flock`）**：
   - 三档统一校验 `--session-id-file` 与 `-o/--output` 不得互相重合，且均不得指向 `state_dir` 内部（含 `active/<uuid>.lock`、`.sock`、`sessions/`）——同时比对 `os.path.realpath()` 与既有目录项的 `(st_dev, st_ino)`（兼容 macOS 大小写不敏感卷与软链别名）。
   - `read-only`（含 `--resume` 继承 `read-only` 时先只读预读 `sessions/<uuid>.json`）校验 `.sid`、`-o` 与 `state_dir` 均不落入或指向受保护工作区；失败立即报 exit `1`，工作区内零文件/零 `.lock` 残留。
3. **获取独占 `flock`**：创建 `state_dir`（`0700`）并对 `active/<uuid>.lock` 执行 `flock(LOCK_EX | LOCK_NB)`。锁冲突立即报 exit `1`，不触碰活跃 socket 与任何已有元数据。
4. **持锁复核元数据与跑前快照**：
   - `--resume` 在持锁下重新读取 `sessions/<uuid>.json`（防无锁预读与持锁之间 TOCTOU），核验 `cwd`、`profile`、`profile_fingerprint` 与历史 `add_dirs` 存在性，构造本次运行参数（**仅存内存与 `active/<uuid>.json`，绝不提前覆写 `sessions/<uuid>.json`**）。
   - `read-only` 再次核验受保护路径并按独立根分表拍摄跑前快照。
5. **绑定 `SteerServer`（按状态根隔离回退 + WSL2 DrvFs 容错）**：
   - 首选路径 `<state_dir>/active/<uuid>.sock`。
   - 触发回退条件：按 `len(os.fsencode(path)) > 95`（UTF-8 字节数，严控低于 macOS `SUN_LEN=104B` / Linux `108B`），**或**在首选路径调用 `socket.bind()` 时抛出 `errno.EOPNOTSUPP` / `errno.EINVAL`（典型如 WSL2 `/mnt/c/...` DrvFs/9P 挂载不支持 Unix Socket）。
   - 回退路径：`/tmp/claude-run-<uid>/<state_hash8>-<uuid>.sock`，其中 `state_hash8` 为规范化 `state_dir` 的 `sha256` 前 8 位十六进制（确保不同状态根下的同 UUID 会话不会互相碰撞删除活 socket），并复验 `len(os.fsencode(fallback_path)) <= 95`。
   - 回退目录安全校验：`mkdir(0o700)` 后 `os.lstat()` 强校验为真实目录（`S_ISDIR` 且 `not S_ISLNK`）且 `st_uid == os.getuid()`，再 `os.chmod(0o700)`；socket 绑定后 `chmod(0o600)`。仅持锁者可清理经核验属于本状态根的陈旧 socket。
6. **拉起子进程、握手安全截止点与首轮启动**：
   - 固定配置根、规范 `cwd`（`Popen(..., cwd=canonical_cwd)` 必传 `os.path.realpath` 路径，消除 macOS `/tmp` vs `/private/tmp` 会话目录漂移）与可信 `launcher` 绝对路径；
   - 在极短用户态延迟信号窗口内 `Popen(..., start_new_session=True, env=child_env)` 并登记 `pgid`（**严禁使用 `SIG_BLOCK` 继承给子进程**）；
   - 发送 `control_request(initialize)`（独立握手超时 `min(timeout, 30.0)`），匹配 `request_id` 并通过全部安全截止点核验（权限模式、`sandbox_enabled`、Fast 状态、OAuth `account`/路由冲突）；全部通过后才发送首条 `user` 消息；
   - 收到首个 `system/init` 并强校验 `init.session_id == expected_uuid`（重复 `--session-id` 冲突时 CLI 早期退出，尚未发布 `.sid`，调用方原有文件完整不受损）。
7. **就绪态发布（区分新会话与 `--resume`）**：
   - **新会话**：首个 `system/init` 校验通过后，依次原子写入初始 `sessions/<uuid>.json`、`active/<uuid>.json`、`--session-id-file`（如指定，语义为“会话曾就绪”，后续任务失败不删调用方已有文件；若就绪发布途中失败只清理本次新建的内部状态），并向 stderr flush `CLAUDE_SESSION_ID=<uuid>`。
   - **`--resume`**：首个 `system/init` 校验通过后，仅原子写入 `active/<uuid>.json` 与（如指定）`--session-id-file`，向 stderr flush `CLAUDE_SESSION_ID=<uuid>`，**绝不在此刻覆写 `sessions/<uuid>.json`**。
   - 调用方一旦看到 `.sid` 或 `CLAUDE_SESSION_ID=`，状态已进入 `RUNNING`，socket 100% 就绪可立即 `--steer`。
8. **完整逆序清理与最终发布（`finally`，仍在持 `flock` 下执行）**：
   1. 停止接纳新 steer，若进程组尚未自然收敛退出则执行 `stop_process_group(proc, pgid)`，分别确认组长收割、管道 EOF 与 `os.killpg(pgid, 0)` 无残留孙进程；
   2. 关闭 `SteerServer`、删除 `.sock` 与 `active/<uuid>.json`；
   3. 若主状态机已正常收敛且本档为 `read-only`，在统一单调 `deadline` 与信号取消约束下执行跑后零改动快照核查；
   4. **仅当主状态机收敛、退出码 `rc == 0`、无协议错误、进程组确认清零且跑后核查全通过**（且未收到取消信号、未超全局 `deadline`）：复核 `.sid` 与 `-o` 非同一 inode 后，持锁下先预备 `-o`（若指定）与 `sessions/<uuid>.json` 两份同目录临时文件并刷盘，并在提交前于目标同目录预备可直接 `os.replace` 的零额外写回滚备份（普通文件优先 `os.link` 硬链，不支持硬链时提交前预拷并 `fsync`），复检取消与 `deadline` 后依次执行：原子替换 `-o` → 原子替换 `sessions/<uuid>.json` → 复检取消与 `deadline` → 在可取消、受 `deadline` 约束的非阻塞/`select` 循环下写 `stdout` → 复检取消与 `deadline` → 向 `stderr` 写出并 flush 最终 `CLAUDE_RUN_META={...}` → 最终复检取消与 `deadline`。上述任一步失败、超时或收到取消信号，均立即仅凭预备备份执行零额外写 `os.replace` 回滚恢复 `-o` 与 `sessions/<uuid>.json`（回滚失败绝不吞掉 `OSError`，立即告警并上报），返回非零退出码（已冲入管道被消费方读走的 stdout 字节无法撤回）。任意失败或取消路径均**绝不覆写既有 `-o`、且失败 `--resume` 绝不扩权覆写旧 `sessions/<uuid>.json`**；
   5. 失败/取消路径若尚未输出 `CLAUDE_RUN_META={...}`，在清理阶段尽最大努力向 `stderr` 输出并 flush（失败路径上 `stderr` 断管不掩盖原有退出码）；
   6. 在独立最外层 `finally` 中释放 `flock`（关闭 fd，**绝不 `unlink` `.lock`**），确保即便 `stderr` 断管或清理异常也绝不跳过解锁。

### 6.3 持久化元数据与 `--resume` 继承规则

`sessions/<uuid>.json`（不存任何凭据、完整 prompt、PID 或 socket）：

```json
{
  "schema_version": 1,
  "session_id": "<uuid>",
  "cwd": "/abs/canonical/path",
  "add_dirs": ["/abs/canonical/extra"],
  "sandbox": "read-only",
  "profile": null,
  "profile_fingerprint": null,
  "model": "<requested-or-resolved-model>",
  "resolved_model": "<effective-model-from-init>",
  "effort": "medium",
  "updated_at": "2026-12-03T14:00:00Z"
}
```

**`--resume` 规则表**：
- **仅续跑本 runner 管理的会话**：若 `sessions/<uuid>.json` 不存在或损坏，直接拒绝（exit `1`），防止接管无 `flock` 保护的外部交互会话或跳过 `cwd`/`profile` 校验。
- **`cwd` 固定**：省略 `-C` 自动继承；显式传 `-C` 时其 `os.path.realpath` 必须与保存值完全一致，否则拒绝（exit `1`）。
- **`profile` 与 `profile_fingerprint` 固定**：省略 `--profile` 自动继承已保存值（原会话使用外置 profile 时自动沿用该 profile，原会话为官方 OAuth 时保持无 profile）；显式传 `--profile` 时必须与保存值完全一致，严禁跨不同 `profile`（含官方 OAuth 与外置 profile 之间）切换，否则以 `resume_profile_mismatch` 拒绝（exit `1`）。外置 profile 续跑时同时核对不含凭据的 `profile_fingerprint`（端点/配置根/launcher 身份摘要，允许同端点轮换密钥，拒绝同名 profile 更换端点、配置根或 launcher 后把旧对话发往另一服务商），不一致直接拒绝（exit `1`）。
- **`model` / `effort` / `sandbox` 可覆盖**：省略（`None`）则继承保存值；显式传 `-m` / `-e` / `-s|--write|--yolo` 在本次运行覆盖生效，仅在本次运行最终成功提交后才写回 `sessions/<uuid>.json`。
- **`--add-dir` 严格存在性复验与去重并集累加**：首先逐项复验历史保存的 `add_dirs` 是否仍然存在且为目录（若任一历史目录已被删除，严格拒绝并点明缺失路径，不静默收缩目录范围），再与本次新增 `--add-dir` 取规范化排序去重并集。**安全提示（须同步写入 `SKILL.md`）**：已追加目录会延续至后续所有 `--resume`；将同一会话从 `read-only` 升级为 `--write` 时，历史保存的 `add_dirs` 会随之自动进入可写范围。
- **失败绝不污染与不扩权**：无论 `--resume` 在就绪前、就绪后还是最终提交前失败/超时/被取消，均绝不覆写上次成功的 `sessions/<uuid>.json`，后续裸 `--resume` 仍严格继承旧权限与旧目录集。

---

## 7. `--profile`、OAuth 隔离与本机生态交互

### 7.1 官方 OAuth 模式（无 `--profile`）环境隔离与启动前安全截止点

默认模式下确保走已登录的官方订阅账号，防止父 shell 残留变量或本地 `settings.json` 导致静默走 API Key 扣费、开启 Fast 模式或误路由至第三方端点：

1. **环境变量剥离（禁止硬编码特定厂商名）**：
   - 剥离全部 `ANTHROPIC_*`（`ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_BASE_URL`、`ANTHROPIC_CUSTOM_HEADERS`、`ANTHROPIC_MODEL`、`ANTHROPIC_DEFAULT_*_MODEL` 等）；
   - 剥离全部 `CLAUDE_CODE_USE_*`（云端路由开关）、`CLAUDE_CODE_OAUTH_*`（含 `CLAUDE_CODE_OAUTH_TOKEN` 与 `CLAUDE_CODE_OAUTH_REFRESH_TOKEN`）、`CLAUDE_CODE_SUBAGENT_MODEL`、`CLAUDE_CODE_SUBAGENT_MODEL_FORCE`、`CLAUDE_CODE_EFFORT_LEVEL`、`CLAUDE_CODE_SIMPLE`（等同 `--bare`）、`CLAUDE_CODE_SKIP_PROMPT_HISTORY`（导致 `.sid` 无法 `--resume`）、`CLAUDE_CODE_EXTRA_BODY`，以及任何**启用** Fast 模式的环境变量（如 `CLAUDE_CODE_ENABLE_FAST_MODE`）；保留明确**禁用/限制** Fast 模式的设置（如 `CLAUDE_CODE_DISABLE_FAST_MODE=1`）；
   - 剥离 shell 与运行时注入变量（`BASH_ENV`、`ENV`、`PROMPT_COMMAND`、`PYTHONSTARTUP`、`PYTHONPATH`、`NODE_OPTIONS`、`LD_PRELOAD`、`DYLD_INSERT_LIBRARIES`）及通用第三方凭据变量（匹配 `*_TOKEN`、`*_SECRET`、`*_API_KEY`、`*_ACCESS_KEY`、`*_PASSWORD` 等通用凭据名模式而非特定厂商名）；
   - 保留 `HOME`、`PATH`、`CLAUDE_CONFIG_DIR`、locale（`LANG`/`LC_*`）及代理配置（当 `HTTP_PROXY`/`HTTPS_PROXY` 缺失而 `ALL_PROXY`/`all_proxy` 存在时按需桥接）。
2. **拉起前静态 `settings.json` 冲突扫描（官方会话与官方动态 `--list-models` 共用）**：仅清父环境不足以防御本地配置注入（实测证明即使覆写了第三方 `ANTHROPIC_BASE_URL`，`initialize.account.apiProvider` 仍可能上报 `"firstParty"` 且不含 URL）。拉起子进程前，只读扫描已加载配置链路：`$CLAUDE_CONFIG_DIR/settings.json`（未设时 `~/.claude/settings.json`）、`<cwd>/.claude/settings.json`、`<cwd>/.claude/settings.local.json`（缺失跳过、JSON 损坏报错）：
   - 若任一文件配置了顶层 `apiKeyHelper`，或在 `env` 对象中设置了 `ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_API_KEY`、`ANTHROPIC_CUSTOM_HEADERS`、`CLAUDE_CODE_OAUTH_TOKEN`、`CLAUDE_CODE_OAUTH_REFRESH_TOKEN`、`CLAUDE_CODE_USE_*`、或**启用** Fast 模式的键（`fastModePerSessionOptIn: true` 与 `CLAUDE_CODE_DISABLE_FAST_MODE=1` 属限制/禁用设置，予以保留），立即以 `auth_route_conflict`（exit `1`）拒绝启动（报错仅提及命中的配置来源类别与键名，**严禁打印值**）。
3. **握手后发送首条 `user` 前的安全截止点**：收到匹配 `request_id` 的 `initialize` 响应后、发送首条 `user` 之前执行 4 项硬检：
   - **权限模式核验**：若提供 `current_permission_mode`，必须精确等于本档期望（`dontAsk` / `acceptEdits` / `bypassPermissions`）；
   - **沙箱状态核验**：显式检查 `"sandbox_enabled" in initialize`（仅键缺失走 `2.1.330` 兼容路径；显式 `null` 或非布尔直接拒）；`--write` 收到 `False` 立即以 `sandbox_required_unavailable` 拒绝；`--yolo` 收到 `True` 立即以 `sandbox_policy_conflict` 拒绝；
   - **Fast 红线核验**：若 `fast_mode_state` 显示已启用（非 disabled/off 类状态），立即拒绝；
   - **官方 OAuth `account` 核验**：基于实测结构（`initialize.account` 含 `tokenSource` 与 `apiProvider` 字符串），若 `apiProvider` 非空且不为 `"firstParty"`，或 `tokenSource` 为非 OAuth 冲突来源（如 `"ANTHROPIC_AUTH_TOKEN"`、`"ANTHROPIC_API_KEY"`、`"apiKeyHelper"` 等非订阅源），立即以 `auth_route_conflict`（exit `1`）中止。报错仅提及冲突字段名与认证类型，**严禁打印凭据、邮箱、请求头或完整 `account` 对象**。

### 7.2 声明式 JSON `--profile` 架构

- **路径固定与防仓内劫持**：Profile 名严格匹配 `^[A-Za-z0-9_-]+\Z`。配置根 `$CLAUDE_CONFIG_DIR`（未设时 `~/.claude`）若为相对路径，必须在切 `cwd` 前基于启动时的 `os.getcwd()` 固定为规范绝对路径，仅从 `<config_root>/profiles/<name>.json` 加载。**严禁从 `-C` 或目标任务仓库自动发现 profile**，杜绝恶意仓库借 `launcher` 注入命令执行。缺失或 JSON 字段类型非法时给出简洁报错（exit `1`）。
- **纯标准库 JSON Schema**（支持 `launcher` 启动包装器与声明式 `env` 两种方式或组合）：

```json
{
  "description": "External Anthropic-compatible provider profile",
  "launcher": "/abs/path/to/trusted-wrapper-or-omit",
  "required_env": ["PROVIDER_API_KEY"],
  "unset_env": ["ANTHROPIC_API_KEY"],
  "env": {
    "ANTHROPIC_BASE_URL": "https://api.example.invalid/anthropic",
    "ANTHROPIC_AUTH_TOKEN": "${PROVIDER_API_KEY}",
    "ANTHROPIC_MODEL": "provider-model-default",
    "CLAUDE_CODE_SUBAGENT_MODEL": "provider-model-fast"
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

- **解析、环境构建顺序与安全不变量**：
  1. **`launcher` 可信路径固定**：`launcher`（可选）支持可执行文件绝对路径字符串或非空 `argv` 数组，**拒绝空 argv、拒绝含受保留冲突参数的启动项、拒绝相对 `argv[0]`（防止经 `Popen(cwd=...)` 落入任务仓执行仓内伪造二进制）**。在 `Popen(cwd=canonical_cwd)` 之前固定 `argv[0]` 为绝对路径并校验 `os.path.isfile()` 且 `os.access(..., os.X_OK)`（允许用户有意部署的可信软链，拒绝目录），经 `Popen(argv, shell=False)` 执行且将 runner 自身全部 CLI flags 拼在 `launcher` argv 之后；省略时默认发现 `claude` 二进制（`CLAUDE_BIN` → `PATH` → `~/.local/bin/claude` → `/usr/local/bin/claude` → `/opt/homebrew/bin/claude`）。
  2. **固定环境构建流水线（全部经 `Popen(env=child_env)` 注入，绝不经 `--settings.env` 注入，防止 macOS Seatbelt 吞掉 `settings.env` 自定义键）**：
     - Step 1：**清理冲突父环境**——构造 `child_env` 时先按 §7.1 同样规则清除冲突 `ANTHROPIC_*`、`CLAUDE_CODE_USE_*`、`CLAUDE_CODE_SIMPLE`、`CLAUDE_CODE_SKIP_PROMPT_HISTORY`、Fast 开关与运行时注入变量；
     - Step 2：**校验 `required_env`**——对照原始父环境检查 `required_env`，任一缺失或为空立即报 exit `1`（不打印值）；
     - Step 3：**单层展开 `${VAR}`**——对 profile `env` 中的值执行单层精确变量名替换（`^[A-Za-z_][A-Za-z0-9_]*$`，无 shell 求值、无递归展开），引用的父环境变量缺失或为空即报 exit `1`；
     - Step 4：**应用 `unset_env`**——从 `child_env` 移除指定键（**硬性禁止移除 `CLAUDE_RUN_ACTIVE`**）；
     - Step 5：**写入 profile `env` 并锁定防递归**——将展开后的键值对写入 `child_env`（**禁止覆写 `CLAUDE_RUN_ACTIVE` 或开启 Fast 模式**），最后强制写入 `child_env["CLAUDE_RUN_ACTIVE"] = "1"`。
  3. **`disable_subagents: true`**：自动向 `--disallowedTools` 追加 `Agent,Task`（同时覆盖不同版本中子代理工具名 `Agent` 与 `Task`），避免外置 profile 子代理错路由或触发用户子代理守卫 hook。
  4. **不含凭据的 `profile_fingerprint`**：在五步环境管线完成后，由**子进程实际生效的规范绝对 `CLAUDE_CONFIG_DIR`**（含 profile 通过 `env.CLAUDE_CONFIG_DIR` 或 `unset_env` 变更后的实际配置根）、实际解析并验证后的可执行 `launcher` 规范绝对路径（省略 `launcher` 时同样纳入解析后的 `claude` 二进制规范路径）及 profile 有效端点标识（如 `env.ANTHROPIC_BASE_URL` 规范串）计算不含任何凭据的 SHA-256 摘要，持久化到 `sessions/<uuid>.json`。同端点轮换密钥时指纹不变允许 `--resume`；同名 profile 修改端点、目标配置根或替换 launcher/二进制时指纹变化直接拒绝 `--resume`。注：若不透明 `launcher` 在自身脚本内部更改端点且未暴露于 profile JSON，runner 无法穿透探测其内部路由变更，需在文档如实声明此边界。
  5. **全量敏感值脱敏**：将所有 `required_env` 值、`${VAR}` 展开值，以及 profile 最终 `env` 中键名匹配敏感正则（`KEY|TOKEN|SECRET|AUTH|PASSWORD|CREDENTIAL`）的最终值（含直接字面量写入的值）且长度 `>= 6` 者——连同其规范 UTF-8 协议文本表示（兼容 Linux `LC_ALL=C PYTHONUTF8=0` 下的 `surrogateescape` 非 ASCII 凭据）——按长度降序注册进 `sanitize()` 替换表，连同 `Bearer <tok>`、`sk-...` 及常见 `token|key|secret|password` 键值对正则，由宿主在发送、持久化或裁剪前统一清洗 `stdout`、`-o`、`sessions/<uuid>.json`（`resolved_model`）、`stderr` 诊断（**在缓冲区边界与 1500 字符摘要裁剪之前先脱敏**）、完整 `CLAUDE_RUN_META`、`SteerServer` 全部回执及静态/动态 `--list-models` 输出（稳定 `reason` 固定使用内部枚举；长度 `< 6` 的非秘密短配置值如 `"1"` 不加入字面量表以防误伤正常文本）。

### 7.3 与本机全局 Hook 的交互边界

1. **`PreToolUse(Agent)` 守卫（如 `agent-guard.sh`）**：该类 Hook 拦截超深度派生、非 fork teammate 以及未显式传 `model` 的子代理调用（除非显式设置了 `CLAUDE_CODE_SUBAGENT_MODEL_FORCE`）；注意不同版本中 `matcher: "Agent"` 可能对应工具名 `Agent` 或 `Task`，需在 Layer 3 E01 实测验证拦截别名匹配生效。
   - **硬规则**：`claude-run` **绝不擅自开启 `CLAUDE_CODE_SUBAGENT_MODEL_FORCE`**。官方 OAuth 模式下自然遵守该 Hook；外置 profile 如无法保证子代理正确路由或满足该 Hook 约束，应在用户自己的 profile JSON 中配置 `"disable_subagents": true`（摘除 `Agent,Task` 工具）或由用户显式声明子代理路由策略。
2. **`SessionStart(compact)` 技能恢复（如 `claude-skill-recovery`）**：仅在 `source=compact` 触发、严格只读且 fail-open；因 `claude-run` 保持正常会话持久化（不传 `--no-session-persistence` 且剥离 `CLAUDE_CODE_SKIP_PROMPT_HISTORY`），两者天然兼容、零冲突，并在 Layer 3 E01 中实测 `source=compact` 联动。

---

## 8. 三家统一防递归、信号处理与进程组回收

### 8.1 三家统一防递归守卫

- **入口硬闸**：在 `main()` 最早期（参数静态校验后，**早于读 stdin、加载 profile、无写入预检、创建状态目录、写 `.lock` 与拉起子进程**）检查统一标记集合：
  ```python
  ACTIVE_MARKERS = ("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE")
  ```
  只要任一环境变量存在且为非空真值（`val.strip().lower() not in ("", "0", "false", "no")`），立即拒绝并返回 exit `1`（错误信息点明命中的标记名；正常/resume 调用按 §4.4 输出 `CLAUDE_RUN_META`）。
- **唯一豁免**：**仅合法的独立 `--list-models` 豁免**；普通启动、`--resume`、`--steer` 与 `--cancel` 均受拦截。
- **子进程注入与不可篡改**：通过 `Popen(..., env=child_env)` 为子进程强制注入 `CLAUDE_RUN_ACTIVE=1`，且 `--profile` 的 `unset_env` 与 `env` **均不得清除或覆盖**该变量。实测已确认该变量可原样穿透 macOS Seatbelt 沙箱到达内部 `Bash` 子进程；Linux `bwrap` 沙箱穿透及跨家入口拦截纳入 Layer 3 E05 必过发布门槛。
- **跨家对齐范围**：本仓内 `codex-run` 与 `agy-run` 入口同步对齐检查同一 `ACTIVE_MARKERS` 集合（若分批合入，按仓内提交分别记录完成范围）。
- **边界声明**：该机制用于防范意外嵌套递归调用；`--yolo` 模式拥有完整用户权限，不宣称对抗性隔离。

### 8.2 信号处理、超时与进程组回收

1. **严禁 `SIG_BLOCK` 继承给子进程——改用用户态延迟标志 + wakeup pipe**：
   - POSIX `pthread_sigmask(SIG_BLOCK, ...)` 会被 `Popen(start_new_session=True)` 后的子进程继承，导致子进程永久屏蔽 `SIGINT`/`SIGTERM`，丧失优雅清理机会只能等 `SIGKILL`。
   - 因此 runner **严禁**使用 `SIG_BLOCK` 包裹 `Popen`，改为采用同仓 `agy_core.py` 经验证的**用户态延迟标志 + wakeup pipe**（`signal.set_wakeup_fd` 或短间隔唤醒 `event_q`）：
     - Python 信号处理器**绝不**操作 `queue.Queue` 或锁，仅记录收到的 `signum`（并写入 wakeup fd / 置位取消标志）；若当前不在短暂延迟临界区内，立即唤醒主循环按取消路径退出；
     - 仅在极短的资源状态切换点（`Popen` 创建并登记 `pgid`、关键单文件原子提交）开启用户态延迟标志，退出临界区立即补检已记录信号；**绝不**把跑后快照扫描或长时间等待包在 `signals_ignored()` 里。
     - 跑后快照扫描与等待进程退出均共享同一个单调 `deadline` 且高频检查取消标志，收到信号立即中止并返回 `130`/`143`，绝不误报成功。
2. **信号与超时退出码**：
   - 全局 `--timeout`（或 `HANDSHAKING` 30s 超时）→ 停止接纳 steer → 杀组 → 退出码 `124`；
   - `SIGINT` → 停止接纳 steer → 杀组 → 退出码 `130`；
   - `SIGTERM` → 停止接纳 steer → 杀组 → 退出码 `143`。
3. **`CLOSING` 正常收尾与进程组彻底回收（消除 5s 截断矛盾）**：
   - **正常 `CLOSING` 路径**：关闭 Claude `stdin` 后，主循环**继续在整次任务的剩余单调 `deadline` 内读完 `stdout` 至真实 EOF**（允许 EOF 后自动唤醒的后台收尾运行超过 5 秒）；**仅在 `stdout` 已完全 EOF 之后**，才对组长执行 `proc.wait(timeout=5.0)` 等待进程退出收割；仅当 `stdout` EOF 后 5 秒仍未退出（或仍有残留孙进程），才转入强杀梯度。
   - **异常 / 超时 / 取消强杀梯度**：`stop_process_group(proc, pgid)` 独立观测**组长进程退出**、**管道 EOF** 与**进程组存活**三件事：依次对进程组发 `os.killpg(pgid, SIGTERM)`（等待最多 `3.0s`，给子进程正常响应 `SIGTERM` 的机会）→ 若仍存活发 `os.killpg(pgid, SIGKILL)`（等待最多 `3.0s`），并通过 `os.killpg(pgid, 0)` 轮询确认返回 `ProcessLookupError`（即便组长已被 `wait()` 收割，仍须确认孤儿孙进程全部清干净），同时关闭并排空管道后完成 `proc.wait()`。
   - **已知边界**：主动调用 `setsid()` 脱离进程组的守护进程不在 `killpg` 回收能力内。

---

## 9. 高覆盖率三层测试蓝图

测试架构采用纯 Python `unittest`（零第三方测试框架依赖），按「纯逻辑 → 高保真协议与并发交错 → 双机真实 OS 沙箱与协议」三层递进。

### 9.1 Layer 1：纯单元测试矩阵（毫秒级，零子进程）

| 编号 | 模块 | 测试用例与核心断言 |
| --- | --- | --- |
| **U01–U05** | CLI 参数、枚举与互斥 | 表驱动验证全部互斥组合（`--resume`+`--steer`、`--sandbox`/`--write`/`--yolo` 任二、`task`+`--prompt-file`、`--interrupt` 脱离 `--steer`、`--steer` 混传配置覆盖参数、`--list-models` 混传 `-m`/`-e`/`--resume`/`--steer`/执行参数）均返 exit `2`；验证 `-e/--effort` 仅接受 5 值枚举并区分未传 `None` 与默认值；验证 `--timeout`（含 `--list-models --timeout` 默认 45s 与显式覆盖）拒绝 `0`/`-1`/`NaN`/`inf`、`--max-turns` 拒绝 `0`/`-1`/非整数；验证 `--help` 显示 `--session-id-file` 与 `--interrupt` 慎用强提示且隐藏兼容别名。 |
| **U06** | 任务输入源与编码 | 位置参数、`--prompt-file`、非 TTY stdin 按显式 UTF-8 正常读取；两者皆缺且 `stdin.isatty()` 返 exit `1`；空或纯空白 prompt 返 exit `1`。 |
| **U07–U08** | UUID 规范化与 `.sid` 解析 | 大写/无连字符合法 UUID 统一规范化为 `str(uuid.UUID(val))`；已存在 `.sid` 文件去首尾空白规范化；不存在文件、目录路径、非法 UUID 内容均返 exit `1`。 |
| **U09–U11** | Socket 路径隔离、DrvFs 回退与目录安全 | 按 `os.fsencode()` 字节长度判定 95B 阈值（专门测含多字节 CJK 字符、字符数 `<95` 但 UTF-8 字节数 `>95` 触发回退）；模拟 `bind()` 抛 `EOPNOTSUPP`/`EINVAL`（WSL2 DrvFs）同样触发回退；验证回退名含 `<state_hash8>-<uuid>.sock` 使**双状态根同 UUID 互不冲突**；校验回退目录为软链或属主 UID 不符时拒绝启动；校验目录 `0700` 与 socket `0600`。 |
| **U12–U14** | 状态持久化、输出路径防别名与原子写 | 校验 `sessions/<uuid>.json`、`active/<uuid>.json`、`.sid`、`-o` 均为同目录临时文件 + `os.replace` 原子写且 `0600`；模拟写入中途异常不损坏既有文件；三档均拦截 `.sid == -o`、输出指向 `active/<uuid>.lock` 或 `state_dir` 内部（含软链与 macOS 路径别名）；损坏 JSON 明确报错。 |
| **U15–U19** | Profile 加载、`launcher` 安全与 `profile_fingerprint` | 拒绝非法名（`../x`、`a/b`、空串）与错误字段类型；绝不从任务仓读取 profile；相对 `CLAUDE_CONFIG_DIR` 在切 `cwd` 前固定为绝对路径；`launcher` 拒绝相对 `argv[0]`、空 argv、目录、不可执行文件与保留参数，允许可信软链；`required_env` 缺失/为空报错且无明文秘密；`${VAR}` 仅单层替换；`disable_subagents: true` 追加 `Agent,Task`；静态 `models` 损坏/为空不回退；验证 `profile_fingerprint` 同端点换密钥不变、换端点/换 launcher 变化；验证 `model` 优先级链。 |
| **U20–U22** | OAuth 剥离、静态设置扫描与全量脱敏 | 默认与 profile 模式均剥离冲突 `ANTHROPIC_*`、`CLAUDE_CODE_USE_*`、`CLAUDE_CODE_OAUTH_TOKEN`、`CLAUDE_CODE_SUBAGENT_MODEL*`、`CLAUDE_CODE_EFFORT_LEVEL`、`CLAUDE_CODE_SIMPLE`、`CLAUDE_CODE_SKIP_PROMPT_HISTORY`、Fast 模式开关变量及运行时注入变量（断言源码与测试无硬编码特定厂商名）；`ALL_PROXY` 桥接；静态扫描 `settings.json` 拦截 `apiKeyHelper` 与冲突 `env` 键；`sanitize()` 覆盖 `required_env`、`${VAR}` 展开值及字面量写入的敏感键最终值（`>= 6` 字符按长度降序），同时不误伤 `"1"` 等短非秘密值。 |
| **U23–U28** | `read-only` 分表快照与前置无写入预检 | 验证**双独立根含同名文件（`src/a.py`）不碰撞**；捕获文件增删、大小/mtime/inode/`chmod` 权限变更与软链目标篡改；**忽略目录自身 mtime 抖动**（子项临时创建后删除不误报）；悬空软链正常记录不报错；遇到 `PermissionError` 或**跨所有根合计**超过 `MAX_SNAPSHOT_ENTRIES` 直接报错失败；验证无写入预检早于拿锁——被拒时工作区内**连 `.lock` 都未创建**；命中 `-C "$HOME"` 默认状态目录时给出 `CLAUDE_RUN_STATE_DIR` 提示。 |
| **U29–U32** | META、双口径用量与噪音过滤 | 验证 `tokens`（本次调用增量累加 `result.usage`，公式 `total = input + cache_creation + cache_read + output` 不重复加 `thinking`）与 `session_tokens`（取末帧 `modelUsage`，绝不叠加多帧）各自准确，错误/重复占位帧不污染统计；外置 profile 下 `cost_usd` 恒为 `null`；`model` 取 `system/init.model` 不被 `canonicalModel` 剥离 `[1m]`；`sandbox_verified` 区分 `2.1.335`/`2.1.330`；仅精确过滤 `[claude-code:unrecognized_model]`。 |
| **U33** | Python 3.8 严格兼容静态门禁 | 遍历 `skills/claude-run/scripts/*.py` 执行 `ast.parse(src, feature_version=(3, 8))` **并**静态扫描拦截未延迟求值的 PEP 585 内置泛型下标、PEP 604 `X | Y` 及 3.9+ 标准库方法（`is_relative_to`/`removeprefix`/`removesuffix` 等）；有真实 Python 3.8 解释器时追加导入、`--help` 与 Fake 往返冒烟。 |

### 9.2 Layer 2：高保真 Fake Claude 协议集成测试矩阵

编写 `tests/fake_claude.py`，运行于真实子进程、真实 `stdin/stdout/stderr` 管道、真实 Unix Socket、`flock`、独立进程组与可控同步屏障（基于临时文件/命名管道屏障，杜绝脆弱 `sleep` 竞态），可切换模拟 `2.1.335` 与 `2.1.330` 协议行为，并可记录是否收到首条 `user` 帧及 `SIGTERM` 信号哨兵。以下 **I01–I29** 全面覆盖所有协议、状态机、并发与安全高危场景：

| 编号 | 对应高危场景 | 测试构造与精确断言 |
| --- | --- | --- |
| **I01** | 后台快照晚到 & 主 turn 早退文案不误发 | (a) Fake 先发 `task_started(is_backgrounded=true)` 与主 `result/success("PREMATURE")`，再发 `background_tasks_changed`、完成通知、`tasks: []` 及唤醒 `result/success("FINAL")` → 断言 `"PREMATURE"` 绝不发布，输出仅为 `"FINAL"`；(b) 主 turn 吐 `"STARTED"` 进 `DRAINING_BG` 后仅发空占位 `result(num_turns=0, result="")` 即 EOF → 必返 exit `1` 且绝不发布 `"STARTED"`。 |
| **I02** | `tasks: []` 后唤醒迟到 | Fake 进入 `DRAINING_BG` 后先发 `tasks: []`，延迟释放屏障后再发唤醒 `result/success` → 断言期间不关 `stdin`、不发合成 `user` 消息，待非空唤醒 `result` 到达后才收敛。 |
| **I03** | 关 `stdin` 后 >5s 后台收尾 & 再派任务 & 缺收尾 | (a) 主 `result` 后关闭 `stdin` 进入 `CLOSING`，Fake 在 EOF 后延迟 **>5s**（测试中用受控可配等待阈值或真实 >5s 验证 `CLOSING` 不触发 5s 强杀）发出迟到后台快照、二次后台任务并最终收敛 → 正常发布最终正文；(b) 观察到后台任务后直接退出缺收尾 `result` → 必返 exit `1`，不回吐旧答案。 |
| **I04** | Steer 与关闭 `stdin` 四点竞态 | 同步屏障分别停在 (a) socket 已连、(b) 已接纳未写 `stdin`、(c) 已写未 replay、(d) 已 replay 未回答 → 断言截止点前接纳的 steer 逐条核验 `user_message_uuids` 后才退出，截止点后到达的 steer 立即获 `{"ok": false}`；零“ok 但吐旧答案”路径。 |
| **I05** | 工具期 Soft Steer 合流单 `result` | 复现双端实测时序：`u2` 写入后立即发 `command_lifecycle(queued)`，工具结束才发 `isReplay(u2)`，最终单 `result` 含 `user_message_uuids: [u1, u2]` → 断言 `--steer` 即时返回 ok 且主进程单 `result` 干净收敛。 |
| **I06** | Soft Steer 撞车旧轮、Hook 丢弃与错会话帧 | (a) `u2` 已发但先收仅含 `[u1]` 的旧轮 `result` → 丢弃旧草稿留 `RUNNING` 待 `u2` 收敛；(b) 模拟 `UserPromptSubmit` Hook 拒绝/丢弃 `u2` → 立即判败（`steer_rejected_by_hook`，exit `1`）不发布旧答案；(c) 注入不同 `session_id` 的 `result` 或重复 `result` → 错会话判 `protocol_error`，重复帧幂等不重复计账。 |
| **I07** | 正常 `--steer --interrupt` 与三消息叠加 | (a) Fake 回匹配 `control_response(success, still_queued: [])` + `result(error_during_execution, terminal_reason="aborted_tools", user_message_uuids=[u1])` + 重发 `system/init` + 新 `result` → 断言 `u1` 移入 `superseded_by_interrupt` 不死锁、新指令仅发一次、`CLAUDE_SESSION_ID=` 仅打一次；(b) 复现 `u1` → soft `u2` → hard `u3`，Fake 回 `still_queued: [u2]` + `aborted_tools([u1])` → 断言 `u2` 保留原 UUID 不重发、`u1` 销账、最终收敛不死锁。 |
| **I08** | Interrupt 回执迟到 & 自然 `result/success` 竞态 | 发 `interrupt` 瞬间 Fake 先吐旧轮 `result/success`，延迟 **>2.5s** 再回匹配 `control_response(success)` → 断言状态机**无 2s 盲等**，严格等回执落定后才发新指令一次，不让迟到中断误杀新轮。 |
| **I09** | Interrupt 拒绝/超时/真错误不吞/并发双 hard+soft | 依次注入：(a) 错 `request_id`、回执拒绝（`subtype: "error"`）与回执超时 → 客户端获失败且不发新指令；(b) 中断期发生真实认证/模型/`error_max_turns` 或无正向中断证据的 `error_during_execution` → 必返 exit `1` 不吞错；(c) 并发 2×hard + 1×soft 逐条断言最终去向与投递次数；(d) 转向后返回空文本 → 返 exit `1` 不吐旧草稿。 |
| **I10** | 多后台任务 + 嵌套子代理干扰 + 合并空结果 | 同 `task_id` 不同 `run_id`、夹杂 `owned_by_subagent: true` 同步命令事件与重复通知、双后台合并通知先吐空占位 `result`（验证不提前关 `stdin`/不提前冲刷 `queued_steers`）再吐正文 `result` → 准确排空输出最终正文。 |
| **I11** | 噪音 vs 损坏帧严格分界 | (a) 子代理 `parent_tool_use_id != None` 帧与 `system/thinking_tokens` 正常过滤；(b) Fake 先吐看似成功的 `result/success`，随后再向 `stdout` 注入半行 JSON、非法类型或截断 UTF-8 尾字节 → 必判 `protocol_error`（exit `1`）且**保留旧 `-o` 原样不变**。 |
| **I12** | `stdin` 阻塞写死锁防护 & `stderr` 非法字节爆管 | (a) Fake 握手后停止读取 `stdin`，发送大 prompt / 近 `1 MiB` steer，分别验证 `--timeout`（exit `124`）与 `SIGTERM`（exit `143`）均有界退出、孙进程死透、旧 `-o` 原样保留、部分写中断报告状态未知；(b) Fake 向 `stderr` 灌入 `>256 KiB` 含 `\xff\xfe` 非法 UTF-8 字节 → 零崩溃、零死锁。 |
| **I13** | 信号不继承子进程 & 建组/跑后快照期取消回收 | Fake 子进程注册 `SIGTERM` 处理器写临时哨兵，并派生孤儿孙进程。分别在 (a) 建组后、(b) 跑后快照扫描中发 `SIGTERM`/`SIGINT` 与测 `--timeout 0.4` → 断言子进程**确实收到 `SIGTERM`** 写出哨兵（证明无 `SIG_BLOCK` 继承）、runner 返回 `143`/`130`/`124` 不误报成功、所有孙进程被 `killpg` 杀干净、`.sock` 与 `active/<uuid>.json` 清理完毕。 |
| **I14** | 并发锁竞争与跨跑后校验持锁 | (a) 活跃会话期间并发 `--resume` 被 `flock` 拒绝（exit `1`），活 socket 与元数据完好，结束后 `.lock` 留盘；(b) 在跑后快照钩子处探测锁状态，确认锁直至快照与 `sessions/<uuid>.json` 落盘后才释放。 |
| **I15** | 预生成 ID 冲突、不符、bind 失败与就绪发布中断 | (a) 模拟 `Error: Session ID <u...> is already in use.`；(b) `system/init` 返回不符 `session_id`；(c) `SteerServer` bind 失败 → 断言不泄漏锁、不创建或覆写调用方已有 `.sid`。 |
| **I16** | CJK 长路径回退、双状态根同 UUID 与不安全回退目录 | `XDG_STATE_HOME` 含中文且 UTF-8 `>95B` 验证正常 `--steer`；两个不同状态根运行同 UUID 回退 socket 互不干扰；预置软链回退目录安全拒绝。 |
| **I17** | `read-only` 扩展禁工具集与跑后抓改盘 | 断言 `--disallowedTools` 含全部 8 个写/工作树/调度工具与只读 env；Fake 修改工作区或 `--add-dir` 文件或 `chmod` 权限位时跑后快照抓出失败（exit `1`），不写 `stdout`/`-o`。 |
| **I18** | `--write` 握手截止点与 WSL2 缺依赖 fail-closed | 断言无 `permissions.allow:["Bash"]`；Fake 返回 `initialize.sandbox_enabled: false`（`2.1.335`）或 `startup_failure_reason: "sandbox_required_unavailable"` 时断言**首条 `user` 未曾到达 Fake**、exit `1`、输出安装提示、不写 `.sid`；验证 `2.1.335` (`"true"`) 与 `2.1.330` (`"enforced"`)。 |
| **I19** | `--yolo` 显式关沙箱与模式被压覆拦截 | 断言传递 `bypassPermissions` 与 `sandbox.enabled=false`；Fake 返回 `current_permission_mode != "bypassPermissions"` 时在发首条 `user` 前拒绝。 |
| **I20** | OAuth 隔离、握手前安全截止点与 Fast 红线 | 父环境注入冲突 `ANTHROPIC_*`/`CLAUDE_CODE_USE_*`/`CLAUDE_CODE_SIMPLE`/`CLAUDE_CODE_SKIP_PROMPT_HISTORY`/Fast 变量验证剥离；省略 `-e` 显式下发 `--effort medium`；分别注入冲突 `settings.json`、冲突 `initialize.account.tokenSource`、`fast_mode_state` 启用 → 均断言**首条 `user` 未到达 Fake**即以 `auth_route_conflict` 拦截。 |
| **I21** | Profile 执行、先洗后注、`unrecognized_model` 与脱敏 | 测试 `launcher` 与声明式 `env` 模式（验证父环境 `ANTHROPIC_*` 先被洗净、经 `Popen(env=)` 注入、`CLAUDE_RUN_ACTIVE` 不可被 profile 覆盖/移除）；Fake 向 `stderr` 写 `[claude-code:unrecognized_model]` 且失败时回显字面量与展开密钥 → 正常不误报、失败时 `stderr`/META/`stdout`/`-o` 零明文秘密且 `cost_usd: null`。 |
| **I22** | 三家统一防递归参数化矩阵 | 参数化 `("CLAUDE_RUN_ACTIVE", "CODEX_RUN_ACTIVE", "AGY_RUN_ACTIVE")` × `(正常启动, --resume, --steer, --list-models)` → 前三者在读 stdin/加载 profile/建状态目录前即拒绝（exit `1`），仅合法独立 `--list-models` 放行。 |
| **I23** | `--resume` 全矩阵与失败不扩权 | 覆盖 UUID/`.sid` 续跑、继承与覆盖 `-m`/`-e`/`sandbox`、不同 `-C` 拒绝、跨 `profile` 与同名换 `profile_fingerprint` 拒绝、历史 `add_dir` 已删拒绝；预置 `read-only` 旧记录，以 `--resume --write --add-dir X` 分别在**就绪前、就绪后、最终提交前**注入失败，随后再执行一次裸 `--resume` 断言仍严格继承 `read-only` 且不含 `X`。 |
| **I24** | `--max-turns` 透传与结构化失败 | 断言传递 `--max-turns 1`，Fake 返回 `result/error_max_turns` 时返回 exit `1`、`META.reason == "error_max_turns"`、不覆写旧 `-o`。 |
| **I25** | `--list-models` 集成路径 | 验证经 `initialize` 输出精简模型表（不含 `account`）；验证默认 45s 与显式 `--timeout 0.5` 超时返 exit `124` 并回收进程组；验证 `--profile` 静态列表及损坏报错。 |
| **I26** | `LC_ALL=C` + 分片 UTF-8 + `surrogateescape` | 在 `LC_ALL=C PYTHONUTF8=0` 下从原始字节构造中文路径/argv、prompt、steer 与回复，Fake 在多字节 UTF-8 中间切分 `os.write` → 断言路径正常打开、prompt/回复/`-o` 字节无损一致；末尾半个 UTF-8 字符判 `protocol_error`。 |
| **I27** | `DRAINING_BG` / `INTERRUPTING` 多条 `queued_steers` 逐条追溯 | 排空或中断期间连续发 2 条不同 soft steer，断言保留独立记录、排空后按序发送并逐条经 `user_message_uuids` 销账、最终回复反映全部纠偏；超 `MAX_INFLIGHT_STEERS` 返回可重试拒绝。 |
| **I28** | Socket 边界、`HANDSHAKING`/`STARTING` 拒收与 `abandoned` 撤单 | 测试 `>1 MiB` 拒收、`HANDSHAKING`/`STARTING` 提前连入返回 `retryable: true` 不写 `stdin`、客户端超时后置位 `abandoned`（主循环后续取到该请求时绝不延迟写入 `stdin`）。 |
| **I29** | 跨进程 `--resume` 双口径用量对账 | Fake 模拟 `2.1.277+` 跨进程 `--resume` 累计 `modelUsage` 与单轮 `usage`，验证两轮各自的 `tokens` 为本次增量不重复计费、`session_tokens` 为累计口径。 |

### 9.3 Layer 3：双机（macOS `2.1.335` & WSL2 `2.1.330`）真实隔离 E2E 矩阵

实现于 `tests/live_claude_check.py`（默认 skip，设置 `CLAUDE_LIVE=1` 启用）。所有用例必须使用独立临时 `CLAUDE_CONFIG_DIR`、`CLAUDE_RUN_STATE_DIR` 与含哨兵文件的临时工作区，结束后彻底清理并断言用户 `~/.claude/` 零污染；所有权限与守卫用例必须断言目标工具**确实被调用且核验磁盘/Hook 哨兵实际状态**（模型仅口头声称未写不算通过）。

| 编号 | 平台 | 真实 E2E 场景与关键验收断言 |
| --- | --- | --- |
| **E01** | macOS + WSL2 | **Agent 环境加载与生态 Hook 联动（必过门槛）**：① 隔离 `$CLAUDE_CONFIG_DIR/CLAUDE.md`、父/子 `CLAUDE.md`、用户/项目 `.claude/skills/` 自动加载，`SessionStart` hook 触发注入上下文；区分断言 `2.1.335` 纯 `AGENTS.md` 目录回退加载与 `2.1.330` 实际行为；② **必验 `agent-guard.sh` 委派深度/守卫拦截**：在隔离配置挂载真实 `agent-guard.sh` 并触发应被拒绝的子代理调用（验证 `Agent`/`Task` 别名匹配实效与拦截哨兵）；③ **必验 `claude-skill-recovery` compact 恢复联动**：在隔离配置触发 `SessionStart(source=compact)` 验证只读恢复正常、零冲突。 |
| **E02** | macOS + WSL2 | **`read-only` 实效（必过门槛）**：`Read` 工作区文件与 `Bash("git status")` 成功；确认 8 个写/工作树/调度工具不在 schema 中，`Bash("touch ...")` 与越界 `Read` 被拒绝；跑前后零改动快照通过。 |
| **E03** | macOS (`2.1.335`) | **Seatbelt `--write` 实效（必过门槛）**：工作区与 `--add-dir` 内 `Write`/`Bash` 及 `python3`/`tempfile.mkdtemp()` 成功；写工作区外哨兵文件被内核拒绝（哨兵原样保留）；出站请求被拦截；`META.sandbox_verified == "true"`。 |
| **E04** | WSL2 (`2.1.330`) | **Linux 沙箱 `socat` 启用/屏蔽双路径（必过门槛）**：(a) 启用 `bubblewrap` + `socat` 时 `--write` 跑通工作区写与测试命令，同时拦截工作区外哨兵写入，`META.sandbox_verified == "enforced"`；(b) 构造专用隔离 `PATH` 仅屏蔽 `socat`（确保 `claude` 与 `bwrap` 仍可达）时坚决 fail-closed 返回 exit `1`、`reason == "sandbox_required_unavailable"`、零副作用、不生成 `.sid`。 |
| **E05** | macOS + WSL2 | **沙箱内三家防递归实拦（必过门槛）**：在 `--write` 沙箱内通过 `Bash` 真实调用 `claude_run.py`（并交叉测试已对齐的同仓跨家入口）→ 断言内层命中 `CLAUDE_RUN_ACTIVE=1` 在拉起第二个子 Agent 前即刻拒绝（覆盖 macOS Seatbelt 与 Linux `bwrap`）。 |
| **E06** | macOS + WSL2 | **`--yolo` 实效（必过门槛）**：验证可写入工作区外临时哨兵，且不受用户全局沙箱配置反噬，退出后进程组与 socket 清理彻底。 |
| **E07** | macOS + WSL2 | **真实 Soft Steer 与双版本 UUID 关联（必过门槛）**：长耗时工具执行期间调用 `--steer` 注入标记词 → 断言及时返回 ok 且最终输出反映纠偏指令，无残留旧答案。 |
| **E08** | macOS + WSL2 | **真实 Hard Interrupt Steer（必过门槛）**：运行写启动哨兵再 `sleep 15 && touch done_sentinel` 的 `Bash` 命令，等待启动哨兵落盘后再发 `--steer --interrupt` → 断言立即中止并原地转向输出新标记词，且 `done_sentinel` 缺失。 |
| **E09** | macOS + WSL2 | **真实后台 Bash / 后台子代理自动唤醒排空（必过门槛）**：触发 `run_in_background` 任务 → 断言不会在首个早退 `result` 退出，等待自动唤醒收尾并返回后台产物结果。 |
| **E10** | macOS + WSL2 | **预生成 `--session-id` + `--resume` 闭环与用量对账（必过门槛）**：首轮记住口令并发布 `.sid`，续轮经 `.sid` 恢复记忆并覆盖 `--effort` / `--write` / `--add-dir` 全部生效；核对两轮 `META.tokens`（本次增量）与 `META.session_tokens`（会话累计）口径无重复计费。 |
| **E11** | macOS | **官方 OAuth、冲突拦截与外置 `--profile` 路由实测（必过门槛）**：(a) 验证官方 OAuth 下剥离父环境（含 `CLAUDE_CODE_SIMPLE=1`/`CLAUDE_CODE_SKIP_PROMPT_HISTORY=1`）正常执行，且预置冲突 `settings.json` 时在发首条任务前被 `auth_route_conflict` 拦截；(b) 验证外置 `--profile` 正常执行、`cost_usd: null`、`unrecognized_model` 不误报、无密钥泄露、同端点轮换密钥可续跑、同名换端点被 `profile_fingerprint` 拦截；(c) 验收真机 `--list-models`。 |
| **E12** | macOS + WSL2 | **真实 CJK + `LC_ALL=C` 端到端**：中文目录名、中文 prompt、中文 `--steer` 与中文最终回复经真实管道与 `-o` 完整无损往返。 |

### 9.4 发布门槛（Release Gates）

相比单一覆盖率数字，须在 **Layer 1（U01–U33，含 Python 3.8 严格门禁）+ Layer 2（I01–I29）全绿** 的前提下，通过以下全部 **8 项双机真机门槛**，方可视为可交付状态：

1. **三档权限实效全覆盖**：默认 `read-only`（**E02**）、macOS Seatbelt `--write`（**E03**）、`--yolo`（**E06**）；
2. **WSL2 `socat` 启用/屏蔽双路径**：`bubblewrap + socat` 正常 `--write` 隔离实效 + 仅屏蔽 `socat` 时 fail-closed（**E04**）；
3. **Agent 环境加载与本机生态 Hook 联动**：规范/Skills/`SessionStart` + `agent-guard.sh` 委派拦截 + `claude-skill-recovery` compact 恢复（**E01**）；
4. **双版本 Soft / Hard Interrupt Steer 闭环**：macOS `2.1.335` 与 WSL2 `2.1.330` UUID 关联与哨兵核验（**E07 + E08**）；
5. **后台任务自动唤醒与 EOF 后收敛**（**E09**）；
6. **Seatbelt 与 `bwrap` 沙箱内三家防递归实拦**（**E05**）；
7. **预生成 `--session-id` + `--resume` 闭环与跨进程用量对账**（**E10**）；
8. **官方 OAuth 路由冲突拦截、外置 `--profile` 指纹与脱敏及 `--list-models`**（**E11**）。
