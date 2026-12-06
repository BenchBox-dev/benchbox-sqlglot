import unittest

import sqlglot
from sqlglot.benchbox.date_literals import canonical_date, canonical_literal, canonical_timestamp
from sqlglot.benchbox.rewrites import mark_date_columns


def questdb(sql, read="postgres", date_columns=()):
    tree = sqlglot.parse_one(sql, read=read)
    if date_columns:
        tree = mark_date_columns(tree, date_columns)
    return tree.sql("questdb")


class TestCanonicalText(unittest.TestCase):
    def test_dates(self):
        for text, expected in (
            ("1999-5-01", "1999-05-01"),
            ("1999-5-1", "1999-05-01"),
            (" 1999-5-1 ", "1999-05-01"),
            ("99-12-3", "0099-12-03"),
            ("1999-05-01", "1999-05-01"),
            ("1999-13-01", None),
            ("1999-2-30", None),
            ("0-1-1", None),
            ("1999-5", None),
            ("1999/5/1", None),
            ("1999-5-1x", None),
        ):
            with self.subTest(text=text):
                self.assertEqual(canonical_date(text), expected)

    def test_timestamps(self):
        for text, expected in (
            ("1999-5-1 3:04", "1999-05-01 03:04:00"),
            ("1999-5-1T3:04:05", "1999-05-01 03:04:05"),
            ("1999-5-1 3:04:05.25", "1999-05-01 03:04:05.25"),
            ("1999-5-1", "1999-05-01"),
            ("1999-5-1 25:00", None),
        ):
            with self.subTest(text=text):
                self.assertEqual(canonical_timestamp(text), expected)

    def test_literals_only(self):
        column = sqlglot.exp.column("d")
        self.assertIs(canonical_literal(column), column)
        number = sqlglot.exp.Literal.number(5)
        self.assertIs(canonical_literal(number), number)
        padded = sqlglot.exp.Literal.string("1999-05-01")
        self.assertIs(canonical_literal(padded), padded)


class TestQuestDBDateLiterals(unittest.TestCase):
    def test_cast_to_date_and_timestamp(self):
        for source, expected in (
            ("CAST('1999-5-01' AS DATE)", "CAST('1999-05-01' AS DATE)"),
            ("DATE '1999-5-1'", "CAST('1999-05-01' AS DATE)"),
            ("CAST('1999-5-1 3:04:05' AS TIMESTAMP)", "CAST('1999-05-01 03:04:05' AS TIMESTAMP)"),
            ("CAST('1999-13-01' AS DATE)", "CAST('1999-13-01' AS DATE)"),
            ("CAST('x' AS TEXT)", "CAST('x' AS TEXT)"),
        ):
            with self.subTest(source=source):
                self.assertEqual(questdb(f"SELECT {source}"), f"SELECT {expected}")

    def test_date_arithmetic_keeps_the_padded_base(self):
        self.assertEqual(
            questdb("SELECT CAST('2000-3-01' AS DATE) + INTERVAL '60' DAY"),
            "SELECT DATEADD('d', 60, CAST('2000-03-01' AS DATE))",
        )

    def test_literal_bound_beside_a_known_date(self):
        self.assertEqual(
            questdb(
                "SELECT 1 FROM t WHERE d_date BETWEEN '2000-3-01' AND "
                "(CAST('2000-3-01' AS DATE) + INTERVAL '60' DAY)"
            ),
            "SELECT 1 FROM t WHERE d_date BETWEEN '2000-03-01' AND "
            "(DATEADD('d', 60, CAST('2000-03-01' AS DATE)))",
        )

    def test_literal_compared_with_a_marked_column(self):
        self.assertEqual(
            questdb(
                "SELECT 1 FROM t WHERE d = '1999-2-1' AND d IN ('1999-2-1', 'x') "
                "AND d > '1999-2-1' AND other = '1999-2-1'",
                date_columns=["d"],
            ),
            "SELECT 1 FROM t WHERE d = '1999-02-01' AND d IN ('1999-02-01', 'x') "
            "AND d > '1999-02-01' AND other = '1999-2-1'",
        )

    def test_literal_without_a_known_date_is_unchanged(self):
        self.assertEqual(
            questdb("SELECT 1 FROM t WHERE d = '1999-2-1'"),
            "SELECT 1 FROM t WHERE d = '1999-2-1'",
        )

    def test_source_dialects(self):
        for read in ("duckdb", "netezza", "postgres", "snowflake"):
            with self.subTest(read=read):
                self.assertEqual(
                    questdb("SELECT CAST('1999-5-01' AS DATE)", read=read),
                    "SELECT CAST('1999-05-01' AS DATE)",
                )


