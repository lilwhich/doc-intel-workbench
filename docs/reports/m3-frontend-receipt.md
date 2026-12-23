# M3 前端工作台交付回执（`04b` 零构建原生工程工作台）

> **交付日期**：2026-12-23  
> **规格基线**：[00-project-rules.md](file:///C:/Users/l/doc-intel-workbench/docs/00-project-rules.md)、[04b-m3-frontend-brief.md](file:///C:/Users/l/doc-intel-workbench/docs/04b-m3-frontend-brief.md)  
> **范围红线**：零构建纯原生 HTML / CSS / ES Module JS 置于 `frontend/`，由 FastAPI 挂载在根路径 `/`，零 React/Vue/Tailwind 脚手架、零外部 CDN 链接、零第三方脚本执行。

---

## 1. 交付文件与功能闭环

| 文件路径 | 职责与核心实现 |
| :--- | :--- |
| [04b-m3-frontend-brief.md](file:///C:/Users/l/doc-intel-workbench/docs/04b-m3-frontend-brief.md) | 完整归档 `04b` 前端设计简报 |
| [index.html](file:///C:/Users/l/doc-intel-workbench/frontend/index.html) | 语义化三视图工作台骨架（跨源问答 / 人工复核 / 文档库），内联 SVG 图标与 data-URI favicon，零外链 |
| [styles.css](file:///C:/Users/l/doc-intel-workbench/frontend/css/styles.css) | 浅色精密桌面设计令牌（`:root` 中性灰阶 + 单一克制石板蓝 `#1d4ed8` + `1px` 分割线 + `tabular-nums` + `<= 200ms ease-out` 无弹跳动效 + `1440×900`/`1280×800` 无横向溢出 Grid） |
| [dom.js](file:///C:/Users/l/doc-intel-workbench/frontend/js/dom.js) | 受控 DOM 构建工具（`el()` / `clear()` / `textContent`），全站严防 XSS，零未转义 `innerHTML` |
| [api.js](file:///C:/Users/l/doc-intel-workbench/frontend/js/api.js) | 全部 `/api/v1/*` 封装 + `fetch` + `ReadableStream` + `TextDecoder({stream:true})` POST SSE 断行缓冲解析器与 `AbortController` 中断支持 |
| [bbox_viewer.js](file:///C:/Users/l/doc-intel-workbench/frontend/js/bbox_viewer.js) | 基于 `/api/v1/documents/{doc_id}/pages/{page_num}/image` 的归一化 `[0, 1]` `bbox` 绝对定位叠加器，结合 `ResizeObserver` + `window.resize` 保持任意视口零偏移 |
| [app.js](file:///C:/Users/l/doc-intel-workbench/frontend/js/app.js) | 4 大工作流控制器：文档上传/去重/轮询/重试/建索引/血缘审计/两步确认删除；`RAG \| Agent` 切换、预置示例问题、流式阶段进度、工具卡片、交互式 `[C#]` 核验态（通过蓝标 / 拦截灰标）、折叠 SQL 快照与 Layer 1/2 拒答条；`trace_id` 历史切换与全链路调试面板；左右对照人工复核台（`Resolve`/`Reject`、`422` 校验提示、热同步 `vector_synced` 状态） |
| [main.py](file:///C:/Users/l/doc-intel-workbench/app/main.py) | 挂载 `GET /`、`GET /static/{asset_path:path}`、`GET /favicon.ico`，内置 `ensure_path_within_dir` 目录穿越防御与显式 `.js`/`.css` MIME 映射（规避 Windows 注册表将 `.js` 识别为 `text/plain` 导致 ES Module 拒绝加载的暗坑） |
| [test_frontend_hosting.py](file:///C:/Users/l/doc-intel-workbench/tests/test_frontend_hosting.py) | 8 项自动化测试：根路径与静态资源 `200` 及 MIME 校验、5 类目录穿越与不存在文件拦截、零外链/零 `eval`/`new Function`/`innerHTML` 扫描、CSS 去 AI 味与 `<= 300ms` 动效时长扫描 |

---

## 2. 第三方视觉 Skills 只读查阅与冲突裁决报告（`04b` §2.3）

严格遵守只读安全红线（仅通过检索阅读规范文档，**零下载、零运行**任何第三方脚本或 CLI 命令）。以下为三件套中采纳的规范及**与本简报硬约束冲突而被裁决否决的原文片段**：

| 来源仓库 | 采纳的设计纪律 | 与 `04b` 硬约束冲突的原文片段 | 裁决结论 |
| :--- | :--- | :--- | :--- |
| **Hallmark** (`Nutlope/hallmark`) | 全量颜色/字体/圆角走 `:root` Design Tokens；任务驱动型桌面布局；零假数据；支持 `prefers-reduced-motion` | 要求执行 `scripts/theme.mjs`、`sloplint.mjs`、`npx skills add nutlope/hallmark -g` 及从 Wikimedia Commons 引入外部摄影图片 | **以 `04b` 为准否决**：禁止运行第三方脚本/CLI（§2.3），禁止引入任何外部 `http(s)://` 图片/资源（§3.2） |
| **Taste Skill** (`Leonxlnx/taste-skill`) | 严格禁用 AI 紫蓝渐变（"Lila Ban"）；中性灰阶（Zinc/Slate）+ 单一低饱和强调色；CSS Grid 替代脆弱 flex 算术；`100dvh` 视口稳定 | 要求使用 Tailwind 工具类（`grid grid-cols-1 md:grid-cols-3`, `min-h-[100dvh]`）、外部字体（*Geist*, *Outfit*, *Cabinet Grotesk*, *Satoshi*, *JetBrains Mono*）及运行 `gate.mjs` | **以 `04b` 为准否决**：零构建纯原生 HTML/CSS/ES Module JS，严禁 Tailwind/React 脚手架与外部字体 CDN（§2.1、§3.2），禁止执行外部脚本（§2.3） |
| **Jakub's Skills** (`jakubkrehel/skills` — `better-typography`) | 数据/延迟/Token/表格全局 `tabular-nums`；标题 `text-wrap: balance`；正文 `text-wrap: pretty`；`-webkit-font-smoothing: antialiased`；徽章 `white-space: nowrap` | 提供 `npx skills add jakubkrehel/skills` CLI 安装指令 | **以 `04b` 为准否决**：仅采纳微排版规则，不执行第三方 CLI（§2.3） |

---

## 3. 源码安全扫描与后端全量回归验收

1. **源码安全与规范扫描（自动化门禁已固化于 [test_frontend_hosting.py](file:///C:/Users/l/doc-intel-workbench/tests/test_frontend_hosting.py)）**：
   - `frontend/` 全文件外部 `http(s)://` 资源引用：**`0`**（仅保留内联 SVG 规范命名空间 `http://www.w3.org/2000/svg`）；
   - `eval(` / `new Function(` / `innerHTML =` / `outerHTML =`：**`0`**；
   - `backdrop-filter` / `cursor-glow` / `linear-gradient`：**`0`**；
   - CSS 过渡时长：全部为 `140ms` / `200ms`（严格 `<= 300ms`），缓动 `ease-out`，零弹跳；
   - 5 类目录穿越路径（`/static/../.env`、`/static/..%2f.env`、`/static/css/../../app/config.py`、`/static/..\pyproject.toml` 等）：**100% 拦截**。
2. **静态检查与全量 `pytest`**：
   - `.\.venv\Scripts\ruff.exe check app scripts eval tests` → **All checks passed!（0 错误）**
   - `.\.venv\Scripts\pytest.exe -v` → **278 passed in 40.81s（0 失败，0 警告）**（原有 270 项零回归 + 新增 8 项前端托管与安全测试，补丁 `[hidden]` 修复后复跑 `test_frontend_hosting.py` 8/8 通过）。

---

## 4. 真实浏览器端到端走查与截图实证

使用本地 Uvicorn 服务（`http://127.0.0.1:8014/`，接入已入库《黑芝麻年报-精华版11页.pdf》+ 1 条真实 `P11 bbox` `OPEN` 复核项）通过真实内置浏览器完成全流程交互验证与截图（截图保存于已被 `.gitignore` 排除的 `tmp_debug/` 目录）：

| 核心视图 | 测试分辨率 | 浏览器控制台错误 | 网络 404 / 失败 | 横向溢出 | 核心实测现象与截图路径 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **1. 跨源问答 + 工具卡片 + 原页 `bbox` 高亮** | `1440×900` | **0** | **0**（20/20 `200 OK`） | **无** | 一键运行预置 `AGENT` 跨源问句，完整流式展示 4 张工具卡（`sql_query` 3行 `20ms`、`safe_calc` `72.76%` & `28.38%`、`doc_search` 5片段）、`HYBRID_AGENT` 路由徽章、已核验 `[C2]`/`[C3]` 蓝标与未通过 `[C1]` 灰标；点击 `[C2] P11` 后右侧像素级框选高亮第 11 页分部营收表。<br>截图：[view1_chat_bbox_1440x900.png](file:///C:/Users/l/doc-intel-workbench/tmp_debug/view1_chat_bbox_1440x900.png) |
| **2. 全链路 `trace_id` 调试面板** | `1440×900` | **0** | **0** | **无** | 切换「Trace 调试」完整展示 `trace_id=324da426...`、4 项 KPI（`27.67s`、`15554 tokens`、最高 Rerank `0.9416`、`4 步 · 无熔断`）、`retrieval_debug` 5 条候选 Dense/BM25/RRF/Rerank 表、`sql_debug` Attempt #1 + 2 次计算结果及 `citation_debug`（`2通/1拦`，句级 `7通/1拦`）。<br>截图：[view2_trace_debugger_1440x900.png](file:///C:/Users/l/doc-intel-workbench/tmp_debug/view2_trace_debugger_1440x900.png) |
| **3. 左右对照人工复核台 + 文档库 + 响应式复测** | `1280×800` & `1440×900` | **0** | **0**（28/28 `200 OK`） | **无** | `1280×800` 下验证问答页、复核台、文档库均无页面级横向溢出；由 `1280×800` 缩放至 `1440×900` 后 `ResizeObserver` 自动将中栏 PDF `bbox`（`452.70×61.21`）像素级重对齐到缩放后的 P11 原图（`559×791.16`），右侧完整展示 `TIER1_RULE` 告警、`raw_value`/`extracted_value` 对比、`Resolve`/`Reject` 表单、台账快照与规则管道血缘表。<br>截图：[view3_review_split_1440x900.png](file:///C:/Users/l/doc-intel-workbench/tmp_debug/view3_review_split_1440x900.png) |

> **截图肉眼自检顺手修复**：在检查 View 1 截图时发现 `.btn { display: inline-flex; }` 覆盖了 HTML 原生 `[hidden]` 属性，导致空闲态仍显示红色「中断」按钮；已立即在 [styles.css](file:///C:/Users/l/doc-intel-workbench/frontend/css/styles.css#L66-L68) 补充 `[hidden] { display: none !important; }` 并在浏览器重载复测确认空闲态 `#btn-stop-stream` 彻底隐藏（`isVisible() === false`）。
