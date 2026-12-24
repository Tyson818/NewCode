# T1 · 技术方案与采集契约

**终审定向整改**　原正式基准与复审串行超限记录一并保留。最新结果见 [清单](checklist.md)。

- D06、D14 共用 ObserverScope。独立归属槽使数据槽读取失败时仍能登记损失。临时令牌验证领取上下文，退出先清空共享引用再恢复绑定。仅隔离观察代码，业务调用在保护段外执行一次。
- D14、D15 在累计快照合并后检查非负整数约束。输入下界取实报输入或已知缓存之和，输出下界取实报输出或推理量。输入可确定且输出已报告时校验总量等式。下界不回填缺项，冲突与流是否封口分别计算。
- D22 在开流事件上增加白名单 role，保持 v1 五表兼容。旧开流无角色时仅对完整、有输入且无关系的流沿用前台判定。只读公共查询在一次时钟采样下计算有效完整度，供状态计数、列表、详情、子流解析和任务时间共用。匹配票据集合独立于 ID 展示限额。权限按决策层和用户确认原因分列。
- D11、D23 在入队前检查信封、字段白名单与大小，保存不可变快照及唯一的排序 JSON 编码。写端仍核对实例、代次、来源和读写权限，直接提交的原始信封执行全部检查。同批复用同一不可变身份的转换。仅对新流整组成功插入且库内行数一致时复用已校验事件，按序重新判定因果。已有流、冲突回退和迟到事件仍查库重建。首条、满批及关闭唤醒写线程，保留 64 条或 100 ms、逐批重新授权、逐段路径与 ACL 检查、FULL 事务与保存点。
- D23 串行剖析显示每轮的三次 Skill 发现占关闭耗时约八成。每轮仍发现目录、重新读取并解析元数据、检查链接及目录边界。用 lstat 一次取得对象类型和大小，解析与摘要共用同一次读取，保留原换行解析和原字节摘要。关闭路径不再创建空轮次的归属令牌。业务计时结束后再统一 Windows 临时根的 repr 转义，便于跨目录比对。
- D23 可运行 `python tests/test_trace_performance.py --archive <项目外新目录>`。每进程计时结束后输出原始样本，预热与正式用时及逐事件延迟分列。签名、健康、关闭和数据库核对沿用原逻辑。专项复测和独立复算脚本与归档放在一起。

### D22–D24 实施与验收修订

- 查看器按当前工作区推导读取域，先校验私有路径、格式与文件身份。使用 SQLite URI mode=ro、query_only、关闭 trusted_schema、只读事务与 v1 结构校验，结束后复查绑定及文件。到期按策略截止、有效期及已观察时钟过滤。展示前再次验证字段、序列和生命周期，错误只输出固定状态。关联只查当前库，不累计共享流费用。未消费的分派与损坏流分开提示。
- 实际使用 UTC 纳秒与进程内单调纳秒。单个 recorder 生成随机 scope，不跨 scope 或实例计算 Task 时间。最多 128 个完整可见前台轮计算截至最后终态的观察窗、累计、并集与轮间空隙。开销字段 capture_ns 记录封口前同步事件提取和入队时间，旧封口可缺。后台可见延迟通过独立连接测量。手动 compact 单独核验历史版本，Hook 内部调度使用局部 (0,0) 而无模型提议。工作树外 Teams 只记共享、守卫和内部调用边界。启用 Coordinator 不扩大权限。
- 双来源关停原先各等一次，注入阻塞实测 566.7 ms。改为每个应用共享 270 ms 截止线，超时仍标 loss_unknown。多项无依赖的同流写入以一条参数化多值 INSERT 减少往返。唯一性冲突按原逐条算法分类。保留事务、保存点、同步级别及 ACL 校验。默认落库事件的 UUID 复用同流随机前 32 位改善索引局部性，其余位来自独立 UUID。自定义 ID 工厂原样保留。
- 基准命令 `python tests/test_trace_performance.py`。git archive 仅导出 `0b4bc5a` 的 newcode 到临时目录。三种模式分别启用独立解释器和临时 HOME，工作根相同。每请求 2 个模拟 SDK 块，直答 1 请求、串行 3 请求两次单工具、并行 2 请求同批两个只读工具，各延迟 1 ms。校验请求、公开事件、会话与工具调用摘要。每轮计时仅覆盖 run 和采集生命周期。独立连接每轮后按追加 rowid 读取本次新增的事件，按事件时间计入轮询延迟，八轮突发后等待提交。再独立核对所有封口和序号覆盖。初版只在八轮后才开始读且等到每轮完整，额外包含随后多轮执行与尾部等待。两种口径保留原门槛。

### D14–D21 落地差异

- v1 事件白名单扩充 `request.begin/end`、`command`、`file.write`、`snapshot`、`flow.begin/end`、`dispatch`、`relation`、`boundary`。限定类别、随机内部标识、数字与 Decimal 字符串。请求配对验证，工具证据限制在调用区间内。上下文槽只覆盖同步调用或单步迭代，分派票据只携带冻结父身份、随机链接、用途、单调时刻与观察器弱引用。独立流各有封口，不把派发当作执行或子流完整保证。
- `usage.py` 每请求合并累计快照，显式 0 可用。响应模型未知时不套用其他模型价。可选本机 policy 顶层 prices 数组，每项 model、from_ns、until_ns（UTC 左闭右开）、version、currency、rates。每百万 Token 十进制字符串，input/output 或 hit/miss/output，歧义时留空。累计工作与区间并集仅同流计算。手动 compact 独立维护，自动压缩、搜索和记忆均分用途。
- `evidence.py` 对已有内存中的低风险逻辑文本使用进程临时密钥派生 Run 内匿名摘要，不取原路径、盲写前像或额外 Git 状态。快照只能由宿主显式传入，独占与完整同时成立才接受命令归属。解析器 v1 仅处理有限简单 pytest/unittest 命令和短输出。无独立验证时仅作 external_output。
- 绑定项 origins 可列 cli、web、webhook，read_origins 独立授权，缺省为空。分别写 trace.sqlite3、trace-web.sqlite3、trace-webhook.sqlite3，并检查各库来源约束。混合会话在收到 Webhook 后保守停止 Web 采集直至宿主重启。独立工作树只留边界，Teams 共享唤醒不平摊调用。Hook、MCP 只标识边界，不推断远端效果。

T1.2 第二轮整改后的持久化契约见第 7 节，后续阶段保留设计方案。需求编号见 [spec.md](spec.md)，任务与验证见 [task.md](task.md) 和 [checklist.md](checklist.md)。源码定位基于 `0b4bc5a`。设计沿用 T0 的 [现状审查](../architecture/current-state.md)、[设计取舍](../architecture/design-decisions.md) 与 [评测切分](../architecture/evaluation-strategy.md)。

## 1. 架构选择

| 路线 | 能得到的事实 | 风险与取舍 |
| --- | --- | --- |
| 从归档、Hook 或前端事件重建 | 最终消息、部分动作与显示顺序 | 压缩、回灌、早退和恢复已改变可见信息。UI 消费可能中断，Hook 自身能拒绝操作。排除 |
| 各执行点直接同步写库 | 靠近事实，写入成功即可查询 | 慢盘、锁和迁移进入首响应和权限路径。多线程连接和业务异常耦合。排除 |
| 在事实发生处生成小事件，独立后台写库 | 可见权限层、实际执行、取消竞态与真实计数 | 接受崩溃尾部丢失，显式核对缺口。推荐 |

