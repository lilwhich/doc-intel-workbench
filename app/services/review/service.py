from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.models import (
    AuditLog,
    CleaningLineageLog,
    ContractLedger,
    Document,
    FinancialMetricsLedger,
    ReviewQueueItem,
)
from app.errors import ConflictError, NotFoundError, UnprocessableEntityError
from app.schemas.review import (
    AuditLogItem,
    DocumentAuditsResponse,
    DocumentLineageResponse,
    LineageLogItem,
    ReviewActionResponse,
    ReviewQueueDetailResponse,
    ReviewQueueListResponse,
    ReviewQueueSummary,
    ReviewRejectRequest,
    ReviewResolveRequest,
    ReviewStatus,
    TriggerTier,
)
from app.services.cleaning.engine import DeclarativeCleaningEngine, load_mapping_ruleset

logger = logging.getLogger(__name__)

# 预留向量热同步钩子：02 默认 no-op，03/04 接入热同步后将 audit_logs.vector_synced 置 TRUE
PostReviewSyncHook = Callable[[uuid.UUID, int], Awaitable[None]]

_CONTRACT_DECIMAL_FIELDS = frozenset({"contract_amount", "tax_rate"})
_CONTRACT_DATE_FIELDS = frozenset({"start_date", "end_date"})
_CONTRACT_UPDATABLE_FIELDS = frozenset(
    {
        "contract_no",
        "contract_name",
        "party_a",
        "party_b",
        "contract_amount",
        "currency",
        "tax_rate",
        "start_date",
        "end_date",
        "payment_terms",
    }
)
_REPORT_UPDATABLE_FIELDS = frozenset(
    {
        "entity_name",
        "fiscal_period",
        "metric_name",
        "metric_value",
        "metric_unit",
    }
)


def _serialize_ledger_value(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return format(val, "f")
    if isinstance(val, (date, datetime)):
        return val.isoformat()
    return str(val)


def _contract_to_snapshot(row: ContractLedger) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "source_doc_id": str(row.source_doc_id),
        "contract_no": row.contract_no,
        "contract_name": row.contract_name,
        "party_a": row.party_a,
        "party_b": row.party_b,
        "contract_amount": _serialize_ledger_value(row.contract_amount),
        "currency": row.currency,
        "tax_rate": _serialize_ledger_value(row.tax_rate),
        "start_date": _serialize_ledger_value(row.start_date),
        "end_date": _serialize_ledger_value(row.end_date),
        "payment_terms": row.payment_terms,
        "review_status": row.review_status,
        "field_evidence": row.field_evidence,
    }


def _report_to_snapshot(row: FinancialMetricsLedger) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "source_doc_id": str(row.source_doc_id),
        "entity_name": row.entity_name,
        "fiscal_period": row.fiscal_period,
        "metric_name": row.metric_name,
        "metric_value": _serialize_ledger_value(row.metric_value),
        "metric_unit": row.metric_unit,
        "review_status": row.review_status,
        "field_evidence": row.field_evidence,
    }


