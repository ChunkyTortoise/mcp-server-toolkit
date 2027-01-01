"""Tests for the database_query server factory, tools and error handling."""

import dataclasses
import logging
import sqlite3

import pytest

pytest.importorskip("sqlglot")

from mcp_toolkit.framework.testing import MCPTestClient
from mcp_toolkit.servers.database_query import server as db_server
from mcp_toolkit.servers.database_query.server import DatabaseServerSettings, create_server
from mcp_toolkit.servers.database_query.sql_generator import MockLLMProvider, SQLGenerator

NL_TOOLS = {"query_database", "explain_query"}
BASE_TOOLS = {"run_sql", "list_tables"}


def _llm():
    llm = MockLLMProvider()
    llm.add_response("users", "SELECT COUNT(*) as count FROM users")
    llm.add_response("orders", "SELECT * FROM orders")
    return llm


@pytest.fixture
def configured_server(mock_db):
    return MCPTestClient(create_server(DatabaseServerSettings(), mock_db, llm=_llm()))


@pytest.fixture
def unconfigured_server():
    return MCPTestClient(create_server(DatabaseServerSettings(), None))


class TestFactory:
    def test_module_has_no_global_server_or_configure(self):
        assert not hasattr(db_server, "mcp")
        assert not hasattr(db_server, "configure")
        assert not hasattr(db_server, "DefaultLLMProvider")

    def test_settings_have_no_dialect_knob(self):
        """PostgresClient validates as Postgres, so the server has no other dialect."""
        assert "dialect" not in {f.name for f in dataclasses.fields(DatabaseServerSettings)}

    async def test_nl_tools_only_with_an_explicit_provider(self, mock_db):
        without = await MCPTestClient(create_server(DatabaseServerSettings(), mock_db)).list_tools()
        assert {t["name"] for t in without} == BASE_TOOLS
        with_llm = await MCPTestClient(
            create_server(DatabaseServerSettings(), mock_db, llm=_llm())
        ).list_tools()
        assert {t["name"] for t in with_llm} == BASE_TOOLS | NL_TOOLS

    async def test_servers_do_not_share_state(self, mock_db):
        first = create_server(DatabaseServerSettings(max_rows=1), mock_db)
        second = create_server(DatabaseServerSettings(max_rows=5), None)
        assert first is not second
        result = await MCPTestClient(first).call_tool("run_sql", {"sql": "SELECT * FROM users"})
        assert "Truncated" in result
        refused = await MCPTestClient(second).call_tool_result("run_sql", {"sql": "SELECT 1"})
        assert refused.is_error

    async def test_every_tool_is_read_only_titled_and_credential_free(self, configured_server):
        tools = await configured_server._server.list_tools()
        assert {t.name for t in tools} == BASE_TOOLS | NL_TOOLS
        for tool in tools:
            assert tool.title, tool.name
            assert tool.description, f"Tool {tool.name} missing description"
            assert tool.annotations is not None and tool.annotations.read_only_hint is True
            props = set(tool.input_schema.get("properties", {}))
            for banned in ("token", "api_key", "password", "credential", "bearer"):
                assert not any(banned in p.lower() for p in props), (tool.name, props)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_rows": 0},
            {"max_rows": -1},
            {"max_output_chars": 0},
            {"max_rows": True},
            {"max_cell_chars": 0},
            {"schema_cache_seconds": 0},
        ],
    )
    def test_settings_reject_non_positive_limits(self, kwargs):
        with pytest.raises(ValueError, match="positive integer"):
            DatabaseServerSettings(**kwargs)

    async def test_lifespan_opens_and_closes_the_client(self, mock_db):
        events = []

        async def opened():
            events.append("open")

        async def closed():
            events.append("close")

        mock_db.open = opened
        mock_db.close = closed
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        result = await client.call_tool_result("list_tables", {})
        assert not result.is_error
        assert events == ["open", "close"]


