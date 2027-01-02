"""The guarded-tool example from the README, runnable as-is.

Run: uv run python examples/guarded_tool.py
"""

import asyncio

import jwt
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