class TestDataFusionTimestampLiterals(unittest.TestCase):
    def test_timestamp_cast_is_padded_and_date_is_untouched(self):
        tree = sqlglot.parse_one("SELECT CAST('1999-5-1 3:04:05' AS TIMESTAMP)", read="postgres")
        self.assertEqual(tree.sql("datafusion"), "SELECT CAST('1999-05-01 03:04:05' AS TIMESTAMP)")
        tree = sqlglot.parse_one(
            "SELECT CAST('1999-5-01' AS DATE), 1 WHERE d = '1999-2-1'", read="postgres"
        )
        self.assertEqual(
            mark_date_columns(tree, ["d"]).sql("datafusion"),
            "SELECT CAST('1999-5-01' AS DATE), 1 WHERE d = '1999-2-1'",
        )


def presto_family(sql, write, date_columns=(), timestamp_columns=()):
    tree = mark_date_columns(
        sqlglot.parse_one(sql, read="duckdb"), date_columns, timestamp_columns=timestamp_columns
    )
    return tree.sql(write)


class TestPrestoFamilyEpochOfTimestampDifference(unittest.TestCase):
    def test_difference_of_marked_timestamps_is_written_in_milliseconds(self):
        for write in ("presto", "trino"):
            with self.subTest(write=write):
                self.assertEqual(
                    presto_family(
                        "SELECT EXTRACT(EPOCH FROM (b - a)) FROM t",
                        write,
                        timestamp_columns=["a", "b"],
                    ),
                    "SELECT CAST(TO_MILLISECONDS((b - a)) AS DOUBLE) / 1000 FROM t",
                )

    def test_other_epoch_inputs_keep_to_unixtime(self):
        for sql, columns in (
            ("SELECT EXTRACT(EPOCH FROM a) FROM t", ["a"]),
            ("SELECT EXTRACT(EPOCH FROM (b - a)) FROM t", []),
        ):
            with self.subTest(sql=sql):
                self.assertIn("TO_UNIXTIME", presto_family(sql, "trino", timestamp_columns=columns))


class TestPrestoFamilyTemporalLiterals(unittest.TestCase):
    def test_literals_against_a_marked_date_column_are_cast(self):
        for write in ("presto", "trino", "athena"):
            with self.subTest(write=write):
                self.assertEqual(
                    presto_family(
                        "SELECT 1 FROM d WHERE d_date BETWEEN '2001-3-01' AND "
                        "CAST('2001-3-01' AS DATE) + INTERVAL '60' DAY AND d_date IN ('2001-3-2', '2001-03-03')",
                        write,
                        date_columns=["d_date"],
                    ),
                    "SELECT 1 FROM d WHERE d_date BETWEEN CAST('2001-03-01' AS DATE) AND "
                    "CAST('2001-3-01' AS DATE) + INTERVAL '60' DAY AND d_date IN "
                    "(CAST('2001-03-02' AS DATE), CAST('2001-03-03' AS DATE))",
                )

    def test_literals_against_a_marked_timestamp_column_are_cast(self):
        self.assertEqual(
            presto_family(
                "SELECT 1 FROM c WHERE ts >= '2016-1-1 00:00:00' AND ts < '2016-01-02'",
                "trino",
                timestamp_columns=["ts"],
            ),
            "SELECT 1 FROM c WHERE ts >= CAST('2016-01-01 00:00:00' AS TIMESTAMP) "
            "AND ts < CAST('2016-01-02' AS TIMESTAMP)",
        )

    def test_literals_compared_with_a_date_expression_are_cast(self):
        self.assertEqual(
            presto_family("SELECT 1 FROM d WHERE CAST(s AS DATE) <= '2000-1-31'", "trino"),
            "SELECT 1 FROM d WHERE CAST(s AS DATE) <= CAST('2000-01-31' AS DATE)",
        )

    def test_unknown_types_and_unparsable_text_are_unchanged(self):
        for sql in (
            "SELECT 1 FROM d WHERE d_date BETWEEN '2001-3-01' AND '2001-04-01'",
            "SELECT 1 FROM d WHERE name = '2001-03-01'",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(presto_family(sql, "trino"), sql)
        self.assertEqual(
            presto_family(
                "SELECT 1 FROM d WHERE d_date = 'soon'", "trino", date_columns=["d_date"]
            ),
            "SELECT 1 FROM d WHERE d_date = 'soon'",
        )

    def test_a_date_column_beside_a_timestamp_column_is_left_alone(self):
        self.assertEqual(
            presto_family(
                "SELECT 1 FROM d WHERE '2001-03-01' BETWEEN d_date AND ts",
                "trino",
                date_columns=["d_date"],
                timestamp_columns=["ts"],
            ),
            "SELECT 1 FROM d WHERE '2001-03-01' BETWEEN d_date AND ts",
        )


if __name__ == "__main__":
    unittest.main()
