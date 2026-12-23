# 01 — M1 阶段规格：环境初始化、数据契约与多格式解析管线

> **前置约束**：开始前须先遵守 `00-project-rules.md` 中的全部红线。本文档只约束 **M1 前半段**（数据库底座 + 上传状态机 + 多格式解析 + 结构感知切分 + 扫描件样本脚本）；**LLM 字段抽取、YAML 清洗引擎与三层复核门控留待 `02` 文档实现**。

---

## 1. 本阶段范围（In Scope / Out of Scope）

### In Scope（必须落地）
1. 完成本地虚拟环境、PostgreSQL 16 连接与全量 8 张核心表的初始迁移脚本（`app/db/migrations/001_init.sql`）及对应 SQLAlchemy ORM 模型。
2. 实现文档上传 API、文件合法性与 SHA-256 幂等校验、异步入库状态机骨架与基础查询接口。
3. 实现 PDF（含按页扫描判定、复杂表格转 Markdown、防重复提取、归一化 `bbox`）、Word（`.docx`）、Excel（`.xlsx`）分级解析器及 OCR Provider 抽象接口。
4. 实现结构感知切分器（标题层级继承、完整表格保护、超大表带表头拆行、前缀分离存储）。
5. 实现退化扫描件 PDF 与 Ground Truth 生成脚本（`scripts/make_scanned_pdf.py`）。
6. 配套覆盖负面与边界场景的 `pytest` 测试套件。

### Out of Scope（本阶段禁止提前写）
- 不实现 LLM 字段抽取、声明式 YAML 规则执行引擎、三层置信度门控（归属 `02`）。
- 不接入 ChromaDB 写入、BM25 索引、Rerank 或问答 SSE 接口（归属 `03`）。
- 不编写 Agent / Text-to-SQL 工具或前端工作台页面（归属 `04`）。

---

## 2. 环境与依赖落地约束

- **Python 运行时**：优先使用 **Python 3.11 或 3.12** 创建独立 `.venv`（若继续使用系统 Python 3.13，须在开写业务代码前先一次性验证全部 M1 依赖可正常安装与导入，避免中途返工）。
- **数据库迁移策略**：不使用复杂隐式自动建表（如应用启动时裸调 `create_all` 代替迁移）；统一在 `app/db/migrations/001_init.sql` 维护编号 SQL 迁移脚本，并提供一个可重复执行的轻量初始化/检查入口（确保幂等），同时保证 ORM 模型与 SQL DDL 严格一致。
- **外部模型调用策略（回应初始化备注）**：现阶段不预装特定厂商重型 SDK；后续 Gemini 多模态 OCR/抽取、Embedding、Rerank 统一基于异步 HTTP 客户端（如 `httpx`）调用标准 API，便于集中控制超时、重试、延迟统计与 Token 记账。本阶段依赖先补齐 `sqlalchemy`、`asyncpg`、`pymupdf`、`pdfplumber`、`python-docx`、`openpyxl`、`pillow`、`numpy`、`httpx`（`RapidOCR` 作为可选扩展，不强绑进核心依赖）。

---

## 3. PostgreSQL 16 核心表契约（一次建齐 8 张表）

### 3.1 全局表设计不变量
- 主键统一使用 UUID（启用 `pgcrypto` 扩展或应用层 UUIDv4，流水日志表可用 `BIGSERIAL`）。
- 时间字段统一使用 `TIMESTAMPTZ`，默认当前 UTC 时间。
- 金融数值与比率统一使用 `NUMERIC`，禁止用浮点类型。
- 所有 `bbox` JSONB 统一为数组格式：`[{"page": int, "x0": float, "y0": float, "x1": float, "y1": float}]`，**左上角原点**，数值归一化并钳位到 `[0.0, 1.0]`，严格满足 `x0 < x1` 且 `y0 < y1`。无固定页面版面的格式（Word/Excel）允许存空数组 `[]`，禁止伪造假坐标。

### 3.2 表结构规格清单

