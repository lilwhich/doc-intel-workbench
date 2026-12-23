from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.documents import router as documents_router
from app.config import Settings, get_settings
from app.db.session import DatabaseManager, get_db_manager, set_db_manager
from app.errors import AppError
from app.services.ingestion.ocr_router import OCRProvider
from app.services.ingestion.pipeline import IngestionPipeline


def create_app(
    *,
    settings: Settings | None = None,
    db_manager: DatabaseManager | None = None,
    ocr_provider: OCRProvider | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    manager = db_manager or DatabaseManager(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg.resolved_chroma_dir.mkdir(parents=True, exist_ok=True)
        cfg.resolved_upload_dir.mkdir(parents=True, exist_ok=True)
        set_db_manager(manager)
        app.state.settings = cfg
        app.state.db_manager = manager
        app.state.ingestion_pipeline = IngestionPipeline(
            session_factory=manager.session_factory,
            settings=cfg,
            ocr_provider=ocr_provider,
        )
        yield
        await manager.dispose()

    app = FastAPI(
        title=cfg.app_name,
        version="0.1.0",
        debug=cfg.debug,
        lifespan=lifespan,
    )

    # 便于未通过 lifespan 触发时的默认初始化兜底
    app.state.settings = cfg
    app.state.db_manager = manager
    app.state.ingestion_pipeline = IngestionPipeline(
        session_factory=manager.session_factory,
        settings=cfg,
        ocr_provider=ocr_provider,
    )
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
                    "details": exc.errors(),
                }
            },
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, _exc: Exception) -> JSONResponse:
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
    async def health() -> dict[str, str]:
        return {"status": "ok", "app": cfg.app_name}

    app.include_router(documents_router, prefix="/api/v1")

    return app


app = create_app(db_manager=get_db_manager())
