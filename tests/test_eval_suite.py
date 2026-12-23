from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.calibrate_rerank_threshold import (
    DEFAULT_THRESHOLDS,
    choose_recommended_rerank_threshold,
    format_calibration_markdown_table,
    scan_rerank_thresholds,
)
from eval.eval_ablation import (
    DEFAULT_DATASET_PATH,
    compute_variant_metrics,
    evaluate_answer_facts,
    format_ablation_markdown_report,
    load_checkpoint,
    run_ablation,
    stratified_sample_questions,
)

# ---------------- 100 题分层数据集结构完整性测试 ----------------


def test_benchmark_dataset_has_exact_100_stratified_questions() -> None:
    data = json.loads(DEFAULT_DATASET_PATH.read_text(encoding="utf-8"))
    questions = data["questions"]
    assert len(questions) == 100

    layer_counts: dict[str, int] = {}
    seen_ids: set[str] = set()
    for q in questions:
        qid = str(q["id"]).strip()
        assert qid, "题号不能为空"
        assert qid not in seen_ids, f"存在重复题号: {qid}"
        seen_ids.add(qid)

        qtext = str(q["question"]).strip()
        assert len(qtext) >= 8, f"题干过短或为空: {qid}"

        layer = str(q["layer"])
        layer_counts[layer] = layer_counts.get(layer, 0) + 1

        if layer in ("L1", "L2", "L3"):
            assert q["expected_refusal"] is False, f"{qid} 应为可答题"
            assert (q.get("expected_facts") or q.get("expected_numbers")), f"{qid} 缺少真值断言"
        elif layer in ("L4", "L5"):
            assert q["expected_refusal"] is True, f"{qid} 应为拒答题"
            assert q["expected_route"] == "REFUSED"

    assert layer_counts == {"L1": 25, "L2": 25, "L3": 20, "L4": 15, "L5": 15}


def test_stratified_sampling_preserves_layer_proportions_and_handles_boundaries() -> None:
    data = json.loads(DEFAULT_DATASET_PATH.read_text(encoding="utf-8"))
    questions = data["questions"]

    s40 = stratified_sample_questions(questions, 40)
    assert len(s40) == 40
    counts40 = {
        lyr: sum(1 for q in s40 if q["layer"] == lyr)
        for lyr in ("L1", "L2", "L3", "L4", "L5")
    }
    assert counts40 == {"L1": 10, "L2": 10, "L3": 8, "L4": 6, "L5": 6}

    # 边界：None / 超出总数 / 0
    assert len(stratified_sample_questions(questions, None)) == 100
    assert len(stratified_sample_questions(questions, 200)) == 100
    assert stratified_sample_questions(questions, 0) == []


# ---------------- 确定性指标计算（正向 + 负面边界） ----------------


def test_evaluate_answer_facts_numeric_units_and_negative_cases() -> None:
    # 万元单位换算 + 千分位 + 负百分比文字表述
    res_ok = evaluate_answer_facts(
        answer_text="合同金额为128.5万元，2024年营业总收入同比下降7.92%，食品业占比72.76%。",
        expected_facts=["食品业"],
        expected_numbers=["1285000", "-7.92", "72.76"],
        is_refused=False,
    )
    assert res_ok["passed"] is True
    assert res_ok["hit_ratio"] == 1.0

    # 负面：拒答时即使原文含数字也判不通过
    res_refused = evaluate_answer_facts(
        answer_text="[UNANSWERABLE] 1285000 食品业",
        expected_facts=["食品业"],
        expected_numbers=["1285000"],
        is_refused=True,
    )
    assert res_refused["passed"] is False
    assert res_refused["hit_ratio"] == 0.0

    # 负面：篡改数值（差额超出容差）必须判失败
    res_wrong_num = evaluate_answer_facts(
        answer_text="食品业营收为 1,500,000,000.00 元",
        expected_facts=["食品业"],
        expected_numbers=["1793140500.79"],
        is_refused=False,
    )
    assert res_wrong_num["passed"] is False
    assert "1793140500.79" in res_wrong_num["missing_numbers"]


def test_compute_variant_metrics_exact_formulas() -> None:
    records = [
        # L1 命中，2 条引用全过
        {
            "layer": "L1",
            "expected_refusal": False,
            "is_refused": False,
            "refusal_layer": None,
            "fact_passed": True,
            "verified_count": 2,
            "dropped_count": 0,
            "uncited_answer": False,
            "latency_ms": 1000,
            "total_tokens": 1000,
            "error": None,
        },
        # L2 误拒（False Refusal）
        {
            "layer": "L2",
            "expected_refusal": False,
            "is_refused": True,
            "refusal_layer": "LAYER1_RERANK_GATE",
            "fact_passed": False,
            "verified_count": 0,
            "dropped_count": 0,
            "uncited_answer": False,
            "latency_ms": 400,
            "total_tokens": 0,
            "error": None,
        },
        # L3 命中但 1 条引用被拦截
        {
            "layer": "L3",
            "expected_refusal": False,
            "is_refused": False,
            "refusal_layer": None,
            "fact_passed": True,
            "verified_count": 1,
            "dropped_count": 1,
            "uncited_answer": False,
            "latency_ms": 2000,
            "total_tokens": 2000,
            "error": None,
        },
        # L4 Layer 1 零 LLM 短路
        {
            "layer": "L4",
            "expected_refusal": True,
            "is_refused": True,
            "refusal_layer": "LAYER1_RERANK_GATE",
            "fact_passed": False,
            "verified_count": 0,
            "dropped_count": 0,
            "uncited_answer": False,
            "latency_ms": 300,
            "total_tokens": 0,
            "error": None,
        },
        # L5 Layer 2 拒答失败（漏拦幻觉）
        {
            "layer": "L5",
            "expected_refusal": True,
            "is_refused": False,
            "refusal_layer": None,
            "fact_passed": False,
            "verified_count": 0,
            "dropped_count": 0,
            "uncited_answer": True,
            "latency_ms": 1500,
            "total_tokens": 1200,
            "error": None,
        },
    ]
    m = compute_variant_metrics(records)
    assert m["l1_accuracy"] == 1.0
    assert m["l2_accuracy"] == 0.0
    assert m["l3_accuracy"] == 1.0
    assert m["overall_answerable_accuracy"] == round(2 / 3, 4)
    assert m["false_refusal_rate"] == round(1 / 3, 4)
    assert m["refusal_accuracy"] == 0.5
    assert m["l4_layer1_short_circuit_rate"] == 1.0
    assert m["citation_verified_rate"] == 0.75  # 3 / (3 + 1)
    assert m["uncited_rate"] == round(1 / 3, 4)  # 3 non-refused, 1 uncited
    assert m["p50_latency_ms"] == 1000


