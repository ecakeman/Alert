# MySQL 和 Chroma 迁移验收 · 2026-12-06

演练使用独立的 Docker Compose 数据卷、MySQL Community 8.4.13、`chromadb/chroma:1.5.9` 和 PostgreSQL 16/pgvector 源库。Chroma 镜像摘要为 `sha256:1e0b73a187a28757c572acba508c46f48c9e8b0acaf5c20e6d95cdedce1acdf6`。该镜像内的 CLI 显示 `1.4.4`，`/api/v2/version` 返回 `1.0.0`，主 Agent 的 `chromadb-client` 为 `1.5.9`。示例 Episode ID 来自本轮运行。[部署、迁移和恢复命令](../engineering/mysql-chroma.md)

## 1. 修复范围

| 文件 | 行为 | 验证 |
|---|---|---|
| `backend/internal/system/console.go`、`kubernetes_provision.go` | 去掉三处 `FOR UPDATE OF`。修改目标时在同一事务内先锁服务，再锁目标并复核归属。清单同步先锁清单互斥行，再按服务主键顺序锁定相关服务。 | 已实测。独立会话用 `NOWAIT` 区分被锁行和可写行，核对提交、回滚后的释放，连续三次通过。原三条 SQL 在 8.4.13 上也可执行。 |
| `deploy/knowledge/tools/migrate_postgres.py` | 在数据复制前读源序列，设置五张空目标表的自增起点。DDL 单独执行，业务复制仍在同一事务。 | 已实测，见第 3 节。 |
| `deploy/docker-compose.yml`、`agent/src/alertflow_agent/fault_vectors.py`、`fd.py`、`runtime.py` | Chroma 健康检查独立执行。Agent 按需连接，读失败后记录原因并回退到词法检索，写失败保留索引任务。同名集合换 UUID 后重新获取句柄。 | 已实测，见第 4、7 节。 |
| `deploy/knowledge/app/chroma_store.py`、`embedding_model.py`、`retrieval/store.py`、`knowledge_chunks.py`、`db.py`、`tools/rebuild_vectors.py`、`upstream.patch` | 手册服务在集合句柄过期时重新绑定，在全部批次获得确认后用一个 MySQL 事务切换引用。摄取、查询与重建为一次操作固定 embedding 模型。返回前按 MySQL 当前模型、知识空间和已发布版本复核。健康检查查询当前数据库。 | 已实测。 |

## 2. PostgreSQL 残留检查

**静态检查**覆盖 Go 和 Python 运行时、Goose 迁移、两个 Python 项目的依赖、Compose、Dockerfile、初始化脚本与 Kubernetes 示例。逐项核查锁子句、`ILIKE`、`RETURNING`、强制类型转换、`FILTER`、数组 `ANY`、布尔聚合、PG 专用数据类型、全文检索和 pgvector。Go 中的 UUID 是应用类型，MySQL 对应字段采用字符键。运行时使用的 `LATERAL` 和 `SKIP LOCKED` 得到 MySQL 8.4 支持。

**已实测**。121 处 Go 静态 SQL 在 MySQL 上预编译通过，动态筛选、分页和时间线查询通过接口与集成测试。检查实际 Go 二进制的模块信息和两个 Python 服务镜像的已安装包，业务驱动分别为 `go-sql-driver/mysql`、`asyncmy`、`PyMySQL`。原 PostgreSQL DDL、源库查询和 `psycopg` 只用于离线导入或其回归夹具。上游补丁的删除行和历史设计文档保留原始语法，正常部署无需 PostgreSQL 服务。

MySQL 的锁定子句作用于当前查询块。目标所属服务的查找放在普通子查询内，外层只锁服务主键，随后在同一事务内锁目标并复核。两会话测试直接检查这两步锁住的行。[InnoDB 锁定读](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html) · [并发回归](../../backend/internal/system/target_lock_test.go)

## 3. MySQL 迁移

