# 04b — M3 前端工作台设计简报（Frontend Dispatch Brief）

> **设计纪律**：本简报只定义产品目标、视觉/交互参考链接、硬约束与接口速查，具体版面构图与视觉细节留给实现方发挥；**不要去阅读前面后端阶段的设计 MD（如 `01`–`04`）来决定 UI 样式**，以免视觉判断被污染（如需核对接口精确 JSON 字段名，直接查看 `app/schemas/` 与 `app/api/` 源码即可）。

---

## 1. 产品目标（Goals）

为企业文档解析、清洗复核与跨源智能问答系统构建一套**高信息密度、精密桌面工具感**的单页工程工作台，存放于 `frontend/` 并由 FastAPI 挂载在根路径 `/`，打通以下 4 个核心工作流：

1. **文档库与入库状态管理**：
   - 上传 PDF / Word / Excel 并选择 `doc_category`（`contract` / `policy` / `financial_report` / `other`），展示异步状态机（`PENDING` / `PARSING` / `PARSED` / `EXTRACTING` / `NEEDS_REVIEW` / `EXTRACTED` / `INDEXED` / `FAILED`）；
   - 支持状态/类别筛选、重试（`FAILED`）、触发/重建索引（`EXTRACTED`/`INDEXED`）、查看清洗血缘日志与原子删除；
   - 提供若干**一键点击的预置示例问题**（覆盖纯文档溯源、跨源台账+计算+制度、库外/陷阱拒答），方便零门槛演示体验。
2. **跨源流式问答与原页坐标高亮**：
   - 支持 `RAG | Agent` 模式切换（`mode="rag"` / `"agent"`）及可选文档范围过滤；
   - 通过 `fetch` + `ReadableStream` 消费 `POST /api/v1/chat/stream` 的 SSE 事件流（妥善处理分片断行缓冲与中断请求），实时展示：
     - 阶段进度（`planning` / `tool_calling` / `retrieving` / `reranking` / `generating` / `verifying`）；
     - Agent 工具调用卡片（工具名、SQL 预览、返回行数、计算结果、是否被护栏拦截 `blocked_by_guard`）；
     - 流式文本增量 `delta`；
   - 流尾收到 `citations` 后：仅将 `verified=true` 的 `[C#]` 角标点亮为可点击交互态，未通过核验的角标置灰并可查看 `drop_reason`；点击已核验角标后展示来源 PDF 原页图片（`/api/v1/documents/{doc_id}/pages/{page_num}/image`）并按归一化 `[0, 1]` `bbox` 在页面图像上叠加半透明定位高亮框；
   - 对含数据库查询的回答，以紧凑可折叠表格展示 `sql_results` 快照；对拒答回答清晰标注拒答层级（Layer 1 / Layer 2）。
3. **可折叠的全链路 `trace_id` 调试面板**：
   - 支持一键展开当前问答 Trace 及切换查看历史 Trace 列表，结构化展示 `route_type`、端到端耗时 / TTFT / Token 统计、Dense/BM25/RRF/Rerank 分数明细、`sql_attempts`（含报错自修复与护栏拦截记录）及引用核验明细。
4. **左右对照人工复核工作台（Human-in-the-Loop）**：
   - 展示 `review_queue` 列表（支持按 `status` 与 `trigger_tier` 筛选）；
   - 选中复核项后进入左右对照视图：一侧加载来源 PDF 原页图片并以 `evidence_bbox` 框选高亮定位来源区域；另一侧展示原始值、触发告警层级与原因、`fuzzy_score` / `ocr_score`、字段清洗血缘，以及人工修正提交表单（调用 `resolve` 或 `reject`，遇到 `422` 校验错误时清晰提示失败原因，提交成功后实时刷新状态与热同步结果 `vector_synced`）。

---

## 2. 视觉参考、组件参考与 Skills 选用

**禁止凭空按“高级感”发挥**，请直接结合下列具体链接锚定结构纪律、组件交互反馈与微排版质感：

### 2.1 设计参考与组件交互参考链接
> **技术适配约束**：本项目前端为**零构建纯原生 HTML / CSS / ES Module JS**，下列 React 组件库仅作**交互结构、折叠/切换节奏与微排版参考**，**严禁**引入 React / Next.js / Tailwind 脚手架或安装其 npm 包。

- **设计参考首选**：Refero（`https://refero.design`）—— 参考高密度 B 端工程控制台、左右对照审阅台与右侧检查器层级；必要时可参考 `pen.dev` 的画布结构思路先理清骨架再写代码。
- **组件交互参考**：
  - Motion Primitives（`https://motion-primitives.com`）—— 克制的 Disclosure / 折叠调试面板与抽屉过渡；
  - Cult UI（`https://cult-ui.com`）—— 分段模式切换器（`RAG | Agent`）、紧凑工作台 Tab 与工具调用轨迹卡片；
  - Animate UI（`https://animate-ui.com`）—— 克制的状态徽章与列表微反馈；
  - Libraries.dev（`https://libraries.dev`）—— 组件交互结构索引。

