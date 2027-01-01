"""Execute the engine rewrites on real engines.

Run by the ``in-process``, ``starrocks`` and ``doris`` jobs of ``benchbox-engines.yml``;
locally each class skips when its engine is not available. Data is built inline with
``SELECT ... UNION ALL`` common table expressions, so the statements run on every engine
and the chDB connection (one statement per call) needs no tables.
"""

import random
import unittest
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext

import sqlglot
from sqlglot.benchbox.engine_rewrites import (
    add_derived_table_aliases,
    add_query_settings,
    year_window_extremes_to_month_joins,
    cast_union_null_columns,
    clickhouse_statement_timestamp,
    correlated_exists_to_in,
    databend_functions,
    decimal_zero_literals,
    distinct_driver_to_derived_table,
    exact_decimal_quotients,
    lowercase_identifiers,
    null_for_single_row_sample_aggregates,
    qualify_order_by_columns,
)
from sqlglot.benchbox.rewrites import safe_division
from tests import engines
from tests.engines import requires_engine

UPPERCASE_NAMES = (r"[A-Z][A-Z_]+_SK", r"[A-Z][A-Z_]+_AMT", "D_YEAR", "D_MOY")


def literal(value):
    return "NULL" if value is None else repr(value)


def union_all(columns, rows):
    selects = []
    for i, row in enumerate(rows):
        if i == 0:
            selects.append(
                "SELECT " + ", ".join(f"{literal(v)} AS {c}" for v, c in zip(row, columns))
            )
        else:
            selects.append("SELECT " + ", ".join(literal(v) for v in row))
    return " UNION ALL ".join(selects)


def with_data(**tables):
    return "WITH " + ", ".join(f"{name} AS ({sql})" for name, sql in tables.items()) + " "


SEMI_JOIN_DATA = with_data(
    customer=union_all(
        ("c_customer_sk", "c_name"),
        [(1, "a"), (2, "b"), (3, "c"), (4, "d"), (5, "e"), (None, "f")],
    ),
    store_sales=union_all(
        ("ss_customer_sk", "ss_sold_date_sk"),
        [(1, 10), (1, 10), (2, 11), (4, 12), (None, 10), (4, 10)],
    ),
    web_sales=union_all(
        ("ws_bill_customer_sk", "ws_sold_date_sk"), [(1, 13), (2, 10), (3, 10), (3, 13)]
    ),
    catalog_sales=union_all(
        ("cs_ship_customer_sk", "cs_sold_date_sk"), [(4, 10), (5, 14), (None, 10)]
    ),
    date_dim=union_all(
        ("d_date_sk", "d_year", "d_moy", "d_qoy"),
        [(10, 2002, 2, 1), (11, 2002, 6, 2), (12, 2001, 2, 1), (13, 2002, 3, 1), (14, 2002, 1, 1)],
    ),
)
SEMI_JOIN_QUERY = (
    "SELECT c.c_name FROM customer AS c WHERE "
    "EXISTS (SELECT * FROM store_sales, date_dim WHERE c.c_customer_sk = ss_customer_sk "
    "AND ss_sold_date_sk = d_date_sk AND d_year = 2002 AND d_moy BETWEEN 1 AND 1 + 3) "
    "AND (EXISTS (SELECT * FROM web_sales, date_dim WHERE c.c_customer_sk = ws_bill_customer_sk "
    "AND ws_sold_date_sk = d_date_sk AND d_year = 2002 AND d_moy BETWEEN 1 AND 1 + 3) "
    "OR EXISTS (SELECT * FROM catalog_sales, date_dim WHERE c.c_customer_sk = cs_ship_customer_sk "
    "AND cs_sold_date_sk = d_date_sk AND d_year = 2002 AND d_moy BETWEEN 1 AND 1 + 3)) "
    "ORDER BY c.c_name"
)
SEMI_JOIN_EXPECTED = [("a",), ("d",)]


def names(rows):
    return [tuple(str(v) for v in row) for row in rows]


