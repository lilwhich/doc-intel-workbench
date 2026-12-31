from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """集中式配置中心；业务代码禁止散落 os.getenv。"""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # 应用基础配置
    app_name: str = "doc-intel-workbench"
    app_env: str = "development"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    debug: bool = False

    # PostgreSQL 16
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    postgres_db: str = "doc_intel"
    postgres_user: str = "postgres"
    postgres_password: str = "postgres"
    database_url: str | None = None
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)

    # 本地持久化与文件存储
    chroma_persist_dir: Path = PROJECT_ROOT / "data" / "chroma"
    upload_dir: Path = PROJECT_ROOT / "data" / "uploads"
    max_upload_size_bytes: int = Field(default=30 * 1024 * 1024, gt=0)

    # 入库并发与解析切分参数
    ingestion_max_concurrency: int = Field(default=2, ge=1, le=16)
    pdf_scanned_char_threshold: int = Field(default=30, ge=0)
    pdf_scanned_image_coverage_threshold: float = Field(default=0.35, ge=0.0, le=1.0)
    pdf_render_dpi: int = Field(default=150, ge=72, le=300)

    # OCR 路由参数
    ocr_provider: str = "stub"  # stub | gemini | rapidocr
    ocr_timeout_seconds: float = Field(default=30.0, gt=0)
    ocr_max_retries: int = Field(default=2, ge=0, le=5)
    ocr_max_concurrency: int = Field(default=3, ge=1, le=8)

    # 结构感知切分参数
    chunk_target_min_chars: int = Field(default=400, ge=50)
    chunk_target_max_chars: int = Field(default=650, ge=100)
    chunk_overlap_chars: int = Field(default=80, ge=0)
    chunk_table_max_chars: int = Field(default=1200, ge=100)

    # Excel 防内存爆炸保护
    excel_max_rows_per_sheet: int = Field(default=2000, ge=1)
    excel_max_cols_per_sheet: int = Field(default=100, ge=1)

    # 模型 API 配置（全走外部 API，严禁在本地加载重型模型）
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_base_url: str = "https://generativelanguage.googleapis.com"
    llm_timeout_seconds: float = Field(default=60.0, gt=0)
    llm_max_retries: int = Field(default=3, ge=0, le=5)
    llm_retry_base_delay_seconds: float = Field(default=0.5, ge=0)

    # 结构化抽取与清洗复核配置
    extraction_enabled: bool = True
    extraction_max_input_chars: int = Field(default=24000, ge=1000)
    extraction_force_dual_sample: bool = False
    contract_prompt_file: str = "extract_contract_v1.txt"
    contract_dual_sample_prompt_file: str = "extract_contract_dual_v1.txt"
    report_prompt_file: str = "extract_report_v1.txt"
    report_dual_sample_prompt_file: str = "extract_report_dual_v1.txt"
    contract_rules_file: str = "contract_rules.yaml"
    report_rules_file: str = "report_rules.yaml"

    embedding_api_base_url: str = Field(
        default="",
        validation_alias=AliasChoices(
            "EMBEDDING_BASE_URL",
            "EMBEDDING_API_BASE_URL",
            "embedding_api_base_url",
        ),
    )
    embedding_api_key: str = ""
    embedding_model: str = "BAAI/bge-m3"
    embedding_batch_size: int = Field(default=10, ge=1, le=128)
    embedding_timeout_seconds: float = Field(default=30.0, gt=0)

    rerank_api_base_url: str = Field(
        default="",
        validation_alias=AliasChoices(
            "RERANK_BASE_URL",
            "RERANK_API_BASE_URL",
            "rerank_api_base_url",
        ),
    )
    rerank_api_key: str = ""
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    rerank_timeout_seconds: float = Field(default=30.0, gt=0)

    # M2 双路混合检索、重排、拒答与引用核验配置
    chroma_collection_name: str = "doc_intel_chunks"
    retrieval_max_retries: int = Field(default=2, ge=0, le=5)
    retrieval_retry_base_delay_seconds: float = Field(default=0.5, ge=0)
    rag_dense_top_k: int = Field(default=15, ge=1, le=100)
    rag_bm25_top_k: int = Field(default=15, ge=1, le=100)
    rag_rrf_k: int = Field(default=60, ge=1)
    rag_rrf_top_m: int = Field(default=15, ge=1, le=100)
    rag_rerank_top_k: int = Field(default=5, ge=1, le=20)
    rag_adaptive_recall_enabled: bool = True
    rag_adaptive_pool_threshold: int = Field(default=200, ge=1)
    rag_adaptive_expanded_top_k: int = Field(default=8, ge=1, le=20)
    rag_min_rerank_score: float = Field(default=0.55, ge=0.0, le=1.0)
    rag_flat_gate_corpus_threshold: int = Field(default=200, ge=1)
    rag_flat_gate_upper_score: float = Field(default=0.72, ge=0.0, le=1.0)
    rag_flat_gate_min_margin: float = Field(default=0.08, ge=0.0, le=1.0)
    rag_min_citation_fuzzy: float = Field(default=0.55, ge=0.0, le=1.0)
    rag_answer_prompt_file: str = "rag_answer_v1.txt"
    rag_auto_index_on_extract: bool = True
    rag_context_expansion_max_chars: int = Field(default=2500, ge=0, le=20000)
    pii_masking_enabled: bool = True
    router_borderline_policy: Literal["conservative_slow", "fast"] = "conservative_slow"

    # v1.1 公网演示防刷护栏（默认关闭，开启后启用单 IP 内存滑动窗口限流与删除保护）
    demo_mode: bool = False
    demo_chat_rpm_per_ip: int = Field(default=6, ge=1)
    demo_chat_daily_per_ip: int = Field(default=40, ge=1)
    demo_upload_daily_per_ip: int = Field(default=5, ge=1)
    demo_page_image_rpm_per_ip: int = Field(default=30, ge=1)
    trust_proxy_headers: bool = False

    # M3 受控跨源 Agent、SQL AST 护栏与 AST 计算器配置
    sql_guard_max_rows: int = Field(default=50, ge=1, le=500)
    sql_statement_timeout_ms: int = Field(default=3000, ge=100, le=30000)
    sql_max_self_corrections: int = Field(default=2, ge=0, le=5)
    sql_readonly_role: str = "doc_intel_sql_ro"
    calc_max_expr_length: int = Field(default=256, ge=16, le=2048)
    calc_max_ast_depth: int = Field(default=20, ge=4, le=100)
    calc_max_exponent: int = Field(default=100, ge=1, le=1000)
    agent_max_steps: int = Field(default=6, ge=1, le=12)
    agent_max_total_tokens: int = Field(default=40000, ge=1000, le=200000)
    agent_timeout_seconds: float = Field(default=45.0, gt=0)
    agent_system_prompt_file: str = "agent_system_v1.txt"
    sql_schema_context_file: str = "sql_schema_context_v1.txt"

    @property
    def effective_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def resolved_upload_dir(self) -> Path:
        if self.upload_dir.is_absolute():
            return self.upload_dir
        return (PROJECT_ROOT / self.upload_dir).resolve()

    @property
    def resolved_chroma_dir(self) -> Path:
        if self.chroma_persist_dir.is_absolute():
            return self.chroma_persist_dir
        return (PROJECT_ROOT / self.chroma_persist_dir).resolve()

    @property
    def project_root(self) -> Path:
        return PROJECT_ROOT

    @property
    def migrations_dir(self) -> Path:
        return PROJECT_ROOT / "app" / "db" / "migrations"

    @property
    def mappings_dir(self) -> Path:
        return PROJECT_ROOT / "configs" / "mappings"

    @property
    def prompts_dir(self) -> Path:
        return PROJECT_ROOT / "configs" / "prompts"

    @property
    def frontend_dir(self) -> Path:
        return PROJECT_ROOT / "frontend"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
