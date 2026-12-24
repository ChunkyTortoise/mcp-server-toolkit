"""Tests for EnhancedMCP base server."""

from typing import Annotated

import pytest
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resolve import Resolve
from pydantic import BaseModel, Field, SecretStr

from mcp_toolkit.framework.base_server import EnhancedMCP
from mcp_toolkit.framework.caching import CacheLayer, RedisCache
from mcp_toolkit.framework.testing import MCPTestClient


class Item(BaseModel):
    sku: str
    count: int = 1


class Account(BaseModel):
    name: str
    token: str = Field(default="", repr=False)


class Filter(BaseModel):
    owner: str | None = None


class Login(BaseModel):
    password: SecretStr


class TestEnhancedMCPInit:
    def test_creates_with_name(self):
        server = EnhancedMCP("test-server")
        assert server.name == "test-server"

    def test_has_cache(self):
        server = EnhancedMCP("test")
        assert server.cache is not None
        assert server.cache.is_initialized

    def test_has_rate_limiter(self):
        server = EnhancedMCP("test")
        assert server.rate_limiter is not None

    def test_has_telemetry(self):
        server = EnhancedMCP("test")
        assert server.telemetry is not None
        assert server.telemetry.is_initialized


class TestCachedTool:
    @pytest.fixture
    def server_with_cached_tool(self):
        server = EnhancedMCP("cache-test")
        call_count = {"value": 0}

        @server.cached_tool(ttl=300)
        async def greet(name: str) -> str:
            call_count["value"] += 1
            return f"Hello, {name}!"

        return server, call_count

    async def test_cached_tool_returns_result(self, server_with_cached_tool):
        server, _ = server_with_cached_tool
        client = MCPTestClient(server)
        result = await client.call_tool("greet", {"name": "World"})
        assert result == "Hello, World!"

    async def test_cached_tool_caches_second_call(self, server_with_cached_tool):
        server, call_count = server_with_cached_tool
        client = MCPTestClient(server)
        await client.call_tool("greet", {"name": "World"})
        await client.call_tool("greet", {"name": "World"})
        assert call_count["value"] == 1

    async def test_cached_tool_different_args_not_cached(self, server_with_cached_tool):
        server, call_count = server_with_cached_tool
        client = MCPTestClient(server)
        await client.call_tool("greet", {"name": "Alice"})
        await client.call_tool("greet", {"name": "Bob"})
        assert call_count["value"] == 2

    async def test_cached_tool_records_telemetry(self, server_with_cached_tool):
        server, _ = server_with_cached_tool
        client = MCPTestClient(server)
        await client.call_tool("greet", {"name": "Test"})
        assert len(server.telemetry.spans) >= 1

    async def test_cache_key_separates_tools_from_one_factory(self):
        server, runs = EnhancedMCP("factory"), []

        def register(region: str) -> None:
            @server.cached_tool(name=f"stock_{region}")
            async def stock(sku: str) -> str:
                runs.append(region)
                return f"{region}:{sku}"

        register("eu")
        register("us")
        client = MCPTestClient(server)
        for _ in range(2):
            assert await client.call_tool("stock_eu", {"sku": "a"}) == "eu:a"
            assert await client.call_tool("stock_us", {"sku": "a"}) == "us:a"
        assert runs == ["eu", "us"]

    async def test_cache_key_separates_servers_sharing_a_backend(self):
        from mcp_toolkit.framework.caching import InMemoryCache

        shared = InMemoryCache()

        def build(name: str) -> MCPTestClient:
            server = EnhancedMCP(name)
            server.cache.initialize(shared)

            @server.cached_tool()
            async def whoami() -> str:
                return name

            return MCPTestClient(server)

        first, second = build("one"), build("two")
        assert await first.call_tool("whoami", {}) == "one"
        assert await second.call_tool("whoami", {}) == "two"

    async def test_cache_key_lets_a_write_invalidate_a_cached_read(self):
        server, contacts = EnhancedMCP("crm"), {"1": "old"}

        @server.cached_tool(name="get_contact")
        async def read(contact_id: str, region: str = "eu") -> str:
            return f"{contacts[contact_id]}:{region}"

        client = MCPTestClient(server)
        assert await client.call_tool("get_contact", {"contact_id": "1"}) == "old:eu"
        contacts["1"] = "new"
        assert await client.call_tool("get_contact", {"contact_id": "1"}) == "old:eu"
        await server.cache.delete(server.cache_key("get_contact", contact_id="1", region="eu"))
        assert await client.call_tool("get_contact", {"contact_id": "1"}) == "new:eu"

    @pytest.mark.parametrize("sent", [5, 5.0, "5"])
    @pytest.mark.parametrize("named", [5, 5.0, "5"])
    async def test_cache_key_converts_arguments_like_a_call(self, sent, named):
        server, runs = EnhancedMCP("shop"), []

        @server.cached_tool()
        async def price(amount: float, currency: str = "usd") -> str:
            runs.append(amount)
            return f"{amount} {currency}"

        client = MCPTestClient(server)
        for _ in range(2):
            await client.call_tool("price", {"amount": sent})
        assert runs == [5.0]
        await server.cache.delete(server.cache_key("price", amount=named))
        await client.call_tool("price", {"amount": sent})
        assert runs == [5.0, 5.0], "the entry was still there"

    async def test_cache_key_takes_a_dict_or_a_model_for_a_model_parameter(self):
        server, runs = EnhancedMCP("shop"), []

        @server.cached_tool()
        async def quote(item: Item) -> str:
            runs.append(item.sku)
            return item.sku

        client = MCPTestClient(server)
        sent = {"sku": "a", "count": 1}
        for named in (sent, {"sku": "a", "count": "1"}, Item(sku="a", count=1)):
            await client.call_tool("quote", {"item": sent})
            await server.cache.delete(server.cache_key("quote", item=named))
        await client.call_tool("quote", {"item": sent})
        assert runs == ["a"] * 4

    @pytest.mark.parametrize(
        ("kind", "first", "second"),
        [
            (SecretStr, "one", "two"),
            (Login, {"password": "one"}, {"password": "two"}),
            (Account, {"name": "a", "token": "one"}, {"name": "a", "token": "two"}),
            (Filter, {}, {"owner": None}),
            (list[SecretStr], ["one"], ["two"]),
            (dict[str, Account], *({"x": {"name": "a", "token": t}} for t in ("one", "two"))),
            (str | int, "1", 1),
        ],
    )
    async def test_a_caller_never_gets_the_result_of_other_arguments(self, kind, first, second):
        server, runs = EnhancedMCP("accounts"), []

        @server.cached_tool()
        async def lookup(v: kind) -> str:
            runs.append(v)
            return f"result {len(runs)}"

        client = MCPTestClient(server)
        assert await client.call_tool("lookup", {"v": first}) == "result 1"
        assert await client.call_tool("lookup", {"v": second}) == "result 2"

    async def test_a_secret_argument_runs_uncached_and_is_not_logged(self, caplog):
        server, runs = EnhancedMCP("accounts"), []

        @server.cached_tool()
        async def balance(key: SecretStr) -> str:
            runs.append(key)
            return f"balance {len(runs)}"

        client = MCPTestClient(server)
        with caplog.at_level("DEBUG"):
            results = [await client.call_tool("balance", {"key": "hunter2"}) for _ in range(3)]
        assert results == ["balance 1", "balance 2", "balance 3"]
        assert server.cache._backend.size == 0, "a result was stored"
        ours = [r.getMessage() for r in caplog.records if r.name.startswith("mcp_toolkit")]
        assert [m for m in ours if "balance" in m and "SecretStr" in m] == ours, "one clear reason"
        assert len(ours) == 1, "said once, not on every call"
        assert "hunter2" not in caplog.text
        assert [s.attributes["cache_hit"] for s in server.telemetry.spans] == [False] * 3

    async def test_a_failing_uncached_call_raises_only_its_own_error(self):
        server = EnhancedMCP("accounts")

        @server.cached_tool()
        async def balance(key: SecretStr) -> str:
            raise ToolError("no such account")

        with pytest.raises(ToolError, match="no such account") as failed:
            await balance(key=SecretStr("hunter2"))
        assert failed.value.__context__ is None

    async def test_cache_key_refuses_arguments_that_are_not_cached(self):
        server = EnhancedMCP("accounts")

        @server.cached_tool()
        async def balance(key: SecretStr) -> str:
            return "balance"

        with pytest.raises(ValueError, match="SecretStr") as refused:
            server.cache_key("balance", key="hunter2")
        assert "hunter2" not in str(refused.value)

    async def test_a_context_parameter_is_not_part_of_the_key(self):
        server, runs = EnhancedMCP("shop"), []

        @server.cached_tool()
        async def stock(sku: str, ctx: Context) -> str:
            assert isinstance(ctx, Context)
            runs.append(sku)
            return sku

        client = MCPTestClient(server)
        for _ in range(2):
            await client.call_tool("stock", {"sku": "a"})
        assert runs == ["a"], "the second call missed the cache"
        await server.cache.delete(server.cache_key("stock", sku="a"))
        await client.call_tool("stock", {"sku": "a"})
        assert runs == ["a", "a"]

    async def test_cache_key_refuses_what_could_never_name_an_entry(self):
        server = EnhancedMCP("shop")

        @server.cached_tool()
        async def price(amount: float, currency: str = "usd") -> str:
            return f"{amount} {currency}"

        @server.traced_tool()
        async def ping() -> str:
            return "pong"

        def tenant() -> str:
            return "a"

        @server.cached_tool()
        async def report(name: str, owner: Annotated[str, Resolve(tenant)]) -> str:
            return f"{owner}:{name}"

        with pytest.raises(ValueError, match="No cached tool named 'prices'"):
            server.cache_key("prices", amount=5)
        with pytest.raises(ValueError, match="No cached tool named 'ping'"):
            server.cache_key("ping")
        with pytest.raises(ValueError, match="no argument named 'curency'"):
            server.cache_key("price", amount=5, curency="eur")
        with pytest.raises(ValueError, match="amount"):
            server.cache_key("price", currency="eur")
        with pytest.raises(ValueError, match="amount"):
            server.cache_key("price", amount="five")
        with pytest.raises(ValueError, match="filled by a resolver"):
            server.cache_key("report", name="q4")

    @staticmethod
    def _redis_backed(name: str) -> EnhancedMCP:
        """A server on RedisCache, with a dict in place of the Redis connection."""
        stored: dict[str, str] = {}

        class Connection:
            async def get(self, key):
                return stored.get(key)

            async def setex(self, key, ttl, value):
                stored[key] = value

        backend = RedisCache()
        backend._client = Connection()
        return EnhancedMCP(name, cache=CacheLayer(backend))

    async def test_redis_never_replays_a_result_that_json_would_change(self, caplog):
        server, runs = self._redis_backed("shop"), []

        class Order(BaseModel):
            id: str

        @server.cached_tool()
        async def get_order(id: str) -> Order:
            runs.append(id)
            return Order(id=id)

        @server.cached_tool()
        async def nested(id: str) -> dict:
            runs.append(id)
            return {"orders": [Order(id=id)]}

        client = MCPTestClient(server)
        for tool in ("get_order", "nested"):
            first, second = [await client.call_tool_result(tool, {"id": "1"}) for _ in range(2)]
            assert not second.is_error
            assert second.content[0].text == first.content[0].text
        assert runs == ["1"] * 4, "every call ran"
        ours = [r.getMessage() for r in caplog.records if r.name.startswith("mcp_toolkit")]
        assert len([m for m in ours if "get_order" in m and "not plain JSON" in m]) == 1

    async def test_redis_replays_plain_json_and_memory_replays_any_result(self):
        class Order(BaseModel):
            id: str

        for server, result in (
            (self._redis_backed("shop"), {"a": [1, 2.5, None, True, "x"]}),
            (EnhancedMCP("shop"), Order(id="1")),
        ):
            runs = []

            @server.cached_tool()
            async def get_order(id: str):
                runs.append(id)
                return result

            client = MCPTestClient(server)
            first, second = [
                await client.call_tool_result("get_order", {"id": "1"}) for _ in range(2)
            ]
            assert second.content[0].text == first.content[0].text
            assert runs == ["1"], "the second call missed the cache"


