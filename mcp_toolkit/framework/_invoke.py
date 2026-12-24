"""Run a tool function the same way whether or not it is async."""

from __future__ import annotations

import functools
import inspect
from typing import Any, Callable

import anyio.to_thread


async def run_tool(func: Callable, args: tuple, kwargs: dict[str, Any]) -> Any:
    """Await an async function; run a plain one in a worker thread, as MCPServer does.

    anyio's threads are separate from asyncio's default pool, which signing-key and DNS
    lookups use, so slow plain tools cannot hold up another caller's sign-in.
    """
    if inspect.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    result = await anyio.to_thread.run_sync(functools.partial(func, *args, **kwargs))
    return await result if inspect.isawaitable(result) else result
