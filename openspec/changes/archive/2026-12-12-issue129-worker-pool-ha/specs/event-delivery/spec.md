# Spec Delta

## MODIFIED Requirements

### Requirement: 待处理转执行具有原子责任交接
每条可派发责任 SHALL 在同一事务中完成 Execution、Admission、已计费的 Outbox 派发意图与事件关联并退出 pending 占用。失败或重启 MUST 保留原责任；重复调度不得创建多条同一 Delivery 的 Execution。新缓冲 MUST 不绕过既有执行容量限制。

#### Scenario: 执行入口暂不可用
- **WHEN** RabbitMQ readiness 或 Execution Admission 拒绝新派发
- **THEN** 原 pending 保留、调度有界退避，来源接收受自身额度控制

#### Scenario: 执行创建事务中断
- **WHEN** Execution 写入后而统一 commit 前失败
- **THEN** Execution、Outbox、计数与关联全部回滚，恢复后至多成功交接一次

#### Scenario: 两个 Control 竞争派发同一 Delivery
- **WHEN** 两节点同时尝试交接，目标 Pool 暂时没有可用容量
- **THEN** 至多一份 Execution、Admission 和 Outbox 关联提交。尚未选址的意图保留原快照和计费，不发布无目标消息，不创建 Attempt。

### Requirement: 人工重处理创建可追踪新责任
replay SHALL 仅为来源合同仍允许执行的责任创建保留原事件与原执行关系的新 Delivery/Execution，按请求 ID 幂等并经过容量检查。已专用放弃，或已成功确认且批次已闭合的 K8s completed MUST 拒绝任何新的原/repair/current-config 补处理；旧请求只可幂等读回原责任。重新全量对账 SHALL 使用新完整批次，不重开旧清理资格或预留。尚未确认完成的失败链和普通对象/WATCH历史补处理仍按原合同处理。默认使用原输入、Revision、固定节点或原 Pool 规则和凭据引用；更换为当前配置 MUST 显式选择且只在停用、无其他未完责任时允许。显式 repair 下可在后续 pending 保留时仅指定修复 Revision，仍须满足受限修复合同。

#### Scenario: 重复提交补处理请求
- **WHEN** 同一 request_id 被重复提交
- **THEN** 返回同一补处理责任，不创建额外执行，也不修改原终态

#### Scenario: 原版本不可用
- **WHEN** 默认 replay 依赖的版本、固定节点身份、原路由规则或原内容缺失
- **THEN** 返回明确不可重放原因，不静默使用当前版本或不完整输入

#### Scenario: 重放已被后续越过的历史记录
- **WHEN** 用户重放来源合同仍允许补处理的已完成或已跳过、且已有后续业务的旧事件
- **THEN** 必须先停用排空，记录带外修复，不回退来源位置或承诺原业务顺序

#### Scenario: 已成功闭合的完成控制再次补处理
- **WHEN** completed 已成功确认且批次闭合，随后提交新的原/repair/current-config replay
- **THEN** 拒绝且不新增责任、执行或审计；原请求先按当前权限和完整原参数只读回原 Delivery，合法配置升版或 featureoff 不阻断该幂等读回；重新对账使用新完整批次

## ADDED Requirements

### Requirement: 补处理保持路由来源与首批接收边界
事件 Replay SHALL 默认采用原输入、Revision、路由、环境资源及凭据引用。current-config 须显式选择且已停用、无其他未完责任；repair 仅使用合法修复 Revision 并保留原路由。单条及批次 T2 MUST 取原 Activation 快照。仅在持久选址模式为 reserved 且原准入条件满足时允许新 Pool 责任。

#### Scenario: 幂等读回与新补处理
- **WHEN** 已有请求重送或用户针对同一历史事件发起新的补处理
- **THEN** 按原权限与请求标识读回已有责任；新请求按所选来源检查路由及原失败屏障，已专用放弃或已闭合的成功 K8s completed 拒绝新补处理，原 Delivery 保留

### Requirement: 多节点恢复不越过来源顺序和失败屏障
跨Control/Worker恢复 SHALL 保留源身份、epoch、首次输入、来源安全位置及原Delivery链；partition_serial、scope_serial、receipt_serial和完成确认屏障仍然有效。MUST 不通过换Pool、重新创建初始责任、跳过失败或清理旧记录来获得进展。

#### Scenario: 失败前序留在旧节点
- **WHEN** A失效时前序Delivery失败或结果未知，B接管且后继仍pending
- **THEN** B保留原阻塞并按原Retry/Replay/显式处置恢复；不能让后继越过，也不阻塞无关可运行分片

#### Scenario: 已确认接管但没有 Execution
- **WHEN** T1已提交而T2尚未发生时A退出
- **THEN** B从持久Receipt/Delivery继续原责任，不依赖A内存或原请求连接，不重复来源确认对应的初始处理身份
