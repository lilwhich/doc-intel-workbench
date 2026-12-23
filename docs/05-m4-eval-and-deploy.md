# 05 — M4 收官阶段规格：多类演示语料、百题分层评测与 V1–V4 消融、`bad_cases.md` 与 2C2G 部署打包

> **前置约束**：严格遵守 `docs/00-project-rules.md` 全部红线（零禁用编排框架、零本地重型模型加载、零明文密钥入库）。本阶段聚焦 **可复现演示语料 → `qwen3-rerank` 阈值正式标定 → 百题分层评测与 V1–V4 消融 → 工程复盘与 README → 2C2G 生产部署打包**，不做无意义的新功能堆砌。

---

## 1. 本阶段范围（In Scope）

1. **一键幂等演示语料种子包**（`scripts/seed_demo_corpus.py` + `data/demo_corpus/`）：让本地启动或云端 2C2G 容器开机即可拥有跨 3 类业务文档（年报 + 合同 + 制度）的真实可演示知识库与复核队列。
2. **`qwen3-rerank` Layer 1 阈值正式标定**（`eval/calibrate_rerank_threshold.py`）：基于 M2.5 暴露的 `qwen3-rerank` 分值分布差异（库内 `~0.90+` vs 库外 `0.482`），扫描阈值区间并给出数据支撑的推荐拐点，更新默认 `RAG_MIN_RERANK_SCORE`。
3. **100 题分层评测集与 V1–V4 消融门禁脚本**（`eval/datasets/rag_agent_eval_v1.json` + `eval/eval_ablation.py`）：覆盖 5 大分层题型、支持断点续跑与 RPM 节流、输出标准对比表与门禁结论（V4 全面显著优于 V1 基线）。
4. **2C2G 云服务器一键部署打包与健康检查**（`deploy/`、`Dockerfile`、`docker-compose.yml`、`docs/deployment-2c2g.md`）：严格面向 2 核 2G 内存预算调优 PG16 + 单 Worker 异步 FastAPI + Nginx SSE 透传。
5. **工程级求职展示文档**（`docs/bad_cases.md` + 根目录 `README.md`）：沉淀 M1–M4 全部真实量化优化实录与架构说明，所有数字必须 100% 源自仓库内实测报告，严禁编造任何估算数字。

---

## 2. 模块 A：多类演示语料与一键幂等初始化（`scripts/seed_demo_corpus.py`）

为支撑跨源 Agent（查台账 + 对照制度 + 财务计算）与人工复核工作台开箱即用，在 `data/demo_corpus/` 中沉淀一套干净、脱敏、自包含的演示文档（除真实年报精华版外，其余由确定性脚本生成标准 PDF，确保字节级可复现且总体积轻量化）：
1. **财务报表类（`financial_report`）**：《南方黑芝麻2024年年度报告-精华版11页.pdf》（若本机路径存在可复用或说明导入方式，并在脚本中支持离线回退到仓库内精简版财报测试样本，确保 CI/云端无外部路径依赖）。
2. **制度政策类（`policy`）**：生成《企业合同分级审批与差旅报销管理办法（2026修订版）.pdf》（明确规定：合同金额 `<= 50万元` 部门总监审批、`50万元–200万元` 财务总监+副总裁联签、`> 200万元` 总经理办公会审批；明确规定一线/二线城市住宿标准，**刻意不写三线城市及海外差旅标准**以构造真实 Layer 2 库内陷阱）。
3. **合同类（`contract`）**：生成 3 份结构完整、含金额大小写、起止日期、税率与违约条款的商业合同 PDF：
   - 合同 1（正常合规，金额 `128.5万元`，自动过审 `AUTO_APPROVED`）；
   - 合同 2（正常合规，金额 `260万元`，触发最高级审批）；
   - 合同 3（含受控脏数据/模糊项，如大小写金额不一致或待确认条款，专门用于在人工复核工作台常驻 1–2 条真实的 `OPEN` 待审项，方便现场演示左右对照 `bbox` 高亮与 `Resolve -> 热同步`）。
