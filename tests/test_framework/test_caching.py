"""Tests for caching module."""

import asyncio
import fnmatch
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from enum import KEEP, Enum, Flag, StrEnum
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr

from mcp_toolkit.framework.caching import CacheLayer, InMemoryCache, RedisCache


class Account(BaseModel):
    name: str = "a"
    token: str = Field(default="", repr=False)


class Filter(BaseModel):
    owner: str | None = None


class OtherFilter(Filter):
    pass


class Open(BaseModel):
    model_config = ConfigDict(extra="allow")


class Stamped(BaseModel):
    _stamp: str = PrivateAttr(default="")


def _stamped(stamp: str) -> Stamped:
    model = Stamped()
    model._stamp = stamp
    return model


class Login(BaseModel):
    password: SecretStr


class Color(StrEnum):
    RED = "red"


class Size(Enum):
    S = 1
    M = 2


class Grade(Enum):
    S = 1


@dataclass
class Point:
    x: int


class Masked(str):
    """A home-made secret: its text says nothing about what it holds."""

    def __new__(cls, raw: str) -> "Masked":
        masked = super().__new__(cls, "***")
        masked.raw = raw
        return masked


#: Pairs of different arguments. A tool can tell each pair apart, so a cache must too.
DIFFERENT = {
    "secret": (SecretStr("one"), SecretStr("two")),
    "field-hidden-from-repr": (Account(token="one"), Account(token="two")),
    "field-left-out-or-null": (Filter(), Filter(owner=None)),
    "model-holding-a-secret": (Login(password="one"), Login(password="two")),
    "masked-str": (Masked("one"), Masked("two")),
    "enum-or-its-text": (Color.RED, "red"),
    "enum-members": (Size.S, Size.M),
    "enum-classes": (Size.S, Grade.S),
    "model-classes": (Filter(), OtherFilter()),
    "model-extra-fields": (Open(a="one"), Open(a="two")),
    "model-private-values": (_stamped("one"), _stamped("two")),
    "tuple-or-list": ((1, 2), [1, 2]),
    "int-or-str-dict-key": ({1: "a"}, {"1": "a"}),
    "date-or-its-text": (date(2026, 1, 2), "2026-01-02"),
    "same-instant-other-zone": (
        datetime(2026, 1, 2, 12, tzinfo=UTC),
        datetime(2026, 1, 2, 13, tzinfo=timezone(timedelta(hours=1))),
    ),
    "uuid-or-its-text": (UUID(int=1), str(UUID(int=1))),
    "decimal-or-its-text": (Decimal("1.0"), "1.0"),
    "decimal-precision": (Decimal("1.0"), Decimal("1.00")),
    "bytes-or-their-text": (b"a", "b'a'"),
    "model-or-its-text": (Account(), "name='a'"),
    "bool-or-int": (True, 1),
    "int-or-float": (1, 1.0),
    "value-or-its-encoded-form": (
        Decimal("1"),
        {"\0type": ["decimal.Decimal", "Decimal('1')"]},
    ),
}


def _key(value: object) -> str | None:
    """The key of a call with ``value``, or None when the call is not cacheable."""
    try:
        return CacheLayer.make_key("f", (), {"v": value})
    except ValueError:
        return None


class TestMakeKey:
    @pytest.mark.parametrize("nest", [lambda v: v, lambda v: [v], lambda v: {"in": [{"v": v}]}])
    @pytest.mark.parametrize("pair", DIFFERENT.values(), ids=DIFFERENT.keys())
    def test_different_arguments_never_share_a_key(self, pair, nest):
        first, second = (_key(nest(value)) for value in pair)
        assert first is None or first != second

    def test_plain_json_arguments_keep_their_key(self):
        """The format before typed encoding, so a shared Redis stays warm on upgrade."""
        key = CacheLayer.make_key(
            "f", ("a", 1, 2.5, True, None), {"q": {"b": [1, "x"], "a": None}, "n": "\u00e9"}
        )
        text = r'f:["a", 1, 2.5, true, null]:{"n": "\u00e9", "q": {"a": null, "b": [1, "x"]}}'
        assert key == hashlib.sha256(text.encode()).hexdigest()[:32]

    @pytest.mark.parametrize(
        "make",
        [
            lambda: Account(token="one"),
            lambda: Account(name="b", token="one"),
            lambda: Color.RED,
            lambda: Size.M,
            lambda: (1, (2, 3)),
            lambda: {1: "a", 2: "b"},
            lambda: date(2026, 1, 2),
            lambda: datetime(2026, 1, 2, tzinfo=UTC),
            lambda: UUID(int=1),
            lambda: Decimal("1.0"),
        ],
    )
    def test_equal_typed_arguments_share_a_key(self, make):
        assert _key(make()) is not None
        assert _key(make()) == _key(make())

    @pytest.mark.parametrize(
        ("value", "kind"),
        [
            (SecretStr("hunter2"), "SecretStr"),
            (Login(password="hunter2"), "SecretStr"),
            ([{"deep": (SecretStr("hunter2"),)}], "SecretStr"),
            (Masked("hunter2"), "Masked"),
            (Point(1), "Point"),
            ({1, 2}, "set"),
            (object(), "object"),
        ],
    )
    def test_refuses_a_type_it_cannot_write_exactly(self, value, kind):
        with pytest.raises(ValueError, match=kind) as refused:
            CacheLayer.make_key("f", (), {"v": value})
        assert "hunter2" not in str(refused.value)
        assert "hunter2" not in repr(refused.value.__context__)

    def test_unnamed_flag_values_do_not_share_a_key(self):
        class Loose(Flag, boundary=KEEP):
            READ = 1

        assert _key(Loose(8)) != _key(Loose(16))


