"""PostgresClient - production asyncpg client with sqlglot read-only enforcement.

Requires the ``database`` extra.
  asyncpg>=0.30
  sqlglot>=26

Enforces read-only access with the shared sqlglot AST allowlist in sql_safety.py
(validate_read_only). This is defense in depth, not a security boundary: also connect
with a Postgres role that has only SELECT grants, and revoke EXECUTE from PUBLIC on
functions it must not call, because Postgres grants a new function to PUBLIC.
Supports pgvector similarity search when the vector extension is installed.

Usage:
    from mcp_toolkit.servers.database_query.postgres_client import PostgresClient
    from mcp_toolkit.servers.database_query.server import DatabaseServerSettings, create_server

    client = PostgresClient(dsn=os.environ["DATABASE_URL"], read_only=True)
    server = create_server(DatabaseServerSettings(), client)

The server lifespan calls open() and close(). A pool passed in by the caller is
used as is and never closed here.

``statement_timeout_ms`` limits a whole fetch_bounded call: the waiting, the setup and
every row. At the limit the client cancels the query in Postgres, gives the connection
back, which can take up to two more seconds, and raises ``asyncpg.QueryCanceledError``.
Each transaction also sets ``statement_timeout`` (SET LOCAL), so Postgres stops a
statement that the client could not cancel. That setting is not enough alone, because
Postgres starts its clock again for each row a cursor fetches.
An owned pool also gets it as a session default plus an asyncpg command_timeout.

A call may first have to wait for its turn, at most ``acquire_timeout_ms`` in all and never
past the time limit. Each caller the HTTP transport verified has at most
``max_queries_per_caller`` fetch_bounded calls running. A further call waits for one of
them to end, and raises CallerBusyError if none does in time, also while connections are
free. Then the call needs a free place in the pool, and raises DatabaseBusyError, the parent
class, if it gets none in time. Opening a connection in that place is not part of the wait:
it may use the rest of ``statement_timeout_ms``. One caller's fetch_bounded calls cannot take
every connection of a pool of two or more.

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
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal
from weakref import WeakValueDictionary

import anyio

from mcp_toolkit.framework.base_server import _Caller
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

# How long a finished or cancelled query may take to end its transaction, and then to
# reset its connection, before the connection is closed instead.
_CLEANUP_SECONDS = 1.0


class DatabaseBusyError(Exception):
    """The turn of the query did not come in time, so it did not run.

    Every place in the pool stayed taken, or, for the subclass ``CallerBusyError``, the
    caller's other queries did not end.
    """


class CallerBusyError(DatabaseBusyError):
    """The caller's other queries did not end in time. A connection may have been free."""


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


