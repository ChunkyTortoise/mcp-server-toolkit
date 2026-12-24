"""The README's guarded-tool example is the runnable file, and what the page says of it is true."""

import ast
import asyncio
import re
import runpy
from pathlib import Path

import jwt
import pytest

from mcp_toolkit import JWTAuth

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


async def _run_example() -> dict:
    """Run the file in a thread: it starts its own event loop."""
    return await asyncio.to_thread(runpy.run_path, str(EXAMPLE))