@requires_engine("duckdb")
class TestSemiJoinOnDuckDB(unittest.TestCase):
    def test_in_form_returns_the_rows_of_the_exists_form(self):
        sql = SEMI_JOIN_DATA + SEMI_JOIN_QUERY
        rewritten = correlated_exists_to_in(sqlglot.parse_one(sql, read="duckdb"), expected=3)
        self.assertNotIn("EXISTS", rewritten.sql("duckdb"))
        original = engines.execute("duckdb", sql)
        self.assertEqual(names(original), SEMI_JOIN_EXPECTED)
        self.assertEqual(engines.execute("duckdb", rewritten.sql("duckdb")), original)

    def test_null_keys_and_missing_matches_do_not_survive_either_form(self):
        sql = (
            SEMI_JOIN_DATA
            + "SELECT c.c_name FROM customer AS c WHERE EXISTS (SELECT 1 FROM store_sales "
            "WHERE ss_customer_sk = c.c_customer_sk) OR c.c_name = 'e' ORDER BY c.c_name"
        )
        rewritten = correlated_exists_to_in(sqlglot.parse_one(sql, read="duckdb"), expected=1)
        original = engines.execute("duckdb", sql)
        self.assertEqual(names(original), [("a",), ("b",), ("d",), ("e",)])
        self.assertEqual(engines.execute("duckdb", rewritten.sql("duckdb")), original)


@requires_engine("chdb")
class TestClickHouseRewrites(unittest.TestCase):
    def run_sql(self, tree):
        return engines.execute("chdb", tree.sql("clickhouse"))

    def test_current_timestamp_is_microsecond_precision_and_statement_constant(self):
        tree = sqlglot.parse_one(
            "SELECT min(toTypeName(CURRENT_TIMESTAMP)), uniqExact(CURRENT_TIMESTAMP), "
            "countIf(CURRENT_TIMESTAMP != ts), count(*) "
            "FROM (SELECT CURRENT_TIMESTAMP AS ts FROM numbers(10000))",
            read="duckdb",
        )
        tree = clickhouse_statement_timestamp(tree)
        tree = add_query_settings(tree, {"max_block_size": 128})
        self.assertEqual(self.run_sql(tree), [("DateTime64(6)", "1", "0", "10000")])

    def test_semi_join_form_executes_and_matches_the_exists_result(self):
        tree = correlated_exists_to_in(
            sqlglot.parse_one(SEMI_JOIN_DATA + SEMI_JOIN_QUERY, read="clickhouse"), expected=3
        )
        self.assertEqual(self.run_sql(tree), SEMI_JOIN_EXPECTED)

    def test_uppercase_names_are_resolved_after_lowercasing(self):
        sql = (
            "WITH t AS (SELECT 2002 AS d_year, 5 AS ss_item_sk) "
            "SELECT SS_ITEM_SK FROM t WHERE D_YEAR = 2002"
        )
        with self.assertRaises(Exception):
            engines.execute("chdb", sql)
        tree = lowercase_identifiers(sqlglot.parse_one(sql, read="clickhouse"), UPPERCASE_NAMES)
        self.assertEqual(self.run_sql(tree), [("5",)])

    def test_zero_literals_division_and_settings_execute_together(self):
        sql = (
            "WITH t AS (SELECT CAST(10.50 AS Nullable(Decimal(15, 2))) AS net_amt, "
            "CAST(0 AS Nullable(Decimal(15, 2))) AS zero_amt, CAST(NULL AS Nullable(Decimal(15, 2))) AS null_amt) "
            "SELECT COALESCE(null_amt, 0.0) + net_amt AS total, net_amt / zero_amt AS ratio, "
            "CASE WHEN net_amt > 100 THEN net_amt ELSE 0.0 END AS capped FROM t"
        )
        tree = sqlglot.parse_one(sql, read="clickhouse")
        tree = decimal_zero_literals(tree)
        tree = safe_division(tree, "clickhouse")
        tree = add_query_settings(tree, {"joined_subquery_requires_alias": 0, "max_threads": 1})
        self.assertTrue(
            tree.sql("clickhouse").endswith(
                "SETTINGS joined_subquery_requires_alias = 0, max_threads = 1"
            )
        )
        (row,) = self.run_sql(tree)
        self.assertEqual((float(row[0]), row[1], float(row[2])), (10.5, "\\N", 0.0))

    def test_settings_on_a_union_apply_to_the_whole_query(self):
        tree = add_query_settings(
            sqlglot.parse_one("SELECT 1 AS a UNION ALL SELECT 2", read="clickhouse"),
            {"max_threads": 1},
        )
        self.assertEqual(sorted(self.run_sql(tree)), [("1",), ("2",)])

    def test_derived_table_aliases_execute(self):
        tree = add_derived_table_aliases(
            sqlglot.parse_one("SELECT * FROM (SELECT 1 AS x), (SELECT 2 AS y)", read="clickhouse")
        )
        self.assertEqual(self.run_sql(tree), [("1", "2")])


