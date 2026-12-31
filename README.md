# DocIntel Workbench — 轻量级智能文档解析、清洗复核与跨源问答工作台

[![CI](https://github.com/lilwhich/doc-intel-workbench/actions/workflows/ci.yml/badge.svg)](https://github.com/lilwhich/doc-intel-workbench/actions/workflows/ci.yml)
![Version 1.5.6](https://img.shields.io/badge/Version-1.5.6-1d4ed8)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

面向**中小团队与单机 2 核 2G 部署**的轻量级智能文档解析与跨源问答工作台（聚焦合同、制度与财务报表三类文档）。系统围绕**双轨入库（非结构化检索 + 结构化台账）→ 三层确定性人工复核闭环（HITL）→ 受控跨源 Agent（只读 Text-to-SQL + 安全计算器 + 混合检索）**构建，全栈零黑盒编排框架（零 LangChain / LlamaIndex / LangGraph）、零本地重型模型加载、零前端构建脚手架，可在低配单机云主机上稳定运行并保持全链路可观测。

---

## 工作台实拍预览（Live Workbench Preview）

1. **跨源流式问答与 PDF 原页坐标高亮**：`Agent` 模式下联动 `sql_query`、`safe_calc` 与 `doc_search` 分阶段流式输出，流尾确定性核验 `[C#]` 角标（通过亮蓝 / 拦截置灰），点击后按归一化 `[0, 1]` `bbox` 在原页 PNG 上像素级框选定位。

   ![跨源流式问答与原页 BBox 高亮](docs/assets/workbench-chat-bbox.png)

2. **全链路 `trace_id` 调试面板**：结构化还原端到端耗时、Token 消耗、Dense / BM25 / RRF / Rerank 各路候选分数、SQL 执行与自修复轨迹及句级引用核验明细。

   ![全链路 trace_id 调试面板](docs/assets/workbench-trace-debugger.png)

3. **左右对照人工复核工作台（Human-in-the-Loop）**：左侧告警队列、中栏 `ResizeObserver` 自适应原页 `evidence_bbox` 高亮、右侧展示 `TIER1/2/3` 触发原因、字段清洗血缘与 `Resolve / Reject` 回写表单，修正后单事务落盘审计日志并热同步回向量库。

   ![左右对照人工复核工作台](docs/assets/workbench-hitl-review.png)

---

## 1. 系统端到端架构

```mermaid
flowchart LR
    U["零构建原生前端工作台<br/>HTML / CSS / ES Module JS<br/>PDF 原页 BBox 高亮 · SSE · 复核台"] -->|HTTP / POST SSE| NG["Nginx 反向代理<br/>SSE proxy_buffering off"]
    NG --> API["FastAPI 异步服务 (--workers 1)"]

    subgraph INGEST["M1 多格式解析与双轨入库"]
        P["PDF / DOCX / XLSX 分级解析<br/>底纹过滤 · 跨页续表 · 归一化 BBox"] --> C["结构感知切分<br/>标题继承 · 拆表留头 · 前缀分离"]
        C --> PG1[("PostgreSQL 16<br/>documents / document_chunks")]
    end

    subgraph CLEAN["M1.5 / 02 结构化抽取、清洗与复核闭环"]
        C --> EXT["Gemini 结构化抽取<br/>外置 Prompt · 零自报置信度"]
        EXT --> ENG["YAML 声明式清洗引擎<br/>纯函数 Decimal · 血缘记录"]
        ENG --> GATE["三层确定性置信度门控<br/>Tier1 规则 / Tier2 原文锚定 / Tier3 双采样"]
        GATE -->|高置信度 AUTO_APPROVED| LED[("PostgreSQL 业务台账<br/>contract_ledger / financial_metrics_ledger")]
        GATE -->|低置信度 PENDING_REVIEW| RQ["人工复核队列 review_queue<br/>左右对照 BBox -> Resolve -> 审计日志"]
        RQ -->|热同步 Hook| SYNC["重建 structured_summary<br/>回写 audit_logs.vector_synced=TRUE"]
    end

    subgraph RAG_AGENT["M2 混合检索 + M3 受控跨源 Agent"]
        PG1 --> IDX["三方一致索引管理器<br/>ChromaDB + 内存 BM25(jieba)"]
        SYNC --> IDX
        API -->|mode=auto 零LLM路由| RTR["IntentRouter (<50us 规则打分)<br/>单文档/拒答走快路径 · 跨源/计算走慢路径"]
        RTR -->|fast / mode=rag| RET["HybridRetriever<br/>Dense + BM25 -> RRF -> qwen3-rerank<br/>Layer 1 阈值短路 (0.55)"]
        RET --> VER["流尾确定性引用核验<br/>Decimal单位等价 + 工具值豁免 + 数值防篡改"]
        RTR -->|slow / mode=agent| AG["手写受控单 Agent 循环<br/>并行工具调用 · 步数/Token/耗时三熔断器"]
        AG --> SQL["sql_query 只读工具<br/>sqlglot AST 护栏 + PG READ ONLY"]
        AG --> CALC["safe_calc 安全计算器<br/>Python AST + Decimal (零 eval)"]
        AG --> DOCS["doc_search 检索工具<br/>共享证据池 [C1..CK]"]
        SQL --> LED
        DOCS --> RET
        AG --> VER
        VER --> TR[("query_traces 全链路落盘")]
    end

    API --> INGEST
```

---

## 2. 核心工程特性与红线设计

- **透明可控，零黑盒编排**：检索融合（RRF）、外部 Rerank、双层拒答、流尾确定性引用核验与原生 Gemini Function Calling 工具循环全部手写，全链路可追踪至 `query_traces`（`retrieval_debug` / `sql_debug` / `citation_debug`）。
- **双轨入库与三层确定性门控（零信任 LLM 自报置信度）**：
  - LLM 抽取契约启用 `extra="forbid"`，禁止输出 `confidence` 或猜测 `bbox`，页码与归一化坐标确定性反查自 `document_chunks`；
  - 声明式 YAML 清洗规则全程采用 `Decimal`（零浮点误差），全量落盘 `cleaning_lineage_logs`；
  - 独立评估 `TIER1_RULE`（必填/清洗/跨字段勾稽如大小写金额与分部合计数）、`TIER2_GROUNDING`（仅查原始 `content` 的 `rapidfuzz` 与数字防篡改锚定）、`TIER3_OCR_OR_CONSISTENCY`（OCR 置信度与换词双采样一致性）；
  - 人工在复核工作台修正后单事务更新台账、追加只增 `audit_logs` 并热同步 `structured_summary` 回 ChromaDB 与内存 BM25。
- **受控跨源 Agent 纵深安全防御（v1.4.0 红队加固）**：
  - **Text-to-SQL 第一道防线**：`sqlglot (dialect="postgres")` 词法作用域递归 AST 护栏——强制单语句、仅放行只读 `SELECT`/集合运算、严格 3 表白名单（`contract_ledger` / `financial_metrics_ledger` / `documents`）、堵死非递归 CTE 同名遮蔽与前向引用、显式禁止 `WITH RECURSIVE` 与 `CROSS JOIN`/无条件笛卡尔积、严格只读分析函数白名单（彻底封死 `table_to_xml*` / `database_to_xml` / `pg_ls_*` / `pg_sleep*` / `pg_try_advisory_lock` / `repeat` / `regexp_matches` / `version` / `current_user` 等）、递归将 `LIMIT <= 50` 钳位扩展至 `UNION` 与子查询内层；
  - **Text-to-SQL 第二/三道防线**：PostgreSQL 事务内 `SET LOCAL TRANSACTION READ ONLY` + `SET LOCAL statement_timeout = '3000ms'` + 最小权限只读角色 `SET LOCAL ROLE doc_intel_sql_ro`（仅授予 3 张业务表 `SELECT`）；
  - **AST 安全计算器**：基于 `ast.parse(..., mode="eval")` + `Decimal` 精确运算，零 `eval()` / `exec()`，内置表达式长度、AST 深度、幂指数膨胀与输出字符上限护栏（阻断 `((((10**-100)**100)**99))`），拒绝 `Infinity`/`NaN`（`1e309` 必返 `ok=False`）并精确格式化大整数（如 `10**28`）；
  - **反幻觉引用核验与上传防线**：`CitationVerifier` 禁止带单位数字丢单位裸匹配、收紧零值/整数容差、保留正负号与涨跌方向、校验一位数与常见中文数值、取消原文无年份时跳过 `1900–2099`，并仅豁免 SQL 纯数值单元格与 `safe_calc` 数值；上传接口采用 64KB 分块流式超限即 `413` 与 `.docx`/`.xlsx` ZIP 炸弹体积/压缩比拦截。
- **零构建原生精密前端工作台**：纯原生 HTML / CSS / ES Module JS（零外部 CDN、零未转义 `innerHTML`），支持 **`Auto | RAG | Agent`** 三态模式切换（默认 `Auto` 确定性快慢双路路由）、POST SSE 阶段进度（含提前断流 EOF 异常提示）与工具调用卡片、修复加粗内部 `[C#]` 可点击徽章、点击已核验 `[C#]` 在 PDF 原页图片上基于 `ResizeObserver` 像素级高亮 `bbox`、全链路 `trace_id` 调试器、`INDEXING` 状态自动轮询及左右对照人工复核台。
- **单 Worker 并发韧性与启动崩溃自愈（v1.3 + v1.4）**：
  - **零事件循环阻塞**：PDF 解析（`PyMuPDF`/`pdfplumber`）、文档切分、`jieba` 分词重建 BM25 与本地 ChromaDB 同步客户端调用全部通过 `asyncio.to_thread` 卸载至受控工作线程，后台长文档解析与建索引期间绝不阻塞并发 `/api/v1/chat/stream` SSE 流与 `/health`；
  - **Copy-on-Write 无锁读 BM25 + 细粒度并发锁**：写路径在后台工作线程构造全新不可变 `BM25Okapi` 快照后执行微秒级原子引用切换；`index_document` 按 `doc_id` 细粒度加锁（外部 Embedding 网络请求不再持全局锁）并配本地 Chroma 写读互斥锁，且仅对构造摘要前快照记录的精确 `audit_log_ids` 标 `vector_synced=True`；
  - **原子建索引回滚 + 双向启动一致性对账 + 并发复核/重试防竞态**：已 `INDEXED` 文档重索引在 Embedding 阶段遇 429 未改动旧索引时严禁删掉健康旧向量；FastAPI `lifespan` 启动时同时清理 Chroma 幽灵向量（`stored - expected`）与检测缺失向量（`expected - stored`，安全降级受影响文档至 `EXTRACTED`），恢复卡死文档为 `FAILED`；复核事务首步对父 `documents` 行加 `SELECT ... FOR UPDATE` 防最后两条并发复核变砖并在热同步后刷新最新状态；`/retry` 与失败重传采用原子条件 `UPDATE ... WHERE id=:id AND status='FAILED'` 抢占防双击互杀；
  - **大文档多口径/多指标自适应召回**：库内切片超过阈值（默认 `> 200` 块）且问句包含双口径（如 `合并` + `母公司`）或 2 个以上并列财务指标时，确定性（0 LLM）将 `effective_top_k` 弹性放宽至 `8` 并执行双口径并行召回合并去重，同时在 `query_traces.retrieval_debug` 完整留痕。
- **公网演示防刷护栏（`DEMO_MODE`）与安全冷启动**：开启 `DEMO_MODE=true` 后自动生效有界 LRU（`max_keys=4096`）内存滑动窗口单 IP 限流（对话先全检 RPM/Daily 再落账、上传/页面图像限频返回 `429`）、默认不信任伪造代理头（`TRUST_PROXY_HEADERS=false`，受控 Nginx 容器后设为 `true` 并优先信任 `X-Real-IP`）、禁止公网 `DELETE` 文档与 `/reviews/{id}/resolve|reject` 修改（返回 `403`）；`deploy/deploy-vps.sh` 采用安全纯键值 `.env` 解析并先离线灌库再启在线 `app`，根治冷启动 BM25 为空导致 100% 拒答。

---

## 3. 真实量化指标汇总（全部源自仓库实测报告）

### 3.1 M1.5 解析与切分优化（真实 141 页上市公司年报《南方黑芝麻2024年年度报告全文.pdf》）

详见 [m1-annual-report-diagnostic-after.md](docs/reports/m1-annual-report-diagnostic-after.md)：

| 核心指标 | 修复前（M1 基线） | 修复后（M1.5） | 改善幅度 |
| :--- | :---: | :---: | :---: |
| **141 页解析 RSS 内存净增长** | `+683.9 MB`（峰值 `825.8 MB`） | **`+26.2 MB`**（峰值 `181.0 MB`） | **下降 `96.2%`** |
| **单行金额 ≥ 3 次虚假幻影重复表块率** | `23.3%` (`184 / 791`) | **`0.0%`** (`0 / 398`) | **彻底清零** |
| **P3 合并资产负债表 / P127 分部表列数** | `7` 列 / `11` 列（含串行污染） | **`3` 列 / `5` 列**（空单元格严格 `""`） | **精确还原** |
| **纯“页码 + 页眉”垃圾切片数** | `56` 块 | **`0` 块** | **100% 清除** |
| **细粒度章节标题覆盖（`distinct section_title`）** | `31` 个 | **`205` 个** | **+561%** |
| **完整解析 + PG16 落库耗时** | `17.26 s` | **`15.51 s`** | 提速 `10.1%` |

### 3.2 结构化清洗与三层门控阈值标定（`python -m eval.eval_extraction`）

基于 22 份合同/报表样本（182 个字段，32 个真实脏错误），详见 [m1-part2-extraction-cleaning-review-receipt.md](docs/reports/m1-part2-extraction-cleaning-review-receipt.md)：

| `min_fuzzy_score` | 拦截错误 (TP) | 误报 (FP) | 漏拦 (FN) | 错误拦截召回率 | 人工复核率 | 精确率 | 结论 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `0.75` / `0.80` | 29 | 0 | 3 | `90.63%` | `15.93%` | `100.00%` | 存在漏拦 |
| **`0.85`** | **32** | **0** | **0** | **`100.00%`** | **`17.58%`** | **`100.00%`** | **推荐拐点** |
| `0.90` | 32 | 6 | 0 | `100.00%` | `20.88%` | `84.21%` | 噪声误报上升 |

### 3.3 `qwen3-rerank` Layer 1 拒答阈值标定（65 题真实百炼 API 实测）

基于 50 题库内（L1+L2）与 15 题库外（L4）真实打分（[rerank_threshold_calibration.json](eval/reports/rerank_threshold_calibration.json)）：
- **库内正样本分布**：`min = 0.8016`、`p10 = 0.8646`、`median = 0.9229`、`max = 1.0000`；
- **库外负样本分布**：`min = 0.2248`、`median = 0.2532`、`p90 = 0.2990`、`max = 0.3110`（含 M2.5 半相关跨领域实测 `0.4821`）；
- **标定默认拐点**：**`RAG_MIN_RERANK_SCORE = 0.55`** → L4 库外零 LLM 短路率 **`100.00% (15/15)`**，L1+L2 库内误杀率 **`0.00% (0/50)`**。

### 3.4 真实公开文档端到端实测（三类公开 PDF + 141 页完整年报全链路压测）

> **语料边界明确区分**：为回应“纯合成语料”与“仅测精华节选”局限，仓库在独立隔离环境中分别完成了 **3 份真实公开中文 PDF（27 页）** 联调实测（[v1.1-real-corpus-e2e.md](docs/reports/v1.1-real-corpus-e2e.md)）与 **141 页完整真实上市公司年报（943 切片）** 全链路端到端压测（[v1.2-full-141p-e2e-stress-report.md](docs/reports/v1.2-full-141p-e2e-stress-report.md)）；而 `data/demo_corpus/` 下的 5 份轻量确定性 PDF 仅作为 CI 回归与一键部署的字节级可复现基准种子包。

| 真实公开文档 | 类别 / 页数 / 切片 | 入库与索引耗时 | 门控与 HITL 闭环 | `mode="auto"` 端到端实测结论 |
| :--- | :---: | :---: | :--- | :--- |
| 财政部《中央和国家机关差旅费管理办法》（财行〔2013〕531号，新疆大学计财处公开 PDF） | 制度 / **10 页** / `9` 块 | `5,787 ms` | 直通索引（`0` 复核项） | Fast RAG 准确答出职级交通与 `80元/天` 市内交通费，引用 **`2/2`** 通过，定位 P3 表格 + P5 条款共 `33` 个 `bbox` |
| 苏州市吴江区平望镇人民政府《平望镇数智中心项目》公开中标政府采购合同 PDF | 合同 / **6 页** / `21` 块 | `3,343 ms` | 拦截 `2` 项（缺失固定到期日 + 付款条款锚定）→ 核销热同步 `2/2 TRUE` | 自动入账 `JSZC-320509-JZCG-C2025-0088001`（`840,000.00 CNY`、`6%`）；Fast RAG 引用 **`4/4`** 通过（`23` 个 `bbox`）；Slow Agent 2 步并行算税 `792,452.83×6%=47,547.17元` 核验一致 |
| 上市公司《南方黑芝麻2024年年度报告》11 页精华样本 | 财报 / **11 页** / `41` 块 | `12,129 ms` | 拦截 `1` 项（`1.14%` 分部抵销勾稽）→ 核销热同步 `1/1 TRUE` | Slow Agent 准确算出食品业营收占比 `72.76%` 并查证 `28,009,042.46元` 分部间抵销；库外题 `3,434 ms` **`0` Token** 短路拒答 |
| **《南方黑芝麻2024年年度报告全文.pdf》（v1.2 全量压测）** | 财报 / **141 页** / **`943` 块** | 解析+抽取 `26.6 s`（RSS `+40.9 MB`）<br/>95 批 `Semaphore(4)` 建索引 **`104.3 s`**（原串行 `411.4 s` 提速 `3.94×`） | 财务主表元级优先级精确落库 `2,464,511,024.69`（零 `24.69` 元取整丢失）；P127 分部周期触发 `2` 项 `TIER2` 核销热同步 `2/2 TRUE`；**PG=Chroma=BM25=943 三方一致** | 7 题高难度实测：跨百页定位（`S2`）与跨页长表（`S3`）引用 **`4/4` 通过**；Slow Agent（`S4`）2 步算出 `72.76%` 与抵销 `28,009,042.46元`；**暴露真实规模效应**：同主体企业语境库外题（`S5`–`S7`）Rerank Top-1 漂移至 `0.570–0.672` 穿透 `0.55`，但 **Layer 2 `3/3` 零幻觉兜底拒答**（纯库外题 `S8`/`S9` 为 `0.262–0.371` 仍零 Token 短路） |

### 3.5 v1.5 统一口径实测（100 题全量 V3 / V4.1 + 40 题同版本 V1–V4.1 对齐消融）

在冻结的 `v1.5` 代码（含 `v1.4` 源码级红队反幻觉/安全收紧 + `v1.5` 已核准台账视图 `v_approved_*`、SQL 语义防错账告警、大文档分布感知 Layer 1 门控与 `router_borderline_policy="conservative_slow"`）与统一模型栈（Gemini `gemini-3.5-flash-lite` + 阿里云百炼 `text-embedding-v4` + `qwen3-rerank`，`RAG_MIN_RERANK_SCORE = 0.55`、`--rpm 12 --resume`）下**同版本全量重跑（零混拼 `v1.0`/`v1.1` 旧数据）**，完整归因见 [m4-ablation-eval-report.md](docs/reports/m4-ablation-eval-report.md)：

#### （1）100 题全量 `V3 + V4.1` 实测汇总（L1=25 / L2=25 / L3=20 / L4=15 / L5=15）

| 版本（冻结 `v1.5` 实测） | L1 事实 | L2 表格 | L3 跨源 | L1–L3 总命中率 | 库内误拒率 | L4+L5 拒答率 | L4 零 LLM 短路 | 严格引用核验率<br/>*(分母：带引用声明数)* | 无引用率 | P50 / P95 延迟 | 平均 Token |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **V3: Full M2 RAG** *(100 题)* | **100.0%** | **92.0%** | 50.0% | **82.9%** (`58/70`) | 4.3% | **100.0%** (`30/30`) | **100.0%** (`15/15`) | `73.3%` (`74/101`) | `17.9%` | `6,006 / 9,422 ms` | `1,820` |
| **V4.1: Auto Fast/Slow Router** *(100 题)* | **100.0%** | **92.0%** | **90.0%** | **`94.3%`** (`66/70`)* | **0.0%** | **`96.7%`** (`29/30`) | **`100.0%`** (`15/15`) | **`85.1%`** (`80/94`) | **`11.3%`** | **`7,394 / 17,187 ms`** | **`4,639`** |

#### （2）40 题同版本 `V1–V4.1` 对齐消融（L1=10 / L2=10 / L3=8 / L4=6 / L5=6）

| 消融版本（全部 `v1.5` 同版本实测） | L1 事实 | L2 表格 | L3 跨源 | L1–L3 总命中率 | 库内误拒率 | L4+L5 拒答率 | L4 零 LLM 短路 | 严格引用核验率 | 无引用率 | P50 / P95 延迟 | 平均 Token |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **V1: Dense-Only Baseline** | 90.0% | 90.0% | 50.0% | **78.6%** | 7.1% | **100.0%** | 0.0% | 0.0% *(关闭)* | 100.0% | `3,832 / 5,730 ms` | `1,950` |
| **V2: Hybrid RRF (+BM25)** | **100.0%** | 90.0% | 62.5% | **85.7%** | 10.7% | **100.0%** | 0.0% | `78.0%` | `16.0%` | `4,746 / 8,046 ms` | `2,044` |
| **V3: Full M2 RAG** | **100.0%** | **100.0%** | 37.5% | **82.1%** | 3.6% | **100.0%** | **100.0%** | `69.0%` | `18.5%` | `6,380 / 9,507 ms` | `1,889` |
| **V4: Pure Agent** | 90.0% | **100.0%** | **87.5%** | **92.9%** | **0.0%** | `91.7%` | 0.0% | `80.7%` | `17.2%` | `10,706 / 27,991 ms` | `10,422` |
| **V4.1: Auto Fast/Slow Router** *(v1.5 默认)* | **100.0%** | **100.0%** | **87.5%** | **`96.4%`** | **0.0%** | `91.7%` | **`100.0%`** | **`79.0%`** | **`13.8%`** | **`7,212 / 16,680 ms`** | **`4,817`** |

> *口径与护栏收紧说明*：
> - **`v_approved_*` 防错账实效**：100 题 `V4.1` 中 Agent 主动查询已核准视图 `14` 次（`0` 次 `MIXED_SCOPE_AGGREGATION`）；`L3-06` 与 `L3-15` 因自动排除 `PENDING_REVIEW` 脏合同 `HT-2026-0309` 而输出干净已核准汇总（未修改旧评测集真值，按旧真值计为未命中，如实保留 `94.3%`）。
> - **严格反幻觉口径**：`v1.4`/`v1.5` 取消 `1900–2099` 年份跳过、补齐一位数校验并禁止带 `semantic_warnings` 的 SQL 进入豁免池后，100 题 `V4.1` 仍守住 **`85.1%`**（`80/94`）引用核验率与 **`11.3%`** 低无引用率；`L5-13` 因 `conservative_slow` 灰区保守升级至 Agent 出现 1 例超纲外推（`CitationVerifier` 已拦截其 `0/2` 无依据引用），详见 [m4-ablation-eval-report.md](docs/reports/m4-ablation-eval-report.md)。
> - **36 题只读盲测口语集对照**（详见 [v1.5-router-blind-eval-report.md](docs/reports/v1.5-router-blind-eval-report.md)，写完即锁定、严禁回头改正则）：`fast` 基线准确率 **`72.2%`**（Slow Recall `50.0%`）→ 开启 `router_borderline_policy="conservative_slow"` 升至 **`80.6%`**（Slow Recall **`66.7%`**, **`+16.7 pp`**，灰区升级 `3/3` 零新增误杀，决策耗时 **`7.44 μs`**），诚实量化了纯规则路由对未见口语隐喻的真实上限与灰区保守策略收益。
> - **真实扫描件多模态 OCR 端到端闭环**（详见 [v1.5-scanned-ocr-e2e-report.md](docs/reports/v1.5-scanned-ocr-e2e-report.md)）：`make_scanned_pdf.py --level medium --seed 42` 构造混合签章合同 + 全扫描财报在独立隔离库跑真实 Gemini 多模态 OCR（3 扫描页加权 CER **`6.68%`**、均值 `9,070 ms / 1,819 tokens`），两文档自然触发 `TIER1/2/3`（含 33 条 `TIER3_OCR_OR_CONSISTENCY`）`100%` 阻断错数漏入台账，人工复核热同步后关键字段召回从 `56.3% → 100.0%`（`42/42` `vector_synced=True`），端到端问答引用核验率 **`100.0% (9/9)`**。
> - **V4.1 对比纯 Agent（V4，40 题同版本）**：平均 Token **`-53.8%`**（`10,422 → 4,817`）、P95 延迟 **`-40.4%`**（`27,991 ms → 16,680 ms`）、L4 零 LLM 短路 **`100.0%`**（100 题 `15/15` 全 `0` Token，Fast Path P95 **`10.8 s`**）。

### 3.6 安全护栏、真实盲测台账与自动化测试门禁

- **双口径评测声明（可控消融集 vs 零污染真实盲测台账）**：§3.5 的 `94.3%` / `85.1%` 属于固定 61 切片基线上的**组件消融相对增益**；面向真实开放文档的泛化底线以 [validation-ledger.md](docs/reports/validation-ledger.md) 为准——截至 `test8` 批（含 `v1.5.6` 定向复验，不重复计数）已累计在独立隔离库完成 **66 份互不重叠真实公开 PDF / 4,020 页**端到端实测（另保留 1 份未触碰手动演示素材，含 6 轮连续“冻结源码、只测不改”零污染验证 `test3`–`test8`），连续 5 轮守住**真实错页 `0.0%`**、**库外拒答 `100%`**、**空范本零编造**与**银行账号/手机号零泄漏**，并历经 `v1.5.2–v1.5.6` 收口完成 Chunk 级增量热同步、号段类 PII（银行账号/手机/座机/传真/分机号）输出脱敏、`\x00` 控制字符清洗、纯坐标重叠描边去重、`YYYY-9M` 九个月期间与港股 IFRS 排除法视图（`010`）、复合多子表头拆表继承、多子问自适应扩容（`top_k: 5→8`）及全链路 `429 Retry-After` 退避加固；
- **SQL 语法安全 + 语义防错账双重护栏**：AST 注入拦截率 **`100%`**（基础 `39/39` + `v1.4` 红队 `26/26` + 视图写攻击拦截），并落地 `005`–`010` 已核准只读视图（`v_approved_contracts` / `v_approved_financial_metrics` 排除法 `reporting_scope` 兼容 A 股 CAS 与港股 IFRS）、确定性后置语义校验（`UNAPPROVED_ROWS_MAY_BE_INCLUDED` / `MIXED_SCOPE_AGGREGATION`）与禁止带告警 SQL 进入引用核验豁免池；
- **对抗计算表达式与上传防线拦截率**：**`100%`**（含基础 `30/30` + `v1.4` 红队 `((((10**-100)**100)**99))` 幂指数膨胀 DoS、`1e309` Infinity、`10**28` 格式化修复，及流式超限 `413` 与 `.docx`/`.xlsx` ZIP 炸弹体积/压缩比拦截）；
- **前端安全与托管测试**：`0` 外部链接、`0` `eval`/`innerHTML` 漏洞、`5/5` 静态目录穿越拦截、真实浏览器 `1440×900` 与 `1280×800` 零控制台错误；
- **全量回归门禁**：`ruff check app scripts eval tests` **`0` 错误**；`pytest -q` **`566 passed, 0 failed, 0 warnings`**（覆盖 SQL/计算器/红队安全、清洗门控、纯坐标重叠去重与 NUL 清洗、`YYYY-9M` 与复合表头拆表、引用核验、并发竞态与崩溃自愈、号段类 PII 脱敏、429 退避与真实 PG16+Chroma 集成测试）。

---

## 4. 快速开始

### 4.1 本地开发启动（Python 3.11 / 3.12 + PostgreSQL 16）

```bash
# 1. 创建虚拟环境并安装依赖
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# 2. 配置环境变量（填入 Gemini + 阿里云百炼 / SiliconFlow API Key）
cp .env.example .env

# 3. 执行幂等 SQL 迁移（自动创建 8 张核心表与状态机约束）
python -m app.db.migrate

# 4. 一键幂等导入 5 份演示语料（年报 + 审批/差旅制度 + 3 份合同，含 1 条常驻 OPEN 复核项）
python -m scripts.seed_demo_corpus --offline-fallback-only

# 5. 启动单 Worker 异步服务并访问 http://127.0.0.1:8000/
uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

### 4.2 2 核 2G 云服务器 Docker Compose 一键部署

完整调优参数、Swap 建议、`DEMO_MODE` 公网防刷护栏、SSE 排障与备份恢复命令见 [docs/deployment-2c2g.md](docs/deployment-2c2g.md)：

```bash
cp .env.example .env   # 填入生产密钥与 POSTGRES_PASSWORD；公网演示建议开启 DEMO_MODE=true
bash deploy/deploy-vps.sh
```

### 4.3 运行评测与测试套件

```bash
ruff check app scripts eval tests
pytest -v
python -m eval.eval_extraction
python -m eval.calibrate_rerank_threshold
python -m eval.eval_ablation --variants v1,v2,v3,v4,v41 --limit 40 --rpm 12 --resume
```

---

## 5. 目录结构与文档索引

```text
doc-intel-workbench/
├── app/                     # FastAPI 入口、配置中心、ORM/SQL 迁移、API 与 6 大领域服务
├── configs/                 # YAML 声明式清洗规则（mappings/）与版本化纯文本 Prompt（prompts/）
├── data/demo_corpus/        # 确定性生成的轻量演示 PDF 种子包（总计 ~17 KB）
├── deploy/                  # 2C2G Nginx SSE 防缓冲配置与一键 VPS 部署脚本（deploy-vps.sh）
├── docs/                    # 架构红线、各阶段规格、bad_cases.md、2C2G 部署手册与实测报告
├── eval/                    # 100 题分层评测集、30 题口语化 OOD 路由对抗集、阈值标定与 V1-V4.1 消融门禁脚本
├── frontend/                # 零构建纯原生 HTML/CSS/ES Module JS 工作台
├── scripts/                 # 演示语料幂等种子脚本、引用归因诊断脚本与退化扫描件脚本
├── tests/                   # 566 项单元测试、红队安全与并发竞态回归及真实 PG16+Chroma 集成测试
├── Dockerfile               # 多阶段非 root 精简生产镜像
└── docker-compose.yml       # 2C2G 内存限额编排（PG16 + 单 Worker App + Nginx）
```

- 真实素材验证台账（66 份 / 4,020 页，另保留 1 份未触碰手动演示素材）：[docs/reports/validation-ledger.md](docs/reports/validation-ledger.md)
- 最近四轮零污染实测报告：[test5 (v1.5.2)](docs/reports/v1.5.2-real-corpus-test5-validation-report.md) · [test6 (v1.5.3)](docs/reports/v1.5.3-real-corpus-test6-validation-report.md) · [test7 (v1.5.4)](docs/reports/v1.5.4-real-corpus-test7-validation-report.md) · [test8 (v1.5.5)](docs/reports/v1.5.5-real-corpus-test8-validation-report.md)
- 全局架构红线：[docs/00-project-rules.md](docs/00-project-rules.md)
- 真实工程排坑复盘录：[docs/bad_cases.md](docs/bad_cases.md)
- 2C2G 云服务器部署手册：[docs/deployment-2c2g.md](docs/deployment-2c2g.md)
- 百题分层与 V1–V4.1 消融实测报告：[docs/reports/m4-ablation-eval-report.md](docs/reports/m4-ablation-eval-report.md)
- v1.1 引用核验根因归因报告：[docs/reports/v1.1-citation-root-cause.md](docs/reports/v1.1-citation-root-cause.md)
- v1.1 真实公开三类文档端到端实测报告：[docs/reports/v1.1-real-corpus-e2e.md](docs/reports/v1.1-real-corpus-e2e.md)
- v1.2 141 页完整年报端到端压测报告：[docs/reports/v1.2-full-141p-e2e-stress-report.md](docs/reports/v1.2-full-141p-e2e-stress-report.md)
- v1.2 路由器 30 题口语化 OOD 对抗评测报告：[docs/reports/v1.2-router-ood-report.md](docs/reports/v1.2-router-ood-report.md)
- v1.5 36 题只读盲测口语集路由策略对照报告：[docs/reports/v1.5-router-blind-eval-report.md](docs/reports/v1.5-router-blind-eval-report.md)
- v1.5 真实扫描件多模态 OCR 端到端闭环实测报告：[docs/reports/v1.5-scanned-ocr-e2e-report.md](docs/reports/v1.5-scanned-ocr-e2e-report.md)

---

## 6. 架构权衡与已知局限（Known Limitations & Production Roadmap）

本项目刻意面向**单机 2 核 2G 轻量部署**做减法，不隐藏为低资源成本付出的架构权衡。以下诚实列出当前 5 项核心边界与对应的生产级演进路径：

| 维度 | 当前轻量实现与架构边界 | 为何在单机 2C2G 下如此取舍 | 生产级多实例演进路径 |
| :--- | :--- | :--- | :--- |
| **1. 检索与多副本扩展** | `--workers 1` + 进程内 `BM25MemoryIndex` + 本地嵌入式 `ChromaDB` | 单进程常驻内存 `< 350 MB`，彻底避免多 Worker 间人工复核热同步状态漂移，零额外检索引擎运维成本 | 多副本水平扩容时，将词法检索迁移至 PostgreSQL `pg_trgm` / `zhparser`（或独立 OpenSearch/Meilisearch），向量库切换为独立向量服务或 `pgvector` |
| **2. 后台解析与建索引队列** | FastAPI 进程内 `asyncio` 后台任务（`Semaphore` 限并发）+ **v1.3 原子回滚与启动崩溃自愈**（自动识别卡死在 `PARSING`/`EXTRACTING`/`INDEXING` 文档转 `FAILED` 并清除 Chroma 幽灵向量，支持 `/retry` 恢复） | 零中间件依赖，单容器即可完成上传、解析、抽取与分批建索引，并守住重启后的三方存储强一致底线 | 当前重启自愈需人工或客户端触发 `/retry` 重跑而非断点续传；生产高吞吐场景可平滑替换为 **Redis + ARQ / Celery** 持久化任务队列，支持自动退避重试与独立 Worker 弹性扩缩 |
| **3. 租户隔离与鉴权** | 单租户无鉴权（仅提供公网演示防刷 `DEMO_MODE` 单 IP 限流与 `DELETE` 403 保护） | 降低本地联调与作品演示门槛，专注文档解析、HITL 与跨源问答核心链路 | 接入 **JWT / OIDC + RBAC** 权限体系，为 PostgreSQL 全表（含 `query_traces`、`review_queue`）与向量元数据注入强制 `tenant_id` 隔离及 Row-Level Security |
| **4. 结构化台账 Schema** | 固定**合同台账 + 财务指标台账**双表 Schema + 声明式 YAML 清洗规则 | 强类型 `CHECK` / `UNIQUE` 约束确保 SQL 聚合稳定性与 100% 脏数据拦截，避免宽 JSONB 查询失控 | 演进为**可配置动态 Schema 注册表**（按文档类别管理字段元数据、YAML 清洗规则与动态生成受控只读 SQL 视图白名单） |
| **5. `tool_derived_numbers` 与 SQL 语义防错账边界** | **v1.5 已落地语义防错账第一层闭环**：新增 `v_approved_contracts` / `v_approved_financial_metrics`（含 `reporting_scope` 派生口径）只读视图、`UNAPPROVED_ROWS_MAY_BE_INCLUDED` / `MIXED_SCOPE_AGGREGATION` 确定性 AST 告警，并**禁止带告警 SQL 进入引用核验豁免池** | 在零 LLM 开销下消除未复核脏合同混入统计与合并/母公司/分部跨口径错加，同时保持 `tool_derived_numbers` 仅对干净台账与 `safe_calc` 数值豁免 | 若业务进一步扩展到多币种汇率换算或复杂自定义口径（如非标调整后 EBITDA），仍需依赖业务方提供的语义层/指标字典（Semantic Layer / Metric Registry）与人工复核 `sql_results` |

> 补充说明：
> - **大文档同主体 Rerank 漂移（v1.5.5 已解除多文档误杀耦合）**：针对 943 切片压测暴露的同主体库外题 Top-1 上漂至 `0.570–0.672` 现象，[hybrid_retriever.py](app/services/retrieval/hybrid_retriever.py) 对单文档大语料启用分布感知 Layer 1 门控（`bm25_chunks > 200`、Top-5 集中于单文档且 `margin < 0.08` 时短路拒答并记录 `FLAT_SCORE_DISTRIBUTION_LARGE_CORPUS`），而对跨多文档（`≥2` 份）或多指标自适应召回候选自动跳过该门控、交由 Layer 2 严格核证，避免误杀跨公司对比查询。
> - **零 LLM 规则路由上限（v1.5 盲测已量化）**：36 题只读盲测集实测显示，`router_borderline_policy="conservative_slow"` 已将零 LLM 规则路由的盲测准确率从 `72.2%` 提升至 `80.6%`（Slow Recall `50.0% → 66.7%`，灰区升级零误杀），但纯正则对一字之差口语隐喻仍有 6 例漏判上限，且偶发将少量灰区陷阱题（如 `L5-13`）推入慢路径；生产级若需 `> 90%` 未见口语召回，需将灰区或全量路由升级为轻量语义分类器。
> - **中度退化扫描件 OCR 边界（v1.5 真实 OCR 实测暴露）**：真实 Gemini 多模态 OCR 在密集多列财报中度退化页上会出现 LaTeX `\$...\$` 包裹、全角逗号与末位数字漂移（均被三层门控 `100%` 拦入复核队列避免错账），后续可在 OCR Prompt 与清洗层进一步降低人工复核工作量。
> - **`v1.5.2–v1.5.6` 演进状态与已知边界**：已落地 Chunk 级增量热同步、号段类 PII（银行账号/手机/座机/传真/分机号，按现行规格不对自然人姓名脱敏）输出脱敏、`YYYY-9M` 九个月会计期间支持、港股 IFRS 排除法视图（`010`）及仅按同坐标重叠触发的纯 `x0` 排序描边去重（零误伤正常中文叠词，且死守 `0.55` 引用模糊分下限、非 IFRS 经调整净利润不混入法定台账视图）；当前已知边界包括：**（1）复杂港股无框线表（`T7-04`）**——无竖线且行标签完全脱离网格的极端港股报表在换行防粘连与左列回收后仍可能残留局部错位，需依赖三层门控人工复核兜底；**（2）超长跨页宽表多城并发查表（`T7-08`）**——如 268 国/城跨 10 页差旅标准宽表同时查 4 城时，即使启用多子问自适应扩容（`top_k: 5→8`）与拆表复合子表头继承，单次检索窗口仍可能遗漏离散页（未召回项由 Layer 2 诚实声明证据缺失、零编造）。
