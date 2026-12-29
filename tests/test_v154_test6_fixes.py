from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app.schemas.extraction import AnchoredFieldExtraction, ChunkSourceRef
from app.services.agent.intent_router import decide_route
from app.services.cleaning.engine import DeclarativeCleaningEngine, load_mapping_ruleset
from app.services.cleaning.gatekeeper import (
    ThreeTierGatekeeper,
    _is_fiscal_period_anchored,
)
from app.services.cleaning.registry import (
    infer_document_fiscal_period,
    normalize_fiscal_period,
    resolve_relative_fiscal_period,
)
from app.services.ingestion.pdf_parser import _extract_fitz_borderless_tables

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ==============================================================================
# T6-01: 跨文档财务对比与单位换算强特征路由（避免掉入快路径被扁平门控误拒答）
# ==============================================================================


def test_t6_01_router_routes_cross_doc_comparison_and_unit_conversion_to_slow() -> None:
    q25 = (
        "对比中国平安、海康威视、五粮液2024年以及宁德时代2025年第三季度的"
        "营业收入（统一换算为亿元）。"
    )
    d25 = decide_route(q25, borderline_policy="conservative_slow")
    assert d25["final_route"] == "slow"
    assert "calc_explicit" in d25["matched"]
    assert "multi_entity_compare" in d25["matched"]

    # 即使不含“换算/多少倍”，多主体财务指标对比也应直达慢路径 Agent
    d_cmp = decide_route("横向对比比亚迪和格力电器2025年上半年的营业收入与净利润")
    assert d_cmp["final_route"] == "slow"
    assert "multi_entity_compare" in d_cmp["matched"]

    # 负面用例：普通单文档制度条款比较与事实查询仍走快路径，不被误伤
    d_policy = decide_route("比较南京大学市内交通费的两种报销方式有什么区别？")
    assert d_policy["final_route"] == "fast"
    d_fact = decide_route("中国平安2024年年度报告摘要的审计机构是什么？")
    assert d_fact["final_route"] == "fast"


# ==============================================================================
# T6-02: A 股分季度无年表头（第一季度..第四季度）在匹配文档基年时放行，错年仍 100% 拦截
# ==============================================================================


def test_t6_02_fiscal_period_anchoring_allows_doc_year_quarters_and_blocks_wrong_year() -> None:
    quarterly_table = (
        "单位：元\n"
        "| 项目 | 第一季度 | 第二季度 | 第三季度 | 第四季度 |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 营业收入 | 34,832,906,762.77 | 15,815,119,815.88 "
        "| 17,267,553,533.60 | 21,259,598,210.45 |"
    )

    # 正向：2024-FY 文档内，第一~第四季度表头与 2024年第一~四季度 精确锚定
    for cn_q in ("2024年第一季度", "2024年第二季度", "2024年第三季度", "2024年第四季度"):
        assert _is_fiscal_period_anchored(
            cn_q,
            quarterly_table,
            doc_fiscal_period="2024-FY",
        )

    # 负面：错抽为早一年（2023年第一季度）时必须严格拒绝
    assert not _is_fiscal_period_anchored(
        "2023年第一季度",
        quarterly_table,
        doc_fiscal_period="2024-FY",
    )

    # 负面回归（test5 格力错年防线）：2025-H1 文档表头含“本报告期 / 上年同期”，
    # 模型把本报告期错抽为 2024年上半年 / 2023年上半年 仍必须 100% 拦截！
    gree_table = (
        "| 项目 | 本报告期 | 上年同期 |\n"
        "| --- | --- | --- |\n"
        "| 营业收入 | 97,324,925,988.20 | 99,783,116,496.59 |"
    )
    assert _is_fiscal_period_anchored("2025年上半年", gree_table, doc_fiscal_period="2025-H1")
    assert not _is_fiscal_period_anchored("2024年上半年", gree_table, doc_fiscal_period="2025-H1")
    assert not _is_fiscal_period_anchored("2023年上半年", gree_table, doc_fiscal_period="2025-H1")


