# AlertFlow

**把健康检测、应用报警和 Agent 调查串成可回溯的故障档案。**

AlertFlow 用于跟踪服务从异常出现、诊断分析到恢复归档的完整过程。它持续采集服务健康信号，接收应用上报的报警与恢复事件，再由 Agent 结合时间轴、历史故障和现场证据开展调查。控制台既展示当前状态，也保留每次诊断的依据与结论。

![服务运行总览](docs/screenshots/01-dashboard.png)

## 一次故障如何被处理

```mermaid
flowchart LR
    A[健康检测 / 应用事件] --> B[建立或更新 Episode]
    B --> C[Agent 调查与诊断]
    C --> D[保留过程和报告]
    D --> E[双来源恢复且最终诊断完成]
    E --> F[归档并供后续检索]
```

每次故障由一个 **Episode** 承载。新增报警、监控状态变化和恢复事件进入同一条故障时间轴，诊断任务按输入版本处理，避免把连续变化拆成互不关联的报告。

| 阶段 | 处理规则 |
|---|---|
| 发现异常 | 应用报警或监控异常即可创建、延续故障：`APP == ABNORMAL \|\| MONITOR == ABNORMAL`。监控结果先经过失败与恢复阈值判定。 |
| 调查原因 | Agent 查看本次故障输入和历史记录，按需要补充 Kubernetes 证据；启用 Knowledge Agent 后还可检索知识库。 |
| 跟进变化 | 新输入继续推动诊断。相同 K8s 状态的重复采样不会反复制造诊断版本。 |
| 确认恢复 | 应用与监控都明确为 `NORMAL`，且最终输入已处理、没有活动诊断任务后，才能结束故障并安排归档。应用侧须显式上报恢复。 |
| 留存经验 | 归档任务成功后 Episode 进入 `ARCHIVED`，诊断产物可从历史故障中查询。 |

一份诊断同时留下两类内容：`investigation.md` 记录调查过程与取证结果，`diagnosis_report` 保存结构化结论。查询失败或证据不足会保留为未知项，方便后续复核。

| 故障详情与诊断报告 | 调查过程 |
|---|---|
| ![故障档案与诊断结论](docs/screenshots/07-episode-detail.png) | ![Agent 调查记录](docs/screenshots/08-episode-investigation.png) |

## 健康检测与现场取证

日常检测使用固定请求，负责回答“服务是否异常”；Agent 在诊断过程中调用工具，补充解释异常所需的现场信息。

### 固定周期检测

- **HTTP / TCP**：worker 池按目标配置执行请求或连接探测。
- **Kubernetes**：独立单协程收集到期目标，在配置的 namespace 内按资源类型、超时合并 `List` 请求，完整处理分页后判断 Deployment / StatefulSet 状态；保留各目标自己的采集间隔，不使用 Watch / Informer。
- **采集失败**：API 超时、权限不足、分页不完整或控制器状态尚未同步时，不据此判定工作负载故障。同一服务的到期目标有一项采集失败，该服务本轮不提交健康更新，其他服务仍可继续处理。

### Agent 按需调查

取证链路为 **Agent → Java MCP Gateway → Go Kubernetes 工具 → APIServer**。集群凭据由 Go 持有，工具查询限定在当前有效诊断任务所属服务已配置的工作负载及其关联资源内。

| MCP 工具 | 提供的信息 |
|---|---|
| `kubernetes.get_workloads` | 服务的 Kubernetes 目标、资源身份和精简状态 |
| `kubernetes.list_pods` | 通过 owner UID 关联的 Pod 与容器状态 |
| `kubernetes.get_events` | 工作负载或指定关联 Pod 的有限事件 |
| `kubernetes.get_logs` | 指定关联 Pod、容器的近期日志，受行数、时间范围和大小限制 |

工具调用只补充诊断材料，不修改健康状态、失败次数或恢复次数。取证失败会作为证据缺口交给诊断流程处理。

![服务目录与状态](docs/screenshots/02-services.png)

以上界面图片来自已有的本地 Compose 演练，展示服务管理、故障档案和诊断产物。

## 本地运行与体验

准备 Docker Engine、Docker Compose；故障演练脚本还需要 Bash、curl 和 Python 3。在仓库根目录复制配置并构建启动：

```bash
cp deploy/.env.example deploy/.env
docker compose --env-file deploy/.env -f deploy/docker-compose.yml up -d --build
```

