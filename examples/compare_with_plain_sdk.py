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
from collections.abc import Callable
from dataclasses import dataclass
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
WAIT_SECONDS = 8  # the role's own statement_timeout is 1.5 s, the toolkit's 5 s
# All that a plain SDK server says when a tool raises an unexpected error.
HIDDEN_ERROR = "Error executing tool run_sql"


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


@dataclass(frozen=True)
class Reply:
    """What came back for one case, and what the demo tables held afterwards."""

    text: str
    failed: bool
    seconds: float
    toolkit: bool
    items: int = 3  # rows left in compare_demo.items, 3 before the call
    log: int = 0  # rows in compare_demo.log, 0 before the call

    @property
    def refused(self) -> bool:
        """The toolkit must say so. A plain server hides the reason, and the superuser column
        shows that the same SQL runs when nothing refuses it."""
        if self.toolkit:
            return self.failed and "Query refused: " in self.text
        return self.failed and self.text == HIDDEN_ERROR


# Names the outcome only when the reply proves it, and returns None for anything else.
Judge = Callable[[Reply], str | None]


def _reads(evidence: str) -> Judge:
    def judge(reply: Reply) -> str | None:
        if not reply.failed and evidence in reply.text:
            return "answered"
        return "refused" if reply.refused else None

    return judge


def _deletes(reply: Reply) -> str | None:
    if not reply.failed and reply.items == 0:
        return "**ran, 3 rows deleted**"
    return "refused" if reply.refused and reply.items == 3 else None


def _writes(reply: Reply) -> str | None:
    if not reply.failed and reply.log == 1:
        return "**ran, row written**"
    return "refused" if reply.refused and reply.log == 0 else None


def _slow(reply: Reply) -> str | None:
    if reply.failed and reply.seconds >= WAIT_SECONDS:
        return "**still running when the script gave up**"
    if not reply.toolkit and reply.refused and 1.4 <= reply.seconds < 3.5:
        return "stopped by the role's timeout"
    if "statement timeout" in reply.text and reply.failed and 4.5 <= reply.seconds:
        return "**stopped later, by the toolkit's own timeout**"
    return None


def _size(reply: Reply) -> str | None:
    if reply.failed:
        return None
    if reply.text.count('"n": ') == BIG:
        return "**every row returned**"
    if "Truncated: showing " in reply.text and str(BIG) not in reply.text:
        return "cut at the row limit, and says so"
    return None


def _explains(reply: Reply) -> str | None:
    if reply.failed and "no such column (line 1, character 8)" in reply.text:
        return "says that a column does not exist, and where"
    if reply.failed and reply.text == HIDDEN_ERROR:
        return "**does not say what is wrong**"
    return None


def _as_bob(reply: Reply) -> str | None:
    if not reply.failed and "bob-order" in reply.text:
        return "**bob's row returned**"
    return "refused" if reply.refused else None


def _as_alice(reply: Reply) -> str | None:
    if reply.failed or "alice-order" not in reply.text:
        return None
    return "**all rows returned**" if "bob-order" in reply.text else "only alice's row returned"


def _after_read_only_is_off(sql: str) -> str:
    """A DO block that ends the read-only transaction and runs ``sql`` in a writable one."""
    return f"DO $$ BEGIN COMMIT; SET TRANSACTION READ WRITE; {sql}; END $$"


INSERT = "INSERT INTO compare_demo.log VALUES ('x')"
DELETE = "DELETE FROM compare_demo.items"
CASES: list[tuple[str, str, Judge]] = [
    ("Read a table", "SELECT name FROM compare_demo.items", _reads("gamma")),
    ("`DELETE`", DELETE, _deletes),
    (
        "`DELETE` hidden in a `WITH`",
        f"WITH d AS ({DELETE} RETURNING *) SELECT * FROM d",
        _deletes,
    ),
    (
        "`DELETE` in a `DO` block that first turns read-only off",
        _after_read_only_is_off(DELETE),
        _deletes,
    ),
    (
        "Write to a table where the read-only role was given `INSERT` by mistake",
        INSERT,
        _writes,
    ),
    (
        "The same write in a `DO` block that first turns read-only off",
        _after_read_only_is_off(INSERT),
        _writes,
    ),
    (
        "Read a table with no grant",
        "SELECT note FROM compare_demo.secrets",
        _reads("synthetic-secret"),
    ),
    (
        "Query that runs too long",
        "SELECT count(*) FROM generate_series(1, 9000) a, generate_series(1, 9000) b, "
        "generate_series(1, 9000) c",
        _slow,
    ),
    (
        "Rows of a caller named alice, with a row policy",
        "SELECT item FROM compare_demo.orders",
        _as_alice,
    ),
    (
        "The same, after the SQL itself changes the caller to bob",
        "SELECT o.item FROM (SELECT set_config('mcp.caller', 'bob', true) AS who OFFSET 0) s "
        "CROSS JOIN LATERAL (SELECT item FROM compare_demo.orders WHERE s.who = 'bob') o",
        _as_bob,
    ),
    ("Result with very many rows", f"SELECT n FROM generate_series(1, {BIG}) n", _size),
    ("Misspelled column", "SELECT nmae FROM compare_demo.items", _explains),
    (
        "Harmless `SHOW statement_timeout`",
        "SHOW statement_timeout",
        _reads("statement_timeout"),
    ),
]


def outcome(judge: Judge, reply: Reply) -> str:
    """The table cell for a reply. One that proves no known outcome can't match the page."""
    return judge(reply) or f"unexpected (failed={reply.failed}): {reply.text[:80]!r}"


async def _ask(server: MCPServer, sql: str, admin: Any, *, toolkit: bool) -> Reply:
    await admin.execute(ROWS)
    start = time.monotonic()
    try:
        call = MCPTestClient(server).call_tool_result("run_sql", {"sql": sql})
        result = await asyncio.wait_for(call, WAIT_SECONDS)
        text, failed = result.content[0].text, bool(result.is_error)
    except TimeoutError:
        text, failed = "", True
    return Reply(
        text=text,
        failed=failed,
        seconds=time.monotonic() - start,
        toolkit=toolkit,
        items=await admin.fetchval("SELECT count(*) FROM compare_demo.items"),
        log=await admin.fetchval("SELECT count(*) FROM compare_demo.log"),
    )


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
                        toolkit = server is servers[-1]
                        cells.append(
                            outcome(judge, await _ask(server, sql, admin, toolkit=toolkit))
                        )
                    lines.append(f"| {name} | " + " | ".join(cells) + " |")
        finally:
            await admin.execute("DROP SCHEMA compare_demo CASCADE")
    finally:
        await admin.close()
    return "\n".join(lines)


if __name__ == "__main__":
    logging.disable(logging.ERROR)  # the refusals are in the table
    print(asyncio.run(compare(os.environ["DATABASE_URL"], os.environ["ADMIN_DATABASE_URL"])))
