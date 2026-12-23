# M2 真实 API 端到端冒烟诊断报告（《黑芝麻年报-精华版11页.pdf》）

> **测试日期**：2026-12-23  
> **测试目标文档**：`C:\Users\l\Downloads\黑芝麻年报-精华版11页.pdf`（`10,092,349` 字节 ≈ `9.62 MB`，11 页）  
> **安全核查**：`git check-ignore -v .env` 命中 `.gitignore:12:.env`，全文零明文 API Key 输出；测试期间未修改任何业务代码、Prompt、阈值或 `.env` 文件。  
> **前置代码状态**：`03`（M2）全量代码已落地，`ruff check` 0 错误，`pytest -v` 155/155 通过（0 警告）。

---

## 0. 文档底层物理结构预检（PyMuPDF）

| 页码 | 有效字符数 | 内嵌图像数 | 图像覆盖率 | 文本层状态 | 首行内容摘要 |
| :---: | :---: | :---: | :---: | :---: | :--- |
| P01 | 1,012 | 0 | 0.000 | 原生电子文本 | 一、审计报告 / 审计意见类型 带强调事项段的无保留意见 |
| P02 | 1,323 | 0 | 0.000 | 原生电子文本 | 2024 年度实现营业收入 246,451.10 万元... |
| P03 | 1,215 | 0 | 0.000 | 原生电子文本 | 审计报告签章说明 + 合并资产负债表起始 |
| P04–P10 | 698–957 | 0 | 0.000 | 原生电子文本 | 合并资产负债表续表、母公司资产负债表、利润表 |
| P11 | 1,490 | 0 | 0.000 | 原生电子文本 | 原报告第 127 页：6、分部信息（食品业 / 电商业） |

- **结论**：全 11 页均完整保留原生电子文本层（0 扫描页，不触发 OCR），解析切分耗时约 `2.3s`，产出 **40 个有效切片**，文件大小 `9.62 MB < 10 MB` 上传上限。

---

## 1. 步骤 1：真实 API 连通性与 M1 字段抽取冒烟

### 1.1 按 `.env` 原样配置首轮直跑（暴露 P0 模型下线报错）
- **配置快照（脱敏）**：`GEMINI_MODEL=gemini-2.5-flash`、`EMBEDDING_BASE_URL=https://api.siliconflow.cn/v1`（`BAAI/bge-m3`）、`RERANK_BASE_URL=https://api.siliconflow.cn/v1`（`BAAI/bge-reranker-v2-m3`）。
- **网络与代理验证**：系统代理为 `http://127.0.0.1:12450`，生产 `httpx.AsyncClient(trust_env=True)` 自动识别并穿透代理成功。
- **实测报错（原样记录）**：
  - 阶段：`POST /api/v1/documents/upload` → `ExtractionPipeline` → `GeminiLLMClient.generate_structured`
  - HTTP 状态码：**`404 NOT_FOUND`**（耗时 `1,477 ms`）
  - 响应体摘要：
    ```json
    {
      "error": {
        "code": 404,
        "message": "This model models/gemini-2.5-flash is no longer available to new users. Please update your code to use models/gemini-3.5-flash-lite for the latest features and improvements.",
        "status": "NOT_FOUND"
      }
    }
    ```
  - 状态机表现：`documents.status = FAILED`，`error_message = "Gemini API 请求被拒绝（HTTP 404）"`，40 个切片保留在 `document_chunks`，未发生异常崩溃。

### 1.2 临时内存覆盖模型名为 `gemini-3.5-flash-lite`（不改 `.env` 与代码）二轮实测
经 `/v1beta/models` 探测确认当前 Key 可用 `models/gemini-3.5-flash-lite` 与 `models/gemini-3.5-flash`，使用临时脚本在内存覆盖 `gemini_model="gemini-3.5-flash-lite"` 后重跑步骤 1：
- **Gemini `responseSchema` 兼容性**：**完全兼容，返回 HTTP 200（无 `$defs`/`anyOf`/`additionalProperties` 400 报错）**！
- **耗时与 Token**：端到端上传+解析+抽取 `8,198 ms`（其中 Gemini 抽取 `5,876 ms`，`prompt_tokens=11,904`、`completion_tokens=2,284`、`total_tokens=14,188`）。
- **文档最终状态**：`NEEDS_REVIEW`（`chunk_count=40`、`lineage_count=27`（25 SUCCESS / 2 FAILED）、`review_queue_count=6`）。
- **落库 `financial_metrics_ledger` 明细（4 条）**：

| entity_name | fiscal_period | metric_name | metric_value | metric_unit | review_status | 核对结论 |
| :--- | :--- | :--- | :---: | :---: | :---: | :--- |
| 南方黑芝麻集团股份有限公司 | `2024-FY` | 营业收入 | `2464511000.0000` | CNY | `AUTO_APPROVED` | P2 审计正文 `246,451.10万元` 准确换算 |
| 南方黑芝麻集团股份有限公司（合并） | `2024-FY` | 营业收入 | **`2464511024.6900`** | CNY | `PENDING_REVIEW` | **精确命中 2024 本期合并数，未错抽 2023 上期数 `2,676,505,918.69`** |
| 南方黑芝麻集团股份有限公司 | `UNKNOWN-PERIOD` | 资产总计 | `4608467567.0800` | CNY | `PENDING_REVIEW` | 数值精确，但 `fiscal_period` 因 `"2024年12月31日"` 解析失败回退 |
| 食品业分部 | `2024-FY` | 食品业-营业收入 | `1793140500.7900` | CNY | `PENDING_REVIEW` | 数值精确；电商业分部未在同轮抽取返回 |

