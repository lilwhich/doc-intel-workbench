#!/usr/bin/env bash
# ==============================================================================
# DocIntel Workbench — 2C2G Ubuntu/Debian 一键生产部署脚本
# 功能：环境校验 -> .env 校验 -> docker compose up -d --build -> 等待 /health 200
#       -> 幂等执行 seed_demo_corpus 初始化演示语料
# 用法：
#   bash deploy/deploy-vps.sh                  # 默认：使用仓库内置精简年报样本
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

# 2. 校验 .env 与必填环境变量
log "2/5 校验 .env 配置..."
if [[ ! -f .env ]]; then
  fail "未找到 .env 文件，请先执行 cp .env.example .env 并填写真实 API Key 与 POSTGRES_PASSWORD。"
fi

set -a
# shellcheck disable=SC1091
source .env
set +a

REQUIRED_VARS=(
  POSTGRES_PASSWORD
  GEMINI_API_KEY
  EMBEDDING_API_KEY
  RERANK_API_KEY
)
for var_name in "${REQUIRED_VARS[@]}"; do
  val="${!var_name:-}"
  if [[ -z "${val}" || "${val}" == *"replace-with"* || "${val}" == *"<your-"* ]]; then
    fail ".env 中必填项 ${var_name} 未配置或仍为占位符，请先修正后重试。"
  fi
done

if [[ "${DEMO_MODE:-false}" != "true" ]]; then
  log "提示：当前 DEMO_MODE=${DEMO_MODE:-false}。若面向公网开放演示，建议在 .env 中开启 DEMO_MODE=true 启用单 IP 限流与防删保护。"
else
  log "已开启公网防刷护栏 DEMO_MODE=true（RPM=${DEMO_CHAT_RPM_PER_IP:-6}, DailyChat=${DEMO_CHAT_DAILY_PER_IP:-40}, DailyUpload=${DEMO_UPLOAD_DAILY_PER_IP:-5}）。"
fi

# 3. 构建并启动 postgres -> app (自动迁移) -> nginx
log "3/5 执行 docker compose up -d --build..."
docker compose up -d --build

# 4. 轮询等待 /health 返回 HTTP 200
HTTP_PORT="${HTTP_PORT:-80}"
HEALTH_URL="http://127.0.0.1:${HTTP_PORT}/health"
MAX_WAIT_SECONDS=120
log "4/5 等待服务就绪（${HEALTH_URL}，最长 ${MAX_WAIT_SECONDS}s）..."

elapsed=0
healthy=false
while (( elapsed < MAX_WAIT_SECONDS )); do
  if curl -fsS --max-time 3 "${HEALTH_URL}" >/dev/null 2>&1; then
    healthy=true
    break
  fi
  sleep 3
  elapsed=$((elapsed + 3))
done

if [[ "${healthy}" != "true" ]]; then
  docker compose ps || true
  docker compose logs --tail=60 app nginx || true
  fail "服务在 ${MAX_WAIT_SECONDS}s 内未能通过 /health 校验，请查看上方日志。"
fi

log "健康检查通过：$(curl -fsS --max-time 5 "${HEALTH_URL}")"

# 5. 幂等初始化演示语料
if [[ "${SKIP_SEED}" == "true" ]]; then
  log "5/5 已按 --skip-seed 跳过演示语料初始化。"
else
  log "5/5 执行幂等演示语料初始化（scripts.seed_demo_corpus --offline-fallback-only）..."
  docker compose exec -T app python -m scripts.seed_demo_corpus --offline-fallback-only
fi

log "部署完成！请访问 http://<服务器公网IP>:${HTTP_PORT}/ 进入 DocIntel Workbench。"
