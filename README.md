<p align="center">
  <img src="docs/assets/dlr-logo.svg" alt="DataLinkRuntime" width="680">
</p>

<p align="center">
  <strong>用代码连接数据源，在自己的服务器上运行和追踪每一次同步。</strong><br>
  Python · JavaScript · TypeScript · Java · Go
</p>

<p align="center">
  <a href="https://github.com/john-ops-lab/DataLinkRuntime/releases/latest"><img src="https://img.shields.io/github/v/release/john-ops-lab/DataLinkRuntime?label=release" alt="GitHub Release"></a>
  <a href="https://github.com/john-ops-lab/DataLinkRuntime/actions/workflows/ci.yml"><img src="https://github.com/john-ops-lab/DataLinkRuntime/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI on main"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Apache License 2.0"></a>
</p>

<p align="center">
  <strong>简体中文</strong> · <a href="README.en.md">English</a> ·
  <a href="#quickstart">快速安装</a> · <a href="#first-adapter">运行示例</a> ·
  <a href="docs/zh-CN/releases/v0.9.0.md">v0.9.0 升级指南</a> ·
  <a href="https://github.com/john-ops-lab/DataLinkRuntime/issues">反馈</a>
</p>

**DataLinkRuntime（DLR）** 是自托管的数据集成平台。把一次同步写成一个适配器（Adapter），在浏览器里编辑代码、绑定凭据、选择运行节点。手动运行、定时任务和事件触发共享执行记录，可以查到当时的代码版本、输入、输出和日志。

比如把云主机清单同步到 CMDB。先用一条样本验证字段映射，再绑定云端和 CMDB 凭据，按时区设置采集计划。某次同步出错时，从执行记录定位失败的那一版代码，再决定是否重试。

