# MySQL、Chroma 与存量迁移

默认 Compose 使用 MySQL 8.4、Chroma 1.5.9、Kafka 和 Redis。MySQL 和 Chroma 各有独立持久卷，服务只在内部网络监听。配置入口见 [Compose](../../deploy/docker-compose.yml) 和 [Kubernetes 示例](../../deploy/k8s/README.md)。

| 数据 | 保存位置 | 发布和读取 |
|---|---|---|
| 监控点、应用事件、故障状态、输入版本、任务和 Outbox | `alertflow_system` | Go 在同一事务内锁服务、推进状态并派单。`episode_app_events.payload` 用经过 JSON 校验的文本保存，保留计算诊断哈希所需的数字精度。 |
| 调查记录、诊断报告、任务回执、LangGraph 检查点 | `alertflow_cognitive` | Python 维护正文、版本与检查点。Go 通过 gRPC 读取产物。 |
| 历史故障 | MySQL 保存正文、检索词、不可变索引版本和索引任务。Chroma 保存默认 384 维的故障向量 | Python 写入词法索引后按版本 ID 写入 Chroma。Go 校验归档任务、执行代次和索引工作记录，在 MySQL 中提交发布指针及回执。查询分别向同服务、其他服务取词法和向量候选，再按 MySQL 当前发布版本筛选和重排。 |
| 可选手册 | `alertflow_knowledge`、`knowledge-data` 文件卷、独立的手册向量集合 | 上传文件、片段和来源 ID 按版本管理。检索保留关键词路径，配置 embedding 后使用知识空间内的手册向量。返回的引用受当前 READY 文档版本约束。 |

本地运行故障演练使用 `COMPOSE_PROJECT_NAME=alertflow-drill bash deploy/e2e.sh`。启用手册请同时设置 `COMPOSE_PROFILES=knowledge`。手册嵌入端点、模型和维度可通过 `KNOWLEDGE_EMBED_BASE_URL`、`KNOWLEDGE_EMBED_API_KEY`、`KNOWLEDGE_EMBED_MODEL`、`KNOWLEDGE_EMBED_DIM` 配置。[Knowledge 配置与演练](../design/knowledge-agent-integration.md)

主 Agent 在 Chroma 连接失败或读取超时时仍可用 MySQL 关键词检索。归档写入超时会留下可重试的索引任务。两种服务默认等待 Chroma 10 秒，可用 `CHROMA_HTTP_TIMEOUT_SECONDS` 调整。故障检索的每个向量分支取 20 个可见版本，遇到旧向量会扩大搜索，最多检查 4096 个候选。生产评估应使用实际语料测量前五条命中和 P95 延迟。

故障向量 `deterministic-v1` 对英文词元和中文单字做带符号的哈希，再归一化。相似度来自词元重叠和哈希碰撞，其结果可以从正文确定性地复现。手册向量则由配置的 embedding 服务生成。

