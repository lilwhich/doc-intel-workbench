"""
公网演示防刷护栏（DEMO_MODE）。

- 仅在 ``settings.demo_mode=True`` 时生效；默认关闭，不影响任何开发/测试行为；
- 内存滑动窗口单 IP 限流（单 Worker 部署，与 BM25 内存索引的单进程架构一致）；
- 限流超限 -> 429（带 Retry-After 与清晰提示）；公网 DELETE 文档 -> 403。
"""

from __future__ import annotations

import time
from collections import defaultdict, deque

from fastapi import Request, status

from app.config import Settings, get_settings
from app.errors import AppError

_MINUTE = 60.0
_DAY = 86400.0


class DemoGuard:
    def __init__(self) -> None:
        self._events: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._last_gc = time.monotonic()

    @staticmethod
    def _prune(events: deque[float], now: float, window: float) -> None:
        while events and now - events[0] >= window:
            events.popleft()

    def _gc(self, now: float) -> None:
        # 低频清理已过期的 IP 桶，避免长期运行内存增长
        if now - self._last_gc < 600:
            return
        self._last_gc = now
        for key in [k for k, v in self._events.items() if not v or now - v[-1] >= _DAY]:
            self._events.pop(key, None)

    def hit(self, *, bucket: str, ip: str, limit: int, window: float, message: str) -> None:
        """记录一次访问；若窗口内已达上限则抛 429（本次访问不计入）。"""
        now = time.monotonic()
        self._gc(now)
        events = self._events[(bucket, ip)]
        self._prune(events, now, window)
        if len(events) >= limit:
            retry_after = max(1, int(window - (now - events[0])) + 1)
            raise AppError(
                message,
                code="DEMO_RATE_LIMITED",
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                details={"retry_after_seconds": retry_after, "limit": limit},
            )
        events.append(now)


def client_ip(request: Request) -> str:
    """Nginx 以 $proxy_add_x_forwarded_for 追加真实对端地址，取最后一跳；直连时回退 client.host。"""
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        last = xff.split(",")[-1].strip()
        if last:
            return last
    return request.client.host if request.client else "unknown"


def _settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


def _guard(request: Request) -> DemoGuard:
    guard = getattr(request.app.state, "demo_guard", None)
    if guard is None:
        guard = DemoGuard()
        request.app.state.demo_guard = guard
    return guard


async def enforce_chat_limits(request: Request) -> None:
    cfg = _settings(request)
    if not cfg.demo_mode:
        return
    ip = client_ip(request)
    guard = _guard(request)
    guard.hit(
        bucket="chat_rpm",
        ip=ip,
        limit=cfg.demo_chat_rpm_per_ip,
        window=_MINUTE,
        message=f"演示站点限流：每个 IP 每分钟最多提问 {cfg.demo_chat_rpm_per_ip} 次，请稍后再试。",
    )
    guard.hit(
        bucket="chat_daily",
        ip=ip,
        limit=cfg.demo_chat_daily_per_ip,
        window=_DAY,
        message=f"演示站点限流：每个 IP 每日最多提问 {cfg.demo_chat_daily_per_ip} 次，请明天再来。",
    )


async def enforce_upload_limits(request: Request) -> None:
    cfg = _settings(request)
    if not cfg.demo_mode:
        return
    _guard(request).hit(
        bucket="upload_daily",
        ip=client_ip(request),
        limit=cfg.demo_upload_daily_per_ip,
        window=_DAY,
        message=(
            f"演示站点限流：每个 IP 每日最多上传/重试解析 {cfg.demo_upload_daily_per_ip} 次，"
            "请明天再来。"
        ),
    )


async def forbid_public_delete(request: Request) -> None:
    cfg = _settings(request)
    if not cfg.demo_mode:
        return
    raise AppError(
        "演示站点已禁止公网删除文档（预置演示语料受保护）。",
        code="DEMO_DELETE_FORBIDDEN",
        status_code=status.HTTP_403_FORBIDDEN,
    )
