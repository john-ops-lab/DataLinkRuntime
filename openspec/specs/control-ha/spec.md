# control-ha Specification

## Purpose

定义双 Control 的注册、请求权限、健康探测、后台责任及来源租约接管。三类文件的跨节点共享和后端接管由各自规格另行定义。

## Requirements

### Requirement: 同镜像 Control 分别注册并受部署权威约束
显式双节点部署 SHALL 使用相同发布镜像、schema、部署权威及已验证认证材料。两个固定位置各自至多登记一个有效进程，注册竞争须由数据库串行裁决。业务事务 MUST 验证本次进程的身份、令牌、有效租约及部署 epoch。运行角色、Worker 凭据隔离和原独占升级权限继续有效。

#### Scenario: 并发登记或重启
- **WHEN** 两个匹配实例登记不同位置、另一个进程争用已占位置，或过期进程在位置被重新登记后尝试写入
- **THEN** 合法实例分别持有独立身份，争用者不能占用有效位置或启动 intake，过期身份不能续行原操作。

#### Scenario: 离线升级 0093 到 0094
- **WHEN** 管理员从规定的 W2 发布来源停止所有写入者并执行升级
- **THEN** 使用独占 owner 和原运行角色隔离条件，在原数据库保留集群身份、Worker 责任及原权限，以新发布身份登记；旧实例不能用先前授权恢复写入。

### Requirement: Worker 可通过统一入口跨节点办理请求
Worker SHALL 沿用原协议和认证，通过同一入口办理注册、心跳、Claim、续租、纯 JSON 结果及清理。接收 Control MUST 对 Worker、实例、generation、Attempt 及证明执行原有校验，业务请求无需客户端选择 Control。

#### Scenario: Claim prepare 与 finalize 落在不同实例
- **WHEN** A 生成 43 字符 opaque proposal，在回复 Worker 前已持久化加密 operation，随后 B 收到 Worker 原样回传的 prepare 或 finalize
- **THEN** B 按 proposal digest 和消息身份读取共享 operation；请求摘要一致且 prepared proposal 尚未过期时重放原 prepare 响应。已过期且未提交的 operation 在行锁内换成新 proposal 和精确响应，旧 token 随后不得提交；若旧 finalize 已先取得锁并提交，则仍只恢复原 Attempt。finalize 在 operation 行锁及原业务锁序内区分 prepared 与 committed，Attempt 和 operation 在同一事务提交，已提交操作只读回原 revision-1 candidate 并重新校验当前权限后签发 proof。首次持久化 Confirm 截止前，MUST 在同一事务复核本次 Worker proof、Control fence、部署权威、本地截止和数据库剩余时间；拒绝或过期不得留下截止。Worker 首次 finalize 以 `X-DLR-Claim-Confirm-Until-Ns` 固定原请求截止，重试和跨节点接管沿用同一值，截止提交是接受点，提交后不得因权威变化改判请求拒绝。任意节点不得重复创建 Attempt、用内存 entry 充当恢复依据或绕过原截止、取消和 fencing。
- 本地 child 与对端转发只可作为物理执行和资源优化，不是恢复权威。同节点重复 prepare 在消息已有 operation、旧响应已流完且没有 streaming/finalize 在途时，可先回收旧物理 child 并直接重放共享响应，不得再次执行业务 prepare；其他在途状态继续拒绝回收。子进程回收不得删除未结 operation；敏感 proposal、响应及 Claim/Cleanup token 仅以密文保存，旧 proof 不得绕过当前校验直接返回。并发 finalize 由数据库唯一约束串行裁决，原节点不可用不再使同一 Claim 无法恢复。

#### Scenario: 单节点在交接结果通道后丢失 Claim 成功响应
- **WHEN** 完成提交的同一 Worker 在原确认期限内使用同一 proposal 重试，原进程仍保留空闲的文件及结果通道
- **THEN** Control MUST 先核对原 proposal、实例、凭据和当前 proof，拒绝回收在途的输入和结果通道。只有确认旧进程已回收，才能在原截止内重新从共享 operation 验证当前权限、读回原 Attempt，并为该 Attempt 恢复文件和结果通道。不得重新分配 Attempt 或延长文件准备时间。

