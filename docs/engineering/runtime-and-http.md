# 运行时与 HTTP 接口

AlertFlow 的控制台通过 Go API 查询服务、上报应用事件和查看故障。Go 负责采样、Episode 状态及任务派发；Python 负责调查、诊断报告和归档。二者直接通过 gRPC 交互，浏览器只需访问 Frontend。

## 本地启动

在仓库根目录运行：

```bash
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml ps
curl -fsS http://127.0.0.1:18080/readyz
```

控制台 `http://127.0.0.1:13000`，Go API `http://127.0.0.1:18080`。这两个端口和演练服务的 `18081` 分别可用 `FRONTEND_PORT`、`API_PORT` 和 `FAULT_PORT` 修改。默认 Compose 启动 MySQL 8.4、Chroma、Kafka 和 Redis。`kafka-init` 创建任务 topic 后正常退出。Kubernetes、真实模型和 Knowledge Agent 都是可选项。

| 调用方 → 接收方 | Compose 中的目的地 | 作用 |
|---|---|---|
| 浏览器 → Frontend → Go | `frontend:80` → `alertflow:8080` | 访问控制台及 `/api/v1` |
| Go → Python | `agent:9000` | `SubmitTask` 派发任务；`GetArtifact` 读取调查记录或报告 |
| Python → Go | `alertflow:9090` | 读取本次任务的输入、查询时间轴、续租、登记产物及回报执行结果 |
| Python → Go（可选） | `http://alertflow:8080/internal/mcp/kubernetes` | 获取工具目录、按需读取集群现场 |
| 授权工具调用方 → Python（可选） | `http://agent:8000/mcp` | Python 的 MCP 入口，依调用方身份限定可见工具 |
| Python → Knowledge Agent（可选） | `KNOWLEDGE_A2A_URL` | 读取 Agent Card、通过 A2A 检索带来源的知识片段 |

## Go HTTP

