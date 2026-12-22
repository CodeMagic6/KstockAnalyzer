"""极简 TTL 缓存：界面反复点同一标的时不必重复打行情源。"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Hashable


class TTLCache:
    """带过期时间的键值缓存，线程安全。

    注意：factory 在锁内执行，同一个 key 并发请求只会真正拉一次数据；
    行情请求本身很慢，这点串行换来的简单性比并发命中更划算。
    """

    def __init__(self, ttl_seconds: float = 120.0) -> None:
        self.ttl = float(ttl_seconds)
        self._lock = threading.Lock()
        self._store: dict[Hashable, tuple[float, Any]] = {}

    def get_or_set(self, key: Hashable, factory: Callable[[], Any]) -> Any:
        with self._lock:
            hit = self._store.get(key)
            if hit is not None and time.time() - hit[0] < self.ttl:
                return hit[1]
            value = factory()
            self._store[key] = (time.time(), value)
            return value

    def delete(self, key: Hashable) -> None:
        with self._lock:
            self._store.pop(key, None)

    def clear(self) -> None:
        """配置改了之后整盘作废：旧行情是按旧阈值算的，留着会让人以为新配置没生效。"""
        with self._lock:
            self._store.clear()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            alive = [k for k, (ts, _) in self._store.items() if now - ts < self.ttl]
            return {"entries": len(self._store), "fresh": len(alive), "ttl": self.ttl}
