<p align="center">
  <img src="docs/assets/dlr-logo.svg" alt="DataLinkRuntime" width="680">
</p>

<p align="center">
  <strong>Write data integrations in code. Run and trace each sync on your own infrastructure.</strong><br>
  Python · JavaScript · TypeScript · Java · Go
</p>

<p align="center">
  <a href="https://github.com/john-ops-lab/DataLinkRuntime/releases/latest"><img src="https://img.shields.io/github/v/release/john-ops-lab/DataLinkRuntime?label=release" alt="GitHub Release"></a>
  <a href="https://github.com/john-ops-lab/DataLinkRuntime/actions/workflows/ci.yml"><img src="https://github.com/john-ops-lab/DataLinkRuntime/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI on main"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Apache License 2.0"></a>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <strong>English</strong> ·
  <a href="#quickstart">Install</a> · <a href="#first-adapter">Run an example</a> ·
  <a href="docs/en/releases/v0.9.0.md">Upgrade to v0.9.0</a> ·
  <a href="https://github.com/john-ops-lab/DataLinkRuntime/issues">Issues</a>
</p>

**DataLinkRuntime (DLR)** is a self-hosted platform for data integration. Write a sync job as an adapter, edit it in the browser, bind credentials and choose where it runs. Manual runs, schedules and event triggers share an execution history with the saved code revision, input, output and logs.

For example, to sync a cloud inventory into a CMDB, start with one host record and check the field mapping. Then bind credentials for the two systems and set a schedule in the right time zone. If a sync fails, inspect the exact revision that ran before deciding whether to retry.

