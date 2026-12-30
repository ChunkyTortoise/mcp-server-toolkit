"""The conformance script must test the server it started, not one that was already there."""

import importlib.util
import socket
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("conformance", ROOT / "scripts/conformance.py")
conformance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(conformance)


def test_a_port_in_use_stops_the_run_before_any_scenario(monkeypatch):
    ran = []
    monkeypatch.setattr(conformance, "run", lambda *args: ran.append(args) or (True, "ok"))
    monkeypatch.setattr(conformance, "wait_for_server", lambda server: None)
    monkeypatch.setattr("sys.argv", ["conformance.py"])
    with socket.create_server(("127.0.0.1", 0)) as other:
        port = other.getsockname()[1]
        monkeypatch.setattr(conformance, "URL", f"http://127.0.0.1:{port}/mcp")
        with pytest.raises(SystemExit, match="already in use"):
            conformance.main()
    assert ran == []


@pytest.mark.parametrize(
    "refused, json_response, ok",
    [
        ([], False, True),
        (["tools-call-with-progress"], False, False),
        (["tools-call-with-progress"], True, True),
        ([], True, False),
        (["tools-call-with-progress", "ping"], True, False),
    ],
)
def test_only_the_known_refusals_are_as_expected(refused, json_response, ok):
    """A scenario that starts to pass, or a new refusal, must not go unnoticed."""
    assert conformance.as_expected(set(refused), json_response) is ok
