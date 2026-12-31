from __future__ import annotations

import uuid

from app.services.retrieval.citation_verifier import CitationVerifier, is_layer2_unanswerable
from app.services.retrieval.hybrid_retriever import RetrievedEvidence


def _make_evidence(
    cite_key: str,
    content: str,
    *,
    context_prefix: str = "[文件: demo.pdf | 章节: 测试章节 | 页码: P1]",
    page_num: int = 1,
    section_title: str = "测试章节",
) -> RetrievedEvidence:
    return RetrievedEvidence(
        cite_key=cite_key,
        chunk_id=uuid.uuid4(),
        doc_id=uuid.uuid4(),
        file_name="demo.pdf",
        doc_category="financial_report",
        chunk_type="table",
        page_num=page_num,
        section_title=section_title,
        context_prefix=context_prefix,
        content=content,
        bbox=[{"page": page_num, "x0": 0.08, "y0": 0.12, "x1": 0.92, "y1": 0.45}],
        rerank_score=0.92,
    )


# ---------------- 正向用例 ----------------


def test_valid_table_citation_verifies_with_bbox_and_high_grounding() -> None:
    ev1 = _make_evidence(
        "C1",
        (
            "| 项目 | 食品业 | 电商业 | 合计 |\n"
            "| --- | --- | --- | --- |\n"
            "| 营业收入 | 1,793,140,500.79 | 699,379,566.36 | 2,464,511,024.69 |"
        ),
        page_num=127,
        section_title="2024年分部信息",
    )
    verifier = CitationVerifier(min_fuzzy_score=0.55)
    summary = verifier.verify(
        answer_text=(
            "2024年食品业营业收入为 1,793,140,500.79 元，"
            "电商业营业收入为 699,379,566.36 元 [C1]。"
        ),
        evidences=[ev1],
    )
    assert summary.verified_count == 1
    assert summary.dropped_count == 0
    assert summary.uncited_answer is False
    item = summary.citations[0]
    assert item.verified is True
    assert item.page_num == 127
    assert len(item.bbox) == 1
    assert item.fuzzy_score is not None and item.fuzzy_score >= 0.55


def test_cocited_brackets_verify_across_combined_sources() -> None:
    ev1 = _make_evidence("C1", "甲方为星河科技有限公司，合同生效日期为2026-01-05。")
    ev2 = _make_evidence("C2", "合同总金额为 1,205,000.00 元，增值税税率为 6%。", page_num=2)
    verifier = CitationVerifier(min_fuzzy_score=0.55)
    summary = verifier.verify(
        answer_text=(
            "甲方为星河科技有限公司，生效日期2026-01-05，"
            "总金额1,205,000.00元，税率6% [C1, C2]。"
        ),
        evidences=[ev1, ev2],
    )
    assert summary.verified_count == 2
    assert summary.dropped_count == 0


def test_layer2_unanswerable_clears_citations() -> None:
    ev1 = _make_evidence("C1", "广西区内收入 1,000,000.00 元，广西区外收入 1,464,511,024.69 元。")
    answer = "[UNANSWERABLE] 现有年报仅披露广西区内与广西区外收入，未单独披露广东省营业收入。"
    assert is_layer2_unanswerable(answer) is True
    summary = CitationVerifier().verify(
        answer_text=answer,
        evidences=[ev1],
        is_refused=True,
        refusal_layer="LAYER2_LLM_ABSTAIN",
    )
    assert summary.is_refused is True
    assert summary.refusal_layer == "LAYER2_LLM_ABSTAIN"
    assert summary.citations == []
    assert summary.uncited_answer is False


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


def test_fabricated_citation_c99_is_dropped_out_of_pool() -> None:
    ev1 = _make_evidence("C1", "审计机构名称：永拓会计师事务所（特殊普通合伙）。")
    summary = CitationVerifier().verify(
        answer_text="审计机构为永拓会计师事务所 [C99]。",
        evidences=[ev1],
    )
    assert summary.verified_count == 0
    assert summary.dropped_count == 1
    assert summary.citations[0].cite_key == "C99"
    assert summary.citations[0].verified is False
    assert summary.citations[0].drop_reason == "CHUNK_ID_NOT_IN_RETRIEVED_POOL"
    assert summary.uncited_answer is True


