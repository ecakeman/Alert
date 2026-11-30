# Kubernetes 健康检测与诊断取证

Go 在固定间隔向 API Server 读取工作负载状态，负责判断服务是否异常。诊断需要解释原因时，Python 才通过 MCP 让 Go 读取当前工作负载、Pod、事件或日志。应用可以独立上报故障，两个来源共用一条故障处理流程。

## 配置对象

后端读取单个 YAML 文档，把一个应用服务和它负责的工作负载关联起来。例如：

```yaml
namespace: orders
services:
  - service_key: orders
    name: 订单服务
    authority_producer_id: orders-app
    targets:
      - target_key: api
        resource_kind: Deployment
        resource_name: orders-api
      - target_key: store
        resource_kind: StatefulSet
        resource_name: orders-db
```

`service_key` 是服务标识；`authority_producer_id` 须与应用事件的上报方一致。`target_key` 在服务内唯一，标记同一个工作负载。可另填 `target_name` 作为显示名，`is_required` 指定目标是否影响服务状态（默认 `true`）。`interval_ms` / `timeout_ms` 默认 `10000` / `3000`，`failure_threshold` / `recovery_threshold` 默认 `3` / `2`；写入文件的数值必须为正整数。可直接参考[完整示例](../../deploy/kubernetes-targets.example.yaml)。

| Go 配置 | 行为 |
|---|---|
| `ALERTFLOW_K8S_TARGETS_FILE` | 非空时在每次启动校验并同步整份 YAML，未设置时保留数据库中的服务和目标。设置文件即可导入，不要求开启集群访问 |
| `ALERTFLOW_K8S_ENABLED` | 默认 `false`。设为 `true` 才初始化 Kubernetes 客户端并运行轮询 |
| `ALERTFLOW_K8S_NAMESPACE` | 文件的 `namespace` 必填；若还指定了本变量，两者必须一致。无文件时使用该变量，亦未设置时使用 `default` |
| `ALERTFLOW_K8S_KUBECONFIG` | 可显式提供 kubeconfig。未设置时，启用的 Go 观察器使用集群内 ServiceAccount |
| `ALERTFLOW_K8S_CONTEXT` | 从上述 kubeconfig 选择 context；未填使用文件的 `current-context`。目标命名空间仍由目标文件或上述环境变量决定 |

启动时校验未知字段、重复项、资源类型和名称，再在单个数据库事务中同步服务、双来源状态和目标。已有服务必须匹配同一上报方。重复启动保留相同目标的 ID、采样历史和停用状态，允许更新采样间隔、阈值及显示名。要把一个键改指另一个命名空间、资源类型或资源名，应改用新的 `target_key`。碰到同名手动目标时不接管；配置冲突会回滚整份文件。

移除文件中的条目并重启，会软删除先前由文件创建的对应目标，保留历史与手动目标。`services: []` 明确表示退出全部文件管理的目标；移除 `ALERTFLOW_K8S_TARGETS_FILE` 只会跳过同步。文件不热加载。也可以不用文件，通过控制台/API 添加 Kubernetes 目标；两种方式共用数据表、采样器和任务取证范围。

默认本地 Compose 不需要也不读取 kubeconfig。确需在集群外观察时，使用[附加 Compose 配置](../../deploy/docker-compose.k8s.yml)，在仓库外准备一个仅供 Go 只读挂载的目录，里面包含 `targets.yaml` 和 `kubeconfig`。kubeconfig 的 API Server 地址必须从容器可达；证书、密钥和认证所依赖的文件须在容器内可读。命令从仓库根目录执行：

```bash
export ALERTFLOW_K8S_CONFIG_DIR=/absolute/path/to/alertflow-kubernetes
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.k8s.yml up -d --build
```

该覆盖文件会为 Go 打开监控。取证还需为 Go 和 Python 配置相同的非空 `ALERTFLOW_K8S_MCP_TOKEN`。在集群内部署时，改用[应用部署说明](../../deploy/k8s/README.md)中的 ServiceAccount、Role 与 ConfigMap。

## `List` 与 `Watch`

`List` 是一次获取集合的请求。例如 `GET /apis/apps/v1/namespaces/orders/deployments` 返回指定命名空间的 Deployment；数据分多页时，Go 使用同一次列表返回的 `continue` 游标取完后续页。`Watch` 会保持连接、持续接收资源变更。本项目采用周期 `List`，不启动 `Watch` 或 informer。

