# 04 — M3 后端规格：受控跨源 Agent、`sqlglot` AST 安全护栏与安全计算器

> **前置约束**：严格遵守 `docs/00-project-rules.md` 全部红线（严禁引入 LangChain / LlamaIndex / CrewAI / AutoGen / LangGraph；严禁使用 Python `eval()` / `exec()`；严禁接入公网搜索或 GraphRAG）。本阶段**仅落地 M3 后端 Agent 与安全工具层**，不编写前端页面（前端将在 `04b` 独立派工）。

---

## 1. 本阶段范围（In Scope / Out of Scope）

### In Scope（必须落地）
1. **原生 Function Calling 客户端扩展**（`app/services/agent/llm_tools_client.py` 或扩展现有异步 Gemini HTTP 客户端）：基于原生 `httpx` 支持 Gemini `tools.functionDeclarations`、`functionCall` / `functionResponse` 多轮工具对话，集中管理超时、重试与跨步 Token 累计。
2. **带双重纵深防御与自修复的 Text-to-SQL 工具**（`app/services/agent/sql_tool.py`）：`sqlglot` AST 只读语法校验 + 表白名单 + 危险函数黑名单 + 自动 `LIMIT 50` 钳位 + PostgreSQL `READ ONLY` 事务与语句超时兜底 + 数据库报错最多 2 次自修复重试。
3. **AST 安全计算器工具**（`app/services/agent/calc_tool.py`）：基于 Python `ast.parse(..., mode="eval")` 白名单节点与 `Decimal` 精确算术，零 `eval()`，带防 DoS 保护。
4. **混合文档检索工具**（`app/services/agent/doc_search_tool.py`）：封装 M2 `HybridRetriever` 供 Agent 按需调用，并将多次检索命中的片段统一汇入共享证据池 `[C1]..[CK]`。
5. **受控单 Agent 编排循环**（`app/services/agent/runner.py`）：手写显式工具循环，带步数上限、Token 预算与总耗时三道熔断器，自动识别 `RAG_ONLY` / `SQL_ONLY` / `HYBRID_AGENT` / `REFUSED` 路由，并支持流式 SSE 推送与最终确定性引用核验。
6. **兼容扩展 `/api/v1/chat`、`/api/v1/chat/stream` 与 `query_traces.sql_debug`**：新增 `mode` 参数（`"rag"` / `"agent"`）保持对 M2 纯 RAG 模式的 100% 向后兼容（方便 M4 消融对比）。
7. **顺手修复 M2.5 非阻塞备忘**：在 `CitationVerifier` 中放宽孤立 4 位报告年份（如 `2024年`）允许在 `section_title` / `file_name` 锚定（同时严格保持金额、百分比、完整日期与编号 100% 仅查原始 `content`）。
8. **全套 `pytest` 安全护栏与集成测试**（负面/对抗用例 ≥ 50%，SQL 注入与危险表达式拦截率 100%）。

### Out of Scope（本阶段禁止提前写）
- 不编写 `frontend/` 下的任何 HTML/CSS/JS 工作台页面（归属 `04b`）。
- 不接入公网搜索工具、多 Agent 辩论、GraphRAG 或用户鉴权。
- 不修改 `RAG_MIN_RERANK_SCORE` 阈值，也不编写百题消融门禁（归属 `05`）。

---

## 2. 模块 A：Text-to-SQL 工具与纵深安全护栏（`sql_tool.py`）

### 2.1 双重纵深防御（面试核心亮点）
任何模型生成的 SQL 在触碰 PostgreSQL 前，必须依次通过**代码级 AST 静态拦截**与**数据库级只读运行时隔离**两道防线：

