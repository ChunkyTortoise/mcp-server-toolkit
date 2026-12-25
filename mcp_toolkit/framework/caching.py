"""Response caching layer with in-memory and Redis backends."""

from __future__ import annotations

import hashlib
import heapq
import json
import logging
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

from pydantic import BaseModel

logger = logging.getLogger(__name__)


class CacheBackend(ABC):
    """Abstract cache backend."""

    #: True when ``get`` returns values rebuilt from JSON instead of the stored objects.
    stores_json = False

    @abstractmethod
    async def get(self, key: str) -> Any | None: ...

    @abstractmethod
    async def set(self, key: str, value: Any, ttl: int = 300) -> None: ...

    @abstractmethod
    async def delete(self, key: str) -> None: ...

    @abstractmethod
    async def clear(self) -> None: ...


#: Default bound on entries held by :class:`InMemoryCache`.
DEFAULT_MAX_ENTRIES = 10_000


class InMemoryCache(CacheBackend):
    """In-memory cache with TTL support and a bound on the number of entries.

    Without a bound, a tool that is called with many distinct arguments keeps
    every result until its TTL passes and then keeps the key forever unless it is
    read again. ``max_entries`` caps that: when a ``set`` would exceed it, expired
    entries are dropped first, then the least recently used entry is evicted.
    A hit counts as a use.
    """

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._max_entries = max_entries
        self._store: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        # Min-heap of (expires_at, key), lazily cleaned: entries whose key was
        # overwritten, deleted or evicted are skipped when popped. This makes
        # dropping expired entries cost O(k log n) for k expired, not O(n) per set.
        self._expiry: list[tuple[float, str]] = []

    async def get(self, key: str) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if time.monotonic() > expires_at:
            del self._store[key]
            return None
        self._store.move_to_end(key)
        return value

    async def set(self, key: str, value: Any, ttl: int = 300) -> None:
        expires_at = time.monotonic() + ttl
        self._store[key] = (value, expires_at)
        self._store.move_to_end(key)
        heapq.heappush(self._expiry, (expires_at, key))
        if len(self._expiry) > 2 * self._max_entries + 16:
            self._rebuild_expiry()
        if len(self._store) > self._max_entries:
            self._purge_expired()
        while len(self._store) > self._max_entries:
            self._store.popitem(last=False)

    def _purge_expired(self) -> None:
        now = time.monotonic()
        while self._expiry and now > self._expiry[0][0]:
            expires_at, key = heapq.heappop(self._expiry)
            entry = self._store.get(key)
            if entry is not None and entry[1] == expires_at:
                del self._store[key]

    def _rebuild_expiry(self) -> None:
        self._expiry = [(expires_at, key) for key, (_v, expires_at) in self._store.items()]
        heapq.heapify(self._expiry)

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)

    async def clear(self) -> None:
        self._store.clear()
        self._expiry.clear()

    @property
    def size(self) -> int:
        return len(self._store)

    @property
    def max_entries(self) -> int:
        return self._max_entries


# Exceptions that indicate a transient Redis connectivity issue.
_REDIS_TRANSIENT = (ConnectionError, TimeoutError, OSError)


#: Prefix of every cache entry in Redis. The rate limiter keeps its state under
#: ``mcp:ratelimit:`` in what may be the same database, so ``clear`` must not match it.
_REDIS_PREFIX = "mcp:cache:"


async def _connect_redis(
    redis_url: str, fallback_to_memory: bool, fallback_name: str, log: logging.Logger
) -> Any | None:
    """A client that answered a ping, or None when it did not and the caller has a fallback."""
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(redis_url, decode_responses=True)
        await client.ping()  # redis.asyncio stub types ping() as sync
        return client
    except Exception as exc:
        if not fallback_to_memory:
            raise
        problem = "unavailable" if isinstance(exc, _REDIS_TRANSIENT) else "connection error"
        log.warning("Redis %s (%s); falling back to %s.", problem, exc, fallback_name)
        return None