```text
宿主接收与分派 → 当前轮不可变关联信息 → AgentLoop / Provider / worker / 工具
                      ↓                         ↓
                本地范围策略 → 类型化字段提取 → TraceRecorder.try_emit
                                               ↓ 非阻塞
                           健康计数 ← 有界队列 → 单写线程 → 独立 SQLite
                                                               ↑
                                         本机只读查看器 → 范围校验与固定查询
```

建议新增 `newcode/trace/`。只依赖 Python 标准库。应用层负责装配，执行层只依赖窄接口。观察器不得取得执行工具、发送模型请求、修改 Session 或响应权限的能力。

| 模块 | 职责与边界 |
| --- | --- |
| `types.py`、`scope.py` | 冻结值对象、枚举、ID、来源与版本。加载本机策略、核验范围、生成会话代次及关联令牌，拒绝跨域引用 |
| `recorder.py`、`privacy.py`、`validation.py` | 提供空实现和安全观察入口。字段选择、大小检查、匿名化先于队列。封口校验只读取安全事件，不回访业务对象 |
| `usage.py`、`evidence.py` | 纯函数归一化计数、计费及判读受限测试摘要。无客户端、路径访问或子进程能力 |
| `writer.py`、`store.py` | 线程、容量、诊断和关停。隔离 sqlite3 导入、版本校验、迁移、事务、清理和一致性投影 |
| `reader.py`、`__main__.py` | 固定只读视图、本机命令与安全展示。不能触发写入器、应用初始化或历史回填 |

**依赖方向**。`types` 无业务依赖。`scope / privacy / usage / evidence` 只依赖值类型与标准库。`recorder` 通过注入的非阻塞接收接口投递，不导入写入器。`writer` 依赖 `store` 和值类型，`reader` 复用范围校验与只读 schema 常量。应用层装配各实现，Trace 包不反向导入 AgentLoop、CLI 或 Provider。

建议接口为 `begin_turn(binding, task_link, input_shape) → TurnHandle`、`child(kind, parent_ref) → ExecutionRef`、`try_emit(ref, kind, fields) → None`、`seal(ref, outcome)`、`close(deadline)`。禁用时复用空对象，跳过字段计算。启用时只传冻结标识和已校验基本类型。采集对象构造、时钟、提取和提交均放在安全边界内，仅吸收观察器自身故障。不得把业务执行包入吞异常的回调，保持原有异常、取消、生成器关闭和返回值。

### T1.1 已实施的内存契约

第二轮整改将业务调用和关联信息的生命周期分开。旧扩展只接收原有参数。执行依据原权限结果和调度结果，观察依据本次同步调用及原提议对象。每个观察入口单独降级，禁止捕获业务异常后重试。完整性校验同时核对事件顺序与字段含义，续接只接受已通过该校验的有效候选。

- `TraceRecorder` 仅供受控本机宿主显式注入。默认传 `None` 作为空实现。`with recorder.capture(session, link=..., constraints=...) as turn` 管理轮次，`AgentLoop.run(..., trace=turn)` 消费一次。CLI 内部参数 `trace_recorder` 在实际分派后启用，checkpoint 之后关闭。没有配置开关、数据库、线程或后台队列。
- 每个 Recorder 对应一个临时宿主范围。SessionScope 仅弱引用最近会话，保存一份候选身份。切换会话对象或原地更换 session_id 即换代。仅在本进程用带范围密钥的摘要比较变化，不把归档 ID 或摘要写入事件。完整采集封口后才提升为续接候选。继续、修订和重试将宿主白名单约束与既有约束合并去重，延续 omitted。显式续接只接受同范围、同会话、无并发歧义的上一轮身份原对象。来自其他宿主、复制、过期和不匹配的链接不续接。普通入口不推断语义。完整工作区绑定留给 D08。
- 每个 Trace 是单一逻辑生产者。当前用 `(trace_id, iteration, index)` 标识原提议，决策按事件 ID 和序号区分。每轮锁保护序号、同步交付和批内领取，锁外执行工具。事件持有不可变字段、UTC 与单调纳秒时间、事件及策略版本。该单时钟域仅适合进程内核对。未来跨进程存储契约在 D09–D10 重审。
- `semantics=not_retained` 始终成立。`constraints` 只保留宿主传入的至多 8 个允许类别，`constraint_coverage` 区分 host_supplied、omitted 和 unavailable。当前输入桶是进入循环的文本形状，review 和 Skill 变换不保留原始需求。缺失语义不能由类别和工具成功推回。保留的匿名引用使用内部 UUID，不接收外部工具 ID、文件正文或异常文本。
- 每实例默认上限为 8 个活跃流、每流 512 次已分配序号的投递、16 份已关闭快照。构造上限分别为 64、4,096 和 128。无独立接收缓存，内建接收端只保存有界事件。可选同步 receiver 是可信测试探针，必须立即返回布尔值且不得长期持有事件、递归发射或等待其他 worker。调用方另存的快照由其负责释放。禁止将此同步入口接到生产 I/O。
- 活跃流以弱集合计数，宿主在 finally 封口，释放流对 Recorder 和事件列表的引用。历史超限淘汰最旧快照，`clear()` 清历史和候选身份，不取消已运行工具。进程退出后无恢复能力。健康数据仅含饱和的启动/封口拒绝计数及各流丢失计数，不存异常对象。无法建立流时只计拒绝，不伪造空轨迹。
- 隐私提取、字段校验、时钟、ID、构造、接收器失败或拒收均单独记缺失。内存报告 `capture_completeness=complete|partial|unknown`，`persistence_status=not_applicable`，`trace_integrity=capture_only|incomplete`。只有首尾、唯一终态、序号、提议处置及已观察的配对步骤一致且无损失时才允许 capture_only。后文完整持久化判据自 T1.2 起适用。
- 开始和结束由 `safe_begin`、`safe_close` 保护。`observe` 只包围观察操作。`trace.open` 与 `trace.seal` 由 Recorder 保留。按认领、输入、迭代、提议、确认、决策、调度、进入、返回、处置逐项校验，允许不同原下标交错。执行终态之后只允许消费者结束、可选 checkpoint 和封口。CLI 消费者异常时先显式关闭迭代器，保留原异常及 `consumer.end=exception`。
- 完整 `ToolCallEvent` 到达时按迭代累加原下标。直到整批开始事件都消费完才移交提议。在开始事件处关闭时，未派发的整批记为 interrupted。已执行工具缺少记录时不得回填未执行。内部错误转换为停止事件后，继续消费完和主动关闭分别记 exhausted 与 closed，CLI 消费者失败记 exception。
- 只向已知的循环方法传入内部观察参数。旧签名扩展按原接口调用一次，无法确认覆盖时记缺失。同步调用用 ContextVar 交接目标及本次参数，领取时验证原上下文令牌。嵌套的关闭路径遮蔽外层绑定。复制上下文无法代领，退出时清空临时引用并恢复外层。读写、恢复和观察回调自身的异常仅影响采集。业务调用位于异常保护范围之外。
- 调度器沿用单参数回调。每批用 `Dispatch` 将原提议对象映射到 `CallRef`，同一调度调用内拆批可重复读取映射。单个对象只允许入队和领取各一次，未知工具独立收口。worker 从本批回调领取引用，不依赖 ContextVar 传播、外部 ID 或重排后的下标。重复、复制、过期回调和未领取记录均不得补猜，调度退出后释放映射。
- `validation.py` 在封口时核对终态和结束原因、迭代顺序、上下文准备及版本、确认来源与授权、工具返回和错误码、批次处置及后继迭代。矛盾轨迹不可续接。复用已封口句柄会撤销对应会话的候选并计拒绝，原快照保持不变。句柄仅用弱引用联系原记录器。
- `ConfirmationResult.cause` 是内部固定原因，默认 unknown，不参与相等比较或授权。`confirmation.end` 只记录白名单原因和结果，`permission.decision` 另记生效层。迟到回复先移除等待项时保留该次超时标记。断连和取消无法细分时用 confirmation_interrupted。禁止解析展示文案，不改变对外确认协议。
- 第三轮整改中，`PermissionManager` 用 `observe` 单独保护确认前后的 `emit_call`，保持确认与规则更新逻辑不变。`Dispatch` 清空映射后用弱引用联系原 Turn，重复或过期领取只计缺失。封口时保留上次 `context.end` 的版本下限，拒绝后续 `context.begin` 倒退。旧签名 `run` 无法接收观察参数时由控制器代为认领，使两种入口都能撤销已封口句柄的续接资格。
- 手动 `/compact` 独立维护流留到 D15。当前仅验证上下文方法级观测，不能据此声明完整维护流可追溯。