| Goal | Start here |
| --- | --- |
| Run a first job | [Fresh install](#quickstart) → [Python example with no external services](#first-adapter) |
| Bring existing scripts | [Templates](docs/templates/README.md) · [Offline dependencies](docs/en/issue141-builtin-dependencies.md) · [Import and export](docs/templates/portable-packages.md) |
| Receive events | [Subscriptions](docs/en/event-subscriptions.md) · [Durable HTTP intake](docs/en/durable-http-ingress.md) · [Business batches](docs/en/event-business-batch.md) |
| Run across machines | [Fixed remote Workers](docs/en/remote-fixed-worker.md) · [Worker pools and reservations](docs/en/worker-pool-routing.md) |
| Upgrade a deployment | [Choose the v0.9.0 migration path](docs/en/releases/v0.9.0.md) |

## What's new in v0.9.1

The adapter catalog groups search, run mode, and status. Choose **Event issues** to find source errors, blocked processing, repairs, and capacity pauses. Each row shows the current status on the right. See [#254](https://github.com/john-ops-lab/DataLinkRuntime/issues/254).

## Kubernetes Lite deployment

Install the DLR stack with Helm in an existing Kubernetes cluster. The Lite Worker runs trusted Python scripts one at a time. Install from a private registry or preload images on the nodes. [Helm installation guide (Chinese)](deploy/helm/INSTALL.md) · [1.0.1 release notes](docs/en/releases/v1.0.1.md) · [Existing Kustomize workflow (Chinese)](deploy/kubernetes-lite/INSTALL.md)

## What's new in v0.9.0

Pin an adapter to a machine with access to its destination, or let a pool select a qualified Worker. To reduce the impact of a Control outage, two Control instances can share execution state and take over work with separately configured infrastructure.

| Deployment | Where code runs | What you need |
| --- | --- | --- |
| Default Compose | A local fixed Worker using protocol v3 | One Linux host with resource isolation, single-node PostgreSQL and RabbitMQ |
| Fixed remote Worker | The specified v4 Worker, with no automatic reassignment when offline | A stable identity, separate credentials, trusted connections, persistent local state and a compatible runtime |
| Worker pool | A member that meets the rules and has authorization and reserved capacity | Register environments and members, reconcile existing work and explicitly enable `reserved` placement |
| Dual Control | Two Control instances coordinate intake, dispatch and recovery. Workers still execute the code. | [Control nodes](docs/zh-CN/control-ha-foundation.md), [shared files](docs/zh-CN/control-ha-shared-storage.md), [database and ingress](docs/zh-CN/control-ha-external-infrastructure.md) and [three RabbitMQ nodes](docs/zh-CN/rabbitmq-ha.md). The detailed HA runbooks are in Chinese. |

**The default install runs on one host.** Creating a pool, adding replicas or applying schema migrations does not activate pool routing or high availability. For existing deployments, keep the current configuration and persistent volumes and follow the [upgrade guide](docs/en/releases/v0.9.0.md).

<a id="quickstart"></a>

## Fresh install

Use an empty database and a new Compose project. Install Git, Python 3, Bash, curl and Docker Compose v2. The Linux host running Docker needs systemd, unified cgroup v2, the Docker `cgroupfs` driver and the CPU, memory and PID controllers. On macOS, prepare the Linux VM that runs Docker.

### 1. Download the source and generate a configuration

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

The script generates independent random values for both tokens, the master key and the RabbitMQ password. It stops if `.env` already exists. Keep the non-`guest` `DLR_RABBITMQ_USER` from the example and back up `.env` securely. Losing `DLR_MASTER_KEY` can prevent decryption of existing credentials. Limit network access to the Web ports published on the host.

### 2. Prepare Worker isolation

Run the following command from the repository root on the Linux host running the Docker daemon.

```bash
sudo bash scripts/prepare-sandbox-host.sh
```

Copy the reported `DLR_SANDBOX_CGROUP_PARENT` and `DLR_SANDBOX_CGROUP_SOURCE` values into `.env`. Repeat host preparation after a host or VM restart. The Worker refuses to start if its checks fail. See [Sandbox setup and troubleshooting](docs/en/issue130-sandbox-deployment.md).

### 3. Build and start the services

Keep the default `DLR_PLATFORM_LOG_ROOT=./platform-logs`. The ownership change below applies only to the PostgreSQL log directory created for this installation.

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

When the services are healthy, use `DLR_ADMIN_TOKEN` from `.env` to open the [admin workbench](http://localhost:8080). Existing account holders can use the [account console](http://localhost:8081). If startup stalls, run `docker compose logs --tail 100 control worker postgres rabbitmq` to check migrations, log permissions and Worker readiness.

<a id="first-adapter"></a>

## Run your first adapter

Map a cloud host record to fields used by a CMDB. This example runs without third-party dependencies, credentials or network access.

1. Create a Python task adapter named `normalize-host`. Paste the following code into the editor and click **Save code**. If prompted, choose an online Worker with Python support.

```python
def handle(context, input):
    return {
        "asset_id": input["id"],
        "hostname": input["name"].strip().lower(),
        "site": input["region"],
    }
```

2. Choose JSON for **Input data**, enter this record and save it.

```json
{"id": "vm-42", "name": "  Web-01  ", "region": "east"}
```

3. In **Run settings**, select an online Worker with Python support. Save the settings and click **Run once**. The execution history should show this output.

```json
{"asset_id": "vm-42", "hostname": "web-01", "site": "east"}
```

For a real integration, bind credentials to supply secrets. A template creates an independent draft. Save its code, then check the input, dependencies and run settings. Preview the next trigger time before enabling a schedule.

## From trigger to execution

```mermaid
flowchart LR
    T["Manual · Schedule · Webhook · Event"] --> C["Control"]
    C -->|"Persist revision, job and pending message"| D[("PostgreSQL")]
    D -->|"Outbox"| C
    C -->|"Dispatch"| B["RabbitMQ"]
    B --> W["Fixed Worker or pool member"]
    W -->|"Run adapter"| S["External systems"]
    W -->|"Claim, renew and report"| C
    U["Web workbench"] <-->|"Configuration, logs and history"| C
```

- **Revisions and concurrency.** Each execution uses saved code. One adapter may queue multiple executions and have one active attempt at a time. Different adapters can run in parallel.
- **Intake and results.** Webhooks can start asynchronous executions. For durable receipts, turn on `DLR_EVENT_SUBSCRIPTIONS_ENABLED` and `DLR_HTTP_INGRESS_ENABLED`, then configure and enable the HTTP source. A `202` means DLR has persisted the message and accepted responsibility for processing it. Query the receipt for the business result.
- **Event sources.** DLR supports Kafka, Kubernetes, RabbitMQ and RocketMQ. HTTP and RabbitMQ also support opt-in business batches. Disabling intake leaves previously accepted work in place.
- **Retries and external writes.** If a destination commits a write and its reply is lost, the outcome may remain `unknown`. Reconcile the destination using a stable business key before replaying. See [incident handling](docs/en/incident-dispositions.md).
- **AI assistance.** The assistant can propose edits based on code, logs and selected materials. Review the diff, apply it to the working copy and explicitly save and run. Remove secrets and sensitive data from attachments before sending them to the configured model service. See [attachment handling](docs/en/issue202-model-reading.md).

## Operations and security

Run trusted adapter code only. Worker isolation limits processes and resource use. It does not provide a security boundary between untrusted tenants. Use credential bindings and keep credentials out of source files, input examples and logs.

- **Platform logs.** For production Linux hosts, use `/var/lib/dlr/platform-logs`. Compose uses a bind mount for each of `control/`, `worker/`, `web/`, `account-web/` and `postgres/`. The `postgres/` directory must be writable by the PostgreSQL container user. Do not use `chmod 777`. The default log root is ignored by Git. Configure [rotation and redaction](docs/deployment/platform-logs.md) for `*.log`.
- **AI audit log.** `DLR_AI_ASSIST_TOTAL_TIMEOUT_SECONDS` defaults to 150 seconds. The audit file `control/ai-tool-audit.jsonl` rotates separately with `DLR_AI_TOOL_AUDIT_MAX_BYTES=10485760` and `DLR_AI_TOOL_AUDIT_BACKUP_COUNT=10` for a default total limit of 110 MiB. During rollback to a version that predates these options, remove the unsupported options and retain the redacted audit records.
- **Runbooks.** [Managed files and retention](docs/en/issue127-managed-input-operations.md) · [Cache management](docs/en/issue139-cache-governance.md) · [Batch start and stop](docs/en/adapter-batch-operations.md) · [Control takeover (Chinese)](docs/zh-CN/control-ha-takeover.md)

## Development and contributions

The backend uses Python 3.13, FastAPI, SQLAlchemy and Alembic. The frontend uses React 19, TypeScript, Ant Design and Monaco. Install uv, Node.js 22 and the required runtime toolchains. Backend tests require a dedicated PostgreSQL test environment. Set `DATABASE_URL`, `DLR_RABBITMQ_URL` and `DLR_RABBITMQ_MANAGEMENT_URL` as in the [CI configuration](.github/workflows/ci.yml). Run these checks from the repository root.

```bash
(cd backend && uv sync --frozen && uv run ruff check . && uv run mypy && uv run pytest)
(cd web && npm ci && npm run lint && npm run typecheck && npm run test && npm run build)
./scripts/check-platform-log-docs.sh
```

Run `./scripts/compose-smoke.sh` in a dedicated test environment with the required isolation. Report reproducible problems in [Issues](https://github.com/john-ops-lab/DataLinkRuntime/issues). Remove private paths, deployment addresses, credentials and business data from examples and logs.

[Product](docs/en/product.md) · [Architecture](docs/en/architecture.md) · [Current specs](openspec/specs) · [Releases](https://github.com/john-ops-lab/DataLinkRuntime/releases) · [Apache License 2.0](LICENSE)
