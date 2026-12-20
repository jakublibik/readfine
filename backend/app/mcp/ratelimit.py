"""Per-token request limit for /mcp, kept in process memory.

slowapi is tied to routes and keys on the client address; MCP needs a key per
token. In memory is enough because the app runs one worker (--workers 1). It
counts requests, not their cost, which is why the tools cap their results too.
"""
import time
from collections import deque


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_seconds: float = 60.0):
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[object, deque[float]] = {}
        self._last_sweep = time.monotonic()

    def allow(self, key: object) -> bool:
        now = time.monotonic()
        self._sweep(now)
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

    def retry_after(self, key: object) -> int:
        hits = self._hits.get(key)
        if not hits:
            return 0
        return max(1, int(hits[0] + self.window - time.monotonic()) + 1)

    def reset(self) -> None:
        self._hits.clear()

    def _sweep(self, now: float) -> None:
        # Drop keys whose window has emptied, so revoked or idle tokens do not pile up.
        if now - self._last_sweep < self.window:
            return
        self._last_sweep = now
        for key in [k for k, h in self._hits.items() if not h or h[-1] <= now - self.window]:
            del self._hits[key]
