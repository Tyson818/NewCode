# T1 · 后续开发任务

**本轮状态**　T1 终审两项 P1、四项 P2 和一项 P3 的结果见 [验收记录](checklist.md)。C35 继续保留基线失败与平台缺口，未启动 T2。

| 终审项 | 任务与验证 |
| --- | --- |
| P1-01 | D06、D14 的绑定隔离及写后真实回灌，开关双组注入、嵌套和复制上下文 |
| P1-02 | D14、D15 的部分 Token 约束、可计费对照与整笔冲突剔除 |
| P2-01 | D22 复验只读时到期的必需依赖和任务窗口 |
| P2-02 | D19、D22 冻结角色、丢失关系及 21 个可见子流的全量匹配 |
| P2-03 | D22 用户拒绝与沙箱拒绝分别计数，不改权限决策 |
| P2-04 | D11、D23 分析多工具路径、压减重复处理并按原门槛复测 |
| P3-01 | D23 增加逐轮归档，原始文件、脚本、环境及独立复算保存在项目外 |

Skill 发现的重复读取与路径检查优化另有 `tests/test_skills_paths.py` 对照，覆盖内容刷新、字节摘要和链接类型拒绝。功能回归集中在 `tests/test_trace_final.py`，性能入口为 `tests/test_trace_performance.py`。

**T1.4 执行记录**　D22 已落地，D23、D24 的交付证据与未核验项见 checklist。整体验收发现的多入口关停、辅助流、文件证据和持久化性能问题随本阶段修订。D01–D13 继承 T1.2 已提交实现，D14–D21 见 `a558f4b`。文中以往阶段状态按当时范围理解。

**T1.3**　D14–D21 已接入，关联辅助逻辑集中于 `newcode/trace/flows.py`。在 D13 的独立写入器上复用 v1 契约，补充本机来源策略及白名单。下方 T1.2 的未实施说明仅描述当时状态。

**T1.2 第二轮整改与定向验收通过。** D01–D13 的勾选仅代表相应开发任务。跨阶段验收以清单中的分项证据为准。此段为 T1.2 时的阶段说明。适用 [需求](spec.md)、[方案](plan.md) 和 [验收清单](checklist.md)。文件均相对仓库根，列出的新路径是建议落点。每项只动列出的实现和对应测试，未证实有必要的相邻模块保持原样。

P0 优先保障执行与安全，P1 也是 T1 交付前必做。顺序按依赖关系确定，后置 P0 仍需先完成其 P1 依赖。每项须先构造可重复失败或可独立断言的夹具，再接入最窄的观察点。每个 D 项按字段契约、正常路径、失败路径、回归逐步完成。验证命令为 `python -m pytest -q <该项列出的测试文件>`，例如 D06 运行 `python -m pytest -q tests/test_trace_execution.py tests/test_agent_scheduler.py tests/test_tools_executor.py`。D24 另按清单执行全量和交互测试。每阶段通过对应检查方可继续开放下一个范围，未达到整体验收前不默认开启。

## T1.1 · 定义事实并接通内存观察器

- [x] **D01 · P0 · 无前置 · AC01、AC02**　新增 `newcode/trace/__init__.py`、`types.py`、`recorder.py` 和 `tests/test_trace_contract.py`。实现冻结对象、空实现、可控时钟与可注入 ID。用假接收器断言禁用时不求值、不创建工作线程，观察器抛错不吞业务异常。
- [x] **D02 · P0 · D01 · AC05、AC12**　新增 `newcode/trace/privacy.py`、`tests/test_trace_privacy.py`。冻结事件字段白名单、来源降级、长度与类型校验、匿名别名。喂入嵌套哨兵和伪造权限，检查入队前结果与诊断。
- [x] **D03 · P0 · D01、D02 · AC02、AC03**　新增 `newcode/trace/scope.py`、`tests/test_trace_identity.py`，调整 `newcode/application.py`、`newcode/cli.py` 的内部执行参数。实现临时会话、代次和宿主 TaskLink。用继续、修订、重试、冲突、恢复、清空及本地命令验证身份关系。此时只接测试宿主。
- [x] **D04 · P0 · D03 · AC03、AC11**　调整 `newcode/agent/loop.py`、`newcode/cli.py`，新增 `tests/test_trace_loop.py`。覆盖迭代、直答、提前结束、取消与消费者关闭。独立统计生成器实际消耗和 checkpoint 结果，断言只封口一次。
- [x] **D05 · P0 · D04 · AC04**　调整 `newcode/agent/loop.py`、`newcode/permissions/manager.py`，必要时在 `newcode/application.py` 的确认代理边界取等待结果。新增 `tests/test_trace_permissions.py`。一次性分配提议与决策 ID，验证混合搜索、模式早退、人工拒绝、策略拦截与同批跳过，确认不增加询问。
- [x] **D06 · P0 · D05 · AC04、AC11**　调整 `newcode/agent/scheduler.py`、`newcode/tools/executor.py`、`newcode/agent/loop.py`，新增 `tests/test_trace_execution.py`。保留原下标，向 worker 显式传引用。以屏障强制乱序、重复 call ID、未知工具、取消后返回与执行后采集失败，核对真实 run 次数。
- [x] **D07 · P0 · D04、D06 · AC03、AC04、AC05**　调整 `newcode/context/manager.py` 和 `newcode/agent/loop.py` 的 Hook 结果边界。复用 HookEngine 的拒绝结果、外置返回值及已有历史替换结果，无需改动 HookEngine、prevention 和 history。新增 `tests/test_trace_context.py`。对照真实上下文版本和外置结果，验证 Hook 拒绝、历史替换与压缩失败都不覆盖早期事实。