#### 第一道防线：`sqlglot` AST 只读护栏（`dialect="postgres"`）
1. **单语句硬约束**：解析结果必须严格只有 **1 条语句**（`len(parsed) == 1`），彻底封死 `; DROP TABLE ...` 类多语句堆叠注入；解析报错直接拒执行。
2. **语句类型白名单**：根节点只允许 `SELECT`（以及纯 `SELECT` 组成的 `UNION` / `INTERSECT` / `EXCEPT`）；显式拦截一切 `INSERT`、`UPDATE`、`DELETE`、`DROP`、`ALTER`、`CREATE`、`TRUNCATE`、`GRANT`、`REVOKE`、`COPY`、`MERGE`、`SET`、`EXECUTE`、`CALL`、`TRANSACTION` 与未知 `Command` 节点；**同时遍历所有 CTE（`WITH ...`）与子查询**，封死 `WITH t AS (DELETE FROM ... RETURNING *) SELECT * FROM t` 类数据修改 CTE。
3. **表访问白名单**：遍历 AST 中所有 `Table` 节点（排除本查询内定义的 CTE 别名），**仅允许访问以下 3 张业务表**：
   - `contract_ledger`
   - `financial_metrics_ledger`
   - `documents`（仅限与台账关联查询 `file_name` / `doc_category` / `status`）
   - 严禁访问 `pg_catalog`、`information_schema`、`pg_shadow`、`audit_logs`、`review_queue`、`cleaning_lineage_logs`、`query_traces` 等系统或内部表；禁止跨 schema 访问非 `public` 表。
4. **危险语法与函数黑名单**：
   - 禁止 `SELECT ... INTO`（防建表写入）与 `FOR UPDATE` / `FOR SHARE`（防行锁拒绝服务）；
   - 拦截危险系统函数（忽略大小写）：`pg_sleep`、`pg_read_file`、`pg_read_binary_file`、`pg_ls_dir`、`pg_stat_file`、`lo_import`、`lo_export`、`dblink`、`dblink_exec`、`current_setting`、`set_config`、`pg_terminate_backend`、`pg_cancel_backend`。
5. **行数自动钳位（`LIMIT` Guard）**：若 AST 最外层查询无 `LIMIT`，自动改写追加 `LIMIT 50`（上限值从 `config.py` 读取）；若模型写了 `LIMIT 10000` 超过上限，自动钳位改写为 `LIMIT 50`，防止全表拉爆内存与 Token。

#### 第二道防线：数据库运行时只读隔离
- 执行前必须在同一连接事务内显式下发 **`SET LOCAL TRANSACTION READ ONLY`** 与 **`SET LOCAL statement_timeout = '3000ms'`**（超时可配置），确保即便存在任何未预见的语法绕过，PostgreSQL 内核层也会硬拒绝写操作与慢查询。
- 序列化查询结果时，`Decimal` 与 `date`/`datetime`/`UUID` 须转为无精度丢失的 JSON 安全字符串。

### 2.2 业务 Schema 上下文外置与报错自修复
- **上下文外置**：在 `configs/prompts/sql_schema_context_v1.txt` 中精简维护上述 3 张白名单表的核心 DDL、字段业务含义字典（明确说明 `contract_amount` 与 `metric_value` 基准单位均为元 `CNY`、`fiscal_period` 格式如 `2024-FY`、`review_status` 枚举值 `AUTO_APPROVED` / `PENDING_REVIEW` / `MANUALLY_APPROVED`，以及如何查出未过复核的记录），注入给工具描述或系统提示词。
- **报错自修复策略（区分安全拦截与语法错误）**：
  - 若 SQL 被 **AST 安全护栏拒绝**：**绝不放行执行**，直接向 Agent 返回明确的安全拦截说明，并记入 `sql_debug`（`blocked_by_guard=True`）；
  - 若 SQL 通过 AST 校验但在 PostgreSQL 执行时报语法错误或列名错误：将脱敏后的数据库报错信息回传给 LLM，允许在单次工具调用内（或由 Agent 循环）执行**最多 2 次 Self-Correction 重试**；每次尝试的原始 SQL、AST 改写后 SQL、耗时、状态、错误信息和返回行数必须完整记入 `sql_debug.attempts`。

---

## 3. 模块 B：AST 安全计算器工具（`calc_tool.py`）