## 2. 身份、顺序和生命周期 · AC02–AC05

| 实体 | 身份与关系 | 记录要点 |
| --- | --- | --- |
| Scope | `scope_id` 指本机主体、绑定项目、工作区实例及入口信任域。子执行保留入口域并另标当前来源。`binding_epoch` 标记重新绑定 | 每工作区独立库，域内复核。`workspace_instance` 采用注册时随机 ID，Git 起点仅在已有授权元数据可用时留匿名引用 |
| Session | `session_ref + generation` | 合法归档身份映射为本地不透明引用，无归档为临时引用。恢复、清空、重新打开均换代 |
| Task | `task_id` 是宿主新建的逻辑目标，附 `goal_rev`、`boundary_reason`、`confidence` 和约束项引用 | 独立于 Team Task、SubAgent task、Web request、模型 call ID 和投递收据 |
| Run | `run_id` 归一 Task，可有 `parent_run_id` | 一次尝试可含多轮。明确重试新建根尝试。委派用子尝试，多个父或无法唯一分配的协作用关系表表达 |
| Turn | `turn_id` 关联 Run 及会话代次 | 一个实际输入一轮。普通、固定 review、共享 Skill 要标记变换。子执行实际运行 AgentLoop 时另建自己的轮 |
| Trace | `trace_id` 代表一个能单独核验完整性的事件流 | 每 Turn 恰有一个前台 Trace。独立异步作业另建 `kind=background` 流，可无 Turn，带发起引用。无外部任务假冒业务轮 |
| Iteration | `(trace_id, iteration)` 从 1 递增 | 以实际进入循环为准，轮前取消可为 0 次。一次迭代可无模型或有多个请求 |
| Model Request | `request_span_id` 归所属 Trace，关联迭代或后台用途 | 一次可观察的 SDK 调用一个 ID。用途、父调用、起止、首响应、结束类型、Usage 和成本分别存放 |
| Tool Call / Tool Result | `call_span_id`、`batch_id`、原始下标、提议来源、可空请求引用 | 提议 1 对 0..1 个规范最终处置，另存底层执行结果与合成回灌来源。重复外部 ID 不去重 |
| Permission Decision | `decision_id` 归一 call，按层和次数排序 | 检查、询问、选择、生效决策和二次拦截分开。绝不存可复用授权 |
| File Change / Verification Evidence | `evidence_id` 归一调用或受控夹具步骤 | 操作、基线、目标、版本、来源、归属、前后摘要或验证观察。一次调用可有多份 |
| Execution Outcome | 前台按 `trace_id` 唯一，后台单列 | 保存原 StopReason、finish 分类、消费者状态、异常类型和未决子项。无成功标签、分数或奖励 |

所有内部 ID 用标准库随机 UUID，禁止用用户文本生成可猜 ID。外部对象只取本地命名空间映射或短期匿名引用。`links` 区分 `spawned_by / activated_by / notified_in / retried_from / shared / external_boundary`。项目隔离边界外只在父侧留委派类型、随机本地占位与未知覆盖，不写子库路径、原 ID 或可解引用边。共享激活无法归属时单独记共享流，Task/Run 允许为空，不虚造一对一关系。

**跨轮协议**。宿主在已受理且将执行输入时传可选内部 `TaskLink(action, task_id, run_id, goal_rev, generation)`。仅信任宿主产生的绑定，核对本地尚活跃的唯一候选、主体、来源域、会话代次和目标版本。`continue` 沿用尝试，`amend` 追加约束并增修订，`retry` 另起尝试。无信号默认新 Task。冲突、恢复或会话切换断开续接并记原因。T1 用内嵌宿主与夹具证明协议，普通 CLI/Web 无显式信号时保守拆分。暂不增加聊天语法、自动关联旧会话或额外模型判断。多目标只保留一个目标组及可得分项。

轮末封存执行，目标仍可未决。宿主明确结束、切换、撤销或超时才记录相应任务边界。空闲只记挂起。例子为 T 的 R1 第一轮测试失败，明确续接后第二轮改写并重测，两个 Trace 各保留一次验证。若明确重试则改属 R2。任一 final 均不产生任务成功字段。

**事件信封**。每个 Trace 只有一个逻辑生产者，由本进程该流的轻量分配器为各 worker 同步分配 `producer_id + seq`。`seq` 从 1 开始，在投递尝试前分配，失败不退号。另有 `event_id`、`kind`、`parent_span_id`、`span_id`、`observed_utc_us`、`clock_id`、`elapsed_ns`、`origin`、`event_version`、`policy_version`、`availability` 和 `truncated`。同一流按序号重建观察顺序，原下标表示提议顺序，实际起止另计。跨流靠显式关联，禁止用入库顺序或 UTC 推测因果。进程或独立作业更换流。结束记录给出含自身的最终高水位、已知丢失数和未闭合项。完整条件见第 7 节。

## 3. 事实产生点与事件流 · AC01–AC05

下表路径相对于 `newcode/`。每个点复用业务已有判断，只记录经过的分支。已有 [源码索引](../architecture/current-state.md) 给出更完整的调用链。

