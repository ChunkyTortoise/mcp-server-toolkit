"""Written corpus of SQL the read-only check must refuse, and look-alikes it must allow.

Each line of ``sql_corpus.jsonl`` is one statement with the technique it uses. To add a
case, append a line: the check has no list of corpus ids and no expected failures.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

sqlglot = pytest.importorskip("sqlglot")
from mcp_toolkit.servers.database_query.sql_safety import (  # noqa: E402
    validate_read_only,
    validate_single_read,
)

CASES = [
    json.loads(line)
    for line in (Path(__file__).parent / "sql_corpus.jsonl").read_text().splitlines()
]


def _params(verdict: str) -> list:
    return [pytest.param(c["sql"], id=c["id"]) for c in CASES if c["verdict"] == verdict]


@pytest.mark.parametrize("sql", _params("refused"))
def test_refused(sql: str) -> None:
    # A parse error refuses too: run_sql and PostgresClient run a query only on a return.
    with pytest.raises((ValueError, sqlglot.errors.SqlglotError)):
        validate_single_read(sql)


@pytest.mark.parametrize("sql", _params("allowed"))
def test_allowed(sql: str) -> None:
    validate_read_only(sql)
    validate_single_read(sql)


def test_corpus_is_well_formed() -> None:
    assert {c["verdict"] for c in CASES} == {"refused", "allowed"}
    assert len({c["id"] for c in CASES}) == len(CASES)
    assert len({c["sql"] for c in CASES}) == len(CASES)
    assert all(c["technique"] for c in CASES)
