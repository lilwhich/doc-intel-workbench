from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db_session
from app.schemas.review import (
    DocumentAuditsResponse,
    DocumentLineageResponse,
    ReviewActionResponse,
    ReviewQueueDetailResponse,
    ReviewQueueListResponse,
    ReviewRejectRequest,
    ReviewResolveRequest,
    ReviewStatus,
    TriggerTier,
)
from app.services.demo_guard import forbid_public_review_mutation
from app.services.review.service import ReviewService

router = APIRouter(tags=["reviews"])


def _get_review_service(request: Request) -> ReviewService:
    return request.app.state.review_service


@router.get("/reviews", response_model=ReviewQueueListResponse)
async def list_reviews(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    review_status: Annotated[ReviewStatus | None, Query(alias="status")] = "OPEN",
    doc_id: Annotated[uuid.UUID | None, Query()] = None,
    trigger_tier: Annotated[TriggerTier | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ReviewQueueListResponse:
    service = _get_review_service(request)
    return await service.list_reviews(
        session,
        review_status=review_status,
        doc_id=doc_id,
        trigger_tier=trigger_tier,
        limit=limit,
        offset=offset,
    )


@router.get("/reviews/{review_id}", response_model=ReviewQueueDetailResponse)
async def get_review_detail(
    review_id: uuid.UUID,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ReviewQueueDetailResponse:
    service = _get_review_service(request)
    return await service.get_review_detail(session, review_id)


@router.post(
    "/reviews/{review_id}/resolve",
    response_model=ReviewActionResponse,
    dependencies=[Depends(forbid_public_review_mutation)],
)
async def resolve_review(
    review_id: uuid.UUID,
    payload: ReviewResolveRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ReviewActionResponse:
    service = _get_review_service(request)
    return await service.resolve_review(session, review_id, payload)


@router.post(
    "/reviews/{review_id}/reject",
    response_model=ReviewActionResponse,
    dependencies=[Depends(forbid_public_review_mutation)],
)
async def reject_review(
    review_id: uuid.UUID,
    payload: ReviewRejectRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ReviewActionResponse:
    service = _get_review_service(request)
    return await service.reject_review(session, review_id, payload)


@router.get("/documents/{doc_id}/lineage", response_model=DocumentLineageResponse)
async def get_document_lineage(
    doc_id: uuid.UUID,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentLineageResponse:
    service = _get_review_service(request)
    return await service.get_document_lineage(session, doc_id)


@router.get("/documents/{doc_id}/audits", response_model=DocumentAuditsResponse)
async def get_document_audits(
    doc_id: uuid.UUID,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentAuditsResponse:
    service = _get_review_service(request)
    return await service.get_document_audits(session, doc_id)
