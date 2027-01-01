import unittest

from sqlglot import parse_one
from sqlglot.benchbox.dialect_rewrites import (
    array_join_series_to_range,
    decimal_literals_to_numeric,
    enable_block_position_columns,
    split_interval_amount_and_unit,
    unquote_interval_amounts,
    uppercase_quoted_table_names,
)


def run(rewrite, sql, dialect):
    return rewrite(parse_one(sql, read=dialect)).sql(dialect)


class Case(unittest.TestCase):
    dialect: str
    rewrite: staticmethod

    def check(self, sql, expected):
        self.assertEqual(run(self.rewrite, sql, self.dialect), expected)

    def unchanged(self, sql):
        self.check(sql, parse_one(sql, read=self.dialect).sql(self.dialect))


class TestUnquoteIntervalAmounts(Case):
    dialect = "bigquery"
    rewrite = staticmethod(unquote_interval_amounts)

    def test_interval(self):
        self.check("SELECT d + INTERVAL '7' DAY", "SELECT d + INTERVAL 7 DAY")
        self.check("SELECT INTERVAL '2' WEEK", "SELECT INTERVAL 2 WEEK")

    def test_date_arithmetic_functions(self):
        self.check(
            "SELECT DATE_ADD(d, INTERVAL '7' DAY), TIMESTAMP_SUB(ts, INTERVAL '1' HOUR)",
            "SELECT DATE_ADD(d, INTERVAL 7 DAY), TIMESTAMP_SUB(ts, INTERVAL 1 HOUR)",
        )

    def test_literal_and_comment_are_kept(self):
        self.check(
            """SELECT "INTERVAL '7' DAY", d /* INTERVAL '7' DAY */ + INTERVAL '3' DAY""",
            r"""SELECT 'INTERVAL \'7\' DAY', d /* INTERVAL '7' DAY */ + INTERVAL 3 DAY""",
        )

    def test_nested_statements(self):
        self.check(
            "UPDATE t SET a = (SELECT DATE_SUB(MAX(d), INTERVAL '1' DAY) FROM s) WHERE TRUE",
            "UPDATE t SET a = (SELECT DATE_SUB(MAX(d), INTERVAL 1 DAY) FROM s) WHERE TRUE",
        )
        self.check(
            "CREATE TABLE t AS SELECT d - INTERVAL '30' DAY AS e FROM s",
            "CREATE TABLE t AS SELECT d - INTERVAL 30 DAY AS e FROM s",
        )

    def test_other_amounts_keep_quotes(self):
        self.unchanged("SELECT INTERVAL '-7' DAY, INTERVAL '1-2' YEAR TO MONTH, '7'")


class TestDecimalLiteralsToNumeric(Case):
    dialect = "bigquery"
    rewrite = staticmethod(decimal_literals_to_numeric)

    def test_decimal(self):
        self.check(
            "SELECT a * 0.05, -1.50",
            "SELECT a * NUMERIC '0.05', -NUMERIC '1.50'",
        )
        self.check("SELECT 0.05", "SELECT NUMERIC '0.05'")

    def test_literal_and_comment_are_kept(self):
        self.check("SELECT '0.05', 0.1 /* 0.05 */", "SELECT '0.05', NUMERIC '0.1' /* 0.05 */")

    def test_merge_insert_update_ctas(self):
        self.check(
            "MERGE INTO t USING s ON t.k = s.k WHEN MATCHED THEN UPDATE SET v = t.v * 1.1 "
            "WHEN NOT MATCHED THEN INSERT (k, v) VALUES (s.k, 0.5)",
            "MERGE INTO t USING s ON t.k = s.k WHEN MATCHED THEN UPDATE SET v = t.v * NUMERIC '1.1' "
            "WHEN NOT MATCHED THEN INSERT (k, v) VALUES (s.k, NUMERIC '0.5')",
        )
        self.check(
            "INSERT INTO t SELECT IF(x > 0.5, 1.5, 0) FROM s",
            "INSERT INTO t SELECT IF(x > NUMERIC '0.5', NUMERIC '1.5', 0) FROM s",
        )
        self.check(
            "CREATE TABLE t AS SELECT CAST(0.5 AS FLOAT64) AS v",
            "CREATE TABLE t AS SELECT CAST(NUMERIC '0.5' AS FLOAT64) AS v",
        )

    def test_other_literals_are_kept(self):
        self.unchanged("SELECT 1, 1e-3, 1.5e3, '2.5', NUMERIC '0.05', CAST(a AS NUMERIC(10, 2))")

    def test_type_fits_the_number(self):
        for number, numeric_type in (
            ("0.123456789", "NUMERIC"),
            ("0.1234567890", "NUMERIC"),
            ("0.1234567891", "BIGNUMERIC"),
            ("0.0000033333", "BIGNUMERIC"),
            (f"{'9' * 29}.5", "NUMERIC"),
            (f"{'9' * 30}.5", "BIGNUMERIC"),
            (f"{'9' * 38}.{'9' * 38}", "BIGNUMERIC"),
        ):
            with self.subTest(number=number):
                self.check(f"SELECT {number}", f"SELECT {numeric_type} '{number}'")
        for number in (f"{'9' * 39}.5", f"0.{'1' * 39}"):
            with self.subTest(number=number):
                self.unchanged(f"SELECT {number}")

    def test_sample_size_is_kept(self):
        self.check(
            "SELECT x * 0.5 FROM t TABLESAMPLE SYSTEM (0.1 PERCENT)",
            "SELECT x * NUMERIC '0.5' FROM t TABLESAMPLE SYSTEM (0.1 PERCENT)",
        )

    def test_approx_quantile_is_still_lowered(self):
        query = parse_one("SELECT APPROX_QUANTILE(x * 0.5, 0.95) FROM t", read="duckdb")
        self.assertEqual(
            decimal_literals_to_numeric(query).sql("bigquery"),
            "SELECT APPROX_QUANTILES(x * NUMERIC '0.5', 20)[19] FROM t",
        )


