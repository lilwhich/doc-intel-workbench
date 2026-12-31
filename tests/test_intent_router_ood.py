from __future__ import annotations

import json
from pathlib import Path

from app.services.agent.intent_router import ROUTER_VERSION, decide_route

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OOD_DATASET_PATH = PROJECT_ROOT / "eval" / "datasets" / "router_ood_eval_v1.json"
INDOMAIN_DATASET_PATH = PROJECT_ROOT / "eval" / "datasets" / "rag_agent_eval_v1.json"


def _load_ood_questions() -> list[dict]:
    data = json.loads(OOD_DATASET_PATH.read_text(encoding="utf-8"))
    return data["questions"]


def test_ood_dataset_integrity_and_balance() -> None:
    questions = _load_ood_questions()
    assert len(questions) == 30
    slow_items = [q for q in questions if q["expected_path"] == "slow"]
    fast_items = [q for q in questions if q["expected_path"] == "fast"]
    assert len(slow_items) == 15
    assert len(fast_items) == 15
    assert len({q["id"] for q in questions}) == 30


def test_router_v2_ood_precision_recall_and_latency_gates() -> None:
    """
    在 30 题自然口语化 OOD 对抗集上验证泛化路由表现：
    - 严禁逐题硬编码，允许少量极端口语隐喻误路由（如实记录在 v1.2-router-ood-report.md）；
    - 设定工程门禁：总体准确率 >= 85%，Slow 精确率 >= 90%，Slow 召回率 >= 80%，单次决策 < 20ms。
    """
    questions = _load_ood_questions()
    tp = fp = tn = fn = 0
    max_latency_us = 0

    for item in questions:
        decision = decide_route(item["question"])
        assert decision["router_version"] == ROUTER_VERSION
        assert "borderline" in decision
        assert "suppressed" in decision
        max_latency_us = max(max_latency_us, int(decision["latency_us"]))

        pred = decision["path"]
        exp = item["expected_path"]
        if exp == "slow" and pred == "slow":
            tp += 1
        elif exp == "fast" and pred == "slow":
            fp += 1
        elif exp == "fast" and pred == "fast":
            tn += 1
        else:
            fn += 1

    accuracy = (tp + tn) / len(questions)
    slow_precision = tp / (tp + fp) if (tp + fp) else 0.0
    slow_recall = tp / (tp + fn) if (tp + fn) else 0.0

    assert accuracy >= 0.85, f"OOD accuracy too low: {accuracy:.3f}"
    assert slow_precision >= 0.90, f"OOD slow precision too low: {slow_precision:.3f} (fp={fp})"
    assert slow_recall >= 0.80, f"OOD slow recall too low: {slow_recall:.3f} (fn={fn})"
    assert max_latency_us < 20_000, f"Router latency exceeded 20ms: {max_latency_us}us"


def test_doc_quote_suppressor_prevents_false_slow_on_policy_text_queries() -> None:
    clause_queries = [
        "审批制度里关于超过 200 万的条款原文是怎么写的？",
        "管理办法中对复核状态和审批级别的划分原则具体怎么规定的？",
        "制度原文里规定什么情况下合同台账状态会被标记为待复核？",
        "合同违约金的计算公式在文档第几条？",
    ]
    for q in clause_queries:
        d = decide_route(q)
        assert d["path"] == "fast", (q, d)


def test_generalized_colloquial_comparison_and_math_route_to_slow() -> None:
    colloquial_slow = [
        "食品比电商多卖了多少，按公司规矩超这个数归谁管？",
        "哪份单子金额最大、比最小的那份高几倍？",
        "这几笔签下来的单子加起来一共多少钱？",
        "三个人去上海出差住四晚，按公司标准报销上限能批下来多少钱？",
        "用负债除以总资产，看看公司杠杆率大概在百分之多少？",
    ]
    for q in colloquial_slow:
        d = decide_route(q)
        assert d["path"] == "slow", (q, d)


def test_borderline_flag_marks_gray_zone_queries_for_optional_llm_confirm() -> None:
    d = decide_route("有没有哪几家供应商的单子现在还卡在人工确认环节没放行？")
    assert d["path"] == "fast"
    assert d["borderline"] is True


def test_indomain_100_benchmark_has_no_regression() -> None:
    ds = json.loads(INDOMAIN_DATASET_PATH.read_text(encoding="utf-8"))["questions"]
    correct = sum(
        1
        for q in ds
        if decide_route(q["question"])["path"] == ("slow" if q["layer"] == "L3" else "fast")
    )
    assert correct >= 98, f"In-domain regression: {correct}/100"


def test_gross_profit_lookup_stays_fast_while_margin_calc_routes_slow() -> None:
    """单文档查询“毛利”属于查表事实走快路径，只有“毛利率”计算才触发慢路径。"""
    d_lookup = decide_route(
        "腾讯控股2025年第三季度的总收入、毛利和期内盈利分别是多少？",
        borderline_policy="conservative_slow",
    )
    assert d_lookup["final_route"] == "fast"
    assert "calc_explicit" not in d_lookup["matched"]

    d_margin = decide_route(
        "请计算腾讯控股2025年第三季度的毛利率是多少？",
        borderline_policy="conservative_slow",
    )
    assert d_margin["final_route"] == "slow"
    assert "calc_explicit" in d_margin["matched"]
