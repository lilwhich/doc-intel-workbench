# DocIntel Workbench 项目交接文档（截至 `v1.4.0` / `5b21831`）

> **交接日期**：2026-12-26  
> **GitHub 仓库**：https://github.com/lilwhich/doc-intel-workbench  
> **适用对象**：后续接手维护的工程师、新会话 AI 助手，或准备执行 2C2G 公网部署/下一迭代的开发者。

---

## 1. 仓库当前基线与健康状态

| 检查项 | 当前状态 |
| :--- | :--- |
| **默认分支 `main` HEAD** | `5b21831` (`docs(v1.4): align v1.2 router report wording with rule-v2 calibration scope`) |
| **最新正式 Tag / Release** | `v1.4.0`（指向 `743cc76`，https://github.com/lilwhich/doc-intel-workbench/releases/tag/v1.4.0） |
| **历史标签序列** | `v1.0.0` → `v1.1.0` → `v1.1.1` → `v1.2.0` → `v1.3.0` → `v1.4.0`（均已推送远端，严禁 force push 改写） |
| **最新 GitHub Actions CI** | **全绿通过** — Run ID `51700037376`（Ubuntu + Python 3.12 + PostgreSQL 16 + Chroma，`1m23s`） |
| **静态检查门禁** | `ruff check app scripts eval tests` → **`0` 错误** |
| **自动化测试门禁** | `pytest -q` → **`428 passed, 0 failed, 0 warnings`** |
| **仓库安全与卫生** | `0` 死链、`0` 本机绝对路径、`0` 密钥泄露；`.env`、`tmp_debug/`、`data/uploads/`、`data/chroma/` 与外部大 PDF 均未入库 |

### 版本演进里程碑速览

| 版本 | 核心 Commit | 关键交付内容 |
| :---: | :---: | :--- |
| **`v1.0.0`** | `af7f094` | M1–M4 全链路闭环（PDF/DOCX/XLSX 解析切分、双轨入库、三层门控与 HITL 复核台、混合检索 + `qwen3-rerank`、手写受控 Agent + SQL/计算器护栏、零构建原生前端、65 题阈值标定、V1–V4 消融、CI 与 MIT 开源） |
| **`v1.1.0` / `v1.1.1`** | `9b75d4b` | B1 引用核验 `Decimal` 单位等价与 `tool_derived_numbers` 豁免（`60.0% → 86.1%`）；B2 零 LLM 快慢双路路由 `mode="auto"`（V4.1 平均 Token `-54.9%`、L4 零 LLM 短路恢复 `100%`）；B3 `DEMO_MODE` 与 VPS 部署脚本；3 份真实公开中文 PDF 端到端实测 |
| **`v1.2.0`** | `872eb9a` | 财务主表元级精度优先级裁决（修复 `24.69` 元取整丢失）；141 页完整真实年报（943 切片）全链路压测；30 题自然口语化路由对抗集与 `rule-v2` 规则快筛；README 去水分与 5 项架构局限表 |
| **`v1.3.0`** | `acf1bb8` | 阻塞解析/切分/Chroma/BM25 全面 `asyncio.to_thread` 卸载；Copy-on-Write 无锁读 `BM25MemoryIndex`；分批 Embedding 原子回滚与 FastAPI `lifespan` 启动崩溃自愈；大文档多口径/多指标自适应召回（`effective_top_k` 5→8）；禁止 Agent 心算规范 |
| **`v1.4.0` + 补丁** | `4d36ed4` / `743cc76` / `5b21831` | **源码级红队审计 P0 根治**：SQL AST 词法作用域防 CTE 遮蔽 + 严格函数白名单 + PG 最小权限只读角色 `doc_intel_sql_ro`；`CitationVerifier` 与 `gatekeeper` 6 类反幻觉边界收紧；计算器幂膨胀/`Infinity` DoS 与流式上传/ZIP 炸弹拦截；复核 `FOR UPDATE` 行锁 + `index_document` 细粒度 `doc_id` 锁 + 双向启动对账；`deploy-vps.sh` 离线先灌库修复冷启动 100% 拒答；清除 Prompt 背题字面与死配置；前端 `INDEXING` 轮询/SSE EOF 提示/加粗内 `[C#]` 渲染修复 |

---

## 2. 核心架构与代码地图

系统面向**中小团队与单机 2 核 2G 云服务器**，坚持 **零黑盒 Agent 框架（无 LangChain/LlamaIndex/LangGraph）、零本地重型模型、零前端构建工具**，所有外部推理统一走 API（Gemini + 阿里云百炼 / OpenAI 兼容接口）。

