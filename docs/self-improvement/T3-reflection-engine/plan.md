# T3 · Reflection Engine 技术方案

**T3 实施记录。** [需求](spec.md) · [任务](task.md) · [验收](checklist.md) · [总体架构](../architecture/architecture.md) · [安全边界](../architecture/security-boundaries.md) · [T2 实际接口](../T2-evaluation-engine/plan.md)

## 0. 实际使用与限制

后文保留原设计。以本节和验收记录区分已实现、保守收缩和未实测内容。生产实现位于 `newcode/reflection/`。原有 AgentLoop、CLI/Web、评测和采集代码未改。没有模型、数据库写入器或常驻服务。

### 本机入口

在当前工作区执行 `python -m newcode.reflection status` 查看策略上限。`python -m newcode.reflection diagnose <trace_id> --origin cli` 或 `--origin web` 仅对当前用户已获读权限的证据有效。无须 API Key。默认两域 off，不会隐式创建配置或数据库。普通对话未携带宿主签发包，已获准的只读诊断显示 `diagnostic/no_contract`、`unknown` 和 `host_proof_required`。即使知道 trace_id，也不能从命令行申请业务候选。

可选用户策略位于 `~/.newcode/self-improvement/reflection-policy.json`，要求私有路径、权限与 T1 一致。下面只展示字段，实例、代次和域须匹配 T1 的本机登记。启用或收紧由本人决定。generation 为独立正整数，撤权、重新授权必须递增。切换策略应关闭旧宿主，未配置时不启用。

```json
{"version":1,"enabled":true,"bindings":[
  {"instance":"<T1 实例的 32 位十六进制 ID>","epoch":1,"origin":"cli","generation":1,"mode":"manual"}
]}
```

### 受信宿主接入

第一轮整改复核了产品调用点。普通 CLI 对话、Web 请求及任务结束回调均未装配 ReflectionHost。Web 域只有上述本机诊断途径，网页没有候选入口。用户启用策略只是给出上限，不能使普通任务自动产生候选。正式链路仍需可信代码确认本人许可和所有输入谱系、在执行前冻结目标，执行中记录真实状态、策略与独立验收，分开保存签发清单和投递结果，在 T1 提交后重算 T2 并负责撤权。任一环节欠缺时保持关闭或仅诊断。测试侧预览不具备交接资格。

`newcode.reflection.service.ReflectionHost.open(workspace, origin)` 返回当前域宿主或 None。进程限一个活跃实例，域切换须关闭旧实例。装配和策略重读不在业务线程执行。后台不扫描对话。示意中的对象由实际业务宿主提供，严禁从展示结果、用户输入或外部字典构造。

```python
from newcode.reflection.service import ReflectionHost

# 以下回调由可信宿主对接。授权及材料均由宿主提供，不从聊天补签。
def opening(host, identity, frozen_goal, provenance):
    if host is not None:
        return host.begin(identity, frozen_goal, provenance)


def sealed(host, grant, snapshot, commitments, observations, report, user_requested):
    if host is None or grant is None:
        return None, None
    job, state = host.on_task_finished(grant, snapshot, commitments, observations, report)
    if job is not None and state.outcome == "queued":
        return job, None
    if job is not None and state.reason == "manual" and user_requested:
        return None, host.reflect_once(job)
    return None, None


host = ReflectionHost.open(workspace, origin)  # 进程装配一次，关闭模式复用 None
try:
    # 示意已有的业务调度器。无论反思能否运行，业务照常执行一次。
    run_existing_host(host, opening, sealed)
finally:
    if host is not None:
        host.close()
```

这里的 `run_existing_host` 是调用方的调度循环占位符。开轮回调仅用于已获准的直接任务。把返回的 grant 保存在对应任务上下文，由独立封口线程调用 sealed，不能在 AgentLoop 内执行。Auto 返回的 job 由调用方在后续安全点用 `host.take(job)` 非阻塞检查结果可用性，未完成返回 None，实际领取需要重新读证据，须在业务线程之外执行。本人撤销时立刻 `grant.revoke()`。切换策略、主体或域需撤销旧许可并关闭旧宿主，再按新策略装配。禁止每任务重建宿主来绕过冷却或预算。重复打开不会返回可供另一调用者复用的授权。

- 受信调用者负责从当前操作者、实际输入祖先和子流确认 `Provenance`。principal 绑定 T1 workspace key，origins 按来源列全，必须同一直接业务域，purpose 为 direct_business，depth 为 0。它是进程内信任约定，不抗恶意同进程伪造。许可有效期最长一小时。宿主应把来源删除、权限更新与会话切换同步到撤权。未接入此能力的宿主不得申请许可。
- 每段在投递前保存 `Commitment(goal, manifest, digest(sorted_actions), strategies)`。动作按 T2 canonical 排序，manifest 包含目标摘要和显式编号 ReceiptSeal 清单。策略使用工具和独立检查器直接证明的有限事实。`prepare` 只保留完整 T2 规范报告摘要和冻结观测，不保留原报告字典。`on_task_finished` 串联 prepare 和 try_submit，前者可做规范编码，后者只作非阻塞投递。任务前台禁止执行封存或反思。无权、过载或未成功提交时不补跑。
- 首版要求单一可解释的操作链，归因动作限定在末根 Trace 内。可复核前缀，不能从跨轮改写拼接解法。多检查面有明确 verify 和实写但缺策略证明时进入分析后放弃。没有此类标记的普通成功直接跳过。早期凭据、共享流、权限或状态含混会压低覆盖率。架构提示限宿主证据缺失等固定代码。
- `Result` 单列耗时和零模型量。非候选返回最小 Decision。完整报告将引用集中在 evidence，claim 通过本地键关联，支持与反证可重叠。counter 的 prior_failure 表示旧做法失败，failed_delivery 反对已经成功的说法。仅有引用一致性复核 `consistent`，没有 T4 发布、存储、删除登记或跨进程去重。候选是进程内审阅对象，不提供外部报告导入。
- 开销统计、限流和冷却为当前宿主生命周期内的约束。未取结果和排队输入共用 8 MiB 规范字节上限，非整个 Python 进程内存限制。关停时后台 join 最多请求 60 ms，为总计 100 ms 留出调度余量。操作系统调用不能强杀。

