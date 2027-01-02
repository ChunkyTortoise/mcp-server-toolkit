"""One read-only validator on every path: same verdict from fetch, SQLGenerator and the helper."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import pytest

sqlglot = pytest.importorskip("sqlglot")

from mcp_toolkit.servers.database_query import postgres_client, schema_inspector, sql_safety
from mcp_toolkit.servers.database_query.postgres_client import PostgresClient
from mcp_toolkit.servers.database_query.sql_generator import MockLLMProvider, SQLGenerator
from mcp_toolkit.servers.database_query.sql_safety import (
    _DENIED_FUNCTIONS,
    _SESSION_SQL_NAMES,
    validate_identifier,
    validate_read_only,
)
from tests.test_database_query.test_postgres_client import ALLOWED_SQL, HOSTILE_SQL


class FakeConn:
    def __init__(self, log: list[tuple[str, tuple[Any, ...]]]) -> None:
        self._log = log

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self._log.append((sql, args))
        return []


class FakePool:
    """Records every statement that reaches the connection."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def acquire(self) -> "FakePool":
        return self

    async def __aenter__(self) -> FakeConn:
        return FakeConn(self.executed)

    async def __aexit__(self, *exc: object) -> None:
        return None


async def _fetch_verdict(sql: str) -> bool:
    pool = FakePool()
    try:
        await PostgresClient(pool=pool, read_only=True).fetch(sql)
    except ValueError:
        assert pool.executed == []
        return False
    assert len(pool.executed) == 1
    return True


@pytest.mark.parametrize("sql", HOSTILE_SQL + ALLOWED_SQL)
async def test_fetch_and_sql_generator_agree(sql):
    generator_verdict, _ = SQLGenerator(llm=MockLLMProvider()).validate(sql)
    assert generator_verdict == await _fetch_verdict(sql)


@pytest.mark.parametrize("sql", HOSTILE_SQL)
def test_hostile_rejected_by_sql_generator(sql):
    is_valid, error = SQLGenerator(llm=MockLLMProvider()).validate(sql)
    assert not is_valid
    assert error


@pytest.mark.parametrize("sql", ALLOWED_SQL)
def test_allowed_returns_checked_string_unchanged(sql):
    assert SQLGenerator(llm=MockLLMProvider()).validate(sql) == (True, sql)


def test_pgvector_operator_survives_validation():
    sql = "SELECT id FROM docs ORDER BY embedding <=> '[1,2,3]'::vector LIMIT 5"
    assert SQLGenerator(llm=MockLLMProvider()).validate(sql) == (True, sql)


def test_sql_generator_accepts_explain_without_analyze():
    assert SQLGenerator(llm=MockLLMProvider()).validate("EXPLAIN SELECT 1")[0] is True
    assert SQLGenerator(llm=MockLLMProvider()).validate("EXPLAIN ANALYZE SELECT 1")[0] is False


def test_legacy_aliases_point_at_shared_functions():
    assert postgres_client._validate_read_only is validate_read_only
    assert schema_inspector._validate_identifier is validate_identifier


# Functions the denylist must reject through both validators, called plainly and schema-qualified.
@pytest.mark.parametrize(
    "call",
    [
        "pg_write_file('/tmp/x', 'd')",
        "lo_get(1)",
        "lo_from_bytea(0, 'x')",
        "pg_read_binary_file('/etc/passwd')",
        "pg_read_file('/etc/passwd')",
        "lo_import('/etc/passwd')",
        "lo_export(1, '/tmp/x')",
        "lo_open(1, 262144)",
        "loread(0, 10)",
        "lowrite(0, 'x')",
        "pg_ls_logdir()",
        "pg_logical_slot_get_changes('s', NULL, NULL)",
        "dblink_connect_u('host=x')",
        "pg_notify('c', 'p')",
        "database_to_xml(true, true, '')",
        "ts_stat('SELECT pg_sleep(10)')",
        "ts_stat('SELECT v FROM t', 'ab')",
        "ts_rewrite('a'::tsquery, 'SELECT pg_sleep(10)')",
    ],
)
def test_denied_function_rejected_by_both_validators(call):
    for sql in (f"SELECT {call}", f"SELECT pg_catalog.{call}"):
        with pytest.raises(ValueError, match="Read-only mode"):
            validate_read_only(sql)
        assert SQLGenerator(llm=MockLLMProvider()).validate(sql)[0] is False


