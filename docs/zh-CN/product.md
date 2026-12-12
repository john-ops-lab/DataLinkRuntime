# DLR（DataLinkRuntime）产品定义

> 本文以默认单机 Compose 部署为起点。v0.9.0 增加[跨主机 Worker 和池路由](worker-pool-routing.md)，以及独立配置的[双 Control 与基础设施高可用](releases/v0.9.0.md)。下文的固定节点和 ACK 顺序以默认 v3 为例。

## 1. 产品定位

DLR 是一个轻量的数据适配运行平台，用于 CMDB 等系统的数据采集、接收、解析、转换和输出。

核心目标：

- 一台符合隔离要求的服务器与 Docker Compose 即可运行基础服务。
- 在浏览器中完成 Adapter 创建、编辑、保存、运行、停止、Clone 升级与排障；
- Python、JavaScript、TypeScript、Java 和 Go 共享输入、输出和日志模型。
- AI Assistant 只产生候选修改，最终保存和运行始终由管理员明确执行；
- 不发展成工作流引擎、低代码平台或通用插件平台。

## 2. 核心对象

| 对象 | 当前定义 |
|------|----------|
| Adapter | 一个独立的数据处理单元，类型为 Task 或 Webhook |
| Revision | 每次保存产生的不可变代码、依赖和运行参数快照；属于内部审计事实 |
| Execution | 一次逻辑执行，固定 input、Revision、目标 Worker、backend、generation、状态与结果 |
| Attempt / Slot | RabbitMQ Execution 的一次实际执行，以及每个 Adapter `Slot 0` 的并发权威 |
| Worker | 实际运行用户代码的节点，按语言、协议和 isolation capability 参与调度 |
| Credential | 加密保存的凭据；浏览器永远拿不到真值 |

用户只执行“保存”。系统在后台创建不可变 Revision，并让后续运行固定使用最新已保存内容。

### 2.1 模板广场与 Recipe 实例化

模板广场提供 5 个主题、17 个场景，可从“全部”页签跨分类搜索，也可按厂家、类型、协议和语言筛选。厂家模板使用厂家 Logo；每个场景只提供实际支持的语言，可选语言以模板详情为准。

```text
模板广场 → 选择场景与语言 → 命名并复制 → 自动进入新适配器编辑页 → 检查或修改配置 → 保存 → 运行
```

复制创建独立适配器，代码和依赖先进入编辑草稿；点击保存才创建第一个版本。副本不保留模板关联，后续模板更新不会影响它。运行前按普通适配器流程选择 Worker、准备依赖并绑定凭据。

大部分模板默认无输入，可修改参数集中在代码开头并有中文注释。密码、Token 等通过凭据读取，注释说明要配置的凭据和绑定名称。只有文件、Webhook 或确需每次传参的场景展示输入示例；返回结果用简短示例说明。详情保留用途、使用步骤、语言、代码和依赖，参数规则及运行模式配置写在代码注释中。

## 3. Adapter 类型

### 3.1 Task Adapter

Task 支持两种运行方式：

- 手动运行：`运行一次` / `停止运行`；
- 定时运行：配置 Cron、Timezone 与 Input，使用 `启用定时` / `停用定时`，并可 `立即运行一次`。

页面信息架构固定为：

```text
编辑
运行设置
执行记录
```

### 3.2 Webhook Adapter

Webhook 由 Control 提供统一入口：

```text
POST /api/hooks/{public_id}
Authorization: Bearer <token>
```

用户配置可读 path、Token Credential 与运行节点，并使用 `开启接收` / `停止接收`。
请求通过校验和 Admission 后创建 Execution。响应模式默认「接收后返回」（`202 + execution_id`）；
也可选择「处理完成后返回」，本次请求等待并返回 JSON 结果或执行错误。响应等待时限为 1–300 秒，
默认 30 秒，超时不取消执行。配置、错误码和工单校验示例见
[Webhook 响应模式](../integrations/webhook-response.md)。RabbitMQ
backend 可保留多个不可变 `queued/retry_wait` Execution，但同一 Adapter 仍只有一个
active Attempt。

