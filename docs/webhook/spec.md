# NewCode Web UI Spec

## 背景与现状

NewCode 当前以 Python CLI 启动。`newcode.cli.main()` 读取配置并创建 Provider、基础工具注册表、MCP runtime/manager、SessionArchive 与 MemoryService；`run_conversation()` 再装配 PermissionManager、ContextManager、命令 dispatcher、Skill、Hook、SubAgent、Worktree、Teams 和 AgentLoop。CLI 循环使用同步 `input()`，并在消费 AgentLoop 的同步事件迭代器时向终端输出。CommandDispatcher 与 UIControl 已隔离命令解析和呈现，但 `run_conversation()` 仍承担会话服务装配及交互控制。

AgentLoop 负责多轮 Provider 请求、工具可见性与 Plan/Do 检查、Permission 检查、ToolScheduler、executor、结果回灌、Context、Memory、Hook 与协作能力。PermissionConfirmer 是同步协议；CLI confirmer 通过 `n`、`o`、`s` 分别拒绝、仅本次允许、本会话允许。SessionArchive 和 Memory 使用现有本地文件；Context artifacts 位于 workspace 内专用目录。MCP runtime 自行管理事件循环和连接。现有项目没有 Vue/Vite 前端、FastAPI 应用或 WebSocket 服务；`pyproject.toml` 未声明 FastAPI，uvicorn 即使出现在 lockfile 也不是项目直接声明的 Web 服务接口。

## 目标与范围

新增本机网页入口，复用现有 CLI 会话服务、Provider、AgentLoop、ToolScheduler、executor、Permission、CommandDispatcher、会话、Context 和 Memory。首版为单用户、单进程、固定 workspace；workspace 仅由启动时读取的既有配置确定。网页不得提供切换 workspace、配置文件或本机路径的接口。

计划通过 `newcode --web [--config <path>] [--web-port <port>]` 启动服务。端口缺省为 `8765`，只绑定 `127.0.0.1`；端口冲突时安全失败，不自动改绑外部地址。正式本机模式由 FastAPI 从同源提供 Vite 构建文件，浏览器 Origin 与服务实际 loopback origin 精确一致。开发模式由固定 Vite 地址 `http://127.0.0.1:5173` 提供页面，Vite 仅代理到本机 FastAPI；后端只允许该开发 Origin 与自身实际 Host，不接受任意 localhost 别名或未验证的转发 Host。两种模式都使用相同 token 认证及业务服务。网页不会替代 CLI，两个入口共用同一套业务会话服务与安全策略。

## 用户流程

网页显示当前会话记录、输入框、连接状态、session ID、Plan/Do mode、模型文本增量、工具开始/完成及安全错误。用户提交普通文本或已支持的 slash 命令；普通文本和 `/review` 固定输入沿既有 dispatcher 与 AgentLoop 流程运行。遇到 `require_confirmation` 时，页面显示脱敏后的工具名、受限参数摘要、原因和风险，提供拒绝、仅本次允许、本会话允许三项操作。用户可请求停止当前 turn。

网页支持 `/help`、`/compact`、`/clear`、`/plan`、`/do`、`/session`、`/sessions`、`/resume`、`/memory`、`/permission`、`/status`、`/review`；`/team` 仅在现有 Teams 配置和 runtime 可用时支持；已激活 Skill 的短命令沿现有 overlay 规则处理。`/exit`、`/quit`、`exit` 不用于关闭 Web 服务，网页须显示明确提示并提供断开连接操作。未支持或当前不可用的命令须给出稳定错误，不得转成普通 AI 输入。MCP、Skill、Hook、SubAgent、Teams 的可见性与启用条件沿用当前 CLI 配置和 AgentLoop 行为；不为网页另造执行路径。

## 架构与数据流

1. CLI 在启动时只读取 `--config` 和固定 Web 参数，使用既有配置构造共享 Application/ConversationService。当前 CLI 在 `main()` 与 `run_conversation()` 中交错的服务装配、交互适配及清理，需最小拆分：共享会话服务负责单一 ChatSession、Provider/registry、Permission、CommandDispatcher、Context、Memory、Hook、MCP、Skill、SubAgent、Worktree、Teams 和 AgentLoop 生命周期；TerminalAdapter 保留原来的输入、输出和确认行为；WebAdapter 仅收发结构化事件。具体抽取边界在 plan/task 中固定。
2. FastAPI asyncio loop 只处理连接、协议校验、认证和事件收发。每个已授权会话最多一个在途 turn；同步 dispatcher、AgentLoop 及其同步事件消费运行于一个有界专用 worker。一个被拒绝的忙碌请求不得入队或调用 Provider。
3. Worker 把 AgentEvent 和 UIControl 输出通过 `loop.call_soon_threadsafe` 写入有界 WebSocket event queue。队列由 WebSocket task 顺序发送。事件序号单调递增；工具事件按 AgentLoop 产生的调用顺序，不从其他线程写 ChatSession。
4. SessionArchive、MemoryStore、Context artifacts 使用相同固定 workspace 与既有路径规则。Web 不保存新的会话数据库。清理由 ApplicationService 的唯一 owner 按既有顺序执行一次；CLI 与 Web 不得重复关闭共用资源。

