# 02 — M1 后半段规格：LLM 字段抽取、声明式清洗引擎与三层复核闭环

> **前置约束**：严格遵守 `00-project-rules.md` 全部红线，并在 `01` 及 `M1.5` 已落地的数据库、解析器与状态机基础上增量开发。本阶段不接入 ChromaDB/BM25/问答 SSE（归属 `03`），不写 Agent/SQL 工具与前端工作台页面（归属 `04`）。

---

## 1. 本阶段范围（In Scope / Out of Scope）

### In Scope（必须落地）
1. **增量迁移 `002`**：在 `documents.status` 状态机中补充 `EXTRACTED` 状态，确保未建向量索引前绝不虚假标记 `INDEXED`。
2. **异步 LLM 客户端与结构化抽取服务**（`app/services/extraction/`）：基于 `httpx` 调用 Gemini 结构化输出接口，按文档类型加载版本化 Prompt，实现字段抽取与高危字段双采样一致性核验。
3. **声明式字段映射与纯函数清洗引擎**（`configs/mappings/` + `app/services/cleaning/`）：基于 YAML 规则完成别名归一、金额/日期/税率/周期/单位标准化、跨字段勾稽校验，并全量记录 `cleaning_lineage_logs`。
4. **三层确定性置信度门控**（`gatekeeper.py`）：严禁信任 LLM 自报置信度，严格通过规则校验、原文 `rapidfuzz` 锚定、OCR/双采样一致性决定是否入 `review_queue`。
5. **入库管线衔接与复核/审计后端 API**（`pipeline.py` 钩子 + `app/api/routes_review.py`）：单事务写入台账/血缘/复核队列，实现复核查询、人工修正校验回写、审计日志追加及状态推进，并预留向量热同步钩子。
6. **置信度阈值标定脚本**（`eval/eval_extraction.py`）与全套 `pytest` 单元测试/集成测试。

### Out of Scope（禁止提前写）
- 不写 ChromaDB / BM25 写入、混合检索、Rerank 或 SSE 接口（`03`）。
- 不写 Text-to-SQL、`sqlglot`、计算器工具或前端页面（`04`）。

---

## 2. 数据库增量迁移与脏数据落库契约

### 2.1 增量迁移（`app/db/migrations/002_add_extracted_status.sql`）
- 扩展 `documents.status` 的 `CHECK` 约束为：`PENDING` / `PARSING` / `PARSED` / `EXTRACTING` / `NEEDS_REVIEW` / `EXTRACTED` / `INDEXED` / `FAILED`。
- 同步更新 `app/db/models.py` 与 `migrate.py`（确保按编号顺序幂等执行 `001`、`002`）。
- **状态机诚实流转规则**：
  - `policy` / `other` 类文档不走结构化台账抽取，解析完成后直接由 `PARSED -> EXTRACTED`（等待 `03` 阶段建索引后推进 `INDEXED`）。
  - `contract` / `financial_report` 类文档通过 `post_parse_hook` 进入 `PARSED -> EXTRACTING`：
    - 若三层门控产出 `0` 条复核项：台账置 `AUTO_APPROVED`，文档推进至 `EXTRACTED`。
    - 若产出 `≥ 1` 条复核项：台账置 `PENDING_REVIEW`，文档停留在 `NEEDS_REVIEW`，直至全部 `OPEN` 复核项处理完毕才推进至 `EXTRACTED`。

### 2.2 脏数据安全落库契约（防止 DB CHECK 约束顶爆入库）
- `contract_ledger` 与 `financial_metrics_ledger` 在 `001` 中设有严格的数值/日期/税率类型与约束。
- **硬约束**：当某个字段清洗失败、类型无法转换或触发单字段硬规则报错时，**禁止把脏字符串硬塞进数据库触发 IntegrityError**；该字段在台账表中应安全写入 `NULL`（对于表级 `NOT NULL` 字段如 `contract_name`、`entity_name`、`fiscal_period`、`metric_name`、`metric_unit` 缺失时，使用明确的受控占位/兜底值，如 `contract_name` 回退为 `documents.file_name`，报表无法定位有效数值的脏指标行不强行写坏行但必须落血缘与复核记录），同时把原始值、清洗错误原因完整写入 `cleaning_lineage_logs` 与 `review_queue`。