页面信息架构固定为：

```text
编辑
运行设置
调用记录
```

Webhook、Task 与 Schedule 的终态 Execution 统一按部署配置的保存天数和每个
Adapter 数量上限分批清理；`queued` / `running` / `retry_wait` 永不由 retention 删除。具体默认值、
批量大小和平台服务日志轮转规则见 `docs/deployment/platform-logs.md`。

### 3.3 目录批量操作

适配器列表支持多选、全选当前可见项、清空选择及最多 100 项的批量启停。每项显示实际动作和独立结果；定时启停调度，Webhook 与事件触发启停接收，手动模式运行一次或取消准备时固定的执行。操作只使用已保存配置，不会提交或清除编辑区草稿；已接收的消息和已有执行按原规则处理。配置冲突须重新创建操作，结果未知先查询原操作。详见[批量操作说明](adapter-batch-operations.md)。

## 4. 保存与运行节点

- 保存代码会创建版本，输入、凭据和运行设置分别保存。
- 普通新建 Task 首次保存时，只有一个语言兼容节点可自动选择，多个节点时由用户选择。Webhook 可先保存代码，开启接收时再验证节点和令牌。
- 停止状态下可以显式绑定固定 Worker 或池规则版本。池路由需要启用预留派发。复制或导入后按提示重新绑定。
- 已受理执行的自动重试沿用原路由。事件按原配置补处理和显式按当前配置重放的区别见[路由来源](worker-pool-routing.md)。

## 5. 统一运行锁

执行允许有界排队，但数据库 `Slot 0` 同时最多绑定一个 active Attempt。Task
手动运行、Schedule 与 Webhook 共用相同的 Admission、快照和 Slot 规则。

Schedule/Webhook 已启用，或存在 active Attempt
时禁止：

- 修改代码、依赖、运行参数、Credential binding；
- 修改 Worker、Task 运行方式、Cron、Webhook path 或 Token；
- 保存与删除 Adapter。

纯 `queued/retry_wait` 已固定自己的不可变快照，不会单独锁住当前 InputConfig；后续
保存只影响新 Execution。名称和描述仍可修改。前端必须解释禁用原因，后端继续以
稳定 409 错误作为最终门禁。

## 6. 实时日志与历史

所有触发方式复用 Execution SSE 与同一个 watcher：

- Task 点击运行后自动展开页面底部实时日志；
- Schedule 新 Execution 开始时提示并进入对应日志，不切走用户正在查看的历史详情；
- Webhook 开启后显示“等待 Webhook 请求…”，真实请求创建 Execution 后自动跟踪；
- 日志工作区支持底部、全屏和恢复到底部；
- Execution 终态后仍可从执行记录或调用记录查看完整详情。

## 7. Clone 升级

运行中升级使用 Clone：

```text
复制 Adapter
→ 选择运行路由，修改并保存新 Adapter
→ 可选验证
→ 停止旧 Adapter
→ 运行新 Adapter
→ 验证后删除旧 Adapter
```

Clone 复制语言、代码、依赖、运行参数、Credential 引用及触发配置。新 Adapter 保持停止、无 Execution 历史；原绑定为 fixed 或 Pool 时，副本均从未绑定状态开始，须显式选择路由。

Webhook Clone 可以与源 Adapter 使用相同 path，但同一时刻只有一个可以开启接收，因此外部 URL 可在人工停旧、启新的步骤中保持不变。

## 8. 删除

用户操作统一为“删除 Adapter”。运行中必须先停止；删除成功后 Adapter 从活跃 Catalog 消失。后台保留软删除事实，为未来独立设计回收站能力留下边界，但当前产品不提供回收站入口。

## 9. Runtime Contract

