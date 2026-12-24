"""Where SQL text is code, as DuckDB itself reads it (owner, 2026-12-08; T104).

A value written into SQL as a quoted literal is data, so nothing that rewrites SQL text
(placeholder expansion, the bound-name check, the long-list rewrite) may look inside it:
a name holding `$id_org` or `{{person:...}}` would otherwise be rewritten, or refused,
and the query would read differently for that name. String constants (plain, escaped,
and dollar-quoted) and quoted names are found by DuckDB's own tokenizer, the one the
query runs through, so this never disagrees with the database about where a literal ends.
"""

import re
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import duckdb

_QUOTED = (duckdb.token_type.string_const, duckdb.token_type.identifier)
_REF = re.compile(r"\$([a-z_][a-z0-9_]*)\b")


def _quoted(sql: str) -> list[tuple[int, int]]:
    """Start and end of every string constant and quoted name in `sql`. A token ends where
    the next begins (whitespace and comments between them are not code either)."""
    tokens = duckdb.tokenize(sql)
    out = []
    for i, (pos, kind) in enumerate(tokens):
        if kind in _QUOTED and (kind != duckdb.token_type.identifier or sql[pos] == '"'):
            out.append((pos, tokens[i + 1][0] if i + 1 < len(tokens) else len(sql)))
    return out


def in_code(pattern: re.Pattern[str], sql: str) -> list[re.Match[str]]:
    """The matches of `pattern` that start outside every literal and quoted name."""
    spans = _quoted(sql)
    starts = [a for a, _ in spans]
    out = []
    for m in pattern.finditer(sql):
        i = bisect_right(starts, m.start()) - 1
        if i < 0 or m.start() >= spans[i][1]:
            out.append(m)
    return out


def const(text: str) -> Callable[[re.Match[str]], str]:
    """A replacement that is always `text`."""
    return lambda _m: text


def sub_code(pattern: re.Pattern[str], repl: Callable[[re.Match[str]], str], sql: str) -> str:
    """`pattern.sub(repl, sql)`, outside literals and quoted names only."""
    parts, last = [], 0
    for m in in_code(pattern, sql):
        parts += [sql[last : m.start()], repl(m)]
        last = m.end()
    return "".join(parts) + sql[last:]


def lit(value: str) -> str:
    """A string as a SQL literal, quotes doubled (no other character is special in it)."""
    return "'" + value.replace("'", "''") + "'"


def lits(values: Iterable[str]) -> str:
    return "[" + ", ".join(lit(v) for v in values) + "]"


def inline(sql: str, values: Mapping[str, Any]) -> str:
    """`sql` with each `$name` that `values` holds written in as a literal, for a Logs link
    (Search SQL is text): the very condition the server binds, so the two cannot drift.
    One pass over code only, so a value written in is never read again (T104)."""

    def one(m: re.Match[str]) -> str:
        if m.group(1) not in values:
            return m.group(0)
        v = values[m.group(1)]
        return lits(v) if isinstance(v, list | tuple) else lit(str(v))

    return sub_code(_REF, one, sql)