以下业务路径以 `/api/v1` 开头。创建成功通常返回 `201`，服务或目标软删除成功返回 `204`；管理接口错误返回含 `error_code`、`message` 的 JSON。访问日志记录 `X-Request-ID`，请求没带时由服务生成。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/dashboard/summary` | 服务、目标及 Episode 数量，近期故障与采样趋势 |
| GET / POST | `/services` | 列出服务或创建服务及初始监控目标。列表支持 `status`、`q`、`offset` 和 `limit`（默认 50，最大 200） |
| GET / PATCH / DELETE | `/services/:service_id` | 详情、修改名称/描述/启用状态、软删除；保留故障与采样历史 |
| GET / POST | `/services/:service_id/targets` | 查看该服务未删除的目标，或添加 HTTP、TCP、Kubernetes 目标 |
| PATCH / DELETE | `/targets/:target_id` | 更新或软删除目标 |
| GET | `/services/:service_id/timeline` | 最近的服务时间轴记录 |
| POST | `/services/:service_id/events` | 权威应用上报 `HEALTH_STATUS` 或 `DIAGNOSTIC_INFO` |
| GET | `/episodes` | 可按 `status`、`service_id`、RFC 3339 的 `from` / `to` 过滤；支持 `offset`、`limit`（默认 20，最大 100） |
| GET | `/episodes/:episode_id` | 查看双来源状态、故障状态、输入版本及当前任务 |
| GET | `/episodes/:episode_id/timeline` | 故障时间轴及逐次监控采样 `monitor_points` |
| GET | `/episodes/:episode_id/artifacts` | `?type=INVESTIGATION` 读取调查记录；`?type=DIAGNOSIS_REPORT` 读取诊断报告 |
| POST | `/episodes/:episode_id/retry-diagnosis`、`/episodes/:episode_id/retry-archive` | 手动重试相应任务 |

`producer_id` 必须与服务的 `authority_producer_id` 匹配。应用用 `HEALTH_STATUS` 明确上报 `ABNORMAL` 或 `NORMAL`；`DIAGNOSTIC_INFO` 把补充材料附在已有的活动 Episode 上。一次事件重试应使用原来的 `event_id` 和正文。

Go 的 `GET /healthz` 表示进程存活；`GET /readyz` 在两秒内执行数据库 `SELECT 1`，失败返回 `503`。只读工具使用另外的 `POST /internal/mcp/kubernetes` 路由，设置 `ALERTFLOW_K8S_MCP_TOKEN` 后才注册。工具端点与管理 API 的作用域不同，见[批量轮询与诊断取证](../design/kubernetes-polling-and-tools.md)。

## Python、任务与归档

Python 使用同一个进程提供 gRPC 和 HTTP。`GET /health/live` 返回进程存活；`GET /health/ready` 检查运行时、HTTP 生命周期、gRPC、worker 与数据库连接，未就绪或正在关闭时返回 `503`。`POST /mcp` 是独立的工具入口。诊断图使用同进程的 MCP 客户端访问 Go，工作负载目标和集群凭据都由 Go 管理。

Go 在事务中保存 Episode、输入版本和待发送事件，再把任务通知写到 Kafka。Go 消费者校验任务代次，通过 gRPC 调 Python，收到接受或重复确认后提交 offset。Python 先持久化 receipt，再投递给 worker；队列满时保留 receipt，由恢复扫描重新入队。默认 4 个并发任务、队列容量 128。任务锁、租约和执行代次负责区分重复投递与过期结果。

诊断任务按输入版本读取证据，写调查记录和诊断报告，并向 Go 登记产物。`APP` 或 `MONITOR` 任一路异常就能启动诊断。只有两路都明确恢复为 `NORMAL`、最终输入已经处理且没有活动诊断任务，Episode 才能进入 `RESOLVED` 并启动归档；归档成功后才是 `ARCHIVED`。看不到新的告警不能代替应用的恢复事件。

`alertflow_system` 保存服务、状态、任务与产物引用。`alertflow_cognitive` 保存回执、产物正文、故障文档和 LangGraph 检查点。检查点使用独立连接池。停止时 Python 拒绝新任务，等待正在执行的任务，超时后保留未完成回执供下次恢复。Go 为 HTTP 和 gRPC 分别设置最多 10 秒的优雅退出时间。

## 配置

| 变量 | 谁读取 | 用途 |
|---|---|---|
| `ALERTFLOW_DATABASE_URL` | Go | go-sql-driver DSN，默认选 `alertflow_system` 库，启用 `parseTime=true` |
| `ALERTFLOW_DATABASE_URL` | Python | `mysql://user:password@host:3306/alertflow_cognitive`，供 Agent 业务连接及 LangGraph saver 使用 |
| `CHROMA_URL` | Python、可选 Knowledge | 私有 Chroma HTTP(S) 服务地址，Compose 内为 `http://chroma:8000` |
| `CHROMA_HTTP_TIMEOUT_SECONDS` | Python、可选 Knowledge | Chroma 请求超时，默认 10 秒 |
| `ALERTFLOW_KAFKA_BROKERS`、`ALERTFLOW_KAFKA_TOPIC` | Go | 任务通知；默认 topic 为 `alertflow.agent-task-ready.v1` |
| `ALERTFLOW_REDIS_URL` | Go | 可选的短期查询缓存 |
| `ALERTFLOW_AGENT_GRPC_TARGET`、`ALERTFLOW_GRPC_TARGET` | 分别为 Go、Python | 分别指向 `agent:9000` 和 `alertflow:9090`；前者为空时 Go 不分派任务，产物接口返回 `503` |
| `ALERTFLOW_K8S_ENABLED`、`ALERTFLOW_K8S_TARGETS_FILE` | Go | 开启批量轮询、指定服务和工作负载清单。默认关闭；详见[配置与示例](../design/kubernetes-polling-and-tools.md) |
| `ALERTFLOW_K8S_MCP_ENDPOINT`、`ALERTFLOW_K8S_MCP_TOKEN` | Python；token 也供 Go 校验 | 允许主诊断流程从 Go 获取现场证据 |
| `ALERTFLOW_MAIN_MCP_TOKEN`、`KNOWLEDGE_AGENT_MCP_TOKEN` | Python MCP 入口 | 独立的主调用方和知识服务调用方凭据；知识服务身份不获 Kubernetes 工具权限 |
| `ALERTFLOW_KNOWLEDGE_ENABLED`、`KNOWLEDGE_A2A_URL`、`KNOWLEDGE_A2A_TOKEN` | Python | 默认关闭知识检索；Compose 内置选项见[知识服务说明](../design/knowledge-agent-integration.md) |
| `ALERTFLOW_LLM_API_KEY`、`ALERTFLOW_LLM_BASE_URL`、`ALERTFLOW_LLM_MODEL` | Python | 配置真实模型。密钥为空时使用脚本模型，适合验证项目闭环 |
| `AGENT_MAX_CONCURRENT_TASKS`、`AGENT_TASK_QUEUE_CAPACITY`、`AGENT_SHUTDOWN_TIMEOUT` | Python | 默认分别为 4、128 和 20 秒 |

## 本地演练

Compose 内的 `fault` 服务提供一个可控 HTTP 目标：Go 访问 `http://fault:8081/health`；宿主机可以对 `http://127.0.0.1:18081/break` 或 `/recover` 发起 POST，令健康请求返回 `500` 或 `200`。目标地址使用容器名，不能填宿主机的 `localhost`。这条路径能检验系统的检测、派发、诊断、恢复与归档，不需要 Kubernetes。

从仓库根目录在独立 Compose 项目中运行[演练脚本](../../deploy/e2e.sh)：

```bash
COMPOSE_PROJECT_NAME=alertflow-drill bash deploy/e2e.sh
```

脚本会创建服务、故障与产物，默认使用脚本模型。请使用独立的 Compose 项目和空闲端口。Go 和 Python 的数据库测试也会写入专用的测试数据库。数据库地址、初始化和测试命令见[存储部署说明](mysql-chroma.md)。