| 表名 | 核心用途 | 关键字段、类型与约束 | 必建索引 / 唯一键 | M1 写入状态 |
| :--- | :--- | :--- | :--- | :--- |
| **`documents`** | 文档主表、去重与异步状态机 | `id`(UUID PK)、`file_name`、`file_type`(`pdf`/`docx`/`xlsx`)、`file_hash`(CHAR 64)、`doc_category`(`contract`/`policy`/`financial_report`/`other`)、`file_size_bytes`(>0)、`page_count`、`is_scanned`(BOOL)、`status`(`PENDING`/`PARSING`/`PARSED`/`EXTRACTING`/`NEEDS_REVIEW`/`INDEXED`/`FAILED`)、`error_message`、`storage_path`、`version`、`created_at`、`updated_at` | `UNIQUE(file_hash)`；索引 `status`、`doc_category` | **活跃写入** |
| **`document_chunks`** | 切分块元数据与原页高亮坐标 | `id`(UUID PK)、`doc_id`(FK 级联删)、`chunk_index`、`section_title`、`chunk_type`(`text`/`table`/`ocr_block`/`structured_summary`)、`context_prefix`、`content`、`page_num`(>=1)、`bbox`(JSONB)、`ocr_confidence`(`NUMERIC(4,3)` 可空)、`chroma_id`(可空)、`created_at` | `UNIQUE(doc_id, chunk_index)`、`UNIQUE(chroma_id)`；索引 `doc_id`、`chunk_type` | **活跃写入** |
| **`contract_ledger`** | 合同业务结构化台账 | `id`(UUID PK)、`source_doc_id`(FK 级联删)、`contract_no`、`contract_name`、`party_a`、`party_b`、`contract_amount`(`NUMERIC(18,2)`)、`currency`、`tax_rate`(`NUMERIC(5,4)`)、`start_date`/`end_date`(DATE)、`payment_terms`、`review_status`(`AUTO_APPROVED`/`PENDING_REVIEW`/`MANUALLY_APPROVED`)、`field_evidence`(JSONB)、`created_at`、`updated_at` | `UNIQUE(source_doc_id)`；索引 `review_status`、`contract_amount`、`(start_date, end_date)` | 仅建表与 ORM |
| **`financial_metrics_ledger`** | 报表/经营指标结构化台账 | `id`(UUID PK)、`source_doc_id`(FK 级联删)、`entity_name`、`fiscal_period`、`metric_name`、`metric_value`(`NUMERIC(20,4)`)、`metric_unit`、`review_status`、`field_evidence`(JSONB)、`created_at` | `UNIQUE(source_doc_id, entity_name, fiscal_period, metric_name)`；复合索引 `(entity_name, fiscal_period, metric_name)` | 仅建表与 ORM |
| **`cleaning_lineage_logs`** | 字段清洗血缘（raw → cleaned → 规则） | `id`(BIGSERIAL PK)、`doc_id`(FK 级联删)、`target_table`、`record_id`(UUID)、`field_name`、`raw_key`、`raw_value`、`cleaned_value`、`applied_rules`(JSONB 数组)、`status`(`SUCCESS`/`WARNING`/`FAILED`)、`error_reason`、`created_at` | 索引 `(doc_id, record_id)` | 仅建表与 ORM |
| **`review_queue`** | 人工复核队列 | `id`(UUID PK)、`doc_id`(FK 级联删)、`target_table`、`record_id`(UUID)、`field_name`、`extracted_value`、`raw_value`、`evidence_quote`、`evidence_bbox`(JSONB)、`trigger_tier`(`TIER1_RULE`/`TIER2_GROUNDING`/`TIER3_OCR_OR_CONSISTENCY`)、`trigger_reason`、`fuzzy_score`/`ocr_score`(`NUMERIC(4,3)`)、`status`(`OPEN`/`RESOLVED`/`REJECTED`)、`resolved_value`、`reviewer_note`、`created_at`、`resolved_at` | 索引 `(status, created_at DESC)`、`doc_id` | 仅建表与 ORM |
| **`audit_logs`** | 只追加复核审计记录 | `id`(BIGSERIAL PK)、`review_id`(FK `review_queue`)、`doc_id`(FK 级联删)、`target_table`、`record_id`、`field_name`、`before_value`、`after_value`、`operator`、`vector_synced`(BOOL)、`created_at` | 索引 `(doc_id, created_at DESC)` | 仅建表与 ORM |
| **`query_traces`** | 问答与 Agent 调试追踪表 | `trace_id`(UUID PK)、`question`、`route_type`、`retrieval_debug`(JSONB)、`sql_debug`(JSONB)、`citation_debug`(JSONB)、`latency_ms`(INT)、`token_usage`(JSONB)、`created_at` | 索引 `created_at DESC` | 仅建表与 ORM |

