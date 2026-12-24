"""EnhancedMCP: extends MCPServer with caching, rate limiting, and telemetry."""

from __future__ import annotations

import functools
import inspect
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer

from mcp_toolkit.framework._invoke import run_tool
from mcp_toolkit.framework.auth import (
    APIKeyAuth,
    AuthResult,
    JWTAuth,
    _audit,
    _hash_id,
    _refusal_reason,
    refuse_resolvers,
)
from mcp_toolkit.framework.caching import (
    CacheLayer,
    InMemoryCache,
    UncacheableArgumentsError,
)
from mcp_toolkit.framework.errors import Forbidden, RateLimited, Unauthorized
from mcp_toolkit.framework.http_auth import get_request_access_token
from mcp_toolkit.framework.rate_limiter import RateLimiter
from mcp_toolkit.framework.telemetry import TelemetryProvider, annotate_call

logger = logging.getLogger(__name__)


def _tool_name(func: Callable, tool_kwargs: dict[str, Any]) -> str:
    """The registered name. Tools built by one factory all share ``func.__name__``."""
    return tool_kwargs.get("name") or func.__name__


def _is_error_result(result: Any) -> bool:
    """True for text that starts with the word "Error", how some tools report a failure.

    Raising ``ToolError`` is better: the client then sees ``isError`` too.
    """
    return isinstance(result, str) and re.match(r"Error\b", result) is not None


def _recorded(result: Any) -> Any:
    """Return ``result``, marking this call's span as failed when it reports an error."""
    if _is_error_result(result):
        annotate_call(**{"tool.outcome": "error"})
    return result


#: Tool arguments that may carry a credential, in the order they are read.
_CREDENTIAL_ARGUMENTS = ("token", "api_key", "authorization")

#: Set on a function once a toolkit decorator has registered it. functools.wraps copies it.
_REGISTERED = "__mcp_toolkit_registered__"


def _layers(func: Callable) -> list[Callable]:
    """``func`` and every function it wraps, following ``functools.wraps``."""
    layers = [func]
    while (inner := getattr(layers[-1], "__wrapped__", None)) is not None:
        layers.append(inner)
    return layers


@dataclass(frozen=True)
class _Caller:
    """A verified caller: who issued the identity, what kind it is, and its scopes."""

    issuer: str
    kind: str  # "sub", "client", or "none" for a signed token that names nobody
    id: str
    scopes: tuple[str, ...] = ()

    @classmethod
    def from_http(cls) -> _Caller | None:
        """The identity the HTTP transport verified for this request, if there is one."""
        access = get_request_access_token()
        if access is None:
            return None
        return cls(
            issuer=str((access.claims or {}).get("iss", "")),
            kind="sub" if access.subject else "client",
            id=access.subject or access.client_id,
            scopes=tuple(access.scopes),
        )

    @property
    def rate_key(self) -> str:
        """Bucket suffix that never contains the raw identity."""
        return f"{_hash_id(self.issuer)}:{self.kind}:{_hash_id(self.id)}"


async def _authenticate_argument(
    auth: JWTAuth | APIKeyAuth | None, arguments: dict[str, Any]
) -> tuple[_Caller, AuthResult]:
    """Verify the credential in the tool arguments, or raise ``Unauthorized``.

    The ``AuthResult`` comes back too, because ``auth.check_scope`` decides from it.
    """
    if auth is None:
        raise Unauthorized("Unauthorized: this tool needs an authenticated HTTP request")
    credential = next((arguments[k] for k in _CREDENTIAL_ARGUMENTS if arguments.get(k)), "")
    result = await auth.authenticate(credential)
    if not result.authenticated:
        raise Unauthorized(f"Unauthorized: {_refusal_reason(result.error)}")
    claims = result.metadata.get("payload") or {}
    subject = claims.get("sub")
    caller = _Caller(
        issuer=str(claims.get("iss", "")),
        kind="sub" if subject else "client" if result.client_id else "none",
        id=str(subject or result.client_id or ""),
        scopes=tuple(result.scopes),
    )
    return caller, result


