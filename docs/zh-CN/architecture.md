# DLR（DataLinkRuntime）总体架构

> 本文以默认单机 Compose 部署为起点。v0.9.0 增加[跨主机 Worker 和池路由](worker-pool-routing.md)，以及独立配置的[双 Control 与基础设施高可用](releases/v0.9.0.md)。下文的固定节点和 ACK 顺序以默认 v3 为例。

## 1. 组件总览

```text
┌──────────────┐  HTTP/JSON + SSE  ┌─────────────────────────────┐
│ web (React)  │ ─────────────────► │ control (FastAPI)           │
└──────────────┘                    │ API / Schedule / Webhook    │
                                    └──────┬──────────────┬───────┘
                              transaction │              │ bounded publish
                                    ┌──────▼──────┐ ┌────▼──────────────┐
                                    │ PostgreSQL  │ │ RabbitMQ 4.3      │
                                    │ 业务权威    │ │ Quorum Queue      │
                                    └──────▲──────┘ └────┬──────────────┘
                                           │ Claim/renew │ dispatch
                                    ┌──────┴─────────────▼──────────────┐
                                    │ worker (Python/Node.js/JVM/Go)   │
                                    └───────────────────────────────────┘
```

| 组件 | 职责 | 运行用户代码 |
|------|------|--------------|
| web | Adapter Catalog、Template Gallery、Workbench、Monaco、运行控制、实时日志与历史 | 否 |
| control | API、模板静态目录与实例化、事务门禁、调度、Webhook 路由、日志 SSE、AI Provider 薄适配 | 否 |
| postgres | Adapter、Execution、Admission、Outbox、Attempt、Slot、Lease 与审计权威 | 否 |
| rabbitmq | 有界 dispatch、延迟重试与 Infrastructure DLQ；单节点非 HA | 否 |
| worker | 消费 dispatch、向 Control Claim、准备依赖、Sandbox 执行与增量上报 | 是 |

Worker 只主动连接 RabbitMQ 与 Control；Control 不反向连接 Worker。所有触发方式都在
Worker 执行用户代码，Worker 不直接访问 PostgreSQL。

## 2. 认证与敏感数据

| 通道 | 凭据 |
|------|------|
| 管理员 Web/API → Control | `DLR_ADMIN_TOKEN` |
| Worker → Control | `DLR_WORKER_TOKEN` |
| 外部系统 → Webhook | Adapter 绑定的 token Credential |

Credential 使用部署级 `DLR_MASTER_KEY` 派生的 Fernet key 加密。浏览器只获得 Credential 元数据；Control 仅在 claim、Webhook 校验或 AI Provider 请求的必要时刻解密。明文不落库、不进入普通日志。

## 3. 当前领域模型

### 3.1 Adapter

关键字段：

| 字段 | 当前语义 |
|------|----------|
| `id / name / description` | 基本信息；运行中仍允许修改 name / description |
| `language` | `python / javascript / java`，创建后不可变 |
| `adapter_type` | `task / webhook` |
| `run_mode` | Task 的 `manual / schedule`；Webhook 不使用 |
| `latest_version_id` | 最新已保存不可变 Revision |
| `runtime_worker_id` | 固定路由的节点 ID。池路由返回 null，实际节点见 Attempt |
| `template_scenario_slug / template_version` | 历史兼容字段；新复制的 Adapter 两项均为空 |
| `archived_at` | 内部软删除标记；当前 Web UI 只展示活跃 Adapter |

API 响应附带 `runtime_locked` 与 `running_execution_id`，供 Web 直接展示权威运行锁和当前 Execution，不使用浏览器时间或本地推断替代服务端事实。

### 3.2 AdapterVersion / Revision

每次保存创建一条不可变记录：`code / requirements / runtime_config / seq / created_at`，并更新 `latest_version_id`。用户界面只提供“保存”；M5.5.9 起 Revision 序号不再向普通用户展示（Header 收敛，底层审计事实不变）。

运行入口始终绑定创建 Execution 当时的 `latest_version_id`，因此之后再次保存不会改变已经在运行的 Execution。

### 3.3 Execution

| 字段 | 语义 |
|------|------|
| `adapter_id / version_id` | 固定 Adapter 与 Revision |
| `worker_id / target_worker_id` | 实际领取节点 / 指定运行节点 |
| `trigger` | `manual / schedule / webhook` |
| `scheduled_for` | Schedule 计划点；其他 trigger 为 NULL |
| `dispatch_backend / dispatch_generation` | 固定 `rabbitmq` 后端及当前消息 generation |
| `status` | `queued/running/retry_wait/succeeded/dead_letter/cancelled/expired` |
| `input / output / stdout / stderr` | 输入、结果与日志 |
| `cancel_requested` | 运行中取消请求 |

