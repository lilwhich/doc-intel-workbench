from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.models import (
    CleaningLineageLog,
    ContractLedger,
    Document,
    DocumentChunk,
    FinancialMetricsLedger,
    ReviewQueueItem,
)
from app.errors import AppError
from app.schemas.extraction import ChunkSourceRef
from app.services.cleaning.engine import (
    DeclarativeCleaningEngine,
    RawFieldInput,
    RecordCleaningResult,
    load_mapping_ruleset,
)
from app.services.cleaning.gatekeeper import RecordGateResult, ReviewCandidate, ThreeTierGatekeeper
from app.services.cleaning.precedence import resolve_financial_metric_precedence
from app.services.cleaning.registry import (
    detect_monetary_unit_multiplier,
    detect_table_context_monetary_unit,
    extract_entity_scope_suffix,
    infer_document_fiscal_period,
    infer_document_legal_entity,
    is_generic_financial_entity,
    raw_amount_has_scale_unit,
    resolve_relative_fiscal_period,
)
from app.services.extraction.extractor import StructuredExtractor
from app.services.extraction.llm_client import GeminiLLMClient, StructuredLLMClient

logger = logging.getLogger(__name__)


_NON_MONETARY_METRIC_HINTS: tuple[str, ...] = (
    "比率",
    "比例",
    "率",
    "占比",
    "每股",
    "股数",
    "人数",
    "员工",
    "天数",
    "次",
)


def _infer_context_unit_for_bundle(
    bundle_fields: list[Any],
    engine: DeclarativeCleaningEngine,
    chunks_by_idx: dict[int, ChunkSourceRef],
) -> tuple[Decimal, str, str] | None:
    """
    基于 metric_name 与 metric_value 所在切片（及同页紧邻短表头块）确定性识别显式金额量级单位。
    返回 (multiplier, unit_label, source_tag)；若非金额指标或无明确唯一单位返回 None。
    """
    metric_name_val = ""
    metric_value_field: Any = None
    for f in bundle_fields:
        canonical = engine.resolve_field_name(f.raw_key)
        if canonical == "metric_name" and f.raw_value:
            metric_name_val = str(f.raw_value).strip()
        elif canonical == "metric_value" and metric_value_field is None:
            metric_value_field = f

    if metric_value_field is None or not metric_value_field.raw_value:
        return None
    if raw_amount_has_scale_unit(metric_value_field.raw_value):
        return None
    if str(metric_value_field.raw_value).strip().endswith(("%", "％")):
        return None
    if any(h in metric_name_val for h in _NON_MONETARY_METRIC_HINTS):
        return None

    # 1. 优先检查指标名自身括号单位（如“营业收入（万元）”）
    from_name = detect_table_context_monetary_unit(metric_name_val)
    if from_name is not None and from_name[0] > Decimal("1"):
        return from_name[0], from_name[1], "metric_name"

    src_idx = getattr(metric_value_field, "source_chunk_index", None)
    if src_idx is None:
        return None
    src_chunk = chunks_by_idx.get(src_idx)
    if src_chunk is None:
        return None

    # 2. 检查来源切片自身表头/首部（覆盖表内“单位：万元/千元/亿元”声明）
    from_chunk = detect_table_context_monetary_unit(src_chunk.content)
    if from_chunk is not None:
        return from_chunk[0], from_chunk[1], f"chunk_{src_idx}"

    # 3. 检查同页紧邻前一个短表头块（例如单独一行的“单位：人民币万元”）
    prev_chunk = chunks_by_idx.get(src_idx - 1)
    if (
        prev_chunk is not None
        and prev_chunk.page_num == src_chunk.page_num
        and prev_chunk.chunk_type != "table"
        and len(prev_chunk.content) <= 500
    ):
        from_prev = detect_table_context_monetary_unit(prev_chunk.content)
        if from_prev is not None:
            return from_prev[0], from_prev[1], f"prev_chunk_{src_idx - 1}"

    return None


