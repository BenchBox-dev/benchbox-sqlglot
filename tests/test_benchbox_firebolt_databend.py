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
    "negations": (
        "SELECT g, k, NOT v IN ('a'), NOT v LIKE 'a%', NOT k BETWEEN 2 AND 3, NOT k = 1, "
        "NOT v IS NULL FROM {table} ORDER BY g, k"
    ),
    "intervals": (
        "SELECT g, k, DATE '2001-01-01' < DATE '2001-01-02' - INTERVAL 1 YEAR OR k = 1 "
        "FROM {table} ORDER BY g, k"
    ),
    "types": (
        "SELECT g, k, CAST(CAST(k AS VARCHAR) AS SMALLINT) AS n, "
        "CAST(CAST('2020-01-02 03:04:05' AS TIMESTAMP) AS DATE) AS day FROM {table} ORDER BY g, k"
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
# values at and just outside each narrow type's bounds
NARROW = ("-32769", "-32768", "-129", "-128", "127", "128", "32767", "32768", "40000", "abc", None)
CASTS = {
    "SMALLINT": NARROW,
    "TINYINT": NARROW,
    "BIGINT": CAST_VALUES,
    "INT": ("1", "2147483647", "2147483648", "abc"),
    "DECIMAL(15, 5)": (*CAST_VALUES, "1.5", "-1.5", ".5", "2.00001"),
}


def comparable(rows):
    def value(item):
        if item is None:
            return None
        if isinstance(item, bool):
            item = int(item)  # Databend answers 0 and 1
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


DECIMALS = "SELECT id, a > c * q, a < c * q, a = c, a / b, c * q FROM {table} ORDER BY id"
DECIMAL_TYPES = {
    "a": "DECIMAL(15, 2)",
    "b": "DECIMAL(12, 0)",
    "c": "DECIMAL(8, 2)",
    "q": "DECIMAL(6, 0)",
}


class TestNestedAndSkippedCalls(unittest.TestCase):
    def rendered(self, rewrite, dialect, sql):
        return rewrite(parse_one(sql, read="duckdb")).sql(dialect)

    def test_nested_calls_are_all_rewritten(self):
        for rewrite, dialect in (
            (firebolt_functions, "postgres"),
            (databend_functions, "snowflake"),
        ):
            with self.subTest(dialect):
                casts = "SELECT TRY_CAST(TRY_CAST(v AS DECIMAL(15, 5)) AS BIGINT) FROM t"
                self.assertEqual(self.rendered(rewrite, dialect, casts), casts)
                matches = "SELECT regexp_extract(regexp_extract(f, 'a(.)', 1), 'b(.)', 1) FROM t"
                self.assertEqual(
                    self.rendered(rewrite, dialect, matches).count("REGEXP_EXTRACT("),
                    2 if dialect == "snowflake" else 3,
                )
                extremes = "SELECT arg_max(arg_min(a, b), c) FROM t"
                self.assertNotIn("_BY(a, b)", self.rendered(rewrite, dialect, extremes))

    def test_compound_values_are_tested_for_null_as_a_whole(self):
        for value, guarded in (("a OR b", "(a OR b)"), ("NOT a", "(NOT a)"), ("a = b", "(a = b)")):
            with self.subTest(value):
                sql = f"SELECT arg_max({value}, k) FROM t"
                self.assertIn(
                    f"NOT {guarded} IS NULL", self.rendered(firebolt_functions, "postgres", sql)
                )

    def test_grammar_each_server_needs(self):
        sql = "SELECT CAST(a AS SMALLINT), NOT b IN (1) FROM t"
        self.assertEqual(
            self.rendered(firebolt_functions, "postgres", sql),
            "SELECT CAST(a AS INT), NOT (b IN (1)) FROM t",
        )
        self.assertEqual(
            self.rendered(databend_functions, "snowflake", "SELECT CAST(a AS TIMESTAMP) FROM t"),
            "SELECT CAST(a AS TIMESTAMP) FROM t",
        )

    def test_narrow_try_cast_keeps_its_range_on_firebolt(self):
        for type_, bounds in (("SMALLINT", "-32768 AND 32767"), ("TINYINT", "-128 AND 127")):
            with self.subTest(type_):
                sql = f"SELECT TRY_CAST(v AS {type_}) FROM t"
                self.assertEqual(
                    self.rendered(firebolt_functions, "postgres", sql),
                    f"SELECT CASE WHEN TRY_CAST(v AS INT) BETWEEN {bounds} "
                    "THEN TRY_CAST(v AS INT) END FROM t",
                )

    def test_an_interval_is_parenthesised_for_databend(self):
        sql = "SELECT d - INTERVAL 100 YEAR OR x FROM t"
        self.assertEqual(
            self.rendered(databend_functions, "snowflake", sql),
            "SELECT d - (INTERVAL '100 YEAR') OR x FROM t",
        )

    def test_decimals_of_different_types_are_aligned_for_firebolt(self):
        columns = {"t": {"a": "DECIMAL(15, 2)", "c": "DECIMAL(8, 2)", "q": "DECIMAL(6, 0)"}}
        sql = "SELECT a > c * q, a / q, a + 1, a = a FROM t"
        rendered = firebolt_functions(parse_one(sql, read="duckdb"), columns=columns)
        self.assertEqual(
            rendered.sql("postgres"),
            "SELECT CAST(a AS DECIMAL(38, 4)) > CAST(CAST(c AS DECIMAL(38, 2)) "
            "* CAST(q AS DECIMAL(38, 2)) AS DECIMAL(38, 4)), "
            "CAST(a AS DOUBLE PRECISION) / CAST(q AS DOUBLE PRECISION), a + 1, a = a FROM t",
        )
        untyped = parse_one("SELECT x > y * z FROM t", read="duckdb")
        self.assertEqual(firebolt_functions(untyped, columns=columns), untyped)

    def test_operands_that_are_already_decimal_casts_are_aligned(self):
        tree = parse_one(
            "SELECT CAST(a AS DECIMAL(15, 2)) > CAST(q AS DECIMAL(6, 0)) FROM t", read="duckdb"
        )
        self.assertEqual(
            firebolt_functions(tree, columns={}).sql("postgres"),
            "SELECT CAST(CAST(a AS DECIMAL(15, 2)) AS DECIMAL(38, 2)) "
            "> CAST(CAST(q AS DECIMAL(6, 0)) AS DECIMAL(38, 2)) FROM t",
        )

    def test_decimals_too_wide_to_align_are_left_alone(self):
        columns = {"t": {"a": "DECIMAL(38, 0)", "b": "DECIMAL(38, 20)", "c": "DECIMAL(30, 0)"}}
        for sql in ("SELECT a > b FROM t", "SELECT a * b FROM t", "SELECT c * c * c FROM t"):
            with self.subTest(sql):
                tree = parse_one(sql, read="duckdb")
                self.assertEqual(firebolt_functions(tree, columns=columns), tree)

    def test_arg_max_null_is_left_alone(self):
        tree = parse_one("SELECT arg_max_null(a, b), arg_min_null(a, b) FROM t", read="duckdb")
        self.assertEqual(firebolt_functions(tree), tree)
        self.assertEqual(databend_functions(tree), tree)

    def test_databend_try_cast_keeps_the_type_range(self):
        sql = "SELECT TRY_CAST(v AS TINYINT) FROM t"
        self.assertEqual(self.rendered(databend_functions, "snowflake", sql), sql)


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
    def test_decimal_arithmetic_matches_duckdb(self):
        import duckdb

        table = f"money_{uuid.uuid4().hex}"
        columns = ", ".join(f"{name} {type_}" for name, type_ in DECIMAL_TYPES.items())
        create = f"CREATE TABLE {table} (id INT, {columns})"
        values = "(1, 1234567.89, 7, 10.25, 3), (2, 30.75, 3, 10.25, 3), (3, NULL, 2, 1.00, 2)"
        sql = DECIMALS.format(table=table)
        tree = firebolt_functions(parse_one(sql, read="duckdb"), columns={table: DECIMAL_TYPES})
        with duckdb.connect() as reference, engines.connect("firebolt") as conn:
            conn.execute(create)
            try:
                reference.execute(create)
                for connection in (reference, conn):
                    connection.execute(f"INSERT INTO {table} VALUES {values}")
                expected = comparable(reference.execute(sql).fetchall())
                self.assertEqual(comparable(conn.execute(tree.sql("postgres"))), expected)
            finally:
                conn.execute(f"DROP TABLE {table}")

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
