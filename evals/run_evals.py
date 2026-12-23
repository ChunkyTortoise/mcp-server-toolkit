#!/usr/bin/env python3
"""Routing eval runner for mcp-server-toolkit.

Routing cases call the production ``query_cheap`` and ``query_best`` tools
(servers/multi_llm/server.py) through the in-process MCP client with stub
providers, so a bug in the real fallback loop fails an eval. No live API calls,
no API keys. A case with ``"expected_fail": true`` pins a known gap: it must
fail, and a pass is reported as an error so the pin gets removed.

Usage:
    python evals/run_evals.py
    python evals/run_evals.py --verbose   # every case, plus library log output
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from dataclasses import dataclass
from pathlib import Path

# Add repo root to path when running directly
sys.path.insert(0, str(Path(__file__).parent.parent))

from mcp.server.mcpserver.exceptions import ToolError

from evals.routing_harness import StubProvider, call_route, parse_route, stub_providers, trip
from mcp_toolkit.servers.multi_llm.models import CircuitBreaker, ProviderName


@dataclass
class EvalResult:
    case_id: str
    description: str
    passed: bool
    expected: str
    actual: str
    error: str = ""


def _make_providers(scenario: str) -> dict[ProviderName, StubProvider]:
    """Build the stub provider map for the named scenario."""
    providers = stub_providers()
    only = {
        "openai_only": ProviderName.OPENAI,
        "gemini_only": ProviderName.GEMINI,
        "xai_only": ProviderName.XAI,
    }
    if scenario == "all_providers":
        return providers
    if scenario in only:
        return {only[scenario]: providers[only[scenario]]}
    failing = {"gemini_failing": ProviderName.GEMINI, "openai_failing": ProviderName.OPENAI}
    if scenario in failing:
        providers[failing[scenario]].fail = True
        return providers
    tripped = {
        "gemini_flash_lite_open": [ProviderName.GEMINI],
        "gemini_all_open": [ProviderName.GEMINI],
        "gemini_and_openai_open": [ProviderName.GEMINI, ProviderName.OPENAI],
        "openai_open": [ProviderName.OPENAI],
        "all_open": [ProviderName.GEMINI, ProviderName.OPENAI, ProviderName.XAI],
    }
    if scenario in tripped:
        for name in tripped[scenario]:
            trip(providers[name])
        return providers
    raise ValueError(f"Unknown scenario: {scenario}")


def _recovery_after_outage(tool: str) -> tuple[str, str]:
    """Total outage, then every provider recovers: what does the next identical call return?

    Returns (expected, actual). The tool should answer from the first provider once
    the providers are back. The outage raises ``ToolError``, which is never cached, so
    the identical call after recovery is answered instead of replaying the error.
    """
    from mcp_toolkit.servers.multi_llm import server as multi_llm

    providers = stub_providers()
    for p in providers.values():
        p.fail = True
    try:
        asyncio.run(call_route(tool, providers))
    except ToolError:
        pass
    else:
        return "an error result during the outage", "a successful result"
    for p in providers.values():
        p.fail = False
        p.circuit_breaker = CircuitBreaker()
    multi_llm.configure(providers=dict(providers))  # type: ignore[arg-type]
    try:
        from mcp_toolkit.framework.testing import MCPTestClient

        # Same prompt as the outage call, and the cache is deliberately not cleared.
        text = asyncio.run(MCPTestClient(multi_llm.mcp).call_tool(tool, {"prompt": "hi"}))
    finally:
        multi_llm.configure(providers={})
        asyncio.run(multi_llm.mcp.rate_limiter.reset_all())
    route = parse_route(str(text))
    return "an answer from a recovered provider", f"{route[0]}/{route[1]}" if route else str(text)


def parse_route_ok(actual: str) -> bool:
    """True when ``actual`` looks like ``provider/model`` and not an error string."""
    return "/" in actual and not actual.startswith("Error")


def run_case(case: dict) -> EvalResult:
    """Run a single eval case and return the result."""
    case_id = case["id"]
    description = case["description"]
    tool = case["tool"]
    scenario = case.get("scenario")

    try:
        if tool == "cache":
            from mcp_toolkit.framework.caching import CacheLayer

            cache = CacheLayer()
            op = case["operation"]

            if op == "set_get":
                key = CacheLayer.make_key("f", ("v",), {})
                asyncio.run(cache.set(key, "hello", ttl=300))
                result = asyncio.run(cache.get(key))
                passed = result == "hello"
                return EvalResult(case_id, description, passed, "hello", str(result))

            elif op == "get_missing":
                key = CacheLayer.make_key("missing", ("x",), {})
                result = asyncio.run(cache.get(key))
                passed = result is None
                return EvalResult(case_id, description, passed, "None", str(result))

            elif op == "ttl_expiry":
                key = CacheLayer.make_key("ttl", ("v",), {})
                asyncio.run(cache.set(key, "temp", ttl=1))
                time.sleep(1.1)
                result = asyncio.run(cache.get(key))
                passed = result is None
                return EvalResult(case_id, description, passed, "None", str(result))

            elif op == "key_determinism":
                k1 = CacheLayer.make_key("f", ("a",), {"b": 1})
                k2 = CacheLayer.make_key("f", ("a",), {"b": 1})
                passed = k1 == k2
                return EvalResult(
                    case_id, description, passed, "same_key", f"k1={k1[:8]} k2={k2[:8]}"
                )

            elif op == "key_uniqueness":
                k1 = CacheLayer.make_key("f", ("a",), {})
                k2 = CacheLayer.make_key("f", ("b",), {})
                passed = k1 != k2
                return EvalResult(
                    case_id, description, passed, "different_keys", f"k1={k1[:8]} k2={k2[:8]}"
                )

            elif op == "clear":
                key = CacheLayer.make_key("clr", ("v",), {})
                asyncio.run(cache.set(key, "data", ttl=300))
                asyncio.run(cache.clear())
                result = asyncio.run(cache.get(key))
                passed = result is None
                return EvalResult(case_id, description, passed, "None", str(result))

            elif op == "overwrite":
                key = CacheLayer.make_key("ow", ("v",), {})
                asyncio.run(cache.set(key, "old", ttl=300))
                asyncio.run(cache.set(key, "new", ttl=300))
                result = asyncio.run(cache.get(key))
                passed = result == "new"
                return EvalResult(case_id, description, passed, "new", str(result))

            return EvalResult(case_id, description, False, "known op", f"unknown op: {op}")

        elif tool == "a2a":
            from mcp_toolkit import EnhancedMCP
            from mcp_toolkit.framework.a2a_adapter import A2AAdapter

            mcp = EnhancedMCP("eval-test")

            @mcp.tool()
            async def answer(question: str) -> str:
                return f"Answer: {question}"

            adapter = A2AAdapter(mcp, base_url="http://eval.local")
            op = case["operation"]

            if op == "valid_tool":
                status = asyncio.run(adapter.handle_task("t1", "answer", {"question": "hi"}))
                passed = status.status == "completed"
                return EvalResult(case_id, description, passed, "completed", status.status)

            elif op == "unknown_tool":
                status = asyncio.run(adapter.handle_task("t2", "nonexistent_tool", {}))
                passed = status.status == "failed"
                return EvalResult(case_id, description, passed, "failed", status.status)

            elif op == "agent_card":
                card = asyncio.run(adapter.get_agent_card())
                passed = isinstance(card, dict) and "skills" in card and len(card["skills"]) >= 1
                return EvalResult(
                    case_id, description, passed, "dict with skills>=1", str(type(card))
                )

            elif op == "task_status":
                asyncio.run(adapter.handle_task("t3", "answer", {"question": "test"}))
                status = adapter.get_task_status("t3")
                passed = status is not None and status.task_id == "t3"
                return EvalResult(
                    case_id,
                    description,
                    passed,
                    "task_id=t3",
                    str(status.task_id if status else None),
                )

            elif op == "list_tasks":
                asyncio.run(adapter.handle_task("t4", "answer", {"question": "a"}))
                asyncio.run(adapter.handle_task("t5", "answer", {"question": "b"}))
                tasks = adapter.list_tasks()
                passed = len(tasks) >= 2
                return EvalResult(case_id, description, passed, ">=2 tasks", str(len(tasks)))

            return EvalResult(case_id, description, False, "known op", f"unknown op: {op}")

        elif tool == "rate_limiter":
            from mcp_toolkit.framework.rate_limiter import RateLimitConfig, RateLimiter

            op = case["operation"]

            if op == "first_call":
                rl = RateLimiter()
                result = asyncio.run(rl.check("user1", max_calls=10, window=60))
                passed = result is True
                return EvalResult(case_id, description, passed, "True", str(result))

            elif op == "at_limit":
                rl = RateLimiter()
                for _ in range(3):
                    asyncio.run(rl.check("user2", max_calls=3, window=60))
                result = asyncio.run(rl.check("user2", max_calls=3, window=60))
                passed = result is False
                return EvalResult(case_id, description, passed, "False", str(result))

            elif op == "reset":
                rl = RateLimiter()
                for _ in range(3):
                    asyncio.run(rl.check("user3", max_calls=3, window=60))
                asyncio.run(rl.reset("user3"))
                result = asyncio.run(rl.check("user3", max_calls=3, window=60))
                passed = result is True
                return EvalResult(case_id, description, passed, "True", str(result))

            elif op == "get_remaining":
                rl = RateLimiter(default_config=RateLimitConfig(max_calls=5, window_seconds=60))
                asyncio.run(rl.check("user4"))
                asyncio.run(rl.check("user4"))
                remaining = rl.get_remaining("user4")
                passed = remaining == 3
                return EvalResult(case_id, description, passed, "3", str(remaining))

            return EvalResult(case_id, description, False, "known op", f"unknown op: {op}")

        elif tool == "circuit_breaker":
            cb = CircuitBreaker()
            expected_failures = case["expected_open_after_failures"]
            for i in range(expected_failures - 1):
                cb.record_failure()
                if cb.is_open():
                    return EvalResult(
                        case_id=case_id,
                        description=description,
                        passed=False,
                        expected=f"open after {expected_failures} failures",
                        actual=f"opened early after {i + 1} failures",
                    )
            cb.record_failure()  # final failure
            if cb.is_open():
                return EvalResult(
                    case_id=case_id,
                    description=description,
                    passed=True,
                    expected=f"open after {expected_failures} failures",
                    actual=f"open after {expected_failures} failures",
                )
            return EvalResult(
                case_id=case_id,
                description=description,
                passed=False,
                expected=f"open after {expected_failures} failures",
                actual="still closed",
            )

        # Routing cases: the real tool, stub providers.
        if scenario == "recovery_after_outage":
            expected_str, actual_str = _recovery_after_outage(tool)
            return EvalResult(
                case_id, description, parse_route_ok(actual_str), expected_str, actual_str
            )

        providers = _make_providers(scenario)
        expected_provider = case["expected_provider"]
        expected_model = case["expected_model"]
        expected_str = f"{expected_provider}/{expected_model}"

        result = parse_route(asyncio.run(call_route(tool, providers)))
        if result is None:
            return EvalResult(
                case_id=case_id,
                description=description,
                passed=False,
                expected=expected_str,
                actual="no route selected (error string)",
            )

        actual_provider, actual_model = result
        actual_str = f"{actual_provider}/{actual_model}"
        passed = actual_provider == expected_provider and actual_model == expected_model

        return EvalResult(
            case_id=case_id,
            description=description,
            passed=passed,
            expected=expected_str,
            actual=actual_str,
        )

    except Exception as e:
        return EvalResult(
            case_id=case_id,
            description=description,
            passed=False,
            expected=case.get("expected_provider", "?") + "/" + case.get("expected_model", "?"),
            actual="",
            error=str(e),
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run routing evals for mcp-server-toolkit")
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show all cases, not just failures, and library log output",
    )
    args = parser.parse_args()

    golden_path = Path(__file__).parent / "golden_set.jsonl"
    cases = [json.loads(line) for line in golden_path.read_text().splitlines() if line.strip()]

    # Negative cases (an unknown A2A tool, callers without an id) make the library
    # log warnings and a traceback. Those are the expected path, so they stay off
    # stderr unless --verbose asks for them. The level is always restored.
    library_log = logging.getLogger("mcp_toolkit")
    previous_level = library_log.level
    if not args.verbose:
        library_log.setLevel(logging.CRITICAL)
    results: list[EvalResult] = []
    start = time.monotonic()
    try:
        for case in cases:
            results.append(run_case(case))
    finally:
        library_log.setLevel(previous_level)
    elapsed_ms = (time.monotonic() - start) * 1000

    expected_fail_ids = {c["id"] for c in cases if c.get("expected_fail")}
    normal = [r for r in results if r.case_id not in expected_fail_ids]
    pinned = [r for r in results if r.case_id in expected_fail_ids]
    passed = sum(1 for r in normal if r.passed)
    total = len(normal)
    pass_rate = passed / total * 100
    unexpected_pass = [r for r in pinned if r.passed]

    print(f"\nmcp-server-toolkit routing evals -- {passed}/{total} passed ({pass_rate:.0f}%)")
    print(f"Expected fails pinned: {len(pinned) - len(unexpected_pass)}/{len(pinned)}")
    print(f"Elapsed: {elapsed_ms:.1f}ms\n")

    reasons = {c["id"]: c.get("reason", "") for c in cases}
    for r in results:
        if r.case_id in expected_fail_ids:
            status = "XPASS" if r.passed else "XFAIL"
            if args.verbose or r.passed:
                print(f"  [{status}] {r.case_id}: {r.description}")
                print(f"         known gap: {reasons[r.case_id]}")
                print(f"         expected: {r.expected}")
                print(f"         actual:   {r.actual}")
            continue
        if args.verbose or not r.passed:
            status = "PASS" if r.passed else "FAIL"
            print(f"  [{status}] {r.case_id}: {r.description}")
            if not r.passed:
                print(f"         expected: {r.expected}")
                print(f"         actual:   {r.actual}")
                if r.error:
                    print(f"         error:    {r.error}")

    print()
    if unexpected_pass:
        print(
            f"FAILED: {len(unexpected_pass)} expected-fail case(s) now pass; "
            "remove the pin from golden_set.jsonl."
        )
        return 1
    if passed < total:
        print(f"FAILED: {total - passed} cases did not match expected routing.")
        return 1

    print("All evals passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