#### Scenario: Claim A、结果 stage B 与 finalize A 分阶段回收
- **WHEN** 双节点纯 JSON 请求依次在 A 完成 Claim、在 B 持久暂存结果，再由 A 接收 finalize
- **THEN** 双节点纯 JSON 模式中，Claim 已知持久提交后，原节点须在本阶段原有本地截止前确认自己的 child 实际退出并回收，再返回 Attempt proof。结果 stage 已持久化后也须在原截止内回收该阶段 child，再返回已签名 intent proof。任一节点在空闲且有额度的槽中为 finalize 启动新的有界 child，核对原 nonce、签名、正文 MAC、Worker/实例/generation、Attempt、持久 intent 和原证明有效期；新 child 不延长证明有效期。result 预热仅按需启动，空闲满五秒即回收，HA 启动不得无条件常驻。无效或迟到的 finalize 不关闭其他进程；回收未知保留占用与持久责任，不返回声称本阶段已完成的证明。默认单 Control 保留原通道及文件支持。

### Requirement: LB、管理入口和能力健康分别定界
LB SHALL 使用 `/api/health/ready` 判定节点能否承担数据库及身份相关请求，`/api/health/live` 单独报告进程活性。`/api/health` 保留聚合诊断并分别显示本节点、集群登记及功能状态。账户、管理 token、CSRF、来源与 Worker 的入口授权 MUST 沿用原规则；外部传入的私有路由或身份字段不得被当成可信上游。

#### Scenario: 同名本地卷与共享挂载替换
- **WHEN** 两节点配置相同路径甚至复制了相同 marker，或某节点的已验挂载/本次实例身份发生替换
- **THEN** 每类须分别验证部署、backend kind、namespace 及两端当前身份，使用本轮跨节点挑战/应答验证实际可见性、原子发布、fsync 和互斥后才采用。应用不得在空挂载自动生成可用证明；失败时拒绝本类共享操作并保留原占用，正常的其他能力仍按各自条件服务。

#### Scenario: Broker 或单项后端失效
- **WHEN** Broker 不可用，但数据库可提交且身份有效
- **THEN** 经真实 LB 的合法续租、纯 JSON 结果和 Receipt 读回可继续；新接收和 MQ 发布按各自条件拒绝。双节点分别判定 Managed Files、内置材料与 AI 临时附件；只有本类共享后端的部署身份、有效绑定和实际共享预检均通过时才开放其路径。 HA 新接收与发布使用最近成功的 Broker 活性观测，约每 5 秒探测，观测超过 10 秒视为不可用，已知故障立即关门；恢复须有新的成功观测和原能力条件。

#### Scenario: Worker 验证 Claim 证明后在 staging、构建或执行期间失去 AMQP 连接
- **WHEN** Worker 已收到 delivery 并验证原 Claim 证明，此时在已有 staging、受监督构建（包括 Go）或业务执行中发生 AMQP 连接中断，而数据库、HTTP 管理入口、身份与租约仍有效
- **THEN** Worker MUST 停止新领取，保留同一受监管 Attempt，分别遵守原准备与执行截止；无须等待 start_execution 返回，并允许合法 HTTP 续租、纯 JSON 结果和清理。连接丢失本身不取消业务；尚未验证 Claim 证明、真正停机、取消、失权及任何未知责任仍按原合同停止或对账。原 channel 的 delivery tag 不得在新 channel 确认。正常重连后每次重投须以当前投递及权威状态判定 ACK_NOOP，不得重复执行业务。

#### Scenario: 诊断与接管共用节点预算
- **WHEN** 两个位置分担启用订阅，节点收到新的连接诊断请求
- **THEN** 启用来源接收的双 Control 每节点固定为 owner 保留全部 16 个共享原生名额，当前启用数不足 16 时也不出借。在线原生诊断直接返回容量繁忙，不为名额裁决查询启用数或启动 SDK；既有工作实际结束后才释放占用。来源接管时限按对应协议另验。

