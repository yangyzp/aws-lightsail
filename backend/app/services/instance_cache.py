"""实例列表扫描结果缓存。

实例元数据（名称/IP/状态/套餐）变化很慢，而 AWS Lightsail / EC2 都没有
“一次列出所有区域”的接口，每次请求要扫十几个区域。这里按凭证缓存扫描
结果，写操作后主动失效；带错误的扫描结果只短暂缓存，避免把临时故障固化。
"""

from __future__ import annotations

import threading
import time
from typing import Any

CLEAN_TTL_SECONDS = 24 * 60 * 60
ERROR_TTL_SECONDS = 5 * 60

_cache: dict[tuple[str, int, int], tuple[float, Any]] = {}
_lock = threading.Lock()


def get(kind: str, user_id: int, credential_id: int) -> Any | None:
    key = (kind, user_id, credential_id)
    with _lock:
        entry = _cache.get(key)
    if entry is None or entry[0] <= time.monotonic():
        return None
    return entry[1]


def put(kind: str, user_id: int, credential_id: int, payload: Any, has_errors: bool) -> None:
    ttl = ERROR_TTL_SECONDS if has_errors else CLEAN_TTL_SECONDS
    with _lock:
        _cache[(kind, user_id, credential_id)] = (time.monotonic() + ttl, payload)


def invalidate_user(kind: str, user_id: int) -> None:
    with _lock:
        for key in [k for k in _cache if k[0] == kind and k[1] == user_id]:
            _cache.pop(key, None)


def clear() -> None:
    with _lock:
        _cache.clear()