class TestInMemoryCache:
    async def test_set_and_get(self, cache):
        await cache.set("key1", "value1")
        result = await cache.get("key1")
        assert result == "value1"

    async def test_get_missing_key(self, cache):
        result = await cache.get("nonexistent")
        assert result is None

    async def test_delete(self, cache):
        await cache.set("key1", "value1")
        await cache.delete("key1")
        result = await cache.get("key1")
        assert result is None

    async def test_clear(self, cache):
        await cache.set("k1", "v1")
        await cache.set("k2", "v2")
        await cache.clear()
        assert cache.size == 0

    async def test_ttl_expiry(self, cache):
        await cache.set("temp", "data", ttl=0)
        await asyncio.sleep(0.01)
        result = await cache.get("temp")
        assert result is None

    async def test_stores_complex_types(self, cache):
        data = {"list": [1, 2, 3], "nested": {"a": True}}
        await cache.set("complex", data)
        result = await cache.get("complex")
        assert result == data

    async def test_size_property(self, cache):
        assert cache.size == 0
        await cache.set("k1", "v1")
        assert cache.size == 1
        await cache.set("k2", "v2")
        assert cache.size == 2

    async def test_delete_nonexistent_no_error(self, cache):
        await cache.delete("ghost")  # should not raise


class TestCacheLayer:
    async def test_set_and_get(self, cache_layer):
        await cache_layer.set("test", "value", ttl=60)
        result = await cache_layer.get("test")
        assert result == "value"

    async def test_make_key_deterministic(self):
        k1 = CacheLayer.make_key("func", (1, 2), {"a": "b"})
        k2 = CacheLayer.make_key("func", (1, 2), {"a": "b"})
        assert k1 == k2

    async def test_make_key_different_for_different_args(self):
        k1 = CacheLayer.make_key("func", (1,), {})
        k2 = CacheLayer.make_key("func", (2,), {})
        assert k1 != k2

    async def test_is_initialized(self):
        layer = CacheLayer()
        assert layer.is_initialized is False
        layer.initialize()
        assert layer.is_initialized is True

    async def test_delete(self, cache_layer):
        await cache_layer.set("del-me", "data")
        await cache_layer.delete("del-me")
        result = await cache_layer.get("del-me")
        assert result is None

    async def test_clear(self, cache_layer):
        await cache_layer.set("a", 1)
        await cache_layer.set("b", 2)
        await cache_layer.clear()
        assert await cache_layer.get("a") is None
        assert await cache_layer.get("b") is None