同一 Adapter 可有多个合法 `queued/retry_wait` Execution，但数据库
`adapter_execution_slots(adapter_id, slot_no=0)` 与 active Attempt 唯一约束保证同一
Adapter 同时最多一个实际执行。Manual、Schedule、Webhook 共用 Admission、Outbox、
Attempt 与 Slot 合同。

### 3.4 Worker

Worker 上报 stored status、心跳与 capability。Control 使用数据库时间派生 effective-online：

```text
status == online
AND clock_timestamp() - last_heartbeat <= heartbeat_timeout
```

超时值必须为正且严格大于 Worker 心跳间隔。RabbitMQ ingress 要求固定 Worker 存在且
语言、执行协议与 isolation capability 兼容；节点暂时 offline 时仍可在 Admission
允许范围内创建 `queued` Execution，等待同一目标 Worker 恢复，不自动 reroute。

### 3.5 Credential 与绑定

- `credentials`：name、type、Fernet 密文与时间戳；
- `adapter_credential_bindings`：`env_key → credential.field`；
- `package_sources`：Python / npm / Maven 依赖源，可绑定 Credential；
- Webhook 只允许绑定 `token` 类型 Credential。

### 3.6 Template Catalog、Variant 与实例化

模板由 Control 的只读 package resources 发布，包含 5 个主题、17 个场景及各场景实际支持的语言实现。目录校验稳定标识、版本、语言、Logo key、资源路径及源码 SHA-256。场景列表与详情只读元数据，选中语言时才读取并有界缓存对应源码。

```text
GET  /api/templates/themes
GET  /api/templates/scenarios
GET  /api/templates/scenarios/{scenario_slug}
GET  /api/templates/scenarios/{scenario_slug}/variants/{language}
POST /api/templates/scenarios/{scenario_slug}/variants/{language}/instantiate
```

列表接口省略 theme 时查询全部场景；支持关键词、厂家、类型、协议和语言筛选。详情只公开用途、使用步骤、依赖、代码及必要的输入和返回结果示例，不公开来源、许可证、成熟度、参数合同或运行模式标签。

复制 POST 用 expected_template_version 校验用户选择的版本，并在一个事务内创建独立 Adapter、Slot 0 及类型所需配置。不创建 AdapterVersion，不设置 latest_version_id 或模板来源字段，也不复制 Credential、Worker、文件绑定、调度或运行历史。Web 将已取得的代码和依赖放入新适配器编辑草稿，用户点击保存后才通过普通版本 API 创建第一个版本。

DLR_MANAGED_FILES_ENABLED=false 不影响模板浏览、代码查看或复制；文件场景在实际运行前由用户配置输入文件。

## 4. Task 执行

### 4.1 Manual

```text
POST /api/adapters/{id}/executions
→ 锁 Adapter
→ 固定最新 Revision、输入、Credential 与目标 Worker 快照
→ 在 PostgreSQL 事务中创建 Execution + Admission + Outbox
→ Relay 发布 RabbitMQ dispatch
→ Worker Claim / journal / ACK / Sandbox / report
```

取消复用 `POST /api/executions/{id}/cancel`。queued/retry_wait
可直接进入 cancelled；running 设置取消请求，由 Worker 终止 Sandbox 进程并按当前
Attempt fence 上报终态。

### 4.2 Schedule

`adapter_schedules` 是每个 Task Adapter 的单例配置：enabled、cron、timezone、
next_run_at，以及 `coalesce_latest / queue_every_occurrence / skip_while_busy` 三种
misfire policy 和有界 catch-up 参数。Input 来自统一已保存 InputConfig。

Control 使用 PostgreSQL 作为唯一调度状态源，以短事务轮询到期行；多个 Control 实例通过 `FOR UPDATE SKIP LOCKED` 分工。每个 tick 使用 `clock_timestamp()` 判定到期，Cron 在配置时区求值，最终以 UTC 保存。

启用 Schedule 后运行配置锁定。每个跨过的计划点都有
`enqueued/coalesced/skipped/expired` 审计结果；是否逐点排队、合并最新或忙时跳过由已
保存 policy 决定。Admission 不可用时按 policy 保留或明确消费责任，不热循环，也不
越过第一个未承担计划点。

