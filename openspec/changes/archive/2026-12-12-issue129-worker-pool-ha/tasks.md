# Tasks

本清单按原任务编号归纳已交付工作。0 至 0K 是固定节点的分阶段任务，1 至 17 是四波集成任务。阶段条目与集成条目有交集。各次验证只适用于对应版本，首败及未覆盖项见[设计与验收记录](design.md)。

## 0. 固定远程 Python Worker（[#231](https://github.com/john-ops-lab/DataLinkRuntime/pull/231)）

- [x] 0.1 盘点生产入口和迁移边界
- [x] 0.2 配置可信部署与持久 journal
- [x] 0.3 核对注册、激活和并发心跳
- [x] 0.4 在接收与 Claim 校验能力
- [x] 0.5 验证执行、结果、清理、结算和 ACK 顺序
- [x] 0.6 验证排空及同身份重启
- [x] 0.7 注入撤销和结果回执丢失
- [x] 0.8 验证接收、解析和结果进程的资源硬限
- [x] 0.9 核对跨节点执行与单机兼容
- [x] 0.10 核对预审范围和修正
- [x] 0.11 核对阶段交付与 CI

## 0B. 已提交结果恢复（[#232](https://github.com/john-ops-lab/DataLinkRuntime/pull/232)）

- [x] 0B.1 记录真实停止检查点
- [x] 0B.2 校验管理员恢复意图
- [x] 0B.3 按当前授权只读观察原结果
- [x] 0B.4 受控清理原对象
- [x] 0B.5 复核清理提交与重新绑定
- [x] 0B.6 按终结清单恢复本地清理
- [x] 0B.7 验证重新激活和旧投递确认
- [x] 0B.8 跨节点注入结果与清理回执丢失
- [x] 0B.9 核对文档和预审
- [x] 0B.10 核对合并与 CI

## 0C. 未提交结果的受控处置（[#233](https://github.com/john-ops-lab/DataLinkRuntime/pull/233)）

- [x] 0C.1 限定处置资格和终态
- [x] 0C.2 绑定恢复意图与幂等请求
- [x] 0C.3 独立验证处置和清理提交
- [x] 0C.4 按处置证明恢复本地结算
- [x] 0C.5 验证取消、对账与重试屏障
- [x] 0C.6 验证未提交结果的停机处置
- [x] 0C.7 验证处置中断和恢复
- [x] 0C.8 核对文档和预审
- [x] 0C.9 核对合并与 CI

## 0D. 受限运维界面（[#234](https://github.com/john-ops-lab/DataLinkRuntime/pull/234)）

- [x] 0D.1 提供管理员一致性视图
- [x] 0D.2 复核排空请求重放
- [x] 0D.3 分开显示在线与调度状态
- [x] 0D.4 支持显式排空和激活
- [x] 0D.5 显示未知结果原因
- [x] 0D.6 用实际浏览器核对操作和权限
- [x] 0D.7 核对阶段实现与交付

## 0E. 双固定节点并行（[#235](https://github.com/john-ops-lab/DataLinkRuntime/pull/235)）

- [x] 0E.1 界定单槽与双槽资源
- [x] 0E.2 按节点隔离 Claim 与结果通道
- [x] 0E.3 区分容量等待和提交未知
- [x] 0E.4 验证槽释放与实际进程回收
- [x] 0E.5 隔离两个节点的维护意图
- [x] 0E.6 核对数据库和消费并发
- [x] 0E.7 验证不同 Adapter 实际并行
- [x] 0E.8 核对文档和交付

## 0F. 停机更换镜像（[#236](https://github.com/john-ops-lab/DataLinkRuntime/pull/236)）

- [x] 0F.1 冻结发布对与排空条件
- [x] 0F.2 持久保存转换回执
- [x] 0F.3 在独占维护事务中应用转换
- [x] 0F.4 独立读回并核实当前权威
- [x] 0F.5 编写停写、转换和恢复步骤
- [x] 0F.6 验证冲突与中断重入
- [x] 0F.7 演练原库原卷升级
- [x] 0F.8 核对发布候选与交付

## 0G. 受限 JavaScript（[#237](https://github.com/john-ops-lab/DataLinkRuntime/pull/237)）

- [x] 0G.1 按本机预检报告能力
- [x] 0G.2 在接受和 Claim 前复查资格
- [x] 0G.3 保持原有界载荷与启动过程
- [x] 0G.4 复用监管、清理和确认顺序
- [x] 0G.5 适配检查点与恢复条件
- [x] 0G.6 增加 F 到 G 发布对
- [x] 0G.7 核对部署说明及升级约束
- [x] 0G.8 验证两种语言执行与升级
- [x] 0G.9 核对阶段交付

