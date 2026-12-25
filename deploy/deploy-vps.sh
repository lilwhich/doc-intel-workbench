#!/usr/bin/env bash
# ==============================================================================
# DocIntel Workbench — 2C2G Ubuntu/Debian 一键生产部署脚本（v1.4.0 安全冷启动版）
# 流程：
#   1. 宿主机环境与 Swap 校验
#   2. 纯键值安全解析 .env（严禁 source 执行，防 $/&/空格/CRLF 崩溃或注入）
#   3. 构建镜像并仅先拉起 postgres，等待其健康检查就绪
#   4. 在线 app 容器启动之前，经 docker compose run --rm app 顺序执行迁移与幂等灌库
#      （杜绝跨进程并发抢占本地 ChromaDB，并确保随后启动的 uvicorn 一次加载全量 BM25）
#   5. 启动 app 与 nginx，轮询 /health 200 并校验在线进程 bm25_chunks > 0
# 用法：
#   bash deploy/deploy-vps.sh                  # 默认：使用仓库内置精简年报样本灌库
#   bash deploy/deploy-vps.sh --skip-seed      # 仅部署服务，跳过语料初始化
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_DIR}"

SKIP_SEED=false
for arg in "$@"; do
  case "${arg}" in
    --skip-seed) SKIP_SEED=true ;;
    -h|--help)
      echo "Usage: bash deploy/deploy-vps.sh [--skip-seed]"
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown argument: ${arg}" >&2
      exit 1
      ;;
  esac
done

log() {
  printf '[deploy-vps] %s\n' "$*"
}

fail() {
  printf '[deploy-vps][ERROR] %s\n' "$*" >&2
  exit 1
}

