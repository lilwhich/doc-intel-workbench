from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import QueryTrace
from app.db.session import get_db_session
from app.errors import NotFoundError
from app.schemas.chat import QueryTraceItem, QueryTraceListResponse

router = APIRouter(prefix="/traces", tags=["traces"])


@router.get("", response_model=QueryTraceListResponse)
async def list_traces(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    route_type: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> QueryTraceListResponse:
    filters = []
    if route_type is not None:
        filters.append(QueryTrace.route_type == route_type)

    count_stmt = select(func.count(QueryTrace.trace_id)).where(*filters)
    total = int((await session.execute(count_stmt)).scalar_one())
    rows = (
        await session.execute(
            select(QueryTrace)
            .where(*filters)
            .order_by(QueryTrace.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    items = [QueryTraceItem.model_validate(row) for row in rows]
    return QueryTraceListResponse(items=items, total=total, limit=limit, offset=offset)


@router.get("/{trace_id}", response_model=QueryTraceItem)
async def get_trace(
    trace_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> QueryTraceItem:
    row = (
        await session.execute(select(QueryTrace).where(QueryTrace.trace_id == trace_id))
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"查询追踪记录不存在：{trace_id}")
    return QueryTraceItem.model_validate(row)
