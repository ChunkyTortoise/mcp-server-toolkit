"""The multi_llm router makes the routing decision the docs describe.

Each test drives a real routing decision through the production ``query_best`` and
``query_cheap`` tools (``servers/multi_llm/server.py``) with stub providers that
record the calls they receive: a provider failure trips its breaker, the next
call skips it, the breaker closes after its cooldown, and the same call falls
back to the next provider when one raises. The assertions are on which provider
was asked and which answered, not on tool names or description text.

Full LLM-as-judge quality evals live in evals/quality/.
"""

from __future__ import annotations

import time

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from evals.routing_harness import StubProvider, call_route, parse_route, stub_providers
from mcp_toolkit.framework.testing import MCPTestClient
from mcp_toolkit.servers.multi_llm.models import ProviderName
from mcp_toolkit.servers.multi_llm.router import BEST_PRIORITY, CHEAP_PRIORITY
from mcp_toolkit.servers.multi_llm.server import mcp as multi_llm_mcp

OPENAI, GEMINI, XAI = ProviderName.OPENAI, ProviderName.GEMINI, ProviderName.XAI


@pytest.fixture
def providers() -> dict[ProviderName, StubProvider]:
    return stub_providers()


class TestRoutingDecisions:
    async def test_best_asks_the_first_provider_in_priority_order(self, providers):
        route = parse_route(await call_route("query_best", providers))
        assert route == (BEST_PRIORITY[0][0].value, BEST_PRIORITY[0][1])
        assert providers[OPENAI].calls == [BEST_PRIORITY[0][1]]
        assert providers[GEMINI].calls == [] and providers[XAI].calls == []

    async def test_cheap_asks_the_first_provider_in_its_own_priority_order(self, providers):
        route = parse_route(await call_route("query_cheap", providers))
        assert route == (CHEAP_PRIORITY[0][0].value, CHEAP_PRIORITY[0][1])
        assert providers[OPENAI].calls == [] and providers[XAI].calls == []

    async def test_a_raising_provider_is_skipped_within_the_same_call(self, providers):
        providers[OPENAI].fail = True
        route = parse_route(await call_route("query_best", providers))
        assert route == ("gemini", "gemini-2.5-pro")
        assert providers[OPENAI].calls == ["gpt-5.5"]  # it was asked first and failed
        assert providers[GEMINI].calls == ["gemini-2.5-pro"]

    async def test_three_failures_open_the_breaker_and_the_next_call_skips_it(self, providers):
        providers[OPENAI].fail = True
        for i in range(3):
            await call_route("query_best", providers, prompt=f"attempt {i}")
        assert providers[OPENAI].circuit_breaker.is_open()
        asked_before = len(providers[OPENAI].calls)

        route = parse_route(await call_route("query_best", providers, prompt="after the trip"))

        assert route == ("gemini", "gemini-2.5-pro")
        assert len(providers[OPENAI].calls) == asked_before, "open breaker must not be called"

    async def test_two_failures_leave_the_breaker_closed(self, providers):
        providers[OPENAI].fail = True
        for i in range(2):
            await call_route("query_best", providers, prompt=f"attempt {i}")
        assert not providers[OPENAI].circuit_breaker.is_open()
        providers[OPENAI].fail = False
        route = parse_route(await call_route("query_best", providers, prompt="recovered"))
        assert route == ("openai", "gpt-5.5")

    async def test_provider_is_asked_again_after_the_cooldown(self, providers):
        providers[OPENAI].fail = True
        for i in range(3):
            await call_route("query_best", providers, prompt=f"attempt {i}")
        assert providers[OPENAI].circuit_breaker.is_open()

        providers[OPENAI].fail = False
        # Move the cooldown deadline into the past instead of sleeping 60 s.
        providers[OPENAI].circuit_breaker._open_until = time.monotonic() - 1
        route = parse_route(await call_route("query_best", providers, prompt="after cooldown"))

        assert route == ("openai", "gpt-5.5")
        assert not providers[OPENAI].circuit_breaker.is_open()

    async def test_every_provider_down_returns_an_error_not_a_route(self, providers):
        for p in providers.values():
            p.fail = True
        with pytest.raises(ToolError, match="No premium providers available"):
            await call_route("query_best", providers)
        assert [len(p.calls) for p in providers.values()] == [1, 1, 1]


class TestQueryModelClamping:
    """The values handed to the provider are clamped; assert them, not the reply text."""

    @pytest.fixture
    async def seen(self):
        from mcp_toolkit.servers.multi_llm import server

        recorded: dict[str, float | int] = {}

        class Recording(StubProvider):
            async def query(self, prompt, model="", system_prompt="", temperature=0.7, max_tokens=1024):
                recorded["temperature"], recorded["max_tokens"] = temperature, max_tokens
                return await super().query(prompt, model, system_prompt, temperature, max_tokens)

        server.configure(providers={GEMINI: Recording(GEMINI, "gemini-2.5-pro")})
        yield recorded
        server.configure(providers={})

    @pytest.mark.parametrize(
        ("given", "expected"), [(-1.0, 0.0), (0.0, 0.0), (0.7, 0.7), (2.0, 2.0), (5.0, 2.0)]
    )
    async def test_temperature_is_clamped_to_0_2(self, seen, given, expected):
        result = await MCPTestClient(multi_llm_mcp).call_tool(
            "query_model",
            {"provider": "gemini", "model": "m", "prompt": "hi", "temperature": given},
        )
        assert parse_route(result) == ("gemini", "m")
        assert seen["temperature"] == expected

    @pytest.mark.parametrize(
        ("given", "expected"), [(-5, 1), (0, 1), (1, 1), (1024, 1024), (128_000, 128_000), (999_999, 128_000)]
    )
    async def test_max_tokens_is_clamped_to_1_128000(self, seen, given, expected):
        result = await MCPTestClient(multi_llm_mcp).call_tool(
            "query_model",
            {"provider": "gemini", "model": "m", "prompt": "hi", "max_tokens": given},
        )
        assert parse_route(result) == ("gemini", "m")
        assert seen["max_tokens"] == expected


class TestToolSurface:
    async def test_server_exposes_exactly_the_documented_tools(self):
        tools = await MCPTestClient(multi_llm_mcp).list_tools()
        assert {t["name"] for t in tools} == {
            "query_model",
            "get_second_opinion",
            "query_cheap",
            "query_best",
            "list_providers",
        }
        assert all(t.get("description", "").strip() for t in tools)


class TestHarnessRestoresConfig:
    async def test_call_route_restores_previously_configured_providers(self, providers):
        from mcp_toolkit.servers.multi_llm import server as multi_llm

        sentinel = stub_providers()
        multi_llm.configure(providers=sentinel)  # type: ignore[arg-type]
        try:
            await call_route("query_best", providers)
            assert multi_llm._providers is sentinel
        finally:
            multi_llm.configure(providers={})
