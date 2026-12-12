"""Execute ``try_cast_to_input_check`` on PostgreSQL, the engine it writes for.

Run by the ``postgres`` job of ``benchbox-engines.yml`` (skipped without a PostgreSQL server).
PostgreSQL has no ``TRY_CAST``; the rewrite guards ``CAST`` with ``pg_input_is_valid`` (PostgreSQL 16
and later), so a value PostgreSQL's input syntax rejects gives NULL. That is PostgreSQL's syntax, not
DuckDB's ``TRY_CAST``: ``DIFFERENCES`` lists the inputs where the two engines disagree, with each
engine's result, so a change in either shows up. The expected values below are PostgreSQL's.
"""

import datetime
import unittest
from decimal import Decimal

import sqlglot
from sqlglot.benchbox.engine_rewrites import cast_union_null_columns, try_cast_to_input_check
from tests import engines
from tests.engines import requires_engine

INPUTS = {
    "BIGINT": {
        "1e3": None,
        " 7 ": 7,
        "12.5": None,
        "": None,
        None: None,
        "-3": -3,
        "abc": None,
        "+5": 5,
        "0000012345": 12345,
        "9223372036854775807": 9223372036854775807,
        "9223372036854775808": None,
    },
    "DATE": {
        "2020-01-31": datetime.date(2020, 1, 31),
        " 2020-01-31 ": datetime.date(2020, 1, 31),
        "20200131": datetime.date(2020, 1, 31),
        "2020-1-5": datetime.date(2020, 1, 5),
        "2020-02-30": None,
        "abc": None,
        "": None,
        None: None,
    },
    "DECIMAL(15, 5)": {
        "12.5": Decimal("12.50000"),
        "1e3": Decimal("1000.00000"),
        "1.234567": Decimal("1.23457"),
        " 7 ": Decimal("7.00000"),
        "123456789012.5": None,
        "abc": None,
        "": None,
        None: None,
        "1,000": None,
    },
}
# (type, input): (PostgreSQL, DuckDB) where the two engines disagree.
DIFFERENCES = {
    ("BIGINT", "1e3"): (None, 1000),
    ("BIGINT", "12.5"): (None, 13),
    ("DATE", "20200131"): (datetime.date(2020, 1, 31), None),
}


def literal(value):
    return "NULL" if value is None else "'" + value.replace("'", "''") + "'"


@requires_engine("postgres")
class TestTryCastToInputCheckOnPostgres(unittest.TestCase):
    def run_case(self, postgres, type_, inputs):
        postgres.execute("DROP TABLE IF EXISTS try_cast_inputs")
        postgres.execute("CREATE TABLE try_cast_inputs (id INT, x TEXT)")
        for i, value in enumerate(inputs):
            postgres.execute(f"INSERT INTO try_cast_inputs VALUES ({i}, {literal(value)})")
        query = f"SELECT id, TRY_CAST(x AS {type_}) FROM try_cast_inputs ORDER BY id"
        rewritten = try_cast_to_input_check(sqlglot.parse_one(query, read="duckdb"))
        try:
            rows = postgres.execute(rewritten.sql("postgres"))
        finally:
            postgres.execute("DROP TABLE try_cast_inputs")
        return {list(inputs)[row[0]]: row[1] for row in rows}

    def test_an_invalid_input_gives_null_and_a_valid_one_its_value(self):
        with engines.connect("postgres") as postgres:
            for type_, inputs in INPUTS.items():
                with self.subTest(type=type_):
                    self.assertEqual(self.run_case(postgres, type_, inputs), inputs)

    def test_the_inputs_where_postgres_differs_from_duckdb(self):
        with engines.connect("postgres") as postgres:
            for (type_, value), (expected, _) in DIFFERENCES.items():
                with self.subTest(type=type_, value=value):
                    self.assertEqual(self.run_case(postgres, type_, {value: None})[value], expected)


@requires_engine("postgres")
class TestCastUnionNullColumnsOnPostgres(unittest.TestCase):
    QUERY = (
        "SELECT 'a' AS t, NULL AS Batch UNION SELECT 'b', NULL UNION SELECT 'c', count(*) FROM x"
    )

    def test_a_count_star_branch_still_gets_a_typed_null(self):
        with engines.connect("postgres") as postgres:
            postgres.execute("DROP TABLE IF EXISTS x")
            postgres.execute("CREATE TABLE x (i INT)")
            postgres.execute("INSERT INTO x VALUES (1), (2)")
            try:
                rewritten = cast_union_null_columns(
                    sqlglot.parse_one(self.QUERY, read="duckdb"), {"Batch": "INT"}
                )
                rows = postgres.execute(rewritten.sql("postgres") + " ORDER BY 1")
            finally:
                postgres.execute("DROP TABLE x")
        self.assertEqual([tuple(r) for r in rows], [("a", None), ("b", None), ("c", 2)])


@requires_engine("duckdb")
class TestTryCastOnDuckDB(unittest.TestCase):
    def test_the_inputs_where_duckdb_differs_from_postgres(self):
        with engines.connect("duckdb") as duck:
            for (type_, value), (_, expected) in DIFFERENCES.items():
                with self.subTest(type=type_, value=value):
                    self.assertEqual(
                        duck.execute(f"SELECT TRY_CAST({literal(value)} AS {type_})")[0][0],
                        expected,
                    )


if __name__ == "__main__":
    unittest.main()