def test_every_denied_function_is_rejected_and_lowercase():
    for name in sorted(_DENIED_FUNCTIONS):
        assert name == name.lower()
        with pytest.raises(ValueError, match="Read-only mode"):
            validate_read_only(f"SELECT {name}()")
        assert SQLGenerator(llm=MockLLMProvider()).validate(f"SELECT {name}()")[0] is False


@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN SELECT 'LOG-SENTINEL-7f3a' AS secret",
        'VACUUM "LOG-SENTINEL-7f3a"',
        "SELEC 'LOG-SENTINEL-7f3a' FRM ((",
    ],
)
def test_validation_never_logs_caller_sql(sql, caplog):
    """sqlglot logs the whole statement when it falls back to a Command; drop it."""
    import logging

    caplog.set_level(logging.DEBUG)
    for validate in (validate_read_only, sql_safety.validate_single_read):
        try:
            validate(sql)
        except Exception as exc:
            assert type(exc).__name__ in {"ValueError", "ParseError"}
    assert "LOG-SENTINEL-7f3a" not in caplog.text


def test_sqlglot_logs_outside_validation_still_reach_handlers(caplog):
    """The filter is scoped to validation, not a global mute of sqlglot."""
    import logging

    caplog.set_level(logging.WARNING)
    logging.getLogger("sqlglot").warning("outside-validation")
    assert "outside-validation" in caplog.text


def test_function_not_on_denylist_passes_the_validator():
    """The list is fixed: only EXECUTE revoked from PUBLIC keeps others from the role."""
    assert sql_safety._DENIED_FUNCTIONS.isdisjoint({"leak"})
    validate_read_only("SELECT leak()")


def test_every_page_that_says_to_revoke_execute_names_public():
    """A revoke from the role alone reports success and changes nothing: PUBLIC holds the right."""
    root = Path(__file__).resolve().parents[2]
    files = [root / "README.md"]
    for folder, kind in [("docs", "*.md"), ("examples", "*"), ("mcp_toolkit", "*.py")]:
        files += [f for f in (root / folder).rglob(kind) if f.suffix in {".md", ".py", ".sql"}]
    advice = []
    for file in files:
        text = re.sub(r"\s+(#|--)?\s*", " ", file.read_text(encoding="utf-8"))
        # A full stop ends a sentence; the dots of "REVOKE EXECUTE ... FROM" do not.
        for sentence in re.split(r"(?<!\.)\.\s", text):
            if re.search(r"\bEXECUTE\b", sentence) and re.search("revok|function", sentence, re.I):
                advice.append((str(file.relative_to(root)), sentence[-300:], "PUBLIC" in sentence))
    assert "README.md" in {file for file, _, _ in advice}
    assert not [(file, sentence) for file, sentence, named in advice if not named]


# ---------------------------------------------------------------------------
# vector_search
# ---------------------------------------------------------------------------


async def _search(**kwargs: Any) -> FakePool:
    pool = FakePool()
    base: dict[str, Any] = {
        "table": "docs",
        "embedding_column": "embedding",
        "query_vector": [0.1, 0.2],
    }
    await PostgresClient(pool=pool).vector_search(**{**base, **kwargs})
    return pool


async def test_vector_search_quotes_identifiers_and_numbers_placeholders_from_3():
    pool = await _search(top_k=3, filters={"tenant": "a", "kind": "faq"})
    ((sql, args),) = pool.executed
    assert sql == (
        'SELECT *, 1 - ("embedding" <=> $1::vector) AS similarity FROM "docs" '
        'WHERE "tenant" = $3 AND "kind" = $4 ORDER BY similarity DESC LIMIT $2'
    )
    assert args == ([0.1, 0.2], 3, "a", "faq")


