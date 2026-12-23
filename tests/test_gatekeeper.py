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


@pytest.fixture()
def report_engine() -> DeclarativeCleaningEngine:
    cfg = get_settings()
    return DeclarativeCleaningEngine.from_yaml(cfg.mappings_dir / cfg.report_rules_file)


def _sample_report_chunks() -> list[ChunkSourceRef]:
    return [
        ChunkSourceRef(
            chunk_index=0,
            chunk_type="text",
            section_title="合并利润表",
            content=(
                "编制单位：南方黑芝麻集团股份有限公司\n"
                "2024年度 合并利润表 单位：元\n"
                "| 项目 | 2024年度 | 2023年度 |\n"
                "| --- | --- | --- |\n"
                "| 营业收入 | 2,464,511,024.69 | 2,676,505,918.69 |"
            ),
            page_num=5,
            bbox=[{"page": 5, "x0": 0.08, "y0": 0.10, "x1": 0.92, "y1": 0.60}],
        ),
        ChunkSourceRef(
            chunk_index=1,
            chunk_type="table",
            section_title="分部信息",
            content=(
                "| 项目 | 食品业 | 电商业 | 合计 |\n"
                "| --- | --- | --- | --- |\n"
                "| 营业收入 | 1,793,140,500.79 | 699,379,566.36 | 2,464,511,024.69 |"
            ),
            page_num=11,
            bbox=[{"page": 11, "x0": 0.08, "y0": 0.15, "x1": 0.92, "y1": 0.55}],
        ),
    ]


def test_composite_entity_and_metric_labels_pass_when_core_words_exist(
    report_engine: DeclarativeCleaningEngine,
) -> None:
    chunks = _sample_report_chunks()
    # 1. 组合 entity_name（带括号口径）+ 组合 metric_name（带连字符）+ 受控后缀“分部”
    anchored = [
        AnchoredFieldExtraction(
            raw_key="entity_name",
            raw_value="食品业分部",
            evidence_quote="| 项目 | 食品业 | 电商业 | 合计 |",
            source_chunk_index=1,
            source_chunk_valid=True,
            source_chunk_content=chunks[1].content,
            evidence_bbox=list(chunks[1].bbox),
        ),
        AnchoredFieldExtraction(
            raw_key="fiscal_period",
            raw_value="2024年度",
            evidence_quote="2024年度 合并利润表",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=chunks[0].content,
            evidence_bbox=list(chunks[0].bbox),
        ),
        AnchoredFieldExtraction(
            raw_key="metric_name",
            raw_value="食品业-营业收入",
            evidence_quote="| 营业收入 | 1,793,140,500.79 | 699,379,566.36 | 2,464,511,024.69 |",
            source_chunk_index=1,
            source_chunk_valid=True,
            source_chunk_content=chunks[1].content,
            evidence_bbox=list(chunks[1].bbox),
        ),
        AnchoredFieldExtraction(
            raw_key="metric_value",
            raw_value="1,793,140,500.79",
            evidence_quote="| 营业收入 | 1,793,140,500.79 | 699,379,566.36 | 2,464,511,024.69 |",
            source_chunk_index=1,
            source_chunk_valid=True,
            source_chunk_content=chunks[1].content,
            evidence_bbox=list(chunks[1].bbox),
        ),
        AnchoredFieldExtraction(
            raw_key="metric_unit",
            raw_value="元",
            evidence_quote="2024年度 合并利润表 单位：元",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=chunks[0].content,
            evidence_bbox=list(chunks[0].bbox),
        ),
    ]
    cleaning_res = report_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gate_res = ThreeTierGatekeeper(report_engine).evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=chunks,
    )
    assert not gate_res.needs_review

    # 2. entity_name 带全角括号组合口径“南方黑芝麻集团股份有限公司（合并）”跨块锚定也应通过
    anchored_merged = [
        AnchoredFieldExtraction(
            raw_key="entity_name",
            raw_value="南方黑芝麻集团股份有限公司（合并）",
            evidence_quote="编制单位：南方黑芝麻集团股份有限公司",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=chunks[0].content,
            evidence_bbox=list(chunks[0].bbox),
        ),
        anchored[1],
        AnchoredFieldExtraction(
            raw_key="metric_name",
            raw_value="营业收入",
            evidence_quote="| 营业收入 | 2,464,511,024.69 | 2,676,505,918.69 |",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=chunks[0].content,
            evidence_bbox=list(chunks[0].bbox),
        ),
        AnchoredFieldExtraction(
            raw_key="metric_value",
            raw_value="2,464,511,024.69",
            evidence_quote="| 营业收入 | 2,464,511,024.69 | 2,676,505,918.69 |",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=chunks[0].content,
            evidence_bbox=list(chunks[0].bbox),
        ),
        anchored[4],
    ]
    cleaning_merged = report_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored_merged]
    )
    gate_merged = ThreeTierGatekeeper(report_engine).evaluate_record(
        cleaning_result=cleaning_merged,
        anchored_fields=anchored_merged,
        all_chunks=chunks,
    )
    assert not gate_merged.needs_review


@pytest.mark.parametrize(
    ("field_key", "fabricated_value"),
    [
        ("entity_name", "虚构新能源分部"),
        ("entity_name", "分部"),
        ("metric_name", "食品业-虚构利润"),
        ("metric_value", "1,793,140,599.79"),  # 数值篡改仍须严格拦截，严禁放松
    ],
)
def test_fabricated_composite_labels_and_tampered_numbers_still_trigger_tier2(
    report_engine: DeclarativeCleaningEngine,
    field_key: str,
    fabricated_value: str,
) -> None:
    chunks = _sample_report_chunks()
    fields = {
        "entity_name": ("食品业", "| 项目 | 食品业 | 电商业 | 合计 |", 1),
        "fiscal_period": ("2024年度", "2024年度 合并利润表", 0),
        "metric_name": (
            "营业收入",
            "| 营业收入 | 1,793,140,500.79 | 699,379,566.36 | 2,464,511,024.69 |",
            1,
        ),
        "metric_value": (
            "1,793,140,500.79",
            "| 营业收入 | 1,793,140,500.79 | 699,379,566.36 | 2,464,511,024.69 |",
            1,
        ),
        "metric_unit": ("元", "2024年度 合并利润表 单位：元", 0),
    }
    orig_quote, orig_idx = fields[field_key][1], fields[field_key][2]
    fields[field_key] = (fabricated_value, orig_quote, orig_idx)

    anchored = [
        AnchoredFieldExtraction(
            raw_key=k,
            raw_value=v,
            evidence_quote=q,
            source_chunk_index=idx,
            source_chunk_valid=True,
            source_chunk_content=chunks[idx].content,
            evidence_bbox=list(chunks[idx].bbox),
        )
        for k, (v, q, idx) in fields.items()
    ]
    cleaning_res = report_engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gate_res = ThreeTierGatekeeper(report_engine).evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=chunks,
    )
    assert gate_res.needs_review
    cand = gate_res.field_evaluations[field_key].review_candidate
    assert cand is not None
    assert cand.trigger_tier == "TIER2_GROUNDING"
