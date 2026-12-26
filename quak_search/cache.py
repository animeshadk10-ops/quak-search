"""Thread-safe in-memory TTL cache for fetched pages and parsed documents."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class CachedPage:
    url: str
    final_url: str
    status_code: int
    content_type: str
    body_bytes: bytes
    fetched_at: float
    from_cache: bool = False
    rendered_via_js: bool = False


def build_account_fingerprint(
    username: str = "",
    login_url: str = "",
    cookie: str = "",
) -> str:
    """Return a non-reversible cache key fingerprint for optional account context."""
    if not (username or login_url or cookie):
        return "anon"
    digest = hashlib.sha256(f"{username}|{login_url}|{cookie}".encode("utf-8")).hexdigest()
    return digest[:16]


class PageCache:
    """Bounded LRU+TTL cache for HTTP/browser page fetches."""

    def __init__(self, ttl_seconds: float = 300.0, max_entries: int = 256) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._lock = threading.RLock()
        self._entries: OrderedDict[tuple[str, str], CachedPage] = OrderedDict()

    def get(self, url: str, account_key: str = "anon") -> CachedPage | None:
        now = time.monotonic()
        key = (url, account_key)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if now - entry.fetched_at > self._ttl_seconds:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return replace(entry, from_cache=True)

    def put(self, page: CachedPage, account_key: str = "anon") -> None:
        key = (page.url, account_key)
        with self._lock:
            self._entries[key] = replace(page, from_cache=False)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
