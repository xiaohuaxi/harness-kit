# codex-run 设计与实现说明

> 本文面向维护 `codex-run` 的开发者与 Agent，说明状态机、并发互斥与安全边界。日常调用只读 [`SKILL.md`](SKILL.md)，勿加载本文。

## 1. 为什么采用单进程前台阻塞 + `codex app-server --stdio`

1. 不用 `codex exec`：`codex exec` 不暴露内部 `spawn_agent` 生命周期事件（根线程未 `wait_agent` 早退时外部无法感知悬空子任务），且不支持运行中注入 `turn/steer`。
2. 不用常驻 Daemon：agy、Claude Code 与 Codex 均支持长命令后台等待并在进程退出时唤醒调用方。一次 `codex_run.py` 对应一个前台阻塞进程，内建 `codex app-server --stdio` 会话组，待当前 turn（含未显式 `wait_agent` 的子/孙 agent）完全收敛后退出，无轮询也无孤儿守护进程。

## 2. JSON-RPC 生命周期与非交互防挂死

`run_codex_app_server()` 通过单线程队列 `event_q` 汇聚 `stdout`、`stderr`、超时与本地 socket `steer` 事件：

1. `initialize`（`id=1`）：通过 `optOutNotificationMethods` 屏蔽 `agentMessage/delta` 与 reasoning delta 等高频流式通知，仅收结构化生命周期与完整 `item/completed` 事件。
2. `initialized` -> `thread/start` 或 `thread/resume`（`id=2`）：拿到响应后强校验 `root_tid`（`--resume` 要求返回 UUID 严格等于请求 UUID）、记录有效 `model`/`reasoningEffort` 并启动 `SteerServer`（构造成功后才交接 `pre_lock_fd`），再发首轮 `turn/start`。新会话就绪时写入初始 `threads/<tid>.json`；`--resume` 推迟至主流程收敛且回复非空后走事务性提交点：若指定 `-o`，先在同目录暂存并备份既有目标（普通文件硬链/拷贝备份或记录旧软链）后原子 `os.replace` 替换 `-o`，再备份旧元数据并调用不吞异常的 `save_thread_meta()` 原子写入权威 `threads/<tid>.json`；任一步失败均自动回滚已替换的 `-o` 与元数据并抛出 `CodexRunError` 返回 `1`（避免降权续跑写元数据失败却报 `0` 或升权续跑写 `-o` 失败却污染元数据）。提交点完成后先写 `stdout`，再输出唯一一条终态 `CODEX_RUN_META` 并返回 `0`（若 `stdout` 写入失败则在捕获后输出单条失败 `CODEX_RUN_META` 并标明 `-o` 交付状态，绝不输出两条冲突 META）。
3. 外置 `--profile <name>` 加载机制：因 `codex-cli 0.173+` 的 `codex app-server` 拒绝顶层 `--profile` CLI 标志，`codex_run.py` 在启动与 `--list-models --profile` 共用同一解析路径读取 `$CODEX_HOME/<name>.config.toml`（统一使用同级 vendored `py_zerokit.toml` / `tomli` 解析器，在 Python 3.9+ 各版本行为一致，拒绝重复键、重复 `[table]` 及非法修改内联表），在 `thread/start` 与 `thread/resume` 的 JSON-RPC 参数中注入 `config`（展开相对/`~` `model_catalog_json`、叠加显式 `-m`/`-e` 与安全不变量）与 `modelProvider`，同时在 CLI 保留 `--strict-config` 校验未知键。注入前拒绝与强制安全配置冲突的带点顶层字面键（如 `"shell_environment_policy.*"`、`"tools.*"`、`"allow_login_shell.*"` 等，防 Codex RPC 按 `.` 拆路径覆盖），并对 `shell_environment_policy` 折叠 `filters`、强制 `ignore_default_excludes=false` / `experimental_use_profile=false`、清理 `set` 中的敏感变量与启动劫持变量并强制注入 `CODEX_RUN_ACTIVE="1"`、在非空 `include_only` 中保留 `CODEX_RUN_ACTIVE`，确保任意 `inherit`/`set`/`include_only` 组合下宿主最终交给子 shell 的环境均保持防嵌套与敏感变量隔离。
4. 双重非交互防挂死：
   - CLI 固定传 `-a never` 与 `-c tools.experimental_request_user_input.enabled=false`；
   - 若服务端仍发来任何 `ServerRequest`（同时含 `id` 与 `method`），立即回 JSON-RPC `-32601` 错误，防 `app-server` 阻塞等待。

## 3. 子 Agent 排空、自动续跑与竞态收敛

内部 `spawn_agent` 派出的子/孙线程共享同一 `app-server` 事件流（`params.threadId != root_tid`）。`active_subagent_threads` 在收到子线程 `turn/started` 时加入，在 `turn/completed`、`thread/closed` 或 `thread/status/changed`（`idle` / `notLoaded` / `systemError`）时移除。

根线程收到 `turn/completed`（`status == "completed"`）时走四路判据：