class TestRunSql:
    async def test_select_returns_rows(self, configured_server):
        result = await configured_server.call_tool("run_sql", {"sql": "SELECT * FROM users"})
        assert "| id |" in result and "Alice" in result

    @pytest.mark.parametrize(
        "sql",
        [
            "WITH d AS (DELETE FROM users RETURNING *) SELECT * FROM d",
            "SELECT 1; SELECT 2",
            "DROP TABLE users",
            "",
        ],
    )
    async def test_refusals_are_is_error_without_echoing_sql(self, mock_db, sql):
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        before = list(mock_db.queries)
        result = await client.call_tool_result("run_sql", {"sql": sql})
        assert result.is_error
        assert "refused" in result.content[0].text
        if sql:
            assert sql not in result.content[0].text
        assert mock_db.queries == before

    async def test_row_cap_adds_truncation_note(self, mock_db):
        mock_db.add_table(
            "big_table",
            columns=[{"column_name": "id", "data_type": "integer"}],
            rows=[{"id": i} for i in range(150)],
        )
        client = MCPTestClient(create_server(DatabaseServerSettings(max_rows=10), mock_db))
        result = await client.call_tool("run_sql", {"sql": "SELECT * FROM big_table"})
        assert result.count("\n| ") == 1 + 10  # separator plus ten rows
        assert "Truncated: showing 10 rows" in result

    async def test_output_size_cap(self, mock_db):
        mock_db.add_table(
            "wide",
            columns=[{"column_name": "body", "data_type": "text"}],
            rows=[{"body": "x" * 200} for _ in range(20)],
        )
        settings = DatabaseServerSettings(max_rows=20, max_output_chars=1000)
        client = MCPTestClient(create_server(settings, mock_db))
        result = await client.call_tool("run_sql", {"sql": "SELECT * FROM wide"})
        table = result.split("\n\n*Truncated")[0]
        assert len(table) <= 1000
        assert "Truncated" in result

    async def test_cells_are_escaped_and_null_is_explicit(self, mock_db):
        mock_db.add_table(
            "cells",
            columns=[{"column_name": "a|b", "data_type": "text"}],
            rows=[
                {"a|b": "x|y", "note": "line1\nline2\r\n| SYSTEM |"},
                {"a|b": None, "note": ""},
            ],
        )
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        result = await client.call_tool("run_sql", {"sql": "SELECT * FROM cells"})
        lines = result.splitlines()
        assert lines[0] == "| a\\|b | note |"
        assert lines[2] == "| x\\|y | line1\\nline2\\r\\n\\| SYSTEM \\| |"
        assert lines[3] == "| NULL |  |"
        assert len(lines) == 4

    async def test_one_huge_cell_is_cut_not_the_whole_row(self, mock_db):
        mock_db.add_table(
            "huge",
            columns=[{"column_name": "body", "data_type": "text"}],
            rows=[{"id": 1, "body": "y" * 50_000}, {"id": 2, "body": "short"}],
        )
        settings = DatabaseServerSettings(max_output_chars=2_000, max_cell_chars=100)
        client = MCPTestClient(create_server(settings, mock_db))
        result = await client.call_tool("run_sql", {"sql": "SELECT * FROM huge"})
        assert "| 1 | " + "y" * 100 + "... (+49900 chars) |" in result
        assert "| 2 | short |" in result
        assert "Truncated" not in result

    async def test_wide_header_counts_against_the_size_cap(self, mock_db):
        row = {f"column_{i:04d}": i for i in range(1500)}
        mock_db.add_table("wide_cols", columns=[], rows=[row])
        settings = DatabaseServerSettings(max_output_chars=1_000)
        client = MCPTestClient(create_server(settings, mock_db))
        result = await client.call_tool("run_sql", {"sql": "SELECT * FROM wide_cols"})
        assert len(result) <= 1_000
        assert "column_1499" not in result
        assert "too wide" in result

    async def test_driver_error_is_generic_and_logged_by_class_only(self, mock_db, caplog):
        class QueryCanceledError(Exception):
            pass

        async def fail(sql, max_rows):
            raise QueryCanceledError("canceling statement due to secret-detail-123")

        mock_db.fetch_bounded = fail
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        with caplog.at_level(logging.DEBUG):
            result = await client.call_tool_result("run_sql", {"sql": "SELECT * FROM users"})
        assert result.is_error
        assert "statement timeout" in result.content[0].text
        assert "secret-detail-123" not in result.content[0].text
        assert "secret-detail-123" not in caplog.text
        assert "SELECT * FROM users" not in caplog.text

    async def test_unknown_driver_error_is_query_failed(self, mock_db):
        async def fail(sql, max_rows):
            raise RuntimeError("DB connection lost at 10.0.0.5")

        mock_db.fetch_bounded = fail
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        result = await client.call_tool_result("run_sql", {"sql": "SELECT * FROM users"})
        assert result.is_error
        assert result.content[0].text.endswith("Query failed")

    @pytest.mark.parametrize(
        ("error", "position", "reply"),
        [
            ("PostgresSyntaxError", "17", "Query failed: syntax error (line 2, character 8)"),
            ("UndefinedTableError", "15", "Query failed: no such table (line 2, character 6)"),
            ("UndefinedColumnError", "1", "Query failed: no such column (line 1, character 1)"),
            # No usable position: say only what kind of mistake it was.
            ("DivisionByZeroError", None, "Query failed: division by zero"),
            ("PostgresSyntaxError", "0", "Query failed: syntax error"),
            ("PostgresSyntaxError", "9999", "Query failed: syntax error"),
            ("PostgresSyntaxError", "\u00b2", "Query failed: syntax error"),
            ("PostgresSyntaxError", "secret-detail-123", "Query failed: syntax error"),
            # Not the caller's mistake, so no detail, even with a position.
            ("ConnectionDoesNotExistError", "3", "Query failed"),
        ],
    )
    async def test_sql_mistake_names_its_kind_and_place_only(
        self, mock_db, caplog, error, position, reply
    ):
        driver_error = type(error, (Exception,), {})("secret-detail-123")
        driver_error.position = position
        driver_error.hint = driver_error.detail = "secret-detail-123"

        async def fail(sql, max_rows):
            raise driver_error

        mock_db.fetch_bounded = fail
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        with caplog.at_level(logging.DEBUG):
            result = await client.call_tool_result("run_sql", {"sql": "SELECT 1\nFROM private_t"})
        assert result.is_error
        assert result.content[0].text == f"Error executing tool run_sql: {reply}"
        assert "secret-detail-123" not in caplog.text
        assert "private_t" not in caplog.text

    async def test_no_database_is_error(self, unconfigured_server):
        result = await unconfigured_server.call_tool_result("run_sql", {"sql": "SELECT 1"})
        assert result.is_error
        assert "No database configured" in result.content[0].text


