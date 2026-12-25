from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from app.config import PROJECT_ROOT, Settings
from app.db.session import DatabaseManager
from app.main import create_app
from app.services.ingestion.ocr_router import StubOCRProvider

FRONTEND_DIR = PROJECT_ROOT / "frontend"


def _all_frontend_files() -> list[Path]:
    return sorted(
        p for p in FRONTEND_DIR.rglob("*") if p.is_file() and p.suffix in {".html", ".css", ".js"}
    )


def _build_frontend_app(tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager):
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    return create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        enable_extraction=False,
        enable_indexing=False,
    )


# ---------------- 正向用例：根路径与静态资源托管 ----------------


@pytest.mark.asyncio
async def test_frontend_root_and_static_assets_serve_200_with_correct_mime(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    app = _build_frontend_app(tmp_path, pg_test_db_url, db_manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r_index = await client.get("/")
        assert r_index.status_code == 200
        assert "text/html" in r_index.headers["content-type"]
        assert "DocIntel" in r_index.text

        r_css = await client.get("/static/css/styles.css")
        assert r_css.status_code == 200
        assert "text/css" in r_css.headers["content-type"]

        for js_name in ("app.js", "api.js", "dom.js", "bbox_viewer.js"):
            r_js = await client.get(f"/static/js/{js_name}")
            assert r_js.status_code == 200
            assert "javascript" in r_js.headers["content-type"]

        # 确认不破坏 /health 与 /api/v1/documents
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/api/v1/documents")).status_code == 200
        assert (await client.get("/favicon.ico")).status_code == 204


# ---------------- 负面与安全扫描用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_path",
    [
        "/static/../.env",
        "/static/..%2f.env",
        "/static/css/../../app/config.py",
        "/static/..\\pyproject.toml",
        "/static/js/nonexistent.js",
    ],
)
async def test_frontend_static_blocks_path_traversal_and_missing_files(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager, bad_path: str
) -> None:
    app = _build_frontend_app(tmp_path, pg_test_db_url, db_manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.get(bad_path)
        assert resp.status_code in {400, 404}
        assert "GEMINI_API_KEY" not in resp.text
        assert "Settings" not in resp.text


def test_frontend_source_has_zero_external_urls_and_zero_xss_eval_patterns() -> None:
    files = _all_frontend_files()
    assert len(files) >= 5

    # 允许的内联 SVG XML 命名空间（非外部资源请求）
    allowed_svg_ns = "http://www.w3.org/2000/svg"
    external_url_re = re.compile(r"https?://[^\s'\"<>)]+", re.IGNORECASE)
    banned_js_re = re.compile(r"\b(eval\s*\(|new\s+Function\s*\(|innerHTML\s*=|outerHTML\s*=)")

    for file_path in files:
        content = file_path.read_text(encoding="utf-8")
        urls = [u for u in external_url_re.findall(content) if u != allowed_svg_ns]
        assert urls == [], f"前端文件 {file_path.name} 包含禁止的外部链接: {urls}"

        if file_path.suffix == ".js":
            hits = banned_js_re.findall(content)
            assert hits == [], f"前端 JS {file_path.name} 命中高危模式: {hits}"


def test_frontend_css_respects_anti_slop_and_motion_redlines() -> None:
    css = (FRONTEND_DIR / "css" / "styles.css").read_text(encoding="utf-8")
    # 严禁玻璃拟态、紫色渐变、霓虹阴影、cursor-glow、弹跳动效
    assert "backdrop-filter" not in css.lower()
    assert "cursor-glow" not in css.lower()
    assert "linear-gradient" not in css.lower()
    assert "tabular-nums" in css

    # 校验所有 CSS ms 动效时长严格 <= 300ms
    durations_ms = [int(m) for m in re.findall(r"(\d+)\s*ms", css)]
    assert durations_ms, "CSS 应定义明确的克制过渡时长"
    assert all(d <= 300 for d in durations_ms), f"存在超过 300ms 的动效时长: {durations_ms}"


def test_frontend_v14_indexing_poll_sse_eof_bold_citations_and_preset() -> None:
    html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (FRONTEND_DIR / "js" / "app.js").read_text(encoding="utf-8")
    api_js = (FRONTEND_DIR / "js" / "api.js").read_text(encoding="utf-8")

    # 1. INDEXING 纳入状态筛选与自动轮询集合
    assert 'value="INDEXING"' in html
    assert '"INDEXING"' in app_js

    # 2. SSE 提前 EOF 检测（追踪 done / error 并在缺失时提示连接中断）
    assert "receivedDone" in api_js and "receivedError" in api_js
    assert "streamMeta.receivedDone" in app_js
    assert "连接中断" in app_js

    # 3. 预置演示题不含已穿帮的差旅标准，替换为纯库外题
    assert "库外拒答（差旅标准）" not in app_js
    assert "Python" in app_js and "GIL" in app_js

    # 4. 加粗文本内部保留 [C#] 递归渲染而非纯 text 吞掉徽章
    assert "appendInlineSegments(strong, tok.slice(2, -2), turn, finalized, false)" in app_js