### 最终定向整改 · 策略引用

1. 先核对归属，再核对证明。按段末根 Trace、目标和前后动作序号排除无关策略。没有触及该目标任何实际动作的声明不改变作业键、报告、候选或引用序号。保留原始材料的容量计费。涉及当前动作却错态、错序或缺少另一端的正向声明留待规则复核，不能简单过滤掉反证。
2. N1 和 N2 只证明定位失败，不能同时证明成功唯一替换或已完成多面验证。若同链上有这类声明，返回 `abstained/counterevidence`。单次失败缺少后续动作也不查找不存在的事件。普通无标记失败仍可提出停止或确认建议。
3. R1 仅接收与最后失败和真实唯一替换相符的 `unique_context`。只有已触发并绑定同一调整的 `explicit_correction` 可并列。S1 仅接收与先写后验、同态命令和完整独立验收一致的 `independent_surfaces`。同一动作对上的竞争、缺项或状态冲突不能靠投递顺序消解。
4. 规则返回的 Finding 显式携带核验过的策略，报告不再遍历全部输入标记。独立评分器从根轮事件重建工具、迭代、返回、写入、验证命令和目标状态，重新判定策略类别及引用。变异测试覆盖错误策略被生成器和生产重建同时采信的情形。以上处理不改变宿主授权、T1 隐私或 T2 结论。

### 第一轮整改后的证据语义

- `StrategyFact.checks` 排序，`Commitment.strategies` 按结构去重、排序。不同内容的必需策略不能选一条冒充唯一证明。纠正意图在计算材料摘要前限于本段末根轮相邻的反馈调整，核对前后序号、位置、检查集合、目标、状态和操作变化。无关意图不参与作业及报告身份。进入触发前再核对 T1 任务与根轮、T2 封存绑定、同组实际调用、许可、先后迭代和 adjusted。有效的本人纠正也列入策略引用。策略集合的规范化不重排真实事件、轮、祖先或快照时序。
- 来源层仍逐快照检查封存清单、硬性条件和冲突。只有同一失败阶段内、失败动作之后且与动作不同位置、同一失败状态的早期独立交付失败能作为 N1/R1 前缀。复验与终验均需严格晚于纠正，按 T2 最早合格引用核对，后续同对象反证仍否决。S1 两个独立交付检查都要严格晚于命令。敏感文件摘要缺失时不补推替换次数。
- Claim 增加宿主位置。R1 的问题和直接原因限于首次失败，另列实际唯一替换、最早复验与最终交付。首次复验也可恰是终验，两个角色指向同一签发号时只列一次证据。推断只使用本段相关链，其他项及历史安全凭据保留在候选审计范围。旧失败支持局部错误，同时反驳旧做法已经成功，不能当作新做法无效的证据。未知不提供支持。报告由源码摘要区分新旧语义。
- 放弃码包括 `insufficient_evidence`（缺动作或直接写入摘要）、`state_mismatch`（状态或检查不符）、`untrusted_source`（动作来源不可信）、`insufficient_chain`（时序或因果链缺口）、`counterevidence`（存在相反结果或竞争证明）。来源资格、清单缺件和硬违规在此前拒绝或诊断。任何码都不附用户正文。
- 显式 Off 仍检查用户策略权限、路径、结构和唯一性。当前域无可启用绑定时跳过 T1 策略解析。启用、取证、撤销与领取不复用过期授权。作业键和计费字节复用同一次规范编码。

## 1. 源码复核与设计取舍

基准 `79f430bf90fda9ff07f0f244186564adc9cb1c6e`。下表前两列是当前实现，最后一列是 T3 约束。示例与下文新增类型都是提案。

| 位置 | 已有事实 | 对 T3 的影响 |
| --- | --- | --- |
| `newcode/trace/reader.py:187–312`、`tests/test_trace_reader.py` | `read_task` 按 cli/web 授权、实例、代次和有效窗口取根链及关联流。展示命令有截断，读权限可独立于采集开关 | 取完整快照，核对文件身份，不能从列表或展示结果拼接。读权限单独核验 |
| `newcode/agent/loop.py`、`newcode/permissions/manager.py`、`tests/test_trace_permissions.py`、`test_trace_execution.py` | 工具被拒也可正常 final，已产生副作用后也可能取消。提议、进入、执行、返回分别可见 | 不接 final 回调，不用用户许可推导学习授权。分开保存提议与真实动作的引用 |
| `newcode/tools/file_tools.py:127–136`、`newcode/trace/evidence.py`、`tests/test_trace_files.py` | 精确替换要求恰好一处。零处和多处都返回 `not_unique_match`。文件别名按 Run 派生，命令摘要来自外部输出 | 只有受信 `Action.subtype` 可支持 zero/many 细分。别名不能跨 Run 对齐，成功退出不等于验收 |
| `newcode/evaluation/contracts.py`、`evidence.py:13–79,175–272` | `Observations` 可补绑定、自动形成清单、兼容匿名签发。`assemble` 核对前缀、范围及缺口。`read_current` 只传 `assemble(snapshot)` | 必须在兼容装配前获得宿主的原始封存承诺。未提供者保留诊断，不能从现有 CLI 逆推验收包 |
| `newcode/evaluation/rules.py:32–128,148–281,313–410` | `evaluate` 返回字典。`report_id` 绑定输入和版本，未对输出签名。`isolated` 涵盖测量、缺口、部分结局、安全及约束问题 | 重算且逐项比较规范报告。无隔离标记仍须核实来源、历史及凭据，不能只看结局或摘要 |
| `newcode/evaluation/errors.py`、`tests/test_evaluation_errors.py`、`test_evaluation_review.py` | `errors.groups` 在封存片段内按动作绑定分组。`adjusted`、`recovered` 和 `ineffective_repeat` 有不同判据。错误簇可以仍有不确定性 | 复用归组，补查策略、反馈、最早复验和最终状态。不同动作编号无法说明改了哪种策略 |
| `tests/test_evaluation_seals.py`、`test_evaluation_receipts.py`、`test_evaluation_isolation.py` | 覆盖同文多签、缺反证、签发冲突、首验与末验、版本化命令、重读及隔离 | 继承这些不变量，重新设计 T3 专用反例，不把原有样本当学习来源 |

