# NewCode Web UI 验收清单

> 按 Phase 1→5 顺序执行。每项只有观察到指定结果后才能勾选。Targeted pytest 只引用此前任务已创建的测试文件；所有 pytest basetemp 使用系统 TEMP。本文件是验收计划，当前尚未实施。

## 全局前置边界

- [ ] 当前只有四份设计文档改变；Web 实施开始前另行确认 dirty worktree 与用户文件归属。
- [ ] 服务只监听 `127.0.0.1`，workspace 只从进程启动配置得出；任何网页/API/WS/Webhook path/config 参数都被拒绝。正式模式由 FastAPI 同源托管构建文件；开发模式仅允许 `http://127.0.0.1:5173` Vite Origin 并代理到 loopback FastAPI。
- [ ] 每进程 token 只显示于启动终端，由用户复制并输入页面；只保存在 JS memory，刷新/重连需重新输入，服务重启后旧 token 失效。
- [ ] API key 不进入浏览器 bundle、浏览器存储、WS、错误、日志或持久内容。
- [ ] Provider → AgentLoop → Plan/Do/visibility → Permission → ToolScheduler → executor 保持唯一执行链；网页不能直接调用工具。
- [ ] turn worker、WS event queue、pending permission、输入/output 都有界；取消/断连不提前释放实际仍运行的 worker。
- [ ] CLI 仍调用同一共享 service，保留原命令、模式、会话和 cleanup owner；无重复业务实现。
- [ ] pytest 环境与全量验收使用项目 `.venv`；不使用真实模型 key、外网或生产 workspace。

## Phase 1：共享服务与 CLI（T1–T4）

- [ ] **T1 ApplicationService 装配**：CLI 和未来 Web factory 创建同一组服务；每项资源恰好一个 cleanup owner，startup failure 仍释放已创建资源。
- [ ] **T2 ConversationController**：普通文本与 `/review` 进入现有 AgentLoop；本地命令不调用 Provider；未知 slash 显示 help 引导且 Provider 次数为零；controller 不读写 terminal。
- [ ] **T3 confirmer adapter**：`n/o/s` 映射到 deny/ONCE/SESSION；wrong request/tool/session、duplicate/expired response 使 executor 调用计数保持 0。
- [ ] **T4 CLI 回归**：原有输入输出、exit/EOF/KeyboardInterrupt、`/clear`/`/resume`、checkpoint、Permission 和 cleanup 次序保持。

Phase 1 targeted：

```powershell
.venv\Scripts\python.exe -m compileall newcode
.venv\Scripts\python.exe -m pytest tests/test_application.py tests/test_cli_agent_loop.py tests/test_cli_commands.py tests/test_cli_permissions.py tests/test_cli_session.py tests/test_cli_context.py tests/test_cli_memory.py tests/test_cli_mcp.py tests/test_cli_hooks.py tests/test_cli_skills.py tests/test_cli_subagents.py tests/test_cli_worktrees.py tests/test_cli_teams.py tests/test_session.py tests/test_session_persistence.py -q -rs --basetemp "$env:TEMP\newcode-pytest-web-phase1"
```

**Phase 1 退出门：** targeted 全通过，所有 CLI cleanup owner 唯一；失败则停止，不进入 Phase 2。

## Phase 2：FastAPI、WebSocket 与权限（T5–T9）

- [ ] **T5 server entry**：`newcode --web` 使用既有 config/workspace，缺省只绑定 loopback；普通 `newcode` CLI 不启动 ASGI；port 冲突不 fallback 到外网。
- [ ] **T6 origin/auth/schema**：错误 token、外部/缺失 Origin、错误 Host、额外字段（特别是 workspace/config/path）、错误 request ID、>64 KiB frame、>16,000 字输入都在 Provider/AgentLoop 调用前拒绝。
- [ ] **T7 worker/queue**：slow fake Provider/tool 执行时 asyncio ping 仍响应；重复提交返回 `session_busy` 且 Provider 不增加调用；`seq` 递增；event queue 满时 cancel/close，不静默丢权限或终态 event。
- [ ] **T8 permission**：页面显示安全摘要；拒绝、超时、disconnect、cancel、过期/重复/wrong tool confirmation 全部 executor 零调用；o 仅一次；s 仅当前 Web PermissionManager session 生效。
- [ ] **T9 lifecycle**：断连和 shutdown 设置 cancel；阻塞 fake tool 未退出前 session 仍 busy，无法开始第二 turn；worker 尚在使用的 MCP/Context 不被提前关闭；cleanup 单项失败不阻断其余 owner。

Phase 2 targeted：

```powershell
.venv\Scripts\python.exe -m compileall newcode
.venv\Scripts\python.exe -m pytest tests/test_web_app.py tests/test_cli_web.py tests/test_web_security.py tests/test_web_protocol.py tests/test_web_transport.py tests/test_web_permissions.py tests/test_web_lifecycle.py -q -rs --basetemp "$env:TEMP\newcode-pytest-web-phase2"
```

**Phase 2 退出门：** auth/protocol/Permission/queue/cleanup 的 allow 与 deny 结果均有断言；ASGI event loop 没有运行同步 AgentLoop。

## Phase 3：Vue UI、命令与会话（T10–T13）