| 领域模块 | 核心文件路径 | 职责与接手要点 |
| :--- | :--- | :--- |
| **应用入口与配置** | [app/main.py](../app/main.py)、[app/config.py](../app/config.py) | `create_app()` 单次构建服务并挂载 `app.state`；`lifespan` 执行 `reconcile_on_startup()`；全局异常与 `/health` 均记录 `logger.exception`。 |
| **数据库与迁移** | [app/db/models.py](../app/db/models.py)、[app/db/migrate.py](../app/db/migrate.py)、`app/db/migrations/001`–`004` | PostgreSQL 16 + SQLAlchemy Async (`asyncpg`)；8 张核心表；`004_create_readonly_sql_role.sql` 幂等创建最小权限只读角色 `doc_intel_sql_ro`（仅授 3 张业务表 `SELECT`）。 |
| **M1 解析与切分** | `app/services/ingestion/`（[file_validator.py](../app/services/ingestion/file_validator.py)、[pipeline.py](../app/services/ingestion/pipeline.py) 等） | 64KB 流式上传校验（超限即 `413`）+ `.docx`/`.xlsx` ZIP 炸弹体积/压缩比拦截；PDF 底纹过滤、跨页续表、归一化 `[0, 1]` `bbox`；所有同步解析与切分经 `asyncio.to_thread` 卸载。 |
| **M1.5 抽取、清洗与 HITL** | `app/services/extraction/`、[precedence.py](../app/services/cleaning/precedence.py)、[gatekeeper.py](../app/services/cleaning/gatekeeper.py)、[service.py](../app/services/review/service.py) | `extra="forbid"` 抽取契约（零自报置信度）；财务主表元级精度优先于正文万元摘要；YAML 声明式 `Decimal` 清洗；三层确定性门控；复核接口先对父 `documents` 行加 `SELECT ... FOR UPDATE` 防并发变砖，热同步后再刷新返回状态。 |
| **M2 索引、检索与核验** | [index_manager.py](../app/services/retrieval/index_manager.py)、[hybrid_retriever.py](../app/services/retrieval/hybrid_retriever.py)、[citation_verifier.py](../app/services/retrieval/citation_verifier.py)、[rag_service.py](../app/services/retrieval/rag_service.py) | CoW 无锁读 `BM25MemoryIndex` + 按 `doc_id` 细粒度锁 + 本地 Chroma `RLock`；重索引遇 429 保留健康旧向量；启动双向对账（删幽灵向量 + 降级缺失向量文档）；Dense + BM25 → RRF → `qwen3-rerank`（`0.55` Layer 1 短路 + 大库多口径自适应 `top_k=8`）；严格 `CitationVerifier`。 |
| **M3 路由与受控 Agent** | [intent_router.py](../app/services/agent/intent_router.py)、[runner.py](../app/services/agent/runner.py)、[sql_tool.py](../app/services/agent/sql_tool.py)、[calc_tool.py](../app/services/agent/calc_tool.py) | `< 20 μs` 零 LLM 规则快筛（`rule-v2`，含 `borderline` 灰区标记）；手写单 Agent 循环（步数/Token/耗时三熔断）；SQL AST 作用域+白名单护栏+PG 只读事务/角色；纯 AST `Decimal` 计算器（防指数爆炸与 `Infinity`/`NaN`）。 |
| **API 与公网防刷** | [documents.py](../app/api/documents.py)、[routes_review.py](../app/api/routes_review.py)、[routes_chat.py](../app/api/routes_chat.py)、[demo_guard.py](../app/services/demo_guard.py) | `/retry` 与失败重传采用原子条件 `UPDATE ... WHERE id=:id AND status='FAILED'` 防并发互杀；`DEMO_MODE=true` 启用有界 LRU 单 IP 限流、禁止公网删文档与改复核（`403`）；默认 `TRUST_PROXY_HEADERS=false`，容器经 Nginx 时设为 `true`。 |
| **配置与外置 Prompt** | [configs/prompts/rag_answer_v1.txt](../configs/prompts/rag_answer_v1.txt)、[configs/prompts/agent_system_v1.txt](../configs/prompts/agent_system_v1.txt)、`configs/mappings/` | 已清除所有评测题硬编码字面；要求原文 `[C#]` 与工具派生结论分句、禁止心算、证据不足必须以 `[UNANSWERABLE]` 开头。 |
| **零构建原生前端** | [frontend/index.html](../frontend/index.html)、[frontend/js/app.js](../frontend/js/app.js)、[frontend/js/api.js](../frontend/js/api.js)、[frontend/js/dom.js](../frontend/js/dom.js) | 零外链 CDN、零未转义 `innerHTML`；支持 `Auto | RAG | Agent` 切换、POST SSE（含提前 EOF 断流提示）、PDF 原页 `bbox` 高亮、`trace_id` 调试器、`INDEXING` 轮询与左右对照复核台。 |
| **评测与运维部署** | `eval/`、`scripts/`、[deploy/deploy-vps.sh](../deploy/deploy-vps.sh)、[docker-compose.yml](../docker-compose.yml)、[deploy/nginx.conf](../deploy/nginx.conf) | 100 题分层评测集、30 题口语路由对抗集、阈值标定与消融脚本；2C2G 容器编排与先离线灌库再启在线 `app` 的冷启动安全部署脚本。 |