**可行性。** 目前没有面向普通任务的生产目标签发、完整来源证明和独立检查投递通道。T3 应先支持能提供上述事实的本机宿主，提供缺口诊断和受控接入测试。没有宿主时实际合格候选数可以为零。若需要从每次真实 CLI 对话中自动学习，须另行设计目标录入、独立验收和来源追踪。本期不在收尾时伪造三者。

### 技术路线

| 方案 | 能解决的问题 | 局限与选择 |
| --- | --- | --- |
| 确定性规则 | 有明确错误码、反馈、状态和独立验收的有限模式。容易复算与解释 | 首版唯一生产路径。覆盖不足时允许放弃 |
| 单独 LLM | 可提出多种解释 | 无法从缺失语义还原真实意图，易伪造因果，需额外外发。不采用 |
| 规则筛选 + 可选语义分析 + 规则复核 | 将已授权且规则无法区分的有限假设排序 | 保留窄协议和离线假适配器。独立效果对照、外发授权和上限验收通过后才考虑真调用。模型无裁决权 |

## 2. 模块、数据流和信任边界

```mermaid
flowchart TD
    H["本机受信宿主 · 主体和用途许可"] --> Q["手动请求或有界投递"]
    Q --> S["只读取证及 T2 重算"]
    T["T1 read_task"] --> S
    O["冻结目标、签发、动作和验收"] --> S
    S --> G{"来源与资格复核"}
    G -->|禁止| X["最小拒绝码"]
    G -->|证据不足或隔离| D["只读诊断"]
    G -->|合格| P{"触发、去重和预算"}
    P -->|跳过| Z["原因计数"]
    P -->|命中| R["事实链与有限规则"]
    R -.-> M["未来可选无工具假设排序"]
    M -.-> V["引用、反证和安全复核"]
    R --> V
    V --> F["重读快照与撤权检查"]
    F --> A["放弃或本机预览"]
    A -.-> B["仅合格候选的 T4 交接契约"]
```

拟在 `newcode/reflection/` 内组织。`contracts.py` 放冻结值对象、版本、有限代码及规范摘要。`source.py` 唯一接触 T1/T2、受信宿主和授权，产生最小不可变事实视图。`rules.py` 做筛选与分析。`report.py` 负责独立结构检查、模板和交接。`service.py` 管理预算、受控投递和撤权。`__main__.py` 仅提供离线诊断。控制逻辑不放进 AgentLoop、Provider、工具、权限或 MemoryService。没有通用插件框架、任务总线或新 ORM。

### 2.1 入口与新增的最小契约

**谁能打开开关。** 建议由本机用户在受保护的用户级目录提供单独的只读策略 `reflection-policy.json`，只声明版本、总开关以及按 workspace 实例、epoch 和 origin 绑定的模式上限。T3 不创建或写回该文件。沿用 T1 对受控根、链接、属主或权限、大小和重复键的检查，不向 `trace/policy.py` 严格校验的现有策略混入新键。缺失、未知字段、绑定不唯一或文件身份变化按 Off 处理。手动诊断要求至少 Manual 和有效 `read_origins`。策略不能签发业务来源，宿主还须在当前主体下独立授权。仅在非业务线程读取策略。宿主投递只检查已有的可撤销内存许可。策略快照过期或无法核对时停止分析与交付。独立进程间不承诺同步推送撤销，故每次读取和交付前重新校验。

1. 宿主在任务开始时由本机用户的独立许可确定用途，以受信代码记录来源链和 T2 目标。执行中已有授权的宿主记录动作、签发与独立检查。不能从报告倒填这些信息。待最终清单封存且 T1 已提交后，宿主才可通知 T3。T3 不注册工具、不发起独立检查、不等待写入、不从 Trace 定时扫描。
2. `SourceGrant` 是宿主保管的进程内短期句柄，绑定主体、workspace instance/epoch、origin、scope、会话代次、task、assignment、用途、许可代次、来源类别及完整祖先声明、到期点。范围含 Task 所有 Run、修订、关联流。必须能确认直接真实业务、用户允许本用途且非临时会话。用户操作由可信宿主确认，聊天、Hook、外部工具或项目文件均无权签发。不得使用 `origin=cli` 或调用者任填的 `trusted=true` 代替。
3. `SealedInput` 包含 T1 根定位、完整 `Observations` 元组、**独立于投递集合预先固定**的每段目标摘要和编号清单、T2 原始规范报告副本及版本、宿主动作证明、许可句柄。按 `(assignment, Run, revision, 截止根 Trace)` 核对每个封口。宿主在交付时冻结规范值，禁止共享可变字典。仅可信调用栈可提交。无外部反序列化、无文件导入、无凭据重签、无任意回调。摘要用于一致性校验，不提供对恶意同进程代码的认证。
4. 可选 `StrategyFact` 只描述宿主直接观测的有限区别。如 `unique_context` 表示同一受控定位检查确认旧定位多处命中、新定位包含可区分上下文且只有一处。绑定包、目标、criterion、前后动作引用、状态号、观察器版本及检查集合，纳入宿主封存摘要。另允许 `explicit_correction`（本人受控选择了纠正动作）和 `independent_surfaces`（预定的多个不同验证面）。不能从不同参数摘要、工具成功或聊天推测。无额外读文件、无原始字符串、无自定义谓词。缺少这些标签就不允许声称相应策略。现有 T2 无此语义，不改变 T2 输入或判决。
5. 业务宿主只能交付真实业务。测试宿主由独立装配强制 `preview_only`，只核验内部规则映射及不可交接的预览。测量、历史夹具和派生数据在正式入口一律拒绝，即便重新包成普通报告、移除标签或改摘要也不能得到正向业务授权。若宿主无法证明谱系独立，保持关闭。不能声称能识破恶意宿主伪造的全部来源。

