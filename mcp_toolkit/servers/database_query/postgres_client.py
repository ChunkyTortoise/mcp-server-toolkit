"""PostgresClient - production asyncpg client with sqlglot read-only enforcement.

Requires the ``database`` extra.
  asyncpg>=0.30
  sqlglot>=26

Enforces read-only access with the shared sqlglot AST allowlist in sql_safety.py
(validate_read_only). This is defense in depth, not a security boundary: also connect
with a read-only Postgres role (for example default_transaction_read_only = on).
Supports pgvector similarity search when the vector extension is installed.

Usage:
    from mcp_toolkit.servers.database_query.postgres_client import PostgresClient
    from mcp_toolkit.servers.database_query.server import DatabaseServerSettings, create_server

    client = PostgresClient(dsn=os.environ["DATABASE_URL"], read_only=True)
    server = create_server(DatabaseServerSettings(), client)

The server lifespan calls open() and close(). A pool passed in by the caller is
used as is and never closed here.

Every fetch_bounded transaction sets ``statement_timeout`` (SET LOCAL), so a slow
query is cancelled by the server even when the role has no timeout of its own. An
owned pool also gets it as a session default plus an asyncpg command_timeout.
Results are read one row at a time against a byte budget (max_result_bytes), so a
query that returns huge cells stops early. One row is still read in full: a single
cell larger than the budget is held in memory once before the fetch stops.

With ``identify_caller=True`` that transaction also sets ``mcp.caller`` to the ``sub``
claim of the token the HTTP transport verified, so a row-level-security policy can compare
it with an owner column (examples/row_level_security.sql). ``mcp-toolkit-db`` turns it on
over HTTP. The setting changes nothing for a table without such a policy.

open() also checks the connected role once (role_check.py), because a superuser or a
BYPASSRLS role skips every such policy. ``role_check="refuse"`` raises DatabaseRoleError
instead of opening; ``mcp-toolkit-db`` uses it over HTTP. A grant made later is not seen.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import dataclass, field
from typing import Any, Literal

from mcp_toolkit.framework.http_auth import get_request_access_token
from mcp_toolkit.servers.database_query.role_check import DatabaseRoleError, check_role
from mcp_toolkit.servers.database_query.sql_safety import (
    validate_identifier,
    validate_read_only,
    validate_single_read,
)

logger = logging.getLogger(__name__)

# Kept so existing imports of the private name keep working.
_validate_read_only = validate_read_only


def _set_caller_sql() -> str:
    """``SET LOCAL mcp.caller`` to this request's verified user, or to empty text.

    Only ``sub`` counts. A token without one names a client, and a client may be called
    like a user, so it gets the empty value and a policy shows it no rows. SET takes no
    bound parameter, hence the quoting: an E'' string reads the same whatever
    ``standard_conforming_strings`` says. ``set_config()`` would take a parameter, but then
    a database could not revoke that function from the role.
    """
    access = get_request_access_token()
    subject = (access.subject or "") if access else ""
    quoted = subject.replace("\\", "\\\\").replace("'", "''")
    return f"SET LOCAL mcp.caller = E'{quoted}'"


def _coordinate(value: float) -> str:
    return repr(value).removesuffix(".0")


def _readable(value: Any) -> Any:
    """``value`` with each path and polygon in it, at any depth, as Postgres writes it.

    asyncpg returns those two as objects whose ``str()`` does not show their points. A
    composite value becomes a dict of its fields, so that a shape inside it is text too.
    """
    # asyncpg is an optional extra, and only its own objects need changing here.
    asyncpg = sys.modules.get("asyncpg")
    if asyncpg is None:
        return value

    def convert(item: Any) -> Any:
        if isinstance(item, asyncpg.Path):  # Polygon is a subclass
            points = ",".join(f"({_coordinate(p.x)},{_coordinate(p.y)})" for p in item)
            return f"({points})" if item.is_closed else f"[{points}]"
        # Exact types: Point, Box, Line and Circle are tuples that already show their values.
        if type(item) in (list, tuple):
            return type(item)(map(convert, item))
        if isinstance(item, asyncpg.Record):
            return {key: convert(field) for key, field in item.items()}
        return item

    return convert(value)


def _row_size(row: dict[str, Any]) -> int:
    """Approximate bytes of one row: binary as is, anything else as UTF-8 text.

    An array or decoded JSON counts as its ``str()``, so its punctuation counts too.
    """
    total = 0
    for value in row.values():
        if isinstance(value, (bytes, bytearray, memoryview)):
            total += len(value)
        elif value is not None:
            text = value if isinstance(value, str) else str(value)
            total += len(text) if text.isascii() else len(text.encode("utf-8", "replace"))
    return total


def _row_dict(row: Any) -> dict[str, Any]:
    """Row as a dict of readable values. A repeated column name gets a _2, _3 suffix."""
    out: dict[str, Any] = {}
    for key, value in row.items():
        name, n = key, 1
        while name in out:
            n += 1
            name = f"{key}_{n}"
        out[name] = _readable(value)
    return out


@dataclass
class PostgresClient:
    """asyncpg-backed database client with optional read-only enforcement.

    Pass this as ``db_client`` to ``database_query.server.create_server()``.
    The server calls ``fetch_bounded(sql, max_rows)`` for caller SQL and
    ``fetch(schema_query)`` for schema introspection. Give either ``pool`` (owned
    by the caller) or ``dsn`` (the client opens and closes its own pool).

    ``identify_caller`` sets ``mcp.caller`` in every ``fetch_bounded`` transaction. The
    other methods do not set it, so a policy on ``mcp.caller`` shows them no rows.

    ``role_check`` says what ``open()`` does about the connected role: ``"refuse"`` raises
    ``DatabaseRoleError`` for a role that skips policies or reaches the server's files, and
    when the check itself fails; ``"warn"`` only logs; ``"off"`` does not look. By default a
    pool made from ``dsn`` gets ``"warn"`` and a ``pool`` you pass is not checked.
    """

    pool: Any = None
    read_only: bool = True
    dsn: str | None = field(default=None, repr=False)
    max_pool_size: int = 5
    statement_timeout_ms: int = 5_000
    max_result_bytes: int = 1_000_000
    identify_caller: bool = False
    role_check: Literal["refuse", "warn", "off"] | None = None
    open_failed: bool = field(default=False, init=False, repr=False)
    _logged_warnings: list[str] = field(default_factory=list, init=False, repr=False)
    _owned_pool: bool = field(default=False, init=False, repr=False)
    _users: int = field(default=0, init=False, repr=False)
    _open_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        for name in ("statement_timeout_ms", "max_result_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.role_check not in (None, "refuse", "warn", "off"):
            raise ValueError("role_check must be 'refuse', 'warn', 'off' or None")

    async def open(self) -> None:
        """Create the pool from ``dsn`` on first use; later calls share it.

        A user is counted only once the pool exists and its role was accepted, so a failed
        open needs no close. ``open_failed`` says whether the last call failed.
        """
        async with self._open_lock:
            self.open_failed = True
            if self.pool is None and self.dsn:
                import asyncpg

                self.pool = await asyncpg.create_pool(
                    dsn=self.dsn,
                    min_size=1,
                    max_size=self.max_pool_size,
                    server_settings={"statement_timeout": str(self.statement_timeout_ms)},
                    command_timeout=self.statement_timeout_ms / 1000 + 5,
                )
                self._owned_pool = True
            if self._users == 0:
                try:
                    await self._check_role()
                except BaseException:
                    if self._owned_pool and self.pool is not None:
                        self.pool.terminate()
                        self.pool, self._owned_pool = None, False
                    raise
            self._users += 1
            self.open_failed = False

    async def _check_role(self) -> None:
        """Apply ``role_check`` to the role of one pooled connection."""
        mode = self.role_check or ("warn" if self._owned_pool else "off")
        if mode == "off" or self.pool is None:
            return
        try:
            async with self.pool.acquire() as conn:
                refusals, warnings = await check_role(conn)
        except Exception as exc:
            # Only the type: a driver message can hold connection details.
            refusals = [f"the database role could not be checked ({type(exc).__name__})"]
            warnings = []
        if mode == "refuse" and refusals:
            raise DatabaseRoleError("; ".join(refusals))
        findings = refusals + warnings
        if findings != self._logged_warnings:
            for finding in findings:
                logger.warning("%s", finding)
        self._logged_warnings = findings

    async def close(self) -> None:
        """Close an owned pool once the last user that opened it is done."""
        self._users = max(0, self._users - 1)
        if self._users == 0 and self._owned_pool and self.pool is not None:
            pool, self.pool, self._owned_pool = self.pool, None, False
            await pool.close()

    def _require_pool(self) -> Any:
        if self.pool is None:
            raise RuntimeError("PostgresClient has no pool; call open() or pass pool=")
        return self.pool

    async def fetch_bounded(self, sql: str, max_rows: int) -> tuple[list[dict[str, Any]], bool]:
        """Run one read-only statement and return at most ``max_rows`` rows.

        Always validated as a single plain read, whatever ``read_only`` says. The
        rows come one at a time from a server-side cursor inside a READ ONLY
        transaction with ``statement_timeout`` set, and reading stops after
        ``max_rows`` rows or once the rows read pass ``max_result_bytes``, so a large
        result is never fetched in full. The second item is True when reading
        stopped at either limit (at the byte limit no further row is read, so it
        can be True when no rows were left). A path or polygon comes back as text, and
        a composite value as a dict.
        """
        if max_rows < 1:
            raise ValueError("max_rows must be at least 1")
        validate_single_read(sql)
        rows: list[dict[str, Any]] = []
        size = 0
        async with self._require_pool().acquire() as conn:
            async with conn.transaction(readonly=True):
                await conn.execute(
                    f"SET LOCAL statement_timeout = {int(self.statement_timeout_ms)}"
                )
                if self.identify_caller:
                    await conn.execute(_set_caller_sql())
                cursor = await conn.cursor(sql)
                while size < self.max_result_bytes:
                    row = await cursor.fetchrow()
                    if row is None:
                        return rows, False
                    if len(rows) == max_rows:
                        return rows, True
                    rows.append(_row_dict(row))
                    size += _row_size(rows[-1])
        # Byte budget reached: stop without reading another row.
        return rows, True

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        """Execute sql and return rows as list[dict]. Validates read-only if enabled."""
        if self.read_only:
            validate_read_only(sql)

        async with self._require_pool().acquire() as conn:
            rows = await conn.fetch(sql, *args)
            return [dict(row) for row in rows]

    async def execute(self, sql: str, *args: Any) -> str:
        """Execute a non-returning statement (write operations must be explicitly unlocked)."""
        if self.read_only:
            raise PermissionError("Read-only mode: execute() is disabled. Set read_only=False.")
        async with self._require_pool().acquire() as conn:
            return await conn.execute(sql, *args)

    async def vector_search(
        self,
        table: str,
        embedding_column: str,
        query_vector: list[float],
        top_k: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """pgvector similarity search using cosine distance (<=>).

        table, embedding_column and the filter keys must be plain identifiers; they are
        double-quoted in the SQL. Filter values are bound parameters, rendered as
        ``"col" = $n`` from $3 ($1 is the vector, $2 is top_k). The final SQL goes
        through validate_read_only before it runs.

        Requires the pgvector extension: CREATE EXTENSION IF NOT EXISTS vector;
        """
        validate_identifier(table, "table name")
        validate_identifier(embedding_column, "embedding column")
        conditions: list[str] = []
        params: list[Any] = []
        for key, value in (filters or {}).items():
            validate_identifier(key, "filter column")
            params.append(value)
            conditions.append(f'"{key}" = ${len(params) + 2}')
        where = f"WHERE {' AND '.join(conditions)} " if conditions else ""
        # Identifiers are validated and quoted above; values stay bound parameters.
        sql = (
            f'SELECT *, 1 - ("{embedding_column}" <=> $1::vector) AS similarity '  # noqa: S608
            f'FROM "{table}" {where}ORDER BY similarity DESC LIMIT $2'
        )
        validate_read_only(sql)
        async with self._require_pool().acquire() as conn:
            rows = await conn.fetch(sql, query_vector, top_k, *params)
            return [dict(row) for row in rows]
