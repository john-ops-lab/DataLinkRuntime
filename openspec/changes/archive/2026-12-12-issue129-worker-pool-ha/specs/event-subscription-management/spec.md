# Spec Delta

## MODIFIED Requirements

### Requirement: 配置和激活版本明确
影响运行的配置写入 SHALL 使用 expected config version；启用时 SHALL 固定当时的 Adapter Revision、fixed 或 pool 路由、规则版本、环境要求与凭据绑定引用。启用或排空期间 MUST 禁止影响运行的普通保存，名称、描述和本规格定义的受限代码修复除外；凭据真值不属于版本快照。

#### Scenario: 旧页面提交
- **WHEN** 用户以过期版本修改订阅
- **THEN** 返回 `subscription_config_conflict`，当前配置、游标和任务不变

#### Scenario: 重新启用使用新代码
- **WHEN** 订阅停用排空后保存新代码并重新启用
- **THEN** 新接收使用新激活版本，已有历史事件及其默认补处理保留原输入和版本

#### Scenario: 已成功闭合完成链的管理入口
- **WHEN** 对成功确认且已闭合的 K8s completed 提交新的原/repair/current-config replay
- **THEN** 拒绝并引导显式新完整批次，不重开旧完成责任；同一原请求仍按当前 ACL 和完整原参数先只读回原 Delivery，再对新请求校验当前版本/资格，合法配置升版或 featureoff 不阻断旧请求读回；普通对象/WATCH 历史补处理规则不变

### Requirement: 带积压的失败事件可受限修复
订阅停用且进入显式 repair 状态后，系统 SHALL 暂停新派发并等待已有非终态执行收敛，再允许保存仅改变代码/依赖的不可变修复 Revision。该版本只可被明确选择用于阻塞事件的新补处理，MUST 不改原激活、原执行或后续 pending 引用，也不得改变原路由、环境和资源要求、输入、凭据和来源配置。

#### Scenario: 代码缺陷阻塞大量后续事件
- **WHEN** 前项因代码错误失败且后续 pending 尚未排空
- **THEN** 操作员可停用进入 repair、保存并选择修复 Revision 补处理前项；成功后恢复排空，无需先跳过原事件

### Requirement: 人工完成结账不隐式修改来源或其他责任
专用放弃 SHALL 仅解除completion屏障，重算并保留其他普通失败/active屏障及原repair入口，让旧WATCH按持久原序排空；MUST不自动enable或新LIST，不变更旧 activation、配置、epoch、冻结路由、凭据或 Saved Input。旧责任全结清后才可沿已有配置路径调整收紧限额并显式启用新批；不得新增带积压限额API或恢复信用替代本处置。

#### Scenario: 完成放弃后仍有普通失败
- **WHEN** 完成责任已放弃而旧成员/WATCH仍有失败或pending
- **THEN** 运行锁与普通失败repair入口保留，来源保持停用；逐项结清后才解除运行锁并允许用户显式启用新批

### Requirement: 创建和来源配置不自动开启接收
新建流程 SHALL 沿用原入口、模板入口、名称和语言选择，允许选择事件触发并为新建适配器配置已通过交付门槛的 Kafka/Kubernetes/RabbitMQ/RocketMQ/HTTP 来源。界面 MUST 不另要求订阅名称，不增加持久 Adapter 类型或运行枚举。取消来源配置 SHALL 保留已创建适配器且不启动接收。来源保存、代码保存、连接或配置校验与明确开启 SHALL 独立；校验 MUST 不执行业务，首次开启仍校验已保存代码、路由、配置与原运行锁，冻结环境要求。reserved 模式在选址和 Claim 时核对实际节点资格，启用 Pool 订阅无需已有空闲的合格成员。

#### Scenario: 创建后取消来源配置
- **WHEN** 用户创建事件触发适配器后取消配置来源
- **THEN** 已创建适配器仍可编辑和继续配置，没有启用订阅、监听或自动业务执行

#### Scenario: 首次起点和必填高级字段
- **WHEN** 用户配置 Kafka 首次范围但未明确选择起点，或高级区仍有无效必填字段
- **THEN** 表单阻止保存，展开并聚焦对应项；不会静默选择历史/最新起点，也不通过隐藏字段漏掉认证校验

#### Scenario: 配置被动 HTTP 来源
- **WHEN** 用户在适配器运行设置选择已交付的 HTTP 来源并校验路由/凭据配置
- **THEN** 不启动模拟消息或业务执行，不把它包装成 MQ 连接测试；保存与开启分别操作，顶部仍无独立事件订阅菜单

### Requirement: 被动接收沿用激活所有权和停用责任
HTTP 来源 SHALL 使用有效激活及所有权进行接管，停用/配置切换的事务边界与旧来源一致。旧 owner、功能开关、激活失效或容量等待 MUST NOT 新增消息坏记录；来源配置与凭据引用的修改继续受运行锁约束，不能使旧消息改用新版本或新路由。Pool 只能在原约束内选择实际节点。

#### Scenario: 在途 HTTP 请求遇到停用或 owner 变化
- **WHEN** 请求已读入但接管前所有权或启用状态变化
- **THEN** 未提交请求明确拒绝且不记为消息损坏；已提交责任可查询并继续排空，不需要 reset 才能恢复

## ADDED Requirements

### Requirement: 停止态路由配置与激活
停止态保存运行绑定 SHALL 受原权限和期望版本保护。已启用或排空时继续执行原运行锁。服务端 MUST 在建立新激活前核对持久选址模式。fixed 模式拒绝 Pool，paused 暂停新接受，reserved 模式核对原有启用条件和路由资格。有效激活冻结当时的运行绑定、环境和凭据引用。

#### Scenario: 保存 Pool 草稿后请求启用订阅
- **WHEN** 选址仍处于 fixed 模式，用户显式请求开启采用 Pool 草稿的订阅
- **THEN** 显示拒绝原因，草稿保留，未创建 Activation 或开始来源接收

#### Scenario: 激活后变更 Pool 规则
- **WHEN** reserved 模式已接受订阅事件，管理员随后发布新的规则版本
- **THEN** 原 Activation 继续使用原规则版本。新增成员须满足原规则及当前授权，移除成员或撤销权限会影响后续资格判断。

### Requirement: 跨节点被动接收校验共享有效 generation
HTTP接收 SHALL 由任一合格Control在原事务锁内验证当前Activation、有效SubscriptionLease及generation后提交；接收节点身份与lease owner分别记录，MUST 不冒充owner或通过请求隐式续租。无有效lease时新接收按原503处理，既有记录的合法读回不依赖owner存活。

#### Scenario: 非 owner 节点接收
- **WHEN** A持有有效HTTP被动lease，合法POST落到B
- **THEN** B验证共享generation并原子提交，责任可由任意合格Control继续处理；接收不依赖粘性会话

#### Scenario: owner 到期与在途请求竞争
- **WHEN** B的请求在T1前发现generation变更或原lease已过期
- **THEN** 未提交请求明确拒绝，不记为坏消息；已提交责任保持且可跨节点读回
