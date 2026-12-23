# 03 — M2 阶段规格：双路混合检索、重排、双层拒答与 SSE 确定性溯源

> **前置约束**：严格遵守 `00-project-rules.md` 全部红线（严禁引入 LangChain / LlamaIndex 等黑盒框架，严禁在本地 CPU 加载重型 Embedding / Rerank 模型）。本阶段只落地 **M2 检索、重排、拒答、SSE 问答、引用核验与 Trace 持久化**；不实现 Text-to-SQL / Agent 工具循环 / 前端页面（归属 `04`）。

## 1. 本阶段范围（In Scope / Out of Scope）

### In Scope（必须落地）
1. **Embedding 与 Rerank 异步 API 客户端**（`app/services/retrieval/clients.py`）：基于 `httpx.AsyncClient` 调用 `BAAI/bge-m3`（Embedding API）与 `BAAI/bge-reranker-v2-m3`（Rerank API），支持显式超时、最多 2 次退避重试与延迟统计；`config.py` 使用 `AliasChoices` 兼容 `EMBEDDING_BASE_URL` / `embedding_api_base_url` 与 `RERANK_BASE_URL` / `rerank_api_base_url`。
2. **双路索引管理与热同步闭环**（`app/services/retrieval/index_manager.py`）：
   - 落地 ChromaDB 本地持久化向量库 + `rank_bm25`（配合 `jieba` 分词）词法索引；
   - 以 PostgreSQL `document_chunks` 为唯一事实源（Single Source of Truth），打通 `EXTRACTED -> INDEXED` 状态推进；
   - 接通 `02` 预留的 `post_review_sync_hook`：台账审核/人工修正后生成确定性 `structured_summary` 块写入三方存储，并将 `audit_logs.vector_synced` 置为 `TRUE`；
   - 同步补齐 `02 -> 03` 坏报表行在人工 `resolve` 给出合法数值时的安全 Upsert 边界；
   - 实现文档删除/重建时的原子索引清理，杜绝残留脏向量与过期 BM25 词条。
3. **混合检索 + RRF 融合 + Rerank + 双层拒答门控**（`hybrid_retriever.py`）：Chroma（Top-K）+ BM25（Top-K）→ RRF 融合 → Rerank API 重排 → Rerank 最高分短路拒答 + 生成模型证据不足拒答。
4. **分阶段 SSE 流式问答与流尾确定性引用核验**（`rag_service.py` + `citation_verifier.py` + `app/api/routes_chat.py`）：同时提供 SSE 流式接口（供前端）与同步 JSON 接口（供评测脚本与集成测试），在流结束瞬间完成 `[C#]` 编号越界检查与 `rapidfuzz` 原文锚定核验。
5. **全链路 Trace 持久化与查询接口**（`app/api/routes_traces.py`）：每次请求落盘 `query_traces`，支持按 `trace_id` 查看检索分、Rerank 分、引用核验与耗时/Token 明细。
6. **全套 `pytest` 单元测试与真实 PG + Chroma 集成测试**（负面与边界用例 ≥ 50%）。

### Out of Scope（本阶段禁止提前写）
- 不实现 Function Calling 循环、Text-to-SQL、`sqlglot` AST 护栏、AST 计算器或跨源联合推理（归属 `04`）。
- 不编写前端 HTML/CSS/JS 工作台与 PDF.js 渲染页面（归属 `04`）。
- 不编写 100 题 RAG 评测集与 V1–V4 消融门禁脚本（归属 `05`）。

## 2. 索引数据架构与一致性防呆约束

### 2.1 三方存储职责与唯一事实源
- **PostgreSQL `document_chunks`**：唯一事实源（存 `id`、`doc_id`、`chunk_type`、`context_prefix`、`content`、`page_num`、`bbox`、`chroma_id`）。
- **ChromaDB（本地持久化目录，受 `config.py` 管理）**：只存向量、`chroma_id` 与最小过滤元数据（`doc_id`、`chunk_id`、`doc_category`、`chunk_type`、`page_num`）。
- **BM25（内存索引，基于 `rank_bm25` + `jieba`）**：应用启动时从 PostgreSQL 加载全部处于 `INDEXED` 状态文档的切片完成构建；单文档建索引、删除或热同步时，在异步锁保护下同步更新内存 BM25 索引。

### 2.2 检索文本 vs 核验文本的严格分离（必防暗坑）
- **写入 Chroma Embedding 与 BM25 分词的文本**：强制拼接 `context_prefix + "\n" + content`，使文件名、三级章节标题和页码直接参与语义与词法召回。
- **用于 `rapidfuzz` 引用核验的文本**：严格只使用原始 `content`，禁止包含 `context_prefix`。

