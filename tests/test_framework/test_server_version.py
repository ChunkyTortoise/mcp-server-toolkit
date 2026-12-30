"""Every server this package ships tells clients its version (serverInfo in the MCP spec)."""

from __future__ import annotations

import importlib

import pytest

from mcp_toolkit import __version__


def _database_query():
    from mcp_toolkit.servers.database_query.server import DatabaseServerSettings, create_server

    return create_server(DatabaseServerSettings(), None)


def _gateway():
    from mcp_toolkit.gateway.app import create_server

    return create_server(secret="test-only-secret-of-at-least-32-bytes")


def _module(name: str):
    return lambda: importlib.import_module(f"mcp_toolkit.servers.{name}.server").mcp


SERVERS = {
    "analytics": _module("analytics"),
    "file_processing": _module("file_processing"),
    "multi_llm": _module("multi_llm"),
    "web_scraping": _module("web_scraping"),
    "database_query": _database_query,
    "gateway": _gateway,
}


@pytest.mark.parametrize("name", SERVERS)
def test_shipped_server_reports_the_package_version(name: str) -> None:
    assert SERVERS[name]().version == __version__
