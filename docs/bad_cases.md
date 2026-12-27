# 真实工程排坑与量化复盘录（Bad Cases & Postmortems）

> **编写原则**：本文档仅记录本项目在 M1–M4 开发与真实 141 页上市公司年报 / 线上真实 API 压测过程中**真实发生并彻底根治的工程故障与架构暗坑**。所有量化数据均 100% 摘自本仓库实测报告（`docs/reports/` 与 `eval/reports/`），严禁任何估算或虚构数字。

---

## Case 1：Word 单元格底纹矩形引发 3 倍幻影列膨胀与空单元格向下抄数污染（P0）

- **复现来源**：[m1-annual-report-diagnostic.md](reports/m1-annual-report-diagnostic.md) vs [m1-annual-report-diagnostic-after.md](reports/m1-annual-report-diagnostic-after.md)（真实 141 页《南方黑芝麻2024年年度报告全文.pdf》）
- **线上/压测现象**：
  1. 原生 3 列的第 3 页《合并资产负债表》被 `pdfplumber` 拆成 `9` 列（裁剪后仍余 `7` 列），原生 5 列的第 127 页《报告分部财务信息表》膨胀成 `11` 列；
  2. 第 3 页 `结算备付金` 原本金额列为空，却被向上/向左兜底逻辑错误填入了上一行 `货币资金` 的 `230,736,071.85`，造成严重财务数据污染；全篇单行金额出现 ≥ 3 次虚假幻影重复的表块高达 **`184 / 791`（23.3%）**；
  3. 窄列折行导致第 92 页合计金额断裂为 `2,464 ,511, 024.6 9`，精确子串检索 0 命中。
- **根因剖析**：
  1. Word/WPS 导出 PDF 时为斑马纹单元格绘制了大量 `stroke=False` 的纯填充背景矩形，其边缘与外框线形成亚毫米级平行缝隙，被 `pdfplumber` 误判为独立表格竖线，同时催生出被大表包裹的嵌套伪小表；
  2. 初版合并单元格回填代码包含无几何依据的 `elif r_idx > 0` 向下兜底抄数，把真实空单元格当成了纵向合并单元格。
- **工程根治**（[pdf_parser.py](../app/services/ingestion/pdf_parser.py)、[office_parser.py](../app/services/ingestion/office_parser.py)）：
  1. 在 `find_tables()` 前通过 `_keep_non_shading_objects` 过滤 `stroke=False` 且宽高 `> 2.5pt` 的纯填充底纹矩形，并剔除被同页更大表格覆盖率 `> 85%` 的嵌套伪小表；
  2. 彻底删除无几何依据的兜底抄数，严格要求网格中心点落在真实物理合并单元格 `bbox` 内部才回填，独立空单元格忠实保留 `""`；
  3. 窄列折行数值片段（含 `,`/`.`/`%`）与非句末中文折行无缝拼接，并补充 4 条件保守跨页无表头续表表头继承。
- **量化收益**：
  - 虚假幻影重复表块率：**`23.3% (184/791) → 0% (0/398)`**；
  - P3 合并资产负债表 **`7 → 3` 列**（`结算备付金` 严格为空）、P127 分部表 **`11 → 5` 列**；
  - P92 `2,464,511,024.69` 精确匹配恢复，纯“页码 + 页眉”垃圾块 **`56 → 0`**，章节粒度 `distinct section_title` **`31 → 205`**。

---

## Case 2：`pdfplumber` 逐页未清缓存引发 141 页解析内存净增 `+683.9 MB`（P1，2C2G OOM 红线）

- **复现来源**：[m1-annual-report-diagnostic-after.md](reports/m1-annual-report-diagnostic-after.md)
- **现象**：单进程解析一份仅 `2.67 MB` 的 141 页电子 PDF，RSS 内存竟从基线暴涨 **`+683.9 MB`**（峰值工作集 **`825.8 MB`**），在 2 核 2G 云服务器上并发 2 个任务即可直接触发 Linux OOM Killer。
- **根因剖析**：`pdfplumber.Page` 会在内部缓存解析后的 `chars`、`rects`、`curves`、`edges` 以及 `filter()` 派生页对象，在 141 页循环结束前所有页对象一直挂在 `pdf.pages` 列表中无法被 GC 回收。
- **工程根治**（[pdf_parser.py](../app/services/ingestion/pdf_parser.py)）：
  - 在逐页解析 `finally` 块中显式调用 `filtered_page.flush_cache()`、`plumber_page.flush_cache()` 与 `plumber_page.close()`，每处理 20 页主动触发一次 `gc.collect()`。
- **量化收益**：
  - 141 页解析 RSS 内存净增长：**`+683.9 MB → +26.2 MB`（下降 `96.2%`）**；
  - 峰值工作集：**`825.8 MB → 181.0 MB`**；解析总耗时同步缩短 **`8.8%`（`15.94 s → 14.53 s`）**。

---

## Case 3：真实年报多级表头、期末时点日期与分部间抵销触发 Tier 1 跨字段勾稽（P1）

- **复现来源**：[m2-real-api-smoke-report.md](reports/m2-real-api-smoke-report.md)、[m2-real-api-smoke-report-after.md](reports/m2-real-api-smoke-report-after.md)
- **现象**：
  1. 真实年报资产负债表表头写作 `"2024年12月31日"` 而非 `"2024年度"`，初版 `normalize_fiscal_period` 未兼容期末时点日期，导致触发 `TIER1_RULE` 回退 `UNKNOWN-PERIOD`；
  2. 真实年报分部表披露：食品业营收 `1,793,140,500.79` + 电商业营收 `699,379,566.36` = `2,492,520,067.15`，而合并总营业收入为 `2,464,511,024.69`（差额为 `分部间抵销 28,009,042.46`），相对偏差 **`1.14% > 1%`**；
  3. 模型组合 `食品业-营业收入`、`南方黑芝麻集团股份有限公司（合并）` 等复合口径标签时，因原表单元格分开存放行/列头，引发 3 条 `entity_name`/`metric_name` 的 `TIER2_GROUNDING` 误拦。
