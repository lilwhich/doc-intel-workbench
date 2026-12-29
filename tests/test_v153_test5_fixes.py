from __future__ import annotations

import hashlib
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.db.migrate import apply_migrations
from app.db.models import Document, FinancialMetricsLedger, ReviewQueueItem
from app.db.session import DatabaseManager
from app.errors import ConflictError
from app.schemas.extraction import LLMReportExtractionOutput, TokenUsage
from app.schemas.parsing import BBox
from app.schemas.review import ReviewResolveRequest
from app.services.agent.intent_router import decide_route
from app.services.cleaning.gatekeeper import _compute_partial_fuzzy_score
from app.services.cleaning.registry import (
    reject_incomplete_contract_no,
    resolve_relative_fiscal_period,
)
from app.services.extraction.extractor import StructuredExtractor
from app.services.retrieval.citation_verifier import (
    CitationVerifier,
    strip_unanswerable_markers,
    strip_unanswerable_prefix,
)
from app.services.retrieval.hybrid_retriever import RetrievedEvidence
from app.services.retrieval.pii_masker import StreamingPIIMasker, mask_pii
from app.services.review.service import ReviewService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_evidence(
    cite_key: str,
    content: str,
    *,
    page_num: int = 1,
    file_name: str = "sample.pdf",
    section_title: str = "",
) -> RetrievedEvidence:
    return RetrievedEvidence(
        cite_key=cite_key,
        chunk_id=uuid.uuid4(),
        doc_id=uuid.uuid4(),
        file_name=file_name,
        doc_category="financial_report",
        chunk_type="text",
        page_num=page_num,
        section_title=section_title,
        context_prefix=f"[文件: {file_name} | 章节: {section_title or '正文'} | 页码: P{page_num}]",
        content=content,
        bbox=[BBox(page=page_num, x0=0.1, y0=0.1, x1=0.9, y1=0.2).to_dict()],
    )


# ==============================================================================
# T5-01: HITL 修正错年冲突唯一键时返回 409 ConflictError（非未捕获 500）
# ==============================================================================


@pytest.mark.asyncio
async def test_t5_01_review_resolve_unique_conflict_raises_409_conflict(
    db_manager: DatabaseManager,
) -> None:
    doc_id = uuid.uuid4()
    m1_id = uuid.uuid4()
    m2_id = uuid.uuid4()
    r2_id = uuid.uuid4()

    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="gree_2025_h1.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="financial_report",
                file_size_bytes=1024,
                page_count=4,
                status="NEEDS_REVIEW",
                storage_path="gree_2025_h1.pdf",
            )
        )
        session.add_all(
            [
                FinancialMetricsLedger(
                    id=m1_id,
                    source_doc_id=doc_id,
                    entity_name="珠海格力电器股份有限公司",
                    fiscal_period="2024-H1",
                    metric_name="营业收入（元）",
                    metric_value=Decimal("97324925988.2000"),
                    metric_unit="CNY",
                    review_status="PENDING_REVIEW",
                ),
                FinancialMetricsLedger(
                    id=m2_id,
                    source_doc_id=doc_id,
                    entity_name="珠海格力电器股份有限公司",
                    fiscal_period="2023-H1",
                    metric_name="营业收入（元）",
                    metric_value=Decimal("99783116496.5900"),
                    metric_unit="CNY",
                    review_status="PENDING_REVIEW",
                ),
            ]
        )
        session.add(
            ReviewQueueItem(
                id=r2_id,
                doc_id=doc_id,
                target_table="financial_metrics_ledger",
                record_id=m2_id,
                field_name="fiscal_period",
                extracted_value="2023-H1",
                raw_value="2023年上半年",
                trigger_tier="TIER2_GROUNDING",
                trigger_reason="test conflict",
                status="OPEN",
            )
        )

    service = ReviewService(settings=Settings(_env_file=None))
    async with db_manager.session_factory() as session:
        with pytest.raises(ConflictError) as exc_info:
            await service.resolve_review(
                session,
                r2_id,
                ReviewResolveRequest(
                    resolved_value="2024-H1",
                    reviewer_note="order conflict",
                    operator="qa",
                ),
            )
    assert exc_info.value.status_code == 409
    assert exc_info.value.details["constraint"] == "uq_financial_metrics_unique"


