from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, select, text

from app.api.documents import router as documents_router
from app.api.routes_chat import router as chat_router
from app.api.routes_review import router as review_router
from app.api.routes_traces import router as traces_router
from app.config import Settings, get_settings
from app.db.models import Document
from app.db.session import DatabaseManager, get_db_manager, set_db_manager
from app.errors import AppError, NotFoundError
from app.services.agent.llm_tools_client import (
    GeminiToolCallingClient,
    ToolCallingProvider,
)
from app.services.agent.runner import AgentRunner
from app.services.extraction.llm_client import StructuredLLMClient
from app.services.extraction.pipeline import ExtractionPipeline
from app.services.ingestion.file_validator import ensure_path_within_dir
from app.services.ingestion.ocr_router import OCRProvider
from app.services.ingestion.pipeline import IngestionPipeline
from app.services.retrieval.citation_verifier import CitationVerifier
from app.services.retrieval.clients import (
    ChatGenerationProvider,
    EmbeddingProvider,
    GeminiChatClient,
    HTTPRerankClient,
    OpenAIEmbeddingClient,
    RerankProvider,
)
from app.services.retrieval.hybrid_retriever import HybridRetriever
from app.services.retrieval.index_manager import IndexManager
from app.services.retrieval.rag_service import RAGService
from app.services.review.service import PostReviewSyncHook, ReviewService

logger = logging.getLogger(__name__)