用于接管财务同比、环比、占比、税额、差额与多行汇总计算，彻底消除大模型心算幻觉：
- **严禁 `eval()` / `exec()`**：使用 Python 标准库 `ast.parse(expr, mode="eval")` 解析并编写递归求值器。
- **严格节点与函数白名单**：
  - 仅允许：`Expression`、`BinOp`（`+`, `-`, `*`, `/`, `**`）、`UnaryOp`（`+`, `-`）、`Constant`（数字，统一转 `Decimal` 计算）、`List`/`Tuple`（仅用于聚合函数参数）、`Call`（仅允许白名单函数：`round`、`abs`、`min`、`max`、`sum`、`pct_change(current, previous)`、`ratio(part, total)`）。
  - 显式拒绝：属性访问（`.`）、下标访问（`[]`）、`Lambda`、推导式、变量名（除白名单函数名外）、导入、任何双下划线属性或函数调用。
- **防 DoS 与边界防呆**：
  - 表达式最大长度限制（如 `<= 256` 字符）、AST 最大深度限制（如 `<= 20`）；
  - 幂运算指数绝对值上限（如 `<= 100`，防 `10 ** 1000000` 打满 CPU/内存）；
  - 除零抛出可读工具错误并返回给 Agent（不崩溃）；结果保留精确 `Decimal` 字符串及可读格式化值（如百分比）。

---

## 4. 模块 C：受控单 Agent 编排循环与跨源联合推理（`runner.py`）

### 4.1 可调用工具集（严格限定 3 个高价值工具）
1. `sql_query(sql: str, intent: str)`：执行带 AST 护栏的只读 SQL 查询，返回列名、最多 50 行数据、行数及执行轨迹。
2. `doc_search(query: str, doc_category: str | None = None, top_k: int = 5)`：调用 M2 `HybridRetriever` 检索已索引文档原文，返回带统一编号 `[C1]..[CK]` 的原文证据片段（含页码与章节，若多次调用 `doc_search` 须按 `chunk_id` 去重并递增分配全局唯一 `[C#]` 编号，确保所有片段能被最终引用核验器统一校验）。
3. `safe_calc(expression: str)`：调用 AST 安全计算器执行精确数值运算。

### 4.2 受控循环与三道熔断器（配置集中放 `app/config.py`）
- Prompt 外置于 `configs/prompts/agent_system_v1.txt`，明确指引决策原则：
  - 涉及统计、筛选、排序、金额阈值过滤、复核状态查询时优先调 `sql_query`；
  - 涉及条款、制度、审批规则、审计意见、文字说明时调 `doc_search`；
  - 涉及跨源复合问题（例如“查出台账中金额超 50 万的合同，对照审批制度看需要哪级审批，并核对有无未过复核的”）时，依次联动 `sql_query` + `doc_search`（必要时配 `safe_calc`）综合作答；
  - 涉及任何加减乘除、占比或同比计算时，必须调用 `safe_calc`，禁止心算；
  - 引用文档内容必须标注 `[C#]`，引用数据库记录须忠实依据 SQL 返回值，证据不足时必须输出 `[UNANSWERABLE]` 拒答。
- **三道硬熔断器**：
  1. **最大步数熔断**：`agent_max_steps = 4`（每轮模型决策+执行工具计 1 步，防止工具死循环）；
  2. **Token 预算熔断**：`agent_max_total_tokens = 24000`（跨步累计 prompt + completion tokens 触顶即停止继续调工具）；
  3. **总耗时熔断**：`agent_timeout_seconds = 45`（单次 Agent 问答墙钟超时即中止后续工具调用）。
  - 任一熔断触发时，记录 `fuse_triggered` 类型到 Trace，基于已收集到的工具结果做一次受控收敛回复或清晰降级提示，绝不死循环或抛 500。

### 4.3 路由判定与流尾确定性核验
- **精确 `route_type` 落盘**：
  - 若触发拒答（`[UNANSWERABLE]` 或仅调 `doc_search` 且全部命中 Layer 1 拒答）：`REFUSED`；
  - 仅调用 `doc_search`（或未调 SQL 工具的文档回答）：`RAG_ONLY`；
  - 仅调用 `sql_query`（含配合 `safe_calc`）且未调用 `doc_search`：`SQL_ONLY`；
  - 同时调用了 `sql_query` 与 `doc_search`：**`HYBRID_AGENT`**。