### 2.3 原子建索引、删除与热同步闭环
1. **入库建索引（`EXTRACTED -> INDEXED`）**：
   - 文档进入 `EXTRACTED` 后触发索引流程（同时暴露手动触发/重建端点 `POST /api/v1/documents/{doc_id}/index`）；
   - **重要边界**：处于 `NEEDS_REVIEW`、`PARSING`、`FAILED` 的文档**严禁进入检索池**；
   - 对 `contract` / `financial_report` 且台账状态为 `AUTO_APPROVED` 或 `MANUALLY_APPROVED` 的文档，确定性地根据已核准台账字段拼装 1 条 `chunk_type='structured_summary'` 的摘要块（写入 `document_chunks`、`bbox=[]`），使其与原文块一同被检索；
   - 批量调用 Embedding API（按可配置 `batch_size` 分批，例如 16–32），为每块生成确定性 `chroma_id`（建议直接复用 `str(chunk.id)`），先清旧向量再 upsert 新向量，回填 `document_chunks.chroma_id` 并将 `documents.status` 推进至 `INDEXED`，同步刷新 BM25；
   - 若 Embedding API 失败，不得将文档错误标为 `INDEXED`，应保留 `EXTRACTED` 且清理可能写入的半残向量。
2. **复核修正热同步（接通 `02` 预留的 `post_review_sync_hook`）**：
   - 当人工在复核台修正字段使文档收敛至 `MANUALLY_APPROVED`（或已 `INDEXED` 文档的台账发生修正）时，重新生成该文档的 `structured_summary` 块，替换旧摘要块的 PostgreSQL 记录、Chroma 向量与 BM25 词条，推进文档至 `INDEXED`，并将关联 `audit_logs.vector_synced` 置为 `TRUE`；
   - 若热同步中途因外部 Embedding API 故障失败，**不得回滚已提交的人工复核台账修改**，保持 `audit_logs.vector_synced = FALSE` 并记录结构化告警日志，允许后续通过重建索引接口补偿同步。
3. **文档删除清理（`DELETE /api/v1/documents/{doc_id}`）**：
   - 删除文档时必须同时删除 Chroma 中该 `doc_id` 对应的全部向量、刷新 BM25 移出相关块、级联删除 PostgreSQL 记录及本地落盘文件，确保删除后零幽灵召回。

## 3. 模块 A：Embedding & Rerank 客户端与混合检索链路

### 3.1 外部 API 客户端（`clients.py`）
- 定义清晰的 `EmbeddingProvider` 与 `RerankProvider` 协议接口，生产环境对接标准异步 `httpx` 实现（支持 `trust_env=True`）：
  - **Embedding**：兼容 OpenAI `/embeddings` 协议，默认型号 `BAAI/bge-m3`。
  - **Rerank**：兼容主流 `/rerank` HTTP 协议（如 SiliconFlow / Jina / DashScope 风格，通过适配器隔离字段差异），默认型号 `BAAI/bge-reranker-v2-m3`。
- 均须强制显式超时、最多 2 次指数退避重试（仅网络/超时/429/5xx），并对空白 query、空候选列表做安全短路处理。

### 3.2 混合检索 + RRF 融合 + 重排（`hybrid_retriever.py`）
1. **检索范围过滤**：默认仅检索 `status='INDEXED'` 的文档；支持可选过滤参数 `doc_ids` 与 `doc_category`。知识库无已索引文档时直接走第一层拒答。
2. **双路召回**：
   - **Dense 路**：对 query 做 Embedding，从 Chroma 召回 Top-N（默认 `15`），记录余弦距离/相似度分；
   - **Sparse 路**：对 query 做 `jieba` 分词（**严禁过滤掉条款号如 `4.2`、合同编号、公司缩写和金额数字**），在 BM25 中召回 Top-N（默认 `15`）；过滤 0 分无关块，不强行凑进融合池。
3. **RRF 倒数排名融合**：标准公式 `sum(1 / (k + rank))`（`k` 默认 `60`），合并两路按 RRF 分降序截断取 Top-M（默认 `15`），同一块同时保留 `dense_rank`、`bm25_rank` 与 `rrf_score`。
4. **Rerank 重排截断**：将 RRF Top-M（`context_prefix + content`）送入 Rerank API，按相关性分降序取 Top-K（默认 `5`）作为最终证据池 `[C1]..[CK]`。若 Rerank 失败，禁止静默伪造假分数。

### 3.3 双层拒答门控
- **第一层（`LAYER1_RERANK_GATE`）**：候选池为空或最高 `rerank_score < config.rag_min_rerank_score`（默认 `0.35`），**直接短路返回标准拒答文案，生成 LLM 调用次数严格为 `0`**，`query_traces.route_type = 'REFUSED'`。
- **第二层（`LAYER2_LLM_ABSTAIN`）**：Prompt 外置于 `configs/prompts/rag_answer_v1.txt`，严格要求仅基于 `[C1]..[CK]` 作答、关键事实句末尾标 `[Ci]`；证据不足或关键维度缺失时输出显式拒答前缀 `[UNANSWERABLE]`，后端识别后置 `route_type = 'REFUSED'` 并清空无关引用。

## 4. 模块 B：SSE 分阶段流式协议与流尾确定性引用核验

