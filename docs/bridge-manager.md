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
- Tunnel alias、session UUID 和 Desktop URI 都经过严格验证；外部命令使用参数数组，不经过 shell interpolation。
- Tunnel 原始 status JSON、命令输出、完整 target URL 和 credentials 不会进入 Manager 状态输出。
