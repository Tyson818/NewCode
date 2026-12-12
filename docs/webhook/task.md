# NewCode Web UI 原子任务

## 执行约定

- 严格依赖 `spec.md` 与 `plan.md`，Phase 1→5 顺序执行；每 Phase exit gate 通过后才进入下一 Phase。
- CLI 继续通过同一 ApplicationService/ConversationController 运行。Provider、AgentLoop、ToolScheduler、executor、Permission 和现有 feature policy 不复制或旁路。
- Web 固定 config.workspace_root；所有新增测试使用 fake Provider、临时 home/workspace、fake/local HTTP fixture。不得使用真实模型、真实外网、生产 key 或用户 workspace 文件做破坏测试。
- 本文只列未来实现允许文件；本轮文档编写不修改实现文件。

## 文件组织与职责

| 操作 | 文件 | 职责 |
|---|---|---|
| 新增 | `newcode/application.py` | 共用 ApplicationService、ConversationController、service factory 和唯一 cleanup owner。 |
| 修改 | `newcode/cli.py` | 保留终端行为，接共用 service，并增加 `--web`/`--web-port`。 |
| 新增 | `newcode/web/*.py` | FastAPI app、WS protocol、auth/security、worker/event bridge、Permission confirmer、safe serialization、独立 Webhook。 |
| 新增/修改 | `pyproject.toml`、`uv.lock` | FastAPI/Uvicorn 直接依赖声明与可复现锁定。 |
| 新增 | `web-ui/package.json`、lockfile、Vite/TS 配置、`web-ui/src/**` | Vue 3 + Vite + TypeScript + Element Plus 页面及 WS client。 |
| 新增 | `tests/test_application.py`、`tests/test_cli_web.py`、`tests/test_web_*.py` | 共享 service、CLI 保持兼容、Web 安全和集成测试。 |
| 新增 | `web-ui/src/**/*.spec.ts` | 前端协议状态、渲染与权限交互测试。 |

## Phase 1：共用 ApplicationService 与 CLI adapter（T1–T4）

### T1：抽取唯一服务装配与生命周期 owner

- **前置：** 已审阅当前 `main()`、`run_conversation()` 与全部 cleanup owner。
- **允许文件：** `newcode/application.py`、`newcode/cli.py`、`tests/test_application.py`、受影响的 `tests/test_cli_*.py`。
- **动作：** 将 Provider/config/registry/MCP/session/permission/context/memory/commands/Hook/Skill/SubAgent/Worktree/Teams 装配抽到可注入 factory；给每个资源指定唯一 owner；main 和 run_conversation 不重复关闭。
- **验证：** 启动成功/失败时 factory 创建资源可被唯一关闭；缺配置行为与 CLI 原有退出码、安全诊断一致。
- **完成判定：** 无 Web 专属服务时，CLI 仍从原入口使用同一依赖对象和清理顺序。
- **禁止：** 不改变 Provider/Permission/工具/命令策略，不新增 Web route，不复制第二套业务服务。

### T2：抽取 ConversationController 与可注入交互边界

- **前置：** T1。
- **允许文件：** `newcode/application.py`、`newcode/cli.py`、必要的 `newcode/commands/ui.py`、`tests/test_application.py`、`tests/test_cli_agent_loop.py`、`tests/test_cli_commands.py`。
- **动作：** 把空输入/普通文本/slash parse、dispatcher execute、AI preset 路由、AgentLoop 创建、事件消费和 session switching 从 terminal loop 抽为单会话 controller；输出使用 sink/UIControl；Provider 仍由共享 service 提供。
- **验证：** Fake UIControl 接收普通输出、命令输出及事件，controller 不直接 print/input。
- **完成判定：** 普通文本和 `/review` 通过现有 dispatcher/AgentLoop；未知 slash 不调用 Provider；本地 command 不调用 AgentLoop。
- **禁止：** 不重写命令 handler，不把运行时 workspace 或配置路径作为会话输入。

### T3：PermissionConfirmer 的请求级交互适配