---

## 3. 必须遵守的架构红线（接手前必读）

1. **生产运行强制 `--workers 1`**：`BM25MemoryIndex` 为进程内内存索引且 ChromaDB 为本地嵌入式持久化，严禁盲目调大 Uvicorn worker 数，否则会产生复核热同步状态漂移与本地 Chroma 并发锁冲突。
2. **禁止在本地加载重型模型**：Embedding、Rerank、LLM 抽取/问答全部通过外部 API 调用，保持 2C2G 容器内存常驻 `< 350 MB`（容器硬限额 `900m`）。
3. **严禁放松安全与反幻觉护栏**：
   - `sql_tool.py` 维持严格只读分析函数白名单、3 表白名单（`documents` / `contract_ledger` / `financial_metrics_ledger`）、CTE 作用域校验、`LIMIT <= 50` 递归钳位与 `SET LOCAL ROLE doc_intel_sql_ro`；
   - `citation_verifier.py` 禁止带单位数字降级裸匹配，严禁从 SQL 字符串/UUID 列提取数字豁免；
   - 新增任何改动前，必须确保 [tests/test_redteam_v14_regressions.py](../tests/test_redteam_v14_regressions.py) 与全部 `428` 项测试零失败通过。
4. **严禁向 Git 提交敏感文件与大体积语料**：`.env`、`tmp_debug/`、`data/uploads/`、`data/chroma/` 及外部完整年报 PDF 均被 `.gitignore` 忽略，提交前须做密钥与死链扫描。
5. **VPS 冷启动灌库顺序不可颠倒**：必须先拉起 `postgres` → 在在线 `app` 启动**之前**经 `docker compose run --rm app` 执行迁移和 `seed_demo_corpus` → 再拉起 `app` 与 `nginx`，否则在线进程的 `BM25MemoryIndex` 不会感知另一容器写入的索引，导致冷启动拒答。

---

## 4. 环境搭建、常用命令与部署交接

### 4.1 本地开发与回归测试

