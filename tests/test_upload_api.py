from __future__ import annotations

import uuid
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from app.config import Settings
from app.db.models import Document, DocumentChunk
from app.db.session import DatabaseManager
from app.main import create_app
from app.services.ingestion.ocr_router import StubOCRProvider
from tests.conftest import (
    build_complex_table_pdf,
    build_encrypted_pdf,
    build_interleaved_docx,
    build_merged_xlsx,
)


@pytest_asyncio.fixture()
async def api_client(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
):
    upload_dir = tmp_path / "uploads"
    chroma_dir = tmp_path / "chroma"
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=upload_dir,
        chroma_persist_dir=chroma_dir,
        max_upload_size_bytes=2 * 1024 * 1024,  # 2 MB 便于快速测超限 413
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        enable_extraction=False,
        enable_indexing=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, settings, db_manager


@pytest.mark.asyncio
async def test_upload_pdf_end_to_end_and_idempotent_dedup(api_client, tmp_path: Path) -> None:
    client, _settings, db_manager = api_client
    pdf_path = build_complex_table_pdf(tmp_path / "contract_a.pdf")
    pdf_bytes = pdf_path.read_bytes()

    # 首次上传返回 202 Accepted
    resp1 = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("contract_a.pdf", pdf_bytes, "application/pdf")},
        data={"doc_category": "contract"},
    )
    assert resp1.status_code == 202
    body1 = resp1.json()
    assert body1["status"] == "PENDING"
    assert body1["deduplicated"] is False
    doc_id = body1["doc_id"]

    # 后台任务已将状态推进至 PARSED 并落盘切分块
    detail = await client.get(f"/api/v1/documents/{doc_id}")
    assert detail.status_code == 200
    detail_json = detail.json()
    assert detail_json["status"] == "PARSED"
    assert detail_json["page_count"] == 1
    assert detail_json["chunk_count"] >= 2

    # 校验切片接口返回有序且表格不重复
    chunks_resp = await client.get(f"/api/v1/documents/{doc_id}/chunks")
    assert chunks_resp.status_code == 200
    chunks_json = chunks_resp.json()
    assert chunks_json["total"] == detail_json["chunk_count"]
    indices = [c["chunk_index"] for c in chunks_json["items"]]
    assert indices == list(range(len(indices)))
    table_chunks = [c for c in chunks_json["items"] if c["chunk_type"] == "table"]
    text_chunks = [c for c in chunks_json["items"] if c["chunk_type"] != "table"]
    assert len(table_chunks) == 1
    assert "987654.32" in table_chunks[0]["content"]
    assert all("987654.32" not in c["content"] for c in text_chunks)
    assert all("[文件:" not in c["content"] for c in chunks_json["items"])

    # 相同文件第二次上传返回 200 OK 且不重复建记录
    resp2 = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("contract_copy.pdf", pdf_bytes, "application/pdf")},
        data={"doc_category": "contract"},
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["doc_id"] == doc_id
    assert body2["deduplicated"] is True

    async with db_manager.session_factory() as session:
        count = (await session.execute(select(func.count(Document.id)))).scalar_one()
        assert count == 1

    # 辅助端点：渲染第 1 页 PNG 图像
    img_resp = await client.get(f"/api/v1/documents/{doc_id}/pages/1/image")
    assert img_resp.status_code == 200
    assert img_resp.headers["content-type"] == "image/png"
    assert img_resp.content.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_list_documents_filtering_and_office_uploads(api_client, tmp_path: Path) -> None:
    client, _settings, _db = api_client
    docx_bytes = build_interleaved_docx(tmp_path / "policy.docx").read_bytes()
    xlsx_bytes = build_merged_xlsx(tmp_path / "report.xlsx").read_bytes()

    r1 = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("policy.docx", docx_bytes, "application/octet-stream")},
        data={"doc_category": "policy"},
    )
    assert r1.status_code == 202
    r2 = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("report.xlsx", xlsx_bytes, "application/octet-stream")},
        data={"doc_category": "financial_report"},
    )
    assert r2.status_code == 202

    list_all = await client.get("/api/v1/documents", params={"status": "PARSED"})
    assert list_all.status_code == 200
    assert list_all.json()["total"] == 2

    list_policy = await client.get("/api/v1/documents", params={"doc_category": "policy"})
    assert list_policy.status_code == 200
    assert list_policy.json()["total"] == 1
    assert list_policy.json()["items"][0]["file_type"] == "docx"

    # 非 PDF 文档请求页面图像应返回 400
    docx_id = r1.json()["doc_id"]
    img_err = await client.get(f"/api/v1/documents/{docx_id}/pages/1/image")
    assert img_err.status_code == 400


@pytest.mark.asyncio
async def test_retry_failed_document_succeeds_and_non_failed_returns_409(
    api_client, tmp_path: Path
) -> None:
    client, settings, db_manager = api_client
    pdf_bytes = build_complex_table_pdf(tmp_path / "retry.pdf").read_bytes()

    up = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("retry.pdf", pdf_bytes, "application/pdf")},
        data={"doc_category": "contract"},
    )
    assert up.status_code == 202
    doc_id = up.json()["doc_id"]

    # 当前状态已是 PARSED，调用 /retry 必须返回 409 Conflict
    conflict = await client.post(f"/api/v1/documents/{doc_id}/retry")
    assert conflict.status_code == 409

    # 模拟文档进入 FAILED 状态，验证 /retry 能重置版本并重新解析回 PARSED
    async with db_manager.session_factory() as session, session.begin():
        await session.execute(
            update(Document)
            .where(Document.id == uuid.UUID(doc_id))
            .values(status="FAILED", error_message="模拟临时解析失败")
        )

    retry = await client.post(f"/api/v1/documents/{doc_id}/retry")
    assert retry.status_code == 202
    assert retry.json()["status"] == "PENDING"
    assert retry.json()["version"] == 2

    after = await client.get(f"/api/v1/documents/{doc_id}")
    assert after.status_code == 200
    assert after.json()["status"] == "PARSED"
    assert after.json()["error_message"] is None
    assert after.json()["chunk_count"] >= 2
    assert (settings.resolved_upload_dir / f"{doc_id}.pdf").exists()