**首轮整改**　`tests/test_trace_review.py` 覆盖 P1-01 至 P1-05 和 P2-01、02、03、05。D01、D04、D06 保护观察边界并校验因果顺序。D04 在收集器早退前观察提议并保证 CLI 消费失败先关闭。D05 同步调整 `newcode/permissions/types.py`、`confirmer.py` 和 `newcode/application.py` 的确认原因。D03 收紧续接条件并继承约束。D05–D07 兼容同步扩展，统一调度入口。以实际调用、请求、文件与 Future 完成信号对照采集结果。

**第二轮整改记录**　先把第二次审查的故障与边界写入 `tests/test_trace_review_round2.py`，补强 `tests/test_trace_review.py` 的固定预期，在原实现验证失败。复跑结果见验收清单。

- [x] D01、D05–D07 对应 P1-01 至 P1-04。隔离观察故障，恢复旧签名与单参数回调，按原提议核对调度，限制同步领取和批次寿命。
- [x] D01、D03 对应 P1-05、P2-02。将封口因果校验集中到 `newcode/trace/validation.py`，拒绝矛盾轨迹和已封口句柄复用后的续接。
- [x] D04 对应 P2-01、P2-03。核对整批提议提前关闭和内部错误之后的真实消费状态。
- [x] D01、D04–D07 对应 P2-04。使用独立预期与故障注入检验测试的检出能力，对照 HEAD、关闭和开启三组。第二次审查 P3-01 仅登记到 D10。

**第三轮定向整改**　将复审包的四组复现转入 `tests/test_trace_review_round3.py`。修复前确认失败，修复后原脚本及永久回归均通过，详见 [验收清单](checklist.md)。

- [x] D01、D05、D06 对应 P1-01、P1-03。隔离权限确认观察助手异常，旧批次回调额外执行时记录缺失。
- [x] D01、D03、D07 对应 P1-05、P2-02。拒绝跨迭代版本倒退的轨迹，旧签名入口复用封口句柄时撤销续接资格。

**出口**　内存记录可独立解释「拒绝后 final」「先执行后取消」「压缩后仍可追踪」。不需要 SQLite 就能跑以上测试。

## T1.2 · 私有持久化与降级

