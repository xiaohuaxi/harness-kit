[English](README.md) | **简体中文**

# agy-quota-wakeup

AGY（Antigravity CLI）周额度重置自动检测与最小 Chat-only 唤醒工具。单文件脚本，兼容 Python 3.9+，零第三方依赖，支持 macOS 与 Linux / WSL2 / 远程 SSH 服务器。

## 背景

AGY 的周额度窗口（`gemini-weekly` 与 `3p-weekly` 两套独立池）在自然周到期或官方额外发放重置后，常常不会立即启动新一轮 7 天倒计时，而是等待该池发出首条请求后才从那一刻起算 7 天（部分自然顺延也可能已自动进入倒计时）。若重置后一直处于未激活状态，隔十几个小时才首次使用，下一轮刷新时间也会顺延十几个小时。

## 工作方式

1. **平时零消耗探测**：默认每半小时在 `:03`、`:33` 执行 `agy --output-format json -p=/usage`（0 Token、不创建会话），检查两个周额度桶；系统重启后不立即抢跑，而是自然顺延到下一个计划刻度，并由后台默认 `--min-uptime 300` 在开机前 5 分钟内自动宽限等待：
   - **已激活 / 安全跳过**：`remaining_fraction < 1`，或 `reset_time` 正处于正常倒计时（`now < reset_time < now + 7天 - 1小时`），或同组 5 小时池已耗尽，或刚跨过到期翻转瞬间（`now - 5分钟 <= reset_time <= now`，`reset_time_expired_pending`）；直接记日志退出，零消耗。
   - **未激活**：`remaining_fraction >= 1`（允许服务端补回/浮点舍入导致的小幅超 `1.0` 溢出，上限 `1.1`，仍拦截明显脏值）且 `reset_time` 为缺失/空串（`unactivated_missing_reset`）、零值哨兵（`<= 1970-01-02 UTC`，`unactivated_zero_reset`）或已过期超过 5 分钟仍未翻转（`unactivated_expired_reset`）时直接唤醒；若 `reset_time` 落在 `now + 7天 - 1小时` 及以后（兼容本地时钟偏差），则隔约 2.5 秒再做一次零消耗 `/usage` 确认其超过 1 秒抖动持续向前漂移（`unactivated_100pct`）后再发送。周池数据畸形或目标池缺失会直接报错，不再静默记为 `ok`。
2. **最小 Chat-only 唤醒（带标准非 yolo 回退）**：仅当某池未激活时，优先在空临时目录内动态写入自包含的零工具配置（`.agents/agents/quota-wakeup.md`：`tools: []`、`inheritCustomizations: false`、`excludeDefaultComponents: true`），向目标池低思考深度模型发送一条单字 `OK` 请求（Gemini 池约 370 tokens，第三方池约 820 tokens、仅占周池约 `0.004%`）；若未来某版 `agy` 在发送前拒绝自定义配置或可选参数，自动回退到最精简的标准非 yolo 命令（`agy --model <id> --output-format json -p=...`，日志记录 `mode: "standard_fallback"`，该回退模式依赖提示词约束不调工具而非 `tools: []` 硬限制），随后在最多 3 轮的有限循环内复查 `/usage` 确认 7 天倒计时已锁定。
3. **跨代与跨平台免维护**：
   - 模型 ID 从 `agy models` 动态挑选（Gemini 池按 `Hydrogen` → `Neon` → `Carbon` → 其他非 orchestrator Gemini 模型的显式家族优先级挑选，同优先级内优先低思考深度与新版本，当前即最新 `Hydrogen Low`；第三方池优先选择最新一代 `Claude Sonnet Low`），后续模型换代无需改版本号；
   - macOS 使用用户级 `~/Library/LaunchAgents`（`launchd` `StartCalendarInterval`、`RunAtLoad=false`），Linux 使用用户级 `~/.config/systemd/user/`（`systemd --user` timer `OnCalendar`，不设 `OnStartupSec` / `Persistent=true`），不触碰系统级目录或 root 权限。`install` 完成后会立即后台执行一次首跑；系统重启后不抢跑，顺延到下一个正常刻度，并配合默认 `--min-uptime 300` 兜底等待网络与本地服务就绪。