### 4.1 SSE 协议（`POST /api/v1/chat/stream`）
严格按顺序推送标准 SSE 事件（`data:` 为紧凑 JSON）：
1. `event: stage`（`retrieving` → `reranking` → `generating` → `verifying`）；
2. `event: delta`（逐块流式文本 `{"content": "..."}`，保障低 TTFT；Layer 1 拒答时推送一次标准拒答文案）；
3. `event: citations`（流尾推送核验明细：`cite_key`、`chunk_id`、`doc_id`、`file_name`、`page_num`、`section_title`、`bbox`、`quote`、`verified`、`fuzzy_score`、`drop_reason`，附带 `is_refused`、`refusal_layer`、`verified_count`、`dropped_count`）；
4. `event: trace`（`trace_id`、`route_type`、`latency_ms`、`ttft_ms`、`token_usage`）；
5. `event: error`（仅异常时推送结构化错误且不含堆栈，随后干净关闭连接）；
6. `event: done`（`{"trace_id": "..."}`）。

### 4.2 同步问答接口（`POST /api/v1/chat`）
与 `/chat/stream` 共享完全相同的底层检索、拒答、核验与 Trace 落盘管道，一次性返回结构化 JSON（供评测脚本与集成测试调用）。

### 4.3 流尾确定性引用核验器（`citation_verifier.py`）
纯 Python 确定性算法，不调用额外 LLM：
1. **角标合法性**：正则提取 `[C1]`、`[C1][C2]`、`[C1, C2]` 等格式；不在召回池 `{C1..CK}` 内的编号直接拦截（`verified=False`, `drop_reason="CHUNK_ID_NOT_IN_RETRIEVED_POOL"`）。
2. **句级原文锚定（仅对比原始 `content`，不含 `context_prefix`）**：
   - **关键数字硬核验**：提取带角标陈述句中的核心金额/百分比/日期/编号（归一化千分位后），核查是否锚定在对应 `Ci`（或同句并列 `[Ci][Cj]`）原文中；不匹配则拦截（`NUMERIC_MISMATCH_IN_SOURCE`）；
   - **词面模糊锚定（`rapidfuzz`）**：低于可配置阈值（`config.rag_min_citation_fuzzy`）则拦截（`LOW_SOURCE_GROUNDING`）。
3. **无引用非拒答标记**：非拒答且无合法角标时，在 `citation_debug` 标记 `uncited_answer=True`。

## 5. 全链路 Trace 落盘与 API 端点清单（前缀 `/api/v1`）
每次问答（含 Layer 1 拒答与异常）必落盘 1 条 `query_traces`（`route_type` 为 `RAG_ONLY` 或 `REFUSED`，`retrieval_debug` / `citation_debug` / `latency_ms` / `token_usage` 完整记录，`sql_debug={}`）。

新增端点：
- `POST /documents/{doc_id}/index`（对 `NEEDS_REVIEW`/`FAILED` 返回 `409`）
- `DELETE /documents/{doc_id}`（原子清 Chroma + BM25 + PG + 本地文件，不存在返回 `404`）
- `POST /chat/stream` 与 `POST /chat`
- `GET /traces` 与 `GET /traces/{trace_id}`（不存在返回 `404`）

## 6. 验收红线与 `pytest` 测试要求
核心算法与存储逻辑均须跑真实代码（真实 PG 16 + 真实 Chroma 临时目录 + 真实 `rank_bm25`），仅 Mock 外部 HTTP API，负面/边界用例 ≥ 50%：
1. `test_hybrid_retriever.py`（BM25 捞回精确条款号、RRF 融合排序、Rerank 截断、空库/未复核文档隔离/0 分过滤）；
2. `test_citation_verifier.py`（合法引用带 `bbox`、伪造 `[C99]` 拦截、金额篡改拦截、无关内容拦截、`uncited_answer` 标记）；
3. `test_refusal_and_sse.py`（Layer 1 拒答且 LLM 调用 `0` 次、Layer 2 陷阱拒答、SSE 严格事件序、模型超时走 `error` 不挂死、空问句 `422`）；
4. `test_index_lifecycle_and_hotsync.py`（`EXTRACTED -> INDEXED`、复核修正触发热同步使新金额可搜且 `vector_synced=TRUE`、热同步 Embedding 失败不回滚台账、`NEEDS_REVIEW` 建索引 `409`、`DELETE` 后零幽灵召回、坏报表行 `resolve` Upsert 边界）；
5. `test_traces_api.py`（Trace 完整读回与 `404`）。

> 人工审查清单（写入 `m2-hybrid-rag-receipt.md`）：
> 1. 零 LangChain/LlamaIndex，零本地 `sentence-transformers`/`torch` 模型加载；
> 2. Layer 1 拒答时生成 LLM 调用次数严格为 `0`；
> 3. 引用核验器仅比对原始 `content` 且能拦截篡改数字的假引用；
> 4. 人工复核修正字段后无需重启即可搜到最新数值，且 `audit_logs.vector_synced=TRUE`。
