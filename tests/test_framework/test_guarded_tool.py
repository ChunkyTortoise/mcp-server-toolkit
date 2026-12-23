"""guarded_tool: identity, then scope, then rate limit, then the tool body."""

from __future__ import annotations

import logging
import time

import jwt
import pytest

from mcp_toolkit import APIKeyAuth, EnhancedMCP, JWTAuth, MCPTestClient
from mcp_toolkit.framework.caching import CacheLayer, InMemoryCache
from mcp_toolkit.framework.rate_limiter import RateLimiter

SECRET = "guarded-tool-test-secret-32-bytes-or-more"


def mint(sub: str | None = "agent-1", scope: str = "orders:write", **claims) -> str:
    payload = {"scope": scope, "exp": time.time() + 300, **claims}
    if sub is not None:
        payload["sub"] = sub
    return jwt.encode(payload, SECRET, algorithm="HS256")


@pytest.fixture
def orders():
    """A server with one guarded tool, its client, and the arguments the body ran with."""
    mcp = EnhancedMCP("orders")
    ran: list[str] = []

    @mcp.guarded_tool(auth=JWTAuth(secret=SECRET), scope="orders:write", max_calls=2)
    async def refund(order_id: str, token: str = "") -> str:
        ran.append(order_id)
        return f"refunded {order_id}"

    return mcp, MCPTestClient(mcp), ran


async def call(client: MCPTestClient, token: str, order_id: str = "42") -> tuple[bool, str]:
    result = await client.call_tool_result("refund", {"order_id": order_id, "token": token})
    return result.is_error, result.content[0].text


async def test_order_is_identity_then_scope_then_limit_then_body(orders):
    _, client, ran = orders
    for _ in range(3):
        assert "Unauthorized" in (await call(client, "forged"))[1]
        assert "Forbidden" in (await call(client, mint(scope="orders:read")))[1]
    assert ran == []

    # Neither refusal above spent the allowance: the caller still has both calls.
    assert await call(client, mint(), "1") == (False, "refunded 1")
    assert await call(client, mint(), "2") == (False, "refunded 2")
    refused, message = await call(client, mint(), "3")
    assert refused and "Rate limited" in message
    # A spent allowance does not hide the earlier checks.
    assert "Unauthorized" in (await call(client, "forged"))[1]
    assert "Forbidden" in (await call(client, mint(scope="orders:read")))[1]
    assert ran == ["1", "2"]


async def test_callers_have_separate_allowances_and_forged_calls_spend_none(orders):
    _, client, ran = orders
    for _ in range(100):
        await call(client, "forged")
    assert [(await call(client, mint("a")))[0] for _ in range(3)] == [False, False, True]
    assert [(await call(client, mint("b")))[0] for _ in range(3)] == [False, False, True]
    assert len(ran) == 4


async def test_callers_with_one_subject_from_two_issuers_are_different_callers(orders):
    _, client, _ = orders
    assert [(await call(client, mint(iss="https://a")))[0] for _ in range(3)] == [False, False, True]
    assert (await call(client, mint(iss="https://b")))[0] is False


async def test_a_token_without_subject_follows_jwtauth_and_shares_one_allowance(orders):
    _, client, _ = orders
    assert [(await call(client, mint(None)))[0] for _ in range(3)] == [False, False, True]
    assert (await call(client, mint("someone")))[0] is False


async def test_one_span_per_call_records_the_outcome_and_no_raw_identity(orders):
    mcp, client, _ = orders
    secret_sub = "reader@example.test"
    await call(client, "forged")
    await call(client, mint(secret_sub, scope="orders:read"))
    for _ in range(3):
        await call(client, mint(secret_sub))
    spans = mcp.telemetry.spans
    assert [s.name for s in spans] == ["tool.refund"] * 5
    outcomes = [s.attributes["tool.outcome"] for s in spans]
    assert len(set(outcomes)) == 4 and outcomes[2:4] == ["ok", "ok"]
    assert secret_sub not in str([s.attributes for s in spans])
    assert secret_sub not in str(list(mcp.rate_limiter._memory._buckets))