---

## 3. 模块 A：LLM 客户端与结构化抽取（`services/extraction/`）

### 3.1 统一异步客户端（`llm_client.py`）
- 延续 `01` 的轻量原则，统一使用 `httpx.AsyncClient` 调用 Gemini REST API（支持结构化 JSON Schema 输出），禁止引入重型厂商框架。
- 必须集中实现：显式超时、最多 2 次指数退避重试（仅针对超时、网络抖动、429、5xx）、响应 JSON 强校验（Pydantic v2），以及标准化的 `token_usage`（prompt/completion/total tokens）与耗时记录返回。
- 抽取结果不合法 JSON 或重试耗尽时，抛出清晰领域异常，由状态机捕获置 `FAILED`。

### 3.2 抽取输入、Prompt 外置与坐标锚定策略（`extractor.py`）
- **Prompt 外置**：版本化存放在 `configs/prompts/extract_contract_v1.txt` 与 `extract_report_v1.txt`，代码中只按配置路径加载，禁止硬编码长 Prompt。
  - **多级表头提示（来自真实年报压测经验）**：`extract_report_v1.txt` 必须明确提示模型——Markdown 表格可能包含**双行多级表头**（例如第 1 行为横向重复的父表头 `本期发生额 / 上期发生额`，第 2 行为子表头 `收入 / 成本`），抽取时须联合相邻两行表头定位列语义，严禁将上期数错抽为本期数，也严禁混淆合并报表与母公司报表口径。
- **长文档输入裁剪保护**：按 `chunk_index` 顺序喂入文档块，每块显式标注编号 `[CHUNK_0]`、`[CHUNK_1]` 及原始 `content`（不混入人工拼接前缀）。若文档过长超出可配置字符预算，合同类优先保留首部签约信息页 + 尾部签章页 + 命中金额/日期/税率关键词的块，报表类优先保留 `table` 类型块与关键摘要块。
- **绝对禁止让 LLM 猜测 `bbox` 或自报 `confidence`**：
  - LLM 结构化输出契约中，每个抽取项只要求返回：`raw_key`（原始字段名或标准键）、`raw_value`（原文提取值）、`evidence_quote`（原文逐字摘录，尽量简短精确）、`source_chunk_index`（来源块编号）。
  - 后端拿到 `source_chunk_index` 后，**确定性地从 `document_chunks` 表反查该块的归一化 `bbox` 和 `ocr_confidence`**，彻底杜绝坐标幻觉。若模型返回越界 `source_chunk_index`，记为定位缺失并降级全文档查找同时触发核验告警。
- **高危字段双采样一致性核验**：
  - 针对规则配置中 `dual_sample_fields` 列出的高危字段（如合同金额、起止日期、核心财务数值），在文档满足 `is_scanned=True` 或开关开启时，使用**第二套换词 Prompt 模板在 `temperature=0` 下执行一次轻量二次抽取**，记录 `second_sample_value` 交由门控比对。

---

## 4. 模块 B：声明式字段映射与纯函数清洗引擎（`services/cleaning/`）

### 4.1 声明式 YAML 规则规范（`configs/mappings/`）
必须落地两份真实可用的业务规则文件：`contract_rules.yaml` 与 `report_rules.yaml`，统一遵循以下声明结构：
- **基础元信息**：`doc_category`、`target_table`、`version`。
- **门控策略段（`gating_policy`）**：配置 `min_fuzzy_score`（默认 `0.85`）、`min_ocr_confidence`（默认 `0.80`）、`dual_sample_fields` 列表。
- **字段声明段（`fields`）**：每个标准字段声明 `aliases`（中英文同义别名列表）、`required`（是否必填）、`transient`（是否为仅参与勾稽不落台账主列的临时字段，例如 `contract_amount_upper_raw`）、`cleaners`（按序执行的清洗器名称列表）、`validators`（正则、长度、值域、枚举校验器列表）。
- **跨字段勾稽段（`cross_field_rules`）**：
  - 合同类必含：`end_date >= start_date`（日期先后校验）；`contract_amount` 与 `contract_amount_upper_raw` 差值不超过 `0.01` 元（大小写金额一致性校验）。
  - 报表类必含：合计项与分项之和的容差校验（当同一实体同一周期同时抽到总项与明确分项时，允许 `≤ 1%` 四舍五入误差，超差触发告警）。