- **工程根治**：
  1. 在 [registry.py](../app/services/cleaning/registry.py) 中扩展 `normalize_fiscal_period` 兼容合法日历年末/季末时点日期（`12月31日 -> YYYY-FY`、`6月30日 -> YYYY-H1`、`3月31日 -> YYYY-Q1`、`9月30日 -> YYYY-Q3`），同时继续严格拒绝 `2024-02-30` 与非季末日期；
  2. 保留 `report_component_sum_tolerance (<= 1%)` 跨字段勾稽不放松，让 `1.14%` 真实会计抵销差异自动进入 `review_queue`，由人工确认后走 `Resolve -> 审计日志 -> 热同步向量库` 闭环（`audit_logs.vector_synced = 5/5 TRUE`）；
  3. 仅针对非数值标签字段 `entity_name`/`metric_name` 做核心词拆段锚定校验（`数值/金额/日期` 100% 保持严格零放松），使复合标签误拦从 `3` 降至 **`0`**。

---

## Case 4：切换阿里云百炼 `text-embedding-v4` 与 `qwen3-rerank` 引发批上限、路径拼接与阈值漂移（P0/P1）

- **复现来源**：[m2-real-api-smoke-report-after.md](reports/m2-real-api-smoke-report-after.md)、[rerank_threshold_calibration.json](../eval/reports/rerank_threshold_calibration.json)
- **现象**：
  1. 百炼 `text-embedding-v4` 严格限制单批最多 `10` 条文本，超出即报 HTTP 400；
  2. 百炼 Rerank 兼容端点为 `/compatible-api/v1/reranks`，初版客户端无条件拼接 `/rerank` 导致 404；
  3. 沿用 `bge-reranker-v2-m3` 的默认阈值 `RAG_MIN_RERANK_SCORE = 0.35` 后，M2.5 实测库外差旅题在 `qwen3-rerank` 下得分 `0.482099 > 0.35`，穿透 Layer 1 落入 Layer 2 多消耗了 1 次 LLM 调用（`932` tokens）。
- **工程根治**：
  1. 将 `embedding_batch_size` 默认下调为 `10`；加固 `HTTPRerankClient` 端点拼装逻辑，检测末尾为 `/reranks`、`/rerank`、`/text-rerank` 时直接 POST 不再重复拼接；
  2. 构建 [calibrate_rerank_threshold.py](../eval/calibrate_rerank_threshold.py)，对 65 道真实分层题（50 道库内 L1+L2 + 15 道库外 L4）执行真实百炼混合检索与 `qwen3-rerank` 打分：
     - **库内正样本（50 题）**：`min = 0.801636`、`p10 = 0.864611`、`median = 0.922948`、`max = 1.000000`；
     - **库外负样本（15 题）**：`min = 0.224767`、`median = 0.253192`、`p90 = 0.298965`、`max = 0.311024`；
  3. 正式将 `RAG_MIN_RERANK_SCORE` 默认值更新为 **`0.55`**——处于 `[0.311, 0.802]` 宽裕间隔中央，既保证 L4 **100%（15/15）零 LLM 调用短路** 且库内误杀率 **0.00%（0/50）**，又能拦截 M2.5 暴露的 `0.482` 半相关跨领域问句。

---

## Case 5：Gemini 3.5 多轮 Function Calling 的 `thoughtSignature`、SQL 报错自修复与 `MAX_STEPS` 收敛（P1）

- **复现来源**：[m3-agent-real-api-smoke-report.md](reports/m3-agent-real-api-smoke-report.md)
- **现象与隐患**：
  1. Gemini 3.x 系列在多轮 `functionCall` 响应中携带加密 `thoughtSignature` 字段；若客户端手工重构 `model` 消息而丢弃该字段，第二轮回传 `functionResponse` 时上游会直接报 **HTTP 400**；
  2. 线上实测中模型首步偶发写出错误表前缀 `contract_ledger.contract_no`（实际查 `financial_metrics_ledger`）触发 PG 语法报错；当自修复额外占满 4 步预算时，若无受控收口机制会直接报错或死循环烧光 Token。
- **工程根治**（[llm_tools_client.py](../app/services/agent/llm_tools_client.py)、[runner.py](../app/services/agent/runner.py)）：
  1. `GeminiToolCallingClient` 完整保留原始 `raw_model_content` 并原样回传，实测 **8/8 轮 `has_thought_signature=True` 全程零 HTTP 400**；
  2. 区分“AST 安全护栏拦截（`blocked_by_guard=True`，绝不放行）”与“PostgreSQL 执行语法错（脱敏报错回传模型，允许最多 2 次自修复）”，实测 Run A 第 2 步自动修正 SQL 成功返回数据；
  3. 三道硬熔断器（`agent_max_steps=4` / `agent_max_total_tokens=24000` / `agent_timeout_seconds=45s`）触顶后触发无工具平滑收敛（`_finalize_on_fuse`），Run A 触顶 `MAX_STEPS` 后平稳收口返回 HTTP 200，Run B 无拼写失误仅用 **2 步（`9,503 ms`）** 跑通 `sql_query + safe_calc×2 + doc_search` 三工具联动（引用 **3/3 通过**）。

---

## Case 6：Windows 原生 ES Module MIME 错判与 `[hidden]` 按钮样式覆盖（P2）

- **复现来源**：[m3-frontend-receipt.md](reports/m3-frontend-receipt.md)
- **现象**：
  1. Windows 注册表常将 `.js` 映射为 `text/plain`，FastAPI 默认 `FileResponse` 返回的 ES Module（`<script type="module">`）会被现代浏览器因严格 MIME 检查直接拒绝执行；
  2. 真实浏览器 `1440×900` 截图视觉巡检发现：空闲态下红色「中断」按钮 `#btn-stop-stream` 依然可见，原因是 `.btn { display: inline-flex; }` 的 CSS 优先级覆盖了 HTML 原生 `[hidden]` 属性的默认 `display: none`。
