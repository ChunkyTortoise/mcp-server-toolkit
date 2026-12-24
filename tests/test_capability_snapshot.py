"""Every pre-built and example server exposes tools and nothing else.

MCPServer (mcp 2.x) advertises ``prompts`` and ``resources`` capability flags, with
``listChanged`` and resource ``subscribe`` on, for every server, so the snapshot pins
the exact capability object and then asserts those lists are empty over the protocol. Sampling, elicitation and roots are client
capabilities a server would request mid-call; the source scan fails if any
server starts requesting them. A new capability fails this test until the
snapshot, README and CHANGELOG are updated together.
"""

import ast
import importlib
from pathlib import Path

import anyio
import pytest
from mcp import Client

# Shipped in the package, and runnable from this repository only.
SERVERS = ["analytics", "database_query", "file_processing", "multi_llm", "web_scraping"]
EXAMPLE_SERVERS = ["calendar", "crm_ghl", "email", "gemini_embedding"]

EXPECTED_CAPABILITIES = {
    "prompts": {"listChanged": True},
    "resources": {"subscribe": True, "listChanged": True},
    "tools": {"listChanged": True},
}

# ServerSession methods that ask the client to sample, elicit or list roots.
CLIENT_REQUEST_METHODS = {"create_message", "elicit", "elicit_form", "elicit_url", "list_roots"}

ROOT = Path(__file__).resolve().parents[1]
SERVERS_DIR = ROOT / "mcp_toolkit" / "servers"
EXAMPLES_DIR = ROOT / "examples" / "servers"


def test_server_list_matches_package():
    on_disk = sorted(p.name for p in SERVERS_DIR.iterdir() if (p / "server.py").is_file())
    assert on_disk == sorted(SERVERS)


def test_example_server_list_matches_the_examples_folder():
    on_disk = sorted(p.name for p in EXAMPLES_DIR.iterdir() if (p / "server.py").is_file())
    assert on_disk == sorted(EXAMPLE_SERVERS)


def _build(name):
    package = "examples" if name in EXAMPLE_SERVERS else "mcp_toolkit"
    module = importlib.import_module(f"{package}.servers.{name}.server")
    if name == "database_query":
        # No module-level server: build one with the NL tools so all four are covered.
        from mcp_toolkit.servers.database_query.sql_generator import MockLLMProvider

        return module.create_server(module.DatabaseServerSettings(), None, llm=MockLLMProvider())
    return module.mcp


@pytest.mark.parametrize("name", SERVERS + EXAMPLE_SERVERS)
async def test_server_exposes_only_tools(name):
    server = _build(name)
    with anyio.fail_after(10):
        async with Client(server) as client:
            assert client.server_capabilities.model_dump(exclude_none=True, by_alias=True) == EXPECTED_CAPABILITIES
            assert (await client.list_prompts()).prompts == []
            assert (await client.list_resources()).resources == []
            assert (await client.list_resource_templates()).resource_templates == []
            assert (await client.list_tools()).tools


@pytest.mark.parametrize("name", SERVERS + EXAMPLE_SERVERS)
def test_server_never_requests_client_capabilities(name):
    calls = []
    folder = EXAMPLES_DIR if name in EXAMPLE_SERVERS else SERVERS_DIR
    for path in sorted((folder / name).rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if isinstance(node, ast.Attribute) and node.attr in CLIENT_REQUEST_METHODS:
                calls.append(f"{path.name}:{node.lineno} {node.attr}")
    assert calls == []
