"""Shared SQL safety checks for the database_query server.

One read-only validator serves every path, so a statement gets the same verdict
everywhere. run_sql, PostgresClient.fetch_bounded and SQLGenerator.validate also refuse
more than one statement (validate_single_read). PostgresClient.fetch does not.

The validator is a sqlglot AST allowlist: only SELECT, set operations
(UNION/INTERSECT/EXCEPT), VALUES and a non-executing EXPLAIN are accepted. DML/DDL
anywhere in the tree, SELECT ... INTO, COPY, statements sqlglot cannot parse, and a
fixed denylist of functions (file access, large objects, backend control, dblink,
set_config) are rejected. Some spellings hide a function name from the tree, and these
are rejected on the tokens: a Unicode-escaped identifier (U&"..."), which only some
sqlglot versions decode, a denied name after a dot, because Postgres runs
(value).function as function(value), a denied name before a parenthesis, because sqlglot
can read a call as an alias, and a string right after an E'...' string.
For the postgres dialect, postgres_lexer also splits the statement by Postgres's own
rules, and a statement that sqlglot splits differently is rejected.

The views and functions that show the SQL text of other queries (_SESSION_SQL_NAMES) are
rejected on the tokens too, wherever the name stands. That includes a CTE, a column or an
alias that only shares the name: this check does not resolve names, so it refuses them all.

tests/adversarial/sql_corpus.jsonl holds the statements this check is tested against, and
why each refused one must be refused.

This is defense in depth, not a security boundary. The function list is a fixed
denylist: a function that is not on it passes the validator, and so does a view of your
own, or of an extension, that shows other callers' SQL. SELECT-only grants do not stop
such a function, because Postgres grants a new one to PUBLIC. So also connect with a
read-only role (default_transaction_read_only = on, SELECT-only grants,
track_activities = off) and REVOKE EXECUTE ... FROM PUBLIC on functions it must not call.
The Postgres integration tests in CI exercise both layers.

Requires the ``database`` extra.
"""

from __future__ import annotations

import contextvars
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from mcp_toolkit.framework.errors import missing_extra
from mcp_toolkit.servers.database_query import postgres_lexer

# SQL statement types that are never allowed in read-only mode.
_WRITE_STATEMENT_TYPES = {
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Create",
    "Alter",
    "Truncate",
    "TruncateTable",
    "Merge",
    "Replace",
    "Grant",
    "Revoke",
    "Lock",
    "Call",
}

# Top-level statement types accepted in read-only mode (allowlist).
_ALLOWED_STATEMENT_TYPES = {"Select", "Union", "Intersect", "Except", "Values"}

# Node types rejected anywhere in the tree, in addition to the write statements.
# Into: SELECT ... INTO creates a table. Copy: COPY ... TO PROGRAM runs a shell
# command. Command: SQL sqlglot could not parse (SET ROLE, VACUUM, ...).
_DENIED_NODE_TYPES = _WRITE_STATEMENT_TYPES | {"Into", "Copy", "Command", "Set"}