- **工程根治**：
  1. 在 [main.py](../app/main.py) 的 `/static/{asset_path:path}` 显式维护 `_static_mime_map`（`.js` → `application/javascript; charset=utf-8`），同步加 `ensure_path_within_dir` 拦截 5 类路径穿越；
  2. 在 [styles.css](../frontend/css/styles.css) 顶部显式声明 `[hidden] { display: none !important; }`，重载浏览器复测确认 `isVisible() === false`，全流程控制台 `0` 报错、`0` 网络 404。

---

## Case 7：2C2G 部署下的内存 BM25 多 Worker 漂移与 Nginx SSE 响应缓冲（P1 架构决策）

- **复现来源**：[docker-compose.yml](../docker-compose.yml)、[nginx.conf](../deploy/nginx.conf)、[deployment-2c2g.md](deployment-2c2g.md)
- **风险与根因**：
  1. 若按常规 Web 习惯启动 `uvicorn --workers 4`，不仅在 2 核 2G 机器上直接吃掉 `4×` 进程内存导致 OOM，还会因为当前 `BM25MemoryIndex` 驻留在应用进程内存中，导致某个 Worker 执行人工复核热同步或文档删除后，其余 3 个 Worker 仍残留过期词条造成幽灵召回；
  2. Nginx 默认开启 `proxy_buffering on`，会把 FastAPI `StreamingResponse(text/event-stream)` 吐出的分阶段 `stage`/`tool_call`/`delta` 事件攒满缓冲区后一次性吐出，前端流式进度条彻底失效。
- **工程根治**：
  1. `Dockerfile` 与 `docker-compose.yml` 强制锁定 `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1`（全异步 `asyncpg` + `httpx.AsyncClient` 支撑高并发 I/O，单进程内存 `< 350 MB` 且零热同步状态漂移），三容器 `mem_limit` 总计 `1,540m`（PG `512m` + App `900m` + Nginx `128m`）；
  2. `deploy/nginx.conf` 对 `location = /api/v1/chat/stream` 专项配置 `proxy_buffering off;`、`proxy_cache off;`、`chunked_transfer_encoding on;`、`proxy_http_version 1.1;`、`proxy_set_header Connection '';`、`proxy_read_timeout 120s;`，并通过自动化单测固化为 CI 静态门禁。

---

## Case 8：M4 真实消融暴露的 Agent 预训练通识泄漏与多步 Token 熔断阈值偏紧（P1 评测驱动迭代）

- **复现来源**：[m4-ablation-eval-report.md](reports/m4-ablation-eval-report.md)（40 题等比例分层真 API 消融对比）
- **初轮真实消融暴露的问题**：
  1. 在 V4（Agent 模式）首轮真 API 消融中，面对完全库外问题 `L4-01`（Python `asyncio`）与 `L4-13`（半导体 EUV 光刻机），模型未调用任何工具即直接凭预训练通识作答，导致 V4 拒答率从 V3 的 `100.0%` 滑落至 `75.0%`；
  2. 面对需多步联动（`sql_query` + `doc_search` + `safe_calc`）的 L3 跨源题（`L3-08`、`L3-11`），旧默认熔断值 `AGENT_MAX_STEPS=4` / `AGENT_MAX_TOTAL_TOKENS=24000` 在完成精确计算（如 `0.411376`）后的最后一步总结前恰好触顶熔断，拉低了 L3 实测命中率。
- **工程根治**：
  1. 在 [agent_system_v1.txt](../configs/prompts/agent_system_v1.txt) 中增补**封闭域红线（条款 6）**与**文档细项直达 `doc_search` 指引（条款 2）**，严禁无工具依据动用外部百科作答，同时要求 SQL 与文档引用分句陈述；
  2. 基于实测 Token 轨迹将 [config.py](../app/config.py) 与 [.env.example](../.env.example) 中的 `AGENT_MAX_STEPS` 调优为 `6`、`AGENT_MAX_TOTAL_TOKENS` 调优为 `40000`（单测熔断护栏继续通过显式小配额独立校验）。
- **量化收益（断点续跑复测 V4）**：
  - V4 **L1–L3 总命中率**：`82.1% → 96.4%`（L1 `100.0%`、L2 `100.0%`、L3 `87.5%`，全面领先 V1 基线 `+21.4 pp`）；
  - V4 **库内误拒率**：`17.9% (V1) → 0.0% (V4)`；
  - V4 **L4 库外拒答率**：`66.7% → 100.0%`（L4+L5 综合拒答率 `75.0% → 91.7%`）；
  - V4 **引用核验通过率**：`47.1% → 55.3% → 60.0%`。

---

## Case 9：引用核验率 60% 瓶颈的四类归因与“条款首行被标题吞并”暗坑根治（P0，v1.1）

- **复现来源**：[v1.1-citation-root-cause.md](reports/v1.1-citation-root-cause.md)（离线只读解析 `v1.0` V3 全部 12 条与 V4 全部 18 条被拦截引用）
- **线上/评测现象**：
  1. 尽管模型核心财务金额与合同编号无真实篡改，`v1.0` 的引用核验通过率仍停留在 V3 `69.2%` / V4 `60.0%`；
  2. 多道极其简单的单文档条款题（`L1-13`、`L1-16`、`L1-18`、`L1-21`、`L2-23`）被批量标为拦截。
