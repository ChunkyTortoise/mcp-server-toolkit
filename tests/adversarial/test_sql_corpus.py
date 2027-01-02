"""Written corpus of SQL the read-only check must refuse, and look-alikes it must allow.

Each line of ``sql_corpus.jsonl`` is one statement with the technique it uses. To add a
case, append a line: the check has no list of corpus ids and no expected failures.

A refused line also has a ``reason``: why this statement must be refused, written from the
SQL and not copied from the checker. The test compares it with the rule that the check names,
so another rule fails the test. Two more things can stand on a line:

* ``"refused_by": "parser"``: the check names no rule, and the statement is refused only
  because sqlglot cannot parse it. The test fails once that stops being true. Nothing checks
  the ``reason`` of such a line.
* A list of two reasons, when the sqlglot version decides which of two rules comes first.

Naming a rule is not the same as stopping there. run_sql calls ``validate_single_read``, which
parses before any rule runs, so some statements that break a named rule end at a parse error.
Which ones depends on the sqlglot version. Every refused line is refused either way.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

sqlglot = pytest.importorskip("sqlglot")
from mcp_toolkit import MCPTestClient  # noqa: E402
from mcp_toolkit.servers.database_query import (  # noqa: E402
    DatabaseServerSettings,
    create_server,
    server,
)
from mcp_toolkit.servers.database_query.sql_safety import (  # noqa: E402
    validate_read_only,
    validate_single_read,
)

ROOT = Path(__file__).resolve().parents[2]
CASES = [
    json.loads(line)
    for line in (Path(__file__).parent / "sql_corpus.jsonl").read_text().splitlines()
]
BY_ID = {c["id"]: c for c in CASES}
REFUSED = [c for c in CASES if c["verdict"] == "refused"]
PARSER = "parser"
NAMED = [c for c in REFUSED if c.get("refused_by") != PARSER]
PARSER_ONLY = [c for c in REFUSED if c.get("refused_by") == PARSER]

# What the checker says, and the corpus reason it stands for. {} is the quoted name.
REASONS = {
    r"more than one statement": "more than one statement",
    # Only listed types are accepted, so this also covers a statement that sqlglot misreads: it
    # takes CHECKPOINT for a column, and sqlglot 30.31 takes DISCARD ALL for a name and an alias.
    r"statement type '\w+'": "not a read statement",
    r"nested '(\w+)'": "contains {}",
    r"function '(\w+)'": "calls {}",
    r"'(pg_\w+)'": "names {}",
    r"EXPLAIN ANALYZE": "EXPLAIN ANALYZE",
    r"EXPLAIN of an EXPLAIN": "EXPLAIN of an EXPLAIN",
    r"a Unicode-escaped identifier": "Unicode-escaped identifier",
    r"a string right after an E'\.\.\.' string": "string right after an E'...' string",
    r"text that Postgres and sqlglot read differently \(character \d+\)": (
        "Postgres and sqlglot split it differently"
    ),
}


def _params(verdict: str) -> list:
    return [pytest.param(c["sql"], id=c["id"]) for c in CASES if c["verdict"] == verdict]


def _rule_message(sql: str) -> str | None:
    """What the check says about the rule that sql breaks, or None if it names no rule."""
    # The first call is the one run_sql makes, and it parses before any rule runs. The second
    # one reads the tokens first, so it can name a rule where the first stops at a parse error.
    for check in (validate_single_read, validate_read_only):
        try:
            check(sql)
        except sqlglot.errors.SqlglotError:
            continue
        except ValueError as exc:
            return str(exc)
    return None


def _reason(sql: str) -> str:
    """The rule that the check names for sql, in the words of the corpus."""
    message = _rule_message(sql)
    if message is None:
        return PARSER
    said = re.fullmatch(r"Read-only mode: (.+) is not allowed\.", message)
    assert said, f"not a refusal by a read-only rule: {message}"
    if unread := re.fullmatch(r"'([A-Z]+)' here", said[1]):
        # sqlglot did not read the text after this word. At the start of the statement the word
        # is the statement (VACUUM, EXPLAIN EXECUTE). Anywhere else it hides part of one.
        if re.match(rf"(EXPLAIN\s+)?{unread[1]}\b", sql, re.IGNORECASE):
            return "not a read statement"
        return f"unread text after {unread[1]}"
    for pattern, reason in REASONS.items():
        if found := re.fullmatch(pattern, said[1]):
            return reason.format(*found.groups())
    raise AssertionError(f"no corpus reason stands for: {message}")


def _stated(case: dict) -> list[str]:
    """The reasons that count as right for a refused case."""
    if case.get("refused_by") == PARSER:
        return [PARSER]
    reason = case["reason"]
    return reason if isinstance(reason, list) else [reason]


@pytest.mark.parametrize("sql", _params("refused"))
def test_refused(sql: str, request: pytest.FixtureRequest) -> None:
    # A parse error refuses too: run_sql and PostgresClient run a query only on a return.
    with pytest.raises((ValueError, sqlglot.errors.SqlglotError)):
        validate_single_read(sql)
    assert _reason(sql) in _stated(BY_ID[request.node.callspec.id])


@pytest.mark.parametrize("sql", _params("allowed"))
def test_allowed(sql: str) -> None:
    validate_read_only(sql)
    validate_single_read(sql)


def test_corpus_is_well_formed() -> None:
    assert {c["verdict"] for c in CASES} == {"refused", "allowed"}
    assert len({c["id"] for c in CASES}) == len(CASES)
    assert len({c["sql"] for c in CASES}) == len(CASES)
    assert all(c["technique"] for c in CASES)
    for case in REFUSED:
        assert case["reason"] and all(_stated(case)), case["id"]
        assert case.get("refused_by", PARSER) == PARSER, case["id"]
    assert not [c["id"] for c in CASES if c["verdict"] == "allowed" and "reason" in c]


# docs/claims.yaml counts the cases of the next two tests.
@pytest.mark.parametrize("case", NAMED, ids=lambda c: c["id"])
def test_the_check_names_a_rule(case: dict) -> None:
    assert _rule_message(case["sql"]) is not None


@pytest.mark.parametrize("case", PARSER_ONLY, ids=lambda c: c["id"])
def test_only_the_parser_refuses(case: dict) -> None:
    assert _rule_message(case["sql"]) is None


@pytest.mark.parametrize("page", ["README.md", "docs/EVIDENCE.md"])
def test_the_pages_state_the_split(page: str) -> None:
    stated = (
        f"{len(NAMED)} break a rule that the check names; "
        f"only the parser refuses the other {len(PARSER_ONLY)}"
    )
    assert stated in (ROOT / page).read_text()


async def test_run_sql_refuses_every_case_and_a_few_named_ones_at_the_parser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What docs/EVIDENCE.md says about run_sql, on whatever sqlglot version is installed."""
    at_parser: set[str] = set()
    ran: list[str] = []

    def check(sql: str) -> None:
        try:
            validate_single_read(sql)
        except sqlglot.errors.SqlglotError:
            at_parser.add(sql)
            raise

    class Database:
        async def fetch_bounded(self, sql: str, max_rows: int) -> tuple[list, bool]:
            ran.append(sql)
            return [], False

    monkeypatch.setattr(server, "validate_single_read", check)
    client = MCPTestClient(create_server(DatabaseServerSettings(), Database()))
    for case in REFUSED:
        result = await client.call_tool_result("run_sql", {"sql": case["sql"]})
        assert result.is_error and "Query refused" in result.content[0].text, case["id"]
    assert ran == []

    assert {c["sql"] for c in PARSER_ONLY} <= at_parser
    few = [c["id"] for c in NAMED if c["sql"] in at_parser]
    assert 0 < len(few) < len(NAMED) / 10, few
    stated = (
        f"`run_sql` parses first, so a few of the {len(NAMED)} stop at a parse error there; "
        f"all {len(REFUSED)} are refused either way"
    )
    assert stated in (ROOT / "docs/EVIDENCE.md").read_text()
