"""Unit tests for A2AAdapter: agent card, task handling, streaming, webhooks."""

from __future__ import annotations

import json
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from mcp.types import (
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    InputRequiredResult,
    TextContent,
    TextResourceContents,
)

from mcp_toolkit import EnhancedMCP
from mcp_toolkit.framework.a2a_adapter import (
    A2AAdapter,
    A2AAgentCard,
    A2ATaskStatus,
)


@pytest.fixture
def server():
    mcp = EnhancedMCP("test-server")

    @mcp.tool()
    async def query_db(sql: str = "") -> str:
        """Query the database"""
        return f"Rows for: {sql}"

    @mcp.tool()
    async def send_email() -> str:
        """Send an email"""
        return "Sent"

    return mcp


@pytest.fixture
def adapter(server):
    return A2AAdapter(server, base_url="https://test.example.com", description="Test server")


@pytest.fixture
def raising_adapter():
    server = MagicMock()
    server.name = "raising-server"
    server.call_tool = AsyncMock(side_effect=RuntimeError("Connection failed"))
    return A2AAdapter(server)


IMAGE = ImageContent(type="image", data="aGk=", mime_type="image/png")


def _text(text: str) -> TextContent:
    return TextContent(type="text", text=text)


@pytest.fixture
def shapes_adapter():
    """One tool for each kind of result ``call_tool`` can return."""
    mcp = EnhancedMCP("shapes-server")

    @mcp.tool()
    async def order() -> dict[str, int]:
        return {"id": 42}

    @mcp.tool()
    async def names() -> list[str]:
        return ["ada", "grace"]

    @mcp.tool()
    async def text_around_image() -> list:
        return [_text("before"), IMAGE, _text("after")]

    @mcp.tool()
    async def image_only() -> ImageContent:
        return IMAGE

    @mcp.tool()
    async def empty_list() -> list[str]:
        return []

    @mcp.tool()
    async def nothing() -> None:
        return None

    @mcp.tool()
    async def embedded_text() -> EmbeddedResource:
        contents = TextResourceContents(uri="file:///note.txt", text="from a file")
        return EmbeddedResource(type="resource", resource=contents)

    @mcp.tool()
    async def structured_only() -> CallToolResult:
        return CallToolResult(content=[], structured_content={"city": "Zürich"})

    @mcp.tool()
    async def refused_with_structured_only() -> CallToolResult:
        return CallToolResult(content=[], structured_content={"code": "E42"}, is_error=True)

    @mcp.tool()
    async def refused() -> CallToolResult:
        return CallToolResult(content=[_text("no such order"), _text("try 42")], is_error=True)

    @mcp.tool()
    async def refused_without_text() -> CallToolResult:
        return CallToolResult(content=[IMAGE], is_error=True)

    @mcp.tool()
    async def needs_input() -> InputRequiredResult:
        return InputRequiredResult(request_state="step-1")

    return A2AAdapter(mcp)


async def _final_events(adapter: A2AAdapter, tool: str) -> list[tuple]:
    """State, message and result of one tool, through handle_task and through stream_task."""
    handled = (await adapter.handle_task("t-handle", tool, {})).to_dict()
    chunks = [chunk async for chunk in adapter.stream_task("t-stream", tool, {})]
    streamed = json.loads(chunks[-2][len("data:"):])
    return [
        (
            event["status"]["state"],
            event["status"].get("message", {}).get("parts", [{}])[0].get("text", ""),
            event.get("result"),
        )
        for event in (handled, streamed)
    ]


class TestA2AAgentCard:
    def test_to_dict(self):
        card = A2AAgentCard(
            name="test",
            description="A test agent",
            url="https://test.com",
            skills=[{"id": "skill1", "name": "Skill 1"}],
        )
        d = card.to_dict()
        assert d["name"] == "test"
        assert d["capabilities"]["streaming"] is True
        assert len(d["skills"]) == 1

    def test_to_json(self):
        card = A2AAgentCard(name="test", description="A test", url="https://test.com")
        json_str = card.to_json()
        assert '"name": "test"' in json_str

    def test_default_authentication(self):
        card = A2AAgentCard(name="t", description="d", url="u")
        assert card.authentication["schemes"] == ["bearer"]

    def test_push_notifications_false_by_default(self):
        card = A2AAgentCard(name="t", description="d", url="u")
        assert card.to_dict()["capabilities"]["pushNotifications"] is False

    def test_push_notifications_true_when_supports_push(self):
        card = A2AAgentCard(name="t", description="d", url="u", supports_push=True)
        assert card.to_dict()["capabilities"]["pushNotifications"] is True