- **前置：** T2。
- **允许文件：** `newcode/application.py`、必要的 `newcode/web/permissions.py`（先仅协议/同步 broker）、必要的 `newcode/permissions/confirmer.py`、`tests/test_web_permissions.py`、受影响的 CLI permission tests。
- **动作：** 让共享 controller 可注入实现既有同步 PermissionConfirmer；把 confirmation request 绑定 request/tool/session/generation 并可等待异步 UI responder；CLI confirmer 原样保留。
- **验证：** `n/o/s` 映射到现有 ConfirmationResult；deny/default confirmer 仍 fail closed；旧、重复、错误 tool ID 回复不能允许 executor。
- **完成判定：** PermissionManager 核心判断规则未变，confirmer 仅回答既有 REQUIRE_CONFIRMATION。
- **禁止：** 不接受客户端 permission mode、tool args 或直接 grant。

### T4：CLI 迁移回归退出门

- **前置：** T1–T3。
- **允许文件：** 默认仅 `tests/test_application.py`、现有 CLI/AgentLoop/Command/Permission/Session/Context/Memory/MCP/Skill/Hook/SubAgent/Worktree/Teams tests；若证据失败才最小修改 `application.py`/`cli.py`。
- **动作：** 对比 CLI 输入、事件顺序、命令、模式、确认、session switch、checkpoint、自然结束和异常 cleanup。
- **验证：** 运行 Phase 1 targeted tests 与 `compileall newcode`。
- **完成判定：** CLI 仍可用且关键生命周期只关闭一次；没有 Web 入口时功能与安全语义兼容。
- **禁止：** 不将本 Phase 描述成网页已可用。

**Phase 1 退出门：** T1–T4 完成；CLI targeted regression 全通过；任何生命周期 owner 不明确则停止。

## Phase 2：FastAPI、WebSocket 与安全交互（T5–T9）

### T5：依赖与 loopback server entry

- **前置：** Phase 1 通过。
- **允许文件：** `pyproject.toml`、`uv.lock`、`newcode/cli.py`、`newcode/web/__init__.py`、`newcode/web/app.py`、`tests/test_cli_web.py`、`tests/test_web_app.py`。
- **动作：** 添加 FastAPI/Uvicorn direct dependency；`newcode --web` 加载相同 config 与 ApplicationService；仅 bind 127.0.0.1，默认 port 8765；无 static build 或端口冲突安全失败。
- **验证：** ASGI fake test 验证 bind/config 来源；CLI 普通入口不启动服务器；外部 host 参数不存在。
- **完成判定：** Web 通过独立入口可启动到本机 ASGI lifespan，Provider/tool/service 只创建一次。
- **禁止：** 不将 Uvicorn lockfile 的间接依赖当作直接依赖，不监听 0.0.0.0。

### T6：Host/Origin/token 与严格协议 schema

- **前置：** T5。
- **允许文件：** `newcode/web/security.py`、`newcode/web/protocol.py`、`newcode/web/app.py`、`tests/test_web_security.py`、`tests/test_web_protocol.py`。
- **动作：** 实现每进程生成、启动终端显示后由用户复制并输入页面的 token；只保存在页面 JavaScript memory，刷新/重连需重新输入，服务重启后旧 token 失效并使用新终端 token。实现 loopback Host/精确 Origin 验证：正式静态页面同源；开发页面仅允许 `http://127.0.0.1:5173` Vite Origin 并通过 Vite 代理连接 FastAPI。固定 WS schema/version、request ID、字段 allowlist、frame/input 限制与稳定错误。
- **验证：** 缺失/错误 token、外部 Origin、错误 Host、未知字段、workspace/path 注入、超长输入均在 AgentLoop 前拒绝；token 不出现在日志/URL/页面 bundle。
- **完成判定：** 正确认证可建立 WS；其他身份/字段 fail closed。
- **禁止：** 不使用 wildcard CORS，不接受浏览器指定 workspace/config/tool operation。

### T7：单 turn worker 与有界事件 bridge