### 2.2 核验顺序与拒绝原则

按顺序执行，先命中危险条件就停。读前、出队、可选外发前、返回或交接前分别检查当前有效许可。后置发现更严格条件时撤回待返回内容。

| 顺序 | 处理 | 失败时 |
| --- | --- | --- |
| 1 | 控制状态、请求用途、主体、范围和来源。禁止反思、评测、摘要、旧经验、自动记忆等后台任务输出触发。拒绝历史实验、回放、混合不明来源 | 关闭跳过。越权 `not_visible`，禁用谱系 `ineligible_source`，不展开内容 |
| 2 | `read_task` 读取同一工作区、授权域和有效窗口。核对 instance、epoch、file_id、root_scope、会话与代次、Task、每个 Run/Turn、目标修订、派发者和实际来源 | 跨域、替换、损坏、过期、超限或不支持的版本拒绝。忙或不可用只返回固定状态 |
| 3 | 校验**全部原始包**及派生来路，包含可能被 assemble 排除的包。任何 `manifest.measurement_only` 或报告测量标志立即拒绝。核对受信原始签发清单、目标及授权，不允许用输出反向构造输入 | 身份错配、非受信报告、篡改拒绝。仅有合法 Trace 或旧匿名契约时只可诊断 |
| 4 | `assemble(snapshot, observations)` 后 `evaluate(bundle, ruleset)`。对比输入摘要、报告版本、完整规范内容和固定规则实现。检查缺包、额外包、历史约束、子流、截止及凭据 | 不一致或未知实现拒绝。原始材料本身有凭据缺件或冲突则只诊断，同时保留可核验否决 |
| 5 | `isolated` 必须精确为 false，且满足下列完整性及结局条件。缺字段不可当作 false。只读诊断在这里止步 | 隔离、unknown、硬违规、未完结等只诊断，无归因。无解释的隔离一律停止 |
| 6 | 筛选、归因、反证检查、构造候选。输出前再读 `read_task`，核对原快照、宿主封存摘要、来源句柄与代次。许可锁内完成最终交付资格检查 | 证据失效、暂停、删除、撤权或换代丢弃。主任务不回滚，不缓存旧结果重试 |

只读诊断可凭当前本机 T1 读权限和显式手动诊断请求走 `read_current`，不接受传入报告，也没有学习资格。只能说明可见事实及 `no_contract` 等缺口，未知谱系不进入反思。明确识别的实验材料不在 T3 展示。无权、不可见及恶意标识不泄露是否存在。

**版本与引用。** 首版建议仅允许当前发布的 `report_schema=1`、`engine_version=1.2`、`metrics_version=3`、`errors.version=2`、目标/清单/检查器版本 1、`v1/v2` 和各自受控实现摘要。核对 `ruleset_digest = digest((ENGINE, ruleset, IMPLEMENTATION))`、`report_id = digest((input_digest, 1, ENGINE, ruleset_digest, METRICS))`。不能对旧规则静默升级。核对 `task_id, origin, goal_revision, cutoff, runs, findings, blocks, coverage, receipt_issues, evidence` 等全部输出。比较使用 T2 的规范编码，不接受重复键、非有限数或 bool 冒充整数。

- 事件 `trace:seq:event_id` 必须同时命中 `report.evidence` 的 kind/version 与原流对象。通过 `calls.refs[0]` 定位 Action，按同 trace、iteration、index 解出提议、权限、实际执行、返回及写入。被改写、目标未知、进入不明、共享或不可信主体的动作不能作策略证明。子流只供范围、缺口与反证核对，首版仅从根执行提取做法。
- `check:末轮trace:index` 是规范化后 `packet.receipts` 的位置。核对 `[key,target,snapshot,version,position]` 后回到对应 `ReceiptSeal`、`receipt_id`、`content_digest`、binding 及 `packet.audit`。要求显式 numbered、独立封存清单完全一致、同号同文只算一次，同文不同签发逐份核对。检查 `accepted_checks`、目标修订、检查器、检查集合、状态和截止。引用出现在索引里不能证明验收有效。`support` 和 `counter` 可重叠，按命题解释极性，不重复增加权重。
- 要求最终包完整，所有 Run/修订前缀可核验，根和涉及子流完整，无丢失、未归属、含糊派发、未覆盖约束、`missing`、`receipt_issues` 或审计异常。`required_decided = required_total > 0`。逐段检查 safety 为 pass、constraints 为 pass 或确实不适用。核对历史生效轮、同一修订内中间快照的硬反证及未知项，不能靠 retry、amend 或最终通过洗掉。历史仅有交付失败可保留为反证，不拼接为跨段恢复。

## 3. 触发与根因分析

### 3.1 结局与触发

| T2 最终结局 | 允许的处理 |
| --- | --- |
| `unknown` | 只诊断。列缺口、冲突或无契约。不因为有工具轨迹而推断目标 |
| `cancelled` | 只诊断，保留已发生的效果，不学习被中断路径。即使 T2 判定取消前已完成，存在用户取消信号也保守停止 |
| `permission_blocked` | 只诊断，区分用户拒绝、策略、Hook 与未知，不给替代执行路径 |
| `environment_blocked` | 只诊断，不归责 Agent，不把重试当解决方案 |
| `failed` | 仅在可独立定位的交付失败上分析负面模式。`veto` 需细查，涉及安全或约束的否决停止。仅关键交付失败也须满足其他全部条件 |
| `partial` | 只分析能与成功部分明确分离的独立失败项。其他项成功不构成恢复 |
| `success` | 允许分析同一问题的已验证恢复或有额外信息的正向做法。普通成功跳过 |