---

## 4. 上传接口与异步状态机契约

### 4.1 M1 API 端点清单（前缀 `/api/v1`）
- `POST /documents/upload`：接收文件与 `doc_category`（multipart）。执行合法性校验与 SHA-256 去重；新文档落盘本地数据目录、插入 `PENDING` 记录并提交后台异步任务，返回 `202 Accepted`（含 `doc_id` 与初始状态）。
- `GET /documents`：支持按 `status`、`doc_category` 过滤与分页，返回文档列表与处理摘要（页数、是否扫描件、切分块数、错误信息）。
- `GET /documents/{doc_id}`：查询单文档详情与当前状态；不存在返回 `404`。
- `GET /documents/{doc_id}/chunks`：按 `chunk_index` 有序返回切分块列表（含 `bbox`、`section_title`、`chunk_type`、`context_prefix` 与原始 `content`），供 M1 核验解析结果和后续前端高亮调试。
- `POST /documents/{doc_id}/retry`：仅允许对状态为 `FAILED` 的文档重置状态并重新触发解析；非 `FAILED` 状态返回 `409 Conflict`。
- `GET /documents/{doc_id}/pages/{page_num}/image`（推荐辅助端点）：将 PDF 指定页渲染为轻量 PNG 并返回，便于 M1 阶段直接肉眼叠加 `bbox` 验证坐标对齐（需校验页码边界并防止路径穿越）。

### 4.2 安全与幂等硬约束
- **真实文件类型校验**：除后缀名白名单（`.pdf`/`.docx`/`.xlsx`）外，必须校验文件头特征字节（Magic Bytes，如 PDF 头 `%PDF-`、Office Open XML 头 `PK`），拦截改后缀伪造文件并返回 `400/415`。
- **大小与文件名防护**：受 `config.py` 中的最大文件大小限制（默认 10 MB），超限返回 `413`；落盘文件名必须改写为 `doc_id` 生成的规范名，严禁直接拼接用户上传的原始文件名防止目录穿越。
- **SHA-256 幂等**：若相同 `file_hash` 已存在且状态非 `FAILED`，直接返回 `200 OK` 与已有 `doc_id`，不重复落盘、不重复建记录。
- **并发与事务边界**：后台解析入口受 `asyncio.Semaphore` 约束（默认并发 1–2）；切分块写入 `document_chunks` 并把 `documents.status` 推进到 `PARSED` 必须在**同一个数据库事务**内原子提交。若中途失败，回滚切片写入并单独更新 `status='FAILED'` 与精简可读的 `error_message`（禁止写入敏感密钥或完整内部堆栈到 API 响应）。
- **M1 状态机流转**：`PENDING -> PARSING -> PARSED`（异常路径进 `FAILED`）；预留钩子接口供 `02` 阶段承接 `PARSED -> EXTRACTING -> NEEDS_REVIEW / INDEXED`。

---

## 5. 多格式分级解析与切分约束

