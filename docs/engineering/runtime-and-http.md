# 运行时与 HTTP

这份说明对应已经落地的代码，覆盖 Go HTTP 路由、Python HTTP、gRPC 边界、Kubernetes 工作负载观察以及两侧的启动与关闭。MCP、A2A 与 AgenticRAG 的业务细节不在本文展开。

## Gin

Go 对外 HTTP 在 `backend/internal/api/server.go`。`Handler()` 返回 `gin.New()` 的 Engine，由 `backend/cmd/alertflow/main.go` 里的标准库 `http.Server` 监听。默认地址是 `:8080`，Compose 映射为宿主机 `18080`。

路由如下：

| 方法 | 路径 | 含义 |
|---|---|---|
| GET | `/healthz` | 进程存活，返回 `{"status":"ok"}` |
| GET | `/readyz` | 就绪检查。2 秒超时内对数据库执行 `SELECT 1`，通过返回 200 `{"status":"ok"}`；失败返回 503 `{"status":"unavailable","database":"down"}`。只检查数据库，不检查 Kafka 或模型 |
| GET | `/api/v1/dashboard/summary` | 总览聚合：服务/目标/Episode 计数、最近 Episode、最近 30 分钟监控趋势（5 分钟分桶，最多 6 桶） |
| GET | `/api/v1/services` | 服务列表，支持 `limit`（默认 50，最大 200）、`offset`、`status`（NORMAL、ABNORMAL、UNKNOWN）和 `q`（对 name / service_key 做不区分大小写模糊匹配，输入中的 `%`、`_` 按字面处理） |
| POST | `/api/v1/services` | 创建 Service 及其监控目标，返回 201 |
| GET | `/api/v1/services/:service_id` | Service 详情，含 targets |
| PATCH | `/api/v1/services/:service_id` | 修改服务元数据（name、description、enabled） |
| DELETE | `/api/v1/services/:service_id` | 软删除服务：写入 `deleted_at`、服务与目标 enabled 置为 false；历史 Episode、点位和产物保留 |
| GET | `/api/v1/services/:service_id/targets` | 该服务下未删除的监控目标 |
| POST | `/api/v1/services/:service_id/targets` | 新增监控目标，返回 201 |
| GET | `/api/v1/services/:service_id/timeline` | 服务时间轴（最近 100 条） |
| POST | `/api/v1/services/:service_id/events` | 应用侧事件上报 |
| GET | `/api/v1/episodes` | Episode 列表，支持 `status`、`service_id`、`from`、`to`、`limit`（默认 20，最大 100）、`offset` |
| GET | `/api/v1/episodes/:episode_id` | Episode 详情 |
| GET | `/api/v1/episodes/:episode_id/timeline` | Episode 三区域时间轴；额外返回逐采样点 `monitor_points` |
| GET | `/api/v1/episodes/:episode_id/artifacts` | 产物全文，`type=INVESTIGATION` 或 `DIAGNOSIS_REPORT` |
| POST | `/api/v1/episodes/:episode_id/retry-diagnosis` | 重试诊断 |
| POST | `/api/v1/episodes/:episode_id/retry-archive` | 重试归档 |
| PATCH | `/api/v1/targets/:target_id` | 修改监控目标；字段全部可选，合并后按目标类型重新校验 |
| DELETE | `/api/v1/targets/:target_id` | 软删除监控目标，允许之后用同一 `target_key` 重建 |

JSON 对象仍用 `DisallowUnknownFields`。应用事件正文仍只读前 1MiB。方法不匹配返回 405。错误体仍是 `{"error_code","message"}`，删除类接口成功返回 204。

Episode 视图在本次交付中补充了 `service_name`、`updated_at`、`active_task_type` 与 `has_diagnosis_report`（`active_task_status` 等原有字段继续保留）；服务列表返回聚合后的 `monitor_status`，服务详情返回所有监控源中最新的 `last_check_at`；监控目标补充 `last_check_at`。

