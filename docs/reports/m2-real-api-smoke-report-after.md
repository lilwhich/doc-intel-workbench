# M2.5 真实 API 端到端冒烟复测报告（Gemini + 阿里云百炼 DashScope）

> **复测日期**：2026-12-23  
> **测试目标文档**：`C:\Users\l\Downloads\黑芝麻年报-精华版11页.pdf`（`10,092,349` 字节 ≈ `9.62 MB`，11 页，100% 原生电子文本）  
> **模型栈（脱敏）**：Gemini `gemini-3.5-flash-lite` + 阿里云百炼 `text-embedding-v4`（`/compatible-mode/v1`，`batch_size=10`）+ 阿里云百炼 `qwen3-rerank`（`/compatible-api/v1/reranks`）  
> **安全核查**：`git check-ignore -v .env` 命中 `.gitignore:12:.env`，全文与运行日志零明文 API Key。  
> **基线保留**：旧基线报告 [m2-real-api-smoke-report.md](file:///C:/Users/l/doc-intel-workbench/docs/reports/m2-real-api-smoke-report.md) 保持完整未覆盖。  
> **静态检查与回归单测**：`ruff check app scripts eval tests` **0 错误**；`pytest -v` **183/183 通过（0 失败，0 警告）**（在原 155 项基线上新增 28 项 M2.5 回归单测，覆盖百炼 `/compatible-api/v1/reranks` 路径不重复拼接、`batch_size=10` 分批、期末时点日期与非法/非季末日期校验、复合标签锚定与臆造标签拦截、同 `cite_key` 聚合去重与一过一败合并）。

---

## 0. Before vs After 核心指标对比

| 核验维度 | 03 基线（Before） | M2.5 修复后（After，真 API 全链路） | 结论 |
| :--- | :--- | :--- | :---: |
| **Gemini 抽取连通性** | 默认 `gemini-2.5-flash` 报 **HTTP 404** | 默认 `gemini-3.5-flash-lite` **HTTP 200**（`responseSchema` 零报错） | ✅ 根治 |
| **Embedding 建索引** | SiliconFlow 报 **HTTP 401**，`0/40` 入库 | 百炼 `text-embedding-v4`（`batch_size=10`）**HTTP 200**，**`41/41`** 全部入库 | ✅ 根治 |
| **Rerank 重排打分** | SiliconFlow 报 **HTTP 401**，无真实分 | 百炼 `/compatible-api/v1/reranks` + `qwen3-rerank` **HTTP 200**，无重复拼 `/rerank` | ✅ 根治 |
| **三方索引一致性** | PG `0` / Chroma `0` / BM25 `0` | PG `chroma_id` **`41/41`** == Chroma **`41`** == BM25 **`41`**（含 `structured_summary`） | ✅ 达标 |
| **复核热同步闭环** | `audit_logs.vector_synced = 0/6` | 5 条复核全部 `resolve` 后自动热同步至 `INDEXED`，**`vector_synced = 5/5 TRUE`** | ✅ 达标 |
| **分部完整抽取** | 仅抽食品业，遗漏电商业 | **食品业（`1,793,140,500.79`）与电商业（`699,379,566.36`）双分部均准确抽取**（含营业成本） | ✅ 达标 |
| **复合标签误拦** | `entity_name`/`metric_name` 误触发 3 条 `TIER2_GROUNDING` | **`entity_name`/`metric_name` 误拦数降至 `0`** | ✅ 根治 |
| **期末时点日期兼容** | `"2024年12月31日"` 报 `TIER1_RULE` 回退 `UNKNOWN-PERIOD` | 单元测试 100% 实证 `2024年12月31日 -> 2024-FY`（含 `-`/`/`/`.`），拒绝非法/非季末日期；本轮 5 条真实台账零 `UNKNOWN-PERIOD` | ✅ 根治 |
| **引用去重与反引号** | 同 `cite_key` 输出重复条目，偶现 `` `[C1]` `` | **零反引号**；Q2 句级 `4/0` 精准去重聚合为 `citations` **`2/0`**，同时在 `citation_debug` 保留句级计数 | ✅ 根治 |
| **端到端真 SSE 协议** | 因检索池空仅完成只读探测 | 真实 `/api/v1/chat/stream` 完整走通 `stage(retrieving→reranking→generating) → 8×delta → stage(verifying) → citations → trace → done` | ✅ 达标 |

---

## 1. 步骤 1：真实上传与结构化抽取（`POST /api/v1/documents/upload`）

- **请求参数**：`file=黑芝麻年报-精华版11页.pdf`，`doc_category="financial_report"`。
- **网络与重试记录**：首轮触发了一次 Gemini 上游瞬时 `HTTP 503`（状态机正确置 `FAILED` 且不污染检索池）；重跑后一次通过（HTTP `202 Accepted`，端到端上传+解析+抽取耗时 **`12,274 ms`**）。
- **文档与切片状态**：`page_count=11`、`is_scanned=false`、原始切片数 `40`、初始状态 `NEEDS_REVIEW`、`cleaning_lineage_logs` 共 **`29`** 条（`28 SUCCESS / 1 FAILED`）。

### 1.1 落库 `financial_metrics_ledger` 明细（5 条，零 `UNKNOWN-PERIOD`）

| entity_name | fiscal_period | metric_name | metric_value | metric_unit | review_status | 核对结论 |
| :--- | :---: | :--- | :---: | :---: | :---: | :--- |
| 南方黑芝麻集团股份有限公司（合并） | `2024-FY` | 营业收入 | `2464511000.0000` | CNY | `PENDING_REVIEW` | 来自 P2 审计正文 `246,451.10 万元` 换算，未混用 2023 上期数 `2,676,505,918.69` |
| 南方黑芝麻集团股份有限公司（合并） | `2024-FY` | 食品业-营业收入 | **`1793140500.7900`** | CNY | `PENDING_REVIEW` | 精确命中 P11 分部表食品业收入 |
| 南方黑芝麻集团股份有限公司（合并） | `2024-FY` | 电商业-营业收入 | **`699379566.3600`** | CNY | `PENDING_REVIEW` | 精确命中 P11 分部表电商业收入（补齐之前漏抽） |
| 南方黑芝麻集团股份有限公司（合并） | `2024-FY` | 食品业-营业成本 | `1276101014.0200` | CNY | `PENDING_REVIEW` | 精确命中 P11 分部表食品业成本 |
| 南方黑芝麻集团股份有限公司（合并） | `2024-FY` | 电商业-营业成本 | `628713305.6700` | CNY | `PENDING_REVIEW` | 精确命中 P11 分部表电商业成本 |

> **说明**：本次模型从 P2 审计报告摘要抽取了合并营业收入 `246,451.10 万元`（换算为 `2,464,511,000.00` 元，较 P5/P11 报表精确元级数字 `2,464,511,024.69` 仅差 24.69 元万元取整误差），且均未错抽 2023 上期数。

### 1.2 进入 `review_queue` 的 5 条告警明细（`entity_name`/`metric_name` 零误拦）

| # | 字段 | raw_value | trigger_tier | fuzzy_score | 触发原因（真实记录） |
| :---: | :--- | :--- | :---: | :---: | :--- |
| 1 | `metric_value` | `246,451.10` | `TIER1_RULE` | `1.000` | **真实会计勾稽生效**：总项 `营业收入=2,464,511,000.00` vs 分项之和（食品业 + 电商业 `=2,492,520,067.15`），偏差 `1.14% > 1%`（根因为原文存在 `分部间抵销 28,009,042.46` 未单列负项） |
| 2–5 | `fiscal_period`（4 条） | `2024年度` | `TIER2_GROUNDING` | `1.000` | 模型对 P11 分部表 4 条指标的 `fiscal_period` 给出的 `evidence_quote` 为 `"本公司的经营业务划分为2 个报告分部"`，该段原文确实未出现 `"2024年度"` 字样，门控按预期拦截核验 |

---

## 2. 步骤 2：人工复核收敛与阿里云百炼真实建索引 / 热同步验证

1. **人工复核收敛**：对上述 5 条 `OPEN` 复核项依次调用 `POST /api/v1/reviews/{id}/resolve`，5/5 返回 `200 OK`；第 5 条 `resolve` 提交后，台账全部升级为 `MANUALLY_APPROVED`，文档状态由 `NEEDS_REVIEW -> EXTRACTED`，并**自动触发 `post_review_sync_hook`**（无需手动调用 `/index`）。
2. **阿里云百炼 `text-embedding-v4` 真实建索引**：
   - 自动拼装 1 条 `chunk_type='structured_summary'` 台账摘要块（涵盖 5 条已核准指标），总待向量化切片数 = **`41`**；
   - 按 `embedding_batch_size=10` 自动分 5 批（`10 + 10 + 10 + 10 + 1`）调用 `https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings`，全部 HTTP 200。
3. **三方存储一致性与审计核验**：
   - `documents.status`：**`INDEXED`**
   - PostgreSQL `document_chunks` 总数：**`41`**，`chroma_id` 回填率：**`41/41`（100%）**
   - ChromaDB 向量总数：**`41`**
   - 内存 BM25 切片总数：**`41`**（三方严格一致：`41 == 41 == 41`）
   - `audit_logs` 记录数：**`5`**，**`vector_synced = TRUE` 比例：`5/5`（100%）**

---

## 3. 步骤 3：4 题真混合检索 + `qwen3-rerank` + 引用核验 + 双层拒答实测（`POST /api/v1/chat`）

| 题号 | 路由 / 拒答层 | 真实最高 `rerank_score` | LLM 调用次数 | 去重 `citations`（通/拦） | 句级原始计数（通/拦） | 耗时 `latency_ms` | Token（in / out / total） |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Q1 审计机构与意见** | `RAG_ONLY` / — | **`0.927834`** | `1` | `0 / 1`（见下方说明） | `0 / 1` | `5,520 ms` | `1,617 / 47 / 1,664` |
| **Q2 分部营收（同步）** | `RAG_ONLY` / — | **`0.904363`** | `1` | **`2 / 0`**（`C1`+`C2`） | **`4 / 0`** | `8,224 ms` | `2,106 / 130 / 2,236` |
| **Q3 一线城市差旅报销** | **`REFUSED`** / `LAYER2_LLM_ABSTAIN` | **`0.482099`** | `1` | `0 / 0`（已清空） | `0 / 0` | `10,199 ms` | `862 / 70 / 932` |
| **Q4 广东省营业收入** | **`REFUSED`** / `LAYER2_LLM_ABSTAIN` | **`0.924178`** | `1` | `0 / 0`（已清空） | `0 / 0` | `12,569 ms` | `1,970 / 76 / 2,046` |

### 逐题回答、引用与 Trace 核对明细

1. **Q1（基础表格题）**：
   - **真实回答**：`南方黑芝麻2024年年报的审计机构名称为永拓会计师事务所（特殊普通合伙）[C2]，审计意见类型为带强调事项段的无保留意见[C2]。`（事实 100% 准确、无反引号）。
   - **Trace（`4b29925f-b3cd-4602-ba3e-3be20c3b5e81`）**：Dense `15` + BM25 `15` → RRF `15` → `qwen3-rerank` Top-3：`C1`（P3 text, `0.927834`）、`C2`（P1 审计表, `0.870526`, `bm25_rank=1`, `bbox` 非空）、`C3`（P1 text, `0.841185`）。
   - **引用核验实测暴露 1 个非阻塞细节**：`C2`（P1 审计表）被核验器以 `NUMERIC_MISMATCH_IN_SOURCE: 关键数值 2024 未在引用原文中锚定` 拦截（`fuzzy_score=0.6957`、`bbox` 非空）。根因：P1 审计表原文仅含签署日期 `2025年04月24日` 与文号 `永证审字（2025）第110019号`，而 `"2024"` 位于 `section_title`（`2024 年年度财务报告 / 一、审计报告`）中；由于原文存在 4 位年份 `2025`，核验器未触发“原文无年份则放行问句年份”的豁免分支。
2. **Q2（分部数值题）**：
   - **真实回答**：精确答出食品业 **`1,793,140,500.79 元 [C1]`**（标准化数值 `1793140500.7900 CNY [C2]`）与电商业 **`699,379,566.36 元 [C1]`**（标准化数值 `699379566.3600 CNY [C2]`），零反引号。
   - **Trace（`faacac3d-e7b8-4df9-971c-9ede1a495902`）**：Top-2 为 `C1`（P11 分部表, `rerank_score=0.904363`, `bbox` 非空）与 **`C2`（热同步生成的 `structured_summary` 台账摘要块, `bm25_rank=1`, `rerank_score=0.77001`）**，直观证明热同步摘要块已实时参与混合召回！
   - **引用去重核验**：原始句级核验 **`4/0`**（2 句各引用 `C1`+`C2`），返回前端精准聚合去重为 **`2/0`**（`C1` P11 `fuzzy_score=1.0` `bbox` 非空；`C2` P1 摘要 `fuzzy_score=1.0`）。
3. **Q3（Layer 1 库外拒答题）**：
   - **真实回答**：`[UNANSWERABLE] 提供的证据片段中仅包含黑芝麻2024年年度财务报告的母公司资产负债表、报表单位说明、合并资产负债表签名、分部信息说明以及其他信息的相关审计内容，完全没有提及公司员工去一线城市出差的住宿报销标准。`
   - **Trace（`c6416cdf-e33f-47f8-8a28-740d7813489d`）**：Top-1 向量余弦相似度仅 `0.250965`、`bm25_rank=None`，但 **`qwen3-rerank` 给出的最高分为 `0.482099`**（高于沿用 `bge-reranker-v2-m3` 的默认阈值 `0.35`），因此穿过 Layer 1 后由 **Layer 2 (`LAYER2_LLM_ABSTAIN`)** 兜底成功拒答（消耗 1 次 LLM 调用、`932` tokens），未发生任何幻觉编造。
4. **Q4（Layer 2 库内陷阱题）**：
   - **真实回答**：`[UNANSWERABLE] 提供的证据片段中仅披露了南方黑芝麻公司 2024 年度的总体营业收入 [C1][C2]、电商业和食品业的营业收入 [C2] 以及母公司利润表中的营业收入 [C4]，未包含或披露广东省的分支机构或地区维度的营业收入数据。`
   - **Trace（`e8e1f575-c5ea-453f-826b-a2ece00b3ea1`）**：`top_rerank_score=0.924178`，准确识别维度缺失，触发 **`LAYER2_LLM_ABSTAIN`**，路由 `REFUSED` 且引用清空为 `[]`。

---

## 4. 步骤 4：真实 SSE 分阶段流式协议实测（`POST /api/v1/chat/stream`，Q2）

- **HTTP 状态与响应头**：`200 OK`，`content-type: text/event-stream; charset=utf-8`
- **完整 SSE 事件类型序列（严格合规）**：
  `stage(retrieving) -> stage(reranking) -> stage(generating) -> 8 × delta -> stage(verifying) -> citations -> trace -> done`
- **流式性能指标**：
  - 实测首字延迟 **`ttft_ms = 7,276 ms`**（含百炼 Embedding + Chroma + BM25 + 百炼 `qwen3-rerank` + Gemini 流式首包）
  - 端到端耗时 **`latency_ms = 8,694 ms`**（客户端 wall clock `8,698 ms`）
  - Token 统计：`prompt_tokens=2,106`、`completion_tokens=117`、`total_tokens=2,223`
- **流尾 `citations` 核验结果**：
  - 去重后 `verified_count=2, dropped_count=0`（句级原始 `sentence_verified_count=4, sentence_dropped_count=0`），`is_refused=false`
  - `C1`：P11 `2024 年年度财务报告 / 二、财务报表 / 6、分部信息`，`fuzzy_score=1.0`，`bbox=[{"page":11,"x0":0.086089,"y0":0.297622,"x1":0.895934,"y1":0.375006}]`
  - `C2`：P1 `结构化台账摘要`，`fuzzy_score=1.0`，`bbox=[]`
- **Trace ID**：`b90c2e6c-e8e3-4155-8bc5-3cb54edd1085`，零 `error` 事件，连接正常关闭。

---

## 5. 结论与后续非阻塞优化备忘（无 P0 阻塞项）

**总体判定**：**无任何 P0 阻塞问题**。Gemini `gemini-3.5-flash-lite` + 阿里云百炼 `text-embedding-v4`（`batch_size=10`）+ `qwen3-rerank`（`/compatible-api/v1/reranks`）全链路 4 步实测全部走通，达到存档与进入 `04` 阶段的前置验收标准。

以下 3 项非阻塞观测记录供后续 `04`/`05` 阶段（尤其是 `05` 阈值标定与评测门禁）统一优化：

| 优先级 | 类别 | 现象与根因 | 建议处理时机 |
| :---: | :--- | :--- | :--- |
| **P1** | `qwen3-rerank` Layer 1 阈值标定 | `qwen3-rerank` 实测分值分布明显高于 `bge-reranker-v2-m3`：库内相关题为 **`0.904–0.928`**，库外无关题 Q3 为 **`0.482`**（中间有超过 `0.42` 的宽裕分差），而默认 `RAG_MIN_RERANK_SCORE=0.35` 偏低导致 Q3 落入 Layer 2 而非 Layer 1 短路（多花 1 次 LLM 调用）。 | 在 `05` 阈值标定阶段针对 `qwen3-rerank` 正式标定 `RAG_MIN_RERANK_SCORE`（预计拐点在 **`0.55–0.65`**），恢复库外题 0 次 LLM 调用短路。 |
| **P1** | 引用核验器 4 位报告年份误拦 | Q1 中 P1 审计表原文仅写签署年份 `2025`，报告期年份 `2024` 位于 `section_title`；回答引用 `[C2]` 提及 `"2024年年报"` 时因原文存在 `2025` 而触发 `NUMERIC_MISMATCH_IN_SOURCE`。 | 后续可在 `CitationVerifier` 中对形如 `(19|20)\d{2}年` 的孤立报告年份放宽检查范围至 `section_title` / `file_name`（同时严守金额、百分比、完整日期、编号 100% 仅查原始 `content`）。 |
| **P2** | Gemini 503 抖动与分部表期间摘录 | ① 偶发 Gemini 503 时 2 次短间隔退避（`0.5s`/`1.0s`）略紧凑，可在 `.env` 将 `LLM_RETRY_BASE_DELAY_SECONDS` 适度放宽至 `1.5–2.0`；② 分部表表内无年份文本时，模型易将 `fiscal_period` 摘录指向无年份的文字段触发 `TIER2_GROUNDING`（属于保守安全行为，非错误）。 | 可按需通过配置项与 `05` 评测集持续微调。 |
