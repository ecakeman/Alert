# 在 Kubernetes 中部署 AlertFlow

本目录部署三个应用：Go 管理服务、采集健康状态并派发任务；Python 执行诊断和归档；Frontend 提供控制台。它们可以部署在 Kubernetes 内，但不必监控集群才能启动。只想本地体验时，请使用[默认 Compose](../docker-compose.yml)，不需要集群或模型密钥。

| Service | 集群内端口 | 用途 |
|---|---|---|
| `frontend` | `80` | 控制台，Nginx 将 `/api/` 转发到 `alertflow:8080` |
| `alertflow` | HTTP `8080`，gRPC `9090` | HTTP API、只读 Kubernetes MCP provider、Python 回调 |
| `agent` | HTTP `8000`，gRPC `9000` | 就绪检查、MCP 入口、接收任务和读取产物全文 |

## 准备配置

准备集群可访问的 MySQL 8.4、Chroma 1.5.9、Kafka 和 Redis。创建 `alertflow_system` 与 `alertflow_cognitive` 两个数据库，将 Go DSN 和 Python URL 分别写入示例 Secret 中的 `GO_DATABASE_DSN` 和 `AGENT_DATABASE_URL`，在 Agent ConfigMap 中配置 `CHROMA_URL`。Go 启动时用 Goose 初始化两库的项目表，Python 账号只需操作认知库，包含创建检查点表和索引。示例通过系统信任的 CA 校验 MySQL 的 TLS 证书。使用内部 CA 时，将证书挂入容器并配置相应的信任路径。Chroma 要有持久卷且只对受信任的应用开放。预建 Kafka topic `alertflow.agent-task-ready.v1`。Redis 用作短期查询缓存。[存储部署说明](../../docs/engineering/mysql-chroma.md)

从源码构建并推送能被集群拉取的镜像。以下在仓库根目录执行，将 `REGISTRY` 和 `TAG` 换成自己的值，再对应修改 [40-deployments.yaml](40-deployments.yaml) 的三个 `image` 字段：

```bash
export REGISTRY=my-registry.example/team TAG=my-build
docker build -f deploy/Dockerfile.backend -t "$REGISTRY/alertflow-backend:$TAG" .
docker build -f deploy/Dockerfile.agent -t "$REGISTRY/alertflow-agent:$TAG" agent
docker build -f frontend/Dockerfile -t "$REGISTRY/alertflow-frontend:$TAG" frontend
docker push "$REGISTRY/alertflow-backend:$TAG"
docker push "$REGISTRY/alertflow-agent:$TAG"
docker push "$REGISTRY/alertflow-frontend:$TAG"
```

`00-namespace.yaml` 创建 `alertflow` 命名空间及 `alertflow-go` ServiceAccount。[secret.example.yaml](secret.example.yaml) 给出所需字段，把填好的 Secret 保存在仓库外。模型密钥留空时，Python 使用脚本模型。Python 通过 `ALERTFLOW_GRPC_TARGET=alertflow:9090` 访问 Go，Go 通过 `ALERTFLOW_AGENT_GRPC_TARGET=agent:9000` 调用 Python，这两个值已在 [20-configmap.yaml](20-configmap.yaml) 中配置。

```bash
kubectl apply -f deploy/k8s/00-namespace.yaml
kubectl apply -f /path/to/alertflow-secrets.yaml
kubectl apply -f deploy/k8s/10-rbac.yaml
kubectl apply -f deploy/k8s/20-configmap.yaml
kubectl apply -f deploy/k8s/30-services.yaml
kubectl apply -f deploy/k8s/40-deployments.yaml
```

逐个应用这些文件，避免把示例 Secret 提交给集群。各个 Deployment 均为单副本、`Recreate` 策略；升级时会有短暂中断。

## 配置要监控的工作负载

从[目标文件示例](../kubernetes-targets.example.yaml)填写自己的服务键、应用上报方、目标键及 Deployment / StatefulSet 名称。示例中的 `orders` 只是工作负载所在的命名空间，并不会被 AlertFlow 创建。每个 Go 实例只观察一个命名空间。