# Functions with side effects or file, large-object or network access that a SELECT
# can call. Audited against pg_proc (schema pg_catalog) on Postgres 16, 17 and 18, plus
# the dblink and adminpack extensions. Fixed list: for the rest, REVOKE ... FROM PUBLIC.
_DENIED_FUNCTIONS = {
    # backend and server control
    "pg_terminate_backend",
    "pg_cancel_backend",
    "pg_reload_conf",
    "pg_rotate_logfile",
    "pg_rotate_logfile_old",
    "pg_log_backend_memory_contexts",
    "pg_import_system_collations",
    "pg_switch_wal",
    "pg_create_restore_point",
    "pg_promote",
    "pg_backup_start",
    "pg_backup_stop",
    "pg_wal_replay_pause",
    "pg_wal_replay_resume",
    "pg_notify",
    "pg_stat_reset",
    "pg_stat_reset_shared",
    "pg_stat_reset_slru",
    "pg_stat_reset_single_table_counters",
    "pg_stat_reset_single_function_counters",
    "pg_stat_reset_replication_slot",
    "pg_stat_reset_subscription_stats",
    "set_config",
    "pg_sleep",
    "pg_sleep_for",
    "pg_sleep_until",
    # server file access
    "pg_read_file",
    "pg_read_file_old",
    "pg_read_binary_file",
    "pg_write_file",
    "pg_ls_dir",
    "pg_stat_file",
    "pg_current_logfile",
    "pg_ls_archive_statusdir",
    "pg_ls_logdir",
    "pg_ls_logicalmapdir",
    "pg_ls_logicalsnapdir",
    "pg_ls_replslotdir",
    "pg_ls_tmpdir",
    "pg_ls_waldir",
    "pg_file_write",
    "pg_file_rename",
    "pg_file_unlink",
    "pg_logdir_ls",
    # large objects
    "lo_import",
    "lo_export",
    "lo_unlink",
    "lo_create",
    "lo_creat",
    "lo_put",
    "lo_get",
    "lo_from_bytea",
    "lo_open",
    "lo_close",
    "lo_lseek",
    "lo_lseek64",
    "lo_tell",
    "lo_tell64",
    "lo_truncate",
    "lo_truncate64",
    "loread",
    "lowrite",
    # network (dblink extension)
    "dblink",
    "dblink_exec",
    "dblink_connect",
    "dblink_connect_u",
    "dblink_disconnect",
    "dblink_send_query",
    "dblink_get_result",
    "dblink_open",
    "dblink_fetch",
    "dblink_close",
    "dblink_cancel_query",
    "dblink_get_connections",
    # SQL run from a string (tablefunc and xml2 extensions)
    "crosstab",
    "crosstab2",
    "crosstab3",
    "crosstab4",
    "connectby",
    "xpath_table",
    # locks and sequences (state changes visible to other sessions)
    "pg_advisory_lock",
    "pg_advisory_lock_shared",
    "pg_advisory_xact_lock",
    "pg_advisory_xact_lock_shared",
    "pg_try_advisory_lock",
    "pg_try_advisory_lock_shared",
    "pg_try_advisory_xact_lock",
    "pg_try_advisory_xact_lock_shared",
    "pg_advisory_unlock",
    "pg_advisory_unlock_shared",
    "pg_advisory_unlock_all",
    "nextval",
    "setval",
    # replication slots, origins and logical messages
    "pg_create_logical_replication_slot",
    "pg_create_physical_replication_slot",
    "pg_copy_logical_replication_slot",
    "pg_copy_physical_replication_slot",
    "pg_drop_replication_slot",
    "pg_replication_slot_advance",
    "pg_logical_emit_message",
    "pg_logical_slot_get_changes",
    "pg_logical_slot_get_binary_changes",
    "pg_logical_slot_peek_changes",
    "pg_logical_slot_peek_binary_changes",
    "pg_replication_origin_create",
    "pg_replication_origin_drop",
    "pg_replication_origin_advance",
    "pg_replication_origin_session_setup",
    "pg_replication_origin_session_reset",
    "pg_replication_origin_xact_setup",
    "pg_replication_origin_xact_reset",
    # SQL run from a string or whole-database dumps to XML
    "query_to_xml",
    "query_to_xmlschema",
    "query_to_xml_and_xmlschema",
    "cursor_to_xml",
    "cursor_to_xmlschema",
    "table_to_xml",
    "table_to_xmlschema",
    "table_to_xml_and_xmlschema",
    "schema_to_xml",
    "schema_to_xmlschema",
    "schema_to_xml_and_xmlschema",
    "database_to_xml",
    "database_to_xmlschema",
    "database_to_xml_and_xmlschema",
    "ts_stat",
    "ts_rewrite",
    # index maintenance, snapshots and server configuration files
    "brin_desummarize_range",
    "brin_summarize_new_values",
    "brin_summarize_range",
    "gin_clean_pending_list",
    "pg_export_snapshot",
    "pg_log_standby_snapshot",
    "pg_hba_file_rules",
    "pg_ident_file_mappings",
    "pg_show_all_file_settings",
    # added in Postgres 17 and 18
    "pg_ls_summariesdir",
    "pg_sync_replication_slots",
    "pg_stat_reset_backend_stats",
    "pg_clear_attribute_stats",
    "pg_clear_relation_stats",
    "pg_restore_attribute_stats",
    "pg_restore_relation_stats",
}