- **进入 `review_queue` 的 6 条告警明细**：
  1. `fiscal_period`（2 条，`TIER1_RULE`）：原文 `"2024年12月31日"` → `无法解析会计期间：2024年12月31日`（`fuzzy_score=1.000`）；
  2. `entity_name`（2 条，`TIER2_GROUNDING`）：模型按 Prompt 示例合成了 `"南方黑芝麻集团股份有限公司（合并）"` 与 `"食品业分部"`，不在单行原文中连续出现 → 触发 `raw_value 无法在原文摘录或来源块中锚定`；
  3. `fiscal_period`（1 条，`TIER2_GROUNDING`）：分部表未写 `"2024年度"`，模型以 `"营业收入"` 为引文 → 被 `raw_value` 锚定拦截；
  4. `metric_name`（1 条，`TIER2_GROUNDING`）：模型按 Prompt 示例合成了 `"食品业-营业收入"`，原文列头与行头分离 → 被 `raw_value` 锚定拦截。

---

## 2. 步骤 2：人工复核收敛、真实 Embedding 建索引与热同步验证

### 2.1 人工复核闭环表现（真实 PostgreSQL 16）
- 对 6 条 `OPEN` 复核项依次调用真实 `POST /api/v1/reviews/{id}/resolve`（其中 2 条 `fiscal_period="2024年12月31日"` 被人工输入再校验 `422` 正确拦截后回退 `/reject`，其余 4 条 `resolve` 返回 `200`）。
- 全部 6 条收敛后，台账升级 `MANUALLY_APPROVED`，文档状态由 `NEEDS_REVIEW` 推进至 `EXTRACTED`，并自动触发 `post_review_sync_hook`（`sync_after_review`）。

### 2.2 真实 SiliconFlow Embedding & Rerank API 连通性报错（P0 阻断）
- **Embedding API 报错（原样记录）**：
  - 请求：`POST https://api.siliconflow.cn/v1/embeddings`（`model=BAAI/bge-m3`，`batch_size=16`，Key 长度 54、无空格/引号）
  - HTTP 状态码：**`401 Unauthorized`**（耗时 `174 ms`）
  - 响应体摘要：`{"code":30014,"data":null,"message":"Token is invalid."}`
- **Rerank API 独立探测报错（原样记录）**：
  - 请求：`POST https://api.siliconflow.cn/v1/rerank`（`model=BAAI/bge-reranker-v2-m3`，Key 长度 54、无空格/引号）
  - HTTP 状态码：**`401 Unauthorized`**
  - 响应体摘要：`{"code":30014,"data":null,"message":"Token is invalid."}`
- **防呆韧性实测结果（符合 `03` 规格）**：
  - 热同步因 Embedding 401 失败后，**未回滚已提交的 6 条人工复核与台账修改**；
  - `documents.status` 诚实停留在 `EXTRACTED`（未虚假标为 `INDEXED`），`document_chunks.chroma_id` 回填数 `0/40`，Chroma 向量数 `0`，BM25 块数 `0`；
  - `audit_logs.vector_synced` 保持 `0/6`（全部 `FALSE`），可待替换有效 SiliconFlow Token 后通过 `POST /api/v1/documents/{doc_id}/index` 一键补偿同步。

---

## 3. 步骤 3 & 步骤 4：4 题问答、引用核验、双层拒答与 SSE 实测

### 3.1 完整端到端管道表现（受限于 SiliconFlow 401，检索池为空）
- 因步骤 2 未写入 Chroma/BM25，4 题调用真实 `POST /api/v1/chat` 均在 `EMPTY_INDEXED_CORPUS` 阶段命中 `LAYER1_RERANK_GATE` 短路拒答：
  - `route_type = "REFUSED"`、`refusal_layer = "LAYER1_RERANK_GATE"`、**生成 LLM 调用次数严格为 `0`**、`query_traces` 4/4 完整落盘。
- 注：**Q3 的真实最高 `rerank_score`** 需待替换有效 SiliconFlow Token 建索引后重测获取。

### 3.2 只读补充探测：真实 Gemini 同步/SSE 生成 + `rag_answer_v1.txt` + `CitationVerifier`（使用真实 11 页解析切片 + 本地 BM25 Top-5）
为在当前 SiliconFlow 401 状态下仍尽可能暴露 Gemini 生成、流式 SSE 与引用核验器的真实问题，使用临时脚本对上述 40 个真实切片（`gemini-3.5-flash-lite`）执行了只读探测：

