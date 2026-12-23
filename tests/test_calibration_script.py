from __future__ import annotations

import json
from pathlib import Path

from eval.eval_extraction import (
    DEFAULT_DATASET_PATH,
    format_calibration_table,
    run_calibration,
)


def test_calibration_runs_all_4_thresholds_and_meets_recall_redline(tmp_path: Path) -> None:
    out_report = tmp_path / "calibration_report.json"
    report = run_calibration(
        dataset_path=DEFAULT_DATASET_PATH,
        output_path=out_report,
    )

    assert report["sample_count"] >= 20
    rows = report["thresholds"]
    assert [r["min_fuzzy_score"] for r in rows] == [0.75, 0.80, 0.85, 0.90]
    assert all(r["total_fields"] >= 100 for r in rows)

    rec = report["recommended_min_fuzzy_score"]
    rec_row = next(r for r in rows if r["min_fuzzy_score"] == rec)
    assert rec_row["error_recall"] >= 0.95
    assert 0.15 <= rec_row["manual_review_rate"] <= 0.25

    assert out_report.exists()
    parsed = json.loads(out_report.read_text(encoding="utf-8"))
    assert parsed["recommended_min_fuzzy_score"] == rec

    table = format_calibration_table(report)
    assert "**RECOMMENDED**" in table
    for th in ("0.75", "0.80", "0.85", "0.90"):
        assert th in table
