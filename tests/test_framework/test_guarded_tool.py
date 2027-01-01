"""guarded_tool: identity, then scope, then rate limit, then the tool body."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Annotated

import jwt
import pytest
from mcp.server.mcpserver.resolve import Resolve

from mcp_toolkit import APIKeyAuth, EnhancedMCP, JWTAuth, MCPTestClient
from mcp_toolkit.framework.auth import AuthResult, requires_scope
from mcp_toolkit.framework.caching import CacheLayer, InMemoryCache
from mcp_toolkit.framework.errors import Unauthorized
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


class MfaAuth(JWTAuth):
    """A scope check stricter than the stock one: the token must also carry ``mfa``."""

    def check_scope(self, auth_result: AuthResult, required_scope: str) -> bool:
        mfa = auth_result.metadata["payload"].get("mfa") is True
        return mfa and super().check_scope(auth_result, required_scope)


@pytest.mark.parametrize("decorator", ["guarded", "auth"])
async def test_a_custom_check_scope_decides_who_may_call(decorator, caplog):
    mcp, auth, ran = EnhancedMCP("orders"), MfaAuth(secret=SECRET), []
    decorate = {
        "guarded": mcp.guarded_tool(auth=auth, scope="orders:write", max_calls=1),
        "auth": mcp.auth_tool(auth, required_scope="orders:write"),
    }[decorator]

    @decorate
    async def refund(order_id: str, token: str = "") -> str:
        ran.append(order_id)
        return f"refunded {order_id}"

    client = MCPTestClient(mcp)
    with caplog.at_level(logging.INFO, logger="mcp_toolkit.auth.audit"):
        refused, message = await call(client, mint())
    assert refused and "Forbidden" in message
    assert ran == [] and "scope.denied" in caplog.text
    # The refusal spent no allowance, and the stock scope rule still applies on top.
    assert "Forbidden" in (await call(client, mint(scope="orders:read", mfa=True)))[1]
    assert await call(client, mint(mfa=True)) == (False, "refunded 42")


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


def test_a_decorated_function_cannot_be_registered_again_under_another_name():
    """Stacking would leave the inner registration callable without the outer guard."""
    mcp = EnhancedMCP("stacked")

    @mcp.traced_tool(name="public")
    async def read_order(order_id: str) -> str:
        return order_id

    with pytest.raises(ValueError, match="already registered"):
        mcp.guarded_tool(scope="orders:read", name="private")(read_order)


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_function_registered_with_the_plain_sdk_decorator_cannot_be_guarded(wrapped):
    """The SDK registers the bare function, which would stay callable without the guard."""
    mcp = EnhancedMCP("plain")

    @mcp.tool()
    async def do_refund(order_id: str) -> str:
        return order_id

    @functools.wraps(do_refund)
    async def logged(order_id: str) -> str:
        return await do_refund(order_id)

    with pytest.raises(ValueError, match="already registered"):
        mcp.guarded_tool(scope="orders:write", name="refund")(logged if wrapped else do_refund)
    assert [tool.name for tool in mcp._tool_manager.list_tools()] == ["do_refund"]


def test_a_method_registered_with_the_plain_sdk_decorator_cannot_be_guarded():
    class Orders:
        async def refund(self, order_id: str) -> str:
            return order_id

    mcp, orders = EnhancedMCP("method"), Orders()
    mcp.tool()(orders.refund)
    with pytest.raises(ValueError, match="already registered"):
        mcp.guarded_tool(scope="orders:write", name="guarded_refund")(orders.refund)


async def test_one_plain_function_can_be_registered_under_two_names():
    mcp = EnhancedMCP("twice")

    async def read_order(order_id: str) -> str:
        return order_id

    mcp.traced_tool(name="first")(read_order)
    mcp.traced_tool(name="second")(read_order)
    assert await MCPTestClient(mcp).call_tool("second", {"order_id": "42"}) == "42"


@pytest.mark.parametrize("decorator", ["guarded", "traced", "cached", "rate_limited", "auth"])
async def test_a_function_without_async_runs_once_off_the_event_loop(decorator):
    mcp = EnhancedMCP("sync")
    auth = JWTAuth(secret=SECRET)
    decorate = {
        "guarded": mcp.guarded_tool(auth=auth, scope="orders:write", max_calls=1),
        "traced": mcp.traced_tool(),
        "cached": mcp.cached_tool(),
        "rate_limited": mcp.rate_limited_tool(max_calls=1),
        "auth": mcp.auth_tool(auth, required_scope="orders:write"),
    }[decorator]
    threads: list[int] = []

    @decorate
    def refund(order_id: str, token: str = "") -> str:
        threads.append(threading.get_ident())
        return f"refunded {order_id}"

    assert await call(MCPTestClient(mcp), mint()) == (False, "refunded 42")
    assert len(threads) == 1 and threads[0] != threading.get_ident()


async def test_a_slow_plain_tool_does_not_hold_up_a_jwks_sign_in(monkeypatch):
    """The signing-key lookup uses the event loop's default pool, so tools must not fill it."""
    auth = JWTAuth(jwks_uri="https://idp.example/jwks", audience="orders", algorithms=["HS256"])
    monkeypatch.setattr(
        auth._jwks_client, "get_signing_key_from_jwt", lambda token: SimpleNamespace(key=SECRET)
    )
    mcp = EnhancedMCP("orders")
    started, release = threading.Event(), threading.Event()

    @mcp.guarded_tool(auth=JWTAuth(secret=SECRET), scope="orders:write", max_calls=1)
    def export(token: str = "") -> str:
        started.set()
        release.wait(10)
        return "exported"

    @mcp.guarded_tool(auth=auth, scope="orders:write", max_calls=1)
    async def refund(order_id: str, token: str = "") -> str:
        return f"refunded {order_id}"

    client = MCPTestClient(mcp)
    with ThreadPoolExecutor(max_workers=1) as pool:  # one slow tool is enough to fill it
        asyncio.get_running_loop().set_default_executor(pool)
        slow = asyncio.create_task(client.call_tool("export", {"token": mint()}))
        try:
            while not started.is_set():
                await asyncio.sleep(0.01)
            signed_in = asyncio.create_task(call(client, mint(aud="orders")))
            done, _ = await asyncio.wait({signed_in}, timeout=2)
            assert done, "the sign-in waited for the slow tool"
            assert signed_in.result() == (False, "refunded 42")
        finally:
            release.set()
            assert await slow == "exported"


