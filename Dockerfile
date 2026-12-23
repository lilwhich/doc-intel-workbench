# syntax=docker/dockerfile:1
# 多阶段精简构建（面向 2 核 2G 云服务器，严禁打包重型本地 ML 权重或构建脚手架）

FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY pyproject.toml ./
# 仅安装生产核心依赖（不含 dev / 本地重型 OCR 模型）
RUN pip install --upgrade pip setuptools wheel \
    && pip install . --no-deps || true \
    && python -c "import tomllib, subprocess, sys; deps = tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']; subprocess.check_call([sys.executable, '-m', 'pip', 'install', *deps])"


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    APP_HOST=0.0.0.0 \
    APP_PORT=8000

WORKDIR /app

# 创建非 root 运行用户，降低容器安全风险
RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid appgroup --create-home --shell /usr/sbin/nologin appuser

COPY --from=builder /opt/venv /opt/venv
COPY pyproject.toml ./
COPY app/ ./app/
COPY configs/ ./configs/
COPY frontend/ ./frontend/
COPY scripts/ ./scripts/
COPY data/demo_corpus/ ./data/demo_corpus/

RUN mkdir -p /app/data/uploads /app/data/chroma \
    && chown -R appuser:appgroup /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=25s --retries=4 \
    CMD python -c "import sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"

# 关键单 Worker 约束：内存 BM25 索引位于单进程内，单 Worker + 全异步 FastAPI 压低内存且避免多进程热同步漂移
CMD ["sh", "-c", "python -m app.db.migrate && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1"]