def test_tampered_amount_and_date_and_rate_are_dropped_by_numeric_hard_check() -> None:
    ev1 = _make_evidence(
        "C1",
        "合同编号 HT-2026-001，合同总金额 1,205,000.00 元，税率 6%，生效日期 2026-01-05。",
    )
    verifier = CitationVerifier(min_fuzzy_score=0.55)

    # 篡改 1 位金额数字
    s_amt = verifier.verify(
        answer_text="合同总金额为 1,206,000.00 元 [C1]。",
        evidences=[ev1],
    )
    assert s_amt.dropped_count == 1
    assert "NUMERIC_MISMATCH_IN_SOURCE" in (s_amt.citations[0].drop_reason or "")

    # 篡改税率
    s_rate = verifier.verify(
        answer_text="合同适用税率为 13% [C1]。",
        evidences=[ev1],
    )
    assert s_rate.dropped_count == 1
    assert "NUMERIC_MISMATCH_IN_SOURCE" in (s_rate.citations[0].drop_reason or "")

    # 篡改日期
    s_date = verifier.verify(
        answer_text="合同生效日期为 2027-01-05 [C1]。",
        evidences=[ev1],
    )
    assert s_date.dropped_count == 1
    assert "NUMERIC_MISMATCH_IN_SOURCE" in (s_date.citations[0].drop_reason or "")


def test_unrelated_claim_and_context_prefix_only_claim_are_dropped() -> None:
    # context_prefix 含“差旅报销管理办法”，但原始 content 讲的是审计机构
    ev1 = _make_evidence(
        "C1",
        "审计机构名称：永拓会计师事务所（特殊普通合伙），审计意见：带强调事项段的无保留意见。",
        context_prefix="[文件: 差旅报销管理办法.pdf | 章节: 一线城市住宿报销标准 | 页码: P1]",
    )
    verifier = CitationVerifier(min_fuzzy_score=0.55)

    # 仅命中 context_prefix 而不在原始 content 中 -> 必须拦截
    s_prefix = verifier.verify(
        answer_text="差旅报销管理办法规定了一线城市住宿报销标准 [C1]。",
        evidences=[ev1],
    )
    assert s_prefix.verified_count == 0
    assert s_prefix.dropped_count == 1
    assert "LOW_SOURCE_GROUNDING" in (s_prefix.citations[0].drop_reason or "")


def test_uncited_non_refused_answer_sets_uncited_flag() -> None:
    ev1 = _make_evidence("C1", "公司年度营业收入为 2,464,511,024.69 元。")
    summary = CitationVerifier().verify(
        answer_text="公司年度营业收入表现稳健。",
        evidences=[ev1],
    )
    assert summary.verified_count == 0
    assert summary.dropped_count == 0
    assert summary.uncited_answer is True


def test_duplicate_cite_key_all_pass_deduplicates_and_keeps_min_fuzzy_score() -> None:
    ev1 = _make_evidence(
        "C1",
        (
            "| 项目 | 食品业 | 电商业 | 合计 |\n"
            "| --- | --- | --- | --- |\n"
            "| 营业收入 | 1,793,140,500.79 | 699,379,566.36 | 2,464,511,024.69 |"
        ),
        page_num=11,
        section_title="2024年分部信息",
    )
    verifier = CitationVerifier(min_fuzzy_score=0.55)
    # 两个句子均引用 [C1]（含兼容反引号），其中一句词面略低但均达标
    answer = (
        "2024年食品业营业收入为 1,793,140,500.79 元 `[C1]`。\n"
        "此外报告还披露电商业实现营业收入 699,379,566.36 元 [C1]。"
    )
    summary = verifier.verify(answer_text=answer, evidences=[ev1])
    assert len(summary.citations) == 1
    assert summary.verified_count == 1
    assert summary.dropped_count == 0
    assert summary.sentence_verified_count == 2
    assert summary.sentence_dropped_count == 0
    assert summary.citations[0].cite_key == "C1"
    assert summary.citations[0].verified is True
    assert summary.citations[0].drop_reason is None
    assert summary.citations[0].fuzzy_score is not None
    # 确认保留两句中的最低 fuzzy_score
    s1 = verifier.verify(
        answer_text="2024年食品业营业收入为 1,793,140,500.79 元 [C1]。",
        evidences=[ev1],
    ).citations[0].fuzzy_score
    s2 = verifier.verify(
        answer_text="此外报告还披露电商业实现营业收入 699,379,566.36 元 [C1]。",
        evidences=[ev1],
    ).citations[0].fuzzy_score
    assert s1 is not None and s2 is not None
    assert summary.citations[0].fuzzy_score == min(s1, s2)