每次调用都接收运行上下文和输入，返回适配器的输出。入口名称和大小写随语言而异。

| 语言 | 入口 |
| --- | --- |
| Python | `def handle(context, input)` |
| JavaScript | `export async function handle(context, input)` |
| TypeScript | `export function handle(context: Context, input: unknown)` |
| Java | `Adapter` 类的 `handle(Context context, Object input)` |
| Go | `func Handle(ctx *Context, input any) (any, error)` |

Python、JavaScript、TypeScript 和 Java 通过 `context.config` 读取非敏感参数，通过 `context.secrets.get(key)` 读取绑定凭据，通过 `context.logger` 输出实时日志。Go 对应的入口是 `ctx.Config`、`ctx.Secrets.Get(key)` 和 `ctx.Logger`。

唯一执行链路的状态包括 `queued / running / retry_wait / succeeded / dead_letter / cancelled / expired`。
默认 v3 Worker 在 Control durable Claim commit 和私有 journal 原子落盘后 ACK，再进入资源
Sandbox；ACK 后崩溃由 Attempt Lease/Fencing 与新 generation 恢复，不能依赖原消息
重投。Adapter 对外部系统产生的副作用仍应使用业务幂等键。

Task Starter Code 输出“任务开始 / 任务结束”；Webhook Starter Code 输出“收到 Webhook 请求 / 处理完 Webhook 请求”。新建 Adapter 时 Starter Code 的注释与示例平台日志跟随当前系统语言（`zh-CN` 中文 / `en` 英文）；已存在 Adapter 的代码不因切换语言而改写，也不创建新 Revision。

## 10. AI Assistant 边界

AI Assistant 可以读取当前 Working Copy 和最小非敏感上下文，返回完整 Candidate 并提供 Diff。一次性附件支持 PDF、DOCX、XLS、XLSX、文本、代码与受支持图片；表格只在内存中读取有界单元格显示值，不执行公式、宏或外链。当前 Managed Input 只向 AI 暴露排序后的文件名、类型等安全标签和对应语言的文件访问指引。Worker 通过 `context.input_files`（Python）、`context.inputFiles`（JavaScript、TypeScript、Java）或 `ctx.InputFiles`（Go）访问文件。AI 不读取 Blob，也不得声称看见未作为附件上传的文件内容。Apply 只更新浏览器 Working Copy，不保存、不运行、不修改 Credential 真值或运行状态。

AI 对话仅在当前页面内存中保留，用于围绕当前 Adapter Working Copy 连续调试。同页关闭再打开面板保留临时消息；刷新、离开后重新挂载或切换账号/Adapter 会清空消息和 Candidate，不保存或恢复历史聊天。每轮携带有界最近消息，附件、摘录和工具材料按现有请求边界处理；失败重试及重新生成使用该轮冻结请求。Candidate 仍须显式查看 Diff 并 Apply，不能自动保存或执行。

AI 助手输入区仅保留附件和发送。输入文字与对话正文使用相同字号和行高。顶部「使用说明」按钮直接展示附件限制与模型能力、临时对话和人工应用流程。详情独立打开，不占用输入区。代码建议提供只读预览，应用仍须通过 Diff。系统默认要求所有生成、修改、修复、重新生成和附件驱动的候选代码充分加注释；注释语言以服务端系统配置为准（中文／英文），不随用户提问语言切换。

## 11. 安全原则

- Adapter 代码不得硬编码密码、Token 或私钥；
- Credential 真值不返回浏览器、不写日志、不进入 AI Prompt；
- Webhook Bearer Token 使用 constant-time compare；
- Runtime 日志按已注入 Secret 集合脱敏；
- DLR 仍是可信管理员代码模型；Linux cgroup v2 Sandbox 约束资源和进程，但不构成
  面向不可信租户的安全边界；
- 默认单节点 RabbitMQ 不是 HA，Quorum Queue 持久化不能替代多节点容灾。

## 12. 系统语言与显示名称

