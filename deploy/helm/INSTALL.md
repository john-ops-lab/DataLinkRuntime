# 用 Helm 安装 DataLinkRuntime Kubernetes Lite

适用于在既有 Kubernetes 集群里，从空命名空间安装 DLR。发布介质包含 Control、Web、PostgreSQL、RabbitMQ 四个镜像。Control 镜像也用于迁移和 Python Lite Worker，两个 Web 入口共用 Web 镜像。安装会创建六个工作负载和四个 RWO PVC，默认申请 13 GiB。

Python Lite 在一个 Worker Pod 内串行运行可信 Python 脚本。适配器使用镜像预装的库、JSON 输入输出和现有凭据绑定。脚本与 Worker 共享容器和 Unix 用户，只向受信任的人员开放脚本编写权限。高可用和标准 Worker 沙箱有各自的部署路径。

## 1. 确认集群和下载物料

- Kubernetes API 最低为 1.26。使用与目标服务器版本兼容的 [Helm](https://helm.sh/docs/topics/version_skew/) 和 [kubectl](https://kubernetes.io/releases/version-skew-policy/) 客户端。按目标节点的实际架构选择发布介质。
- 每套 DLR 使用独立命名空间。预留可动态分配四个 PVC 的 StorageClass。若没有默认类，在部署 values 中填写 `persistence.storageClassName`。
- 操作端需要 Helm、kubectl 和 Python 3。经私库分发镜像的机器还需要 Docker，以及相应项目的推送权限。工作负载节点须能访问私库、信任其 HTTPS 证书，并具有拉取权限。
- 发布页有完整镜像包、Helm Chart、精简物料包和校验文件。完整镜像包内已有 Chart 和部署文件。仅使用已有私库镜像时，可以只下载精简物料包。

在下载目录执行以下命令。将 `DLR_ARCH` 设为所下载的介质和选定的节点架构。

```sh
DLR_VERSION=1.0.1
DLR_ARCH=arm64
DLR_BUNDLE="DataLinkRuntime-${DLR_VERSION}-k8s-${DLR_ARCH}"
sha256sum -c "$DLR_BUNDLE.tar.gz.sha256"
tar -xzf "$DLR_BUNDLE.tar.gz"
cd "$DLR_BUNDLE"
sha256sum -c SHA256SUMS.txt

DLR_ASSETS="$PWD/helm"
DLR_CHART="$DLR_ASSETS/datalinkruntime-$DLR_VERSION.tgz"
DLR_CONTEXT=your-kube-context
DLR_NAMESPACE=dlr-lite
DLR_RELEASE=datalinkruntime

kubectl --context "$DLR_CONTEXT" get nodes -L kubernetes.io/arch,kubernetes.io/os
kubectl --context "$DLR_CONTEXT" get storageclass
kubectl --context "$DLR_CONTEXT" create namespace "$DLR_NAMESPACE"
```

从精简物料包安装时，先核对发布页校验文件，再解压。将 `DLR_ASSETS` 指向解压后包含 Chart、values 和脚本的目录，执行相同的集群检查和命名空间创建命令。混合架构集群通过 values 的 `nodeSelector` 把六个工作负载固定到镜像对应的 Linux 节点。

## 2. 选择镜像分发方式

### A. 推送到私有镜像仓库

以 Harbor 或其他兼容 OCI Distribution 的仓库为例。先建项目，分别为发布者和 Kubernetes 配置推送权限及只读拉取权限。将下例的域名和项目替换为实际值。仓库地址使用同一个主机名和端口，`DLR_REPOSITORY` 额外包含项目路径。

```sh
DLR_REGISTRY=registry.example.com
DLR_REPOSITORY="$DLR_REGISTRY/dlr"

docker login "$DLR_REGISTRY"
docker image load -i images.tar
bash "$DLR_ASSETS/publish-images.sh" "$DLR_VERSION" "$DLR_REPOSITORY"
```

确认仓库中有 `control`、`web`、`postgres`、`rabbitmq` 的对应版本。为镜像开启不可变标签或通过仓库策略保留版本，升级使用新版本标签。用以下命令创建同命名空间的拉取 Secret，按提示输入只读账号及密码或令牌。Docker 的登录配置用于上传，Pod 的拉取凭据由 Kubernetes 节点使用。

```sh
python3 "$DLR_ASSETS/create-secrets.py" --context "$DLR_CONTEXT" \
  --namespace "$DLR_NAMESPACE" registry --registry "$DLR_REGISTRY"

DLR_VALUES="$DLR_ASSETS/values-private-registry.yaml"
```

私库 values 默认 `Always`，节点启动各容器时通过仓库解析镜像版本。私有 CA 需由运维在所有候选节点的容器运行时配置；打包机能登录不代表节点信任证书。私有 CA 的 containerd 配置可参考物料中的 `containerd-hosts.example.toml`。运维机同样需要信任仓库证书，或在 Helm 的仓库命令里显式指定 CA。

如需把 Chart 也存到同一个私有仓库，登录后上传。仓库项目必须允许该账号写入 Helm OCI 制品。

```sh
helm registry login "$DLR_REGISTRY"
helm push "$DLR_CHART" "oci://$DLR_REPOSITORY"
```

安装阶段可在已登录的 `helm upgrade --install` 命令中，把本地 Chart 参数换成 `"oci://$DLR_REPOSITORY/datalinkruntime"`，并加上 `--version "$DLR_VERSION"`。Helm 的仓库登录用于读取 Chart，应用镜像继续使用 Pod 的拉取 Secret。

### B. 在节点预导入镜像

在每个可能运行 DLR Pod 的节点执行与容器运行时匹配的命令，将完整镜像包中的 `images.tar` 导入：

```sh
# K3s 自带 containerd
sudo k3s ctr --namespace k8s.io images import images.tar

# 独立 containerd
sudo ctr --namespace k8s.io images import images.tar

# Docker 或 cri-dockerd
docker image load -i images.tar
```

核对导入的四个镜像与 `IMAGE-MANIFEST.txt` 一致。用 `DLR_VALUES="$DLR_ASSETS/values-preloaded.yaml"`，保留镜像前缀 `docker.io/dlr-offline` 和 `Never` 策略。此方式仍需要集群自己的基础组件、网络和存储。

## 3. 创建应用 Secret 并安装

首次安装时生成应用 Secret。请把本地凭据文件保存在私有目录并妥善备份。脚本拒绝覆盖已有 Secret 和凭据文件。

```sh
umask 077
DLR_SETTINGS="$HOME/.config/dlr-$DLR_NAMESPACE"
mkdir -p "$DLR_SETTINGS"

python3 "$DLR_ASSETS/create-secrets.py" --context "$DLR_CONTEXT" \
  --namespace "$DLR_NAMESPACE" app --env-file "$DLR_SETTINGS/app.env"
```

如果凭据文件已生成，但集群端创建 Secret 因网络或权限问题失败，修复后在原命名空间用同一个文件重试：

```sh
kubectl --context "$DLR_CONTEXT" -n "$DLR_NAMESPACE" create secret generic dlr-secrets \
  --from-env-file="$DLR_SETTINGS/app.env"
```

已有 Secret 管理流程时，可提前在同命名空间创建 `existingSecret`。它需要七个键 `POSTGRES_PASSWORD`、`RABBITMQ_DEFAULT_PASS`、`DATABASE_URL`、`DLR_RABBITMQ_URL`、`DLR_ADMIN_TOKEN`、`DLR_WORKER_TOKEN`、`DLR_MASTER_KEY`。内置数据库和 RabbitMQ 用户均为 `dlr`，数据库名也是 `dlr`。使用随机十六进制字符串作为数据库和队列密码，使 DSN 可直接使用该密码。分别使用 `postgresql+psycopg://dlr:<数据库密码>@postgres:5432/dlr` 和 `amqp://dlr:<队列密码>@rabbitmq:5672`。数据库迁移当前要求连接串中的密码使用 URL 安全字符。Chart 只保存 Secret 名称。

复制选定的示例 values 到私有目录。若要指定 StorageClass，在复制后的文件末尾增加 `persistence.storageClassName` 设置。按所选分发方式执行相应安装命令：

```sh
cp "$DLR_VALUES" "$DLR_SETTINGS/values.yaml"

# 私库镜像
helm upgrade --install "$DLR_RELEASE" "$DLR_CHART" \
  --kube-context "$DLR_CONTEXT" --namespace "$DLR_NAMESPACE" \
  -f "$DLR_SETTINGS/values.yaml" --set-string "images.repositoryPrefix=$DLR_REPOSITORY" \
  --wait --timeout 10m

# 或者使用节点已预导入镜像
helm upgrade --install "$DLR_RELEASE" "$DLR_CHART" \
  --kube-context "$DLR_CONTEXT" --namespace "$DLR_NAMESPACE" \
  -f "$DLR_SETTINGS/values.yaml" --wait --timeout 10m
```

Service 名称与现有 DLR 代理约定一致。一个命名空间只安装一套 DLR。已有 Kustomize 部署继续使用原入口维护，新 Helm 安装应选择空命名空间。迁移现有实例涉及备份、恢复及验证，需要另行安排。

## 4. 验证工作负载与首次运行

```sh
kubectl --context "$DLR_CONTEXT" -n "$DLR_NAMESPACE" get pods,pvc
kubectl --context "$DLR_CONTEXT" -n "$DLR_NAMESPACE" logs deployment/control -c migrate
kubectl --context "$DLR_CONTEXT" -n "$DLR_NAMESPACE" get pods \
  -o custom-columns='POD:.metadata.name,NODE:.spec.nodeName,IMAGE:.status.containerStatuses[*].imageID'
```

六个 Pod 应就绪，四个 PVC 应为 `Bound`。首装由 Control 的 `migrate` init container 执行数据库迁移。私库场景可查看任一 Pod 的 Events，确认所选节点拉取了目标镜像。生产验收要覆盖实际会调度 DLR 的节点池。

分别在两个终端使用本机转发，先设置本节使用的 context 和命名空间：

```sh
kubectl --context "$DLR_CONTEXT" -n "$DLR_NAMESPACE" port-forward svc/web 18080:80
kubectl --context "$DLR_CONTEXT" -n "$DLR_NAMESPACE" port-forward svc/account-web 18081:80
```

1. 打开 [管理端](http://127.0.0.1:18080)，用私有凭据文件中的 `DLR_ADMIN_TOKEN` 登录。确认 `python-lite` Worker 在线。账号端在 [本机 18081 端口](http://127.0.0.1:18081)，使用 DLR 平台账号。
2. 创建 Python Task，选 `python-lite`，输入下列脚本并手动运行一次。确认执行成功，日志出现 `first Helm run`，输出包含 `"ready": true`。
3. 验收后可参考镜像包的 `collect-example.py` 配置真实采集。源端、目标端和所需凭据由实际业务环境提供。先在隔离目标试跑并读回核对。

```python
import requests

def handle(context, value):
    print("first Helm run")
    return {"ready": True, "requests_installed": bool(requests.__version__)}
```

可选的 `ingress-account.example.yaml` 只指向账号端。在有 Ingress Controller 和有效证书的情况下，先复制到私有目录，替换 ingressClass、域名和同命名空间的 TLS Secret，再自行应用。管理端可继续通过受控网络或端口转发访问。

## 5. 升级、排障和卷保留

- 同一套实例重复部署时，保留 release 名称、命名空间、values、应用 Secret 和四个 PVC。备份数据库、消息队列、两个 DLR 数据卷及原 Master Key，再用目标版本的 Chart 执行同一条 `helm upgrade --install`。若曾设置 `images.tag`，需要随版本更新。Chart 与镜像用对应版本。
- 使用 `helm history` 查看版本。回退前确认数据库迁移兼容性及备份恢复方案。Helm 回退资源配置，数据库迁移由发布合同和备份恢复流程处理。
- `helm uninstall` 卸载工作负载并保留四个 PVC 和外部创建的 Secret。删除命名空间会删除其中的 PVC 和 Secret，实际存储是否保留取决于 PV 的回收策略。需要重新安装时使用原命名空间和原凭据，先核对现有数据的用途。

| 现象 | 检查 |
| --- | --- |
| `ImagePullBackOff` 或 `unauthorized` | 检查 Pod Events、values 的完整镜像地址、同命名空间的拉取 Secret 和项目拉取权限。节点需能解析私库并信任证书。 |
| `ErrImageNeverPull` | 检查调度节点和架构，确认已导入版本相同的四个镜像。若节点曾从私库拉取同一镜像，kubelet 的缓存凭据校验仍可能拒绝离线引用。按集群拉取策略保留私库方式，或在未从私库拉过这些镜像的候选节点预导入。 |
| PVC Pending | 检查 StorageClass、绑定模式、节点可用空间及 PVC Events。 |
| Control 一直 Init | 查看迁移日志、PostgreSQL 就绪状态及应用 Secret 的连接配置。 |
| Worker 不在线 | 检查 Worker 日志、RabbitMQ 和 Control 连通性、Worker Token。 |
