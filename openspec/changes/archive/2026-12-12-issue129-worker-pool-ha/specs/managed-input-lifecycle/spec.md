# Spec Delta

## MODIFIED Requirements

### Requirement: Managed Input 设置具有单一权威来源
系统 SHALL 以数据库单例和管理员 API 管理默认保留期、单文件/Adapter/平台配额、手动删除许可、自定义保留上限、磁盘低水位和 STAGED TTL；所有值 MUST 非空、有界，只有管理员可写。ArtifactStore 根路径、feature flag、后台任务间隔和 Worker 协议/清理超时 MUST 仅由部署环境变量提供。 部署提供 local/shared_posix、命名空间和根路径；数据库持久绑定决定当前可读写的后端与代次，变更本机环境配置不能切换该权威。

#### Scenario: 管理员读取策略与用量
- **WHEN** 管理员调用 `GET /api/system/managed-input-settings`
- **THEN** 响应返回规范化设置、平台与 Adapter 用量、配置上限及 `over_quota`，且不返回部署路径或 Token

#### Scenario: 非管理员修改设置
- **WHEN** 非管理员调用设置更新 API
- **THEN** 系统拒绝请求且现有策略不变

#### Scenario: 降低配额低于现有用量
- **WHEN** 管理员把平台或 Adapter 配额降到当前实际占用以下
- **THEN** 现有文件与 Execution 保持可读，范围进入可观测 `over_quota`，新增上传和替换被拒绝，减少占用的删除与 GC 继续允许

### Requirement: ArtifactStore 保证受控、原子且不可猜测的对象路径
LocalFileArtifactStore SHALL 使用随机不透明 `storage_key`，原始文件名不得参与真实路径；`.part` 与最终对象 MUST 位于同一支持原子 rename 的文件系统，并防御路径穿越与符号链接。 shared_posix 沿用相同的受控对象键、原子发布、锁与持久化要求，并须通过独立跨宿主预检。

#### Scenario: 上传成功顺序
- **WHEN** 流式大小与 SHA-256 校验成功
- **THEN** 系统先原子 rename `.part` 为最终随机对象，再允许数据库 Artifact 成为 `STAGED`

#### Scenario: 数据库提交失败
- **WHEN** Blob 已 rename 且受锁状态明确证明 `STAGED` 事务未提交
- **THEN** 补偿流程幂等删除该随机对象，低频审计只治理超过安全宽限且无 Artifact/删除任务记录的对象

#### Scenario: 数据库提交结果不确定
- **WHEN** Blob 已 rename 但补偿流程无法从数据库取得权威终态
- **THEN** 补偿不得删除正式对象；可安全删除的 `.part` 与正式对象分开处理，遗留随机对象由后续 TTL/orphan audit 审计收敛

#### Scenario: 原始文件名攻击
- **WHEN** 文件名包含 `..`、路径分隔符、大小写混淆或 Unicode 等价序列
- **THEN** 存储路径仍只由随机 key 决定，展示名按 Unicode NFC 与大小写折叠参与当前集合冲突检查

## ADDED Requirements

### Requirement: I接受复用有界冻结文件与原Lease
W1-I SHALL 仅在限定单Control/固定Worker路径冻结1–4个文件，允许0字节，单项≤1MiB、合计≤4MiB，并受原平台配额、Claim wire和完整staging预算约束；不得更改全平台上传上限。MUST 在新接受、schedule启用/触发、dispatch及两阶段Claim复核目标managed_files_v1、metadata/size/hash/ordinal和Lease/原快照，不新增解析器、URL/宿主路径/共享卷输入。

#### Scenario: 接受后替换当前Adapter文件
- **WHEN** 当前选择发生变化或旧对象进入待删
- **THEN** 已接受Execution仍使用原Lease和冻结元数据；不能替换最新文件，内容不可用保留真实责任并失败/阻断，新超限或不合格目标零新增Execution/Admission/Outbox/Lease

### Requirement: 本地对象读写删除使用稳定有界互斥
LocalFileArtifactStore SHALL 在受信root下保留至多256个稳定0600条带锁文件，以storage_key固定SHA-256首字节选择。MUST 在对象open前持共享非阻塞flock直至实际fd关闭，commit/delete/quarantine取独占非阻塞锁；验证锁目录/条目身份，锁文件不随对象删除，不得unlink/替换锁namespace“解锁”。所有GC/手动/retention/detached删除沿原机制保留busy待办与charge，只有实际删除成功后才结账；关闭未知不释放读保护，不据此声明shared_posix或多Control。

#### Scenario: reader与GC删除或原子发布竞争
- **WHEN** reader实际fd仍开着，或共享条带发生冲突
- **THEN** writer稳定返回暂不可用并保留原对象/待办/charge和退避，不在DB事务内等待；最后reader实际关闭后才允许取独占锁删除/发布，不把Lease消失当作IO终止

### Requirement: 共享读取与删除跨 Control 互斥
任一合格Control SHALL 按数据库Artifact/Lease/Hold和当前请求授权读取同一不可变文件。活跃流式读取及上传发布 MUST 受跨节点引用/文件互斥保护，GC在删除前重检；数据库租约失效不能单独证明文件工作已结束。Worker只经Control获取内容，不依赖本地路径。

#### Scenario: A 上传 B 为远程 Worker 提供下载
- **WHEN** A完成上传绑定，合法Worker Claim后从B下载
- **THEN** 内容size/hash及ordinal保持一致，B执行同样身份/Claim/Lease检查，不暴露storage key或共享存储权限

#### Scenario: B 正在读取 A 发起 GC
- **WHEN** TTL/删除扫描与跨节点流式读取并发
- **THEN** 引用和互斥保护使合法读取完整完成，GC不能删除活动Lease/Hold或仍在读的对象，账本仅在真实删除后释放

### Requirement: 共享后端故障保留文件与容量责任
存储不可达、上传/删除IO未结束或数据库提交结果不明时，系统 MUST 保留不确定对象和相应charge/恢复责任，拒绝依赖不可用后端的新操作；不能把IO超时、取消等待或缺少本机文件当作全局对象不存在。

#### Scenario: A 在发布后失联 B 对账
- **WHEN** A已原子发布文件但数据库提交未知，B开始恢复
- **THEN** B先核对权威Artifact、删除任务及共享对象；无法证明可删除则保留，原Lease和容量不被提前释放

### Requirement: 共享迁移逐对象校验且不破坏旧引用
local到shared_posix迁移 SHALL 停止相关写入、收敛在途工作、逐对象验证size/hash并切换数据库后端标识，支持中断续传并保留回退副本。已有InputArtifact Lease、Dead-letter Hold及Replay MUST 仍能定位原内容；未完成迁移不得宣称完整文件HA。

#### Scenario: 迁移中断后继续
- **WHEN** 部分对象已复制而切换尚未完成
- **THEN** 旧后端继续作为权威，按清单校验并续传，不靠目录复制完成标记跳过缺项，不清空旧Lease/Hold


#### Scenario: 切换后有新写入
- **WHEN** 原命名空间副本仍存在，但目标命名空间已接受新对象或引用
- **THEN** 只有在目标新增写入已反向补齐并核验后才可切回；原代次写者不能发布或结算新责任。

#### Scenario: 普通 Worker 从另一 Control 下载冻结文件
- **WHEN** 受权 Worker 的下载请求落到另一节点且数据可读
- **THEN** 接收节点在有界传输内重新验证实例、Attempt、原证明和冻结对象的 size/hash/ordinal 与 Lease，持有读保护直到真实 fd/I/O 结束；节点失联不提前释放预算。