**已实测**。知识库迁移对源表拥有的序列读取 `last_value` 和 `is_called`，再与现有最大 ID 对照。下表后两列是源序列下一值及导入后 MySQL 实际首次插入的 ID。[PostgreSQL 序列定义](https://www.postgresql.org/docs/16/functions-sequence.html) · [迁移用例](../../deploy/knowledge/tests/test_postgres_import.py)

| 表 | 源数据 | PostgreSQL 下一值 | MySQL 首次插入 |
|---|---|---:|---:|
| `document` | 已分配的 1400 被删除 | 1401 | 1401 |
| `document_version` | 自定义起点，序列尚未被调用 | 2000 | 2000 |
| `doc_chunk` | 序列落后，仍有 ID 92 | 13 | 93 |
| `ingestion_job` | 回滚已取到 3200 的事务 | 3201 | 3201 |
| `llm_call` | 空表，自定义起点 | 4100 | 4100 |

另一套源库验证了连续 `[1,2,3]` 后插入 `4`、含中间空洞的 `[1,3,4]` 后插入 `5`、普通空表首次插入 `1`。同时核对了文档、版本、父子分块、上传文件哈希和回执。主库另用旧版五个 Goose 迁移建表，验证了高精度事件逐字复制、采样和事件水位、无效归档回滚、有效归档发布和拒绝覆盖非空目标。[主库导入用例](../../deploy/migrate/test_postgres_to_mysql.py)

## 4. 跨库一致性与重建

以下七种场景均已在真实 MySQL 和 Chroma 上验证。故障注入只控制外部请求或确认响应。MySQL 记录业务状态，Chroma 的写入确认与 MySQL 提交分别发生。[故障文档测试](../../agent/tests/test_fault_index.py) · [手册恢复测试](../../deploy/knowledge/tests/test_vector_recovery.py)

| 场景 | 结果 |
|---|---|
| MySQL 写入成功，Chroma 写入失败 | 正文、不可变版本和 `PENDING` 任务保留。归档等待成功确认。 |
| Chroma 写入成功，确认丢失 | 重试使用相同版本 ID。确认后任务进入 `INDEXED`，Go 校验本次任务及代次才发布。 |
| 同一文档重复索引 | 重放复用首次保存的内容和版本，向量条数、版本和可见结果保持一致。 |
| 旧版本候选排在前面 | MySQL 只放行当前已发布版本，迟到的旧任务也不能倒退文档指针。 |
| 文档撤下或删除 | 保留 Chroma 原候选的条件下，检索仍将文档排除。手册的向量和 BM25 路径均有检验。 |
| 整个 Chroma 数据卷丢失 | 替换专用 Compose 向量卷，两个已发布故障版本的向量数由 2 变为 0。连续两次重建都得到原来的两个 ID。逐项比对 MySQL 内容哈希、任务代次、状态和回执时间均一致。 |
| 重建中途断线 | 主 Agent 只输出已确认批次的 `--after-fd` 游标。第二批写后丢失确认，从上一游标续跑并再次全量执行，恢复全部三个已发布版本。手册在新集合构建中断时仍可通过旧集合读取全部分块，全部成功后才切换。 |

**手册模型切换也已实测**。旧镜像在默认的 15 秒配置缓存内仍可返回旧模型的分块。使用修复后的镜像，在 MySQL 提交新模型配置后立即重查，旧分块从一个命中变为零。对已使用旧模型生成的查询向量，在返回候选时按同一 SQL 语句中的当前模型复核，即使运行中的请求跨过模型切换也返回零个旧候选。[模型切换与集合恢复回归](../../deploy/knowledge/tests/test_mysql_chroma.py)

## 5. LangGraph Checkpointer

**已实测**。主 Agent 镜像中 LangGraph 为 `1.2.19`，MySQL saver 为 `3.0.0`，`asyncmy` 为 `0.2.18`。诊断子进程在调用工具时强制退出，同一线程、任务和代次从已完成阶段继续。新的任务或代次会重新取证。并发线程在重启后分别读回自己的检查点、父 ID、二进制待写数据及任务路径。关闭连接池后，MySQL 中八个原连接会话均已释放。[进程恢复与线程隔离测试](../../agent/tests/test_checkpoint_recovery.py)

## 6. 自动化测试

| 范围 | 已实际运行的检查 |
|---|---|
| Go | 91 项测试及子测试、`go vet ./...`、Goose 升级→回滚→升级、跨进程 Go/Python MCP 联调均通过。 |
| 主 Agent | 58 项测试通过，覆盖诊断恢复、双写失败、重放、过期任务和向量重建。 |
| 主库迁移 | PostgreSQL 16 → MySQL 8.4 + Chroma 的独立 CLI 迁移回归通过。 |
| Knowledge | 最终镜像共通过 47 项。15 项应用与 A2A 回归包括摄取、检索、超时、租约、集合及模型切换。另外通过了 1 项中断重建、2 项真实 PG→MySQL 导入及固定上游提交的 29 项相关回归。 |

## 7. Docker Compose 部署验证

**已实测**。使用仓库构建的镜像和 `ScriptedModel`。冷启动演练显式跳过 Chroma，检查诊断报告与降级日志后启动 Chroma。最终检查同一版本同时出现在 Chroma 候选和 MySQL 已发布回执中。[端到端脚本](../../deploy/e2e.sh)

| 演练 | Episode | 检验结果 |
|---|---|---|
| Chroma 离线冷启动 | `e2e9c5fb-d59a-432b-86fe-f70101d31a0b` | Agent 就绪、产生诊断，记录 `degraded (ConnectError)`。Chroma 恢复后归档成功，5 条判断有 5 项证据。 |
| 原 Agent 进程再次诊断 | `1841b270-4800-4529-9760-af6fe1eb12da` | 容器 ID 和启动时间相同。向量检索获得 MySQL 已发布候选，运行时记录 `search recovered`。最终 6 条判断有 6 项证据。 |
| 开启 Knowledge | `ea2449cf-1fb7-4d31-b1aa-033e193b51dd` | 8 条判断有 8 项证据，手册引用 `document:1/1/2` 与上传原文一致。 |
| 停止并恢复 MySQL | 上述三个 Episode | Go `/readyz`、Agent `/health/ready`、Knowledge `/health` 全部 `200 → 503 → 200`。Go、Agent 的存活探针在停库期间均为 200。恢复后核对三个进程身份和三个 Episode 的归档时间、输入哈希及版本。 |
| 更新模型校验后重启 Knowledge | `15165d0f-070e-4d73-b35b-d7a96eb514a0` | 读回 10 条判断、10 项证据和本轮手册原文 `document:2/2/4`。MySQL 的归档回执和 Chroma 的候选均指向本轮发布版本。 |
| 最终镜像启用 Knowledge 并在 Chroma 离线时冷启动 | `8347ae95-2ad5-4446-8566-eec4a6283f8e` | 启动后产出调查记录和诊断报告，本轮有检索降级日志。Chroma 恢复后完成归档，12 条判断有 12 项证据，包含本次上传的 `document:3/3/6`。再次停启 MySQL，三个就绪探针均 `200 → 503 → 200`，两个存活探针保持 200，三个进程和五份归档的输入哈希、发布版本及回执一致。 |

独立 Knowledge A2A 测试使用本地 embedding HTTP 端点和已发布的手册。从 Chroma 连接被拒、读超时和 HTTP 503 到恢复均已实测。混合模式在故障时返回 BM25 的已发布分块，且记录降级。纯向量模式显式返回 HTTP 502。后续请求得到经 MySQL 核验的向量命中时才记录恢复。

## 8. 已知限制和未验证项

**已知限制**。离线迁移需要停写窗口和空目标库。知识库支持正数、步长为 1、非循环的 `BIGINT` 自增序列。故障检索采用 `deterministic-v1` 词元哈希，相关性受词元重叠、哈希碰撞和候选上限影响。主 Agent 的 `INDEXED` 表示相应写入曾获确认，存储卷丢失后需要重建。

**仅静态检查**。Kubernetes 清单按 YAML、连接配置、探针与服务引用检查。

**尚未验证**。生产数据量下的导入及恢复耗时、生产语料的召回率和 P95 延迟、真实 Kubernetes 部署及外部模型效果。手册向量回归中的 embedding HTTP 服务使用本地可复现的返回值。
