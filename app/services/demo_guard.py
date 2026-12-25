"""
公网演示防刷护栏（DEMO_MODE）。

- 仅在 ``settings.demo_mode=True`` 时生效；默认关闭，不影响任何开发/测试行为；
- 有界 LRU OrderedDict 内存滑动窗口单 IP 限流（防海量伪造 IP 耗尽内存）；
- 多桶联合检查（先全部校验通过再写入计数，避免被 Daily 拦截时误消耗 RPM 配额）；
- 默认信任直连对端 IP，仅在 ``trust_proxy_headers=True`` 时优先信任 Nginx 覆写的 ``X-Real-IP``；
- 公网 DELETE 文档、公网修改复核队列（resolve/reject）一律 403；页面图像渲染受限频保护。
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque

from fastapi import Request, status

from app.config import Settings, get_settings
from app.errors import AppError

_MINUTE = 60.0
_DAY = 86400.0
_DEFAULT_MAX_KEYS = 4096


class DemoGuard:
    def __init__(self, *, max_keys: int = _DEFAULT_MAX_KEYS) -> None:
        self._max_keys = max(16, max_keys)
        self._events: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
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

    def _get_or_create_bucket(self, key: tuple[str, str]) -> deque[float]:
        events = self._events.get(key)
        if events is not None:
            self._events.move_to_end(key)
            return events
        while len(self._events) >= self._max_keys:
            self._events.popitem(last=False)
        events = deque()
        self._events[key] = events
        return events

    def hit_many(
        self,
        *,
        ip: str,
        checks: list[tuple[str, int, float, str]],
    ) -> None:
        """
        多桶原子限流：先对全部桶完成清理与上限校验，全部通过后才写入本次访问时间戳；
        任一桶超限立即抛 429 且不污染任何桶的计数。
        """
        now = time.monotonic()
        self._gc(now)

        # 第一阶段：仅读与清理，检查所有桶均未超限
        for bucket, limit, window, message in checks:
            key = (bucket, ip)
            events = self._events.get(key)
            if events is not None:
                self._prune(events, now, window)
                if len(events) >= limit:
                    retry_after = max(1, int(window - (now - events[0])) + 1)
                    raise AppError(
                        message,
                        code="DEMO_RATE_LIMITED",
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        details={"retry_after_seconds": retry_after, "limit": limit},
                    )

        # 第二阶段：全部通过后统一落账并维护 LRU 有界容量
        for bucket, _limit, _window, _message in checks:
            events = self._get_or_create_bucket((bucket, ip))
            events.append(now)

    def hit(self, *, bucket: str, ip: str, limit: int, window: float, message: str) -> None:
        """记录单桶一次访问；若窗口内已达上限则抛 429（本次访问不计入）。"""
        self.hit_many(ip=ip, checks=[(bucket, limit, window, message)])


def _settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


def client_ip(request: Request) -> str:
    """
    获取客户端 IP：
    - 默认（trust_proxy_headers=False）严禁信任 X-Forwarded-For / X-Real-IP，直接取对端地址；
    - 仅在受控反代（如 Nginx）后开启 trust_proxy_headers=True 时，优先信任 Nginx 覆写的 X-Real-IP，
      缺失时回退 X-Forwarded-For 最后一跳，最终回退 client.host。
    """
    cfg = _settings(request)
    if cfg.trust_proxy_headers:
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            last = xff.split(",")[-1].strip()
            if last:
                return last
    return request.client.host if request.client else "unknown"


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
    _guard(request).hit_many(
        ip=ip,
        checks=[
            (
                "chat_rpm",
                cfg.demo_chat_rpm_per_ip,
                _MINUTE,
                f"演示站点限流：每个 IP 每分钟最多提问 {cfg.demo_chat_rpm_per_ip} 次，请稍后再试。",
            ),
            (
                "chat_daily",
                cfg.demo_chat_daily_per_ip,
                _DAY,
                f"演示站点限流：每个 IP 每日最多提问 {cfg.demo_chat_daily_per_ip} 次，请明天再来。",
            ),
        ],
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


async def enforce_page_image_limits(request: Request) -> None:
    cfg = _settings(request)
    if not cfg.demo_mode:
        return
    _guard(request).hit(
        bucket="page_image_rpm",
        ip=client_ip(request),
        limit=cfg.demo_page_image_rpm_per_ip,
        window=_MINUTE,
        message=(
            "演示站点限流：页面图像预览请求过于频繁"
            f"（每分钟上限 {cfg.demo_page_image_rpm_per_ip} 次），请稍后再试。"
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


async def forbid_public_review_mutation(request: Request) -> None:
    cfg = _settings(request)
    if not cfg.demo_mode:
        return
    raise AppError(
        "演示站点已禁止公网修改复核队列（预置台账与审计轨迹受保护）。",
        code="DEMO_REVIEW_FORBIDDEN",
        status_code=status.HTTP_403_FORBIDDEN,
    )