### 4.2 纯函数清洗器注册表（`registry.py`）
所有清洗器必须为**无副作用纯函数**，金融与比率类一律使用 `Decimal`（严禁 `float`）：
- **文本规范类**：`strip_whitespace`（压缩多余空白）、`normalize_cn_brackets`（统一全角括号）、`to_upper_ascii`。
- **金额解析（`parse_cn_or_numeric_amount`）**：兼容千分位、货币符号（`¥`/`￥`/`RMB`/`人民币`）、`万`/`万元`/`亿`/`亿元` 单位换算，以及中文大写金额（如 `人民币壹佰贰拾捌万伍仟元整`，可借助 `cn2an` 并做边界防呆），统一标准化为精确到 `0.01` 的元级 `Decimal` 字符串；无法解析或含非法负号/乱码时抛出明确 `ValueError`。
- **日期解析（`parse_cn_date`）**：兼容 `2026年1月5日`、`2026.01.05`、`2026/1/5`、`2026-01-05` 等常见格式，输出标准 ISO `YYYY-MM-DD`，必须拒绝不存在的日历日期（如 `2026-02-30`）。
- **税率/比率解析（`parse_percentage_to_decimal`）**：兼容 `6%`、`13.0%`、`百分之六`、`0.06` 等写法，统一标准化为 4 位小数 `Decimal`（如 `0.0600`）。
- **报表周期与单位规范（`normalize_fiscal_period`、`normalize_metric_unit`）**：将 `2025年度`/`2025年报` 归一为 `2025-FY`，`2026年第一季度`/`2026Q1` 归一为 `2026-Q1`，将金额型指标的 `万元`/`亿元` 按 `Decimal` 统一换算为基准单位 `CNY`（避免 SQL 聚合时把“万”和“元”直接相加）。

### 4.3 执行引擎与血缘记录（`engine.py`）
- 引擎完全脱离数据库运行（纯内存输入输出，便于高速单测）。
- 执行顺序严格固定：**别名归一 → 必填检查 → 清洗器管道 → 单字段校验 → 跨字段勾稽**。
- **全量血缘**：无论字段成功、告警还是失败，均产出一份血缘记录写入 `cleaning_lineage_logs`，包含 `field_name`、`raw_key`、`raw_value`、`cleaned_value`、`applied_rules`（按实际执行顺序记录）、`status`（`SUCCESS`/`WARNING`/`FAILED`）及 `error_reason`。

---

## 5. 模块 C：三层确定性置信度门控（`gatekeeper.py`）

严格按以下三层独立信号判定是否需要人工复核，**严禁依赖模型自报的置信度数字**：

1. **第一层（`TIER1_RULE` — 硬规则与勾稽，一票否决）**：
   - 必填字段缺失；
   - 清洗器解析报错；
   - 单字段校验失败（如税率不在法定增值税枚举档位、金额越界、编号正则不符）；
   - 跨字段勾稽失败（如到期日早于生效日、大小写金额不符、报表分项合计超差）。
2. **第二层（`TIER2_GROUNDING` — 原文锚定核验，防抽取幻觉）**：
   - 仅对比**原始正文 `content`**（严禁拼入 `context_prefix` 干扰打分），先对空白与全半角标点做轻度归一化；
   - 使用 `rapidfuzz.fuzz.partial_ratio` 计算 `evidence_quote` 在来源块原文（及全文档兜底）中的匹配度（归一化至 `0.000–1.000`）；
   - **双重防造假校验**：除 `evidence_quote` 匹配度低于 `min_fuzzy_score` 外，若提取出的 `raw_value`（去空白/符号后）根本无法在 `evidence_quote` 或对应来源块原文中锚定，同样判定为 `TIER2_GROUNDING` 疑似幻觉。
3. **第三层（`TIER3_OCR_OR_CONSISTENCY` — 输入质量与稳定性）**：
   - 来源块的 `ocr_confidence` 非空且低于 `min_ocr_confidence`；
   - 触发了双采样的字段，两次抽取经同一套清洗器标准化后的值不一致（避免因为一次带 `¥`、一次不带 `¥` 误报不一致——**必须比较清洗标准化后的值**，若任一次清洗失败也判不一致）。