- **根因剖析（四类精确归因）**：
  1. **条款首行误吞进 `section_title`（C 类，占比最高）**：`chunker.py` 的 `detect_heading_level` 对 `^\d+\.\d+` 未拦截含 `：` / `，` / `；` 的长条款首行，导致 `3.3 城际交通工具标准：普通员工...`、`4.2 ...（现代服务业6%或`、`3.1 付款条款：...20%（257,000.00元）` 被剥离进 `section_title` 而从 `content` 中消失；同时 `_CODE_TOKEN_RE` 的 `\b` 在中文紧邻编号（如 `合同HT-2026-0101`）时不匹配，误将 `0101` 当普通数字拦截；
  2. **工具派生值混写进 `[C#]` 句（A 类，V3 4 条 / V4 5 条）**：Agent 调用 `safe_calc` / `sql_query` 算出的真实结果（如 `600×3=1,800`、`100×4=400`、台账合计）与文档规则混写进同一带 `[C#]` 句，被纯文档核验器误判为数值幻觉；
  3. **金额/百分比单位等价误杀（B 类，V3 2 条 / V4 1 条）**：原文 `246,451.10万元` 回答写作 `2,464,511,000元`、或台账 4 位小数与原文 2 位小数等价被误杀；
  4. **导语冒号句挂 `[C#]` + 陷阱题未拒答（C/D 类）**：`…分别为 [C1]：` 触发 `LOW_SOURCE_GROUNDING` 拖累整条 `[C1]` 聚合标灰；V4 的 `L5-13` 未拒答强行拼凑 `1000万元` 导致 5 条全拦。
- **工程根治**（[chunker.py](../app/services/ingestion/chunker.py)、[citation_verifier.py](../app/services/retrieval/citation_verifier.py)、[rag_answer_v1.txt](../configs/prompts/rag_answer_v1.txt)、[agent_system_v1.txt](../configs/prompts/agent_system_v1.txt)）：
  1. 严格限制 `\d+\.\d+` 标题识别仅匹配短标题（`<= 35` 字且不含句内标点 `：/，/；`），彻底保留条款首行正文在 `content` 内；
  2. 在 `CitationVerifier` 中引入基于 `Decimal` 的确定性单位/百分比等价比对（仅在原文显式含“万元/亿元”口径时才做无单位倍率扩展，严防 10,000 倍幻觉漏网）、ASCII 边界编码正则、条款号 `section_title` 校验及当次真实 `tool_derived_numbers` 豁免；全部反幻觉篡改单测继续 100% 拦截；
  3. 精修 Prompt 要求原文引用保留原单位、禁止导语冒号句挂 `[C#]`、SQL/计算结论单独成句。
- **量化收益**：
  - V3 引用核验通过率：**`69.2% → 89.7%`（`+20.5 pp`）**，无引用率 `30.8% → 11.5%`；
  - V4 → V4.1 引用核验通过率：**`60.0% → 86.1%`（`+26.1 pp`）**，无引用率 `27.6% → 14.3%`。

---

## Case 10：纯 Agent 模式 P95/Token 膨胀与零 LLM 快慢双路路由（P1，v1.1）

- **复现来源**：[m4-ablation-eval-report.md](reports/m4-ablation-eval-report.md)
- **现象**：`v1.0` 的纯 Agent 模式（V4）虽将 L3 跨源命中率拉高至 `87.5%`，但所有单文档查证（L1/L2）与库外/陷阱拒答题（L4/L5）也被迫经过多轮 Function Calling 规划，导致整体平均 Token 暴涨至 `8,781`（V3 的 `5.3×`）、P95 延迟升至 `26,018 ms`、L4 零 LLM 短路率掉回 `0.0%`，且 `L5-13` 发生超纲拼凑漏拒。
- **工程根治**（[intent_router.py](../app/services/agent/intent_router.py)、[chat_dispatch.py](../app/services/chat_dispatch.py)、[runner.py](../app/services/agent/runner.py)）：
  1. 新增零 LLM、`< 50 μs` 确定性规则+特征打分路由器 `decide_route`（决策原因落盘至 `query_traces.sql_debug.router_decision`），仅将台账统计/聚合/筛选、跨源联动与明确计算诉求发往 Agent 慢路径，其余 80% 单文档与库外/陷阱题直走 V3 快路径；
  2. 在 `AgentRunner` 支持同轮多工具并行执行（`asyncio.gather`）并压缩回传给模型的 SQL/Calc/DocSearch 载荷；前端升级为 `Auto | RAG | Agent` 三态切换器（默认 `Auto`）。
- **量化收益（40 题同模型真 API 消融对比 + v1.2 口语 OOD 对抗评测）**：
  - 路由准确率双口径：100 题库内基准 **`100.0%`（100/100）**；30 题自然口语化 OOD 对抗集由 `rule-v1` 的 **`40.0%`（12/30，暴露明显过拟合）** 经 `rule-v2` 泛化升级提升至 **`93.3%`（28/30，Slow 精确率 `100.0%`、召回率 `86.7%`）**，详见 [v1.2-router-ood-report.md](reports/v1.2-router-ood-report.md)；
  - 平均 Token：**`8,781 → 3,963`（`-54.9%`）**；
  - 整体 P95 延迟：**`26,018 ms → 18,764 ms`（`-27.9%`）**，其中占 80% 流量的快路径 P95 为 **`11,237 ms`**；
  - L4 零 LLM 短路率：**`0.0% → 100.0%`**，L4+L5 拒答率：**`91.7% → 100.0%`**。

---

## Case 11：141 页完整年报全链路压测暴露的精度丢失、串行建索引瓶颈与 Rerank 规模漂移（P1，v1.2）

- **复现来源**：[v1.2-full-141p-e2e-stress-report.md](reports/v1.2-full-141p-e2e-stress-report.md)（完整 141 页《南方黑芝麻2024年年度报告全文.pdf》，`942` 原始切片 + `1` 结构化摘要 = `943` 索引块）
- **压测暴露的 3 类真实问题**：
  1. **财务主表元级精度与选块预算问题**：早期按首次出现先入先得去重，正文摘要的 `246,451.10万元`（换算 `2,464,511,000.00`）可能覆盖合并利润表精确值 `2,464,511,024.69`（丢 `24.69` 元）；且 `24,000` 字符选块预算易被前 60 页杂项附注表占满，漏选 P127 分部表；
  2. **943 切片串行建索引耗时高达 `411.4 s`**：按百炼 `batch_size=10` 串行调用 `95` 批外部 Embedding API，单文档建索引接近 7 分钟；
  3. **10 倍切片规模下的 `qwen3-rerank` 同主体库外漂移**：包含库内主体名称“南方黑芝麻”的贴近企业语境库外题（差旅报销/期权激励/200万合同审批），因命中附注中的“政府补助/限制性股票/合同资产”等偶发词汇，Top-1 分值从轻量库上界 `0.311` 上移至 **`0.570–0.672`**，穿透 `0.55` 门控落入 Layer 2（虽由 Layer 2 **`3/3` 零幻觉兜底**，但失去了 Layer 1 零 Token 短路优势）。