1. 仍有活跃子/孙且 `auto_continues < MAX_AUTO_CONTINUES (3)`：置 `waiting_for_sub_drain = True`，静默等 `active_subagent_threads` 全部归零后，合并期间排队的 `queued_steer_texts`，向根线程发 1 次带 `AUTO_CONTINUE_PROMPT` 的 `turn/start`（`auto_continues += 1`）。
2. 无活跃子/孙，但 `queued_steer_texts` 非空且未达上限：处理 `--steer` 与 `turn/completed` 撞车的边界竞态，立即触发一次自动续跑送达调用方补充指令，防丢消息。
3. 仍有活跃子/孙但已达 `MAX_AUTO_CONTINUES (3)`：终止进程组并以退出码 `1` 报错，兼顾防死循环与防半截结果误判成功。
4. 无活跃子/孙且无排队 steer：置 `completed_cleanly = True` 正常退出（`0`）；仅发布最后一轮 `current_turn_messages`（自动续跑空回复时绝不回吐被取代的旧轮草稿，也不覆写既有 `-o` 文件）；若 `auto_continues > 0`，在 `stdout`/`stderr`/`-o` 末尾附早退提示供调用方向用户披露。

## 4. 实时纠偏（`--steer`）、优雅取消（`--cancel`）与并发互斥锁

- 本地 Unix Socket 与路径回退：`SteerServer` 默认监听 `<state_dir>/active/<thread_id>.sock` 并在同名 `.json` 记录实际 `socket_path`，采用有界并发 worker 线程（`Semaphore(16)`）避免阻塞中的 `--steer` 堵住 `--cancel`。服务端绑定前先经 `os.lstat()` 核验 `active` 及回退目录为当前 UID 拥有的真实非软链目录后再收紧 `0700`，清理旧路径前仅删除当前 UID 属主的 `S_ISSOCK`（遇普通文件、软链或异属主路径直接报错拒绝 `unlink`）。因 macOS `SUN_LEN` 限 104B（Linux 108B），当路径按 `os.fsencode()` 超过 95 字节或 `bind()` 返回 `EOPNOTSUPP`/`EINVAL` 等文件系统不支持错误时，自动回退至 `/tmp/codex-run-<uid>/<state_hash8>-<thread_id>.sock`（按规范状态根 SHA-256 前 8 位隔离不同状态根的同 UUID 并发）。`--steer` 与 `--cancel` 客户端在 `connect()` 前核验元数据 `socket_path` 精确匹配当前 `state_root` 与 `thread_id` 允许的首选或回退端点（防同目录另一会话串线）、父目录非软链/属主匹配/`0700`、目标文件为当前 UID 拥有的 `S_ISSOCK` 且非软链；当传入尚不存在的文件路径时，先在 `min(3s, 剩余超时)` 内短等 `.sid` 文件落盘再报错。
- 优雅取消（`--cancel`）与终态互斥：`SteerServer` 通过单锁三态机（`active` / `cancelling` / `finishing`）实现取消与正常收尾原子互斥。受理 `{"action": "cancel"}` 时立即回执 `{"ok": true, "action": "cancel", "state": "cancelling" | "already_cancelling", ...}`（已进入 `finishing` 则回 `{"ok": false, "action": "cancel", "state": "already_finishing", ...}`）；客户端按统一契约返回退出码（`0` 受理、`1` 控制/安全/防嵌套/发包后回执超时结果未知、`2` 参数冲突、`3` 无活跃运行含 `already_finishing` 并向 `stdout` 保留结构化 JSON/缺失 socket/短等后仍缺 `.sid`、`124` 发包前超时，且不输出会话 META）。主进程收到取消事件后不发同步 `turn/interrupt`，立即中止自动续跑与子 Agent 排空，直接回收 `codex app-server` 进程组（`SIGTERM` -> `SIGKILL`），绝不覆写 `-o`，保留初始 `threads/<tid>.json` 供后续 `--resume`，并输出 `CODEX_RUN_META`（`status: "cancelled"`）：确认进程组清零后以 `cleanup_complete: true`、`reason: "cancelled_by_request"` 退出 `143`（未确认清零时跳过可能阻塞的读者管道 `.close()` 避免死锁，以 `cleanup_complete: false`、`reason: "process_group_cleanup_failed"` 退出 `1`）。
- 三态投递、延迟认领与超时语义：首轮 `turn/started` 前到达的请求暂存 `pending_live_steers` 且保持未认领（`claimed=False`），仅在真正发出 `turn/steer` RPC（或记入 `queued_steer_texts`）那一刻原子执行 `try_claim()`；排空等待期间直接入 `queued_steer_texts` 随自动续跑一并注入。客户端随请求传递剩余 `timeout`，服务端按 `min(4.5s, 客户端预算)` 协同等待：若超时时尚未认领则原子置 `abandoned=True` 并返回明确取消响应（杜绝鬼影执行）；若已认领发往上游后仍超时（或客户端在发包后 `recv` 超时），显式标注投递状态未知（`status: "unknown"`），提示调用方核实活跃会话后再决定是否重试。
- 独占文件锁（防并发 `--resume`）：`<state_dir>/active/<thread_id>.lock` 用 `flock(LOCK_EX | LOCK_NB)` 互斥。`--resume` 获取 `pre_lock_fd` 后与临时 `ZDOTDIR` 同处单一外层 `try/finally` 保护，`SteerServer` 构造完成后才交接释放外层 fd 引用；`finally` 严格保证先停进程组（`stop_process_group`），再关 socket、安全清理本次绑定的 `.sock`/`.json` 并解锁，且永不 `unlink` `.lock` 文件以规避 POSIX `flock + unlink` 换 inode 竞态。

