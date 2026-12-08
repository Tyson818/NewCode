# NewCode 网页聊天工作台验收清单

以下为后续计划。勾选必须附命令、浏览器观察或可追溯的既有证据。记录测试环境和跳过原因。

## Phase 1 · 基础布局与视觉

- [ ] T1 / AC1：连接前后状态明确，Plan/Do 与会话跟随后端；无工作区或模型硬编码，不暴露令牌。
- [ ] T2 / AC1：1280×720、1920×1080 的聊天主列居中、输入常驻、工具默认收起。390×700 窄窗和缩短高度时页面可操作，无整页横向溢出。
- [ ] 退出门：类型检查与构建通过，具备三种尺寸的布局记录。

## Phase 2 · 聊天、工具和权限

- [ ] T3 / AC2：长流式文字、最终 Markdown、代码与复制正确。测试原始 HTML、脚本、事件属性、危险协议、远程图与不完整 Markdown；页面无执行、无自动请求。
- [ ] T4 / AC3 / AC6：多行、中文组字、重复发送、停止请求中和真实终态；底部跟随且向上回看时不抢滚动。长回复及较短、重复、换会话快照均按身份合并，历史截断清楚可见。
- [ ] T5 / AC4：多条工具记录按作用域与调用 ID 匹配，工具面板可展收、有内容才显示详情；错误和未知状态保留，聊天无重复原始工具 JSON。
- [ ] T6 / AC5：关闭工具面板、长对话、窄窗和长确认说明时，三按钮均可通过键盘触达。验证送达失败、发送后断连、超时、延迟/重复 ACK、连续确认、旧卡片、错绑。检查拒绝零执行、仅本次允许调用一次、本会话允许范围保持原样。
- [ ] 退出门：前端协议和渲染专项、类型检查、受影响 Web 后端专项通过；无接口和权限语义变更。

后续专项在仓库根目录运行，Markdown 测试文件由 T3 创建后才执行前端完整单测。

```powershell
Push-Location web-ui
npm run typecheck
npm run test
npm run build
Pop-Location
.\.venv\Scripts\python.exe -m pytest -q -rs --basetemp "$env:TEMP\newcode-workbench-targeted" tests/test_web_app.py tests/test_web_protocol.py tests/test_web_permissions.py tests/test_web_serialization.py tests/test_web_lifecycle.py
```

## Phase 3 · 浏览器与回归

- [ ] T7 / AC1–AC6：正式 dist + 真实本机 TCP 服务 + 真实浏览器。记录浏览器、OS、视口、控制台和网络观察，保存脱敏运行结果。
- [ ] T7：1280×720 演示认证、多轮流式、长代码复制、工具展收和临时 fixture 上真实拒绝/允许。1920×1080 重验居中、长历史、操作状态与工具记录。在 390×700 以键盘打开独立确认面板并完成确认。
- [ ] T7：故障演示覆盖 Provider/工具失败、停止中的占用、断线及刷新；显式重连后检查无重发，使用 `/sessions` 与 `/resume` 验证恢复与截断提示。开发模式再做一次固定 Origin 连接冒烟。
- [x] T8：现有 CLI 命令和会话专项通过。记录所有 skip；浏览器不可用时保留未勾选项，fake Provider 或本机 fixture 不作为真实外部服务证据。
- [ ] 退出门：构建、定向回归及 diff 检查通过；三种视口的实际行为均有记录。既有已通过且未受影响的长测试不重复执行。

```powershell
.\.venv\Scripts\python.exe -m pytest -q -rs --basetemp "$env:TEMP\newcode-workbench-cli" tests/test_cli_web.py tests/test_cli_commands.py tests/test_cli_session.py
git -c safe.directory=F:/agent/Newcode diff --check
```

### Phase 3 实测记录 · 2026-12-07

Windows、Headless Chrome 158.0.0.0、正式 Vite dist 与 loopback Uvicorn/FastAPI TCP。会话、文件与浏览器配置均为临时数据。服务使用 fake Provider，权限判断与写工具使用应用真实链路。截图仅含合成内容。

| 视口 | 浏览器已验证 | 截图 |
|---|---|---|
| 1280×720 | 长流式回复结束后每段数量与终止标记正确，上滚后保持阅读位置。Markdown 围栏正确呈现，实际点击复制后从系统剪贴板读回原代码。工具收起时可拒绝。 | [聊天与代码](C:/Users/Administrator/.codex/visualizations/2026/09/11/01a091eb-151d-7fc1-9b48-e06eb407a0ab/newcode-1280-workbench.png) |
| 1920×1080 | 输入区在视口内、无横向溢出，工具默认收起。仅本次允许显示服务端已接受，工具区单独显示成功且可展开安全摘要。 | [工具结果](C:/Users/Administrator/.codex/visualizations/2026/09/11/01a091eb-151d-7fc1-9b48-e06eb407a0ab/newcode-1920-tools.png) |
| 390×700 | 实际发送 Enter、Tab、Escape，验证权限面板进入、关闭后焦点返回入口、重新打开、键盘拒绝与焦点回到工具入口。输入区在视口内且无横向溢出。 | [权限确认](C:/Users/Administrator/.codex/visualizations/2026/09/11/01a091eb-151d-7fc1-9b48-e06eb407a0ab/newcode-390-permission.png) |

- 临时文件实测记录：拒绝的写工具调用 0 次，文件不存在。仅本次允许的写工具调用 1 次，文件内容匹配。人为制造的失败调用 1 次，目标文件不存在。等待确认时断线显示结果未确认，显式重连不重发。
- 验证了停止等待状态、`/sessions`、`/resume`、刷新与重连，fake Provider 计数确认未自动重发。
- `npm run typecheck`、`npm run test`（34 passed）与 `npm run build` 通过，构建有包体积警告。
- 常规 Web/CLI pytest 专项（`test_web_app.py`、`test_web_protocol.py`、`test_web_permissions.py`、`test_web_serialization.py`、`test_web_lifecycle.py`、`test_cli_web.py`、`test_cli_commands.py`、`test_cli_session.py`）60 passed、1 skipped。跳过原因是当前 Windows 会话无法创建真实符号链接。旧归档恢复按常规命令通过。
- 实际 Windows 中文输入法仍待人工验收。浏览器合成组字事件验证未误发。开发 Origin 有现有 TestClient 回归，真实浏览器开发代理冒烟待验。安全 Markdown 恶意样例以渲染单测验证，浏览器恶意样例未在本轮复跑。组合验收项因此维持未勾选。