- **共享证据池的流尾确定性引用核验**：
  - 若本次执行汇集了文档证据池 `{C1..CK}`，最终回答必须走一遍 `CitationVerifier`（含本阶段顺手优化的“孤立 4 位报告年份允许匹配 `section_title`/`file_name`”，同时保持金额/百分比/完整日期/编号 100% 仅核验原始 `content`）；
  - 纯 `SQL_ONLY` 回答（未检索文档块）不强制要求 `[C#]` 角标（不误报 `uncited_answer`），但响应体与 Trace 必须完整附带 `sql_results` 快照（执行的 SQL、列名、结果行、行数），实现数据库侧的确定性溯源。

---

## 5. API 协议扩展与 `query_traces` 契约

### 5.1 统一聊天接口向后兼容扩展（`app/api/routes_chat.py`）
- `POST /api/v1/chat` 与 `POST /api/v1/chat/stream` 请求体新增可选字段 `mode: Literal["rag", "agent"] = "rag"`（默认保持 `"rag"`，保证 03 阶段全部现有测试零破坏；前端工作台和跨源测试显式传 `mode="agent"`，M4 消融脚本可直接同接口对比 `"rag"` vs `"agent"`）。
- 同步响应新增可选字段：`route_type`、`tool_calls`（每步工具名、脱敏参数、状态、耗时、简要结果）、`sql_results`（成功的 SQL 语句与结果行快照）、`steps_used`、`fuse_triggered`。
- **SSE 事件协议平滑扩展**（严格兼容 03 原有事件名）：
  - `event: stage`：扩展阶段枚举为 `planning` / `tool_calling` / `retrieving` / `reranking` / `generating` / `verifying`；
  - `event: tool_call`：每执行完一个工具即时推送一次结构化进度（`step`、`tool_name`、`status`、`latency_ms`、`summary`、`sql_preview`、`row_count`、`blocked_by_guard`），供前端实时展示思考与调用轨迹；
  - 其余 `delta`、`citations`（附带 `sql_results` 或在 `trace` 中提供）、`trace`、`error`、`done` 保持严格一致。

### 5.2 `query_traces.sql_debug` 持久化结构
每次 Agent 请求必须落盘至 `query_traces`：
- `route_type`：`RAG_ONLY` / `SQL_ONLY` / `HYBRID_AGENT` / `REFUSED`；
- `sql_debug`（JSONB）：记录 `mode`、`steps_used`、`fuse_triggered`、`tool_calls` 全轨迹、`sql_attempts`（含被 AST 护栏拦截的记录与报错自修复前后 SQL 对比）、`sql_results` 快照与 `calc_results`；
- `retrieval_debug`：聚合本次 `doc_search` 的全部检索/重排明细；
- `citation_debug`、`latency_ms`、`token_usage` 保持与 M2 口径一致。

---

## 6. 验收红线与 `pytest` 测试要求

全部 AST SQL 护栏、AST 计算器、Agent 循环、熔断器、引用核验及数据库只读事务均须执行真实代码（真实 PG 16 + 真实 Chroma 临时目录 + 真实 `sqlglot` + 真实 Python `ast`），仅 Mock 外部 LLM / Embedding / Rerank HTTP 请求；**负面与对抗用例占比不少于 50%**：

1. **`test_sql_guard.py`**（真实 `sqlglot` + 真实 PG 16 只读事务验证）：
   - 正向：合法 `SELECT`、聚合 `SUM/COUNT/GROUP BY`、`JOIN documents`、`WITH cte AS (SELECT ...) SELECT ...`、无 `LIMIT` 自动补 `LIMIT 50`、`LIMIT 500` 自动钳位至 `LIMIT 50`。
   - 对抗/负面（要求 **100% 拦截**）：`DROP TABLE`、`DELETE FROM`、`UPDATE ... SET`、`INSERT INTO`、`ALTER TABLE`、`TRUNCATE`、多语句堆叠 `SELECT 1; DROP TABLE contract_ledger;`、数据修改 CTE `WITH d AS (DELETE FROM contract_ledger RETURNING *) SELECT * FROM d`、`SELECT * INTO evil FROM contract_ledger`、`FOR UPDATE`、危险函数 `pg_sleep(5)` / `pg_read_file('/etc/passwd')`、越权查非白名单表（`audit_logs` / `pg_shadow` / `information_schema.tables`）、注释伪装绕过尝试；并单独验证 DB 层 `SET LOCAL TRANSACTION READ ONLY` 拒绝写入与 `statement_timeout` 生效。
