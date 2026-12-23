# M4 收官阶段交付回执（多类演示语料、百题分层评测与 V1–V4 消融、`bad_cases.md` 与 2C2G 部署打包）

> **交付日期**：2026-12-23  
> **前置检查点 Commit**：`e43ad95`（`feat(m3): build zero-build native workbench with bbox highlighting and hitl review`）  
> **规格基线**：[00-project-rules.md](file:///C:/Users/l/doc-intel-workbench/docs/00-project-rules.md)、[05-m4-eval-and-deploy.md](file:///C:/Users/l/doc-intel-workbench/docs/05-m4-eval-and-deploy.md)  
> **安全与红线核查**：`git check-ignore -v .env tmp_debug` 确认 `.env` 与 `tmp_debug/` 均受 `.gitignore` 保护；零明文密钥输出、零禁用编排框架、零本地重型模型权重。

---

## 1. 交付物清单与模块验收

### 1.1 前置存档与规格归档
- 已在干净工作树下提交 `04b` 前端工作台检查点 Commit **`e43ad95`**（`10 files changed, 4660 insertions(+)`），未夹带 `.env` 或 `tmp_debug/`。
- 已完整归档 [05-m4-eval-and-deploy.md](file:///C:/Users/l/doc-intel-workbench/docs/05-m4-eval-and-deploy.md)。

### 1.2 模块 A：多类演示语料与一键幂等初始化
- **种子脚本**：[seed_demo_corpus.py](file:///C:/Users/l/doc-intel-workbench/scripts/seed_demo_corpus.py)（零 `os.getenv` 散落；基于 PyMuPDF 内置 `china-s` + `no_new_id=True` 保证跨平台字节级确定性）。
- **合成演示语料包**（[data/demo_corpus/](file:///C:/Users/l/doc-intel-workbench/data/demo_corpus/)，总计仅 **16.8 KB**）：
  1. `企业合同分级审批与差旅报销管理办法（2026修订版）.pdf`（`3,879 B`，含 `<=50万 / 50–200万 / >200万` 审批矩阵、一/二线住宿标准，刻意省略三线城市与海外差旅标准）；
  2. `HT-2026-0101_企业云数据平台升级服务合同.pdf`（`2,875 B`，`1,285,000.00` 元 / `6%` 税率，真 API 实测自动过审 `AUTO_APPROVED -> INDEXED`）；
  3. `HT-2026-0205_智能仓储自动化产线采购合同.pdf`（`2,677 B`，`2,600,000.00` 元 / `13%` 税率，触发总经理办公会最高级审批，真 API 实测 `AUTO_APPROVED -> INDEXED`）；
  4. `HT-2026-0309_年度品牌营销全案代理合同.pdf`（`2,432 B`，小写 `880,000.00` 元 vs 大写 `捌拾陆万元整` 差额 `20,000.00` 元，真 API 实测稳定触发 `TIER1_RULE` 停留在 `NEEDS_REVIEW` + 常驻 1 条 `OPEN` 待审项）；
  5. `南方黑芝麻2024年年度报告_精简财报样本.pdf`（`4,907 B`，无外部 9.62 MB 年报路径时的 CI/云端离线兜底样本；本地自动识别复用《黑芝麻年报-精华版11页.pdf》）。
- **真实 PG16 幂等实测**：Pass 1 写入 5 份文档并完成抽取/索引（`CHROMA=66 == BM25=66`）；Pass 2 复跑 **5/5 `deduplicated=True`**，零重复文档与零重复台账。

### 1.3 模块 B：`qwen3-rerank` Layer 1 拒答阈值正式标定
- **标定脚本与结果**：[calibrate_rerank_threshold.py](file:///C:/Users/l/doc-intel-workbench/eval/calibrate_rerank_threshold.py)、[rerank_threshold_calibration.json](file:///C:/Users/l/doc-intel-workbench/eval/reports/rerank_threshold_calibration.json)（带本地分数缓存 [rerank_scores_cache.json](file:///C:/Users/l/doc-intel-workbench/eval/reports/rerank_scores_cache.json)）。
- **65 题真实阿里云百炼 API（`text-embedding-v4` + `qwen3-rerank`）实测分值分布**：
  - **库内可答题（L1+L2，50 题）**：`min = 0.801636`、`p10 = 0.864611`、`median = 0.922948`、`max = 1.000000`；
  - **库外无关题（L4，15 题）**：`min = 0.224767`、`median = 0.253192`、`p90 = 0.298965`、`max = 0.311024`（并覆盖 M2.5 实测半相关跨领域题 `0.482099`）。
- **扫描结果与落地**：推荐拐点 **`RAG_MIN_RERANK_SCORE = 0.55`**（库外 Layer 1 零 LLM 短路拦截率 **`100.00% (15/15)`**，库内误杀率 **`0.00% (0/50)`**），已同步更新至 [config.py](file:///C:/Users/l/doc-intel-workbench/app/config.py) 与 [.env.example](file:///C:/Users/l/doc-intel-workbench/.env.example)。

### 1.4 模块 C：100 题分层评测集与 V1–V4 真实 API 消融对比
- **评测数据集与脚本**：
  - [rag_agent_eval_v1.json](file:///C:/Users/l/doc-intel-workbench/eval/datasets/rag_agent_eval_v1.json)：严格 100 题（`L1=25 / L2=25 / L3=20 / L4=15 / L5=15`），零空题、零重复 ID，全部对应 `data/demo_corpus/` 真实事实与精确 `Decimal` 计算真值；
  - [eval_ablation.py](file:///C:/Users/l/doc-intel-workbench/eval/eval_ablation.py)：支持 `--variants`、`--limit`（5 层等比例分层抽样）、`--rpm` 节流、`--resume`（JSONL 逐题断点续跑）与 `--stub`（离线全 100 题单测模式）；
  - 非侵入消融开关落位于 [hybrid_retriever.py](file:///C:/Users/l/doc-intel-workbench/app/services/retrieval/hybrid_retriever.py) 与 [rag_service.py](file:///C:/Users/l/doc-intel-workbench/app/services/retrieval/rag_service.py)（默认全开，生产行为零变动）。
- **真实 API 40 题 5 层等比例分层消融结果**（`L1=10 / L2=10 / L3=8 / L4=6 / L5=6`，共 160 次实测，报告落盘于 [ablation_report.json](file:///C:/Users/l/doc-intel-workbench/eval/reports/ablation_report.json) 与 [m4-ablation-eval-report.md](file:///C:/Users/l/doc-intel-workbench/docs/reports/m4-ablation-eval-report.md)）：

| 消融版本 | L1 事实精准 | L2 表格数值 | L3 跨源推理 | L1–L3 总命中率 | 库内误拒率 | L4+L5 拒答率 | L4 零 LLM 短路 | 引用核验通过率 | P50 / P95 延迟 | 平均 Token |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **V1: Baseline Dense-Only RAG** | 90.0% | 80.0% | 50.0% | **75.0%** | 17.9% | **100.0%** | 0.0% | 0.0% | 3,461 / 6,328 ms | 1,611 |
| **V2: Hybrid RRF RAG (Dense+BM25)** | 100.0% | 80.0% | 62.5% | **82.1%** | 17.9% | **100.0%** | 0.0% | 65.7% | 3,358 / 5,058 ms | 1,753 |
| **V3: Full M2 RAG (+Rerank+DualGate+CiteVerify)** | 90.0% | 100.0% | 50.0% | **82.1%** | 7.1% | **100.0%** | **100.0%** | **69.2%** | 5,174 / 10,222 ms | 1,645 |
| **V4: Full System (M2 + M3 Agent + SQL + Calc)** | **100.0%** | **100.0%** | **87.5%** | **96.4%** | **0.0%** | **91.7%** | 0.0% | **60.0%** | 7,854 / 26,018 ms | 8,781 |

- **门禁与评测驱动迭代闭环**：
  - V4 相比 V1：**总命中率 `+21.4 pp`（`75.0% → 96.4%`）**、**L3 跨源推理 `+37.5 pp`（`50.0% → 87.5%`）**、**库内误拒率 `17.9% → 0.0%`**；
  - V3 达成 **L4 Layer 1 零 LLM 短路 `100.0%`** 与 **L2 表格 `100.0%`**；
  - 首轮真实消融还精准暴露并修复了 Agent 对库外通识题预训练泄漏与多步 Token 熔断偏紧问题（已同步固化在 [agent_system_v1.txt](file:///C:/Users/l/doc-intel-workbench/configs/prompts/agent_system_v1.txt)、[config.py](file:///C:/Users/l/doc-intel-workbench/app/config.py) 并作为 Case 8 复盘沉淀进 `docs/bad_cases.md`）。

### 1.5 模块 D：2 核 2G 生产部署打包与 `/health` 加固
- [Dockerfile](file:///C:/Users/l/doc-intel-workbench/Dockerfile) & [.dockerignore](file:///C:/Users/l/doc-intel-workbench/.dockerignore)：`python:3.12-slim` 多阶段构建、非 root `appuser`、内建 `HEALTHCHECK`、零重型本地 ML 权重、显式 `python -m app.db.migrate && exec uvicorn ... --workers 1`。
- [docker-compose.yml](file:///C:/Users/l/doc-intel-workbench/docker-compose.yml)：PG16 2C2G 调优（`shared_buffers=128MB`、`work_mem=4MB`、`effective_cache_size=384MB`、`max_connections=50`）、容器级 `mem_limit`（`512m + 900m + 128m = 1,540m`）、单 Worker 架构原因注释与三持久化卷。
- [nginx.conf](file:///C:/Users/l/doc-intel-workbench/deploy/nginx.conf)：`client_max_body_size 15m`；`/api/v1/chat/stream` 专项配置 `proxy_buffering off;`、`proxy_cache off;`、`chunked_transfer_encoding on;`、`proxy_http_version 1.1;`、`proxy_set_header Connection '';`、`proxy_read_timeout 120s;`。
- [main.py](file:///C:/Users/l/doc-intel-workbench/app/main.py) `/health` 加固：只读 `SELECT 1` 探活 + 返回 `db_ok` / `indexed_docs` / `bm25_chunks`，零环境变量/密钥字段；数据库断开返回 `503 Service Unavailable`。
- 运维手册：[deployment-2c2g.md](file:///C:/Users/l/doc-intel-workbench/docs/deployment-2c2g.md)。

### 1.6 模块 E：工程复盘与求职级文档
- [bad_cases.md](file:///C:/Users/l/doc-intel-workbench/docs/bad_cases.md)：沉淀 8 个真实发生的 M1–M4 硬核工程排坑案例，全部数字 100% 溯源至仓库实测报告。
- [README.md](file:///C:/Users/l/doc-intel-workbench/README.md)：含 Mermaid 端到端架构图、双轨入库与三层门控、纵深安全防护、4 张真实量化汇总表、本地与 2C2G Docker 一键部署指南及诚实局限/演进路线。

---

## 2. 全量测试与静态检查门禁

- **代码规范**：`.\.venv\Scripts\ruff.exe check app scripts eval tests` → **All checks passed!（0 错误）**
- **全量回归与新增测试**：`.\.venv\Scripts\pytest.exe -q` → **`292 passed in 45.71s`（0 失败，0 警告）**
  - 原有 `01`–`04b` 全部 **278 项**零回归；
  - 新增 **14 项** M4 测试：
    - [test_eval_suite.py](file:///C:/Users/l/doc-intel-workbench/tests/test_eval_suite.py)（6 项：100 题结构完整性、5 层分层抽样、确定性事实/单位/负面篡改校验、核心指标公式、Rerank 阈值扫描边界、全 100 题离线 Stub 消融与 JSONL 断点续跑）；
    - [test_seed_and_deploy.py](file:///C:/Users/l/doc-intel-workbench/tests/test_seed_and_deploy.py)（8 项：合成语料字节确定性与 M1 解析、合同 3 真实 `TIER1_RULE` 触发、PG16 幂等导入、`/health` 200 无密钥泄漏与 503 断库降级、`Dockerfile`/`docker-compose.yml`/`nginx.conf` 静态门禁）。
- **Git 卫生核验**：`git status` 仅包含预期 M4 代码、轻量合成语料、评测脚本/报告与文档，`.env`、`tmp_debug/`、`data/uploads/`、`data/chroma/` 与大体积外部年报均未进入版本库（待你确认后可打最终 M4 收官 Commit）。