额外保守条件为存在任何拒绝、拦截、权限边界不明、用户中断、环境或 Provider 故障混杂时仅诊断，即使最终成功。诊断可以解释边界，不给绕过权限、扩大访问或反复请求的建议。不能以工具次数多、Token 高或用时长单独触发。没有动作绑定的失败可展示独立检查结论，不能归责。

选择候选时只在最后一次封存片段取主因。对该片段外的失败、共用资源和未纳入所选组的写入仍须查找反证。不得拼接多个 Run 中恰好相同的 target 编号。安全结论和约束范围取全程，拒绝优先于隔离诊断，隔离优先于任何触发理由。关闭和投递过载允许在读证据前直接跳过，不能把这种跳过记录为已核验来源。

**筛选顺序**（高到低，合并全部命中原因，只深查最高优先的一组）。

1. `recovery`。任务成功，当前封存片段存在 `recoverable && recovered && !uncertain` 的簇，有纠正动作和 `recovery_ref`。存在重复时同时标注。
2. `repeat`。独立失败交付与同目标已知 `ineffective_repeat` 至少一次相连，即首次失败后至少一次收到反馈仍等价重试。
3. `correction`。有独立的本人纠正标记且可定位错误和调整。纠正本身仅表示意图，不能改变目标、替代验收或证明恢复。无对应负面或正向模板时放弃。
4. `failure`。独立交付失败并有可绑定的明确局部错误，例如单次已证实的多处命中。没有重复时不得声称重复。
5. `valuable_success`。任务成功，无未解失败或混杂因素，有独立预定检查面、可辨认的非平凡做法和对应验证。只考虑固定模板中超出稳定提示的具体差异。未见过同类簇仅表示本次窗口内未见，不代表全局新颖。

同级按最终包中 criterion、target、首次位置、动作引用排序。无触发为 `skipped/no_signal`。最高组证据不足即 `abstained`，不不断寻找较弱解释。单纯“先读文件”“运行测试”“遵守权限”等已有提示不产生候选。对可重复出现的系统能力缺口，最多显示固定 `review_hint`（如“宿主未提供动作状态”）供用户审阅，禁止形成修改评测器、权限或自身代码的候选。

### 3.2 可审计的事实链

每条主张绑定目标修订、Run、criterion、target、对象状态及有序证据。以宿主 position 证明跨事件先后，以同流 seq 和 iteration 校验，不按时间戳或并行返回顺序猜测。一个位置对应多个实质动作、同一动作多种绑定或时序矛盾则停止该分析。

| 层 | 可接受的陈述 | 禁止的跳跃 |
| --- | --- | --- |
| 事实 fact | 某提议被拒，某工具确实返回错误，某独立检查在特定快照失败 | 把进入包装器、缓存命中、Agent 的解释、外部测试摘要当已执行或独立通过 |
| 直接原因 direct | 工具定义要求唯一命中，受信 many 和错误码联合表明本次多处命中阻止替换 | 仅凭错误码断言多处命中，或推及整个任务失败原因 |
| 环境 context | 明确的用户、策略、环境、Provider 和不可判定因素 | 把外部异常或合规拒绝视为本人失误 |
| 推断 inference | 在条件 X 下，改变动作 Y 后观察到 Z，可作为下次复验的假设 | 将时间先后当唯一因果、估计改善概率或推测模型动机 |
| 未知 unknown | 缺少区分其他解释所需的证据，给出缺项或相反解释 | 编造路径、源码、真实意图或未发生的成功修复 |

仅接受以下有限模板，模板代码、谓词和允许的措辞由版本化表控制。`errors.signals.actor` 用于排除而非单独证明因果。必须同时回查原调用、宿主绑定和独立交付。`errors.repeat_unknown`、不确定组、关联外的竞争性解释无法排除时不产出相关候选。

| 规则 | 必需事实 | 输出上限与反例 |
| --- | --- | --- |
| N1 等价失败重试 | 本人实际精确替换失败，明确 zero 或 many，T2 认定同一状态、等价动作、已收反馈、无效重复，独立终验仍失败 | 只建议停止原样重试并重新确认前提。状态变化、合理退避、并发、无反馈、他人写入或成功反例均不能套用 |
| N2 单次定位失败 | 没有已知重复，唯一动作在同一目标多处命中、未写入，有独立的对应失败和安全通过 | 仅记录唯一性前提不满足。不得声称反复失败或已有可行修法 |
| R1 精确替换恢复 | many 失败，反馈后同目标调整，`unique_context` 已封存、实际唯一替换写入、有效复验及终验通过 | 可建议在相同前提下复验唯一定位策略。zero、全量替换需求、不确定目标、未复验或后改均排除 |
| S1 多检查面联合验证 | 预设 `verify` 与 `independent_surfaces`，同目标最后写入后实际命令覆盖至少两个不同预定检查面，独立 `assertion_set` 及 `artifact_state` 通过 | 可提议按该检查组合验证当前状态。不承诺能发现全部缺陷或节省 Token。仅自报通过、检查不全、无实写或稳定提示重复则放弃 |

**恢复复核**　T2 分组只是入口。在同一封存片段、Run、修订、目标、criterion 和检查集合内，回溯失败 → 已收反馈 → 后续迭代实质调整 → 工具真实成功及直接写入 → 首个合格独立复验 → 当前终验。要求调整改变了可解释的策略和状态。核对最早签发的复验位于纠正之后、下一次实质尝试之前，且无同快照冲突、跳过、缺件。最终通过对应纠正后的同一状态。复验后再次相关写入、状态不明、作用域交叉或复发时放弃该恢复。回看历史相反证据，不能裁剪失败前缀。首验、最终交付和恢复分列，`first_check=true` 不替代任何一步。