## WebSocket 协议

所有消息为 UTF-8 JSON object，字段采用严格 allowlist，拒绝未知字段。WebSocket 路径固定为 `/ws`。客户端首条消息为 `{type:"auth", token:string}`；通过认证后发送 `connection.ready` 和安全 session snapshot。

| 客户端消息 | 必填字段 | 语义 |
|---|---|---|
| `auth` | `token` | 仅连接初始化有效；token 不放 URL、日志或持久化内容。 |
| `turn.submit` | `request_id`, `text` | 普通文本或 slash 输入统一交给共享 ConversationService。 |
| `permission.respond` | `request_id`, `confirmation_id`, `tool_call_id`, `choice` | `choice` 只允许 `n`、`o`、`s`；须匹配当前待处理确认。 |
| `turn.cancel` | `request_id` | 仅设置当前 turn 的取消标志，不宣称底层 Provider/工具已被强制终止。 |
| `connection.ping` | 无 | 返回协议级 pong，不触发 AgentLoop。 |

`request_id` 为 1–128 个 ASCII 字母、数字、下划线或连字符；同一连接内不得复用。Web 不接受 `workspace_root`、配置路径、tool name/arguments、Permission mode 或任意执行操作字段。

服务端 envelope 固定为 `{type, seq, request_id?, session_id?, payload}`。`seq` 为连接内从 1 递增的整数。事件类型为：`connection.ready`、`session.snapshot`、`session.state`、`turn.accepted`、`turn.rejected`、`message.user`、`assistant.delta`、`tool.started`、`tool.finished`、`tool.error`、`permission.required`、`permission.resolved`、`command.output`、`command.error`、`assistant.final`、`turn.stopped`、`server.error`、`connection.pong`。所有 payload 采用版本化固定字段；异常仅输出稳定 code，不传完整 traceback、secret、headers、环境变量或任意路径。

每个 turn 的基本顺序是 accepted → user → 0..N 个模型/工具/确认事件 → final 或 stopped/rejected。不同 turn 不可交错。确认回复只有在 `request_id + confirmation_id + tool_call_id + session_id + session_generation` 全部匹配，且确认仍 pending、未过期时有效；成功或失败后的重复回复均返回 `confirmation_stale`，不得改变 Permission 状态。

## 并发、确认与取消

每个 ApplicationService 只有一个 ChatSession 和一个 turn worker。同一会话最多一个在途请求；第二个提交立即返回 `session_busy`，不缓冲、不改变 history。命令只有在 turn 空闲时执行。一次只允许一个 pending confirmation；确认等待上限 120 秒，超时、断连和取消都 fail closed 为拒绝，且绝不自动批准。

取消通过线程安全 Event 交给 AgentLoop。AgentLoop 在模型事件、工具阶段之间观察取消；同步 Provider 请求或正在执行的单个工具未必可被中断。请求仍运行时保持 session busy 和资源占用，不提前释放锁、不接受新 turn、不将其标记为已取消完成。断连时拒绝 pending confirmation 并请求取消；服务记录的已完成内容依照自然结束/关闭规则 checkpoint。重新连接时只恢复已持久化 session，不重放或自动恢复在途执行；仍有 worker 时显示 busy，允许查询状态或对原 request_id 请求取消。

每个入站 WebSocket frame 最大 64 KiB，`turn.submit.text` 最大 16,000 Unicode 字符；每连接最多一个 active turn 和一个 pending confirmation。出站队列最多 256 个 event 且最多 1 MiB，单个 event payload 最多 16 KiB；发生背压时取消 turn、关闭连接并输出可行的 `event_queue_full` 诊断，不静默丢失确认或终态事件。服务器最多接受一个已认证控制连接；其余连接收到 `session_busy`。API 和 event 文本采用脱敏与长度限制。

## Permission 与安全边界