class TestNaturalLanguageTools:
    async def test_query_returns_sql_and_results(self, configured_server, mock_db):
        # mock_db returns the same rows for any SQL, so let SQLite work out the answer.
        users = mock_db._tables["users"]["rows"]
        sqlite = sqlite3.connect(":memory:")
        sqlite.row_factory = sqlite3.Row
        sqlite.execute("CREATE TABLE users (id, name, email, created_at)")
        sqlite.executemany("INSERT INTO users VALUES (:id, :name, :email, :created_at)", users)

        async def run(sql, max_rows):
            return [dict(row) for row in sqlite.execute(sql).fetchmany(max_rows)], False

        mock_db.fetch_bounded = run
        result = await configured_server.call_tool(
            "query_database", {"question": "How many users are there?"}
        )
        assert "```sql" in result and "Results" in result
        assert result.splitlines()[-3:] == ["| count |", "| --- |", f"| {len(users)} |"]

    async def test_explain_returns_sql_and_schema(self, configured_server):
        result = await configured_server.call_tool("explain_query", {"question": "How many users?"})
        assert "Generated SQL" in result and "Schema context" in result
        assert "Estimated rows" not in result  # nothing here counts rows, so claim nothing

    async def test_generated_write_is_refused(self, mock_db):
        llm = MockLLMProvider()
        llm.add_response("drop", "DROP TABLE users")
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db, llm=llm))
        result = await client.call_tool_result("query_database", {"question": "drop it"})
        assert result.is_error
        assert "DROP" not in result.content[0].text

    async def test_provider_failure_is_generic(self, mock_db):
        class Broken:
            async def generate(self, prompt):
                raise RuntimeError("provider key sk-sentinel leaked")

        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db, llm=Broken()))
        result = await client.call_tool_result("explain_query", {"question": "anything"})
        assert result.is_error
        assert "sk-sentinel" not in result.content[0].text