class TestA2ATaskStatus:
    def test_to_dict_basic(self):
        status = A2ATaskStatus(task_id="t1", status="completed", message="Done")
        d = status.to_dict()
        assert d["id"] == "t1"
        assert d["status"]["state"] == "completed"
        assert d["status"]["message"]["parts"][0]["text"] == "Done"

    def test_to_dict_without_message(self):
        status = A2ATaskStatus(task_id="t1", status="working")
        d = status.to_dict()
        assert "message" not in d["status"]

    def test_to_dict_with_result(self):
        status = A2ATaskStatus(task_id="t1", status="completed", result={"output": "data"})
        d = status.to_dict()
        assert d["result"]["output"] == "data"

    def test_to_sse_format(self):
        status = A2ATaskStatus(task_id="t1", status="working")
        sse = status.to_sse()
        assert sse.startswith("data: ")
        assert sse.endswith("\n\n")
        payload = json.loads(sse[len("data: "):])
        assert payload["status"]["state"] == "working"

    def test_timestamp_present(self):
        status = A2ATaskStatus(task_id="t1", status="submitted")
        d = status.to_dict()
        assert "timestamp" in d["status"]
        assert isinstance(d["status"]["timestamp"], float)


class TestA2AAdapter:
    @pytest.mark.asyncio
    async def test_build_agent_card(self, adapter):
        card = await adapter.build_agent_card()
        assert card.name == "test-server"
        assert len(card.skills) == 2
        assert [skill["id"] for skill in card.skills] == ["query_db", "send_email"]

    @pytest.mark.asyncio
    async def test_get_agent_card_dict(self, adapter):
        d = await adapter.get_agent_card()
        assert d["name"] == "test-server"
        assert "capabilities" in d

    @pytest.mark.asyncio
    async def test_handle_task_success(self, adapter, shapes_adapter):
        status = await adapter.handle_task("task-1", "query_db", {"sql": "SELECT 1"})
        assert status.status == "completed"
        assert status.task_id == "task-1"
        assert status.message == "Rows for: SELECT 1"
        assert status.result == {"output": "Rows for: SELECT 1"}

        # SDK versions differ in JSON spacing and in the text for an empty list ("" or "[]").
        for state, text, result in await _final_events(shapes_adapter, "order"):
            assert (state, json.loads(text), result) == ("completed", {"id": 42}, {"output": text})
        for state, text, result in await _final_events(shapes_adapter, "empty_list"):
            assert (state, text in ("", "[]"), result) == ("completed", True, {"output": text})

        expected = {
            "names": "ada\ngrace",
            "text_around_image": "before\nafter",
            "image_only": "",
            "nothing": "",
            "embedded_text": "from a file",
            "structured_only": '{"city": "Zürich"}',
        }
        actual = {tool: await _final_events(shapes_adapter, tool) for tool in expected}
        assert actual == {
            tool: [("completed", text, {"output": text})] * 2 for tool, text in expected.items()
        }

    @pytest.mark.asyncio
    async def test_handle_task_failure(self, raising_adapter, shapes_adapter):
        status = await raising_adapter.handle_task("task-2", "bad_tool", {})
        assert status.status == "failed"
        assert "Connection failed" in status.message

        expected = {
            "refused": "no such order\ntry 42",
            "refused_with_structured_only": '{"code": "E42"}',
            "refused_without_text": "Tool refused_without_text failed without an error message",
            "needs_input": "Tool needs_input asked for more input, which this adapter cannot relay",
        }
        actual = {tool: await _final_events(shapes_adapter, tool) for tool in expected}
        assert actual == {tool: [("failed", text, None)] * 2 for tool, text in expected.items()}

    def test_get_task_status(self, adapter):
        assert adapter.get_task_status("nonexistent") is None

    @pytest.mark.asyncio
    async def test_get_task_status_after_handle(self, adapter):
        await adapter.handle_task("task-1", "query_db", {})
        status = adapter.get_task_status("task-1")
        assert status is not None
        assert status.status == "completed"

    def test_list_tasks_empty(self, adapter):
        assert adapter.list_tasks() == []

    @pytest.mark.asyncio
    async def test_list_tasks_after_handling(self, adapter):
        await adapter.handle_task("t1", "query_db", {})
        await adapter.handle_task("t2", "send_email", {})
        tasks = adapter.list_tasks()
        assert len(tasks) == 2

    @pytest.mark.asyncio
    async def test_agent_card_push_false_without_webhook(self, adapter):
        card = await adapter.get_agent_card()
        assert card["capabilities"]["pushNotifications"] is False

    @pytest.mark.asyncio
    async def test_agent_card_push_true_with_webhook_endpoint(self, adapter):
        card = await adapter.get_agent_card(webhook_endpoint="https://cb.example.com/hook")
        assert card["capabilities"]["pushNotifications"] is True