```bash
# 1. 创建并激活 Python 3.12 虚拟环境
python -m venv .venv
# Windows: .\.venv\Scripts\Activate.ps1  |  Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# 2. 准备环境变量（参考 .env.example，切勿提交 .env）
cp .env.example .env

# 3. 确保 PostgreSQL 16 已运行（默认 127.0.0.1:5432，库 doc_intel），执行幂等迁移
python -m app.db.migrate

# 4. 可选：导入 5 份演示语料（含 1 条常驻 OPEN 复核项）
python -m scripts.seed_demo_corpus --offline-fallback-only

# 5. 运行完整质量门禁（与 GitHub Actions CI 一致）
ruff check app scripts eval tests
pytest -q

# 6. 启动本地服务（访问 http://127.0.0.1:8000/）
uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

> **本地开发注意事项**：
> - Windows 环境下若宿主机开启了系统代理导致 `git push` 直连超时，可通过 `git -c http.proxy=... -c https.proxy=... push` 推送（`gh` CLI 会自动读取系统代理）。
> - 若本地 PostgreSQL 使用便携版目录，重启系统后需先手动拉起 `postgres.exe` 再跑集成测试。

### 4.2 2C2G 云服务器一键部署清单

详细排障、Swap 配置、Nginx 超时与数据备份手册见 [docs/deployment-2c2g.md](deployment-2c2g.md)。在已安装 Docker Engine + Compose v2 的 Ubuntu/Debian 主机上执行：

```bash
git clone https://github.com/lilwhich/doc-intel-workbench.git
cd doc-intel-workbench
cp .env.example .env
# 编辑 .env，必填：POSTGRES_PASSWORD、GEMINI_API_KEY、EMBEDDING_API_KEY、RERANK_API_KEY
# 公网演示强烈建议设置：DEMO_MODE=true
# 如服务器位于中国大陆需经代理访问 Gemini，可填写 HTTPS_PROXY（NO_PROXY 默认直连 postgres 与 dashscope.aliyuncs.com）
bash deploy/deploy-vps.sh
```

脚本将自动完成：环境/Swap 提示 → 安全纯键值校验 `.env` → 构建镜像并启动 `postgres` → 离线一次性迁移与灌库 → 启动 `app` + `nginx` → 轮询 `/health` 200 并校验 `bm25_chunks > 0`。

---

## 5. 核心实测指标与已知边界

- **V4.1（`mode="auto"`，同一 `gemini-3.5-flash-lite` 栈，40 题分层消融）**：
  - 总命中率 `92.9%`（未命中的 2 题财务金额与税额 100% 准确，仅缺合同编号字面回显）、L3 跨源 `87.5%`、L4 零 LLM 短路 **`100.0%`**、L4+L5 拒答 **`100.0%`**；
  - 引用核验通过率 **`86.1%`**（分母：带引用声明数；无引用率 `14.3%`；V3 纯 RAG 为 `89.7%`）；
  - 占 80% 流量的快路径 P95 `11.2 s`（L4 拒答 P50 `4.0 s` / `0` Token），整体平均 Token `3,963`（较纯 Agent 下降 `54.9%`），整体 P95 `18.8 s`（下降 `27.9%`）。
- **真实公开文档端到端实测**：
  - 3 份公开中文 PDF（财政部差旅制度 10 页 + 苏州政府采购合同 6 页 + 黑芝麻年报精华 11 页）与 **141 页完整年报（943 切片）** 全链路实测均已留档；
  - 943 切片规模下，同主体企业语境库外题的 `qwen3-rerank` Top-1 会上漂至 `0.570–0.672`（穿透 `0.55` 后由 Layer 2 `100%` 兜底拒答），部署大型单主体知识库时建议按需将 `RAG_MIN_RERANK_SCORE` 上调至 `0.70–0.75`。
- **5 项明确已知局限（见 [README.md](../README.md#6-架构权衡与已知局限known-limitations--production-roadmap)）**：
  1. 单机 `--workers 1` + 进程内 BM25 + 本地 Chroma → 多副本需迁移至 PG `pg_trgm`/`zhparser` 或独立检索与向量服务；
  2. 进程内异步任务支持启动自愈与 `/retry`，不含断点续传 → 高吞吐需替换为 Redis + ARQ/Celery；
  3. 单租户无鉴权（仅 `DEMO_MODE` 防刷） → 多租户需接入 JWT/OIDC + RBAC + 全表 `tenant_id` / RLS；
  4. 固定合同/财报双台账 Schema → 通用化需演进为可配置动态 Schema 注册表；
  5. `intent_router.py`（`rule-v2`）定位为已知高频句式的零延迟规则快筛（100 题库内 `100.0%`、同轮校准 30 题对抗集 `93.3%`），未见口语隐喻仍有漏判上限 → 可基于已落盘的 `borderline=True` 灰区标记接入轻量分类器兜底。

---

## 6. 后续可选迭代建议（Roadmap）

1. **云端实机部署验收**（如需公网展示）：按第 4.2 节在 2C2G VPS 跑通 `deploy/deploy-vps.sh`，并验证 `DEMO_MODE=true` 下的限流 `429`、删文档/改复核 `403` 与 SSE 流式无缓冲效果。
2. **`v1.4.0` 严格口径下的全量 API 消融复测（可选）**：当前消融报告中 `V3`/`V4.1` 为 `v1.1` 真 API 跑数，`v1.4` 进一步收紧了引用核验与 SQL 护栏，若后续追求最新口径基准可在真实 API 额度下重跑 `eval.eval_ablation`。
3. **生产化演进（`v2.0` 方向）**：按优先级推进「JWT/RBAC 多租户隔离」→「灰区 `borderline=True` 轻量路由分类器」→「Redis/ARQ 持久化任务队列与多副本检索解耦」。

---

## 7. 关键文档索引

- 项目总览与快速开始：[README.md](../README.md)
- 全局架构红线：[docs/00-project-rules.md](00-project-rules.md)
- 真实工程排坑与红队加固实录（含 Case 13）：[docs/bad_cases.md](bad_cases.md)
- 2C2G 部署与运维排障手册：[docs/deployment-2c2g.md](deployment-2c2g.md)
- V1–V4.1 消融评测报告：[docs/reports/m4-ablation-eval-report.md](reports/m4-ablation-eval-report.md)
- v1.1 引用核验归因报告：[docs/reports/v1.1-citation-root-cause.md](reports/v1.1-citation-root-cause.md)
- v1.1 真实公开三类 PDF 端到端实测：[docs/reports/v1.1-real-corpus-e2e.md](reports/v1.1-real-corpus-e2e.md)
- v1.2 141 页完整年报压测报告：[docs/reports/v1.2-full-141p-e2e-stress-report.md](reports/v1.2-full-141p-e2e-stress-report.md)
- v1.2 路由器 30 题对抗集校准报告：[docs/reports/v1.2-router-ood-report.md](reports/v1.2-router-ood-report.md)