| 题号 | 实测回答摘要 | 拒答状态 | 引用核验结果 | 命中页码 / `bbox` | `fuzzy_score` | 耗时 / Token |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **Q1 审计机构与意见** | 永拓会计师事务所（特殊普通合伙）`[C1]`；带强调事项段的无保留意见 `[C1]` | 未拒答 | **2 通过 / 0 拦截** | P1 / 非空（`[0.086, 0.251, 0.896, 0.348]`） | `1.000` | `2,354 ms` / `1,503 tok` |
| **Q2 分部营收（同步）** | 食品业 `1,793,140,500.79 元 [C2]`；电商业 `699,379,566.36 元 [C2]` | 未拒答 | **2 通过 / 0 拦截**（数字硬核验通过） | P11（原 P127）/ 非空（`[0.086, 0.298, 0.896, 0.375]`） | `1.000` | `2,090 ms` / `1,893 tok` |
| **Q4 广东省营收陷阱** | `[UNANSWERABLE]` 仅披露 2024 年营业收入总额 `246,451.10 万元`，缺少按省份划分数据 | **Layer 2 拒答 (`LAYER2_LLM_ABSTAIN`)** | 引用清空（`0`） | — | — | `4,835 ms` / `1,224 tok` |
| **Q2 SSE 流式探测** | 同 Q2 完整流式输出（4 个真实 `delta` 分片） | 未拒答 | **2 通过 / 0 拦截** | P11 / 非空 | `1.000` | **`ttft_ms=1,756` / `latency_ms=2,068`** |

- 端到端 `/api/v1/chat/stream` 事件序列验证：在 155 项 `pytest` 中已验证完整序列 `stage(retrieving) -> stage(reranking) -> stage(generating) -> delta* -> stage(verifying) -> citations -> trace -> done`；真 API 环境下已确认 Gemini `:streamGenerateContent?alt=sse` 可正常解析多块 `delta` 与流尾 `usageMetadata`。

---

## 4. 暴露出的真实 API / 阈值 / 规则问题清单（按严重度排序）

| 优先级 | 类别 | 问题现象与根因 | 建议最小修复方向（待确认后动手） |
| :---: | :---: | :--- | :--- |
| **P0** | 线上配置 / Gemini 模型下线 | `.env` 与 `config.py` 默认的 `gemini-2.5-flash` 已被 Google 下线，返回 **HTTP 404**（提示改用 `gemini-3.5-flash-lite`）。 | 更新 `.env` 与 `config.py` 默认 `GEMINI_MODEL` 为 `gemini-3.5-flash-lite`（或 `gemini-3.5-flash`）。 |
| **P0** | 线上配置 / SiliconFlow 鉴权 | `.env` 中的 `EMBEDDING_API_KEY` 与 `RERANK_API_KEY` 调用 `api.siliconflow.cn` 均返回 **HTTP 401**（`code=30014, "Token is invalid."`），导致无法完成真实 Embedding 建索引与 Rerank 打分（Q3 真实最高 `rerank_score` 待复测）。 | 请在 SiliconFlow 控制台重新生成/核对有效 API Key 并更新 `.env`，随后一键重跑冒烟脚本。 |
| **P1** | 清洗规则边界 | `normalize_fiscal_period` 未支持资产负债表常见的“期末时点日期”（如 `"2024年12月31日"`），导致真实年报资产负债表指标全部触发 `TIER1_RULE` 失败并回退 `UNKNOWN-PERIOD`。 | 在 `app/services/cleaning/registry.py` 的 `normalize_fiscal_period` 中补充期末日期映射（如 `YYYY年12月31日 -> YYYY-FY`、`YYYY年6月30日 -> YYYY-H1`、`YYYY年3月31日 -> YYYY-Q1`、`YYYY年9月30日 -> YYYY-Q3`）。 |
| **P1** | Prompt 与门控协作摩擦 | `extract_report_v1.txt` 引导模型合成复合标签（如 `南方黑芝麻集团股份有限公司（合并）`、`食品业-营业收入`、`食品业分部`），而 `gatekeeper.py` 的 `raw_value` 锚定要求其逐字连续出现在来源块中，造成 4 条正确抽取被误判为 `TIER2_GROUNDING`。 | 二选一或组合微调：① 调整 `extract_report_v1.txt` 让 `entity_name`/`metric_name` 保持原文词面（口径改用独立可选字段）；② 对非数值型标签字段（`entity_name`/`metric_name`）在 `gatekeeper.py` 采用按标点拆词锚定而非整串连续子串锚定，同时保持数值字段 100% 严苛逐字锚定。 |
| **P2** | 引用列表去重与格式 | ① Q1 中模型把 `[C1]` 写成反引号 `` `[C1]` ``（当前正则虽成功提取，但 Prompt 可明确禁止给 `[C#]` 加代码反引号）；② 同一证据块 `C1` / `C2` 在两条 bullet 均被引用时，`citations` 数组输出了 2 条重复的 `C1` / `C2` 项（前端渲染高亮卡片时可能重复展示）。 | 在 `CitationVerifier` 中按 `cite_key` 聚合去重（若同 `cite_key` 有一处失败则保留失败拦截项，全通过则合并为 1 条高亮引用并保留全部核验句的最低 `fuzzy_score`）。 |