- PermissionManager、hard denylist、workspace sandbox、规则顺序、Plan/Do、Skill whitelist、ToolScheduler、executor 和 MCP checks 保持唯一授权链。前端按钮只能回答待确认请求，不能产生 ALLOW、绕过拒绝或调用工具。
- `n/o/s` 分别映射为既有拒绝、ConfirmationScope.ONCE、ConfirmationScope.SESSION。SESSION grant 只存在当前 Web Application 的 PermissionManager session state，不跨 session、resume、进程或 Webhook scope 恢复；刷新页面不重置该状态。
- Permission 描述仅发送脱敏、截断后的参数摘要，不发送原始环境变量、key、完整命令输出、MCP headers 或异常堆栈。API key 只存在后端 Provider 构造路径，不进入 HTML、JS bundle、WebSocket、浏览器存储或日志。
- 服务只绑定 127.0.0.1。HTTP Host 与 WebSocket Origin 必须精确匹配实际 loopback origin；拒绝缺失 Origin、外部 Origin、wildcard CORS 和 Host 混淆。正式模式仅接受服务实际同源 Origin；Vite 开发模式仅额外接受固定 `http://127.0.0.1:5173` Origin，FastAPI Host 仍须匹配实际 loopback 服务 Host。每个服务进程生成高熵访问 token，只向启动终端显示一次；用户必须手动复制并输入页面，token 仅保存在页面 JavaScript 内存，不进入 URL、localStorage、sessionStorage 或持久化内容。同进程刷新/重连需重新输入 token；服务重启后旧 token 失效，用户从新启动终端复制新 token。错误认证关闭连接并限速。
- 服务端检查请求 frame 大小、消息类型和字段；未知或额外路径参数拒绝。前端将模型、用户和工具文本按纯文本或经过严格 allowlist 的 Markdown 渲染；禁止对未清洗内容使用 `v-html` 或执行 HTML/脚本。外链默认不自动加载。
- 固定 workspace 来源是启动配置；任何 Web/API/WS/Webhook 请求中的 workspace、配置或文件路径字段一律拒绝。Worktree child `run_command` 与 Git 写限制保持 fail closed；网页不是 OS sandbox。

## 持久化与资源生命周期

新建会话、`/clear`、`/resume`、checkpoint、Context artifact cleanup、MemoryService、Hook、SubAgent、Worktree、MCP lifecycle 复用当前 CLI 语义。共享 ApplicationService 对每个资源只登记一个 cleanup owner，并覆盖正常关停、启动异常、WebSocket 断连、请求异常和 server lifespan shutdown。关停先停止接收 turn、拒绝 pending confirmation、设置取消并以最多 1 秒预算等待当前 worker；未停止则保留 busy/owner 事实，不伪报停止。之后按既有 owner/order 尽力清理，单步失败不跳过其他服务；MCP/Memory/Context 等不可在其执行线程仍可能调用时被提前释放，无法安全关闭时记录稳定的本地诊断并由进程终止收尾。已完成 turn 及关闭前写既有 SessionArchive；断连不承诺保存未完成模型请求或自动继续副作用。

## Webhook（独立后续 Phase）

Webhook 是独立 HTTP POST 接收入口，不是普通页面、WebSocket 或 slash command。固定路径 `/api/webhook/v1/turn`，默认关闭；本章第一版只要求通过本机 HTTP fixture/loopback client 验收，不要求公网代理、隧道、外部发送方或公网部署。服务仍默认绑定 127.0.0.1；本机测试不代表外部可达性已验证。

身份认证使用用户设置的 `NEWCODE_WEBHOOK_SECRET` 对 `method + path + timestamp + nonce + idempotency_key + body_sha256` 计算 HMAC-SHA256，常量时间比对。直接拼接的可解析性依赖并锁定以下校验：method 必须为 `POST`、path 必须为固定 `/api/webhook/v1/turn`、timestamp 恰为 10 位 ASCII 数字、nonce 恰为 32 位小写十六进制、idempotency key 为 1–128 位 `[A-Za-z0-9._:-]`、body digest 恰为 64 位小写十六进制；固定长度字段和固定 path/method 使 key 与 digest 可从末尾唯一分界。修改任一校验时必须重新证明编码唯一性。timestamp 与服务器时间偏差最多 300 秒，nonce 进程内最多保留 10 分钟并限制 10,000 项。相同幂等键和正文的合法重试须生成新 timestamp、新 nonce 并重算签名；completed 返回缓存响应，running/outcome_unknown 不重放业务操作。请求 JSON body 严格只允许 `{"input": string}`，input 上限 8,000 字符；不接受 workspace、路径、tool、Permission 或模式字段。

Webhook 与网页控制共享会话 busy gate 和 ConversationService。取得 gate 后先在当前 SessionArchive 的版本化 metadata 中原子登记 idempotency key、body digest 与 `running` 状态，再开始 AgentLoop；同 key 同 digest 已完成时返回缓存的安全结果，不重新执行；同 key 不同 digest 返回 `idempotency_conflict`；已在执行或历史 `running/outcome_unknown` 返回 409，不重试业务操作。完成后通过一次 checkpoint 同时保存对话与有界 receipt 结果。崩溃或 checkpoint 失败时 receipt 保持 `outcome_unknown`，后续只报告需人工核对，不盲目重放；这只去重请求投递，不保证 LLM 或外部工具副作用 exactly-once。receipt 最多 128 项/每项 8 KiB，超限拒绝新请求，不淘汰仍可能重放的条目。