- [x] **D08 · P0 · D02、D03 · AC01、AC10、AC12**　在 `newcode/trace/policy.py` 隔离本机许可，沿用 `scope.py` 的会话域，新增 `tests/test_trace_scope.py`。实现本机私有许可、登记实例、来源域和路径复核。测试同仓多 worktree、非 Git、原路径复用、链接和不安全权限。未启用时不创建目录。
- [x] **D09 · P0 · D08 · AC10**　新增 `newcode/trace/store.py`、`newcode/trace/contract.py`、`tests/test_trace_store.py`。实现 v1 schema、版本门、索引、外键、已知迁移及事务回滚。在临时库验证空库、迁移中断、未来版本、跨域引用和重复开库。P3-02 在开流时冻结范围、会话、任务、尝试、轮次和流的身份信封，写入端不得回查可变宿主状态。
- [x] **D10 · P0 · D07、D09 · AC02、AC10、AC11**　扩展 `newcode/trace/store.py`、`recorder.py`、`privacy.py`，新增 `tests/test_trace_integrity.py`。实现批内依赖、事件幂等与投影、序号及首尾校验、未决子流和冲突降级。乱序与重投不得改变计数。P3-03 集中事件词表与类型化构造，校验生产端、隐私白名单及投影契约一致。第二次审查 P3-01 延至本项，单列参数 JSON 或 DSML 解析失败的占位事件，与普通未知工具分开，不保存参数片段，不改变 Provider 执行。
- [x] **D11 · P0 · D10 · AC10、AC11、AC14**　新增 `newcode/trace/writer.py`、`tests/test_trace_writer.py`。实现非阻塞有界通道、关键事件预留、限时批写、锁退避、独立健康计数与关闭。分别饱和普通区和预留，测内存峰值、前台返回和实际丢失。P3-01 禁止直接复用 T1.1 锁内同步探针执行 I/O 或等待，验证慢接收端和满队列不阻塞业务。
- [x] **D12 · P0 · D11 · AC10、AC11、AC12**　扩展 `newcode/trace/store.py`、`writer.py`，新增 `tests/test_trace_recovery.py`。加入过期、容量、晚到、异常退出恢复和活动进程保护。多进程同时写入与读取，只中断测试子进程，模拟满盘、损坏和线程故障，确认不回放业务。
- [x] **D13 · P0 · D08、D11、D12 · AC01、AC05、AC11**　调整 `newcode/application.py`、`newcode/cli.py`，新增 `tests/test_trace_lifecycle.py`。按开关装配，保持未适配来源禁用，在原有生产者之后独立清理。核对启动失败、重复 close、CLI/Web 延迟清理和缺失 sqlite3 时行为。

### T1.2 第一轮独立审查整改

- [x] D10、D12 · P1-01、P1-04　统一事务内有效时间、原期限与清理边界，验证策略调整、回拨重启、未清理依赖及有效父流迟到补齐。
- [x] D10、D11 · P1-02、P1-03　保存点回滚后标损冲突原流，区分新增、重复、拒收、失败和未知。独立查询事件 ID 与健康计数。
- [x] D09、D12 · P2-01　私有库初始化后原子发布。隔离子进程分别暂停于初始化事务和正式连接前，随后组合验证冲突、保留期变化和重启。
- [x] D08、D13 · P2-02　仅为许可检查在 `newcode/tools/types.py` 保留原始入口，在 CLI 和应用装配中核对。
- [x] P3-01、P3-02　新增 `tests/test_trace_persistence_round1.py`，强化真实满库、回滚日志、队列落库和强退断言。关停超时与已提交前缀分开验证。D23 保留跨负载关闭时延和峰值正式测量。

### T1.2 第二轮定向整改

本轮产品修改限于 `newcode/trace/store.py`。永久反例在 `tests/test_trace_persistence_round2.py`。

- [x] D10、D12 · P1-R01　分离已生效的过期事实与当前策略，验证校时、策略切换、过期积压和重启。
- [x] D10 · P1-R02　按整批最终归属标损，再计算父流。对照不同交错顺序、重开与重投。
- [x] D10、D11 · P1-R03　先核对库内身份和期限，逐项分类。核验独立连接中的事件 ID、原时间和写入端健康统计。

**出口**　应用可安全启停，锁与队列故障不传入业务。完整性不能只凭最后一条事件或某次提交判断。

**实施说明**　v1 是首个持久化版本。仅支持新建空库到 v1 的事务初始化，既有未知库不迁移。P3-02、P3-03、两轮 P3-01 已分别落实在冻结信封、统一字段契约、后台写入和工具解析占位类别。D13 在本机 CLI 上装配，Web 保持关闭，D18 再扩展来源。后续 D15 补齐手动压缩，D22 增加独立查看器。

## T1.3 · 补齐请求、证据与多入口