def test_duplicate_cite_key_one_pass_one_fail_merges_to_failed_with_reasons() -> None:
    ev1 = _make_evidence(
        "C1",
        (
            "| 项目 | 食品业 | 电商业 | 合计 |\n"
            "| --- | --- | --- | --- |\n"
            "| 营业收入 | 1,793,140,500.79 | 699,379,566.36 | 2,464,511,024.69 |"
        ),
        page_num=11,
    )
    verifier = CitationVerifier(min_fuzzy_score=0.55)
    # 第 1 句真实无误，第 2 句篡改电商业数字（699,379,566.36 -> 799,379,566.36）
    answer = (
        "食品业营业收入为 1,793,140,500.79 元 [C1]。\n"
        "电商业营业收入为 799,379,566.36 元 [C1]。"
    )
    summary = verifier.verify(answer_text=answer, evidences=[ev1])
    assert len(summary.citations) == 1
    assert summary.verified_count == 0
    assert summary.dropped_count == 1
    assert summary.sentence_verified_count == 1
    assert summary.sentence_dropped_count == 1
    assert summary.uncited_answer is True
    merged = summary.citations[0]
    assert merged.cite_key == "C1"
    assert merged.verified is False
    assert "NUMERIC_MISMATCH_IN_SOURCE" in (merged.drop_reason or "")
    assert "799,379,566.36" in (merged.drop_reason or "")


def test_isolated_report_year_anchors_metadata_while_dates_amounts_stay_strict() -> None:
    """M2.5 备忘回归：原文仅有签署年份 2025，章节含 2024 年年度财务报告，问句提及 2024年年报应放行；
    但完整日期与金额篡改仍须 100% 严格拦截。
    """
    ev_audit = RetrievedEvidence(
        cite_key="C2",
        chunk_id=uuid.uuid4(),
        doc_id=uuid.uuid4(),
        file_name="黑芝麻年报-精华版11页.pdf",
        doc_category="financial_report",
        chunk_type="table",
        page_num=1,
        section_title="2024 年年度财务报告 / 一、审计报告",
        context_prefix=(
            "[文件: 黑芝麻年报-精华版11页.pdf | "
            "章节: 2024 年年度财务报告 / 一、审计报告 | 页码: P1]"
        ),
        content=(
            "| 审计意见类型 | 带强调事项段的无保留意见 |\n"
            "| --- | --- |\n"
            "| 审计报告签署日期 | 2025年04月24日 |\n"
            "| 审计机构名称 | 永拓会计师事务所（特殊普通合伙） |\n"
            "| 审计报告文号 | 永证审字（2025）第110019号 |"
        ),
        bbox=[{"page": 1, "x0": 0.086, "y0": 0.251, "x1": 0.896, "y1": 0.348}],
        rerank_score=0.87,
    )
    verifier = CitationVerifier(min_fuzzy_score=0.55)

    # 1. 正向：2024 来自 section_title，实体与审计意见完全吻合 -> 放行通过
    ok = verifier.verify(
        answer_text=(
            "南方黑芝麻2024年年报的审计机构名称为永拓会计师事务所（特殊普通合伙）[C2]，"
            "审计意见类型为带强调事项段的无保留意见[C2]。"
        ),
        evidences=[ev_audit],
    )
    assert ok.verified_count == 1
    assert ok.dropped_count == 0
    assert ok.citations[0].verified is True

    # 2. 负面：完整日期篡改（2025年04月24日 -> 2025年05月01日）必须 100% 拦截
    bad_date = verifier.verify(
        answer_text="永拓会计师事务所于2025年05月01日签署带强调事项段的无保留意见审计报告[C2]。",
        evidences=[ev_audit],
    )
    assert bad_date.verified_count == 0
    assert bad_date.dropped_count == 1
    assert "NUMERIC_MISMATCH_IN_SOURCE" in (bad_date.citations[0].drop_reason or "")

    # 3. 负面：伪造既不在原文也不在标题的孤立年份（2021）必须拦截
    bad_year = verifier.verify(
        answer_text="南方黑芝麻2021年年报审计机构为永拓会计师事务所（特殊普通合伙）[C2]。",
        evidences=[ev_audit],
    )
    assert bad_year.verified_count == 0
    assert bad_year.dropped_count == 1

    # 4. 负面：金额篡改仍严格 100% 拦截（即使 section_title 含 2024）
    ev_rev = _make_evidence(
        "C1",
        "公司实现营业收入 246,451.10 万元。",
        page_num=2,
    )
    bad_amt = verifier.verify(
        answer_text="公司实现营业收入 246,999.10 万元 [C1]。",
        evidences=[ev_rev],
    )
    assert bad_amt.verified_count == 0
    assert bad_amt.dropped_count == 1
    assert "NUMERIC_MISMATCH_IN_SOURCE" in (bad_amt.citations[0].drop_reason or "")