class TestRateLimitedTool:
    @pytest.fixture
    def server_with_rate_limited_tool(self):
        server = EnhancedMCP("rate-test")

        @server.rate_limited_tool(max_calls=3, window_seconds=60)
        async def ping() -> str:
            return "pong"

        return server

    async def test_rate_limited_tool_allows_under_limit(self, server_with_rate_limited_tool):
        server = server_with_rate_limited_tool
        client = MCPTestClient(server)
        result = await client.call_tool("ping", {})
        assert result == "pong"

    async def test_rate_limited_tool_blocks_over_limit(self, server_with_rate_limited_tool):
        server = server_with_rate_limited_tool
        client = MCPTestClient(server)
        for _ in range(3):
            await client.call_tool("ping", {})
        result = await client.call_tool_result("ping", {})
        assert result.is_error is True
        assert "Rate limited:" in result.content[0].text
        with pytest.raises(ToolError, match="Rate limited:"):
            await client.call_tool("ping", {})

    async def test_rate_limited_tool_tracks_telemetry(self, server_with_rate_limited_tool):
        server = server_with_rate_limited_tool
        client = MCPTestClient(server)
        await client.call_tool("ping", {})
        assert len(server.telemetry.spans) >= 1


class TestToolRegistration:
    async def test_register_standard_tool(self):
        server = EnhancedMCP("reg-test")

        @server.tool()
        async def add(a: int, b: int) -> str:
            return str(a + b)

        client = MCPTestClient(server)
        result = await client.call_tool("add", {"a": 2, "b": 3})
        assert result == "5"

    async def test_list_tools(self):
        server = EnhancedMCP("list-test")

        @server.tool()
        async def tool_a() -> str:
            return "a"

        @server.tool()
        async def tool_b() -> str:
            return "b"

        client = MCPTestClient(server)
        tools = await client.list_tools()
        names = {t["name"] for t in tools}
        assert "tool_a" in names
        assert "tool_b" in names