`GET /api/v1/episodes/:episode_id/timeline` 的 `monitor_points` 取该 Episode 起点之后最近 200 条监控采样，按 `point_seq` 升序返回，字段为 `point_seq`、`target_id`、`target_key`、`target_type`、`observed_at`、`check_status`、`status_class`、`error_class`（后两者取自 `diagnostic_fields`，缺省为空字符串）。没有采样点时返回 `[]`，不是 `null`；原有时间轴字段不变。

中间件：

- `X-Request-ID`：请求已带则沿用，否则生成。
- 访问日志：`slog` 记录方法、路径、状态码、耗时和 Request ID，不记录正文。
- Recovery：panic 变成 500 JSON，进程不退出。
- `SetTrustedProxies` 使用空列表，不信任转发头。

产物全文仍通过 `ArtifactSource.GetArtifact(*http.Request, ...)` 调 Python gRPC。未配置 agent 地址时返回 503 `AGENT_UNAVAILABLE`。

## 任务失败与监控自愈

Agent 的失败回调分两段：`error_code` 只放异常类型（服务端字段是 `varchar(100)`，超长会被截断），完整异常文本放 `error_message`（`text`）。Agent 日志会记录 traceback。

诊断任务进入 `RETRY_WAIT` 或 `FAILED` 时，Go 会把该任务占用的 `episode_input_versions` 退回 `PENDING` 并清空 `assigned_task_id`。否则后续采样会在 `ensureDiagnosisTask` 遇到 `INPUT_GAP: unprocessed input versions are not contiguous`，导致该服务监控永久停滞。

启动时 `backfillTasks` 还会自愈历史数据：把仍被 `FAILED` 任务占用（`ASSIGNED`）的输入版本退回 `PENDING`，使旧 Episode 能重新生成诊断任务。若 Agent 真实模型输出结构异常，任务会按重试策略重新排队，而不是让监控采样一直失败。

## Kubernetes 工作负载观察

基础健康采集范围为 `Deployment` 和 `StatefulSet`，namespace 由 Go Backend 统一配置，不在 target 里保存。使用独立单协程固定轮询，将到期目标按资源类型和超时分组 `List`；不使用 Informer / Watch。具体选择和任务见 [Kubernetes 批量轮询与诊断工具](../design/kubernetes-polling-and-tools.md)。

配置：

| 变量 | 默认 | 含义 |
|---|---|---|
| `ALERTFLOW_K8S_ENABLED` | `false` | 是否启用 Kubernetes 工作负载监控。Compose 默认关闭 |
| `ALERTFLOW_K8S_NAMESPACE` | `default` | 被观察工作负载所在 namespace |
| `ALERTFLOW_K8S_MCP_TOKEN` | 空 | Java → Go 只读取证工具共享 token；空值关闭 provider 路由 |

启用时 Go 使用 InClusterConfig 创建 client，不读取本地 kubeconfig。Kubernetes 清单里 Go 使用专用 ServiceAccount `alertflow-go`，Role 只授予工作负载 / ReplicaSet / Pod 的 get、list，以及 events 的 list 和 pods/log 的 get，无 watch、写操作或 Secrets 权限。清单内 namespace 默认 `alertflow`，与 Role 一致；裸进程默认仍为 `default`。没有集群却打开开关时，启动日志会给出明确错误，不会伪造工作负载故障。

监控目标：

- `target_type=KUBERNETES` 时，`address` 必须为空字符串，`config` 必须是 `{"resource_kind":"Deployment"|"StatefulSet","resource_name":"非空"}`。
- `interval_ms`、`timeout_ms` 为 0 时补默认值 10000、3000 毫秒；失败/恢复阈值沿用原有的 `>0` 校验。

HTTP/TCP 继续由固定 worker 池处理，K8s 目标不进入这个池。K8s 每个目标保留自己的 `interval_ms`，同一轮到期目标按 namespace（观察器固定）、kind、timeout 合并。各组顺序完成完整分页，本轮结束后再计算下一次到期时间，不启动重叠轮次或补跑积压 tick。

