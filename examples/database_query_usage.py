"""Working example: database_query server built with create_server().

Runs on an in-memory SQLite table, so it needs no database. With Postgres, pass
PostgresClient(dsn=..., read_only=True) instead, and connect as a role that can only
read, with EXECUTE revoked from PUBLIC on functions it must not call (Postgres grants a new
function to PUBLIC). The SQL check is one layer, and that role is what holds if a query gets
past it.

With ``--serve`` it runs as a stdio server, so any MCP client can call the tools.
"""

import asyncio
import logging
import sqlite3
import sys
from typing import Any

from mcp_toolkit.framework.testing import MCPTestClient
from mcp_toolkit.servers.database_query import DatabaseServerSettings, create_server

QUERIES = (
    "SELECT id, name FROM items",
    "WITH d AS (DELETE FROM items RETURNING *) SELECT * FROM d",
    "DELETE FROM items",  # SQLite would run this one, so the count below means something
    "SELECT count(*) AS items_left FROM items",
)


class DemoClient:
    """A three-row SQLite table behind the two methods the server calls."""

    def __init__(self) -> None:
        self._db = sqlite3.connect(":memory:")
        self._db.row_factory = sqlite3.Row
        self._db.execute("CREATE TABLE items (id INTEGER NOT NULL, name TEXT NOT NULL)")
        self._db.executemany(
            "INSERT INTO items VALUES (?, ?)", enumerate(("alpha", "beta", "gamma"), 1)
        )

    async def fetch(self, query: str) -> list[dict[str, Any]]:
        """Answer the table and column queries behind list_tables, which SQLite does not have."""
        table = {"table_schema": "public", "table_name": "items"}
        if "information_schema.tables" in query:
            return [table]
        if "information_schema.columns" not in query:
            return []
        return [
            {
                **table,
                "column_name": column["name"],
                "data_type": column["type"].lower(),
                "is_nullable": "NO" if column["notnull"] else "YES",
                "column_default": column["dflt_value"],
            }
            for column in self._db.execute("PRAGMA table_info(items)")
        ]

    async def fetch_bounded(self, sql: str, max_rows: int) -> tuple[list[dict[str, Any]], bool]:
        rows = self._db.execute(sql).fetchmany(max_rows + 1)
        return [dict(row) for row in rows[:max_rows]], len(rows) > max_rows


async def main() -> None:
    logging.getLogger("mcp").setLevel(logging.CRITICAL)  # the refusal is printed below
    client = MCPTestClient(create_server(DatabaseServerSettings(), DemoClient()))
    for number, sql in enumerate(QUERIES):
        result = await client.call_tool_result("run_sql", {"sql": sql})
        text = result.content[0].text
        print(f"{chr(10) if number else ''}> {sql}")
        print(f"isError: {text}" if result.is_error else text)


if __name__ == "__main__":
    if "--serve" in sys.argv[1:]:
        create_server(DatabaseServerSettings(max_rows=2), DemoClient()).run()
    else:
        asyncio.run(main())