async def test_a_local_caller_argument_cannot_spend_a_guarded_allowance():
    """rate_limited_tool keys on an argument the caller picks; guarded keys live apart."""
    limiter = RateLimiter()
    mcp = EnhancedMCP("orders", rate_limiter=limiter)
    keys: list[str] = []
    check = limiter.check

    async def recording_check(key: str, max_calls: int, window: int) -> bool:
        keys.append(key)
        return await check(key=key, max_calls=max_calls, window=window)

    limiter.check = recording_check  # type: ignore[method-assign]

    @mcp.guarded_tool(auth=JWTAuth(secret=SECRET), scope="orders:write", max_calls=1)
    async def refund(order_id: str, token: str = "") -> str:
        return f"refunded {order_id}"

    @mcp.rate_limited_tool(max_calls=5, name="list_orders")
    async def orders(caller_id: str = "") -> str:
        return "listed"

    client = MCPTestClient(mcp)
    assert await call(client, mint("victim")) == (False, "refunded 42")
    await limiter.reset_all()
    for prefix in ("orders:", "guarded:orders:", ""):
        await client.call_tool("list_orders", {"caller_id": keys[0].removeprefix(prefix)})
    assert await call(client, mint("victim")) == (False, "refunded 42")


async def test_a_positional_credential_is_checked_on_a_direct_call():
    mcp = EnhancedMCP("direct")

    @mcp.guarded_tool(auth=JWTAuth(secret=SECRET), scope="orders:write")
    async def refund(order_id: str, token: str = "") -> str:
        return f"refunded {order_id}"

    assert await refund("42", mint()) == "refunded 42"
    with pytest.raises(Unauthorized):
        await refund("42", "forged")


