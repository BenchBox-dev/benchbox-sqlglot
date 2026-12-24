"""Firebolt and Databend rewrites, checked against DuckDB on the real servers."""

from __future__ import annotations

import unittest
import uuid
from decimal import Decimal, InvalidOperation

from sqlglot import parse_one
from sqlglot.benchbox.engine_rewrites import (
    databend_functions,
    firebolt_functions,
    ignore_nulls_to_running_group_max,
)
from tests import engines

ROWS = (
    "(1, 1, 'a', 'x/Batch2/a.txt'), (1, 2, NULL, 'x/Batch33/b.txt'), (1, 3, 'c', 'nomatch'), "
    "(1, 4, NULL, NULL), (2, NULL, 'n', '1.5'), (2, 1, NULL, '12'), (3, 1, NULL, 'x/Batch4/c')"
)
QUERIES = {
    "regexp_extract": (
        "SELECT g, k, regexp_extract(f, '/Batch([0-9]+)/[^/]+$', 1), "
        "strpos(f, '.') FROM {table} ORDER BY g, k"
    ),
    "arg_extremes": (
        "SELECT g, arg_max(v, k), arg_min(v, k), arg_max(k, v), "
        "arg_max(v, k) FILTER (WHERE k < 3), arg_min(v, k) FILTER (WHERE k > 9) "
        "FROM {table} GROUP BY g ORDER BY g"
    ),
    "arg_extreme_windows": (
        "SELECT g, k, arg_max(v, k) OVER (PARTITION BY g), arg_min(v, k) OVER (PARTITION BY g) "
        "FROM {table} ORDER BY g, k"
    ),
}
IGNORE_NULLS = (
    "SELECT g, k, last_value(v IGNORE NULLS) OVER (PARTITION BY g ORDER BY k "
    "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS v FROM {table} ORDER BY g, k"
)
# The shapes TPC-DI casts: numbers within the type's scale, names and empty text.
CAST_VALUES = (
    None, "", "  ", "abc", "12a", "Acme, Inc.", "0", "00", "1", "-1", "+12", " 42 ", "007",
    "0000000123", "31557600000", "9999999999", "10000000000", "9223372036854775807",
    "9223372036854775808", "99999999999999999999",
)  # fmt: skip
CASTS = {"BIGINT": CAST_VALUES, "DECIMAL(15, 5)": (*CAST_VALUES, "1.5", "-1.5", ".5", "2.00001")}


def comparable(rows):
    def value(item):
        if item is None:
            return None
        try:
            return Decimal(str(item)).normalize()
        except InvalidOperation:
            return str(item)

    return [tuple(value(item) for item in row) for row in rows]


class ServerParity:
    engine = ""
    dialect = ""
    order_nulls = ""

    def render(self, sql: str) -> str:
        raise NotImplementedError

    def parity(self, queries: dict[str, str]) -> None:
        import duckdb

        table = f"parity_{uuid.uuid4().hex}"
        create = f"CREATE TABLE {table} (g INT, k INT, v VARCHAR, f VARCHAR)"
        with duckdb.connect() as reference, engines.connect(self.engine) as conn:
            conn.execute(create)
            try:
                reference.execute(create)
                for connection in (reference, conn):
                    connection.execute(f"INSERT INTO {table} VALUES {ROWS}")
                for label, query in queries.items():
                    with self.subTest(label):
                        sql = query.format(table=table)
                        expected = reference.execute(sql).fetchall()
                        self.assertEqual(
                            comparable(conn.execute(self.render(sql))), comparable(expected)
                        )
            finally:
                conn.execute(f"DROP TABLE {table}")

    def try_casts(self) -> None:
        import duckdb

        with duckdb.connect() as reference, engines.connect(self.engine) as conn:
            for type_, values in CASTS.items():
                table = f"cast_{uuid.uuid4().hex}"
                create = f"CREATE TABLE {table} (id INT, v VARCHAR)"
                conn.execute(create)
                try:
                    reference.execute(create)
                    for i, value in enumerate(values):
                        literal = "NULL" if value is None else f"'{value}'"
                        for connection in (reference, conn):
                            connection.execute(f"INSERT INTO {table} VALUES ({i}, {literal})")
                    with self.subTest(type_):
                        # the TPC-DI statements trim the text they cast
                        sql = f"SELECT id, TRY_CAST(TRIM(v) AS {type_}) FROM {table} ORDER BY id"
                        expected = comparable(reference.execute(sql).fetchall())
                        actual = comparable(conn.execute(self.render(sql)))
                        self.assertEqual(len(actual), len(values))
                        differing = [
                            (values[int(want[0])], want[1], got[1])
                            for want, got in zip(expected, actual)
                            if want != got
                        ]
                        self.assertEqual(differing, [])
                finally:
                    conn.execute(f"DROP TABLE {table}")


class TestFireboltRewrites(ServerParity, unittest.TestCase):
    engine = "firebolt"

    def render(self, sql):
        tree = parse_one(sql, read="duckdb")
        tree = ignore_nulls_to_running_group_max(tree, dialect="postgres")
        return firebolt_functions(tree).sql("postgres")

    def test_calls_are_written_the_firebolt_way(self):
        self.assertEqual(
            self.render("SELECT TRY_CAST(v AS DECIMAL(15, 5)), arg_max(a, b) FROM t"),
            "SELECT TRY_CAST(v AS DECIMAL(15, 5)), "
            "MAX_BY(a, CASE WHEN NOT a IS NULL THEN b END) FROM t",
        )
        self.assertIn(
            "REGEXP_EXTRACT(f, 'a(b)', '', 1)",
            self.render("SELECT regexp_extract(f, 'a(b)', 1) FROM t"),
        )

    def test_regexp_extract_with_options_is_left_alone(self):
        tree = parse_one("SELECT regexp_extract(f, 'a(b)', 1, 'i') FROM t", read="duckdb")
        self.assertEqual(firebolt_functions(tree), tree)

    @engines.requires_engine("firebolt")
    def test_queries_match_duckdb(self):
        self.parity({**QUERIES, "ignore_nulls": IGNORE_NULLS})

    @engines.requires_engine("firebolt")
    def test_try_cast_matches_duckdb(self):
        self.try_casts()


class TestDatabendRewrites(ServerParity, unittest.TestCase):
    engine = "databend"

    def render(self, sql):
        return databend_functions(parse_one(sql, read="duckdb")).sql("snowflake")

    def test_calls_are_written_the_databend_way(self):
        self.assertEqual(
            self.render(
                "SELECT strpos(f, '.'), regexp_extract(f, 'a(b)', 1), arg_min(a, b) FROM t"
            ),
            "SELECT LOCATE('.', f), REGEXP_EXTRACT(f, 'a(b)', 1), "
            "ARG_MIN(a, CASE WHEN NOT a IS NULL THEN b END) FROM t",
        )
        self.assertEqual(
            self.render("SELECT TRY_CAST(v AS DECIMAL(15, 5)) FROM t"),
            "SELECT TRY_CAST(v AS DECIMAL(15, 5)) FROM t",
        )

    @engines.requires_engine("databend")
    def test_queries_match_duckdb(self):
        self.parity(QUERIES)

    @engines.requires_engine("databend")
    def test_try_cast_matches_duckdb(self):
        self.try_casts()
