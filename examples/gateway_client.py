"""Call a running mcp-toolkit-gateway with the MCP SDK streamable-HTTP client.

Reads the bearer token from MCP_BEARER_TOKEN (never argv) and prints a
deterministic transcript: the 200 path that a bare curl 401 check cannot cover.

    export MCP_JWT_SECRET=local-demo-secret-change-me-32-bytes-min
    uv run mcp-toolkit-gateway &
    MCP_BEARER_TOKEN=$(uv run mcp-toolkit-gateway --print-demo-token orders:read) \
        uv run python examples/gateway_client.py

The expected output is committed as docs/assets/gateway-transcript.txt and is
compared with a live run by tests/test_gateway/test_transport_auth.py and by the
wheel job in .github/workflows/ci.yml.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import anyio
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def transcript(url: str, bearer: str) -> list[str]:
    lines: list[str] = []
    session_ids: list[str | None] = []

    async def record_session_id(response: httpx2.Response) -> None:
        session_ids.append(response.headers.get("mcp-session-id"))

    with anyio.fail_after(30):
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {bearer}"},
            event_hooks={"response": [record_session_id]},
        ) as http:
            async with streamable_http_client(url, http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    lines.append(
                        f"initialize: ok, session id issued: {bool(session_ids and session_ids[0])}"
                    )
                    tools = (await session.list_tools()).tools
                    lines.append("tools: " + ", ".join(sorted(tool.name for tool in tools)))
                    for name in ("get_order", "cancel_order"):
                        result = await session.call_tool(name, {"order_id": "42"})
                        text = result.content[0].text  # type: ignore[union-attr]
                        status = "error" if result.is_error else "ok"
                        lines.append(f"{name} order_id=42 -> {status}: {text}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://127.0.0.1:8000/mcp")
    args = parser.parse_args()
    bearer = os.environ.get("MCP_BEARER_TOKEN")
    if not bearer:
        parser.error("set MCP_BEARER_TOKEN (see --print-demo-token on mcp-toolkit-gateway)")
    print("\n".join(asyncio.run(transcript(args.url, bearer))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
