# NewCode 网页聊天工作台原子任务

本文列出后续实施允许文件。本轮仅产出设计文档，四份文档审查通过后按阶段开展。所有验证使用现有工具链、fake Provider 与临时 home/workspace。禁止触碰用户数据、todo-app、真实外部服务和手工测试目录。

## Phase 1 · 基础布局与视觉

| 任务 / 前置 | 允许文件 | 实现、验证和完成判据 |
|---|---|---|
| T1 页面骨架 / 设计获批 | `web-ui/src/App.vue`、`web-ui/src/styles.css`、新增 `web-ui/src/components/WorkbenchHeader.vue` | 拆出状态栏，统一状态颜色、字号和空状态；模式、会话、连接来自现有事件映射。用真实界面测试夹具或本机浏览器检查连接前后与缺失字段；通过类型检查。 |
| T2 视口布局 / T1 | `web-ui/src/App.vue`、`web-ui/src/styles.css`、`WorkbenchHeader.vue`（同目录） | 搭建居中对话列、常驻输入、默认收起的工具面板与独立确认区。验证两种录屏尺寸及 390×700 窄窗无整页溢出，输入和确认入口不出视口；通过构建。 |

本阶段保留现有收发、状态判定、纯文本呈现。不得引入协议、依赖或业务变更。

## Phase 2 · 聊天、工具和权限交互

以下 `components/` 与测试路径相对于 `web-ui/src/`，新增前端测试在本任务创建后纳入 targeted 命令。

| 任务 / 前置 | 允许文件 | 实现、验证和完成判据 |
|---|---|---|
| T3 正文及安全 Markdown / T2 | `App.vue`、`styles.css`、`components/ChatTranscript.vue`、`components/MarkdownMessage.vue`、新增 `markdown.ts`、`markdown.spec.ts`；若确需解析依赖，经确认才调整 `web-ui/package.json` 和对应锁文件 | 流式用纯文本；结束或恢复后渲染受限节点，区分角色与错误。验证 fenced code 与复制、脚本/嵌入/危险 URL/图片阻断、解析失败回退。输出只出现一次。 |
| T4 滚动、输入与终态 / T3 | `App.vue`、`styles.css`、`components/ChatTranscript.vue`、新增 `components/ComposerBox.vue`、`protocol.ts`、`protocol.spec.ts` | 保持历史锚点、浏览端预算、快照身份和完整性核验；绑定按钮与 Ctrl+Enter，防重复、IME、缩短快照、乱序及重复增量；区分发送、运行、停止请求中和有界终态。验证 slash 与正常输入保持原分派。 |
| T5 工具面板 / T2、T4 | `App.vue`、`styles.css`、`components/ToolPanel.vue`、`protocol.ts`、`protocol.spec.ts` | 调用 ID 与作用域投影合并，工具记录独立滚动；有摘要才展开，不显示伪参数，恢复使用安全投影。验证成功/失败/未确认及多工具不重复渲染 JSON。 |
| T6 独立确认区 / T2、T5 | `App.vue`、`styles.css`、`components/PermissionPanel.vue`、`components/WorkbenchHeader.vue`、`protocol.ts`、`protocol.spec.ts` | 复用原 binding 与单次发送；测试送达失败、ACK 延迟/重复、连续决定、超时、错绑、断连，只有匹配 ACK 才显示接受；键盘可触达三个操作。用既有后端专项检验拒绝零执行与 ONCE 单执行。 |

本阶段不改变消息契约、权限匹配、等待时限、终态语义或执行链。任何后端需求超出此设计，先补字段来源、兼容和验证方案再审。

## Phase 3 · 浏览器验收

| 任务 / 前置 | 允许文件 | 验证和完成判据 |
|---|---|---|
| T7 正式构建与浏览器演示 / Phase 2 | 本目录 `checklist.md`；生产文件默认无 | 启动真实 loopback FastAPI 服务并加载 Vite dist，以 fake Provider 执行 checklist 中的普通输入、命令、工具、确认、停止、断连和恢复。记录浏览器/OS、CSS 视口、实际结果与副作用计数；没有真实浏览器则相关验收保持待验。 |
| T8 回归与结果归档 / T7 | 本目录 `checklist.md`；如有缺陷，回到直接相关任务的允许范围 | 运行受影响 Web/CLI 回归与差异检查。注明命令、测试数、skip 原因、未验证环境。复用未受影响的既有证据，缺陷修复后只重跑受影响项。 |
