from __future__ import annotations

import hashlib
import io
import re
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from app.errors import FileTooLargeError, UnsupportedMediaTypeError, ValidationFailedError
from app.schemas.documents import FileType

ALLOWED_EXTENSIONS: dict[str, FileType] = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
}

ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


@dataclass(frozen=True)
class ValidatedUpload:
    display_name: str
    file_type: FileType
    file_hash: str
    file_size_bytes: int
    content: bytes


def sanitize_display_filename(raw_name: str | None, fallback_ext: str) -> str:
    if not raw_name:
        return f"unnamed.{fallback_ext}"
    normalized = raw_name.replace("\\", "/")
    base = Path(normalized).name
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    if not base or base in {".", ".."}:
        return f"unnamed.{fallback_ext}"
    return base


def detect_and_validate_magic(content: bytes, expected_type: FileType) -> None:
    if expected_type == "pdf":
        if not content.startswith(b"%PDF-"):
            raise UnsupportedMediaTypeError("文件内容与 .pdf 后缀不匹配（非法 PDF 文件头）")
        return

    if not content.startswith(ZIP_MAGICS):
        raise UnsupportedMediaTypeError(
            f"文件内容与 .{expected_type} 后缀不匹配（非有效 Office Open XML 文件头）"
        )

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            names = set(zf.namelist())
    except zipfile.BadZipFile as exc:
        raise UnsupportedMediaTypeError(f"无法解析 .{expected_type} 压缩容器") from exc

    if expected_type == "docx" and "word/document.xml" not in names:
        raise UnsupportedMediaTypeError("文件内容不是有效的 Word (.docx) 文档")
    if expected_type == "xlsx" and "xl/workbook.xml" not in names:
        raise UnsupportedMediaTypeError("文件内容不是有效的 Excel (.xlsx) 文档")


def validate_upload_bytes(
    raw_filename: str | None,
    content: bytes,
    *,
    max_size_bytes: int,
) -> ValidatedUpload:
    if not content:
        raise ValidationFailedError("上传文件不能为空（0 字节）")

    if len(content) > max_size_bytes:
        raise FileTooLargeError(
            f"文件大小超过限制（最大允许 {max_size_bytes} 字节）",
            details={"max_size_bytes": max_size_bytes, "actual_size_bytes": len(content)},
        )

    raw_name = (raw_filename or "").replace("\\", "/")
    ext = Path(raw_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise UnsupportedMediaTypeError(
            f"不支持的文件类型：{ext or '无后缀'}，仅支持 .pdf / .docx / .xlsx"
        )

    file_type = ALLOWED_EXTENSIONS[ext]
    detect_and_validate_magic(content, file_type)
    display_name = sanitize_display_filename(raw_filename, file_type)
    file_hash = hashlib.sha256(content).hexdigest()

    return ValidatedUpload(
        display_name=display_name,
        file_type=file_type,
        file_hash=file_hash,
        file_size_bytes=len(content),
        content=content,
    )


def build_safe_storage_path(upload_dir: Path, doc_id: uuid.UUID, file_type: FileType) -> Path:
    """始终使用 doc_id 生成落盘路径，杜绝拼接用户输入文件名导致的目录穿越。"""
    base_dir = upload_dir.resolve()
    base_dir.mkdir(parents=True, exist_ok=True)
    target = (base_dir / f"{doc_id}.{file_type}").resolve()
    if not target.is_relative_to(base_dir):
        raise ValidationFailedError("非法文件存储路径")
    return target


def ensure_path_within_dir(file_path: Path, base_dir: Path) -> Path:
    resolved_base = base_dir.resolve()
    resolved_target = file_path.resolve()
    if not resolved_target.is_relative_to(resolved_base):
        raise ValidationFailedError("检测到非法文件路径访问")
    return resolved_target
