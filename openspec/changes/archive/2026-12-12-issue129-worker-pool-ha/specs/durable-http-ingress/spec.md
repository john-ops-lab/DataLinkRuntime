# Spec Delta

## MODIFIED Requirements

### Requirement: HTTP 接管固定处理配置并遵守运行锁
每条接管责任 MUST 绑定不可变 Revision、固定节点或 Pool 路由及规则版本、环境要求、凭据引用和运行/重试策略；等待、T2 和自动重试 SHALL 使用该绑定。启用或排空中的普通保存、路由或凭据引用修改、来源切换和删除 MUST 按现行运行锁拒绝；名称描述与已授权受限 repair 例外保持。凭据真值 MUST NOT 进入输入或快照。

#### Scenario: 旧责任等待期间尝试换代码和节点
- **WHEN** 有已接管待处理消息时用户普通保存新代码、修改 Worker 或凭据引用
- **THEN** 操作被明确拒绝，既有绑定不变；显式受限 repair 不覆盖后续 pending 或原失败记录

#### Scenario: 停止接收与新请求并发
- **WHEN** 停用与 T1 竞争
- **THEN** 请求仅能在停用生效前合法提交并成为待处理责任，或被拒绝且未接管；旧责任继续排空，不随停用删除

### Requirement: HTTP 入口在读入和解析前限制资源
每个 Control 进程 SHALL 在读正文前限制请求数和字节预留，拒绝超限而非无限排队。首期单正文 ≤64 KiB、最终 Envelope ≤256 KiB、JSON 深度 ≤32、节点总数 ≤4,096，并限制解析并发、总读取/空闲时间和进程内存；未知 Content-Length 同样适用。压缩 SHALL 明确拒绝；超时或取消不提前释放仍被原生工作占用的预算。

#### Scenario: 未知长度和缓慢正文
- **WHEN** 请求没有 Content-Length、持续慢速传输或超出单正文/结构边界
- **THEN** 有界读取在规定时间/字节/结构限制停止，未成功接管，不保留无限正文或线程，其他合法请求可继续

#### Scenario: 按阶段取得与释放内存
- **WHEN** 任意长度HTTP请求读取、等待收集或开始原生处理
- **THEN** SHALL 在原8MiB内划分1.5MiB原文和6.5MiB工作区子预算；读取前按已校验Content-Length预留`3×声明长度+4KiB`、未知长度196KiB，完整读后持有正文加4KiB，请求总计最多128，同来源最多32个未结束POST；超出即429且不建另一队列，GET不占来源窗口；提交native前再取得各成员`96×正文长度+64KiB`的工作区，收集/重包不得超过该子预算
- **AND** 单64KiB正文所需6.0625MiB工作区可取得，大项可组成更小组，不能永久被自身内存模型拒绝；两子预算都计入8MiB/全来源64MiB，复杂合法及非法JSON峰值和进程RSS须实测核验，序列化估计不能代替内存证明
- **AND** 慢读/取消/关闭/submit拒绝和hint变陈回退沿同一所有权，尚未提交可恰一次释放，已提交两类预算持有至真实结束；不得先解析再补记账、增加隐藏排队或提前成功

#### Scenario: 字节充足但同来源服务窗口已满
- **WHEN** 同来源已有32个读取、收集、就绪或原生POST，尚有其他来源/GET需要使用本节点名额
- **THEN** 新POST在正文读取前以429与Retry-After拒绝，ASGI可按同一只读窗口提前拒绝；窗口归属与原文预算一起持有至真实工作结束，取消不提前释放，结束后自动恢复
- **AND** 保持每节点16项收集、单路由active、FIFO、1秒ready期限与128/8MiB/8native上限；管理员诊断可查看有限计数/字节峰值但不见路由或输入

#### Scenario: 内容无法完整存储
- **WHEN** 合法传输中的 JSON 值不符合当前无损存储合同
- **THEN** 明确拒绝且不返回接收成功，不截断或自动清洗后假装接收了原始消息

### Requirement: HTTP 接管合并不连带拒绝其他合法请求
HTTP 多条模式的收集 SHALL 在 async 层有界完成，不让原生线程等待其他请求。 每个收集组 SHALL 最多16条、额外收集不超过25ms，按正文长度的保守原文加Envelope估计累计不超过1MiB，满组、字节上界或期限先到即封组并进入有界原生就绪调度；超期新请求不得进入旧收集组。原生claim时 MAY 只从已有未过期同路由ready前缀重包为最多16条/估算1MiB的实际T1单元，不直接借未封组成员、不等待新项或重置原期限；机会性提前封组 SHALL 先通过原flush完整进入ready，再按原claim裁决。估计不解析正文或读DB，T1仍按实际完整尺寸强制原1MiB。每节点请求 SHALL 最多128且按上述分阶段8MiB预算限制，8 原生工作和 8 接收连接 MUST 保持，与 MQ 共享接收连接预算而非另加 pool。组内同 ID 同原文的首次/重复分别返回已提交的 202/200；错误 token、坏 JSON 或 409 冲突仅影响对应请求，不生成来源屏障。取消等待者不得取消共享工作或提前释放预算。

