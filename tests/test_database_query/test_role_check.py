"""The database role check, with a fake connection.

The cases against a real Postgres are in test_postgres_client.py and test_database_http.py.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets

import pytest

from mcp_toolkit.servers.database_query import server as db_server
from mcp_toolkit.servers.database_query.postgres_client import PostgresClient
from mcp_toolkit.servers.database_query.role_check import DatabaseRoleError

pytest.importorskip("asyncpg")

SENTINEL = secrets.token_hex(16)
DSN = "postgresql://db.invalid/x?user=reader&password=" + SENTINEL


def _role(name="reader", **changes):
    row = {
        "name": name,
        "connected": name == "reader",
        "can_become": True,
        "superuser": False,
        "bypassrls": False,
    }
    return {**row, **changes}


def _session(**changes):
    return {"read_only": "on", "writable": None, "owned_policy_table": None, **changes}


class _Conn:
    """Answers the role query and then the session query."""

    def __init__(self, roles, session):
        self.answers = [roles, session]

    async def fetch(self, sql):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class _Pool:
    def __init__(self, roles=None, session=None):
        self.roles = [_role()] if roles is None else roles
        self.session = [_session()] if session is None else session
        self.terminated = False
        self.checks = 0

    def acquire(self):
        self.checks += 1
        conn = _Conn(self.roles, self.session)

        class _Acquire:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return None

        return _Acquire()

    def terminate(self):
        self.terminated = True

    async def close(self):
        pass


@pytest.fixture
def pools(monkeypatch):
    """Set what each asyncpg.create_pool call gives: a pool, or an exception to raise."""
    import asyncpg

    def use(*results):
        left = list(results)

        async def create_pool(**_):
            result = left.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(asyncpg, "create_pool", create_pool)

    return use


REFUSED = [
    pytest.param([_role(superuser=True)], "role is a superuser", id="superuser"),
    pytest.param([_role(bypassrls=True)], "role has BYPASSRLS", id="bypassrls"),
    pytest.param([_role(), _role("a", superuser=True)], "'a', which is a superuser", id="to-super"),
    pytest.param([_role(), _role("b", bypassrls=True)], "'b', which has BYPASSRLS", id="to-bypass"),
    *(
        pytest.param([_role(), _role(name, can_become=False)], name, id=name)
        for name in (
            "pg_execute_server_program",
            "pg_read_server_files",
            "pg_write_server_files",
        )
    ),
]


@pytest.mark.parametrize("roles, message", REFUSED)
async def test_refuse_mode_does_not_open(pools, roles, message):
    pool = _Pool(roles)
    pools(pool)
    client = PostgresClient(dsn=DSN, role_check="refuse")
    with pytest.raises(DatabaseRoleError, match=message) as caught:
        await client.open()
    text = str(caught.value)
    assert "\n" not in text and SENTINEL not in text and "db.invalid" not in text
    assert pool.terminated and client.pool is None


@pytest.mark.parametrize("roles, message", REFUSED)
async def test_the_default_logs_the_same_findings_and_opens(pools, caplog, roles, message):
    pool = _Pool(roles)
    pools(pool)
    client = PostgresClient(dsn=DSN)
    await client.open()
    assert client.pool is pool and not pool.terminated
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert re.search(message, record.getMessage())


async def test_every_reason_is_named(pools):
    pools(_Pool([_role(bypassrls=True), _role("pg_read_server_files")]))
    with pytest.raises(DatabaseRoleError, match="has BYPASSRLS.*pg_read_server_files"):
        await PostgresClient(dsn=DSN, role_check="refuse").open()


async def test_a_role_name_cannot_break_the_line(pools):
    pools(_Pool([_role(), _role("a\nb", superuser=True)]))
    with pytest.raises(DatabaseRoleError) as caught:
        await PostgresClient(dsn=DSN, role_check="refuse").open()
    assert "\n" not in str(caught.value)


@pytest.mark.parametrize(
    "roles, session, message",
    [
        ([_role()], _session(read_only="off"), "default_transaction_read_only is off"),
        ([_role()], _session(writable="public.t"), "write privilege on a table ('public.t')"),
        ([_role()], _session(owned_policy_table="public.t"), "FORCE ROW LEVEL SECURITY"),
        *(
            ([_role(), _role(name)], _session(), name)
            for name in (
                "pg_read_all_data",
                "pg_write_all_data",
                "pg_read_all_stats",
                "pg_monitor",
                "pg_signal_backend",
            )
        ),
    ],
)
async def test_lesser_findings_only_warn(pools, caplog, roles, session, message):
    pools(_Pool(roles, [session]))
    client = PostgresClient(dsn=DSN, role_check="refuse")
    await client.open()
    assert client.pool is not None
    [record] = caplog.records
    assert record.levelno == logging.WARNING and message in record.getMessage()


async def test_a_plain_reader_opens_without_a_word(pools, caplog):
    # A membership it cannot SET ROLE to does not pass on the attribute.
    pools(_Pool([_role(), _role("group"), _role("b", bypassrls=True, can_become=False)]))
    await PostgresClient(dsn=DSN, role_check="refuse").open()
    assert caplog.records == []


BROKEN = [
    pytest.param([], [_session()], id="no-roles"),
    pytest.param(None.__class__, [_session()], id="not-rows"),
    pytest.param([_role("other")], [_session()], id="connected-role-missing"),
    pytest.param([_role(), _role()], [_session()], id="connected-role-twice"),
    pytest.param([{"name": "reader"}], [_session()], id="missing-columns"),
    pytest.param([_role(superuser=None)], [_session()], id="null-superuser"),
    pytest.param([_role(bypassrls="f")], [_session()], id="text-bypassrls"),
    pytest.param([_role(can_become=None)], [_session()], id="null-can-become"),
    pytest.param([_role(name=None, connected=True)], [_session()], id="null-name"),
    pytest.param([None], [_session()], id="not-a-row"),
    pytest.param([_role()], [], id="no-session-row"),
    pytest.param([_role()], [{}], id="empty-session-row"),
    pytest.param([_role()], [_session(read_only=None)], id="null-read-only"),
    pytest.param([_role()], [_session(read_only="maybe")], id="odd-read-only"),
    pytest.param([_role()], [_session(writable=True)], id="writable-not-text"),
    pytest.param(OSError(SENTINEL), [_session()], id="role-query-fails"),
    pytest.param([_role()], TimeoutError(SENTINEL), id="session-query-fails"),
]


@pytest.mark.parametrize("roles, session", BROKEN)
async def test_a_check_that_cannot_be_read_is_a_refusal(pools, roles, session):
    pool = _Pool(roles, session)
    pools(pool)
    with pytest.raises(DatabaseRoleError, match="could not be checked") as caught:
        await PostgresClient(dsn=DSN, role_check="refuse").open()
    assert SENTINEL not in str(caught.value)
    assert caught.value.__context__ is None, "a traceback must not show the driver's text"
    assert pool.terminated


@pytest.mark.parametrize("roles, session", BROKEN)
async def test_the_default_says_that_the_check_failed(pools, caplog, roles, session):
    pools(_Pool(roles, session))
    await PostgresClient(dsn=DSN).open()
    [record] = caplog.records
    assert "could not be checked" in record.getMessage()
    assert SENTINEL not in caplog.text


async def test_a_refused_client_has_no_pool_and_checks_again(pools):
    good = _Pool()
    pools(_Pool([_role(superuser=True)]), good)
    client = PostgresClient(dsn=DSN, role_check="refuse")
    with pytest.raises(DatabaseRoleError):
        await client.open()
    assert client.open_failed
    with pytest.raises(RuntimeError, match="no pool"):
        await client.fetch("SELECT 1")
    await client.open()
    await client.open()
    assert client.pool is good and good.checks == 1 and not client.open_failed


async def test_a_cancelled_check_leaves_no_pool(pools):
    pool = _Pool()

    class _Hangs:
        async def __aenter__(self):
            await asyncio.sleep(60)

        async def __aexit__(self, *exc):
            return None

    pool.acquire = _Hangs
    pools(pool)
    client = PostgresClient(dsn=DSN, role_check="refuse")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(client.open(), 0.05)
    assert pool.terminated and client.pool is None and client.open_failed


async def test_a_pool_from_the_caller_is_checked_only_when_asked(caplog):
    pool = _Pool([_role(superuser=True)])
    await PostgresClient(pool=pool).open()
    assert pool.checks == 0 and caplog.records == []
    client = PostgresClient(pool=pool, role_check="refuse")
    with pytest.raises(DatabaseRoleError, match="superuser"):
        await client.open()
    assert client.pool is pool and not pool.terminated, "the caller owns this pool"


async def test_off_checks_nothing(pools, caplog):
    pool = _Pool([_role(superuser=True)])
    pools(pool)
    await PostgresClient(dsn=DSN, role_check="off").open()
    assert pool.checks == 0 and caplog.records == []


async def test_the_same_warnings_are_logged_once(pools, caplog):
    """mcp-toolkit-db opens the client twice: before it serves, and to serve."""
    both = [_Pool(session=[_session(read_only="off")]) for _ in range(2)]
    pools(*both)
    client = PostgresClient(dsn=DSN, role_check="refuse")
    for _ in both:
        await client.open()
        await client.close()
    assert [pool.checks for pool in both] == [1, 1]
    assert len(caplog.records) == 1


@pytest.mark.parametrize("value", ["", "Refuse", True, "strict"])
def test_an_unknown_mode_is_an_error(value):
    with pytest.raises(ValueError, match="role_check"):
        PostgresClient(role_check=value)


class TestMain:
    """What ``mcp-toolkit-db`` over HTTP does with a refusal."""

    @pytest.fixture
    def runs(self, monkeypatch):
        from mcp_toolkit.framework.base_server import EnhancedMCP

        calls = []
        monkeypatch.setattr(EnhancedMCP, "run", lambda self, **kwargs: calls.append(kwargs))
        monkeypatch.setattr("sys.argv", ["mcp-toolkit-db"])
        monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
        monkeypatch.setenv("DATABASE_URL", DSN)
        monkeypatch.setenv("MCP_ISSUER", "https://idp.example")
        monkeypatch.setenv("MCP_RESOURCE_URL", "http://127.0.0.1:8000/mcp")
        monkeypatch.setenv("MCP_JWKS_URI", "https://idp.example/jwks")
        for name in ("MCP_JWT_SECRET", "MCP_HOST", "MCP_PORT", "MCP_BIND_PUBLIC"):
            monkeypatch.delenv(name, raising=False)
        return calls

    @pytest.mark.parametrize(
        "result, message",
        [
            (_Pool([_role(superuser=True)]), "the database role is a superuser"),
            (_Pool([]), "could not be checked"),
            (OSError(DSN), "cannot open the database (OSError)"),
        ],
        ids=["superuser", "check-fails", "no-database"],
    )
    def test_it_exits_with_one_line_and_does_not_serve(self, runs, pools, capsys, result, message):
        pools(result)
        with pytest.raises(SystemExit) as caught:
            db_server.main()
        text = caught.value.code
        assert isinstance(text, str) and message in text and "\n" not in text
        assert SENTINEL not in text and "db.invalid" not in text
        assert capsys.readouterr() == ("", "")
        assert runs == []

    def test_a_good_role_is_served(self, runs, pools):
        pools(_Pool())
        db_server.main()
        assert [run["transport"] for run in runs] == ["streamable-http"]

    def test_a_refusal_when_the_server_opens_its_pool_exits_non_zero(
        self, runs, pools, monkeypatch
    ):
        """uvicorn returns normally after a failed startup, so main() has to say so."""
        from mcp_toolkit.framework.base_server import EnhancedMCP

        pools(_Pool(), _Pool([_role(bypassrls=True)]))
        clients = []
        create = db_server.create_server

        def recording_create(settings, client):
            clients.append(client)
            return create(settings, client)

        def failed_startup(self, **_):
            with pytest.raises(DatabaseRoleError):
                asyncio.run(clients[0].open())

        monkeypatch.setattr(db_server, "create_server", recording_create)
        monkeypatch.setattr(EnhancedMCP, "run", failed_startup)
        with pytest.raises(SystemExit) as caught:
            db_server.main()
        assert "cannot open the database" in str(caught.value.code)
