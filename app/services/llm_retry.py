"""上游 LLM / API 请求共享重试退避策略（支持 Retry-After 与 429 抖动退避）。"""

from __future__ import annotations

import random
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

_MAX_RETRY_DELAY_SECONDS = 15.0
_MIN_429_BASE_DELAY_SECONDS = 1.5
_MAX_429_JITTER_SECONDS = 0.35


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        if secs >= 0:
            return secs
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


def compute_retry_delay_seconds(
    attempt: int,
    *,
    base_delay_seconds: float,
    status_code: int | None = None,
    retry_after_header: str | None = None,
    enable_jitter: bool = True,
) -> float:
    """
    计算单次重试退避时长（秒）：
    - 当 base_delay_seconds <= 0（如单元测试显式置零）时立即返回 0.0；
    - 遇 HTTP 429 优先尊重合法 Retry-After 头（上限 15s），否则采用加宽指数退避
      （至少 1.5s * 2^attempt + 有界抖动），吸收突发限流窗口并防止惊群重试；
    - 其余 5xx / 网络瞬断保持 base_delay_seconds * 2^attempt 轻量退避。
    """
    if base_delay_seconds <= 0:
        return 0.0

    if status_code == 429:
        parsed_ra = _parse_retry_after(retry_after_header)
        if parsed_ra is not None and parsed_ra > 0:
            return min(_MAX_RETRY_DELAY_SECONDS, max(0.5, parsed_ra))
        effective_base = max(base_delay_seconds * 3.0, _MIN_429_BASE_DELAY_SECONDS)
        delay = min(_MAX_RETRY_DELAY_SECONDS, effective_base * (2**attempt))
        if enable_jitter:
            jitter = random.uniform(0.0, _MAX_429_JITTER_SECONDS)
            delay = min(_MAX_RETRY_DELAY_SECONDS, delay + jitter)
        return delay

    return min(_MAX_RETRY_DELAY_SECONDS, base_delay_seconds * (2**attempt))