### 复核项合并防重复约束
- 若同一条记录的同一个字段同时触发多层告警（例如既命中 `TIER1_RULE` 又命中 `TIER2_GROUNDING`），**合并为 1 条 `OPEN` 复核记录**，避免人工在前端对同一字段重复审三次。
- 优先级按 `TIER1_RULE > TIER2_GROUNDING > TIER3_OCR_OR_CONSISTENCY` 取最高级别写入 `trigger_tier`，所有触发原因按顺序拼接写入 `trigger_reason`，同时保留已算出的 `fuzzy_score` 与 `ocr_score`。

---

## 6. 模块 D：事务衔接、重试幂等与复核回写 API

### 6.1 管线衔接与重跑幂等（`pipeline.py`）
- 将 `extractor -> cleaning engine -> gatekeeper -> persistence` 接入 `01` 预留的 `post_parse_hook`。
- **单事务落库**：写入/更新业务台账表、`cleaning_lineage_logs`、`review_queue`，以及将 `documents.status` 更新为 `NEEDS_REVIEW` 或 `EXTRACTED`，必须在**同一个 PostgreSQL 事务**内原子提交。
- **重试幂等防护**：当 `FAILED` 文档被重跑或对已解析文档重新触发抽取时，在同一事务内先清理该 `doc_id` 历史未完成的残留抽取记录（或基于唯一键做受控覆盖），确保不触发 `UNIQUE(source_doc_id)` 冲突，也不留下重复的 `OPEN` 复核项。

### 6.2 复核与血缘 API 契约（`app/api/routes_review.py`，前缀 `/api/v1`）
- `GET /reviews`：分页查询复核队列，支持按 `status`（默认 `OPEN`）、`doc_id`、`trigger_tier` 过滤。
- `GET /reviews/{review_id}`：返回单条复核详情，聚合返回关联的 `evidence_bbox`、`evidence_quote`、当前台账快照，以及该字段对应的 `cleaning_lineage_logs` 历史。
- `POST /reviews/{review_id}/resolve`：人工确认或修正字段（入参含 `resolved_value`、`reviewer_note`、`operator`）。
  - **状态校验**：仅允许操作 `OPEN` 状态的复核项；对已 `RESOLVED`/`REJECTED` 的项重复提交返回 `409 Conflict`。
  - **人工输入再校验**：人工提交的 `resolved_value` **必须同样走一遍该字段的 YAML 清洗器与单字段校验器**；若人工填错格式（如乱填日期或负数金额），直接返回 `422 Unprocessable Entity` 并提示错误原因，保护台账不被人工改坏。
  - **单事务回写闭环**：在同一个数据库事务内完成 4 步：
    1. 更新目标台账表对应字段值（同时更新 `field_evidence` 标记人工核验）；
    2. 更新 `review_queue`（`status='RESOLVED'`、`resolved_value`、`reviewer_note`、`resolved_at=NOW()`）；
    3. 向 `audit_logs` 追加一条不可修改的审计记录（记录 `before_value`、`after_value`、`operator`、`vector_synced=FALSE`）；
    4. 检查该 `record_id` / `doc_id` 是否还有其他 `OPEN` 复核项——若全部清零，则将台账 `review_status` 升级为 `MANUALLY_APPROVED`，并将 `documents.status` 从 `NEEDS_REVIEW` 推进至 `EXTRACTED`，随后触发预留的 `post_review_sync_hook`（本阶段默认 no-op，`03`/`04` 接入向量热同步后将 `audit_logs.vector_synced` 置 `TRUE`）。
- `POST /reviews/{review_id}/reject`：人工判定该抽取项无效/作废（仅允许 `OPEN` 状态，否则 `409`），更新状态为 `REJECTED`、追加 `audit_logs`，并在无其他 `OPEN` 项时按同样规则收敛状态。
- `GET /documents/{doc_id}/lineage`：按时间顺序返回指定文档的完整字段清洗血缘日志。
- `GET /documents/{doc_id}/audits`：返回指定文档的全部复核审计轨迹。

---

## 7. 模块 E：阈值标定脚本（`eval/eval_extraction.py`）