class EnhancedMCP(MCPServer):
    """Enhanced MCPServer with caching, rate limiting, and telemetry.

    All MCP servers in the toolkit inherit from this class. The decorators
    forward extra keyword arguments (name, title, description, annotations, icons,
    meta, structured_output) to ``MCPServer.tool``. Each decorated call records one
    span. Refusals raise ``ToolError`` subclasses, so clients receive ``isError``.

    ``cache`` and ``rate_limiter`` default to this process's memory. Pass Redis-backed
    ones to share them between processes that serve the same tools::

        EnhancedMCP("orders", rate_limiter=RateLimiter(backend=RedisSlidingWindow(url)))
    """

    def __init__(
        self,
        name: str,
        *,
        cache: CacheLayer | None = None,
        rate_limiter: RateLimiter | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(name, **kwargs)
        self._cache = cache if cache is not None else CacheLayer(InMemoryCache())
        self._cached_tools: set[str] = set()
        self._rate_limiter = rate_limiter if rate_limiter is not None else RateLimiter()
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
        """Register ``wrapper`` with MCPServer, refusing a name or function already taken.

        MCPServer keeps the first registration of a name and drops later ones with only
        a log warning, so stacking two toolkit decorators would lose the outer guard.
        Under two names, the inner tool would stay callable without the outer guard. The
        same goes for a function that ``@mcp.tool()`` registered, wrapped or not.
        """
        name = _tool_name(func, tool_kwargs)
        plain = [tool.fn for tool in self._tool_manager.list_tools()]
        if (
            hasattr(func, _REGISTERED)
            or self._tool_manager.get_tool(name) is not None
            or any(layer in plain for layer in _layers(func))
        ):
            raise ValueError(
                f"Tool {name!r} is already registered. Stacked toolkit decorators or "
                "a repeated name would silently drop one guard; register each tool once."
            )
        setattr(wrapper, _REGISTERED, True)
        return self.tool(**tool_kwargs)(wrapper)

    def guarded_tool(
        self,
        *,
        scope: str,
        auth: JWTAuth | APIKeyAuth | None = None,
        max_calls: int | None = None,
        window_seconds: int = 60,
        **tool_kwargs: Any,
    ) -> Callable:
        """Decorator that checks identity, then scope, then rate limit, then runs the tool.

        A refusal at any step raises ``Unauthorized``, ``Forbidden`` or ``RateLimited``,
        and the tool body does not run. Every call records one span with the outcome.

        Usage::

            @mcp.guarded_tool(auth=jwt_auth, scope="orders:write", max_calls=10)
            async def refund(order_id: str, token: str = "") -> str:
                ...

        An identity verified by the HTTP transport always wins, and a credential passed
        as an argument is then ignored. ``auth`` checks the ``token`` or ``api_key``
        argument of a call that has no HTTP identity, and its ``check_scope`` decides
        whether that caller has ``scope``. Without ``auth``, such a call is refused. For
        an HTTP identity ``auth`` is not used: the scopes of the verified token decide,
        so put a stricter rule for HTTP callers in the server's token verifier.

        ``max_calls`` is the allowance per caller in ``window_seconds``; None means no
        limit. A call refused for identity or scope does not spend it. The count is kept
        per process unless the server was built with a Redis-backed ``rate_limiter``.
        Signed tokens that name no subject or client share one allowance per issuer.

        A function with ``Resolve(...)`` parameters raises ``ValueError``: the SDK runs
        resolvers before this decorator can check the caller. Load the value in the body.
        """
        if not scope:
            raise ValueError("guarded_tool needs a scope; use traced_tool for an open tool")
        if max_calls is not None and max_calls < 1:
            raise ValueError("max_calls must be at least 1, or None for no limit")
        if window_seconds < 1:
            raise ValueError("window_seconds must be at least 1")

        def decorator(func: Callable) -> Callable:
            tool_name = _tool_name(func, tool_kwargs)
            refuse_resolvers(func)
            signature = inspect.signature(func)
            if auth is not None and not set(_CREDENTIAL_ARGUMENTS) & set(signature.parameters):
                raise ValueError(
                    f"Tool {tool_name!r} needs a token or api_key argument for auth to check"
                )

            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                async with self._telemetry.tool_call(tool_name):
                    caller, result = _Caller.from_http(), None
                    if caller is None:
                        caller, result = await _authenticate_argument(
                            auth, signature.bind_partial(*args, **kwargs).arguments
                        )
                    annotate_call(**{"mcp.subject": _hash_id(caller.id) if caller.id else ""})
                    # auth.check_scope may be overridden, so it decides for its own results.
                    if auth is not None and result is not None:
                        allowed = auth.check_scope(result, scope)
                    else:
                        allowed = scope in caller.scopes
                    if not allowed:
                        _audit(
                            "scope.denied",
                            tool=tool_name,
                            client_id=caller.id or None,
                            required_scope=scope,
                        )
                        raise Forbidden(f"Forbidden: scope {scope} required")
                    if max_calls is not None:
                        await self._spend_call(tool_name, caller, max_calls, window_seconds)
                    return _recorded(await run_tool(func, args, kwargs))

            wrapper.__wrapped__ = func  # type: ignore[attr-defined]
            return self._register_tool(func, wrapper, tool_kwargs)

        return decorator

    def _rate_key(self, kind: str, tool_name: str, caller: str) -> str:
        """Bucket for one caller of one tool on this server.

        ``kind`` says which decorator counts and how far ``caller`` can be trusted. The
        names are encoded, so only ``caller`` can hold ":" or "/", and it comes last:
        whatever text a caller picks, the key stays in its own kind, server and tool.
        """
        return f"{kind}/{quote(self.name, safe='')}:{quote(tool_name, safe='')}:{caller}"

    async def _spend_call(
        self, tool_name: str, caller: _Caller, max_calls: int, window_seconds: int
    ) -> None:
        """Count one call against ``caller``, or raise ``RateLimited``."""
        allowed = await self._rate_limiter.check(
            key=self._rate_key("guarded", tool_name, caller.rate_key),
            max_calls=max_calls,
            window=window_seconds,
        )
        if not allowed:
            _audit(
                "rate_limit.rejected",
                tool=tool_name,
                caller_hash=_hash_id(caller.id),
                max_calls=max_calls,
                window_seconds=window_seconds,
            )
            raise RateLimited(f"Rate limited: retry after {window_seconds}s")

    def traced_tool(self, **tool_kwargs: Any) -> Callable:
        """Decorator that records one span per call, with the hashed HTTP subject.

        No caching or rate limiting. Extra keyword arguments go to ``MCPServer.tool``.
        """

        def decorator(func: Callable) -> Callable:
            tool_name = _tool_name(func, tool_kwargs)

            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                async with self._telemetry.tool_call(tool_name):
                    access = get_request_access_token()
                    if access is not None:
                        annotate_call(
                            **{"mcp.subject": _hash_id(access.subject or access.client_id)}
                        )
                    return _recorded(await run_tool(func, args, kwargs))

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
        The same goes for a result that is not plain JSON, such as a pydantic model, when
        the cache is a ``RedisCache``: a hit could not return what the call returned.

        Usage:
            @mcp.cached_tool(ttl=600)
            async def my_tool(query: str) -> str:
                ...

        Extra keyword arguments (``name``, ``annotations``, ``structured_output``...)
        go to ``MCPServer.tool``.
        """

        def decorator(func: Callable) -> Callable:
            tool_name = _tool_name(func, tool_kwargs)
            warned = False

            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                nonlocal warned
                async with self._telemetry.tool_call(tool_name) as call:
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
                    result = _recorded(await run_tool(func, args, kwargs))
                    # Tools report failures as "Error..." strings. Caching one would
                    # replay a transient failure for the whole TTL after recovery.
                    if cache_key and not _is_error_result(result):
                        if self._cache.replays_exactly(result):
                            await self._cache.set(cache_key, result, ttl=ttl)
                        elif not warned:
                            logger.warning(
                                "cached_tool(%s) ran uncached: a %s result is not plain JSON, "
                                "so this cache cannot return it unchanged",
                                tool_name,
                                type(result).__name__,
                            )
                            warned = True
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
        Local calls fall back to caller_id, client_id or user_id arguments. The two are
        counted apart, and so is each server that shares one ``rate_limiter``.

        Usage:
            @mcp.rate_limited_tool(max_calls=10, window_seconds=60)
            async def my_tool(query: str) -> str:
                ...
        """

        def decorator(func: Callable) -> Callable:
            tool_name = _tool_name(func, tool_kwargs)

            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                async with self._telemetry.tool_call(tool_name):
                    verified = _Caller.from_http()
                    if verified is not None:
                        caller_id: Any = verified.id
                        annotate_call(**{"mcp.subject": _hash_id(verified.id)})
                    else:
                        caller_id = (
                            kwargs.get("caller_id")
                            or kwargs.get("client_id")
                            or kwargs.get("user_id")
                        )
                    if not caller_id:
                        caller_id = "default"
                        logger.warning(
                            "rate_limited_tool(%s): no caller_id/client_id/user_id in kwargs; "
                            "all unidentified callers share a single rate-limit bucket. "
                            "Pass one of those kwargs to get per-caller limiting.",
                            tool_name,
                        )
                    rate_key = self._rate_key("limited/argument", tool_name, str(caller_id))
                    if verified is not None:
                        rate_key = self._rate_key("limited/verified", tool_name, verified.rate_key)
                    allowed = await self._rate_limiter.check(
                        key=rate_key,
                        max_calls=max_calls,
                        window=window_seconds,
                    )
                    if not allowed:
                        _audit(
                            "rate_limit.rejected",
                            tool=tool_name,
                            # caller_id is a tool argument and may be personal data;
                            # a hash prefix still correlates repeat offenders.
                            caller_hash=_hash_id(str(caller_id)),
                            max_calls=max_calls,
                            window_seconds=window_seconds,
                        )
                        raise RateLimited(f"Rate limited: retry after {window_seconds}s")
                    return _recorded(await run_tool(func, args, kwargs))

            wrapper.__wrapped__ = func
            return self._register_tool(func, wrapper, tool_kwargs)

        return decorator

    def auth_tool(
        self, auth: JWTAuth | APIKeyAuth, required_scope: str = "", **tool_kwargs: Any
    ) -> Callable:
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
            tool_name = _tool_name(func, tool_kwargs)
            guarded = requires_scope(auth, required_scope, tool_name=tool_name)(func)

            @functools.wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                async with self._telemetry.tool_call(tool_name):
                    return _recorded(await guarded(*args, **kwargs))

            wrapper.__wrapped__ = func
            return self._register_tool(func, wrapper, tool_kwargs)

        return decorator
