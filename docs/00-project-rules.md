# 00 — 项目全局架构规范与工程红线（Project Rules）

> 本文档为最高优先级工程约束。所有模块的编码、重构、测试与前端实现均须严格遵守本规范；若单模块需求与本文档冲突，先确认再修改，禁止擅自突破红线。

---

## 1. 项目定位与核心闭环

本项目是一个面向企业合同、制度与财务报表的**文档解析、清洗复核与智能问答工作台**。系统围绕**双轨入库 + 受控检索与工具调用 + 人工复核闭环**展开：

1. **非结构化轨**：多格式解析（含扫描件 OCR 与复杂表格还原） → 结构感知切分 → Chroma 向量索引 + BM25 词法索引 → 混合检索、重排、双层拒答与确定性引用溯源。
2. **结构化轨**：LLM 结构化字段抽取 → 声明式字段映射与清洗（保留清洗血缘） → 三层置信度门控 → 高置信度直入 PostgreSQL 业务台账，低置信度进入人工复核队列 → 复核修正后写审计日志并热同步回向量库。
3. **跨源 Agent 层**：基于原生 Function Calling 的受控循环，串联只读 Text-to-SQL、安全计算器与混合文档检索，支持“查台账 + 对照制度”的跨源联合推理。

---

## 2. 技术栈白名单与绝对禁用清单

### 2.1 锁定技术栈
- **后端框架**：Python 3.11+、FastAPI、Pydantic v2、Uvicorn
- **关系数据库**：PostgreSQL 16 + SQLAlchemy 2.0（异步 `asyncpg`）
- **检索与索引**：ChromaDB（本地持久化）、`rank_bm25` + `jieba`
- **文档与文本处理**：`PyMuPDF (fitz)`、`pdfplumber`、`python-docx`、`openpyxl`、`rapidfuzz`、`cn2an`
- **SQL 安全解析**：`sqlglot`
- **模型调用（全走 API，严禁在本地 CPU 加载重型重排或大模型）**：
  - 生成与多模态扫描件 OCR：Gemini API（默认 `gemini-3.5-flash-lite`）
  - 中文 Embedding：协议解耦的 OpenAI 兼容外部 API，支持 `text-embedding-v4`（阿里云百炼）/ `BAAI/bge-m3` 等配置切换
  - 重排模型：协议解耦的外部 Rerank API，支持 `qwen3-rerank`（阿里云百炼 `/compatible-api/v1/reranks`）/ `BAAI/bge-reranker-v2-m3` 等配置切换
- **前端**：纯原生 HTML / CSS / JavaScript + 本地托管的 PDF.js（零构建工具、零外部 CDN 链接）
- **测试与质量**：`pytest`、`pytest-asyncio`、`httpx`、`ruff`

### 2.2 绝对禁用清单（严禁引入）
- **禁止**引入 `LangChain`、`LlamaIndex`、`CrewAI`、`AutoGen`、`LangGraph` 等高阶黑盒编排框架。所有检索融合、重排、引用核验与 Agent 工具循环必须手写透明封装。
- **禁止**使用 Python `eval()` / `exec()` 执行模型生成的表达式或代码。
- **禁止**在前端引入 React/Vue 构建脚手架、Tailwind CDN、在线 Google Fonts 或任何外部静态资源链接。
- **禁止**设计登录注册、多租户 RBAC、公网搜索工具、GraphRAG 或模型微调模块。

---

## 3. 仓库目录约定

所有代码与配置必须严格落位到以下目录，禁止随意在根目录堆放零散脚本：

```text
doc-intel-workbench/
├── app/
│   ├── main.py                  # FastAPI 入口、生命周期、统一异常映射
│   ├── config.py                # Pydantic Settings 配置中心（禁止散落 os.getenv）
│   ├── api/                     # 路由层：仅做参数校验、调用 service、组装响应
│   ├── db/                      # 数据库连接池、ORM 模型、SQL 迁移文件
│   ├── schemas/                 # Pydantic v2 请求/响应/LLM 输出强契约
│   └── services/
│       ├── ingestion/           # 文档解析、OCR 路由、切分、异步入库状态机
│       ├── extraction/          # LLM 客户端封装与字段抽取编排
│       ├── cleaning/            # 声明式映射、纯函数清洗器、血缘与三层门控
│       ├── retrieval/           # 混合检索、RRF、Rerank、拒答门控、引用核验
│       ├── agent/               # 原生 Function Calling 受控循环、SQL 护栏、AST 计算器
│       └── review/              # 人工复核事务回写、审计记录与向量热同步
├── configs/
│   ├── mappings/                # YAML 字段映射与业务清洗规则
│   └── prompts/                 # 版本化纯文本 Prompt 模板（如 extract_contract_v1.txt）
├── docs/                        # 本系列架构与里程碑规格文档
├── eval/                        # 评测数据集、消融脚本、阈值标定与回归门禁
├── frontend/                    # 零构建依赖的静态工作台页面与本地静态资产
├── scripts/                     # 扫描件退化样本生成、预置数据导入等工具脚本
├── tests/                       # pytest 单元测试、护栏测试、API 契约测试与 fixtures
├── docker-compose.yml
├── pyproject.toml
└── .env.example
```