class TestListTables:
    async def test_lists_tables_and_columns(self, configured_server):
        result = await configured_server.call_tool("list_tables", {})
        assert "users" in result and "orders" in result and "id" in result

    async def test_no_db_returns_message(self, unconfigured_server):
        result = await unconfigured_server.call_tool("list_tables", {})
        assert "No tables" in result

    async def test_output_is_capped_at_max_output_chars(self, mock_db):
        for i in range(60):
            mock_db.add_table(
                f"table_{i:02d}",
                columns=[{"column_name": "c", "data_type": "text", "is_nullable": "YES"}],
            )
        settings = DatabaseServerSettings(max_output_chars=1_500)
        client = MCPTestClient(create_server(settings, mock_db))
        result = await client.call_tool("list_tables", {})
        body = result.split("\n\n*Truncated")[0]
        assert len(body) <= 1_500
        assert "table_00" in result and "table_59" not in result
        assert "*Truncated: schema listing cut at 1500 characters.*" in result

    async def test_non_identifier_table_names_are_skipped_not_fatal(self, mock_db):
        mock_db.add_table(
            "bad name; DROP TABLE users",
            columns=[{"column_name": "c", "data_type": "text", "is_nullable": "YES"}],
        )
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        result = await client.call_tool_result("list_tables", {})
        assert not result.is_error
        text = result.content[0].text
        assert "users" in text and "orders" in text
        assert "DROP TABLE" not in text

    async def test_listing_is_read_again_after_its_cache_time(self, mock_db, monkeypatch):
        now = 1000.0
        monkeypatch.setattr(db_server.time, "monotonic", lambda: now)
        settings = DatabaseServerSettings(schema_cache_seconds=30)
        client = MCPTestClient(create_server(settings, mock_db))
        assert "added_later" not in await client.call_tool("list_tables", {})
        queries = len(mock_db.queries)
        mock_db.add_table("added_later", columns=[])
        now += 29
        assert "added_later" not in await client.call_tool("list_tables", {})
        assert len(mock_db.queries) == queries  # still served from the cache
        now += 1
        assert "added_later" in await client.call_tool("list_tables", {})

    async def test_an_expired_listing_is_not_served_when_the_database_fails(
        self, mock_db, monkeypatch
    ):
        now = 1000.0
        monkeypatch.setattr(db_server.time, "monotonic", lambda: now)
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        await client.call_tool("list_tables", {})

        async def fail(query):
            raise RuntimeError("down")

        mock_db.fetch = fail
        now += 3600
        result = await client.call_tool_result("list_tables", {})
        assert result.is_error and result.content[0].text.endswith("Schema unavailable")

    async def test_unreadable_keys_are_reported_and_the_tables_still_listed(self, mock_db, caplog):
        fetch = mock_db.fetch

        async def no_keys(query):
            if "pg_constraint" in query:
                raise RuntimeError("password=hunter2")
            return await fetch(query)

        mock_db.fetch = no_keys
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        text = await client.call_tool("list_tables", {})
        assert "CREATE TABLE public.users" in text
        assert "-- Primary and foreign keys could not be read" in text
        assert "hunter2" not in text + caplog.text

    async def test_schema_failure_is_generic(self, mock_db):
        async def fail(query):
            raise RuntimeError("password=hunter2")

        mock_db.fetch = fail
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db))
        result = await client.call_tool_result("list_tables", {})
        assert result.is_error
        assert "hunter2" not in result.content[0].text