同一服务本轮的全部到期结果通过 `ApplyMonitorSamples` 在一个事务中更新，再聚合一次 MONITOR / Episode；任一到期目标本轮无法确定时，暂停该服务整批写入，其他服务继续。目标未到期时保留已有状态。

状态判定：

- `Deployment`：期望副本取 `spec.replicas`（为空视为 1）。期望为 0 视为健康；`availableReplicas >= desired` 健康；`Progressing=False` 且 reason 为 `ProgressDeadlineExceeded` 视为异常；其余副本不足视为异常，错误分类 `REPLICAS_UNAVAILABLE`。
- `StatefulSet`：期望副本取 `spec.replicas`（为空视为 1）。期望为 0 视为健康；`readyReplicas >= desired` 健康；否则异常，错误分类 `REPLICAS_UNAVAILABLE`。不比较 `updatedReplicas`。
- 控制器 `observedGeneration < generation` 时，本轮跳过该目标有效采样，避免旧副本或旧发布失败确认异常 / 恢复。
- 完整 List 成功且确实找不到已配置对象时，产生 `RESOURCE_NOT_FOUND` 业务失败采样，按失败阈值计数；分页未完成或查询失败不能据此判断资源缺失。

观察器自身错误（RBAC 拒绝、网络错误、超时、429/5xx、client 未初始化）不算业务失败：不提交该服务本轮采样，不推进连续失败 / 恢复次数或 `last_check_at`，只写结构化日志。UNKNOWN 不作为 NORMAL；本改造不把采集错误伪造为另一种应用异常。

`raw_result` 保存精简证据：kind、name、namespace、UID、generation / observed_generation、desired、ready、available、updated、conditions、observed_at。`diagnostic_fields` 写入 `status_class`、`error_class` 和 `state_fingerprint`。

`StateFingerprint` 是 `MonitorSample` 上的字符串字段，会写入 `diagnostic_fields`、参与 `MonitorField` 和输入哈希。指纹包含目标类型、归一化后的失败原因、期望副本、Ready/Available 等状态，不包含 `resourceVersion`、UID、时间戳和 labels。因此仅有 `resourceVersion` 变化不会产生新的输入版本；从 1/3 变为 2/3 这类状态变化会产生新版本。

局限：单 namespace、单集群；健康采集不额外读取 Pod、日志、节点或指标。采集失败保留最后确认的来源状态，不新增采集状态 UI 或跨来源有效期政策；运维应关注采集错误和最后采样时间。

## Kubernetes MCP 取证

启用 K8s 和共享 token 后，Go 的 `POST /internal/mcp/kubernetes` 提供只读 MCP JSON-RPC。Java 配置 `INTEGRATION_MCP_UPSTREAMS=kubernetes=http://alertflow:8080/internal/mcp/kubernetes`，用相同 `ALERTFLOW_K8S_MCP_TOKEN` 访问 Go。Agent → Java 继续使用现有 `ALERTFLOW_MCP_TOKEN` / `ALERTFLOW_MAIN_MCP_TOKEN`，这对 token 应与 Java → Go 的 token 不同。

主 Agent 可按需调用 `kubernetes.get_workloads`、`list_pods`、`get_events`、`get_logs`；先查询工作负载获得可信 target_id，再指定该目标的 Pod / 容器。原始 schema 包含运行时 `_context`，Agent 给模型的 schema 剥离该字段；实际调用由运行时强制注入任务编号、故障编号、代次和输入版本。Go 校验活动诊断任务及租约，只允许访问所属服务当前启用的目标；Pod 通过控制者 UID 关联。Knowledge Agent 不默认授予 K8s 工具。