| 位置 | 建议事件与采集时机 | 陷阱与边界 |
| --- | --- | --- |
| `application.py:110–273`、`cli.py:589–793` | 创建应用时注入可选观察器。在分派前暂存输入形状，实际进入执行才 `trace.open / input.accepted`。分别标记用户意图与 review、共享或隔离 Skill | 空输入、本地命令、拒收均不建业务轮。`/clear` 和恢复更换 generation。应用注册独立清理项，在原有子任务、Hook、记忆等生产者收尾之后关闭 |
| `web/app.py`、`web/transport.py:257–298,370–440`、`web/webhook.py:124–295` | 在提交、入队、消费之间显式携带来源和本地关联。对获许可的投递只记受理、运行和回执状态，可用独立状态流 | 重放、忙或格式拒绝不建新 Turn。HTTP 504 并不证明执行停止。保留非交互权限克隆策略。UI 队列溢出可能引发取消，Trace 不共用该队列 |
| `agent/loop.py:136–224`、`agent/config.py` | `iteration.begin`，观察开始前取消、实际停止和异常。在 yield final/stop **之前**记 `agent.terminal`，外层 finally 仅补消费者退出或无终态的中断 | `GeneratorExit`、异常、取消信号、实际停机分开。保留原 StopReason 枚举，未知值归 other。防止重复收尾 |
| `agent/loop.py:250–402`、`context/manager.py:23–67`、`context/prevention.py`、`context/history.py` | `context.begin/end`、`artifact.externalized`、`history.compacted`。在实际外置或历史替换成功处计数量、版本、触发类型与耗时，失败也可见。手动压缩用维护流 | 不留草稿、外置地址或正文。先前事实已从各工具独立采集。直答、合成工具、搜索参数替换与混合搜索早退均可无常规模型步骤 |
| `agent/loop.py:389–489,749–896`、`permissions/manager.py:80–147`、`application.py:347–415` | 解析出完整提议后、任何早退前发 `tool.proposed`。跟踪模式、硬拒绝、沙箱、规则层、询问、实际 confirmer 起止、结果、生效策略、Hook 与取消。用原索引穿过两次过滤 | `AgentToolCallStarted` 在权限之前。整批拦截时逐项记被拒与连带跳过。不得补跑权限检查。无法区分取消、失联和主动拒绝时只记可证原因 |
| `agent/scheduler.py:34–118`、`agent/loop.py:565–581`、`tools/executor.py:9–43` | `tool.queued / worker.enter / tool.enter / tool.return / call.closed`。调度项携带原始引用，线程池内记录起止。团队二次门、工具查找和底层 run 明确分层。执行器在 ToolFailure、普通异常及返回分支采集固定码 | 调度器按索引重排。批量结果已写进 session 后前端可能只看到部分结果。执行事实在 worker 侧保留，外层合成回灌不二次计执行 |
| `hooks/engine.py`、`hooks/actions.py:309–371`、`mcp/adapter.py` | `hook.decision` 区分 BEFORE_TOOL 否决与动作提交。HookToolGateway 自有非交互检查与执行另标父引用。MCP 区分适配器调用与远端未知效果 | Hook 观察自身不触发新 Hook。只留批准的类别、计数和错误码。MCP 返回文本始终外部不可信 |
| `cli.py:927–1075`、`memory/service.py:72–135`、`persistence.py:133–175` | 消费层标记流是否耗尽、checkpoint 尝试与可得结果，之后 `trace.seal`。在实际提交自动记忆时传旁路不可变引用，后台起止另流 | final 后继续迭代才可能提交记忆。`_safe_checkpoint` 吞异常，须在捕获处分辨失败。SessionArchive 重写快照，恢复可截断工具对，禁止据此补录或改变其格式 |
| `skills/runner.py:60–105`、`subagents/manager.py`、`subagents/runner.py`、`teams/runtime.py`、`teams/member.py` | 启动时冻结委派、角色、代次、来源、可得的任务修订与激活引用。分别记实际 activate、守卫拦截/缓存、返回、通知消费和 idle | 创建轻量成员并非开始执行。通知到达轮只增加关系。共享唤醒不强分摊，过期代次不得嫁接。idle、TeamTask 完成、代码集成与复验分列，未观测部分明示缺失 |

**工具状态分解**。固定记录 `proposal_origin=model|host|hook`、`gate=allowed|denied|skipped|unknown`、`entered=yes|no|unknown`、`effect=observed|possible|none_proven|unknown` 和 `result_origin=actual|synthetic|cache|missing`。只有明确未派发、拒绝、未知工具或 worker 取消分支能断言底层未进入。守卫或适配器入口不等于内部工具执行。入口存在但返回丢失时保留 entered=yes。观察故障不能产生业务 ToolResult。失联、超时、请求取消均不能反推没有副作用。

**反例回放**。同批 A、B、C 中 A 被用户拒绝，B 和 C 并发只读，C 先返回。记录三项提议、A 的确认等待与合成拒绝、B/C 的真实起止和各自返回。可按 A/B/C 展示原顺序，也能查到 C 先于 B 完成。下一次模型给出 final 后，仍是三项提议、两项进入、一次拒绝和一个自然结束。

## 4. 请求、Usage 和时间 · AC06–AC07、AC14

### 4.1 现状和传递方案

