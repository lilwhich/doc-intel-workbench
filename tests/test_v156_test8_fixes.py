from __future__ import annotations

import uuid
from pathlib import Path

import pymupdf as fitz
import pytest

from app.schemas.extraction import AnchoredFieldExtraction, ChunkSourceRef
from app.schemas.parsing import BBox, ParsedBlock, ParsedDocument
from app.services.cleaning.engine import (
    DeclarativeCleaningEngine,
    load_mapping_ruleset,
)
from app.services.cleaning.gatekeeper import (
    ThreeTierGatekeeper,
    _is_fiscal_period_anchored,
)
from app.services.ingestion.chunker import _split_markdown_table, chunk_document
from app.services.ingestion.pdf_parser import _extract_deduped_fitz_line_text, parse_pdf
from app.services.retrieval.citation_verifier import (
    CitationVerifier,
    strip_unanswerable_markers,
)
from app.services.retrieval.hybrid_retriever import (
    RetrievedEvidence,
    detect_adaptive_recall_plan,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ==============================================================================
# T8-01 (P0): report_rules.yaml 支持 YYYY-9M + sql_schema_context_v1.txt 引导
# ==============================================================================


def test_t8_01_report_rules_accept_9m_and_reject_invalid_periods() -> None:
    ruleset = load_mapping_ruleset(PROJECT_ROOT / "configs" / "mappings" / "report_rules.yaml")
    engine = DeclarativeCleaningEngine(ruleset)

    # 1. 正向：2025年前三季度 / 2025-9M / 截至2025年9月30日止九個月 全程 0 TIER1_RULE
    for raw_period in ("2025年前三季度", "2025-9M", "截至2025年9月30日止九個月"):
        res = engine.clean_record(
            {
                "entity_name": "富士康工业互联网股份有限公司",
                "fiscal_period": raw_period,
                "metric_name": "营业收入",
                "metric_value": "603,931,430",
                "metric_unit": "千元",
            }
        )
        assert not res.has_errors, f"unexpected errors for {raw_period}: {res.fields}"
        assert res.safe_ledger_values["fiscal_period"] == "2025-9M"
        assert res.safe_ledger_values["metric_value"] == "603931430000.0000"

    # 2. HITL /resolve 单字段再校验接受 2025-9M
    single_ok = engine.clean_single_field("fiscal_period", "2025-9M")
    assert single_ok.status == "SUCCESS"
    assert single_ok.cleaned_value == "2025-9M"

    # 3. 负面：非法期间仍 100% 拦截
    for bad_period in ("2025-13M", "2025-Q5", "2025-3M", "2025-6M", "2025-00"):
        bad = engine.clean_single_field("fiscal_period", bad_period)
        assert bad.status == "FAILED", f"should reject {bad_period}"


def test_t8_01_sql_schema_context_mentions_9m_and_short_name_guard() -> None:
    prompt_text = (
        PROJECT_ROOT / "configs" / "prompts" / "sql_schema_context_v1.txt"
    ).read_text(encoding="utf-8")
    assert "2025-9M" in prompt_text
    assert "YYYY-9M" in prompt_text
    assert "工业富联" in prompt_text
    assert "SELECT DISTINCT entity_name" in prompt_text


# ==============================================================================
# T8-02 (P1): 仅坐标重叠触发重影去重，取消 ±1pt 裁剪外扩与 round(y0/3.0) 分桶
# ==============================================================================


def test_t8_02_mixed_baseline_digits_and_cn_reduplication_never_tear() -> None:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    # 模拟小米 P2：中文字体 y0=320.97 (桶 107) 与数字字体 y0=322.56 (桶 108) 跨 3.0 边界，
    # 且包含连续数字 22.3% / 800G 以及正常中文叠词 “年年”“天天”
    mixed_line = {
        "bbox": (50.0, 320.0, 500.0, 336.0),
        "spans": [
            {
                "bbox": (50.0, 322.56, 80.0, 334.0),
                "chars": [
                    {"c": "2", "bbox": (50.0, 322.56, 56.0, 334.0)},
                    {"c": "0", "bbox": (56.0, 322.56, 62.0, 334.0)},
                    {"c": "2", "bbox": (62.0, 322.56, 68.0, 334.0)},
                    {"c": "5", "bbox": (68.0, 322.56, 74.0, 334.0)},
                ],
            },
            {
                "bbox": (74.0, 320.97, 260.0, 334.0),
                "chars": [
                    {"c": ch, "bbox": (74.0 + i * 10.0, 320.97, 84.0 + i * 10.0, 334.0)}
                    for i, ch in enumerate("年年天天總收入人民幣")
                ],
            },
            {
                "bbox": (180.0, 322.56, 260.0, 334.0),
                "chars": [
                    {"c": ch, "bbox": (180.0 + i * 6.0, 322.56, 186.0 + i * 6.0, 334.0)}
                    for i, ch in enumerate("1,131")
                ],
            },
            {
                "bbox": (215.0, 320.97, 280.0, 334.0),
                "chars": [
                    {"c": ch, "bbox": (215.0 + i * 10.0, 320.97, 225.0 + i * 10.0, 334.0)}
                    for i, ch in enumerate("億元同比增長")
                ],
            },
            {
                "bbox": (280.0, 322.56, 330.0, 334.0),
                "chars": [
                    {"c": ch, "bbox": (280.0 + i * 6.0, 322.56, 286.0 + i * 6.0, 334.0)}
                    for i, ch in enumerate("22.3%")
                ],
            },
        ],
    }

    extracted = _extract_deduped_fitz_line_text(page, mixed_line)
    assert extracted == "2025年年天天總收入人民幣1,131億元同比增長22.3%"

    # 即使真实触发同坐标重影（|dx|=0.25pt < 0.8pt），纯 x0 排序也不撕裂跨基线中英文
    stroke_mixed_line = {
        "bbox": (50.0, 320.0, 320.0, 336.0),
        "spans": [
            {
                "bbox": (50.0, 320.97, 90.0, 334.0),
                "chars": [
                    {"c": "期", "bbox": (50.0, 320.97, 60.0, 334.0)},
                    {"c": "期", "bbox": (50.25, 320.97, 60.25, 334.0)},
                    {"c": "次", "bbox": (62.0, 320.97, 72.0, 334.0)},
                    {"c": "次", "bbox": (62.25, 320.97, 72.25, 334.0)},
                ],
            },
            {
                "bbox": (76.0, 322.56, 120.0, 334.0),
                "chars": [
                    {"c": "2", "bbox": (76.0, 322.56, 82.0, 334.0)},
                    {"c": "2", "bbox": (82.0, 322.56, 88.0, 334.0)},
                    {"c": "%", "bbox": (88.0, 322.56, 96.0, 334.0)},
                ],
            },
        ],
    }
    assert _extract_deduped_fitz_line_text(page, stroke_mixed_line) == "期次22%"
    doc.close()


@pytest.mark.asyncio
async def test_t8_02_tight_line_spacing_no_adjacent_line_bleed(tmp_path: Path) -> None:
    pdf_path = tmp_path / "tight_lines.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # 紧邻两行（含 22.3% 与重叠描边），验证取消 ±1.0pt 裁剪外扩后不抓入相邻行字符
    page.insert_text((50.0, 100.0), "UPPER LINE TEXT 2025", fontsize=10)
    page.insert_text((50.0, 111.5), "TOTAL 22.3% GROWTH 800G", fontsize=10)
    page.insert_text((50.25, 111.5), "TOTAL", fontsize=10)
    doc.save(str(pdf_path))
    doc.close()

    parsed = await parse_pdf(pdf_path, doc_category="financial_report")
    joined = "\n".join(b.content for b in parsed.blocks)
    assert "UPPER LINE TEXT 2025" in joined
    assert "TOTAL 22.3% GROWTH 800G" in joined
    assert "TTOOTT" not in joined


# ==============================================================================
# T8-03 + T8-06: 多子问自适应扩容 + 项目实质条款优先 Prompt 约束
# ==============================================================================


def test_t8_03_t8_06_adaptive_multi_subquestion_plan_and_prompt() -> None:
    # 1. 多问号多子问（如汇文中学 Q17）触发扩展并生成带主体前缀的子问
    q17 = (
        "北京汇文中学朝阳垂杨柳分校物业管理服务竞争性磋商项目的磋商保证金金额是多少？"
        "是否专门面向中小企业或小微企业？是否接受联合体？是否允许分包？"
    )
    p17 = detect_adaptive_recall_plan(q17)
    assert p17.triggered is True
    assert any(r.startswith("multi_subquestion:qmarks=") for r in p17.reasons)
    assert len(p17.sub_clauses) >= 3
    assert any("是否接受联合体" in c and "北京汇文中学" in c for c in p17.sub_clauses)

    # 2. 单问号但 >= 3 个并列子项连接词（如 Q11/Q14）同样触发
    q14 = (
        "文化润疆建设项目单一来源采购文件的合同履约期限、项目建设期限、"
        "投标保证金以及开标时间分别是如何规定的？"
    )
    p14 = detect_adaptive_recall_plan(q14)
    assert p14.triggered is True
    assert any(r.startswith("multi_subquestion:enum=") for r in p14.reasons)

    # 3. 负面：简单单问库外题不得误触发多子问扩展
    ood = "请问腾讯控股2025年第三季度的总收入和微信及WeChat合并月活跃账户数是多少？"
    p_ood = detect_adaptive_recall_plan(ood)
    assert p_ood.triggered is False

    # 4. rag_answer_v1.txt 包含项目实质约定 vs 通用政策条文防反向误导约束
    rag_prompt = (PROJECT_ROOT / "configs" / "prompts" / "rag_answer_v1.txt").read_text(
        encoding="utf-8"
    )
    assert "项目实质约定" in rag_prompt
    assert "联合体" in rag_prompt


# ==============================================================================
# T8-04 (P1 裁减后): 嵌套括号单位 / 千分位百分比 / 表组单位联动 / 期间归一守住 0.55 底线
# ==============================================================================


def _make_ev(
    cite_key: str,
    content: str,
    *,
    doc_id: uuid.UUID | None = None,
    file_name: str = "demo.pdf",
    page_num: int = 1,
    table_group_id: str | None = None,
) -> RetrievedEvidence:
    return RetrievedEvidence(
        cite_key=cite_key,
        chunk_id=uuid.uuid4(),
        doc_id=doc_id or uuid.uuid4(),
        file_name=file_name,
        doc_category="financial_report",
        chunk_type="table",
        page_num=page_num,
        section_title="财务摘要",
        context_prefix=f"[文件: {file_name} | 章节: 财务摘要 | 页码: P{page_num}]",
        content=content,
        bbox=[BBox(page=page_num, x0=0.1, y0=0.1, x1=0.9, y1=0.5).to_dict()],
        table_group_id=table_group_id,
    )


def test_t8_04_nested_paren_unit_and_thousands_percent_and_same_page_unit() -> None:
    verifier = CitationVerifier(min_fuzzy_score=0.55)

    # 1. 小米 P1 嵌套括号单位（人民幣（「人民幣」）百萬元，除非另有說明）
    ev_xm = _make_ev(
        "C1",
        "未經審核截至以下日期止三個月\n"
        "2025年 9月30日（人民幣（「人民幣」）百萬元，除非另有說明）\n"
        "| 收入 | 113,120.7 | 92,506.5 | 22.3% |\n"
        "| 毛利 | 25,936.2 | 18,881.4 | 37.4% |",
        file_name="01-小米集团2025年第三季度业绩公告繁体.pdf",
    )
    ok_xm = verifier.verify(
        answer_text="收入为人民币113,120.7百萬元 [C1]。毛利为人民币25,936.2百萬元 [C1]。",
        evidences=[ev_xm],
    )
    assert ok_xm.verified_count == 1
    assert ok_xm.dropped_count == 0
    assert ok_xm.uncited_answer is False

    # 负面：篡改 1 位数字仍 100% 拦截
    bad_xm = verifier.verify(
        answer_text="收入为人民币113,120.9百萬元 [C1]。",
        evidences=[ev_xm],
    )
    assert bad_xm.verified_count == 0
    assert bad_xm.dropped_count == 1

    # 2. 千分位百分比 2,700% 不被截断成 700%，且可匹配 27倍；错误幅值 2,800% 仍拦截
    ev_800g = _make_ev(
        "C1",
        "800G交换机三季度单季同比增长超27倍。",
        file_name="03-工业富联2025年第三季度报告.pdf",
        page_num=2,
    )
    ok_pct = verifier.verify(
        answer_text="800G交换机单季同比增长超27倍（即同比增幅超过2,700%）[C1]。",
        evidences=[ev_800g],
    )
    assert ok_pct.verified_count == 1

    bad_pct = verifier.verify(
        answer_text="800G交换机单季同比增长超27倍（即同比增幅超过2,800%）[C1]。",
        evidences=[ev_800g],
    )
    assert bad_pct.verified_count == 0
    assert "2,800%" in (bad_pct.citations[0].drop_reason or "")

    # 负面：800% 绝不能命中 800000
    ev_800k = _make_ev("C1", "项目预算金额为 800000 元。", page_num=1)
    bad_800 = verifier.verify(answer_text="同比增长 800% [C1]。", evidences=[ev_800k])
    assert bad_800.verified_count == 0

    # 3. 同文档同页/同表组表外单位联动（禁止跨文档借用）
    doc_a = uuid.uuid4()
    doc_b = uuid.uuid4()
    ev_unit_a = _make_ev(
        "C2",
        "合并现金流量表\n单位：千元 币种：人民币",
        doc_id=doc_a,
        file_name="03-工业富联2025年第三季度报告.pdf",
        page_num=11,
        table_group_id="tbl_cf",
    )
    ev_tbl_a = _make_ev(
        "C1",
        "| 项目 | 2025年前三季度（1-9月） | 2024年前三季度（1-9月） |\n"
        "| 经营活动产生的现金流量净额 | -4,140,570 | 4,151,615 |",
        doc_id=doc_a,
        file_name="03-工业富联2025年第三季度报告.pdf",
        page_num=11,
        table_group_id="tbl_cf",
    )
    ok_cf = verifier.verify(
        answer_text="经营活动产生的现金流量净额为 -4,140,570千元 [C1]。",
        evidences=[ev_tbl_a, ev_unit_a],
    )
    assert ok_cf.verified_count == 1

    # 跨文档严禁借用单位
    ev_unit_other_doc = _make_ev("C2", "单位：千元 币种：人民币", doc_id=doc_b, page_num=11)
    bad_cross_doc = verifier.verify(
        answer_text="经营活动产生的现金流量净额为 -4,140,570千元 [C1]。",
        evidences=[ev_tbl_a, ev_unit_other_doc],
    )
    assert bad_cross_doc.verified_count == 0


def test_t8_04_period_canonicalization_fixes_q07_while_holding_055_floor() -> None:
    verifier = CitationVerifier(min_fuzzy_score=0.55)
    ev_q07 = _make_ev(
        "C1",
        "单位：千元\n币种：人民币\n"
        "| 项目 | 本报告期 | 本报告期比上年同期增减变动幅度(%) "
        "| 年初至报告期末 | 年初至报告期末比上年同期增减变动幅度(%) |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 营业收入 | 243,171,777 | 42.81 | 603,931,430 | 38.40 |\n"
        "| 归属于上市公司股东的净利润 | 10,373,411 | 62.04 | 22,486,768 | 48.52 |\n"
        "| 基本每股收益（元/股） | 0.52 | 62.50 | 1.13 | 48.68 |",
        file_name="03-工业富联2025年第三季度报告.pdf",
        page_num=1,
    )
    answer = (
        "1. 营业收入：\n"
        "- 2025年第三季度（本报告期单季）：243,171,777千元 [C1]\n"
        "- 2025年前三季度（年初至报告期末）：603,931,430千元 [C1]\n"
        "2. 归属于上市公司股东的净利润：\n"
        "- 2025年第三季度（本报告期单季）：10,373,411千元 [C1]\n"
        "- 2025年前三季度（年初至报告期末）：22,486,768千元 [C1]\n"
        "3. 基本每股收益：\n"
        "- 2025年第三季度（本报告期单季）：0.52元/股 [C1]\n"
        "- 2025年前三季度（年初至报告期末）：1.13元/股 [C1]"
    )
    res = verifier.verify(answer_text=answer, evidences=[ev_q07])
    assert res.verified_count == 1
    assert res.dropped_count == 0
    assert res.uncited_answer is False

    # 负面底线 1：严禁把 fuzzy_score 下限降到 0.40（无依据改写且单数值被张冠李戴仍被拦截）
    wrong_year = verifier.verify(
        answer_text="- 2024年第三季度：243,171,777千元 [C1]。",
        evidences=[ev_q07],
    )
    assert wrong_year.verified_count == 0

    wrong_prose = verifier.verify(
        answer_text="该公司海外工厂扩建研发中心并新增三条汽车电子产线 [C1]。",
        evidences=[ev_q07],
    )
    assert wrong_prose.verified_count == 0
    assert "LOW_SOURCE_GROUNDING" in (wrong_prose.citations[0].drop_reason or "")


# ==============================================================================
# T8-05 (P1 裁减后): 港股三/九个月与跨行日期 + 上年度末（严禁上期末 / 严禁拆行放宽）
# ==============================================================================


def test_t8_05_hkex_split_headers_and_prior_fy_end_with_strict_guardrails() -> None:
    # 1. 小米 P33 损益表：截至9月30日止三個月 / 截至9月30日止九個月 + 2025年
    p33 = (
        "| | | 未經審核 | | 未經審核 | |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| | | 截至9月30日止三個月 | | 截至9月30日止九個月 | |\n"
        "| | 附註 | 2025年 | 2024年 | 2025年 | 2024年 |\n"
        "| 收入 | 2 | 113,120,734 | 92,506,541 | 340,370,162 | 256,901,191 |"
    )
    assert _is_fiscal_period_anchored("2025年第三季度", p33, doc_fiscal_period="2025-Q3")
    assert _is_fiscal_period_anchored("2025年前三季度", p33, doc_fiscal_period="2025-Q3")
    assert not _is_fiscal_period_anchored("2023年第三季度", p33, doc_fiscal_period="2025-Q3")
    assert not _is_fiscal_period_anchored("2025年第二季度", p33, doc_fiscal_period="2025-Q3")

    # 2. 小米 P35 资产负债表跨行日期按列配对（防错配 2024-Q3 / 2025-FY）
    p35 = (
        "| | 附註 | 未經審核 | 經審核 |\n"
        "| --- | --- | --- | --- |\n"
        "| | | 於2025年 | 於2024年 |\n"
        "| | | 9月30日 | 12月31日 |\n"
        "| 資產總額 | | 502,766,504 | 403,155,289 |"
    )
    assert _is_fiscal_period_anchored("2025年9月30日", p35, doc_fiscal_period="2025-Q3")
    assert _is_fiscal_period_anchored("2024年12月31日", p35, doc_fiscal_period="2025-Q3")
    assert not _is_fiscal_period_anchored("2024年9月30日", p35, doc_fiscal_period="2025-Q3")
    assert not _is_fiscal_period_anchored("2025年12月31日", p35, doc_fiscal_period="2025-Q3")

    # 3. 受控 上年度末 / 上年年末 / 上年末 锚定（仅匹配 doc_year - 1 的 FY）
    foxconn_bs = "| 项目 | 本报告期末 | 上年度末 |\n| 总资产 | 447,338,382 | 317,584,791 |"
    assert _is_fiscal_period_anchored("2024年12月31日", foxconn_bs, doc_fiscal_period="2025-Q3")
    assert _is_fiscal_period_anchored("2024-FY", "本期末 上年末 余额", doc_fiscal_period="2025-Q3")
    # 跨两年严禁放行
    assert not _is_fiscal_period_anchored(
        "2023年12月31日", foxconn_bs, doc_fiscal_period="2025-Q3"
    )

    # 4. 严格裁减红线：严禁放行“上期末”（防季报/半年报跨期误放）与格力无年表头早 1 年错抽
    assert not _is_fiscal_period_anchored(
        "2024-FY", "| 项目 | 本期末 | 上期末 |", doc_fiscal_period="2025-H1"
    )
    gree_q1 = "| 项目 | 本报告期 | 上年同期 |\n| 营业收入 | 41,507,000 | 36,364,000 |"
    assert not _is_fiscal_period_anchored("2024-Q1", gree_q1, doc_fiscal_period="2025-Q1")
    assert not _is_fiscal_period_anchored("2024-FY", gree_q1, doc_fiscal_period="2025-Q1")

    # 5. 严格裁减红线：严禁拆行放宽表格 evidence_quote（拼凑表头与远端错误行仍触发 TIER2）
    ruleset = load_mapping_ruleset(PROJECT_ROOT / "configs" / "mappings" / "report_rules.yaml")
    engine = DeclarativeCleaningEngine(ruleset)
    gk = ThreeTierGatekeeper(engine)
    tbl = ChunkSourceRef(
        chunk_index=0,
        chunk_type="table",
        page_num=1,
        content=(
            "| 科目 | 2025年 |\n"
            "| --- | --- |\n"
            "| 营业收入 | 100,000 |\n"
            "| 营业成本 | 60,000 |\n"
            "| 管理费用 | 10,000 |\n"
            "| 研发费用 | 8,000 |\n"
            "| 净利润 | 22,000 |"
        ),
    )
    spliced_quote = "2025年营业收入大幅增长并购重组后达\n22,000"
    clean_r = engine.clean_record(
        {
            "entity_name": "测试股份有限公司",
            "fiscal_period": "2025年",
            "metric_name": "营业收入",
            "metric_value": "22,000",
            "metric_unit": "元",
        }
    )
    anchored = [
        AnchoredFieldExtraction(
            raw_key="entity_name",
            raw_value="测试股份有限公司",
            evidence_quote="测试股份有限公司",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=tbl.content,
        ),
        AnchoredFieldExtraction(
            raw_key="fiscal_period",
            raw_value="2025年",
            evidence_quote="| 科目 | 2025年 |",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=tbl.content,
        ),
        AnchoredFieldExtraction(
            raw_key="metric_name",
            raw_value="营业收入",
            evidence_quote="| 营业收入 | 100,000 |",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=tbl.content,
        ),
        AnchoredFieldExtraction(
            raw_key="metric_value",
            raw_value="22,000",
            evidence_quote=spliced_quote,
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=tbl.content,
        ),
    ]
    gate_res = gk.evaluate_record(
        cleaning_result=clean_r,
        anchored_fields=anchored,
        all_chunks=[tbl],
        doc_fiscal_period="2025-FY",
        doc_file_name="测试股份有限公司2025年年报.pdf",
    )
    assert gate_res.needs_review is True
    assert any(
        c.field_name == "metric_value" and c.trigger_tier == "TIER2_GROUNDING"
        for c in gate_res.review_candidates
    )


# ==============================================================================
# T8-07 (P2 仅前 2 条): 代理机构绝不抽 party_b + 中文括号/“号”编号正则放宽
# ==============================================================================


def test_t8_07_contract_no_cn_brackets_and_agency_prompt_guard() -> None:
    ruleset = load_mapping_ruleset(PROJECT_ROOT / "configs" / "mappings" / "contract_rules.yaml")
    engine = DeclarativeCleaningEngine(ruleset)

    # 1. 正向：合法招标编号（中文方括号、圆括号、末尾“号”）与传统编号全部通过
    for valid_no in (
        "【KRDL】K1-2504055-2",
        "ADCG-DYL(2025)-01 号",
        "HT-2026-001",
        "HXHS-2025-254-C",
        "11010525210200026653-XM001",
    ):
        res = engine.clean_single_field("contract_no", valid_no)
        assert res.status == "SUCCESS", f"expected {valid_no} valid, got {res.error_reason}"

    # 2. 负面：纯中文标签、少于 3 位 ASCII 字母数字、未填写完整前缀仍 100% 拦截
    for bad_no in ("合同编号", "第1号", "暂无编号", "ZCB2024-", "A-1"):
        res = engine.clean_single_field("contract_no", bad_no)
        assert res.status == "FAILED", f"expected {bad_no} rejected"

    # 3. 合同抽取 Prompt 明确禁止招标代理机构填入 party_b
    contract_prompt = (
        PROJECT_ROOT / "configs" / "prompts" / "extract_contract_v1.txt"
    ).read_text(encoding="utf-8")
    assert "招标代理机构" in contract_prompt
    assert "party_b" in contract_prompt


# ==============================================================================
# T8-08 + T8-09 (P2): 多层复合表头继承 / 表前附件与单位绑定 / 残余双标点清洗
# ==============================================================================


def test_t8_08_split_markdown_table_inherits_3_row_composite_headers() -> None:
    rows = [
        "| 序号 | 地区(城市) | 住宿费标准 |  |  | 淡旺季浮动标准建议 |  |  |  |  |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        (
            "| 序号 | 地区(城市) | 部级 | 司局级及相当职级 | 其他人员 "
            "| 旺季期间 | 旺季上浮价 |  |  | 上浮比例 |"
        ),
        (
            "| 序号 | 地区(城市) | 部级 | 司局级及相当职级 | 其他人员 "
            "| 旺季期间 | 部级 | 司局级及相当职级 | 其他人员 | 上浮比例 |"
        ),
    ]
    for idx in range(1, 25):
        rows.append(
            f"| {idx} | 测试城市{idx} | 800 | 490 | 380 | 7-9月 | 960 | 590 | 450 | 20% |"
        )
    sub_tables = _split_markdown_table("\n".join(rows), max_chars=700)
    assert len(sub_tables) >= 2
    for sub in sub_tables:
        sub_lines = sub.splitlines()
        assert "住宿费标准" in sub_lines[0]
        assert "旺季上浮价" in sub_lines[2]
        assert "上浮比例" in sub_lines[3]

    # 负面：单列分组行（如“一、经营活动产生的现金流量：”）严禁误判为子表头
    cf_rows = [
        "| 项目 | 2025年前三季度 | 2024年前三季度 |",
        "| --- | --- | --- |",
        "| 一、经营活动产生的现金流量： |  |  |",
    ] + [f"| 现金流入项{i} | {i * 1000} | {i * 900} |" for i in range(1, 25)]
    cf_subs = _split_markdown_table("\n".join(cf_rows), max_chars=450)
    assert len(cf_subs) >= 2
    assert "一、经营活动产生的现金流量：" not in cf_subs[1]


