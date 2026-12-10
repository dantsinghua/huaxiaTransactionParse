"""确定性单测时钟工具（FakeClock）。"""
from __future__ import annotations

import threading


class FakeClock:
    """线程安全的可控单调时钟，支持 `clock()` 直接调用及 `.now()` / `.advance(dt)`。"""

    def __init__(self, initial: float = 1000.0) -> None:
        self._now = float(initial)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def now(self) -> float:
        return self()

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += float(seconds)
            return self._now
