"""Потокобезопасный TTL-кэш (LRU-вытеснение) для готовых подборок."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Hashable, Optional, Tuple


class TTLCache:
    def __init__(self, maxsize: int = 5000, clock: Callable[[], float] = time.monotonic):
        self._data: "OrderedDict[Hashable, Tuple[float, Any]]" = OrderedDict()
        self._maxsize = maxsize
        self._clock = clock
        self._lock = threading.Lock()

    def get(self, key: Hashable) -> Optional[Any]:
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires, value = item
            if expires <= self._clock():
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key: Hashable, value: Any, ttl: float) -> None:
        with self._lock:
            self._data[key] = (self._clock() + ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def delete_where(self, predicate: Callable[[Hashable], bool]) -> int:
        with self._lock:
            keys = [k for k in self._data if predicate(k)]
            for k in keys:
                del self._data[k]
            return len(keys)

    def invalidate_users(self, user_ids) -> int:
        """Сбрасывает персональные подборки указанных пользователей (ключи вида ('personal', uid, ...))."""
        ids = set(user_ids)
        return self.delete_where(lambda k: isinstance(k, tuple) and len(k) > 1 and k[0] == "personal" and k[1] in ids)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