# ==============================================================================
# T5-02 + T5-09: 基准报告期锚点注入 & 上年同期确定性解析
# ==============================================================================


def test_t5_09_resolve_relative_fiscal_period_supports_prior_same_period() -> None:
    assert resolve_relative_fiscal_period("上年同期", "2025-H1") == "2024-H1"
    assert resolve_relative_fiscal_period("去年同期", "2025-Q1") == "2024-Q1"
    assert resolve_relative_fiscal_period("上年同期", "2024-FY") == "2023-FY"
    assert resolve_relative_fiscal_period("上年度末", "2025-H1") == "2024-FY"
    assert resolve_relative_fiscal_period("本报告期", "2025-H1") == "2025-H1"


@pytest.mark.asyncio
async def test_t5_02_extractor_injects_doc_fiscal_period_anchor_for_reports() -> None:
    captured_prompts: list[str] = []

    class _FakeLLM:
        async def generate_structured(
            self,
            *,
            prompt: str,
            response_model: Any,
            temperature: float = 0.0,
        ):
            captured_prompts.append(prompt)
            from app.schemas.extraction import LLMCallResult

            return LLMCallResult(
                data=LLMReportExtractionOutput(metrics=[]),
                token_usage=TokenUsage(),
                latency_ms=1,
            )

    from app.schemas.extraction import ChunkSourceRef

    extractor = StructuredExtractor(_FakeLLM(), settings=Settings(_env_file=None))
    await extractor.extract_document(
        doc_category="financial_report",
        chunks=[
            ChunkSourceRef(
                chunk_index=0,
                chunk_type="table",
                page_num=2,
                content=(
                    "| 项目 | 本报告期 | 上年同期 |\n"
                    "| --- | --- | --- |\n"
                    "| 营业收入 | 100 | 90 |"
                ),
            )
        ],
        doc_fiscal_period="2025-H1",
        file_name="格力电器2025半年度报告摘要.pdf",
    )
    assert len(captured_prompts) == 1
    assert "2025-H1" in captured_prompts[0]
    assert "格力电器2025半年度报告摘要.pdf" in captured_prompts[0]
    assert "严禁凭预训练记忆猜测" in captured_prompts[0]


# ==============================================================================
# T5-03: 剥离多子问部分回答中残留的 [UNANSWERABLE] 标记
# ==============================================================================


def test_t5_03_strip_unanswerable_markers_inline_and_prefix() -> None:
    partial = "项目编号为 HCZC2025-G1-990271-NSGC。关于履行期限未提供相关信息 [UNANSWERABLE]。"
    cleaned = strip_unanswerable_markers(partial)
    assert "[UNANSWERABLE]" not in cleaned
    assert "HCZC2025-G1-990271-NSGC" in cleaned
    assert strip_unanswerable_prefix("[UNANSWERABLE] 证据不足 [UNANSWERABLE]") == "证据不足"


# ==============================================================================
# T5-04: 输出层 PII 脱敏补齐固定电话/座机号（保留区号与后 4 位）
# ==============================================================================


def test_t5_04_pii_masker_masks_landline_phones_and_preserves_dates() -> None:
    raw = "质疑联系电话：0778-3217716，采购代理电话 (010)88881234，开标日期 2025-12-15。"
    res = mask_pii(raw, enabled=True)
    assert "3217716" not in res.text
    assert "88881234" not in res.text
    assert "0778-****7716" in res.text
    assert "(010)****1234" in res.text
    assert "2025-12-15" in res.text
    assert res.counts_by_type.get("phone") == 2

    # 流式拆包也不泄漏座机明文
    sm = StreamingPIIMasker(enabled=True)
    parts = ["质疑电话：", "0778-", "321", "7716", "，详见公告。"]
    out = "".join(sm.feed(p) for p in parts) + sm.finish()
    assert "3217716" not in out
    assert "0778-****7716" in out
    assert sm.counts_by_type.get("phone") == 1


# ==============================================================================
# T5-06: CitationVerifier 兼容 叁↔三、半年度6月末、序号粘连长编号
# ==============================================================================