DAYS_QUERY = "SELECT d FROM ({dates}) AS dates WHERE d BETWEEN {low} AND {low} + 30 days ORDER BY d"


class NetezzaDayDurations:
    ENGINE = ""
    DIALECT = ""

    def date(self, text):
        return f"CAST('{text}' AS DATE)"

    def test_plus_and_minus_days_move_a_date(self):
        sql = (
            f"SELECT {self.date('2000-02-01')} + 30 days AS later, "
            f"{self.date('2000-02-01')} - 31 days AS earlier"
        )
        translated = sqlglot.transpile(sql, read="netezza", write=self.DIALECT)[0]
        (row,) = engines.execute(self.ENGINE, translated)
        self.assertEqual([str(v)[:10] for v in row], ["2000-03-02", "2000-01-01"])

    def test_days_in_a_range_predicate(self):
        dates = " UNION ALL ".join(
            f"SELECT {self.date(day)} AS d"
            for day in ("2000-01-31", "2000-02-01", "2000-03-02", "2000-03-03")
        )
        sql = DAYS_QUERY.format(dates=dates, low=self.date("2000-02-01"))
        translated = sqlglot.transpile(sql, read="netezza", write=self.DIALECT)[0]
        rows = engines.execute(self.ENGINE, translated)
        self.assertEqual([str(r[0])[:10] for r in rows], ["2000-02-01", "2000-03-02"])


@requires_engine("duckdb")
class TestDayDurationsOnDuckDB(NetezzaDayDurations, unittest.TestCase):
    ENGINE = "duckdb"
    DIALECT = "duckdb"


@requires_engine("chdb")
class TestDayDurationsOnClickHouse(NetezzaDayDurations, unittest.TestCase):
    ENGINE = "chdb"
    DIALECT = "clickhouse"


@requires_engine("starrocks")
class TestDayDurationsOnStarRocks(NetezzaDayDurations, unittest.TestCase):
    ENGINE = "starrocks"
    DIALECT = "starrocks"


@requires_engine("doris")
class TestDayDurationsOnDoris(NetezzaDayDurations, unittest.TestCase):
    ENGINE = "doris"
    DIALECT = "doris"


ORDER_BY_DATA = with_data(
    ss_items=union_all(("item_id", "ss_item_rev"), [("b", 2), ("a", 1)]),
    cs_items=union_all(("item_id", "cs_item_rev"), [("a", 10), ("b", 20)]),
    ws_items=union_all(("item_id", "ws_item_rev"), [("a", 100), ("b", 200)]),
)
ORDER_BY_QUERY = (
    "SELECT ss_items.item_id AS item_id, ss_item_rev, cs_item_rev, ws_item_rev "
    "FROM ss_items, cs_items, ws_items WHERE ss_items.item_id = cs_items.item_id "
    "AND ss_items.item_id = ws_items.item_id ORDER BY {order}, ss_item_rev"
)


@requires_engine("duckdb")
class TestQualifiedOrderByOnDuckDB(unittest.TestCase):
    def test_order_by_runs_in_every_spelling(self):
        for order in ("item_id", '"item_id"'):
            with self.subTest(order=order):
                sql = ORDER_BY_DATA + ORDER_BY_QUERY.format(order=order)
                tree = qualify_order_by_columns(
                    sqlglot.parse_one(sql, read="duckdb"), {"item_id": "ss_items"}
                )
                self.assertIn(
                    'ORDER BY "ss_items"."item_id"'
                    if '"' in order
                    else "ORDER BY ss_items.item_id",
                    tree.sql("duckdb"),
                )
                self.assertEqual(
                    [r[0] for r in engines.execute("duckdb", tree.sql("duckdb"))], ["a", "b"]
                )


class DerivedTableAliases:
    ENGINE = ""
    DIALECT = ""

    def run_aliased(self, sql):
        tree = add_derived_table_aliases(sqlglot.parse_one(sql, read=self.DIALECT))
        rows = engines.execute(self.ENGINE, tree.sql(self.DIALECT))
        return [tuple(int(v) for v in row) for row in rows]

    def test_from_subquery(self):
        self.assertEqual(self.run_aliased("SELECT * FROM (SELECT 1 AS x)"), [(1,)])

    def test_comma_joined_and_nested_subqueries(self):
        self.assertEqual(
            self.run_aliased("SELECT * FROM (SELECT 1 AS x), (SELECT * FROM (SELECT 2 AS y))"),
            [(1, 2)],
        )

    def test_subquery_in_a_union(self):
        self.assertEqual(
            self.run_aliased("SELECT x FROM (SELECT 1 AS x) UNION ALL SELECT 2 ORDER BY x"),
            [(1,), (2,)],
        )


