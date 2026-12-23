# 02 阶段交付回执：LLM 结构化抽取、声明式清洗引擎与三层复核闭环

> **交付日期**：2026-12-23  
> **对应规格**：`docs/02-m1-extraction-cleaning-review.md`  
> **基线检查点**：`94d7ad9`（`01 + M1.5`）  
> **红线核验**：严格遵守 `docs/00-project-rules.md`，未引入任何禁用编排框架，未提前编写 `03`（Chroma/BM25/问答 SSE）或 `04`（Agent/SQL/前端）代码。

---

## 1. 交付物清单

### 1.1 数据库增量迁移与契约更新
- `app/db/migrations/002_add_extracted_status.sql`：幂等扩展 `documents.status` 约束，加入 `EXTRACTED` 状态（杜绝未建向量索引前虚假标记 `INDEXED`）。
- `app/db/models.py` & `app/schemas/documents.py`：同步更新 `Document` ORM 约束与 `DocStatus` 枚举。
- `app/config.py` & `.env.example`：集中新增 LLM 超时/重试、抽取字符预算、双采样开关、Prompt 与 YAML 规则文件路径配置（零散落 `os.getenv`）。
- `app/errors.py`：补充 `UnprocessableEntityError (422)`、`LLMClientError (502)`、`ExtractionError (422)`。
- `app/schemas/extraction.py` & `app/schemas/review.py`：定义强契约 Pydantic v2 模型；`LLMExtractedField` 启用 `extra="forbid"` 且**仅允许** `raw_key`、`raw_value`、`evidence_quote`、`source_chunk_index` 四个字段。

### 1.2 模块 A：异步 LLM 客户端与结构化抽取（`app/services/extraction/` + `configs/prompts/`）
- `app/services/extraction/llm_client.py`：基于原生 `httpx.AsyncClient` 实现 `GeminiLLMClient`（Pydantic Schema 自动裁剪为 Gemini `responseSchema`、显式超时、最多 2 次指数退避重试（仅针对超时/网络异常/429/5xx）、JSON 强校验、标准 `TokenUsage` 与 `latency_ms` 统计）。
- `configs/prompts/`：落地 4 份版本化纯文本 Prompt 模板：
  - `extract_contract_v1.txt` / `extract_contract_dual_v1.txt`
  - `extract_report_v1.txt` / `extract_report_dual_v1.txt`（显式写入双行多级表头联合定位与合并/母公司口径防混淆指引）。
- `app/services/extraction/extractor.py`：
  - 按 `chunk_index` 喂入 `[CHUNK_N]` + 原始 `content`（不混入 `context_prefix`），超字符预算时按文档类别做头尾/关键词/表格优先裁剪；
  - 确定性通过 `source_chunk_index` 从 `document_chunks` 反查归一化 `bbox` 与 `ocr_confidence`，越界索引显式标记降级告警；
  - 针对扫描件或开关开启时，对 `dual_sample_fields` 使用换词模板在 `temperature=0.0` 下二次抽取。

### 1.3 模块 B：声明式字段映射与纯函数清洗引擎（`configs/mappings/` + `app/services/cleaning/`）
- `configs/mappings/contract_rules.yaml` & `configs/mappings/report_rules.yaml`：声明 `gating_policy`、`fields`（别名、必填、`transient`、清洗器链、校验器链）与 `cross_field_rules`（日期先后、大小写金额差 ≤ 0.01 元、报表合计与分项容差 ≤ 1%）。
- `app/services/cleaning/registry.py`：无副作用纯函数清洗器注册表（金额、日期、税率、币种、会计期间、计量单位），金融与比率全程严格 `Decimal`，零 `float()` 强转。
- `app/services/cleaning/engine.py`：纯内存执行的 `DeclarativeCleaningEngine`，按固定顺序执行**别名归一 → 必填检查 → 清洗器管道 → 单字段校验 → 报表单位基准化（`万元/亿元 -> CNY` 且防二次放大）→ 跨字段勾稽**，产出全量字段血缘与 `safe_ledger_values`。

### 1.4 模块 C：三层确定性置信度门控（`app/services/cleaning/gatekeeper.py`）
- `ThreeTierGatekeeper` 严格独立评估三层信号（零依赖 LLM 自报置信度）：
  1. `TIER1_RULE`：必填缺失、清洗报错、单字段校验失败、跨字段勾稽失败；
  2. `TIER2_GROUNDING`：仅比对原始 `content` 的 `rapidfuzz.fuzz.partial_ratio` + `raw_value` 数字逐字防篡改锚定 + 越界 `source_chunk_index` 降级告警；
  3. `TIER3_OCR_OR_CONSISTENCY`：低 `ocr_confidence` + 双采样经同一套清洗器标准化后的值比对。
- 同记录同字段命中多层告警时自动合并为 **1 条 `OPEN` 复核项**，按 `TIER1_RULE > TIER2_GROUNDING > TIER3_OCR_OR_CONSISTENCY` 取最高级别并顺序拼接所有触发原因，同时完整保留 `fuzzy_score` 与 `ocr_score`。