- **工程根治与诚实边界沉淀**：
  1. 新增 [precedence.py](../app/services/cleaning/precedence.py) 确定性来源优先级裁决（正式财务主表精确元级 > 正文万元取整，受原文锚定反幻觉约束保护）并在 [extractor.py](../app/services/extraction/extractor.py) 中实施 Tier 1A 核心主表/分部表优先选块，141 页实测精确落库 **`2,464,511,024.69`** 与 P127 食品/电商双分部收入；
  2. 在 [index_manager.py](../app/services/retrieval/index_manager.py) 中引入 `asyncio.Semaphore(4)` 保序有界并发批向量化，943 切片全量建索引墙钟耗时从 **`411.4 s` 降至 `104.3 s`（提速 `3.94×`）**，PG/Chroma/BM25 三方 `943/943/943` 严格一致；
  3. 在压测报告与 README 中如实记录同主体大规模年报下的 Rerank 偏移区间（`[0.570, 0.672]` vs 库内 `[0.865, 0.943]`），给出大型单主体库调高 `RAG_MIN_RERANK_SCORE` 至 `0.70–0.75` 的可配置建议，同时验证了双层拒答与 Top-5 召回边界下的零幻觉表现。

---

## Case 12：单 Worker 事件循环阻塞、建索引半失败幽灵向量与大文档召回/口算加固（P1，v1.3）

- **问题暴露来源**：[v1.2-full-141p-e2e-stress-report.md](reports/v1.2-full-141p-e2e-stress-report.md) 与单机单 Worker 生产并发审查
- **排查发现的 3 类底层风险**：
  1. **事件循环阻塞与 BM25 写锁卡读**：原 `parse_pdf`、`chunk_document`、`jieba` 批量分词、`BM25Okapi` 重建及 ChromaDB 惰性初始化均在事件循环线程直接执行，且 `BM25MemoryIndex` 读写共用同一把 `asyncio.Lock`；处理 141 页大 PDF 或热同步重建时会导致并发 `/api/v1/chat/stream` SSE 流与 `/health` 抖动停顿；
  2. **大规模分批建索引半失败与 OOM 强杀遗留“幽灵向量”**：95 批 `text-embedding-v4` 若中途遇到 429/超时或进程强杀，重启后可能留下卡死在 `PARSING` / `EXTRACTING` / `INDEXING` 的僵尸文档与 ChromaDB 残余幽灵向量；
  3. **943 切片大文档下的固定 `top_k=5` 瓶颈与 Agent 偶发口算**：`S1`（合并 vs 母公司双口径）与 `S3`（跨页三指标）在 943 块下 `top_k=5` 难以装全全部跨页表格；`S4` 中 Agent 虽调用了 `safe_calc` 算占比和差额，但顺手心算两分部营收加总 `2,492,520,067.15` 写入 `[C#]` 句导致被核验拦截。
- **工程根治**（[pdf_parser.py](../app/services/ingestion/pdf_parser.py)、[index_manager.py](../app/services/retrieval/index_manager.py)、[hybrid_retriever.py](../app/services/retrieval/hybrid_retriever.py)、[main.py](../app/main.py)、[agent_system_v1.txt](../configs/prompts/agent_system_v1.txt)）：
  1. **全链路工作线程卸载 + Copy-on-Write BM25**：将整文档 PDF 解析（扫描页通过 `run_coroutine_threadsafe` 桥接异步 OCR）、切分、ChromaDB 客户端调用与 `jieba`/`BM25Okapi` 构造全部卸载至 `asyncio.to_thread`；`BM25MemoryIndex` 改为不可变 `_BM25Snapshot` 写时复制并在后台构造完成后执行微秒级原子引用替换，并发读彻底无锁；
  2. **原子建索引回滚 + FastAPI `lifespan` 启动对账自愈**：新增 `003_add_indexing_status.sql` 引入 `INDEXING` 中间态；分批 Embedding 全量在内存成功后才写 Chroma → 原子切换 BM25 → 提交 PG `INDEXED`，中途任意批次 429/超时自动清空该文档 Chroma 残余与 BM25 并置 `FAILED`；服务启动时自动把上次崩溃遗留的 `PARSING`/`EXTRACTING`/`INDEXING` 标为 `FAILED`（可 `/retry`），同时扫描清除 ChromaDB 中非 `INDEXED` 幽灵向量并重建 BM25，保证 `PG == ChromaDB == BM25` 三方强一致；
  3. **0-LLM 多口径/多指标自适应召回 + 彻底禁口算**：库内切片 `> 200` 块遇双口径（如 `合并`+`母公司`）或 ≥ 2 个并列财务指标时自动放宽 `effective_top_k=8`、并行拆分双口径召回并轮询归并去重（完整写入 `query_traces.retrieval_debug`）；强化 `agent_system_v1.txt` 严禁哪怕最简单的两数相加心算。
- **验证与当前边界**（[test_concurrency_and_recovery.py](../tests/test_concurrency_and_recovery.py)）：
  - 并发压测单测验证 CoW 重建与耗时 PDF 解析期间 `/health` 与并发检索无阻塞立即返回；故障注入单测 100% 覆盖“第 2/3 批 Embedding 429 回滚”与“启动前 3 份卡死文档 + 4 条幽灵向量自愈清零”；当前崩溃恢复采用启动对账转 `FAILED` + `/retry` 重跑模型（非自动断点续传队列）。

---

## Case 13：v1.4 源码级红队审计与纵深加固实录（P0，v1.4）

