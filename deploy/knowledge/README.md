# Knowledge Agent 的 MySQL 与 Chroma 存储

Compose 的 `knowledge` profile 从固定的 [ecakeman/rag 源码](https://github.com/ecakeman/rag/tree/a41981c6265018e5a203e9340b3800686a31a37b/ai) 构建独立 Knowledge Agent。`upstream.sha256` 校验补丁涉及的原文件，`upstream.patch` 适配 API、后台任务和检索入口，`app/` 维护本地存储实现。开发时可把 `ALERTFLOW_KNOWLEDGE_BUILD_CONTEXT` 指向同一提交的本地 `ai/` 目录。

## 写入、发布与检索

- MySQL 8.4 的 `alertflow_knowledge` 保存文档版本、正文、父子关系、空间、摄取任务和 A2A 回执。上传原文件位于 `KNOWLEDGE_STORAGE_ROOT` 卷。
- 摄取时，MySQL 在同一个事务内保存分块、对应 Chroma 集合与待发送的 float32 向量载荷。Worker 以 `版本ID:分块ID` 为键写入 Chroma，可在中断后重放。写入成功后，持有有效租约的 worker 才能发布版本。发布或最终失败时会清理本次待发送载荷。
- 多个版本同时摄取时，以**成功发布的最高版本号**为准，较高版本摄取期间继续提供先前发布的版本。Chroma 向量采用 cosine 距离。返回前，服务按 MySQL 中的当前 READY 版本、知识空间和集合身份复核，并从 MySQL 取正文。
- `EMBED_MODEL`、`EMBED_DIM` 和 `KNOWLEDGE_CHROMA_PREFIX` 一起确定集合。`KNOWLEDGE_VECTOR_SCAN_LIMIT` 默认 2048，限制一次搜索因旧版本候选而扩大的扫描深度。达到上限后可能少于请求的条数。重建到新前缀可移除旧版本对召回的影响。
- Knowledge 通过 Chroma v2 HTTP API 获取集合、计数、查询和写入。`CHROMA_HTTP_TIMEOUT_SECONDS` 接受有限正数，默认 10 秒，分别限制等待连接池、读取和写入时的无进展时间。建连最多等待 3 秒，配置更短时取配置值。摄取写入超时后，任务释放租约并按已有重试策略重新投递同一批分块。
- 配置 embedding 服务后，检索融合向量与 BM25。缺少 embedding 凭据时，上传仍可发布并通过 BM25 检索，之后可从正文补建向量。每个进程根据 MySQL 的发布计数刷新 BM25 索引。

## 从旧 PostgreSQL 导入

以下命令从仓库根目录运行。准备旧 Knowledge 独立库的只读账号、空的目标 MySQL 业务库和新 Chroma 集合前缀。停写旧服务，备份 PostgreSQL，并复制旧上传卷到新 `knowledge-data` 卷。将解出的同一份上传快照挂到导入器进行校验。

用 `migrate` target 构建一次性导入镜像。日常服务镜像只安装 MySQL 和 Chroma 的存储驱动。

```sh
docker build --target migrate \
  --build-context 'upstream=https://github.com/ecakeman/rag.git#a41981c6265018e5a203e9340b3800686a31a37b:ai' \
  -t alertflow-knowledge-migrate -f deploy/knowledge/Dockerfile deploy/knowledge
```

通过环境变量或仅管理员可读的 `knowledge-migration.env` 配置下表的值。示例中的连接地址须能从导入容器访问。

| 变量 | 值 |
|---|---|
| `KNOWLEDGE_SOURCE_POSTGRES_URL` | `postgresql://USER:PASSWORD@SOURCE:5432/KNOWLEDGE_DB` |
| `DATABASE_URL` | `mysql+pymysql://USER:PASSWORD@mysql:3306/alertflow_knowledge?charset=utf8mb4` |
| `CHROMA_URL` | `http://chroma:8000` 或相应地址 |
| `KNOWLEDGE_CHROMA_PREFIX` | 此次切换专用前缀，切换后的服务使用同一值 |
| `EMBED_MODEL`、`EMBED_DIM` | 生成旧向量的模型及维度，旧库已有的 `system_config.embed.model` 覆盖环境中的模型名称 |

把 `COMPOSE_NETWORK` 设为 MySQL、Chroma 所在的 Docker 网络，把 `UPLOAD_SNAPSHOT` 设为旧上传卷快照的绝对路径。先预检，再用相同参数显式执行 `--apply`。

```sh
run_import() {
  docker run --rm --network "$COMPOSE_NETWORK" --env-file ./knowledge-migration.env \
    --mount "type=bind,src=$UPLOAD_SNAPSHOT,dst=/snapshot,readonly" \
    alertflow-knowledge-migrate python -m tools.migrate_postgres --files-root /snapshot "$@"
}
run_import
run_import --apply
```

预检在同一 PostgreSQL 只读快照中统计各表、验证版本与分块归属、向量维度，并核对挂载原文件的 SHA-256。正式导入分批保留业务 ID、UTC 时间戳、回执、当前版本及现有向量，空向量记录继续走 BM25。工具在提交 MySQL 事务前核对表行数和目标 Chroma 向量总数。发生跨库中断后，MySQL 业务事务可回滚，Chroma 已写入的批次会保留。重试时选择新前缀，成功后再清理先前的专用集合。

保持旧服务停写，启动新服务，用原有空间和一条历史查询核对返回的 `documentId`、`documentVersionId`、`chunkId`，再恢复流量。回退需要同时处理切换后产生的写入。保留同一时点的业务数据库、Chroma 和上传卷快照以备恢复。

## 重建向量

在维护窗口暂停 Knowledge 服务，沿用目标 MySQL、Chroma 和 embedding 配置。若模型、向量维度或供应商有变，选择新的集合前缀和目标模型参数，并让正式服务随后使用相同设置。运行镜像中的工具按分块 ID 分页读取当前 READY 版本的子块，写入新集合后逐批更新其 MySQL 集合引用。工具中断可用同一组参数重跑。

```sh
docker compose -f deploy/docker-compose.yml --profile knowledge stop knowledge-agent
docker compose -f deploy/docker-compose.yml --profile knowledge run --rm --no-deps \
  knowledge-agent python -m tools.rebuild_vectors
docker compose -f deploy/docker-compose.yml --profile knowledge run --rm --no-deps \
  knowledge-agent python -m tools.rebuild_vectors --apply
docker compose -f deploy/docker-compose.yml --profile knowledge up -d knowledge-agent
```

默认仅报告当前子块数量。`--apply` 会调用 embedding 服务并产生模型用量。核对 `indexed` 与 `current_children` 一致，再恢复检索。

## 集成回归

在一次性 MySQL、Chroma 实例上运行 `tests/test_mysql_chroma.py`，令 `DATABASE_URL`、`CHROMA_URL` 指向对应的测试服务。把本目录的 `tests/` 挂到运行镜像内的 `/tests-port`，执行 `python -m pytest -q /tests-port/test_mysql_chroma.py`。

迁移回归使用迁移镜像和新建的空 PostgreSQL 16/pgvector、MySQL 数据库。设置上表的地址、`EMBED_DIM=3`、以 `kg-test-` 开头的独立集合前缀及 `KNOWLEDGE_TEST_IMPORT=1`，执行 `python -m pytest -q /tests-port/test_postgres_import.py`。用例会写入合成源记录，校验原向量检索、A2A 回放、非空目标保护和新集合重建。
