# NewCode Web UI 实施计划

## 架构与当前边界

当前唯一用户入口是 `newcode.cli.main()` / `run_conversation()`；CLI 同时持有服务装配、同步输入/输出、命令处理、权限确认和 cleanup。AgentLoop 是同步事件迭代器，不能直接在 FastAPI asyncio loop 中消费。CommandDispatcher 已提供解析/execute 与 UIControl；PermissionConfirmer 是同步接口。故首要工作是抽出共享 Application/ConversationService，把 CLI 降为 TerminalAdapter，再由 WebAdapter 调用相同服务。

新增 FastAPI Web runtime、固定协议/认证/限额模块与 Vue 3 + Vite + TypeScript + Element Plus 前端。FastAPI/Uvicorn 需作为 Python 直接依赖声明并锁定；当前 `pyproject.toml` 没有 FastAPI，`uvicorn` 在 lockfile 出现不代表可直接依赖。当前无 frontend package manifest，首版新增独立 `web-ui/` package。正式本机由 FastAPI 同源托管 `web-ui/dist`；开发时 Vite 固定为 `http://127.0.0.1:5173` 并代理至 loopback FastAPI，后端精确允许该 Origin，不接受其他 localhost 别名。两种部署使用同一认证流程。Webhook 只以本机 HTTP fixture/loopback 请求验收，不要求公网代理或部署。不增加数据库和外部队列。

## 核心对象与接口

### ApplicationService

持有单 workspace 的共享配置、Provider、工具 registry、Permission 基础策略、ChatSession、SessionArchive、ContextManager、MemoryService、CommandDispatcher/CommandRuntime、Skill、Hook、MCP、SubAgent、Worktree、Teams 和 AgentLoop 工厂。一个实例仅服务一个控制 session；所有 session 操作由同一串行 gate 保护。Factory 创建资源，ApplicationService 是它们的唯一生命周期 owner。

### ConversationController

- `submit(text, request_id, interaction, sink) -> TurnHandle`：同步解析 Dispatcher。空输入不启动；普通文本与 AI_PRESET 转成 AgentLoop 输入；本地命令执行并发出 UIControl 事件；不支持命令返回错误。
- `run_agent_input(text, request_id, mode, permission_channel, sink, cancel_event)`：只在 turn worker 调用，逐项转发现有 AgentEvent，不修改其安全顺序。
- `snapshot() -> SafeSessionSnapshot`：只返回当前 session ID、mode、busy/connection state 与脱敏、长度受限的可见历史。
- `respond_confirmation(binding, choice)`：只释放唯一匹配的 pending confirmer。
- `cancel(request_id)`：设置协作式取消标志，不释放 worker lease。
- `close(reason, wait_budget=1.0)`：拒绝新请求、取消/拒绝等待项、有限等待和调用唯一 cleanup owner。

### WebPermissionConfirmer

同步实现既有 PermissionConfirmer。在 worker 线程注册 `{confirmation_id, tool_call_id, request_id, session_id, generation, expires_at}` 后等待 Condition/Future；WebSocket task 通过 thread-safe broker 返回 `n/o/s`。只有完整绑定仍 pending 时消费一次；超时、断连、取消和 shutdown 都返回 deny。Webhook 使用独立 no-session-grant 的 deny-by-default PermissionManager/confirmer。

### WebSocket envelope

客户端固定 `auth`、`turn.submit`、`permission.respond`、`turn.cancel`、`connection.ping` 五类。服务端固定 `connection.ready`、`session.snapshot/state`、`turn.accepted/rejected`、`message.user`、`assistant.delta/final`、`tool.started/finished/error`、`permission.required/resolved`、`command.output/error`、`turn.stopped`、`server.error/pong`。所有 envelope 带 `type/seq`；有 turn 时带 `request_id` 与 session ID。字段严格 allowlist，协议版本在连接 ready 中公布。

## 线程与事件流

每个 ApplicationService 使用容量为 1 的专用 turn worker，异步 FastAPI handler 不直接执行同步 AgentLoop 或同步工具。一次只接收一个 turn。线程事件以 loop.call_soon_threadsafe 写入 `asyncio.Queue(maxsize=256)`，另以 serialized-byte cap 1 MiB 控制内存；单 event <=16 KiB。队列满则取消 turn、断开 socket并记录稳定错误，不能静默丢 permission/final event。取消通过 `threading.Event`；当前阻塞 Provider/tool 完成前 worker/session/资源保持占用。

## Web 安全启动

- 命令 `newcode --web [--config path] [--web-port 8765]`；workspace 只来自加载后的固定 AppConfig。host 不可选，只绑定 127.0.0.1；端口验证范围 1024–65535，默认 8765，绑定失败退出。
- 随机 token 使用 CSPRNG，每进程生成并在启动终端显示一次，由用户复制后手动输入页面；页面只在 JavaScript memory 持有，刷新/重连需重新输入，服务重启后旧 token 失效并须复制新启动终端显示的 token。token 不进 URL、localStorage/sessionStorage、日志或 archive。WebSocket 第一帧认证，HTTP/static 不返回配置或 secret。
- Origin/Host 精确 allowlist，同源 production；dev 仅允许固定 127.0.0.1:5173。禁止 wildcard CORS、缺失 Origin 和未经校验的 proxy headers。
- FastAPI request parser 设置 frame/body 限额；不依赖前端限额保证后端资源安全。

## CLI 共用改造

将 `main()` 当前配置/Provider/registry/MCP 创建与 `run_conversation()` 当前 session/permission/context/memory/commands/hooks/skills/subagents/worktrees/teams 创建和清理，抽为 `newcode/application.py` 中可注入的 Factory/Service。CLI 保持同样的同步终端 adapter、`input()`、`CLIUIControl` 和 confirmer 语义。Web 只调用共享 ConversationController；不得复制 AgentLoop/权限/命令业务逻辑。CLI 原有资源关闭 owner 改由 service 明确承接一次，`main` 不再重复关闭已转移的资源。