@pytest.mark.parametrize("filters", [None, {}])
async def test_vector_search_without_filters_has_no_where(filters):
    pool = await _search(filters=filters)
    ((sql, args),) = pool.executed
    assert "WHERE" not in sql
    assert args == ([0.1, 0.2], 5)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"table": "docs; DROP TABLE users"},
        {"table": 'docs" UNION SELECT 1 --'},
        {"table": ""},
        {"embedding_column": "embedding) FROM users; DELETE FROM users --"},
        {"embedding_column": 'e"'},
        {"filters": {"a = 1 OR 1=1 --": "x"}},
        {"filters": {'a"': "x"}},
        {"filters": {"ok": 1, "bad key": 2}},
    ],
)
async def test_vector_search_rejects_malicious_identifiers_without_executing(kwargs):
    pool = FakePool()
    base: dict[str, Any] = {"table": "docs", "embedding_column": "embedding", "query_vector": [0.1]}
    with pytest.raises(ValueError, match="Invalid"):
        await PostgresClient(pool=pool).vector_search(**{**base, **kwargs})
    assert pool.executed == []


async def test_vector_search_filter_value_is_bound_not_interpolated():
    pool = await _search(filters={"tenant": "x'; DROP TABLE users; --"})
    ((sql, args),) = pool.executed
    assert "DROP" not in sql
    assert args[2] == "x'; DROP TABLE users; --"


# ---------------------------------------------------------------------------
# Unicode-escaped identifiers: U&"pg\005fsleep" is pg_sleep to Postgres
# ---------------------------------------------------------------------------


def _escaped(name: str) -> str:
    return f'U&"\\{ord(name[0]):04x}{name[1:]}"'


def test_unicode_escaped_denied_functions_are_refused():
    for name in sorted(_DENIED_FUNCTIONS):
        for sql in (f"SELECT {_escaped(name)}()", f"SELECT pg_catalog.{_escaped(name)}()"):
            for validate in (validate_read_only, sql_safety.validate_single_read):
                with pytest.raises(ValueError, match="Unicode-escaped identifier"):
                    validate(sql)


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT u&"pg\\005fsleep"(1)',
        "SELECT U&\"pg!005fsleep\" UESCAPE '!' (1)",
        'EXPLAIN SELECT U&"pg\\005fsleep"(1)',
        'EXPLAIN (COSTS OFF) SELECT U&"pg\\005fsleep"(1)',
        "SELECT 'caf\u00e9 \U0001f600',\r\n\tU&\"pg\\005fsleep\"(1)",
        "SELECT 'a\\', U&\"pg\\005fsleep\"(1) --'",
        'SELECT 1 --\r, U&"pg\\005fsleep"(1)',
        "SELECT 'a'U&\"pg\\005fsleep\"",
        'SELECT 1 /* /* */ */, U&"pg\\005fsleep"(1)',
        'WITH t AS (SELECT U&"pg\\005fsleep"(1)) SELECT * FROM t',
        'SELECT * FROM U&"forbidden\\005fsecrets"',
    ],
)
def test_unicode_escaped_identifier_forms_are_refused(sql):
    with pytest.raises(ValueError, match="Unicode-escaped identifier"):
        validate_read_only(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'U&\"x\"'",
        'SELECT 1 /* U&"x" */',
        'SELECT $$U&"x"$$',
        "SELECT U&'d\\0061t'",
        'SELECT u & "mask" FROM flags',
        'SELECT "u"&"mask" FROM flags',
        'SELECT menu&"mask" FROM flags',
    ],
)
def test_unicode_lookalikes_stay_allowed(sql):
    validate_read_only(sql)


# ---------------------------------------------------------------------------
# Statement text that sqlglot keeps as one string token
# ---------------------------------------------------------------------------


def _command_words():
    tokenizer = sqlglot.Dialect.get_or_raise("postgres").tokenizer_class
    return sorted(w for w, kind in tokenizer.KEYWORDS.items() if kind in tokenizer.COMMANDS)


