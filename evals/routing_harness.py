"""Run the routing evals through the production ``query_cheap`` and ``query_best`` tools.

The earlier runner copied the priority loop into the eval file, so a bug in the
real loop (``servers/multi_llm/server.py``) could not fail an eval. This harness
configures the real server module with stub providers that record the
``(provider, model)`` they were asked for, calls the tool through the in-process
MCP client, and reports which provider answered. No network, no API key.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from mcp_toolkit.framework.testing import MCPTestClient
from mcp_toolkit.servers.multi_llm import server as multi_llm
from mcp_toolkit.servers.multi_llm.models import CircuitBreaker, LLMResponse, ProviderName

_ANSWER_RE = re.compile(r"^\*\*(?P<provider>[a-z]+)\*\* / (?P<model>\S+)")


@dataclass
class StubProvider:
    """A provider that answers instantly, or raises when ``fail`` is set.

    ``records_failures`` mirrors the real providers, which trip their own
    circuit breaker inside ``query``. Set it False to model a third-party
    provider that raises without telling its breaker.
    """

    name: ProviderName
    model: str
    fail: bool = False
    records_failures: bool = True
    circuit_breaker: CircuitBreaker = field(default_factory=CircuitBreaker)
    calls: list[str] = field(default_factory=list)

    @property
    def provider_name(self) -> ProviderName:
        return self.name

    @property
    def default_model(self) -> str:
        return self.model

    @property
    def is_available(self) -> bool:
        return not self.circuit_breaker.is_open()

    async def query(
        self,
        prompt: str,
        model: str = "",
        system_prompt: str = "",
        temperature: float = 0.7,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        self.calls.append(model or self.model)
        if self.fail:
            if self.records_failures:
                self.circuit_breaker.record_failure()
            raise RuntimeError("stub provider is down")
        self.circuit_breaker.record_success()
        return LLMResponse(self.name, model or self.model, "ok", 1, 1, 0.0, 1.0)


def stub_providers() -> dict[ProviderName, StubProvider]:
    return {
        ProviderName.GEMINI: StubProvider(ProviderName.GEMINI, "gemini-2.5-pro"),
        ProviderName.OPENAI: StubProvider(ProviderName.OPENAI, "gpt-5.5"),
        ProviderName.XAI: StubProvider(ProviderName.XAI, "grok-4.20-0309-non-reasoning"),
    }


def trip(provider: StubProvider) -> None:
    """Open the provider's breaker the way three real failures would."""
    for _ in range(provider.circuit_breaker.failure_threshold):
        provider.circuit_breaker.record_failure()


async def call_route(
    tool: str, providers: dict[ProviderName, StubProvider], prompt: str = "hi"
) -> str:
    """Call ``tool`` ("query_cheap" or "query_best") on the real server; return its text."""
    previous = multi_llm._providers  # restored below so the harness never wipes real config
    multi_llm.configure(providers=dict(providers))  # type: ignore[arg-type]
    await multi_llm.mcp.cache.clear()
    # The tools are rate limited per caller and these calls carry none, so every call
    # shares one bucket; clear it so a run of cases (or a test suite) never hits the limit.
    await multi_llm.mcp.rate_limiter.reset_all()
    try:
        return str(await MCPTestClient(multi_llm.mcp).call_tool(tool, {"prompt": prompt}))
    finally:
        multi_llm.configure(providers=previous)
        await multi_llm.mcp.rate_limiter.reset_all()


def parse_route(text: str) -> tuple[str, str] | None:
    """``(provider, model)`` from a formatted answer, or None for an error string."""
    found = _ANSWER_RE.match(text)
    return (found["provider"], found["model"]) if found else None
