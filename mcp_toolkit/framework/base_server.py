"""EnhancedMCP: extends MCPServer with caching, rate limiting, and telemetry."""

from __future__ import annotations

import functools
import logging
from typing import Any, Callable

from mcp.server.mcpserver import Context, MCPServer

from mcp_toolkit.framework.auth import _audit, _hash_id
from mcp_toolkit.framework.caching import (
    CacheLayer,
    InMemoryCache,
    UncacheableArgumentsError,
)
from mcp_toolkit.framework.errors import Forbidden, RateLimited
from mcp_toolkit.framework.http_auth import get_request_access_token
from mcp_toolkit.framework.rate_limiter import RateLimiter
from mcp_toolkit.framework.telemetry import TelemetryProvider, annotate_call

logger = logging.getLogger(__name__)


def _is_error_result(result: Any) -> bool:
    """True for the "Error..." string convention tools use to report failures."""
    return isinstance(result, str) and result.startswith("Error")


class EnhancedMCP(MCPServer):
    """Enhanced MCPServer with caching, rate limiting, and telemetry.

    All MCP servers in the toolkit inherit from this class. The decorators
    forward extra keyword arguments (name, title, description, annotations, icons,
    meta, structured_output) to ``MCPServer.tool``. Each decorated call records one
    span. Refusals raise ``ToolError`` subclasses, so clients receive ``isError``.
    """

    def __init__(self, name: str, **kwargs: Any) -> None:
        super().__init__(name, **kwargs)
        self._cache = CacheLayer(InMemoryCache())
        self._cached_tools: set[str] = set()
        self._rate_limiter = RateLimiter()
        self._telemetry = TelemetryProvider(name)
        self._setup_telemetry()
        self._setup_caching()

    def _setup_telemetry(self) -> None:
        self._telemetry.initialize()

    def _setup_caching(self) -> None:
        self._cache.initialize()

    @property
    def cache(self) -> CacheLayer:
        return self._cache

    @property
    def rate_limiter(self) -> RateLimiter:
        return self._rate_limiter

    @property
    def telemetry(self) -> TelemetryProvider:
        return self._telemetry

    def _cache_key(self, tool_name: str, args: tuple, kwargs: dict[str, Any]) -> str:
        # The SDK adds the Context to a call, so a caller of cache_key() cannot name it.
        kwargs = {k: v for k, v in kwargs.items() if not isinstance(v, Context)}
        return f"{self.name}:{tool_name}:{CacheLayer.make_key(tool_name, args, kwargs)}"

    def cache_key(self, tool_name: str, /, **arguments: Any) -> str:
        """Key under which ``cached_tool`` stores one MCP call's result.

        Use it to drop an entry after a write::

            await mcp.cache.delete(mcp.cache_key("get_contact", contact_id="1"))

        ``tool_name`` is the registered name. Pass what an MCP client would send: the
        arguments go through the same conversion and defaults as a call, so ``5``,
        ``5.0`` and ``"5"`` name one entry of a ``float`` parameter. Leave out a
        ``Context`` parameter. A direct Python call to the function is not converted,
        so its entry may have another key. For a model, name the fields the call sent:
        a field left out and a field sent with its default are different arguments.

        Raises ``ValueError`` instead of returning a key that names nothing: for a tool
        that is not a ``cached_tool`` here, an unknown, missing or invalid argument, an
        argument that ``cached_tool`` does not cache, or a tool with ``Resolve(...)``
        parameters, whose values exist only during a call.
        """
        tool = self._tool_manager.get_tool(tool_name) if tool_name in self._cached_tools else None
        if tool is None:
            raise ValueError(f"No cached tool named {tool_name!r} on server {self.name!r}")
        if tool.resolved_params:
            raise ValueError(f"{tool_name!r} has parameters filled by a resolver during the call")
        fields = tool.fn_metadata.arg_model.model_fields
        for name in arguments.keys() - {f.alias or n for n, f in fields.items()}:
            raise ValueError(f"Tool {tool_name!r} has no argument named {name!r}")
        return self._cache_key(tool_name, (), tool.fn_metadata.validate_arguments(arguments))

    def _register_tool(
        self, func: Callable, wrapper: Callable, tool_kwargs: dict[str, Any]
    ) -> Callable:
        """Register ``wrapper`` with MCPServer, refusing a name that is already taken.

        MCPServer keeps the first registration and drops later ones with only a log
        warning, so stacking two toolkit decorators would lose the outer guard.
        """
        name = tool_kwargs.get("name") or func.__name__
        if self._tool_manager.get_tool(name) is not None:
            raise ValueError(
                f"Tool {name!r} is already registered. Stacked toolkit decorators or "
                "a repeated name would silently drop one guard; register each tool once."
            )
        return self.tool(**tool_kwargs)(wrapper)

    def traced_tool(self, **tool_kwargs: Any) -> Callable:
        """Decorator that records one span per call, with the hashed HTTP subject.

        No caching or rate limiting. Extra keyword arguments go to ``MCPServer.tool``.
        """

        def decorator(func: Callable) -> Callable:
            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                async with self._telemetry.tool_call(func.__name__):
                    access = get_request_access_token()
                    if access is not None:
                        annotate_call(
                            **{"mcp.subject": _hash_id(access.subject or access.client_id)}
                        )
                    return await func(*args, **kwargs)

            wrapper.__wrapped__ = func  # type: ignore[attr-defined]
            return self._register_tool(func, wrapper, tool_kwargs)

        return decorator

    def cached_tool(self, ttl: int = 300, **tool_kwargs: Any) -> Callable:
        """Decorator for local tools with automatic response caching.

        Authenticated HTTP calls refuse: a cache hit would skip handler-level
        authorization and the shared local cache has no tenant boundary.
        Results that are "Error..." strings are returned but never cached.
        Entries are keyed by server name, registered tool name and arguments;
        :meth:`cache_key` returns the key, to delete an entry after a write.
        A ``Context`` parameter is not part of the key, so the result must not depend on it.
        Arguments may be JSON values, tuples, pydantic models, enums, bytes, dates,
        datetimes, decimals and UUIDs. With any other type, such as ``SecretStr``, the
        call runs uncached, and the first such call of each tool logs a warning.

        Usage:
            @mcp.cached_tool(ttl=600)
            async def my_tool(query: str) -> str:
                ...

        Extra keyword arguments (``name``, ``annotations``, ``structured_output``...)
        go to ``MCPServer.tool``.
        """

        def decorator(func: Callable) -> Callable:
            # The registered name, not func.__name__: tools built by one factory share that.
            tool_name = tool_kwargs.get("name") or func.__name__
            warned = False

            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                nonlocal warned
                async with self._telemetry.tool_call(func.__name__) as call:
                    access = get_request_access_token()
                    if access is not None:
                        annotate_call(
                            **{"mcp.subject": _hash_id(access.subject or access.client_id)}
                        )
                        raise Forbidden(
                            "Forbidden: cached_tool is unavailable for authenticated HTTP calls"
                        )
                    cache_key = None
                    try:
                        cache_key = self._cache_key(tool_name, args, kwargs)
                    except UncacheableArgumentsError as exc:
                        if not warned:
                            logger.warning("cached_tool(%s) ran uncached: %s", tool_name, exc)
                            warned = True
                    cached = await self._cache.get(cache_key) if cache_key else None
                    if cached is not None:
                        call["cache_hit"] = True
                        return cached
                    call["cache_hit"] = False
                    result = await func(*args, **kwargs)
                    # Tools report failures as "Error..." strings. Caching one would
                    # replay a transient failure for the whole TTL after recovery.
                    if cache_key and not _is_error_result(result):
                        await self._cache.set(cache_key, result, ttl=ttl)
                    return result

            wrapper.__wrapped__ = func
            registered = self._register_tool(func, wrapper, tool_kwargs)
            self._cached_tools.add(tool_name)
            return registered

        return decorator

    def rate_limited_tool(
        self, max_calls: int = 100, window_seconds: int = 60, **tool_kwargs: Any
    ) -> Callable:
        """Decorator for tools with per-caller rate limiting.

        Verified HTTP identity takes precedence over caller-supplied arguments.
        Local calls fall back to caller_id, client_id or user_id arguments.

        Usage:
            @mcp.rate_limited_tool(max_calls=10, window_seconds=60)
            async def my_tool(query: str) -> str:
                ...
        """

        def decorator(func: Callable) -> Callable:
            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                async with self._telemetry.tool_call(func.__name__):
                    access = get_request_access_token()
                    if access is not None:
                        caller_id = access.subject or access.client_id
                        annotate_call(**{"mcp.subject": _hash_id(caller_id)})
                    else:
                        caller_id = (
                            kwargs.get("caller_id")  # type: ignore[assignment]  # narrowed to str by the falsy check below
                            or kwargs.get("client_id")
                            or kwargs.get("user_id")
                        )
                    if not caller_id:
                        caller_id = "default"
                        logger.warning(
                            "rate_limited_tool(%s): no caller_id/client_id/user_id in kwargs; "
                            "all unidentified callers share a single rate-limit bucket. "
                            "Pass one of those kwargs to get per-caller limiting.",
                            func.__name__,
                        )
                    rate_key = f"{func.__name__}:{caller_id}"
                    if access is not None:
                        issuer = (access.claims or {}).get("iss", "")
                        kind = "sub" if access.subject else "client"
                        rate_key = (
                            f"{func.__name__}:{_hash_id(str(issuer))}:{kind}:{_hash_id(caller_id)}"
                        )
                    allowed = await self._rate_limiter.check(
                        key=rate_key,
                        max_calls=max_calls,
                        window=window_seconds,
                    )
                    if not allowed:
                        _audit(
                            "rate_limit.rejected",
                            tool=func.__name__,
                            # caller_id is a tool argument and may be personal data;
                            # a hash prefix still correlates repeat offenders.
                            caller_hash=_hash_id(str(caller_id)),
                            max_calls=max_calls,
                            window_seconds=window_seconds,
                        )
                        raise RateLimited(f"Rate limited: retry after {window_seconds}s")
                    return await func(*args, **kwargs)

            wrapper.__wrapped__ = func
            return self._register_tool(func, wrapper, tool_kwargs)

        return decorator

    def auth_tool(self, auth: Any, required_scope: str = "", **tool_kwargs: Any) -> Callable:
        """Decorator for tools requiring authentication and optional scope.

        Combines ``@mcp.tool()`` with ``@requires_scope(auth, scope)``. The
        tool function must accept a ``token`` or ``api_key`` kwarg. A refusal
        raises ``Unauthorized`` or ``Forbidden`` and the tool body never runs.
        Extra keyword arguments go to ``MCPServer.tool``.

        Usage::

            @mcp.auth_tool(jwt_auth, required_scope="db:read")
            async def query_database(sql: str, token: str = "") -> str:
                ...
        """
        from mcp_toolkit.framework.auth import requires_scope

        def decorator(func: Callable) -> Callable:
            guarded = requires_scope(auth, required_scope)(func)

            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                async with self._telemetry.tool_call(func.__name__):
                    return await guarded(*args, **kwargs)

            wrapper.__wrapped__ = func
            return self._register_tool(func, wrapper, tool_kwargs)

        return decorator