# Views and functions that return the SQL text of other queries. Callers share one database
# role, and Postgres shows a role the text of all its own sessions. Callers also take turns on
# pooled connections, and a connection keeps its prepared statements and cached plans. Read
# from the catalogs of Postgres 16, 17 and 18 and the pg_stat_statements extension. Left out on
# purpose: pg_stat_replication, pg_stat_ssl, pg_stat_gssapi and pg_stat_progress_* have no SQL
# text, and pg_cursors lists only cursors that are open now.
_SESSION_SQL_NAMES = {
    "pg_stat_activity",
    "pg_stat_get_activity",
    "pg_stat_get_backend_activity",
    "pg_stat_statements",  # a view and a function
    "pg_prepared_statements",
    "pg_prepared_statement",
    "pg_backend_memory_contexts",
    "pg_get_backend_memory_contexts",
}

# sqlglot logs the full statement, literals included, at WARNING when it falls back
# to parsing it as a Command (EXPLAIN, VACUUM, ...). Caller SQL must not reach the
# logs, so records from the "sqlglot" logger are dropped while this module parses.
_parsing = contextvars.ContextVar("sql_safety_parsing", default=False)


def _drop_while_parsing(_: logging.LogRecord) -> bool:
    return not _parsing.get()


logging.getLogger("sqlglot").addFilter(_drop_while_parsing)


@contextmanager
def _quiet_sqlglot() -> Iterator[None]:
    token = _parsing.set(True)
    try:
        yield
    finally:
        _parsing.reset(token)


class SQLCheckUnavailable(ImportError):
    """sqlglot is not installed, so no SQL can be checked and none may run."""


def _load_sqlglot() -> Any:
    try:
        import sqlglot
    except ImportError as exc:
        raise SQLCheckUnavailable(missing_extra("sqlglot", "database")) from exc
    return sqlglot


def _check_tokens(sql: str, dialect: str) -> None:
    """Refuse what the parse tree hides, such as folded text, dot calls and TABLE name."""
    sqlglot = _load_sqlglot()
    dialect_class = sqlglot.Dialect.get_or_raise(dialect)
    with _quiet_sqlglot():
        tokens = dialect_class.tokenize(sql)
    _refuse_folded_text(tokens, dialect_class.tokenizer_class.COMMANDS)
    _refuse_continued_escape_strings(sql, tokens)
    _refuse_unicode_identifiers(sql, tokens)
    if type(dialect_class) is sqlglot.dialects.Postgres:
        _refuse_different_splits(sql, tokens)
    _refuse_dot_calls(tokens)
    _refuse_hidden_calls(tokens)
    _refuse_session_sql_names(tokens)


def _refuse_folded_text(tokens: list, commands: set) -> None:
    """Raise ValueError if sqlglot folded part of a statement into one string token.

    After a command word (FETCH, SHOW, ...) in some positions, sqlglot keeps the rest of the
    statement as one string, so no other check can read it. Only EXPLAIN at the start of a
    statement may do that: validate_read_only checks the text after it on its own.
    """
    before = None
    for word, rest in zip(tokens, tokens[1:]):
        starts = before is None or before.token_type.name == "SEMICOLON"
        before = word
        if word.token_type not in commands or rest.token_type.name != "STRING":
            continue
        if not (starts and word.text.upper() == "EXPLAIN"):
            _reject(f"'{word.text.upper()}' here")


