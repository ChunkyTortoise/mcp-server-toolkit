"""Refusal errors raised by the toolkit guards.

Each subclasses the SDK's ``ToolError``, so MCPServer reports it to the client as
a tool result with ``isError`` true instead of a successful result whose text
happens to start with "Error". Messages are short and colon separated, and they
never echo the caller's scopes, token, arguments or raw exception text.
"""

from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError


def missing_extra(package: str, extra: str) -> str:
    """How to install ``package``, which only the optional ``extra`` brings in.

    It names a checkout and not PyPI, because the release on PyPI is an old preview.
    Change this one line when a current release is published (docs/RELEASING.md).
    """
    return (
        f"{package} is not installed. From a checkout of this repository, run: "
        f"uv sync --frozen, or: pip install -e '.[{extra}]'"
    )


class Unauthorized(ToolError):
    """The credential is missing, malformed, expired or otherwise invalid."""


class Forbidden(ToolError):
    """The credential is valid but lacks the scope the tool requires."""


class RateLimited(ToolError):
    """The caller exceeded the tool's rate limit."""
