# 从原始 Bridge 到 Codex ChatGPT Bridge v2：设计、实现、问题定位与修复记录

> 文档状态：基于 2026-08-29 本机只读取证完成。本文是面向维护者的工程演进与 incident record，不是安装说明、README 或逐日 changelog。

## 目录

1. [证据方法与边界](#1-证据方法与边界)
2. [v1 基线：原始 Bridge 做了什么](#2-v1-基线原始-bridge-做了什么)
3. [为什么需要 v2](#3-为什么需要-v2)
4. [模型选择 v2](#4-模型选择-v2)
5. [MCP schema stale 事件](#5-mcp-schema-stale-事件)
6. [Windows multiline prompt transport 事件](#6-windows-multiline-prompt-transport-事件)
7. [第一次真实模型选择 E2E](#7-第一次真实模型选择-e2e)
8. [HTTP 500/502 与 Bridge runtime identity 事件](#8-http-500502-与-bridge-runtime-identity-事件)
9. [长任务 timeout 与 session lifecycle 事件](#9-长任务-timeout-与-session-lifecycle-事件)
10. [最终 background lifecycle 设计](#10-最终-background-lifecycle-设计)
11. [Idempotency](#11-idempotency)
12. [Session store 的并发与崩溃一致性](#12-session-store-的并发与崩溃一致性)
13. [Model provenance 的最终证据模型](#13-model-provenance-的最终证据模型)
14. [ChatGPT production-path background E2E](#14-chatgpt-production-path-background-e2e)
15. [安全边界与本次审计发现的配置差异](#15-安全边界与本次审计发现的配置差异)
16. [测试演进](#16-测试演进)
17. [最终架构与职责](#17-最终架构与职责)
18. [已解决、可观测性增强与仍未知事项](#18-已解决可观测性增强与仍未知事项)
19. [维护者排障顺序](#19-维护者排障顺序)
20. [工程经验与设计原则](#20-工程经验与设计原则)

## 1. 证据方法与边界

本文把证据分成四类：

- **代码证据**：Git `HEAD=c022afd` 中的 v1 实现、当前工作树中的 v2 实现及其 diff。
- **自动化证据**：`tests/` 中的 model selection、prompt transport、lifecycle、idempotency、process ownership、session store 和 security 测试。
- **运行态证据**：`codex_sessions.json`、Codex rollout JSONL、Bridge/Tunnel 日志、CC Switch 只读 SQLite 记录。
- **验收记录**：此前审计任务保存在本机 Codex rollout 中的命令结果和最终报告。

结论强度遵循以下规则：代码说明“实现打算如何工作”；测试说明“被保护的契约”；session/rollout/log 说明“某次运行实际发生了什么”；仅由调用方报告、而本地没有原始字段的事实会明确标注。

本次无法从当前证据精确恢复的内容包括：

- 当时 ChatGPT App 所持旧 schema 的完整原始 JSON 和 SHA-256；
- OpenAI 平台内部为何保留旧 schema snapshot，以及 refresh 的内部传播时刻；
- background production E2E 首次响应的原始客户端计时文件；约 `8.63 s` 来自验收侧记录；
- provider 返回但被 Codex 丢弃的最终 model 字段——当前 rollout、CLI JSONL 和本地 store 均没有该字段；
- OpenAI 后端的物理执行模型；
- 第一次三模式 E2E 的完整目录级 pre/post 文件快照；记录只证明调用为 `read_only`，并保留了成功结果。

## 2. v1 基线：原始 Bridge 做了什么

本文以 Git `HEAD=c022afd` 作为可复现的 v1 基线。原始链路已经成立：

```text
ChatGPT
  -> OpenAI Secure MCP Tunnel
  -> 本机 Bridge /mcp/<redacted>
  -> codex_delegate
  -> codex exec / codex exec resume
  -> Codex
```

### 2.1 已有的安全边界

v1 已有的不是“无限本地代理”，而是一层安全网关：

- `trust_mode` 支持 `restricted` 与 `full_delegate`；
- `tool_profile` 支持 `full` 与 `delegate`；
- `restricted` 下必须命中 path Grant，并逐项检查 `read/write/execute`；
- sensitive-looking path 在 restricted 下继续被拒绝；
- `permission_level` 决定默认 Codex sandbox，上调 sandbox 超过 permission level 会被拒绝；
- subprocess 使用 argv list 与 `create_subprocess_exec()`，没有 `shell=True`。

因此 v2 的目标不是重写授权模型，而是在同一授权边界内提高模型选择、传输可靠性、生命周期和可观测性。

### 2.2 原始 delegation 与 persistent session

v1 的 `_build_delegate_prompt()` 已能把 permission、target paths、expected result 和完整 Task 组成 delegated prompt。`codex_delegate()` 在没有 `bridge_session_id` 时调用 `codex_session_start()`，有 ID 时调用 `codex_session_continue()`。

但 v1 有四个关键限制：

| 能力 | v1 行为 |
|---|---|
| 模型选择 | 没有 `default/auto/manual`，没有 model/reasoning policy |
| 执行模式 | 只有同步等待，没有 background |
| prompt transport | 完整 prompt 作为 `codex exec ... <prompt>` 或 `resume ... <prompt>` 的 positional argv |
| session 可见性 | `_run_codex_command()` 完成后才生成 `bridge_session_id` 并 `upsert()` |

v1 的 `_run_codex_command()` 用 `await asyncio.wait_for(process.communicate(), timeout=wait_timeout_s)` 包住完整 subprocess 生命周期。超时后调用 `process.kill()`，读取剩余 pipe，删除 output 临时文件并抛错。`thread.started` 只有在 stdout 全部返回后才解析。换言之，运行中没有可查询 session，也没有增量 stdout/stderr。

## 3. 为什么需要 v2

目标职责被固定为：

```text
ChatGPT = Planner + Model Router + Reviewer
Bridge  = Capability Metadata + Policy Validation + Secure Transport
Codex   = Executor
```

核心原则是：**Planner owns decisions; Bridge owns invariants.**

Planner 应决定使用默认模型、自动路由结果还是用户手选模型；Bridge 只验证请求是否符合已声明 policy，不能根据 task complexity 再做一次模型分类，也不能 silent fallback、silent switch 或 silent restart。由此需要：

- 显式 `default/auto/manual`；
- 显式 `reasoning_effort`；
- `requested` 与真实运行证据分层；
- capability、availability、routing hint 各自携带 provenance；
- persistent start 和 continue 的能力边界清楚；
- 长任务不再被一次同步 RPC 的寿命决定。

## 4. 模型选择 v2

### 4.1 三种模式

| mode | 决策者 | 合法输入 | Bridge 行为 |
|---|---|---|---|
| `default` | Codex 当前默认配置 | `model=null`、`reasoning_effort=null` | 不发送任何 model/reasoning override |
| `manual` | 用户，经 ChatGPT 传入 | `model` 必填，effort 可选 | 精确验证并原样传递，不 canonicalize alias |
| `auto` | ChatGPT Planner | `model` 与 effort 都必填 | 验证 Planner 已完成的选择，不再路由 |

非法组合在 spawn 前 fail closed。`allowed_models=[]` 表示只允许 default，而不是 allow all。配置错误、重复 capability、unknown model、unsupported effort 或 allowed/capability 矛盾都不能通过“修复输入”继续运行。

model 通过独立 argv `--model <exact-id>` 传递；reasoning 通过独立 argv `--config model_reasoning_effort="<effort>"` 传递。default 不发送 override，是为了保持旧调用语义，而不是猜测当前默认值。

### 4.2 metadata 不是一个布尔值

下列字段不能互相替代：

```text
allowed
!= verified_available
!= requested
!= local_resolved
!= provider_reported
!= effective
```

- `allowed`：Bridge policy 是否允许请求；来源是 config。
- `verified_available`：当前账号/运行时是否有可靠 availability 证据；没有则为 `unknown`。
- `requested`：Planner/用户请求给 Bridge 的 model 与 effort。
- `local_resolved`：Codex rollout 的 `turn_context.payload.model/effort`。
- `provider_reported`：只有 provider 的结构化响应证据才可填写。
- `effective`：只有足以确认实际执行模型的证据才可填写；否则 null/`unknown`。

`routing_hint_source`、`capability_source`、`availability_source` 分开保存，避免“在允许列表中”被错误解释为“账号已验证可用”。

### 4.3 persistent session

新 session start 支持 model 和 reasoning override。continue/resume 不暴露这两个 override：CLI help 在语法上接受 resume flags，不等于运行时可靠切换；当前没有足够证据证明 resume 后 effective state 一定改变。需要换模型时必须显式创建新 session，Bridge 不自动替换旧 session。

## 5. MCP schema stale 事件

### 现象

本地 `tools/list` 已出现 `model_mode`、`model`、`reasoning_effort`，loopback/Tunnel endpoint 也返回新 schema，但既有 ChatGPT 会话仍按旧 schema 调用，无法发送新字段。

### 为什么容易误判

最直觉的判断是“新 Bridge 没部署成功”。但这解释不了本地 endpoint 和 Tunnel endpoint 都能列出新字段。

### 取证

- Git v1 schema 的 `codex_delegate` 没有三个模型字段；当前 `_codex_tool_definitions()` 明确包含它们。
- 后续真实 session store 中出现 `model_mode=manual/auto` 及 Luna/low，证明 ChatGPT 最终能通过 MCP 发送这些字段。
- 后续 production E2E 又实际发送了 `execution_mode` 和 `idempotency_key`。
- 历史实施记录明确记录 connector tool schema 曾在 Bridge 更新前被缓存，并要求对同一 App/Tunnel 做 refresh/rescan。

### 根因与修复

证据排除了 Bridge 部署失败，剩余边界是 ChatGPT App/会话侧 schema snapshot stale。通过刷新或重新创建指向**同一 Tunnel** 的 App，客户端重新获取 schema；不需要重建 Tunnel、换 ID 或改认证。

无法从当前证据精确恢复旧/新 schema 的完整 canonical SHA-256，因此本文不编造 hash。可恢复的确定字段差异是：v1 没有模型字段和 lifecycle 字段，v2 增加 `model_mode/model/reasoning_effort/execution_mode/idempotency_key`。

**经验：本地 MCP schema 正确，不等于当前 ChatGPT 会话已经刷新 schema。**

## 6. Windows multiline prompt transport 事件

### 现象

两个真实失败 session 的 `returncode=0`，但最终消息分别是：

```text
Ready. Please provide the specific task you want me to execute,
including any relevant files, commands, or success criteria.
```

```text
Ready for the delegated task.
Please provide the specific files, changes, or commands you want me to handle.
```

与此同时，session store 中的 `last_prompt` 长度分别为 513 和 509 字符，包含 `Task:`；Manual 记录还明确包含验收 marker。这证明层 A“Bridge 构造的 prompt”正确，却没有证明层 B“subprocess 收到什么”和层 C“runtime 解析到什么”。

### 错误假设

`session.last_prompt` 是 Bridge 准备发送的内容，不是 CLI 接收回执。把它当成 transport 证据，会把问题误诊为模型不服从、角色覆盖或 prompt 文案不够强。

### 根因

Python `shutil.which("codex")` 在本机实际解析为：

```text
C:\Users\theto\AppData\Roaming\npm\codex.CMD
```

v1 把包含换行、中文、Windows 路径和引号的完整 prompt 放在最后一个 positional argv。该 argv 经过 Windows batch/cmd wrapper 后发生 transport 语义变化，Codex 只得到不完整的前部上下文，因而正常地再次索要 Task。这是 Windows argv/batch transport bug，不是模型选择 bug，也不是 prompt builder bug。

### 修复

start 改为：

```text
codex exec ... -
```

continue 改为：

```text
codex exec resume ... <session-id> -
```

Bridge 创建 `stdin=PIPE`，执行 `prompt.encode("utf-8")`、`drain()`、`close()` 和 `wait_closed()`。CLI 当前 help 明确说明：未提供 prompt 或使用 `-` 时从 stdin 读取 instructions。

### 验收

`tests/test_prompt_transport.py` 的 subprocess spy 同时断言：

- argv 最后是 `-`；
- task 不在 argv；
- stdin 是完整 UTF-8；
- 中文、多行、冒号、引号和 `D:\agentstart\study` 完整保留；
- default、manual、auto 都走同一 transport；
- persistent start 与 continue/resume 都从 stdin 读取。

该修复没有改变 `_build_delegate_prompt()`，只修复 delegated prompt 到 Codex runtime 的传输层。

## 7. 第一次真实模型选择 E2E

prompt transport 修复后，在 `read_only` 下完成了三条真实链路：

| Mode | Bridge session | Codex session | requested | rollout local | returncode | final message |
|---|---|---|---|---|---:|---|
| Default | `12fefe99-6d39-49a5-b5e8-9d3fede035fd` | `01a04400-d45c-73d2-9862-ef88511e198e` | model/effort null | Sol/high | 0 | `DEFAULT DELEGATION TEST OK` |
| Manual | `19a62b8b-6736-4cad-91bc-59165a9e2e76` | `01a04401-d52a-7831-b7b8-3c2763813cc4` | Luna/low | Luna/low | 0 | `MANUAL DELEGATION TEST OK` |
| Auto | `17ea760a-b3bc-465c-9b71-223bbd2cbe03` | `01a04402-d1ca-74e0-9b3b-f7539e9d6ffd` | Luna/low | Luna/low | 0 | `AUTO DELEGATION TEST OK` |

三个任务均以 `permission_level=read_only` 执行。历史验收记录报告工作区无修改；但当前没有保留这三次调用的完整目录级 pre/post 快照，因此不能把“没有任何文件时间戳变化”提升为可重新计算的证据。

运行时同时出现：

```text
Unknown model ... is used. This will use fallback model metadata.
```

后来 rollout 与 CC Switch 证据表明，Luna/ Terra 仍作为 local resolved 和 outbound `request_model` 发往 OpenAI Official，且没有 reroute event。因此这里的 fallback 指 Codex 本地 model-info metadata fallback，不是已经发生真实模型 fallback。它也不能反向证明 Luna 已 verified available 或后端物理模型就是 Luna。

## 8. HTTP 500/502 与 Bridge runtime identity 事件

### 现象

- `bridge_status` 正常；
- `codex_session_list` 可读；
- `codex_delegate` 在 ChatGPT 侧显示 502；
- Tunnel 在 2026-08-28 09:40–09:45 +08 多次记录 `tools/call` 的 upstream HTTP 500；
- `failure_source=target_http`、`transport_error_kind=malformed_json`、`response_content_type=text/plain`。

这说明请求已经到达 Tunnel、已经转发到本机 target，502 只是平台表象；真正错误是 Bridge 返回非 MCP JSON 的 text/plain 500。

### 为什么健康检查仍正常

health/status/list 主要读取内存配置或旧 JSON；delegate 完成后必须写 session metadata。读路径正常不能证明写路径正常。

### 根因

历史进程取证保存了 listener 进程链及 owner：Bridge 是从 Codex sandbox shell 后台启动的，wrapper、launcher 和 Python listener 均继承 `XIANYUN\CodexSandboxOffline`，而不是 `XIANYUN\theto`。Windows 上 uv/Python wrapper 不会替换 security token，子进程继承启动者身份。

当时 sandbox identity 对 `C:\Users\theto\.codex-chatgpt-bridge` 和 `codex_sessions.json` 只有读权限。v1 又在 Codex 结束后才调用 `session_store.upsert()`；最符合完整证据链的失败点是未捕获 `PermissionError`：

```text
Codex 执行/结束
  -> session_store.upsert()
  -> PermissionError
  -> FastAPI text/plain HTTP 500
  -> Tunnel target_http + malformed_json
  -> ChatGPT 502
```

原始 traceback 没有被单独持久化，因此“具体 Python 异常行号”无法从当前证据精确恢复；代码的 late upsert、ACL、process owner 与 HTTP/Tunnel 事件共同支持上述根因。

### 修复与验收

修复不是改 ACL，也不是给 sandbox identity 写权限，而是停止错误身份 listener，并由正常用户 `XIANYUN\theto` 使用原配置重启 Bridge。历史验收快照记录：Bridge PID 10288、Tunnel PID 4540 均为 `XIANYUN\theto`；随后 session `143ac149-7267-4521-adde-883b77cb36f7` / `01a0462c-c531-7953-b435-9a483e891871` 以 returncode 0 返回 `BRIDGE IDENTITY TEST OK`，metadata 写入成功。

没有修改 ACL、Tunnel ID、runtime key、connector secret、auth 或 sandbox policy。

**运维规则：不要从 Codex sandbox shell 启动长期运行的 Bridge 服务。服务进程身份是安全模型的一部分。**

## 9. 长任务 timeout 与 session lifecycle 事件

### 现象

短任务成功，真实 repo/3D 只读审查在 ChatGPT 侧超时，`codex_session_list` 却没有新 session。最初很容易推断“请求没有到 Bridge”或“Codex 没有读取文件”。

### 只读取证

Tunnel 原始日志保留了多次：

```text
command response deadline reached; dropping without posting a response
```

例如同一 `cmd_request_id` 的 MCP forward 在 13:10:16.778，后续 deadline 在 13:12:17.634，约 120.86 秒；另一组 13:21:57.713 到 13:24:01.374，约 123.66 秒。因此这里的“约 120 秒”来自实测日志，不是 Bridge 的 `wait_timeout_s`。

同期 Codex rollout 证明任务已经真正运行：

- 13:08–13:22 启动了 12 个 `source=exec` rollout；
- 多个 rollout 的 user prompt hash 相同，说明调用方重试造成重复启动；
- 任务实际读取 `D:\agentstart\study` 下 3D reconstruction 项目和报告；
- 每个样本都有 `task_complete`，多项运行 11–28 分钟；
- 例如 `01a046cb-b342-7f73-9a10-66021b176ca9` 运行约 11.69 分钟并 `task_complete`；
- 这些 Codex session 均不在旧 Bridge session store 中。

### 根因

这是两个不同 timeout/lifecycle 边界叠加：

1. Tunnel command-response deadline 约 120 秒，先于长任务完成；
2. v1 Bridge 默认本地 `wait_timeout_s=600`，把 `communicate()` 和整个 subprocess 绑定在 request coroutine 上。

session 只在 `_run_codex_command()` 返回后创建；当 HTTP request 被取消或 Bridge 自己超时时，late upsert 不会发生，所以“无 session”只证明没有走到 persistence，不能证明 Codex 未启动。request cancellation 路径也没有 finally 负责完整进程树，Codex descendant 可能继续运行并最终写 rollout。即使进入本地 timeout，`process.kill()` 也只针对 `codex.CMD` wrapper，不可靠覆盖 Node/native descendant。

把 600 改成 1200 只能延长 Bridge 本地最大运行时间，不能改变上游约 120 秒 deadline、early visibility、retry duplication 或 process ownership，因此不是架构修复。

## 10. 最终 background lifecycle 设计

### 10.1 显式模式，不做 task classifier

`codex_delegate`、start、continue 新增：

```text
execution_mode = wait | background
```

default 是 `wait`，保持向后兼容；`background` 在受监管进程 spawn 后快速返回 session metadata。选择权属于 Planner/用户，Bridge 不按复杂度自动判断。

### 10.2 单一 application-level supervisor

wait/background 共用 `_finish_codex_session_run()`、`_execute_codex_session_job()` 和 `_run_codex_command()`，不是两套 subprocess engine。Gateway 的 `_jobs` 与 `_job_runtimes` 属于应用生命周期；FastAPI lifespan 在 startup 做 reconciliation，在 shutdown 终止自己拥有的 process tree。

执行顺序为：

```text
validate authorization/model/execution
  -> allocate bridge_session_id
  -> persist status=starting
  -> application supervisor task
  -> spawn Codex and attach process owner
  -> persist pid/process identity/status=running
  -> write UTF-8 stdin
  -> drain stdout/stderr incrementally
  -> parse thread.started immediately
  -> persist codex_session_id and bounded tails
  -> terminal status/final message/provenance
```

wait 使用 `asyncio.shield(supervisor_task)`：调用方等待最终结果，但 request cancellation 不取消受监管 job。background 只等待 `runtime.spawned`，之后通过 `codex_session_status` 查询。

### 10.3 状态机

| status | 含义 |
|---|---|
| `starting` | 已完成校验并原子持久化，尚未确认 spawn |
| `running` | 已 spawn、记录 PID/identity，正在 drain |
| `completed` | Codex returncode 0，最终结果已持久化 |
| `failed` | spawn 异常或非零退出 |
| `timed_out` | Bridge 本地 job runtime 上限到达，owned tree 被终止 |
| `cancelled` | supervisor 在非 shutdown 场景被显式取消 |
| `interrupted` | Bridge shutdown，或重启时原 active PID 不存在/identity 不匹配 |
| `orphaned` | 重启时匹配的 PID 仍存活，但旧 stdout/stderr pipe 无法安全接管 |

### 10.4 incremental drain

stdout/stderr 各有 reader task，按行持续 drain；内存只保留 64 KiB runtime tail，metadata 只保存 8 KiB tail。`thread.started` 到达时即时写入 `codex_session_id`。这同时解决 pipe buffer 阻塞、运行中不可见和结束后才知道 thread ID 的问题。

### 10.5 Windows Job Object

Windows 实际树形关系可能是：

```text
Python Bridge -> codex.CMD -> Node/native Codex -> command descendants
```

v2 为每个 job 创建独立 Windows Job Object，设置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，将启动 PID 加入 Job；timeout/shutdown 使用 `TerminateJobObject()`。它不按进程名批量杀进程，也不会触碰其他 Codex task。非 Windows 使用独立 process session/group。

### 10.6 restart reconciliation

持久化 `pid`、executable 和 creation time，用于识别 PID reuse：

- PID 不存在或 identity 不匹配：标记 `interrupted`；
- 匹配 PID 仍活着但 pipe 无法恢复：标记 `orphaned`；
- 两种情况都不自动 restart。

## 11. Idempotency

Tunnel/caller retry 曾把相同 prompt 多次启动。v2 增加 caller-supplied `idempotency_key`：

```text
same key + same request fingerprint -> return original session, no spawn
same key + different fingerprint    -> IDEMPOTENCY_KEY_CONFLICT
key=null                            -> preserve old behavior
```

fingerprint 包含 prompt、cwd、sandbox、model mode/requested 值和 resume session，而不只是一段 task hash。不能自动用 task hash 替代 caller key：同一文本可能被用户有意执行两次，continue 的上下文也不同；只有调用方知道两个请求是否是同一逻辑操作的 retry。

`_job_lock` 把“查 key—建早期 record—登记 supervisor”放在同一临界区，覆盖顺序和并发重试。continue 还保留历史 key/fingerprint 映射，避免后续继续操作破坏原始 start 的 replay。

## 12. Session store 的并发与崩溃一致性

旧 store 的写入是：read whole JSON → 修改列表 → `write_text()` whole JSON。并发 upsert 可能 lost update；进程在覆盖中退出可能留下截断 JSON。

v2 仍使用小型 JSON registry，而没有引入数据库：数据量低、查询模式简单，DB 会增加迁移和运维面。修复包括：

- application 内 `threading.RLock`；
- 在目标文件同目录创建 temp；
- 写 bytes 后 `flush()`；
- `os.fsync(file)`；
- `os.replace(temp, target)` 原子替换；
- 最终清理 temp；
- 兼容迁移旧 `last_final_message/last_returncode` 字段。

这是**进程内并发安全**，不是多 Bridge 实例共享的跨进程锁；运维上仍应保证同一 config/session store 只有一个 listener 实例。

## 13. Model provenance 的最终证据模型

### 13.1 四层数据

建议和当前实现一致地保留：

```text
requested:
  model
  reasoning_effort

local_resolved:
  model
  reasoning_effort
  source = codex_turn_context

provider_reported:
  model
  source

effective:
  model
  reasoning_effort
  verification
```

`local_resolved` 只从 rollout 最新 `turn_context.payload.model/effort` 读取，不能从 argv/requested 推断。已核实的样本包括 Sol、Luna、Terra。lifecycle 实施报告还记录了首轮 wait/background E2E 的 rollout local resolved 为 `gpt-5.5`、source=`codex_turn_context`；对应 wait Codex session 为 `01a04918-762f-7042-a90e-4ae0b47387b1`，background Codex session 为 `01a04919-90b8-7923-843d-7eb6feb27406`。没有 rollout 时保持 null。

### 13.2 rollout 证据

后续专门审计的三条 session 显示：

| Codex session | Mode | requested | `turn_context` | effort | reroute/response.model |
|---|---|---|---|---|---|
| `01a046b7-efc4-7363-878c-06e612291c1b` | default | null | `gpt-5.6-sol` | medium | 无 |
| `01a046b8-9ece-7280-aa95-2cc5e752fd07` | manual | Luna/low | `gpt-5.6-luna` | low | 无 |
| `01a046b9-537b-7bc1-b1b2-5f71ff568479` | auto | Luna/low | `gpt-5.6-luna` | low | 无 |

所有 rollout 的 `session_meta.payload.model_provider=cc-switch-official`，事件类型只有 `session_meta/turn_context/event_msg/response_item`；没有 `model/rerouted`、`resolved_model`、`selected_model` 或 provider `response.model`。

### 13.3 CC Switch 证据

CC Switch `providers` 表确认 `provider_id=codex-official` 的名称是 `OpenAI Official` 且为当前 Codex provider。`proxy_request_logs` 在上述三条 rollout 对应时间窗分别记录：

```text
request_model/model = gpt-5.6-sol / gpt-5.6-sol, status_code=200
request_model/model = gpt-5.6-luna / gpt-5.6-luna, status_code=200
request_model/model = gpt-5.6-luna / gpt-5.6-luna, status_code=200
provider_id = codex-official
```

这把工程证据推进到：

```text
Planner/Bridge requested
  -> Codex local turn_context
  -> CC Switch outbound request_model
  -> OpenAI Official HTTP 200
```

它足以关闭“Bridge 是否把错误模型发给当前 provider”这一工程问题，并支持 unknown-model warning 是本地 metadata fallback。

但 CC Switch proxy row 的 `session_id` 与 Codex thread ID 不是同一命名空间，关联依赖时间窗、模型和调用序列；`model` 字段也没有独立 `response_model` provenance。故 Bridge 仍不把它写为 `provider_reported_model`。更不能由客户端日志证明 OpenAI 后端物理调度到哪个模型。

结论仍是：

```text
provider_reported_model = null
effective_model = null
effective_reasoning_effort = null
effective_verification = unknown
```

## 14. ChatGPT production-path background E2E

最终 ChatGPT 侧 schema 已实际暴露 `execution_mode` 与 `idempotency_key`。生产链路验收记录：

```text
bridge_session_id = 57895f58-c7b5-408b-9a6f-c4172c7bd812
codex_session_id  = 01a04b54-5f0c-7da3-b30a-b987d593ee58
execution_mode    = background
PID               = 19056
```

验收侧记录首次响应约 `8.63 s`、`status=running`。这个耗时没有写入本地 session store，因此只能作为调用方计时记录；本地能独立确认的是 early `started_at=10:23:35 +08`、最终 `completed_at=10:24:43 +08`。

最终状态：

```text
status        = completed
returncode    = 0
final_message = CHATGPT BACKGROUND E2E OK
```

store 只有一个相同 idempotency key 记录、一个 bridge ID 记录和一个 Codex ID 记录。replay 验收返回同一 bridge ID、Codex ID 和 PID，没有 duplicate spawn。rollout local resolved 为 Terra/xhigh；相同运行窗内 CC Switch 记录 Terra outbound request、`provider_id=codex-official`、HTTP 200。provider/effective 字段仍保持 unknown。

因此 lifecycle/background/idempotency 的 B 路径已经完成 ChatGPT production-path E2E，而不只是单元测试。

## 15. 安全边界与本次审计发现的配置差异

### 15.1 修复设计没有要求扩大权限

model selection、stdin transport、runtime identity、background supervisor、idempotency、atomic store 和 provenance 都不需要：

- 切换 `full_delegate`；
- 降低 sandbox；
- 关闭 sensitive-path protection；
- 重建 Tunnel 或更换 Tunnel ID；
- 修改 runtime API key、connector secret 或 authentication；
- 更换 CC Switch provider。

历史身份修复后的验收快照记录：

```text
trust_mode  = restricted
tool_profile = delegate
grant_count = 1
D:\agentstart\study: read=true, write=false, execute=true
Tunnel ID = tunnel_6a8ed2de5c608191bc1147533cc2ec81（未重建）
```

并记录 Bridge/Tunnel 均由 `XIANYUN\theto` 运行，500/502、`target_http`、`malformed_json` 在验证窗口为 0。

### 15.2 当前只读审计发现的冲突

2026-08-29 本次审计重新读取实际磁盘配置时，唯一 Grant 为：

```text
D:\agentstart\study: read=true, write=true, execute=true
```

配置文件 mtime 为 2026-08-29 09:22:53 +08；当前 `bridge_status` 仍是 `status=ok`、`restricted`、`delegate`、`grant_count=1`，但 status API 不展开 Grant 位。这个 `write=true` 与“最终仍为 write=false”的历史描述不一致。

本次任务没有修改配置，也不能从现有证据精确恢复是谁、通过什么操作、为何在历史验收后改变了 Grant。因此本文只能同时保留两条事实：

1. 上述功能修复和当时验收没有通过扩大权限完成，历史快照为 `write=false`；
2. 本次审计时的当前磁盘状态已经是 `write=true`，不能再声称当前仍保持 `write=false`。

即使 production background E2E 的调用自身使用 `permission_level=read_only` 和 read-only sandbox，Grant 的当前差异仍应由维护者单独审查，不能被 per-request sandbox 掩盖。

**原则：修功能问题不能通过扩大权限掩盖根因；文档也不能为了维持叙事而隐去权限差异。**

## 16. 测试演进

| 阶段 | 结果 | 新增保护 |
|---|---:|---|
| model selection | 76 passed | 三模式、fail-closed policy、requested/effective、persistent start/continue 边界、security regression |
| prompt transport | 80 passed | stdin transport、multiline/中文/路径/引号、default/manual/auto、start/continue |
| lifecycle v2 | 103 passed | early visibility、wait/background、request cancellation、timeout persistence、idempotency、restart reconciliation、Job ownership、atomic store、provenance |

当前仓库有 93 个 test function；参数化后形成 103 个测试 case。历史运行记录保留了 `76 passed`、`80 passed` 和两次 `103 passed`。最后一轮同时通过 Ruff check、Ruff format check、`git diff --check`；Windows Job Object 还做了 attach/normal-exit smoke。真实 E2E 分别覆盖 prompt transport、runtime identity、wait/background 和 idempotency。

测试策略的重要变化是：不再只断言 `last_prompt` 或 builder 输出，而是 spy 到真实 subprocess boundary，分别验证 argv 与 stdin；不再只断言最终 returncode，而是验证运行中 session、PID、thread ID、terminal state 和 no-duplicate-spawn。

## 17. 最终架构与职责

```text
ChatGPT
  |  Planner / Model Router / Reviewer
  |  chooses model_mode, model, effort, execution_mode, idempotency key
  v
OpenAI Secure MCP Tunnel
  |  private data plane; finite command-response deadline
  v
Codex ChatGPT Bridge v2
  |-- MCP schema and validation
  |-- restricted Grant + sensitive-path + sandbox enforcement
  |-- model policy validation (no routing, no fallback)
  |-- UTF-8 stdin prompt transport
  |-- application-level Job Supervisor
  |-- early/atomic persistent sessions
  |-- wait/background state machine
  |-- idempotency and restart reconciliation
  `-- requested/local/provider/effective provenance
  v
Codex CLI
  |  local executor; rollout turn_context is local-resolved evidence
  v
CC Switch
  |  outbound request_model and provider selection evidence
  v
OpenAI Official
     HTTP response success is observable; backend physical model is not
```

Tunnel timeout 与 Bridge `wait_timeout_s` 是两个独立时钟；CC Switch outbound model 与 provider-reported/backend-physical model 是两个独立证据层；Bridge health 与 delegate write path 也是两个独立健康维度。

## 18. 已解决、可观测性增强与仍未知事项

| 类别 | 状态 | 说明 |
|---|---|---|
| model policy/三模式 | 已解决 | Planner 决策，Bridge fail-closed 验证，无 silent fallback |
| ChatGPT schema stale | 已解决过 | refresh/recreate 同一 Tunnel 的 App 后新字段可调用；客户端仍可能再次缓存 |
| multiline prompt transport | 已解决 | positional argv 改为 `-` + UTF-8 stdin，含 resume |
| runtime identity 500/502 | 已解决过 | 正常用户启动，不改 ACL；需靠运维防止复发 |
| 长任务 RPC 生命周期 | 已解决 | explicit background + application supervisor + early session |
| retry duplicate spawn | 已解决 | caller key + fingerprint + lock |
| JSON store lost update/partial write | 已解决到单实例范围 | RLock + fsync + atomic replace；无跨进程锁 |
| local resolved model | observability 已增强 | 来源为 Codex rollout `turn_context` |
| outbound provider request model | 可审计 | CC Switch 可证明发给当前 OpenAI Official provider 的 request model |
| provider-reported model | 未知 | 无可靠结构化 response model 来源 |
| backend physical model | 未知 | 客户端侧不能证明 |
| 当前 Grant write 位 | 待独立审查 | 当前为 true，与历史 write=false 验收冲突；本文未修改 |

## 19. 维护者排障顺序

遇到“ChatGPT 调用失败”时按层分证据，不要从最终 502 直接猜：

1. **Schema**：分别获取本地 loopback、Tunnel endpoint 和 ChatGPT 当前会话可见字段；服务端正确不代表客户端 snapshot 已刷新。
2. **Transport**：同时记录 builder prompt、最终 argv 和 stdin；`last_prompt` 不是 CLI 收件证明。
3. **HTTP/Tunnel**：用 timestamp/request ID 区分 request 未到 Tunnel、forward 失败、Bridge 500、response deadline。
4. **Identity**：检查 listener 的 Windows owner 与 session store ACL；读路径健康不代表写路径健康。
5. **Lifecycle**：先查 rollout、PID、`thread.started` 和文件读取，再解释“session 不存在”；旧 late persistence 会隐藏已经运行的 job。
6. **Model**：依次看 requested、rollout local resolved、CC Switch outbound、provider response；没有证据就保留 unknown。
7. **Retry**：background/长任务必须由 caller 提供稳定 idempotency key；不要用 prompt 文本自动去重。
8. **Process cleanup**：只终止 supervisor 拥有的 process tree；不要按进程名全局清理。

## 20. 工程经验与设计原则

1. **Planner owns decisions; Bridge owns invariants.**
2. `requested != local_resolved != provider_reported != effective`。
3. MCP schema 是客户端缓存边界，不只是服务端代码。
4. Windows batch wrapper 会改变 multiline argv transport 语义。
5. 服务进程身份属于安全模型的一部分。
6. health/status 正常不代表 delegate write path 正常。
7. 长 Agent task 不应绑定在一次同步 RPC 生命周期上。
8. timeout 后“没有 session”不能推断 job 从未启动。
9. retry 必须设计 caller-visible idempotency。
10. Windows 必须拥有完整 process tree，而不是只杀 wrapper。
11. background execution 不能改变 Grant、permission 或 sandbox 语义。
12. observability 不足时应保留 unknown，而不是猜测或把成功当成模型证明。
13. 修 bug 不能通过扩大权限绕过根因。

---

### 主要证据索引

- v1：Git `HEAD=c022afd` 的 `gateway.py`、`codex_sessions.py`、`config.py`、`mcp.py`。
- v2：当前 `src/codex_chatgpt_bridge/gateway.py`、`codex_sessions.py`、`mcp.py`、`process_tree.py`、`config.py`。
- 测试：`tests/test_model_selection.py`、`test_prompt_transport.py`、`test_job_lifecycle.py`、`test_codex_sessions.py` 及 security/MCP/gateway 回归。
- Bridge store：`C:\Users\theto\.codex-chatgpt-bridge\codex_sessions.json`（本文未抄录 prompt 或 secret）。
- Codex rollout：`C:\Users\theto\.codex\sessions\2026\08\28` 与 `2026\08\29` 下本文列出的 session JSONL。
- Tunnel：`C:\Users\theto\.local\state\tunnel-client\logs\codex-chatgpt-bridge.log`。
- CC Switch：`C:\Users\theto\.cc-switch\cc-switch.db` 的 `providers` 与 `proxy_request_logs` 只读查询。
- 历史审计：项目外的模型选择 final report、Bridge handoff 和 Codex 本地实施/审计 rollout。

本文未包含 connector secret、runtime API key、bearer token、完整 secret URL 或 provider credential。