### 5.1 PDF 分级解析（`pdf_parser.py`）
1. **逐页判定扫描页，禁止整份一刀切**：企业合同常见“正文电子版 + 末页签章扫描件”。须**逐页**统计去空白后的有效字符数，并结合内嵌图像覆盖面积占比；当单页有效字符低于阈值（可在 `config.py` 配置，建议默认 30）且存在大面积图像时，仅将该页路由到 OCR 分支，并在文档级标记 `is_scanned=true`。
2. **防“表格文字重复提取”暗坑**：先提取当前页所有表格及其外接框 `table_bboxes`（`pdfplumber`），再用 `PyMuPDF` 提取正文文本块时，**必须剔除中心点落入任意 `table_bbox` 内的文本块**，最后按垂直坐标 `y0` 将正文块与表格块合并回正确阅读顺序。
3. **表格转标准 Markdown**：合并单元格空位需做语义补齐或显式一致占位，确保表头与数据行列数对齐；保留整表外接归一化 `bbox`。
4. **旋转页与坐标系校验**：统一使用展示方向（考虑页面旋转属性）的页面宽高进行归一化，并将越界浮点误差钳位至 `[0.0, 1.0]`，过滤零面积/反向异常框。若遇加密 PDF、空 PDF、损坏 PDF，抛出明确领域异常交由状态机落 `FAILED`。
5. **已知边界声明**：首版按单栏文档优先保证阅读顺序，若双栏排版错序应在文档中标注为已知限制，不盲目写脆弱启发式算法。

### 5.2 OCR 路由抽象（`ocr_router.py`）
- 定义清晰的 `OCRProvider` 协议接口（输入单页图像字节与页码，输出结构化文本/Markdown 块、可选文本框坐标及置信度）。
- M1 先落地接口契约与确定性的 Stub/测试替身（以及可选的轻量 `RapidOCR` 适配器开关，默认不强制本地加载重模型），真实的 Gemini 多模态 OCR 适配器在配置 API Key 时按开关启用并设超时与重试上限。
- 若多模态 OCR 引擎未返回细粒度框坐标，允许退化为该页整页归一化框 `[{"page": p, "x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0}]`，`ocr_confidence` 置空，严禁虚构随机置信度分数。

### 5.3 Word 与 Excel 解析（`office_parser.py`）
- **Word (`.docx`)**：**必须按 XML 真实子节点顺序交替遍历段落与表格**（禁止分别遍历 `paragraphs` 和 `tables`，否则表格与前后文彻底脱节）。表格转 Markdown；保留标题样式级别（Heading 1/2/3）供切分器继承；`page_num` 置 1，`bbox` 置 `[]`。
- **Excel (`.xlsx`)**：以 `data_only=True` 只读模式打开，按工作表提取非空数据区，裁掉全空行/列，处理合并单元格取值填充，转为 Markdown 表格；记录工作表名作为章节提示；对超大 Sheet 设单表最大行数保护防内存爆炸；`bbox` 置 `[]`。

### 5.4 结构感知切分器（`chunker.py`）
- **标题层级状态机**：识别中文章节号（`第X章/节`、`一、`、`1.1`）以及 Word Heading / PDF 大字号加粗短行，维护当前标题路径，让后续段落与表格自动继承 `section_title`。
- **完整表格保护与超长表拆行**：普通表格保持完整单个 `table` chunk，严禁按字数腰斩。当单表超过上限（可在 `config.py` 配置，建议默认约 1200 字）时，仅允许**按行拆分**，且每个拆分出的子表格块顶部**必须重复拼接原表头与分隔线**。
- **元数据前缀分离存储**：生成检索专用前缀 `[文件: <file_name> | 章节: <section_title> | 页码: P<page>]` 存入 `context_prefix`，**禁止混写进原始 `content`**，以免干扰后续 `rapidfuzz` 原文锚定与前端引用高亮。
- **正文合并、分句与 Overlap**：同章节短段落合并至目标区间（建议 400–650 字）；超长段落仅在句子边界（`。！？；\n`）切分，并在相邻正文块之间保留可控的句子级 Overlap（禁止硬截断中文词语或数字金额）。
- **坐标聚合**：多个源段落合并成一个 chunk 时，按页聚合保留其来源 `bbox`（按页合并为外接框或保留去重后的框列表），确保高亮不漏段。

