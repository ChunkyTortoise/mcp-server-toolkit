"""The server that ``scripts/conformance.py`` points the official MCP conformance suite at.

It answers one question: do this library's decorators and bearer checks change what the SDK
sends on the wire? Every tool goes through ``guarded_tool`` or ``traced_tool`` and every request
through ``JWTTokenVerifier``. The suite cannot send a token, so a small ASGI layer adds one to
requests that have none. That layer is only in this file.

The suite's scenarios for resources, prompts, sampling and elicitation test the SDK, not this
library. They are not implemented here and the script does not run them.
"""

from __future__ import annotations

import asyncio
import secrets
import sys
import time
from typing import Any

import jwt
import uvicorn
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import (
    AudioContent,
    EmbeddedResource,
    ImageContent,
    TextContent,
    TextResourceContents,
)
from pydantic import AnyHttpUrl

from mcp_toolkit import __version__
from mcp_toolkit.framework.base_server import EnhancedMCP
from mcp_toolkit.framework.http_auth import JWTTokenVerifier, resolve_http_server_settings
from mcp_toolkit.gateway.app import http_options
from mcp_toolkit.gateway.sdk_bridge import AuthSettings

PORT = 8131
SCOPE = "conformance"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
WAV = "UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQAAAAA="


def build(secret: str) -> tuple[EnhancedMCP, Any]:
    settings = resolve_http_server_settings(host="127.0.0.1", port=PORT)
    server = EnhancedMCP(
        "conformance",
        version=__version__,
        token_verifier=JWTTokenVerifier(
            secret=secret, audience=settings.resource_url, issuer=settings.issuer
        ),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(settings.issuer),
            resource_server_url=AnyHttpUrl(settings.resource_url),
            required_scopes=[SCOPE],
            validate_token_resource=True,
        ),
    )

    def resource(uri: str, mime_type: str, text: str) -> EmbeddedResource:
        contents = TextResourceContents(uri=uri, mime_type=mime_type, text=text)
        return EmbeddedResource(type="resource", resource=contents)

    @server.guarded_tool(scope=SCOPE, max_calls=1000)
    async def test_simple_text() -> str:
        """Return one text block."""
        return "This is a simple text response for testing."

    @server.guarded_tool(scope=SCOPE, max_calls=1000)
    async def test_error_handling() -> str:
        """Always fail."""
        raise ToolError("This tool intentionally returns an error for testing")

    @server.guarded_tool(scope=SCOPE, max_calls=1000)
    async def test_image_content() -> ImageContent:
        """Return one image."""
        return ImageContent(type="image", data=PNG, mime_type="image/png")

    @server.traced_tool()
    async def test_audio_content() -> AudioContent:
        """Return one sound."""
        return AudioContent(type="audio", data=WAV, mime_type="audio/wav")

    @server.traced_tool()
    async def test_embedded_resource() -> EmbeddedResource:
        """Return one embedded resource."""
        text = "This is an embedded resource content."
        return resource("test://embedded-resource", "text/plain", text)

    @server.guarded_tool(scope=SCOPE, max_calls=1000)
    async def test_multiple_content_types() -> list[TextContent | ImageContent | EmbeddedResource]:
        """Return text, an image and a resource."""
        return [
            TextContent(type="text", text="Multiple content types test:"),
            ImageContent(type="image", data=PNG, mime_type="image/png"),
            resource("test://mixed-content-resource", "application/json", '{"test":"data"}'),
        ]

    @server.guarded_tool(scope=SCOPE, max_calls=1000)
    async def test_tool_with_progress(ctx: Context) -> str:
        """Report progress three times."""
        for done in (0, 50, 100):
            await ctx.report_progress(done, 100)
            await asyncio.sleep(0.05)
        return "done"

    return server, settings


def with_token(app: Any, secret: str, settings: Any) -> Any:
    """Add a bearer to HTTP requests that carry none, because the suite cannot send one."""

    async def wrapped(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and not any(k == b"authorization" for k, _ in scope["headers"]):
            claims = {"sub": "suite", "scope": SCOPE, "exp": int(time.time()) + 60}
            claims |= {"aud": settings.resource_url, "iss": settings.issuer}
            bearer = jwt.encode(claims, secret, algorithm="HS256")
            header = (b"authorization", f"Bearer {bearer}".encode())
            scope = {**scope, "headers": [*scope["headers"], header]}
        await app(scope, receive, send)

    return wrapped


def main() -> None:
    secret = secrets.token_hex(32)
    server, settings = build(secret)
    # The database server over HTTP and the gateway send one JSON reply per call. Progress messages need a stream.
    options = {**http_options(settings), "json_response": "--json" in sys.argv}
    app = server.streamable_http_app(**options)
    uvicorn.run(with_token(app, secret, settings), host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