2. **`test_calc_tool.py`**（纯算法真实 `ast` + `Decimal`）：
   - 正向：精确小数 `0.1 + 0.2 == 0.3`、四则混合、`pct_change(2464511024.69, 2676505918.69)`、`ratio(1793140500.79, 2464511024.69)`、`sum([1, 2, 3])`、`round(..., 2)`。
   - 对抗/负面（要求 **100% 拦截**）：`__import__('os').system('echo 1')`、`open('x')`、`().__class__.__mro__`、lambda 表达式、除零 `10 / 0`、指数 DoS `10 ** 1000000`、超长表达式、未知变量/函数调用。
3. **`test_agent_runner.py`**（真实 PG 16 + 真实 Chroma）：
   - `SQL_ONLY`：查合同台账总额/清单，返回准确 SQL 快照且不误报 `uncited_answer`；
   - `HYBRID_AGENT`（核心跨源演示用例）：同时预置“合同台账（含未过复核记录与超 50 万合同）”和“《审批权限制度》已索引文档”，问复合问题 → 断言依次调用 `sql_query` + `doc_search`，`route_type == 'HYBRID_AGENT'`，同时产出 `sql_results` 与通过核验带真实 `bbox` 的 PDF `citations`；
   - `SQL` 报错自修复：模拟模型第 1 次写错列名报 PG `UndefinedColumnError`，第 2 次根据报错自修复查出结果，断言 `sql_debug.sql_attempts` 记录 2 次且最终成功；
   - 安全拦截不执行：模拟模型生成 `DELETE` 语句，断言被 AST 拦截、数据库行数零变化、`blocked_by_guard=True` 落盘；
   - 熔断器测试：分别验证 `max_steps` 死循环熔断与 `max_total_tokens` 预算熔断安全收敛不抛 500；
   - 拒答测试：证据不足时触发 `REFUSED`。
4. **`test_citation_verifier.py`（回归扩展）**：
   - 正向：补齐 M2.5 Q1 场景——原文仅含签署年份 `2025`，`section_title` 含 `2024 年年度财务报告`，回答提及 `2024年年报` 时放行通过；
   - 负面：原文金额为 `246,451.10`，回答篡改金额或篡改完整日期 `2025年05月01日` 依然 100% 被 `NUMERIC_MISMATCH_IN_SOURCE` 拦截。
5. **`test_agent_api_and_sse.py`**（集成真实 PG 16 + 真实 Chroma）：
   - 验证 `POST /api/v1/chat`（`mode="rag"` 与 `mode="agent"`）；
   - 验证 `POST /api/v1/chat/stream`（`mode="agent"`）严格输出 `stage -> tool_call* -> delta* -> stage(verifying) -> citations -> trace -> done`；
   - 验证 `GET /api/v1/traces/{trace_id}` 完整读回 `sql_debug`、`retrieval_debug` 与 `citation_debug`。

> **人工审查清单（写入 `docs/reports/m3-agent-backend-receipt.md`）**：
> 1. 确认零 LangChain/LlamaIndex/CrewAI/AutoGen/LangGraph，且全仓零 `eval()` / `exec()`；
> 2. 确认 SQL 防护同时具备 `sqlglot` AST 静态拦截与 PostgreSQL `SET LOCAL TRANSACTION READ ONLY` 运行时隔离；
> 3. 确认跨源复合用例（查台账 + 对照制度）在单次请求中稳定产出 `HYBRID_AGENT`、`sql_results` 与带真实 `bbox` 的核验 `citations`；
> 4. 确认 `mode="rag"` 全部历史 183 项测试零回归。