RESERVED_ALIAS_WORDS = (
    "character rank order group key value values partition range rows table column columns "
    "index database schema status type default primary unique current_date current_time "
    "current_timestamp interval match natural dense_rank row_number percent_rank cume_dist ntile "
    "lead lag"
).split()


class MySqlFamilyGeneration:
    ENGINE = ""
    DIALECT = ""

    def translate_and_execute(self, sql, read="postgres"):
        translated = sqlglot.transpile(sql, read=read, write=self.DIALECT)[0]
        return engines.execute(self.ENGINE, translated)

    def test_reserved_words_work_as_aliases(self):
        for word in RESERVED_ALIAS_WORDS:
            with self.subTest(word=word):
                self.assertEqual(
                    [int(r[0]) for r in self.translate_and_execute(f"SELECT 1 AS {word}")], [1]
                )

    def test_ansi_substring_and_double_quoted_identifiers(self):
        rows = self.translate_and_execute(
            'SELECT SUBSTRING(s FROM 2 FOR 3) AS part, "n" FROM '
            "(SELECT 'abcdef' AS s, 7 AS \"n\") AS t"
        )
        self.assertEqual([(r[0], int(r[1])) for r in rows], [("bcd", 7)])

    def test_nested_ansi_substring(self):
        rows = self.translate_and_execute(
            "SELECT SUBSTRING(LOWER(s) FROM 2 FOR 2) FROM (SELECT 'ABCDEF' AS s) AS t"
        )
        self.assertEqual([r[0] for r in rows], ["bc"])


@requires_engine("starrocks")
class TestDerivedTableAliasesOnStarRocks(
    DerivedTableAliases, MySqlFamilyGeneration, unittest.TestCase
):
    ENGINE = "starrocks"
    DIALECT = "starrocks"


@requires_engine("doris")
class TestDerivedTableAliasesOnDoris(DerivedTableAliases, MySqlFamilyGeneration, unittest.TestCase):
    ENGINE = "doris"
    DIALECT = "doris"


@requires_engine("duckdb")
class TestDerivedTableAliasesOnDuckDB(DerivedTableAliases, unittest.TestCase):
    ENGINE = "duckdb"
    DIALECT = "duckdb"


def decimal_rows(pairs, x_type="DECIMAL(8, 2)", y_type="DECIMAL(10, 2)"):
    def cell(value, data_type):
        return "NULL" if value is None else f"CAST('{value}' AS {data_type})"

    values = ", ".join(
        f"({i}, {cell(x, x_type)}, {cell(y, y_type)})" for i, (x, y) in enumerate(pairs)
    )
    return f"(VALUES {values}) AS d(id, x, y)"


def exact_quotient(x, y, places, times=1):
    """``x * times / y`` rounded half away from zero, or None, with no binary floating point."""
    if x is None or y is None or Decimal(y) == 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 80
        quotient = Decimal(x) * times / Decimal(y)
        return quotient.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


