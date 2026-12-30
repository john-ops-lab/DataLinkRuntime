# DataLinkRuntime 1.0.0 Kubernetes Lite 离线部署手册

Helm 安装、私库上传与拉取凭据见随包的 `helm/INSTALL.md`，也可查阅[代码仓库的 Helm 部署手册](https://github.com/john-ops-lab/DataLinkRuntime/blob/main/deploy/helm/INSTALL.md)。

## 1. 准备目标集群

本手册用于在已有 Kubernetes 集群中新安装 DLR。整套部署包括 Web、Account Web、Control、一个 Python Lite Worker、PostgreSQL 和 RabbitMQ。需要命名空间内的部署权限、默认动态 StorageClass，以及能为四个 PVC 分配存储。默认请求合计 13 GiB，另预留镜像和运行空间。

按**实际运行 Pod 的节点**选择镜像架构。节点 `uname -m` 为 `aarch64` 时选 `arm64`，为 `x86_64` 时选 `amd64`。查阅发布附件所列架构及验收范围。混合架构集群应将所有 DLR 工作负载固定到该包对应的节点，并在可能运行这些 Pod 的节点预导入镜像。集群安装介质、集群组件和存储驱动由既有 Kubernetes 环境提供。

Python Lite 面向内部可信脚本。每个任务在同一个 Worker Pod 内用独立子进程执行，并发数为 1。CPU、内存由 Pod 配额限制。适配器可使用 JSON 数据、现有业务凭据和镜像预装的库。适用的触发方式为手动、定时和 Webhook。将动态依赖字段留空。脚本与 Worker 共享容器和 Unix 用户，请仅开放给受信任的脚本维护者。

## 2. 校验与导入

以所下载的镜像包为准。在目标节点或集群运维机执行以下命令。压缩包中包含四个镜像，Control 和 Lite Worker 共用一个，两个 Web 入口共用一个，另外两个为 PostgreSQL 与 RabbitMQ。

```sh
sha256sum -c DataLinkRuntime-1.0.0-k8s-arm64.tar.gz.sha256
tar -xzf DataLinkRuntime-1.0.0-k8s-arm64.tar.gz
cd DataLinkRuntime-1.0.0-k8s-arm64
sha256sum -c SHA256SUMS.txt
```

按节点容器运行时选择导入方式。K3s 默认使用内置 containerd。Colima 启动时选择 Docker 运行时的 K3s 使用对应的 Docker daemon。

```sh
# K3s 内置 containerd。在运行 Pod 的节点执行
sudo k3s ctr --namespace k8s.io images import images.tar
sudo k3s ctr --namespace k8s.io images list

# Kubernetes 节点使用独立 containerd
sudo ctr --namespace k8s.io images import images.tar

# Kubernetes 节点使用 Docker 或 cri-dockerd
docker image load -i images.tar

# Mac 开发环境使用 Colima 提供的 Docker
docker --context your-docker-context image load -i images.tar
```

检查镜像名与 `IMAGE-MANIFEST.txt` 一致。清单设置 `imagePullPolicy: Never`，使用本节点已导入的镜像。集中分发时，可将镜像推送到内部镜像库，在部署清单中更新全部镜像地址和拉取策略，并按需配置拉取凭据。建议为更新使用新版本标签，保留上一版介质。

## 3. 创建命名空间和密钥

将 `DLR_KUBE_CONTEXT` 换成目标 Kubernetes context，确认节点与默认 StorageClass。以下命令为**空命名空间**生成随机密钥。重复部署沿用原 Secret 和 PVC。若选择其他命名空间，后续命令统一用同一名称。

```sh
DLR_KUBE_CONTEXT=your-kube-context
DLR_NAMESPACE=dlr-lite
kubectl --context "$DLR_KUBE_CONTEXT" get nodes,storageclass
kubectl --context "$DLR_KUBE_CONTEXT" create namespace "$DLR_NAMESPACE"

umask 077
mkdir -p "$HOME/.config/dlr-lite"
DLR_SECRET_FILE="$HOME/.config/dlr-lite/.env"
( set -o noclobber; python3 - <<'PY' > "$DLR_SECRET_FILE"
from secrets import token_hex

db, mq, admin, worker, key = (token_hex(32) for _ in range(5))
print(f"POSTGRES_PASSWORD={db}")
print(f"RABBITMQ_DEFAULT_PASS={mq}")
print(f"DATABASE_URL=postgresql+psycopg://dlr:{db}@postgres:5432/dlr")
print(f"DLR_RABBITMQ_URL=amqp://dlr:{mq}@rabbitmq:5672")
print(f"DLR_ADMIN_TOKEN={admin}")
print(f"DLR_WORKER_TOKEN={worker}")
print(f"DLR_MASTER_KEY={key}")
PY
) &&
kubectl --context "$DLR_KUBE_CONTEXT" -n "$DLR_NAMESPACE" create secret generic dlr-secrets \
  --from-env-file="$DLR_SECRET_FILE"
```

妥善保管本地密钥文件。已保存的业务凭据依赖同一 Master Key。升级前备份密钥、数据库、队列及两个 DLR 卷。

## 4. 部署与访问

```sh
kubectl --context "$DLR_KUBE_CONTEXT" -n "$DLR_NAMESPACE" apply -k manifests
kubectl --context "$DLR_KUBE_CONTEXT" -n "$DLR_NAMESPACE" rollout status statefulset/postgres --timeout=300s
kubectl --context "$DLR_KUBE_CONTEXT" -n "$DLR_NAMESPACE" rollout status statefulset/rabbitmq --timeout=300s
kubectl --context "$DLR_KUBE_CONTEXT" -n "$DLR_NAMESPACE" rollout status deployment/control --timeout=300s
kubectl --context "$DLR_KUBE_CONTEXT" -n "$DLR_NAMESPACE" rollout status deployment/worker-lite --timeout=300s
kubectl --context "$DLR_KUBE_CONTEXT" -n "$DLR_NAMESPACE" get pods,pvc
```

确认六个 Pod 各为 `1/1`，四个 PVC 为 `Bound`。Control 的 `migrate` init container 执行数据库迁移。在两个终端分别打开本地端口转发。每个终端都先设置第 3 节的 `DLR_KUBE_CONTEXT` 和 `DLR_NAMESPACE`。

```sh
kubectl --context "$DLR_KUBE_CONTEXT" -n "$DLR_NAMESPACE" port-forward svc/web 18080:80
kubectl --context "$DLR_KUBE_CONTEXT" -n "$DLR_NAMESPACE" port-forward svc/account-web 18081:80
```

打开 [管理端](http://127.0.0.1:18080)，使用本地密钥里的 `DLR_ADMIN_TOKEN` 登录。打开 [账号端](http://127.0.0.1:18081) 时使用平台账号。对外开放时，为两个入口分别设置访问策略，保留其现有代理边界。

## 5. 第一次采集

1. 在管理端新建 Python 适配器，运行节点选择 `python-lite`。可先保存返回固定 JSON 的脚本，运行一次并查看日志和输出。
2. 参考包里的 `collect-example.py`。该示例分页读取 `/assets`，将字段映射后写入 `/records`。按实际 API 修改字段、路由、分页和写入方式。测试优先写入可读回的隔离目标。
3. 在运行配置中提供 `source_url`、`target_url`，并绑定 `SOURCE_TOKEN`、`TARGET_TOKEN`。脚本部署于集群内，API 地址须能从 Worker Pod 访问。
4. 点击运行一次，检查执行记录中的条数和日志，再从目标系统读回核对唯一标识与关键字段。确认后按需启用定时。

## 6. 排障和维护

| 现象 | 检查项 |
| --- | --- |
| `ErrImageNeverPull` | 核对调度节点是否导入了该架构的四个镜像，名称和标签须与清单一致 |
| PVC Pending | 核对默认 StorageClass、事件与可用存储 |
| Control 卡在迁移 | 查 `kubectl logs deploy/control -c migrate`，确认数据库就绪和连接配置 |
| Worker 离线 | 查 `kubectl logs deploy/worker-lite`，核对 Worker 名称、Token、Control 和 RabbitMQ |
| API 采集报错 | 核对 Worker 到源和目标的出站网络、DNS、TLS、Token 和分页合同 |
| Worker Pod 重建 | 保留 PVC，等待 `python-lite` 以相同名称重注册后试跑 |
| 需要全功能标准 Worker | 使用同一版本的现有 Compose 安装路径和标准沙箱环境 |

Lite Worker 的常规重试和租约恢复沿用现有执行记录。派发事故的人工恢复仍以标准 Worker 工作流为范围。标准 Worker 和 Lite Worker 使用独立名称。现有 Compose 环境切换为 Kubernetes Lite 属于新的部署场景，先经验证再搬迁业务配置与凭据。已有 Compose 用户升级前可参考 [v0.9.0 升级指南](https://github.com/john-ops-lab/DataLinkRuntime/blob/v0.9.0/docs/zh-CN/releases/v0.9.0.md)。

相关平台文档：[K3s 离线安装](https://docs.k3s.io/installation/airgap) · [Kubernetes 容器镜像](https://kubernetes.io/docs/concepts/containers/images/)