用于支撑简历和面试中的“阈值来自实验标定而非拍脑袋”：
- 构建一份自包含、可复现的标定数据集（`eval/datasets/extraction_calibration.json`），包含至少 **20 份模拟合同/报表片段（总计 ≥ 100 个字段）**，其中显式标注真值，并按约 20% 比例混入真实脏错误样本（原文不存在的幻觉摘录、篡改数字、大小写金额冲突、日期倒置、低 OCR 置信度模糊数字）。
- 脚本执行真实 `DeclarativeCleaningEngine` + `Gatekeeper` 逻辑，固定 Tier 1 与 Tier 3，对 `min_fuzzy_score` 扫描 `[0.75, 0.80, 0.85, 0.90]` 四个档位。
- 输出清晰的终端对比表并落盘 JSON 报告，必须包含每个档位的：**总字段数、真实错误数、错误拦截召回率（目标 ≥ 95%）、人工复核率（目标尽量压在 15%–25% 区间）**，并自动标出推荐拐点阈值。

---

## 8. 验收红线与 `pytest` 测试要求

全部清洗、校验、门控、事务与标定逻辑均须执行真实代码，仅允许对外部 LLM HTTP 请求使用 `httpx.MockTransport` 或确定性假客户端；**负面与边界用例占比不少于 50%**：

1. **`test_cleaning_engine.py`**（纯算法，不依赖 DB）：
   - 正向：覆盖 `¥1,205,000.00`、`128.5万元`、`1.2亿元`、`人民币壹佰贰拾捌万伍仟元整`、`2026年1月5日`、`2026.01.05`、`6%`、`百分之十三`、`2025年度`、`2026年第一季度`、中英文别名映射、金融数值严格 `Decimal` 无浮点误差。
   - 负面：无效日期 `2026-02-30`、无法解析金额乱码、负数/超大越界金额、非法税率 `7%`、大小写金额差 100 元、到期日早于生效日、报表分项合计超差 5%，断言血缘记录状态与原因 100% 精确。
2. **`test_gatekeeper.py`**（纯算法，不依赖 DB）：
   - 正向：合规字段 + 完整原文摘录 + 高 OCR 置信度 + 双采样（格式不同但清洗值一致，如 `"¥1000"` vs `"1,000.00元"`）不触发复核。
   - 负面：伪造 `evidence_quote`（原文不存在）、`evidence_quote` 存在但 `raw_value` 被篡改、低 `ocr_confidence`、双采样标准化后仍冲突、单字段同时命中三层时正确合并为 1 条 `TIER1_RULE` 复核项且不丢失各层原因与分数。
3. **`test_extraction_pipeline.py`**（集成真实 PG 16）：
   - 正常合同自动推进 `EXTRACTED` + `AUTO_APPROVED`；
   - 含脏字段（如非法税率 + 金额矛盾）的合同**不触发 DB IntegrityError**，安全落台账（脏列为 `NULL`）+ `NEEDS_REVIEW` + 血缘 + 复核单；
   - 模拟写 `review_queue` 阶段数据库报错，验证整个事务原子回滚（不留孤儿台账）；
   - `policy` 文档跳过结构化抽取直接进 `EXTRACTED`；
   - `source_chunk_index` 正确回填来自 `document_chunks` 的归一化 `bbox`；越界索引安全降级告警；
   - LLM 超时/返回畸形 JSON 触发受控重试后置 `FAILED`，且重跑幂等不产生重复复核项。
4. **`test_review_api.py`**（集成真实 PG 16）：
   - 查询 `OPEN` 队列、查看详情含血缘与 `bbox`；
   - `resolve` 修正最后一条复核项后，台账值更新、`audit_logs` 追加且 `vector_synced=FALSE`、台账升级 `MANUALLY_APPROVED`、文档推进 `EXTRACTED`；
   - 负面：重复 `resolve` 返回 `409`；人工提交非法日期/负数金额返回 `422` 且数据库零改动；不存在的 `review_id` 返回 `404`；`reject` 流程正确落审计日志。
5. **`test_calibration_script.py`**：
   - 运行标定逻辑验证输出包含全部 4 个阈值档位，且默认推荐阈值满足错误拦截召回率 `≥ 95%`。