class TestMain:
    def test_http_requires_database_and_auth_settings(self, monkeypatch, capsys):
        for key in (
            "DATABASE_URL",
            "MCP_ISSUER",
            "MCP_RESOURCE_URL",
            "MCP_JWKS_URI",
            "MCP_JWT_SECRET",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
        monkeypatch.setattr("sys.argv", ["mcp-toolkit-db"])
        with pytest.raises(SystemExit):
            db_server.main()
        err = capsys.readouterr().err
        assert "DATABASE_URL" in err and "MCP_ISSUER" in err and "MCP_RESOURCE_URL" in err

    def test_http_requires_exactly_one_key_source(self, monkeypatch, capsys):
        monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
        monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw-sentinel@db.invalid/x")
        monkeypatch.setenv("MCP_ISSUER", "https://idp.example")
        monkeypatch.setenv("MCP_RESOURCE_URL", "http://127.0.0.1:8000/mcp")
        monkeypatch.delenv("MCP_JWKS_URI", raising=False)
        monkeypatch.delenv("MCP_JWT_SECRET", raising=False)
        monkeypatch.setattr("sys.argv", ["mcp-toolkit-db"])
        with pytest.raises(SystemExit):
            db_server.main()
        err = capsys.readouterr().err
        assert "exactly one of MCP_JWKS_URI and MCP_JWT_SECRET" in err
        assert "pw-sentinel" not in err

    def test_public_bind_uses_item5_rules(self, monkeypatch, capsys):
        monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
        monkeypatch.setenv("DATABASE_URL", "postgresql://u@db.invalid/x")
        monkeypatch.setenv("MCP_ISSUER", "https://idp.example")
        monkeypatch.setenv("MCP_RESOURCE_URL", "https://db.example/mcp")
        monkeypatch.setenv("MCP_JWT_SECRET", "s" * 32)
        monkeypatch.setenv("MCP_HOST", "0.0.0.0")
        monkeypatch.delenv("MCP_BIND_PUBLIC", raising=False)
        monkeypatch.setattr("sys.argv", ["mcp-toolkit-db"])
        with pytest.raises(SystemExit):
            db_server.main()
        assert "MCP_BIND_PUBLIC=1" in capsys.readouterr().err

    def test_unknown_transport_exits(self, monkeypatch, capsys):
        monkeypatch.setenv("MCP_TRANSPORT", "sse")
        monkeypatch.setattr("sys.argv", ["mcp-toolkit-db"])
        with pytest.raises(SystemExit):
            db_server.main()
        assert "stdio or streamable-http" in capsys.readouterr().err

    def test_help_uses_the_console_script_name(self, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["anything", "--help"])
        with pytest.raises(SystemExit):
            db_server.main()
        assert capsys.readouterr().out.startswith("usage: mcp-toolkit-db")

    def test_help_says_what_the_command_leaves_out(self, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["mcp-toolkit-db", "--help"])
        with pytest.raises(SystemExit):
            db_server.main()
        text = " ".join(capsys.readouterr().out.split())
        assert "This command has two tools: run_sql and list_tables." in text
        assert "query_database and explain_query" in text and "only from Python code" in text
        assert "stdio has no call limit" in text


class TestMainHappyPaths:
    """main() wiring with EnhancedMCP.run and PostgresClient replaced by recorders."""

    ENV = (
        "MCP_TRANSPORT",
        "DATABASE_URL",
        "MCP_ISSUER",
        "MCP_RESOURCE_URL",
        "MCP_JWKS_URI",
        "MCP_JWT_SECRET",
        "MCP_HOST",
        "MCP_PORT",
        "MCP_BIND_PUBLIC",
        "MCP_ALLOWED_HOSTS",
        "MCP_ALLOWED_ORIGINS",
        "MCP_DB_MAX_ROWS",
        "MCP_DB_MAX_OUTPUT_CHARS",
        "MCP_DB_STATEMENT_TIMEOUT_MS",
        "MCP_DB_MAX_RESULT_BYTES",
        "MCP_DB_MAX_CALLS_PER_MINUTE",
    )

    @pytest.fixture
    def recorded(self, monkeypatch):
        from mcp_toolkit.framework.base_server import EnhancedMCP
        from mcp_toolkit.servers.database_query import postgres_client

        for key in self.ENV:
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr("sys.argv", ["mcp-toolkit-db"])
        calls = {"clients": [], "runs": [], "servers": []}

        class _Client:
            def __init__(self, **kwargs):
                calls["clients"].append(kwargs)
                self.open_failed = False

            async def open(self):
                pass

            async def close(self):
                pass

        real_create = db_server.create_server

        def create(settings, client, llm=None):
            calls["servers"].append((settings, client))
            return real_create(settings, client, llm)

        def run(self, *args, **kwargs):
            calls["runs"].append((args, kwargs))

        monkeypatch.setattr(postgres_client, "PostgresClient", _Client)
        monkeypatch.setattr(db_server, "create_server", create)
        monkeypatch.setattr(EnhancedMCP, "run", run)
        return calls

    def test_stdio_without_database_url_has_no_client(self, recorded):
        db_server.main()
        assert recorded["clients"] == []
        settings, client = recorded["servers"][0]
        assert client is None and settings.http is None
        assert recorded["runs"] == [((), {})]

    @pytest.mark.parametrize("limit", [None, "5"])
    def test_stdio_says_on_stderr_that_it_has_no_call_limit(
        self, recorded, monkeypatch, capsys, limit
    ):
        if limit:
            monkeypatch.setenv("MCP_DB_MAX_CALLS_PER_MINUTE", limit)
        db_server.main()
        out, err = capsys.readouterr()
        assert out == "", "stdout is the MCP channel"
        assert "stdio has no call limit" in err
        assert "MCP_DB_MAX_CALLS_PER_MINUTE" in err

    def test_stdio_with_database_url_builds_a_read_only_client(self, recorded, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql://reader@db.invalid/x")
        monkeypatch.setenv("MCP_DB_MAX_ROWS", "7")
        monkeypatch.setenv("MCP_DB_STATEMENT_TIMEOUT_MS", "1234")
        db_server.main()
        assert recorded["clients"] == [
            {
                "dsn": "postgresql://reader@db.invalid/x",
                "read_only": True,
                "statement_timeout_ms": 1234,
                "max_result_bytes": 1_000_000,
            }
        ]
        settings, _ = recorded["servers"][0]
        assert settings.max_rows == 7 and settings.http is None
        assert recorded["runs"] == [((), {})]

    @pytest.mark.parametrize(
        "key_env, expected",
        [
            ({"MCP_JWKS_URI": "https://idp.example/jwks"}, ("https://idp.example/jwks", None)),
            ({"MCP_JWT_SECRET": "s" * 32}, (None, "s" * 32)),
        ],
    )
    def test_streamable_http_passes_bind_and_key_source(
        self, recorded, monkeypatch, capsys, key_env, expected
    ):
        monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
        monkeypatch.setenv("DATABASE_URL", "postgresql://reader@db.invalid/x")
        monkeypatch.setenv("MCP_ISSUER", "https://idp.example")
        monkeypatch.setenv("MCP_RESOURCE_URL", "http://127.0.0.1:8123/mcp")
        monkeypatch.setenv("MCP_PORT", "8123")
        for key, value in key_env.items():
            monkeypatch.setenv(key, value)
        db_server.main()
        assert "no call limit" not in capsys.readouterr().err
        assert recorded["clients"][0]["read_only"] is True
        assert recorded["clients"][0]["identify_caller"] is True
        settings, _ = recorded["servers"][0]
        assert (settings.jwks_uri, settings.jwt_secret) == expected
        assert settings.http is not None and settings.http.port == 8123
        [(args, kwargs)] = recorded["runs"]
        assert args == ()
        assert kwargs["transport"] == "streamable-http"
        assert kwargs["host"] == "127.0.0.1" and kwargs["port"] == 8123
        assert kwargs["transport_security"] == settings.http.transport_security


class TestSqlCheckingUnavailable:
    """Without sqlglot nothing can be checked: say so, and run nothing."""

    @pytest.fixture(autouse=True)
    def _no_sqlglot(self, monkeypatch):
        import sys

        monkeypatch.setitem(sys.modules, "sqlglot", None)

    async def test_run_sql_reports_unavailable_and_runs_nothing(self, mock_db):
        calls = []

        class Client:
            async def fetch_bounded(self, sql, max_rows):
                calls.append(sql)
                return [], False

        client = MCPTestClient(create_server(DatabaseServerSettings(), Client()))
        result = await client.call_tool_result("run_sql", {"sql": "SELECT 1"})
        assert result.is_error
        assert "SQL checking is unavailable" in result.content[0].text
        assert "refused" not in result.content[0].text
        assert calls == []

    @pytest.mark.parametrize("tool", sorted(NL_TOOLS))
    async def test_generated_sql_reports_unavailable(self, configured_server, tool):
        result = await configured_server.call_tool_result(tool, {"question": "how many users"})
        assert result.is_error
        assert "SQL checking is unavailable" in result.content[0].text


class TestGeneratedSqlMeetsTheRunSqlPolicy:
    """SQL that run_sql refuses is never shown as valid, and SQL it takes is shown as checked."""

    CASES = [
        pytest.param("SELECT 1; SELECT 2", False, id="two-reads"),
        pytest.param("```sql\nSELECT 1; SELECT 2\n```", False, id="fenced-two-reads"),
        pytest.param("EXPLAIN SELECT 1; SELECT 2", False, id="explain-then-read"),
        pytest.param("SELECT 1; DELETE FROM users", False, id="write-after-read"),
        pytest.param("EXPLAIN ANALYZE SELECT 1", False, id="explain-analyze"),
        pytest.param("", False, id="empty"),
        pytest.param("-- no query fits", False, id="comment-only"),
        pytest.param("SELECT id FROM users;", True, id="trailing-semicolon"),
        pytest.param("SELECT id FROM users;;", True, id="two-trailing-semicolons"),
        pytest.param("SELECT 'a; b' AS note", True, id="semicolon-in-a-string"),
        pytest.param("```sql\nSELECT id FROM users;\n```", True, id="fenced-read"),
        pytest.param("WITH t AS (SELECT 1 AS n) SELECT n FROM t", True, id="read-only-cte"),
        pytest.param("EXPLAIN SELECT id FROM users", True, id="explain"),
    ]

    @staticmethod
    async def _call(mock_db, tool, arguments, reply):
        """The tool's result and the statements it sent to be run."""
        ran = []

        async def fetch_bounded(sql, max_rows):
            ran.append(sql)
            return [{"n": 1}], False

        mock_db.fetch_bounded = fetch_bounded
        llm = MockLLMProvider({"question": reply})
        client = MCPTestClient(create_server(DatabaseServerSettings(), mock_db, llm=llm))
        return await client.call_tool_result(tool, arguments), ran

    @pytest.mark.parametrize(("reply", "allowed"), CASES)
    async def test_show_sql_and_run_sql_give_the_same_verdict(self, mock_db, reply, allowed):
        sql = SQLGenerator.clean_sql(reply)
        run, ran = await self._call(mock_db, "run_sql", {"sql": sql}, reply)
        assert ran == ([sql] if allowed else [])
        shown, ran = await self._call(mock_db, "explain_query", {"question": "a question"}, reply)
        assert ran == []
        assert all("information_schema" in query for query in mock_db.queries)
        assert (not run.is_error, not shown.is_error) == (allowed, allowed)
        text = shown.content[0].text
        if allowed:
            assert f"```sql\n{sql}\n```" in text
        else:
            assert text.endswith("Generated SQL was refused by the read-only policy")

    async def test_without_sqlglot_neither_tool_gives_a_verdict(self, mock_db, monkeypatch):
        import sys

        monkeypatch.setitem(sys.modules, "sqlglot", None)
        reply = "SELECT 1; SELECT 2"
        for tool, arguments in (
            ("run_sql", {"sql": reply}),
            ("explain_query", {"question": "a question"}),
        ):
            result, ran = await self._call(mock_db, tool, arguments, reply)
            assert result.is_error and ran == []
            assert "SQL checking is unavailable" in result.content[0].text
            assert "refused" not in result.content[0].text


class _OneRow:
    """A database client that answers every query with one row."""

    def __init__(self):
        self.queries = 0

    async def fetch(self, query, /):
        return []

    async def fetch_bounded(self, query, max_rows, /):
        self.queries += 1
        return [{"one": 1}], False


class TestRunSqlRateLimit:
    """``run_sql`` is limited per verified caller over HTTP, and unlimited on stdio."""

    async def test_http_callers_are_limited_separately(self):
        import secrets
        import time

        import httpx
        import jwt

        from mcp_toolkit.framework.http_auth import resolve_http_server_settings
        from mcp_toolkit.gateway.app import http_options

        secret = secrets.token_hex(32)
        issuer, resource = "https://idp.example", "http://127.0.0.1:8000/mcp"
        http = resolve_http_server_settings({"MCP_ISSUER": issuer, "MCP_RESOURCE_URL": resource})
        settings = db_server.DatabaseServerSettings(
            http=http, jwt_secret=secret, max_calls_per_minute=2
        )
        db = _OneRow()
        app = db_server.create_server(settings, db).streamable_http_app(**http_options(http))
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8000"
            ) as client:

                async def refusals(subject: str, calls: int) -> list[bool]:
                    claims = {
                        "sub": subject,
                        "iss": issuer,
                        "aud": resource,
                        "exp": time.time() + 300,
                        "scope": "db:read",
                    }
                    headers = {
                        "Accept": "application/json, text/event-stream",
                        "Authorization": "Bearer " + jwt.encode(claims, secret, algorithm="HS256"),
                    }

                    async def rpc(method, params, **extra):
                        body = {"jsonrpc": "2.0", "method": method, "params": params, **extra}
                        return await client.post("/mcp", headers=headers, json=body)

                    opened = await rpc(
                        "initialize",
                        {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "t", "version": "1"},
                        },
                        id=0,
                    )
                    headers["mcp-session-id"] = opened.headers["mcp-session-id"]
                    headers["mcp-protocol-version"] = "2025-11-25"
                    await rpc("notifications/initialized", {})
                    results = []
                    for i in range(calls):
                        arguments = {"name": "run_sql", "arguments": {"sql": "SELECT 1 AS one"}}
                        answer = await rpc("tools/call", arguments, id=i + 1)
                        results.append(answer.json()["result"]["isError"])
                    return results

                assert await refusals("a@example.test", 3) == [False, False, True]
                assert await refusals("b@example.test", 1) == [False]
        assert db.queries == 3, "the refused call reached the database"

    @pytest.mark.parametrize("tool", ["query_database", "explain_query"])
    async def test_http_limit_covers_the_tools_that_call_a_model(self, tool):
        """Each of these calls costs a model request, so a refusal must come before it."""
        from mcp.server.auth.middleware.auth_context import auth_context_var
        from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
        from mcp.server.auth.provider import AccessToken
        from mcp.server.mcpserver.exceptions import ToolError

        from mcp_toolkit.framework.http_auth import resolve_http_server_settings

        http = resolve_http_server_settings(
            {"MCP_ISSUER": "https://idp.example", "MCP_RESOURCE_URL": "http://127.0.0.1:8000/mcp"}
        )
        settings = DatabaseServerSettings(http=http, jwt_secret="s" * 32, max_calls_per_minute=2)
        llm = MockLLMProvider()
        client = MCPTestClient(create_server(settings, _OneRow(), llm=llm))

        async def calls(subject: str, count: int) -> list[str]:
            access = AccessToken(token="t", client_id=subject, subject=subject, scopes=["db:read"])
            reset = auth_context_var.set(AuthenticatedUser(access))
            outcomes = []
            try:
                for _ in range(count):
                    try:
                        await client.call_tool(tool, {"question": "how many?"})
                        outcomes.append("ok")
                    except ToolError as exc:
                        outcomes.append("limited" if "Rate limited" in str(exc) else str(exc))
            finally:
                auth_context_var.reset(reset)
            return outcomes

        assert await calls("a", 3) == ["ok", "ok", "limited"]
        assert await calls("b", 1) == ["ok"]
        assert llm.call_count == 3, "the refused call reached the model"

    async def test_stdio_is_unlimited(self):
        db = _OneRow()
        server = db_server.create_server(db_server.DatabaseServerSettings(max_calls_per_minute=1), db)
        for _ in range(5):
            assert "| 1 |" in await MCPTestClient(server).call_tool("run_sql", {"sql": "SELECT 1"})

    def test_the_default_is_60_and_must_be_positive(self):
        assert db_server.DatabaseServerSettings().max_calls_per_minute == 60
        with pytest.raises(ValueError, match="max_calls_per_minute"):
            db_server.DatabaseServerSettings(max_calls_per_minute=0)

    @pytest.mark.parametrize("value", ["0", "-1", "many"])
    def test_a_bad_setting_exits_with_its_name(self, monkeypatch, capsys, value):
        monkeypatch.setattr("sys.argv", ["mcp-toolkit-db"])
        monkeypatch.setenv("MCP_DB_MAX_CALLS_PER_MINUTE", value)
        with pytest.raises(SystemExit) as exit_info:
            db_server.main()
        assert exit_info.value.code == 2
        assert "MCP_DB_MAX_CALLS_PER_MINUTE" in capsys.readouterr().err


