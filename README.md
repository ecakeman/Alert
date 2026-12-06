# AlertFlow

AlertFlow 把一次服务故障的报警、监控变化、调查记录和诊断报告放在同一个 **Episode** 里。打开控制台，可以看到故障何时发生、哪些信息支持当前判断、还有什么没有查清，以及服务是否已经恢复。

## 在本地跑一次故障

从仓库根目录执行下列命令。需要 Docker Engine、Docker Compose、Bash、curl 和 Python 3；默认不用配置模型密钥，也不用连接 Kubernetes。

```bash
COMPOSE_PROJECT_NAME=alertflow-drill bash deploy/e2e.sh
```

脚本会构建并启动服务，让一个真实 HTTP 健康检查返回 `500`，补充应用事件，再恢复服务并检查归档结果。运行结束会打印 Episode ID，并保留容器供查看。打开 [本地控制台](http://127.0.0.1:13000)，从「故障记录」进入这次演练。调查记录按轮次保存；在诊断报告中展开「查看判断依据」，可以找到引用的记录和原文。

只启动空环境可执行 `docker compose -f deploy/docker-compose.yml up -d --build`。默认演练使用脚本模型整理证据。要接入实际模型或变更端口，参数见 [环境配置模板](deploy/.env.example)。控制台和 API 默认仅绑定宿主机回环地址。

## 一次故障怎样流转

1. **发现异常。** Go 分别记录应用上报和主动监控的状态。应用报警，或者任一必需目标连续失败达到阈值，都能开启诊断。同一服务已有活动故障时，新信息进入同一个 Episode。
2. **持续调查。** Go 合并尚未处理的输入，向 Python 下发有明确版本范围的任务。Python 先读这一批的时间轴，再按需查现场、历史故障或运维手册。调查期间到达的新事件留给下一轮处理。
3. **确认恢复并归档。** 应用须明确上报 `NORMAL`，监控侧也须确认恢复。只恢复一侧、另一侧仍是 `UNKNOWN` 时，故障继续保持活动。最后一批诊断完成后，Python 保存故障文档与检索索引；Go 收到归档回执才把状态改为 `ARCHIVED`。

## 健康检测与现场取证

| | 什么时候请求 | 读取什么 |
|---|---|---|
| HTTP / TCP 探测 | 在目标的采样间隔到期时 | 固定 worker 池探测已配置的地址，按连续失败和恢复次数确认状态 |
| Kubernetes 健康检测 | 在工作负载的采样间隔到期时 | Go 的一个采集循环按类型和超时合并到期目标，向 APIServer 分页 `List` Deployment 或 StatefulSet；根据期望和可用或就绪副本判断健康 |
| Kubernetes 诊断工具 | Agent 调查时按需调用 | Python 通过 MCP 让 Go 查询本次故障关联的工作负载、Pod、事件和有限日志，结果进入证据记录 |

例：五个同类型、同超时的 Deployment 同时到期，会共用一次列表查询（结果过多时续页）。日常轮询不拉 Pod 日志。若列表只读到一半就失败，该服务这轮不更新健康状态。工作负载在 [YAML 示例](deploy/kubernetes-targets.example.yaml) 中配置；集群凭据只交给 Go。详见 [Kubernetes 采集与工具](docs/design/kubernetes-polling-and-tools.md)。

## 组件分工

```mermaid
flowchart LR
    App[应用上报] --> Go[Go 后端]
    Web[Vue 控制台] --> Go
    Go <-->|gRPC：任务、时间轴、产物、回执| Agent[Python Agent]
    Go -->|健康轮询与现场读取| K8s[Kubernetes APIServer]
    Agent -->|MCP：按需取证| Go
    Agent -->|可选 A2A：检索运维手册| KB[Knowledge Agent]
    Go -->|状态、任务与 Outbox| MySQL[(MySQL 8.4)]
    Agent -->|检查点、报告与故障文档| MySQL
    Agent -->|历史故障向量召回| Chroma[(Chroma)]
    KB -->|手册、片段与发布版本| MySQL
    KB -->|手册片段向量召回| Chroma
```

Go 在同一 MySQL 事务中写入任务和待发送通知，再通过 Kafka 和 gRPC 派发任务。Python 将诊断检查点、报告和历史故障写入 MySQL。Chroma 保存按版本标识的向量，分别检索同服务和跨服务的故障案例。向量写入成功、归档回执通过后，MySQL 发布可见版本。查询按该版本读取原文。可选手册库使用独立的数据库与向量集合。Redis 用于查询缓存。

历史故障的 `deterministic-v1` 对词元做带符号的哈希，默认生成 384 维向量，相似度主要反映词元重叠。Chroma 离线时，主 Agent 可启动并使用 MySQL 关键词检索。恢复后，后续查询会重新尝试向量检索。[故障恢复与迁移验收记录](docs/evidence/mysql-chroma-acceptance.md)

已有 PostgreSQL 安装请先备份并在独立环境演练离线迁移。新部署直接使用默认 Compose。[存储配置、旧库迁移与验证](docs/engineering/mysql-chroma.md)

## 界面预览

以下四幅图沿用此前演练的界面截图。

| 运行总览 | 服务目录 |
|---|---|
| ![服务状态、监控趋势与最近故障](docs/screenshots/01-dashboard.png) | ![服务列表与状态](docs/screenshots/02-services.png) |

| 故障详情 | 调查记录 |
|---|---|
| ![故障时间轴与诊断报告](docs/screenshots/07-episode-detail.png) | ![按轮次查看调查记录](docs/screenshots/08-episode-investigation.png) |

## 运行资料

- [运行手册与 HTTP 接口](docs/engineering/runtime-and-http.md)：本地配置、健康检查、应用事件和报告查询。
- [Kubernetes 部署说明](deploy/k8s/README.md)：应用清单、目标文件、凭据与 RBAC。当前支持一个 namespace，使用周期性 List。
- [接入运维知识库](docs/design/knowledge-agent-integration.md)：可选服务的启动与文档引用契约。
- [本地验收记录](docs/evidence/local-drill.md)：本次运行使用的模型模式、故障记录与验证范围。
