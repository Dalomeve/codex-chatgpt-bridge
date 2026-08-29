# Codex ChatGPT Bridge v2

> 当前版本使用手册（alpha，包版本 `0.1.0`）。本文只说明 Bridge v2 现在是什么、如何使用以及边界在哪里。v1 → v2 的设计演进、故障取证和修复过程见 [Bridge v2 evolution / debugging document](docs/bridge-v2-evolution-and-debugging.md)。

## What is this?

**Codex ChatGPT Bridge v2** 是一个本地 MCP Bridge：让 ChatGPT 充当 Planner / Model Router / Reviewer，让本机 Codex 充当 Executor，并通过 OpenAI Secure MCP Tunnel 安全连接二者。

```text
ChatGPT
  |  Planner / Model Router / Reviewer
  v
OpenAI Secure MCP Tunnel
  |  private MCP transport
  v
Codex ChatGPT Bridge v2
  |  capability metadata / policy validation / supervised jobs
  v
Codex CLI
  |  local executor
  v
Provider
```

当前本机部署的 provider path 还包括：

```text
Codex CLI -> CC Switch -> OpenAI Official
```

CC Switch 是当前本机路由的一部分，不是 Bridge 的代码依赖。Bridge 可以配合其它 Codex provider 使用。

Bridge 的职责边界是：

- **ChatGPT = Planner + Model Router + Reviewer**：决定任务、请求的权限/scope、执行模式并审查结果；`auto` 由 ChatGPT 选模型，`manual` 由用户选，`default` 保持 Codex 配置。ChatGPT 不能创建不存在的本机 grant。
- **Bridge = Capability Metadata + Policy Validation + Secure Transport integration**：暴露能力，校验不可违反的策略，提供本地 MCP endpoint/auth，并持久化和监管 job；Secure MCP Tunnel 负责私有网络 transport。
- **Codex = Executor**：在本机真实工作区执行任务。

一句话：**Planner owns decisions. Bridge owns invariants.**

Bridge 不会替用户选择 manual model，不会自动补全 auto 请求，不会静默 fallback，不会自动扩大 grant，不会自动降低 sandbox，也不会把 unknown provenance 猜成 verified。

## Quick Start

以下流程以 Windows PowerShell、Python 3.11+、`uv` 和 `restricted + delegate` 为例。新安装可按顺序执行；已有配置不要再次运行 `init`，因为当前 `init` 会重建配置和本机 secret。

开始前确认：