#### Scenario: 数据库不可提交或长连接中断
- **WHEN** 数据库只读或不可用，或者客户端正在使用的 SSE/Assist 连接中断
- **THEN** 数据库不可提交的节点 ready 返回 503，新责任不能被报告为已接受。长连接中断对用户可见；查询或经用户发起的重试沿原权限进行，断连不自动重发 Provider 请求。

### Requirement: 后台职责有持久并发与接管合同
Scheduler、Outbox、Retry、Attempt/资源对账、配额audit、DLQ、T2/批次结算、retention、Worker 缓存/Adapter 清理和拓扑检查 SHALL 按职责使用可重领责任、唯一约束或带generation的单owner。MUST 不通过“部署只启动一份”保证HA；内存通知/游标丢失必须有有界持久扫描恢复。

#### Scenario: 扫描后进程退出或候选前缀长期受阻
- **WHEN** Scheduler、fixed/reserved Retry、Attempt 或 Reservation 扫描选择候选，进程在处理前退出，或部分候选暂时无法取得业务锁
- **THEN** 有界扫描继续访问后页并可绕回重查，领取方在原业务锁序内重检条件和 generation；计划点、有效派发、Attempt 及预留各自遵循原有唯一约束。发布租约和迟到 Confirm 不得使已被替代的责任复活。

#### Scenario: Worker 清理命令或对账在节点切换时仍未完成
- **WHEN** Control 在请求提交后退出，另一节点接办，随后旧 Worker 回执到达
- **THEN** 缓存与 Adapter 清理按原请求标识、实例和操作代次核对，未证实物理完成的责任保留，旧回执不能释放新操作或删除仍使用的缓存。

#### Scenario: 观察来源和预留的集群责任
- **WHEN** 运维查看双节点聚合健康
- **THEN** 报告缺少有效 owner 的来源数量、活动 owner 自最近续租的最长时间、过期 held 及已到对账时点的 reclaiming 数量；这些读数不授权释放物理占用。

#### Scenario: 集群拓扑观察迟到与 DLQ 消息重投
- **WHEN** A 已获得数据库发放的 30 秒观察代次，B 在更新代次完成后 A 才返回；或 DLQ 在事务提交后、Broker ACK 前中断
- **THEN** Broker I/O 在事务外进行，过时代次的成功或失效结果不能覆盖新代次，两节点独立活性探测继续；DLQ 以消息携带的发布尝试和实际投递/死亡事实区分事件，同一事实幂等结算，无法确认新事件或有效新租约时保留既有责任。

#### Scenario: 持锁节点崩溃
- **WHEN** A在上述职责的领取或提交窗口退出
- **THEN** B按对应锁/租约恢复责任；A恢复后不能凭旧owner继续有效写入，不重复产生业务责任或释放容量

#### Scenario: 本地完成通知丢失
- **WHEN** Attempt在A终态但T2/投影运行于B，进程内通知没有送达
- **THEN** 持久扫描继续推进，在既定负载/预算内收敛，不要求新增跨节点消息总线

### Requirement: 原生来源保持唯一有效 owner
Kafka、Kubernetes、RabbitMQ、RocketMQ SHALL 以数据库owner/generation/到期时间进行接管；旧owner不得新增责任或推进不安全checkpoint。来源确认 MUST 只对应已持久接管的安全前缀；租约失效不能视为旧SDK、连接、线程和本地缓冲已停止。

#### Scenario: 旧 owner 恢复并继续读源
- **WHEN** B接管后A恢复其SDK回调
- **THEN** A的新T1和checkpoint写入被拒绝并关闭旧连接，最多重复确认已提交安全位置；原生工作预算直到真实结束才归还

#### Scenario: 停用与接管竞争
- **WHEN** 管理员停用/reset来源与B获取lease同时发生
- **THEN** 原锁和generation决定唯一合法结果，不在停用后新增接收，不丢弃已接管责任或复用旧epoch

