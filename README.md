# MCP Server Toolkit

[![CI](https://github.com/ChunkyTortoise/mcp-server-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/ChunkyTortoise/mcp-server-toolkit/actions/workflows/ci.yml)

A Python library that checks an AI agent's tool call before it runs: who is asking and what they may do. Its database server also refuses SQL that is not a read statement, and tells Postgres who is asking, so your row policy decides which rows each caller gets. It is for teams connecting agents to real data over [MCP](https://modelcontextprotocol.io).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.png">
  <img src="docs/assets/hero-light.png" width="720" alt="A query with a DELETE hidden in a CTE is sent to a read-only tool. The server replies: Query refused: only one read-only statement is allowed.">
</picture>

<sub>A real reply, from the demo below.</sub>

## Each caller gets their own rows

Two callers can send the same query and get different rows. Over HTTP, the database server takes the user id from the verified token, not from the model, and gives it to Postgres with each query. Postgres then applies [a row policy that you write](examples/row_level_security.sql).

- **Tested in CI on Postgres 16** ([tests](tests/test_database_http.py)): two callers on one table got only their own rows, also over one shared connection, in calls at the same time, and when one asked for the other's rows by name. A token that names no user got none.
- **Tried with three Claude models** ([log](evals/live_model/README.md)): ordinary questions on synthetic data, **24 of 24 right**, and no reply held another caller's data. Without policies, both models tested were sent some.
- **Your part:** a policy on each table, and a database role that is not a superuser or `BYPASSRLS`. A table without a policy shows every caller all rows the role can read, and a view or a `SECURITY DEFINER` function [can skip a policy](docs/DEPLOYMENT.md#each-callers-own-rows). Unless you also revoke `set_config()` from `PUBLIC`, only the SQL check stops a query from changing the id.

## Try it

Needs [uv](https://docs.astral.sh/uv/) and Python 3.11.5+. No API key and no database: the demo uses an in-memory SQLite table.

```bash
git clone https://github.com/ChunkyTortoise/mcp-server-toolkit.git && cd mcp-server-toolkit
uv sync --frozen
uv run python examples/database_query_usage.py
```

It prints one allowed query, two refused ones, and a count that shows the rows are still there:

```text
> SELECT id, name FROM items
| id | name |
| --- | --- |
| 1 | alpha |
| 2 | beta |
| 3 | gamma |

> WITH d AS (DELETE FROM items RETURNING *) SELECT * FROM d
isError: Error executing tool run_sql: Query refused: only one read-only statement is allowed

> DELETE FROM items
isError: Error executing tool run_sql: Query refused: only one read-only statement is allowed

> SELECT count(*) AS items_left FROM items
| items_left |
| --- |
| 3 |
```

Postgres would run the first refused statement; SQLite cannot. SQLite would run the second: with the check turned off, [a test](tests/test_readme_output.py) loses all three rows.

Starting from an empty folder and an empty uv cache, that took [33.0 seconds](docs/assets/cold-run-2026-12-23.txt) on an Apple M4. The full suite, `uv run pytest -q`, needs no network, database or key. It skips the Postgres and Redis tests, which [CI runs](docs/EVIDENCE.md).

Install from this checkout. The package on PyPI is an old preview without this code.

## What it checks

| Check | What it refuses |
|---|---|
| Token | Missing, forged or expired tokens, and tokens for another server ([HTTP tests](tests/test_gateway/test_transport_auth.py), [auth tests](tests/gates/test_gate_security.py)) |
| Scope | A valid token without the permission this tool needs ([tests](tests/test_framework/test_guarded_tool.py)) |
| Call rate | Calls over the limit, counted for each verified caller ([tests](tests/test_framework/test_guarded_tool.py)) |
| SQL | More than one statement, a statement that is not a read, and a read that contains a write, a row lock or a function on a [fixed list](mcp_toolkit/servers/database_query/sql_safety.py) ([202 statements](tests/adversarial/sql_corpus.jsonl), [tests](tests/test_database_query/test_sql_safety.py)) |

The first three work on any tool. The SQL check belongs to the included database server. A function that is not on its list passes, so connect with a read-only Postgres role, and revoke `EXECUTE` from `PUBLIC` on functions it must not call: Postgres grants a new function to `PUBLIC`, so every role can run it (grant it back to a role that needs it).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/request-path-dark.png">
  <img src="docs/assets/request-path-light.png" width="720" alt="Path of one call: the agent calls a tool, then the server checks the token, the scope, the call limit and the SQL. A failed check ends the call with Unauthorized, Forbidden, Rate limited or Query refused. Only then does Postgres run the query, read-only and with a row cap.">
</picture>

<sub>The database server over HTTP. A bad token gets HTTP 401 before any tool is reached.</sub>

## Guard a tool

One decorator checks identity, then scope, then the caller's rate limit. If any check fails, your function does not run. The order is fixed on purpose: if the limit came first, a stranger with no token could use up a real caller's calls ([ADR-0009](docs/adr/ADR-0009-guarded-tool.md)).

```python
import asyncio, jwt
from mcp.server.mcpserver.exceptions import ToolError
from mcp_toolkit import EnhancedMCP, JWTAuth, MCPTestClient

SECRET = "replace-with-a-32-byte-or-longer-secret"
auth = JWTAuth(secret=SECRET, audience="orders")  # HS256; RS256: swap secret for jwks_uri
mcp = EnhancedMCP("orders")
ORDERS = {("agent-1", "42"): "shipped", ("agent-2", "43"): "packed"}  # (owner, order id)

@mcp.guarded_tool(auth=auth, scope="orders:read", max_calls=30)  # per caller, per minute
async def get_order(order_id: str, token: str = "") -> str:
    # Not for a server that verifies HTTP tokens: there the decorator checks the header's token.
    caller = await auth.authenticate(token)
    status = ORDERS.get((caller.metadata["payload"].get("sub"), order_id))
    if status is None:
        raise ToolError("Not found: no such order for this caller")
    return f"order {order_id}: {status}"

async def main():
    client = MCPTestClient(mcp)  # in-process MCP dispatch, no transport
    claims = {"sub": "agent-1", "aud": "orders", "scope": "orders:read", "exp": 4102444800}
    token = jwt.encode(claims, SECRET, algorithm="HS256")
    for order_id, sent in [("42", token), ("43", token), ("42", "forged")]:
        try:
            print(await client.call_tool("get_order", {"order_id": order_id, "token": sent}))
        except ToolError as exc:
            print(exc)

asyncio.run(main())
```

The caller's own order prints `order 42: shipped`. Another caller's order gets `Not found: no such order for this caller`, and `"forged"`, which is not a token, gets `Unauthorized: malformed token`. The scope says that a caller may read orders, not whose, so the function looks the order up under the user id in the verified token. The same code is in [`examples/guarded_tool.py`](examples/guarded_tool.py).

The token is an argument here so that the example runs without a server. The model can see it, so use this form for local tools only. Over HTTP the token stays in the request header ([why](docs/adr/ADR-0008-transport-auth.md)), and the function reads the user id from `get_request_access_token().subject`. [Try the gateway locally](docs/DEPLOYMENT.md#try-the-gateway-locally): its sample `get_order` checks the scope, not the owner.

## Results

| What | Result | Date |
|---|---|---|
| Attack cases the token and scope check should block | **20 of 24 blocked** | 2026-12-29 |
| Cases the same check should let through | **4 of 5 passed** | 2026-12-29 |
| Official MCP conformance suite, 13 chosen scenarios on each of two spec revisions | **26 of 26 accepted** with streamed replies, **24 of 26 accepted** with the plain JSON replies the database server over HTTP and the gateway send (no progress messages); 4 checks [excused by name](tests/conformance/expected-failures.yml) | 2026-12-29, JSON 2026-12-30 |
| SQL statements refused or allowed as they should be | **167 of 167 refused** (165 break a rule that the check names; only the parser refuses the other 2), **35 of 35 allowed** | 2026-12-30, split 2027-01-01 |
| Line coverage | at least **92%**, CI floor **80%** | 2026-12-29 |
| Behavior checks, with stub providers and no model | **29/29** | 2026-12-23 |
| Smoke checks, with stub providers and no model | **10/10** | 2027-01-01 |

Each refused SQL statement states its reason, and the test fails if the check names another. Of the 5 known gaps in the token and scope check, four are text attacks it cannot see and one is a wrong label; [a test](tests/gates/test_gate_safety.py) pins each. Another **16 cases** send a valid token, so they pass whatever their text says and are not counted.

Each result is registered in [`docs/claims.yaml`](docs/claims.yaml), and CI fails if one has no source. [Commands, more results and a screenshot from MCP Inspector](docs/EVIDENCE.md).

## Limits

- **The SQL check is one layer.** If a query gets past it, what holds is a read-only Postgres role, with `EXECUTE` revoked from `PUBLIC` on functions it must not call.
- **Callers share one database role.** Only [row policies](#each-caller-gets-their-own-rows) keep their rows apart, and only over HTTP.
- **There is no content filter.** Injected text in an argument does not stop a caller who holds the right scope.
- **Nothing here measures a model under attack.** The live-model check asks ordinary questions, so there is no attack success rate.
- **Rate limits are per process** unless your code passes a Redis-backed limiter. In `mcp-toolkit-db` the call limit works over HTTP only: stdio has none.
- **`mcp-toolkit-db` does not turn questions into SQL.** It has `run_sql` and `list_tables`. The two question tools exist only from Python code, when you pass an `llm` to `create_server`.

[All decisions, failures and limits](docs/LIMITS.md). [Plain SDK or this?](docs/COMPARISON.md) has the cases where the plain SDK is just as good.

## Also included

Caching for local tools, OpenTelemetry traces and cost tracking. Servers for web pages, files, analytics and model routing. [Examples](examples/README.md), four of them servers on mock data. [Contributing](CONTRIBUTING.md).

Built by [Cayman Roden](https://github.com/ChunkyTortoise). MIT license.