日志默认最近 100 行、600 秒，最多 500 行、3600 秒、64 KiB；同名 Pod 读取期间被重建则丢弃结果并提示重查。工具有独立并发上限和十秒总预算，集合超过上限明确报错而不返回伪完整结果。工具查询只作为诊断证据，不写健康状态或采样计数；工具不可用时 Agent 记录未知并可继续诊断。

故障触发仍为 APP 异常 OR MONITOR 异常。两路都明确 NORMAL 才进入恢复待处理；最终诊断输入处理完成、无执行中的诊断任务后才 RESOLVED 并启动归档；归档任务成功才 ARCHIVED。应用没有上报恢复不能用“没有新告警”代替 NORMAL。

## FastAPI

Python HTTP 只在 `agent/src/alertflow_agent/http_app.py`。

| 方法 | 路径 | 含义 |
|---|---|---|
| GET | `/health/live` | 进程还在就返回 200，不查数据库或模型 |
| GET | `/health/ready` | runtime 已初始化、HTTP lifespan 已开始、gRPC 已启动、worker 已启动、未关闭，并且连接池能执行 `SELECT 1`。否则 503 |

它不实现 `SubmitTask`，也不提供 Service 或 Episode 接口。

## gRPC 边界

Go 的 `SubmitTask` 和 `GetArtifact` 发到 Java `:9091`，再转到 Python。Python 的系统 RPC 发到同一个 Java 端口，再转到 Go `:9090`。字段没有改。Python 侧仍是 `grpc.aio`，内部 deadline 是 30 秒。模型 HTTP 使用 runtime 持有的 `httpx.AsyncClient`，超时 60 秒。这些 gRPC 通道没有 TLS，只作为本地开发配置。

`InvokeAgent` 也在 Java `:9091`。Java 再用 A2A `message/send` 调用 Knowledge Agent。MCP 入口是 Java `http://integration:8081/mcp`。

## 启动和关闭

`python -m alertflow_agent` 进入 `runtime.serve()`，在同一个事件循环里启动：

1. 业务 `AsyncConnectionPool`，新连接注册 pgvector。
2. Checkpoint 用的另一个池：`autocommit`、`dict_row`、`search_path=cognitive, public`，然后 `AsyncPostgresSaver.setup()`。
3. 固定数量的 worker 协程和两秒一次的恢复扫描。
4. `grpc.aio` server。
5. Uvicorn。Uvicorn 自己的信号处理被关掉，只由 runtime 接收 SIGINT 和 SIGTERM。

关闭时先拒绝新的 `SubmitTask`，取消恢复扫描，不再给 worker 分配新任务，等待正在执行的任务。超时后取消剩余协程。取消不会把任务报成成功，也不会推进 `processed_input_version`。advisory lock 和它专用的连接在 `finally` 里释放。未完成的 receipt 留在 `ACCEPTED` 或 `RUNNING`，下次扫描可以再入队。

Go 侧的关闭是有界的：`main.go` 收到 SIGINT/SIGTERM 后，HTTP `Shutdown` 带 deadline（10 秒），gRPC 先 `GracefulStop`，超时后调用 `Stop()`；这些等待都结束后进程退出。Kubernetes 清单中 Go / Java / Python 的 `terminationGracePeriodSeconds` 设为 45 秒，与这个退出时间一致；Frontend 为 15 秒。

## Worker Pool

默认最多 4 个任务同时执行，队列容量 128。环境变量是 `AGENT_MAX_CONCURRENT_TASKS` 和 `AGENT_TASK_QUEUE_CAPACITY`。

`SubmitTask` 先把 receipt 写入 PostgreSQL。新任务再 `put_nowait`。队列满时不丢 receipt，保持 `ACCEPTED`，交给恢复扫描。同一个 `task_id` 已经在本进程队列或执行中时不再入队。

每个任务使用单独的 `AsyncConnection` 获取 `pg_advisory_lock`，锁键来自 `diagnosis:{episode_id}` 或 `archive:{episode_id}`。这条连接在持锁期间不归还连接池。同一 Episode 因此串行，不同 Episode 可以并行。`asyncio.Lock` 只防止本进程重复入队。

