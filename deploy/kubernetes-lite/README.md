# Kubernetes Lite 本地开发部署

使用发布介质安装请参考[离线部署手册](INSTALL.md)。

将 Control、管理端、账号端、PostgreSQL、RabbitMQ 和一个常驻 Python Worker 部署到同一 Kubernetes 命名空间。需要能够拉取镜像的集群、可动态分配 PVC 的默认 StorageClass，以及从 Worker 到采集源和写入目标的网络连通性。

Python Lite 面向内部可信脚本。任务在同一个 Worker Pod 内串行执行，Pod 提供 CPU 和内存边界。脚本与 Worker 共享容器和 Unix 用户，因此仅向可信运维人员开放脚本编写权限。任务使用预装的 Python 库和 JSON 输入输出，适配器的动态依赖字段留空。使用现有凭据管理绑定业务 Token。脚本通过 `context.secrets.get("API_TOKEN")` 取值。

## 安装

从仓库根目录构建两个镜像。镜像与节点架构一致时可直接构建。使用 Colima 的 Docker 运行时启用 K3s 时，在同一 Docker context 中构建的镜像可直接供该集群使用。

```sh
docker --context colima-dlr-k8s build -f docker/control.Dockerfile -t dlr-control:dev .
docker --context colima-dlr-k8s build -f docker/web.Dockerfile -t dlr-web:dev .
```

其他集群可将镜像推到集群可访问的镜像仓库，并通过 Kustomize 的 `images` 配置指定版本。Lite Worker 与 Control 复用锁定的 Python 依赖和镜像，使用各自的启动命令。若部署到非 Colima 集群，将以下命令中的 context 换成目标集群。

首次在空命名空间创建 Secret。下面生成只用于此安装的随机凭据。用安全方式保管生成的本地文件，重复部署继续使用原 Secret、PostgreSQL PVC、RabbitMQ PVC 和 DLR 数据卷。

```sh
kubectl --context colima-dlr-k8s create namespace dlr-lite
umask 077
mkdir -p "$HOME/.config/dlr-lite"
dlr_lite_secret_file="$HOME/.config/dlr-lite/.env"
( set -o noclobber; python3 - <<'PY' > "$dlr_lite_secret_file"
import secrets
db, mq, admin, worker, key = (secrets.token_hex(32) for _ in range(5))
print(f"POSTGRES_PASSWORD={db}")
print(f"RABBITMQ_DEFAULT_PASS={mq}")
print(f"DATABASE_URL=postgresql+psycopg://dlr:{db}@postgres:5432/dlr")
print(f"DLR_RABBITMQ_URL=amqp://dlr:{mq}@rabbitmq:5672")
print(f"DLR_ADMIN_TOKEN={admin}")
print(f"DLR_WORKER_TOKEN={worker}")
print(f"DLR_MASTER_KEY={key}")
PY
)
kubectl --context colima-dlr-k8s -n dlr-lite create secret generic dlr-secrets --from-env-file="$dlr_lite_secret_file"
kubectl --context colima-dlr-k8s -n dlr-lite apply -k deploy/kubernetes-lite
kubectl --context colima-dlr-k8s -n dlr-lite get pods,pvc
```

本地凭据文件保存在仓库外，并使用仅当前用户可读的权限。数据库迁移由 Control 的 init container 执行。首次启动时，PostgreSQL 初始化期间可能看到迁移容器重试，数据库就绪后应继续启动。管理端和账号端使用独立入口，在两个终端开启本机转发。

```sh
kubectl --context colima-dlr-k8s -n dlr-lite port-forward svc/web 18080:80
kubectl --context colima-dlr-k8s -n dlr-lite port-forward svc/account-web 18081:80
```

通过管理端配置 Python 适配器，执行节点选择 `python-lite`。管理端使用安装时生成的 Admin Token。账号端使用 DLR 账号登录。保存新版脚本后，下一次执行会读取对应版本。

## 故障排查

| 现象 | 检查 |
| --- | --- |
| PVC 一直 Pending | 检查默认 StorageClass、卷分配事件和节点剩余空间 |
| Control init container 重启 | 查 `kubectl logs deploy/control -c migrate`，确认 PostgreSQL 就绪和连接配置正确 |
| Worker 离线或无法派发 | 查 `kubectl logs deploy/worker-lite`，核对 Control、RabbitMQ、Worker Token 以及配置中的 Worker 名称 |
| Python 找不到库 | 将依赖纳入自定义镜像并重新发布，保存脚本时保持动态依赖字段为空 |
| 任务连不上 API | 从集群核对目标的路由、DNS、TLS 和出站策略 |
| Pod 重建 | 保留原 Secret 和 PVC，等待 Worker 以原名称重新注册后执行一次小规模采集 |

本清单使用单节点或低频场景的单副本配置。主机兼容性由目标 Kubernetes 发行版和容器运行时决定。实际工作负载版本、处理时限和 API 访问条件需在目标集群验证。