class TestUppercaseQuotedTableNames(Case):
    dialect = "bigquery"
    rewrite = staticmethod(uppercase_quoted_table_names)

    def test_tables_only(self):
        self.check(
            "SELECT `c`.`col_a` AS `x` FROM `DimCustomer` AS `c`",
            "SELECT `c`.`col_a` AS `x` FROM `DIMCUSTOMER` AS `c`",
        )

    def test_literal_comment_and_nesting(self):
        self.check(
            "SELECT '`orders`' FROM (SELECT * FROM `orders` /* `orders` */) AS t "
            "WHERE a IN (SELECT a FROM `lineitem`)",
            "SELECT '`orders`' FROM (SELECT * FROM `ORDERS` /* `orders` */) AS t "
            "WHERE a IN (SELECT a FROM `LINEITEM`)",
        )

    def test_write_statements(self):
        self.check(
            "INSERT INTO `orders` SELECT * FROM `staging`",
            "INSERT INTO `ORDERS` SELECT * FROM `STAGING`",
        )
        self.check(
            "UPDATE `orders` SET `a` = 1 WHERE TRUE", "UPDATE `ORDERS` SET `a` = 1 WHERE TRUE"
        )
        self.check(
            "MERGE INTO `orders` AS o USING `staging` AS s ON o.k = s.k WHEN MATCHED THEN DELETE",
            "MERGE INTO `ORDERS` AS o USING `STAGING` AS s ON o.k = s.k WHEN MATCHED THEN DELETE",
        )
        self.check(
            "CREATE TABLE `copy` AS SELECT * FROM `orders`",
            "CREATE TABLE `COPY` AS SELECT * FROM `ORDERS`",
        )

    def test_unquoted_and_qualified_names_are_kept(self):
        self.unchanged(
            "SELECT `a` FROM orders, `my_ds`.`orders`, `proj.ds.orders`, ds.`orders`, `my-table`"
        )


class TestArrayJoinSeriesToRange(Case):
    dialect = "clickhouse"
    rewrite = staticmethod(array_join_series_to_range)

    def test_integer_bounds(self):
        self.check("SELECT arrayJoin(generate_series(1, 10))", "SELECT arrayJoin(range(1, 11))")
        self.check(
            "SELECT arrayJoin(GENERATE_SERIES(-5, -1)) AS x", "SELECT arrayJoin(range(-5, 0)) AS x"
        )

    def test_end_exclusive_series_keeps_its_bound(self):
        for series, expected in (
            ("RANGE(1, 10)", "range(1, 10)"),
            ("GENERATE_SERIES(1, 10)", "range(1, 11)"),
        ):
            with self.subTest(series=series):
                query = parse_one(f"SELECT UNNEST({series})", read="duckdb")
                self.assertEqual(
                    array_join_series_to_range(query).sql("clickhouse"),
                    f"SELECT arrayJoin({expected})",
                )

    def test_literal_and_comment_are_kept(self):
        self.check(
            "SELECT 'arrayJoin(generate_series(1, 2))', arrayJoin(generate_series(1, 2)) "
            "/* arrayJoin(generate_series(1, 2)) */",
            "SELECT 'arrayJoin(generate_series(1, 2))', arrayJoin(range(1, 3)) "
            "/* arrayJoin(generate_series(1, 2)) */",
        )

    def test_nested_insert_and_ctas(self):
        self.check(
            "INSERT INTO t SELECT n FROM (SELECT arrayJoin(generate_series(1, 3)) AS n)",
            "INSERT INTO t SELECT n FROM (SELECT arrayJoin(range(1, 4)) AS n)",
        )
        self.check(
            "CREATE TABLE t ENGINE=Memory AS SELECT arrayJoin(generate_series(1, 3)) AS n",
            "CREATE TABLE t ENGINE=Memory AS SELECT arrayJoin(range(1, 4)) AS n",
        )

    def test_other_shapes_are_kept(self):
        self.unchanged(
            "SELECT arrayJoin(generate_series(1, n)), arrayJoin(generate_series(1, 9, 2)), "
            "arrayJoin([1, 2])"
        )