# 安全纯键值读取 .env 中的单个变量：不执行任何命令替换/变量展开，兼容 CRLF 与含 $/&/空格 的密码
read_env_value() {
  local target_key="$1"
  local env_file="$2"
  local line key val found=""
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    # 跳过空行与注释行
    [[ "${line}" =~ ^[[:space:]]*$ || "${line}" =~ ^[[:space:]]*# ]] && continue
    # 兼容可选 export 前缀
    if [[ "${line}" =~ ^[[:space:]]*export[[:space:]]+ ]]; then
      line="${line#*export}"
      line="${line#"${line%%[![:space:]]*}"}"
    fi
    [[ "${line}" != *=* ]] && continue
    key="${line%%=*}"
    val="${line#*=}"
    # 去除 key 两端空白
    key="${key#"${key%%[![:space:]]*}"}"
    key="${key%"${key##*[![:space:]]}"}"
    if [[ "${key}" == "${target_key}" ]]; then
      # 去除成对单引号或双引号
      if [[ "${val}" == \"*\" && "${#val}" -ge 2 ]]; then
        val="${val:1:${#val}-2}"
      elif [[ "${val}" == \'*\' && "${#val}" -ge 2 ]]; then
        val="${val:1:${#val}-2}"
      fi
      found="${val}"
    fi
  done < "${env_file}"
  printf '%s' "${found}"
}

# 1. 环境校验（Docker Engine + Compose v2 + 内存/Swap 提示）
log "1/5 校验宿主机环境..."
command -v docker >/dev/null 2>&1 || fail "未检测到 docker，请先安装 Docker Engine。"
docker compose version >/dev/null 2>&1 || fail "未检测到 Docker Compose v2（docker compose）。"
command -v curl >/dev/null 2>&1 || fail "未检测到 curl，请先执行 apt-get install -y curl。"

if [[ -r /proc/meminfo ]]; then
  MEM_MB=$(awk '/MemTotal:/ {printf "%d", $2/1024}' /proc/meminfo)
  SWAP_MB=$(awk '/SwapTotal:/ {printf "%d", $2/1024}' /proc/meminfo)
  log "宿主机内存: ${MEM_MB} MB，Swap: ${SWAP_MB} MB"
  if (( MEM_MB < 2200 && SWAP_MB < 512 )); then
    log "提示：检测到 2G 级宿主机且 Swap 不足 512MB，建议开启 1G Swap 防止大 PDF 解析突发 OOM。"
  fi
fi

# 2. 校验 .env 与必填环境变量（纯键值解析，严禁 source .env）
log "2/5 校验 .env 配置（安全键值解析）..."
if [[ ! -f .env ]]; then
  fail "未找到 .env 文件，请先执行 cp .env.example .env 并填写真实 API Key 与 POSTGRES_PASSWORD。"
fi

REQUIRED_VARS=(
  POSTGRES_PASSWORD
  GEMINI_API_KEY
  EMBEDDING_API_KEY
  RERANK_API_KEY
)
for var_name in "${REQUIRED_VARS[@]}"; do
  val="$(read_env_value "${var_name}" .env)"
  if [[ -z "${val}" || "${val}" == *"replace-with"* || "${val}" == *"<your-"* ]]; then
    fail ".env 中必填项 ${var_name} 未配置或仍为占位符，请先修正后重试。"
  fi
done

DEMO_MODE_VAL="$(read_env_value "DEMO_MODE" .env)"
DEMO_RPM_VAL="$(read_env_value "DEMO_CHAT_RPM_PER_IP" .env)"
DEMO_DAILY_VAL="$(read_env_value "DEMO_CHAT_DAILY_PER_IP" .env)"
DEMO_UPLOAD_VAL="$(read_env_value "DEMO_UPLOAD_DAILY_PER_IP" .env)"
HTTP_PORT_VAL="$(read_env_value "HTTP_PORT" .env)"
HTTP_PORT="${HTTP_PORT_VAL:-80}"

if [[ "${DEMO_MODE_VAL:-false}" != "true" ]]; then
  log "提示：当前 DEMO_MODE=${DEMO_MODE_VAL:-false}。若面向公网开放演示，建议在 .env 中开启 DEMO_MODE=true 启用单 IP 限流与防删/防改复核保护。"
else
  log "已开启公网防刷护栏 DEMO_MODE=true（RPM=${DEMO_RPM_VAL:-6}, DailyChat=${DEMO_DAILY_VAL:-40}, DailyUpload=${DEMO_UPLOAD_VAL:-5}）。"
fi

# 3. 构建 app 镜像并仅先拉起 postgres，等待其健康就绪
log "3/5 构建镜像并先启动 postgres（在线 app 尚未启动，避免本地 Chroma 并发抢占）..."
docker compose build app
docker compose stop app nginx >/dev/null 2>&1 || true
docker compose up -d postgres

PG_WAIT=0
PG_READY=false
while (( PG_WAIT < 90 )); do
  PG_CID="$(docker compose ps -q postgres || true)"
  if [[ -n "${PG_CID}" ]]; then
    PG_HEALTH="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "${PG_CID}" 2>/dev/null || true)"
    if [[ "${PG_HEALTH}" == "healthy" ]]; then
      PG_READY=true
      break
    fi
  fi
  sleep 2
  PG_WAIT=$((PG_WAIT + 2))
done

if [[ "${PG_READY}" != "true" ]]; then
  docker compose logs --tail=50 postgres || true
  fail "PostgreSQL 在 90s 内未就绪，请检查上方日志。"
fi
log "PostgreSQL 健康检查已通过。"

# 4. 在线 app 启动前：通过一次性容器执行数据库迁移与幂等演示语料灌库
log "4/5 执行离线一次性迁移与幂等演示语料初始化..."
docker compose run --rm app python -m app.db.migrate

if [[ "${SKIP_SEED}" == "true" ]]; then
  log "已按 --skip-seed 跳过演示语料初始化。"
else
  log "执行幂等演示语料初始化（scripts.seed_demo_corpus --offline-fallback-only）..."
  docker compose run --rm app python -m scripts.seed_demo_corpus --offline-fallback-only
fi

# 5. 启动在线 app（lifespan 自动全量加载 BM25）与 nginx，并验证 /health 与 bm25_chunks
log "5/5 启动在线 app 与 nginx 并校验服务就绪..."
docker compose up -d app nginx

HEALTH_URL="http://127.0.0.1:${HTTP_PORT}/health"
MAX_WAIT_SECONDS=120
elapsed=0
health_body=""
while (( elapsed < MAX_WAIT_SECONDS )); do
  if health_body="$(curl -fsS --max-time 3 "${HEALTH_URL}" 2>/dev/null)"; then
    break
  fi
  sleep 3
  elapsed=$((elapsed + 3))
done

if [[ -z "${health_body}" ]]; then
  docker compose ps || true
  docker compose logs --tail=60 app nginx || true
  fail "服务在 ${MAX_WAIT_SECONDS}s 内未能通过 /health 校验，请查看上方日志。"
fi

log "健康检查通过：${health_body}"

if [[ "${SKIP_SEED}" != "true" ]]; then
  BM25_CHUNKS="$(printf '%s' "${health_body}" | sed -n 's/.*"bm25_chunks"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p')"
  if [[ -z "${BM25_CHUNKS}" || "${BM25_CHUNKS}" -le 0 ]]; then
    docker compose logs --tail=60 app || true
    fail "在线进程 bm25_chunks=${BM25_CHUNKS:-0}，冷启动索引未加载完成，请检查上方日志。"
  fi
  log "冷启动索引校验通过：在线进程已加载 bm25_chunks=${BM25_CHUNKS}。"
fi

log "部署完成！请访问 http://<服务器公网IP>:${HTTP_PORT}/ 进入 DocIntel Workbench。"