- `python -m scripts.seed_demo_corpus` 必须**幂等**（基于文件 SHA-256 去重，重复执行不产生重复文档与重复台账）。

---

## 3. 模块 B：`qwen3-rerank` Layer 1 拒答阈值标定（`eval/calibrate_rerank_threshold.py`）

- 针对阿里云百炼 `qwen3-rerank`（以及未来可插拔的其他 Rerank 模型），构建标定脚本读取 `eval/datasets/rag_agent_eval_v1.json` 中的**库内可答题（正样本）**与**库外无关拒答题（负样本）**；
- 执行真实混合检索（Dense + BM25 + RRF + Rerank API），记录每题真实 Top-1 `rerank_score` 并落盘缓存（避免重复花钱调 API）；
- 扫描 `RAG_MIN_RERANK_SCORE ∈ [0.35, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70]`，输出每档的：
  - **库外题 Layer 1 短路拦截率**（即 0 次 LLM 调用直接拒答的比例）；
  - **库内题误杀拒答率（False Refusal Rate）**；
  - 推荐拐点阈值（满足误杀率 `<= 2%` 且库外短路率最大化）；
- 将标定结果写入 `eval/reports/rerank_threshold_calibration.json`，并将实测推荐拐点同步更新为 `app/config.py` 与 `.env.example` 中的默认 `RAG_MIN_RERANK_SCORE`（同时确保全部历史 278 项单测继续 100% 通过）。

---

## 4. 模块 C：100 题分层评测集与 V1–V4 消融门禁（`eval/`）

### 4.1 100 题分层评测集（`eval/datasets/rag_agent_eval_v1.json`）
严格按以下 5 层构造 **100 道**带确定性真值断言（`expected_facts` / `expected_numbers` / `expected_refusal` / `expected_route` / `expected_source_pages`）的评测题，全部紧密对应 `data/demo_corpus/` 语料，严禁编造语料中不存在的事实：

| 题型分层 | 题数 | 重点考察能力 |
| :--- | :---: | :--- |
| **L1：单文档条款/事实精准定位** | 25 | 制度条款编号、审计机构与意见、合同违约与付款条款、BM25 精确词面召回与引用 `bbox` |
| **L2：复杂表格与精确数值提取** | 25 | 年报合并/母公司/分部营收与资产表、跨页续表、防数值篡改确定性引用核验 |
| **L3：跨源联合推理（SQL + RAG + Calc）** | 20 | 统计/过滤台账 + 对照审批制度 + 同比/占比/差额 `safe_calc` 精确计算 + 复核状态核查 |
| **L4：库外无关拒答（Layer 1）** | 15 | 完全超出知识库领域的问题，验证 `qwen3-rerank` 阈值 0 次 LLM 调用短路拒答 |
| **L5：库内高相似陷阱拒答（Layer 2）** | 15 | 与库内实体高度相关但缺失特定维度（如广东省营收、三线城市住宿标准、未披露子公司数据），验证 `[UNANSWERABLE]` 零幻觉拒答 |

### 4.2 V1–V4 消融架构与运行约束（`eval/eval_ablation.py`）
通过统一的运行时消融开关（不侵入破坏生产代码结构），在同一评测集上横向对比 4 个版本：
- **V1（Baseline Dense-Only RAG）**：仅 Chroma Dense 向量召回，关闭 BM25、关闭 Rerank、关闭 Layer 1 拒答门控、关闭确定性引用核验、纯 `rag` 模式；
- **V2（Hybrid RRF RAG）**：开启 Dense + BM25 + RRF，关闭 Rerank、关闭 Layer 1 拒答门控、纯 `rag` 模式；
- **V3（Full M2 RAG）**：开启 Dense + BM25 + RRF + `qwen3-rerank` + 双层拒答门控 + 流尾确定性引用核验（`mode="rag"`）；
- **V4（Full System: M2 + M3 Agent）**：完整系统（`mode="agent"`，联动 `sql_query` AST 护栏 + `doc_search` + `safe_calc` + 确定性引用核验）。