BOTH = "enable_block_number_column = 1, enable_block_offset_column = 1"


class TestEnableBlockPositionColumns(Case):
    dialect = "clickhouse"
    rewrite = staticmethod(enable_block_position_columns)

    def test_adds_settings(self):
        self.check(
            "CREATE TABLE t (a Int32) ENGINE=MergeTree ORDER BY a",
            f"CREATE TABLE t (a Int32) ENGINE=MergeTree ORDER BY a SETTINGS {BOTH}",
        )
        self.check(
            "CREATE TABLE t (a Int32) ENGINE=ReplacingMergeTree(a) ORDER BY a COMMENT 'c'",
            f"CREATE TABLE t (a Int32) ENGINE=ReplacingMergeTree(a) ORDER BY a SETTINGS {BOTH} "
            "COMMENT 'c'",
        )

    def test_replaces_values_and_keeps_others(self):
        self.check(
            "CREATE TABLE t (a Int32) ENGINE=MergeTree ORDER BY a "
            "SETTINGS index_granularity = 1, enable_block_number_column = '0'",
            "CREATE TABLE t (a Int32) ENGINE=MergeTree ORDER BY a SETTINGS index_granularity = 1, "
            "enable_block_number_column = 1, enable_block_offset_column = 1",
        )

    def test_ctas_body_literals_and_comments_are_kept(self):
        self.check(
            "CREATE TABLE t ENGINE=MergeTree ORDER BY tuple() AS SELECT 'SETTINGS x = 0' AS s "
            "/* SETTINGS x = 0 */ FROM u SETTINGS enable_block_number_column = 0",
            f"CREATE TABLE t ENGINE=MergeTree ORDER BY tuple() SETTINGS {BOTH} AS "
            "SELECT 'SETTINGS x = 0' AS s /* SETTINGS x = 0 */ FROM u "
            "SETTINGS enable_block_number_column = 0",
        )
        self.check(
            "CREATE TABLE t ENGINE=MergeTree ORDER BY tuple() EMPTY AS SELECT 1",
            f"CREATE TABLE t ENGINE=MergeTree ORDER BY tuple() SETTINGS {BOTH} EMPTY AS SELECT 1",
        )

    def test_other_statements_are_kept(self):
        self.unchanged("CREATE TABLE t (a Int32) ENGINE=Memory")
        self.unchanged("CREATE TABLE t (a Int32)")
        self.unchanged("SELECT 'CREATE TABLE t ENGINE=MergeTree' SETTINGS max_threads = 1")


class TestSplitIntervalAmountAndUnit(Case):
    dialect = "snowflake"
    rewrite = staticmethod(split_interval_amount_and_unit)

    def test_one_string_interval(self):
        self.check("SELECT d + INTERVAL '7 DAY'", "SELECT d + INTERVAL '7' DAY")
        self.check("SELECT INTERVAL '-7 DAY'", "SELECT INTERVAL '-7' DAY")
        self.check("SELECT INTERVAL '7' DAY", "SELECT INTERVAL '7' DAY")

    def test_literal_and_comment_are_kept(self):
        self.check(
            """SELECT 'INTERVAL ''7 DAY''', d /* INTERVAL '7 DAY' */ - INTERVAL '3 DAY'""",
            r"""SELECT 'INTERVAL \'7 DAY\'', d /* INTERVAL '7 DAY' */ - INTERVAL '3' DAY""",
        )

    def test_nested_and_write_statements(self):
        self.check(
            "UPDATE t SET d = (SELECT MAX(d) - INTERVAL '1 DAY' FROM s)",
            "UPDATE t SET d = (SELECT MAX(d) - INTERVAL '1' DAY FROM s)",
        )
        self.check(
            "INSERT INTO t SELECT d + INTERVAL '1 MONTH' FROM s",
            "INSERT INTO t SELECT d + INTERVAL '1' MONTH FROM s",
        )
        self.check(
            "CREATE TABLE t AS SELECT d + INTERVAL '2 HOUR' AS e FROM s",
            "CREATE TABLE t AS SELECT d + INTERVAL '2' HOUR AS e FROM s",
        )

    def test_other_intervals_are_kept(self):
        self.unchanged("SELECT INTERVAL '1 DAY, 2 HOUR', INTERVAL '7', '7 DAY'")


class TestBigQueryStringCast(unittest.TestCase):
    def test_varchar_cast_is_written_as_string_without_a_rewrite(self):
        self.assertEqual(
            parse_one(
                "SELECT CAST(x AS VARCHAR), 'AS VARCHAR)' /* AS VARCHAR) */", read="bigquery"
            ).sql("bigquery"),
            "SELECT CAST(x AS STRING), 'AS VARCHAR)' /* AS VARCHAR) */",
        )


if __name__ == "__main__":
    unittest.main()