def _refuse_continued_escape_strings(sql: str, tokens: list) -> None:
    """Raise ValueError if a string comes right after an E'...' string.

    Postgres joins two strings with a line break between them, and reads backslash escapes in
    the second one too if the first is E'...'. sqlglot reads the second as a plain string, so
    the two disagree about where it ends, and a call can hide in the difference. The prefix is
    read from sql, so the verdict does not depend on the token type sqlglot gives it.
    """
    for first, second in zip(tokens, tokens[1:]):
        if (
            first.token_type.name.endswith("STRING")
            and sql[first.start : first.start + 2].upper() == "E'"
            and second.token_type.name.endswith("STRING")
        ):
            _reject("a string right after an E'...' string")


def _refuse_different_splits(sql: str, tokens: list) -> None:
    """Raise ValueError if Postgres would split sql into other strings, names or comments."""
    at = postgres_lexer.first_difference(sql, tokens)
    if at is not None:
        _reject(f"text that Postgres and sqlglot read differently (character {at + 1})")


def _refuse_dot_calls(tokens: list) -> None:
    """Raise ValueError if a denied function name follows a dot.

    Postgres runs ``(value).function`` as ``function(value)``. sqlglot reads it as a
    field, so the function check on the tree never sees it. A column with a denied name
    is refused too when it is qualified, as in ``t.nextval``. Postgres keeps the case of
    a quoted name and every denied name is lower case, so ``t."NEXTVAL"`` is a column.
    """
    for before, name in zip(tokens, tokens[1:]):
        # "1." can be one number token, so look at the last character. Quoted text that
        # happens to end in a dot is not one.
        if before.token_type.name in ("STRING", "IDENTIFIER") or not before.text.endswith("."):
            continue
        called = name.text if name.token_type.name == "IDENTIFIER" else name.text.lower()
        if called in _DENIED_FUNCTIONS:
            _reject(f"function '{called}'")


def _refuse_hidden_calls(tokens: list) -> None:
    """Raise ValueError if a denied function name stands before an opening parenthesis.

    The function check on the tree misses a call that sqlglot reads as something else: in
    ``SELECT 1 join limit nextval(1)`` it sees a table named limit with an alias. A list of
    columns looks the same on the tokens, so ``WITH nextval(a) AS ...`` is refused too.
    """
    for name, after in zip(tokens, tokens[1:]):
        kind = name.token_type.name
        if after.token_type.name != "L_PAREN" or kind.endswith("STRING"):
            continue
        called = name.text if kind == "IDENTIFIER" else name.text.lower()
        if called in _DENIED_FUNCTIONS:
            _reject(f"function '{called}'")


def _refuse_session_sql_names(tokens: list) -> None:
    """Raise ValueError if a name that shows the SQL of other queries stands anywhere.

    The tree is not enough: sqlglot reads ``TABLE pg_stat_activity`` as a column with an
    alias. Every token except a string counts. Postgres folds an unquoted name to lower
    case and keeps the case of a quoted one, so ``"PG_STAT_ACTIVITY"`` is another table.
    """
    for token in tokens:
        kind = token.token_type.name
        if kind.endswith("STRING"):
            continue
        name = token.text if kind == "IDENTIFIER" else token.text.lower()
        if name in _SESSION_SQL_NAMES:
            _reject(f"'{name}'")


def _refuse_unicode_identifiers(sql: str, tokens: list) -> None:
    """Raise ValueError if sql has a U&"..." identifier outside strings and comments.

    Older sqlglot reads one as the column U, the operator & and a quoted name with
    its escapes intact. With no space between them, that is one identifier to
    Postgres. Newer sqlglot (seen in 30.40) decodes it into one identifier token that
    starts at the U. Both are refused, so the verdict does not depend on the version.
    """
    for token in tokens:
        if (
            token.token_type.name == "IDENTIFIER"
            and sql[token.start : token.start + 2].upper() == "U&"
        ):
            _reject("a Unicode-escaped identifier")
    for u, amp, name in zip(tokens, tokens[1:], tokens[2:]):
        if (
            u.token_type.name == "VAR"
            and u.text.upper() == "U"
            and amp.token_type.name == "AMP"
            and name.token_type.name == "IDENTIFIER"
            and u.end + 1 == amp.start
            and amp.end + 1 == name.start
        ):
            _reject("a Unicode-escaped identifier")