@requires_engine("duckdb")
class TestExactDecimalQuotientsOnDuckDB(unittest.TestCase):
    TIES = (
        ("1.71", "6.00"),
        ("0.57", "2.00"),
        ("-1.71", "6.00"),
        ("1.71", "-6.00"),
        ("-1.71", "-6.00"),
        ("-0.57", "2.00"),
        ("0.57", "-2.00"),
        ("0.01", "8.00"),
        ("0.03", "8.00"),
        ("-0.03", "8.00"),
        ("2.50", "100.00"),
        ("0.00", "3.00"),
        ("5.00", "3.00"),
        ("-5.00", "3.00"),
    )

    def run_pairs(self, pairs, template, **types):
        sql = f"SELECT id, {template} FROM {decimal_rows(pairs, **types)} ORDER BY id"
        rewritten = exact_decimal_quotients(sqlglot.parse_one(sql, read="duckdb")).sql("duckdb")
        return [row[1] for row in engines.execute("duckdb", rewritten)]

    def test_engine_divides_decimals_in_double(self):
        rows = engines.execute(
            "duckdb",
            "SELECT typeof(CAST(1.71 AS DECIMAL(10, 2)) / CAST(6 AS DECIMAL(10, 2))), "
            "CAST(1.71 / 6.00 AS DECIMAL(10, 2))",
        )
        self.assertEqual(rows, [("DOUBLE", Decimal("0.28"))])

    def test_scaled_integer_product_stays_exact(self):
        rows = engines.execute(
            "duckdb",
            "SELECT typeof(CAST(12345678901234567 AS DECIMAL(38, 0)) * CAST(0.01 AS DECIMAL(2, 2))), "
            "CAST(12345678901234567 AS DECIMAL(38, 0)) * CAST(0.01 AS DECIMAL(2, 2))",
        )
        self.assertEqual(rows, [("DECIMAL(38,2)", Decimal("123456789012345.67"))])

    def test_ties_round_half_away_from_zero(self):
        got = self.run_pairs(self.TIES, "CAST(x / y AS DECIMAL(10, 2))")
        self.assertEqual(got, [exact_quotient(x, y, 2) for x, y in self.TIES])
        self.assertEqual(
            got[:4], [Decimal("0.29"), Decimal("0.29"), Decimal("-0.29"), Decimal("-0.29")]
        )

    def test_null_operand_and_nullif_zero_divisor_give_null(self):
        pairs = [("1.00", "0.00"), (None, "2.00"), ("1.00", None), (None, None), ("1.00", "4.00")]
        got = self.run_pairs(pairs, "CAST(x / NULLIF(y, 0) AS DECIMAL(10, 2))")
        self.assertEqual(got, [None, None, None, None, Decimal("0.25")])

    def test_literal_zero_divisor_gives_null(self):
        sql = "SELECT CAST(CAST(1.50 AS DECIMAL(8, 2)) / 0 AS DECIMAL(10, 2))"
        rewritten = exact_decimal_quotients(sqlglot.parse_one(sql, read="duckdb")).sql("duckdb")
        self.assertEqual(engines.execute("duckdb", rewritten), [(None,)])

    def random_pairs(self, count=10_000, seed=20240229):
        rng = random.Random(seed)
        pairs = []
        for _ in range(count):
            x = rng.randint(-999_999, 999_999)
            y = rng.choice([-1, 1]) * rng.randint(1, 99_999_999)
            pairs.append((f"{Decimal(x).scaleb(-2):.2f}", f"{Decimal(y).scaleb(-2):.2f}"))
        # Ties are rare in random data: add a block of pairs that are exact ties by construction.
        for _ in range(count // 10):
            y = rng.choice([2, 4, 6, 8, 20, 50, 200]) * rng.choice([-1, 1])
            x = rng.randint(-99_999, 99_999)
            pairs.append((f"{Decimal(x).scaleb(-2):.2f}", f"{Decimal(y):.2f}"))
        return pairs

    def test_random_pairs_match_exact_decimal_division(self):
        pairs = self.random_pairs()
        for target, places, limit in (
            ("DECIMAL(10, 2)", 2, Decimal("99999999.99")),
            ("DECIMAL(5, 2)", 2, Decimal("999.99")),
            ("DECIMAL(8, 0)", 0, Decimal(9999999)),
            ("DECIMAL(10, 4)", 4, Decimal("999999.9999")),
        ):
            with self.subTest(target=target):
                # Keep only the pairs whose quotient fits the target.
                inside = [(x, y) for x, y in pairs if abs(exact_quotient(x, y, places)) <= limit]
                self.assertGreater(len(inside), 1_000)
                got = self.run_pairs(inside, f"CAST(x / y AS {target})")
                self.assertEqual(got, [exact_quotient(x, y, places) for x, y in inside])

    def test_dividend_times_one_hundred_over_close(self):
        pairs = self.random_pairs(count=2_000, seed=7)
        inside = [
            (x, y) for x, y in pairs if abs(exact_quotient(x, y, 2, 100)) <= Decimal("999999.99")
        ]
        self.assertGreater(len(inside), 500)
        got = self.run_pairs(inside, "CAST(x * 100 / y AS DECIMAL(10, 2))")
        self.assertEqual(got, [exact_quotient(x, y, 2, 100) for x, y in inside])


SAMPLE_DATA = with_data(
    t=union_all(
        ("g", "x"),
        [(1, 2.0), (2, 2.0), (2, 4.0), (3, None), (3, None), (4, 5.0), (4, None)],
    )
)


@requires_engine("chdb")
class TestSampleAggregatesOnClickHouse(unittest.TestCase):
    QUERY = "SELECT g, {agg} AS v FROM t GROUP BY g ORDER BY g"

    def run_sql(self, aggregate, rewrite):
        sql = SAMPLE_DATA + self.QUERY.format(agg=aggregate)
        tree = sqlglot.parse_one(sql, read="clickhouse")
        if rewrite:
            tree = null_for_single_row_sample_aggregates(tree)
        return engines.execute("chdb", tree.sql("clickhouse"))

    def test_single_row_and_all_null_groups_are_null(self):
        for aggregate in (
            "stddev_samp(x)",
            "var_samp(x)",
            "stddev(x)",
            "variance(x)",
            "stddevSamp(x)",
        ):
            with self.subTest(aggregate=aggregate):
                plain = self.run_sql(aggregate, False)
                self.assertNotEqual(plain[0][1], "\\N")
                rows = self.run_sql(aggregate, True)
                self.assertEqual([r[0] for r in rows], ["1", "2", "3", "4"])
                self.assertEqual([r[1] for r in rows if r[0] != "2"], ["\\N"] * 3)
                self.assertNotIn(rows[1][1], ("\\N", "nan"))

    def test_two_rows_keep_the_sample_value(self):
        rows = self.run_sql("stddev_samp(x)", True)
        self.assertAlmostEqual(float(rows[1][1]), 2.0**0.5, places=6)
        rows = self.run_sql("var_samp(x)", True)
        self.assertAlmostEqual(float(rows[1][1]), 2.0, places=6)

    def test_windowed_and_filtered_calls_execute(self):
        rows = engines.execute(
            "chdb",
            null_for_single_row_sample_aggregates(
                sqlglot.parse_one(
                    SAMPLE_DATA
                    + "SELECT g, stddev_samp(x) FILTER (WHERE x > 3) FROM t GROUP BY g ORDER BY g",
                    read="clickhouse",
                )
            ).sql("clickhouse"),
        )
        self.assertEqual([r[1] for r in rows], ["\\N"] * 4)


@requires_engine("duckdb")
class TestPostgresAuditRewritesKeepResults(unittest.TestCase):
    FIXTURE = (
        "WITH Audit AS (SELECT 1 AS BatchID, 'x' AS Other UNION ALL SELECT 1, 'y' "
        "UNION ALL SELECT 2, 'z' UNION ALL SELECT 3, 'z') "
    )

    def rows(self, sql):
        return sorted(engines.execute("duckdb", sql), key=str)

    def test_distinct_driver_returns_the_same_rows(self):
        for where in ("", "WHERE BatchID >= 2", "WHERE a.BatchID IN (1, 3)"):
            sql = f"{self.FIXTURE}SELECT DISTINCT 'Audit' AS t, a.BatchID * 10 AS v FROM Audit a {where}"
            rewritten = distinct_driver_to_derived_table(
                sqlglot.parse_one(sql, read="duckdb"), ["BatchID"]
            )
            self.assertIn("FROM (SELECT DISTINCT BatchID", rewritten.sql("duckdb"))
            with self.subTest(where):
                self.assertEqual(self.rows(rewritten.sql("duckdb")), self.rows(sql))

    def test_by_name_null_columns_keep_their_types(self):
        sql = "SELECT NULL AS i, DATE '2020-01-01' AS d UNION ALL BY NAME SELECT NULL AS d, 2 AS i"
        rewritten = cast_union_null_columns(sqlglot.parse_one(sql, read="duckdb"), {"i": "INT"})
        actual = rewritten.sql("duckdb")
        self.assertEqual(self.rows(actual), self.rows(sql))
        self.assertEqual(self.rows(f"DESCRIBE {actual}"), self.rows(f"DESCRIBE {sql}"))

    def test_union_null_columns_return_the_same_rows(self):
        sql = "SELECT 'a' AS t, NULL AS b UNION SELECT 'b', NULL UNION SELECT 'c', 1"
        rewritten = cast_union_null_columns(sqlglot.parse_one(sql, read="duckdb"), {"b": "INT"})
        self.assertEqual(self.rows(rewritten.sql("duckdb")), self.rows(sql))
        self.assertEqual(self.rows(sql), [("a", None), ("b", None), ("c", 1)])


def _key(column, sign):
    return f"CAST({column} * 100 AS BIGINT) * 100000000 {sign} DATE_DIFF('day', DATE '1800-01-01', CAST(d AS DATE))"


def prices_source(prices):
    return (
        "WITH prices AS ("
        + " UNION ALL ".join(
            f"SELECT CAST({literal(s)} AS VARCHAR(10)) AS s, CAST({literal(d)} AS DATE) AS d, "
            f"CAST({literal(h)} AS DECIMAL(8, 2)) AS h, CAST({literal(low)} AS DECIMAL(8, 2)) AS l, "
            f"{int(s == 'NEW' or (d or '') >= '2004')} AS batch"
            for s, d, h, low in prices
        )
        + "), combined AS (SELECT s, d, h, l FROM prices WHERE batch = 1 "
        "UNION ALL SELECT s, d, h, l FROM prices WHERE batch = 0) "
    )


class CalendarExtremes:
    ENGINE = "duckdb"
    DIALECT = "duckdb"

    PRICES = [
        ("TIE", "2001-01-05", 12, 2),
        ("TIE", "2001-03-05", 12, 2),
        ("TIE", "2001-06-05", 11, 3),
        ("TIE", "2002-01-05", 10, 3),
        ("TIE", "2002-01-06", 10, 3),
        ("LEAP", "2019-02-28", 20, 1),
        ("LEAP", "2019-03-01", 19, 2),
        ("LEAP", "2020-02-28", 15, 5),
        ("LEAP", "2020-02-29", 14, 6),
        ("LEAP", "2021-02-28", 13, 7),
        ("LEAP", "2021-03-01", 12, 8),
        ("EDGE", "2003-01-14", 30, 1),
        ("EDGE", "2003-01-15", 29, 2),
        ("EDGE", "2003-01-31", 28, 3),
        ("EDGE", "2004-01-14", 10, 9),
        ("SHORT", "2005-03-01", 7, 4),
        ("SHORT", "2005-03-02", 8, 5),
        ("NULLS", "2000-05-01", None, None),
        ("NULLS", "2000-05-02", 5, None),
        ("NULLS", "2000-06-02", None, 4),
        ("NULLS", "2002-07-01", None, None),
        ("GAPS", "2000-01-31", 9, 1),
        ("GAPS", "2002-12-31", 3, 6),
        ("NEW", "2006-01-02", 4, 2),
        ("MID", "2002-02-10", 50, 1),
        ("MID", "2003-01-20", 1, 9),
        ("OLD", "2000-01-02", 4, 2),
        ("ANCIENT", "1750-01-01", 8, 2),
        ("ANCIENT", "1750-06-01", 8, 2),
        ("ANCIENT", "1799-12-31", 6, 1),
        ("ANCIENT", "1800-01-01", 6, 1),
    ] + [
        ("DENSE", str(day), 1 + (day.toordinal() * 7) % 5, 1 + (day.toordinal() * 11) % 3)
        for day in (date(2007, 1, 1) + timedelta(days=step * 3) for step in range(260))
    ]
    SOURCE = prices_source(PRICES)
    QUERY = (
        "SELECT s, d, MAX(h) OVER w AS hi, "
        f"ARG_MAX(CAST(d AS DATE), {_key('h', '-')}) OVER w AS hi_date, MIN(l) OVER w AS lo, "
        f"ARG_MIN(CAST(d AS DATE), {_key('l', '+')}) OVER w AS lo_date FROM combined "
        "WINDOW w AS (PARTITION BY s ORDER BY CAST(d AS DATE) RANGE BETWEEN "
        "INTERVAL '1 year -1 day' PRECEDING AND CURRENT ROW)"
    )

    def render(self, tree):
        return tree.sql(self.DIALECT)

    def test_month_blocks_return_the_calendar_frame_extremes(self):
        tree = sqlglot.parse_one(self.SOURCE + self.QUERY, read="duckdb")
        rewritten = self.render(year_window_extremes_to_month_joins(tree, {}))
        self.assertNotIn("RANGE", rewritten)
        self.assertNotIn("%", rewritten)
        expected, actual = (
            sorted(tuple(str(value) for value in row) for row in engines.execute(engine, sql))
            for engine, sql in (
                ("duckdb", self.SOURCE + self.QUERY),
                (self.ENGINE, rewritten),
            )
        )
        self.assertEqual(actual, expected)
        by_row = {row[:2]: row[2:] for row in expected}
        self.assertEqual(by_row[("TIE", "2001-03-05")][1], "2001-01-05")
        self.assertEqual(by_row[("LEAP", "2020-02-28")][1], "2019-03-01")
        self.assertEqual(by_row[("LEAP", "2021-02-28")][1], "2020-02-29")
        self.assertEqual(by_row[("EDGE", "2004-01-14")][0], "29.00")
        self.assertEqual(by_row[("MID", "2003-01-20")][0], "50.00")
        self.assertEqual(
            by_row[("GAPS", "2002-12-31")], ("3.00", "2002-12-31", "6.00", "2002-12-31")
        )
        self.assertEqual(by_row[("ANCIENT", "1750-06-01")][1], "1750-01-01")
        self.assertEqual(by_row[("ANCIENT", "1800-01-01")][3], "1799-12-31")


@requires_engine("duckdb")
class TestCalendarExtremesOnDuckDB(CalendarExtremes, unittest.TestCase):
    def test_random_prices_with_nulls_ties_and_duplicate_days_match(self):
        for seed in range(25):
            rng = random.Random(seed)
            prices = [
                (
                    rng.choice(["A", "B", None]),
                    str(
                        date(2003, 1, 1)
                        + timedelta(days=rng.choice([0, 30, 58, 59, 365, 424]))
                        + timedelta(days=rng.randrange(-3, 400))
                    ),
                    rng.choice([None, 1, 2, 3]),
                    rng.choice([None, 1, 2, 3]),
                )
                for _ in range(90)
            ]
            prices += rng.sample(prices, 15)
            prices += [(s, None, high, low) for s, _, high, low in rng.sample(prices, 15)]
            sql = prices_source(prices) + self.QUERY
            tree = sqlglot.parse_one(sql, read="duckdb")
            rewritten = year_window_extremes_to_month_joins(tree, {}).sql("duckdb")
            with self.subTest(seed=seed):
                self.assertNotIn("RANGE", rewritten)
                expected, actual = (
                    sorted(tuple(map(str, row)) for row in engines.execute("duckdb", query))
                    for query in (sql, rewritten)
                )
                self.assertEqual(len(expected), 120)
                self.assertEqual(actual, expected)

    def test_a_recursive_source_stays_recursive(self):
        sql = (
            "WITH RECURSIVE spine(d) AS (SELECT DATE '2001-01-31' UNION ALL "
            "SELECT CAST(d + INTERVAL '10 days' AS DATE) FROM spine WHERE d < DATE '2003-12-31'), "
            "combined AS (SELECT 'A' AS s, d, (DAYOFYEAR(d) * 7) % 5 AS h, "
            "(DAYOFYEAR(d) * 11) % 3 AS l FROM spine) " + self.QUERY
        )
        rewritten = year_window_extremes_to_month_joins(sqlglot.parse_one(sql, read="duckdb"), {})
        self.assertNotIn("RANGE", rewritten.sql("duckdb"))
        expected, actual = (
            sorted(tuple(map(str, row)) for row in engines.execute("duckdb", query))
            for query in (sql, rewritten.sql("duckdb"))
        )
        self.assertGreater(len(expected), 100)
        self.assertEqual(actual, expected)

    def test_quoted_names_survive_the_rewrite(self):
        sql = (
            self.SOURCE + 'SELECT s AS "order", d AS "Trade Date", MAX(h) OVER w AS "High Price" '
            "FROM combined WINDOW w AS (PARTITION BY s ORDER BY CAST(d AS DATE) RANGE BETWEEN "
            "INTERVAL '1 year -1 day' PRECEDING AND CURRENT ROW)"
        )
        rewritten = year_window_extremes_to_month_joins(sqlglot.parse_one(sql, read="duckdb"), {})
        expected, actual = (
            engines.execute("duckdb", f"DESCRIBE {query}")
            for query in (sql, rewritten.sql("duckdb"))
        )
        self.assertEqual([row[0] for row in actual], [row[0] for row in expected])
        self.assertEqual(
            sorted(engines.execute("duckdb", rewritten.sql("duckdb")), key=str),
            sorted(engines.execute("duckdb", sql), key=str),
        )


@requires_engine("postgres")
class TestCalendarExtremesOnPostgres(CalendarExtremes, unittest.TestCase):
    ENGINE = DIALECT = "postgres"


@requires_engine("starrocks")
class TestCalendarExtremesOnStarRocks(CalendarExtremes, unittest.TestCase):
    ENGINE = DIALECT = "starrocks"


@requires_engine("doris")
class TestCalendarExtremesOnDoris(CalendarExtremes, unittest.TestCase):
    ENGINE = DIALECT = "doris"


@requires_engine("databend")
class TestCalendarExtremesOnDatabend(CalendarExtremes, unittest.TestCase):
    ENGINE = "databend"

    def render(self, tree):
        return databend_functions(tree).sql("snowflake")


if __name__ == "__main__":
    unittest.main()
