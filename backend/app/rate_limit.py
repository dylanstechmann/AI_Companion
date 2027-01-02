"""
AI Companion – Shared Sliding-Window Rate Limiter
=================================================
Provides bounded, in-memory sliding-window rate limiting with IPv6 ``/64``
prefix normalization so both authentication and operational endpoints share
one tested implementation without cross-service coupling.
"""

from __future__ import annotations

import heapq
import ipaddress
import logging
import time

from fastapi import HTTPException, status

from app.http_utils import sanitize_log_value

logger = logging.getLogger(__name__)


def normalize_ip_for_rate_limit(client_ip: str) -> str:
    """Normalize client IPs for rate limiting, collapsing IPv6 hosts to /64."""
    raw = (client_ip or "127.0.0.1").strip()
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return sanitize_log_value(raw or "127.0.0.1")

    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        network = ipaddress.IPv6Network((addr, 64), strict=False)
        return str(network)
    return str(addr)


class SlidingWindowRateLimiter:
    """Bounded per-key sliding-window rate limiter."""

    _MAX_REGISTRY_KEYS = 4096

    def __init__(self) -> None:
        self._buckets: dict[str, dict[str, list[float]]] = {}

    @classmethod
    def _prune_registry(
        cls,
        registry: dict[str, list[float]],
        cutoff: float,
        *,
        preserve_key: str | None = None,
    ) -> None:
        registry_size_before = len(registry)
        stale_keys = [
            k for k, timestamps in registry.items()
            if not timestamps or timestamps[-1] <= cutoff
        ]
        for k in stale_keys:
            registry.pop(k, None)

        # Only evict active keys if removing stale entries still leaves the
        # registry at or above the high-water mark.
        if len(registry) < cls._MAX_REGISTRY_KEYS:
            return

        # Batch-evict down to a low-water mark strictly below _MAX_REGISTRY_KEYS
        # (including when _MAX_REGISTRY_KEYS == 1 -> target 0) rather than
        # rescanning on every request above the cap.
        low_water_mark = min(cls._MAX_REGISTRY_KEYS - 1, cls._MAX_REGISTRY_KEYS // 2)
        evict_count = max(0, len(registry) - low_water_mark)
        candidates = [
            item for item in registry.items()
            if preserve_key is None or item[0] != preserve_key
        ]
        if evict_count > 0 and candidates:
            # Prefer evicting low-attempt spray keys (tie-broken by oldest activity)
            # so actively throttled accounts/IPs cannot be flushed by spray traffic.
            victims = heapq.nsmallest(
                min(evict_count, len(candidates)),
                candidates,
                key=lambda item: (
                    sum(1 for t in item[1] if t > cutoff),
                    item[1][-1] if item[1] else 0.0,
                ),
            )
            for victim_key, _ in victims:
                registry.pop(victim_key, None)
            logger.warning(
                "Rate limit registry pruned | before=%d evicted=%d stale_pruned=%d",
                registry_size_before,
                len(victims),
                len(stale_keys),
            )

    def check_registry(
        self,
        registry: dict[str, list[float]],
        key: str,
        limit: int,
        window: int,
        action: str,
        *,
        scope_label: str = "",
    ) -> None:
        """Record an attempt in *registry* or raise HTTP 429 with Retry-After."""
        now = time.monotonic()
        cutoff = now - window

        if len(registry) > self._MAX_REGISTRY_KEYS or (
            len(registry) == self._MAX_REGISTRY_KEYS and key not in registry
        ):
            self._prune_registry(registry, cutoff, preserve_key=key)

        history = [t for t in registry.get(key, []) if t > cutoff]
        if not history:
            registry.pop(key, None)
        else:
            registry[key] = history

        if len(history) >= limit:
            oldest = history[0]
            retry_after = max(1, int(window - (now - oldest)))
            logger.warning(
                "Rate limit exceeded for %s (scope=%s, key=%s, count=%d, retry_after=%ds)",
                action,
                sanitize_log_value(scope_label or action, 64),
                sanitize_log_value(key, 64),
                len(history),
                retry_after,
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Too many {action} attempts. "
                    f"Please wait {retry_after} seconds before retrying."
                ),
                headers={"Retry-After": str(retry_after)},
            )

        history.append(now)
        registry[key] = history

    def check(
        self,
        bucket: str,
        key: str,
        limit: int,
        window: int,
        action: str,
    ) -> None:
        """Rate limit *key* within named *bucket*."""
        registry = self._buckets.setdefault(bucket, {})
        self.check_registry(
            registry,
            sanitize_log_value(key),
            limit,
            window,
            action,
            scope_label=bucket,
        )

    def reset_bucket(self, bucket: str) -> None:
        """Clear attempts for a single named bucket."""
        self._buckets.pop(bucket, None)

    def reset(self) -> None:
        """Clear all recorded buckets."""
        self._buckets.clear()