## 安全与防刷护栏

- **零工具 / 非 yolo 执行**：唤醒请求在空临时目录运行，首选 `chat_only` 模式硬禁用所有工具（`tools: []`）、规则、skills 与 MCP（回退模式仍保持非 yolo），不传 `--dangerously-skip-permissions` 或 `--sandbox`；剥离常见外部 API Key 及网关覆盖变量，不触碰用户凭据文件。
- **防重复扣费、预算退避与状态损坏保护**：超时、网络及服务端异常绝不自动重发（可能已触达服务端的异常仍执行只读 `/usage` 复核以自愈状态；确认本地拒发的错误会回滚本次预算与冷却）；按池施加 2 小时未验证冷却、连续 3 次未确认后升档为 24 小时自动重试退避（`unverified_wakeup_backoff`）及滚动 7 天最多 12 次自动唤醒硬上限（均按本机状态目录独立生效；手工 `--force` 可越过 2h/24h 冷却退避，但仍受耗尽与 7 天 12 次硬上限约束）；`state.json` 单次损坏时每 24 小时最多自动备份到 `state.json.corrupt` 并带告警继续运行，24 小时内重复损坏则立即报错停发；配合本机 `flock` 互斥锁防并发，并在 `status` 与 `logs --errors` 显式暴露非正常跳过与退避状态。

## 快速安装

依赖：Python 3.9+（纯标准库）与已登录的 `agy` CLI（`>= 1.5.8`）。

```bash
chmod +x agy-quota-wakeup
mkdir -p ~/.local/bin && cp agy-quota-wakeup ~/.local/bin/
~/.local/bin/agy-quota-wakeup install
~/.local/bin/agy-quota-wakeup status
```

> - `install` 会把当前脚本路径写入系统定时任务，请先放到 `~/.local/bin` 等固定目录再安装，避免直接从 `~/Downloads`、`~/Desktop`、`~/Documents` 等受系统隐私保护或易删目录安装。若提示 `command not found`，将 `~/.local/bin` 加入 `PATH` 或使用完整路径调用。
> - 修改参数、脚本路径、代理设置或升级脚本后，请带上原安装参数直接重跑一次 `install`，即可幂等刷新已有的 LaunchAgent / systemd 定时配置（无需先 `uninstall`；手工配置 `crontab` 的用户请在对应命令中补上 `--min-uptime 300`）。
> - 同一账号通常在一台主力设备启用即可；若需在多台设备（如 macOS + Linux）并行守护，可在一端加 `--minute-offset 18` 错开触发分钟（`:18` / `:48`）以降低碰撞概率——注意 `flock`、冷却与滚动预算均按本机独立计数，不跨机全局共享。

运行测试：

```bash
python3 test_agy_quota_wakeup.py -v
```

## 常用命令

```bash
# 查看定时任务状态、调度时间、已存代理与最近日志摘要
agy-quota-wakeup status

# 手动跑一次检查（未激活则立即唤醒；加 --dry-run 只看判定与选型不发请求）
agy-quota-wakeup run
agy-quota-wakeup run --dry-run

# 安装 / 覆盖更新定时任务（默认每半小时 :03、:33；单池可加 --pools gemini；多机并用可错开为 :18、:48）
agy-quota-wakeup install
agy-quota-wakeup install --minute-offset 18

# 卸载定时任务（移除系统定时器与 proxy.json，保留历史日志与 state.json；Linux 已开启的 linger 如需关闭可运行 loginctl disable-linger）
agy-quota-wakeup uninstall

# 查看历史日志（全部 / 仅唤醒事件 / 仅异常 / 原始 JSONL）
agy-quota-wakeup logs -n 30
agy-quota-wakeup logs --activations
agy-quota-wakeup logs --errors
agy-quota-wakeup logs --json -n 20
```

