# Proposal

## Why

[Issue #129](https://github.com/john-ops-lab/DataLinkRuntime/issues/129) 要让适配器在多台服务器上分担执行资源，并让已接收的事件和任务在单个节点退出后仍可查、可接管、可对账。单机部署仍需保留，固定节点任务不能因增加 Worker 而被隐式迁走。

## What Changes

- 将 Worker 稳定身份、当前运行实例及管理员调度意图分开。远程节点主动连接服务端，独立完成宿主隔离、容量及工具链预检。
- 允许按固定节点或 Pool 冻结路由。Control 选择兼容目标，用数据库预留资源，再通过该节点的队列派发。
- 两个 Control 使用同一套持久责任和权限检查。来源租约、接收配额、文件与清理任务分别支持接管。
- 核对 RabbitMQ 多数派、数据库已确认事务保全、入口和存储故障范围。按原业务身份验证部分提交、重复派发和跨节点结果读回。

## Capabilities

### New Capabilities

- `worker-identity-lifecycle` 规定实例、凭据、证明与维护。
- `worker-pool-routing` 规定固定节点、Pool 规则与快照来源。
- `worker-resource-reservations` 规定选址、预留、等待、释放与失联恢复。
- `control-ha` 规定多实例请求、后台职责与来源接管。
- `cluster-ingress-capacity` 区分节点预算和集群额度。
- `builtin-material-ha` 规定依赖材料的共享权限及生命周期。
- `ha-deployment` 规定部署前提、升级及故障验收。

### Modified Capabilities

- `worker-input-protocol` 核对版本、领取、输入及清理授权。
- `event-subscription-management` 和 `event-delivery` 保留激活快照、事件次序与重试来源。
- `durable-http-ingress` 和 `business-event-batch` 定义跨节点接收、计费和成员结算。
- `managed-input-lifecycle` 和 `ai-attachment-lifecycle` 分别管理持久文件和临时引用。

## Impact

此归档记录从 v0.8.0 到 #251 分批交付的能力。固定节点的分阶段限制及旧版发布对另见[固定 Worker 规格](../../../specs/remote-fixed-python-worker/spec.md)。变更涉及服务端、Worker、管理界面和原库升级。存量身份、预留、文件引用及未完成的消息在升级时须保留。产生新格式责任后，旧二进制和旧备份不能直接覆盖现有部署。

基础范围保留每个 Adapter 一个有效活动 Attempt、原队列和至少一次投递。单 Adapter 多 Slot、跨地域双活、通用异构调度以及外部目标恰好一次写入均不在本次承诺内。