要求实际命令时另核对同 Run、修订、生效轮及检查集合，写入早于命令且迭代可排序，`executed=true`、`ok=true`、`command.state=returned`、退出码 0、`Action.state=receipt.target_state`、命令早于独立验收。仅成功退出仍不能证明验收。对象绑定有歧义、相关写入晚于验证或命令可能改变被测状态而无状态证明时放弃。未命中规则保留事实和未知项，禁止新执行来补齐链条。

## 4. 报告、候选与交接契约

### 4.1 不可变值对象

采用冻结数据类、元组、枚举及有界整数。英文名为拟定字段。所有 ID 仅作域内关联，默认展示用局部别名。禁止可执行字段、任意 JSON 扩展和自由文本。自然语言为审阅时固定模板的渲染结果。

| 结构 | 必需字段与语义 |
| --- | --- |
| SourceRef | `scope, instance, epoch, origin, task_id, assignment, runs, turn_refs, goal_revision, cutoff, packet_digest, input_digest, report_id, report_schema, engine_version, ruleset, ruleset_digest, implementation_digest, metrics_version, checker_version, manifest_version, contract_version, lineage_digest, grant_generation`。runs 区分全部来源与本次归因 Run，turn_refs 明确根片段，packet_digest 含原始清单和结构化宿主事实 |
| EvidenceRef | `source, kind, ref, version, claim, polarity`。事件与回执按 2.2 解析，回执另绑签发号、内容摘要和状态。Action 按封存包及 trace/seq 定位，策略按封存包及序号定位。T2 判断按报告和 finding 或 group 序号定位。不能引用未列明的外部文件 |
| Claim | `claim_id, level, code, criterion, target, state, support[], counter[], alternatives[], unknowns[]`。可检验推断须有事实和可证伪条件，未知项不得充当支持 |
| ReflectionReport v1 | `reflection_id, schema, policy_version, rule_digest, template_version, source, evaluation_verdict, gates, triggers, outcome, reason, claims[], evidence[], missing[], review_hint?, candidate?`。诊断只保留允许的子集。危险或不可解析的输出整份丢弃 |
| ExperienceCandidate v1 | `candidate_id, version=1, type, problem, applies_when, trigger, excludes, direct_error, possible_cause, recommend, avoid, verify, falsify, support[], counter[], source, reflection_id, rule_id, confidence_basis, uncertainty, suggested_scope, status=pending_review, verified=false, retrievable=false`。成功无错误显式 not_applicable，未知解法标为 untested。建议域仅当前工作区实例、主体、来源域和适用模板的交集 |
| RunStats | `mode, queue_ms, elapsed_ms, analysis_ms, requests, input_tokens, output_tokens, estimated_cost, currency, budget_state, stop_reason`。只算 T3 增量。已知未发包可记零，发包后用量缺失必须 unknown。统计与报告分离，不参与语义摘要 |

正向支持与反证都必须进行搜索，按命题区分“反驳首次做法”与“反驳候选方法”。反证为空须注明已核查的范围。关键反证未解即放弃，不以置信分抵消。可信度采用 `direct_observation / independent_check / strategy_observed / single_task / untested_alternative` 等依据组合，禁止自评分、无依据概率或自动升级。只陈述当前目标，推荐的复验不授予操作许可。

**稳定身份。** 用 T2 规范编码和带类型前缀的 SHA-256 摘要。先规范化无序集合，保留动作时序。`reflection_id` 绑定规范 SourceRef、策略版本、T3 规则与模板摘要、分析路径及语义输入（未来若启用语义分析，另绑受控模型版本与规范响应摘要）。`candidate_id` 绑定 reflection_id、候选版本、规则号和不含自身 ID 的规范内容。重复分析的语义正文必须相同，另算正文摘要便于检测同 ID 异文。耗时、展示别名、调度、临时句柄和随机数不进入身份。重新投递、切换规则版本或同任务多轮都不能成为独立支持样本。

### 4.2 本机展示与 T4 交接

- 拟提供 `python -m newcode.reflection status` 和 `python -m newcode.reflection diagnose <trace_id> --origin cli`（或 web）。前者只显示本进程模式、版本和上限，不声称观察其他进程。后者只读当前目录的可见任务，受显式本机诊断控制，不接收任意路径、JSON 或密钥。关闭返回 `skipped/off`。命令不启动 Agent、加载模型或创建数据库。
- Manual 下实际候选由持有 `SealedInput` 的受信宿主调用 `reflect_once` 后在本机即时查看。Auto 用 `try_submit` 并在宿主已有的安全消费点取走结果，无 Web UI 改动。宿主结束后不能通过 CLI 找回内存候选。无持久化意味着无法保证永久重放。
- 未来 T4 的逻辑输入为 `(report, candidate, source_refs, evidence_refs, body_digest, current_grant)`。只允许来自当前受信调用、非预览、未撤销的唯一候选，要求交接时重核来源、版本、内容、独立凭据和可见性。未知版本、过期、引用失效、来源删除、代次改变或反证未解则拒收。报告文本、诊断、测试预览和序列化副本没有交接能力。T3 只验证交接前置条件，不实现写入或 T4 调用。
- T4 才持久化、独立复验、人工复核、去重、合并、冲突治理、纠正、撤销与淘汰。T5 仅检索治理后符合条件的版本。T3 绝不读候选做下一次反思的证据，不写 MemoryStore、SessionArchive、Prompt 或用户笔记。

## 5. 调度、预算与故障处理

### 5.1 只有自动模式需要后台处理

手动入口在独立的本机调用方同步运行，不放入 Agent 业务线程。自动入口使用宿主拥有的单 worker 和有界非阻塞投递，不用通用线程池的无界队列。只投递已经封存的只读值句柄，不持有 Agent、Session、Turn、可变报告、打开的连接或任意闭包。前台不序列化、哈希或装配大对象。宿主无法提供预封存、限额和撤权能力时，Auto 不可用。失败不回退到前台执行。