系统设置中的「语言」是部署级系统语言，默认 `zh-CN`，可切换为 `en`：

- 由管理员修改并持久化为认证态权威值，控制台与 Ant Design 内置文案同步跟随；未认证登录页使用独立浏览器偏好（首次 `zh-CN`），认证成功后立即恢复系统语言；
- 新建 Execution 时捕获当时的系统语言，并在该 Execution 生命周期内固定，不因运行中切换而改变；
- 后端稳定错误以 `error code + structured params` 为机器合同，前端按当前语言本地化展示，现有 message 兼容保留；
- 系统预置内容（依赖源、Credential 类型等）按语言显示本地化名称，内部 code / ID 不变，业务判断不依赖显示名称；
- 用户创建的 Adapter 名称、描述、Credential 名称等不自动翻译；
- 切换语言不修改已有代码、不创建新 Revision、不批量改写历史 Execution 日志。

## 13. 当前不做

不实现 Adapter 串联、DAG、同步 Webhook invoke、URL takeover、常驻 Adapter、RBAC、
AI 自动执行循环、通用插件框架、统一 Sink、用户级语言偏好、机器自动翻译用户内容、
第三种界面语言。Reliable Runtime 的重试是单个 Execution 的有界恢复
合同，不是通用工作流编排。

## 14. 当前完成判据

不了解 DLR 内部 Revision 实现的技术用户，可以不查文档完成：

```text
Task / Webhook 创建
→ 编辑与保存
→ 选择运行节点
→ 运行或开启接收
→ 查看实时日志与历史
→ 停止
→ Clone 升级
→ 删除旧 Adapter
```

也可以从模板开始：

```text
模板广场选择场景与语言
→ 复制并命名
→ 自动进入独立 Adapter 编辑页
→ 配置 Worker / Dependency / Input / Credential / Endpoint
→ 检查代码配置、保存并运行
```

## 15. Reliable Runtime 运维边界

- 全新安装只使用 RabbitMQ、Attempt/Slot 和 Linux 资源 Sandbox，不再选择旧机制、
  canary、协议版本或人工 Cutover attestation。
- Worker 必须在真实私有 cgroup namespace 与正确委派的 cgroup v2 子树通过能力预检；
  隔离能力不完整时不可执行，系统状态会说明原因。
- 数据库从空库执行 `alembic upgrade head`。不支持旧执行数据在线迁移或旧二进制回滚；
  测试版本回退使用对应版本的干净环境，不把 schema downgrade 当作恢复方案。
- 当前安装、宿主准备与故障处理见 [Sandbox 部署说明](issue130-sandbox-deployment.md)。
  [旧迁移说明](issue130-reliable-runtime-migrations.md) 仅保留为历史记录，不是新安装步骤。


### Task JSON 输入保存中的空字符

保存 JSON 输入时，DLR 先解析 JSON，再递归移除字符串值和对象键中的真实 U+0000，页面反馈移除数量并显示服务端实际保存值。字面文本 `\\u0000`、换行、Tab、其他 Unicode 和 JSON 类型保持不变。清理后的键名若重名，保存返回可定位冲突，用户草稿保留，当前输入与 revision 不变。

直接 InputConfig API、兼容 Schedule 写入与 Adapter 导入共享此规则；当前输入和 Schedule 兼容镜像在原事务中保持一致。`PUT /api/adapters/{id}/input-config` 返回 `removed_null_characters`，`GET` 默认为 0；计数不持久化。JSON 请求可选携带非负整数 `original_json_size_bytes`，用于前端预清理前的紧凑 UTF-8 大小声明。声明只能提高服务端检查量；未声明时仍按实际入参大小检查，声明不能放宽大小限制。仅 JSON 分支允许该字段。

这项处理只发生在 Task 输入保存边界，不修改 JSONB 列、不清洗历史数据，也不改变 Webhook、代码、凭据、日志或执行输出。