- [x] **D14 · P1 · D10、D13 · AC06**　新增 `newcode/trace/usage.py`、`tests/test_trace_usage.py`，调整 `newcode/providers/deepseek.py`。覆盖流式与非流式实际 create 边界、首块、元数据提取、去重、失败封口和 Decimal 价表。对照原 SDK 请求和可见事件。
- [x] **D15 · P1 · D07、D14 · AC03、AC06、AC07**　调整 `newcode/agent/loop.py`、`newcode/cli.py`、`newcode/memory/service.py`、`newcode/trace/recorder.py`，新增 `tests/test_trace_time.py`。显式关联主请求、手动/自动压缩、搜索与后台记忆，核对并行时间并集和时钟域。回归 collector、估算和预算，禁止用 Trace 校准原上下文。P2-04 延期至本项，为手动 `/compact` 单独建立维护流，覆盖成功、失败及打断，不伪造普通 Agent 轮次。
- [x] **D16 · P1 · D06、D10 · AC08、AC12**　新增 `newcode/trace/evidence.py`、`tests/test_trace_files.py`，调整 `newcode/tools/file_tools.py`。在已有授权写入分支记录操作、逻辑摘要与缺失原因。验证盲写、替换失败、已有修改、并发写和非 Git。对照 I/O 次数。
- [x] **D17 · P1 · D16 · AC08、AC09**　扩展 `newcode/trace/evidence.py`，调整 `newcode/tools/command_tool.py`，新增 `tests/test_trace_verification.py`。覆盖调用前拒绝、超时及两种返回路径。用固定输出验证计数、未知和伪造来源，串起「失败、修复、复测」。
- [x] **D18 · P0 · D13、D15 · AC02、AC05、AC12**　调整 `newcode/web/transport.py`、`newcode/web/webhook.py`，必要时调整 `newcode/web/app.py` 内部来源传递。新增 `tests/test_trace_web.py`。验证忙、收据重放、断连、504、后续混合会话与 Web 关闭。不得新增对外路由或改变协议。
- [x] **D19 · P0 · D13、D15 · AC04、AC05、AC06**　调整 `newcode/subagents/manager.py`、`newcode/subagents/runner.py`、`newcode/skills/runner.py`，新增 `tests/test_trace_children.py`。核对分派时绑定、守卫与缓存、跨轮领取和 worktree 隔离。子请求计一次。
- [x] **D20 · P0 · D19 · AC04、AC05、AC06**　调整 `newcode/teams/runtime.py`、`newcode/teams/member.py`，新增 `tests/test_trace_teams.py`。覆盖成员创建、实际激活、共享唤醒、二次权限、空闲和未绑定关系。用独立调用计数验证无重复归属。
- [x] **D21 · P0 · D07、D13、D15 · AC04、AC05、AC12**　调整 `newcode/hooks/actions.py`、`newcode/mcp/adapter.py`，新增 `tests/test_trace_external.py`。区分 Hook 提交、实际命令、外部调用和不可证效果。验证恶意返回不能改变策略或引发递归观察。

**出口**　各入口能声明来源和覆盖面，失败、缺报、并行、投递与执行分开查证。全量团队状态复制及外部系统内部追踪不列入出口条件。

## T1.4 · 本机查询与完整验收

- [x] **D22 · P1 · D12、D15–D21 · AC10、AC12、AC13**　新增 `newcode/trace/reader.py`、`__main__.py`、`tests/test_trace_reader.py`。实现固定 status/list/show。验证无密钥、无库、越界、坏库和到期数据，比较查询前后数据库与目录，检查未启动 Agent。
- [x] **D23 · P0 · D22 · AC01、AC11、AC12、AC14**　新增 `tests/test_trace_compatibility.py`、`tests/test_trace_performance.py`。同输入对照原行为、禁用及启用。测延迟分位、队列占用、追踪开销、提交延迟和关闭上限，复扫秘密哨兵。
- [x] **D24 · P0 · D23 · AC01–AC14**　新增 `tests/test_trace_e2e.py` 和仅供测试的 `tests/trace_demo.py`。提供临时目录、脚本化假 Provider 和 CLI 入口，执行定向、全量、tmux 对话与实际只读查询。按 [清单](checklist.md) 逐项记录证据与未覆盖面，失败项保持未完成。

**回归范围**　优先复用 `tests/test_agent_loop*.py`、`test_agent_scheduler.py`、`test_tools_*.py`、`test_deepseek_*.py`、`test_context_*.py`、`test_cli_*.py`、`test_web*.py`、`test_subagents_*.py`、`test_teams_*.py`。现有 `providers/base.py`、`agent/collector.py`、`agent/events.py`、`context/estimator.py`、`persistence.py`、`memory/store.py`、`commands/` 为兼容对照，预计无需改动。无新三方依赖、无 Web UI 改版。
