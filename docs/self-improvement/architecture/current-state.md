# 源码现状与证据

[返回导航](README.md) · [设计如何接入](architecture.md)

## 审查基准与读法

工作目录为 `C:\Users\Administrator\.codex\worktrees\web-message-order\Newcode`，分支 `codex/web-message-order`，HEAD `0b4bc5a843329ffdb64783ae40966e399a546944`。`origin` 的 fetch、push 均配置为 `https://github.com/Tyson818/NewCode.git`，只核对本地配置。开始时已跟踪文件无变更，原有未跟踪文件位于 `delivery/`、`recording/`、`web-ui/dist/`、`web-ui/node_modules/`，均不作为实现或测量依据。

阅读了根目录 `AGENTS.md`、`README.md` 及 Teams 四份 Spec 驱动开发文档，核对了 `docs/webhook/`、`docs/web-workbench/` 同组文档。仓库未见另行跟踪的总体架构文档。历史描述须结合版本理解，例如 `docs/webhook/plan.md` 的起点仍是纯 CLI，而当前 `pyproject.toml` 和 `web/app.py` 已包含 Web 服务。

下文源码路径相对 [newcode/](../../../newcode/)，测试路径相对 [tests/](../../../tests/)。冒号后为该提交的行号。测试依据来自阅读用例和断言，未执行测试、服务或模型。表中“已实现”限定在对应调用路径，不表示线上验收或性能达标。

## 能力分层

| 分类 | 判断 | 证据索引 |
| --- | --- | --- |
| 已实现 | 主循环、模式/权限检查、工具调度和回灌、终止事件、自动记忆提交与存储、会话快照、多入口复用 | 1–7、9、12 |
| 接口已有，接入不完整 | 笔记渲染、指令加载、Usage 与缓存字段解析均有接口，默认主请求或生产数据源缺接线 | 8、10 |
| 可直接复用 | 执行层现有检查与调用顺序、工具结果类型、事件迭代、应用清理、受控测试替身 | 2–6、11–12 |
| 需要扩展 | 任务身份、实际执行边界、放行决策、耗时、费用、验证证据、协作关联、请求级预算 | 3–6、9–12 |
| 未见实现 | 全入口任务轨迹、独立评测和基线、反思候选验证、可撤销经验版本、效果归因和持续学习实验 | 末节 |
| 可能冲突 | 把 Web 事件当日志、把会话当证据库、混合用户与第三方来源、把动态文本提升到 system、用子任务完成代替主任务验收 | 5、7–9、11–12 |

## 1. 输入如何进入 AgentLoop

