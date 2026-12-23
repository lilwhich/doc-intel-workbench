# 03 — M2 阶段交付回执：双路混合检索、重排、双层拒答与 SSE 确定性溯源

> **交付日期**：2026-12-23  
> **对应规格**：`docs/03-m2-hybrid-rag-and-sse.md`  
> **基线检查点**：`94fa96f`（`02` 阶段完成）  
> **红线核验**：严格遵守 `docs/00-project-rules.md`，零 LangChain / LlamaIndex / `sentence-transformers` / `torch`，未提前编写 `04`（Agent / SQL / 前端）或 `05`（百题消融评测）代码。

---

## 1. 交付物清单

### 1.1 `02 -> 03` 衔接边界加固与配置兼容
- `app/config.py` & `.env.example`：使用 Pydantic `AliasChoices` 同时兼容 `EMBEDDING_BASE_URL` / `EMBEDDING_API_BASE_URL` 与 `RERANK_BASE_URL` / `RERANK_API_BASE_URL`，并集中新增 Chroma 集合名、Embedding 批大小、RRF `k`/Top-M、Rerank Top-K、双层拒答阈值 `rag_min_rerank_score` 与引用核验阈值 `rag_min_citation_fuzzy` 配置。
- `app/services/review/service.py`：补齐坏报表行在人工 `resolve` 给出合法 `metric_value` 时从同 `record_id` 清洗血缘安全恢复并 Upsert `financial_metrics_ledger` 的边界逻辑，确保后续热同步链路不中断。
- `app/main.py`：修复 `RequestValidationError` 处理器通过 `jsonable_encoder(exc.errors())` 序列化自定义 `@field_validator` 的 `ValueError`；在 `lifespan` 启动时自动调用 `startup_load_bm25()` 并装配 `post_extract_hook` 与 `post_review_sync_hook`。

### 1.2 模块 A：外部 API 客户端、双路索引与混合检索（`app/services/retrieval/`）
- `app/services/retrieval/clients.py`：
  - `OpenAIEmbeddingClient`（兼容 `/embeddings`，默认 `BAAI/bge-m3`）、`HTTPRerankClient`（通过适配器兼容 SiliconFlow / Jina / DashScope `/rerank`，默认 `BAAI/bge-reranker-v2-m3`）、`GeminiChatClient`（支持同步 `:generateContent` 与真实 SSE 流式 `:streamGenerateContent?alt=sse`）。
  - 全部启用 `trust_env=True`、显式超时、最多 2 次指数退避重试（仅网络/超时/429/5xx）、延迟与 Token 统计及空输入安全短路。
- `app/services/retrieval/index_manager.py`：
  - `BM25MemoryIndex`（`rank_bm25` + `jieba` + 结构化条款号/合同编号/金额保留分词，过滤 0 分无关块）；
  - `IndexManager`：以 PostgreSQL `document_chunks` 为唯一事实源，同步管理 ChromaDB 本地持久化向量库与内存 BM25 索引；
  - 建索引拼接 `context_prefix + "\n" + content`、对核准台账生成确定性 `structured_summary` 块、推进 `EXTRACTED -> INDEXED`；
  - `sync_after_review` 接入 `post_review_sync_hook`，热同步更新摘要块并将 `audit_logs.vector_synced` 置 `TRUE`，若 Embedding API 故障绝不回滚已提交台账并保留 `vector_synced=FALSE` 供补偿；
  - `delete_document` 原子清理 Chroma + BM25 + PostgreSQL 级联记录 + 本地上传文件，杜绝幽灵召回。
- `app/services/retrieval/hybrid_retriever.py`：
  - 仅检索 `status='INDEXED'` 文档，支持 `doc_ids` / `doc_category` 过滤；
  - Dense（Chroma）+ Sparse（BM25）→ 标准 RRF 融合 `sum(1 / (k + rank))` → Rerank API 重排截断 Top-K → Layer 1 拒答门控（空库或最高 `rerank_score < 0.35` 直接短路，生成 LLM 调用次数严格为 `0`）。