def test_traditional_hkex_unit_split_date_and_verified_multi_fact_synthesis() -> None:
    """
    结构性误杀修复验证：
    1. 港股繁体无括号列头单位（人民幣百萬元）与简体百万元/亿元换算统一对齐；
    2. 跨行资产负债表日期表头（於2025年...9月30日）合法放行，篡改日期仍 100% 拦截；
    3. 含 >=2 个原文直接锚定硬事实的表格改写总结句免受词面 0.55 假阳性误杀，
       而纯文字无事实幻觉或篡改任一数值仍严格拦截。
    """
    ev_hk = _make_evidence(
        "C1",
        (
            "| 項目 | 人民幣百萬元 | 人民幣百萬元 |\n"
            "| --- | --- | --- |\n"
            "| 總收入 | 192,869 | 167,193 |\n"
            "| 毛利 | 108,798 | 88,828 |\n"
            "| 期內盈利 | 64,943 | 53,983 |\n"
            "於2025 年 | 於2024 年\n9 月30 日 | 12 月31 日\n"
            "| 資產總額 | 2,073,272 | 1,780,995 |"
        ),
        page_num=5,
    )
    verifier = CitationVerifier(min_fuzzy_score=0.55)

    # 1. 繁体列头单位 + 简体换算亿元 + 跨行日期表头均通过
    ok_hk = verifier.verify(
        answer_text=(
            "截至2025年9月30日，公司资产总额为2,073,272百万元，"
            "当季总收入192,869百万元（约1,928.69亿元），毛利108,798百万元 [C1]。"
        ),
        evidences=[ev_hk],
    )
    assert ok_hk.verified_count == 1
    assert ok_hk.dropped_count == 0

    # 2. 跨行日期表头下篡改日期（9月29日）仍 100% 拦截
    bad_hk_date = verifier.verify(
        answer_text="截至2025年9月29日，公司资产总额为2,073,272百万元 [C1]。",
        evidences=[ev_hk],
    )
    assert bad_hk_date.verified_count == 0
    assert "NUMERIC_MISMATCH_IN_SOURCE" in (bad_hk_date.citations[0].drop_reason or "")

    # 3. 含 >=2 个直接锚定硬事实但自然语言改写导致模糊分介于 0.42~0.55 时通过；
    #    但若其中一个数字被篡改仍 100% 拦截
    ev_tbl = _make_evidence(
        "C2",
        "| 指标 | 2024年 | 同比 |\n| --- | --- | --- |\n"
        "| 营业收入 | 146,695百万元 | -10.93% |\n"
        "| 归母净利润 | 44,508百万元 | -4.19% |",
        page_num=16,
    )
    ok_synth = verifier.verify(
        answer_text=(
            "该银行当年录得营收146,695百万元，较上年下滑10.93%，"
            "股东应占净利为44,508百万元，降幅4.19% [C2]。"
        ),
        evidences=[ev_tbl],
    )
    assert ok_synth.verified_count == 1

    bad_synth = verifier.verify(
        answer_text=(
            "该银行当年录得营收146,695百万元，较上年下滑10.93%，"
            "股东应占净利为44,999百万元，降幅4.19% [C2]。"
        ),
        evidences=[ev_tbl],
    )
    assert bad_synth.verified_count == 0
    assert "NUMERIC_MISMATCH_IN_SOURCE" in (bad_synth.citations[0].drop_reason or "")