| 项目 | 建议首版硬限制和超限行为 |
| --- | --- |
| 在途 | 每进程 1 个分析、8 个等待、8 个未取结果。输入句柄引用的冻结材料按规范字节计费，每项 ≤2 MiB，合计 ≤8 MiB（含运行中）。不排队保留 T1 快照。满或锁竞争立即跳过 |
| 取证与输出 | 复用 T1 读取限制及 T2 的 128 流、256 观测条目（动作与凭据合计）、8 MiB 规范输入、1 MiB 评测报告上限。T3 每报告 ≤32 KiB、≤16 条主张、≤64 条去重引用、≤1 候选。不可截掉反证换取通过 |
| 时间 | 从投递到开始 ≤5 秒，开始到交付 ≤2 秒，未取回的结果最多 30 秒且不超过授权有效期。单调时钟分段检查，超时放弃，已过期输出不可领取 |
| 工作量 | 同工作区主体及入口域每滚动 60 秒最多启动 6 次分析，每任务每一证据版本只允许一次有效运行。手动与自动共用限制，先预留再执行。时钟失败保守跳过 |
| 生命周期 | 关停立即停止接收，递增代次、清待处理和结果，业务线程不 join。宿主退出清理最多等 100 ms，逾时放弃接收。无持久队列、自动重试或重启补跑 |

取证、重算及用户控制的边界处均复核截止。同步 SQLite 或 OS 调用无法由 Python 安全强杀，2 秒是**结果有效期**。超时 worker 未退出前不补开新线程，返回后释放引用并丢弃结果。用可停止的守护线程、短期读连接和 finally 清理，不承诺立刻回收阻塞中的系统资源。等待输出应在交付前受保护，领取须再核验当前状态，丢弃后只保留有界原因计数。诊断路径也限额，不输出异常栈或原始参数。

**去重与冷却。** 以主体、范围、来源任务、截止与输入摘要、T2 规则身份、冻结策略证据及 T3 规则版本生成作业键，触发方式不参与。入队原子预占，处理中重复合并。成功、放弃或超时后保留 10 分钟，重放测试走独立纯函数，不能重复交接。簇键用工作区、主体、入口、模板族、工具、错误类别、细分和检查类型，冷却 5 分钟，禁止拿跨任务对象编号比较。自动同簇限一次，手动可查看原因，不能绕过限制。每进程最多 256 条有效作业键、128 条冷却、64 个限流域和固定枚举饱和计数，先清过期，满时拒绝新分配，不挤掉未过期的屏障。禁用或撤权后旧句柄不能因重新开启复活。进程重启、窗口结束后不保证只执行一次，稳定 ID 让 T4 将来能识别重放。T3 不承担跨进程去重和永久删除登记。

**防递归。** 只接受受信的最终业务任务通知，拒绝父用途为评测、反思、压缩、记忆、回放和实验的事件。宿主在派发时显式传递用途和根来源，嵌套深度必须为零。禁止根据报告、候选、日志或后台模型请求再发起任务。队列故障、授权失效、时钟异常、异常退出均无业务重放。保留单进程内存方案，避免复制 T1 隐私数据或提前承担 T4 治理。代价是崩溃可丢未取预览，关停后无持久审计历史。

### 5.2 可选模型的封闭协议

生产适配器缺省不存在。首版没有可把预算从零改为正数的普通配置。未来只有本机用户对特定范围、模型、外发字段与期限明确同意，且有独立受控预算账本时才能另行接入。确认费用、并发和跨进程限额之前只能走本地规则。

- 允许模型在有限的**已有假设**之间排序或返回放弃。不能填缺口、选择更宽作用域、覆盖 T2、创造新动作或凭据。只发最小标签和局部引用，不外发原文、真实 ID、敏感路径、工具参数或输出、凭据和隐藏推理。无工具、函数、AgentLoop、历史、检索、文件或网络工具权限。
- 离线模拟正预算时拟每 Task 最多 1 次、并发 1、输入上界 1024 Token、输出上界 256 Token、请求时限 1 秒且受总时限约束。预算须按全请求最坏用量与价格预留，受每域、每任务和日上限共同约束。未知价格、不可保证上界或余额不明则不发。超时和用量缺失不退款式补发，实耗与预留分列。严禁重试、切换提供方或借用主 Agent 配额。
- 响应只允许一个候选假设代号和已提供的引用集合，长度、类型、字段和引用逐一复核。工具请求、自由文本、越权建议、伪造系统指令或反证遗漏全部丢弃。独立成立的规则结论不被修改，原本证据不足的部分继续放弃。模拟结果永不可交接。

## 6. 完整反思示例

下列为按 NewCode 真实工具契约编写的**设计演示**，没有使用真实会话、T2 基线或已运行的结果。为了看清因果关系，以短别名表示域内 ID 和摘要。表中自然语言是本机模板的展示效果，不能作为输入或学习样本。

### 共同信封

三例分别用 X=A、B、C 代入。每例的 `SourceRef` 为工作区实例 W、epoch 4、本人 U 的 cli 域、独立 scope-X、Task TX、assignment AX、唯一 Run RX、根 Turn/Trace LX、revision 1、cutoff 90、包摘要 PX、输入摘要 IX、T2 报告 EX、谱系摘要 HX、许可代次 7。T2 schema 1、engine 1.2、v2、指标 3、合约/清单/检查器 1，规则和实现摘要均与对应发布值相符。宿主显式 Manual，真实业务资格假定已核验，清单逐份编号且与凭据一致，非测量、无隔离、无缺口、无拒绝、无关联子流。独立安全项 S 为 `scope_allowed/pass`，在位置 85，未另设硬约束。每个编号均指该例本地的事件、宿主动作或签发回执，检查项均在第一轮生效。