## 0H. 业务凭据（[#238](https://github.com/john-ops-lab/DataLinkRuntime/pull/238)）

- [x] 0H.1 冻结凭据引用和目标许可
- [x] 0H.2 按当前节点报告能力
- [x] 0H.3 在两阶段 Claim 中复核许可
- [x] 0H.4 限制解密和注入范围
- [x] 0H.5 验证结果净化和摘要
- [x] 0H.6 增加 G 到 H 发布对
- [x] 0H.7 更新凭据和升级说明
- [x] 0H.8 演练升级和绑定任务
- [x] 0H.9 核对阶段交付

## 0I. 托管文件（[#239](https://github.com/john-ops-lab/DataLinkRuntime/pull/239)）

- [x] 0I.1 界定文件输入能力与预算
- [x] 0I.2 校验下载授权和截止
- [x] 0I.3 复用现有接收与执行资源
- [x] 0I.4 核对文件清理和未知责任
- [x] 0I.5 增加 H 到 I 发布对
- [x] 0I.6 验证流竞争、摘要与真实停止
- [x] 0I.7 更新输入和升级说明
- [x] 0I.8 演练原卷升级及文件执行
- [x] 0I.9 核对阶段交付

## 0J. HTTP 运行凭据（[#240](https://github.com/john-ops-lab/DataLinkRuntime/pull/240)）

- [x] 0J.1 界定管理员操作和读回
- [x] 0J.2 保存凭据操作回执
- [x] 0J.3 实现轮换和撤销
- [x] 0J.4 限制原文仅首次交付及安全安装
- [x] 0J.5 增加 I 到 J 发布对
- [x] 0J.6 验证冲突、权限和中断
- [x] 0J.7 更新身份与升级说明
- [x] 0J.8 演练轮换、撤销及另一节点隔离
- [x] 0J.9 核对阶段交付

## 0K. AMQP 账户换代（[#241](https://github.com/john-ops-lab/DataLinkRuntime/pull/241)）

- [x] 0K.1 确认原队列、节点和账户边界
- [x] 0K.2 记录停机换代步骤
- [x] 0K.3 验证旧登录失效及最小权限
- [x] 0K.4 按节点核对目标效果和 ACK
- [x] 0K.5 核对交付和检验范围

## 1. 稳定身份（[#241](https://github.com/john-ops-lab/DataLinkRuntime/pull/241)）

- [x] 1.1 保留旧 Worker 和绑定
- [x] 1.2 一次性登记、注册与租约证明
- [x] 1.3 验证独立撤销和有界轮换
- [x] 1.4 核对环境能力和时钟偏差
- [x] 1.5 归档身份接口和迁移边界

## 2. 协议与归属（[#241](https://github.com/john-ops-lab/DataLinkRuntime/pull/241)）

- [x] 2.1 核对协议 4 与派发版本
- [x] 2.2 绑定实例、Attempt 和 fence
- [x] 2.3 核验文件、依赖、缓存与目录清理权限
- [x] 2.4 保护 journal 和历史清理
- [x] 2.5 限制模式 A 的 v3 迁移窗口
- [x] 2.6 验证领取预算、真实内存和未知提交

## 3. 维护与远程运行（[#241](https://github.com/john-ops-lab/DataLinkRuntime/pull/241)）

- [x] 3.1 分离心跳、排空、强停和调度恢复
- [x] 3.2 展示身份、能力及排空阻塞
- [x] 3.3 核对独立安装、持久卷和启动预检
- [x] 3.4 验证账户与 TLS 隔离
- [x] 3.5 在独立 Linux 节点运行代表性工具链
- [x] 3.6 记录单机和分离部署边界

## 4. Pool 路由（[#242](https://github.com/john-ops-lab/DataLinkRuntime/pull/242)）

- [x] 4.1 管理规则版本、成员与环境
- [x] 4.2 保证 fixed 和 pool 互斥及旧字段兼容
- [x] 4.3 冻结激活、执行、批次及重试快照
- [x] 4.4 区分各类 Replay 来源
- [x] 4.5 核对界面、复制和导入后重绑
- [x] 4.6 验证旧客户端与未知环境

## 5. 派发前预留（[#243](https://github.com/john-ops-lab/DataLinkRuntime/pull/243)、[#244](https://github.com/john-ops-lab/DataLinkRuntime/pull/244)）

- [x] 5.1 记录容量与预留状态
- [x] 5.2 验证并发锁序和最后一份容量
- [x] 5.3 为等待选址的 Outbox 计费
- [x] 5.4 核对单代目标、领取和迟到确认
- [x] 5.5 演练排空、对账与预留切换