- [cli.py](../../../newcode/cli.py#L154) `main` 154–228 调用 `application.py:110–223 create_cli_application`。工厂解析配置和环境密钥，创建 Provider、基础工具、天气和条件搜索工具、MCP、SessionArchive、MemoryService 等。`application.py:38–100 ApplicationService` 按资源登记清理。`run_conversation` 仍负责会话、权限、上下文和协作运行时装配，不能假定 Controller 独自拥有完整生命周期。
- `cli.py:506–520,589–793 run_conversation` 从 `input_func` 取输入，选本次 PermissionManager，处理空输入和退出，再交 `application.py:235–271 ConversationController.submit`。`commands/dispatcher.py:26–79 CommandDispatcher` 与 Skill 命令层区分文本、命令和错误。普通文本走主循环，`commands/builtins.py:196–199 _review` 转固定请求，模式切换、帮助、未知 slash 不启动普通模型轮。共享 Skill 转成输入，隔离 Skill 另开循环。
- 主循环按需创建并复用（`cli.py:639–719,755–793`），`ConversationController.run_agent_input` 直接返回 `AgentLoop.run` 的同步迭代器，`cli._consume_agent_events` 拉取才推进执行。`/clear`、`/resume` 或团队角色切换可重建循环。`agent/loop.py:106,145,215–220` 的轮次计数和 Hook 消息标识依赖实例，`cli.py:780–781` 的诊断号也只在本次运行中递增。

测试依据见 `test_application.py:84,130`、`test_cli_commands.py:96–152,241`、`test_cli_agent_loop.py:110–161`、`test_cli_teams.py:51–69`。**缺口**是没有贯穿所有入口、恢复和重试的用户目标 ID。

## 2. 模型请求如何构建

1. [agent/loop.py](../../../newcode/agent/loop.py#L185) `AgentLoop._run_core` 185–253 检查取消、识别应用工具意图、写入 user 消息，逐轮发 `AgentIterationStarted`，刷新 Skill、发布协作策略，投递后台通知。`config.py:13–37,43–98` 的主应用默认上限为 24，`cli.py:772,1078–1083` 取应用配置。独立 `agent/config.py:8–11 AgentLoopConfig` 默认 8，未知工具连续阈值 2，其他工具错误阈值 3。
2. 普通路径 `agent/loop.py:266–356,602–630` 先 `ContextManager.prepare`，再发 `BEFORE_MODEL_REQUEST` 并消费 Hook 注入。`_provider_messages` 生成带模式、迭代、工作区、平台、权限模式的 `PromptBuildContext`。`prompt/builder.py:27–61 PromptBuilder.build_messages` 按稳定 system、可选动态 system、reminder、会话消息排列。工具 schema 由 registry 根据可见集合另行生成。
3. `providers/deepseek.py:64–71,97–203 DeepSeekProvider.stream_chat / message_to_provider_dict` 使用 OpenAI SDK Chat Completions，按配置组织模型、流式消息和可选 tools，拼装工具增量，也处理 DSML。`agent/collector.py:21–66 StreamingTurnCollector.consume` 逐段转发文本，收集工具、结束原因和错误。SDK 调用在迭代生成器时才开始。
4. **例外**见 `agent/loop.py:202–215,254–265,389–401,429–434,552–557`。天气可能直接追问，搜索或天气可由应用生成调用并直接回答。模型请求搜索时还可能被替换成受控参数。`tools/web_search.py:87–98 DeepSeekSearchTool.run` 校验问题后可经 `providers/deepseek.py:73–95 search_web` 单独发非流式请求。一次迭代不能按一次主模型调用计费。

测试依据见 `test_prompt_messages.py:60–133`、`test_deepseek_provider.py:40–100,134–174`、`test_provider_tool_calls.py:55–159`、`test_weather.py:34`、`test_deepseek_web_search.py:19,94,207`。

## 3. 工具如何获准、调度和执行

| 顺序 | 实际行为与边界 | 源码 |
| --- | --- | --- |
| 提议 | `AgentToolCallStarted` 在可见性和权限检查之前发出。已注册但不允许的调用可令整批早退，只为首个违规者构造失败交换。未知工具另行处理。 | `agent/loop.py:403–451,593–600,802–812`，`skills/policy.py:14 visible_tool_names`，`agent/mode.py:30 allowed_tool_names` |
| 决策 | `_precheck_permissions` 按顺序预检，Teams 先校验参数和角色。已知工具经 `PermissionManager.check`，依次查规范化请求、硬拒绝、工作区沙箱、会话/本地项目/项目/用户规则及加载错误、内置策略、模式。需要时 `confirm_if_needed` 处理确认和会话授权。只有 ALLOW 进入后续检查。 | `agent/loop.py:827–896`，`permissions/manager.py:80–147`，`permissions/rules.py:55–78` |
| Hook | `_precheck_hooks` 仅对通过预检的已知工具发 BEFORE_TOOL，拒绝生成 `hook_tool_denied`。Hook 内部异常隔离。 | `agent/loop.py:713–773`，`hooks/engine.py:75–104 HookEngine.emit` |
| 调度 | `ToolScheduler.make_batches/execute/_execute_parallel` 对连续只读项分批并行，副作用工具串行，未知工具合成错误。结果按原索引整理，无法据此还原实际完工次序。 | `agent/scheduler.py:30–118`，`agent/loop.py:462–489` |
| 执行 | `_execute_tool_call` 可再检查团队可见性、权限快照和 admission。`execute_tool_call` 调用 `tool.run`，转换异常并遮盖已知敏感值。MCP 在启动发现后按非只读注册，通过适配器发远程调用。 | `agent/loop.py:565–586`，`teams/runtime.py:844–878 TeamAttachment.admission/invoke`，`tools/executor.py:9–43,57–97`，`application.py:168–189`，`mcp/adapter.py:10–33 MCPToolAdapter.run` |

测试依据见 `test_agent_loop_permissions.py:173,345,383,468,488,520`、`test_permissions_manager.py:74–177,435`、`test_agent_loop_hooks.py:142–217`、`test_agent_scheduler.py:35–151`、`test_agent_loop_mcp.py:50–67`、`test_agent_loop_teams.py:82–99`。观测必须区分提议、准入、实际调用和结果，放行决策不能仅靠错误事件反推。

## 4. 工具结果如何回到模型

`agent/loop.py:472–557 _run_core` 归并预检拒绝、Hook 拒绝与调度结果，先写完整交换，再按序发工具结果或错误事件。`session.py:53–76 ChatSession.add_assistant_tool_calls/add_tool_result` 保存 assistant 工具列表与带 `tool_call_id` 的 tool 消息，内容来自 `tools/types.py:46–93 ToolResult.to_json`。下一次普通请求经 `providers/deepseek.py:179–203` 携带调用和结果。临界错误可在事件遍历中提前停止，已经写入会话的后续结果未必都发给 UI。

`tools/file_tools.py:66–79,100–138 WriteFileTool.run / ReplaceInFileTool.run` 返回路径与字节或替换数。`tools/command_tool.py:112–169 RunCommandTool.run` 返回命令、输出、退出码，非零结果进入错误详情，超时另报。没有通用变更前后差异或可信测试报告。退出码 0 也可能只执行了输出文本的命令。

测试依据见 `test_agent_loop.py:230,409`、`test_agent_loop_permissions.py:321,383`、`test_cli_tool_flow.py:77,165`、`test_tools_file.py:35–72`、`test_tools_command.py:15–41`。

## 5. 事件传递和持久化

- `agent/events.py:10–71` 定义迭代、文本、工具、用量、最终答复和停止事件。`agent/loop.py:136–183 run` 同时发内部 Hook。`cli.py:961–1056 _consume_agent_events` 向可选 sink 传事件并做终端展示。`web/transport.py:440–605 _finish_previous_turn / _agent_event / _bind_user_message` 绑定流与消息、合成 `completed_with_tool_errors`。用户消息按原输入全文反查，命令展开或空白处理后不一定匹配，`web/serialization.py:116–180 safe_agent_event / safe_session_snapshot` 输出受限视图。`web/transport.py:676–680 _overflow` 在 UI 队列溢出时会请求取消，学习队列不能复用此机制。
- `cli.py:794–815,1066–1075` 在循环返回、中断、清理时尽力 checkpoint。`persistence.py:90–175 SessionArchive.checkpoint/_checkpoint_locked` 在锁内原子重写当前消息与元数据，保留标题、Webhook 收据。`_message_record` 1027–1047 支持可选消息/请求 ID，也有 `raw_arguments`。`restore` 429–475 跳坏行、截断异常工具交换，恢复受工作区和 30 天时限约束，收据有独立保留规则。文件中没有全量 AgentEvent、权限放行账本或任务评测。
- `hooks/actions.py:309–371 HookToolGateway.snapshot/run_shell` 还有独立权限和调度路径。`HookActionRunner` 410–501 管理请求注入、动作和诊断，SubAgent 动作仍是占位。仅订阅主循环事件会遗漏这些内部动作。

测试依据见 `test_web_transport.py:6–82`、`test_web_serialization.py:14,135`、`test_session_persistence.py:38,343–405,470,538`、`test_cli_agent_loop.py:185,230,273`、`test_agent_loop_hooks.py:116,346,399`。

## 6. 正常、异常、取消和拒绝

| 场景 | 可观察事实 | 不能推出的结论 |
| --- | --- | --- |
| 自然完成 | `agent/loop.py:358–387` 追加助手消息并 yield `AgentFinalAnswer`，`run` 发 TURN_END。应用工具有独立 final 分支。 | 需求已满足、测试通过或记忆已保存 |
| 异常或预算 | `agent/config.py:14–26 StopReason` 与 `agent/loop.py:283–366,525–563` 区分 Provider 错误、截断、过滤、不支持的结束原因、空响应、迭代或错误上限。`run` 173–183 将未结束的普通异常转成内部错误。 | 局部输出代表完整解答，所有停止都是同类失败 |
| 取消 | `agent/loop.py:192–198,291–314,442–465,491–550` 协作取消，已执行工具可能已落地。`run` 168–172 的 GeneratorExit 发相应 Hook 后重抛，`cli.py:796–800` 单独接 KeyboardInterrupt。 | 请求取消时已静止、无副作用，或总能收到 AgentStopped |
| 模式与权限 | 模式禁止通常直接停止。普通 `permission_denied` 是失败的工具观察，可继续下一次模型请求，也会计入工具错误阈值。拒绝某一操作并不阻止其余独立请求。 | 最终有答复就代表获准或完成，被拒绝的目标可以换工具重试 |

交叉核对 `test_agent_loop.py:178–201,336–409`、`test_cli_agent_loop.py:230–273,362`、`test_agent_loop_hooks.py:367`、`test_web_app.py:611–704`。`test_agent_loop_permissions.py:173–198` 明确断言零工具执行、两次模型调用、最后仍有 final。`test_agent_loop_memory.py:124–158` 的拒绝用例设错误阈值为 1，不能推广为一切含拒绝轮次都不提交记忆。

## 7. 自动记忆如何写入和读取

1. `application.py:190–220 create_cli_application` 创建单个 `MemoryService` 和 `MemoryStore`，复用 Provider。普通模型自然完成在 **yield final 之后再次推进** 才 `submit(session.messages)`。提前关闭、AgentStopped、直接天气或搜索答复不经该提交点。旧轮内容仍可能进入未来快照。
2. [memory/service.py](../../../newcode/memory/service.py#L51) `MemoryService.submit/_run/_process` 51–132 同步构建快照，非阻塞入队，默认容量 8，一个 daemon worker，关闭默认等待 0.2 秒，可丢弃未完成工作。`build_memory_snapshot` 135–156 从最近消息倒取最多 6,000 字符的 user/assistant 文本，脱敏，不直接包含 tool 消息。它无法区分转述、子任务通知和经过认证的本人偏好。
3. `_memory_prompt` 225–238 只提供快照与格式约束。`cli.py:944–958 _generate_memory` 走无工具请求并拼接文本。`parse_memory_decision / apply_memory_decision` 159–222 校验 JSON 字段与类别，执行 ignore/create/update/merge。更新与合并依赖已有 note_id，生成请求没有系统性提供旧笔记清单，不能据动作名推断实现了可靠语义去重或证据验证。
4. `memory/types.py:7–29` 区分用户偏好、纠正反馈、项目知识、参考资料和 user/project 两个范围。`memory/store.py:21–32,58–169,262–303,330–368 MemoryStore` 在用户目录或工作区存 Markdown 笔记与 `index.jsonl`，单文件原子写，项目笔记核对工作区指纹。索引限制 200 行、25 KiB。`select_for_prompt` 扫笔记，按更新时间等排序，最多 8 条、6,000 字符。`prompt_background` 可以渲染。
5. `cli.py:852–860 list_memory` 先筛选再按 scope 过滤，`commands/builtins.py:167–179 _memory` 只列 ID、范围、类别、更新时间。看不到某条记录不等于它不存在。未见完整版本、审计、删除防恢复、可信度或矛盾治理。

测试依据见 `test_agent_loop_memory.py:68–121`、`test_cli_memory.py:36–61`、`test_memory_service.py:58–104,130–203`、`test_memory_store.py:28–82,125–138`。既有 worker 可借鉴隔离和限流，不能承担可靠证据队列。

## 8. 长期记忆是否真正进入主模型

**默认 CLI、Web、Webhook 的主请求未接入自动笔记读取。** 依据是从实际调用点反查，而非根据类名推断。

- `prompt/modules.py:23–52 DynamicPromptBackground / dynamic_background_messages` 支持 `memory` 及三层指令，`default_optional_modules` 159–187 还有默认空的稳定 `long_term_memory`。`prompt/builder.py:39–61` 只渲染传入值。
- [agent/loop.py:602–630](../../../newcode/agent/loop.py#L602) `_provider_messages` 只提供 active_skills、agent_catalog、hook_injections。三者全空直接省略动态背景。`cli.py:755–777` 没有注入定制 PromptBuilder。产品源码中 `MemoryStore.prompt_background` 没有调用方，`select_for_prompt` 的外部调用在命令列表。`instructions.py:52 load_project_instructions` 也未见主请求调用。
- `test_prompt_memory.py:19–51` 手工传入 memory 验证顺序和会话不变，`test_agent_loop_memory.py:84–94` 验证稳定提示和提交，`test_instructions.py:23` 验证加载器。三者均不能证明下一次新会话请求包含已存笔记。`README.md` 的“本地记忆注入”应据此限定。已恢复会话里本来就有的历史文本另计。

## 9. 上下文为何不能作原始证据

`context/manager.py:15–67 ContextManager.prepare/manual_compact` 先外置结果，`context/prevention.py:12–57 externalize_tool_results` 以估算值选择单条达到 8,000 或成组达到 12,000 的结果，替换为路径、最多 1,200 字符预览等。`context/artifacts.py:13–54 ArtifactStore.write/cleanup_current` 有大小上限和清理逻辑。`cli.py:300–317,347–352,695–700` 的主会话沿用默认目录名 `context-session`。不同实例可能争用文件名或清理同一目录，不能将路径视为永久唯一证据。

`context/history.py:11–55 select_recent_start/compact_history` 使用 51,000 自动阈值，从尾部同时满足约 10,000 估算 token 和至少 5 条再调整工具交换边界。旧段仅传 role/content，丢失独立调用结构。`context/summary.py:17–32 parse_summary_response` 校验结构，`session.py:43–45 replace_messages` 以正式摘要、边界和近期消息替换并递增版本。连续三次返回压缩失败会开启自动熔断。后续 checkpoint 保存替换后的视图。

测试依据见 `test_agent_loop_context.py:30–56`、`test_context_prevention.py:14,27`、`test_context_history.py:7,16`、`test_context_manager.py:5,24`、`test_context_artifacts.py:18,48`。证据应在工具返回时独立提取，不能依赖摘要、草稿或日后重读 artifact。

## 10. Token、缓存、耗时和费用

| 现有位置 | 能证明什么 | 缺口 |
| --- | --- | --- |
| `providers/base.py:19–44 ProviderEvent`，`providers/deepseek.py:97–176 stream_chat` | 生产流输出文本、工具和 finish reason | 未见请求显式索取并转发 usage 的链路，即使 chunk 含用量也未提取 |
| `agent/collector.py:29–66 consume`，`agent/loop.py:355–356`，`cli.py:1054` | collector 兼容带 usage 的对象或字典，发 AgentUsage，正常路径可交 Context，终端跳过 | `test_agent_collector.py:85–100` 用 FakeUsageEvent。`test_deepseek_provider.py:40–69` 固定请求形状，均非真实计费证据 |
| `context/estimator.py:20–65 TokenEstimator`，`prompt/cache.py:14–33 parse_prompt_cache_usage` | 启发式消息估算，同版本可把锚点与消息估算相加。缓存解析器可识别多种字段 | 有重复估计既有历史的风险。缓存解析器未见生产消费，不含统一费用账本。见 `test_context_estimator.py:13`、`test_prompt_cache.py:19–100` |
| `subagents/types.py:175–275 TaskBudget`，`subagents/runner.py:514–540 _GuardedProvider`，`teams/member.py:590–604,775–805 _MemberProvider` | 子任务有单调时钟预算，按 UTF-8 字节近似用量，成员 idle 时累计计数 | 预算值不可充当实际账单。见 `test_subagents_budget.py:17–40`、`test_teams_members.py:81–98` |
| `application.py:347–401 SynchronousConfirmationBroker.confirm`，`web/webhook.py:232–240 _finish_delivery` | 确认和投递有超时控制 | 未见主链按任务、模型、工具与等待分段的耗时统计。摘要、搜索、记忆请求也需单列 |

## 11. SubAgent、Teams、Worktree 和 Skill 如何划分边界

- `subagents/manager.py:102–168,260–290 SubAgentManager` 维护会话代次、任务与互斥领取。`subagents/runner.py:224–287,328–459,599–617 SubAgentRunner` 分 Definition 与 Fork，建立子会话、独立上下文、非交互权限和预算，不继承父会话 allow，`memory_service=None`。`subagents/runner.py:562–596 _GuardedTool.run` 在读缓存前再查策略和权限，缓存命中不进入底层工具。子循环遇 final 可直接返回。`agent/loop.py:657–708` 在父循环安全点注入后台摘要为 assistant 消息，投递轮可能晚于发起轮。
- `teams/runtime.py:1081–1124,1257–1300 TeamAttachment._spawn / TeamRunnerFactory.create` 关联成员和共享任务，`_spawn` 1087–1089 明确拒绝非 lightweight 后端，不能由 pane 组件存在推断普通成员已接通 pane。`teams/member.py:43–153,497–566,590–614 MemberCheckpoints / TeamMemberRunner.activate` 有独立 generation、租约、邮箱、预算与 checkpoint，子循环未接 MemoryService 和 HookEngine。自然结束进入 idle。`teams/tasks.py:148–165 TaskService.complete` 是另一项有状态和依赖检查的操作，`teams/integration.py:129–186 TeamIntegrationManager.integrate/preview` 再单独处理集成。三者都不能单独证明目标工作区通过验收。
- `worktrees/manager.py:73–143,190–213,218–309 WorktreeManager` 管理成员和普通租约。`tools/command_tool.py:122–124` 对 worktree child 拒绝启动命令。`worktrees/git.py:329–357 ChildGitReadOnlyGate.execute` 拒绝写命令，缺少隔离能力时也拒绝只读请求。`persistence.py:1019–1020 workspace_fingerprint` 基于解析后的路径，同仓不同根不会自然共享。`teams/store.py:264–323 TeamStore` 的幂等、revision 检查适合作为并发设计参考，不应直接写入其业务日志。
- `skills/runner.py:56–105 SkillRunner.run_isolated` 另建会话和 Context，复用传入的权限管理器，禁用自动记忆，成功摘要回父会话。隔离含义与 SubAgent 不完全相同。

测试依据见 `test_agent_loop_subagents.py:225,329,373`、`test_subagents_runner.py:240,296,433`、`test_subagents_worktrees.py:131–152`、`test_worktrees_command_sandbox.py:24`、`test_worktrees_git.py:133,157`、`test_teams_members.py:81,132,287`、`test_teams_tasks.py:50,152`、`test_teams_integration.py:535,788`、`test_teams_store.py:50,95`、`test_skills_runner.py:90,182`。

## 12. 三个入口共享到哪一层

| 入口 | 实际路径 | 关联限制 |
| --- | --- | --- |
| CLI | `cli.py:154–228 main → run_conversation` | 诊断 ID、交互确认和中断在终端处理 |
| Web | `web/app.py:30–48,108,226–244 create_web_app/websocket_endpoint` → `web/transport.py:257–275,370–422 WebConversationRuntime.submit/_run_cli_service` → 同一个 `run_conversation` | worker 传入 UI、事件 sink、取消标志和确认 broker。`cli.py:820–824 _reset_web_permission_scope` 仅在 Web 标志开启时清除切换前的会话授权 |
| Webhook | `web/app.py:94–95 webhook_turn` → `web/webhook.py:124–222,270–295 WebhookService.handle/_parse_payload` → `web/transport.py:277–285 submit_webhook` → 同一 submit 和 worker | 验签、禁止 slash、预留收据，共享会话及 busy。`clone_noninteractive(include_session_rules=False)` 不借用 Web 临时授权。已完成收据重放不执行，超时请求取消并标未知 |

`web/webhook.py:232–252,298–305 _finish_delivery/_last_answer` 依据从起始索引截取的消息寻找最后助手正文。压缩替换和异步摘要使该位置推断存在歧义。`test_webhook.py:317–347` 更直接地说明 HTTP 200 可以伴随写入被拒。其余见 `test_webhook.py:158,258–315,484`、`test_web_app.py:27,738,786`、`test_web_lifecycle.py:24,112`。`web/app.py:52–65 lifespan` 在重启时恢复未决收据，关闭超时保留运行中 worker 的资源归属。

**跨入口来源风险**　`web/transport.py:401–421` 共用 memory_service，`session.py:12–19` 没有消息来源信任字段。`web/webhook.py:98–122` 补充 runtime 与 archive 的敏感值，并未在这里同步重建 `application.py:194–201` 已创建的记忆服务。不能假设所有出口都具备相同脱敏覆盖。即便跳过 Webhook 当前轮，后续同会话采样仍可能夹带第三方文本。此处为静态风险分析，未验证真实泄漏。

## 复用建议

| 后续用途 | 可原样沿用的接口或语义 | 需要另补的部分 |
| --- | --- | --- |
| 入口和资源归属 | `application.py:52–100 ApplicationService.register_cleanup/close_through`、`ConversationController.run_agent_input` | 单独的观察器生命周期，不能改变 `event_sink` 的终端展示语义 |
| 执行证据 | `agent/events.py:10–71 AgentEvent`、`tools/types.py:24–93 ToolCall/ToolResult`、`permissions/manager.py:80–147 PermissionManager.check` | 旁观最终决策、实际开始和完成时钟，只复制允许字段。禁止为采集而再调用一次权限检查或工具 |
| 请求和预算 | `prompt/builder.py:39–61 PromptBuilder.build_messages`、`context/estimator.py:20–41 estimate_message/estimate_messages` | 在请求副本中附加可选参考，单独计算完整请求余量。启发式估算不能作为真实计费依据 |
| 隔离与验证 | `persistence.py:1019 workspace_fingerprint`、`context/redaction.py:8–34 redact_text/redact_value`、`memory/store.py:365–368 redact_memory_text` | 补身份绑定、字段白名单、撤销和未知来源隔离。`teams/store.py:289–323` 的并发语义只供参考 |
| 测试夹具 | `test_agent_loop_memory.py:18–39 Provider/MemorySpy`、`test_deepseek_provider.py:40` 的 FakeClient、`test_subagents_budget.py:40` 的可控时钟场景 | 增加跨轮、关闭等价、负例和崩溃场景，单独建设评测集 |

## 尚缺的闭环

从上述四处 `AgentLoop` 构造点、主请求组装、记忆读写及归档消费者反查，未见跨入口任务登记、可回溯验证证据、可重算 Evaluation、受控 Reflection、独立经验版本或检索反馈实验链。当前组件可提供原始观察和接入边界。下一步设计见 [架构](architecture.md)，是否值得学习要由 [基线和实验](evaluation-strategy.md) 决定。