## 5. Webhook

`adapter_webhooks` 是每个 Webhook Adapter 的单例配置：enabled、public_id、token credential、response_mode、response_timeout_seconds 与时间戳。

停止状态允许多个 Adapter 使用相同 `public_id`；PostgreSQL partial unique index 只约束 `enabled=true` 的 path 唯一。开启接收时服务层先返回稳定冲突码，数据库索引负责并发最终防线。

外部入口：

```text
POST /api/hooks/{public_id}
Authorization: Bearer <token>
Content-Type: application/json
```

校验顺序覆盖 body 大小、启用路由、Bearer Token、JSON 合同、固定运行节点与
Admission。成功后原子固定最新 Revision、Credential 引用和完整 JSON Body 的不可变
JSON input snapshot，创建 `trigger=webhook` Execution 与 Outbox，并保存响应策略快照。
默认 accepted 模式立即返回 202；completed 模式在提交后通过短 Session 异步轮询逻辑终态，
返回 JSON 输出或执行错误。等待时限、重试和断线合同见
[Webhook 响应模式](../integrations/webhook-response.md)。

每次成功接收等于一条调用记录。Retention 按 trigger 的部署天数和每 Adapter 数量
上限分批治理终态历史，永不删除 active Execution 或恢复仍需的责任行。

## 6. Clone 与删除

Clone 在一个事务内复制当前代码、依赖、运行参数、Credential 引用及触发配置。源 Adapter 保留其绑定；副本的 fixed 与 Pool 引用均清空，须显式重绑。新 Adapter 从自己的第一条 Revision 开始，无 Execution，Schedule/Webhook 均 disabled。

运行中的 Webhook A 可以 Clone 出同 path 的 stopped B；只有 A 停止后 B 才能开启，从而保持外部 URL 不变。

删除要求 `runtime_locked=false` 且不存在 active Execution。当前实现写入软删除标记，活跃 Catalog 不返回删除后的 Adapter；Web UI 不提供恢复入口。

## 7. Workbench 与实时日志

Workbench 固定为三类页签：

```text
Task:    编辑 / 运行设置 / 执行记录
Webhook: 编辑 / 运行设置 / 调用记录
```

Header 展示 Adapter 名称、类型、语言、运行状态、运行节点、dirty 状态、保存和类型相关动作。禁用控件使用可聚焦 wrapper 暴露稳定原因，Monaco 与所有运行配置控件同时遵循 `runtime_locked`。

Workbench 层只有一个当前实时 watcher：

1. 创建或发现 active Execution；
2. `GET /api/executions/{id}/events` 建立 SSE；
3. 增量合并 stdout / stderr；
4. 异常断开时有界轮询权威 Execution API；
5. 终态后刷新 Adapter 运行状态。

日志工作区位于页面底部，可切换全屏并恢复。Webhook 尚未产生 Execution 时只展示等待状态。历史详情按用户选择独立打开，不因后台 Schedule 创建而被替换。

## 8. Runtime

运行时在隔离环境内执行代码，通过文件交换 JSON 输入与输出。

- Python：version-scoped `.venv`；
- JavaScript：version-scoped `node_modules` 与 ESM harness；
- Java：version-scoped Maven deps、classes 与 JVM。
- [TypeScript 和 Go](issue138-typescript-go.md) 使用节点预检通过的编译与执行工具链。

依赖准备统一 offline-first。stdout/stderr 增量上传并脱敏；超限按配置截断。input 超限直接拒绝且不创建 Execution；output 超限只保留大小、截断标记与 preview，不保存破坏的 JSON。

默认 v3 执行顺序为 `dispatch → Control durable Claim → 私有 journal → ACK → Sandbox`。
ACK 不等待业务终态；ACK 后崩溃由数据库 Attempt Lease/Fencing、Recovery 和新 generation
恢复。Sandbox 在 exact delegated Linux cgroup v2 subtree 内为每个 Attempt 建立 CPU、
memory、pids、tmpfs 与 output 硬限制；非 Linux 或 preflight 不完整时 fail closed。

### 8.1 Template Recipe 的外部调用边界

Recipe 复制后就是普通用户 Adapter，继续服从上述 Worker、Revision、Credential 和
Execution 合同。非敏感 Endpoint/上限集中在已保存代码的 CONFIG 中，必要时由 Execution
Input 覆盖；Secret 只由 Credential Binding 注入。URL scheme、同源重定向、超时和大小限制
只是单个 Recipe 的防误用措施，不构成平台级 SSRF、DNS rebinding 或出网隔离防线；可信
管理员必须在部署层用防火墙、DNS/代理策略和目标白名单限制 Worker 出网。

