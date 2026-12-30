"""The Postgres-rules scanner on its own, without sqlglot."""

import time

import pytest

from mcp_toolkit.servers.database_query.postgres_lexer import first_difference, scan


def _parts(sql):
    return [(part.kind, sql[part.start : part.end]) for part in scan(sql)]


@pytest.mark.parametrize(
    ("sql", "parts"),
    [
        ("/*/**/ '*/ a", [("comment", "/*/**/ '*/"), ("name", "a")]),
        ("a -- b\rc", [("name", "a"), ("comment", "-- b"), ("name", "c")]),
        ("1 #--'\n2", [("number", "1"), ("symbol", "#"), ("comment", "--'"), ("number", "2")]),
        ("not\u00a0$$ a", [("name", "not\u00a0$$"), ("name", "a")]),
        ("$1+$1", [("number", "$1"), ("symbol", "+"), ("number", "$1")]),
        ("$a$ $$ $b$a$", [("quoted", "$a$ $$ $b$a$")]),
        (r"E'a\'b' 'c\'", [("quoted", r"E'a\'b'"), ("quoted", r"'c\'")]),
        ("e'a' --x\n --y\r\n'\\'b' c", [("quoted", "e'a'"), ("quoted", "'\\'b'"), ("name", "c")]),
        ("'a' /*x*/\n'b'", [("quoted", "'a'"), ("comment", "/*x*/"), ("quoted", "'b'")]),
        ("'a''b' N'c' U&'d' xe'f'", [("quoted", "'a''b'"), ("quoted", "N'c'")]
         + [("quoted", "U&'d'"), ("name", "xe"), ("quoted", "'f'")]),
        ("1.E-3 1.e5 .5 1.", [("number", "1.E-3"), ("number", "1.e5"), ("number", ".5"), ("number", "1.")]),
        ("1e+1.e5", [("number", "1e+1"), ("symbol", "."), ("name", "e5")]),
        ("1..5", [("number", "1"), ("symbol", ".."), ("number", "5")]),
        ("a.b", [("name", "a"), ("symbol", "."), ("name", "b")]),
        ('1"a"', [("number", "1"), ("quoted", '"a"')]),
        # Two quotes are not an escape in a bit string, so this is two strings.
        ("B'1''0' c", [("quoted", "B'1'"), ("quoted", "'0'"), ("name", "c")]),
        ('"a""b" U&"c"', [("quoted", '"a""b"'), ("quoted", 'U&"c"')]),
    ],
)  # fmt: skip
def test_scan_follows_postgres(sql, parts):
    assert _parts(sql) == parts


@pytest.mark.parametrize(
    "sql",
    ["'a", "'a''", r"E'a\'", "'a'\n'b", '"a', "/* a", "/*/* a */", "$$a", "$a$ $A$", "1$$a$$"]
    + ["1E'a'", "1'a'", "1.e5'a'", "1.E'a'", "1.e5$$", "$1a", "$1$$a$$", "1\u00a0"],
)
def test_text_that_never_ends_or_is_unclear_stops_the_scan(sql):
    parts = _parts(sql)
    # An unclosed "name" is a symbol to scan, and no token of sqlglot can match it.
    assert parts[-1][0] == "unclear" or parts[0] == ("symbol", '"')
    assert first_difference(sql, []) == 0


def test_text_with_no_matching_token_is_a_difference():
    assert first_difference("a", []) == 0
    assert first_difference("  -- only a comment", []) is None


@pytest.mark.parametrize(
    "sql",
    ["'" * 100_001, "E'" + "\\'" * 50_000, "/*" * 50_000, "'a'" + "\n--" * 50_000, '"' * 100_001]
    + ["'a'\n" + " " * 100_000, "$$" + "$" * 100_000, "a " * 50_000, "$a" * 50_000],
)
def test_hostile_input_does_not_make_the_scan_slow(sql):
    start = time.perf_counter()
    for _ in scan(sql):
        pass
    assert time.perf_counter() - start < 2
