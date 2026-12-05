"""Small in-memory sliding-window rate limiter (per server process; no extra service needed)."""
import threading
import time
from collections import defaultdict, deque

MAX_KEYS = 10_000


class SlidingWindowLimiter:
    def __init__(self, window_seconds: float = 60.0):
        self.window = window_seconds
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int) -> bool:
        """Records one hit and returns False when `key` already used up `limit` hits in the window."""
        if limit <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            if len(self._hits) >= MAX_KEYS and key not in self._hits:
                self._hits.clear()  # bound memory when very many addresses appear
            hits = self._hits[key]
            while hits and now - hits[0] > self.window:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            return True

    def reset(self):
        with self._lock:
            self._hits.clear()
