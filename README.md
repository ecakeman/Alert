# AlertFlow

**面向服务故障的 AI 辅助诊断平台。**

AlertFlow 集成服务健康监控、应用事件接入、Agent 诊断和故障归档，提供统一的运维控制台。系统以一次故障（Episode）组织报警、采样、调查过程和诊断报告，帮助运维人员跟踪异常变化、查看诊断依据，并检索已有故障经验。

## 核心能力

- **服务健康监控**：支持 HTTP、TCP 和 Kubernetes Deployment / StatefulSet；Kubernetes 采用固定周期批量轮询。
- **故障过程跟踪**：关联应用报警、监控变化与恢复事件，在同一个 Episode 中维护时间轴和诊断进展。
- **Agent 诊断**：结合故障上下文开展多轮调查，随新输入更新分析，保存调查记录和结构化报告。
- **按需现场取证**：通过 MCP 查询工作负载、关联 Pod、事件及有限日志，为诊断补充 Kubernetes 现场信息。
- **历史经验检索**：检索已归档故障；可选接入独立 Knowledge Agent，补充知识库证据。
- **可视化工作台**：集中查看运行总览、服务与监控目标、故障详情、调查过程及诊断结论。

应用报警或监控异常会触发故障处理。应用与监控均明确恢复、最终诊断完成后，系统再执行归档，保留本次调查与报告供后续查询。

## 界面预览

| 运行总览 | 服务管理 |
|---|---|
| ![运行总览](docs/screenshots/01-dashboard.png) | ![服务管理](docs/screenshots/02-services.png) |

| 故障详情 | 调查记录 |
|---|---|
| ![故障详情](docs/screenshots/07-episode-detail.png) | ![调查记录](docs/screenshots/08-episode-investigation.png) |

截图来自本地 Compose 演练，展示服务管理和诊断产物。

## 系统架构

```mermaid
flowchart TB
    Sources[健康采样与应用事件] --> Go[Go · 监控、故障管理与任务调度]
    Web[Vue 运维控制台] <--> Go
    Go <-->|gRPC| Java[Java · 调用治理与协议网关]
    Java <-->|gRPC| Agent[Python · 诊断与归档工作流]
    Agent --> Artifacts[调查记录、诊断报告与历史故障索引]
```

Go 维护健康状态与故障生命周期，通过 PostgreSQL Outbox 和 Kafka 驱动任务调度；Java 桥接服务间调用并提供 MCP Gateway；Python 执行诊断、归档和历史故障检索。业务数据持久化到 PostgreSQL，Redis 用作查询缓存，LangGraph Checkpoint 用于工作流恢复。

诊断取证沿 **Agent → Java MCP Gateway → Go Kubernetes 工具 → APIServer** 调用，集群身份由 Go 持有。Knowledge Agent 是可选独立服务，经 Java 的 A2A 链路接入。日常健康采集和诊断取证各自运行，取证结果不直接修改服务健康状态。

## 快速开始

本地启动需要 Docker Engine 和 Docker Compose。在仓库根目录复制环境配置：

```bash
cp deploy/.env.example deploy/.env
```

需要真实模型诊断时，先在 `deploy/.env` 填写 `ALERTFLOW_LLM_API_KEY`，并按模型服务设置 `ALERTFLOW_LLM_BASE_URL` 和 `ALERTFLOW_LLM_MODEL`。不填写密钥则使用 ScriptedModel，生成用于体验处理流程的脚本化结果。

构建并启动：

```bash
docker compose --env-file deploy/.env -f deploy/docker-compose.yml up -d --build
```

- 控制台：`http://127.0.0.1:13000`
- API：`http://127.0.0.1:18080/api/v1`

可通过下列脚本体验故障、诊断、恢复和归档。脚本需要 Bash、curl、Python 3，会写入测试数据并临时停用已有监控目标，应在独立演练环境运行；配置和检查步骤见[运行手册](docs/engineering/runtime-and-http.md)。

```bash
bash deploy/e2e.sh
```

## 部署与文档

Kubernetes 清单部署 Go、Java、Python 和前端应用，使用外部已有基础设施。工作负载监控默认关闭，当前支持单 namespace 的 Deployment / StatefulSet。开启 MCP 取证还需配置 Go 与 Java 共享的独立 `ALERTFLOW_K8S_MCP_TOKEN`，并保持 Agent 与 Gateway 的鉴权配置一致。

- [运行与故障演练](docs/engineering/runtime-and-http.md)：环境变量、接口和排障入口。
- [Kubernetes 部署](deploy/k8s/README.md)：镜像、外部依赖、Secret、RBAC 和启用步骤。
- [Kubernetes 采集与工具设计](docs/design/kubernetes-polling-and-tools.md)：批量轮询、MCP 工具契约和验证记录。
- [集成侧设计](docs/design/integration-side.md)：Java 调用治理与协议接入。
- [Knowledge Agent 集成](docs/design/knowledge-agent-integration.md)：可选知识库服务和 A2A 配置。
- [业务建模基线](docs/design/v1.md)：故障、输入版本与任务模型的设计背景。

## 当前范围

- 按单副本部署，尚未提供高可用保证；Kubernetes 采集不覆盖多集群和 Node 健康监控。
- 控制台尚无用户鉴权，服务间 gRPC 尚未启用 TLS，运行环境应位于可信网络。
- 已有自动化回归与 Kubernetes 清单静态检查，真实集群运行验收尚未完成。