@pytest.mark.asyncio
async def test_atomic_rollback_leaves_no_partial_chunks_on_db_failure(
    api_client, tmp_path: Path, monkeypatch
) -> None:
    client, _settings, db_manager = api_client
    pdf_bytes = build_complex_table_pdf(tmp_path / "atomic.pdf").read_bytes()

    # 让第二块插入时因非法 bbox 触发数据库约束错误，验证整事务回滚且无残留切片
    from app.services.ingestion import pipeline as pipeline_module

    real_chunk_doc = pipeline_module.chunk_document

    def corrupt_second_chunk(parsed, file_name, *, settings=None):
        drafts = real_chunk_doc(parsed, file_name, settings=settings)
        assert len(drafts) >= 2
        # 绕过 Pydantic 构造非法 page_num=0 触发 PostgreSQL CHECK 失败
        drafts[-1] = drafts[-1].model_construct(**{**drafts[-1].model_dump(), "page_num": 0})
        return drafts

    monkeypatch.setattr(pipeline_module, "chunk_document", corrupt_second_chunk)

    up = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("atomic.pdf", pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 202
    doc_id = uuid.UUID(up.json()["doc_id"])

    detail = await client.get(f"/api/v1/documents/{doc_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "FAILED"
    assert detail.json()["chunk_count"] == 0

    async with db_manager.session_factory() as session:
        rows = (
            await session.execute(select(DocumentChunk).where(DocumentChunk.doc_id == doc_id))
        ).scalars().all()
        assert rows == []


# ---------------- 负面与安全用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_upload_rejects_oversized_file_413(api_client) -> None:
    client, settings, _db = api_client
    oversized = b"%PDF-1.7\n" + b"0" * (settings.max_upload_size_bytes + 1)
    resp = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("huge.pdf", oversized, "application/pdf")},
    )
    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_upload_rejects_empty_file_400(api_client) -> None:
    client, _settings, _db = api_client
    resp = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("empty.pdf", b"", "application/pdf")},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("malware.exe", b"MZ\x90\x00fake-exe"),
        ("notes.txt", b"plain text content"),
        ("disguised.pdf", b"plain text pretending to be pdf"),
        ("disguised.docx", b"not even a zip header"),
        ("disguised.xlsx", b"not even a zip header"),
    ],
)
async def test_upload_rejects_disallowed_or_forged_files_415(
    api_client, filename: str, payload: bytes
) -> None:
    client, _settings, _db = api_client
    resp = await client.post(
        "/api/v1/documents/upload",
        files={"file": (filename, payload, "application/octet-stream")},
    )
    assert resp.status_code == 415


@pytest.mark.asyncio
async def test_upload_prevents_path_traversal_filename(api_client, tmp_path: Path) -> None:
    client, settings, db_manager = api_client
    pdf_bytes = build_complex_table_pdf(tmp_path / "safe.pdf").read_bytes()

    resp = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("../../etc/passwd.pdf", pdf_bytes, "application/pdf")},
    )
    assert resp.status_code == 202
    doc_id = uuid.UUID(resp.json()["doc_id"])

    async with db_manager.session_factory() as session:
        doc = (await session.execute(select(Document).where(Document.id == doc_id))).scalar_one()
        stored = Path(doc.storage_path).resolve()
        assert stored.is_relative_to(settings.resolved_upload_dir.resolve())
        assert stored.name == f"{doc_id}.pdf"
        assert ".." not in doc.file_name


@pytest.mark.asyncio
async def test_encrypted_pdf_transitions_to_failed_with_clean_error(
    api_client, tmp_path: Path
) -> None:
    client, _settings, _db = api_client
    enc_bytes = build_encrypted_pdf(tmp_path / "secret.pdf").read_bytes()

    resp = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("secret.pdf", enc_bytes, "application/pdf")},
    )
    assert resp.status_code == 202
    doc_id = resp.json()["doc_id"]

    detail = await client.get(f"/api/v1/documents/{doc_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["status"] == "FAILED"
    assert body["error_message"] is not None
    assert "加密" in body["error_message"]
    assert "Traceback" not in body["error_message"]


@pytest.mark.asyncio
async def test_nonexistent_document_and_out_of_range_page_return_404(
    api_client, tmp_path: Path
) -> None:
    client, _settings, _db = api_client
    missing_id = uuid.uuid4()

    assert (await client.get(f"/api/v1/documents/{missing_id}")).status_code == 404
    assert (await client.get(f"/api/v1/documents/{missing_id}/chunks")).status_code == 404
    assert (await client.post(f"/api/v1/documents/{missing_id}/retry")).status_code == 404
    assert (await client.get(f"/api/v1/documents/{missing_id}/pages/1/image")).status_code == 404

    # 有效文档请求越界页码返回 404，页码 0 返回 400
    pdf_bytes = build_complex_table_pdf(tmp_path / "one_page.pdf").read_bytes()
    up = await client.post(
        "/api/v1/documents/upload",
        files={"file": ("one_page.pdf", pdf_bytes, "application/pdf")},
    )
    doc_id = up.json()["doc_id"]
    assert (await client.get(f"/api/v1/documents/{doc_id}/pages/99/image")).status_code == 404
    assert (await client.get(f"/api/v1/documents/{doc_id}/pages/0/image")).status_code == 400