- Python 3.11+、`uv`、`rg` 和已登录/可运行的 Codex CLI 在 `PATH` 中；干净 Windows 环境可分别参考 [Python for Windows](https://www.python.org/downloads/windows/)、[uv 安装文档](https://docs.astral.sh/uv/getting-started/installation/)、[ripgrep](https://github.com/BurntSushi/ripgrep#installation) 和 [Codex CLI 快速开始](https://developers.openai.com/codex/cli)。其中 `uv` 与 `rg` 也可用 `winget install --id=astral-sh.uv -e`、`winget install BurntSushi.ripgrep.MSVC` 安装；Codex CLI 请按官方页面当前的 Windows 选项安装；
- 已从 OpenAI Platform Tunnel settings 创建或取得 `tunnel_id`；
- runtime API key 的主体具有 `Tunnels Read + Use`；创建/修改 Tunnel 另需 `Tunnels Manage`；
- 目标 ChatGPT workspace 已启用 Developer Mode，并与该 Tunnel 关联；
- 已从 Platform 页面或 [openai/tunnel-client](https://github.com/openai/tunnel-client) 最新 release 安装 `tunnel-client`。不要在 runbook 中写死旧版本下载地址。

安装后先在 PowerShell 验证命令解析；首次运行 `codex` 时按提示完成登录，然后可以退出交互界面再继续：

```powershell
py -3.11 --version
uv --version
rg --version
codex --version
codex
```

OpenAI Platform Tunnel 权限与 ChatGPT Developer Mode workspace 权限彼此独立。缺任一项时，本机 Bridge 可以健康，但 ChatGPT 仍无法发现或调用它。

### 1. 安装

直接安装 CLI：

```powershell
uv tool install git+https://github.com/dalomeve/codex-chatgpt-bridge.git
```

如需开发源码：

```powershell
git clone https://github.com/dalomeve/codex-chatgpt-bridge.git
Set-Location codex-chatgpt-bridge
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

### 2. 创建保守配置

仅在首次安装时运行：

```powershell
codex-chatgpt-bridge init
codex-chatgpt-bridge set-mode restricted
codex-chatgpt-bridge enable-codex-tasks
codex-chatgpt-bridge set-tool-profile delegate
```

配置默认位于：

```text
C:\Users\<user>\.codex-chatgpt-bridge\config.toml
```

该文件包含 bearer token 和 connector secret，不要提交到 Git、复制到 README 或粘贴进聊天。

### 3. 创建最小 workspace grant

只读：

```powershell
codex-chatgpt-bridge grant 'D:\path\to\project' --name project
```

允许 Codex 在目录中执行只读任务：

```powershell
codex-chatgpt-bridge grant 'D:\path\to\project' --name project --execute
```

确需修改项目时再显式加写权限：

```powershell
codex-chatgpt-bridge grant 'D:\path\to\project' --name project --write --execute
```

同一路径再次执行 `grant` 会替换该 grant。用以下命令检查当前配置、依赖和 grant 位：

```powershell
codex-chatgpt-bridge doctor
```

### 4. 以正常 Windows 用户启动 Bridge

在普通 PowerShell 中运行：

```powershell
codex-chatgpt-bridge run
```

另开 PowerShell 检查本地 health：

```powershell
Invoke-RestMethod http://127.0.0.1:8766/healthz
```

预期返回：

```json
{"status":"ok","server":"codex-chatgpt-bridge"}
```

`/healthz` 只证明 HTTP listener 可用。它不证明 session store 可写、Codex 可启动、Tunnel 已连接或 ChatGPT 已刷新 MCP schema。

### 5. 配置并启动 Secure MCP Tunnel

Secure MCP Tunnel 由本机 `tunnel-client` 主动建立出站 HTTPS 连接，Bridge 不需要公网监听或开放入站防火墙端口。新建 Tunnel 需要 `tunnel_id`、runtime API key，以及 `tunnel-client` 能访问的本机 MCP endpoint。详见 [OpenAI Secure MCP Tunnel 文档](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)。

先在本机查看 connector 设置；`--show-token` 会显示 secret，只能在本机安全终端中使用：

```powershell
codex-chatgpt-bridge print-chatgpt-setup
codex-chatgpt-bridge print-chatgpt-setup --show-token
```

Windows fresh setup 推荐使用 managed runtime；普通 `tunnel-client run` 是需要自行保持前台/服务存活的替代方式。两者不要同时运行同一个 profile。

使用 HTTP profile 时，目标可设为本机 secret MCP endpoint。不要把 secret 直接写进可持久化的 PowerShell 命令历史；可在本机交互输入后传给一次性 `init`：

```powershell
$localMcpUrl = Read-Host 'Paste the local secret MCP URL'
tunnel-client init `
  --profile codex-chatgpt-bridge `
  --tunnel-id <tunnel_id> `
  --mcp-server-url $localMcpUrl `
  --control-plane-api-key-ref 'file:C:\path\to\tunnel-runtime.key'
Remove-Variable localMcpUrl

tunnel-client doctor --profile codex-chatgpt-bridge --explain
```

该 URL 会保存在本机 Tunnel profile 中，因此 profile 本身也应限制 ACL、不得提交 Git 或原样分享。命令执行期间它仍可能短暂出现在本机进程诊断数据中。

启动推荐的 managed runtime：

```powershell
tunnel-client runtimes connect `
  --alias codex-chatgpt-bridge `
  --profile codex-chatgpt-bridge `
  --tunnel-id <tunnel_id> `
  --runtime-api-key 'file:C:\path\to\tunnel-runtime.key'

tunnel-client runtimes status codex-chatgpt-bridge --json
```

如果不用 managed runtime，替代命令是：

```powershell
tunnel-client run --profile codex-chatgpt-bridge
```

确认 `process_running=true`、`healthy=true`、`ready=true`。不要把 status JSON 原样贴到聊天或 issue；某些版本会在诊断字段中带出本机 target URL。

### 6. 在 ChatGPT 连接并验证

在 ChatGPT Developer Mode 中创建 App：

1. Connection 选择 **Tunnel**。
2. 选择现有 Tunnel 或粘贴 `tunnel_id`。
3. 当前本机 profile 已把 secret endpoint 作为私有 target，因此 App 侧不再配置 bearer/OAuth；若界面仍要求选择，使用 `No authentication`。
4. 在对话中输入 `@`，从菜单选择 `Codex ChatGPT Bridge`，让它成为真实 App chip。
5. 要求调用 `bridge_status`。

`bridge_status` 是 MCP tool，不是 CLI 子命令。它应返回当前 `trust_mode`、`tool_profile`、Codex task 开关、可见工具和 model capability metadata。

### Windows 长期运行的重要说明

**不要从 Codex sandbox shell 启动长期运行的 Bridge 或 Tunnel。**

已审计机器上的故障账户是 `XIANYUN\CodexSandboxOffline`；其它机器通常表现为 `<machine>\CodexSandboxOffline`。Bridge 继承此类 sandbox security token 后，可能出现：

- health、配置读取或 session list 仍然正常；
- session persistence 写入失败；
- delegate path 返回 HTTP 500；
- Tunnel / ChatGPT 最终显示 502。

正确做法是停止错误身份的 listener，然后以正常 Windows 用户身份启动 Bridge 和 Tunnel。不要通过修改 ACL、给 sandbox identity 增加写权限或放宽 Bridge 安全策略来绕过。

## Bridge Manager

日常运维可使用 [Bridge Manager 使用文档](docs/bridge-manager.md)。入口示例：

```powershell
codex-chatgpt-bridge-manager ask "检查 Bridge"
```

同一文档也包含会话式 `bridge-manager` Agent 与 Manager MCP 的安装方式。当前实测的 Windows + Codex Desktop build 中，custom Agent 即使设置 `sandbox_mode = "danger-full-access"` 仍以 `CodexSandboxOffline` 身份执行，因此 Bridge/Tunnel 全关后的 cold bootstrap 应使用已验证的普通 Codex 会话直接启动路径；详情见文档中的“当前 Windows + Codex Desktop build 的实测限制”。

## Configuration

### 程序默认值与当前本机部署

代码默认值和某台机器的运行配置不是一回事。当前审计快照如下：

| 项目 | 代码默认值 | 当前本机部署（2026-08-29 审计） |
| --- | --- | --- |
| `trust_mode` | `restricted` | `restricted` |
| `tool_profile` | `full` | `delegate` |
| `enable_codex_tasks` | `false` | `true` |
| grants | 空 | `D:\agentstart\study` |
| 当前 grant | 无 | `read=true, write=true, execute=true` |
| explicit model allowlist | 空，仅允许 `default` | Sol / Terra / Luna 三项本机 policy |

上表中的路径和权限只是当前本机 deployment example，不是程序默认值。尤其当前 `write=true` 与早期 `write=false` 验收快照不同；README 不把旧状态写成当前事实。

配置中的主要字段：

```toml
host = "127.0.0.1"
port = 8766
trust_mode = "restricted"
tool_profile = "delegate"
enable_codex_tasks = true
max_file_chars = 200000
max_write_chars = 400000
```

`auth_token`、`connector_secret`、runtime key、完整 secret endpoint 和 provider credential 都属于 secret，不应进入文档或日志。

## Workspace Grants

Workspace grant 是 Bridge 在 `restricted` 模式下使用的目录级能力记录：

| 位 | 含义 |
| --- | --- |
| `read` | 允许 Bridge 搜索/读取该目录，并允许 Codex 把它作为工作目录读取。 |
| `write` | 允许 Bridge 写文件；Codex 使用 `workspace_write` 或 `danger_full_access` 工作目录时也必须具备此位。 |
| `execute` | 允许 Bridge 在该目录启动 Codex。它不自动包含 `write`。 |

典型最小授权：

```toml
# Read-only
read = true
write = false
execute = false

# Read + execute
read = true
write = false
execute = true

# Read + write + execute
# 只有任务确实需要修改项目且用户明确授权时使用。
read = true
write = true
execute = true
```

管理方式：

- CLI `grant`：添加或替换路径 grant；默认 `read=true, write=false, execute=false`。
- CLI `doctor`：查看 grant 数量、路径是否存在和三个位。
- MCP `grant_path` / `revoke_grant` / `list_grants`：只在 `tool_profile=full` 时可见。
- 当前 CLI 没有独立的 `list-grants` 或 `revoke-grant` 子命令。使用 `delegate` profile 时，删除 grant 需要在 Bridge 停止后谨慎编辑 `config.toml` 的对应 `[[grants]]`，保留其它字段和 secret，然后重启并运行 `doctor`。

Bridge Manager Agent 提供更方便且带提权确认的 grant 管理；Bridge 本身仍是最终 policy enforcement boundary。

### Least privilege

- 优先授权单个项目，不要授权盘符根目录、整个 home、Desktop、Documents 或 Downloads。
- `execute != write`。只读分析通常使用 `read + execute` 和 `permission_level=read_only`。
- model selection、background 或 persistent session 都不会修改 grant。
- 在 `restricted` 下，Bridge 的直接文件接口会拒绝 `.env`、`.ssh`、私钥、证书、token 和 credential-like 路径。

## Security Model

推荐部署使用：

```text
trust_mode = restricted
tool_profile = delegate
```

安全边界分为四层：

1. **Tunnel / MCP authentication**：Secure MCP Tunnel 保持服务私有；直接 `/mcp` 使用 bearer，`/mcp/<connector-secret>` 把 secret 放在 URL path 中。
2. **Tool surface**：`tool_profile` 决定 ChatGPT 看得到哪些 MCP tools。
3. **Bridge path policy**：`restricted` grant 和 sensitive-path filter 校验 Bridge 文件接口及 Codex 工作目录。
4. **Codex execution policy**：`permission_level` 决定默认 `sandbox_mode`；显式 sandbox 不能高于 permission level。

默认映射：

| `permission_level` | 默认 `sandbox_mode` |
| --- | --- |
| `read_only` | `read_only` |
| `local_file_write` | `workspace_write` |
| `repo_edit` | `workspace_write` |
| `shell_command` | `danger_full_access` |
| `gui_control` | `danger_full_access` |
| `full_local` | `danger_full_access` |

必须理解的当前边界：

- Grant 约束 Bridge 的 path-based tools 和 Codex `cwd`。启动 Codex 至少要求 `read + execute`；`workspace_write` / `danger_full_access` 还要求该 `cwd` 的 `write`。
- `target_paths` 当前是写入 delegated prompt 的结构化 scope，不是独立 ACL；代码不会逐项用 grant 重新授权。
- `danger_full_access` 会让 Codex 使用 `--dangerously-bypass-approvals-and-sandbox`。目录 grant 不是围绕该子进程建立的 OS 级路径沙箱，因此不能声称它绝对无法访问 grant 外路径。
- 因而 restricted 日常流程应优先使用 `read_only` 或 `workspace_write`；把 `shell_command`、`gui_control` 和 `full_local` 视为广泛本机能力，只在用户明确授权时使用。
- `full_delegate` 会完全绕过 grant 和 sensitive-path filter，允许访问 Bridge 进程身份本来能访问的路径。它不是日常默认值。
- background、idempotency、persistent session 和 model override 都不扩大权限。
- 不要通过切换 `full_delegate`、提高 permission level、降低 sandbox 或修改 ACL 来修功能 bug。

## Tool Profiles and MCP Tools

当前本机使用 `tool_profile=delegate`。它把 ChatGPT 的执行入口收敛为一个主工具：

- `bridge_status`
- `codex_delegate`
- `codex_session_list`
- `codex_session_status`

在 `tool_profile=full` 且 `enable_codex_tasks=true` 时，完整工具面是：

- 状态/配置：`bridge_status`、`set_bridge_mode`
- grants：`grant_path`、`revoke_grant`、`list_grants`
- 文件：`search_files`、`read_file`、`write_file`
- Codex：`codex_task_run`、`codex_delegate`
- persistent sessions：`codex_session_start`、`codex_session_continue`、`codex_session_list`、`codex_session_status`

`tool_profile` 只控制暴露面，不给工具增加文件权限。`enable_codex_tasks=false` 时所有 Codex execution/session tools 都不可用。

## Calling Codex

以下是 MCP arguments 示例，不是 shell CLI。

### 启动短任务并等待

```json
{
  "task": "检查项目结构并报告风险，不修改文件。",
  "permission_level": "read_only",
  "target_paths": ["D:\\path\\to\\project"],
  "cwd": "D:\\path\\to\\project",
  "expected_result": "给出带文件证据的只读审查结论。",
  "model_mode": "default",
  "execution_mode": "wait"
}
```

### 启动 background 任务

```json
{
  "task": "完成最小代码修改并运行相关测试。",
  "permission_level": "repo_edit",
  "target_paths": ["D:\\path\\to\\project"],
  "cwd": "D:\\path\\to\\project",
  "expected_result": "测试通过，diff 只包含请求范围内的变更。",
  "model_mode": "auto",
  "model": "<bridge_status 中允许的 model>",
  "reasoning_effort": "<该 model 支持的 effort>",
  "execution_mode": "background",
  "idempotency_key": "project-task-20260829-001"
}
```

Bridge 返回 `bridge_session_id`；background 刚返回时 `codex_session_id` 可能还是 `null`，应继续查询 status，直到 Codex 发出 `thread.started` 或任务进入终态。

### 查询 session

调用 `codex_session_status`：

```json
{
  "bridge_session_id": "<bridge_session_id、codex_session_id 或 latest>"
}
```

调用 `codex_session_list` 不需要 arguments。`latest` 表示 session store 中 `updated_at` 最新的记录，不是“最新创建”；并发任务下应优先保存并使用明确的 Bridge/Codex ID。

### 继续 / 恢复 session

当前 `delegate` profile 隐藏了直接的 `codex_session_continue`。通过 `codex_delegate` 传入已有 ID：

```json
{
  "task": "根据上一次结果继续修复剩余失败测试。",
  "permission_level": "repo_edit",
  "bridge_session_id": "<bridge_session_id 或 codex_session_id>",
  "execution_mode": "background",
  "idempotency_key": "project-task-20260829-followup-001"
}
```

在 `full` profile 中也可以直接调用 `codex_session_continue`。其参数名仍叫 `bridge_session_id`，但值可以是 `latest`、Bridge ID 或 Codex ID。

## Model Selection

`codex_delegate` 和 `codex_session_start` 支持三种显式 contract：

| `model_mode` | 谁做决定 | 必须提供 | Bridge 行为 |
| --- | --- | --- | --- |
| `default` | Codex 原生/default 配置 | 不得提供 `model` 或 `reasoning_effort` | 不发送任何 override。 |
| `auto` | ChatGPT Planner | `model` + `reasoning_effort` | 只校验；不会再做第二次路由。 |
| `manual` | 用户 | `model`；effort 可选 | 精确传递用户选择，不静默替换。 |

因此，`auto` 不是 Bridge 自动选择模型。它表示 Planner 已依据 `bridge_status.model_selection` 完成选择。

显式 override 必须在 operator-maintained TOML policy 中允许：

```toml
[model_selection]
allowed_models = ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"]

[[model_selection.models]]
model = "gpt-5.6-sol"
reasoning_efforts = ["none", "low", "medium", "high", "xhigh", "max"]
routing_hint = "frontier capability for complex professional work"
```

当前本机三项模型都配置了：

```text
none, low, medium, high, xhigh, max
```

这是当前配置事实，不是写死在 Bridge 业务逻辑中的永恒列表。`bridge_status` 才是调用时的动态来源。空 `allowed_models` 表示禁用 explicit overrides，只保留 `default`，绝不表示 allow all。无效或自相矛盾的 policy 对 `auto/manual` fail closed。

### Model metadata and provenance

这些字段不能互相替代：

```text
allowed
  != verified_available
  != requested
  != local_resolved
  != provider_reported
  != effective
```

- `allowed`：本机 policy 允许请求该 model。
- `verified_available`：是否有独立可用性证据；当前 Bridge status 为 `unknown`。
- `requested`：Planner / 用户请求的精确 model 和 effort。
- `local_resolved`：从 Codex rollout `turn_context` 读取的本地解析结果。
- `provider_reported`：仅保留给可靠 provider response-side evidence；当前为 `null/unknown`。
- `effective`：只有能可靠证明实际执行模型时才填写；当前为 `null` 且 `verification=unknown`。

把 `--model` 放进 argv、一次请求成功或收到 HTTP 200，都不能单独证明 provider 最终物理执行模型。

### Routing verification boundary

当前已有样本验证了：

```text
Planner / Bridge requested
  -> Codex rollout local_resolved
  -> CC Switch outbound request_model
  -> OpenAI Official HTTP 200
```

这足以验证当前本机链路没有在 Bridge / Codex / CC Switch request path 中把请求模型改错。但 CC Switch row 没有独立的 response model attestation，因此仍然是：

```text
provider_reported_model = unknown
backend physical model = unknown
```

不要写成“OpenAI 已明确确认最终物理模型就是 X”。

## Execution Modes

### `execution_mode=wait`

适合能在一次同步调用窗口内完成的短任务。Bridge 等待 Codex 进入终态并返回结果。

`wait_timeout_s` 是本地 Codex job 的最大运行时间：`codex_delegate` / session tools 默认 600 秒、schema 最大 1200 秒；它不是 Secure MCP Tunnel 的 HTTP command-response deadline。

### `execution_mode=background`

适合长任务。Bridge 会：

1. 在 spawn 前创建并原子持久化 session；
2. 启动受监管 Codex process tree；
3. process 进入 running 后快速返回；
4. 由调用方通过 `codex_session_status` 查询进度和最终结果。

长任务推荐 background，因为 Secure MCP Tunnel 的单次 command-response path 有独立的有限响应窗口。实测历史中该窗口约为 120 秒，但它不是 Bridge API 保证；不要让数分钟到数十分钟的 Codex task 依赖一次同步 RPC 保持连接。

background 不意味着更高权限、自动 retry、自动 fallback、无限运行或自动恢复 orphaned process。`wait_timeout_s` 在 background 中仍然生效。

## Sessions

Session store 默认位于配置文件旁：

```text
C:\Users\<user>\.codex-chatgpt-bridge\codex_sessions.json
```

该文件包含 prompt、路径、输出 tail 和执行 metadata，应按敏感本机运行记录保护。

### 两个 ID

- `bridge_session_id`：Bridge job/session identity；用于 status、idempotency、状态机和继续操作。
- `codex_session_id`：Codex thread/session identity；由 Codex `thread.started` / `session_configured` 事件获得，用于 Codex resume 和 Desktop thread。

二者不是同一个命名空间。Bridge ID 会在 Codex spawn 前产生；Codex ID 可能稍后才出现。

### Lifecycle states

| 状态 | 含义 |
| --- | --- |
| `starting` | metadata 已持久化，Bridge 正准备或正在 spawn Codex。 |
| `running` | Codex process 已启动，PID 和进程身份已记录。 |
| `completed` | Codex 正常退出，return code 为 0。 |
| `failed` | spawn/运行失败或 Codex 非零退出。 |
| `timed_out` | 达到本地 `wait_timeout_s`，Bridge 终止自己拥有的 process tree。 |
| `cancelled` | supervisor task 被取消且不是正常 Bridge shutdown。当前没有公开 MCP cancel tool。 |
| `interrupted` | Bridge shutdown/restart 中断了任务，或重启时原活动进程已不存在。 |
| `orphaned` | Bridge 重启时匹配的进程仍活着，但原 stdout/stderr pipes 无法安全接管。Bridge 不会自动重启或重新挂接它。 |

Windows 下每个 supervised Codex job 使用独立 Job Object；timeout/shutdown 只终止 Bridge 自己拥有的 process tree，不按进程名全局清理其它 Codex 任务。

## Idempotency

`codex_delegate`、`codex_session_start` 和 `codex_session_continue` 接受可选 `idempotency_key`：

- 同一个 key + 同一个 request fingerprint：返回原 session，不重复 spawn。
- 同一个 key + 不同请求：拒绝并返回 `IDEMPOTENCY_KEY_CONFLICT`。
- `idempotency_key=null`：保持旧行为；两个 start 请求会启动两个 job。

它特别适合 Tunnel/caller retry、网络超时后的重新查询和 background task。key 应由 caller 稳定生成；Bridge 不会用 prompt 文本猜测重复任务。

当前并发保护是单 Bridge 进程内的 lock，加上原子 JSON replace；它不是多个 Bridge 实例之间的跨进程锁。同一 config/session store 应只运行一个 listener。

## Persistent Codex Sessions

- 新建 session 时可以使用 `default / auto / manual`，并应用 model/reasoning override。
- continue/resume 当前不暴露 model 或 reasoning override。Codex CLI 接受相关 flags 并不等于实际切换语义已经可靠验证。
- 想换模型或 effort 时，显式启动新 session；Bridge 不会 silent switch、silent restart 或自动创建替代 session。
- 同一 Bridge session 正在运行时继续调用会被 `SESSION_ALREADY_RUNNING` 拒绝。

## Opening Bridge Sessions in Codex Desktop

Bridge 创建的 Codex 任务会产生真实 `codex_session_id`，对应本机 Codex thread。background 返回后先轮询 `codex_session_status`，直到 `codex_session_id` 非空。

当前 Windows Codex Desktop 已验证可用以下 deep link 打开 thread：

```powershell
$sessionId = "<codex_session_id>"
Start-Process "codex://threads/$sessionId"
```

注意：

- 必须使用 `codex_session_id`，不能使用 `bridge_session_id`。
- Desktop 必须能访问创建该 thread 的同一 `CODEX_HOME` / 本机 session 数据。
- 该 URL scheme 在当前 Windows Desktop build 中可用，但目前未在公开 OpenAI Docs 中发现稳定 API 承诺；升级 Desktop 后若失效，应先检查当前版本行为。
### Desktop history limitation

Bridge / `codex exec` 创建的 Codex thread 可以通过
`codex://threads/<codex_session_id>` 正常打开，但当前 Codex
Desktop 不保证这类 thread 持久显示在左侧历史列表中。

关闭 Desktop 后，该 thread 可能再次从可见历史中消失。
这不表示 thread 或 session 数据丢失。

需要恢复时：

1. 通过 `codex_session_list` / `codex_session_status` 找到
   `codex_session_id`；
2. 再使用 `codex://threads/<codex_session_id>` 打开。

Bridge session store 是 Bridge session 的 source of truth；
Codex Desktop 左侧历史列表不是。
## Current Tunnel Deployment

当前本机部署采用：

```text
ChatGPT Developer Mode App
  -> named OpenAI Secure MCP Tunnel
  -> tunnel-client managed runtime
  -> 127.0.0.1:8766 的 secret MCP endpoint
  -> Bridge
```

Runtime alias/profile 名为 `codex-chatgpt-bridge`。runtime key 通过 `file:` secret reference 读取；完整 target URL、connector secret 和 runtime key 不进入 README。Tunnel 只是 transport，不改变 Bridge grant、permission、sandbox 或 model policy。

Secure Tunnel 当前用于私有 developer-mode 连接，不等同于可公开分发的 plugin endpoint。若不用 Secure Tunnel，Bridge 也支持：

- bearer-protected `/mcp`；
- secret URL `/mcp/<connector-secret>`；
- named Cloudflare Tunnel 或其它稳定、受控的 HTTPS endpoint。

随机 `trycloudflare.com` quick tunnel 只适合短期 smoke test，不应作为长期 connector URL。

## Known Limitations

- 项目仍是 alpha，包版本为 `0.1.0`。
- Bridge 核心 CLI 的 grant 管理仍只有 add/replace，没有独立 list/revoke 命令；日常管理可使用独立的 Bridge Manager Agent。
- `tool_profile=delegate` 会隐藏 `grant_path`、`revoke_grant`、`list_grants`、`codex_session_start` 和 `codex_session_continue`；继续任务应走 `codex_delegate`。
- `target_paths` 是 delegated prompt metadata，不是独立 ACL；`danger_full_access` 也不是 grant-scoped OS sandbox。
- background 不提供自动 retry、自动 fallback、自动 orphan recovery 或公开 cancel tool。
- session store 的锁是单进程级；不支持多个 listener 安全共享同一个 store。
- model capability / routing hint 由 operator 配置；`verified_available` 当前为 unknown。
- `provider_reported_model` 与 backend physical model 当前不可独立证明。
- persistent continue 不能可靠切换 model/reasoning；需要新建 session。
- ChatGPT 可能缓存旧 MCP schema。服务端更新后，既有会话/App 可能仍看不到新字段，需要 refresh/reconnect/recreate 后重新 `tools/list`。
- ChatGPT host 可能在请求到达 Tunnel 前返回 `blocked_by_openai_safety_check`；修改本地 grant 或重启 Bridge 对该层无效。
- `/healthz` 正常不代表 session persistence、delegate、Tunnel 或 provider path 正常。
- Secure Tunnel 的同步 response deadline 与 Bridge `wait_timeout_s` 是两个独立时钟。
- 当前只有 macOS `install-launch-agent`，没有内置 Windows service installer。
- Codex Desktop deep link 是当前 build 的已验证行为，不是 Bridge API，也没有公开稳定性保证。

## Troubleshooting

遇到问题时按层排查，不要从最终 502 或 “Connection failed” 直接猜根因。

### 1. Bridge listener

```powershell
Invoke-RestMethod http://127.0.0.1:8766/healthz
codex-chatgpt-bridge doctor
```

检查 Python、Codex CLI、`rg`、config、grant 和 `enable_codex_tasks`。

### 2. Windows process identity

确认 listener 是正常 Windows 用户启动，不是 `<machine>\CodexSandboxOffline`。可在 PowerShell 查询 8766 listener owner：

```powershell
$bridgePid = (Get-NetTCPConnection -LocalPort 8766 -State Listen).OwningProcess
Get-CimInstance Win32_Process -Filter "ProcessId = $bridgePid" |
  Invoke-CimMethod -MethodName GetOwner
```

读接口正常但 delegate 500 / ChatGPT 502 时，优先检查 session store 目录的实际写入能力和 Bridge owner；不要先改 ACL。Bridge 当前没有内置 log-file 配置，前台运行时看 uvicorn stdout/stderr；若作为服务启动，由 operator 明确配置并保护日志文件。

### 3. Tunnel

```powershell
tunnel-client runtimes status codex-chatgpt-bridge --json
tunnel-client doctor --profile codex-chatgpt-bridge --explain
```

确认 runtime running/healthy/ready、profile 指向当前 Bridge、Tunnel 已关联正确 ChatGPT workspace。OpenAI Platform Tunnel 权限和 ChatGPT Developer Mode 权限是两套独立权限。`runtimes status --json` 会返回 `log_path`；只在本机查看该日志，不要把可能含 target URL 的原始 JSON/日志直接贴到聊天或 issue。

### 4. ChatGPT App / MCP schema

- 必须通过 `@` 菜单选择真实 App chip。
- 调用 `bridge_status`，确认 `restricted`、`delegate`、tasks enabled 和可见工具。
- 如需验证本地 schema，可在安装了 Bridge package 的 PowerShell 中执行以下调用；token 被读入变量但不会打印：

```powershell
$bridgeToken = python -c "import pathlib,tomllib; p=pathlib.Path.home()/'.codex-chatgpt-bridge'/'config.toml'; print(tomllib.loads(p.read_text(encoding='utf-8'))['auth_token'])"
$headers = @{ Authorization = "Bearer $bridgeToken" }
$body = @{ jsonrpc = '2.0'; id = 1; method = 'tools/list'; params = @{} } |
  ConvertTo-Json -Depth 5
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8766/mcp `
  -Headers $headers -ContentType 'application/json' -Body $body
Remove-Variable bridgeToken, headers, body
```

- 对比本地 `tools/list` 与当前 ChatGPT App 实际可见 schema；Tunnel ready 只证明 transport ready，不证明旧 ChatGPT 会话已刷新 schema。
- 字段缺失时刷新或重建同一个 App/Tunnel 连接，不必先重建 Tunnel ID。

### 5. Sessions and lifecycle

- 先查 `codex_session_list` 和 `codex_session_status`。
- background 早期 `codex_session_id=null` 可以是正常状态；继续轮询。
- `timed_out` 看本地 `wait_timeout_s`；ChatGPT 同步超时但 session 仍运行时，看 Tunnel deadline。
- restart 后的 `interrupted/orphaned` 不会自动恢复；不要重复 start，除非明确使用新的 idempotency key 和新任务语义。

### 6. Model routing

按证据层依次看：

```text
requested -> local_resolved -> CC Switch outbound -> provider response
```

不要用 allowed、argv、HTTP 200 或成功输出替代缺失的 provider/effective attestation。没有证据就保留 unknown。

### 7. Host-layer block

如果 ChatGPT 返回 `blocked_by_openai_safety_check`，说明请求没有到本机 Bridge。缩小任务、降低权限或拆分高风险操作；重启 Bridge、扩大 grant 或切换 `full_delegate` 不会解决这一层。

### 8. Secrets

不要公开：

- Bridge bearer token；
- connector secret 或完整 secret MCP URL；
- Tunnel runtime/admin API key；
- provider credential；
- `.env`、cookies、私钥或完整 session store。

## Development and Verification

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
ruff check .
pytest
```

当前审计基线：103 个 pytest cases 通过，Ruff check 通过。详细工程证据和历史 E2E 见 [Bridge v2 evolution / debugging document](docs/bridge-v2-evolution-and-debugging.md)。

## References

- [Agent install guide](docs/agent-install.md)
- [Bridge v2 evolution and debugging](docs/bridge-v2-evolution-and-debugging.md)
- [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
- [OpenAI tunnel-client](https://github.com/openai/tunnel-client)
- [License](LICENSE)
