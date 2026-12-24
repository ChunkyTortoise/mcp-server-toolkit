"""Servers that default to a mock client fail closed at the console script."""

from __future__ import annotations

import importlib

import pytest

from examples.servers.demo_mode import (
    DEMO_ENV,
    demo_enabled,
    require_real_client_or_demo,
)

SERVERS = [
    ("examples.servers.email.server", "examples.servers.email.server"),
    ("examples.servers.calendar.server", "examples.servers.calendar.server"),
    ("examples.servers.crm_ghl.server", "examples.servers.crm_ghl.server"),
    ("examples.servers.gemini_embedding.server", "examples.servers.gemini_embedding.server"),
]


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_demo_flag_accepts_truthy_values(value):
    assert demo_enabled({DEMO_ENV: value}) is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "demo"])
def test_demo_flag_rejects_everything_else(value):
    assert demo_enabled({DEMO_ENV: value}) is False
    assert demo_enabled({}) is False


def test_a_real_client_never_needs_the_flag():
    require_real_client_or_demo("s", using_mock=False, how_to_configure="x", env={})


def test_mock_without_flag_exits_with_instructions():
    with pytest.raises(SystemExit) as excinfo:
        require_real_client_or_demo("srv", using_mock=True, how_to_configure="Do the thing.", env={})
    message = str(excinfo.value)
    assert "srv" in message and "Do the thing." in message and f"{DEMO_ENV}=1" in message


def test_mock_with_flag_runs_and_says_so_on_stderr(capsys):
    require_real_client_or_demo("srv", using_mock=True, how_to_configure="x", env={DEMO_ENV: "1"})
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "MOCK" in captured.err


@pytest.mark.parametrize(("module", "script"), SERVERS)
def test_console_script_refuses_to_start_on_a_mock(module, script, monkeypatch):
    server = importlib.import_module(module)
    monkeypatch.delenv(DEMO_ENV, raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    started = []
    monkeypatch.setattr(server.mcp, "run", lambda *a, **k: started.append(True))
    with pytest.raises(SystemExit) as excinfo:
        server.main()
    assert script in str(excinfo.value)
    assert started == []


@pytest.mark.parametrize(("module", "script"), SERVERS)
def test_console_script_starts_with_the_demo_flag(module, script, monkeypatch, capsys):
    server = importlib.import_module(module)
    monkeypatch.setenv(DEMO_ENV, "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    started = []
    monkeypatch.setattr(server.mcp, "run", lambda *a, **k: started.append(True))
    server.main()
    assert started == [True]
    assert script in capsys.readouterr().err


def test_embedding_with_an_api_key_uses_the_real_client_without_the_flag(monkeypatch):
    server = importlib.import_module("examples.servers.gemini_embedding.server")
    monkeypatch.delenv(DEMO_ENV, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-used-no-call-is-made")
    original = server._client
    monkeypatch.setattr(server.mcp, "run", lambda *a, **k: None)
    try:
        server.main()
        assert not isinstance(server._client, server.MockEmbeddingClient)
    finally:
        server._client = original


def test_oauth_stub_is_not_a_public_export():
    import mcp_toolkit
    import mcp_toolkit.framework as framework
    from mcp_toolkit.framework.auth import OAuthAuth  # still importable for tests

    assert OAuthAuth is not None
    assert "OAuthAuth" not in mcp_toolkit.__all__
    assert "OAuthAuth" not in framework.__all__
    assert not hasattr(mcp_toolkit, "OAuthAuth")