class TestRedisCache:
    def _make_mock_redis(self, ping_ok: bool = True) -> MagicMock:
        """Build a mock Redis client with async methods."""
        client = MagicMock()
        client.ping = AsyncMock(return_value=True if ping_ok else (_ for _ in ()).throw(Exception("refused")))
        client.get = AsyncMock(return_value=None)
        client.setex = AsyncMock(return_value=True)
        client.delete = AsyncMock(return_value=1)
        client.keys = AsyncMock(return_value=[])
        return client

    async def test_get_miss_returns_none(self):
        cache = RedisCache()
        mock_client = self._make_mock_redis()
        mock_client.get = AsyncMock(return_value=None)
        cache._client = mock_client
        result = await cache.get("missing")
        assert result is None

    async def test_set_and_get_roundtrip(self):
        cache = RedisCache()
        mock_client = self._make_mock_redis()
        stored: dict = {}

        async def fake_setex(key, ttl, value):
            stored[key] = value

        async def fake_get(key):
            return stored.get(key)

        mock_client.setex = fake_setex
        mock_client.get = fake_get
        cache._client = mock_client

        await cache.set("foo", {"x": 1}, ttl=60)
        result = await cache.get("foo")
        assert result == {"x": 1}

    async def test_set_prefixes_key_with_mcp(self):
        cache = RedisCache()
        mock_client = self._make_mock_redis()
        seen_keys: list = []

        async def capture_setex(key, ttl, value):
            seen_keys.append(key)

        mock_client.setex = capture_setex
        cache._client = mock_client

        await cache.set("mykey", "value")
        assert seen_keys[0] == "mcp:cache:mykey"

    async def test_delete_calls_redis(self):
        cache = RedisCache()
        mock_client = self._make_mock_redis()
        deleted: list = []

        async def capture_delete(*keys):
            deleted.extend(keys)

        mock_client.delete = capture_delete
        cache._client = mock_client

        await cache.delete("target")
        assert "mcp:cache:target" in deleted

    async def test_clear_deletes_cache_keys_only(self):
        cache = RedisCache()
        mock_client = self._make_mock_redis()
        stored = ["mcp:cache:a", "mcp:cache:b", "mcp:ratelimit:caller"]

        async def matching(pattern):
            return [k for k in stored if fnmatch.fnmatch(k, pattern)]

        mock_client.keys = matching
        deleted: list = []

        async def capture_delete(*keys):
            deleted.extend(keys)

        mock_client.delete = capture_delete
        cache._client = mock_client

        await cache.clear()
        assert deleted == ["mcp:cache:a", "mcp:cache:b"]

    async def test_clear_with_no_keys_is_safe(self):
        cache = RedisCache()
        mock_client = self._make_mock_redis()
        mock_client.keys = AsyncMock(return_value=[])
        cache._client = mock_client
        await cache.clear()  # should not raise

    async def test_falls_back_to_memory_when_redis_unavailable(self):
        cache = RedisCache(redis_url="redis://nonexistent:9999", fallback_to_memory=True)
        # _get_client will fail; fallback to in-memory
        await cache.set("fallback_key", "fallback_value")
        result = await cache.get("fallback_key")
        assert result == "fallback_value"

    async def test_get_falls_back_to_memory_on_redis_error(self):
        cache = RedisCache(fallback_to_memory=True)
        mock_client = self._make_mock_redis()

        async def raise_on_get(key):
            raise ConnectionError("Redis down")

        mock_client.get = raise_on_get
        cache._client = mock_client
        # Should not raise; falls back to in-memory (returns None since not set there)
        result = await cache.get("any_key")
        assert result is None

    async def test_set_falls_back_to_memory_on_redis_error(self):
        cache = RedisCache(fallback_to_memory=True)
        mock_client = self._make_mock_redis()

        async def raise_on_setex(*args):
            raise ConnectionError("Redis down")

        mock_client.setex = raise_on_setex
        cache._client = mock_client
        # Should not raise; data written to in-memory fallback
        await cache.set("fb_key", "fb_value")
        result = await cache._fallback.get("fb_key")
        assert result == "fb_value"

    async def test_strict_mode_raises_on_connection_error(self):
        cache = RedisCache()  # fallback_to_memory=False by default
        mock_client = self._make_mock_redis()

        async def raise_on_get(key):
            raise ConnectionError("Redis down")

        mock_client.get = raise_on_get
        cache._client = mock_client
        with pytest.raises(ConnectionError):
            await cache.get("any_key")

    async def test_get_parses_json_from_redis(self):
        cache = RedisCache()
        mock_client = self._make_mock_redis()
        mock_client.get = AsyncMock(return_value=json.dumps({"answer": 42}))
        cache._client = mock_client
        result = await cache.get("jsonkey")
        assert result == {"answer": 42}


class TestRedisFallbackPaths:
    """Transient Redis errors: raised by default, absorbed by the in-memory fallback when enabled."""

    @staticmethod
    def _failing_client() -> MagicMock:
        client = MagicMock()
        for name in ("get", "setex", "delete", "keys"):
            setattr(client, name, AsyncMock(side_effect=ConnectionError("down")))
        return client

    async def test_operations_raise_without_fallback(self):
        cache = RedisCache()
        cache._client = self._failing_client()
        with pytest.raises(ConnectionError):
            await cache.get("k")
        with pytest.raises(ConnectionError):
            await cache.set("k", "v")
        with pytest.raises(ConnectionError):
            await cache.delete("k")
        with pytest.raises(ConnectionError):
            await cache.clear()

    async def test_operations_use_memory_fallback_on_errors(self):
        cache = RedisCache(fallback_to_memory=True)
        cache._client = self._failing_client()
        await cache.set("k", "v")  # redis write fails, lands in the fallback
        assert await cache._fallback.get("k") == "v"
        assert await cache.get("k") == "v"
        await cache.delete("k")
        assert await cache._fallback.get("k") is None
        await cache._fallback.set("other", 1)
        await cache.clear()
        assert cache._fallback.size == 0

    async def test_unreachable_server_uses_fallback_for_every_operation(self):
        cache = RedisCache(fallback_to_memory=True)
        with patch.object(cache, "_get_client", AsyncMock(return_value=None)):
            await cache.set("a", 1)
            assert await cache.get("a") == 1
            await cache.delete("a")
            assert await cache.get("a") is None
            await cache.set("b", 2)
            await cache.clear()
            assert await cache.get("b") is None

    async def test_connection_errors_raise_or_fall_back(self):
        failing = MagicMock()
        failing.ping = AsyncMock(side_effect=ConnectionError("refused"))
        odd = MagicMock()
        odd.ping = AsyncMock(side_effect=RuntimeError("auth"))
        for client, exc in ((failing, ConnectionError), (odd, RuntimeError)):
            with patch("redis.asyncio.from_url", return_value=client):
                with pytest.raises(exc):
                    await RedisCache()._get_client()
                assert await RedisCache(fallback_to_memory=True)._get_client() is None