@pytest.mark.parametrize("word", _command_words())
@pytest.mark.parametrize(
    "form",
    [
        "SELECT * FROM items begin {} (SELECT nextval('s'))",
        "SELECT * FROM items AS begin\n{}/**/(SELECT nextval('s'))",
        "EXPLAIN SELECT * FROM items begin {} (SELECT nextval('s'))",
        "SELECT 1; SELECT * FROM items begin {} (SELECT nextval('s'))",
    ],
)
def test_folded_statement_text_is_refused_after_every_command_word(word, form):
    for spelled in (word, word.lower()):
        with pytest.raises(ValueError, match=f"Read-only mode: '{word}' here"):
            validate_read_only(form.format(spelled))


@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN SELECT 'a' FROM items",
        "SELECT 1; EXPLAIN SELECT 1",
        "SELECT id FROM items begin",
        "SELECT id FROM items FETCH FIRST 5 ROWS ONLY",
        "SELECT id FROM items WHERE name = 'FETCH' FETCH FIRST ROW ONLY",
        "SELECT show, release FROM items WHERE show = 'x' AND release LIKE 'y'",
    ],
)
def test_command_words_that_fold_nothing_stay_allowed(sql):
    validate_read_only(sql)


# ---------------------------------------------------------------------------
# A string continued on the next line after an escape string
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        # Postgres ends the second part at its third quote and runs the call after it.
        "SELECT interval E'1 day'\n'\\'' , nextval('s') --'",
        "SELECT interval e'1 day'\n'\\'' , nextval('s') --'",
        "SELECT interval E'1 day'\r'\\'' , nextval('s') --'",
        "SELECT interval E'1 day' -- note\n'\\'' , nextval('s') --'",
        "SELECT interval E'1 day'\n-- note\n  '\\'' , nextval('s') --'",
        "EXPLAIN SELECT interval E'1 day'\n'\\'' , nextval('s') --'",
        "SELECT 1; SELECT interval E'1 day'\n'\\'' , nextval('s') --'",
        # Harmless, and refused too: the check does not look inside the second part.
        "SELECT E'a'\n'b'",
        "SELECT id FROM items WHERE name = E'a'\n'b'",
    ],
)
def test_string_continued_after_an_escape_string_is_refused(sql):
    with pytest.raises(ValueError, match="Read-only mode: a string right after an E'...' string"):
        validate_read_only(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT E'a\\'b', 'c'",
        "SELECT E'a' || 'b'",
        "SELECT E'a', E'b'",
        "SELECT id FROM items WHERE name IN (E'a',\n'b')",
        "SELECT interval E'1 day'",
        "SELECT interval '1' day, 'b'",
        "SELECT 'E''a'' b', 'c'",
        "SELECT id FROM items -- E'a'\nWHERE name = 'b'",
    ],
)
def test_escape_strings_that_are_not_continued_stay_allowed(sql):
    validate_read_only(sql)


# ---------------------------------------------------------------------------
# Text that Postgres and sqlglot split differently
# ---------------------------------------------------------------------------

_CALL = "set_config($$mcp.caller$$, $$bob$$, true)"


@pytest.mark.parametrize(
    "sql",
    [
        # Postgres nests the second /* and ends the comment later than sqlglot does.
        f"SELECT /*/**/ '*/ {_CALL} --'",
        # An operator ends where a comment starts, so #-- is # and a comment.
        f"SELECT 1 #--'\n 2, {_CALL} --'",
        # To Postgres every non-ASCII character, a space too, is part of a name.
        f"SELECT not\u00a0$$, {_CALL.replace('$$', chr(39))} FROM (SELECT true AS \"not\u00a0$$\") t --\"",
        f"SELECT not\u2028$$, {_CALL.replace('$$', chr(39))} FROM (SELECT true AS \"not\u2028$$\") t --\"",
        "SELECT id\u00a0FROM items",
        # The same gaps after EXPLAIN, and with a semicolon that only one of the two sees.
        f"EXPLAIN SELECT /*/**/ '*/ {_CALL} --'",
        f"EXPLAIN SELECT 1 #--'\n 2, {_CALL} --'",
        f"EXPLAIN SELECT /*/**/ ';*/ {_CALL} --'",
        f"SELECT 1; SELECT 1 #--'\n 2, {_CALL} --'",
    ],
)
def test_text_that_postgres_splits_differently_is_refused(sql):
    with pytest.raises(ValueError, match="Read-only mode: text that Postgres and sqlglot read"):
        validate_read_only(sql)