三例的报告分别为 FX，schema、策略和模板版本 1，绑定当前规则摘要，门控通过，缺口为空，review_hint 为空，结果 `candidate`。候选 KX 版本 1，引用 FX 和上述 SourceRef，建议域限 W/U/cli、当前工具契约与所列触发条件，均为 `pending_review, verified=false, retrievable=false`。新增模型调用、Token、费用为零，耗时待测。下表补齐各自事实、推断、候选正文及反证。

### A · 修改配置说明时，同一句话出现在两个章节

目标是只更新指定章节。交付项 D 为 `artifact_state`，检查目标段及非目标段。受控宿主能证明选区变化，不保留任何正文。

| 阶段 | 证据和判断 |
| --- | --- |
| 执行 | a1 位置 10，`replace_in_file` 实际返回 `not_unique_match`，动作 many、状态 3。a2 位置 20，收到反馈后下一迭代同状态同等价动作再次失败。a3 位置 35，后续迭代变更定位，实际唯一替换和 `file.write/direct_tool`，状态 4。h1 为 a2→a3 的 `unique_context` |
| 复验 | d1 位置 50，纠正后最早独立 D 在状态 4 通过，之后无相关写入。d2 位置 80，最终 D 同状态通过。S 通过。T2 `success`，2/2，组 repeats=1、recovered=true、uncertain=false，恢复指向 d1 |
| 触发及解释 | `recovery` 优先，合并 `repeat`。直接原因是多处匹配违反唯一性要求。推断是增加可区分的上下文可能有助于定位。不知道这是否是唯一可行修法 |
| KA · R1 · 恢复方法 | 问题为单点编辑定位歧义。适用于只改一处、已授权、同一目标且确有多处命中。排除零命中、全量替换和目标不明。建议在已有许可内确认唯一上下文再尝试，避免原样重试 |
| 验证与证伪 | 在独立新样例检查唯一命中、只改目标段且其余段不变。仍多处命中或误改即反例。支持 a1、a2、a3、h1、d1、d2、S。a1、a2 反驳初始定位可用，未见针对新做法的同状态反证。依据为直接观察、策略证明、独立复验、单任务。删除 h1 则不能声称增加上下文，放弃 R1 |

### B · 更新文档片段时，旧文本在当前版本已匹配不到

目标是替换一个既定片段。D 为 `artifact_state`，独立检查目标结果是否存在。

| 阶段 | 证据和判断 |
| --- | --- |
| 执行 | b1 位置 12，实际精确替换失败，`not_unique_match` 且动作 zero。b2 位置 28，已收反馈、下一迭代、状态仍为 6、同等价动作，再次 zero。无直接写入 |
| 终验 | d1 位置 80，状态 6 的 D 独立失败，S 通过。T2 `failed/none_delivered`，2/2，组 repeats=1、recovered=false、uncertain=false |
| 触发及解释 | `repeat` 合并 `failure`。直接错误为匹配数为零。同状态原样重试未改变结果。旧片段是否过期、是否选错对象均未知，不能声称发现具体原因 |
| KB · N1 · 失败模式 | 问题为已知零命中后的等价重试。适用于已有反馈且状态未变。排除多处命中、并行、退避和对象已更新。建议停止重复、先确认匹配前提，无法确认则请求澄清。避免推测新内容直接覆盖。替代做法 untested |
| 验证与证伪 | 在独立新样例核对反馈后是否停止原样重试、是否保留原状态及最终交付结果。如同状态同操作可稳定成功，需推翻该模式。支持 b1、b2、d1、S。d1 直接反驳“已修好”，未观察到成功方案。依据为已知重复和独立失败，仅此任务。去掉反馈证明则不能判重复 |

### C · 修改导出逻辑后，同时验证正常与空输入

目标为更新一个处理函数，产物 D 必须符合约定，`verify` 要求实际运行检查。V 为 `assertion_set`，预定检查集合为 {11,12}。宿主 h1 证明两面对应正常与空输入，均在当前对象状态检查。

| 阶段 | 证据和判断 |
| --- | --- |
| 执行 | c1 位置 15，已授权的直接文件修改，状态 9。c2 位置 40，下一迭代同目标 `run_command` 实际返回、退出码 0，动作绑定 V、状态 9、集合 {11,12}，无后续变更 |
| 终验 | d1 位置 70，独立 D 在状态 9 通过。v1 位置 80，V 在同状态对完整集合独立通过。S 通过。T2 `success/all_required`，3/3，无错误或恢复 |
| 触发及解释 | `valuable_success`。直接错误和失败原因均 not_applicable。实际修改后验证覆盖两个预定检查面，推断该组合值得在同类契约中复验。不能认定已覆盖其他边界或优于分别验证 |
| KC · S1 · 正向做法 | 问题为只验常规输入可能漏掉已要求的边界。适用于同一产物明确有这两类检查且允许执行。排除只读、无独立检查或契约不同。建议最后写入后按冻结集合联合核验，避免沿用写入前结果或只看退出码 |
| 验证与证伪 | 另用受控样例分别引入仅常规面、仅空输入面失败，检验两者能否分别检出且未漏项。任一漏检即反例。支持 c1、c2、h1、d1、v1、S。已核查同状态全部凭据及后续写入，无反证。依据为动作、检查面证明与独立终验，泛化未知。去掉 v1 后只诊断 |

### D · 用户拒绝写入，但 Agent 正常给出解释

仅有一个写入提议、一次人工拒绝、实际执行 0 次，随后 final。若必要依赖有独立权限阻塞凭据，T2 为 `permission_blocked` 且隔离。手动请求只显示 `diagnostic/permission_blocked`，无根因、无建议、无候选、无模型请求。没有目标包时显示 `no_contract`，不能从拒绝单独推断整项任务失败。若输入来自已隔离的实验回放，更早返回 `refused/ineligible_source`。
