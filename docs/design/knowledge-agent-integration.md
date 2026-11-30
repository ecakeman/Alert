# 接入运维知识库

AlertFlow 自带已归档故障检索。需要引用操作手册、值班文档时，可额外启用独立的 Python Knowledge Agent。Compose 的 `knowledge` profile 使用 `ecakeman/rag` 固定提交 `a41981c6265018e5a203e9340b3800686a31a37b` 的源码和依赖。[镜像构建文件](../../deploy/knowledge/Dockerfile)修正一处 PostgreSQL JSONB 参数转换，使检索结果能持久化并返回给调用方；若更新上游后这条 SQL 已变化，构建会停止，提示重新核对。默认演练不需要下载该镜像。

## 启动

将 `deploy/.env.example` 复制为 `deploy/.env`，设置 `ALERTFLOW_KNOWLEDGE_ENABLED=true`、非空的 `KNOWLEDGE_A2A_TOKEN`。在仓库根目录运行：

```bash
docker compose -f deploy/docker-compose.yml --profile knowledge up -d --build
```

`db-init` 为可选服务建立单独的 `knowledge` 数据库并启用 vector 扩展；上传文件保存在 `knowledge-data`。也可将 `KNOWLEDGE_A2A_URL` 指向独立运行的兼容服务，只启动默认 Compose。若 Knowledge 不可达或返回不完整，诊断报告记录信息缺口，已有现场证据仍然可用。

若 Docker 构建器无法直接连接 GitHub，但宿主机可以访问，可在宿主机检出**同一提交**，通过 `ALERTFLOW_KNOWLEDGE_BUILD_CONTEXT` 指定其 `ai/` 目录，然后运行上述 Compose 命令：

```bash
src=$(mktemp -d)
git -C "$src" init -q
git -C "$src" fetch --depth=1 https://github.com/ecakeman/rag.git a41981c6265018e5a203e9340b3800686a31a37b
git -C "$src" checkout --detach FETCH_HEAD
export ALERTFLOW_KNOWLEDGE_BUILD_CONTEXT="$src/ai"
```

## 请求和结果

Python 读取配置地址下的 `/.well-known/agent-card.json`，验证服务声明了 `knowledge-retrieval`，然后向卡片中的同源 JSON-RPC 接口发送带 bearer token 的 `message/send`。每个诊断任务以固定 `invocationId` 重试。查询包含服务名、至多四项时间轴记录、知识空间 `operations-manual` 和最多八个结果的限制。

Python 接受 `knowledge-retrieval-result-v1` 返回的原文片段：每个命中都须有文档 ID、版本 ID、片段 ID、标题和内容。报告保存这些字段，在有页码或章节时一并显示。引用手册能提供排查线索；要把线索列为本次故障的已确认结论，还需要当前故障的时间轴或 MCP 现场证据。Knowledge 的 MCP 凭据没有 Kubernetes 工具权限。

## 本地演练

在独立 Compose 项目中运行 `COMPOSE_PROFILES=knowledge COMPOSE_PROJECT_NAME=alertflow-knowledge-drill bash deploy/e2e.sh`。此模式先向 Knowledge 上传一份 `orders-api` 运维手册并等到摄取完成。演练以故障报告中能找到同一份文档的 ID、片段和原文作为检索成功的依据。