def test_t8_09_pre_table_appendix_unit_binding_and_double_punctuation_cleanup() -> None:
    b_box = [BBox(page=11, x0=0.1, y0=0.1, x1=0.9, y1=0.2)]
    parsed = ParsedDocument(
        file_type="pdf",
        page_count=11,
        is_scanned=False,
        blocks=[
            ParsedBlock(block_type="text", content="附件1", page_num=11, bbox=b_box),
            ParsedBlock(block_type="text", content="规划平面图", page_num=11, bbox=b_box),
            ParsedBlock(block_type="text", content="附件2", page_num=11, bbox=b_box),
            ParsedBlock(block_type="text", content="物业构成明细", page_num=11, bbox=b_box),
            ParsedBlock(
                block_type="table",
                content="| 类型 | 幢数 |\n| --- | --- |\n| 高层住宅 |  |",
                page_num=11,
                bbox=b_box,
            ),
        ],
    )
    chunks = chunk_document(parsed, "shantou.pdf")
    tbl_chunks = [c for c in chunks if c.chunk_type == "table"]
    txt_chunks = [c for c in chunks if c.chunk_type == "text"]
    assert len(tbl_chunks) == 1
    assert tbl_chunks[0].content.startswith("附件2\n物业构成明细\n")
    # 严禁跨过附件2 吞并附件1
    assert "附件1" not in tbl_chunks[0].content
    assert any("附件1" in c.content and "规划平面图" in c.content for c in txt_chunks)

    # 表前多行单位块（如 单位：千元\n币种：人民币）与较长文本末尾单位声明均绑定到表块
    parsed_fin = ParsedDocument(
        file_type="pdf",
        page_count=1,
        is_scanned=False,
        blocks=[
            ParsedBlock(
                block_type="text",
                content=(
                    "公司负责人：张某\n主管会计工作负责人：李某\n"
                    "合并现金流量表\n2025年1-9月\n单位：千元\n币种：人民币"
                ),
                page_num=1,
                bbox=[BBox(page=1, x0=0.1, y0=0.1, x1=0.9, y1=0.2)],
            ),
            ParsedBlock(
                block_type="table",
                content="| 项目 | 2025年前三季度 |\n| --- | --- |\n| 现金流净额 | -4,140,570 |",
                page_num=1,
                bbox=[BBox(page=1, x0=0.1, y0=0.3, x1=0.9, y1=0.5)],
            ),
        ],
    )
    fin_chunks = chunk_document(parsed_fin, "foxconn.pdf")
    fin_tbl = next(c for c in fin_chunks if c.chunk_type == "table")
    assert "单位：千元" in fin_tbl.content

    # 剥离 [UNANSWERABLE] 后清理残余双标点 “，。”
    raw_ans = "证据中未披露该项目的已签订合同成交金额相关信息，[UNANSWERABLE]。"
    cleaned = strip_unanswerable_markers(raw_ans)
    assert "[UNANSWERABLE]" not in cleaned
    assert "，。" not in cleaned
    assert cleaned.endswith("相关信息。")