- **复现来源**：对 `v1.3.0 (acf1bb8)` 的独立源码级红队审计与复现验证，全部对抗 Payload 与并发竞态故障已固化于 [test_redteam_v14_regressions.py](../tests/test_redteam_v14_regressions.py)
- **审计复现出的 4 组 P0 漏洞**：
  1. **SQL AST 护栏绕过与权限纵深缺口**：原全局收集 CTE 别名允许 `WITH audit_logs AS (SELECT * FROM audit_logs) SELECT * FROM audit_logs` 与 `pg_shadow` 同名遮蔽绕过表白名单；未禁 `WITH RECURSIVE` 与 `CROSS JOIN`/隐式笛卡尔积；危险函数黑名单漏掉 `table_to_xml*`、`database_to_xml`、`pg_ls_*`、`pg_sleep_for/until`、`pg_try_advisory_lock`、`repeat`、`regexp_matches`、`version`、`current_user`；`LIMIT` 仅钳位最外层未覆盖 `UNION` 与内层子查询；且只读查询仍以应用主连接角色执行。
  2. **引用核验 6 类反幻觉绕过与门控子串漏洞**：带单位金额退化裸数字匹配导致 `第12条 → 12亿元`、`2026年 → 2026万元`；`_claim_base_and_tolerance` 给无小数整数带单位金额赋予 `0.5 × unit` 容差导致 `0亿元` 以 5000 万容差命中 `80万元`；百分比小数变体用原始子串 `in` 导致 `800%` 命中 `800000`；`万元` 上下文污染导致 `第12条 → 120,000元`；未校验正负号/涨跌方向、一位数与中文数值，且原文无年份时跳过 `1900–2099`；`runner.py` 对 SQL 结果 UUID/文本跑正则抽数并无条件派生 `v/100`；`gatekeeper.py` 子串匹配允许 `464511` 命中 `2464511024.69`。
  3. **公网防刷、DoS 与并发竞态隐患**：`DEMO_MODE=true` 未拦截 `/reviews/{id}/resolve|reject`、`DemoGuard._events` 无容量上限、默认信任可伪造的 `X-Forwarded-For`；`calc_tool` 对 `((((10**-100)**100)**99))` 吐出 1MB 字符串、对 `1e309` 接受 `Infinity`、对 `10**28` 触发 `InvalidOperation`；上传整包读入内存且未校验 `.docx`/`.xlsx` ZIP 炸弹；并发提交最后两条 OPEN 复核项会把文档永久卡死在 `NEEDS_REVIEW`，且 `session.refresh(audit)` 位于热同步之前导致接口返回过期的 `vector_synced=false`；`index_document` 持全局锁做外部 Embedding、盲目清扫并发新审计、重索引遇 429 误删健康旧向量；`reconcile_on_startup` 漏检 Chroma 缺失向量（`expected - stored`）假报 clean；`/retry` 与失败重传非原子抢占存在双击互杀。
  4. **VPS 冷启动 100% 拒答与 Prompt/归因/前端瑕疵**：原 `deploy-vps.sh` 用 `source .env` 且先启动在线 `app` 再 `docker compose exec` 灌库，导致在线 `uvicorn` 内存 `BM25MemoryIndex` 为空且跨进程抢占本地 ChromaDB；Prompt 含特定测试题字面、`config.py` 存在死配置 `router_llm_confirm_borderline`、`analyze_citation_failures.py` 将纯 RAG 零工具样本误归为工具派生误杀；前端缺 `INDEXING` 轮询与 SSE 提前 EOF 提示、加粗正则吞掉内部 `[C#]` 徽章、预置库外题穿帮。
- **工程根治**：
  1. **SQL 三重纵深防御**（[sql_tool.py](../app/services/agent/sql_tool.py)、[004_create_readonly_sql_role.sql](../app/db/migrations/004_create_readonly_sql_role.sql)）：改为词法作用域递归校验 `_validate_ast_scoped` + 严格只读分析函数白名单 + 递归 `LIMIT` 钳位 + 新增 PG 最小权限 `NOLOGIN` 角色 `doc_intel_sql_ro`（仅 3 张白名单表 `SELECT`）配合事务内条件 `SET LOCAL ROLE`；
  2. **引用核验与门控全面收紧**（[citation_verifier.py](../app/services/retrieval/citation_verifier.py)、[runner.py](../app/services/agent/runner.py)、[gatekeeper.py](../app/services/cleaning/gatekeeper.py)）：补齐全部 6 类边界校验与纯数值工具单元格过滤，彻底消除假锚定与子串绕过；
  3. **并发竞态与崩溃自愈根治**（[service.py](../app/services/review/service.py)、[index_manager.py](../app/services/retrieval/index_manager.py)、[documents.py](../app/api/documents.py)）：复核事务父 `documents` 行加 `SELECT ... FOR UPDATE` 并将 `refresh` 移至热同步后；`index_document` 改按 `doc_id` 细粒度锁 + Chroma `RLock` 互斥 + 精确 `audit_log_ids` 快照 + 429 保留健康旧向量；启动对账双向校验 `expected - stored`；`/retry` 与失败重传改为原子 `UPDATE ... WHERE id=:id AND status='FAILED'`；
  4. **防刷/DoS 与冷启动、前端收尾**（[demo_guard.py](../app/services/demo_guard.py)、[calc_tool.py](../app/services/agent/calc_tool.py)、[file_validator.py](../app/services/ingestion/file_validator.py)、[deploy-vps.sh](../deploy/deploy-vps.sh)、[app.js](../frontend/js/app.js)、[api.js](../frontend/js/api.js)、[main.py](../app/main.py)）：补全复核 `403`、有界 LRU、默认直连 IP、`calc_tool` 指数/长度/有限值与 `10**28` 修复、流式 `413` 与 ZIP 炸弹拦截；`deploy-vps.sh` 改为纯键值解析 `.env` 与先 `postgres` → 离线 `run --rm` 迁移灌库 → 再启在线 `app`/`nginx` 并校验 `bm25_chunks > 0`；清理 Prompt 应试字面、死配置与前端 4 处体验缺陷，并消除 `main.py` 重复 `_build_services()` 与补齐 500/`/health` 异常堆栈日志。