[DeepSeekProvider.stream_chat](../../../newcode/providers/deepseek.py#L97) 在生成器真正迭代时调用 SDK，当前只处理文本、工具增量、DSML 与 finish reason。[ProviderEvent](../../../newcode/providers/base.py#L19) 没有专用用量事件。[StreamingTurnCollector.consume](../../../newcode/agent/collector.py#L29) 对未匹配事件尝试读取 usage 属性或字典键，逐次发出 [AgentUsage](../../../newcode/agent/events.py#L58) 并留下最后一次。正常路径 [AgentLoop](../../../newcode/agent/loop.py#L356) 将结果交给 [ContextManager.record_usage](../../../newcode/context/manager.py#L63)，可能改变 [估算锚点](../../../newcode/context/estimator.py#L62)。已有假事件测试无法证明真实流报告了用量。

选择在 Provider 侧被动观察。保留现有 SDK、请求体、事件联合类型、collector、AgentUsage 和 record_usage 语义。新增用量只走 `request observer → UsageAccumulator → request.end → model_requests`，不回灌旧链。将来若需校准压缩策略，单独立项验证。

1. 在迭代消费期间绑定用途与父引用。用标准库 ContextVar 的 token 在 finally 恢复，作用域限定为实际调用或单次迭代操作，不跨 yield 暴露给外层消费者。线程池及后台队列显式携带冻结引用，禁止在共享 Provider 上放可变 current_turn。若底层在生成器 finally 需要封口，使用实际开始时捕获的引用，不重新读取当前轮。生成器只构造未消费时请求数为 0。
2. `providers/deepseek.py:119` 的 SDK create 调用前分配请求 ID 和开始时刻。`search_web:73–95` 独立覆盖非流式返回。每个 chunk 在读 choices 前先观察元数据。当前 DeepSeek 流末有可能在带 finish_reason 的同一块返回整次用量，默认也能收到。兼容 choices 为空的独立 usage 块，不要求打开新选项，不多消费一块。[DeepSeek Chat Completions 官方说明](https://api-docs.deepseek.com/api/create-chat-completion/)
3. 只取白名单非负整数，拒绝布尔值、越界和错误类型。兼容 SDK 对象及字典。usage=null 不抹去先前值。相同快照只认一次，部分一致快照可补齐，已知增量格式需另建适配器。终块提供完整权威累计值时优先该快照，多个权威值矛盾或无可判定权威的冲突标 `conflict`，排除冲突项。总数或缓存分拆自相矛盾时保留异常标记，禁算该笔费用。
4. 正常耗尽、创建失败、部分响应异常、消费者关闭均在安全 finally 中封口一次。区分 `ok / failed / interrupted / unknown` 和 `actual / partial / missing / conflict`。失败也可有真实用量，中断后不为计费继续读取。SDK 内部不可见的传输重试不虚构次数。未适配 Provider 只报告应用调用和覆盖缺失，不伪称已发请求。
5. caller 标记 `main / subagent / team / skill / search / compact_auto / compact_manual / auto_memory`，未来保留 `evaluation / reflection`。用途互斥，另存 actor 和触发方式。请求只归直接所属流，汇总按 ID 去重，迟到后台费用独立显示，共享流不重复分摊。

| 持久化字段 | 来源与规则 |
| --- | --- |
| `provider / model_requested / model_returned` | 本地许可的提供方和型号 ID，未知自定义别名归 other。返回型号缺失单独标记，不用 URL 或请求正文识别 |
| `input_tokens / output_tokens / total_tokens` | 对应 prompt_tokens、completion_tokens、total_tokens。真实缺项为 NULL，派生总和另列 derived，不伪造 actual |
| `cache_hit_tokens / cache_miss_tokens` | prompt_cache_hit_tokens 或 prompt_tokens_details.cached_tokens 为同一口径，不能相加。miss 取 prompt_cache_miss_tokens。缓存是输入分项 |
| `reasoning_tokens` | 仅取 completion_tokens_details.reasoning_tokens 的数值，属于输出分项。禁止读取、记录或估算隐藏推理内容 |
| `estimate_input / estimate_output / estimator_version` | 只接收已有同口径估算，未知为 NULL。上下文预测与 SubAgent 预算估计不作真实账单 |
| `price_version / currency / estimated_cost / cost_status` | 本机受控价表按 provider、型号、有效期和币种匹配，无默认价格。用 Decimal 计算，十进制文本保存，展示时舍入 |

例如一个 100 输入、20 输出、120 总量、60 命中、40 未命中、5 推理的累计快照重复两次，仍算一次 120。分档估价为 `(60 × 命中单价 + 40 × 未命中单价 + 20 × 输出单价) / 计价单位`。统一输入价则直接乘 100。缺少某种计价所需字段、型号不明或无匹配价表时该笔为 unknown。不混加币种。展示「2 笔有 1 笔已知，共已报告 120 tokens，1 笔缺失」，全缺时总量未知。费用仅为估价。

### 4.2 时间口径

- 存 UTC 微秒用于展示及过期。每进程随机时钟域，用 `time.monotonic_ns()` 求差，事件存相对该域原点的偏移，负值或跨域差值无效。系统时间跳变只影响展示可信度。异常时钟暂停基于时间的破坏性清理。
- 轮次墙钟为接受执行至终态或消费者中断，单列 checkpoint 和收尾。Task 在同域且存在明确开始与结束时统计首次执行到显式边界的总耗时，包含轮间等待。未结束报「截至最后观察」，跨域仅列分段和缺口。另列各前台活动区间并集与各段累计，后台尾部另计。
- 模型记录 create 前至结束、首个 SDK 返回块和首次可展示文本/工具增量三种时点。后两者分别表示首响应和首有效输出，不能由 finish 代填。非流式只报整次及可观测返回。流式总历时可能包含消费者停顿，不解释为纯网络时间。
- 工具区分排队、worker、底层 run。权限等待用实际确认函数开始至返回，策略检查另计。上下文准备、外置、压缩和其模型调用是嵌套区间。后台分排队与处理。并行工具各 80 ms、重叠 60 ms 时累计 160 ms，活动并集 100 ms。嵌套、并发均不能直接相加推算总耗时。
- 单独测观察器同步提取与入队时间、排队延迟、后台批次写入与查询可见时间、积压峰值和丢失。以每轮计数器和批次指标记录，不递归为 Trace 自己生成事件。最终以关/开对照检验。

## 5. 文件与验证证据 · AC08–AC09

### 5.1 从已授权的操作读取有限事实

[文件工具](../../../newcode/tools/file_tools.py#L66) 的 write 返回只说明该次写调用完成。replace 已有读取和单次命中判断，可能在读取与写入间发生并发变化。只在已有操作处取值，不为了观测增加 stat、read、Git 命令、diff、目录遍历或访问权限。

| 情形 | 可保留内容 | 必须保留的限制 |
| --- | --- | --- |
| 已有受控基线 | 基线来源、快照引用、tracked/dirty/untracked/non_git/unknown、已知先存变更 | 只接收宿主已经授权的快照或测试夹具。开始前的差异归 pre_existing，作者无证据时未知 |
| WriteFileTool | 经校验目标别名、写入开始、返回、内容长度桶、可用后像指纹 | 盲写前像未知。无可靠存在性证据记 write，不猜 create/modify。失败可有部分写入 |
| ReplaceInFileTool | 已读文本的可用前像、替换后的逻辑后像、替换次数、可得行数增减 | 未命中或多命中若同为 not_unique_match，保持原粒度。换行转换、编码和并发写入使逻辑文本不等价于最终磁盘字节 |
| RunCommandTool | 调用尝试、进程结果、可能影响文件和有限证据引用 | 命令名、退出码或时间相近不能归因文件。受控隔离夹具若能证明唯一写者且起止快照完整，可标 command_isolated，普通运行默认 unknown |
| 并发、外部与未跟踪 | 受控独立观察证明确有其他写者时标 external，交错标 mixed，缺证标 unknown | Git 整体差异不分配给 Agent。非 Git、无快照及未跟踪均允许只有操作事实 |

`attribution` 限定于具体操作或快照区间，`direct_tool` 只说明该工具完成一次写入。默认不存路径明文。对已授权、已校验、非敏感的工作区相对路径使用 Run 内随机密钥 HMAC-SHA256 生成目标别名，必要时仅附允许列表中的扩展名类别。跨范围、链接、秘密文件或身份不明省略。前后指纹仅对已有且小于等于 32 Ki 字符的非敏感内存文本按明确文本编码、同一短期密钥计算，附算法、表示类型及比较域。密钥不落盘，不承诺跨进程可比。超限不计算，受控差异只留计数、相等性及完整度，无源码片段或可还原补丁。

### 5.2 验证观察

[RunCommandTool.run](../../../newcode/tools/command_tool.py#L112) 有参数拒绝、worktree 前置拒绝、subprocess.run、超时、非零和正常返回分支。前置拒绝记进程未启动，进入 subprocess 调用仅记 launch_attempt，拿到 CompletedProcess 再记进程返回与真实退出码。超时记 timeout 与可证启动状态，无法判断子进程是否完成时保持未知。非零分支从已有 error.details 对应局部量提取，避免只处理成功 data。

1. 只识别固定单命令形状，如 `pytest -q`、`python -m pytest`、`python -m unittest discover`。按严格允许的选项类别归一，拒绝复合 shell、管道、重定向、动态展开及歧义。记录 family、受控命令模板、parser_version、可用目标快照引用，不留真实参数、路径和环境。
2. 仅在本地查看已有 stdout/stderr 的有界末段，提议各最多 4 Ki 字符。完整可辨的终结摘要和退出码须相容。保留 collected、passed、failed、errors、skipped、xfail 等可证数值，未报告字段可空。截断、解码异常、超时、收集错误、空套件、矛盾或多重摘要各自标原因。不得从截断文本补出正面结论。
3. `reported_pass` 要求识别到至少一项通过、正常退出且无冲突失败。明确失败记 reported_fail，全跳过记 skipped_only，无执行记 not_run，无法辨认记 unknown。退出 0 本身仅表示命令返回 0。输出属于 external_output，可伪造，不能证明测试真实可靠或覆盖目标。记录验证与修改之间的先后关系，缺少快照不得声称验证当前文件。
4. 受控夹具的独立断言标 verifier 和版本。普通模型答复、外部工具、MCP 文本即使写着「全部通过」也不能冒充该来源。T2 再评估证据是否足够。

## 6. 范围、隐私和权限 · AC01、AC05、AC12

**本机控制**。提议用工作区外、当前用户私有的 `~/.newcode/self-improvement/policy.json`。仅读固定本机位置，拒绝项目内覆盖、环境注入的替代数据库路径、越权主体、未知版本、宽松权限和链接重定向。未启用不创建任何文件。先由本机用户显式登记工作区和随机实例，按绑定单独启用 `trace_enabled`。解析或验证失败等同关闭。控制面可单独许可本机读取历史、缩短保留或禁用某来源。学习模式和已有记忆开关不影响该独立许可。

绑定核对本机用户、规范实际根、目录文件身份、登记项目、工作树及环境。Git 工作树区分各自根和管理目录，common-dir、仓库名、分支、远端及 [workspace_fingerprint](../../../newcode/persistence.py#L1019) 单独均不足。非 Git 需显式绑定。复用同一路径、身份不可判定、搬迁、重新克隆或重新绑定时停用旧映射，不自动迁移。复用 [Teams 路径校验思路](../../../newcode/teams/paths.py#L134)，不创建 Team 资源。逐层校验所有权、私有权限、链接/重解析点与工作区包含关系，打开前后复核实际身份。Windows 需能验证 ACL，POSIX 需验证属主与私有模式。无法可靠核实时禁用。本机配置仅接受固定策略版本、全局开关、实例登记清单、允许的采集域与读取域、上限及可选价表。T1 先用手工登记的本机文件，不由对话或项目写入。未登记前保持禁用。仅在可信本机目录建立库，禁止项目配置放宽。

| 来源 | 默认信任与记录上限 |
| --- | --- |
| CLI | 本机已绑定交互输入可以表示用户意图。只保存受控类型、长度桶、目标版本和宿主显式提供的约束类别/序号。自由文本无法安全结构化时标 omitted |
| Web | 须由宿主证明主体和工作区，并明确开启该来源。保留独立来源域与代次，不凭 request_id、cookie 文本或浏览器消息自认本人 |
| Webhook | 默认跳过。单独授权最多留随机投递关联、运行和回执状态，关闭其下游详细采集。无输入、路径、参数、用量明细或学习资格。后续混合历史也不重新标为本人 |
| SubAgent、隔离 Skill、Teams | 继承最窄许可并注明派生来源，工作树边界禁止自动穿透。来源丢失或混合时降为 restricted，禁止将子输出当用户指令 |
| MCP、Hook、External Tool Output、模型 | 不可信数据。仅许可受控类型、结果分类与数量。丢弃指令、权限声明、动态名称、地址、自由错误文本和伪造角色 |

**白名单先于入队**。只接受固定事件枚举、内部别名、UTC、耗时、非负计数、合法退出码、允许的错误码、布尔状态、匿名目标、参数形状和版本号。工具参数只取已知键的存在性、类型、数量桶与受控选项。错误特征如 timeout、permission_denied、command_failed、not_unique_match、other，未知消息不取前缀。敏感类别只留粗粒度事件，其路径和指纹也删去。超长、未知键、嵌套自由字典、非法 Unicode 和不可编码对象均舍弃并标注。禁止序列化整个对象再用正则清洗。

**所有出口均禁止**真实 API Key、访问 Token、密码、Authorization Header、Webhook Secret、私钥、会话凭据、完整敏感文件、原始需求、系统提示、Skill 内容、隐藏推理、工具原参、stdout/stderr、MCP 正文、完整源码、原始 diff、异常栈及自由日志。禁止写入队列、数据库、临时文件、日志、诊断、查询或错误回复。无直接模板拼接、模型输入、工具调用、授权回放与跨项目检索通道。将来消费必须重新验证来源、范围、完整性、删除状态和用途。当前用户已被攻陷或任意同用户命令能读私有文件，超出此层防护能力，不能声称具备系统级隔离。

## 7. SQLite 草案与一致性 · AC10–AC13

### T1.2 实施契约（基线 05e0c2e）

**登记与来源**　`policy.py` 只读上节的固定文件，最多 64 KiB。宿主手工准备当前用户私有的 `.newcode`、`self-improvement` 及策略文件。复用 Teams 的平台 ACL 和路径校验，不创建团队资源。每个登记项的 key 取本机 `workspace_key(Path(...))`，结合主体、平台、规范根、目录文件身份、可得创建时间及 Git 管理目录身份。非 Git 根也要登记。Git 指针只接受有界、可验证的本机路径。目录身份变化后重新登记新实例，不复用旧库。示意值须实际替换，禁止从会话或仓库取得登记值。

```json
{
  "version": 1,
  "trace_enabled": false,
  "bindings": [{
    "key": "<本机登记摘要>",
    "instance": "<新生成的 UUID4 小写无连字符 hex>",
    "epoch": 1,
    "origins": ["cli"],
    "days": 14,
    "budget": 104857600
  }]
}
```

实例和摘要不允许重复。全局开关必须为 true，采集域仅接受 cli 或空列表。无许可时不创建目录。写线程开库前后及写批前复核策略和文件身份，拒绝重解析点、硬链接、未知 ACL、工作区内存储及意外 WAL/SHM。数据库目录只由写线程在获准范围内建立。此机制不抵御已控制同一用户的本机程序。

**实际 v1**　`store.py` 采用下列五张表。后文 7.1 原草案仅供后续阶段重审。尚无正式旧版本，仅对同目录独占创建的私有临时文件执行空库到 v1 的事务初始化。初始化完成并关闭连接后，在 Windows 使用不覆盖已有目标的 rename，在 POSIX 使用独占创建目标名的 link 并移除临时名。竞争失败者重新核验胜者文件。校验元数据、user_version、DDL、外键和 quick_check。故障回滚。已有空文件、未知版本、绑定不符或损坏均停写，不自行删除或覆盖。

| 表 | 实际职责 |
| --- | --- |
| meta | 唯一版本、随机实例、代次、绑定摘要、策略截止 cutoff_ns、上一次事务的时钟样本 observed_ns 和删除记录最大开流时间 purged_ns |
| scopes | 本机来源域，与 traces 外键关联。当前持久化只接受 cli |
| traces | 每流一份冻结会话、Task、Run、Turn、约束和开流时间。按范围和轮次唯一。按会话、任务、时间、到期索引。投影含收到数、封口高水位、采集丢失 lost、缺号 missing、终态、采集和完整性 |
| events | 域内事件 ID 和流内序号双唯一。保留 UTC 纳秒、单调纳秒、版本、固定类别和白名单 JSON。按范围、流、类型、序号检索。原工具下标在 payload 中 |
| links | 同域必需子流引用。缺失、冲突、嵌套或循环均不能提升父流。此阶段只支持直接叶子依赖，未接入实际子 Agent |

**工作区入口**　ToolContext 另存解析前的绝对路径，CLI 只用原始路径核验登记，再比对原有工具根。该字段不参与工具身份、权限判定和 Trace 信封。

meta 增加两个定长整数，五表不变。未发布的旧试验库缺少这两个字段时按 DDL 不符停写，不能由缺失的删除历史推断安全状态，不自动重建。本轮保留表结构，按以下规则维护时间和归属。

**时钟与保留**　每个事务只取一次系统时间 now。策略截止为 `max(已生效的 cutoff_ns, now - 当前保留时长)`。已有流按原 expires_ns 和策略截止两项判定，到达任一边界即失效。依赖查询使用同一时刻与截止值。不得把旧时钟峰值与新策略相减。

observed_ns 保存上一事务实际样本。若 now 更小，本事务暂停物理删除。对于已按上一样本到期、当前回拨后可能再度有效且未被策略截止覆盖的积压行，将 expires_ns 置 0，表示其原期限已失效。此前已生效的策略截止不后退。新提交的流只受当前时间和已生效的截止约束。时钟不再后退后恢复每次至多 32 条的物理清理。物理删除和 purged_ns 推进同事务提交。没有原行且开流时间不晚于 purged_ns 的投递无法证明不是旧流，保守拒收。这可能拒绝极迟首次投递，但不会淘汰仍有效的既有前缀。无需逐流删除历史。

**批内归属**　按同域流键固定跨流处理次序，保留每流内的投递顺序。已有流仅按库内开流时间和期限判定是否过期，逐条比对冻结身份、事件 ID 与序号。新流逐项排除过期和期限溢出，仅在剩余候选身份一致时建立原行。无法确定唯一身份的候选按冲突拒收。

Turn 唯一键冲突不覆盖原行。各保存点只产生本流写入结果与冲突项，真正写入失败回滚本流。全部保存点结束后统一查询冲突项对应的流、同域 Turn 和事件 ID 的最终归属，去重标损，再计算依赖完整性。冲突项只保留到该批结束。批次提交后发布新增 committed、命中 duplicates、冲突 conflicts、过期 expired、失败 failed。dropped 汇总已知拒收和失败，不与分类重复相加。仅新增推进 last_commit_ns。提交确认丢失、线程中断或关闭超时以 loss_unknown 表示，不能推断业务失败。

**生产与提交**　`contract.py` 的冻结 Envelope 随每条事件携带身份，写线程不读取 Session、Turn 或工具。生产和入库共用 `privacy.validate`。Provider 既有解析错误占位提议按 `parse_json`、`parse_dsml` 分类，普通未知工具为 other，不留参数。类别描述占位形态，不证明来源可信。固定字段和 UUID 有上限，payload 单独限 1 KiB。纯内存接收探针不承担生产 I/O。seal 仅在内存校验后投递。快照 pending 表示提交尚未经该快照证实，incomplete 表示已知投递不全。快照不可变。提交后按独立连接可见的行和投影判定，绝不以入队成功代替提交。

**调度与保留**　`writer.py` 生产入口共享进程写线程，最多 64 个发送端。总计 1,024 个在途令牌，普通事件最多占前 960 个。按发送端 FIFO 聚合至 64 条或 100 ms，切换绑定先释放旧连接。后台使用 DELETE journal、FULL 同步、25 ms busy timeout 和约 200 ms 竞争退避预算。每流 savepoint，整批提交失败回滚。收到相同记录幂等，矛盾标记 damaged。封口前 open，封口缺号 partial，可证迟到补齐后重算。丢失数与投递缺号独立。只依据已知事实修复投影。

每次开库、写批和空闲维护按最多 32 条到期流清理。主库页数按预算三分之一保守限制，给日志和维护留量，空间不足停写。实际可用主库容量低于物理预算。停用时不运行清理。D22 再实现读时过滤。固定诊断和队列峰值保存在进程内，退出后无法重建未提交的丢失总数。CLI 在其他轮次生产者清理后关闭发送端，排空和 join 共享 270 ms 主动等待预算，为 300 ms 上限留出唤醒余量。超时报告未知，守护线程可继续收尾，进程结束可能丢尾。Web 和其他未接入来源不装配。

### 7.1 原逻辑草案与后续索引

库位置建议为 `~/.newcode/self-improvement/workspaces/<workspace_instance>/trace.sqlite3`，随机路径片段只取已核验的本机登记值。每绑定独立文件，来源域再以 `scope_id` 过滤。数据库、rollback journal、可能的 WAL/SHM 和临时文件同等保护。无 ORM、服务端或双写 JSONL。下表是逻辑 schema 草案，无需在设计阶段运行 SQL。

通用约定为 ID、枚举和受限 JSON 使用 TEXT，计数、布尔、UTC 微秒、单调偏移用 INTEGER，费用用十进制 TEXT。`?` 表示允许 NULL。除库级元数据外每表都含 `scope_id`，下列主键、唯一键、外键和索引默认以它开头。启用外键、强制域内复合引用、枚举 CHECK、非负计数和合法大小。引用未知时不得伪造实体。投影均由后台写线程维护。

| 表 | 主键与主要字段 | 约束或访问路径 |
| --- | --- | --- |
| `meta` | 单行 id，schema_version、workspace_instance、binding_epoch、created_us、last_cleanup_us | 与 PRAGMA user_version 一致。身份与版本不符拒绝读取业务数据 |
| `scopes` | scope_id，origin_domain、policy_version、epoch | 本库允许域。绑定校验先于查询 |
| `sessions` | session_ref + generation，temporary、opened_us | 会话代次不可覆盖 |
| `tasks` | task_id，created_us、current_rev、boundary_state、coverage | 目标变更通过事件保留历史。索引 created_us |
| `runs` | run_id，task_id、parent_run_id?、role、started_us、ended_us? | 外键 tasks，同域父引用。索引 task_id + started_us |
| `turns` | turn_id，run_id、session_ref、generation、goal_rev、boundary_reason、confidence、input_kind | 外键 runs、sessions。索引 run_id + turn_id 及 session_ref + generation |
| `traces` | trace_id，kind、turn_id?、run_id?、producer_id、clock_id、opened_us、sealed_us?、outcome?、terminal_seq?、expected_seq?、received_count、dropped?、integrity、coverage、expires_us | 前台 turn_id 非空且唯一，维护/后台/投递流注明类型。索引 opened_us + trace_id、integrity + opened_us、expires_us |
| `events` | event_id，trace_id、producer_id、seq、kind、iteration?、span_id?、parent_span_id?、origin、observed_utc_us、elapsed_ns、event_version、policy_version、availability、truncated、safe_payload | 外键 traces。唯一 trace_id + producer_id + seq。索引 trace_id + span_id + seq。仅限受控小字段，含上下文与结果事实 |
| `links` | link_id，owner_trace_id、relation、local_ref、target_kind、target_ref?、coverage | 目标为已核验同域引用或不可解引用的边界占位。索引 owner_trace_id、target_ref + relation |
| `model_requests` | request_span_id，trace_id、iteration?、purpose、actor、provider、model_requested、model_returned?、start_ns、first_chunk_ns?、first_output_ns?、end_ns?、status、usage_status、第 4 节可空用量及价格字段 | 外键 traces。索引 trace_id + start_ns。按请求唯一投影，不对快照求和 |
| `tool_calls` | call_span_id，trace_id、request_span_id?、batch_id、original_index、tool_kind、queued_ns?、entered_ns?、end_ns?、gate、entered、effect、result_origin、result_code?、exit_code? | 唯一 trace_id + batch_id + original_index。索引 trace_id + entered_ns。Tool Result 的规范处置保存在此，逐阶段事实在 events |
| `decisions` | decision_id，call_span_id、ordinal、layer、decision、wait_ns?、reason_code? | 唯一 call_span_id + ordinal，外键 tool_calls |
| `evidence` | evidence_id，trace_id、call_span_id?、kind、source、baseline_ref?、target_ref?、snapshot_ref?、attribution、availability、parser_version?、safe_metrics | 文件及验证按 kind 校验独立字段集。索引 trace_id + kind、call_span_id |
| `health` | producer_id + bucket_us + code，dropped_known、loss_unknown、queue_peak、last_seen_us | 仅短期聚合，限制桶数。数据库失效时以内存诊断为准 |

**事务协议**。schema 初版 v1。唯一写线程拥有自身连接，连接不跨线程共享。一个写批可包含多个流，先按流检查依赖。首事件携最小父身份，事务内按范围、会话、任务、尝试、轮、流的顺序插入或核对。随后追加不可变事件、更新按键投影、核验封口并提交。以流为单位的 savepoint 隔离非法记录，I/O 失败回滚整批。父缺失先在有界批内暂存，重排还不能解决则报告缺口并留可证的部分事件，禁止编造开始。缺失开头可用标明 missing_open 的最小流壳，无法建立合法父关系时仅记 health。查询看不到半个事务。

幂等键为 event_id 和生产者序号双约束。同键同内容重送无操作，不累加计数或费用。任一键冲突且内容不一致则标 damaged，隔离所涉流并保留原记录。可变投影按阶段与序号合并，迟到开始不能覆盖已知结束。终态与投影在同一事务内核验。禁止依靠 `INSERT OR REPLACE` 抹去前态。

**完整性判据**。初始 open，首事件 seq=1，封口 seq=N。只有唯一首尾、唯一合法执行终态或对应流类型的终止事实、去重后序号恰为 1..N、丢失为 0、必需关联及成对跨度齐备、无冲突并且事务已提交，才可为 complete。显式未执行可合法闭合提议。缺少 Usage 等可选事实以 availability 表示。未知工具执行、未决重要子结果、无法覆盖的外部效果等另列 coverage，汇总不得把完整的局部流提升为完整任务。缺号、已知丢失、未知版本、封口缺失或孤儿显示 partial/open/unknown。封口后新矛盾使完整性降级，合法异步晚到以子流和独立关联补充。禁止改写原执行结局。

### 7.2 后台、锁和生命周期

- 启用后按需启动一个写线程，每进程一个有界通道，在多工作区时只向已核验的绑定分流。每批同一库。业务线程只生成小字段并尝试非阻塞提交。建议 1,024 条共享上限，其中 64 条预留首尾、提议、决策、实际进入与返回、副作用、请求结算、取消和缺口。编码每条 ≤ 4 KiB，另报对象开销。预留不能通过无界旁路实现。容量令牌覆盖排队、正在组批和重试中的事件，提交或确定丢弃才释放。普通事件也计缺失。
- 以 64 条或 100 ms 先到者写批。每进程独立连接，v1 优先本地 rollback journal、短 `BEGIN IMMEDIATE` 写事务、正常持久性保护、短只读快照。建议 busy_timeout 25 ms，只在后台对 BUSY/LOCKED 有界退避，含重试总预算每批 200 ms，重试同批 ID。共享迁移也受锁约束，多进程无共享内存依赖。WAL 可改善读写重叠，仍只有一个写者且引入同机共享、额外文件和 checkpoint 管理，待实测确有需要再启用。[SQLite WAL](https://www.sqlite.org/wal.html)
- 版本较旧时仅写入器在核验绑定、容量并取得独占迁移锁后逐版执行已知的事务迁移。锁内重读版本，验证结构、外键与元数据后同时更新两个版本号。中断回滚，未来版本、未知旧版、校验失败或损坏均暂停，不删库、不覆盖、不自动新建同名库。查看器拒绝迁移。
- 关闭先让既有生产者按原生命周期收尾，停止接收，再限时排空，最后由线程释放连接。提议额外等待总计 300 ms，超时不阻塞宿主退出。未提交事务交 SQLite 恢复。启动时由写入器核验版本与必要一致性，未封口一律视为未证实。其他进程可能仍活跃，不能仅按启动时间强判崩溃或补 final。保留可观测前缀，随后可接受原生产者合法封口。无法确认所有者的记录保持未决直至过期。
- 建议自流开始起 14 天过期。读时强制过滤已过期行及依赖，后台在启用启动、周期检查和容量接近上限时按小批清理。先清过期流及所属事件和投影，修剪失效的链接并将缺口传至汇总，最后删孤立的会话、Task、Run 和健康桶。不得留下可见悬挂引用。已过期的晚到投递拒绝重建，原始创建时间不由重投刷新。应用关闭或采集停用期间不启动清理服务，物理回收等下一次获准维护，删除行不承诺介质擦除。
- 每工作区预算暂定 100 MiB。统计库、附属文件和临时空间，留事务与清理余量，用页数限制主库增长，写前核验空闲空间和估计增量。物理文件未缩小时区分可复用页与外部占用。优先清过期记录，空间仍不足暂停，禁止静默淘汰未到期的关键事实。并发进程与临时日志可能有瞬时峰值，须测量峰值并提前停写，不能承诺文件系统硬配额。

### 7.3 故障表

| 故障 | 业务行为 | 可观测结果 |
| --- | --- | --- |
| 入队满、提取异常、超限 | 不等待，不重试业务，不向 UI 通道塞事件 | 原流计缺口，按类别增加有界内存计数，能投递时带高水位。连封口也丢失则保持未决 |
| 锁超预算、线程退出 | 主链继续，停止堆积，下一批前检查线程健康 | 固定 busy 或 worker_failed，标明已知丢失下界和未知尾部，下一次受控初始化再恢复 |
| 无 sqlite3、无安全目录、磁盘满、损坏、版本异常 | 单独禁用相应写入器，不影响启动、权限、取消、已有清理和退出 | unavailable、unsafe_scope、full、corrupt、unsupported_version。禁止记录原始错误消息和真实路径 |
| 取消、超时、流异常 | 保留原异常语义和已经返回的工具事实，不等待额外网络读取 | cancel_requested 与实际生效单列，缺尾、未返回及迟到动作各自可见 |
| 写入器失联且库不可写 | 不写替代文件，不回放请求、工具或归档 | 当前进程提供独立健康快照和限频本地固定提示，不发往聊天、Webhook 或模型。已落盘诊断可查询，进程死亡可能无法还原丢失总量 |

所有事件禁止静默丢弃。内存计数器须独立于写队列，限制活跃流和诊断类别数量，超过上限聚合为 loss_unknown。不得将缺记录展示为「没有执行」或「总数为零」。查看器无法读取其他进程的内存健康状态，须显示最近成功提交时间及观测局限。

## 8. 用户查询与兼容 · AC01、AC13

[内建命令](../../../newcode/commands/builtins.py#L24) 在构造期注册，[注册表](../../../newcode/commands/registry.py#L18) 有封闭规则。[分派](../../../newcode/commands/dispatcher.py#L26) 及 [Skill 叠加](../../../newcode/skills/commands.py#L28) 让新增静态命令可能遮蔽同名 Skill。CLI 与 Web 复用会话循环，Webhook 限制斜杠命令。因此建议 T1 提供独立本机只读模块，避免改变聊天分派或远端曝光面。

| 候选 | T1 建议 | 可见信息 |
| --- | --- | --- |
| `/trace` | `python -m newcode.trace status` | 当前绑定与许可、版本、保留规则、最近写入、已知缺口，未初始化时只报无库 |
| `/trace list` | `python -m newcode.trace list` | 当前主体获准范围最近 20 条前台流，按时间和 ID 固定排序，返回可复制的完整内部 ID、来源、终态、覆盖与完整度 |
| `/trace show` | `python -m newcode.trace show <trace_id>` | 精确定位一轮，显示任务与尝试、关联轮、按序事件、实际工具数、决策、时间、用量缺报、验证及脱敏文件摘要 |
| `/trace stats` | 延后 | 样本排除规则和统计分母由 T2 确认。T1 只提供单条和关联范围内的事实小计 |

查询从当前实际工作区与本机许可派生 scope，先验证绑定与读取权。只允许固定选择语句和绑定参数，不接收库路径、任意 SQL 或前缀跨域搜索。SQLite URI `mode=ro` 配合 `query_only`，不使用会忽略活跃写者的 immutable 假设。query_only 不能单独保证只读。[SQLite PRAGMA](https://www.sqlite.org/pragma.html#pragma_query_only) 分页限制条数和字节，转义控制字符。未找到、越界统一无可见记录。无库、需恢复、旧版、锁定及损坏用固定状态，不触发写入或自动修复。关闭采集不隐式开放历史，须保留单独读取许可。

## 9. 实施切分和剩余风险

| 里程碑 | 先做什么 | 阶段出口 |
| --- | --- | --- |
| T1.1 | 身份、字段与隐私、空观察器、主循环/权限/worker 事件和内存夹具 | 用调用计数和事件前缀验证状态机，不开启真实持久化 |
| T1.2 | 私有范围、队列、SQLite、完整度、故障隔离和关闭 | 注入丢失、锁与崩溃仍不影响 Agent。尚未满足全部入口要求，保持默认关闭 |
| T1.3 | 用量、时钟、文件及验证证据，补齐 Web、Webhook、子执行与后台关联 | 可追溯真实链路，明确未覆盖部分，汇总无重复 |
| T1.4 | 只读查看、兼容回归、安全、容量、延迟与端到端验收 | 所有必验项有证据再交付，不预判学习效果 |

最大风险集中在生成器提前关闭、多层权限与并行索引映射、后台来源串线、Windows 路径保护、锁与队列同时故障及外部输出误导。先固定观察契约，在内存测试中重现失败，再接入持久化和多入口。任何未接入路径都要标记覆盖范围。各阶段复用原行为，不把新架构变成重写 AgentLoop 的前置条件。
