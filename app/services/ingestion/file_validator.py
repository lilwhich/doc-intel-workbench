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

# Office Open XML (.docx / .xlsx) ZIP 炸弹防线
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_ZIP_COMPRESSION_RATIO = 100.0
_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES = 1024 * 1024  # 超过 1 MB 解压体积时严格校验压缩比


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


def detect_and_validate_magic(
    content: bytes,
    expected_type: FileType,
    *,
    max_zip_entries: int = MAX_ZIP_ENTRIES,
    max_zip_uncompressed_bytes: int = MAX_ZIP_UNCOMPRESSED_BYTES,
    max_zip_compression_ratio: float = MAX_ZIP_COMPRESSION_RATIO,
) -> None:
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
            infos = zf.infolist()
            if len(infos) > max_zip_entries:
                raise ValidationFailedError(
                    f"压缩文档包含条目数过多（{len(infos)} > {max_zip_entries}），疑似 ZIP 炸弹"
                )
            total_uncompressed = 0
            total_compressed = 0
            for info in infos:
                if info.file_size < 0 or info.compress_size < 0:
                    raise UnsupportedMediaTypeError(f"非法的 .{expected_type} 压缩条目头")
                total_uncompressed += info.file_size
                total_compressed += info.compress_size
                if total_uncompressed > max_zip_uncompressed_bytes:
                    raise FileTooLargeError(
                        "压缩文档解压后总体积超过安全上限"
                        f"（最大 {max_zip_uncompressed_bytes} 字节），疑似 ZIP 炸弹",
                        details={
                            "max_uncompressed_bytes": max_zip_uncompressed_bytes,
                            "actual_uncompressed_bytes": total_uncompressed,
                        },
                    )
                if info.file_size >= _ZIP_RATIO_MIN_UNCOMPRESSED_BYTES:
                    entry_ratio = info.file_size / max(1, info.compress_size)
                    if entry_ratio > max_zip_compression_ratio:
                        raise ValidationFailedError(
                            f"压缩文档单条目压缩比异常（{entry_ratio:.1f}x），疑似 ZIP 炸弹"
                        )

            effective_compressed = max(1, min(len(content), total_compressed or len(content)))
            if total_uncompressed >= _ZIP_RATIO_MIN_UNCOMPRESSED_BYTES:
                overall_ratio = total_uncompressed / effective_compressed
                if overall_ratio > max_zip_compression_ratio:
                    raise ValidationFailedError(
                        f"压缩文档整体压缩比异常（{overall_ratio:.1f}x），疑似 ZIP 炸弹"
                    )

            names = {info.filename for info in infos}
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
        if ext == ".doc":
            raise UnsupportedMediaTypeError(
                "不支持旧版二进制 .doc 格式，请先另存为 .docx 或导出 .pdf 后上传"
                "（仅支持 .pdf / .docx / .xlsx）"
            )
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
