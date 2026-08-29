# Bridge Manager Agent v1

Bridge Manager 是冻结的 Codex ChatGPT Bridge v2 之外的日常运维入口。它把受支持的自然语言请求映射为固定 `ManagementAction`，再由 deterministic policy/executor 执行。它不会让 LLM 生成或运行任意 shell 命令。

## 安装与入口

```powershell
uv sync --extra dev
uv run codex-chatgpt-bridge-manager --help
```

默认读取 `~/.codex-chatgpt-bridge/config.toml`，默认只管理 Tunnel alias `codex-chatgpt-bridge`。如需指定现有配置或二进制：

```powershell
uv run codex-chatgpt-bridge-manager `
  --config C:\path\to\config.toml `
  --tunnel-alias codex-chatgpt-bridge `
  --tunnel-client-bin C:\path\to\tunnel-client.exe `
  ask "检查 Bridge"
```

Manager 只管理已存在的 Tunnel runtime/profile；它不会创建 Tunnel、修改 Tunnel ID、key、connector secret、endpoint、authentication 或 provider。

## Conversational Agent

会话式入口在设计上有两条职责清晰的路径：

```text
Bridge/Tunnel lifecycle backend
Codex execution context → local Manager CLI → Existing ManagerService → Bridge/Tunnel

grants/sessions/model/security/other typed management
User → Codex Bridge Manager Agent → Manager MCP → Existing ManagerService
```

Agent 示例位于 [`examples/codex-agents/bridge-manager.toml`](../examples/codex-agents/bridge-manager.toml)。它符合当前 Codex 的 standalone custom Agent TOML 格式。Bridge/Tunnel 的 status、start、stop、restart 对应已安装的 `codex-chatgpt-bridge-manager action <action>`；当前本机的 Tunnel 命令还通过 CLI 已有的 `--tunnel-client-bin D:/agentstart/study/.tools/tunnel-client/bin/tunnel-client.exe` 指向既有二进制。其他部署如果已将 `tunnel-client` 加入 PATH，可以省略这个全局参数；否则应在 Agent TOML 中填写该部署的既有二进制路径。

### 当前 Windows + Codex Desktop build 的实测限制