## 5. 进程组回收、隔离与脱敏

- 会话组与 Watchdog：`Popen(..., start_new_session=True)` 使 `pgid == proc.pid`；`stop_process_group()` 对整个进程组发 `SIGTERM`（2s）-> `SIGKILL`（2s），主进程提前退出仍能清干净孙进程；独立 `threading.Timer` 超时主动杀组返回 `124`；`finally` 清理阶段临时屏蔽二次 `SIGINT`/`SIGTERM`，防止清理中途被打断导致子进程组、socket 或 `ZDOTDIR` 泄漏。
- 异常退出防误报：仅根线程完成且无悬空子任务才置 `completed_cleanly = True`；中途崩溃（EOF）即使已有中间消息也必返退出码 `1`。
- 环境隔离、二进制定位、UTF-8 与三家统一防嵌套：使用一次性空 `ZDOTDIR`、禁 login shell、通过 `shell_environment_policy` 过滤敏感变量并强制注入 `CODEX_RUN_ACTIVE="1"`，输出经 `sanitize()` 脱敏；`normalize_path_env()` 在启动前基于 `startup_cwd` 将 `PATH` 中的相对项与空项全部展开为规范绝对路径并同时用于 `find_codex_binary()` 与子进程环境，确保 `#!/usr/bin/env python3` 类入口在切换 `-C` 后也不会解析到目标仓库内的诱饵解释器；子进程管道与 CLI I/O 显式使用 UTF-8，确保 `LC_ALL=C PYTHONUTF8=0` 下中文全链路安全；统一检测 `CLAUDE_RUN_ACTIVE`、`CODEX_RUN_ACTIVE`、`AGY_RUN_ACTIVE` 任一真值（排除空串/`0`/`false`/`no`/`off`）并覆盖启动、`--resume`、`--steer` 与 `--cancel`；`--profile deepseek` 额外注入 `DEEPSEEK_GUARD` 禁用内置 `spawn_agent`（规避外置 provider 子消息丢明文及全历史 fork 递归重放缺陷）。

## 6. CLI 互斥校验与模型查询（`--list-models`）

- 校验顺序与策略熔断：`main()` 先执行全部静态互斥与范围校验（违规统一返回退出码 `2`）：禁止位置参数 `task` 与 `--prompt-file` 混用、禁止 `--resume`/`--steer`/`--cancel` 混用、禁止 `-s`/`--write`/`--yolo` 混用、校验 `--timeout` 有限且为正、`--list-models` 仅允许配合 `--profile`、`--steer` 与 `--cancel` 拒绝会话配置参数（`--cancel` 亦拒绝 `task` 与 `--prompt-file`）；静态校验通过后，仅合法独立的 `--list-models` 豁免三家防嵌套并直接返回，其余路径（含 `--steer` 与 `--cancel`）立即运行 `validate_not_nested()`；无 `task` 且无 `--prompt-file` 且 `stdin` 为 TTY 时快速失败（退出码 `1`）。执行路径接入同级 `_vendor/policy_guard.py`，在 `CODEX_RUN_META` 透传脱敏有界 `raw_error`（按紧凑 UTF-8 JSON 编码 `<= 2048 B`）：遇本地分通道熔断开启（`openai-main` / `codex-profile-<name>`）或 `threads/<tid>.json` 已标记受损会话的 `--resume` 时直接本地短路返回 `86`（不启动子进程）；运行中遇新上游策略阻断时立即终止进程组、在 `threads/<tid>.json` 写入持久污点标记（`.sid` 文件仅存会话 ID）、记录通道熔断并以退出码 `86` 退出。`policy_guard clear` 仅解除通道冷却/熔断，不清除既有受损会话的元数据标记。
- 无 `--profile` 时：复用 `load_model_catalog()` 读取 `$CODEX_HOME/models_cache.json` 中 `visibility == "list"` 的条目，仅输出 `<slug>` 与支持的 `effort`，过滤 `instructions_template` 等长字段；缺失或无可见条目时返回非零并提示刷新缓存或省略 `-m` / 传全名。
- 带 `--profile` 时：复用 `validate_profile()` 与 `parse_profile_config()` 校验并完整解析 `$CODEX_HOME/<name>.config.toml`（与实际启动路径共用同一 `py_zerokit.toml` 解析器，重复键或重复表均报错），读取 `model`、`model_reasoning_effort` 与 `model_catalog_json`（支持基于 `env["HOME"]` 的 `~` 展开与相对 profile 目录解析）。若配置了 `model_catalog_json` 但文件缺失、损坏或无有效条目，直接报错返回非零，不回退到普通 GPT 缓存。