class RedisCache(CacheBackend):
    """Redis-backed cache.

    By default, connectivity errors are **raised** so callers know Redis is down.
    Pass ``fallback_to_memory=True`` to silently use an in-process fallback instead —
    useful for local development where Redis may not be running.

    Args:
        redis_url:          Redis connection string (default: redis://localhost:6379).
        fallback_to_memory: When True, swallow transient errors and fall back to an
                            in-memory cache instead of raising.  Defaults to False.
    """

    stores_json = True

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379",
        fallback_to_memory: bool = False,
    ) -> None:
        self._redis_url = redis_url
        self._fallback_to_memory = fallback_to_memory
        self._client: Any | None = None
        self._fallback = InMemoryCache()

    async def _get_client(self) -> Any | None:
        if self._client is not None:
            return self._client
        client = await _connect_redis(
            self._redis_url, self._fallback_to_memory, "in-memory cache", logger
        )
        if client is not None:
            self._client = client
        return client

    async def get(self, key: str) -> Any | None:
        client = await self._get_client()
        if client is None:
            return await self._fallback.get(key)
        try:
            raw = await client.get(f"{_REDIS_PREFIX}{key}")
            return json.loads(raw) if raw else None
        except _REDIS_TRANSIENT as exc:
            if self._fallback_to_memory:
                logger.warning("Redis get error (%s); using in-memory fallback.", exc)
                return await self._fallback.get(key)
            raise

    async def set(self, key: str, value: Any, ttl: int = 300) -> None:
        client = await self._get_client()
        if client is None:
            await self._fallback.set(key, value, ttl)
            return
        try:
            await client.setex(f"{_REDIS_PREFIX}{key}", ttl, json.dumps(value, default=str))
        except _REDIS_TRANSIENT as exc:
            if self._fallback_to_memory:
                logger.warning("Redis set error (%s); writing to in-memory fallback.", exc)
                await self._fallback.set(key, value, ttl)
                return
            raise

    async def delete(self, key: str) -> None:
        client = await self._get_client()
        if client is None:
            await self._fallback.delete(key)
            return
        try:
            await client.delete(f"{_REDIS_PREFIX}{key}")
        except _REDIS_TRANSIENT as exc:
            if self._fallback_to_memory:
                logger.warning("Redis delete error (%s); using in-memory fallback.", exc)
                await self._fallback.delete(key)
                return
            raise

    async def clear(self) -> None:
        client = await self._get_client()
        if client is None:
            await self._fallback.clear()
            return
        try:
            keys = await client.keys(f"{_REDIS_PREFIX}*")
            if keys:
                await client.delete(*keys)
        except _REDIS_TRANSIENT as exc:
            if self._fallback_to_memory:
                logger.warning("Redis clear error (%s); clearing in-memory fallback.", exc)
                await self._fallback.clear()
                return
            raise


class UncacheableArgumentsError(ValueError):
    """An argument has no exact JSON form, so no key can tell its values apart."""


#: Marks a value that is not plain JSON. A dict that holds it as a key is marked too.
_TYPE = "\0type"

#: Types whose ``repr`` is exact: two values with the same one are the same value.
_EXACT_REPR = (bytes, date, datetime, Decimal, UUID)


def _exact_json(value: Any) -> Any:
    """``value`` as JSON that no different value shares; plain JSON comes back unchanged.

    Types are compared exactly, because a subclass can hide what it holds. Any type
    not listed here is refused by name only, as its text may be a secret or a mask.
    """
    kind = type(value)
    body: Any
    if value is None or kind in (bool, int, float, str):
        return value
    if kind is list:
        return [_exact_json(item) for item in value]
    if kind is dict:
        if _TYPE not in value and all(type(name) is str for name in value):
            return {name: _exact_json(item) for name, item in value.items()}
        body = [[_exact_json(name), _exact_json(item)] for name, item in value.items()]
    elif kind is tuple:
        body = [_exact_json(item) for item in value]
    elif isinstance(value, BaseModel):
        # A tool can see which fields were sent, so {} and {"owner": null} differ.
        state = [vars(value), value.__pydantic_extra__, value.__pydantic_private__]
        body = [_exact_json(state), sorted(value.model_fields_set)]
    elif isinstance(value, Enum):
        body = _exact_json(value.value)
    elif kind in _EXACT_REPR:
        body = repr(value)
    else:
        raise UncacheableArgumentsError(f"a {kind.__qualname__} argument has no exact JSON form")
    return {_TYPE: [f"{kind.__module__}.{kind.__qualname__}", body]}


class CacheLayer:
    """High-level caching layer that manages backends and key generation."""

    def __init__(self, backend: CacheBackend | None = None) -> None:
        self._backend = backend or InMemoryCache()
        self._initialized = False

    def initialize(self, backend: CacheBackend | None = None) -> None:
        if backend:
            self._backend = backend
        self._initialized = True

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @staticmethod
    def make_key(func_name: str, args: tuple, kwargs: dict) -> str:
        """Key for one call. Raises ``UncacheableArgumentsError`` rather than guess."""
        positional = json.dumps(_exact_json(list(args)))
        named = json.dumps(_exact_json(kwargs), sort_keys=True)
        raw = f"{func_name}:{positional}:{named}"
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def replays_exactly(self, value: Any) -> bool:
        """Whether a hit would return ``value`` itself, not an altered copy of it."""
        if not self._backend.stores_json:
            return True
        try:
            return _exact_json(value) == value
        except UncacheableArgumentsError:
            return False

    async def get(self, key: str) -> Any | None:
        return await self._backend.get(key)

    async def set(self, key: str, value: Any, ttl: int = 300) -> None:
        await self._backend.set(key, value, ttl)

    async def delete(self, key: str) -> None:
        await self._backend.delete(key)

    async def clear(self) -> None:
        await self._backend.clear()
