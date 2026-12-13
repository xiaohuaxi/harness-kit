[English](README.md) | **简体中文**

# codex-runner

面向 **Codex CLI**（`multi_agent_v2`）的轻量自定义子代理角色（`runner`），用于执行调用方指定的单条长耗时前台命令（如 `agy-run`、`claude-run`、`codex-run` 或耗时构建/测试）直至退出，并通过 Codex 原生 `wait_agent` 邮箱唤醒父会话。

## 为什么需要它

在 Codex CLI 中，后台 shell 命令结束时不会主动唤醒空闲会话，也不会打断 `wait_agent`。当父会话需要同时编排 Codex 原生 subagent（`spawn_agent`）与外部 agent CLI（或并发多路外部 CLI）时，将每路外部 CLI 交给一个 `runner` 子代理执行，就能把所有任务统一到同一个原生 `wait_agent` 事件总线上：

- **统一完成唤醒**：无论是内部 subagent 还是外部 CLI `runner`，任一路结束都会立刻唤醒 `wait_agent`；用户中途插话也能随时打断 `wait_agent`。
- **进程外直连纠偏与终止**：子代理阻塞在 `exec_command` / `write_stdin` 期间收不到父会话邮箱消息；父会话在派单时预先指定工作区外唯一的 `--session-id-file` 路径，中途插话后直接执行 `--steer <sid-file>` 或 `--cancel <sid-file>`。取消请求受理后继续等待 `runner` 退出，并依据外部执行器的退出码及 `cleanup_complete` 确认进程组回收结果。
- **与模型版本解耦**：`runner.toml` 有意不写死 `model`，只锁定 `model_reasoning_effort = "low"`。父会话以 `fork_turns="none"` 派发并从当前可用模型目录选用支持 `low` 的轻量模型，模型换代零修改。
- **极简上下文开销**：关闭用不到的 `apps`、`plugins`、`memory_tool`、`request_permissions_tool` 与自动 skill 说明，仅保留命令执行能力。

## 快速安装

环境要求：启用 `multi_agent_v2` 且支持自定义角色发现（`${CODEX_HOME:-$HOME/.codex}/agents/*.toml`）的 Codex CLI。

将 `runner.toml` 复制为**普通实体文件**放到 Codex 角色目录（**切勿建软链**——Codex 在 `spawn_agent` 运行时以 `O_NOFOLLOW` 打开角色文件，软链虽能通过 `codex debug prompt-input` 发现，但运行时会被拒并报 `agent type is currently not available`；安装前先检查，不覆盖已有同名文件）：

```bash
CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
mkdir -p "$CODEX_DIR/agents"
if [ -e "$CODEX_DIR/agents/runner.toml" ] || [ -L "$CODEX_DIR/agents/runner.toml" ]; then
  echo "Refusing to overwrite existing $CODEX_DIR/agents/runner.toml" >&2
  exit 1
fi
cp agents/codex-runner/runner.toml "$CODEX_DIR/agents/runner.toml"
```

### 验证安装

运行 `codex debug prompt-input`，确认 `spawn_agent` 已暴露 `agent_type` 且列表中包含 `runner`，同时无启动警告：

```bash
codex debug prompt-input | grep -F "runner"
```

> 说明：只要安装了任意自定义角色文件，Codex 就会在 `spawn_agent` 中暴露 `agent_type` 参数并同时列出内置角色（`default`、`explorer`、`worker`）。日常派单不传 `agent_type` 时仍默认走 `default`。

## 父会话配合方式

| 意图 | 父会话动作 |
| --- | --- |
| 启动外部 CLI | `spawn_agent(agent_type="runner", fork_turns="none", model="<轻量模型>", task_name="...", message="运行以下命令：...")`，命令自带工作区外唯一的 `--session-id-file` 和 `-o` 路径 |
| 统一等待内外混跑任务 | 调 `wait_agent`（长超时，如 `600000` ms） |
| 中途纠偏外部 CLI | 用户插话唤醒 `wait_agent` 后，由父会话直接跑 `<runner>.py --steer /tmp/<unique>.sid "..."`，随后继续 `wait_agent` |
| 中途终止外部 CLI | 由父会话直接跑 `<runner>.py --cancel /tmp/<unique>.sid`，再等 `runner` 汇报退出（不要单靠 `interrupt_agent`——中断子代理不会杀掉已转入后台的 `unified_exec` 子进程） |
| 事后续聊 | 经 `runner` 发新一轮 `--resume /tmp/<unique>.sid "..."` |

> **只读快照防冲突**：委派启用工作区零改动快照核查的外部 runner（如 `agy-run`、`claude-run`）处于 `read-only` 模式时，在其全部退出前，父会话和其他并行子代理不要改写同一工作区，否则跑后快照会误报工作区被修改；确需并发修改请使用独立 git worktree。
>
> **单路直跑与回退方案**：仅跑单路外部命令且无需与内部 subagent 混等 `wait_agent` 时，可直接在父会话运行（`exec_command` + `write_stdin`）。需要并发混等但宿主未暴露 `agent_type` 或未安装 `runner.toml` 时，回退为普通 `spawn_agent`（显式传 `fork_turns="none"`、轻量模型与低 `reasoning_effort`，并附带相同等待约束）。

## 卸载

删除 `${CODEX_HOME:-$HOME/.codex}/agents/runner.toml` 即可。

## 运行测试

```bash
python3 -m unittest discover -s agents/codex-runner -v
```