- **前置：** T2、T5、T6。
- **允许文件：** `newcode/web/transport.py`、`newcode/web/protocol.py`、`newcode/web/app.py`、`newcode/application.py`、`tests/test_web_transport.py`、`tests/test_web_protocol.py`。
- **动作：** FastAPI loop 外运行同步 controller/AgentLoop；一个活动 turn；thread-safe bounded asyncio event queue，按序投递；ping/连接处理不能被 AgentLoop 阻塞。
- **验证：** fake Provider slow event期间 ping 仍响应；重复 submit 返回 busy 且 Provider 次数不增；queue full 取消/断开；event seq 单调且事件顺序正确。
- **完成判定：** 不存在同步 AgentLoop 在 ASGI event loop 直接运行的路径。
- **禁止：** 不创建无界线程池、消息 backlog 或第二 AgentLoop。

### T8：permission required/response broker

- **前置：** T3、T7。
- **允许文件：** `newcode/web/permissions.py`、`newcode/web/transport.py`、`newcode/web/serialization.py`、`tests/test_web_permissions.py`、`tests/test_web_transport.py`。
- **动作：** 将既有 PermissionRequest/Decision 转为脱敏 UI prompt；确认 ID 与 tool/request/session generation 绑定；n/o/s 一次消费；120 秒 timeout fail closed。
- **验证：** 拒绝、确认超时、disconnect、cancel、stale/duplicate/wrong-tool reply executor 零调用；o 只授权该调用；s 仅当前 Web PermissionManager session state。
- **完成判定：** ConfirmationResult 仍由 PermissionManager 后续处理，网页不拥有授权决策。
- **禁止：** 不自动批准、不继承 CLI/其他 session 的 session allow。

### T9：断连、取消与 lifespan 清理

- **前置：** T7–T8。
- **允许文件：** `newcode/application.py`、`newcode/web/app.py`、`newcode/web/transport.py`、`tests/test_web_lifecycle.py`、`tests/test_cli_web.py`。
- **动作：** 断连拒绝 pending confirmation 并置 cancellation；持有 request/session lease 到 worker 实际退出；重连只看安全 snapshot，不续跑 in-flight；server shutdown 有界等待及唯一 owner cleanup。
- **验证：** 阻塞 fake tool 期间 session 仍 busy；cleanup exception 不跳过其余服务；EOF/CLI 与 Web lifecycle 不双重关停。
- **完成判定：** cancel/disconnect 不被冒报为 stopped；已完成数据走现有 checkpoint。
- **禁止：** 不强杀线程、不提前 cleanup 正被 worker 使用的 MCP/Context 等资源。

**Phase 2 退出门：** FastAPI event loop 保持响应；所有 auth/protocol/permission/queue 负例断言零错误副作用；session busy/取消/cleanup 证据完整。

## Phase 3：Vue UI 与现有命令/session（T10–T13）

### T10：Vue/Vite/TypeScript/Element Plus scaffold

- **前置：** Phase 2 protocol 定稿。
- **允许文件：** `web-ui/package.json`、lockfile、`vite.config.ts`、`tsconfig*.json`、`index.html`、`src/main.ts`、`src/App.vue`、`src/styles.css`、`src/**/*.spec.ts`、`newcode/web/app.py`、`pyproject.toml` package data（仅必要时）。
- **动作：** 建立 production same-origin assets 与固定 local Vite proxy；不得打包 server secret 或本地 config。
- **验证：** npm typecheck/build；构建产物静态扫描不含 API key/token/config/workspace path。
- **完成判定：** FastAPI 能提供真实构建静态页面，dev proxy origin 明确。
- **禁止：** 不新增账号系统、远端 CDN 或任意代理目标。

### T11：聊天 transcript、流式事件与工具状态视图

- **前置：** T10。
- **允许文件：** `web-ui/src/**`、`web-ui/src/**/*.spec.ts`、`newcode/web/serialization.py`、对应 `tests/test_web_serialization.py`。
- **动作：** 展示历史消息、输入、assistant delta、tool started/finished/error、final/stopped、session/mode/connection；按纯文本或严格 allowlist Markdown 安全渲染。
- **验证：** `<script>`/HTML 字符串显示为文本；输出截断、工具错误 code 与顺序正确。
- **完成判定：** 不用 `v-html` 处理模型/tool raw output。
- **禁止：** UI 不自行调用 executor/MCP/Provider。

### T12：slash commands 和已有状态复用