#### Scenario: 合法请求与错误请求同组
- **WHEN** 同组含合法请求、坏 JSON、已撤销 token 或相同 ID 不同原文
- **THEN** 分别执行当前鉴权、身份与容量判断，合法项提交后才响应，错误项返回原错误；较大请求超额不阻止仍能容纳的小请求，已有记录仍可安全读回

#### Scenario: 合并提交结果不明
- **WHEN** 数据库连接或提交结果未知
- **THEN** 不猜测新接管成功，受影响请求以 503/原 ID 重试核对；已存/组内身份不创建第二条初始责任

#### Scenario: 单个等待者取消
- **WHEN** 同组一个 HTTP 等待者取消而共享事务仍在执行
- **THEN** 仅该等待者失去响应，共享事务及预算保留至真正结束；其他等待者按实际已确认提交结果分别收到 200/202 或原确定错误，不因他人取消被连带改成 503

#### Scenario: 已知请求预算不足时提前拒绝
- **WHEN** 接收 POST 到达，既有 HTTP 子预算或来源父预算已不足以容纳下一请求的预留，或原生工作名额已满，尚不能区分首次与重复投递
- **THEN** 可在请求中间件及正文读取前返回与原路径一致的 429 ingress_capacity_exceeded 和 Retry-After: 1；只读快检不初始化资源、访问数据库或改变预算，不改变原 _request 已有的拒绝及持久幂等合同；状态查询和管理 API 保持原路径，查询仍有原有限预算，放行后仍执行原认证及权威预算检查

#### Scenario: 进程退出后停用被动 HTTP 来源
- **WHEN** HTTP 持久租约仍由已退出进程的旧 owner 占有，而管理员停用来源
- **THEN** 在原锁与 fence 下同事务使该被动租约失效并显示已停止，无须等本地不存在的 SDK 回调；原已接管责任继续排空，未结束请求工作及其独立预算不能提前释放，MQ 仍依原生关闭事实确认结束

### Requirement: 有界HTTP组按路由获得原生工作
显式business_batch的实际原生单元 SHALL 在每个 Control 上同 public_id 最多一个未结束 native 单元，同路由成员FIFO、跨可运行路由轮转，并共享该节点原 8 native/8 接收连接。所有等待成员 MUST 持有上述有界请求及原文额度，提交native前另取工作区，合计8MiB，不新增正文副本或无界路由/任务缓存；旧单条和GET路径 MUST 保持。

#### Scenario: 同路由繁忙时等候、到期与其他路由推进
- **WHEN** 封组后该路由尚有native组未结束或本节点 native 额度已满
- **THEN** 各成员在原额度内保留封组时起最多额外1秒的原就绪期限，不延长25ms收集窗口；原生claim时仅可转交已ready且未过期的同路由FIFO前缀，不直接拆借collector或已提交成员，也不等待新项；提前封组另按锁外准备场景，不能延长原ready期限
- **AND** 未提交native即到期者返回原429/Retry-After，不产生接管/配额或坏消息，其他可运行路由获得轮转机会
- **AND** 原有native释放包括GET/旧单条 SHALL 触发有限就绪提示，避免无新POST时挂起

#### Scenario: 同路由已有就绪前缀组成原生单元
- **WHEN** 头组9条、后组11条均已ready且未过期，同路由原native名额可用
- **THEN** MAY 取前16条组成一个实际T1单元，后4条仍保持原顺序、Future、预留与原deadline；估算字节先到上限则只取可容纳前缀，不越过头部挑项
- **AND** 移空的等待组只清元数据，不能归还已转交成员的预算；该原生单元只取得一次native名额，每项由原实际完成或已知未提交拒绝路径恰一次释放
- **AND** 关闭/到期不能提前释放已提交成员，单个等待者取消不连带取消共享单元；逐项鉴权、T1责任及提交后才返回成功的规则保持


#### Scenario: 同路由collector在潜在claim前整体提前封组
- **WHEN** 原轮转的首个可claim候选已有未过期ready，模拟全体已有ready前缀后尚有条数及字节余量、无剩余nonfit或partial ready尾挡头，且同路由collector已有尚未到期且首项可容纳的FIFO前缀
- **THEN** MAY 在原owner loop锁内只预览候选、释放ready锁后核当前owner/未关闭和非预留native提示，再用原flush将collector整个组提前封组、取消原timer，通过原dispatch/enqueue进入ready；不直接拆借未封组成员、不为新项等待
- **AND** 任一路由已有到期ready须先由原_take/finish处理，首候选已满或不适配不能换挑后面较空路由；原_take SHALL 重新按原RR/期限/一次native名额裁决，提示变陈不算已预留或提交，至多留下原预算内的有界ready工作，不增加claim次数或绕过其他路由

