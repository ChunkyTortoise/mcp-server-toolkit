"""Experimental A2A (Agent-to-Agent) adapter for MCP servers.

It maps an MCP server's tools to an A2A agent card and tasks, in process. It registers
no HTTP routes and has not been tested against an independent A2A client (ADR-0007).

MCP servers work without it.

Streaming: yields Server-Sent Events (SSE) via `stream_task()`.
Push notifications: POSTs status updates to a webhook URL after each state change.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import (
    CallToolResult,
    EmbeddedResource,
    InputRequiredResult,
    TextContent,
    TextResourceContents,
)

from mcp_toolkit.framework.net_safety import validate_global_url

if TYPE_CHECKING:
    from mcp_toolkit.framework.base_server import EnhancedMCP

logger = logging.getLogger(__name__)


@dataclass
class A2AAgentCard:
    """Agent card descriptor per A2A spec (/.well-known/agent.json)."""

    name: str
    description: str
    url: str
    version: str = "1.0.0"
    capabilities: list[str] = field(default_factory=list)
    skills: list[dict[str, Any]] = field(default_factory=list)
    authentication: dict[str, Any] = field(default_factory=lambda: {"schemes": ["bearer"]})
    supports_push: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "url": self.url,
            "version": self.version,
            "capabilities": {
                "streaming": True,
                "pushNotifications": self.supports_push,
                "stateTransitionHistory": True,
            },
            "skills": self.skills,
            "authentication": self.authentication,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


@dataclass
class A2ATaskStatus:
    """Status of an A2A task."""

    task_id: str
    status: str  # "submitted", "working", "completed", "failed", "canceled"
    message: str = ""
    result: dict[str, Any] | None = None
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.task_id,
            "status": {"state": self.status, "timestamp": self.timestamp},
        }
        if self.message:
            d["status"]["message"] = {"role": "agent", "parts": [{"text": self.message}]}
        if self.result:
            d["result"] = self.result
        return d

    def to_sse(self) -> str:
        """Format as a Server-Sent Event string."""
        return f"data: {json.dumps(self.to_dict())}\n\n"


def _result_text(result: CallToolResult) -> str:
    """Text blocks and embedded text files joined by newlines, else structured content as JSON."""
    texts = []
    for block in result.content:
        if isinstance(block, TextContent):
            texts.append(block.text)
        elif isinstance(block, EmbeddedResource) and isinstance(
            block.resource, TextResourceContents
        ):
            texts.append(block.resource.text)
    # The SDK wraps a returned None or empty list like this; neither holds anything to pass on.
    wrapped_empty = result.structured_content in ({"result": None}, {"result": []})
    if not texts and result.structured_content and not wrapped_empty:
        return json.dumps(result.structured_content, ensure_ascii=False)
    return "\n".join(texts)


class A2AAdapter:
    """Wraps an EnhancedMCP server to expose A2A-compatible endpoints.

    Supports:
    - SSE streaming via ``stream_task()``
    - Push notifications via webhook URL (requires httpx)
    - Agent card derived from live MCP tool schemas

    Usage:
        from mcp_toolkit import EnhancedMCP
        from mcp_toolkit.framework.a2a_adapter import A2AAdapter

        mcp = EnhancedMCP("my-server")
        adapter = A2AAdapter(mcp, base_url="https://my-server.example.com")

        # Get agent card for /.well-known/agent.json
        card = await adapter.get_agent_card()

        # Stream task updates as SSE
        async for sse_chunk in adapter.stream_task("task-123", "my_tool", {"arg": "val"}):
            print(sse_chunk, end="")

        # Execute without streaming (returns final status)
        result = await adapter.handle_task("task-123", "my_tool", {"arg": "val"},
                                           webhook_url="https://caller.example.com/webhook")
    """

    def __init__(
        self,
        mcp_server: EnhancedMCP,
        base_url: str = "",
        description: str = "",
    ) -> None:
        self._server = mcp_server
        self._base_url = base_url or f"https://{mcp_server.name}.example.com"
        self._description = description or f"MCP server: {mcp_server.name}"
        self._tasks: dict[str, A2ATaskStatus] = {}

    async def build_agent_card(self, webhook_endpoint: str = "") -> A2AAgentCard:
        """Build A2A agent card from MCP server tool metadata."""
        tools = await self._server.list_tools()
        skills = [
            {
                "id": tool.name,
                "name": tool.name,
                "description": tool.description or "",
                "inputModes": ["text"],
                "outputModes": ["text"],
            }
            for tool in tools
        ]
        return A2AAgentCard(
            name=self._server.name,
            description=self._description,
            url=self._base_url,
            skills=skills,
            supports_push=bool(webhook_endpoint),
        )

    async def get_agent_card(self, webhook_endpoint: str = "") -> dict[str, Any]:
        """Return the /.well-known/agent.json response."""
        card = await self.build_agent_card(webhook_endpoint=webhook_endpoint)
        return card.to_dict()

    async def stream_task(
        self,
        task_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> AsyncIterator[str]:
        """Execute an A2A task and yield SSE events for each state transition.

        Yields ``data: {...}\\n\\n`` strings suitable for an HTTP SSE response.
        State sequence: submitted → working → completed | failed
        """
        async for status in self._run_task(task_id, tool_name, arguments):
            yield status.to_sse()
            if status.status == "working":
                # Yield control so consumers receive the "working" event before the tool runs.
                await asyncio.sleep(0)
        yield "data: [DONE]\n\n"

    async def handle_task(
        self,
        task_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        webhook_url: str = "",
    ) -> A2ATaskStatus:
        """Handle an A2A task by routing to the appropriate MCP tool.

        If ``webhook_url`` is provided, POSTs each status update to it.
        Returns the final ``A2ATaskStatus``.
        """
        status = None
        async for status in self._run_task(task_id, tool_name, arguments):
            await self._notify(status, webhook_url)
        assert status is not None
        return status

    def get_task_status(self, task_id: str) -> A2ATaskStatus | None:
        """Get the status of a previously submitted task."""
        return self._tasks.get(task_id)

    def list_tasks(self) -> list[A2ATaskStatus]:
        """List all tracked tasks."""
        return list(self._tasks.values())

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _run_task(
        self, task_id: str, tool_name: str, arguments: dict[str, Any]
    ) -> AsyncIterator[A2ATaskStatus]:
        """Run the tool, and record and yield each state of the task."""
        submitted = A2ATaskStatus(task_id=task_id, status="submitted")
        self._tasks[task_id] = submitted
        yield submitted

        working = A2ATaskStatus(task_id=task_id, status="working", message="Executing tool…")
        self._tasks[task_id] = working
        yield working

        try:
            result_text = await self._invoke_tool(tool_name, arguments)
            final = A2ATaskStatus(
                task_id=task_id,
                status="completed",
                message=result_text,
                result={"output": result_text},
            )
        except Exception as exc:
            logger.exception("A2A task %s failed: %s", task_id, exc)
            final = A2ATaskStatus(task_id=task_id, status="failed", message=str(exc))

        self._tasks[task_id] = final
        yield final

    async def _invoke_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        """Call the MCP tool and return its result as text.

        Images, audio and links are left out, so a tool that returns only an image gives "".
        Raises ``ToolError`` when the tool reports an error or asks for more input.
        """
        result = await self._server.call_tool(tool_name, arguments)
        if isinstance(result, InputRequiredResult):
            raise ToolError(
                f"Tool {tool_name} asked for more input, which this adapter cannot relay"
            )
        text = _result_text(result)
        if result.is_error:
            raise ToolError(text or f"Tool {tool_name} failed without an error message")
        return text

    async def _notify(self, status: A2ATaskStatus, webhook_url: str) -> None:
        """POST status update to webhook_url if provided. Fire-and-forget on error."""
        if not webhook_url:
            return
        try:
            await asyncio.to_thread(validate_global_url, webhook_url)
        except ValueError:
            logger.warning("A2A webhook URL refused by address policy")
            return
        try:
            import httpx

            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    webhook_url,
                    json=status.to_dict(),
                    headers={"Content-Type": "application/json"},
                    follow_redirects=False,
                )
                resp.raise_for_status()
        except Exception as exc:
            logger.warning("A2A push notification failed: %s", type(exc).__name__)
