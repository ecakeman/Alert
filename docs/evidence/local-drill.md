# 本地运行验收

最新一轮验收还覆盖了 Chroma 冷启动、整卷丢失、MySQL 停机、事务锁范围和旧库序列水位。[存储修复与验收记录](mysql-chroma-acceptance.md)

## 2026-12-06 · 首轮 MySQL 8.4 + Chroma 1.5.9 演练

在专用 Docker Compose 项目中从空数据卷启动仓库镜像，使用真实 HTTP 故障目标、Kafka、MySQL 和 Chroma。两次运行均使用 `ScriptedModel`。监控恢复后，应用仍为 `UNKNOWN` 时故障保持活动。应用明确上报 `NORMAL` 后完成诊断并归档，故障文档可检索，MySQL 归档回执指向同一发布版本。[复现命令与存储配置](../engineering/mysql-chroma.md)

| 演练 | 归档 Episode | 检索到的故障文档 | 报告核对 |
|---|---|---|---|
| 默认 Compose | `07af795b-e8f7-4ca7-b884-94d7a8b52db2` | `503c7b1c-0fdb-5df2-ab27-8ac8d9e67c33` | 5 条判断，5 项证据 |
| 开启 Knowledge | `c0b1d833-dc6e-4315-8eeb-d420b2587dad` | `8f62413f-5c9b-5917-9fc1-c99115060172` | 7 条判断，7 项证据，含新上传手册的引用 `document:1/1/2` 及原文 |

Go 全量测试、`go vet`、Goose 升降级及 Go/Python MCP 联调通过。主 Agent 通过 54 项测试，覆盖进程重启、回调重放、中文关键词、向量超时和恢复重建。Knowledge 通过 8 项应用与检索回归和 1 项旧库迁移重建测试。手册向量回归使用真实 Chroma 和本地模拟的 embedding HTTP 端点。主库离线导入还验证了高精度事件、原自增水位、检查点恢复和无效归档回滚。[主库迁移](../engineering/mysql-chroma.md) · [手册迁移与回归](../../deploy/knowledge/README.md)

## 2026-11-30 · PostgreSQL 历史记录

以下结果来自此前的 PostgreSQL 版本，原始时间和 Episode ID 保留供回查。该次验收也在 WSL 和 Docker Compose 中使用 `ScriptedModel`。

### 复现

从仓库根目录执行。两条命令各用一个 Compose 项目和一组宿主机端口；演练脚本会写入服务、故障记录和文档，应使用专用项目。

```bash
COMPOSE_PROJECT_NAME=alertflow-check FRONTEND_PORT=13140 API_PORT=18080 FAULT_PORT=18081 \
  ALERTFLOW_LLM_API_KEY= bash deploy/e2e.sh

COMPOSE_PROJECT_NAME=alertflow-knowledge-check COMPOSE_PROFILES=knowledge \
  FRONTEND_PORT=13141 API_PORT=18140 FAULT_PORT=18141 \
  ALERTFLOW_LLM_API_KEY= bash deploy/e2e.sh
```

端口有占用时换成空闲端口。可选知识服务需要从固定提交获取源码；本机 Docker 构建器直连 GitHub 时遇到 TLS 中断，因此用宿主机取得同一提交，再按[知识服务指南](../design/knowledge-agent-integration.md)设置 `ALERTFLOW_KNOWLEDGE_BUILD_CONTEXT`。

### 当时的运行结果

下表是最终镜像的两次运行。默认演练的触发采样发生在 `2026-11-30T16:24:44.344836Z`。这些 ID 来自本次数据库；重新运行会生成新的 ID。

| | 默认 Compose | 开启 Knowledge |
|---|---|---|
| 归档 Episode | `1cef54bc-c56f-4994-9beb-99f50213ec19` | `b25ba3c1-150b-45b4-9a12-3a44c185a24d` |
| 首轮引用的 HTTP `500/down` 采样 | `667dbd15-5550-4b9d-978b-fcd6757527bc` | `76a9aa58-9c3a-45c1-a9fb-53e439c4edd9` |
| 最终状态 | `APP=NORMAL`，`MONITOR=NORMAL`，`ARCHIVED` | `APP=NORMAL`，`MONITOR=NORMAL`，`ARCHIVED` |
| 当前、已处理、最终输入版本 | `5 / 5 / 5` | `5 / 5 / 5` |
| 调查记录 / 报告版本 | `5 / 5` | `4 / 4`（共四批诊断） |
| 报告内容 | 6 条判断，6 项来源 | 6 条判断，6 项来源；一条待验证判断引用了手册 `document:1/1/2`（文档 / 版本 / 片段） |
| 可检索的故障文档 | `92e43725-4e72-5fa7-88d3-a9bba1d9d070`，一条 `READY` 回执 | `4099e786-067a-5fe8-acce-4e0ccdb8b3c3`，一条 `READY` 回执 |

浏览器中打开默认 Episode，展开「查看判断依据」可看到 HTTP 状态码和上报原文；在「调查记录」第 1 轮可找到表中的失败采样。归档后的时间轴止于本事件的恢复采样。可选知识报告引用的原文含 `inspect checkout timeouts and pool waiters before changing pool size`，与上传的手册一致。

### 检查了什么

| 操作 | 通过条件 |
|---|---|
| 让真实 HTTP 目标持续返回 `500` | 连续三个失败后，应用尚未上报异常，监控已独立开启唯一活动 Episode。首轮调查能引用这次故障的失败采样 |
| 应用提交 `DIAGNOSTIC_INFO` | 连接池耗尽和等待超时的信息进入同一 Episode，可在调查记录、诊断报告中查看原文 |
| 先恢复 HTTP，再上报应用 `NORMAL` | 监控恢复、应用仍为 `UNKNOWN` 时事件保持 `ACTIVE`；双侧 `NORMAL` 且最终输入处理完成后才归档 |
| 从前端查询归档结果 | 两个产物都可读；判断带理由和可展开的原始依据；故障文档可以检索，且只有一条 `READY` 回执 |
| 开启 Knowledge 并先上传手册 | 至少一条判断引用本次上传文档的 ID、版本、片段 ID 和原文。手册被列为待核对线索 |

### 自动化检查

Go 和 Python 的数据库测试使用独立的 PostgreSQL/pgvector 测试库 `127.0.0.1:55433/alertflow`，会清空该库的数据。以下命令在仓库根目录依次运行，Python 已安装 `agent/` 项目的开发依赖：

```bash
go test -count=1 ./...
agent/.venv/bin/python -m pytest -q agent/tests
go test -count=1 -tags mcp_smoke ./backend/internal/k8stools -run TestPythonGatewayAgainstKubernetesAPI
go test -count=1 -tags manualmigration ./backend/internal/db -run TestManualMigrationDownUp
```

Go 默认测试通过 87 项（含子测试），Python 通过 43 项。额外的跨进程测试启动真实 Python MCP 入口和 Go 工具服务，用本地 HTTP 服务代替 Kubernetes API Server，验证了工作负载与 Pod 的归属、日志范围和过期任务的拒绝行为。迁移测试用独立的临时数据库，从零升级、回滚至零并再次升级均通过。Kubernetes 部署清单仅作静态校验，未部署至真实集群。