- [ ] **T10 构建**：Vue 3/Vite/TypeScript/Element Plus typecheck/build 通过；构建产物搜索不到 API key、access token、workspace/config path。
- [ ] **T11 transcript**：文本增量、工具 start/end/error、最终状态按 seq 展示；脚本与 HTML payload 显示为文本，不执行。
- [ ] **T12 slash**：支持的命令通过当前 Dispatcher；unknown slash 与 `/exit` 不发送到模型并给出提示；`/review` 固定输入进入 AgentLoop；`/team` unavailable 时显示明确结果。
- [ ] **T13 权限/断连 UI**：n/o/s 按钮发送完整 binding；请求进行中不允许重复提交；刷新后只恢复 archive 内容，in-flight 不自动重放；忙碌 worker 仍可见。
- [ ] 页面中的 session ID、mode、connection 和 command output 与 backend state 一致。

Phase 3 targeted：

```powershell
.venv\Scripts\python.exe -m pytest tests/test_web_commands.py tests/test_web_serialization.py tests/test_web_protocol.py tests/test_web_permissions.py tests/test_cli_web.py tests/test_cli_commands.py tests/test_cli_session.py -q -rs --basetemp "$env:TEMP\newcode-pytest-web-phase3"
Push-Location web-ui
npm run typecheck
npm run build
Pop-Location
```

**Phase 3 退出门：** fake Provider 前后端联调、前端 typecheck/build 和 CLI command/session regression 通过。真实浏览器 localhost 验收留到 Phase 5。

## Phase 4：独立 Webhook（T14–T16）

- [ ] **T14 auth/schema**：默认 disabled；六字段直接拼接依赖并测试固定 POST/path、10 位 timestamp、32 位 nonce、1–128 位受限 key、64 位 digest；重试使用新 timestamp/nonce 并重签；错误签名、过期/重复 nonce、额外 workspace/path 字段和超限 body 均在 AgentLoop 前拒绝。
- [ ] **T15 durable idempotency**：同 key+digest 重签不重复执行并返回已完成安全响应；同 key 不同 digest conflict；在各 crash point 后 running/outcome_unknown 不会盲目 replay；旧 JSONL 可恢复。128 条容量满返回固定 `webhook_receipt_capacity` 并只记无敏感信息诊断；completed 30 天过期，未决 receipt 永不自动淘汰，需停服、备份、离线核对后另行人工处理。
- [ ] **T16 execution**：Webhook 使用独立无 session allow 的 PermissionManager；并发观察证明网页/后台路径不能看到临时状态；Hook shell 入队捕获 request scope。WebSocket turn 占用时 webhook 返回 busy，不排队；confirmation-required 请求使用 deny-by-default，executor 零调用；60 秒 timeout 请求取消且不提前释放 busy；密钥和原始 header 不落日志或响应。
- [ ] HTTP 错误码/JSON body 固定；Webhook 第一版只以本机 TestClient/loopback client 验收，不要求公网代理/部署、不连真实发送方。

Phase 4 targeted：

```powershell
.venv\Scripts\python.exe -m compileall newcode
.venv\Scripts\python.exe -m pytest tests/test_webhook.py tests/test_session_persistence.py tests/test_web_lifecycle.py tests/test_web_permissions.py -q -rs --basetemp "$env:TEMP\newcode-pytest-web-phase4"
```

**Phase 4 退出门：** 请求认证/去重/崩溃/权限确认拒绝均有零副作用证据；未证明的状态为 outcome_unknown。

## Phase 5：端到端、CLI 回归与最终验收（T17–T19）

- [ ] 五类指定流程分别断言：**正常输入**产生最终答复；**无效输入**不改变 session；**workspace/path 不匹配**在执行前拒绝且外部路径零访问；**人为 Provider/tool 错误与 Permission deny**返回安全状态且拒绝时 executor 零调用；**后续读取持久数据**用新 SessionArchive/MemoryStore 实例获得已保存记录。
- [ ] WebSocket 前后端 fake Provider 集成覆盖文本、工具、Permission、命令、cancel、断连、clear/resume 与安全 session snapshot。
- [ ] Webhook local fixture 覆盖签名、重放、幂等、busy、confirmation fail closed、timeout 与 crash recovery。
- [ ] CLI 全回归覆盖 MCP discovery、Context、Memory、Skill、Hook、SubAgent、Worktree、Teams 与 EOF/异常 cleanup。
- [ ] 真实浏览器在 loopback 手工验收：粘贴一次性 token、输入/流式接收、工具状态、n/o/s、cancel、slash、刷新恢复、断开；检查浏览器存储/网络不含 API key。
- [ ] 真实模型/真实 MCP/外部 Webhook 若未使用用户授权环境测试，清楚标为未验证；fake Provider 不计作服务端验收。
- [ ] 所有 skips 逐项记录环境原因；不能将 skip 当通过。

最终统一验证（仅此阶段执行全量测试）：

```powershell
.venv\Scripts\python.exe -m compileall newcode
.venv\Scripts\python.exe -m pytest -q -rs --basetemp "$env:TEMP\newcode-pytest-web-final"
Push-Location web-ui
npm run typecheck
npm run build
Pop-Location
git -c safe.directory=F:/agent/Newcode diff --check
```

**最终退出门：** 全量回归无失败，frontend build/typecheck 通过，真实浏览器本机流程有记录，CLI 与 Web 共用链路审计完成；外部服务与环境限制单独报告。不暂存、提交或 push 作为测试步骤。

## 失败处理与禁止越界

- [ ] 任一 Phase 测试失败，只修该失败直接证明的最小模块和回归测试，然后重跑受影响 targeted tests。
- [ ] 不安装 tmux，不调用生产模型/secret，不访问真实外网或第三方 MCP，不开放 Worktree child shell/Git 写权限。
- [ ] Web 页面不执行任意 HTML/命令；Webhook 不自动批准；关闭和断连不释放仍执行中的 worker。
