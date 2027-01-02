"""The README's guarded-tool example is the runnable file, and what the page says of it is true."""

import ast
import asyncio
import re
import runpy
from pathlib import Path

import jwt
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_toolkit import JWTAuth, MCPTestClient

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/guarded_tool.py"


def _body(source: str) -> list[str]:
    """Statements after the imports, without the docstring, comments or layout."""
    skip = (ast.Import, ast.ImportFrom)
    nodes = [n for n in ast.parse(source.split('"""')[-1]).body if not isinstance(n, skip)]
    return [ast.dump(n) for n in nodes]


def test_readme_code_is_the_example_file():
    readme = (ROOT / "README.md").read_text()
    block = re.search(r"^## Guard a tool\n.*?^```python\n(.*?)^```", readme, re.M | re.S)
    assert block is not None
    assert _body(block[1]) == _body(EXAMPLE.read_text())


@pytest.mark.parametrize("audience", [{}, {"aud": "billing"}])
async def test_the_example_refuses_a_token_that_is_not_for_its_server(audience):
    page = await _run_example()
    claims = {"sub": "agent-1", "scope": "orders:read", "exp": 4102444800}
    token = jwt.encode(claims | audience, page["SECRET"], algorithm="HS256")
    assert not (await page["auth"].authenticate(token)).authenticated
    token = jwt.encode(claims | {"aud": "orders"}, page["SECRET"], algorithm="HS256")
    assert (await page["auth"].authenticate(token)).authenticated


def test_the_rs256_hint_works_when_followed():
    """The comment says which argument to swap; doing only that must build a verifier."""
    line = next(ln for ln in EXAMPLE.read_text().splitlines() if ln.startswith("auth = "))
    call, _, hint = line.partition("#")
    assert "RS256" in hint and "jwks_uri" in hint
    swapped = call.replace("secret=SECRET", 'jwks_uri="https://idp.example/jwks.json"')
    assert swapped != call
    scope = {"JWTAuth": JWTAuth}
    exec(swapped, scope)
    assert isinstance(scope["auth"], JWTAuth)


NOT_YOURS = "Error executing tool get_order: Not found: no such order for this caller"


@pytest.mark.parametrize("caller", ["agent-1", "agent-2", "agent-3"])
async def test_the_example_returns_an_order_only_to_its_owner(caller):
    page = await _run_example()
    for (owner, order_id), status in page["ORDERS"].items():
        if owner == caller:
            assert await _get_order(page, order_id, sub=caller) == f"order {order_id}: {status}"
        else:
            with pytest.raises(ToolError, match=f"^{NOT_YOURS}$"):
                await _get_order(page, order_id, sub=caller)
    assert len({owner for owner, _ in page["ORDERS"]}) > 1


async def test_the_example_does_not_say_whether_another_callers_order_exists():
    page = await _run_example()
    assert "no-such-order" not in {order_id for _, order_id in page["ORDERS"]}
    with pytest.raises(ToolError, match=f"^{NOT_YOURS}$"):
        await _get_order(page, "no-such-order", sub="agent-1")


@pytest.mark.parametrize("names", [{}, {"client_id": "agent-1"}, {"azp": "agent-1"}])
async def test_the_example_gives_no_order_to_a_token_that_names_no_user(names):
    """The toolkit's client_id falls back to these claims; an app's id must not pass as a user's."""
    page = await _run_example()
    for _, order_id in page["ORDERS"]:
        with pytest.raises(ToolError, match=f"^{NOT_YOURS}$"):
            await _get_order(page, order_id, **names)


async def test_the_example_ignores_a_caller_the_model_names():
    """The model writes the arguments, so an owner given there must change nothing."""
    page = await _run_example()
    (_, mine), (other, theirs) = page["ORDERS"]
    with pytest.raises(ToolError, match=f"^{NOT_YOURS}$"):
        await _get_order(page, theirs, {"sub": other, "caller": other, "owner": other}, sub="agent-1")
    assert mine in await _get_order(page, mine, sub="agent-1")


async def _get_order(page: dict, order_id: str, arguments: dict | None = None, **claims) -> str:
    claims = {"aud": "orders", "scope": "orders:read", "exp": 4102444800} | claims
    token = jwt.encode(claims, page["SECRET"], algorithm="HS256")
    arguments = (arguments or {}) | {"order_id": order_id, "token": token}
    return await MCPTestClient(page["mcp"]).call_tool("get_order", arguments)


async def _run_example() -> dict:
    """Run the file in a thread: it starts its own event loop."""
    return await asyncio.to_thread(runpy.run_path, str(EXAMPLE))
