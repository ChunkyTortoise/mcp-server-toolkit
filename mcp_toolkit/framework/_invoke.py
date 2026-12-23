"""Run a tool function the same way whether or not it is async."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable


async def run_tool(func: Callable, args: tuple, kwargs: dict[str, Any]) -> Any:
    """Await an async function; run a plain one in a worker thread, as MCPServer does."""
    if inspect.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    result = await asyncio.to_thread(func, *args, **kwargs)
    return await result if inspect.isawaitable(result) else result
