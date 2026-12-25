# 2 核 2G 云服务器生产部署与运维手册

本手册面向 **2 vCPU / 2 GB RAM / ≥ 20 GB SSD** 的轻量 Linux 云服务器（Ubuntu 22.04+ / Debian 12+），提供防 OOM、零本地重型模型权重、支持 SSE 流式透传的一键 `Docker Compose` 部署与运维方案。

---

## 1. 服务器最低配置与内存预算

| 组件 | 镜像 | 容器内存限额（`mem_limit`） | 关键调优参数 |
| :--- | :--- | :---: | :--- |
| **PostgreSQL 16** | `postgres:16-alpine` | `512m` | `shared_buffers=128MB`、`work_mem=4MB`、`effective_cache_size=384MB`、`max_connections=50` |
| **FastAPI App** | `python:3.12-slim`（多阶段构建） | `900m` | `--workers 1`（全异步 I/O + 进程内内存 BM25，常驻内存 `< 350 MB`） |
| **Nginx 反代** | `nginx:alpine` | `128m` | `client_max_body_size 15m`；`/api/v1/chat/stream` 关闭 `proxy_buffering` |
| **宿主机系统保留** | Linux 内核 + Docker Engine | `~500m` | 建议额外挂载 `1 GB` Swap 作为突发解析缓冲 |

> **为什么强制 `--workers 1`？**  
> 本系统采用“PostgreSQL 为事实源 + ChromaDB 持久化向量 + 进程内内存 BM25（`rank_bm25` + `jieba`）”架构。所有数据库查询、外部 LLM / Embedding / Rerank HTTP 请求均基于 `asyncpg` 与 `httpx.AsyncClient` 全异步非阻塞执行；单 Worker 既可将内存严格压在 2C2G 安全红线内，又从架构上根除多 Worker 间复核热同步与索引删改导致的内存 BM25 状态漂移。

---

## 2. 准备工作与 `.env` 必填清单

1. 安装 Docker Engine 与 Docker Compose v2 插件（`docker compose version` 可正常输出）。
2. 建议为 2G 宿主机开启 1 GB Swap（防偶发大 PDF 解析峰值）：
   ```bash
   sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile
   sudo mkswap /swapfile && sudo swapon /swapfile
   ```
3. 克隆仓库并基于模板创建 `.env`（**严禁将 `.env` 提交到 Git**）：
   ```bash
   cp .env.example .env
   ```
4. 在 `.env` 中填入以下必填环境变量：

| 变量名 | 说明 | 示例值 |
| :--- | :--- | :--- |
| `POSTGRES_PASSWORD` | PostgreSQL 强密码 | （自定义强口令） |
| `GEMINI_API_KEY` | Gemini API 密钥（结构化抽取、问答生成与 Function Calling） | `<your-gemini-key>` |
| `GEMINI_MODEL` | Gemini 模型名 | `gemini-3.5-flash-lite` |
| `EMBEDDING_BASE_URL` | Embedding API 基础地址 | `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| `EMBEDDING_API_KEY` | Embedding API 密钥 | `<your-dashscope-key>` |
| `EMBEDDING_MODEL` | Embedding 模型名 | `text-embedding-v4` |
| `EMBEDDING_BATCH_SIZE` | 单批向量化上限（百炼最大 10） | `10` |
| `RERANK_BASE_URL` | Rerank API 端点 | `https://dashscope.aliyuncs.com/compatible-api/v1/reranks` |
| `RERANK_API_KEY` | Rerank API 密钥 | `<your-dashscope-key>` |
| `RERANK_MODEL` | Rerank 模型名 | `qwen3-rerank` |
| `RAG_MIN_RERANK_SCORE` | Layer 1 零 LLM 短路拒答阈值（M4 标定值） | `0.55`（见 `eval/reports/rerank_threshold_calibration.json`） |
| `DEMO_MODE` | 公网演示防刷护栏开关（本地开发默认 `false`，公网演示建议 `true`） | `true` |
| `DEMO_CHAT_RPM_PER_IP` | 单 IP 每分钟对话限流（仅 `DEMO_MODE=true` 生效） | `6` |
| `DEMO_CHAT_DAILY_PER_IP` | 单 IP 每日对话限流（仅 `DEMO_MODE=true` 生效） | `40` |
| `DEMO_UPLOAD_DAILY_PER_IP` | 单 IP 每日上传/重试/建索引限流（仅 `DEMO_MODE=true` 生效） | `5` |
| `DEMO_PAGE_IMAGE_RPM_PER_IP` | 单 IP 每分钟 PDF 页面图像渲染限流（仅 `DEMO_MODE=true` 生效） | `30` |
| `TRUST_PROXY_HEADERS` | 是否信任反代头 `X-Real-IP`（直连默认 `false` 防伪造；`docker-compose.yml` 在受控 Nginx 后默认透传 `true`） | `true`（容器内） |
| `ANONYMIZED_TELEMETRY` | 关闭 ChromaDB 匿名遥测外呼（`docker-compose.yml` 已默认置 `False`） | `False` |
| `HTTPS_PROXY` *(可选)* | 国内云主机访问 Gemini API 的出站代理地址（海外主机留空） | `http://host.docker.internal:7890` |
| `NO_PROXY` *(可选)* | 不走代理直连列表（保障本地 PG 与阿里云百炼直连低延迟） | `localhost,127.0.0.1,postgres,dashscope.aliyuncs.com` |