- **前置：** T2、T10。
- **允许文件：** `web-ui/src/**`、`newcode/application.py`、必要的 `newcode/cli.py`、`tests/test_web_commands.py`、`tests/test_cli_web.py`。
- **动作：** 所有输入先由现有 Dispatcher 解析；接入已支持的 help/compact/clear/plan/do/session/resume/memory/permission/status/review/team-if-enabled/active Skill overlay；Web exit 命令明确 unsupported；unknown slash 永不走 AI。
- **验证：** 假 Provider 计数及输出证明 local command 不调用模型，`/review` 使用固定 preset 经 AgentLoop，unsupported 有可见提示。
- **完成判定：** command output、安全错误、mode/session 状态都映射到 WS/UI。
- **禁止：** 不增任意自定义命令，不修改命令安全语义。

### T13：连接、token、权限按钮及断线恢复 UI

- **前置：** T8、T11、T12。
- **允许文件：** `web-ui/src/**`、`web-ui/src/**/*.spec.ts`、必要的 `newcode/web/protocol.py`、相关 `tests/test_web_*.py`。
- **动作：** token 只暂存在 JS memory；按钮发送绑定 ID；处理中禁用重复提交；显示 busy/cancel pending；重连获取已保存 transcript，明确 in-flight 不恢复。
- **验证：** 浏览器模拟 stale/duplicate decision、busy、disconnect、resume；每次 reconnect 不重复送出用户 turn。
- **完成判定：** 页面状态以服务器事件为准。
- **禁止：** 不把 token/key 放 localStorage/sessionStorage、URL 或日志。

**Phase 3 退出门：** fake Provider 前后端链、前端 typecheck/build 和所有既有 CLI command/session regression 通过。真实浏览器 localhost 操作留到 Phase 5。

## Phase 4：独立 Webhook（T14–T16）

### T14：Webhook 身份、请求校验与 replay cache

- **前置：** Phase 3 通过。
- **允许文件：** `newcode/web/webhook.py`、`newcode/web/app.py`、`newcode/web/security.py`、`tests/test_webhook.py`。
- **动作：** 默认关闭固定 POST；NEWCODE_WEBHOOK_SECRET HMAC-SHA256 签名覆盖 method、path、timestamp、nonce、idempotency key 与 body digest。直接拼接只允许固定 POST/path、10 位 timestamp、32 位 nonce、受限 1–128 字符 key、64 位 digest；同 key 重试使用新 timestamp/nonce 并重算签名。timestamp ±300s、nonce TTL/bound、固定 JSON `{"input": ...}`，严格拒绝额外路径字段。
- **验证：** fake/local HTTP client测试合法/伪造/过期/重放/越权 workspace/超长输入；非法请求 AgentLoop/Provider 次数零。
- **完成判定：** secret 仅服务端，route 默认不可用；route 仅通过本机 HTTP fixture/loopback client 验收，不要求公网代理或公网部署；没有公网 bind。
- **禁止：** 不访问真实外网，不创建异步任务平台或任意 HTTP proxy。

### T15：SessionArchive receipt、幂等和 crash recovery

- **前置：** T14；须先阅读现有 JSONL versioning/checkpoint 再扩展。
- **允许文件：** `newcode/persistence.py`、`newcode/application.py`、`newcode/web/webhook.py`、`tests/test_session_persistence.py`、`tests/test_webhook.py`。
- **动作：** 对相同 key+digest 在执行前持久化 running receipt；正常完成时 transcript+completed receipt 同 checkpoint 原子发布；重启遇 running 标 outcome_unknown 并禁止自动 replay；同 key 异 digest conflict；receipt 有界且不淘汰未决项。
- **验证：** 在 reserve、tool side effect 后、checkpoint 前后注入 crash；恢复后不盲目重复执行，已完成响应可安全重放；旧 JSONL 继续恢复。receipt 容量达 128 时以固定 `webhook_receipt_capacity` 诊断和 503 拒绝；completed 30 天过期，未决项不自动删除，测试断言诊断/响应不含幂等键或正文。
- **完成判定：** receipt 复用现有 SessionArchive，不另开 database；不宣称外部副作用 exactly-once。
- **禁止：** 不把 receipt 当普通模型消息或 Permission grant，不覆盖旧 archive。

### T16：非交互执行、HTTP 返回和忙碌语义

