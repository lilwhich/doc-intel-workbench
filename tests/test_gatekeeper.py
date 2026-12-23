from __future__ import annotations

from decimal import Decimal

import pytest

from app.config import get_settings
from app.schemas.extraction import AnchoredFieldExtraction, ChunkSourceRef
from app.services.cleaning.engine import DeclarativeCleaningEngine, RawFieldInput
from app.services.cleaning.gatekeeper import ThreeTierGatekeeper


@pytest.fixture()
def contract_engine() -> DeclarativeCleaningEngine:
    cfg = get_settings()
    return DeclarativeCleaningEngine.from_yaml(cfg.mappings_dir / cfg.contract_rules_file)


def _sample_chunk(ocr_confidence: Decimal | None = None) -> ChunkSourceRef:
    return ChunkSourceRef(
        chunk_index=0,
        chunk_type="ocr_block" if ocr_confidence is not None else "text",
        section_title="合同核心条款",
        content=(
            "合同编号：HT-2026-100\n"
            "合同名称：云算力服务采购合同\n"
            "甲方：星河科技有限公司\n"
            "乙方：蓝海云计算有限公司\n"
            "合同总金额：¥1,000.00\n"
            "增值税税率：6%\n"
            "生效日期：2026年1月1日，到期日期：2026年12月31日。"
        ),
        page_num=1,
        bbox=[{"page": 1, "x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.5}],
        ocr_confidence=ocr_confidence,
    )


def _clean_anchored_fields(chunk: ChunkSourceRef) -> list[AnchoredFieldExtraction]:
    base = [
        ("contract_no", "HT-2026-100", "合同编号：HT-2026-100"),
        ("contract_name", "云算力服务采购合同", "合同名称：云算力服务采购合同"),
        ("party_a", "星河科技有限公司", "甲方：星河科技有限公司"),
        ("party_b", "蓝海云计算有限公司", "乙方：蓝海云计算有限公司"),
        ("contract_amount", "¥1,000.00", "合同总金额：¥1,000.00"),
        ("tax_rate", "6%", "增值税税率：6%"),
        ("start_date", "2026年1月1日", "生效日期：2026年1月1日"),
        ("end_date", "2026年12月31日", "到期日期：2026年12月31日"),
    ]
    return [
        AnchoredFieldExtraction(
            raw_key=k,
            raw_value=v,
            evidence_quote=q,
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=chunk.content,
            evidence_bbox=list(chunk.bbox),
            ocr_confidence=chunk.ocr_confidence,
        )
        for k, v, q in base
    ]


# ---------------- 正向用例 ----------------


def test_clean_record_with_high_ocr_and_equivalent_dual_sample_passes(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    chunk = _sample_chunk(ocr_confidence=Decimal("0.940"))
    anchored = _clean_anchored_fields(chunk)
    # 双采样格式不同（"¥1,000.00" vs "1000元"），但清洗标准化后均为 "1000.00"，不得误报
    for f in anchored:
        if f.raw_key == "contract_amount":
            f.raw_value = "¥1000"
            f.dual_sampled = True
            f.second_sample_value = "1,000.00元"

    cleaning_res = contract_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gatekeeper = ThreeTierGatekeeper(contract_engine)
    gate_res = gatekeeper.evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
    )
    assert not gate_res.needs_review
    assert gate_res.review_candidates == []
    assert gate_res.field_evaluations["contract_amount"].fuzzy_score == Decimal("1.000")
    assert gate_res.field_evaluations["contract_amount"].ocr_score == Decimal("0.940")


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


def test_fabricated_evidence_quote_triggers_tier2_grounding(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    chunk = _sample_chunk()
    anchored = _clean_anchored_fields(chunk)
    for f in anchored:
        if f.raw_key == "party_b":
            f.raw_value = "虚构数据集团"
            f.evidence_quote = "本合同由虚构数据集团独家承建并交付"

    cleaning_res = contract_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gate_res = ThreeTierGatekeeper(contract_engine).evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
    )
    assert gate_res.needs_review
    assert len(gate_res.review_candidates) == 1
    cand = gate_res.review_candidates[0]
    assert cand.field_name == "party_b"
    assert cand.trigger_tier == "TIER2_GROUNDING"
    assert cand.fuzzy_score is not None and cand.fuzzy_score < Decimal("0.85")


def test_tampered_raw_value_with_real_quote_triggers_tier2_grounding(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    chunk = _sample_chunk()
    anchored = _clean_anchored_fields(chunk)
    # evidence_quote 是 100% 真实原文，但 raw_value 偷偷篡改了 1 位数字（1,000.00 -> 1,090.00）
    for f in anchored:
        if f.raw_key == "contract_amount":
            f.raw_value = "¥1,090.00"
            f.evidence_quote = "合同总金额：¥1,000.00"

    cleaning_res = contract_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gate_res = ThreeTierGatekeeper(contract_engine).evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
    )
    assert gate_res.needs_review
    cand = gate_res.field_evaluations["contract_amount"].review_candidate
    assert cand is not None
    assert cand.trigger_tier == "TIER2_GROUNDING"
    assert "raw_value" in cand.trigger_reason


def test_low_ocr_confidence_triggers_tier3(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    chunk = _sample_chunk(ocr_confidence=Decimal("0.680"))
    anchored = _clean_anchored_fields(chunk)
    cleaning_res = contract_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gate_res = ThreeTierGatekeeper(contract_engine).evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
    )
    assert gate_res.needs_review
    cand = gate_res.field_evaluations["contract_amount"].review_candidate
    assert cand is not None
    assert cand.trigger_tier == "TIER3_OCR_OR_CONSISTENCY"
    assert cand.ocr_score == Decimal("0.680")


def test_dual_sample_conflict_after_cleaning_triggers_tier3(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    chunk = _sample_chunk()
    anchored = _clean_anchored_fields(chunk)
    for f in anchored:
        if f.raw_key == "contract_amount":
            f.dual_sampled = True
            f.second_sample_value = "¥1,200.00"

    cleaning_res = contract_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gate_res = ThreeTierGatekeeper(contract_engine).evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
    )
    assert len(gate_res.review_candidates) == 1
    cand = gate_res.review_candidates[0]
    assert cand.field_name == "contract_amount"
    assert cand.trigger_tier == "TIER3_OCR_OR_CONSISTENCY"
    assert "双采样" in cand.trigger_reason


def test_out_of_bounds_chunk_index_falls_back_and_triggers_warning(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    chunk = _sample_chunk()
    anchored = _clean_anchored_fields(chunk)
    for f in anchored:
        if f.raw_key == "contract_no":
            f.source_chunk_index = 99
            f.source_chunk_valid = False
            f.source_chunk_content = None
            f.evidence_bbox = []

    cleaning_res = contract_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gate_res = ThreeTierGatekeeper(contract_engine).evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
    )
    assert len(gate_res.review_candidates) == 1
    cand = gate_res.review_candidates[0]
    assert cand.field_name == "contract_no"
    assert cand.trigger_tier == "TIER2_GROUNDING"
    assert "越界" in cand.trigger_reason


def test_multi_tier_triggers_on_same_field_merge_into_single_tier1_item(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    chunk = _sample_chunk(ocr_confidence=Decimal("0.620"))
    anchored = _clean_anchored_fields(chunk)
    # 同一字段 tax_rate 同时触发 Tier1(非法税率 7%) + Tier2(幻觉摘录) + Tier3(低 OCR + 双采样冲突)
    for f in anchored:
        if f.raw_key == "tax_rate":
            f.raw_value = "7%"
            f.evidence_quote = "完全不存在于原文的伪造税率说明句"
            f.dual_sampled = True
            f.second_sample_value = "13%"

    cleaning_res = contract_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gate_res = ThreeTierGatekeeper(contract_engine).evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
    )
    tax_candidates = [c for c in gate_res.review_candidates if c.field_name == "tax_rate"]
    # 严禁重复生成 3 条，必须合并为 1 条且最高优先级为 TIER1_RULE
    assert len(tax_candidates) == 1
    merged = tax_candidates[0]
    assert merged.trigger_tier == "TIER1_RULE"
    assert merged.triggered_tiers == [
        "TIER1_RULE",
        "TIER2_GROUNDING",
        "TIER3_OCR_OR_CONSISTENCY",
    ]
    assert "法定增值税" in merged.trigger_reason
    assert "模糊匹配分" in merged.trigger_reason
    assert "OCR 置信度" in merged.trigger_reason
    assert "双采样" in merged.trigger_reason
    assert merged.fuzzy_score is not None
    assert merged.ocr_score == Decimal("0.620")