| 入口 | 默认地址 |
|---|---|
| Web 控制台 | `http://127.0.0.1:13000` |
| Go API | `http://127.0.0.1:18080/api/v1` |

首次体验可以使用默认的 ScriptedModel 检查处理链路。要让真实模型参与调查，在 `deploy/.env` 中填写以下变量，再启动或更新容器：

```dotenv
ALERTFLOW_LLM_API_KEY=你的模型密钥
ALERTFLOW_LLM_BASE_URL=你的兼容接口地址
ALERTFLOW_LLM_MODEL=你的模型名称
```

未填写模型密钥时，报告由脚本生成，用于验证流程。Knowledge Agent 可通过 `knowledge` profile 单独启用，还需配置相应 A2A Token，接线步骤见[知识库集成说明](docs/design/knowledge-agent-integration.md)。

运行一次故障演练：

```bash
bash deploy/e2e.sh
```

脚本会创建带唯一后缀的演示服务，让 HTTP 健康接口返回故障，再提交应用事件、等待诊断、恢复和归档。它会写入测试数据，并在运行期间暂时停用已有监控目标，退出时恢复，因此应在独立演练环境中使用。手动触发方法、配置项和检查步骤见[运行手册](docs/engineering/runtime-and-http.md)。

停止容器并保留数据卷：

```bash
docker compose --env-file deploy/.env -f deploy/docker-compose.yml down
```

## 组件分工

| 代码目录 | 运行职责 |
|---|---|
| `backend/` · Go | 维护服务、采样和来源状态；管理 Episode、输入版本、任务与 Outbox；提供 Kubernetes 取证入口。 |
| `integration/` · Java | 承接 gRPC 转发、远端调用治理、MCP Gateway，以及到 Knowledge Agent 的 A2A 调用。 |
| `agent/` · Python | 执行诊断和归档工作流，调用取证工具，保存调查记录与报告。 |
| `frontend/` · Vue | 展示服务健康、监控配置、故障时间轴和诊断结果。 |
| `proto/`、`deploy/`、`docs/` | 分别存放服务协议、运行部署文件和设计工程文档。 |

PostgreSQL 存储业务状态与任务事实；Outbox 配合 Kafka 投递任务就绪事件，Agent 通过 receipt 做幂等处理。Redis 承担查询缓存，LangGraph Checkpoint 用于恢复工作流执行。可选的 Knowledge Agent 独立运行。

## 部署到 Kubernetes

仓库提供 Go、Java、Python 和前端的单副本应用清单，连接外部 PostgreSQL、Kafka、Redis 与 Nacos。工作负载监控默认关闭，启用时由 Go 使用集群内 ServiceAccount 访问指定 namespace。

健康采集与按需取证的关键配置为：

- `ALERTFLOW_K8S_ENABLED`、`ALERTFLOW_K8S_NAMESPACE`：启用观察器并指定资源所在 namespace，同时配置该 namespace 的只读 RBAC。
- `ALERTFLOW_K8S_MCP_TOKEN`：Java 访问 Go 取证工具的独立共享 Token。
- `ALERTFLOW_MCP_TOKEN` / `ALERTFLOW_MAIN_MCP_TOKEN`：Agent 与 Java Gateway 的鉴权两端，值需一致，与上游取证 Token 分开配置。

镜像、Secret、权限和启动步骤见[Kubernetes 部署指南](deploy/k8s/README.md)；批量采集、工具作用域和自动化验证记录见[Kubernetes 设计说明](docs/design/kubernetes-polling-and-tools.md)。

当前交付边界：

- 健康采集覆盖单 namespace 的 Deployment / StatefulSet；Pod、事件和日志作为关联取证材料，尚无 Pod / Node 健康监控或多集群能力。
- 应用以单副本运行，尚未提供高可用与 HPA 配置。
- 控制台尚无用户登录和权限管理，服务间 gRPC 尚未启用 TLS，适合在可信网络内运行。
- Kubernetes 已有自动化测试和清单静态检查，真实集群运行验收尚未完成。

## 继续阅读

- [系统设计](docs/design/v1.md)：领域状态、任务和组件协作。
- [运行与排障](docs/engineering/runtime-and-http.md)：配置、接口边界和故障演练。
- [集成侧实现](docs/design/integration-side.md)：调用治理及网关职责。
- [Knowledge Agent 接入](docs/design/knowledge-agent-integration.md)：可选知识检索与 A2A 链路。
