from __future__ import annotations

import argparse
import json
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT, get_settings
from app.schemas.extraction import AnchoredFieldExtraction, ChunkSourceRef
from app.services.cleaning.engine import (
    DeclarativeCleaningEngine,
    RawFieldInput,
    load_mapping_ruleset,
)
from app.services.cleaning.gatekeeper import ThreeTierGatekeeper

DEFAULT_DATASET_PATH = PROJECT_ROOT / "eval" / "datasets" / "extraction_calibration.json"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "eval" / "reports" / "extraction_calibration_report.json"
DEFAULT_THRESHOLDS: tuple[Decimal, ...] = (
    Decimal("0.75"),
    Decimal("0.80"),
    Decimal("0.85"),
    Decimal("0.90"),
)


def _load_engines() -> dict[str, DeclarativeCleaningEngine]:
    settings = get_settings()
    return {
        "contract": DeclarativeCleaningEngine(
            load_mapping_ruleset(settings.mappings_dir / settings.contract_rules_file)
        ),
        "financial_report": DeclarativeCleaningEngine(
            load_mapping_ruleset(settings.mappings_dir / settings.report_rules_file)
        ),
    }


def _evaluate_threshold(
    samples: list[dict[str, Any]],
    engines: dict[str, DeclarativeCleaningEngine],
    threshold: Decimal,
) -> dict[str, Any]:
    total_fields = 0
    true_error_fields = 0
    flagged_fields = 0
    tp = 0
    fp = 0
    fn = 0

    for sample in samples:
        doc_category = str(sample["doc_category"])
        engine = engines[doc_category]
        gatekeeper = ThreeTierGatekeeper(engine, min_fuzzy_score=threshold)

        chunks = [
            ChunkSourceRef(
                chunk_index=int(c["chunk_index"]),
                chunk_type=str(c.get("chunk_type", "text")),
                section_title=str(c.get("section_title", "")),
                content=str(c["content"]),
                page_num=int(c.get("page_num", 1)),
                bbox=list(c.get("bbox", [])),
                ocr_confidence=(
                    Decimal(str(c["ocr_confidence"]))
                    if c.get("ocr_confidence") is not None
                    else None
                ),
            )
            for c in sample["chunks"]
        ]
        chunk_map = {c.chunk_index: c for c in chunks}

        records_data = sample["records"]
        batch_raw_inputs: list[list[RawFieldInput]] = []
        batch_anchored: list[list[AnchoredFieldExtraction]] = []
        batch_truth: list[dict[str, bool]] = []

        for rec in records_data:
            raw_inputs: list[RawFieldInput] = []
            anchored_list: list[AnchoredFieldExtraction] = []
            for f in rec["extracted_fields"]:
                raw_inputs.append(RawFieldInput(raw_key=f["raw_key"], raw_value=f["raw_value"]))
                c_idx = int(f["source_chunk_index"])
                chunk = chunk_map.get(c_idx)
                anchored_list.append(
                    AnchoredFieldExtraction(
                        raw_key=f["raw_key"],
                        raw_value=f["raw_value"],
                        evidence_quote=str(f.get("evidence_quote", "")),
                        source_chunk_index=c_idx,
                        source_chunk_valid=chunk is not None,
                        source_chunk_content=chunk.content if chunk is not None else None,
                        evidence_bbox=list(chunk.bbox) if chunk is not None else [],
                        ocr_confidence=chunk.ocr_confidence if chunk is not None else None,
                        second_sample_value=f.get("second_sample_value"),
                        dual_sampled=bool(f.get("dual_sampled", False)),
                    )
                )
            batch_raw_inputs.append(raw_inputs)
            batch_anchored.append(anchored_list)
            batch_truth.append(
                {str(k): bool(v) for k, v in rec.get("field_is_error", {}).items()}
            )

        if doc_category == "financial_report":
            cleaning_results = engine.clean_batch(batch_raw_inputs)
        else:
            cleaning_results = [engine.clean_record(r) for r in batch_raw_inputs]

        for cleaning_res, anchored_list, truth_map in zip(
            cleaning_results, batch_anchored, batch_truth, strict=True
        ):
            gate_res = gatekeeper.evaluate_record(
                cleaning_result=cleaning_res,
                anchored_fields=anchored_list,
                all_chunks=chunks,
            )
            for field_name, is_true_error in truth_map.items():
                total_fields += 1
                if is_true_error:
                    true_error_fields += 1
                ev = gate_res.field_evaluations.get(field_name)
                is_flagged = bool(ev is not None and ev.needs_review)
                if is_flagged:
                    flagged_fields += 1
                if is_true_error and is_flagged:
                    tp += 1
                elif not is_true_error and is_flagged:
                    fp += 1
                elif is_true_error and not is_flagged:
                    fn += 1

    recall = (
        (Decimal(tp) / Decimal(true_error_fields)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        if true_error_fields > 0
        else Decimal("1.0000")
    )
    review_rate = (
        (Decimal(flagged_fields) / Decimal(total_fields)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        if total_fields > 0
        else Decimal("0.0000")
    )
    precision = (
        (Decimal(tp) / Decimal(flagged_fields)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        if flagged_fields > 0
        else Decimal("1.0000")
    )

    return {
        "min_fuzzy_score": float(threshold),
        "total_fields": total_fields,
        "true_error_fields": true_error_fields,
        "flagged_fields": flagged_fields,
        "true_positives": tp,
        "false_positives": fp,
        "false_negatives": fn,
        "error_recall": float(recall),
        "manual_review_rate": float(review_rate),
        "precision": float(precision),
    }


def choose_recommended_threshold(rows: list[dict[str, Any]]) -> float:
    """
    自动选择拐点推荐阈值：
    1. 优先筛选错误拦截召回率 >= 0.95 且人工复核率落在 [0.15, 0.25] 的档位，取人工复核率最低者；
    2. 其次筛选错误拦截召回率 >= 0.95 的档位，取人工复核率最低者；
    3. 兜底取错误拦截召回率最高者。
    """
    ideal = [
        r
        for r in rows
        if r["error_recall"] >= 0.95 and 0.15 <= r["manual_review_rate"] <= 0.25
    ]
    if ideal:
        best = min(ideal, key=lambda r: (r["manual_review_rate"], -r["error_recall"]))
        return float(best["min_fuzzy_score"])

    qualified = [r for r in rows if r["error_recall"] >= 0.95]
    if qualified:
        best = min(qualified, key=lambda r: (r["manual_review_rate"], -r["error_recall"]))
        return float(best["min_fuzzy_score"])

    best = max(rows, key=lambda r: (r["error_recall"], -r["manual_review_rate"]))
    return float(best["min_fuzzy_score"])


def run_calibration(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    output_path: Path | None = DEFAULT_REPORT_PATH,
    thresholds: tuple[Decimal, ...] = DEFAULT_THRESHOLDS,
) -> dict[str, Any]:
    raw_dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    samples: list[dict[str, Any]] = raw_dataset["samples"]
    engines = _load_engines()

    results = [_evaluate_threshold(samples, engines, th) for th in thresholds]
    recommended = choose_recommended_threshold(results)

    report = {
        "dataset_version": raw_dataset.get("version", "1.0"),
        "sample_count": len(samples),
        "recommended_min_fuzzy_score": recommended,
        "thresholds": results,
    }

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return report


def format_calibration_table(report: dict[str, Any]) -> str:
    rec = report["recommended_min_fuzzy_score"]
    lines = [
        (
            "| min_fuzzy_score | 总字段数 | 真实错误数 | 拦截错误(TP) | 误报(FP) "
            "| 漏拦(FN) | 错误拦截召回率 | 人工复核率 | 精确率 | 推荐 |"
        ),
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for row in report["thresholds"]:
        mark = "**RECOMMENDED**" if row["min_fuzzy_score"] == rec else ""
        lines.append(
            f"| {row['min_fuzzy_score']:.2f} "
            f"| {row['total_fields']} "
            f"| {row['true_error_fields']} "
            f"| {row['true_positives']} "
            f"| {row['false_positives']} "
            f"| {row['false_negatives']} "
            f"| {row['error_recall'] * 100:.2f}% "
            f"| {row['manual_review_rate'] * 100:.2f}% "
            f"| {row['precision'] * 100:.2f}% "
            f"| {mark} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="三层门控 min_fuzzy_score 阈值标定脚本")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT_PATH)
    args = parser.parse_args()

    report = run_calibration(dataset_path=args.dataset, output_path=args.output)
    print(f"标定数据集样本数: {report['sample_count']}")
    print(format_calibration_table(report))
    print(f"\n推荐拐点阈值 min_fuzzy_score = {report['recommended_min_fuzzy_score']:.2f}")
    print(f"JSON 报告已落盘至: {args.output}")


if __name__ == "__main__":
    main()