### Case 14：`v1.5` 语义防错账落地、在线双门控闭环、真扫描件 OCR 与 `sqlglot` `AND/OR` 误拦实战复盘
- **现象与根因**：
  1. **`sqlglot` 继承树陷阱导致合法 `WHERE ... AND ...` 被函数白名单误拦**：在 `v1.4` 改用严格只读分析函数白名单（`isinstance(node, exp.Func)`）后，当前 `sqlglot` 版本中逻辑连接符 `exp.Connector`（`And` / `Or` / `Xor`）与 `exp.Exists` 均继承自 `exp.Func`。`v1.5` 新增多条件过滤查询（如 `WHERE reporting_scope = 'segment' AND fiscal_period = '2024-FY'`）测试时，第一时间暴露出 `安全拦截：函数 and 不在只读分析函数白名单内` 的真实生产缺陷。
  2. **台账语义错账与豁免池风险**：纯语法只读护栏无法阻止 Agent 直接查原始基表 `contract_ledger` 混入 `PENDING_REVIEW` 脏合同（如 `HT-2026-0309` 88万 vs 捌拾陆万），或对 `financial_metrics_ledger` 做无口径 `SUM(metric_value)` 将合并/母公司/分部重复累加；且这些错账数字此前会顺带进入 `tool_derived_numbers` 豁免池。
  3. **真实扫描件多模态 OCR 噪声特征**：使用 `make_scanned_pdf.py --level medium --seed 42` 跑真实 `gemini-3.5-flash-lite` 多模态 OCR 时，合同扫描页出现 LaTeX 数学定界符包裹数字（`\$1,285,000.00\$`、`\$6\%\$`），密集多列财报分部页出现全角逗号与末位数字漂移（`1，793，140，506.99` vs 原文 `1,793,140,500.79`），若无三层门控与复核拦截将直接污染财报台账。
  4. **严格盲测与同版本重跑暴露的真实权衡**：36 题只读盲测口语集下，`fast` 基线准确率仅 `72.2%`（Recall `50.0%`）；开启 `conservative_slow` 后盲测升至 `80.6%`（Recall `66.7%`，灰区 3/3 零误杀），但在 100 题同版本评测中也将灰区陷阱题 `L5-13`（`超过1000万元`）保守推入慢路径导致 1 例 Agent 外推漏拒（`CitationVerifier` 已拦截其 `0/2` 引用）。
- **根治方案与验证**：
  1. **精准修复 `sqlglot` 函数白名单校验**（[sql_tool.py](../app/services/agent/sql_tool.py)）：在 `_validate_ast_scoped` 中显式豁免 `exp.Connector`（`AND`/`OR`/`XOR`）与 `exp.Exists`，同时继续拦截继承自 `exp.Func` 的 `RegexpLike` 等正则 DoS 节点。
  2. **SQL 语义防错账三联动**（[005_create_approved_ledger_views.sql](../app/db/migrations/005_create_approved_ledger_views.sql)、[sql_tool.py](../app/services/agent/sql_tool.py)、[runner.py](../app/services/agent/runner.py)）：新增已核准视图 `v_approved_contracts` 与 `v_approved_financial_metrics`（含 `reporting_scope` 派生列并授 `doc_intel_sql_ro` 只读权限）；落地确定性 AST 后置告警 `UNAPPROVED_ROWS_MAY_BE_INCLUDED` 与 `MIXED_SCOPE_AGGREGATION`（落盘 `sql_debug.semantic_warnings` 并置顶注入工具返回）；收紧 `_AgentRunState.tool_derived_values()` 禁止带告警 SQL 进入引用核验豁免池。100 题冻结实测中 Agent 主动选用已核准视图 `14` 次，`0` 次 `MIXED_SCOPE_AGGREGATION`。
  3. **在线双门控闭环与真实 OCR 验证**（[hybrid_retriever.py](../app/services/retrieval/hybrid_retriever.py)、[intent_router.py](../app/services/agent/intent_router.py)、[chat_dispatch.py](../app/services/chat_dispatch.py)）：落地 `bm25_chunks > 200` 灰区 `[0.55, 0.72)` 平坦分布门控（`margin < 0.08` 触发 `FLAT_SCORE_DISTRIBUTION_LARGE_CORPUS` 零 LLM 短路）与 `router_borderline_policy` 策略审计；真实扫描件端到端实测中，三层门控与双采样自然拦截 `100%`（`7/7`）OCR 异常字段，人工复核热同步后关键字段召回 `56.3% → 100.0%`、问答引用核验 `100.0% (9/9)`（详参 [v1.5-scanned-ocr-e2e-report.md](reports/v1.5-scanned-ocr-e2e-report.md) 与 [m4-ablation-eval-report.md](reports/m4-ablation-eval-report.md)）。