async def _give_back(pool: Any, conn: Any, end_transaction: Callable[[], Awaitable[None]]) -> None:
    """End the transaction and return ``conn`` to ``pool``, or close it if that fails.

    The one who asked may have gone, so a cancelled request does not interrupt this.
    """
    with anyio.CancelScope(shield=True):
        try:
            try:
                async with asyncio.timeout(_CLEANUP_SECONDS):
                    await end_transaction()
            except Exception:
                conn.terminate()
                raise
            finally:
                await pool.release(conn, timeout=_CLEANUP_SECONDS)
        except Exception as exc:
            # The pool opens a new connection in its place. Only the type: a driver
            # message can hold connection details.
            logger.warning("closed a database connection (%s)", type(exc).__name__)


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

    ``max_queries_per_caller`` is never more than one less than the size of the pool, unless
    the pool has a single connection. Without a verified caller, as on stdio, it does not
    apply. ``fetch``, ``execute`` and ``vector_search`` have no such limit and no limit on
    the wait for a connection.
    """

    pool: Any = None
    read_only: bool = True
    dsn: str | None = field(default=None, repr=False)
    max_pool_size: int = 5
    statement_timeout_ms: int = 5_000
    max_result_bytes: int = 1_000_000
    identify_caller: bool = False
    role_check: Literal["refuse", "warn", "off"] | None = None
    acquire_timeout_ms: int = 2_000
    max_queries_per_caller: int = 2
    open_failed: bool = field(default=False, init=False, repr=False)
    _logged_warnings: list[str] = field(default_factory=list, init=False, repr=False)
    _owned_pool: bool = field(default=False, init=False, repr=False)
    _users: int = field(default=0, init=False, repr=False)
    _open_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    # Weak, so a caller with no query running or waiting leaves no entry.
    _caller_slots: WeakValueDictionary[str, asyncio.Semaphore] = field(
        default_factory=WeakValueDictionary, init=False, repr=False
    )
    # Calls that asked the pool for a connection and have none yet, oldest first.
    _pending: dict[object, None] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        for name in (
            "max_pool_size",
            "statement_timeout_ms",
            "max_result_bytes",
            "acquire_timeout_ms",
            "max_queries_per_caller",
        ):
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

    @asynccontextmanager
    async def _caller_slot(self, pool: Any, wait_until: float) -> AsyncIterator[None]:
        """Count this query against its verified caller, if the request has one."""
        caller = _Caller.from_http()
        if caller is None:
            yield
            return
        allowed = min(self.max_queries_per_caller, pool.get_max_size() - 1)
        slots = self._caller_slots.setdefault(caller.rate_key, asyncio.Semaphore(max(1, allowed)))
        try:
            async with asyncio.timeout_at(wait_until):
                await slots.acquire()
        except TimeoutError:
            raise CallerBusyError("the caller has too many queries running") from None
        try:
            yield
        finally:
            slots.release()

    def _has_no_place(self, pool: Any, request: object) -> bool:
        """Whether ``request`` waits for a place in ``pool``, rather than for a connect.

        asyncpg does not tell the two apart. It serves requests in order, and a connection
        being opened is not in ``get_size()`` yet, so the oldest pending requests have the
        places that no connection in use takes. Other users of a shared pool count once
        their connection is open.
        """
        in_use = pool.get_size() - pool.get_idle_size()
        return list(self._pending).index(request) >= pool.get_max_size() - in_use

    async def _acquire(self, pool: Any, wait_until: float, deadline: float) -> Any:
        """A connection from ``pool``: a place by ``wait_until``, open by ``deadline``."""
        loop = asyncio.get_running_loop()
        limit = asyncio.timeout_at(deadline)
        request = object()
        busy = False

        def give_up_without_a_place() -> None:
            nonlocal busy
            if not limit.expired() and self._has_no_place(pool, request):
                busy = True
                limit.reschedule(loop.time())

        self._pending[request] = None
        try:
            async with limit:
                timer = loop.call_at(wait_until, give_up_without_a_place)
                try:
                    return await pool.acquire()
                finally:
                    timer.cancel()
        except TimeoutError:
            if not limit.expired():
                raise
            if busy or self._has_no_place(pool, request):
                raise DatabaseBusyError("no database connection was free in time") from None
            import asyncpg

            raise asyncpg.QueryCanceledError(
                "the query reached its time limit before its connection was open"
            ) from None
        finally:
            del self._pending[request]

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        """A pooled connection for a method without a limit on the wait."""
        request = object()
        self._pending[request] = None
        try:
            async with self._require_pool().acquire() as conn:
                del self._pending[request]
                yield conn
        finally:
            self._pending.pop(request, None)

    async def fetch_bounded(self, sql: str, max_rows: int) -> tuple[list[dict[str, Any]], bool]:
        """Run one checked statement and return at most ``max_rows`` rows.

        Always checked by ``validate_single_read`` first, whatever ``read_only`` says. The
        rows come one at a time from a server-side cursor inside a READ ONLY
        transaction, and reading stops after ``max_rows`` rows or once the rows read pass
        ``max_result_bytes``, so a large result is never fetched in full. The second item
        is True when reading stopped at either limit (at the byte limit no further row is
        read, so it can be True when no rows were left). A path or polygon comes back as
        text, and a composite value as a dict.

        Raises ``asyncpg.QueryCanceledError`` when the call is not done after
        ``statement_timeout_ms``, also while a connection is being opened. A call whose turn
        did not come in time raises ``DatabaseBusyError`` when every place in the pool stayed
        taken, or its subclass ``CallerBusyError`` when the caller's other queries did not end.
        """
        if max_rows < 1:
            raise ValueError("max_rows must be at least 1")
        validate_single_read(sql)
        pool = self._require_pool()
        now = asyncio.get_running_loop().time()
        deadline = now + self.statement_timeout_ms / 1000
        wait_until = min(now + self.acquire_timeout_ms / 1000, deadline)
        async with self._caller_slot(pool, wait_until):
            conn = await self._acquire(pool, wait_until, deadline)
            transaction = conn.transaction(readonly=True)
            end_transaction = transaction.rollback
            running = asyncio.timeout_at(deadline)
            try:
                async with running:
                    await transaction.start()
                    result = await self._read(conn, sql, max_rows)
                end_transaction = transaction.commit
                return result
            except TimeoutError:
                if not running.expired():
                    raise
                import asyncpg

                raise asyncpg.QueryCanceledError("the query reached its time limit") from None
            finally:
                await _give_back(pool, conn, end_transaction)

    async def _read(self, conn: Any, sql: str, max_rows: int) -> tuple[list[dict[str, Any]], bool]:
        """The rows and the truncation flag of ``fetch_bounded``, inside its transaction."""
        await conn.execute(f"SET LOCAL statement_timeout = {int(self.statement_timeout_ms)}")
        if self.identify_caller:
            await conn.execute(_set_caller_sql())
        cursor = await conn.cursor(sql)
        rows: list[dict[str, Any]] = []
        size = 0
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

        async with self._connection() as conn:
            rows = await conn.fetch(sql, *args)
            return [dict(row) for row in rows]

    async def execute(self, sql: str, *args: Any) -> str:
        """Execute a non-returning statement (write operations must be explicitly unlocked)."""
        if self.read_only:
            raise PermissionError("Read-only mode: execute() is disabled. Set read_only=False.")
        async with self._connection() as conn:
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
        async with self._connection() as conn:
            rows = await conn.fetch(sql, query_vector, top_k, *params)
            return [dict(row) for row in rows]
