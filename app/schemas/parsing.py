from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class BBox(BaseModel):
    """归一化边界框：左上角原点，严格满足 [0, 1] 与 x0 < x1, y0 < y1。"""

    page: int = Field(ge=1)
    x0: float = Field(ge=0.0, le=1.0)
    y0: float = Field(ge=0.0, le=1.0)
    x1: float = Field(ge=0.0, le=1.0)
    y1: float = Field(ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_order(self) -> BBox:
        if not (self.x0 < self.x1 and self.y0 < self.y1):
            raise ValueError(
                f"Invalid bbox coordinates: x0={self.x0}, y0={self.y0}, x1={self.x1}, y1={self.y1}"
            )
        return self

    def to_dict(self) -> dict[str, int | float]:
        return {
            "page": self.page,
            "x0": self.x0,
            "y0": self.y0,
            "x1": self.x1,
            "y1": self.y1,
        }


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def normalize_bbox(
    page: int,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    page_width: float,
    page_height: float,
    *,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
) -> BBox | None:
    """将页面绝对坐标归一化并钳位到 [0.0, 1.0]，过滤零面积或反向框。"""
    if page < 1 or page_width <= 0 or page_height <= 0:
        return None
    nx0 = round(_clamp01((x0 - origin_x) / page_width), 6)
    ny0 = round(_clamp01((y0 - origin_y) / page_height), 6)
    nx1 = round(_clamp01((x1 - origin_x) / page_width), 6)
    ny1 = round(_clamp01((y1 - origin_y) / page_height), 6)
    if not (nx0 < nx1 and ny0 < ny1):
        return None
    return BBox(page=page, x0=nx0, y0=ny0, x1=nx1, y1=ny1)


def full_page_bbox(page: int) -> BBox:
    return BBox(page=page, x0=0.0, y0=0.0, x1=1.0, y1=1.0)


class ParsedBlock(BaseModel):
    block_type: Literal["heading", "text", "table", "ocr_block"]
    content: str
    page_num: int = Field(ge=1)
    bbox: list[BBox] = Field(default_factory=list)
    heading_level: int | None = Field(default=None, ge=1, le=6)
    section_hint: str | None = None
    ocr_confidence: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("1"))


class ParsedDocument(BaseModel):
    file_type: Literal["pdf", "docx", "xlsx"]
    page_count: int = Field(ge=1)
    is_scanned: bool = False
    blocks: list[ParsedBlock] = Field(default_factory=list)


class ChunkDraft(BaseModel):
    chunk_index: int = Field(ge=0)
    section_title: str = ""
    chunk_type: Literal["text", "table", "ocr_block", "structured_summary"]
    context_prefix: str = ""
    content: str
    page_num: int = Field(ge=1)
    bbox: list[BBox] = Field(default_factory=list)
    ocr_confidence: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("1"))
    table_group_id: str | None = None
