"""Split SQL the way Postgres does, and compare the result with sqlglot's tokens.

The SQL check reads sqlglot's tokens and tree, but Postgres runs the statement. If the two
disagree about where a string, a name or a comment ends, a call can sit in what sqlglot
takes for a string. first_difference finds the first place where they disagree, so the check
can refuse the statement without a rule for each trick.

The rules follow src/backend/parser/scan.l of Postgres 16 to 18 with
standard_conforming_strings on, which is the default. With it off, a backslash also escapes
in a plain '...' string, and this module does not cover that.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any, NamedTuple

# To Postgres, every character outside ASCII can be part of a name, spaces included.
_NAME_START = r"A-Za-z_\x80-\U0010ffff"
_NAME = rf"[{_NAME_START}][{_NAME_START}0-9$]*"

_LEXEME = re.compile(
    rf"""
      (?P<space>[ \t\n\r\f\v]+)
    | (?P<line_comment>--[^\n\r]*)
    | (?P<block_comment>/\*)
    | (?P<escape_string>[eE]')
    | (?P<bit_string>[bBxX]')
    | (?P<string>(?:[nN]|[uU]&)?')
    | (?P<quoted_name>(?:[uU]&)?"(?:[^"]|"")*"(?!"))
    | (?P<dollar_string>\$(?:[{_NAME_START}][{_NAME_START}0-9]*)?\$)
    | (?P<name>{_NAME})
    | (?P<dot_dot>\.\.)
    | (?P<number>
        (?: \$[0-9]+
          | (?:[0-9][0-9_]*(?:\.(?!\.)[0-9_]*)?|\.[0-9][0-9_]*)(?:[eE][+-]?[0-9][0-9_]*)?
        )
        [{_NAME_START}0-9$]*
      )
    """,
    re.VERBOSE,
)
_COMMENT_EDGE = re.compile(r"/\*|\*/")
# What follows the opening quote, up to the closing one. '' stands for a quote, but not in B'...'.
_STRING_REST = {
    "string": re.compile(r"[^']*(?:''[^']*)*'(?!')"),
    "escape_string": re.compile(r"[^'\\]*(?:(?:''|\\.)[^'\\]*)*'(?!')", re.DOTALL),
    "bit_string": re.compile(r"[^']*'"),
}
# A string goes on after white space that has a line break. -- comments may stand in it.
_CONTINUED = re.compile(r"[ \t\f\v]*(?:--[^\n\r]*)?[\n\r](?:[ \t\n\r\f\v]|--[^\n\r]*[\n\r])*'")
_KEYWORD_PHRASE = re.compile(r"\w+(?:\s+\w+)+", re.ASCII)
_PLAIN_NUMBER = re.compile(r"\$[0-9]+|[\w.+-]+", re.ASCII)


class Lexeme(NamedTuple):
    kind: str  # "comment", "quoted", "name", "number", "symbol" or "unclear"
    start: int
    end: int  # the first character after it


def scan(sql: str) -> Iterator[Lexeme]:
    """Yield the parts of sql in order, without white space.

    A string that continues on another line gives one "quoted" part for each piece. After an
    "unclear" part, which Postgres refuses or its versions read differently, scan stops.
    """
    at = 0
    while at < len(sql):
        match = _LEXEME.match(sql, at)
        if match is None:
            yield Lexeme("symbol", at, at + 1)
            at += 1
            continue
        kind, end = match.lastgroup, match.end()
        if kind == "space":
            at = end
        elif kind == "dot_dot":
            yield Lexeme("symbol", at, end)
            at = end
        elif kind == "line_comment":
            yield Lexeme("comment", at, end)
            at = end
        elif kind == "block_comment":
            closed = _block_comment_end(sql, end)
            if closed is None:
                yield Lexeme("unclear", at, len(sql))
                return
            yield Lexeme("comment", at, closed)
            at = closed
        elif kind in _STRING_REST:
            rest = _STRING_REST[kind]
            while True:
                closing = rest.match(sql, end)
                if closing is None:
                    yield Lexeme("unclear", at, len(sql))
                    return
                yield Lexeme("quoted", at, closing.end())
                at = closing.end()
                more = _CONTINUED.match(sql, at)
                if more is None:
                    break
                at, end = more.end() - 1, more.end()
        elif kind == "dollar_string":
            closed = sql.find(match.group(), end)
            if closed < 0:
                yield Lexeme("unclear", at, len(sql))
                return
            end = closed + len(match.group())
            yield Lexeme("quoted", at, end)
            at = end
        elif kind == "number":
            # Before Postgres 15, 1$$ and 1E'...' were a number and the start of a string, and
            # $1a was a parameter and a name. Now they are errors.
            if not _PLAIN_NUMBER.fullmatch(match.group()) or sql[end : end + 1] == "'":
                yield Lexeme("unclear", at, end)
                return
            yield Lexeme("number", at, end)
            at = end
        else:
            yield Lexeme("quoted" if kind == "quoted_name" else "name", at, end)
            at = end


def _block_comment_end(sql: str, at: int) -> int | None:
    depth = 1
    for edge in _COMMENT_EDGE.finditer(sql, at):
        depth += 1 if edge.group() == "/*" else -1
        if depth == 0:
            return edge.end()
    return None


def first_difference(sql: str, tokens: list[Any]) -> int | None:
    """Return the first position that Postgres and sqlglot read differently, or None.

    tokens are sqlglot's tokens for sql. The text after a leading EXPLAIN is skipped: sqlglot
    keeps it as one string, and the caller must check it as a statement of its own.
    """
    spans = list(_token_spans(sql, tokens))
    index = 0
    for part in scan(sql):
        while index < len(spans) and spans[index][1] <= part.start:
            index += 1
        start, end, kind = spans[index] if index < len(spans) else (len(sql), len(sql), "")
        text = sql[start:end]
        if kind == "folded":
            same = start <= part.start and part.end <= end
        elif part.kind == "comment":
            same = part.end <= start
        elif part.kind == "quoted":
            same = (start, end) == (part.start, part.end)
        elif part.kind == "name":
            # One token can hold a phrase such as GROUP BY.
            same = (start, end) == (part.start, part.end) or (
                start <= part.start
                and part.end <= end
                and _KEYWORD_PHRASE.fullmatch(text) is not None
            )
        elif part.kind in ("number", "symbol"):
            same = start <= part.start and not (len(text) > 1 and text[0] in "'\"$")
        else:
            same = False
        if not same:
            return part.start
    return None


def _token_spans(sql: str, tokens: list[Any]) -> Iterator[tuple[int, int, str]]:
    """Yield (start, end, kind) for each token, with the text after EXPLAIN as one "folded" span."""
    folded = False
    for index, token in enumerate(tokens):
        if folded:
            folded = False
            continue
        yield token.start, token.end + 1, token.token_type.name
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if (
            token.text.upper() == "EXPLAIN"
            and token.token_type.name != "IDENTIFIER"
            and following is not None
            and following.token_type.name == "STRING"
        ):
            folded = True
            after = tokens[index + 2].start if index + 2 < len(tokens) else len(sql)
            # Skip only what the caller will see. Anything else is left to be reported.
            if sql[token.end + 1 : after].strip() == following.text:
                yield token.end + 1, after, "folded"