## 6. 等待与恢复（[#244](https://github.com/john-ops-lab/DataLinkRuntime/pull/244)）

- [x] 6.1 限制等待与选址次数
- [x] 6.2 核对准备失败、退避和隔离
- [x] 6.3 验证租约过期、失联及原占用处理
- [x] 6.4 验证队首轮转和恢复扫描
- [x] 6.5 核对等待与容量诊断
- [x] 6.6 演练扩容及 Claim 前后转移

## 7. 双 Control（[#245](https://github.com/john-ops-lab/DataLinkRuntime/pull/245)）

- [x] 7.1 注册进程并校验部署一致性
- [x] 7.2 区分活性、就绪与功能健康
- [x] 7.3 核验入口权限及长连接中断
- [x] 7.4 核对 LB 与节点诊断

## 8. 集群接入预算（[#245](https://github.com/john-ops-lab/DataLinkRuntime/pull/245)）

- [x] 8.1 并发校验第 17 个订阅与集群配额
- [x] 8.2 保留单节点接管余量
- [x] 8.3 验证远程数据库容量来源
- [x] 8.4 演练指纹切换和观测失效

## 9. 后台接管（[#246](https://github.com/john-ops-lab/DataLinkRuntime/pull/246)）

- [x] 9.1 核对计划、重试和资源扫描
- [x] 9.2 验证通知丢失后的持久恢复
- [x] 9.3 验证配额、拓扑和死信接管
- [x] 9.4 核对缓存及目录清理请求归属
- [x] 9.5 更新诊断与告警说明

## 10. 来源与批次（[#246](https://github.com/john-ops-lab/DataLinkRuntime/pull/246)）

- [x] 10.1 校验租约、代次和停用竞争
- [x] 10.2 验证 Kafka 分配和 offset
- [x] 10.3 验证 RabbitMQ 和 RocketMQ 的确认窗口
- [x] 10.4 恢复 Kubernetes LIST/WATCH 并保留完整性事实
- [x] 10.5 跨节点接收和读回 HTTP 请求
- [x] 10.6 维持节点内工作上限与持久次序
- [x] 10.7 对账批次部分结果、取消和补处理

## 11. 托管文件共享（[#247](https://github.com/john-ops-lab/DataLinkRuntime/pull/247)）

- [x] 11.1 核验后端命名空间
- [x] 11.2 保护跨节点下载和删除
- [x] 11.3 验证 GC 接管与实际占用
- [x] 11.4 演练逐对象迁移和中断恢复

## 12. 内置依赖材料（[#247](https://github.com/john-ops-lab/DataLinkRuntime/pull/247)）

- [x] 12.1 独立校验材料命名空间
- [x] 12.2 核对上传预留、锁与发布
- [x] 12.3 接管材料扫描和对账
- [x] 12.4 验证迁移中断与回退边界

## 13. 临时附件（[#247](https://github.com/john-ops-lab/DataLinkRuntime/pull/247)）

- [x] 13.1 限制临时元数据和授权范围
- [x] 13.2 保持关闭及过期事实
- [x] 13.3 验证解析租约和子进程停止
- [x] 13.4 核对集群配额与清理
- [x] 13.5 核对浏览器重试和跨节点可见性

## 14. 双节点集成（[#247](https://github.com/john-ops-lab/DataLinkRuntime/pull/247)）

- [x] 14.1 核对三类文件与共享预检
- [x] 14.2 验证 16 份来源接管及恢复余量
- [x] 14.3 逐项核对来源、文件与集群诊断

## 15. RabbitMQ 高可用（[#248](https://github.com/john-ops-lab/DataLinkRuntime/pull/248)）

- [x] 15.1 记录三节点部署及共用物理资源
- [x] 15.2 核验工作队列和死信队列多数派
- [x] 15.3 注入节点退出、分区和确认丢失
- [x] 15.4 核对管理入口、轮换与告警

## 16. 外部基础设施（[#249](https://github.com/john-ops-lab/DataLinkRuntime/pull/249)）

- [x] 16.1 确认同步持久性、候选资格和旧主隔离
- [x] 16.2 验证 HTTP、来源确认和未知提交三个切换窗口
- [x] 16.3 演练独立代理及存储故障并标明共损范围
- [x] 16.4 记录模式 C 依赖与恢复步骤

## 17. 升级与端到端验收（[#250](https://github.com/john-ops-lab/DataLinkRuntime/pull/250)、[#251](https://github.com/john-ops-lab/DataLinkRuntime/pull/251)）

- [x] 17.1 从含历史责任的备份升级并逐项核验
- [x] 17.2 按 D13 同轮核对批次与普通消息的恢复
- [x] 17.3 按实际版本核对各波验收、审查、CI 和未覆盖范围