def _parse(sql: str, dialect: str) -> list:
    sqlglot = _load_sqlglot()
    with _quiet_sqlglot():
        return [s for s in sqlglot.parse(sql, read=dialect) if s is not None]


# Options are plain words, or a word in single quotes, which Postgres takes only as a value.
# A double-quoted or escaped option name could spell ANALYZE.
_EXPLAIN_OPTIONS = re.compile(
    r"^\s*(?:\((?:[\w\s,]|'\w*')*\)|(?:VERBOSE|COSTS|BUFFERS|FORMAT\s+\w+)\s+)*",
    re.IGNORECASE | re.ASCII,
)
_EXPLAIN_ANALYZE = re.compile(r"\bANALY[SZ]E\b", re.IGNORECASE)

_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def validate_identifier(name: str, label: str) -> None:
    """Reject identifiers that don't match safe SQL identifier pattern."""
    if not isinstance(name, str) or not _IDENTIFIER_RE.fullmatch(name):
        raise ValueError(f"Invalid {label}: {name!r}. Must match ^[a-zA-Z_][a-zA-Z0-9_]*$")


def _reject(reason: str) -> None:
    raise ValueError(f"Read-only mode: {reason} is not allowed.")


def _validate_explain(rest: str, dialect: str) -> None:
    """EXPLAIN is allowed only without ANALYZE (which executes the statement)."""
    if _EXPLAIN_ANALYZE.search(rest):
        _reject("EXPLAIN ANALYZE")
    _validate_statements(_EXPLAIN_OPTIONS.sub("", rest, count=1), dialect, explained=True)


def validate_read_only(sql: str, dialect: str = "postgres") -> None:
    """Raise ValueError if the rules in the module docstring refuse a statement in sql.

    A return does not prove that sql only reads: a function that is not in _DENIED_FUNCTIONS
    passes, and the database role can run it unless EXECUTE on it is revoked from PUBLIC.
    """
    _validate_statements(sql, dialect, explained=False)


def _validate_statements(sql: str, dialect: str, explained: bool) -> None:
    """Check sql, which is the text after an EXPLAIN if explained is true.

    Postgres refuses EXPLAIN of an EXPLAIN. Refusing it here too means the text is read twice
    at most, and not once more for each EXPLAIN.
    """
    exp = _load_sqlglot().exp
    _check_tokens(sql, dialect)
    statements = _parse(sql, dialect)
    if not statements:
        _reject("an empty statement")
    for statement in statements:
        stmt_type = type(statement).__name__
        if isinstance(statement, exp.Command) and str(statement.this).upper() == "EXPLAIN":
            if explained:
                _reject("EXPLAIN of an EXPLAIN")
            rest = statement.expression
            _validate_explain(str(getattr(rest, "name", rest) or ""), dialect)
            continue
        if stmt_type not in _ALLOWED_STATEMENT_TYPES:
            _reject(f"statement type '{stmt_type}'")
        for node in statement.walk():
            node_type = type(node).__name__
            if node_type in _DENIED_NODE_TYPES:
                _reject(f"nested '{node_type}'")
            if isinstance(node, exp.Func):
                name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
                if name and name.lower() in _DENIED_FUNCTIONS:
                    _reject(f"function '{name.lower()}'")


def validate_single_read(sql: str, dialect: str = "postgres") -> None:
    """Raise ValueError unless sql is one statement that validate_read_only accepts."""
    statements = _parse(sql, dialect)
    if len(statements) > 1:
        _reject("more than one statement")
    validate_read_only(sql, dialect)
