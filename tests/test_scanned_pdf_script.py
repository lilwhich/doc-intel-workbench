from __future__ import annotations

import json
from pathlib import Path

import pymupdf as fitz
import pytest

from app.services.ingestion.ocr_router import StubOCRProvider
from app.services.ingestion.pdf_parser import parse_pdf
from scripts.make_scanned_pdf import generate_scanned_pdf, main
from tests.conftest import build_complex_table_pdf, build_encrypted_pdf


def test_make_scanned_pdf_zero_text_layer_and_deterministic_seed(tmp_path: Path) -> None:
    src_pdf = build_complex_table_pdf(tmp_path / "source.pdf")
    out_pdf_1 = tmp_path / "scan_1.pdf"
    out_gt_1 = tmp_path / "gt_1.json"
    out_pdf_2 = tmp_path / "scan_2.pdf"
    out_gt_2 = tmp_path / "gt_2.json"

    gt1 = generate_scanned_pdf(
        input_pdf=src_pdf,
        output_pdf=out_pdf_1,
        output_gt=out_gt_1,
        start_page=1,
        end_page=1,
        level="light",
        seed=2026,
        dpi=180,
    )
    gt2 = generate_scanned_pdf(
        input_pdf=src_pdf,
        output_pdf=out_pdf_2,
        output_gt=out_gt_2,
        start_page=1,
        end_page=1,
        level="light",
        seed=2026,
        dpi=180,
    )

    assert out_pdf_1.exists() and out_gt_1.exists()
    # 验证 PyMuPDF 提取文本字符数为 0（纯图像无文本层）
    doc = fitz.open(str(out_pdf_1))
    try:
        assert doc.page_count == 1
        assert len((doc.load_page(0).get_text("text") or "").strip()) == 0
    finally:
        doc.close()

    # 验证 Ground Truth JSON 完整且原文非空
    loaded_gt = json.loads(out_gt_1.read_text(encoding="utf-8"))
    assert loaded_gt == gt1
    assert len(loaded_gt["pages"]) == 1
    assert "987654.32" in loaded_gt["pages"][0]["raw_text"]
    assert "expected_fields" in loaded_gt

    # 同一输入 + 同一 seed 两次运行产出字节级完全一致
    assert out_pdf_1.read_bytes() == out_pdf_2.read_bytes()
    assert gt1["pages"] == gt2["pages"]


@pytest.mark.asyncio
async def test_cli_medium_level_scanned_pdf_triggers_ocr_branch(tmp_path: Path) -> None:
    src_pdf = build_complex_table_pdf(tmp_path / "source_med.pdf")
    out_pdf = tmp_path / "scan_med.pdf"
    out_gt = tmp_path / "gt_med.json"

    exit_code = main(
        [
            "--input",
            str(src_pdf),
            "--start-page",
            "1",
            "--end-page",
            "1",
            "--output-pdf",
            str(out_pdf),
            "--output-gt",
            str(out_gt),
            "--level",
            "medium",
            "--seed",
            "99",
            "--dpi",
            "200",
        ]
    )
    assert exit_code == 0

    stub = StubOCRProvider(page_texts={1: "扫描件识别文本"})
    parsed = await parse_pdf(out_pdf, ocr_provider=stub)
    assert parsed.is_scanned is True
    assert stub.called_pages == [1]


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


def test_make_scanned_pdf_rejects_invalid_page_range(tmp_path: Path) -> None:
    src_pdf = build_complex_table_pdf(tmp_path / "source.pdf")
    with pytest.raises(ValueError, match="page range"):
        generate_scanned_pdf(
            input_pdf=src_pdf,
            output_pdf=tmp_path / "o.pdf",
            output_gt=tmp_path / "g.json",
            start_page=2,
            end_page=1,
        )
    with pytest.raises(ValueError, match="page range"):
        generate_scanned_pdf(
            input_pdf=src_pdf,
            output_pdf=tmp_path / "o.pdf",
            output_gt=tmp_path / "g.json",
            start_page=1,
            end_page=5,
        )


def test_make_scanned_pdf_rejects_invalid_level_and_dpi(tmp_path: Path) -> None:
    src_pdf = build_complex_table_pdf(tmp_path / "source.pdf")
    with pytest.raises(ValueError, match="level"):
        generate_scanned_pdf(
            input_pdf=src_pdf,
            output_pdf=tmp_path / "o.pdf",
            output_gt=tmp_path / "g.json",
            level="extreme",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="dpi"):
        generate_scanned_pdf(
            input_pdf=src_pdf,
            output_pdf=tmp_path / "o.pdf",
            output_gt=tmp_path / "g.json",
            dpi=72,
        )


def test_make_scanned_pdf_rejects_missing_and_encrypted_source(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        generate_scanned_pdf(
            input_pdf=tmp_path / "missing.pdf",
            output_pdf=tmp_path / "o.pdf",
            output_gt=tmp_path / "g.json",
        )

    enc = build_encrypted_pdf(tmp_path / "enc.pdf")
    with pytest.raises(ValueError, match="Encrypted"):
        generate_scanned_pdf(
            input_pdf=enc,
            output_pdf=tmp_path / "o.pdf",
            output_gt=tmp_path / "g.json",
        )
