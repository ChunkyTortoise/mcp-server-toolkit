"""Cache and rate-limiter memory stays bounded under many distinct keys.

These tests assert structural bounds and exact counts, not wall-clock thresholds:
a latency assertion fails on a loaded CI runner for reasons that have nothing to
do with the code. Measured latency lives in ``benchmarks/bench_cache.py`` and its
dated output, where it is reported as a number and not used as a pass/fail gate.
"""

from __future__ import annotations

import logging
import time

import pytest

from mcp_toolkit.framework.caching import CacheLayer, InMemoryCache
from mcp_toolkit.framework.rate_limiter import InMemorySlidingWindow, RateLimiter

BURST = 5_000


class TestCacheScaleGate:
    async def test_distinct_keys_never_exceed_the_entry_bound(self):
        cache = InMemoryCache(max_entries=100)
        for i in range(BURST):
            await cache.set(f"key-{i}", i, ttl=3600)
            assert cache.size <= 100
        assert cache.size == 100

    async def test_eviction_is_least_recently_used(self):
        cache = InMemoryCache(max_entries=3)
        for name in ("a", "b", "c"):
            await cache.set(name, name, ttl=60)
        assert await cache.get("a") == "a"  # a hit refreshes "a", so "b" is now oldest
        await cache.set("d", "d", ttl=60)
        assert await cache.get("b") is None
        assert [await cache.get(k) for k in ("a", "c", "d")] == ["a", "c", "d"]

    async def test_expired_entries_are_dropped_before_live_ones_are_evicted(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        cache = InMemoryCache(max_entries=3)
        await cache.set("short-1", 1, ttl=10)
        await cache.set("short-2", 2, ttl=10)
        await cache.set("long", 3, ttl=1000)
        clock[0] += 11
        await cache.set("new", 4, ttl=60)
        assert await cache.get("long") == 3
        assert await cache.get("new") == 4
        assert cache.size == 2

    async def test_expiry_index_stays_bounded_under_overwrites(self):
        cache = InMemoryCache(max_entries=10)
        for i in range(BURST):
            await cache.set(f"k-{i % 5}", i, ttl=60)
        assert len(cache._expiry) <= 2 * 10 + 16

    async def test_purge_semantics_with_mixed_ttls_and_overwrites(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        cache = InMemoryCache(max_entries=4)
        await cache.set("a", "a", ttl=10)
        await cache.set("b", "b", ttl=10)
        await cache.set("a", "a2", ttl=1000)  # overwrite: the old 10s expiry must not drop it
        await cache.set("c", "c", ttl=1000)
        await cache.set("d", "d", ttl=1000)
        clock[0] += 11  # "b" is expired, "a" (overwritten), "c", "d" are live
        await cache.set("e", "e", ttl=60)  # full: expired "b" goes, no live entry is evicted
        assert cache.size == 4
        assert await cache.get("b") is None
        assert [await cache.get(k) for k in ("a", "c", "d", "e")] == ["a2", "c", "d", "e"]
        for i in range(20):  # capacity still respected afterwards
            await cache.set(f"x{i}", i, ttl=60)
            assert cache.size <= 4

    async def test_full_cache_of_live_entries_does_not_scan_every_entry(self):
        cache = InMemoryCache(max_entries=1000)
        for i in range(1000):
            await cache.set(f"k{i}", i, ttl=3600)
        scans = 0
        original = dict.items

        class CountingStore(type(cache._store)):
            def items(self):
                nonlocal scans
                scans += 1
                return original(self)

        counting = CountingStore(cache._store)
        cache._store = counting
        for i in range(200):
            await cache.set(f"new{i}", i, ttl=3600)
        assert scans == 0
        assert cache.size == 1000

    async def test_overwriting_a_key_does_not_grow_the_cache(self):
        cache = InMemoryCache(max_entries=10)
        for i in range(BURST):
            await cache.set("same", i, ttl=60)
        assert cache.size == 1
        assert await cache.get("same") == BURST - 1

    async def test_cache_layer_serves_the_hot_key_through_a_burst(self):
        layer = CacheLayer(InMemoryCache(max_entries=50))
        layer.initialize()
        await layer.set("hot", "value", ttl=3600)
        for i in range(BURST):
            await layer.set(f"cold-{i}", i, ttl=3600)
            assert await layer.get("hot") == "value"  # each read keeps it recent

    def test_a_non_positive_bound_is_refused(self):
        with pytest.raises(ValueError, match="max_entries"):
            InMemoryCache(max_entries=0)


class TestRateLimiterScaleGate:
    async def test_bucket_table_never_exceeds_the_key_bound(self):
        limiter = RateLimiter(max_keys=200)
        for i in range(BURST):
            await limiter.check(f"burst-{i}", max_calls=100, window=60)
            assert limiter._memory.size <= 200
            assert len(limiter._memory._expiry) <= 2 * 200 + 17
        assert limiter._memory.size == 200

    async def test_a_bucket_holds_at_most_limit_timestamps(self):
        window = InMemorySlidingWindow()
        results = [window.record("one-caller", limit=5, window_seconds=60) for _ in range(BURST)]
        assert results.count(True) == 5
        assert len(window._buckets["one-caller"].timestamps) == 5

    async def test_limit_is_enforced_exactly_for_an_active_caller_during_a_burst(self):
        limiter = RateLimiter(max_keys=100)
        allowed = 0
        for i in range(BURST):
            await limiter.check(f"noise-{i}", max_calls=1, window=60)
            if await limiter.check("steady", max_calls=3, window=60):
                allowed += 1
        # "steady" is touched every iteration, so it is never the least recently used.
        assert allowed == 3

    def test_expired_buckets_are_dropped_before_live_ones_are_evicted(self, monkeypatch):
        clock = [500.0]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        window = InMemorySlidingWindow(max_keys=3)
        window.record("old-1", limit=1, window_seconds=10)
        window.record("old-2", limit=1, window_seconds=10)
        window.record("live", limit=1, window_seconds=1000)
        clock[0] += 11
        window.record("fresh", limit=1, window_seconds=60)
        assert window.size == 2
        assert window.remaining("live", 1, 1000) == 0  # live caller kept its count

    def test_an_expired_bucket_behind_a_live_one_is_dropped_first(self, monkeypatch):
        clock = [500.0]
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
        window = InMemorySlidingWindow(max_keys=2)
        window.record("live", limit=1, window_seconds=1000)  # least recently used
        window.record("expired", limit=1, window_seconds=1)
        clock[0] += 2
        window.record("fresh", limit=1, window_seconds=60)
        assert set(window._buckets) == {"live", "fresh"}
        assert not window.record("live", limit=1, window_seconds=1000)  # still over its limit

    def test_expiry_index_stays_bounded_under_resets(self):
        window = InMemorySlidingWindow(max_keys=10)
        for _ in range(BURST):  # the table never fills, so nothing is evicted
            window.record("same", limit=1, window_seconds=60)
            window.reset("same")
        assert len(window._expiry) <= 2 * 10 + 17

    def test_evicting_a_live_bucket_is_logged(self, caplog):
        window = InMemorySlidingWindow(max_keys=2)
        with caplog.at_level(logging.WARNING, logger="mcp_toolkit.framework.rate_limiter"):
            for key in ("a", "b", "c"):
                window.record(key, limit=1, window_seconds=60)
        assert window.size == 2
        assert any("evicted a live bucket" in r.getMessage() for r in caplog.records)

    def test_a_non_positive_bound_is_refused(self):
        with pytest.raises(ValueError, match="max_keys"):
            InMemorySlidingWindow(max_keys=0)