def _clean_financial_bundle_with_context(
    bundle: Any,
    *,
    engine: DeclarativeCleaningEngine,
    chunks_by_idx: dict[int, ChunkSourceRef],
    doc_fiscal_period: str | None,
    doc_legal_entity: str | None = None,
) -> RecordCleaningResult:
    """
    清洗单条财报记录前，应用三项确定性上下文增强（不篡改 bundle.fields 以保持 TIER2 原文核验严格）：
    1. 泛称实体自动回填：命中“本集团/本公司/本行”等黑名单时，尝试用前 3 页或文件名提取的
       法定公司全称回填（保留括号口径后缀）；无法提取则透传触发 TIER1_RULE 复核；
    2. 相对期间归一化：“本报告期/本报告期末/上年度末”基于文档明确报告期解析；
    3. 表头金额量级单位继承：当来源表/指标名明确声明“单位：百万元/万元/千元/亿元”而 LLM
       遗漏或退回默认“元/CNY”时，确定性补齐表级单位并落盘血缘，杜绝量级静默错账。
    """
    raw_inputs: list[RawFieldInput] = []
    lineage_notes: dict[str, list[str]] = {}
    original_raw_values: dict[str, str | None] = {}
    has_unit_field = False
    unit_idx: int | None = None
    unit_raw_val: str | None = None
    metric_val_is_percent = False

    for f in bundle.fields:
        canonical = engine.resolve_field_name(f.raw_key)
        val = f.raw_value
        if canonical in {"entity_name", "metric_name"} and canonical not in original_raw_values:
            original_raw_values[canonical] = val
        if canonical == "entity_name" and val and is_generic_financial_entity(val):
            if doc_legal_entity:
                scope_suffix = extract_entity_scope_suffix(val)
                backfilled = f"{doc_legal_entity}{scope_suffix}"
                lineage_notes.setdefault("entity_name", []).append(
                    f"context_entity:backfilled_{val.strip()}->{backfilled}"
                )
                val = backfilled
        elif canonical == "fiscal_period" and val:
            resolved_p = resolve_relative_fiscal_period(val, doc_fiscal_period)
            if resolved_p:
                lineage_notes.setdefault("fiscal_period", []).append(
                    f"context_period:{val.strip()}->{resolved_p}"
                )
                val = resolved_p
        elif canonical == "metric_unit":
            has_unit_field = True
            unit_idx = len(raw_inputs)
            unit_raw_val = val
        elif canonical == "metric_value" and val and str(val).strip().endswith(("%", "％")):
            metric_val_is_percent = True
        raw_inputs.append(RawFieldInput(raw_key=f.raw_key, raw_value=val))

    if metric_val_is_percent and (not has_unit_field or not (unit_raw_val or "").strip()):
        if unit_idx is not None:
            raw_inputs[unit_idx] = RawFieldInput(
                raw_key=raw_inputs[unit_idx].raw_key,
                raw_value="%",
            )
        else:
            raw_inputs.append(RawFieldInput(raw_key="metric_unit", raw_value="%"))
        lineage_notes.setdefault("metric_unit", []).append("context_unit:inferred_percent")

    ctx_unit = _infer_context_unit_for_bundle(bundle.fields, engine, chunks_by_idx)
    if ctx_unit is not None:
        ctx_mult, ctx_label, ctx_src = ctx_unit
        if ctx_mult > Decimal("1"):
            llm_mult_info = detect_monetary_unit_multiplier(unit_raw_val)
            # 若 LLM 未输出单位、输出空/通用 CNY/RMB/元，但表头明确声明 万元/千元/亿元，
            # 则确定性继承表级单位
            is_missing_or_base = (
                not has_unit_field
                or not (unit_raw_val or "").strip()
                or (llm_mult_info is not None and llm_mult_info[0] == Decimal("1"))
            )
            if is_missing_or_base:
                if unit_idx is not None:
                    raw_inputs[unit_idx] = RawFieldInput(
                        raw_key=raw_inputs[unit_idx].raw_key,
                        raw_value=ctx_label,
                    )
                else:
                    raw_inputs.append(RawFieldInput(raw_key="metric_unit", raw_value=ctx_label))
                tag = (
                    f"context_unit:override_{unit_raw_val}->{ctx_label}({ctx_src})"
                    if (unit_raw_val or "").strip()
                    else f"context_unit:inherited_{ctx_label}({ctx_src})"
                )
                lineage_notes.setdefault("metric_unit", []).append(tag)
                lineage_notes.setdefault("metric_value", []).append(tag)

    result = engine.clean_record(raw_inputs)
    for fname, orig_raw in original_raw_values.items():
        if fname in result.fields and orig_raw is not None:
            result.fields[fname].raw_value = orig_raw
    for fname, notes in lineage_notes.items():
        if fname in result.fields:
            result.fields[fname].applied_rules.extend(notes)
    return result


def _to_decimal_or_none(value: str | None) -> Decimal | None:
    if value is None or not str(value).strip():
        return None
    return Decimal(str(value))