@pytest.mark.parametrize("decorator", ["guarded", "traced", "cached", "rate_limited", "auth"])
async def test_an_error_string_is_recorded_as_a_failed_call(decorator):
    """cached_tool already treats "Error..." text as a failure; the span must agree."""
    mcp = EnhancedMCP("spans")
    auth = JWTAuth(secret=SECRET)
    decorate = {
        "guarded": mcp.guarded_tool(auth=auth, scope="orders:write"),
        "traced": mcp.traced_tool(),
        "cached": mcp.cached_tool(),
        "rate_limited": mcp.rate_limited_tool(),
        "auth": mcp.auth_tool(auth, required_scope="orders:write"),
    }[decorator]

    @decorate
    async def refund(order_id: str, token: str = "") -> str:
        return "Error: payment provider is down" if order_id == "bad" else "refunded"

    client = MCPTestClient(mcp)
    assert (await call(client, mint(), "bad"))[1].startswith("Error: payment")
    await call(client, mint(), "good")
    failed, worked = mcp.telemetry.spans
    assert (failed.attributes["tool.outcome"], failed.attributes["tool.success"]) == ("error", False)
    assert failed.status == "error"
    assert (worked.attributes["tool.outcome"], worked.attributes["tool.success"]) == ("ok", True)


@pytest.mark.parametrize("decorator", ["traced_tool", "cached_tool", "rate_limited_tool"])
async def test_tools_from_one_factory_are_told_apart_by_their_registered_name(decorator):
    mcp = EnhancedMCP("factory")

    def add(name: str, reply: str) -> None:
        options = {"max_calls": 1} if decorator == "rate_limited_tool" else {}

        @getattr(mcp, decorator)(name=name, **options)
        async def tool(caller_id: str = "") -> str:
            return reply

    add("first", "one")
    add("second", "two")
    client = MCPTestClient(mcp)
    assert await client.call_tool("first", {"caller_id": "a"}) == "one"
    assert await client.call_tool("second", {"caller_id": "a"}) == "two"
    assert [s.attributes["tool.name"] for s in mcp.telemetry.spans] == ["first", "second"]


async def test_text_that_only_begins_with_the_letters_error_is_a_normal_result():
    mcp = EnhancedMCP("words")

    @mcp.traced_tool()
    async def lint() -> str:
        return "Errors found: 0"

    await MCPTestClient(mcp).call_tool("lint", {})
    assert mcp.telemetry.spans[0].attributes["tool.outcome"] == "ok"


async def test_a_rate_limited_tool_never_counts_against_a_guarded_tool():
    """Its caller_id is free text, so its key must not be able to spell a guarded key."""
    mcp = EnhancedMCP("shop")
    checked: list[str] = []
    check = mcp.rate_limiter.check

    async def recording_check(key: str, max_calls: int, window: int) -> bool:
        checked.append(key)
        return await check(key=key, max_calls=max_calls, window=window)

    mcp.rate_limiter.check = recording_check  # type: ignore[method-assign]

    @mcp.guarded_tool(auth=JWTAuth(secret=SECRET), scope="orders:write", max_calls=2)
    async def refund(token: str = "") -> str:
        return "refunded"

    @mcp.rate_limited_tool(name="guarded/shop", max_calls=2)
    async def lookup(caller_id: str = "") -> str:
        return "found"

    client = MCPTestClient(mcp)
    await client.call_tool("refund", {"token": mint()})
    copied = checked[0].removeprefix("guarded/shop:")
    await client.call_tool("guarded/shop", {"caller_id": copied})
    assert checked[1] != checked[0]
    assert await client.call_tool("refund", {"token": mint()}) == "refunded"