### Requirement: 各来源按自身恢复合同验收
来源恢复 SHALL 分别验证Kafka assignment/offset、RabbitMQ channel与ACK、RocketMQ receipt handle与确认、K8s resourceVersion及LIST/WATCH完整性；内部派发Broker HA不能替代外部来源恢复证据。来源不可用时 MUST 保留可解释等待/需同步事实。

#### Scenario: 原生来源提交与确认之间崩溃
- **WHEN** Kafka/RabbitMQ/RocketMQ的T1已提交而来源确认结果未知
- **THEN** 新owner从安全位置恢复，重投命中原责任，不提前确认未提交后继，也不把来源重连算作业务重试

#### Scenario: K8s 初始同步中断
- **WHEN** LIST/WATCH或同步完成链尚未完整时owner切换
- **THEN** 保留partial/失败及既有完成事实，按原合同重新同步，不向目标提供虚假的完整快照或清理资格

### Requirement: Worker 消息重投按当前授权、责任及原截止恢复
Control SHALL 在任何节点重放前重新认证运行凭据、实例 proof、generation 和业务凭据许可。父进程只读有界路由元数据，准入后才由受限 child 解密。先读已有 operation，再决定是否执行业务 prepare。

#### Scenario: 同一消息再次投递
- **WHEN** 先前暂缓、暂停消费、已提交 Attempt 或已结清的消息再次投递
- **THEN** 暂缓与暂停按当前条件重判；未结 Attempt 只恢复原责任；已结清按当前责任返回 ACK_NOOP。授权失效拒绝返回正文、token 或 proof。

#### Scenario: Claim 续租后仅剩部分请求时间
- **WHEN** Worker 持有效实例证明，在领取前两次刷新后仍不足完整的 20 秒窗口
- **THEN** Worker MUST 在锁内按实际时钟重算余量。扣除 15 秒后续预算后仍有正余量时，暂定请求最多使用该余量与原 5 秒请求上限中的较小值。接收预留、子进程启动、传输和校验消耗同一窗口。超时不得根据迟到的提案写入领取意图或提交 Attempt。刷新总次数不得超过三次，原签名时钟余量和证明截止保持不变。

#### Scenario: 首次放行 JSON 输入的 Python 或 JavaScript 业务时前驱证明剩余时间较短
- **WHEN** Worker 已确认 Attempt 启动，准备首次放行输入类型为 `input_source_type=json` 的 Python 或 JavaScript 业务。该任务不涉及文件、内置 wheel、业务凭据或依赖检查。当前实例和 Attempt 的签名证明均有效，且 Attempt 的保守剩余时间已进入结果交接的提前续租窗口
- **THEN** Worker 可在放行前沿原续租接口为同一 Attempt 取得最多两个直接后继证明。辅助进程准备前与首次放行前 MUST 共用这两次提前续租机会，两个检查点分别核对当前权威。每次 MUST 在当次前驱与实例的保守有效期限内验证后继，保留 5 秒安全余量。达到交接余量即可结束预热；合法短租约即使未达到该余量，仍可凭当前有效证明通过原放行检查。物理执行始终受当前两项证明及预热前确定的执行截止约束。失权、证明未知或收到强停时 MUST 拒绝放行业务，按原流程保留责任。

#### Scenario: 接管或提交后响应丢失
- **WHEN** 同一 Claim 或结果在分阶段处理时换节点或出现传输错误
- **THEN** 接管 child 在准入后完成有界完整性交接；在有效事务内复核 fence，独立观察原提交。持久保存各操作的原截止；所有恢复受其约束。已 stage 的结果沿原 intent 与租约 revision 重试 finalize，合法短租约仍可完成。单项操作超时仅结束该操作；时钟观测违反签名安全余量时旧会话失效并保留未结责任。

#### Scenario: 升级与责任记录退役
- **WHEN** 已有 0096 部署升级或既有清理流程回收关联数据
- **THEN** 沿历史转换链追加 0096 → 0097，保留历史回执并验证受限运行角色权限。仅在业务终态、物理清理已确认且满足保留策略时，在既有清理事务内先退役关联 operation；任何未结责任继续受保护。