def _to_date_or_none(value: str | None) -> date | None:
    if value is None or not str(value).strip():
        return None
    return date.fromisoformat(str(value))


def _build_field_evidence(
    cleaning_result: RecordCleaningResult,
    gate_result: RecordGateResult,
    anchored_by_field: dict[str, Any],
) -> dict[str, Any]:
    evidence: dict[str, Any] = {}
    for field_name, cleaned in cleaning_result.fields.items():
        if cleaned.transient:
            continue
        ev_eval = gate_result.field_evaluations.get(field_name)
        anchored = anchored_by_field.get(field_name)
        evidence[field_name] = {
            "raw_key": cleaned.raw_key,
            "raw_value": cleaned.raw_value,
            "cleaned_value": cleaned.cleaned_value,
            "evidence_quote": anchored.evidence_quote if anchored is not None else None,
            "source_chunk_index": anchored.source_chunk_index if anchored is not None else None,
            "evidence_bbox": ev_eval.evidence_bbox if ev_eval is not None else [],
            "fuzzy_score": (
                str(ev_eval.fuzzy_score)
                if ev_eval is not None and ev_eval.fuzzy_score is not None
                else None
            ),
            "ocr_score": (
                str(ev_eval.ocr_score)
                if ev_eval is not None and ev_eval.ocr_score is not None
                else None
            ),
            "needs_review": ev_eval.needs_review if ev_eval is not None else False,
            "verified_by": (
                "pending_review"
                if (ev_eval is not None and ev_eval.needs_review)
                else "auto"
            ),
        }
    return evidence


PostExtractHook = Callable[[uuid.UUID], Awaitable[None]]