class TestA2AAdapterStreaming:
    @pytest.fixture
    def adapter(self):
        mcp = EnhancedMCP("stream-server")

        @mcp.tool()
        async def echo(message: str = "") -> str:
            return f"Echo: {message}"

        return A2AAdapter(mcp, base_url="https://stream.example.com")

    @pytest.mark.asyncio
    async def test_stream_task_yields_submitted_working_completed(self, adapter):
        events = []
        async for chunk in adapter.stream_task("t1", "echo", {"message": "hi"}):
            events.append(chunk)

        states = []
        for chunk in events:
            if chunk.startswith("data:") and "[DONE]" not in chunk:
                payload = json.loads(chunk[len("data:"):])
                states.append(payload["status"]["state"])

        assert states == ["submitted", "working", "completed"]
        assert payload["status"]["message"]["parts"] == [{"text": "Echo: hi"}]
        assert payload["result"] == {"output": "Echo: hi"}

    @pytest.mark.asyncio
    async def test_stream_task_ends_with_done(self, adapter):
        events = []
        async for chunk in adapter.stream_task("t1", "echo", {"message": "hi"}):
            events.append(chunk)
        assert events[-1] == "data: [DONE]\n\n"

    @pytest.mark.asyncio
    async def test_stream_task_failed_on_exception(self, raising_adapter):
        events = []
        async for chunk in raising_adapter.stream_task("t1", "echo", {}):
            events.append(chunk)

        states = [
            json.loads(c[len("data:"):])["status"]["state"]
            for c in events
            if c.startswith("data:") and "[DONE]" not in c
        ]
        assert states[-1] == "failed"

    @pytest.mark.asyncio
    async def test_stream_task_records_in_tasks_dict(self, adapter):
        async for _ in adapter.stream_task("t-stream", "echo", {}):
            pass
        final = adapter.get_task_status("t-stream")
        assert final is not None
        assert final.status == "completed"


def _stub_public_dns(monkeypatch) -> None:
    """Resolve every name to one global address. No network."""

    def fake(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)


class TestA2AAdapterWebhook:
    @pytest.fixture
    def adapter(self):
        mcp = EnhancedMCP("webhook-server")

        @mcp.tool()
        async def tool() -> str:
            return "ok"

        return A2AAdapter(mcp)

    @pytest.mark.asyncio
    async def test_webhook_posted_on_each_state(self, adapter, monkeypatch):
        _stub_public_dns(monkeypatch)
        posted = []

        async def fake_post(url, *, json, headers, **kwargs):
            posted.append(json["status"]["state"])
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            return resp

        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=fake_post)

        with patch("httpx.AsyncClient", return_value=mock_client):
            await adapter.handle_task("t1", "tool", {}, webhook_url="https://cb.example.com/hook")

        assert "submitted" in posted
        assert "working" in posted
        assert "completed" in posted

    @pytest.mark.asyncio
    async def test_webhook_failure_does_not_raise(self, adapter, monkeypatch):
        _stub_public_dns(monkeypatch)
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=Exception("network error"))

        with patch("httpx.AsyncClient", return_value=mock_client):
            status = await adapter.handle_task("t1", "tool", {}, webhook_url="https://cb.example.com")
        assert status.status == "completed"

    @pytest.mark.asyncio
    async def test_no_webhook_skips_notify(self, adapter):
        with patch("httpx.AsyncClient") as mock_cls:
            await adapter.handle_task("t1", "tool", {})
        mock_cls.assert_not_called()

    async def _rejected_webhook_issues_no_request(self, adapter, webhook_url: str):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200)

        transport = httpx.MockTransport(handler)
        real = httpx.AsyncClient

        def factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real(*args, **kwargs)

        with patch("httpx.AsyncClient", side_effect=factory):
            status = await adapter.handle_task("t-meta", "tool", {}, webhook_url=webhook_url)
        assert status.status == "completed"
        assert seen == []

    @pytest.mark.asyncio
    async def test_refused_webhook_does_not_log_url_credentials(self, adapter, caplog):
        import logging

        url = "http://user:sentinel-hook-password@169.254.169.254/hook?key=sentinel-hook-key"
        with caplog.at_level(logging.WARNING):
            await self._rejected_webhook_issues_no_request(adapter, url)
        assert "A2A" in caplog.text
        assert "sentinel-hook-password" not in caplog.text
        assert "sentinel-hook-key" not in caplog.text
        assert url not in caplog.text

    @pytest.mark.asyncio
    async def test_metadata_webhook_issues_no_request(self, adapter):
        await self._rejected_webhook_issues_no_request(adapter, "http://169.254.169.254/")

    @pytest.mark.asyncio
    async def test_ipv6_loopback_webhook_issues_no_request(self, adapter):
        await self._rejected_webhook_issues_no_request(adapter, "http://[::1]/")

    @pytest.mark.asyncio
    async def test_ipv4_mapped_cgnat_webhook_issues_no_request(self, adapter):
        await self._rejected_webhook_issues_no_request(adapter, "http://[::ffff:100.64.0.1]/")

    @pytest.mark.asyncio
    async def test_public_webhook_is_posted(self, adapter, monkeypatch):
        _stub_public_dns(monkeypatch)
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200)

        transport = httpx.MockTransport(handler)
        real = httpx.AsyncClient

        def factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real(*args, **kwargs)

        with patch("httpx.AsyncClient", side_effect=factory):
            status = await adapter.handle_task(
                "t-ok", "tool", {}, webhook_url="https://cb.example/hook"
            )
        assert status.status == "completed"
        assert [request.url.host for request in seen] == ["cb.example"] * 3
        assert all(request.method == "POST" for request in seen)
