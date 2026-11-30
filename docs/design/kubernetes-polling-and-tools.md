# Kubernetes 批量轮询与诊断工具

本次改造依据 2026-11-30 确认的分工：Go 使用固定请求轮询必要健康状态，诊断 Agent 需要更多现场时，通过现有 Java MCP Gateway 调用只读 Kubernetes 工具。沿用 APP / MONITOR 双来源和 Episode 生命周期，不引入 Watch、Informer、Prometheus 或新的独立服务。

## 已核对的现状与选择

- 基线为 `4447b05`。原 K8s 目标与 HTTP/TCP 共用四个 worker，每目标单次 Get。改为独立 K8s 采集循环，到期目标按 namespace、资源类型和超时分组 List，保留每目标间隔，不允许同一采集循环的轮次重叠。
- 仅查询配置的资源类型，在当前 namespace 内完整取得集合；处理完所有分页才能确认资源缺失。任一页失败则该组不产生业务采样。采集失败不等于服务故障。
- 同一服务本轮取得的目标结果在一个事务中更新，再聚合一次来源状态和 Episode，避免目标逐条更新导致中间恢复。若该服务任一到期目标本轮采集失败或状态尚未同步，本轮整批不提交；其他服务照常处理，未到期目标沿用现有状态。
- 健康规则沿用 Deployment 可用副本、StatefulSet 就绪副本、主动缩容到零和明确发布失败。控制器尚未观察新 generation 时，本轮不以旧状态确认异常或恢复。
- Agent → Java Gateway → Go Kubernetes MCP provider。复用 Go 的 client-go、ServiceAccount 和已保存的目标配置；无需给 Python / Java 增加 Kubernetes 权限或新增 protobuf 字段。

## 检测与诊断边界

`APP == ABNORMAL || MONITOR == ABNORMAL` 创建或继续故障；相同 K8s 状态重复采样不反复创建诊断版本。健康状态与诊断取证相互独立，MCP 查询不会修改健康来源、失败次数或恢复次数。

`APP == NORMAL && MONITOR == NORMAL` 仅进入恢复待处理。最终输入版本已处理且无活动诊断任务后才 RESOLVED 并创建归档任务；归档成功才 ARCHIVED。UNKNOWN 不能当作 NORMAL，APP 必须显式上报恢复。

## 工具契约

Go 暴露受 token 保护的 `/internal/mcp/kubernetes`，经 Gateway 以 `kubernetes.*` 名称提供：

| 工具 | 模型参数 | 返回 |
|---|---|---|
| `get_workloads` | 无 | 本故障所属服务已启用的 K8s 目标、可信身份及精简当前状态 |
| `list_pods` | `target_id` | 通过 owner UID 关联的 Pod / 容器状态 |
| `get_events` | `target_id`，可选 `pod_name` | 与工作负载或已确认关联 Pod UID 对应的有限事件 |
| `get_logs` | `target_id`、`pod_name`、`container`；可选 `previous`、`tail_lines`、`since_seconds` | 最近有限日志，标明查询时间、来源和截断 |

Agent 运行时强制注入 `_context={task_id, episode_id, execution_generation, input_version}`，模型不能覆盖。原始工具 schema 声明该字段，模型目录隐藏它。Go 每次调用校验 RUNNING 诊断任务代次、版本及未过期租约，再从数据库读取该服务的目标；模型不能提交任意 namespace、URL 或资源配置。Deployment → ReplicaSet → Pod、StatefulSet → Pod 均通过控制者 UID 关联，不仅依赖标签或名称。

默认日志最近 100 行 / 600 秒，最大 500 行 / 3600 秒，最多 64 KiB。读取后再次核对 Pod UID，同名实例重建则丢弃结果；这是动态现场，不提供跨请求原子快照。工具设置独立并发上限、总超时及集合上限；超限或查询失败明确作为工具错误，不能伪造空集合或健康结论。不读取 Secrets，不返回完整 Pod 环境变量、命令或任意对象 JSON。

## 实施任务与验收

| 任务 | 完成证据 | 状态 |
|---|---|---|
| K8s 分组轮询和完整分页 | 多目标请求合并、到期间隔、失败/分页/缺失、轮次不重叠测试 | 已实现并通过自动化验证 |
| 同服务原子批采样 | PostgreSQL 回归证明状态互换不产生中间恢复、错误批次回滚、每批仅一次输入同步 | 已实现并通过自动化验证 |
| MCP provider 与可信作用域 | HTTP JSON-RPC、任务代次/服务绑定、Pod owner、日志界限、错误分支测试 | 已实现并通过自动化验证 |
| Agent / Java 网关接线 | 参数 schema、运行时上下文注入、上游错误传播、目录恢复、权限和按需查询测试 | 已实现并通过自动化验证 |
| 部署与说明同步 | 最小 RBAC、token/地址接线，16 个 Kubernetes YAML 对象及 Compose 配置解析 | 已完成静态验证，待实集群验收 |
| 综合验证和 Review | Go / Python / Java 检查及任务作用域、HTTP 取证、不改健康状态和双恢复归档集成回归 | 已通过，实际边界见下文 |

## 验证边界

研究已核对本地采集、状态事务、诊断版本和归档门槛，以及现有 MCP 客户端和网关。Kubernetes API 的 List / continue 和 ownerReferences / UID 语义以官方 API 文档及项目固定的 client-go `v0.33.5` 为依据。

2026-11-30 验证结果（下列 Go 命令从仓库根执行，Python 从 `agent/` 执行，Maven 从 `integration/` 执行）：

- `go test -json ./... -count=1`：57 个测试项通过，包含 PostgreSQL 状态事务和 API 集成测试。
- `go test -race ./backend/internal/monitor ./backend/internal/k8stools -count=1`：通过。
- `go vet ./backend/internal/monitor ./backend/internal/k8stools ./backend/internal/system ./backend/internal/api`：通过。
- `.venv/bin/python -m pytest -q`：30 项通过，包含最终错误证据写入 `unknowns` 的回归。
- `mvn -q -s maven-settings.xml test`：在 `maven:3.9-eclipse-temurin-25` 容器中执行，12 项通过，无失败、错误或跳过。
- `docker compose -f deploy/docker-compose.yml config -q`：通过；16 个 Kubernetes YAML 对象已完成配置、namespace、只读 RBAC 和 Token 接线静态核对。
- `git diff --check`：通过；沿用的界面截图未修改。

Python 使用现有锁文件通过 `uv sync --frozen` 安装依赖。`uv 0.13.9` 对仓库原有 `uv.lock` 执行 `uv sync --locked` 失败，本次未修改依赖声明或锁文件。

上述测试使用 fake Kubernetes client、HTTP 测试上游和临时 PostgreSQL；未部署真实 Kubernetes 集群，未重跑包含 Kafka 与真实模型的全拓扑 E2E，也未进行真实模型调用。现有 README 图片来自此前 Compose 演练，不代表本次实集群验证。

现有 `deploy/e2e.sh` 在本次开始前已有用户改动，本次保留。