@pytest.mark.parametrize("decorator", ["guarded", "rate_limited", "auth", "requires_scope"])
async def test_audit_lines_carry_the_registered_name(decorator, caplog):
    mcp, auth = EnhancedMCP("orders"), JWTAuth(secret=SECRET)

    async def body(token: str = "", caller_id: str = "a") -> str:
        return "done"

    {
        "guarded": mcp.guarded_tool(auth=auth, scope="orders:write", name="refund"),
        "rate_limited": mcp.rate_limited_tool(max_calls=1, name="refund"),
        "auth": mcp.auth_tool(auth, required_scope="orders:write", name="refund"),
        "requires_scope": lambda func: mcp.tool(name="refund")(
            requires_scope(auth, "orders:write", tool_name="refund")(func)
        ),
    }[decorator](body)
    client = MCPTestClient(mcp)
    with caplog.at_level(logging.INFO, logger="mcp_toolkit.auth.audit"):
        for _ in range(2):
            await client.call_tool_result("refund", {"token": mint(scope="orders:read")})
    lines = [json.loads(r.message) for r in caplog.records if r.name == "mcp_toolkit.auth.audit"]
    # The line about the credential itself is written before any tool is known.
    assert {line["tool"] for line in lines if line["event"] != "jwt.accepted"} == {"refund"}


async def load_order(order_id: str) -> str:
    return order_id


@pytest.mark.parametrize("decorator", ["guarded", "auth", "requires_scope"])
def test_a_guard_refuses_parameters_that_would_be_filled_before_its_checks(decorator):
    """The SDK runs resolvers first, so a refused call would still have run them."""
    mcp, auth = EnhancedMCP("orders"), JWTAuth(secret=SECRET)

    async def refund(
        order_id: str, order: Annotated[str, Resolve(load_order)], token: str = ""
    ) -> str:
        return order

    decorate = {
        "guarded": mcp.guarded_tool(auth=auth, scope="orders:write"),
        "auth": mcp.auth_tool(auth, required_scope="orders:write"),
        "requires_scope": lambda func: mcp.tool()(requires_scope(auth, "orders:write")(func)),
    }[decorator]
    with pytest.raises(ValueError, match=r"'refund'.*Resolve.*order\b"):
        decorate(refund)
    assert mcp._tool_manager.list_tools() == []


def _status_server(name: str, limiter: RateLimiter, tool: str = "status") -> MCPTestClient:
    mcp = EnhancedMCP(name, rate_limiter=limiter)

    async def status(caller_id: str = "") -> str:
        return "ok"

    status.__name__ = tool
    mcp.rate_limited_tool(max_calls=1)(status)
    return MCPTestClient(mcp)


async def test_servers_that_share_a_limiter_keep_separate_allowances_per_tool():
    limiter = RateLimiter()
    orders, billing = _status_server("orders", limiter), _status_server("billing", limiter)
    for client in (orders, billing):
        assert await client.call_tool("status", {"caller_id": "u"}) == "ok"
    refused = await orders.call_tool_result("status", {"caller_id": "u"})
    assert refused.is_error and "Rate limited" in refused.content[0].text


async def test_server_and_tool_names_cannot_run_together_in_a_rate_key():
    limiter = RateLimiter()
    first, second = _status_server("a:b", limiter, "c"), _status_server("a", limiter, "b:c")
    assert await first.call_tool("c", {"caller_id": "u"}) == "ok"
    assert await second.call_tool("b:c", {"caller_id": "u"}) == "ok"

    guarded = JWTAuth(secret=SECRET)
    for server, tool in (("a:b", "c"), ("a", "b:c")):
        mcp = EnhancedMCP(server, rate_limiter=limiter)

        @mcp.guarded_tool(auth=guarded, scope="orders:write", max_calls=1, name=tool)
        async def refund(token: str = "") -> str:
            return "refunded"

        assert await MCPTestClient(mcp).call_tool(tool, {"token": mint()}) == "refunded"


async def test_a_keys_own_rate_limit_is_stored_but_not_enforced():
    """docs/LIMITS.md says so. If this fails because keys are now limited, update that line."""
    mcp, auth = EnhancedMCP("key-limit"), APIKeyAuth()
    auth.register_key("k-1", "client-1", rate_limit=1)

    @mcp.guarded_tool(auth=auth, scope="read")
    async def get_order(order_id: str, api_key: str = "") -> str:
        return order_id

    client = MCPTestClient(mcp)
    for i in range(3):
        assert await client.call_tool("get_order", {"order_id": str(i), "api_key": "k-1"}) == str(i)