> **公网演示防刷护栏说明（`DEMO_MODE=true`）**：
> 开启后生效四道有界 LRU 内存滑动窗口护栏（与单 Worker 架构一致）：① `/api/v1/chat` 与 `/api/v1/chat/stream` 单 IP 每分钟/每日限频（先全检后落账，超限返回 HTTP `429`）；② `/api/v1/documents/upload`、`/{doc_id}/retry`、`/{doc_id}/index` 与 `/pages/{page_num}/image` 限频防刷；③ 禁止公网 `DELETE /api/v1/documents/{doc_id}` 删除预置文档（HTTP `403`）；④ 禁止公网 `POST /api/v1/reviews/{id}/resolve` 与 `/reject` 修改预置台账与审计日志（HTTP `403`）。默认 `false` 不影响本地开发与 CI。

---

## 3. 一键构建启动与初始化演示语料

### 方式一：使用一键部署脚本（推荐）

仓库内置了 `deploy/deploy-vps.sh`，采用**安全纯键值 `.env` 解析**与**先离线灌库、再拉起在线服务**的冷启动顺序，避免在 `uvicorn` 在线进程启动后用 `docker compose exec` 写本地 ChromaDB 引发跨进程抢占与进程内 `BM25MemoryIndex` 为空导致 100% 拒答的问题：

```bash
# 确认已填写 .env（公网演示建议设置 DEMO_MODE=true）后一键部署
bash deploy/deploy-vps.sh

# 若仅需更新镜像并重启服务、跳过演示语料初始化
bash deploy/deploy-vps.sh --skip-seed
```

### 方式二：分步手动执行（严格遵守冷启动顺序）

```bash
# 1. 构建镜像并仅先拉起 postgres，等待其 healthy
docker compose build app
docker compose up -d postgres
docker compose ps

# 2. 在线 app 启动前，用一次性容器完成迁移与幂等灌库（写入 PG + ChromaDB）
docker compose run --rm app python -m app.db.migrate
docker compose run --rm app python -m scripts.seed_demo_corpus --offline-fallback-only

# 3. 再启动在线 app（lifespan 自动全量加载 BM25）与 nginx
docker compose up -d app nginx

# 4. 探活校验（应返回 HTTP 200，db_ok=true 且 bm25_chunks > 0，无任何密钥字段）
curl -fsS http://127.0.0.1/health
```

启动完成后直接浏览器访问 `http://<服务器公网IP>/` 即可进入零构建原生工作台（含文档库、跨源流式问答、Trace 调试器与左右对照人工复核工作台）。

---

## 4. 常用运维与排障命令

### 4.1 日志与资源监控
```bash
# 实时查看应用与 Nginx 日志
docker compose logs -f --tail=100 app nginx

# 实时查看各容器内存占用，确认远低于 2G 红线
docker stats --no-stream
```

### 4.2 排查 SSE 流式是否被中间层缓冲
```bash
curl -N -X POST http://127.0.0.1/api/v1/chat/stream \
  -H "Content-Type: application/json" \
  -d '{"question":"2024年食品业和电商业的营业收入分别是多少？","mode":"rag"}'
```
正常应立即看到 `event: stage`（`retrieving` → `reranking` → `generating`）逐段实时吐出，而非等待 8 秒后一次性刷屏。若前端仍被云厂商 CDN/SLB 缓冲，请在云控制台关闭对应 80/443 监听器的响应缓冲。

### 4.3 持久化数据备份与恢复
所有核心业务数据保存在 3 个 Docker 命名卷中：`postgres_data`、`uploads_data`、`chroma_data`。

```bash
# 1. 备份 PostgreSQL 全库（唯一事实源）
mkdir -p backups
docker compose exec -T postgres pg_dump -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-doc_intel}" \
  | gzip > "backups/pg_$(date +%Y%m%d_%H%M%S).sql.gz"

# 2. 备份上传原件与 Chroma 持久化目录
docker run --rm -v doc-intel-workbench_uploads_data:/src:ro -v "$(pwd)/backups:/dst" alpine \
  tar czf "/dst/uploads_$(date +%Y%m%d_%H%M%S).tar.gz" -C /src .
docker run --rm -v doc-intel-workbench_chroma_data:/src:ro -v "$(pwd)/backups:/dst" alpine \
  tar czf "/dst/chroma_$(date +%Y%m%d_%H%M%S).tar.gz" -C /src .
```

> **快速重建向量索引与大文档同步建索引超时边界提示**：
> - 由于 PostgreSQL `document_chunks` 是唯一事实源，即使 `chroma_data` 卷丢失，FastAPI 启动对账（`reconcile_on_startup`）也会自动检测缺失向量并将受影响文档安全降级为 `EXTRACTED`，随后调用 `POST /api/v1/documents/{doc_id}/index` 即可完整重建 Chroma 向量与内存 BM25；
> - **同步建索引超时边界与 Nginx 调优**：`POST /api/v1/documents/{doc_id}/index` 当前为同步请求。在 141 页完整年报（`943` 切片、95 批 `Semaphore(4)` 外部 Embedding API）实测中，全量建索引耗时约 **`104 s`**，已略超 `deploy/nginx.conf` 中普通 `location /` 默认的 `proxy_read_timeout 90s`。常规几十页文档（`< 15 s`）不受影响；若需经 Nginx 对百页级大报告手动触发同步 `/index`，建议将 `deploy/nginx.conf` 中 `proxy_read_timeout` / `proxy_send_timeout` 调高至 `180s`–`240s`，或通过 `/upload` 后台异步自动建索引路径完成入库。
