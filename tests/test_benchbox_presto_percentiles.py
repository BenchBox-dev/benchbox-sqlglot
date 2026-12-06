import unittest

import sqlglot
from sqlglot import ErrorLevel, UnsupportedError
from tests import engines
from tests.engines import requires_engine

PERCENTILES = (
    "SELECT g, PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY q) AS q1, "
    "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY q) AS median, "
    "PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY q) AS p95, "
    "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY q) AS disc_median "
    "FROM (VALUES ('a', 1.5), ('a', 4.0), ('a', NULL), ('a', 2.0), ('a', 10.0), "
    "('b', 7.0), ('c', NULL)) AS t(g, q) GROUP BY g ORDER BY g"
)


class TestExactPercentiles(unittest.TestCase):
    def test_presto_family_has_no_approximation(self):
        for write in ("presto", "trino", "athena"):
            with self.subTest(write=write):
                sql = sqlglot.transpile(PERCENTILES, read="duckdb", write=write)[0]
                self.assertNotIn("APPROX_PERCENTILE", sql)
                self.assertIn("ARRAY_SORT(FILTER(ARRAY_AGG(CAST(q AS DOUBLE))", sql)

    def test_window_percentile_keeps_a_valid_window_function(self):
        sql = sqlglot.transpile(
            "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY q) OVER (PARTITION BY g) FROM t",
            read="duckdb",
            write="trino",
        )[0]
        self.assertEqual(sql, "SELECT APPROX_PERCENTILE(q, 0.5) OVER (PARTITION BY g) FROM t")
        with self.assertRaises(UnsupportedError):
            sqlglot.transpile(
                "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY q) OVER (PARTITION BY g) FROM t",
                read="duckdb",
                write="trino",
                unsupported_level=ErrorLevel.RAISE,
            )

    def test_descending_order_is_reported_as_unsupported(self):
        with self.assertRaises(UnsupportedError):
            sqlglot.transpile(
                "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY q DESC) FROM t",
                read="duckdb",
                write="trino",
                unsupported_level=ErrorLevel.RAISE,
            )


@requires_engine("duckdb")
@requires_engine("trino")
class TestExactPercentilesOnTrino(unittest.TestCase):
    def test_rows_equal_duckdb(self):
        expected = engines.execute("duckdb", PERCENTILES)
        actual = engines.execute(
            "trino", sqlglot.transpile(PERCENTILES, read="duckdb", write="trino")[0]
        )
        self.assertEqual(len(actual), len(expected))
        for left, right in zip(actual, expected):
            self.assertEqual(left[0], right[0])
            for a, b in zip(left[1:], right[1:]):
                if b is None:
                    self.assertIsNone(a)
                else:
                    self.assertAlmostEqual(float(a), float(b), places=9)


if __name__ == "__main__":
    unittest.main()