### 1.3 模块 B：分阶段 SSE、流尾确定性引用核验与 Trace 持久化
- `configs/prompts/rag_answer_v1.txt`：外置版本化问答 Prompt，约束严格基于 `[C1]..[CK]` 作答与证据不足时输出 `[UNANSWERABLE]`（Layer 2 拒答）。
- `app/services/retrieval/citation_verifier.py`：纯 Python 确定性核验器——校验 `[C#]` 在 `{C1..CK}` 池内、**仅对比原始 `content`（不含 `context_prefix`）**、执行关键金额/日期/百分比/编号硬核验 + `rapidfuzz` 词面锚定、标记 `uncited_answer`。
- `app/services/retrieval/rag_service.py`：同步 `answer()` 与流式 `stream_answer()` 共用底层管道；SSE 严格按 `stage(retrieving -> reranking -> generating) -> delta* -> stage(verifying) -> citations -> trace -> done` 推送（异常走 `error` 无堆栈并干净关闭），全路径落盘 `query_traces`。
- 新增 API 路由：
  - `app/api/routes_chat.py`：`POST /api/v1/chat`、`POST /api/v1/chat/stream`
  - `app/api/routes_traces.py`：`GET /api/v1/traces`、`GET /api/v1/traces/{trace_id}`
  - `app/api/documents.py`：`POST /api/v1/documents/{doc_id}/index`、`DELETE /api/v1/documents/{doc_id}`

---

## 2. 人工审查清单逐条实证

| 审查项 | 结果 | 代码与测试实证 |
| :--- | :---: | :--- |
| 1. 零 LangChain/LlamaIndex，零本地 `sentence-transformers`/`torch` 模型加载 | **PASS** | `pyproject.toml` 依赖扫描通过（零禁用包）；`chromadb 1.5.9`、`rank-bm25`、`jieba` 正常导入；全部 Embedding/Rerank/生成均经 `httpx.AsyncClient` 走外部 HTTP API。 |
| 2. Layer 1 拒答时生成 LLM 调用次数严格为 `0` | **PASS** | `test_refusal_and_sse.py::test_layer1_refusal_calls_llm_strictly_zero_times` 同时验证 `/chat` 与 `/chat/stream` 在低 Rerank 分下触发 `LAYER1_RERANK_GATE`，断言 `chat_stub.generate_calls == 0` 且 `chat_stub.stream_calls == 0`。 |
| 3. 引用核验器仅比对原始 `content` 且能拦截篡改数字的假引用 | **PASS** | `test_citation_verifier.py` 验证：篡改 1 位金额/税率/日期均被 `NUMERIC_MISMATCH_IN_SOURCE` 拦截；仅命中 `context_prefix` 而不在原始 `content` 中的表述被 `LOW_SOURCE_GROUNDING` 拦截；伪造 `[C99]` 被 `CHUNK_ID_NOT_IN_RETRIEVED_POOL` 拦截。 |
| 4. 人工复核修正字段后无需重启即可搜到最新数值，且 `audit_logs.vector_synced=TRUE` | **PASS** | `test_index_lifecycle_and_hotsync.py` 实测合同修正金额（`2,880,000.00`）及坏报表行 Upsert 补录（`2,464,511,024.69`）后，免重启立即可在 `HybridRetriever` 搜到最新 `structured_summary` 数值，且 `audit_logs.vector_synced == True`。 |

---

## 3. 静态检查与全量测试结果

- **代码规范**：`ruff check app scripts eval tests` → **All checks passed!（0 错误）**
- **全量测试**：`pytest -v`（真实 PostgreSQL 16.11 + 真实 Chroma 持久化临时目录 + 真实 `rank_bm25`/`jieba`/`rapidfuzz`，129 项历史回归 + 26 项 M2 新增测试，负面/边界占比 > 50%）：
  - **155 passed, 0 failed, 0 warnings**（耗时 `33.54s`）
  - 新增测试文件：
    - `tests/test_hybrid_retriever.py`
    - `tests/test_citation_verifier.py`
    - `tests/test_refusal_and_sse.py`
    - `tests/test_index_lifecycle_and_hotsync.py`
    - `tests/test_traces_api.py`