### 4.3 确定性评测指标与防限流工程机制
- **核心指标（全部确定性程序化计算，拒绝纯拍脑袋主观打分）**：
  1. **关键事实/数值命中率（Fact/Numeric Accuracy）**：按分层统计（L1 / L2 / L3 分别出数 + 总分）；
  2. **拒答准确率（L4 + L5 Refusal Accuracy）**、**Layer 1 零 LLM 短路率（L4）** 与 **库内误拒率（L1–L3 False Refusal）**；
  3. **引用确定性核验通过率（Citation Verified Rate）** 与 **无引用率（Uncited Rate）**；
  4. **性能与成本**：P50 / P95 延迟（ms）、平均 Token 消耗/题。
- **工程化执行保障**：
  - 支持 `--variants v1,v2,v3,v4`、`--limit N`（按 5 层等比例分层抽样）、`--rpm` 节流控制、JSONL 逐题**断点续跑（`--resume`）**，防止免费/低配 API 触发 429 或网络抖动丢失进度；
  - 必须先用离线确定性 Stub 跑通全部 100 题的脚本单元测试，再使用真实 Gemini + 阿里云百炼 API 执行完整评测（若受单日额度或耗限制，至少须对 **全量 100 题跑完 V3 + V4** 或按等比例分层跑完 **V1–V4 ≥ 40 题完整真 API 消融对比**，并在报告中诚实标注样本量与执行参数，严禁混合伪造数据）。
- 报告落盘：`eval/reports/ablation_report.json` 与 `docs/reports/m4-ablation-eval-report.md`。

---

## 5. 模块 D：2 核 2G 生产部署打包（`deploy/` + `Dockerfile` + `docker-compose.yml`）

严格面向 **2 核 2G Linux 云服务器**设计轻量、防 OOM、可直接 `docker compose up -d` 拉起的部署方案：

1. **`Dockerfile`**（项目根目录）：
   - 多阶段构建（`python:3.12-slim`），仅打包运行依赖与 `app/`、`configs/`、`frontend/`、`scripts/`；
   - 以非 root 用户运行，内建 `HEALTHCHECK` 探测 `/health`；
   - 不包含本地重型 ML 权重，镜像体积精简可控。
2. **`docker-compose.yml`**（项目根目录）：
   - `postgres`（`postgres:16-alpine`）：针对 2C2G 显式调优内存参数（`shared_buffers=128MB`、`work_mem=4MB`、`effective_cache_size=384MB`、`max_connections=50`），挂载持久化卷，配置 `pg_isready` 健康检查；
   - `app`：依赖 `postgres` 健康后自动执行 `python -m app.db.migrate` 再启动 Uvicorn；
     - **关键单 Worker 约束**：显式使用 **`uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1`**（并在注释与文档中写明架构原因：当前 BM25 为进程内内存索引，单 Worker + 全异步 FastAPI 既把内存严格压在 `< 350 MB` 内，又彻底避免多 Worker 间热同步状态漂移）；
     - 配置容器级内存限额（`mem_limit: 900m` 给 `app`、`512m` 给 `postgres`、`128m` 给 `nginx`），确保整机 2G 内存留足操作系统缓冲不触发 OOM Killer；
   - `nginx`（`nginx:alpine` + `deploy/nginx.conf`）：
     - 反向代理到 `app:8000`，强制开启 `client_max_body_size 15m`；
     - **SSE 专项防缓冲配置**：对 `/api/v1/chat/stream` 单独设置 `proxy_buffering off;`、`proxy_cache off;`、`chunked_transfer_encoding on;`、`proxy_read_timeout 120s;`、`proxy_set_header Connection '';`、`proxy_http_version 1.1;`，彻底防止 Nginx 缓冲把流式 SSE 憋成白屏。