async def test_refusals_are_audited_without_the_raw_identity(orders, caplog):
    _, client, _ = orders
    caplog.set_level(logging.INFO, logger="mcp_toolkit.auth.audit")
    await call(client, mint("reader@example.test", scope="orders:read"))
    for _ in range(3):
        await call(client, mint("reader@example.test"))
    assert "scope.denied" in caplog.text and "rate_limit.rejected" in caplog.text
    assert "reader@example.test" not in caplog.text


async def test_api_keys_work_and_no_limit_means_no_limit():
    mcp, auth = EnhancedMCP("keys"), APIKeyAuth()
    auth.register_key("k-1", client_id="svc", scopes=["orders:read"])

    @mcp.guarded_tool(auth=auth, scope="orders:read")
    async def get_order(order_id: str, api_key: str = "") -> str:
        return order_id

    client = MCPTestClient(mcp)
    for i in range(150):
        assert await client.call_tool("get_order", {"order_id": str(i), "api_key": "k-1"}) == str(i)
    assert (await client.call_tool_result("get_order", {"order_id": "1", "api_key": "no"})).is_error


async def test_without_auth_a_local_call_is_refused():
    mcp = EnhancedMCP("http-only")
    ran = []

    @mcp.guarded_tool(scope="orders:read")
    async def get_order(order_id: str) -> str:
        ran.append(order_id)
        return order_id

    result = await MCPTestClient(mcp).call_tool_result("get_order", {"order_id": "1"})
    assert result.is_error and "Unauthorized" in result.content[0].text
    assert ran == []


class TestSharedState:
    """Two processes of one server share limits and cache when given one backend (Redis)."""

    async def test_two_servers_with_one_limiter_share_a_callers_allowance(self):
        limiter = RateLimiter()

        def process() -> MCPTestClient:
            mcp = EnhancedMCP("orders", rate_limiter=limiter)

            @mcp.guarded_tool(auth=JWTAuth(secret=SECRET), scope="orders:write", max_calls=2)
            async def refund(order_id: str, token: str = "") -> str:
                return order_id

            return MCPTestClient(mcp)

        first, second = process(), process()
        assert (await call(first, mint()))[0] is False
        assert (await call(second, mint()))[0] is False
        assert (await call(first, mint()))[0] is True
        assert (await call(second, mint()))[0] is True

    async def test_two_servers_with_one_cache_share_results(self):
        cache = CacheLayer(InMemoryCache())
        ran = []

        def process(name: str) -> MCPTestClient:
            mcp = EnhancedMCP("reports", cache=cache)

            @mcp.cached_tool()
            async def report(day: str) -> str:
                ran.append(name)
                return day

            return MCPTestClient(mcp)

        assert await process("a").call_tool("report", {"day": "mon"}) == "mon"
        assert await process("b").call_tool("report", {"day": "mon"}) == "mon"
        assert ran == ["a"]


class TestMistakesFailAtRegistration:
    def test_auth_needs_a_credential_argument(self):
        mcp = EnhancedMCP("m")
        with pytest.raises(ValueError, match="token"):

            @mcp.guarded_tool(auth=JWTAuth(secret=SECRET), scope="s")
            async def no_credential(order_id: str) -> str: ...

    @pytest.mark.parametrize(
        "kwargs",
        [{"scope": ""}, {"scope": "s", "max_calls": 0}, {"scope": "s", "window_seconds": 0}],
    )
    def test_settings_that_would_disable_a_guard_are_refused(self, kwargs):
        with pytest.raises(ValueError):
            EnhancedMCP("m").guarded_tool(**kwargs)

    def test_stacking_with_another_toolkit_decorator_still_raises(self):
        mcp = EnhancedMCP("m")
        with pytest.raises(ValueError, match="already registered"):

            @mcp.rate_limited_tool()
            @mcp.guarded_tool(scope="s")
            async def twice(order_id: str) -> str: ...
