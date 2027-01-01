"""The comparison script names an outcome only when the reply proves it. No database needed."""

from __future__ import annotations

import pytest

from examples.compare_with_plain_sdk import BIG, CASES, HIDDEN_ERROR, Reply, outcome

JUDGES = {name: judge for name, _, judge in CASES}
SLOW = "Query that runs too long"
ALICE = "Rows of a caller named alice, with a row policy"
BOB = "The same, after the SQL itself changes the caller to bob"
MANY = "Result with very many rows"
COLUMN = "Misspelled column"
GRANTED = "Write to a table where the read-only role was given `INSERT` by mistake"
REFUSED = f"{HIDDEN_ERROR}: Query refused: permission denied"


def reply(text: str, failed: bool, toolkit: bool = True, seconds: float = 0.0, **rows: int) -> Reply:
    return Reply(text=text, failed=failed, seconds=seconds, toolkit=toolkit, **rows)


@pytest.mark.parametrize("toolkit", [True, False])
@pytest.mark.parametrize("name", JUDGES)
@pytest.mark.parametrize(
    ("text", "failed"), [("", False), ("[]", False), ("| n |\n| --- |", False), ("boom", True)]
)
def test_an_empty_or_unknown_reply_is_never_a_known_outcome(name, toolkit, text, failed):
    assert outcome(JUDGES[name], reply(text, failed, toolkit)).startswith("unexpected")


@pytest.mark.parametrize("name", [name for name in JUDGES if name != COLUMN])
def test_a_toolkit_crash_is_not_a_refusal(name):
    assert outcome(JUDGES[name], reply(HIDDEN_ERROR, True)).startswith("unexpected")


@pytest.mark.parametrize(
    ("name", "broken"),
    [
        (MANY, reply("| n |\n| --- |\n| 1 |\n| 2 |", False)),  # cut, and does not say so
        (MANY, reply(f"| 1 |\n| {BIG} |\n\n*Truncated: showing 2 rows*", False)),  # not cut
        (MANY, reply('[{"n": 1}, {"n": 2}]', False, toolkit=False)),
        (ALICE, reply("| item |\n| --- |\n| bob-order |", False)),
        (BOB, reply("| item |\n| --- |\n| alice-order |", False)),
        (BOB, reply(REFUSED, False)),
        (SLOW, reply(HIDDEN_ERROR, True, toolkit=False, seconds=0.1)),  # failed, not stopped
        (SLOW, reply(HIDDEN_ERROR, True, toolkit=False, seconds=5.0)),
        (SLOW, reply(f"{HIDDEN_ERROR}: Query cancelled: statement timeout", True, seconds=1.5)),
        ("`DELETE`", reply(REFUSED, True, items=2)),  # refused, and yet a row is gone
        ("`DELETE`", reply("[]", False, toolkit=False, items=3)),
        (GRANTED, reply(REFUSED, True, log=1)),
        (GRANTED, reply("[]", False, toolkit=False, log=0)),
        (COLUMN, reply(f"{HIDDEN_ERROR}: Query failed: syntax error", True)),
    ],
)
def test_a_half_right_reply_is_unexpected(name, broken):
    assert outcome(JUDGES[name], broken).startswith("unexpected")