## Webhook 独立子系统

在 Web 基础功能完成后加入固定 HTTP route 与 `WebhookAuthenticator/IdempotencyLedger`。ledger 扩展当前 SessionArchive JSONL versioned metadata/checkpoint，原子保存 `running/completed/outcome_unknown` receipt；不建立独立任务队列或 database。Webhook 使用相同 controller/busy gate，但独立的 noninteractive PermissionManager state，禁止继承 browser session allow。默认关闭和 loopback bind；外部可达性由用户管理的安全 tunnel/proxy提供。

## 文件组织

```text
newcode/application.py          # CLI/Web 共用的服务装配、ConversationController、唯一生命周期 owner
newcode/cli.py                  # 增加 --web 并将 CLI 适配到共享服务
newcode/web/__init__.py
newcode/web/app.py              # FastAPI app/lifespan、loopback routes、静态资源
newcode/web/protocol.py         # WS schema、事件 envelope、序号、严格字段校验
newcode/web/security.py         # Origin/Host/token、限流和大小边界
newcode/web/permissions.py      # 同步 web confirmer 与 request binding
newcode/web/transport.py       # bounded worker/event queue、disconnect/cancel
newcode/web/serialization.py   # 安全 Session/Tool/Permission event projection
newcode/web/webhook.py          # 后续 Phase 的 HMAC/nonce/idempotency adapter
web-ui/package.json             # Vue/Vite/TS/Element Plus scripts/dependencies
web-ui/vite.config.ts           # 固定本机开发代理
web-ui/src/                     # App、WebSocket client、聊天/工具/权限视图
web-ui/dist/                    # build output，不提交构建产物或 secret
```

## Phase 与依赖

### Phase 1：共享会话服务与 CLI 保持兼容（T1–T4）

抽取 Composition/ApplicationService 和 ConversationController，支持可注入 interaction sink/confirmer，CLI 转为 adapter；先不启动 Web server。风险是 CLI 生命周期和输出顺序回归。退出门：既有 CLI/AgentLoop/Command/Permission/Session/Context/Memory/MCP/Hook/Skill/SubAgent/Teams 相关 targeted tests 通过。

### Phase 2：FastAPI、WebSocket、安全及权限桥接（T5–T9）

添加依赖与本机 server entry、认证、协议、单 turn worker、有界队列、确认 broker、取消和断连处理。风险是线程与 asyncio 间竞态、stale approval、未停止 worker。退出门：fake Provider/TestClient覆盖协议与拒绝路径；无 sync AgentLoop 阻塞 ASGI loop。

### Phase 3：Vue UI 与命令/session 用户流程（T10–T13）

建立 Vue 3 + Vite + TS + Element Plus，接 WS，渲染 transcript/events/permission/mode/session/connection，支持 slash 与保存恢复。风险是 XSS、事件乱序与断连后的重复提交。退出门：前后端 fake Provider 联调、前端 typecheck/build 和命令兼容通过；真实浏览器操作留在 Phase 5。

### Phase 4：独立 Webhook 接收入口（T14–T16）

新增默认关闭 HMAC-authenticated POST、请求 schema、nonce/replay、持久 idempotency receipt、busy/timeout 与 noninteractive Permission。HMAC 六字段直接拼接仅在 method/path 固定、timestamp=10 位、nonce=32 位、idempotency key 1–128 个受限 ASCII 字符、body digest=64 位时使用；同 key 重试必须用新 timestamp/nonce 并重新签名。Webhook 每 turn 注入独立 PermissionManager 副本，不改共享 manager；异步 Hook shell 入队时捕获该 scope。128 条上限触发固定 `webhook_receipt_capacity` 本地诊断和 503；completed 30 天过期，未决记录不自动淘汰，需停服备份后人工核对。依赖 Phase 1–3；风险是 side effect 后 crash 的 outcome unknown。退出门：fake/local HTTP fixture证明身份、去重和权限失败零副作用；不接外网。

### Phase 5：最终回归与验收（T17–T19）

完成五类指定测试、现有 CLI 回归、全量 pytest/compileall、前端 build/typecheck、真实浏览器验收与安全边界审计。真实模型请求独立记录；没有凭据时仅记录未验证。Webhook 与 Web UI 分别验收，不混称。

## 关键风险与验证

| 风险 | 控制及证据 |
|---|---|
| 同步 AgentLoop 卡住 ASGI | 单独 worker、Event Queue、cancel event；测试中 WebSocket ping/连接继续响应，同时 turn 标记 busy。 |
| stale/重复 Permission 回复 | request/tool/confirmation/session/generation 绑定及一次性消费；负向测试断言 executor 调用次数为零。 |
| 断连后错误释放 | worker lease 直到真实返回；测试使用阻塞 fake tool 证明新请求仍 busy。 |
| 本机网页攻击 | loopback bind + 精确 Host/Origin + token + frame/body 限额；跨源、缺 token、DNS rebinding 风格 Host 全拒绝。 |
| 事件与持久数据泄漏 | projection 脱敏/截断，纯文本渲染，不发 raw traceback/key/header；用金丝雀 secret 检查 WS、日志与 archive。 |
| webhook 重放/不确定副作用 | HMAC timestamp+nonce、durable key/body digest、running/outcome_unknown；故障注入确认不会盲目第二次执行。 |

真实模型、第三方 MCP、外部 Webhook 发送方、公网 tunnel 不作为自动化测试依赖；可用本机 fake Provider、fake transport、HTTP fixture、临时 home/workspace 和真实浏览器测试。
