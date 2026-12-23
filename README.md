# MCP Server Toolkit

[![CI](https://github.com/ChunkyTortoise/mcp-server-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/ChunkyTortoise/mcp-server-toolkit/actions/workflows/ci.yml)

A Python library that checks an AI agent's tool call before it runs: who is asking, what they may do, and whether the SQL only reads. It is for teams connecting agents to real data over [MCP](https://modelcontextprotocol.io).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.png">
  <img src="docs/assets/hero-light.png" width="720" alt="A query with a DELETE hidden in a CTE is sent to a read-only tool. The server replies: Query refused: only one read-only statement is allowed.">
</picture>

<sub>Real output from an in-memory demo. Run it below.</sub>

## Try it

Needs [uv](https://docs.astral.sh/uv/) and Python 3.11.5+. No API key, no database.

```bash
git clone https://github.com/ChunkyTortoise/mcp-server-toolkit.git && cd mcp-server-toolkit
uv sync --frozen
uv run python examples/database_query_usage.py
```

It returns rows for a `SELECT`, then refuses the query in the picture. The full suite, `uv run pytest -q`, should end with `1310 passed, 37 skipped, 6 xfailed`.

Install from this checkout. The package on PyPI is an old preview without this code.

## What it checks

| Check | What it refuses |
|---|---|
| Token | Missing, forged or expired tokens, and tokens for another server ([HTTP tests](tests/test_gateway/test_transport_auth.py), [auth tests](tests/gates/test_gate_security.py)) |
| Scope | A valid token without the permission this tool needs ([tests](tests/test_framework/test_guarded_tool.py)) |
| Call rate | Calls over the limit, counted for each verified caller ([tests](tests/test_framework/test_guarded_tool.py)) |
| SQL | Anything but one plain read, including a write inside a CTE ([tests](tests/test_database_query/test_sql_safety.py)) |

The first three work on any tool. The SQL check belongs to the included database server.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/request-path-dark.png">
  <img src="docs/assets/request-path-light.png" width="720" alt="Path of one call: the agent calls a tool, then the server checks the token, the scope and the SQL. A failed check ends the call with Unauthorized, Forbidden or Query refused. Only then does Postgres run the query, read-only and with a row cap.">
</picture>

<sub>The database server over HTTP. A bad token gets HTTP 401 before any tool is reached.</sub>

## Guard a tool

One decorator checks identity, then scope, then the caller's rate limit. If any check fails, your function does not run.

```python
import asyncio, jwt
from mcp.server.mcpserver.exceptions import ToolError
from mcp_toolkit import EnhancedMCP, JWTAuth, MCPTestClient

SECRET = "replace-with-a-32-byte-or-longer-secret"
auth = JWTAuth(secret=SECRET)  # or JWTAuth(jwks_uri=..., audience=..., issuer=...) for RS256
mcp = EnhancedMCP("orders")

@mcp.guarded_tool(auth=auth, scope="orders:read", max_calls=30)  # per caller, per minute
async def get_order(order_id: str, token: str = "") -> str:
    return f"order {order_id}: shipped"

async def main():
    client = MCPTestClient(mcp)  # in-process MCP dispatch, no transport
    claims = {"sub": "agent-1", "scope": "orders:read", "exp": 4102444800}
    token = jwt.encode(claims, SECRET, algorithm="HS256")
    print(await client.call_tool("get_order", {"order_id": "42", "token": token}))
    try:
        await client.call_tool("get_order", {"order_id": "42", "token": "forged"})
    except ToolError as exc:
        print(exc)

asyncio.run(main())
```

The first call prints `order 42: shipped`. The forged one prints `Error executing tool get_order: Unauthorized: malformed token`. The same code is in [`examples/guarded_tool.py`](examples/guarded_tool.py).

Over HTTP the server verifies the token itself, so it never passes through the model. [Try the gateway locally](docs/DEPLOYMENT.md#try-the-gateway-locally).

## Results

| What | Result | Date | Command |
|---|---|---|---|
| Test suite | **1310 passed**, **37 skipped**, **6 xfailed** | 2026-12-23 | `uv run pytest -q` |
| Attack cases, token and scope | **40 of 45 cases**, **5 known gaps** | 2026-11-20 | `uv run pytest tests/gates/test_gate_safety.py -k test_case_through_gate -q` |
| Line coverage | **90%**, CI floor **80%** | 2026-12-23 | `uv run pytest -q --cov=mcp_toolkit` |
| Behavior checks | **29/29** | 2026-12-05 | `uv run python evals/run_evals.py` |
| Smoke checks | **10/10** | 2026-12-04 | `uv run python evals/quality/runner.py` |

The skipped tests need Postgres or Redis, and CI runs them. An xfailed test pins a known gap. The behavior and smoke checks cover model routing, cache, cost, tokens and rate limits with stub providers, so no model is called.

Each number is registered in [`docs/claims.yaml`](docs/claims.yaml), and CI fails if one has no source. [All results and how they are tested](docs/EVIDENCE.md).

## Limits

- **The SQL check is one layer.** Also connect with a read-only Postgres role. The role is what holds if a query gets past the check.
- **There is no content filter.** Injected text in an argument does not stop a caller who holds the right scope. That is four of the 5 known gaps.
- **Nothing here measures a live model.** There is no attack success rate against a real agent.
- **Rate limits are per process** unless you pass a Redis-backed limiter.

[All decisions, failures and limits](docs/LIMITS.md).

## For a closer look

1. [ADR-0008](docs/adr/ADR-0008-transport-auth.md): why a hosted server checks the token at the transport and not in the tool call.
2. [`sql_safety.py`](mcp_toolkit/servers/database_query/sql_safety.py): the SQL check.
3. [`KNOWN_GAPS`](tests/gates/test_gate_safety.py): the attack cases it does not handle, each pinned by a test.

## Also included

Caching, OpenTelemetry traces, cost tracking, and servers for web pages, files, email and more. Some use mock data by default. See [examples](examples/README.md) and [contributing](CONTRIBUTING.md).

Built by [Cayman Roden](https://github.com/ChunkyTortoise). MIT license.