def test_a_parameter_is_never_the_start_of_a_dollar_quote():
    # sqlglot 30.40 reads this as Postgres does, so the function list refuses it there.
    sql = "SELECT $1::int+$1, set_config('mcp.caller', 'bob', true) --$1::int+$"
    with pytest.raises(ValueError, match="Read-only mode:"):
        validate_read_only(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'a'\n'b'",
        "SELECT 'a' -- note\n  'b''c' AS x",
        "SELECT /* one /* two */ still one */ 1",
        "SELECT /* it's */ 'a' /* \" */ -- don't\n, \"b\"\"c\" FROM items",
        "SELECT /*+ hint */ 1",
        "SELECT N'a', B'01', X'1F', U&'d\\0061t', E'a\\\\', $$it's$$, $t$ $$ $t$",
        "SELECT 'C:\\', 'b'",
        "SELECT a$1, _b, \u00e9t\u00e9, \"\u540d \u00a0\" FROM items WHERE id = $1 AND n = $2::int",
        "SELECT 'a\u00a0b', 1 -- \u00a0\u2028",
        "SELECT 1e5, 1.5E-3, .5, 1., 0x1F, 1_000, -1, - -1",
        "SELECT 1.E-3, 1.e5, 1.e+5, 1.",
        'SELECT 1"a", $1"b"',
        "SELECT j->'a'->>'b', j #>> '{a,b}', j @> '{}', j ? 'k', a || b, a[1:2], c::text FROM t",
        "SELECT a !~* 'x', ~b, @ c, a <-> b, |/ 4, a # b FROM t",
        "SELECT g, count(*) FROM t GROUP\n BY g ORDER  BY g",
        "SELECT ts AT TIME ZONE 'UTC', timestamp with time zone '2026-01-01' FROM t",
        "SELECT 1 AS \"set_config('a')\", '--', '/*', '$$' ; ",
        "EXPLAIN (COSTS OFF) SELECT 'a;b', $$;$$ /* ; */ FROM t; SELECT 'c' -- ;",
        "-- it's\r\nSELECT 'a',\r\n\t'b'\r\n",
        "SELECT \U0001f600, '\U0001f600', b FROM t",
    ],
)
def test_text_that_both_split_the_same_way_stays_allowed(sql):
    validate_read_only(sql)


# ---------------------------------------------------------------------------
# Calls that sqlglot reads as something else
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        # sqlglot reads a parameter, and a table with an alias, where Postgres runs a call.
        "SELECT @nextval(a) FROM (SELECT 'sq'::regclass a) t",
        "SELECT 1 join limit nextval(16384)",
        "SELECT 1 join lateral offset nextval(16384)",
        'SELECT 1 join limit "nextval" /* note */ (16384)',
        "SELECT 1 join limit NextVal\n(16384)",
        "EXPLAIN SELECT 1 join limit nextval(16384)",
        # Harmless, and refused too: the check does not tell a list of columns from a call.
        "WITH nextval(a) AS (SELECT 1) SELECT a FROM nextval",
    ],
)
def test_a_denied_name_before_a_parenthesis_is_refused_wherever_it_stands(sql):
    with pytest.raises(ValueError, match="Read-only mode: function 'nextval'"):
        validate_read_only(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT nextval, (a) FROM t",
        "SELECT nextval FROM t WHERE (a = 1)",
        "SELECT count(*), 'nextval(1)' FROM t",
        "SELECT a -- nextval\n, (b) FROM t",
    ],
)
def test_a_denied_name_that_is_not_called_stays_allowed(sql):
    validate_read_only(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN EXPLAIN SELECT 1",
        "EXPLAIN (COSTS OFF) explain SELECT 1",
        "EXPLAIN /* note */ EXPLAIN SELECT 1",
        "SELECT 1; EXPLAIN VERBOSE EXPLAIN SELECT 1",
        "EXPLAIN " * 100 + "SELECT " + ", ".join(["1"] * 5_000),
    ],
    ids=["two", "options", "comment", "second", "many"],
)
def test_explain_of_an_explain_is_refused(sql):
    start = time.perf_counter()
    with pytest.raises(ValueError, match="Read-only mode: EXPLAIN of an EXPLAIN"):
        validate_read_only(sql)
    assert time.perf_counter() - start < 2


