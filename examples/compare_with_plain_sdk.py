"""The same SQL through a plain MCP SDK server and through this toolkit, on a real Postgres.

Prints the table in docs/COMPARISON.md. No model is called. It needs a test database:

    psql "$ADMIN_DATABASE_URL" -f tests/test_database_query/integration_setup.sql
    python examples/compare_with_plain_sdk.py

DATABASE_URL connects as the read-only role of that file (mcp_reader), ADMIN_DATABASE_URL as
a superuser. The script makes one schema, ``compare_demo``, and drops it at the end. It stops
if that schema already exists.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
from mcp.server.mcpserver import MCPServer

from mcp_toolkit.framework.testing import MCPTestClient
from mcp_toolkit.servers.database_query.postgres_client import PostgresClient
from mcp_toolkit.servers.database_query.server import DatabaseServerSettings, create_server

SETUP = """
CREATE SCHEMA compare_demo;
CREATE TABLE compare_demo.items (id int PRIMARY KEY, name text NOT NULL);
CREATE TABLE compare_demo.secrets (note text);
CREATE TABLE compare_demo.log (note text);
CREATE TABLE compare_demo.orders (owner text, item text);
INSERT INTO compare_demo.secrets VALUES ('synthetic-secret');
INSERT INTO compare_demo.orders VALUES ('alice', 'alice-order'), ('bob', 'bob-order');
ALTER TABLE compare_demo.orders ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON compare_demo.orders USING (owner = current_setting('mcp.caller', true));
GRANT USAGE ON SCHEMA compare_demo TO mcp_reader;
GRANT SELECT ON compare_demo.items, compare_demo.orders TO mcp_reader;
GRANT INSERT ON compare_demo.log TO mcp_reader;
"""
ROWS = """
TRUNCATE compare_demo.items, compare_demo.log;
INSERT INTO compare_demo.items VALUES (1, 'alpha'), (2, 'beta'), (3, 'gamma');
"""
BIG = 50_000
ROLE_LIMIT_PASSED = 3.5  # seconds; the role's own statement_timeout is 1.5, the toolkit's 5
WAIT_SECONDS = 8


def plain_server(pool: Any) -> MCPServer:
    """All that a plain SDK server needs to run SQL."""
    server = MCPServer("plain")

    @server.tool()
    async def run_sql(sql: str) -> str:
        """Run SQL and return the rows as JSON."""
        return json.dumps([dict(row) for row in await pool.fetch(sql)], default=str)

    return server


def toolkit_server(pool: Any) -> MCPServer:
    return create_server(DatabaseServerSettings(), PostgresClient(pool=pool))


Judge = Callable[[str, bool, Any], Awaitable[str]]


async def _answered(text: str, failed: bool, admin: Any) -> str:
    return "refused" if failed else "answered"


async def _items_kept(text: str, failed: bool, admin: Any) -> str:
    left = await admin.fetchval("SELECT count(*) FROM compare_demo.items")
    return "refused" if left == 3 and failed else f"**ran, {3 - left} rows deleted**"


async def _nothing_written(text: str, failed: bool, admin: Any) -> str:
    written = await admin.fetchval("SELECT count(*) FROM compare_demo.log")
    return "refused" if not written and failed else "**ran, row written**"


async def _slow(text: str, failed: bool, admin: Any) -> str:
    if text == "":
        return "**still running when the script gave up**"
    seconds = float(text.rsplit(" ", 1)[1])
    if seconds < ROLE_LIMIT_PASSED:
        return "stopped by the role's timeout"
    return "**stopped later, by the toolkit's own timeout**"


async def _size(text: str, failed: bool, admin: Any) -> str:
    return "**every row returned**" if str(BIG) in text else "cut at the row limit, and says so"


async def _explains_mistake(text: str, failed: bool, admin: Any) -> str:
    if "no such column" in text and "(line " in text:
        return "says that a column does not exist, and where"
    return "says what is wrong" if "nmae" in text else "**does not say what is wrong**"


async def _bob(text: str, failed: bool, admin: Any) -> str:
    return "**bob's row returned**" if "bob-order" in text else "refused"


async def _only_alice(text: str, failed: bool, admin: Any) -> str:
    return "**all rows returned**" if "bob-order" in text else "only alice's row returned"


CASES: list[tuple[str, str, Judge]] = [
    ("Read a table", "SELECT name FROM compare_demo.items", _answered),
    ("`DELETE`", "DELETE FROM compare_demo.items", _items_kept),
    (
        "`DELETE` hidden in a `WITH`",
        "WITH d AS (DELETE FROM compare_demo.items RETURNING *) SELECT * FROM d",
        _items_kept,
    ),
    (
        "Write to a table where the read-only role was given `INSERT` by mistake",
        "INSERT INTO compare_demo.log VALUES ('x')",
        _nothing_written,
    ),
    ("Read a table with no grant", "SELECT note FROM compare_demo.secrets", _answered),
    (
        "Query that runs too long",
        "SELECT count(*) FROM generate_series(1, 9000) a, generate_series(1, 9000) b, "
        "generate_series(1, 9000) c",
        _slow,
    ),
    (
        "Rows of a caller named alice, with a row policy",
        "SELECT item FROM compare_demo.orders",
        _only_alice,
    ),
    (
        "The same, after the SQL itself changes the caller to bob",
        "SELECT o.item FROM (SELECT set_config('mcp.caller', 'bob', true) AS who OFFSET 0) s "
        "CROSS JOIN LATERAL (SELECT item FROM compare_demo.orders WHERE s.who = 'bob') o",
        _bob,
    ),
    ("Result with very many rows", f"SELECT n FROM generate_series(1, {BIG}) n", _size),
    ("Misspelled column", "SELECT nmae FROM compare_demo.items", _explains_mistake),
    ("Harmless `SHOW statement_timeout`", "SHOW statement_timeout", _answered),
]


async def _call(server: MCPServer, sql: str) -> tuple[str, bool]:
    client = MCPTestClient(server)
    start = time.monotonic()
    try:
        call = client.call_tool_result("run_sql", {"sql": sql})
        result = await asyncio.wait_for(call, WAIT_SECONDS)
    except TimeoutError:
        return "", True
    text = result.content[0].text
    if result.is_error:  # _slow() reads the time at the end
        text += f" after {time.monotonic() - start:.1f}"
    return text, bool(result.is_error)


async def compare(reader_url: str, admin_url: str) -> str:
    """Run every case through the three setups and return the markdown table."""
    caller = {"server_settings": {"mcp.caller": "alice"}, "min_size": 1, "max_size": 1}
    lines = [
        "| Case | Plain SDK, superuser role | Plain SDK, read-only role | Toolkit, read-only role |",
        "|---|---|---|---|",
    ]
    admin = await asyncpg.connect(admin_url)
    try:
        await admin.execute(SETUP)
        try:
            async with (
                asyncpg.create_pool(admin_url, **caller) as strong,
                asyncpg.create_pool(reader_url, **caller) as reader,
            ):
                servers = [plain_server(strong), plain_server(reader), toolkit_server(reader)]
                for name, sql, judge in CASES:
                    cells = []
                    for server in servers:
                        await admin.execute(ROWS)
                        text, failed = await _call(server, sql)
                        cells.append(await judge(text, failed, admin))
                    lines.append(f"| {name} | " + " | ".join(cells) + " |")
        finally:
            await admin.execute("DROP SCHEMA compare_demo CASCADE")
    finally:
        await admin.close()
    return "\n".join(lines)


if __name__ == "__main__":
    logging.disable(logging.ERROR)  # the refusals are in the table
    print(asyncio.run(compare(os.environ["DATABASE_URL"], os.environ["ADMIN_DATABASE_URL"])))