7 个云/CMDB Recipe 的 `preview` 只读来源；规范化 `dlr-asset-snapshot/v1` 与最终 Adapter
Output 有界。`sync` 写入的是管理员配置的外部 `dlr-cmdb-upsert/v1` 目标，不是 DLR Control
API；它要求代码配置或不可变 Input 中稳定的 `scan_id` 与 `source_scope`，使同一 Execution 的新
Attempt 重用 begin/batch/finish 幂等身份。任一来源或批次失败必须返回 `partial=true` 并
跳过 finish，避免不完整扫描触发目标侧失效清理。阿里云 3 个 Recipe 使用的 Alibaba Cloud
SDK `callApi` 尚不能证明原始传输响应受字节上限约束，因此输出有界不等于源 HTTP 传输有界。

## 9. AI Assistant

浏览器显式提交当前 Working Copy、用户指令和有界最近消息。Control 检查当前 Adapter edit 权限，补充服务端 language、基准 Revision 元数据、Runtime Contract 和 Secret env key 名称；Provider final answer 必须通过 Candidate Schema 校验。工具后续与收尾共享本轮时限，每次实际 Provider 调用前分别计入消息、工具、图片和输出预算。最近消息和可选材料按现有预算裁剪，完整当前 Working Copy 不被历史覆盖。

Issue #166 移除保存会话路由和 Assist durable 字段，后者按严格 schema 拒绝为 422。浏览器仅持有内存消息及冻结轮次，不读取或写入聊天持久化存储；刷新与账号/Adapter 范围变化清空临时状态，迟到结果由 request generation/scope fencing 拒绝。0046 仅退役 `ai_conversations` 和 `ai_conversation_messages`，不改变工具审计或业务表；升级要求见下方迁移说明。

一次性附件中的 XLSX 仅打开受限 ZIP/XML member，XLS 仅通过固定版本 `xlrd` 的内存入口读取 BIFF 单元格；两者复用附件大小、膨胀率、字符和解析超时预算，不执行公式、宏或外部关系。当前 `managed_files` 只通过数据库窄投影向 Prompt 增加按 ordinal 排序的公开标签和对应语言的文件访问指引（Python 使用 `context.input_files`，JavaScript、TypeScript 和 Java 使用 `context.inputFiles`，Go 使用 `ctx.InputFiles`），不读取 ArtifactStore、不创建 Lease，也不暴露 Artifact ID、storage key、路径、Token 或文件内容。

Candidate Apply 只改浏览器 Working Copy；stale Candidate 需要再次明确确认。Credential 真值、平台 Token、Provider reasoning、Prompt 与原始 Response 不进入普通日志或持久化。

## 10. 部署与配置

Docker Compose 运行 `web / account-web / control / postgres / rabbitmq / worker` 六个
服务。所有执行默认通过 RabbitMQ 与资源 Sandbox，没有旧领取/执行回退。关键配置包括：

- `DLR_ADMIN_TOKEN`、`DLR_WORKER_TOKEN`、`DLR_MASTER_KEY`；
- `DLR_WORKER_HEARTBEAT_SECONDS` 与 `DLR_WORKER_HEARTBEAT_TIMEOUT_SECONDS`；
- `DLR_SCHEDULE_POLL_SECONDS`；
- RabbitMQ Queue/Outbox/Admission/Attempt/Dead Letter 的有限上限；
- `DLR_SANDBOX_CGROUP_PARENT`、`DLR_SANDBOX_CGROUP_SOURCE` 与私有 cgroup namespace；
- Execution 大字段、日志、超时与 Worker 并发限制。

AI Provider 是部署外部依赖，不进入正式 Compose 拓扑。compose-smoke 只在隔离网络启动本地 fake Provider。

## 11. 系统语言与国际化

- `system_settings` 单例行保存部署级系统语言（默认 `zh-CN`），仅允许 `zh-CN / en`
  两个值；公开只读接口 `GET /api/locale` 只返回当前语言（管理员登录前可用），
  管理员经 `PUT /api/locale` 修改并持久化；
- 未认证管理员/账号登录页使用独立的浏览器 `dlr-login-locale` 偏好，首次默认
  `zh-CN`；该键不进入账号或数据库。认证成功和强制改密时重新应用服务端系统语言，
  locale 请求失败时使用有效系统缓存或安全默认值且不阻断认证；