def create_app(
    *,
    settings: Settings | None = None,
    db_manager: DatabaseManager | None = None,
    ocr_provider: OCRProvider | None = None,
    llm_client: StructuredLLMClient | None = None,
    enable_extraction: bool | None = None,
    post_review_sync_hook: PostReviewSyncHook | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    rerank_provider: RerankProvider | None = None,
    chat_client: ChatGenerationProvider | None = None,
    tool_client: ToolCallingProvider | None = None,
    enable_indexing: bool | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    manager = db_manager or DatabaseManager(cfg)

    def _build_services() -> dict[str, object]:
        eff_embedding = embedding_provider or OpenAIEmbeddingClient.from_settings(cfg)
        eff_rerank = rerank_provider or HTTPRerankClient.from_settings(cfg)
        eff_chat = chat_client or GeminiChatClient.from_settings(cfg)
        eff_tool_client = tool_client or GeminiToolCallingClient.from_settings(cfg)

        index_manager = IndexManager(
            session_factory=manager.session_factory,
            settings=cfg,
            embedding_provider=eff_embedding,
        )
        hybrid_retriever = HybridRetriever(
            index_manager=index_manager,
            embedding_provider=eff_embedding,
            rerank_provider=eff_rerank,
            settings=cfg,
        )
        citation_verifier = CitationVerifier(min_fuzzy_score=cfg.rag_min_citation_fuzzy)
        rag_service = RAGService(
            session_factory=manager.session_factory,
            retriever=hybrid_retriever,
            chat_client=eff_chat,
            settings=cfg,
            citation_verifier=citation_verifier,
        )
        agent_runner = AgentRunner(
            session_factory=manager.session_factory,
            retriever=hybrid_retriever,
            tool_client=eff_tool_client,
            settings=cfg,
            citation_verifier=citation_verifier,
        )

        should_index = (
            enable_indexing
            if enable_indexing is not None
            else (
                embedding_provider is not None
                or (
                    cfg.rag_auto_index_on_extract
                    and bool(cfg.embedding_api_base_url.strip())
                    and bool(cfg.embedding_api_key.strip())
                )
            )
        )

        should_extract = (
            enable_extraction
            if enable_extraction is not None
            else (
                llm_client is not None
                or (cfg.extraction_enabled and bool(cfg.gemini_api_key.strip()))
            )
        )
        extraction_pipeline: ExtractionPipeline | None = None
        post_parse_hook = None
        if should_extract:
            extraction_pipeline = ExtractionPipeline(
                session_factory=manager.session_factory,
                settings=cfg,
                llm_client=llm_client,
                post_extract_hook=(
                    index_manager.auto_index_after_extract if should_index else None
                ),
            )
            post_parse_hook = extraction_pipeline.process_document

        ingestion_pipeline = IngestionPipeline(
            session_factory=manager.session_factory,
            settings=cfg,
            ocr_provider=ocr_provider,
            post_parse_hook=post_parse_hook,
        )
        effective_review_hook = post_review_sync_hook
        if effective_review_hook is None and should_index:
            effective_review_hook = index_manager.sync_after_review

        review_service = ReviewService(
            settings=cfg,
            post_review_sync_hook=effective_review_hook,
        )
        return {
            "ingestion_pipeline": ingestion_pipeline,
            "extraction_pipeline": extraction_pipeline,
            "review_service": review_service,
            "index_manager": index_manager,
            "hybrid_retriever": hybrid_retriever,
            "rag_service": rag_service,
            "agent_runner": agent_runner,
        }

    def _attach_state(target_app: FastAPI, services: dict[str, object]) -> None:
        target_app.state.settings = cfg
        target_app.state.db_manager = manager
        for key, val in services.items():
            setattr(target_app.state, key, val)

    services = _build_services()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg.resolved_chroma_dir.mkdir(parents=True, exist_ok=True)
        cfg.resolved_upload_dir.mkdir(parents=True, exist_ok=True)
        set_db_manager(manager)
        idx_mgr: IndexManager = app.state.index_manager
        app.state.last_reconciliation = await idx_mgr.reconcile_on_startup()
        yield
        await manager.dispose()

    app = FastAPI(
        title=cfg.app_name,
        version="1.5.0",
        debug=cfg.debug,
        lifespan=lifespan,
    )

    # 仅构造一次服务并挂载到 app.state，避免模块加载与 lifespan 启动重复初始化
    _attach_state(app, services)
    if db_manager is not None:
        set_db_manager(manager)

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "请求参数校验失败",
                    "details": jsonable_encoder(exc.errors()),
                }
            },
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.exception(
            "Unhandled exception on %s %s",
            request.method,
            request.url.path,
            exc_info=exc,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": {
                    "code": "INTERNAL_SERVER_ERROR",
                    "message": "服务器内部错误",
                    "details": None,
                }
            },
        )

    @app.get("/health", tags=["system"])
    async def health(request: Request) -> JSONResponse:
        idx_mgr: IndexManager | None = getattr(request.app.state, "index_manager", None)
        bm25_chunks = await idx_mgr.bm25_index.count() if idx_mgr is not None else 0
        db_ok = False
        indexed_docs = 0

        try:
            async with manager.session_factory() as session:
                await session.execute(text("SELECT 1"))
                indexed_docs = int(
                    (
                        await session.execute(
                            select(func.count(Document.id)).where(Document.status == "INDEXED")
                        )
                    ).scalar_one()
                )
            db_ok = True
        except Exception:
            logger.exception("Health check database probe failed")
            db_ok = False

        payload = {
            "status": "ok" if db_ok else "degraded",
            "app": cfg.app_name,
            "db_ok": db_ok,
            "indexed_docs": indexed_docs,
            "bm25_chunks": bm25_chunks,
        }
        return JSONResponse(
            status_code=status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload,
        )

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    _static_mime_map: dict[str, str] = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".json": "application/json; charset=utf-8",
    }

    @app.get("/", include_in_schema=False)
    async def serve_frontend_index() -> FileResponse:
        index_path = (cfg.frontend_dir / "index.html").resolve()
        if not index_path.is_file():
            raise NotFoundError("前端入口文件不存在")
        return FileResponse(index_path, media_type="text/html; charset=utf-8")

    @app.get("/static/{asset_path:path}", include_in_schema=False)
    async def serve_frontend_asset(asset_path: str) -> FileResponse:
        if not asset_path or "\x00" in asset_path or "\\" in asset_path or ".." in asset_path:
            raise NotFoundError("非法的静态资源路径")
        frontend_root = cfg.frontend_dir.resolve()
        candidate = ensure_path_within_dir(frontend_root / Path(asset_path), frontend_root)
        if not candidate.is_file():
            raise NotFoundError("静态资源不存在")
        media_type = _static_mime_map.get(candidate.suffix.lower())
        return FileResponse(candidate, media_type=media_type)

    app.include_router(documents_router, prefix="/api/v1")
    app.include_router(review_router, prefix="/api/v1")
    app.include_router(chat_router, prefix="/api/v1")
    app.include_router(traces_router, prefix="/api/v1")

    return app


app = create_app(db_manager=get_db_manager())