3. **`/health` 生产加固**（`app/main.py`）：
   - 保持 `GET /health` 快速响应，补充只读数据库连通性探活（`SELECT 1`）与只读统计摘要（`db_ok`、`indexed_docs`、`bm25_chunks`），不泄露任何环境变量或密钥；数据库断开时返回 `503 Service Unavailable`。
4. **运维与部署手册**（`docs/deployment-2c2g.md`）：给出服务器最低要求、`.env` 必填清单、一键启动与初始化演示语料命令、日志查看、备份 PostgreSQL 与 Chroma 持久化卷的实操步骤。

---

## 6. 模块 E：工程复盘与简历级仓库文档

1. **`docs/bad_cases.md`（真实排坑与量化复盘录）**：
   - 只记录本项目从 M1 到 M4 真实发生并解决的硬核工程案例（**全部引用仓库内真实测试报告中的实测数字，禁止任何虚构**），至少覆盖：
     1. 141 页真实年报 Word 底纹矩形引发表格列数 3 倍膨胀 + 空单元格向下抄数污染（`23.3% -> 0%`）；
     2. `pdfplumber` 逐页未清缓存引发 141 页解析内存净增 `+683.9 MB`（压降至 `+26.2 MB`，降幅 `96.2%`）；
     3. 真实年报多级表头、期末时点日期与分部间抵销触发 Tier 1 跨字段勾稽（`1.14%` 差异自动拦截进复核队列）；
     4. 切换阿里云百炼 `text-embedding-v4`（批大小 ≤ 10）与 `qwen3-rerank`（分值分布上移导致 Layer 1 阈值重标定）；
     5. Gemini 3.5 多轮 Function Calling 透传 `thoughtSignature`、SQL 报错自修复与 `MAX_STEPS` 熔断收敛；
     6. Windows 原生 ES Module MIME 错判与 `[hidden]` 样式覆盖排查；
     7. 2C2G 单 Worker + 异步 I/O 规避内存 BM25 多进程漂移与 Nginx SSE 缓冲配置。
2. **根目录 `README.md`**：
   - 结构清晰、克制专业，面向面试官 3 分钟看懂：项目定位、端到端系统架构图（Mermaid）、双轨入库与三层门控原理、受控跨源 Agent 纵深安全防护、**真实量化指标汇总表**（M1.5 性能对比、02 清洗标定表、M4 V1–V4 消融表、安全拦截率 100%）、本地启动与 Docker Compose 2C2G 一键部署指南、已知局限与演进方向。

---

## 7. 验收红线与 `pytest` 门禁

1. **新增自动化测试**：
   - `tests/test_eval_suite.py`：校验 100 题分层数据集结构完整性（严格 100 题、5 层分布准确、零空题/重复 ID）、确定性指标计算逻辑（精确率/召回率/误拒率/断点续跑）及阈值标定扫描逻辑；
   - `tests/test_seed_and_deploy.py`：校验 `seed_demo_corpus` 生成的合成 PDF 可被真实 M1 解析并幂等入库；校验 `/health` 返回 `db_ok=True` 且无密钥字段；静态校验 `Dockerfile`（非 root、健康检查）、`docker-compose.yml`（`--workers 1`、内存限制、PG 调优）与 `deploy/nginx.conf`（`proxy_buffering off`）。
2. **全量门禁**：
   - `ruff check app scripts eval tests`：**0 错误**；
   - `pytest -v`：原有 278 项 + 新增 M4 测试 **100% 通过、0 警告**；
   - 执行真实 API 的 `calibrate_rerank_threshold.py` 与 `eval_ablation.py`，产出真实可复核数据表并写回 `README.md` 与 `docs/bad_cases.md`；
   - 检查 `git status` 确保无明文 `.env`、无大体积临时文件或 `tmp_debug/` 混入版本库。