- `executions.locale` 在创建 Execution 时捕获当时的系统语言并固定，运行期间切换
  系统语言不改变该 Execution 后续平台消息语言；
- Control / Worker 自己生成的平台消息通过内置中英文模板输出；用户代码的
  stdout / stderr、Traceback 与第三方工具原始输出不进入翻译层；
- Web 使用 i18next 本地资源（`common / adapter / runtime / settings / ai / template` 六个
  namespace），zh-CN / en key 集一致，缺失 key 回退到安全占位文案，不把 raw key
  直接展示给用户；
- 切换语言不修改任何 Adapter code / Revision、Credential 真值或已有 Execution
  日志；错误与日志的 Secret 脱敏合同不变。

## 12. 验证门禁

- Backend：Ruff、format check、Mypy、full pytest（含 README / 关键 docs 双语成对、
  互链与相对链接解析检查，以及 zh-CN / en 翻译资源 key 与占位符一致性检查）；
- Template：目录与语言子集、源码哈希、wheel/镜像 package resources、依赖解析、
  全部页签搜索及复制后首次保存；保留实际源码的语法和 fixture 检查；
- Web：ESLint、TypeScript、Vitest（含 locale namespace / leaf key / 插值占位符
  一致性检查）、production build；
- Database：fresh Alembic install 与旧执行数据拒绝检查；
- Integration：隔离 Compose smoke，真实运行三语言 Task、Schedule、Webhook、Clone URL 交接与运行锁；
- Reliable Runtime：真实 Broker outage/restart、Confirm ambiguity、Worker/Control crash、
  Slot 压力、DLQ/Replay、状态不变量与资源有界性；
- Sandbox：只接受目标 Linux cgroup v2 + private cgroup namespace + exact delegated
  subtree 的真实 Compose 证据；host cgroup namespace 为 `NO_COUNT`，macOS/静态配置
  也不计入；
- UI：真实浏览器验证底部/全屏日志、运行锁、Clone/Delete 与 Task/Webhook 主路径。

## 13. 明确边界

当前不引入URL takeover、常驻进程模型、RBAC、通用插件系统、工作流
编排、独立日志系统、AI 自动执行循环、用户级语言偏好、机器自动翻译用户内容、第三种界面语言。单 Execution 的有界 Retry/Recovery 不扩张为工作流重试。

## 14. 唯一执行机制与恢复

普通入口、重试和 Replay 共用 Admission、Outbox、Attempt 与 Slot。默认 Compose 使用 v3。选择 v4 远程运行时，稳定节点身份和进程实例分别登记。启用预留派发后，尚未选址的执行可以等待容量，固定目标不会自动改投。领取执行时再次核实授权和资源。结果回执本身不能证明物理清理完成，消息确认和释放容量还要满足相应条件。

双 Control 使用同一数据库协调接管。0097 保存加密的 Claim 恢复记录，另一节点在原期限内核对同一操作后可以恢复原 Attempt。文件与依赖材料需通过独立的共享存储预检。新安装、保留 v3、旧身份采用和已登记 v4 升级各有前提，见[版本与迁移说明](releases/v0.9.0.md)。

运行恢复依赖持久 Outbox、Attempt Lease/Fencing 和同一机制的修复逻辑，不回退到旧
执行器。测试版本回退采用对应版本的干净环境。宿主准备、启动顺序与诊断见
[Sandbox 部署说明](issue130-sandbox-deployment.md)；旧迁移文档仅作历史记录。


## AI history retirement (Issue #166)

历史 0045 迁移保持原样，0046 向前移除两张 AI 聊天表。已有聊天数据时，先停止 Control 的 API/后台写入，确认无进行中的 AI 请求；记录两表数量和业务资产快照，保存 PostgreSQL custom-format 私有备份并用 `pg_restore --list` 及隔离还原验证可读。备份包含私有内容，限制文件和目录权限，不提交到仓库。确认后运行：

```sh
alembic -x ai_history_backup_verified=true upgrade head
```

该参数是操作员对已完成备份校验的确认；没有确认时，非空表迁移拒绝且事务回滚。空表与 fresh install 不需要此参数。迁移后核对业务快照和 Provider 配置，启动候选，验收临时调试、刷新空白和旧 API 拒绝。降级只重建空的 0045 结构，不恢复内容；若需要历史数据，必须明确选择备份并做受限恢复，禁止自动还原整个业务数据库。#151 的历史测试证据保留，后续聊天验收以 #166 为准。
