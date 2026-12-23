# M3 后端交付回执（受控跨源 Agent、`sqlglot` AST 只读护栏与安全计算器）

> **交付日期**：2026-12-23  
> **规格基线**：[00-project-rules.md](file:///C:/Users/l/doc-intel-workbench/docs/00-project-rules.md)、[04-m3-agent-and-sql-guard.md](file:///C:/Users/l/doc-intel-workbench/docs/04-m3-agent-and-sql-guard.md)  
> **范围红线**：严格仅落地 M3 后端 Agent 与安全工具层，未提前编写 `frontend/`（归属 `04b`）、未修改 `RAG_MIN_RERANK_SCORE` 或编写百题消融门禁（归属 `05`）。

---

## 1. 交付模块与文件清单

| 模块 | 文件路径 | 核心能力 |
| :--- | :--- | :--- |
| **规格文档** | [04-m3-agent-and-sql-guard.md](file:///C:/Users/l/doc-intel-workbench/docs/04-m3-agent-and-sql-guard.md) | 完整归档 `04` M3 后端规格 |
| **配置与模板** | [config.py](file:///C:/Users/l/doc-intel-workbench/app/config.py)、[.env.example](file:///C:/Users/l/doc-intel-workbench/.env.example) | 集中管理 `sql_guard_max_rows=50`、`sql_statement_timeout_ms=3000`、`sql_max_self_corrections=2`、`calc_max_*`、`agent_max_steps=4`、`agent_max_total_tokens=24000`、`agent_timeout_seconds=45` |
| **外置 Prompt** | [sql_schema_context_v1.txt](file:///C:/Users/l/doc-intel-workbench/configs/prompts/sql_schema_context_v1.txt)、[agent_system_v1.txt](file:///C:/Users/l/doc-intel-workbench/configs/prompts/agent_system_v1.txt) | 3 张白名单表业务 Schema 字典 + 跨源路由/强制 `safe_calc`/引用与 `[UNANSWERABLE]` 规则 |
| **只读 SQL 护栏** | [sql_tool.py](file:///C:/Users/l/doc-intel-workbench/app/services/agent/sql_tool.py) | `sqlglot`（`dialect="postgres"`）单语句 + 根节点白名单 + 全树禁写/禁数据修改 CTE + 3 表白名单 + 危险函数黑名单 + 自动 `LIMIT 50` 钳位 + PG16 `SET LOCAL TRANSACTION READ ONLY` & `statement_timeout` |
| **AST 安全计算器** | [calc_tool.py](file:///C:/Users/l/doc-intel-workbench/app/services/agent/calc_tool.py) | 基于 `ast.parse(..., mode="eval")` + `Decimal` 精确算术，零 `eval()`/`exec()`，支持 `round`/`abs`/`min`/`max`/`sum`/`pct_change`/`ratio`，含长度/深度/幂指数防 DoS |
| **文档检索工具** | [doc_search_tool.py](file:///C:/Users/l/doc-intel-workbench/app/services/agent/doc_search_tool.py) | 封装 M2 `HybridRetriever`，维护跨次调用去重并递增编号的 `SharedEvidencePool`（`[C1]..[CK]`） |
| **原生工具客户端** | [llm_tools_client.py](file:///C:/Users/l/doc-intel-workbench/app/services/agent/llm_tools_client.py) | 原生 `httpx.AsyncClient` 调用 Gemini `tools.functionDeclarations` / `functionCall` / `functionResponse`，保留 `raw_model_content`（兼容 Gemini 3.x `thoughtSignature`），带超时/重试与 Token 累计 |
| **受控 Agent 编排** | [runner.py](file:///C:/Users/l/doc-intel-workbench/app/services/agent/runner.py) | 手写透明工具循环 + `MAX_STEPS` / `MAX_TOKENS` / `TIMEOUT` 三道熔断器 + SQL 最多 2 次报错自修复 + `RAG_ONLY` / `SQL_ONLY` / `HYBRID_AGENT` / `REFUSED` 路由 + `sql_debug` 落盘 |
| **Chat/SSE 扩展** | [chat.py](file:///C:/Users/l/doc-intel-workbench/app/schemas/chat.py)、[routes_chat.py](file:///C:/Users/l/doc-intel-workbench/app/api/routes_chat.py)、[main.py](file:///C:/Users/l/doc-intel-workbench/app/main.py) | `mode: Literal["rag", "agent"] = "rag"` 100% 向后兼容；SSE 扩展 `stage(planning/tool_calling)` 与 `tool_call` 事件 |
| **M2.5 备忘修复** | [citation_verifier.py](file:///C:/Users/l/doc-intel-workbench/app/services/retrieval/citation_verifier.py) | 孤立 4 位报告年份（如 `2024年`）允许回退匹配 `section_title`/`file_name`，同时保持金额、百分比、完整日期与编号 100% 仅核验原始 `content` |

---

## 2. 质量门禁与测试统计

- **静态检查**：`.\.venv\Scripts\ruff.exe check app scripts eval tests` → **0 错误（All checks passed!）**
- **全量回归与新增测试**：`.\.venv\Scripts\pytest.exe -v` → **270 passed in 38.57s（0 失败，0 警告）**
  - 原有 `01`/`M1.5`/`02`/`03`/`M2.5` 全部 **183 项**测试 100% 通过零回归；
  - 新增 `04` 测试共 **87 项**（负面与对抗用例占比 **> 80%**，全部执行真实 `sqlglot 30.41.0` + 真实 Python `ast` + 真实 PostgreSQL 16 + 真实 Chroma 临时目录）：

| 测试文件 | 总用例数 | 正向 | 负面 / 对抗 | 核心验证内容 |
| :--- | :---: | :---: | :---: | :--- |
| [test_sql_guard.py](file:///C:/Users/l/doc-intel-workbench/tests/test_sql_guard.py) | 42 | 2 | 40 | 合法 `SELECT`/聚合/`JOIN`/CTE/`LIMIT` 钳位 + **39 项对抗 SQL 注入（100% 拦截）** + PG16 `READ ONLY` 事务与 `statement_timeout` 实测 |
| [test_calc_tool.py](file:///C:/Users/l/doc-intel-workbench/tests/test_calc_tool.py) | 32 | 2 | 30 | `0.1+0.2==0.3` 精确小数、`pct_change`/`ratio`/`sum`/`round` + **30 项代码注入/除零/幂指数 DoS/深度超限（100% 拦截）** |
| [test_agent_runner.py](file:///C:/Users/l/doc-intel-workbench/tests/test_agent_runner.py) | 8 | 4 | 4 | `SQL_ONLY`、`HYBRID_AGENT` 跨源联合推理、SQL 列名报错自修复、`GeminiToolCallingClient` 重试与 `thoughtSignature` 保留、`DELETE` 拦截零落库、`MAX_STEPS` / `MAX_TOKENS` 熔断、Layer 1 & Layer 2 拒答 |
| [test_agent_api_and_sse.py](file:///C:/Users/l/doc-intel-workbench/tests/test_agent_api_and_sse.py) | 4 | 2 | 2 | `mode="rag"` 与 `mode="agent"` 同接口双模验证、SSE 完整 `stage -> tool_call* -> delta* -> verifying -> citations -> trace -> done` 序列、`GET /api/v1/traces/{trace_id}` 读回 `sql_debug`、异常 SSE `error` 与非法 `mode` `422` |
| [test_citation_verifier.py](file:///C:/Users/l/doc-intel-workbench/tests/test_citation_verifier.py)（新增） | 1 | 1（含 3 个负面断言） | — | M2.5 Q1 报告年份 `2024` 元数据锚定放行 + 伪造年份 `2021` / 篡改日期 `2025年05月01日` / 篡改金额 100% 拦截 |

---

## 3. 人工审查清单（4 项逐条实证）

1. **零禁用编排框架、全仓零 `eval()` / `exec()`**：
   - 已对 `app/`、`scripts/`、`eval/` 全量扫描 `\b(eval|exec)\s*\(|langchain|llama_index|llamaindex|crewai|autogen|langgraph` 与 `pyproject.toml`：命中 `0` 处代码调用（仅 `calc_tool.py` 第 55 行中文注释包含“严禁调用 eval() / exec()”），`pyproject.toml` 无任何黑盒编排框架依赖。
2. **SQL 防护同时具备 `sqlglot` AST 静态拦截与 PostgreSQL `SET LOCAL TRANSACTION READ ONLY` 运行时隔离**：
   - 第一道防线 [sql_tool.py](file:///C:/Users/l/doc-intel-workbench/app/services/agent/sql_tool.py)（`validate_and_rewrite_readonly_sql`）经 `test_sql_guard.py` 39 项对抗注入用例验证 **100% 拦截**；
   - 第二道防线 `SafeSQLTool.execute` 在同一事务内显式执行 `SET LOCAL TRANSACTION READ ONLY` 与 `SET LOCAL statement_timeout`，并由 `test_pg16_second_defense_readonly_transaction_and_statement_timeout` 在真实 PG16 内核上实证拒绝 `DELETE` 与中止 `pg_sleep`。
3. **跨源复合用例稳定产出 `HYBRID_AGENT`、`sql_results` 与带真实 `bbox` 的核验 `citations`**：
   - `test_agent_hybrid_cross_source_produces_sql_results_and_verified_bbox_citations` 与 `test_chat_sync_supports_both_rag_and_agent_modes_and_persists_traces` 在真实 PG16 + 真实 Chroma 下实证单次请求依次调用 `sql_query` + `doc_search`，返回 `route_type="HYBRID_AGENT"`、`sql_results`（2 行合同含 `PENDING_REVIEW` 记录）及通过核验且带 P2 真实归一化 `bbox`（`x0=0.08, y0=0.22, x1=0.91, y1=0.36`）的制度引用 `[C1]`，完整落盘至 `query_traces.sql_debug`。
4. **`mode="rag"` 全部历史 183 项测试零回归**：
   - `ChatRequest.mode` 默认值保持 `"rag"`，原 183 项（M1 / M1.5 / 02 / 03 / M2.5）与新增 87 项合计 **270/270 全部通过**，0 警告。