MySQL 和 Chroma 各自提交写入。Python 先在 MySQL 提交索引任务与不可变版本，再以版本 ID 向 Chroma 执行 `upsert`。若向量已写入而确认丢失，重试仍指向同一个 ID。Go 读到该任务与执行代次的索引确认后，才在业务事务内发布。检索还要用 MySQL 的发布指针复核候选，因此删除、撤下或替换的版本可以立即失效。[Chroma 的 upsert 语义](https://docs.trychroma.com/docs/collections/update-data) · [项目故障注入与验收结果](../evidence/mysql-chroma-acceptance.md)

Compose 允许主 Agent 在 Chroma 离线时启动。首次查询失败会记录 `Chroma fault search degraded` 及原因。检索到 MySQL 已发布的向量候选后会记录 `Chroma fault search recovered`。若已达到业务任务的重试上限，恢复 Chroma 后可按现有 HTTP 接口重试归档。可用专用 Compose 项目复现冷启动，下列命令会创建演练数据。[任务重试接口](runtime-and-http.md) · [验收记录](../evidence/mysql-chroma-acceptance.md)

```bash
ALERTFLOW_DRILL_COLD_CHROMA=1 COMPOSE_PROJECT_NAME=alertflow-cold-drill bash deploy/e2e.sh
```

## 已有 PostgreSQL 安装

先停止旧服务写入和任务消费者，保存原数据库、Kafka 消费位点和已上传手册文件的一致快照。导入工具支持 Goose 已升级至 00005 的 PostgreSQL 源库，目标为已建表的空 MySQL 和专用 Chroma 实例。切换前用副本演练，按数据量预留事务、索引和日志空间。[原版本的 PostgreSQL 迁移文件](https://github.com/ecakeman/Alert/tree/7557a48de68053f2198d0650f0f86c598f7c0cf6/backend/internal/db/migrations)

1. 创建 `alertflow_system`、`alertflow_cognitive` 两库。Compose 初次启动会执行 [初始化脚本](../../deploy/mysql/01-databases.sql)。只启动目标存储，执行 Go 的建表命令。

   ```bash
   docker compose -f deploy/docker-compose.yml up -d --wait mysql chroma
   docker compose -f deploy/docker-compose.yml build alertflow
   docker compose -f deploy/docker-compose.yml run --rm --no-deps alertflow migrate
   ```

2. 在同时能连接源 PostgreSQL、目标 MySQL 和 Chroma 的主机上，从仓库根目录设置 `ALERTFLOW_SOURCE_POSTGRES_URL`、`ALERTFLOW_DATABASE_URL` 和 `CHROMA_URL`。目标 URL 使用 Python 格式 `mysql://user:password@host:3306/alertflow_cognitive`。导入账号需要对 `alertflow_system` 和 `alertflow_cognitive` 两库建表和读写，Compose 中可用 `alertflow`。日常运行主 Agent 使用仅能操作认知库的 `agent_app`。默认 Compose 中的数据库和 Chroma 可从同一 Docker 网络访问。运行一次性导入程序。

   ```bash
   PYTHONPATH=agent/src uv run --frozen --project agent --with 'psycopg[binary]>=3.2,<4' \
     python deploy/migrate/postgres_to_mysql.py --apply
   ```

   程序读取只读一致性快照。先按原 PostgreSQL 序列设置空表的下一自增值，可保留删除过最大行的序号水位。支持项目默认的步长为 1、非循环 `BIGINT` 序列。然后在一个 MySQL 事务中复制主键、UTC 微秒时间、版本、水位、回执及已有检查点，并保留事件的 `payload::text`。只有取得匹配归档回执的 READY 文档才会按不可变 ID 写入 Chroma 并发布。已归档 Episode 缺少相应文档或有效回执会触发回滚，仍在处理的文档可以继续归档。检查点复制包括命名空间、父检查点、序列化对象、待写记录的顺序和 `task_path`。目标已有业务数据时程序会退出。事务中断后，可在保持目标业务表为空的情况下重试，已写的相同 Chroma ID 会被复用。[主库导入实现](../../deploy/migrate/postgres_to_mysql.py)

3. 使用 Knowledge 的部署另行复制 `knowledge-data` 卷。构建 `migrate` 镜像，将上传文件快照挂到 `/snapshot`。配置源和目标地址、专用集合前缀以及与原向量相符的模型和维度。先运行 `python -m tools.migrate_postgres --files-root /snapshot` 核对文件 SHA-256 和源数据，再加 `--apply` 导入。[手册离线导入与向量重建命令](../../deploy/knowledge/README.md)

4. 核对导入输出与源表行数，抽查活动告警的 `input_hash`、`input_version`、采样及事件水位、未发布 Outbox、产物版本、报告引用和归档回执。对一个旧告警重放相同采样，确认版本和派单数符合预期。再启动目标应用及消费者，验证冻结时间线、任务重投、检查点恢复和中英文检索。

切换前保留旧库和数据卷。新库接收写入后若需回切，应先停止写入并补齐这段变更。线上回滚和停机窗口由该部署的数据量、备份及消息保留策略决定。

## 故障向量恢复

从备份恢复 MySQL 及文件卷后，可重建主 Agent 的已发布故障向量。重建按 MySQL 保存的检索文本与模型维度重新生成向量，同一版本重复写入相同的 Chroma ID。

```bash
docker compose -f deploy/docker-compose.yml run --rm --no-deps agent \
  python -m alertflow_agent.rebuild_fault_index --batch-size 128
```

每批向量写入获得确认后，命令会输出最后一个故障文档的 `--after-fd` 游标。同一次恢复中断时，可从该游标继续，也可从头运行。若重新更换了 Chroma 卷，应从头读取。需要核对完整恢复数量时，在固定的 MySQL 快照或暂停发布的窗口运行，并对比全部已发布版本的 ID。手册重建使用新的集合前缀，完成全部写入后再在 MySQL 中切换引用。[手册恢复流程](../../deploy/knowledge/README.md)

## 开发测试

测试夹具会清空其专用数据库。准备独立的 MySQL 与 Chroma、初始化 MySQL 两库并执行 `alertflow migrate`。Go 和 Python 都读取 `ALERTFLOW_TEST_DATABASE_URL`，在各自的命令中传入相应驱动支持的格式。Python 另读 `ALERTFLOW_TEST_CHROMA_URL`。

```bash
ALERTFLOW_TEST_DATABASE_URL='alertflow:alertflow@tcp(127.0.0.1:55433)/alertflow_system?parseTime=true' \
  go test -count=1 ./...

ALERTFLOW_TEST_DATABASE_URL='mysql://alertflow:alertflow@127.0.0.1:53306/alertflow_cognitive' \
ALERTFLOW_TEST_CHROMA_URL='http://127.0.0.1:58000' \
  uv run --frozen --project agent python -m pytest -q agent/tests
```