def test_t5_06_citation_verifier_false_positive_fixes() -> None:
    verifier = CitationVerifier(min_fuzzy_score=0.55)

    # 1. 大写中文数字 叁个月 ↔ 三个月
    ev1 = _make_evidence("C1", "乙方应在签订本合同前向甲方缴纳房屋租赁合同保证金叁个月租金元整。")
    s1 = verifier.verify(answer_text="房屋租赁合同保证金按三个月租金缴纳 [C1]。", evidences=[ev1])
    assert s1.verified_count == 1 and s1.dropped_count == 0

    # 2. 半年度报告 本报告期末 ↔ 2025年6月末
    ev2 = _make_evidence(
        "C1",
        "| 项目 | 本报告期末 |\n| --- | --- |\n| 总资产（元） | 401,189,411,937.90 |",
        file_name="格力电器2025半年度报告摘要.pdf",
        page_num=2,
    )
    s2 = verifier.verify(
        answer_text="2025年6月末总资产为401,189,411,937.90元 [C1]。",
        evidences=[ev2],
    )
    assert s2.verified_count == 1 and s2.dropped_count == 0

    # 3. 序号粘连长项目编号 `1.11000025210200146705-XM001`
    ev3 = _make_evidence(
        "C1",
        "1.11000025210200146705-XM001项目编号：\n3.项目预算金额：222.7045 万元",
        page_num=3,
    )
    s3 = verifier.verify(
        answer_text="项目编号为11000025210200146705-XM001，项目预算金额为222.7045万元 [C1]。",
        evidences=[ev3],
    )
    assert s3.verified_count == 1 and s3.dropped_count == 0


# ==============================================================================
# T5-07: Gatekeeper 剥离 Markdown 表格竖线与分隔线，消除 table 摘录假告警
# ==============================================================================


def test_t5_07_gatekeeper_fuzzy_score_ignores_markdown_table_pipes() -> None:
    md_src = (
        "（货币单位：人民币百万元）\n"
        "| 项目 | 2024年 | 2023年 |\n"
        "| --- | --- | --- |\n"
        "| 营业收入 | 146,695 | 164,699 |"
    )
    score = _compute_partial_fuzzy_score("营业收入 146,695", md_src)
    assert score >= Decimal("0.950")


# ==============================================================================
# T5-08: 009 迁移剥离 metric_name 尾部单位后缀，保证核心指标落 consolidated
# ==============================================================================


@pytest.mark.asyncio
async def test_t5_08_migration_009_strips_metric_unit_suffix_in_view(
    pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    await apply_migrations(pg_test_db_url)
    await apply_migrations(pg_test_db_url)  # 连续 2 次幂等

    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="gree_view_test.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="financial_report",
                file_size_bytes=100,
                page_count=4,
                status="INDEXED",
                storage_path="gree_view_test.pdf",
            )
        )
        session.add_all(
            [
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="珠海格力电器股份有限公司",
                    fiscal_period="2025-H1",
                    metric_name="营业收入（元）",
                    metric_value=Decimal("97324925988.2000"),
                    metric_unit="CNY",
                    review_status="MANUALLY_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="珠海格力电器股份有限公司",
                    fiscal_period="2025-H1",
                    metric_name="总资产（百万元）",
                    metric_value=Decimal("401189411937.9000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
            ]
        )

    from sqlalchemy import text

    async with db_manager.session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT metric_name, reporting_scope FROM v_approved_financial_metrics "
                    "WHERE source_doc_id = :doc_id ORDER BY metric_name"
                ),
                {"doc_id": doc_id},
            )
        ).all()
    assert rows == [
        ("总资产（百万元）", "consolidated"),
        ("营业收入（元）", "consolidated"),
    ]


# ==============================================================================
# T5-10 & T5-11: 路由器倍数强特征 & 拦截空白范本不完整合同编号前缀
# ==============================================================================


def test_t5_10_router_routes_ratio_multiple_queries_to_slow_agent() -> None:
    d = decide_route("对比比亚迪和格力电器2025年上半年营业收入，计算比亚迪是格力电器的多少倍？")
    assert d["final_route"] == "slow"
    assert "calc_explicit" in d["matched"]


def test_t5_11_reject_incomplete_contract_no_prefix() -> None:
    with pytest.raises(ValueError, match="不完整"):
        reject_incomplete_contract_no("ZCB2024-")
    with pytest.raises(ValueError, match="不完整"):
        reject_incomplete_contract_no("HT_2025_")
    assert reject_incomplete_contract_no("N5100012026000381-1") == "N5100012026000381-1"
