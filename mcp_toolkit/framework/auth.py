"""JWT bearer and API key authentication for MCP tools."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from mcp.server.mcpserver.resolve import find_resolved_parameters

from mcp_toolkit.framework._invoke import run_tool
from mcp_toolkit.framework.errors import Forbidden, Unauthorized
from mcp_toolkit.framework.telemetry import annotate_call

audit_logger = logging.getLogger("mcp_toolkit.auth.audit")
logger = logging.getLogger(__name__)


@dataclass
class AuthResult:
    """Result of an authentication check."""

    authenticated: bool
    client_id: str | None = None
    scopes: list[str] = field(default_factory=list)
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class APIKeyRecord:
    """Stored API key record."""

    key_hash: str
    client_id: str
    scopes: list[str] = field(default_factory=lambda: ["read"])
    rate_limit: int = 100
    is_active: bool = True
    created_at: float = field(default_factory=time.time)


class APIKeyAuth:
    """API key authentication provider.

    Stores hashed API keys in memory. In production, back with a database.
    """

    def __init__(self) -> None:
        self._keys: dict[str, APIKeyRecord] = {}

    @staticmethod
    def hash_key(api_key: str) -> str:
        return hashlib.sha256(api_key.encode()).hexdigest()

    def register_key(
        self,
        api_key: str,
        client_id: str,
        scopes: list[str] | None = None,
        rate_limit: int = 100,
    ) -> APIKeyRecord:
        """Register a new API key.

        ``scopes`` omitted (None) grants ``read``. An empty list grants nothing.
        """
        record = APIKeyRecord(
            key_hash=self.hash_key(api_key),
            client_id=client_id,
            scopes=["read"] if scopes is None else list(scopes),
            rate_limit=rate_limit,
        )
        self._keys[record.key_hash] = record
        return record

    def revoke_key(self, api_key: str) -> bool:
        """Revoke an API key."""
        key_hash = self.hash_key(api_key)
        if key_hash in self._keys:
            self._keys[key_hash].is_active = False
            return True
        return False

    async def authenticate(self, api_key: str) -> AuthResult:
        """Authenticate an API key."""
        if not api_key:
            _audit("api_key.rejected", error="missing_key")
            return AuthResult(authenticated=False, error="Missing API key")
        if not isinstance(api_key, str):
            # Fail closed with an audit line instead of an AttributeError from hash_key.
            _audit("api_key.rejected", error="non_string_key")
            return AuthResult(authenticated=False, error="Invalid API key")

        key_hash = self.hash_key(api_key)
        record = self._keys.get(key_hash)

        if record is None:
            _audit("api_key.rejected", error="invalid_key")
            return AuthResult(authenticated=False, error="Invalid API key")

        if not record.is_active:
            _audit("api_key.rejected", client_id=record.client_id, error="revoked")
            # Same client message as an unknown key; only the audit line says revoked.
            return AuthResult(authenticated=False, error="Invalid API key")

        _audit("api_key.accepted", client_id=record.client_id, scopes=record.scopes)
        return AuthResult(
            authenticated=True,
            client_id=record.client_id,
            scopes=record.scopes,
            metadata={"rate_limit": record.rate_limit},
        )

    def check_scope(self, auth_result: AuthResult, required_scope: str) -> bool:
        """Check if an auth result includes the required scope."""
        return auth_result.authenticated and required_scope in auth_result.scopes


#: RFC 7518 section 3.2: an HS256 key must be at least as long as the 256-bit hash.
MIN_HS256_SECRET_BYTES = 32


def check_hs256_secret(secret: str) -> None:
    """Raise ``ValueError`` when an HS256 shared secret is shorter than 32 bytes.

    Length is counted in UTF-8 bytes, which is what PyJWT feeds to HMAC. The
    message never contains the secret itself.
    """
    length = len(secret.encode("utf-8"))
    if length < MIN_HS256_SECRET_BYTES:
        raise ValueError(
            f"HS256 secret is {length} bytes; use at least {MIN_HS256_SECRET_BYTES} bytes "
            "(for example `python -c 'import secrets; print(secrets.token_hex(32))'`)."
        )


class JWTAuth:
    """JWT bearer validator (HS256 or RS256 via JWKS) with scope checks.

    Supports two modes:

    * **HS256** (``secret=``): symmetric HMAC, suitable for single-tenant setups
      or internal services where both sides share a secret.
    * **RS256 / JWKS** (``jwks_uri=``): fetches the public-key set from a
      JWKS endpoint (Auth0, Okta, Keycloak, custom IdP). Keys are cached and
      rotated automatically via ``PyJWT.PyJWKClient``.

    Args:
        secret:     Shared secret for HS256 mode, at least 32 bytes (``ValueError`` otherwise).
                    Mutually exclusive with jwks_uri.
        jwks_uri:   JWKS URL for RS256 mode (e.g. https://myapp.us.auth0.com/.well-known/jwks.json).
        audience:   Expected ``aud`` claim. Required in JWKS mode unless
                    ``allow_any_audience=True``. HS256 mode without it logs a warning.
        issuer:     Expected ``iss`` claim. Omit to skip issuer verification.
        leeway:     Seconds of clock-skew tolerance for ``exp``/``nbf`` (default: 30).
        algorithms: Allowed algorithms. Defaults to [\"HS256\"] or [\"RS256\"] based on mode.
        allow_any_audience: Opt out of the audience requirement in JWKS mode.

    Every token must carry an ``exp`` claim; tokens without one are rejected.
    """

    def __init__(
        self,
        *,
        secret: str | None = None,
        jwks_uri: str | None = None,
        audience: str | list[str] | None = None,
        issuer: str | None = None,
        leeway: int = 30,
        algorithms: list[str] | None = None,
        allow_any_audience: bool = False,
    ) -> None:
        if not secret and not jwks_uri:
            raise ValueError("JWTAuth requires either 'secret' (HS256) or 'jwks_uri' (RS256).")
        if secret and jwks_uri:
            raise ValueError("Provide either 'secret' or 'jwks_uri', not both.")
        if secret:
            check_hs256_secret(secret)
        if jwks_uri and not audience and not allow_any_audience:
            raise ValueError(
                "JWTAuth in JWKS mode requires 'audience'. Any token the identity "
                "provider signed for another service would otherwise be accepted. "
                "Pass allow_any_audience=True to opt out."
            )
        if secret and not audience:
            logger.warning(
                "JWTAuth(secret=...) has no audience: tokens without an 'aud' claim are "
                "accepted and any token that carries one is refused. Pass audience=... "
                "to accept tokens minted for this server."
            )

        self._secret = secret
        self._jwks_uri = jwks_uri
        self._audience = audience
        self._issuer = issuer
        self._leeway = leeway
        self._algorithms = algorithms or (["HS256"] if secret else ["RS256"])
        self._jwks_client: Any | None = None

        if jwks_uri:
            self._init_jwks_client(jwks_uri)

    def _init_jwks_client(self, jwks_uri: str) -> None:
        try:
            import jwt

            self._jwks_client = jwt.PyJWKClient(jwks_uri, cache_keys=True)
            logger.info("JWTAuth JWKS client initialised: %s", jwks_uri)
        except ImportError:
            raise ImportError(
                "PyJWT[cryptography] is required for JWTAuth. "
                "Install with: pip install 'mcp-server-toolkit[auth]'"
            ) from None

    async def authenticate(self, token: str) -> AuthResult:
        """Validate a JWT bearer token and return an AuthResult."""
        if not token:
            _audit("jwt.rejected", error="missing_token")
            return AuthResult(authenticated=False, error="Missing token")
        if not isinstance(token, str):
            # Fail closed with an audit line instead of an AttributeError from removeprefix.
            _audit("jwt.rejected", error="non_string_token")
            return AuthResult(authenticated=False, error="Malformed token")
        token = token.removeprefix("Bearer ").strip()

        try:
            import jwt as pyjwt

            decode_kwargs: dict[str, Any] = {
                "algorithms": self._algorithms,
                "leeway": self._leeway,
                "options": {"require": ["exp"]},
            }
            if self._audience:
                decode_kwargs["audience"] = self._audience
            if self._issuer:
                decode_kwargs["issuer"] = self._issuer

            if self._jwks_client is not None:
                # RS256: resolve signing key from JWKS (blocks on HTTP in executor)
                signing_key = await asyncio.get_event_loop().run_in_executor(
                    None,
                    self._jwks_client.get_signing_key_from_jwt,
                    token,
                )
                payload = pyjwt.decode(token, signing_key.key, **decode_kwargs)
            else:
                # HS256: symmetric secret (guaranteed non-None by __init__ invariant)
                if self._secret is None:
                    return AuthResult(
                        authenticated=False, error="JWTAuth misconfigured: missing secret"
                    )
                payload = pyjwt.decode(token, self._secret, **decode_kwargs)

        except Exception as exc:
            error_type = type(exc).__name__
            _audit("jwt.rejected", error=error_type)
            return AuthResult(authenticated=False, error=_jwt_error_message(exc))

        # TODO(Cayman): decide whether a signed token with no "sub", "client_id" or "azp"
        # should be refused here. Today it is accepted with client_id=None, while the
        # HTTP gateway verifier (framework/http_auth.py) refuses the same token.
        # Change: after the next line add `if not client_id:` with a "jwt.rejected" audit
        # line and `return AuthResult(authenticated=False, error="Token missing required claim")`.
        # Trial run 2026-11-17: no existing test fails and no corpus case changes; the strict
        # xfail test_token_without_subject_is_refused (tests/test_framework/test_auth_gate_edges.py)
        # starts passing, so its marker comes off.
        # Newly refused: client-credentials tokens from an issuer that sets none of the three.
        client_id = payload.get("sub") or payload.get("client_id") or payload.get("azp")
        scopes = _extract_scopes(payload)

        _audit("jwt.accepted", client_id=client_id, scopes=scopes)
        return AuthResult(
            authenticated=True,
            client_id=client_id,
            scopes=scopes,
            metadata={"payload": payload},
        )

    def check_scope(self, auth_result: AuthResult, required_scope: str) -> bool:
        return auth_result.authenticated and required_scope in auth_result.scopes


def refuse_resolvers(func: Callable) -> None:
    """Raise ``ValueError`` if ``func`` has ``Resolve(...)`` parameters.

    The SDK runs resolvers before it calls the tool function, so before any check that
    wraps the function. A refused call would still run them with the caller's arguments.
    """
    if names := ", ".join(find_resolved_parameters(func)):
        raise ValueError(
            f"Function {func.__name__!r} cannot have Resolve(...) parameters ({names}): they are "
            "filled before the caller is checked. Load the value in the tool body instead."
        )


def requires_scope(
    auth: APIKeyAuth | JWTAuth, scope: str, *, tool_name: str | None = None
) -> Callable:
    """Decorator that enforces authentication and scope on an MCP tool.

    The wrapped tool must accept a ``token`` kwarg (for JWT) or ``api_key``
    kwarg (for API keys). The decorator validates the credential and raises
    :class:`~mcp_toolkit.framework.errors.Unauthorized` or
    :class:`~mcp_toolkit.framework.errors.Forbidden` when authentication or the
    scope check fails, so MCP clients see ``isError`` and the tool body never runs.
    A function with ``Resolve(...)`` parameters raises ``ValueError``, because the SDK
    would run its resolvers before these checks.

    Audit lines name the function. If the tool is registered under another name, pass
    that as ``tool_name``; ``auth_tool`` does so itself.

    Usage::

        @mcp.tool()
        @requires_scope(jwt_auth, "db:read")
        async def query_database(sql: str, token: str = "") -> str:
            ...
    """

    def decorator(func: Callable) -> Callable:
        refuse_resolvers(func)

        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            credential = (
                kwargs.get("token") or kwargs.get("api_key") or kwargs.get("authorization") or ""
            )
            result = await auth.authenticate(credential)
            annotate_call(**{"mcp.subject": _subject(result)})
            if not result.authenticated:
                raise Unauthorized(f"Unauthorized: {_refusal_reason(result.error)}")
            if scope and not auth.check_scope(result, scope):
                _audit(
                    "scope.denied",
                    tool=tool_name or func.__name__,
                    client_id=result.client_id,
                    required_scope=scope,
                )
                raise Forbidden(f"Forbidden: scope {scope} required")
            return await run_tool(func, args, kwargs)

        return wrapper

    return decorator


class OAuthAuth:
    """HMAC-based token store for **testing only**.

    .. deprecated::
        ``OAuthAuth`` is a test stub: it stores tokens in a plain dict and uses
        HMAC hex as a token format, not real JWTs. Use :class:`JWTAuth` for
        production deployments.
    """

    def __init__(self, secret: str = "", issuer: str = "") -> None:
        self._secret = secret
        self._issuer = issuer
        self._tokens: dict[str, dict[str, Any]] = {}

    def issue_token(
        self,
        client_id: str,
        scopes: list[str] | None = None,
        expires_in: int = 3600,
    ) -> str:
        """Issue a test token. Production should use a real authorization server."""
        payload = {
            "client_id": client_id,
            "scopes": ["read"] if scopes is None else list(scopes),
            "exp": time.time() + expires_in,
            "iss": self._issuer,
        }
        token = hmac.new(
            self._secret.encode(),
            f"{client_id}:{payload['exp']}".encode(),
            hashlib.sha256,
        ).hexdigest()
        self._tokens[token] = payload
        return token

    async def authenticate(self, token: str) -> AuthResult:
        """Validate a test token."""
        if not token:
            return AuthResult(authenticated=False, error="Missing token")

        payload = self._tokens.get(token)
        if payload is None:
            return AuthResult(authenticated=False, error="Invalid token")

        if time.time() > payload.get("exp", 0):
            return AuthResult(authenticated=False, error="Token expired")

        return AuthResult(
            authenticated=True,
            client_id=payload["client_id"],
            scopes=payload.get("scopes", []),
        )

    def check_scope(self, auth_result: AuthResult, required_scope: str) -> bool:
        return auth_result.authenticated and required_scope in auth_result.scopes


# ── helpers ──────────────────────────────────────────────────────────────────


def _extract_scopes(payload: dict[str, Any]) -> list[str]:
    """Extract scopes from a JWT payload, handling common claim variants.

    The first claim present (not None) among ``scope``, ``scp`` and ``permissions`` wins,
    so an explicitly empty ``scope`` grants nothing rather than falling through to the
    others. A string claim is split on U+0020 only, as RFC 6749 section 3.3 defines, so
    a tab, newline or no-break space stays inside one scope token.
    """
    raw = next(
        (payload[k] for k in ("scope", "scp", "permissions") if payload.get(k) is not None),
        None,
    )
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        return [s for s in raw.split(" ") if s]
    return []


def _hash_id(value: str) -> str:
    """Pseudonymous id for telemetry and audit fields: a sha256 hex prefix."""
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _subject(result: AuthResult) -> str:
    """Span subject: a hash of the verified ``sub`` claim, or "" when the token failed.

    Spans are usually exported off the host, and ``sub`` is often an email address.
    """
    if not result.authenticated:
        return ""
    payload = result.metadata.get("payload")
    if isinstance(payload, dict) and payload.get("sub") is not None:
        return _hash_id(str(payload["sub"]))
    return _hash_id(result.client_id) if result.client_id else ""


def _refusal_reason(error: str | None) -> str:
    return (error or "authentication failed").lower()


def _jwt_error_message(exc: Exception) -> str:
    """Map PyJWT exceptions to user-facing error strings."""
    name = type(exc).__name__
    if "Expired" in name:
        return "Token expired"
    if "InvalidSignature" in name:
        return "Invalid token signature"
    if "InvalidAudience" in name:
        return "Invalid token audience"
    if "InvalidIssuer" in name:
        return "Invalid token issuer"
    if "MissingRequiredClaim" in name:
        return "Token missing required claim"
    if "InvalidAlgorithm" in name:
        return "Token algorithm not allowed"
    if "InvalidSubject" in name:
        return "Invalid token subject"
    if "ImmatureSignature" in name:
        return "Token not yet valid"
    if "DecodeError" in name or "InvalidToken" in name:
        return "Malformed token"
    return "Token validation failed"


def _audit(event: str, **fields: Any) -> None:
    """Emit a structured audit log entry with pseudonymous client identity."""
    if "client_id" in fields:
        client_id = fields.pop("client_id")
        fields["client_hash"] = _hash_id(str(client_id)) if client_id is not None else ""
    audit_logger.info(json.dumps({"event": event, "ts": time.time(), **fields}))