### 2.2 视觉质感 GitHub Skills（严格仅选用以下 3 个去 AI 味三件套）
1. **Hallmark**：`https://github.com/Nutlope/hallmark`（去 AI 味、结构纪律）
2. **Taste Skill**：`https://github.com/Leonxlnx/taste-skill`（构图质感与留白层次）
3. **Jakub's Skills**：`https://github.com/jakubkrehel/skills`（微排版细节、数字对齐与表格可读性）

### 2.3 第三方仓库安全红线与冲突裁决（强制执行）
- **只读安全红线**：对上述第三方 GitHub 仓库**仅允许阅读其中的设计文档/规范文本**，**绝对禁止下载执行或运行**仓库里的任何脚本、安装器或 CLI 命令（防范供应链投毒风险）。
- **冲突裁决规则**：若第三方仓库文档中的任何要求（如要求使用 React、Tailwind、暗色主题、外部字体 CDN 等）与本简报硬约束冲突，**一律以本简报为准，并在最终交付回执中原文报告冲突片段**。

---

## 3. 硬约束（Hard Constraints）

### 3.1 审美与动效硬约束
- **浅色精密工程基调**：中性灰阶层级 + **单一克制强调色** + `1px` 细分割线 + 清晰排版层级与等宽数字对齐（`tabular-nums`），参考 Linear / Frigate 精密工作台方向。
- **零 AI 味套路**：严禁霓虹光效、紫色渐变、玻璃拟态（`backdrop-filter`）、厚重投影、超大圆角卡片；工作区卡片严禁使用 `cursor-glow`。
- **克制动效纪律**：所有过渡/展开动画单次时长严格 **`<= 300ms`**、使用 **`ease-out`** 缓动、**零弹跳**（no bounce/spring overshoot）。

### 3.2 工程与安全硬约束
- **零构建 & 零外部静态链接**：纯原生 HTML / CSS / JS 置于 `frontend/`，由 FastAPI 在 `/` 托管 `frontend/index.html` 与静态资源（不得影响 `/api/v1/*`、`/health`、`/docs`）。页面内**禁止任何外部 `http(s)://` CSS/JS/字体/图标 CDN 链接**，全部图标采用简洁内联 SVG，字体采用系统无衬线 + 等宽字体栈。
- **坐标精准叠加**：原页高亮基于后端已像素级对齐的 `/api/v1/documents/{doc_id}/pages/{page_num}/image` PNG 图片，使用归一化 `[0, 1]` `bbox` 乘以图片实际渲染尺寸进行绝对定位叠加，并监听 `ResizeObserver` / 窗口缩放保持任意视口不偏移。
- **严防 XSS**：所有文档原文、LLM 输出、SQL 查询结果与异常报错信息，**严禁未经 HTML 转义直接写入 `innerHTML`**；统一使用 DOM API / `textContent` 或严格转义后的受控渲染；严禁 `eval()` / `new Function()`。

---

## 4. 后端 API 速查（无需改动核心业务逻辑）

- **文档**：`POST /api/v1/documents/upload`、`GET /api/v1/documents`、`GET /api/v1/documents/{doc_id}`、`GET /api/v1/documents/{doc_id}/chunks`、`GET /api/v1/documents/{doc_id}/pages/{page_num}/image`、`POST /api/v1/documents/{doc_id}/retry`、`POST /api/v1/documents/{doc_id}/index`、`DELETE /api/v1/documents/{doc_id}`、`GET /api/v1/documents/{doc_id}/lineage`、`GET /api/v1/documents/{doc_id}/audits`
- **问答**：`POST /api/v1/chat/stream`（POST SSE：`stage` → `tool_call`* → `delta`* → `stage(verifying)` → `citations` → `trace` → `done`，异常走 `error`）、`POST /api/v1/chat`
- **Trace**：`GET /api/v1/traces`、`GET /api/v1/traces/{trace_id}`
- **复核**：`GET /api/v1/reviews`、`GET /api/v1/reviews/{review_id}`、`POST /api/v1/reviews/{review_id}/resolve`、`POST /api/v1/reviews/{review_id}/reject`

---

## 5. 验收红线

1. **源码安全与规范扫描**：`frontend/` 下零外部 `http(s)://` 资源引用、零 `eval`/`new Function`、零未转义裸 `innerHTML` 漏洞、零紫色渐变/毛玻璃/霓虹光效/`>300ms` 弹跳动效。
2. **后端静态托管与全量回归**：
   - 新增前端挂载与安全测试（验证 `GET /` 返回 `200 text/html`、静态资源 `200`、目录穿越拦截、前端零外链与零禁用词扫描）；
   - `ruff check app scripts eval tests` 0 错误；全量 `pytest -v`（原有 270 项 + 新增测试）100% 通过、0 警告。
3. **真实浏览器端到端走查与截图**：
   - 启动本地 FastAPI 服务，用真实浏览器或无头浏览器在 `1440×900` 与 `1280×800` 分辨率下实测并保存截图至 `tmp_debug/`（不提交进 git）：
     1. 跨源问答（含工具调用卡片 + 点击已核验 `[C#]` 角标展示 PDF 原页 `bbox` 高亮）；
     2. 展开 `trace_id` 调试面板（含检索/Rerank/SQL 明细）；
     3. 左右对照人工复核台（左侧原页高亮 + 右侧表单与血缘）；
   - 核验 0 Console Error、0 网络 404、无横向滚动溢出与布局错位。