---

## 6. 扫描件退化样本与真值生成脚本（`scripts/make_scanned_pdf.py`）

用于合法生成带有 100% 对照文本真值的扫描件测试样本：
- **输入参数**：源电子 PDF 路径、起止页码、输出 PDF 路径、输出 Ground Truth JSON 路径、退化档位（`light`/`medium`）、随机种子 `seed`。
- **执行流程**：先从源 PDF 提取每页干净原始文本存入 Ground Truth JSON（并预留 `expected_fields` 字段供后续人工补标），再将指定页渲染为 180–200 DPI 位图，在固定 `seed` 下叠加灰度化、轻度旋转（±1.5° 以内）、轻微高斯噪点与对比度扰动（保持数字和表格线肉眼清晰可辨），最后将图像重新打包为**无文本层纯图像 PDF**。
- **一致性要求**：同一输入与同一 `seed` 多次运行须产出一致结果。

---

## 7. M1 验收红线与 `pytest` 测试要求

全部核心逻辑须执行真实算法（仅允许 Mock 外部 OCR HTTP 调用），**负面与边界用例占比不少于 50%**：

1. **`test_db_schema.py`**：验证 `001_init.sql` 在 PostgreSQL 16 下可成功建齐 8 张表；校验 `CHECK` 约束生效（如非法 `status`、`file_size_bytes <= 0`、`bbox`/外键级联删除、`UNIQUE(file_hash)` 被数据库正确拒绝）。
2. **`test_parsers.py`**：
   - 正向：含合并单元格表格的真实/程序生成测试 PDF 解析后，**表格数字不重复出现在正文中**且行列对齐；所有 `bbox` 严格满足 `[0, 1]` 且 `x0 < x1`、`y0 < y1`；混合文档（1 页电子文本 + 1 页无文本扫描页）准确只把扫描页路由到 OCR；`.docx` 段落与表格顺序保持真实交错；`.xlsx` 跳过全空行列且保留合并单元格语义。
   - 负面：0 字节文件、伪造后缀（如文本改名 `.pdf`）、损坏 PDF 字节流、加密 PDF，均返回可读领域错误且不抛未捕获异常。
3. **`test_chunker.py`**：
   - 正向：章节标题正确继承；`context_prefix` 与 `content` 严格分离；超过上限的长表格按行拆分成多个子块且**每块顶部都含完整表头与分隔线**；合并块后 `bbox` 不丢页。
   - 负面：空块输入不产生空 chunk、不含句号的连续超长文本安全兜底切分而不死循环、跨行合并表格不崩溃。
4. **`test_upload_api.py`**：
   - 相同文件连续上传两次仅落库 1 条 `documents` 记录（第二次返回 `200`）；超大小限制返回 `413`；非法后缀/伪造文件头返回 `400/415`；非 `FAILED` 状态调 `/retry` 返回 `409`；`FAILED` 状态支持重试；不存在的 `doc_id` 返回 `404`；包含 `../` 的恶意上传文件名不会逃逸出存储目录。
5. **`test_scanned_pdf_script.py`**：生成的扫描件用 `PyMuPDF` 提取文本字符数为 `0`；对应 Ground Truth JSON 存在且原文非空；相同 `seed` 两次运行结果一致。

> **人工审查清单（交回给我看前自己先卡这 4 项）**：
> 1. 确认测试里没有把解析器、切分器自身 Mock 掉；
> 2. 确认上传与写 `document_chunks` 在同一事务提交；
> 3. 拿 1 份真实复杂表格 PDF 跑完 `/upload` 和 `/chunks`，核对表格内容未重复、且 `/pages/{n}/image` 叠加 `bbox` 位置无偏移；
> 4. 检查 `pyproject.toml` 未混入 `00` 禁用清单里的框架。