一个独立协程负责 Kubernetes 采集。若 `orders-api` 和 `billing-api` 都是 Deployment、本轮都到期且超时相同，一次 Deployment List（必要时分页）便可给两个目标采样。若 `orders-db` 是 StatefulSet，再执行一组 StatefulSet List。不同的超时分别组成请求组；同类型但未到期的目标不会被写成新采样。本轮完成后按目标间隔安排下轮，没有重叠轮次。HTTP/TCP 目标继续使用原有固定 worker 池。

| API Server 返回的情况 | 本轮判定 |
|---|---|
| Deployment | 期望副本数为零视为正常；否则 `Progressing=False/ProgressDeadlineExceeded` 记为失败，其余按 `availableReplicas >= desired` 判定 |
| StatefulSet | 期望副本数为零，或 `readyReplicas >= desired`，视为正常；否则失败 |
| 已完整读完所有页，没找到清单中指定的工作负载 | 记录 `RESOURCE_NOT_FOUND`，按正常的失败阈值计数 |
| API 拒绝访问、超时、分页失败，或控制器 `observedGeneration < generation` | 本轮无法确认，不推进失败/恢复计数，不刷新该服务的 `last_check_at` |

同一服务本轮所有到期资源都有结果时，Go 在一个事务中写入采样，再计算一次 `MONITOR` 和 Episode。若一项无法确认，跳过该服务的整批写入；其他服务可以继续。采集失败保留上次已确认的状态，排查时结合最近采样时间。每个目标按自己的连续失败/恢复阈值确认状态。任一启用且必需的目标异常则服务监控异常；全部启用且必需的目标都正常才确认恢复。

例如连续两轮看到副本不足，在阈值为 3 时还不能单凭这两次触发故障；第三次有效失败才算异常。相反，三次 API 超时也不能证明工作负载故障。原始点位保存精简副本数、generation、condition 等；诊断指纹排除 UID、时间戳和 resourceVersion，相同故障不会仅因采样时间不同而产生新诊断版本。

## 何时诊断、何时归档

| 条件 | Go 的动作 |
|---|---|
| 应用 `APP == ABNORMAL` 或监控 `MONITOR == ABNORMAL` | 创建或继续该服务的活动 Episode。新的有效输入形成诊断版本并按序处理 |
| 仅一路恢复，另一路异常或 `UNKNOWN` | 保持活动状态；没有应用新告警不能当作应用恢复 |
| `APP == NORMAL` 且 `MONITOR == NORMAL` | 进入恢复待处理。最终诊断输入处理完、无活动诊断任务后，转为 `RESOLVED` 并创建归档任务 |
| 归档成功 | 转为 `ARCHIVED` |

应用通过 `HEALTH_STATUS` 上报异常和恢复；`DIAGNOSTIC_INFO` 是活动 Episode 的补充材料。读取 MCP 证据不写健康采样，不改变上述门槛。

## 诊断 MCP 工具

Python 从 `ALERTFLOW_K8S_MCP_ENDPOINT` 获取 Go 的只读工具，主诊断流程看到的名称带有 `kubernetes.` 前缀。主流程在进程内使用 MCP 客户端直连 Go；Python 的 `POST /mcp` 可供持相应凭据的外部调用方使用。集群身份只在 Go；给 Knowledge Agent 分配 MCP 身份不会授予它集群现场工具。

| 工具 | 模型可以提供的参数 | 返回的信息 |
|---|---|---|
| `kubernetes.get_workloads` | 无 | 本次故障服务已启用的 Kubernetes 工作负载及其 `target_id`、当前副本和条件 |
| `kubernetes.list_pods` | `target_id` | 对应工作负载拥有的 Pod、容器、重启及终止状态 |
| `kubernetes.get_events` | `target_id`，可选 `pod_name` | 对应工作负载或所属 Pod 的事件 |
| `kubernetes.get_logs` | `target_id`、`pod_name`、`container`，可选 `previous`、`tail_lines`、`since_seconds` | 指定容器近期日志，以及是否截断 |

模型先从 `get_workloads` 获得目标 ID，再按需要查询。运行时在实际请求中加入 `_context`（任务 ID、Episode ID、执行代次和输入版本）。Go 每次校验当前诊断租约、服务与其目标，按控制器 UID 核实 Deployment → ReplicaSet → Pod 或 StatefulSet → Pod 的归属。调用方不能通过 `namespace`、任意 URL 或资源名扩大范围。

Go 为取证保留 4 个并发位置，单次请求的总预算为 10 秒，限制返回的对象数量。日志默认最近 100 行、600 秒，上限 500 行、3600 秒、64 KiB；读取时同名 Pod 被重建会丢弃结果并要求重查。工具不可用或证据不完整时，诊断应保留未知项，不能据此推断服务健康或根因。项目的本地模拟客户端和临时数据库测试可验证这些约束，不代表已进行真实集群测试或评估模型诊断质量。