# ---------------- 阈值标定扫描与边界测试 ----------------


def test_rerank_threshold_scan_picks_optimal_inflection_and_handles_edge_cases() -> None:
    samples = [
        # 50 个库内正样本（分数 0.72 ~ 0.95）
        *[
            {
                "id": f"P{i}",
                "layer": "L1",
                "is_out_of_domain": False,
                "top_rerank_score": 0.72 + (i % 20) * 0.01,
            }
            for i in range(50)
        ],
        # 15 个库外负样本（分数 0.20 ~ 0.52）
        *[
            {
                "id": f"N{i}",
                "layer": "L4",
                "is_out_of_domain": True,
                "top_rerank_score": 0.20 + i * 0.022,
            }
            for i in range(15)
        ],
    ]
    report = scan_rerank_thresholds(samples, thresholds=DEFAULT_THRESHOLDS)
    assert report["in_domain_count"] == 50
    assert report["out_of_domain_count"] == 15
    # 0.55 / 0.60 / 0.65 / 0.70 均满足 FRR=0% 且 short_circuit=100%，中位数稳健落点应 >= 0.55
    assert 0.55 <= report["recommended_min_rerank_score"] <= 0.65
    md = format_calibration_markdown_table(report)
    assert "**RECOMMENDED**" in md

    # 负面边界：空分数（None）按拒答/拦截统计，且所有档位 FRR > 2% 时仍返回安全最低误杀档
    edge_samples = [
        {"id": "P1", "layer": "L1", "is_out_of_domain": False, "top_rerank_score": None},
        {"id": "N1", "layer": "L4", "is_out_of_domain": True, "top_rerank_score": None},
    ]
    edge_report = scan_rerank_thresholds(edge_samples, thresholds=(0.40, 0.60))
    assert edge_report["thresholds"][0]["out_of_domain_short_circuited"] == 1
    assert edge_report["thresholds"][0]["in_domain_false_refusals"] == 1
    assert choose_recommended_rerank_threshold([]) == 0.55


# ---------------- 全 100 题离线 Stub 消融与断点续跑测试 ----------------


@pytest.mark.asyncio
async def test_full_100_question_ablation_stub_and_checkpoint_resume(tmp_path: Path) -> None:
    ckpt = tmp_path / "ablation.jsonl"
    json_out = tmp_path / "ablation.json"
    md_out = tmp_path / "ablation.md"

    # 第一轮跑 v1, v3（全 100 题）
    r1 = await run_ablation(
        variants=["v1", "v3"],
        limit=None,
        resume=False,
        checkpoint_path=ckpt,
        json_output_path=json_out,
        md_output_path=md_out,
        stub_mode=True,
    )
    assert r1["meta"]["sample_size"] == 100
    assert len(load_checkpoint(ckpt)) == 200

    # 第二轮开启 resume=True 跑全量 v1,v2,v3,v4：v1/v3 应直接复用断点不重复追加
    lines_before = len(ckpt.read_text(encoding="utf-8").splitlines())
    assert lines_before == 200

    r2 = await run_ablation(
        variants=["v1", "v2", "v3", "v4"],
        limit=None,
        resume=True,
        checkpoint_path=ckpt,
        json_output_path=json_out,
        md_output_path=md_out,
        stub_mode=True,
    )
    lines_after = len(ckpt.read_text(encoding="utf-8").splitlines())
    assert lines_after == 400  # 仅新增 v2(100) + v4(100)
    assert json_out.is_file()
    assert md_out.is_file()

    # 门禁：V4 全面优于 V1
    m1 = r2["variants"]["v1"]["metrics"]
    m4 = r2["variants"]["v4"]["metrics"]
    assert m4["overall_answerable_accuracy"] > m1["overall_answerable_accuracy"]
    assert m4["l3_accuracy"] > m1["l3_accuracy"]
    assert m4["refusal_accuracy"] > m1["refusal_accuracy"]
    assert "V4: Full System" in format_ablation_markdown_report(r2)

    # 负面：非法 variant 必须抛 ValueError
    with pytest.raises(ValueError, match="Unsupported variant"):
        await run_ablation(variants=["v99"], stub_mode=True)
