"""Execute a TPC-DS Q36-shaped query, generated for each engine, and compare its rows with DuckDB.

Run by the Doris job of ``benchbox-engines.yml``. TPC-DS Q36 groups with
``ROLLUP``, names ``GROUPING(i) + GROUPING(j)`` ``lochierarchy`` in the select list, and then uses that
projection alias inside a ``CASE`` in ``ORDER BY`` (and a ``RANK`` window). The Doris generator keeps the
alias inside the ORDER BY expression, so only a Doris server can say that it executes. The query is read as
Netezza (the source dialect of the TPC-DS catalog), written for the engine, and its rows must equal those
DuckDB returns for the same source query. Every ORDER BY key set is total, so row order is compared as is.
"""

import unittest

import sqlglot
from tests import engines
from tests.engines import requires_engine

ROWS = (
    "SELECT 'a' AS i, 'x' AS j, 10 AS v "
    "UNION ALL SELECT 'a', 'y', 20 "
    "UNION ALL SELECT 'b', 'x', 30 "
    "UNION ALL SELECT 'b', 'y', 40 "
    "UNION ALL SELECT 'b', 'z', 50 "
    "UNION ALL SELECT 'c', 'x', 60"
)

QUERIES = {
    "case_on_alias": (
        "SELECT SUM(v) AS total, i, j, GROUPING(i) + GROUPING(j) AS lochierarchy "
        f"FROM ({ROWS}) AS t GROUP BY ROLLUP (i, j) "
        "ORDER BY lochierarchy DESC, CASE WHEN lochierarchy = 0 THEN i END, total, i, j"
    ),
    "case_on_alias_with_rank": (
        "SELECT SUM(v) AS total, i, j, GROUPING(i) + GROUPING(j) AS lochierarchy, "
        "RANK() OVER (PARTITION BY GROUPING(i) + GROUPING(j), "
        "CASE WHEN GROUPING(j) = 0 THEN i END ORDER BY SUM(v) DESC) AS rank_within_parent "
        f"FROM ({ROWS}) AS t GROUP BY ROLLUP (i, j) "
        "ORDER BY lochierarchy DESC, CASE WHEN lochierarchy = 0 THEN i END, "
        "rank_within_parent, total, i, j"
    ),
}


def number(value):
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return value
    if value is None:
        return value
    as_float = float(value)
    return int(as_float) if as_float == int(as_float) else as_float


def normalise(rows):
    return [tuple(number(value) for value in row) for row in rows]


def run(name, key):
    sql = sqlglot.transpile(QUERIES[key], read="netezza", write=engines.ENGINES[name].dialect)[0]
    with engines.connect(name) as connection:
        return sql, normalise(connection.execute(sql))


def case(name):
    # DuckDB is the reference; ``name`` is the engine under test.
    @requires_engine(name)
    class Case(unittest.TestCase):
        pass

    def make(key):
        def test(self):
            _, expected = run("duckdb", key)
            sql, actual = run(name, key)
            self.assertIn("CASE WHEN lochierarchy = 0 THEN", sql)
            self.assertEqual(len(actual), len(expected))
            self.assertEqual(actual, expected)

        return test

    for key in QUERIES:
        setattr(Case, f"test_{key}", make(key))

    Case.__name__ = Case.__qualname__ = f"TestOrderByProjectionAliasOn{name.title()}"
    return Case


TestOrderByProjectionAliasOnDoris = case("doris")