Webhook 每个 turn 使用独立 PermissionManager 副本，不修改共享网页/CLI manager；副本继承 mode、持久化规则和 load diagnostics，但无 session allow，并使用非交互 DenyByDefaultConfirmer。Hook shell 在规则事件入队时捕获当前 turn 的独立 Permission 快照。既有规则明确 ALLOW 仍有效，`require_confirmation` 一律拒绝、零工具副作用，不调用浏览器或终端 confirmer、不自动批准。响应：签名/nonce错误 401，body错误 422，忙碌/冲突/unknown 409，身份缺失/关闭 503，收据容量满 503 `webhook_receipt_capacity`，完成 200，执行超时 504 并设置取消、保留 busy 到真实停止；稳定 JSON 只返回 request ID、状态、脱敏限长最终答复及安全错误 code。敏感头/签名/secret 不记录、不回显。

收据容量最多 128 条未过期记录；completed 在 30 天后可按正常过期策略清除，running/outcome_unknown 永不自动淘汰。容量满时只记录固定本地诊断码 `webhook_receipt_capacity` 并拒绝新请求；运维人员应停止服务、备份 SessionArchive，离线检查版本化 metadata 中的 key hash、body digest、status、request ID 和更新时间，并与会话 transcript/workspace 副作用人工核对。只有经人工确认结论且另行批准的维护流程才可处理未决记录；当前版本不提供自动删除/重置能力。无法确认结果时保留记录并继续拒绝新增请求，不能用新幂等键声称消除了旧副作用。

## 错误模型

固定可见 code 至少包括：`web_auth_required`、`web_origin_forbidden`、`web_message_invalid`、`web_input_too_large`、`request_id_invalid`、`request_id_reused`、`session_busy`、`confirmation_stale`、`confirmation_expired`、`permission_denied`、`turn_cancel_requested`、`event_queue_full`、`command_unsupported`、`session_restore_failed`、`provider_error`、`tool_error`、`web_start_failed`、`webhook_disabled`、`webhook_auth_failed`、`webhook_payload_invalid`、`webhook_replay`、`idempotency_conflict`、`webhook_outcome_unknown`、`webhook_receipt_capacity`。不得将原始异常文字当 code 或返回。

## 非目标

- 不重写 AgentLoop、Provider、工具、Permission 或终端 CLI；不增加数据库、账号系统、Redis、Celery、微服务、远程 workspace 管理或多用户协作。
- 不允许浏览器直接执行工具、shell、MCP、Skill、Hook 或 Git，也不实现浏览器内任意文件浏览。
- 不承诺断线后继续未完成 turn，不强制终止同步 Provider/工具线程，不宣称 Worktree 是 OS 沙箱。
- 不默认公开绑定外部地址，不自动配置公网 TLS、DNS、代理、隧道或 CORS。
- 不新增模型能力、独立任务队列、Webhook 平台或重复的命令体系。

## 验收标准与测试范围

1. CLI 原有启动、命令、事件顺序、确认、session 生命周期、各 integration 和 cleanup 经共享服务抽取后回归不变。
2. Web 正常输入走真实共享 dispatcher/AgentLoop/Permission/executor 路径；fake Provider 证明文本增量、工具开始/结束、最终事件、context/memory/session 均按顺序发生。
3. `n/o/s` 分别产生拒绝/once/session；拒绝、超时、取消、断连、旧 request ID、旧 session generation 和重复确认均不执行或不重复授权。
4. 重复请求忙碌拒绝；同步工作不阻塞 FastAPI event loop；取消时不提前释放执行占用；队列满不静默丢事件。
5. Origin、Host、token、字段 allowlist、大小限制、XSS 渲染、secret 不泄漏和固定 workspace 均有正反测试。
6. 会话、`/clear`、`/resume`、Context、Memory、Skill、Hook、MCP、SubAgent、Teams（配置可用时）复用同一服务并覆盖既有回归；不支持行为显示明确结果。
7. 必有五类流程测试：正常输入；非法输入；注入 workspace/path 字段的路径不匹配；Provider/tool 人为错误和权限拒绝；新 archive/store 对已保存数据的再次读取。
8. Webhook 专项在网页 Phase 通过后实施；覆盖签名错误、重放、幂等、忙碌、权限确认拒绝零执行、超时/崩溃 `outcome_unknown` 与本地代理边界。
9. 最终 fake Provider 前后端联调和真实浏览器验收；真实模型调用单独标记为需用户凭据与外部服务，不作为 fake 测试结论。全量 compileall/pytest 及前端 typecheck/build 只在最终 Phase 统一执行。