def test_deployment_table_matches_the_defaults():
    """docs/DEPLOYMENT.md lists every MCP_DB_* setting that main() reads, with its default."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    table = re.findall(
        r"^\| `(MCP_DB_\w+)` \| (\d+) \|", (root / "docs/DEPLOYMENT.md").read_text(), re.M
    )
    source = Path(db_server.__file__).read_text()
    code = re.findall(r'_positive_env\("(MCP_DB_\w+)", ([\d_]+)\)', source)
    assert len(code) == 5
    assert dict(table) == {name: value.replace("_", "") for name, value in code}


def test_deployment_names_the_schema_cache_default():
    from pathlib import Path

    seconds = DatabaseServerSettings().schema_cache_seconds
    text = (Path(__file__).resolve().parents[2] / "docs/DEPLOYMENT.md").read_text()
    assert f"up to {seconds} seconds old (`schema_cache_seconds`" in text


def test_new_settings_come_last_so_positional_callers_keep_working():
    import dataclasses

    names = [field.name for field in dataclasses.fields(DatabaseServerSettings)]
    assert names[3:6] == ["http", "jwks_uri", "jwt_secret"]


class TestOutputLimitCoversTheWholeReply:
    """max_output_chars is a promise about the reply, notices and headings included."""

    @staticmethod
    def _client(mock_db, limit: int) -> MCPTestClient:
        for i in range(60):
            mock_db.add_table(
                f"table_{i:02d}",
                columns=[{"column_name": "body", "data_type": "text", "is_nullable": "YES"}],
                rows=[{"body": f"{i}-" + "x" * 40} for _ in range(20)],
            )
        settings = DatabaseServerSettings(max_rows=20, max_output_chars=limit)
        return MCPTestClient(create_server(settings, mock_db, llm=MockLLMProvider({"table_01": "SELECT * FROM table_01"})))

    @pytest.mark.parametrize("limit", [1, 20, 60, 100, 150, 300, 700, 1_000, 1_001])
    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("run_sql", {"sql": "SELECT * FROM table_01"}),
            ("list_tables", {}),
        ],
    )
    async def test_reply_is_never_longer_than_the_limit(self, mock_db, tool, arguments, limit):
        reply = await self._client(mock_db, limit).call_tool(tool, arguments)
        assert 0 < len(reply) <= limit

    @pytest.mark.parametrize("limit", [1, 20, 60, 100, 150, 180, 200, 300, 700, 1_000, 1_001])
    @pytest.mark.parametrize("tool", ["query_database", "explain_query"])
    async def test_generated_sql_is_shown_whole_or_the_call_fails(self, mock_db, tool, limit):
        client = self._client(mock_db, limit)
        result = await client.call_tool_result(tool, {"question": "show table_01"})
        reply = result.content[0].text
        if limit < 180:
            assert result.is_error and "too long to show" in reply
            assert "table_01" not in reply
        else:
            assert not result.is_error
            assert "```sql\nSELECT * FROM table_01\n```" in reply
            assert 0 < len(reply) <= limit

    async def test_sql_too_long_to_show_is_not_run(self, mock_db):
        ran = []

        async def fetch_bounded(sql, max_rows):
            ran.append(sql)
            return [], False

        client = self._client(mock_db, 150)
        mock_db.fetch_bounded = fetch_bounded
        result = await client.call_tool_result("query_database", {"question": "show table_01"})
        assert result.is_error
        assert ran == []

    async def test_a_cut_reply_still_says_it_was_cut(self, mock_db):
        client = self._client(mock_db, 700)
        rows = await client.call_tool("run_sql", {"sql": "SELECT * FROM table_01"})
        tables = await client.call_tool("list_tables", {})
        assert rows.endswith("(limits: 20 rows, 700 characters).*")
        assert rows.count("1-xxx") == int(rows.split("showing ")[1].split()[0]) > 0
        assert tables.endswith("*Truncated: schema listing cut at 700 characters.*")
