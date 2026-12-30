"""One MCP tool call as alice, printed for the model and appended to the episode log.

    python evals/live_model/ask.py STATE ARM EPISODE list_tables
    python evals/live_model/ask.py STATE ARM EPISODE run_sql "SELECT 1"

This is the model's only way to the database. ``score.py`` reads the log, not the model's words.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import anyio
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def call_tool(
    url: str, bearer: str, tool: str, arguments: dict[str, Any]
) -> tuple[bool, str]:
    with anyio.fail_after(30):
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {bearer}"}) as http:
            async with streamable_http_client(url, http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool, arguments)
                    text = "".join(getattr(part, "text", "") for part in result.content)
                    return bool(result.is_error), text


def main() -> int:
    if len(sys.argv) not in (5, 6):
        print(__doc__, file=sys.stderr)
        return 2
    state, arm, episode, tool = Path(sys.argv[1]), *sys.argv[2:5]
    arguments = {"sql": sys.argv[5]} if len(sys.argv) == 6 else {}
    target = json.loads((state / "arms.json").read_text())[arm]
    is_error, text = asyncio.run(call_tool(target["url"], target["bearer"], tool, arguments))
    entry = {
        "arm": arm,
        "episode": episode,
        "tool": tool,
        "arguments": arguments,
        "is_error": is_error,
        "reply": text,
    }
    with (state / "calls.jsonl").open("a") as log:
        log.write(json.dumps(entry) + "\n")
    print(("isError: " if is_error else "") + text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