LangGraph 诊断图通过 `ainvoke` 执行。节点、路由、`query_timeline`、`search_faults`、四轮上限和 ScriptedModel 没有改。没有 `ALERTFLOW_LLM_API_KEY` 时仍走 ScriptedModel。

## 连接

| 用途 | 连接 |
|---|---|
| receipt、GetArtifact、恢复扫描 | 业务连接池 |
| 任务执行、advisory lock、产物和 FD | 该任务专用的 `AsyncConnection` |
| LangGraph Checkpoint | 独立的 autocommit 连接池和 `AsyncPostgresSaver` |

Checkpoint 不是调查文档或 FD 的权威存储。

## 端口和环境变量

| 变量 | 默认 | 作用 |
|---|---|---|
| `ALERTFLOW_HTTP_ADDR` | `:8080` | Go HTTP。Compose 发布为 `18080` |
| `ALERTFLOW_GRPC_ADDR` | `:9090` | Go gRPC，仅 Compose 网络内 |
| `ALERTFLOW_K8S_ENABLED` | `false` | 是否启用 Kubernetes Deployment / StatefulSet 监控。Compose 默认关闭 |
| `ALERTFLOW_K8S_NAMESPACE` | `default` | 被观察工作负载所在 namespace，由 Go 统一配置 |
| `AGENT_GRPC_ADDR` | `0.0.0.0:9000` | Python gRPC，不映射到宿主机 |
| `AGENT_HTTP_ADDR` | `0.0.0.0:8000` | Python FastAPI，不映射到宿主机 |
| `ALERTFLOW_GRPC_TARGET` | `127.0.0.1:9090` | Python 访问 Java gRPC。Java 再转发到 Go |
| `ALERTFLOW_AGENT_GRPC_TARGET` | 空则产物接口 503 | Go 访问 Java gRPC，Java 再访问 Python |
| `ALERTFLOW_LLM_API_KEY` | 空 | Python Agent 的模型 API Key。为空时使用 ScriptedModel，不调用真实模型 |
| `ALERTFLOW_LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI 兼容模型接口地址 |
| `ALERTFLOW_LLM_MODEL` | `gpt-4o-mini` | 模型名称 |
| `INTEGRATION_GRPC_ADDR` | `:9091` | Java gRPC |
| `INTEGRATION_HTTP_ADDR` | `:8081` | Java HTTP，不映射到宿主机 |
| `ALERTFLOW_KNOWLEDGE_ENABLED` | `false` | 为 `true` 时诊断图调用 Knowledge Agent。Compose 里还要加 `--profile knowledge` |
| `KNOWLEDGE_A2A_TOKEN` | 空 | Java 和 Knowledge Agent 的 Bearer token。空值会拒绝 A2A 调用 |
| `JAVA_TOOL_OPTIONS` | `-Xms128m -Xmx512m` | Integration 的 JVM 参数。Kafka 堆是 512m，Nacos 堆是 512m，三者容器上限都是 768m。Knowledge Agent 也是 768m，镜像固定到 rag `a41981c6265018e5a203e9340b3800686a31a37b` |
| `KNOWLEDGE_UPLOAD_MAX_BYTES` | `33554432` | 传给 Knowledge Agent 的单文件上限 |
| `KNOWLEDGE_INGEST_MAX_ATTEMPTS` | `5` | 传给 Knowledge Agent 的摄取尝试上限 |
| `KNOWLEDGE_AGENT_MODE` | `false` | Knowledge Agent 容器内设为 `true`。Legacy RAG 不设置 |
| `FAULT_PORT` | `18081` | Compose 中 fault 辅助服务发布到宿主机回环地址的端口，仅用于本地演练 |
| `ALERTFLOW_MCP_ENDPOINT` | 空 | Java MCP Gateway |
| `ALERTFLOW_DATABASE_URL` | 本地 5432 | 两侧共用一个实例、两个 schema |
| `AGENT_SHUTDOWN_TIMEOUT` | `20` | 等待正在执行的任务的秒数 |

镜像健康检查：Go 镜像访问容器内 `http://127.0.0.1:8080/healthz`，Python 镜像访问 `http://127.0.0.1:8000/health/live`（使用 Python 标准库，不另外安装 curl）；Java 镜像访问 `/actuator/health/liveness`。