### Case 15：9 份真实外部公开素材压测暴露的 6 项生产边界缺陷（P0–P2，v1.5 实测待修清单）
- **复现来源**：基于 `v1.5.0 (fc82ea2)` 在隔离库对 9 份公开合法真实素材（比亚迪 290 页年报、宁德时代 174 页半年报与年报摘要、3 份官方合同示范文本含 `.doc`、21 页带章全扫描采购合同脱敏版、财政部差旅费管理办法）执行全链路实测（完整实测数据见 [v1.5-real-corpus-extra-validation-report.md](reports/v1.5-real-corpus-extra-validation-report.md)）。
- **暴露的 6 项真实失败与降级现象（未静默跳过）**：
  1. **【P0/P1】财报表头独立 `单位：万元` 丢乘数导致 10,000 倍量级静默错账**：`宁德时代2024半年报.pdf`（174 页）中表头独立标注 `单位：万元`，抽取器对 `营业收入`、`归属于母公司股东的净利润` 等 4 项指标未乘 `10,000`，将 `166,766,833,600 元` 误写为 `16,676,683.36 CNY` 且因原文锚定与数值均能匹配而直接 `AUTO_APPROVED` 绕过复核门控。
  2. **【P1】`chunker.py` 对 `ocr_block` 逐句发块引发微切片爆炸与 `TIER2_GROUNDING` 误报**：`chunk_document()` 处理 `block_type == "ocr_block"` 时直接对 `_split_into_sentences()` 的每一句单独 `emit_chunk`，未像普通正文那样合并至 `target_max=650`；导致 21 页全扫描采购合同膨胀为 **`453` 个碎片化微切片（首轮 14 页 319 块，中位仅 25 字、最短 1 字）**，不仅使 Embedding 成本放大约 10 倍，还把 P03 的 2 句付款条款与 P01 折行合同名拆散到不同切片，直接触发 2 条虚假 `TIER2_GROUNDING`（疑似幻觉篡改）拦截。
  3. **【P1】多页扫描件 OCR 缺乏连接池复用与页级断点续传**：逐页新建 `httpx.AsyncClient` 在代理环境下跑 21 页全扫描合同首轮失败 `7/21` 页（均报 `ConnectError`，均耗 `16.57 s/页`）；改用单连接池 `AsyncClient` 补扫失败 7 页后 `7/7` 100% 一次通过且均耗降至 `3.42 s/页`（提速 `4.8×`）。现行生产 `GeminiOCRProvider` 同样逐页建 Client 且单页异常会中断整份文档解析。
  4. **【P1】旧版二进制 `.doc` 入口拦截**：`团队境内旅游合同2026版.doc` 触发 `UnsupportedMediaTypeError: 不支持的文件类型：.doc，仅支持 .pdf / .docx / .xlsx`（需用户转换为 `.docx`/`.pdf` 或后续增加 LibreOffice/兼容提示）。
  5. **【P2】财报会计期间清洗规则缺少 A 股常见表头词**：`比亚迪2024年报全文.pdf`、`宁德时代2024年报摘要.pdf` 的 `"2024年末"` 及 `宁德时代2024半年报.pdf` 的 `"本报告期"` / `"本报告期末"` 均触发 `TIER1_RULE`（`无法解析会计期间`），需在 `cleaning/engine.py` 结合文档报告期元数据做确定性归一化。
  6. **【P2】宽表 `colspan` 横向文案重复 & 空白合同模板归类隔离**：比亚迪 290 页年报（11 块，如 P39 衍生品说明、P109/P111/P112 担保合计）与宁德时代 174 页半年报（P47 担保合计）在横向跨列合并单元格中仍出现同一文案写入多个子列；另 3 份官方空白合同示范文本归类为 `contract` 时因缺少甲乙方/金额被 `TIER1_RULE` 隔离在 `NEEDS_REVIEW`，虽成功防止污染 `v_approved_contracts`，但也导致纯条款问答无法命中（归类为 `policy`/`other` 可解）。
- **后续 v1.6 优先整改方向**：① 财报抽取与清洗器引入表级/章节级 `单位：千元/万元/亿元` 继承与跨量级交叉校验（如亿元级上市公司营收 `< 1 亿元` 强制进 `TIER1_RULE`）；② 修复 `chunker.py` `ocr_block` 合并至 `target_max=650`；③ `GeminiOCRProvider` 复用持久 `httpx.AsyncClient` 并支持页级失败降级标记；④ 扩展 `fiscal_period` 清洗器支持 `YYYY年末` / `本报告期(末)`；⑤ 宽表 `colspan` 同行相邻重复去重与合同示范文本分类引导。
- **`v1.5.1` 根治落地与同语料隔离复测实绩**（新增 9 项回归测试于 [test_v151_real_corpus_fixes.py](../tests/test_v151_real_corpus_fixes.py)，全量 `479 passed`）：
  1. **表头单位继承 + 跨表量级冲突拦截**（[registry.py](../app/services/cleaning/registry.py)、[engine.py](../app/services/cleaning/engine.py)、[pipeline.py](../app/services/extraction/pipeline.py)）：`宁德时代2024半年报.pdf`（174 页）营收 `16,676,683.36 → 166,766,833,600.0000 CNY`、归母净利 `2,286,498.74 → 22,864,987,400.0000 CNY`、总资产 `71,525,188.89 → 715,251,888,900.0000 CNY`，**10,000 倍静默错账彻底清零**，`TIER1_RULE` `7 → 0`。
  2. **`ocr_block` 分组合并切分**（[chunker.py](../app/services/ingestion/chunker.py)）：21 页带章全扫描采购合同切片数由 **`453` 块骤降至 `36` 块（`-92.1%`）**，切片中位长度由 `25` 字提升至 `422` 字（均长 `412.3` 字），`contract_name` 假 `TIER2` 误报清零。
  3. **`GeminiOCRProvider` 连接池复用**（[ocr_router.py](../app/services/ingestion/ocr_router.py)）：懒加载复用持久 `httpx.AsyncClient` 连接池配指数退避重试（单测验证跨页连接复用与 `ConnectError` 自动恢复）。
  4. **A 股期间词与宽表 `colspan` 优化**（[registry.py](../app/services/cleaning/registry.py)、[pdf_parser.py](../app/services/ingestion/pdf_parser.py)、[file_validator.py](../app/services/ingestion/file_validator.py)）：`宁德时代2024年报摘要.pdf` 从 `NEEDS_REVIEW (2)` 变为 **`EXTRACTED`（`0` 复核项、100% `AUTO_APPROVED`）**；`比亚迪2024年报全文.pdf`（290 页）`TIER1_RULE` `2 → 0` 且告警宽表块 **`11 → 3`（`-72.7%`）**；`.doc` 拦截补充“请先另存为 `.docx` 或导出 `.pdf` 后上传”引导文案。
  5. **剩余已知边界（诚实保留）**：扫描合同中文大写若带中间括号装饰词 `人民币（大写）捌拾陆万元整` 会触发 `TIER1_RULE` 进人工复核（零错账风险，后续可微调前缀剥离正则）；空白合同示范文本仍按 `contract` 拦截隔离，建议按 `policy`/`other` 上传用于条款检索。