def test_t6_02_gatekeeper_evaluate_record_clears_quarter_false_alarm_with_doc_period() -> None:
    ruleset = load_mapping_ruleset(PROJECT_ROOT / "configs" / "mappings" / "report_rules.yaml")
    engine = DeclarativeCleaningEngine(ruleset)
    gatekeeper = ThreeTierGatekeeper(engine)

    chunk = ChunkSourceRef(
        chunk_index=0,
        chunk_type="table",
        page_num=3,
        content=(
            "单位：元\n"
            "| 杭州海康威视数字技术股份有限公司 | 第一季度（已重述） | 第二季度（已重述） |\n"
            "| --- | --- | --- |\n"
            "| 营业收入 | 17,817,550,424.43 | 23,391,545,781.93 |"
        ),
    )
    raw_fields = [
        ("entity_name", "杭州海康威视数字技术股份有限公司", "杭州海康威视数字技术股份有限公司"),
        ("fiscal_period", "2024年第一季度", "第一季度（已重述）"),
        ("metric_name", "营业收入", "营业收入"),
        ("metric_value", "17,817,550,424.43", "营业收入 17,817,550,424.43"),
        ("metric_unit", "元", "单位：元"),
    ]
    from app.services.cleaning.engine import RawFieldInput

    cleaning_res = engine.clean_record(
        [RawFieldInput(raw_key=k, raw_value=v) for k, v, _q in raw_fields]
    )
    anchored = [
        AnchoredFieldExtraction(
            raw_key=k,
            raw_value=v,
            evidence_quote=q,
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=chunk.content,
        )
        for k, v, q in raw_fields
    ]

    # 传入 doc_fiscal_period="2024-FY" -> 0 告警
    res_ok = gatekeeper.evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
        doc_fiscal_period="2024-FY",
    )
    assert res_ok.needs_review is False

    # 若文档基年不匹配（模拟错年 2025-FY 文档错抽 2024-Q1）-> 仍触发 TIER2 告警
    res_wrong_year = gatekeeper.evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
        doc_fiscal_period="2025-FY",
    )
    assert res_wrong_year.needs_review is True
    assert any(
        c.field_name == "fiscal_period" and c.trigger_tier == "TIER2_GROUNDING"
        for c in res_wrong_year.review_candidates
    )


# ==============================================================================
# T6-03: 港股繁体三季报文件名推断、9M/年初至报告期末归一化、无横线对齐表 PyMuPDF 回退
# ==============================================================================


def test_t6_03_quarter_filename_inference_and_9m_period_normalization() -> None:
    assert infer_document_fiscal_period("05-宁德时代2025三季报H股繁体.pdf") == "2025-Q3"
    assert infer_document_fiscal_period("某某公司2025一季報.pdf") == "2025-Q1"
    assert infer_document_fiscal_period("宁德时代2025年第三季度報告.pdf") == "2025-Q3"

    # 9M / 前三季度标准化（含繁体）
    assert normalize_fiscal_period("2025年前三季度") == "2025-9M"
    assert normalize_fiscal_period("2025年1-9月") == "2025-9M"
    assert normalize_fiscal_period("2025-9M") == "2025-9M"
    assert normalize_fiscal_period("截至2025年9月30日止九個月") == "2025-9M"

    # 相对期间“年初至報告期末”映射至 2025-9M
    assert resolve_relative_fiscal_period("年初至報告期末", "2025-Q3") == "2025-9M"
    assert resolve_relative_fiscal_period("本報告期", "2025-Q3") == "2025-Q3"
    assert resolve_relative_fiscal_period("年初至报告期末", "2025-H1") == "2025-H1"

    # 繁体三季报“年初至報告期末”表头与 2025年前三季度 锚定
    hk_table = (
        "| 項目 | 本報告期 | 年初至報告期末 |\n"
        "| --- | --- | --- |\n"
        "| 營業收入（千元） | 104,185,734 | 283,071,987 |"
    )
    assert _is_fiscal_period_anchored("2025年前三季度", hk_table, doc_fiscal_period="2025-Q3")
    assert _is_fiscal_period_anchored("2025年第三季度", hk_table, doc_fiscal_period="2025-Q3")
    assert not _is_fiscal_period_anchored("2024年前三季度", hk_table, doc_fiscal_period="2025-Q3")


def test_t6_03_extract_fitz_borderless_tables_filters_valid_and_rejects_prose() -> None:
    class _FakeTable:
        def __init__(self, bbox, grid):
            self.bbox = bbox
            self._grid = grid

        def extract(self):
            return self._grid

    class _FakePage:
        rect = SimpleNamespace(x0=0.0, y0=0.0, width=600.0, height=800.0)

        def find_tables(self):
            return SimpleNamespace(
                tables=[
                    # 有效财报对齐表
                    _FakeTable(
                        (40.0, 100.0, 560.0, 320.0),
                        [
                            ["項目", "本報告期", "年初至\n報告期末"],
                            ["營業收入（千元）", "104,185,734", "283,071,987"],
                            ["歸母淨利潤（千元）", "18,548,970", "49,034,109"],
                        ],
                    ),
                    # 无数字纯文本伪表 -> 必须被 _is_valid_borderless_table 剔除
                    _FakeTable(
                        (40.0, 400.0, 560.0, 500.0),
                        [
                            ["重要提示", "说明"],
                            ["本报告未经审计", "以中文版本为准"],
                        ],
                    ),
                ]
            )

    tables = _extract_fitz_borderless_tables(_FakePage(), page_num=2)
    assert len(tables) == 1
    assert tables[0].bbox.page == 2
    assert len(tables[0].grid) == 3
    assert tables[0].grid[0][2] == "年初至報告期末"
    assert tables[0].grid[1][1] == "104,185,734"