## 参数与环境变量速查

| 入口 | 参数 / 变量 | 说明 |
| --- | --- | --- |
| `install` | `--interval SECONDS` | 检查间隔秒数（默认 `1800`，即每半小时） |
| `install` | `--minute-offset 0-59` | 小时对齐刻度的分钟偏移（默认 `3` → `:03,:33`；如 `18` → `:18,:48`） |
| `install` / `run` | `--pools {all,gemini,3p}` | 指定守护的周额度池（默认 `all`） |
| `install` / `run` | `--agy-bin PATH` | 显式指定 `agy` 可执行文件路径（自定义安装位置时使用） |
| `install` | `--no-proxy` | 不继承当前 shell 代理并清除已保存的代理配置 |
| `run` | `--dry-run` / `--force` | 只检不发 / 强制对目标池发一次最小唤醒 |
| `run` | `--gemini-model` / `--3p-model` | 手动覆盖对应额度池的唤醒模型 ID |
| `run` | `--retry-delays LIST` | `/usage` 瞬态网络错误重试间隔秒数列表（默认 `5,15`） |
| `run` | `--min-uptime SECONDS` | 检测前等待系统开机时长达到该秒数（`0-3600`，默认 `0` 不等待；后台定时任务默认传 `300`） |
| 环境变量 | `AGY_QUOTA_WAKEUP_STATE_DIR` | 覆盖状态与日志目录（安装后手动跑其他子命令需保持一致） |

更多选项可运行 `agy-quota-wakeup --help` 或 `agy-quota-wakeup <subcommand> --help`。

## 网络代理与 Linux / WSL2 说明

- **代理自动继承**：`install` 时会自动捕获当前终端的 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY`（大小写均兼容；仅设 `ALL_PROXY` / `all_proxy` 时自动补齐 `HTTP(S)_PROXY` 映射），以 `0600` 权限保存在 `proxy.json` 供后台定时任务继承（运行时若当前进程已显式设置代理则优先使用现场值）。更换或关闭代理后重跑一次 `agy-quota-wakeup install`（或加 `--no-proxy` 清除已存代理）即可刷新；`install` 完成后会立即后台执行一次首跑检查。
- **Linux / WSL2 与 SSH 常驻**：本机 `systemctl --user` 可用时直接运行 `install` 即可，且会自动调用 `loginctl enable-linger` 让用户定时器在退出全部 SSH 会话后继续常驻（若受系统权限限制会打印对应 `sudo` 命令；unit 级异常可用 `journalctl --user -u agy-quota-wakeup` 排查）。若环境未启用 `systemd --user`，命令会安全退出并打印默认每半小时（`:03,:33`、含 `--min-uptime 300`）的 `crontab -e` 示例（手工添加的 `cron` 条目停用时需自行移除）。注意 `linger` 不会阻止 Windows 将空闲 WSL 实例自动关机，关机期间不触发，下次启动后将在下一个正常刻度恢复检测（并受默认 300 秒开机宽限保护），不会在开机瞬间抢跑。

## 状态与日志位置

默认位于 `~/.local/state/agy-quota-wakeup/`（可通过 `AGY_QUOTA_WAKEUP_STATE_DIR` 覆盖，长期使用时建议写入 shell `export`）：

- `wakeup.jsonl`（满 2 MiB 自动轮转为 `wakeup.jsonl.1`）：每次检查与唤醒的结构化记录
- `state.json`：各池最近一次唤醒状态（原子写）
- `proxy.json`：安装时捕获的后台代理配置（`0600` 权限，无代理时不生成）
- `wakeup.lock`：`flock` 互斥锁，防并发执行
- `launchd-stderr.log`：macOS `launchd` 未捕获标准错误兜底日志
