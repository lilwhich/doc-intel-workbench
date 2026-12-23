# M3 受控跨源 Agent 真实 API 冒烟报告（Gemini 3.5 + 阿里云百炼）

> **测试日期**：2026-12-23  
> **代码基线**：Commit `3e02201`（`feat(m3): implement controlled cross-source agent, sqlglot guard and ast calculator`）  
> **模型栈（脱敏）**：Gemini `gemini-3.5-flash-lite`（原生 Function Calling）+ 阿里云百炼 `text-embedding-v4` + `qwen3-rerank`  
> **测试库**：已入库复核并建索引的《黑芝麻年报-精华版11页.pdf》（`INDEXED`，41 切片、Chroma 41 向量、BM25 41 块、5 条 `MANUALLY_APPROVED` 财务台账）  
> **测试问句（`mode="agent"`）**：`"查台账里 2024 年食品业和电商业的营业收入，用计算器算一下食品业营收占比，再查原文说明这两大报告分部的划分依据"`  
> **安全核查**：零明文 API Key 输出，零代码改动。

---

## 1. 核心验证结论

| 验证项 | 实测结果 | 结论 |
| :--- | :--- | :---: |
| **Gemini 3.5 `thoughtSignature` 透传** | 两次实测合计 **8/8 轮**均返回 `has_thought_signature=True`，`GeminiToolCallingClient` 完整保留并回传 `raw_model_content`，**全程零 HTTP 400 报错** | ✅ 通过 |
| **三工具跨源联动（`sql_query` + `safe_calc` + `doc_search`）** | 仅用 **2 步（`steps_used=2`, `fuse_triggered=None`, `latency_ms=9,503 ms`）** 丝滑跑完 3 大工具（Step 1 `sql_query`，Step 2 并行 `safe_calc` ×2 + `doc_search`），路由准确判定为 **`HYBRID_AGENT`** | ✅ 通过 |
| **SQL AST 护栏与报错自修复** | 自动追加 `LIMIT 50` 并在 PG16 只读事务执行（`2–17 ms`）；Run A 中首步意外写错表前缀 `contract_ledger.contract_no` 触发 PG 报错后，第 2 步自动自修复成功返回 2 行 | ✅ 通过 |
| **AST 安全计算器精确计算** | 准确调用 `ratio(1793140500.79, 2464511000.00)` 输出精确 Decimal `0.7275847017075598364137956779`（**`72.76%`**），耗时 `0 ms`，零心算 | ✅ 通过 |
| **流尾确定性引用核验与真实 `bbox`** | Run B 产出 **`verified_count=3, dropped_count=0`**（`C1` P11 分部划分依据正文 `fuzzy=0.9474` 带 7 个精确 `bbox`、`C2` P11 分部营收表 `fuzzy=0.7843` 带 `bbox`、`C3` P1 热同步台账摘要 `fuzzy=0.7843`） | ✅ 通过 |
| **熔断器受控收敛** | Run A 因多出 SQL 自修复与二次查分母占满默认 4 步，准确触发 `MAX_STEPS` 并由无工具收敛调用（Turn 5）平滑收口返回 HTTP 200，零 500 崩溃 | ✅ 通过 |

---

## 2. 实测详录

### 2.1 完整三工具跨源成功轨迹（Run B，`trace_id=2f8a2aca-51ee-4391-8c57-50a70047b691`）
- **端到端指标**：`HTTP 200`、`route_type="HYBRID_AGENT"`、`steps_used=2`、`fuse_triggered=None`、`latency_ms=9,503 ms`、`total_tokens=9,868`（`prompt=8,979`、`completion=889`）。
- **逐轮模型与工具轨迹**：
  1. **Turn 1**（`1,571 ms`，`has_thought_signature=True`）→ **`sql_query`**（`17 ms`，`SUCCESS`，返回 3 行）：
     ```sql
     SELECT entity_name, fiscal_period, metric_name, metric_value, metric_unit, review_status
     FROM financial_metrics_ledger
     WHERE fiscal_period = '2024-FY'
       AND (metric_name LIKE '%食品业%营业收入%' OR metric_name LIKE '%电商业%营业收入%' OR metric_name = '营业收入')
     LIMIT 50
     ```
     返回：`营业收入 = 2464511000.0000`、`食品业-营业收入 = 1793140500.7900`、`电商业-营业收入 = 699379566.3600`（均为 `MANUALLY_APPROVED`）。
  2. **Turn 2**（`1,626 ms`，`has_thought_signature=True`）→ **单步并行 3 个工具调用**：
     - **`safe_calc`**（`0 ms`）：`ratio(1793140500.79, 2464511000.00)` → `0.7275847017075598364137956779`（**`72.76%`**）
     - **`safe_calc`**（`0 ms`）：`ratio(699379566.36, 2464511000.00)` → `0.28378025756833708593712911`（**`28.38%`**）
     - **`doc_search`**（`3,311 ms`，百炼 `text-embedding-v4` + `qwen3-rerank`）：`"食品业 电商业 报告分部 划分依据"` → 命中 5 条高相关证据 `[C1]..[C5]`。
  3. **Turn 3**（`2,966 ms`，`has_thought_signature=True`）→ 生成最终综合答复，准确给出台账数据、安全计算器占比 `72.76%`（并对照 P11 报表精确合计数 `2,464,511,024.69`），以及原文披露的三大报告分部划分依据（内部组织结构与管理要求、管理层定期评价成果与资源分配、与财务报表一致的会计政策与计量基础），均带 `[C1]`/`[C2]`/`[C3]` 且 **3/3 核验通过**。

### 2.2 默认 4 步下的自修复与熔断实证（Run A，`trace_id=6cd9c466-3207-4be1-b23d-c72f58aaf673`）
- **逐轮轨迹**：`Step 1 sql_query (PG ERROR: missing FROM-clause entry for table "contract_ledger")` → `Step 2 sql_query (自修复 SUCCESS, 2 rows)` → `Step 3 sql_query (查总营收分母 SUCCESS, 3 rows)` → `Step 4 safe_calc (72.76%, SUCCESS)` → 命中 `MAX_STEPS` 熔断 → `Turn 5 (tools=None)` 收敛作答（`HTTP 200`, `15,599 ms`, `13,736 tokens`, **5/5 `has_thought_signature=True` 零报错**）。
- **工程备忘**：当发生 SQL 报错自修复时，4 步预算恰好会在 3 步 SQL + 1 步计算后触顶；生产/演示环境可按需通过 `.env` 将 `AGENT_MAX_STEPS` 设为 `5` 或 `6`（代码默认 `4` 符合 `04` 规格且已验证在无 SQL 拼写失误时仅需 2 步即可完成全部 3 类工具联动）。

---

## 3. 结论
M3 后端在线上真实 **Gemini `gemini-3.5-flash-lite` + 阿里云百炼 `text-embedding-v4` / `qwen3-rerank` + PostgreSQL 16 + ChromaDB** 全栈环境下验证无阻塞问题，可无缝进入 **`04b` 前端工作台**开发。