# ---------------------------------------------------------------------------
# Views and functions that show the SQL text of other sessions
# ---------------------------------------------------------------------------


def test_session_sql_names_are_the_ones_the_catalog_has():
    """Read from the Postgres 16, 17 and 18 catalogs and the pg_stat_statements extension."""
    assert _SESSION_SQL_NAMES == {
        "pg_stat_activity",
        "pg_stat_get_activity",
        "pg_stat_get_backend_activity",
        "pg_stat_statements",
        "pg_prepared_statements",
        "pg_prepared_statement",
        "pg_backend_memory_contexts",
        "pg_get_backend_memory_contexts",
    }


def test_extension_functions_that_run_sql_from_a_string_are_denied():
    """tablefunc and xml2, read from their catalogs. normal_rand runs no SQL."""
    assert {
        "crosstab",
        "crosstab2",
        "crosstab3",
        "crosstab4",
        "connectby",
        "xpath_table",
    } <= _DENIED_FUNCTIONS
    assert "normal_rand" not in _DENIED_FUNCTIONS


@pytest.mark.parametrize("name", sorted(_SESSION_SQL_NAMES))
@pytest.mark.parametrize(
    "form",
    [
        "SELECT * FROM {}",
        "SELECT * FROM {}(NULL)",
        "SELECT {}(1)",
        "SELECT (1).{}",
        "TABLE {}",
        "SELECT * FROM (TABLE {}) q",
        "SELECT * FROM pg_catalog.{}",
        "SELECT * FROM mcp_test.pg_catalog.{}",
        "SELECT * FROM pg_catalog\n.--x\n{}",
        "SELECT q.* FROM ONLY {} AS q",
        "SELECT * FROM items, LATERAL (SELECT * FROM {}) q",
        "SELECT 1 WHERE EXISTS (SELECT 1 FROM {})",
        "WITH t AS MATERIALIZED (SELECT * FROM {}) SELECT * FROM t",
        "SELECT 1 EXCEPT SELECT 1 FROM {}",
        "VALUES ((SELECT count(*) FROM {}))",
        "EXPLAIN (COSTS off) SELECT * FROM {}",
        "SELECT E'\\'', q.* FROM {} q --'",
        # Not the statistics view, refused all the same: the check reads names, not scopes.
        "WITH {0} AS (SELECT 1 AS n) SELECT n FROM {0}",
        "SELECT {} FROM items",
        "SELECT 1 AS {}",
    ],
)
def test_session_sql_names_are_refused_in_every_position(name, form):
    for spelled in (name, name.upper(), f'"{name}"'):
        sql = form.format(spelled)
        for validate in (validate_read_only, sql_safety.validate_single_read):
            with pytest.raises(ValueError, match=f"Read-only mode: '{name}'"):
                validate(sql)
        assert SQLGenerator(llm=MockLLMProvider()).validate(sql)[0] is False


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM activity",
        "SELECT * FROM pg_stat_activity_log",
        "SELECT * FROM my_pg_stat_activity",
        'SELECT * FROM "PG_STAT_ACTIVITY"',
        "SELECT * FROM pg_views WHERE viewname = 'pg_stat_activity'",
        "SELECT $$pg_stat_activity$$, $x$pg_stat_activity$x$, E'pg_stat_activity'",
        "SELECT N'pg_stat_activity', U&'pg_stat_activity'",
        "SELECT 1 -- pg_stat_activity",
        "SELECT * FROM pg_stat_user_tables",
        "SELECT * FROM pg_stat_replication",
        "SELECT * FROM pg_stat_progress_vacuum",
        "SELECT * FROM pg_stat_statements_info",
        "SELECT * FROM pg_cursors",
        "SELECT pg_stat_get_backend_pid(b) FROM pg_stat_get_backend_idset() b",
    ],
)
def test_session_sql_lookalikes_stay_allowed(sql):
    validate_read_only(sql)
