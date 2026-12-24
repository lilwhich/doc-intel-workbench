from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.retrieval.citation_verifier import (
    CitationVerifier,
    prepare_tool_derived_numbers,
)
from tests.test_citation_verifier import _make_evidence

_TABLE = (
    "| 项目 | 金额 | 税率 |\n| --- | --- | --- |\n"
    "| 营业收入 | 2,464,511,000 | 0.0600 |\n| 合同金额 | 1,285,000.00 | 6% |"
)


def _verify(answer: str, content: str = _TABLE, tools: list[object] | None = None):
    return CitationVerifier(min_fuzzy_score=0.3).verify(
        answer_text=answer,
        evidences=[_make_evidence("C1", content)],
        tool_derived_numbers=tools,
    )


# ---------- 正向：确定性 Decimal 等价 ----------


@pytest.mark.parametrize(
    "claim",
    [
        "营业收入为 246,451.10万元 [C1]。",
        "合同金额为 128.5万元 [C1]。",
        "合同金额为 1,285,000.00元 [C1]。",
        "营业收入为 2,464,511,000元 [C1]。",
        "税率为 6% [C1]。",
    ],
)
def test_decimal_unit_equivalence_is_verified(claim: str) -> None:
    summary = _verify(claim)
    assert summary.verified_count == 1, summary.citations[0].drop_reason


def test_rounding_to_displayed_precision_is_verified() -> None:
    content = "| 项目 | 金额 |\n| 营业收入 | 2,464,511,024.69 |"
    assert _verify("营业收入为 246,451.10万元 [C1]。", content).verified_count == 1
    assert _verify("营业收入为 24.65亿元 [C1]。", content).verified_count == 1


def test_percent_vs_decimal_source() -> None:
    content = "| 项目 | 比例 |\n| 税率 | 0.0792 |"
    assert _verify("税率为 7.92% [C1]。", content).verified_count == 1


# ---------- 反幻觉红线：负面篡改必须继续拦截 ----------


@pytest.mark.parametrize(
    "claim",
    [
        "营业收入为 246,452.10万元 [C1]。",  # 改错一位
        "合同金额为 129.5万元 [C1]。",
        "合同金额为 1,295,000.00元 [C1]。",
        "营业收入为 2,464,512,000元 [C1]。",
        "税率为 7% [C1]。",
        "税率为 13% [C1]。",
        "合同编号为 HT-2026-0999 [C1]。",
        "签订日期为 2026-05-06 [C1]。",
    ],
)
def test_tampered_numbers_still_blocked(claim: str) -> None:
    summary = _verify(claim)
    assert summary.verified_count == 0
    assert summary.dropped_count == 1


def test_integer_truncation_rejected() -> None:
    # 128万元 不能被当作 128.5万元 的合法写法（非四舍五入）
    assert _verify("合同金额为 128万元 [C1]。").verified_count == 0


# ---------- 工具派生数值豁免（仅真实工具返回值） ----------


def test_tool_derived_number_exempt_only_when_real() -> None:
    claim = "合计 3,950,000.00 元 [C1]。"
    assert _verify(claim).verified_count == 0
    ok = _verify(claim, tools=[Decimal("3950000.00")])
    assert ok.verified_count == 1


def test_tool_derived_percent_and_ratio() -> None:
    claim = "营业收入同比下降 7.92% [C1]。"
    content = "| 项目 | 说明 |\n| 营业收入同比下降 | 本期较上期变动 |"
    assert _verify(claim, content).verified_count == 0
    assert _verify(claim, content, tools=["-7.92%"]).verified_count == 1
    assert _verify(claim, content, tools=[0.0792]).verified_count == 1
    assert _verify("营业收入同比下降 7.93% [C1]。", content, tools=[0.0792]).verified_count == 0


def test_fabricated_number_not_in_tools_still_blocked() -> None:
    summary = _verify("合计 3,960,000.00 元 [C1]。", tools=[Decimal("3950000.00")])
    assert summary.verified_count == 0


def test_tool_code_exempt() -> None:
    claim = "合同编号为 HT-2026-0999 [C1]。"
    assert _verify(claim).verified_count == 0
    assert _verify(claim, tools=["HT-2026-0999"]).verified_count == 1


def test_prepare_tool_numbers_handles_nested_junk() -> None:
    nums, codes = prepare_tool_derived_numbers([None, True, "abc", "HT-2026-0101", 12])
    assert Decimal(12) in nums
    assert "ht-2026-0101" in codes


def test_unitless_yuan_source_blocks_10000x_yi_hallucination() -> None:
    # 原文无“万元”上下文（金额单位为元），严禁将 1,285,000.00 误放大 10,000 倍匹配 128.5亿元
    summary = _verify("合同金额为 128.5亿元 [C1]。")
    assert summary.verified_count == 0
    assert summary.dropped_count == 1


def test_cjk_adjacent_fabricated_code_is_blocked_as_code_token() -> None:
    summary = _verify("合同HT-2026-9999约定金额为1,285,000.00元 [C1]。")
    assert summary.verified_count == 0
    assert summary.dropped_count == 1
    assert "编号 HT-2026-9999" in (summary.citations[0].drop_reason or "")


def test_clause_ref_anchors_section_title_but_blocks_fabricated_clause() -> None:
    ev = _make_evidence("C1", "| 一线城市 | 北京、上海、广州、深圳 | 600元/晚 |")
    ev.section_title = "第三章 国内差旅住宿与交通报销标准 / 3.1 住宿标准"
    ok = CitationVerifier(min_fuzzy_score=0.3).verify(
        answer_text="条款3.1规定一线城市包含北京、上海、广州、深圳，普通员工600元/晚 [C1]。",
        evidences=[ev],
    )
    assert ok.verified_count == 1

    bad = CitationVerifier(min_fuzzy_score=0.3).verify(
        answer_text="条款9.9规定一线城市包含北京、上海、广州、深圳，普通员工600元/晚 [C1]。",
        evidences=[ev],
    )
    assert bad.verified_count == 0
    assert bad.dropped_count == 1