在当前实测的 Windows + Codex Desktop build 中，即使只对 `bridge-manager` custom Agent 设置 `sandbox_mode = "danger-full-access"`，该 Agent 内 Manager CLI 的实际 Windows 执行身份仍然是 `<machine>\CodexSandboxOffline`。因此，custom Agent 的 `sandbox_mode` 不能被当作 Windows OS user identity 的选择器，`danger-full-access` 也不能描述为“正常 Windows 用户 execution context”。Codex 的 [Windows sandbox 文档](https://learn.chatgpt.com/docs/windows/windows-sandbox)说明的是 sandbox 的权限与隔离机制；这里记录的是当前 build 上进一步得到的本机实测结果，不应扩大为所有 Codex 版本的永久结论。

当前失败链路是：

```text
bridge-manager custom Agent
→ <machine>\CodexSandboxOffline
→ codex-chatgpt-bridge-manager CLI
→ Existing ManagerService
→ 拒绝启动长期 Bridge/Tunnel
```

这说明限制来自 custom Agent 的实际 Windows 执行身份，而不是 Manager CLI、`ManagerService` 或 Bridge/Tunnel lifecycle action 不支持启动。CLI 路径在架构上仍然不依赖 Bridge、Tunnel 或 Manager MCP 已经运行，但当前 `bridge-manager` custom Agent 无法凭 `danger-full-access` 获得完成 cold bootstrap 所需的执行身份。

当前已验证的运行方式是：

- Bridge/Tunnel 全部停止时的 cold bootstrap，由普通 Codex 会话使用本机已经验证可工作的直接启动路径完成。
- `bridge-manager` Agent 不承担 Bridge/Tunnel 全关闭状态下的 bootstrap；它继续用于 grants、sessions、Bridge/Tunnel status、model/security status 等管理能力。
- 不通过修改 ACL、放宽 Bridge 安全策略或把 `danger-full-access` 解释成正常用户身份来绕过该限制。

Manager MCP 保留，并继续由 Codex 按需启动，但在 Agent TOML 中是 `required = false`。Bridge/Tunnel lifecycle 的实际后端仍是 Manager CLI，不会回退到 Bridge v2 的 `bridge_status`、`codex_delegate` 或 session tools；但这项架构独立性不改变上面的 Windows execution identity 限制。Manager v1 的 18 个 `ManagementAction`、grant policy、process/session adapters 与 `ManagerService` 均保持原样；只有 Tunnel adapter 为当前 client 补了下述既有 runtime 参数复用。

当前 `tunnel-client` 的 connect 需要显式携带既有 local MCP target、Tunnel ID 和 runtime key reference。Manager 只从现有 runtime status 复用经过验证的 loopback `/mcp/<secret>` target 与 `tunnel_id`，并从 Bridge 配置目录复用既有 `tunnel-runtime.key` 的 `file:` 引用；它不会返回 target、读取 key 内容、要求 `OPENAI_ADMIN_KEY`，也不会创建或更换远程 Tunnel。这个兼容层仍由 Manager CLI 调用，Agent 不直接运行 `tunnel-client`。

先让两个 console entrypoint 都在 PATH 中可用。开发目录可使用 editable tool 安装：

```powershell
uv tool install --editable .
codex-chatgpt-bridge-manager --help
codex-chatgpt-bridge-manager-mcp --help
```

将示例作为个人 Agent 安装时，由用户手工复制，不需要本项目自动修改 `~/.codex`：

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.codex\agents" | Out-Null
Copy-Item examples\codex-agents\bridge-manager.toml `
  "$env:USERPROFILE\.codex\agents\bridge-manager.toml"
```

也可以复制到项目的 `.codex/agents/bridge-manager.toml`，只为该项目启用。若希望在普通 Codex 会话中全局注册同一个 MCP，而不是使用 Agent TOML 内嵌配置，可手工执行：

```powershell
codex mcp add bridge-manager -- codex-chatgpt-bridge-manager-mcp
```

Agent TOML 内已经包含可选的 MCP 配置，两种方式无需重复使用。安装后让 Codex 使用 `bridge-manager` Agent；进入该 Agent 会话后可以直接使用以下已验证的管理能力：

```text
检查 Bridge
查看 workspace grants
把 D:\paper 加入 workspace
把 study 的 write 打开
检查 Tunnel
打开最近的 Bridge 会话
```

Manager CLI 对组合 lifecycle 的固定编排仍是：启动执行 `bridge_status → bridge_start（如需）→ bridge_status → tunnel_status → tunnel_start（如需）→ bridge_status + tunnel_status`；关闭执行 `tunnel_stop → bridge_stop → tunnel_status + bridge_status`；重启执行 `tunnel_stop → bridge_restart → bridge_status → tunnel_start → tunnel_status`。这些 action 和顺序没有失效，但在当前 build 上，Bridge/Tunnel 全关后的“开启 bridge 和 tunnel”必须从本机已验证可工作的普通 Codex 会话直接启动路径发起，不能把 `bridge-manager` custom Agent 视为 cold-bootstrap 入口。

新增 grant 会先 plan，并按既有 Manager 默认值创建 `read=true, write=false, execute=false`。普通降权或默认只读新增可在同一轮 apply。提权时，Agent 会先展示类似结果：

```text
current: read=true write=false execute=true
desired: read=true write=true execute=true
delta: write false → true
```

然后停止并等待下一条明确确认。`apply_grant_change` 只接受当前 MCP 进程内未过期的 `plan_id`；该 ID 绑定 operation、canonical path、old state 和 new state。确认成功后只使用一次，执行前由现有 `GrantRepository` 重新读取真实配置；状态已变化时拒绝旧 plan，并要求重新 plan。plan 阶段不会修改配置。

MCP 仍只暴露固定 typed tools：Bridge/Tunnel typed management、grant list/plan/apply、session list/get/open，以及 Manager 状态。它继续服务 grants、sessions、model/security status 和其他 typed management，但不作为当前 custom Agent 的 cold-bootstrap 保证。MCP 不提供 arbitrary shell 或 arbitrary command。`open_bridge_session(selector="recent")` 继续读取 Bridge session store，并复用 `codex_session_id → codex://threads/<uuid>`；不会创建 session database，也不会修改 Codex Desktop history/index。

## 日常操作

检查、启动、停止或重启 Bridge：

```powershell
uv run codex-chatgpt-bridge-manager ask "检查 Bridge"
uv run codex-chatgpt-bridge-manager ask "启动 Bridge"
uv run codex-chatgpt-bridge-manager ask "停止 Bridge"
uv run codex-chatgpt-bridge-manager ask "重启 Bridge"
```

查看 workspace grants：

```powershell
uv run codex-chatgpt-bridge-manager ask "查看 workspace grants"
```

把 `D:\paper` 加入 workspace。未声明权限时固定创建只读 grant：

```powershell
uv run codex-chatgpt-bridge-manager ask "把 D:\paper 加入 workspace"
```

结果是：

```text
read=true
write=false
execute=false
```

关闭已有 `study` grant 的 write 是明确降权，会直接执行并 read back：

```powershell
uv run codex-chatgpt-bridge-manager ask "把 study 的 write 关掉"
```

再次打开 write 是提权。Manager 会展示 current、desired 和精确 delta，然后只接受针对这次变化的 `是`、`允许`、`确认` 或 `授权`；`继续`、`你看着办`、`试试看` 等回答不会触发 mutation：

```powershell
uv run codex-chatgpt-bridge-manager ask "把 study 的 write 打开"
```

确认上下文只存在于当前 Manager 进程，绑定 action、canonical path、old grant 和 exact new grant；执行前再次读取真实配置。配置已变化、path 不匹配或权限 delta 不匹配时 fail closed。

列出和打开 Bridge session：

```powershell
uv run codex-chatgpt-bridge-manager ask "列出最近 Bridge 会话"
uv run codex-chatgpt-bridge-manager ask "打开最近的 Bridge 会话"
uv run codex-chatgpt-bridge-manager ask "打开 Bridge 会话 <bridge_session_id>"
```

Manager 直接读取 Bridge 的 `codex_sessions.json`，寻找已验证的 `codex_session_id`，并通过 `codex://threads/<uuid>` 调用 Windows Desktop。它不维护重复 session index，也不修改 Codex Desktop history。

查看安全与模型状态：

```powershell
uv run codex-chatgpt-bridge-manager ask "查看 Bridge 安全状态"
uv run codex-chatgpt-bridge-manager ask "查看模型配置"
```

安全状态只显示 `trust_mode`、`tool_profile`、Codex tasks、grants 以及 secret 是否 configured；不显示 secret 值。模型状态区分配置 policy 与最近 session 的 `requested`、`local_resolved`、`provider_reported`、`effective` provenance，未知值保持 unknown/`null`。

## 结构化调用

自动化调用可以绕过自然语言 parser，但不能绕过相同 policy：

```powershell
uv run codex-chatgpt-bridge-manager action grant_add `
  --arguments '{"path":"D:\\paper"}'

uv run codex-chatgpt-bridge-manager action session_status `
  --arguments '{"session_id":"00000000-0000-0000-0000-000000000000"}'
```

支持的 action：

```text
bridge_status bridge_start bridge_stop bridge_restart
tunnel_status tunnel_start tunnel_stop tunnel_restart
grant_list grant_add grant_modify grant_revoke
session_list session_status open_recent_bridge_session open_bridge_session
model_status security_status
```

## 安全边界

- 新增 grant 默认只读；显式新增 write/execute、权限 false→true、scope 扩大等都必须逐次确认。
- revoke、scope 缩小、write/execute true→false 在用户明确请求后可直接执行。
- Grant adapter 只修改 canonical identity 对应的一条 TOML grant，保留其余配置与 secret，使用 optimistic fingerprint、Manager lock、atomic replace 和 read-back verification。
- Bridge 只停止配置端口上的单个已验证 listener PID；不会执行 `taskkill /IM python.exe` 或 `taskkill /IM codex.exe`。
- Bridge/Tunnel 长期启动在当前或目标 owner 为 `<machine>\CodexSandboxOffline` 时会被拒绝。
- 当前 Windows + Codex Desktop build 中，custom Agent 的 `sandbox_mode = "danger-full-access"` 不会把实际 Windows 执行身份从 `<machine>\CodexSandboxOffline` 切换为正常用户；该结论只记录当前 build 的实测边界。
- Tunnel alias、session UUID 和 Desktop URI 都经过严格验证；外部命令使用参数数组，不经过 shell interpolation。
- Tunnel 原始 status JSON、命令输出、完整 target URL 和 credentials 不会进入 Manager 状态输出。
