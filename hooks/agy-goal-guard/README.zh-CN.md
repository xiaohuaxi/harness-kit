[English](README.md) | **简体中文**

# agy-goal-guard

面向 **Antigravity CLI（`agy`）** 内置 `/goal` 续跑机制的 fail-open `PreInvocation` 伴生保护钩子。单文件脚本，仅依赖 Python 3.9+ 标准库，零外部依赖。

> **支持范围**：已在 **Antigravity CLI（`agy`）`1.5.30`** 上实测验证。脚本通过匹配 `transcript.jsonl` 中内置 `/goal` stop hook 的固定头部模板工作；若未来官方版本更改该文案，脚本会安静 fail-open 返回 `{}`，不阻塞正常会话。

## 设计初衷（面向当前 `agy` `/goal` 缺口的轻量外部补丁）

可以把 `agy-goal-guard` 看作给当前版本 `agy`（实测 `1.5.30`）内置 `/goal` 机制打的一层无侵入外部补丁，用来解决三个已实测确认的具体问题：

- **绕开原生 10 次硬停导致的“僵尸目标”复活 bug**：实测在 `agy 1.5.30` 中，发散任务跑满单回合内置 10 次续跑封顶后会戛然而止——**既不会让模型总结阶段性结果，也不会关闭活跃的 `/goal` 状态**。下一回合用户哪怕只发一句完全无关的普通消息（如 `"HI"`），残留的旧目标也会立刻复活再拖着跑 10 次。本脚本默认将上限设为 **`8`**（第 8 次优雅收口、第 9 次硬熔断），刚好抢在原生 10 次之前介入，让模型体面总结并主动关闭目标。
- **绕过 `Continuation: #1` 不递增缺陷，并为未来上限放开提前兜底**：内置 `/goal` 每次拦截都固定打印 `Continuation: #1`（不递增），导致靠提示词或规范约定“第 N 次收口”完全失效；同时官方文档标明 `/goal` 设计上无迭代上限，未来若官方取消或调高 10 次底层保险丝，本脚本仍能提供可控上限。
- **零口述负担、兼容官方升级**：特别适合语音输入场景——照常说 `/goal ...` 即可，无需每次补充续跑规则或念出英文标记名；且不替换内置 `/goal` stop hook，官方后续对 `/goal` 的改进可无缝沿用。
- **fail-open 预算保护**：与 `agy-agent-depth-guard` 这类安全围栏（fail-closed）不同，本脚本定位为预算保护；任何 I/O、JSON 或格式异常都会安静返回 `{}` 并以退出码 `0` 结束，绝不弄坏正常对话。

## 工作原理

`agy-goal-guard` 挂在 `PreInvocation` 上，恰好运行在内置 `/goal` stop hook 将续跑 `SYSTEM_MESSAGE` 写入 `transcript.jsonl` 之后、下一轮模型调用之前：

1. **有界快路径**：以 `fstat` 锁定初始文件大小并从文件尾分块反向扫描（单行上限 4 MiB、累计反扫上限 16 MiB）。若最后一个非 `PreInvocation-SDK` 步骤不是经校验的内置 `/goal` 拦截消息（要求 `type == "SYSTEM_MESSAGE"`、`source == "SYSTEM"` 且命中锚定的内置 `/goal` 头部模板），立刻返回 `{}`。普通对话、工具调用循环、自定义 `Stop` hook 和 subagent 均零注入、零影响。
2. **跨上下文压缩与 `/rewind` 按回合精准计数**：反向扫描至最近一条显式用户输入（`USER_INPUT` + `source == "USER_EXPLICIT"`），统计本回合内置 `/goal` 拦截次数。位于续跑之间的 `CHECKPOINT` 自动压缩摘要与后台任务/子 agent 唤醒不会重置计数（若 `CHECKPOINT` 恰好位于文件尾则直接放行 `{}`；手动 `/compact` 若记为显式 `USER_EXPLICIT` 则作为新回合边界）。遇到 `/rewind` 追加的低编号分支时，自动跳过被覆盖的废弃分支并保留回退点之前的有效计数与标记。
3. **两段式保护（默认 `N = 8`）**：
   - **第 1 段——优雅收口（本回合拦截次数 `>= N` 且尚未发过软收口标记）**：注入一条简短 `systemMessage`（带 `<!-- agy-goal-guard:v1 soft -->` 标记，正文不含字面 HTML 结束注释标记），指示模型停止开新活，用用户语言总结已完成结果与剩余阻塞点，并在末行输出对应完成或取消标记以干净关闭目标。默认 `N = 8` 时，前 7 次续跑自由推进，第 8 次作为收口轮（抢在 `agy 1.5.30` 原生 10 次硬停前体面结束）。
   - **第 2 段——硬熔断兜底（发过软收口后本回合又被内置 `/goal` 拦截）**：若模型无视收口指令（或软提醒刚好被自动压缩挤出窗口）并再次触发拦截（默认在第 9 次），脚本在调用模型前返回 `terminationBehavior: "terminate"` 与用户可见的 `errorMessage` 瞬间刹停，避免继续烧额度。