| 你想做什么 | 从这里开始 |
| --- | --- |
| 跑通第一条数据 | [全新安装](#quickstart) → [无需外部服务的 Python 示例](#first-adapter) |
| 接手已有脚本 | [模板广场](docs/templates/README.md) · [依赖源与离线安装](docs/zh-CN/issue141-builtin-dependencies.md) · [适配器导入导出](docs/templates/portable-packages.md) |
| 接收外部事件 | [事件订阅](docs/zh-CN/event-subscriptions.md) · [HTTP 持久接收](docs/zh-CN/durable-http-ingress.md) · [业务批次](docs/zh-CN/event-business-batch.md) |
| 将任务分配到多台机器 | [固定远程 Worker](docs/zh-CN/remote-worker-wave1a.md) · [Worker 池与容量预留](docs/zh-CN/worker-pool-routing.md) |
| 升级已有环境 | [先核对 v0.9.0 迁移路径](docs/zh-CN/releases/v0.9.0.md) |

## v0.9.1 有什么变化

适配器目录将搜索、运行方式和状态放在同一区域。选「事件异常」可查看来源连接、处理受阻、修复中和额度不足的适配器。每行右侧显示当前状态。见 [#254](https://github.com/john-ops-lab/DataLinkRuntime/issues/254)。

## Kubernetes Lite 部署

在既有 Kubernetes 集群用 Helm 安装全套 DLR。常驻 Lite Worker 单槽位运行可信 Python API 采集脚本。支持私有仓库拉取和节点预导入镜像。[Helm 安装手册](deploy/helm/INSTALL.md) · [1.0.1 版本说明](docs/zh-CN/releases/v1.0.1.md) · [原有 Kustomize 方式](deploy/kubernetes-lite/INSTALL.md)

## v0.9.0 有什么变化

任务可以固定在能访问目标系统的主机上，也可以交给一组符合条件的 Worker。需要减少控制节点停机影响时，可部署两个 Control，共享执行状态，并按独立的基础设施指南配置故障接管。

| 部署方式 | 任务在哪里运行 | 需要准备什么 |
| --- | --- | --- |
| 默认 Compose | 本机固定 Worker，沿用 v3 协议 | 一台满足资源隔离要求的 Linux 主机，单节点 PostgreSQL 和 RabbitMQ |
| 远程固定节点 | 指定的 v4 Worker，离线时不会自动换机 | 稳定身份、独立凭据、受信连接、本地持久目录和运行环境 |
| Worker 池 | 在满足规则、授权和资源要求的成员上预留容量 | 先登记环境与成员，核对存量任务，再显式切换到 `reserved` 模式 |
| 双 Control | 两个 Control 协调接收、派发和恢复，代码仍由 Worker 执行 | [控制节点](docs/zh-CN/control-ha-foundation.md)、[共享文件](docs/zh-CN/control-ha-shared-storage.md)、[数据库与入口](docs/zh-CN/control-ha-external-infrastructure.md)及[三节点 RabbitMQ](docs/zh-CN/rabbitmq-ha.md) |

**默认安装是单机部署。** 创建 Worker 池、增加容器副本或运行数据库迁移，都不会自动开启池路由或高可用。已有部署请保留原配置和持久卷，按[升级指南](docs/zh-CN/releases/v0.9.0.md)操作。

<a id="quickstart"></a>

## 全新安装

以下命令用于空数据库和新的 Compose 项目。准备 Git、Python 3、Bash、curl 和 Docker Compose v2。Docker 所在的 Linux 主机需要 systemd、统一的 cgroup v2、Docker `cgroupfs` 驱动，以及 CPU、内存和进程数控制器。macOS 用户在运行 Docker 的 Linux 虚拟机内完成宿主机准备。

### 1. 获取源码并生成配置

```bash
git clone --depth 1 --branch v0.9.1 https://github.com/john-ops-lab/DataLinkRuntime.git
cd DataLinkRuntime
python3 - <<'PY'
import os
from pathlib import Path
from secrets import token_hex

text = Path(".env.example").read_text(encoding="utf-8")
for key in ("ADMIN_TOKEN", "WORKER_TOKEN", "MASTER_KEY", "RABBITMQ_PASSWORD"):
    name = "DLR_" + key + "="
    old = next(line for line in text.splitlines() if line.startswith(name))
    text = text.replace(old, name + token_hex(32), 1)
os.umask(0o077)
with Path(".env").open("x", encoding="utf-8") as env:
    env.write(text)
PY
```

脚本为管理员、Worker、主密钥和 RabbitMQ 分别生成随机值，遇到已有 `.env` 会停止。保留示例中的非 `guest` 用户 `DLR_RABBITMQ_USER`，妥善备份 `.env`。丢失 `DLR_MASTER_KEY` 会影响已有凭据的解密。默认 Web 端口会发布到宿主机，请限制可访问的网络范围。

### 2. 准备 Worker 的资源隔离

在 Docker 守护进程所在的 Linux 主机上，从仓库根目录运行以下脚本。

```bash
sudo bash scripts/prepare-sandbox-host.sh
```

把输出的 `DLR_SANDBOX_CGROUP_PARENT` 和 `DLR_SANDBOX_CGROUP_SOURCE` 填入 `.env`。宿主机或虚拟机重启后需要重新准备。预检失败时 Worker 会拒绝启动，详见 [Sandbox 部署与故障定位](docs/zh-CN/issue130-sandbox-deployment.md)。

### 3. 构建并启动服务

保留默认 `DLR_PLATFORM_LOG_ROOT=./platform-logs`。下面的权限调整仅针对这次新建的 PostgreSQL 日志目录。

```bash
mkdir -p platform-logs/{control,worker,web,account-web,postgres}
docker compose config -q
docker compose build
docker compose run --rm --no-deps --user 0:0 --entrypoint sh postgres \
  -c 'chown postgres:postgres /var/lib/dlr/platform-logs/postgres'
docker compose up -d --wait postgres rabbitmq
docker compose run --rm --no-deps control alembic upgrade head
docker compose up -d --wait
docker compose ps
curl -fsS http://localhost:8080/api/health
```

服务健康后，用 `.env` 中的 `DLR_ADMIN_TOKEN` 登录[管理工作台](http://localhost:8080)。已有账号可访问[账号入口](http://localhost:8081)。如果服务未就绪，先用 `docker compose logs --tail 100 control worker postgres rabbitmq` 核对数据库迁移、日志权限与 Worker 预检结果。

<a id="first-adapter"></a>

## 运行第一个适配器

这个例子把一条云主机记录转换成 CMDB 需要的字段。无需第三方依赖、凭据或外部网络。

1. 新建 Python 任务适配器，命名为 `normalize-host`。在编辑器粘贴下方代码，点击 **保存代码**。如果提示选择运行节点，选择支持 Python 的在线 Worker。

```python
def handle(context, input):
    return {
        "asset_id": input["id"],
        "hostname": input["name"].strip().lower(),
        "site": input["region"],
    }
```

2. 在 **输入数据** 选择 JSON，填入以下内容并保存。

```json
{"id": "vm-42", "name": "  Web-01  ", "region": "east"}
```

3. 在 **运行设置** 选择在线的 Python 运行节点，保存后点击 **运行一次**。打开 **执行记录**，成功时应看到以下输出。

```json
{"asset_id": "vm-42", "hostname": "web-01", "site": "east"}
```

接入真实系统时，通过凭据绑定传入密钥。模板广场复制出的适配器从独立草稿开始，先保存代码，再检查输入、依赖和运行设置。需要定时执行时可预览下一次运行时间。

## 从触发到执行

```mermaid
flowchart LR
    T["手动 · 定时 · Webhook · 事件"] --> C["Control"]
    C -->|"保存版本、任务和待发消息"| D[("PostgreSQL")]
    D -->|"Outbox"| C
    C -->|"派发"| B["RabbitMQ"]
    B --> W["固定 Worker 或池成员"]
    W -->|"执行适配器"| S["外部系统"]
    W -->|"领取、续租、上报结果"| C
    U["Web 工作台"] <-->|"配置、日志、执行记录"| C
```

- **版本与并发**。任务使用已保存的代码版本。同一适配器可以排队多个执行，同一时刻只允许一个活动尝试。不同适配器可并行运行。
- **接收与结果**。Webhook 可触发异步执行。需要持久回执时，显式开启 `DLR_EVENT_SUBSCRIPTIONS_ENABLED` 和 `DLR_HTTP_INGRESS_ENABLED`，再配置并启用 HTTP 来源。`202` 表示已保存消息和处理责任，业务结果要按回执查询。
- **事件来源**。支持 Kafka、Kubernetes、RabbitMQ 和 RocketMQ 等来源。HTTP 和 RabbitMQ 可显式启用业务批次。停止接收后，已保存的工作仍需处理。
- **重试与外部写入**。若目标已写入但回复丢失，平台可能记录 `unknown`。先用稳定业务键核对目标状态，再决定是否重放。参见[异常处置](docs/zh-CN/incident-dispositions.md)。
- **AI 辅助开发**。助手可根据代码、日志和选定资料生成修改建议。查看差异并应用后仍需手动保存和运行。附件可能发送给配置的模型服务，上传前请去除密钥与敏感数据。[附件与模型读取](docs/zh-CN/issue202-model-reading.md)

## 运维与安全

仅允许运行受信任的适配器代码。Worker 的资源隔离用于限制进程和资源消耗，不能作为不可信租户之间的安全边界。请使用凭据绑定，避免把凭据写入代码、输入示例或日志。

- **平台日志**。Linux 生产环境建议使用 `/var/lib/dlr/platform-logs`。Compose 以 bind mount 挂载 `control/`、`worker/`、`web/`、`account-web/` 和 `postgres/`。`postgres/` 必须对容器内 PostgreSQL 用户可写。不要使用 `chmod 777`。默认日志根目录已在 `.gitignore` 中精确忽略。为 `*.log` 配置[轮转与脱敏](docs/deployment/platform-logs.md)。
- **AI 审计**。`DLR_AI_ASSIST_TOTAL_TIMEOUT_SECONDS` 默认 150 秒。`control/ai-tool-audit.jsonl` 使用 `DLR_AI_TOOL_AUDIT_MAX_BYTES=10485760` 和 `DLR_AI_TOOL_AUDIT_BACKUP_COUNT=10` 独立轮转，默认总上限 110 MiB。回滚到不识别这些参数的版本时移除相应配置，保留脱敏后的审计记录。
- **运行维护**。[托管文件与保留期](docs/zh-CN/issue127-managed-input-operations.md) · [缓存治理](docs/zh-CN/issue139-cache-governance.md) · [批量启停](docs/zh-CN/adapter-batch-operations.md) · [双 Control 接管](docs/zh-CN/control-ha-takeover.md)

## 开发与贡献

后端使用 Python 3.13、FastAPI、SQLAlchemy 和 Alembic。前端使用 React 19、TypeScript、Ant Design 和 Monaco。准备好 uv、Node.js 22 和所需语言工具链。后端测试需独立的 PostgreSQL 测试环境，并按 [CI 配置](.github/workflows/ci.yml) 设置 `DATABASE_URL`、`DLR_RABBITMQ_URL` 和 `DLR_RABBITMQ_MANAGEMENT_URL`。在仓库根目录运行以下检查。

```bash
(cd backend && uv sync --frozen && uv run ruff check . && uv run mypy && uv run pytest)
(cd web && npm ci && npm run lint && npm run typecheck && npm run test && npm run build)
./scripts/check-platform-log-docs.sh
```

在满足隔离条件的独立测试环境使用 `./scripts/compose-smoke.sh` 执行集成冒烟测试。欢迎通过 [Issues](https://github.com/john-ops-lab/DataLinkRuntime/issues) 提交可复现问题，请先移除私有路径、部署地址、凭据和业务数据。

[产品定义](docs/zh-CN/product.md) · [架构](docs/zh-CN/architecture.md) · [当前规格](openspec/specs) · [版本记录](https://github.com/john-ops-lab/DataLinkRuntime/releases) · [Apache License 2.0](LICENSE)
