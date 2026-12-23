"""
扫描件退化样本与真值生成脚本。

将源电子 PDF 指定页提取干净文本存入 Ground Truth JSON，并将页面渲染为 180-200 DPI 位图，
在固定随机种子下施加灰度化、轻度旋转（±1.5° 以内）、轻微高斯噪点与对比度扰动后，
重新打包为无文本层纯图像 PDF，保证同输入同 seed 产出字节级完全一致。
"""

from __future__ import annotations

import argparse
import io
import json
import time
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pymupdf as fitz
from PIL import Image

DegradationLevel = Literal["light", "medium"]

_PROFILES: dict[DegradationLevel, dict[str, float]] = {
    "light": {
        "max_angle_deg": 0.8,
        "noise_sigma": 4.0,
        "contrast_min": 0.94,
        "contrast_max": 1.05,
        "brightness_shift": 4.0,
    },
    "medium": {
        "max_angle_deg": 1.5,
        "noise_sigma": 8.5,
        "contrast_min": 0.88,
        "contrast_max": 1.08,
        "brightness_shift": 8.0,
    },
}


def _degrade_grayscale_image(
    img: Image.Image,
    *,
    level: DegradationLevel,
    rng: np.random.Generator,
) -> Image.Image:
    profile = _PROFILES[level]
    gray = img.convert("L")

    angle = float(rng.uniform(-profile["max_angle_deg"], profile["max_angle_deg"]))
    rotated = gray.rotate(
        angle,
        resample=Image.Resampling.BICUBIC,
        expand=False,
        fillcolor=255,
    )

    arr = np.asarray(rotated, dtype=np.float32)
    contrast = float(rng.uniform(profile["contrast_min"], profile["contrast_max"]))
    brightness = float(rng.uniform(-profile["brightness_shift"], profile["brightness_shift"]))
    noise = rng.normal(0.0, profile["noise_sigma"], size=arr.shape).astype(np.float32)

    mean_val = 128.0
    degraded = (arr - mean_val) * contrast + mean_val + brightness + noise
    degraded = np.clip(np.rint(degraded), 0, 255).astype(np.uint8)
    return Image.fromarray(degraded, mode="L")


def generate_scanned_pdf(
    *,
    input_pdf: Path,
    output_pdf: Path,
    output_gt: Path,
    start_page: int = 1,
    end_page: int | None = None,
    level: DegradationLevel = "light",
    seed: int = 42,
    dpi: int = 180,
) -> dict[str, Any]:
    if level not in _PROFILES:
        raise ValueError(f"Unsupported level: {level}. Expected 'light' or 'medium'.")
    if not (180 <= dpi <= 200):
        raise ValueError("dpi must be between 180 and 200.")
    if not input_pdf.exists():
        raise FileNotFoundError(f"Source PDF not found: {input_pdf}")

    src_doc = fitz.open(str(input_pdf))
    try:
        if src_doc.is_encrypted or src_doc.needs_pass:
            raise ValueError("Encrypted source PDF is not supported.")
        total_pages = src_doc.page_count
        if total_pages <= 0:
            raise ValueError("Source PDF contains no pages.")

        resolved_end = total_pages if end_page is None else end_page
        if start_page < 1 or resolved_end > total_pages or start_page > resolved_end:
            raise ValueError(
                f"Invalid page range [{start_page}, {resolved_end}] for {total_pages}-page PDF."
            )

        rng = np.random.default_rng(seed)
        gt_pages: list[dict[str, Any]] = []
        degraded_pages: list[Image.Image] = []

        for out_idx, src_page_num in enumerate(range(start_page, resolved_end + 1), start=1):
            src_page = src_doc.load_page(src_page_num - 1)
            raw_text = (src_page.get_text("text") or "").strip()
            gt_pages.append(
                {
                    "page_num": out_idx,
                    "source_page_num": src_page_num,
                    "raw_text": raw_text,
                }
            )

            pix = src_page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
            pil_img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
            degraded_pages.append(_degrade_grayscale_image(pil_img, level=level, rng=rng))
    finally:
        src_doc.close()

    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    # 写入内存缓冲并固定元数据与时间戳，确保同输入同 seed 产出字节级完全一致
    pdf_buffer = io.BytesIO()
    fixed_time = time.gmtime(0)
    degraded_pages[0].save(
        pdf_buffer,
        format="PDF",
        resolution=float(dpi),
        save_all=True,
        append_images=degraded_pages[1:],
        title="doc-intel-scanned-sample",
        author="doc-intel-workbench",
        producer="Pillow",
        creationDate=fixed_time,
        modDate=fixed_time,
    )
    output_pdf.write_bytes(pdf_buffer.getvalue())

    ground_truth: dict[str, Any] = {
        "source_pdf": input_pdf.name,
        "output_pdf": output_pdf.name,
        "level": level,
        "seed": seed,
        "dpi": dpi,
        "page_range": [start_page, resolved_end],
        "pages": gt_pages,
        "expected_fields": {},
    }
    output_gt.parent.mkdir(parents=True, exist_ok=True)
    output_gt.write_text(
        json.dumps(ground_truth, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return ground_truth


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="生成带 Ground Truth 的退化扫描件纯图像 PDF")
    parser.add_argument("-i", "--input", required=True, type=Path, help="源电子 PDF 路径")
    parser.add_argument("--start-page", type=int, default=1, help="起始页码（1-indexed）")
    parser.add_argument("--end-page", type=int, default=None, help="结束页码（含，默认末页）")
    parser.add_argument("-o", "--output-pdf", required=True, type=Path, help="输出扫描件 PDF 路径")
    parser.add_argument(
        "-g", "--output-gt", required=True, type=Path, help="输出 Ground Truth JSON 路径"
    )
    parser.add_argument(
        "--level",
        choices=["light", "medium"],
        default="light",
        help="退化档位（light / medium）",
    )
    parser.add_argument("--seed", type=int, default=42, help="随机种子（保证可复现）")
    parser.add_argument("--dpi", type=int, default=180, help="渲染 DPI（180-200）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    generate_scanned_pdf(
        input_pdf=args.input,
        output_pdf=args.output_pdf,
        output_gt=args.output_gt,
        start_page=args.start_page,
        end_page=args.end_page,
        level=args.level,
        seed=args.seed,
        dpi=args.dpi,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