## HTTP 故障演练

`deploy/fault.py` 是本地演练用的 HTTP 故障辅助服务。Compose 中服务名为 `fault`，容器内监听 `8081`，宿主机映射为 `127.0.0.1:${FAULT_PORT:-18081}:8081`，只绑定回环地址。

| 请求 | 行为 |
|---|---|
| `GET /health` | 未恢复时返回 500（正文 `down`），恢复后返回 200（正文 `ok`） |
| `POST /break` | 进入故障状态，幂等 |
| `POST /recover` | 恢复正常，幂等 |
| 其他 GET | 404 |
| 未知 POST | 404 |

手工演练（在宿主机执行）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18081/health   # 故障时 500，恢复后 200
curl -s -X POST http://127.0.0.1:18081/break
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18081/health   # 500
curl -s -X POST http://127.0.0.1:18081/recover
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18081/health   # 200
```

监控目标地址必须使用 Compose 网络内的 `http://fault:8081/health`，不能写 `localhost` 或 `127.0.0.1`。

`deploy/e2e.sh` 覆盖完整闭环：

1. 启动 Compose；`COMPOSE_PROFILES` 含 `knowledge` 或 `ALERTFLOW_KNOWLEDGE_ENABLED=true` 时一并启动 Knowledge Agent。
2. 以 `orders-api` 为前缀创建服务与 HTTP 目标 `http://fault:8081/health`（间隔 1000ms、超时 500ms、失败阈值 3、恢复阈值 2），`POST /break` 制造故障，等待真实采样确认服务 ABNORMAL 且恰好一个 ACTIVE Episode。
3. 提交应用侧 `DIAGNOSTIC_INFO` 事件，等待 Agent 任务 SUCCEEDED，校验 `investigation.md` 与 `diagnosis_report` 可读。没有模型 Key 时使用 ScriptedModel，脚本只验证链路，不宣称真实诊断质量。
4. `POST /recover` 并提交 `HEALTH_STATUS NORMAL` 事件，等待 Episode ARCHIVED。
5. 校验演练前已启用的监控目标被恢复；脚本创建的测试数据可整体销毁。
6. 仅当 `COMPOSE_PROFILES` 包含 `knowledge` 或 `ALERTFLOW_KNOWLEDGE_ENABLED=true` 时，才校验 FD 与 Knowledge 检索。

## 本地和 Compose

单元测试数据库是 `postgres://alertflow:alertflow@127.0.0.1:55433/alertflow?sslmode=disable`。

```bash
go test ./...
cd agent && uv sync && .venv/bin/python -m pytest -q tests
docker compose -f deploy/docker-compose.yml config
deploy/e2e.sh
```

`deploy/e2e.sh` 覆盖从 fault 辅助服务真实采样到 Episode 归档的闭环，步骤见上文「HTTP 故障演练」。Knowledge Agent 与 FD 校验只在显式启用时执行。脚本开始前先记录已经启用的 `service_monitor_targets.target_id`，只暂停这些行，退出时按这些 id 恢复。本次新建的目标不在这份名单里。SIGKILL 不会执行恢复。

Knowledge Agent 的上传上限和摄取尝试次数由 Compose 传入，默认 32MiB 和 5 次。`0` 或负数会在 Knowledge Agent 启动时被拒绝。索引刷新失败不会把已经 READY 的摄取任务改回 PENDING。这些命令是否在本次交付执行、真实结果如何，以交付报告为准；不要把未执行过的检查写成已经通过。Kubernetes 清单未在真实集群上运行验证。