- **前置：** T14–T15。
- **允许文件：** `newcode/web/webhook.py`、`newcode/application.py`、`tests/test_webhook.py`。
- **动作：** 共享 busy gate/controller；使用 no-session-grant PermissionManager 和 deny-by-default confirmer；设置 60s HTTP 等待上限，超时发 cancel 但保留 busy 到 worker 真实退出；稳定 JSON/HTTP code。
- **验证：** require_confirmation 被拒且 executor 零调用；忙碌/超时/重复 ID 绝不启动第二 turn；完成返回安全 transcript 结果。
- **完成判定：** 每个 Webhook turn 使用无 session allow 的独立 PermissionManager 副本，不临时改写共享 manager；后台 Hook shell 在事件入队时捕获该 turn 权限快照。Hook shell/MCP/Team 等工具继续过原 Permission/visible tool gates。
- **禁止：** 不调用浏览器/终端 HITL confirmer，不自动批准，不开放监听地址。

**Phase 4 退出门：** Webhook 与 UI 使用同一个 ConversationService，但各自 Permission session state；HMAC、replay、busy、crash/unknown 全通过 fake/local 测试。

## Phase 5：回归、浏览器及最终验收（T17–T19）

### T17：五类端到端结果与错误验收

- **前置：** Phase 1–4。
- **允许文件：** 默认仅新增/修复直接失败证明的 `tests/test_web_*.py`、`tests/test_webhook.py`、前端测试；最小相关实现仅在缺陷直接证明时修改。
- **动作：** 覆盖正常输入；非法输入；workspace/path 不匹配；fake Provider/tool 错误或 Permission deny；以新 archive/store 实例读取已保存 session/memory 数据。
- **验证：** 每种场景断言具体状态、历史/文件副作用、Provider/executor 调用次数、错误安全性。
- **完成判定：** 不是仅验证无 exception；拒绝路径有零副作用断言。
- **禁止：** 不调用生产模型或用户文件。

### T18：既有 CLI/feature 回归与静态边界

- **前置：** T17。
- **允许文件：** 默认测试；只有 Chapter Web 直接回归可修最小实现。
- **动作：** 核对 CLI 原交互、MCP、Context、Session、Memory、Permission、Skill、Hook、SubAgent、Worktree、Teams、安全 cleanup；Provider 不感知 Web；浏览器不执行工具；worker/event queue bounded。
- **验证：** targeted tests 后运行一次全量 pytest、compileall、前端 typecheck/build 和 `git diff --check`；basetemp 位于 `$env:TEMP`；逐个记录 skip 原因。
- **完成判定：** 无失败；外部模型/服务环境未验收则单列。
- **禁止：** 不重复运行没有变化依据的长测，不宣称 fake=真实服务。

### T19：受控真实浏览器与 Webhook acceptance

- **前置：** T17–T18。
- **允许文件：** 默认无；只记录人工验收证据，缺陷修复需回到 T17。
- **动作：** 以 fake Provider、临时 home/workspace 启动 loopback app；真实浏览器完成 auth、正常对话、流式文本/工具状态、n/o/s、cancel、slash、clear/resume、刷新恢复、断连；本机 HTTP fixture 调 Webhook HMAC/重复/权限拒绝/超时。
- **验证：** 浏览器 DevTools 确认无 key/token URL/query、无 unsafe HTML；对照 SessionArchive、Memory、workspace 文件与 worker busy 状态。
- **完成判定：** 记录浏览器/OS/版本与实际结果。真实模型/MCP/外部 Webhook 调用仅在单独授权的真实环境验收后标记。
- **禁止：** 不安装 tmux/新工具，不对公网开放，不使用生产凭据。

**Phase 5 退出门：** Web fake/local 路径、真实浏览器、CLI regression、全量 pytest/build、拒绝与清理边界都有实际证据；外部服务缺口明确记录。

## 执行顺序

```text
T1 -> T2 -> T3 -> T4
                  -> T5 -> T6 -> T7 -> T8 -> T9
                                                -> T10 -> T11 -> T12 -> T13
                                                                         -> T14 -> T15 -> T16
                                                                                          -> T17 -> T18 -> T19
```