class ExtractionPipeline:
    """
    M2 结构化抽取、声明式清洗、三层门控与单事务落库编排器，作为 post_parse_hook 接入管线。
    - policy / other: 直接 PARSED -> EXTRACTED（可选触发 post_extract_hook -> INDEXED）
    - contract / financial_report: PARSED -> EXTRACTING -> EXTRACTED / NEEDS_REVIEW
    - 异常时原子回滚并置 FAILED（保留精简可读错误）
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings | None = None,
        llm_client: StructuredLLMClient | None = None,
        post_extract_hook: PostExtractHook | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._llm_client = llm_client or GeminiLLMClient.from_settings(self._settings)
        self._extractor = StructuredExtractor(self._llm_client, settings=self._settings)
        self._post_extract_hook = post_extract_hook

    def set_post_extract_hook(self, hook: PostExtractHook | None) -> None:
        self._post_extract_hook = hook

    def load_engine_for_category(self, doc_category: str) -> DeclarativeCleaningEngine:
        if doc_category == "contract":
            rules_path = self._settings.mappings_dir / self._settings.contract_rules_file
        elif doc_category == "financial_report":
            rules_path = self._settings.mappings_dir / self._settings.report_rules_file
        else:
            raise ValueError(f"不支持的规则类别：{doc_category}")
        return DeclarativeCleaningEngine(load_mapping_ruleset(rules_path))

    async def process_document(self, doc_id: uuid.UUID) -> None:
        doc_meta = await self._load_document_and_chunks(doc_id)
        if doc_meta is None:
            return

        file_name, doc_category, is_scanned, chunks = doc_meta

        # policy / other 不走结构化台账抽取，直接推进至 EXTRACTED（等待/触发建索引推进 INDEXED）
        if doc_category in {"policy", "other"}:
            async with self._session_factory() as session, session.begin():
                await session.execute(
                    update(Document)
                    .where(Document.id == doc_id)
                    .values(status="EXTRACTED", error_message=None, updated_at=func.now())
                )
            await self._trigger_post_extract_hook(doc_id)
            return

        await self._mark_extracting(doc_id)

        final_doc_status: str | None = None
        try:
            engine = self.load_engine_for_category(doc_category)
            gatekeeper = ThreeTierGatekeeper(engine)
            doc_fiscal_period = (
                infer_document_fiscal_period(file_name)
                if doc_category == "financial_report"
                else None
            )
            extraction_result = await self._extractor.extract_document(
                doc_category=doc_category,
                chunks=chunks,
                is_scanned=is_scanned,
                dual_sample_fields=engine.ruleset.gating_policy.dual_sample_fields,
                field_aliases=engine.ruleset.field_aliases_map(),
                doc_fiscal_period=doc_fiscal_period,
                file_name=file_name,
            )

            final_doc_status = await self._persist_extraction_atomically(
                doc_id=doc_id,
                file_name=file_name,
                doc_category=doc_category,
                chunks=chunks,
                engine=engine,
                gatekeeper=gatekeeper,
                extraction_result=extraction_result,
            )
        except Exception as exc:
            safe_msg = self._sanitize_error_message(exc)
            logger.warning("Document %s extraction failed: %s", doc_id, safe_msg)
            await self._mark_failed(doc_id, safe_msg)
            return

        if final_doc_status in {"EXTRACTED", "NEEDS_REVIEW"}:
            await self._trigger_post_extract_hook(doc_id)

    async def _trigger_post_extract_hook(self, doc_id: uuid.UUID) -> None:
        if self._post_extract_hook is None:
            return
        try:
            await self._post_extract_hook(doc_id)
        except Exception:
            logger.exception("Post-extract indexing hook failed for document %s", doc_id)

    async def _load_document_and_chunks(
        self, doc_id: uuid.UUID
    ) -> tuple[str, str, bool, list[ChunkSourceRef]] | None:
        async with self._session_factory() as session:
            doc = (
                await session.execute(select(Document).where(Document.id == doc_id))
            ).scalar_one_or_none()
            if doc is None:
                return None

            chunk_rows = (
                await session.execute(
                    select(DocumentChunk)
                    .where(DocumentChunk.doc_id == doc_id)
                    .order_by(DocumentChunk.chunk_index.asc())
                )
            ).scalars().all()

            chunks = [
                ChunkSourceRef(
                    chunk_index=row.chunk_index,
                    chunk_type=row.chunk_type,
                    section_title=row.section_title,
                    content=row.content,
                    page_num=row.page_num,
                    bbox=list(row.bbox or []),
                    ocr_confidence=row.ocr_confidence,
                )
                for row in chunk_rows
            ]
            return doc.file_name, doc.doc_category, doc.is_scanned, chunks

    async def _mark_extracting(self, doc_id: uuid.UUID) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(Document)
                .where(Document.id == doc_id)
                .values(status="EXTRACTING", error_message=None, updated_at=func.now())
            )

    async def _mark_failed(self, doc_id: uuid.UUID, error_message: str) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(Document)
                .where(Document.id == doc_id)
                .values(
                    status="FAILED",
                    error_message=error_message[:500],
                    updated_at=func.now(),
                )
            )

    async def _persist_extraction_atomically(
        self,
        *,
        doc_id: uuid.UUID,
        file_name: str,
        doc_category: str,
        chunks: list[ChunkSourceRef],
        engine: DeclarativeCleaningEngine,
        gatekeeper: ThreeTierGatekeeper,
        extraction_result,
    ) -> str:
        """
        在同一 PostgreSQL 事务内完成：
        1. 清理历史未完成残留抽取记录（保障重试幂等）；
        2. 写入业务台账（严格遵守脏数据安全落库契约，绝不顶爆 CHECK 约束）；
        3. 写入全量 cleaning_lineage_logs 与合并去重后的 review_queue；
        4. 更新 documents.status -> NEEDS_REVIEW / EXTRACTED。
        """
        async with self._session_factory() as session, session.begin():
            # 重试幂等清理：清除历史残留的复核项、血缘与台账行，避免 UNIQUE 冲突与重复 OPEN 项
            await session.execute(delete(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_id))
            await session.execute(
                delete(CleaningLineageLog).where(CleaningLineageLog.doc_id == doc_id)
            )
            await session.execute(
                delete(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
            )
            await session.execute(
                delete(FinancialMetricsLedger).where(
                    FinancialMetricsLedger.source_doc_id == doc_id
                )
            )

            total_reviews = 0

            if doc_category == "contract":
                bundle = (
                    extraction_result.records[0]
                    if extraction_result.records
                    else None
                )
                anchored_list = bundle.fields if bundle is not None else []
                raw_inputs = [
                    RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value)
                    for f in anchored_list
                ]
                cleaning_res = engine.clean_record(raw_inputs)
                gate_res = gatekeeper.evaluate_record(
                    cleaning_result=cleaning_res,
                    anchored_fields=anchored_list,
                    all_chunks=chunks,
                    doc_file_name=file_name,
                )

                anchored_by_field = {}
                for item in anchored_list:
                    canonical = engine.resolve_field_name(item.raw_key)
                    if canonical and canonical not in anchored_by_field:
                        anchored_by_field[canonical] = item

                record_id = uuid.uuid4()
                safe = cleaning_res.safe_ledger_values
                review_status = (
                    "PENDING_REVIEW" if gate_res.needs_review else "AUTO_APPROVED"
                )
                field_evidence = _build_field_evidence(
                    cleaning_res, gate_res, anchored_by_field
                )

                ledger_row = ContractLedger(
                    id=record_id,
                    source_doc_id=doc_id,
                    contract_no=safe.get("contract_no"),
                    contract_name=safe.get("contract_name") or file_name,
                    party_a=safe.get("party_a"),
                    party_b=safe.get("party_b"),
                    contract_amount=_to_decimal_or_none(safe.get("contract_amount")),
                    currency=safe.get("currency"),
                    tax_rate=_to_decimal_or_none(safe.get("tax_rate")),
                    start_date=_to_date_or_none(safe.get("start_date")),
                    end_date=_to_date_or_none(safe.get("end_date")),
                    payment_terms=safe.get("payment_terms"),
                    review_status=review_status,
                    field_evidence=field_evidence,
                )
                session.add(ledger_row)

                self._stage_lineage_and_reviews(
                    session=session,
                    doc_id=doc_id,
                    record_id=record_id,
                    cleaning_res=cleaning_res,
                    review_candidates=gate_res.review_candidates,
                )
                total_reviews += len(gate_res.review_candidates)

            elif doc_category == "financial_report":
                bundles = extraction_result.records
                if not bundles:
                    # 报表未抽到任何指标时，写一条血缘与复核告警，不强行写坏台账行
                    synthetic_record_id = uuid.uuid4()
                    session.add(
                        CleaningLineageLog(
                            doc_id=doc_id,
                            target_table="financial_metrics_ledger",
                            record_id=synthetic_record_id,
                            field_name="metric_value",
                            raw_key=None,
                            raw_value=None,
                            cleaned_value=None,
                            applied_rules=["check:non_empty_extraction"],
                            status="FAILED",
                            error_reason="未从财务报表中抽取到任何有效指标记录",
                        )
                    )
                    session.add(
                        ReviewQueueItem(
                            doc_id=doc_id,
                            target_table="financial_metrics_ledger",
                            record_id=synthetic_record_id,
                            field_name="metric_value",
                            extracted_value=None,
                            raw_value=None,
                            evidence_quote=None,
                            evidence_bbox=[],
                            trigger_tier="TIER1_RULE",
                            trigger_reason="未从财务报表中抽取到任何有效指标记录",
                            status="OPEN",
                        )
                    )
                    total_reviews += 1
                else:
                    # 1. 先逐条完成单记录清洗（含泛称主体回填、表头单位继承与相对报告期归一化）
                    chunks_by_idx = {c.chunk_index: c for c in chunks}
                    doc_fiscal_period = infer_document_fiscal_period(file_name)
                    doc_legal_entity = infer_document_legal_entity(file_name, chunks)
                    raw_cleaning_results = [
                        _clean_financial_bundle_with_context(
                            b,
                            engine=engine,
                            chunks_by_idx=chunks_by_idx,
                            doc_fiscal_period=doc_fiscal_period,
                            doc_legal_entity=doc_legal_entity,
                        )
                        for b in bundles
                    ]
                    # 2. 按 (entity, period, metric_name) 执行确定性来源优先级裁决：
                    #    正式财务主表精确元级数值严格优先于正文万元取整摘要（同时守住反幻觉底线）
                    resolved_pairs, superseded = resolve_financial_metric_precedence(
                        bundles=bundles,
                        cleaning_results=raw_cleaning_results,
                        engine=engine,
                        chunks=chunks,
                        default_entity=file_name,
                    )
                    if superseded:
                        logger.info(
                            "Document %s resolved %d lower-precision financial metric duplicate(s)",
                            doc_id,
                            len(superseded),
                        )
                    # 3. 仅在胜出的精确记录集上执行跨记录勾稽（如分部合计容差校验）
                    engine.evaluate_batch_cross_rules(
                        [cleaning_res for _bundle, cleaning_res in resolved_pairs]
                    )

                    seen_unique_keys: set[tuple[str, str, str]] = set()
                    for bundle, cleaning_res in resolved_pairs:
                        gate_res = gatekeeper.evaluate_record(
                            cleaning_result=cleaning_res,
                            anchored_fields=bundle.fields,
                            all_chunks=chunks,
                            doc_fiscal_period=doc_fiscal_period,
                            doc_file_name=file_name,
                        )
                        anchored_by_field = {}
                        for item in bundle.fields:
                            canonical = engine.resolve_field_name(item.raw_key)
                            if canonical and canonical not in anchored_by_field:
                                anchored_by_field[canonical] = item

                        record_id = uuid.uuid4()
                        safe = cleaning_res.safe_ledger_values
                        metric_val = _to_decimal_or_none(safe.get("metric_value"))

                        # 脏数据安全落库契约：无法定位有效数值的脏指标不写坏行，但必落血缘与复核
                        if metric_val is not None:
                            entity = (safe.get("entity_name") or file_name).strip()
                            period = (safe.get("fiscal_period") or "UNKNOWN-PERIOD").strip()
                            metric_name = (
                                safe.get("metric_name") or f"UNSPECIFIED_METRIC_{record_id.hex[:6]}"
                            ).strip()
                            uniq_key = (entity, period, metric_name)
                            if uniq_key not in seen_unique_keys:
                                seen_unique_keys.add(uniq_key)
                                review_status = (
                                    "PENDING_REVIEW" if gate_res.needs_review else "AUTO_APPROVED"
                                )
                                field_evidence = _build_field_evidence(
                                    cleaning_res, gate_res, anchored_by_field
                                )
                                entity_raw_field = cleaning_res.fields.get("entity_name")
                                metric_raw_field = cleaning_res.fields.get("metric_name")
                                session.add(
                                    FinancialMetricsLedger(
                                        id=record_id,
                                        source_doc_id=doc_id,
                                        entity_name=entity,
                                        entity_name_raw=(
                                            entity_raw_field.raw_value
                                            if entity_raw_field is not None
                                            else None
                                        ),
                                        fiscal_period=period,
                                        metric_name=metric_name,
                                        metric_name_raw=(
                                            metric_raw_field.raw_value
                                            if metric_raw_field is not None
                                            else None
                                        ),
                                        metric_value=metric_val,
                                        metric_unit=safe.get("metric_unit") or "CNY",
                                        review_status=review_status,
                                        field_evidence=field_evidence,
                                    )
                                )

                        self._stage_lineage_and_reviews(
                            session=session,
                            doc_id=doc_id,
                            record_id=record_id,
                            cleaning_res=cleaning_res,
                            review_candidates=gate_res.review_candidates,
                        )
                        total_reviews += len(gate_res.review_candidates)

            final_doc_status = "NEEDS_REVIEW" if total_reviews > 0 else "EXTRACTED"
            await session.execute(
                update(Document)
                .where(Document.id == doc_id)
                .values(
                    status=final_doc_status,
                    error_message=None,
                    updated_at=func.now(),
                )
            )
            # flush 以便事务内任何约束/写入异常都能立即抛出并完整回滚
            await session.flush()
            return final_doc_status

    @staticmethod
    def _stage_lineage_and_reviews(
        *,
        session: AsyncSession,
        doc_id: uuid.UUID,
        record_id: uuid.UUID,
        cleaning_res: RecordCleaningResult,
        review_candidates: list[ReviewCandidate],
    ) -> None:
        for field_name, cleaned in cleaning_res.fields.items():
            session.add(
                CleaningLineageLog(
                    doc_id=doc_id,
                    target_table=cleaning_res.target_table,
                    record_id=record_id,
                    field_name=field_name,
                    raw_key=cleaned.raw_key,
                    raw_value=cleaned.raw_value,
                    cleaned_value=cleaned.cleaned_value,
                    applied_rules=list(cleaned.applied_rules),
                    status=cleaned.status,
                    error_reason=cleaned.error_reason,
                )
            )

        for cand in review_candidates:
            session.add(
                ReviewQueueItem(
                    doc_id=doc_id,
                    target_table=cand.target_table,
                    record_id=record_id,
                    field_name=cand.field_name,
                    extracted_value=cand.extracted_value,
                    raw_value=cand.raw_value,
                    evidence_quote=cand.evidence_quote,
                    evidence_bbox=list(cand.evidence_bbox),
                    trigger_tier=cand.trigger_tier,
                    trigger_reason=cand.trigger_reason,
                    fuzzy_score=cand.fuzzy_score,
                    ocr_score=cand.ocr_score,
                    status="OPEN",
                )
            )

    @staticmethod
    def _sanitize_error_message(exc: Exception) -> str:
        if isinstance(exc, AppError):
            return exc.message
        return "文档结构化抽取与落库处理失败，请检查模型配置或稍后重试"