如果工作负载位于 `alertflow`，把目标文件的 `namespace` 设为 `alertflow`，现有 [Role 和 RoleBinding](10-rbac.yaml) 即可使用。如果工作负载位于别处，把这两个 RBAC 资源的 `metadata.namespace` 改为目标命名空间；RoleBinding 中的 `subjects[].namespace` 仍是 `alertflow`。Go 所需权限为工作负载、ReplicaSet、Pod 的 `get/list`、Events 的 `list` 和 `pods/log` 的 `get`。Python 和 Frontend 不挂载集群凭据。

Go Deployment 已预留名为 `alertflow-k8s-targets` 的 ConfigMap 卷。将清单作为 `targets.yaml` 挂载，将 Go ConfigMap 中的命名空间与文件对齐，然后重启 Go：

```bash
kubectl -n alertflow create configmap alertflow-k8s-targets \
  --from-file=targets.yaml=/path/to/targets.yaml --dry-run=client -o yaml | kubectl apply -f -

# 以下假设目标在 alertflow，其他命名空间请同步改这里与 RBAC。
kubectl -n alertflow patch configmap alertflow-go-config --type merge -p \
  '{"data":{"ALERTFLOW_K8S_ENABLED":"true","ALERTFLOW_K8S_NAMESPACE":"alertflow","ALERTFLOW_K8S_TARGETS_FILE":"/etc/alertflow/kubernetes/targets.yaml"}}'
kubectl -n alertflow rollout restart deployment/alertflow
```

目标文件在启动时整份校验、一次事务写入。后续修改文件也需要更新 ConfigMap 并重启 Go。重复读取不会改变目标 ID 和历史；文件管理的目标从列表移除后会软删除，手动创建的目标仍保留。已有服务的 `authority_producer_id` 必须与文件一致；同名手动目标或把旧键改指另一个工作负载会导致启动失败。没有文件时，可从控制台或 API 添加目标。只想先导入文件时，可以保持 `ALERTFLOW_K8S_ENABLED=false`，此时不会访问集群。

周期检测用固定的工作负载 List 请求；只有诊断需要更多信息时，Python 才调用 Go 的工具读取 Pod、事件或有限日志。启用取证时，将非空的 `ALERTFLOW_K8S_MCP_TOKEN` 写入应用 Secret，重新启动 Go 和 Python。两者读取同一个字段，Python 只获得工具访问凭据。集群外运行 Go 的 kubeconfig 配置请见[采集与取证说明](../../docs/design/kubernetes-polling-and-tools.md)。

## 查看运行状态

```bash
kubectl -n alertflow get deploy,svc,pods
kubectl -n alertflow logs deploy/alertflow --tail=100
kubectl -n alertflow logs deploy/agent --tail=100
kubectl -n alertflow port-forward svc/frontend 13000:80
```

访问 `http://127.0.0.1:13000`。应用使用 ClusterIP；控制台只面向可信环境。探针的含义：

| 应用 | 存活 | 就绪 |
|---|---|---|
| Go | `/healthz` | `/readyz`，检查数据库 |
| Python | `/health/live` | `/health/ready`，检查运行时、gRPC、worker 和数据库 |
| Frontend | `/healthz` | `/healthz` |

Go 日志中的 `kubernetes configuration` 表示目标文件或数据库同步失败；`kubernetes observer unavailable` 或 `kubernetes observation unavailable` 则应检查凭据、API Server 连通性、RBAC 和最近采样时间。读取失败不会被写成一次工作负载故障。

可选 Knowledge Agent 不在本目录部署。需要知识检索时，为 Python 设置 `ALERTFLOW_KNOWLEDGE_ENABLED=true`、外部服务的 `KNOWLEDGE_A2A_URL` 与 `KNOWLEDGE_A2A_TOKEN`，见[知识服务说明](../../docs/design/knowledge-agent-integration.md)。这些清单是部署示例，未在真实 Kubernetes 集群运行验证。