### 1.5 模块 D：单事务管线衔接与复核审计 API（`app/services/extraction/pipeline.py`、`app/services/review/service.py`、`app/api/routes_review.py`）
- `ExtractionPipeline` 作为 `post_parse_hook` 接入 `IngestionPipeline`（`app/main.py` 自动装配）：
  - `policy` / `other`：`PARSED -> EXTRACTED`（跳过 LLM）；
  - `contract` / `financial_report`：`PARSED -> EXTRACTING -> EXTRACTED (AUTO_APPROVED) / NEEDS_REVIEW (PENDING_REVIEW)`；
  - 重试幂等先清理该 `doc_id` 历史未完成残留记录；脏字段安全写 `NULL`（无法解析数值的坏报表行不写坏台账但落血缘与复核），整个写入与状态推进在单一 PostgreSQL 事务内原子提交/回滚。
- 复核与血缘/审计接口（前缀 `/api/v1`）：
  - `GET /reviews`、`GET /reviews/{review_id}`
  - `POST /reviews/{review_id}/resolve`（`OPEN` 校验 409 + 人工值走 YAML 清洗校验 422 + 单事务台账更新/关闭复核/追加 `audit_logs(vector_synced=FALSE)`/状态收敛 + 预留 `post_review_sync_hook`）
  - `POST /reviews/{review_id}/reject`
  - `GET /documents/{doc_id}/lineage`、`GET /documents/{doc_id}/audits`

### 1.6 模块 E：阈值标定数据集与脚本（`eval/`）
- `eval/datasets/extraction_calibration.json`：22 份自包含合同/报表样本（总计 **182 个字段**，含 **32 个真实脏错误**，约 17.6% 混合覆盖 Tier 1/2/3 与轻度 OCR 格式噪声）。
- `eval/eval_extraction.py`：调用真实 `DeclarativeCleaningEngine` + `ThreeTierGatekeeper` 扫描 4 档 `min_fuzzy_score`，落盘 `eval/reports/extraction_calibration_report.json`。

---

## 2. 阈值标定实测结果（`python -m eval.eval_extraction`）

| min_fuzzy_score | 总字段数 | 真实错误数 | 拦截错误(TP) | 误报(FP) | 漏拦(FN) | 错误拦截召回率 | 人工复核率 | 精确率 | 推荐 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| 0.75 | 182 | 32 | 29 | 0 | 3 | 90.63% | 15.93% | 100.00% | |
| 0.80 | 182 | 32 | 29 | 0 | 3 | 90.63% | 15.93% | 100.00% | |
| **0.85** | **182** | **32** | **32** | **0** | **0** | **100.00%** | **17.58%** | **100.00%** | **RECOMMENDED** |
| 0.90 | 182 | 32 | 32 | 6 | 0 | 100.00% | 20.88% | 84.21% | |

- **结论**：`min_fuzzy_score = 0.85` 为最优拐点——错误拦截召回率达到 **100.00%（≥ 95% 红线）**，同时人工复核率控制在 **17.58%（落入 15%–25% 目标区间）**；继续上调至 `0.90` 后，轻度扫描排版噪音开始引发误报（FP 由 0 增至 6，精确率降至 84.21%）。

---

## 3. 验收红线与人工审查清单自检

| 审查项 | 结果 | 实测证据 |
| :--- | :---: | :--- |
| 1. 全套代码与 LLM Schema 绝不含模型自报 `confidence` / `bbox` | **PASS** | `LLMExtractedField` 启用 `extra="forbid"` 且字段集严格为 `{raw_key, raw_value, evidence_quote, source_chunk_index}`；集成单测已验证返回 `confidence` 字段被 Pydantic 拒绝，真实 `bbox` 确定性来自 `document_chunks`。 |
| 2. 金额、税率清洗全程 `Decimal`，零 `float()` 强转 | **PASS** | `app/services/cleaning/registry.py` 与 `engine.py` 源码中零 `float(` 调用；单测覆盖 `0.10 + 0.20 == 0.30`、中文大写金额、`万/亿` 换算与 4 位小数税率。 |
| 3. 双采样比对清洗标准化后的值，不因符号/千分位误报 | **PASS** | `gatekeeper.py` 对首次与二次采样均调用 `clean_single_field` 后比对；单测验证 `"¥1000"` vs `"1,000.00元"`、`"6%"` vs `"0.06"`、`"2026-01-05"` vs `"2026/01/05"` 均一致放行。 |
| 4. `eval_extraction.py` 4 档标定表召回率与复核率合理 | **PASS** | 见第 2 节表格，拐点 `0.85` 召回率 100.00%、复核率 17.58%。 |

---

## 4. 静态检查与全量测试结果

- **数据库迁移**：`python -m app.db.migrate` → `['001_init.sql', '002_add_extracted_status.sql']` 幂等通过，8 张核心表完整性校验 `ok: True`。
- **代码规范**：`ruff check app scripts eval tests` → **All checks passed!（0 错误）**。
- **测试套件**：`pytest -v`（连接真实 PostgreSQL 16.11，含 `01` + `M1.5` 全部 61 项回归 + `02` 新增 68 项测试，负面与边界用例占比 > 50%）：
  - **129 passed, 0 failed, 0 warnings**（耗时 `22.46s`）。
  - 新增测试文件：
    - `tests/test_cleaning_engine.py`
    - `tests/test_gatekeeper.py`
    - `tests/test_extraction_pipeline.py`
    - `tests/test_review_api.py`
    - `tests/test_calibration_script.py`
    - `tests/test_db_schema.py`（补充 `002` 与 `EXTRACTED` 状态验证）