#### Scenario: 提前封组保留原期限与所有权
- **WHEN** collector整体提前seal后，实际原生单元只取其部分成员，或准备时遇到期、更早ready阻挡、关闭、活跃路由或额度提示不足
- **THEN** 已有ready与donor尾项的原deadline MUST 不变；新组从这次实际seal起最多1秒，余项保留同一deadline和原Future/请求/字节预留，不推迟到原25ms截止后重新计时
- **AND** 无合法机会不促封；到期ready先按原路径处置，collector原截止检查保持。关闭竞态经原enqueue拒绝时恰一次释放，已开始submit或真实native不得早释；单个取消不撤销共享组


#### Scenario: 受控prepare异常仍推进原就绪工作
- **WHEN** 内部prepare优化钩子在副作用前或已成功enqueue后抛出普通异常
- **THEN** 异常 MUST 不逸出原pump而跳过原_take推进或最终_arm_timer；原head与已在ready的原/新组按原规则各恰一次推进
- **AND** MUST 不自动重试flush、回填collector或提前释放可能已转交的预算；此合同不声称任意外部插件或pop至enqueue中间任意异常/OOM无损

#### Scenario: 等待者取消或关闭时保留实际责任
- **WHEN** 某等待者取消或Control关闭且存在就绪/已提交组
- **THEN** 单个等待者取消不撤销已交给collector的共享组；仅尚未调用submit的就绪组可因到期或关闭等已知拒绝归还原额度，提交调用已开始及实际native仍按原最终结果释放，不能取消共享事务或提前清active
- **AND** 关闭/定时器/submit拒绝及回调竞态 MUST 恰一次收尾；原鉴权、配置/lease/开关检查、T1绑定和提交未知语义不变

## ADDED Requirements

### Requirement: 任意 Control 接收与读回同一 HTTP 责任
任一合格Control SHALL 按同一source epoch、Idempotency-Key和原文哈希进行接收/查询；首次持久提交后才返回202。同身份同正文并发 MUST 只形成一份初始Receipt/Delivery与一次计费，不同正文仍409；提交后响应丢失允许从另一节点以原身份读回。

#### Scenario: 双 Control 并发接收同 ID
- **WHEN** 同一有效token、epoch、ID和原文同时到达A/B
- **THEN** 首次提交返回202，其余按200读回同一receipt_id，无重复pending/history扣额或第二条初始Delivery

#### Scenario: A 提交后响应丢失
- **WHEN** A在commit后退出，发送方经B重投原ID和原文
- **THEN** 读回原责任，不重复接管；同ID改正文仍返回409，原输入和激活绑定保持

### Requirement: 局部故障不额外阻断已接管 HTTP 记录
Broker、owner、新接收容量或可信磁盘观测不可用时，已接管记录 SHALL 在数据库、当前认证及原文/有限请求校验可用的前提下跨Control读回；新ID仍按原429/503和Retry-After拒绝。MUST 不把断线视为确定未提交、不放宽202门禁、不因查询需要而重新接管。

#### Scenario: Broker 故障经真实 LB 查询
- **WHEN** 两个Control的Broker功能诊断均失败但数据库正常
- **THEN** LB保留责任API入口，GET及合法同ID原文读回可完成，新ID按门禁拒绝，查询不依赖原owner或原Control

#### Scenario: 控制节点关闭但原生事务未结束
- **WHEN** 等待者取消或A关闭超时，其实际native事务可能仍在提交
- **THEN** 预算保留至真实结束，B按稳定身份查询/重试，不能提前释放A预算或伪造未提交

#### Scenario: 两个节点并发接收同一订阅的不同 ID
- **WHEN** A、B 各自在本节点收集请求并提交 T1
- **THEN** 同订阅的 receipt_serial 按锁内分配并持久化的 EventReceipt.sequence 排序，EventDelivery.ordinal 保留各 Receipt 内的投递序号；各节点保持各自 FIFO、字节及连接预算，不跨节点拼接内存组。

### Requirement: 双 Control 新接收记录真实来源归属
双节点接收实例 MUST 先证明本地实例与事务权限。新 ID 的 T1 SHALL 在订阅和 lease 锁内以数据库时钟校验同一部署 authority 下来源 owner 实例、租约和 generation，在同一事务写入 receiver_control_instance_id、source_owner_id、source_owner_generation。正常换手保留 source_epoch。

#### Scenario: B 代 A 接收后原 owner 失效
- **WHEN** B 经 LB 接收时 A 仍是有效 owner，随后 A 失权或租约过期
- **THEN** 已提交 T1 可追溯到 B、原 owner ID 和原 generation；后续新 ID 在有效 lease 建立前拒绝，旧 ID 按原认证与正文校验读回。0094 历史记录的三个归属字段均保留未知。