4. **残留目标识别**：硬熔断退出时模型未输出完成/取消标记，旧 `/goal` 仍会保持活跃。若用户下一轮发了明确的普通消息（非新 `/goal`，即便中间先执行了裸 `/compact`）却在第 1 次续跑被旧目标拉住，脚本在回合边界前最多回看 16 个活跃步，检测到上一回合末尾的 `hard` 标记后会注入轻量提示：若用户最新消息明确要求继续原目标或开启了新 `/goal` 则正常推进，否则输出取消标记把残留目标关掉（当 `N = 1` 时，该残留指引会并入 `soft` 软收口消息，确保下一次拦截仍可硬熔断）。

## 快速安装

依赖：Python 3.9+（纯标准库）及支持 `PreInvocation` hook 的 Antigravity CLI（`agy`）。

1. 复制脚本到 `agy` hooks 目录并赋予可执行权限：

```bash
mkdir -p ~/.gemini/config/hooks
cp hooks/agy-goal-guard/agy-goal-guard.py ~/.gemini/config/hooks/agy-goal-guard.py
chmod +x ~/.gemini/config/hooks/agy-goal-guard.py
```

2. 将以下独立 hook 条目合并进 `~/.gemini/config/hooks.json`（macOS / Linux）：

```json
{
  "agy-goal-guard": {
    "PreInvocation": [
      {
        "type": "command",
        "command": "python3 ~/.gemini/config/hooks/agy-goal-guard.py",
        "timeout": 5
      }
    ]
  }
}
```

> **Windows 说明**：请将 `~` 展开为绝对路径并改用对应 Python 启动器（例如 `py -3 "C:\Users\<你>\.gemini\config\hooks\agy-goal-guard.py"`）；Windows 原生环境尚未做实机验证。

> **按配置单独改上限（macOS / Linux）**（无需改全局 shell 环境）：
> `"command": "AGY_GOAL_GUARD_MAX_CONTINUATIONS=3 python3 ~/.gemini/config/hooks/agy-goal-guard.py"`

## 环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `AGY_GOAL_GUARD_MAX_CONTINUATIONS` | `8` | 单次用户回合内允许的内置 `/goal` 续跑上限（第 `1..N-1` 次放行，第 `N` 次注入优雅收口，软收口后若再拦截则硬熔断）。默认设为 `8`，使第 8 次软收口与第 9 次硬熔断均卡在 `agy 1.5.30` 原生 10 次封顶之前。设为 `0` 可关闭本保护、恢复原生 `/goal` 行为。非法值（负数、非整数、含空白等）会向 `stderr` 打印警告并回退默认值 `8`，避免拼错环境变量导致保护静默失效。 |

## 使用注意与边界

- **限制的是 stop hook 续跑次数，不是工具调用次数**：单次续跑内仍可执行多轮工具调用或等待后台任务。如需更紧的预算（如 `5`）或在 `agy 1.5.30` 下给到最大余量（`9`），按需调整 `AGY_GOAL_GUARD_MAX_CONTINUATIONS` 即可。
- **与原生 10 次封顶的关系**：在 `agy` `1.5.30` 中，系统自身单回合最多续跑 10 次且停下时不关闭活跃目标。若设 `N >= 10`，系统会在触发本地硬熔断之前先停下（既无法写入 `hard` 标记供下一轮残留识别，在 `N > 10` 时甚至不会触达软收口）。
- **无头模式（`agy -p`）调用方**：触发第 2 段硬熔断时，`agy -p` 会以非零状态码退出。外层自动化脚本不要见非零就盲目重跑，以免绕过单回合预算保护。
- **离线压缩（`agy conversations compact`）**：脚本只读取当前 `transcriptPath` 中的可见历史，不追读备份文件；若离线压缩裁剪了旧步骤，只会保守少算并安全放行。

## 运行测试

```bash
python3 hooks/agy-goal-guard/test_agy_goal_guard.py -v
```