class ReviewService:
    """人工复核队列查询、再校验回写、只追加审计与状态机收敛服务。"""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        post_review_sync_hook: PostReviewSyncHook | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._post_review_sync_hook = post_review_sync_hook

    def set_post_review_sync_hook(self, hook: PostReviewSyncHook | None) -> None:
        self._post_review_sync_hook = hook

    def _load_engine_for_table(self, target_table: str) -> DeclarativeCleaningEngine:
        if target_table == "contract_ledger":
            path = self._settings.mappings_dir / self._settings.contract_rules_file
        elif target_table == "financial_metrics_ledger":
            path = self._settings.mappings_dir / self._settings.report_rules_file
        else:
            raise UnprocessableEntityError(f"不支持复核回写的目标台账表：{target_table}")
        return DeclarativeCleaningEngine(load_mapping_ruleset(path))

    async def list_reviews(
        self,
        session: AsyncSession,
        *,
        review_status: ReviewStatus | None = "OPEN",
        doc_id: uuid.UUID | None = None,
        trigger_tier: TriggerTier | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> ReviewQueueListResponse:
        filters = []
        if review_status is not None:
            filters.append(ReviewQueueItem.status == review_status)
        if doc_id is not None:
            filters.append(ReviewQueueItem.doc_id == doc_id)
        if trigger_tier is not None:
            filters.append(ReviewQueueItem.trigger_tier == trigger_tier)

        total = int(
            (
                await session.execute(select(func.count(ReviewQueueItem.id)).where(*filters))
            ).scalar_one()
        )
        rows = (
            await session.execute(
                select(ReviewQueueItem)
                .where(*filters)
                .order_by(ReviewQueueItem.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        ).scalars().all()
        items = [ReviewQueueSummary.model_validate(row) for row in rows]
        return ReviewQueueListResponse(items=items, total=total, limit=limit, offset=offset)

    async def get_review_detail(
        self,
        session: AsyncSession,
        review_id: uuid.UUID,
    ) -> ReviewQueueDetailResponse:
        review = (
            await session.execute(select(ReviewQueueItem).where(ReviewQueueItem.id == review_id))
        ).scalar_one_or_none()
        if review is None:
            raise NotFoundError(f"复核项不存在：{review_id}")

        ledger_snapshot = await self._load_ledger_snapshot(
            session, review.target_table, review.record_id
        )
        lineage_rows = (
            await session.execute(
                select(CleaningLineageLog)
                .where(
                    CleaningLineageLog.doc_id == review.doc_id,
                    CleaningLineageLog.record_id == review.record_id,
                    CleaningLineageLog.field_name == review.field_name,
                )
                .order_by(CleaningLineageLog.created_at.asc(), CleaningLineageLog.id.asc())
            )
        ).scalars().all()

        return ReviewQueueDetailResponse(
            review=ReviewQueueSummary.model_validate(review),
            ledger_snapshot=ledger_snapshot,
            lineage_logs=[LineageLogItem.model_validate(r) for r in lineage_rows],
        )

    async def _lock_parent_doc_and_review(
        self,
        session: AsyncSession,
        review_id: uuid.UUID,
    ) -> ReviewQueueItem:
        """
        先锁定父 documents 行（SELECT ... FOR UPDATE），再锁定目标 review_queue 行：
        - 保证同一文档下的并发复核事务按固定父->子顺序串行收敛，杜绝最后两条并发复核
          各自看到 remaining=1 而把文档永久卡死在 NEEDS_REVIEW；
        - 同时避免同一 review_id 并发重复提交或死锁。
        """
        doc_id = (
            await session.execute(
                select(ReviewQueueItem.doc_id).where(ReviewQueueItem.id == review_id)
            )
        ).scalar_one_or_none()
        if doc_id is None:
            raise NotFoundError(f"复核项不存在：{review_id}")

        await session.execute(
            select(Document.id).where(Document.id == doc_id).with_for_update()
        )
        review = (
            await session.execute(
                select(ReviewQueueItem)
                .where(ReviewQueueItem.id == review_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if review is None:
            raise NotFoundError(f"复核项不存在：{review_id}")
        return review

    async def resolve_review(
        self,
        session: AsyncSession,
        review_id: uuid.UUID,
        payload: ReviewResolveRequest,
    ) -> ReviewActionResponse:
        review = await self._lock_parent_doc_and_review(session, review_id)
        if review.status != "OPEN":
            raise ConflictError(
                f"复核项当前状态为 {review.status}，仅允许处理 OPEN 状态的复核项"
            )

        # 人工提交值必须走同一套 YAML 清洗器与单字段校验器，防止台账被人工改坏
        engine = self._load_engine_for_table(review.target_table)
        if review.field_name not in engine.ruleset.fields:
            raise UnprocessableEntityError(f"字段 {review.field_name} 不在清洗规则定义内")

        cleaned = engine.clean_single_field(review.field_name, payload.resolved_value)
        if cleaned.status != "SUCCESS" or cleaned.cleaned_value is None:
            raise UnprocessableEntityError(
                f"人工提交值校验未通过：{cleaned.error_reason or '格式不合法'}"
            )
        normalized_value = cleaned.cleaned_value

        # 单事务回写闭环（1.台账更新 2.复核单关闭 3.审计追加 4.状态收敛）
        before_value: str | None = review.extracted_value
        ledger_review_status: str | None = None

        if review.target_table == "contract_ledger":
            if review.field_name not in _CONTRACT_UPDATABLE_FIELDS:
                raise UnprocessableEntityError(f"不支持修改合同台账字段：{review.field_name}")
            ledger = (
                await session.execute(
                    select(ContractLedger).where(ContractLedger.id == review.record_id)
                )
            ).scalar_one_or_none()
            if ledger is not None:
                # 合同日期跨字段护栏校验，避免触发 DB CHECK 约束
                if review.field_name == "start_date":
                    new_start = date.fromisoformat(normalized_value)
                    if ledger.end_date is not None and ledger.end_date < new_start:
                        raise UnprocessableEntityError(
                            "人工提交的生效日期（start_date）不能晚于当前到期日期（end_date）"
                        )
                elif review.field_name == "end_date":
                    new_end = date.fromisoformat(normalized_value)
                    if ledger.start_date is not None and new_end < ledger.start_date:
                        raise UnprocessableEntityError(
                            "人工提交的到期日期（end_date）不能早于当前生效日期（start_date）"
                        )

                before_value = _serialize_ledger_value(getattr(ledger, review.field_name))
                typed_val: Any = normalized_value
                if review.field_name in _CONTRACT_DECIMAL_FIELDS:
                    typed_val = Decimal(normalized_value)
                elif review.field_name in _CONTRACT_DATE_FIELDS:
                    typed_val = date.fromisoformat(normalized_value)
                setattr(ledger, review.field_name, typed_val)

                evidence_copy = dict(ledger.field_evidence or {})
                field_ev = dict(evidence_copy.get(review.field_name) or {})
                field_ev.update(
                    {
                        "cleaned_value": normalized_value,
                        "verified_by": "manual",
                        "operator": payload.operator,
                        "reviewer_note": payload.reviewer_note,
                        "needs_review": False,
                    }
                )
                evidence_copy[review.field_name] = field_ev
                ledger.field_evidence = evidence_copy
                ledger.updated_at = func.now()  # type: ignore[assignment]
                ledger_review_status = ledger.review_status

        elif review.target_table == "financial_metrics_ledger":
            if review.field_name not in _REPORT_UPDATABLE_FIELDS:
                raise UnprocessableEntityError(f"不支持修改报表台账字段：{review.field_name}")
            metric_row = (
                await session.execute(
                    select(FinancialMetricsLedger).where(
                        FinancialMetricsLedger.id == review.record_id
                    )
                )
            ).scalar_one_or_none()
            if metric_row is not None:
                before_value = _serialize_ledger_value(getattr(metric_row, review.field_name))
                typed_metric_val: Any = (
                    Decimal(normalized_value)
                    if review.field_name == "metric_value"
                    else normalized_value
                )
                setattr(metric_row, review.field_name, typed_metric_val)

                evidence_copy = dict(metric_row.field_evidence or {})
                field_ev = dict(evidence_copy.get(review.field_name) or {})
                field_ev.update(
                    {
                        "cleaned_value": normalized_value,
                        "verified_by": "manual",
                        "operator": payload.operator,
                        "reviewer_note": payload.reviewer_note,
                        "needs_review": False,
                    }
                )
                evidence_copy[review.field_name] = field_ev
                metric_row.field_evidence = evidence_copy
                ledger_review_status = metric_row.review_status
            elif review.field_name == "metric_value":
                # 02 -> 03 衔接边界：先前因数值无法解析而跳过写坏行的报表指标，
                # 在人工 resolve 给出合法数值时，基于同 record_id 清洗血缘执行安全 Upsert。
                metric_row, before_value = await self._upsert_recovered_financial_metric(
                    session=session,
                    review=review,
                    normalized_metric_value=normalized_value,
                    payload=payload,
                )
                ledger_review_status = metric_row.review_status

        review.status = "RESOLVED"
        review.resolved_value = normalized_value
        review.reviewer_note = payload.reviewer_note
        review.resolved_at = func.now()  # type: ignore[assignment]

        audit = AuditLog(
            review_id=review.id,
            doc_id=review.doc_id,
            target_table=review.target_table,
            record_id=review.record_id,
            field_name=review.field_name,
            before_value=before_value,
            after_value=normalized_value,
            operator=payload.operator,
            vector_synced=False,
        )
        review_field_name = review.field_name
        session.add(audit)
        try:
            await session.flush()
            ledger_review_status, doc_status, remaining_doc_open = await self._converge_statuses(
                session=session,
                review=review,
                current_ledger_status=ledger_review_status,
            )
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            err_detail = str(getattr(exc, "orig", exc))
            constraint_hint = (
                "uq_financial_metrics_unique"
                if "uq_financial_metrics_unique" in err_detail
                else "unique_constraint"
            )
            raise ConflictError(
                "修改后的字段值与同文档现有台账记录唯一键冲突"
                "（如 report 的实体/会计期间/指标名重复），请先修正冲突记录或按倒序调整",
                details={"constraint": constraint_hint, "field_name": review_field_name},
            ) from exc

        if remaining_doc_open == 0 and self._post_review_sync_hook is not None:
            try:
                await self._post_review_sync_hook(review.doc_id, audit.id)
            except Exception:
                logger.exception(
                    "Post-review sync hook failed for doc %s audit %s",
                    review.doc_id,
                    audit.id,
                )

        # 热同步完成后再刷新 review / audit / document_status，确保接口返回真实状态
        await session.refresh(review)
        await session.refresh(audit)
        latest_doc_status = (
            await session.execute(select(Document.status).where(Document.id == review.doc_id))
        ).scalar_one_or_none()
        if latest_doc_status is not None:
            doc_status = latest_doc_status

        return ReviewActionResponse(
            review=ReviewQueueSummary.model_validate(review),
            audit_log=AuditLogItem.model_validate(audit),
            ledger_review_status=ledger_review_status,
            document_status=doc_status,  # type: ignore[arg-type]
            remaining_open_reviews=remaining_doc_open,
        )

    async def reject_review(
        self,
        session: AsyncSession,
        review_id: uuid.UUID,
        payload: ReviewRejectRequest,
    ) -> ReviewActionResponse:
        review = await self._lock_parent_doc_and_review(session, review_id)
        if review.status != "OPEN":
            raise ConflictError(
                f"复核项当前状态为 {review.status}，仅允许驳回 OPEN 状态的复核项"
            )

        before_value = review.extracted_value
        ledger_review_status: str | None = None

        if review.target_table == "contract_ledger":
            ledger = (
                await session.execute(
                    select(ContractLedger).where(ContractLedger.id == review.record_id)
                )
            ).scalar_one_or_none()
            if ledger is not None:
                if hasattr(ledger, review.field_name):
                    before_value = _serialize_ledger_value(getattr(ledger, review.field_name))
                evidence_copy = dict(ledger.field_evidence or {})
                field_ev = dict(evidence_copy.get(review.field_name) or {})
                field_ev.update(
                    {
                        "verified_by": "rejected",
                        "operator": payload.operator,
                        "reviewer_note": payload.reviewer_note,
                        "needs_review": False,
                    }
                )
                evidence_copy[review.field_name] = field_ev
                ledger.field_evidence = evidence_copy
                ledger.updated_at = func.now()  # type: ignore[assignment]
                ledger_review_status = ledger.review_status
        elif review.target_table == "financial_metrics_ledger":
            metric_row = (
                await session.execute(
                    select(FinancialMetricsLedger).where(
                        FinancialMetricsLedger.id == review.record_id
                    )
                )
            ).scalar_one_or_none()
            if metric_row is not None:
                if hasattr(metric_row, review.field_name):
                    before_value = _serialize_ledger_value(getattr(metric_row, review.field_name))
                evidence_copy = dict(metric_row.field_evidence or {})
                field_ev = dict(evidence_copy.get(review.field_name) or {})
                field_ev.update(
                    {
                        "verified_by": "rejected",
                        "operator": payload.operator,
                        "reviewer_note": payload.reviewer_note,
                        "needs_review": False,
                    }
                )
                evidence_copy[review.field_name] = field_ev
                metric_row.field_evidence = evidence_copy
                ledger_review_status = metric_row.review_status

        review.status = "REJECTED"
        review.reviewer_note = payload.reviewer_note
        review.resolved_at = func.now()  # type: ignore[assignment]

        audit = AuditLog(
            review_id=review.id,
            doc_id=review.doc_id,
            target_table=review.target_table,
            record_id=review.record_id,
            field_name=review.field_name,
            before_value=before_value,
            after_value=None,
            operator=payload.operator,
            vector_synced=False,
        )
        review_field_name = review.field_name
        session.add(audit)
        try:
            await session.flush()
            ledger_review_status, doc_status, remaining_doc_open = await self._converge_statuses(
                session=session,
                review=review,
                current_ledger_status=ledger_review_status,
            )
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            err_detail = str(getattr(exc, "orig", exc))
            constraint_hint = (
                "uq_financial_metrics_unique"
                if "uq_financial_metrics_unique" in err_detail
                else "unique_constraint"
            )
            raise ConflictError(
                "修改后的字段值与同文档现有台账记录唯一键冲突"
                "（如 report 的实体/会计期间/指标名重复），请先修正冲突记录或按倒序调整",
                details={"constraint": constraint_hint, "field_name": review_field_name},
            ) from exc

        if remaining_doc_open == 0 and self._post_review_sync_hook is not None:
            try:
                await self._post_review_sync_hook(review.doc_id, audit.id)
            except Exception:
                logger.exception(
                    "Post-review sync hook failed for doc %s audit %s",
                    review.doc_id,
                    audit.id,
                )

        await session.refresh(review)
        await session.refresh(audit)
        latest_doc_status = (
            await session.execute(select(Document.status).where(Document.id == review.doc_id))
        ).scalar_one_or_none()
        if latest_doc_status is not None:
            doc_status = latest_doc_status

        return ReviewActionResponse(
            review=ReviewQueueSummary.model_validate(review),
            audit_log=AuditLogItem.model_validate(audit),
            ledger_review_status=ledger_review_status,
            document_status=doc_status,  # type: ignore[arg-type]
            remaining_open_reviews=remaining_doc_open,
        )

    async def get_document_lineage(
        self,
        session: AsyncSession,
        doc_id: uuid.UUID,
    ) -> DocumentLineageResponse:
        exists = (
            await session.execute(select(Document.id).where(Document.id == doc_id))
        ).scalar_one_or_none()
        if exists is None:
            raise NotFoundError(f"文档不存在：{doc_id}")

        rows = (
            await session.execute(
                select(CleaningLineageLog)
                .where(CleaningLineageLog.doc_id == doc_id)
                .order_by(CleaningLineageLog.created_at.asc(), CleaningLineageLog.id.asc())
            )
        ).scalars().all()
        items = [LineageLogItem.model_validate(r) for r in rows]
        return DocumentLineageResponse(doc_id=doc_id, total=len(items), items=items)

    async def get_document_audits(
        self,
        session: AsyncSession,
        doc_id: uuid.UUID,
    ) -> DocumentAuditsResponse:
        exists = (
            await session.execute(select(Document.id).where(Document.id == doc_id))
        ).scalar_one_or_none()
        if exists is None:
            raise NotFoundError(f"文档不存在：{doc_id}")

        rows = (
            await session.execute(
                select(AuditLog)
                .where(AuditLog.doc_id == doc_id)
                .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
            )
        ).scalars().all()
        items = [AuditLogItem.model_validate(r) for r in rows]
        return DocumentAuditsResponse(doc_id=doc_id, total=len(items), items=items)

    async def _load_ledger_snapshot(
        self,
        session: AsyncSession,
        target_table: str,
        record_id: uuid.UUID,
    ) -> dict[str, Any] | None:
        if target_table == "contract_ledger":
            row = (
                await session.execute(
                    select(ContractLedger).where(ContractLedger.id == record_id)
                )
            ).scalar_one_or_none()
            return _contract_to_snapshot(row) if row is not None else None
        if target_table == "financial_metrics_ledger":
            row = (
                await session.execute(
                    select(FinancialMetricsLedger).where(FinancialMetricsLedger.id == record_id)
                )
            ).scalar_one_or_none()
            return _report_to_snapshot(row) if row is not None else None
        return None

    async def _converge_statuses(
        self,
        *,
        session: AsyncSession,
        review: ReviewQueueItem,
        current_ledger_status: str | None,
    ) -> tuple[str | None, str, int]:
        remaining_record_open = int(
            (
                await session.execute(
                    select(func.count(ReviewQueueItem.id)).where(
                        ReviewQueueItem.record_id == review.record_id,
                        ReviewQueueItem.status == "OPEN",
                    )
                )
            ).scalar_one()
        )
        ledger_review_status = current_ledger_status
        if remaining_record_open == 0:
            rejected_record_count = int(
                (
                    await session.execute(
                        select(func.count(ReviewQueueItem.id)).where(
                            ReviewQueueItem.record_id == review.record_id,
                            ReviewQueueItem.status == "REJECTED",
                        )
                    )
                ).scalar_one()
            )
            target_ledger_status = (
                "REJECTED" if rejected_record_count > 0 else "MANUALLY_APPROVED"
            )
            if review.target_table == "contract_ledger":
                res = await session.execute(
                    update(ContractLedger)
                    .where(ContractLedger.id == review.record_id)
                    .values(review_status=target_ledger_status, updated_at=func.now())
                )
                if res.rowcount:
                    ledger_review_status = target_ledger_status
            elif review.target_table == "financial_metrics_ledger":
                res = await session.execute(
                    update(FinancialMetricsLedger)
                    .where(FinancialMetricsLedger.id == review.record_id)
                    .values(review_status=target_ledger_status)
                )
                if res.rowcount:
                    ledger_review_status = target_ledger_status

        remaining_doc_open = int(
            (
                await session.execute(
                    select(func.count(ReviewQueueItem.id)).where(
                        ReviewQueueItem.doc_id == review.doc_id,
                        ReviewQueueItem.status == "OPEN",
                    )
                )
            ).scalar_one()
        )
        doc = (
            await session.execute(select(Document).where(Document.id == review.doc_id))
        ).scalar_one()
        if remaining_doc_open == 0 and doc.status == "NEEDS_REVIEW":
            doc.status = "EXTRACTED"
            doc.updated_at = func.now()  # type: ignore[assignment]

        return ledger_review_status, doc.status, remaining_doc_open

    async def _upsert_recovered_financial_metric(
        self,
        *,
        session: AsyncSession,
        review: ReviewQueueItem,
        normalized_metric_value: str,
        payload: ReviewResolveRequest,
    ) -> tuple[FinancialMetricsLedger, str | None]:
        """当脏报表行因数值非法未能落台账，人工修正合法数值后从血缘安全恢复并 Upsert。"""
        doc = (
            await session.execute(select(Document).where(Document.id == review.doc_id))
        ).scalar_one()
        lineage_rows = (
            await session.execute(
                select(CleaningLineageLog)
                .where(
                    CleaningLineageLog.doc_id == review.doc_id,
                    CleaningLineageLog.record_id == review.record_id,
                )
                .order_by(CleaningLineageLog.created_at.asc(), CleaningLineageLog.id.asc())
            )
        ).scalars().all()

        by_field: dict[str, CleaningLineageLog] = {}
        for row in lineage_rows:
            if row.status == "SUCCESS" and row.cleaned_value:
                by_field[row.field_name] = row

        entity_name = (
            by_field["entity_name"].cleaned_value
            if "entity_name" in by_field and by_field["entity_name"].cleaned_value
            else doc.file_name
        )
        fiscal_period = (
            by_field["fiscal_period"].cleaned_value
            if "fiscal_period" in by_field and by_field["fiscal_period"].cleaned_value
            else "UNKNOWN-PERIOD"
        )
        metric_name = (
            by_field["metric_name"].cleaned_value
            if "metric_name" in by_field and by_field["metric_name"].cleaned_value
            else f"UNSPECIFIED_METRIC_{review.record_id.hex[:6]}"
        )
        metric_unit = (
            by_field["metric_unit"].cleaned_value
            if "metric_unit" in by_field and by_field["metric_unit"].cleaned_value
            else "CNY"
        )

        manual_ev = {
            "raw_value": review.raw_value,
            "cleaned_value": normalized_metric_value,
            "evidence_quote": review.evidence_quote,
            "evidence_bbox": list(review.evidence_bbox or []),
            "verified_by": "manual",
            "operator": payload.operator,
            "reviewer_note": payload.reviewer_note,
            "needs_review": False,
        }

        existing = (
            await session.execute(
                select(FinancialMetricsLedger).where(
                    FinancialMetricsLedger.source_doc_id == review.doc_id,
                    FinancialMetricsLedger.entity_name == entity_name,
                    FinancialMetricsLedger.fiscal_period == fiscal_period,
                    FinancialMetricsLedger.metric_name == metric_name,
                )
            )
        ).scalar_one_or_none()

        if existing is not None:
            before_val = _serialize_ledger_value(existing.metric_value)
            existing.metric_value = Decimal(normalized_metric_value)
            existing.metric_unit = metric_unit
            ev_copy = dict(existing.field_evidence or {})
            ev_copy["metric_value"] = manual_ev
            existing.field_evidence = ev_copy
            await session.flush()
            return existing, before_val

        new_row = FinancialMetricsLedger(
            id=review.record_id,
            source_doc_id=review.doc_id,
            entity_name=entity_name,
            fiscal_period=fiscal_period,
            metric_name=metric_name,
            metric_value=Decimal(normalized_metric_value),
            metric_unit=metric_unit,
            review_status="PENDING_REVIEW",
            field_evidence={"metric_value": manual_ev},
        )
        session.add(new_row)
        await session.flush()
        return new_row, review.extracted_value
